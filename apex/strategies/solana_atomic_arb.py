"""Solana Jito Atomic Bundle & Cross-Venue DEX/Perp Arbitrage Simulator.

Pure causal simulation engine (stdlib + numpy only; zero I/O, zero network calls,
zero signing or account credentials). Implements the formal specification in
``docs/pending/SOLANA_ATOMIC_ARB_SPEC.md`` per ``docs/GROUND_TRUTH.md`` §5-§6:

1. Exact constant-product (``cpmm``) and bounded active-tick concentrated-liquidity
   (``clmm_band``) single-hop and multi-hop swap pricing with conservative band-cap
   clamping.
2. Atomic flash-liquidity cyclic arbitrage economics comparing Jito atomic bundles
   (off-chain revert protection, zero failed-tx gas/tip burn) against non-atomic
   public priority-fee submission (expected on-chain revert burn).
3. Deterministic borrow-size optimization over unimodal cyclic surplus curves.
4. Cross-venue Solana DEX vs. Hyperliquid perp basis evaluation using full L2
   order-book walks (strictly prohibiting mid-price fills) and volatility-scaled
   bridge/settlement delay-drift penalties.
5. Single-pass strictly chronological causal stream scanner with explicit clock-domain
   separation (``event_ms`` vs. ``recv_ms``) and staleness guards.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any, Callable, Iterable, Literal, Mapping, Sequence

import numpy as np

PoolType = Literal["cpmm", "clmm_band"]
ExecutionMode = Literal["jito_bundle", "public_tx"]
BasisDirection = Literal["buy_sol_sell_hl", "sell_sol_buy_hl", "none"]
StreamEventKind = Literal["pool_update", "hl_l2", "sol_spot"]

BP_DENOM: float = 10_000.0
SECONDS_PER_YEAR: float = 365.0 * 24.0 * 3600.0
HL_MIN_ORDER_USD: float = 10.0  # docs/GROUND_TRUTH.md §1.1
_GOLDEN_INV_PHI: float = (math.sqrt(5.0) - 1.0) / 2.0


def _is_finite(val: float) -> bool:
    return isinstance(val, (int, float, np.floating, np.integer)) and math.isfinite(float(val))


@dataclass(frozen=True)
class SolanaPool:
    """Immutable snapshot of a Solana DEX pool (CPMM or active-tick CLMM slice).

    For ``pool_type == "cpmm"``:
        ``reserve0`` and ``reserve1`` must be strictly positive.
    For ``pool_type == "clmm_band"``:
        ``liquidity > 0`` and ``0 < sqrt_price_lower <= sqrt_price <= sqrt_price_upper``
        with ``sqrt_price_lower < sqrt_price_upper``, where price is ``token1 / token0``.
    """

    pool_id: str
    venue: str
    token0: str
    token1: str
    pool_type: PoolType = "cpmm"
    fee_bp: float = 25.0
    reserve0: float = 0.0
    reserve1: float = 0.0
    liquidity: float = 0.0
    sqrt_price: float = 0.0
    sqrt_price_lower: float = 0.0
    sqrt_price_upper: float = 0.0

    def __post_init__(self) -> None:
        if not self.pool_id or not self.venue:
            raise ValueError("pool_id and venue must be non-empty")
        if not self.token0 or not self.token1 or self.token0 == self.token1:
            raise ValueError("token0 and token1 must be distinct non-empty symbols")
        if self.pool_type not in ("cpmm", "clmm_band"):
            raise ValueError(f"unsupported pool_type: {self.pool_type!r}")
        if not _is_finite(self.fee_bp) or not (0.0 <= float(self.fee_bp) < BP_DENOM):
            raise ValueError(f"fee_bp must be finite in [0, 10000), got {self.fee_bp!r}")

        if self.pool_type == "cpmm":
            if not (_is_finite(self.reserve0) and _is_finite(self.reserve1)):
                raise ValueError("CPMM reserves must be finite")
            if float(self.reserve0) <= 0.0 or float(self.reserve1) <= 0.0:
                raise ValueError("CPMM reserves must be strictly positive")
        else:
            vals = (
                self.liquidity,
                self.sqrt_price,
                self.sqrt_price_lower,
                self.sqrt_price_upper,
            )
            if not all(_is_finite(v) and float(v) > 0.0 for v in vals):
                raise ValueError("CLMM liquidity and sqrt_price bounds must be strictly positive and finite")
            s = float(self.sqrt_price)
            sa = float(self.sqrt_price_lower)
            sb = float(self.sqrt_price_upper)
            if not (sa < sb and sa <= s <= sb):
                raise ValueError(
                    f"CLMM bounds must satisfy sqrt_price_lower <= sqrt_price <= sqrt_price_upper "
                    f"with lower < upper; got ({sa}, {s}, {sb})"
                )

    @classmethod
    def from_clmm_prices(
        cls,
        pool_id: str,
        venue: str,
        token0: str,
        token1: str,
        price: float,
        price_lower: float,
        price_upper: float,
        liquidity: float,
        fee_bp: float = 5.0,
    ) -> "SolanaPool":
        """Construct a ``clmm_band`` pool from spot/bound prices (token1 per token0)."""
        if not all(_is_finite(v) and float(v) > 0.0 for v in (price, price_lower, price_upper)):
            raise ValueError("CLMM prices must be strictly positive and finite")
        return cls(
            pool_id=pool_id,
            venue=venue,
            token0=token0,
            token1=token1,
            pool_type="clmm_band",
            fee_bp=float(fee_bp),
            liquidity=float(liquidity),
            sqrt_price=math.sqrt(float(price)),
            sqrt_price_lower=math.sqrt(float(price_lower)),
            sqrt_price_upper=math.sqrt(float(price_upper)),
        )

    @property
    def fee_rate(self) -> float:
        return float(self.fee_bp) / BP_DENOM

    @property
    def spot_price_0_to_1(self) -> float:
        """Pre-fee marginal rate in token1 per 1 unit of token0."""
        if self.pool_type == "cpmm":
            return float(self.reserve1) / float(self.reserve0)
        return float(self.sqrt_price) ** 2

    @property
    def spot_price_1_to_0(self) -> float:
        """Pre-fee marginal rate in token0 per 1 unit of token1."""
        return 1.0 / self.spot_price_0_to_1

    @property
    def virtual_reserves(self) -> tuple[float, float]:
        """Virtual (x_virt, y_virt) reserves satisfying x_virt * y_virt = L^2."""
        if self.pool_type == "cpmm":
            return float(self.reserve0), float(self.reserve1)
        L = float(self.liquidity)
        s = float(self.sqrt_price)
        return L / s, L * s

    @property
    def real_reserves(self) -> tuple[float, float]:
        """Available (token0, token1) reserves inside the pool or active CLMM band."""
        if self.pool_type == "cpmm":
            return float(self.reserve0), float(self.reserve1)
        L = float(self.liquidity)
        s = float(self.sqrt_price)
        sa = float(self.sqrt_price_lower)
        sb = float(self.sqrt_price_upper)
        x_real = L * (1.0 / s - 1.0 / sb)
        y_real = L * (s - sa)
        return max(0.0, x_real), max(0.0, y_real)


@dataclass(frozen=True)
class HopResult:
    """Exact deterministic outcome of a single DEX pool swap."""

    pool_id: str
    pool_type: PoolType
    token_in: str
    token_out: str
    zero_for_one: bool
    amount_in: float
    amount_in_used: float
    amount_in_unfilled: float
    amount_out: float
    fee_paid_in: float
    spot_px: float
    effective_px: float
    price_impact_bp: float
    exhausted_band: bool


@dataclass(frozen=True)
class RouteResult:
    """Exact deterministic outcome of a multi-hop DEX swap route."""

    token_in: str
    token_out: str
    is_cycle: bool
    amount_in: float
    amount_out: float
    spot_px: float
    effective_px: float
    total_fee_bp: float
    price_impact_bp: float
    exhausted_band: bool
    hops: tuple[HopResult, ...]


def simulate_hop(pool: SolanaPool, amount_in: float, zero_for_one: bool) -> HopResult:
    """Simulate a single deterministic swap through a CPMM or active-band CLMM pool.

    Returns exact ``amount_out``, ``effective_px``, ``price_impact_bp`` (curve impact
    excluding pool fee so impact -> 0 as amount_in -> 0+), and ``exhausted_band``.
    """
    if not _is_finite(amount_in) or float(amount_in) <= 0.0:
        raise ValueError(f"amount_in must be positive and finite, got {amount_in!r}")
    amt_in = float(amount_in)
    f = pool.fee_rate
    one_minus_f = 1.0 - f
    amt_eff = amt_in * one_minus_f
    fee_paid = amt_in * f

    if zero_for_one:
        token_in, token_out = pool.token0, pool.token1
        spot_px = pool.spot_price_0_to_1
    else:
        token_in, token_out = pool.token1, pool.token0
        spot_px = pool.spot_price_1_to_0

    if pool.pool_type == "cpmm":
        r_in = float(pool.reserve0) if zero_for_one else float(pool.reserve1)
        r_out = float(pool.reserve1) if zero_for_one else float(pool.reserve0)
        amt_out = (r_out * amt_eff) / (r_in + amt_eff)
        eff_px = amt_out / amt_in
        impact_frac = amt_eff / (r_in + amt_eff)
        return HopResult(
            pool_id=pool.pool_id,
            pool_type=pool.pool_type,
            token_in=token_in,
            token_out=token_out,
            zero_for_one=bool(zero_for_one),
            amount_in=amt_in,
            amount_in_used=amt_in,
            amount_in_unfilled=0.0,
            amount_out=amt_out,
            fee_paid_in=fee_paid,
            spot_px=spot_px,
            effective_px=eff_px,
            price_impact_bp=BP_DENOM * impact_frac,
            exhausted_band=False,
        )

    # Active-tick concentrated liquidity slice ("clmm_band")
    L = float(pool.liquidity)
    s = float(pool.sqrt_price)
    sa = float(pool.sqrt_price_lower)
    sb = float(pool.sqrt_price_upper)

    if zero_for_one:
        max_eff_in = L * (1.0 / sa - 1.0 / s)
        max_out = L * (s - sa)
        if max_eff_in > 0.0 and amt_eff <= max_eff_in:
            denom = L + s * amt_eff
            amt_out = (L * s * s * amt_eff) / denom
            exhausted = False
            amt_used = amt_in
            amt_unfilled = 0.0
            impact_frac = (s * amt_eff) / denom
        else:
            amt_out = max(0.0, max_out)
            exhausted = True
            amt_used = min(amt_in, max(0.0, max_eff_in) / one_minus_f)
            amt_unfilled = max(0.0, amt_in - amt_used)
            curve_px = amt_out / amt_eff if amt_eff > 0.0 else 0.0
            impact_frac = min(1.0, max(0.0, 1.0 - curve_px / spot_px))
    else:
        max_eff_in = L * (sb - s)
        max_out = L * (1.0 / s - 1.0 / sb)
        if max_eff_in > 0.0 and amt_eff <= max_eff_in:
            denom = L * s + amt_eff
            amt_out = (L * amt_eff) / (s * denom)
            exhausted = False
            amt_used = amt_in
            amt_unfilled = 0.0
            impact_frac = amt_eff / denom
        else:
            amt_out = max(0.0, max_out)
            exhausted = True
            amt_used = min(amt_in, max(0.0, max_eff_in) / one_minus_f)
            amt_unfilled = max(0.0, amt_in - amt_used)
            curve_px = amt_out / amt_eff if amt_eff > 0.0 else 0.0
            impact_frac = min(1.0, max(0.0, 1.0 - curve_px / spot_px))

    eff_px = amt_out / amt_in
    return HopResult(
        pool_id=pool.pool_id,
        pool_type=pool.pool_type,
        token_in=token_in,
        token_out=token_out,
        zero_for_one=bool(zero_for_one),
        amount_in=amt_in,
        amount_in_used=amt_used,
        amount_in_unfilled=amt_unfilled,
        amount_out=amt_out,
        fee_paid_in=amt_used * f,
        spot_px=spot_px,
        effective_px=eff_px,
        price_impact_bp=BP_DENOM * impact_frac,
        exhausted_band=exhausted,
    )


def _resolve_route_steps(
    pools: Sequence[SolanaPool] | Sequence[tuple[SolanaPool, bool]],
    directions: Sequence[bool] | None = None,
    start_token: str | None = None,
) -> tuple[list[tuple[SolanaPool, bool]], str]:
    """Resolve pool list + hop directions and verify strict token continuity."""
    if not pools:
        raise ValueError("pools must be non-empty")

    first = pools[0]
    if isinstance(first, tuple):
        if directions is not None:
            raise ValueError("cannot specify both (pool, zero_for_one) tuples and directions")
        steps: list[tuple[SolanaPool, bool]] = []
        for item in pools:
            if not (isinstance(item, tuple) and len(item) == 2 and isinstance(item[0], SolanaPool)):
                raise TypeError("expected sequence of SolanaPool or (SolanaPool, bool)")
            steps.append((item[0], bool(item[1])))
        resolved_start = steps[0][0].token0 if steps[0][1] else steps[0][0].token1
        if start_token is not None and start_token != resolved_start:
            raise ValueError(f"start_token {start_token!r} mismatches hop 0 input token {resolved_start!r}")
    else:
        pool_list: list[SolanaPool] = []
        for item in pools:
            if not isinstance(item, SolanaPool):
                raise TypeError("expected sequence of SolanaPool or (SolanaPool, bool)")
            pool_list.append(item)
        if directions is not None:
            if len(directions) != len(pool_list):
                raise ValueError("directions length must match pools length")
            steps = [(p, bool(d)) for p, d in zip(pool_list, directions)]
            resolved_start = steps[0][0].token0 if steps[0][1] else steps[0][0].token1
            if start_token is not None and start_token != resolved_start:
                raise ValueError(f"start_token {start_token!r} mismatches hop 0 input token {resolved_start!r}")
        else:
            p0 = pool_list[0]
            if start_token is not None:
                cur_tok = start_token
            elif len(pool_list) >= 2:
                p1_tokens = (pool_list[1].token0, pool_list[1].token1)
                if p0.token1 in p1_tokens:
                    cur_tok = p0.token0
                elif p0.token0 in p1_tokens:
                    cur_tok = p0.token1
                else:
                    raise ValueError(
                        f"disconnected route between {p0.pool_id} ({p0.token0}/{p0.token1}) "
                        f"and {pool_list[1].pool_id} ({pool_list[1].token0}/{pool_list[1].token1})"
                    )
            else:
                cur_tok = p0.token0
            resolved_start = cur_tok
            steps = []
            for p in pool_list:
                if cur_tok == p.token0:
                    steps.append((p, True))
                    cur_tok = p.token1
                elif cur_tok == p.token1:
                    steps.append((p, False))
                    cur_tok = p.token0
                else:
                    raise ValueError(
                        f"disconnected route: token {cur_tok!r} not in pool {p.pool_id} ({p.token0}/{p.token1})"
                    )

    # Validate strict token continuity across all hops
    cur = resolved_start
    for idx, (pool, zfo) in enumerate(steps):
        expected_in = pool.token0 if zfo else pool.token1
        next_tok = pool.token1 if zfo else pool.token0
        if expected_in != cur:
            raise ValueError(
                f"token discontinuity at hop {idx} ({pool.pool_id}): expected input {cur!r}, got {expected_in!r}"
            )
        cur = next_tok
    return steps, resolved_start


def simulate_route(
    pools: Sequence[SolanaPool] | Sequence[tuple[SolanaPool, bool]],
    amount_in: float,
    *,
    directions: Sequence[bool] | None = None,
    start_token: str | None = None,
) -> RouteResult:
    """Simulate a deterministic multi-hop swap route through Solana DEX pools."""
    if not _is_finite(amount_in) or float(amount_in) <= 0.0:
        raise ValueError(f"amount_in must be positive and finite, got {amount_in!r}")
    steps, token_in = _resolve_route_steps(pools, directions=directions, start_token=start_token)

    amt = float(amount_in)
    cur_amt = amt
    spot_prod = 1.0
    fee_keep_prod = 1.0
    hops: list[HopResult] = []
    any_exhausted = False

    for pool, zfo in steps:
        hop_spot = pool.spot_price_0_to_1 if zfo else pool.spot_price_1_to_0
        spot_prod *= hop_spot
        fee_keep_prod *= 1.0 - pool.fee_rate
        if cur_amt > 0.0:
            hop = simulate_hop(pool, cur_amt, zfo)
        else:
            tin = pool.token0 if zfo else pool.token1
            tout = pool.token1 if zfo else pool.token0
            hop = HopResult(
                pool_id=pool.pool_id,
                pool_type=pool.pool_type,
                token_in=tin,
                token_out=tout,
                zero_for_one=zfo,
                amount_in=0.0,
                amount_in_used=0.0,
                amount_in_unfilled=0.0,
                amount_out=0.0,
                fee_paid_in=0.0,
                spot_px=hop_spot,
                effective_px=0.0,
                price_impact_bp=BP_DENOM,
                exhausted_band=True,
            )
        hops.append(hop)
        cur_amt = hop.amount_out
        any_exhausted = any_exhausted or hop.exhausted_band

    token_out = hops[-1].token_out
    eff_px = cur_amt / amt
    denom = fee_keep_prod * spot_prod
    if denom > 0.0:
        impact_frac = min(1.0, max(0.0, 1.0 - eff_px / denom))
    else:
        impact_frac = 1.0

    return RouteResult(
        token_in=token_in,
        token_out=token_out,
        is_cycle=(token_in == token_out),
        amount_in=amt,
        amount_out=cur_amt,
        spot_px=spot_prod,
        effective_px=eff_px,
        total_fee_bp=BP_DENOM * (1.0 - fee_keep_prod),
        price_impact_bp=BP_DENOM * impact_frac,
        exhausted_band=any_exhausted,
        hops=tuple(hops),
    )


def jito_land_probability(
    tip_frac: float,
    *,
    half_tip_frac: float = 0.50,
    exponent: float = 2.0,
    max_p_land: float = 0.95,
) -> float:
    """Concave Tullock/Hill contest landing probability P_land(tip_share) in [0, max_p_land]."""
    if not _is_finite(tip_frac) or not (0.0 <= float(tip_frac) <= 1.0):
        raise ValueError(f"tip_frac must be in [0, 1], got {tip_frac!r}")
    if not _is_finite(half_tip_frac) or float(half_tip_frac) <= 0.0:
        raise ValueError("half_tip_frac must be positive")
    if not _is_finite(exponent) or float(exponent) <= 0.0:
        raise ValueError("exponent must be positive")
    if not _is_finite(max_p_land) or not (0.0 <= float(max_p_land) <= 1.0):
        raise ValueError("max_p_land must be in [0, 1]")
    t = float(tip_frac)
    if t == 0.0:
        return 0.0
    tk = t ** float(exponent)
    hk = float(half_tip_frac) ** float(exponent)
    return float(max_p_land) * (tk / (tk + hk))


@dataclass(frozen=True)
class AtomicArbResult:
    """Evaluation of a flash-funded cyclic arbitrage under Jito bundle or public tx mode."""

    mode: ExecutionMode
    borrow_usd: float
    amount_out_usd: float
    gross_profit_usd: float
    flash_fee_usd: float
    base_fee_usd: float
    surplus_pre_tip_usd: float
    tip_or_priority_fee_usd: float
    p_land: float
    revert_prob: float
    net_profit_if_landed_usd: float
    expected_revert_loss_usd: float
    expected_profit_usd: float
    price_impact_bp: float
    exhausted_band: bool
    accepted: bool
    reject_reason: str | None
    route: RouteResult


def _resolve_p_land(p_land: float | Callable[[float], float], tip_frac: float) -> float:
    val = float(p_land(tip_frac)) if callable(p_land) else float(p_land)
    if not _is_finite(val) or not (0.0 <= val <= 1.0):
        raise ValueError(f"p_land must evaluate to a finite probability in [0, 1], got {val!r}")
    return val


def evaluate_jito_atomic_arb(
    route_pools: Sequence[SolanaPool] | Sequence[tuple[SolanaPool, bool]],
    borrow_usd: float,
    flash_fee_bp: float = 0.0,
    jito_tip_frac: float = 0.50,
    base_fee_usd: float = 0.01,
    p_land: float | Callable[[float], float] = 0.50,
    mode: ExecutionMode = "jito_bundle",
    revert_prob: float = 0.35,
    *,
    directions: Sequence[bool] | None = None,
    start_token: str | None = None,
    priority_fee_usd: float | None = None,
) -> AtomicArbResult:
    """Evaluate cyclic flash-funded arbitrage under Jito atomic bundle vs. public tx.

    Jito bundle mode (``mode="jito_bundle"``):
        Tip is paid conditionally out of positive pre-tip surplus only if the bundle
        lands. Dropped/reverted bundles incur zero gas and zero tip burn:
        ``E[profit] = P_land(tip_share) * (gross - flash_fee - base_fee - tip)``.

    Public priority-fee mode (``mode="public_tx"``):
        Upfront priority fee (defaults to the apples-to-apples bid
        ``jito_tip_frac * max(surplus, 0)``) plus ``base_fee_usd`` are burned on-chain
        with probability ``P_land * revert_prob`` when state contention causes a revert:
        ``E[profit] = P_land * (1 - revert_prob) * (surplus - prio_fee)
                      - P_land * revert_prob * (base_fee + prio_fee)``.
    """
    if not _is_finite(borrow_usd) or float(borrow_usd) <= 0.0:
        raise ValueError(f"borrow_usd must be positive and finite, got {borrow_usd!r}")
    if not _is_finite(flash_fee_bp) or float(flash_fee_bp) < 0.0:
        raise ValueError(f"flash_fee_bp must be non-negative and finite, got {flash_fee_bp!r}")
    if not _is_finite(jito_tip_frac) or not (0.0 <= float(jito_tip_frac) <= 1.0):
        raise ValueError(f"jito_tip_frac must be in [0, 1], got {jito_tip_frac!r}")
    if not _is_finite(base_fee_usd) or float(base_fee_usd) < 0.0:
        raise ValueError(f"base_fee_usd must be non-negative and finite, got {base_fee_usd!r}")
    if mode not in ("jito_bundle", "public_tx"):
        raise ValueError(f"unsupported mode: {mode!r}")
    if not _is_finite(revert_prob) or not (0.0 <= float(revert_prob) <= 1.0):
        raise ValueError(f"revert_prob must be in [0, 1], got {revert_prob!r}")
    if priority_fee_usd is not None and (not _is_finite(priority_fee_usd) or float(priority_fee_usd) < 0.0):
        raise ValueError(f"priority_fee_usd must be non-negative and finite, got {priority_fee_usd!r}")

    borrow = float(borrow_usd)
    tip_frac = float(jito_tip_frac)
    base_fee = float(base_fee_usd)
    r_prob = float(revert_prob)
    pl = _resolve_p_land(p_land, tip_frac)

    route = simulate_route(route_pools, borrow, directions=directions, start_token=start_token)
    gross_profit = route.amount_out - borrow
    flash_fee = borrow * (float(flash_fee_bp) / BP_DENOM)
    surplus = gross_profit - flash_fee - base_fee

    if not route.is_cycle:
        return AtomicArbResult(
            mode=mode,
            borrow_usd=borrow,
            amount_out_usd=route.amount_out,
            gross_profit_usd=gross_profit,
            flash_fee_usd=flash_fee,
            base_fee_usd=base_fee,
            surplus_pre_tip_usd=surplus,
            tip_or_priority_fee_usd=0.0,
            p_land=pl,
            revert_prob=0.0 if mode == "jito_bundle" else r_prob,
            net_profit_if_landed_usd=0.0,
            expected_revert_loss_usd=0.0,
            expected_profit_usd=0.0,
            price_impact_bp=route.price_impact_bp,
            exhausted_band=route.exhausted_band,
            accepted=False,
            reject_reason="non_cyclic_route",
            route=route,
        )

    if surplus <= 0.0:
        return AtomicArbResult(
            mode=mode,
            borrow_usd=borrow,
            amount_out_usd=route.amount_out,
            gross_profit_usd=gross_profit,
            flash_fee_usd=flash_fee,
            base_fee_usd=base_fee,
            surplus_pre_tip_usd=surplus,
            tip_or_priority_fee_usd=0.0,
            p_land=pl,
            revert_prob=0.0 if mode == "jito_bundle" else r_prob,
            net_profit_if_landed_usd=surplus,
            expected_revert_loss_usd=0.0,
            expected_profit_usd=0.0,
            price_impact_bp=route.price_impact_bp,
            exhausted_band=route.exhausted_band,
            accepted=False,
            reject_reason="non_positive_surplus",
            route=route,
        )

    if mode == "jito_bundle":
        tip_usd = tip_frac * surplus
        net_if_landed = surplus - tip_usd
        expected_revert_loss = 0.0
        expected_profit = pl * net_if_landed
        effective_revert = 0.0
    else:
        prio_fee = float(priority_fee_usd) if priority_fee_usd is not None else tip_frac * surplus
        tip_usd = prio_fee
        net_if_landed = surplus - prio_fee
        expected_revert_loss = pl * r_prob * (base_fee + prio_fee)
        expected_profit = pl * (1.0 - r_prob) * net_if_landed - expected_revert_loss
        effective_revert = r_prob

    accepted = expected_profit > 0.0
    if accepted:
        reason = None
    elif pl == 0.0:
        reason = "zero_land_probability"
    elif net_if_landed <= 0.0:
        reason = "tip_consumes_surplus"
    else:
        reason = "negative_expected_value"

    return AtomicArbResult(
        mode=mode,
        borrow_usd=borrow,
        amount_out_usd=route.amount_out,
        gross_profit_usd=gross_profit,
        flash_fee_usd=flash_fee,
        base_fee_usd=base_fee,
        surplus_pre_tip_usd=surplus,
        tip_or_priority_fee_usd=tip_usd,
        p_land=pl,
        revert_prob=effective_revert,
        net_profit_if_landed_usd=net_if_landed,
        expected_revert_loss_usd=expected_revert_loss,
        expected_profit_usd=expected_profit,
        price_impact_bp=route.price_impact_bp,
        exhausted_band=route.exhausted_band,
        accepted=accepted,
        reject_reason=reason,
        route=route,
    )


@dataclass(frozen=True)
class BundleSizeOptimizationResult:
    """Deterministic global borrow-size optimization result."""

    optimal_borrow_usd: float
    expected_profit_usd: float
    accepted: bool
    evaluation: AtomicArbResult
    evaluated_points: int


def _hop0_clmm_cap_input(pool: SolanaPool, zero_for_one: bool) -> float | None:
    """Exact gross input that saturates hop-0 active CLMM band (if finite & positive)."""
    if pool.pool_type != "clmm_band":
        return None
    L = float(pool.liquidity)
    s = float(pool.sqrt_price)
    if zero_for_one:
        max_eff = L * (1.0 / float(pool.sqrt_price_lower) - 1.0 / s)
    else:
        max_eff = L * (float(pool.sqrt_price_upper) - s)
    if max_eff <= 0.0:
        return None
    return max_eff / (1.0 - pool.fee_rate)


def optimize_jito_bundle_size(
    route_pools: Sequence[SolanaPool] | Sequence[tuple[SolanaPool, bool]],
    min_borrow_usd: float = 10.0,
    max_borrow_usd: float = 1_000_000.0,
    flash_fee_bp: float = 0.0,
    jito_tip_frac: float = 0.50,
    base_fee_usd: float = 0.01,
    p_land: float | Callable[[float], float] = 0.50,
    mode: ExecutionMode = "jito_bundle",
    revert_prob: float = 0.35,
    *,
    directions: Sequence[bool] | None = None,
    start_token: str | None = None,
    priority_fee_usd: float | None = None,
    grid_points: int = 64,
    refine_iters: int = 60,
) -> BundleSizeOptimizationResult:
    """Deterministically maximize net expected USD profit across borrow sizes.

    Uses a log-spaced bracket scan (augmented with any hop-0 CLMM band-cap kink)
    followed by derivative-free golden-section refinement on the globally unimodal
    cyclic pre-tip surplus curve ``S(B)``, then verifies the exact expected-profit
    evaluation at the optimum.
    """
    if not (_is_finite(min_borrow_usd) and _is_finite(max_borrow_usd)):
        raise ValueError("min_borrow_usd and max_borrow_usd must be finite")
    lo_bound = float(min_borrow_usd)
    hi_bound = float(max_borrow_usd)
    if lo_bound <= 0.0 or lo_bound > hi_bound:
        raise ValueError(f"require 0 < min_borrow_usd <= max_borrow_usd, got ({lo_bound}, {hi_bound})")
    if int(grid_points) < 3:
        raise ValueError("grid_points must be >= 3")
    if int(refine_iters) < 0:
        raise ValueError("refine_iters must be >= 0")

    steps, resolved_start = _resolve_route_steps(route_pools, directions=directions, start_token=start_token)
    eval_count = 0

    def _eval(b: float) -> AtomicArbResult:
        nonlocal eval_count
        eval_count += 1
        return evaluate_jito_atomic_arb(
            steps,
            b,
            flash_fee_bp=flash_fee_bp,
            jito_tip_frac=jito_tip_frac,
            base_fee_usd=base_fee_usd,
            p_land=p_land,
            mode=mode,
            revert_prob=revert_prob,
            start_token=resolved_start,
            priority_fee_usd=priority_fee_usd,
        )

    if lo_bound == hi_bound:
        res = _eval(lo_bound)
        return BundleSizeOptimizationResult(
            optimal_borrow_usd=lo_bound if res.accepted else 0.0,
            expected_profit_usd=res.expected_profit_usd if res.accepted else 0.0,
            accepted=res.accepted,
            evaluation=res,
            evaluated_points=eval_count,
        )

    grid_list = list(np.geomspace(lo_bound, hi_bound, int(grid_points)))
    hop0_cap = _hop0_clmm_cap_input(steps[0][0], steps[0][1])
    if hop0_cap is not None and lo_bound < hop0_cap < hi_bound:
        grid_list.append(hop0_cap)
    grid = np.unique(np.asarray(grid_list, dtype=float))

    # Maximize unimodal pre-tip surplus S(B) to locate global bracket without missing narrow EV windows
    grid_evals = [_eval(float(b)) for b in grid]
    surpluses = np.asarray([e.surplus_pre_tip_usd for e in grid_evals], dtype=float)
    best_idx = int(np.argmax(surpluses))

    a = float(grid[max(0, best_idx - 1)])
    b_hi = float(grid[min(len(grid) - 1, best_idx + 1)])

    best_eval = grid_evals[best_idx]
    if best_eval.route.is_cycle and int(refine_iters) > 0 and b_hi > a:
        c = b_hi - _GOLDEN_INV_PHI * (b_hi - a)
        d = a + _GOLDEN_INV_PHI * (b_hi - a)
        ec = _eval(c)
        ed = _eval(d)
        for _ in range(int(refine_iters)):
            if ec.surplus_pre_tip_usd >= ed.surplus_pre_tip_usd:
                b_hi = d
                d = c
                ed = ec
                c = b_hi - _GOLDEN_INV_PHI * (b_hi - a)
                ec = _eval(c)
            else:
                a = c
                c = d
                ec = ed
                d = a + _GOLDEN_INV_PHI * (b_hi - a)
                ed = _eval(d)

        candidates = [best_eval, ec, ed, _eval(0.5 * (a + b_hi))]
        if hop0_cap is not None and a <= hop0_cap <= b_hi:
            candidates.append(_eval(hop0_cap))
        best_eval = max(
            candidates,
            key=lambda r: (r.accepted, r.expected_profit_usd, r.surplus_pre_tip_usd),
        )

    return BundleSizeOptimizationResult(
        optimal_borrow_usd=best_eval.borrow_usd if best_eval.accepted else 0.0,
        expected_profit_usd=best_eval.expected_profit_usd if best_eval.accepted else 0.0,
        accepted=best_eval.accepted,
        evaluation=best_eval,
        evaluated_points=eval_count,
    )


@dataclass(frozen=True)
class L2Book:
    """Hyperliquid L2 order book snapshot with (price, base_size) levels."""

    bids: tuple[tuple[float, float], ...]
    asks: tuple[tuple[float, float], ...]


@dataclass(frozen=True)
class L2WalkResult:
    """Result of walking one side of an L2 order book (never fills at mid)."""

    filled: bool
    vwap_px: float
    best_px: float
    worst_px: float
    filled_qty: float
    filled_usd: float
    levels_consumed: int


def _normalize_l2_levels(raw: Any, *, descending: bool) -> list[tuple[float, float]]:
    levels: list[tuple[float, float]] = []
    if raw is None:
        return levels
    for item in raw:
        if isinstance(item, Mapping):
            px = float(item["px"])
            sz = float(item["sz"])
        else:
            px = float(item[0])
            sz = float(item[1])
        if not (_is_finite(px) and _is_finite(sz)) or px <= 0.0 or sz <= 0.0:
            raise ValueError(f"invalid L2 level ({px!r}, {sz!r}); price and size must be positive and finite")
        levels.append((px, sz))
    levels.sort(key=lambda lv: lv[0], reverse=descending)
    return levels


def _extract_l2(hl_perp_l2: L2Book | Mapping[str, Any]) -> tuple[list[tuple[float, float]], list[tuple[float, float]]]:
    if isinstance(hl_perp_l2, L2Book):
        bids_raw, asks_raw = hl_perp_l2.bids, hl_perp_l2.asks
    elif isinstance(hl_perp_l2, Mapping):
        bids_raw = hl_perp_l2.get("bids", ())
        asks_raw = hl_perp_l2.get("asks", ())
    else:
        raise TypeError("hl_perp_l2 must be an L2Book or Mapping with 'bids' and 'asks'")
    return (
        _normalize_l2_levels(bids_raw, descending=True),
        _normalize_l2_levels(asks_raw, descending=False),
    )


def walk_l2_by_base(levels: Sequence[tuple[float, float]], target_qty: float) -> L2WalkResult:
    """Walk sorted L2 levels to fill exact base-asset quantity ``target_qty``."""
    if not levels or not _is_finite(target_qty) or float(target_qty) <= 0.0:
        return L2WalkResult(False, 0.0, 0.0, 0.0, 0.0, 0.0, 0)
    rem = float(target_qty)
    filled_qty = 0.0
    filled_usd = 0.0
    consumed = 0
    best_px = levels[0][0]
    worst_px = best_px

    for px, sz in levels:
        if rem <= 1e-12 * max(1.0, float(target_qty)):
            break
        take = min(rem, sz)
        filled_qty += take
        filled_usd += take * px
        rem -= take
        consumed += 1
        worst_px = px

    if rem > 1e-12 * max(1.0, float(target_qty)):
        vwap = filled_usd / filled_qty if filled_qty > 0.0 else 0.0
        return L2WalkResult(False, vwap, best_px, worst_px, filled_qty, filled_usd, consumed)

    return L2WalkResult(True, filled_usd / filled_qty, best_px, worst_px, filled_qty, filled_usd, consumed)


def walk_l2_by_notional(levels: Sequence[tuple[float, float]], target_usd: float) -> L2WalkResult:
    """Walk sorted L2 levels to spend exact USD notional ``target_usd``."""
    if not levels or not _is_finite(target_usd) or float(target_usd) <= 0.0:
        return L2WalkResult(False, 0.0, 0.0, 0.0, 0.0, 0.0, 0)
    rem = float(target_usd)
    filled_qty = 0.0
    filled_usd = 0.0
    consumed = 0
    best_px = levels[0][0]
    worst_px = best_px

    for px, sz in levels:
        if rem <= 1e-9 * max(1.0, float(target_usd)):
            break
        avail_usd = px * sz
        spend = min(rem, avail_usd)
        filled_usd += spend
        filled_qty += spend / px
        rem -= spend
        consumed += 1
        worst_px = px

    if rem > 1e-9 * max(1.0, float(target_usd)):
        vwap = filled_usd / filled_qty if filled_qty > 0.0 else 0.0
        return L2WalkResult(False, vwap, best_px, worst_px, filled_qty, filled_usd, consumed)

    return L2WalkResult(True, filled_usd / filled_qty, best_px, worst_px, filled_qty, filled_usd, consumed)


@dataclass(frozen=True)
class SolanaHLBasisResult:
    """Cross-venue Solana DEX vs. Hyperliquid perp dislocation evaluation."""

    coin: str
    direction: BasisDirection
    size_usd: float
    base_qty: float
    sol_dex_px: float
    sol_exec_px: float
    sol_impact_bp: float
    hl_mid_px: float
    hl_best_px: float
    hl_vwap_px: float
    hl_l2_slippage_bp: float
    hl_depth_impact_bp: float
    hl_levels_consumed: int
    raw_mid_basis_bp: float
    gross_edge_bp: float
    hl_fee_bp: float
    sol_fee_bp: float
    delay_drift_bp: float
    bridge_fee_bp: float
    net_edge_bp: float
    net_edge_usd: float
    executable: bool
    accepted: bool
    reject_reason: str | None


def delay_drift_penalty_bp(transfer_delay_s: float, ann_vol: float, z_adverse: float) -> float:
    """Adverse price-drift penalty in bp over bridge/settlement latency ``transfer_delay_s``."""
    if not _is_finite(transfer_delay_s) or float(transfer_delay_s) < 0.0:
        raise ValueError(f"transfer_delay_s must be non-negative and finite, got {transfer_delay_s!r}")
    if not _is_finite(ann_vol) or float(ann_vol) < 0.0:
        raise ValueError(f"ann_vol must be non-negative and finite, got {ann_vol!r}")
    if not _is_finite(z_adverse) or float(z_adverse) < 0.0:
        raise ValueError(f"z_adverse must be non-negative and finite, got {z_adverse!r}")
    sigma_dt = float(ann_vol) * math.sqrt(float(transfer_delay_s) / SECONDS_PER_YEAR)
    return BP_DENOM * float(z_adverse) * sigma_dt


def evaluate_solana_hl_basis(
    coin: str,
    sol_dex_px: float,
    sol_impact_bp: float,
    hl_perp_l2: L2Book | Mapping[str, Any],
    size_usd: float,
    hl_fee_bp: float = 4.5,
    sol_fee_bp: float = 5.0,
    transfer_delay_s: float = 30.0,
    ann_vol: float = 0.80,
    z_adverse: float = 1.0,
    *,
    bridge_fee_usd: float = 0.0,
    min_order_usd: float = HL_MIN_ORDER_USD,
) -> SolanaHLBasisResult:
    """Evaluate cross-venue Solana DEX spot vs. Hyperliquid perp basis dislocation.

    Strictly walks the Hyperliquid L2 book (never fills at mid), enforces Hyperliquid's
    $10 minimum order notional, charges both venues' fees and Solana price impact, and
    applies a volatility-scaled settlement/bridge delay-drift penalty.
    """
    if not coin:
        raise ValueError("coin must be non-empty")
    if not _is_finite(sol_dex_px) or float(sol_dex_px) <= 0.0:
        raise ValueError(f"sol_dex_px must be positive and finite, got {sol_dex_px!r}")
    if not _is_finite(sol_impact_bp) or not (0.0 <= float(sol_impact_bp) < BP_DENOM):
        raise ValueError(f"sol_impact_bp must be finite in [0, 10000), got {sol_impact_bp!r}")
    if not _is_finite(size_usd) or float(size_usd) <= 0.0:
        raise ValueError(f"size_usd must be positive and finite, got {size_usd!r}")
    if not _is_finite(hl_fee_bp) or float(hl_fee_bp) < 0.0:
        raise ValueError(f"hl_fee_bp must be non-negative and finite, got {hl_fee_bp!r}")
    if not _is_finite(sol_fee_bp) or float(sol_fee_bp) < 0.0:
        raise ValueError(f"sol_fee_bp must be non-negative and finite, got {sol_fee_bp!r}")
    if not _is_finite(bridge_fee_usd) or float(bridge_fee_usd) < 0.0:
        raise ValueError(f"bridge_fee_usd must be non-negative and finite, got {bridge_fee_usd!r}")
    if not _is_finite(min_order_usd) or float(min_order_usd) < 0.0:
        raise ValueError(f"min_order_usd must be non-negative and finite, got {min_order_usd!r}")

    sol_px = float(sol_dex_px)
    sol_imp = float(sol_impact_bp)
    sz_usd = float(size_usd)
    hl_fee = float(hl_fee_bp)
    sol_fee = float(sol_fee_bp)
    drift_bp = delay_drift_penalty_bp(transfer_delay_s, ann_vol, z_adverse)
    bridge_bp = BP_DENOM * (float(bridge_fee_usd) / sz_usd)

    bids, asks = _extract_l2(hl_perp_l2)

    def _reject(reason: str, hl_mid: float = 0.0, raw_basis: float = 0.0) -> SolanaHLBasisResult:
        return SolanaHLBasisResult(
            coin=coin,
            direction="none",
            size_usd=sz_usd,
            base_qty=0.0,
            sol_dex_px=sol_px,
            sol_exec_px=sol_px,
            sol_impact_bp=sol_imp,
            hl_mid_px=hl_mid,
            hl_best_px=0.0,
            hl_vwap_px=0.0,
            hl_l2_slippage_bp=0.0,
            hl_depth_impact_bp=0.0,
            hl_levels_consumed=0,
            raw_mid_basis_bp=raw_basis,
            gross_edge_bp=0.0,
            hl_fee_bp=hl_fee,
            sol_fee_bp=sol_fee,
            delay_drift_bp=drift_bp,
            bridge_fee_bp=bridge_bp,
            net_edge_bp=0.0,
            net_edge_usd=0.0,
            executable=False,
            accepted=False,
            reject_reason=reason,
        )

    if not bids or not asks:
        return _reject("empty_hl_book")

    best_bid = bids[0][0]
    best_ask = asks[0][0]
    if best_bid >= best_ask:
        return _reject("crossed_hl_book")

    hl_mid = 0.5 * (best_bid + best_ask)
    raw_basis_bp = BP_DENOM * (hl_mid / sol_px - 1.0)

    if sz_usd < float(min_order_usd):
        return _reject("below_hl_min_order", hl_mid=hl_mid, raw_basis=raw_basis_bp)

    candidates: list[SolanaHLBasisResult] = []

    # Direction 1: buy Solana DEX spot, sell exact base quantity into HL L2 bids
    sol_buy_px = sol_px * (1.0 + sol_imp / BP_DENOM)
    qty_buy_sol = sz_usd / sol_buy_px
    walk_bid = walk_l2_by_base(bids, qty_buy_sol)
    if walk_bid.filled:
        gross_bp = BP_DENOM * (walk_bid.vwap_px / sol_buy_px - 1.0)
        hl_slip_bp = BP_DENOM * (hl_mid - walk_bid.vwap_px) / hl_mid
        hl_depth_bp = BP_DENOM * (best_bid - walk_bid.vwap_px) / best_bid
        net_bp = gross_bp - hl_fee - sol_fee - drift_bp - bridge_bp
        net_usd = sz_usd * (net_bp / BP_DENOM)
        ok = net_bp > 0.0
        candidates.append(
            SolanaHLBasisResult(
                coin=coin,
                direction="buy_sol_sell_hl",
                size_usd=sz_usd,
                base_qty=qty_buy_sol,
                sol_dex_px=sol_px,
                sol_exec_px=sol_buy_px,
                sol_impact_bp=sol_imp,
                hl_mid_px=hl_mid,
                hl_best_px=best_bid,
                hl_vwap_px=walk_bid.vwap_px,
                hl_l2_slippage_bp=hl_slip_bp,
                hl_depth_impact_bp=hl_depth_bp,
                hl_levels_consumed=walk_bid.levels_consumed,
                raw_mid_basis_bp=raw_basis_bp,
                gross_edge_bp=gross_bp,
                hl_fee_bp=hl_fee,
                sol_fee_bp=sol_fee,
                delay_drift_bp=drift_bp,
                bridge_fee_bp=bridge_bp,
                net_edge_bp=net_bp,
                net_edge_usd=net_usd,
                executable=True,
                accepted=ok,
                reject_reason=None if ok else "non_positive_net_edge",
            )
        )

    # Direction 2: buy exact notional on HL L2 asks, sell acquired base quantity on Solana DEX
    sol_sell_px = sol_px * (1.0 - sol_imp / BP_DENOM)
    walk_ask = walk_l2_by_notional(asks, sz_usd)
    if walk_ask.filled:
        gross_bp = BP_DENOM * (sol_sell_px / walk_ask.vwap_px - 1.0)
        hl_slip_bp = BP_DENOM * (walk_ask.vwap_px - hl_mid) / hl_mid
        hl_depth_bp = BP_DENOM * (walk_ask.vwap_px - best_ask) / best_ask
        net_bp = gross_bp - hl_fee - sol_fee - drift_bp - bridge_bp
        net_usd = sz_usd * (net_bp / BP_DENOM)
        ok = net_bp > 0.0
        candidates.append(
            SolanaHLBasisResult(
                coin=coin,
                direction="sell_sol_buy_hl",
                size_usd=sz_usd,
                base_qty=walk_ask.filled_qty,
                sol_dex_px=sol_px,
                sol_exec_px=sol_sell_px,
                sol_impact_bp=sol_imp,
                hl_mid_px=hl_mid,
                hl_best_px=best_ask,
                hl_vwap_px=walk_ask.vwap_px,
                hl_l2_slippage_bp=hl_slip_bp,
                hl_depth_impact_bp=hl_depth_bp,
                hl_levels_consumed=walk_ask.levels_consumed,
                raw_mid_basis_bp=raw_basis_bp,
                gross_edge_bp=gross_bp,
                hl_fee_bp=hl_fee,
                sol_fee_bp=sol_fee,
                delay_drift_bp=drift_bp,
                bridge_fee_bp=bridge_bp,
                net_edge_bp=net_bp,
                net_edge_usd=net_usd,
                executable=True,
                accepted=ok,
                reject_reason=None if ok else "non_positive_net_edge",
            )
        )

    if not candidates:
        return _reject("insufficient_hl_depth", hl_mid=hl_mid, raw_basis=raw_basis_bp)

    return max(candidates, key=lambda c: c.net_edge_bp)


@dataclass(frozen=True)
class SolanaStreamEvent:
    """Single chronological market-state event for causal stream scanning.

    Clock domains are kept separate per ``docs/GROUND_TRUTH.md`` §0.2:
      - ``recv_ms``: local receipt time (strictly non-decreasing causal clock).
      - ``event_ms``: venue or slot production timestamp.
    """

    recv_ms: int
    event_ms: int
    kind: StreamEventKind
    slot: int | None = None
    pool: SolanaPool | None = None
    coin: str | None = None
    hl_l2: L2Book | Mapping[str, Any] | None = None
    sol_dex_px: float | None = None
    sol_impact_bp: float = 0.0


@dataclass(frozen=True)
class StreamDecision:
    """Causal decision emitted at a single stream event without future peeking."""

    event_idx: int
    recv_ms: int
    event_ms: int
    kind: Literal["atomic_arb", "basis_arb"]
    target_id: str
    accepted: bool
    expected_profit_usd: float
    reject_reason: str | None
    atomic_result: BundleSizeOptimizationResult | None = None
    basis_result: SolanaHLBasisResult | None = None


@dataclass(frozen=True)
class StreamScanResult:
    """Aggregate output of a strictly chronological stream scan."""

    total_events: int
    decisions: tuple[StreamDecision, ...]
    accepted_decisions: tuple[StreamDecision, ...]
    stale_rejections: int
    total_expected_profit_usd: float


@dataclass(frozen=True)
class _StampedPool:
    pool: SolanaPool
    recv_ms: int
    event_ms: int
    slot: int | None


@dataclass(frozen=True)
class _StampedL2:
    hl_l2: L2Book | Mapping[str, Any]
    recv_ms: int
    event_ms: int


@dataclass(frozen=True)
class _StampedSpot:
    sol_dex_px: float
    sol_impact_bp: float
    recv_ms: int
    event_ms: int
    slot: int | None


def _is_stale(now_ms: int, snap_recv_ms: int, snap_event_ms: int, max_age_ms: int) -> bool:
    recv_age = now_ms - snap_recv_ms
    event_age = now_ms - snap_event_ms
    return recv_age > max_age_ms or event_age > max_age_ms


def scan_solana_stream(
    events: Iterable[SolanaStreamEvent],
    *,
    routes: Sequence[Sequence[str]] | None = None,
    quote_token: str = "USDC",
    max_age_ms: int = 2_000,
    max_slot_lag: int | None = None,
    strict_order: bool = True,
    min_borrow_usd: float = 10.0,
    max_borrow_usd: float = 250_000.0,
    flash_fee_bp: float = 0.0,
    jito_tip_frac: float = 0.50,
    base_fee_usd: float = 0.01,
    p_land: float | Callable[[float], float] = 0.50,
    mode: ExecutionMode = "jito_bundle",
    revert_prob: float = 0.35,
    priority_fee_usd: float | None = None,
    basis_size_usd: float = 1_000.0,
    hl_fee_bp: float = 4.5,
    sol_fee_bp: float = 5.0,
    transfer_delay_s: float = 30.0,
    ann_vol: float = 0.80,
    z_adverse: float = 1.0,
    bridge_fee_usd: float = 0.0,
) -> StreamScanResult:
    """Strictly chronological, single-pass causal scanner with staleness guards.

    Processes ``events`` in order of ``recv_ms`` without ever inspecting future events.
    Delayed packets with an older ``event_ms`` than the cached snapshot for the same
    ``pool_id`` or ``coin`` are ignored rather than rolling state backward. Any route
    or cross-venue pair with a stale constituent leg (exceeding ``max_age_ms`` on either
    receipt age or venue-event latency, or exceeding ``max_slot_lag``) is rejected.
    """
    if int(max_age_ms) < 0:
        raise ValueError(f"max_age_ms must be non-negative, got {max_age_ms!r}")
    if max_slot_lag is not None and int(max_slot_lag) < 0:
        raise ValueError(f"max_slot_lag must be non-negative, got {max_slot_lag!r}")

    explicit_routes: list[tuple[str, ...]] | None = (
        [tuple(r) for r in routes] if routes is not None else None
    )

    latest_pools: dict[str, _StampedPool] = {}
    latest_hl_l2: dict[str, _StampedL2] = {}
    latest_sol_spot: dict[str, _StampedSpot] = {}

    decisions: list[StreamDecision] = []
    stale_rejections = 0
    last_recv_ms: int | None = None
    total_events = 0

    for idx, ev in enumerate(events):
        total_events += 1
        now_ms = int(ev.recv_ms)
        ev_ms = int(ev.event_ms)

        if last_recv_ms is not None and now_ms < last_recv_ms:
            if strict_order:
                raise ValueError(
                    f"non-chronological stream at index {idx}: recv_ms {now_ms} < previous {last_recv_ms}"
                )
            continue
        last_recv_ms = now_ms

        if ev.kind == "pool_update":
            if ev.pool is None:
                raise ValueError(f"event {idx}: pool_update requires pool")
            pid = ev.pool.pool_id
            prev = latest_pools.get(pid)
            if prev is not None and ev_ms < prev.event_ms:
                # Delayed out-of-order venue snapshot; never roll state backward
                continue
            latest_pools[pid] = _StampedPool(pool=ev.pool, recv_ms=now_ms, event_ms=ev_ms, slot=ev.slot)

            candidate_routes: list[tuple[str, ...]] = []
            if explicit_routes is not None:
                for rt in explicit_routes:
                    if pid in rt and all(p in latest_pools for p in rt):
                        candidate_routes.append(rt)
            else:
                pair = frozenset((ev.pool.token0, ev.pool.token1))
                peers = sorted(
                    other_id
                    for other_id, st in latest_pools.items()
                    if other_id != pid and frozenset((st.pool.token0, st.pool.token1)) == pair
                )
                for peer_id in peers:
                    candidate_routes.append((pid, peer_id))
                    candidate_routes.append((peer_id, pid))

            for rt in candidate_routes:
                stamps = [latest_pools[p] for p in rt]
                target_id = "->".join(rt)
                stale = any(_is_stale(now_ms, st.recv_ms, st.event_ms, int(max_age_ms)) for st in stamps)
                if not stale and max_slot_lag is not None:
                    slots = [st.slot for st in stamps if st.slot is not None]
                    if len(slots) >= 2 and (max(slots) - min(slots)) > int(max_slot_lag):
                        stale = True
                if stale:
                    stale_rejections += 1
                    decisions.append(
                        StreamDecision(
                            event_idx=idx,
                            recv_ms=now_ms,
                            event_ms=ev_ms,
                            kind="atomic_arb",
                            target_id=target_id,
                            accepted=False,
                            expected_profit_usd=0.0,
                            reject_reason="stale_pool",
                        )
                    )
                    continue

                route_pools = [st.pool for st in stamps]
                p0 = route_pools[0]
                start_tok = quote_token if quote_token in (p0.token0, p0.token1) else p0.token0
                opt = optimize_jito_bundle_size(
                    route_pools,
                    min_borrow_usd=min_borrow_usd,
                    max_borrow_usd=max_borrow_usd,
                    flash_fee_bp=flash_fee_bp,
                    jito_tip_frac=jito_tip_frac,
                    base_fee_usd=base_fee_usd,
                    p_land=p_land,
                    mode=mode,
                    revert_prob=revert_prob,
                    start_token=start_tok,
                    priority_fee_usd=priority_fee_usd,
                )
                decisions.append(
                    StreamDecision(
                        event_idx=idx,
                        recv_ms=now_ms,
                        event_ms=ev_ms,
                        kind="atomic_arb",
                        target_id=target_id,
                        accepted=opt.accepted,
                        expected_profit_usd=opt.expected_profit_usd,
                        reject_reason=opt.evaluation.reject_reason,
                        atomic_result=opt,
                    )
                )

        elif ev.kind in ("hl_l2", "sol_spot"):
            if not ev.coin:
                raise ValueError(f"event {idx}: {ev.kind} requires coin")
            coin = ev.coin
            if ev.kind == "hl_l2":
                if ev.hl_l2 is None:
                    raise ValueError(f"event {idx}: hl_l2 requires hl_l2 book")
                prev_l2 = latest_hl_l2.get(coin)
                if prev_l2 is not None and ev_ms < prev_l2.event_ms:
                    continue
                latest_hl_l2[coin] = _StampedL2(hl_l2=ev.hl_l2, recv_ms=now_ms, event_ms=ev_ms)
            else:
                if ev.sol_dex_px is None:
                    raise ValueError(f"event {idx}: sol_spot requires sol_dex_px")
                prev_spot = latest_sol_spot.get(coin)
                if prev_spot is not None and ev_ms < prev_spot.event_ms:
                    continue
                latest_sol_spot[coin] = _StampedSpot(
                    sol_dex_px=float(ev.sol_dex_px),
                    sol_impact_bp=float(ev.sol_impact_bp),
                    recv_ms=now_ms,
                    event_ms=ev_ms,
                    slot=ev.slot,
                )

            st_l2 = latest_hl_l2.get(coin)
            st_spot = latest_sol_spot.get(coin)
            if st_l2 is None or st_spot is None:
                continue

            if _is_stale(now_ms, st_l2.recv_ms, st_l2.event_ms, int(max_age_ms)) or _is_stale(
                now_ms, st_spot.recv_ms, st_spot.event_ms, int(max_age_ms)
            ):
                stale_rejections += 1
                decisions.append(
                    StreamDecision(
                        event_idx=idx,
                        recv_ms=now_ms,
                        event_ms=ev_ms,
                        kind="basis_arb",
                        target_id=coin,
                        accepted=False,
                        expected_profit_usd=0.0,
                        reject_reason="stale_quote",
                    )
                )
                continue

            res = evaluate_solana_hl_basis(
                coin=coin,
                sol_dex_px=st_spot.sol_dex_px,
                sol_impact_bp=st_spot.sol_impact_bp,
                hl_perp_l2=st_l2.hl_l2,
                size_usd=basis_size_usd,
                hl_fee_bp=hl_fee_bp,
                sol_fee_bp=sol_fee_bp,
                transfer_delay_s=transfer_delay_s,
                ann_vol=ann_vol,
                z_adverse=z_adverse,
                bridge_fee_usd=bridge_fee_usd,
            )
            decisions.append(
                StreamDecision(
                    event_idx=idx,
                    recv_ms=now_ms,
                    event_ms=ev_ms,
                    kind="basis_arb",
                    target_id=coin,
                    accepted=res.accepted,
                    expected_profit_usd=res.net_edge_usd if res.accepted else 0.0,
                    reject_reason=res.reject_reason,
                    basis_result=res,
                )
            )
        else:
            raise ValueError(f"unsupported stream event kind: {ev.kind!r}")

    accepted_list = tuple(d for d in decisions if d.accepted)
    total_ev = float(sum(d.expected_profit_usd for d in accepted_list))
    return StreamScanResult(
        total_events=total_events,
        decisions=tuple(decisions),
        accepted_decisions=accepted_list,
        stale_rejections=stale_rejections,
        total_expected_profit_usd=total_ev,
    )
