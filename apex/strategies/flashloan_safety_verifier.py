"""Institutional Flashloan & Atomic-Route Adversarial Pre-Flight Security & Economic Verifier.

Strictly offline, deterministic, pure stdlib + numpy pre-flight security firewall
(`mode="DRY_RUN_VERIFIER_ONLY"`). Zero network calls, zero signing logic, zero
credential handling, and zero filesystem I/O.

Adheres to docs/GROUND_TRUTH.md sections 0, 2, 4, 5, and 6 and implements the
8 Hard Pre-Flight Safety Gates formalized in:
    docs/pending/FLASHLOAN_SAFETY_VERIFIER_SPEC.md

The 8 Hard Pre-Flight Safety Gates
----------------------------------
1. Sandwich & `min_out` Slippage Tightness Gate:
   Closed-form exact CPMM / local-CLMM sandwich profitability solver computing the
   exact optimal front-run size `u*` subject to victim `min_out` and fee drag.
   Hard blocks if `sandwich_extractable_usd > 0` or `slippage_tolerance_bp`
   exceeds the atomic safe envelope.
2. Execution-Channel & Mempool-Protection Gate:
   Hard blocks `public_mempool` / `public_rpc` routing and enforces private
   bundle or OEV auction channels with active revert protection.
3. Token & Callback Reentrancy Surface Gate:
   Flags and hard blocks fee-on-transfer, rebasing, ERC-777 callback, unverified,
   unwhitelisted mutable proxy, paused/blacklisted tokens, unwhitelisted
   Uniswap V4 hooks, deprecated/unwhitelisted flashloan lenders, and missing
   callback reentrancy guards.
4. Atomic Post-Repayment Net Profit Conservation Gate:
   Proves strict `post_balance - pre_balance >= min_net_profit_usd + worst_case_gas_usd`
   after exact flashloan repayment, DEX fees, protocol fees, and builder tip.
5. Gas & L1 Blob-Fee Surge Stress Gate (`2x`, `5x`, `10x`):
   Verifies route remains strictly net-positive under `2x` and `5x` gas/blob
   surges, and either remains net-positive or safely reverts at `$0` principal
   and `$0` gas loss under `10x` surge on a private revert-protected bundle.
6. Oracle Freshness & TWAP-vs-Spot Manipulation Guard:
   Blocks liquidations, mint/redeems, refis, and leverage loops when oracle age
   exceeds heartbeat, timestamps violate causality (`oracle_updated_at_ms > as_of_ms`),
   rounds are incomplete, confidence bands are wide, TWAP windows are too short,
   or spot-vs-TWAP / oracle divergence exceeds the safe threshold (`300 bp`).
7. Leveraged Loop Liquidation-Cascade Stress Gate:
   Verifies post-tx health factor stays `>= min_stress_hf` (default `1.20`) under
   simultaneous `-30%` collateral crash and `+300%` borrow-rate spike.
8. Global Tx Capital-at-Risk & Revert-Burn Circuit-Breaker Gate:
   Enforces hard single-tx gas/reorg exposure caps, flashloan notional caps,
   APEX HALT kill-switch checks, and rolling revert-burn circuit breakers.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import math
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple

import numpy as np

VERIFIER_MODE = "DRY_RUN_VERIFIER_ONLY"
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
BP_DIVISOR = 10_000.0
DAYS_PER_YEAR = 365.0

VERDICT_APPROVED = "APPROVED_FOR_PRIVATE_SIM"
VERDICT_WARN = "WARN_REVIEW"
VERDICT_BLOCKED = "BLOCKED_UNSAFE"

GATE_PASS = "PASS"
GATE_WARN = "WARN"
GATE_BLOCK = "BLOCK"

VALID_POOL_TYPES: FrozenSet[str] = frozenset({"cpmm", "clmm", "stableswap", "rfq"})
VALID_ROUTE_TYPES: FrozenSet[str] = frozenset(
    {"arb", "liquidation", "mint_redeem", "refi", "leverage_loop", "solver"}
)
ORACLE_REQUIRED_ROUTE_TYPES: FrozenSet[str] = frozenset(
    {"liquidation", "mint_redeem", "refi", "leverage_loop"}
)
LEVERAGE_ROUTE_TYPES: FrozenSet[str] = frozenset({"refi", "leverage_loop"})

PRIVATE_EXECUTION_CHANNELS: FrozenSet[str] = frozenset(
    {
        "private_bundle",
        "flashbots_bundle",
        "mev_share",
        "jito_bundle",
        "hyperevm_private_relay",
        "buildernet_private",
        "oev_auction",
    }
)
PUBLIC_EXECUTION_CHANNELS: FrozenSet[str] = frozenset({"public_mempool", "public_rpc"})

WHITELISTED_FLASHLOAN_LENDERS: FrozenSet[str] = frozenset(
    {
        "balancer_v3",
        "balancer_v2",
        "morpho_blue",
        "uniswap_v4",
        "aave_v3",
        "solana_marginfi",
        "solana_kamino",
    }
)
DEPRECATED_FLASHLOAN_LENDERS: FrozenSet[str] = frozenset({"dydx_solo_legacy"})
DEFAULT_LENDER_FEE_BP: Mapping[str, float] = {
    "balancer_v3": 0.0,
    "balancer_v2": 0.0,
    "morpho_blue": 0.0,
    "uniswap_v4": 0.0,
    "aave_v3": 5.0,
    "solana_marginfi": 0.0,
    "solana_kamino": 0.0,
}

DEFAULT_GAS_STRESS_MULTIPLIERS: Tuple[float, ...] = (2.0, 5.0, 10.0)


# ---------------------------------------------------------------------------
# Internal validation & JSON-finiteness helpers
# ---------------------------------------------------------------------------


def _require_finite(value: float, name: str) -> float:
    val = float(value)
    if not math.isfinite(val):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return val


def _require_positive(value: float, name: str) -> float:
    val = _require_finite(value, name)
    if val <= 0.0:
        raise ValueError(f"{name} must be > 0, got {value!r}")
    return val


def _require_non_negative(value: float, name: str) -> float:
    val = _require_finite(value, name)
    if val < 0.0:
        raise ValueError(f"{name} must be >= 0, got {value!r}")
    return val


def _sanitize_json_value(value: Any) -> Any:
    """Recursively convert values into strictly finite JSON-safe Python primitives."""
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, (int, np.integer)):
        return int(value)
    if isinstance(value, (float, np.floating)):
        fval = float(value)
        if not math.isfinite(fval):
            raise ValueError(f"Non-finite float cannot be serialized to JSON: {value!r}")
        # Normalize -0.0 to 0.0 for deterministic canonical JSON
        return 0.0 if fval == 0.0 else fval
    if isinstance(value, Mapping):
        return {str(k): _sanitize_json_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_json_value(v) for v in value]
    raise TypeError(f"Unsupported non-JSON-safe value type: {type(value).__name__}")


def _unique_ordered(items: Sequence[str]) -> Tuple[str, ...]:
    seen: set[str] = set()
    out: List[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return tuple(out)


# ---------------------------------------------------------------------------
# Immutable validated domain dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TokenSecurityProfile:
    """Static and on-chain security profile for an asset touched by an atomic route."""

    symbol: str
    address: str
    chain: str
    decimals: int = 18
    is_fee_on_transfer: bool = False
    transfer_tax_bp: float = 0.0
    is_rebasing: bool = False
    has_erc777_callbacks: bool = False
    is_unverified_contract: bool = False
    is_mutable_proxy: bool = False
    proxy_whitelisted: bool = False
    is_paused_or_blacklisted: bool = False
    has_weird_return_value: bool = False

    def __post_init__(self) -> None:
        if not self.symbol or not self.symbol.strip():
            raise ValueError("TokenSecurityProfile.symbol must be non-empty")
        if not self.address or not self.address.strip():
            raise ValueError("TokenSecurityProfile.address must be non-empty")
        if not self.chain or not self.chain.strip():
            raise ValueError("TokenSecurityProfile.chain must be non-empty")
        if not isinstance(self.decimals, int) or not (0 <= self.decimals <= 36):
            raise ValueError(f"decimals must be an int in [0, 36], got {self.decimals!r}")
        tax = _require_non_negative(self.transfer_tax_bp, "transfer_tax_bp")
        if tax >= BP_DIVISOR:
            raise ValueError(f"transfer_tax_bp must be < 10000, got {self.transfer_tax_bp!r}")


@dataclass(frozen=True)
class RouteHop:
    """Immutable specification of one swap/routing hop inside an atomic bundle.

    Unit & sign conventions:
      - `amount_in`, `expected_amount_out`, `min_amount_out`, `reserve_in`, `reserve_out`
        are in native token units (`token_in` or `token_out` respectively).
      - `token_in_price_usd`, `token_out_price_usd` convert native token units to USD.
      - `fee_bp` is the pool input swap fee in basis points (`0 <= fee_bp < 10_000`).
      - For `pool_type="clmm"`, supply either local virtual reserves (`reserve_in`,
        `reserve_out`) OR `clmm_liquidity` (`L > 0`).
    """

    hop_id: str
    venue: str
    pool_type: str
    token_in: str
    token_out: str
    amount_in: float
    expected_amount_out: float
    min_amount_out: float
    token_in_price_usd: float
    token_out_price_usd: float
    fee_bp: float
    reserve_in: Optional[float] = None
    reserve_out: Optional[float] = None
    clmm_liquidity: Optional[float] = None
    hook_address: Optional[str] = None
    hook_whitelisted: bool = False
    pool_contract_verified: bool = True
    pool_is_mutable_proxy: bool = False
    pool_proxy_whitelisted: bool = False

    def __post_init__(self) -> None:
        if not self.hop_id or not self.hop_id.strip():
            raise ValueError("RouteHop.hop_id must be non-empty")
        if not self.venue or not self.venue.strip():
            raise ValueError("RouteHop.venue must be non-empty")
        if self.pool_type not in VALID_POOL_TYPES:
            raise ValueError(
                f"pool_type must be one of {sorted(VALID_POOL_TYPES)}, got {self.pool_type!r}"
            )
        if not self.token_in or not self.token_out:
            raise ValueError("token_in and token_out must be non-empty")
        _require_positive(self.amount_in, "amount_in")
        _require_positive(self.expected_amount_out, "expected_amount_out")
        _require_non_negative(self.min_amount_out, "min_amount_out")
        _require_positive(self.token_in_price_usd, "token_in_price_usd")
        _require_positive(self.token_out_price_usd, "token_out_price_usd")
        fee = _require_non_negative(self.fee_bp, "fee_bp")
        if fee >= BP_DIVISOR:
            raise ValueError(f"fee_bp must be in [0, 10000), got {self.fee_bp!r}")
        if self.reserve_in is not None:
            _require_positive(self.reserve_in, "reserve_in")
        if self.reserve_out is not None:
            _require_positive(self.reserve_out, "reserve_out")
        if (self.reserve_in is None) != (self.reserve_out is None):
            raise ValueError("reserve_in and reserve_out must both be set or both be None")
        if self.clmm_liquidity is not None:
            _require_positive(self.clmm_liquidity, "clmm_liquidity")

    @property
    def notional_in_usd(self) -> float:
        return self.amount_in * self.token_in_price_usd

    @property
    def dex_fee_usd(self) -> float:
        return self.notional_in_usd * (self.fee_bp / BP_DIVISOR)

    def effective_virtual_reserves(self) -> Optional[Tuple[float, float]]:
        """Return `(reserve_in, reserve_out)` for CPMM or local-range CLMM hops."""
        if self.reserve_in is not None and self.reserve_out is not None:
            return float(self.reserve_in), float(self.reserve_out)
        if self.pool_type == "clmm" and self.clmm_liquidity is not None:
            price_ratio = self.token_out_price_usd / self.token_in_price_usd
            sqrt_ratio = math.sqrt(price_ratio)
            x_virt = self.clmm_liquidity * sqrt_ratio
            y_virt = self.clmm_liquidity / sqrt_ratio
            return float(x_virt), float(y_virt)
        return None


@dataclass(frozen=True)
class OracleSnapshot:
    """Causal price-oracle snapshot used to verify freshness and manipulation safety.

    Clock convention (docs/GROUND_TRUTH.md §2):
      - `oracle_updated_at_ms`: on-chain feed round/publish timestamp (UTC epoch ms).
      - `as_of_ms`: evaluation block / decision timestamp (UTC epoch ms).
      - `oracle_updated_at_ms > as_of_ms` is treated as a hard causal lookahead violation.
    """

    oracle_id: str
    provider: str
    asset: str
    oracle_price_usd: float
    spot_price_usd: float
    twap_price_usd: float
    oracle_updated_at_ms: int
    as_of_ms: int
    heartbeat_ms: int
    twap_window_s: int = 1_800
    confidence_interval_bp: float = 0.0
    round_complete: bool = True

    def __post_init__(self) -> None:
        if not self.oracle_id or not self.oracle_id.strip():
            raise ValueError("OracleSnapshot.oracle_id must be non-empty")
        if not self.provider or not self.provider.strip():
            raise ValueError("OracleSnapshot.provider must be non-empty")
        if not self.asset or not self.asset.strip():
            raise ValueError("OracleSnapshot.asset must be non-empty")
        _require_positive(self.oracle_price_usd, "oracle_price_usd")
        _require_positive(self.spot_price_usd, "spot_price_usd")
        _require_positive(self.twap_price_usd, "twap_price_usd")
        if not isinstance(self.oracle_updated_at_ms, int) or self.oracle_updated_at_ms < 0:
            raise ValueError(
                f"oracle_updated_at_ms must be non-negative int, got {self.oracle_updated_at_ms!r}"
            )
        if not isinstance(self.as_of_ms, int) or self.as_of_ms < 0:
            raise ValueError(f"as_of_ms must be non-negative int, got {self.as_of_ms!r}")
        if not isinstance(self.heartbeat_ms, int) or self.heartbeat_ms <= 0:
            raise ValueError(f"heartbeat_ms must be positive int, got {self.heartbeat_ms!r}")
        if not isinstance(self.twap_window_s, int) or self.twap_window_s <= 0:
            raise ValueError(f"twap_window_s must be positive int, got {self.twap_window_s!r}")
        _require_non_negative(self.confidence_interval_bp, "confidence_interval_bp")


@dataclass(frozen=True)
class LeverageLoopSpec:
    """Post-transaction collateral/debt profile for atomic debt-refi & leverage loops.

    `debt_shock_beta` models how much the debt asset co-moves with a collateral crash:
      - `0.0` (default): uncorrelated USD/stablecoin debt (full collateral shock hits LTV).
      - `(0.0, 0.80]`: correlated LST/e-Mode pair (e.g. wstETH collateral vs WETH debt),
        strictly capped at `0.80` so severe depeg risk is never assumed away.
    """

    post_tx_collateral_usd: float
    post_tx_debt_usd: float
    liquidation_threshold: float
    base_borrow_apr: float = 0.05
    base_supply_apr: float = 0.03
    stress_horizon_days: float = 7.0
    debt_shock_beta: float = 0.0

    def __post_init__(self) -> None:
        _require_positive(self.post_tx_collateral_usd, "post_tx_collateral_usd")
        _require_positive(self.post_tx_debt_usd, "post_tx_debt_usd")
        lt = _require_positive(self.liquidation_threshold, "liquidation_threshold")
        if lt >= 1.0:
            raise ValueError(f"liquidation_threshold must be in (0, 1), got {lt!r}")
        _require_non_negative(self.base_borrow_apr, "base_borrow_apr")
        _require_non_negative(self.base_supply_apr, "base_supply_apr")
        _require_positive(self.stress_horizon_days, "stress_horizon_days")
        beta = _require_non_negative(self.debt_shock_beta, "debt_shock_beta")
        if beta > 0.80:
            raise ValueError(
                f"debt_shock_beta must be in [0.0, 0.80] to preserve depeg stress margin, got {beta!r}"
            )


@dataclass(frozen=True)
class CircuitBreakerState:
    """Rolling execution telemetry used by Gate 8 global circuit breakers."""

    rolling_attempts: int = 0
    rolling_reverts: int = 0
    rolling_revert_burn_usd: float = 0.0
    rolling_gross_profit_usd: float = 0.0
    daily_realized_loss_usd: float = 0.0
    consecutive_reverts: int = 0
    halt_flag_active: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.rolling_attempts, int) or self.rolling_attempts < 0:
            raise ValueError(f"rolling_attempts must be int >= 0, got {self.rolling_attempts!r}")
        if not isinstance(self.rolling_reverts, int) or self.rolling_reverts < 0:
            raise ValueError(f"rolling_reverts must be int >= 0, got {self.rolling_reverts!r}")
        if self.rolling_reverts > self.rolling_attempts:
            raise ValueError(
                f"rolling_reverts ({self.rolling_reverts}) cannot exceed rolling_attempts ({self.rolling_attempts})"
            )
        if not isinstance(self.consecutive_reverts, int) or self.consecutive_reverts < 0:
            raise ValueError(
                f"consecutive_reverts must be int >= 0, got {self.consecutive_reverts!r}"
            )
        _require_non_negative(self.rolling_revert_burn_usd, "rolling_revert_burn_usd")
        _require_non_negative(self.rolling_gross_profit_usd, "rolling_gross_profit_usd")
        _require_non_negative(self.daily_realized_loss_usd, "daily_realized_loss_usd")


@dataclass(frozen=True)
class VerifierPolicy:
    """Configurable institutional policy thresholds across all 8 pre-flight gates."""

    # Gate 1: Sandwich & slippage tightness
    max_sandwich_extractable_usd: float = 0.0
    max_atomic_slippage_bp: float = 5.0
    attacker_sandwich_gas_usd: float = 0.0
    max_attacker_capital_usd: float = 100_000_000.0

    # Gate 2: Execution channel & mempool protection
    allowed_private_channels: FrozenSet[str] = PRIVATE_EXECUTION_CHANNELS
    max_bundle_deadline_blocks: int = 3

    # Gate 3: Token & callback security
    whitelisted_lenders: FrozenSet[str] = WHITELISTED_FLASHLOAN_LENDERS
    whitelisted_hooks: FrozenSet[str] = frozenset()

    # Gate 4: Profit conservation
    gate4_worst_case_gas_mult: float = 2.0

    # Gate 5: Gas & blob-fee stress
    gas_stress_multipliers: Tuple[float, ...] = DEFAULT_GAS_STRESS_MULTIPLIERS
    required_positive_gas_mult: float = 5.0

    # Gate 6: Oracle freshness & manipulation
    max_spot_vs_twap_bp: float = 300.0
    max_oracle_vs_twap_bp: float = 300.0
    max_oracle_vs_spot_bp: float = 300.0
    max_oracle_confidence_bp: float = 100.0
    min_twap_window_s: int = 300

    # Gate 7: Leveraged loop stress
    collateral_shock_frac: float = 0.30
    borrow_rate_spike_frac: float = 3.00  # +300% => 4.0x base borrow APR
    min_stress_health_factor: float = 1.20

    # Gate 8: Capital-at-risk & revert-burn circuit breaker
    max_single_tx_risk_usd: float = 250.0
    max_flashloan_notional_usd: float = 5_000_000.0
    min_attempts_for_revert_rate: int = 5
    warn_rolling_revert_rate: float = 0.15
    max_rolling_revert_rate: float = 0.25
    max_consecutive_reverts: int = 5
    max_rolling_revert_burn_usd: float = 150.0
    max_daily_loss_usd: float = 150.0
    max_burn_to_profit_ratio: float = 0.30

    def __post_init__(self) -> None:
        _require_non_negative(self.max_sandwich_extractable_usd, "max_sandwich_extractable_usd")
        _require_non_negative(self.max_atomic_slippage_bp, "max_atomic_slippage_bp")
        _require_non_negative(self.attacker_sandwich_gas_usd, "attacker_sandwich_gas_usd")
        _require_positive(self.max_attacker_capital_usd, "max_attacker_capital_usd")
        if self.max_bundle_deadline_blocks < 1:
            raise ValueError("max_bundle_deadline_blocks must be >= 1")
        if _require_positive(self.gate4_worst_case_gas_mult, "gate4_worst_case_gas_mult") < 1.0:
            raise ValueError("gate4_worst_case_gas_mult must be >= 1.0")
        if not self.gas_stress_multipliers:
            raise ValueError("gas_stress_multipliers must be non-empty")
        for mult in self.gas_stress_multipliers:
            if _require_positive(mult, "gas_stress_multiplier") < 1.0:
                raise ValueError(f"gas_stress_multiplier must be >= 1.0, got {mult!r}")
        _require_positive(self.required_positive_gas_mult, "required_positive_gas_mult")
        _require_non_negative(self.max_spot_vs_twap_bp, "max_spot_vs_twap_bp")
        _require_non_negative(self.max_oracle_vs_twap_bp, "max_oracle_vs_twap_bp")
        _require_non_negative(self.max_oracle_vs_spot_bp, "max_oracle_vs_spot_bp")
        _require_non_negative(self.max_oracle_confidence_bp, "max_oracle_confidence_bp")
        if self.min_twap_window_s <= 0:
            raise ValueError("min_twap_window_s must be > 0")
        shock = _require_positive(self.collateral_shock_frac, "collateral_shock_frac")
        if shock >= 1.0:
            raise ValueError(f"collateral_shock_frac must be in (0, 1), got {shock!r}")
        _require_non_negative(self.borrow_rate_spike_frac, "borrow_rate_spike_frac")
        if _require_positive(self.min_stress_health_factor, "min_stress_health_factor") < 1.0:
            raise ValueError("min_stress_health_factor must be >= 1.0")
        _require_positive(self.max_single_tx_risk_usd, "max_single_tx_risk_usd")
        _require_positive(self.max_flashloan_notional_usd, "max_flashloan_notional_usd")
        if self.min_attempts_for_revert_rate < 1:
            raise ValueError("min_attempts_for_revert_rate must be >= 1")
        if not (0.0 <= self.warn_rolling_revert_rate <= self.max_rolling_revert_rate <= 1.0):
            raise ValueError("revert rate thresholds must satisfy 0 <= warn <= max <= 1")
        if self.max_consecutive_reverts < 1:
            raise ValueError("max_consecutive_reverts must be >= 1")
        _require_positive(self.max_rolling_revert_burn_usd, "max_rolling_revert_burn_usd")
        _require_positive(self.max_daily_loss_usd, "max_daily_loss_usd")
        _require_positive(self.max_burn_to_profit_ratio, "max_burn_to_profit_ratio")


DEFAULT_POLICY = VerifierPolicy()


@dataclass(frozen=True)
class FlashloanBundleSpec:
    """Complete immutable specification of an atomic flashloan / liquidation / refi bundle."""

    bundle_id: str
    chain: str
    route_type: str
    flashloan_provider: str
    borrow_token: str
    borrow_amount_usd: float
    execution_channel: str
    hops: Tuple[RouteHop, ...] = ()
    tokens: Tuple[TokenSecurityProfile, ...] = ()
    oracles: Tuple[OracleSnapshot, ...] = ()
    flashloan_fee_bp: Optional[float] = None
    expected_end_notional_usd: Optional[float] = None
    extra_protocol_fees_usd: float = 0.0
    base_gas_usd: float = 0.0
    l1_blob_fee_usd: float = 0.0
    worst_case_gas_usd: Optional[float] = None
    revert_gas_usd: Optional[float] = None
    builder_tip_frac: float = 0.0
    builder_tip_usd: Optional[float] = None
    pre_balance_usd: float = 0.0
    min_net_profit_usd: float = 0.0
    revert_protection: bool = True
    onchain_profit_check: bool = True
    bundle_deadline_blocks: int = 1
    relay_name: str = ""
    lender_address: Optional[str] = None
    lender_whitelisted: Optional[bool] = None
    lender_callback_reentrancy_guard: bool = True
    leverage_position: Optional[LeverageLoopSpec] = None
    reorg_exposure_usd: float = 0.0
    circuit_state: Optional[CircuitBreakerState] = None

    def __post_init__(self) -> None:
        if not self.bundle_id or not self.bundle_id.strip():
            raise ValueError("bundle_id must be non-empty")
        if not self.chain or not self.chain.strip():
            raise ValueError("chain must be non-empty")
        if self.route_type not in VALID_ROUTE_TYPES:
            raise ValueError(
                f"route_type must be one of {sorted(VALID_ROUTE_TYPES)}, got {self.route_type!r}"
            )
        if not self.flashloan_provider or not self.flashloan_provider.strip():
            raise ValueError("flashloan_provider must be non-empty")
        if not self.borrow_token or not self.borrow_token.strip():
            raise ValueError("borrow_token must be non-empty")
        _require_positive(self.borrow_amount_usd, "borrow_amount_usd")
        if not self.execution_channel or not self.execution_channel.strip():
            raise ValueError("execution_channel must be non-empty")
        if self.flashloan_fee_bp is not None:
            fl_fee = _require_non_negative(self.flashloan_fee_bp, "flashloan_fee_bp")
            if fl_fee >= BP_DIVISOR:
                raise ValueError(f"flashloan_fee_bp must be < 10000, got {fl_fee!r}")
        if self.expected_end_notional_usd is not None:
            _require_non_negative(self.expected_end_notional_usd, "expected_end_notional_usd")
        _require_non_negative(self.extra_protocol_fees_usd, "extra_protocol_fees_usd")
        _require_non_negative(self.base_gas_usd, "base_gas_usd")
        _require_non_negative(self.l1_blob_fee_usd, "l1_blob_fee_usd")
        if self.worst_case_gas_usd is not None:
            _require_non_negative(self.worst_case_gas_usd, "worst_case_gas_usd")
        if self.revert_gas_usd is not None:
            _require_non_negative(self.revert_gas_usd, "revert_gas_usd")
        tip_frac = _require_non_negative(self.builder_tip_frac, "builder_tip_frac")
        if tip_frac >= 1.0:
            raise ValueError(f"builder_tip_frac must be in [0, 1), got {tip_frac!r}")
        if self.builder_tip_usd is not None:
            _require_non_negative(self.builder_tip_usd, "builder_tip_usd")
        _require_non_negative(self.pre_balance_usd, "pre_balance_usd")
        _require_non_negative(self.min_net_profit_usd, "min_net_profit_usd")
        if not isinstance(self.bundle_deadline_blocks, int) or self.bundle_deadline_blocks < 1:
            raise ValueError(
                f"bundle_deadline_blocks must be int >= 1, got {self.bundle_deadline_blocks!r}"
            )
        _require_non_negative(self.reorg_exposure_usd, "reorg_exposure_usd")

    @property
    def resolved_flashloan_fee_bp(self) -> float:
        if self.flashloan_fee_bp is not None:
            return float(self.flashloan_fee_bp)
        key = self.flashloan_provider.strip().lower()
        return float(DEFAULT_LENDER_FEE_BP.get(key, 0.0))

    @property
    def total_base_gas_usd(self) -> float:
        return float(self.base_gas_usd + self.l1_blob_fee_usd)

    @property
    def effective_revert_gas_usd(self) -> float:
        if self.revert_protection and self.execution_channel.strip().lower() in PRIVATE_EXECUTION_CHANNELS:
            return 0.0
        if self.revert_gas_usd is not None:
            return float(self.revert_gas_usd)
        return float(0.5 * self.total_base_gas_usd)


@dataclass(frozen=True)
class SandwichAnalysis:
    """Exact closed-form CPMM/CLMM sandwich attack analysis for a single swap hop."""

    hop_id: str
    optimal_frontrun_in: float
    optimal_frontrun_usd: float
    max_slippage_frontrun_in: float
    attacker_token_out_bought: float
    victim_expected_out_no_attack: float
    victim_actual_out_under_attack: float
    victim_loss_usd: float
    attacker_gross_profit_usd: float
    attacker_net_profit_usd: float
    slippage_tolerance_bp: float
    is_sandwichable: bool
    min_out_exceeds_exact_quote: bool

    def to_dict(self) -> Dict[str, Any]:
        return _sanitize_json_value(
            {
                "hop_id": self.hop_id,
                "optimal_frontrun_in": self.optimal_frontrun_in,
                "optimal_frontrun_usd": self.optimal_frontrun_usd,
                "max_slippage_frontrun_in": self.max_slippage_frontrun_in,
                "attacker_token_out_bought": self.attacker_token_out_bought,
                "victim_expected_out_no_attack": self.victim_expected_out_no_attack,
                "victim_actual_out_under_attack": self.victim_actual_out_under_attack,
                "victim_loss_usd": self.victim_loss_usd,
                "attacker_gross_profit_usd": self.attacker_gross_profit_usd,
                "attacker_net_profit_usd": self.attacker_net_profit_usd,
                "slippage_tolerance_bp": self.slippage_tolerance_bp,
                "is_sandwichable": self.is_sandwichable,
                "min_out_exceeds_exact_quote": self.min_out_exceeds_exact_quote,
            }
        )


@dataclass(frozen=True)
class PreFlightGateResult:
    """Result of one pre-flight safety gate."""

    gate_number: int
    gate_name: str
    status: str  # "PASS" | "WARN" | "BLOCK"
    blocker_codes: Tuple[str, ...] = ()
    warning_codes: Tuple[str, ...] = ()
    summary: str = ""
    metrics: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not (1 <= self.gate_number <= 8):
            raise ValueError(f"gate_number must be in [1, 8], got {self.gate_number!r}")
        if self.status not in {GATE_PASS, GATE_WARN, GATE_BLOCK}:
            raise ValueError(f"Invalid gate status: {self.status!r}")
        if self.status == GATE_BLOCK and not self.blocker_codes:
            raise ValueError("BLOCK gate must provide at least one blocker_code")
        if self.status == GATE_PASS and (self.blocker_codes or self.warning_codes):
            raise ValueError("PASS gate must have empty blocker_codes and warning_codes")
        # Validate JSON finiteness eagerly
        object.__setattr__(self, "metrics", _sanitize_json_value(self.metrics))

    def to_dict(self) -> Dict[str, Any]:
        return _sanitize_json_value(
            {
                "gate_number": self.gate_number,
                "gate_name": self.gate_name,
                "status": self.status,
                "blocker_codes": list(self.blocker_codes),
                "warning_codes": list(self.warning_codes),
                "summary": self.summary,
                "metrics": self.metrics,
            }
        )


@dataclass(frozen=True)
class PreFlightVerdict:
    """Final institutional pre-flight security & economic verdict across all 8 gates."""

    bundle_id: str
    chain: str
    route_type: str
    verdict: str  # "APPROVED_FOR_PRIVATE_SIM" | "WARN_REVIEW" | "BLOCKED_UNSAFE"
    approved_for_private_sim: bool
    gates: Tuple[PreFlightGateResult, ...]
    blocker_codes: Tuple[str, ...]
    warning_codes: Tuple[str, ...]
    worst_case_loss_table: Tuple[Dict[str, Any], ...]
    max_worst_case_loss_usd: float
    expected_net_profit_usd: float
    sandwich_extractable_usd: float
    executive_diagnosis: str
    mode: str = VERIFIER_MODE

    def __post_init__(self) -> None:
        if self.mode != VERIFIER_MODE:
            raise ValueError(f"PreFlightVerdict.mode is locked to {VERIFIER_MODE!r}, got {self.mode!r}")
        if self.verdict not in {VERDICT_APPROVED, VERDICT_WARN, VERDICT_BLOCKED}:
            raise ValueError(f"Invalid verdict: {self.verdict!r}")
        if len(self.gates) != 8:
            raise ValueError(f"PreFlightVerdict must contain all 8 gates, got {len(self.gates)}")
        _require_non_negative(self.max_worst_case_loss_usd, "max_worst_case_loss_usd")
        _require_finite(self.expected_net_profit_usd, "expected_net_profit_usd")
        _require_non_negative(self.sandwich_extractable_usd, "sandwich_extractable_usd")
        sanitized_table = tuple(_sanitize_json_value(row) for row in self.worst_case_loss_table)
        object.__setattr__(self, "worst_case_loss_table", sanitized_table)

    def to_dict(self) -> Dict[str, Any]:
        return _sanitize_json_value(
            {
                "mode": self.mode,
                "bundle_id": self.bundle_id,
                "chain": self.chain,
                "route_type": self.route_type,
                "verdict": self.verdict,
                "approved_for_private_sim": self.approved_for_private_sim,
                "blocker_codes": list(self.blocker_codes),
                "warning_codes": list(self.warning_codes),
                "expected_net_profit_usd": self.expected_net_profit_usd,
                "sandwich_extractable_usd": self.sandwich_extractable_usd,
                "max_worst_case_loss_usd": self.max_worst_case_loss_usd,
                "worst_case_loss_table": list(self.worst_case_loss_table),
                "gates": [g.to_dict() for g in self.gates],
                "executive_diagnosis": self.executive_diagnosis,
            }
        )

    def to_json(self) -> str:
        """Strictly finite deterministic JSON representation (`allow_nan=False`)."""
        return json.dumps(self.to_dict(), allow_nan=False, indent=2, sort_keys=True)


# ---------------------------------------------------------------------------
# Pure AMM & exact closed-form CPMM sandwich profitability mathematics
# ---------------------------------------------------------------------------


def cpmm_amount_out(
    amount_in: float,
    reserve_in: float,
    reserve_out: float,
    fee_bp: float,
) -> float:
    """Exact constant-product (`x * y = k`) output for swap input `amount_in >= 0`."""
    x = _require_positive(reserve_in, "reserve_in")
    y = _require_positive(reserve_out, "reserve_out")
    fee = _require_non_negative(fee_bp, "fee_bp")
    if fee >= BP_DIVISOR:
        raise ValueError(f"fee_bp must be in [0, 10000), got {fee_bp!r}")
    dx = _require_non_negative(amount_in, "amount_in")
    if dx == 0.0:
        return 0.0
    gamma = 1.0 - (fee / BP_DIVISOR)
    dx_eff = gamma * dx
    return (dx_eff * y) / (x + dx_eff)


def _simulate_cpmm_sandwich_step(
    frontrun_in: float,
    victim_in: float,
    reserve_in: float,
    reserve_out: float,
    fee_bp: float,
) -> Tuple[float, float, float]:
    """Simulate exact 3-tx CPMM sandwich `(frontrun, victim, backrun)`.

    Returns:
        `(attacker_token_out_bought, victim_out, attacker_gross_profit_in)`
    """
    if frontrun_in <= 0.0:
        victim_out = cpmm_amount_out(victim_in, reserve_in, reserve_out, fee_bp)
        return 0.0, victim_out, 0.0

    # 1. Attacker front-run: token_in -> token_out
    attacker_out = cpmm_amount_out(frontrun_in, reserve_in, reserve_out, fee_bp)
    x1 = reserve_in + frontrun_in
    y1 = reserve_out - attacker_out

    # 2. Victim swap: token_in -> token_out on post-frontrun reserves
    victim_out = cpmm_amount_out(victim_in, x1, y1, fee_bp)
    x2 = x1 + victim_in
    y2 = y1 - victim_out

    # 3. Attacker back-run: token_out -> token_in on post-victim reserves
    backrun_in_received = cpmm_amount_out(attacker_out, y2, x2, fee_bp)
    gross_profit_in = backrun_in_received - frontrun_in
    return attacker_out, victim_out, gross_profit_in


def analyze_cpmm_sandwich(
    *,
    amount_in: float,
    reserve_in: float,
    reserve_out: float,
    fee_bp: float,
    min_amount_out: float,
    token_in_price_usd: float = 1.0,
    token_out_price_usd: Optional[float] = None,
    attacker_gas_usd: float = 0.0,
    max_attacker_capital_usd: float = 100_000_000.0,
    hop_id: str = "hop",
) -> SandwichAnalysis:
    """Closed-form exact CPMM sandwich profitability solver.

    Computes:
      1. Exact maximum front-run `u_slip` keeping `victim_out(u) >= min_amount_out`.
      2. Exact global maximizer `u*` of attacker gross profit on `[0, min(u_slip, cap)]`
         using the closed-form quadratic derivative of the rational profit function.
      3. Exact 3-tx CPMM verification `(frontrun -> victim -> backrun)` at `u*`.
    """
    dx_v = _require_non_negative(amount_in, "amount_in")
    x = _require_positive(reserve_in, "reserve_in")
    y = _require_positive(reserve_out, "reserve_out")
    fee = _require_non_negative(fee_bp, "fee_bp")
    if fee >= BP_DIVISOR:
        raise ValueError(f"fee_bp must be in [0, 10000), got {fee_bp!r}")
    y_min = _require_non_negative(min_amount_out, "min_amount_out")
    p_in = _require_positive(token_in_price_usd, "token_in_price_usd")
    if token_out_price_usd is None:
        # Implied pool mid price if output USD price omitted
        p_out = p_in * (x / y)
    else:
        p_out = _require_positive(token_out_price_usd, "token_out_price_usd")
    att_gas = _require_non_negative(attacker_gas_usd, "attacker_gas_usd")
    att_cap_usd = _require_positive(max_attacker_capital_usd, "max_attacker_capital_usd")

    if dx_v == 0.0:
        return SandwichAnalysis(
            hop_id=hop_id,
            optimal_frontrun_in=0.0,
            optimal_frontrun_usd=0.0,
            max_slippage_frontrun_in=0.0,
            attacker_token_out_bought=0.0,
            victim_expected_out_no_attack=0.0,
            victim_actual_out_under_attack=0.0,
            victim_loss_usd=0.0,
            attacker_gross_profit_usd=0.0,
            attacker_net_profit_usd=0.0,
            slippage_tolerance_bp=0.0,
            is_sandwichable=False,
            min_out_exceeds_exact_quote=False,
        )

    gamma = 1.0 - (fee / BP_DIVISOR)
    y_v0 = cpmm_amount_out(dx_v, x, y, fee)

    if y_min > y_v0 * (1.0 + 1e-9):
        return SandwichAnalysis(
            hop_id=hop_id,
            optimal_frontrun_in=0.0,
            optimal_frontrun_usd=0.0,
            max_slippage_frontrun_in=0.0,
            attacker_token_out_bought=0.0,
            victim_expected_out_no_attack=y_v0,
            victim_actual_out_under_attack=y_v0,
            victim_loss_usd=0.0,
            attacker_gross_profit_usd=0.0,
            attacker_net_profit_usd=0.0,
            slippage_tolerance_bp=0.0,
            is_sandwichable=False,
            min_out_exceeds_exact_quote=True,
        )

    slip_bp = max(0.0, (1.0 - (y_min / y_v0)) * BP_DIVISOR)
    cap_in = att_cap_usd / p_in

    # Maximum front-run size allowed by victim's min_out constraint
    if y_min >= y_v0 * (1.0 - 1e-15):
        u_slip = 0.0
    elif y_min == 0.0:
        u_slip = cap_in
    else:
        a_q = gamma
        b_q = x * (1.0 + gamma) + (gamma * gamma) * dx_v
        c_q = x * (x + gamma * dx_v) * ((y_v0 / y_min) - 1.0)
        if c_q <= 0.0:
            u_slip = 0.0
        else:
            disc = math.sqrt(b_q * b_q + 4.0 * a_q * c_q)
            u_slip = (2.0 * c_q) / (b_q + disc)

    u_max = min(u_slip, cap_in)
    if u_max <= 0.0:
        return SandwichAnalysis(
            hop_id=hop_id,
            optimal_frontrun_in=0.0,
            optimal_frontrun_usd=0.0,
            max_slippage_frontrun_in=0.0,
            attacker_token_out_bought=0.0,
            victim_expected_out_no_attack=y_v0,
            victim_actual_out_under_attack=y_v0,
            victim_loss_usd=0.0,
            attacker_gross_profit_usd=0.0,
            attacker_net_profit_usd=0.0,
            slippage_tolerance_bp=slip_bp,
            is_sandwichable=False,
            min_out_exceeds_exact_quote=False,
        )

    # Rational gross-profit derivative numerator: q2*u^2 + q1*u + q0 = 0
    g2 = gamma * gamma
    a_lin = g2 * (x + dx_v) - x
    b_lin = g2 * (x + dx_v) * (x + gamma * dx_v) - (x * x)

    if b_lin <= 0.0:
        # Round-trip DEX fees strictly dominate victim price impact for ALL u > 0
        return SandwichAnalysis(
            hop_id=hop_id,
            optimal_frontrun_in=0.0,
            optimal_frontrun_usd=0.0,
            max_slippage_frontrun_in=u_max,
            attacker_token_out_bought=0.0,
            victim_expected_out_no_attack=y_v0,
            victim_actual_out_under_attack=y_v0,
            victim_loss_usd=0.0,
            attacker_gross_profit_usd=0.0,
            attacker_net_profit_usd=0.0,
            slippage_tolerance_bp=slip_bp,
            is_sandwichable=False,
            min_out_exceeds_exact_quote=False,
        )

    q2 = -x * (1.0 - gamma) * ((1.0 + gamma) * x - g2 * dx_v)
    q1 = 2.0 * a_lin * (x * x)
    q0 = b_lin * (x * x)

    if q2 >= 0.0:
        u_star = u_max
    else:
        disc_opt = math.sqrt(q1 * q1 - 4.0 * q2 * q0)
        if q1 >= 0.0:
            u_crit = (q1 + disc_opt) / (2.0 * (-q2))
        else:
            u_crit = (2.0 * q0) / (-q1 + disc_opt)
        u_star = min(max(0.0, u_crit), u_max)

    attacker_out, victim_actual_out, gross_profit_in = _simulate_cpmm_sandwich_step(
        u_star, dx_v, x, y, fee
    )
    if gross_profit_in <= 1e-15:
        u_star = 0.0
        attacker_out = 0.0
        victim_actual_out = y_v0
        gross_profit_in = 0.0

    gross_profit_usd = max(0.0, gross_profit_in * p_in)
    net_profit_usd = max(0.0, gross_profit_usd - att_gas)
    victim_loss_usd = max(0.0, (y_v0 - victim_actual_out) * p_out)
    is_sandwichable = net_profit_usd > 0.0

    return SandwichAnalysis(
        hop_id=hop_id,
        optimal_frontrun_in=float(u_star),
        optimal_frontrun_usd=float(u_star * p_in),
        max_slippage_frontrun_in=float(u_max),
        attacker_token_out_bought=float(attacker_out),
        victim_expected_out_no_attack=float(y_v0),
        victim_actual_out_under_attack=float(victim_actual_out),
        victim_loss_usd=float(victim_loss_usd),
        attacker_gross_profit_usd=float(gross_profit_usd),
        attacker_net_profit_usd=float(net_profit_usd),
        slippage_tolerance_bp=float(slip_bp),
        is_sandwichable=is_sandwichable,
        min_out_exceeds_exact_quote=False,
    )


def compute_max_sandwich_profit_usd(
    amount_in: float,
    reserve_in: float,
    reserve_out: float,
    fee_bp: float,
    min_amount_out: float,
    *,
    token_in_price_usd: float = 1.0,
    token_out_price_usd: Optional[float] = None,
    attacker_gas_usd: float = 0.0,
    max_attacker_capital_usd: float = 100_000_000.0,
) -> float:
    """Return exact maximum extractable attacker sandwich profit in USD on a CPMM hop."""
    analysis = analyze_cpmm_sandwich(
        amount_in=amount_in,
        reserve_in=reserve_in,
        reserve_out=reserve_out,
        fee_bp=fee_bp,
        min_amount_out=min_amount_out,
        token_in_price_usd=token_in_price_usd,
        token_out_price_usd=token_out_price_usd,
        attacker_gas_usd=attacker_gas_usd,
        max_attacker_capital_usd=max_attacker_capital_usd,
    )
    return float(analysis.attacker_net_profit_usd)


# ---------------------------------------------------------------------------
# Accounting helper shared consistently across Gate 4, Gate 5, and Verdict
# ---------------------------------------------------------------------------


def _compute_route_economics(
    spec: FlashloanBundleSpec,
    policy: VerifierPolicy,
) -> Dict[str, Any]:
    """Compute exact flashloan repayment, DEX fees, end notional, tip, and balance deltas."""
    borrow_usd = float(spec.borrow_amount_usd)
    fl_fee_bp = spec.resolved_flashloan_fee_bp
    fl_fee_usd = borrow_usd * (fl_fee_bp / BP_DIVISOR)
    repayment_usd = borrow_usd + fl_fee_usd
    dex_fees_usd = float(sum(h.dex_fee_usd for h in spec.hops))

    # Simulate chained hop output when hops form a closed borrow_token cycle
    simulated_cycle_end_usd: Optional[float] = None
    is_closed_cycle = (
        len(spec.hops) > 0
        and spec.hops[0].token_in == spec.borrow_token
        and spec.hops[-1].token_out == spec.borrow_token
    )
    if is_closed_cycle:
        # Check hop token connectivity
        chain_valid = all(
            spec.hops[i].token_out == spec.hops[i + 1].token_in for i in range(len(spec.hops) - 1)
        )
        if chain_valid:
            running_amount = spec.hops[0].amount_in
            for hop in spec.hops:
                reserves = hop.effective_virtual_reserves()
                if reserves is not None and hop.pool_type in {"cpmm", "clmm"}:
                    running_amount = cpmm_amount_out(running_amount, reserves[0], reserves[1], hop.fee_bp)
                else:
                    scale = running_amount / hop.amount_in
                    running_amount = hop.expected_amount_out * scale
            simulated_cycle_end_usd = float(running_amount * spec.hops[-1].token_out_price_usd)

    proceeds_inflated = False
    if spec.expected_end_notional_usd is not None:
        end_notional_usd = float(spec.expected_end_notional_usd)
        if (
            spec.route_type == "arb"
            and simulated_cycle_end_usd is not None
            and end_notional_usd > simulated_cycle_end_usd * (1.0 + 1e-6) + 1e-6
        ):
            proceeds_inflated = True
    elif simulated_cycle_end_usd is not None:
        end_notional_usd = simulated_cycle_end_usd
    elif spec.hops:
        # Fall back to final hop's expected output USD value
        last_hop = spec.hops[-1]
        end_notional_usd = float(last_hop.expected_amount_out * last_hop.token_out_price_usd)
    else:
        # Zero-hop route without explicit proceeds cannot claim surplus
        end_notional_usd = 0.0

    base_gas_total_usd = spec.total_base_gas_usd
    if spec.worst_case_gas_usd is not None:
        worst_case_gas_usd = max(base_gas_total_usd, float(spec.worst_case_gas_usd))
    else:
        worst_case_gas_usd = float(policy.gate4_worst_case_gas_mult * base_gas_total_usd)

    gross_surplus_before_tip_and_gas_usd = end_notional_usd - repayment_usd - spec.extra_protocol_fees_usd

    if spec.builder_tip_usd is not None:
        builder_tip_usd = float(spec.builder_tip_usd)
    else:
        pre_tip_1x = gross_surplus_before_tip_and_gas_usd - base_gas_total_usd
        builder_tip_usd = float(spec.builder_tip_frac * max(0.0, pre_tip_1x))

    # On-chain executor profit-token balance delta (after repayment, protocol fees, builder tip)
    balance_delta_usd = gross_surplus_before_tip_and_gas_usd - builder_tip_usd
    post_balance_usd = spec.pre_balance_usd + balance_delta_usd
    required_balance_delta_usd = spec.min_net_profit_usd + worst_case_gas_usd
    expected_net_profit_usd = balance_delta_usd - base_gas_total_usd
    worst_case_net_profit_usd = balance_delta_usd - worst_case_gas_usd

    return {
        "borrow_amount_usd": borrow_usd,
        "flashloan_fee_bp": fl_fee_bp,
        "flashloan_fee_usd": fl_fee_usd,
        "repayment_usd": repayment_usd,
        "dex_fees_usd": dex_fees_usd,
        "extra_protocol_fees_usd": float(spec.extra_protocol_fees_usd),
        "end_notional_usd": end_notional_usd,
        "simulated_cycle_end_usd": simulated_cycle_end_usd,
        "proceeds_inflated": proceeds_inflated,
        "gross_surplus_before_tip_and_gas_usd": gross_surplus_before_tip_and_gas_usd,
        "base_gas_total_usd": base_gas_total_usd,
        "worst_case_gas_usd": worst_case_gas_usd,
        "builder_tip_usd": builder_tip_usd,
        "pre_balance_usd": float(spec.pre_balance_usd),
        "post_balance_usd": post_balance_usd,
        "balance_delta_usd": balance_delta_usd,
        "required_balance_delta_usd": required_balance_delta_usd,
        "expected_net_profit_usd": expected_net_profit_usd,
        "worst_case_net_profit_usd": worst_case_net_profit_usd,
    }


def compute_leveraged_stress_health_factor(
    position: LeverageLoopSpec,
    *,
    collateral_shock_frac: float = 0.30,
    borrow_rate_spike_frac: float = 3.00,
) -> Dict[str, float]:
    """Compute baseline and stressed health factor under collateral crash + borrow-rate spike."""
    shock = _require_positive(collateral_shock_frac, "collateral_shock_frac")
    if shock >= 1.0:
        raise ValueError(f"collateral_shock_frac must be in (0, 1), got {shock!r}")
    spike = _require_non_negative(borrow_rate_spike_frac, "borrow_rate_spike_frac")

    c0 = position.post_tx_collateral_usd
    d0 = position.post_tx_debt_usd
    lt = position.liquidation_threshold

    base_hf = (c0 * lt) / d0
    base_ltv = d0 / c0
    base_equity = c0 - d0
    effective_leverage = (c0 / base_equity) if base_equity > 0.0 else 0.0

    stressed_collateral = c0 * (1.0 - shock)
    stressed_borrow_apr = position.base_borrow_apr * (1.0 + spike)
    interest_factor = 1.0 + stressed_borrow_apr * (position.stress_horizon_days / DAYS_PER_YEAR)
    debt_price_factor = 1.0 - (position.debt_shock_beta * shock)
    stressed_debt = d0 * debt_price_factor * interest_factor
    stressed_hf = (stressed_collateral * lt) / stressed_debt
    stressed_ltv = stressed_debt / stressed_collateral
    stressed_equity = stressed_collateral - stressed_debt
    stress_equity_loss_usd = max(0.0, base_equity - stressed_equity)

    # Annualized net carry on equity under stressed borrow rate
    stressed_net_carry_usd_yr = (
        stressed_collateral * position.base_supply_apr - stressed_debt * stressed_borrow_apr
    )

    return {
        "base_collateral_usd": float(c0),
        "base_debt_usd": float(d0),
        "base_equity_usd": float(base_equity),
        "effective_leverage_x": float(effective_leverage),
        "liquidation_threshold": float(lt),
        "base_ltv": float(base_ltv),
        "base_health_factor": float(base_hf),
        "collateral_shock_frac": float(shock),
        "borrow_rate_spike_frac": float(spike),
        "debt_shock_beta": float(position.debt_shock_beta),
        "stressed_borrow_apr": float(stressed_borrow_apr),
        "stressed_collateral_usd": float(stressed_collateral),
        "stressed_debt_usd": float(stressed_debt),
        "stressed_equity_usd": float(stressed_equity),
        "stress_equity_loss_usd": float(stress_equity_loss_usd),
        "stressed_ltv": float(stressed_ltv),
        "stressed_health_factor": float(stressed_hf),
        "stressed_net_carry_usd_yr": float(stressed_net_carry_usd_yr),
    }


# ---------------------------------------------------------------------------
# Individual Pre-Flight Safety Gates (1 through 8)
# ---------------------------------------------------------------------------


def gate_1_sandwich_and_slippage(
    spec: FlashloanBundleSpec,
    policy: VerifierPolicy = DEFAULT_POLICY,
) -> PreFlightGateResult:
    """Gate 1: Sandwich & `min_out` Slippage Tightness Gate."""
    blockers: List[str] = []
    warnings: List[str] = []
    hop_reports: List[Dict[str, Any]] = []
    total_sandwich_usd = 0.0
    total_victim_loss_usd = 0.0
    max_slippage_bp = 0.0

    for hop in spec.hops:
        reserves = hop.effective_virtual_reserves()
        if hop.pool_type in {"cpmm", "clmm"}:
            if reserves is None:
                blockers.append("MISSING_POOL_RESERVES_FOR_SANDWICH_PROOF")
                slip_bp = max(0.0, (1.0 - (hop.min_amount_out / hop.expected_amount_out)) * BP_DIVISOR)
                max_slippage_bp = max(max_slippage_bp, slip_bp)
                hop_reports.append(
                    {
                        "hop_id": hop.hop_id,
                        "pool_type": hop.pool_type,
                        "reserves_present": False,
                        "slippage_tolerance_bp": slip_bp,
                        "attacker_net_profit_usd": 0.0,
                    }
                )
                continue

            analysis = analyze_cpmm_sandwich(
                amount_in=hop.amount_in,
                reserve_in=reserves[0],
                reserve_out=reserves[1],
                fee_bp=hop.fee_bp,
                min_amount_out=hop.min_amount_out,
                token_in_price_usd=hop.token_in_price_usd,
                token_out_price_usd=hop.token_out_price_usd,
                attacker_gas_usd=policy.attacker_sandwich_gas_usd,
                max_attacker_capital_usd=policy.max_attacker_capital_usd,
                hop_id=hop.hop_id,
            )
            hop_reports.append(analysis.to_dict())
            total_sandwich_usd += analysis.attacker_net_profit_usd
            total_victim_loss_usd += analysis.victim_loss_usd
            max_slippage_bp = max(max_slippage_bp, analysis.slippage_tolerance_bp)

            if analysis.min_out_exceeds_exact_quote:
                blockers.append("MIN_OUT_EXCEEDS_POOL_QUOTE")
            if analysis.attacker_net_profit_usd > policy.max_sandwich_extractable_usd:
                blockers.append("SANDWICH_PROFITABLE")
            if analysis.slippage_tolerance_bp > policy.max_atomic_slippage_bp:
                blockers.append("SLIPPAGE_EXCEEDS_ATOMIC_ENVELOPE")
        else:
            # StableSwap or RFQ hop: check min_out sanity and slippage envelope
            if hop.min_amount_out > hop.expected_amount_out * (1.0 + 1e-9):
                blockers.append("MIN_OUT_EXCEEDS_POOL_QUOTE")
                slip_bp = 0.0
            else:
                slip_bp = max(0.0, (1.0 - (hop.min_amount_out / hop.expected_amount_out)) * BP_DIVISOR)
            max_slippage_bp = max(max_slippage_bp, slip_bp)
            if slip_bp > policy.max_atomic_slippage_bp:
                blockers.append("SLIPPAGE_EXCEEDS_ATOMIC_ENVELOPE")
            hop_reports.append(
                {
                    "hop_id": hop.hop_id,
                    "pool_type": hop.pool_type,
                    "slippage_tolerance_bp": slip_bp,
                    "attacker_net_profit_usd": 0.0,
                    "victim_loss_usd": 0.0,
                }
            )

    if total_sandwich_usd > policy.max_sandwich_extractable_usd:
        blockers.append("SANDWICH_PROFITABLE")

    uniq_blockers = _unique_ordered(blockers)
    uniq_warnings = _unique_ordered(warnings)
    if uniq_blockers:
        status = GATE_BLOCK
        summary = (
            f"BLOCKED: max attacker sandwich extraction is ${total_sandwich_usd:,.2f} "
            f"(max hop slippage {max_slippage_bp:.2f} bp vs cap {policy.max_atomic_slippage_bp:.2f} bp)."
        )
    elif uniq_warnings:
        status = GATE_WARN
        summary = f"WARN: slippage envelope review needed (max {max_slippage_bp:.2f} bp)."
    else:
        status = GATE_PASS
        summary = (
            f"PASS: zero extractable sandwich profit (${total_sandwich_usd:,.2f}) across "
            f"{len(spec.hops)} hop(s); max slippage {max_slippage_bp:.2f} bp <= "
            f"{policy.max_atomic_slippage_bp:.2f} bp."
        )

    return PreFlightGateResult(
        gate_number=1,
        gate_name="sandwich_and_slippage_tightness",
        status=status,
        blocker_codes=uniq_blockers,
        warning_codes=uniq_warnings,
        summary=summary,
        metrics={
            "hops_evaluated": len(spec.hops),
            "sandwich_extractable_usd": total_sandwich_usd,
            "victim_max_loss_usd": total_victim_loss_usd,
            "max_slippage_tolerance_bp": max_slippage_bp,
            "max_atomic_slippage_bp": policy.max_atomic_slippage_bp,
            "hop_analyses": hop_reports,
        },
    )


def gate_2_execution_channel(
    spec: FlashloanBundleSpec,
    policy: VerifierPolicy = DEFAULT_POLICY,
) -> PreFlightGateResult:
    """Gate 2: Execution-Channel & Mempool-Protection Gate."""
    blockers: List[str] = []
    warnings: List[str] = []

    channel = spec.execution_channel.strip().lower()
    if channel in PUBLIC_EXECUTION_CHANNELS:
        blockers.append("PUBLIC_MEMPOOL_FORBIDDEN")
    elif channel not in policy.allowed_private_channels:
        blockers.append("UNKNOWN_EXECUTION_CHANNEL")

    if not spec.revert_protection:
        blockers.append("REVERT_PROTECTION_REQUIRED")

    if spec.bundle_deadline_blocks > policy.max_bundle_deadline_blocks:
        warnings.append("EXCESSIVE_BUNDLE_TTL_BLOCKS")

    uniq_blockers = _unique_ordered(blockers)
    uniq_warnings = _unique_ordered(warnings)
    if uniq_blockers:
        status = GATE_BLOCK
        summary = (
            f"BLOCKED: execution_channel={spec.execution_channel!r}, "
            f"revert_protection={spec.revert_protection} violates private-bundle mempool guard."
        )
    elif uniq_warnings:
        status = GATE_WARN
        summary = (
            f"WARN: private channel {spec.execution_channel!r} active with revert protection, "
            f"but bundle TTL={spec.bundle_deadline_blocks} blocks exceeds {policy.max_bundle_deadline_blocks}."
        )
    else:
        status = GATE_PASS
        relay_str = f" ({spec.relay_name})" if spec.relay_name else ""
        summary = (
            f"PASS: private channel {spec.execution_channel!r}{relay_str} with revert protection "
            f"and TTL={spec.bundle_deadline_blocks} block(s)."
        )

    return PreFlightGateResult(
        gate_number=2,
        gate_name="execution_channel_and_mempool_protection",
        status=status,
        blocker_codes=uniq_blockers,
        warning_codes=uniq_warnings,
        summary=summary,
        metrics={
            "execution_channel": channel,
            "relay_name": spec.relay_name,
            "revert_protection": spec.revert_protection,
            "bundle_deadline_blocks": spec.bundle_deadline_blocks,
            "max_bundle_deadline_blocks": policy.max_bundle_deadline_blocks,
            "is_private_channel": channel in policy.allowed_private_channels,
        },
    )


def gate_3_token_and_callback_security(
    spec: FlashloanBundleSpec,
    policy: VerifierPolicy = DEFAULT_POLICY,
) -> PreFlightGateResult:
    """Gate 3: Token & Callback Reentrancy Surface Gate."""
    blockers: List[str] = []
    warnings: List[str] = []
    flagged_tokens: List[str] = []
    flagged_hooks: List[str] = []
    flagged_pools: List[str] = []

    # 1. Flashloan lender whitelist & callback reentrancy guard
    lender_key = spec.flashloan_provider.strip().lower()
    if lender_key in DEPRECATED_FLASHLOAN_LENDERS:
        blockers.append("DEPRECATED_FLASHLOAN_LENDER")
    elif spec.lender_whitelisted is False:
        blockers.append("UNWHITELISTED_FLASHLOAN_LENDER")
    elif spec.lender_whitelisted is None and lender_key not in policy.whitelisted_lenders:
        blockers.append("UNWHITELISTED_FLASHLOAN_LENDER")

    if not spec.lender_callback_reentrancy_guard:
        blockers.append("MISSING_CALLBACK_REENTRANCY_GUARD")

    # 2. Token security profiles (fail closed if any route token is unprofiled)
    token_by_symbol: Dict[str, TokenSecurityProfile] = {t.symbol: t for t in spec.tokens}
    referenced_tokens = {spec.borrow_token}
    for hop in spec.hops:
        referenced_tokens.add(hop.token_in)
        referenced_tokens.add(hop.token_out)

    missing_profiles = sorted(referenced_tokens - set(token_by_symbol.keys()))
    if missing_profiles:
        blockers.append("UNPROFILED_TOKEN_IN_ROUTE")

    for tok in sorted(spec.tokens, key=lambda t: (t.symbol, t.address)):
        tok_issues: List[str] = []
        if tok.is_fee_on_transfer or tok.transfer_tax_bp > 0.0:
            blockers.append("FEE_ON_TRANSFER_TOKEN")
            tok_issues.append("fee_on_transfer")
        if tok.is_rebasing:
            blockers.append("REBASING_TOKEN")
            tok_issues.append("rebasing")
        if tok.has_erc777_callbacks:
            blockers.append("ERC777_CALLBACK_REENTRANCY_RISK")
            tok_issues.append("erc777_callbacks")
        if tok.is_unverified_contract:
            blockers.append("UNVERIFIED_TOKEN_CONTRACT")
            tok_issues.append("unverified_contract")
        if tok.is_mutable_proxy and not tok.proxy_whitelisted:
            blockers.append("UNTRUSTED_MUTABLE_PROXY_TOKEN")
            tok_issues.append("untrusted_mutable_proxy")
        if tok.is_paused_or_blacklisted:
            blockers.append("PAUSED_OR_BLACKLISTED_TOKEN")
            tok_issues.append("paused_or_blacklisted")
        if tok.has_weird_return_value:
            warnings.append("NON_STANDARD_ERC20_RETURN_VALUE")
            tok_issues.append("weird_return_value")
        if tok_issues:
            flagged_tokens.append(f"{tok.symbol}:{','.join(tok_issues)}")

    # 3. Pool contracts & Uniswap V4 hook whitelist
    whitelisted_hooks_lower = {h.strip().lower() for h in policy.whitelisted_hooks}
    for hop in spec.hops:
        if hop.hook_address is not None and hop.hook_address.strip():
            hook_norm = hop.hook_address.strip().lower()
            if not hop.hook_whitelisted and hook_norm not in whitelisted_hooks_lower:
                blockers.append("UNWHITELISTED_UNIV4_HOOK")
                flagged_hooks.append(f"{hop.hop_id}:{hop.hook_address}")
        if not hop.pool_contract_verified:
            blockers.append("UNVERIFIED_POOL_CONTRACT")
            flagged_pools.append(f"{hop.hop_id}:unverified")
        if hop.pool_is_mutable_proxy and not hop.pool_proxy_whitelisted:
            blockers.append("UNTRUSTED_MUTABLE_PROXY_POOL")
            flagged_pools.append(f"{hop.hop_id}:untrusted_mutable_proxy")

    uniq_blockers = _unique_ordered(blockers)
    uniq_warnings = _unique_ordered(warnings)
    if uniq_blockers:
        status = GATE_BLOCK
        summary = (
            f"BLOCKED: unsafe token/callback/hook/lender surface detected "
            f"({', '.join(uniq_blockers)})."
        )
    elif uniq_warnings:
        status = GATE_WARN
        summary = (
            f"WARN: non-standard ERC-20 return behavior flagged on {flagged_tokens}; "
            f"confirm SafeERC20 wrapper usage."
        )
    else:
        status = GATE_PASS
        summary = (
            f"PASS: whitelisted lender {spec.flashloan_provider!r} with callback lock, "
            f"{len(spec.tokens)} clean token profile(s), and verified pools/hooks."
        )

    return PreFlightGateResult(
        gate_number=3,
        gate_name="token_and_callback_reentrancy_surface",
        status=status,
        blocker_codes=uniq_blockers,
        warning_codes=uniq_warnings,
        summary=summary,
        metrics={
            "flashloan_provider": lender_key,
            "lender_callback_reentrancy_guard": spec.lender_callback_reentrancy_guard,
            "tokens_inspected": len(spec.tokens),
            "missing_token_profiles": missing_profiles,
            "flagged_tokens": flagged_tokens,
            "flagged_hooks": flagged_hooks,
            "flagged_pools": flagged_pools,
        },
    )


def gate_4_profit_conservation(
    spec: FlashloanBundleSpec,
    policy: VerifierPolicy = DEFAULT_POLICY,
) -> PreFlightGateResult:
    """Gate 4: Atomic Post-Repayment Net Profit Conservation Gate."""
    econ = _compute_route_economics(spec, policy)
    blockers: List[str] = []
    warnings: List[str] = []

    if econ["proceeds_inflated"]:
        blockers.append("PROCEEDS_EXCEED_HOP_SIMULATION")

    if econ["end_notional_usd"] + 1e-12 < econ["repayment_usd"]:
        blockers.append("FLASHLOAN_REPAYMENT_INSOLVENT")

    balance_delta = econ["balance_delta_usd"]
    required_delta = econ["required_balance_delta_usd"]
    if balance_delta + 1e-12 < required_delta:
        blockers.append("NET_PROFIT_CONSERVATION_FAILED")

    if (
        spec.route_type in {"arb", "liquidation", "solver"}
        and spec.min_net_profit_usd == 0.0
        and balance_delta <= econ["worst_case_gas_usd"] + 1e-12
    ):
        blockers.append("NEGATIVE_OR_ZERO_NET_PROFIT")

    uniq_blockers = _unique_ordered(blockers)
    uniq_warnings = _unique_ordered(warnings)
    if uniq_blockers:
        status = GATE_BLOCK
        summary = (
            f"BLOCKED: post-pre balance delta ${balance_delta:,.2f} fails conservation floor "
            f"${required_delta:,.2f} (min_net_profit ${spec.min_net_profit_usd:,.2f} + "
            f"worst_case_gas ${econ['worst_case_gas_usd']:,.2f})."
        )
    else:
        status = GATE_PASS
        summary = (
            f"PASS: post-pre balance delta ${balance_delta:,.2f} >= required "
            f"${required_delta:,.2f} (expected 1x net profit ${econ['expected_net_profit_usd']:,.2f})."
        )

    return PreFlightGateResult(
        gate_number=4,
        gate_name="atomic_profit_conservation",
        status=status,
        blocker_codes=uniq_blockers,
        warning_codes=uniq_warnings,
        summary=summary,
        metrics=econ,
    )


def gate_5_gas_and_blob_stress(
    spec: FlashloanBundleSpec,
    policy: VerifierPolicy = DEFAULT_POLICY,
) -> PreFlightGateResult:
    """Gate 5: Gas & L1 Blob-Fee Surge Stress Gate (`2x`, `5x`, `10x`)."""
    econ = _compute_route_economics(spec, policy)
    blockers: List[str] = []
    warnings: List[str] = []

    is_private_safe_revert = (
        spec.execution_channel.strip().lower() in policy.allowed_private_channels
        and spec.revert_protection
        and spec.onchain_profit_check
    )
    gross_surplus = econ["gross_surplus_before_tip_and_gas_usd"]
    base_gas = spec.base_gas_usd
    blob_fee = spec.l1_blob_fee_usd
    scenarios: List[Dict[str, Any]] = []

    # Always include policy.required_positive_gas_mult explicitly in the evaluated stress grid
    # (sorted & deduplicated within 1e-12) so a sparse caller schedule never skips the mandatory tier.
    eval_multipliers: List[float] = []
    for raw_mult in (*policy.gas_stress_multipliers, float(policy.required_positive_gas_mult)):
        m_val = float(raw_mult)
        if not any(abs(m_val - existing) <= 1e-12 for existing in eval_multipliers):
            eval_multipliers.append(m_val)
    eval_multipliers.sort()

    for mult in eval_multipliers:
        stressed_base = mult * base_gas
        stressed_blob = mult * blob_fee
        stressed_total_gas = stressed_base + stressed_blob

        if spec.builder_tip_usd is not None:
            tip_m = float(spec.builder_tip_usd)
            net_m = gross_surplus - tip_m - stressed_total_gas
        else:
            pre_tip_m = gross_surplus - stressed_total_gas
            tip_m = float(spec.builder_tip_frac * max(0.0, pre_tip_m))
            net_m = pre_tip_m - tip_m

        profitable = net_m > 0.0
        safe_zero_loss_revert = (not profitable) and is_private_safe_revert
        if profitable:
            worst_loss = 0.0
        elif safe_zero_loss_revert:
            worst_loss = 0.0
        else:
            worst_loss = max(abs(net_m), mult * spec.effective_revert_gas_usd)

        tier_tag = f"{int(mult)}X" if float(mult).is_integer() else f"{mult:g}X"
        if not profitable:
            if mult <= policy.required_positive_gas_mult + 1e-12:
                blockers.append(f"GAS_SURGE_{tier_tag}_NEGATIVE")
            elif safe_zero_loss_revert:
                warnings.append(f"GAS_SURGE_{tier_tag}_SAFE_REVERT_ONLY")
            else:
                blockers.append(f"GAS_SURGE_{tier_tag}_UNPROTECTED_LOSS")

        scenarios.append(
            {
                "multiplier": float(mult),
                "stressed_base_gas_usd": float(stressed_base),
                "stressed_l1_blob_fee_usd": float(stressed_blob),
                "stressed_total_gas_usd": float(stressed_total_gas),
                "builder_tip_usd": float(tip_m),
                "net_profit_usd": float(net_m),
                "remains_net_positive": profitable,
                "reverts_safely_at_zero_loss": safe_zero_loss_revert,
                "worst_case_loss_usd": float(worst_loss),
            }
        )

    uniq_blockers = _unique_ordered(blockers)
    uniq_warnings = _unique_ordered(warnings)
    if uniq_blockers:
        status = GATE_BLOCK
        summary = (
            f"BLOCKED: gas/blob surge stress failed ({', '.join(uniq_blockers)}) "
            f"at base gas+blob ${spec.total_base_gas_usd:,.2f}."
        )
    elif uniq_warnings:
        status = GATE_WARN
        summary = (
            f"WARN: survives up to {policy.required_positive_gas_mult:g}x gas/blob surge profitably; "
            f"higher extreme surge relies on $0-loss private bundle revert ({', '.join(uniq_warnings)})."
        )
    else:
        status = GATE_PASS
        max_mult = max(eval_multipliers)
        max_tag = f"{int(max_mult)}x" if float(max_mult).is_integer() else f"{max_mult:g}x"
        summary = (
            f"PASS: strictly net-positive through {max_mult:g}x gas & L1 blob-fee surge "
            f"({max_tag} net ${scenarios[-1]['net_profit_usd']:,.2f})."
        )

    return PreFlightGateResult(
        gate_number=5,
        gate_name="gas_and_blob_fee_surge_stress",
        status=status,
        blocker_codes=uniq_blockers,
        warning_codes=uniq_warnings,
        summary=summary,
        metrics={
            "base_gas_usd": float(base_gas),
            "l1_blob_fee_usd": float(blob_fee),
            "required_positive_gas_mult": float(policy.required_positive_gas_mult),
            "evaluated_multipliers": [float(m) for m in eval_multipliers],
            "private_safe_revert_capable": is_private_safe_revert,
            "stress_scenarios": scenarios,
        },
    )


def gate_6_oracle_freshness_and_twap(
    spec: FlashloanBundleSpec,
    policy: VerifierPolicy = DEFAULT_POLICY,
) -> PreFlightGateResult:
    """Gate 6: Oracle Freshness & TWAP-vs-Spot Manipulation Guard."""
    blockers: List[str] = []
    warnings: List[str] = []
    oracle_reports: List[Dict[str, Any]] = []

    requires_oracle = spec.route_type in ORACLE_REQUIRED_ROUTE_TYPES
    if requires_oracle and not spec.oracles:
        blockers.append("MISSING_REQUIRED_ORACLE_SNAPSHOT")

    max_spot_twap_bp = 0.0
    max_oracle_age_ms = 0

    for snap in sorted(spec.oracles, key=lambda o: (o.oracle_id, o.asset)):
        age_ms = snap.as_of_ms - snap.oracle_updated_at_ms
        spot_vs_twap_bp = (abs(snap.spot_price_usd - snap.twap_price_usd) / snap.twap_price_usd) * BP_DIVISOR
        oracle_vs_twap_bp = (
            abs(snap.oracle_price_usd - snap.twap_price_usd) / snap.twap_price_usd
        ) * BP_DIVISOR
        oracle_vs_spot_bp = (
            abs(snap.oracle_price_usd - snap.spot_price_usd) / snap.spot_price_usd
        ) * BP_DIVISOR

        max_spot_twap_bp = max(max_spot_twap_bp, spot_vs_twap_bp)
        if age_ms >= 0:
            max_oracle_age_ms = max(max_oracle_age_ms, age_ms)

        snap_flags: List[str] = []
        if age_ms < 0:
            blockers.append("ORACLE_FUTURE_TIMESTAMP")
            snap_flags.append("future_timestamp")
        elif age_ms > snap.heartbeat_ms:
            blockers.append("ORACLE_STALE_HEARTBEAT_EXCEEDED")
            snap_flags.append("stale_heartbeat")

        if not snap.round_complete:
            blockers.append("ORACLE_ROUND_INCOMPLETE")
            snap_flags.append("round_incomplete")

        if snap.confidence_interval_bp > policy.max_oracle_confidence_bp:
            blockers.append("ORACLE_CONFIDENCE_TOO_WIDE")
            snap_flags.append("confidence_too_wide")

        if snap.twap_window_s < policy.min_twap_window_s:
            blockers.append("TWAP_WINDOW_TOO_SHORT_MANIPULABLE")
            snap_flags.append("twap_window_too_short")

        if spot_vs_twap_bp > policy.max_spot_vs_twap_bp:
            blockers.append("SPOT_TWAP_MANIPULATION_DIVERGENCE")
            snap_flags.append("spot_twap_divergence")

        if oracle_vs_twap_bp > policy.max_oracle_vs_twap_bp:
            blockers.append("ORACLE_TWAP_DIVERGENCE")
            snap_flags.append("oracle_twap_divergence")

        if oracle_vs_spot_bp > policy.max_oracle_vs_spot_bp:
            blockers.append("ORACLE_SPOT_DIVERGENCE")
            snap_flags.append("oracle_spot_divergence")

        oracle_reports.append(
            {
                "oracle_id": snap.oracle_id,
                "provider": snap.provider,
                "asset": snap.asset,
                "age_ms": int(age_ms),
                "heartbeat_ms": int(snap.heartbeat_ms),
                "spot_vs_twap_bp": float(spot_vs_twap_bp),
                "oracle_vs_twap_bp": float(oracle_vs_twap_bp),
                "oracle_vs_spot_bp": float(oracle_vs_spot_bp),
                "confidence_interval_bp": float(snap.confidence_interval_bp),
                "twap_window_s": int(snap.twap_window_s),
                "round_complete": snap.round_complete,
                "flags": snap_flags,
            }
        )

    uniq_blockers = _unique_ordered(blockers)
    uniq_warnings = _unique_ordered(warnings)
    if uniq_blockers:
        status = GATE_BLOCK
        summary = (
            f"BLOCKED: oracle freshness/manipulation guard failed ({', '.join(uniq_blockers)}); "
            f"max spot-vs-TWAP divergence {max_spot_twap_bp:.1f} bp."
        )
    elif not spec.oracles:
        status = GATE_PASS
        summary = (
            f"PASS: route_type={spec.route_type!r} is non-oracle-dependent (0 oracle feeds checked)."
        )
    else:
        status = GATE_PASS
        summary = (
            f"PASS: {len(spec.oracles)} oracle feed(s) fresh within heartbeat; "
            f"max spot-vs-TWAP divergence {max_spot_twap_bp:.1f} bp <= {policy.max_spot_vs_twap_bp:.1f} bp."
        )

    return PreFlightGateResult(
        gate_number=6,
        gate_name="oracle_freshness_and_twap_manipulation",
        status=status,
        blocker_codes=uniq_blockers,
        warning_codes=uniq_warnings,
        summary=summary,
        metrics={
            "applicable": requires_oracle or len(spec.oracles) > 0,
            "oracles_checked": len(spec.oracles),
            "max_oracle_age_ms": int(max_oracle_age_ms),
            "max_spot_vs_twap_bp": float(max_spot_twap_bp),
            "max_spot_vs_twap_limit_bp": float(policy.max_spot_vs_twap_bp),
            "oracle_reports": oracle_reports,
        },
    )


def gate_7_leverage_cascade_stress(
    spec: FlashloanBundleSpec,
    policy: VerifierPolicy = DEFAULT_POLICY,
) -> PreFlightGateResult:
    """Gate 7: Leveraged Loop Liquidation-Cascade Stress Gate (-30% collateral & +300% borrow rate)."""
    blockers: List[str] = []
    warnings: List[str] = []

    requires_leverage = spec.route_type in LEVERAGE_ROUTE_TYPES
    if spec.leverage_position is None:
        if requires_leverage:
            return PreFlightGateResult(
                gate_number=7,
                gate_name="leverage_loop_liquidation_cascade_stress",
                status=GATE_BLOCK,
                blocker_codes=("MISSING_LEVERAGE_POSITION_SPEC",),
                warning_codes=(),
                summary=(
                    f"BLOCKED: route_type={spec.route_type!r} requires a LeverageLoopSpec "
                    f"for -30% collateral / +300% borrow-rate stress verification."
                ),
                metrics={
                    "applicable": True,
                    "min_stress_health_factor": float(policy.min_stress_health_factor),
                    "stress_equity_loss_usd": 0.0,
                },
            )
        return PreFlightGateResult(
            gate_number=7,
            gate_name="leverage_loop_liquidation_cascade_stress",
            status=GATE_PASS,
            blocker_codes=(),
            warning_codes=(),
            summary=f"PASS: stateless atomic route_type={spec.route_type!r} carries zero post-tx leverage.",
            metrics={
                "applicable": False,
                "post_tx_leverage_x": 0.0,
                "stress_equity_loss_usd": 0.0,
                "min_stress_health_factor": float(policy.min_stress_health_factor),
            },
        )

    stress = compute_leveraged_stress_health_factor(
        spec.leverage_position,
        collateral_shock_frac=policy.collateral_shock_frac,
        borrow_rate_spike_frac=policy.borrow_rate_spike_frac,
    )
    base_hf = stress["base_health_factor"]
    stressed_hf = stress["stressed_health_factor"]

    if stress["base_equity_usd"] <= 0.0 or stress["stressed_equity_usd"] <= 0.0:
        blockers.append("STRESS_NEGATIVE_EQUITY_INSOLVENCY")
    if base_hf < policy.min_stress_health_factor:
        blockers.append("BASE_HEALTH_FACTOR_TOO_LOW")
    if stressed_hf < 1.0:
        blockers.append("STRESS_LIQUIDATION_CASCADE_HF_BELOW_1")
    elif stressed_hf < policy.min_stress_health_factor:
        blockers.append("STRESS_HEALTH_FACTOR_BELOW_MIN")

    uniq_blockers = _unique_ordered(blockers)
    uniq_warnings = _unique_ordered(warnings)
    if uniq_blockers:
        status = GATE_BLOCK
        summary = (
            f"BLOCKED: {stress['effective_leverage_x']:.2f}x position drops from base HF {base_hf:.3f} "
            f"to stressed HF {stressed_hf:.3f} (< {policy.min_stress_health_factor:.2f}) under "
            f"-{policy.collateral_shock_frac * 100:.0f}% collateral shock & "
            f"+{policy.borrow_rate_spike_frac * 100:.0f}% borrow spike."
        )
    else:
        status = GATE_PASS
        summary = (
            f"PASS: {stress['effective_leverage_x']:.2f}x position maintains stressed HF "
            f"{stressed_hf:.3f} >= {policy.min_stress_health_factor:.2f} under "
            f"-{policy.collateral_shock_frac * 100:.0f}% collateral shock & "
            f"+{policy.borrow_rate_spike_frac * 100:.0f}% borrow spike."
        )

    metrics = dict(stress)
    metrics["applicable"] = True
    metrics["min_stress_health_factor"] = float(policy.min_stress_health_factor)

    return PreFlightGateResult(
        gate_number=7,
        gate_name="leverage_loop_liquidation_cascade_stress",
        status=status,
        blocker_codes=uniq_blockers,
        warning_codes=uniq_warnings,
        summary=summary,
        metrics=metrics,
    )


def gate_8_capital_at_risk_and_circuit_breaker(
    spec: FlashloanBundleSpec,
    circuit_state: Optional[CircuitBreakerState] = None,
    policy: VerifierPolicy = DEFAULT_POLICY,
) -> PreFlightGateResult:
    """Gate 8: Global Tx Capital-at-Risk & Revert-Burn Circuit-Breaker Gate."""
    state = circuit_state if circuit_state is not None else (spec.circuit_state or CircuitBreakerState())
    econ = _compute_route_economics(spec, policy)
    blockers: List[str] = []
    warnings: List[str] = []

    if state.halt_flag_active:
        blockers.append("GLOBAL_HALT_KILL_SWITCH_ACTIVE")

    revert_exposure = spec.effective_revert_gas_usd
    single_tx_risk_usd = float(econ["worst_case_gas_usd"] + spec.reorg_exposure_usd + revert_exposure)
    if single_tx_risk_usd > policy.max_single_tx_risk_usd:
        blockers.append("SINGLE_TX_CAPITAL_AT_RISK_EXCEEDED")

    if spec.borrow_amount_usd > policy.max_flashloan_notional_usd:
        blockers.append("FLASHLOAN_NOTIONAL_CAP_EXCEEDED")

    revert_rate = (
        float(state.rolling_reverts) / float(state.rolling_attempts)
        if state.rolling_attempts > 0
        else 0.0
    )
    if state.rolling_attempts >= policy.min_attempts_for_revert_rate:
        if revert_rate > policy.max_rolling_revert_rate:
            blockers.append("ROLLING_REVERT_RATE_CIRCUIT_BREAKER")
        elif revert_rate > policy.warn_rolling_revert_rate:
            warnings.append("ELEVATED_ROLLING_REVERT_RATE")

    if state.consecutive_reverts >= policy.max_consecutive_reverts:
        blockers.append("CONSECUTIVE_REVERTS_CIRCUIT_BREAKER")

    if state.rolling_revert_burn_usd >= policy.max_rolling_revert_burn_usd:
        blockers.append("ROLLING_REVERT_BURN_USD_CAP_EXCEEDED")

    if state.daily_realized_loss_usd >= policy.max_daily_loss_usd:
        blockers.append("DAILY_LOSS_CIRCUIT_BREAKER")

    burn_to_profit_ratio = (
        float(state.rolling_revert_burn_usd / state.rolling_gross_profit_usd)
        if state.rolling_gross_profit_usd > 0.0
        else (1.0 if state.rolling_revert_burn_usd > 0.0 else 0.0)
    )
    if (
        state.rolling_revert_burn_usd > 0.0
        and state.rolling_gross_profit_usd > 0.0
        and burn_to_profit_ratio > policy.max_burn_to_profit_ratio
    ):
        blockers.append("REVERT_BURN_RATIO_EXCEEDED")

    uniq_blockers = _unique_ordered(blockers)
    uniq_warnings = _unique_ordered(warnings)
    if uniq_blockers:
        status = GATE_BLOCK
        summary = (
            f"BLOCKED: capital-at-risk/circuit-breaker tripped ({', '.join(uniq_blockers)}); "
            f"single-tx risk ${single_tx_risk_usd:,.2f}, revert rate {revert_rate * 100:.1f}%, "
            f"rolling burn ${state.rolling_revert_burn_usd:,.2f}."
        )
    elif uniq_warnings:
        status = GATE_WARN
        summary = (
            f"WARN: rolling revert rate {revert_rate * 100:.1f}% is elevated "
            f"(warn > {policy.warn_rolling_revert_rate * 100:.1f}%, halt > {policy.max_rolling_revert_rate * 100:.1f}%)."
        )
    else:
        status = GATE_PASS
        summary = (
            f"PASS: single-tx risk ${single_tx_risk_usd:,.2f} <= ${policy.max_single_tx_risk_usd:,.2f}, "
            f"notional ${spec.borrow_amount_usd:,.2f} <= ${policy.max_flashloan_notional_usd:,.2f}, "
            f"revert rate {revert_rate * 100:.1f}%, HALT=False."
        )

    return PreFlightGateResult(
        gate_number=8,
        gate_name="capital_at_risk_and_revert_circuit_breaker",
        status=status,
        blocker_codes=uniq_blockers,
        warning_codes=uniq_warnings,
        summary=summary,
        metrics={
            "single_tx_capital_at_risk_usd": single_tx_risk_usd,
            "max_single_tx_risk_usd": float(policy.max_single_tx_risk_usd),
            "borrow_amount_usd": float(spec.borrow_amount_usd),
            "max_flashloan_notional_usd": float(policy.max_flashloan_notional_usd),
            "reorg_exposure_usd": float(spec.reorg_exposure_usd),
            "effective_revert_gas_usd": float(revert_exposure),
            "rolling_attempts": int(state.rolling_attempts),
            "rolling_reverts": int(state.rolling_reverts),
            "rolling_revert_rate": float(revert_rate),
            "consecutive_reverts": int(state.consecutive_reverts),
            "rolling_revert_burn_usd": float(state.rolling_revert_burn_usd),
            "daily_realized_loss_usd": float(state.daily_realized_loss_usd),
            "burn_to_profit_ratio": float(burn_to_profit_ratio),
            "halt_flag_active": bool(state.halt_flag_active),
        },
    )


# ---------------------------------------------------------------------------
# Unified 8-Gate Pre-Flight Verifier Orchestrator
# ---------------------------------------------------------------------------


def _build_worst_case_loss_table(
    spec: FlashloanBundleSpec,
    g1: PreFlightGateResult,
    g4: PreFlightGateResult,
    g5: PreFlightGateResult,
    g7: PreFlightGateResult,
) -> Tuple[Tuple[Dict[str, Any], ...], float]:
    """Assemble deterministic worst-case scenario loss table across all risk dimensions."""
    expected_net = float(g4.metrics["expected_net_profit_usd"])
    normal_loss = max(0.0, -expected_net)
    victim_sandwich_loss = float(g1.metrics["victim_max_loss_usd"])
    attacker_sandwich_usd = float(g1.metrics["sandwich_extractable_usd"])
    revert_loss = float(spec.effective_revert_gas_usd)
    reorg_loss = float(spec.reorg_exposure_usd)
    leverage_loss = float(g7.metrics.get("stress_equity_loss_usd", 0.0))

    rows: List[Dict[str, Any]] = [
        {
            "scenario": "normal_execution_1x_gas",
            "expected_pnl_usd": expected_net,
            "worst_case_loss_usd": normal_loss,
            "notes": "Baseline 1x gas/blob execution after flashloan fee, DEX fees, and builder tip.",
        },
        {
            "scenario": "adversarial_sandwich_attack",
            "expected_pnl_usd": expected_net - victim_sandwich_loss,
            "worst_case_loss_usd": max(victim_sandwich_loss, attacker_sandwich_usd),
            "notes": (
                f"Max attacker extractable profit ${attacker_sandwich_usd:,.2f}; "
                f"max victim output slippage loss ${victim_sandwich_loss:,.2f}."
            ),
        },
    ]

    for sc in g5.metrics["stress_scenarios"]:
        mult = sc["multiplier"]
        label = f"gas_blob_surge_{int(mult)}x" if float(mult).is_integer() else f"gas_blob_surge_{mult:g}x"
        rows.append(
            {
                "scenario": label,
                "expected_pnl_usd": float(sc["net_profit_usd"]),
                "worst_case_loss_usd": float(sc["worst_case_loss_usd"]),
                "notes": (
                    "Safe $0-loss private revert."
                    if sc["reverts_safely_at_zero_loss"]
                    else (
                        "Remains net-positive under gas/blob surge."
                        if sc["remains_net_positive"]
                        else "Unprotected negative-EV gas/blob burn."
                    )
                ),
            }
        )

    rows.extend(
        [
            {
                "scenario": "transaction_revert",
                "expected_pnl_usd": -revert_loss,
                "worst_case_loss_usd": revert_loss,
                "notes": (
                    "Private revert-protected bundle drops off-chain at $0 principal and $0 gas loss."
                    if revert_loss == 0.0
                    else "Unprotected revert burns on-chain gas (zero principal loss)."
                ),
            },
            {
                "scenario": "chain_reorg_unwind",
                "expected_pnl_usd": -reorg_loss,
                "worst_case_loss_usd": reorg_loss,
                "notes": (
                    "Pure single-chain atomic flashloan has $0 reorg principal exposure."
                    if reorg_loss == 0.0
                    else "Cross-domain/semi-atomic leg reorg unwind exposure."
                ),
            },
            {
                "scenario": "leverage_cascade_minus30_plus300",
                "expected_pnl_usd": -leverage_loss,
                "worst_case_loss_usd": leverage_loss,
                "notes": (
                    f"Stressed HF={g7.metrics['stressed_health_factor']:.3f} after -30% crash & +300% rate spike."
                    if g7.metrics.get("applicable") and "stressed_health_factor" in g7.metrics
                    else "Not applicable (stateless zero-leverage atomic route)."
                ),
            },
        ]
    )

    losses = np.asarray([row["worst_case_loss_usd"] for row in rows], dtype=np.float64)
    max_loss = float(np.max(losses)) if losses.size > 0 else 0.0
    return tuple(_sanitize_json_value(r) for r in rows), max_loss


def _build_executive_diagnosis(
    spec: FlashloanBundleSpec,
    verdict: str,
    gates: Sequence[PreFlightGateResult],
    blocker_codes: Sequence[str],
    warning_codes: Sequence[str],
    expected_net_profit_usd: float,
    sandwich_extractable_usd: float,
    max_worst_case_loss_usd: float,
) -> str:
    """Produce a concise plain-English institutional diagnosis."""
    blocked_gates = [g for g in gates if g.status == GATE_BLOCK]
    warned_gates = [g for g in gates if g.status == GATE_WARN]

    if verdict == VERDICT_APPROVED:
        return (
            f"[{VERDICT_APPROVED}] Bundle '{spec.bundle_id}' ({spec.chain}/{spec.route_type}, "
            f"provider={spec.flashloan_provider}, borrow=${spec.borrow_amount_usd:,.2f}) passed all 8 "
            f"adversarial pre-flight gates in {VERIFIER_MODE} mode. Expected 1x net profit is "
            f"${expected_net_profit_usd:,.2f}, attacker sandwich extraction is $0.00, and worst-case "
            f"modeled loss is ${max_worst_case_loss_usd:,.2f}. Eligible for offline private fork simulation only."
        )

    if verdict == VERDICT_WARN:
        warn_names = ", ".join(f"G{g.gate_number}:{g.gate_name}" for g in warned_gates)
        return (
            f"[{VERDICT_WARN}] Bundle '{spec.bundle_id}' ({spec.chain}/{spec.route_type}) cleared all "
            f"hard blockers (expected 1x net profit ${expected_net_profit_usd:,.2f}, sandwich profit "
            f"${sandwich_extractable_usd:,.2f}), but triggered review warnings on [{warn_names}] "
            f"({', '.join(warning_codes)}). Manual quant review required before private simulation."
        )

    block_names = ", ".join(f"G{g.gate_number}:{g.gate_name}" for g in blocked_gates)
    return (
        f"[{VERDICT_BLOCKED}] Bundle '{spec.bundle_id}' ({spec.chain}/{spec.route_type}) failed "
        f"{len(blocked_gates)} of 8 hard pre-flight gate(s) [{block_names}] with blocker(s): "
        f"{', '.join(blocker_codes)}. Expected 1x net profit=${expected_net_profit_usd:,.2f}, "
        f"sandwich_extractable=${sandwich_extractable_usd:,.2f}, max_worst_case_loss="
        f"${max_worst_case_loss_usd:,.2f}. Do NOT advance to simulation or execution until remediated."
    )


def verify_flashloan_bundle_preflight(
    spec: FlashloanBundleSpec,
    *,
    circuit_state: Optional[CircuitBreakerState] = None,
    policy: VerifierPolicy = DEFAULT_POLICY,
) -> PreFlightVerdict:
    """Run all 8 institutional adversarial pre-flight safety gates on `spec`.

    Pure offline deterministic function (`mode="DRY_RUN_VERIFIER_ONLY"`).
    Returns `PreFlightVerdict` with verdict in:
      - `APPROVED_FOR_PRIVATE_SIM` (all 8 gates PASS)
      - `WARN_REVIEW` (zero BLOCK gates, >= 1 WARN gate)
      - `BLOCKED_UNSAFE` (>= 1 BLOCK gate)
    """
    g1 = gate_1_sandwich_and_slippage(spec, policy=policy)
    g2 = gate_2_execution_channel(spec, policy=policy)
    g3 = gate_3_token_and_callback_security(spec, policy=policy)
    g4 = gate_4_profit_conservation(spec, policy=policy)
    g5 = gate_5_gas_and_blob_stress(spec, policy=policy)
    g6 = gate_6_oracle_freshness_and_twap(spec, policy=policy)
    g7 = gate_7_leverage_cascade_stress(spec, policy=policy)
    g8 = gate_8_capital_at_risk_and_circuit_breaker(spec, circuit_state=circuit_state, policy=policy)

    gates: Tuple[PreFlightGateResult, ...] = (g1, g2, g3, g4, g5, g6, g7, g8)

    all_blockers: List[str] = []
    all_warnings: List[str] = []
    for gate in gates:
        all_blockers.extend(gate.blocker_codes)
        all_warnings.extend(gate.warning_codes)

    blocker_codes = _unique_ordered(all_blockers)
    warning_codes = _unique_ordered(all_warnings)

    if any(g.status == GATE_BLOCK for g in gates):
        verdict_code = VERDICT_BLOCKED
    elif any(g.status == GATE_WARN for g in gates):
        verdict_code = VERDICT_WARN
    else:
        verdict_code = VERDICT_APPROVED

    expected_net_profit_usd = float(g4.metrics["expected_net_profit_usd"])
    sandwich_extractable_usd = float(g1.metrics["sandwich_extractable_usd"])
    loss_table, max_loss_usd = _build_worst_case_loss_table(spec, g1, g4, g5, g7)

    diagnosis = _build_executive_diagnosis(
        spec=spec,
        verdict=verdict_code,
        gates=gates,
        blocker_codes=blocker_codes,
        warning_codes=warning_codes,
        expected_net_profit_usd=expected_net_profit_usd,
        sandwich_extractable_usd=sandwich_extractable_usd,
        max_worst_case_loss_usd=max_loss_usd,
    )

    return PreFlightVerdict(
        bundle_id=spec.bundle_id,
        chain=spec.chain,
        route_type=spec.route_type,
        verdict=verdict_code,
        approved_for_private_sim=(verdict_code == VERDICT_APPROVED),
        gates=gates,
        blocker_codes=blocker_codes,
        warning_codes=warning_codes,
        worst_case_loss_table=loss_table,
        max_worst_case_loss_usd=max_loss_usd,
        expected_net_profit_usd=expected_net_profit_usd,
        sandwich_extractable_usd=sandwich_extractable_usd,
        executive_diagnosis=diagnosis,
        mode=VERIFIER_MODE,
    )


# ---------------------------------------------------------------------------
# Wave 27 / 29-A Opt-In Unsigned Solana Tx & Shadow-Only Invariant Verifier
# ---------------------------------------------------------------------------

SOLANA_MAX_COMPUTE_UNITS: int = 1_400_000
SOLANA_MAX_TX_BYTES: int = 1_232
SOLANA_MAX_BASE64_TX_CHARS: int = 1_644
SOLANA_REQUIRED_SIGNERS: int = 1
SOLANA_MAINNET_GENESIS_HASH: str = "5eykt4UsFv8P8NJdTREpY1vzqKqZKvdpKuc147dw2N9d"

DRIFT_PROGRAM_ID: str = "dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH"
BLOCKED_DRIFT_IDENTIFIERS: FrozenSet[str] = frozenset(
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
KAMINO_U64_MAX: int = (1 << 64) - 1
_KAMINO_PROVIDER_NAMES: FrozenSet[str] = frozenset(
    {"kamino", "klend", "solana_kamino", "solana_kamino_reserve_fee", "kamino_lend"}
)

VERDICT_UNSIGNED_APPROVED = "UNSIGNED_SHADOW_APPROVED"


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


def is_drift_reference(value: Any) -> bool:
    """Return True if ``value`` references blocked Drift protocol, tags, or program ID."""
    if value is None:
        return False
    if isinstance(value, (bytes, bytearray)):
        text = bytes(value).decode("latin-1", errors="ignore")
    elif isinstance(value, str):
        text = value
    else:
        return False
    norm = text.strip().lower()
    if not norm:
        return False
    if norm in BLOCKED_DRIFT_IDENTIFIERS or DRIFT_PROGRAM_ID.lower() in norm:
        return True
    tokens = _w29_tokenize_alnum(norm)
    return any(tok in ("drift", "driftv2", "driftprotocol") for tok in tokens)


def _require_strict_int_v29(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be a strict int (not bool/float/NaN), got {value!r}")
    return value


@dataclass(frozen=True)
class UnsignedTxInstruction:
    """Normalized instruction metadata for offline unsigned Solana tx verification."""

    program_id: str
    accounts: Tuple[str, ...] = ()
    label: str = ""
    data_len_bytes: int = 0

    def __post_init__(self) -> None:
        if not isinstance(self.program_id, str) or not self.program_id.strip():
            raise ValueError("UnsignedTxInstruction.program_id must be a non-empty string")
        _require_strict_int_v29(self.data_len_bytes, "data_len_bytes")
        if self.data_len_bytes < 0:
            raise ValueError(f"data_len_bytes must be >= 0, got {self.data_len_bytes}")


@dataclass(frozen=True)
class UnsignedTxInvariantSpec:
    """Pre-execution unsigned Solana transaction & shadow-only safety invariant inputs."""

    tx_id: str
    compute_units: int
    serialized_size_bytes: int
    num_required_signatures: int = SOLANA_REQUIRED_SIGNERS
    signatures_all_zero: bool = True
    genesis_hash: str = SOLANA_MAINNET_GENESIS_HASH
    instructions: Tuple[UnsignedTxInstruction, ...] = ()
    static_account_keys: Tuple[str, ...] = ()
    address_lookup_tables: Mapping[str, Sequence[str]] = field(default_factory=dict)
    raw_tx_base64: Optional[str] = None
    env_flags: Mapping[str, Any] = field(default_factory=dict)
    require_explicit_disarmed_flag: bool = False
    flash_lender: str = ""
    flash_fee_bp: Optional[int] = None
    flash_loan_fee_sf: Optional[int] = None
    expected_net_profit_lamports: int = 0
    min_profit_lamports: int = 0

    def __post_init__(self) -> None:
        if not isinstance(self.tx_id, str) or not self.tx_id.strip():
            raise ValueError("UnsignedTxInvariantSpec.tx_id must be a non-empty string")
        _require_strict_int_v29(self.compute_units, "compute_units")
        _require_strict_int_v29(self.serialized_size_bytes, "serialized_size_bytes")
        _require_strict_int_v29(self.num_required_signatures, "num_required_signatures")
        if not isinstance(self.signatures_all_zero, bool):
            raise ValueError("signatures_all_zero must be a bool")
        if not isinstance(self.genesis_hash, str):
            raise ValueError("genesis_hash must be a str")
        if not isinstance(self.require_explicit_disarmed_flag, bool):
            raise ValueError("require_explicit_disarmed_flag must be a bool")
        if self.flash_fee_bp is not None:
            _require_strict_int_v29(self.flash_fee_bp, "flash_fee_bp")
        if self.flash_loan_fee_sf is not None:
            _require_strict_int_v29(self.flash_loan_fee_sf, "flash_loan_fee_sf")
        _require_strict_int_v29(self.expected_net_profit_lamports, "expected_net_profit_lamports")
        _require_strict_int_v29(self.min_profit_lamports, "min_profit_lamports")


@dataclass(frozen=True)
class UnsignedTxInvariantReport:
    """Deterministic fail-closed verdict from Wave 29 unsigned-tx pre-execution verifier."""

    tx_id: str
    passed: bool
    verdict: str
    blocker_codes: Tuple[str, ...]
    checked_invariants: Dict[str, bool]
    drift_hits: Tuple[str, ...]
    live_armed_violations: Tuple[str, ...]
    compute_units: int
    serialized_size_bytes: int
    num_required_signatures: int
    genesis_hash_matched: bool
    signatures_created: int = 0
    broadcasts_attempted: int = 0
    execution_mode: str = EXECUTION_MODE
    live_order_capable: bool = LIVE_ORDER_CAPABLE

    def to_dict(self) -> Dict[str, Any]:
        return _sanitize_json_value(
            {
                "tx_id": self.tx_id,
                "passed": bool(self.passed),
                "verdict": self.verdict,
                "blocker_codes": list(self.blocker_codes),
                "checked_invariants": dict(self.checked_invariants),
                "drift_hits": list(self.drift_hits),
                "live_armed_violations": list(self.live_armed_violations),
                "compute_units": int(self.compute_units),
                "serialized_size_bytes": int(self.serialized_size_bytes),
                "num_required_signatures": int(self.num_required_signatures),
                "genesis_hash_matched": bool(self.genesis_hash_matched),
                "signatures_created": int(self.signatures_created),
                "broadcasts_attempted": int(self.broadcasts_attempted),
                "execution_mode": self.execution_mode,
                "live_order_capable": bool(self.live_order_capable),
            }
        )

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), allow_nan=False, indent=2, sort_keys=True)


def verify_unsigned_tx_invariants(spec: UnsignedTxInvariantSpec) -> UnsignedTxInvariantReport:
    """Enforce Wave 27/29 fail-closed pre-execution unsigned Solana tx & shadow-only invariants.

    Hard invariants checked (all collected; any violation sets ``passed=False``, ``BLOCKED_UNSAFE``):
      1. ``1 <= compute_units <= 1_400_000`` (Solana tx compute budget cap).
      2. ``1 <= serialized_size_bytes <= 1232`` (Solana packet MTU) and optional base64 ``<= 1644``.
      3. ``num_required_signatures == 1`` and ``signatures_all_zero is True`` (strictly unsigned).
      4. Drift (`dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH`, `"drift"`, `"drift_v2"`) completely
         absent from tx metadata, every instruction program/label/account, every static account key,
         every Address Lookup Table (ALT) key and entry, and optional raw tx payload.
      5. ``genesis_hash == SOLANA_MAINNET_GENESIS_HASH`` (strict mainnet genesis pinning).
      6. Shadow-only assertion: every ``*_LIVE_ARMED`` flag in ``env_flags`` MUST strictly equal ``"0"``.
      7. Kamino 0-bp refusal & ``u64::MAX`` disabled-reserve guard when ``flash_lender`` is Kamino,
         plus exact lamport profit floor ``expected_net_profit_lamports >= min_profit_lamports``.
    """
    if not isinstance(spec, UnsignedTxInvariantSpec):
        raise TypeError(f"spec must be UnsignedTxInvariantSpec, got {type(spec).__name__}")

    blockers: List[str] = []
    drift_hits: List[str] = []
    live_armed_violations: List[str] = []

    # 1. Compute units invariant: 1 <= CU <= 1_400_000
    cu_ok = 1 <= spec.compute_units <= SOLANA_MAX_COMPUTE_UNITS
    if spec.compute_units < 1:
        blockers.append("CU_NON_POSITIVE")
    elif spec.compute_units > SOLANA_MAX_COMPUTE_UNITS:
        blockers.append("CU_LIMIT_EXCEEDED")

    # 2. Packet MTU serialized size invariant: 1 <= size <= 1232 (and base64 <= 1644)
    size_ok = 1 <= spec.serialized_size_bytes <= SOLANA_MAX_TX_BYTES
    if spec.serialized_size_bytes < 1:
        blockers.append("TX_SIZE_NON_POSITIVE")
    elif spec.serialized_size_bytes > SOLANA_MAX_TX_BYTES:
        blockers.append("TX_SIZE_EXCEEDED")
    if spec.raw_tx_base64 is not None:
        if not isinstance(spec.raw_tx_base64, str):
            size_ok = False
            blockers.append("INVALID_RAW_TX_BASE64")
        elif len(spec.raw_tx_base64) > SOLANA_MAX_BASE64_TX_CHARS:
            size_ok = False
            blockers.append("BASE64_TX_TOO_LARGE")

    # 3. Single unsigned signer invariant
    signers_ok = (spec.num_required_signatures == SOLANA_REQUIRED_SIGNERS) and spec.signatures_all_zero
    if spec.num_required_signatures != SOLANA_REQUIRED_SIGNERS:
        blockers.append("INVALID_SIGNER_COUNT")
    if not spec.signatures_all_zero:
        blockers.append("SIGNED_TX_FORBIDDEN")

    # 4. Drift absence across tx_id, lender, instructions, static keys, ALTs, and raw payload
    if is_drift_reference(spec.tx_id):
        drift_hits.append(f"tx_id:{spec.tx_id}")
    if is_drift_reference(spec.flash_lender):
        drift_hits.append(f"flash_lender:{spec.flash_lender}")
    for ix_idx, ix in enumerate(spec.instructions):
        if not isinstance(ix, UnsignedTxInstruction):
            raise TypeError(f"instructions[{ix_idx}] must be UnsignedTxInstruction")
        if is_drift_reference(ix.program_id):
            drift_hits.append(f"ix[{ix_idx}].program_id:{ix.program_id}")
        if is_drift_reference(ix.label):
            drift_hits.append(f"ix[{ix_idx}].label:{ix.label}")
        for acc_idx, acc in enumerate(ix.accounts):
            if is_drift_reference(acc):
                drift_hits.append(f"ix[{ix_idx}].accounts[{acc_idx}]:{acc}")
    for k_idx, skey in enumerate(spec.static_account_keys):
        if is_drift_reference(skey):
            drift_hits.append(f"static_account_keys[{k_idx}]:{skey}")
    for alt_addr, entries in sorted(spec.address_lookup_tables.items(), key=lambda kv: str(kv[0])):
        if is_drift_reference(alt_addr):
            drift_hits.append(f"alt_table:{alt_addr}")
        if isinstance(entries, str):
            if is_drift_reference(entries):
                drift_hits.append(f"alt[{alt_addr}]:{entries}")
        else:
            for e_idx, entry in enumerate(entries):
                if is_drift_reference(entry):
                    drift_hits.append(f"alt[{alt_addr}][{e_idx}]:{entry}")
    if spec.raw_tx_base64 is not None and is_drift_reference(spec.raw_tx_base64):
        drift_hits.append("raw_tx_base64:DRIFT_MATCH")

    drift_absent_ok = len(drift_hits) == 0
    if not drift_absent_ok:
        blockers.append("DRIFT_PROTOCOL_FORBIDDEN")

    # 5. Mainnet genesis pinning
    genesis_ok = spec.genesis_hash == SOLANA_MAINNET_GENESIS_HASH
    if not genesis_ok:
        blockers.append("MAINNET_GENESIS_MISMATCH")

    # 6. Shadow-only *_LIVE_ARMED=0 enforcement
    live_armed_keys_seen = 0
    for env_k, env_v in sorted(spec.env_flags.items(), key=lambda kv: str(kv[0])):
        k_up = str(env_k).strip().upper()
        if k_up.endswith("_LIVE_ARMED") or k_up == "LIVE_ARMED":
            live_armed_keys_seen += 1
            if not (isinstance(env_v, str) and env_v == "0"):
                live_armed_violations.append(f"{env_k}={env_v!r}")
    if spec.require_explicit_disarmed_flag and live_armed_keys_seen == 0:
        live_armed_violations.append("MISSING_EXPLICIT_LIVE_ARMED_ZERO_FLAG")
    shadow_disarmed_ok = len(live_armed_violations) == 0
    if not shadow_disarmed_ok:
        blockers.append("LIVE_ARM_FORBIDDEN")

    # 7. Kamino 0-bp / u64::MAX guard + lamport profit floor
    lender_ok = True
    lender_norm = spec.flash_lender.strip().lower()
    if lender_norm in _KAMINO_PROVIDER_NAMES:
        if spec.flash_loan_fee_sf == KAMINO_U64_MAX:
            lender_ok = False
            blockers.append("KAMINO_FLASH_LOANS_DISABLED")
        elif spec.flash_loan_fee_sf == 0 or (spec.flash_loan_fee_sf is None and spec.flash_fee_bp == 0):
            lender_ok = False
            blockers.append("KAMINO_ZERO_BP_REFUSED")

    profit_ok = spec.expected_net_profit_lamports >= spec.min_profit_lamports
    if not profit_ok:
        blockers.append("PROFIT_BELOW_MIN_LAMPORTS")

    uniq_blockers = _unique_ordered(blockers)
    passed = len(uniq_blockers) == 0
    return UnsignedTxInvariantReport(
        tx_id=spec.tx_id,
        passed=passed,
        verdict=VERDICT_UNSIGNED_APPROVED if passed else VERDICT_BLOCKED,
        blocker_codes=uniq_blockers,
        checked_invariants={
            "compute_units_within_limit": cu_ok,
            "tx_size_within_mtu": size_ok,
            "single_unsigned_signer": signers_ok,
            "drift_absent_in_ix_and_alts": drift_absent_ok,
            "mainnet_genesis_pinned": genesis_ok,
            "shadow_only_live_armed_zero": shadow_disarmed_ok,
            "flash_lender_fee_safe": lender_ok,
            "lamport_profit_floor": profit_ok,
        },
        drift_hits=tuple(drift_hits),
        live_armed_violations=tuple(live_armed_violations),
        compute_units=spec.compute_units,
        serialized_size_bytes=spec.serialized_size_bytes,
        num_required_signatures=spec.num_required_signatures,
        genesis_hash_matched=genesis_ok,
        signatures_created=0,
        broadcasts_attempted=0,
    )
