"""Institutional DeFi Intent-Solver, Dutch-Auction & Cross-Chain Bridge Fast-Fill RFQ Engine.

Pure offline mathematical & causal stream replay engine: Python stdlib + numpy only.
Zero network calls, zero filesystem I/O, zero transaction signing or key material,
and zero ambient wall-clock reads. All exported dicts are strictly JSON-safe
(`allow_nan=False`).

Adheres strictly to docs/GROUND_TRUTH.md sections 0, 1, 5, and 6 (math spec first,
pure deterministic functions, finite-depth L2 fills never at mid, strict causal
timestamp & arrival-latency discipline).
Full formal specification: docs/pending/STRAT_INTENT_RFQ_SOLVER.md.

Mathematical Specification (Summary)
------------------------------------
1. Dutch-Auction Intent Solver Optimization (UniswapX / 1inch Fusion / CoW Protocol):
   - Piecewise-linear auction quote at UTC timestamp t:
         u(t) = clamp((t - t_start) / (t_end - t_start), 0, 1)
         P(t) = P_start - (P_start - P_end) * u(t)
     Works identically for both `user_sell` (P_start >= P_end; solver buys base from
     user at P(t) and hedges by selling into CEX/HL L2 bids) and `user_buy`
     (P_start <= P_end; solver sells base to user at P(t) and hedges by buying
     from CEX/HL L2 asks).
   - Finite-depth L2 hedge walk (NEVER mid):
         P_hedge = sum_i (x_i * px_i) / Q,   N_hedge = Q * P_hedge
     Rejects immediately if available book depth < Q.
   - All-in net edge:
         Pi_gross(t) = Q * (P_hedge - P(t))  [user_sell]  or  Q * (P(t) - P_hedge)  [user_buy]
         S_pre(t)    = Pi_gross(t) - N_hedge * (hedge_fee_bp + toxicity_pad_bp)/1e4 - gas_usd
         tip(t)      = builder_tip_usd + builder_tip_share * max(0, S_pre(t) - builder_tip_usd)
         Net_Edge(t) = S_pre(t) - tip(t)
         e(t)        = max(0, Net_Edge(t) / N_hedge * 10_000)   [excess edge in bps]
   - Competing-solver inhomogeneous Poisson survival probability across blocks:
         P_win(t_k) = exp(-lambda_comp * e(t_0) * latency_s
                          - sum_{j=1..k} lambda_comp * integral_{t_{j-1}}^{t_j} e(s) ds)
     Maximizes EV(t_k) = P_win(t_k) * Net_Edge(t_k) over discrete block timestamps.
     Continuous-time interior benchmark: t* = t_be + 1 / sqrt(lambda_comp * m).

2. Cross-Chain Bridge Fast-Fill Intent Solver (Across / Relay / CCTP):
   - For principal N = amount_usd locked for H = repay_hours (ACT/365, 8760 h/yr):
         F_gross   = N * relayer_fee_bp / 10_000
         C_cap     = N * cost_of_capital_apr * (H / 8760)
         C_rebal   = N * rebalance_cost_bp / 10_000 + rebalance_fixed_usd
         C_reorg   = N * reorg_risk_bp / 10_000
         Pi_op     = F_gross - dest_gas_usd - C_rebal - C_reorg
         Pi_net    = Pi_op - C_cap
         K         = N + dest_gas_usd
         ROE_ann   = (Pi_net / K) * (8760 / H)
         accept    = (Pi_net > min_net_profit_usd) and (ROE_ann >= min_ann_roe)

3. Causal Toxic-vs-Retail RFQ Flow Scorer:
   - Strictly causal filter: fill_ts_s <= current_ts_s (and markout_ts_s <= current_ts_s
     when provided, plus fill_ts_s + markout_horizon_s <= current_ts_s).
   - Recency-weighted shrunk 30s solver markout (negative = adverse/toxic, positive = retail),
     combined with order-size-to-depth ratio and volatility burst ratio into bounded
     toxicity_score in [0, 1], recommended_spread_pad_bp in [0, 50], and reject flag.

4. Causal Stream Replay (`simulate_solver_stream_causal`):
   - Strictly causal event processing with non-decreasing timestamps, delayed 30s markout
     reveal, and active working-capital + inventory cap enforcement.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple, Union

import numpy as np

EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False

BP_DIVISOR = 10_000.0
HOURS_PER_YEAR = 365.0 * 24.0
SECONDS_PER_HOUR = 3_600.0
_EPS = 1e-12

# Venue execution baseline from docs/GROUND_TRUTH.md section 1.1
HL_PERP_TAKER_BP = 4.5
HL_PERP_MAKER_BP = 1.5

DEFAULT_GAS_USD = 0.80
DEFAULT_COMPETITION_LAMBDA = 0.08
DEFAULT_COST_OF_CAPITAL_APR = 0.08
DEFAULT_MIN_ANN_ROE = 0.18
DEFAULT_MAX_TOXIC_MARKOUT_BP = -8.0
DEFAULT_MARKOUT_HORIZON_S = 30.0
MAX_SPREAD_PAD_BP = 50.0

# Canonical action strings (strictly JSON-safe)
ACTION_FILL_DUTCH_AUCTION = "FILL_DUTCH_AUCTION"
ACTION_ACCEPT_BRIDGE_FAST_FILL = "ACCEPT_BRIDGE_FAST_FILL"
ACTION_REJECT_TOXIC_FLOW = "REJECT_TOXIC_FLOW"
ACTION_REJECT_CAPITAL_CAP = "REJECT_CAPITAL_CAP"
ACTION_REJECT_INSUFFICIENT_DEPTH = "REJECT_INSUFFICIENT_DEPTH"
ACTION_REJECT_UNPROFITABLE = "REJECT_UNPROFITABLE"
ACTION_REJECT_ROE_BELOW_HURDLE = "REJECT_ROE_BELOW_HURDLE"
ACTION_REJECT_EXPIRED = "REJECT_EXPIRED"
ACTION_REJECT_STALE_BOOK = "REJECT_STALE_BOOK"

# Canonical flow-toxicity tiers
FLOW_TIER_RETAIL_BENIGN = "RETAIL_BENIGN"
FLOW_TIER_NEUTRAL_MIXED = "NEUTRAL_MIXED"
FLOW_TIER_CAUTIOUS_WIDEN = "CAUTIOUS_WIDEN"
FLOW_TIER_TOXIC_REJECT = "TOXIC_REJECT"


def _json_safe_float(val: Optional[float]) -> Optional[float]:
    """Convert non-finite floats (NaN/Inf) to None for strict JSON safety."""
    if val is None:
        return None
    f = float(val)
    if not math.isfinite(f):
        return None
    return f


def _validate_finite(name: str, val: float) -> float:
    f = float(val)
    if not math.isfinite(f):
        raise ValueError(f"{name} must be finite, got {val!r}")
    return f


def _validate_non_negative(name: str, val: float) -> float:
    f = _validate_finite(name, val)
    if f < 0.0:
        raise ValueError(f"{name} must be >= 0, got {val!r}")
    return f


def _validate_positive(name: str, val: float) -> float:
    f = _validate_finite(name, val)
    if f <= 0.0:
        raise ValueError(f"{name} must be > 0, got {val!r}")
    return f


def _normalize_intent_side(side: str) -> str:
    s = str(side).strip().lower()
    if s in ("sell", "user_sell", "user_sells_base"):
        return "user_sell"
    if s in ("buy", "user_buy", "user_buys_base"):
        return "user_buy"
    raise ValueError(f"Unsupported DutchAuctionIntent side: {side!r} (expected 'user_sell' or 'user_buy')")


# ---------------------------------------------------------------------------
# Reference Protocol Profiles (Offline Research Baselines)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DutchProtocolProfile:
    """Research parameter baseline for an EVM Dutch-auction intent network."""

    name: str
    display_name: str
    chain: str
    block_time_s: float
    avg_gas_usd: float
    default_competition_lambda: float
    default_builder_tip_share: float
    private_bundle_supported: bool
    notes: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "display_name": self.display_name,
            "chain": self.chain,
            "block_time_s": float(self.block_time_s),
            "avg_gas_usd": float(self.avg_gas_usd),
            "default_competition_lambda": float(self.default_competition_lambda),
            "default_builder_tip_share": float(self.default_builder_tip_share),
            "private_bundle_supported": bool(self.private_bundle_supported),
            "notes": self.notes,
        }


@dataclass(frozen=True)
class BridgeProtocolProfile:
    """Research parameter baseline for a cross-chain fast-fill bridge protocol."""

    name: str
    protocol: str
    source_chain: str
    dest_chain: str
    typical_repay_hours: float
    typical_relayer_fee_bp: float
    avg_dest_gas_usd: float
    rebalance_cost_bp: float
    reorg_risk_bp: float
    notes: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "protocol": self.protocol,
            "source_chain": self.source_chain,
            "dest_chain": self.dest_chain,
            "typical_repay_hours": float(self.typical_repay_hours),
            "typical_relayer_fee_bp": float(self.typical_relayer_fee_bp),
            "avg_dest_gas_usd": float(self.avg_dest_gas_usd),
            "rebalance_cost_bp": float(self.rebalance_cost_bp),
            "reorg_risk_bp": float(self.reorg_risk_bp),
            "notes": self.notes,
        }


DUTCH_PROTOCOL_PROFILES: Dict[str, DutchProtocolProfile] = {
    "uniswapx_eth": DutchProtocolProfile(
        name="uniswapx_eth",
        display_name="UniswapX V2 (Ethereum L1)",
        chain="ethereum",
        block_time_s=12.0,
        avg_gas_usd=8.0,
        default_competition_lambda=0.10,
        default_builder_tip_share=0.25,
        private_bundle_supported=True,
        notes="Ethereum L1 Dutch auction with RFQ exclusivity window and PBS builder auction.",
    ),
    "uniswapx_arb": DutchProtocolProfile(
        name="uniswapx_arb",
        display_name="UniswapX (Arbitrum)",
        chain="arbitrum",
        block_time_s=0.25,
        avg_gas_usd=0.25,
        default_competition_lambda=0.08,
        default_builder_tip_share=0.10,
        private_bundle_supported=False,
        notes="Low-gas L2 Dutch auction with fast block cadence.",
    ),
    "uniswapx_base": DutchProtocolProfile(
        name="uniswapx_base",
        display_name="UniswapX (Base)",
        chain="base",
        block_time_s=2.0,
        avg_gas_usd=0.10,
        default_competition_lambda=0.08,
        default_builder_tip_share=0.15,
        private_bundle_supported=True,
        notes="Base OP-stack 2s block cadence Dutch auction.",
    ),
    "1inch_fusion_eth": DutchProtocolProfile(
        name="1inch_fusion_eth",
        display_name="1inch Fusion+ (Ethereum L1)",
        chain="ethereum",
        block_time_s=12.0,
        avg_gas_usd=9.5,
        default_competition_lambda=0.12,
        default_builder_tip_share=0.30,
        private_bundle_supported=True,
        notes="Resolver-whitelist Dutch auction with piecewise decay schedule.",
    ),
    "1inch_fusion_arb": DutchProtocolProfile(
        name="1inch_fusion_arb",
        display_name="1inch Fusion+ (Arbitrum)",
        chain="arbitrum",
        block_time_s=0.25,
        avg_gas_usd=0.30,
        default_competition_lambda=0.09,
        default_builder_tip_share=0.10,
        private_bundle_supported=False,
        notes="Fast L2 Fusion+ resolver auction.",
    ),
    "cow_protocol_eth": DutchProtocolProfile(
        name="cow_protocol_eth",
        display_name="CoW Protocol Batch Auction (Ethereum L1)",
        chain="ethereum",
        block_time_s=12.0,
        avg_gas_usd=6.0,
        default_competition_lambda=0.07,
        default_builder_tip_share=0.20,
        private_bundle_supported=True,
        notes="Batch solver competition with Coincidence-of-Wants surplus capture.",
    ),
}

BRIDGE_PROTOCOL_PROFILES: Dict[str, BridgeProtocolProfile] = {
    "across_arb": BridgeProtocolProfile(
        name="across_arb",
        protocol="across",
        source_chain="ethereum",
        dest_chain="arbitrum",
        typical_repay_hours=2.0,
        typical_relayer_fee_bp=10.0,
        avg_dest_gas_usd=0.15,
        rebalance_cost_bp=1.5,
        reorg_risk_bp=0.5,
        notes="Across V3 optimistic hub bundle repayment (~1-4h).",
    ),
    "across_base": BridgeProtocolProfile(
        name="across_base",
        protocol="across",
        source_chain="ethereum",
        dest_chain="base",
        typical_repay_hours=2.0,
        typical_relayer_fee_bp=12.0,
        avg_dest_gas_usd=0.06,
        rebalance_cost_bp=1.5,
        reorg_risk_bp=0.5,
        notes="Across V3 ETH -> Base destination fast fill.",
    ),
    "across_op": BridgeProtocolProfile(
        name="across_op",
        protocol="across",
        source_chain="ethereum",
        dest_chain="optimism",
        typical_repay_hours=2.0,
        typical_relayer_fee_bp=11.0,
        avg_dest_gas_usd=0.08,
        rebalance_cost_bp=1.5,
        reorg_risk_bp=0.5,
        notes="Across V3 ETH -> Optimism destination fast fill.",
    ),
    "across_hyperevm": BridgeProtocolProfile(
        name="across_hyperevm",
        protocol="across",
        source_chain="arbitrum",
        dest_chain="hyperevm",
        typical_repay_hours=1.5,
        typical_relayer_fee_bp=18.0,
        avg_dest_gas_usd=0.08,
        rebalance_cost_bp=2.0,
        reorg_risk_bp=0.8,
        notes="High-demand Arbitrum -> HyperEVM USDC/ETH fast-fill liquidity corridor.",
    ),
    "relay_base": BridgeProtocolProfile(
        name="relay_base",
        protocol="relay",
        source_chain="arbitrum",
        dest_chain="base",
        typical_repay_hours=0.5,
        typical_relayer_fee_bp=8.0,
        avg_dest_gas_usd=0.06,
        rebalance_cost_bp=1.2,
        reorg_risk_bp=0.6,
        notes="Relay fast L2-to-L2 solver fill with rapid settlement.",
    ),
    "cctp_arb": BridgeProtocolProfile(
        name="cctp_arb",
        protocol="cctp",
        source_chain="ethereum",
        dest_chain="arbitrum",
        typical_repay_hours=0.35,
        typical_relayer_fee_bp=7.0,
        avg_dest_gas_usd=0.15,
        rebalance_cost_bp=0.8,
        reorg_risk_bp=0.2,
        notes="Circle CCTP burn/mint attestation fast-fill advance.",
    ),
}


# ---------------------------------------------------------------------------
# Core Data Models (Frozen, Validated, JSON-Safe)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class L2Book:
    """Normalized L2 order book snapshot (bids descending, asks ascending)."""

    bids: Tuple[Tuple[float, float], ...]
    asks: Tuple[Tuple[float, float], ...]
    venue: str = "hyperliquid"
    timestamp_s: Optional[float] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "venue": self.venue,
            "timestamp_s": _json_safe_float(self.timestamp_s),
            "bids": [[float(px), float(sz)] for px, sz in self.bids],
            "asks": [[float(px), float(sz)] for px, sz in self.asks],
        }


BookLike = Union[L2Book, Mapping[str, Any]]


@dataclass(frozen=True)
class BookWalkResult:
    """Exact finite-depth L2 execution walk result (never mid)."""

    hedge_side: str  # "sell" (walk bids) or "buy" (walk asks)
    requested_base: float
    filled_base: float
    unfilled_base: float
    fully_filled: bool
    vwap: float
    best_px: float
    mid_px: float
    notional_usd: float
    total_side_depth_usd: float
    size_to_depth_ratio: float
    slippage_vs_best_bp: float
    slippage_vs_mid_bp: float
    levels_consumed: int

    def to_dict(self) -> Dict[str, Any]:
        return {
            "hedge_side": self.hedge_side,
            "requested_base": float(self.requested_base),
            "filled_base": float(self.filled_base),
            "unfilled_base": float(self.unfilled_base),
            "fully_filled": bool(self.fully_filled),
            "vwap": float(self.vwap),
            "best_px": float(self.best_px),
            "mid_px": float(self.mid_px),
            "notional_usd": float(self.notional_usd),
            "total_side_depth_usd": float(self.total_side_depth_usd),
            "size_to_depth_ratio": float(self.size_to_depth_ratio),
            "slippage_vs_best_bp": float(self.slippage_vs_best_bp),
            "slippage_vs_mid_bp": float(self.slippage_vs_mid_bp),
            "levels_consumed": int(self.levels_consumed),
        }


@dataclass(frozen=True)
class DutchAuctionIntent:
    """DeFi Dutch-auction swap intent (UniswapX / 1inch Fusion / CoW Protocol).

    Price convention:
      - `side == "user_sell"` (aliases `"sell"`): user sells `size_base` of `symbol`
        for USD quote. Auction price decays downward (`start_price >= end_price > 0`);
        solver buys from user at `P(t)` and hedges by selling into L2 bids.
      - `side == "user_buy"` (aliases `"buy"`): user buys `size_base` of `symbol`
        with USD quote. Auction price rises (`0 < start_price <= end_price`);
        solver sells to user at `P(t)` and hedges by buying from L2 asks.
    """

    intent_id: str
    protocol: str
    symbol: str
    side: str
    size_base: float
    start_price: float
    end_price: float
    start_ts_s: float
    end_ts_s: float
    chain: str = "arbitrum"
    deadline_ts_s: Optional[float] = None
    originator: str = ""
    builder_tip_usd: float = 0.0
    exclusive_filler_s: float = 0.0

    def __post_init__(self) -> None:
        norm_side = _normalize_intent_side(self.side)
        object.__setattr__(self, "side", norm_side)
        _validate_positive("size_base", self.size_base)
        p_start = _validate_positive("start_price", self.start_price)
        p_end = _validate_positive("end_price", self.end_price)
        t_start = _validate_finite("start_ts_s", self.start_ts_s)
        t_end = _validate_finite("end_ts_s", self.end_ts_s)
        if t_end < t_start:
            raise ValueError(f"end_ts_s ({t_end}) must be >= start_ts_s ({t_start})")
        if norm_side == "user_sell" and p_start + _EPS < p_end:
            raise ValueError(
                f"user_sell Dutch auction requires start_price >= end_price, got {p_start} < {p_end}"
            )
        if norm_side == "user_buy" and p_start > p_end + _EPS:
            raise ValueError(
                f"user_buy Dutch auction requires start_price <= end_price, got {p_start} > {p_end}"
            )
        if self.deadline_ts_s is not None:
            t_dead = _validate_finite("deadline_ts_s", self.deadline_ts_s)
            if t_dead < t_end:
                raise ValueError(f"deadline_ts_s ({t_dead}) must be >= end_ts_s ({t_end})")
        _validate_non_negative("builder_tip_usd", self.builder_tip_usd)
        _validate_non_negative("exclusive_filler_s", self.exclusive_filler_s)

    @property
    def effective_deadline_ts_s(self) -> float:
        return float(self.end_ts_s if self.deadline_ts_s is None else self.deadline_ts_s)

    @property
    def hedge_side(self) -> str:
        """Hedge direction on CEX/Hyperliquid perp L2 book."""
        return "sell" if self.side == "user_sell" else "buy"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "intent_id": self.intent_id,
            "protocol": self.protocol,
            "chain": self.chain,
            "symbol": self.symbol,
            "side": self.side,
            "size_base": float(self.size_base),
            "start_price": float(self.start_price),
            "end_price": float(self.end_price),
            "start_ts_s": float(self.start_ts_s),
            "end_ts_s": float(self.end_ts_s),
            "deadline_ts_s": _json_safe_float(self.effective_deadline_ts_s),
            "originator": self.originator,
            "builder_tip_usd": float(self.builder_tip_usd),
            "exclusive_filler_s": float(self.exclusive_filler_s),
        }


@dataclass(frozen=True)
class DutchAuctionPlan:
    """Optimal stopping fill plan for a Dutch-auction swap intent."""

    intent_id: str
    protocol: str
    side: str
    size_base: float
    optimal_fill_ts_s: float
    optimal_quote_price: float
    hedge_vwap: float
    hedge_best_px: float
    hedge_mid_px: float
    hedge_notional_usd: float
    hedge_slippage_vs_mid_bp: float
    levels_consumed: int
    fully_hedged: bool
    gross_edge_usd: float
    hedge_fee_usd: float
    toxicity_pad_usd: float
    gas_usd: float
    builder_tip_usd: float
    net_edge_usd: float
    excess_edge_bp: float
    win_probability: float
    expected_net_profit_usd: float
    breakeven_ts_s: Optional[float]
    analytical_optimal_ts_s: Optional[float]
    should_fill: bool
    reject_reason: Optional[str]
    n_grid_points: int

    def to_dict(self) -> Dict[str, Any]:
        return {
            "intent_id": self.intent_id,
            "protocol": self.protocol,
            "side": self.side,
            "size_base": float(self.size_base),
            "optimal_fill_ts_s": float(self.optimal_fill_ts_s),
            "optimal_quote_price": float(self.optimal_quote_price),
            "hedge_vwap": float(self.hedge_vwap),
            "hedge_best_px": float(self.hedge_best_px),
            "hedge_mid_px": float(self.hedge_mid_px),
            "hedge_notional_usd": float(self.hedge_notional_usd),
            "hedge_slippage_vs_mid_bp": float(self.hedge_slippage_vs_mid_bp),
            "levels_consumed": int(self.levels_consumed),
            "fully_hedged": bool(self.fully_hedged),
            "gross_edge_usd": float(self.gross_edge_usd),
            "hedge_fee_usd": float(self.hedge_fee_usd),
            "toxicity_pad_usd": float(self.toxicity_pad_usd),
            "gas_usd": float(self.gas_usd),
            "builder_tip_usd": float(self.builder_tip_usd),
            "net_edge_usd": float(self.net_edge_usd),
            "excess_edge_bp": float(self.excess_edge_bp),
            "win_probability": float(self.win_probability),
            "expected_net_profit_usd": float(self.expected_net_profit_usd),
            "breakeven_ts_s": _json_safe_float(self.breakeven_ts_s),
            "analytical_optimal_ts_s": _json_safe_float(self.analytical_optimal_ts_s),
            "should_fill": bool(self.should_fill),
            "reject_reason": self.reject_reason,
            "n_grid_points": int(self.n_grid_points),
        }


@dataclass(frozen=True)
class BridgeIntent:
    """Cross-chain fast-fill bridge intent (Across / Relay / CCTP)."""

    intent_id: str
    protocol: str
    source_chain: str
    dest_chain: str
    asset: str
    amount_usd: float
    relayer_fee_bp: float
    repay_hours: float
    dest_gas_usd: float = 0.15
    rebalance_cost_bp: float = 1.5
    rebalance_fixed_usd: float = 0.0
    reorg_risk_bp: float = 0.5
    originator: str = ""
    created_ts_s: float = 0.0
    source_confirmations: int = 1

    def __post_init__(self) -> None:
        _validate_positive("amount_usd", self.amount_usd)
        _validate_non_negative("relayer_fee_bp", self.relayer_fee_bp)
        _validate_positive("repay_hours", self.repay_hours)
        _validate_non_negative("dest_gas_usd", self.dest_gas_usd)
        _validate_non_negative("rebalance_cost_bp", self.rebalance_cost_bp)
        _validate_non_negative("rebalance_fixed_usd", self.rebalance_fixed_usd)
        _validate_non_negative("reorg_risk_bp", self.reorg_risk_bp)
        _validate_finite("created_ts_s", self.created_ts_s)
        if int(self.source_confirmations) < 0:
            raise ValueError(f"source_confirmations must be >= 0, got {self.source_confirmations}")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "intent_id": self.intent_id,
            "protocol": self.protocol,
            "source_chain": self.source_chain,
            "dest_chain": self.dest_chain,
            "asset": self.asset,
            "amount_usd": float(self.amount_usd),
            "relayer_fee_bp": float(self.relayer_fee_bp),
            "repay_hours": float(self.repay_hours),
            "dest_gas_usd": float(self.dest_gas_usd),
            "rebalance_cost_bp": float(self.rebalance_cost_bp),
            "rebalance_fixed_usd": float(self.rebalance_fixed_usd),
            "reorg_risk_bp": float(self.reorg_risk_bp),
            "originator": self.originator,
            "created_ts_s": float(self.created_ts_s),
            "source_confirmations": int(self.source_confirmations),
        }


@dataclass(frozen=True)
class BridgeFillScore:
    """Exact working-capital ROE and net USD profit evaluation for a bridge fast-fill."""

    intent_id: str
    protocol: str
    source_chain: str
    dest_chain: str
    asset: str
    amount_usd: float
    capital_deployed_usd: float
    repay_hours: float
    relayer_fee_bp: float
    gross_fee_usd: float
    capital_cost_usd: float
    dest_gas_usd: float
    rebalance_cost_usd: float
    reorg_haircut_usd: float
    operating_profit_usd: float
    net_profit_usd: float
    net_edge_bp: float
    gross_annualized_roe: float
    annualized_roe: float
    breakeven_repay_hours: float
    cost_of_capital_apr: float
    min_ann_roe: float
    accept: bool
    reject_reason: Optional[str]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "intent_id": self.intent_id,
            "protocol": self.protocol,
            "source_chain": self.source_chain,
            "dest_chain": self.dest_chain,
            "asset": self.asset,
            "amount_usd": float(self.amount_usd),
            "capital_deployed_usd": float(self.capital_deployed_usd),
            "repay_hours": float(self.repay_hours),
            "relayer_fee_bp": float(self.relayer_fee_bp),
            "gross_fee_usd": float(self.gross_fee_usd),
            "capital_cost_usd": float(self.capital_cost_usd),
            "dest_gas_usd": float(self.dest_gas_usd),
            "rebalance_cost_usd": float(self.rebalance_cost_usd),
            "reorg_haircut_usd": float(self.reorg_haircut_usd),
            "operating_profit_usd": float(self.operating_profit_usd),
            "net_profit_usd": float(self.net_profit_usd),
            "net_edge_bp": float(self.net_edge_bp),
            "gross_annualized_roe": float(self.gross_annualized_roe),
            "annualized_roe": float(self.annualized_roe),
            "breakeven_repay_hours": float(self.breakeven_repay_hours),
            "cost_of_capital_apr": float(self.cost_of_capital_apr),
            "min_ann_roe": float(self.min_ann_roe),
            "accept": bool(self.accept),
            "reject_reason": self.reject_reason,
        }


@dataclass(frozen=True)
class OriginatorFillRecord:
    """Historical originator fill record for causal RFQ flow toxicity scoring.

    Sign convention:
      - `markout_30s_bp` is from the solver's perspective:
        negative = adverse selection (toxic arbitrageur),
        positive/near-zero = benign retail flow.
    """

    fill_ts_s: float
    markout_30s_bp: float
    originator: str = ""
    size_to_depth: float = 0.0
    vol_burst_ratio: float = 1.0
    notional_usd: float = 0.0
    markout_ts_s: Optional[float] = None

    def __post_init__(self) -> None:
        _validate_finite("fill_ts_s", self.fill_ts_s)
        _validate_finite("markout_30s_bp", self.markout_30s_bp)
        _validate_non_negative("size_to_depth", self.size_to_depth)
        _validate_non_negative("vol_burst_ratio", self.vol_burst_ratio)
        _validate_non_negative("notional_usd", self.notional_usd)
        if self.markout_ts_s is not None:
            _validate_finite("markout_ts_s", self.markout_ts_s)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "fill_ts_s": float(self.fill_ts_s),
            "markout_30s_bp": float(self.markout_30s_bp),
            "originator": self.originator,
            "size_to_depth": float(self.size_to_depth),
            "vol_burst_ratio": float(self.vol_burst_ratio),
            "notional_usd": float(self.notional_usd),
            "markout_ts_s": _json_safe_float(self.markout_ts_s),
        }


@dataclass(frozen=True)
class ToxicityScore:
    """Strictly causal RFQ flow toxicity assessment."""

    originator: str
    current_ts_s: float
    n_causal_fills: int
    n_future_ignored: int
    raw_weighted_markout_bp: float
    shrunk_markout_bp: float
    adverse_hit_rate: float
    size_to_depth_ratio: float
    vol_burst_ratio: float
    markout_component: float
    size_component: float
    vol_component: float
    toxicity_score: float
    recommended_spread_pad_bp: float
    reject: bool
    flow_tier: str
    reject_reason: Optional[str]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "originator": self.originator,
            "current_ts_s": float(self.current_ts_s),
            "n_causal_fills": int(self.n_causal_fills),
            "n_future_ignored": int(self.n_future_ignored),
            "raw_weighted_markout_bp": float(self.raw_weighted_markout_bp),
            "shrunk_markout_bp": float(self.shrunk_markout_bp),
            "adverse_hit_rate": float(self.adverse_hit_rate),
            "size_to_depth_ratio": float(self.size_to_depth_ratio),
            "vol_burst_ratio": float(self.vol_burst_ratio),
            "markout_component": float(self.markout_component),
            "size_component": float(self.size_component),
            "vol_component": float(self.vol_component),
            "toxicity_score": float(self.toxicity_score),
            "recommended_spread_pad_bp": float(self.recommended_spread_pad_bp),
            "reject": bool(self.reject),
            "flow_tier": self.flow_tier,
            "reject_reason": self.reject_reason,
        }


@dataclass(frozen=True)
class SolverDecision:
    """Unified deterministic solver decision emitted per intent event."""

    intent_id: str
    vertical: str  # "dutch_auction" | "bridge_fast_fill"
    protocol: str
    ts_s: float
    originator: str
    accepted: bool
    action: str
    reject_reason: Optional[str]
    notional_usd: float
    capital_committed_usd: float
    optimal_fill_ts_s: Optional[float]
    quote_price: Optional[float]
    hedge_vwap: Optional[float]
    win_probability: Optional[float]
    net_edge_usd: float
    expected_net_profit_usd: float
    annualized_roe: Optional[float]
    toxicity_score: float
    spread_pad_bp: float
    active_working_capital_usd: float
    active_inventory_usd: float

    def to_dict(self) -> Dict[str, Any]:
        return {
            "intent_id": self.intent_id,
            "vertical": self.vertical,
            "protocol": self.protocol,
            "ts_s": float(self.ts_s),
            "originator": self.originator,
            "accepted": bool(self.accepted),
            "action": self.action,
            "reject_reason": self.reject_reason,
            "notional_usd": float(self.notional_usd),
            "capital_committed_usd": float(self.capital_committed_usd),
            "optimal_fill_ts_s": _json_safe_float(self.optimal_fill_ts_s),
            "quote_price": _json_safe_float(self.quote_price),
            "hedge_vwap": _json_safe_float(self.hedge_vwap),
            "win_probability": _json_safe_float(self.win_probability),
            "net_edge_usd": float(self.net_edge_usd),
            "expected_net_profit_usd": float(self.expected_net_profit_usd),
            "annualized_roe": _json_safe_float(self.annualized_roe),
            "toxicity_score": float(self.toxicity_score),
            "spread_pad_bp": float(self.spread_pad_bp),
            "active_working_capital_usd": float(self.active_working_capital_usd),
            "active_inventory_usd": float(self.active_inventory_usd),
        }


@dataclass(frozen=True)
class SolverStreamConfig:
    """Configuration for strictly causal multi-vertical solver stream simulation."""

    max_working_capital_usd: float = 250_000.0
    max_inventory_usd: float = 100_000.0
    max_single_intent_usd: float = 100_000.0
    max_chain_capital_usd: Optional[float] = None
    hedge_fee_bp: float = HL_PERP_TAKER_BP
    default_gas_usd: float = DEFAULT_GAS_USD
    competition_lambda: float = DEFAULT_COMPETITION_LAMBDA
    builder_tip_share: float = 0.0
    block_time_s: float = 1.0
    latency_s: float = 0.0
    max_book_age_s: Optional[float] = 30.0
    cost_of_capital_apr: float = DEFAULT_COST_OF_CAPITAL_APR
    min_bridge_ann_roe: float = DEFAULT_MIN_ANN_ROE
    min_net_profit_usd: float = 0.0
    min_expected_profit_usd: float = 0.0
    max_toxic_markout_bp: float = DEFAULT_MAX_TOXIC_MARKOUT_BP
    toxicity_reject_threshold: float = 0.75
    markout_horizon_s: float = DEFAULT_MARKOUT_HORIZON_S
    decay_halflife_s: float = 3_600.0
    prior_count: float = 1.0
    dutch_settlement_hold_s: float = 12.0
    hedge_margin_frac: float = 0.20
    apply_toxicity_to_bridge: bool = False

    def __post_init__(self) -> None:
        _validate_positive("max_working_capital_usd", self.max_working_capital_usd)
        _validate_positive("max_inventory_usd", self.max_inventory_usd)
        _validate_positive("max_single_intent_usd", self.max_single_intent_usd)
        if self.max_chain_capital_usd is not None:
            _validate_positive("max_chain_capital_usd", self.max_chain_capital_usd)
        _validate_non_negative("hedge_fee_bp", self.hedge_fee_bp)
        _validate_non_negative("default_gas_usd", self.default_gas_usd)
        _validate_non_negative("competition_lambda", self.competition_lambda)
        tip_s = _validate_finite("builder_tip_share", self.builder_tip_share)
        if not (0.0 <= tip_s < 1.0):
            raise ValueError(f"builder_tip_share must be in [0, 1), got {tip_s}")
        _validate_positive("block_time_s", self.block_time_s)
        _validate_non_negative("latency_s", self.latency_s)
        if self.max_book_age_s is not None:
            _validate_positive("max_book_age_s", self.max_book_age_s)
        _validate_non_negative("cost_of_capital_apr", self.cost_of_capital_apr)
        _validate_finite("min_bridge_ann_roe", self.min_bridge_ann_roe)
        _validate_non_negative("min_net_profit_usd", self.min_net_profit_usd)
        _validate_non_negative("min_expected_profit_usd", self.min_expected_profit_usd)
        mk = _validate_finite("max_toxic_markout_bp", self.max_toxic_markout_bp)
        if mk >= 0.0:
            raise ValueError(f"max_toxic_markout_bp must be strictly negative, got {mk}")
        thr = _validate_finite("toxicity_reject_threshold", self.toxicity_reject_threshold)
        if not (0.0 < thr <= 1.0):
            raise ValueError(f"toxicity_reject_threshold must be in (0, 1], got {thr}")
        _validate_non_negative("markout_horizon_s", self.markout_horizon_s)
        _validate_positive("decay_halflife_s", self.decay_halflife_s)
        _validate_non_negative("prior_count", self.prior_count)
        _validate_non_negative("dutch_settlement_hold_s", self.dutch_settlement_hold_s)
        hm = _validate_finite("hedge_margin_frac", self.hedge_margin_frac)
        if not (0.0 <= hm <= 1.0):
            raise ValueError(f"hedge_margin_frac must be in [0, 1], got {hm}")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "max_working_capital_usd": float(self.max_working_capital_usd),
            "max_inventory_usd": float(self.max_inventory_usd),
            "max_single_intent_usd": float(self.max_single_intent_usd),
            "max_chain_capital_usd": _json_safe_float(self.max_chain_capital_usd),
            "hedge_fee_bp": float(self.hedge_fee_bp),
            "default_gas_usd": float(self.default_gas_usd),
            "competition_lambda": float(self.competition_lambda),
            "builder_tip_share": float(self.builder_tip_share),
            "block_time_s": float(self.block_time_s),
            "latency_s": float(self.latency_s),
            "max_book_age_s": _json_safe_float(self.max_book_age_s),
            "cost_of_capital_apr": float(self.cost_of_capital_apr),
            "min_bridge_ann_roe": float(self.min_bridge_ann_roe),
            "min_net_profit_usd": float(self.min_net_profit_usd),
            "min_expected_profit_usd": float(self.min_expected_profit_usd),
            "max_toxic_markout_bp": float(self.max_toxic_markout_bp),
            "toxicity_reject_threshold": float(self.toxicity_reject_threshold),
            "markout_horizon_s": float(self.markout_horizon_s),
            "decay_halflife_s": float(self.decay_halflife_s),
            "prior_count": float(self.prior_count),
            "dutch_settlement_hold_s": float(self.dutch_settlement_hold_s),
            "hedge_margin_frac": float(self.hedge_margin_frac),
            "apply_toxicity_to_bridge": bool(self.apply_toxicity_to_bridge),
        }


def _resolve_stream_config(
    config: Optional[Union[SolverStreamConfig, Mapping[str, Any]]],
) -> SolverStreamConfig:
    if config is None:
        return SolverStreamConfig()
    if isinstance(config, SolverStreamConfig):
        return config
    if isinstance(config, Mapping):
        valid = set(SolverStreamConfig.__dataclass_fields__.keys())
        unknown = set(config.keys()) - valid
        if unknown:
            raise ValueError(f"Unknown SolverStreamConfig field(s): {sorted(unknown)}")
        return SolverStreamConfig(**dict(config))
    raise TypeError("config must be None, SolverStreamConfig, or a mapping")


# ---------------------------------------------------------------------------
# L2 Order Book Normalization & Finite-Depth Walk (NEVER Mid)
# ---------------------------------------------------------------------------


def _parse_book_levels(levels: Sequence[Any], side_name: str) -> List[Tuple[float, float]]:
    parsed: List[Tuple[float, float]] = []
    for lvl in levels:
        if isinstance(lvl, Mapping):
            px = _validate_positive(f"{side_name}.px", lvl["px"] if "px" in lvl else lvl["price"])
            sz = _validate_non_negative(f"{side_name}.sz", lvl["sz"] if "sz" in lvl else lvl["size"])
        else:
            if len(lvl) < 2:
                raise ValueError(f"{side_name} level must have (price, size), got {lvl!r}")
            px = _validate_positive(f"{side_name}.px", lvl[0])
            sz = _validate_non_negative(f"{side_name}.sz", lvl[1])
        if sz > 0.0:
            parsed.append((px, sz))
    return parsed


def normalize_l2_book(hedge_book: BookLike) -> L2Book:
    """Normalize an L2Book or dict into sorted bids (descending) and asks (ascending)."""
    if isinstance(hedge_book, L2Book):
        raw_bids = hedge_book.bids
        raw_asks = hedge_book.asks
        venue = hedge_book.venue
        ts_s = hedge_book.timestamp_s
    elif isinstance(hedge_book, Mapping):
        if "bids" not in hedge_book or "asks" not in hedge_book:
            raise ValueError("hedge_book mapping must contain 'bids' and 'asks'")
        raw_bids = hedge_book["bids"]
        raw_asks = hedge_book["asks"]
        venue = str(hedge_book.get("venue", "hyperliquid"))
        if "timestamp_s" in hedge_book and hedge_book["timestamp_s"] is not None:
            ts_s = _validate_finite("hedge_book.timestamp_s", hedge_book["timestamp_s"])
        elif "timestamp_ms" in hedge_book and hedge_book["timestamp_ms"] is not None:
            ts_s = _validate_finite("hedge_book.timestamp_ms", hedge_book["timestamp_ms"]) / 1_000.0
        else:
            ts_s = None
    else:
        raise TypeError("hedge_book must be an L2Book or mapping with 'bids' and 'asks'")

    bids = sorted(_parse_book_levels(raw_bids, "bids"), key=lambda x: x[0], reverse=True)
    asks = sorted(_parse_book_levels(raw_asks, "asks"), key=lambda x: x[0])

    if bids and asks and bids[0][0] >= asks[0][0]:
        raise ValueError(
            f"Crossed or locked L2 book rejected: best_bid={bids[0][0]} >= best_ask={asks[0][0]}"
        )
    return L2Book(bids=tuple(bids), asks=tuple(asks), venue=venue, timestamp_s=ts_s)


def walk_l2_book(hedge_book: BookLike, hedge_side: str, size_base: float) -> BookWalkResult:
    """Walk finite-depth L2 book levels sequentially for `size_base` (NEVER fills at mid).

    Parameters
    ----------
    hedge_book:
        `L2Book` or `{"bids": [(px, sz), ...], "asks": [(px, sz), ...]}`.
    hedge_side:
        `"sell"` walks `bids` (descending); `"buy"` walks `asks` (ascending).
    size_base:
        Positive base-asset quantity to hedge.
    """
    side_norm = str(hedge_side).strip().lower()
    if side_norm not in ("sell", "buy"):
        raise ValueError(f"hedge_side must be 'sell' or 'buy', got {hedge_side!r}")
    qty_req = _validate_positive("size_base", size_base)

    book = normalize_l2_book(hedge_book)
    levels = book.bids if side_norm == "sell" else book.asks

    best_bid = book.bids[0][0] if book.bids else 0.0
    best_ask = book.asks[0][0] if book.asks else 0.0
    if best_bid > 0.0 and best_ask > 0.0:
        mid_px = 0.5 * (best_bid + best_ask)
    elif best_bid > 0.0:
        mid_px = best_bid
    elif best_ask > 0.0:
        mid_px = best_ask
    else:
        mid_px = 0.0

    if not levels:
        return BookWalkResult(
            hedge_side=side_norm,
            requested_base=qty_req,
            filled_base=0.0,
            unfilled_base=qty_req,
            fully_filled=False,
            vwap=0.0,
            best_px=0.0,
            mid_px=mid_px,
            notional_usd=0.0,
            total_side_depth_usd=0.0,
            size_to_depth_ratio=1.0,
            slippage_vs_best_bp=0.0,
            slippage_vs_mid_bp=0.0,
            levels_consumed=0,
        )

    best_px = levels[0][0]
    total_side_depth_usd = sum(px * sz for px, sz in levels)

    remaining = qty_req
    filled = 0.0
    notional = 0.0
    levels_consumed = 0

    for px, sz in levels:
        if remaining <= _EPS:
            break
        take = min(remaining, sz)
        if take > 0.0:
            filled += take
            notional += take * px
            remaining -= take
            levels_consumed += 1

    fully_filled = remaining <= 1e-12 * max(1.0, qty_req)
    unfilled = 0.0 if fully_filled else max(0.0, remaining)
    if fully_filled:
        filled = qty_req

    vwap = (notional / filled) if filled > 0.0 else 0.0
    est_order_usd = notional if fully_filled else (qty_req * best_px)
    size_to_depth = (est_order_usd / total_side_depth_usd) if total_side_depth_usd > 0.0 else 1.0

    if vwap > 0.0 and best_px > 0.0:
        if side_norm == "sell":
            slip_best_bp = max(0.0, (best_px - vwap) / best_px * BP_DIVISOR)
            slip_mid_bp = ((mid_px - vwap) / mid_px * BP_DIVISOR) if mid_px > 0.0 else 0.0
        else:
            slip_best_bp = max(0.0, (vwap - best_px) / best_px * BP_DIVISOR)
            slip_mid_bp = ((vwap - mid_px) / mid_px * BP_DIVISOR) if mid_px > 0.0 else 0.0
    else:
        slip_best_bp = 0.0
        slip_mid_bp = 0.0

    return BookWalkResult(
        hedge_side=side_norm,
        requested_base=qty_req,
        filled_base=filled,
        unfilled_base=unfilled,
        fully_filled=fully_filled,
        vwap=vwap,
        best_px=best_px,
        mid_px=mid_px,
        notional_usd=notional,
        total_side_depth_usd=total_side_depth_usd,
        size_to_depth_ratio=size_to_depth,
        slippage_vs_best_bp=slip_best_bp,
        slippage_vs_mid_bp=slip_mid_bp,
        levels_consumed=levels_consumed,
    )


# ---------------------------------------------------------------------------
# Vertical 1: Dutch-Auction Intent Solver Optimization
# ---------------------------------------------------------------------------


def price_dutch_auction_curve(intent: DutchAuctionIntent, block_ts_s: float) -> float:
    """Exact piecewise-linear Dutch-auction limit price at UTC timestamp `block_ts_s`.

    Formula:
        P(t) = P_start - (P_start - P_end) * clamp((t - t_start) / (t_end - t_start), 0, 1)

    For `t <= t_start`, returns exact `start_price`.
    For `t >= t_end`, returns exact `end_price`.
    """
    t = _validate_finite("block_ts_s", block_ts_s)
    duration = intent.end_ts_s - intent.start_ts_s
    if duration <= 0.0:
        return float(intent.start_price if t < intent.start_ts_s else intent.end_price)
    raw_u = (t - intent.start_ts_s) / duration
    u = 0.0 if raw_u <= 0.0 else (1.0 if raw_u >= 1.0 else raw_u)
    return float(intent.start_price - (intent.start_price - intent.end_price) * u)


def _piecewise_positive_linear_integral(e0: float, e1: float, dt: float) -> float:
    """Exact integral of max(0, e(s)) over [0, dt] for affine e(s) from e0 to e1."""
    if dt <= 0.0:
        return 0.0
    if e0 <= 0.0 and e1 <= 0.0:
        return 0.0
    if e0 >= 0.0 and e1 >= 0.0:
        return 0.5 * (e0 + e1) * dt
    if e0 < 0.0 < e1:
        # Crosses zero at fraction f = -e0 / (e1 - e0); positive segment length = dt * (1 - f)
        pos_dt = dt * (e1 / (e1 - e0))
        return 0.5 * e1 * pos_dt
    # e0 > 0 > e1 (included for mathematical completeness)
    pos_dt = dt * (e0 / (e0 - e1))
    return 0.5 * e0 * pos_dt


def optimize_dutch_auction_fill(
    intent: DutchAuctionIntent,
    hedge_book: BookLike,
    hedge_fee_bp: float = HL_PERP_TAKER_BP,
    gas_usd: float = DEFAULT_GAS_USD,
    competition_lambda: float = DEFAULT_COMPETITION_LAMBDA,
    toxicity_pad_bp: float = 0.0,
    *,
    builder_tip_usd: Optional[float] = None,
    builder_tip_share: float = 0.0,
    current_ts_s: Optional[float] = None,
    block_time_s: float = 1.0,
    latency_s: float = 0.0,
    max_book_age_s: Optional[float] = None,
    min_expected_profit_usd: float = 0.0,
    min_net_profit_usd: float = 0.0,
    max_grid_steps: int = 2_000,
) -> DutchAuctionPlan:
    """Solve for optimal Dutch-auction fill timestamp `t*` maximizing `P_win(t) * Net_Edge(t)`.

    Walks finite-depth L2 `hedge_book` (NEVER mid) and integrates exact competing-solver
    survival probability `P_win(t) = exp(-int lambda_comp * excess_edge_bp(s) ds)` across
    discrete block timestamps `[max(start_ts_s, current_ts_s), end_ts_s]`.
    """
    fee_bp = _validate_non_negative("hedge_fee_bp", hedge_fee_bp)
    gas = _validate_non_negative("gas_usd", gas_usd)
    lam = _validate_non_negative("competition_lambda", competition_lambda)
    tox_bp = _validate_non_negative("toxicity_pad_bp", toxicity_pad_bp)
    fixed_tip = _validate_non_negative(
        "builder_tip_usd", intent.builder_tip_usd if builder_tip_usd is None else builder_tip_usd
    )
    tip_share = _validate_finite("builder_tip_share", builder_tip_share)
    if not (0.0 <= tip_share < 1.0):
        raise ValueError(f"builder_tip_share must be in [0, 1), got {tip_share}")
    dt_block = _validate_positive("block_time_s", block_time_s)
    lat = _validate_non_negative("latency_s", latency_s)
    min_ev = _validate_non_negative("min_expected_profit_usd", min_expected_profit_usd)
    min_net = _validate_non_negative("min_net_profit_usd", min_net_profit_usd)
    if int(max_grid_steps) < 1:
        raise ValueError(f"max_grid_steps must be >= 1, got {max_grid_steps}")

    t_now = float(intent.start_ts_s if current_ts_s is None else _validate_finite("current_ts_s", current_ts_s))
    t_start = float(intent.start_ts_s)
    t_end = float(intent.end_ts_s)
    t_dead = intent.effective_deadline_ts_s

    # Expiry gate
    if t_now > t_dead + _EPS:
        return DutchAuctionPlan(
            intent_id=intent.intent_id,
            protocol=intent.protocol,
            side=intent.side,
            size_base=float(intent.size_base),
            optimal_fill_ts_s=t_now,
            optimal_quote_price=price_dutch_auction_curve(intent, t_now),
            hedge_vwap=0.0,
            hedge_best_px=0.0,
            hedge_mid_px=0.0,
            hedge_notional_usd=0.0,
            hedge_slippage_vs_mid_bp=0.0,
            levels_consumed=0,
            fully_hedged=False,
            gross_edge_usd=0.0,
            hedge_fee_usd=0.0,
            toxicity_pad_usd=0.0,
            gas_usd=gas,
            builder_tip_usd=fixed_tip,
            net_edge_usd=0.0,
            excess_edge_bp=0.0,
            win_probability=0.0,
            expected_net_profit_usd=0.0,
            breakeven_ts_s=None,
            analytical_optimal_ts_s=None,
            should_fill=False,
            reject_reason="AUCTION_EXPIRED",
            n_grid_points=0,
        )

    # Normalize book and enforce optional freshness limit (GROUND_TRUTH.md section 6.1)
    book = normalize_l2_book(hedge_book)
    if max_book_age_s is not None:
        max_age = _validate_positive("max_book_age_s", max_book_age_s)
        if book.timestamp_s is not None and (t_now - book.timestamp_s) > max_age + _EPS:
            return DutchAuctionPlan(
                intent_id=intent.intent_id,
                protocol=intent.protocol,
                side=intent.side,
                size_base=float(intent.size_base),
                optimal_fill_ts_s=max(t_now, t_start),
                optimal_quote_price=price_dutch_auction_curve(intent, max(t_now, t_start)),
                hedge_vwap=0.0,
                hedge_best_px=0.0,
                hedge_mid_px=0.0,
                hedge_notional_usd=0.0,
                hedge_slippage_vs_mid_bp=0.0,
                levels_consumed=0,
                fully_hedged=False,
                gross_edge_usd=0.0,
                hedge_fee_usd=0.0,
                toxicity_pad_usd=0.0,
                gas_usd=gas,
                builder_tip_usd=fixed_tip,
                net_edge_usd=0.0,
                excess_edge_bp=0.0,
                win_probability=0.0,
                expected_net_profit_usd=0.0,
                breakeven_ts_s=None,
                analytical_optimal_ts_s=None,
                should_fill=False,
                reject_reason="STALE_HEDGE_BOOK",
                n_grid_points=0,
            )

    # Finite-depth L2 walk (NEVER mid)
    walk = walk_l2_book(book, intent.hedge_side, intent.size_base)
    if not walk.fully_filled or walk.notional_usd <= 0.0:
        t_eval = max(t_now, t_start)
        return DutchAuctionPlan(
            intent_id=intent.intent_id,
            protocol=intent.protocol,
            side=intent.side,
            size_base=float(intent.size_base),
            optimal_fill_ts_s=t_eval,
            optimal_quote_price=price_dutch_auction_curve(intent, t_eval),
            hedge_vwap=float(walk.vwap),
            hedge_best_px=float(walk.best_px),
            hedge_mid_px=float(walk.mid_px),
            hedge_notional_usd=float(walk.notional_usd),
            hedge_slippage_vs_mid_bp=float(walk.slippage_vs_mid_bp),
            levels_consumed=int(walk.levels_consumed),
            fully_hedged=False,
            gross_edge_usd=0.0,
            hedge_fee_usd=0.0,
            toxicity_pad_usd=0.0,
            gas_usd=gas,
            builder_tip_usd=fixed_tip,
            net_edge_usd=0.0,
            excess_edge_bp=0.0,
            win_probability=0.0,
            expected_net_profit_usd=0.0,
            breakeven_ts_s=None,
            analytical_optimal_ts_s=None,
            should_fill=False,
            reject_reason="INSUFFICIENT_HEDGE_DEPTH",
            n_grid_points=0,
        )

    hedge_vwap = walk.vwap
    hedge_notional = walk.notional_usd
    fee_usd = hedge_notional * (fee_bp / BP_DIVISOR)
    tox_usd = hedge_notional * (tox_bp / BP_DIVISOR)
    fixed_costs_usd = fee_usd + tox_usd + gas + fixed_tip

    # Evaluation window [t_0, t_end] (if current_ts_s > t_end but <= deadline, evaluate at t_now)
    t0 = max(t_now, t_start)
    if t0 >= t_end:
        grid = np.array([t0], dtype=np.float64)
    else:
        span = t_end - t0
        n_steps = int(math.ceil(span / dt_block))
        if n_steps <= int(max_grid_steps):
            # Exact discrete block timestamps t0 + k * dt_block, ending strictly at t_end
            pts = [t0 + k * dt_block for k in range(n_steps) if t0 + k * dt_block < t_end - _EPS]
            pts.append(t_end)
            grid = np.array(pts, dtype=np.float64)
        else:
            grid = np.linspace(t0, t_end, int(max_grid_steps) + 1, dtype=np.float64)

    # Vectorized curve pricing across all candidate blocks
    duration = t_end - t_start
    if duration <= 0.0:
        prices = np.where(grid < t_start, intent.start_price, intent.end_price)
    else:
        u = np.clip((grid - t_start) / duration, 0.0, 1.0)
        prices = intent.start_price - (intent.start_price - intent.end_price) * u

    if intent.side == "user_sell":
        gross_arr = intent.size_base * (hedge_vwap - prices)
    else:
        gross_arr = intent.size_base * (prices - hedge_vwap)

    pre_tip_arr = gross_arr - fee_usd - tox_usd - gas
    var_tip_arr = tip_share * np.maximum(0.0, pre_tip_arr - fixed_tip)
    total_tip_arr = fixed_tip + var_tip_arr
    net_edge_arr = pre_tip_arr - total_tip_arr
    signed_edge_bp_arr = (net_edge_arr / hedge_notional) * BP_DIVISOR
    excess_edge_bp_arr = np.maximum(0.0, signed_edge_bp_arr)

    # Exact closed-form break-even time t_be and analytical optimum benchmark
    breakeven_ts: Optional[float] = None
    analytical_opt_ts: Optional[float] = None
    price_decay_abs = abs(intent.start_price - intent.end_price)
    if duration > 0.0 and price_decay_abs > 0.0:
        # Gross edge slope in USD/s on [t_start, t_end]
        gross_slope_usd_per_s = (intent.size_base * price_decay_abs) / duration
        # At break-even, net_edge == 0 <=> gross_edge == fixed_costs_usd
        gross_at_start = (
            intent.size_base * (hedge_vwap - intent.start_price)
            if intent.side == "user_sell"
            else intent.size_base * (intent.start_price - hedge_vwap)
        )
        t_be_raw = t_start + (fixed_costs_usd - gross_at_start) / gross_slope_usd_per_s
        if t_be_raw <= t_end + _EPS:
            breakeven_ts = float(max(t_start, t_be_raw))
            # Net edge slope in bp/s once net_edge > 0 (after proportional builder tip share)
            net_slope_bp_per_s = (
                gross_slope_usd_per_s * (1.0 - tip_share) / hedge_notional
            ) * BP_DIVISOR
            if net_slope_bp_per_s > 0.0:
                if lam <= 0.0:
                    analytical_opt_ts = float(t_end)
                else:
                    tau_star = 1.0 / math.sqrt(lam * net_slope_bp_per_s)
                    analytical_opt_ts = float(min(t_end, max(t0, t_be_raw + tau_star)))

    # Exact piecewise-linear cumulative hazard integration across discrete blocks
    n_pts = int(grid.shape[0])
    cum_hazard = np.zeros(n_pts, dtype=np.float64)
    cum_hazard[0] = lam * float(excess_edge_bp_arr[0]) * lat
    for idx in range(1, n_pts):
        dt = float(grid[idx] - grid[idx - 1])
        area_bp_s = _piecewise_positive_linear_integral(
            float(signed_edge_bp_arr[idx - 1]),
            float(signed_edge_bp_arr[idx]),
            dt,
        )
        cum_hazard[idx] = cum_hazard[idx - 1] + lam * area_bp_s

    p_win_arr = np.exp(-cum_hazard)
    ev_arr = p_win_arr * net_edge_arr

    # Argmax with strict > tolerance so flat ties select the earliest optimal block
    best_idx = 0
    best_ev = float(ev_arr[0])
    for idx in range(1, n_pts):
        v = float(ev_arr[idx])
        if v > best_ev + 1e-12:
            best_ev = v
            best_idx = idx

    best_ts = float(grid[best_idx])
    best_px = float(prices[best_idx])
    best_gross = float(gross_arr[best_idx])
    best_tip = float(total_tip_arr[best_idx])
    best_net = float(net_edge_arr[best_idx])
    best_excess_bp = float(excess_edge_bp_arr[best_idx])
    best_p_win = float(p_win_arr[best_idx])

    should_fill = (best_net > min_net) and (best_ev > min_ev)
    if should_fill:
        reject_reason = None
    elif best_net <= 0.0:
        reject_reason = "UNPROFITABLE_AFTER_COSTS"
    else:
        reject_reason = "BELOW_MIN_PROFIT"

    return DutchAuctionPlan(
        intent_id=intent.intent_id,
        protocol=intent.protocol,
        side=intent.side,
        size_base=float(intent.size_base),
        optimal_fill_ts_s=best_ts,
        optimal_quote_price=best_px,
        hedge_vwap=float(hedge_vwap),
        hedge_best_px=float(walk.best_px),
        hedge_mid_px=float(walk.mid_px),
        hedge_notional_usd=float(hedge_notional),
        hedge_slippage_vs_mid_bp=float(walk.slippage_vs_mid_bp),
        levels_consumed=int(walk.levels_consumed),
        fully_hedged=True,
        gross_edge_usd=best_gross,
        hedge_fee_usd=float(fee_usd),
        toxicity_pad_usd=float(tox_usd),
        gas_usd=float(gas),
        builder_tip_usd=best_tip,
        net_edge_usd=best_net,
        excess_edge_bp=best_excess_bp,
        win_probability=best_p_win,
        expected_net_profit_usd=best_ev,
        breakeven_ts_s=breakeven_ts,
        analytical_optimal_ts_s=analytical_opt_ts,
        should_fill=should_fill,
        reject_reason=reject_reason,
        n_grid_points=n_pts,
    )


# ---------------------------------------------------------------------------
# Vertical 2: Cross-Chain Bridge Fast-Fill Intent Solver
# ---------------------------------------------------------------------------


def score_bridge_fast_fill(
    intent: BridgeIntent,
    cost_of_capital_apr: float = DEFAULT_COST_OF_CAPITAL_APR,
    min_ann_roe: float = DEFAULT_MIN_ANN_ROE,
    *,
    min_net_profit_usd: float = 0.0,
) -> BridgeFillScore:
    """Evaluate exact net USD profit and annualized working-capital ROE for a bridge fast-fill.

    Accounts for:
      1. Instant relayer fee captured (`amount_usd * relayer_fee_bp / 10_000`),
      2. Cost of working capital over `repay_hours` (`amount_usd * cost_of_capital_apr * repay_hours / 8760`),
      3. Destination chain execution gas (`dest_gas_usd`),
      4. Canonical bridge liquidity rebalance cost (`amount_usd * rebalance_cost_bp / 10_000 + rebalance_fixed_usd`),
      5. Source-chain finality / reorg risk haircut (`amount_usd * reorg_risk_bp / 10_000`).

    Returns `BridgeFillScore` with `annualized_roe` (net excess annualized working-capital ROE),
    `net_profit_usd`, `breakeven_repay_hours`, and `accept: bool`.
    """
    r_cap = _validate_non_negative("cost_of_capital_apr", cost_of_capital_apr)
    min_roe = _validate_finite("min_ann_roe", min_ann_roe)
    min_net = _validate_non_negative("min_net_profit_usd", min_net_profit_usd)

    n_usd = float(intent.amount_usd)
    repay_h = float(intent.repay_hours)
    gas_usd = float(intent.dest_gas_usd)

    gross_fee_usd = n_usd * (float(intent.relayer_fee_bp) / BP_DIVISOR)
    capital_cost_usd = n_usd * r_cap * (repay_h / HOURS_PER_YEAR)
    rebalance_cost_usd = n_usd * (float(intent.rebalance_cost_bp) / BP_DIVISOR) + float(
        intent.rebalance_fixed_usd
    )
    reorg_haircut_usd = n_usd * (float(intent.reorg_risk_bp) / BP_DIVISOR)

    operating_profit_usd = gross_fee_usd - gas_usd - rebalance_cost_usd - reorg_haircut_usd
    net_profit_usd = operating_profit_usd - capital_cost_usd
    net_edge_bp = (net_profit_usd / n_usd) * BP_DIVISOR

    capital_deployed_usd = n_usd + gas_usd
    ann_factor = HOURS_PER_YEAR / repay_h
    gross_ann_roe = (operating_profit_usd / capital_deployed_usd) * ann_factor
    net_ann_roe = (net_profit_usd / capital_deployed_usd) * ann_factor

    # Exact closed-form maximum repay_hours that still achieves net_ann_roe >= min_roe
    denom = capital_deployed_usd * min_roe + n_usd * r_cap
    if operating_profit_usd > 0.0 and denom > 0.0:
        breakeven_repay_h = (HOURS_PER_YEAR * operating_profit_usd) / denom
    else:
        breakeven_repay_h = 0.0

    accept = (net_profit_usd > min_net) and (net_ann_roe >= min_roe)
    if accept:
        reject_reason = None
    elif net_profit_usd <= min_net:
        reject_reason = "UNPROFITABLE_AFTER_COSTS"
    else:
        reject_reason = "ROE_BELOW_HURDLE"

    return BridgeFillScore(
        intent_id=intent.intent_id,
        protocol=intent.protocol,
        source_chain=intent.source_chain,
        dest_chain=intent.dest_chain,
        asset=intent.asset,
        amount_usd=n_usd,
        capital_deployed_usd=capital_deployed_usd,
        repay_hours=repay_h,
        relayer_fee_bp=float(intent.relayer_fee_bp),
        gross_fee_usd=gross_fee_usd,
        capital_cost_usd=capital_cost_usd,
        dest_gas_usd=gas_usd,
        rebalance_cost_usd=rebalance_cost_usd,
        reorg_haircut_usd=reorg_haircut_usd,
        operating_profit_usd=operating_profit_usd,
        net_profit_usd=net_profit_usd,
        net_edge_bp=net_edge_bp,
        gross_annualized_roe=gross_ann_roe,
        annualized_roe=net_ann_roe,
        breakeven_repay_hours=breakeven_repay_h,
        cost_of_capital_apr=r_cap,
        min_ann_roe=min_roe,
        accept=accept,
        reject_reason=reject_reason,
    )


# ---------------------------------------------------------------------------
# Vertical 3: Causal Toxic-vs-Retail RFQ Flow Scorer
# ---------------------------------------------------------------------------


def _coerce_fill_record(raw: Union[OriginatorFillRecord, Mapping[str, Any]]) -> OriginatorFillRecord:
    if isinstance(raw, OriginatorFillRecord):
        return raw
    if isinstance(raw, Mapping):
        if "fill_ts_s" not in raw:
            raise ValueError("Originator history entry missing required key 'fill_ts_s'")
        if "markout_30s_bp" not in raw:
            raise ValueError("Originator history entry missing required key 'markout_30s_bp'")
        return OriginatorFillRecord(
            fill_ts_s=float(raw["fill_ts_s"]),
            markout_30s_bp=float(raw["markout_30s_bp"]),
            originator=str(raw.get("originator", "")),
            size_to_depth=float(raw.get("size_to_depth", 0.0)),
            vol_burst_ratio=float(raw.get("vol_burst_ratio", 1.0)),
            notional_usd=float(raw.get("notional_usd", 0.0)),
            markout_ts_s=(
                None if raw.get("markout_ts_s") is None else float(raw["markout_ts_s"])
            ),
        )
    raise TypeError("originator_history entries must be OriginatorFillRecord or mapping")


def classify_rfq_toxicity_causal(
    originator_history: Sequence[Union[OriginatorFillRecord, Mapping[str, Any]]],
    current_ts_s: float,
    max_toxic_markout_bp: float = DEFAULT_MAX_TOXIC_MARKOUT_BP,
    *,
    originator: str = "",
    order_size_to_depth: Optional[float] = None,
    vol_burst_ratio: Optional[float] = None,
    markout_horizon_s: float = 0.0,
    decay_halflife_s: float = 3_600.0,
    prior_count: float = 1.0,
    reject_threshold: float = 0.75,
    max_spread_pad_bp: float = MAX_SPREAD_PAD_BP,
    toxic_size_to_depth: float = 0.50,
    toxic_vol_burst: float = 3.0,
) -> ToxicityScore:
    """Score incoming RFQ/intent flow strictly causally (`fill_ts_s <= current_ts_s`).

    Any record with `fill_ts_s > current_ts_s`, or explicit `markout_ts_s > current_ts_s`,
    or `fill_ts_s + markout_horizon_s > current_ts_s` is strictly excluded (zero lookahead).

    Returns a `ToxicityScore` with:
      - `toxicity_score` in `[0.0, 1.0]`,
      - `recommended_spread_pad_bp` in `[0.0, max_spread_pad_bp]` (default `0..50 bp`),
      - `reject: bool` (True when originator breaches `max_toxic_markout_bp` or combined
        toxicity reaches `reject_threshold`).
    """
    t_now = _validate_finite("current_ts_s", current_ts_s)
    max_mk = _validate_finite("max_toxic_markout_bp", max_toxic_markout_bp)
    if max_mk >= 0.0:
        raise ValueError(f"max_toxic_markout_bp must be strictly negative, got {max_mk}")
    mk_horizon = _validate_non_negative("markout_horizon_s", markout_horizon_s)
    halflife = _validate_positive("decay_halflife_s", decay_halflife_s)
    n0 = _validate_non_negative("prior_count", prior_count)
    rej_thr = _validate_finite("reject_threshold", reject_threshold)
    if not (0.0 < rej_thr <= 1.0):
        raise ValueError(f"reject_threshold must be in (0, 1], got {rej_thr}")
    max_pad = _validate_non_negative("max_spread_pad_bp", max_spread_pad_bp)
    sz_cap = _validate_positive("toxic_size_to_depth", toxic_size_to_depth)
    vol_cap = _validate_finite("toxic_vol_burst", toxic_vol_burst)
    if vol_cap <= 1.0:
        raise ValueError(f"toxic_vol_burst must be > 1.0, got {vol_cap}")

    cur_sz = None if order_size_to_depth is None else _validate_non_negative(
        "order_size_to_depth", order_size_to_depth
    )
    cur_vol = None if vol_burst_ratio is None else _validate_non_negative(
        "vol_burst_ratio", vol_burst_ratio
    )

    causal_recs: List[OriginatorFillRecord] = []
    n_future_ignored = 0
    inferred_orig = originator

    for raw in originator_history:
        rec = _coerce_fill_record(raw)
        if not inferred_orig and rec.originator:
            inferred_orig = rec.originator
        # Strict causal gate: never peek past current_ts_s
        if rec.fill_ts_s > t_now + _EPS:
            n_future_ignored += 1
            continue
        if rec.markout_ts_s is not None and rec.markout_ts_s > t_now + _EPS:
            n_future_ignored += 1
            continue
        if mk_horizon > 0.0 and (rec.fill_ts_s + mk_horizon) > t_now + _EPS:
            n_future_ignored += 1
            continue
        causal_recs.append(rec)

    n_causal = len(causal_recs)
    ln2 = math.log(2.0)

    if n_causal > 0:
        weights = np.array(
            [math.exp(-ln2 * max(0.0, t_now - r.fill_ts_s) / halflife) for r in causal_recs],
            dtype=np.float64,
        )
        markouts = np.array([r.markout_30s_bp for r in causal_recs], dtype=np.float64)
        hist_sz = np.array([r.size_to_depth for r in causal_recs], dtype=np.float64)
        hist_vol = np.array([r.vol_burst_ratio for r in causal_recs], dtype=np.float64)

        w_sum = float(np.sum(weights))
        weighted_mk_sum = float(np.sum(weights * markouts))
        raw_weighted_mk = weighted_mk_sum / w_sum
        shrunk_mk = weighted_mk_sum / (n0 + w_sum)
        adverse_hit_rate = float(np.sum(weights[markouts < 0.0]) / w_sum)
        hist_weighted_sz = float(np.sum(weights * hist_sz) / w_sum)
        latest_idx = int(np.argmax([r.fill_ts_s for r in causal_recs]))
        latest_hist_vol = float(hist_vol[latest_idx])
    else:
        raw_weighted_mk = 0.0
        shrunk_mk = 0.0
        adverse_hit_rate = 0.0
        hist_weighted_sz = 0.0
        latest_hist_vol = 1.0

    # Resolve current vs historical size-to-depth and volatility burst state
    eff_sz = cur_sz if cur_sz is not None else hist_weighted_sz
    eff_vol = cur_vol if cur_vol is not None else latest_hist_vol

    # Three bounded causal components in [0, 1]
    toxic_mag_thr = abs(max_mk)
    adverse_mag = max(0.0, -shrunk_mk)
    s_mk = min(1.0, max(0.0, adverse_mag / toxic_mag_thr))
    s_sz = min(1.0, max(0.0, eff_sz / sz_cap))
    s_vol = min(1.0, max(0.0, (eff_vol - 1.0) / (vol_cap - 1.0)))

    base_score = min(1.0, max(0.0, 0.60 * s_mk + 0.20 * s_sz + 0.20 * s_vol))

    # Hard adverse-markout breach gate (catches toxic originators even on small calm orders)
    breached_markout = (n_causal >= 1) and (shrunk_mk <= max_mk + _EPS)
    if breached_markout:
        overshoot = min(1.0, max(0.0, (adverse_mag - toxic_mag_thr) / toxic_mag_thr))
        tox_score = max(base_score, 0.85 + 0.15 * overshoot)
        reject = True
        reject_reason: Optional[str] = "TOXIC_ADVERSE_MARKOUT"
    else:
        tox_score = base_score
        reject = tox_score >= rej_thr - _EPS
        reject_reason = "TOXIC_COMPOSITE_SCORE" if reject else None

    tox_score = min(1.0, max(0.0, tox_score))
    spread_pad_bp = min(max_pad, max(0.0, max_pad * tox_score))

    if reject:
        flow_tier = FLOW_TIER_TOXIC_REJECT
    elif tox_score < 0.25:
        flow_tier = FLOW_TIER_RETAIL_BENIGN
    elif tox_score < 0.50:
        flow_tier = FLOW_TIER_NEUTRAL_MIXED
    else:
        flow_tier = FLOW_TIER_CAUTIOUS_WIDEN

    return ToxicityScore(
        originator=inferred_orig,
        current_ts_s=t_now,
        n_causal_fills=n_causal,
        n_future_ignored=n_future_ignored,
        raw_weighted_markout_bp=float(raw_weighted_mk),
        shrunk_markout_bp=float(shrunk_mk),
        adverse_hit_rate=float(adverse_hit_rate),
        size_to_depth_ratio=float(eff_sz),
        vol_burst_ratio=float(eff_vol),
        markout_component=float(s_mk),
        size_component=float(s_sz),
        vol_component=float(s_vol),
        toxicity_score=float(tox_score),
        recommended_spread_pad_bp=float(spread_pad_bp),
        reject=bool(reject),
        flow_tier=flow_tier,
        reject_reason=reject_reason,
    )


# ---------------------------------------------------------------------------
# Strictly Causal Multi-Vertical Stream Replay Simulator
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _CapitalLock:
    release_ts_s: float
    working_capital_usd: float
    inventory_usd: float
    chain: str


@dataclass(frozen=True)
class _PendingMarkout:
    available_ts_s: float
    record: OriginatorFillRecord


def _extract_event_ts(event: Mapping[str, Any]) -> float:
    if "ts_s" in event:
        return _validate_finite("event.ts_s", event["ts_s"])
    if "timestamp_s" in event:
        return _validate_finite("event.timestamp_s", event["timestamp_s"])
    if "intent" in event:
        intent = event["intent"]
        if isinstance(intent, DutchAuctionIntent):
            return float(intent.start_ts_s)
        if isinstance(intent, BridgeIntent):
            return float(intent.created_ts_s)
    raise ValueError("Stream event must define 'ts_s' (or 'timestamp_s')")


def _coerce_dutch_intent(raw: Union[DutchAuctionIntent, Mapping[str, Any]]) -> DutchAuctionIntent:
    if isinstance(raw, DutchAuctionIntent):
        return raw
    if isinstance(raw, Mapping):
        return DutchAuctionIntent(**dict(raw))
    raise TypeError("Dutch-auction intent must be DutchAuctionIntent or mapping")


def _coerce_bridge_intent(raw: Union[BridgeIntent, Mapping[str, Any]]) -> BridgeIntent:
    if isinstance(raw, BridgeIntent):
        return raw
    if isinstance(raw, Mapping):
        return BridgeIntent(**dict(raw))
    raise TypeError("Bridge intent must be BridgeIntent or mapping")


def simulate_solver_stream_causal(
    events: Sequence[Mapping[str, Any]],
    config: Optional[Union[SolverStreamConfig, Mapping[str, Any]]] = None,
    *,
    initial_originator_history: Optional[
        Mapping[str, Sequence[Union[OriginatorFillRecord, Mapping[str, Any]]]]
    ] = None,
) -> Dict[str, Any]:
    """Strictly causal stream replay across Dutch-auction and bridge fast-fill intents.

    Guarantees:
      - Non-decreasing UTC timestamps (`ts_s`), raising `ValueError` on time reversal.
      - Zero lookahead: post-fill 30s markouts attached to an event at time `t` are
        held in a pending queue and revealed strictly when `event_ts >= t + markout_horizon_s`.
      - Enforces global working-capital cap (`max_working_capital_usd`), active inventory
        cap (`max_inventory_usd`), optional per-chain cap (`max_chain_capital_usd`), and
        per-intent cap (`max_single_intent_usd`), releasing matured settlement/repay locks
        causally as time advances.
      - Pure function: never mutates caller inputs; returns strictly JSON-safe dict.
    """
    cfg = _resolve_stream_config(config)

    # Copy any pre-existing originator history into isolated per-originator lists
    orig_history: Dict[str, List[OriginatorFillRecord]] = {}
    if initial_originator_history is not None:
        for orig, recs in initial_originator_history.items():
            orig_history[str(orig)] = [_coerce_fill_record(r) for r in recs]

    pending_markouts: List[_PendingMarkout] = []
    active_locks: List[_CapitalLock] = []
    decisions: List[SolverDecision] = []

    prev_ts: Optional[float] = None
    peak_wc_usd = 0.0
    peak_inv_usd = 0.0
    n_markout_observations = 0

    for ev_idx, ev in enumerate(events):
        if not isinstance(ev, Mapping):
            raise TypeError(f"Event at index {ev_idx} must be a mapping")
        ts_s = _extract_event_ts(ev)
        if prev_ts is not None and ts_s + _EPS < prev_ts:
            raise ValueError(
                f"Event timestamps must be non-decreasing: index {ev_idx} has ts_s={ts_s} < prev={prev_ts}"
            )
        prev_ts = ts_s

        # 1. Causally release matured working-capital and inventory locks at ts_s
        active_locks = [lk for lk in active_locks if lk.release_ts_s > ts_s + _EPS]

        # 2. Causally flush pending 30s markout observations whose arrival time <= ts_s
        if pending_markouts:
            still_pending: List[_PendingMarkout] = []
            for pm in pending_markouts:
                if pm.available_ts_s <= ts_s + _EPS:
                    orig_history.setdefault(pm.record.originator, []).append(pm.record)
                    n_markout_observations += 1
                else:
                    still_pending.append(pm)
            pending_markouts = still_pending

        ev_type = str(ev.get("event_type", ev.get("type", ""))).strip().lower()
        if not ev_type and "intent" in ev:
            if isinstance(ev["intent"], DutchAuctionIntent):
                ev_type = "dutch_auction"
            elif isinstance(ev["intent"], BridgeIntent):
                ev_type = "bridge_fast_fill"

        if ev_type == "markout_observation":
            orig = str(ev.get("originator", ""))
            fill_ts = _validate_finite("fill_ts_s", ev.get("fill_ts_s", ts_s))
            if fill_ts > ts_s + _EPS:
                raise ValueError(
                    f"Causal violation in markout_observation: fill_ts_s={fill_ts} > ts_s={ts_s}"
                )
            rec = OriginatorFillRecord(
                fill_ts_s=fill_ts,
                markout_30s_bp=float(ev["markout_30s_bp"]),
                originator=orig,
                size_to_depth=float(ev.get("size_to_depth", 0.0)),
                vol_burst_ratio=float(ev.get("vol_burst_ratio", 1.0)),
                notional_usd=float(ev.get("notional_usd", 0.0)),
                markout_ts_s=ts_s,
            )
            orig_history.setdefault(orig, []).append(rec)
            n_markout_observations += 1
            continue

        used_wc = sum(lk.working_capital_usd for lk in active_locks)
        used_inv = sum(lk.inventory_usd for lk in active_locks)

        if ev_type == "dutch_auction":
            intent = _coerce_dutch_intent(ev["intent"])
            hedge_book = ev["hedge_book"]
            vol_burst = float(ev.get("vol_burst_ratio", 1.0))
            fee_bp = float(ev.get("hedge_fee_bp", cfg.hedge_fee_bp))
            gas_usd = float(ev.get("gas_usd", cfg.default_gas_usd))
            comp_lam = float(ev.get("competition_lambda", cfg.competition_lambda))
            tip_share = float(ev.get("builder_tip_share", cfg.builder_tip_share))
            block_t = float(ev.get("block_time_s", cfg.block_time_s))

            # Walk book up front ONLY to measure order_size_to_depth for causal toxicity scoring
            book_norm = normalize_l2_book(hedge_book)
            book_stale = (
                cfg.max_book_age_s is not None
                and book_norm.timestamp_s is not None
                and (ts_s - book_norm.timestamp_s) > cfg.max_book_age_s + _EPS
            )
            pre_walk = walk_l2_book(book_norm, intent.hedge_side, intent.size_base)

            tox = classify_rfq_toxicity_causal(
                orig_history.get(intent.originator, ()),
                current_ts_s=ts_s,
                max_toxic_markout_bp=cfg.max_toxic_markout_bp,
                originator=intent.originator,
                order_size_to_depth=pre_walk.size_to_depth_ratio,
                vol_burst_ratio=vol_burst,
                markout_horizon_s=cfg.markout_horizon_s,
                decay_halflife_s=cfg.decay_halflife_s,
                prior_count=cfg.prior_count,
                reject_threshold=cfg.toxicity_reject_threshold,
            )

            notional_est = (
                float(pre_walk.notional_usd)
                if pre_walk.notional_usd > 0.0
                else float(intent.size_base * price_dutch_auction_curve(intent, ts_s))
            )

            if tox.reject:
                decisions.append(
                    SolverDecision(
                        intent_id=intent.intent_id,
                        vertical="dutch_auction",
                        protocol=intent.protocol,
                        ts_s=ts_s,
                        originator=intent.originator,
                        accepted=False,
                        action=ACTION_REJECT_TOXIC_FLOW,
                        reject_reason=tox.reject_reason,
                        notional_usd=notional_est,
                        capital_committed_usd=0.0,
                        optimal_fill_ts_s=None,
                        quote_price=None,
                        hedge_vwap=float(pre_walk.vwap) if pre_walk.fully_filled else None,
                        win_probability=0.0,
                        net_edge_usd=0.0,
                        expected_net_profit_usd=0.0,
                        annualized_roe=None,
                        toxicity_score=tox.toxicity_score,
                        spread_pad_bp=tox.recommended_spread_pad_bp,
                        active_working_capital_usd=used_wc,
                        active_inventory_usd=used_inv,
                    )
                )
                continue

            if book_stale:
                decisions.append(
                    SolverDecision(
                        intent_id=intent.intent_id,
                        vertical="dutch_auction",
                        protocol=intent.protocol,
                        ts_s=ts_s,
                        originator=intent.originator,
                        accepted=False,
                        action=ACTION_REJECT_STALE_BOOK,
                        reject_reason="STALE_HEDGE_BOOK",
                        notional_usd=notional_est,
                        capital_committed_usd=0.0,
                        optimal_fill_ts_s=None,
                        quote_price=None,
                        hedge_vwap=None,
                        win_probability=0.0,
                        net_edge_usd=0.0,
                        expected_net_profit_usd=0.0,
                        annualized_roe=None,
                        toxicity_score=tox.toxicity_score,
                        spread_pad_bp=tox.recommended_spread_pad_bp,
                        active_working_capital_usd=used_wc,
                        active_inventory_usd=used_inv,
                    )
                )
                continue

            plan = optimize_dutch_auction_fill(
                intent,
                book_norm,
                hedge_fee_bp=fee_bp,
                gas_usd=gas_usd,
                competition_lambda=comp_lam,
                toxicity_pad_bp=tox.recommended_spread_pad_bp,
                builder_tip_share=tip_share,
                current_ts_s=ts_s,
                block_time_s=block_t,
                latency_s=cfg.latency_s,
                max_book_age_s=cfg.max_book_age_s,
                min_expected_profit_usd=cfg.min_expected_profit_usd,
                min_net_profit_usd=cfg.min_net_profit_usd,
            )

            if not plan.should_fill:
                if plan.reject_reason == "INSUFFICIENT_HEDGE_DEPTH":
                    action = ACTION_REJECT_INSUFFICIENT_DEPTH
                elif plan.reject_reason == "AUCTION_EXPIRED":
                    action = ACTION_REJECT_EXPIRED
                elif plan.reject_reason == "STALE_HEDGE_BOOK":
                    action = ACTION_REJECT_STALE_BOOK
                else:
                    action = ACTION_REJECT_UNPROFITABLE
                decisions.append(
                    SolverDecision(
                        intent_id=intent.intent_id,
                        vertical="dutch_auction",
                        protocol=intent.protocol,
                        ts_s=ts_s,
                        originator=intent.originator,
                        accepted=False,
                        action=action,
                        reject_reason=plan.reject_reason,
                        notional_usd=float(plan.hedge_notional_usd or notional_est),
                        capital_committed_usd=0.0,
                        optimal_fill_ts_s=plan.optimal_fill_ts_s,
                        quote_price=plan.optimal_quote_price,
                        hedge_vwap=plan.hedge_vwap if plan.fully_hedged else None,
                        win_probability=plan.win_probability,
                        net_edge_usd=plan.net_edge_usd,
                        expected_net_profit_usd=0.0,
                        annualized_roe=None,
                        toxicity_score=tox.toxicity_score,
                        spread_pad_bp=tox.recommended_spread_pad_bp,
                        active_working_capital_usd=used_wc,
                        active_inventory_usd=used_inv,
                    )
                )
                continue

            # Working-capital & inventory cap checks (on-chain settlement + hedge margin)
            notional = float(plan.hedge_notional_usd)
            wc_req = notional * (1.0 + cfg.hedge_margin_frac) + gas_usd
            inv_req = notional
            chain_used = sum(lk.working_capital_usd for lk in active_locks if lk.chain == intent.chain)

            cap_breach_reason: Optional[str] = None
            if notional > cfg.max_single_intent_usd + _EPS:
                cap_breach_reason = "EXCEEDS_MAX_SINGLE_INTENT"
            elif used_inv + inv_req > cfg.max_inventory_usd + _EPS:
                cap_breach_reason = "EXCEEDS_MAX_INVENTORY_CAP"
            elif used_wc + wc_req > cfg.max_working_capital_usd + _EPS:
                cap_breach_reason = "EXCEEDS_MAX_WORKING_CAPITAL"
            elif (
                cfg.max_chain_capital_usd is not None
                and chain_used + wc_req > cfg.max_chain_capital_usd + _EPS
            ):
                cap_breach_reason = "EXCEEDS_MAX_CHAIN_CAPITAL"

            if cap_breach_reason is not None:
                decisions.append(
                    SolverDecision(
                        intent_id=intent.intent_id,
                        vertical="dutch_auction",
                        protocol=intent.protocol,
                        ts_s=ts_s,
                        originator=intent.originator,
                        accepted=False,
                        action=ACTION_REJECT_CAPITAL_CAP,
                        reject_reason=cap_breach_reason,
                        notional_usd=notional,
                        capital_committed_usd=0.0,
                        optimal_fill_ts_s=plan.optimal_fill_ts_s,
                        quote_price=plan.optimal_quote_price,
                        hedge_vwap=plan.hedge_vwap,
                        win_probability=plan.win_probability,
                        net_edge_usd=plan.net_edge_usd,
                        expected_net_profit_usd=0.0,
                        annualized_roe=None,
                        toxicity_score=tox.toxicity_score,
                        spread_pad_bp=tox.recommended_spread_pad_bp,
                        active_working_capital_usd=used_wc,
                        active_inventory_usd=used_inv,
                    )
                )
                continue

            # Accept Dutch-auction fill: lock inventory/working capital for settlement window
            release_ts = plan.optimal_fill_ts_s + cfg.dutch_settlement_hold_s
            active_locks.append(
                _CapitalLock(
                    release_ts_s=release_ts,
                    working_capital_usd=wc_req,
                    inventory_usd=inv_req,
                    chain=intent.chain,
                )
            )
            used_wc += wc_req
            used_inv += inv_req
            peak_wc_usd = max(peak_wc_usd, used_wc)
            peak_inv_usd = max(peak_inv_usd, used_inv)

            # Schedule strictly causal future reveal of realized 30s post-fill markout (if provided)
            if "post_fill_markout_30s_bp" in ev and ev["post_fill_markout_30s_bp"] is not None:
                mk_val = _validate_finite("post_fill_markout_30s_bp", ev["post_fill_markout_30s_bp"])
                avail_ts = plan.optimal_fill_ts_s + cfg.markout_horizon_s
                pending_markouts.append(
                    _PendingMarkout(
                        available_ts_s=avail_ts,
                        record=OriginatorFillRecord(
                            fill_ts_s=plan.optimal_fill_ts_s,
                            markout_30s_bp=mk_val,
                            originator=intent.originator,
                            size_to_depth=pre_walk.size_to_depth_ratio,
                            vol_burst_ratio=vol_burst,
                            notional_usd=notional,
                            markout_ts_s=avail_ts,
                        ),
                    )
                )

            decisions.append(
                SolverDecision(
                    intent_id=intent.intent_id,
                    vertical="dutch_auction",
                    protocol=intent.protocol,
                    ts_s=ts_s,
                    originator=intent.originator,
                    accepted=True,
                    action=ACTION_FILL_DUTCH_AUCTION,
                    reject_reason=None,
                    notional_usd=notional,
                    capital_committed_usd=wc_req,
                    optimal_fill_ts_s=plan.optimal_fill_ts_s,
                    quote_price=plan.optimal_quote_price,
                    hedge_vwap=plan.hedge_vwap,
                    win_probability=plan.win_probability,
                    net_edge_usd=plan.net_edge_usd,
                    expected_net_profit_usd=plan.expected_net_profit_usd,
                    annualized_roe=None,
                    toxicity_score=tox.toxicity_score,
                    spread_pad_bp=tox.recommended_spread_pad_bp,
                    active_working_capital_usd=used_wc,
                    active_inventory_usd=used_inv,
                )
            )

        elif ev_type == "bridge_fast_fill":
            b_intent = _coerce_bridge_intent(ev["intent"])
            r_cap = float(ev.get("cost_of_capital_apr", cfg.cost_of_capital_apr))
            min_roe = float(ev.get("min_ann_roe", cfg.min_bridge_ann_roe))

            tox_score_val = 0.0
            tox_pad_val = 0.0
            if cfg.apply_toxicity_to_bridge and b_intent.originator:
                b_tox = classify_rfq_toxicity_causal(
                    orig_history.get(b_intent.originator, ()),
                    current_ts_s=ts_s,
                    max_toxic_markout_bp=cfg.max_toxic_markout_bp,
                    originator=b_intent.originator,
                    vol_burst_ratio=float(ev.get("vol_burst_ratio", 1.0)),
                    markout_horizon_s=cfg.markout_horizon_s,
                    decay_halflife_s=cfg.decay_halflife_s,
                    prior_count=cfg.prior_count,
                    reject_threshold=cfg.toxicity_reject_threshold,
                )
                tox_score_val = b_tox.toxicity_score
                tox_pad_val = b_tox.recommended_spread_pad_bp
                if b_tox.reject:
                    decisions.append(
                        SolverDecision(
                            intent_id=b_intent.intent_id,
                            vertical="bridge_fast_fill",
                            protocol=b_intent.protocol,
                            ts_s=ts_s,
                            originator=b_intent.originator,
                            accepted=False,
                            action=ACTION_REJECT_TOXIC_FLOW,
                            reject_reason=b_tox.reject_reason,
                            notional_usd=float(b_intent.amount_usd),
                            capital_committed_usd=0.0,
                            optimal_fill_ts_s=None,
                            quote_price=None,
                            hedge_vwap=None,
                            win_probability=None,
                            net_edge_usd=0.0,
                            expected_net_profit_usd=0.0,
                            annualized_roe=None,
                            toxicity_score=tox_score_val,
                            spread_pad_bp=tox_pad_val,
                            active_working_capital_usd=used_wc,
                            active_inventory_usd=used_inv,
                        )
                    )
                    continue

            score = score_bridge_fast_fill(
                b_intent,
                cost_of_capital_apr=r_cap,
                min_ann_roe=min_roe,
                min_net_profit_usd=cfg.min_net_profit_usd,
            )

            if not score.accept:
                action = (
                    ACTION_REJECT_ROE_BELOW_HURDLE
                    if score.reject_reason == "ROE_BELOW_HURDLE"
                    else ACTION_REJECT_UNPROFITABLE
                )
                decisions.append(
                    SolverDecision(
                        intent_id=b_intent.intent_id,
                        vertical="bridge_fast_fill",
                        protocol=b_intent.protocol,
                        ts_s=ts_s,
                        originator=b_intent.originator,
                        accepted=False,
                        action=action,
                        reject_reason=score.reject_reason,
                        notional_usd=float(b_intent.amount_usd),
                        capital_committed_usd=0.0,
                        optimal_fill_ts_s=None,
                        quote_price=None,
                        hedge_vwap=None,
                        win_probability=None,
                        net_edge_usd=score.net_profit_usd,
                        expected_net_profit_usd=0.0,
                        annualized_roe=score.annualized_roe,
                        toxicity_score=tox_score_val,
                        spread_pad_bp=tox_pad_val,
                        active_working_capital_usd=used_wc,
                        active_inventory_usd=used_inv,
                    )
                )
                continue

            # Working-capital cap enforcement across overlapping canonical settlement windows
            wc_req = float(score.capital_deployed_usd)
            chain_used = sum(
                lk.working_capital_usd for lk in active_locks if lk.chain == b_intent.dest_chain
            )
            cap_reason: Optional[str] = None
            if b_intent.amount_usd > cfg.max_single_intent_usd + _EPS:
                cap_reason = "EXCEEDS_MAX_SINGLE_INTENT"
            elif used_wc + wc_req > cfg.max_working_capital_usd + _EPS:
                cap_reason = "EXCEEDS_MAX_WORKING_CAPITAL"
            elif (
                cfg.max_chain_capital_usd is not None
                and chain_used + wc_req > cfg.max_chain_capital_usd + _EPS
            ):
                cap_reason = "EXCEEDS_MAX_CHAIN_CAPITAL"

            if cap_reason is not None:
                decisions.append(
                    SolverDecision(
                        intent_id=b_intent.intent_id,
                        vertical="bridge_fast_fill",
                        protocol=b_intent.protocol,
                        ts_s=ts_s,
                        originator=b_intent.originator,
                        accepted=False,
                        action=ACTION_REJECT_CAPITAL_CAP,
                        reject_reason=cap_reason,
                        notional_usd=float(b_intent.amount_usd),
                        capital_committed_usd=0.0,
                        optimal_fill_ts_s=None,
                        quote_price=None,
                        hedge_vwap=None,
                        win_probability=None,
                        net_edge_usd=score.net_profit_usd,
                        expected_net_profit_usd=0.0,
                        annualized_roe=score.annualized_roe,
                        toxicity_score=tox_score_val,
                        spread_pad_bp=tox_pad_val,
                        active_working_capital_usd=used_wc,
                        active_inventory_usd=used_inv,
                    )
                )
                continue

            repay_ts = ts_s + float(b_intent.repay_hours) * SECONDS_PER_HOUR
            active_locks.append(
                _CapitalLock(
                    release_ts_s=repay_ts,
                    working_capital_usd=wc_req,
                    inventory_usd=0.0,
                    chain=b_intent.dest_chain,
                )
            )
            used_wc += wc_req
            peak_wc_usd = max(peak_wc_usd, used_wc)

            decisions.append(
                SolverDecision(
                    intent_id=b_intent.intent_id,
                    vertical="bridge_fast_fill",
                    protocol=b_intent.protocol,
                    ts_s=ts_s,
                    originator=b_intent.originator,
                    accepted=True,
                    action=ACTION_ACCEPT_BRIDGE_FAST_FILL,
                    reject_reason=None,
                    notional_usd=float(b_intent.amount_usd),
                    capital_committed_usd=wc_req,
                    optimal_fill_ts_s=ts_s,
                    quote_price=None,
                    hedge_vwap=None,
                    win_probability=1.0,
                    net_edge_usd=score.net_profit_usd,
                    expected_net_profit_usd=score.net_profit_usd,
                    annualized_roe=score.annualized_roe,
                    toxicity_score=tox_score_val,
                    spread_pad_bp=tox_pad_val,
                    active_working_capital_usd=used_wc,
                    active_inventory_usd=used_inv,
                )
            )

        else:
            raise ValueError(
                f"Unsupported event_type at index {ev_idx}: {ev_type!r} "
                "(expected 'dutch_auction', 'bridge_fast_fill', or 'markout_observation')"
            )

    # Aggregate deterministic JSON-safe summary
    n_intents = len(decisions)
    n_dutch = sum(1 for d in decisions if d.vertical == "dutch_auction")
    n_dutch_filled = sum(
        1 for d in decisions if d.vertical == "dutch_auction" and d.accepted
    )
    n_bridge = sum(1 for d in decisions if d.vertical == "bridge_fast_fill")
    n_bridge_accepted = sum(
        1 for d in decisions if d.vertical == "bridge_fast_fill" and d.accepted
    )
    n_rejected_toxic = sum(1 for d in decisions if d.action == ACTION_REJECT_TOXIC_FLOW)
    n_rejected_cap = sum(1 for d in decisions if d.action == ACTION_REJECT_CAPITAL_CAP)
    n_rejected_depth = sum(
        1 for d in decisions if d.action == ACTION_REJECT_INSUFFICIENT_DEPTH
    )

    dutch_ev_usd = sum(
        d.expected_net_profit_usd
        for d in decisions
        if d.vertical == "dutch_auction" and d.accepted
    )
    bridge_pnl_usd = sum(
        d.expected_net_profit_usd
        for d in decisions
        if d.vertical == "bridge_fast_fill" and d.accepted
    )
    total_ev_usd = dutch_ev_usd + bridge_pnl_usd
    accepted_notional_usd = sum(d.notional_usd for d in decisions if d.accepted)

    bridge_roes = [
        d.annualized_roe
        for d in decisions
        if d.vertical == "bridge_fast_fill" and d.accepted and d.annualized_roe is not None
    ]
    mean_bridge_roe = float(np.mean(bridge_roes)) if bridge_roes else 0.0

    final_wc = sum(lk.working_capital_usd for lk in active_locks)
    final_inv = sum(lk.inventory_usd for lk in active_locks)

    originator_stats: Dict[str, Dict[str, Any]] = {}
    for orig, recs in sorted(orig_history.items()):
        if not recs:
            continue
        mks = [r.markout_30s_bp for r in recs]
        originator_stats[orig] = {
            "n_observed_markouts": len(recs),
            "mean_markout_30s_bp": float(np.mean(mks)),
            "min_markout_30s_bp": float(np.min(mks)),
            "max_markout_30s_bp": float(np.max(mks)),
        }

    return {
        "config": cfg.to_dict(),
        "decisions": [d.to_dict() for d in decisions],
        "originator_stats": originator_stats,
        "summary": {
            "n_events": len(events),
            "n_intents": n_intents,
            "n_markout_observations": n_markout_observations,
            "n_dutch_intents": n_dutch,
            "n_dutch_filled": n_dutch_filled,
            "dutch_fill_rate": (n_dutch_filled / n_dutch) if n_dutch > 0 else 0.0,
            "n_bridge_intents": n_bridge,
            "n_bridge_accepted": n_bridge_accepted,
            "bridge_accept_rate": (n_bridge_accepted / n_bridge) if n_bridge > 0 else 0.0,
            "n_rejected_toxic": n_rejected_toxic,
            "n_rejected_capital_cap": n_rejected_cap,
            "n_rejected_insufficient_depth": n_rejected_depth,
            "dutch_expected_net_profit_usd": float(dutch_ev_usd),
            "bridge_net_profit_usd": float(bridge_pnl_usd),
            "total_expected_net_profit_usd": float(total_ev_usd),
            "total_accepted_notional_usd": float(accepted_notional_usd),
            "mean_accepted_bridge_ann_roe": float(mean_bridge_roe),
            "peak_working_capital_usd": float(peak_wc_usd),
            "peak_inventory_usd": float(peak_inv_usd),
            "final_working_capital_usd": float(final_wc),
            "final_inventory_usd": float(final_inv),
            "peak_working_capital_utilization": float(peak_wc_usd / cfg.max_working_capital_usd),
            "peak_inventory_utilization": float(peak_inv_usd / cfg.max_inventory_usd),
        },
    }


# ---------------------------------------------------------------------------
# Wave 29-A Opt-In: Liquidity-Aware Dynamic Beam-Search Route Scorer &
# Clean-Backrun-Only / CoW Coincidence-of-Wants Surplus Verifier (Hard Line 1)
# ---------------------------------------------------------------------------

DRIFT_PROGRAM_ID: str = "dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH"
_BLOCKED_DRIFT_IDS: FrozenSet[str] = frozenset(
    {
        "drift",
        "drift_v2",
        "driftv2",
        "drift-v2",
        "drift_protocol",
        "driftprotocol",
        DRIFT_PROGRAM_ID.lower(),
    }
)

BEAM_WIDTH_MIN: int = 1
BEAM_WIDTH_MAX: int = 16
BEAM_WIDTH_DEFAULT: int = 4
BEAM_DEFAULT_SLIPPAGE_BPS: int = 2
BPS_DENOM_INT: int = 10_000
HARD_LINE_1_POLICY: str = "CLEAN_BACKRUN_AND_COW_ONLY_ZERO_SANDWICH_FRONTRUN"

VALID_CLEAN_MODES: FrozenSet[str] = frozenset({"clean_backrun", "cow_batch"})
FORBIDDEN_PREDATORY_ROLES: FrozenSet[str] = frozenset(
    {"solver_frontrun", "solver_sandwich", "frontrun", "sandwich"}
)
VALID_PARTICIPANT_ROLES: FrozenSet[str] = frozenset(
    {
        "user_order",
        "solver_backrun",
        "solver_cow_settlement",
        "solver_frontrun",
        "solver_sandwich",
        "frontrun",
        "sandwich",
    }
)


class DriftBlockedError(ValueError):
    """Raised fail-closed whenever a blocked Drift venue, pool, or program appears in solver routing."""


def _w29_tokenize_alnum(raw: str) -> Tuple[str, ...]:
    tokens: List[str] = []
    buf: List[str] = []
    for ch in raw.lower():
        if ch.isalnum():
            buf.append(ch)
        elif buf:
            tokens.append("".join(buf))
            buf.clear()
    if buf:
        tokens.append("".join(buf))
    return tuple(tokens)


def is_drift_blocked(value: Any) -> bool:
    if value is None or not isinstance(value, str):
        return False
    norm = value.strip().lower()
    if not norm:
        return False
    if norm in _BLOCKED_DRIFT_IDS or DRIFT_PROGRAM_ID.lower() in norm:
        return True
    return any(tok in ("drift", "driftv2", "driftprotocol") for tok in _w29_tokenize_alnum(norm))


def assert_not_drift(*values: Any, context: str = "intent_rfq_solver") -> None:
    for val in values:
        if is_drift_blocked(val):
            raise DriftBlockedError(f"DRIFT_PROTOCOL_BLOCKED ({context}): rejected {val!r}")


def _w29_require_int(
    value: Any,
    name: str,
    *,
    min_value: Optional[int] = None,
    max_value: Optional[int] = None,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an exact int (not bool/float/NaN), got {value!r}")
    if min_value is not None and value < min_value:
        raise ValueError(f"{name} must be >= {min_value}, got {value}")
    if max_value is not None and value > max_value:
        raise ValueError(f"{name} must be <= {max_value}, got {value}")
    return value


def _w29_require_finite_nonneg_number(value: Any, name: str) -> float:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{name} must be a finite non-negative number, got {value!r}")
    if hasattr(value, "is_finite"):
        if not value.is_finite():
            raise ValueError(f"{name} must be finite, got {value!r}")
        fv = float(value)
    else:
        try:
            fv = float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{name} must be numeric, got {value!r}") from exc
    if not math.isfinite(fv) or fv < 0.0:
        raise ValueError(f"{name} must be finite and >= 0, got {value!r}")
    return fv


@dataclass(frozen=True)
class BeamRouteHopOption:
    """Candidate liquidity pool hop for bounded dynamic beam-search routing."""

    pool_id: str
    venue: str
    token_in: str = ""
    token_out: str = ""
    liquidity_units: int = 0
    fee_bp: int = 0
    program_id: str = ""
    payload: Any = None

    def __post_init__(self) -> None:
        if not isinstance(self.pool_id, str) or not self.pool_id.strip():
            raise ValueError("BeamRouteHopOption.pool_id must be non-empty")
        if not isinstance(self.venue, str) or not self.venue.strip():
            raise ValueError("BeamRouteHopOption.venue must be non-empty")
        assert_not_drift(self.pool_id, self.venue, self.program_id, context="BeamRouteHopOption")
        _w29_require_int(self.liquidity_units, "liquidity_units", min_value=0)
        _w29_require_int(self.fee_bp, "fee_bp", min_value=0, max_value=BPS_DENOM_INT - 1)


@dataclass(frozen=True)
class BeamRouteScore:
    """Deterministic winning route from liquidity-aware dynamic beam search."""

    hops: Tuple[Any, ...]
    pool_ids: Tuple[str, ...]
    amount_in: int
    expected_out: int
    net_surplus_units: int
    bottleneck_liquidity: int
    beam_width: int
    slippage_bps: int
    quotes_evaluated: int
    drift_excluded: int
    execution_mode: str = EXECUTION_MODE
    live_order_capable: bool = LIVE_ORDER_CAPABLE

    def to_dict(self) -> Dict[str, Any]:
        return {
            "pool_ids": list(self.pool_ids),
            "hop_count": len(self.pool_ids),
            "amount_in": int(self.amount_in),
            "expected_out": int(self.expected_out),
            "net_surplus_units": int(self.net_surplus_units),
            "bottleneck_liquidity": int(self.bottleneck_liquidity),
            "beam_width": int(self.beam_width),
            "slippage_bps": int(self.slippage_bps),
            "quotes_evaluated": int(self.quotes_evaluated),
            "drift_excluded": int(self.drift_excluded),
            "execution_mode": self.execution_mode,
            "live_order_capable": bool(self.live_order_capable),
        }


def _extract_beam_hop_fields(hop: Any) -> Tuple[str, str, str, int, str, str]:
    if isinstance(hop, BeamRouteHopOption):
        return (
            hop.pool_id,
            hop.venue,
            hop.program_id,
            hop.liquidity_units,
            hop.token_in,
            hop.token_out,
        )
    if isinstance(hop, Mapping):
        pid = str(hop.get("pool_id") or hop.get("id") or "")
        venue = str(hop.get("venue") or hop.get("protocol") or "")
        prog_id = str(hop.get("program_id") or "")
        liq_raw = hop.get("liquidity_units", hop.get("liquidity", 0))
        tin = str(hop.get("token_in") or "")
        tout = str(hop.get("token_out") or "")
    else:
        pid = str(getattr(hop, "pool_id", "") or getattr(hop, "id", "") or "")
        venue = str(getattr(hop, "venue", "") or getattr(hop, "protocol", "") or "")
        prog_id = str(getattr(hop, "program_id", "") or "")
        liq_raw = getattr(hop, "liquidity_units", getattr(hop, "liquidity", 0))
        tin = str(getattr(hop, "token_in", "") or "")
        tout = str(getattr(hop, "token_out", "") or "")

    if not pid:
        raise ValueError(f"beam hop missing non-empty pool_id: {hop!r}")
    liq = _w29_require_int(liq_raw, "liquidity_units", min_value=0)
    return pid, venue, prog_id, liq, tin, tout


def score_liquidity_aware_beam_routes(
    options_by_hop: Sequence[Sequence[Any]],
    amount_in: int,
    quote_fn: Callable[[Any, int], Optional[int]],
    *,
    beam_width: int = BEAM_WIDTH_DEFAULT,
    slippage_bps: int = BEAM_DEFAULT_SLIPPAGE_BPS,
    strict_drift_error: bool = False,
) -> Optional[BeamRouteScore]:
    """Bounded liquidity-aware dynamic beam-search route scorer (exact integer floor haircuts).

    Enforces:
      - Beam width clamped to ``[1, 16]`` (bounded expansion, never Cartesian explosion).
      - Hard Drift exclusion across pool_id, venue, and program_id.
      - Distinct ``pool_id`` across every leg of a route + token continuity.
      - Exact integer floor per-hop slippage haircut ``(q_out * (10000 - slippage_bps)) // 10000``.
      - Deterministic ranking: highest expected_out, then highest bottleneck liquidity, then pool_ids.
    """
    amt_in = _w29_require_int(amount_in, "amount_in", min_value=1)
    raw_width = _w29_require_int(beam_width, "beam_width", min_value=BEAM_WIDTH_MIN)
    eff_width = min(BEAM_WIDTH_MAX, raw_width)
    slip_bps = _w29_require_int(slippage_bps, "slippage_bps", min_value=0, max_value=BPS_DENOM_INT - 1)
    if not callable(quote_fn):
        raise TypeError("quote_fn must be callable")
    if not options_by_hop or any(len(opts) == 0 for opts in options_by_hop):
        return None

    beam: List[Tuple[Tuple[Any, ...], Tuple[str, ...], int, Optional[int], str]] = [
        ((), (), amt_in, None, "")
    ]
    quotes_evaluated = 0
    drift_excluded = 0

    for hop_idx, hop_opts in enumerate(options_by_hop):
        next_beam: List[Tuple[Tuple[Any, ...], Tuple[str, ...], int, Optional[int], str]] = []
        for partial_hops, partial_pids, cur_amt, bottleneck_liq, last_tok in beam:
            for hop in hop_opts:
                pid, venue, prog_id, hop_liq, tin, tout = _extract_beam_hop_fields(hop)
                if is_drift_blocked(pid) or is_drift_blocked(venue) or is_drift_blocked(prog_id):
                    drift_excluded += 1
                    if strict_drift_error:
                        raise DriftBlockedError(
                            f"DRIFT_PROTOCOL_BLOCKED (beam hop {hop_idx}): "
                            f"pool_id={pid!r}, venue={venue!r}, program_id={prog_id!r}"
                        )
                    continue
                if pid in partial_pids:
                    continue
                if last_tok and tin and tin != last_tok:
                    continue

                quotes_evaluated += 1
                raw_out = quote_fn(hop, cur_amt)
                if raw_out is None:
                    continue
                q_out = _w29_require_int(raw_out, f"quote_fn(hop_{hop_idx})", min_value=0)
                if q_out <= 0:
                    continue
                haircut_out = (q_out * (BPS_DENOM_INT - slip_bps)) // BPS_DENOM_INT
                if haircut_out <= 0:
                    continue
                new_liq = hop_liq if bottleneck_liq is None else min(bottleneck_liq, hop_liq)
                next_beam.append(
                    (
                        partial_hops + (hop,),
                        partial_pids + (pid,),
                        haircut_out,
                        new_liq,
                        tout,
                    )
                )

        if not next_beam:
            return None
        next_beam.sort(key=lambda item: (-item[2], -(item[3] or 0), item[1]))
        beam = next_beam[:eff_width]

    win_hops, win_pids, win_out, win_liq, _ = beam[0]
    return BeamRouteScore(
        hops=win_hops,
        pool_ids=win_pids,
        amount_in=amt_in,
        expected_out=win_out,
        net_surplus_units=win_out - amt_in,
        bottleneck_liquidity=0 if win_liq is None else win_liq,
        beam_width=eff_width,
        slippage_bps=slip_bps,
        quotes_evaluated=quotes_evaluated,
        drift_excluded=drift_excluded,
    )


@dataclass(frozen=True)
class BundleTxParticipant:
    """Normalized bundle / batch participant for Hard Line 1 clean-backrun & CoW surplus verification."""

    tx_index: int
    actor_role: str
    venue: str = ""
    program_id: str = ""
    token_in: str = ""
    token_out: str = ""
    amount_in: int = 0
    amount_out: int = 0
    limit_min_out: int = 0
    amm_reference_out: int = 0

    def __post_init__(self) -> None:
        _w29_require_int(self.tx_index, "tx_index", min_value=0)
        role = str(self.actor_role).strip().lower()
        if role not in VALID_PARTICIPANT_ROLES:
            raise ValueError(
                f"actor_role must be one of {sorted(VALID_PARTICIPANT_ROLES)}, got {self.actor_role!r}"
            )
        object.__setattr__(self, "actor_role", role)
        _w29_require_int(self.amount_in, "amount_in", min_value=0)
        _w29_require_int(self.amount_out, "amount_out", min_value=0)
        _w29_require_int(self.limit_min_out, "limit_min_out", min_value=0)
        _w29_require_int(self.amm_reference_out, "amm_reference_out", min_value=0)


def verify_clean_backrun_and_cow_surplus(
    *,
    mode: str,
    participants: Sequence[BundleTxParticipant],
    user_price_impact_caused_bp: Any = 0,
) -> Dict[str, Any]:
    """Hard Line 1 clean-backrun-only & CoW Coincidence-of-Wants surplus verifier (exact integer math).

    Guarantees:
      - Zero sandwiching, zero frontrunning, zero predatory user impact (`Hard Line 1`).
      - Hard Drift exclusion across all participant venues & program IDs.
      - In ``clean_backrun`` mode: every solver tx sits strictly AFTER the last ``user_order`` tx,
        causing 0 bp adverse user impact, and every user clears ``>= max(limit_min_out, amm_reference_out)``.
      - In ``cow_batch`` mode: >= 2 opposing user orders clear with exact token conservation
        (no phantom token creation), non-negative individual user surplus vs limit & AMM reference,
        and strictly positive aggregate CoW surplus.
    """
    m = str(mode).strip().lower()
    if m not in VALID_CLEAN_MODES:
        raise ValueError(f"mode must be one of {sorted(VALID_CLEAN_MODES)}, got {mode!r}")
    impact_bp = _w29_require_finite_nonneg_number(user_price_impact_caused_bp, "user_price_impact_caused_bp")
    if not participants:
        raise ValueError("participants must be non-empty")

    parts: List[BundleTxParticipant] = []
    seen_indices: set[int] = set()
    for p in participants:
        if not isinstance(p, BundleTxParticipant):
            raise TypeError(f"participant must be BundleTxParticipant, got {type(p).__name__}")
        if p.tx_index in seen_indices:
            raise ValueError(f"duplicate tx_index in bundle: {p.tx_index}")
        seen_indices.add(p.tx_index)
        parts.append(p)
    parts.sort(key=lambda item: item.tx_index)

    blockers: List[str] = []
    drift_detected = False
    frontrun_detected = False
    sandwich_detected = False

    for p in parts:
        if is_drift_blocked(p.venue) or is_drift_blocked(p.program_id):
            drift_detected = True
        if p.actor_role in FORBIDDEN_PREDATORY_ROLES:
            if "sandwich" in p.actor_role:
                sandwich_detected = True
            if "frontrun" in p.actor_role:
                frontrun_detected = True
            blockers.append("HARD_LINE_1_PREDATORY_ROLE_FORBIDDEN")

    if drift_detected:
        blockers.append("DRIFT_PROTOCOL_FORBIDDEN")
    if impact_bp > 0.0:
        blockers.append("ADVERSE_USER_IMPACT_FORBIDDEN")

    users = [p for p in parts if p.actor_role == "user_order"]
    solvers = [p for p in parts if p.actor_role != "user_order"]

    if not users:
        blockers.append("MISSING_USER_ORDER")

    user_surplus_by_tx: Dict[str, int] = {}
    total_cow_surplus = 0

    for u in users:
        ref_floor = max(u.limit_min_out, u.amm_reference_out)
        surplus = u.amount_out - ref_floor
        user_surplus_by_tx[str(u.tx_index)] = int(surplus)
        if u.amount_out < u.limit_min_out:
            blockers.append("USER_LIMIT_VIOLATED")
        elif u.amm_reference_out > 0 and u.amount_out < u.amm_reference_out:
            blockers.append("USER_EXECUTION_DEGRADED_VS_AMM")
        if u.amm_reference_out > 0:
            total_cow_surplus += u.amount_out - u.amm_reference_out

    if m == "clean_backrun":
        if not solvers:
            blockers.append("MISSING_SOLVER_BACKRUN")
        elif users:
            min_user_idx = min(u.tx_index for u in users)
            max_user_idx = max(u.tx_index for u in users)
            before_user = [s for s in solvers if s.tx_index < min_user_idx]
            after_user = [s for s in solvers if s.tx_index > max_user_idx]
            between_users = [s for s in solvers if min_user_idx <= s.tx_index <= max_user_idx]
            if before_user and after_user:
                sandwich_detected = True
                frontrun_detected = True
                blockers.append("HARD_LINE_1_SANDWICH_DETECTED")
            elif before_user or between_users:
                frontrun_detected = True
                blockers.append("HARD_LINE_1_FRONTRUN_DETECTED")
    else:  # cow_batch
        if len(users) < 2:
            blockers.append("COW_REQUIRES_AT_LEAST_TWO_USERS")
        else:
            # Verify opposing token coincidence & exact token flow conservation across batch
            pair_dirs = {(u.token_in.upper(), u.token_out.upper()) for u in users if u.token_in and u.token_out}
            has_opposing = any((b, a) in pair_dirs for a, b in pair_dirs if a != b)
            if not has_opposing:
                blockers.append("NO_COINCIDENCE_OF_WANTS_PAIR")
            in_by_tok: Dict[str, int] = {}
            out_by_tok: Dict[str, int] = {}
            for u in users:
                if u.token_in:
                    tk_in = u.token_in.upper()
                    in_by_tok[tk_in] = in_by_tok.get(tk_in, 0) + u.amount_in
                if u.token_out:
                    tk_out = u.token_out.upper()
                    out_by_tok[tk_out] = out_by_tok.get(tk_out, 0) + u.amount_out
            for tok, out_amt in out_by_tok.items():
                if out_amt > in_by_tok.get(tok, 0):
                    blockers.append("COW_TOKEN_CONSERVATION_VIOLATED")
                    break
            if total_cow_surplus <= 0:
                blockers.append("COW_SURPLUS_NOT_POSITIVE")

    uniq_blockers = tuple(dict.fromkeys(blockers))
    passed = len(uniq_blockers) == 0
    return {
        "passed": bool(passed),
        "verdict": "CLEAN_APPROVED" if passed else "BLOCKED_HARD_LINE_1",
        "policy": HARD_LINE_1_POLICY,
        "mode": m,
        "hard_line_1_clean": bool((not sandwich_detected) and (not frontrun_detected) and impact_bp == 0.0),
        "sandwich_detected": bool(sandwich_detected),
        "frontrun_detected": bool(frontrun_detected),
        "drift_detected": bool(drift_detected),
        "user_price_impact_caused_bp": float(impact_bp),
        "user_surplus_by_tx": user_surplus_by_tx,
        "total_cow_surplus_units": int(total_cow_surplus),
        "blocker_codes": list(uniq_blockers),
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
    }
