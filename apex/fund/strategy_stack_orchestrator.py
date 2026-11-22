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
_EPS: float = 1e-12
_CLEAN_EPS: float = 1e-10
_MAX_PROJ_ITERS: int = 32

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

    def __post_init__(self) -> None:
        s = str(self.side).lower()
        if s not in ("buy", "sell"):
            raise ValueError(f"side must be 'buy' or 'sell', got {self.side!r}")
        object.__setattr__(self, "side", s)
        d = _clean_float(self.delta_usd)
        object.__setattr__(self, "delta_usd", d)
        object.__setattr__(self, "notional_usd", _clean_float(abs(d)))
        object.__setattr__(self, "source_sleeves", tuple(sorted(str(x) for x in self.source_sleeves)))

    def to_dict(self) -> Dict[str, Any]:
        return {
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
            "execution_mode": self.execution_mode,
            "target_book": {k: _clean_float(v, 6) for k, v in sorted(self.target_book.items())},
            "target_book_usd": {k: _clean_float(v, 2) for k, v in sorted(self.target_book_usd.items())},
            "raw_netted_book": {k: _clean_float(v, 6) for k, v in sorted(self.raw_netted_book.items())},
            "sleeve_attribution": self.sleeve_attribution,
            "venue_gross_shares": {k: _clean_float(v, 6) for k, v in sorted(self.venue_gross_shares.items())},
            "tickets": [t.to_dict() for t in self.tickets],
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
    def _resolve_coin_venues(
        symbols: Sequence[str],
        sleeve_contributions: Mapping[str, Mapping[str, float]],
        venue_routing: Optional[Mapping[str, str]],
        sleeve_venues: Optional[Mapping[str, str]],
    ) -> Dict[str, str]:
        routing = dict(venue_routing or {})
        sv = dict(sleeve_venues or {})
        out: Dict[str, str] = {}
        for sym in symbols:
            if sym in routing and str(routing[sym]).strip():
                out[sym] = str(routing[sym]).strip()
                continue
            contribs = sleeve_contributions.get(sym, {})
            if contribs:
                # Deterministic dominant sleeve by largest |weight|, tie-break by sleeve_id
                dominant = sorted(contribs.items(), key=lambda kv: (-abs(kv[1]), kv[0]))[0][0]
                out[sym] = str(sv.get(dominant, "hyperliquid"))
            else:
                out[sym] = "hyperliquid"
        return out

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
        """Apply drawdown scaling, simultaneous contractive risk caps, and HALT/FLATTEN overrides."""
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

        # 3. Alternating contractive projections (max_coin, max_venue_share, max_net, max_gross)
        # Every projection only shrinks |w| and preserves sign, so all caps converge simultaneously.
        advisory_logged = False
        for _ in range(_MAX_PROJ_ITERS):
            changed = False

            # 3a. Per-coin hard cap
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

            # 3b. Venue concentration cap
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

            # 3c. Net directional delta cap (shrink dominant side ONLY; never scale up the minor side)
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

            # 3d. Portfolio gross exposure cap (uniform shrink preserves max_coin, max_net, venue shares)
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

        # 4. Immediate HALT override: block ALL risk-increasing moves; permit ONLY reductions toward 0.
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
    ) -> Tuple[Tuple[ExecutionTicket, ...], Tuple[Dict[str, Any], ...]]:
        """Generate reduction-first venue-agnostic execution tickets, splitting sign flips safely."""
        tickets: List[ExecutionTicket] = []
        skipped: List[Dict[str, Any]] = []
        eq = limits.equity_usd
        all_symbols = sorted(set(target_book.keys()) | set(current_pos.keys()))

        for sym in all_symbols:
            cur_w = _clean_float(current_pos.get(sym, 0.0))
            tgt_w = _clean_float(target_book.get(sym, 0.0))
            diff_w = tgt_w - cur_w
            if abs(diff_w) <= _CLEAN_EPS:
                continue

            venue = coin_venues.get(sym, "hyperliquid")
            contribs = sleeve_contributions.get(sym, {})
            sources = tuple(sorted(contribs.keys()))
            exec_mode = coin_execution_modes.get(sym, default_execution_mode)
            order_type = cls._resolve_coin_order_type(
                sym, contribs, sleeve_order_types, flatten_active=limits.flatten_active
            )

            legs: List[Tuple[str, float, float, float, bool]] = []
            # Each leg: (leg_tag, leg_cur_w, leg_tgt_w, leg_delta_usd, reduce_only)
            if cur_w * tgt_w < 0.0:
                # Sign flip: split into (1) reduce-only close to 0.0, then (2) fresh opening leg.
                close_delta_usd = -cur_w * eq
                open_delta_usd = tgt_w * eq
                legs.append(("close", cur_w, 0.0, close_delta_usd, True))
                legs.append(("open", 0.0, tgt_w, open_delta_usd, False))
            else:
                delta_usd = diff_w * eq
                is_reduction = abs(cur_w) > _CLEAN_EPS and abs(tgt_w) < abs(cur_w)
                legs.append(("reduce" if is_reduction else "open", cur_w, tgt_w, delta_usd, is_reduction))

            for leg_tag, leg_cur_w, leg_tgt_w, delta_usd, reduce_only in legs:
                abs_usd = abs(delta_usd)
                if abs_usd <= _CLEAN_EPS:
                    continue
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
                    continue
                side = "buy" if delta_usd > 0.0 else "sell"
                cloid_seed = _deterministic_cloid_seed(cycle_id, venue, sym, leg_tag)
                tickets.append(
                    ExecutionTicket(
                        symbol=sym,
                        venue=venue,
                        side=side,
                        delta_usd=delta_usd,
                        order_type="IOC_LIMIT" if (reduce_only and limits.flatten_active) else order_type,
                        reduce_only=reduce_only,
                        execution_mode=exec_mode,
                        source_sleeves=sources,
                        current_weight=leg_cur_w,
                        target_weight=leg_tgt_w,
                        client_order_id_seed=cloid_seed,
                    )
                )

        # Deterministic reduction-first ordering: reduce_only=True ALWAYS first, then largest notional, then symbol.
        tickets.sort(key=lambda t: (0 if t.reduce_only else 1, -abs(t.delta_usd), t.symbol, t.venue, t.side))
        return tuple(tickets), tuple(skipped)

    @classmethod
    def net_sleeves(
        cls,
        sleeve_targets: Mapping[str, Mapping[str, float]],
        sleeve_budgets: Mapping[str, float],
        current_positions: Optional[Mapping[str, float]] = None,
        limits: Optional[StackRiskLimits] = None,
        roundtrip_cost_bp: float = DEFAULT_ROUNDTRIP_COST_BP,
        *,
        venue_routing: Optional[Mapping[str, str]] = None,
        sleeve_venues: Optional[Mapping[str, str]] = None,
        sleeve_order_types: Optional[Mapping[str, str]] = None,
        sleeve_states: Optional[Mapping[str, SleeveState]] = None,
        execution_mode: str = SleeveState.PAPER_SHADOW.value,
        cycle_id: str = "central-book",
    ) -> NettingResult:
        """Net multiple weighted sleeve target books centrally, enforce risk caps, and emit reduction-first tickets."""
        lim = limits if limits is not None else StackRiskLimits()
        rt_bp = float(roundtrip_cost_bp)
        if not math.isfinite(rt_bp) or rt_bp < 0.0:
            raise ValueError(f"roundtrip_cost_bp must be finite and >= 0, got {roundtrip_cost_bp!r}")

        cur_pos: Dict[str, float] = {}
        for sym, w in (current_positions or {}).items():
            fw = float(w)
            if not math.isfinite(fw):
                raise ValueError(f"non-finite current position for {sym!r}: {w!r}")
            cur_pos[str(sym)] = fw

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

        all_symbols = sorted(set(sleeve_contributions.keys()) | set(cur_pos.keys()))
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
        coin_venues = cls._resolve_coin_venues(all_symbols, sleeve_contributions, venue_routing, sleeve_venues)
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
        all_clips = tuple(input_clips + risk_clips)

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

        tickets, skipped_tickets = cls._build_tickets(
            target_book=target_book,
            current_pos=cur_pos,
            coin_venues=coin_venues,
            sleeve_contributions=sleeve_contributions,
            sleeve_order_types=sleeve_order_types,
            coin_execution_modes=coin_exec_modes,
            limits=lim,
            cycle_id=cycle_id,
            default_execution_mode=execution_mode,
        )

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
        current_positions: Optional[Mapping[str, float]] = None,
        regime: str = "CALM_CARRY",
        limits: Optional[StackRiskLimits] = None,
        venue_routing: Optional[Mapping[str, str]] = None,
        *,
        cycle_at: Optional[str] = None,
        include_sim_sleeves: bool = False,
        sleeve_budgets_override: Optional[Mapping[str, float]] = None,
        roundtrip_cost_bp: Optional[float] = None,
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
                "reduce_only_ticket_count": sum(1 for t in tickets if t.get("reduce_only")),
                "risk_clip_count": len(self._last_cycle.get("risk_clips") or []),
                "halt_active": bool((self._last_cycle.get("limits") or {}).get("halt_active")),
                "flatten_active": bool((self._last_cycle.get("limits") or {}).get("flatten_active")),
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
    "drawdown_scale_for",
    "notional_to_weights",
    "weights_to_notional",
]
