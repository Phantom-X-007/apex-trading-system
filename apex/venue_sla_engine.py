"""Offline venue SLA telemetry and advisory failover planning."""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from decimal import Context, Decimal, InvalidOperation, ROUND_DOWN, ROUND_HALF_EVEN, localcontext
from pathlib import Path
from tempfile import NamedTemporaryFile

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
SCHEMA = "apex.venue_sla.v1"

PRIMARY = "PRIMARY"
DEGRADED = "DEGRADED"
REDUCE_ONLY = "REDUCE_ONLY"
CIRCUIT_OPEN = "CIRCUIT_OPEN"
_STATES = (PRIMARY, DEGRADED, REDUCE_ONLY, CIRCUIT_OPEN)
_THRESHOLDS = (Decimal(80), Decimal(55), Decimal(30))
_CONTEXT = Context(prec=80, rounding=ROUND_HALF_EVEN)
_ZERO = Decimal(0)
_HUNDRED = Decimal(100)
_SCORE_STEP = Decimal("0.01")
_WEIGHT_STEP = Decimal("0.0001")
_WEIGHT_UNITS = 10_000
_ADDRESS = re.compile(r"0x[0-9a-f]{40,}", re.IGNORECASE | re.ASCII)
_FORBIDDEN = (
    "apikey", "private", "secret", "token", "password", "passphrase", "credential",
    "authorization", "mnemonic", "seed", "customer", "cookie", "bearer",
    "accesskey", "authkey", "encryptionkey", "sessionkey", "signingkey", "sshkey", "walletkey",
)


def _integer(value: object, field: str, *, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        raise ValueError(f"{field} must be an integer >= {minimum}")
    return value


def _decimal(value: object, field: str, *, signed: bool = False) -> Decimal:
    if type(value) not in (Decimal, str, int):
        raise ValueError(f"{field} must be an exact decimal")
    try:
        number = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError(f"{field} must be an exact decimal") from exc
    if not number.is_finite() or (not signed and number < 0):
        raise ValueError(f"{field} is outside its finite range")
    if number.is_zero():
        return _ZERO
    # This bound leaves room for exact percentile interpolation in the local
    # context and limits fixed-point serialization of malformed measurements.
    if number.adjusted() > 29 or number.as_tuple().exponent < -30:
        raise ValueError(f"{field} exceeds supported decimal precision")
    return number.normalize(_CONTEXT.copy())


@dataclass(frozen=True)
class VenueSLAConfig:
    window_ms: int = 60_000
    stale_after_ms: int = 15_000
    ws_disconnect_grace_ms: int = 5_000
    cooldown_ms: int = 30_000
    recovery_hysteresis_pts: Decimal = Decimal(8)
    max_single_venue_weight: Decimal = Decimal("0.65")

    def __post_init__(self) -> None:
        _integer(self.window_ms, "window_ms", minimum=1)
        _integer(self.stale_after_ms, "stale_after_ms")
        _integer(self.ws_disconnect_grace_ms, "ws_disconnect_grace_ms")
        _integer(self.cooldown_ms, "cooldown_ms")
        buffer = _decimal(self.recovery_hysteresis_pts, "recovery_hysteresis_pts")
        cap = _decimal(self.max_single_venue_weight, "max_single_venue_weight")
        if buffer > 20 or not _WEIGHT_STEP <= cap <= 1:
            raise ValueError("recovery buffer must be <=20 and weight cap must be in [0.0001, 1]")
        object.__setattr__(self, "recovery_hysteresis_pts", buffer)
        object.__setattr__(self, "max_single_venue_weight", cap)


@dataclass(frozen=True)
class VenueProbeSample:
    """One timestamped probe. Counts are per-probe deltas."""

    venue: str
    timestamp_ms: int
    rest_rtt_ms: Decimal | str | int
    ws_rtt_ms: Decimal | str | int
    order_ack_ms: Decimal | str | int
    quote_age_ms: Decimal | str | int
    clock_skew_ms: Decimal | str | int
    seq_gaps: int
    orders_sent: int
    orders_rejected: int
    rate_limit_used_pct: Decimal | str | int
    ws_connected: bool


@dataclass(frozen=True)
class VenueSLA:
    venue: str
    now_ms: int
    sample_count: int = 0
    latest_probe_ms: int | None = None
    rest_rtt_p50_ms: Decimal | None = None
    rest_rtt_p95_ms: Decimal | None = None
    rest_rtt_p99_ms: Decimal | None = None
    ws_rtt_p50_ms: Decimal | None = None
    ws_rtt_p95_ms: Decimal | None = None
    ws_rtt_p99_ms: Decimal | None = None
    order_ack_p50_ms: Decimal | None = None
    order_ack_p95_ms: Decimal | None = None
    order_ack_p99_ms: Decimal | None = None
    reject_rate_pct: Decimal | None = None
    max_quote_age_ms: Decimal | None = None
    max_abs_clock_skew_ms: Decimal | None = None
    total_seq_gaps: int | None = None
    ws_uptime_pct: Decimal | None = None
    rate_limit_headroom_pct: Decimal | None = None
    rate_limit_used_pct: Decimal | None = None
    score: Decimal = Decimal("0.00")
    penalties: Mapping[str, Decimal] | None = None
    asymmetric_exec_degradation: bool = False
    critical_faults: tuple[str, ...] = ()
    reduce_only_faults: tuple[str, ...] = ()
    degradation_faults: tuple[str, ...] = ()


@dataclass(frozen=True)
class PriorVenueState:
    state: str
    last_transition_ms: int


@dataclass(frozen=True)
class VenueRoute:
    state: str
    last_transition_ms: int
    new_risk_weight: Decimal
    new_risk_allowed: bool
    reduce_only_allowed: bool
    emergency_flatten_required: bool
    reasons: tuple[str, ...]

    @property
    def transition(self) -> PriorVenueState:
        return PriorVenueState(self.state, self.last_transition_ms)


@dataclass(frozen=True)
class FailoverPlan:
    venues: Mapping[str, VenueRoute]
    global_routing_halt: bool
    weight_cap_infeasible: bool


_PROBE_FIELDS = frozenset(VenueProbeSample.__dataclass_fields__)


def _check_keys(keys: Iterable[object]) -> None:
    for key in keys:
        if not isinstance(key, str):
            raise ValueError("invalid field name")
        normalized = re.sub(r"[^a-z0-9]", "", key.lower())
        if normalized in {"key", "pwd", "auth"} or any(marker in normalized for marker in _FORBIDDEN):
            raise ValueError("forbidden private or secret key")


def _venue_label(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("venue must be a nonempty string")

    def mask(match: re.Match[str]) -> str:
        digest = hashlib.sha256(match[0].lower().encode("ascii")).hexdigest()
        return f"[address:{digest}]"

    return _ADDRESS.sub(mask, value.strip())


def _validated_probe(row: Mapping, venue: str, timestamp_ms: int) -> VenueProbeSample:
    if row.keys() != _PROBE_FIELDS:
        raise ValueError("probe fields do not match the telemetry schema")
    decimals = {}
    for name in ("rest_rtt_ms", "ws_rtt_ms", "order_ack_ms", "quote_age_ms", "clock_skew_ms",
                 "rate_limit_used_pct"):
        decimals[name] = _decimal(row[name], name, signed=name == "clock_skew_ms")
    counts = {name: _integer(row[name], name) for name in ("seq_gaps", "orders_sent", "orders_rejected")}
    if counts["orders_rejected"] > counts["orders_sent"] or decimals["rate_limit_used_pct"] > 100:
        raise ValueError("probe counters or utilization are outside their range")
    if type(row["ws_connected"]) is not bool:
        raise ValueError("ws_connected must be boolean")
    return VenueProbeSample(venue=venue, timestamp_ms=timestamp_ms, **decimals, **counts,
                            ws_connected=row["ws_connected"])


def _percentiles(numbers: Iterable[Decimal]) -> tuple[Decimal, ...]:
    ordered = sorted(numbers)
    values = []
    for quantile in (Decimal("0.50"), Decimal("0.95"), Decimal("0.99")):
        rank = Decimal(len(ordered) - 1) * quantile
        lower = int(rank)
        fraction = rank - lower
        upper = min(lower + 1, len(ordered) - 1)
        values.append(ordered[lower] + (ordered[upper] - ordered[lower]) * fraction)
    return tuple(values)


def _latest_ws_faults(rows: Sequence[VenueProbeSample], now_ms: int, grace_ms: int) -> tuple[str | None, str | None]:
    if rows[-1].ws_connected:
        return None, None
    # Walk the current outage backwards. Without a connected probe in the
    # window there is no evidence that this outage is still within its grace.
    first_disconnected_ms = rows[-1].timestamp_ms
    for row in reversed(rows[:-1]):
        if row.ws_connected:
            if now_ms - first_disconnected_ms < grace_ms:
                return None, "ws_disconnected"
            break
        first_disconnected_ms = row.timestamp_ms
    return "ws_disconnect_grace_expired", None


def _summarize(venue: str, rows: Sequence[VenueProbeSample], now_ms: int,
               config: VenueSLAConfig) -> VenueSLA:
    rest = _percentiles(row.rest_rtt_ms for row in rows)
    ws = _percentiles(row.ws_rtt_ms for row in rows)
    ack = _percentiles(row.order_ack_ms for row in rows)
    orders = sum(row.orders_sent for row in rows)
    rejected = sum(row.orders_rejected for row in rows)
    reject_rate = _HUNDRED * Decimal(rejected) / orders if orders else _ZERO
    freshness = max(row.quote_age_ms for row in rows)
    skew = max(row.clock_skew_ms.copy_abs() for row in rows)
    gaps = sum(row.seq_gaps for row in rows)
    uptime = _HUNDRED * Decimal(sum(row.ws_connected for row in rows)) / len(rows)
    utilization = max(row.rate_limit_used_pct for row in rows)
    penalties = {
        "latency": (min(10, max(_ZERO, rest[1] - 100) / 100)
                    + min(10, max(_ZERO, ws[1] - 100) / 100)
                    + min(15, max(_ZERO, ack[1] - 250) / 100)),
        "reliability": min(25, reject_rate * 3 + (_HUNDRED - uptime) / 5),
        "feed_integrity": min(20, max(_ZERO, freshness - 250) / 200 + Decimal(gaps) * 2),
        "rate_limit": min(10, max(_ZERO, utilization - 70) / 3),
        "clock_skew": min(10, max(_ZERO, skew - 100) / 490),
    }
    penalties = {name: Decimal(value).quantize(_SCORE_STEP) for name, value in penalties.items()}
    score = _HUNDRED - sum(penalties.values(), _ZERO)
    stale = now_ms - rows[-1].timestamp_ms > config.stale_after_ms
    critical_ws, reduce_ws = _latest_ws_faults(rows, now_ms, config.ws_disconnect_grace_ms)
    feed_healthy = rows[-1].ws_connected and ws[1] <= 500 and freshness <= 1000 and not gaps
    asymmetric = feed_healthy and (ack[1] > 1500 or reject_rate > 5 or utilization >= 90)
    critical = tuple(name for name, active in (
        ("stale_probe", stale), ("critical_clock_skew", skew >= 5000),
        (critical_ws, critical_ws is not None),
    ) if active)
    reductions = tuple(name for name, active in (
        ("asymmetric_exec_degradation", asymmetric), ("rate_limit_saturated", utilization >= 90),
        (reduce_ws, reduce_ws is not None),
    ) if active)
    degraded = tuple(name for name, active in (
        ("elevated_latency", rest[1] > 500 or ws[1] > 500 or ack[1] > 750),
        ("elevated_clock_skew", skew >= 1000),
        ("feed_integrity_degraded", freshness > 1000 or gaps > 0),
    ) if active)
    return VenueSLA(
        venue=venue, now_ms=now_ms, sample_count=len(rows), latest_probe_ms=rows[-1].timestamp_ms,
        rest_rtt_p50_ms=rest[0], rest_rtt_p95_ms=rest[1], rest_rtt_p99_ms=rest[2],
        ws_rtt_p50_ms=ws[0], ws_rtt_p95_ms=ws[1], ws_rtt_p99_ms=ws[2],
        order_ack_p50_ms=ack[0], order_ack_p95_ms=ack[1], order_ack_p99_ms=ack[2],
        reject_rate_pct=reject_rate, max_quote_age_ms=freshness, max_abs_clock_skew_ms=skew,
        total_seq_gaps=gaps, ws_uptime_pct=uptime, rate_limit_headroom_pct=_HUNDRED - utilization,
        rate_limit_used_pct=utilization, score=score, penalties=penalties,
        asymmetric_exec_degradation=asymmetric, critical_faults=critical,
        reduce_only_faults=reductions, degradation_faults=degraded,
    )


def evaluate_venue_sla(
    samples: Iterable[VenueProbeSample | Mapping], *, now_ms: int,
    config: VenueSLAConfig = VenueSLAConfig(), expected_venues: Iterable[str] = (),
) -> dict[str, VenueSLA]:
    """Evaluate the inclusive trailing window with linear (type 7) percentiles.

    Probe uptime is the fraction of connected samples. Limit headroom is
    measured against peak utilization. With zero orders the reject rate is
    zero. Invalid or conflicting in-window telemetry closes the venue circuit.
    Future rows have no influence, including on which venue IDs are visible.
    """
    _integer(now_ms, "now_ms")
    grouped: dict[str, dict[int, VenueProbeSample]] = {
        _venue_label(venue): {} for venue in expected_venues
    }
    invalid: set[str] = set()
    with localcontext(_CONTEXT):
        for sample in samples:
            row = vars(sample) if isinstance(sample, VenueProbeSample) else sample
            if not isinstance(row, Mapping):
                raise ValueError("probe must be a VenueProbeSample or mapping")
            timestamp = row.get("timestamp_ms")
            valid_timestamp = type(timestamp) is int and timestamp >= 0
            if valid_timestamp and timestamp > now_ms:
                continue
            _check_keys(row)
            if row.keys() - _PROBE_FIELDS:
                raise ValueError("unknown telemetry field")
            venue = _venue_label(row.get("venue"))
            bucket = grouped.setdefault(venue, {})
            if not valid_timestamp:
                invalid.add(venue)
                continue
            if timestamp < now_ms - config.window_ms:
                continue
            try:
                probe = _validated_probe(row, venue, timestamp)
            except ValueError:
                invalid.add(venue)
                continue
            if bucket.setdefault(timestamp, probe) != probe:
                invalid.add(venue)

        reports = {}
        for venue, bucket in sorted(grouped.items()):
            if venue in invalid:
                reports[venue] = VenueSLA(venue, now_ms, critical_faults=("invalid_probe",))
            elif not bucket:
                reports[venue] = VenueSLA(venue, now_ms, critical_faults=("missing_or_stale_probe",))
            else:
                rows = [bucket[timestamp] for timestamp in sorted(bucket)]
                reports[venue] = _summarize(venue, rows, now_ms, config)
    return reports


def _prior_states(prior: Mapping[str, PriorVenueState | Mapping] | None, now_ms: int) -> dict[str, PriorVenueState]:
    if prior is not None and not isinstance(prior, Mapping):
        raise ValueError("prior venue states must be a mapping")
    states = {}
    for venue, record in (prior.items() if prior is not None else ()):
        if isinstance(record, Mapping):
            _check_keys(record)
            if record.keys() != {"state", "last_transition_ms"}:
                raise ValueError("invalid prior state fields")
            record = PriorVenueState(record["state"], record["last_transition_ms"])
        if not isinstance(record, PriorVenueState) or record.state not in _STATES:
            raise ValueError("invalid prior venue state")
        if _integer(record.last_transition_ms, "last_transition_ms") > now_ms:
            raise ValueError("prior transition cannot be in the future")
        label = _venue_label(venue)
        if states.setdefault(label, record) != record:
            raise ValueError("conflicting prior venue states")
    return states


def _transition(report: VenueSLA, prior: PriorVenueState | None, now_ms: int,
                config: VenueSLAConfig) -> tuple[PriorVenueState, tuple[str, ...]]:
    score = report.score
    critical_faults = report.critical_faults
    if not critical_faults:
        if (type(report.sample_count) is not int or report.sample_count <= 0
                or type(report.latest_probe_ms) is not int or not 0 <= report.latest_probe_ms <= now_ms):
            critical_faults = ("missing_or_invalid_probe",)
        elif now_ms - report.latest_probe_ms > min(config.stale_after_ms, config.window_ms):
            critical_faults = ("stale_probe",)
    reasons = critical_faults + report.reduce_only_faults + report.degradation_faults
    state = PRIMARY
    if critical_faults or score < _THRESHOLDS[2]:
        state = CIRCUIT_OPEN
    elif report.reduce_only_faults or score < _THRESHOLDS[1]:
        state = REDUCE_ONLY
    elif report.degradation_faults or score < _THRESHOLDS[0]:
        state = DEGRADED
    if not reasons and state != PRIMARY:
        reasons = ("sla_score_below_threshold",)
    if prior is None:
        return PriorVenueState(state, now_ms), reasons

    target, previous = _STATES.index(state), _STATES.index(prior.state)
    if target == previous:
        return prior, reasons
    if target > previous:
        return PriorVenueState(state, now_ms), reasons
    if now_ms - prior.last_transition_ms < config.cooldown_ms:
        return prior, reasons + ("recovery_cooldown",)
    for candidate in range(target, previous):
        if score >= _THRESHOLDS[candidate] + config.recovery_hysteresis_pts:
            if candidate != target:
                reasons += ("recovery_hysteresis",)
            return PriorVenueState(_STATES[candidate], now_ms), reasons
    return prior, reasons + ("recovery_hysteresis",)


def _routing_weights(strengths: dict[str, Decimal], cap_units: int) -> dict[str, Decimal]:
    """Distribute capped proportional shares, then assign remaining weight units."""
    if len(strengths) == 1:
        return dict.fromkeys(strengths, Decimal("1.0000"))

    units = {}
    remaining = _WEIGHT_UNITS
    available = dict(strengths)
    while available:
        total = sum(available.values(), _ZERO)
        capped = [venue for venue, strength in available.items()
                  if remaining * strength >= cap_units * total]
        if not capped:
            # Compute the remainder with the same denominator for every
            # venue, so order and ties do not depend on rounded division.
            remainders = {}
            for venue, strength in available.items():
                whole, remainder = divmod(remaining * strength, total)
                units[venue] = int(whole)
                remainders[venue] = remainder
            leftover = remaining - sum(units[venue] for venue in available)
            ranked = sorted(available, key=lambda venue: (remainders[venue].copy_negate(), venue))
            for venue in ranked[:leftover]:
                units[venue] += 1
            break
        for venue in capped:
            units[venue] = cap_units
            del available[venue]
        remaining -= len(capped) * cap_units
    return {venue: units[venue] * _WEIGHT_STEP for venue in units}


def compute_failover_plan(
    venue_slas: Mapping[str, VenueSLA], *, now_ms: int,
    prior_venue_states: Mapping[str, PriorVenueState | Mapping] | None = None,
    config: VenueSLAConfig = VenueSLAConfig(),
) -> FailoverPlan:
    """Route new risk by SLA score, discounting degraded venues by half.

    A single eligible venue can take full weight. If a multi-venue cap is
    infeasible at four decimal places, new-risk routing halts.
    """
    _integer(now_ms, "now_ms")
    prior = _prior_states(prior_venue_states, now_ms)
    for venue, report in venue_slas.items():
        if (not isinstance(report, VenueSLA) or report.venue != venue or _venue_label(venue) != venue
                or type(report.now_ms) is not int or report.now_ms != now_ms or type(report.score) is not Decimal
                or not report.score.is_finite() or not 0 <= report.score <= 100):
            raise ValueError("venue SLA must be a valid report evaluated at now_ms")

    with localcontext(_CONTEXT):
        transitions = {}
        strengths = {}
        for venue in sorted(venue_slas.keys() | prior.keys()):
            report = venue_slas.get(venue) or VenueSLA(venue, now_ms, critical_faults=("missing_probe",))
            transition, reasons = _transition(report, prior.get(venue), now_ms, config)
            transitions[venue] = (transition, reasons)
            if transition.state in (PRIMARY, DEGRADED):
                strengths[venue] = report.score if transition.state == PRIMARY else report.score / 2
        cap_units = int(config.max_single_venue_weight / _WEIGHT_STEP)
        infeasible = len(strengths) > 1 and len(strengths) * cap_units < _WEIGHT_UNITS
        weights = _routing_weights(strengths, cap_units) if not infeasible else {}
        routes = {}
        for venue, (transition, reasons) in transitions.items():
            weight = weights.get(venue, Decimal("0.0000"))
            routes[venue] = VenueRoute(
                state=transition.state, last_transition_ms=transition.last_transition_ms,
                new_risk_weight=weight, new_risk_allowed=weight > 0, reduce_only_allowed=True,
                emergency_flatten_required=transition.state == CIRCUIT_OPEN, reasons=reasons,
            )
    return FailoverPlan(routes, not weights, infeasible)


def _canonical_bytes(payload: Mapping) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                      allow_nan=False).encode("ascii")


def _decimal_json(number: Decimal) -> str:
    if not isinstance(number, Decimal):
        raise TypeError("unsupported snapshot value")
    return format(number, "f")


def _snapshot(
    samples: Iterable[VenueProbeSample | Mapping], now_ms: int, config: VenueSLAConfig,
    prior: Mapping[str, PriorVenueState],
) -> tuple[dict, FailoverPlan]:
    reports = evaluate_venue_sla(samples, now_ms=now_ms, config=config, expected_venues=prior)
    plan = compute_failover_plan(reports, now_ms=now_ms, config=config, prior_venue_states=prior)
    alerts = [{"venue": venue, "code": reason} for venue, route in plan.venues.items()
              for reason in route.reasons]
    if plan.weight_cap_infeasible:
        alerts.append({"code": "weight_cap_infeasible"})
    if plan.global_routing_halt:
        alerts.append({"code": "global_routing_halt"})

    payload = {
        "schema": SCHEMA, "paper_shadow_only": PAPER_SHADOW_ONLY, "live_order_capable": LIVE_ORDER_CAPABLE,
        "now_ms": now_ms,
        "summary": {
            "venue_count": len(reports),
            "state_counts": {state: sum(route.state == state for route in plan.venues.values())
                             for state in _STATES},
            "asymmetric_exec_degradation_count": sum(report.asymmetric_exec_degradation
                                                    for report in reports.values()),
        },
        "venues": [asdict(report) for report in reports.values()],
        "failover_plan": {
            "global_routing_halt": plan.global_routing_halt,
            "weight_cap_infeasible": plan.weight_cap_infeasible,
            "venues": [{"venue": venue, **asdict(route)} for venue, route in plan.venues.items()],
        },
        "alerts": alerts,
    }
    snapshot = json.loads(json.dumps(payload, default=_decimal_json, allow_nan=False))
    snapshot["content_sha256"] = hashlib.sha256(_canonical_bytes(snapshot)).hexdigest()
    return snapshot, plan


def build_venue_sla_snapshot(
    samples: Iterable[VenueProbeSample | Mapping], *, now_ms: int,
    config: VenueSLAConfig = VenueSLAConfig(),
    prior_venue_states: Mapping[str, PriorVenueState | Mapping] | None = None,
) -> dict:
    """Return a JSON-ready snapshot with fixed-point Decimal strings."""
    _integer(now_ms, "now_ms")
    return _snapshot(samples, now_ms, config, _prior_states(prior_venue_states, now_ms))[0]


def _check_snapshot_tree(value: object) -> None:
    if isinstance(value, dict):
        _check_keys(value)
        for key, child in value.items():
            _check_snapshot_tree(key)
            _check_snapshot_tree(child)
    elif isinstance(value, list):
        for child in value:
            _check_snapshot_tree(child)
    elif isinstance(value, str):
        if _ADDRESS.search(value):
            raise ValueError("unmasked address")
    elif type(value) not in (bool, int, type(None)):
        raise ValueError("invalid JSON value")


def verify_venue_sla_snapshot(snapshot: Mapping) -> bool:
    """Verify the canonical digest, schema and basic privacy invariants."""
    fields = {"schema", "paper_shadow_only", "live_order_capable", "now_ms",
              "summary", "venues", "failover_plan", "alerts", "content_sha256"}
    if (not isinstance(snapshot, Mapping) or snapshot.keys() != fields
            or snapshot["schema"] != SCHEMA or snapshot["paper_shadow_only"] is not True
            or snapshot["live_order_capable"] is not False
            or not all(isinstance(snapshot[key], dict) for key in ("summary", "failover_plan"))
            or not all(isinstance(snapshot[key], list) for key in ("venues", "alerts"))):
        return False
    payload = dict(snapshot)
    expected = payload.pop("content_sha256")
    if not isinstance(expected, str) or re.fullmatch(r"[0-9a-f]{64}", expected) is None:
        return False
    try:
        _integer(payload["now_ms"], "now_ms")
        _check_snapshot_tree(payload)
        observed = hashlib.sha256(_canonical_bytes(payload)).hexdigest()
    except (TypeError, ValueError, RecursionError):
        return False
    return hmac.compare_digest(expected, observed)


def venue_sla_digest_series(
    samples_by_step: Iterable[Mapping], *, config: VenueSLAConfig = VenueSLAConfig(),
) -> list[int]:
    """Digest arriving frames shaped as `{"now_ms": int, "samples": [...]}`.

    Each frame carries its own available trailing observations. Venue identities
    and transition times carry forward. Invalid frames emit a separate digest
    and are never used to update the prior state.
    """
    prior: dict[str, PriorVenueState] = {}
    digests = []
    last_now = -1
    unavailable = int(hashlib.sha256(_canonical_bytes(
        {"schema": SCHEMA, "error": "invalid_replay_frame"},
    )).hexdigest(), 16)
    for frame in samples_by_step:
        try:
            if not isinstance(frame, Mapping) or frame.keys() != {"now_ms", "samples"}:
                raise ValueError("invalid replay frame")
            now_ms = _integer(frame["now_ms"], "now_ms", minimum=last_now + 1)
            if not isinstance(frame["samples"], (list, tuple)):
                raise ValueError("invalid replay frame samples")
            snapshot, plan = _snapshot(frame["samples"], now_ms, config, prior)
        except ValueError:
            digests.append(unavailable)
            continue
        digests.append(int(snapshot["content_sha256"], 16))
        prior = {venue: route.transition for venue, route in plan.venues.items()}
        last_now = now_ms
    return digests


# ---------------------------------------------------------------------------
# Wave 30-A Opt-In Hooks: Quarantine-Conditioned Failover & Mesh Signal Export
# ---------------------------------------------------------------------------

_DRIFT_PROGRAM_ID = "dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH"
_DRIFT_VENUE_RE = re.compile(r"(?<![a-z0-9])drift(?:[_-]?(?:v[0-9]+|perp|protocol|dex|solana))?(?![a-z0-9])", re.IGNORECASE)
_VALID_MESH_DEFCON = frozenset({
    "DEFCON_5_NOMINAL",
    "DEFCON_4_GUARDED",
    "DEFCON_3_ELEVATED",
    "DEFCON_2_SEVERE",
    "DEFCON_1_LOCKDOWN",
})


def _is_drift_venue_label(venue: str) -> bool:
    return _DRIFT_PROGRAM_ID in venue or bool(_DRIFT_VENUE_RE.search(venue))


def compute_mesh_conditioned_failover_plan(
    venue_slas: Mapping[str, VenueSLA],
    *,
    now_ms: int,
    prior_venue_states: Mapping[str, PriorVenueState | Mapping] | None = None,
    config: VenueSLAConfig = VenueSLAConfig(),
    quarantined_venues: Iterable[str] = (),
    mesh_defcon: str | None = None,
) -> FailoverPlan:
    """Opt-in Wave 30-A hook: apply cross-pillar venue quarantines & DEFCON lockdown to SLA failover.

    Quarantined and Drift venues are forced to CIRCUIT_OPEN for new risk while ALWAYS preserving
    `reduce_only_allowed=True`. Remaining healthy venues receive exact re-normalized weights.
    """
    if mesh_defcon is not None and (not isinstance(mesh_defcon, str) or mesh_defcon not in _VALID_MESH_DEFCON):
        raise ValueError(f"unknown mesh_defcon: {mesh_defcon!r}")
    q_norm = frozenset(_venue_label(v).lower() for v in quarantined_venues)
    base_plan = compute_failover_plan(
        venue_slas, now_ms=now_ms, prior_venue_states=prior_venue_states, config=config,
    )
    lockdown = mesh_defcon == "DEFCON_1_LOCKDOWN"

    with localcontext(_CONTEXT):
        strengths: dict[str, Decimal] = {}
        overridden: dict[str, tuple[str, int, tuple[str, ...]]] = {}
        for venue, route in base_plan.venues.items():
            is_drift = _is_drift_venue_label(venue)
            is_q = venue.lower() in q_norm or is_drift
            reasons = list(route.reasons)
            if is_drift and "drift_hard_blocked" not in reasons:
                reasons.append("drift_hard_blocked")
            if is_q:
                if "mesh_quarantined" not in reasons:
                    reasons.append("mesh_quarantined")
                overridden[venue] = (CIRCUIT_OPEN, now_ms, tuple(reasons))
            elif lockdown:
                if "mesh_defcon_1_lockdown" not in reasons:
                    reasons.append("mesh_defcon_1_lockdown")
                state = CIRCUIT_OPEN if route.state == CIRCUIT_OPEN else REDUCE_ONLY
                overridden[venue] = (state, now_ms if state != route.state else route.last_transition_ms, tuple(reasons))
            else:
                overridden[venue] = (route.state, route.last_transition_ms, tuple(reasons))
                if route.state in (PRIMARY, DEGRADED):
                    report = venue_slas.get(venue)
                    score = report.score if report is not None else _ZERO
                    strengths[venue] = score if route.state == PRIMARY else score / 2

        cap_units = int(config.max_single_venue_weight / _WEIGHT_STEP)
        infeasible = len(strengths) > 1 and len(strengths) * cap_units < _WEIGHT_UNITS
        weights = _routing_weights(strengths, cap_units) if (strengths and not infeasible and not lockdown) else {}
        routes: dict[str, VenueRoute] = {}
        for venue, (state, trans_ms, reasons) in overridden.items():
            weight = weights.get(venue, Decimal("0.0000"))
            routes[venue] = VenueRoute(
                state=state,
                last_transition_ms=trans_ms,
                new_risk_weight=weight,
                new_risk_allowed=weight > 0,
                reduce_only_allowed=True,
                emergency_flatten_required=state == CIRCUIT_OPEN,
                reasons=reasons,
            )
    return FailoverPlan(routes, not weights, infeasible)


def extract_venue_sla_mesh_signal(snapshot: Mapping) -> dict:
    """Opt-in Wave 30-A hook: verify and extract a Pillar 5 SLA signal from a snapshot."""
    if not verify_venue_sla_snapshot(snapshot):
        raise ValueError("venue SLA snapshot failed canonical verification")
    routes = {row["venue"]: row for row in snapshot["failover_plan"]["venues"]}
    venues_out = []
    circuit_open = []
    reduce_only = []
    degraded = []
    for v in snapshot["venues"]:
        name = v["venue"]
        route = routes.get(name, {})
        state = str(route.get("state", CIRCUIT_OPEN))
        if state == CIRCUIT_OPEN:
            circuit_open.append(name)
        elif state == REDUCE_ONLY:
            reduce_only.append(name)
        elif state == DEGRADED:
            degraded.append(name)
        venues_out.append({
            "venue": name,
            "state": state,
            "score": _decimal(v["score"], "score"),
            "latest_probe_ms": v["latest_probe_ms"],
            "reject_rate_pct": None if v["reject_rate_pct"] is None else _decimal(v["reject_rate_pct"], "reject_rate_pct"),
            "rest_rtt_p99_ms": None if v["rest_rtt_p99_ms"] is None else _decimal(v["rest_rtt_p99_ms"], "rest_rtt_p99_ms"),
            "ws_rtt_p99_ms": None if v["ws_rtt_p99_ms"] is None else _decimal(v["ws_rtt_p99_ms"], "ws_rtt_p99_ms"),
            "order_ack_p99_ms": None if v["order_ack_p99_ms"] is None else _decimal(v["order_ack_p99_ms"], "order_ack_p99_ms"),
            "ws_uptime_pct": None if v["ws_uptime_pct"] is None else _decimal(v["ws_uptime_pct"], "ws_uptime_pct"),
            "total_seq_gaps": v["total_seq_gaps"],
            "rate_limit_used_pct": None if v["rate_limit_used_pct"] is None else _decimal(v["rate_limit_used_pct"], "rate_limit_used_pct"),
            "critical_faults": list(v["critical_faults"]),
            "reduce_only_faults": list(v["reduce_only_faults"]),
            "degradation_faults": list(v["degradation_faults"]),
        })
    return {
        "pillar": "venue_sla",
        "source_schema": SCHEMA,
        "timestamp_ms": int(snapshot["now_ms"]),
        "global_routing_halt": bool(snapshot["failover_plan"]["global_routing_halt"]),
        "weight_cap_infeasible": bool(snapshot["failover_plan"]["weight_cap_infeasible"]),
        "circuit_open_venues": sorted(circuit_open),
        "reduce_only_venues": sorted(reduce_only),
        "degraded_venues": sorted(degraded),
        "venues": venues_out,
        "alerts": list(snapshot["alerts"]),
        "reduce_only_always_allowed": True,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
    }


def _offline_sample() -> dict:
    now_ms = 1_767_355_200_000
    samples = [
        VenueProbeSample(venue, now_ms, 50, 30, ack, 80, 15, 0, 100, 0, usage, True)
        for venue, ack, usage in (("alpha", 75, 22), ("bravo", 820, 64), ("charlie", 1900, 93))
    ]
    return build_venue_sla_snapshot(samples, now_ms=now_ms)


def _write_snapshot(path: Path, snapshot: Mapping) -> None:
    temporary = None
    try:
        with NamedTemporaryFile(mode="wb", dir=path.parent, prefix=f".{path.name}.",
                                suffix=".tmp", delete=False) as file:
            temporary = Path(file.name)
            file.write(_canonical_bytes(snapshot) + b"\n")
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline-sample", action="store_true", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    _write_snapshot(args.out, _offline_sample())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
