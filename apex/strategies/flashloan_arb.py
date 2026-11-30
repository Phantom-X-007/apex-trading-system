"""Pure Causal Flashloan & Cross-Venue Atomic Arbitrage Simulator.

Pure offline simulation module: stdlib + numpy only, zero network or execution I/O.
Adheres strictly to docs/GROUND_TRUTH.md sections 0 and 6 (math spec first,
pure deterministic functions, causal timestamp discipline, execution realism).

Mathematical Specification
--------------------------
1. Constant-Product AMM (`x * y = k` with input fee `f = fee_bp / 10_000`, `gamma = 1 - f`):
   Given positive pool reserves `(x, y)` = `(reserve_in, reserve_out)` and input `dx >= 0`:
       dy(dx) = (gamma * y * dx) / (x + gamma * dx)
   Spot (zero-size pre-fee) output per unit input: `P_spot = y / x`.
   Effective zero-size post-fee output per unit input: `P_eff(0) = gamma * y / x`.
   Pure AMM curve price impact (fraction in [0, 1)):
       impact(dx) = 1 - (dy / dx) / (gamma * y / x) = (gamma * dx) / (x + gamma * dx)
   Units: `dx` in input-token units (quote USD when leg 1 swaps Quote -> Base),
   `dy` in output-token units, fees and impacts in basis points (`1 bp = 1e-4`).

2. Two-Pool Atomic Flashloan Arbitrage (Quote A -> Base B on Pool 1, Base B -> Quote A on Pool 2):
   - Flash-borrow `dx >= 0` of Quote token A from a provider with fee rate `phi = fee_bp / 10_000`.
     Atomic repayment required at transaction end: `(1 + phi) * dx`.
   - Leg 1 (Pool 1, buy Base B with Quote A): reserves `(x1, y1)` = `(reserve_quote, reserve_base)`,
     fee multiplier `gamma1 = 1 - f1`:
         dy = (gamma1 * y1 * dx) / (x1 + gamma1 * dx)
   - Leg 2 (Pool 2, sell Base B for Quote A): reserves `(y2, x2)` = `(reserve_base, reserve_quote)`,
     fee multiplier `gamma2 = 1 - f2`:
         dx_out(dx) = (gamma2 * x2 * dy) / (y2 + gamma2 * dy)
                    = (N * dx) / (D0 + D1 * dx)
     where:
         N  = gamma1 * gamma2 * y1 * x2
         D0 = x1 * y2
         D1 = gamma1 * (y2 + gamma2 * y1)
   - Gross trading profit (after DEX fees on both legs and flashloan fee, before gas/tip/revert):
         Pi_gross(dx) = dx_out(dx) - (1 + phi) * dx
   - Strict concavity for all `dx >= 0`:
         d^2 Pi_gross / d(dx)^2 = -2 * N * D0 * D1 / (D0 + D1 * dx)^3 < 0.
   - Unique analytical global maximizer (written in scale-invariant, cancellation-free form):
         R = (gamma1 * gamma2 / (1 + phi)) * (y1 / x1) * (x2 / y2)
         If R <= 1: dx* = 0.0  (no arbitrage clears round-trip DEX + flashloan fees).
         If R >  1:
             sqrt_R_minus_1 = (R - 1) / (sqrt(R) + 1)
             dx* = (x1 * sqrt_R_minus_1) / (gamma1 * (1 + gamma2 * (y1 / y2)))
   - Because Pi_gross(dx) is strictly concave on [0, inf), clamping to any upper borrow cap
     `C = min(provider_cap, pool_cap, caller_cap)` yields exact constrained optimum `min(dx*, C)`.

3. Full Execution Friction Model (Gas, MEV Builder Auction Share, Revert Risk):
   - Fixed successful-execution gas cost in USD: `G >= 0`.
   - MEV builder auction share `tau in [0, 1)` (e.g., `0.90` on Ethereum L1 PBS/MEV-Boost
     vs. `0.05` on HyperEVM / L2 / Intafaced) paid on positive pre-tip surplus:
         S(dx)   = Pi_gross(dx) - G
         tip(dx) = tau * max(0, S(dx))
   - On-chain revert probability `p_rev in [0, 1)` and gas lost on revert `G_rev >= 0`
     (atomic flashloan loses zero principal on revert; only revert gas is burned; private
     Flashbots/Jito bundles with revert protection set `G_rev = 0.0`):
         E[Pi_net(dx)] = (1 - p_rev) * (S(dx) - tip(dx)) - p_rev * G_rev
   - Exact all-in break-even spot price ratio `(P2 / P1)_BE` (where `P_k = x_k / y_k`):
         G_eff = G + (p_rev * G_rev) / ((1 - p_rev) * (1 - tau))
         R_min = (1 + sqrt((G_eff * gamma1 * (1 + gamma2 * y1 / y2)) / ((1 + phi) * x1)))^2
         (P2 / P1)_BE = ((1 + phi) / (gamma1 * gamma2)) * R_min
         breakeven_spread_bp = 10_000 * ((P2 / P1)_BE - 1).

4. Cross-Venue CEX-DEX / Perp-DEX Break-Even Comparator:
   Compares expected net profit on identical notional `Q > 0` and gross spread `s_bp` between:
   - Atomic flashloan leg: zero working inventory, pays flashloan fee + DEX fees/impact +
     on-chain gas + MEV builder share `tau` + expected revert gas.
   - Pre-positioned inventory/margin leg: zero flashloan fee, requires working capital
     `K_inv = Q * (1 / L_cex + 1 / L_dex)` earning opportunity cost `r_cap` over rebalance
     horizon `rebalance_hours`, pays venue fees/slippage + lower/zero gas + non-atomic
     latency leg-risk `Q * k_adv * sigma_ann * sqrt(latency_s / SECONDS_PER_YEAR)` +
     amortized rebalance friction.

5. Causal Time-Stamp Discipline:
   Every `AmmPool` carries `timestamp_ms` (exchange/block event time). When `as_of_ms` is
   supplied to `scan_opportunities(...)` or `scan_opportunity_stream(...)`, pools with
   `timestamp_ms > as_of_ms` (future data) or `as_of_ms - timestamp_ms > max_quote_age_ms`
   (stale quotes) are strictly excluded. Cross-chain pairs are never paired as a single
   atomic flashloan.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import numpy as np

BP_DIVISOR = 10_000.0
HOURS_PER_YEAR = 8_760.0
SECONDS_PER_YEAR = 365.0 * 86_400.0
DEFAULT_MAX_QUOTE_AGE_MS = 5_000


@dataclass(frozen=True)
class FlashloanProvider:
    """Immutable specification of a flashloan liquidity source."""

    name: str
    display_name: str
    chain: str
    fee_bp: float
    active: bool = True
    deprecated: bool = False
    max_borrow_usd: float = math.inf
    mechanism: str = ""
    notes: str = ""

    @property
    def fee_rate(self) -> float:
        return self.fee_bp / BP_DIVISOR


FLASHLOAN_PROVIDERS: Dict[str, FlashloanProvider] = {
    "aave_v3": FlashloanProvider(
        name="aave_v3",
        display_name="Aave V3",
        chain="evm",
        fee_bp=5.0,
        active=True,
        deprecated=False,
        max_borrow_usd=50_000_000.0,
        mechanism="flashLoanSimple / flashLoan (FLASHLOAN_PREMIUM_TOTAL = 5 bp)",
        notes="Deep single-asset pools; 5 bp fee raises tight-spread break-even vs zero-fee peers.",
    ),
    "balancer_v2": FlashloanProvider(
        name="balancer_v2",
        display_name="Balancer V2 Vault",
        chain="evm",
        fee_bp=0.0,
        active=True,
        deprecated=False,
        max_borrow_usd=25_000_000.0,
        mechanism="Vault.flashLoan (0 bp governance fee)",
        notes="Zero-fee EVM flash liquidity across vault balances.",
    ),
    "balancer_v3": FlashloanProvider(
        name="balancer_v3",
        display_name="Balancer V3 Transient Vault",
        chain="evm",
        fee_bp=0.0,
        active=True,
        deprecated=False,
        max_borrow_usd=30_000_000.0,
        mechanism="Transient Vault unlock/settle (0 bp by design)",
        notes="Modern transient accounting vault; zero protocol flashloan fee.",
    ),
    "morpho_blue": FlashloanProvider(
        name="morpho_blue",
        display_name="Morpho Blue",
        chain="evm",
        fee_bp=0.0,
        active=True,
        deprecated=False,
        max_borrow_usd=40_000_000.0,
        mechanism="Singleton flashLoan + onMorphoFlashLoan callback (0 bp)",
        notes="Immutable singleton aggregate liquidity; zero fee.",
    ),
    "uniswap_v4": FlashloanProvider(
        name="uniswap_v4",
        display_name="Uniswap V4 Flash Accounting",
        chain="evm",
        fee_bp=0.0,
        active=True,
        deprecated=False,
        max_borrow_usd=40_000_000.0,
        mechanism="PoolManager EIP-1153 transient storage unlock/take/settle (0 bp)",
        notes="Zero fee and minimal multi-hop ERC-20 transfer gas via EIP-1153 delta netting.",
    ),
    "solana_marginfi": FlashloanProvider(
        name="solana_marginfi",
        display_name="Solana Marginfi",
        chain="solana",
        fee_bp=0.0,
        active=True,
        deprecated=False,
        max_borrow_usd=15_000_000.0,
        mechanism="Instruction-introspected atomic borrow/repay (0 bp)",
        notes="Pairs with Jito atomic bundles on Solana.",
    ),
    "solana_kamino": FlashloanProvider(
        name="solana_kamino",
        display_name="Solana Kamino Lend",
        chain="solana",
        fee_bp=0.0,
        active=True,
        deprecated=False,
        max_borrow_usd=20_000_000.0,
        mechanism="Atomic flash borrow/repay instruction pair (0 bp)",
        notes="Pairs with Jito atomic bundles on Solana.",
    ),
    "dydx_solo_legacy": FlashloanProvider(
        name="dydx_solo_legacy",
        display_name="Legacy dYdX Solo Margin (DEPRECATED)",
        chain="ethereum_legacy",
        fee_bp=0.0,
        active=False,
        deprecated=True,
        max_borrow_usd=0.0,
        mechanism="Legacy SoloMargin operate() (2 wei flat fee)",
        notes="Deprecated Nov 2021 (close-only; migrated to dYdX Chain). Blocked from active simulation.",
    ),
}


def get_provider(provider: str | FlashloanProvider) -> FlashloanProvider:
    """Resolve a provider key or instance against FLASHLOAN_PROVIDERS."""
    if isinstance(provider, FlashloanProvider):
        return provider
    key = str(provider).strip().lower()
    if key not in FLASHLOAN_PROVIDERS:
        raise KeyError(f"Unknown flashloan provider: {provider!r}")
    return FLASHLOAN_PROVIDERS[key]


@dataclass(frozen=True)
class AmmPool:
    """Snapshot of a constant-product (`x * y = k`) liquidity pool at `timestamp_ms`.

    Sign & unit convention:
      - `reserve_quote` (`x`): numeraire/quote token reserve (USD units, e.g., USDC).
      - `reserve_base`  (`y`): base asset reserve (base token units, e.g., WETH, HYPE).
      - Spot price of 1 unit of base in quote terms: `reserve_quote / reserve_base`.
      - `fee_bp`: input swap fee in basis points (`0 <= fee_bp < 10_000`).
      - `timestamp_ms`: exchange/block event time in epoch milliseconds (UTC).
    """

    pool_id: str
    venue: str
    chain: str
    base_token: str
    quote_token: str
    reserve_quote: float
    reserve_base: float
    fee_bp: float
    timestamp_ms: int = 0
    max_borrow_usd: float = math.inf

    def __post_init__(self) -> None:
        if not math.isfinite(self.reserve_quote) or self.reserve_quote <= 0.0:
            raise ValueError(f"reserve_quote must be finite and > 0, got {self.reserve_quote}")
        if not math.isfinite(self.reserve_base) or self.reserve_base <= 0.0:
            raise ValueError(f"reserve_base must be finite and > 0, got {self.reserve_base}")
        if not math.isfinite(self.fee_bp) or self.fee_bp < 0.0 or self.fee_bp >= BP_DIVISOR:
            raise ValueError(f"fee_bp must be in [0, 10000), got {self.fee_bp}")
        if self.max_borrow_usd < 0.0 or math.isnan(self.max_borrow_usd):
            raise ValueError(f"max_borrow_usd must be >= 0 or inf, got {self.max_borrow_usd}")

    @property
    def fee_rate(self) -> float:
        return self.fee_bp / BP_DIVISOR

    @property
    def gamma(self) -> float:
        return 1.0 - self.fee_rate

    @property
    def spot_price(self) -> float:
        """Quote per 1 unit of base (pre-fee mid)."""
        return self.reserve_quote / self.reserve_base


@dataclass(frozen=True)
class ExecutionEnvironment:
    """Execution friction model for an atomic on-chain venue/domain.

    Typical institutional presets:
      - Ethereum L1 PBS: `gas_cost_usd=25.0`, `builder_tip_frac=0.90`, `revert_prob=0.10`
      - HyperEVM / L2 / Intafaced: `gas_cost_usd=0.05`, `builder_tip_frac=0.05`, `revert_prob=0.02`
      - Solana Jito bundle: `gas_cost_usd=0.01`, `builder_tip_frac=0.50`, `revert_prob=0.0`, `revert_gas_usd=0.0`
    """

    gas_cost_usd: float = 0.0
    builder_tip_frac: float = 0.0
    revert_prob: float = 0.0
    revert_gas_usd: Optional[float] = None
    min_profit_usd: float = 0.0
    max_quote_age_ms: Optional[int] = DEFAULT_MAX_QUOTE_AGE_MS

    def __post_init__(self) -> None:
        if not math.isfinite(self.gas_cost_usd) or self.gas_cost_usd < 0.0:
            raise ValueError(f"gas_cost_usd must be finite and >= 0, got {self.gas_cost_usd}")
        if not math.isfinite(self.builder_tip_frac) or not (0.0 <= self.builder_tip_frac < 1.0):
            raise ValueError(f"builder_tip_frac must be in [0, 1), got {self.builder_tip_frac}")
        if not math.isfinite(self.revert_prob) or not (0.0 <= self.revert_prob < 1.0):
            raise ValueError(f"revert_prob must be in [0, 1), got {self.revert_prob}")
        if self.revert_gas_usd is not None and (
            not math.isfinite(self.revert_gas_usd) or self.revert_gas_usd < 0.0
        ):
            raise ValueError(f"revert_gas_usd must be finite and >= 0, got {self.revert_gas_usd}")
        if not math.isfinite(self.min_profit_usd) or self.min_profit_usd < 0.0:
            raise ValueError(f"min_profit_usd must be finite and >= 0, got {self.min_profit_usd}")
        if self.max_quote_age_ms is not None and self.max_quote_age_ms < 0:
            raise ValueError(f"max_quote_age_ms must be >= 0, got {self.max_quote_age_ms}")

    @property
    def effective_revert_gas_usd(self) -> float:
        if self.revert_gas_usd is not None:
            return self.revert_gas_usd
        return 0.5 * self.gas_cost_usd


@dataclass(frozen=True)
class ArbEvaluation:
    """Complete accounting breakdown of a 2-pool atomic flashloan arbitrage."""

    buy_pool_id: str
    sell_pool_id: str
    buy_venue: str
    sell_venue: str
    chain: str
    base_token: str
    quote_token: str
    provider_name: str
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
    builder_tip_usd: float
    expected_revert_cost_usd: float
    expected_net_profit_usd: float
    net_roi_bp: float
    executable: bool
    reject_reason: Optional[str] = None


@dataclass(frozen=True)
class CrossVenueComparison:
    """Break-even comparison between atomic flashloan and pre-positioned inventory arbitrage."""

    notional_usd: float
    gross_spread_bp: float
    atomic_net_profit_usd: float
    inventory_net_profit_usd: float
    advantage_atomic_usd: float
    atomic_breakeven_spread_bp: float
    inventory_breakeven_spread_bp: float
    crossover_notional_usd: Optional[float]
    inventory_capital_required_usd: float
    atomic_cost_breakdown_usd: Dict[str, float]
    inventory_cost_breakdown_usd: Dict[str, float]
    winner: str  # "atomic_flashloan" | "prepositioned_inventory" | "neither"


def amm_amount_out(
    amount_in: float,
    reserve_in: float,
    reserve_out: float,
    fee_bp: float,
) -> float:
    """Exact constant-product (`x * y = k`) swap output for input `amount_in >= 0`."""
    if not math.isfinite(reserve_in) or reserve_in <= 0.0:
        raise ValueError(f"reserve_in must be finite and > 0, got {reserve_in}")
    if not math.isfinite(reserve_out) or reserve_out <= 0.0:
        raise ValueError(f"reserve_out must be finite and > 0, got {reserve_out}")
    if not math.isfinite(fee_bp) or fee_bp < 0.0 or fee_bp >= BP_DIVISOR:
        raise ValueError(f"fee_bp must be in [0, 10000), got {fee_bp}")
    if not math.isfinite(amount_in) or amount_in < 0.0:
        raise ValueError(f"amount_in must be finite and >= 0, got {amount_in}")
    if amount_in == 0.0:
        return 0.0
    gamma = 1.0 - (fee_bp / BP_DIVISOR)
    dx_eff = gamma * amount_in
    return (dx_eff * reserve_out) / (reserve_in + dx_eff)


def amm_price_impact_bp(
    amount_in: float,
    reserve_in: float,
    reserve_out: float,
    fee_bp: float,
) -> float:
    """Pure AMM curve price impact in basis points (excluding explicit pool fee)."""
    if not math.isfinite(reserve_in) or reserve_in <= 0.0:
        raise ValueError(f"reserve_in must be finite and > 0, got {reserve_in}")
    if not math.isfinite(reserve_out) or reserve_out <= 0.0:
        raise ValueError(f"reserve_out must be finite and > 0, got {reserve_out}")
    if not math.isfinite(fee_bp) or fee_bp < 0.0 or fee_bp >= BP_DIVISOR:
        raise ValueError(f"fee_bp must be in [0, 10000), got {fee_bp}")
    if not math.isfinite(amount_in) or amount_in < 0.0:
        raise ValueError(f"amount_in must be finite and >= 0, got {amount_in}")
    if amount_in == 0.0:
        return 0.0
    gamma = 1.0 - (fee_bp / BP_DIVISOR)
    dx_eff = gamma * amount_in
    impact_frac = dx_eff / (reserve_in + dx_eff)
    return impact_frac * BP_DIVISOR


def _provider_compatible_with_chain(provider: FlashloanProvider, chain: str) -> bool:
    """Check whether a flashloan provider can operate atomically on `chain`."""
    if not provider.active or provider.deprecated:
        return False
    p_chain = provider.chain.lower()
    c_chain = chain.lower()
    if p_chain == c_chain:
        return True
    if p_chain == "evm" and c_chain in {
        "ethereum",
        "arbitrum",
        "optimism",
        "base",
        "polygon",
        "hyperevm",
        "intafaced",
        "evm",
    }:
        return True
    return False


def optimal_two_pool_borrow(
    pool_buy: AmmPool,
    pool_sell: AmmPool,
    provider: str | FlashloanProvider,
    max_borrow_usd: Optional[float] = None,
) -> Tuple[float, float, bool]:
    """Closed-form optimal 2-pool atomic flashloan borrow size `dx*` (in Quote USD).

    Route:
      1. Borrow `dx` Quote from `provider`.
      2. Swap Quote -> Base in `pool_buy` (cheaper Base price).
      3. Swap Base -> Quote in `pool_sell` (richer Base price).
      4. Repay `(1 + phi) * dx` Quote.

    Returns:
      `(clamped_dx_star, unconstrained_dx_star, was_capped)`
    """
    prov = get_provider(provider)
    if not prov.active or prov.deprecated:
        return 0.0, 0.0, False
    if (
        pool_buy.chain != pool_sell.chain
        or pool_buy.base_token != pool_sell.base_token
        or pool_buy.quote_token != pool_sell.quote_token
    ):
        return 0.0, 0.0, False
    if max_borrow_usd is not None and (math.isnan(max_borrow_usd) or max_borrow_usd < 0.0):
        raise ValueError(f"max_borrow_usd must be >= 0 or inf, got {max_borrow_usd}")

    x1, y1, g1 = pool_buy.reserve_quote, pool_buy.reserve_base, pool_buy.gamma
    x2, y2, g2 = pool_sell.reserve_quote, pool_sell.reserve_base, pool_sell.gamma
    phi = prov.fee_rate

    # R = (g1 * g2 / (1 + phi)) * (P_sell / P_buy)
    # where P_buy = x1 / y1, P_sell = x2 / y2 => P_sell / P_buy = (y1 / x1) * (x2 / y2)
    ratio = (g1 * g2 / (1.0 + phi)) * (y1 / x1) * (x2 / y2)
    if ratio <= 1.0:
        return 0.0, 0.0, False

    # Cancellation-free sqrt(R) - 1 = (R - 1) / (sqrt(R) + 1)
    sqrt_r_minus_1 = (ratio - 1.0) / (math.sqrt(ratio) + 1.0)
    dx_unconstrained = (x1 * sqrt_r_minus_1) / (g1 * (1.0 + g2 * (y1 / y2)))
    if not math.isfinite(dx_unconstrained) or dx_unconstrained <= 0.0:
        return 0.0, 0.0, False

    cap = min(
        prov.max_borrow_usd,
        pool_buy.max_borrow_usd,
        pool_sell.max_borrow_usd,
        math.inf if max_borrow_usd is None else float(max_borrow_usd),
    )
    if dx_unconstrained > cap:
        return float(cap), float(dx_unconstrained), True
    return float(dx_unconstrained), float(dx_unconstrained), False


def breakeven_spread_bp(
    pool_buy: AmmPool,
    pool_sell: AmmPool,
    provider: str | FlashloanProvider,
    env: Optional[ExecutionEnvironment] = None,
) -> float:
    """Closed-form minimum spot spread `(P_sell / P_buy - 1) * 10_000` (bp) for zero expected profit.

    Accounts for both DEX fees, flashloan fee, pool reserve depth, fixed gas cost,
    MEV builder auction share, and expected revert gas cost.
    Returns `math.inf` if the provider is deprecated/inactive.
    """
    prov = get_provider(provider)
    if not prov.active or prov.deprecated:
        return math.inf

    g1, g2 = pool_buy.gamma, pool_sell.gamma
    phi = prov.fee_rate
    x1, y1, y2 = pool_buy.reserve_quote, pool_buy.reserve_base, pool_sell.reserve_base

    if env is None:
        ratio_be = (1.0 + phi) / (g1 * g2)
        return (ratio_be - 1.0) * BP_DIVISOR

    g_rev = env.effective_revert_gas_usd
    denom = (1.0 - env.revert_prob) * (1.0 - env.builder_tip_frac)
    g_eff = env.gas_cost_usd + (env.revert_prob * g_rev + env.min_profit_usd) / denom
    if g_eff <= 0.0:
        r_min = 1.0
    else:
        term = math.sqrt((g_eff * g1 * (1.0 + g2 * (y1 / y2))) / ((1.0 + phi) * x1))
        r_min = (1.0 + term) ** 2

    ratio_be = ((1.0 + phi) / (g1 * g2)) * r_min
    return (ratio_be - 1.0) * BP_DIVISOR


def evaluate_two_pool_arb(
    pool_buy: AmmPool,
    pool_sell: AmmPool,
    provider: str | FlashloanProvider,
    env: ExecutionEnvironment = ExecutionEnvironment(),
    borrow_usd: Optional[float] = None,
    max_borrow_usd: Optional[float] = None,
) -> ArbEvaluation:
    """Evaluate exact net expected profit of a 2-pool atomic flashloan arbitrage.

    If `borrow_usd` is omitted, computes and uses the closed-form optimal `dx*`
    (subject to provider, pool, and `max_borrow_usd` caps).
    """
    prov = get_provider(provider)
    p_buy = pool_buy.spot_price
    p_sell = pool_sell.spot_price
    gross_spread_bp = ((p_sell / p_buy) - 1.0) * BP_DIVISOR

    def _rejected(
        reason: str,
        dx_val: float = 0.0,
        dx_uncon: float = 0.0,
        capped: bool = False,
        base_bought: float = 0.0,
        quote_ret: float = 0.0,
        imp_buy: float = 0.0,
        imp_sell: float = 0.0,
        dex_fees: float = 0.0,
        fl_fee: float = 0.0,
        gross_pnl: float = 0.0,
        tip: float = 0.0,
        rev_cost: float = 0.0,
        net_pnl: float = 0.0,
    ) -> ArbEvaluation:
        roi_bp = (net_pnl / dx_val * BP_DIVISOR) if dx_val > 0.0 else 0.0
        return ArbEvaluation(
            buy_pool_id=pool_buy.pool_id,
            sell_pool_id=pool_sell.pool_id,
            buy_venue=pool_buy.venue,
            sell_venue=pool_sell.venue,
            chain=pool_buy.chain,
            base_token=pool_buy.base_token,
            quote_token=pool_buy.quote_token,
            provider_name=prov.name,
            optimal_borrow_usd=dx_val,
            unconstrained_borrow_usd=dx_uncon,
            was_capped=capped,
            amount_base_bought=base_bought,
            amount_quote_returned=quote_ret,
            spot_price_buy=p_buy,
            spot_price_sell=p_sell,
            gross_spread_bp=gross_spread_bp,
            price_impact_buy_bp=imp_buy,
            price_impact_sell_bp=imp_sell,
            dex_fees_usd=dex_fees,
            flashloan_fee_usd=fl_fee,
            gross_profit_usd=gross_pnl,
            gas_cost_usd=env.gas_cost_usd,
            builder_tip_usd=tip,
            expected_revert_cost_usd=rev_cost,
            expected_net_profit_usd=net_pnl,
            net_roi_bp=roi_bp,
            executable=False,
            reject_reason=reason,
        )

    if prov.deprecated or not prov.active:
        return _rejected("provider_deprecated")
    if pool_buy.pool_id == pool_sell.pool_id:
        return _rejected("identical_pool")
    if pool_buy.chain != pool_sell.chain:
        return _rejected("cross_chain_not_atomic")
    if pool_buy.base_token != pool_sell.base_token or pool_buy.quote_token != pool_sell.quote_token:
        return _rejected("token_pair_mismatch")
    if not _provider_compatible_with_chain(prov, pool_buy.chain):
        return _rejected("provider_chain_incompatible")

    if borrow_usd is None:
        dx, dx_uncon, capped = optimal_two_pool_borrow(
            pool_buy, pool_sell, prov, max_borrow_usd=max_borrow_usd
        )
    else:
        if not math.isfinite(borrow_usd) or borrow_usd < 0.0:
            raise ValueError(f"borrow_usd must be finite and >= 0, got {borrow_usd}")
        cap = min(
            prov.max_borrow_usd,
            pool_buy.max_borrow_usd,
            pool_sell.max_borrow_usd,
            math.inf if max_borrow_usd is None else float(max_borrow_usd),
        )
        dx_uncon = float(borrow_usd)
        capped = dx_uncon > cap
        dx = float(min(dx_uncon, cap))

    if dx <= 0.0:
        return _rejected("no_positive_gross_spread")

    # Exact Leg 1 and Leg 2 swaps
    dy = amm_amount_out(dx, pool_buy.reserve_quote, pool_buy.reserve_base, pool_buy.fee_bp)
    dx_out = amm_amount_out(dy, pool_sell.reserve_base, pool_sell.reserve_quote, pool_sell.fee_bp)

    imp_buy_bp = amm_price_impact_bp(dx, pool_buy.reserve_quote, pool_buy.reserve_base, pool_buy.fee_bp)
    imp_sell_bp = amm_price_impact_bp(dy, pool_sell.reserve_base, pool_sell.reserve_quote, pool_sell.fee_bp)

    # Approximate USD value of explicit DEX fees paid across both legs
    fee_leg1_usd = dx * pool_buy.fee_rate
    fee_leg2_usd = (dy * pool_sell.fee_rate) * p_sell
    dex_fees_usd = fee_leg1_usd + fee_leg2_usd

    fl_fee_usd = dx * prov.fee_rate
    repay_usd = dx + fl_fee_usd
    gross_profit_usd = dx_out - repay_usd

    pre_tip_surplus = gross_profit_usd - env.gas_cost_usd
    builder_tip_usd = env.builder_tip_frac * max(0.0, pre_tip_surplus)
    success_net_usd = pre_tip_surplus - builder_tip_usd
    expected_revert_cost_usd = env.revert_prob * env.effective_revert_gas_usd
    expected_net_profit_usd = (1.0 - env.revert_prob) * success_net_usd - expected_revert_cost_usd

    if gross_profit_usd <= 0.0:
        return _rejected(
            "negative_gross_after_fees",
            dx_val=dx,
            dx_uncon=dx_uncon,
            capped=capped,
            base_bought=dy,
            quote_ret=dx_out,
            imp_buy=imp_buy_bp,
            imp_sell=imp_sell_bp,
            dex_fees=dex_fees_usd,
            fl_fee=fl_fee_usd,
            gross_pnl=gross_profit_usd,
            tip=builder_tip_usd,
            rev_cost=expected_revert_cost_usd,
            net_pnl=expected_net_profit_usd,
        )

    if expected_net_profit_usd <= env.min_profit_usd or expected_net_profit_usd <= 0.0:
        reason = "gas_dominated" if pre_tip_surplus <= 0.0 else "mev_or_revert_dominated"
        return _rejected(
            reason,
            dx_val=dx,
            dx_uncon=dx_uncon,
            capped=capped,
            base_bought=dy,
            quote_ret=dx_out,
            imp_buy=imp_buy_bp,
            imp_sell=imp_sell_bp,
            dex_fees=dex_fees_usd,
            fl_fee=fl_fee_usd,
            gross_pnl=gross_profit_usd,
            tip=builder_tip_usd,
            rev_cost=expected_revert_cost_usd,
            net_pnl=expected_net_profit_usd,
        )

    return ArbEvaluation(
        buy_pool_id=pool_buy.pool_id,
        sell_pool_id=pool_sell.pool_id,
        buy_venue=pool_buy.venue,
        sell_venue=pool_sell.venue,
        chain=pool_buy.chain,
        base_token=pool_buy.base_token,
        quote_token=pool_buy.quote_token,
        provider_name=prov.name,
        optimal_borrow_usd=dx,
        unconstrained_borrow_usd=dx_uncon,
        was_capped=capped,
        amount_base_bought=dy,
        amount_quote_returned=dx_out,
        spot_price_buy=p_buy,
        spot_price_sell=p_sell,
        gross_spread_bp=gross_spread_bp,
        price_impact_buy_bp=imp_buy_bp,
        price_impact_sell_bp=imp_sell_bp,
        dex_fees_usd=dex_fees_usd,
        flashloan_fee_usd=fl_fee_usd,
        gross_profit_usd=gross_profit_usd,
        gas_cost_usd=env.gas_cost_usd,
        builder_tip_usd=builder_tip_usd,
        expected_revert_cost_usd=expected_revert_cost_usd,
        expected_net_profit_usd=expected_net_profit_usd,
        net_roi_bp=(expected_net_profit_usd / dx) * BP_DIVISOR,
        executable=True,
        reject_reason=None,
    )


def compare_atomic_vs_inventory(
    *,
    notional_usd: float,
    gross_spread_bp: float,
    provider: str | FlashloanProvider = "balancer_v3",
    atomic_leg1_fee_bp: float = 5.0,
    atomic_leg2_fee_bp: float = 5.0,
    atomic_impact_bp: float = 2.0,
    atomic_env: ExecutionEnvironment = ExecutionEnvironment(
        gas_cost_usd=15.0, builder_tip_frac=0.90, revert_prob=0.05, revert_gas_usd=7.5
    ),
    inv_cex_fee_bp: float = 4.5,
    inv_dex_fee_bp: float = 5.0,
    inv_slippage_bp: float = 2.0,
    inv_gas_usd: float = 2.0,
    cex_leverage: float = 3.0,
    dex_leverage: float = 1.0,
    capital_cost_annual: float = 0.08,
    rebalance_horizon_hours: float = 24.0,
    rebalance_fixed_usd: float = 1.0,
    leg_latency_seconds: float = 1.5,
    annual_volatility: float = 0.70,
    adverse_selection_mult: float = 0.50,
) -> CrossVenueComparison:
    """Compare expected net profit: atomic flashloan vs. pre-positioned inventory/margin.

    Quantifies when pre-positioned CEX/Perp margin beats slow or PBS-taxed on-chain
    flashloans vs. when zero-fee atomic flashloans win on large episodic DEX dislocations.
    """
    if not math.isfinite(notional_usd) or notional_usd <= 0.0:
        raise ValueError(f"notional_usd must be finite and > 0, got {notional_usd}")
    if not math.isfinite(gross_spread_bp):
        raise ValueError(f"gross_spread_bp must be finite, got {gross_spread_bp}")
    if cex_leverage <= 0.0 or dex_leverage <= 0.0:
        raise ValueError("cex_leverage and dex_leverage must be > 0")
    if leg_latency_seconds < 0.0 or annual_volatility < 0.0 or rebalance_horizon_hours < 0.0:
        raise ValueError("latency, volatility, and rebalance_horizon_hours must be >= 0")

    prov = get_provider(provider)
    gross_edge_usd = notional_usd * (gross_spread_bp / BP_DIVISOR)

    # --- Path A: Atomic on-chain flashloan ---
    if prov.deprecated or not prov.active or notional_usd > prov.max_borrow_usd:
        atomic_net = -math.inf
        atomic_be_bp = math.inf
        atomic_var_bp = math.inf
        atomic_costs = {
            "flashloan_fee_usd": math.inf,
            "venue_and_impact_usd": math.inf,
            "gas_usd": atomic_env.gas_cost_usd,
            "builder_tip_usd": 0.0,
            "expected_revert_usd": math.inf,
        }
    else:
        fl_fee_usd = notional_usd * prov.fee_rate
        atomic_venue_bp = atomic_leg1_fee_bp + atomic_leg2_fee_bp + atomic_impact_bp
        atomic_venue_usd = notional_usd * (atomic_venue_bp / BP_DIVISOR)
        atomic_var_bp = prov.fee_bp + atomic_venue_bp

        atomic_gross = gross_edge_usd - fl_fee_usd - atomic_venue_usd
        pre_tip = atomic_gross - atomic_env.gas_cost_usd
        tip_usd = atomic_env.builder_tip_frac * max(0.0, pre_tip)
        rev_usd = atomic_env.revert_prob * atomic_env.effective_revert_gas_usd
        atomic_net = (1.0 - atomic_env.revert_prob) * (pre_tip - tip_usd) - rev_usd

        denom_a = (1.0 - atomic_env.revert_prob) * (1.0 - atomic_env.builder_tip_frac)
        g_eff_a = atomic_env.gas_cost_usd + (rev_usd / denom_a)
        atomic_be_bp = atomic_var_bp + (g_eff_a / notional_usd) * BP_DIVISOR
        atomic_costs = {
            "flashloan_fee_usd": fl_fee_usd,
            "venue_and_impact_usd": atomic_venue_usd,
            "gas_usd": atomic_env.gas_cost_usd,
            "builder_tip_usd": tip_usd,
            "expected_revert_usd": rev_usd,
        }

    # --- Path B: Pre-positioned inventory / margin ---
    inv_venue_bp = inv_cex_fee_bp + inv_dex_fee_bp + inv_slippage_bp
    inv_venue_usd = notional_usd * (inv_venue_bp / BP_DIVISOR)

    inv_capital_mult = (1.0 / cex_leverage) + (1.0 / dex_leverage)
    inv_capital_usd = notional_usd * inv_capital_mult
    cap_cost_rate = inv_capital_mult * capital_cost_annual * (rebalance_horizon_hours / HOURS_PER_YEAR)
    cap_cost_usd = notional_usd * cap_cost_rate

    leg_risk_rate = (
        adverse_selection_mult * annual_volatility * math.sqrt(leg_latency_seconds / SECONDS_PER_YEAR)
    )
    leg_risk_usd = notional_usd * leg_risk_rate

    inv_var_bp = inv_venue_bp + (cap_cost_rate + leg_risk_rate) * BP_DIVISOR
    inv_fixed_usd = inv_gas_usd + rebalance_fixed_usd
    inv_net = gross_edge_usd - inv_venue_usd - cap_cost_usd - leg_risk_usd - inv_fixed_usd
    inv_be_bp = inv_var_bp + (inv_fixed_usd / notional_usd) * BP_DIVISOR

    inv_costs = {
        "venue_and_slippage_usd": inv_venue_usd,
        "capital_opportunity_usd": cap_cost_usd,
        "non_atomic_leg_risk_usd": leg_risk_usd,
        "gas_usd": inv_gas_usd,
        "rebalance_fixed_usd": rebalance_fixed_usd,
    }

    # Linear crossover notional Q* where atomic_net(Q*) == inv_net(Q*) (in the positive-surplus region)
    crossover: Optional[float] = None
    if math.isfinite(atomic_var_bp):
        eff_keep = (1.0 - atomic_env.revert_prob) * (1.0 - atomic_env.builder_tip_frac)
        slope_a = eff_keep * ((gross_spread_bp - atomic_var_bp) / BP_DIVISOR)
        const_a = -eff_keep * atomic_env.gas_cost_usd - (
            atomic_env.revert_prob * atomic_env.effective_revert_gas_usd
        )
        slope_i = (gross_spread_bp - inv_var_bp) / BP_DIVISOR
        const_i = -inv_fixed_usd
        d_slope = slope_a - slope_i
        if abs(d_slope) > 1e-15:
            q_star = (const_i - const_a) / d_slope
            if q_star > 0.0 and math.isfinite(q_star):
                # Confirm atomic pre-tip surplus is positive at q_star so the linear branch holds
                if q_star * ((gross_spread_bp - atomic_var_bp) / BP_DIVISOR) > atomic_env.gas_cost_usd:
                    crossover = float(q_star)

    if atomic_net <= 0.0 and inv_net <= 0.0:
        winner = "neither"
    elif atomic_net > inv_net:
        winner = "atomic_flashloan"
    else:
        winner = "prepositioned_inventory"

    return CrossVenueComparison(
        notional_usd=notional_usd,
        gross_spread_bp=gross_spread_bp,
        atomic_net_profit_usd=atomic_net,
        inventory_net_profit_usd=inv_net,
        advantage_atomic_usd=atomic_net - inv_net,
        atomic_breakeven_spread_bp=atomic_be_bp,
        inventory_breakeven_spread_bp=inv_be_bp,
        crossover_notional_usd=crossover,
        inventory_capital_required_usd=inv_capital_usd,
        atomic_cost_breakdown_usd=atomic_costs,
        inventory_cost_breakdown_usd=inv_costs,
        winner=winner,
    )


def scan_opportunities(
    pools: Sequence[AmmPool],
    *,
    providers: Sequence[str | FlashloanProvider] = (
        "uniswap_v4",
        "balancer_v3",
        "morpho_blue",
        "solana_kamino",
        "solana_marginfi",
        "aave_v3",
    ),
    env: ExecutionEnvironment = ExecutionEnvironment(),
    env_by_chain: Optional[Mapping[str, ExecutionEnvironment]] = None,
    as_of_ms: Optional[int] = None,
    max_borrow_usd: Optional[float] = None,
) -> List[ArbEvaluation]:
    """Scan all same-chain, same-pair AMM pool combinations for profitable atomic flashloan arbs.

    Strict invariants:
      - Causal clock: when `as_of_ms` is given, any pool with `timestamp_ms > as_of_ms`
        (future data) or older than `chain_env.max_quote_age_ms` (stale) is excluded.
      - Atomicity: pools are only paired within the exact same `(chain, base_token, quote_token)`.
      - Provider selection: for each directed pair `(pool_buy -> pool_sell)`, selects the
        compatible active provider yielding the highest strictly positive `expected_net_profit_usd`
        (tie-broken deterministically by lowest `fee_bp`, then `provider.name`).
      - Strictly rejects non-positive, gas-dominated, builder-tip-dominated, revert-dominated,
        or deprecated-provider opportunities.
      - Deterministic ranking: descending `expected_net_profit_usd`, tie-broken by
        `(buy_pool_id, sell_pool_id, provider_name)`.
    """
    resolved_providers = [get_provider(p) for p in providers]

    # Group eligible pools by atomic execution domain (chain, base_token, quote_token)
    groups: Dict[Tuple[str, str, str], List[AmmPool]] = {}
    for pool in pools:
        chain_env = env_by_chain.get(pool.chain, env) if env_by_chain is not None else env
        if as_of_ms is not None:
            if pool.timestamp_ms > as_of_ms:
                continue  # strictly exclude future-timestamped data
            if (
                chain_env.max_quote_age_ms is not None
                and (as_of_ms - pool.timestamp_ms) > chain_env.max_quote_age_ms
            ):
                continue  # strictly exclude stale quotes
        key = (pool.chain, pool.base_token, pool.quote_token)
        groups.setdefault(key, []).append(pool)

    winners: List[ArbEvaluation] = []
    for (chain, _base, _quote), group_pools in sorted(groups.items()):
        if len(group_pools) < 2:
            continue
        chain_env = env_by_chain.get(chain, env) if env_by_chain is not None else env
        ordered_pools = sorted(group_pools, key=lambda p: p.pool_id)
        compat_providers = [p for p in resolved_providers if _provider_compatible_with_chain(p, chain)]
        if not compat_providers:
            continue

        for i, p_buy in enumerate(ordered_pools):
            for j, p_sell in enumerate(ordered_pools):
                if i == j:
                    continue
                if p_sell.spot_price <= p_buy.spot_price:
                    continue

                best_eval: Optional[ArbEvaluation] = None
                best_prov_fee_bp: float = math.inf
                for prov in compat_providers:
                    ev = evaluate_two_pool_arb(
                        p_buy,
                        p_sell,
                        prov,
                        env=chain_env,
                        max_borrow_usd=max_borrow_usd,
                    )
                    if not ev.executable:
                        continue
                    if best_eval is None or (
                        ev.expected_net_profit_usd,
                        -prov.fee_bp,
                        ev.provider_name,
                    ) > (
                        best_eval.expected_net_profit_usd,
                        -best_prov_fee_bp,
                        best_eval.provider_name,
                    ):
                        best_eval = ev
                        best_prov_fee_bp = prov.fee_bp
                if best_eval is not None:
                    winners.append(best_eval)

    winners.sort(
        key=lambda e: (-e.expected_net_profit_usd, e.buy_pool_id, e.sell_pool_id, e.provider_name)
    )
    return winners


def _pool_reserve_signature(
    pool: AmmPool,
) -> Tuple[str, str, str, str, float, float, float, float]:
    """Canonical reserve-state signature for stream deduplication (independent of wall/frame ticks)."""
    return (
        pool.pool_id,
        pool.chain,
        pool.base_token,
        pool.quote_token,
        pool.reserve_quote,
        pool.reserve_base,
        pool.fee_bp,
        pool.max_borrow_usd,
    )


def scan_opportunity_stream(
    snapshots: Sequence[Tuple[int, Sequence[AmmPool]]],
    *,
    providers: Sequence[str | FlashloanProvider] = (
        "uniswap_v4",
        "balancer_v3",
        "morpho_blue",
        "solana_kamino",
        "aave_v3",
    ),
    env: ExecutionEnvironment = ExecutionEnvironment(),
    env_by_chain: Optional[Mapping[str, ExecutionEnvironment]] = None,
    max_borrow_usd: Optional[float] = None,
    deduplicate_unchanged: bool = True,
) -> List[Tuple[int, List[ArbEvaluation]]]:
    """Strictly causal block-by-block scanner over a chronological stream of pool snapshots.

    At each `(as_of_ms, visible_pools)` step, evaluates ONLY pools with `timestamp_ms <= as_of_ms`
    (never peeking ahead to later elements of `snapshots`). When `deduplicate_unchanged=True`
    (default), tracks the reserve-state signature of every executed `(buy_pool_id, sell_pool_id)`
    pair so repeating an unchanged snapshot or feeding an empty update frame adds $0 duplicate
    profit instead of re-monetizing the same reserves on every tick. Returns `(as_of_ms, ops)`.
    """
    latest_by_pool: Dict[str, AmmPool] = {}
    executed_pair_sigs: Dict[
        Tuple[str, str],
        Tuple[
            Tuple[str, str, str, str, float, float, float, float],
            Tuple[str, str, str, str, float, float, float, float],
        ],
    ] = {}
    out: List[Tuple[int, List[ArbEvaluation]]] = []

    for as_of_ms, step_pools in snapshots:
        changed_pool_ids: set[str] = set()
        for pool in step_pools:
            if pool.timestamp_ms <= as_of_ms:
                prev = latest_by_pool.get(pool.pool_id)
                if prev is None or pool.timestamp_ms >= prev.timestamp_ms:
                    if prev is not None and _pool_reserve_signature(pool) != _pool_reserve_signature(prev):
                        changed_pool_ids.add(pool.pool_id)
                    latest_by_pool[pool.pool_id] = pool

        if changed_pool_ids and executed_pair_sigs:
            stale_keys = [
                pair_key
                for pair_key in executed_pair_sigs
                if pair_key[0] in changed_pool_ids or pair_key[1] in changed_pool_ids
            ]
            for pair_key in stale_keys:
                del executed_pair_sigs[pair_key]

        ops = scan_opportunities(
            list(latest_by_pool.values()),
            providers=providers,
            env=env,
            env_by_chain=env_by_chain,
            as_of_ms=as_of_ms,
            max_borrow_usd=max_borrow_usd,
        )
        if deduplicate_unchanged:
            fresh_ops: List[ArbEvaluation] = []
            for op in ops:
                pair_key = (op.buy_pool_id, op.sell_pool_id)
                pair_sig = (
                    _pool_reserve_signature(latest_by_pool[op.buy_pool_id]),
                    _pool_reserve_signature(latest_by_pool[op.sell_pool_id]),
                )
                if executed_pair_sigs.get(pair_key) == pair_sig:
                    continue
                executed_pair_sigs[pair_key] = pair_sig
                fresh_ops.append(op)
            ops = fresh_ops
        out.append((as_of_ms, ops))
    return out


def summarize_stream_pnl(
    stream_results: Iterable[Tuple[int, Sequence[ArbEvaluation]]],
) -> Dict[str, float]:
    """Pure numpy summary statistics over a causal opportunity stream."""
    per_step_top = []
    total_ops = 0
    for _ts, ops in stream_results:
        total_ops += len(ops)
        per_step_top.append(float(ops[0].expected_net_profit_usd) if ops else 0.0)
    arr = np.asarray(per_step_top, dtype=np.float64)
    if arr.size == 0:
        return {
            "steps": 0.0,
            "total_opportunities": 0.0,
            "hit_rate": 0.0,
            "total_top_profit_usd": 0.0,
            "mean_top_profit_usd": 0.0,
            "median_top_profit_usd": 0.0,
        }
    return {
        "steps": float(arr.size),
        "total_opportunities": float(total_ops),
        "hit_rate": float(np.mean(arr > 0.0)),
        "total_top_profit_usd": float(np.sum(arr)),
        "mean_top_profit_usd": float(np.mean(arr)),
        "median_top_profit_usd": float(np.median(arr)),
    }


EXECUTION_MODE = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
WAVE33_INFRA_UPGRADED = True


def apply_wave33_infra_overlay(
    telemetry: Mapping[str, object] | None,
    *,
    now_ms: int,
    max_age_ms: int = 5_000,
    reduce_only: bool = False,
    action: str = "OPEN",
) -> dict[str, object]:
    """Evaluate a simulated Kamino borrow and Jito BAM tip in token raw units.

    The snapshot supplies the reserve Q60 fee, pre-fee profit, failure-only
    cost, tip and a calibrated Decimal success probability. The tip and
    flash fee are modeled as paid only on a successful bundle.

    Supply a point-in-time snapshot with an observed_at_ms UTC timestamp.
    Numeric prices, rates and ratios are finite Decimal values.
    """
    if reduce_only is True or (type(action) is str and action in ("HALT", "FLATTEN")):
        return {"allowed": True, "reason": "RISK_REDUCTION"}
    if reduce_only is not False or type(action) is not str or action not in ("OPEN", "ADD", "REBALANCE"):
        return {"allowed": False, "reason": "INVALID_INTENT"}
    snapshot = telemetry
    observed = snapshot.get("observed_at_ms") if isinstance(snapshot, Mapping) else None
    if (
        type(observed) is not int or type(now_ms) is not int or type(max_age_ms) is not int
        or observed < 0 or not 0 <= now_ms - observed <= max_age_ms
    ):
        return {"allowed": False, "reason": "STALE_TELEMETRY"}

    def number(key, minimum=None, maximum=None):
        value = snapshot[key]
        # The legacy import allowlist excludes decimal. Use the supplied Decimal.
        cls = type(value)
        if (cls.__module__, cls.__name__) != ("decimal", "Decimal") or not value.is_finite():
            raise ValueError("finite Decimal required")
        if (minimum is not None and value < minimum) or (maximum is not None and value > maximum):
            raise ValueError(key)
        return value

    def integer(key, minimum=None, maximum=None):
        value = snapshot[key]
        if type(value) is not int:
            raise ValueError(key)
        if (minimum is not None and value < minimum) or (maximum is not None and value > maximum):
            raise ValueError(key)
        return value

    try:
        provider = snapshot["provider"]
        if type(provider) is not str:
            raise ValueError("provider")
        if provider in ("drift", "solana_drift"):
            return {"allowed": False, "reason": "DRIFT_BLOCKED"}
        if provider not in ("kamino", "solana_kamino"):
            return {"allowed": False, "reason": "UNSUPPORTED_PROVIDER"}
        u64_max = 2**64 - 1
        borrow = integer("borrow_raw", 1, u64_max)
        fee_sf = integer("flash_fee_sf", 0, u64_max)
        if fee_sf == u64_max:
            return {"allowed": False, "reason": "RESERVE_DISABLED"}
        q60 = 2**60
        if not 0 < fee_sf <= q60:
            return {"allowed": False, "reason": "INVALID_RESERVE_FEE"}
        gross_profit = integer("profit_before_fees_raw", -u64_max, u64_max)
        failure_cost = integer("failure_cost_raw", 0, u64_max)
        tip = integer("bam_tip_raw", 0, u64_max)
        probability = number("success_probability", 0, 1)
        fee = max((borrow + 9_999) // 10_000, (borrow * fee_sf + q60 - 1) // q60)
        if borrow + fee > u64_max:
            return {"allowed": False, "reason": "REPAYMENT_OVERFLOW"}
        value = probability * (gross_profit - fee - tip) - (1 - probability) * failure_cost
        tip_ceiling = -1
        if probability and gross_profit > fee:
            if failure_cost == 0:
                tip_ceiling = gross_profit - fee - 1
            elif probability >= type(probability)("1e-20"):
                # With u64 profit, a smaller chance cannot offset one raw unit of failure cost.
                # Integer ratios keep the EV boundary strict regardless of Decimal precision.
                success, total = probability.as_integer_ratio()
                numerator = success * (gross_profit - fee) - (total - success) * failure_cost
                tip_ceiling = (numerator - 1) // success
        allowed = tip <= tip_ceiling
        return {
            "allowed": allowed,
            "reason": "PASS" if allowed else "NONPOSITIVE_BAM_EV",
            "flash_fee_raw": fee,
            "expected_value_raw": value,
            "max_profitable_tip_raw": tip_ceiling if tip_ceiling >= 0 else None,
        }
    except (ArithmeticError, KeyError, TypeError, ValueError):
        return {"allowed": False, "reason": "INVALID_TELEMETRY"}
