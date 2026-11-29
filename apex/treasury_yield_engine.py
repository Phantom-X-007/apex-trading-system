"""Offline treasury scoring and projected, post-settlement allocation.

Inputs are public venue quotes and USD-equivalent balances. A haircut is
charged in full against one year of carry. Each endpoint's transfer cost is
charged once per move, rounded up to cents, and twice for round-trip scoring.
Cross-asset rows express a USD-equivalent move from the source asset into the
destination's asset and assume conversion is available at the estimated cost.

The ladder reports usable reserves today and projected balances after all
proposed redemptions settle. A paused venue's exit is a request for review.
No quote, redemption, conversion or settlement is performed by this module.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field, fields
from decimal import Context, Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR, localcontext
from pathlib import Path

from apex.onchain_flow_engine import find_forbidden_keys, viewer_safe_violations, write_atomic

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
EXECUTION_MODE = "DRY_RUN_HUMAN_APPROVAL_REQUIRED"
SCHEMA = "apex.treasury_yield.v1"

TIERS = ("T0_INSTANT", "T1_HOURS", "T24_DAY", "T7_LOCKED")
T0, T7 = TIERS[0], TIERS[-1]
CALM = "DEFCON_5_CALM"
_DEFCON_FLOORS = {
    CALM: 0,
    "DEFCON_4_GUARDED": 0,
    "DEFCON_3_ELEVATED": 60,
    "DEFCON_2_SEVERE": 80,
    "DEFCON_1_EMERGENCY": 100,
}
_CENT = Decimal("0.01")
_ZERO = Decimal("0.00")
_CONTEXT = Context(prec=60)
_MAX_NUMBER = Decimal("1e18")
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._&,()/+-]{0,95}")
_LONG_HEX = re.compile(r"[0-9a-fA-F]{64,}")


@dataclass(frozen=True)
class YieldVenue:
    venue_id: str
    label: str
    asset: str
    liquidity_tier: str
    current_balance_usd: Decimal | int | str
    gross_apy_pct: Decimal | int | str
    smart_contract_risk_bp: Decimal | int | str
    protocol_utilization_pct: Decimal | int | str
    max_allocation_pct: Decimal | int | str
    redemption_delay_s: int
    transfer_cost_bp: Decimal | int | str
    paused: bool = False
    ts_ms: int = 0


@dataclass(frozen=True)
class TreasuryYieldConfig:
    min_t0_reserve_pct: Decimal = Decimal(40)
    max_t7_pct: Decimal = Decimal(15)
    max_breakeven_days: Decimal = Decimal(30)
    max_venue_age_ms: int = 86_400_000


@dataclass(frozen=True)
class ScoredVenue:
    venue: YieldVenue
    depeg_haircut_pct: Decimal
    haircut_penalty_apy_pct: Decimal
    net_risk_adj_apy_pct: Decimal
    breakeven_hold_days: Decimal | None
    stress_reasons: tuple[str, ...]


@dataclass(frozen=True)
class DryRunTransfer:
    from_venue: str
    to_venue: str
    asset: str
    amount_usd: Decimal
    est_fee_usd: Decimal
    net_inflow_usd: Decimal
    breakeven_days: Decimal | None
    reason: str
    execution_mode: str = field(default=EXECUTION_MODE, init=False)
    requires_explicit_owner_approval: bool = field(default=True, init=False)


@dataclass(frozen=True)
class TreasuryAllocation:
    scores: tuple[ScoredVenue, ...]
    target_balances: dict[str, Decimal] | None
    planned_transfers: tuple[DryRunTransfer, ...]
    rejections: tuple[str, ...]
    min_t0_reserve_pct: Decimal
    max_t7_pct: Decimal


class _InvalidInput(ValueError):
    """A rejection code safe to publish without echoing input."""


def _decimal(value, maximum=_MAX_NUMBER):
    if isinstance(value, bool) or not isinstance(value, (Decimal, str, int)):
        raise _InvalidInput("invalid_decimal")
    try:
        number = Decimal(value)
    except InvalidOperation:
        raise _InvalidInput("invalid_decimal") from None
    if not number.is_finite() or not 0 <= number <= maximum:
        raise _InvalidInput("invalid_decimal")
    if not number:
        return Decimal(0)
    if len(number.as_tuple().digits) > 60 or number.adjusted() < -24:
        raise _InvalidInput("invalid_decimal")
    number = number.normalize()
    if number.as_tuple().exponent < -24:
        raise _InvalidInput("invalid_decimal")
    return number


def _integer(value):
    if type(value) is not int or not 0 <= value <= 2**63 - 1:
        raise _InvalidInput("invalid_integer")
    return value


def _safe_text(value, pattern):
    if (not isinstance(value, str) or not pattern.fullmatch(value) or _LONG_HEX.search(value)
            or viewer_safe_violations(value)):
        raise _InvalidInput("invalid_public_label")
    return value


def _config(cfg, defcon_level):
    if not isinstance(defcon_level, str) or defcon_level not in _DEFCON_FLOORS:
        raise _InvalidInput("invalid_defcon")
    if cfg is None:
        cfg = TreasuryYieldConfig()
    if type(cfg) is not TreasuryYieldConfig:
        raise _InvalidInput("invalid_config")
    defcon_floor = _DEFCON_FLOORS[defcon_level]
    floor = max(_decimal(cfg.min_t0_reserve_pct, 100), Decimal(defcon_floor))
    locked = _decimal(cfg.max_t7_pct, 100)
    max_t7 = Decimal(0) if defcon_floor else locked
    return floor, max_t7, _decimal(cfg.max_breakeven_days), _integer(cfg.max_venue_age_ms)


def _venue(record):
    if type(record) is YieldVenue:
        record = asdict(record)
    if not isinstance(record, Mapping):
        raise _InvalidInput("invalid_venue")
    if find_forbidden_keys(record):
        raise _InvalidInput("forbidden_key")
    if set(record) - {f.name for f in fields(YieldVenue)}:
        raise _InvalidInput("invalid_venue_fields")
    try:
        row = YieldVenue(**record)
    except TypeError:
        raise _InvalidInput("invalid_venue_fields") from None
    if not isinstance(row.liquidity_tier, str) or row.liquidity_tier not in TIERS or type(row.paused) is not bool:
        raise _InvalidInput("invalid_venue")
    balance = _decimal(row.current_balance_usd)
    if balance != balance.quantize(_CENT):
        raise _InvalidInput("balance_requires_whole_cents")
    delay = _integer(row.redemption_delay_s)
    if row.liquidity_tier == T0 and delay:
        raise _InvalidInput("instant_venue_has_redemption_delay")
    return YieldVenue(
        _safe_text(row.venue_id, _IDENTIFIER), _safe_text(row.label, _LABEL),
        _safe_text(row.asset, _IDENTIFIER).upper(), row.liquidity_tier,
        balance.quantize(_CENT), _decimal(row.gross_apy_pct), _decimal(row.smart_contract_risk_bp),
        _decimal(row.protocol_utilization_pct, 100), _decimal(row.max_allocation_pct, 100),
        delay, _decimal(row.transfer_cost_bp, 10_000), row.paused, _integer(row.ts_ms),
    )


def _haircuts(values):
    if values is None:
        return {}
    if not isinstance(values, Mapping):
        raise _InvalidInput("invalid_haircuts")
    if find_forbidden_keys(values):
        raise _InvalidInput("forbidden_key")
    result = {}
    for asset, value in values.items():
        asset = _safe_text(asset, _IDENTIFIER).upper()
        if asset in result:
            raise _InvalidInput("duplicate_haircut_asset")
        result[asset] = _decimal(value, 100)
    return result


def _break_even(round_trip_cost_pct, apy_pickup_pct):
    return 365 * round_trip_cost_pct / apy_pickup_pct if apy_pickup_pct > 0 else None


def _rank(score):
    return score.net_risk_adj_apy_pct.copy_negate(), score.venue.venue_id


def _score(venues, now_ms, haircuts, max_age_ms):
    _integer(now_ms)
    if not isinstance(venues, Iterable) or isinstance(venues, (str, bytes, Mapping)):
        raise _InvalidInput("invalid_venues")
    rows = sorted((_venue(row) for row in venues), key=lambda row: row.venue_id)
    if len({row.venue_id for row in rows}) != len(rows):
        raise _InvalidInput("duplicate_venue_id")
    if any(row.ts_ms > now_ms for row in rows):
        raise _InvalidInput("future_quote")

    scores = []
    for row in rows:
        haircut = haircuts.get(row.asset, _ZERO)
        reasons = tuple(reason for reason, applies in (
            ("paused", row.paused),
            ("depeg_haircut", haircut >= 2),
            ("utilization_crunch", row.protocol_utilization_pct >= 90),
            # Zero is the schema's sentinel for an untimestamped scenario input.
            ("stale_quote", row.ts_ms != 0 and now_ms - row.ts_ms > max_age_ms),
        ) if applies)
        apy = row.gross_apy_pct - row.smart_contract_risk_bp / 100 - haircut
        scores.append(ScoredVenue(row, haircut, haircut, apy, None, reasons))

    baseline = min((s for s in scores if s.venue.liquidity_tier == T0
                    and s.venue.max_allocation_pct > 0 and not s.stress_reasons), key=_rank, default=None)
    if baseline is None:
        return tuple(scores)
    return tuple(
        ScoredVenue(s.venue, s.depeg_haircut_pct, s.haircut_penalty_apy_pct, s.net_risk_adj_apy_pct,
                    _break_even(2 * (baseline.venue.transfer_cost_bp + s.venue.transfer_cost_bp) / 100,
                                s.net_risk_adj_apy_pct - baseline.net_risk_adj_apy_pct),
                    s.stress_reasons)
        for s in scores
    )


def score_treasury_venues(venues, now_ms: int, depeg_haircuts_pct_by_asset=None,
                         defcon_level=CALM, cfg=None) -> tuple[ScoredVenue, ...]:
    """Score public rows. Undefined break-even (no positive pickup) is None."""
    with localcontext(_CONTEXT):
        _, _, _, max_age = _config(cfg, defcon_level)
        return _score(venues, now_ms, _haircuts(depeg_haircuts_pct_by_asset), max_age)


def _cents(value, rounding=ROUND_FLOOR):
    return value.quantize(_CENT, rounding=rounding)


class _Plan:
    """One deterministic planning pass with conservative concentration limits."""

    def __init__(self, scores, cap_base, floor, max_t7, max_days):
        self.scores = {s.venue.venue_id: s for s in scores}
        self.balances = {key: s.venue.current_balance_usd for key, s in self.scores.items()}
        self.ranked = [s.venue.venue_id for s in sorted(scores, key=_rank) if not s.stress_reasons]
        self.instant = [key for key in self.ranked if self.tier(key) == T0]
        self.baseline = next((s.net_risk_adj_apy_pct for s in map(self.scores.__getitem__, self.instant)
                              if s.venue.max_allocation_pct > 0), None)
        self.total = sum(self.balances.values(), _ZERO)
        self.caps = {
            key: self.total if s.venue.max_allocation_pct == 100
            else _cents(cap_base * s.venue.max_allocation_pct / 100)
            for key, s in self.scores.items()
        }
        self.t7_cap = self.total if max_t7 == 100 else _cents(cap_base * max_t7 / 100)
        self.floor = floor
        self.max_days = max_days
        self.transfers = []

    def tier(self, key):
        return self.scores[key].venue.liquidity_tier

    def tier_balance(self, keys):
        return sum((self.balances[key] for key in keys), _ZERO)

    def locked_balance(self):
        return self.tier_balance(key for key in self.scores if self.tier(key) == T7)

    def reserve_floor(self):
        return _cents(self.total * self.floor / 100, ROUND_CEILING)

    def room(self, source, dest):
        room = self.caps[dest] - self.balances[dest]
        if self.tier(dest) == T7 and self.tier(source) != T7:
            room = min(room, self.t7_cap - self.locked_balance())
        return room

    def move(self, source, dest, available, room, reason):
        if source == dest or available <= 0 or room <= 0:
            return _ZERO
        before, after = self.scores[source], self.scores[dest]
        fee_rate = (before.venue.transfer_cost_bp + after.venue.transfer_cost_bp) / 10_000
        if fee_rate >= 1:
            return _ZERO
        # Smallest gross amount whose net fills the target room after rounding.
        gross = min(available, _cents(room / (1 - fee_rate), ROUND_CEILING))
        fee = _cents(gross * fee_rate, ROUND_CEILING)
        net = gross - fee
        if net <= 0:
            return _ZERO
        pickup = after.net_risk_adj_apy_pct - before.net_risk_adj_apy_pct
        if reason == "yield_pickup" and self.tier(dest) != T0:
            pickup = after.net_risk_adj_apy_pct - max(before.net_risk_adj_apy_pct, self.baseline)
        days = _break_even(2 * fee * 100 / net, pickup)
        if reason == "yield_pickup" and (days is None or days > self.max_days):
            return _ZERO
        self.balances[source] -= gross
        self.balances[dest] += net
        self.total -= fee
        self.transfers.append(DryRunTransfer(source, dest, before.venue.asset, gross, fee, net, days, reason))
        return gross

    def drain(self, source, amount, recipients, reason):
        for dest in recipients:
            available = amount
            if self.tier(source) == T0 and self.tier(dest) != T0:
                available = min(available, self.tier_balance(self.instant) - self.reserve_floor())
            amount -= self.move(source, dest, available, self.room(source, dest), reason)
            if amount <= 0:
                break
        return amount

    def enforce_constraints(self):
        recipients = self.instant + [key for key in self.ranked if self.tier(key) != T0]
        for source, score in self.scores.items():
            if not score.stress_reasons or not self.balances[source]:
                continue
            remaining = self.drain(source, self.balances[source], self.instant, "stress_withdrawal")
            # Allow an intermediate T0 inflow when final compliance requires a
            # subsequent redistribution. The whole batch is validated below.
            for dest in self.instant:
                if remaining > 0 and self.caps[dest] > 0:
                    remaining -= self.move(source, dest, remaining, remaining, "stress_withdrawal")
            if remaining:
                return "unroutable_stress_withdrawal"

        for source in reversed(self.ranked):
            if self.tier(source) != T7:
                continue
            excess = min(self.balances[source], self.locked_balance() - self.t7_cap)
            if excess > 0:
                self.drain(source, excess, (key for key in recipients if self.tier(key) != T7), "t7_cap")
        if self.locked_balance() > self.t7_cap:
            return "insufficient_unlocked_capacity"

        for source in reversed(self.ranked):
            excess = self.balances[source] - self.caps[source]
            if excess > 0 and self.drain(source, excess, recipients, "venue_cap"):
                return "insufficient_venue_capacity"

        for source in reversed(self.ranked):
            if self.tier(source) == T0:
                continue
            for dest in self.instant:
                gap = self.reserve_floor() - self.tier_balance(self.instant)
                if gap <= 0:
                    return None
                self.move(source, dest, self.balances[source], min(gap, self.room(source, dest)), "t0_floor")
        if self.tier_balance(self.instant) < self.reserve_floor():
            return "insufficient_t0_reserve"
        return None

    def allocate_yield(self):
        if self.baseline is None:
            return
        for dest in self.ranked:
            score = self.scores[dest]
            if self.tier(dest) != T0 and (
                score.breakeven_hold_days is None or score.breakeven_hold_days > self.max_days
            ):
                continue
            for source in reversed(self.ranked):
                if self.scores[source].net_risk_adj_apy_pct >= score.net_risk_adj_apy_pct:
                    break
                available = self.balances[source]
                if self.tier(source) == T0 and self.tier(dest) != T0:
                    available = min(available, self.tier_balance(self.instant) - self.reserve_floor())
                self.move(source, dest, available, self.room(source, dest), "yield_pickup")

    def conserves_cash(self, opening):
        fees = sum((transfer.est_fee_usd for transfer in self.transfers), _ZERO)
        return opening == self.total + fees and self.total == sum(self.balances.values(), _ZERO)

    def meets_limits(self, max_t7):
        return (
            self.tier_balance(self.instant) >= self.reserve_floor()
            and self.locked_balance() * 100 <= self.total * max_t7
            and all(
                0 <= self.balances[key] * 100 <= (
                    _ZERO if score.stress_reasons else self.total * score.venue.max_allocation_pct
                )
                for key, score in self.scores.items()
            )
        )


def optimize_treasury_allocation(venues, now_ms: int, depeg_haircuts_pct_by_asset=None,
                                defcon_level=CALM, cfg=None) -> TreasuryAllocation:
    """Return a whole compliant batch, or no target and a safe rejection."""
    with localcontext(_CONTEXT):
        floor, max_t7, max_days, max_age = _config(cfg, defcon_level)
        scores = _score(venues, now_ms, _haircuts(depeg_haircuts_pct_by_asset), max_age)
        opening = sum((s.venue.current_balance_usd for s in scores), _ZERO)
        cap_base = opening
        fallback = None
        rejection = "fee_adjusted_caps_infeasible"
        for _ in range(16):
            plan = _Plan(scores, cap_base, floor, max_t7, max_days)
            constraint_failure = plan.enforce_constraints()
            if constraint_failure:
                rejection = constraint_failure
                break
            if fallback is None and plan.conserves_cash(opening) and plan.meets_limits(max_t7):
                fallback = TreasuryAllocation(scores, plan.balances.copy(), tuple(plan.transfers), (), floor, max_t7)
            plan.allocate_yield()
            if not plan.conserves_cash(opening):
                return TreasuryAllocation(scores, None, (), ("allocation_invariant_failed",), floor, max_t7)
            if plan.meets_limits(max_t7):
                return TreasuryAllocation(scores, plan.balances, tuple(plan.transfers), (), floor, max_t7)
            # Re-plan with tighter caps when fees shrink the denominator.
            if plan.total >= cap_base:
                break
            cap_base = plan.total
        if fallback is not None:
            return fallback
        return TreasuryAllocation(scores, None, (), (rejection,), floor, max_t7)


def _share(amount, total):
    return 100 * amount / total if total else _ZERO


def _json_ready(value):
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, dict):
        return {k: _json_ready(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_json_ready(item) for item in value]
    return value


def _digest(payload):
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _snapshot_body(result):
    scores, targets = result.scores, result.target_balances
    opening = sum((s.venue.current_balance_usd for s in scores), _ZERO)
    closing = sum(targets.values(), _ZERO) if targets is not None else None
    ladder = {}
    for tier in TIERS:
        rows = [s for s in scores if s.venue.liquidity_tier == tier and (tier != T0 or not s.stress_reasons)]
        current = sum((s.venue.current_balance_usd for s in rows), _ZERO)
        target = sum((targets[s.venue.venue_id] for s in rows), _ZERO) if targets is not None else None
        ladder[tier] = {
            "current_usd": current, "current_share_pct": _share(current, opening),
            "target_usd": target, "target_share_pct": _share(target, closing) if targets is not None else None,
        }
    current_yield = sum((s.venue.current_balance_usd * s.net_risk_adj_apy_pct / 100 for s in scores), _ZERO)
    target_yield = (sum((targets[s.venue.venue_id] * s.net_risk_adj_apy_pct / 100 for s in scores), _ZERO)
                    if targets is not None else None)
    by_id = {s.venue.venue_id: s.venue for s in scores}
    return {
        "summary": {
            "total_treasury_usd": opening,
            "target_treasury_usd": closing,
            "current_weighted_apy_pct": _share(current_yield, opening),
            "target_weighted_apy_pct": _share(target_yield, closing) if targets is not None else None,
            "annual_yield_pickup_usd": _cents(target_yield - current_yield) if targets is not None else None,
            "t0_instant_share_pct": ladder[T0]["target_share_pct"],
            "current_t0_instant_share_pct": ladder[T0]["current_share_pct"],
            "liquidity_floor_met": targets is not None,
            "current_liquidity_floor_met": ladder[T0]["current_usd"] * 100 >= opening * result.min_t0_reserve_pct,
            "min_t0_reserve_pct": result.min_t0_reserve_pct,
            "max_t7_pct": result.max_t7_pct,
            "stressed_venues": [s.venue.venue_id for s in scores if s.stress_reasons],
            "est_fee_usd": sum((t.est_fee_usd for t in result.planned_transfers), _ZERO),
            "execution_mode": EXECUTION_MODE,
        },
        "venues": [
            asdict(s.venue) | {
                "depeg_haircut_pct": s.depeg_haircut_pct,
                "haircut_penalty_apy_pct": s.haircut_penalty_apy_pct,
                "net_risk_adj_apy_pct": s.net_risk_adj_apy_pct,
                "breakeven_hold_days": s.breakeven_hold_days,
                "inflows_allowed": not s.stress_reasons,
                "stress_reasons": s.stress_reasons,
                "withdrawal_to_t0_required": bool(s.stress_reasons and s.venue.current_balance_usd),
                "target_balance_usd": targets[s.venue.venue_id] if targets is not None else None,
            }
            for s in scores
        ],
        "liquidity_ladder": ladder,
        "planned_transfers": [
            asdict(t) | {
                "source_redemption_delay_s": by_id[t.from_venue].redemption_delay_s,
                "destination_asset": by_id[t.to_venue].asset,
            }
            for t in result.planned_transfers
        ],
        "rejections": result.rejections,
    }


def build_treasury_yield_snapshot(venues, now_ms: int, depeg_haircuts_pct_by_asset=None,
                                  defcon_level=CALM, cfg=None) -> dict:
    """Canonical JSON with exact decimal strings and safe fail-closed rejections."""
    with localcontext(_CONTEXT):
        try:
            _integer(now_ms)
            result = optimize_treasury_allocation(venues, now_ms, depeg_haircuts_pct_by_asset, defcon_level, cfg)
            body = _snapshot_body(result)
        except _InvalidInput as exc:
            body = _snapshot_body(TreasuryAllocation((), None, (), (str(exc),), _ZERO, _ZERO))
            body["summary"].update(total_treasury_usd=None, current_weighted_apy_pct=None,
                                   current_t0_instant_share_pct=None, current_liquidity_floor_met=False)
        payload = _json_ready({
            "schema": SCHEMA,
            "generated_ms": now_ms if type(now_ms) is int and 0 <= now_ms <= 2**63 - 1 else None,
            "defcon_level": defcon_level if isinstance(defcon_level, str) and defcon_level in _DEFCON_FLOORS else None,
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
        } | body)
        return payload | {"snapshot_sha256": _digest(payload)}


def verify_treasury_yield_snapshot(snapshot) -> bool:
    """Verify schema, paper-only flags and the canonical content digest."""
    if not isinstance(snapshot, dict) or snapshot.get("schema") != SCHEMA:
        return False
    if snapshot.get("paper_shadow_only") is not True or snapshot.get("live_order_capable") is not False:
        return False
    stamp = snapshot.get("snapshot_sha256")
    if not isinstance(stamp, str) or not re.fullmatch(r"[0-9a-f]{64}", stamp):
        return False
    try:
        if viewer_safe_violations(snapshot):
            return False
        return hmac.compare_digest(stamp, _digest({k: v for k, v in snapshot.items() if k != "snapshot_sha256"}))
    except (TypeError, ValueError, RecursionError):
        return False


def treasury_digest_series(frames, cfg=None) -> list[int]:
    """Digest each frame independently for replay_harness.prove_causality."""
    digests = []
    for frame in frames:
        if not isinstance(frame, Mapping) or find_forbidden_keys(frame):
            snapshot = build_treasury_yield_snapshot((), None, cfg=cfg)
        else:
            snapshot = build_treasury_yield_snapshot(
                frame.get("venues"), frame.get("now_ms"), frame.get("depeg_haircuts_pct_by_asset"),
                frame.get("defcon_level", CALM), cfg,
            )
        digests.append(int(snapshot["snapshot_sha256"], 16))
    return digests


# ---------------------------------------------------------------------------
# Wave 30-B opt-in Treasury <-> R1 Box Spread yield-arbitrage hook
# ---------------------------------------------------------------------------

_DEFCON_SEVERITY_ORDER = {
    CALM: 5,
    "DEFCON_4_GUARDED": 4,
    "DEFCON_3_ELEVATED": 3,
    "DEFCON_2_SEVERE": 2,
    "DEFCON_1_EMERGENCY": 1,
}


def _signed_rate_decimal(value, *, maximum=Decimal("1000")) -> Decimal:
    """Validate an exact finite signed percentage rate (rejects bool, float, NaN, Inf)."""
    if isinstance(value, bool) or not isinstance(value, (Decimal, str, int)):
        raise _InvalidInput("invalid_rate_decimal")
    try:
        number = Decimal(value)
    except InvalidOperation:
        raise _InvalidInput("invalid_rate_decimal") from None
    if not number.is_finite() or abs(number) > maximum:
        raise _InvalidInput("invalid_rate_decimal")
    if not number:
        return Decimal(0)
    if len(number.as_tuple().digits) > 60 or number.adjusted() < -24:
        raise _InvalidInput("invalid_rate_decimal")
    number = number.normalize()
    if number.as_tuple().exponent < -24:
        raise _InvalidInput("invalid_rate_decimal")
    return number


def _more_severe_treasury_defcon(left: str, right: str) -> str:
    return left if _DEFCON_SEVERITY_ORDER[left] <= _DEFCON_SEVERITY_ORDER[right] else right


def evaluate_treasury_vs_box_spread(
    venues,
    now_ms: int,
    *,
    box_mid_apr_pct=None,
    box_lend_apr_pct=None,
    box_borrow_apr_pct=None,
    tbill_benchmark_apr_pct=None,
    sofr_apr_pct=None,
    depeg_haircuts_pct_by_asset=None,
    defcon_level: str = CALM,
    cfg: TreasuryYieldConfig | None = None,
    elevated_threshold_bp: Decimal = Decimal("60"),
    stress_threshold_bp: Decimal = Decimal("100"),
    crisis_threshold_bp: Decimal = Decimal("130"),
) -> dict:
    """Opt-in Wave 30-B hook: compare exact Decimal T-bill/SOFR yield curve vs R1 Box implied rate.

    Quantifies `net_treasury_vs_box_bp` (net idle-cash pickup in basis points) and triggers
    R1 box-stress de-leveraging + elevated T0 instant liquidity reserve floors whenever
    `box_over_tbill_bp >= stress_threshold_bp` (default 100 bp) or on missing/invalid inputs.
    """
    with localcontext(_CONTEXT):
        try:
            _integer(now_ms)
            elev_bp = _decimal(elevated_threshold_bp, Decimal("10000"))
            stress_bp = _decimal(stress_threshold_bp, Decimal("10000"))
            crisis_bp = _decimal(crisis_threshold_bp, Decimal("10000"))
            if not (elev_bp < stress_bp < crisis_bp):
                raise _InvalidInput("invalid_stress_thresholds")
            _, _, _, max_age = _config(cfg, defcon_level)
            scores = _score(venues, now_ms, _haircuts(depeg_haircuts_pct_by_asset), max_age)

            box_mid = _signed_rate_decimal(box_mid_apr_pct) if box_mid_apr_pct is not None else None
            box_lend = (
                _signed_rate_decimal(box_lend_apr_pct)
                if box_lend_apr_pct is not None
                else box_mid
            )
            box_borrow = (
                _signed_rate_decimal(box_borrow_apr_pct)
                if box_borrow_apr_pct is not None
                else box_mid
            )
            sofr = _signed_rate_decimal(sofr_apr_pct) if sofr_apr_pct is not None else None

            healthy = [s for s in scores if not s.stress_reasons]
            total_healthy_bal = sum((s.venue.current_balance_usd for s in healthy), _ZERO)
            if total_healthy_bal > _ZERO:
                weighted_apy = sum(
                    (s.venue.current_balance_usd * s.net_risk_adj_apy_pct for s in healthy),
                    _ZERO,
                ) / total_healthy_bal
            elif healthy:
                weighted_apy = sum((s.net_risk_adj_apy_pct for s in healthy), _ZERO) / Decimal(len(healthy))
            else:
                weighted_apy = None

            if tbill_benchmark_apr_pct is not None:
                tbill = _signed_rate_decimal(tbill_benchmark_apr_pct)
            else:
                bill_candidates = [
                    s.net_risk_adj_apy_pct
                    for s in healthy
                    if s.venue.asset in ("USYC", "TBILL", "USTB", "OUSG", "SGOV")
                    or s.venue.liquidity_tier == "T24_DAY"
                ]
                tbill = max(bill_candidates) if bill_candidates else weighted_apy

            t0_healthy = [s.net_risk_adj_apy_pct for s in healthy if s.venue.liquidity_tier == T0]
            best_t0 = max(t0_healthy) if t0_healthy else None
            idle_baseline = tbill if tbill is not None else best_t0

            if box_mid is None or tbill is None:
                regime = "UNKNOWN_FAIL_CLOSED"
                triggered = True
                mult = Decimal("0.50")
                allow_borrow = False
                lend_spike = False
                eff_defcon = _more_severe_treasury_defcon(defcon_level, "DEFCON_2_SEVERE")
                box_over_tbill_bp = None
                box_over_sofr_bp = None
                net_pickup_bp = None
                action = "FAIL_CLOSED_HOLD_T0_RESERVE"
            else:
                box_over_tbill_bp = (box_mid - tbill) * Decimal("100")
                box_over_sofr_bp = (box_mid - sofr) * Decimal("100") if sofr is not None else None
                net_pickup_bp = (
                    (box_lend - idle_baseline) * Decimal("100")
                    if (box_lend is not None and idle_baseline is not None)
                    else None
                )
                if box_over_tbill_bp >= crisis_bp:
                    regime = "CRISIS"
                    triggered = True
                    mult = Decimal("0.25")
                    allow_borrow = False
                    lend_spike = bool(box_lend is not None and box_lend > tbill)
                    eff_defcon = "DEFCON_1_EMERGENCY"
                    action = "CRISIS_DELEVERAGE_AND_LEND_INTO_BOX_SPIKE" if lend_spike else "CRISIS_DELEVERAGE_TO_T0"
                elif box_over_tbill_bp >= stress_bp:
                    regime = "STRESS"
                    triggered = True
                    mult = Decimal("0.50")
                    allow_borrow = False
                    lend_spike = bool(box_lend is not None and box_lend > tbill)
                    eff_defcon = _more_severe_treasury_defcon(defcon_level, "DEFCON_2_SEVERE")
                    action = "BOX_STRESS_DELEVERAGE_AND_LEND_INTO_SPIKE" if lend_spike else "BOX_STRESS_DELEVERAGE"
                elif box_over_tbill_bp >= elev_bp:
                    regime = "ELEVATED"
                    triggered = False
                    mult = Decimal("0.75")
                    allow_borrow = True
                    lend_spike = False
                    eff_defcon = _more_severe_treasury_defcon(defcon_level, "DEFCON_3_ELEVATED")
                    action = "ELEVATED_TRIM_AND_MONITOR_BOX_SPREAD"
                else:
                    regime = "NORMAL"
                    triggered = False
                    mult = Decimal("1.00")
                    allow_borrow = True
                    lend_spike = False
                    eff_defcon = defcon_level
                    if net_pickup_bp is not None and net_pickup_bp > _ZERO:
                        action = "DEPLOY_IDLE_CASH_TO_R1_BOX_LEND"
                    else:
                        action = "HOLD_TREASURY_TBILL_LADDER"

            allocation = optimize_treasury_allocation(
                venues, now_ms, depeg_haircuts_pct_by_asset, eff_defcon, cfg,
            )
            return {
                "schema": SCHEMA,
                "paper_shadow_only": PAPER_SHADOW_ONLY,
                "live_order_capable": LIVE_ORDER_CAPABLE,
                "execution_mode": EXECUTION_MODE,
                "telemetry_valid": box_mid is not None and tbill is not None and len(scores) > 0,
                "weighted_treasury_apy_pct": weighted_apy,
                "tbill_benchmark_apr_pct": tbill,
                "sofr_apr_pct": sofr,
                "box_mid_apr_pct": box_mid,
                "box_lend_apr_pct": box_lend,
                "box_borrow_apr_pct": box_borrow,
                "box_over_tbill_bp": box_over_tbill_bp,
                "box_over_sofr_bp": box_over_sofr_bp,
                "net_treasury_vs_box_bp": net_pickup_bp,
                "box_stress_regime": regime,
                "box_stress_triggered": triggered,
                "deleverage_multiplier": mult,
                "lend_into_box_spike": lend_spike,
                "allow_new_borrowing": allow_borrow,
                "effective_defcon": eff_defcon,
                "recommended_idle_cash_action": action,
                "stressed_venues": [s.venue.venue_id for s in scores if s.stress_reasons],
                "stale_venues": [s.venue.venue_id for s in scores if "stale_quote" in s.stress_reasons],
                "min_t0_reserve_pct": allocation.min_t0_reserve_pct,
                "max_t7_pct": allocation.max_t7_pct,
                "planned_transfer_count": len(allocation.planned_transfers),
                "rejections": list(allocation.rejections),
                "allocation": allocation,
            }
        except _InvalidInput as exc:
            return {
                "schema": SCHEMA,
                "paper_shadow_only": PAPER_SHADOW_ONLY,
                "live_order_capable": LIVE_ORDER_CAPABLE,
                "execution_mode": EXECUTION_MODE,
                "telemetry_valid": False,
                "weighted_treasury_apy_pct": None,
                "tbill_benchmark_apr_pct": None,
                "sofr_apr_pct": None,
                "box_mid_apr_pct": None,
                "box_lend_apr_pct": None,
                "box_borrow_apr_pct": None,
                "box_over_tbill_bp": None,
                "box_over_sofr_bp": None,
                "net_treasury_vs_box_bp": None,
                "box_stress_regime": "UNKNOWN_FAIL_CLOSED",
                "box_stress_triggered": True,
                "deleverage_multiplier": Decimal("0.50"),
                "lend_into_box_spike": False,
                "allow_new_borrowing": False,
                "effective_defcon": "DEFCON_2_SEVERE",
                "recommended_idle_cash_action": "FAIL_CLOSED_INVALID_TREASURY_OR_BOX_TELEMETRY",
                "stressed_venues": [],
                "stale_venues": [],
                "min_t0_reserve_pct": Decimal("80"),
                "max_t7_pct": Decimal("0"),
                "planned_transfer_count": 0,
                "rejections": [str(exc)],
                "allocation": None,
            }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Build a synthetic dry-run treasury snapshot.")
    parser.add_argument("--offline-sample", action="store_true", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    now_ms = 1_795_651_200_000
    venues = [
        YieldVenue("cash", "Custody cash reserve", "USDC", T0, "900000", "0", 0, 0, 100, 0, 0, ts_ms=now_ms),
        YieldVenue("bills", "Tokenized bills", "USYC", "T24_DAY", "50000", "4.5", 5, 20, 40, 86400, 2, ts_ms=now_ms),
        YieldVenue("lending", "USDC lending", "USDC", "T1_HOURS", "50000", "8", 50, 65, 25, 3600, 3, ts_ms=now_ms),
        YieldVenue("carry", "Stablecoin carry", "USDE", T7, "0", "12", 120, 75, 20, 604800, 4, ts_ms=now_ms),
    ]
    snapshot = build_treasury_yield_snapshot(venues, now_ms, {"USDE": "2"})
    write_atomic(args.out, json.dumps(snapshot, sort_keys=True, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
