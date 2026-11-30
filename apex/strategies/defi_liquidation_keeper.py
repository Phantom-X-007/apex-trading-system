"""Deterministic DeFi Liquidation Keeper, OEV & Zero-Capital Flashloan Engine.

Pure offline mathematical & causal replay simulator: Python stdlib + numpy only.
Zero network calls, zero filesystem I/O, zero transaction signing or key material.
All exported dicts are strictly JSON-safe (no NaN or Infinity values).

Adheres strictly to docs/GROUND_TRUTH.md sections 0 and 6 (math spec first,
pure deterministic functions, causal timestamp discipline, execution realism).
Full formal specification: docs/pending/STRAT_DEFI_LIQUIDATION_OEV.md.

Mathematical Specification (Summary)
------------------------------------
1. Health Factor (multi-collateral, multi-debt):
       V_C     = sum_i (collateral_i * px_ora_i)
       V_C_LT  = sum_i (collateral_i * px_ora_i * LT_i)
       V_D     = sum_j (debt_j * px_ora_j)
       HF      = +inf if V_D == 0 else V_C_LT / V_D
       is_liquidatable = (V_D > 0) and (HF < 1.0)
       distance_to_liquidation_pct = 100.0 if V_D == 0 else (
           -100.0 if HF == 0 else (1.0 - 1.0 / HF) * 100.0
       )

2. Close-Factor Rules:
       CF = 0.0                if HF >= 1.0
       CF = close_factor_deep  if HF < deep_hf_threshold or V_D <= dust_debt_usd
       CF = close_factor_std   otherwise (e.g. 0.50 when 0.95 <= HF < 1.0)

3. Zero-Capital Atomic Flashloan Sizing & Pricing:
   - Feasible repay interval R in (0, R_max], where:
         R_cf  = CF * target_debt_usd
         R_col = target_collateral_usd / (1 + gross_bonus)
         R_max = min(R_cf, R_col)
   - Seized collateral at oracle price:
         seized_units      = R * (1 + net_bonus) / px_ora_col
         seized_market_usd = seized_units * px_mkt_col
   - Finite-depth DEX slippage fraction s = dex_slippage_fn(seized_market_usd) in [0, 1]:
         swap_proceeds_usd = seized_market_usd * (1 - s)
         repay_mkt_usd     = (R / px_ora_debt) * px_mkt_debt
         flashloan_fee_usd = repay_mkt_usd * (flashloan_fee_bp / 10_000)
         Pi_gross(R)       = swap_proceeds_usd - repay_mkt_usd - flashloan_fee_usd
   - Optimal repay size R* maximizes Pi_gross(R) over (0, R_max].
   - Bad-debt refusal (zero loss): refused as BAD_DEBT_REFUSED if position is
     underwater (total collateral < total debt under oracle or market prices) OR
     if Pi_gross(R*) <= 0 (seized collateral after slippage cannot cover debt + fee).
   - Builder auction & gas:
         S_pre = Pi_gross(R*) - gas_usd
         if S_pre <= 0: GAS_UNPROFITABLE
         tip   = tip_share * S_pre
         net   = S_pre - tip
         if net <= min_profit_usd: GAS_UNPROFITABLE else PROFITABLE_ATOMIC

4. Causal OEV Trigger (no future information):
   Flags a position at time t when:
       HF(ref_prices_t) < 1.0  AND  max_a |ref_a - ora_a| / ora_a >= deviation_threshold_bp / 10_000.

5. Public Mempool vs Private Bundle (Flashbots/Jito) Expected PnL:
       E[Pi_public]  = w_pub  * net_profit_usd - (1 - w_pub) * revert_gas_usd
       E[Pi_private] = w_priv * net_profit_usd   (zero revert gas burn on dropped bundle)
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np

PAPER_SHADOW_ONLY: bool = True
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
LIVE_ORDER_CAPABLE: bool = False
live_order_capable: bool = False
WAVE33_INFRA_UPGRADED: bool = True

BP_DIVISOR = 10_000.0
_GOLDEN_INV = (math.sqrt(5.0) - 1.0) / 2.0

STATUS_PROFITABLE_ATOMIC = "PROFITABLE_ATOMIC"
STATUS_BAD_DEBT_REFUSED = "BAD_DEBT_REFUSED"
STATUS_GAS_UNPROFITABLE = "GAS_UNPROFITABLE"
STATUS_HEALTHY_SKIP = "HEALTHY_SKIP"

FLASHLOAN_FEE_BP_CATALOG: Dict[str, float] = {
    "balancer_v3": 0.0,
    "morpho_blue": 0.0,
    "uniswap_v4": 0.0,
    "kamino_sol": 0.0,
    "marginfi_sol": 0.0,
    "aave_v3": 5.0,
}


def _json_safe_float(val: float) -> Optional[float]:
    """Convert non-finite floats (inf/-inf/nan) to None for strict JSON safety."""
    if not math.isfinite(val):
        return None
    return float(val)


@dataclass(frozen=True)
class ProtocolProfile:
    """Parameter profile for a DeFi lending protocol's liquidation mechanics.

    Note: Baseline institutional research parameters. On-chain governance values
    (per-asset liquidation bonus, thresholds, dust caps) must be queried dynamically
    before any future live shadow/production use.
    """

    name: str
    display_name: str
    chain: str
    liquidation_bonus_bp: float
    close_factor_std: float
    close_factor_deep: float
    deep_hf_threshold: float
    flashloan_fee_bp: float
    avg_gas_usd: float
    private_bundle_supported: bool
    dust_debt_usd: float = 50.0
    default_tip_share: float = 0.75
    oracle_deviation_bp: float = 50.0
    oracle_heartbeat_s: float = 3600.0
    notes: str = ""

    def __post_init__(self) -> None:
        if not math.isfinite(self.liquidation_bonus_bp) or self.liquidation_bonus_bp < 0.0:
            raise ValueError(f"liquidation_bonus_bp must be finite and >= 0, got {self.liquidation_bonus_bp}")
        if not math.isfinite(self.close_factor_std) or not (0.0 < self.close_factor_std <= 1.0):
            raise ValueError(f"close_factor_std must be in (0, 1], got {self.close_factor_std}")
        if not math.isfinite(self.close_factor_deep) or not (0.0 < self.close_factor_deep <= 1.0):
            raise ValueError(f"close_factor_deep must be in (0, 1], got {self.close_factor_deep}")
        if self.close_factor_deep < self.close_factor_std:
            raise ValueError("close_factor_deep must be >= close_factor_std")
        if not math.isfinite(self.deep_hf_threshold) or not (0.0 < self.deep_hf_threshold <= 1.0):
            raise ValueError(f"deep_hf_threshold must be in (0, 1], got {self.deep_hf_threshold}")
        if not math.isfinite(self.flashloan_fee_bp) or self.flashloan_fee_bp < 0.0:
            raise ValueError(f"flashloan_fee_bp must be finite and >= 0, got {self.flashloan_fee_bp}")
        if not math.isfinite(self.avg_gas_usd) or self.avg_gas_usd < 0.0:
            raise ValueError(f"avg_gas_usd must be finite and >= 0, got {self.avg_gas_usd}")
        if not math.isfinite(self.dust_debt_usd) or self.dust_debt_usd < 0.0:
            raise ValueError(f"dust_debt_usd must be finite and >= 0, got {self.dust_debt_usd}")
        if not math.isfinite(self.default_tip_share) or not (0.0 <= self.default_tip_share <= 1.0):
            raise ValueError(f"default_tip_share must be in [0, 1], got {self.default_tip_share}")
        if not math.isfinite(self.oracle_deviation_bp) or self.oracle_deviation_bp < 0.0:
            raise ValueError(f"oracle_deviation_bp must be finite and >= 0, got {self.oracle_deviation_bp}")
        if not math.isfinite(self.oracle_heartbeat_s) or self.oracle_heartbeat_s <= 0.0:
            raise ValueError(f"oracle_heartbeat_s must be finite and > 0, got {self.oracle_heartbeat_s}")

    @property
    def liquidation_bonus_rate(self) -> float:
        return self.liquidation_bonus_bp / BP_DIVISOR

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "display_name": self.display_name,
            "chain": self.chain,
            "liquidation_bonus_bp": float(self.liquidation_bonus_bp),
            "close_factor_std": float(self.close_factor_std),
            "close_factor_deep": float(self.close_factor_deep),
            "deep_hf_threshold": float(self.deep_hf_threshold),
            "flashloan_fee_bp": float(self.flashloan_fee_bp),
            "avg_gas_usd": float(self.avg_gas_usd),
            "private_bundle_supported": bool(self.private_bundle_supported),
            "dust_debt_usd": float(self.dust_debt_usd),
            "default_tip_share": float(self.default_tip_share),
            "oracle_deviation_bp": float(self.oracle_deviation_bp),
            "oracle_heartbeat_s": float(self.oracle_heartbeat_s),
            "notes": self.notes,
        }


PROTOCOL_PROFILES: Dict[str, ProtocolProfile] = {
    "aave_v3_arb": ProtocolProfile(
        name="aave_v3_arb",
        display_name="Aave V3 (Arbitrum)",
        chain="arbitrum",
        liquidation_bonus_bp=500.0,
        close_factor_std=0.50,
        close_factor_deep=1.00,
        deep_hf_threshold=0.95,
        flashloan_fee_bp=5.0,
        avg_gas_usd=0.25,
        private_bundle_supported=False,
        dust_debt_usd=50.0,
        default_tip_share=0.20,
        oracle_deviation_bp=50.0,
        oracle_heartbeat_s=3600.0,
        notes=(
            "Aave V3 Arbitrum baseline (5% blue-chip bonus; 4-10% across assets). "
            "Native flashLoanSimple charges 5 bp; override with 0 bp when sourcing "
            "from Balancer V3 / Uniswap V4."
        ),
    ),
    "morpho_blue_base": ProtocolProfile(
        name="morpho_blue_base",
        display_name="Morpho Blue (Base)",
        chain="base",
        liquidation_bonus_bp=450.0,
        close_factor_std=1.00,
        close_factor_deep=1.00,
        deep_hf_threshold=0.95,
        flashloan_fee_bp=0.0,
        avg_gas_usd=0.08,
        private_bundle_supported=True,
        dust_debt_usd=0.0,
        default_tip_share=0.35,
        oracle_deviation_bp=50.0,
        oracle_heartbeat_s=3600.0,
        notes=(
            "Morpho Blue Base isolated markets: 100% close factor immediately below HF 1.0, "
            "0 bp native singleton flashLoan, ~438-450 bp LIF at 86% LLTV."
        ),
    ),
    "compound_v3_eth": ProtocolProfile(
        name="compound_v3_eth",
        display_name="Compound V3 Comet (Ethereum L1)",
        chain="ethereum",
        liquidation_bonus_bp=600.0,
        close_factor_std=1.00,
        close_factor_deep=1.00,
        deep_hf_threshold=0.95,
        flashloan_fee_bp=0.0,
        avg_gas_usd=18.0,
        private_bundle_supported=True,
        dust_debt_usd=0.0,
        default_tip_share=0.85,
        oracle_deviation_bp=50.0,
        oracle_heartbeat_s=3600.0,
        notes=(
            "Compound V3 Ethereum Comet absorb/buyCollateral baseline (6% discount). "
            "High L1 gas and competitive PBS builder tip share (~85%); zero-fee "
            "flash liquidity available via Balancer V3 / Morpho / Uniswap V4."
        ),
    ),
    "kamino_sol": ProtocolProfile(
        name="kamino_sol",
        display_name="Kamino Lend (Solana)",
        chain="solana",
        liquidation_bonus_bp=600.0,
        close_factor_std=0.50,
        close_factor_deep=1.00,
        deep_hf_threshold=0.95,
        flashloan_fee_bp=0.0,
        avg_gas_usd=0.02,
        private_bundle_supported=True,
        dust_debt_usd=50.0,
        default_tip_share=0.60,
        oracle_deviation_bp=50.0,
        oracle_heartbeat_s=60.0,
        notes=(
            "Kamino Lend Solana baseline (5-10% bonus, 0 bp native flash borrow, "
            "Jito private atomic bundles with zero revert burn)."
        ),
    ),
    "hyperlend_hyperevm": ProtocolProfile(
        name="hyperlend_hyperevm",
        display_name="HyperLend / Felix (HyperEVM)",
        chain="hyperevm",
        liquidation_bonus_bp=650.0,
        close_factor_std=0.50,
        close_factor_deep=1.00,
        deep_hf_threshold=0.95,
        flashloan_fee_bp=5.0,
        avg_gas_usd=0.08,
        private_bundle_supported=False,
        dust_debt_usd=50.0,
        default_tip_share=0.15,
        oracle_deviation_bp=50.0,
        oracle_heartbeat_s=60.0,
        notes=(
            "HyperLend (Aave V3 fork) / Felix on HyperEVM: low gas, low builder "
            "extraction, deep HyperCore perp/spot liquidity routing."
        ),
    ),
}


def get_protocol_profile(protocol: str | ProtocolProfile) -> ProtocolProfile:
    """Resolve a protocol key or ProtocolProfile instance."""
    if isinstance(protocol, ProtocolProfile):
        return protocol
    key = str(protocol).strip().lower()
    if key not in PROTOCOL_PROFILES:
        raise KeyError(f"Unknown lending protocol profile: {protocol!r}")
    return PROTOCOL_PROFILES[key]


def morpho_lif_bonus_bp(lltv: float, beta: float = 0.3, max_lif: float = 1.15) -> float:
    """Exact Morpho Blue Liquidation Incentive Factor bonus in basis points for a given LLTV."""
    if not math.isfinite(lltv) or not (0.0 < lltv < 1.0):
        raise ValueError(f"lltv must be in (0, 1), got {lltv}")
    lif = min(max_lif, 1.0 / (beta * lltv + (1.0 - beta)))
    return (lif - 1.0) * BP_DIVISOR


def make_cpmm_slippage_fn(
    pool_depth_usd: float,
    dex_fee_bp: float = 5.0,
) -> Callable[[float], float]:
    """Construct a deterministic constant-product (`x * y = k`) fractional slippage function.

    Given USD sell notional `sell_usd >= 0`, returns all-in fractional haircut
    (explicit DEX swap fee + AMM curve impact) in `[dex_fee_bp/10_000, 1.0)`.
    """
    if not math.isfinite(pool_depth_usd) or pool_depth_usd <= 0.0:
        raise ValueError(f"pool_depth_usd must be finite and > 0, got {pool_depth_usd}")
    if not math.isfinite(dex_fee_bp) or not (0.0 <= dex_fee_bp < BP_DIVISOR):
        raise ValueError(f"dex_fee_bp must be in [0, 10000), got {dex_fee_bp}")
    gamma = 1.0 - (dex_fee_bp / BP_DIVISOR)

    def _slippage(sell_usd: float) -> float:
        if not math.isfinite(sell_usd) or sell_usd < 0.0:
            raise ValueError(f"sell_usd must be finite and >= 0, got {sell_usd}")
        if sell_usd == 0.0:
            return dex_fee_bp / BP_DIVISOR
        effective_ratio = (gamma * pool_depth_usd) / (pool_depth_usd + gamma * sell_usd)
        return max(0.0, min(1.0, 1.0 - effective_ratio))

    return _slippage


def make_linear_slippage_fn(
    base_fee_bp: float = 5.0,
    impact_bp_per_100k: float = 10.0,
    max_slippage_frac: float = 0.99,
) -> Callable[[float], float]:
    """Construct a deterministic linear-impact fractional slippage function (CLOB/HyperCore proxy)."""
    if not math.isfinite(base_fee_bp) or not (0.0 <= base_fee_bp < BP_DIVISOR):
        raise ValueError(f"base_fee_bp must be in [0, 10000), got {base_fee_bp}")
    if not math.isfinite(impact_bp_per_100k) or impact_bp_per_100k < 0.0:
        raise ValueError(f"impact_bp_per_100k must be finite and >= 0, got {impact_bp_per_100k}")
    if not math.isfinite(max_slippage_frac) or not (0.0 < max_slippage_frac <= 1.0):
        raise ValueError(f"max_slippage_frac must be in (0, 1], got {max_slippage_frac}")

    def _slippage(sell_usd: float) -> float:
        if not math.isfinite(sell_usd) or sell_usd < 0.0:
            raise ValueError(f"sell_usd must be finite and >= 0, got {sell_usd}")
        total_bp = base_fee_bp + impact_bp_per_100k * (sell_usd / 100_000.0)
        return min(max_slippage_frac, total_bp / BP_DIVISOR)

    return _slippage


def optimal_competitive_tip_share(
    own_pre_tip_surplus_usd: float,
    rival_pre_tip_surplus_usd: float,
    min_outbid_usd: float = 0.01,
    max_tip_share: float = 0.99,
) -> float:
    """Compute first-price builder auction tip share needed to outbid the strongest rival.

    When own routing / 0 bp flashloan produces `S_own > S_rival`, bidding
    `S_rival + min_outbid_usd` secures block inclusion while preserving rent `S_own - S_rival`.
    """
    if not math.isfinite(own_pre_tip_surplus_usd) or own_pre_tip_surplus_usd <= 0.0:
        return 0.0
    if not math.isfinite(rival_pre_tip_surplus_usd) or rival_pre_tip_surplus_usd < 0.0:
        raise ValueError(f"rival_pre_tip_surplus_usd must be finite and >= 0, got {rival_pre_tip_surplus_usd}")
    if not math.isfinite(min_outbid_usd) or min_outbid_usd < 0.0:
        raise ValueError(f"min_outbid_usd must be finite and >= 0, got {min_outbid_usd}")
    if not math.isfinite(max_tip_share) or not (0.0 <= max_tip_share <= 1.0):
        raise ValueError(f"max_tip_share must be in [0, 1], got {max_tip_share}")
    needed_bid = rival_pre_tip_surplus_usd + min_outbid_usd
    return min(max_tip_share, max(0.0, needed_bid / own_pre_tip_surplus_usd))


@dataclass(frozen=True)
class BorrowerPosition:
    """Immutable snapshot of a DeFi lending borrower's collateral and debt balances."""

    position_id: str
    protocol: str
    collaterals: Mapping[str, float]
    debts: Mapping[str, float]
    liquidation_thresholds: Mapping[str, float]
    timestamp_ms: int = 0

    def __post_init__(self) -> None:
        if not self.position_id or not str(self.position_id).strip():
            raise ValueError("position_id must be a non-empty string")
        col_copy: Dict[str, float] = {}
        for asset, qty in self.collaterals.items():
            fqty = float(qty)
            if not math.isfinite(fqty) or fqty < 0.0:
                raise ValueError(f"Collateral quantity for {asset!r} must be finite and >= 0, got {qty}")
            col_copy[str(asset)] = fqty

        debt_copy: Dict[str, float] = {}
        for asset, qty in self.debts.items():
            fqty = float(qty)
            if not math.isfinite(fqty) or fqty < 0.0:
                raise ValueError(f"Debt quantity for {asset!r} must be finite and >= 0, got {qty}")
            debt_copy[str(asset)] = fqty

        lt_copy: Dict[str, float] = {}
        for asset, lt in self.liquidation_thresholds.items():
            flt = float(lt)
            if not math.isfinite(flt) or not (0.0 < flt <= 1.0):
                raise ValueError(f"Liquidation threshold for {asset!r} must be in (0, 1], got {lt}")
            lt_copy[str(asset)] = flt

        for asset, qty in col_copy.items():
            if qty > 0.0 and asset not in lt_copy:
                raise ValueError(f"Missing liquidation_threshold for active collateral asset {asset!r}")

        object.__setattr__(self, "collaterals", col_copy)
        object.__setattr__(self, "debts", debt_copy)
        object.__setattr__(self, "liquidation_thresholds", lt_copy)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "position_id": self.position_id,
            "protocol": self.protocol,
            "collaterals": {k: float(v) for k, v in sorted(self.collaterals.items())},
            "debts": {k: float(v) for k, v in sorted(self.debts.items())},
            "liquidation_thresholds": {k: float(v) for k, v in sorted(self.liquidation_thresholds.items())},
            "timestamp_ms": int(self.timestamp_ms),
        }


@dataclass(frozen=True)
class HealthFactorMetrics:
    """Exact Health Factor and solvency metrics for a BorrowerPosition."""

    position_id: str
    health_factor: float
    collateral_usd: float
    weighted_collateral_usd: float
    debt_usd: float
    distance_to_liquidation_pct: float
    hf_margin_pct: float
    collateral_ratio: float
    is_liquidatable: bool
    is_underwater: bool

    def to_dict(self) -> Dict[str, Any]:
        return {
            "position_id": self.position_id,
            "health_factor": _json_safe_float(self.health_factor),
            "collateral_usd": float(self.collateral_usd),
            "weighted_collateral_usd": float(self.weighted_collateral_usd),
            "debt_usd": float(self.debt_usd),
            "distance_to_liquidation_pct": _json_safe_float(self.distance_to_liquidation_pct),
            "hf_margin_pct": _json_safe_float(self.hf_margin_pct),
            "collateral_ratio": _json_safe_float(self.collateral_ratio),
            "is_liquidatable": bool(self.is_liquidatable),
            "is_underwater": bool(self.is_underwater),
        }


@dataclass(frozen=True)
class OevTriggerSignal:
    """Strictly causal Oracle Extractable Value (OEV) pre-liquidation trigger signal."""

    position_id: str
    is_triggered: bool
    oev_imminent: bool
    already_liquidatable_on_oracle: bool
    oracle_health_factor: float
    reference_health_factor: float
    max_deviation_bp: float
    deviation_threshold_bp: float
    trigger_asset: Optional[str]
    asset_deviations_bp: Dict[str, float]
    estimated_window_s: Optional[float]
    reason: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "position_id": self.position_id,
            "is_triggered": bool(self.is_triggered),
            "oev_imminent": bool(self.oev_imminent),
            "already_liquidatable_on_oracle": bool(self.already_liquidatable_on_oracle),
            "oracle_health_factor": _json_safe_float(self.oracle_health_factor),
            "reference_health_factor": _json_safe_float(self.reference_health_factor),
            "max_deviation_bp": float(self.max_deviation_bp),
            "deviation_threshold_bp": float(self.deviation_threshold_bp),
            "trigger_asset": self.trigger_asset,
            "asset_deviations_bp": {k: float(v) for k, v in sorted(self.asset_deviations_bp.items())},
            "estimated_window_s": (
                None if self.estimated_window_s is None else float(self.estimated_window_s)
            ),
            "reason": self.reason,
        }


@dataclass(frozen=True)
class LiquidationPlan:
    """Complete deterministic sizing, pricing, and safety audit of an atomic liquidation."""

    position_id: str
    protocol: str
    status: str
    executable: bool
    health_factor: float
    close_factor_applied: float
    collateral_asset: Optional[str]
    debt_asset: Optional[str]
    total_collateral_usd: float
    total_debt_usd: float
    max_repay_close_factor_usd: float
    max_repay_collateral_cap_usd: float
    optimal_repay_usd: float
    candidate_repay_usd: float
    seized_collateral_usd: float
    seized_collateral_units: float
    liquidation_bonus_bp: float
    swap_slippage_bp: float
    swap_slippage_usd: float
    swap_proceeds_usd: float
    flashloan_fee_bp: float
    flashloan_fee_usd: float
    gross_profit_usd: float
    gas_usd: float
    tip_share: float
    builder_tip_usd: float
    net_profit_usd: float
    projected_net_profit_usd: float
    net_roi_bp: float
    bad_debt_shortfall_usd: float
    reason: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "position_id": self.position_id,
            "protocol": self.protocol,
            "status": self.status,
            "executable": bool(self.executable),
            "health_factor": _json_safe_float(self.health_factor),
            "close_factor_applied": float(self.close_factor_applied),
            "collateral_asset": self.collateral_asset,
            "debt_asset": self.debt_asset,
            "total_collateral_usd": float(self.total_collateral_usd),
            "total_debt_usd": float(self.total_debt_usd),
            "max_repay_close_factor_usd": float(self.max_repay_close_factor_usd),
            "max_repay_collateral_cap_usd": float(self.max_repay_collateral_cap_usd),
            "optimal_repay_usd": float(self.optimal_repay_usd),
            "candidate_repay_usd": float(self.candidate_repay_usd),
            "seized_collateral_usd": float(self.seized_collateral_usd),
            "seized_collateral_units": float(self.seized_collateral_units),
            "liquidation_bonus_bp": float(self.liquidation_bonus_bp),
            "swap_slippage_bp": float(self.swap_slippage_bp),
            "swap_slippage_usd": float(self.swap_slippage_usd),
            "swap_proceeds_usd": float(self.swap_proceeds_usd),
            "flashloan_fee_bp": float(self.flashloan_fee_bp),
            "flashloan_fee_usd": float(self.flashloan_fee_usd),
            "gross_profit_usd": float(self.gross_profit_usd),
            "gas_usd": float(self.gas_usd),
            "tip_share": float(self.tip_share),
            "builder_tip_usd": float(self.builder_tip_usd),
            "net_profit_usd": float(self.net_profit_usd),
            "projected_net_profit_usd": float(self.projected_net_profit_usd),
            "net_roi_bp": float(self.net_roi_bp),
            "bad_debt_shortfall_usd": float(self.bad_debt_shortfall_usd),
            "reason": self.reason,
        }


@dataclass(frozen=True)
class CascadeSimConfig:
    """Configuration for deterministic causal crash-tape liquidation replay."""

    flashloan_fee_bp: Optional[float] = None
    gas_usd: Optional[float] = None
    revert_gas_usd: Optional[float] = None
    tip_share: Optional[float] = None
    deviation_threshold_bp: Optional[float] = None
    dex_pool_depth_usd: float = 5_000_000.0
    dex_fee_bp: float = 5.0
    dex_slippage_fn: Optional[Callable[[float], float]] = None
    public_win_rate: float = 0.25
    private_win_rate: float = 0.45
    win_rate_grid: Tuple[float, ...] = (0.10, 0.25, 0.40, 0.60, 0.80, 1.00)
    min_profit_usd: float = 0.0
    use_market_prices_for_swap: bool = True
    protocol_liquidation_fee_frac: float = 0.0
    expected_oracle_lag_s: float = 2.0

    def __post_init__(self) -> None:
        if self.flashloan_fee_bp is not None and (
            not math.isfinite(self.flashloan_fee_bp) or self.flashloan_fee_bp < 0.0
        ):
            raise ValueError(f"flashloan_fee_bp must be finite and >= 0, got {self.flashloan_fee_bp}")
        if self.gas_usd is not None and (not math.isfinite(self.gas_usd) or self.gas_usd < 0.0):
            raise ValueError(f"gas_usd must be finite and >= 0, got {self.gas_usd}")
        if self.revert_gas_usd is not None and (
            not math.isfinite(self.revert_gas_usd) or self.revert_gas_usd < 0.0
        ):
            raise ValueError(f"revert_gas_usd must be finite and >= 0, got {self.revert_gas_usd}")
        if self.tip_share is not None and (
            not math.isfinite(self.tip_share) or not (0.0 <= self.tip_share <= 1.0)
        ):
            raise ValueError(f"tip_share must be in [0, 1], got {self.tip_share}")
        if not math.isfinite(self.public_win_rate) or not (0.0 <= self.public_win_rate <= 1.0):
            raise ValueError(f"public_win_rate must be in [0, 1], got {self.public_win_rate}")
        if not math.isfinite(self.private_win_rate) or not (0.0 <= self.private_win_rate <= 1.0):
            raise ValueError(f"private_win_rate must be in [0, 1], got {self.private_win_rate}")
        for w in self.win_rate_grid:
            if not math.isfinite(w) or not (0.0 <= w <= 1.0):
                raise ValueError(f"win_rate_grid entries must be in [0, 1], got {w}")


def _require_price(prices: Mapping[str, float], asset: str, label: str = "oracle_prices") -> float:
    if asset not in prices:
        raise KeyError(f"Missing price for asset {asset!r} in {label}")
    px = float(prices[asset])
    if not math.isfinite(px) or px <= 0.0:
        raise ValueError(f"Price for asset {asset!r} in {label} must be finite and > 0, got {px}")
    return px


def compute_health_factor(
    position: BorrowerPosition,
    oracle_prices: Mapping[str, float],
) -> HealthFactorMetrics:
    """Compute exact multi-collateral, multi-debt Health Factor and solvency metrics.

    Formula:
        HF = sum_i(collateral_i * px_i * LT_i) / sum_j(debt_j * px_j)
    """
    collateral_usd = 0.0
    weighted_collateral_usd = 0.0
    for asset in sorted(position.collaterals.keys()):
        qty = position.collaterals[asset]
        if qty == 0.0:
            continue
        px = _require_price(oracle_prices, asset, "oracle_prices")
        val = qty * px
        collateral_usd += val
        weighted_collateral_usd += val * position.liquidation_thresholds[asset]

    debt_usd = 0.0
    for asset in sorted(position.debts.keys()):
        qty = position.debts[asset]
        if qty == 0.0:
            continue
        px = _require_price(oracle_prices, asset, "oracle_prices")
        debt_usd += qty * px

    if debt_usd == 0.0:
        return HealthFactorMetrics(
            position_id=position.position_id,
            health_factor=math.inf,
            collateral_usd=collateral_usd,
            weighted_collateral_usd=weighted_collateral_usd,
            debt_usd=0.0,
            distance_to_liquidation_pct=100.0,
            hf_margin_pct=math.inf,
            collateral_ratio=math.inf,
            is_liquidatable=False,
            is_underwater=False,
        )

    hf = weighted_collateral_usd / debt_usd
    if hf <= 0.0:
        dist_pct = -100.0
    else:
        dist_pct = (1.0 - (1.0 / hf)) * 100.0
    hf_margin_pct = (hf - 1.0) * 100.0
    col_ratio = collateral_usd / debt_usd

    return HealthFactorMetrics(
        position_id=position.position_id,
        health_factor=hf,
        collateral_usd=collateral_usd,
        weighted_collateral_usd=weighted_collateral_usd,
        debt_usd=debt_usd,
        distance_to_liquidation_pct=dist_pct,
        hf_margin_pct=hf_margin_pct,
        collateral_ratio=col_ratio,
        is_liquidatable=(hf < 1.0),
        is_underwater=(collateral_usd < debt_usd),
    )


def predict_oev_trigger(
    position: BorrowerPosition,
    oracle_prices: Mapping[str, float],
    reference_prices: Mapping[str, float],
    deviation_threshold_bp: float = 50.0,
    *,
    oracle_age_s: float = 0.0,
    heartbeat_s: float = 3600.0,
    expected_oracle_lag_s: float = 2.0,
) -> OevTriggerSignal:
    """Strictly causal OEV pre-liquidation trigger detector (zero future lookahead).

    Flags a position at time `t` when:
      1. `HF(position, reference_prices_t) < 1.0`, AND
      2. `max_a |ref_a - ora_a| / ora_a * 10_000 >= deviation_threshold_bp`.

    Also distinguishes `oev_imminent` (oracle HF >= 1.0 while reference HF < 1.0 and
    deviation threshold is breached) from `already_liquidatable_on_oracle`, and
    estimates the causal liquidation arrival window in seconds.
    """
    if not math.isfinite(deviation_threshold_bp) or deviation_threshold_bp < 0.0:
        raise ValueError(f"deviation_threshold_bp must be finite and >= 0, got {deviation_threshold_bp}")
    if not math.isfinite(oracle_age_s) or oracle_age_s < 0.0:
        raise ValueError(f"oracle_age_s must be finite and >= 0, got {oracle_age_s}")
    if not math.isfinite(heartbeat_s) or heartbeat_s <= 0.0:
        raise ValueError(f"heartbeat_s must be finite and > 0, got {heartbeat_s}")
    if not math.isfinite(expected_oracle_lag_s) or expected_oracle_lag_s < 0.0:
        raise ValueError(f"expected_oracle_lag_s must be finite and >= 0, got {expected_oracle_lag_s}")

    ora_metrics = compute_health_factor(position, oracle_prices)
    ref_metrics = compute_health_factor(position, reference_prices)

    active_assets = sorted(
        {a for a, q in position.collaterals.items() if q > 0.0}
        | {a for a, q in position.debts.items() if q > 0.0}
    )

    deviations_bp: Dict[str, float] = {}
    max_dev_bp = 0.0
    trigger_asset: Optional[str] = None
    for asset in active_assets:
        p_ora = _require_price(oracle_prices, asset, "oracle_prices")
        p_ref = _require_price(reference_prices, asset, "reference_prices")
        dev_bp = abs(p_ref - p_ora) / p_ora * BP_DIVISOR
        deviations_bp[asset] = dev_bp
        if trigger_asset is None or dev_bp > max_dev_bp:
            max_dev_bp = dev_bp
            trigger_asset = asset

    deviation_breached = (len(active_assets) > 0) and (max_dev_bp >= deviation_threshold_bp)
    already_liq = ora_metrics.is_liquidatable
    is_triggered = bool(ref_metrics.is_liquidatable and deviation_breached)
    oev_imminent = bool((not already_liq) and is_triggered)

    remaining_heartbeat_s = max(0.0, heartbeat_s - oracle_age_s)

    if already_liq:
        est_window_s: Optional[float] = 0.0
        reason = "already_liquidatable_on_oracle"
    elif oev_imminent:
        if deviation_threshold_bp > 0.0 and max_dev_bp > 0.0:
            overshoot_scale = min(1.0, max(0.25, deviation_threshold_bp / max_dev_bp))
        else:
            overshoot_scale = 1.0
        est_window_s = min(remaining_heartbeat_s, expected_oracle_lag_s * overshoot_scale)
        reason = "oev_deviation_breach_imminent_liquidation"
    elif ref_metrics.is_liquidatable:
        est_window_s = remaining_heartbeat_s
        reason = "ref_below_1_awaiting_oracle_deviation_or_heartbeat"
    else:
        est_window_s = None
        reason = "healthy_on_reference_and_oracle"

    return OevTriggerSignal(
        position_id=position.position_id,
        is_triggered=is_triggered,
        oev_imminent=oev_imminent,
        already_liquidatable_on_oracle=already_liq,
        oracle_health_factor=ora_metrics.health_factor,
        reference_health_factor=ref_metrics.health_factor,
        max_deviation_bp=max_dev_bp,
        deviation_threshold_bp=float(deviation_threshold_bp),
        trigger_asset=trigger_asset,
        asset_deviations_bp=deviations_bp,
        estimated_window_s=est_window_s,
        reason=reason,
    )


def _select_largest_asset(
    balances: Mapping[str, float],
    prices: Mapping[str, float],
    preferred: Optional[str],
    kind: str,
) -> Tuple[Optional[str], float]:
    """Deterministically pick preferred asset or the largest USD-value active asset."""
    if preferred is not None:
        qty = float(balances.get(preferred, 0.0))
        if qty <= 0.0:
            return preferred, 0.0
        return preferred, qty * _require_price(prices, preferred, f"{kind}_prices")

    best_asset: Optional[str] = None
    best_usd = -1.0
    for asset in sorted(balances.keys()):
        qty = balances[asset]
        if qty <= 0.0:
            continue
        usd = qty * _require_price(prices, asset, f"{kind}_prices")
        if usd > best_usd:
            best_usd = usd
            best_asset = asset
    if best_asset is None:
        return None, 0.0
    return best_asset, best_usd


def _optimize_repay_size(
    r_max: float,
    gross_profit_fn: Callable[[float], float],
) -> Tuple[float, float]:
    """Deterministic coarse-grid + golden-section maximizer on (0, r_max].

    Explicitly evaluates exact right boundary `r_max` so constant-slippage or
    weakly nonlinear cases return exact `r_max` with zero numerical drift.
    """
    if r_max <= 0.0:
        return 0.0, 0.0

    # Combine log-spaced micro probes + uniform grid up to exact r_max
    log_probes = [r_max * (10.0 ** (-k)) for k in (6, 5, 4, 3, 2, 1)]
    lin_grid = np.linspace(r_max / 64.0, r_max, 64, dtype=np.float64).tolist()
    grid = sorted({float(x) for x in (log_probes + lin_grid) if 0.0 < x <= r_max})
    if not grid or grid[-1] != r_max:
        grid.append(r_max)

    vals = [gross_profit_fn(x) for x in grid]
    best_idx = int(np.argmax(vals))
    best_r = grid[best_idx]
    best_val = vals[best_idx]

    # Golden-section refinement on the bracket around best_idx
    a = 0.0 if best_idx == 0 else grid[best_idx - 1]
    b = r_max if best_idx == len(grid) - 1 else grid[best_idx + 1]

    if b > a:
        c = b - _GOLDEN_INV * (b - a)
        d = a + _GOLDEN_INV * (b - a)
        fc = gross_profit_fn(c) if c > 0.0 else -math.inf
        fd = gross_profit_fn(d) if d > 0.0 else -math.inf

        for _ in range(60):
            if fc < fd:
                a = c
                c = d
                fc = fd
                d = a + _GOLDEN_INV * (b - a)
                fd = gross_profit_fn(d)
            else:
                b = d
                d = c
                fd = fc
                c = b - _GOLDEN_INV * (b - a)
                fc = gross_profit_fn(c)

        r_mid = 0.5 * (a + b)
        val_mid = gross_profit_fn(r_mid) if r_mid > 0.0 else -math.inf
        if val_mid > best_val:
            best_r, best_val = r_mid, val_mid

    # Prefer exact r_max when tied within floating-point tolerance
    val_end = vals[-1]
    if val_end >= best_val - 1e-12 * max(1.0, abs(best_val)):
        return r_max, val_end

    return best_r, best_val


def size_and_price_liquidation(
    position: BorrowerPosition,
    oracle_prices: Mapping[str, float],
    dex_slippage_fn: Callable[[float], float],
    protocol: str | ProtocolProfile,
    flashloan_fee_bp: Optional[float] = 0.0,
    gas_usd: Optional[float] = 1.5,
    tip_share: float = 0.75,
    *,
    collateral_asset: Optional[str] = None,
    debt_asset: Optional[str] = None,
    market_prices: Optional[Mapping[str, float]] = None,
    min_profit_usd: float = 0.0,
    protocol_liquidation_fee_frac: float = 0.0,
) -> LiquidationPlan:
    """Compute optimal atomic flashloan liquidation size, exact pricing, and safety verdict.

    Enforces:
      - Exact Health Factor solvency check (`HEALTHY_SKIP` if `HF >= 1.0`).
      - Protocol close-factor step (`close_factor_std` vs `close_factor_deep` when
        `HF < deep_hf_threshold` or debt `<= dust_debt_usd`) AND collateral cap.
      - Two-layer bad-debt refusal (`BAD_DEBT_REFUSED` with 0 loss) when borrower
        collateral is underwater (`collateral_usd < debt_usd`) OR when post-slippage
        DEX swap proceeds cannot cover debt repaid + flashloan fee.
      - Gas and competitive builder tip filtering (`GAS_UNPROFITABLE` vs `PROFITABLE_ATOMIC`).
    """
    profile = get_protocol_profile(protocol)
    eff_fl_fee_bp = profile.flashloan_fee_bp if flashloan_fee_bp is None else float(flashloan_fee_bp)
    eff_gas_usd = profile.avg_gas_usd if gas_usd is None else float(gas_usd)
    eff_tip_share = float(tip_share)

    if not math.isfinite(eff_fl_fee_bp) or eff_fl_fee_bp < 0.0:
        raise ValueError(f"flashloan_fee_bp must be finite and >= 0, got {eff_fl_fee_bp}")
    if not math.isfinite(eff_gas_usd) or eff_gas_usd < 0.0:
        raise ValueError(f"gas_usd must be finite and >= 0, got {eff_gas_usd}")
    if not math.isfinite(eff_tip_share) or not (0.0 <= eff_tip_share <= 1.0):
        raise ValueError(f"tip_share must be in [0, 1], got {eff_tip_share}")
    if not math.isfinite(min_profit_usd) or min_profit_usd < 0.0:
        raise ValueError(f"min_profit_usd must be finite and >= 0, got {min_profit_usd}")
    if not math.isfinite(protocol_liquidation_fee_frac) or not (
        0.0 <= protocol_liquidation_fee_frac < 1.0
    ):
        raise ValueError(
            f"protocol_liquidation_fee_frac must be in [0, 1), got {protocol_liquidation_fee_frac}"
        )

    hf_metrics = compute_health_factor(position, oracle_prices)
    mkt_prices = oracle_prices if market_prices is None else market_prices

    sel_col, target_col_ora_usd = _select_largest_asset(
        position.collaterals, oracle_prices, collateral_asset, "oracle"
    )
    sel_debt, target_debt_ora_usd = _select_largest_asset(
        position.debts, oracle_prices, debt_asset, "oracle"
    )

    def _plan(
        *,
        status: str,
        executable: bool,
        cf: float = 0.0,
        max_cf_usd: float = 0.0,
        max_col_usd: float = 0.0,
        opt_repay_usd: float = 0.0,
        cand_repay_usd: float = 0.0,
        seized_usd: float = 0.0,
        seized_units: float = 0.0,
        slip_bp: float = 0.0,
        slip_usd: float = 0.0,
        proceeds_usd: float = 0.0,
        fl_fee_usd: float = 0.0,
        gross_usd: float = 0.0,
        tip_usd: float = 0.0,
        net_usd: float = 0.0,
        proj_net_usd: float = 0.0,
        bad_debt_usd: float = 0.0,
        reason: str = "",
    ) -> LiquidationPlan:
        roi_bp = (net_usd / opt_repay_usd * BP_DIVISOR) if opt_repay_usd > 0.0 else 0.0
        return LiquidationPlan(
            position_id=position.position_id,
            protocol=profile.name,
            status=status,
            executable=executable,
            health_factor=hf_metrics.health_factor,
            close_factor_applied=cf,
            collateral_asset=sel_col,
            debt_asset=sel_debt,
            total_collateral_usd=hf_metrics.collateral_usd,
            total_debt_usd=hf_metrics.debt_usd,
            max_repay_close_factor_usd=max_cf_usd,
            max_repay_collateral_cap_usd=max_col_usd,
            optimal_repay_usd=opt_repay_usd,
            candidate_repay_usd=cand_repay_usd,
            seized_collateral_usd=seized_usd,
            seized_collateral_units=seized_units,
            liquidation_bonus_bp=profile.liquidation_bonus_bp,
            swap_slippage_bp=slip_bp,
            swap_slippage_usd=slip_usd,
            swap_proceeds_usd=proceeds_usd,
            flashloan_fee_bp=eff_fl_fee_bp,
            flashloan_fee_usd=fl_fee_usd,
            gross_profit_usd=gross_usd,
            gas_usd=eff_gas_usd,
            tip_share=eff_tip_share,
            builder_tip_usd=tip_usd,
            net_profit_usd=net_usd,
            projected_net_profit_usd=proj_net_usd,
            net_roi_bp=roi_bp,
            bad_debt_shortfall_usd=bad_debt_usd,
            reason=reason,
        )

    # 1. Healthy / zero-debt check
    if not hf_metrics.is_liquidatable:
        return _plan(
            status=STATUS_HEALTHY_SKIP,
            executable=False,
            reason="health_factor_at_or_above_1",
        )

    # 2. Close-factor regime (standard vs deep / dust wipeout)
    if (
        hf_metrics.health_factor < profile.deep_hf_threshold
        or hf_metrics.debt_usd <= profile.dust_debt_usd
    ):
        cf = profile.close_factor_deep
    else:
        cf = profile.close_factor_std

    gross_bonus_rate = profile.liquidation_bonus_rate
    net_bonus_rate = gross_bonus_rate * (1.0 - protocol_liquidation_fee_frac)
    max_repay_cf = cf * target_debt_ora_usd
    max_repay_col = target_col_ora_usd / (1.0 + gross_bonus_rate) if target_col_ora_usd > 0.0 else 0.0

    # 3. Bad-debt Layer 1: underwater borrower collateral (oracle OR market insolvency)
    total_col_mkt_usd = sum(
        qty * _require_price(mkt_prices, a, "market_prices")
        for a, qty in position.collaterals.items()
        if qty > 0.0
    )
    total_debt_mkt_usd = sum(
        qty * _require_price(mkt_prices, a, "market_prices")
        for a, qty in position.debts.items()
        if qty > 0.0
    )
    ora_shortfall = max(0.0, hf_metrics.debt_usd - hf_metrics.collateral_usd)
    mkt_shortfall = max(0.0, total_debt_mkt_usd - total_col_mkt_usd)

    if (
        hf_metrics.is_underwater
        or total_col_mkt_usd < total_debt_mkt_usd
        or sel_col is None
        or sel_debt is None
        or target_col_ora_usd <= 0.0
        or target_debt_ora_usd <= 0.0
    ):
        return _plan(
            status=STATUS_BAD_DEBT_REFUSED,
            executable=False,
            cf=cf,
            max_cf_usd=max_repay_cf,
            max_col_usd=max_repay_col,
            bad_debt_usd=max(ora_shortfall, mkt_shortfall),
            reason="underwater_collateral_bad_debt",
        )

    r_max = min(max_repay_cf, max_repay_col)
    if r_max <= 0.0:
        return _plan(
            status=STATUS_BAD_DEBT_REFUSED,
            executable=False,
            cf=cf,
            max_cf_usd=max_repay_cf,
            max_col_usd=max_repay_col,
            bad_debt_usd=max(ora_shortfall, mkt_shortfall),
            reason="zero_feasible_repay_cap",
        )

    px_ora_col = _require_price(oracle_prices, sel_col, "oracle_prices")
    px_ora_debt = _require_price(oracle_prices, sel_debt, "oracle_prices")
    px_mkt_col = _require_price(mkt_prices, sel_col, "market_prices")
    px_mkt_debt = _require_price(mkt_prices, sel_debt, "market_prices")
    fl_fee_rate = eff_fl_fee_bp / BP_DIVISOR

    def _eval_repay(repay_ora_usd: float) -> Tuple[float, float, float, float, float, float, float]:
        seized_ora_usd = repay_ora_usd * (1.0 + net_bonus_rate)
        seized_units = seized_ora_usd / px_ora_col
        seized_mkt_usd = seized_units * px_mkt_col

        slip_frac = float(dex_slippage_fn(seized_mkt_usd))
        if not math.isfinite(slip_frac) or slip_frac < 0.0 or slip_frac > 1.0:
            raise ValueError(f"dex_slippage_fn returned invalid slippage fraction {slip_frac}")

        slip_usd = seized_mkt_usd * slip_frac
        proceeds_usd = seized_mkt_usd - slip_usd
        repay_mkt_usd = (repay_ora_usd / px_ora_debt) * px_mkt_debt
        fl_fee_usd = repay_mkt_usd * fl_fee_rate
        gross_profit = proceeds_usd - repay_mkt_usd - fl_fee_usd
        return (
            seized_ora_usd,
            seized_units,
            slip_frac,
            slip_usd,
            proceeds_usd,
            fl_fee_usd,
            gross_profit,
        )

    def _gross_only(r_val: float) -> float:
        return _eval_repay(r_val)[6]

    r_star, best_gross = _optimize_repay_size(r_max, _gross_only)
    (
        seized_ora_usd,
        seized_units,
        slip_frac,
        slip_usd,
        proceeds_usd,
        fl_fee_usd,
        gross_profit,
    ) = _eval_repay(r_star)

    # 4. Bad-debt Layer 2: seized collateral after slippage & market pricing cannot cover debt + fee
    if gross_profit <= 0.0:
        return _plan(
            status=STATUS_BAD_DEBT_REFUSED,
            executable=False,
            cf=cf,
            max_cf_usd=max_repay_cf,
            max_col_usd=max_repay_col,
            opt_repay_usd=0.0,
            cand_repay_usd=r_star,
            seized_usd=0.0,
            seized_units=0.0,
            slip_bp=slip_frac * BP_DIVISOR,
            slip_usd=slip_usd,
            proceeds_usd=proceeds_usd,
            fl_fee_usd=fl_fee_usd,
            gross_usd=gross_profit,
            proj_net_usd=gross_profit - eff_gas_usd,
            bad_debt_usd=max(0.0, -gross_profit),
            reason="collateral_proceeds_below_repay_plus_fees",
        )

    # 5. Gas & competitive builder tip gate
    pre_tip_surplus = gross_profit - eff_gas_usd
    if pre_tip_surplus <= 0.0:
        return _plan(
            status=STATUS_GAS_UNPROFITABLE,
            executable=False,
            cf=cf,
            max_cf_usd=max_repay_cf,
            max_col_usd=max_repay_col,
            opt_repay_usd=0.0,
            cand_repay_usd=r_star,
            seized_usd=0.0,
            seized_units=0.0,
            slip_bp=slip_frac * BP_DIVISOR,
            slip_usd=slip_usd,
            proceeds_usd=proceeds_usd,
            fl_fee_usd=fl_fee_usd,
            gross_usd=gross_profit,
            tip_usd=0.0,
            net_usd=0.0,
            proj_net_usd=pre_tip_surplus,
            reason="gas_exceeds_gross_profit",
        )

    builder_tip_usd = eff_tip_share * pre_tip_surplus
    net_profit_usd = pre_tip_surplus - builder_tip_usd

    if net_profit_usd <= min_profit_usd or net_profit_usd <= 0.0:
        return _plan(
            status=STATUS_GAS_UNPROFITABLE,
            executable=False,
            cf=cf,
            max_cf_usd=max_repay_cf,
            max_col_usd=max_repay_col,
            opt_repay_usd=0.0,
            cand_repay_usd=r_star,
            seized_usd=0.0,
            seized_units=0.0,
            slip_bp=slip_frac * BP_DIVISOR,
            slip_usd=slip_usd,
            proceeds_usd=proceeds_usd,
            fl_fee_usd=fl_fee_usd,
            gross_usd=gross_profit,
            tip_usd=builder_tip_usd,
            net_usd=0.0,
            proj_net_usd=net_profit_usd,
            reason="net_profit_below_threshold_after_tip",
        )

    return _plan(
        status=STATUS_PROFITABLE_ATOMIC,
        executable=True,
        cf=cf,
        max_cf_usd=max_repay_cf,
        max_col_usd=max_repay_col,
        opt_repay_usd=r_star,
        cand_repay_usd=r_star,
        seized_usd=seized_ora_usd,
        seized_units=seized_units,
        slip_bp=slip_frac * BP_DIVISOR,
        slip_usd=slip_usd,
        proceeds_usd=proceeds_usd,
        fl_fee_usd=fl_fee_usd,
        gross_usd=gross_profit,
        tip_usd=builder_tip_usd,
        net_usd=net_profit_usd,
        proj_net_usd=net_profit_usd,
        reason="executable_atomic_flashloan_liquidation",
    )


def _extract_tape_frame(
    frame: Mapping[str, Any],
    step_idx: int,
) -> Tuple[int, Dict[str, float]]:
    """Parse either `{timestamp_ms, prices: {...}}` or flat `{asset: price, ...}` tape frames."""
    if "prices" in frame and isinstance(frame["prices"], Mapping):
        ts_ms = int(frame.get("timestamp_ms", step_idx * 1_000))
        prices = {str(k): float(v) for k, v in frame["prices"].items()}
        return ts_ms, prices

    ts_ms = int(frame.get("timestamp_ms", step_idx * 1_000))
    prices = {str(k): float(v) for k, v in frame.items() if k != "timestamp_ms"}
    return ts_ms, prices


def _resolve_config(config: Optional[CascadeSimConfig | Mapping[str, Any]]) -> CascadeSimConfig:
    if config is None:
        return CascadeSimConfig()
    if isinstance(config, CascadeSimConfig):
        return config
    if isinstance(config, Mapping):
        kwargs = dict(config)
        if "win_rate_grid" in kwargs and not isinstance(kwargs["win_rate_grid"], tuple):
            kwargs["win_rate_grid"] = tuple(float(w) for w in kwargs["win_rate_grid"])
        return CascadeSimConfig(**kwargs)
    raise TypeError(f"config must be CascadeSimConfig, Mapping, or None; got {type(config).__name__}")


def _apply_liquidation_to_position(
    pos: BorrowerPosition,
    plan: LiquidationPlan,
    oracle_prices: Mapping[str, float],
    gross_bonus_rate: float,
    timestamp_ms: int,
) -> BorrowerPosition:
    """Return a new BorrowerPosition with repaid debt and seized collateral removed."""
    if not plan.executable or plan.collateral_asset is None or plan.debt_asset is None:
        return pos

    px_ora_debt = _require_price(oracle_prices, plan.debt_asset, "oracle_prices")
    px_ora_col = _require_price(oracle_prices, plan.collateral_asset, "oracle_prices")

    repaid_debt_units = plan.optimal_repay_usd / px_ora_debt
    removed_col_units = (plan.optimal_repay_usd * (1.0 + gross_bonus_rate)) / px_ora_col

    new_debts = dict(pos.debts)
    new_cols = dict(pos.collaterals)

    rem_debt = max(0.0, new_debts[plan.debt_asset] - repaid_debt_units)
    rem_col = max(0.0, new_cols[plan.collateral_asset] - removed_col_units)
    if rem_debt < 1e-12:
        rem_debt = 0.0
    if rem_col < 1e-12:
        rem_col = 0.0

    new_debts[plan.debt_asset] = rem_debt
    new_cols[plan.collateral_asset] = rem_col

    return BorrowerPosition(
        position_id=pos.position_id,
        protocol=pos.protocol,
        collaterals=new_cols,
        debts=new_debts,
        liquidation_thresholds=pos.liquidation_thresholds,
        timestamp_ms=timestamp_ms,
    )


def simulate_liquidation_cascade_tape(
    positions: Sequence[BorrowerPosition],
    oracle_tape: Sequence[Mapping[str, Any]],
    ref_tape: Sequence[Mapping[str, Any]],
    protocol: str | ProtocolProfile,
    config: Optional[CascadeSimConfig | Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Deterministic, strictly causal crash-tape liquidation replay.

    At each chronological step `t`, inspects ONLY `oracle_tape[t]`, `ref_tape[t]`,
    and causal state accumulated from steps `0..t-1`. Never reads ahead.

    Compares:
      - Public mempool PGA execution (failed races burn `revert_gas_usd`), vs.
      - Private builder bundle execution (Flashbots/Jito: failed bundles burn `$0.00`),
    alongside a competitive win-rate sensitivity sweep across `config.win_rate_grid`.

    Returns a strictly JSON-safe dictionary (`json.dumps(..., allow_nan=False)`).
    """
    if len(oracle_tape) != len(ref_tape):
        raise ValueError(
            f"oracle_tape length ({len(oracle_tape)}) must equal ref_tape length ({len(ref_tape)})"
        )

    profile = get_protocol_profile(protocol)
    cfg = _resolve_config(config)

    eff_fl_fee_bp = profile.flashloan_fee_bp if cfg.flashloan_fee_bp is None else float(cfg.flashloan_fee_bp)
    eff_gas_usd = profile.avg_gas_usd if cfg.gas_usd is None else float(cfg.gas_usd)
    eff_revert_gas_usd = (0.5 * eff_gas_usd) if cfg.revert_gas_usd is None else float(cfg.revert_gas_usd)
    eff_tip_share = profile.default_tip_share if cfg.tip_share is None else float(cfg.tip_share)
    eff_dev_bp = (
        profile.oracle_deviation_bp
        if cfg.deviation_threshold_bp is None
        else float(cfg.deviation_threshold_bp)
    )
    slippage_fn = (
        cfg.dex_slippage_fn
        if cfg.dex_slippage_fn is not None
        else make_cpmm_slippage_fn(cfg.dex_pool_depth_usd, cfg.dex_fee_bp)
    )

    # Maintain deterministic order by position_id; never mutate caller objects
    live_positions: Dict[str, BorrowerPosition] = {
        p.position_id: p for p in sorted(positions, key=lambda x: x.position_id)
    }

    prev_oracle_prices: Optional[Dict[str, float]] = None
    last_oracle_change_ms: Optional[int] = None
    prev_ts_ms: Optional[int] = None

    step_records: List[Dict[str, Any]] = []
    executed_net_profits: List[float] = []

    tot_evals = 0
    tot_profitable = 0
    tot_bad_debt = 0
    tot_gas_unprof = 0
    tot_healthy = 0
    tot_oev_triggers = 0
    tot_oev_imminent = 0
    tot_repaid_usd = 0.0
    tot_seized_usd = 0.0
    tot_fl_fees_usd = 0.0
    tot_slippage_usd = 0.0
    tot_gas_usd = 0.0
    tot_tips_usd = 0.0
    tot_uncontested_net = 0.0
    tot_pub_pnl = 0.0
    tot_pub_rev_loss = 0.0
    tot_priv_pnl = 0.0

    for step_idx in range(len(oracle_tape)):
        ora_ts_ms, ora_prices = _extract_tape_frame(oracle_tape[step_idx], step_idx)
        _ref_ts_ms, ref_prices = _extract_tape_frame(ref_tape[step_idx], step_idx)

        if prev_ts_ms is not None and ora_ts_ms < prev_ts_ms:
            raise ValueError(
                f"oracle_tape timestamps must be non-decreasing: step {step_idx} has "
                f"{ora_ts_ms} < previous {prev_ts_ms}"
            )
        prev_ts_ms = ora_ts_ms

        if prev_oracle_prices is None or ora_prices != prev_oracle_prices:
            last_oracle_change_ms = ora_ts_ms
        oracle_age_s = max(0.0, (ora_ts_ms - (last_oracle_change_ms or ora_ts_ms)) / 1_000.0)
        prev_oracle_prices = dict(ora_prices)

        step_triggers: List[Dict[str, Any]] = []
        step_plans: List[Dict[str, Any]] = []

        n_liq = 0
        n_prof = 0
        n_bad = 0
        n_gas = 0
        n_healthy = 0
        n_oev_imm = 0
        step_gross = 0.0
        step_net_100 = 0.0
        step_pub_pnl = 0.0
        step_pub_rev = 0.0
        step_priv_pnl = 0.0

        for pos_id in sorted(live_positions.keys()):
            pos = live_positions[pos_id]
            tot_evals += 1

            # 1. Causal OEV trigger detection at step t
            trig = predict_oev_trigger(
                pos,
                ora_prices,
                ref_prices,
                deviation_threshold_bp=eff_dev_bp,
                oracle_age_s=oracle_age_s,
                heartbeat_s=profile.oracle_heartbeat_s,
                expected_oracle_lag_s=cfg.expected_oracle_lag_s,
            )
            if trig.is_triggered:
                tot_oev_triggers += 1
                step_triggers.append(trig.to_dict())
            if trig.oev_imminent:
                tot_oev_imminent += 1
                n_oev_imm += 1

            # 2. Causal atomic liquidation sizing & safety evaluation at step t
            plan = size_and_price_liquidation(
                pos,
                ora_prices,
                slippage_fn,
                profile,
                flashloan_fee_bp=eff_fl_fee_bp,
                gas_usd=eff_gas_usd,
                tip_share=eff_tip_share,
                market_prices=(ref_prices if cfg.use_market_prices_for_swap else None),
                min_profit_usd=cfg.min_profit_usd,
                protocol_liquidation_fee_frac=cfg.protocol_liquidation_fee_frac,
            )
            step_plans.append(plan.to_dict())

            if plan.status == STATUS_HEALTHY_SKIP:
                n_healthy += 1
                tot_healthy += 1
            elif plan.status == STATUS_BAD_DEBT_REFUSED:
                n_liq += 1
                n_bad += 1
                tot_bad_debt += 1
            elif plan.status == STATUS_GAS_UNPROFITABLE:
                n_liq += 1
                n_gas += 1
                tot_gas_unprof += 1
            elif plan.status == STATUS_PROFITABLE_ATOMIC:
                n_liq += 1
                n_prof += 1
                tot_profitable += 1
                executed_net_profits.append(plan.net_profit_usd)

                step_gross += plan.gross_profit_usd
                step_net_100 += plan.net_profit_usd

                # Public mempool EV: win captures net_profit; loss burns revert_gas_usd
                pub_rev_cost = (1.0 - cfg.public_win_rate) * eff_revert_gas_usd
                pub_ev = (cfg.public_win_rate * plan.net_profit_usd) - pub_rev_cost

                # Private bundle EV (Flashbots / Jito): failed bundle silently dropped ($0 revert burn)
                priv_ev = cfg.private_win_rate * plan.net_profit_usd

                step_pub_rev += pub_rev_cost
                step_pub_pnl += pub_ev
                step_priv_pnl += priv_ev

                tot_repaid_usd += plan.optimal_repay_usd
                tot_seized_usd += plan.seized_collateral_usd
                tot_fl_fees_usd += plan.flashloan_fee_usd
                tot_slippage_usd += plan.swap_slippage_usd
                tot_gas_usd += plan.gas_usd
                tot_tips_usd += plan.builder_tip_usd
                tot_uncontested_net += plan.net_profit_usd
                tot_pub_rev_loss += pub_rev_cost
                tot_pub_pnl += pub_ev
                tot_priv_pnl += priv_ev

                # Advance on-chain borrower state causally (liquidated by winning searcher in block t)
                live_positions[pos_id] = _apply_liquidation_to_position(
                    pos,
                    plan,
                    ora_prices,
                    profile.liquidation_bonus_rate,
                    ora_ts_ms,
                )

        step_records.append(
            {
                "step": step_idx,
                "timestamp_ms": ora_ts_ms,
                "oracle_age_s": oracle_age_s,
                "oev_triggers": step_triggers,
                "plans": step_plans,
                "n_liquidatable": n_liq,
                "n_profitable_atomic": n_prof,
                "n_bad_debt_refused": n_bad,
                "n_gas_unprofitable": n_gas,
                "n_healthy_skip": n_healthy,
                "n_oev_imminent": n_oev_imm,
                "gross_profit_usd": float(step_gross),
                "net_atomic_profit_100pct_usd": float(step_net_100),
                "public_mempool_ev_pnl_usd": float(step_pub_pnl),
                "public_mempool_revert_loss_usd": float(step_pub_rev),
                "private_bundle_ev_pnl_usd": float(step_priv_pnl),
                "private_bundle_revert_loss_usd": 0.0,
                "revert_loss_avoided_usd": float(step_pub_rev),
            }
        )

    # Competitive win-rate sensitivity sweep (matched win rate w across both execution modes)
    net_arr = np.asarray(executed_net_profits, dtype=np.float64)
    n_exec = int(net_arr.size)
    sum_exec_net = float(np.sum(net_arr)) if n_exec > 0 else 0.0

    sensitivity: List[Dict[str, float]] = []
    for w in cfg.win_rate_grid:
        w_f = float(w)
        pub_rev = n_exec * (1.0 - w_f) * eff_revert_gas_usd
        pub_net = (w_f * sum_exec_net) - pub_rev
        priv_net = w_f * sum_exec_net
        sensitivity.append(
            {
                "win_rate": w_f,
                "public_mempool_net_pnl_usd": float(pub_net),
                "public_mempool_revert_loss_usd": float(pub_rev),
                "private_bundle_net_pnl_usd": float(priv_net),
                "private_bundle_revert_loss_usd": 0.0,
                "private_advantage_usd": float(priv_net - pub_net),
            }
        )

    # Aggregate public-mempool break-even win rate: w_BE = (n * G_rev) / (sum_net + n * G_rev)
    if n_exec > 0 and (sum_exec_net + n_exec * eff_revert_gas_usd) > 0.0:
        pub_be_win_rate = float(
            (n_exec * eff_revert_gas_usd) / (sum_exec_net + n_exec * eff_revert_gas_usd)
        )
    else:
        pub_be_win_rate = 0.0

    return {
        "protocol": profile.name,
        "profile": profile.to_dict(),
        "effective_params": {
            "flashloan_fee_bp": float(eff_fl_fee_bp),
            "gas_usd": float(eff_gas_usd),
            "revert_gas_usd": float(eff_revert_gas_usd),
            "tip_share": float(eff_tip_share),
            "deviation_threshold_bp": float(eff_dev_bp),
            "public_win_rate": float(cfg.public_win_rate),
            "private_win_rate": float(cfg.private_win_rate),
            "use_market_prices_for_swap": bool(cfg.use_market_prices_for_swap),
        },
        "steps": step_records,
        "summary": {
            "n_steps": len(oracle_tape),
            "total_evaluations": tot_evals,
            "total_profitable_atomic": tot_profitable,
            "total_bad_debt_refused": tot_bad_debt,
            "total_gas_unprofitable": tot_gas_unprof,
            "total_healthy_skip": tot_healthy,
            "total_oev_triggers": tot_oev_triggers,
            "total_oev_imminent": tot_oev_imminent,
            "total_repaid_usd": float(tot_repaid_usd),
            "total_seized_usd": float(tot_seized_usd),
            "total_flashloan_fees_usd": float(tot_fl_fees_usd),
            "total_dex_slippage_usd": float(tot_slippage_usd),
            "total_gas_usd": float(tot_gas_usd),
            "total_builder_tips_usd": float(tot_tips_usd),
            "uncontested_net_profit_usd": float(tot_uncontested_net),
            "public_mempool_net_pnl_usd": float(tot_pub_pnl),
            "public_mempool_revert_loss_usd": float(tot_pub_rev_loss),
            "private_bundle_net_pnl_usd": float(tot_priv_pnl),
            "private_bundle_revert_loss_usd": 0.0,
            "revert_loss_avoided_usd": float(tot_pub_rev_loss),
            "private_vs_public_advantage_usd": float(tot_priv_pnl - tot_pub_pnl),
            "public_breakeven_win_rate": pub_be_win_rate,
            "private_breakeven_win_rate": 0.0,
        },
        "win_rate_sensitivity": sensitivity,
        "final_positions": [live_positions[pid].to_dict() for pid in sorted(live_positions.keys())],
    }


# ---------------------------------------------------------------------------
# Wave 33-D: Native Institutional Infrastructure Overlay
#   Kamino Ceiling 1-bp Floor & u64::MAX Disabled-Reserve Guard +
#   Drift Hard-Block + Jito BAM 20ms-Auction EV Tip Guard
# ---------------------------------------------------------------------------

_W33_KAMINO_SF_SCALE: int = 1 << 60
_W33_KAMINO_U64_MAX: int = (1 << 64) - 1
_W33_SOL_SLOT_MS: int = 400
_W33_SOL_MAX_CU: int = 1_400_000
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
    if s.lower() in ("nan", "+nan", "-nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"):
        raise ValueError(f"{name} must be finite, got {raw!r}")
    sign = -1 if s[0] == "-" else 1
    if s[0] in "+-":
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
    int_p, frac_p = mant.split(".", 1) if "." in mant else (mant, "")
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


def _w33_rat_str(r: Tuple[int, int], places: int = 6, *, round_ceil: bool = False) -> str:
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
    repay_notional_usd: Any,
    gross_liq_profit_usd: Any,
    protocol: str = "kamino",
    flash_provider: str = "kamino",
    slot_leader: str = "jito_validator",
    collateral_venue: str = "jupiter",
    flash_fee_bps: Optional[Any] = None,
    kamino_reserve_decoded: bool = False,
    kamino_flash_loan_fee_sf: Optional[int] = None,
    verified_marginfi_v2: bool = False,
    route_kind: str = "jito_bam",
    jito_bam_enabled: bool = True,
    slot_elapsed_ms: int = 80,
    cu_units: int = 350_000,
    cu_fee_usd: Any = "0.02",
    base_fee_usd: Any = "0.001",
    jito_tip_usd: Any = "0.50",
    max_tip_share_bps: int = 5_000,
    p_land_bps: int = 7_500,
    failed_bundle_cost_usd: Any = "0",
    min_net_profit_usd: Any = "1.0",
    telemetry_ts_ms: Optional[int] = None,
    now_ms: Optional[int] = None,
    max_age_ms: int = 3_600_000,
    reduce_only: bool = False,
    order_intent: str = "ENTRY",
    live: bool = False,
) -> Dict[str, Any]:
    """Wave 33-D native infrastructure overlay for `defi_liquidation_keeper`.

    Enforces:
      - Kamino ceiling 1-bp floor, 0-bp unverified refusal, and u64::MAX disabled-reserve guard
      - Drift Protocol permanent hard-block across protocol, lender, leader, and venue
      - Jito BAM 20ms-auction intra-slot EV tip guard (CU cap, non-Jito gate, max tip share, EV > 0)
      - Unconditional risk-reduction immunity (`reduce_only`, `HALT`, `FLATTEN`)
    """
    if live is not False:
        raise PermissionError("PAPER_SHADOW_ONLY: defi_liquidation_keeper refuses live=True")
    for bval, bname in (
        (reduce_only, "reduce_only"),
        (kamino_reserve_decoded, "kamino_reserve_decoded"),
        (verified_marginfi_v2, "verified_marginfi_v2"),
        (jito_bam_enabled, "jito_bam_enabled"),
    ):
        if not isinstance(bval, bool):
            raise ValueError(f"{bname} must be bool, got {bval!r}")
    for ival, iname, lo, hi in (
        (slot_elapsed_ms, "slot_elapsed_ms", 0, 10_000),
        (cu_units, "cu_units", 1, 10_000_000),
        (max_tip_share_bps, "max_tip_share_bps", 0, 10_000),
        (p_land_bps, "p_land_bps", 0, 10_000),
    ):
        if isinstance(ival, bool) or not isinstance(ival, int) or ival < lo or ival > hi:
            raise ValueError(f"{iname} must be int in [{lo}, {hi}], got {ival!r}")
    if kamino_flash_loan_fee_sf is not None:
        if isinstance(kamino_flash_loan_fee_sf, bool) or not isinstance(kamino_flash_loan_fee_sf, int) or kamino_flash_loan_fee_sf < 0:
            raise ValueError(f"kamino_flash_loan_fee_sf must be non-negative int, got {kamino_flash_loan_fee_sf!r}")

    repay_r = _w33_parse_rat(repay_notional_usd, "repay_notional_usd", allow_negative=False, allow_zero=False)
    gross_r = _w33_parse_rat(gross_liq_profit_usd, "gross_liq_profit_usd", allow_negative=True)
    cu_fee_r = _w33_parse_rat(cu_fee_usd, "cu_fee_usd", allow_negative=False)
    base_fee_r = _w33_parse_rat(base_fee_usd, "base_fee_usd", allow_negative=False)
    tip_r = _w33_parse_rat(jito_tip_usd, "jito_tip_usd", allow_negative=False)
    fail_cost_r = _w33_parse_rat(failed_bundle_cost_usd, "failed_bundle_cost_usd", allow_negative=False)
    min_net_r = _w33_parse_rat(min_net_profit_usd, "min_net_profit_usd", allow_negative=False)
    supplied_fl_r = None if flash_fee_bps is None else _w33_parse_rat(flash_fee_bps, "flash_fee_bps", allow_negative=False)

    is_fresh, age_ms, clock_status = _w33_check_clock(telemetry_ts_ms, now_ms, max_age_ms)
    intent = str(order_intent or "ENTRY").strip().upper()
    risk_red = bool(reduce_only or intent in _W33_RISK_REDUCTION_INTENTS)
    route_norm = str(route_kind or "jito_bam").strip().lower()
    if route_norm not in ("jito_bam", "jito_bundle", "tpu_direct"):
        raise ValueError(f"Unsupported route_kind {route_kind!r}")

    raw_vetoes: List[str] = []
    if not is_fresh:
        raw_vetoes.append(clock_status)

    drift_blocked = any(_w33_is_drift_blocked(x) for x in (protocol, flash_provider, slot_leader, collateral_venue))
    if drift_blocked:
        raw_vetoes.append("DRIFT_PROTOCOL_BLOCKED")

    # Kamino ceiling 1-bp floor & u64::MAX disabled-reserve guard
    prov_norm = str(flash_provider or "").strip().lower()
    resolved_fl_bp_r: Tuple[int, int] = (0, 1)
    if prov_norm in _W33_KAMINO_ALIASES:
        if kamino_flash_loan_fee_sf is not None:
            if kamino_flash_loan_fee_sf == _W33_KAMINO_U64_MAX:
                raw_vetoes.append("KAMINO_FLASH_LOAN_DISABLED_U64_MAX")
                resolved_fl_bp_r = (1, 1)
            elif kamino_flash_loan_fee_sf > _W33_KAMINO_SF_SCALE:
                raw_vetoes.append("KAMINO_INVALID_SF")
                resolved_fl_bp_r = (1, 1)
            else:
                decoded_r = _w33_rat_norm(kamino_flash_loan_fee_sf * 10_000, _W33_KAMINO_SF_SCALE)
                if supplied_fl_r is not None and _w33_rat_cmp(supplied_fl_r, decoded_r) < 0:
                    raw_vetoes.append("KAMINO_FLASH_FEE_UNDERSTATED")
                    resolved_fl_bp_r = decoded_r
                else:
                    resolved_fl_bp_r = decoded_r if supplied_fl_r is None else supplied_fl_r
        elif supplied_fl_r is None:
            resolved_fl_bp_r = (1, 1)
        elif supplied_fl_r[0] == 0 and not kamino_reserve_decoded:
            raw_vetoes.append("KAMINO_ZERO_BP_UNVERIFIED")
            resolved_fl_bp_r = (1, 1)
        elif _w33_rat_cmp(supplied_fl_r, (1, 1)) < 0 and not kamino_reserve_decoded:
            raw_vetoes.append("KAMINO_BELOW_1BP_CEILING_FLOOR")
            resolved_fl_bp_r = (1, 1)
        else:
            resolved_fl_bp_r = supplied_fl_r
    elif prov_norm in _W33_MARGINFI_ALIASES:
        if not verified_marginfi_v2 and (supplied_fl_r is None or supplied_fl_r[0] == 0):
            raw_vetoes.append("MARGINFI_V2_UNVERIFIED")
            resolved_fl_bp_r = (1, 1)
        else:
            resolved_fl_bp_r = (0, 1) if supplied_fl_r is None else supplied_fl_r
    elif supplied_fl_r is not None:
        resolved_fl_bp_r = supplied_fl_r

    # Jito BAM 20ms-auction EV tip guard (Wave 31-D)
    if route_norm in ("jito_bam", "jito_bundle") and not jito_bam_enabled:
        raw_vetoes.append("NON_JITO_LEADER")
    if slot_elapsed_ms > _W33_SOL_SLOT_MS:
        raw_vetoes.append("SLOT_PHASE_EXPIRED")
    if cu_units > _W33_SOL_MAX_CU:
        raw_vetoes.append("SOLANA_CU_LIMIT_EXCEEDED")

    bam_offset = slot_elapsed_ms % 20
    bam_haircut_bps = min(350, 50 * (bam_offset - 13)) if (route_norm == "jito_bam" and bam_offset > 13) else 0
    eff_p_land_bps = max(0, p_land_bps - bam_haircut_bps)

    flash_fee_usd_r = _w33_rat_mul(repay_r, _w33_rat_mul(resolved_fl_bp_r, (1, 10_000)))
    pre_tip_surplus_r = _w33_rat_sub(gross_r, _w33_rat_add(flash_fee_usd_r, _w33_rat_add(cu_fee_r, base_fee_r)))
    max_tip_r = (
        _w33_rat_mul(pre_tip_surplus_r, (max_tip_share_bps, 10_000))
        if pre_tip_surplus_r[0] > 0
        else (0, 1)
    )
    if _w33_rat_cmp(tip_r, max_tip_r) > 0 and tip_r[0] > 0:
        raw_vetoes.append("JITO_BAM_TIP_SHARE_EXCEEDED")

    net_if_landed_r = _w33_rat_sub(pre_tip_surplus_r, tip_r)
    eff_fail_cost_r = (
        _w33_rat_add(fail_cost_r, _w33_rat_add(base_fee_r, cu_fee_r))
        if route_norm == "tpu_direct"
        else fail_cost_r
    )
    ev_win_r = _w33_rat_mul((eff_p_land_bps, 10_000), net_if_landed_r)
    ev_loss_r = _w33_rat_mul((10_000 - eff_p_land_bps, 10_000), eff_fail_cost_r)
    ev_usd_r = _w33_rat_sub(ev_win_r, ev_loss_r)

    if _w33_rat_cmp(net_if_landed_r, min_net_r) < 0:
        raw_vetoes.append("JITO_BAM_NET_PROFIT_BELOW_MIN")
    if ev_usd_r[0] <= 0:
        raw_vetoes.append("JITO_BAM_EV_NON_POSITIVE")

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
        action = "ALLOW_ATOMIC_LIQUIDATION_BUNDLE" if allowed else "BLOCKED_ENTRY"

    return {
        "strategy": "defi_liquidation_keeper",
        "wave33_infra_upgraded": WAVE33_INFRA_UPGRADED,
        "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "order_intent": intent,
        "reduce_only": risk_red,
        "risk_reduction_bypass": risk_red,
        "allowed": allowed,
        "action": action,
        "protocol": str(protocol).strip().lower(),
        "flash_provider": prov_norm,
        "route_kind": route_norm,
        "drift_blocked": drift_blocked,
        "resolved_flash_fee_bps": _w33_rat_str(resolved_fl_bp_r, 4, round_ceil=True),
        "flash_fee_usd_ceil": _w33_rat_str(flash_fee_usd_r, 6, round_ceil=True),
        "bam_20ms_haircut_bps": int(bam_haircut_bps),
        "effective_p_land_bps": int(eff_p_land_bps),
        "max_allowed_tip_usd": _w33_rat_str(max_tip_r, 6),
        "jito_tip_usd": _w33_rat_str(tip_r, 6),
        "net_if_landed_usd": _w33_rat_str(net_if_landed_r, 6),
        "bam_expected_ev_usd": _w33_rat_str(ev_usd_r, 6),
        "effective_size_mult": _w33_rat_str(eff_mult_r, 4),
        "telemetry_fresh": is_fresh,
        "telemetry_age_ms": age_ms,
        "clock_status": clock_status,
        "veto_reasons": veto_reasons,
        "bypassed_vetoes": bypassed_vetoes,
    }
