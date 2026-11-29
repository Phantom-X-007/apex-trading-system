"""APEX 6-Vector Flashloan & 0-bp Flash-Accounting Capital-Efficiency Master Engine.

Pure offline quantitative simulation and dry-run planning module (`DRY_RUN_PLAN_ONLY`):
  - Python standard library + `numpy` + `scipy.optimize` only.
  - Zero network calls, zero filesystem I/O, zero transaction signing or credential logic.
  - Strictly deterministic, causally ordered, and 100% JSON-safe outputs (no NaN/Inf).
  - Adheres strictly to `docs/GROUND_TRUTH.md` sections 0, 1, 4, 5, and 6.
  - Full mathematical specification: `docs/pending/FLASHLOAN_CAPITAL_PLAYBOOK_2026.md`.

Vectors Implemented
-------------------
  V1. 0-bp Multi-DEX Atomic Arbitrage & Convexity Routing (CPMM / CLMM / StableSwap)
  V2. Zero-Capital DeFi Liquidation & Causal OEV (Oracle Extractable Value) Bidding
  V3. Peg-Dislocation, LST & Pendle PT/YT Atomic Mint-Redeem Flash-Arb
  V4. One-Transaction Institutional Debt Refinancing & Atomic Leverage-Loop Construct/Unwind
  V5. Just-In-Time (JIT) Single-Block Concentrated Liquidity & UniV4 Hook Flash-Accounting
  V6. Cross-Domain Hybrid Flashloan + CEX/Perp Hedge & Intent-Solver Working-Capital Bridging

Plus:
  - Flashloan Provider Fee Table (`FlashProvider`, `FLASH_PROVIDERS`) & Cheapest-Liquidity Router
  - Builder-Tip & Execution-Channel EV Model (`compute_execution_channel_ev`)
  - Unified Multi-Vector Allocator & Capital-Efficiency Ranker (`rank_flashloan_opportunities`)
  - Strictly Causal Historical Stream Simulator (`simulate_flashloan_stream_causal`)
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

import numpy as np
from scipy.optimize import minimize_scalar

# ---------------------------------------------------------------------------
# Constants & Canonical Identifiers
# ---------------------------------------------------------------------------

MODE_DRY_RUN_PLAN_ONLY = "DRY_RUN_PLAN_ONLY"
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False

BP_DIVISOR = 10_000.0
DAYS_PER_YEAR = 365.0
HOURS_PER_YEAR = 365.0 * 24.0
SECONDS_PER_DAY = 86_400.0
SECONDS_PER_YEAR = DAYS_PER_YEAR * SECONDS_PER_DAY

# Hyperliquid base-tier fees from docs/GROUND_TRUTH.md section 1.1
HL_PERP_TAKER_BP = 4.5
HL_PERP_MAKER_BP = 1.5
HL_SPOT_TAKER_BP = 7.0
HL_SLIP_LARGE_BP = 2.0

# Canonical vector IDs
VECTOR_1_DEX_ARB = "V1_ATOMIC_DEX_ARB"
VECTOR_2_OEV_LIQ = "V2_OEV_LIQUIDATION"
VECTOR_3_PEG_MINT = "V3_PEG_MINT_REDEEM"
VECTOR_4_REFI_LOOP = "V4_ATOMIC_REFI_LOOP"
VECTOR_5_JIT_LP = "V5_JIT_LIQUIDITY"
VECTOR_6_CROSS_SOLVER = "V6_CROSS_DOMAIN_SOLVER"

CHANNEL_PUBLIC_MEMPOOL = "public_mempool"
CHANNEL_PRIVATE_BUNDLE = "private_bundle"
CHANNEL_OEV_AUCTION = "oev_auction"
VALID_CHANNELS = {CHANNEL_PUBLIC_MEMPOOL, CHANNEL_PRIVATE_BUNDLE, CHANNEL_OEV_AUCTION}

EVM_CHAINS = {
    "ethereum",
    "arbitrum",
    "optimism",
    "base",
    "polygon",
    "hyperevm",
    "intafaced",
    "evm",
}


# ---------------------------------------------------------------------------
# JSON-Safe Numeric & Validation Helpers
# ---------------------------------------------------------------------------


def _json_float(val: float) -> Optional[float]:
    """Convert non-finite floats (inf/-inf/nan) to None for strict JSON safety."""
    f = float(val)
    if not math.isfinite(f):
        return None
    return f


def _finite_float(val: float, default: float = 0.0) -> float:
    f = float(val)
    return f if math.isfinite(f) else float(default)


def _require_pos(name: str, val: float) -> float:
    f = float(val)
    if not math.isfinite(f) or f <= 0.0:
        raise ValueError(f"{name} must be finite and > 0, got {val!r}")
    return f


def _require_nonneg(name: str, val: float) -> float:
    f = float(val)
    if not math.isfinite(f) or f < 0.0:
        raise ValueError(f"{name} must be finite and >= 0, got {val!r}")
    return f


def _require_prob(name: str, val: float, *, allow_one: bool = True) -> float:
    f = float(val)
    upper_ok = (f <= 1.0) if allow_one else (f < 1.0)
    if not math.isfinite(f) or f < 0.0 or not upper_ok:
        bracket = "[0, 1]" if allow_one else "[0, 1)"
        raise ValueError(f"{name} must be finite in {bracket}, got {val!r}")
    return f


# ---------------------------------------------------------------------------
# 1. Flashloan Provider Catalog & Cheapest-Sufficient-Liquidity Selector
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FlashProvider:
    """Immutable fee, gas-overhead, and liquidity specification for a flashloan source."""

    name: str
    display_name: str
    chain: str
    fee_bp: float
    available_liquidity_usd: float
    gas_overhead_usd: float = 0.0
    flash_accounting: bool = False
    active: bool = True
    deprecated: bool = False
    mechanism: str = ""
    notes: str = ""

    def __post_init__(self) -> None:
        _require_nonneg("fee_bp", self.fee_bp)
        if self.fee_bp >= BP_DIVISOR:
            raise ValueError(f"fee_bp must be < 10000, got {self.fee_bp}")
        if math.isnan(self.available_liquidity_usd) or self.available_liquidity_usd < 0.0:
            raise ValueError(
                f"available_liquidity_usd must be >= 0 or inf, got {self.available_liquidity_usd}"
            )
        _require_nonneg("gas_overhead_usd", self.gas_overhead_usd)

    @property
    def fee_rate(self) -> float:
        return self.fee_bp / BP_DIVISOR

    def total_cost_usd(self, borrow_usd: float) -> float:
        return float(borrow_usd) * self.fee_rate + self.gas_overhead_usd

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "display_name": self.display_name,
            "chain": self.chain,
            "fee_bp": float(self.fee_bp),
            "available_liquidity_usd": _json_float(self.available_liquidity_usd),
            "gas_overhead_usd": float(self.gas_overhead_usd),
            "flash_accounting": bool(self.flash_accounting),
            "active": bool(self.active),
            "deprecated": bool(self.deprecated),
            "mechanism": self.mechanism,
            "notes": self.notes,
        }


FLASH_PROVIDERS: Dict[str, FlashProvider] = {
    "uniswap_v4": FlashProvider(
        name="uniswap_v4",
        display_name="Uniswap V4 unlock() Flash Accounting",
        chain="evm",
        fee_bp=0.0,
        available_liquidity_usd=45_000_000.0,
        gas_overhead_usd=0.40,
        flash_accounting=True,
        active=True,
        deprecated=False,
        mechanism="PoolManager.unlock() EIP-1153 transient storage delta netting (0 bp)",
        notes="0-bp singleton flash accounting; minimal ERC-20 transfer gas overhead.",
    ),
    "balancer_v3": FlashProvider(
        name="balancer_v3",
        display_name="Balancer V3 Transient Vault",
        chain="evm",
        fee_bp=0.0,
        available_liquidity_usd=35_000_000.0,
        gas_overhead_usd=0.65,
        flash_accounting=True,
        active=True,
        deprecated=False,
        mechanism="Transient Vault unlock/settle (0 bp by design)",
        notes="Zero protocol flashloan fee across boosted and generalized pools.",
    ),
    "morpho_blue": FlashProvider(
        name="morpho_blue",
        display_name="Morpho Blue Singleton",
        chain="evm",
        fee_bp=0.0,
        available_liquidity_usd=50_000_000.0,
        gas_overhead_usd=0.75,
        flash_accounting=False,
        active=True,
        deprecated=False,
        mechanism="Singleton flashLoan() + onMorphoFlashLoan callback (0 bp)",
        notes="Deep aggregate multi-market liquidity; 0-bp fee.",
    ),
    "euler_v2": FlashProvider(
        name="euler_v2",
        display_name="Euler V2 / EVC Vault (0-bp)",
        chain="evm",
        fee_bp=0.0,
        available_liquidity_usd=20_000_000.0,
        gas_overhead_usd=0.90,
        flash_accounting=True,
        active=True,
        deprecated=False,
        mechanism="EVC batching + 0-bp ERC-3156 vault flashloan (modern 0-bp successor to dYdX)",
        notes="Zero-fee modular vault flash liquidity.",
    ),
    "solana_kamino": FlashProvider(
        name="solana_kamino",
        display_name="Solana Kamino Lend",
        chain="solana",
        fee_bp=0.0,
        available_liquidity_usd=25_000_000.0,
        gas_overhead_usd=0.01,
        flash_accounting=False,
        active=True,
        deprecated=False,
        mechanism="Instruction-introspected atomic flash borrow/repay (0 bp)",
        notes="Pairs with Jito atomic bundles on Solana.",
    ),
    "solana_marginfi": FlashProvider(
        name="solana_marginfi",
        display_name="Solana Marginfi",
        chain="solana",
        fee_bp=0.0,
        available_liquidity_usd=18_000_000.0,
        gas_overhead_usd=0.01,
        flash_accounting=False,
        active=True,
        deprecated=False,
        mechanism="Instruction-introspected atomic flash borrow/repay (0 bp)",
        notes="Pairs with Jito atomic bundles on Solana.",
    ),
    "aave_v3": FlashProvider(
        name="aave_v3",
        display_name="Aave V3",
        chain="evm",
        fee_bp=5.0,
        available_liquidity_usd=200_000_000.0,
        gas_overhead_usd=1.20,
        flash_accounting=False,
        active=True,
        deprecated=False,
        mechanism="flashLoanSimple() / flashLoan() (FLASHLOAN_PREMIUM_TOTAL = 5 bp)",
        notes="Deepest single-asset fallback liquidity; 5 bp fee raises tight-spread hurdle.",
    ),
    "uniswap_v3_5bp": FlashProvider(
        name="uniswap_v3_5bp",
        display_name="Uniswap V3 Flash (5 bp pool)",
        chain="evm",
        fee_bp=5.0,
        available_liquidity_usd=30_000_000.0,
        gas_overhead_usd=0.95,
        flash_accounting=False,
        active=True,
        deprecated=False,
        mechanism="IUniswapV3Pool.flash() paying 5 bp pool fee tier",
        notes="Useful fallback on 5 bp major pairs when 0-bp vaults lack depth.",
    ),
    "uniswap_v3_30bp": FlashProvider(
        name="uniswap_v3_30bp",
        display_name="Uniswap V3 Flash (30 bp pool)",
        chain="evm",
        fee_bp=30.0,
        available_liquidity_usd=15_000_000.0,
        gas_overhead_usd=0.95,
        flash_accounting=False,
        active=True,
        deprecated=False,
        mechanism="IUniswapV3Pool.flash() paying 30 bp pool fee tier",
        notes="Long-tail fallback only; 30 bp fee prohibits tight-spread arbs.",
    ),
    "dydx_solo_legacy": FlashProvider(
        name="dydx_solo_legacy",
        display_name="Legacy dYdX Solo Margin (DEPRECATED)",
        chain="ethereum_legacy",
        fee_bp=0.0,
        available_liquidity_usd=0.0,
        gas_overhead_usd=0.0,
        flash_accounting=False,
        active=False,
        deprecated=True,
        mechanism="Deprecated Nov 2021 close-only SoloMargin operate()",
        notes="Blocked from active simulation; use euler_v2 / morpho_blue / balancer_v3 / uniswap_v4.",
    ),
}


def resolve_flash_provider(provider: Union[str, FlashProvider]) -> FlashProvider:
    """Resolve a provider key or FlashProvider instance."""
    if isinstance(provider, FlashProvider):
        return provider
    key = str(provider).strip().lower()
    if key not in FLASH_PROVIDERS:
        raise KeyError(f"Unknown flashloan provider: {provider!r}")
    return FLASH_PROVIDERS[key]


def _provider_chain_compatible(provider: FlashProvider, chain: str) -> bool:
    if not provider.active or provider.deprecated:
        return False
    p_chain = provider.chain.lower()
    c_chain = chain.lower()
    if p_chain == c_chain:
        return True
    if p_chain == "evm" and c_chain in EVM_CHAINS:
        return True
    return False


@dataclass(frozen=True)
class ProviderSelection:
    """Result of atomic flashloan provider route selection."""

    selected: Optional[FlashProvider]
    borrow_usd: float
    chain: str
    total_provider_cost_usd: float
    fee_usd: float
    gas_overhead_usd: float
    candidates_evaluated: int
    reason: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "selected": None if self.selected is None else self.selected.to_dict(),
            "borrow_usd": float(self.borrow_usd),
            "chain": self.chain,
            "total_provider_cost_usd": float(self.total_provider_cost_usd),
            "fee_usd": float(self.fee_usd),
            "gas_overhead_usd": float(self.gas_overhead_usd),
            "candidates_evaluated": int(self.candidates_evaluated),
            "reason": self.reason,
        }


def _chain_gas_scale(chain: str) -> float:
    """Realistic EVM L1 vs L2/HyperEVM callback gas-overhead multiplier."""
    c = chain.strip().lower()
    if c in {"arbitrum", "optimism", "base", "polygon", "hyperevm", "intafaced"}:
        return 0.02
    return 1.0


def select_optimal_flash_provider(
    borrow_usd: float,
    *,
    chain: str = "ethereum",
    providers: Optional[Sequence[Union[str, FlashProvider]]] = None,
    gas_scale: Optional[float] = None,
) -> ProviderSelection:
    """Choose the cheapest active, chain-compatible flashloan provider with sufficient liquidity.

    Ranks feasible providers strictly by `borrow_usd * fee_rate + gas_overhead_usd * gas_scale`,
    tie-breaking deterministically by `(fee_bp, gas_overhead_usd, -available_liquidity_usd, name)`.
    """
    q = _require_nonneg("borrow_usd", borrow_usd)
    g_scale = _chain_gas_scale(chain) if gas_scale is None else _require_nonneg("gas_scale", gas_scale)

    pool_list = (
        [resolve_flash_provider(p) for p in providers]
        if providers is not None
        else list(FLASH_PROVIDERS.values())
    )

    feasible: List[Tuple[Tuple[float, float, float, float, str], FlashProvider, float, float]] = []
    n_compat = 0
    for prov in pool_list:
        if not _provider_chain_compatible(prov, chain):
            continue
        n_compat += 1
        if prov.available_liquidity_usd < q:
            continue
        fee_usd = q * prov.fee_rate
        gas_ov = prov.gas_overhead_usd * g_scale
        tot_cost = fee_usd + gas_ov
        sort_key = (tot_cost, prov.fee_bp, gas_ov, -prov.available_liquidity_usd, prov.name)
        feasible.append((sort_key, prov, fee_usd, gas_ov))

    if not feasible:
        reason = "no_compatible_active_provider" if n_compat == 0 else "insufficient_provider_liquidity"
        return ProviderSelection(
            selected=None,
            borrow_usd=q,
            chain=chain,
            total_provider_cost_usd=0.0,
            fee_usd=0.0,
            gas_overhead_usd=0.0,
            candidates_evaluated=len(pool_list),
            reason=reason,
        )

    feasible.sort(key=lambda item: item[0])
    _, best, best_fee, best_gas = feasible[0]
    return ProviderSelection(
        selected=best,
        borrow_usd=q,
        chain=chain,
        total_provider_cost_usd=best_fee + best_gas,
        fee_usd=best_fee,
        gas_overhead_usd=best_gas,
        candidates_evaluated=len(pool_list),
        reason="cheapest_sufficient_liquidity_provider",
    )


# ---------------------------------------------------------------------------
# 2. Builder-Tip & Execution-Channel EV Model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ExecutionChannelResult:
    """Expected net profit and MEV auction breakdown across execution channels."""

    channel: str
    gross_profit_usd: float
    gas_cost_usd: float
    l2_blob_fee_usd: float
    total_gas_usd: float
    pre_tip_surplus_usd: float
    builder_tip_usd: float
    effective_tip_ratio: float
    max_profitable_bid_usd: float
    n_competing_bidders: int
    win_probability: float
    revert_probability: float
    frontrun_probability: float
    expected_revert_loss_usd: float
    expected_frontrun_loss_usd: float
    conditional_win_net_usd: float
    expected_net_profit_usd: float
    executable: bool
    reject_reason: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "channel": self.channel,
            "gross_profit_usd": float(self.gross_profit_usd),
            "gas_cost_usd": float(self.gas_cost_usd),
            "l2_blob_fee_usd": float(self.l2_blob_fee_usd),
            "total_gas_usd": float(self.total_gas_usd),
            "pre_tip_surplus_usd": float(self.pre_tip_surplus_usd),
            "builder_tip_usd": float(self.builder_tip_usd),
            "effective_tip_ratio": float(self.effective_tip_ratio),
            "max_profitable_bid_usd": float(self.max_profitable_bid_usd),
            "n_competing_bidders": int(self.n_competing_bidders),
            "win_probability": float(self.win_probability),
            "revert_probability": float(self.revert_probability),
            "frontrun_probability": float(self.frontrun_probability),
            "expected_revert_loss_usd": float(self.expected_revert_loss_usd),
            "expected_frontrun_loss_usd": float(self.expected_frontrun_loss_usd),
            "conditional_win_net_usd": float(self.conditional_win_net_usd),
            "expected_net_profit_usd": float(self.expected_net_profit_usd),
            "executable": bool(self.executable),
            "reject_reason": self.reject_reason,
        }


def compute_execution_channel_ev(
    gross_profit_usd: float,
    gas_cost_usd: float,
    *,
    channel: str = CHANNEL_PRIVATE_BUNDLE,
    l2_blob_fee_usd: float = 0.0,
    builder_tip_share: Optional[float] = None,
    win_probability: Optional[float] = None,
    revert_gas_usd: Optional[float] = None,
    frontrun_prob: Optional[float] = None,
    sandwich_loss_usd: float = 0.0,
    mev_refund_share: float = 0.0,
    n_competing_bidders: int = 1,
    rival_surplus_usd: Optional[float] = None,
    min_profit_usd: float = 0.0,
) -> ExecutionChannelResult:
    """Compare execution EV across `public_mempool`, `private_bundle`, and `oev_auction`.

    Channel semantics:
      - `public_mempool`: exposes transaction to front-running (`frontrun_prob`) and PGA races;
        failed transactions burn `revert_gas_usd` on-chain (zero principal lost on atomic revert).
      - `private_bundle`: Flashbots / BuilderNet / Jito / MEV-Share; zero front-run risk and
        zero revert gas burn (`revert_gas_usd = 0.0`), paying equilibrium builder tip net of
        any `mev_refund_share`.
      - `oev_auction`: API3 / UMA Oval / Pyth Express Relay / RedStone OEV sealed-bid auction;
        zero revert gas burn, computes exact `max_profitable_bid_usd` and competitive N-bidder
        equilibrium bid `B*(N) = ((N - 1) / N) * S_pre` (or `rival_surplus_usd + 0.01` when
        asymmetric routing edge is supplied).
    """
    ch = str(channel).strip().lower()
    if ch not in VALID_CHANNELS:
        raise ValueError(f"channel must be one of {sorted(VALID_CHANNELS)}, got {channel!r}")
    gross = float(gross_profit_usd)
    if not math.isfinite(gross):
        raise ValueError(f"gross_profit_usd must be finite, got {gross_profit_usd!r}")
    g_exec = _require_nonneg("gas_cost_usd", gas_cost_usd)
    g_blob = _require_nonneg("l2_blob_fee_usd", l2_blob_fee_usd)
    sand_loss = _require_nonneg("sandwich_loss_usd", sandwich_loss_usd)
    refund = _require_prob("mev_refund_share", mev_refund_share, allow_one=False)
    min_prof = _require_nonneg("min_profit_usd", min_profit_usd)
    n_bid = int(n_competing_bidders)
    if n_bid < 1:
        raise ValueError(f"n_competing_bidders must be >= 1, got {n_competing_bidders}")
    if rival_surplus_usd is not None:
        _require_nonneg("rival_surplus_usd", rival_surplus_usd)

    total_gas = g_exec + g_blob
    pre_tip = gross - total_gas
    b_max = max(0.0, pre_tip - min_prof)

    if ch == CHANNEL_PUBLIC_MEMPOOL:
        p_fr = 0.35 if frontrun_prob is None else _require_prob("frontrun_prob", frontrun_prob, allow_one=False)
        w_raw = 0.25 if win_probability is None else _require_prob("win_probability", win_probability, allow_one=True)
        tau = 0.15 if builder_tip_share is None else _require_prob("builder_tip_share", builder_tip_share, allow_one=False)
        g_rev = (0.60 * total_gas) if revert_gas_usd is None else _require_nonneg("revert_gas_usd", revert_gas_usd)

        p_win = (1.0 - p_fr) * w_raw
        p_rev = 1.0 - p_win
        eff_tau = tau
        tip_usd = eff_tau * max(0.0, pre_tip)
        cond_win_net = pre_tip - tip_usd
        exp_rev_loss = p_rev * g_rev
        exp_fr_loss = p_fr * sand_loss
        exp_net = p_win * cond_win_net - exp_rev_loss - exp_fr_loss

    elif ch == CHANNEL_PRIVATE_BUNDLE:
        p_fr = 0.0 if frontrun_prob is None else _require_prob("frontrun_prob", frontrun_prob, allow_one=False)
        if builder_tip_share is None:
            tau = 0.70 if n_bid == 1 else min(0.95, (n_bid - 1.0) / float(n_bid))
        else:
            tau = _require_prob("builder_tip_share", builder_tip_share, allow_one=False)
        if win_probability is None:
            w_raw = 0.55 if n_bid == 1 else (1.0 / float(n_bid))
        else:
            w_raw = _require_prob("win_probability", win_probability, allow_one=True)
        g_rev = 0.0 if revert_gas_usd is None else _require_nonneg("revert_gas_usd", revert_gas_usd)

        p_win = (1.0 - p_fr) * w_raw
        p_rev = 1.0 - p_win
        eff_tau = tau * (1.0 - refund)
        tip_usd = eff_tau * max(0.0, pre_tip)
        cond_win_net = pre_tip - tip_usd
        exp_rev_loss = p_rev * g_rev
        exp_fr_loss = p_fr * sand_loss
        exp_net = p_win * cond_win_net - exp_rev_loss - exp_fr_loss

    else:  # CHANNEL_OEV_AUCTION
        p_fr = 0.0 if frontrun_prob is None else _require_prob("frontrun_prob", frontrun_prob, allow_one=False)
        g_rev = 0.0 if revert_gas_usd is None else _require_nonneg("revert_gas_usd", revert_gas_usd)

        if pre_tip <= 0.0:
            eff_tau = 0.0
            tip_usd = 0.0
            p_win = 0.0
            p_rev = 1.0
            cond_win_net = pre_tip
            exp_rev_loss = 0.0
            exp_fr_loss = 0.0
            exp_net = pre_tip
        elif rival_surplus_usd is not None and builder_tip_share is None:
            rival = float(rival_surplus_usd)
            if pre_tip > rival + 0.01:
                tip_usd = min(b_max, rival + 0.01)
                eff_tau = tip_usd / pre_tip
                w_raw = 1.0 if win_probability is None else _require_prob("win_probability", win_probability, allow_one=True)
            else:
                tip_usd = b_max
                eff_tau = tip_usd / pre_tip
                w_raw = 0.0 if win_probability is None else _require_prob("win_probability", win_probability, allow_one=True)
            p_win = (1.0 - p_fr) * w_raw
            p_rev = 1.0 - p_win
            cond_win_net = pre_tip - tip_usd
            exp_rev_loss = p_rev * g_rev
            exp_fr_loss = p_fr * sand_loss
            exp_net = p_win * cond_win_net - exp_rev_loss - exp_fr_loss
        else:
            if builder_tip_share is not None:
                tau = _require_prob("builder_tip_share", builder_tip_share, allow_one=False)
            else:
                # Symmetric N-bidder first-price Bayes-Nash equilibrium bid fraction (N - 1) / N
                tau = (float(n_bid) - 1.0) / float(n_bid)
            eff_tau = tau * (1.0 - refund)
            tip_usd = min(b_max, eff_tau * pre_tip) if b_max > 0.0 else 0.0
            eff_tau = (tip_usd / pre_tip) if pre_tip > 0.0 else 0.0
            if win_probability is None:
                w_raw = 1.0 / float(n_bid)
            else:
                w_raw = _require_prob("win_probability", win_probability, allow_one=True)
            p_win = (1.0 - p_fr) * w_raw
            p_rev = 1.0 - p_win
            cond_win_net = pre_tip - tip_usd
            exp_rev_loss = p_rev * g_rev
            exp_fr_loss = p_fr * sand_loss
            exp_net = p_win * cond_win_net - exp_rev_loss - exp_fr_loss

    if pre_tip <= 0.0:
        executable = False
        reason: Optional[str] = "gas_exceeds_gross_profit"
    elif exp_net <= min_prof or exp_net <= 0.0:
        executable = False
        if ch == CHANNEL_PUBLIC_MEMPOOL and (exp_rev_loss + exp_fr_loss) >= p_win * max(0.0, cond_win_net):
            reason = "public_mempool_revert_or_frontrun_dominated"
        else:
            reason = "mev_tip_or_competition_dominated"
    else:
        executable = True
        reason = None

    return ExecutionChannelResult(
        channel=ch,
        gross_profit_usd=gross,
        gas_cost_usd=g_exec,
        l2_blob_fee_usd=g_blob,
        total_gas_usd=total_gas,
        pre_tip_surplus_usd=pre_tip,
        builder_tip_usd=tip_usd,
        effective_tip_ratio=eff_tau,
        max_profitable_bid_usd=b_max,
        n_competing_bidders=n_bid,
        win_probability=p_win,
        revert_probability=p_rev,
        frontrun_probability=p_fr,
        expected_revert_loss_usd=exp_rev_loss,
        expected_frontrun_loss_usd=exp_fr_loss,
        conditional_win_net_usd=cond_win_net,
        expected_net_profit_usd=exp_net,
        executable=executable,
        reject_reason=reason,
    )


# ---------------------------------------------------------------------------
# Unified Opportunity Contract (shared across all 6 vectors)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class VectorOpportunity:
    """Normalized opportunity record emitted by all 6 flashloan vectors for ranking & replay."""

    opportunity_id: str
    vector: str
    chain: str
    provider_name: str
    provider_fee_bp: float
    channel: str
    flashloan_notional_usd: float
    required_margin_usd: float
    gross_profit_usd: float
    gas_cost_usd: float
    builder_tip_usd: float
    expected_revert_loss_usd: float
    expected_net_profit_usd: float
    tail_stress_loss_usd: float
    stress_adjusted_ev_usd: float
    daily_settled_notional_usd: float
    daily_expected_net_profit_usd: float
    capital_velocity_multiplier: float
    annualized_romc: float
    executable: bool
    reject_reason: Optional[str] = None
    metadata: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "opportunity_id": self.opportunity_id,
            "vector": self.vector,
            "chain": self.chain,
            "provider_name": self.provider_name,
            "provider_fee_bp": float(self.provider_fee_bp),
            "channel": self.channel,
            "flashloan_notional_usd": float(self.flashloan_notional_usd),
            "required_margin_usd": float(self.required_margin_usd),
            "gross_profit_usd": float(self.gross_profit_usd),
            "gas_cost_usd": float(self.gas_cost_usd),
            "builder_tip_usd": float(self.builder_tip_usd),
            "expected_revert_loss_usd": float(self.expected_revert_loss_usd),
            "expected_net_profit_usd": float(self.expected_net_profit_usd),
            "tail_stress_loss_usd": float(self.tail_stress_loss_usd),
            "stress_adjusted_ev_usd": float(self.stress_adjusted_ev_usd),
            "daily_settled_notional_usd": float(self.daily_settled_notional_usd),
            "daily_expected_net_profit_usd": float(self.daily_expected_net_profit_usd),
            "capital_velocity_multiplier": _json_float(self.capital_velocity_multiplier),
            "annualized_romc": _json_float(self.annualized_romc),
            "executable": bool(self.executable),
            "reject_reason": self.reject_reason,
            "metadata": dict(self.metadata) if self.metadata is not None else {},
        }


# ---------------------------------------------------------------------------
# Vector 1: 0-bp Multi-DEX Atomic Arbitrage & Convexity Routing
# ---------------------------------------------------------------------------


def _stableswap_invariant_d(x: float, y: float, amp_a: float) -> float:
    """Exact 2-token Curve StableSwap invariant D via Newton-Raphson (rel tol < 1e-14)."""
    s = x + y
    if s <= 0.0:
        return 0.0
    ann = 4.0 * amp_a  # A * n^n for n = 2
    d = s
    for _ in range(64):
        d_p = (d * d * d) / (4.0 * x * y)
        d_prev = d
        num = (ann * s + 2.0 * d_p) * d
        den = (ann - 1.0) * d + 3.0 * d_p
        d = num / den
        if abs(d - d_prev) <= 1e-14 * max(1.0, d):
            break
    return d


def _stableswap_y_given_x(x_new: float, d: float, amp_a: float) -> float:
    """Exact cancellation-free positive root y' of 2-token StableSwap invariant."""
    ann = 4.0 * amp_a
    b = x_new + (d / ann) - d
    c = (d * d * d) / (4.0 * ann * x_new)
    disc = math.sqrt(b * b + 4.0 * c)
    if b >= 0.0:
        return (2.0 * c) / (b + disc)
    return 0.5 * (-b + disc)


@dataclass(frozen=True)
class PoolSpec:
    """Unified DEX liquidity pool snapshot supporting CPMM, CLMM concentrated ticks, and StableSwap.

    Sign & unit conventions:
      - `reserve_quote` (`x`): quote USD reserve (CPMM / StableSwap) or active tick virtual quote.
      - `reserve_base` (`y`): base token reserve.
      - Spot price = Quote USD per 1 unit of Base.
      - `pool_type` in `{"cpmm", "clmm", "stableswap"}`.
    """

    pool_id: str
    venue: str
    chain: str
    base_token: str
    quote_token: str
    pool_type: str
    fee_bp: float
    reserve_quote: float = 0.0
    reserve_base: float = 0.0
    spot_price_override: Optional[float] = None
    price_lower: Optional[float] = None
    price_upper: Optional[float] = None
    clmm_liquidity_l: Optional[float] = None
    amp_a: float = 100.0
    max_input_usd: float = math.inf
    timestamp_ms: int = 0

    def __post_init__(self) -> None:
        ptype = str(self.pool_type).strip().lower()
        if ptype not in {"cpmm", "clmm", "stableswap"}:
            raise ValueError(f"pool_type must be 'cpmm', 'clmm', or 'stableswap', got {self.pool_type!r}")
        object.__setattr__(self, "pool_type", ptype)
        _require_nonneg("fee_bp", self.fee_bp)
        if self.fee_bp >= BP_DIVISOR:
            raise ValueError(f"fee_bp must be < 10000, got {self.fee_bp}")
        if math.isnan(self.max_input_usd) or self.max_input_usd < 0.0:
            raise ValueError(f"max_input_usd must be >= 0 or inf, got {self.max_input_usd}")

        if ptype == "clmm":
            if self.spot_price_override is None or self.price_lower is None or self.price_upper is None:
                raise ValueError("CLMM pool requires spot_price_override, price_lower, price_upper")
            p = _require_pos("spot_price_override", self.spot_price_override)
            pa = _require_pos("price_lower", self.price_lower)
            pb = _require_pos("price_upper", self.price_upper)
            if not (pa < p < pb):
                raise ValueError(f"CLMM requires price_lower ({pa}) < spot ({p}) < price_upper ({pb})")
            if self.clmm_liquidity_l is None:
                raise ValueError("CLMM pool requires clmm_liquidity_l > 0")
            liq_l = _require_pos("clmm_liquidity_l", self.clmm_liquidity_l)
            # Store virtual reserves for unified introspection
            object.__setattr__(self, "reserve_quote", liq_l * math.sqrt(p))
            object.__setattr__(self, "reserve_base", liq_l / math.sqrt(p))
        else:
            _require_pos("reserve_quote", self.reserve_quote)
            _require_pos("reserve_base", self.reserve_base)
            if ptype == "stableswap":
                _require_pos("amp_a", self.amp_a)

    @classmethod
    def cpmm(
        cls,
        pool_id: str,
        *,
        venue: str = "uniswap_v2",
        chain: str = "ethereum",
        base_token: str = "WETH",
        quote_token: str = "USDC",
        reserve_quote: float,
        reserve_base: float,
        fee_bp: float = 5.0,
        max_input_usd: float = math.inf,
        timestamp_ms: int = 0,
    ) -> "PoolSpec":
        return cls(
            pool_id=pool_id,
            venue=venue,
            chain=chain,
            base_token=base_token,
            quote_token=quote_token,
            pool_type="cpmm",
            fee_bp=fee_bp,
            reserve_quote=reserve_quote,
            reserve_base=reserve_base,
            max_input_usd=max_input_usd,
            timestamp_ms=timestamp_ms,
        )

    @classmethod
    def clmm(
        cls,
        pool_id: str,
        *,
        venue: str = "uniswap_v4",
        chain: str = "arbitrum",
        base_token: str = "WETH",
        quote_token: str = "USDC",
        spot_price: float,
        price_lower: float,
        price_upper: float,
        active_liquidity_usd: Optional[float] = None,
        liquidity_l: Optional[float] = None,
        fee_bp: float = 5.0,
        max_input_usd: float = math.inf,
        timestamp_ms: int = 0,
    ) -> "PoolSpec":
        p = _require_pos("spot_price", spot_price)
        pa = _require_pos("price_lower", price_lower)
        pb = _require_pos("price_upper", price_upper)
        if not (pa < p < pb):
            raise ValueError(f"CLMM requires price_lower < spot_price < price_upper")
        if liquidity_l is None:
            if active_liquidity_usd is None:
                raise ValueError("Provide either active_liquidity_usd or liquidity_l")
            tvl = _require_pos("active_liquidity_usd", active_liquidity_usd)
            denom = 2.0 * math.sqrt(p) - math.sqrt(pa) - (p / math.sqrt(pb))
            liq_l = tvl / denom
        else:
            liq_l = _require_pos("liquidity_l", liquidity_l)
        return cls(
            pool_id=pool_id,
            venue=venue,
            chain=chain,
            base_token=base_token,
            quote_token=quote_token,
            pool_type="clmm",
            fee_bp=fee_bp,
            spot_price_override=p,
            price_lower=pa,
            price_upper=pb,
            clmm_liquidity_l=liq_l,
            max_input_usd=max_input_usd,
            timestamp_ms=timestamp_ms,
        )

    @classmethod
    def stableswap(
        cls,
        pool_id: str,
        *,
        venue: str = "curve",
        chain: str = "ethereum",
        base_token: str = "USDT",
        quote_token: str = "USDC",
        reserve_quote: float,
        reserve_base: float,
        amp_a: float = 200.0,
        fee_bp: float = 1.0,
        max_input_usd: float = math.inf,
        timestamp_ms: int = 0,
    ) -> "PoolSpec":
        return cls(
            pool_id=pool_id,
            venue=venue,
            chain=chain,
            base_token=base_token,
            quote_token=quote_token,
            pool_type="stableswap",
            fee_bp=fee_bp,
            reserve_quote=reserve_quote,
            reserve_base=reserve_base,
            amp_a=amp_a,
            max_input_usd=max_input_usd,
            timestamp_ms=timestamp_ms,
        )

    @property
    def fee_rate(self) -> float:
        return self.fee_bp / BP_DIVISOR

    @property
    def gamma(self) -> float:
        return 1.0 - self.fee_rate

    @property
    def spot_price(self) -> float:
        """Zero-size pre-fee marginal price: Quote USD per 1 unit of Base."""
        if self.pool_type == "clmm":
            assert self.spot_price_override is not None
            return self.spot_price_override
        if self.pool_type == "cpmm":
            return self.reserve_quote / self.reserve_base
        # StableSwap exact marginal price -dx/dy at zero trade size
        x, y = self.reserve_quote, self.reserve_base
        d = _stableswap_invariant_d(x, y, self.amp_a)
        ann = 4.0 * self.amp_a
        d3_4 = (d * d * d) / 4.0
        num = ann + d3_4 / (x * y * y)
        den = ann + d3_4 / (x * x * y)
        return num / den

    def max_quote_in_active_range(self) -> float:
        if self.pool_type == "clmm":
            assert self.clmm_liquidity_l is not None
            assert self.spot_price_override is not None
            assert self.price_upper is not None
            dx_tick = self.clmm_liquidity_l * (math.sqrt(self.price_upper) - math.sqrt(self.spot_price_override)) / self.gamma
            return min(dx_tick, self.max_input_usd)
        return self.max_input_usd

    def max_base_in_active_range(self) -> float:
        if self.pool_type == "clmm":
            assert self.clmm_liquidity_l is not None
            assert self.spot_price_override is not None
            assert self.price_lower is not None
            dy_tick = self.clmm_liquidity_l * (1.0 / math.sqrt(self.price_lower) - 1.0 / math.sqrt(self.spot_price_override)) / self.gamma
            return dy_tick
        return math.inf

    def swap_quote_to_base(self, amount_quote_in: float) -> float:
        """Exact Base output for Quote input `amount_quote_in >= 0`."""
        dx = _require_nonneg("amount_quote_in", amount_quote_in)
        if dx == 0.0:
            return 0.0
        if self.pool_type == "cpmm":
            dx_eff = self.gamma * dx
            return (dx_eff * self.reserve_base) / (self.reserve_quote + dx_eff)
        if self.pool_type == "clmm":
            max_dx = self.max_quote_in_active_range()
            dx_used = min(dx, max_dx)
            dx_eff = self.gamma * dx_used
            return (dx_eff * self.reserve_base) / (self.reserve_quote + dx_eff)
        # StableSwap
        d = _stableswap_invariant_d(self.reserve_quote, self.reserve_base, self.amp_a)
        y_new = _stableswap_y_given_x(self.reserve_quote + dx, d, self.amp_a)
        raw_out = max(0.0, self.reserve_base - y_new)
        return self.gamma * raw_out

    def swap_base_to_quote(self, amount_base_in: float) -> float:
        """Exact Quote output for Base input `amount_base_in >= 0`."""
        dy = _require_nonneg("amount_base_in", amount_base_in)
        if dy == 0.0:
            return 0.0
        if self.pool_type == "cpmm":
            dy_eff = self.gamma * dy
            return (dy_eff * self.reserve_quote) / (self.reserve_base + dy_eff)
        if self.pool_type == "clmm":
            max_dy = self.max_base_in_active_range()
            dy_used = min(dy, max_dy)
            dy_eff = self.gamma * dy_used
            return (dy_eff * self.reserve_quote) / (self.reserve_base + dy_eff)
        # StableSwap (symmetric in x and y)
        d = _stableswap_invariant_d(self.reserve_quote, self.reserve_base, self.amp_a)
        x_new = _stableswap_y_given_x(self.reserve_base + dy, d, self.amp_a)
        raw_out = max(0.0, self.reserve_quote - x_new)
        return self.gamma * raw_out


@dataclass(frozen=True)
class AtomicDexArbResult:
    """Complete Vector 1 evaluation: 0-bp multi-DEX atomic arb & convexity routing."""

    opportunity_id: str
    buy_pool_id: str
    sell_pool_id: str
    buy_pool_type: str
    sell_pool_type: str
    chain: str
    provider_name: str
    provider_fee_bp: float
    optimal_borrow_usd: float
    unconstrained_borrow_usd: float
    was_capped: bool
    amount_base_bought: float
    amount_quote_returned: float
    spot_price_buy: float
    spot_price_sell: float
    gross_spread_bp: float
    price_impact_buy_bp: float
    price_impact_sell_bp: float
    dex_fees_usd: float
    flashloan_fee_usd: float
    gross_profit_usd: float
    gas_cost_usd: float
    l2_blob_fee_usd: float
    builder_tip_usd: float
    expected_revert_loss_usd: float
    expected_net_profit_usd: float
    required_margin_usd: float
    annualized_romc: float
    channel_result: ExecutionChannelResult
    executable: bool
    reject_reason: Optional[str] = None

    def to_opportunity(
        self,
        *,
        expected_daily_fills: float = 1.0,
    ) -> VectorOpportunity:
        daily_net = self.expected_net_profit_usd * expected_daily_fills
        daily_notional = self.optimal_borrow_usd * expected_daily_fills
        cvm = daily_notional / self.required_margin_usd if self.required_margin_usd > 0.0 else 0.0
        romc = (daily_net * DAYS_PER_YEAR) / self.required_margin_usd if self.required_margin_usd > 0.0 else 0.0
        # Atomic flashloan tail stress = worst-case failed gas burn (zero principal risk)
        stress_loss = self.gas_cost_usd + self.l2_blob_fee_usd
        stress_ev = self.expected_net_profit_usd - 0.10 * self.expected_revert_loss_usd
        return VectorOpportunity(
            opportunity_id=self.opportunity_id,
            vector=VECTOR_1_DEX_ARB,
            chain=self.chain,
            provider_name=self.provider_name,
            provider_fee_bp=self.provider_fee_bp,
            channel=self.channel_result.channel,
            flashloan_notional_usd=self.optimal_borrow_usd,
            required_margin_usd=self.required_margin_usd,
            gross_profit_usd=self.gross_profit_usd,
            gas_cost_usd=self.gas_cost_usd + self.l2_blob_fee_usd,
            builder_tip_usd=self.builder_tip_usd,
            expected_revert_loss_usd=self.expected_revert_loss_usd,
            expected_net_profit_usd=self.expected_net_profit_usd,
            tail_stress_loss_usd=stress_loss,
            stress_adjusted_ev_usd=stress_ev,
            daily_settled_notional_usd=daily_notional,
            daily_expected_net_profit_usd=daily_net,
            capital_velocity_multiplier=cvm,
            annualized_romc=romc,
            executable=self.executable,
            reject_reason=self.reject_reason,
            metadata={
                "buy_pool_id": self.buy_pool_id,
                "sell_pool_id": self.sell_pool_id,
                "buy_pool_type": self.buy_pool_type,
                "sell_pool_type": self.sell_pool_type,
                "gross_spread_bp": float(self.gross_spread_bp),
            },
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "opportunity_id": self.opportunity_id,
            "vector": VECTOR_1_DEX_ARB,
            "buy_pool_id": self.buy_pool_id,
            "sell_pool_id": self.sell_pool_id,
            "buy_pool_type": self.buy_pool_type,
            "sell_pool_type": self.sell_pool_type,
            "chain": self.chain,
            "provider_name": self.provider_name,
            "provider_fee_bp": float(self.provider_fee_bp),
            "optimal_borrow_usd": float(self.optimal_borrow_usd),
            "unconstrained_borrow_usd": float(self.unconstrained_borrow_usd),
            "was_capped": bool(self.was_capped),
            "amount_base_bought": float(self.amount_base_bought),
            "amount_quote_returned": float(self.amount_quote_returned),
            "spot_price_buy": float(self.spot_price_buy),
            "spot_price_sell": float(self.spot_price_sell),
            "gross_spread_bp": float(self.gross_spread_bp),
            "price_impact_buy_bp": float(self.price_impact_buy_bp),
            "price_impact_sell_bp": float(self.price_impact_sell_bp),
            "dex_fees_usd": float(self.dex_fees_usd),
            "flashloan_fee_usd": float(self.flashloan_fee_usd),
            "gross_profit_usd": float(self.gross_profit_usd),
            "gas_cost_usd": float(self.gas_cost_usd),
            "l2_blob_fee_usd": float(self.l2_blob_fee_usd),
            "builder_tip_usd": float(self.builder_tip_usd),
            "expected_revert_loss_usd": float(self.expected_revert_loss_usd),
            "expected_net_profit_usd": float(self.expected_net_profit_usd),
            "required_margin_usd": float(self.required_margin_usd),
            "annualized_romc": _json_float(self.annualized_romc),
            "channel_result": self.channel_result.to_dict(),
            "executable": bool(self.executable),
            "reject_reason": self.reject_reason,
        }


def _cpmm_closed_form_optimal_borrow(
    pool_buy: PoolSpec,
    pool_sell: PoolSpec,
    fee_rate: float,
) -> float:
    """Exact cancellation-free closed-form maximizer q* of Pi_gross(q) for CPMM -> CPMM."""
    x1, y1, g1 = pool_buy.reserve_quote, pool_buy.reserve_base, pool_buy.gamma
    x2, y2, g2 = pool_sell.reserve_quote, pool_sell.reserve_base, pool_sell.gamma
    ratio = (g1 * g2 / (1.0 + fee_rate)) * (y1 / x1) * (x2 / y2)
    if ratio <= 1.0:
        return 0.0
    sqrt_r_minus_1 = (ratio - 1.0) / (math.sqrt(ratio) + 1.0)
    return (x1 * sqrt_r_minus_1) / (g1 * (1.0 + g2 * (y1 / y2)))


def _convex_optimize_borrow(
    gross_fn: Callable[[float], float],
    upper_bound: float,
) -> float:
    """Exact bounded convex optimization using log-bracket probe + scipy Brent refinement."""
    if not math.isfinite(upper_bound) or upper_bound <= 0.0:
        return 0.0

    # Check positive initial slope at micro probe
    eps = max(1e-6, upper_bound * 1e-9)
    if gross_fn(eps) <= 0.0:
        return 0.0

    # Find unimodal bracket via geometric expansion
    probes = [upper_bound * (0.5 ** k) for k in range(30, -1, -1)]
    probes = sorted({p for p in probes if 0.0 < p <= upper_bound})
    vals = [gross_fn(p) for p in probes]
    best_i = int(np.argmax(vals))

    lo = 0.0 if best_i == 0 else probes[best_i - 1]
    hi = upper_bound if best_i == len(probes) - 1 else probes[best_i + 1]

    res = minimize_scalar(
        lambda q: -gross_fn(float(q)),
        bounds=(lo, hi),
        method="bounded",
        options={"xatol": max(1e-10, upper_bound * 1e-12), "maxiter": 200},
    )
    q_cand = float(res.x)
    v_cand = gross_fn(q_cand)
    v_hi = gross_fn(upper_bound)
    if v_hi >= v_cand:
        return upper_bound
    if vals[best_i] > v_cand:
        return probes[best_i]
    return max(0.0, q_cand)


def evaluate_atomic_dex_arb(
    pool_buy: PoolSpec,
    pool_sell: PoolSpec,
    *,
    provider: Optional[Union[str, FlashProvider]] = None,
    providers: Optional[Sequence[Union[str, FlashProvider]]] = None,
    gas_cost_usd: float = 0.50,
    l2_blob_fee_usd: float = 0.0,
    channel: str = CHANNEL_PRIVATE_BUNDLE,
    builder_tip_share: Optional[float] = None,
    win_probability: Optional[float] = None,
    revert_gas_usd: Optional[float] = None,
    frontrun_prob: Optional[float] = None,
    sandwich_loss_usd: float = 0.0,
    n_competing_bidders: int = 1,
    borrow_usd: Optional[float] = None,
    max_borrow_usd: Optional[float] = None,
    gas_margin_buffer_usd: float = 250.0,
    expected_daily_fills: float = 4.0,
    min_profit_usd: float = 0.0,
    opportunity_id: Optional[str] = None,
) -> AtomicDexArbResult:
    """Evaluate Vector 1: 0-bp multi-DEX atomic arbitrage across CPMM, CLMM, and StableSwap pools."""
    _require_nonneg("gas_cost_usd", gas_cost_usd)
    _require_nonneg("l2_blob_fee_usd", l2_blob_fee_usd)
    _require_pos("gas_margin_buffer_usd", gas_margin_buffer_usd)
    _require_pos("expected_daily_fills", expected_daily_fills)

    op_id = opportunity_id or f"V1:{pool_buy.chain}:{pool_buy.pool_id}->{pool_sell.pool_id}"
    p_buy = pool_buy.spot_price
    p_sell = pool_sell.spot_price
    gross_spread_bp = ((p_sell / p_buy) - 1.0) * BP_DIVISOR

    def _reject(
        reason: str,
        prov_name: str = "none",
        prov_fee_bp: float = 0.0,
        q_val: float = 0.0,
        q_uncon: float = 0.0,
        capped: bool = False,
        dy: float = 0.0,
        dx_out: float = 0.0,
        imp_buy: float = 0.0,
        imp_sell: float = 0.0,
        dex_fees: float = 0.0,
        fl_fee: float = 0.0,
        gross_pnl: float = 0.0,
        ch_res: Optional[ExecutionChannelResult] = None,
    ) -> AtomicDexArbResult:
        eff_ch = ch_res or compute_execution_channel_ev(
            gross_pnl,
            gas_cost_usd,
            channel=channel,
            l2_blob_fee_usd=l2_blob_fee_usd,
            builder_tip_share=builder_tip_share,
            win_probability=win_probability,
            revert_gas_usd=revert_gas_usd,
            frontrun_prob=frontrun_prob,
            sandwich_loss_usd=sandwich_loss_usd,
            n_competing_bidders=n_competing_bidders,
            min_profit_usd=min_profit_usd,
        )
        req_margin = max(gas_margin_buffer_usd, gas_cost_usd + l2_blob_fee_usd)
        romc = (eff_ch.expected_net_profit_usd * expected_daily_fills * DAYS_PER_YEAR) / req_margin
        return AtomicDexArbResult(
            opportunity_id=op_id,
            buy_pool_id=pool_buy.pool_id,
            sell_pool_id=pool_sell.pool_id,
            buy_pool_type=pool_buy.pool_type,
            sell_pool_type=pool_sell.pool_type,
            chain=pool_buy.chain,
            provider_name=prov_name,
            provider_fee_bp=prov_fee_bp,
            optimal_borrow_usd=q_val,
            unconstrained_borrow_usd=q_uncon,
            was_capped=capped,
            amount_base_bought=dy,
            amount_quote_returned=dx_out,
            spot_price_buy=p_buy,
            spot_price_sell=p_sell,
            gross_spread_bp=gross_spread_bp,
            price_impact_buy_bp=imp_buy,
            price_impact_sell_bp=imp_sell,
            dex_fees_usd=dex_fees,
            flashloan_fee_usd=fl_fee,
            gross_profit_usd=gross_pnl,
            gas_cost_usd=eff_ch.gas_cost_usd,
            l2_blob_fee_usd=l2_blob_fee_usd,
            builder_tip_usd=eff_ch.builder_tip_usd,
            expected_revert_loss_usd=eff_ch.expected_revert_loss_usd,
            expected_net_profit_usd=eff_ch.expected_net_profit_usd,
            required_margin_usd=req_margin,
            annualized_romc=romc,
            channel_result=eff_ch,
            executable=False,
            reject_reason=reason,
        )

    if pool_buy.pool_id == pool_sell.pool_id:
        return _reject("identical_pool")
    if pool_buy.chain != pool_sell.chain:
        return _reject("cross_chain_not_atomic")
    if pool_buy.base_token != pool_sell.base_token or pool_buy.quote_token != pool_sell.quote_token:
        return _reject("token_pair_mismatch")

    # Resolve candidate provider(s)
    if provider is not None:
        prov = resolve_flash_provider(provider)
        if prov.deprecated or not prov.active:
            return _reject("provider_deprecated", prov_name=prov.name, prov_fee_bp=prov.fee_bp)
        if not _provider_chain_compatible(prov, pool_buy.chain):
            return _reject("provider_chain_incompatible", prov_name=prov.name, prov_fee_bp=prov.fee_bp)
        candidate_providers = [prov]
    else:
        raw_list = (
            [resolve_flash_provider(p) for p in providers]
            if providers is not None
            else list(FLASH_PROVIDERS.values())
        )
        candidate_providers = [p for p in raw_list if _provider_chain_compatible(p, pool_buy.chain)]
        if not candidate_providers:
            return _reject("no_compatible_active_provider")

    caller_cap = math.inf if max_borrow_usd is None else _require_nonneg("max_borrow_usd", max_borrow_usd)
    best_tuple: Optional[Tuple[Tuple[float, float, str], AtomicDexArbResult]] = None

    for prov in candidate_providers:
        phi = prov.fee_rate
        # Determine pool-side upper search limit for unconstrained optimum
        buy_active_cap = pool_buy.max_quote_in_active_range()
        # For CLMM sell tick boundary, translate max base sellable into conservative quote bound
        sell_base_cap = pool_sell.max_base_in_active_range()
        if math.isfinite(sell_base_cap) and pool_buy.pool_type == "clmm":
            # Exact quote input on pool_buy yielding dy = sell_base_cap
            if sell_base_cap < pool_buy.reserve_base:
                q_for_sell_cap = (pool_buy.reserve_quote * sell_base_cap) / (
                    pool_buy.gamma * (pool_buy.reserve_base - sell_base_cap)
                )
            else:
                q_for_sell_cap = buy_active_cap
            domain_cap = min(buy_active_cap, q_for_sell_cap)
        elif math.isfinite(sell_base_cap):
            if sell_base_cap < pool_buy.reserve_base:
                q_for_sell_cap = (pool_buy.reserve_quote * sell_base_cap) / (
                    pool_buy.gamma * (pool_buy.reserve_base - sell_base_cap)
                )
                domain_cap = min(buy_active_cap, q_for_sell_cap)
            else:
                domain_cap = buy_active_cap
        else:
            domain_cap = buy_active_cap

        # Finite search horizon when pool_buy is unbounded
        search_upper = (
            domain_cap
            if math.isfinite(domain_cap)
            else max(10.0 * pool_buy.reserve_quote, 10.0 * pool_sell.reserve_quote)
        )

        def _gross_profit(q: float) -> float:
            dy_q = pool_buy.swap_quote_to_base(q)
            dx_ret = pool_sell.swap_base_to_quote(dy_q)
            return dx_ret - (1.0 + phi) * q

        if borrow_usd is not None:
            q_uncon = _require_nonneg("borrow_usd", borrow_usd)
        elif pool_buy.pool_type == "cpmm" and pool_sell.pool_type == "cpmm":
            q_uncon = _cpmm_closed_form_optimal_borrow(pool_buy, pool_sell, phi)
        else:
            # Check zero-size post-fee price ratio first
            zero_ratio = (pool_buy.gamma * pool_sell.gamma / (1.0 + phi)) * (p_sell / p_buy)
            if zero_ratio <= 1.0:
                q_uncon = 0.0
            else:
                q_uncon = _convex_optimize_borrow(_gross_profit, search_upper)

        hard_cap = min(prov.available_liquidity_usd, pool_buy.max_input_usd, domain_cap, caller_cap)
        was_capped = q_uncon > hard_cap
        q_opt = float(min(q_uncon, hard_cap))

        if q_opt <= 0.0:
            res_cand = _reject("no_positive_gross_spread", prov_name=prov.name, prov_fee_bp=prov.fee_bp)
        else:
            dy = pool_buy.swap_quote_to_base(q_opt)
            dx_out = pool_sell.swap_base_to_quote(dy)
            fl_fee_usd = q_opt * phi
            gross_pnl = dx_out - q_opt - fl_fee_usd

            # Effective price impacts relative to post-fee zero-size price
            eff_buy_rate = (dy / q_opt) if q_opt > 0.0 else 0.0
            zero_buy_rate = pool_buy.gamma / p_buy
            imp_buy_bp = max(0.0, (1.0 - eff_buy_rate / zero_buy_rate)) * BP_DIVISOR if zero_buy_rate > 0.0 else 0.0

            eff_sell_rate = (dx_out / dy) if dy > 0.0 else 0.0
            zero_sell_rate = pool_sell.gamma * p_sell
            imp_sell_bp = max(0.0, (1.0 - eff_sell_rate / zero_sell_rate)) * BP_DIVISOR if zero_sell_rate > 0.0 else 0.0

            dex_fees_usd = q_opt * pool_buy.fee_rate + (dy * p_sell) * pool_sell.fee_rate

            # Add chain-scaled provider gas overhead (Uniswap V4 flash accounting has lowest overhead)
            eff_gas_usd = gas_cost_usd + prov.gas_overhead_usd * _chain_gas_scale(pool_buy.chain)
            ch_res = compute_execution_channel_ev(
                gross_pnl,
                eff_gas_usd,
                channel=channel,
                l2_blob_fee_usd=l2_blob_fee_usd,
                builder_tip_share=builder_tip_share,
                win_probability=win_probability,
                revert_gas_usd=revert_gas_usd,
                frontrun_prob=frontrun_prob,
                sandwich_loss_usd=sandwich_loss_usd,
                n_competing_bidders=n_competing_bidders,
                min_profit_usd=min_profit_usd,
            )

            req_margin = max(gas_margin_buffer_usd, eff_gas_usd + l2_blob_fee_usd)
            romc = (ch_res.expected_net_profit_usd * expected_daily_fills * DAYS_PER_YEAR) / req_margin

            if gross_pnl <= 0.0:
                res_cand = _reject(
                    "negative_gross_after_fees",
                    prov_name=prov.name,
                    prov_fee_bp=prov.fee_bp,
                    q_val=q_opt,
                    q_uncon=q_uncon,
                    capped=was_capped,
                    dy=dy,
                    dx_out=dx_out,
                    imp_buy=imp_buy_bp,
                    imp_sell=imp_sell_bp,
                    dex_fees=dex_fees_usd,
                    fl_fee=fl_fee_usd,
                    gross_pnl=gross_pnl,
                    ch_res=ch_res,
                )
            elif not ch_res.executable:
                res_cand = _reject(
                    ch_res.reject_reason or "unprofitable_after_channel_friction",
                    prov_name=prov.name,
                    prov_fee_bp=prov.fee_bp,
                    q_val=q_opt,
                    q_uncon=q_uncon,
                    capped=was_capped,
                    dy=dy,
                    dx_out=dx_out,
                    imp_buy=imp_buy_bp,
                    imp_sell=imp_sell_bp,
                    dex_fees=dex_fees_usd,
                    fl_fee=fl_fee_usd,
                    gross_pnl=gross_pnl,
                    ch_res=ch_res,
                )
            else:
                res_cand = AtomicDexArbResult(
                    opportunity_id=op_id,
                    buy_pool_id=pool_buy.pool_id,
                    sell_pool_id=pool_sell.pool_id,
                    buy_pool_type=pool_buy.pool_type,
                    sell_pool_type=pool_sell.pool_type,
                    chain=pool_buy.chain,
                    provider_name=prov.name,
                    provider_fee_bp=prov.fee_bp,
                    optimal_borrow_usd=q_opt,
                    unconstrained_borrow_usd=q_uncon,
                    was_capped=was_capped,
                    amount_base_bought=dy,
                    amount_quote_returned=dx_out,
                    spot_price_buy=p_buy,
                    spot_price_sell=p_sell,
                    gross_spread_bp=gross_spread_bp,
                    price_impact_buy_bp=imp_buy_bp,
                    price_impact_sell_bp=imp_sell_bp,
                    dex_fees_usd=dex_fees_usd,
                    flashloan_fee_usd=fl_fee_usd,
                    gross_profit_usd=gross_pnl,
                    gas_cost_usd=eff_gas_usd,
                    l2_blob_fee_usd=l2_blob_fee_usd,
                    builder_tip_usd=ch_res.builder_tip_usd,
                    expected_revert_loss_usd=ch_res.expected_revert_loss_usd,
                    expected_net_profit_usd=ch_res.expected_net_profit_usd,
                    required_margin_usd=req_margin,
                    annualized_romc=romc,
                    channel_result=ch_res,
                    executable=True,
                    reject_reason=None,
                )

        rank_key = (
            1.0 if res_cand.executable else 0.0,
            res_cand.expected_net_profit_usd,
            -prov.fee_bp,
        )
        if best_tuple is None or (rank_key, prov.name) > (best_tuple[0], best_tuple[1].provider_name):
            # Prefer higher executable/profit, lower fee, deterministic alphabetical name on exact tie
            if best_tuple is None or rank_key > best_tuple[0] or (
                rank_key == best_tuple[0] and prov.name < best_tuple[1].provider_name
            ):
                best_tuple = (rank_key, res_cand)

    assert best_tuple is not None
    return best_tuple[1]


# ---------------------------------------------------------------------------
# Vector 2: Zero-Capital DeFi Liquidation & Causal OEV Bidding
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OevLiquidationFlashResult:
    """Complete Vector 2 evaluation: flashloan liquidation + DEX/Perp unwind + OEV auction."""

    opportunity_id: str
    chain: str
    protocol: str
    provider_name: str
    provider_fee_bp: float
    unwind_route: str  # "dex" | "cex_perp"
    health_factor: float
    close_factor_applied: float
    optimal_repay_usd: float
    max_feasible_repay_usd: float
    seized_collateral_usd: float
    liquidation_bonus_bp: float
    unwind_slippage_bp: float
    unwind_cost_usd: float
    hedge_latency_risk_usd: float
    flashloan_fee_usd: float
    gross_profit_usd: float
    gas_cost_usd: float
    l2_blob_fee_usd: float
    max_profitable_oev_bid_usd: float
    optimal_oev_bid_usd: float
    n_competing_bidders: int
    expected_net_profit_usd: float
    conditional_win_net_usd: float
    required_margin_usd: float
    annualized_romc: float
    dex_unwind_net_usd: float
    cex_perp_unwind_net_usd: float
    channel_result: ExecutionChannelResult
    executable: bool
    reject_reason: Optional[str] = None

    def to_opportunity(
        self,
        *,
        expected_daily_fills: float = 1.0,
    ) -> VectorOpportunity:
        daily_net = self.expected_net_profit_usd * expected_daily_fills
        daily_notional = self.optimal_repay_usd * expected_daily_fills
        cvm = daily_notional / self.required_margin_usd if self.required_margin_usd > 0.0 else 0.0
        romc = (daily_net * DAYS_PER_YEAR) / self.required_margin_usd if self.required_margin_usd > 0.0 else 0.0
        stress_loss = (
            self.gas_cost_usd + self.l2_blob_fee_usd + 3.0 * self.hedge_latency_risk_usd
        )
        stress_ev = self.expected_net_profit_usd - 0.10 * self.hedge_latency_risk_usd
        return VectorOpportunity(
            opportunity_id=self.opportunity_id,
            vector=VECTOR_2_OEV_LIQ,
            chain=self.chain,
            provider_name=self.provider_name,
            provider_fee_bp=self.provider_fee_bp,
            channel=self.channel_result.channel,
            flashloan_notional_usd=self.optimal_repay_usd,
            required_margin_usd=self.required_margin_usd,
            gross_profit_usd=self.gross_profit_usd,
            gas_cost_usd=self.gas_cost_usd + self.l2_blob_fee_usd,
            builder_tip_usd=self.optimal_oev_bid_usd,
            expected_revert_loss_usd=self.channel_result.expected_revert_loss_usd,
            expected_net_profit_usd=self.expected_net_profit_usd,
            tail_stress_loss_usd=stress_loss,
            stress_adjusted_ev_usd=stress_ev,
            daily_settled_notional_usd=daily_notional,
            daily_expected_net_profit_usd=daily_net,
            capital_velocity_multiplier=cvm,
            annualized_romc=romc,
            executable=self.executable,
            reject_reason=self.reject_reason,
            metadata={
                "protocol": self.protocol,
                "health_factor": _json_float(self.health_factor),
                "unwind_route": self.unwind_route,
                "max_profitable_oev_bid_usd": float(self.max_profitable_oev_bid_usd),
                "n_competing_bidders": int(self.n_competing_bidders),
            },
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "opportunity_id": self.opportunity_id,
            "vector": VECTOR_2_OEV_LIQ,
            "chain": self.chain,
            "protocol": self.protocol,
            "provider_name": self.provider_name,
            "provider_fee_bp": float(self.provider_fee_bp),
            "unwind_route": self.unwind_route,
            "health_factor": _json_float(self.health_factor),
            "close_factor_applied": float(self.close_factor_applied),
            "optimal_repay_usd": float(self.optimal_repay_usd),
            "max_feasible_repay_usd": float(self.max_feasible_repay_usd),
            "seized_collateral_usd": float(self.seized_collateral_usd),
            "liquidation_bonus_bp": float(self.liquidation_bonus_bp),
            "unwind_slippage_bp": float(self.unwind_slippage_bp),
            "unwind_cost_usd": float(self.unwind_cost_usd),
            "hedge_latency_risk_usd": float(self.hedge_latency_risk_usd),
            "flashloan_fee_usd": float(self.flashloan_fee_usd),
            "gross_profit_usd": float(self.gross_profit_usd),
            "gas_cost_usd": float(self.gas_cost_usd),
            "l2_blob_fee_usd": float(self.l2_blob_fee_usd),
            "max_profitable_oev_bid_usd": float(self.max_profitable_oev_bid_usd),
            "optimal_oev_bid_usd": float(self.optimal_oev_bid_usd),
            "n_competing_bidders": int(self.n_competing_bidders),
            "expected_net_profit_usd": float(self.expected_net_profit_usd),
            "conditional_win_net_usd": float(self.conditional_win_net_usd),
            "required_margin_usd": float(self.required_margin_usd),
            "annualized_romc": _json_float(self.annualized_romc),
            "dex_unwind_net_usd": float(self.dex_unwind_net_usd),
            "cex_perp_unwind_net_usd": float(self.cex_perp_unwind_net_usd),
            "channel_result": self.channel_result.to_dict(),
            "executable": bool(self.executable),
            "reject_reason": self.reject_reason,
        }


def evaluate_oev_liquidation_flash(
    *,
    collateral_usd: float,
    debt_usd: float,
    liquidation_threshold: float,
    liquidation_bonus_bp: float = 500.0,
    close_factor_std: float = 0.50,
    close_factor_deep: float = 1.00,
    deep_hf_threshold: float = 0.95,
    protocol_liquidation_fee_frac: float = 0.0,
    market_to_oracle_col_ratio: float = 1.0,
    unwind_mode: str = "auto",  # "dex" | "cex_perp" | "auto"
    dex_pool_depth_usd: float = 4_000_000.0,
    dex_fee_bp: float = 5.0,
    perp_fee_bp: float = HL_PERP_TAKER_BP,
    perp_slippage_bp_per_100k: float = 2.0,
    perp_leverage: float = 5.0,
    hedge_latency_s: float = 0.50,
    collateral_vol_ann: float = 0.80,
    provider: Optional[Union[str, FlashProvider]] = None,
    chain: str = "arbitrum",
    protocol: str = "aave_v3",
    gas_cost_usd: float = 0.40,
    l2_blob_fee_usd: float = 0.05,
    channel: str = CHANNEL_OEV_AUCTION,
    n_competing_bidders: int = 5,
    rival_surplus_usd: Optional[float] = None,
    builder_tip_share: Optional[float] = None,
    win_probability: Optional[float] = None,
    revert_gas_usd: Optional[float] = None,
    gas_margin_buffer_usd: float = 250.0,
    expected_daily_fills: float = 1.0,
    min_profit_usd: float = 0.0,
    opportunity_id: Optional[str] = None,
) -> OevLiquidationFlashResult:
    """Evaluate Vector 2: Zero-capital DeFi flashloan liquidation & competitive OEV auction."""
    col_usd = _require_nonneg("collateral_usd", collateral_usd)
    dbt_usd = _require_nonneg("debt_usd", debt_usd)
    lt = _require_prob("liquidation_threshold", liquidation_threshold, allow_one=True)
    if lt <= 0.0:
        raise ValueError("liquidation_threshold must be > 0")
    bonus_bp = _require_nonneg("liquidation_bonus_bp", liquidation_bonus_bp)
    cf_std = _require_prob("close_factor_std", close_factor_std, allow_one=True)
    cf_deep = _require_prob("close_factor_deep", close_factor_deep, allow_one=True)
    if cf_std <= 0.0 or cf_deep < cf_std:
        raise ValueError("close_factor_std must be > 0 and close_factor_deep >= close_factor_std")
    deep_hf = _require_prob("deep_hf_threshold", deep_hf_threshold, allow_one=True)
    proto_fee = _require_prob("protocol_liquidation_fee_frac", protocol_liquidation_fee_frac, allow_one=False)
    mkt_ratio = _require_pos("market_to_oracle_col_ratio", market_to_oracle_col_ratio)
    _require_pos("dex_pool_depth_usd", dex_pool_depth_usd)
    _require_nonneg("dex_fee_bp", dex_fee_bp)
    _require_nonneg("perp_fee_bp", perp_fee_bp)
    _require_nonneg("perp_slippage_bp_per_100k", perp_slippage_bp_per_100k)
    _require_pos("perp_leverage", perp_leverage)
    _require_nonneg("hedge_latency_s", hedge_latency_s)
    _require_nonneg("collateral_vol_ann", collateral_vol_ann)
    _require_nonneg("gas_cost_usd", gas_cost_usd)
    _require_nonneg("l2_blob_fee_usd", l2_blob_fee_usd)
    _require_pos("gas_margin_buffer_usd", gas_margin_buffer_usd)

    mode_u = str(unwind_mode).strip().lower()
    if mode_u not in {"dex", "cex_perp", "auto"}:
        raise ValueError(f"unwind_mode must be 'dex', 'cex_perp', or 'auto', got {unwind_mode!r}")

    op_id = opportunity_id or f"V2:{chain}:{protocol}:oev_liq"
    hf = math.inf if dbt_usd == 0.0 else (col_usd * lt) / dbt_usd

    def _empty_reject(reason: str, cf_val: float = 0.0, r_max_val: float = 0.0) -> OevLiquidationFlashResult:
        ch_zero = compute_execution_channel_ev(
            0.0,
            gas_cost_usd,
            channel=channel,
            l2_blob_fee_usd=l2_blob_fee_usd,
            n_competing_bidders=n_competing_bidders,
            rival_surplus_usd=rival_surplus_usd,
            builder_tip_share=builder_tip_share,
            win_probability=win_probability,
            revert_gas_usd=revert_gas_usd,
            min_profit_usd=min_profit_usd,
        )
        return OevLiquidationFlashResult(
            opportunity_id=op_id,
            chain=chain,
            protocol=protocol,
            provider_name="none",
            provider_fee_bp=0.0,
            unwind_route="dex" if mode_u != "cex_perp" else "cex_perp",
            health_factor=hf,
            close_factor_applied=cf_val,
            optimal_repay_usd=0.0,
            max_feasible_repay_usd=r_max_val,
            seized_collateral_usd=0.0,
            liquidation_bonus_bp=bonus_bp,
            unwind_slippage_bp=0.0,
            unwind_cost_usd=0.0,
            hedge_latency_risk_usd=0.0,
            flashloan_fee_usd=0.0,
            gross_profit_usd=0.0,
            gas_cost_usd=gas_cost_usd,
            l2_blob_fee_usd=l2_blob_fee_usd,
            max_profitable_oev_bid_usd=0.0,
            optimal_oev_bid_usd=0.0,
            n_competing_bidders=n_competing_bidders,
            expected_net_profit_usd=0.0,
            conditional_win_net_usd=0.0,
            required_margin_usd=gas_margin_buffer_usd,
            annualized_romc=0.0,
            dex_unwind_net_usd=0.0,
            cex_perp_unwind_net_usd=0.0,
            channel_result=ch_zero,
            executable=False,
            reject_reason=reason,
        )

    if dbt_usd == 0.0 or hf >= 1.0:
        return _empty_reject("healthy_position_skip")

    cf = cf_deep if hf < deep_hf else cf_std
    gross_bonus = bonus_bp / BP_DIVISOR
    net_bonus = gross_bonus * (1.0 - proto_fee)
    r_max = min(cf * dbt_usd, col_usd / (1.0 + gross_bonus))

    # Bad-debt layer 1: underwater collateral at oracle or market prices
    if col_usd < dbt_usd or (col_usd * mkt_ratio) < dbt_usd or r_max <= 0.0:
        return _empty_reject("bad_debt_underwater_refused", cf_val=cf, r_max_val=r_max)

    # Select flashloan provider for max feasible borrow
    if provider is not None:
        prov = resolve_flash_provider(provider)
        if prov.deprecated or not prov.active or not _provider_chain_compatible(prov, chain):
            return _empty_reject("provider_unavailable", cf_val=cf, r_max_val=r_max)
        r_max_eff = min(r_max, prov.available_liquidity_usd)
    else:
        sel = select_optimal_flash_provider(r_max, chain=chain)
        if sel.selected is None:
            return _empty_reject(sel.reason, cf_val=cf, r_max_val=r_max)
        prov = sel.selected
        r_max_eff = min(r_max, prov.available_liquidity_usd)

    phi = prov.fee_rate
    eff_gas_usd = gas_cost_usd + prov.gas_overhead_usd * _chain_gas_scale(chain)
    gamma_dex = 1.0 - (dex_fee_bp / BP_DIVISOR)

    def _eval_route(route: str) -> Dict[str, Any]:
        def _gross_fn(repay_r: float) -> float:
            seized_ora = repay_r * (1.0 + net_bonus)
            seized_mkt = seized_ora * mkt_ratio
            if route == "dex":
                eff_ratio = (gamma_dex * dex_pool_depth_usd) / (dex_pool_depth_usd + gamma_dex * seized_mkt)
                proceeds = seized_mkt * eff_ratio
                lat_risk = 0.0
            else:
                slip_frac = min(
                    0.99,
                    (perp_fee_bp + perp_slippage_bp_per_100k * (seized_mkt / 100_000.0)) / BP_DIVISOR,
                )
                proceeds = seized_mkt * (1.0 - slip_frac)
                lat_risk = seized_mkt * 0.5 * collateral_vol_ann * math.sqrt(hedge_latency_s / SECONDS_PER_YEAR)
            return proceeds - lat_risk - repay_r * (1.0 + phi)

        r_star = _convex_optimize_borrow(_gross_fn, r_max_eff)
        # Check exact boundary r_max_eff too
        if _gross_fn(r_max_eff) >= _gross_fn(r_star):
            r_star = r_max_eff

        seized_ora = r_star * (1.0 + net_bonus)
        seized_mkt = seized_ora * mkt_ratio
        if route == "dex":
            eff_ratio = (gamma_dex * dex_pool_depth_usd) / (dex_pool_depth_usd + gamma_dex * seized_mkt) if seized_mkt > 0.0 else gamma_dex
            slip_frac = max(0.0, 1.0 - eff_ratio)
            unwind_cost = seized_mkt * slip_frac
            lat_risk = 0.0
            req_margin = max(gas_margin_buffer_usd, eff_gas_usd + l2_blob_fee_usd)
        else:
            slip_frac = min(
                0.99,
                (perp_fee_bp + perp_slippage_bp_per_100k * (seized_mkt / 100_000.0)) / BP_DIVISOR,
            )
            unwind_cost = seized_mkt * slip_frac
            lat_risk = seized_mkt * 0.5 * collateral_vol_ann * math.sqrt(hedge_latency_s / SECONDS_PER_YEAR)
            req_margin = max(gas_margin_buffer_usd, (seized_mkt / perp_leverage) + eff_gas_usd + l2_blob_fee_usd)

        fl_fee = r_star * phi
        gross_pnl = (seized_mkt - unwind_cost - lat_risk) - r_star - fl_fee
        ch_res = compute_execution_channel_ev(
            gross_pnl,
            eff_gas_usd,
            channel=channel,
            l2_blob_fee_usd=l2_blob_fee_usd,
            n_competing_bidders=n_competing_bidders,
            rival_surplus_usd=rival_surplus_usd,
            builder_tip_share=builder_tip_share,
            win_probability=win_probability,
            revert_gas_usd=revert_gas_usd,
            min_profit_usd=min_profit_usd,
        )
        return {
            "route": route,
            "r_star": r_star,
            "seized_ora": seized_ora,
            "slip_bp": slip_frac * BP_DIVISOR,
            "unwind_cost": unwind_cost,
            "lat_risk": lat_risk,
            "fl_fee": fl_fee,
            "gross_pnl": gross_pnl,
            "req_margin": req_margin,
            "ch_res": ch_res,
        }

    dex_eval = _eval_route("dex")
    perp_eval = _eval_route("cex_perp")

    if mode_u == "dex":
        chosen = dex_eval
    elif mode_u == "cex_perp":
        chosen = perp_eval
    else:
        chosen = perp_eval if perp_eval["ch_res"].expected_net_profit_usd > dex_eval["ch_res"].expected_net_profit_usd else dex_eval

    ch_chosen: ExecutionChannelResult = chosen["ch_res"]
    if chosen["gross_pnl"] <= 0.0:
        executable = False
        reason: Optional[str] = "bad_debt_proceeds_below_repay"
    elif not ch_chosen.executable:
        executable = False
        reason = ch_chosen.reject_reason
    else:
        executable = True
        reason = None

    romc = (ch_chosen.expected_net_profit_usd * expected_daily_fills * DAYS_PER_YEAR) / chosen["req_margin"]
    return OevLiquidationFlashResult(
        opportunity_id=op_id,
        chain=chain,
        protocol=protocol,
        provider_name=prov.name,
        provider_fee_bp=prov.fee_bp,
        unwind_route=chosen["route"],
        health_factor=hf,
        close_factor_applied=cf,
        optimal_repay_usd=chosen["r_star"] if executable else 0.0,
        max_feasible_repay_usd=r_max_eff,
        seized_collateral_usd=chosen["seized_ora"] if executable else 0.0,
        liquidation_bonus_bp=bonus_bp,
        unwind_slippage_bp=chosen["slip_bp"],
        unwind_cost_usd=chosen["unwind_cost"],
        hedge_latency_risk_usd=chosen["lat_risk"],
        flashloan_fee_usd=chosen["fl_fee"],
        gross_profit_usd=chosen["gross_pnl"],
        gas_cost_usd=eff_gas_usd,
        l2_blob_fee_usd=l2_blob_fee_usd,
        max_profitable_oev_bid_usd=ch_chosen.max_profitable_bid_usd,
        optimal_oev_bid_usd=ch_chosen.builder_tip_usd,
        n_competing_bidders=n_competing_bidders,
        expected_net_profit_usd=ch_chosen.expected_net_profit_usd,
        conditional_win_net_usd=ch_chosen.conditional_win_net_usd,
        required_margin_usd=chosen["req_margin"],
        annualized_romc=romc,
        dex_unwind_net_usd=dex_eval["ch_res"].expected_net_profit_usd,
        cex_perp_unwind_net_usd=perp_eval["ch_res"].expected_net_profit_usd,
        channel_result=ch_chosen,
        executable=executable,
        reject_reason=reason,
    )


# ---------------------------------------------------------------------------
# Vector 3: Peg-Dislocation, LST & Pendle PT/YT Atomic Mint-Redeem Flash-Arb
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PegMintRedeemFlashResult:
    """Complete Vector 3 evaluation: atomic peg, LST, or Pendle PT+YT != SY flash-arb."""

    opportunity_id: str
    mode: str  # "stablecoin_psm" | "lst_atomic" | "pendle_pt_yt"
    direction: str  # "BUY_AND_REDEEM" | "MINT_AND_SELL" | "NONE"
    chain: str
    asset: str
    provider_name: str
    provider_fee_bp: float
    parity_deviation_bp: float
    protocol_cap_usd: float
    optimal_borrow_usd: float
    was_protocol_capped: bool
    amm_slippage_bp: float
    protocol_fee_usd: float
    flashloan_fee_usd: float
    gross_profit_usd: float
    gas_cost_usd: float
    l2_blob_fee_usd: float
    builder_tip_usd: float
    expected_net_profit_usd: float
    required_margin_usd: float
    annualized_romc: float
    oracle_age_s: float
    backing_ratio: float
    channel_result: ExecutionChannelResult
    executable: bool
    reject_reason: Optional[str] = None

    def to_opportunity(self, *, expected_daily_fills: float = 2.0) -> VectorOpportunity:
        daily_net = self.expected_net_profit_usd * expected_daily_fills
        daily_notional = self.optimal_borrow_usd * expected_daily_fills
        cvm = daily_notional / self.required_margin_usd if self.required_margin_usd > 0.0 else 0.0
        romc = (daily_net * DAYS_PER_YEAR) / self.required_margin_usd if self.required_margin_usd > 0.0 else 0.0
        stress_loss = self.gas_cost_usd + self.l2_blob_fee_usd
        stress_ev = self.expected_net_profit_usd - 0.10 * self.channel_result.expected_revert_loss_usd
        return VectorOpportunity(
            opportunity_id=self.opportunity_id,
            vector=VECTOR_3_PEG_MINT,
            chain=self.chain,
            provider_name=self.provider_name,
            provider_fee_bp=self.provider_fee_bp,
            channel=self.channel_result.channel,
            flashloan_notional_usd=self.optimal_borrow_usd,
            required_margin_usd=self.required_margin_usd,
            gross_profit_usd=self.gross_profit_usd,
            gas_cost_usd=self.gas_cost_usd + self.l2_blob_fee_usd,
            builder_tip_usd=self.builder_tip_usd,
            expected_revert_loss_usd=self.channel_result.expected_revert_loss_usd,
            expected_net_profit_usd=self.expected_net_profit_usd,
            tail_stress_loss_usd=stress_loss,
            stress_adjusted_ev_usd=stress_ev,
            daily_settled_notional_usd=daily_notional,
            daily_expected_net_profit_usd=daily_net,
            capital_velocity_multiplier=cvm,
            annualized_romc=romc,
            executable=self.executable,
            reject_reason=self.reject_reason,
            metadata={
                "mode": self.mode,
                "direction": self.direction,
                "asset": self.asset,
                "parity_deviation_bp": float(self.parity_deviation_bp),
                "was_protocol_capped": bool(self.was_protocol_capped),
            },
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "opportunity_id": self.opportunity_id,
            "vector": VECTOR_3_PEG_MINT,
            "mode": self.mode,
            "direction": self.direction,
            "chain": self.chain,
            "asset": self.asset,
            "provider_name": self.provider_name,
            "provider_fee_bp": float(self.provider_fee_bp),
            "parity_deviation_bp": float(self.parity_deviation_bp),
            "protocol_cap_usd": float(self.protocol_cap_usd),
            "optimal_borrow_usd": float(self.optimal_borrow_usd),
            "was_protocol_capped": bool(self.was_protocol_capped),
            "amm_slippage_bp": float(self.amm_slippage_bp),
            "protocol_fee_usd": float(self.protocol_fee_usd),
            "flashloan_fee_usd": float(self.flashloan_fee_usd),
            "gross_profit_usd": float(self.gross_profit_usd),
            "gas_cost_usd": float(self.gas_cost_usd),
            "l2_blob_fee_usd": float(self.l2_blob_fee_usd),
            "builder_tip_usd": float(self.builder_tip_usd),
            "expected_net_profit_usd": float(self.expected_net_profit_usd),
            "required_margin_usd": float(self.required_margin_usd),
            "annualized_romc": _json_float(self.annualized_romc),
            "oracle_age_s": float(self.oracle_age_s),
            "backing_ratio": float(self.backing_ratio),
            "channel_result": self.channel_result.to_dict(),
            "executable": bool(self.executable),
            "reject_reason": self.reject_reason,
        }


def evaluate_peg_mint_redeem_flash(
    *,
    mode: str = "stablecoin_psm",  # "stablecoin_psm" | "lst_atomic" | "pendle_pt_yt"
    asset: str = "USDS",
    chain: str = "ethereum",
    market_price: float = 0.996,
    par_or_nav_price: float = 1.0,
    pt_price_in_sy: Optional[float] = None,
    yt_price_in_sy: Optional[float] = None,
    protocol_mint_redeem_fee_bp: float = 1.0,
    amm_pool_depth_usd: float = 5_000_000.0,
    amm_fee_bp: float = 4.0,
    protocol_cap_usd: float = 500_000.0,
    oracle_age_s: float = 5.0,
    max_oracle_age_s: float = 30.0,
    backing_ratio: float = 1.0,
    min_backing_ratio: float = 0.98,
    depeg_velocity_bp_per_h: float = 0.0,
    max_depeg_velocity_bp_per_h: float = 150.0,
    provider: Optional[Union[str, FlashProvider]] = None,
    gas_cost_usd: float = 12.0,
    l2_blob_fee_usd: float = 0.0,
    channel: str = CHANNEL_PRIVATE_BUNDLE,
    builder_tip_share: Optional[float] = 0.40,
    win_probability: Optional[float] = 0.70,
    revert_gas_usd: Optional[float] = None,
    gas_margin_buffer_usd: float = 300.0,
    expected_daily_fills: float = 2.0,
    min_profit_usd: float = 0.0,
    opportunity_id: Optional[str] = None,
) -> PegMintRedeemFlashResult:
    """Evaluate Vector 3: Stablecoin PSM, LST atomic mint/redeem, or Pendle PT+YT != SY flash-arb."""
    m = str(mode).strip().lower()
    if m not in {"stablecoin_psm", "lst_atomic", "pendle_pt_yt"}:
        raise ValueError(f"mode must be 'stablecoin_psm', 'lst_atomic', or 'pendle_pt_yt', got {mode!r}")

    _require_nonneg("protocol_mint_redeem_fee_bp", protocol_mint_redeem_fee_bp)
    _require_pos("amm_pool_depth_usd", amm_pool_depth_usd)
    _require_nonneg("amm_fee_bp", amm_fee_bp)
    cap_usd = _require_nonneg("protocol_cap_usd", protocol_cap_usd)
    o_age = _require_nonneg("oracle_age_s", oracle_age_s)
    max_o_age = _require_nonneg("max_oracle_age_s", max_oracle_age_s)
    back = float(backing_ratio)
    vel = float(depeg_velocity_bp_per_h)
    _require_nonneg("gas_cost_usd", gas_cost_usd)
    _require_nonneg("l2_blob_fee_usd", l2_blob_fee_usd)
    _require_pos("gas_margin_buffer_usd", gas_margin_buffer_usd)

    op_id = opportunity_id or f"V3:{chain}:{m}:{asset}"

    # Determine parity price ratio (effective_market / parity_reference)
    if m == "pendle_pt_yt":
        if pt_price_in_sy is None or yt_price_in_sy is None:
            raise ValueError("pendle_pt_yt mode requires both pt_price_in_sy and yt_price_in_sy")
        p_pt = _require_pos("pt_price_in_sy", pt_price_in_sy)
        p_yt = _require_pos("yt_price_in_sy", yt_price_in_sy)
        eff_mkt = p_pt + p_yt
        eff_par = 1.0
    else:
        eff_mkt = _require_pos("market_price", market_price)
        eff_par = _require_pos("par_or_nav_price", par_or_nav_price)

    parity_dev_bp = ((eff_mkt / eff_par) - 1.0) * BP_DIVISOR

    def _reject(reason: str, direction: str = "NONE", prov_name: str = "none", prov_fee_bp: float = 0.0) -> PegMintRedeemFlashResult:
        ch_zero = compute_execution_channel_ev(
            0.0,
            gas_cost_usd,
            channel=channel,
            l2_blob_fee_usd=l2_blob_fee_usd,
            builder_tip_share=builder_tip_share,
            win_probability=win_probability,
            revert_gas_usd=revert_gas_usd,
            min_profit_usd=min_profit_usd,
        )
        return PegMintRedeemFlashResult(
            opportunity_id=op_id,
            mode=m,
            direction=direction,
            chain=chain,
            asset=asset,
            provider_name=prov_name,
            provider_fee_bp=prov_fee_bp,
            parity_deviation_bp=parity_dev_bp,
            protocol_cap_usd=cap_usd,
            optimal_borrow_usd=0.0,
            was_protocol_capped=False,
            amm_slippage_bp=0.0,
            protocol_fee_usd=0.0,
            flashloan_fee_usd=0.0,
            gross_profit_usd=0.0,
            gas_cost_usd=gas_cost_usd,
            l2_blob_fee_usd=l2_blob_fee_usd,
            builder_tip_usd=0.0,
            expected_net_profit_usd=0.0,
            required_margin_usd=gas_margin_buffer_usd,
            annualized_romc=0.0,
            oracle_age_s=o_age,
            backing_ratio=back if math.isfinite(back) else 0.0,
            channel_result=ch_zero,
            executable=False,
            reject_reason=reason,
        )

    # Mandatory institutional safety guards
    if o_age > max_o_age:
        return _reject("stale_oracle")
    if not math.isfinite(back) or back < min_backing_ratio:
        return _reject("solvency_backing_veto")
    if not math.isfinite(vel) or abs(vel) > max_depeg_velocity_bp_per_h:
        return _reject("depeg_velocity_circuit_breaker")
    if cap_usd <= 0.0:
        return _reject("zero_protocol_cap")

    if eff_mkt < eff_par:
        direction = "BUY_AND_REDEEM"
    elif eff_mkt > eff_par:
        direction = "MINT_AND_SELL"
    else:
        return _reject("at_parity_no_edge")

    # Select provider
    if provider is not None:
        prov = resolve_flash_provider(provider)
        if prov.deprecated or not prov.active or not _provider_chain_compatible(prov, chain):
            return _reject("provider_unavailable", direction=direction)
    else:
        sel = select_optimal_flash_provider(min(cap_usd, amm_pool_depth_usd * 0.25), chain=chain)
        if sel.selected is None:
            return _reject(sel.reason, direction=direction)
        prov = sel.selected

    phi = prov.fee_rate
    proto_fee_rate = protocol_mint_redeem_fee_bp / BP_DIVISOR
    gamma_amm = 1.0 - (amm_fee_bp / BP_DIVISOR)
    eff_gas = gas_cost_usd + prov.gas_overhead_usd * _chain_gas_scale(chain)

    # Model AMM swap against parity redemption/mint using exact CPMM depth around eff_mkt
    # Pool quote reserve = amm_pool_depth_usd; base reserve = amm_pool_depth_usd / eff_mkt
    res_q = amm_pool_depth_usd
    res_b = amm_pool_depth_usd / eff_mkt

    def _gross_fn(q: float) -> float:
        if q <= 0.0:
            return 0.0
        if direction == "BUY_AND_REDEEM":
            # Buy asset (or PT+YT basket) with q USD on AMM -> redeem atomically at eff_par * (1 - proto_fee)
            units_bought = (gamma_amm * q * res_b) / (res_q + gamma_amm * q)
            usd_out = units_bought * eff_par * (1.0 - proto_fee_rate)
            return usd_out - (1.0 + phi) * q
        # MINT_AND_SELL: mint q / (eff_par * (1 + proto_fee)) units -> sell into AMM for USD
        units_minted = q / (eff_par * (1.0 + proto_fee_rate))
        usd_out = (gamma_amm * units_minted * res_q) / (res_b + gamma_amm * units_minted)
        return usd_out - (1.0 + phi) * q

    # Find unconstrained optimum first, then clamp to min(protocol_cap_usd, provider liquidity)
    uncon_bound = max(cap_usd * 4.0, amm_pool_depth_usd * 2.0)
    q_uncon = _convex_optimize_borrow(_gross_fn, uncon_bound)
    hard_cap = min(cap_usd, prov.available_liquidity_usd)
    was_proto_capped = q_uncon > cap_usd
    q_opt = min(q_uncon, hard_cap)

    if q_opt <= 0.0:
        return _reject("spread_below_fees", direction=direction, prov_name=prov.name, prov_fee_bp=prov.fee_bp)

    gross_pnl = _gross_fn(q_opt)
    fl_fee_usd = q_opt * phi
    proto_fee_usd = q_opt * proto_fee_rate
    if direction == "BUY_AND_REDEEM":
        slip_frac = (gamma_amm * q_opt) / (res_q + gamma_amm * q_opt)
    else:
        units_m = q_opt / (eff_par * (1.0 + proto_fee_rate))
        slip_frac = (gamma_amm * units_m) / (res_b + gamma_amm * units_m)
    amm_slip_bp = slip_frac * BP_DIVISOR

    ch_res = compute_execution_channel_ev(
        gross_pnl,
        eff_gas,
        channel=channel,
        l2_blob_fee_usd=l2_blob_fee_usd,
        builder_tip_share=builder_tip_share,
        win_probability=win_probability,
        revert_gas_usd=revert_gas_usd,
        min_profit_usd=min_profit_usd,
    )
    req_margin = max(gas_margin_buffer_usd, eff_gas + l2_blob_fee_usd)
    romc = (ch_res.expected_net_profit_usd * expected_daily_fills * DAYS_PER_YEAR) / req_margin

    executable = gross_pnl > 0.0 and ch_res.executable
    reason = None if executable else (ch_res.reject_reason or "negative_gross_after_fees")

    return PegMintRedeemFlashResult(
        opportunity_id=op_id,
        mode=m,
        direction=direction,
        chain=chain,
        asset=asset,
        provider_name=prov.name,
        provider_fee_bp=prov.fee_bp,
        parity_deviation_bp=parity_dev_bp,
        protocol_cap_usd=cap_usd,
        optimal_borrow_usd=q_opt if executable else 0.0,
        was_protocol_capped=was_proto_capped,
        amm_slippage_bp=amm_slip_bp,
        protocol_fee_usd=proto_fee_usd,
        flashloan_fee_usd=fl_fee_usd,
        gross_profit_usd=gross_pnl,
        gas_cost_usd=eff_gas,
        l2_blob_fee_usd=l2_blob_fee_usd,
        builder_tip_usd=ch_res.builder_tip_usd,
        expected_net_profit_usd=ch_res.expected_net_profit_usd,
        required_margin_usd=req_margin,
        annualized_romc=romc,
        oracle_age_s=o_age,
        backing_ratio=back,
        channel_result=ch_res,
        executable=executable,
        reject_reason=reason,
    )


# ---------------------------------------------------------------------------
# Vector 4: One-Tx Institutional Debt Refinancing & Atomic Leverage Loop
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AtomicRefiLoopResult:
    """Complete Vector 4 evaluation: one-tx debt refi NPV or 4x-8x atomic carry loop."""

    opportunity_id: str
    operation: str  # "debt_refinance" | "leverage_loop_construct" | "leverage_loop_unwind"
    chain: str
    provider_name: str
    provider_fee_bp: float
    equity_usd: float
    collateral_usd: float
    debt_usd: float
    flashloan_notional_usd: float
    target_leverage: float
    annual_savings_bp: float
    annual_net_carry_usd: float
    net_carry_roe_ann: float
    one_tx_cost_usd: float
    naive_multi_step_cost_usd: float
    multi_step_tx_avoided: int
    liquidation_gap_risk_eliminated_usd: float
    holding_horizon_days: float
    breakeven_days: float
    holding_horizon_npv_usd: float
    entry_health_factor: float
    liquidation_distance_pct: float
    stress_health_factor: float
    breakeven_borrow_apr: float
    borrow_spike_cushion_apr: float
    annualized_romc: float
    executable: bool
    reject_reason: Optional[str] = None
    incremental_carry_bp: float = 0.0
    incremental_npv_usd: float = 0.0
    unlevered_benchmark_npv_usd: float = 0.0
    gas_cost_usd: Optional[float] = None

    def to_opportunity(self) -> VectorOpportunity:
        horizon = max(1.0, self.holding_horizon_days)
        daily_net = self.holding_horizon_npv_usd / horizon
        daily_notional = self.flashloan_notional_usd / horizon
        req_margin = max(1.0, self.equity_usd)
        cvm = daily_notional / req_margin
        romc = (daily_net * DAYS_PER_YEAR) / req_margin
        actual_gas_usd = self.one_tx_cost_usd if self.gas_cost_usd is None else float(self.gas_cost_usd)
        non_gas_exec_cost_usd = max(0.0, self.one_tx_cost_usd - actual_gas_usd)
        modeled_horizon_carry_usd = self.holding_horizon_npv_usd + self.one_tx_cost_usd
        # Stress loss under collateral depeg shock on leveraged equity
        stress_loss = max(0.0, self.collateral_usd * 0.03) if self.operation == "leverage_loop_construct" else self.one_tx_cost_usd
        stress_ev = self.holding_horizon_npv_usd
        return VectorOpportunity(
            opportunity_id=self.opportunity_id,
            vector=VECTOR_4_REFI_LOOP,
            chain=self.chain,
            provider_name=self.provider_name,
            provider_fee_bp=self.provider_fee_bp,
            channel=CHANNEL_PRIVATE_BUNDLE,
            flashloan_notional_usd=self.flashloan_notional_usd,
            required_margin_usd=req_margin,
            gross_profit_usd=self.holding_horizon_npv_usd + actual_gas_usd,
            gas_cost_usd=actual_gas_usd,
            builder_tip_usd=0.0,
            expected_revert_loss_usd=0.0,
            expected_net_profit_usd=self.holding_horizon_npv_usd,
            tail_stress_loss_usd=stress_loss,
            stress_adjusted_ev_usd=stress_ev,
            daily_settled_notional_usd=daily_notional,
            daily_expected_net_profit_usd=daily_net,
            capital_velocity_multiplier=cvm,
            annualized_romc=romc,
            executable=self.executable,
            reject_reason=self.reject_reason,
            metadata={
                "operation": self.operation,
                "target_leverage": float(self.target_leverage),
                "entry_health_factor": _json_float(self.entry_health_factor),
                "liquidation_distance_pct": _json_float(self.liquidation_distance_pct),
                "breakeven_borrow_apr": _json_float(self.breakeven_borrow_apr),
                "holding_horizon_days": float(self.holding_horizon_days),
                "is_horizon_carry": True,
                "one_tx_cost_usd": float(self.one_tx_cost_usd),
                "execution_gas_usd": float(actual_gas_usd),
                "non_gas_execution_cost_usd": float(non_gas_exec_cost_usd),
                "modeled_horizon_carry_usd": float(modeled_horizon_carry_usd),
                "holding_horizon_npv_usd": float(self.holding_horizon_npv_usd),
                "incremental_carry_bp": float(self.incremental_carry_bp),
                "incremental_npv_usd": float(self.incremental_npv_usd),
            },
        )

    def to_dict(self) -> Dict[str, Any]:
        actual_gas_usd = self.one_tx_cost_usd if self.gas_cost_usd is None else float(self.gas_cost_usd)
        return {
            "opportunity_id": self.opportunity_id,
            "vector": VECTOR_4_REFI_LOOP,
            "operation": self.operation,
            "chain": self.chain,
            "provider_name": self.provider_name,
            "provider_fee_bp": float(self.provider_fee_bp),
            "equity_usd": float(self.equity_usd),
            "collateral_usd": float(self.collateral_usd),
            "debt_usd": float(self.debt_usd),
            "flashloan_notional_usd": float(self.flashloan_notional_usd),
            "target_leverage": float(self.target_leverage),
            "annual_savings_bp": float(self.annual_savings_bp),
            "annual_net_carry_usd": float(self.annual_net_carry_usd),
            "net_carry_roe_ann": float(self.net_carry_roe_ann),
            "one_tx_cost_usd": float(self.one_tx_cost_usd),
            "gas_cost_usd": float(actual_gas_usd),
            "naive_multi_step_cost_usd": float(self.naive_multi_step_cost_usd),
            "multi_step_tx_avoided": int(self.multi_step_tx_avoided),
            "liquidation_gap_risk_eliminated_usd": float(self.liquidation_gap_risk_eliminated_usd),
            "holding_horizon_days": float(self.holding_horizon_days),
            "breakeven_days": _json_float(self.breakeven_days),
            "holding_horizon_npv_usd": float(self.holding_horizon_npv_usd),
            "incremental_carry_bp": float(self.incremental_carry_bp),
            "incremental_npv_usd": float(self.incremental_npv_usd),
            "unlevered_benchmark_npv_usd": float(self.unlevered_benchmark_npv_usd),
            "entry_health_factor": _json_float(self.entry_health_factor),
            "liquidation_distance_pct": _json_float(self.liquidation_distance_pct),
            "stress_health_factor": _json_float(self.stress_health_factor),
            "breakeven_borrow_apr": _json_float(self.breakeven_borrow_apr),
            "borrow_spike_cushion_apr": _json_float(self.borrow_spike_cushion_apr),
            "annualized_romc": _json_float(self.annualized_romc),
            "executable": bool(self.executable),
            "reject_reason": self.reject_reason,
        }


def evaluate_atomic_refi_and_loop(
    *,
    operation: str = "debt_refinance",  # "debt_refinance" | "leverage_loop_construct" | "leverage_loop_unwind"
    chain: str = "ethereum",
    equity_usd: float = 100_000.0,
    collateral_usd: Optional[float] = None,
    debt_usd: Optional[float] = None,
    target_leverage: float = 5.0,
    source_borrow_apr: float = 0.12,
    target_borrow_apr: float = 0.045,
    collateral_yield_apr: float = 0.10,
    max_ltv: float = 0.90,
    liquidation_threshold: float = 0.93,
    holding_horizon_days: float = 90.0,
    cost_of_capital_apr: float = 0.05,
    swap_slippage_bp: float = 2.0,
    gas_cost_usd: float = 15.0,
    l2_blob_fee_usd: float = 0.0,
    stress_collateral_drop_pct: float = 5.0,
    min_stress_health_factor: float = 1.05,
    collateral_vol_ann: float = 0.25,
    multi_step_gap_seconds: float = 120.0,
    provider: Optional[Union[str, FlashProvider]] = None,
    opportunity_id: Optional[str] = None,
) -> AtomicRefiLoopResult:
    """Evaluate Vector 4: One-tx debt refinancing NPV or atomic leveraged carry loop construct/unwind."""
    op = str(operation).strip().lower()
    if op not in {"debt_refinance", "leverage_loop_construct", "leverage_loop_unwind"}:
        raise ValueError(
            f"operation must be 'debt_refinance', 'leverage_loop_construct', or 'leverage_loop_unwind', got {operation!r}"
        )

    eq = _require_pos("equity_usd", equity_usd)
    ltv = _require_prob("max_ltv", max_ltv, allow_one=False)
    lt = _require_prob("liquidation_threshold", liquidation_threshold, allow_one=True)
    if ltv <= 0.0 or lt <= 0.0:
        raise ValueError("max_ltv and liquidation_threshold must be > 0")
    h_days = _require_pos("holding_horizon_days", holding_horizon_days)
    r_cap = _require_nonneg("cost_of_capital_apr", cost_of_capital_apr)
    slip_bp = _require_nonneg("swap_slippage_bp", swap_slippage_bp)
    g_exec = _require_nonneg("gas_cost_usd", gas_cost_usd)
    g_blob = _require_nonneg("l2_blob_fee_usd", l2_blob_fee_usd)
    stress_drop = _require_nonneg("stress_collateral_drop_pct", stress_collateral_drop_pct) / 100.0
    if stress_drop >= 1.0:
        raise ValueError("stress_collateral_drop_pct must be < 100")
    min_stress_hf = _require_pos("min_stress_health_factor", min_stress_health_factor)
    col_vol = _require_nonneg("collateral_vol_ann", collateral_vol_ann)
    gap_s = _require_nonneg("multi_step_gap_seconds", multi_step_gap_seconds)

    op_id = opportunity_id or f"V4:{chain}:{op}"

    if op == "debt_refinance":
        dbt = _require_pos("debt_usd", debt_usd if debt_usd is not None else eq * 3.0)
        col = _require_pos("collateral_usd", collateral_usd if collateral_usd is not None else (eq + dbt))
        eff_eq = max(1.0, col - dbt)
        eff_lev = col / eff_eq
        fl_notional = dbt
        n_steps = max(2, int(math.ceil(eff_lev)))
    else:
        lev = _require_pos("target_leverage", target_leverage)
        if lev <= 1.0:
            raise ValueError(f"target_leverage must be > 1.0 for leverage loops, got {target_leverage}")
        eff_lev = lev
        col = lev * eq
        dbt = (lev - 1.0) * eq
        eff_eq = eq
        fl_notional = dbt
        # Exact number of sequential LTV loops avoided: solve LTV + LTV^2 + ... + LTV^k >= L - 1
        max_lev_ltv = 1.0 / (1.0 - ltv)
        if lev >= max_lev_ltv:
            n_steps = 20
        else:
            ratio_term = 1.0 - (lev - 1.0) * (1.0 - ltv) / ltv
            n_steps = max(2, int(math.ceil(math.log(max(1e-12, ratio_term)) / math.log(ltv))))

    # Provider selection
    if provider is not None:
        prov = resolve_flash_provider(provider)
        prov_ok = prov.active and not prov.deprecated and _provider_chain_compatible(prov, chain) and prov.available_liquidity_usd >= fl_notional
    else:
        sel = select_optimal_flash_provider(fl_notional, chain=chain)
        prov = sel.selected
        prov_ok = prov is not None

    prov_name = prov.name if prov is not None else "none"
    prov_fee_bp = prov.fee_bp if prov is not None else 0.0
    phi = (prov.fee_rate if prov is not None else 0.0)
    prov_gas = (prov.gas_overhead_usd * _chain_gas_scale(chain) if prov is not None else 0.0)

    total_gas = g_exec + g_blob + prov_gas
    # Debt refi of same asset needs zero swap; loop construct/unwind swaps flashloan notional
    swap_cost = 0.0 if op == "debt_refinance" else fl_notional * (slip_bp / BP_DIVISOR)
    fl_fee = fl_notional * phi
    one_tx_cost = total_gas + fl_fee + swap_cost

    # Multi-step naive baseline: n_steps * gas + multi-block liquidation/price gap exposure
    gap_risk_eliminated = fl_notional * col_vol * math.sqrt(gap_s / SECONDS_PER_YEAR)
    naive_multi_step_cost = n_steps * (g_exec + g_blob) + swap_cost * 1.25 + gap_risk_eliminated

    # Health factor, liquidation distance, stress HF, borrow break-even
    entry_hf = (col * lt) / dbt if dbt > 0.0 else math.inf
    liq_dist_pct = (1.0 - 1.0 / entry_hf) * 100.0 if (math.isfinite(entry_hf) and entry_hf > 0.0) else 100.0
    stress_hf = entry_hf * (1.0 - stress_drop) if math.isfinite(entry_hf) else math.inf
    be_borrow_apr = (col / dbt) * collateral_yield_apr if dbt > 0.0 else math.inf
    borrow_cushion = be_borrow_apr - target_borrow_apr

    years_h = h_days / DAYS_PER_YEAR
    disc = 1.0 + r_cap * years_h

    reject_reason: Optional[str] = None
    if not prov_ok:
        reject_reason = "provider_unavailable_or_insufficient_liquidity"

    unlevered_benchmark_npv_usd = 0.0
    if op == "debt_refinance":
        rate_diff = source_borrow_apr - target_borrow_apr
        ann_savings_bp = rate_diff * BP_DIVISOR
        ann_carry_usd = dbt * rate_diff
        net_carry_roe = ann_carry_usd / eff_eq
        npv_usd = (ann_carry_usd * years_h) / disc - one_tx_cost
        incremental_carry_bp = ann_savings_bp
        incremental_npv_usd = npv_usd
        be_days = (DAYS_PER_YEAR * one_tx_cost / ann_carry_usd) if ann_carry_usd > 0.0 else math.inf
        romc = (npv_usd / years_h) / eff_eq
        if reject_reason is None:
            if rate_diff <= 0.0:
                reject_reason = "target_rate_not_lower_than_source"
            elif npv_usd <= 0.0:
                reject_reason = "negative_refi_npv_over_horizon"
            elif entry_hf <= 1.0:
                reject_reason = "insufficient_target_health_factor"
    elif op == "leverage_loop_construct":
        max_lev_ltv = 1.0 / (1.0 - ltv)
        ann_carry_usd = col * collateral_yield_apr - dbt * target_borrow_apr
        net_carry_roe = ann_carry_usd / eff_eq
        # Evaluate incremental carry & NPV strictly relative to the unlevered collateral benchmark
        unlevered_ann_carry_usd = eff_eq * collateral_yield_apr
        unlevered_benchmark_npv_usd = (unlevered_ann_carry_usd * years_h) / disc
        incremental_carry_usd = dbt * (collateral_yield_apr - target_borrow_apr)
        incremental_carry_bp = (eff_lev - 1.0) * (collateral_yield_apr - target_borrow_apr) * BP_DIVISOR
        ann_savings_bp = incremental_carry_bp
        incremental_npv_usd = (incremental_carry_usd * years_h) / disc - one_tx_cost
        npv_usd = incremental_npv_usd
        be_days = (DAYS_PER_YEAR * one_tx_cost / incremental_carry_usd) if incremental_carry_usd > 0.0 else math.inf
        romc = (incremental_npv_usd / years_h) / eff_eq
        if reject_reason is None:
            if eff_lev >= max_lev_ltv:
                reject_reason = "target_leverage_exceeds_max_ltv"
            elif stress_hf <= min_stress_hf:
                reject_reason = "stress_health_factor_breach"
            elif incremental_carry_usd <= 0.0:
                reject_reason = "non_positive_incremental_carry"
            elif ann_carry_usd <= 0.0:
                reject_reason = "negative_leveraged_carry"
            elif incremental_npv_usd <= 0.0:
                reject_reason = "negative_incremental_loop_npv_over_horizon"
    else:  # leverage_loop_unwind
        # Economic benefit of atomic 1-tx unwind = avoiding negative carry + avoiding multi-step gap & gas
        carry_stopped = max(0.0, dbt * target_borrow_apr - col * collateral_yield_apr)
        ann_carry_usd = carry_stopped
        net_carry_roe = ann_carry_usd / eff_eq
        ann_savings_bp = (naive_multi_step_cost - one_tx_cost) / eff_eq * BP_DIVISOR
        # Net benefit relative to naive multi-step unwind + avoided negative carry over horizon
        npv_usd = (naive_multi_step_cost - one_tx_cost) + (carry_stopped * years_h) / disc
        incremental_carry_bp = ann_savings_bp
        incremental_npv_usd = npv_usd
        be_days = 0.0 if npv_usd > 0.0 else math.inf
        romc = (npv_usd / years_h) / eff_eq
        if reject_reason is None and npv_usd <= 0.0:
            reject_reason = "unwind_cost_exceeds_benefit"

    executable = reject_reason is None
    return AtomicRefiLoopResult(
        opportunity_id=op_id,
        operation=op,
        chain=chain,
        provider_name=prov_name,
        provider_fee_bp=prov_fee_bp,
        equity_usd=eff_eq,
        collateral_usd=col,
        debt_usd=dbt,
        flashloan_notional_usd=fl_notional,
        target_leverage=eff_lev,
        annual_savings_bp=ann_savings_bp,
        annual_net_carry_usd=ann_carry_usd,
        net_carry_roe_ann=net_carry_roe,
        one_tx_cost_usd=one_tx_cost,
        naive_multi_step_cost_usd=naive_multi_step_cost,
        multi_step_tx_avoided=max(0, n_steps - 1),
        liquidation_gap_risk_eliminated_usd=gap_risk_eliminated,
        holding_horizon_days=h_days,
        breakeven_days=be_days,
        holding_horizon_npv_usd=npv_usd,
        entry_health_factor=entry_hf,
        liquidation_distance_pct=liq_dist_pct,
        stress_health_factor=stress_hf,
        breakeven_borrow_apr=be_borrow_apr,
        borrow_spike_cushion_apr=borrow_cushion,
        annualized_romc=romc,
        executable=executable,
        reject_reason=reject_reason,
        incremental_carry_bp=incremental_carry_bp,
        incremental_npv_usd=incremental_npv_usd,
        unlevered_benchmark_npv_usd=unlevered_benchmark_npv_usd,
        gas_cost_usd=total_gas,
    )


# ---------------------------------------------------------------------------
# Vector 5: Just-In-Time (JIT) Single-Block Concentrated Liquidity & UniV4 Hook
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class JitLiquidityFlashResult:
    """Complete Vector 5 evaluation: JIT concentrated tick fee capture vs post-block LVR."""

    opportunity_id: str
    chain: str
    provider_name: str
    provider_fee_bp: float
    whale_swap_usd: float
    pool_fee_bp: float
    existing_active_liquidity_usd: float
    jit_liquidity_usd: float
    jit_fee_share: float
    absorbed_inventory_usd: float
    fee_captured_usd: float
    toxic_flow_lvr_usd: float
    diffusive_vol_lvr_usd: float
    post_block_lvr_usd: float
    inventory_unwind_cost_usd: float
    flashloan_fee_usd: float
    gross_profit_usd: float
    effective_gas_usd: float
    builder_tip_usd: float
    expected_net_profit_usd: float
    unit_edge_bp: float
    breakeven_volatility_ann: float
    breakeven_fee_tier_bp: float
    breakeven_swap_size_usd: float
    required_margin_usd: float
    annualized_romc: float
    go_decision: bool
    channel_result: ExecutionChannelResult
    executable: bool
    reject_reason: Optional[str] = None

    def to_opportunity(self, *, expected_daily_fills: float = 3.0) -> VectorOpportunity:
        daily_net = self.expected_net_profit_usd * expected_daily_fills
        daily_notional = self.jit_liquidity_usd * expected_daily_fills
        cvm = daily_notional / self.required_margin_usd if self.required_margin_usd > 0.0 else 0.0
        romc = (daily_net * DAYS_PER_YEAR) / self.required_margin_usd if self.required_margin_usd > 0.0 else 0.0
        stress_loss = 3.0 * self.post_block_lvr_usd + self.effective_gas_usd
        stress_ev = self.expected_net_profit_usd - 0.15 * self.post_block_lvr_usd
        return VectorOpportunity(
            opportunity_id=self.opportunity_id,
            vector=VECTOR_5_JIT_LP,
            chain=self.chain,
            provider_name=self.provider_name,
            provider_fee_bp=self.provider_fee_bp,
            channel=self.channel_result.channel,
            flashloan_notional_usd=self.jit_liquidity_usd,
            required_margin_usd=self.required_margin_usd,
            gross_profit_usd=self.gross_profit_usd,
            gas_cost_usd=self.effective_gas_usd,
            builder_tip_usd=self.builder_tip_usd,
            expected_revert_loss_usd=self.channel_result.expected_revert_loss_usd,
            expected_net_profit_usd=self.expected_net_profit_usd,
            tail_stress_loss_usd=stress_loss,
            stress_adjusted_ev_usd=stress_ev,
            daily_settled_notional_usd=daily_notional,
            daily_expected_net_profit_usd=daily_net,
            capital_velocity_multiplier=cvm,
            annualized_romc=romc,
            executable=self.executable,
            reject_reason=self.reject_reason,
            metadata={
                "whale_swap_usd": float(self.whale_swap_usd),
                "pool_fee_bp": float(self.pool_fee_bp),
                "jit_fee_share": float(self.jit_fee_share),
                "unit_edge_bp": float(self.unit_edge_bp),
                "breakeven_volatility_ann": _json_float(self.breakeven_volatility_ann),
                "breakeven_swap_size_usd": _json_float(self.breakeven_swap_size_usd),
                "go_decision": bool(self.go_decision),
            },
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "opportunity_id": self.opportunity_id,
            "vector": VECTOR_5_JIT_LP,
            "chain": self.chain,
            "provider_name": self.provider_name,
            "provider_fee_bp": float(self.provider_fee_bp),
            "whale_swap_usd": float(self.whale_swap_usd),
            "pool_fee_bp": float(self.pool_fee_bp),
            "existing_active_liquidity_usd": float(self.existing_active_liquidity_usd),
            "jit_liquidity_usd": float(self.jit_liquidity_usd),
            "jit_fee_share": float(self.jit_fee_share),
            "absorbed_inventory_usd": float(self.absorbed_inventory_usd),
            "fee_captured_usd": float(self.fee_captured_usd),
            "toxic_flow_lvr_usd": float(self.toxic_flow_lvr_usd),
            "diffusive_vol_lvr_usd": float(self.diffusive_vol_lvr_usd),
            "post_block_lvr_usd": float(self.post_block_lvr_usd),
            "inventory_unwind_cost_usd": float(self.inventory_unwind_cost_usd),
            "flashloan_fee_usd": float(self.flashloan_fee_usd),
            "gross_profit_usd": float(self.gross_profit_usd),
            "effective_gas_usd": float(self.effective_gas_usd),
            "builder_tip_usd": float(self.builder_tip_usd),
            "expected_net_profit_usd": float(self.expected_net_profit_usd),
            "unit_edge_bp": float(self.unit_edge_bp),
            "breakeven_volatility_ann": _json_float(self.breakeven_volatility_ann),
            "breakeven_fee_tier_bp": float(self.breakeven_fee_tier_bp),
            "breakeven_swap_size_usd": _json_float(self.breakeven_swap_size_usd),
            "required_margin_usd": float(self.required_margin_usd),
            "annualized_romc": _json_float(self.annualized_romc),
            "go_decision": bool(self.go_decision),
            "channel_result": self.channel_result.to_dict(),
            "executable": bool(self.executable),
            "reject_reason": self.reject_reason,
        }


def evaluate_jit_liquidity_flash(
    *,
    whale_swap_usd: float,
    pool_fee_bp: float,
    existing_active_liquidity_usd: float,
    annual_volatility: float,
    jit_liquidity_usd: Optional[float] = None,
    max_jit_multiple: float = 9.0,
    block_time_s: float = 12.0,
    hedge_latency_s: float = 2.0,
    informed_flow_frac: float = 0.25,
    swap_price_impact_bp: float = 12.0,
    unwind_cost_bp: float = HL_PERP_TAKER_BP,
    hedge_perp_leverage: float = 5.0,
    use_v4_hook_flash_accounting: bool = True,
    provider: Optional[Union[str, FlashProvider]] = None,
    chain: str = "ethereum",
    gas_cost_usd: float = 18.0,
    l2_blob_fee_usd: float = 0.0,
    channel: str = CHANNEL_PRIVATE_BUNDLE,
    builder_tip_share: Optional[float] = 0.65,
    win_probability: Optional[float] = 0.70,
    revert_gas_usd: Optional[float] = None,
    gas_margin_buffer_usd: float = 500.0,
    expected_daily_fills: float = 3.0,
    min_profit_usd: float = 0.0,
    opportunity_id: Optional[str] = None,
) -> JitLiquidityFlashResult:
    """Evaluate Vector 5: Single-block JIT concentrated liquidity & exact LVR go/no-go boundary."""
    swap_s = _require_pos("whale_swap_usd", whale_swap_usd)
    f_bp = _require_nonneg("pool_fee_bp", pool_fee_bp)
    k_base = _require_pos("existing_active_liquidity_usd", existing_active_liquidity_usd)
    vol = _require_nonneg("annual_volatility", annual_volatility)
    max_mult = _require_pos("max_jit_multiple", max_jit_multiple)
    dt_total = _require_nonneg("block_time_s", block_time_s) + _require_nonneg("hedge_latency_s", hedge_latency_s)
    theta_inf = _require_prob("informed_flow_frac", informed_flow_frac, allow_one=True)
    imp_bp = _require_nonneg("swap_price_impact_bp", swap_price_impact_bp)
    unw_bp = _require_nonneg("unwind_cost_bp", unwind_cost_bp)
    h_lev = _require_pos("hedge_perp_leverage", hedge_perp_leverage)
    g_raw = _require_nonneg("gas_cost_usd", gas_cost_usd)
    g_blob = _require_nonneg("l2_blob_fee_usd", l2_blob_fee_usd)
    _require_pos("gas_margin_buffer_usd", gas_margin_buffer_usd)

    op_id = opportunity_id or f"V5:{chain}:jit_{int(f_bp)}bp"

    # Per-dollar inventory cost components (fractional rates)
    fee_rate = f_bp / BP_DIVISOR
    unw_rate = unw_bp / BP_DIVISOR
    toxic_rate = theta_inf * (imp_bp / BP_DIVISOR)
    sqrt_dt = math.sqrt(dt_total / SECONDS_PER_YEAR)
    vol_lvr_rate = 0.5 * vol * sqrt_dt
    pre_fl_unit_edge = fee_rate - unw_rate - toxic_rate - vol_lvr_rate

    # Resolve provider (default Uniswap V4 0-bp flash accounting when available)
    desired_k = (
        _require_pos("jit_liquidity_usd", jit_liquidity_usd)
        if jit_liquidity_usd is not None
        else (k_base * max_mult)
    )
    if provider is not None:
        prov = resolve_flash_provider(provider)
        if prov.deprecated or not prov.active or not _provider_chain_compatible(prov, chain):
            raise ValueError(f"Flashloan provider {prov.name!r} unavailable on chain {chain!r}")
    else:
        sel = select_optimal_flash_provider(min(desired_k, 10_000_000.0), chain=chain)
        if sel.selected is None:
            raise ValueError(f"No compatible flashloan provider on chain {chain!r}")
        prov = sel.selected

    phi = prov.fee_rate
    # If caller didn't fix jit_liquidity_usd and phi > 0, compute exact interior optimum K_jit*
    if jit_liquidity_usd is None:
        if phi > 0.0 and pre_fl_unit_edge > 0.0:
            # Maximize alpha(K) * S * e - phi * K => d/dK = S*e*K_base/(K_base + K)^2 - phi = 0
            k_star = math.sqrt((swap_s * pre_fl_unit_edge * k_base) / phi) - k_base
            k_jit = min(prov.available_liquidity_usd, k_base * max_mult, max(0.0, k_star))
        elif pre_fl_unit_edge > 0.0:
            k_jit = min(prov.available_liquidity_usd, k_base * max_mult)
        else:
            k_jit = min(prov.available_liquidity_usd, k_base)
    else:
        k_jit = min(desired_k, prov.available_liquidity_usd)

    alpha = (k_jit / (k_base + k_jit)) if (k_base + k_jit) > 0.0 else 0.0
    absorbed_inv = alpha * swap_s

    fee_captured = absorbed_inv * fee_rate
    toxic_lvr = absorbed_inv * toxic_rate
    diffusive_lvr = absorbed_inv * vol_lvr_rate
    post_block_lvr = toxic_lvr + diffusive_lvr
    unwind_cost = absorbed_inv * unw_rate
    fl_fee_usd = k_jit * phi

    # UniV4 EIP-1153 hook flash accounting eliminates intermediate ERC-20 mint/burn transfer gas (~40% savings)
    gas_mult = 0.60 if (use_v4_hook_flash_accounting and prov.flash_accounting) else 1.0
    eff_exec_gas = g_raw * gas_mult + prov.gas_overhead_usd * _chain_gas_scale(chain)
    eff_total_gas = eff_exec_gas + g_blob

    gross_pnl = fee_captured - post_block_lvr - unwind_cost - fl_fee_usd
    ch_res = compute_execution_channel_ev(
        gross_pnl,
        eff_exec_gas,
        channel=channel,
        l2_blob_fee_usd=g_blob,
        builder_tip_share=builder_tip_share,
        win_probability=win_probability,
        revert_gas_usd=revert_gas_usd,
        min_profit_usd=min_profit_usd,
    )

    # Exact closed-form go/no-go boundaries
    fl_amort_rate = (fl_fee_usd / absorbed_inv) if absorbed_inv > 0.0 else 0.0
    unit_edge_rate = pre_fl_unit_edge - fl_amort_rate
    unit_edge_bp = unit_edge_rate * BP_DIVISOR

    # Volatility ceiling where pre-tip surplus hits zero (for this swap size & fixed gas)
    gas_rate = (eff_total_gas / absorbed_inv) if absorbed_inv > 0.0 else math.inf
    rem_for_vol = fee_rate - unw_rate - toxic_rate - fl_amort_rate - gas_rate
    if sqrt_dt > 0.0:
        be_vol_ann = max(0.0, (2.0 * rem_for_vol) / sqrt_dt)
    else:
        be_vol_ann = math.inf if rem_for_vol > 0.0 else 0.0

    # Minimum fee tier bp required to break even on LVR + unwind + flashloan + gas
    be_fee_bp = (unw_rate + toxic_rate + vol_lvr_rate + fl_amort_rate + gas_rate) * BP_DIVISOR

    # Minimum whale swap size S_min required to clear fixed gas + flashloan fee
    if alpha > 0.0 and pre_fl_unit_edge > 0.0:
        be_swap_usd = (eff_total_gas + fl_fee_usd) / (alpha * pre_fl_unit_edge)
    else:
        be_swap_usd = math.inf

    req_margin = max(gas_margin_buffer_usd, (absorbed_inv / h_lev) + eff_total_gas)
    romc = (ch_res.expected_net_profit_usd * expected_daily_fills * DAYS_PER_YEAR) / req_margin

    go = bool(gross_pnl > 0.0 and ch_res.executable)
    if not go:
        if pre_fl_unit_edge <= 0.0:
            reason: Optional[str] = "lvr_and_unwind_exceed_fee_tier"
        elif gross_pnl <= 0.0:
            reason = "flashloan_fee_exceeds_jit_edge"
        else:
            reason = ch_res.reject_reason or "gas_or_tip_exceeds_jit_surplus"
    else:
        reason = None

    return JitLiquidityFlashResult(
        opportunity_id=op_id,
        chain=chain,
        provider_name=prov.name,
        provider_fee_bp=prov.fee_bp,
        whale_swap_usd=swap_s,
        pool_fee_bp=f_bp,
        existing_active_liquidity_usd=k_base,
        jit_liquidity_usd=k_jit,
        jit_fee_share=alpha,
        absorbed_inventory_usd=absorbed_inv,
        fee_captured_usd=fee_captured,
        toxic_flow_lvr_usd=toxic_lvr,
        diffusive_vol_lvr_usd=diffusive_lvr,
        post_block_lvr_usd=post_block_lvr,
        inventory_unwind_cost_usd=unwind_cost,
        flashloan_fee_usd=fl_fee_usd,
        gross_profit_usd=gross_pnl,
        effective_gas_usd=eff_total_gas,
        builder_tip_usd=ch_res.builder_tip_usd,
        expected_net_profit_usd=ch_res.expected_net_profit_usd,
        unit_edge_bp=unit_edge_bp,
        breakeven_volatility_ann=be_vol_ann,
        breakeven_fee_tier_bp=be_fee_bp,
        breakeven_swap_size_usd=be_swap_usd,
        required_margin_usd=req_margin,
        annualized_romc=romc,
        go_decision=go,
        channel_result=ch_res,
        executable=go,
        reject_reason=reason,
    )


# ---------------------------------------------------------------------------
# Vector 6: Cross-Domain Hybrid Flashloan + CEX/Perp Hedge & Intent-Solver
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CrossDomainSolverFlashResult:
    """Complete Vector 6 evaluation: hybrid 0-bp flashloan + perp hedge & solver flash-bridging."""

    opportunity_id: str
    chain: str
    hedge_venue: str
    solver_venue: str
    provider_name: str
    provider_fee_bp: float
    fill_notional_usd: float
    daily_fill_count: float
    daily_settled_notional_usd: float
    posted_margin_usd: float
    capital_velocity_multiplier: float
    gross_spread_bp: float
    all_in_variable_cost_bp: float
    flashloan_fee_per_fill_usd: float
    gas_per_fill_usd: float
    latency_risk_per_fill_usd: float
    expected_leg_mismatch_loss_per_fill_usd: float
    tail_leg_mismatch_stress_loss_usd: float
    stress_loss_pct_of_margin: float
    gross_profit_per_fill_usd: float
    builder_tip_per_fill_usd: float
    expected_net_profit_per_fill_usd: float
    daily_expected_net_profit_usd: float
    annualized_romc: float
    naive_spot_capital_usd: float
    naive_spot_annualized_romc: float
    romc_uplift_multiple: float
    channel_result: ExecutionChannelResult
    executable: bool
    reject_reason: Optional[str] = None

    def to_opportunity(self) -> VectorOpportunity:
        # Stress-adjusted daily EV deducts amortized tail stress buffer (1% daily tail weight)
        stress_ev = self.daily_expected_net_profit_usd - 0.01 * self.tail_leg_mismatch_stress_loss_usd
        return VectorOpportunity(
            opportunity_id=self.opportunity_id,
            vector=VECTOR_6_CROSS_SOLVER,
            chain=self.chain,
            provider_name=self.provider_name,
            provider_fee_bp=self.provider_fee_bp,
            channel=self.channel_result.channel,
            flashloan_notional_usd=self.fill_notional_usd,
            required_margin_usd=self.posted_margin_usd,
            gross_profit_usd=self.gross_profit_per_fill_usd * self.daily_fill_count,
            gas_cost_usd=self.gas_per_fill_usd * self.daily_fill_count,
            builder_tip_usd=self.builder_tip_per_fill_usd * self.daily_fill_count,
            expected_revert_loss_usd=self.channel_result.expected_revert_loss_usd * self.daily_fill_count,
            expected_net_profit_usd=self.daily_expected_net_profit_usd,
            tail_stress_loss_usd=self.tail_leg_mismatch_stress_loss_usd,
            stress_adjusted_ev_usd=stress_ev,
            daily_settled_notional_usd=self.daily_settled_notional_usd,
            daily_expected_net_profit_usd=self.daily_expected_net_profit_usd,
            capital_velocity_multiplier=self.capital_velocity_multiplier,
            annualized_romc=self.annualized_romc,
            executable=self.executable,
            reject_reason=self.reject_reason,
            metadata={
                "hedge_venue": self.hedge_venue,
                "solver_venue": self.solver_venue,
                "daily_fill_count": float(self.daily_fill_count),
                "capital_velocity_multiplier": float(self.capital_velocity_multiplier),
                "romc_uplift_multiple": _json_float(self.romc_uplift_multiple),
                "stress_loss_pct_of_margin": float(self.stress_loss_pct_of_margin),
            },
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "opportunity_id": self.opportunity_id,
            "vector": VECTOR_6_CROSS_SOLVER,
            "chain": self.chain,
            "hedge_venue": self.hedge_venue,
            "solver_venue": self.solver_venue,
            "provider_name": self.provider_name,
            "provider_fee_bp": float(self.provider_fee_bp),
            "fill_notional_usd": float(self.fill_notional_usd),
            "daily_fill_count": float(self.daily_fill_count),
            "daily_settled_notional_usd": float(self.daily_settled_notional_usd),
            "posted_margin_usd": float(self.posted_margin_usd),
            "capital_velocity_multiplier": float(self.capital_velocity_multiplier),
            "gross_spread_bp": float(self.gross_spread_bp),
            "all_in_variable_cost_bp": float(self.all_in_variable_cost_bp),
            "flashloan_fee_per_fill_usd": float(self.flashloan_fee_per_fill_usd),
            "gas_per_fill_usd": float(self.gas_per_fill_usd),
            "latency_risk_per_fill_usd": float(self.latency_risk_per_fill_usd),
            "expected_leg_mismatch_loss_per_fill_usd": float(self.expected_leg_mismatch_loss_per_fill_usd),
            "tail_leg_mismatch_stress_loss_usd": float(self.tail_leg_mismatch_stress_loss_usd),
            "stress_loss_pct_of_margin": float(self.stress_loss_pct_of_margin),
            "gross_profit_per_fill_usd": float(self.gross_profit_per_fill_usd),
            "builder_tip_per_fill_usd": float(self.builder_tip_per_fill_usd),
            "expected_net_profit_per_fill_usd": float(self.expected_net_profit_per_fill_usd),
            "daily_expected_net_profit_usd": float(self.daily_expected_net_profit_usd),
            "annualized_romc": _json_float(self.annualized_romc),
            "naive_spot_capital_usd": float(self.naive_spot_capital_usd),
            "naive_spot_annualized_romc": _json_float(self.naive_spot_annualized_romc),
            "romc_uplift_multiple": _json_float(self.romc_uplift_multiple),
            "channel_result": self.channel_result.to_dict(),
            "executable": bool(self.executable),
            "reject_reason": self.reject_reason,
        }


def evaluate_cross_domain_solver_flash(
    *,
    fill_notional_usd: float,
    gross_spread_bp: float,
    daily_fill_count: float = 20.0,
    perp_leverage: float = 5.0,
    margin_safety_buffer_frac: float = 0.35,
    max_concurrent_fills: int = 1,
    posted_margin_usd: Optional[float] = None,
    dex_fee_bp: float = 1.0,
    perp_fee_bp: float = HL_PERP_TAKER_BP,
    perp_slippage_bp: float = HL_SLIP_LARGE_BP,
    rebalance_cost_bp: float = 0.5,
    hedge_latency_s: float = 0.40,
    annual_volatility: float = 0.80,
    leg_mismatch_prob: float = 0.015,
    mismatch_unwind_slippage_bp: float = 35.0,
    stress_vol_sigma: float = 3.0,
    max_stress_loss_frac_of_margin: float = 0.50,
    provider: Optional[Union[str, FlashProvider]] = None,
    chain: str = "arbitrum",
    hedge_venue: str = "hypercore_perp",
    solver_venue: str = "cow_uniswapx_fusion",
    gas_cost_usd: float = 0.15,
    l2_blob_fee_usd: float = 0.03,
    channel: str = CHANNEL_PRIVATE_BUNDLE,
    builder_tip_share: Optional[float] = 0.20,
    win_probability: Optional[float] = 0.85,
    revert_gas_usd: Optional[float] = None,
    min_profit_usd: float = 0.0,
    opportunity_id: Optional[str] = None,
) -> CrossDomainSolverFlashResult:
    """Evaluate Vector 6: Hybrid 0-bp flashloan + CEX/HyperCore perp hedge & intent-solver bridging."""
    q_fill = _require_pos("fill_notional_usd", fill_notional_usd)
    if not math.isfinite(gross_spread_bp):
        raise ValueError(f"gross_spread_bp must be finite, got {gross_spread_bp!r}")
    n_fills = _require_pos("daily_fill_count", daily_fill_count)
    lev = _require_pos("perp_leverage", perp_leverage)
    buf = _require_nonneg("margin_safety_buffer_frac", margin_safety_buffer_frac)
    n_conc = int(max_concurrent_fills)
    if n_conc < 1:
        raise ValueError(f"max_concurrent_fills must be >= 1, got {max_concurrent_fills}")
    f_dex = _require_nonneg("dex_fee_bp", dex_fee_bp)
    f_perp = _require_nonneg("perp_fee_bp", perp_fee_bp)
    f_slip = _require_nonneg("perp_slippage_bp", perp_slippage_bp)
    f_rebal = _require_nonneg("rebalance_cost_bp", rebalance_cost_bp)
    h_lat = _require_nonneg("hedge_latency_s", hedge_latency_s)
    vol = _require_nonneg("annual_volatility", annual_volatility)
    p_mis = _require_prob("leg_mismatch_prob", leg_mismatch_prob, allow_one=True)
    mis_slip_bp = _require_nonneg("mismatch_unwind_slippage_bp", mismatch_unwind_slippage_bp)
    k_sigma = _require_pos("stress_vol_sigma", stress_vol_sigma)
    max_stress_frac = _require_prob("max_stress_loss_frac_of_margin", max_stress_loss_frac_of_margin, allow_one=True)
    g_exec = _require_nonneg("gas_cost_usd", gas_cost_usd)
    g_blob = _require_nonneg("l2_blob_fee_usd", l2_blob_fee_usd)

    op_id = opportunity_id or f"V6:{chain}:{solver_venue}:{hedge_venue}"

    if provider is not None:
        prov = resolve_flash_provider(provider)
        if prov.deprecated or not prov.active or not _provider_chain_compatible(prov, chain):
            raise ValueError(f"Flashloan provider {prov.name!r} unavailable on chain {chain!r}")
        if prov.available_liquidity_usd < q_fill:
            raise ValueError(f"Provider {prov.name!r} liquidity below fill_notional_usd {q_fill}")
    else:
        sel = select_optimal_flash_provider(q_fill, chain=chain)
        if sel.selected is None:
            raise ValueError(f"No compatible sufficient-liquidity flashloan provider on {chain!r}")
        prov = sel.selected

    phi = prov.fee_rate
    eff_gas_exec = g_exec + prov.gas_overhead_usd * _chain_gas_scale(chain)
    gas_per_fill = eff_gas_exec + g_blob

    min_req_margin = (n_conc * q_fill / lev) * (1.0 + buf)
    margin = min_req_margin if posted_margin_usd is None else _require_pos("posted_margin_usd", posted_margin_usd)

    fl_fee_fill = q_fill * phi
    var_cost_bp = prov.fee_bp + f_dex + f_perp + f_slip + f_rebal
    gross_edge_fill = q_fill * (gross_spread_bp / BP_DIVISOR)
    var_cost_fill = q_fill * (var_cost_bp / BP_DIVISOR)

    sqrt_dt = math.sqrt(h_lat / SECONDS_PER_YEAR)
    lat_risk_fill = q_fill * 0.5 * vol * sqrt_dt
    exp_mis_loss_fill = p_mis * q_fill * (mis_slip_bp / BP_DIVISOR)
    tail_mis_stress = q_fill * (k_sigma * vol * sqrt_dt + (mis_slip_bp / BP_DIVISOR))

    gross_profit_fill = gross_edge_fill - var_cost_fill - lat_risk_fill - exp_mis_loss_fill

    ch_res = compute_execution_channel_ev(
        gross_profit_fill,
        eff_gas_exec,
        channel=channel,
        l2_blob_fee_usd=g_blob,
        builder_tip_share=builder_tip_share,
        win_probability=win_probability,
        revert_gas_usd=revert_gas_usd,
        min_profit_usd=min_profit_usd,
    )

    net_per_fill = ch_res.expected_net_profit_usd
    daily_notional = n_fills * q_fill
    daily_net = n_fills * net_per_fill
    cvm = daily_notional / margin
    ann_romc = (daily_net * DAYS_PER_YEAR) / margin

    # Naive pre-positioned spot comparison (holds on-chain spot balance + perp margin)
    naive_spot_cap = margin + (n_conc * q_fill)
    naive_romc = (daily_net * DAYS_PER_YEAR) / naive_spot_cap
    uplift = (ann_romc / naive_romc) if naive_romc > 0.0 else (naive_spot_cap / margin)

    stress_pct_margin = (tail_mis_stress / margin) * 100.0

    reject_reason: Optional[str] = None
    if margin < min_req_margin - 1e-9:
        reject_reason = "posted_margin_below_leverage_requirement"
    elif tail_mis_stress >= max_stress_frac * margin:
        reject_reason = "leg_mismatch_stress_breaches_margin_limit"
    elif gross_profit_fill <= 0.0:
        reject_reason = "spread_below_all_in_costs_and_leg_risk"
    elif not ch_res.executable:
        reject_reason = ch_res.reject_reason

    executable = reject_reason is None

    return CrossDomainSolverFlashResult(
        opportunity_id=op_id,
        chain=chain,
        hedge_venue=hedge_venue,
        solver_venue=solver_venue,
        provider_name=prov.name,
        provider_fee_bp=prov.fee_bp,
        fill_notional_usd=q_fill,
        daily_fill_count=n_fills,
        daily_settled_notional_usd=daily_notional,
        posted_margin_usd=margin,
        capital_velocity_multiplier=cvm,
        gross_spread_bp=float(gross_spread_bp),
        all_in_variable_cost_bp=var_cost_bp,
        flashloan_fee_per_fill_usd=fl_fee_fill,
        gas_per_fill_usd=gas_per_fill,
        latency_risk_per_fill_usd=lat_risk_fill,
        expected_leg_mismatch_loss_per_fill_usd=exp_mis_loss_fill,
        tail_leg_mismatch_stress_loss_usd=tail_mis_stress,
        stress_loss_pct_of_margin=stress_pct_margin,
        gross_profit_per_fill_usd=gross_profit_fill,
        builder_tip_per_fill_usd=ch_res.builder_tip_usd,
        expected_net_profit_per_fill_usd=net_per_fill,
        daily_expected_net_profit_usd=daily_net,
        annualized_romc=ann_romc,
        naive_spot_capital_usd=naive_spot_cap,
        naive_spot_annualized_romc=naive_romc,
        romc_uplift_multiple=uplift,
        channel_result=ch_res,
        executable=executable,
        reject_reason=reject_reason,
    )


# ---------------------------------------------------------------------------
# 3. Unified Multi-Vector Allocator & Capital-Efficiency Ranker
# ---------------------------------------------------------------------------

CandidateLike = Union[
    VectorOpportunity,
    AtomicDexArbResult,
    OevLiquidationFlashResult,
    PegMintRedeemFlashResult,
    AtomicRefiLoopResult,
    JitLiquidityFlashResult,
    CrossDomainSolverFlashResult,
]


def _normalize_opportunity(item: CandidateLike) -> VectorOpportunity:
    if isinstance(item, VectorOpportunity):
        return item
    if hasattr(item, "to_opportunity"):
        return item.to_opportunity()
    raise TypeError(f"Unsupported candidate type: {type(item).__name__}")


def rank_flashloan_opportunities(
    candidates: Sequence[CandidateLike],
    *,
    total_margin_budget_usd: float = 100_000.0,
    max_gas_budget_usd: float = 500.0,
    max_stress_loss_budget_usd: float = 25_000.0,
    max_single_vector_margin_frac: float = 1.0,
    min_net_profit_usd: float = 0.0,
    min_romc_ann: float = 0.0,
    rank_by: str = "composite",  # "net_profit_usd" | "annualized_romc" | "composite"
) -> Dict[str, Any]:
    """Filter, rank, and budget-allocate heterogeneous opportunities across all 6 vectors.

    Returns a strictly JSON-serializable dry-run institutional allocation plan
    with `mode="DRY_RUN_PLAN_ONLY"` and `live_execution_enabled=False`.
    """
    margin_cap = _require_pos("total_margin_budget_usd", total_margin_budget_usd)
    gas_cap = _require_nonneg("max_gas_budget_usd", max_gas_budget_usd)
    stress_cap = _require_nonneg("max_stress_loss_budget_usd", max_stress_loss_budget_usd)
    vec_frac = _require_prob("max_single_vector_margin_frac", max_single_vector_margin_frac, allow_one=True)
    if vec_frac <= 0.0:
        raise ValueError("max_single_vector_margin_frac must be > 0")
    min_prof = _require_nonneg("min_net_profit_usd", min_net_profit_usd)
    min_romc = _require_nonneg("min_romc_ann", min_romc_ann)

    rk = str(rank_by).strip().lower()
    if rk not in {"net_profit_usd", "annualized_romc", "composite"}:
        raise ValueError(f"rank_by must be 'net_profit_usd', 'annualized_romc', or 'composite', got {rank_by!r}")

    normalized = [_normalize_opportunity(c) for c in candidates]
    eligible: List[VectorOpportunity] = []
    rejected: List[Dict[str, Any]] = []

    for opp in normalized:
        if not opp.executable:
            rejected.append({
                "opportunity_id": opp.opportunity_id,
                "vector": opp.vector,
                "reject_reason": opp.reject_reason or "not_executable",
                "expected_net_profit_usd": float(opp.expected_net_profit_usd),
                "annualized_romc": _json_float(opp.annualized_romc),
            })
        elif opp.expected_net_profit_usd <= min_prof or opp.expected_net_profit_usd <= 0.0:
            rejected.append({
                "opportunity_id": opp.opportunity_id,
                "vector": opp.vector,
                "reject_reason": "below_min_net_profit",
                "expected_net_profit_usd": float(opp.expected_net_profit_usd),
                "annualized_romc": _json_float(opp.annualized_romc),
            })
        elif opp.stress_adjusted_ev_usd <= 0.0:
            rejected.append({
                "opportunity_id": opp.opportunity_id,
                "vector": opp.vector,
                "reject_reason": "non_positive_post_stress_ev",
                "expected_net_profit_usd": float(opp.expected_net_profit_usd),
                "annualized_romc": _json_float(opp.annualized_romc),
            })
        elif opp.annualized_romc < min_romc:
            rejected.append({
                "opportunity_id": opp.opportunity_id,
                "vector": opp.vector,
                "reject_reason": "below_min_romc",
                "expected_net_profit_usd": float(opp.expected_net_profit_usd),
                "annualized_romc": _json_float(opp.annualized_romc),
            })
        else:
            eligible.append(opp)

    # Compute dual ranks (by net USD profit AND by annualized RoMC)
    by_profit_ids = [
        o.opportunity_id
        for o in sorted(eligible, key=lambda o: (-o.expected_net_profit_usd, -o.annualized_romc, o.opportunity_id))
    ]
    by_romc_ids = [
        o.opportunity_id
        for o in sorted(eligible, key=lambda o: (-o.annualized_romc, -o.expected_net_profit_usd, o.opportunity_id))
    ]
    profit_rank_map = {oid: idx + 1 for idx, oid in enumerate(by_profit_ids)}
    romc_rank_map = {oid: idx + 1 for idx, oid in enumerate(by_romc_ids)}

    def _priority_key(opp: VectorOpportunity) -> Tuple[float, float, str]:
        if rk == "net_profit_usd":
            return (-opp.expected_net_profit_usd, -opp.annualized_romc, opp.opportunity_id)
        if rk == "annualized_romc":
            return (-opp.annualized_romc, -opp.expected_net_profit_usd, opp.opportunity_id)
        # Composite risk-adjusted capital efficiency: geometric blend of post-stress EV and RoMC
        score = math.sqrt(max(0.0, opp.stress_adjusted_ev_usd) * max(0.0, opp.annualized_romc))
        return (-score, -opp.expected_net_profit_usd, opp.opportunity_id)

    ordered = sorted(eligible, key=_priority_key)

    used_margin = 0.0
    used_gas = 0.0
    used_stress = 0.0
    vec_margin: Dict[str, float] = {}
    vec_summary: Dict[str, Dict[str, float]] = {}

    selected_plan: List[Dict[str, Any]] = []
    tot_expected_net = 0.0
    tot_daily_net = 0.0
    tot_daily_notional = 0.0
    tot_flash_notional = 0.0
    tot_tips = 0.0
    tot_rev_loss = 0.0

    for opp in ordered:
        v_used = vec_margin.get(opp.vector, 0.0)
        if used_margin + opp.required_margin_usd > margin_cap + 1e-9:
            rejected.append({
                "opportunity_id": opp.opportunity_id,
                "vector": opp.vector,
                "reject_reason": "margin_budget_exceeded",
                "expected_net_profit_usd": float(opp.expected_net_profit_usd),
                "annualized_romc": _json_float(opp.annualized_romc),
            })
            continue
        if v_used + opp.required_margin_usd > (vec_frac * margin_cap) + 1e-9:
            rejected.append({
                "opportunity_id": opp.opportunity_id,
                "vector": opp.vector,
                "reject_reason": "vector_concentration_cap",
                "expected_net_profit_usd": float(opp.expected_net_profit_usd),
                "annualized_romc": _json_float(opp.annualized_romc),
            })
            continue
        if used_gas + opp.gas_cost_usd > gas_cap + 1e-9:
            rejected.append({
                "opportunity_id": opp.opportunity_id,
                "vector": opp.vector,
                "reject_reason": "gas_budget_exceeded",
                "expected_net_profit_usd": float(opp.expected_net_profit_usd),
                "annualized_romc": _json_float(opp.annualized_romc),
            })
            continue
        if used_stress + opp.tail_stress_loss_usd > stress_cap + 1e-9:
            rejected.append({
                "opportunity_id": opp.opportunity_id,
                "vector": opp.vector,
                "reject_reason": "stress_loss_budget_exceeded",
                "expected_net_profit_usd": float(opp.expected_net_profit_usd),
                "annualized_romc": _json_float(opp.annualized_romc),
            })
            continue

        used_margin += opp.required_margin_usd
        used_gas += opp.gas_cost_usd
        used_stress += opp.tail_stress_loss_usd
        vec_margin[opp.vector] = v_used + opp.required_margin_usd

        tot_expected_net += opp.expected_net_profit_usd
        tot_daily_net += opp.daily_expected_net_profit_usd
        tot_daily_notional += opp.daily_settled_notional_usd
        tot_flash_notional += opp.flashloan_notional_usd
        tot_tips += opp.builder_tip_usd
        tot_rev_loss += opp.expected_revert_loss_usd

        vs = vec_summary.setdefault(
            opp.vector,
            {
                "count": 0.0,
                "expected_net_profit_usd": 0.0,
                "daily_expected_net_profit_usd": 0.0,
                "required_margin_usd": 0.0,
                "flashloan_notional_usd": 0.0,
            },
        )
        vs["count"] += 1.0
        vs["expected_net_profit_usd"] += opp.expected_net_profit_usd
        vs["daily_expected_net_profit_usd"] += opp.daily_expected_net_profit_usd
        vs["required_margin_usd"] += opp.required_margin_usd
        vs["flashloan_notional_usd"] += opp.flashloan_notional_usd

        row = opp.to_dict()
        row["allocation_rank"] = len(selected_plan) + 1
        row["rank_by_net_profit"] = profit_rank_map[opp.opportunity_id]
        row["rank_by_romc"] = romc_rank_map[opp.opportunity_id]
        selected_plan.append(row)

    port_cvm = (tot_daily_notional / used_margin) if used_margin > 0.0 else 0.0
    port_romc = ((tot_daily_net * DAYS_PER_YEAR) / used_margin) if used_margin > 0.0 else 0.0
    budget_romc = (tot_daily_net * DAYS_PER_YEAR) / margin_cap

    return {
        "mode": MODE_DRY_RUN_PLAN_ONLY,
        "live_execution_enabled": False,
        "rank_by": rk,
        "budgets": {
            "total_margin_budget_usd": float(margin_cap),
            "max_gas_budget_usd": float(gas_cap),
            "max_stress_loss_budget_usd": float(stress_cap),
            "max_single_vector_margin_frac": float(vec_frac),
        },
        "selected_plan": selected_plan,
        "rejected": rejected,
        "portfolio_summary": {
            "total_candidates": int(len(normalized)),
            "selected_count": int(len(selected_plan)),
            "rejected_count": int(len(rejected)),
            "total_expected_net_profit_usd": float(tot_expected_net),
            "total_daily_expected_net_profit_usd": float(tot_daily_net),
            "total_flashloan_notional_usd": float(tot_flash_notional),
            "total_daily_settled_notional_usd": float(tot_daily_notional),
            "total_margin_allocated_usd": float(used_margin),
            "margin_utilization_frac": float(used_margin / margin_cap),
            "total_gas_allocated_usd": float(used_gas),
            "total_builder_tips_usd": float(tot_tips),
            "total_expected_revert_loss_usd": float(tot_rev_loss),
            "total_tail_stress_loss_usd": float(used_stress),
            "portfolio_capital_velocity_multiplier": float(port_cvm),
            "portfolio_annualized_romc_on_allocated": float(port_romc),
            "portfolio_annualized_romc_on_budget": float(budget_romc),
            "by_vector": {k: {m: float(v) for m, v in d.items()} for k, d in sorted(vec_summary.items())},
        },
    }


# ---------------------------------------------------------------------------
# 4. Strictly Causal Historical Stream Simulator
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FlashloanStreamEvent:
    """Single chronological event for strictly causal multi-vector replay.

    Causal clock discipline (`GROUND_TRUTH.md` §0.2 & §6):
      - `event_ts`: UTC epoch milliseconds when the opportunity becomes observable.
      - `quote_ts`: Optional UTC epoch ms of the underlying quote/oracle snapshot.
        Events with `quote_ts > event_ts` (future leak) or `event_ts - quote_ts > max_quote_age_ms`
        (stale quote) are strictly rejected.
      - Realized execution fields (`realized_reverted`, `realized_pnl_multiplier`,
        `realized_shock_usd`, `realized_tip_ratio`) are applied ONLY to post-decision settlement,
        never read prior to decision gating.
    """

    event_ts: int
    opportunity: CandidateLike
    quote_ts: Optional[int] = None
    realized_reverted: bool = False
    realized_pnl_multiplier: float = 1.0
    realized_shock_usd: float = 0.0
    realized_tip_ratio: Optional[float] = None


def simulate_flashloan_stream_causal(
    events: Sequence[FlashloanStreamEvent],
    *,
    initial_margin_capital_usd: float = 100_000.0,
    max_quote_age_ms: Optional[int] = 5_000,
    daily_gas_budget_usd: float = 1_000.0,
    max_intraday_drawdown_usd: float = 10_000.0,
    max_causal_revert_rate: float = 0.65,
    revert_ewma_alpha: float = 0.20,
    min_events_before_revert_gate: int = 5,
    min_expected_net_profit_usd: float = 0.0,
    replay_end_ts: Optional[int] = None,
) -> Dict[str, Any]:
    """Strictly causal chronological replay across heterogeneous 6-vector flashloan events.

    Guarantees (`GROUND_TRUTH.md` §0.2 & §6):
      - Strict monotonicity: raises `ValueError` if `event_ts` ever decreases.
      - Zero lookahead: decision at step `i` uses ONLY event `i` (with `quote_ts <= event_ts`)
        and causal running state accumulated strictly from steps `0 .. i-1`.
      - Modifying or shuffling ANY event with timestamp > `cutoff_ts` changes NOTHING
        (bit-for-bit identical) for every event at or before `cutoff_ts`.
      - Multi-day carry/refinancing events (e.g. Vector 4) settle ONLY their one-off
        execution cashflow (`-one_tx_cost_usd - shock`) on the execution tick, separate
        pure gas from non-gas execution costs (flashloan fee / swap slippage), and accrue
        modeled horizon carry strictly pro-rata over actual elapsed time up to `holding_horizon_days`.
      - Tracks realized vs expected PnL, builder tips, gas & revert burn, revert rate,
        Capital Velocity Multiplier, horizon-consistent annualized RoMC, and max intraday drawdown.
    """
    init_margin = _require_pos("initial_margin_capital_usd", initial_margin_capital_usd)
    if max_quote_age_ms is not None and max_quote_age_ms < 0:
        raise ValueError(f"max_quote_age_ms must be >= 0, got {max_quote_age_ms}")
    day_gas_cap = _require_nonneg("daily_gas_budget_usd", daily_gas_budget_usd)
    max_dd_cap = _require_pos("max_intraday_drawdown_usd", max_intraday_drawdown_usd)
    max_rev_rate = _require_prob("max_causal_revert_rate", max_causal_revert_rate, allow_one=True)
    alpha_rev = _require_prob("revert_ewma_alpha", revert_ewma_alpha, allow_one=True)
    min_ev_gate = max(1, int(min_events_before_revert_gate))
    min_ev_usd = _require_nonneg("min_expected_net_profit_usd", min_expected_net_profit_usd)

    prev_ts: Optional[int] = None
    current_day: Optional[int] = None
    day_gas_used = 0.0
    day_pnl = 0.0
    day_peak_pnl = 0.0
    max_intraday_dd_usd = 0.0
    intraday_halted = False

    ewma_revert_rate = 0.0
    attempts = 0
    executed_fills = 0
    reverts = 0
    skipped = 0

    tot_expected_net = 0.0
    tot_realized_net = 0.0
    tot_execution_cashflow = 0.0
    tot_accrued_carry = 0.0
    tot_modeled_horizon_carry = 0.0
    tot_modeled_horizon_npv = 0.0
    tot_non_gas_exec_cost = 0.0
    tot_tips_paid = 0.0
    tot_gas_paid = 0.0
    tot_revert_gas = 0.0
    tot_flash_notional = 0.0
    max_margin_used = 0.0

    atomic_expected_net_sum = 0.0
    horizon_expected_entries: List[Tuple[float, float]] = []
    horizon_modeled_entries: List[Tuple[float, float]] = []
    active_carry_positions: List[Dict[str, Any]] = []

    per_vector_realized: Dict[str, float] = {}
    per_vector_expected: Dict[str, float] = {}
    ledger: List[Dict[str, Any]] = []

    first_ts: Optional[int] = None
    last_ts: Optional[int] = None

    def _accrue_carry_until(target_ts: int, day_start_ms: Optional[int]) -> Tuple[float, float]:
        """Accrue open multi-day carry schedules strictly over (last_accrued_ts, min(target_ts, end_ts)]."""
        step_total = 0.0
        step_on_day = 0.0
        for pos in active_carry_positions:
            last_acc = pos["last_accrued_ts"]
            end_acc = min(target_ts, pos["end_ts"])
            if end_acc <= last_acc:
                continue
            dt_days = (end_acc - last_acc) / 86_400_000.0
            delta = pos["daily_carry_usd"] * dt_days
            pos["last_accrued_ts"] = end_acc
            pos["accrued_usd"] += delta
            step_total += delta
            vec = pos["vector"]
            per_vector_realized[vec] = per_vector_realized.get(vec, 0.0) + delta
            if day_start_ms is not None:
                day_lo = max(last_acc, day_start_ms)
                if end_acc > day_lo:
                    step_on_day += pos["daily_carry_usd"] * ((end_acc - day_lo) / 86_400_000.0)
        return step_total, step_on_day

    for idx, ev in enumerate(events):
        ts = int(ev.event_ts)
        if prev_ts is not None and ts < prev_ts:
            raise ValueError(
                f"events must have non-decreasing event_ts: index {idx} has {ts} < previous {prev_ts}"
            )
        prev_ts = ts
        if first_ts is None:
            first_ts = ts
        last_ts = ts

        # Roll UTC day buckets strictly causally
        utc_day = ts // 86_400_000
        day_start_ms = utc_day * 86_400_000
        if current_day is None or utc_day != current_day:
            current_day = utc_day
            day_gas_used = 0.0
            day_pnl = 0.0
            day_peak_pnl = 0.0
            intraday_halted = False

        # Accrue strictly past-opened multi-day carry schedules up to current timestamp ts
        step_accrued_carry = 0.0
        if active_carry_positions:
            step_accrued_carry, day_accrued_carry = _accrue_carry_until(ts, day_start_ms)
            if step_accrued_carry != 0.0:
                tot_accrued_carry += step_accrued_carry
                tot_realized_net += step_accrued_carry
            if day_accrued_carry != 0.0:
                day_pnl += day_accrued_carry
                if day_pnl > day_peak_pnl:
                    day_peak_pnl = day_pnl
                cur_dd_acc = max(0.0, day_peak_pnl - day_pnl)
                if cur_dd_acc > max_intraday_dd_usd:
                    max_intraday_dd_usd = cur_dd_acc
                if cur_dd_acc >= max_dd_cap:
                    intraday_halted = True

        opp = _normalize_opportunity(ev.opportunity)

        # Causal pre-trade eligibility checks (strictly zero future information)
        skip_reason: Optional[str] = None
        if ev.quote_ts is not None:
            q_ts = int(ev.quote_ts)
            if q_ts > ts:
                skip_reason = "future_quote_timestamp_rejected"
            elif max_quote_age_ms is not None and (ts - q_ts) > max_quote_age_ms:
                skip_reason = "stale_quote_rejected"

        if skip_reason is None:
            if intraday_halted:
                skip_reason = "intraday_drawdown_halt"
            elif not opp.executable:
                skip_reason = opp.reject_reason or "not_executable"
            elif opp.expected_net_profit_usd <= min_ev_usd or opp.expected_net_profit_usd <= 0.0:
                skip_reason = "below_expected_ev_gate"
            elif opp.stress_adjusted_ev_usd <= 0.0:
                skip_reason = "non_positive_stress_ev"
            elif opp.required_margin_usd > init_margin:
                skip_reason = "exceeds_margin_capital"
            elif day_gas_used + opp.gas_cost_usd > day_gas_cap + 1e-9:
                skip_reason = "daily_gas_budget_exhausted"
            elif attempts >= min_ev_gate and ewma_revert_rate > max_rev_rate:
                skip_reason = "causal_revert_rate_circuit_breaker"

        if skip_reason is not None:
            skipped += 1
            ledger.append({
                "index": idx,
                "event_ts": ts,
                "opportunity_id": opp.opportunity_id,
                "vector": opp.vector,
                "status": "SKIPPED",
                "reason": skip_reason,
                "expected_net_pnl_usd": 0.0,
                "realized_net_pnl_usd": 0.0,
                "execution_cashflow_usd": 0.0,
                "accrued_carry_pnl_usd": float(step_accrued_carry),
                "modeled_horizon_npv_usd": 0.0,
                "holding_horizon_days": 0.0,
                "builder_tip_paid_usd": 0.0,
                "gas_paid_usd": 0.0,
                "non_gas_execution_cost_usd": 0.0,
                "cumulative_realized_pnl_usd": float(tot_realized_net),
                "intraday_drawdown_usd": float(max(0.0, day_peak_pnl - day_pnl)),
                "causal_ewma_revert_rate": float(ewma_revert_rate),
            })
            continue

        # Execute simulated dry-run event and settle realized outcome
        attempts += 1
        max_margin_used = max(max_margin_used, opp.required_margin_usd)
        tot_expected_net += opp.expected_net_profit_usd
        per_vector_expected[opp.vector] = per_vector_expected.get(opp.vector, 0.0) + opp.expected_net_profit_usd

        meta = opp.metadata or {}
        horizon_days = float(meta.get("holding_horizon_days", 0.0) or 0.0)
        is_horizon_carry = (
            bool(meta.get("is_horizon_carry", False))
            or (opp.vector == VECTOR_4_REFI_LOOP and horizon_days > 0.0)
        )
        if is_horizon_carry and horizon_days > 0.0:
            horizon_expected_entries.append((opp.expected_net_profit_usd, horizon_days))
        else:
            atomic_expected_net_sum += opp.expected_net_profit_usd

        non_gas_cost = 0.0
        modeled_npv_event = 0.0
        ev_horizon_days = horizon_days if (is_horizon_carry and horizon_days > 0.0) else 0.0

        if ev.realized_reverted:
            reverts += 1
            # Private bundles / OEV auctions burn $0 revert gas; public mempool burns revert gas
            if opp.channel == CHANNEL_PUBLIC_MEMPOOL:
                rev_gas = opp.gas_cost_usd * 0.60
            else:
                rev_gas = 0.0
            realized_pnl = -rev_gas - abs(float(ev.realized_shock_usd))
            exec_cashflow = realized_pnl
            tip_paid = 0.0
            gas_paid = rev_gas
            tot_revert_gas += rev_gas
            status = "REVERTED"
        elif is_horizon_carry and horizon_days > 0.0:
            executed_fills += 1
            tot_flash_notional += opp.flashloan_notional_usd
            # Multi-day carry/refinance: book ONLY one-off execution cashflow on entry;
            # never book future horizon NPV as instantaneous 1-tick realized PnL.
            gas_paid = float(meta.get("execution_gas_usd", opp.gas_cost_usd))
            one_tx_cost = float(meta.get("one_tx_cost_usd", opp.gas_cost_usd))
            non_gas_cost = float(meta.get("non_gas_execution_cost_usd", max(0.0, one_tx_cost - gas_paid)))
            modeled_carry_gross = float(
                meta.get("modeled_horizon_carry_usd", opp.expected_net_profit_usd + one_tx_cost)
            )
            scaled_modeled_carry = modeled_carry_gross * float(ev.realized_pnl_multiplier)
            tip_paid = opp.builder_tip_usd * max(0.0, float(ev.realized_pnl_multiplier))
            exec_cashflow = -(gas_paid + non_gas_cost + tip_paid) - float(ev.realized_shock_usd)
            realized_pnl = exec_cashflow
            modeled_npv_event = scaled_modeled_carry + exec_cashflow

            tot_non_gas_exec_cost += non_gas_cost
            tot_modeled_horizon_carry += scaled_modeled_carry
            tot_modeled_horizon_npv += modeled_npv_event
            horizon_modeled_entries.append((modeled_npv_event, horizon_days))

            end_ts = ts + int(round(horizon_days * 86_400_000.0))
            active_carry_positions.append({
                "start_ts": ts,
                "end_ts": end_ts,
                "last_accrued_ts": ts,
                "daily_carry_usd": scaled_modeled_carry / horizon_days,
                "vector": opp.vector,
                "opportunity_id": opp.opportunity_id,
                "total_modeled_carry_usd": scaled_modeled_carry,
                "accrued_usd": 0.0,
            })
            status = "FILLED"
        else:
            executed_fills += 1
            tot_flash_notional += opp.flashloan_notional_usd
            # Realized pre-tip surplus scaled by realized_pnl_multiplier
            realized_gross = opp.gross_profit_usd * float(ev.realized_pnl_multiplier)
            realized_pre_tip = realized_gross - opp.gas_cost_usd
            if ev.realized_tip_ratio is not None:
                tip_r = _require_prob("realized_tip_ratio", ev.realized_tip_ratio, allow_one=True)
                tip_paid = tip_r * max(0.0, realized_pre_tip)
            else:
                tip_paid = opp.builder_tip_usd * max(0.0, float(ev.realized_pnl_multiplier))
            realized_pnl = realized_pre_tip - tip_paid - float(ev.realized_shock_usd)
            exec_cashflow = realized_pnl
            gas_paid = opp.gas_cost_usd
            status = "FILLED"

        day_gas_used += gas_paid
        tot_gas_paid += gas_paid
        tot_tips_paid += tip_paid
        tot_execution_cashflow += exec_cashflow
        tot_realized_net += realized_pnl
        per_vector_realized[opp.vector] = per_vector_realized.get(opp.vector, 0.0) + realized_pnl

        day_pnl += realized_pnl
        if day_pnl > day_peak_pnl:
            day_peak_pnl = day_pnl
        cur_dd = max(0.0, day_peak_pnl - day_pnl)
        if cur_dd > max_intraday_dd_usd:
            max_intraday_dd_usd = cur_dd
        if cur_dd >= max_dd_cap:
            intraday_halted = True

        # Update causal revert EWMA strictly AFTER settlement (used only by future steps > idx)
        rev_ind = 1.0 if ev.realized_reverted else 0.0
        ewma_revert_rate = (
            rev_ind if attempts == 1 else (alpha_rev * rev_ind + (1.0 - alpha_rev) * ewma_revert_rate)
        )

        ledger.append({
            "index": idx,
            "event_ts": ts,
            "opportunity_id": opp.opportunity_id,
            "vector": opp.vector,
            "status": status,
            "reason": None,
            "expected_net_pnl_usd": float(opp.expected_net_profit_usd),
            "realized_net_pnl_usd": float(realized_pnl),
            "execution_cashflow_usd": float(exec_cashflow),
            "accrued_carry_pnl_usd": float(step_accrued_carry),
            "modeled_horizon_npv_usd": float(modeled_npv_event),
            "holding_horizon_days": float(ev_horizon_days),
            "builder_tip_paid_usd": float(tip_paid),
            "gas_paid_usd": float(gas_paid),
            "non_gas_execution_cost_usd": float(non_gas_cost),
            "cumulative_realized_pnl_usd": float(tot_realized_net),
            "intraday_drawdown_usd": float(cur_dd),
            "causal_ewma_revert_rate": float(ewma_revert_rate),
        })

    if replay_end_ts is not None and last_ts is not None:
        end_mark_ts = int(replay_end_ts)
        if end_mark_ts < last_ts:
            raise ValueError(f"replay_end_ts ({end_mark_ts}) must be >= last event_ts ({last_ts})")
        if end_mark_ts > last_ts:
            if active_carry_positions:
                tail_accrued, _ = _accrue_carry_until(end_mark_ts, None)
                if tail_accrued != 0.0:
                    tot_accrued_carry += tail_accrued
                    tot_realized_net += tail_accrued
            last_ts = end_mark_ts

    # Compute elapsed days for annualized RoMC and Capital Velocity Multiplier (minimum 1 day floor)
    if first_ts is not None and last_ts is not None and last_ts > first_ts:
        elapsed_days = max(1.0, (last_ts - first_ts) / 86_400_000.0)
    else:
        elapsed_days = 1.0

    revert_rate = (reverts / float(attempts)) if attempts > 0 else 0.0
    cvm = (tot_flash_notional / elapsed_days) / init_margin
    realized_romc = ((tot_realized_net / elapsed_days) * DAYS_PER_YEAR) / init_margin
    expected_daily_rate = (atomic_expected_net_sum / elapsed_days) + sum(
        npv_val / max(elapsed_days, h_val) for npv_val, h_val in horizon_expected_entries
    )
    expected_romc = (expected_daily_rate * DAYS_PER_YEAR) / init_margin
    modeled_horizon_daily_rate = sum(
        npv_val / max(elapsed_days, h_val) for npv_val, h_val in horizon_modeled_entries
    )
    modeled_horizon_romc = (modeled_horizon_daily_rate * DAYS_PER_YEAR) / init_margin
    unaccrued_horizon_carry = max(0.0, tot_modeled_horizon_carry - tot_accrued_carry)
    max_dd_pct = (max_intraday_dd_usd / init_margin) * 100.0

    return {
        "mode": MODE_DRY_RUN_PLAN_ONLY,
        "live_execution_enabled": False,
        "summary": {
            "total_events": int(len(events)),
            "attempts": int(attempts),
            "executed_fills": int(executed_fills),
            "reverts": int(reverts),
            "skipped": int(skipped),
            "revert_rate": float(revert_rate),
            "expected_net_pnl_usd": float(tot_expected_net),
            "realized_net_pnl_usd": float(tot_realized_net),
            "realized_execution_cashflow_usd": float(tot_execution_cashflow),
            "realized_accrued_carry_usd": float(tot_accrued_carry),
            "modeled_horizon_carry_usd": float(tot_modeled_horizon_carry),
            "modeled_horizon_npv_usd": float(tot_modeled_horizon_npv),
            "unaccrued_horizon_carry_usd": float(unaccrued_horizon_carry),
            "realization_ratio": (
                float(tot_realized_net / tot_expected_net) if abs(tot_expected_net) > 1e-12 else 0.0
            ),
            "total_builder_tips_paid_usd": float(tot_tips_paid),
            "total_gas_paid_usd": float(tot_gas_paid),
            "total_non_gas_execution_cost_usd": float(tot_non_gas_exec_cost),
            "total_revert_gas_usd": float(tot_revert_gas),
            "total_flashloan_notional_usd": float(tot_flash_notional),
            "initial_margin_capital_usd": float(init_margin),
            "max_margin_used_usd": float(max_margin_used),
            "elapsed_days": float(elapsed_days),
            "capital_velocity_multiplier": float(cvm),
            "expected_annualized_romc": float(expected_romc),
            "realized_annualized_romc": float(realized_romc),
            "modeled_horizon_annualized_romc": float(modeled_horizon_romc),
            "max_intraday_drawdown_usd": float(max_intraday_dd_usd),
            "max_intraday_drawdown_pct": float(max_dd_pct),
            "per_vector_expected_pnl_usd": {k: float(v) for k, v in sorted(per_vector_expected.items())},
            "per_vector_realized_pnl_usd": {k: float(v) for k, v in sorted(per_vector_realized.items())},
        },
        "events": ledger,
    }


# ---------------------------------------------------------------------------
# Wave 27 / 29-A Opt-In Hardening: Kamino ROUND_CEIL Fee Floor & Drift Blocklist
# ---------------------------------------------------------------------------

DRIFT_PROGRAM_ID: str = "dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH"
BLOCKED_DRIFT_IDENTIFIERS: frozenset[str] = frozenset(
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

KAMINO_KLEND_PROGRAM_ID: str = "KLend2g3cP87fffoy8q1mQqGKjrxjC8boSyAYavgmjD"
KAMINO_MAIN_MARKET: str = "7u3HeHxYDLhnCoErrtycNokbQYbWGzLs6JSDqGAv5PfF"
MARGINFI_V2_PROGRAM_ID: str = "MFv2hWf31Z9kbCa1snEPYctwafyhdvnV7FZnsebVacA"
KAMINO_FRACTION_ONE_SF: int = 1 << 60
KAMINO_U64_MAX: int = (1 << 64) - 1
KAMINO_MIN_ASSUMED_FEE_BP: int = 1
KAMINO_MAX_ASSUMED_FEE_BP: int = 500
BPS_DENOM_INT: int = 10_000
_USD_MICRO_SCALE: int = 1_000_000

_KAMINO_ALIASES: frozenset[str] = frozenset(
    {"kamino", "klend", "solana_kamino", "solana_kamino_reserve_fee", "kamino_lend"}
)
_MARGINFI_ALIASES: frozenset[str] = frozenset(
    {"marginfi", "marginfi_v2", "solana_marginfi", "solana_marginfi_v2_0bp"}
)
_EVM_VERIFIED_ZERO_BP_PROVIDERS: frozenset[str] = frozenset(
    {"uniswap_v4", "balancer_v3", "morpho_blue", "euler_v2"}
)


class DriftBlockedError(ValueError):
    """Raised fail-closed whenever a blocked Drift protocol venue, market, or program is supplied."""


def _w29_tokenize_ident(raw: str) -> Tuple[str, ...]:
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
    """Return True if ``value`` references blocked Drift / Drift V2 / Drift program ID."""
    if value is None or not isinstance(value, str):
        return False
    norm = value.strip().lower()
    if not norm:
        return False
    if norm in BLOCKED_DRIFT_IDENTIFIERS or DRIFT_PROGRAM_ID.lower() in norm:
        return True
    tokens = _w29_tokenize_ident(norm)
    return any(tok in ("drift", "driftv2", "driftprotocol") for tok in tokens)


def assert_not_drift(*values: Any, context: str = "flashloan_master_engine") -> None:
    """Fail closed with ``DriftBlockedError`` if any supplied identifier references Drift."""
    for val in values:
        if is_drift_blocked(val):
            raise DriftBlockedError(
                f"DRIFT_PROTOCOL_BLOCKED ({context}): hard-refused identifier {val!r}"
            )


def _w29_require_strict_int(
    value: Any,
    name: str,
    *,
    min_value: int = 0,
    max_value: Optional[int] = None,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an exact int (not bool/float), got {value!r}")
    if value < min_value:
        raise ValueError(f"{name} must be >= {min_value}, got {value}")
    if max_value is not None and value > max_value:
        raise ValueError(f"{name} must be <= {max_value}, got {value}")
    return value


def _w29_parse_decimal_str_to_rational(raw: str, name: str) -> Tuple[int, int]:
    """Parse a canonical finite base-10 numeric string into an exact reduced integer ratio (num, den)."""
    s = raw.strip()
    if not s:
        raise ValueError(f"{name} cannot be an empty string")
    low = s.lower()
    if low in {"nan", "+nan", "-nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"}:
        raise ValueError(f"{name} must be finite, got {raw!r}")
    sign = 1
    if s[0] == "+":
        s = s[1:]
    elif s[0] == "-":
        sign = -1
        s = s[1:]
    if not s:
        raise ValueError(f"{name} is not a valid decimal number: {raw!r}")
    exp10 = 0
    if "e" in s or "E" in s:
        parts = s.lower().split("e")
        if len(parts) != 2 or not parts[0] or not parts[1]:
            raise ValueError(f"{name} has invalid scientific notation: {raw!r}")
        mant_str, exp_str = parts
        try:
            exp10 = int(exp_str)
        except ValueError as exc:
            raise ValueError(f"{name} has invalid exponent: {raw!r}") from exc
        if abs(exp10) > 100:
            raise ValueError(f"{name} exponent out of safe range: {raw!r}")
    else:
        mant_str = s

    if "." in mant_str:
        dot_parts = mant_str.split(".")
        if len(dot_parts) != 2:
            raise ValueError(f"{name} has multiple decimal points: {raw!r}")
        whole_s, frac_s = dot_parts
        if not whole_s and not frac_s:
            raise ValueError(f"{name} is not a valid decimal number: {raw!r}")
        if (whole_s and not whole_s.isdigit()) or (frac_s and not frac_s.isdigit()):
            raise ValueError(f"{name} contains non-digit characters: {raw!r}")
        digits = (whole_s or "0") + frac_s
        exp10 -= len(frac_s)
    else:
        if not mant_str.isdigit():
            raise ValueError(f"{name} contains non-digit characters: {raw!r}")
        digits = mant_str

    num = sign * int(digits)
    if exp10 >= 0:
        num *= 10**exp10
        den = 1
    else:
        den = 10 ** (-exp10)
    g = math.gcd(abs(num), den)
    return num // g, den // g


def _w29_parse_exact_rational(
    value: Any,
    name: str,
    *,
    min_zero: bool = True,
    strictly_positive: bool = False,
) -> Tuple[int, int]:
    """Convert ``Decimal`` / ``int`` / ``str`` / finite ``float`` into an exact (num, den) ratio."""
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{name} must be a finite numeric value, got {value!r}")
    if isinstance(value, int):
        num, den = value, 1
    elif hasattr(value, "is_finite") and hasattr(value, "as_integer_ratio"):
        if not value.is_finite():
            raise ValueError(f"{name} must be finite, got {value!r}")
        num, den = value.as_integer_ratio()
    elif isinstance(value, str):
        num, den = _w29_parse_decimal_str_to_rational(value, name)
    elif isinstance(value, (float, np.floating)):
        fval = float(value)
        if not math.isfinite(fval):
            raise ValueError(f"{name} must be finite, got {value!r}")
        num, den = _w29_parse_decimal_str_to_rational(repr(fval), name)
    elif isinstance(value, np.integer):
        num, den = int(value), 1
    else:
        raise ValueError(f"{name} has unsupported numeric type {type(value).__name__}")

    if strictly_positive and num <= 0:
        raise ValueError(f"{name} must be > 0, got {value!r}")
    if min_zero and num < 0:
        raise ValueError(f"{name} must be >= 0, got {value!r}")
    return num, den


def _w29_ceil_div(numerator: int, denominator: int) -> int:
    if denominator <= 0:
        raise ValueError("denominator must be > 0")
    if numerator < 0:
        raise ValueError("numerator must be >= 0")
    if numerator == 0:
        return 0
    return -((-numerator) // denominator)


def _w29_format_exact_decimal(
    numerator: int,
    denominator: int,
    *,
    places: int = 8,
    round_ceil: bool = False,
) -> str:
    """Format exact non-negative ratio numerator/denominator as a canonical decimal string."""
    if denominator <= 0:
        raise ValueError("denominator must be > 0")
    neg = numerator < 0
    abs_num = abs(numerator)
    scale = 10**places
    scaled_num = abs_num * scale
    if round_ceil and not neg:
        scaled_int = _w29_ceil_div(scaled_num, denominator)
    else:
        q, r = divmod(scaled_num, denominator)
        if 2 * r > denominator or (2 * r == denominator and (q % 2 == 1)):
            q += 1
        scaled_int = q
    if scaled_int == 0:
        return "0"
    whole, frac = divmod(scaled_int, scale)
    prefix = "-" if neg else ""
    if places == 0 or frac == 0:
        return f"{prefix}{whole}"
    frac_s = str(frac).rjust(places, "0").rstrip("0")
    return f"{prefix}{whole}.{frac_s}"


@dataclass(frozen=True)
class KaminoFlashFeeQuote:
    """Exact integer / ceiling-rounded Solana flash-loan fee quote (Wave 27/29)."""

    provider: str
    program_id: str
    lending_market: str
    amount_raw: int
    protocol_fee_raw: int
    referral_fee_raw: int
    total_fee_raw: int
    repay_total_raw: int
    effective_fee_bp_ceil: int
    effective_fee_bp_exact_str: str
    flash_loan_fee_sf: Optional[int]
    referral_fee_bps: int
    verified_zero_bp: bool
    rounding_mode: str
    source: str
    execution_mode: str = EXECUTION_MODE
    live_order_capable: bool = LIVE_ORDER_CAPABLE

    def to_dict(self) -> Dict[str, Any]:
        return {
            "provider": self.provider,
            "program_id": self.program_id,
            "lending_market": self.lending_market,
            "amount_raw": int(self.amount_raw),
            "protocol_fee_raw": int(self.protocol_fee_raw),
            "referral_fee_raw": int(self.referral_fee_raw),
            "total_fee_raw": int(self.total_fee_raw),
            "repay_total_raw": int(self.repay_total_raw),
            "effective_fee_bp_ceil": int(self.effective_fee_bp_ceil),
            "effective_fee_bp_exact_str": self.effective_fee_bp_exact_str,
            "flash_loan_fee_sf": self.flash_loan_fee_sf,
            "referral_fee_bps": int(self.referral_fee_bps),
            "verified_zero_bp": bool(self.verified_zero_bp),
            "rounding_mode": self.rounding_mode,
            "source": self.source,
            "execution_mode": self.execution_mode,
            "live_order_capable": bool(self.live_order_capable),
        }


def compute_kamino_flash_fee_ceil(
    amount_raw: int,
    *,
    flash_loan_fee_sf: Optional[int] = None,
    referral_fee_bps: int = 0,
    assumed_fee_bp: Any = KAMINO_MIN_ASSUMED_FEE_BP,
    lending_market: str = KAMINO_MAIN_MARKET,
    program_id: str = KAMINO_KLEND_PROGRAM_ID,
    venue: str = "solana_kamino",
    reserve_active: bool = True,
    available_liquidity_raw: Optional[int] = None,
) -> KaminoFlashFeeQuote:
    """Compute exact Kamino Klend flash-loan fee using ``ROUND_CEIL`` with a 1-bp floor.

    Enforces:
      - Drift hard-blocklist on venue, program_id, and lending_market.
      - Verified Kamino Main Market pinning (`7u3HeHxYDLhnCoErrtycNokbQYbWGzLs6JSDqGAv5PfF`).
      - ``u64::MAX`` disabled-reserve sentinel fails closed (`KAMINO_FLASH_LOANS_DISABLED`).
      - Explicit 0-bp refusal for Kamino (0 bp is reserved strictly for verified MarginFi V2).
      - Exact integer ceiling division (bit-for-bit equivalent to infinite-precision Decimal ROUND_CEIL).
      - Conservative additive referral ceiling and 1-raw-unit klend non-zero floor.
    """
    assert_not_drift(venue, program_id, lending_market, context="compute_kamino_flash_fee_ceil")
    if not isinstance(reserve_active, bool):
        raise ValueError("reserve_active must be a bool")
    if not reserve_active:
        raise ValueError("KAMINO_RESERVE_INACTIVE: Kamino reserve is inactive; flash loan refused fail-closed")
    if not isinstance(lending_market, str) or lending_market.strip() != KAMINO_MAIN_MARKET:
        raise ValueError(
            f"UNVERIFIED_KAMINO_MARKET: expected {KAMINO_MAIN_MARKET!r}, got {lending_market!r}"
        )
    if not isinstance(program_id, str) or not program_id.strip():
        raise ValueError("program_id must be a non-empty string")

    amt = _w29_require_strict_int(amount_raw, "amount_raw", min_value=1, max_value=10**30)
    ref_bps = _w29_require_strict_int(referral_fee_bps, "referral_fee_bps", min_value=0, max_value=BPS_DENOM_INT)
    if available_liquidity_raw is not None:
        avail = _w29_require_strict_int(available_liquidity_raw, "available_liquidity_raw", min_value=0)
        if amt > avail:
            raise ValueError(
                f"KAMINO_INSUFFICIENT_LIQUIDITY: requested {amt} > available {avail}"
            )

    sf_out: Optional[int]
    if flash_loan_fee_sf is None:
        bp_num, bp_den = _w29_parse_exact_rational(assumed_fee_bp, "assumed_fee_bp", min_zero=True)
        # Explicit 0-bp refusal and 1-bp floor on Kamino (bp < 1 or bp > 500 rejected fail-closed)
        if bp_num < bp_den * KAMINO_MIN_ASSUMED_FEE_BP:
            raise ValueError(
                "KAMINO_ZERO_BP_REFUSED: Kamino flash fee must be >= 1 bp "
                "(0 bp is reserved strictly for verified MarginFi V2)"
            )
        if bp_num > bp_den * KAMINO_MAX_ASSUMED_FEE_BP:
            raise ValueError(
                f"assumed_fee_bp exceeds safe ceiling {KAMINO_MAX_ASSUMED_FEE_BP} bp"
            )
        protocol_fee = max(1, _w29_ceil_div(amt * bp_num, bp_den * BPS_DENOM_INT))
        sf_out = None
        source = "ASSUMED_CONSERVATIVE_BP_FLOOR"
    else:
        sf = _w29_require_strict_int(flash_loan_fee_sf, "flash_loan_fee_sf", min_value=0, max_value=KAMINO_U64_MAX)
        if sf == KAMINO_U64_MAX:
            raise ValueError(
                "KAMINO_FLASH_LOANS_DISABLED: reserve flashLoanFeeSf equals u64::MAX sentinel"
            )
        if sf > KAMINO_FRACTION_ONE_SF:
            raise ValueError(
                f"KAMINO_INVALID_FEE_SF: flash_loan_fee_sf ({sf}) exceeds 2**60 ({KAMINO_FRACTION_ONE_SF})"
            )
        if sf == 0:
            raise ValueError(
                "KAMINO_ZERO_BP_REFUSED: Kamino 0 bp flash fee is hard-refused; "
                "0 bp is reserved strictly for verified MarginFi V2"
            )
        protocol_fee = max(1, _w29_ceil_div(amt * sf, KAMINO_FRACTION_ONE_SF))
        sf_out = sf
        source = "DECODED_RESERVE_SF"

    referral_fee = (
        max(1, _w29_ceil_div(protocol_fee * ref_bps, BPS_DENOM_INT))
        if (protocol_fee > 0 and ref_bps > 0)
        else 0
    )
    total_fee = protocol_fee + referral_fee
    eff_bp_ceil = _w29_ceil_div(total_fee * BPS_DENOM_INT, amt)
    eff_bp_str = _w29_format_exact_decimal(total_fee * BPS_DENOM_INT, amt, places=6, round_ceil=True)

    return KaminoFlashFeeQuote(
        provider="solana_kamino",
        program_id=program_id.strip(),
        lending_market=KAMINO_MAIN_MARKET,
        amount_raw=amt,
        protocol_fee_raw=protocol_fee,
        referral_fee_raw=referral_fee,
        total_fee_raw=total_fee,
        repay_total_raw=amt + total_fee,
        effective_fee_bp_ceil=eff_bp_ceil,
        effective_fee_bp_exact_str=eff_bp_str,
        flash_loan_fee_sf=sf_out,
        referral_fee_bps=ref_bps,
        verified_zero_bp=False,
        rounding_mode="ROUND_CEIL",
        source=source,
    )


def quote_solana_flash_provider_v29(
    provider: str,
    amount_raw: int,
    *,
    flash_loan_fee_sf: Optional[int] = None,
    referral_fee_bps: int = 0,
    assumed_kamino_fee_bp: Any = KAMINO_MIN_ASSUMED_FEE_BP,
    lending_market: str = KAMINO_MAIN_MARKET,
    program_id: str = "",
    verified_marginfi_v2: bool = False,
    reserve_active: bool = True,
    available_liquidity_raw: Optional[int] = None,
) -> KaminoFlashFeeQuote:
    """Opt-in Wave 29 Solana flash-loan fee quoter: Kamino ROUND_CEIL >= 1 bp vs verified MarginFi V2 0 bp.

    Hard-blocks Drift everywhere (`dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH`, `"drift"`, `"drift_v2"`).
    """
    if not isinstance(provider, str) or not provider.strip():
        raise ValueError("provider must be a non-empty string")
    prov = provider.strip().lower()
    assert_not_drift(prov, program_id, lending_market, context="quote_solana_flash_provider_v29")

    if prov in _KAMINO_ALIASES:
        pid = program_id.strip() if program_id.strip() else KAMINO_KLEND_PROGRAM_ID
        return compute_kamino_flash_fee_ceil(
            amount_raw,
            flash_loan_fee_sf=flash_loan_fee_sf,
            referral_fee_bps=referral_fee_bps,
            assumed_fee_bp=assumed_kamino_fee_bp,
            lending_market=lending_market,
            program_id=pid,
            venue=prov,
            reserve_active=reserve_active,
            available_liquidity_raw=available_liquidity_raw,
        )

    if prov in _MARGINFI_ALIASES:
        amt = _w29_require_strict_int(amount_raw, "amount_raw", min_value=1, max_value=10**30)
        pid = program_id.strip() if program_id.strip() else MARGINFI_V2_PROGRAM_ID
        assert_not_drift(pid, context="quote_solana_flash_provider_v29")
        if not isinstance(verified_marginfi_v2, bool) or not verified_marginfi_v2:
            raise ValueError(
                "MARGINFI_V2_UNVERIFIED_0BP: 0 bp Solana flash loan requires verified_marginfi_v2=True"
            )
        if pid != MARGINFI_V2_PROGRAM_ID:
            raise ValueError(
                f"MARGINFI_V2_PROGRAM_MISMATCH: expected {MARGINFI_V2_PROGRAM_ID!r}, got {pid!r}"
            )
        if available_liquidity_raw is not None:
            avail = _w29_require_strict_int(available_liquidity_raw, "available_liquidity_raw", min_value=0)
            if amt > avail:
                raise ValueError(f"MARGINFI_INSUFFICIENT_LIQUIDITY: requested {amt} > available {avail}")
        return KaminoFlashFeeQuote(
            provider="solana_marginfi_v2",
            program_id=pid,
            lending_market="marginfi_v2_native",
            amount_raw=amt,
            protocol_fee_raw=0,
            referral_fee_raw=0,
            total_fee_raw=0,
            repay_total_raw=amt,
            effective_fee_bp_ceil=0,
            effective_fee_bp_exact_str="0",
            flash_loan_fee_sf=0,
            referral_fee_bps=0,
            verified_zero_bp=True,
            rounding_mode="EXACT_ZERO_VERIFIED",
            source="MARGINFI_V2_VERIFIED_0BP",
        )

    raise ValueError(
        f"UNSUPPORTED_SOLANA_FLASH_PROVIDER: {provider!r} "
        "(supported: 'solana_kamino', 'solana_marginfi' / 'marginfi_v2')"
    )


def select_optimal_flash_provider_v29(
    borrow_usd: Any,
    *,
    chain: str = "solana",
    providers: Optional[Sequence[Union[str, FlashProvider]]] = None,
    kamino_fee_sf: Optional[int] = None,
    kamino_assumed_fee_bp: Any = KAMINO_MIN_ASSUMED_FEE_BP,
    kamino_referral_fee_bps: int = 0,
    verified_marginfi_v2: bool = False,
    gas_scale: Optional[float] = None,
    strict_drift_error: bool = True,
) -> Dict[str, Any]:
    """Opt-in Wave 29 hardened flash-provider selector enforcing Drift blocklist & Kamino ROUND_CEIL floor.

    Unlike legacy `select_optimal_flash_provider` (preserved unchanged for backwards compatibility),
    this helper:
      - Hard-blocks any Drift venue/name/program ID (raises `DriftBlockedError` when `strict_drift_error=True`).
      - Refuses 0-bp Kamino assumptions (`kamino_fee_sf == 0` or `kamino_assumed_fee_bp < 1`) and
        `u64::MAX` disabled Kamino reserves fail-closed.
      - Prices Kamino with exact integer `ROUND_CEIL` micro-USD accounting (>= 1 bp floor).
      - Reserves 0 bp on Solana strictly for verified MarginFi V2 (`verified_marginfi_v2=True`).
    """
    assert_not_drift(chain, context="select_optimal_flash_provider_v29")
    b_num, b_den = _w29_parse_exact_rational(borrow_usd, "borrow_usd", min_zero=True, strictly_positive=True)
    borrow_micro = _w29_ceil_div(b_num * _USD_MICRO_SCALE, b_den)
    g_scale = _chain_gas_scale(chain) if gas_scale is None else _require_nonneg("gas_scale", gas_scale)
    gs_num, gs_den = _w29_parse_exact_rational(g_scale, "gas_scale", min_zero=True)

    raw_list = list(providers) if providers is not None else list(FLASH_PROVIDERS.values())
    drift_blocked: List[str] = []
    rejected_reasons: Dict[str, str] = {}
    feasible: List[Tuple[Tuple[int, int, int, str], Dict[str, Any]]] = []

    for item in raw_list:
        if isinstance(item, str):
            if is_drift_blocked(item):
                drift_blocked.append(item)
                if strict_drift_error:
                    raise DriftBlockedError(f"DRIFT_PROTOCOL_BLOCKED (select_optimal_flash_provider_v29): {item!r}")
                continue
            prov = resolve_flash_provider(item)
        elif isinstance(item, FlashProvider):
            if is_drift_blocked(item.name) or is_drift_blocked(item.display_name):
                drift_blocked.append(item.name)
                if strict_drift_error:
                    raise DriftBlockedError(
                        f"DRIFT_PROTOCOL_BLOCKED (select_optimal_flash_provider_v29): {item.name!r}"
                    )
                continue
            prov = item
        else:
            raise TypeError(f"provider entry must be str or FlashProvider, got {type(item).__name__}")

        if not _provider_chain_compatible(prov, chain):
            continue
        liq_num, liq_den = _w29_parse_exact_rational(
            prov.available_liquidity_usd, f"{prov.name}.available_liquidity_usd", min_zero=True
        )
        if liq_num * b_den < b_num * liq_den:
            rejected_reasons[prov.name] = "INSUFFICIENT_LIQUIDITY"
            continue

        pname = prov.name.strip().lower()
        gas_num, gas_den = _w29_parse_exact_rational(prov.gas_overhead_usd, f"{prov.name}.gas_overhead_usd")
        gas_micro = _w29_ceil_div(gas_num * gs_num * _USD_MICRO_SCALE, gas_den * gs_den)

        if pname in _KAMINO_ALIASES:
            # Explicit 0-bp Kamino refusal / u64::MAX disabled guard propagates fail-closed!
            q_kamino = compute_kamino_flash_fee_ceil(
                borrow_micro,
                flash_loan_fee_sf=kamino_fee_sf,
                referral_fee_bps=kamino_referral_fee_bps,
                assumed_fee_bp=kamino_assumed_fee_bp,
                venue=pname,
            )
            fee_micro = q_kamino.total_fee_raw
            eff_bp_ceil = q_kamino.effective_fee_bp_ceil
            fee_source = q_kamino.source
            verified_zero = False
        elif pname in _MARGINFI_ALIASES:
            if not verified_marginfi_v2:
                rejected_reasons[prov.name] = "MARGINFI_V2_UNVERIFIED_0BP"
                continue
            q_mfi = quote_solana_flash_provider_v29(
                "solana_marginfi",
                borrow_micro,
                verified_marginfi_v2=True,
            )
            fee_micro = q_mfi.total_fee_raw
            eff_bp_ceil = 0
            fee_source = q_mfi.source
            verified_zero = True
        else:
            fp_num, fp_den = _w29_parse_exact_rational(prov.fee_bp, f"{prov.name}.fee_bp", min_zero=True)
            fee_micro = _w29_ceil_div(borrow_micro * fp_num, fp_den * BPS_DENOM_INT)
            eff_bp_ceil = _w29_ceil_div(fee_micro * BPS_DENOM_INT, borrow_micro) if fee_micro > 0 else 0
            fee_source = (
                "EVM_VERIFIED_0BP_VAULT"
                if (fee_micro == 0 and pname in _EVM_VERIFIED_ZERO_BP_PROVIDERS)
                else "CATALOG_FEE_BP_CEIL"
            )
            verified_zero = bool(fee_micro == 0 and pname in _EVM_VERIFIED_ZERO_BP_PROVIDERS)

        total_micro = fee_micro + gas_micro
        liq_micro = _w29_ceil_div(liq_num * _USD_MICRO_SCALE, liq_den)
        rec = {
            "provider": prov.name,
            "chain": chain.strip().lower(),
            "borrow_usd_str": _w29_format_exact_decimal(b_num, b_den, places=6),
            "borrow_micro_usd": int(borrow_micro),
            "fee_micro_usd": int(fee_micro),
            "gas_micro_usd": int(gas_micro),
            "total_cost_micro_usd": int(total_micro),
            "fee_usd_str": _w29_format_exact_decimal(fee_micro, _USD_MICRO_SCALE, places=6, round_ceil=True),
            "gas_usd_str": _w29_format_exact_decimal(gas_micro, _USD_MICRO_SCALE, places=6, round_ceil=True),
            "total_cost_usd_str": _w29_format_exact_decimal(total_micro, _USD_MICRO_SCALE, places=6, round_ceil=True),
            "total_cost_usd": float(total_micro / _USD_MICRO_SCALE),
            "effective_fee_bp_ceil": int(eff_bp_ceil),
            "verified_zero_bp": verified_zero,
            "fee_source": fee_source,
            "rounding_mode": "ROUND_CEIL",
        }
        feasible.append(((total_micro, eff_bp_ceil, -liq_micro, prov.name), rec))

    if not feasible:
        return {
            "selected": None,
            "chain": chain.strip().lower(),
            "borrow_usd_str": _w29_format_exact_decimal(b_num, b_den, places=6),
            "drift_blocked": drift_blocked,
            "rejected_reasons": rejected_reasons,
            "reason": "NO_ELIGIBLE_PROVIDER_AFTER_W29_GUARDS",
            "execution_mode": EXECUTION_MODE,
            "live_order_capable": LIVE_ORDER_CAPABLE,
        }

    feasible.sort(key=lambda item: item[0])
    winner = feasible[0][1]
    return {
        "selected": winner,
        "chain": chain.strip().lower(),
        "borrow_usd_str": _w29_format_exact_decimal(b_num, b_den, places=6),
        "candidates_evaluated": len(raw_list),
        "drift_blocked": drift_blocked,
        "rejected_reasons": rejected_reasons,
        "reason": "OPTIMAL_W29_CEIL_SAFE_PROVIDER",
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
    }
