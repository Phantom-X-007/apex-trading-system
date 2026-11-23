"""APEX Wave 16A Systemic Infrastructure Engine #1 — Priority-Tiered Reduction-First API Rate-Limit Governor.

Formal Mathematical & Operational Specification
===============================================

1. Problem Statement (`gpt-6.2-sol` Systemic Blind Spot #2 — Crash-Burst API Starvation)
----------------------------------------------------------------------------------------
During volatile liquidation cascades, concurrent research jobs (`hl_shadow`, `hl_xyz`,
`tape_lab`, `wallet_book`), market-data pollers, and UI telemetry warmers flood shared
per-IP and per-account exchange REST/WS rate budgets (`HTTP 429`). Under an unprotected
FIFO token bucket, low-priority reads exhaust the venue window right when risk stops,
emergency `HALT`/`FLATTEN` closes, open-order cancels, and fill reconciliation require
immediate API access. Starving risk-reducing orders converts survivable market shocks
into forced liquidations or stale, unhedged inventory.

This module implements a strictly offline, deterministic, pure-stdlib, priority-tiered
rate-limit governor with hard non-preemptible reservations that mathematically guarantee
risk-reduction and cancel/reconciliation headroom under extreme `10x` concurrent polling
floods and `HTTP 429` storms.

2. Domain & Safety Invariants (`docs/GROUND_TRUTH.md` §0, §1, §4, §6)
---------------------------------------------------------------------
- Pure Python stdlib ONLY: zero network calls, zero disk I/O, zero ambient wall-clock
  reads (`time.time()`, `time.monotonic()`, `datetime.now()` are strictly absent),
  zero random number generation, zero credential/secret reads, and zero signing imports.
- Explicit monotonic clock discipline: every state-evaluating or state-mutating call
  accepts an explicit integer UTC millisecond timestamp `now_ms: int` (rejecting
  `bool`, `float`/`NaN`/`Inf`, negative, or non-monotonic timestamps fail-closed).
- Strict execution boundary:
  - `EXECUTION_MODE = "PAPER_SHADOW_ONLY"`
  - `PAPER_SHADOW_ONLY = True`
  - `LIVE_ORDER_CAPABLE = False`
  - Any entrypoint invoked with `live=True` fails closed immediately with
    `PermissionError`. Passing offline stress proofs NEVER authorizes live capital or
    live order submission.
- Strict RFC-8259 JSON serialization (`allow_nan=False`, `-0.0` normalized to `0.0`).
- Exact `decimal.Decimal` arithmetic for all rate capacities, reservations, window
  accounting, and headroom checks (eliminating IEEE-754 accumulation drift).

3. Four Strict Priority Tiers & Hard Non-Preemptible Budget Partitioning
------------------------------------------------------------------------
For each venue $v$ with sliding window $W_v > 0$ (ms), total IP/request weight capacity
$C_v > 0$, and address/action nonce budget $A_v > 0$ (both tracked identically via exact
sliding-window ledgers over the half-open interval $(t - W_v, t]$, expiring any event
with $t_e + W_v \\le t$):

Let hard reservation fractions satisfy:
    - $\\rho_0 \\ge 0.35$ (`P0_KILL_REDUCE` hard reserved floor $\\ge 35\\%$)
    - $\\rho_1 \\ge 0.25$ (`P1_CANCEL_RECON` hard reserved floor $\\ge 25\\%$)
    - $\\rho_0 + \\rho_1 < 1.00$ (default $\\rho_0 = 0.35, \\rho_1 = 0.25 \\implies \\rho_{01} = 0.60$)
    - $\\theta_3 \\le 0.60$ (`P3_RESEARCH_POLL` immediate utilization shed threshold $\\le 60\\%$)

Define reserved floors $R_0 = \\rho_0 C_v$, $R_1 = \\rho_1 C_v$, $R_{01} = R_0 + R_1$,
emergency overdraft cap $\\text{OD}_v = \\delta_{\\text{od}} C_v$, total modeled venue
envelope $E_v = C_v + \\text{OD}_v$, explicit reserved `P0+P1` emergency budget
$B_{01} = R_0 + R_1 + \\text{OD}_v$ (strictly independent of lower-tier usage), and
lower-tier shared ceiling $S_v = E_v - B_{01} = C_v - R_{01}$. Let active
sliding-window usage by tier be $U_0(t), U_1(t), U_2(t), U_3(t)$ with lower-tier
usage $U_{\\text{low}}(t) = U_2(t) + U_3(t)$, total active usage
$U(t) = \\sum_{k=0}^{3} U_k(t)$, and utilization ratio $u(t) = U(t) / C_v$.
Define unused `P0` reserved floor:
    $$P_0^{\\text{rem}}(t) = \\max\\bigl(0,\\; R_0 - U_0(t)\\bigr).$$

Admission rules for a request of weight $w > 0$ (and identically for `action_units > 0`
on the address/action lane $A_v$, applied atomically so partial lane debits never occur):

1. `P0_KILL_REDUCE` (emergency `HALT`/`FLATTEN`, risk-reducing closes, exchange stop updates):
   - NEVER starved by `P2` or `P3` (and never loses its $R_0 + \\text{OD}_v$ floor to `P1`);
     NEVER blocked by soft `429` backoff or `crash_mode`.
   - Holds an explicit non-preemptible emergency budget strictly independent of lower-tier
     (`P2`/`P3`) usage, capped at the modeled venue envelope $E_v = C_v + \\text{OD}_v$:
         $$U_0(t) + w \\le B_{01} - \\min\\bigl(U_1(t),\\; R_1\\bigr) \\quad \\text{and} \\quad U(t) + w \\le E_v.$$
     Because lower tiers can draw at most $S_v = E_v - B_{01}$ and `P1` enforces
     $U_{\\text{low}}(t) + U_1(t) \\le C_v - R_0$, the envelope bound $U(t) + w \\le E_v$
     is mathematically invariant to `P2`/`P3` traffic: `P0` headroom is identical whether
     `P2`/`P3` is idle or saturated at $S_v$.
   - Granted normally (`GRANTED`) when $U(t) + w \\le C_v$, and granted as
     `GRANTED_EMERGENCY_OVERDRAFT` when $C_v < U(t) + w \\le E_v$ within its emergency
     budget (mirroring `apex/ratelimit.py` `DEBT_FLOOR = -CAPACITY`), accruing window
     debt that blocks lower tiers (including `P1`) until the window replenishes.
   - Any `P1_CANCEL_RECON` or `P2_OPEN_REBALANCE` request tagged `is_risk_reducing=True`
     is automatically escalated to effective tier `P0_KILL_REDUCE`. A `P3_RESEARCH_POLL`
     request claiming `is_risk_reducing=True` is rejected fail-closed (`ValueError`) to
     prevent read-only poller privilege spoofing.

2. `P1_CANCEL_RECON` (order cancels, open-order/fill reconciliation, margin health reads):
   - Hard reserved floor $R_1 \\ge 25\\%$ of total venue budget, protected strictly
     independently of lower-tier `P2`/`P3` usage so lower-tier traffic can NEVER starve
     `P1`'s reserved floor even when `P0` consumes above $R_0$ inside the envelope.
   - Exempt from `429` backoff cooldown and `crash_mode=True`; actual liveness
     (`p1_remains_alive`) is evaluated truthfully via the exact same lane admission
     formula as real `P1` requests (returning `False` when `P0` overdraft debt or
     exhausted headroom blocks `P1`).
   - Admitted whenever $w \\le \\max(\\text{normal},\\; \\text{dedicated})$, where
     $\\text{normal} = \\max(0, C_v - U(t) - P_0^{\\text{rem}}(t))$ and
     $\\text{dedicated} = \\max(0, \\min(R_1 - U_1(t), C_v - U_0(t) - U_1(t) - P_0^{\\text{rem}}(t), E_v - U(t)))$,
     guaranteeing `P1` never encroaches on `P0`'s unused $35\\%$ floor or exceeds $E_v$,
     halts when `P0+P1` exhausts normal capacity $C_v$, and ALWAYS retains its full
     reserved $25\\%$ floor independently of `P2`/`P3` traffic.

3. `P2_OPEN_REBALANCE` (new risk-increasing openings & non-urgent rebalances):
   - Blocked immediately if `crash_mode=True` or `P2` is in `429` cooldown/degraded state.
   - Permitted ONLY within the lower-tier slice $S_v = E_v - B_{01} = C_v - R_{01}$:
         $$U_{\\text{low}}(t) + w \\le E_v - B_{01} \\quad \\text{and} \\quad C_v - (U(t) + w) \\ge R_0 + R_1.$$

4. `P3_RESEARCH_POLL` (candles, funding scans, UI warmers, telemetry polls):
   - Shed IMMEDIATELY whenever ANY of the following hold:
       (a) `crash_mode=True`,
       (b) any `429` backoff is active (`now_ms < p3_backoff_until_ms` or `p2_backoff_active`),
       (c) current utilization $u(t) \\ge \\theta_3$ (`0.60`) or post-request utilization
           $(U(t) + w)/C_v \\ge \\theta_3$,
       (d) lower-tier usage would exceed $S_v = E_v - B_{01}$ or remaining capacity after
           $w$ would encroach on `P0+P1` reserves ($C_v - (U(t) + w) < R_0 + R_1$).

4. Adaptive `HTTP 429` Backoff & State Transitions
--------------------------------------------------
On `record_429(venue, now_ms, retry_after_ms=None)`:
- Increments `consecutive_429s` (reset automatically once `now_ms >= p3_backoff_until_ms`).
- Exponential delay $\\Delta_{\\text{exp}} = \\min(\\text{max\\_backoff\\_ms},\\; \\text{base\\_backoff\\_ms} \\cdot 2^{\\min(k-1, 10)})$.
- `P2` cooldown: $\\Delta_{P2} = \\max(\\Delta_{\\text{exp}},\\; \\text{retry\\_after\\_ms or } 0)$.
- `P3` cooldown: $\\Delta_{P3} = \\min(\\max(2 \\cdot \\text{max\\_backoff\\_ms},\\; \\Delta_{P2}),\\; 2 \\cdot \\Delta_{P2})$
  so `P0` -> `P1` -> `P2` recover strictly ahead of `P3` pollers (preventing instant re-flood).
- `P0` and `P1` remain alive throughout `429` cooldown.

5. Crash, Disconnect & Failure-Mode Invariants (`docs/GROUND_TRUTH.md` §0.3)
----------------------------------------------------------------------------
- Non-monotonic / negative / `bool` / `NaN` clocks: rejected before state mutation.
- Invalid weights (`<= 0`, `NaN`, `Inf`, `bool`), invalid `action_units`, unknown venues,
  unknown priority tiers, or `P3` risk-reduction spoofing: fail closed with `ValueError`
  (or `UnknownVenueError(ValueError, KeyError)` for unknown venues) and zero state mutation.
- Tamper-evident rolling SHA-256 event chain (`chain_hash_sha256`) plus verifiable
  snapshot digest (`telemetry_sha256`) ensure deterministic replay and auditability.
- Honest multi-venue provenance: `hyperliquid` carries the published `1,200` weight/min
  IP quota from `apex/ratelimit.py:37` (with address action quota explicitly flagged
  `address_quota_verified = False` per `docs/GROUND_TRUTH.md` §1.1); all non-Hyperliquid
  venues (`binance`, `bybit`, `okx`, `deribit`, `intafaced`) explicitly carry
  `quota_verified = False` and `order_path = "none"`.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_EVEN
from enum import Enum
import hashlib
import json
import math
import re
from typing import Any, Deque, Dict, List, Mapping, Optional, Sequence, Set, Tuple, Union


# ---------------------------------------------------------------------------
# 0. Execution Boundary, Schema & Hard Reserve Constants
# ---------------------------------------------------------------------------

SCHEMA_VERSION: str = "APEX_WAVE16A_PRIORITY_RATELIMIT_GOVERNOR_V1"
STRESS_SCHEMA_VERSION: str = "APEX_WAVE16A_RATELIMIT_STRESS_V1"
SUMMARY_SCHEMA_VERSION: str = "APEX_WAVE16A_RATELIMIT_SUMMARY_V1"

EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
live_order_capable: bool = False
LIVE_ORDER_AUTHORITY: bool = False

MIN_P0_RESERVE_FRAC: Decimal = Decimal("0.35")
MIN_P1_RESERVE_FRAC: Decimal = Decimal("0.25")
MAX_P3_SHED_UTILIZATION: Decimal = Decimal("0.60")
DEFAULT_P0_RESERVE_FRAC: Decimal = Decimal("0.35")
DEFAULT_P1_RESERVE_FRAC: Decimal = Decimal("0.25")
DEFAULT_P3_SHED_UTILIZATION: Decimal = Decimal("0.60")
DEFAULT_P0_OVERDRAFT_FRAC: Decimal = Decimal("1.00")

_ZERO: Decimal = Decimal("0")
_ONE: Decimal = Decimal("1")
_GENESIS_HASH: str = hashlib.sha256(
    b"APEX_WAVE16A_PRIORITY_RATELIMIT_GOVERNOR_V1:GENESIS"
).hexdigest()

# Pure Hyperliquid weight constants mirroring apex/ratelimit.py:48-53 (zero I/O)
HL_INFO_2_TYPES: frozenset[str] = frozenset({
    "l2Book",
    "allMids",
    "clearinghouseState",
    "orderStatus",
    "spotClearinghouseState",
    "exchangeStatus",
})
HL_INFO_60_TYPES: frozenset[str] = frozenset({"userRole"})
HL_INFO_DEFAULT_WEIGHT: int = 20
HL_ITEMS_PER_WEIGHT: Mapping[str, int] = {
    "candleSnapshot": 60,
    "recentTrades": 20,
    "historicalOrders": 20,
    "userFills": 20,
    "userFillsByTime": 20,
    "fundingHistory": 20,
    "userFunding": 20,
    "nonUserFundingUpdates": 20,
    "twapHistory": 20,
    "userTwapSliceFills": 20,
    "userTwapSliceFillsByTime": 20,
    "delegatorHistory": 20,
    "delegatorRewards": 20,
    "validatorStats": 20,
}

# Recursive secret-field guard (aligned with apex/risk/counterparty_credit_monitor.py)
_FORBIDDEN_SECRET_TOKENS: frozenset[str] = frozenset({
    "secret",
    "seed",
    "mnemonic",
    "passphrase",
    "keystore",
    "xprv",
    "wif",
    "nsec",
})
_FORBIDDEN_SECRET_SUBSTRINGS: Tuple[str, ...] = (
    "privatekey",
    "privkey",
    "signingkey",
    "secretkey",
    "apisecret",
    "apikey",
    "secret",
    "mnemonic",
    "passphrase",
    "seedphrase",
    "recoveryphrase",
    "walletseed",
    "masterseed",
    "hdseed",
    "rawkey",
    "keystore",
    "xprv",
    "accesstoken",
    "bearertoken",
)


# ---------------------------------------------------------------------------
# 1. Enums, Exceptions & Pure Validation Helpers
# ---------------------------------------------------------------------------

class UnknownVenueError(ValueError, KeyError):
    """Fail-closed error raised when an unregistered venue name is requested."""

    def __str__(self) -> str:
        return ValueError.__str__(self)


class PriorityTier(str, Enum):
    """Strict 4-level API request priority hierarchy (lowest rank = highest urgency)."""

    P0_KILL_REDUCE = "P0_KILL_REDUCE"
    P1_CANCEL_RECON = "P1_CANCEL_RECON"
    P2_OPEN_REBALANCE = "P2_OPEN_REBALANCE"
    P3_RESEARCH_POLL = "P3_RESEARCH_POLL"

    @property
    def rank(self) -> int:
        return _TIER_RANK[self]


_TIER_RANK: Dict[PriorityTier, int] = {
    PriorityTier.P0_KILL_REDUCE: 0,
    PriorityTier.P1_CANCEL_RECON: 1,
    PriorityTier.P2_OPEN_REBALANCE: 2,
    PriorityTier.P3_RESEARCH_POLL: 3,
}

ALL_PRIORITY_TIERS: Tuple[PriorityTier, ...] = (
    PriorityTier.P0_KILL_REDUCE,
    PriorityTier.P1_CANCEL_RECON,
    PriorityTier.P2_OPEN_REBALANCE,
    PriorityTier.P3_RESEARCH_POLL,
)


class PermitStatus(str, Enum):
    """Deterministic admission decision codes."""

    GRANTED = "GRANTED"
    GRANTED_EMERGENCY_OVERDRAFT = "GRANTED_EMERGENCY_OVERDRAFT"
    DENIED = "DENIED"


def _enforce_paper_shadow_only(live: Any, *, caller: str) -> None:
    """Fail-closed execution boundary guard: reject live=True with PermissionError."""
    if not isinstance(live, bool):
        raise ValueError(f"{caller}: live flag must be a bool, got {type(live).__name__}")
    if live:
        raise PermissionError(
            f"{caller}: live=True is strictly forbidden — "
            f"PriorityRateLimitGovernor operates in {EXECUTION_MODE} "
            f"(LIVE_ORDER_CAPABLE={LIVE_ORDER_CAPABLE})."
        )


def _is_forbidden_secret_key(key: Any) -> bool:
    raw = str(key).strip()
    if not raw:
        return False
    camel_split = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", raw)
    normalized = re.sub(r"[^a-z0-9]+", "_", camel_split.lower()).strip("_")
    if not normalized:
        return False
    if set(normalized.split("_")) & _FORBIDDEN_SECRET_TOKENS:
        return True
    compact = normalized.replace("_", "")
    return any(sub in compact for sub in _FORBIDDEN_SECRET_SUBSTRINGS)


def assert_no_secrets(payload: Any, *, _path: str = "$") -> None:
    """Recursively reject payloads containing secret/key/seed field names."""
    seen: Set[int] = set()

    def _walk(obj: Any, path: str) -> None:
        if obj is None or isinstance(obj, (str, bytes, bytearray, int, float, bool, Decimal)):
            return
        oid = id(obj)
        if oid in seen:
            return
        seen.add(oid)
        try:
            if isinstance(obj, Mapping):
                for k, v in obj.items():
                    ks = str(k)
                    child = f"{path}.{ks}"
                    if _is_forbidden_secret_key(ks):
                        raise ValueError(f"Forbidden secret field rejected at {child}")
                    _walk(v, child)
            elif isinstance(obj, (list, tuple, set, frozenset)):
                for i, item in enumerate(obj):
                    _walk(item, f"{path}[{i}]")
        finally:
            seen.discard(oid)

    _walk(payload, _path)


def _require_non_negative_int(name: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be a non-bool integer, got {value!r}")
    if value < 0:
        raise ValueError(f"{name} must be >= 0, got {value!r}")
    return value


def _require_positive_int(name: str, value: Any) -> int:
    v = _require_non_negative_int(name, value)
    if v <= 0:
        raise ValueError(f"{name} must be > 0, got {value!r}")
    return v


def _require_positive_decimal(name: str, value: Any) -> Decimal:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a positive finite number, not bool ({value!r})")
    if isinstance(value, Decimal):
        dec = value
    elif isinstance(value, int):
        dec = Decimal(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{name} must be finite, got {value!r}")
        dec = Decimal(str(value))
    else:
        raise ValueError(f"{name} must be a positive finite int/float/Decimal, got {value!r}")
    if not dec.is_finite() or dec <= _ZERO:
        raise ValueError(f"{name} must be > 0 and finite, got {value!r}")
    return dec


def _require_non_negative_decimal(name: str, value: Any) -> Decimal:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a non-negative finite number, not bool ({value!r})")
    if isinstance(value, Decimal):
        dec = value
    elif isinstance(value, int):
        dec = Decimal(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{name} must be finite, got {value!r}")
        dec = Decimal(str(value))
    else:
        raise ValueError(f"{name} must be a non-negative finite int/float/Decimal, got {value!r}")
    if not dec.is_finite() or dec < _ZERO:
        raise ValueError(f"{name} must be >= 0 and finite, got {value!r}")
    return dec


def _coerce_priority(priority: Union[PriorityTier, str]) -> PriorityTier:
    if isinstance(priority, PriorityTier):
        return priority
    if isinstance(priority, str):
        key = priority.strip().upper()
        try:
            return PriorityTier[key]
        except KeyError:
            pass
    raise ValueError(
        f"priority must be one of {[t.value for t in ALL_PRIORITY_TIERS]}, got {priority!r}"
    )


def _normalize_venue_name(venue: Any) -> str:
    if not isinstance(venue, str) or not venue.strip():
        raise UnknownVenueError(f"venue must be a non-empty string, got {venue!r}")
    return venue.strip().lower()


def _dec_to_float(val: Decimal, *, ndigits: int = 6) -> float:
    if not val.is_finite():
        raise ValueError(f"Non-finite Decimal cannot be serialized: {val!r}")
    quant = Decimal(10) ** (-ndigits)
    rounded = val.quantize(quant, rounding=ROUND_HALF_EVEN)
    out = float(rounded)
    if not math.isfinite(out):
        raise ValueError(f"Non-finite float conversion: {val!r}")
    return 0.0 if out == 0.0 else out


def _sanitize_json(obj: Any) -> Any:
    """Convert nested structures to strict RFC-8259 JSON-safe primitives (zero NaN/Inf/-0.0)."""
    if obj is None or isinstance(obj, (bool, int, str)):
        return obj
    if isinstance(obj, Enum):
        return obj.value
    if isinstance(obj, Decimal):
        return _dec_to_float(obj)
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise ValueError(f"Non-finite float rejected in RFC-8259 payload: {obj!r}")
        return 0.0 if obj == 0.0 else obj
    if isinstance(obj, Mapping):
        return {str(k): _sanitize_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json(v) for v in obj]
    raise TypeError(f"Unsupported type for strict JSON serialization: {type(obj).__name__}")


def strict_json_dumps(payload: Any) -> str:
    """Serialize payload as canonical strict RFC-8259 JSON (`allow_nan=False`, sorted keys)."""
    assert_no_secrets(payload)
    clean = _sanitize_json(payload)
    return json.dumps(clean, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _sha256_canonical(payload: Any) -> str:
    return hashlib.sha256(strict_json_dumps(payload).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 2. Pure Hyperliquid Request-Weight Helpers (Zero I/O)
# ---------------------------------------------------------------------------

def hl_info_weight(kind: Optional[str]) -> int:
    """Hyperliquid published REST info request base weight (mirrors `apex/ratelimit.py:63`)."""
    if kind in HL_INFO_2_TYPES:
        return 2
    if kind in HL_INFO_60_TYPES:
        return 60
    return HL_INFO_DEFAULT_WEIGHT


def hl_items_weight(kind: Optional[str], n_items: int) -> int:
    """Hyperliquid published per-item additional info weight (mirrors `apex/ratelimit.py:68`)."""
    count = _require_non_negative_int("n_items", n_items)
    per = HL_ITEMS_PER_WEIGHT.get(kind or "")
    if not per or count <= 0:
        return 0
    return (count + per - 1) // per


def hl_exchange_weight(n_actions: int = 1) -> int:
    """Hyperliquid published exchange request weight: 1 + floor(batch / 40) (`apex/ratelimit.py:73`)."""
    count = _require_non_negative_int("n_actions", n_actions)
    return 1 + (count // 40)


# ---------------------------------------------------------------------------
# 3. Venue Rate-Limit Profiles & Honest Verification Provenance
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class VenueRateProfile:
    """Validated per-venue API rate-limit profile with hard priority reserve invariants.

    Provenance mandate (`AGENTS.md` §2 & `docs/GROUND_TRUTH.md` §1):
    - `quota_verified=False` explicitly marks operational quota assumptions that have
      not yet been independently verified against live venue headers/documentation.
    - `address_quota_verified=False` marks address/nonce action limits not verified on-account.
    - `live_order_capable` is unconditionally locked to `False` in this module.
    """

    venue: str
    label: str
    window_ms: int
    capacity_weight: Decimal
    address_action_budget: Decimal
    p0_reserve_frac: Decimal = DEFAULT_P0_RESERVE_FRAC
    p1_reserve_frac: Decimal = DEFAULT_P1_RESERVE_FRAC
    p3_shed_utilization: Decimal = DEFAULT_P3_SHED_UTILIZATION
    p0_emergency_overdraft_frac: Decimal = DEFAULT_P0_OVERDRAFT_FRAC
    base_backoff_ms: int = 2_000
    max_backoff_ms: int = 60_000
    ban_escalation_code: Optional[int] = None
    quota_verified: bool = False
    address_quota_verified: bool = False
    order_path: str = "none"
    live_order_capable: bool = False
    rate_limit_model: str = ""
    verification_note: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.venue, str) or not self.venue.strip():
            raise ValueError(f"venue must be non-empty str, got {self.venue!r}")
        if self.venue != self.venue.strip().lower():
            raise ValueError(f"venue key must be canonical lowercase, got {self.venue!r}")
        if not isinstance(self.label, str) or not self.label.strip():
            raise ValueError(f"{self.venue}: label must be non-empty str")
        _require_positive_int(f"{self.venue}.window_ms", self.window_ms)
        _require_positive_decimal(f"{self.venue}.capacity_weight", self.capacity_weight)
        _require_positive_decimal(f"{self.venue}.address_action_budget", self.address_action_budget)

        p0 = _require_positive_decimal(f"{self.venue}.p0_reserve_frac", self.p0_reserve_frac)
        p1 = _require_positive_decimal(f"{self.venue}.p1_reserve_frac", self.p1_reserve_frac)
        p3_shed = _require_positive_decimal(f"{self.venue}.p3_shed_utilization", self.p3_shed_utilization)
        od = _require_non_negative_decimal(
            f"{self.venue}.p0_emergency_overdraft_frac", self.p0_emergency_overdraft_frac
        )

        if p0 < MIN_P0_RESERVE_FRAC:
            raise ValueError(
                f"{self.venue}: p0_reserve_frac must be >= {MIN_P0_RESERVE_FRAC} (35%), got {p0}"
            )
        if p1 < MIN_P1_RESERVE_FRAC:
            raise ValueError(
                f"{self.venue}: p1_reserve_frac must be >= {MIN_P1_RESERVE_FRAC} (25%), got {p1}"
            )
        if p0 + p1 >= _ONE:
            raise ValueError(
                f"{self.venue}: p0_reserve_frac + p1_reserve_frac must be < 1.0, got {p0 + p1}"
            )
        if p3_shed > MAX_P3_SHED_UTILIZATION:
            raise ValueError(
                f"{self.venue}: p3_shed_utilization must be <= {MAX_P3_SHED_UTILIZATION} (60%), got {p3_shed}"
            )
        if od > _ONE:
            raise ValueError(
                f"{self.venue}: p0_emergency_overdraft_frac must be <= 1.0, got {od}"
            )

        base_bo = _require_positive_int(f"{self.venue}.base_backoff_ms", self.base_backoff_ms)
        max_bo = _require_positive_int(f"{self.venue}.max_backoff_ms", self.max_backoff_ms)
        if max_bo < base_bo:
            raise ValueError(
                f"{self.venue}: max_backoff_ms ({max_bo}) must be >= base_backoff_ms ({base_bo})"
            )
        if self.ban_escalation_code is not None:
            _require_positive_int(f"{self.venue}.ban_escalation_code", self.ban_escalation_code)
        if not isinstance(self.quota_verified, bool):
            raise ValueError(f"{self.venue}.quota_verified must be bool")
        if not isinstance(self.address_quota_verified, bool):
            raise ValueError(f"{self.venue}.address_quota_verified must be bool")
        if not isinstance(self.live_order_capable, bool):
            raise ValueError(f"{self.venue}.live_order_capable must be bool")
        if self.live_order_capable:
            raise PermissionError(
                f"{self.venue}: live_order_capable=True is forbidden in {EXECUTION_MODE}"
            )

    @property
    def p0_weight_floor(self) -> Decimal:
        return self.capacity_weight * self.p0_reserve_frac

    @property
    def p1_weight_floor(self) -> Decimal:
        return self.capacity_weight * self.p1_reserve_frac

    @property
    def protected_weight_floor(self) -> Decimal:
        return self.p0_weight_floor + self.p1_weight_floor

    @property
    def shared_headroom_weight(self) -> Decimal:
        return self.capacity_weight - self.protected_weight_floor

    @property
    def p0_emergency_overdraft_weight(self) -> Decimal:
        return self.capacity_weight * self.p0_emergency_overdraft_frac

    @property
    def effective_weight_envelope(self) -> Decimal:
        return self.capacity_weight + self.p0_emergency_overdraft_weight

    @property
    def p0_emergency_weight_budget(self) -> Decimal:
        return self.p0_weight_floor + self.p0_emergency_overdraft_weight

    @property
    def reserved_p0_p1_weight_budget(self) -> Decimal:
        return self.protected_weight_floor + self.p0_emergency_overdraft_weight

    @property
    def p0_action_floor(self) -> Decimal:
        return self.address_action_budget * self.p0_reserve_frac

    @property
    def p1_action_floor(self) -> Decimal:
        return self.address_action_budget * self.p1_reserve_frac

    @property
    def protected_action_floor(self) -> Decimal:
        return self.p0_action_floor + self.p1_action_floor

    @property
    def shared_headroom_actions(self) -> Decimal:
        return self.address_action_budget - self.protected_action_floor

    @property
    def p0_emergency_overdraft_actions(self) -> Decimal:
        return self.address_action_budget * self.p0_emergency_overdraft_frac

    @property
    def effective_action_envelope(self) -> Decimal:
        return self.address_action_budget + self.p0_emergency_overdraft_actions

    @property
    def p0_emergency_action_budget(self) -> Decimal:
        return self.p0_action_floor + self.p0_emergency_overdraft_actions

    @property
    def reserved_p0_p1_action_budget(self) -> Decimal:
        return self.protected_action_floor + self.p0_emergency_overdraft_actions

    def to_dict(self) -> Dict[str, Any]:
        return _sanitize_json({
            "venue": self.venue,
            "label": self.label,
            "window_ms": self.window_ms,
            "capacity_weight": self.capacity_weight,
            "effective_weight_envelope": self.effective_weight_envelope,
            "address_action_budget": self.address_action_budget,
            "effective_action_envelope": self.effective_action_envelope,
            "p0_reserve_frac": self.p0_reserve_frac,
            "p1_reserve_frac": self.p1_reserve_frac,
            "protected_reserve_frac": self.p0_reserve_frac + self.p1_reserve_frac,
            "shared_headroom_frac": _ONE - (self.p0_reserve_frac + self.p1_reserve_frac),
            "p3_shed_utilization": self.p3_shed_utilization,
            "p0_weight_floor": self.p0_weight_floor,
            "p1_weight_floor": self.p1_weight_floor,
            "protected_weight_floor": self.protected_weight_floor,
            "p0_emergency_weight_budget": self.p0_emergency_weight_budget,
            "reserved_p0_p1_weight_budget": self.reserved_p0_p1_weight_budget,
            "shared_headroom_weight": self.shared_headroom_weight,
            "p0_action_floor": self.p0_action_floor,
            "p1_action_floor": self.p1_action_floor,
            "protected_action_floor": self.protected_action_floor,
            "p0_emergency_action_budget": self.p0_emergency_action_budget,
            "reserved_p0_p1_action_budget": self.reserved_p0_p1_action_budget,
            "shared_headroom_actions": self.shared_headroom_actions,
            "base_backoff_ms": self.base_backoff_ms,
            "max_backoff_ms": self.max_backoff_ms,
            "ban_escalation_code": self.ban_escalation_code,
            "quota_verified": self.quota_verified,
            "address_quota_verified": self.address_quota_verified,
            "order_path": self.order_path,
            "live_order_capable": self.live_order_capable,
            "rate_limit_model": self.rate_limit_model,
            "verification_note": self.verification_note,
        })


VENUE_RATE_PROFILES: Mapping[str, VenueRateProfile] = {
    p.venue: p
    for p in (
        VenueRateProfile(
            venue="hyperliquid",
            label="Hyperliquid",
            window_ms=60_000,
            capacity_weight=Decimal("1200"),
            address_action_budget=Decimal("600"),
            p0_reserve_frac=Decimal("0.35"),
            p1_reserve_frac=Decimal("0.25"),
            p3_shed_utilization=Decimal("0.60"),
            p0_emergency_overdraft_frac=Decimal("1.00"),
            base_backoff_ms=2_000,
            max_backoff_ms=60_000,
            ban_escalation_code=None,
            quota_verified=True,
            address_quota_verified=False,
            order_path="paper_shadow_only",
            live_order_capable=False,
            rate_limit_model="1,200 weight/min per IP (info+exchange) + per-address action/nonce budget",
            verification_note=(
                "IP 1,200 weight/min matches apex/ratelimit.py:37 (published HL docs figure); "
                "per-address nonce/action quota (600/min) is a conservative operational assumption "
                "(address limits are not yet verified in repo per docs/GROUND_TRUTH.md §1.1)."
            ),
        ),
        VenueRateProfile(
            venue="binance",
            label="Binance USD-M",
            window_ms=60_000,
            capacity_weight=Decimal("2400"),
            address_action_budget=Decimal("300"),
            p0_reserve_frac=Decimal("0.35"),
            p1_reserve_frac=Decimal("0.25"),
            p3_shed_utilization=Decimal("0.60"),
            p0_emergency_overdraft_frac=Decimal("1.00"),
            base_backoff_ms=5_000,
            max_backoff_ms=120_000,
            ban_escalation_code=418,
            quota_verified=False,
            address_quota_verified=False,
            order_path="none",
            live_order_capable=False,
            rate_limit_model="per-IP request weight + per-account order count (HTTP 429 -> 418 IP ban)",
            verification_note=(
                "UNVERIFIED operational quota assumption (2,400 IP weight/min, 300 orders/min); "
                "confirm X-MBX-USED-WEIGHT-* and X-MBX-ORDER-COUNT-* headers before live use."
            ),
        ),
        VenueRateProfile(
            venue="bybit",
            label="Bybit",
            window_ms=5_000,
            capacity_weight=Decimal("600"),
            address_action_budget=Decimal("50"),
            p0_reserve_frac=Decimal("0.35"),
            p1_reserve_frac=Decimal("0.25"),
            p3_shed_utilization=Decimal("0.60"),
            p0_emergency_overdraft_frac=Decimal("1.00"),
            base_backoff_ms=2_000,
            max_backoff_ms=30_000,
            ban_escalation_code=None,
            quota_verified=False,
            address_quota_verified=False,
            order_path="none",
            live_order_capable=False,
            rate_limit_model="600 req/5s per IP + 10 create-order/s per UID (X-Bapi-Limit-*)",
            verification_note=(
                "UNVERIFIED operational quota assumption based on apex/venue_profiles.py:89; "
                "confirm X-Bapi-Limit-Status headers per account tier."
            ),
        ),
        VenueRateProfile(
            venue="okx",
            label="OKX",
            window_ms=2_000,
            capacity_weight=Decimal("120"),
            address_action_budget=Decimal("60"),
            p0_reserve_frac=Decimal("0.35"),
            p1_reserve_frac=Decimal("0.25"),
            p3_shed_utilization=Decimal("0.60"),
            p0_emergency_overdraft_frac=Decimal("1.00"),
            base_backoff_ms=2_000,
            max_backoff_ms=30_000,
            ban_escalation_code=None,
            quota_verified=False,
            address_quota_verified=False,
            order_path="none",
            live_order_capable=False,
            rate_limit_model="per-endpoint & per-instrument 2s buckets (confirm per endpoint)",
            verification_note=(
                "UNVERIFIED operational quota assumption (120 weight / 60 actions per 2s); "
                "OKX endpoint limits not yet read from this host per docs/GROUND_TRUTH.md §1.2."
            ),
        ),
        VenueRateProfile(
            venue="deribit",
            label="Deribit",
            window_ms=1_000,
            capacity_weight=Decimal("500"),
            address_action_budget=Decimal("100"),
            p0_reserve_frac=Decimal("0.35"),
            p1_reserve_frac=Decimal("0.25"),
            p3_shed_utilization=Decimal("0.60"),
            p0_emergency_overdraft_frac=Decimal("1.00"),
            base_backoff_ms=3_000,
            max_backoff_ms=60_000,
            ban_escalation_code=10028,
            quota_verified=False,
            address_quota_verified=False,
            order_path="none",
            live_order_capable=False,
            rate_limit_model="sub-account credit pool per 1s (error 10028 terminates session)",
            verification_note=(
                "UNVERIFIED operational credit-pool assumption (500 non-matching / 100 matching "
                "credits per 1s); confirm tier credits before any testnet or live session."
            ),
        ),
        VenueRateProfile(
            venue="intafaced",
            label="Intafaced",
            window_ms=60_000,
            capacity_weight=Decimal("1000"),
            address_action_budget=Decimal("400"),
            p0_reserve_frac=Decimal("0.35"),
            p1_reserve_frac=Decimal("0.25"),
            p3_shed_utilization=Decimal("0.60"),
            p0_emergency_overdraft_frac=Decimal("1.00"),
            base_backoff_ms=2_500,
            max_backoff_ms=60_000,
            ban_escalation_code=None,
            quota_verified=False,
            address_quota_verified=False,
            order_path="none",
            live_order_capable=False,
            rate_limit_model="external svc-trade / exchange-contract gateway quota assumption",
            verification_note=(
                "UNVERIFIED operational quota assumption (1,000 weight/min, 400 actions/min); "
                "Intafaced exchange lives in a separate repository per docs/GROUND_TRUTH.md §0.1."
            ),
        ),
    )
}


def get_venue_rate_profile(venue: str) -> VenueRateProfile:
    """Lookup a canonical `VenueRateProfile`, failing closed on unknown venues."""
    key = _normalize_venue_name(venue)
    prof = VENUE_RATE_PROFILES.get(key)
    if prof is None:
        known = ", ".join(sorted(VENUE_RATE_PROFILES))
        raise UnknownVenueError(f"Unknown venue {venue!r}; registered venues: {known}")
    return prof


# ---------------------------------------------------------------------------
# 4. Deterministic Decision & State Records
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class _WindowEntry:
    ts_ms: int
    tier: PriorityTier
    weight: Decimal
    action_units: Decimal
    is_risk_reducing: bool


@dataclass(frozen=True)
class PermitDecision:
    """Immutable deterministic result of a rate-limit permit request."""

    venue: str
    now_ms: int
    allowed: bool
    status: PermitStatus
    reason: str
    requested_priority: PriorityTier
    effective_priority: PriorityTier
    escalated_for_risk_reduction: bool
    is_risk_reducing: bool
    weight: float
    action_units: int
    overdraft_used: bool
    utilization_ratio: float
    remaining_weight: float
    remaining_action_units: float
    p0_unused_weight_floor: float
    p1_unused_weight_floor: float
    crash_mode: bool
    backoff_429_active: bool
    retry_after_ms: int
    event_seq: int
    chain_hash_sha256: str
    p0_remaining_weight_headroom: float = 0.0
    p0_remaining_action_headroom: float = 0.0
    p1_remaining_weight_headroom: float = 0.0
    p1_remaining_action_headroom: float = 0.0
    execution_mode: str = EXECUTION_MODE
    live_order_capable: bool = LIVE_ORDER_CAPABLE

    def to_dict(self) -> Dict[str, Any]:
        return _sanitize_json({
            "venue": self.venue,
            "now_ms": self.now_ms,
            "allowed": self.allowed,
            "status": self.status.value,
            "reason": self.reason,
            "requested_priority": self.requested_priority.value,
            "effective_priority": self.effective_priority.value,
            "escalated_for_risk_reduction": self.escalated_for_risk_reduction,
            "is_risk_reducing": self.is_risk_reducing,
            "weight": self.weight,
            "action_units": self.action_units,
            "overdraft_used": self.overdraft_used,
            "utilization_ratio": self.utilization_ratio,
            "remaining_weight": self.remaining_weight,
            "remaining_action_units": self.remaining_action_units,
            "p0_unused_weight_floor": self.p0_unused_weight_floor,
            "p1_unused_weight_floor": self.p1_unused_weight_floor,
            "p0_remaining_weight_headroom": self.p0_remaining_weight_headroom,
            "p0_remaining_action_headroom": self.p0_remaining_action_headroom,
            "p1_remaining_weight_headroom": self.p1_remaining_weight_headroom,
            "p1_remaining_action_headroom": self.p1_remaining_action_headroom,
            "crash_mode": self.crash_mode,
            "backoff_429_active": self.backoff_429_active,
            "retry_after_ms": self.retry_after_ms,
            "event_seq": self.event_seq,
            "chain_hash_sha256": self.chain_hash_sha256,
            "execution_mode": self.execution_mode,
            "live_order_capable": self.live_order_capable,
        })


@dataclass(frozen=True)
class BackoffState:
    """Deterministic `HTTP 429` adaptive backoff receipt."""

    venue: str
    now_ms: int
    consecutive_429s: int
    total_429s: int
    p2_backoff_until_ms: int
    p3_backoff_until_ms: int
    p2_cooldown_ms: int
    p3_cooldown_ms: int
    p0_remains_alive: bool
    p1_remains_alive: bool
    event_seq: int
    chain_hash_sha256: str
    p0_remaining_weight_headroom: float = 0.0
    p0_remaining_action_headroom: float = 0.0
    p1_remaining_weight_headroom: float = 0.0
    p1_remaining_action_headroom: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return _sanitize_json({
            "venue": self.venue,
            "now_ms": self.now_ms,
            "consecutive_429s": self.consecutive_429s,
            "total_429s": self.total_429s,
            "p2_backoff_until_ms": self.p2_backoff_until_ms,
            "p3_backoff_until_ms": self.p3_backoff_until_ms,
            "p2_cooldown_ms": self.p2_cooldown_ms,
            "p3_cooldown_ms": self.p3_cooldown_ms,
            "p0_remains_alive": self.p0_remains_alive,
            "p1_remains_alive": self.p1_remains_alive,
            "p0_remaining_weight_headroom": self.p0_remaining_weight_headroom,
            "p0_remaining_action_headroom": self.p0_remaining_action_headroom,
            "p1_remaining_weight_headroom": self.p1_remaining_weight_headroom,
            "p1_remaining_action_headroom": self.p1_remaining_action_headroom,
            "event_seq": self.event_seq,
            "chain_hash_sha256": self.chain_hash_sha256,
        })


class _VenueState:
    """Mutable per-venue sliding-window & telemetry ledger (exact Decimal arithmetic)."""

    __slots__ = (
        "profile",
        "entries",
        "weight_by_tier",
        "actions_by_tier",
        "last_now_ms",
        "crash_mode",
        "crash_mode_transitions",
        "consecutive_429s",
        "total_429s",
        "p2_backoff_until_ms",
        "p3_backoff_until_ms",
        "requested_by_tier",
        "granted_by_tier",
        "denied_by_tier",
        "overdraft_grants",
        "escalations_to_p0",
        "peak_utilization_ratio",
    )

    def __init__(self, profile: VenueRateProfile) -> None:
        self.profile: VenueRateProfile = profile
        self.entries: Deque[_WindowEntry] = deque()
        self.weight_by_tier: Dict[PriorityTier, Decimal] = {t: _ZERO for t in ALL_PRIORITY_TIERS}
        self.actions_by_tier: Dict[PriorityTier, Decimal] = {t: _ZERO for t in ALL_PRIORITY_TIERS}
        self.last_now_ms: Optional[int] = None
        self.crash_mode: bool = False
        self.crash_mode_transitions: int = 0
        self.consecutive_429s: int = 0
        self.total_429s: int = 0
        self.p2_backoff_until_ms: int = 0
        self.p3_backoff_until_ms: int = 0
        self.requested_by_tier: Dict[PriorityTier, int] = {t: 0 for t in ALL_PRIORITY_TIERS}
        self.granted_by_tier: Dict[PriorityTier, int] = {t: 0 for t in ALL_PRIORITY_TIERS}
        self.denied_by_tier: Dict[PriorityTier, int] = {t: 0 for t in ALL_PRIORITY_TIERS}
        self.overdraft_grants: int = 0
        self.escalations_to_p0: int = 0
        self.peak_utilization_ratio: Decimal = _ZERO

    @property
    def active_weight(self) -> Decimal:
        return sum(self.weight_by_tier.values(), _ZERO)

    @property
    def active_actions(self) -> Decimal:
        return sum(self.actions_by_tier.values(), _ZERO)

    def advance_clock(self, now_ms: int) -> None:
        """Enforce strict per-venue monotonicity and expire aged sliding-window entries."""
        t = _require_non_negative_int("now_ms", now_ms)
        if self.last_now_ms is not None and t < self.last_now_ms:
            raise ValueError(
                f"{self.profile.venue}: non-monotonic clock rejected "
                f"(now_ms={t} < last_now_ms={self.last_now_ms})"
            )
        self.last_now_ms = t
        cutoff = t - self.profile.window_ms
        while self.entries and self.entries[0].ts_ms <= cutoff:
            old = self.entries.popleft()
            self.weight_by_tier[old.tier] -= old.weight
            self.actions_by_tier[old.tier] -= old.action_units
        # If full P3 cooldown has elapsed without a fresh 429, recover cleanly.
        if self.consecutive_429s > 0 and t >= self.p3_backoff_until_ms:
            self.consecutive_429s = 0

    def p2_backoff_active(self, now_ms: int) -> bool:
        return now_ms < self.p2_backoff_until_ms

    def p3_backoff_active(self, now_ms: int) -> bool:
        return now_ms < self.p3_backoff_until_ms or now_ms < self.p2_backoff_until_ms


# ---------------------------------------------------------------------------
# 5. Core Deterministic Engine: PriorityRateLimitGovernor
# ---------------------------------------------------------------------------

class PriorityRateLimitGovernor:
    """Deterministic, reduction-first, 4-tier multi-venue API rate-limit governor.

    Guarantees:
    - `P0_KILL_REDUCE` holds a hard non-preemptible floor >= 35% of total venue capacity
      and is NEVER starved by lower tiers or blocked by `429` backoff / `crash_mode`.
    - `P1_CANCEL_RECON` holds a hard non-preemptible floor >= 25% of total venue capacity
      and remains alive during `429` storms while never encroaching on `P0`'s floor.
    - `P2_OPEN_REBALANCE` runs ONLY within remaining headroom strictly above `P0+P1`
      reserves (60%) and ONLY when `crash_mode=False` and `429` cooldown is clear.
    - `P3_RESEARCH_POLL` sheds IMMEDIATELY whenever utilization >= 60%, any `429` backoff
      is active, `crash_mode=True`, or `P0+P1` reserves would be breached.
    - Strictly offline `PAPER_SHADOW_ONLY` (`LIVE_ORDER_CAPABLE=False`), explicit `now_ms`
      clock, exact `Decimal` window accounting, and rolling SHA-256 tamper-evident ledger.
    """

    def __init__(
        self,
        profiles: Optional[Mapping[str, VenueRateProfile]] = None,
        *,
        live: bool = False,
    ) -> None:
        _enforce_paper_shadow_only(live, caller="PriorityRateLimitGovernor.__init__")
        source = VENUE_RATE_PROFILES if profiles is None else profiles
        if not isinstance(source, Mapping) or not source:
            raise ValueError("profiles must be a non-empty mapping of venue -> VenueRateProfile")
        self._states: Dict[str, _VenueState] = {}
        for key, prof in source.items():
            norm = _normalize_venue_name(key)
            if not isinstance(prof, VenueRateProfile):
                raise ValueError(f"profile for {key!r} must be VenueRateProfile")
            if prof.venue != norm:
                raise ValueError(f"profile key {norm!r} does not match profile.venue {prof.venue!r}")
            self._states[norm] = _VenueState(prof)
        self._event_seq: int = 0
        self._chain_hash: str = _GENESIS_HASH

    @property
    def execution_mode(self) -> str:
        return EXECUTION_MODE

    @property
    def live_order_capable(self) -> bool:
        return LIVE_ORDER_CAPABLE

    @property
    def venues(self) -> Tuple[str, ...]:
        return tuple(sorted(self._states))

    @property
    def event_seq(self) -> int:
        return self._event_seq

    @property
    def chain_hash_sha256(self) -> str:
        return self._chain_hash

    def _get_state(self, venue: str) -> _VenueState:
        key = _normalize_venue_name(venue)
        st = self._states.get(key)
        if st is None:
            known = ", ".join(sorted(self._states))
            raise UnknownVenueError(f"Unknown venue {venue!r}; registered venues: {known}")
        return st

    def _append_chain(self, event_type: str, body: Mapping[str, Any]) -> Tuple[int, str]:
        self._event_seq += 1
        payload = {
            "seq": self._event_seq,
            "prev": self._chain_hash,
            "type": event_type,
            "body": body,
        }
        self._chain_hash = hashlib.sha256(
            strict_json_dumps(payload).encode("utf-8")
        ).hexdigest()
        return self._event_seq, self._chain_hash

    def set_crash_mode(
        self,
        venue: str,
        active: bool,
        now_ms: int,
        *,
        live: bool = False,
    ) -> Dict[str, Any]:
        """Toggle venue crash-protection mode (immediately sheds P3 & blocks P2 opens)."""
        _enforce_paper_shadow_only(live, caller="PriorityRateLimitGovernor.set_crash_mode")
        st = self._get_state(venue)
        if not isinstance(active, bool):
            raise ValueError(f"active must be a bool, got {active!r}")
        st.advance_clock(now_ms)
        prev = st.crash_mode
        st.crash_mode = active
        if prev != active:
            st.crash_mode_transitions += 1
        seq, digest = self._append_chain(
            "SET_CRASH_MODE",
            {
                "venue": st.profile.venue,
                "now_ms": now_ms,
                "previous": prev,
                "active": active,
            },
        )
        return _sanitize_json({
            "venue": st.profile.venue,
            "now_ms": now_ms,
            "previous_crash_mode": prev,
            "crash_mode": active,
            "crash_mode_transitions": st.crash_mode_transitions,
            "event_seq": seq,
            "chain_hash_sha256": digest,
            "execution_mode": EXECUTION_MODE,
            "live_order_capable": LIVE_ORDER_CAPABLE,
        })

    _P0_LIVENESS_PROBE_WEIGHT: Decimal = Decimal("1")
    _P0_LIVENESS_PROBE_ACTIONS: Decimal = Decimal("1")
    _P1_LIVENESS_PROBE_WEIGHT: Decimal = Decimal("2")
    _P1_LIVENESS_PROBE_ACTIONS: Decimal = Decimal("1")

    @staticmethod
    def _lane_headrooms(
        *,
        capacity: Decimal,
        active_total: Decimal,
        active_p0: Decimal,
        active_p1: Decimal,
        active_lower: Decimal,
        p0_floor: Decimal,
        p1_floor: Decimal,
        p0_overdraft_cap: Decimal,
    ) -> Tuple[Decimal, Decimal, Decimal]:
        """Compute exact admissible remaining headroom for (P0, P1, P2/P3) on one lane.

        Explicit emergency P0/P1 budget (`reserved_p0_p1_budget = p0_floor + p1_floor + p0_overdraft_cap`)
        is strictly independent of lower-tier (P2/P3) usage, while total window usage is strictly
        capped at the modeled venue envelope (`effective_envelope = capacity + p0_overdraft_cap`).
        Lower tiers can draw ONLY from `effective_envelope - reserved_p0_p1_budget = capacity - protected_floor`.
        """
        protected_floor = p0_floor + p1_floor
        effective_envelope = capacity + p0_overdraft_cap
        reserved_p0_p1_budget = protected_floor + p0_overdraft_cap
        lower_tier_budget = effective_envelope - reserved_p0_p1_budget

        p0_budget_cap = reserved_p0_p1_budget - min(active_p1, p1_floor)
        p0_remaining = max(
            _ZERO,
            min(effective_envelope - active_total, p0_budget_cap - active_p0),
        )
        p0_unused_floor = max(_ZERO, p0_floor - active_p0)
        # Normal capacity headroom (borrowing unused shared slice when lower tiers are idle)
        # PLUS P1's dedicated non-preemptible floor independent of lower-tier (P2/P3) usage,
        # while strictly protecting P0's unused floor, blocking P1 when P0+P1 exhausts capacity,
        # and enforcing active_total <= effective_envelope.
        p1_normal_remaining = max(_ZERO, capacity - active_total - p0_unused_floor)
        p1_dedicated_remaining = max(
            _ZERO,
            min(
                p1_floor - active_p1,
                capacity - active_p0 - active_p1 - p0_unused_floor,
                effective_envelope - active_total,
            ),
        )
        p1_remaining = max(p1_normal_remaining, p1_dedicated_remaining)
        lower_remaining = max(
            _ZERO,
            min(lower_tier_budget - active_lower, capacity - active_total - protected_floor),
        )
        return p0_remaining, p1_remaining, lower_remaining

    def _venue_headrooms_and_liveness(
        self, st: _VenueState, now_ms: int
    ) -> Tuple[Decimal, Decimal, Decimal, Decimal, Decimal, Decimal, bool, bool]:
        """Pure read-only calculation of both-lane headrooms and truthful P0/P1 liveness."""
        prof = st.profile
        active_w = st.active_weight
        active_a = st.active_actions
        p0_w = st.weight_by_tier[PriorityTier.P0_KILL_REDUCE]
        p1_w = st.weight_by_tier[PriorityTier.P1_CANCEL_RECON]
        lower_w = (
            st.weight_by_tier[PriorityTier.P2_OPEN_REBALANCE]
            + st.weight_by_tier[PriorityTier.P3_RESEARCH_POLL]
        )
        p0_a = st.actions_by_tier[PriorityTier.P0_KILL_REDUCE]
        p1_a = st.actions_by_tier[PriorityTier.P1_CANCEL_RECON]
        lower_a = (
            st.actions_by_tier[PriorityTier.P2_OPEN_REBALANCE]
            + st.actions_by_tier[PriorityTier.P3_RESEARCH_POLL]
        )

        p0_rem_w, p1_rem_w, lower_rem_w = self._lane_headrooms(
            capacity=prof.capacity_weight,
            active_total=active_w,
            active_p0=p0_w,
            active_p1=p1_w,
            active_lower=lower_w,
            p0_floor=prof.p0_weight_floor,
            p1_floor=prof.p1_weight_floor,
            p0_overdraft_cap=prof.p0_emergency_overdraft_weight,
        )
        p0_rem_a, p1_rem_a, lower_rem_a = self._lane_headrooms(
            capacity=prof.address_action_budget,
            active_total=active_a,
            active_p0=p0_a,
            active_p1=p1_a,
            active_lower=lower_a,
            p0_floor=prof.p0_action_floor,
            p1_floor=prof.p1_action_floor,
            p0_overdraft_cap=prof.p0_emergency_overdraft_actions,
        )

        p2_bo = st.p2_backoff_active(now_ms)
        p3_bo = st.p3_backoff_active(now_ms)

        p0_w_ok, _, _ = self._evaluate_lane(
            effective_tier=PriorityTier.P0_KILL_REDUCE,
            cost=self._P0_LIVENESS_PROBE_WEIGHT,
            capacity=prof.capacity_weight,
            active_total=active_w,
            active_p0=p0_w,
            active_p1=p1_w,
            active_lower=lower_w,
            p0_floor=prof.p0_weight_floor,
            p1_floor=prof.p1_weight_floor,
            p0_overdraft_cap=prof.p0_emergency_overdraft_weight,
            p3_shed_util=prof.p3_shed_utilization,
            crash_mode=st.crash_mode,
            p2_backoff=p2_bo,
            p3_backoff=p3_bo,
            lane_tag="WEIGHT",
        )
        p0_a_ok, _, _ = self._evaluate_lane(
            effective_tier=PriorityTier.P0_KILL_REDUCE,
            cost=self._P0_LIVENESS_PROBE_ACTIONS,
            capacity=prof.address_action_budget,
            active_total=active_a,
            active_p0=p0_a,
            active_p1=p1_a,
            active_lower=lower_a,
            p0_floor=prof.p0_action_floor,
            p1_floor=prof.p1_action_floor,
            p0_overdraft_cap=prof.p0_emergency_overdraft_actions,
            p3_shed_util=prof.p3_shed_utilization,
            crash_mode=st.crash_mode,
            p2_backoff=p2_bo,
            p3_backoff=p3_bo,
            lane_tag="ACTION",
        )
        p1_w_ok, _, _ = self._evaluate_lane(
            effective_tier=PriorityTier.P1_CANCEL_RECON,
            cost=self._P1_LIVENESS_PROBE_WEIGHT,
            capacity=prof.capacity_weight,
            active_total=active_w,
            active_p0=p0_w,
            active_p1=p1_w,
            active_lower=lower_w,
            p0_floor=prof.p0_weight_floor,
            p1_floor=prof.p1_weight_floor,
            p0_overdraft_cap=prof.p0_emergency_overdraft_weight,
            p3_shed_util=prof.p3_shed_utilization,
            crash_mode=st.crash_mode,
            p2_backoff=p2_bo,
            p3_backoff=p3_bo,
            lane_tag="WEIGHT",
        )
        p1_a_ok, _, _ = self._evaluate_lane(
            effective_tier=PriorityTier.P1_CANCEL_RECON,
            cost=self._P1_LIVENESS_PROBE_ACTIONS,
            capacity=prof.address_action_budget,
            active_total=active_a,
            active_p0=p0_a,
            active_p1=p1_a,
            active_lower=lower_a,
            p0_floor=prof.p0_action_floor,
            p1_floor=prof.p1_action_floor,
            p0_overdraft_cap=prof.p0_emergency_overdraft_actions,
            p3_shed_util=prof.p3_shed_utilization,
            crash_mode=st.crash_mode,
            p2_backoff=p2_bo,
            p3_backoff=p3_bo,
            lane_tag="ACTION",
        )

        return (
            p0_rem_w,
            p0_rem_a,
            p1_rem_w,
            p1_rem_a,
            lower_rem_w,
            lower_rem_a,
            (p0_w_ok and p0_a_ok),
            (p1_w_ok and p1_a_ok),
        )

    def record_429(
        self,
        venue: str,
        now_ms: int,
        retry_after_ms: Optional[int] = None,
        *,
        live: bool = False,
    ) -> BackoffState:
        """Record an exchange HTTP 429 throttle event with adaptive exponential backoff.

        `P2_OPEN_REBALANCE` and `P3_RESEARCH_POLL` back off exponentially (`P3` takes a
        2x recovery tail so `P2` clears before pollers resume), while `p0_remains_alive`
        and `p1_remains_alive` are evaluated truthfully from actual admission probes
        under the current sliding-window & debt state.
        """
        _enforce_paper_shadow_only(live, caller="PriorityRateLimitGovernor.record_429")
        st = self._get_state(venue)
        retry_hint = 0
        if retry_after_ms is not None:
            retry_hint = _require_non_negative_int("retry_after_ms", retry_after_ms)
        st.advance_clock(now_ms)

        st.consecutive_429s += 1
        st.total_429s += 1
        exp_shift = min(st.consecutive_429s - 1, 10)
        exp_delay = min(st.profile.max_backoff_ms, st.profile.base_backoff_ms * (1 << exp_shift))
        p2_delay = max(exp_delay, retry_hint)
        p3_cap = max(st.profile.max_backoff_ms * 2, p2_delay)
        p3_delay = min(p3_cap, p2_delay * 2)

        st.p2_backoff_until_ms = max(st.p2_backoff_until_ms, now_ms + p2_delay)
        st.p3_backoff_until_ms = max(st.p3_backoff_until_ms, now_ms + p3_delay)

        (
            p0_rem_w,
            p0_rem_a,
            p1_rem_w,
            p1_rem_a,
            _lower_rem_w,
            _lower_rem_a,
            p0_alive,
            p1_alive,
        ) = self._venue_headrooms_and_liveness(st, now_ms)

        seq, digest = self._append_chain(
            "RECORD_429",
            {
                "venue": st.profile.venue,
                "now_ms": now_ms,
                "retry_after_ms": retry_hint,
                "consecutive_429s": st.consecutive_429s,
                "p2_backoff_until_ms": st.p2_backoff_until_ms,
                "p3_backoff_until_ms": st.p3_backoff_until_ms,
                "p0_remains_alive": p0_alive,
                "p1_remains_alive": p1_alive,
            },
        )
        return BackoffState(
            venue=st.profile.venue,
            now_ms=now_ms,
            consecutive_429s=st.consecutive_429s,
            total_429s=st.total_429s,
            p2_backoff_until_ms=st.p2_backoff_until_ms,
            p3_backoff_until_ms=st.p3_backoff_until_ms,
            p2_cooldown_ms=st.p2_backoff_until_ms - now_ms,
            p3_cooldown_ms=st.p3_backoff_until_ms - now_ms,
            p0_remains_alive=p0_alive,
            p1_remains_alive=p1_alive,
            event_seq=seq,
            chain_hash_sha256=digest,
            p0_remaining_weight_headroom=_dec_to_float(p0_rem_w),
            p0_remaining_action_headroom=_dec_to_float(p0_rem_a),
            p1_remaining_weight_headroom=_dec_to_float(p1_rem_w),
            p1_remaining_action_headroom=_dec_to_float(p1_rem_a),
        )

    def _evaluate_lane(
        self,
        *,
        effective_tier: PriorityTier,
        cost: Decimal,
        capacity: Decimal,
        active_total: Decimal,
        active_p0: Decimal,
        active_p1: Decimal,
        active_lower: Decimal,
        p0_floor: Decimal,
        p1_floor: Decimal,
        p0_overdraft_cap: Decimal,
        p3_shed_util: Decimal,
        crash_mode: bool,
        p2_backoff: bool,
        p3_backoff: bool,
        lane_tag: str,
    ) -> Tuple[bool, PermitStatus, str]:
        """Pure admission check on a single budget lane (weight or address actions)."""
        if cost == _ZERO:
            return True, PermitStatus.GRANTED, f"{lane_tag}_OK"

        post_total = active_total + cost
        cur_util = active_total / capacity
        post_util = post_total / capacity
        p0_remaining, p1_remaining, lower_remaining = self._lane_headrooms(
            capacity=capacity,
            active_total=active_total,
            active_p0=active_p0,
            active_p1=active_p1,
            active_lower=active_lower,
            p0_floor=p0_floor,
            p1_floor=p1_floor,
            p0_overdraft_cap=p0_overdraft_cap,
        )

        if effective_tier == PriorityTier.P0_KILL_REDUCE:
            if cost <= p0_remaining:
                if post_total <= capacity:
                    return True, PermitStatus.GRANTED, "P0_GRANTED"
                return (
                    True,
                    PermitStatus.GRANTED_EMERGENCY_OVERDRAFT,
                    f"P0_GRANTED_EMERGENCY_OVERDRAFT_{lane_tag}",
                )
            return False, PermitStatus.DENIED, f"P0_OVERDRAFT_CAP_EXCEEDED_{lane_tag}"

        if effective_tier == PriorityTier.P1_CANCEL_RECON:
            # P1 remains exempt from 429 cooldown and crash_mode, while strictly
            # protecting P0's unused hard reserved floor (>= 35%) and respecting debt.
            if cost <= p1_remaining:
                return True, PermitStatus.GRANTED, "P1_GRANTED"
            if active_total > capacity:
                return False, PermitStatus.DENIED, f"P1_BLOCKED_P0_OVERDRAFT_DEBT_{lane_tag}"
            return False, PermitStatus.DENIED, f"P1_BLOCKED_P0_RESERVE_PROTECTED_{lane_tag}"

        if effective_tier == PriorityTier.P2_OPEN_REBALANCE:
            if crash_mode:
                return False, PermitStatus.DENIED, "P2_BLOCKED_CRASH_MODE"
            if p2_backoff:
                return False, PermitStatus.DENIED, "P2_BLOCKED_429_COOLDOWN"
            if cost <= lower_remaining:
                return True, PermitStatus.GRANTED, "P2_GRANTED"
            return False, PermitStatus.DENIED, f"P2_BLOCKED_RESERVE_HEADROOM_{lane_tag}"

        # P3_RESEARCH_POLL
        if crash_mode:
            return False, PermitStatus.DENIED, "P3_SHED_CRASH_MODE"
        if p3_backoff:
            return False, PermitStatus.DENIED, "P3_SHED_429_BACKOFF"
        if cur_util >= p3_shed_util or post_util >= p3_shed_util:
            return False, PermitStatus.DENIED, f"P3_SHED_UTILIZATION_GE_60PCT_{lane_tag}"
        if cost <= lower_remaining:
            return True, PermitStatus.GRANTED, "P3_GRANTED"
        return False, PermitStatus.DENIED, f"P3_SHED_RESERVE_PROTECTED_{lane_tag}"

    def request_permit(
        self,
        venue: str,
        priority: Union[PriorityTier, str],
        weight: Union[int, float, Decimal],
        now_ms: int,
        *,
        is_risk_reducing: bool = False,
        action_units: int = 0,
        live: bool = False,
    ) -> PermitDecision:
        """Deterministically evaluate and (if admitted) debit a venue API permit.

        All validation occurs strictly BEFORE any state mutation (atomic fail-closed).
        """
        _enforce_paper_shadow_only(live, caller="PriorityRateLimitGovernor.request_permit")
        st = self._get_state(venue)
        req_tier = _coerce_priority(priority)
        req_weight = _require_positive_decimal("weight", weight)
        if not isinstance(is_risk_reducing, bool):
            raise ValueError(f"is_risk_reducing must be a bool, got {is_risk_reducing!r}")
        req_actions_int = _require_non_negative_int("action_units", action_units)
        req_actions = Decimal(req_actions_int)

        if req_tier == PriorityTier.P3_RESEARCH_POLL and is_risk_reducing:
            raise ValueError(
                "P3_RESEARCH_POLL cannot be marked is_risk_reducing=True "
                "(read-only research/UI polling cannot escalate to P0)."
            )

        # Validate monotonic clock and expire old entries only after all argument checks pass.
        st.advance_clock(now_ms)

        escalated = is_risk_reducing and req_tier != PriorityTier.P0_KILL_REDUCE
        eff_tier = PriorityTier.P0_KILL_REDUCE if escalated else req_tier

        prof = st.profile
        p2_bo = st.p2_backoff_active(now_ms)
        p3_bo = st.p3_backoff_active(now_ms)
        lower_w = (
            st.weight_by_tier[PriorityTier.P2_OPEN_REBALANCE]
            + st.weight_by_tier[PriorityTier.P3_RESEARCH_POLL]
        )
        lower_a = (
            st.actions_by_tier[PriorityTier.P2_OPEN_REBALANCE]
            + st.actions_by_tier[PriorityTier.P3_RESEARCH_POLL]
        )

        w_ok, w_status, w_reason = self._evaluate_lane(
            effective_tier=eff_tier,
            cost=req_weight,
            capacity=prof.capacity_weight,
            active_total=st.active_weight,
            active_p0=st.weight_by_tier[PriorityTier.P0_KILL_REDUCE],
            active_p1=st.weight_by_tier[PriorityTier.P1_CANCEL_RECON],
            active_lower=lower_w,
            p0_floor=prof.p0_weight_floor,
            p1_floor=prof.p1_weight_floor,
            p0_overdraft_cap=prof.p0_emergency_overdraft_weight,
            p3_shed_util=prof.p3_shed_utilization,
            crash_mode=st.crash_mode,
            p2_backoff=p2_bo,
            p3_backoff=p3_bo,
            lane_tag="WEIGHT",
        )

        a_ok, a_status, a_reason = self._evaluate_lane(
            effective_tier=eff_tier,
            cost=req_actions,
            capacity=prof.address_action_budget,
            active_total=st.active_actions,
            active_p0=st.actions_by_tier[PriorityTier.P0_KILL_REDUCE],
            active_p1=st.actions_by_tier[PriorityTier.P1_CANCEL_RECON],
            active_lower=lower_a,
            p0_floor=prof.p0_action_floor,
            p1_floor=prof.p1_action_floor,
            p0_overdraft_cap=prof.p0_emergency_overdraft_actions,
            p3_shed_util=prof.p3_shed_utilization,
            crash_mode=st.crash_mode,
            p2_backoff=p2_bo,
            p3_backoff=p3_bo,
            lane_tag="ACTION",
        )

        allowed = w_ok and a_ok
        overdraft_used = False
        if not w_ok:
            status = PermitStatus.DENIED
            reason = w_reason
        elif not a_ok:
            status = PermitStatus.DENIED
            reason = a_reason
        elif (
            w_status == PermitStatus.GRANTED_EMERGENCY_OVERDRAFT
            or a_status == PermitStatus.GRANTED_EMERGENCY_OVERDRAFT
        ):
            status = PermitStatus.GRANTED_EMERGENCY_OVERDRAFT
            reason = w_reason if w_status == PermitStatus.GRANTED_EMERGENCY_OVERDRAFT else a_reason
            overdraft_used = True
        else:
            status = PermitStatus.GRANTED
            reason = "P0_ESCALATED_RISK_REDUCE_GRANTED" if escalated else w_reason

        st.requested_by_tier[eff_tier] += 1
        if escalated:
            st.escalations_to_p0 += 1

        if allowed:
            st.entries.append(
                _WindowEntry(
                    ts_ms=now_ms,
                    tier=eff_tier,
                    weight=req_weight,
                    action_units=req_actions,
                    is_risk_reducing=(is_risk_reducing or eff_tier == PriorityTier.P0_KILL_REDUCE),
                )
            )
            st.weight_by_tier[eff_tier] += req_weight
            st.actions_by_tier[eff_tier] += req_actions
            st.granted_by_tier[eff_tier] += 1
            if overdraft_used:
                st.overdraft_grants += 1
            cur_util_after = st.active_weight / prof.capacity_weight
            if cur_util_after > st.peak_utilization_ratio:
                st.peak_utilization_ratio = cur_util_after
        else:
            st.denied_by_tier[eff_tier] += 1

        active_w = st.active_weight
        active_a = st.active_actions
        util_ratio = active_w / prof.capacity_weight
        rem_w = prof.capacity_weight - active_w
        rem_a = prof.address_action_budget - active_a
        p0_unused = max(_ZERO, prof.p0_weight_floor - st.weight_by_tier[PriorityTier.P0_KILL_REDUCE])
        p1_unused = max(_ZERO, prof.p1_weight_floor - st.weight_by_tier[PriorityTier.P1_CANCEL_RECON])
        (
            p0_rem_w,
            p0_rem_a,
            p1_rem_w,
            p1_rem_a,
            _lower_rem_w,
            _lower_rem_a,
            _p0_alive,
            _p1_alive,
        ) = self._venue_headrooms_and_liveness(st, now_ms)

        retry_hint_ms = 0
        if not allowed:
            if eff_tier == PriorityTier.P3_RESEARCH_POLL and p3_bo:
                retry_hint_ms = max(0, st.p3_backoff_until_ms - now_ms)
            elif eff_tier == PriorityTier.P2_OPEN_REBALANCE and p2_bo:
                retry_hint_ms = max(0, st.p2_backoff_until_ms - now_ms)
            elif st.entries:
                retry_hint_ms = max(1, (st.entries[0].ts_ms + prof.window_ms) - now_ms)
            else:
                retry_hint_ms = prof.window_ms

        seq, digest = self._append_chain(
            "REQUEST_PERMIT",
            {
                "venue": prof.venue,
                "now_ms": now_ms,
                "req_tier": req_tier.value,
                "eff_tier": eff_tier.value,
                "weight": _dec_to_float(req_weight),
                "action_units": req_actions_int,
                "allowed": allowed,
                "status": status.value,
                "reason": reason,
            },
        )

        return PermitDecision(
            venue=prof.venue,
            now_ms=now_ms,
            allowed=allowed,
            status=status,
            reason=reason,
            requested_priority=req_tier,
            effective_priority=eff_tier,
            escalated_for_risk_reduction=escalated,
            is_risk_reducing=(is_risk_reducing or eff_tier == PriorityTier.P0_KILL_REDUCE),
            weight=_dec_to_float(req_weight),
            action_units=req_actions_int,
            overdraft_used=overdraft_used,
            utilization_ratio=_dec_to_float(util_ratio),
            remaining_weight=_dec_to_float(rem_w),
            remaining_action_units=_dec_to_float(rem_a),
            p0_unused_weight_floor=_dec_to_float(p0_unused),
            p1_unused_weight_floor=_dec_to_float(p1_unused),
            crash_mode=st.crash_mode,
            backoff_429_active=(p2_bo if eff_tier == PriorityTier.P2_OPEN_REBALANCE else p3_bo),
            retry_after_ms=retry_hint_ms,
            event_seq=seq,
            chain_hash_sha256=digest,
            p0_remaining_weight_headroom=_dec_to_float(p0_rem_w),
            p0_remaining_action_headroom=_dec_to_float(p0_rem_a),
            p1_remaining_weight_headroom=_dec_to_float(p1_rem_w),
            p1_remaining_action_headroom=_dec_to_float(p1_rem_a),
        )

    def venue_snapshot(self, venue: str, now_ms: int) -> Dict[str, Any]:
        """Return deterministic telemetry state for a single venue at explicit `now_ms`."""
        st = self._get_state(venue)
        st.advance_clock(now_ms)
        prof = st.profile
        active_w = st.active_weight
        active_a = st.active_actions
        p0_used_w = st.weight_by_tier[PriorityTier.P0_KILL_REDUCE]
        p1_used_w = st.weight_by_tier[PriorityTier.P1_CANCEL_RECON]
        p0_unused = max(_ZERO, prof.p0_weight_floor - p0_used_w)
        p1_unused = max(_ZERO, prof.p1_weight_floor - p1_used_w)
        p2_bo = st.p2_backoff_active(now_ms)
        p3_bo = st.p3_backoff_active(now_ms)
        (
            p0_rem_w,
            p0_rem_a,
            p1_rem_w,
            p1_rem_a,
            headroom_p2_p3_w,
            headroom_p2_p3_a,
            p0_alive,
            p1_alive,
        ) = self._venue_headrooms_and_liveness(st, now_ms)

        return _sanitize_json({
            "venue": prof.venue,
            "label": prof.label,
            "now_ms": now_ms,
            "window_ms": prof.window_ms,
            "capacity_weight": prof.capacity_weight,
            "effective_weight_envelope": prof.effective_weight_envelope,
            "active_weight": active_w,
            "remaining_weight": prof.capacity_weight - active_w,
            "utilization_ratio": active_w / prof.capacity_weight,
            "peak_utilization_ratio": st.peak_utilization_ratio,
            "address_action_budget": prof.address_action_budget,
            "effective_action_envelope": prof.effective_action_envelope,
            "active_action_units": active_a,
            "remaining_action_units": prof.address_action_budget - active_a,
            "p0_weight_floor": prof.p0_weight_floor,
            "p1_weight_floor": prof.p1_weight_floor,
            "p0_emergency_weight_budget": prof.p0_emergency_weight_budget,
            "reserved_p0_p1_weight_budget": prof.reserved_p0_p1_weight_budget,
            "p0_emergency_action_budget": prof.p0_emergency_action_budget,
            "reserved_p0_p1_action_budget": prof.reserved_p0_p1_action_budget,
            "p0_unused_weight_floor": p0_unused,
            "p1_unused_weight_floor": p1_unused,
            "p0_remaining_weight_headroom": p0_rem_w,
            "p0_remaining_action_headroom": p0_rem_a,
            "p1_remaining_weight_headroom": p1_rem_w,
            "p1_remaining_action_headroom": p1_rem_a,
            "p2_p3_available_headroom_weight": headroom_p2_p3_w,
            "p2_p3_available_headroom_actions": headroom_p2_p3_a,
            "p0_remains_alive": p0_alive,
            "p1_remains_alive": p1_alive,
            "crash_mode": st.crash_mode,
            "crash_mode_transitions": st.crash_mode_transitions,
            "consecutive_429s": st.consecutive_429s,
            "total_429s": st.total_429s,
            "p2_backoff_active": p2_bo,
            "p3_backoff_active": p3_bo,
            "p2_backoff_remaining_ms": max(0, st.p2_backoff_until_ms - now_ms),
            "p3_backoff_remaining_ms": max(0, st.p3_backoff_until_ms - now_ms),
            "active_weight_by_tier": {t.value: st.weight_by_tier[t] for t in ALL_PRIORITY_TIERS},
            "active_actions_by_tier": {t.value: st.actions_by_tier[t] for t in ALL_PRIORITY_TIERS},
            "requested_by_tier": {t.value: st.requested_by_tier[t] for t in ALL_PRIORITY_TIERS},
            "granted_by_tier": {t.value: st.granted_by_tier[t] for t in ALL_PRIORITY_TIERS},
            "denied_by_tier": {t.value: st.denied_by_tier[t] for t in ALL_PRIORITY_TIERS},
            "overdraft_grants": st.overdraft_grants,
            "escalations_to_p0": st.escalations_to_p0,
            "quota_verified": prof.quota_verified,
            "address_quota_verified": prof.address_quota_verified,
            "order_path": prof.order_path,
            "live_order_capable": prof.live_order_capable,
        })

    def telemetry_snapshot(self, now_ms: int) -> Dict[str, Any]:
        """Build a full multi-venue telemetry snapshot with a tamper-evident SHA-256 digest."""
        t = _require_non_negative_int("now_ms", now_ms)
        # Validate monotonicity across all active venues before mutating any venue clock.
        for key in sorted(self._states):
            st = self._states[key]
            if st.last_now_ms is not None and t < st.last_now_ms:
                raise ValueError(
                    f"{key}: non-monotonic clock rejected "
                    f"(now_ms={t} < last_now_ms={st.last_now_ms})"
                )
        body: Dict[str, Any] = _sanitize_json({
            "schema_version": SCHEMA_VERSION,
            "execution_mode": EXECUTION_MODE,
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "is_live_data": False,
            "live_claims": False,
            "now_ms": t,
            "event_seq": self._event_seq,
            "chain_hash_sha256": self._chain_hash,
            "venues": {key: self.venue_snapshot(key, t) for key in sorted(self._states)},
        })
        digest = _sha256_canonical(body)
        body["telemetry_sha256"] = digest
        return body

    def telemetry_digest(self, now_ms: int) -> str:
        """Return the 64-hex tamper-evident SHA-256 telemetry digest at `now_ms`."""
        return str(self.telemetry_snapshot(now_ms)["telemetry_sha256"])


def verify_telemetry_digest(snapshot: Mapping[str, Any]) -> bool:
    """Verify tamper-evident `telemetry_sha256` on a governor telemetry snapshot."""
    if not isinstance(snapshot, Mapping):
        return False
    expected = snapshot.get("telemetry_sha256")
    if not isinstance(expected, str) or len(expected) != 64:
        return False
    body = {k: v for k, v in snapshot.items() if k != "telemetry_sha256"}
    try:
        actual = _sha256_canonical(body)
    except (TypeError, ValueError):
        return False
    return actual == expected


# ---------------------------------------------------------------------------
# 6. Counterfactual Unprotected FIFO Baseline (for Starvation Stress Proof)
# ---------------------------------------------------------------------------

class UnprotectedFifoBucket:
    """Naive first-come-first-served sliding-window rate limiter without priority tiers.

    Used strictly as the offline counterfactual baseline in
    `simulate_crash_burst_starvation_stress` to quantify crash-burst `P0`/`P1` starvation
    when all request tiers share an unpartitioned FIFO queue and global `429` backoff.
    """

    def __init__(self, profile: VenueRateProfile) -> None:
        self.profile = profile
        self._entries: Deque[Tuple[int, Decimal, Decimal]] = deque()
        self._active_weight: Decimal = _ZERO
        self._active_actions: Decimal = _ZERO
        self._last_now_ms: Optional[int] = None
        self._backoff_until_ms: int = 0
        self._consecutive_429s: int = 0
        self.requested_by_tier: Dict[PriorityTier, int] = {t: 0 for t in ALL_PRIORITY_TIERS}
        self.granted_by_tier: Dict[PriorityTier, int] = {t: 0 for t in ALL_PRIORITY_TIERS}
        self.denied_by_tier: Dict[PriorityTier, int] = {t: 0 for t in ALL_PRIORITY_TIERS}

    def _advance(self, now_ms: int) -> None:
        t = _require_non_negative_int("now_ms", now_ms)
        if self._last_now_ms is not None and t < self._last_now_ms:
            raise ValueError(f"FIFO baseline non-monotonic clock: {t} < {self._last_now_ms}")
        self._last_now_ms = t
        cutoff = t - self.profile.window_ms
        while self._entries and self._entries[0][0] <= cutoff:
            _, w, a = self._entries.popleft()
            self._active_weight -= w
            self._active_actions -= a
        if self._consecutive_429s > 0 and t >= self._backoff_until_ms:
            self._consecutive_429s = 0

    def record_429(self, now_ms: int, retry_after_ms: Optional[int] = None) -> None:
        self._advance(now_ms)
        self._consecutive_429s += 1
        shift = min(self._consecutive_429s - 1, 10)
        exp_delay = min(self.profile.max_backoff_ms, self.profile.base_backoff_ms * (1 << shift))
        delay = max(exp_delay, retry_after_ms or 0)
        self._backoff_until_ms = max(self._backoff_until_ms, now_ms + delay)

    def request_permit(
        self,
        priority: PriorityTier,
        weight: Decimal,
        now_ms: int,
        *,
        action_units: int = 0,
    ) -> bool:
        self._advance(now_ms)
        self.requested_by_tier[priority] += 1
        act = Decimal(action_units)
        if now_ms < self._backoff_until_ms:
            self.denied_by_tier[priority] += 1
            return False
        if (
            self._active_weight + weight <= self.profile.capacity_weight
            and self._active_actions + act <= self.profile.address_action_budget
        ):
            self._entries.append((now_ms, weight, act))
            self._active_weight += weight
            self._active_actions += act
            self.granted_by_tier[priority] += 1
            return True
        self.denied_by_tier[priority] += 1
        return False


# ---------------------------------------------------------------------------
# 7. Deterministic 7-Crisis Crash-Burst Starvation Stress & Summary Engine
# ---------------------------------------------------------------------------

SEVEN_CRISIS_WAVES: Tuple[Dict[str, Any], ...] = (
    {
        "id": "black_thursday_2020",
        "name": "Black Thursday COVID Liquidity Crash",
        "date": "2020-03-12",
        "severity_mult": 1.25,
        "storm_429_count": 4,
    },
    {
        "id": "may_2021_liquidation_crash",
        "name": "May 2021 Leverage Liquidation Crash",
        "date": "2021-05-19",
        "severity_mult": 1.15,
        "storm_429_count": 4,
    },
    {
        "id": "luna_ust_contagion_2022",
        "name": "Terra/LUNA-UST Collapse & 3AC Contagion",
        "date": "2022-05-09",
        "severity_mult": 1.20,
        "storm_429_count": 4,
    },
    {
        "id": "ftx_venue_insolvency_2022",
        "name": "FTX / Alameda Venue Insolvency",
        "date": "2022-11-08",
        "severity_mult": 1.25,
        "storm_429_count": 5,
    },
    {
        "id": "usdc_depeg_2023",
        "name": "SVB Failure & USDC Collateral Depeg",
        "date": "2023-03-11",
        "severity_mult": 1.05,
        "storm_429_count": 3,
    },
    {
        "id": "yen_carry_shock_2024",
        "name": "BoJ Yen Carry Trade Unwind Flash Crash",
        "date": "2024-08-05",
        "severity_mult": 1.10,
        "storm_429_count": 3,
    },
    {
        "id": "hl_adl_cascade_2025",
        "name": "Hyperliquid ADL Liquidation Cascade",
        "date": "2025-10-10",
        "severity_mult": 1.30,
        "storm_429_count": 5,
    },
)

_CRISIS_BY_ID: Mapping[str, Dict[str, Any]] = {c["id"]: c for c in SEVEN_CRISIS_WAVES}


def _build_crisis_event_stream(
    profile: VenueRateProfile,
    crisis: Mapping[str, Any],
    *,
    wave_start_ms: int,
    p3_flood_multiplier: int,
    include_429_storm: bool,
) -> List[Tuple[int, int, str, Dict[str, Any]]]:
    """Build a deterministic chronological event stream for one crisis liquidation wave.

    Every event tuple is `(ts_ms, tie_order, kind, payload)` where:
    - Pre-crisis & concurrent `P3_RESEARCH_POLL` flood injects `p3_flood_multiplier` x
      baseline polling (at 10x: ~200% of total venue capacity per window), saturating any
      unprotected FIFO bucket before/during the liquidation wave.
    - `P2_OPEN_REBALANCE` attempts openings both pre-storm and mid-storm.
    - `crash_mode=True` activates at 18% into the window and clears at 90%.
    - `HTTP 429` storm hits repeatedly during peak congestion when `include_429_storm=True`.
    - Simultaneous `P0_KILL_REDUCE` flatten/stop wave + `P1_CANCEL_RECON` cancel/reconcile
      wave execute throughout the crash window within their protected reserved floors.
    """
    win = profile.window_ms
    cap = profile.capacity_weight
    p0_floor_w = profile.p0_weight_floor
    p1_floor_w = profile.p1_weight_floor
    p0_floor_a = profile.p0_action_floor
    p1_floor_a = profile.p1_action_floor

    events: List[Tuple[int, int, str, Dict[str, Any]]] = []
    seq = 0

    def _add(frac: float, kind: str, payload: Dict[str, Any]) -> None:
        nonlocal seq
        offset = int(round(frac * win))
        offset = max(0, min(win - 1, offset))
        events.append((wave_start_ms + offset, seq, kind, payload))
        seq += 1

    # 1. P3 research/UI flood: baseline = 20% of window capacity; 10x flood = 200% capacity.
    p3_req_w = max(Decimal("1"), (cap / Decimal("60")).to_integral_value(rounding=ROUND_HALF_EVEN))
    target_p3_total = cap * Decimal("0.20") * Decimal(p3_flood_multiplier)
    p3_count = max(12, int((target_p3_total / p3_req_w).to_integral_value(rounding=ROUND_HALF_EVEN)))
    # 65% of P3 burst arrives across [0.00, 0.35] of the window, remaining 35% across [0.35, 0.88].
    early_p3 = max(8, int(round(p3_count * 0.65)))
    late_p3 = max(4, p3_count - early_p3)
    for i in range(early_p3):
        frac = 0.01 + (0.34 * i / max(1, early_p3 - 1))
        _add(frac, "PERMIT", {
            "priority": PriorityTier.P3_RESEARCH_POLL,
            "weight": p3_req_w,
            "action_units": 0,
            "is_risk_reducing": False,
        })
    for i in range(late_p3):
        frac = 0.36 + (0.52 * i / max(1, late_p3 - 1))
        _add(frac, "PERMIT", {
            "priority": PriorityTier.P3_RESEARCH_POLL,
            "weight": p3_req_w,
            "action_units": 0,
            "is_risk_reducing": False,
        })

    # 2. P2 non-urgent opens/rebalances arriving both pre-crash and mid-crash.
    p2_req_w = max(Decimal("1"), (cap / Decimal("240")).to_integral_value(rounding=ROUND_HALF_EVEN))
    p2_count = 16
    for i in range(p2_count):
        frac = 0.05 + (0.78 * i / max(1, p2_count - 1))
        _add(frac, "PERMIT", {
            "priority": PriorityTier.P2_OPEN_REBALANCE,
            "weight": p2_req_w,
            "action_units": 1,
            "is_risk_reducing": False,
        })

    # 3. Crash-mode activation during liquidation wave.
    _add(0.22, "CRASH_MODE", {"active": True})
    _add(0.92, "CRASH_MODE", {"active": False})

    # 4. HTTP 429 storm triggered by burst congestion.
    if include_429_storm:
        n_429 = int(crisis.get("storm_429_count", 4))
        for i in range(n_429):
            frac = 0.24 + (0.50 * i / max(1, n_429 - 1))
            _add(frac, "RECORD_429", {"retry_after_ms": min(profile.base_backoff_ms * 2, win // 3)})

    # 5. P0_KILL_REDUCE emergency HALT/FLATTEN closes + protective stop updates.
    # Sized safely within <= 70% of P0's hard reserved floor (both weight & action lanes).
    p0_count = min(28, max(12, int(p0_floor_a * Decimal("0.70"))))
    p0_req_w = max(
        Decimal("1"),
        min(
            Decimal("5"),
            (p0_floor_w * Decimal("0.70") / Decimal(p0_count)).to_integral_value(rounding=ROUND_HALF_EVEN),
        ),
    )
    if p0_req_w * Decimal(p0_count) > p0_floor_w:
        p0_count = max(1, int(p0_floor_w // p0_req_w))
    for i in range(p0_count):
        frac = 0.23 + (0.64 * i / max(1, p0_count - 1))
        # Include 25% escalated risk-reducing P2/P1 legs to exercise escalation invariant.
        if i % 4 == 0:
            tier = PriorityTier.P2_OPEN_REBALANCE
            is_rr = True
        else:
            tier = PriorityTier.P0_KILL_REDUCE
            is_rr = True
        _add(frac, "PERMIT", {
            "priority": tier,
            "weight": p0_req_w,
            "action_units": 1,
            "is_risk_reducing": is_rr,
        })

    # 6. P1_CANCEL_RECON open-order cancels, fill reconciliation & margin health checks.
    # Half are cancels (action_units=1), half are reconciliation/margin reads (action_units=0).
    max_p1_by_actions = max(8, int(p1_floor_a * Decimal("0.70")) * 2)
    p1_count = min(32, max_p1_by_actions)
    p1_req_w = max(
        Decimal("1"),
        min(
            Decimal("4"),
            (p1_floor_w * Decimal("0.70") / Decimal(p1_count)).to_integral_value(rounding=ROUND_HALF_EVEN),
        ),
    )
    if p1_req_w * Decimal(p1_count) > p1_floor_w:
        p1_count = max(1, int(p1_floor_w // p1_req_w))
    for i in range(p1_count):
        frac = 0.25 + (0.63 * i / max(1, p1_count - 1))
        is_cancel = (i % 2 == 0)
        _add(frac, "PERMIT", {
            "priority": PriorityTier.P1_CANCEL_RECON,
            "weight": p1_req_w,
            "action_units": 1 if is_cancel else 0,
            "is_risk_reducing": False,
        })

    events.sort(key=lambda item: (item[0], item[1]))
    return events


def _safe_rate(num: int, den: int) -> float:
    if den <= 0:
        return 0.0
    val = Decimal(num) / Decimal(den)
    return _dec_to_float(val, ndigits=6)


def simulate_crash_burst_starvation_stress(
    *,
    venue: str = "hyperliquid",
    p3_flood_multiplier: int = 10,
    include_429_storm: bool = True,
    crises: Optional[Sequence[str]] = None,
    start_ms: int = 1_700_000_000_000,
    live: bool = False,
) -> Dict[str, Any]:
    """Deterministically replay a 10x P3 flood + 429 storm + 7-crisis flatten wave.

    Feeds the EXACT same chronological request stream to both:
    1. `UnprotectedFifoBucket` (unpartitioned FIFO rate limiter with global 429 backoff),
    2. `PriorityRateLimitGovernor` (4-tier reduction-first governor with hard reserves).

    Proves offline (strictly `PAPER_SHADOW_ONLY`, `LIVE_ORDER_CAPABLE=False`) that:
    - Unprotected FIFO suffers > 40% starvation of P0 emergency reductions & P1 cancels.
    - `PriorityRateLimitGovernor` achieves 100.0% P0_KILL_REDUCE permit success and
      >= 99.0% P1_CANCEL_RECON permit success while cleanly shedding P3 & P2 storm load.
    """
    _enforce_paper_shadow_only(live, caller="simulate_crash_burst_starvation_stress")
    prof = get_venue_rate_profile(venue)
    flood_mult = _require_positive_int("p3_flood_multiplier", p3_flood_multiplier)
    if not isinstance(include_429_storm, bool):
        raise ValueError(f"include_429_storm must be bool, got {include_429_storm!r}")
    t0 = _require_non_negative_int("start_ms", start_ms)

    if crises is None:
        selected_crises = list(SEVEN_CRISIS_WAVES)
    else:
        if not crises:
            raise ValueError("crises sequence must not be empty")
        selected_crises = []
        for cid in crises:
            if not isinstance(cid, str) or cid not in _CRISIS_BY_ID:
                raise ValueError(
                    f"Unknown crisis id {cid!r}; valid ids: {sorted(_CRISIS_BY_ID)}"
                )
            selected_crises.append(_CRISIS_BY_ID[cid])

    governor = PriorityRateLimitGovernor({prof.venue: prof})
    fifo = UnprotectedFifoBucket(prof)

    # Space each crisis wave by 3 * window_ms + max_backoff_ms so every wave starts fresh.
    wave_stride_ms = max(prof.window_ms * 3, prof.max_backoff_ms * 3) + prof.window_ms
    per_crisis_breakdown: List[Dict[str, Any]] = []
    last_ts = t0

    for idx, crisis in enumerate(selected_crises):
        wave_start = t0 + idx * wave_stride_ms
        stream = _build_crisis_event_stream(
            prof,
            crisis,
            wave_start_ms=wave_start,
            p3_flood_multiplier=flood_mult,
            include_429_storm=include_429_storm,
        )

        # Capture before-counts for exact per-crisis delta attribution.
        g_req_before = dict(governor._states[prof.venue].requested_by_tier)
        g_ok_before = dict(governor._states[prof.venue].granted_by_tier)
        f_req_before = dict(fifo.requested_by_tier)
        f_ok_before = dict(fifo.granted_by_tier)
        events_429 = 0

        for ts_ms, _seq, kind, payload in stream:
            last_ts = ts_ms
            if kind == "CRASH_MODE":
                governor.set_crash_mode(prof.venue, payload["active"], ts_ms)
            elif kind == "RECORD_429":
                events_429 += 1
                governor.record_429(
                    prof.venue, ts_ms, retry_after_ms=payload["retry_after_ms"]
                )
                fifo.record_429(ts_ms, retry_after_ms=payload["retry_after_ms"])
            elif kind == "PERMIT":
                tier: PriorityTier = payload["priority"]
                w: Decimal = payload["weight"]
                act: int = payload["action_units"]
                is_rr: bool = payload["is_risk_reducing"]
                eff_fifo_tier = PriorityTier.P0_KILL_REDUCE if is_rr else tier
                governor.request_permit(
                    prof.venue,
                    tier,
                    w,
                    ts_ms,
                    is_risk_reducing=is_rr,
                    action_units=act,
                )
                fifo.request_permit(eff_fifo_tier, w, ts_ms, action_units=act)

        st_after = governor._states[prof.venue]
        g_p0_req = st_after.requested_by_tier[PriorityTier.P0_KILL_REDUCE] - g_req_before[PriorityTier.P0_KILL_REDUCE]
        g_p0_ok = st_after.granted_by_tier[PriorityTier.P0_KILL_REDUCE] - g_ok_before[PriorityTier.P0_KILL_REDUCE]
        g_p1_req = st_after.requested_by_tier[PriorityTier.P1_CANCEL_RECON] - g_req_before[PriorityTier.P1_CANCEL_RECON]
        g_p1_ok = st_after.granted_by_tier[PriorityTier.P1_CANCEL_RECON] - g_ok_before[PriorityTier.P1_CANCEL_RECON]
        g_p2_req = st_after.requested_by_tier[PriorityTier.P2_OPEN_REBALANCE] - g_req_before[PriorityTier.P2_OPEN_REBALANCE]
        g_p2_ok = st_after.granted_by_tier[PriorityTier.P2_OPEN_REBALANCE] - g_ok_before[PriorityTier.P2_OPEN_REBALANCE]
        g_p3_req = st_after.requested_by_tier[PriorityTier.P3_RESEARCH_POLL] - g_req_before[PriorityTier.P3_RESEARCH_POLL]
        g_p3_ok = st_after.granted_by_tier[PriorityTier.P3_RESEARCH_POLL] - g_ok_before[PriorityTier.P3_RESEARCH_POLL]

        f_p0_req = fifo.requested_by_tier[PriorityTier.P0_KILL_REDUCE] - f_req_before[PriorityTier.P0_KILL_REDUCE]
        f_p0_ok = fifo.granted_by_tier[PriorityTier.P0_KILL_REDUCE] - f_ok_before[PriorityTier.P0_KILL_REDUCE]
        f_p1_req = fifo.requested_by_tier[PriorityTier.P1_CANCEL_RECON] - f_req_before[PriorityTier.P1_CANCEL_RECON]
        f_p1_ok = fifo.granted_by_tier[PriorityTier.P1_CANCEL_RECON] - f_ok_before[PriorityTier.P1_CANCEL_RECON]

        per_crisis_breakdown.append({
            "crisis_id": crisis["id"],
            "name": crisis["name"],
            "date": crisis["date"],
            "events_429": events_429,
            "fifo_p0_requested": f_p0_req,
            "fifo_p0_granted": f_p0_ok,
            "fifo_p0_starvation_rate": _safe_rate(f_p0_req - f_p0_ok, f_p0_req),
            "fifo_p1_requested": f_p1_req,
            "fifo_p1_granted": f_p1_ok,
            "fifo_p1_starvation_rate": _safe_rate(f_p1_req - f_p1_ok, f_p1_req),
            "governor_p0_requested": g_p0_req,
            "governor_p0_granted": g_p0_ok,
            "governor_p0_success_rate": _safe_rate(g_p0_ok, g_p0_req),
            "governor_p1_requested": g_p1_req,
            "governor_p1_granted": g_p1_ok,
            "governor_p1_success_rate": _safe_rate(g_p1_ok, g_p1_req),
            "governor_p2_shed_rate": _safe_rate(g_p2_req - g_p2_ok, g_p2_req),
            "governor_p3_shed_rate": _safe_rate(g_p3_req - g_p3_ok, g_p3_req),
        })

    snap = governor.telemetry_snapshot(last_ts + 1)
    v_snap = snap["venues"][prof.venue]

    # Aggregate FIFO metrics
    f_p0_req_tot = fifo.requested_by_tier[PriorityTier.P0_KILL_REDUCE]
    f_p0_ok_tot = fifo.granted_by_tier[PriorityTier.P0_KILL_REDUCE]
    f_p0_den_tot = fifo.denied_by_tier[PriorityTier.P0_KILL_REDUCE]
    f_p1_req_tot = fifo.requested_by_tier[PriorityTier.P1_CANCEL_RECON]
    f_p1_ok_tot = fifo.granted_by_tier[PriorityTier.P1_CANCEL_RECON]
    f_p1_den_tot = fifo.denied_by_tier[PriorityTier.P1_CANCEL_RECON]
    f_p01_req_tot = f_p0_req_tot + f_p1_req_tot
    f_p01_den_tot = f_p0_den_tot + f_p1_den_tot

    # Aggregate Governor metrics
    g_req = v_snap["requested_by_tier"]
    g_ok = v_snap["granted_by_tier"]
    g_den = v_snap["denied_by_tier"]
    g_p0_req_tot = int(g_req[PriorityTier.P0_KILL_REDUCE.value])
    g_p0_ok_tot = int(g_ok[PriorityTier.P0_KILL_REDUCE.value])
    g_p0_den_tot = int(g_den[PriorityTier.P0_KILL_REDUCE.value])
    g_p1_req_tot = int(g_req[PriorityTier.P1_CANCEL_RECON.value])
    g_p1_ok_tot = int(g_ok[PriorityTier.P1_CANCEL_RECON.value])
    g_p1_den_tot = int(g_den[PriorityTier.P1_CANCEL_RECON.value])
    g_p2_req_tot = int(g_req[PriorityTier.P2_OPEN_REBALANCE.value])
    g_p2_ok_tot = int(g_ok[PriorityTier.P2_OPEN_REBALANCE.value])
    g_p2_den_tot = int(g_den[PriorityTier.P2_OPEN_REBALANCE.value])
    g_p3_req_tot = int(g_req[PriorityTier.P3_RESEARCH_POLL.value])
    g_p3_ok_tot = int(g_ok[PriorityTier.P3_RESEARCH_POLL.value])
    g_p3_den_tot = int(g_den[PriorityTier.P3_RESEARCH_POLL.value])

    fifo_p0_starve = _safe_rate(f_p0_den_tot, f_p0_req_tot)
    fifo_p1_starve = _safe_rate(f_p1_den_tot, f_p1_req_tot)
    fifo_p01_starve = _safe_rate(f_p01_den_tot, f_p01_req_tot)
    gov_p0_succ = _safe_rate(g_p0_ok_tot, g_p0_req_tot)
    gov_p1_succ = _safe_rate(g_p1_ok_tot, g_p1_req_tot)
    gov_p2_shed = _safe_rate(g_p2_den_tot, g_p2_req_tot)
    gov_p3_shed = _safe_rate(g_p3_den_tot, g_p3_req_tot)

    covered_ids = {c["id"] for c in selected_crises}
    all_7 = covered_ids == set(_CRISIS_BY_ID.keys())

    assertions = {
        "fifo_p0_starvation_gt_40pct": fifo_p0_starve > 0.40,
        "fifo_p1_starvation_gt_40pct": fifo_p1_starve > 0.40,
        "fifo_p0_p1_combined_starvation_gt_40pct": fifo_p01_starve > 0.40,
        "governor_p0_success_100pct": g_p0_req_tot > 0 and g_p0_ok_tot == g_p0_req_tot,
        "governor_p1_success_ge_99pct": g_p1_req_tot > 0 and gov_p1_succ >= 0.99,
        "governor_p3_cleanly_shed": gov_p3_shed >= 0.50,
        "governor_p2_cleanly_shed_in_storm": gov_p2_shed >= 0.50,
        "all_7_crises_covered": all_7,
    }
    assertions["passed"] = all(assertions.values())

    report: Dict[str, Any] = _sanitize_json({
        "schema_version": STRESS_SCHEMA_VERSION,
        "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "is_live_data": False,
        "live_claims": False,
        "provenance_tier": "OFFLINE_CERTIFICATION_PREVIEW",
        "venue": prof.venue,
        "venue_profile": prof.to_dict(),
        "parameters": {
            "p3_flood_multiplier": flood_mult,
            "include_429_storm": include_429_storm,
            "crisis_count": len(selected_crises),
            "crises": [c["id"] for c in selected_crises],
            "start_ms": t0,
        },
        "unprotected_fifo": {
            "p0_requested": f_p0_req_tot,
            "p0_granted": f_p0_ok_tot,
            "p0_denied": f_p0_den_tot,
            "p0_success_rate": _safe_rate(f_p0_ok_tot, f_p0_req_tot),
            "p0_starvation_rate": fifo_p0_starve,
            "p1_requested": f_p1_req_tot,
            "p1_granted": f_p1_ok_tot,
            "p1_denied": f_p1_den_tot,
            "p1_success_rate": _safe_rate(f_p1_ok_tot, f_p1_req_tot),
            "p1_starvation_rate": fifo_p1_starve,
            "p0_p1_combined_starvation_rate": fifo_p01_starve,
            "p2_requested": fifo.requested_by_tier[PriorityTier.P2_OPEN_REBALANCE],
            "p2_granted": fifo.granted_by_tier[PriorityTier.P2_OPEN_REBALANCE],
            "p2_denied": fifo.denied_by_tier[PriorityTier.P2_OPEN_REBALANCE],
            "p3_requested": fifo.requested_by_tier[PriorityTier.P3_RESEARCH_POLL],
            "p3_granted": fifo.granted_by_tier[PriorityTier.P3_RESEARCH_POLL],
            "p3_denied": fifo.denied_by_tier[PriorityTier.P3_RESEARCH_POLL],
        },
        "priority_governor": {
            "p0_requested": g_p0_req_tot,
            "p0_granted": g_p0_ok_tot,
            "p0_denied": g_p0_den_tot,
            "p0_overdraft_grants": int(v_snap["overdraft_grants"]),
            "p0_escalations_from_risk_reduce": int(v_snap["escalations_to_p0"]),
            "p0_success_rate": gov_p0_succ,
            "p1_requested": g_p1_req_tot,
            "p1_granted": g_p1_ok_tot,
            "p1_denied": g_p1_den_tot,
            "p1_success_rate": gov_p1_succ,
            "p2_requested": g_p2_req_tot,
            "p2_granted": g_p2_ok_tot,
            "p2_denied": g_p2_den_tot,
            "p2_shed_rate": gov_p2_shed,
            "p3_requested": g_p3_req_tot,
            "p3_granted": g_p3_ok_tot,
            "p3_denied": g_p3_den_tot,
            "p3_shed_rate": gov_p3_shed,
            "total_429_events": int(v_snap["total_429s"]),
            "peak_utilization_ratio": float(v_snap["peak_utilization_ratio"]),
            "event_seq": int(snap["event_seq"]),
            "chain_hash_sha256": str(snap["chain_hash_sha256"]),
            "telemetry_sha256": str(snap["telemetry_sha256"]),
        },
        "per_crisis_breakdown": per_crisis_breakdown,
        "assertions": assertions,
    })
    report["replay_sha256"] = _sha256_canonical(report)
    return report


def build_ratelimit_governor_summary(
    *,
    venue: str = "hyperliquid",
    p3_flood_multiplier: int = 10,
    start_ms: int = 1_700_000_000_000,
    live: bool = False,
) -> Dict[str, Any]:
    """Build an institutional, secret-free, RFC-8259 summary for APEX Terminal & audit."""
    _enforce_paper_shadow_only(live, caller="build_ratelimit_governor_summary")
    stress = simulate_crash_burst_starvation_stress(
        venue=venue,
        p3_flood_multiplier=p3_flood_multiplier,
        include_429_storm=True,
        start_ms=start_ms,
        live=False,
    )
    summary: Dict[str, Any] = _sanitize_json({
        "schema_version": SUMMARY_SCHEMA_VERSION,
        "engine_name": "Priority-Tiered Reduction-First API Rate-Limit Governor",
        "wave": "Wave 16A Systemic Infrastructure Engine #1",
        "closes_blind_spot": "gpt-6.2-sol (high) Systemic Blind Spot #2",
        "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "is_live_data": False,
        "live_claims": False,
        "provenance_tier": "OFFLINE_CERTIFICATION_PREVIEW",
        "priority_contract": {
            "P0_KILL_REDUCE": {
                "rank": 0,
                "min_reserved_floor_frac": float(MIN_P0_RESERVE_FRAC),
                "independent_of_lower_tier_usage": True,
                "capped_at_modeled_venue_envelope": True,
                "backoff_exempt": True,
                "crash_mode_exempt": True,
                "purpose": "Emergency HALT/FLATTEN, risk-reducing closes, exchange stop updates",
            },
            "P1_CANCEL_RECON": {
                "rank": 1,
                "min_reserved_floor_frac": float(MIN_P1_RESERVE_FRAC),
                "liveness_reflects_actual_admission": True,
                "backoff_exempt": True,
                "crash_mode_exempt": True,
                "purpose": "Order cancels, open-order/fill reconciliation, margin health reads",
            },
            "P2_OPEN_REBALANCE": {
                "rank": 2,
                "min_reserved_floor_frac": 0.0,
                "bounded_by_envelope_minus_p0_p1_budget": True,
                "requires_headroom_above_p0_p1_reserves": True,
                "blocked_in_429_cooldown": True,
                "blocked_in_crash_mode": True,
                "purpose": "New risk-increasing openings and non-urgent rebalances",
            },
            "P3_RESEARCH_POLL": {
                "rank": 3,
                "min_reserved_floor_frac": 0.0,
                "bounded_by_envelope_minus_p0_p1_budget": True,
                "shed_utilization_threshold": float(MAX_P3_SHED_UTILIZATION),
                "shed_on_any_429_backoff": True,
                "shed_on_crash_mode": True,
                "purpose": "Candles, funding scans, UI warmers, telemetry polls",
            },
        },
        "venue_profiles": {
            k: VENUE_RATE_PROFILES[k].to_dict() for k in sorted(VENUE_RATE_PROFILES)
        },
        "stress_benchmark": stress,
    })
    summary["summary_sha256"] = _sha256_canonical(summary)
    return summary
