"""TWAP-Follow & Depeg-With-Redemption Engines (Track A #3 — I2, Pure Lane A).

Pure offline / paper-shadow exact-``Decimal`` decision & causality engines:
``PAPER_SHADOW_ONLY = True``, ``LIVE_ORDER_CAPABLE = False``,
``EXECUTION_MODE = "PAPER_SHADOW_ONLY"``, ``PROHIBITS_PRICE_PUSHING = True``.

Closes ALL documented gaps G1, G2, G4, and G5 from
``docs/pending/TWAP_FOLLOW_AND_DEPEG_REDEMPTION_SPECS.md`` (with G3 covered in
``apex/detective_h1_h16.py``):
  - **G1:** Causal reconstruction of Hyperliquid TWAP ``status``,
    ``executed_notional_usd``, and ``remaining_notional_usd`` strictly from
    point-in-time child-fill and status-transition logs (``recv_ms <= now_ms``),
    never reading final post-completion state, verified by ``prove_twap_fill_log_causality``.
  - **G2:** Dedicated ``prove_depeg_causality`` proving bit-for-bit ``prefix_sha256``
    invariance when post-cutoff price, backing ratio, pause flag, or capacity mutate.
  - **G4:** Full pre-registered Depeg-With-Redemption parity margin equation
    ``Pi = V_red - P_mkt - gas - swap_fee - redemption_fee - time_value_cost - counterparty_haircut``
    with per-rail conservative counterparty haircuts (``50 bp`` on-chain PSM,
    ``75 bp`` LST unstake queue, ``100 bp`` issuer bank rail, ``200 bp`` synthetic
    derivatives, hard refusal on algorithmic/unbacked or missing rail evidence),
    exact simple APR & compounded recovery IRR, and unblocked post-entry exit on
    rail pause or backing < 1.00.
  - **G5:** Live ``O4`` manipulation radar, ``H1`` wash-volume (``>= 0.40``), and
    ``O2`` liquidation-cascade pressure (``>= 0.50`` opposing / ``>= 0.80`` either)
    vetoes enforced directly inside ``evaluate_twap_follow_causal`` (blocking new
    entries only; risk reductions and hard stops are NEVER blocked).
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from decimal import Context, Decimal, DivisionByZero, InvalidOperation, Overflow, ROUND_HALF_EVEN, localcontext
import hashlib
import hmac
import json
import random
import re
from typing import Any, Mapping, Sequence

from apex.meme_desk.sniper_engine import w33_is_drift_reference

# ---------------------------------------------------------------------------
# Constitutional safety flags & pinned pre-registered constants
# ---------------------------------------------------------------------------
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PROHIBITS_PRICE_PUSHING: bool = True
SCHEMA: str = "apex.twap_depeg_engines.v1"

D = Decimal
ZERO = D("0")
ONE = D("1")
TWO = D("2")
BPS = D("10000")
DAYS_PER_YEAR = D("365")
HOURS_PER_DAY = D("24")
Q2 = D("0.01")
Q4 = D("0.0001")
Q6 = D("0.000001")
MAX_EPOCH_MS: int = 253_402_300_799_999

_CTX = Context(
    prec=50,
    rounding=ROUND_HALF_EVEN,
    Emax=999_999,
    Emin=-999_999,
    traps=[InvalidOperation, DivisionByZero, Overflow],
)

# Pinned TWAP-Follow & C04 constants (docs/pending/TWAP_FOLLOW_AND_DEPEG_REDEMPTION_SPECS.md §5)
TWAP_DEFAULT_VISIBILITY_DELAY_MS: int = 5_000
TWAP_DEFAULT_MIN_REMAINING_MIN: Decimal = D("15")
TWAP_DEFAULT_MIN_ADV_SHARE: Decimal = D("0.005")
TWAP_DEFAULT_MIN_CONTRA_DEPTH_USD: Decimal = D("25000")
TWAP_MIN_ORDER_USD: Decimal = D("10")
COUPLING4_DEFAULT_VETO_MIN_NOTIONAL_USD: Decimal = D("50000")
HL_TAKER_FEE_BP: Decimal = D("4.5")
HL_MAKER_FEE_BP: Decimal = D("1.5")
HL_TOP10_SLIPPAGE_BP: Decimal = D("2.0")
HL_OTHER_SLIPPAGE_BP: Decimal = D("6.0")
TWAP_HARD_STOP_ATR_MULT: Decimal = D("4")
TWAP_HARD_STOP_MAX_PCT: Decimal = D("0.25")

# Pinned G5 veto thresholds
O2_WIDEN_THRESHOLD: Decimal = D("0.50")
O2_PULL_THRESHOLD: Decimal = D("0.80")
H1_WIDEN_THRESHOLD: Decimal = D("0.40")
H1_PULL_THRESHOLD: Decimal = D("0.80")
O4_WATCH_MULT: Decimal = D("1.5")
O4_ALERT_MULT: Decimal = D("2.5")
O4_VALID_STATES: frozenset[str] = frozenset({"NORMAL", "WATCH", "ALERT", "CRITICAL"})

# Pinned Depeg-With-Redemption & C06 constants
DEPEG_DEFAULT_MAX_ENTRY_PRICE: Decimal = D("0.97")
DEPEG_DEFAULT_MAX_REDEMPTION_DAYS: Decimal = D("14")
DEPEG_DEFAULT_MIN_BACKING_RATIO: Decimal = D("1.00")
DEPEG_DEFAULT_MIN_NET_BP: Decimal = D("50")
DEPEG_MIN_EFF_DAYS: Decimal = D("0.25")
DEPEG_DEFAULT_MAX_AGE_MS: int = 300_000
COUPLING6_MIN_NEG_FUNDING_HOURLY: Decimal = D("-0.0002")
COUPLING6_DEFAULT_MAX_PAIR_RATIO: Decimal = D("0.50")
COUPLING6_FUNDING_DECAY: Decimal = D("0.35")

# Pre-registered conservative counterparty haircuts by rail class (Gap G4, §2.4)
COUNTERPARTY_HAIRCUT_BP_BY_RAIL: Mapping[str, Decimal] = {
    "ONCHAIN_PSM": D("50"),
    "LST_UNSTAKE_QUEUE": D("75"),
    "ISSUER_BANK_RAIL": D("100"),
    "SYNTHETIC_DERIVATIVES": D("200"),
}
FORBIDDEN_RAIL_KINDS: frozenset[str] = frozenset({"ALGORITHMIC_UNBACKED"})
VALID_RAIL_KINDS: frozenset[str] = frozenset(COUNTERPARTY_HAIRCUT_BP_BY_RAIL.keys()) | FORBIDDEN_RAIL_KINDS

RISK_REDUCTION_ACTIONS: frozenset[str] = frozenset({
    "HALT",
    "FLATTEN",
    "REDUCE",
    "REDUCE_ONLY",
    "CLOSE",
    "EMERGENCY_CLOSE",
    "HARD_STOP",
    "REDUCE_IMMEDIATELY_DO_NOT_WAIT_FOR_PAR",
})

_EVM_ADDR_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
_SOL_ADDR_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_COIN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,63}$")

SAMPLE_NOW_MS: int = 1_795_950_000_000  # 2026-11-29T11:00:00Z


class TwapDepegError(ValueError):
    """Fail-closed validation, causality, or solvency error in TWAP/Depeg engines."""


# ---------------------------------------------------------------------------
# Strict Decimal, clock, contract & wire helpers (zero raw floats)
# ---------------------------------------------------------------------------
def _dec(
    value: Any,
    name: str,
    *,
    minimum: Decimal | None = None,
    maximum: Decimal | None = None,
    strictly_positive: bool = False,
) -> Decimal:
    if isinstance(value, bool) or isinstance(value, float) or not isinstance(value, (Decimal, int, str)):
        raise TwapDepegError(f"{name} must be finite Decimal/int/str (floats/bools forbidden)")
    try:
        num = value if isinstance(value, Decimal) else Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise TwapDepegError(f"invalid Decimal for {name}: {value!r}") from exc
    if not num.is_finite():
        raise TwapDepegError(f"non-finite Decimal for {name}")
    if strictly_positive and num <= ZERO:
        raise TwapDepegError(f"{name} must be strictly positive")
    if minimum is not None and num < minimum:
        raise TwapDepegError(f"{name} ({num}) < minimum ({minimum})")
    if maximum is not None and num > maximum:
        raise TwapDepegError(f"{name} ({num}) > maximum ({maximum})")
    return ZERO if num == ZERO else num


def _int(value: Any, name: str, *, minimum: int = 0, maximum: int = MAX_EPOCH_MS) -> int:
    if type(value) is not int:
        raise TwapDepegError(f"{name} must be exact int (got {type(value).__name__})")
    if value < minimum or value > maximum:
        raise TwapDepegError(f"{name} out of range [{minimum}, {maximum}]: {value}")
    return value


def _bool(value: Any, name: str) -> bool:
    if type(value) is not bool:
        raise TwapDepegError(f"{name} must be strict bool")
    return value


def _ident(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise TwapDepegError(f"{name} must be non-empty string")
    text = value.strip()
    if w33_is_drift_reference(text):
        raise TwapDepegError(f"DRIFT_PROTOCOL_HARD_BLOCKED: refused Drift reference in {name}: {text!r}")
    if not _COIN_RE.match(text):
        raise TwapDepegError(f"invalid identifier for {name}: {text!r}")
    return text


def _is_valid_contract_address(addr: Any) -> bool:
    if not isinstance(addr, str):
        return False
    text = addr.strip()
    if w33_is_drift_reference(text):
        raise TwapDepegError("DRIFT_PROTOCOL_HARD_BLOCKED: Drift contract address refused")
    if _EVM_ADDR_RE.match(text):
        # Reject burn/zero EVM address 0x000...000
        return int(text[2:], 16) != 0
    if _SOL_ADDR_RE.match(text):
        # Reject degenerate all-1 system address
        return set(text) != {"1"}
    return False


def _q(val: Decimal, quant: Decimal = Q4) -> Decimal:
    with localcontext(_CTX):
        return val.quantize(quant, rounding=ROUND_HALF_EVEN)


def _wire_dec(val: Decimal) -> str:
    with localcontext(_CTX):
        if val == ZERO:
            return "0"
        text = format(val.normalize(), "f")
        if "." in text:
            text = text.rstrip("0").rstrip(".")
        return "0" if text in ("", "-0") else text


def _wire(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        if not obj.is_finite():
            raise TwapDepegError("non-finite Decimal on wire")
        return _wire_dec(obj)
    if obj is None or type(obj) in (bool, int, str):
        return obj
    if isinstance(obj, float):
        raise TwapDepegError("raw float forbidden on wire")
    if isinstance(obj, Mapping):
        return {str(k): _wire(v) for k, v in sorted(obj.items(), key=lambda kv: str(kv[0]))}
    if isinstance(obj, (list, tuple)):
        return [_wire(item) for item in obj]
    if hasattr(obj, "__dataclass_fields__"):
        return _wire(asdict(obj))
    raise TwapDepegError(f"unsupported wire type: {type(obj).__name__}")


def _sha256_wire(obj: Any) -> str:
    raw = json.dumps(_wire(obj), sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


# ===========================================================================
# PART 1: Hyperliquid Working-TWAP Follow Engine (G1 + G5 Closed) + C04
# ===========================================================================
@dataclass(frozen=True)
class TwapDeclaration:
    """Public on-chain Hyperliquid TWAP declaration (NO post-hoc final status/remaining fields!)."""

    twap_id: str
    coin: str
    side: int  # +1 buy, -1 sell
    total_notional_usd: Decimal
    start_ms: int
    end_ms: int
    recv_ms: int
    verified_onchain: bool
    adv_24h_usd: Decimal
    contra_depth_10bp_usd: Decimal
    hourly_funding_rate: Decimal = ZERO
    is_top10_coin: bool = True
    atr20_1h_pct: Decimal = D("0.015")

    def __post_init__(self) -> None:
        _ident(self.twap_id, "twap_id")
        _ident(self.coin, "coin")
        s = _int(self.side, "side", minimum=-1, maximum=1)
        if s == 0:
            raise TwapDepegError("side must be +1 or -1")
        _dec(self.total_notional_usd, "total_notional_usd", strictly_positive=True)
        st = _int(self.start_ms, "start_ms")
        en = _int(self.end_ms, "end_ms")
        _int(self.recv_ms, "recv_ms")
        if en <= st:
            raise TwapDepegError("end_ms must be strictly greater than start_ms")
        _bool(self.verified_onchain, "verified_onchain")
        _dec(self.adv_24h_usd, "adv_24h_usd", strictly_positive=True)
        _dec(self.contra_depth_10bp_usd, "contra_depth_10bp_usd", minimum=ZERO)
        _dec(self.hourly_funding_rate, "hourly_funding_rate")
        _bool(self.is_top10_coin, "is_top10_coin")
        _dec(self.atr20_1h_pct, "atr20_1h_pct", strictly_positive=True, maximum=ONE)


@dataclass(frozen=True)
class TwapChildFill:
    """Point-in-time child slice fill received for a working HL TWAP."""

    fill_id: str
    twap_id: str
    recv_ms: int
    executed_notional_usd: Decimal
    fill_price: Decimal

    def __post_init__(self) -> None:
        _ident(self.fill_id, "fill_id")
        _ident(self.twap_id, "twap_id")
        _int(self.recv_ms, "recv_ms")
        _dec(self.executed_notional_usd, "executed_notional_usd", strictly_positive=True)
        _dec(self.fill_price, "fill_price", strictly_positive=True)


@dataclass(frozen=True)
class TwapStatusEvent:
    """Point-in-time lifecycle transition (ACTIVE, CANCELLED, COMPLETED, EXPIRED)."""

    event_id: str
    twap_id: str
    recv_ms: int
    status: str

    def __post_init__(self) -> None:
        _ident(self.event_id, "event_id")
        _ident(self.twap_id, "twap_id")
        _int(self.recv_ms, "recv_ms")
        st = str(self.status).strip().upper()
        if st not in ("ACTIVE", "CANCELLED", "COMPLETED", "EXPIRED"):
            raise TwapDepegError(f"unsupported TWAP status transition: {self.status!r}")


@dataclass(frozen=True)
class TwapVetoTelemetry:
    """Point-in-time O4 / H1 / O2 veto inputs (closes Gap G5, §1.5)."""

    observed_ms: int
    o4_state: str = "NORMAL"  # NORMAL | WATCH | ALERT | CRITICAL
    h1_wash_score_0_1: Decimal = ZERO
    o2_cascade_pressure_0_1: Decimal = ZERO
    o2_cascade_direction: int = 0  # +1 upward cascade, -1 downward cascade, 0 none
    max_age_ms: int = 60_000

    def __post_init__(self) -> None:
        _int(self.observed_ms, "veto.observed_ms")
        if str(self.o4_state).strip().upper() not in O4_VALID_STATES:
            raise TwapDepegError(f"invalid o4_state: {self.o4_state!r}")
        _dec(self.h1_wash_score_0_1, "h1_wash_score_0_1", minimum=ZERO, maximum=ONE)
        _dec(self.o2_cascade_pressure_0_1, "o2_cascade_pressure_0_1", minimum=ZERO, maximum=ONE)
        _int(self.o2_cascade_direction, "o2_cascade_direction", minimum=-1, maximum=1)
        _int(self.max_age_ms, "veto.max_age_ms", minimum=1)


@dataclass(frozen=True)
class CausalTwapState:
    twap_id: str
    coin: str
    now_ms: int
    visible: bool
    status_at_t: str
    executed_notional_at_t: Decimal
    remaining_notional_at_t: Decimal
    remaining_minutes: Decimal
    remaining_adv_share: Decimal
    slice_rate_usd_per_min: Decimal
    fills_counted: int


def reconstruct_twap_state_at(
    declaration: TwapDeclaration,
    child_fills: Sequence[TwapChildFill] = (),
    status_events: Sequence[TwapStatusEvent] = (),
    *,
    now_ms: int,
    visibility_delay_ms: int = TWAP_DEFAULT_VISIBILITY_DELAY_MS,
) -> CausalTwapState:
    """Reconstruct TWAP executed/remaining notional & status strictly as known at ``now_ms`` (Gap G1)."""
    if not isinstance(declaration, TwapDeclaration):
        raise TwapDepegError("declaration must be TwapDeclaration")
    now = _int(now_ms, "now_ms")
    vis_delay = _int(visibility_delay_ms, "visibility_delay_ms")
    visible = now >= declaration.recv_ms + vis_delay

    if not visible:
        return CausalTwapState(
            twap_id=declaration.twap_id,
            coin=declaration.coin,
            now_ms=now,
            visible=False,
            status_at_t="INVISIBLE_BEFORE_VISIBILITY_DELAY",
            executed_notional_at_t=ZERO,
            remaining_notional_at_t=declaration.total_notional_usd,
            remaining_minutes=ZERO,
            remaining_adv_share=ZERO,
            slice_rate_usd_per_min=ZERO,
            fills_counted=0,
        )

    # Strictly filter fills and status events with recv_ms <= now (zero lookahead!)
    seen_fill_ids: set[str] = set()
    executed = ZERO
    fill_count = 0
    for fill in child_fills:
        if fill.twap_id != declaration.twap_id:
            continue
        if fill.fill_id in seen_fill_ids:
            raise TwapDepegError(f"duplicate TwapChildFill id: {fill.fill_id}")
        seen_fill_ids.add(fill.fill_id)
        if fill.recv_ms <= now:
            executed += fill.executed_notional_usd
            fill_count += 1

    with localcontext(_CTX):
        executed_clamped = min(declaration.total_notional_usd, executed)
        remaining = max(ZERO, declaration.total_notional_usd - executed_clamped)
        rem_ms = max(0, declaration.end_ms - now)
        rem_min = D(rem_ms) / D("60000")
        rem_adv = remaining / declaration.adv_24h_usd
        slice_rate = (remaining / rem_min) if rem_min > ZERO else ZERO

    # Rebuild causal status strictly from events with recv_ms <= now
    causal_statuses = sorted(
        (ev for ev in status_events if ev.twap_id == declaration.twap_id and ev.recv_ms <= now),
        key=lambda ev: (ev.recv_ms, ev.event_id),
    )
    status_at_t = causal_statuses[-1].status.upper() if causal_statuses else "ACTIVE"
    if status_at_t == "ACTIVE":
        if remaining <= ZERO:
            status_at_t = "COMPLETED"
        elif now >= declaration.end_ms:
            status_at_t = "EXPIRED"

    return CausalTwapState(
        twap_id=declaration.twap_id,
        coin=declaration.coin,
        now_ms=now,
        visible=True,
        status_at_t=status_at_t,
        executed_notional_at_t=executed_clamped,
        remaining_notional_at_t=remaining,
        remaining_minutes=rem_min,
        remaining_adv_share=rem_adv,
        slice_rate_usd_per_min=slice_rate,
        fills_counted=fill_count,
    )


def evaluate_twap_follow_causal(
    declaration: TwapDeclaration,
    *,
    now_ms: int,
    child_fills: Sequence[TwapChildFill] = (),
    status_events: Sequence[TwapStatusEvent] = (),
    veto_telemetry: TwapVetoTelemetry | None = None,
    desired_notional_usd: Decimal = D("5000"),
    visibility_delay_ms: int = TWAP_DEFAULT_VISIBILITY_DELAY_MS,
    min_remaining_min: Decimal = TWAP_DEFAULT_MIN_REMAINING_MIN,
    min_adv_share: Decimal = TWAP_DEFAULT_MIN_ADV_SHARE,
    min_contra_depth_usd: Decimal = TWAP_DEFAULT_MIN_CONTRA_DEPTH_USD,
    reduce_only: bool = False,
    action_override: str | None = None,
) -> dict[str, Any]:
    """Causal Hyperliquid working-TWAP follow scorer (G1 child-fill state + G5 O4/H1/O2 vetoes)."""
    _bool(reduce_only, "reduce_only")
    now = _int(now_ms, "now_ms")
    act_ov = (action_override or "").strip().upper()
    if reduce_only or act_ov in RISK_REDUCTION_ACTIONS:
        body = _wire({
            "schema": SCHEMA,
            "engine": "TWAP_FOLLOW",
            "twap_id": declaration.twap_id,
            "coin": declaration.coin,
            "now_ms": now,
            "action": act_ov if act_ov in RISK_REDUCTION_ACTIONS else "REDUCE_ONLY",
            "direction": 0,
            "risk_reduction_immune": True,
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
        })
        return {**body, "snapshot_sha256": _sha256_wire(body)}

    desired = _dec(desired_notional_usd, "desired_notional_usd", strictly_positive=True)
    min_rem = _dec(min_remaining_min, "min_remaining_min", minimum=ZERO)
    min_adv = _dec(min_adv_share, "min_adv_share", minimum=ZERO)
    min_depth = _dec(min_contra_depth_usd, "min_contra_depth_usd", minimum=ZERO)

    state = reconstruct_twap_state_at(
        declaration, child_fills, status_events, now_ms=now, visibility_delay_ms=visibility_delay_ms
    )

    rejects: list[str] = []
    o4_size_mult = ONE

    if not state.visible:
        rejects.append("TWAP_NOT_YET_VISIBLE_CAUSAL_LAG")
    if not declaration.verified_onchain:
        rejects.append("TWAP_UNVERIFIED_ONCHAIN")
    if state.visible and state.status_at_t != "ACTIVE":
        rejects.append(f"TWAP_NOT_ACTIVE:{state.status_at_t}")
    if state.visible and state.remaining_minutes < min_rem:
        rejects.append("TWAP_REMAINING_MINUTES_BELOW_MIN")
    if state.visible and state.remaining_adv_share < min_adv:
        rejects.append("TWAP_REMAINING_ADV_SHARE_BELOW_MIN")
    if declaration.contra_depth_10bp_usd < min_depth:
        rejects.append("TWAP_CONTRA_DEPTH_BELOW_25K")

    # Gap G5: enforce O4, H1, O2 vetoes fail-closed when supplied
    if veto_telemetry is not None:
        if not isinstance(veto_telemetry, TwapVetoTelemetry):
            raise TwapDepegError("veto_telemetry must be TwapVetoTelemetry")
        if veto_telemetry.observed_ms > now:
            raise TwapDepegError("future veto_telemetry rejected (fail-closed)")
        if now - veto_telemetry.observed_ms > veto_telemetry.max_age_ms:
            rejects.append("VETO_TELEMETRY_STALE")
        else:
            o4 = veto_telemetry.o4_state.upper()
            if o4 in ("ALERT", "CRITICAL"):
                rejects.append(f"O4_MANIPULATION_VETO:{o4}")
            elif o4 == "WATCH":
                o4_size_mult = D("0.5")
            if veto_telemetry.h1_wash_score_0_1 >= H1_WIDEN_THRESHOLD:
                rejects.append("H1_WASH_VOLUME_VETO")
            p_o2 = veto_telemetry.o2_cascade_pressure_0_1
            if p_o2 >= O2_PULL_THRESHOLD or (
                p_o2 >= O2_WIDEN_THRESHOLD and veto_telemetry.o2_cascade_direction == -declaration.side
            ):
                rejects.append("O2_LIQUIDATION_CASCADE_VETO")

    with localcontext(_CTX):
        # Heuristic gross-drift prior from §1.3 (gating heuristic only)
        gross_drift_bp = min(D("150"), state.remaining_adv_share * D("2200")) if state.visible else ZERO
        slip_side = HL_TOP10_SLIPPAGE_BP if declaration.is_top10_coin else HL_OTHER_SLIPPAGE_BP
        taker_rt_bp = TWO * (HL_TAKER_FEE_BP + slip_side)
        maker_rt_bp = TWO * (HL_MAKER_FEE_BP + slip_side)
        hold_hours = state.remaining_minutes / D("60")
        funding_drag_bp = D(declaration.side) * declaration.hourly_funding_rate * hold_hours * BPS

        net_taker_1x = gross_drift_bp - taker_rt_bp - funding_drag_bp
        net_taker_2x = gross_drift_bp - TWO * taker_rt_bp - funding_drag_bp
        net_maker_1x = gross_drift_bp - maker_rt_bp - funding_drag_bp
        net_maker_2x = gross_drift_bp - TWO * maker_rt_bp - funding_drag_bp

        if net_maker_1x <= ZERO:
            rejects.append("TWAP_FOLLOW_EDGE_BELOW_COSTS")

        raw_size = min(
            desired,
            declaration.contra_depth_10bp_usd * D("0.10"),
            state.remaining_notional_at_t * D("0.20"),
        ) * o4_size_mult
        if raw_size < TWAP_MIN_ORDER_USD:
            rejects.append("APPROVED_SIZE_BELOW_MIN_10_USD")

        hard_stop_pct = min(TWAP_HARD_STOP_ATR_MULT * declaration.atr20_1h_pct, TWAP_HARD_STOP_MAX_PCT)

    approved_size = _q(raw_size, Q2) if not rejects else ZERO
    action = ("FOLLOW_TWAP_LONG" if declaration.side > 0 else "FOLLOW_TWAP_SHORT") if not rejects else "SKIP"
    direction = declaration.side if not rejects else 0

    body = _wire({
        "schema": SCHEMA,
        "engine": "TWAP_FOLLOW",
        "twap_id": declaration.twap_id,
        "coin": declaration.coin,
        "now_ms": now,
        "action": action,
        "direction": direction,
        "hold_until_ms": declaration.end_ms,
        "causal_state": state,
        "o4_size_multiplier": o4_size_mult,
        "approved_notional_usd": approved_size,
        "hard_stop_pct": _q(hard_stop_pct, Q6),
        "expected_gross_drift_bp": _q(gross_drift_bp),
        "funding_drag_bp": _q(funding_drag_bp),
        "taker_roundtrip_cost_bp": _q(taker_rt_bp),
        "maker_roundtrip_cost_bp": _q(maker_rt_bp),
        "expected_net_taker_bp": _q(net_taker_1x),
        "expected_net_taker_2x_cost_bp": _q(net_taker_2x),
        "expected_net_maker_bp": _q(net_maker_1x),
        "expected_net_maker_2x_cost_bp": _q(net_maker_2x),
        "reject_reasons": rejects,
        "risk_reduction_immune": False,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
    })
    return {**body, "snapshot_sha256": _sha256_wire(body)}


def evaluate_c04_twap_fade_veto_causal(
    *,
    coin: str,
    proposed_fade_direction: int,
    now_ms: int,
    declarations: Sequence[TwapDeclaration],
    child_fills: Sequence[TwapChildFill] = (),
    status_events: Sequence[TwapStatusEvent] = (),
    visibility_delay_ms: int = TWAP_DEFAULT_VISIBILITY_DELAY_MS,
    veto_min_notional_usd: Decimal = COUPLING4_DEFAULT_VETO_MIN_NOTIONAL_USD,
) -> dict[str, Any]:
    """Coupling #4 (TWAP x Fade): veto weekend fade opposing any causally ACTIVE working TWAP."""
    sym = _ident(coin, "coin")
    fade_dir = _int(proposed_fade_direction, "proposed_fade_direction", minimum=-1, maximum=1)
    if fade_dir == 0:
        raise TwapDepegError("proposed_fade_direction must be +1 or -1")
    now = _int(now_ms, "now_ms")
    min_ntl = _dec(veto_min_notional_usd, "veto_min_notional_usd", minimum=ZERO)

    opposing: list[str] = []
    supporting: list[str] = []
    opposing_notional = ZERO
    for decl in declarations:
        if decl.coin != sym or not decl.verified_onchain:
            continue
        st = reconstruct_twap_state_at(
            decl, child_fills, status_events, now_ms=now, visibility_delay_ms=visibility_delay_ms
        )
        if not st.visible or st.status_at_t != "ACTIVE" or st.remaining_notional_at_t < min_ntl:
            continue
        if decl.side == -fade_dir:
            opposing.append(decl.twap_id)
            opposing_notional += st.remaining_notional_at_t
        elif decl.side == fade_dir:
            supporting.append(decl.twap_id)

    opposing.sort()
    supporting.sort()
    veto = len(opposing) > 0
    body = _wire({
        "schema": SCHEMA,
        "engine": "C04_TWAP_X_FADE_VETO",
        "coin": sym,
        "now_ms": now,
        "proposed_fade_direction": fade_dir,
        "veto": veto,
        "risk_reduction_immune": veto,
        "opposing_twap_ids": opposing,
        "supporting_twap_ids": supporting,
        "opposing_remaining_notional_usd": _q(opposing_notional, Q2),
        "reason": "COUPLING_4_VETO_WORKING_TWAP_OPPOSES_FADE" if veto else "NO_CONFLICTING_ACTIVE_TWAP",
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
    })
    return {**body, "snapshot_sha256": _sha256_wire(body)}


def prove_twap_fill_log_causality(
    declaration: TwapDeclaration,
    child_fills: Sequence[TwapChildFill],
    status_events: Sequence[TwapStatusEvent],
    decision_times_ms: Sequence[int],
    *,
    cutoff_ms: int,
    seed: int = 20261202,
) -> dict[str, Any]:
    """Gap G1 proof: mutating/shuffling future child fills & future status transitions after
    ``cutoff_ms`` leaves all prefix TWAP decisions bit-for-bit identical."""
    cut = _int(cutoff_ms, "cutoff_ms")
    times = sorted(_int(t, "decision_time") for t in decision_times_ms)
    prefix_times = [t for t in times if t <= cut]
    suffix_times = [t for t in times if t > cut]
    if not prefix_times or not suffix_times:
        raise TwapDepegError("cutoff_ms must split decision_times_ms into non-empty prefix and suffix")

    def _run(fills, statuses) -> tuple[str, str]:
        pref = [evaluate_twap_follow_causal(declaration, now_ms=t, child_fills=fills, status_events=statuses) for t in prefix_times]
        suff = [evaluate_twap_follow_causal(declaration, now_ms=t, child_fills=fills, status_events=statuses) for t in suffix_times]
        return _sha256_wire(pref), _sha256_wire(suff)

    orig_pref, orig_suff = _run(child_fills, status_events)
    pref_fills = [f for f in child_fills if f.recv_ms <= cut]
    pref_statuses = [s for s in status_events if s.recv_ms <= cut]
    trunc_pref, _ = _run(pref_fills, pref_statuses)

    # Inject post-cutoff huge fill + early cancellation strictly after cutoff
    rng = random.Random(seed)
    mut_fills = [
        *pref_fills,
        TwapChildFill("poison_fill", declaration.twap_id, cut + 5_000, declaration.total_notional_usd * D("0.95"), D("100")),
    ]
    mut_statuses = [
        *pref_statuses,
        TwapStatusEvent("poison_cancel", declaration.twap_id, cut + 6_000, "CANCELLED"),
    ]
    rng.shuffle(mut_fills)
    rng.shuffle(mut_statuses)
    mut_pref, mut_suff = _run(mut_fills, mut_statuses)

    passed = hmac.compare_digest(orig_pref, trunc_pref) and hmac.compare_digest(orig_pref, mut_pref)
    return {
        "passed": passed,
        "cutoff_ms": cut,
        "prefix_count": len(prefix_times),
        "prefix_sha256": orig_pref,
        "truncated_prefix_sha256": trunc_pref,
        "perturbed_prefix_sha256": mut_pref,
        "suffix_changed": not hmac.compare_digest(orig_suff, mut_suff),
    }


# ===========================================================================
# PART 2: Depeg-With-Redemption Engine (G2 + G4 Closed) + C06
# ===========================================================================
@dataclass(frozen=True)
class RedemptionRailEvidence:
    """Stored, hashed contract-level redemption rail evidence (Gap G4, §2.3–2.4)."""

    rail_id: str
    rail_kind: str  # ONCHAIN_PSM | LST_UNSTAKE_QUEUE | ISSUER_BANK_RAIL | SYNTHETIC_DERIVATIVES | ALGORITHMIC_UNBACKED
    contract_address: str
    verified_onchain: bool
    caller_eligible: bool
    redemption_paused: bool
    backing_ratio: Decimal
    redemption_days: Decimal
    redemption_capacity_usd: Decimal
    redemption_fee_bp: Decimal
    evidence_sha256: str
    observed_ms: int
    counterparty_haircut_bp_override: Decimal | None = None

    def __post_init__(self) -> None:
        _ident(self.rail_id, "rail_id")
        rk = str(self.rail_kind).strip().upper()
        if rk not in VALID_RAIL_KINDS:
            raise TwapDepegError(f"unsupported rail_kind: {self.rail_kind!r}")
        _bool(self.verified_onchain, "verified_onchain")
        _bool(self.caller_eligible, "caller_eligible")
        _bool(self.redemption_paused, "redemption_paused")
        _dec(self.backing_ratio, "backing_ratio", minimum=ZERO)
        _dec(self.redemption_days, "redemption_days", minimum=ZERO)
        _dec(self.redemption_capacity_usd, "redemption_capacity_usd", minimum=ZERO)
        _dec(self.redemption_fee_bp, "redemption_fee_bp", minimum=ZERO, maximum=BPS)
        _int(self.observed_ms, "rail.observed_ms")
        if self.counterparty_haircut_bp_override is not None:
            _dec(self.counterparty_haircut_bp_override, "counterparty_haircut_bp_override", minimum=ZERO, maximum=BPS)


@dataclass(frozen=True)
class DepegObservation:
    """Executable market ask & optional perp funding snapshot for Depeg-With-Redemption."""

    asset: str
    asset_kind: str  # STABLECOIN | LST
    observed_ms: int
    executable_ask_price: Decimal
    fair_redemption_value: Decimal = ONE
    entry_fee_bp: Decimal = D("10")
    slippage_bp: Decimal = D("15")
    gas_cost_usd: Decimal = D("5")
    financing_apr: Decimal = D("0.06")
    perp_venue_available: bool = False
    perp_funding_rate_hourly: Decimal | None = None

    def __post_init__(self) -> None:
        _ident(self.asset, "asset")
        if str(self.asset_kind).strip().upper() not in ("STABLECOIN", "LST"):
            raise TwapDepegError(f"asset_kind must be STABLECOIN or LST, got {self.asset_kind!r}")
        _int(self.observed_ms, "obs.observed_ms")
        _dec(self.executable_ask_price, "executable_ask_price", strictly_positive=True)
        _dec(self.fair_redemption_value, "fair_redemption_value", strictly_positive=True)
        _dec(self.entry_fee_bp, "entry_fee_bp", minimum=ZERO, maximum=BPS)
        _dec(self.slippage_bp, "slippage_bp", minimum=ZERO, maximum=BPS)
        _dec(self.gas_cost_usd, "gas_cost_usd", minimum=ZERO)
        _dec(self.financing_apr, "financing_apr", minimum=ZERO)
        _bool(self.perp_venue_available, "perp_venue_available")
        if self.perp_funding_rate_hourly is not None:
            _dec(self.perp_funding_rate_hourly, "perp_funding_rate_hourly")


def _compounded_irr(holding_return: Decimal, eff_days: Decimal) -> Decimal:
    """Exact Decimal compounded annualized recovery IRR: ``(1 + r)^(365 / eff_days) - 1``."""
    with localcontext(_CTX):
        base = ONE + holding_return
        if base <= ZERO:
            return D("-1")
        exponent = DAYS_PER_YEAR / eff_days
        # Guard against Decimal overflow on absurdly high annualized exponents
        ln_base = base.ln()
        prod = exponent * ln_base
        if prod > D("50"):
            return D("50").exp() - ONE
        if prod < D("-50"):
            return D("-1")
        return prod.exp() - ONE


def evaluate_depeg_with_redemption(
    obs: DepegObservation,
    rail: RedemptionRailEvidence,
    *,
    now_ms: int,
    desired_notional_usd: Decimal = D("5000"),
    max_entry_price_ratio: Decimal = DEPEG_DEFAULT_MAX_ENTRY_PRICE,
    max_redemption_days: Decimal = DEPEG_DEFAULT_MAX_REDEMPTION_DAYS,
    min_backing_ratio: Decimal = DEPEG_DEFAULT_MIN_BACKING_RATIO,
    min_margin_bp: Decimal = DEPEG_DEFAULT_MIN_NET_BP,
    coupling6_max_pair_ratio: Decimal = COUPLING6_DEFAULT_MAX_PAIR_RATIO,
    max_age_ms: int = DEPEG_DEFAULT_MAX_AGE_MS,
) -> dict[str, Any]:
    """Evaluate Depeg-With-Redemption (< 0.97 ONLY with verified on-chain 1.00 redemption within N days).

    Full Gap G4 parity equation:
      ``Pi = V_red - P_mkt - gas - swap_fee - redemption_fee - time_value_cost - counterparty_haircut``
    """
    if not isinstance(obs, DepegObservation) or not isinstance(rail, RedemptionRailEvidence):
        raise TwapDepegError("obs and rail must be DepegObservation and RedemptionRailEvidence")
    now = _int(now_ms, "now_ms")
    max_age = _int(max_age_ms, "max_age_ms", minimum=1)
    if obs.observed_ms > now or rail.observed_ms > now:
        raise TwapDepegError("future depeg or rail telemetry rejected (fail-closed)")
    if now - obs.observed_ms > max_age or now - rail.observed_ms > max_age:
        raise TwapDepegError("stale depeg or rail telemetry rejected (fail-closed)")

    notional = _dec(desired_notional_usd, "desired_notional_usd", strictly_positive=True)
    max_ratio = _dec(max_entry_price_ratio, "max_entry_price_ratio", minimum=D("0.10"), maximum=D("0.999"))
    max_days = _dec(max_redemption_days, "max_redemption_days", strictly_positive=True)
    min_back = _dec(min_backing_ratio, "min_backing_ratio", strictly_positive=True)
    min_margin = _dec(min_margin_bp, "min_margin_bp", minimum=ZERO)
    c6_ratio = _dec(coupling6_max_pair_ratio, "coupling6_max_pair_ratio", minimum=ZERO, maximum=ONE)

    rail_kind = rail.rail_kind.strip().upper()
    solvency_refusals: list[str] = []
    skip_reasons: list[str] = []

    # Hard refusals (§2.3 & §2.4): NEVER overridden by discount or C06!
    if rail_kind in FORBIDDEN_RAIL_KINDS:
        solvency_refusals.append("REJECT_ALGORITHMIC_OR_UNBACKED")
    if not rail.verified_onchain:
        solvency_refusals.append("NO_VERIFIED_ONCHAIN_REDEMPTION_RAIL")
    if not rail.caller_eligible:
        solvency_refusals.append("CALLER_NOT_ELIGIBLE_FOR_REDEMPTION_RAIL")
    if not isinstance(rail.evidence_sha256, str) or not _HEX64_RE.match(rail.evidence_sha256.strip()):
        solvency_refusals.append("MISSING_STORED_RAIL_EVIDENCE_HASH")
    if not _is_valid_contract_address(rail.contract_address):
        solvency_refusals.append("INVALID_REDEMPTION_CONTRACT_ADDRESS")
    if rail.redemption_paused:
        solvency_refusals.append("REDEMPTION_RAIL_PAUSED")
    if rail.backing_ratio < min_back:
        solvency_refusals.append("INSOLVENT_UNDERCOLLATERALIZED_BACKING")
    if rail.redemption_days > max_days:
        solvency_refusals.append("REDEMPTION_WINDOW_EXCEEDS_MAX_DAYS")

    # Determine conservative counterparty haircut h (Gap G4)
    default_haircut_bp = COUNTERPARTY_HAIRCUT_BP_BY_RAIL.get(rail_kind)
    if default_haircut_bp is None:
        haircut_bp = BPS  # unbacked algorithmic rail -> 100% haircut (already hard-refused above)
    elif rail.counterparty_haircut_bp_override is not None:
        # Never allow weakening below pre-registered rail floor
        haircut_bp = max(default_haircut_bp, rail.counterparty_haircut_bp_override)
    else:
        haircut_bp = default_haircut_bp

    with localcontext(_CTX):
        v_red = obs.fair_redemption_value
        p_mkt = obs.executable_ask_price
        price_ratio = p_mkt / v_red
        if price_ratio >= max_ratio:
            skip_reasons.append("PRICE_NOT_BELOW_DEPEG_THRESHOLD")
        if v_red <= p_mkt:
            skip_reasons.append("NO_POSITIVE_REDEMPTION_DISCOUNT")
        if rail.redemption_capacity_usd < notional:
            skip_reasons.append("INSUFFICIENT_REDEMPTION_CAPACITY")

        units = notional / p_mkt
        gas_per_unit = obs.gas_cost_usd / units
        swap_fee_per_unit = p_mkt * (obs.entry_fee_bp + obs.slippage_bp) / BPS
        redemption_fee_per_unit = v_red * rail.redemption_fee_bp / BPS
        time_value_per_unit = p_mkt * obs.financing_apr * (rail.redemption_days / DAYS_PER_YEAR)
        haircut_per_unit = v_red * (haircut_bp / BPS)

        total_friction_1x = gas_per_unit + swap_fee_per_unit + redemption_fee_per_unit + time_value_per_unit + haircut_per_unit
        pi_1x = v_red - p_mkt - total_friction_1x
        # 2x stress doubles fees, slippage, gas, and haircut (clause 6 of §2.6)
        stress_doubled = TWO * (gas_per_unit + swap_fee_per_unit + redemption_fee_per_unit + haircut_per_unit) + time_value_per_unit
        pi_2x = v_red - p_mkt - stress_doubled

        gross_discount_bp = ((v_red - p_mkt) / p_mkt) * BPS
        net_margin_bp = (pi_1x / p_mkt) * BPS
        net_margin_2x_bp = (pi_2x / p_mkt) * BPS

        eff_days = max(rail.redemption_days, DEPEG_MIN_EFF_DAYS)
        holding_return = pi_1x / p_mkt
        simple_recovery_apr = holding_return * (DAYS_PER_YEAR / eff_days)
        recovery_irr = _compounded_irr(holding_return, eff_days)

        if net_margin_bp < min_margin:
            skip_reasons.append("NET_PARITY_MARGIN_BELOW_MIN_THRESHOLD")

        all_rejects = solvency_refusals + skip_reasons
        passed_all = len(all_rejects) == 0

        # Coupling #6 (Distress x Carry): NEVER overrides failed solvency/rail gates!
        c6_enabled = False
        c6_pair_notional = ZERO
        c6_bonus_bp = ZERO
        c6_reason = "SOLVENCY_OR_REDEMPTION_GATE_FAILED" if not passed_all else "NO_EXTREME_NEG_FUNDING"
        if passed_all and obs.perp_venue_available and obs.perp_funding_rate_hourly is not None:
            if obs.perp_funding_rate_hourly <= COUPLING6_MIN_NEG_FUNDING_HOURLY:
                c6_enabled = True
                c6_pair_notional = notional * c6_ratio
                hold_h = max(D("6"), rail.redemption_days * HOURS_PER_DAY)
                raw_fund_bp = (-obs.perp_funding_rate_hourly) * hold_h * COUPLING6_FUNDING_DECAY * BPS - TWO * HL_TAKER_FEE_BP
                c6_bonus_bp = max(ZERO, raw_fund_bp * c6_ratio)
                c6_reason = "PAIRED_DISTRESS_BUY_WITH_LONG_PERP_FUNDING_LEG"

    if solvency_refusals:
        action = "REJECT_INSOLVENT_OR_UNVERIFIED"
        approved_spot = ZERO
    elif skip_reasons:
        action = "SKIP"
        approved_spot = ZERO
    else:
        action = "BUY_DEPEG_AND_REDEEM_WITH_CARRY" if c6_enabled else "BUY_DEPEG_AND_REDEEM"
        approved_spot = _q(notional, Q2)

    body = _wire({
        "schema": SCHEMA,
        "engine": "DEPEG_WITH_REDEMPTION",
        "asset": obs.asset,
        "asset_kind": obs.asset_kind.upper(),
        "now_ms": now,
        "rail_id": rail.rail_id,
        "rail_kind": rail_kind,
        "rail_evidence_sha256": rail.evidence_sha256,
        "action": action,
        "approved_spot_notional_usd": approved_spot,
        "executable_ask_price": _q(p_mkt, Q6),
        "fair_redemption_value": _q(v_red, Q6),
        "price_to_redemption_ratio": _q(price_ratio, Q6),
        "backing_ratio": _q(rail.backing_ratio),
        "redemption_days": _q(rail.redemption_days),
        "counterparty_haircut_bp": _q(haircut_bp),
        "parity_equation_per_unit": {
            "v_red": _q(v_red, Q6),
            "p_mkt": _q(p_mkt, Q6),
            "gas_per_unit": _q(gas_per_unit, Q6),
            "swap_fee_per_unit": _q(swap_fee_per_unit, Q6),
            "redemption_fee_per_unit": _q(redemption_fee_per_unit, Q6),
            "time_value_cost_per_unit": _q(time_value_per_unit, Q6),
            "counterparty_haircut_per_unit": _q(haircut_per_unit, Q6),
            "parity_margin_pi": _q(pi_1x, Q6),
            "parity_margin_pi_2x_cost": _q(pi_2x, Q6),
        },
        "gross_discount_bp": _q(gross_discount_bp),
        "net_margin_bp": _q(net_margin_bp),
        "net_margin_2x_cost_bp": _q(net_margin_2x_bp),
        "simple_recovery_apr": _q(simple_recovery_apr),
        "compounded_recovery_irr": _q(recovery_irr),
        "coupling6_distress_carry": {
            "enabled": c6_enabled,
            "pair_notional_usd": _q(c6_pair_notional, Q2),
            "expected_funding_bonus_bp": _q(c6_bonus_bp),
            "combined_net_margin_bp": _q(net_margin_bp + c6_bonus_bp),
            "reason": c6_reason,
        },
        "solvency_refusals": solvency_refusals,
        "reject_reasons": all_rejects,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
    })
    return {**body, "snapshot_sha256": _sha256_wire(body)}


def evaluate_depeg_post_entry_risk(
    rail: RedemptionRailEvidence,
    *,
    now_ms: int,
    open_position_notional_usd: Decimal,
    min_backing_ratio: Decimal = DEPEG_DEFAULT_MIN_BACKING_RATIO,
) -> dict[str, Any]:
    """Post-entry solvency & rail-pause exit monitor (§2.7: reduce immediately, NEVER average down)."""
    now = _int(now_ms, "now_ms")
    pos_ntl = _dec(open_position_notional_usd, "open_position_notional_usd", minimum=ZERO)
    min_back = _dec(min_backing_ratio, "min_backing_ratio", strictly_positive=True)
    if rail.observed_ms > now:
        raise TwapDepegError("future rail observation rejected")

    triggers: list[str] = []
    if rail.redemption_paused:
        triggers.append("POST_ENTRY_REDEMPTION_RAIL_PAUSED")
    if rail.backing_ratio < min_back:
        triggers.append("POST_ENTRY_BACKING_BELOW_PAR")
    if not rail.verified_onchain or not rail.caller_eligible:
        triggers.append("POST_ENTRY_RAIL_VERIFICATION_OR_ELIGIBILITY_LOST")

    must_reduce = len(triggers) > 0 and pos_ntl > ZERO
    body = _wire({
        "schema": SCHEMA,
        "engine": "DEPEG_POST_ENTRY_RISK",
        "rail_id": rail.rail_id,
        "now_ms": now,
        "open_position_notional_usd": _q(pos_ntl, Q2),
        "must_reduce_immediately": must_reduce,
        "action": "REDUCE_IMMEDIATELY_DO_NOT_WAIT_FOR_PAR" if must_reduce else "HOLD_TO_REDEMPTION",
        "no_averaging_down": True,
        "risk_reduction_immune": True,
        "triggers": triggers,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
    })
    return {**body, "snapshot_sha256": _sha256_wire(body)}


def prove_depeg_causality(
    frames: Sequence[tuple[int, DepegObservation, RedemptionRailEvidence]],
    *,
    cutoff_index: int,
    desired_notional_usd: Decimal = D("5000"),
    seed: int = 20261202,
) -> dict[str, Any]:
    """Gap G2 proof: mutating/shuffling future price, backing ratio, pause flag, or capacity
    strictly after ``cutoff_index`` leaves all prefix decisions bit-for-bit identical."""
    if len(frames) < 2 or not 1 <= cutoff_index < len(frames):
        raise TwapDepegError("invalid frames or cutoff_index for prove_depeg_causality")

    def _run(seq) -> tuple[str, str]:
        pref = [evaluate_depeg_with_redemption(o, r, now_ms=t, desired_notional_usd=desired_notional_usd) for t, o, r in seq[:cutoff_index]]
        suff = [evaluate_depeg_with_redemption(o, r, now_ms=t, desired_notional_usd=desired_notional_usd) for t, o, r in seq[cutoff_index:]]
        return _sha256_wire(pref), _sha256_wire(suff)

    orig_pref, orig_suff = _run(frames)
    prefix = list(frames[:cutoff_index])
    trunc_pref = _sha256_wire([
        evaluate_depeg_with_redemption(o, r, now_ms=t, desired_notional_usd=desired_notional_usd)
        for t, o, r in prefix
    ])

    # Mutate future suffix: crash backing < 1, pause rail, drop capacity, change price
    rng = random.Random(seed)
    mut_suffix = []
    for t, o, r in frames[cutoff_index:]:
        mut_o = DepegObservation(
            asset=o.asset,
            asset_kind=o.asset_kind,
            observed_ms=o.observed_ms,
            executable_ask_price=D("0.72"),
            fair_redemption_value=o.fair_redemption_value,
            entry_fee_bp=o.entry_fee_bp,
            slippage_bp=o.slippage_bp,
            gas_cost_usd=o.gas_cost_usd,
            financing_apr=o.financing_apr,
            perp_venue_available=o.perp_venue_available,
            perp_funding_rate_hourly=D("-0.001"),
        )
        mut_r = RedemptionRailEvidence(
            rail_id=r.rail_id,
            rail_kind=r.rail_kind,
            contract_address=r.contract_address,
            verified_onchain=r.verified_onchain,
            caller_eligible=r.caller_eligible,
            redemption_paused=True,
            backing_ratio=D("0.82"),
            redemption_days=r.redemption_days,
            redemption_capacity_usd=D("100"),
            redemption_fee_bp=r.redemption_fee_bp,
            evidence_sha256=r.evidence_sha256,
            observed_ms=r.observed_ms,
        )
        mut_suffix.append((t, mut_o, mut_r))
    rng.shuffle(mut_suffix)
    mut_pref, mut_suff = _run([*prefix, *mut_suffix])

    passed = hmac.compare_digest(orig_pref, trunc_pref) and hmac.compare_digest(orig_pref, mut_pref)
    return {
        "passed": passed,
        "cutoff_index": cutoff_index,
        "cutoff_ms": frames[cutoff_index - 1][0],
        "prefix_sha256": orig_pref,
        "truncated_prefix_sha256": trunc_pref,
        "perturbed_prefix_sha256": mut_pref,
        "suffix_changed": not hmac.compare_digest(orig_suff, mut_suff),
    }


# ---------------------------------------------------------------------------
# Deterministic Offline Fixtures & Sealed Unified Snapshot
# ---------------------------------------------------------------------------
def build_sample_twap_and_depeg_fixtures(now_ms: int = SAMPLE_NOW_MS) -> dict[str, Any]:
    """Deterministic fixtures covering TWAP-Follow, C04 veto, Depeg-With-Redemption, and C06."""
    decl = TwapDeclaration(
        twap_id="hl_twap_sol_001",
        coin="SOL",
        side=1,
        total_notional_usd=D("1200000"),
        start_ms=now_ms - 600_000,
        end_ms=now_ms + 3_000_000,  # 50 min remaining
        recv_ms=now_ms - 600_000,
        verified_onchain=True,
        adv_24h_usd=D("20000000"),  # ~5% ADV remaining
        contra_depth_10bp_usd=D("180000"),
        hourly_funding_rate=D("0.00005"),
        is_top10_coin=True,
        atr20_1h_pct=D("0.018"),
    )
    fills = (
        TwapChildFill("f1", "hl_twap_sol_001", now_ms - 300_000, D("100000"), D("200")),
        TwapChildFill("f2", "hl_twap_sol_001", now_ms - 60_000, D("100000"), D("200.5")),
        TwapChildFill("f3", "hl_twap_sol_001", now_ms + 300_000, D("200000"), D("201")),
    )
    statuses = (
        TwapStatusEvent("s1", "hl_twap_sol_001", now_ms - 600_000, "ACTIVE"),
    )
    veto = TwapVetoTelemetry(
        observed_ms=now_ms - 5_000,
        o4_state="NORMAL",
        h1_wash_score_0_1=D("0.10"),
        o2_cascade_pressure_0_1=D("0.15"),
        o2_cascade_direction=1,
    )

    ev_hash = hashlib.sha256(b"sky-psm-usds-verified-contract-v1").hexdigest()
    rail = RedemptionRailEvidence(
        rail_id="sky_psm_usdc_v1",
        rail_kind="ONCHAIN_PSM",
        contract_address="0x1111111111111111111111111111111111111111",
        verified_onchain=True,
        caller_eligible=True,
        redemption_paused=False,
        backing_ratio=D("1.04"),
        redemption_days=D("2"),
        redemption_capacity_usd=D("5000000"),
        redemption_fee_bp=D("5"),
        evidence_sha256=ev_hash,
        observed_ms=now_ms - 10_000,
    )
    depeg_obs = DepegObservation(
        asset="USDS",
        asset_kind="STABLECOIN",
        observed_ms=now_ms - 5_000,
        executable_ask_price=D("0.945"),
        fair_redemption_value=D("1.00"),
        entry_fee_bp=D("10"),
        slippage_bp=D("15"),
        gas_cost_usd=D("5"),
        financing_apr=D("0.05"),
        perp_venue_available=True,
        perp_funding_rate_hourly=D("-0.0004"),
    )
    return {
        "twap_declaration": decl,
        "twap_child_fills": fills,
        "twap_status_events": statuses,
        "twap_veto_telemetry": veto,
        "depeg_observation": depeg_obs,
        "depeg_rail": rail,
    }


def build_twap_depeg_snapshot(*, now_ms: int = SAMPLE_NOW_MS) -> dict[str, Any]:
    """Build deterministic sealed snapshot covering TWAP-Follow, C04, Depeg-With-Redemption,
    C06, and both Gap G1 & Gap G2 causality proofs."""
    fx = build_sample_twap_and_depeg_fixtures(now_ms)
    twap_res = evaluate_twap_follow_causal(
        fx["twap_declaration"],
        now_ms=now_ms,
        child_fills=fx["twap_child_fills"],
        status_events=fx["twap_status_events"],
        veto_telemetry=fx["twap_veto_telemetry"],
    )
    c04_res = evaluate_c04_twap_fade_veto_causal(
        coin="SOL",
        proposed_fade_direction=-1,
        now_ms=now_ms,
        declarations=(fx["twap_declaration"],),
        child_fills=fx["twap_child_fills"],
        status_events=fx["twap_status_events"],
    )
    depeg_res = evaluate_depeg_with_redemption(
        fx["depeg_observation"],
        fx["depeg_rail"],
        now_ms=now_ms,
    )
    twap_proof = prove_twap_fill_log_causality(
        fx["twap_declaration"],
        fx["twap_child_fills"],
        fx["twap_status_events"],
        [now_ms - 240_000, now_ms, now_ms + 360_000, now_ms + 600_000],
        cutoff_ms=now_ms,
    )
    depeg_frames = [
        (
            now_ms + i * 60_000,
            DepegObservation(
                asset="USDS",
                asset_kind="STABLECOIN",
                observed_ms=now_ms + i * 60_000 - 5_000,
                executable_ask_price=D("0.945") + D(i) * D("0.002"),
                fair_redemption_value=D("1.00"),
                perp_venue_available=True,
                perp_funding_rate_hourly=D("-0.0004"),
            ),
            RedemptionRailEvidence(
                rail_id=fx["depeg_rail"].rail_id,
                rail_kind=fx["depeg_rail"].rail_kind,
                contract_address=fx["depeg_rail"].contract_address,
                verified_onchain=True,
                caller_eligible=True,
                redemption_paused=False,
                backing_ratio=D("1.04"),
                redemption_days=D("2"),
                redemption_capacity_usd=D("5000000"),
                redemption_fee_bp=D("5"),
                evidence_sha256=fx["depeg_rail"].evidence_sha256,
                observed_ms=now_ms + i * 60_000 - 10_000,
            ),
        )
        for i in range(4)
    ]
    depeg_proof = prove_depeg_causality(depeg_frames, cutoff_index=2)

    contents = _wire({
        "schema": SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "prohibits_price_pushing": PROHIBITS_PRICE_PUSHING,
        "now_ms": now_ms,
        "gaps_closed": ["G1", "G2", "G4", "G5"],
        "twap_follow": twap_res,
        "c04_twap_fade_veto": c04_res,
        "depeg_with_redemption": depeg_res,
        "causality_proofs": {
            "g1_twap_fill_log": twap_proof,
            "g2_depeg_redemption": depeg_proof,
        },
    })
    content_sha = _sha256_wire(contents)
    envelope = {**contents, "content_sha256": content_sha}
    return {**envelope, "snapshot_sha256": _sha256_wire(envelope)}


def verify_twap_depeg_snapshot(doc: Mapping[str, Any]) -> bool:
    """Verify canonical ``content_sha256`` and ``snapshot_sha256`` in constant time."""
    try:
        if (
            not isinstance(doc, Mapping)
            or doc.get("schema") != SCHEMA
            or doc.get("paper_shadow_only") is not True
            or doc.get("live_order_capable") is not False
            or doc.get("prohibits_price_pushing") is not True
        ):
            return False
        cont_sha = doc.get("content_sha256")
        snap_sha = doc.get("snapshot_sha256")
        if not (isinstance(cont_sha, str) and len(cont_sha) == 64 and isinstance(snap_sha, str) and len(snap_sha) == 64):
            return False
        envelope = {k: v for k, v in doc.items() if k != "snapshot_sha256"}
        contents = {k: v for k, v in envelope.items() if k != "content_sha256"}
        if _wire(envelope) != envelope:
            return False
        return (
            hmac.compare_digest(_sha256_wire(contents), cont_sha)
            and hmac.compare_digest(_sha256_wire(envelope), snap_sha)
        )
    except Exception:
        return False


__all__ = [
    "PAPER_SHADOW_ONLY",
    "LIVE_ORDER_CAPABLE",
    "EXECUTION_MODE",
    "PROHIBITS_PRICE_PUSHING",
    "SCHEMA",
    "TWAP_DEFAULT_VISIBILITY_DELAY_MS",
    "TWAP_DEFAULT_MIN_REMAINING_MIN",
    "TWAP_DEFAULT_MIN_ADV_SHARE",
    "TWAP_DEFAULT_MIN_CONTRA_DEPTH_USD",
    "COUPLING4_DEFAULT_VETO_MIN_NOTIONAL_USD",
    "DEPEG_DEFAULT_MAX_ENTRY_PRICE",
    "DEPEG_DEFAULT_MAX_REDEMPTION_DAYS",
    "DEPEG_DEFAULT_MIN_BACKING_RATIO",
    "DEPEG_DEFAULT_MIN_NET_BP",
    "COUNTERPARTY_HAIRCUT_BP_BY_RAIL",
    "FORBIDDEN_RAIL_KINDS",
    "VALID_RAIL_KINDS",
    "SAMPLE_NOW_MS",
    "TwapDepegError",
    "TwapDeclaration",
    "TwapChildFill",
    "TwapStatusEvent",
    "TwapVetoTelemetry",
    "CausalTwapState",
    "RedemptionRailEvidence",
    "DepegObservation",
    "reconstruct_twap_state_at",
    "evaluate_twap_follow_causal",
    "evaluate_c04_twap_fade_veto_causal",
    "prove_twap_fill_log_causality",
    "evaluate_depeg_with_redemption",
    "evaluate_depeg_post_entry_risk",
    "prove_depeg_causality",
    "build_sample_twap_and_depeg_fixtures",
    "build_twap_depeg_snapshot",
    "verify_twap_depeg_snapshot",
]
