"""Offline mandate decisions and market-abuse indicators for one entity's tape.

Use opaque identifiers and prefilter the tape to accounts of the same entity.
Supply the full external fill tape for each UTC settlement hour under review.
Money and thresholds take Decimal, integer, or decimal string inputs. Ratios
are fractions and the JSON representation uses decimal strings. Threshold
comparisons use cross-products before any rounding for display.
"""
from __future__ import annotations

import argparse
from bisect import bisect_left
from collections import Counter, defaultdict, deque
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, fields, replace
from decimal import Context, Decimal, InvalidOperation, localcontext
from enum import Enum, auto
from hashlib import sha256
import json
from pathlib import Path
import re


PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
SCHEMA = "apex.compliance_surveillance.v1"

_HOUR_MS = 3_600_000
_MAX_EPOCH_MS = 253_402_300_799_999
_ZERO = Decimal(0)
_BP = Decimal(10_000)
# Accommodates three bounded decimal factors and the growth from summing a tape.
_ARITHMETIC = Context(prec=224)
_ADDRESS = re.compile(r"0x[0-9a-f]{40}", re.IGNORECASE)
_IDENTIFIER = re.compile(r"[A-Za-z0-9_.:/-]{1,160}")
_DECIMAL_TEXT = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_FORBIDDEN_KEYS = frozenset({
    "apikey", "apisecret", "authorization", "credential", "credentials", "customeraddress",
    "customeremail", "customerid", "customername", "customerorderid", "customerphone",
    "customeruserid", "customerwallet", "email", "firstname", "fullname", "ipaddress",
    "lastname", "mnemonic", "password", "passphrase", "phone", "phonenumber", "pii",
    "privatekey", "refreshtoken", "secret", "secretkey", "seed", "seedphrase", "sessiontoken",
    "signingkey", "ssn", "token", "accesstoken",
})
_ISOLATION_MARKERS = frozenset({
    "iscustomerflow", "customerflow", "builderaddressreuse", "isbuilderflow",
})
_BUILDER_ALIASES = frozenset({
    "builder", "builderplane", "builderfee", "builderfeeplane", "intafacedbuilder",
})
_SIDES = {"buy": "sell", "sell": "buy"}
_FRAME_FIELDS = frozenset({
    "now_ms", "mandate", "portfolio_nav_usd", "current_positions_usd",
    "current_venue_notional_usd", "proposed_orders", "lifecycle_events",
})


@dataclass(frozen=True, slots=True)
class FundMandatePolicy:
    mandate_id: str
    restricted_symbols: Collection[str]
    blocked_venues: Collection[str]
    max_single_asset_pct: Decimal
    max_venue_share_pct: Decimal
    max_gross_leverage: Decimal
    allow_shorting: bool = True
    require_three_plane_isolation: bool = True
    builder_account_ids: Collection[str] = ()


@dataclass(frozen=True, slots=True)
class ProposedOrder:
    order_id: str
    venue: str
    symbol: str
    side: str
    notional_usd: Decimal
    reduce_only: bool
    account_id: str
    sleeve: str
    ts_ms: int
    is_customer_flow: bool = False
    builder_address_reuse: bool = False


@dataclass(frozen=True, slots=True)
class OrderLifecycleEvent:
    event_id: str
    order_id: str
    venue: str
    symbol: str
    account_id: str
    sleeve: str
    side: str
    event_type: str
    qty: Decimal
    price: Decimal
    ts_ms: int
    is_internal_cross: bool = False
    is_customer_flow: bool = False
    builder_address_reuse: bool = False
    # Set False on passive fills. An unannotated fill is a proxy for aggression.
    is_aggressive: bool = True


@dataclass(frozen=True, slots=True)
class SurveillanceConfig:
    wash_window_ms: int = 5_000
    wash_price_tol_bp: Decimal = Decimal("1")
    spoof_cancel_ms: int = 1_000
    max_cancel_to_fill_ratio: Decimal = Decimal("20")
    min_cancels: int = 20
    settlement_window_s: int = 60
    close_volume_share_threshold: Decimal = Decimal("0.60")
    builder_account_ids: Collection[str] = ()


class _RejectedEvent(Enum):
    INVALID = auto()
    ISOLATION = auto()
    ISOLATION_WITH_PII = auto()


def _key(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.lower())


def _account_key(value: str) -> str:
    return value.lower() if _ADDRESS.fullmatch(value) else value


def _inspect(value: Mapping, builder_accounts: Collection[str] = (),
             strict_plane: bool = False) -> tuple[bool, bool]:
    """Return (forbidden key, isolation marker) without retaining values."""
    pending = [value]
    visited = set()
    forbidden = breach = False
    while pending:
        current = pending.pop()
        if id(current) in visited:
            continue
        visited.add(id(current))
        if isinstance(current, (list, tuple)):
            pending.extend(item for item in current if isinstance(item, (Mapping, list, tuple)))
            continue
        for field, item in current.items():
            if not isinstance(field, str):
                forbidden = True
                continue
            name = _key(field)
            if name in _ISOLATION_MARKERS and item is not False:
                breach = True
            if name in _FORBIDDEN_KEYS:
                forbidden = True
                continue
            if isinstance(item, str):
                if name == "accountid":
                    breach |= _account_key(item) in builder_accounts or _key(item) in _BUILDER_ALIASES
                if name == "accountplane" or (strict_plane and name == "sleeve"):
                    breach |= _key(item) in _BUILDER_ALIASES
            elif isinstance(item, (Mapping, tuple, list)):
                pending.append(item)
    return forbidden, breach


def _fields(value, model) -> dict | Mapping:
    if isinstance(value, model):
        return {field.name: getattr(value, field.name) for field in fields(model)}
    if not isinstance(value, Mapping):
        raise ValueError("invalid record")
    return value


def _construct(row: Mapping, model):
    try:
        return model(**row)
    except TypeError:
        raise ValueError("invalid record fields") from None


def _identifier(value) -> str:
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise ValueError("expected an opaque identifier")
    return value


def _mask(value: str) -> str:
    return _ADDRESS.sub(lambda match: match[0][:6] + "..." + match[0][-4:], value)


def _venue(value: str) -> str:
    venue = value.lower()
    return "hyperliquid" if venue == "hl" else venue


def _names(values, case) -> frozenset[str]:
    if not isinstance(values, (list, tuple, set, frozenset)):
        raise ValueError("expected a collection of identifiers")
    return frozenset(case(_identifier(value)) for value in values)


def _boolean(value) -> bool:
    if type(value) is not bool:
        raise ValueError("expected a boolean flag")
    return value


def _integer(value, minimum: int, maximum: int) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError("integer outside the supported range")
    return value


def _timestamp(value, now_ms: int = _MAX_EPOCH_MS) -> int:
    return _integer(value, 0, now_ms)


def _decimal(value) -> Decimal:
    if isinstance(value, str) and (len(value) > 96 or not _DECIMAL_TEXT.fullmatch(value)):
        raise ValueError("expected a finite decimal")
    if not (isinstance(value, (Decimal, str)) or type(value) is int):
        raise ValueError("expected a finite decimal")
    try:
        number = Decimal(value)
    except InvalidOperation:
        raise ValueError("expected a finite decimal") from None
    if not number.is_finite():
        raise ValueError("expected a finite decimal")
    parts = number.as_tuple()
    if len(parts.digits) > 38 or parts.exponent < -38 or number.adjusted() > 38:
        raise ValueError("decimal outside the supported precision or scale")
    return number


def _positive(value) -> Decimal:
    number = _decimal(value)
    if number <= 0:
        raise ValueError("expected a positive decimal")
    return number


def _fraction(value) -> Decimal:
    number = _decimal(value)
    if not 0 <= number <= 1:
        raise ValueError("expected a fractional limit between zero and one")
    return number


def _decimal_text(value: Decimal) -> str:
    text = format(value if value else _ZERO, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _ratio(numerator: Decimal | int, denominator: Decimal | int) -> str:
    with localcontext(Context(prec=28)):
        return _decimal_text(Decimal(numerator) / denominator) if denominator else "0"


def _policy(mandate) -> FundMandatePolicy:
    row = _fields(mandate, FundMandatePolicy)
    if _inspect(row)[0]:
        raise ValueError("forbidden mandate fields")
    policy = _construct(row, FundMandatePolicy)
    leverage = _decimal(policy.max_gross_leverage)
    if leverage < 0:
        raise ValueError("gross leverage limit must be nonnegative")
    return replace(
        policy, mandate_id=_identifier(policy.mandate_id),
        restricted_symbols=_names(policy.restricted_symbols, str.upper),
        blocked_venues=_names(policy.blocked_venues, _venue),
        max_single_asset_pct=_fraction(policy.max_single_asset_pct),
        max_venue_share_pct=_fraction(policy.max_venue_share_pct), max_gross_leverage=leverage,
        allow_shorting=_boolean(policy.allow_shorting),
        require_three_plane_isolation=_boolean(policy.require_three_plane_isolation),
        builder_account_ids=_names(policy.builder_account_ids, _account_key),
    )


def _config(cfg) -> SurveillanceConfig:
    row = _fields(SurveillanceConfig() if cfg is None else cfg, SurveillanceConfig)
    if _inspect(row)[0]:
        raise ValueError("forbidden surveillance configuration fields")
    cfg = _construct(row, SurveillanceConfig)
    tolerance = _decimal(cfg.wash_price_tol_bp)
    max_ratio = _decimal(cfg.max_cancel_to_fill_ratio)
    if not 0 <= tolerance <= _BP:
        raise ValueError("invalid wash price tolerance")
    if max_ratio < 0:
        raise ValueError("cancel-to-fill limit must be nonnegative")
    return replace(
        cfg, wash_window_ms=_integer(cfg.wash_window_ms, 0, _MAX_EPOCH_MS),
        wash_price_tol_bp=tolerance, spoof_cancel_ms=_integer(cfg.spoof_cancel_ms, 0, _MAX_EPOCH_MS),
        max_cancel_to_fill_ratio=max_ratio,
        min_cancels=_integer(cfg.min_cancels, 1, _MAX_EPOCH_MS),
        settlement_window_s=_integer(cfg.settlement_window_s, 1, 3_600),
        close_volume_share_threshold=_fraction(cfg.close_volume_share_threshold),
        builder_account_ids=_names(cfg.builder_account_ids, _account_key),
    )


def _exposures(values, case, *, signed: bool) -> dict[str, Decimal]:
    if not isinstance(values, Mapping) or _inspect(values)[0]:
        raise ValueError("invalid portfolio exposures")
    result = {}
    for name, value in values.items():
        name, value = case(_identifier(name)), _decimal(value)
        if name in result or (not signed and value < 0):
            raise ValueError("invalid portfolio exposures")
        result[name] = value
    return result


def _portfolio(nav, positions, venues) -> tuple | None:
    try:
        return (_positive(nav), _exposures(positions, str.upper, signed=True),
                _exposures(venues, _venue, signed=False))
    except ValueError:
        return None


def _pretrade(policy: FundMandatePolicy, portfolio: tuple | None, proposed_order, now_ms: int) -> dict:
    row = _fields(proposed_order, ProposedOrder)
    forbidden, breach = _inspect(row, policy.builder_account_ids, policy.require_three_plane_isolation)
    if breach:
        flags = ["THREE_PLANE_BREACH"]
        if forbidden:
            flags.append("INVALID_ORDER")
        return {"allowed": False, "reduce_only": row.get("reduce_only") is True,
                "flags": flags}
    if forbidden:
        raise ValueError("forbidden order fields")
    order = _construct(row, ProposedOrder)
    venue, symbol = _venue(_identifier(order.venue)), _identifier(order.symbol).upper()
    side = _identifier(order.side).lower()
    if side not in _SIDES:
        raise ValueError("invalid order side")
    _identifier(order.account_id)
    _identifier(order.sleeve)
    order_id = _identifier(order.order_id)
    _timestamp(order.ts_ms, now_ms)
    reduce_only = _boolean(order.reduce_only)
    notional = _positive(order.notional_usd)
    flags = []
    if symbol in policy.restricted_symbols:
        flags.append("RESTRICTED_SYMBOL")
    if venue in policy.blocked_venues:
        flags.append("BLOCKED_VENUE")

    if portfolio is None:
        flags.append("INVALID_PORTFOLIO")
    else:
        nav, positions, venues = portfolio
        before = positions.get(symbol, _ZERO)
        after = before + (notional if side == "buy" else -notional)
        gross_after = sum(map(abs, positions.values()), _ZERO) - abs(before) + abs(after)
        # Venue gross is unsigned. Openings reserve full notional at the
        # execution venue. Apply a reduction only against available venue gross.
        venue_before = venues.get(venue, _ZERO)
        venue_after = max(_ZERO, venue_before - notional) if reduce_only else venue_before + notional
        venue_total = sum(venues.values(), _ZERO) - venue_before + venue_after
        if not policy.allow_shorting and after < min(_ZERO, before):
            flags.append("SHORTING_DISALLOWED")
        if abs(after) > nav * policy.max_single_asset_pct:
            flags.append("SINGLE_ASSET_CONCENTRATION_BREACH")
        if venue_after > venue_total * policy.max_venue_share_pct:
            flags.append("VENUE_CONCENTRATION_BREACH")
        if gross_after > nav * policy.max_gross_leverage:
            flags.append("GROSS_LEVERAGE_BREACH")
    return {"order_id": _mask(order_id), "venue": _mask(venue), "symbol": _mask(symbol),
            "allowed": reduce_only or not flags, "reduce_only": reduce_only, "flags": flags}


def evaluate_pretrade_mandate(
    mandate: FundMandatePolicy | Mapping, portfolio_nav_usd, current_positions_usd: Mapping,
    current_venue_notional_usd: Mapping, proposed_order: ProposedOrder | Mapping, now_ms: int,
) -> dict:
    """Evaluate one proposal using signed asset exposures and unsigned venue gross.

    Venue share is projected venue gross divided by total projected venue gross.
    Known builder accounts and explicit firewall markers always block. Strict
    isolation additionally reserves builder-plane names in the sleeve field.
    """
    with localcontext(_ARITHMETIC):
        return _pretrade(_policy(mandate), _portfolio(portfolio_nav_usd, current_positions_usd,
                         current_venue_notional_usd), proposed_order, _timestamp(now_ms))


def _event(row: Mapping, now_ms: int) -> OrderLifecycleEvent:
    event = _construct(row, OrderLifecycleEvent)
    venue, side = _venue(_identifier(event.venue)), _identifier(event.side).lower()
    event_type = _identifier(event.event_type).upper()
    internal = _boolean(event.is_internal_cross)
    if (side not in _SIDES or event_type not in {"NEW", "CANCEL", "FILL"}
            or (venue == "internal_cross" and not internal)):
        raise ValueError("invalid lifecycle event")
    return replace(
        event, event_id=_identifier(event.event_id), order_id=_identifier(event.order_id),
        venue=venue, symbol=_identifier(event.symbol).upper(), side=side, event_type=event_type,
        account_id=_account_key(_identifier(event.account_id)), sleeve=_identifier(event.sleeve),
        qty=_positive(event.qty), price=_positive(event.price), ts_ms=_timestamp(event.ts_ms, now_ms),
        is_aggressive=_boolean(event.is_aggressive),
    )


def _rows(values, name: str) -> Sequence:
    if not isinstance(values, (list, tuple)):
        raise ValueError(f"{name} must be a list or tuple")
    return values


def _screen_event(raw, now_ms: int, builder_accounts: Collection[str]) -> OrderLifecycleEvent | _RejectedEvent:
    if isinstance(raw, _RejectedEvent):
        return raw
    try:
        row = _fields(raw, OrderLifecycleEvent)
        forbidden, breach = _inspect(row, builder_accounts, strict_plane=True)
        if breach:
            return _RejectedEvent.ISOLATION_WITH_PII if forbidden else _RejectedEvent.ISOLATION
        if forbidden:
            return _RejectedEvent.INVALID
        return _event(row, now_ms)
    except ValueError:
        return _RejectedEvent.INVALID


def _ingest(raw_events: Sequence, now_ms: int, cfg: SurveillanceConfig) -> tuple[list, list, list]:
    external = {}
    conflicts = set()
    alerts, rejections = [], []
    for raw in _rows(raw_events, "lifecycle_events"):
        event = _screen_event(raw, now_ms, cfg.builder_account_ids)
        if isinstance(event, _RejectedEvent):
            if event != _RejectedEvent.INVALID:
                alerts.append({"code": "THREE_PLANE_AUDIT_BREACH", "severity": "CRIT"})
            if event != _RejectedEvent.ISOLATION:
                rejections.append({"source": "lifecycle_event", "code": "INVALID_EVENT"})
            continue
        if event.event_id in external and external[event.event_id] != event:
            conflicts.add(event.event_id)
        external[event.event_id] = event
    rejections.extend({"source": "lifecycle_event", "code": "CONFLICTING_EVENT_ID"} for _ in conflicts)
    tape = [event for event_id, event in external.items()
            if event_id not in conflicts and not event.is_internal_cross]
    # At the same timestamp, a NEW can precede its CANCEL. Raw arrival order
    # never decides whether an alert fires.
    tape.sort(key=lambda event: (event.ts_ms, event.event_type != "NEW", event.event_id))
    return tape, alerts, rejections


def _market(event: OrderLifecycleEvent) -> tuple[str, str]:
    return event.venue, event.symbol


def _order_key(event: OrderLifecycleEvent) -> tuple[str, str, str, str]:
    return event.venue, event.symbol, event.account_id, event.order_id


def _alert(code: str, venue: str, symbol: str, events: Sequence[OrderLifecycleEvent], **evidence) -> dict:
    return {"code": code, "severity": "REVIEW", "venue": _mask(venue), "symbol": _mask(symbol),
            "event_ids": [_mask(event.event_id) for event in events], **evidence}


def _wash_trades(fills: list[OrderLifecycleEvent], cfg: SurveillanceConfig) -> list[dict]:
    recent = defaultdict(deque)
    alerts = []
    for fill in fills:
        market = _market(fill)
        own = recent[(*market, fill.side)]
        opposite = recent[(*market, _SIDES[fill.side])]
        cutoff = fill.ts_ms - cfg.wash_window_ms
        while opposite and opposite[0].ts_ms < cutoff:
            opposite.popleft()
        while own and own[0].ts_ms < cutoff:
            own.popleft()
        for peer in opposite:
            difference_bp = abs(fill.price - peer.price) * _BP
            if difference_bp <= min(fill.price, peer.price) * cfg.wash_price_tol_bp:
                alerts.append(_alert("WASH_TRADE_ALERT", *market, (peer, fill),
                                     matched_qty=_decimal_text(min(fill.qty, peer.qty))))
        own.append(fill)
    return alerts


def _spoofing(tape: list[OrderLifecycleEvent], fills: list[OrderLifecycleEvent],
              cfg: SurveillanceConfig) -> tuple[list[dict], str]:
    placements, fill_times = {}, defaultdict(list)
    cancel_counts, fill_counts = Counter(), Counter(fill.venue for fill in fills)
    fill_evidence = defaultdict(list)
    for fill in fills:
        key = (*_market(fill), fill.side)
        fill_times[key].append(fill.ts_ms)
        fill_evidence[key].append(fill)
    alerts = []
    for event in tape:
        if event.event_type == "NEW":
            placements[_order_key(event)] = event
        if event.event_type != "CANCEL":
            continue
        cancel_counts[event.venue] += 1
        placed = placements.pop(_order_key(event), None)
        if placed is None or event.side != placed.side or event.ts_ms - placed.ts_ms > cfg.spoof_cancel_ms:
            continue
        market = _market(event)
        key = (*market, _SIDES[event.side])
        stamps = fill_times[key]
        index = bisect_left(stamps, placed.ts_ms)
        while index < len(stamps) and stamps[index] <= event.ts_ms + cfg.spoof_cancel_ms:
            fill = fill_evidence[key][index]
            if _order_key(fill) != _order_key(placed):
                alerts.append(_alert("SPOOFING_LAYER_ALERT", *market, (placed, event, fill),
                                     trigger="rapid_pull", cancel_latency_ms=event.ts_ms - placed.ts_ms))
                break
            index += 1
    for venue, count in sorted(cancel_counts.items()):
        fills_at_venue = fill_counts[venue]
        if count >= cfg.min_cancels and count > max(1, fills_at_venue) * cfg.max_cancel_to_fill_ratio:
            alerts.append({"code": "SPOOFING_LAYER_ALERT", "severity": "REVIEW", "venue": _mask(venue),
                           "trigger": "cancel_to_fill_ratio", "cancels": count, "fills": fills_at_venue,
                           "cancel_to_fill_ratio": _ratio(count, max(1, fills_at_venue))})
    return alerts, _ratio(sum(cancel_counts.values()), max(1, len(fills)))


def _marking_close(fills: list[OrderLifecycleEvent], now_ms: int, cfg: SurveillanceConfig) -> list[dict]:
    totals, bursts = defaultdict(Decimal), defaultdict(list)
    for fill in fills:
        settlement = (fill.ts_ms // _HOUR_MS + 1) * _HOUR_MS
        if fill.venue != "hyperliquid" or settlement > now_ms:
            continue
        key = (*_market(fill), settlement)
        totals[key] += fill.qty * fill.price
        if fill.is_aggressive and settlement - fill.ts_ms <= cfg.settlement_window_s * 1_000:
            bursts[(*key, fill.side)].append(fill)
    alerts = []
    for (venue, symbol, settlement, side), burst in sorted(bursts.items()):
        if len(burst) < 2:
            continue
        total = totals[venue, symbol, settlement]
        volume = sum((fill.qty * fill.price for fill in burst), _ZERO)
        if volume > total * cfg.close_volume_share_threshold:
            alerts.append(_alert("MARKING_THE_CLOSE_ALERT", venue, symbol, burst, side=side,
                                 settlement_ms=settlement, volume_share=_ratio(volume, total)))
    return alerts


def _surveillance(lifecycle_events: Sequence, now_ms: int, cfg: SurveillanceConfig) -> dict:
    tape, alerts, rejections = _ingest(lifecycle_events, now_ms, cfg)
    fills = [event for event in tape if event.event_type == "FILL"]
    alerts.extend(_wash_trades(fills, cfg))
    spoofing, ratio = _spoofing(tape, fills, cfg)
    alerts.extend(spoofing)
    alerts.extend(_marking_close(fills, now_ms, cfg))
    return {"alerts": alerts, "cancel_to_fill_ratio": ratio,
            "rejections": sorted(rejections, key=lambda row: row["code"])}


def run_market_abuse_surveillance(
    lifecycle_events: Sequence[OrderLifecycleEvent | Mapping], now_ms: int,
    cfg: SurveillanceConfig | Mapping | None = None,
) -> dict:
    """Scan one observed tape. Rapid pulls pair with opposite fills from NEW
    through one cancel window after CANCEL. Close bursts require two or more
    aggressive same-side fills in the final window of a completed HL UTC hour.
    """
    with localcontext(_ARITHMETIC):
        return _surveillance(lifecycle_events, _timestamp(now_ms), _config(cfg))


def _canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def build_compliance_snapshot(
    mandate, portfolio_nav_usd, current_positions_usd, current_venue_notional_usd,
    proposed_orders, lifecycle_events, now_ms: int, cfg: SurveillanceConfig | Mapping | None = None,
) -> dict:
    """Build a viewer-safe report. Proposals are independent what-if decisions
    against the supplied exposures. Refresh exposures when orders are reserved.
    """
    with localcontext(_ARITHMETIC):
        now_ms = _timestamp(now_ms)
        policy, cfg = _policy(mandate), _config(cfg)
        builder_accounts = policy.builder_account_ids | cfg.builder_account_ids
        policy = replace(policy, builder_account_ids=builder_accounts)
        cfg = replace(cfg, builder_account_ids=builder_accounts)
        portfolio = _portfolio(portfolio_nav_usd, current_positions_usd, current_venue_notional_usd)
        posttrade = _surveillance(lifecycle_events, now_ms, cfg)
        rejections, alerts = posttrade["rejections"], posttrade["alerts"]
        if portfolio is None:
            rejections.append({"source": "portfolio", "code": "INVALID_PORTFOLIO"})
        decisions = []
        blocked = pretrade_breaches = 0
        for order in _rows(proposed_orders, "proposed_orders"):
            try:
                decision = _pretrade(policy, portfolio, order, now_ms)
            except ValueError:
                # Only an explicit boolean flag establishes a claimed reduction.
                try:
                    reduce_only = _fields(order, ProposedOrder).get("reduce_only") is True
                except ValueError:
                    reduce_only = False
                decision = {"allowed": False, "reduce_only": reduce_only, "flags": ["INVALID_ORDER"]}
            if "INVALID_ORDER" in decision["flags"]:
                rejections.append({"source": "proposed_order", "code": "INVALID_ORDER"})
            blocked += not decision["allowed"] and not decision["reduce_only"]
            pretrade_breaches += "THREE_PLANE_BREACH" in decision["flags"]
            decisions.append(decision)
        counts = Counter(alert["code"] for alert in alerts)
        breaches = pretrade_breaches + counts["THREE_PLANE_AUDIT_BREACH"]
        verdict = "CLEAR"
        if breaches:
            verdict = "ESCALATE_CRIT"
        elif rejections or alerts or any(decision["flags"] for decision in decisions):
            verdict = "REVIEW_REQUIRED"
        snapshot = {
            "schema": SCHEMA, "now_ms": now_ms, "mandate_id": _mask(policy.mandate_id),
            "paper_shadow_only": PAPER_SHADOW_ONLY, "live_order_capable": LIVE_ORDER_CAPABLE,
            "pretrade_decisions": decisions, "surveillance_alerts": alerts, "rejections": rejections,
            # W62 A10 (I-6): an affirmative attestation, true only when every row WAS checked for three-plane isolation
            # (policy.require_three_plane_isolation) and none breached; consumers treat a missing value as not isolated.
            "three_plane_isolated": policy.require_three_plane_isolation is True and breaches == 0,
            "summary": {
                "compliance_verdict": verdict, "blocked_openings": blocked,
                "wash_alerts": counts["WASH_TRADE_ALERT"], "spoofing_alerts": counts["SPOOFING_LAYER_ALERT"],
                "marking_close_alerts": counts["MARKING_THE_CLOSE_ALERT"], "three_plane_breaches": breaches,
                "cancel_to_fill_ratio": posttrade["cancel_to_fill_ratio"], "rejections": len(rejections),
            },
        }
        snapshot["snapshot_sha256"] = sha256(_canonical(snapshot)).hexdigest()
        return snapshot


def verify_compliance_snapshot(snapshot: Mapping) -> bool:
    """Check the schema and canonical content digest."""
    if not isinstance(snapshot, Mapping) or snapshot.get("schema") != SCHEMA:
        return False
    body = dict(snapshot)
    digest = body.pop("snapshot_sha256", None)
    try:
        encoded = _canonical(body)
    except (ValueError, TypeError, RecursionError):
        return False
    return digest == sha256(encoded).hexdigest()


def compliance_digest_series(frames: Sequence[Mapping], cfg: SurveillanceConfig | Mapping | None = None) -> list[int]:
    """Return one replay digest per frame. Lifecycle batches accumulate and
    portfolios and proposals are frame-local. Invalid envelopes emit zero and
    leave the tape and watermark intact. Future-dated rows stay quarantined.
    """
    cfg = _config(cfg)
    digests, tape = [], []
    watermark = 0
    for frame in frames:
        try:
            if not isinstance(frame, Mapping) or frame.keys() != _FRAME_FIELDS:
                raise ValueError("invalid replay frame")
            now_ms = _integer(frame.get("now_ms"), watermark, _MAX_EPOCH_MS)
            policy = _policy(frame["mandate"])
            builder_accounts = policy.builder_account_ids | cfg.builder_account_ids
            batch = [_screen_event(raw, now_ms, builder_accounts)
                     for raw in _rows(frame["lifecycle_events"], "lifecycle_events")]
            snapshot = build_compliance_snapshot(
                policy, frame["portfolio_nav_usd"], frame["current_positions_usd"],
                frame["current_venue_notional_usd"], frame["proposed_orders"], tape + batch, now_ms, cfg,
            )
        except (KeyError, ValueError):
            digests.append(0)
            continue
        watermark = now_ms
        tape.extend(batch)
        digests.append(int(snapshot["snapshot_sha256"], 16))
    return digests


# ---------------------------------------------------------------------------
# Wave 30-A Opt-In Hooks: O4 Manipulation Radar, Self-Trade & Hard Line 1 Mesh Overlay
# ---------------------------------------------------------------------------

PROHIBITS_PRICE_PUSHING = True
APEX_SELF_DEFENCE_NO_HOLD = "APEX_SELF_DEFENCE_NO_HOLD"
_HARD_LINE_1_CODES = frozenset({
    "PRICE_PUSHING",
    "ORACLE_MANIPULATION",
    "WASH_VOLUME_ATTEMPT",
    "SPOOFING_ATTEMPT",
    "BUNDLED_LAUNCH_DECEPTION",
    "HARD_LINE_1_BREACH",
})
_MESH_DEFCON_LEVELS = frozenset({
    "DEFCON_5_NOMINAL",
    "DEFCON_4_GUARDED",
    "DEFCON_3_ELEVATED",
    "DEFCON_2_SEVERE",
    "DEFCON_1_LOCKDOWN",
})


def evaluate_mesh_surveillance_overlay(
    compliance_snapshot: Mapping,
    *,
    o4_manipulation_alerts: Sequence[Mapping] = (),
    self_trade_prevented_events: Sequence[Mapping] = (),
    hard_line_1_flags: Sequence[str] = (),
    blocked_venues: Collection[str] = (),
) -> dict:
    """Opt-in Wave 30-A hook: fuse compliance surveillance with O4 radar, STP, and Hard Line 1."""
    if not verify_compliance_snapshot(compliance_snapshot):
        raise ValueError("compliance snapshot failed canonical verification")
    if _inspect(compliance_snapshot)[0]:
        raise ValueError("forbidden fields in compliance snapshot")
    if not isinstance(o4_manipulation_alerts, (list, tuple)):
        raise ValueError("o4_manipulation_alerts must be a list or tuple")
    if not isinstance(self_trade_prevented_events, (list, tuple)):
        raise ValueError("self_trade_prevented_events must be a list or tuple")
    if not isinstance(hard_line_1_flags, (list, tuple)):
        raise ValueError("hard_line_1_flags must be a list or tuple")

    summary = compliance_snapshot["summary"]
    wash_alerts = int(summary["wash_alerts"])
    spoofing_alerts = int(summary["spoofing_alerts"])
    marking_close_alerts = int(summary["marking_close_alerts"])
    three_plane_breaches = int(summary["three_plane_breaches"])
    rejections = int(summary["rejections"])

    o4_venues: set[str] = set()
    o4_symbols: set[str] = set()
    o4_rows: list[dict] = []
    for raw in o4_manipulation_alerts:
        if not isinstance(raw, Mapping):
            raise ValueError("each O4 manipulation alert must be a mapping")
        if _inspect(raw)[0]:
            raise ValueError("forbidden field in O4 manipulation alert")
        active = raw.get("active", True)
        if type(active) is not bool:
            raise ValueError("O4 alert active flag must be bool")
        if not active:
            continue
        v = _venue(_identifier(raw.get("venue", "hyperliquid")))
        sym = _identifier(raw.get("symbol", "UNKNOWN")).upper()
        code = _identifier(raw.get("code", APEX_SELF_DEFENCE_NO_HOLD)).upper()
        o4_venues.add(v)
        o4_symbols.add(sym)
        o4_rows.append({"venue": _mask(v), "symbol": _mask(sym), "code": code, "action": APEX_SELF_DEFENCE_NO_HOLD})

    stp_count = 0
    stp_venues: set[str] = set()
    for raw in self_trade_prevented_events:
        if not isinstance(raw, Mapping):
            raise ValueError("each self-trade prevention event must be a mapping")
        if _inspect(raw)[0]:
            raise ValueError("forbidden field in self-trade prevention event")
        cnt = _integer(raw.get("count", 1), 1, _MAX_EPOCH_MS)
        stp_count += cnt
        if "venue" in raw:
            stp_venues.add(_venue(_identifier(raw["venue"])))

    hl1_flags: list[str] = []
    for flag in hard_line_1_flags:
        code = _identifier(flag).upper()
        if code not in _HARD_LINE_1_CODES:
            raise ValueError(f"unknown Hard Line 1 flag: {code!r}")
        hl1_flags.append(code)

    blocked = _names(blocked_venues, _venue)
    alert_venues = {
        _venue(str(a["venue"]))
        for a in compliance_snapshot.get("surveillance_alerts", ())
        if isinstance(a, Mapping) and isinstance(a.get("venue"), str) and a["venue"].strip()
    }
    quarantined = sorted(blocked | o4_venues | (alert_venues if (wash_alerts or spoofing_alerts or marking_close_alerts) else set()))
    hl1_breach = bool(hl1_flags or wash_alerts > 0 or spoofing_alerts > 0 or marking_close_alerts > 0)

    return {
        "pillar": "compliance_surveillance",
        "source_schema": SCHEMA,
        "timestamp_ms": int(compliance_snapshot["now_ms"]),
        "compliance_verdict": str(summary["compliance_verdict"]),
        "wash_alerts": wash_alerts,
        "spoofing_alerts": spoofing_alerts,
        "marking_close_alerts": marking_close_alerts,
        "three_plane_breaches": three_plane_breaches,
        "rejections": rejections,
        "o4_manipulation_active": bool(o4_rows),
        "o4_alerts": o4_rows,
        "o4_attacked_venues": sorted(_mask(v) for v in o4_venues),
        "o4_attacked_symbols": sorted(_mask(s) for s in o4_symbols),
        "self_trade_prevented_count": stp_count,
        "self_trade_venues": sorted(_mask(v) for v in stp_venues),
        "hard_line_1_flags": sorted(set(hl1_flags)),
        "hard_line_1_breach": hl1_breach,
        "prohibits_price_pushing": PROHIBITS_PRICE_PUSHING,
        "quarantined_venues": [_mask(v) for v in quarantined],
        "reduce_only_always_allowed": True,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
    }


def screen_order_with_risk_mesh(
    mandate: FundMandatePolicy | Mapping,
    portfolio_nav_usd,
    current_positions_usd: Mapping,
    current_venue_notional_usd: Mapping,
    proposed_order: ProposedOrder | Mapping,
    now_ms: int,
    *,
    quarantined_venues: Collection[str] = (),
    o4_attacked_symbols: Collection[str] = (),
    mesh_defcon: str = "DEFCON_5_NOMINAL",
) -> dict:
    """Opt-in Wave 30-A hook: pre-trade mandate screen overlaid with mesh quarantine & O4 defence.

    Legitimate APEX risk reductions (`reduce_only=True`, no `THREE_PLANE_BREACH`) are NEVER blocked.
    """
    if not isinstance(mesh_defcon, str) or mesh_defcon not in _MESH_DEFCON_LEVELS:
        raise ValueError(f"unknown mesh_defcon: {mesh_defcon!r}")
    q_venues = _names(quarantined_venues, _venue)
    o4_syms = _names(o4_attacked_symbols, str.upper)
    base = evaluate_pretrade_mandate(
        mandate, portfolio_nav_usd, current_positions_usd, current_venue_notional_usd, proposed_order, now_ms,
    )
    flags = list(base["flags"])
    if "THREE_PLANE_BREACH" in flags:
        return {**base, "mesh_defcon": mesh_defcon, "flags": flags}

    venue = _venue(str(base.get("venue", ""))) if base.get("venue") else ""
    symbol = str(base.get("symbol", "")).upper()
    if venue in q_venues and "MESH_QUARANTINED_VENUE" not in flags:
        flags.append("MESH_QUARANTINED_VENUE")
    if symbol in o4_syms and APEX_SELF_DEFENCE_NO_HOLD not in flags:
        flags.append(APEX_SELF_DEFENCE_NO_HOLD)
    if mesh_defcon == "DEFCON_1_LOCKDOWN" and "MESH_DEFCON_1_LOCKDOWN" not in flags:
        flags.append("MESH_DEFCON_1_LOCKDOWN")

    reduce_only = bool(base["reduce_only"])
    allowed = True if reduce_only else (base["allowed"] and not (
        "MESH_QUARANTINED_VENUE" in flags
        or APEX_SELF_DEFENCE_NO_HOLD in flags
        or "MESH_DEFCON_1_LOCKDOWN" in flags
    ))
    return {
        **base,
        "allowed": allowed,
        "risk_reduction_exempt": reduce_only,
        "mesh_defcon": mesh_defcon,
        "flags": flags,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write an offline compliance surveillance sample")
    parser.add_argument("--offline-sample", action="store_true", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)

    from apex.fsutil import write_durable

    policy = FundMandatePolicy("sample-fund", ("FROZEN",), (), Decimal("0.25"), Decimal(1), Decimal(2))
    proposal = ProposedOrder("sample-proposal", "hyperliquid", "FROZEN", "buy", Decimal(100),
                             False, "sample-prop", "sample-mm", 10)
    fills = [OrderLifecycleEvent(f"sample-fill-{side}", f"sample-order-{side}", "hyperliquid", "BTC",
                                 f"sample-prop-{side}", "sample-mm", side, "FILL", Decimal(1), Decimal(100), 20)
             for side in _SIDES]
    report = build_compliance_snapshot(policy, Decimal(10_000), {}, {}, [proposal], fills, 20)
    write_durable(args.out, _canonical(report) + b"\n", backup=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
