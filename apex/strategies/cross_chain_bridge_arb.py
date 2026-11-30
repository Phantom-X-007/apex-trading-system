"""Cross-Chain Inventory + Flashloan Bridge Arbitrage & L2 Fragmentation Engine.

Why this exists:
  Naive cross-chain arbitrage ("buy on Chain A -> bridge -> sell on Chain B")
  exposes capital to 10s-15m+ bridge finality drift and spread decay before the
  second leg can settle. Pre-positioning base and quote inventory across
  Ethereum L1, Arbitrum, Base, Optimism, HyperEVM, and Solana captures spreads
  instantaneously at t=0 on both chains (optionally amplified locally by 0-bp
  Balancer V3 / Morpho Blue / Uniswap V4 intra-block flashloans), while
  asynchronous batch bridge rebalancing restores inventory skew at minimum
  all-in cost (fixed gas + bps fee + volatility-adjusted finality-delay risk).

Absolute safety boundary:
  - Pure, deterministic offline analytics & simulation (stdlib + numpy + scipy).
  - Zero network calls, zero disk I/O, zero signing or key-handling primitives.
  - Unconditionally tagged with ``mode="DRY_RUN_PLAN_ONLY"``.

Formal mathematical specification:
  ``docs/pending/STRAT_CROSS_CHAIN_BRIDGE_ARB.md``
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import hashlib
import math
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import numpy as np
from scipy import optimize


PAPER_SHADOW_ONLY: bool = True
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
LIVE_ORDER_CAPABLE: bool = False
live_order_capable: bool = False
WAVE33_INFRA_UPGRADED: bool = True
EXECUTION_MODE_DRY_RUN = "DRY_RUN_PLAN_ONLY"
BP_DIVISOR = 10_000.0
SECONDS_PER_YEAR = 365.0 * 86_400.0
MIN_ORDER_USD = 10.0
UNIT_CONSERVATION_TOL = 1e-12

DEFAULT_MAX_QUOTE_AGE_MS = 5_000
DEFAULT_MAX_CLOCK_SKEW_MS = 2_000
DEFAULT_MAX_SEQUENCER_LAG_S = 30.0
DEFAULT_MAX_ORACLE_AGE_MS = 10_000
DEFAULT_MAX_L1_BLOB_BASEFEE_GWEI = 100.0
DEFAULT_MAX_TOTAL_LOCAL_GAS_USD = 250.0
DEFAULT_SYNC_LATENCY_S = 1.5
DEFAULT_Z_RISK = 1.645
DEFAULT_OPPORTUNITY_COST_APR = 0.08
DEFAULT_ANNUAL_FLOW_USD = 5_000_000.0
DEFAULT_SKEW_AVERSION = 0.0005  # 5 bp quadratic skew penalty scale at 100% skew
DEFAULT_MIN_REBALANCE_USD = 250.0

SUPPORTED_CHAINS: Tuple[str, ...] = (
    "ethereum",
    "arbitrum",
    "base",
    "optimism",
    "hyperevm",
    "solana",
)

CHAIN_ALIASES: Dict[str, str] = {
    "eth": "ethereum",
    "ethereum_mainnet": "ethereum",
    "mainnet": "ethereum",
    "arb": "arbitrum",
    "arb1": "arbitrum",
    "arbitrum_one": "arbitrum",
    "op": "optimism",
    "op_mainnet": "optimism",
    "hyper_evm": "hyperevm",
    "hypercore": "hyperevm",
    "sol": "solana",
}

ZERO_BP_FLASHLOAN_PROVIDERS: Dict[str, Dict[str, object]] = {
    "balancer_v3": {
        "name": "balancer_v3",
        "fee_bp": 0.0,
        "chains": ("ethereum", "arbitrum", "base", "optimism"),
    },
    "morpho_blue": {
        "name": "morpho_blue",
        "fee_bp": 0.0,
        "chains": ("ethereum", "base"),
    },
    "uniswap_v4": {
        "name": "uniswap_v4",
        "fee_bp": 0.0,
        "chains": ("ethereum", "arbitrum", "base", "optimism"),
    },
    "hyperevm_flash": {
        "name": "hyperevm_flash",
        "fee_bp": 0.0,
        "chains": ("hyperevm",),
    },
    "kamino_flash": {
        "name": "kamino_flash",
        "fee_bp": 0.0,
        "chains": ("solana",),
    },
    "aave_v3": {
        "name": "aave_v3",
        "fee_bp": 5.0,
        "chains": ("ethereum", "arbitrum", "base", "optimism"),
    },
}

DEFAULT_ASSET_VOLS: Dict[str, float] = {
    "USDC": 0.005,
    "USDT": 0.008,
    "DAI": 0.010,
    "ETH": 0.65,
    "WETH": 0.65,
    "WSTETH": 0.66,
    "WEETH": 0.68,
    "BTC": 0.55,
    "WBTC": 0.56,
    "CBBTC": 0.56,
    "SOL": 0.85,
    "JITOSOL": 0.86,
    "HYPE": 0.95,
    "KHYPE": 0.96,
}


def normalize_chain(chain: str) -> str:
    """Resolve chain aliases into canonical chain keys."""
    if not isinstance(chain, str) or not chain.strip():
        raise ValueError("chain must be a non-empty string")
    raw = chain.strip().lower().replace("-", "_").replace(" ", "_")
    canonical = CHAIN_ALIASES.get(raw, raw)
    if canonical not in SUPPORTED_CHAINS:
        raise ValueError(f"Unsupported chain {chain!r}; expected one of {SUPPORTED_CHAINS}")
    return canonical


def normalize_asset(asset: str) -> str:
    """Normalize asset symbol to uppercase canonical ticker."""
    if not isinstance(asset, str) or not asset.strip():
        raise ValueError("asset must be a non-empty string")
    return asset.strip().upper()


def _is_finite_nonneg(value: float) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float, np.floating, np.integer))
        and math.isfinite(float(value))
        and float(value) >= 0.0
    )


def _is_finite_pos(value: float) -> bool:
    return _is_finite_nonneg(value) and float(value) > 0.0


def _deterministic_transfer_id(
    timestamp_ms: int,
    seq_no: int,
    source_chain: str,
    dest_chain: str,
    asset: str,
    route_id: str,
    gross_units: float,
) -> str:
    payload = (
        f"{int(timestamp_ms)}|{int(seq_no)}|{source_chain}|{dest_chain}|"
        f"{asset}|{route_id}|{float(gross_units):.12f}"
    ).encode("utf-8")
    digest = hashlib.sha256(payload).hexdigest()[:12]
    return f"xchain-rebal-{int(seq_no):04d}-{digest}"


# ---------------------------------------------------------------------------
# Core Dataclasses (Unconditionally DRY_RUN_PLAN_ONLY)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ChainPoolQuote:
    """Point-in-time causal liquidity quote on a single chain (CPMM or L2 book)."""

    chain: str
    pool_id: str
    asset: str
    timestamp_ms: int
    quote_asset: str = "USDC"
    reserve_base: float = 0.0
    reserve_quote: float = 0.0
    bids: Tuple[Tuple[float, float], ...] = ()
    asks: Tuple[Tuple[float, float], ...] = ()
    dex_fee_bp: float = 5.0
    local_gas_usd: float = 0.05
    l1_blob_basefee_gwei: float = 1.0
    sequencer_live: bool = True
    sequencer_lag_s: float = 0.0
    oracle_live: bool = True
    oracle_price_usd: Optional[float] = None
    oracle_age_ms: int = 0
    flashloan_provider: Optional[str] = None
    flashloan_fee_bp: float = 0.0
    flashloan_max_usd: float = 0.0
    asset_class: str = "major"
    dex_name: str = "amm"
    mode: str = EXECUTION_MODE_DRY_RUN

    def __post_init__(self) -> None:
        object.__setattr__(self, "chain", normalize_chain(self.chain))
        object.__setattr__(self, "asset", normalize_asset(self.asset))
        object.__setattr__(self, "quote_asset", normalize_asset(self.quote_asset))
        object.__setattr__(self, "mode", EXECUTION_MODE_DRY_RUN)
        if not self.pool_id or not isinstance(self.pool_id, str):
            raise ValueError("pool_id must be a non-empty string")
        if not _is_finite_nonneg(self.dex_fee_bp) or float(self.dex_fee_bp) >= BP_DIVISOR:
            raise ValueError(f"dex_fee_bp must be in [0, 10000), got {self.dex_fee_bp!r}")
        if not _is_finite_nonneg(self.local_gas_usd):
            raise ValueError(f"local_gas_usd must be finite and >= 0, got {self.local_gas_usd!r}")
        if not _is_finite_nonneg(self.l1_blob_basefee_gwei):
            raise ValueError(
                f"l1_blob_basefee_gwei must be finite and >= 0, got {self.l1_blob_basefee_gwei!r}"
            )
        if not _is_finite_nonneg(self.sequencer_lag_s):
            raise ValueError(
                f"sequencer_lag_s must be finite and >= 0, got {self.sequencer_lag_s!r}"
            )
        if not _is_finite_nonneg(self.flashloan_fee_bp) or float(self.flashloan_fee_bp) >= BP_DIVISOR:
            raise ValueError(
                f"flashloan_fee_bp must be in [0, 10000), got {self.flashloan_fee_bp!r}"
            )
        if not _is_finite_nonneg(self.flashloan_max_usd):
            raise ValueError(
                f"flashloan_max_usd must be finite and >= 0, got {self.flashloan_max_usd!r}"
            )
        if self.bids or self.asks:
            norm_bids = tuple(
                sorted(
                    ((float(p), float(s)) for p, s in self.bids if _is_finite_pos(p) and _is_finite_pos(s)),
                    key=lambda x: -x[0],
                )
            )
            norm_asks = tuple(
                sorted(
                    ((float(p), float(s)) for p, s in self.asks if _is_finite_pos(p) and _is_finite_pos(s)),
                    key=lambda x: x[0],
                )
            )
            object.__setattr__(self, "bids", norm_bids)
            object.__setattr__(self, "asks", norm_asks)
        else:
            if not _is_finite_pos(self.reserve_base) or not _is_finite_pos(self.reserve_quote):
                raise ValueError(
                    "CPMM ChainPoolQuote requires positive finite reserve_base and reserve_quote "
                    "when L2 bids/asks are not provided"
                )

    @property
    def is_l2_book(self) -> bool:
        return bool(self.bids or self.asks)

    @property
    def fee_rate(self) -> float:
        return float(self.dex_fee_bp) / BP_DIVISOR

    @property
    def gamma(self) -> float:
        return 1.0 - self.fee_rate

    @property
    def spot_price(self) -> float:
        if self.is_l2_book:
            if self.bids and self.asks:
                return 0.5 * (self.bids[0][0] + self.asks[0][0])
            if self.bids:
                return self.bids[0][0]
            if self.asks:
                return self.asks[0][0]
            return 0.0
        return float(self.reserve_quote) / float(self.reserve_base)

    @property
    def effective_marginal_ask(self) -> float:
        if self.is_l2_book:
            if not self.asks:
                return math.inf
            return self.asks[0][0] * (1.0 + self.fee_rate)
        return (float(self.reserve_quote) / float(self.reserve_base)) / self.gamma

    @property
    def effective_marginal_bid(self) -> float:
        if self.is_l2_book:
            if not self.bids:
                return 0.0
            return self.bids[0][0] * (1.0 - self.fee_rate)
        return self.gamma * (float(self.reserve_quote) / float(self.reserve_base))


@dataclass(frozen=True)
class BridgeRoute:
    """Directed cross-chain bridge rail specification for asynchronous inventory rebalancing."""

    route_id: str
    protocol: str
    source_chain: str
    dest_chain: str
    asset: str
    fixed_fee_usd: float
    proportional_fee_bps: float
    finality_seconds: float
    max_liquidity_usd: float
    risk_tier_annual_rate: float = 0.60
    active: bool = True
    supported_assets: Tuple[str, ...] = ()
    mode: str = EXECUTION_MODE_DRY_RUN

    def __post_init__(self) -> None:
        src = normalize_chain(self.source_chain)
        dst = normalize_chain(self.dest_chain)
        if src == dst:
            raise ValueError(f"BridgeRoute source_chain and dest_chain must differ ({src!r})")
        primary = normalize_asset(self.asset)
        supp = tuple(sorted({primary, *(normalize_asset(a) for a in self.supported_assets)}))
        object.__setattr__(self, "source_chain", src)
        object.__setattr__(self, "dest_chain", dst)
        object.__setattr__(self, "asset", primary)
        object.__setattr__(self, "supported_assets", supp)
        object.__setattr__(self, "mode", EXECUTION_MODE_DRY_RUN)
        if not self.route_id:
            raise ValueError("route_id must be non-empty")
        for name, val in (
            ("fixed_fee_usd", self.fixed_fee_usd),
            ("proportional_fee_bps", self.proportional_fee_bps),
            ("finality_seconds", self.finality_seconds),
            ("max_liquidity_usd", self.max_liquidity_usd),
            ("risk_tier_annual_rate", self.risk_tier_annual_rate),
        ):
            if not _is_finite_nonneg(val):
                raise ValueError(f"{name} must be finite and >= 0, got {val!r}")
        if float(self.proportional_fee_bps) >= BP_DIVISOR:
            raise ValueError("proportional_fee_bps must be < 10000")

    def supports_asset(self, asset: str) -> bool:
        return normalize_asset(asset) in self.supported_assets


@dataclass(frozen=True)
class ChainInventory:
    """Pre-positioned inventory state for one (chain, asset) sleeve."""

    chain: str
    asset: str
    base_units: float
    quote_usd: float
    target_base_units: float
    target_quote_usd: float
    min_base_buffer: float = 0.0
    min_quote_buffer_usd: float = 0.0
    in_transit_base_units: float = 0.0
    in_transit_quote_usd: float = 0.0
    local_credit_headroom_usd: float = 0.0
    borrowed_quote_usd: float = 0.0
    mode: str = EXECUTION_MODE_DRY_RUN

    def __post_init__(self) -> None:
        object.__setattr__(self, "chain", normalize_chain(self.chain))
        object.__setattr__(self, "asset", normalize_asset(self.asset))
        object.__setattr__(self, "mode", EXECUTION_MODE_DRY_RUN)
        for name, val in (
            ("base_units", self.base_units),
            ("quote_usd", self.quote_usd),
            ("target_base_units", self.target_base_units),
            ("target_quote_usd", self.target_quote_usd),
            ("min_base_buffer", self.min_base_buffer),
            ("min_quote_buffer_usd", self.min_quote_buffer_usd),
            ("in_transit_base_units", self.in_transit_base_units),
            ("in_transit_quote_usd", self.in_transit_quote_usd),
            ("local_credit_headroom_usd", self.local_credit_headroom_usd),
            ("borrowed_quote_usd", self.borrowed_quote_usd),
        ):
            if not _is_finite_nonneg(val):
                raise ValueError(f"{name} must be finite and >= 0, got {val!r}")

    @property
    def base_imbalance(self) -> float:
        return float(self.base_units) - float(self.target_base_units)

    @property
    def quote_imbalance_usd(self) -> float:
        return float(self.quote_usd) - float(self.target_quote_usd)


@dataclass(frozen=True)
class InTransitTransfer:
    """Funds locked inside an active cross-chain bridge transfer (unspendable until arrival)."""

    transfer_id: str
    route_id: str
    protocol: str
    source_chain: str
    dest_chain: str
    asset: str
    is_quote_asset: bool
    gross_units: float
    fee_units: float
    net_units: float
    fixed_fee_usd: float
    proportional_fee_usd: float
    notional_usd: float
    depart_ts_ms: int
    arrival_ts_ms: int
    mode: str = EXECUTION_MODE_DRY_RUN


@dataclass(frozen=True)
class CrossChainArbOpportunity:
    """Evaluated cross-chain dislocation with exact CPMM/L2 execution and full economic drag."""

    asset: str
    asset_class: str
    buy_chain: str
    sell_chain: str
    buy_pool_id: str
    sell_pool_id: str
    timestamp_ms: int
    buy_quote_ms: int
    sell_quote_ms: int
    optimal_base_qty: float
    buy_notional_usd: float
    sell_notional_usd: float
    buy_effective_px: float
    sell_effective_px: float
    gross_spread_bp: float
    effective_spread_bp: float
    buy_slippage_bp: float
    sell_slippage_bp: float
    buy_dex_fee_usd: float
    sell_dex_fee_usd: float
    buy_gas_usd: float
    sell_gas_usd: float
    local_gas_usd: float
    flashloan_used: bool
    flashloan_provider: Optional[str]
    flashloan_borrowed_usd: float
    flashloan_fee_usd: float
    amortized_rebalance_cost_usd: float
    amortized_rebalance_bps: float
    rebalance_route_id: Optional[str]
    rebalance_optimal_batch_usd: float
    inventory_opportunity_cost_usd: float
    inventory_skew_penalty_usd: float
    sync_leg_risk_usd: float
    gross_profit_usd: float
    net_profit_usd: float
    net_edge_bp: float
    naive_bridged_expected_net_usd: float
    instant_advantage_usd: float
    accepted: bool
    rejection_reasons: Tuple[str, ...] = ()
    mode: str = EXECUTION_MODE_DRY_RUN

    def to_dict(self) -> Dict[str, object]:
        return {
            "asset": self.asset,
            "asset_class": self.asset_class,
            "buy_chain": self.buy_chain,
            "sell_chain": self.sell_chain,
            "buy_pool_id": self.buy_pool_id,
            "sell_pool_id": self.sell_pool_id,
            "timestamp_ms": self.timestamp_ms,
            "buy_quote_ms": self.buy_quote_ms,
            "sell_quote_ms": self.sell_quote_ms,
            "optimal_base_qty": self.optimal_base_qty,
            "buy_notional_usd": self.buy_notional_usd,
            "sell_notional_usd": self.sell_notional_usd,
            "buy_effective_px": self.buy_effective_px,
            "sell_effective_px": self.sell_effective_px,
            "gross_spread_bp": self.gross_spread_bp,
            "effective_spread_bp": self.effective_spread_bp,
            "buy_slippage_bp": self.buy_slippage_bp,
            "sell_slippage_bp": self.sell_slippage_bp,
            "buy_dex_fee_usd": self.buy_dex_fee_usd,
            "sell_dex_fee_usd": self.sell_dex_fee_usd,
            "buy_gas_usd": self.buy_gas_usd,
            "sell_gas_usd": self.sell_gas_usd,
            "local_gas_usd": self.local_gas_usd,
            "flashloan_used": self.flashloan_used,
            "flashloan_provider": self.flashloan_provider,
            "flashloan_borrowed_usd": self.flashloan_borrowed_usd,
            "flashloan_fee_usd": self.flashloan_fee_usd,
            "amortized_rebalance_cost_usd": self.amortized_rebalance_cost_usd,
            "amortized_rebalance_bps": self.amortized_rebalance_bps,
            "rebalance_route_id": self.rebalance_route_id,
            "rebalance_optimal_batch_usd": self.rebalance_optimal_batch_usd,
            "inventory_opportunity_cost_usd": self.inventory_opportunity_cost_usd,
            "inventory_skew_penalty_usd": self.inventory_skew_penalty_usd,
            "sync_leg_risk_usd": self.sync_leg_risk_usd,
            "gross_profit_usd": self.gross_profit_usd,
            "net_profit_usd": self.net_profit_usd,
            "net_edge_bp": self.net_edge_bp,
            "naive_bridged_expected_net_usd": self.naive_bridged_expected_net_usd,
            "instant_advantage_usd": self.instant_advantage_usd,
            "accepted": self.accepted,
            "rejection_reasons": list(self.rejection_reasons),
            "mode": self.mode,
        }


@dataclass(frozen=True)
class RebalanceLeg:
    """Single dry-run cross-chain bridge rebalance transfer leg."""

    transfer_id: str
    source_chain: str
    dest_chain: str
    asset: str
    is_quote_asset: bool
    route_id: str
    protocol: str
    gross_units: float
    fee_units: float
    net_units: float
    gross_notional_usd: float
    fixed_fee_usd: float
    proportional_fee_usd: float
    finality_drift_risk_usd: float
    bridge_tier_risk_usd: float
    opportunity_cost_usd: float
    total_effective_cost_usd: float
    effective_cost_bps: float
    finality_seconds: float
    optimal_batch_usd: float
    mode: str = EXECUTION_MODE_DRY_RUN
    requires_explicit_owner_approval: bool = True


@dataclass(frozen=True)
class RebalancePlan:
    """Deterministic multi-chain batch bridge rebalance plan with exact unit conservation."""

    asset: str
    is_quote_asset: bool
    timestamp_ms: int
    legs: Tuple[RebalanceLeg, ...]
    rejected_routes: Tuple[Dict[str, object], ...]
    unmet_deficits: Dict[str, float]
    pre_chain_units: Dict[str, float]
    post_chain_units: Dict[str, float]
    total_gross_units: float
    total_fee_units: float
    total_net_units: float
    pre_total_units: float
    post_total_units_plus_fees: float
    unit_conservation_error: float
    total_fixed_fee_usd: float
    total_proportional_fee_usd: float
    total_finality_drift_risk_usd: float
    total_effective_cost_usd: float
    optimal_batch_usd: float
    mode: str = EXECUTION_MODE_DRY_RUN
    requires_explicit_owner_approval: bool = True

    def to_dict(self) -> Dict[str, object]:
        return {
            "asset": self.asset,
            "is_quote_asset": self.is_quote_asset,
            "timestamp_ms": self.timestamp_ms,
            "legs": [
                {
                    "transfer_id": leg.transfer_id,
                    "source_chain": leg.source_chain,
                    "dest_chain": leg.dest_chain,
                    "asset": leg.asset,
                    "is_quote_asset": leg.is_quote_asset,
                    "route_id": leg.route_id,
                    "protocol": leg.protocol,
                    "gross_units": leg.gross_units,
                    "fee_units": leg.fee_units,
                    "net_units": leg.net_units,
                    "gross_notional_usd": leg.gross_notional_usd,
                    "fixed_fee_usd": leg.fixed_fee_usd,
                    "proportional_fee_usd": leg.proportional_fee_usd,
                    "finality_drift_risk_usd": leg.finality_drift_risk_usd,
                    "bridge_tier_risk_usd": leg.bridge_tier_risk_usd,
                    "opportunity_cost_usd": leg.opportunity_cost_usd,
                    "total_effective_cost_usd": leg.total_effective_cost_usd,
                    "effective_cost_bps": leg.effective_cost_bps,
                    "finality_seconds": leg.finality_seconds,
                    "optimal_batch_usd": leg.optimal_batch_usd,
                    "mode": leg.mode,
                    "requires_explicit_owner_approval": leg.requires_explicit_owner_approval,
                }
                for leg in self.legs
            ],
            "rejected_routes": list(self.rejected_routes),
            "unmet_deficits": dict(self.unmet_deficits),
            "pre_chain_units": dict(self.pre_chain_units),
            "post_chain_units": dict(self.post_chain_units),
            "total_gross_units": self.total_gross_units,
            "total_fee_units": self.total_fee_units,
            "total_net_units": self.total_net_units,
            "pre_total_units": self.pre_total_units,
            "post_total_units_plus_fees": self.post_total_units_plus_fees,
            "unit_conservation_error": self.unit_conservation_error,
            "total_fixed_fee_usd": self.total_fixed_fee_usd,
            "total_proportional_fee_usd": self.total_proportional_fee_usd,
            "total_finality_drift_risk_usd": self.total_finality_drift_risk_usd,
            "total_effective_cost_usd": self.total_effective_cost_usd,
            "optimal_batch_usd": self.optimal_batch_usd,
            "mode": self.mode,
            "requires_explicit_owner_approval": self.requires_explicit_owner_approval,
        }


@dataclass(frozen=True)
class CrossChainMarketEvent:
    """Single causal market snapshot across N chains at event clock ``timestamp_ms``."""

    timestamp_ms: int
    quotes: Tuple[ChainPoolQuote, ...]
    asset_vols: Optional[Mapping[str, float]] = None
    chain_health: Optional[Mapping[str, Mapping[str, object]]] = None


@dataclass(frozen=True)
class SimulationStepRecord:
    """Causal per-tick accounting snapshot produced by ``simulate_cross_chain_arb_causal``."""

    timestamp_ms: int
    accepted: bool
    rejection_reasons: Tuple[str, ...]
    trades: Tuple[CrossChainArbOpportunity, ...]
    rebalances_dispatched: Tuple[InTransitTransfer, ...]
    rebalances_settled: Tuple[InTransitTransfer, ...]
    active_in_transit_count: int
    in_transit_base_by_asset: Dict[str, float]
    in_transit_quote_usd: float
    available_base_by_chain_asset: Dict[Tuple[str, str], float]
    available_quote_by_chain: Dict[str, float]
    step_gross_pnl_usd: float
    step_local_gas_usd: float
    step_flashloan_fee_usd: float
    step_bridge_fee_usd: float
    step_opportunity_cost_usd: float
    cumulative_realized_net_pnl_usd: float
    cumulative_economic_net_pnl_usd: float
    max_unit_conservation_error: float
    mode: str = EXECUTION_MODE_DRY_RUN


@dataclass(frozen=True)
class CrossChainSimulationSummary:
    """End-of-stream summary with exact conservation audit and RoDI economics."""

    n_events: int
    n_trades: int
    n_rebalances_dispatched: int
    n_rebalances_settled: int
    n_in_transit_remaining: int
    gross_trade_pnl_usd: float
    total_local_gas_usd: float
    total_flashloan_fee_usd: float
    total_bridge_fee_drag_usd: float
    total_opportunity_cost_usd: float
    realized_net_pnl_usd: float
    economic_net_pnl_usd: float
    naive_bridged_counterfactual_pnl_usd: float
    instant_over_naive_advantage_usd: float
    initial_deployed_inventory_usd: float
    elapsed_seconds: float
    annualized_rodi: float
    annualized_economic_rodi: float
    max_unit_conservation_error: float
    unit_conservation_by_asset: Dict[str, float]
    final_inventories: Tuple[ChainInventory, ...]
    remaining_in_transit: Tuple[InTransitTransfer, ...]
    steps: Tuple[SimulationStepRecord, ...]
    mode: str = EXECUTION_MODE_DRY_RUN

    def to_dict(self) -> Dict[str, object]:
        return {
            "n_events": self.n_events,
            "n_trades": self.n_trades,
            "n_rebalances_dispatched": self.n_rebalances_dispatched,
            "n_rebalances_settled": self.n_rebalances_settled,
            "n_in_transit_remaining": self.n_in_transit_remaining,
            "gross_trade_pnl_usd": self.gross_trade_pnl_usd,
            "total_local_gas_usd": self.total_local_gas_usd,
            "total_flashloan_fee_usd": self.total_flashloan_fee_usd,
            "total_bridge_fee_drag_usd": self.total_bridge_fee_drag_usd,
            "total_opportunity_cost_usd": self.total_opportunity_cost_usd,
            "realized_net_pnl_usd": self.realized_net_pnl_usd,
            "economic_net_pnl_usd": self.economic_net_pnl_usd,
            "naive_bridged_counterfactual_pnl_usd": self.naive_bridged_counterfactual_pnl_usd,
            "instant_over_naive_advantage_usd": self.instant_over_naive_advantage_usd,
            "initial_deployed_inventory_usd": self.initial_deployed_inventory_usd,
            "elapsed_seconds": self.elapsed_seconds,
            "annualized_rodi": self.annualized_rodi,
            "annualized_economic_rodi": self.annualized_economic_rodi,
            "max_unit_conservation_error": self.max_unit_conservation_error,
            "unit_conservation_by_asset": dict(self.unit_conservation_by_asset),
            "mode": self.mode,
        }


# ---------------------------------------------------------------------------
# Default Multi-Chain Bridge Route Catalog
# ---------------------------------------------------------------------------


def build_default_bridge_routes() -> Tuple[BridgeRoute, ...]:
    """Build representative default bridge routes across L1/L2s, HyperEVM, and Solana."""
    routes: List[BridgeRoute] = []

    # 1. Circle CCTP (native USDC burn/mint, 0 bp fee, low fixed gas)
    cctp_pairs = [
        ("ethereum", "arbitrum", 2.50, 900.0, 5_000_000.0),
        ("arbitrum", "ethereum", 1.50, 900.0, 5_000_000.0),
        ("ethereum", "base", 2.50, 900.0, 5_000_000.0),
        ("base", "ethereum", 1.50, 900.0, 5_000_000.0),
        ("ethereum", "optimism", 2.50, 900.0, 5_000_000.0),
        ("optimism", "ethereum", 1.50, 900.0, 5_000_000.0),
        ("arbitrum", "base", 0.40, 20.0, 5_000_000.0),
        ("base", "arbitrum", 0.40, 20.0, 5_000_000.0),
        ("arbitrum", "optimism", 0.40, 20.0, 5_000_000.0),
        ("optimism", "arbitrum", 0.40, 20.0, 5_000_000.0),
        ("base", "optimism", 0.40, 20.0, 5_000_000.0),
        ("optimism", "base", 0.40, 20.0, 5_000_000.0),
        ("solana", "arbitrum", 0.90, 60.0, 3_000_000.0),
        ("arbitrum", "solana", 0.60, 60.0, 3_000_000.0),
        ("solana", "base", 0.80, 60.0, 3_000_000.0),
        ("base", "solana", 0.60, 60.0, 3_000_000.0),
        ("solana", "ethereum", 2.50, 900.0, 3_000_000.0),
        ("ethereum", "solana", 3.00, 900.0, 3_000_000.0),
    ]
    for src, dst, fix_usd, fin_s, cap_usd in cctp_pairs:
        routes.append(
            BridgeRoute(
                route_id=f"cctp_{src}_to_{dst}_usdc",
                protocol="CCTP",
                source_chain=src,
                dest_chain=dst,
                asset="USDC",
                fixed_fee_usd=fix_usd,
                proportional_fee_bps=0.0,
                finality_seconds=fin_s,
                max_liquidity_usd=cap_usd,
                risk_tier_annual_rate=0.60,
            )
        )

    # 2. Across (fast intent relayers: 10-25s finality, 1.5-3 bp fee, majors + stables)
    evm_l1_l2 = ("ethereum", "arbitrum", "base", "optimism")
    for src in evm_l1_l2:
        for dst in evm_l1_l2:
            if src == dst:
                continue
            fix_usd = 2.00 if "ethereum" in (src, dst) else 0.50
            fin_s = 18.0 if "ethereum" in (src, dst) else 12.0
            for sym, bps, cap_usd in (
                ("ETH", 2.0, 2_000_000.0),
                ("WETH", 2.0, 2_000_000.0),
                ("WSTETH", 2.5, 1_500_000.0),
                ("WBTC", 3.0, 1_000_000.0),
                ("USDC", 1.5, 2_500_000.0),
                ("USDT", 2.0, 1_500_000.0),
            ):
                routes.append(
                    BridgeRoute(
                        route_id=f"across_{src}_to_{dst}_{sym.lower()}",
                        protocol="Across",
                        source_chain=src,
                        dest_chain=dst,
                        asset=sym,
                        fixed_fee_usd=fix_usd,
                        proportional_fee_bps=bps,
                        finality_seconds=fin_s,
                        max_liquidity_usd=cap_usd,
                        risk_tier_annual_rate=1.50,
                    )
                )

    # 3. Stargate (LayerZero pool bridge: moderate finality 120-240s, 5-6 bp)
    for src in ("ethereum", "arbitrum", "base", "optimism", "solana"):
        for dst in ("ethereum", "arbitrum", "base", "optimism", "solana"):
            if src == dst:
                continue
            fix_usd = 3.50 if "ethereum" in (src, dst) else 1.20
            fin_s = 180.0
            for sym, cap_usd in (("USDC", 1_500_000.0), ("USDT", 1_500_000.0), ("ETH", 1_000_000.0)):
                routes.append(
                    BridgeRoute(
                        route_id=f"stargate_{src}_to_{dst}_{sym.lower()}",
                        protocol="Stargate",
                        source_chain=src,
                        dest_chain=dst,
                        asset=sym,
                        fixed_fee_usd=fix_usd,
                        proportional_fee_bps=5.5,
                        finality_seconds=fin_s,
                        max_liquidity_usd=cap_usd,
                        risk_tier_annual_rate=2.50,
                    )
                )

    # 4. HyperCore-HyperEVM Native & Arbitrum <-> HyperEVM bridge
    native_hl_specs = [
        ("arbitrum", "hyperevm", "USDC", 0.50, 0.0, 45.0, 3_000_000.0),
        ("hyperevm", "arbitrum", "USDC", 0.80, 0.0, 180.0, 3_000_000.0),
        ("arbitrum", "hyperevm", "ETH", 0.60, 0.5, 45.0, 1_500_000.0),
        ("hyperevm", "arbitrum", "ETH", 0.80, 0.5, 180.0, 1_500_000.0),
        ("arbitrum", "hyperevm", "WBTC", 0.60, 0.5, 45.0, 1_000_000.0),
        ("hyperevm", "arbitrum", "WBTC", 0.80, 0.5, 180.0, 1_000_000.0),
        ("solana", "hyperevm", "SOL", 0.75, 1.5, 45.0, 1_000_000.0),
        ("hyperevm", "solana", "SOL", 0.75, 1.5, 90.0, 1_000_000.0),
    ]
    for src, dst, sym, fix_usd, bps, fin_s, cap_usd in native_hl_specs:
        routes.append(
            BridgeRoute(
                route_id=f"hl_native_{src}_to_{dst}_{sym.lower()}",
                protocol="HyperCore-HyperEVM Native",
                source_chain=src,
                dest_chain=dst,
                asset=sym,
                fixed_fee_usd=fix_usd,
                proportional_fee_bps=bps,
                finality_seconds=fin_s,
                max_liquidity_usd=cap_usd,
                risk_tier_annual_rate=0.50,
            )
        )

    # 5. Canonical L1 <-> L2 Bridges (0 bp, expensive L1 gas, 7-day L2->L1 challenge period)
    for l2 in ("arbitrum", "base", "optimism"):
        for sym in ("ETH", "WETH", "WSTETH", "USDC"):
            routes.append(
                BridgeRoute(
                    route_id=f"canonical_ethereum_to_{l2}_{sym.lower()}",
                    protocol="Canonical",
                    source_chain="ethereum",
                    dest_chain=l2,
                    asset=sym,
                    fixed_fee_usd=18.00,
                    proportional_fee_bps=0.0,
                    finality_seconds=900.0,
                    max_liquidity_usd=25_000_000.0,
                    risk_tier_annual_rate=1.00,
                )
            )
            routes.append(
                BridgeRoute(
                    route_id=f"canonical_{l2}_to_ethereum_{sym.lower()}",
                    protocol="Canonical",
                    source_chain=l2,
                    dest_chain="ethereum",
                    asset=sym,
                    fixed_fee_usd=25.00,
                    proportional_fee_bps=0.0,
                    finality_seconds=604_800.0,  # 7-day challenge window
                    max_liquidity_usd=25_000_000.0,
                    risk_tier_annual_rate=1.00,
                )
            )

    routes.sort(key=lambda r: r.route_id)
    return tuple(routes)


DEFAULT_BRIDGE_ROUTES: Tuple[BridgeRoute, ...] = build_default_bridge_routes()


# ---------------------------------------------------------------------------
# Exact Execution Curve Primitives (CPMM + L2 Orderbook — Zero Mid Fills)
# ---------------------------------------------------------------------------


def _max_buyable_base_qty(quote: ChainPoolQuote) -> float:
    """Maximum base units physically buyable on ``quote``."""
    if quote.is_l2_book:
        return float(sum(sz for _, sz in quote.asks))
    # Keep tiny safety epsilon below pool reserve_base so denominator stays strictly positive.
    return float(quote.reserve_base) * (1.0 - 1e-6)


def _max_sellable_base_qty(quote: ChainPoolQuote) -> float:
    """Maximum base units physically sellable on ``quote``."""
    if quote.is_l2_book:
        return float(sum(sz for _, sz in quote.bids))
    return math.inf


def buy_quote_cost_usd(quote: ChainPoolQuote, base_qty: float) -> Tuple[float, float, bool]:
    """Return ``(total_quote_usd, dex_fee_usd, feasible)`` to buy exact ``base_qty`` on ``quote``."""
    q = float(base_qty)
    if q <= 0.0:
        return 0.0, 0.0, True
    if quote.is_l2_book:
        rem = q
        raw_cost = 0.0
        for px, sz in quote.asks:
            take = min(rem, sz)
            raw_cost += take * px
            rem -= take
            if rem <= 1e-15:
                rem = 0.0
                break
        if rem > 1e-12:
            return math.inf, math.inf, False
        fee_usd = raw_cost * quote.fee_rate
        return raw_cost + fee_usd, fee_usd, True

    if q >= float(quote.reserve_base):
        return math.inf, math.inf, False
    # Exact CPMM: (x + gamma * dx) * (y - q) = x * y  =>  dx = (x * q) / (gamma * (y - q))
    dx_total = (float(quote.reserve_quote) * q) / (quote.gamma * (float(quote.reserve_base) - q))
    fee_usd = dx_total * quote.fee_rate
    return dx_total, fee_usd, True


def sell_quote_proceeds_usd(quote: ChainPoolQuote, base_qty: float) -> Tuple[float, float, bool]:
    """Return ``(net_quote_usd, dex_fee_usd, feasible)`` from selling exact ``base_qty`` on ``quote``."""
    q = float(base_qty)
    if q <= 0.0:
        return 0.0, 0.0, True
    if quote.is_l2_book:
        rem = q
        raw_rev = 0.0
        for px, sz in quote.bids:
            take = min(rem, sz)
            raw_rev += take * px
            rem -= take
            if rem <= 1e-15:
                rem = 0.0
                break
        if rem > 1e-12:
            return 0.0, 0.0, False
        fee_usd = raw_rev * quote.fee_rate
        return raw_rev - fee_usd, fee_usd, True

    # Exact CPMM: dy_out = (gamma * x * q) / (y + gamma * q)
    y_b = float(quote.reserve_base)
    x_b = float(quote.reserve_quote)
    gamma_b = quote.gamma
    net_out = (gamma_b * x_b * q) / (y_b + gamma_b * q)
    zero_fee_out = (x_b * q) / (y_b + q)
    fee_usd = max(0.0, zero_fee_out - net_out)
    return net_out, fee_usd, True


def max_base_qty_for_quote_budget(quote: ChainPoolQuote, quote_budget_usd: float) -> float:
    """Invert ``buy_quote_cost_usd`` to find exact max base units purchasable with ``quote_budget_usd``."""
    budget = float(quote_budget_usd)
    if budget <= 0.0 or not math.isfinite(budget):
        return 0.0
    if quote.is_l2_book:
        rem_raw_budget = budget / (1.0 + quote.fee_rate)
        filled = 0.0
        for px, sz in quote.asks:
            level_cost = px * sz
            if rem_raw_budget >= level_cost:
                filled += sz
                rem_raw_budget -= level_cost
            else:
                filled += rem_raw_budget / px
                rem_raw_budget = 0.0
                break
        return filled

    # Exact CPMM forward output: q = (gamma * y * budget) / (x + gamma * budget)
    x_a = float(quote.reserve_quote)
    y_a = float(quote.reserve_base)
    gamma_a = quote.gamma
    return (gamma_a * y_a * budget) / (x_a + gamma_a * budget)


# ---------------------------------------------------------------------------
# Bridge Route Cost, Dynamic Batch Q* & Risk Gates
# ---------------------------------------------------------------------------


def compute_finality_drift_rate(
    finality_seconds: float,
    ann_vol: float,
    z_risk: float = DEFAULT_Z_RISK,
) -> float:
    """Volatility-adjusted finality-delay risk rate: ``z * sigma * sqrt(tau / 31_536_000)``."""
    if finality_seconds <= 0.0 or ann_vol <= 0.0 or z_risk <= 0.0:
        return 0.0
    return float(z_risk) * float(ann_vol) * math.sqrt(float(finality_seconds) / SECONDS_PER_YEAR)


def compute_optimal_batch_usd(
    route: BridgeRoute,
    *,
    expected_annual_flow_usd: float = DEFAULT_ANNUAL_FLOW_USD,
    opportunity_cost_apr: float = DEFAULT_OPPORTUNITY_COST_APR,
    min_batch_usd: float = DEFAULT_MIN_REBALANCE_USD,
) -> float:
    """Exact EOQ dynamic rebalancing batch size ``Q*`` minimizing unit gas + opportunity cost.

    Minimizes:
        J(Q) = (F + b*Q + drift_rate*Q + lockup_rate*Q) / Q + (r_opp * Q) / (2 * flow)
    yielding:
        Q* = clip(sqrt(2 * F * flow / r_opp), min_batch_usd, route.max_liquidity_usd).
    """
    cap = float(route.max_liquidity_usd)
    if cap <= 0.0:
        return 0.0
    lo = min(float(min_batch_usd), cap)
    fixed = float(route.fixed_fee_usd)
    if fixed <= 0.0 or opportunity_cost_apr <= 0.0 or expected_annual_flow_usd <= 0.0:
        return lo
    q_star = math.sqrt((2.0 * fixed * float(expected_annual_flow_usd)) / float(opportunity_cost_apr))
    return float(min(max(q_star, lo), cap))


def evaluate_bridge_route_cost(
    route: BridgeRoute,
    notional_usd: float,
    *,
    ann_vol: float,
    z_risk: float = DEFAULT_Z_RISK,
    opportunity_cost_apr: float = DEFAULT_OPPORTUNITY_COST_APR,
    expected_annual_flow_usd: float = DEFAULT_ANNUAL_FLOW_USD,
    min_batch_usd: float = DEFAULT_MIN_REBALANCE_USD,
) -> Dict[str, float]:
    """Evaluate exact fixed, proportional, finality-drift, lockup, and total effective bridge cost."""
    q = float(notional_usd)
    if q <= 0.0 or not math.isfinite(q):
        raise ValueError(f"notional_usd must be finite and > 0, got {notional_usd!r}")
    fixed_usd = float(route.fixed_fee_usd)
    prop_rate = float(route.proportional_fee_bps) / BP_DIVISOR
    prop_usd = q * prop_rate
    drift_rate = compute_finality_drift_rate(route.finality_seconds, ann_vol, z_risk)
    drift_usd = q * drift_rate
    time_frac = float(route.finality_seconds) / SECONDS_PER_YEAR
    tier_risk_usd = q * float(route.risk_tier_annual_rate) * time_frac
    opp_usd = q * float(opportunity_cost_apr) * time_frac
    total_usd = fixed_usd + prop_usd + drift_usd + tier_risk_usd + opp_usd
    eff_bps = (total_usd / q) * BP_DIVISOR
    q_star = compute_optimal_batch_usd(
        route,
        expected_annual_flow_usd=expected_annual_flow_usd,
        opportunity_cost_apr=opportunity_cost_apr,
        min_batch_usd=min_batch_usd,
    )
    # Unit objective at Q* including holding opportunity cost of half-batch buffer.
    # - ``amortized_unit_rate`` includes finality-delay risk for route ranking & risk gating.
    # - ``amortized_cash_rate`` captures the delta-neutral cash + holding + lockup cost of
    #   rebalancing pre-positioned inventory asynchronously (zero unhedged directional drift).
    if q_star > 0.0 and expected_annual_flow_usd > 0.0:
        amortized_cash_rate = (
            (fixed_usd / q_star)
            + prop_rate
            + (float(opportunity_cost_apr) + float(route.risk_tier_annual_rate)) * time_frac
            + (float(opportunity_cost_apr) * q_star) / (2.0 * float(expected_annual_flow_usd))
        )
        amortized_unit_rate = amortized_cash_rate + drift_rate
    else:
        amortized_cash_rate = (fixed_usd + prop_usd + tier_risk_usd + opp_usd) / q
        amortized_unit_rate = total_usd / q
    return {
        "fixed_fee_usd": fixed_usd,
        "proportional_fee_usd": prop_usd,
        "finality_drift_risk_usd": drift_usd,
        "bridge_tier_risk_usd": tier_risk_usd,
        "opportunity_cost_usd": opp_usd,
        "total_effective_cost_usd": total_usd,
        "effective_cost_bps": eff_bps,
        "optimal_batch_usd": q_star,
        "amortized_cash_rate": amortized_cash_rate,
        "amortized_cash_bps": amortized_cash_rate * BP_DIVISOR,
        "amortized_unit_rate": amortized_unit_rate,
        "amortized_bps": amortized_unit_rate * BP_DIVISOR,
    }


def _check_chain_health_gate(
    chain: str,
    chain_health: Optional[Mapping[str, Mapping[str, object]]],
    *,
    max_sequencer_lag_s: float,
    max_l1_blob_basefee_gwei: float,
) -> List[str]:
    if not chain_health:
        return []
    info = chain_health.get(chain)
    if not info:
        return []
    reasons: List[str] = []
    if info.get("sequencer_live") is False:
        reasons.append("sequencer_halted")
    lag = info.get("sequencer_lag_s")
    if lag is not None and float(lag) > float(max_sequencer_lag_s):
        reasons.append("sequencer_stale")
    blob = info.get("l1_blob_basefee_gwei")
    if blob is not None and float(blob) > float(max_l1_blob_basefee_gwei):
        reasons.append("l1_blob_basefee_spike")
    return reasons


def _validate_bridge_route_gate(
    route: BridgeRoute,
    notional_usd: float,
    *,
    chain_health: Optional[Mapping[str, Mapping[str, object]]],
    max_sequencer_lag_s: float,
    max_l1_blob_basefee_gwei: float,
    max_finality_seconds: float,
    check_liquidity_cap: bool = True,
) -> List[str]:
    reasons: List[str] = []
    if not route.active:
        reasons.append("bridge_route_halted")
    if float(route.finality_seconds) > float(max_finality_seconds):
        reasons.append("bridge_finality_too_slow")
    if float(route.max_liquidity_usd) <= 0.0:
        reasons.append("bridge_liquidity_cap_exceeded")
    elif check_liquidity_cap and float(notional_usd) > float(route.max_liquidity_usd) + 1e-9:
        reasons.append("bridge_liquidity_cap_exceeded")
    for ch in (route.source_chain, route.dest_chain):
        reasons.extend(
            _check_chain_health_gate(
                ch,
                chain_health,
                max_sequencer_lag_s=max_sequencer_lag_s,
                max_l1_blob_basefee_gwei=max_l1_blob_basefee_gwei,
            )
        )
    return sorted(set(reasons))


def _check_quote_gates(
    quote: ChainPoolQuote,
    *,
    as_of_ms: Optional[int],
    max_quote_age_ms: int,
    max_sequencer_lag_s: float,
    max_oracle_age_ms: int,
    max_l1_blob_basefee_gwei: float,
    max_oracle_deviation_bp: Optional[float],
    chain_health: Optional[Mapping[str, Mapping[str, object]]] = None,
) -> List[str]:
    reasons: List[str] = []
    if int(quote.timestamp_ms) <= 0:
        reasons.append("missing_quote_timestamp")
    elif as_of_ms is not None:
        if int(quote.timestamp_ms) > int(as_of_ms):
            reasons.append("future_quote")
        elif int(as_of_ms) - int(quote.timestamp_ms) > int(max_quote_age_ms):
            reasons.append("stale_quote")

    if not quote.sequencer_live:
        reasons.append("sequencer_halted")
    if float(quote.sequencer_lag_s) > float(max_sequencer_lag_s):
        reasons.append("sequencer_stale")
    if not quote.oracle_live:
        reasons.append("oracle_halted")
    if int(quote.oracle_age_ms) > int(max_oracle_age_ms):
        reasons.append("oracle_stale")
    if (
        quote.oracle_price_usd is not None
        and max_oracle_deviation_bp is not None
        and _is_finite_pos(quote.oracle_price_usd)
    ):
        spot = quote.spot_price
        dev_bp = abs(spot / float(quote.oracle_price_usd) - 1.0) * BP_DIVISOR
        if dev_bp > float(max_oracle_deviation_bp):
            reasons.append("oracle_price_deviation")
    if float(quote.l1_blob_basefee_gwei) > float(max_l1_blob_basefee_gwei):
        reasons.append("l1_blob_basefee_spike")

    reasons.extend(
        _check_chain_health_gate(
            quote.chain,
            chain_health,
            max_sequencer_lag_s=max_sequencer_lag_s,
            max_l1_blob_basefee_gwei=max_l1_blob_basefee_gwei,
        )
    )
    return sorted(set(reasons))


# ---------------------------------------------------------------------------
# Inventory Skew Penalty & Naive Bridged Arb Counterfactual
# ---------------------------------------------------------------------------


def inventory_skew_penalty_usd(
    qty_base: float,
    buy_inv: Optional[ChainInventory],
    sell_inv: Optional[ChainInventory],
    ref_price_usd: float,
    skew_aversion: float = DEFAULT_SKEW_AVERSION,
) -> float:
    """Convex penalty on incremental inventory skew; zero when a trade relieves existing skew."""
    q = float(qty_base)
    if q <= 0.0 or skew_aversion <= 0.0 or ref_price_usd <= 0.0:
        return 0.0
    pen = 0.0
    if buy_inv is not None:
        imb_a = buy_inv.base_imbalance
        scale_a = max(float(buy_inv.target_base_units), 1e-9)
        pen += (max(0.0, imb_a + q) ** 2 - max(0.0, imb_a) ** 2) / scale_a
    if sell_inv is not None:
        imb_b = sell_inv.base_imbalance
        scale_b = max(float(sell_inv.target_base_units), 1e-9)
        # Selling on Chain B reduces base inventory -> pushes -imb_b higher when already short
        pen += (max(0.0, -imb_b + q) ** 2 - max(0.0, -imb_b) ** 2) / scale_b
    return 0.5 * float(skew_aversion) * float(ref_price_usd) * pen


def evaluate_naive_bridged_arb(
    buy_quote: ChainPoolQuote,
    sell_quote: ChainPoolQuote,
    base_qty: float,
    bridge_route: BridgeRoute,
    *,
    ann_vol: float,
    z_risk: float = DEFAULT_Z_RISK,
    opportunity_cost_apr: float = DEFAULT_OPPORTUNITY_COST_APR,
    realized_sell_price_drift_frac: Optional[float] = None,
) -> Dict[str, float]:
    """Evaluate naive "buy on Chain A -> bridge -> sell on Chain B" PnL under finality drift.

    If ``realized_sell_price_drift_frac`` is provided (e.g., ``-0.004`` = -40 bp adverse move
    during bridge lockup), uses that realized sell-price shift; otherwise subtracts the
    volatility-adjusted expected adverse drift ``z * sigma * sqrt(finality_s / T_yr)``.
    """
    q = float(base_qty)
    if q <= 0.0:
        return {
            "buy_notional_usd": 0.0,
            "sell_notional_usd": 0.0,
            "bridge_direct_cost_usd": 0.0,
            "finality_drift_cost_usd": 0.0,
            "local_gas_usd": 0.0,
            "net_pnl_usd": 0.0,
        }
    buy_usd, _, ok_buy = buy_quote_cost_usd(buy_quote, q)
    sell_usd_t0, _, ok_sell = sell_quote_proceeds_usd(sell_quote, q)
    if not (ok_buy and ok_sell):
        return {
            "buy_notional_usd": buy_usd if math.isfinite(buy_usd) else 0.0,
            "sell_notional_usd": 0.0,
            "bridge_direct_cost_usd": float(bridge_route.fixed_fee_usd),
            "finality_drift_cost_usd": 0.0,
            "local_gas_usd": float(buy_quote.local_gas_usd) + float(sell_quote.local_gas_usd),
            "net_pnl_usd": -float(bridge_route.fixed_fee_usd)
            - float(buy_quote.local_gas_usd)
            - float(sell_quote.local_gas_usd),
        }
    prop_fee = buy_usd * (float(bridge_route.proportional_fee_bps) / BP_DIVISOR)
    fixed_fee = float(bridge_route.fixed_fee_usd)
    time_frac = float(bridge_route.finality_seconds) / SECONDS_PER_YEAR
    opp_cost = buy_usd * float(opportunity_cost_apr) * time_frac
    local_gas = float(buy_quote.local_gas_usd) + float(sell_quote.local_gas_usd)

    if realized_sell_price_drift_frac is not None:
        # Realized path: Chain B sell proceeds move by (1 + drift) during finality delay
        sell_usd_arr = sell_usd_t0 * (1.0 + float(realized_sell_price_drift_frac))
        drift_cost = sell_usd_t0 - sell_usd_arr
        net_pnl = sell_usd_arr - buy_usd - fixed_fee - prop_fee - opp_cost - local_gas
    else:
        drift_rate = compute_finality_drift_rate(bridge_route.finality_seconds, ann_vol, z_risk)
        drift_cost = sell_usd_t0 * drift_rate
        sell_usd_arr = sell_usd_t0 - drift_cost
        net_pnl = sell_usd_arr - buy_usd - fixed_fee - prop_fee - opp_cost - local_gas

    return {
        "buy_notional_usd": buy_usd,
        "sell_notional_usd": sell_usd_arr,
        "bridge_direct_cost_usd": fixed_fee + prop_fee,
        "finality_drift_cost_usd": drift_cost,
        "opportunity_cost_usd": opp_cost,
        "local_gas_usd": local_gas,
        "net_pnl_usd": net_pnl,
    }


# ---------------------------------------------------------------------------
# Dislocation Scanner & Optimal CPMM / L2 Trade Sizer
# ---------------------------------------------------------------------------


def _select_best_corridor_route(
    bridge_routes: Sequence[BridgeRoute],
    source_chain: str,
    dest_chain: str,
    asset: str,
    test_notional_usd: float,
    *,
    ann_vol: float,
    z_risk: float,
    opportunity_cost_apr: float,
    expected_annual_flow_usd: float,
    min_batch_usd: float,
    chain_health: Optional[Mapping[str, Mapping[str, object]]],
    max_sequencer_lag_s: float,
    max_l1_blob_basefee_gwei: float,
    max_finality_seconds: float,
) -> Tuple[Optional[BridgeRoute], Optional[Dict[str, float]], List[str], bool]:
    """Return ``(best_route, best_metrics, rejection_reasons, corridor_defined)``."""
    matching = [
        r
        for r in bridge_routes
        if r.source_chain == source_chain and r.dest_chain == dest_chain and r.supports_asset(asset)
    ]
    if not matching:
        return None, None, [], False

    candidates: List[Tuple[Tuple[float, float, str], BridgeRoute, Dict[str, float]]] = []
    all_rejects: List[str] = []
    for route in sorted(matching, key=lambda r: r.route_id):
        gate_reasons = _validate_bridge_route_gate(
            route,
            test_notional_usd,
            chain_health=chain_health,
            max_sequencer_lag_s=max_sequencer_lag_s,
            max_l1_blob_basefee_gwei=max_l1_blob_basefee_gwei,
            max_finality_seconds=max_finality_seconds,
            check_liquidity_cap=True,
        )
        if gate_reasons:
            all_rejects.extend(gate_reasons)
            continue
        metrics = evaluate_bridge_route_cost(
            route,
            max(test_notional_usd, min_batch_usd),
            ann_vol=ann_vol,
            z_risk=z_risk,
            opportunity_cost_apr=opportunity_cost_apr,
            expected_annual_flow_usd=expected_annual_flow_usd,
            min_batch_usd=min_batch_usd,
        )
        sort_key = (
            metrics["amortized_unit_rate"],
            route.finality_seconds,
            route.route_id,
        )
        candidates.append((sort_key, route, metrics))

    if not candidates:
        return None, None, sorted(set(all_rejects)), True
    candidates.sort(key=lambda item: item[0])
    _, best_route, best_metrics = candidates[0]
    return best_route, best_metrics, [], True


def _analytical_cpmm_optimal_qty(
    buy_quote: ChainPoolQuote,
    sell_quote: ChainPoolQuote,
    alpha: float,
) -> float:
    """Cancellation-free closed-form optimal base quantity for CPMM-CPMM cross-chain arb."""
    x_a = float(buy_quote.reserve_quote)
    y_a = float(buy_quote.reserve_base)
    gamma_a = buy_quote.gamma
    x_b = float(sell_quote.reserve_quote)
    y_b = float(sell_quote.reserve_base)
    gamma_b = sell_quote.gamma

    p_a = x_a / y_a
    p_b = x_b / y_b
    ratio = (gamma_a * gamma_b / (1.0 + alpha)) * (p_b / p_a)
    if ratio <= 1.0 or not math.isfinite(ratio):
        return 0.0
    sqrt_r = math.sqrt(ratio)
    sqrt_r_minus_1 = (ratio - 1.0) / (sqrt_r + 1.0)
    return (y_a * y_b * sqrt_r_minus_1) / (y_b * sqrt_r + gamma_b * y_a)


def _solve_optimal_trade_qty(
    buy_quote: ChainPoolQuote,
    sell_quote: ChainPoolQuote,
    q_max: float,
    *,
    alpha: float,
    fixed_gas_usd: float,
    buy_inv: Optional[ChainInventory],
    sell_inv: Optional[ChainInventory],
    ref_price_usd: float,
    skew_aversion: float,
    flashloan_quote_threshold_usd: float,
    flashloan_fee_rate: float,
) -> float:
    """Find exact concave-optimal matched base quantity ``q* in [0, q_max]``."""
    if q_max <= 0.0 or not math.isfinite(q_max):
        return 0.0

    def _net_surplus(q: float) -> float:
        if q <= 0.0:
            return -fixed_gas_usd
        buy_usd, _, ok_b = buy_quote_cost_usd(buy_quote, q)
        sell_usd, _, ok_s = sell_quote_proceeds_usd(sell_quote, q)
        if not (ok_b and ok_s):
            return -1e18
        fl_borrowed = max(0.0, buy_usd - flashloan_quote_threshold_usd)
        fl_cost = fl_borrowed * flashloan_fee_rate
        skew_pen = inventory_skew_penalty_usd(
            q, buy_inv, sell_inv, ref_price_usd, skew_aversion=skew_aversion
        )
        return sell_usd - (1.0 + alpha) * buy_usd - fl_cost - skew_pen - fixed_gas_usd

    # Fast analytical path for pure CPMM-CPMM with zero skew penalty and zero marginal flashloan fee
    if (
        not buy_quote.is_l2_book
        and not sell_quote.is_l2_book
        and skew_aversion == 0.0
        and flashloan_fee_rate == 0.0
    ):
        q_star = _analytical_cpmm_optimal_qty(buy_quote, sell_quote, alpha)
        return min(max(0.0, q_star), q_max)

    # General concave maximization via scipy bounded Brent + exact kink/breakpoint inspection
    candidates: List[float] = [0.0, q_max]
    if math.isfinite(flashloan_quote_threshold_usd) and flashloan_quote_threshold_usd > 0.0:
        q_fl_kink = max_base_qty_for_quote_budget(buy_quote, flashloan_quote_threshold_usd)
        if 0.0 < q_fl_kink < q_max:
            candidates.append(q_fl_kink)
    if not buy_quote.is_l2_book and not sell_quote.is_l2_book:
        q_unc = _analytical_cpmm_optimal_qty(buy_quote, sell_quote, alpha)
        if 0.0 < q_unc < q_max:
            candidates.append(q_unc)
    if buy_quote.is_l2_book:
        acc = 0.0
        for _, sz in buy_quote.asks:
            acc += sz
            if acc < q_max:
                candidates.append(acc)
            else:
                break
    if sell_quote.is_l2_book:
        acc = 0.0
        for _, sz in sell_quote.bids:
            acc += sz
            if acc < q_max:
                candidates.append(acc)
            else:
                break

    # Deduplicate and sort breakpoints to search every smooth concave subinterval
    pts = sorted({float(p) for p in candidates if 0.0 <= p <= q_max})
    best_q = 0.0
    best_val = _net_surplus(0.0)
    for p in pts:
        val = _net_surplus(p)
        if val > best_val:
            best_val = val
            best_q = p

    for left, right in zip(pts[:-1], pts[1:]):
        if right - left <= 1e-12:
            continue
        res = optimize.minimize_scalar(
            lambda x: -_net_surplus(float(x)),
            bounds=(left, right),
            method="bounded",
            options={"xatol": 1e-12, "maxiter": 200},
        )
        cand_q = float(np.clip(res.x, left, right))
        cand_val = _net_surplus(cand_q)
        if cand_val > best_val:
            best_val = cand_val
            best_q = cand_q

    return best_q if best_val > -fixed_gas_usd else 0.0


def detect_cross_chain_dislocations(
    quotes: Sequence[ChainPoolQuote],
    inventories: Optional[Sequence[ChainInventory]] = None,
    bridge_routes: Sequence[BridgeRoute] = DEFAULT_BRIDGE_ROUTES,
    *,
    as_of_ms: Optional[int] = None,
    asset_vols: Optional[Mapping[str, float]] = None,
    chain_health: Optional[Mapping[str, Mapping[str, object]]] = None,
    max_quote_age_ms: int = DEFAULT_MAX_QUOTE_AGE_MS,
    max_clock_skew_ms: int = DEFAULT_MAX_CLOCK_SKEW_MS,
    max_sequencer_lag_s: float = DEFAULT_MAX_SEQUENCER_LAG_S,
    max_oracle_age_ms: int = DEFAULT_MAX_ORACLE_AGE_MS,
    max_l1_blob_basefee_gwei: float = DEFAULT_MAX_L1_BLOB_BASEFEE_GWEI,
    max_total_local_gas_usd: float = DEFAULT_MAX_TOTAL_LOCAL_GAS_USD,
    max_oracle_deviation_bp: Optional[float] = 2_000.0,
    max_finality_seconds: float = 86_400.0 * 14.0,
    min_order_usd: float = MIN_ORDER_USD,
    min_net_profit_usd: float = 0.0,
    sync_latency_s: float = DEFAULT_SYNC_LATENCY_S,
    z_risk: float = DEFAULT_Z_RISK,
    opportunity_cost_apr: float = DEFAULT_OPPORTUNITY_COST_APR,
    inventory_hold_horizon_s: float = 3_600.0,
    expected_annual_flow_usd: float = DEFAULT_ANNUAL_FLOW_USD,
    min_rebalance_batch_usd: float = DEFAULT_MIN_REBALANCE_USD,
    skew_aversion: float = DEFAULT_SKEW_AVERSION,
    allow_flashloan_amplification: bool = True,
    require_rebalance_route: bool = True,
    include_rejected: bool = False,
) -> List[CrossChainArbOpportunity]:
    """Scan N chains for cross-chain dislocations net of CPMM/L2 slippage, gas, and amortized rebalance cost.

    Strictly fail-closed on halted/stale sequencers, stale/future quotes, clock skew,
    L1 blob basefee spikes, oracle failures, and bridge liquidity caps.
    """
    inv_map: Dict[Tuple[str, str], ChainInventory] = {}
    if inventories is not None:
        for inv in inventories:
            inv_map[(inv.chain, inv.asset)] = inv

    # Group quotes by canonical (asset, quote_asset)
    by_pair: Dict[Tuple[str, str], List[ChainPoolQuote]] = {}
    for q in quotes:
        by_pair.setdefault((q.asset, q.quote_asset), []).append(q)

    vol_lookup = {normalize_asset(k): float(v) for k, v in (asset_vols or {}).items()}
    results: List[CrossChainArbOpportunity] = []

    for (asset, quote_asset) in sorted(by_pair.keys()):
        group = sorted(by_pair[(asset, quote_asset)], key=lambda x: (x.chain, x.pool_id))
        ann_vol = vol_lookup.get(asset, DEFAULT_ASSET_VOLS.get(asset, 0.65))
        quote_vol = vol_lookup.get(quote_asset, DEFAULT_ASSET_VOLS.get(quote_asset, 0.005))

        for buy_q in group:
            for sell_q in group:
                if buy_q.chain == sell_q.chain:
                    continue

                eval_ts_ms = (
                    int(as_of_ms)
                    if as_of_ms is not None
                    else max(int(buy_q.timestamp_ms), int(sell_q.timestamp_ms))
                )
                buy_spot = buy_q.spot_price
                sell_spot = sell_q.spot_price
                gross_spread_bp = (
                    ((sell_spot / buy_spot) - 1.0) * BP_DIVISOR if buy_spot > 0.0 else 0.0
                )

                # Only consider pairs where sell spot > buy spot (or marginal bid > marginal ask)
                if sell_spot <= buy_spot:
                    continue

                rejects: List[str] = []
                rejects.extend(
                    _check_quote_gates(
                        buy_q,
                        as_of_ms=as_of_ms,
                        max_quote_age_ms=max_quote_age_ms,
                        max_sequencer_lag_s=max_sequencer_lag_s,
                        max_oracle_age_ms=max_oracle_age_ms,
                        max_l1_blob_basefee_gwei=max_l1_blob_basefee_gwei,
                        max_oracle_deviation_bp=max_oracle_deviation_bp,
                        chain_health=chain_health,
                    )
                )
                rejects.extend(
                    _check_quote_gates(
                        sell_q,
                        as_of_ms=as_of_ms,
                        max_quote_age_ms=max_quote_age_ms,
                        max_sequencer_lag_s=max_sequencer_lag_s,
                        max_oracle_age_ms=max_oracle_age_ms,
                        max_l1_blob_basefee_gwei=max_l1_blob_basefee_gwei,
                        max_oracle_deviation_bp=max_oracle_deviation_bp,
                        chain_health=chain_health,
                    )
                )
                if abs(int(buy_q.timestamp_ms) - int(sell_q.timestamp_ms)) > int(max_clock_skew_ms):
                    rejects.append("cross_chain_clock_skew")

                local_gas = float(buy_q.local_gas_usd) + float(sell_q.local_gas_usd)
                if local_gas > float(max_total_local_gas_usd):
                    rejects.append("gas_spike")

                # Check available pre-positioned inventory & optional 0-bp local flashloan amplification
                buy_inv = inv_map.get((buy_q.chain, asset))
                sell_inv = inv_map.get((sell_q.chain, asset))

                if inventories is not None:
                    if buy_inv is None or sell_inv is None:
                        rejects.append("missing_chain_inventory")
                        avail_quote_usd = 0.0
                        avail_sell_base = 0.0
                        fl_extra_usd = 0.0
                    else:
                        avail_quote_usd = float(buy_inv.quote_usd)
                        avail_sell_base = float(sell_inv.base_units)
                        if (
                            allow_flashloan_amplification
                            and float(buy_q.flashloan_max_usd) > 0.0
                            and float(buy_inv.local_credit_headroom_usd) > 0.0
                        ):
                            fl_extra_usd = min(
                                float(buy_q.flashloan_max_usd),
                                float(buy_inv.local_credit_headroom_usd),
                            )
                        else:
                            fl_extra_usd = 0.0
                else:
                    avail_quote_usd = math.inf
                    avail_sell_base = math.inf
                    fl_extra_usd = float(buy_q.flashloan_max_usd) if allow_flashloan_amplification else 0.0

                if avail_sell_base <= 0.0:
                    rejects.append("insufficient_sell_chain_inventory")
                if avail_quote_usd + fl_extra_usd <= 0.0:
                    rejects.append("insufficient_buy_chain_quote")

                # Select lowest-cost valid bridge route(s) for asynchronous rebalancing
                probe_notional = max(float(min_order_usd), float(min_rebalance_batch_usd))
                base_route, base_rmet, base_rrej, base_corr = _select_best_corridor_route(
                    bridge_routes,
                    buy_q.chain,
                    sell_q.chain,
                    asset,
                    probe_notional,
                    ann_vol=ann_vol,
                    z_risk=z_risk,
                    opportunity_cost_apr=opportunity_cost_apr,
                    expected_annual_flow_usd=expected_annual_flow_usd,
                    min_batch_usd=min_rebalance_batch_usd,
                    chain_health=chain_health,
                    max_sequencer_lag_s=max_sequencer_lag_s,
                    max_l1_blob_basefee_gwei=max_l1_blob_basefee_gwei,
                    max_finality_seconds=max_finality_seconds,
                )
                quote_route, quote_rmet, quote_rrej, quote_corr = _select_best_corridor_route(
                    bridge_routes,
                    sell_q.chain,
                    buy_q.chain,
                    quote_asset,
                    probe_notional,
                    ann_vol=quote_vol,
                    z_risk=z_risk,
                    opportunity_cost_apr=opportunity_cost_apr,
                    expected_annual_flow_usd=expected_annual_flow_usd,
                    min_batch_usd=min_rebalance_batch_usd,
                    chain_health=chain_health,
                    max_sequencer_lag_s=max_sequencer_lag_s,
                    max_l1_blob_basefee_gwei=max_l1_blob_basefee_gwei,
                    max_finality_seconds=max_finality_seconds,
                )

                if base_corr and base_route is None:
                    rejects.extend(base_rrej)
                if quote_corr and quote_route is None:
                    rejects.extend(quote_rrej)
                if require_rebalance_route and base_route is None and quote_route is None:
                    rejects.append("no_valid_rebalance_route")

                amortized_rebal_rate = 0.0
                rebal_route_id: Optional[str] = None
                rebal_batch_usd = 0.0
                if base_rmet is not None and base_route is not None:
                    amortized_rebal_rate += base_rmet["amortized_cash_rate"]
                    rebal_route_id = base_route.route_id
                    rebal_batch_usd = base_rmet["optimal_batch_usd"]
                if quote_rmet is not None and quote_route is not None:
                    amortized_rebal_rate += quote_rmet["amortized_cash_rate"]
                    if rebal_route_id is None:
                        rebal_route_id = quote_route.route_id
                        rebal_batch_usd = quote_rmet["optimal_batch_usd"]
                    else:
                        rebal_route_id = f"{rebal_route_id}+{quote_route.route_id}"

                sync_rate = compute_finality_drift_rate(sync_latency_s, ann_vol, z_risk=1.0)
                opp_cycle_rate = float(opportunity_cost_apr) * (
                    float(inventory_hold_horizon_s) / SECONDS_PER_YEAR
                )
                alpha = amortized_rebal_rate + sync_rate + opp_cycle_rate

                if rejects:
                    if include_rejected:
                        results.append(
                            CrossChainArbOpportunity(
                                asset=asset,
                                asset_class=buy_q.asset_class,
                                buy_chain=buy_q.chain,
                                sell_chain=sell_q.chain,
                                buy_pool_id=buy_q.pool_id,
                                sell_pool_id=sell_q.pool_id,
                                timestamp_ms=eval_ts_ms,
                                buy_quote_ms=int(buy_q.timestamp_ms),
                                sell_quote_ms=int(sell_q.timestamp_ms),
                                optimal_base_qty=0.0,
                                buy_notional_usd=0.0,
                                sell_notional_usd=0.0,
                                buy_effective_px=0.0,
                                sell_effective_px=0.0,
                                gross_spread_bp=gross_spread_bp,
                                effective_spread_bp=0.0,
                                buy_slippage_bp=0.0,
                                sell_slippage_bp=0.0,
                                buy_dex_fee_usd=0.0,
                                sell_dex_fee_usd=0.0,
                                buy_gas_usd=float(buy_q.local_gas_usd),
                                sell_gas_usd=float(sell_q.local_gas_usd),
                                local_gas_usd=local_gas,
                                flashloan_used=False,
                                flashloan_provider=None,
                                flashloan_borrowed_usd=0.0,
                                flashloan_fee_usd=0.0,
                                amortized_rebalance_cost_usd=0.0,
                                amortized_rebalance_bps=amortized_rebal_rate * BP_DIVISOR,
                                rebalance_route_id=rebal_route_id,
                                rebalance_optimal_batch_usd=rebal_batch_usd,
                                inventory_opportunity_cost_usd=0.0,
                                inventory_skew_penalty_usd=0.0,
                                sync_leg_risk_usd=0.0,
                                gross_profit_usd=0.0,
                                net_profit_usd=0.0,
                                net_edge_bp=0.0,
                                naive_bridged_expected_net_usd=0.0,
                                instant_advantage_usd=0.0,
                                accepted=False,
                                rejection_reasons=tuple(sorted(set(rejects))),
                            )
                        )
                    continue

                # Compute physical upper bound on matched base units q_max
                spendable_quote_usd = (
                    max(0.0, avail_quote_usd - float(buy_q.local_gas_usd))
                    if math.isfinite(avail_quote_usd)
                    else math.inf
                )
                total_buy_budget_usd = spendable_quote_usd + fl_extra_usd
                q_from_budget = (
                    max_base_qty_for_quote_budget(buy_q, total_buy_budget_usd)
                    if math.isfinite(total_buy_budget_usd)
                    else math.inf
                )
                q_max = min(
                    _max_buyable_base_qty(buy_q),
                    _max_sellable_base_qty(sell_q),
                    avail_sell_base,
                    q_from_budget,
                )

                fl_fee_rate = float(buy_q.flashloan_fee_bp) / BP_DIVISOR
                ref_px = 0.5 * (buy_spot + sell_spot)

                q_opt = _solve_optimal_trade_qty(
                    buy_q,
                    sell_q,
                    q_max,
                    alpha=alpha,
                    fixed_gas_usd=local_gas,
                    buy_inv=buy_inv,
                    sell_inv=sell_inv,
                    ref_price_usd=ref_px,
                    skew_aversion=skew_aversion if inventories is not None else 0.0,
                    flashloan_quote_threshold_usd=spendable_quote_usd,
                    flashloan_fee_rate=fl_fee_rate,
                )

                buy_usd, buy_fee_usd, ok_buy = buy_quote_cost_usd(buy_q, q_opt)
                sell_usd, sell_fee_usd, ok_sell = sell_quote_proceeds_usd(sell_q, q_opt)

                # If trade size exceeds the probe-selected route cap, try upgrading to a deeper corridor route
                if ok_buy and ok_sell and q_opt > 0.0:
                    need_reopt = False
                    if base_route is not None and buy_usd > float(base_route.max_liquidity_usd) + 1e-9:
                        alt_b, alt_bmet, _, _ = _select_best_corridor_route(
                            bridge_routes,
                            buy_q.chain,
                            sell_q.chain,
                            asset,
                            buy_usd,
                            ann_vol=ann_vol,
                            z_risk=z_risk,
                            opportunity_cost_apr=opportunity_cost_apr,
                            expected_annual_flow_usd=expected_annual_flow_usd,
                            min_batch_usd=min_rebalance_batch_usd,
                            chain_health=chain_health,
                            max_sequencer_lag_s=max_sequencer_lag_s,
                            max_l1_blob_basefee_gwei=max_l1_blob_basefee_gwei,
                            max_finality_seconds=max_finality_seconds,
                        )
                        if alt_b is not None and alt_bmet is not None:
                            base_route, base_rmet = alt_b, alt_bmet
                            need_reopt = True
                    if quote_route is not None and sell_usd > float(quote_route.max_liquidity_usd) + 1e-9:
                        alt_q, alt_qmet, _, _ = _select_best_corridor_route(
                            bridge_routes,
                            sell_q.chain,
                            buy_q.chain,
                            quote_asset,
                            sell_usd,
                            ann_vol=quote_vol,
                            z_risk=z_risk,
                            opportunity_cost_apr=opportunity_cost_apr,
                            expected_annual_flow_usd=expected_annual_flow_usd,
                            min_batch_usd=min_rebalance_batch_usd,
                            chain_health=chain_health,
                            max_sequencer_lag_s=max_sequencer_lag_s,
                            max_l1_blob_basefee_gwei=max_l1_blob_basefee_gwei,
                            max_finality_seconds=max_finality_seconds,
                        )
                        if alt_q is not None and alt_qmet is not None:
                            quote_route, quote_rmet = alt_q, alt_qmet
                            need_reopt = True
                    if need_reopt:
                        amortized_rebal_rate = 0.0
                        rebal_route_id = None
                        rebal_batch_usd = 0.0
                        if base_rmet is not None and base_route is not None:
                            amortized_rebal_rate += base_rmet["amortized_cash_rate"]
                            rebal_route_id = base_route.route_id
                            rebal_batch_usd = base_rmet["optimal_batch_usd"]
                        if quote_rmet is not None and quote_route is not None:
                            amortized_rebal_rate += quote_rmet["amortized_cash_rate"]
                            if rebal_route_id is None:
                                rebal_route_id = quote_route.route_id
                                rebal_batch_usd = quote_rmet["optimal_batch_usd"]
                            else:
                                rebal_route_id = f"{rebal_route_id}+{quote_route.route_id}"
                        alpha = amortized_rebal_rate + sync_rate + opp_cycle_rate
                        q_opt = _solve_optimal_trade_qty(
                            buy_q,
                            sell_q,
                            q_max,
                            alpha=alpha,
                            fixed_gas_usd=local_gas,
                            buy_inv=buy_inv,
                            sell_inv=sell_inv,
                            ref_price_usd=ref_px,
                            skew_aversion=skew_aversion if inventories is not None else 0.0,
                            flashloan_quote_threshold_usd=spendable_quote_usd,
                            flashloan_fee_rate=fl_fee_rate,
                        )
                        buy_usd, buy_fee_usd, ok_buy = buy_quote_cost_usd(buy_q, q_opt)
                        sell_usd, sell_fee_usd, ok_sell = sell_quote_proceeds_usd(sell_q, q_opt)

                # Post-size liquidity cap verification against active rebalance routes
                post_rejects: List[str] = []
                if q_opt <= 0.0 or not ok_buy or not ok_sell:
                    post_rejects.append("no_positive_edge")
                else:
                    if buy_usd < float(min_order_usd) or sell_usd < float(min_order_usd):
                        post_rejects.append("below_min_order")
                    if base_route is not None and buy_usd > float(base_route.max_liquidity_usd) + 1e-9:
                        post_rejects.append("bridge_liquidity_cap_exceeded")
                    if quote_route is not None and sell_usd > float(quote_route.max_liquidity_usd) + 1e-9:
                        post_rejects.append("bridge_liquidity_cap_exceeded")

                if q_opt > 0.0 and ok_buy and ok_sell:
                    buy_eff_px = buy_usd / q_opt
                    sell_eff_px = sell_usd / q_opt
                    eff_spread_bp = ((sell_eff_px / buy_eff_px) - 1.0) * BP_DIVISOR
                    m_ask = buy_q.effective_marginal_ask
                    m_bid = sell_q.effective_marginal_bid
                    buy_slip_bp = (
                        max(0.0, ((buy_eff_px / m_ask) - 1.0) * BP_DIVISOR)
                        if math.isfinite(m_ask) and m_ask > 0.0
                        else 0.0
                    )
                    sell_slip_bp = (
                        max(0.0, (1.0 - (sell_eff_px / m_bid)) * BP_DIVISOR)
                        if m_bid > 0.0
                        else 0.0
                    )
                    fl_borrowed = (
                        max(0.0, buy_usd - spendable_quote_usd)
                        if math.isfinite(spendable_quote_usd)
                        else 0.0
                    )
                    fl_used = fl_borrowed > 1e-9
                    fl_provider = (
                        (buy_q.flashloan_provider or "balancer_v3") if fl_used else None
                    )
                    fl_fee_usd = fl_borrowed * fl_fee_rate
                    amort_rebal_usd = buy_usd * amortized_rebal_rate
                    opp_cost_usd = buy_usd * opp_cycle_rate
                    sync_risk_usd = buy_usd * sync_rate
                    skew_pen_usd = (
                        inventory_skew_penalty_usd(
                            q_opt, buy_inv, sell_inv, ref_px, skew_aversion=skew_aversion
                        )
                        if inventories is not None
                        else 0.0
                    )
                    gross_pnl = sell_usd - buy_usd
                    net_pnl = (
                        gross_pnl
                        - local_gas
                        - fl_fee_usd
                        - amort_rebal_usd
                        - opp_cost_usd
                        - skew_pen_usd
                        - sync_risk_usd
                    )
                    net_edge_bp = (net_pnl / buy_usd) * BP_DIVISOR if buy_usd > 0.0 else 0.0

                    # Honest counterfactual: naive buy->bridge->sell using best base bridge route
                    if base_route is not None:
                        naive_eval = evaluate_naive_bridged_arb(
                            buy_q,
                            sell_q,
                            q_opt,
                            base_route,
                            ann_vol=ann_vol,
                            z_risk=z_risk,
                            opportunity_cost_apr=opportunity_cost_apr,
                        )
                        naive_net = naive_eval["net_pnl_usd"]
                    elif quote_route is not None:
                        naive_eval = evaluate_naive_bridged_arb(
                            buy_q,
                            sell_q,
                            q_opt,
                            quote_route,
                            ann_vol=ann_vol,
                            z_risk=z_risk,
                            opportunity_cost_apr=opportunity_cost_apr,
                        )
                        naive_net = naive_eval["net_pnl_usd"]
                    else:
                        naive_net = net_pnl

                    if net_pnl <= float(min_net_profit_usd):
                        post_rejects.append("negative_net_edge")
                else:
                    buy_usd = 0.0
                    sell_usd = 0.0
                    buy_fee_usd = 0.0
                    sell_fee_usd = 0.0
                    buy_eff_px = 0.0
                    sell_eff_px = 0.0
                    eff_spread_bp = 0.0
                    buy_slip_bp = 0.0
                    sell_slip_bp = 0.0
                    fl_used = False
                    fl_provider = None
                    fl_borrowed = 0.0
                    fl_fee_usd = 0.0
                    amort_rebal_usd = 0.0
                    opp_cost_usd = 0.0
                    sync_risk_usd = 0.0
                    skew_pen_usd = 0.0
                    gross_pnl = 0.0
                    net_pnl = 0.0
                    net_edge_bp = 0.0
                    naive_net = 0.0

                accepted = len(post_rejects) == 0
                if accepted or include_rejected:
                    results.append(
                        CrossChainArbOpportunity(
                            asset=asset,
                            asset_class=buy_q.asset_class,
                            buy_chain=buy_q.chain,
                            sell_chain=sell_q.chain,
                            buy_pool_id=buy_q.pool_id,
                            sell_pool_id=sell_q.pool_id,
                            timestamp_ms=eval_ts_ms,
                            buy_quote_ms=int(buy_q.timestamp_ms),
                            sell_quote_ms=int(sell_q.timestamp_ms),
                            optimal_base_qty=q_opt if accepted else 0.0,
                            buy_notional_usd=buy_usd if accepted else 0.0,
                            sell_notional_usd=sell_usd if accepted else 0.0,
                            buy_effective_px=buy_eff_px,
                            sell_effective_px=sell_eff_px,
                            gross_spread_bp=gross_spread_bp,
                            effective_spread_bp=eff_spread_bp,
                            buy_slippage_bp=buy_slip_bp,
                            sell_slippage_bp=sell_slip_bp,
                            buy_dex_fee_usd=buy_fee_usd,
                            sell_dex_fee_usd=sell_fee_usd,
                            buy_gas_usd=float(buy_q.local_gas_usd),
                            sell_gas_usd=float(sell_q.local_gas_usd),
                            local_gas_usd=local_gas,
                            flashloan_used=fl_used,
                            flashloan_provider=fl_provider,
                            flashloan_borrowed_usd=fl_borrowed,
                            flashloan_fee_usd=fl_fee_usd,
                            amortized_rebalance_cost_usd=amort_rebal_usd,
                            amortized_rebalance_bps=amortized_rebal_rate * BP_DIVISOR,
                            rebalance_route_id=rebal_route_id,
                            rebalance_optimal_batch_usd=rebal_batch_usd,
                            inventory_opportunity_cost_usd=opp_cost_usd,
                            inventory_skew_penalty_usd=skew_pen_usd,
                            sync_leg_risk_usd=sync_risk_usd,
                            gross_profit_usd=gross_pnl,
                            net_profit_usd=net_pnl,
                            net_edge_bp=net_edge_bp,
                            naive_bridged_expected_net_usd=naive_net,
                            instant_advantage_usd=net_pnl - naive_net,
                            accepted=accepted,
                            rejection_reasons=tuple(sorted(set(post_rejects))),
                        )
                    )

    results.sort(
        key=lambda o: (
            0 if o.accepted else 1,
            -o.net_profit_usd,
            o.asset,
            o.buy_chain,
            o.sell_chain,
            o.buy_pool_id,
            o.sell_pool_id,
        )
    )
    return results


# ---------------------------------------------------------------------------
# Optimal Multi-Chain Batch Bridge Rebalance Planner (1e-12 Unit Conservation)
# ---------------------------------------------------------------------------


def optimize_bridge_rebalance_plan(
    inventories: Sequence[ChainInventory],
    bridge_routes: Sequence[BridgeRoute] = DEFAULT_BRIDGE_ROUTES,
    *,
    asset: Optional[str] = None,
    asset_price_usd: float = 1.0,
    is_quote_asset: bool = False,
    ann_vol: Optional[float] = None,
    z_risk: float = DEFAULT_Z_RISK,
    opportunity_cost_apr: float = DEFAULT_OPPORTUNITY_COST_APR,
    expected_annual_flow_usd: float = DEFAULT_ANNUAL_FLOW_USD,
    min_transfer_usd: float = DEFAULT_MIN_REBALANCE_USD,
    timestamp_ms: int = 0,
    pending_inbound_units: Optional[Mapping[str, float]] = None,
    chain_health: Optional[Mapping[str, Mapping[str, object]]] = None,
    max_sequencer_lag_s: float = DEFAULT_MAX_SEQUENCER_LAG_S,
    max_l1_blob_basefee_gwei: float = DEFAULT_MAX_L1_BLOB_BASEFEE_GWEI,
    max_finality_seconds: float = 86_400.0 * 14.0,
    allow_partial_fill: bool = True,
    deduct_proportional_fee_from_asset: bool = False,
    enforce_dynamic_batch_trigger: bool = False,
    batch_trigger_fraction: float = 1.0,
) -> RebalancePlan:
    """Plan lowest-total-cost cross-chain batch bridge transfers conserving total units to 1e-12.

    Minimizes per transfer:
        fixed_fee_usd + proportional_fee_usd + z * sigma * sqrt(finality_s / 31_536_000) * Q
        + (opportunity_cost_apr + risk_tier_annual_rate) * (finality_s / 31_536_000) * Q
    subject to bridge liquidity caps, sequencer/blob risk gates, and per-chain min-buffer retention.
    """
    if not _is_finite_pos(asset_price_usd):
        raise ValueError(f"asset_price_usd must be finite and > 0, got {asset_price_usd!r}")
    if not inventories:
        norm_sym = normalize_asset(asset or ("USDC" if is_quote_asset else "ETH"))
        return RebalancePlan(
            asset=norm_sym,
            is_quote_asset=bool(is_quote_asset),
            timestamp_ms=int(timestamp_ms),
            legs=(),
            rejected_routes=(),
            unmet_deficits={},
            pre_chain_units={},
            post_chain_units={},
            total_gross_units=0.0,
            total_fee_units=0.0,
            total_net_units=0.0,
            pre_total_units=0.0,
            post_total_units_plus_fees=0.0,
            unit_conservation_error=0.0,
            total_fixed_fee_usd=0.0,
            total_proportional_fee_usd=0.0,
            total_finality_drift_risk_usd=0.0,
            total_effective_cost_usd=0.0,
            optimal_batch_usd=0.0,
        )

    if is_quote_asset:
        target_asset = normalize_asset(asset or "USDC")
        # Aggregate per-chain quote USD across inventories (one entry per chain expected)
        by_chain: Dict[str, ChainInventory] = {}
        for inv in inventories:
            if inv.chain in by_chain:
                prev = by_chain[inv.chain]
                by_chain[inv.chain] = replace(
                    prev,
                    quote_usd=prev.quote_usd + inv.quote_usd,
                    target_quote_usd=prev.target_quote_usd + inv.target_quote_usd,
                    min_quote_buffer_usd=prev.min_quote_buffer_usd + inv.min_quote_buffer_usd,
                )
            else:
                by_chain[inv.chain] = inv
        pre_units = {ch: float(inv.quote_usd) for ch, inv in sorted(by_chain.items())}
        target_units = {ch: float(inv.target_quote_usd) for ch, inv in sorted(by_chain.items())}
        min_buffers = {ch: float(inv.min_quote_buffer_usd) for ch, inv in sorted(by_chain.items())}
        px = 1.0
    else:
        target_asset = normalize_asset(asset or inventories[0].asset)
        filtered = [inv for inv in inventories if inv.asset == target_asset]
        by_chain = {}
        for inv in filtered:
            if inv.chain in by_chain:
                prev = by_chain[inv.chain]
                by_chain[inv.chain] = replace(
                    prev,
                    base_units=prev.base_units + inv.base_units,
                    target_base_units=prev.target_base_units + inv.target_base_units,
                    min_base_buffer=prev.min_base_buffer + inv.min_base_buffer,
                )
            else:
                by_chain[inv.chain] = inv
        pre_units = {ch: float(inv.base_units) for ch, inv in sorted(by_chain.items())}
        target_units = {ch: float(inv.target_base_units) for ch, inv in sorted(by_chain.items())}
        min_buffers = {ch: float(inv.min_base_buffer) for ch, inv in sorted(by_chain.items())}
        px = float(asset_price_usd)

    eff_vol = (
        float(ann_vol)
        if ann_vol is not None
        else DEFAULT_ASSET_VOLS.get(target_asset, 0.005 if is_quote_asset else 0.65)
    )
    inbound = {normalize_chain(k): float(v) for k, v in (pending_inbound_units or {}).items()}

    # Mutable state for exact conservation tracking
    post_units = dict(pre_units)
    surplus_units: Dict[str, float] = {}
    deficit_units: Dict[str, float] = {}

    for ch in sorted(pre_units.keys()):
        avail = pre_units[ch]
        tgt = target_units[ch]
        floor_buf = max(tgt, min_buffers[ch])
        surp = max(0.0, avail - floor_buf)
        # Never breach min_buffer even if target < min_buffer
        surp = min(surp, max(0.0, avail - min_buffers[ch]))
        eff_level = avail + inbound.get(ch, 0.0)
        defic = max(0.0, tgt - eff_level)
        if surp > 1e-12:
            surplus_units[ch] = surp
        if defic > 1e-12:
            deficit_units[ch] = defic

    # Remaining route liquidity caps across the batch plan
    rem_liq_usd: Dict[str, float] = {r.route_id: float(r.max_liquidity_usd) for r in bridge_routes}
    rejected_records: List[Dict[str, object]] = []
    seen_rejected: set[Tuple[str, str]] = set()
    legs: List[RebalanceLeg] = []
    unmet: Dict[str, float] = {}

    def _record_reject(route: BridgeRoute, reason: str, req_usd: float) -> None:
        key = (route.route_id, reason)
        if key in seen_rejected:
            return
        seen_rejected.add(key)
        rejected_records.append(
            {
                "route_id": route.route_id,
                "protocol": route.protocol,
                "source_chain": route.source_chain,
                "dest_chain": route.dest_chain,
                "asset": target_asset,
                "reason": reason,
                "requested_usd": req_usd,
                "max_liquidity_usd": route.max_liquidity_usd,
            }
        )

    seq_no = 0
    min_units = float(min_transfer_usd) / px
    q_star_summary = 0.0

    # Process deficit chains deterministically (largest USD deficit first, then chain name)
    ordered_deficits = sorted(deficit_units.keys(), key=lambda ch: (-deficit_units[ch] * px, ch))

    for dst in ordered_deficits:
        rem_def_units = deficit_units[dst]
        urgent_below_buffer = (pre_units[dst] + inbound.get(dst, 0.0)) < min_buffers[dst] - 1e-12

        while rem_def_units > 1e-12:
            rem_def_usd = rem_def_units * px
            if rem_def_usd < float(min_transfer_usd) - 1e-9:
                if rem_def_units > 1e-12:
                    unmet[dst] = unmet.get(dst, 0.0) + rem_def_units
                break

            candidates: List[
                Tuple[Tuple[float, float, float, str, str], str, BridgeRoute, float, Dict[str, float]]
            ] = []

            for src in sorted(surplus_units.keys()):
                if src == dst or surplus_units[src] <= 1e-12:
                    continue
                avail_src_units = surplus_units[src]
                # Extra hard guard: never breach source chain min_buffer
                max_safe_src_units = max(0.0, post_units[src] - min_buffers[src])
                avail_src_units = min(avail_src_units, max_safe_src_units)
                if avail_src_units * px < float(min_transfer_usd) - 1e-9:
                    continue

                desired_units = min(rem_def_units, avail_src_units)
                desired_usd = desired_units * px

                pair_routes = sorted(
                    (
                        r
                        for r in bridge_routes
                        if r.source_chain == src
                        and r.dest_chain == dst
                        and r.supports_asset(target_asset)
                    ),
                    key=lambda r: r.route_id,
                )
                for route in pair_routes:
                    cap_usd = rem_liq_usd.get(route.route_id, 0.0)
                    # Check non-liquidity gates first
                    gate_reasons = _validate_bridge_route_gate(
                        route,
                        desired_usd,
                        chain_health=chain_health,
                        max_sequencer_lag_s=max_sequencer_lag_s,
                        max_l1_blob_basefee_gwei=max_l1_blob_basefee_gwei,
                        max_finality_seconds=max_finality_seconds,
                        check_liquidity_cap=False,
                    )
                    if gate_reasons:
                        for rsn in gate_reasons:
                            _record_reject(route, rsn, desired_usd)
                        continue

                    if cap_usd <= 0.0:
                        _record_reject(route, "bridge_liquidity_cap_exceeded", desired_usd)
                        continue
                    if desired_usd > cap_usd + 1e-9:
                        if not allow_partial_fill or cap_usd < float(min_transfer_usd) - 1e-9:
                            _record_reject(route, "bridge_liquidity_cap_exceeded", desired_usd)
                            continue
                        _record_reject(route, "bridge_liquidity_cap_clamped", desired_usd)
                        send_usd = cap_usd
                    else:
                        send_usd = desired_usd

                    send_units = send_usd / px
                    # Re-check min_buffer guard after float division
                    send_units = min(send_units, avail_src_units, rem_def_units)
                    send_usd = send_units * px
                    if send_usd < float(min_transfer_usd) - 1e-9:
                        continue

                    cost = evaluate_bridge_route_cost(
                        route,
                        send_usd,
                        ann_vol=eff_vol,
                        z_risk=z_risk,
                        opportunity_cost_apr=opportunity_cost_apr,
                        expected_annual_flow_usd=expected_annual_flow_usd,
                        min_batch_usd=min_transfer_usd,
                    )

                    # Optional dynamic batch trigger gate: wait until deficit reaches Q* unless urgent
                    if enforce_dynamic_batch_trigger and not urgent_below_buffer:
                        trigger_usd = min(
                            cost["optimal_batch_usd"] * float(batch_trigger_fraction),
                            max(target_units[dst] * px * 0.50, float(min_transfer_usd)),
                        )
                        if send_usd < trigger_usd - 1e-9:
                            continue

                    sort_key = (
                        cost["effective_cost_bps"],
                        cost["total_effective_cost_usd"],
                        float(route.finality_seconds),
                        src,
                        route.route_id,
                    )
                    candidates.append((sort_key, src, route, send_units, cost))

            if not candidates:
                unmet[dst] = unmet.get(dst, 0.0) + rem_def_units
                break

            candidates.sort(key=lambda item: item[0])
            _, best_src, best_route, gross_units, best_cost = candidates[0]
            gross_usd = gross_units * px

            if deduct_proportional_fee_from_asset:
                fee_units = gross_units * (float(best_route.proportional_fee_bps) / BP_DIVISOR)
            else:
                fee_units = 0.0
            net_units = gross_units - fee_units

            seq_no += 1
            xfer_id = _deterministic_transfer_id(
                timestamp_ms,
                seq_no,
                best_src,
                dst,
                target_asset,
                best_route.route_id,
                gross_units,
            )

            # Update balances and remaining capacities atomically
            post_units[best_src] -= gross_units
            post_units[dst] += net_units
            surplus_units[best_src] = max(0.0, surplus_units[best_src] - gross_units)
            rem_def_units = max(0.0, rem_def_units - net_units)
            rem_liq_usd[best_route.route_id] = max(0.0, rem_liq_usd[best_route.route_id] - gross_usd)
            q_star_summary = max(q_star_summary, best_cost["optimal_batch_usd"])

            legs.append(
                RebalanceLeg(
                    transfer_id=xfer_id,
                    source_chain=best_src,
                    dest_chain=dst,
                    asset=target_asset,
                    is_quote_asset=bool(is_quote_asset),
                    route_id=best_route.route_id,
                    protocol=best_route.protocol,
                    gross_units=gross_units,
                    fee_units=fee_units,
                    net_units=net_units,
                    gross_notional_usd=gross_usd,
                    fixed_fee_usd=best_cost["fixed_fee_usd"],
                    proportional_fee_usd=best_cost["proportional_fee_usd"],
                    finality_drift_risk_usd=best_cost["finality_drift_risk_usd"],
                    bridge_tier_risk_usd=best_cost["bridge_tier_risk_usd"],
                    opportunity_cost_usd=best_cost["opportunity_cost_usd"],
                    total_effective_cost_usd=best_cost["total_effective_cost_usd"],
                    effective_cost_bps=best_cost["effective_cost_bps"],
                    finality_seconds=float(best_route.finality_seconds),
                    optimal_batch_usd=best_cost["optimal_batch_usd"],
                )
            )

    pre_total = float(math.fsum(pre_units.values()))
    total_gross = float(math.fsum(leg.gross_units for leg in legs))
    total_fee_u = float(math.fsum(leg.fee_units for leg in legs))
    total_net = float(math.fsum(leg.net_units for leg in legs))
    post_total_plus_fees = float(math.fsum(post_units.values()) + total_fee_u)
    conservation_err = abs(pre_total - post_total_plus_fees)

    return RebalancePlan(
        asset=target_asset,
        is_quote_asset=bool(is_quote_asset),
        timestamp_ms=int(timestamp_ms),
        legs=tuple(legs),
        rejected_routes=tuple(rejected_records),
        unmet_deficits=unmet,
        pre_chain_units=pre_units,
        post_chain_units=post_units,
        total_gross_units=total_gross,
        total_fee_units=total_fee_u,
        total_net_units=total_net,
        pre_total_units=pre_total,
        post_total_units_plus_fees=post_total_plus_fees,
        unit_conservation_error=conservation_err,
        total_fixed_fee_usd=float(math.fsum(leg.fixed_fee_usd for leg in legs)),
        total_proportional_fee_usd=float(math.fsum(leg.proportional_fee_usd for leg in legs)),
        total_finality_drift_risk_usd=float(math.fsum(leg.finality_drift_risk_usd for leg in legs)),
        total_effective_cost_usd=float(math.fsum(leg.total_effective_cost_usd for leg in legs)),
        optimal_batch_usd=q_star_summary,
    )


# ---------------------------------------------------------------------------
# Strictly Causal Multi-Chain Stream Simulator (In-Transit Lockup + Conservation)
# ---------------------------------------------------------------------------


def simulate_cross_chain_arb_causal(
    events: Sequence[CrossChainMarketEvent],
    initial_inventories: Sequence[ChainInventory],
    bridge_routes: Sequence[BridgeRoute] = DEFAULT_BRIDGE_ROUTES,
    *,
    initial_in_transit: Sequence[InTransitTransfer] = (),
    initial_prices_usd: Optional[Mapping[str, float]] = None,
    max_quote_age_ms: int = DEFAULT_MAX_QUOTE_AGE_MS,
    max_clock_skew_ms: int = DEFAULT_MAX_CLOCK_SKEW_MS,
    max_sequencer_lag_s: float = DEFAULT_MAX_SEQUENCER_LAG_S,
    max_oracle_age_ms: int = DEFAULT_MAX_ORACLE_AGE_MS,
    max_l1_blob_basefee_gwei: float = DEFAULT_MAX_L1_BLOB_BASEFEE_GWEI,
    max_total_local_gas_usd: float = DEFAULT_MAX_TOTAL_LOCAL_GAS_USD,
    max_oracle_deviation_bp: Optional[float] = 2_000.0,
    max_finality_seconds: float = 86_400.0 * 14.0,
    min_order_usd: float = MIN_ORDER_USD,
    min_net_profit_usd: float = 0.0,
    sync_latency_s: float = DEFAULT_SYNC_LATENCY_S,
    z_risk: float = DEFAULT_Z_RISK,
    opportunity_cost_apr: float = DEFAULT_OPPORTUNITY_COST_APR,
    inventory_hold_horizon_s: float = 3_600.0,
    expected_annual_flow_usd: float = DEFAULT_ANNUAL_FLOW_USD,
    min_rebalance_batch_usd: float = DEFAULT_MIN_REBALANCE_USD,
    skew_aversion: float = DEFAULT_SKEW_AVERSION,
    allow_flashloan_amplification: bool = True,
    rebalance_base_assets: bool = True,
    rebalance_quote_asset: bool = True,
    enforce_dynamic_batch_trigger: bool = True,
    batch_trigger_fraction: float = 0.50,
    deduct_proportional_fee_from_asset: bool = False,
) -> CrossChainSimulationSummary:
    """Strictly causal multi-chain simulation with in-transit bridge lockup and 1e-12 conservation.

    At every timestamp ``t_k``:
      1. Rejects out-of-order events (``t_k < t_{k-1}``) with zero state mutation.
      2. Accrues causal opportunity cost over ``dt_k = (t_k - t_{k-1}) / 1000``.
      3. Settles ONLY matured in-transit bridge transfers with ``arrival_ts_ms <= t_k``.
         In-flight transfers remain locked and unspendable on BOTH source and destination chains.
      4. Scans fresh, live quotes causally at ``as_of_ms = t_k`` and executes accepted trades
         using only currently available (non-in-transit) inventory.
      5. Dispatches optimal batch bridge rebalances when inventory skew hits dynamic threshold
         ``Q*`` or min-buffer floor, immediately debiting source chain into ``InTransitTransfer``.
    """
    if not initial_inventories:
        raise ValueError("initial_inventories must be non-empty")

    # Initialize mutable inventory ledger keyed by (chain, asset)
    inv_state: Dict[Tuple[str, str], ChainInventory] = {}
    for inv in initial_inventories:
        key = (inv.chain, inv.asset)
        if key in inv_state:
            raise ValueError(f"Duplicate initial ChainInventory for {key}")
        inv_state[key] = inv

    assets_tracked = sorted({inv.asset for inv in initial_inventories})
    active_in_transit: List[InTransitTransfer] = list(initial_in_transit)
    initial_total_base: Dict[str, float] = {
        a: float(
            math.fsum(inv.base_units for inv in initial_inventories if inv.asset == a)
            + math.fsum(
                tr.net_units for tr in active_in_transit if (not tr.is_quote_asset and tr.asset == a)
            )
        )
        for a in assets_tracked
    }
    fee_units_sink: Dict[str, float] = {a: 0.0 for a in assets_tracked}

    # Causal mark prices initialized strictly from explicit initial_prices_usd or event[0] quotes
    last_causal_price: Dict[str, float] = {
        normalize_asset(k): float(v) for k, v in (initial_prices_usd or {}).items()
    }
    if events:
        first_quotes_by_asset: Dict[str, List[float]] = {}
        for q in events[0].quotes:
            if q.timestamp_ms <= events[0].timestamp_ms and q.spot_price > 0.0:
                first_quotes_by_asset.setdefault(q.asset, []).append(q.spot_price)
        for a, pxs in first_quotes_by_asset.items():
            if a not in last_causal_price:
                last_causal_price[a] = float(np.median(pxs))
    for a in assets_tracked:
        last_causal_price.setdefault(a, 1.0)

    def _total_deployed_usd(
        cur_inv: Mapping[Tuple[str, str], ChainInventory],
        cur_transit: Sequence[InTransitTransfer],
        prices: Mapping[str, float],
    ) -> float:
        total = 0.0
        for inv in cur_inv.values():
            total += float(inv.base_units) * float(prices.get(inv.asset, 1.0))
            total += float(inv.quote_usd)
        for tr in cur_transit:
            if tr.is_quote_asset:
                total += float(tr.net_units)
            else:
                total += float(tr.net_units) * float(prices.get(tr.asset, 1.0))
        return total

    initial_deployed_usd = _total_deployed_usd(inv_state, active_in_transit, last_causal_price)

    gross_trade_pnl = 0.0
    total_local_gas = 0.0
    total_fl_fee = 0.0
    total_bridge_fee = 0.0
    total_opp_cost = 0.0
    total_naive_counterfactual = 0.0
    n_trades_total = 0
    n_rebal_dispatched = 0
    n_rebal_settled = 0
    global_xfer_seq = 0
    max_cons_err = 0.0
    prev_ts_ms: Optional[int] = None
    first_valid_ts_ms: Optional[int] = None
    last_valid_ts_ms: Optional[int] = None
    steps: List[SimulationStepRecord] = []

    def _compute_conservation_errors() -> Dict[str, float]:
        errs: Dict[str, float] = {}
        for a in assets_tracked:
            avail_sum = math.fsum(
                inv.base_units for inv in inv_state.values() if inv.asset == a
            )
            transit_sum = math.fsum(
                tr.net_units for tr in active_in_transit if (not tr.is_quote_asset and tr.asset == a)
            )
            sink = fee_units_sink[a]
            errs[a] = abs((avail_sum + transit_sum + sink) - initial_total_base[a])
        return errs

    def _sync_in_transit_fields() -> None:
        in_base: Dict[Tuple[str, str], float] = {}
        in_quote: Dict[str, float] = {}
        for tr in active_in_transit:
            if tr.is_quote_asset:
                in_quote[tr.dest_chain] = in_quote.get(tr.dest_chain, 0.0) + tr.net_units
            else:
                key = (tr.dest_chain, tr.asset)
                in_base[key] = in_base.get(key, 0.0) + tr.net_units
        for key, inv in list(inv_state.items()):
            inv_state[key] = replace(
                inv,
                in_transit_base_units=in_base.get(key, 0.0),
                in_transit_quote_usd=in_quote.get(inv.chain, 0.0),
            )

    for event in events:
        ts_ms = int(event.timestamp_ms)
        if prev_ts_ms is not None and ts_ms < prev_ts_ms:
            errs = _compute_conservation_errors()
            step_err = max(errs.values()) if errs else 0.0
            max_cons_err = max(max_cons_err, step_err)
            steps.append(
                SimulationStepRecord(
                    timestamp_ms=ts_ms,
                    accepted=False,
                    rejection_reasons=("out_of_order",),
                    trades=(),
                    rebalances_dispatched=(),
                    rebalances_settled=(),
                    active_in_transit_count=len(active_in_transit),
                    in_transit_base_by_asset={
                        a: float(
                            math.fsum(
                                tr.net_units
                                for tr in active_in_transit
                                if not tr.is_quote_asset and tr.asset == a
                            )
                        )
                        for a in assets_tracked
                    },
                    in_transit_quote_usd=float(
                        math.fsum(tr.net_units for tr in active_in_transit if tr.is_quote_asset)
                    ),
                    available_base_by_chain_asset={
                        k: float(v.base_units) for k, v in sorted(inv_state.items())
                    },
                    available_quote_by_chain={
                        ch: float(
                            math.fsum(v.quote_usd for v in inv_state.values() if v.chain == ch)
                        )
                        for ch in sorted({v.chain for v in inv_state.values()})
                    },
                    step_gross_pnl_usd=0.0,
                    step_local_gas_usd=0.0,
                    step_flashloan_fee_usd=0.0,
                    step_bridge_fee_usd=0.0,
                    step_opportunity_cost_usd=0.0,
                    cumulative_realized_net_pnl_usd=gross_trade_pnl
                    - total_local_gas
                    - total_fl_fee
                    - total_bridge_fee,
                    cumulative_economic_net_pnl_usd=gross_trade_pnl
                    - total_local_gas
                    - total_fl_fee
                    - total_bridge_fee
                    - total_opp_cost,
                    max_unit_conservation_error=step_err,
                )
            )
            continue

        # 1. Causal elapsed opportunity cost over (prev_ts_ms, ts_ms] using prior causal marks
        if prev_ts_ms is not None and ts_ms > prev_ts_ms:
            dt_s = (ts_ms - prev_ts_ms) / 1000.0
            prior_capital = _total_deployed_usd(inv_state, active_in_transit, last_causal_price)
            step_opp_cost = prior_capital * float(opportunity_cost_apr) * (dt_s / SECONDS_PER_YEAR)
            total_opp_cost += step_opp_cost
        else:
            step_opp_cost = 0.0

        if first_valid_ts_ms is None:
            first_valid_ts_ms = ts_ms
        prev_ts_ms = ts_ms
        last_valid_ts_ms = ts_ms

        # Update causal mark prices using strictly non-future, fresh quotes at ts_ms
        px_by_asset: Dict[str, List[float]] = {}
        for q in event.quotes:
            if (
                int(q.timestamp_ms) > 0
                and int(q.timestamp_ms) <= ts_ms
                and (ts_ms - int(q.timestamp_ms)) <= int(max_quote_age_ms)
                and q.sequencer_live
                and q.oracle_live
                and q.spot_price > 0.0
            ):
                px_by_asset.setdefault(q.asset, []).append(q.spot_price)
        for a, pxs in px_by_asset.items():
            last_causal_price[a] = float(np.median(pxs))

        # 2. Settle matured in-transit bridge transfers (arrival_ts_ms <= ts_ms)
        still_in_flight: List[InTransitTransfer] = []
        settled_now: List[InTransitTransfer] = []
        active_in_transit.sort(key=lambda tr: (tr.arrival_ts_ms, tr.transfer_id))
        for tr in active_in_transit:
            if tr.arrival_ts_ms <= ts_ms:
                settled_now.append(tr)
                n_rebal_settled += 1
                if tr.is_quote_asset:
                    # Credit destination chain's quote balance (repaying any local borrowed_quote_usd first)
                    dst_keys = sorted(k for k in inv_state.keys() if k[0] == tr.dest_chain)
                    if dst_keys:
                        dst_inv = inv_state[dst_keys[0]]
                        repay = min(dst_inv.borrowed_quote_usd, tr.net_units)
                        remainder = tr.net_units - repay
                        inv_state[dst_keys[0]] = replace(
                            dst_inv,
                            quote_usd=dst_inv.quote_usd + remainder,
                            borrowed_quote_usd=dst_inv.borrowed_quote_usd - repay,
                        )
                else:
                    dst_key = (tr.dest_chain, tr.asset)
                    dst_inv = inv_state[dst_key]
                    inv_state[dst_key] = replace(
                        dst_inv,
                        base_units=dst_inv.base_units + tr.net_units,
                    )
            else:
                still_in_flight.append(tr)
        active_in_transit = still_in_flight
        _sync_in_transit_fields()

        # 3. Detect & execute cross-chain dislocations causally at as_of_ms = ts_ms
        ev_vols = dict(event.asset_vols) if event.asset_vols else {}
        opportunities = detect_cross_chain_dislocations(
            event.quotes,
            inventories=list(inv_state.values()),
            bridge_routes=bridge_routes,
            as_of_ms=ts_ms,
            asset_vols=ev_vols,
            chain_health=event.chain_health,
            max_quote_age_ms=max_quote_age_ms,
            max_clock_skew_ms=max_clock_skew_ms,
            max_sequencer_lag_s=max_sequencer_lag_s,
            max_oracle_age_ms=max_oracle_age_ms,
            max_l1_blob_basefee_gwei=max_l1_blob_basefee_gwei,
            max_total_local_gas_usd=max_total_local_gas_usd,
            max_oracle_deviation_bp=max_oracle_deviation_bp,
            max_finality_seconds=max_finality_seconds,
            min_order_usd=min_order_usd,
            min_net_profit_usd=min_net_profit_usd,
            sync_latency_s=sync_latency_s,
            z_risk=z_risk,
            opportunity_cost_apr=opportunity_cost_apr,
            inventory_hold_horizon_s=inventory_hold_horizon_s,
            expected_annual_flow_usd=expected_annual_flow_usd,
            min_rebalance_batch_usd=min_rebalance_batch_usd,
            skew_aversion=skew_aversion,
            allow_flashloan_amplification=allow_flashloan_amplification,
            require_rebalance_route=True,
            include_rejected=False,
        )

        executed_trades: List[CrossChainArbOpportunity] = []
        step_gross = 0.0
        step_gas = 0.0
        step_fl = 0.0
        used_pool_ids: set[str] = set()

        for opp in opportunities:
            if not opp.accepted or opp.optimal_base_qty <= 0.0:
                continue
            # Avoid double-hitting the exact same pool snapshot twice in one tick
            if opp.buy_pool_id in used_pool_ids or opp.sell_pool_id in used_pool_ids:
                continue
            b_key = (opp.buy_chain, opp.asset)
            s_key = (opp.sell_chain, opp.asset)
            if b_key not in inv_state or s_key not in inv_state:
                continue
            b_inv = inv_state[b_key]
            s_inv = inv_state[s_key]

            # Strict non-double-spend check against live available balances
            if s_inv.base_units + 1e-12 < opp.optimal_base_qty:
                continue
            max_buy_cap = b_inv.quote_usd + (
                b_inv.local_credit_headroom_usd if allow_flashloan_amplification else 0.0
            )
            total_buy_cash_need = opp.buy_notional_usd + opp.buy_gas_usd + opp.flashloan_fee_usd
            if max_buy_cap + 1e-9 < opp.buy_notional_usd:
                continue

            # Commit exact matched base transfer (+q on buy_chain, -q on sell_chain)
            used_cash = min(b_inv.quote_usd, total_buy_cash_need)
            new_borrow = max(0.0, total_buy_cash_need - b_inv.quote_usd)
            inv_state[b_key] = replace(
                b_inv,
                base_units=b_inv.base_units + opp.optimal_base_qty,
                quote_usd=max(0.0, b_inv.quote_usd - used_cash),
                borrowed_quote_usd=b_inv.borrowed_quote_usd + new_borrow,
                local_credit_headroom_usd=max(0.0, b_inv.local_credit_headroom_usd - new_borrow),
            )
            inv_state[s_key] = replace(
                s_inv,
                base_units=max(0.0, s_inv.base_units - opp.optimal_base_qty),
                quote_usd=max(0.0, s_inv.quote_usd + opp.sell_notional_usd - opp.sell_gas_usd),
            )

            used_pool_ids.add(opp.buy_pool_id)
            used_pool_ids.add(opp.sell_pool_id)
            executed_trades.append(opp)
            n_trades_total += 1
            step_gross += opp.gross_profit_usd
            step_gas += opp.local_gas_usd
            step_fl += opp.flashloan_fee_usd
            total_naive_counterfactual += opp.naive_bridged_expected_net_usd

        gross_trade_pnl += step_gross
        total_local_gas += step_gas
        total_fl_fee += step_fl

        # 4. Automatic dynamic batch bridge rebalancing (funds debited immediately -> in-transit!)
        dispatched_now: List[InTransitTransfer] = []
        step_bridge_fee = 0.0

        if rebalance_base_assets:
            for a in assets_tracked:
                a_invs = [inv for inv in inv_state.values() if inv.asset == a]
                if len(a_invs) < 2:
                    continue
                pending_in_a: Dict[str, float] = {}
                for tr in active_in_transit:
                    if not tr.is_quote_asset and tr.asset == a:
                        pending_in_a[tr.dest_chain] = pending_in_a.get(tr.dest_chain, 0.0) + tr.net_units
                plan = optimize_bridge_rebalance_plan(
                    a_invs,
                    bridge_routes,
                    asset=a,
                    asset_price_usd=last_causal_price.get(a, 1.0),
                    is_quote_asset=False,
                    ann_vol=ev_vols.get(a, DEFAULT_ASSET_VOLS.get(a, 0.65)),
                    z_risk=z_risk,
                    opportunity_cost_apr=opportunity_cost_apr,
                    expected_annual_flow_usd=expected_annual_flow_usd,
                    min_transfer_usd=min_rebalance_batch_usd,
                    timestamp_ms=ts_ms,
                    pending_inbound_units=pending_in_a,
                    chain_health=event.chain_health,
                    max_sequencer_lag_s=max_sequencer_lag_s,
                    max_l1_blob_basefee_gwei=max_l1_blob_basefee_gwei,
                    max_finality_seconds=max_finality_seconds,
                    allow_partial_fill=True,
                    deduct_proportional_fee_from_asset=deduct_proportional_fee_from_asset,
                    enforce_dynamic_batch_trigger=enforce_dynamic_batch_trigger,
                    batch_trigger_fraction=batch_trigger_fraction,
                )
                for leg in plan.legs:
                    src_key = (leg.source_chain, a)
                    src_inv = inv_state[src_key]
                    if src_inv.base_units + 1e-12 < leg.gross_units:
                        continue
                    global_xfer_seq += 1
                    xfer_id = _deterministic_transfer_id(
                        ts_ms,
                        global_xfer_seq,
                        leg.source_chain,
                        leg.dest_chain,
                        a,
                        leg.route_id,
                        leg.gross_units,
                    )
                    fee_cash = leg.fixed_fee_usd + (
                        0.0 if deduct_proportional_fee_from_asset else leg.proportional_fee_usd
                    )
                    inv_state[src_key] = replace(
                        src_inv,
                        base_units=max(0.0, src_inv.base_units - leg.gross_units),
                        quote_usd=max(0.0, src_inv.quote_usd - min(src_inv.quote_usd, fee_cash)),
                    )
                    fee_units_sink[a] += leg.fee_units
                    step_bridge_fee += leg.fixed_fee_usd + leg.proportional_fee_usd
                    arrival_ms = ts_ms + int(round(leg.finality_seconds * 1000.0))
                    tr = InTransitTransfer(
                        transfer_id=xfer_id,
                        route_id=leg.route_id,
                        protocol=leg.protocol,
                        source_chain=leg.source_chain,
                        dest_chain=leg.dest_chain,
                        asset=a,
                        is_quote_asset=False,
                        gross_units=leg.gross_units,
                        fee_units=leg.fee_units,
                        net_units=leg.net_units,
                        fixed_fee_usd=leg.fixed_fee_usd,
                        proportional_fee_usd=leg.proportional_fee_usd,
                        notional_usd=leg.gross_notional_usd,
                        depart_ts_ms=ts_ms,
                        arrival_ts_ms=arrival_ms,
                    )
                    if arrival_ms <= ts_ms:
                        # Zero-finality instant bridge settles immediately
                        dst_key = (leg.dest_chain, a)
                        inv_state[dst_key] = replace(
                            inv_state[dst_key],
                            base_units=inv_state[dst_key].base_units + tr.net_units,
                        )
                        n_rebal_settled += 1
                    else:
                        active_in_transit.append(tr)
                    dispatched_now.append(tr)
                    n_rebal_dispatched += 1

        if rebalance_quote_asset:
            pending_in_q: Dict[str, float] = {}
            for tr in active_in_transit:
                if tr.is_quote_asset:
                    pending_in_q[tr.dest_chain] = pending_in_q.get(tr.dest_chain, 0.0) + tr.net_units
            q_plan = optimize_bridge_rebalance_plan(
                list(inv_state.values()),
                bridge_routes,
                asset="USDC",
                asset_price_usd=1.0,
                is_quote_asset=True,
                ann_vol=ev_vols.get("USDC", DEFAULT_ASSET_VOLS["USDC"]),
                z_risk=z_risk,
                opportunity_cost_apr=opportunity_cost_apr,
                expected_annual_flow_usd=expected_annual_flow_usd,
                min_transfer_usd=min_rebalance_batch_usd,
                timestamp_ms=ts_ms,
                pending_inbound_units=pending_in_q,
                chain_health=event.chain_health,
                max_sequencer_lag_s=max_sequencer_lag_s,
                max_l1_blob_basefee_gwei=max_l1_blob_basefee_gwei,
                max_finality_seconds=max_finality_seconds,
                allow_partial_fill=True,
                deduct_proportional_fee_from_asset=deduct_proportional_fee_from_asset,
                enforce_dynamic_batch_trigger=enforce_dynamic_batch_trigger,
                batch_trigger_fraction=batch_trigger_fraction,
            )
            for leg in q_plan.legs:
                src_keys = sorted(k for k in inv_state.keys() if k[0] == leg.source_chain)
                if not src_keys:
                    continue
                total_src_quote = math.fsum(inv_state[k].quote_usd for k in src_keys)
                if total_src_quote + 1e-9 < leg.gross_units:
                    continue
                global_xfer_seq += 1
                xfer_id = _deterministic_transfer_id(
                    ts_ms,
                    global_xfer_seq,
                    leg.source_chain,
                    leg.dest_chain,
                    "USDC",
                    leg.route_id,
                    leg.gross_units,
                )
                fee_cash = leg.fixed_fee_usd + (
                    0.0 if deduct_proportional_fee_from_asset else leg.proportional_fee_usd
                )
                rem_principal = leg.gross_units
                rem_fee = fee_cash
                for sk in src_keys:
                    s_inv = inv_state[sk]
                    take_p = min(s_inv.quote_usd, rem_principal)
                    after_p = max(0.0, s_inv.quote_usd - take_p)
                    rem_principal = max(0.0, rem_principal - take_p)
                    take_f = min(after_p, rem_fee)
                    after_f = max(0.0, after_p - take_f)
                    rem_fee = max(0.0, rem_fee - take_f)
                    inv_state[sk] = replace(s_inv, quote_usd=after_f)
                step_bridge_fee += leg.fixed_fee_usd + leg.proportional_fee_usd
                arrival_ms = ts_ms + int(round(leg.finality_seconds * 1000.0))
                tr = InTransitTransfer(
                    transfer_id=xfer_id,
                    route_id=leg.route_id,
                    protocol=leg.protocol,
                    source_chain=leg.source_chain,
                    dest_chain=leg.dest_chain,
                    asset="USDC",
                    is_quote_asset=True,
                    gross_units=leg.gross_units,
                    fee_units=leg.fee_units,
                    net_units=leg.net_units,
                    fixed_fee_usd=leg.fixed_fee_usd,
                    proportional_fee_usd=leg.proportional_fee_usd,
                    notional_usd=leg.gross_notional_usd,
                    depart_ts_ms=ts_ms,
                    arrival_ts_ms=arrival_ms,
                )
                if arrival_ms <= ts_ms:
                    dst_keys = sorted(k for k in inv_state.keys() if k[0] == leg.dest_chain)
                    if dst_keys:
                        inv_state[dst_keys[0]] = replace(
                            inv_state[dst_keys[0]],
                            quote_usd=inv_state[dst_keys[0]].quote_usd + tr.net_units,
                        )
                    n_rebal_settled += 1
                else:
                    active_in_transit.append(tr)
                dispatched_now.append(tr)
                n_rebal_dispatched += 1

        total_bridge_fee += step_bridge_fee
        _sync_in_transit_fields()

        errs = _compute_conservation_errors()
        step_err = max(errs.values()) if errs else 0.0
        max_cons_err = max(max_cons_err, step_err)

        cum_realized = gross_trade_pnl - total_local_gas - total_fl_fee - total_bridge_fee
        cum_economic = cum_realized - total_opp_cost

        steps.append(
            SimulationStepRecord(
                timestamp_ms=ts_ms,
                accepted=True,
                rejection_reasons=(),
                trades=tuple(executed_trades),
                rebalances_dispatched=tuple(dispatched_now),
                rebalances_settled=tuple(settled_now),
                active_in_transit_count=len(active_in_transit),
                in_transit_base_by_asset={
                    a: float(
                        math.fsum(
                            tr.net_units
                            for tr in active_in_transit
                            if not tr.is_quote_asset and tr.asset == a
                        )
                    )
                    for a in assets_tracked
                },
                in_transit_quote_usd=float(
                    math.fsum(tr.net_units for tr in active_in_transit if tr.is_quote_asset)
                ),
                available_base_by_chain_asset={
                    k: float(v.base_units) for k, v in sorted(inv_state.items())
                },
                available_quote_by_chain={
                    ch: float(
                        math.fsum(v.quote_usd for v in inv_state.values() if v.chain == ch)
                    )
                    for ch in sorted({v.chain for v in inv_state.values()})
                },
                step_gross_pnl_usd=step_gross,
                step_local_gas_usd=step_gas,
                step_flashloan_fee_usd=step_fl,
                step_bridge_fee_usd=step_bridge_fee,
                step_opportunity_cost_usd=step_opp_cost,
                cumulative_realized_net_pnl_usd=cum_realized,
                cumulative_economic_net_pnl_usd=cum_economic,
                max_unit_conservation_error=step_err,
            )
        )

    final_errs = _compute_conservation_errors()
    elapsed_s = (
        float(last_valid_ts_ms - first_valid_ts_ms) / 1000.0
        if first_valid_ts_ms is not None and last_valid_ts_ms is not None and last_valid_ts_ms > first_valid_ts_ms
        else 0.0
    )
    realized_net = gross_trade_pnl - total_local_gas - total_fl_fee - total_bridge_fee
    economic_net = realized_net - total_opp_cost
    if elapsed_s > 0.0 and initial_deployed_usd > 0.0:
        ann_factor = SECONDS_PER_YEAR / elapsed_s
        ann_rodi = (realized_net / initial_deployed_usd) * ann_factor
        ann_econ_rodi = (economic_net / initial_deployed_usd) * ann_factor
    else:
        ann_rodi = 0.0
        ann_econ_rodi = 0.0

    final_invs = tuple(inv_state[k] for k in sorted(inv_state.keys()))
    remaining_transit = tuple(sorted(active_in_transit, key=lambda tr: (tr.arrival_ts_ms, tr.transfer_id)))

    return CrossChainSimulationSummary(
        n_events=len(events),
        n_trades=n_trades_total,
        n_rebalances_dispatched=n_rebal_dispatched,
        n_rebalances_settled=n_rebal_settled,
        n_in_transit_remaining=len(remaining_transit),
        gross_trade_pnl_usd=gross_trade_pnl,
        total_local_gas_usd=total_local_gas,
        total_flashloan_fee_usd=total_fl_fee,
        total_bridge_fee_drag_usd=total_bridge_fee,
        total_opportunity_cost_usd=total_opp_cost,
        realized_net_pnl_usd=realized_net,
        economic_net_pnl_usd=economic_net,
        naive_bridged_counterfactual_pnl_usd=total_naive_counterfactual,
        instant_over_naive_advantage_usd=realized_net - total_naive_counterfactual,
        initial_deployed_inventory_usd=initial_deployed_usd,
        elapsed_seconds=elapsed_s,
        annualized_rodi=ann_rodi,
        annualized_economic_rodi=ann_econ_rodi,
        max_unit_conservation_error=max_cons_err,
        unit_conservation_by_asset=final_errs,
        final_inventories=final_invs,
        remaining_in_transit=remaining_transit,
        steps=tuple(steps),
    )


# ---------------------------------------------------------------------------
# Wave 33-D: Native Institutional Infrastructure Overlay
#   H15 Dual-Inventory Bridge-Congestion Gap + Drift Hard-Block +
#   Kamino 0-bp Refusal / u64::MAX Guard + Latency-Decay Check
# ---------------------------------------------------------------------------

_W33_KAMINO_SF_SCALE: int = 1 << 60
_W33_KAMINO_U64_MAX: int = (1 << 64) - 1
_W33_MINUTES_PER_YEAR: int = 525_600
_W33_DRIFT_PROGRAM_ID: str = "dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH"
_W33_BLOCKED_DRIFT_TOKENS = frozenset({
    "drift",
    "drift_v2",
    "driftv2",
    "drift-v2",
    "drift_protocol",
    "driftprotocol",
    _W33_DRIFT_PROGRAM_ID.lower(),
})
_W33_KAMINO_ALIASES = frozenset({"kamino", "klend", "kamino_lend", "solana_kamino"})
_W33_MARGINFI_ALIASES = frozenset({"marginfi", "marginfi_v2", "solana_marginfi"})
_W33_RISK_REDUCTION_INTENTS = frozenset({
    "REDUCE_ONLY",
    "HALT",
    "FLATTEN",
    "EMERGENCY_CLOSE",
    "STOP_EXIT",
    "CLOSE",
    "DELEVER",
    "RISK_REDUCTION",
})


def _w33_is_drift_blocked(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    norm = value.strip().lower()
    if not norm:
        return False
    if norm in _W33_BLOCKED_DRIFT_TOKENS or _W33_DRIFT_PROGRAM_ID.lower() in norm:
        return True
    tokens: List[str] = []
    buf: List[str] = []
    for ch in norm:
        if ch.isalnum():
            buf.append(ch)
        elif buf:
            tokens.append("".join(buf))
            buf.clear()
    if buf:
        tokens.append("".join(buf))
    return any(tok in ("drift", "driftv2", "driftprotocol") for tok in tokens)


def _w33_rat_norm(num: int, den: int) -> Tuple[int, int]:
    if den == 0:
        raise ValueError("Zero denominator in exact rational arithmetic")
    if den < 0:
        num, den = -num, -den
    if num == 0:
        return 0, 1
    g = math.gcd(abs(num), den)
    return num // g, den // g


def _w33_parse_dec_str(raw: str, name: str) -> Tuple[int, int]:
    s = raw.strip()
    if not s:
        raise ValueError(f"{name} cannot be empty")
    low = s.lower()
    if low in ("nan", "+nan", "-nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"):
        raise ValueError(f"{name} must be finite, got {raw!r}")
    sign = 1
    if s[0] in "+-":
        if s[0] == "-":
            sign = -1
        s = s[1:]
    if not s:
        raise ValueError(f"{name} is not a valid decimal: {raw!r}")
    exp = 0
    if "e" in s or "E" in s:
        idx = s.lower().find("e")
        mant, exp_s = s[:idx], s[idx + 1 :]
        try:
            exp = int(exp_s)
        except ValueError as exc:
            raise ValueError(f"{name} has invalid exponent: {raw!r}") from exc
    else:
        mant = s
    if mant.count(".") > 1:
        raise ValueError(f"{name} is not a valid decimal: {raw!r}")
    if "." in mant:
        int_p, frac_p = mant.split(".", 1)
    else:
        int_p, frac_p = mant, ""
    digits = int_p + frac_p
    if not digits or not digits.isdigit():
        raise ValueError(f"{name} is not a valid decimal: {raw!r}")
    scale_exp = exp - len(frac_p)
    num = sign * int(digits)
    if scale_exp >= 0:
        return _w33_rat_norm(num * (10**scale_exp), 1)
    return _w33_rat_norm(num, 10 ** (-scale_exp))


def _w33_parse_rat(
    value: Any,
    name: str,
    *,
    allow_negative: bool = False,
    allow_zero: bool = True,
) -> Tuple[int, int]:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{name} must be a finite numeric value, got {value!r}")
    if isinstance(value, (int, np.integer)):
        num, den = int(value), 1
    elif hasattr(value, "is_finite") and hasattr(value, "as_integer_ratio"):
        if not value.is_finite():
            raise ValueError(f"{name} must be finite, got {value!r}")
        num, den = value.as_integer_ratio()
    elif isinstance(value, str):
        num, den = _w33_parse_dec_str(value, name)
    elif isinstance(value, (float, np.floating)):
        fv = float(value)
        if not math.isfinite(fv):
            raise ValueError(f"{name} must be finite, got {value!r}")
        num, den = _w33_parse_dec_str(repr(fv), name)
    else:
        raise ValueError(f"{name} has unsupported numeric type {type(value).__name__}")
    num, den = _w33_rat_norm(num, den)
    if not allow_negative and num < 0:
        raise ValueError(f"{name} must be >= 0, got {value!r}")
    if not allow_zero and num == 0:
        raise ValueError(f"{name} must be non-zero, got {value!r}")
    return num, den


def _w33_rat_add(a: Tuple[int, int], b: Tuple[int, int]) -> Tuple[int, int]:
    return _w33_rat_norm(a[0] * b[1] + b[0] * a[1], a[1] * b[1])


def _w33_rat_sub(a: Tuple[int, int], b: Tuple[int, int]) -> Tuple[int, int]:
    return _w33_rat_norm(a[0] * b[1] - b[0] * a[1], a[1] * b[1])


def _w33_rat_mul(a: Tuple[int, int], b: Tuple[int, int]) -> Tuple[int, int]:
    return _w33_rat_norm(a[0] * b[0], a[1] * b[1])


def _w33_rat_cmp(a: Tuple[int, int], b: Tuple[int, int]) -> int:
    lhs = a[0] * b[1]
    rhs = b[0] * a[1]
    return -1 if lhs < rhs else (1 if lhs > rhs else 0)


def _w33_rat_str(r: Tuple[int, int], places: int = 4, *, round_ceil: bool = False) -> str:
    num, den = r
    neg = num < 0
    abs_n = abs(num)
    scale = 10**places
    scaled = abs_n * scale
    if round_ceil and not neg:
        q = 0 if scaled == 0 else -((-scaled) // den)
    else:
        q, rem = divmod(scaled, den)
        if 2 * rem > den or (2 * rem == den and (q % 2 == 1)):
            q += 1
    if q == 0:
        return "0"
    whole, frac = divmod(q, scale)
    prefix = "-" if neg else ""
    if places == 0 or frac == 0:
        return f"{prefix}{whole}"
    return f"{prefix}{whole}.{str(frac).rjust(places, '0').rstrip('0')}"


def _w33_check_clock(
    telemetry_ts_ms: Optional[int],
    now_ms: Optional[int],
    max_age_ms: int,
) -> Tuple[bool, Optional[int], str]:
    if isinstance(max_age_ms, bool) or not isinstance(max_age_ms, int) or max_age_ms < 0:
        raise ValueError(f"max_age_ms must be non-negative int, got {max_age_ms!r}")
    if telemetry_ts_ms is None and now_ms is None:
        return True, None, "CLOCK_NOT_SUPPLIED"
    if telemetry_ts_ms is None or now_ms is None:
        return False, None, "INCOMPLETE_TELEMETRY_CLOCK"
    if isinstance(telemetry_ts_ms, bool) or not isinstance(telemetry_ts_ms, int) or telemetry_ts_ms < 0:
        raise ValueError(f"telemetry_ts_ms must be non-negative int, got {telemetry_ts_ms!r}")
    if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms < 0:
        raise ValueError(f"now_ms must be non-negative int, got {now_ms!r}")
    age_ms = now_ms - telemetry_ts_ms
    if age_ms < 0:
        return False, age_ms, "FUTURE_TELEMETRY_FAIL_CLOSED"
    if age_ms > max_age_ms:
        return False, age_ms, "STALE_TELEMETRY_FAIL_CLOSED"
    return True, age_ms, "FRESH"


def apply_wave33_infra_overlay(
    *,
    gross_gap_bps: Any,
    chain_a_venue: str = "solana_defi_jito",
    chain_b_venue: str = "hyperevm",
    bridge_protocol: str = "cctp",
    chain_a_fee_bps: Any = "5.0",
    chain_b_fee_bps: Any = "5.0",
    slippage_bps: Any = "6.0",
    bridge_rebalance_fee_bps: Any = "4.0",
    gas_and_tip_bps: Any = "2.0",
    bridge_delay_minutes: int = 15,
    annual_capital_cost_bps: Any = "500.0",
    bridge_paused: bool = False,
    dual_inventory_available: bool = True,
    alpha_half_life_s: Any = "180.0",
    execution_latency_s: Any = "10.0",
    max_decay_ratio: Any = "0.50",
    flash_provider: str = "kamino",
    flash_fee_bps: Optional[Any] = None,
    kamino_reserve_decoded: bool = False,
    kamino_flash_loan_fee_sf: Optional[int] = None,
    verified_marginfi_v2: bool = False,
    min_net_bps: Any = "5.0",
    base_notional_usd: Any = "10000",
    telemetry_ts_ms: Optional[int] = None,
    now_ms: Optional[int] = None,
    max_age_ms: int = 3_600_000,
    reduce_only: bool = False,
    order_intent: str = "ENTRY",
    live: bool = False,
) -> Dict[str, Any]:
    """Wave 33-D native infrastructure overlay for `cross_chain_bridge_arb`.

    Enforces:
      - H15 dual-inventory bridge-congestion gap carry & pause gate
      - Drift Protocol permanent hard-block across venues, bridge, and flash lender
      - Kamino 0-bp unverified refusal, conservative 1-bp ceiling floor, and u64::MAX disabled-reserve guard
      - Exponential alpha latency-decay check & unconditional risk-reduction immunity
    """
    if live is not False:
        raise PermissionError("PAPER_SHADOW_ONLY: cross_chain_bridge_arb refuses live=True")
    for bval, bname in (
        (reduce_only, "reduce_only"),
        (bridge_paused, "bridge_paused"),
        (dual_inventory_available, "dual_inventory_available"),
        (kamino_reserve_decoded, "kamino_reserve_decoded"),
        (verified_marginfi_v2, "verified_marginfi_v2"),
    ):
        if not isinstance(bval, bool):
            raise ValueError(f"{bname} must be bool, got {bval!r}")
    if isinstance(bridge_delay_minutes, bool) or not isinstance(bridge_delay_minutes, int) or bridge_delay_minutes < 0:
        raise ValueError(f"bridge_delay_minutes must be non-negative int, got {bridge_delay_minutes!r}")
    if kamino_flash_loan_fee_sf is not None:
        if isinstance(kamino_flash_loan_fee_sf, bool) or not isinstance(kamino_flash_loan_fee_sf, int) or kamino_flash_loan_fee_sf < 0:
            raise ValueError(f"kamino_flash_loan_fee_sf must be non-negative int, got {kamino_flash_loan_fee_sf!r}")

    gap_r = _w33_parse_rat(gross_gap_bps, "gross_gap_bps", allow_negative=False)
    fee_a_r = _w33_parse_rat(chain_a_fee_bps, "chain_a_fee_bps", allow_negative=False)
    fee_b_r = _w33_parse_rat(chain_b_fee_bps, "chain_b_fee_bps", allow_negative=False)
    slip_r = _w33_parse_rat(slippage_bps, "slippage_bps", allow_negative=False)
    br_fee_r = _w33_parse_rat(bridge_rebalance_fee_bps, "bridge_rebalance_fee_bps", allow_negative=False)
    gas_r = _w33_parse_rat(gas_and_tip_bps, "gas_and_tip_bps", allow_negative=False)
    cap_cost_r = _w33_parse_rat(annual_capital_cost_bps, "annual_capital_cost_bps", allow_negative=False)
    hl_s_r = _w33_parse_rat(alpha_half_life_s, "alpha_half_life_s", allow_negative=False, allow_zero=False)
    lat_s_r = _w33_parse_rat(execution_latency_s, "execution_latency_s", allow_negative=False)
    max_dec_r = _w33_parse_rat(max_decay_ratio, "max_decay_ratio", allow_negative=False)
    if _w33_rat_cmp(max_dec_r, (1, 1)) > 0:
        raise ValueError("max_decay_ratio must lie in [0, 1]")
    min_net_r = _w33_parse_rat(min_net_bps, "min_net_bps", allow_negative=False)
    notional_r = _w33_parse_rat(base_notional_usd, "base_notional_usd", allow_negative=False)
    supplied_fl_r = None if flash_fee_bps is None else _w33_parse_rat(flash_fee_bps, "flash_fee_bps", allow_negative=False)

    is_fresh, age_ms, clock_status = _w33_check_clock(telemetry_ts_ms, now_ms, max_age_ms)
    intent = str(order_intent or "ENTRY").strip().upper()
    risk_red = bool(reduce_only or intent in _W33_RISK_REDUCTION_INTENTS)

    raw_vetoes: List[str] = []
    if not is_fresh:
        raw_vetoes.append(clock_status)

    drift_blocked = any(
        _w33_is_drift_blocked(x) for x in (chain_a_venue, chain_b_venue, bridge_protocol, flash_provider)
    )
    if drift_blocked:
        raw_vetoes.append("DRIFT_PROTOCOL_BLOCKED")
    if bridge_paused:
        raw_vetoes.append("BRIDGE_PAUSED_FAIL_CLOSED")
    if not dual_inventory_available:
        raw_vetoes.append("H15_DUAL_INVENTORY_REQUIRED")

    prov_norm = str(flash_provider or "").strip().lower()
    resolved_fl_r: Tuple[int, int] = (0, 1)
    if prov_norm in _W33_KAMINO_ALIASES:
        if kamino_flash_loan_fee_sf is not None:
            if kamino_flash_loan_fee_sf == _W33_KAMINO_U64_MAX:
                raw_vetoes.append("KAMINO_FLASH_LOAN_DISABLED_U64_MAX")
                resolved_fl_r = (1, 1)
            elif kamino_flash_loan_fee_sf > _W33_KAMINO_SF_SCALE:
                raw_vetoes.append("KAMINO_INVALID_SF")
                resolved_fl_r = (1, 1)
            else:
                decoded_r = _w33_rat_norm(kamino_flash_loan_fee_sf * 10_000, _W33_KAMINO_SF_SCALE)
                if supplied_fl_r is not None and _w33_rat_cmp(supplied_fl_r, decoded_r) < 0:
                    raw_vetoes.append("KAMINO_FLASH_FEE_UNDERSTATED")
                    resolved_fl_r = decoded_r
                else:
                    resolved_fl_r = decoded_r if supplied_fl_r is None else supplied_fl_r
        elif supplied_fl_r is None:
            resolved_fl_r = (1, 1)
        elif supplied_fl_r[0] == 0 and not kamino_reserve_decoded:
            raw_vetoes.append("KAMINO_ZERO_BP_UNVERIFIED")
            resolved_fl_r = (1, 1)
        else:
            resolved_fl_r = supplied_fl_r
    elif prov_norm in _W33_MARGINFI_ALIASES:
        if not verified_marginfi_v2 and (supplied_fl_r is None or supplied_fl_r[0] == 0):
            raw_vetoes.append("MARGINFI_V2_UNVERIFIED")
            resolved_fl_r = (1, 1)
        else:
            resolved_fl_r = (0, 1) if supplied_fl_r is None else supplied_fl_r
    elif supplied_fl_r is not None:
        resolved_fl_r = supplied_fl_r

    # Latency-decay factor exp(-ln(2) * latency_s / half_life_s), quantized conservatively
    lat_ratio_f = (lat_s_r[0] * hl_s_r[1]) / (lat_s_r[1] * hl_s_r[0])
    decay_f = math.exp(-math.log(2.0) * lat_ratio_f)
    decay_r = _w33_parse_rat(round(decay_f, 8), "decay_factor", allow_negative=False)
    decay_loss_r = _w33_rat_sub((1, 1), decay_r)
    if _w33_rat_cmp(decay_loss_r, max_dec_r) > 0:
        raw_vetoes.append("LATENCY_DECAY_EXCEEDS_CAP")

    effective_gap_r = _w33_rat_mul(gap_r, decay_r)
    rebalance_carry_r = _w33_rat_mul(cap_cost_r, _w33_rat_norm(bridge_delay_minutes, _W33_MINUTES_PER_YEAR))
    all_in_r = fee_a_r
    for c in (fee_b_r, slip_r, resolved_fl_r, br_fee_r, gas_r, rebalance_carry_r):
        all_in_r = _w33_rat_add(all_in_r, c)
    net_edge_r = _w33_rat_sub(effective_gap_r, all_in_r)
    if _w33_rat_cmp(net_edge_r, min_net_r) < 0:
        raw_vetoes.append("H15_NET_EDGE_BELOW_HURDLE")

    if risk_red:
        allowed = True
        eff_mult_r = (1, 1)
        veto_reasons: List[str] = []
        bypassed_vetoes = list(raw_vetoes)
        action = f"ALLOW_{intent}"
    else:
        allowed = len(raw_vetoes) == 0
        eff_mult_r = (1, 1) if allowed else (0, 1)
        veto_reasons = list(raw_vetoes)
        bypassed_vetoes = []
        action = "ALLOW_H15_DUAL_INVENTORY_ARB" if allowed else "BLOCKED_ENTRY"

    eff_notional_r = _w33_rat_mul(notional_r, eff_mult_r)

    return {
        "strategy": "cross_chain_bridge_arb",
        "wave33_infra_upgraded": WAVE33_INFRA_UPGRADED,
        "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "order_intent": intent,
        "reduce_only": risk_red,
        "risk_reduction_bypass": risk_red,
        "allowed": allowed,
        "action": action,
        "chain_a_venue": str(chain_a_venue).strip().lower(),
        "chain_b_venue": str(chain_b_venue).strip().lower(),
        "flash_provider": prov_norm,
        "resolved_flash_fee_bps": _w33_rat_str(resolved_fl_r, 4, round_ceil=True),
        "gross_gap_bps": _w33_rat_str(gap_r, 4),
        "latency_decay_factor": _w33_rat_str(decay_r, 6),
        "effective_gap_bps": _w33_rat_str(effective_gap_r, 4),
        "dual_inventory_carry_bps": _w33_rat_str(rebalance_carry_r, 4, round_ceil=True),
        "all_in_cost_bps": _w33_rat_str(all_in_r, 4, round_ceil=True),
        "net_edge_bps": _w33_rat_str(net_edge_r, 4),
        "drift_blocked": drift_blocked,
        "effective_size_mult": _w33_rat_str(eff_mult_r, 4),
        "base_notional_usd": _w33_rat_str(notional_r, 4),
        "effective_notional_usd": _w33_rat_str(eff_notional_r, 4),
        "telemetry_fresh": is_fresh,
        "telemetry_age_ms": age_ms,
        "clock_status": clock_status,
        "veto_reasons": veto_reasons,
        "bypassed_vetoes": bypassed_vetoes,
    }


__all__ = [
    "PAPER_SHADOW_ONLY",
    "EXECUTION_MODE",
    "LIVE_ORDER_CAPABLE",
    "live_order_capable",
    "WAVE33_INFRA_UPGRADED",
    "apply_wave33_infra_overlay",
    "EXECUTION_MODE_DRY_RUN",
    "BP_DIVISOR",
    "SECONDS_PER_YEAR",
    "MIN_ORDER_USD",
    "UNIT_CONSERVATION_TOL",
    "SUPPORTED_CHAINS",
    "ZERO_BP_FLASHLOAN_PROVIDERS",
    "DEFAULT_ASSET_VOLS",
    "DEFAULT_BRIDGE_ROUTES",
    "ChainPoolQuote",
    "BridgeRoute",
    "ChainInventory",
    "InTransitTransfer",
    "CrossChainArbOpportunity",
    "RebalanceLeg",
    "RebalancePlan",
    "CrossChainMarketEvent",
    "SimulationStepRecord",
    "CrossChainSimulationSummary",
    "normalize_chain",
    "normalize_asset",
    "build_default_bridge_routes",
    "buy_quote_cost_usd",
    "sell_quote_proceeds_usd",
    "max_base_qty_for_quote_budget",
    "compute_finality_drift_rate",
    "compute_optimal_batch_usd",
    "evaluate_bridge_route_cost",
    "inventory_skew_penalty_usd",
    "evaluate_naive_bridged_arb",
    "detect_cross_chain_dislocations",
    "optimize_bridge_rebalance_plan",
    "simulate_cross_chain_arb_causal",
]
