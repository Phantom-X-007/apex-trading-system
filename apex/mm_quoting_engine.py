"""Offline market-making quote research using public L2 and own fills.

All times are UTC epoch milliseconds. Market data is usable at its availability
time (the event time if no separate receipt time is supplied). Oracle freshness
uses its own event time. Public bars carry USD aggressor volume. VPIN is the
mean absolute buy-minus-sell share of completed fixed-USD buckets in the rolling
tape window. Buckets start at the oldest eligible close; a bar spanning buckets
contributes its buy/sell mix proportionally. Signed bucket imbalance supplies
direction, which VPIN alone lacks. OBI is (bid depth - ask depth) / total depth;
oracle drift is (oracle - book mid) / book mid. Own markouts aggregate signed
price moves from the execution price, weighted by execution notional. Unobserved
horizons have no markout value.

For mid m, signed inventory fraction q = position * m / USD limit, absolute
price volatility sigma (USD per square-root second, estimated from one minute),
and horizon tau in seconds, r = m - q * gamma * sigma**2 * tau. The model half
spread is gamma * sigma**2 * tau / 2 + ln(1 + gamma/kappa) / gamma, using
inverse-USD quote-arrival decay kappa. The touch and tick establish a spread
floor; fees, toxicity and DEFCON adjust the modeled spread. Inventory boundaries
limit the ladder's size, with a linear taper on the risk-increasing side after
the soft limit. Quotes are passive, outward-rounded research proposals.

For signed fill quantity Q, fill price P, reference mid M, realized markout A
and later valuation V, gross = Q*(M-P), adverse = Q*(M-A), reval = Q*(V-A).
Net is gross + signed maker rebate - adverse + reval. Bps use aggregate
absolute execution notional. This accounts for fill-derived inventory; markout
and valuation availability are supplied explicitly by the caller.
"""
from __future__ import annotations

import argparse
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, fields
from decimal import Context, Decimal, DecimalException, Inexact, ROUND_DOWN, ROUND_UP, localcontext
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import tempfile

from apex.institutional_exec_fusion import (
    HIP3_GROWTH_MAKER_BP,
    HIP3_STANDARD_MAKER_BP,
    SCHEMA as FUSION_SCHEMA,
    coerce_fusion_controls,
)


PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
SCHEMA = "apex.mm_quoting.v1"

DEFCON_5_CALM = "DEFCON_5_CALM"
DEFCON_4_GUARDED = "DEFCON_4_GUARDED"
DEFCON_3_ELEVATED = "DEFCON_3_ELEVATED"
DEFCON_2_SEVERE = "DEFCON_2_SEVERE"
DEFCON_1_EMERGENCY = "DEFCON_1_EMERGENCY"

_D = Decimal
_ZERO, _ONE, _BPS = _D(0), _D(1), _D(10_000)
_CONTEXT = Context(prec=80)
_DEFCON = {
    DEFCON_5_CALM: (_D("1.00"), _D("1.00"), False),
    DEFCON_4_GUARDED: (_D("0.75"), _D("1.20"), False),
    DEFCON_3_ELEVATED: (_D("0.50"), _D("1.50"), False),
    DEFCON_2_SEVERE: (_D("0.25"), _D("2.00"), True),
    DEFCON_1_EMERGENCY: (_ZERO, _D("2.00"), True),
}
_ADDRESS = re.compile(r"0x[0-9a-f]{40}", re.IGNORECASE)
_KEY_CHARS = re.compile(r"[^a-z0-9]")
_FORBIDDEN_KEYS = {"token", "cookie", "seed", "jwt"}
_FORBIDDEN_KEY_PARTS = (
    "customer", "clientorder", "clientid", "clientaccount", "userorder", "userid",
    "privateflow", "privateorder", "privatebook", "privateexecution",
    "custody", "apikey", "apisecret", "privatekey", "secret", "credential", "password",
    "passphrase", "mnemonic", "seedphrase", "accesstoken", "refreshtoken", "authtoken",
    "authorization", "sessiontoken", "bearertoken", "signingkey", "walletkey",
)
_HORIZONS = (("1s", 1_000), ("5s", 5_000), ("30s", 30_000))
_FLOW_PULLS = {"INVALID_PUBLIC_TAPE", "MISSING_PUBLIC_TAPE", "STALE_PUBLIC_TAPE",
               "INSUFFICIENT_PUBLIC_VOLUME", "INVALID_OWN_MARKOUT"}
_FLAGS = {"schema": SCHEMA, "paper_shadow_only": PAPER_SHADOW_ONLY,
          "live_order_capable": LIVE_ORDER_CAPABLE, "three_plane_isolated": True}
_SNAPSHOT_FIELDS = frozenset(_FLAGS) | {
    "now_ms", "summary", "markets", "toxicity", "ladders", "pnl_attribution",
    "risk_warnings", "content_sha256",
}


class ThreePlaneIsolationError(ValueError):
    """A research input includes a forbidden or uninspectable payload."""


@dataclass(frozen=True, slots=True)
class PublicBookState:
    symbol: str
    venue: str
    best_bid: Decimal
    best_ask: Decimal
    bid_depth_usd: Decimal
    ask_depth_usd: Decimal
    tick_size: Decimal
    lot_size: Decimal
    oracle_price: Decimal
    volatility_1m: Decimal
    timestamp_ms: int
    oracle_timestamp_ms: int | None = None
    available_ms: int | None = None
    oracle_available_ms: int | None = None


@dataclass(frozen=True, slots=True)
class PublicTradeBar:
    symbol: str
    venue: str
    close_ms: int
    buy_volume_usd: Decimal
    sell_volume_usd: Decimal
    available_ms: int | None = None


@dataclass(frozen=True, slots=True)
class MarkoutSample:
    mid_price: Decimal
    available_ms: int


@dataclass(frozen=True, slots=True)
class OwnFillMarkout:
    symbol: str
    venue: str
    side: str
    quantity: Decimal
    fill_price: Decimal
    timestamp_ms: int
    mark_1s: MarkoutSample | None = None
    mark_5s: MarkoutSample | None = None
    mark_30s: MarkoutSample | None = None
    available_ms: int | None = None


@dataclass(frozen=True, slots=True)
class InventoryState:
    position_qty: Decimal
    avg_entry_price: Decimal
    max_abs_inventory_usd: Decimal
    soft_inventory_ratio: Decimal


@dataclass(frozen=True, slots=True)
class MakerFill:
    """Own maker fill with all attribution inputs available at `available_ms`."""

    side: str
    quantity: Decimal
    fill_price: Decimal
    reference_mid: Decimal
    markout_mid: Decimal
    valuation_mid: Decimal
    maker_rebate_bps: Decimal
    available_ms: int


@dataclass(frozen=True, slots=True)
class _MarketFrame:
    book: PublicBookState
    inventory: InventoryState
    trades: Sequence[PublicTradeBar] = ()
    markouts: Sequence[OwnFillMarkout] = ()
    fills: Sequence[MakerFill] = ()


_RECORDS = (PublicBookState, PublicTradeBar, MarkoutSample, OwnFillMarkout,
            InventoryState, MakerFill, _MarketFrame)


def _check_isolation(*values):
    """Scan even future, unused and unknown fields before using market inputs."""
    pending = list(values)
    seen = set()
    while pending:
        value = pending.pop()
        kind = type(value)
        if kind in (str, int, bool, Decimal, type(None), float):
            continue
        if id(value) in seen:
            continue
        seen.add(id(value))
        if isinstance(value, Mapping):
            for key, item in value.items():
                if type(key) is not str:
                    raise ThreePlaneIsolationError("Three-Plane Isolation requires string field names")
                normalized = _KEY_CHARS.sub("", key.casefold())
                if normalized in _FORBIDDEN_KEYS or any(part in normalized for part in _FORBIDDEN_KEY_PARTS):
                    raise ThreePlaneIsolationError("Three-Plane Isolation refused a payload field")
                pending.append(item)
        elif isinstance(value, (list, tuple)):
            pending.extend(value)
        elif kind in _RECORDS:
            pending.extend(getattr(value, field.name) for field in fields(kind))
        else:
            raise ThreePlaneIsolationError("Three-Plane Isolation requires inspectable input records")


def _record(kind, value):
    if type(value) is kind:
        return value
    if isinstance(value, Mapping):
        return kind(**value)
    raise ValueError("expected a research record")


def _decimal(value, *, positive=False, nonnegative=False):
    if type(value) not in (Decimal, str, int):
        raise ValueError("expected an exact decimal")
    number = _D(value)
    # Bound scale and precision for the fixed Decimal contexts and JSON output.
    if (not number.is_finite() or len(number.as_tuple().digits) > 32
            or abs(number.as_tuple().exponent) > 60 or abs(number.adjusted()) > 24
            or (positive and number <= 0) or (nonnegative and number < 0)):
        raise ValueError("invalid or out-of-range decimal")
    return number


def _time(value):
    if type(value) is not int or value < 0:
        raise ValueError("expected a nonnegative UTC epoch millisecond timestamp")
    return value


def _availability(event_ms, available_ms):
    available = event_ms if available_ms is None else _time(available_ms)
    if available < event_ms:
        raise ValueError("availability precedes event")
    return available


def _field(row, name):
    return row.get(name) if isinstance(row, Mapping) else getattr(row, name, None)


def _identity(row):
    if any(type(value) is not str or not value.strip() for value in (row.symbol, row.venue)):
        raise ValueError("symbol and venue are required")
    return row.symbol, row.venue


def _sign(side):
    if side == "BUY":
        return 1
    if side == "SELL":
        return -1
    raise ValueError("side must be BUY or SELL")


def _json_value(value):
    if isinstance(value, Decimal) and value.is_finite():
        if value.is_zero():
            return "0"
        number = format(value, "f")
        return number.rstrip("0").rstrip(".") if "." in number else number
    if isinstance(value, str):
        return _ADDRESS.sub("<masked-address>", value)
    if isinstance(value, Mapping):
        result = {}
        for key, item in value.items():
            key = _json_value(key)
            if key in result:
                raise ValueError("duplicate key after address masking")
            result[key] = _json_value(item)
        return result
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    if value is None or type(value) in (bool, int):
        return value
    raise ValueError("expected JSON-safe input with exact numbers")


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def _sha256(value):
    return hashlib.sha256(_canonical(value).encode("ascii")).hexdigest()


def _book_state(raw, now, max_book_age_ms, max_oracle_age_ms):
    try:
        book = _record(PublicBookState, raw)
        _identity(book)
        event = _time(book.timestamp_ms)
        available = _availability(event, book.available_ms)
        bid, ask, tick, lot = (_decimal(value, positive=True) for value in
                               (book.best_bid, book.best_ask, book.tick_size, book.lot_size))
        bid_depth, ask_depth, sigma = (_decimal(value, nonnegative=True) for value in
                                     (book.bid_depth_usd, book.ask_depth_usd, book.volatility_1m))
        if bid_depth + ask_depth == 0:
            raise ValueError("book has no depth")
    except (ValueError, TypeError, DecimalException):
        return None, "INVALID_BOOK"
    if available > now:
        return None, "FUTURE_BOOK"
    if now - event > max_book_age_ms:
        return None, "STALE_BOOK"
    if bid >= ask:
        return None, "CROSSED_BOOK"
    try:
        oracle = _decimal(book.oracle_price, positive=True)
        oracle_event = _time(book.oracle_timestamp_ms)
        oracle_available = _availability(oracle_event, book.oracle_available_ms)
    except (ValueError, DecimalException):
        return None, "INVALID_ORACLE"
    if oracle_available > now:
        return None, "FUTURE_ORACLE"
    if now - oracle_event > max_oracle_age_ms:
        return None, "STALE_ORACLE"
    return PublicBookState(book.symbol, book.venue, bid, ask, bid_depth, ask_depth,
                           tick, lot, oracle, sigma, event, oracle_event, available,
                           oracle_available), None


def _book_digest(book):
    values = [getattr(book, field.name) for field in fields(PublicBookState)]
    # Hash raw identity so distinct markets that redact to the same label stay separate.
    return _sha256(values[:2] + _json_value(values[2:]))


def _trade_volumes(trades, market, now, lookback_ms):
    closed = []
    times = set()
    for raw in trades:
        close = _time(_field(raw, "close_ms"))
        if close > now or close <= now - lookback_ms or _availability(close, _field(raw, "available_ms")) > now:
            continue
        bar = _record(PublicTradeBar, raw)
        if _identity(bar) != market:
            raise ValueError("trade market mismatch")
        if close in times:
            raise ValueError("duplicate public trade bar close")
        times.add(close)
        buy = _decimal(bar.buy_volume_usd, nonnegative=True)
        sell = _decimal(bar.sell_volume_usd, nonnegative=True)
        closed.append((close, buy, sell))
    return sorted(closed)


def _volume_buckets(bars, bucket_usd, count):
    completed = deque(maxlen=count)
    partial_volume = partial_imbalance = _ZERO
    for _, buy, sell in bars:
        volume = buy + sell
        if volume == 0:
            continue
        fraction = (buy - sell) / volume
        if partial_volume:
            added = min(volume, bucket_usd - partial_volume)
            partial_volume += added
            partial_imbalance += added * fraction
            volume -= added
            if partial_volume == bucket_usd:
                completed.append(partial_imbalance / bucket_usd)
                partial_volume = partial_imbalance = _ZERO
        if volume >= bucket_usd:
            full, volume = divmod(volume, bucket_usd)
            completed.extend([fraction] * int(min(full, count)))
        if volume:
            partial_volume = volume
            partial_imbalance = volume * fraction
    return completed


def _markouts(rows, market, now, lookback_ms):
    moves = dict.fromkeys((tag for tag, _ in _HORIZONS), _ZERO)
    notionals = moves.copy()
    counts = dict.fromkeys(moves, 0)
    for raw in rows:
        filled = _time(_field(raw, "timestamp_ms"))
        if (filled > now or filled <= now - lookback_ms
                or _availability(filled, _field(raw, "available_ms")) > now):
            continue
        row = _record(OwnFillMarkout, raw)
        if _identity(row) != market:
            raise ValueError("markout market mismatch")
        for tag, delay in _HORIZONS:
            raw_sample = getattr(row, f"mark_{tag}")
            if raw_sample is None or filled + delay > now:
                continue
            available = _time(_field(raw_sample, "available_ms"))
            if _availability(filled + delay, available) > now:
                continue
            sample = _record(MarkoutSample, raw_sample)
            fill_price = _decimal(row.fill_price, positive=True)
            qty = _decimal(row.quantity, positive=True)
            mark = _decimal(sample.mid_price, positive=True)
            moves[tag] += _sign(row.side) * qty * (mark - fill_price)
            notionals[tag] += qty * fill_price
            counts[tag] += 1
    return {tag: moves[tag] * _BPS / notionals[tag] if counts[tag] else None
            for tag in moves}, counts


def _flow_result(result, reason=None):
    result["pull_reason"] = reason
    if reason:
        result.update(pull_bid=True, pull_ask=True)
    if reason in {"INVALID_ORACLE", "FUTURE_ORACLE", "STALE_ORACLE"}:
        result["regime"] = "STALE_ORACLE_HAZARD"
    result["telemetry_sha256"] = _sha256(_json_value(result))
    return result


def compute_flow_toxicity(
    book, trades=(), markouts=(), *, now_ms: int, max_book_age_ms: int = 5_000,
    max_oracle_age_ms: int = 15_000, max_tape_age_ms: int = 10_000,
    tape_lookback_ms: int = 60_000, markout_lookback_ms: int = 300_000,
    bucket_usd: Decimal = _D(10_000), vpin_buckets: int = 20,
) -> dict:
    """Measure closed public flow and realized own-fill marks for one market."""
    _check_isolation(book, trades, markouts)
    now = _time(now_ms)
    for age in (max_book_age_ms, max_oracle_age_ms, max_tape_age_ms, tape_lookback_ms, markout_lookback_ms):
        _time(age)
    if not 1 <= _time(vpin_buckets) <= 1000:
        raise ValueError("vpin_buckets must be between 1 and 1000")
    with localcontext(_CONTEXT):
        state, reason = _book_state(book, now, max_book_age_ms, max_oracle_age_ms)
        result = {"now_ms": now, "book_sha256": None, "vpin_score": None, "signed_flow_imbalance": None,
                  "obi": None, "oracle_drift_bps": None, "regime": None, "spread_multiplier": _ONE,
                  "pull_bid": False, "pull_ask": False, "vpin_bucket_count": 0,
                  "markout_bps": {tag: None for tag, _ in _HORIZONS},
                  "markout_counts": {tag: 0 for tag, _ in _HORIZONS}}
        if state is None:
            return _flow_result(result, reason)
        result["book_sha256"] = _book_digest(state)
        bucket = _decimal(bucket_usd, positive=True)
        mid = (state.best_bid + state.best_ask) / 2
        obi = (state.bid_depth_usd - state.ask_depth_usd) / (state.bid_depth_usd + state.ask_depth_usd)
        drift = (state.oracle_price - mid) * _BPS / mid
        result.update(obi=obi, oracle_drift_bps=drift)
        try:
            closed = _trade_volumes(trades, _identity(state), now, tape_lookback_ms)
        except (ValueError, TypeError, DecimalException):
            return _flow_result(result, "INVALID_PUBLIC_TAPE")
        if not closed:
            return _flow_result(result, "MISSING_PUBLIC_TAPE")
        if now - closed[-1][0] > max_tape_age_ms:
            return _flow_result(result, "STALE_PUBLIC_TAPE")
        buckets = _volume_buckets(closed, bucket, vpin_buckets)
        if not buckets:
            return _flow_result(result, "INSUFFICIENT_PUBLIC_VOLUME")
        vpin = min(_ONE, sum(map(abs, buckets)) / len(buckets))
        signed = max(-_ONE, min(_ONE, sum(buckets) / len(buckets)))
        try:
            marks, counts = _markouts(markouts, _identity(state), now, markout_lookback_ms)
        except (ValueError, TypeError, DecimalException):
            return _flow_result(result, "INVALID_OWN_MARKOUT")
        directional = vpin >= _D(".75") and abs(signed) >= _D(".50")
        elevated = (vpin >= _D(".40") or abs(obi) >= _D(".60") or abs(drift) >= 25
                    or any(mark is not None and mark <= -5 for mark in marks.values()))
        wide = _D(2) if directional else _D("1.25") if elevated else _ONE
        result.update(vpin_score=vpin, signed_flow_imbalance=signed, vpin_bucket_count=len(buckets),
                      markout_bps=marks, markout_counts=counts, spread_multiplier=wide,
                      regime="TOXIC_ONE_SIDED" if directional else "ELEVATED_FLOW" if elevated else "BENIGN",
                      pull_bid=(directional and signed < 0) or drift <= -75,
                      pull_ask=(directional and signed > 0) or drift >= 75)
        return _flow_result(result)


def _verified_flow(toxicity, state, now):
    try:
        body = dict(toxicity)
        digest = body.pop("telemetry_sha256")
        if (type(digest) is not str or not re.fullmatch(r"[0-9a-f]{64}", digest)
                or not hmac.compare_digest(digest, _sha256(_json_value(body)))
                or body["book_sha256"] != _book_digest(state) or _time(body["now_ms"]) != now):
            return "INVALID_TOXICITY"
        reason = body["pull_reason"]
        if reason in _FLOW_PULLS:
            return reason
        if (reason is None and type(body["pull_bid"]) is bool and type(body["pull_ask"]) is bool
                and body["regime"] in {"BENIGN", "ELEVATED_FLOW", "TOXIC_ONE_SIDED"}
                and _ZERO <= _D(body["vpin_score"]) <= _ONE):
            return None
    except (KeyError, ValueError, TypeError, DecimalException):
        pass
    return "INVALID_TOXICITY"


def _snap(value, step, rounding):
    # Round the division in the same direction so a near-tick value cannot
    # round to the opposing tick before to_integral_value sees the quotient.
    with localcontext() as context:
        context.rounding = rounding
        return (value / step).to_integral_value() * step


def _quote_side(state, reservation, spread, qty, position, cap, mid, levels, direction, reduce_only):
    bid = direction == 1
    tick, lot = state.tick_size, state.lot_size
    # The external touch may itself be off grid. Reserve the adjacent safe tick.
    if bid:
        price = min(_snap(max(_ZERO, reservation - spread), tick, ROUND_DOWN),
                    _snap(state.best_ask, tick, ROUND_UP) - tick)
    else:
        price = max(_snap(reservation + spread, tick, ROUND_UP),
                    _snap(state.best_bid, tick, ROUND_DOWN) + tick)
    quotes = []
    filled = _ZERO
    for level in range(1, levels + 1):
        if price <= 0:
            break
        if (bid and price >= state.best_ask) or (not bid and price <= state.best_bid):
            raise ValueError("quote does not rest outside the opposing touch")
        limit_qty = abs(position) if reduce_only else cap / max(mid, price) - direction * position
        size = _snap(max(_ZERO, min(qty, limit_qty - filled)), lot, ROUND_DOWN)
        if size == 0:
            break
        if price % tick or size % lot or filled + size > limit_qty:
            raise ValueError("quote exceeds grid or inventory limits")
        quotes.append({"level": f"L{level}", "price": price, "quantity": size,
                       "post_only": True, "reduce_only": reduce_only})
        filled += size
        price -= direction * tick
    return quotes


def compute_quote_ladder(
    book, inventory, toxicity, *, now_ms: int, gamma: Decimal = _D("0.1"),
    tau_s: Decimal = _D(30), kappa: Decimal = _D("0.5"), maker_fee_bps: Decimal = _ZERO,
    defcon: str = DEFCON_5_CALM, levels: int = 3, quote_size_qty: Decimal = _ONE,
    max_book_age_ms: int = 5_000, max_oracle_age_ms: int = 15_000,
) -> dict:
    """Return post-only candidate quotes or an explicit fail-closed pull reason.

    A negative maker fee is a rebate. Severe mode permits bounded reductions;
    emergency mode pulls the book. A fresh toxicity pull may suppress new risk
    but does not veto a bounded reduce-only quote with safe pricing.
    """
    _check_isolation(book, inventory, toxicity)
    now = _time(now_ms)
    result = {"bids": [], "asks": [], "reduce_only": False, "pull_reason": None,
              "defcon": None, "size_multiplier": None, "spread_multiplier": None,
              "reservation_price": None, "inventory_skew_bps": None, "inventory_usd": None,
              "bid_half_spread": None, "ask_half_spread": None}
    with localcontext(_CONTEXT):
        state, reason = _book_state(book, now, _time(max_book_age_ms), _time(max_oracle_age_ms))
        if state is None:
            return dict(result, pull_reason=reason)
        try:
            inventory = _record(InventoryState, inventory)
            position = _decimal(inventory.position_qty)
            _decimal(inventory.avg_entry_price, positive=position != 0, nonnegative=True)
            cap = _decimal(inventory.max_abs_inventory_usd, positive=True)
            soft = _decimal(inventory.soft_inventory_ratio, nonnegative=True)
            if soft >= 1:
                raise ValueError("soft inventory ratio must be below 1")
        except (ValueError, TypeError, DecimalException):
            return dict(result, pull_reason="INVALID_INVENTORY")
        try:
            if type(defcon) is not str or not 1 <= _time(levels) <= 100:
                raise ValueError("invalid DEFCON or level count")
            size_mult, spread_mult, defense_reduce_only = _DEFCON[defcon]
            gamma = _decimal(gamma, nonnegative=True)
            tau = _decimal(tau_s, nonnegative=True)
            kappa = _decimal(kappa, positive=True)
            fee = _decimal(maker_fee_bps)
            base_qty = _decimal(quote_size_qty, positive=True)
        except (KeyError, ValueError, TypeError, DecimalException):
            return dict(result, pull_reason="INVALID_QUOTE_PARAMETERS")
        mid = (state.best_bid + state.best_ask) / 2
        ratio = position * mid / cap
        reduce_only = defense_reduce_only or abs(position * mid) >= cap
        result.update(defcon=defcon, size_multiplier=size_mult, reduce_only=reduce_only,
                      inventory_usd=position * mid)
        reason = _verified_flow(toxicity, state, now)
        if reason:
            return dict(result, pull_reason=reason)
        try:
            risk = gamma * state.volatility_1m ** 2 * tau
            reservation = mid - ratio * risk
            liquidity = (_ONE + gamma / kappa).ln() / gamma if gamma else _ONE / kappa
            multiplier = _D(toxicity["spread_multiplier"]) * spread_mult
            if not multiplier.is_finite() or multiplier < 1:
                raise ValueError("invalid toxicity multiplier")
            spread = max(state.tick_size, (state.best_ask - state.best_bid) / 2,
                         risk / 2 + liquidity + fee * mid / _BPS) * multiplier
            result.update(reservation_price=reservation, inventory_skew_bps=(reservation - mid) * _BPS / mid,
                          bid_half_spread=spread, ask_half_spread=spread, spread_multiplier=multiplier)
            if not size_mult:
                return dict(result, pull_reason="DEFCON_EMERGENCY")
            taper = min(_ONE, max(_ZERO, (_ONE - abs(ratio)) / (_ONE - soft)))
            for key, direction, advisory in (("bids", 1, "pull_bid"), ("asks", -1, "pull_ask")):
                increasing = position * direction > 0
                if (reduce_only and position * direction >= 0) or (not reduce_only and toxicity[advisory]):
                    continue
                qty = base_qty * size_mult * (taper if increasing else _ONE)
                result[key] = _quote_side(state, reservation, spread, qty, position, cap, mid,
                                          levels, direction, reduce_only)
            bids, asks = result["bids"], result["asks"]
            if bids and asks and bids[0]["price"] >= asks[0]["price"]:
                raise ValueError("self-crossed quote ladder")
            if not bids and not asks:
                result["pull_reason"] = ("NO_SAFE_REDUCTION" if reduce_only else
                                         "TOXIC_FLOW_PULL" if toxicity["pull_bid"] and toxicity["pull_ask"]
                                         else "NO_SAFE_QUOTE")
            return result
        except (KeyError, TypeError, ValueError, DecimalException):
            return dict(result, bids=[], asks=[], pull_reason="UNSAFE_QUOTE_CALCULATION")


# A ladder carries model outputs computed at 80 digits, which _decimal (32 digits, for
# raw inputs) would refuse, so the hook parses them leniently and works at 250 digits.
_FUSION_CONTEXT = Context(prec=250)


def _fusion_number(value, *, positive=False, nonnegative=False):
    if type(value) not in (Decimal, str, int):
        raise ValueError("expected an exact decimal")
    number = _D(value)
    if (not number.is_finite() or len(number.as_tuple().digits) > 100
            or (number and abs(number.adjusted()) > 50)
            or (positive and number <= 0) or (nonnegative and number < 0)):
        raise ValueError("invalid or out-of-range decimal")
    return number


def _fusion_side(quote, key):
    rows = quote.get(key)
    if not isinstance(rows, list):
        raise ValueError("ladder side must be a list")
    parsed = []
    for row in rows:
        if not isinstance(row, Mapping) or "price" not in row:
            raise ValueError("ladder row needs a price")
        parsed.append((row, _fusion_number(row["price"], positive=True)))
    return parsed


def _fusion_tick(tick_size, *sides):
    if tick_size is not None:
        return _fusion_number(tick_size, positive=True)
    gaps = [abs(a[1] - b[1]) for rows in sides for a, b in zip(rows, rows[1:]) if a[1] != b[1]]
    return min(gaps) if gaps else None


def apply_microstructure_fusion_to_quotes(
    quote: Mapping,
    fusion_ctrl,
    *,
    tick_size=None,
    hl_cancel_priority: bool = False,
    hip3_growth_mode: bool | None = None,
) -> dict:
    """Apply microstructure-fusion controls to a ``compute_quote_ladder`` result.

    Returns a new ladder; the input is not modified and every original key keeps
    its meaning. The applied adjustment is reported under ``"fusion"``.

    * Spread: every risk-increasing quote moves outward by
      ``(effective_spread_multiplier - 1) * half_spread`` of its side, rounded
      outward to the tick. Under negative gamma, a nearby liquidation magnet or
      toxic flow this widens the book. When ``hl_cancel_priority=True`` (HL ALO
      cancel-priority protection), incremental hazard widening is moderated by
      15% while remaining strictly outward and non-crossing. When
      ``hip3_growth_mode=False`` (HIP-3 standard 3.0 bp vs 0.3 bp growth-mode
      maker fee), a 2.7 bp fee-floor cushion is added to risk-increasing sides.
    * Skew: ``inventory_skew_bps`` is signed in price terms. A negative skew (a
      long-liquidation cluster below pulls price down) backs the risk-increasing
      bids off by ``|reservation * skew|``; a positive skew backs the asks off.
      The skew only ever moves quotes outward, so it cannot cross the touch.
    * ``block_fresh_opens`` (O4 manipulation or stale telemetry) removes every
      risk-increasing quote. With a flat book that pulls the whole ladder.
    * The inventory-reducing side (``reduce_only`` rows, or bids when short /
      asks when long) is never widened, shrunk, skewed or removed. Under a
      ``reduce_only``/``halt``/``flatten`` override the ladder is returned unchanged.

    Rounding needs the tick: pass ``tick_size`` or leave two or more levels on a
    side so it can be inferred. If it is unknown the risk-increasing quotes are
    pulled (fail closed) rather than left unwidened. A corrupt ``fusion_ctrl``
    becomes defensive controls and never raises. A ladder carries no market
    name, so the caller passes the controls computed for this ladder's market;
    applying the hook twice raises rather than compounding the widening.
    """
    if not isinstance(quote, Mapping):
        raise ValueError("expected a quote ladder")
    if "fusion" in quote:
        raise ValueError("fusion controls were already applied to this ladder")
    if type(hl_cancel_priority) is not bool:
        raise ValueError("hl_cancel_priority must be a bool")
    if hip3_growth_mode is not None and type(hip3_growth_mode) is not bool:
        raise ValueError("hip3_growth_mode must be a bool or None")
    _check_isolation(quote)
    ctrl, controls_valid = coerce_fusion_controls(fusion_ctrl)
    try:
        bids, asks = _fusion_side(quote, "bids"), _fusion_side(quote, "asks")
        inventory = quote.get("inventory_usd")
        inventory = None if inventory is None else _fusion_number(inventory)
    except (TypeError, ValueError, DecimalException):
        raise ValueError("invalid quote ladder") from None

    def reducing(row, bid):
        return row.get("reduce_only") is True or (inventory is not None and (inventory < 0 if bid else inventory > 0))

    pulled = {"bids": 0, "asks": 0}
    shifts = {"bids": _ZERO, "asks": _ZERO}
    reason = None
    applied = False
    effective_spread_mult = ctrl.spread_multiplier
    new_bids = [dict(row) for row, _ in bids]
    new_asks = [dict(row) for row, _ in asks]
    with localcontext(_FUSION_CONTEXT):
        if (bids or asks) and not ctrl.risk_reduction_override:
            if ctrl.block_fresh_opens:
                applied, reason = True, "FUSION_" + ctrl.regime
                new_bids = [dict(row) for row, _ in bids if reducing(row, True)]
                new_asks = [dict(row) for row, _ in asks if reducing(row, False)]
            else:
                widen = ctrl.spread_multiplier - _ONE
                if hl_cancel_priority and widen > _ZERO:
                    widen = widen * _D("0.85")
                    effective_spread_mult = _ONE + widen
                hip3_fee_bps = (HIP3_STANDARD_MAKER_BP - HIP3_GROWTH_MAKER_BP) if hip3_growth_mode is False else _ZERO
                if widen > _ZERO or ctrl.inventory_skew_bps or hip3_fee_bps > _ZERO:
                    applied = True
                    try:
                        skew = _ZERO
                        if ctrl.inventory_skew_bps:
                            skew = _fusion_number(quote["reservation_price"], positive=True) * ctrl.inventory_skew_bps / _BPS
                        fee_cushion = (
                            _fusion_number(quote["reservation_price"], positive=True) * hip3_fee_bps / _BPS
                            if hip3_fee_bps > _ZERO else _ZERO
                        )
                        extra = {
                            "bids": _fusion_number(quote["bid_half_spread"], nonnegative=True) * widen + max(_ZERO, -skew) + fee_cushion,
                            "asks": _fusion_number(quote["ask_half_spread"], nonnegative=True) * widen + max(_ZERO, skew) + fee_cushion,
                        }
                    except (KeyError, TypeError, ValueError, DecimalException):
                        raise ValueError("ladder lacks the half spreads or reservation price") from None
                    tick = _fusion_tick(tick_size, bids, asks)
                    grid_known = tick is not None
                    for key, rows, direction, bid in (("bids", bids, -1, True), ("asks", asks, 1, False)):
                        shifts[key] = _snap(extra[key], tick, ROUND_UP) if grid_known and extra[key] else _ZERO
                        kept = []
                        for row, price in rows:
                            if reducing(row, bid):
                                kept.append(dict(row))
                                continue
                            moved = price + direction * shifts[key]
                            if (not grid_known and extra[key]) or moved <= 0:
                                pulled[key] += 1
                                continue
                            kept.append(dict(row, price=moved))
                        if bid:
                            new_bids = kept
                        else:
                            new_asks = kept
                    if not grid_known and (pulled["bids"] or pulled["asks"]):
                        reason = "FUSION_UNKNOWN_TICK_GRID"
        if applied and ctrl.block_fresh_opens:
            pulled = {"bids": len(bids) - len(new_bids), "asks": len(asks) - len(new_asks)}
    out = dict(quote, bids=new_bids, asks=new_asks)
    if not new_bids and not new_asks and out.get("pull_reason") is None:
        out["pull_reason"] = reason or "FUSION_NO_SAFE_QUOTE"
    out["fusion"] = {
        "schema": FUSION_SCHEMA, "regime": ctrl.regime, "applied": applied, "controls_valid": controls_valid,
        "spread_multiplier": ctrl.spread_multiplier, "effective_spread_multiplier": effective_spread_mult,
        "inventory_skew_bps": ctrl.inventory_skew_bps,
        "optimal_order_type": ctrl.optimal_order_type, "participation_cap_pct": ctrl.participation_cap_pct,
        "hl_cancel_priority": hl_cancel_priority, "hip3_growth_mode": hip3_growth_mode,
        "bid_shift": shifts["bids"], "ask_shift": shifts["asks"],
        "pulled_bids": pulled["bids"], "pulled_asks": pulled["asks"],
        "risk_reduction_override": ctrl.risk_reduction_override, "reducing_side_untouched": True,
        "three_plane_isolated": True, "controls_sha256": ctrl.controls_sha256,
    }
    return out


def decompose_mm_pnl(fills, *, now_ms: int) -> dict:
    """Attribute realized input rows in exact USD and notional-weighted bps."""
    _check_isolation(fills)
    now = _time(now_ms)
    gross = adverse = rebate = reval = notional = _ZERO
    count = 0
    with localcontext(Context(prec=256, traps=[Inexact])):
        for raw in fills:
            if _time(_field(raw, "available_ms")) > now:
                continue
            row = _record(MakerFill, raw)
            qty = _decimal(row.quantity, positive=True)
            price, mid, mark, value = (_decimal(number, positive=True) for number in
                                       (row.fill_price, row.reference_mid, row.markout_mid, row.valuation_mid))
            signed_qty = qty * _sign(row.side)
            turnover = qty * price
            gross += signed_qty * (mid - price)
            adverse += signed_qty * (mid - mark)
            rebate += turnover * _decimal(row.maker_rebate_bps) / _BPS
            reval += signed_qty * (value - mark)
            notional += turnover
            count += 1
        net = gross + rebate - adverse + reval
    with localcontext(_CONTEXT):
        amounts = {"gross_spread_captured": gross, "adverse_selection": adverse, "maker_rebate": rebate,
                   "inventory_reval": reval, "net_edge": net}
        bps = {f"{key}_bps": amount * _BPS / notional if notional else _ZERO
               for key, amount in amounts.items()}
    return {**bps, "gross_spread_captured_usd": gross, "adverse_selection_usd": adverse,
            "maker_rebate_usd": rebate, "inventory_reval_usd": reval, "net_pnl_usd": net,
            "executed_notional_usd": notional, "fill_count": count}


def build_mm_quoting_snapshot(markets, *, now_ms: int, metadata=None,
                              flow_options=None, quote_options=None) -> dict:
    """Build a canonical JSON-ready snapshot from public-market/own-fill frames.

    Each market frame contains `book`, `inventory`, and optional `trades`,
    `markouts`, and `fills`. The snapshot uses integer milliseconds and decimal
    strings. `flow_options` and `quote_options` apply to every market.
    """
    _check_isolation(markets, metadata, flow_options, quote_options)
    now = _time(now_ms)
    names, toxicity, ladders, pnl, warnings = [], [], [], [], []
    for index, raw in enumerate(markets):
        frame = _record(_MarketFrame, raw)
        try:
            symbol, venue = _identity(_record(PublicBookState, frame.book))
        except (ValueError, TypeError):
            symbol = venue = None
        names.append({"symbol": symbol, "venue": venue})
        flow = compute_flow_toxicity(frame.book, frame.trades, frame.markouts, now_ms=now,
                                    **(flow_options or {}))
        ladder = compute_quote_ladder(frame.book, frame.inventory, flow, now_ms=now,
                                      **(quote_options or {}))
        toxicity.append(flow)
        ladders.append(ladder)
        pnl.append(decompose_mm_pnl(frame.fills, now_ms=now))
        if ladder["pull_reason"]:
            warnings.append({"market_index": index, "reason": ladder["pull_reason"]})
        elif ladder["reduce_only"]:
            warnings.append({"market_index": index, "reason": "REDUCE_ONLY"})
        elif flow["pull_bid"] or flow["pull_ask"]:
            warnings.append({"market_index": index, "reason": "FLOW_SIDE_PULL",
                             "pull_bid": flow["pull_bid"], "pull_ask": flow["pull_ask"]})
    summary = {"market_count": len(names), "quoted_markets": sum(bool(row["bids"] or row["asks"])
                                                                 for row in ladders),
               "reduce_only_markets": sum(row["reduce_only"] for row in ladders),
               "risk_warning_count": len(warnings)}
    body = _json_value({**_FLAGS, "now_ms": now, "summary": summary, "markets": names,
                        "toxicity": toxicity, "ladders": ladders, "pnl_attribution": pnl,
                        "risk_warnings": warnings})
    if metadata is not None:
        body["metadata"] = _json_value(metadata)
    return dict(body, content_sha256=_sha256(body))


def verify_mm_quoting_snapshot(snapshot: Mapping) -> bool:
    """Verify structure, offline flags, redaction and canonical content digest."""
    _check_isolation(snapshot)
    if (not isinstance(snapshot, Mapping) or not _SNAPSHOT_FIELDS <= snapshot.keys()
            or any(type(snapshot[key]) is not type(value) or snapshot[key] != value
                   for key, value in _FLAGS.items())):
        return False
    body = dict(snapshot)
    digest = body.pop("content_sha256")
    if type(digest) is not str or not re.fullmatch(r"[0-9a-f]{64}", digest):
        return False
    try:
        _time(body["now_ms"])
        if not isinstance(body["summary"], dict) or any(
            not isinstance(body[key], list) for key in ("markets", "toxicity", "ladders", "pnl_attribution", "risk_warnings")
        ):
            return False
        if len({len(body[key]) for key in ("markets", "toxicity", "ladders", "pnl_attribution")}) != 1:
            return False
        return body == _json_value(body) and hmac.compare_digest(digest, _sha256(body))
    except (TypeError, ValueError, RecursionError):
        return False


def mm_quoting_digest_series(bars: Sequence[Mapping], *, flow_options=None, quote_options=None) -> list[int]:
    """Return one snapshot digest per independent frame for `prove_causality`.

    Rows have the market-frame fields plus `now_ms`. Unusable replay rows get
    a deterministic invalid-frame digest and do not alter any previous frame.
    """
    _check_isolation(bars, flow_options, quote_options)
    digests = []
    for raw in bars:
        try:
            frame = dict(raw)
            now = frame.pop("now_ms")
            snapshot = build_mm_quoting_snapshot([frame], now_ms=now,
                                                 flow_options=flow_options, quote_options=quote_options)
            digest = snapshot["content_sha256"]
        except ThreePlaneIsolationError:
            raise
        except (KeyError, TypeError, ValueError, DecimalException):
            digest = _sha256({"schema": SCHEMA, "pull_reason": "INVALID_REPLAY_FRAME"})
        digests.append(int(digest, 16))
    return digests


def _write_atomic(path: Path, snapshot: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="wb", dir=path.parent, prefix=f".{path.name}.",
                                         suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write((_canonical(snapshot) + "\n").encode("ascii"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--offline-sample", action="store_true", required=True)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args(argv)
    now = 1_700_000_000_000
    book = PublicBookState("BTC", "OFFLINE", _D("99.95"), _D("100.05"), _D(60_000), _D(50_000),
                           _D(".01"), _D(".01"), _D(100), _D(".25"), now, oracle_timestamp_ms=now)
    market = _MarketFrame(book=book, inventory=InventoryState(_D(2), _D(100), _D(5000), _D(".75")),
                          trades=(PublicTradeBar("BTC", "OFFLINE", now, _D(16_000), _D(14_000)),))
    _write_atomic(args.out, build_mm_quoting_snapshot([market], now_ms=now))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
