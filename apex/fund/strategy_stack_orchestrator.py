"""APEX Unified Multi-Strategy Production Stack Orchestrator & Central-Book Cross-Sleeve Netting Engine.

Why this module exists:
- Unifies all 15 APEX alpha and arbitrage sleeves under a single fail-closed lifecycle state machine,
  Central-Book cross-sleeve netting engine, hard post-netting portfolio risk governor, and
  venue-agnostic execution ticket emitter.
- Eliminates self-crossing external fees and spread slippage when opposing sleeves trade the same
  asset simultaneously (e.g., Sleeve A +$40k BTC and Sleeve B -$30k BTC -> single +$10k BTC external
  ticket, $60k internalized gross volume, exact fee savings calculated transparently).
- Enforces strict pilot-aligned portfolio caps AFTER netting (`max_coin=5%`, `max_gross=2.0x`,
  `max_net=0.25x`, `max_venue_share=35%`, smooth drawdown de-risking ladder, immediate HALT/FLATTEN
  kill switches) and emits reduction-first tickets (`reduce_only=True` strictly before openings).

Safety boundaries (docs/GROUND_TRUTH.md §0, §4, §6):
- Pure Python stdlib + numpy only; zero network I/O, zero disk writes, zero secret reads.
- NEVER enables live trading by default: zero sleeves start in `LIVE_AUTHORIZED`.
- NEVER submits orders or connects to exchanges; produces deterministic, JSON-safe telemetry and
  venue-agnostic execution tickets for downstream OMS adapters (`venue_spine`, CCXT, Intafaced).
- Full mathematical specification: `docs/pending/SMART_STRATEGY_STACK_SPEC.md`.
"""
from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

import numpy as np

# ------------------------------------------------------------------------------------------------ constants
DEFAULT_ROUNDTRIP_COST_BP: float = 9.0  # 2 * 4.5 bp Hyperliquid base taker fee (GROUND_TRUTH.md §1.1)
UNRESOLVED_VENUE: str = "UNRESOLVED_VENUE"
_EPS: float = 1e-12
_CLEAN_EPS: float = 1e-10
_MAX_PROJ_ITERS: int = 64

SUPPORTED_REGIMES: Tuple[str, ...] = (
    "CALM_CARRY",
    "TRENDING_BREAKOUT",
    "VOL_SHOCK_CASCADE",
    "DISLOCATION_DEPEG",
    "RISK_OFF_DEFENSIVE",
)

# Continuous strictly decreasing drawdown scale knots expressed as (dd / dd_hard_stop, gross_scale).
DRAWDOWN_LADDER_U = np.array([0.00, 0.30, 0.60, 0.80, 1.00], dtype=np.float64)
DRAWDOWN_LADDER_SCALE = np.array([1.00, 0.85, 0.50, 0.25, 0.00], dtype=np.float64)


class SleeveState(str, Enum):
    """Strict promotion lifecycle states for APEX strategy sleeves (fail-closed)."""

    DISABLED = "DISABLED"
    SIM_ONLY = "SIM_ONLY"
    PAPER_SHADOW = "PAPER_SHADOW"
    TESTNET = "TESTNET"
    LIVE_READY_PENDING_OWNER_SIGNOFF = "LIVE_READY_PENDING_OWNER_SIGNOFF"
    LIVE_AUTHORIZED = "LIVE_AUTHORIZED"


SLEEVE_STATE_ORDER: Tuple[SleeveState, ...] = (
    SleeveState.DISABLED,
    SleeveState.SIM_ONLY,
    SleeveState.PAPER_SHADOW,
    SleeveState.TESTNET,
    SleeveState.LIVE_READY_PENDING_OWNER_SIGNOFF,
    SleeveState.LIVE_AUTHORIZED,
)

NON_LIVE_STATES = frozenset(
    {
        SleeveState.DISABLED,
        SleeveState.SIM_ONLY,
        SleeveState.PAPER_SHADOW,
        SleeveState.TESTNET,
        SleeveState.LIVE_READY_PENDING_OWNER_SIGNOFF,
    }
)

BOOK_ELIGIBLE_STATES = frozenset(
    {
        SleeveState.PAPER_SHADOW,
        SleeveState.TESTNET,
        SleeveState.LIVE_READY_PENDING_OWNER_SIGNOFF,
        SleeveState.LIVE_AUTHORIZED,
    }
)


def _clean_float(value: float, digits: Optional[int] = None) -> float:
    """Convert to plain finite Python float, removing -0.0 and tiny numerical dust."""
    v = float(value)
    if not math.isfinite(v):
        raise ValueError(f"non-finite float encountered: {value!r}")
    if abs(v) < _CLEAN_EPS:
        v = 0.0
    if digits is not None:
        v = round(v, digits)
        if abs(v) < _CLEAN_EPS:
            v = 0.0
    return v


def _parse_sleeve_state(mode: Union[SleeveState, str]) -> SleeveState:
    if isinstance(mode, SleeveState):
        return mode
    if isinstance(mode, str):
        key = mode.strip().upper()
        try:
            return SleeveState(key)
        except ValueError as exc:
            valid = ", ".join(s.value for s in SLEEVE_STATE_ORDER)
            raise ValueError(f"unknown SleeveState {mode!r}; expected one of: {valid}") from exc
    raise TypeError(f"mode must be SleeveState or str, got {type(mode).__name__}")


def _conservative_execution_mode(states: Iterable[SleeveState]) -> str:
    """Return the strictest/most-conservative execution mode across contributing sleeves."""
    seen = set(states)
    if not seen:
        return SleeveState.PAPER_SHADOW.value
    if SleeveState.SIM_ONLY in seen:
        return SleeveState.SIM_ONLY.value
    if seen == {SleeveState.LIVE_AUTHORIZED}:
        return SleeveState.LIVE_AUTHORIZED.value
    if SleeveState.PAPER_SHADOW in seen or SleeveState.LIVE_READY_PENDING_OWNER_SIGNOFF in seen:
        return SleeveState.PAPER_SHADOW.value
    if SleeveState.TESTNET in seen:
        return SleeveState.TESTNET.value
    return SleeveState.PAPER_SHADOW.value


def _deterministic_cloid_seed(cycle_id: str, venue: str, symbol: str, leg: str) -> str:
    """Deterministic idempotency seed ready for `apex.desk.venue_spine.encode_client_id`."""
    payload = f"{cycle_id}|{venue}|{symbol}|{leg}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:32]


def drawdown_scale_for(drawdown_pct: float, dd_hard_stop: float = 0.10) -> float:
    """Smooth piecewise-linear drawdown de-risking multiplier in [0.0, 1.0].

    At drawdown_pct == 0.0 -> 1.0; strictly decreasing over [0.0, dd_hard_stop];
    at drawdown_pct >= dd_hard_stop -> 0.0 (automatic hard-stop flatten).
    """
    dd = float(drawdown_pct)
    stop = float(dd_hard_stop)
    if not math.isfinite(dd) or dd < 0.0:
        raise ValueError(f"drawdown_pct must be finite and >= 0.0, got {drawdown_pct!r}")
    if not math.isfinite(stop) or stop <= 0.0:
        raise ValueError(f"dd_hard_stop must be finite and > 0.0, got {dd_hard_stop!r}")
    if dd <= 0.0:
        return 1.0
    if dd >= stop:
        return 0.0
    u = dd / stop
    return float(np.interp(u, DRAWDOWN_LADDER_U, DRAWDOWN_LADDER_SCALE))


# ------------------------------------------------------------------------------------------------ dataclasses
@dataclass(frozen=True)
class SleeveSpec:
    """Static + lifecycle specification for a single APEX strategy sleeve."""

    sleeve_id: str
    display_name: str
    category: str
    state: SleeveState = SleeveState.SIM_ONLY
    default_budget: float = 0.10
    primary_venue: str = "hyperliquid"
    venues: Tuple[str, ...] = ("hyperliquid",)
    rebalance_cadence: str = "daily_utc"
    preferred_order_type: str = "IOC_LIMIT"
    regime_multipliers: Mapping[str, float] = field(
        default_factory=lambda: {
            "CALM_CARRY": 1.0,
            "TRENDING_BREAKOUT": 1.0,
            "VOL_SHOCK_CASCADE": 0.5,
            "DISLOCATION_DEPEG": 0.75,
            "RISK_OFF_DEFENSIVE": 0.25,
        }
    )
    source_module: str = ""
    description: str = ""
    owner_live_authorized: bool = False
    security_audit_passed: bool = False
    signed_token_verified: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.sleeve_id, str) or not self.sleeve_id.strip():
            raise ValueError("sleeve_id must be a non-empty string")
        parsed = _parse_sleeve_state(self.state)
        object.__setattr__(self, "state", parsed)
        if not math.isfinite(float(self.default_budget)) or float(self.default_budget) < 0.0:
            raise ValueError(f"default_budget must be finite and >= 0, got {self.default_budget!r}")
        object.__setattr__(self, "default_budget", float(self.default_budget))
        if not isinstance(self.primary_venue, str) or not self.primary_venue.strip():
            raise ValueError("primary_venue must be a non-empty string")
        venues_tuple = tuple(str(v) for v in self.venues) if self.venues else (self.primary_venue,)
        object.__setattr__(self, "venues", venues_tuple)
        mults: Dict[str, float] = {}
        for k, v in dict(self.regime_multipliers).items():
            fv = float(v)
            if not math.isfinite(fv) or fv < 0.0:
                raise ValueError(f"regime multiplier for {k!r} must be finite and >= 0, got {v!r}")
            mults[str(k)] = fv
        object.__setattr__(self, "regime_multipliers", mults)

    def to_summary_dict(self) -> Dict[str, Any]:
        return {
            "sleeve_id": self.sleeve_id,
            "display_name": self.display_name,
            "category": self.category,
            "state": self.state.value,
            "default_budget": _clean_float(self.default_budget, 4),
            "primary_venue": self.primary_venue,
            "venues": list(self.venues),
            "rebalance_cadence": self.rebalance_cadence,
            "preferred_order_type": self.preferred_order_type,
            "source_module": self.source_module,
            "owner_live_authorized": bool(self.owner_live_authorized),
            "security_audit_passed": bool(self.security_audit_passed),
            "signed_token_verified": bool(self.signed_token_verified),
        }


@dataclass(frozen=True)
class StackRiskLimits:
    """Hard portfolio-level risk governor limits applied AFTER cross-sleeve netting."""

    equity_usd: float = 250_000.0
    max_gross: float = 2.0
    max_net: float = 0.25
    max_coin: float = 0.05
    max_venue_share: float = 0.35
    drawdown_pct: float = 0.0
    halt_active: bool = False
    flatten_active: bool = False
    dd_hard_stop: float = 0.10
    min_order_usd: float = 10.0

    def __post_init__(self) -> None:
        if not math.isfinite(float(self.equity_usd)) or float(self.equity_usd) <= 0.0:
            raise ValueError(f"equity_usd must be finite and > 0, got {self.equity_usd!r}")
        for name in ("max_gross", "max_net", "max_coin", "drawdown_pct", "min_order_usd"):
            val = float(getattr(self, name))
            if not math.isfinite(val) or val < 0.0:
                raise ValueError(f"{name} must be finite and >= 0, got {val!r}")
        if not math.isfinite(float(self.max_venue_share)) or not (0.0 < float(self.max_venue_share) <= 1.0):
            raise ValueError(f"max_venue_share must be in (0, 1], got {self.max_venue_share!r}")
        if not math.isfinite(float(self.dd_hard_stop)) or float(self.dd_hard_stop) <= 0.0:
            raise ValueError(f"dd_hard_stop must be finite and > 0, got {self.dd_hard_stop!r}")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "equity_usd": _clean_float(self.equity_usd, 2),
            "max_gross": _clean_float(self.max_gross, 4),
            "max_net": _clean_float(self.max_net, 4),
            "max_coin": _clean_float(self.max_coin, 4),
            "max_venue_share": _clean_float(self.max_venue_share, 4),
            "drawdown_pct": _clean_float(self.drawdown_pct, 6),
            "dd_hard_stop": _clean_float(self.dd_hard_stop, 4),
            "min_order_usd": _clean_float(self.min_order_usd, 2),
            "halt_active": bool(self.halt_active),
            "flatten_active": bool(self.flatten_active),
        }


@dataclass(frozen=True)
class ExecutionTicket:
    """Standardized venue-agnostic execution ticket ready for downstream OMS adapters."""

    symbol: str
    venue: str
    side: str
    delta_usd: float
    order_type: str = "IOC_LIMIT"
    reduce_only: bool = False
    execution_mode: str = SleeveState.PAPER_SHADOW.value
    source_sleeves: Tuple[str, ...] = ()
    notional_usd: float = 0.0
    current_weight: float = 0.0
    target_weight: float = 0.0
    client_order_id_seed: str = ""
    ticket_id: str = ""
    status: str = "READY"
    actionable_now: bool = True
    deferred_until_close_confirmed: bool = False
    depends_on_ticket_id: Optional[str] = None
    depends_on_ticket_ids: Tuple[str, ...] = ()
    requires_venue_resolution: bool = False

    def __post_init__(self) -> None:
        s = str(self.side).lower()
        if s not in ("buy", "sell"):
            raise ValueError(f"side must be 'buy' or 'sell', got {self.side!r}")
        object.__setattr__(self, "side", s)
        d = _clean_float(self.delta_usd)
        object.__setattr__(self, "delta_usd", d)
        object.__setattr__(self, "notional_usd", _clean_float(abs(d)))
        object.__setattr__(self, "source_sleeves", tuple(sorted(str(x) for x in self.source_sleeves)))
        tid = str(self.ticket_id).strip() if self.ticket_id else str(self.client_order_id_seed).strip()
        if not tid:
            leg_label = "reduce" if self.reduce_only else "open"
            tid = f"{self.venue}:{self.symbol}:{s}:{leg_label}"
        object.__setattr__(self, "ticket_id", tid)

        dep_ids = tuple(str(x) for x in self.depends_on_ticket_ids if str(x).strip())
        dep_id = str(self.depends_on_ticket_id).strip() if self.depends_on_ticket_id else None
        if dep_id and not dep_ids:
            dep_ids = (dep_id,)
        elif dep_ids and dep_id is None:
            dep_id = dep_ids[0]
        object.__setattr__(self, "depends_on_ticket_id", dep_id)
        object.__setattr__(self, "depends_on_ticket_ids", dep_ids)

        req_res = bool(self.requires_venue_resolution or self.venue == UNRESOLVED_VENUE)
        deferred = bool(self.deferred_until_close_confirmed)
        object.__setattr__(self, "requires_venue_resolution", req_res)
        object.__setattr__(self, "deferred_until_close_confirmed", deferred)

        actionable = bool(self.actionable_now) and (not req_res) and (not deferred)
        object.__setattr__(self, "actionable_now", actionable)

        status_val = str(self.status).strip() if self.status else "READY"
        if req_res and status_val == "READY":
            status_val = "BLOCKED_UNRESOLVED_VENUE"
        elif deferred and status_val == "READY":
            status_val = "DEFERRED_PENDING_CLOSE"
        object.__setattr__(self, "status", status_val)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "symbol": self.symbol,
            "venue": self.venue,
            "side": self.side,
            "delta_usd": _clean_float(self.delta_usd, 2),
            "notional_usd": _clean_float(self.notional_usd, 2),
            "order_type": self.order_type,
            "reduce_only": bool(self.reduce_only),
            "execution_mode": self.execution_mode,
            "source_sleeves": list(self.source_sleeves),
            "current_weight": _clean_float(self.current_weight, 6),
            "target_weight": _clean_float(self.target_weight, 6),
            "client_order_id_seed": self.client_order_id_seed,
            "status": self.status,
            "actionable_now": bool(self.actionable_now),
            "deferred_until_close_confirmed": bool(self.deferred_until_close_confirmed),
            "depends_on_ticket_id": self.depends_on_ticket_id,
            "depends_on_ticket_ids": list(self.depends_on_ticket_ids),
            "requires_venue_resolution": bool(self.requires_venue_resolution),
        }


@dataclass(frozen=True)
class NettingResult:
    """Complete deterministic output of CentralBookNetter.net_sleeves."""

    pre_net_gross: float
    raw_post_net_gross: float
    post_net_gross: float
    pre_net_gross_usd: float
    raw_post_net_gross_usd: float
    post_net_gross_usd: float
    net_exposure: float
    net_exposure_usd: float
    max_coin_exposure: float
    internalized_usd: float
    matched_notional_usd: float
    netting_efficiency_ratio: float
    netting_efficiency_pct: float
    roundtrip_cost_bp: float
    one_way_cost_bp: float
    estimated_fee_savings_usd: float
    roundtrip_lifecycle_savings_usd: float
    drawdown_scale: float
    execution_mode: str
    target_book: Dict[str, float]
    target_book_usd: Dict[str, float]
    raw_netted_book: Dict[str, float]
    sleeve_attribution: Dict[str, Dict[str, Dict[str, float]]]
    venue_gross_shares: Dict[str, float]
    tickets: Tuple[ExecutionTicket, ...]
    skipped_tickets: Tuple[Dict[str, Any], ...]
    risk_clips: Tuple[Dict[str, Any], ...]
    limits: StackRiskLimits
    actionable_tickets: Tuple[ExecutionTicket, ...] = ()
    deferred_tickets: Tuple[ExecutionTicket, ...] = ()
    unresolved_venue_tickets: Tuple[ExecutionTicket, ...] = ()
    effective_flatten: bool = False
    drawdown_hard_stop_triggered: bool = False
    venue_resolution_blockers: Tuple[Dict[str, Any], ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "pre_net_gross": _clean_float(self.pre_net_gross, 6),
            "raw_post_net_gross": _clean_float(self.raw_post_net_gross, 6),
            "post_net_gross": _clean_float(self.post_net_gross, 6),
            "pre_net_gross_usd": _clean_float(self.pre_net_gross_usd, 2),
            "raw_post_net_gross_usd": _clean_float(self.raw_post_net_gross_usd, 2),
            "post_net_gross_usd": _clean_float(self.post_net_gross_usd, 2),
            "net_exposure": _clean_float(self.net_exposure, 6),
            "net_exposure_usd": _clean_float(self.net_exposure_usd, 2),
            "max_coin_exposure": _clean_float(self.max_coin_exposure, 6),
            "internalized_usd": _clean_float(self.internalized_usd, 2),
            "matched_notional_usd": _clean_float(self.matched_notional_usd, 2),
            "netting_efficiency_ratio": _clean_float(self.netting_efficiency_ratio, 6),
            "netting_efficiency_pct": _clean_float(self.netting_efficiency_pct, 4),
            "roundtrip_cost_bp": _clean_float(self.roundtrip_cost_bp, 4),
            "one_way_cost_bp": _clean_float(self.one_way_cost_bp, 4),
            "estimated_fee_savings_usd": _clean_float(self.estimated_fee_savings_usd, 4),
            "roundtrip_lifecycle_savings_usd": _clean_float(self.roundtrip_lifecycle_savings_usd, 4),
            "drawdown_scale": _clean_float(self.drawdown_scale, 6),
            "effective_flatten": bool(self.effective_flatten),
            "drawdown_hard_stop_triggered": bool(self.drawdown_hard_stop_triggered),
            "execution_mode": self.execution_mode,
            "target_book": {k: _clean_float(v, 6) for k, v in sorted(self.target_book.items())},
            "target_book_usd": {k: _clean_float(v, 2) for k, v in sorted(self.target_book_usd.items())},
            "raw_netted_book": {k: _clean_float(v, 6) for k, v in sorted(self.raw_netted_book.items())},
            "sleeve_attribution": self.sleeve_attribution,
            "venue_gross_shares": {k: _clean_float(v, 6) for k, v in sorted(self.venue_gross_shares.items())},
            "tickets": [t.to_dict() for t in self.tickets],
            "actionable_tickets": [t.to_dict() for t in self.actionable_tickets],
            "deferred_tickets": [t.to_dict() for t in self.deferred_tickets],
            "unresolved_venue_tickets": [t.to_dict() for t in self.unresolved_venue_tickets],
            "venue_resolution_blockers": [dict(x) for x in self.venue_resolution_blockers],
            "skipped_tickets": [dict(x) for x in self.skipped_tickets],
            "risk_clips": [dict(x) for x in self.risk_clips],
            "limits": self.limits.to_dict(),
        }


# ------------------------------------------------------------------------------------------------ default 15-sleeve catalog
def _build_default_catalog() -> Dict[str, SleeveSpec]:
    """Construct the canonical 15-sleeve APEX catalog with honest non-live defaults."""
    specs: Tuple[SleeveSpec, ...] = (
        SleeveSpec(
            sleeve_id="core_carry",
            display_name="Core Funding Carry",
            category="carry",
            state=SleeveState.LIVE_READY_PENDING_OWNER_SIGNOFF,
            default_budget=0.30,
            primary_venue="hyperliquid",
            venues=("hyperliquid",),
            rebalance_cadence="daily_utc",
            preferred_order_type="IOC_LIMIT",
            regime_multipliers={
                "CALM_CARRY": 1.00,
                "TRENDING_BREAKOUT": 0.75,
                "VOL_SHOCK_CASCADE": 0.35,
                "DISLOCATION_DEPEG": 0.50,
                "RISK_OFF_DEFENSIVE": 0.25,
            },
            source_module="apex/fund/hl_shadow.py",
            description="Hyperliquid funding-rate carry anchored by causal Binance funding signals and pilot risk controls.",
        ),
        SleeveSpec(
            sleeve_id="xs_ml_momentum",
            display_name="Cross-Sectional ML Momentum",
            category="momentum",
            state=SleeveState.PAPER_SHADOW,
            default_budget=0.15,
            primary_venue="hyperliquid",
            venues=("hyperliquid", "binance"),
            rebalance_cadence="daily_utc",
            preferred_order_type="IOC_LIMIT",
            regime_multipliers={
                "CALM_CARRY": 0.85,
                "TRENDING_BREAKOUT": 1.25,
                "VOL_SHOCK_CASCADE": 0.50,
                "DISLOCATION_DEPEG": 0.60,
                "RISK_OFF_DEFENSIVE": 0.30,
            },
            source_module="apex/strategies/low_turnover_blend.py",
            description="Low-turnover cross-sectional ML and residual momentum blend with strict causal embargo.",
        ),
        SleeveSpec(
            sleeve_id="intafaced_house_mm",
            display_name="Intafaced House Market Maker",
            category="market_making",
            state=SleeveState.PAPER_SHADOW,
            default_budget=0.12,
            primary_venue="intafaced",
            venues=("intafaced", "hyperliquid"),
            rebalance_cadence="continuous",
            preferred_order_type="POST_ONLY_ALO",
            regime_multipliers={
                "CALM_CARRY": 1.00,
                "TRENDING_BREAKOUT": 0.70,
                "VOL_SHOCK_CASCADE": 0.25,
                "DISLOCATION_DEPEG": 0.40,
                "RISK_OFF_DEFENSIVE": 0.20,
            },
            source_module="apex/desk/intafaced_adapter.py",
            description="Avellaneda-Stoikov house market-making and inventory-skew engine on Intafaced Exchange.",
        ),
        SleeveSpec(
            sleeve_id="cross_venue_funding_arb",
            display_name="Cross-Venue Funding Arbitrage",
            category="cross_venue_arb",
            state=SleeveState.PAPER_SHADOW,
            default_budget=0.12,
            primary_venue="hyperliquid",
            venues=("hyperliquid", "binance", "okx", "bybit", "deribit"),
            rebalance_cadence="hourly",
            preferred_order_type="IOC_LIMIT",
            regime_multipliers={
                "CALM_CARRY": 1.00,
                "TRENDING_BREAKOUT": 1.00,
                "VOL_SHOCK_CASCADE": 0.75,
                "DISLOCATION_DEPEG": 1.15,
                "RISK_OFF_DEFENSIVE": 0.50,
            },
            source_module="apex/strategies/cross_venue_arb.py",
            description="Delta-neutral cross-venue funding-rate spread capture with venue-clock annualisation and ADL gating.",
        ),
        SleeveSpec(
            sleeve_id="flashloan_atomic_arb",
            display_name="Flashloan Atomic Arbitrage",
            category="atomic_mev",
            state=SleeveState.SIM_ONLY,
            default_budget=0.04,
            primary_venue="ethereum",
            venues=("ethereum", "arbitrum", "base"),
            rebalance_cadence="atomic_block",
            preferred_order_type="ATOMIC_BUNDLE",
            regime_multipliers={
                "CALM_CARRY": 0.50,
                "TRENDING_BREAKOUT": 0.75,
                "VOL_SHOCK_CASCADE": 1.25,
                "DISLOCATION_DEPEG": 1.50,
                "RISK_OFF_DEFENSIVE": 0.25,
            },
            source_module="apex/strategies/flashloan_arb.py",
            description="Offline zero-fee flashloan (Morpho/Balancer V3/UniV4) atomic dislocation simulator.",
        ),
        SleeveSpec(
            sleeve_id="hyperevm_hypercore_arb",
            display_name="HyperEVM <-> HyperCore Arbitrage",
            category="cross_domain_arb",
            state=SleeveState.SIM_ONLY,
            default_budget=0.06,
            primary_venue="hyperevm",
            venues=("hyperevm", "hyperliquid"),
            rebalance_cadence="atomic_block",
            preferred_order_type="IOC_LIMIT",
            regime_multipliers={
                "CALM_CARRY": 0.85,
                "TRENDING_BREAKOUT": 1.00,
                "VOL_SHOCK_CASCADE": 1.15,
                "DISLOCATION_DEPEG": 1.35,
                "RISK_OFF_DEFENSIVE": 0.30,
            },
            source_module="apex/strategies/hyperevm_arb.py",
            description="Cross-domain HyperEVM precompile / CoreWriter vs HyperCore CLOB arbitrage simulator.",
        ),
        SleeveSpec(
            sleeve_id="solana_jito_arb",
            display_name="Solana Jito Atomic Bundle Arb",
            category="atomic_mev",
            state=SleeveState.SIM_ONLY,
            default_budget=0.04,
            primary_venue="solana",
            venues=("solana",),
            rebalance_cadence="atomic_block",
            preferred_order_type="ATOMIC_BUNDLE",
            regime_multipliers={
                "CALM_CARRY": 0.60,
                "TRENDING_BREAKOUT": 0.90,
                "VOL_SHOCK_CASCADE": 1.20,
                "DISLOCATION_DEPEG": 1.40,
                "RISK_OFF_DEFENSIVE": 0.20,
            },
            source_module="docs/pending/FLASHLOAN_MEV_INTELLIGENCE_2026.md",
            description="Offline Solana Jito 5-tx atomic bundle + zero-fee Marginfi/Kamino flashloan simulator.",
        ),
        SleeveSpec(
            sleeve_id="liquidation_cascade",
            display_name="Liquidation Cascade Exhaustion",
            category="microstructure",
            state=SleeveState.SIM_ONLY,
            default_budget=0.05,
            primary_venue="hyperliquid",
            venues=("hyperliquid", "binance", "bybit"),
            rebalance_cadence="event_driven",
            preferred_order_type="IOC_LIMIT",
            regime_multipliers={
                "CALM_CARRY": 0.35,
                "TRENDING_BREAKOUT": 0.60,
                "VOL_SHOCK_CASCADE": 1.35,
                "DISLOCATION_DEPEG": 1.20,
                "RISK_OFF_DEFENSIVE": 0.25,
            },
            source_module="docs/pending/SMART_STRATEGY_STACK_SPEC.md",
            description="Offline post-liquidation forced-flow exhaustion and order-book refill mean-reversion engine.",
        ),
        SleeveSpec(
            sleeve_id="vol_dispersion_rv",
            display_name="Volatility Dispersion & Tail RV",
            category="volatility_rv",
            state=SleeveState.PAPER_SHADOW,
            default_budget=0.08,
            primary_venue="deribit",
            venues=("deribit", "hyperliquid"),
            rebalance_cadence="daily_utc",
            preferred_order_type="IOC_LIMIT",
            regime_multipliers={
                "CALM_CARRY": 0.90,
                "TRENDING_BREAKOUT": 1.00,
                "VOL_SHOCK_CASCADE": 1.25,
                "DISLOCATION_DEPEG": 1.10,
                "RISK_OFF_DEFENSIVE": 0.70,
            },
            source_module="apex/strategies/vol_tail_overlay.py",
            description="Cross-asset implied vs realized volatility dispersion and convex tail-overlay relative value.",
        ),
        SleeveSpec(
            sleeve_id="microstructure_ofi_vpin",
            display_name="Microstructure OFI / VPIN Maker",
            category="microstructure",
            state=SleeveState.PAPER_SHADOW,
            default_budget=0.08,
            primary_venue="hyperliquid",
            venues=("hyperliquid", "intafaced", "binance"),
            rebalance_cadence="hourly",
            preferred_order_type="POST_ONLY_ALO",
            regime_multipliers={
                "CALM_CARRY": 1.00,
                "TRENDING_BREAKOUT": 0.85,
                "VOL_SHOCK_CASCADE": 0.40,
                "DISLOCATION_DEPEG": 0.60,
                "RISK_OFF_DEFENSIVE": 0.25,
            },
            source_module="apex/strategies/carry_maker_bounded.py",
            description="Order-flow imbalance (OFI) alpha with VPIN toxicity gating and bounded passive execution.",
        ),
        SleeveSpec(
            sleeve_id="stat_arb_pca",
            display_name="Causal Rolling PCA Stat-Arb",
            category="stat_arb",
            state=SleeveState.PAPER_SHADOW,
            default_budget=0.10,
            primary_venue="hyperliquid",
            venues=("hyperliquid", "binance"),
            rebalance_cadence="daily_utc",
            preferred_order_type="IOC_LIMIT",
            regime_multipliers={
                "CALM_CARRY": 1.00,
                "TRENDING_BREAKOUT": 0.75,
                "VOL_SHOCK_CASCADE": 0.45,
                "DISLOCATION_DEPEG": 0.85,
                "RISK_OFF_DEFENSIVE": 0.40,
            },
            source_module="apex/fund/statarb_shadow.py",
            description="Orthogonal causal PCA residual mean-reversion across liquid perpetual clusters.",
        ),
        SleeveSpec(
            sleeve_id="basis_term_structure",
            display_name="Spot-Perp & Term Basis Capture",
            category="basis",
            state=SleeveState.PAPER_SHADOW,
            default_budget=0.08,
            primary_venue="hyperliquid",
            venues=("hyperliquid", "binance", "deribit"),
            rebalance_cadence="hourly",
            preferred_order_type="IOC_LIMIT",
            regime_multipliers={
                "CALM_CARRY": 1.00,
                "TRENDING_BREAKOUT": 0.90,
                "VOL_SHOCK_CASCADE": 0.65,
                "DISLOCATION_DEPEG": 1.20,
                "RISK_OFF_DEFENSIVE": 0.50,
            },
            source_module="apex/strategies/spot_perp_basis.py",
            description="Canonical spot-perp and calendar basis curve capture with depeg and margin guards.",
        ),
        SleeveSpec(
            sleeve_id="defi_liquidation_oev",
            display_name="DeFi Liquidation & OEV Backrun",
            category="atomic_mev",
            state=SleeveState.SIM_ONLY,
            default_budget=0.04,
            primary_venue="ethereum",
            venues=("ethereum", "arbitrum", "hyperevm"),
            rebalance_cadence="atomic_block",
            preferred_order_type="ATOMIC_BUNDLE",
            regime_multipliers={
                "CALM_CARRY": 0.40,
                "TRENDING_BREAKOUT": 0.70,
                "VOL_SHOCK_CASCADE": 1.40,
                "DISLOCATION_DEPEG": 1.40,
                "RISK_OFF_DEFENSIVE": 0.30,
            },
            source_module="docs/pending/SMART_STRATEGY_STACK_SPEC.md",
            description="Offline lending-protocol liquidation and Oracle Extractable Value (OEV) auction simulator.",
        ),
        SleeveSpec(
            sleeve_id="peg_yield_arb",
            display_name="Stablecoin & LST Peg-Yield Arb",
            category="peg_yield",
            state=SleeveState.SIM_ONLY,
            default_budget=0.05,
            primary_venue="ethereum",
            venues=("ethereum", "hyperevm", "solana"),
            rebalance_cadence="event_driven",
            preferred_order_type="IOC_LIMIT",
            regime_multipliers={
                "CALM_CARRY": 0.70,
                "TRENDING_BREAKOUT": 0.70,
                "VOL_SHOCK_CASCADE": 0.80,
                "DISLOCATION_DEPEG": 1.50,
                "RISK_OFF_DEFENSIVE": 0.40,
            },
            source_module="docs/pending/SMART_STRATEGY_STACK_SPEC.md",
            description="Offline stablecoin/LST peg-reversion and yield-bearing collateral dislocation simulator.",
        ),
        SleeveSpec(
            sleeve_id="event_structural_alpha",
            display_name="Event & Structural Flow Alpha",
            category="event_structural",
            state=SleeveState.PAPER_SHADOW,
            default_budget=0.09,
            primary_venue="hyperliquid",
            venues=("hyperliquid",),
            rebalance_cadence="daily_utc",
            preferred_order_type="IOC_LIMIT",
            regime_multipliers={
                "CALM_CARRY": 1.00,
                "TRENDING_BREAKOUT": 0.90,
                "VOL_SHOCK_CASCADE": 0.55,
                "DISLOCATION_DEPEG": 0.80,
                "RISK_OFF_DEFENSIVE": 0.35,
            },
            source_module="apex/strategies/index_rebalance_xyz.py",
            description="Token unlocks, HIP-3 index rebalances, and delisting unwind structural alpha sleeve.",
        ),
    )
    catalog = {spec.sleeve_id: spec for spec in specs}
    assert len(catalog) == 15, f"expected 15 sleeves, got {len(catalog)}"
    assert all(spec.state != SleeveState.LIVE_AUTHORIZED for spec in catalog.values())
    return catalog


DEFAULT_APEX_STACK_CATALOG: Dict[str, SleeveSpec] = _build_default_catalog()


# ------------------------------------------------------------------------------------------------ central-book netter
class CentralBookNetter:
    """Pure, deterministic cross-sleeve netting and post-netting portfolio risk governor."""

    @staticmethod
    def _parse_current_positions(
        current_positions: Optional[Mapping[Any, float]],
        current_positions_by_venue: Optional[Mapping[str, Mapping[str, float]]],
        current_book_by_venue: Optional[Mapping[str, Mapping[str, float]]],
        known_target_symbols: Iterable[str],
    ) -> Tuple[Dict[str, float], Dict[str, Dict[str, float]], Dict[str, float]]:
        """Parse symbol-only and venue-aware current holdings into canonical maps.

        Returns:
            cur_pos: net weight per symbol across all venues.
            cur_pos_by_venue: symbol -> {venue: weight} for venue-tagged holdings.
            symbol_only_held: symbol -> weight for symbol-only holdings without a venue tag.
        """
        if current_positions_by_venue is not None and current_book_by_venue is not None:
            raise ValueError("pass only one of current_positions_by_venue or current_book_by_venue")
        venue_book_input = (
            current_positions_by_venue
            if current_positions_by_venue is not None
            else current_book_by_venue
        )
        if venue_book_input is not None and current_positions:
            raise ValueError(
                "pass either current_positions or current_positions_by_venue/current_book_by_venue, not both"
            )

        cur_pos: Dict[str, float] = {}
        cur_pos_by_venue: Dict[str, Dict[str, float]] = {}
        symbol_only_held: Dict[str, float] = {}
        known_syms = set(known_target_symbols)

        if venue_book_input is not None:
            for venue_raw, sym_map in venue_book_input.items():
                venue = str(venue_raw).strip()
                if not venue:
                    raise ValueError("holding venue key must be a non-empty string")
                for sym_raw, w in (sym_map or {}).items():
                    sym = str(sym_raw).strip()
                    if not sym:
                        raise ValueError(f"empty symbol in holdings for venue {venue!r}")
                    fw = float(w)
                    if not math.isfinite(fw):
                        raise ValueError(f"non-finite current position for ({venue!r}, {sym!r}): {w!r}")
                    cur_pos[sym] = cur_pos.get(sym, 0.0) + fw
                    if abs(fw) > _CLEAN_EPS:
                        v_map = cur_pos_by_venue.setdefault(sym, {})
                        v_map[venue] = v_map.get(venue, 0.0) + fw
            return cur_pos, cur_pos_by_venue, symbol_only_held

        for key, w in (current_positions or {}).items():
            fw = float(w)
            if not math.isfinite(fw):
                raise ValueError(f"non-finite current position for {key!r}: {w!r}")
            if isinstance(key, tuple):
                if len(key) != 2:
                    raise ValueError(f"venue-qualified position key must be (venue, symbol), got {key!r}")
                venue = str(key[0]).strip()
                sym = str(key[1]).strip()
                if not venue or not sym:
                    raise ValueError(f"venue and symbol must be non-empty in position key {key!r}")
                cur_pos[sym] = cur_pos.get(sym, 0.0) + fw
                if abs(fw) > _CLEAN_EPS:
                    v_map = cur_pos_by_venue.setdefault(sym, {})
                    v_map[venue] = v_map.get(venue, 0.0) + fw
                continue

            key_str = str(key)
            parsed_venue_sym = False
            if ":" in key_str and key_str not in known_syms:
                prefix, rest = key_str.split(":", 1)
                prefix_s = prefix.strip()
                rest_s = rest.strip()
                # Preserve HIP-3 deployer-prefixed symbols (e.g. "xyz:NVDA") as plain symbols.
                if prefix_s and rest_s and prefix_s.lower() != "xyz":
                    cur_pos[rest_s] = cur_pos.get(rest_s, 0.0) + fw
                    if abs(fw) > _CLEAN_EPS:
                        v_map = cur_pos_by_venue.setdefault(rest_s, {})
                        v_map[prefix_s] = v_map.get(prefix_s, 0.0) + fw
                    parsed_venue_sym = True
            if not parsed_venue_sym:
                cur_pos[key_str] = cur_pos.get(key_str, 0.0) + fw
                if abs(fw) > _CLEAN_EPS:
                    symbol_only_held[key_str] = symbol_only_held.get(key_str, 0.0) + fw

        overlap = sorted(set(cur_pos_by_venue.keys()) & set(symbol_only_held.keys()))
        if overlap:
            raise ValueError(
                f"ambiguous current_positions: symbol(s) {overlap!r} have both venue-qualified and symbol-only entries"
            )

        return cur_pos, cur_pos_by_venue, symbol_only_held

    @staticmethod
    def _dominant_holding_venue(held_by_venue: Mapping[str, float]) -> Optional[str]:
        non_zero = [(v, w) for v, w in held_by_venue.items() if abs(w) > _CLEAN_EPS]
        if not non_zero:
            return None
        non_zero.sort(key=lambda kv: (-abs(kv[1]), kv[0]))
        return non_zero[0][0]

    @classmethod
    def _resolve_coin_venues(
        cls,
        symbols: Sequence[str],
        sleeve_contributions: Mapping[str, Mapping[str, float]],
        venue_routing: Optional[Mapping[str, str]],
        sleeve_venues: Optional[Mapping[str, str]],
        cur_pos_by_venue: Optional[Mapping[str, Mapping[str, float]]] = None,
        prefer_holding_venue: bool = False,
    ) -> Dict[str, str]:
        routing = dict(venue_routing or {})
        sv = dict(sleeve_venues or {})
        held_v = cur_pos_by_venue or {}
        out: Dict[str, str] = {}
        for sym in symbols:
            if sym in routing and str(routing[sym]).strip():
                out[sym] = str(routing[sym]).strip()
                continue
            dom_held = cls._dominant_holding_venue(held_v.get(sym, {}))
            if prefer_holding_venue and dom_held is not None:
                out[sym] = dom_held
                continue
            contribs = sleeve_contributions.get(sym, {})
            if contribs:
                # Deterministic dominant sleeve by largest |weight|, tie-break by sleeve_id
                dominant = sorted(contribs.items(), key=lambda kv: (-abs(kv[1]), kv[0]))[0][0]
                sv_venue = str(sv.get(dominant, "")).strip()
                if sv_venue:
                    out[sym] = sv_venue
                elif dom_held is not None:
                    out[sym] = dom_held
                else:
                    out[sym] = "hyperliquid"
            elif dom_held is not None:
                out[sym] = dom_held
            else:
                out[sym] = "hyperliquid"
        return out

    @staticmethod
    def _resolve_holding_venue(
        sym: str,
        contribs: Mapping[str, float],
        venue_routing: Optional[Mapping[str, str]],
        sleeve_venues: Optional[Mapping[str, str]],
    ) -> Tuple[str, bool]:
        """Resolve venue for closing/reducing a symbol-only holding without blind defaults."""
        if venue_routing and sym in venue_routing and str(venue_routing[sym]).strip():
            return str(venue_routing[sym]).strip(), True
        if contribs and sleeve_venues:
            dominant = sorted(contribs.items(), key=lambda kv: (-abs(kv[1]), kv[0]))[0][0]
            sv_venue = str(sleeve_venues.get(dominant, "")).strip()
            if sv_venue:
                return sv_venue, True
        return UNRESOLVED_VENUE, False

    @staticmethod
    def _resolve_coin_order_type(
        sym: str,
        contribs: Mapping[str, float],
        sleeve_order_types: Optional[Mapping[str, str]],
        flatten_active: bool,
    ) -> str:
        if flatten_active:
            return "IOC_LIMIT"
        if not contribs or not sleeve_order_types:
            return "IOC_LIMIT"
        types = {str(sleeve_order_types.get(sid, "IOC_LIMIT")) for sid in contribs}
        if types == {"POST_ONLY_ALO"}:
            return "POST_ONLY_ALO"
        if len(types) == 1:
            return next(iter(types))
        return "IOC_LIMIT"

    @staticmethod
    def _compute_venue_gross(weights: Mapping[str, float], coin_venues: Mapping[str, str]) -> Dict[str, float]:
        vg: Dict[str, float] = {}
        for sym, w in weights.items():
            aw = abs(w)
            if aw <= _EPS:
                continue
            v = coin_venues.get(sym, "hyperliquid")
            vg[v] = vg.get(v, 0.0) + aw
        return vg

    @classmethod
    def _apply_risk_governor(
        cls,
        raw_netted: Mapping[str, float],
        current_pos: Mapping[str, float],
        coin_venues: Mapping[str, str],
        limits: StackRiskLimits,
    ) -> Tuple[Dict[str, float], float, List[Dict[str, Any]]]:
        """Apply drawdown scaling, HALT reduction-only bounds, and simultaneous contractive risk caps."""
        risk_clips: List[Dict[str, Any]] = []
        all_symbols = sorted(set(raw_netted.keys()) | set(current_pos.keys()))
        dd_scale = drawdown_scale_for(limits.drawdown_pct, limits.dd_hard_stop)
        effective_max_gross = limits.max_gross * dd_scale

        # 1. Immediate FLATTEN or drawdown hard stop overrides everything -> 0.0 across all coins.
        if limits.flatten_active or dd_scale <= 0.0:
            reason = "flatten_active" if limits.flatten_active else "drawdown_hard_stop_flatten"
            risk_clips.append(
                {
                    "rule": reason,
                    "drawdown_pct": _clean_float(limits.drawdown_pct, 6),
                    "dd_hard_stop": _clean_float(limits.dd_hard_stop, 4),
                    "drawdown_scale": 0.0 if dd_scale <= 0.0 else _clean_float(dd_scale, 6),
                    "affected_symbols": len(all_symbols),
                }
            )
            return {sym: 0.0 for sym in all_symbols}, dd_scale, risk_clips

        # Working target map
        targets: Dict[str, float] = {sym: float(raw_netted.get(sym, 0.0)) for sym in all_symbols}

        # 2. Smooth drawdown ladder scaling
        if dd_scale < 1.0 - _EPS:
            pre_gross = sum(abs(v) for v in targets.values())
            for sym in all_symbols:
                targets[sym] *= dd_scale
            risk_clips.append(
                {
                    "rule": "drawdown_ladder",
                    "drawdown_pct": _clean_float(limits.drawdown_pct, 6),
                    "scale": _clean_float(dd_scale, 6),
                    "effective_max_gross": _clean_float(effective_max_gross, 6),
                    "pre_gross": _clean_float(pre_gross, 6),
                    "post_gross": _clean_float(pre_gross * dd_scale, 6),
                }
            )

        # 3. Immediate HALT reduction-only box applied BEFORE contractive cap projections so that
        #    every subsequent cap projection (max_coin, max_venue_share, max_net, max_gross)
        #    operates strictly inside the reduction-only feasible region [min(0, cur), max(0, cur)]
        #    and cannot leave post-HALT cap breaches or open/increase any position.
        if limits.halt_active:
            blocked_symbols: List[str] = []
            for sym in all_symbols:
                cur = float(current_pos.get(sym, 0.0))
                desired = targets[sym]
                lo, hi = min(0.0, cur), max(0.0, cur)
                halted_target = max(lo, min(hi, desired))
                if abs(halted_target - desired) > _EPS:
                    blocked_symbols.append(sym)
                targets[sym] = halted_target
            risk_clips.append(
                {
                    "rule": "halt_active_reductions_only",
                    "blocked_symbols": blocked_symbols,
                }
            )

        # 4. Alternating contractive projections (max_coin, max_venue_share, max_net, max_gross).
        # Every projection only shrinks |w| toward 0 and preserves sign, so it stays strictly inside
        # [min(0, cur), max(0, cur)] under HALT and converges to satisfy all caps simultaneously.
        advisory_logged = False
        for _ in range(_MAX_PROJ_ITERS):
            changed = False

            # 4a. Per-coin hard cap
            for sym in all_symbols:
                w = targets[sym]
                if abs(w) > limits.max_coin + _EPS:
                    clipped = math.copysign(limits.max_coin, w)
                    risk_clips.append(
                        {
                            "rule": "max_coin",
                            "symbol": sym,
                            "before": _clean_float(w, 6),
                            "after": _clean_float(clipped, 6),
                            "cap": _clean_float(limits.max_coin, 6),
                        }
                    )
                    targets[sym] = clipped
                    changed = True

            # 4b. Venue concentration cap
            vg = cls._compute_venue_gross(targets, coin_venues)
            total_g = sum(vg.values())
            n_venues = len(vg)
            if n_venues > 1 and total_g > _EPS:
                if n_venues * limits.max_venue_share >= 1.0 - _EPS:
                    for venue in sorted(vg.keys()):
                        g_v = vg[venue]
                        share = g_v / total_g
                        if share > limits.max_venue_share + 1e-9:
                            g_other = total_g - g_v
                            max_v_gross = (limits.max_venue_share / (1.0 - limits.max_venue_share)) * g_other
                            scale = max(0.0, min(1.0, max_v_gross / g_v)) if g_v > _EPS else 1.0
                            if scale < 1.0 - _EPS:
                                for sym in all_symbols:
                                    if coin_venues.get(sym) == venue:
                                        targets[sym] *= scale
                                risk_clips.append(
                                    {
                                        "rule": "max_venue_share",
                                        "venue": venue,
                                        "share_before": _clean_float(share, 6),
                                        "cap": _clean_float(limits.max_venue_share, 6),
                                        "scale": _clean_float(scale, 6),
                                    }
                                )
                                vg = cls._compute_venue_gross(targets, coin_venues)
                                total_g = sum(vg.values())
                                changed = True
                else:
                    # Fewer venues than ceil(1 / max_venue_share): enforce absolute venue cap alpha * effective_max_gross
                    abs_v_cap = limits.max_venue_share * effective_max_gross
                    for venue in sorted(vg.keys()):
                        g_v = vg[venue]
                        if g_v > abs_v_cap + _EPS:
                            scale = abs_v_cap / g_v
                            for sym in all_symbols:
                                if coin_venues.get(sym) == venue:
                                    targets[sym] *= scale
                            risk_clips.append(
                                {
                                    "rule": "max_venue_gross_cap",
                                    "venue": venue,
                                    "gross_before": _clean_float(g_v, 6),
                                    "gross_after": _clean_float(abs_v_cap, 6),
                                    "cap_share": _clean_float(limits.max_venue_share, 6),
                                }
                            )
                            changed = True
                    if not advisory_logged:
                        risk_clips.append(
                            {
                                "rule": "venue_concentration_advisory",
                                "active_venues": n_venues,
                                "min_venues_for_share_cap": int(math.ceil(1.0 / limits.max_venue_share)),
                                "max_venue_share": _clean_float(limits.max_venue_share, 4),
                            }
                        )
                        advisory_logged = True

            # 4c. Net directional delta cap (shrink dominant side ONLY; never scale up the minor side)
            long_sum = sum(w for w in targets.values() if w > 0.0)
            short_sum = sum(-w for w in targets.values() if w < 0.0)
            net_val = long_sum - short_sum
            if net_val > limits.max_net + _EPS and long_sum > _EPS:
                target_long = short_sum + limits.max_net
                k_long = max(0.0, min(1.0, target_long / long_sum))
                for sym in all_symbols:
                    if targets[sym] > 0.0:
                        targets[sym] *= k_long
                risk_clips.append(
                    {
                        "rule": "max_net",
                        "side_scaled": "long",
                        "net_before": _clean_float(net_val, 6),
                        "net_after": _clean_float(limits.max_net, 6),
                        "scale": _clean_float(k_long, 6),
                    }
                )
                changed = True
            elif net_val < -limits.max_net - _EPS and short_sum > _EPS:
                target_short = long_sum + limits.max_net
                k_short = max(0.0, min(1.0, target_short / short_sum))
                for sym in all_symbols:
                    if targets[sym] < 0.0:
                        targets[sym] *= k_short
                risk_clips.append(
                    {
                        "rule": "max_net",
                        "side_scaled": "short",
                        "net_before": _clean_float(net_val, 6),
                        "net_after": _clean_float(-limits.max_net, 6),
                        "scale": _clean_float(k_short, 6),
                    }
                )
                changed = True

            # 4d. Portfolio gross exposure cap (uniform shrink preserves max_coin, max_net, venue shares)
            gross_now = sum(abs(w) for w in targets.values())
            if gross_now > effective_max_gross + _EPS and gross_now > _EPS:
                k_gross = effective_max_gross / gross_now
                for sym in all_symbols:
                    targets[sym] *= k_gross
                risk_clips.append(
                    {
                        "rule": "max_gross",
                        "gross_before": _clean_float(gross_now, 6),
                        "gross_after": _clean_float(effective_max_gross, 6),
                        "scale": _clean_float(k_gross, 6),
                    }
                )
                changed = True

            if not changed:
                break

        if limits.halt_active:
            # Numerical safeguard: ensure floating rounding never exceeds reduction-only bounds.
            for sym in all_symbols:
                cur = float(current_pos.get(sym, 0.0))
                lo, hi = min(0.0, cur), max(0.0, cur)
                targets[sym] = max(lo, min(hi, targets[sym]))

        cleaned = {sym: _clean_float(targets[sym]) for sym in all_symbols}
        return cleaned, dd_scale, risk_clips

    @classmethod
    def _build_tickets(
        cls,
        target_book: Mapping[str, float],
        current_pos: Mapping[str, float],
        coin_venues: Mapping[str, str],
        sleeve_contributions: Mapping[str, Mapping[str, float]],
        sleeve_order_types: Optional[Mapping[str, str]],
        coin_execution_modes: Mapping[str, str],
        limits: StackRiskLimits,
        cycle_id: str,
        default_execution_mode: str,
        *,
        cur_pos_by_venue: Optional[Mapping[str, Mapping[str, float]]] = None,
        symbol_only_held: Optional[Mapping[str, float]] = None,
        venue_routing: Optional[Mapping[str, str]] = None,
        sleeve_venues: Optional[Mapping[str, str]] = None,
        effective_flatten: bool = False,
    ) -> Tuple[
        Tuple[ExecutionTicket, ...],
        Tuple[Dict[str, Any], ...],
        Tuple[Dict[str, Any], ...],
        Tuple[Dict[str, Any], ...],
    ]:
        """Generate reduction-first venue-agnostic execution tickets with sign-flip dependency gating."""
        tickets: List[ExecutionTicket] = []
        skipped: List[Dict[str, Any]] = []
        ticket_clips: List[Dict[str, Any]] = []
        venue_blockers: List[Dict[str, Any]] = []
        eq = limits.equity_usd
        eff_flatten = bool(limits.flatten_active or effective_flatten)
        held_by_venue_map = cur_pos_by_venue or {}
        sym_only_map = symbol_only_held or {}
        all_symbols = sorted(
            set(target_book.keys())
            | set(current_pos.keys())
            | set(held_by_venue_map.keys())
            | set(sym_only_map.keys())
        )

        def _emit_leg(
            *,
            sym: str,
            venue: str,
            leg_tag: str,
            leg_cur_w: float,
            leg_tgt_w: float,
            delta_usd: float,
            reduce_only: bool,
            base_order_type: str,
            exec_mode: str,
            sources: Tuple[str, ...],
            requires_venue_resolution: bool = False,
            deferred_until_close_confirmed: bool = False,
            depends_on_ticket_ids: Tuple[str, ...] = (),
        ) -> Optional[ExecutionTicket]:
            abs_usd = abs(delta_usd)
            if abs_usd <= _CLEAN_EPS:
                return None
            is_full_close = reduce_only and abs(leg_tgt_w) <= _CLEAN_EPS
            # HL_EDGE 67: full reduce-only closes are taken below the $10 minimum; openings/partials are skipped.
            if abs_usd < limits.min_order_usd and not is_full_close:
                skipped.append(
                    {
                        "symbol": sym,
                        "venue": venue,
                        "delta_usd": _clean_float(delta_usd, 4),
                        "reduce_only": bool(reduce_only),
                        "reason": "below_min_order_usd",
                        "min_order_usd": _clean_float(limits.min_order_usd, 2),
                    }
                )
                return None
            side = "buy" if delta_usd > 0.0 else "sell"
            cloid_seed = _deterministic_cloid_seed(cycle_id, venue, sym, leg_tag)
            order_type = "IOC_LIMIT" if (reduce_only and eff_flatten) else base_order_type
            status = "READY"
            if requires_venue_resolution:
                status = "BLOCKED_UNRESOLVED_VENUE"
            elif deferred_until_close_confirmed:
                status = "DEFERRED_PENDING_CLOSE"
            actionable_now = (not requires_venue_resolution) and (not deferred_until_close_confirmed)

            ticket = ExecutionTicket(
                symbol=sym,
                venue=venue,
                side=side,
                delta_usd=delta_usd,
                order_type=order_type,
                reduce_only=reduce_only,
                execution_mode=exec_mode,
                source_sleeves=sources,
                current_weight=leg_cur_w,
                target_weight=leg_tgt_w,
                client_order_id_seed=cloid_seed,
                ticket_id=cloid_seed,
                status=status,
                actionable_now=actionable_now,
                deferred_until_close_confirmed=deferred_until_close_confirmed,
                depends_on_ticket_id=depends_on_ticket_ids[0] if depends_on_ticket_ids else None,
                depends_on_ticket_ids=depends_on_ticket_ids,
                requires_venue_resolution=requires_venue_resolution,
            )
            tickets.append(ticket)

            if requires_venue_resolution:
                blocker = {
                    "rule": "unresolved_holding_venue",
                    "symbol": sym,
                    "venue": venue,
                    "ticket_id": ticket.ticket_id,
                    "delta_usd": _clean_float(delta_usd, 2),
                    "reason": "symbol_only_holding_without_known_venue",
                }
                venue_blockers.append(blocker)
                ticket_clips.append(dict(blocker))

            if deferred_until_close_confirmed:
                ticket_clips.append(
                    {
                        "rule": "sign_flip_open_deferred",
                        "symbol": sym,
                        "venue": venue,
                        "ticket_id": ticket.ticket_id,
                        "depends_on_ticket_id": ticket.depends_on_ticket_id,
                        "depends_on_ticket_ids": list(ticket.depends_on_ticket_ids),
                        "delta_usd": _clean_float(delta_usd, 2),
                    }
                )
            return ticket

        for sym in all_symbols:
            tgt_w = _clean_float(target_book.get(sym, 0.0))
            contribs = sleeve_contributions.get(sym, {})
            sources = tuple(sorted(contribs.keys()))
            exec_mode = coin_execution_modes.get(sym, default_execution_mode)
            base_order_type = cls._resolve_coin_order_type(
                sym, contribs, sleeve_order_types, flatten_active=eff_flatten
            )
            target_venue = coin_venues.get(sym, "hyperliquid")

            held_venues_raw = held_by_venue_map.get(sym, {})
            held_venues = {v: _clean_float(w) for v, w in held_venues_raw.items() if abs(w) > _CLEAN_EPS}
            sym_only_w = _clean_float(sym_only_map.get(sym, 0.0))

            # Venue-aware path when exact per-venue holdings are supplied (W2-12)
            if held_venues and abs(sym_only_w) <= _CLEAN_EPS:
                if eff_flatten or abs(tgt_w) <= _CLEAN_EPS:
                    for v in sorted(held_venues.keys()):
                        w_v = held_venues[v]
                        _emit_leg(
                            sym=sym,
                            venue=v,
                            leg_tag="close",
                            leg_cur_w=w_v,
                            leg_tgt_w=0.0,
                            delta_usd=-w_v * eq,
                            reduce_only=True,
                            base_order_type=base_order_type,
                            exec_mode=exec_mode,
                            sources=sources,
                            requires_venue_resolution=False,
                        )
                    continue

                if len(held_venues) == 1:
                    v_held, w_held = next(iter(held_venues.items()))
                    if w_held * tgt_w < 0.0:
                        close_t = _emit_leg(
                            sym=sym,
                            venue=v_held,
                            leg_tag="close",
                            leg_cur_w=w_held,
                            leg_tgt_w=0.0,
                            delta_usd=-w_held * eq,
                            reduce_only=True,
                            base_order_type=base_order_type,
                            exec_mode=exec_mode,
                            sources=sources,
                            requires_venue_resolution=False,
                        )
                        dep_ids = (close_t.ticket_id,) if close_t is not None else ()
                        _emit_leg(
                            sym=sym,
                            venue=target_venue,
                            leg_tag="open",
                            leg_cur_w=0.0,
                            leg_tgt_w=tgt_w,
                            delta_usd=tgt_w * eq,
                            reduce_only=False,
                            base_order_type=base_order_type,
                            exec_mode=exec_mode,
                            sources=sources,
                            deferred_until_close_confirmed=bool(dep_ids),
                            depends_on_ticket_ids=dep_ids,
                        )
                    elif abs(tgt_w) < abs(w_held) - _CLEAN_EPS:
                        _emit_leg(
                            sym=sym,
                            venue=v_held,
                            leg_tag="reduce",
                            leg_cur_w=w_held,
                            leg_tgt_w=tgt_w,
                            delta_usd=(tgt_w - w_held) * eq,
                            reduce_only=True,
                            base_order_type=base_order_type,
                            exec_mode=exec_mode,
                            sources=sources,
                            requires_venue_resolution=False,
                        )
                    elif abs(tgt_w) > abs(w_held) + _CLEAN_EPS:
                        same_v = target_venue == v_held
                        _emit_leg(
                            sym=sym,
                            venue=target_venue,
                            leg_tag="open",
                            leg_cur_w=w_held if same_v else 0.0,
                            leg_tgt_w=tgt_w if same_v else (tgt_w - w_held),
                            delta_usd=(tgt_w - w_held) * eq,
                            reduce_only=False,
                            base_order_type=base_order_type,
                            exec_mode=exec_mode,
                            sources=sources,
                        )
                    continue

                # Multiple holding venues for the same symbol with non-zero target:
                # 1) Close every opposing venue leg first on its exact holding venue.
                close_ids: List[str] = []
                same_sign_venues: Dict[str, float] = {}
                for v in sorted(held_venues.keys()):
                    w_v = held_venues[v]
                    if w_v * tgt_w < 0.0:
                        close_t = _emit_leg(
                            sym=sym,
                            venue=v,
                            leg_tag="close",
                            leg_cur_w=w_v,
                            leg_tgt_w=0.0,
                            delta_usd=-w_v * eq,
                            reduce_only=True,
                            base_order_type=base_order_type,
                            exec_mode=exec_mode,
                            sources=sources,
                            requires_venue_resolution=False,
                        )
                        if close_t is not None:
                            close_ids.append(close_t.ticket_id)
                    else:
                        same_sign_venues[v] = w_v

                rem_same = sum(same_sign_venues.values())
                if abs(rem_same) > abs(tgt_w) + _CLEAN_EPS:
                    keep_ratio = abs(tgt_w) / abs(rem_same)
                    for v in sorted(same_sign_venues.keys()):
                        w_v = same_sign_venues[v]
                        new_w_v = _clean_float(w_v * keep_ratio)
                        _emit_leg(
                            sym=sym,
                            venue=v,
                            leg_tag="reduce",
                            leg_cur_w=w_v,
                            leg_tgt_w=new_w_v,
                            delta_usd=(new_w_v - w_v) * eq,
                            reduce_only=True,
                            base_order_type=base_order_type,
                            exec_mode=exec_mode,
                            sources=sources,
                            requires_venue_resolution=False,
                        )
                elif abs(rem_same) < abs(tgt_w) - _CLEAN_EPS:
                    open_w = tgt_w - rem_same
                    dep_tuple = tuple(close_ids)
                    _emit_leg(
                        sym=sym,
                        venue=target_venue,
                        leg_tag="open",
                        leg_cur_w=0.0,
                        leg_tgt_w=open_w,
                        delta_usd=open_w * eq,
                        reduce_only=False,
                        base_order_type=base_order_type,
                        exec_mode=exec_mode,
                        sources=sources,
                        deferred_until_close_confirmed=bool(dep_tuple),
                        depends_on_ticket_ids=dep_tuple,
                    )
                continue

            # Symbol-only (or flat) current position path
            cur_w = _clean_float(current_pos.get(sym, 0.0))
            diff_w = tgt_w - cur_w
            if abs(diff_w) <= _CLEAN_EPS:
                continue

            holding_venue, holding_venue_resolved = cls._resolve_holding_venue(
                sym=sym,
                contribs=contribs,
                venue_routing=venue_routing,
                sleeve_venues=sleeve_venues,
            )

            if cur_w * tgt_w < 0.0:
                # Sign flip: (1) reduce-only close to 0.0, then (2) deferred opening leg gated on close confirmation.
                close_t = _emit_leg(
                    sym=sym,
                    venue=holding_venue,
                    leg_tag="close",
                    leg_cur_w=cur_w,
                    leg_tgt_w=0.0,
                    delta_usd=-cur_w * eq,
                    reduce_only=True,
                    base_order_type=base_order_type,
                    exec_mode=exec_mode,
                    sources=sources,
                    requires_venue_resolution=not holding_venue_resolved,
                )
                dep_ids = (close_t.ticket_id,) if close_t is not None else ()
                _emit_leg(
                    sym=sym,
                    venue=target_venue,
                    leg_tag="open",
                    leg_cur_w=0.0,
                    leg_tgt_w=tgt_w,
                    delta_usd=tgt_w * eq,
                    reduce_only=False,
                    base_order_type=base_order_type,
                    exec_mode=exec_mode,
                    sources=sources,
                    deferred_until_close_confirmed=bool(dep_ids),
                    depends_on_ticket_ids=dep_ids,
                )
            else:
                delta_usd = diff_w * eq
                is_reduction = abs(cur_w) > _CLEAN_EPS and abs(tgt_w) < abs(cur_w)
                if is_reduction:
                    _emit_leg(
                        sym=sym,
                        venue=holding_venue,
                        leg_tag="close" if abs(tgt_w) <= _CLEAN_EPS else "reduce",
                        leg_cur_w=cur_w,
                        leg_tgt_w=tgt_w,
                        delta_usd=delta_usd,
                        reduce_only=True,
                        base_order_type=base_order_type,
                        exec_mode=exec_mode,
                        sources=sources,
                        requires_venue_resolution=not holding_venue_resolved,
                    )
                else:
                    _emit_leg(
                        sym=sym,
                        venue=target_venue,
                        leg_tag="open",
                        leg_cur_w=cur_w,
                        leg_tgt_w=tgt_w,
                        delta_usd=delta_usd,
                        reduce_only=False,
                        base_order_type=base_order_type,
                        exec_mode=exec_mode,
                        sources=sources,
                    )

        # Deterministic reduction-first ordering: reduce_only=True ALWAYS first, then largest notional, then symbol.
        tickets.sort(key=lambda t: (0 if t.reduce_only else 1, -abs(t.delta_usd), t.symbol, t.venue, t.side))
        return tuple(tickets), tuple(skipped), tuple(ticket_clips), tuple(venue_blockers)

    @classmethod
    def net_sleeves(
        cls,
        sleeve_targets: Mapping[str, Mapping[str, float]],
        sleeve_budgets: Mapping[str, float],
        current_positions: Optional[Mapping[Any, float]] = None,
        limits: Optional[StackRiskLimits] = None,
        roundtrip_cost_bp: float = DEFAULT_ROUNDTRIP_COST_BP,
        *,
        venue_routing: Optional[Mapping[str, str]] = None,
        sleeve_venues: Optional[Mapping[str, str]] = None,
        sleeve_order_types: Optional[Mapping[str, str]] = None,
        sleeve_states: Optional[Mapping[str, SleeveState]] = None,
        execution_mode: str = SleeveState.PAPER_SHADOW.value,
        cycle_id: str = "central-book",
        current_positions_by_venue: Optional[Mapping[str, Mapping[str, float]]] = None,
        current_book_by_venue: Optional[Mapping[str, Mapping[str, float]]] = None,
    ) -> NettingResult:
        """Net multiple weighted sleeve target books centrally, enforce risk caps, and emit reduction-first tickets."""
        lim = limits if limits is not None else StackRiskLimits()
        rt_bp = float(roundtrip_cost_bp)
        if not math.isfinite(rt_bp) or rt_bp < 0.0:
            raise ValueError(f"roundtrip_cost_bp must be finite and >= 0, got {roundtrip_cost_bp!r}")

        raw_target_symbols: set[str] = set((venue_routing or {}).keys())
        for weights_map in sleeve_targets.values():
            for sym_raw in (weights_map or {}).keys():
                raw_target_symbols.add(str(sym_raw))

        cur_pos, cur_pos_by_venue, symbol_only_held = cls._parse_current_positions(
            current_positions=current_positions,
            current_positions_by_venue=current_positions_by_venue,
            current_book_by_venue=current_book_by_venue,
            known_target_symbols=raw_target_symbols,
        )

        input_clips: List[Dict[str, Any]] = []
        # sleeve_contributions[symbol][sleeve_id] = budget-weighted target weight
        sleeve_contributions: Dict[str, Dict[str, float]] = {}

        for sid in sorted(sleeve_targets.keys()):
            budget_raw = sleeve_budgets.get(sid, 0.0)
            budget = float(budget_raw)
            if not math.isfinite(budget) or budget < 0.0:
                raise ValueError(f"sleeve budget for {sid!r} must be finite and >= 0, got {budget_raw!r}")
            if budget <= _EPS:
                continue
            weights_map = sleeve_targets[sid] or {}
            for sym_raw, raw_w in sorted(weights_map.items()):
                sym = str(sym_raw)
                fw = float(raw_w)
                if not math.isfinite(fw):
                    input_clips.append(
                        {
                            "rule": "non_finite_signal_dropped",
                            "sleeve_id": sid,
                            "symbol": sym,
                        }
                    )
                    continue
                weighted = budget * fw
                if abs(weighted) <= _CLEAN_EPS:
                    continue
                sleeve_contributions.setdefault(sym, {})[sid] = weighted

        all_symbols = sorted(
            set(sleeve_contributions.keys()) | set(cur_pos.keys()) | set(cur_pos_by_venue.keys())
        )
        eq = lim.equity_usd

        # Central-Book cross-sleeve netting math (strictly BEFORE downstream risk clips).
        pre_net_gross = 0.0
        raw_post_net_gross = 0.0
        internalized_usd = 0.0
        matched_notional_usd = 0.0
        raw_netted_book: Dict[str, float] = {}
        sleeve_attribution: Dict[str, Dict[str, Dict[str, float]]] = {}

        for sym in all_symbols:
            contribs = sleeve_contributions.get(sym, {})
            if not contribs:
                raw_netted_book[sym] = 0.0
                continue
            vals = np.array([contribs[sid] for sid in sorted(contribs.keys())], dtype=np.float64)
            sids_sorted = sorted(contribs.keys())

            coin_pre_gross = float(np.sum(np.abs(vals)))
            coin_net = float(np.sum(vals))
            coin_raw_post = abs(coin_net)

            long_usd = float(np.sum(vals[vals > 0.0])) * eq
            short_usd = float(np.sum(-vals[vals < 0.0])) * eq
            matched_usd = min(long_usd, short_usd)
            coin_internalized_usd = (coin_pre_gross - coin_raw_post) * eq

            pre_net_gross += coin_pre_gross
            raw_post_net_gross += coin_raw_post
            matched_notional_usd += matched_usd
            internalized_usd += coin_internalized_usd
            raw_netted_book[sym] = _clean_float(coin_net)

            # Pro-rata internal zero-sum credit at mark/mid vs external residual share per sleeve.
            attr_coin: Dict[str, Dict[str, float]] = {}
            for sid, w_s in zip(sids_sorted, vals):
                n_s = float(w_s) * eq
                if n_s > 0.0 and long_usd > _EPS:
                    int_frac = matched_usd / long_usd
                elif n_s < 0.0 and short_usd > _EPS:
                    int_frac = matched_usd / short_usd
                else:
                    int_frac = 0.0
                int_usd = n_s * int_frac
                ext_usd = n_s - int_usd
                attr_coin[sid] = {
                    "desired_usd": _clean_float(n_s, 2),
                    "internalized_credit_usd": _clean_float(int_usd, 2),
                    "external_share_usd": _clean_float(ext_usd, 2),
                }
            sleeve_attribution[sym] = attr_coin

        pre_net_gross_usd = pre_net_gross * eq
        raw_post_net_gross_usd = raw_post_net_gross * eq
        netting_efficiency_ratio = (
            max(0.0, min(1.0, 1.0 - (raw_post_net_gross / pre_net_gross)))
            if pre_net_gross > _EPS
            else 0.0
        )
        netting_efficiency_pct = netting_efficiency_ratio * 100.0

        one_way_cost_bp = rt_bp / 2.0
        # Immediate savings: internalized two-sided gross avoids one-way fee+slip on each side (= matched_usd * rt_bp).
        estimated_fee_savings_usd = internalized_usd * one_way_cost_bp * 1e-4
        # Full round-trip lifecycle savings if opposing legs are also later unwound internally.
        roundtrip_lifecycle_savings_usd = internalized_usd * rt_bp * 1e-4

        # Resolve per-coin execution venues & conservative per-coin execution modes.
        coin_venues = cls._resolve_coin_venues(
            all_symbols,
            sleeve_contributions,
            venue_routing,
            sleeve_venues,
            cur_pos_by_venue=cur_pos_by_venue,
            prefer_holding_venue=bool(lim.halt_active),
        )
        cycle_mode_state = _parse_sleeve_state(execution_mode)
        coin_exec_modes: Dict[str, str] = {}
        if sleeve_states:
            for sym in all_symbols:
                contribs = sleeve_contributions.get(sym, {})
                if contribs:
                    c_states = [cycle_mode_state] + [sleeve_states[sid] for sid in contribs if sid in sleeve_states]
                    coin_exec_modes[sym] = _conservative_execution_mode(c_states)
                else:
                    coin_exec_modes[sym] = execution_mode

        # Hard portfolio-level risk governor applied AFTER netting.
        target_book, dd_scale, risk_clips = cls._apply_risk_governor(
            raw_netted=raw_netted_book,
            current_pos=cur_pos,
            coin_venues=coin_venues,
            limits=lim,
        )
        drawdown_hard_stop_triggered = bool(dd_scale <= 0.0)
        effective_flatten = bool(lim.flatten_active or drawdown_hard_stop_triggered)

        # Final post-governor portfolio exposures & venue shares.
        post_vals = np.array([target_book[s] for s in all_symbols], dtype=np.float64) if all_symbols else np.zeros(0)
        post_net_gross = float(np.sum(np.abs(post_vals))) if len(post_vals) else 0.0
        post_net_gross_usd = post_net_gross * eq
        net_exposure = float(np.sum(post_vals)) if len(post_vals) else 0.0
        net_exposure_usd = net_exposure * eq
        max_coin_exposure = float(np.max(np.abs(post_vals))) if len(post_vals) else 0.0

        vg_final = cls._compute_venue_gross(target_book, coin_venues)
        venue_gross_shares = (
            {v: _clean_float(g / post_net_gross, 6) for v, g in sorted(vg_final.items())}
            if post_net_gross > _EPS
            else {}
        )

        tickets, skipped_tickets, ticket_clips, venue_blockers = cls._build_tickets(
            target_book=target_book,
            current_pos=cur_pos,
            coin_venues=coin_venues,
            sleeve_contributions=sleeve_contributions,
            sleeve_order_types=sleeve_order_types,
            coin_execution_modes=coin_exec_modes,
            limits=lim,
            cycle_id=cycle_id,
            default_execution_mode=execution_mode,
            cur_pos_by_venue=cur_pos_by_venue,
            symbol_only_held=symbol_only_held,
            venue_routing=venue_routing,
            sleeve_venues=sleeve_venues,
            effective_flatten=effective_flatten,
        )
        all_clips = tuple(input_clips + risk_clips + list(ticket_clips))
        actionable_tickets = tuple(t for t in tickets if t.actionable_now)
        deferred_tickets = tuple(t for t in tickets if t.deferred_until_close_confirmed)
        unresolved_venue_tickets = tuple(t for t in tickets if t.requires_venue_resolution)

        # Keep clean compact target_book dicts (include held symbols zeroed out if non-zero previously or non-zero now)
        target_book_clean = {sym: _clean_float(target_book[sym]) for sym in all_symbols}
        target_book_usd = {sym: _clean_float(target_book[sym] * eq, 2) for sym in all_symbols}

        return NettingResult(
            pre_net_gross=_clean_float(pre_net_gross),
            raw_post_net_gross=_clean_float(raw_post_net_gross),
            post_net_gross=_clean_float(post_net_gross),
            pre_net_gross_usd=_clean_float(pre_net_gross_usd, 2),
            raw_post_net_gross_usd=_clean_float(raw_post_net_gross_usd, 2),
            post_net_gross_usd=_clean_float(post_net_gross_usd, 2),
            net_exposure=_clean_float(net_exposure),
            net_exposure_usd=_clean_float(net_exposure_usd, 2),
            max_coin_exposure=_clean_float(max_coin_exposure),
            internalized_usd=_clean_float(internalized_usd, 2),
            matched_notional_usd=_clean_float(matched_notional_usd, 2),
            netting_efficiency_ratio=_clean_float(netting_efficiency_ratio),
            netting_efficiency_pct=_clean_float(netting_efficiency_pct, 4),
            roundtrip_cost_bp=_clean_float(rt_bp, 4),
            one_way_cost_bp=_clean_float(one_way_cost_bp, 4),
            estimated_fee_savings_usd=_clean_float(estimated_fee_savings_usd, 4),
            roundtrip_lifecycle_savings_usd=_clean_float(roundtrip_lifecycle_savings_usd, 4),
            drawdown_scale=_clean_float(dd_scale),
            execution_mode=execution_mode,
            target_book=target_book_clean,
            target_book_usd=target_book_usd,
            raw_netted_book={sym: _clean_float(raw_netted_book[sym]) for sym in all_symbols},
            sleeve_attribution=sleeve_attribution,
            venue_gross_shares=venue_gross_shares,
            tickets=tickets,
            skipped_tickets=skipped_tickets,
            risk_clips=all_clips,
            limits=lim,
            actionable_tickets=actionable_tickets,
            deferred_tickets=deferred_tickets,
            unresolved_venue_tickets=unresolved_venue_tickets,
            effective_flatten=effective_flatten,
            drawdown_hard_stop_triggered=drawdown_hard_stop_triggered,
            venue_resolution_blockers=venue_blockers,
        )


# ------------------------------------------------------------------------------------------------ orchestrator
class StrategyStackOrchestrator:
    """Fail-closed multi-strategy orchestrator uniting APEX's 15 sleeves through the Central Book."""

    def __init__(
        self,
        sleeves: Optional[Union[Mapping[str, SleeveSpec], Sequence[SleeveSpec]]] = None,
        *,
        default_limits: Optional[StackRiskLimits] = None,
        roundtrip_cost_bp: float = DEFAULT_ROUNDTRIP_COST_BP,
        require_signed_token: bool = False,
    ) -> None:
        self.default_limits: StackRiskLimits = default_limits if default_limits is not None else StackRiskLimits()
        self.roundtrip_cost_bp: float = float(roundtrip_cost_bp)
        if not math.isfinite(self.roundtrip_cost_bp) or self.roundtrip_cost_bp < 0.0:
            raise ValueError(f"roundtrip_cost_bp must be finite and >= 0, got {roundtrip_cost_bp!r}")
        self.require_signed_token: bool = bool(require_signed_token)
        self._sleeves: Dict[str, SleeveSpec] = {}
        self._audit_log: List[Dict[str, Any]] = []
        self._cycle_count: int = 0
        self._last_cycle: Optional[Dict[str, Any]] = None

        source_specs: Iterable[SleeveSpec]
        if sleeves is None:
            source_specs = DEFAULT_APEX_STACK_CATALOG.values()
        elif isinstance(sleeves, Mapping):
            source_specs = sleeves.values()
        else:
            source_specs = sleeves

        for spec in source_specs:
            self.register_sleeve(spec)

    @property
    def sleeves(self) -> Dict[str, SleeveSpec]:
        """Shallow copy of registered sleeves keyed by sleeve_id."""
        return dict(self._sleeves)

    @property
    def audit_log(self) -> Tuple[Dict[str, Any], ...]:
        """In-memory audit log of sleeve registrations and lifecycle mode changes."""
        return tuple(dict(entry) for entry in self._audit_log)

    def get_sleeve(self, sleeve_id: str) -> SleeveSpec:
        if sleeve_id not in self._sleeves:
            raise KeyError(f"unknown sleeve_id {sleeve_id!r}")
        return self._sleeves[sleeve_id]

    def register_sleeve(self, spec: SleeveSpec) -> SleeveSpec:
        """Register or replace a sleeve spec. Fail-closed: LIVE_AUTHORIZED cannot be registered directly."""
        if not isinstance(spec, SleeveSpec):
            raise TypeError(f"spec must be a SleeveSpec, got {type(spec).__name__}")
        if spec.state == SleeveState.LIVE_AUTHORIZED or spec.owner_live_authorized:
            raise PermissionError(
                f"fail-closed: sleeve {spec.sleeve_id!r} cannot be registered in LIVE_AUTHORIZED; "
                "register in a non-live state and call set_sleeve_mode() with explicit owner authorization "
                "and security audit signoff"
            )
        cloned = replace(spec, regime_multipliers=dict(spec.regime_multipliers))
        self._sleeves[cloned.sleeve_id] = cloned
        self._audit_log.append(
            {
                "event": "register_sleeve",
                "sleeve_id": cloned.sleeve_id,
                "state": cloned.state.value,
                "default_budget": _clean_float(cloned.default_budget, 4),
            }
        )
        return cloned

    def set_sleeve_mode(
        self,
        sleeve_id: str,
        mode: Union[SleeveState, str],
        *,
        owner_live_authorization: bool = False,
        security_audit_passed: bool = False,
        signed_token_verified: Optional[bool] = None,
        risk_gates_passed: bool = True,
    ) -> SleeveSpec:
        """Transition a registered sleeve's lifecycle state with fail-closed LIVE_AUTHORIZED gating.

        Strictly raises PermissionError if promoting to LIVE_AUTHORIZED without:
        - owner_live_authorization is True
        - security_audit_passed is True
        - risk_gates_passed is True
        - signed_token_verified is not False (and True whenever require_signed_token=True)
        """
        current = self.get_sleeve(sleeve_id)
        target_state = _parse_sleeve_state(mode)

        if target_state == SleeveState.LIVE_AUTHORIZED:
            reasons: List[str] = []
            if owner_live_authorization is not True:
                reasons.append("owner_live_authorization=True required")
            if security_audit_passed is not True:
                reasons.append("security_audit_passed=True required")
            if risk_gates_passed is not True:
                reasons.append("risk_gates_passed=True required")
            if signed_token_verified is False:
                reasons.append("signed_token_verified failed (False)")
            elif self.require_signed_token and signed_token_verified is not True:
                reasons.append("signed_token_verified=True required by orchestrator policy")

            if reasons:
                self._audit_log.append(
                    {
                        "event": "live_promotion_denied",
                        "sleeve_id": sleeve_id,
                        "from_state": current.state.value,
                        "requested_state": target_state.value,
                        "reasons": reasons,
                    }
                )
                raise PermissionError(
                    f"fail-closed: cannot promote sleeve {sleeve_id!r} to LIVE_AUTHORIZED: {'; '.join(reasons)}"
                )

            updated = replace(
                current,
                state=SleeveState.LIVE_AUTHORIZED,
                owner_live_authorized=True,
                security_audit_passed=True,
                signed_token_verified=bool(signed_token_verified is True),
            )
        else:
            # Non-live transitions and emergency demotions always clear live authorization flags.
            updated = replace(
                current,
                state=target_state,
                owner_live_authorized=False,
                security_audit_passed=bool(security_audit_passed or current.security_audit_passed),
                signed_token_verified=False,
            )

        self._sleeves[sleeve_id] = updated
        self._audit_log.append(
            {
                "event": "set_sleeve_mode",
                "sleeve_id": sleeve_id,
                "from_state": current.state.value,
                "to_state": updated.state.value,
                "owner_live_authorized": updated.owner_live_authorized,
                "security_audit_passed": updated.security_audit_passed,
                "signed_token_verified": updated.signed_token_verified,
            }
        )
        return updated

    def run_cycle(
        self,
        sleeve_signals: Mapping[str, Mapping[str, float]],
        current_positions: Optional[Mapping[Any, float]] = None,
        regime: str = "CALM_CARRY",
        limits: Optional[StackRiskLimits] = None,
        venue_routing: Optional[Mapping[str, str]] = None,
        *,
        cycle_at: Optional[str] = None,
        include_sim_sleeves: bool = False,
        sleeve_budgets_override: Optional[Mapping[str, float]] = None,
        roundtrip_cost_bp: Optional[float] = None,
        current_positions_by_venue: Optional[Mapping[str, Mapping[str, float]]] = None,
        current_book_by_venue: Optional[Mapping[str, Mapping[str, float]]] = None,
    ) -> Dict[str, Any]:
        """Execute one pure, deterministic orchestrator cycle and return JSON-safe telemetry."""
        lim = limits if limits is not None else self.default_limits
        rt_bp = self.roundtrip_cost_bp if roundtrip_cost_bp is None else float(roundtrip_cost_bp)
        ts = (
            str(cycle_at)
            if cycle_at is not None
            else datetime.now(timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")
        )
        regime_key = str(regime).strip().upper()
        self._cycle_count += 1
        cycle_id = f"stack-{ts}-{self._cycle_count}"

        active_targets: Dict[str, Mapping[str, float]] = {}
        active_budgets: Dict[str, float] = {}
        active_states: Dict[str, SleeveState] = {}
        active_venues: Dict[str, str] = {}
        active_order_types: Dict[str, str] = {}
        excluded_sleeves: Dict[str, str] = {}
        extra_clips: List[Dict[str, Any]] = []

        if regime_key not in SUPPORTED_REGIMES:
            extra_clips.append(
                {
                    "rule": "unknown_regime_defensive_scale",
                    "regime": regime_key,
                    "fallback_multiplier": 0.5,
                }
            )

        for sid in sorted(sleeve_signals.keys()):
            if sid not in self._sleeves:
                excluded_sleeves[sid] = "unregistered_sleeve"
                continue
            spec = self._sleeves[sid]
            if spec.state == SleeveState.DISABLED:
                excluded_sleeves[sid] = "disabled"
                continue
            if spec.state == SleeveState.SIM_ONLY and not include_sim_sleeves:
                excluded_sleeves[sid] = "sim_only_not_promoted"
                continue

            if sleeve_budgets_override is not None and sid in sleeve_budgets_override:
                base_budget = float(sleeve_budgets_override[sid])
            else:
                base_budget = spec.default_budget

            if not math.isfinite(base_budget) or base_budget < 0.0:
                raise ValueError(f"effective base budget for {sid!r} must be finite and >= 0, got {base_budget!r}")

            regime_mult = (
                spec.regime_multipliers.get(regime_key, 1.0)
                if regime_key in SUPPORTED_REGIMES
                else 0.5
            )
            eff_budget = base_budget * regime_mult
            active_targets[sid] = sleeve_signals[sid]
            active_budgets[sid] = eff_budget
            active_states[sid] = spec.state
            active_venues[sid] = spec.primary_venue
            active_order_types[sid] = spec.preferred_order_type

        effective_exec_mode = _conservative_execution_mode(active_states.values())

        netted = CentralBookNetter.net_sleeves(
            sleeve_targets=active_targets,
            sleeve_budgets=active_budgets,
            current_positions=current_positions,
            limits=lim,
            roundtrip_cost_bp=rt_bp,
            venue_routing=venue_routing,
            sleeve_venues=active_venues,
            sleeve_order_types=active_order_types,
            sleeve_states=active_states,
            execution_mode=effective_exec_mode,
            cycle_id=cycle_id,
            current_positions_by_venue=current_positions_by_venue,
            current_book_by_venue=current_book_by_venue,
        )

        payload = netted.to_dict()
        payload["risk_clips"] = extra_clips + payload["risk_clips"]

        result: Dict[str, Any] = {
            "cycle_id": cycle_id,
            "cycle_at": ts,
            "regime": regime_key,
            "execution_mode": effective_exec_mode,
            "active_sleeves": sorted(active_targets.keys()),
            "excluded_sleeves": excluded_sleeves,
            "sleeve_budgets": {k: _clean_float(v, 6) for k, v in sorted(active_budgets.items())},
            **payload,
        }
        self._last_cycle = result
        return result

    def terminal_stack_summary(self) -> Dict[str, Any]:
        """Compact, strictly JSON-safe summary payload ready for APEX Terminal UI."""
        state_counts: Dict[str, int] = {s.value: 0 for s in SLEEVE_STATE_ORDER}
        sleeve_rows: List[Dict[str, Any]] = []
        for sid in sorted(self._sleeves.keys()):
            spec = self._sleeves[sid]
            state_counts[spec.state.value] += 1
            sleeve_rows.append(spec.to_summary_dict())

        live_count = state_counts[SleeveState.LIVE_AUTHORIZED.value]
        last_summary: Optional[Dict[str, Any]] = None
        if self._last_cycle is not None:
            tickets = self._last_cycle.get("tickets") or []
            actionable_tickets = self._last_cycle.get("actionable_tickets") or []
            deferred_tickets = self._last_cycle.get("deferred_tickets") or []
            unresolved_tickets = self._last_cycle.get("unresolved_venue_tickets") or []
            last_summary = {
                "cycle_id": self._last_cycle["cycle_id"],
                "cycle_at": self._last_cycle["cycle_at"],
                "regime": self._last_cycle["regime"],
                "execution_mode": self._last_cycle["execution_mode"],
                "active_sleeve_count": len(self._last_cycle["active_sleeves"]),
                "pre_net_gross": self._last_cycle["pre_net_gross"],
                "post_net_gross": self._last_cycle["post_net_gross"],
                "net_exposure": self._last_cycle["net_exposure"],
                "netting_efficiency_pct": self._last_cycle["netting_efficiency_pct"],
                "internalized_usd": self._last_cycle["internalized_usd"],
                "estimated_fee_savings_usd": self._last_cycle["estimated_fee_savings_usd"],
                "ticket_count": len(tickets),
                "actionable_ticket_count": len(actionable_tickets),
                "deferred_ticket_count": len(deferred_tickets),
                "unresolved_venue_ticket_count": len(unresolved_tickets),
                "reduce_only_ticket_count": sum(1 for t in tickets if t.get("reduce_only")),
                "risk_clip_count": len(self._last_cycle.get("risk_clips") or []),
                "halt_active": bool((self._last_cycle.get("limits") or {}).get("halt_active")),
                "flatten_active": bool((self._last_cycle.get("limits") or {}).get("flatten_active")),
                "effective_flatten": bool(self._last_cycle.get("effective_flatten")),
                "drawdown_hard_stop_triggered": bool(self._last_cycle.get("drawdown_hard_stop_triggered")),
            }

        return {
            "schema_version": "1.0",
            "total_sleeves": len(self._sleeves),
            "live_authorized_count": live_count,
            "live_trading_enabled": live_count > 0,
            "default_execution_mode": SleeveState.PAPER_SHADOW.value,
            "state_counts": state_counts,
            "default_limits": self.default_limits.to_dict(),
            "cycle_count": self._cycle_count,
            "sleeves": sleeve_rows,
            "last_cycle": last_summary,
        }


def notional_to_weights(positions_usd: Mapping[str, float], equity_usd: float) -> Dict[str, float]:
    """Convert signed USD notionals into dimensionless weights of equity."""
    eq = float(equity_usd)
    if not math.isfinite(eq) or eq <= 0.0:
        raise ValueError(f"equity_usd must be finite and > 0, got {equity_usd!r}")
    return {str(k): _clean_float(float(v) / eq) for k, v in sorted(positions_usd.items())}


def weights_to_notional(weights: Mapping[str, float], equity_usd: float) -> Dict[str, float]:
    """Convert dimensionless weights of equity into signed USD notionals."""
    eq = float(equity_usd)
    if not math.isfinite(eq) or eq <= 0.0:
        raise ValueError(f"equity_usd must be finite and > 0, got {equity_usd!r}")
    return {str(k): _clean_float(float(v) * eq, 2) for k, v in sorted(weights.items())}


# ======================================================================================================
# WAVE 33-H (Pure Lane A) - native Wave 28-32 interoperability overlay for `strategy_stack_orchestrator`.
#
# Everything above this banner is unchanged legacy code. The overlay below is opt-in, additive and
# strictly PAPER_SHADOW_ONLY: it only reads caller-supplied snapshots and returns a sealed plain-dict
# decision record. It never imports `apex.live.*`, never sends or signs an order, never touches a
# ledger, and never mutates its inputs.
#
# Shared contract (identical across the ten Wave 33-H fund modules):
#   * exact `decimal.Decimal` (50-digit private context) for money, size, price and weights;
#   * unsafe inputs (bool, None, NaN, Inf, stale or future timestamps, malformed ids) raise
#     `Wave33FundOverlayError` (fail closed, never defaulted);
#   * policy vetoes never raise: they are returned in `vetoes` and the affected item is withheld.
#       - Drift (venue, program or protocol) is a legal ban, absolute, applies even to reduce-only;
#       - Kamino explicit `0 bp` flash fee without a decoded on-chain reserve is refused;
#       - MT5 is demo-only: any non-DEMO or missing account mode is refused;
#       - O4 global self-defence freeze / vetoed tokens block OPENINGS only (stale or malformed alert
#         fails closed to a freeze of openings);
#   * `reduce_only`, `HALT`, `FLATTEN`, `STOP_EXIT` and `RISK_REDUCTION` are unconditionally immune to
#     every throttle, crowding gate, entropy gate, O4 freeze and regime cut (they are never delayed,
#     shrunk or blocked by this overlay);
#   * output is strict RFC-8259 JSON (`allow_nan=False`) sealed with `overlay_sha256`.
# ======================================================================================================
import hashlib as _w33_hashlib
import json as _w33_json
import math as _w33_math
from decimal import Context as _W33Context
from decimal import Decimal as _W33D
from decimal import InvalidOperation as _W33InvalidOperation
from decimal import ROUND_HALF_EVEN as _W33_RHE
from decimal import localcontext as _w33_localcontext
from typing import Any as _W33Any
from typing import Mapping as _W33Mapping
from typing import Optional as _W33Optional
from typing import Sequence as _W33Sequence

WAVE33_FUND_UPGRADED: bool = True
WAVE33_OVERLAY_MODULE: str = "strategy_stack_orchestrator"
WAVE33_OVERLAY_SCHEMA: str = "apex.wave33h.strategy_stack_orchestrator.v1"
WAVE33_OVERLAY_EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"

_W33_CTX = _W33Context(prec=50, rounding=_W33_RHE)
_W33_ZERO = _W33D("0")
_W33_Q6 = _W33D("0.000001")
_W33_MAX_ABS = _W33D("1e18")
_W33_MAX_EPOCH_MS = 253_402_300_799_999  # 9999-12-31T23:59:59.999Z
_W33_DEFAULT_MAX_AGE_MS = 300_000
_W33_ALNUM = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")
_W33_IDENT_REST = _W33_ALNUM | frozenset("_.:/-")
_W33_HEX = frozenset("0123456789abcdef")

# Hard policy tables (parity with `apex.composable_pod_stack_runtime` / `apex.cross_exchange_edge_loophole_matrix`).
_W33_DRIFT_PROGRAM_ID = "dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH"
_W33_DRIFT_TOKENS = frozenset({"drift", "driftv2", "driftprotocol", "driftperps"})
_W33_KAMINO_TOKENS = frozenset({"kamino", "klend"})
_W33_KAMINO_MARKET = "7u3HeHxYDLhnCoErrtycNokbQYbWGzLs6JSDqGAv5PfF"
_W33_MT5_TOKENS = frozenset({"mt5", "metatrader", "icmarkets", "icmarketsmt5", "metaquotes"})
_W33_REDUCTION_OVERRIDES = frozenset({"HALT", "FLATTEN", "STOP_EXIT", "RISK_REDUCTION", "REDUCE_ONLY"})
_W33_O4_MAX_ALERT_AGE_MS = 30_000
_W33_O4_MAX_FUTURE_SKEW_MS = 60_000


class Wave33FundOverlayError(ValueError):
    """Fail-closed rejection of unsafe overlay input (bool / None / NaN / Inf / stale / malformed)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def _w33_fail(code: str, message: str):
    raise Wave33FundOverlayError(code, message)


def _w33_dec(value: _W33Any, name: str, *, lo: _W33Any = None, hi: _W33Any = None) -> _W33D:
    """Strict finite Decimal parse. Rejects bool, None, NaN, Inf, garbage, absurd magnitudes."""
    if isinstance(value, bool) or value is None:
        _w33_fail("NUMERIC_BOOL_OR_NONE", f"{name} must be a finite number, got {type(value).__name__}")
    if isinstance(value, _W33D):
        num = value
    elif isinstance(value, int):
        num = _W33D(int(value))
    elif isinstance(value, float):
        f = float(value)
        if not _w33_math.isfinite(f):
            _w33_fail("NUMERIC_NON_FINITE", f"{name} must be finite, got {f!r}")
        num = _W33D(repr(f))
    elif isinstance(value, str):
        raw = value.strip()
        if not raw or len(raw) > 80:
            _w33_fail("NUMERIC_MALFORMED", f"{name} must be a non-empty numeric string (<= 80 chars)")
        try:
            num = _W33D(raw)
        except _W33InvalidOperation:
            _w33_fail("NUMERIC_MALFORMED", f"{name} is not a valid decimal: {value!r}")
    else:
        _w33_fail("NUMERIC_TYPE", f"{name} has unsupported numeric type {type(value).__name__}")
    if not num.is_finite():
        _w33_fail("NUMERIC_NON_FINITE", f"{name} must be finite (NaN/Inf rejected)")
    if abs(num) > _W33_MAX_ABS:
        _w33_fail("NUMERIC_OUT_OF_RANGE", f"{name} magnitude exceeds 1e18")
    if lo is not None and num < _W33D(str(lo)):
        _w33_fail("NUMERIC_OUT_OF_RANGE", f"{name} must be >= {lo} (got {num})")
    if hi is not None and num > _W33D(str(hi)):
        _w33_fail("NUMERIC_OUT_OF_RANGE", f"{name} must be <= {hi} (got {num})")
    return _W33_ZERO if num == 0 else num


def _w33_int(value: _W33Any, name: str, *, lo: int, hi: int) -> int:
    if type(value) is not int:
        _w33_fail("INTEGER_TYPE", f"{name} must be an int, got {type(value).__name__}")
    if value < lo or value > hi:
        _w33_fail("INTEGER_OUT_OF_RANGE", f"{name} must be within [{lo}, {hi}], got {value}")
    return value


def _w33_bool(value: _W33Any, name: str) -> bool:
    if type(value) is not bool:
        _w33_fail("BOOL_REQUIRED", f"{name} must be a real bool, got {type(value).__name__}")
    return value


def _w33_is_ident(value: _W33Any) -> bool:
    """`^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,95}$` without `re` (some legacy modules whitelist their imports)."""
    return (
        isinstance(value, str)
        and 1 <= len(value) <= 96
        and value[0] in _W33_ALNUM
        and all(ch in _W33_IDENT_REST for ch in value)
    )


def _w33_is_hex64(value: _W33Any) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(ch in _W33_HEX for ch in value)


def _w33_ident(value: _W33Any, name: str) -> str:
    if not _w33_is_ident(value):
        _w33_fail("IDENTIFIER_MALFORMED", f"{name} must be 1-96 chars of [A-Za-z0-9_.:/-] starting alphanumeric, got {value!r}")
    return value


def _w33_mapping(value: _W33Any, name: str) -> _W33Mapping:
    if not isinstance(value, _W33Mapping):
        _w33_fail("MAPPING_REQUIRED", f"{name} must be a Mapping, got {type(value).__name__}")
    return value


def _w33_clock(now_ms: _W33Any, max_age_ms: _W33Any) -> tuple:
    return (
        _w33_int(now_ms, "now_ms", lo=1, hi=_W33_MAX_EPOCH_MS),
        _w33_int(max_age_ms, "max_age_ms", lo=1, hi=86_400_000),
    )


def _w33_ts(value: _W33Any, name: str, *, now_ms: int, max_age_ms: int) -> int:
    """Timestamp must be an int epoch-ms, not in the future, not older than ``max_age_ms``."""
    ts = _w33_int(value, name, lo=0, hi=_W33_MAX_EPOCH_MS)
    if ts > now_ms:
        _w33_fail("FUTURE_TIMESTAMP", f"{name}={ts} is after now_ms={now_ms}")
    if now_ms - ts > max_age_ms:
        _w33_fail("STALE_TELEMETRY", f"{name} age {now_ms - ts}ms exceeds {max_age_ms}ms")
    return ts


def _w33_q(value: _W33D, quant: _W33D = _W33_Q6) -> _W33D:
    with _w33_localcontext(_W33_CTX):
        return value.quantize(quant, rounding=_W33_RHE)


def _w33_s(value: _W33D, quant: _W33Optional[_W33D] = None) -> str:
    """Plain (non-scientific) string of a Decimal, optionally quantized; never emits '-0'."""
    d = value if quant is None else _w33_q(value, quant)
    text = format(d, "f")
    if text.startswith("-") and d == 0:
        text = text[1:]
    return text


def _w33_tokens(text: str) -> frozenset:
    out: list = []
    cur: list = []
    for ch in text.lower():
        if ch in "abcdefghijklmnopqrstuvwxyz0123456789":
            cur.append(ch)
        elif cur:
            out.append("".join(cur))
            cur = []
    if cur:
        out.append("".join(cur))
    return frozenset(out)


def _w33_is_drift(text: str) -> bool:
    low = text.lower()
    return _W33_DRIFT_PROGRAM_ID.lower() in low or bool(_w33_tokens(text) & _W33_DRIFT_TOKENS)


def _w33_is_kamino(text: str) -> bool:
    low = text.lower()
    return _W33_KAMINO_MARKET.lower() in low or bool(_w33_tokens(text) & _W33_KAMINO_TOKENS)


def _w33_is_mt5(text: str) -> bool:
    return bool(_w33_tokens(text) & _W33_MT5_TOKENS)


def _w33_hard_veto_codes(
    identifiers: _W33Sequence,
    *,
    flash_provider: _W33Optional[str] = None,
    flash_fee_bps: _W33Any = None,
    kamino_reserve_decoded: _W33Any = False,
    account_mode: _W33Any = None,
) -> list:
    """Drift / Kamino-0bp / MT5-live hard vetoes for one item. Pure, never raises on policy hits."""
    codes: list = []
    texts = [t for t in identifiers if isinstance(t, str) and t]
    if flash_provider is not None:
        texts.append(_w33_ident(flash_provider, "flash_provider"))
    if any(_w33_is_drift(t) for t in texts):
        codes.append("DRIFT_HARD_BLOCKED")
    fee = _w33_dec(flash_fee_bps, "flash_fee_bps", lo=0) if flash_fee_bps is not None else None
    decoded = _w33_bool(kamino_reserve_decoded, "kamino_reserve_decoded")
    if flash_provider is not None and _w33_is_kamino(flash_provider) and fee is not None and fee == 0 and not decoded:
        codes.append("KAMINO_ZERO_FLASH_FEE_UNVERIFIED")
    if any(_w33_is_mt5(t) for t in texts):
        mode = account_mode.strip().upper() if isinstance(account_mode, str) else ""
        if mode != "DEMO":
            codes.append("MT5_LIVE_FORBIDDEN")
    return codes


# Drift and MT5-live are compliance bans (there is nothing to "reduce" on a banned venue), so they apply
# to risk reductions too. Kamino-0bp, O4, pause, crowding and entropy gates block OPENINGS only.
_W33_ABSOLUTE_VETO_CODES = frozenset({"DRIFT_HARD_BLOCKED", "MT5_LIVE_FORBIDDEN"})


def _w33_applicable_codes(codes: _W33Sequence, *, is_reduction: bool) -> list:
    return [c for c in codes if (not is_reduction) or c in _W33_ABSOLUTE_VETO_CODES]


def _w33_is_reduction(reduce_only: _W33Any, urgency_override: _W33Any, name: str) -> bool:
    """True iff the item is a risk reduction (reduce_only flag or HALT/FLATTEN/STOP_EXIT override)."""
    ro = _w33_bool(reduce_only, f"{name}.reduce_only")
    if urgency_override is None:
        return ro
    if not isinstance(urgency_override, str) or urgency_override.strip().upper() not in _W33_REDUCTION_OVERRIDES:
        _w33_fail("URGENCY_OVERRIDE_UNKNOWN", f"{name}.urgency_override {urgency_override!r} is not a reduction override")
    return True


def _w33_o4_gate(o4_alert: _W33Any, now_ms: int) -> dict:
    """Parse an optional O4 self-defence alert. Absent = no O4; stale/malformed = fail-closed freeze of openings."""
    if o4_alert is None:
        return {"status": "ABSENT", "freeze_openings": False, "vetoed_tokens": frozenset()}
    try:
        if not isinstance(o4_alert, _W33Mapping):
            raise ValueError("alert must be a mapping")
        stamp = o4_alert.get("now_ms")
        if type(stamp) is not int or stamp <= 0:
            raise ValueError("invalid alert timestamp")
        skew = now_ms - stamp
        if not -_W33_O4_MAX_FUTURE_SKEW_MS <= skew <= _W33_O4_MAX_ALERT_AGE_MS:
            raise ValueError("stale or future alert")
        frozen = o4_alert.get("o4_global_freeze", False)
        if type(frozen) is not bool:
            raise ValueError("o4_global_freeze must be a bool")
        tokens = o4_alert.get("o4_vetoed_tokens", [])
        if not isinstance(tokens, (list, tuple)) or any(
            not isinstance(t, str) or not t or t != t.strip() for t in tokens
        ):
            raise ValueError("invalid o4_vetoed_tokens")
        defence = o4_alert.get("self_defence")
        if defence is not None:
            if not isinstance(defence, _W33Mapping):
                raise ValueError("self_defence must be a mapping")
            verdict = defence.get("verdict")
            if verdict not in ("APEX_SELF_DEFENCE_NO_HOLD", "CLEAR"):
                raise ValueError("unrecognised O4 verdict")
            frozen = frozen or verdict == "APEX_SELF_DEFENCE_NO_HOLD"
        vetoed = frozenset(t.upper() for t in tokens)
    except (ValueError, TypeError, AttributeError):
        return {"status": "INVALID_FAIL_CLOSED", "freeze_openings": True, "vetoed_tokens": frozenset()}
    return {
        "status": "ACTIVE" if (frozen or vetoed) else "CLEAR",
        "freeze_openings": frozen,
        "vetoed_tokens": vetoed,
    }


def _w33_o4_blocks(gate: dict, tokens: _W33Sequence, *, is_reduction: bool) -> bool:
    """O4 blocks OPENINGS only; risk reductions are unconditionally immune."""
    if is_reduction:
        return False
    if gate["freeze_openings"]:
        return True
    return any(isinstance(t, str) and t.upper() in gate["vetoed_tokens"] for t in tokens)


def _w33_veto(code: str, subject: str) -> dict:
    return {"code": code, "subject": subject}


def _w33_seal(payload: dict) -> dict:
    body = dict(payload)
    body.pop("overlay_sha256", None)
    raw = _w33_json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False)
    body["overlay_sha256"] = _w33_hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return body


def verify_wave33_overlay_seal(overlay: _W33Any) -> bool:
    """True iff ``overlay`` is a sealed Wave 33-H overlay record whose ``overlay_sha256`` matches its body."""
    if not isinstance(overlay, _W33Mapping):
        return False
    digest = overlay.get("overlay_sha256")
    if not _w33_is_hex64(digest):
        return False
    body = {k: v for k, v in overlay.items() if k != "overlay_sha256"}
    try:
        raw = _w33_json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError):
        return False
    return _w33_hashlib.sha256(raw.encode("utf-8")).hexdigest() == digest


def _w33_envelope(*, now_ms: int, vetoes: list, accepted: int, total: int, body: dict) -> dict:
    """Standard sealed envelope. status: OK (nothing withheld) / PARTIAL / VETOED (nothing accepted)."""
    if total > 0 and accepted == 0:
        status = "VETOED"
    elif vetoes:
        status = "PARTIAL" if accepted > 0 else "VETOED"
    else:
        status = "OK"
    out = {
        "schema": WAVE33_OVERLAY_SCHEMA,
        "module": WAVE33_OVERLAY_MODULE,
        "wave33_fund_upgraded": True,
        "execution_mode": WAVE33_OVERLAY_EXECUTION_MODE,
        "live_order_capable": False,
        "as_of_ms": now_ms,
        "status": status,
        "vetoes": sorted(vetoes, key=lambda v: (v["code"], v["subject"])),
    }
    out.update(body)
    return _w33_seal(out)


# ---------------------------------------------------------------------------------------------------
# Module 10: Strategy Stack Orchestrator - Universal Strategy Infrastructure Adapter 9-upgrade verification
# and the O4 global self-defence freeze.
# ---------------------------------------------------------------------------------------------------
WAVE33_UNIVERSAL_ADAPTER_UPGRADES: tuple = (
    "center_book_crossing",
    "pod_contract_standalone_stacked",
    "bocpd_conformal_regime_sizing",
    "collateral_stacking_romc",
    "venue_matrix_15_routing",
    "o4_drift_kamino_hard_refusals",
    "reduce_only_halt_flatten_immunity",
    "exact_decimal_math",
    "paper_shadow_only_no_live_import",
)


def wave33_verify_adapter_source(source: _W33Any) -> list:
    """AST-verify upgrade #9 on a strategy module's source text. Returns violation codes (empty = clean).

    Clean means: no `apex.live` import (static, lazy or dynamic-literal), `LIVE_ORDER_CAPABLE` is never
    assigned True, and a top-level `PAPER_SHADOW_ONLY = True` or `EXECUTION_MODE = "PAPER_SHADOW_ONLY"`
    is present.
    """
    import ast as _ast

    if not isinstance(source, str) or not source.strip():
        return ["SOURCE_EMPTY_OR_NOT_TEXT"]
    try:
        tree = _ast.parse(source)
    except SyntaxError:
        return ["SOURCE_SYNTAX_ERROR"]
    codes: list = []
    paper = False
    for node in _ast.walk(tree):
        if isinstance(node, _ast.Import):
            if any(a.name == "apex.live" or a.name.startswith("apex.live.") for a in node.names):
                codes.append("SOURCE_IMPORTS_APEX_LIVE")
        elif isinstance(node, _ast.ImportFrom):
            mod = node.module or ""
            if mod == "apex.live" or mod.startswith("apex.live."):
                codes.append("SOURCE_IMPORTS_APEX_LIVE")
            elif mod == "apex" and any(a.name == "live" for a in node.names):
                codes.append("SOURCE_IMPORTS_APEX_LIVE")
        elif isinstance(node, _ast.Call):
            fn = node.func
            fname = fn.id if isinstance(fn, _ast.Name) else fn.attr if isinstance(fn, _ast.Attribute) else ""
            if fname in ("import_module", "__import__") and node.args:
                arg = node.args[0]
                if isinstance(arg, _ast.Constant) and isinstance(arg.value, str) and arg.value.startswith("apex.live"):
                    codes.append("SOURCE_IMPORTS_APEX_LIVE")
    for stmt in tree.body:
        targets: list = []
        value = None
        if isinstance(stmt, _ast.Assign):
            targets = [t.id for t in stmt.targets if isinstance(t, _ast.Name)]
            value = stmt.value
        elif isinstance(stmt, _ast.AnnAssign) and isinstance(stmt.target, _ast.Name) and stmt.value is not None:
            targets = [stmt.target.id]
            value = stmt.value
        for t in targets:
            low = t.lower()
            if low == "live_order_capable" and isinstance(value, _ast.Constant) and value.value is True:
                codes.append("SOURCE_CLAIMS_LIVE_ORDER_CAPABLE")
            if low == "paper_shadow_only" and isinstance(value, _ast.Constant) and value.value is True:
                paper = True
            if low == "execution_mode" and isinstance(value, _ast.Constant) and value.value == "PAPER_SHADOW_ONLY":
                paper = True
    if not paper:
        codes.append("SOURCE_NOT_PAPER_SHADOW_ONLY")
    return sorted(set(codes))


def apply_wave33_fund_overlay(
    *,
    adapters: _W33Sequence,
    now_ms: int,
    max_age_ms: int = _W33_DEFAULT_MAX_AGE_MS,
    o4_alert: _W33Optional[_W33Mapping] = None,
    module_sources: _W33Optional[_W33Mapping] = None,
) -> dict:
    """Opt-in Wave 33-H overlay: verify every strategy adapter carries all 9 universal upgrades.

    Each adapter row attests the nine `WAVE33_UNIVERSAL_ADAPTER_UPGRADES` with real booleans. An adapter
    with any missing / non-bool / False upgrade is held out of the stack for NEW risk (it can still
    reduce). If `module_sources` supplies the adapter's source text, upgrade #9 is re-proven by AST rather
    than trusted. The O4 global self-defence freeze (or a stale / malformed O4 alert, which fails closed)
    freezes every adapter's openings; Drift (absolute), MT5 non-demo (absolute) and Kamino explicit 0 bp
    flash fee without a decoded reserve are hard vetoes. `reduce_only` / HALT / FLATTEN adapters are
    never frozen, held out or throttled.
    """
    now, age = _w33_clock(now_ms, max_age_ms)
    if isinstance(adapters, (str, bytes)) or not isinstance(adapters, _W33Sequence):
        _w33_fail("ADAPTERS_SEQUENCE_REQUIRED", "adapters must be a sequence of mappings")
    sources = _w33_mapping(module_sources, "module_sources") if module_sources is not None else {}
    gate = _w33_o4_gate(o4_alert, now)
    vetoes: list = []
    rows: list = []
    seen: set = set()
    verified_n = 0
    active_n = 0
    reductions_total = 0
    reductions_active = 0
    for idx, raw in enumerate(adapters):
        name = f"adapters[{idx}]"
        rec = _w33_mapping(raw, name)
        sid = _w33_ident(rec.get("strategy_id"), f"{name}.strategy_id")
        if sid in seen:
            _w33_fail("DUPLICATE_STRATEGY_ID", f"duplicate strategy_id {sid!r}")
        seen.add(sid)
        _w33_ts(rec.get("ts_ms"), f"{name}.ts_ms", now_ms=now, max_age_ms=age)
        reduction = _w33_is_reduction(rec.get("reduce_only", False), rec.get("urgency_override"), name)
        attest = _w33_mapping(rec.get("upgrades"), f"{name}.upgrades")
        unknown = sorted(str(k) for k in attest if k not in WAVE33_UNIVERSAL_ADAPTER_UPGRADES)
        if unknown:
            _w33_fail("UPGRADE_ID_UNKNOWN", f"{name}.upgrades has unknown ids {unknown}")
        flags: dict = {}
        for uid in WAVE33_UNIVERSAL_ADAPTER_UPGRADES:
            val = attest.get(uid)
            flags[uid] = val if type(val) is bool else False
        source_codes: list = []
        if sid in sources:
            source_codes = wave33_verify_adapter_source(sources[sid])
            if source_codes:
                flags["paper_shadow_only_no_live_import"] = False
        missing = [u for u in WAVE33_UNIVERSAL_ADAPTER_UPGRADES if not flags[u]]
        verified = not missing
        if verified:
            verified_n += 1
        venues = rec.get("venues", ())
        if isinstance(venues, (str, bytes)) or not isinstance(venues, _W33Sequence):
            _w33_fail("VENUES_SEQUENCE_REQUIRED", f"{name}.venues must be a sequence of venue ids")
        provider = rec.get("flash_provider")
        codes = _w33_hard_veto_codes(
            [sid] + [_w33_ident(v, f"{name}.venues item") for v in venues],
            flash_provider=_w33_ident(provider, f"{name}.flash_provider") if provider is not None else None,
            flash_fee_bps=rec.get("flash_fee_bps"),
            kamino_reserve_decoded=rec.get("kamino_reserve_decoded", False),
            account_mode=rec.get("account_mode"),
        )
        codes = _w33_applicable_codes(codes, is_reduction=reduction)
        if missing and not reduction:
            codes.append("UNIVERSAL_ADAPTER_UPGRADES_INCOMPLETE")
        if not reduction:
            codes.extend(source_codes)
        if _w33_o4_blocks(gate, [sid], is_reduction=reduction):
            codes.append("O4_SELF_DEFENCE_OPENING_BLOCKED")
        if reduction:
            reductions_total += 1
        absolute = any(c in _W33_ABSOLUTE_VETO_CODES for c in codes)
        state = "ACTIVE"
        if absolute:
            state = "REFUSED"
        elif any(c == "O4_SELF_DEFENCE_OPENING_BLOCKED" for c in codes):
            state = "O4_FROZEN"
        elif codes:
            state = "HELD_OUT"
        if reduction and not absolute:
            state = "ACTIVE_REDUCE_ONLY"
            reductions_active += 1
        for code in sorted(set(codes)):
            vetoes.append(_w33_veto(code, sid))
        if state in ("ACTIVE", "ACTIVE_REDUCE_ONLY"):
            active_n += 1
        rows.append(
            {
                "strategy_id": sid,
                "state": state,
                "reduction": reduction,
                "upgrades_verified": verified,
                "upgrades_present": len(WAVE33_UNIVERSAL_ADAPTER_UPGRADES) - len(missing),
                "upgrades_required": len(WAVE33_UNIVERSAL_ADAPTER_UPGRADES),
                "missing_upgrades": missing,
                "source_ast_verified": bool(sid in sources and not source_codes),
                "source_violations": source_codes,
                "refusal_codes": sorted(set(codes)),
            }
        )
    if gate["freeze_openings"]:
        stack_state = "O4_FROZEN"
    elif active_n == len(rows) and rows:
        stack_state = "ACTIVE"
    elif active_n == 0 and rows:
        stack_state = "HELD_OUT"
    else:
        stack_state = "PARTIAL" if rows else "EMPTY"
    body = {
        "required_upgrades": list(WAVE33_UNIVERSAL_ADAPTER_UPGRADES),
        "o4": {
            "status": gate["status"],
            "freeze_openings": gate["freeze_openings"],
            "global_self_defence_freeze": bool(gate["freeze_openings"]),
        },
        "stack_state": stack_state,
        "adapters_total": len(rows),
        "adapters_fully_upgraded": verified_n,
        "adapters_active": active_n,
        "reduction_immunity": {"reductions_total": reductions_total, "reductions_active": reductions_active},
        "adapters": rows,
    }
    return _w33_envelope(now_ms=now, vetoes=vetoes, accepted=active_n, total=len(rows), body=body)


__all__ = [
    "BOOK_ELIGIBLE_STATES",
    "CentralBookNetter",
    "DEFAULT_APEX_STACK_CATALOG",
    "DEFAULT_ROUNDTRIP_COST_BP",
    "DRAWDOWN_LADDER_SCALE",
    "DRAWDOWN_LADDER_U",
    "ExecutionTicket",
    "NON_LIVE_STATES",
    "NettingResult",
    "SLEEVE_STATE_ORDER",
    "SUPPORTED_REGIMES",
    "SleeveSpec",
    "SleeveState",
    "StackRiskLimits",
    "StrategyStackOrchestrator",
    "UNRESOLVED_VENUE",
    "drawdown_scale_for",
    "notional_to_weights",
    "weights_to_notional",
    "WAVE33_FUND_UPGRADED",
    "Wave33FundOverlayError",
    "apply_wave33_fund_overlay",
    "verify_wave33_overlay_seal",
    "WAVE33_UNIVERSAL_ADAPTER_UPGRADES",
    "wave33_verify_adapter_source",
]
