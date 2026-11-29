"""Offline credit policy, exposure caps, and counterparty default stress.

Telemetry timestamps are UTC availability times. A snapshot uses rows available
at its explicit now_ms. The score starts at 100 and subtracts coverage shortfall
from 1.10 (150 points per ratio unit), unclean reserve share (0.6 points per
percentage point), 24h and 7d net outflows (1.4 and 0.35 points per percentage
point), withdrawal delay (0.08 points per minute), insurance shortfall from 5%
of OI (1.5 points per percentage point), and audit age (0.12 points per day).
The score is floored at zero. Hard triggers set it to zero immediately.

Rating bands supply policy PD in annual basis points and NAV caps in percent.
Custody and reserve mix determine LGD in percent. ECL is USD exposure times
PD / 10,000 times LGD / 100. These are scenario assumptions without empirical
calibration. Stress uses exposure times LGD with no PD discount. Joint stress
selects the costliest CEX/prime pair after uplift and a combined-exposure cap.

The cap is the lower of the rating and fund NAV limits times the DEFCON
multiplier for CEX/prime custody. The planner matches whole cents against AAA
self-custody and OES headroom. Unmatched demand and subcent excess stay visible.
Proposals model gross principal only. They assume no fees, transfer timing,
withdrawal availability, or completed settlements.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, fields
from decimal import Context, Decimal, InvalidOperation, ROUND_DOWN, localcontext
from itertools import combinations
from pathlib import Path
from tempfile import NamedTemporaryFile

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
SCHEMA = "apex.counterparty_credit.v1"
THREE_PLANE_ISOLATED = True

DEFAULT_MAX_AGE_MS = 86_400_000
DEFCON_5_CALM = "DEFCON_5_CALM"
DEFCON_4_GUARDED = "DEFCON_4_GUARDED"
DEFCON_3_ELEVATED = "DEFCON_3_ELEVATED"
DEFCON_2_SEVERE = "DEFCON_2_SEVERE"
DEFCON_1_EMERGENCY = "DEFCON_1_EMERGENCY"

D = Decimal
Numeric = Decimal | int | str | float
_CTX = Context(prec=100)
_ZERO = D(0)
_CENT = D("0.01")
_INPUT_STEP = D("1e-18")
_INPUT_MAX = D("1e18")
_MAX_TIMESTAMP_MS = 2**63 - 1
_ADDRESS = re.compile(r"0x[0-9a-f]{40}", re.IGNORECASE)
_SHA256 = re.compile(r"[0-9a-f]{64}")
_PRIVATE_KEYS = {
    "seed", "nsec", "wif", "ssn", "email", "phone", "name", "address", "dob",
    "ipaddress", "orders", "raworders", "auth", "token", "cookie", "authorization",
}
_PRIVATE_KEY_PARTS = (
    "privatekey", "privkey", "signingkey", "secret", "apikey", "mnemonic", "passphrase",
    "password", "recoveryphrase", "keystore", "walletseed", "seedphrase", "accesstoken",
    "refreshtoken", "xprv", "credential", "customer", "individualorder", "clientorder",
    "personallyidentifiable", "pii", "fullname", "firstname", "lastname", "phonenumber",
    "emailaddress", "dateofbirth", "passport", "socialsecurity", "accountid", "userid",
)

# Each band specifies minimum score, rating, annual PD in bps, and NAV cap in percent.
_RATINGS = (
    (95, "AAA", D(10), D(35)),
    (90, "AA", D(30), D(25)),
    (85, "A", D(70), D(15)),
    (75, "BBB", D(150), D(10)),
    (60, "BB", D(400), D(5)),
    (50, "B", D(900), D(2)),
    (35, "CCC", D(2500), D(0)),
    (0, "DEFAULT_WATCH", D(7500), D(0)),
)
_LGD_POLICY = {
    "SELF_CUSTODY_ONCHAIN": (D(5), D("0.02")),
    "OES_CUSTODIAN": (D(15), D("0.05")),
    "PRIME_BROKER": (D("32.5"), D("0.15")),
    "CEX_CUSTODIAL": (D(45), D("0.35")),
}
_CUSTODIAL = {"CEX_CUSTODIAL", "PRIME_BROKER"}
_SAFE_HARBOR_PRIORITY = {"SELF_CUSTODY_ONCHAIN": 0, "OES_CUSTODIAN": 1}
_DEFCON_MULTIPLIER = {
    DEFCON_5_CALM: D(1), DEFCON_4_GUARDED: D(1), DEFCON_3_ELEVATED: D(1),
    DEFCON_2_SEVERE: D("0.50"), DEFCON_1_EMERGENCY: D("0.25"),
}
_SNAPSHOT_FIELDS = {
    "schema", "paper_shadow_only", "live_order_capable", "three_plane_isolated", "summary",
    "counterparties", "rebalance_plan", "contagion_stress", "alerts", "content_sha256",
}


@dataclass(frozen=True, slots=True)
class CounterpartyTelemetry:
    venue: str
    custody_type: str
    nav_exposure_usd: Numeric
    por_coverage_ratio: Numeric
    clean_reserve_pct: Numeric
    outflow_24h_pct: Numeric
    outflow_7d_pct: Numeric
    withdrawal_latency_min: Numeric
    withdrawals_halted: bool
    insurance_to_oi_pct: Numeric
    audit_age_days: Numeric
    timestamp_ms: int


_TELEMETRY_FIELDS = {field.name for field in fields(CounterpartyTelemetry)}
TelemetryInput = CounterpartyTelemetry | Mapping


def _number(value: object, field: str, *, maximum: D = _INPUT_MAX) -> D:
    if isinstance(value, bool) or not isinstance(value, (Decimal, int, str, float)):
        raise ValueError(f"{field} must be a finite decimal")
    try:
        number = value if isinstance(value, Decimal) else D(str(value))
    except InvalidOperation:
        raise ValueError(f"{field} must be a finite decimal") from None
    if not number.is_finite() or not 0 <= number <= maximum:
        raise ValueError(f"{field} is outside its finite nonnegative range")
    exact = number.quantize(_INPUT_STEP)
    if exact != number:
        raise ValueError(f"{field} supports at most 18 decimal places")
    return exact if exact else _ZERO


def _clock(value: object, field: str, *, minimum: int = 0) -> int:
    if type(value) is not int or not minimum <= value <= _MAX_TIMESTAMP_MS:
        raise ValueError(f"{field} must be an integer in its valid millisecond range")
    return value


def _check_key(key: object) -> None:
    if not isinstance(key, str) or _ADDRESS.search(key):
        raise ValueError("invalid field name")
    compact = re.sub(r"[^a-z0-9]", "", key.lower())
    if compact in _PRIVATE_KEYS or any(part in compact for part in _PRIVATE_KEY_PARTS):
        raise ValueError("forbidden private, secret, or customer field")


def _record(value: object, required: set[str], optional: frozenset[str] = frozenset()) -> dict:
    if not isinstance(value, Mapping):
        raise ValueError("expected a field mapping")
    for key in value:
        _check_key(key)
    keys = set(value)
    if required - keys or keys - required - optional:
        raise ValueError("missing or unexpected fields")
    return dict(value)


def _assess(telemetry: TelemetryInput, now_ms: int, max_age_ms: int) -> dict:
    if type(telemetry) is CounterpartyTelemetry:
        raw = {name: getattr(telemetry, name) for name in _TELEMETRY_FIELDS}
    else:
        raw = _record(telemetry, _TELEMETRY_FIELDS)
    venue = raw["venue"]
    if not isinstance(venue, str) or not venue.strip() or not venue.isprintable() or len(venue) > 128:
        raise ValueError("venue must be a nonempty printable identifier of at most 128 characters")
    venue = _ADDRESS.sub(lambda match: match[0][:6].lower() + "..." + match[0][-4:].lower(), venue.strip())
    _check_key(venue)
    custody = raw["custody_type"]
    if not isinstance(custody, str) or custody not in _LGD_POLICY:
        raise ValueError("unknown custody_type")
    timestamp = _clock(raw["timestamp_ms"], "timestamp_ms")
    if timestamp > now_ms:
        raise ValueError("telemetry timestamp_ms is in the future")
    halted = raw["withdrawals_halted"]
    if type(halted) is not bool:
        raise ValueError("withdrawals_halted must be a boolean")

    numbers = {}
    percent_fields = {"clean_reserve_pct", "outflow_24h_pct", "outflow_7d_pct"}
    for name in sorted(_TELEMETRY_FIELDS - {"venue", "custody_type", "timestamp_ms", "withdrawals_halted"}):
        numbers[name] = _number(raw[name], name, maximum=D(100) if name in percent_fields else _INPUT_MAX)
    exposure = numbers["nav_exposure_usd"]
    coverage = numbers["por_coverage_ratio"]
    unclean_pct = 100 - numbers["clean_reserve_pct"]
    outflow_day = numbers["outflow_24h_pct"]
    age_ms = now_ms - timestamp
    reasons = [reason for triggered, reason in (
        (halted, "WITHDRAWALS_HALTED"),
        (coverage < 1, "POR_UNDERCOVERED"),
        (outflow_day >= 25, "OUTFLOW_24H_CRITICAL"),
        (age_ms > max_age_ms, "STALE_TELEMETRY"),
    ) if triggered]

    score = max(_ZERO, 100 - (
        max(_ZERO, D("1.10") - coverage) * 150
        + unclean_pct * D("0.60")
        + outflow_day * D("1.40")
        + numbers["outflow_7d_pct"] * D("0.35")
        + numbers["withdrawal_latency_min"] * D("0.08")
        + max(_ZERO, 5 - numbers["insurance_to_oi_pct"]) * D("1.50")
        + numbers["audit_age_days"] * D("0.12")
    ))
    if reasons:
        score = _ZERO
    _, rating, pd_bps, rating_cap = next(band for band in _RATINGS if score >= band[0])
    base_lgd, reserve_weight = _LGD_POLICY[custody]
    lgd = min(D(100), base_lgd + reserve_weight * unclean_pct + max(_ZERO, 1 - coverage) * 50)
    return {
        "venue": venue, "custody_type": custody, "timestamp_ms": timestamp, "telemetry_age_ms": age_ms,
        "withdrawals_halted": halted, **numbers, "credit_score": score, "credit_rating": rating,
        "pd_bps": pd_bps, "lgd_pct": lgd, "rating_cap_pct": rating_cap,
        "expected_credit_loss_usd": exposure * (pd_bps / 10000) * (lgd / 100), "reasons": reasons,
    }


def score_counterparty_credit(
    telemetry: TelemetryInput, *, now_ms: int, max_age_ms: int = DEFAULT_MAX_AGE_MS,
) -> dict:
    """Score one telemetry row using only information available at now_ms."""
    with localcontext(_CTX):
        return _assess(telemetry, _clock(now_ms, "now_ms"), _clock(max_age_ms, "max_age_ms", minimum=1))


def _assess_portfolio(counterparties: Iterable[TelemetryInput], now_ms: int, max_age_ms: int) -> list[dict]:
    _clock(now_ms, "now_ms")
    _clock(max_age_ms, "max_age_ms", minimum=1)
    if isinstance(counterparties, (str, bytes, Mapping)) or not isinstance(counterparties, Iterable):
        raise ValueError("counterparties must be an iterable of telemetry rows")
    rows = sorted((_assess(row, now_ms, max_age_ms) for row in counterparties), key=lambda row: row["venue"])
    if not rows:
        raise ValueError("at least one counterparty telemetry row is required")
    if len({row["venue"].casefold() for row in rows}) != len(rows):
        raise ValueError("venue identifiers must be unique after masking")
    return rows


def _fund_nav(value: Numeric) -> D:
    nav = _number(value, "total_fund_nav_usd")
    if not nav:
        raise ValueError("total_fund_nav_usd must be positive")
    return nav


def _cent_floor(value: D) -> D:
    return value.quantize(_CENT, rounding=ROUND_DOWN)


def _rebalance(rows: list[dict], nav: D, max_single_venue_nav_pct: Numeric, defcon: str) -> dict:
    max_pct = _number(max_single_venue_nav_pct, "max_single_venue_nav_pct", maximum=D(100))
    if not isinstance(defcon, str) or defcon not in _DEFCON_MULTIPLIER:
        raise ValueError("unknown DEFCON level")

    actions = []
    destinations = []
    for row in rows:
        custody = row["custody_type"]
        exposure = row["nav_exposure_usd"]
        multiplier = _DEFCON_MULTIPLIER[defcon] if custody in _CUSTODIAL else D(1)
        cap = _cent_floor(nav * min(row["rating_cap_pct"], max_pct) / 100 * multiplier)
        excess = max(_ZERO, exposure - cap)
        requested = _cent_floor(excess)
        recommendation = "HOLD"
        if excess:
            recommendation = "EVACUATE_IMMEDIATELY" if row["credit_rating"] == "DEFAULT_WATCH" else "TRIM_TO_CAP"
        action = {
            "venue": row["venue"], "credit_rating": row["credit_rating"], "action": recommendation,
            "current_exposure_usd": exposure, "exposure_cap_usd": cap,
            "new_deposit_cap_usd": _cent_floor(max(_ZERO, cap - exposure)),
            "requested_outflow_usd": requested, "unallocated_outflow_usd": requested,
            "subcent_excess_usd": excess - requested, "withdrawals_halted": row["withdrawals_halted"],
            "dry_run_only": True, "requires_owner_approval": True,
        }
        actions.append(action)
        if row["credit_rating"] == "AAA" and custody in _SAFE_HARBOR_PRIORITY and action["new_deposit_cap_usd"]:
            destinations.append((_SAFE_HARBOR_PRIORITY[custody], action["venue"], action))

    destinations.sort()
    sources = sorted(actions, key=lambda a: (
        a["action"] != "EVACUATE_IMMEDIATELY", -a["requested_outflow_usd"], a["venue"],
    ))
    proposals = []
    outflows, inflows = {}, {}
    destination_index = 0
    for source in sources:
        while source["unallocated_outflow_usd"] and destination_index < len(destinations):
            _, _, target = destinations[destination_index]
            amount = min(source["unallocated_outflow_usd"], target["new_deposit_cap_usd"])
            source["unallocated_outflow_usd"] -= amount
            target["new_deposit_cap_usd"] -= amount
            if not target["new_deposit_cap_usd"]:
                destination_index += 1
            sender, receiver = source["venue"], target["venue"]
            outflows[sender] = outflows.get(sender, _ZERO) + amount
            inflows[receiver] = inflows.get(receiver, _ZERO) + amount
            proposals.append({
                "action": source["action"], "from_venue": sender, "to_venue": receiver, "amount_usd": amount,
                "dry_run_only": True, "requires_owner_approval": True,
            })
    return {
        "defcon": defcon, "max_single_venue_nav_pct": max_pct,
        "dry_run_only": True, "requires_owner_approval": True, "actions": actions, "proposals": proposals,
        "evacuation_outflows": outflows, "safe_harbor_inflows": inflows,
        "total_proposed_outflow_usd": sum(outflows.values(), _ZERO),
        "total_unallocated_outflow_usd": sum((a["unallocated_outflow_usd"] for a in actions), _ZERO),
    }


def plan_counterparty_rebalance(
    counterparties: Iterable[TelemetryInput], *, now_ms: int, total_fund_nav_usd: Numeric,
    max_single_venue_nav_pct: Numeric = 25, defcon: str = DEFCON_5_CALM, max_age_ms: int = DEFAULT_MAX_AGE_MS,
) -> dict:
    """Return an approval-gated dry-run plan with Decimal principal amounts."""
    with localcontext(_CTX):
        rows = _assess_portfolio(counterparties, now_ms, max_age_ms)
        return _rebalance(rows, _fund_nav(total_fund_nav_usd), max_single_venue_nav_pct, defcon)


def _contagion(rows: list[dict], nav: D, contagion_uplift_pct: Numeric) -> dict:
    uplift = _number(contagion_uplift_pct, "contagion_uplift_pct", maximum=D(100))
    losses = [
        (row["nav_exposure_usd"] * row["lgd_pct"] / 100, row["venue"], row)
        for row in rows if row["nav_exposure_usd"]
    ]
    losses.sort(key=lambda item: (-item[0], item[1]))
    single_loss, single_venue, _ = losses[0] if losses else (_ZERO, None, None)
    custodial = [item for item in losses if item[2]["custody_type"] in _CUSTODIAL]
    joint_venues, joint_loss = [], _ZERO
    multiplier = 1 + uplift / 100
    for (left_loss, left_venue, left), (right_loss, right_venue, right) in combinations(custodial, 2):
        exposure = left["nav_exposure_usd"] + right["nav_exposure_usd"]
        pair_loss = min(exposure, (left_loss + right_loss) * multiplier)
        if pair_loss > joint_loss:
            joint_venues, joint_loss = [left_venue, right_venue], pair_loss
    worst_loss_points = max(single_loss, joint_loss) * 100
    bands = ((5, "FORTRESS"), (15, "RESILIENT"), (25, "CONCENTRATED"))
    grade = next((grade for threshold, grade in bands if worst_loss_points <= nav * threshold), "CRITICAL_EXPOSURE")
    return {
        "worst_single_venue": single_venue,
        "worst_single_venue_loss_usd": single_loss,
        "post_worst_default_nav_pct": (nav - single_loss) * 100 / nav,
        "joint_default_venues": joint_venues, "joint_default_loss_usd": joint_loss,
        "post_joint_default_nav_pct": (nav - joint_loss) * 100 / nav if joint_venues else None,
        "contagion_uplift_pct": uplift, "solvency_grade": grade,
    }


def simulate_counterparty_contagion(
    counterparties: Iterable[TelemetryInput], *, now_ms: int, total_fund_nav_usd: Numeric,
    contagion_uplift_pct: Numeric = 25, max_age_ms: int = DEFAULT_MAX_AGE_MS,
) -> dict:
    """Stress conditional default losses, including correlated CEX/prime losses."""
    with localcontext(_CTX):
        rows = _assess_portfolio(counterparties, now_ms, max_age_ms)
        return _contagion(rows, _fund_nav(total_fund_nav_usd), contagion_uplift_pct)


def _json_decimal(value: object) -> str:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise TypeError("expected a finite Decimal")
    if not value:
        return "0"
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _canonical_json(payload: dict) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False,
                      default=_json_decimal).encode("ascii")


def build_counterparty_credit_snapshot(
    counterparties: Iterable[TelemetryInput], *, now_ms: int, total_fund_nav_usd: Numeric,
    max_single_venue_nav_pct: Numeric = 25, defcon: str = DEFCON_5_CALM, contagion_uplift_pct: Numeric = 25,
    max_age_ms: int = DEFAULT_MAX_AGE_MS,
) -> dict:
    """Build a JSON-ready snapshot. Decimal amounts are canonical decimal strings."""
    with localcontext(_CTX):
        rows = _assess_portfolio(counterparties, now_ms, max_age_ms)
        nav = _fund_nav(total_fund_nav_usd)
        plan = _rebalance(rows, nav, max_single_venue_nav_pct, defcon)
        stress = _contagion(rows, nav, contagion_uplift_pct)
        alerts = [
            {"venue": row["venue"], "code": reason}
            for row in rows for reason in row["reasons"]
        ]
        for row, action in zip(rows, plan["actions"]):
            if row["credit_rating"] in {"CCC", "DEFAULT_WATCH"} and not row["reasons"]:
                alerts.append({"venue": row["venue"], "code": "LOW_CREDIT_RATING"})
            if action["unallocated_outflow_usd"]:
                alerts.append({"venue": row["venue"], "code": "INSUFFICIENT_SAFE_HARBOR_CAPACITY"})
        payload = {
            "schema": SCHEMA, "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE, "three_plane_isolated": THREE_PLANE_ISOLATED,
            "summary": {
                "now_ms": now_ms, "max_age_ms": max_age_ms, "total_fund_nav_usd": nav,
                "counterparty_count": len(rows),
                "total_exposure_usd": sum((row["nav_exposure_usd"] for row in rows), _ZERO),
                "total_expected_credit_loss_usd": sum((row["expected_credit_loss_usd"] for row in rows), _ZERO),
            },
            "counterparties": rows, "rebalance_plan": plan, "contagion_stress": stress, "alerts": alerts,
        }
        canonical = _canonical_json(payload)
    return json.loads(canonical) | {"content_sha256": hashlib.sha256(canonical).hexdigest()}


def _check_snapshot_json(value: object) -> None:
    if type(value) is dict:
        for key, item in value.items():
            _check_key(key)
            _check_snapshot_json(item)
    elif type(value) is list:
        for item in value:
            _check_snapshot_json(item)
    elif type(value) is str:
        if _ADDRESS.search(value):
            raise ValueError("snapshot contains an unmasked address")
    elif value is not None and type(value) not in (bool, int):
        raise ValueError("snapshot contains a noncanonical JSON value")


def _dry_run_flags(value: object) -> bool:
    return (type(value) is dict and value.get("dry_run_only") is True
            and value.get("requires_owner_approval") is True)


def verify_counterparty_credit_snapshot(snapshot: Mapping) -> bool:
    """Check schema, privacy, and checksum for an already decoded snapshot."""
    try:
        payload = _record(snapshot, _SNAPSHOT_FIELDS)
        claimed = payload.pop("content_sha256")
        if not isinstance(claimed, str) or not _SHA256.fullmatch(claimed):
            return False
        if (payload["schema"] != SCHEMA or payload["paper_shadow_only"] is not True
                or payload["live_order_capable"] is not False or payload["three_plane_isolated"] is not True):
            return False
        _check_snapshot_json(payload)
        plan = payload["rebalance_plan"]
        if not _dry_run_flags(plan):
            return False
        for field in ("actions", "proposals"):
            items = plan.get(field)
            if type(items) is not list or not all(_dry_run_flags(item) for item in items):
                return False
        return hmac.compare_digest(claimed, hashlib.sha256(_canonical_json(payload)).hexdigest())
    except (ValueError, TypeError, RecursionError):
        return False


def counterparty_credit_digest_series(
    frames: Iterable[Mapping], *, total_fund_nav_usd: Numeric | None = None,
    max_single_venue_nav_pct: Numeric = 25, defcon: str = DEFCON_5_CALM, contagion_uplift_pct: Numeric = 25,
    max_age_ms: int = DEFAULT_MAX_AGE_MS,
) -> list[int]:
    """Return one integer SHA-256 per independent availability frame for replay.

    Each frame supplies now_ms and counterparties, and can supply its own NAV.
    A malformed frame returns -1 so perturbed future rows cannot stop evaluation
    of valid prefixes in prove_causality.
    """
    digests = []
    for frame in frames:
        try:
            row = _record(frame, {"now_ms", "counterparties"}, frozenset({"total_fund_nav_usd"}))
            snapshot = build_counterparty_credit_snapshot(
                row["counterparties"], now_ms=row["now_ms"],
                total_fund_nav_usd=row.get("total_fund_nav_usd", total_fund_nav_usd),
                max_single_venue_nav_pct=max_single_venue_nav_pct, defcon=defcon,
                contagion_uplift_pct=contagion_uplift_pct, max_age_ms=max_age_ms,
            )
            digests.append(int(snapshot["content_sha256"], 16))
        except ValueError:
            digests.append(-1)
    return digests


# ---------------------------------------------------------------------------
# Wave 30-A Opt-In Hooks: Drift Hard-Block & Unified Risk Mesh Credit Screen
# ---------------------------------------------------------------------------

DRIFT_PROGRAM_ID = "dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH"
_DRIFT_VENUE_RE = re.compile(r"(?<![a-z0-9])drift(?:[_-]?(?:v[0-9]+|perp|protocol|dex|solana))?(?![a-z0-9])", re.IGNORECASE)
_MESH_TO_CREDIT_DEFCON = {
    "DEFCON_5_NOMINAL": DEFCON_5_CALM,
    "DEFCON_4_GUARDED": DEFCON_4_GUARDED,
    "DEFCON_3_ELEVATED": DEFCON_3_ELEVATED,
    "DEFCON_2_SEVERE": DEFCON_2_SEVERE,
    "DEFCON_1_LOCKDOWN": DEFCON_1_EMERGENCY,
    DEFCON_5_CALM: DEFCON_5_CALM,
    DEFCON_4_GUARDED: DEFCON_4_GUARDED,
    DEFCON_3_ELEVATED: DEFCON_3_ELEVATED,
    DEFCON_2_SEVERE: DEFCON_2_SEVERE,
    DEFCON_1_EMERGENCY: DEFCON_1_EMERGENCY,
}


def is_drift_venue(value: object) -> bool:
    """Return True if a venue/protocol/program identifier matches Drift (hard-blocked)."""
    if not isinstance(value, str):
        return False
    text = value.strip()
    if not text:
        return False
    if DRIFT_PROGRAM_ID in text:
        return True
    return bool(_DRIFT_VENUE_RE.search(text))


def screen_counterparty_credit_for_mesh(
    counterparties: Iterable[TelemetryInput],
    *,
    now_ms: int,
    total_fund_nav_usd: Numeric,
    max_single_venue_nav_pct: Numeric = 25,
    defcon: str = DEFCON_5_CALM,
    contagion_uplift_pct: Numeric = 25,
    max_age_ms: int = DEFAULT_MAX_AGE_MS,
    withdrawal_latency_quarantine_min: Numeric = 120,
    enforce_drift_hard_block: bool = True,
) -> dict:
    """Opt-in Wave 30-A hook: assess counterparty credit with Drift hard-block and quarantine set.

    Never alters existing `build_counterparty_credit_snapshot` behavior; strictly dry-run and
    viewer-safe, while unconditionally keeping `reduce_only` / evacuation permitted.
    """
    if not isinstance(defcon, str) or defcon not in _MESH_TO_CREDIT_DEFCON:
        raise ValueError("unknown DEFCON level")
    credit_defcon = _MESH_TO_CREDIT_DEFCON[defcon]
    if type(enforce_drift_hard_block) is not bool:
        raise ValueError("enforce_drift_hard_block must be a boolean")

    with localcontext(_CTX):
        latency_cut = _number(withdrawal_latency_quarantine_min, "withdrawal_latency_quarantine_min")
        rows = _assess_portfolio(counterparties, now_ms, max_age_ms)
        nav = _fund_nav(total_fund_nav_usd)
        drift_venues: list[str] = []
        quarantined: dict[str, list[str]] = {}

        for row in rows:
            reasons = list(row["reasons"])
            is_drift = enforce_drift_hard_block and is_drift_venue(row["venue"])
            if is_drift:
                drift_venues.append(row["venue"])
                if "DRIFT_HARD_BLOCKED" not in reasons:
                    reasons.append("DRIFT_HARD_BLOCKED")
                row["credit_score"] = _ZERO
                row["credit_rating"] = "DEFAULT_WATCH"
                row["pd_bps"] = D(7500)
                row["rating_cap_pct"] = _ZERO
                row["expected_credit_loss_usd"] = row["nav_exposure_usd"] * (row["pd_bps"] / 10000) * (row["lgd_pct"] / 100)
                row["reasons"] = reasons
            row["drift_hard_blocked"] = is_drift

            v_q_reasons: list[str] = []
            if is_drift:
                v_q_reasons.append("DRIFT_HARD_BLOCKED")
            if row["withdrawals_halted"]:
                v_q_reasons.append("WITHDRAWALS_HALTED")
            if row["por_coverage_ratio"] < 1:
                v_q_reasons.append("POR_UNDERCOVERED")
            if row["outflow_24h_pct"] >= 25:
                v_q_reasons.append("OUTFLOW_24H_CRITICAL")
            if row["telemetry_age_ms"] > max_age_ms:
                v_q_reasons.append("STALE_TELEMETRY")
            if row["withdrawal_latency_min"] >= latency_cut:
                v_q_reasons.append("WITHDRAWAL_LATENCY_CRITICAL")
            if row["credit_rating"] in {"CCC", "DEFAULT_WATCH"}:
                v_q_reasons.append(f"CREDIT_RATING_{row['credit_rating']}")
            if v_q_reasons:
                quarantined[row["venue"]] = sorted(set(v_q_reasons))

        plan = _rebalance(rows, nav, max_single_venue_nav_pct, credit_defcon)
        for action in plan["actions"]:
            if action["venue"] in drift_venues:
                action["exposure_cap_usd"] = _ZERO
                action["new_deposit_cap_usd"] = _ZERO
                if action["current_exposure_usd"] > _ZERO:
                    action["action"] = "EVACUATE_IMMEDIATELY"
                else:
                    action["action"] = "BLOCKED_DRIFT_ZERO_CAP"
        stress = _contagion(rows, nav, contagion_uplift_pct)

        return {
            "pillar": "counterparty_credit",
            "source_schema": SCHEMA,
            "now_ms": now_ms,
            "max_age_ms": max_age_ms,
            "defcon": defcon,
            "total_fund_nav_usd": nav,
            "total_exposure_usd": sum((row["nav_exposure_usd"] for row in rows), _ZERO),
            "total_expected_credit_loss_usd": sum((row["expected_credit_loss_usd"] for row in rows), _ZERO),
            "counterparties": rows,
            "rebalance_plan": plan,
            "contagion_stress": stress,
            "quarantined_venues": sorted(quarantined),
            "venue_quarantine_reasons": quarantined,
            "drift_hard_blocked_venues": sorted(drift_venues),
            "drift_executable_allowed": False,
            "reduce_only_always_allowed": True,
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "three_plane_isolated": THREE_PLANE_ISOLATED,
        }


def _write_snapshot(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(mode="wb", dir=path.parent, prefix=f".{path.name}.", suffix=".tmp",
                                delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(_canonical_json(payload) + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write an offline counterparty credit sample")
    parser.add_argument("--offline-sample", action="store_true", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    now_ms = 1_720_000_000_000
    rows = [
        CounterpartyTelemetry("Sample stressed CEX", "CEX_CUSTODIAL", 20000, "0.95", 40, 28, 47,
                              180, True, 1, 90, now_ms),
        CounterpartyTelemetry("Sample self custody", "SELF_CUSTODY_ONCHAIN", 0, "1.10", 100, 0, 0,
                              0, False, 5, 0, now_ms),
        CounterpartyTelemetry("Sample prime broker", "PRIME_BROKER", 10000, "1.10", 100, 0, 0,
                              0, False, 5, 0, now_ms),
    ]
    _write_snapshot(args.out, build_counterparty_credit_snapshot(
        rows, now_ms=now_ms, total_fund_nav_usd=100000, defcon=DEFCON_2_SEVERE,
    ))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
