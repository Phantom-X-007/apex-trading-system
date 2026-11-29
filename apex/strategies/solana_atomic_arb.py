"""Solana Jito Atomic Bundle & Cross-Venue DEX/Perp Arbitrage Simulator (v2).

Pure causal simulation engine (pure stdlib math/hash/json + numpy only; zero I/O,
zero network calls, zero signing or account credentials). Implements the formal
specification in ``docs/pending/SOLANA_ATOMIC_ARB_SPEC.md`` per
``docs/GROUND_TRUTH.md`` §5-§6, upgraded in v2 with exact integer / ``Decimal``
multi-protocol Solana quoting:

1. Backwards-compatible constant-product (``cpmm``) and bounded active-tick
   concentrated-liquidity (``clmm_band``) swap pricing, Jito bundle vs. public tx
   economics, borrow-size optimization, cross-venue Solana DEX vs. Hyperliquid perp
   L2 basis walks, and chronological stream scanning.
2. Exact integer / ``Decimal`` multi-protocol quoting (zero float drift, floor
   outputs, ceiling fees):
   - Multi-tick Q64.64 CLMM (``quote_clmm_multi_tick``) crossing multiple initialized
     ticks with signed liquidity deltas, immutable base + dynamic/adaptive ``fee_ppm``,
     and optional Token-2022 epoch-aware ``TransferFeeConfig`` on input/output mints.
   - Meteora DLMM directional discrete bins (``quote_dlmm_directional_bins``) with
     strict directional traversal from ``active_id`` (ignoring opposite-side bins)
     and variable volatility fee strictly pinned to explicit ``clock_unix_ts``.
   - Exact integer CPMM / PumpSwap quoting (``quote_cpmm_exact``).
   - Real Kamino reserve flash-loan fee (``calculate_kamino_flash_fee_lamports``) via
     exact ``Decimal`` ``ROUND_CEILING`` with fail-closed rejection of disabled
     ``u64::MAX`` reserves, reserving ``0 bp`` strictly for verified MarginFi V2.
   - Non-negotiable Drift protocol blocklist across every pool, route, flash-loan,
     pre-screen, and beam-search entry point.
3. Bounded dynamic liquidity-aware beam search (``search_liquidity_aware_route``),
   exact rational fee-adjusted 2-4 hop cycle pre-screen
   (``fee_adjusted_cycle_prescreen``), cryptographic ``prefix_sha256`` causality
   proof (``prove_causality_prefix_sha256``), and deterministic viewer-safe snapshot
   export (``schema = "apex.solana_arb_engine.v2"``).
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_CEILING, localcontext
import hashlib
import json
import math
from typing import Any, Callable, Iterable, Literal, Mapping, Sequence

import numpy as np

SCHEMA_VERSION: str = "apex.solana_arb_engine.v2"
ENGINE_ID: str = "solana_atomic_arb"
ENGINE_VERSION: str = "2.0.0"
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False

PoolType = Literal["cpmm", "clmm_band"]
ExecutionMode = Literal["jito_bundle", "public_tx"]
BasisDirection = Literal["buy_sol_sell_hl", "sell_sol_buy_hl", "none"]
StreamEventKind = Literal["pool_update", "hl_l2", "sol_spot"]

BP_DENOM: float = 10_000.0
SECONDS_PER_YEAR: float = 365.0 * 24.0 * 3600.0
HL_MIN_ORDER_USD: float = 10.0  # docs/GROUND_TRUTH.md §1.1
USD_STABLECOINS: frozenset[str] = frozenset({"USDC", "USDT", "USD", "USDS"})
_GOLDEN_INV_PHI: float = (math.sqrt(5.0) - 1.0) / 2.0

# Non-negotiable Drift blocklist (hard-blocked across all pools, routes, flash loans & beam search)
DRIFT_PROGRAM_ID: str = "dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH"
BLOCKED_DRIFT_IDENTIFIERS: frozenset[str] = frozenset({
    "drift",
    "drift_v2",
    "driftv2",
    "drift-v2",
    "drift_protocol",
    "driftprotocol",
    DRIFT_PROGRAM_ID.lower(),
})


class DriftBlockedError(ValueError):
    """Raised whenever a blocked Drift protocol venue, pool, or program ID is supplied."""


def _tokenize_identifier(raw: str) -> tuple[str, ...]:
    tokens: list[str] = []
    buf: list[str] = []
    for ch in raw.lower():
        if ch.isalnum():
            buf.append(ch)
        else:
            if buf:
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
    tokens = _tokenize_identifier(norm)
    return any(tok in ("drift", "driftv2", "driftprotocol") for tok in tokens)


def assert_not_drift(*values: Any, context: str = "solana_atomic_arb") -> None:
    """Fail closed with ``DriftBlockedError`` if any supplied identifier references Drift."""
    for val in values:
        if is_drift_blocked(val):
            raise DriftBlockedError(
                f"Drift protocol is hard-blocked ({context}): rejected {val!r}"
            )


def _is_finite(val: float) -> bool:
    return (
        not isinstance(val, bool)
        and isinstance(val, (int, float, np.floating, np.integer))
        and math.isfinite(float(val))
    )


def _resolve_start_token_usd_price(
    start_token: str,
    start_token_usd_price: float | None,
) -> float:
    """Resolve USD price per 1 unit of ``start_token`` for unit-consistent accounting.

    Defaults to ``1.0`` ONLY for explicit USD stablecoins (``USDC``, ``USDT``, ``USD``,
    ``USDS``). Non-USD starting tokens (e.g., ``SOL``, ``ETH``, ``BONK``) require an
    explicit strictly positive finite ``start_token_usd_price``.
    """
    if start_token_usd_price is not None:
        if not _is_finite(start_token_usd_price) or float(start_token_usd_price) <= 0.0:
            raise ValueError(
                f"start_token_usd_price must be positive and finite, got {start_token_usd_price!r}"
            )
        return float(start_token_usd_price)
    if start_token.strip().upper() in USD_STABLECOINS:
        return 1.0
    raise ValueError(
        f"start_token {start_token!r} is not a USD stablecoin ({sorted(USD_STABLECOINS)}); "
        f"explicit positive start_token_usd_price is required for unit-consistent USD accounting"
    )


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
        assert_not_drift(self.pool_id, self.venue, context="SolanaPool")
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
    assert_not_drift(pool.pool_id, pool.venue, context="simulate_hop")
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

    # Validate strict token continuity, Drift blocklist, and reject repeated pool IDs (prevents stale-reserve reuse)
    seen_pool_ids: set[str] = set()
    cur = resolved_start
    for idx, (pool, zfo) in enumerate(steps):
        assert_not_drift(pool.pool_id, pool.venue, context=f"route_hop_{idx}")
        if pool.pool_id in seen_pool_ids:
            raise ValueError(
                f"repeated pool_id {pool.pool_id!r} at hop {idx}: cannot reuse a pool snapshot's initial reserves"
            )
        seen_pool_ids.add(pool.pool_id)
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
    start_token: str = ""
    start_token_usd_price: float = 1.0
    borrow_tokens: float = 0.0
    amount_out_tokens: float = 0.0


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
    start_token_usd_price: float | None = None,
    priority_fee_usd: float | None = None,
) -> AtomicArbResult:
    """Evaluate cyclic flash-funded arbitrage under Jito atomic bundle vs. public tx.

    Unit consistency: ``borrow_usd`` is converted into native starting-token units via
    ``borrow_tokens = borrow_usd / start_token_usd_price`` before simulating the route,
    and cyclic outputs are converted back to USD before deducting USD flash/base/tip fees.
    ``start_token_usd_price`` defaults to ``1.0`` ONLY for explicit USD stablecoins
    (``USDC``, ``USDT``, ``USD``, ``USDS``); non-USD start tokens (e.g. ``SOL``) require
    an explicit positive finite ``start_token_usd_price``.

    Exact-input CLMM feasibility: any route with ``exhausted_band=True`` (unfilled hop
    input beyond the modeled active-tick slice) is strictly rejected as non-executable.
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

    steps, resolved_start = _resolve_route_steps(route_pools, directions=directions, start_token=start_token)
    tok_usd_px = _resolve_start_token_usd_price(resolved_start, start_token_usd_price)
    borrow_tokens = borrow / tok_usd_px

    route = simulate_route(steps, borrow_tokens, start_token=resolved_start)
    amount_out_tokens = route.amount_out
    flash_fee = borrow * (float(flash_fee_bp) / BP_DENOM)

    if not route.is_cycle:
        return AtomicArbResult(
            mode=mode,
            borrow_usd=borrow,
            amount_out_usd=0.0,
            gross_profit_usd=0.0,
            flash_fee_usd=flash_fee,
            base_fee_usd=base_fee,
            surplus_pre_tip_usd=-(flash_fee + base_fee),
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
            start_token=resolved_start,
            start_token_usd_price=tok_usd_px,
            borrow_tokens=borrow_tokens,
            amount_out_tokens=amount_out_tokens,
        )

    amount_out_usd = amount_out_tokens * tok_usd_px
    gross_profit = (amount_out_tokens - borrow_tokens) * tok_usd_px
    surplus = gross_profit - flash_fee - base_fee

    if route.exhausted_band:
        return AtomicArbResult(
            mode=mode,
            borrow_usd=borrow,
            amount_out_usd=amount_out_usd,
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
            exhausted_band=True,
            accepted=False,
            reject_reason="exhausted_clmm_band",
            route=route,
            start_token=resolved_start,
            start_token_usd_price=tok_usd_px,
            borrow_tokens=borrow_tokens,
            amount_out_tokens=amount_out_tokens,
        )

    if surplus <= 0.0:
        return AtomicArbResult(
            mode=mode,
            borrow_usd=borrow,
            amount_out_usd=amount_out_usd,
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
            exhausted_band=False,
            accepted=False,
            reject_reason="non_positive_surplus",
            route=route,
            start_token=resolved_start,
            start_token_usd_price=tok_usd_px,
            borrow_tokens=borrow_tokens,
            amount_out_tokens=amount_out_tokens,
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
        amount_out_usd=amount_out_usd,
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
        exhausted_band=False,
        accepted=accepted,
        reject_reason=reason,
        route=route,
        start_token=resolved_start,
        start_token_usd_price=tok_usd_px,
        borrow_tokens=borrow_tokens,
        amount_out_tokens=amount_out_tokens,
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
    """Exact gross input (in hop-0 input token units) saturating hop-0 active CLMM band."""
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


def _max_non_exhausted_borrow_usd(
    steps: list[tuple[SolanaPool, bool]],
    resolved_start: str,
    tok_usd_px: float,
    lo_bound: float,
    hi_bound: float,
) -> float | None:
    """Largest borrow_usd in [lo_bound, hi_bound] with zero exhausted CLMM hops, or None."""
    if simulate_route(steps, lo_bound / tok_usd_px, start_token=resolved_start).exhausted_band:
        return None
    if not simulate_route(steps, hi_bound / tok_usd_px, start_token=resolved_start).exhausted_band:
        return hi_bound
    lo = lo_bound
    hi = hi_bound
    for _ in range(60):
        mid = 0.5 * (lo + hi)
        if simulate_route(steps, mid / tok_usd_px, start_token=resolved_start).exhausted_band:
            hi = mid
        else:
            lo = mid
    return lo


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
    start_token_usd_price: float | None = None,
    priority_fee_usd: float | None = None,
    grid_points: int = 64,
    refine_iters: int = 60,
) -> BundleSizeOptimizationResult:
    """Deterministically maximize net expected USD profit across non-exhausted borrow sizes.

    Restricts optimization strictly to the exact non-exhausted CLMM active-band feasible
    region ``[min_borrow_usd, b_max_feasible]``, uses a log-spaced bracket scan followed by
    derivative-free golden-section refinement on the globally unimodal cyclic pre-tip
    surplus curve ``S(B)``, and verifies the exact expected-profit evaluation at the optimum.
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
    tok_usd_px = _resolve_start_token_usd_price(resolved_start, start_token_usd_price)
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
            start_token_usd_price=tok_usd_px,
            priority_fee_usd=priority_fee_usd,
        )

    feasible_hi = _max_non_exhausted_borrow_usd(steps, resolved_start, tok_usd_px, lo_bound, hi_bound)
    if feasible_hi is None:
        res = _eval(lo_bound)
        return BundleSizeOptimizationResult(
            optimal_borrow_usd=0.0,
            expected_profit_usd=0.0,
            accepted=False,
            evaluation=res,
            evaluated_points=eval_count,
        )

    if lo_bound == feasible_hi:
        res = _eval(lo_bound)
        return BundleSizeOptimizationResult(
            optimal_borrow_usd=lo_bound if res.accepted else 0.0,
            expected_profit_usd=res.expected_profit_usd if res.accepted else 0.0,
            accepted=res.accepted,
            evaluation=res,
            evaluated_points=eval_count,
        )

    grid_list = list(np.geomspace(lo_bound, feasible_hi, int(grid_points)))
    hop0_cap_tokens = _hop0_clmm_cap_input(steps[0][0], steps[0][1])
    hop0_cap_usd = (hop0_cap_tokens * tok_usd_px) if hop0_cap_tokens is not None else None
    if hop0_cap_usd is not None:
        for cand in (hop0_cap_usd * (1.0 - 1e-9), hop0_cap_usd):
            if lo_bound <= cand <= feasible_hi:
                grid_list.append(cand)
    grid_list.append(feasible_hi)
    grid = np.unique(np.asarray(grid_list, dtype=float))

    def _surplus_score(r: AtomicArbResult) -> float:
        return -math.inf if (r.exhausted_band or not r.route.is_cycle) else r.surplus_pre_tip_usd

    grid_evals = [_eval(float(b)) for b in grid]
    surpluses = np.asarray([_surplus_score(e) for e in grid_evals], dtype=float)
    best_idx = int(np.argmax(surpluses))

    a = float(grid[max(0, best_idx - 1)])
    b_hi = float(grid[min(len(grid) - 1, best_idx + 1)])

    best_eval = grid_evals[best_idx]
    if best_eval.route.is_cycle and not best_eval.exhausted_band and int(refine_iters) > 0 and b_hi > a:
        c = b_hi - _GOLDEN_INV_PHI * (b_hi - a)
        d = a + _GOLDEN_INV_PHI * (b_hi - a)
        ec = _eval(c)
        ed = _eval(d)
        for _ in range(int(refine_iters)):
            if _surplus_score(ec) >= _surplus_score(ed):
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

        candidates = [best_eval, ec, ed, _eval(0.5 * (a + b_hi)), _eval(feasible_hi)]
        if hop0_cap_usd is not None:
            for cand in (hop0_cap_usd * (1.0 - 1e-9), hop0_cap_usd):
                if a <= cand <= b_hi:
                    candidates.append(_eval(cand))
        best_eval = max(
            candidates,
            key=lambda r: (
                not r.exhausted_band,
                r.accepted,
                r.expected_profit_usd,
                _surplus_score(r),
            ),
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
    timestamp_ms: int | None = None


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
    hl_notional_usd: float = 0.0
    hl_fee_usd: float = 0.0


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
    now_ms: int | None = None,
    sol_event_ms: int | None = None,
    hl_event_ms: int | None = None,
    max_age_ms: int | None = None,
    max_skew_ms: int = 0,
) -> SolanaHLBasisResult:
    """Evaluate cross-venue Solana DEX spot vs. Hyperliquid perp basis dislocation.

    Strictly walks the Hyperliquid L2 book (never fills at mid), charges Hyperliquid
    taker fees on the actual walked Hyperliquid leg notional, enforces Hyperliquid's
    $10 minimum order notional on the walked Hyperliquid leg notional, applies
    volatility-scaled settlement/bridge delay-drift penalty, and (when ``now_ms`` is
    supplied) rejects missing, future-skewed, or stale source timestamps.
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
    if max_age_ms is not None and (not _is_finite(max_age_ms) or int(max_age_ms) < 0):
        raise ValueError(f"max_age_ms must be non-negative and finite, got {max_age_ms!r}")
    if not _is_finite(max_skew_ms) or int(max_skew_ms) < 0:
        raise ValueError(f"max_skew_ms must be non-negative and finite, got {max_skew_ms!r}")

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
            hl_notional_usd=0.0,
            hl_fee_usd=0.0,
        )

    if now_ms is not None:
        if not _is_finite(now_ms):
            return _reject("missing_timestamp")
        book_ts = (
            hl_perp_l2.timestamp_ms
            if isinstance(hl_perp_l2, L2Book)
            else (hl_perp_l2.get("timestamp_ms") if isinstance(hl_perp_l2, Mapping) else None)
        )
        eff_hl_ts = hl_event_ms if hl_event_ms is not None else book_ts
        if (
            sol_event_ms is None
            or eff_hl_ts is None
            or not _is_finite(sol_event_ms)
            or not _is_finite(eff_hl_ts)
        ):
            return _reject("missing_timestamp")
        now_i = int(now_ms)
        sol_i = int(sol_event_ms)
        hl_i = int(eff_hl_ts)
        skew_i = int(max_skew_ms)
        if sol_i > now_i + skew_i or hl_i > now_i + skew_i:
            return _reject("future_timestamp")
        if max_age_ms is not None:
            age_limit = int(max_age_ms)
            if (now_i - sol_i) > age_limit or (now_i - hl_i) > age_limit:
                return _reject("stale_quote")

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
    min_ord = float(min_order_usd)

    # Direction 1: buy Solana DEX spot, sell exact base quantity into HL L2 bids
    sol_buy_px = sol_px * (1.0 + sol_imp / BP_DENOM)
    qty_buy_sol = sz_usd / sol_buy_px
    walk_bid = walk_l2_by_base(bids, qty_buy_sol)
    if walk_bid.filled:
        hl_notional = walk_bid.filled_usd
        hl_fee_usd = hl_notional * (hl_fee / BP_DENOM)
        sol_fee_usd = sz_usd * (sol_fee / BP_DENOM)
        drift_usd = sz_usd * (drift_bp / BP_DENOM)
        gross_bp = BP_DENOM * (walk_bid.vwap_px / sol_buy_px - 1.0)
        hl_slip_bp = BP_DENOM * (hl_mid - walk_bid.vwap_px) / hl_mid
        hl_depth_bp = BP_DENOM * (best_bid - walk_bid.vwap_px) / best_bid
        net_usd = (hl_notional - sz_usd) - hl_fee_usd - sol_fee_usd - drift_usd - float(bridge_fee_usd)
        net_bp = BP_DENOM * (net_usd / sz_usd)
        below_min = hl_notional < (min_ord - 1e-12)
        executable = not below_min
        ok = executable and (net_bp > 0.0)
        reason = "below_hl_min_order" if below_min else (None if ok else "non_positive_net_edge")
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
                executable=executable,
                accepted=ok,
                reject_reason=reason,
                hl_notional_usd=hl_notional,
                hl_fee_usd=hl_fee_usd,
            )
        )

    # Direction 2: buy exact notional on HL L2 asks, sell acquired base quantity on Solana DEX
    sol_sell_px = sol_px * (1.0 - sol_imp / BP_DENOM)
    walk_ask = walk_l2_by_notional(asks, sz_usd)
    if walk_ask.filled:
        hl_notional = walk_ask.filled_usd
        sol_proceeds_usd = walk_ask.filled_qty * sol_sell_px
        hl_fee_usd = hl_notional * (hl_fee / BP_DENOM)
        sol_fee_usd = sol_proceeds_usd * (sol_fee / BP_DENOM)
        drift_usd = sz_usd * (drift_bp / BP_DENOM)
        gross_bp = BP_DENOM * (sol_sell_px / walk_ask.vwap_px - 1.0)
        hl_slip_bp = BP_DENOM * (walk_ask.vwap_px - hl_mid) / hl_mid
        hl_depth_bp = BP_DENOM * (walk_ask.vwap_px - best_ask) / best_ask
        net_usd = (sol_proceeds_usd - hl_notional) - hl_fee_usd - sol_fee_usd - drift_usd - float(bridge_fee_usd)
        net_bp = BP_DENOM * (net_usd / sz_usd)
        below_min = hl_notional < (min_ord - 1e-12)
        executable = not below_min
        ok = executable and (net_bp > 0.0)
        reason = "below_hl_min_order" if below_min else (None if ok else "non_positive_net_edge")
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
                executable=executable,
                accepted=ok,
                reject_reason=reason,
                hl_notional_usd=hl_notional,
                hl_fee_usd=hl_fee_usd,
            )
        )

    if not candidates:
        return _reject("insufficient_hl_depth", hl_mid=hl_mid, raw_basis=raw_basis_bp)

    return max(candidates, key=lambda c: (c.accepted, c.net_edge_bp))


@dataclass(frozen=True)
class SolanaStreamEvent:
    """Single chronological market-state event for causal stream scanning.

    Clock domains are kept separate per ``docs/GROUND_TRUTH.md`` §0.2:
      - ``recv_ms``: local receipt time (strictly non-decreasing causal clock).
      - ``event_ms``: venue or slot production timestamp.
    """

    recv_ms: int | None
    event_ms: int | None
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


def _is_stale(
    now_ms: int | None,
    snap_recv_ms: int | None,
    snap_event_ms: int | None,
    max_age_ms: int,
    max_skew_ms: int = 0,
) -> bool:
    """Return True if timestamps are missing, older than ``max_age_ms``, or future-skewed."""
    if (
        now_ms is None
        or snap_recv_ms is None
        or snap_event_ms is None
        or not _is_finite(now_ms)
        or not _is_finite(snap_recv_ms)
        or not _is_finite(snap_event_ms)
    ):
        return True
    now_i = int(now_ms)
    recv_i = int(snap_recv_ms)
    event_i = int(snap_event_ms)
    age_lim = int(max_age_ms)
    skew_lim = int(max_skew_ms)
    recv_age = now_i - recv_i
    event_age = now_i - event_i
    return (
        recv_age > age_lim
        or event_age > age_lim
        or recv_age < -skew_lim
        or event_age < -skew_lim
    )


def scan_solana_stream(
    events: Iterable[SolanaStreamEvent],
    *,
    routes: Sequence[Sequence[str]] | None = None,
    quote_token: str = "USDC",
    token_usd_prices: Mapping[str, float] | None = None,
    max_age_ms: int = 2_000,
    max_skew_ms: int = 0,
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
    """Strictly chronological, single-pass causal scanner with staleness & skew guards.

    Processes ``events`` in order of ``recv_ms`` without ever inspecting future events.
    Missing timestamps and future-dated timestamps (``event_ms > recv_ms + max_skew_ms``)
    are strictly rejected BEFORE caching so poisoned timestamps can never enter state.
    Delayed packets with an older ``event_ms`` than the cached snapshot for the same
    ``pool_id`` or ``coin`` are ignored rather than rolling state backward. Any route
    with an unpriced non-USD start token is rejected cleanly rather than assuming $1/token.
    """
    if not _is_finite(max_age_ms) or int(max_age_ms) < 0:
        raise ValueError(f"max_age_ms must be non-negative, got {max_age_ms!r}")
    if not _is_finite(max_skew_ms) or int(max_skew_ms) < 0:
        raise ValueError(f"max_skew_ms must be non-negative, got {max_skew_ms!r}")
    if max_slot_lag is not None and (not _is_finite(max_slot_lag) or int(max_slot_lag) < 0):
        raise ValueError(f"max_slot_lag must be non-negative, got {max_slot_lag!r}")

    normalized_prices: dict[str, float] = {}
    if token_usd_prices is not None:
        for tok, px in token_usd_prices.items():
            if not _is_finite(px) or float(px) <= 0.0:
                raise ValueError(f"token_usd_prices[{tok!r}] must be positive and finite, got {px!r}")
            normalized_prices[str(tok).strip().upper()] = float(px)

    explicit_routes: list[tuple[str, ...]] | None = None
    if routes is not None:
        explicit_routes = []
        for r in routes:
            rt_tuple = tuple(r)
            for pid in rt_tuple:
                assert_not_drift(pid, context="scan_solana_stream_route")
            if len(set(rt_tuple)) != len(rt_tuple):
                raise ValueError(f"route {rt_tuple!r} contains repeated pool_id")
            explicit_routes.append(rt_tuple)

    latest_pools: dict[str, _StampedPool] = {}
    latest_hl_l2: dict[str, _StampedL2] = {}
    latest_sol_spot: dict[str, _StampedSpot] = {}

    decisions: list[StreamDecision] = []
    stale_rejections = 0
    last_recv_ms: int | None = None
    total_events = 0
    age_lim = int(max_age_ms)
    skew_lim = int(max_skew_ms)

    def _target_for_event(ev: SolanaStreamEvent) -> tuple[Literal["atomic_arb", "basis_arb"], str]:
        if ev.kind == "pool_update":
            return "atomic_arb", (ev.pool.pool_id if ev.pool is not None else "unknown_pool")
        return "basis_arb", (ev.coin or "unknown_coin")

    for idx, ev in enumerate(events):
        total_events += 1
        if (
            ev.recv_ms is None
            or ev.event_ms is None
            or not _is_finite(ev.recv_ms)
            or not _is_finite(ev.event_ms)
        ):
            stale_rejections += 1
            d_kind, d_target = _target_for_event(ev)
            decisions.append(
                StreamDecision(
                    event_idx=idx,
                    recv_ms=int(ev.recv_ms) if (ev.recv_ms is not None and _is_finite(ev.recv_ms)) else (last_recv_ms or 0),
                    event_ms=int(ev.event_ms) if (ev.event_ms is not None and _is_finite(ev.event_ms)) else -1,
                    kind=d_kind,
                    target_id=d_target,
                    accepted=False,
                    expected_profit_usd=0.0,
                    reject_reason="missing_timestamp",
                )
            )
            continue

        now_ms = int(ev.recv_ms)
        ev_ms = int(ev.event_ms)

        if last_recv_ms is not None and now_ms < last_recv_ms:
            if strict_order:
                raise ValueError(
                    f"non-chronological stream at index {idx}: recv_ms {now_ms} < previous {last_recv_ms}"
                )
            continue
        last_recv_ms = now_ms

        # Reject future-dated / negative-age event timestamps BEFORE caching
        if ev_ms > now_ms + skew_lim:
            stale_rejections += 1
            d_kind, d_target = _target_for_event(ev)
            decisions.append(
                StreamDecision(
                    event_idx=idx,
                    recv_ms=now_ms,
                    event_ms=ev_ms,
                    kind=d_kind,
                    target_id=d_target,
                    accepted=False,
                    expected_profit_usd=0.0,
                    reject_reason="future_timestamp",
                )
            )
            continue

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
                stale = any(_is_stale(now_ms, st.recv_ms, st.event_ms, age_lim, skew_lim) for st in stamps)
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
                tok_key = start_tok.strip().upper()
                start_tok_px = normalized_prices.get(tok_key)
                if start_tok_px is None and tok_key not in USD_STABLECOINS:
                    decisions.append(
                        StreamDecision(
                            event_idx=idx,
                            recv_ms=now_ms,
                            event_ms=ev_ms,
                            kind="atomic_arb",
                            target_id=target_id,
                            accepted=False,
                            expected_profit_usd=0.0,
                            reject_reason="unpriced_start_token",
                        )
                    )
                    continue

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
                    start_token_usd_price=start_tok_px,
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

            if _is_stale(now_ms, st_l2.recv_ms, st_l2.event_ms, age_lim, skew_lim) or _is_stale(
                now_ms, st_spot.recv_ms, st_spot.event_ms, age_lim, skew_lim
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



# ===========================================================================
# v2 Institutional Exact Integer / Decimal Multi-Protocol Solana Arb Engine
# ===========================================================================
#
# Zero float drift, floor outputs, ceiling fees, explicit clock pinning
# (never wall-clock), non-negotiable Drift blocklist, Token-2022 epoch-aware
# transfer fees, Kamino Decimal ROUND_CEILING flash fees, bounded beam search,
# cryptographic prefix_sha256 causality proof, and viewer-safe snapshot export.

Q64: int = 1 << 64
U64_MAX: int = (1 << 64) - 1
BPS_DENOM_INT: int = 10_000
FEE_RATE_DENOM_PPM: int = 1_000_000

MIN_CLMM_TICK: int = -443_636
MAX_CLMM_TICK: int = 443_636

# Exact Q128.128 powers floor(2^128 / 1.0001^(2^k / 2)) for k in 0..18
_TICK_Q128_FACTORS: tuple[int, ...] = (
    0xFFFCB933BD6FAD37AA2D162D1A594001,
    0xFFF97272373D413259A46990580E2139,
    0xFFF2E50F5F656932EF12357CF3C7FDCB,
    0xFFE5CACA7E10E4E61C3624EAA0941CCF,
    0xFFCB9843D60F6159C9DB58835C926643,
    0xFF973B41FA98C081472E6896DFB254BF,
    0xFF2EA16466C96A3843EC78B326B52860,
    0xFE5DEE046A99A2A811C461F1969C3052,
    0xFCBE86C7900A88AEDCFFC83B479AA3A3,
    0xF987A7253AC413176F2B074CF7815E53,
    0xF3392B0822B70005940C7A398E4B70F2,
    0xE7159475A2C29B7443B29C7FA6E889D8,
    0xD097F3BDFD2022B8845AD8F792AA5825,
    0xA9F746462D870FDF8A65DC1F90E061E4,
    0x70D869A156D2A1B890BB3DF62BAF32F6,
    0x31BE135F97D08FD981231505542FCFA5,
    0x09AA508B5B7A84E1C677DE54F3E99BC8,
    0x005D6AF8DEDB81196699C329225EE604,
    0x00002216E584F5FA1EA926041BEDFE97,
)

# Meteora DLMM exact on-chain fee constants
DLMM_FEE_PRECISION: int = 1_000_000_000          # 10^9
DLMM_MAX_FEE_RATE: int = 100_000_000             # 10% (10^8 / 10^9)
DLMM_VARIABLE_FEE_SCALE: int = 100_000_000_000   # 10^11
DLMM_MAX_BIN_STEP: int = 10_000
DLMM_MIN_BIN_ID: int = -443_636
DLMM_MAX_BIN_ID: int = 443_636

# Kamino Klend & MarginFi V2 flash-loan protocol constants
KAMINO_FLASH_LOAN_DISABLED_SF: int = U64_MAX     # (1 << 64) - 1 sentinel = disabled
KAMINO_SF_SCALE: int = 1 << 60                   # Kamino Q60 scaled fraction
KAMINO_KLEND_PROGRAM_ID: str = "KLend2g3cP87fffoy8q1mQqGKjrxjC8boSyAYavgmjD"
MARGINFI_V2_PROGRAM_ID: str = "MFv2hWf31Z9kbCa1snEPYctwafyhdvnV7FZnsebVacA"
FLASH_LOAN_ZERO_BP_PROVIDERS: frozenset[str] = frozenset({"marginfi_v2"})

_EXACT_DEC_PREC: int = 96
_SENSITIVE_KEY_MARKERS: tuple[str, ...] = (
    "priv",
    "secret",
    "seed",
    "pass",
    "cookie",
    "auth",
    "api_key",
    "apikey",
    "bearer",
    "pem",
    "cred",
    "dsn",
    "endpoint",
)


def _require_int(
    value: Any,
    name: str,
    *,
    min_value: int | None = None,
    max_value: int | None = None,
) -> int:
    """Strictly require a plain/numpy integer (never bool, np.bool_, float, or str)."""
    if isinstance(value, (bool, np.bool_)):
        raise TypeError(f"{name} must be an integer, not bool: {value!r}")
    if not isinstance(value, (int, np.integer)):
        raise TypeError(f"{name} must be an exact integer, got {type(value).__name__}: {value!r}")
    out = int(value)
    if min_value is not None and out < min_value:
        raise ValueError(f"{name} must be >= {min_value}, got {out}")
    if max_value is not None and out > max_value:
        raise ValueError(f"{name} must be <= {max_value}, got {out}")
    return out


def _require_decimal(
    value: Any,
    name: str,
    *,
    allow_float: bool = False,
    min_value: Decimal | None = None,
    strictly_positive: bool = False,
) -> Decimal:
    """Strictly parse a finite Decimal (refuses bool, NaN, Inf, and float by default)."""
    if isinstance(value, (bool, np.bool_)):
        raise TypeError(f"{name} must be a Decimal/int, not bool: {value!r}")
    if isinstance(value, Decimal):
        dec = value
    elif isinstance(value, (int, np.integer)):
        dec = Decimal(int(value))
    elif isinstance(value, str):
        try:
            dec = Decimal(value.strip())
        except InvalidOperation as exc:
            raise ValueError(f"{name} is not a valid Decimal string: {value!r}") from exc
    elif allow_float and isinstance(value, (float, np.floating)):
        fval = float(value)
        if not math.isfinite(fval):
            raise ValueError(f"{name} must be finite, got {value!r}")
        dec = Decimal(str(fval))
    else:
        raise TypeError(
            f"{name} must be an exact Decimal, int, or decimal string (no float drift), "
            f"got {type(value).__name__}"
        )
    if not dec.is_finite():
        raise ValueError(f"{name} must be finite, got {dec!r}")
    if strictly_positive and dec <= Decimal(0):
        raise ValueError(f"{name} must be strictly positive, got {dec!r}")
    if min_value is not None and dec < min_value:
        raise ValueError(f"{name} must be >= {min_value}, got {dec!r}")
    return dec


def _ceil_div(numerator: int, denominator: int) -> int:
    """Exact integer ceiling division for non-negative numerator and positive denominator."""
    if denominator <= 0:
        raise ValueError(f"denominator must be positive, got {denominator}")
    if numerator < 0:
        raise ValueError(f"numerator must be non-negative, got {numerator}")
    if numerator == 0:
        return 0
    return (numerator + denominator - 1) // denominator


def tick_to_sqrt_price_x64(tick: int) -> int:
    """Exact Q64.64 sqrt(1.0001^tick) * 2^64 matching Orca Whirlpool / Raydium CLMM."""
    t = _require_int(tick, "tick", min_value=MIN_CLMM_TICK, max_value=MAX_CLMM_TICK)
    abs_tick = -t if t < 0 else t
    ratio = _TICK_Q128_FACTORS[0] if (abs_tick & 1) else (1 << 128)
    for bit in range(1, 19):
        if abs_tick & (1 << bit):
            ratio = (ratio * _TICK_Q128_FACTORS[bit]) >> 128
    if t > 0:
        ratio = ((1 << 256) - 1) // ratio
        return (ratio >> 64) + (1 if (ratio & U64_MAX) else 0)
    return ratio >> 64


MIN_SQRT_PRICE_X64: int = tick_to_sqrt_price_x64(MIN_CLMM_TICK)
MAX_SQRT_PRICE_X64: int = tick_to_sqrt_price_x64(MAX_CLMM_TICK)


def bin_id_to_price_x64(bin_id: int, bin_step: int) -> int:
    """Exact Q64.64 Meteora DLMM bin price floor((1 + bin_step/10000)^bin_id * 2^64)."""
    bid = _require_int(bin_id, "bin_id", min_value=DLMM_MIN_BIN_ID, max_value=DLMM_MAX_BIN_ID)
    step = _require_int(bin_step, "bin_step", min_value=1, max_value=DLMM_MAX_BIN_STEP)
    if bid == 0:
        return Q64
    with localcontext() as ctx:
        ctx.prec = _EXACT_DEC_PREC
        base = Decimal(BPS_DENOM_INT + step) / Decimal(BPS_DENOM_INT)
        price_dec = (base ** bid) * Decimal(Q64)
        if not price_dec.is_finite() or price_dec < Decimal(1):
            raise ValueError(f"bin price underflow/invalid for bin_id={bid}, bin_step={step}")
        px = int(price_dec)
    if px < 1 or px > (1 << 192):
        raise ValueError(f"bin price_x64 out of safe Q64 bounds for bin_id={bid}, bin_step={step}")
    return px


# ---------------------------------------------------------------------------
# Token-2022 Epoch-Aware TransferFeeConfig
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TransferFee:
    """Single SPL Token-2022 epoch transfer fee schedule."""

    epoch: int
    maximum_fee: int
    transfer_fee_basis_points: int

    def __post_init__(self) -> None:
        _require_int(self.epoch, "epoch", min_value=0)
        _require_int(self.maximum_fee, "maximum_fee", min_value=0)
        _require_int(
            self.transfer_fee_basis_points,
            "transfer_fee_basis_points",
            min_value=0,
            max_value=BPS_DENOM_INT,
        )


@dataclass(frozen=True)
class TransferFeeConfig:
    """Epoch-aware SPL Token-2022 TransferFeeConfig extension."""

    older_transfer_fee: TransferFee
    newer_transfer_fee: TransferFee

    def __post_init__(self) -> None:
        if not isinstance(self.older_transfer_fee, TransferFee):
            raise TypeError("older_transfer_fee must be a TransferFee")
        if not isinstance(self.newer_transfer_fee, TransferFee):
            raise TypeError("newer_transfer_fee must be a TransferFee")
        if self.newer_transfer_fee.epoch < self.older_transfer_fee.epoch:
            raise ValueError("newer_transfer_fee.epoch must be >= older_transfer_fee.epoch")

    @classmethod
    def simple(
        cls,
        transfer_fee_basis_points: int,
        maximum_fee: int,
        *,
        epoch: int = 0,
    ) -> "TransferFeeConfig":
        """Convenience constructor when older and newer epoch schedules match."""
        fee = TransferFee(
            epoch=_require_int(epoch, "epoch", min_value=0),
            maximum_fee=_require_int(maximum_fee, "maximum_fee", min_value=0),
            transfer_fee_basis_points=_require_int(
                transfer_fee_basis_points,
                "transfer_fee_basis_points",
                min_value=0,
                max_value=BPS_DENOM_INT,
            ),
        )
        return cls(older_transfer_fee=fee, newer_transfer_fee=fee)

    def active_fee(self, current_epoch: int) -> TransferFee:
        """Select active SPL Token-2022 fee schedule for ``current_epoch``."""
        ep = _require_int(current_epoch, "current_epoch", min_value=0)
        if ep >= self.newer_transfer_fee.epoch:
            return self.newer_transfer_fee
        return self.older_transfer_fee


def calculate_token2022_transfer_fee(
    pre_fee_amount: int,
    config: TransferFeeConfig | None,
    current_epoch: int | None,
) -> tuple[int, int]:
    """Return ``(post_fee_amount, fee_amount)`` with exact SPL Token-2022 ceiling fee.

    Fails closed if ``config`` is provided without an explicit non-negative
    ``current_epoch``.
    """
    amt = _require_int(pre_fee_amount, "pre_fee_amount", min_value=0)
    if config is None:
        return amt, 0
    if not isinstance(config, TransferFeeConfig):
        raise TypeError("config must be a TransferFeeConfig or None")
    if current_epoch is None:
        raise ValueError("current_epoch is required when Token-2022 TransferFeeConfig is active")
    active = config.active_fee(current_epoch)
    bps = active.transfer_fee_basis_points
    if amt == 0 or bps == 0:
        return amt, 0
    if bps == BPS_DENOM_INT:
        fee = min(amt, active.maximum_fee)
    else:
        raw_fee = _ceil_div(amt * bps, BPS_DENOM_INT)
        fee = min(raw_fee, active.maximum_fee)
    return amt - fee, fee


# ---------------------------------------------------------------------------
# 1. Exact Multi-Tick Q64.64 CLMM Quoting (quote_clmm_multi_tick)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ClmmTick:
    """Initialized CLMM tick with signed ``liquidity_net`` delta."""

    tick_index: int
    liquidity_net: int
    sqrt_price_x64: int | None = None

    def __post_init__(self) -> None:
        t = _require_int(self.tick_index, "tick_index", min_value=MIN_CLMM_TICK, max_value=MAX_CLMM_TICK)
        _require_int(self.liquidity_net, "liquidity_net")
        if self.sqrt_price_x64 is not None:
            _require_int(
                self.sqrt_price_x64,
                "sqrt_price_x64",
                min_value=MIN_SQRT_PRICE_X64,
                max_value=MAX_SQRT_PRICE_X64,
            )
        else:
            object.__setattr__(self, "sqrt_price_x64", tick_to_sqrt_price_x64(t))

    @property
    def resolved_sqrt_price_x64(self) -> int:
        assert self.sqrt_price_x64 is not None
        return self.sqrt_price_x64


@dataclass(frozen=True)
class AdaptiveFeeConfig:
    """Immutable Orca/Raydium dynamic volatility surcharge configuration (explicit clock)."""

    filter_period: int
    decay_period: int
    reduction_factor: int
    adaptive_fee_control_factor: int
    max_volatility_accumulator: int
    tick_group_size: int
    volatility_accumulator: int = 0
    volatility_reference: int = 0
    tick_group_index_reference: int = 0
    last_reference_update_ts: int = 0
    max_total_fee_ppm: int = 100_000  # 10% cap

    def __post_init__(self) -> None:
        fp = _require_int(self.filter_period, "filter_period", min_value=0)
        _require_int(self.decay_period, "decay_period", min_value=fp)
        _require_int(self.reduction_factor, "reduction_factor", min_value=0, max_value=BPS_DENOM_INT)
        _require_int(self.adaptive_fee_control_factor, "adaptive_fee_control_factor", min_value=0)
        _require_int(self.max_volatility_accumulator, "max_volatility_accumulator", min_value=0)
        _require_int(self.tick_group_size, "tick_group_size", min_value=1)
        _require_int(self.volatility_accumulator, "volatility_accumulator", min_value=0)
        _require_int(self.volatility_reference, "volatility_reference", min_value=0)
        _require_int(self.tick_group_index_reference, "tick_group_index_reference")
        _require_int(self.last_reference_update_ts, "last_reference_update_ts", min_value=0)
        _require_int(self.max_total_fee_ppm, "max_total_fee_ppm", min_value=1, max_value=FEE_RATE_DENOM_PPM - 1)


@dataclass(frozen=True)
class ClmmPoolState:
    """Immutable Q64.64 multi-tick CLMM pool snapshot (Raydium CLMM / Orca Whirlpool)."""

    pool_id: str
    venue: str
    token0: str
    token1: str
    sqrt_price_x64: int
    liquidity: int
    tick_current: int
    fee_ppm: int
    ticks: tuple[ClmmTick, ...] = ()
    dynamic_fee_ppm: int = 0
    adaptive_fee: AdaptiveFeeConfig | None = None
    program_id: str = ""
    transfer_fee_0: TransferFeeConfig | None = None
    transfer_fee_1: TransferFeeConfig | None = None

    def __post_init__(self) -> None:
        if not self.pool_id or not self.venue:
            raise ValueError("pool_id and venue must be non-empty")
        assert_not_drift(self.pool_id, self.venue, self.program_id, context="ClmmPoolState")
        if not self.token0 or not self.token1 or self.token0 == self.token1:
            raise ValueError("token0 and token1 must be distinct non-empty symbols")
        _require_int(
            self.sqrt_price_x64,
            "sqrt_price_x64",
            min_value=MIN_SQRT_PRICE_X64,
            max_value=MAX_SQRT_PRICE_X64,
        )
        _require_int(self.liquidity, "liquidity", min_value=0)
        _require_int(self.tick_current, "tick_current", min_value=MIN_CLMM_TICK, max_value=MAX_CLMM_TICK)
        base_f = _require_int(self.fee_ppm, "fee_ppm", min_value=0, max_value=FEE_RATE_DENOM_PPM - 1)
        dyn_f = _require_int(self.dynamic_fee_ppm, "dynamic_fee_ppm", min_value=0, max_value=FEE_RATE_DENOM_PPM - 1)
        if base_f + dyn_f >= FEE_RATE_DENOM_PPM:
            raise ValueError(f"fee_ppm + dynamic_fee_ppm must be < {FEE_RATE_DENOM_PPM}, got {base_f + dyn_f}")
        normalized_ticks = tuple(self.ticks)
        seen_idx: set[int] = set()
        for tk in normalized_ticks:
            if not isinstance(tk, ClmmTick):
                raise TypeError("ticks must contain ClmmTick instances")
            if tk.tick_index in seen_idx:
                raise ValueError(f"duplicate ClmmTick tick_index={tk.tick_index}")
            seen_idx.add(tk.tick_index)
        sorted_ticks = tuple(sorted(normalized_ticks, key=lambda x: x.tick_index))
        for prev_tk, cur_tk in zip(sorted_ticks, sorted_ticks[1:]):
            if cur_tk.resolved_sqrt_price_x64 <= prev_tk.resolved_sqrt_price_x64:
                raise ValueError(
                    f"CLMM ticks must have strictly increasing sqrt_price_x64: "
                    f"tick {prev_tk.tick_index} ({prev_tk.resolved_sqrt_price_x64}) >= "
                    f"tick {cur_tk.tick_index} ({cur_tk.resolved_sqrt_price_x64})"
                )
        object.__setattr__(self, "ticks", sorted_ticks)


@dataclass(frozen=True)
class ClmmQuoteResult:
    """Exact integer output of a multi-tick Q64.64 CLMM swap quote."""

    pool_id: str
    venue: str
    token_in: str
    token_out: str
    zero_for_one: bool
    amount_in: int
    amount_in_after_transfer_fee: int
    amount_in_used: int
    amount_in_unfilled: int
    gross_amount_out: int
    amount_out: int
    fee_paid_in: int
    input_transfer_fee: int
    output_transfer_fee: int
    base_fee_ppm: int
    dynamic_fee_ppm: int
    effective_fee_ppm: int
    start_sqrt_price_x64: int
    end_sqrt_price_x64: int
    start_liquidity: int
    end_liquidity: int
    ticks_crossed: int
    crossed_tick_indices: tuple[int, ...]
    exhausted_liquidity: bool


def _clmm_amount0_delta(sqrt_a: int, sqrt_b: int, liquidity: int, round_up: bool) -> int:
    """Exact token0 delta between sqrt prices ``sqrt_a <= sqrt_b`` in Q64.64."""
    if sqrt_a > sqrt_b:
        sqrt_a, sqrt_b = sqrt_b, sqrt_a
    if liquidity == 0 or sqrt_a == sqrt_b:
        return 0
    num = (liquidity << 64) * (sqrt_b - sqrt_a)
    den = sqrt_a * sqrt_b
    return _ceil_div(num, den) if round_up else (num // den)


def _clmm_amount1_delta(sqrt_a: int, sqrt_b: int, liquidity: int, round_up: bool) -> int:
    """Exact token1 delta between sqrt prices ``sqrt_a <= sqrt_b`` in Q64.64."""
    if sqrt_a > sqrt_b:
        sqrt_a, sqrt_b = sqrt_b, sqrt_a
    if liquidity == 0 or sqrt_a == sqrt_b:
        return 0
    num = liquidity * (sqrt_b - sqrt_a)
    return _ceil_div(num, Q64) if round_up else (num // Q64)


def _clmm_next_sqrt_from_input(
    sqrt_price_x64: int,
    liquidity: int,
    amount_in: int,
    zero_for_one: bool,
) -> int:
    """Conservative next Q64.64 sqrt price for exact curve input (bounds output downward)."""
    if amount_in == 0:
        return sqrt_price_x64
    if zero_for_one:
        # s' = ceil((L * s * 2^64) / (L * 2^64 + amount_in * s))
        num = (liquidity << 64) * sqrt_price_x64
        den = (liquidity << 64) + amount_in * sqrt_price_x64
        nxt = _ceil_div(num, den)
        return max(MIN_SQRT_PRICE_X64, min(sqrt_price_x64, nxt))
    # s' = s + floor((amount_in * 2^64) / L)
    delta_s = (amount_in << 64) // liquidity
    nxt = sqrt_price_x64 + delta_s
    return min(MAX_SQRT_PRICE_X64, max(sqrt_price_x64, nxt))


def _adaptive_clmm_fee_ppm(
    base_fee_ppm: int,
    static_dynamic_fee_ppm: int,
    cfg: AdaptiveFeeConfig | None,
    current_tick: int,
    clock_unix_ts: int | None,
) -> int:
    """Purely compute effective CLMM fee in ppm without mutating pool or config."""
    if cfg is None:
        return base_fee_ppm + static_dynamic_fee_ppm
    if clock_unix_ts is None:
        raise ValueError("clock_unix_ts is required when ClmmPoolState.adaptive_fee is configured")
    ts = _require_int(clock_unix_ts, "clock_unix_ts", min_value=0)
    if ts < cfg.last_reference_update_ts:
        raise ValueError(
            f"clock_unix_ts ({ts}) cannot precede adaptive_fee.last_reference_update_ts "
            f"({cfg.last_reference_update_ts})"
        )
    elapsed = ts - cfg.last_reference_update_ts
    cur_group = current_tick // cfg.tick_group_size
    if elapsed >= cfg.filter_period:
        group_ref = cur_group
        if elapsed < cfg.decay_period:
            vol_ref = (cfg.volatility_accumulator * cfg.reduction_factor) // BPS_DENOM_INT
        else:
            vol_ref = 0
    else:
        group_ref = cfg.tick_group_index_reference
        vol_ref = cfg.volatility_reference

    delta_groups = abs(cur_group - group_ref)
    va = min(vol_ref + delta_groups * BPS_DENOM_INT, cfg.max_volatility_accumulator)
    if cfg.adaptive_fee_control_factor == 0 or va == 0:
        adaptive_ppm = 0
    else:
        scaled = va * cfg.tick_group_size
        # Ceiling-rounded adaptive surcharge in ppm
        adaptive_ppm = _ceil_div(cfg.adaptive_fee_control_factor * scaled * scaled, 100_000_000_000_000)
    return min(cfg.max_total_fee_ppm, base_fee_ppm + static_dynamic_fee_ppm + adaptive_ppm)


def quote_clmm_multi_tick(
    pool: ClmmPoolState,
    amount_in: int,
    zero_for_one: bool,
    *,
    sqrt_price_limit_x64: int | None = None,
    dynamic_fee_ppm: int | None = None,
    clock_unix_ts: int | None = None,
    current_epoch: int | None = None,
    max_ticks_crossed: int | None = None,
) -> ClmmQuoteResult:
    """Exact Q64.64 multi-tick CLMM swap quote (zero float drift, floor out, ceil fee).

    Never mutates ``pool`` (Raydium immutable base + dynamic/adaptive fee semantics).
    Applies optional Token-2022 epoch-aware ``TransferFeeConfig`` on input and output mints.
    """
    if not isinstance(pool, ClmmPoolState):
        raise TypeError("pool must be a ClmmPoolState")
    assert_not_drift(pool.pool_id, pool.venue, pool.program_id, context="quote_clmm_multi_tick")
    amt_in = _require_int(amount_in, "amount_in", min_value=1)
    zfo = bool(zero_for_one)

    dyn_override = (
        pool.dynamic_fee_ppm
        if dynamic_fee_ppm is None
        else _require_int(dynamic_fee_ppm, "dynamic_fee_ppm", min_value=0, max_value=FEE_RATE_DENOM_PPM - 1)
    )
    if pool.fee_ppm + dyn_override >= FEE_RATE_DENOM_PPM:
        raise ValueError(
            f"base fee_ppm ({pool.fee_ppm}) + dynamic_fee_ppm ({dyn_override}) must be < {FEE_RATE_DENOM_PPM}"
        )

    if max_ticks_crossed is not None:
        tick_cap = _require_int(max_ticks_crossed, "max_ticks_crossed", min_value=0)
    else:
        tick_cap = len(pool.ticks) + 1

    if sqrt_price_limit_x64 is not None:
        limit_x64 = _require_int(
            sqrt_price_limit_x64,
            "sqrt_price_limit_x64",
            min_value=MIN_SQRT_PRICE_X64,
            max_value=MAX_SQRT_PRICE_X64,
        )
        if zfo and limit_x64 >= pool.sqrt_price_x64:
            raise ValueError("for zero_for_one=True, sqrt_price_limit_x64 must be < pool.sqrt_price_x64")
        if (not zfo) and limit_x64 <= pool.sqrt_price_x64:
            raise ValueError("for zero_for_one=False, sqrt_price_limit_x64 must be > pool.sqrt_price_x64")
    else:
        limit_x64 = MIN_SQRT_PRICE_X64 if zfo else MAX_SQRT_PRICE_X64

    in_tf_cfg = pool.transfer_fee_0 if zfo else pool.transfer_fee_1
    out_tf_cfg = pool.transfer_fee_1 if zfo else pool.transfer_fee_0
    token_in = pool.token0 if zfo else pool.token1
    token_out = pool.token1 if zfo else pool.token0

    # Input Token-2022 transfer fee deducted before tokens enter the pool vault
    eff_amt_in, in_tf_fee = calculate_token2022_transfer_fee(amt_in, in_tf_cfg, current_epoch)

    cur_sqrt = pool.sqrt_price_x64
    cur_liq = pool.liquidity
    cur_tick = pool.tick_current
    amount_remaining = eff_amt_in
    total_out_gross = 0
    total_fee_in = 0
    crossed_indices: list[int] = []
    max_eff_fee_ppm = _adaptive_clmm_fee_ppm(
        pool.fee_ppm, dyn_override, pool.adaptive_fee, cur_tick, clock_unix_ts
    )

    if zfo:
        # Eligible ticks at or below current tick/price, walked strictly descending
        ordered_ticks = [
            tk
            for tk in sorted(pool.ticks, key=lambda x: x.tick_index, reverse=True)
            if tk.tick_index <= cur_tick and tk.resolved_sqrt_price_x64 <= cur_sqrt
        ]
    else:
        # Eligible ticks strictly above current tick/price, walked strictly ascending
        ordered_ticks = [
            tk
            for tk in sorted(pool.ticks, key=lambda x: x.tick_index)
            if tk.tick_index > cur_tick and tk.resolved_sqrt_price_x64 > cur_sqrt
        ]

    tick_cursor = 0
    while amount_remaining > 0 and cur_sqrt != limit_x64:
        next_tick: ClmmTick | None = None
        if tick_cursor < len(ordered_ticks):
            cand = ordered_ticks[tick_cursor]
            cand_sqrt = cand.resolved_sqrt_price_x64
            if (zfo and cand_sqrt >= limit_x64) or ((not zfo) and cand_sqrt <= limit_x64):
                next_tick = cand
                target_sqrt = cand_sqrt
            else:
                target_sqrt = limit_x64
        else:
            if cur_liq == 0:
                break
            target_sqrt = limit_x64

        step_fee_ppm = _adaptive_clmm_fee_ppm(
            pool.fee_ppm, dyn_override, pool.adaptive_fee, cur_tick, clock_unix_ts
        )
        if step_fee_ppm > max_eff_fee_ppm:
            max_eff_fee_ppm = step_fee_ppm

        if cur_liq == 0:
            # Zero-liquidity gap: advance price straight to the next initialized tick and cross
            if next_tick is None:
                break
            if len(crossed_indices) >= tick_cap:
                break
            cur_sqrt = target_sqrt
            cur_liq = cur_liq - next_tick.liquidity_net if zfo else cur_liq + next_tick.liquidity_net
            if cur_liq < 0:
                raise ValueError(
                    f"CLMM liquidity underflowed ({cur_liq}) crossing tick {next_tick.tick_index}"
                )
            cur_tick = next_tick.tick_index - 1 if zfo else next_tick.tick_index
            crossed_indices.append(next_tick.tick_index)
            tick_cursor += 1
            continue

        # Exact integer swap step inside [cur_sqrt, target_sqrt]
        rem_less_fee = (amount_remaining * (FEE_RATE_DENOM_PPM - step_fee_ppm)) // FEE_RATE_DENOM_PPM
        if zfo:
            max_in_to_target = _clmm_amount0_delta(target_sqrt, cur_sqrt, cur_liq, round_up=True)
        else:
            max_in_to_target = _clmm_amount1_delta(cur_sqrt, target_sqrt, cur_liq, round_up=True)

        reached_target = rem_less_fee >= max_in_to_target
        if reached_target:
            sqrt_next = target_sqrt
            step_in = max_in_to_target
            step_fee = (
                _ceil_div(step_in * step_fee_ppm, FEE_RATE_DENOM_PPM - step_fee_ppm)
                if step_fee_ppm > 0
                else 0
            )
        else:
            sqrt_next = _clmm_next_sqrt_from_input(cur_sqrt, cur_liq, rem_less_fee, zfo)
            if zfo and sqrt_next < target_sqrt:
                sqrt_next = target_sqrt
            elif (not zfo) and sqrt_next > target_sqrt:
                sqrt_next = target_sqrt
            step_in = rem_less_fee
            step_fee = amount_remaining - rem_less_fee  # == ceil(amount_remaining * fee / 1e6)

        if zfo:
            step_out = _clmm_amount1_delta(sqrt_next, cur_sqrt, cur_liq, round_up=False)
        else:
            step_out = _clmm_amount0_delta(cur_sqrt, sqrt_next, cur_liq, round_up=False)

        consumed = step_in + step_fee
        if consumed > amount_remaining:
            consumed = amount_remaining
        amount_remaining -= consumed
        total_fee_in += step_fee
        total_out_gross += step_out
        cur_sqrt = sqrt_next

        if reached_target and next_tick is not None and cur_sqrt == next_tick.resolved_sqrt_price_x64:
            if len(crossed_indices) >= tick_cap:
                break
            cur_liq = cur_liq - next_tick.liquidity_net if zfo else cur_liq + next_tick.liquidity_net
            if cur_liq < 0:
                raise ValueError(
                    f"CLMM liquidity underflowed ({cur_liq}) crossing tick {next_tick.tick_index}"
                )
            cur_tick = next_tick.tick_index - 1 if zfo else next_tick.tick_index
            crossed_indices.append(next_tick.tick_index)
            tick_cursor += 1
        elif not reached_target:
            # Stopped inside the active interval; all remaining input was consumed
            break
        elif next_tick is None:
            # Hit price limit with no further tick to cross
            break

    # Output Token-2022 transfer fee deducted when vault sends output tokens to user
    net_out, out_tf_fee = calculate_token2022_transfer_fee(total_out_gross, out_tf_cfg, current_epoch)
    amt_used = eff_amt_in - amount_remaining

    return ClmmQuoteResult(
        pool_id=pool.pool_id,
        venue=pool.venue,
        token_in=token_in,
        token_out=token_out,
        zero_for_one=zfo,
        amount_in=amt_in,
        amount_in_after_transfer_fee=eff_amt_in,
        amount_in_used=amt_used,
        amount_in_unfilled=amount_remaining,
        gross_amount_out=total_out_gross,
        amount_out=net_out,
        fee_paid_in=total_fee_in,
        input_transfer_fee=in_tf_fee,
        output_transfer_fee=out_tf_fee,
        base_fee_ppm=pool.fee_ppm,
        dynamic_fee_ppm=max(0, max_eff_fee_ppm - pool.fee_ppm),
        effective_fee_ppm=max_eff_fee_ppm,
        start_sqrt_price_x64=pool.sqrt_price_x64,
        end_sqrt_price_x64=cur_sqrt,
        start_liquidity=pool.liquidity,
        end_liquidity=cur_liq,
        ticks_crossed=len(crossed_indices),
        crossed_tick_indices=tuple(crossed_indices),
        exhausted_liquidity=(amount_remaining > 0),
    )


# ---------------------------------------------------------------------------
# 2. Meteora DLMM Directional Discrete Bins (quote_dlmm_directional_bins)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DlmmBin:
    """Discrete Meteora DLMM liquidity bin."""

    bin_id: int
    amount_x: int
    amount_y: int
    price_x64: int | None = None

    def __post_init__(self) -> None:
        _require_int(self.bin_id, "bin_id", min_value=DLMM_MIN_BIN_ID, max_value=DLMM_MAX_BIN_ID)
        _require_int(self.amount_x, "amount_x", min_value=0)
        _require_int(self.amount_y, "amount_y", min_value=0)
        if self.price_x64 is not None:
            _require_int(self.price_x64, "price_x64", min_value=1, max_value=(1 << 192))


@dataclass(frozen=True)
class DlmmPoolState:
    """Immutable Meteora DLMM pool state with discrete bins & volatility fee parameters."""

    pool_id: str
    token_x: str
    token_y: str
    active_id: int
    bin_step: int
    base_factor: int
    bins: tuple[DlmmBin, ...]
    venue: str = "meteora_dlmm"
    base_fee_power_factor: int = 0
    variable_fee_control: int = 0
    filter_period: int = 30
    decay_period: int = 600
    reduction_factor: int = 5_000
    max_volatility_accumulator: int = 350_000
    volatility_accumulator: int = 0
    volatility_reference: int = 0
    index_reference: int | None = None
    last_update_timestamp: int = 0
    program_id: str = ""
    transfer_fee_x: TransferFeeConfig | None = None
    transfer_fee_y: TransferFeeConfig | None = None

    def __post_init__(self) -> None:
        if not self.pool_id or not self.venue:
            raise ValueError("pool_id and venue must be non-empty")
        assert_not_drift(self.pool_id, self.venue, self.program_id, context="DlmmPoolState")
        if not self.token_x or not self.token_y or self.token_x == self.token_y:
            raise ValueError("token_x and token_y must be distinct non-empty symbols")
        aid = _require_int(self.active_id, "active_id", min_value=DLMM_MIN_BIN_ID, max_value=DLMM_MAX_BIN_ID)
        _require_int(self.bin_step, "bin_step", min_value=1, max_value=DLMM_MAX_BIN_STEP)
        _require_int(self.base_factor, "base_factor", min_value=0)
        _require_int(self.base_fee_power_factor, "base_fee_power_factor", min_value=0, max_value=6)
        _require_int(self.variable_fee_control, "variable_fee_control", min_value=0)
        fp = _require_int(self.filter_period, "filter_period", min_value=0)
        _require_int(self.decay_period, "decay_period", min_value=fp)
        _require_int(self.reduction_factor, "reduction_factor", min_value=0, max_value=BPS_DENOM_INT)
        _require_int(self.max_volatility_accumulator, "max_volatility_accumulator", min_value=0)
        _require_int(self.volatility_accumulator, "volatility_accumulator", min_value=0)
        _require_int(self.volatility_reference, "volatility_reference", min_value=0)
        if self.index_reference is not None:
            _require_int(
                self.index_reference,
                "index_reference",
                min_value=DLMM_MIN_BIN_ID,
                max_value=DLMM_MAX_BIN_ID,
            )
        else:
            object.__setattr__(self, "index_reference", aid)
        _require_int(self.last_update_timestamp, "last_update_timestamp", min_value=0)

        norm_bins = tuple(self.bins)
        seen_ids: set[int] = set()
        for b in norm_bins:
            if not isinstance(b, DlmmBin):
                raise TypeError("bins must contain DlmmBin instances")
            if b.bin_id in seen_ids:
                raise ValueError(f"duplicate DlmmBin bin_id={b.bin_id}")
            seen_ids.add(b.bin_id)
        object.__setattr__(self, "bins", norm_bins)


@dataclass(frozen=True)
class DlmmQuoteResult:
    """Exact integer output of a directional Meteora DLMM bin-array quote."""

    pool_id: str
    venue: str
    token_in: str
    token_out: str
    swap_for_y: bool
    clock_unix_ts: int
    amount_in: int
    amount_in_after_transfer_fee: int
    amount_in_used: int
    amount_in_unfilled: int
    gross_amount_out: int
    amount_out: int
    fee_paid_in: int
    input_transfer_fee: int
    output_transfer_fee: int
    base_fee_rate: int
    max_variable_fee_rate: int
    max_total_fee_rate: int
    start_active_id: int
    end_active_id: int
    bins_traversed: tuple[int, ...]
    ignored_opposite_bins: int
    exhausted_liquidity: bool


def _dlmm_base_fee_rate(pool: DlmmPoolState) -> int:
    raw = pool.base_factor * pool.bin_step * 10 * (10 ** pool.base_fee_power_factor)
    return min(raw, DLMM_MAX_FEE_RATE)


def _dlmm_variable_fee_rate(pool: DlmmPoolState, volatility_accumulator: int) -> int:
    if pool.variable_fee_control == 0 or volatility_accumulator == 0:
        return 0
    v_fee = volatility_accumulator * pool.bin_step
    return _ceil_div(v_fee * v_fee * pool.variable_fee_control, DLMM_VARIABLE_FEE_SCALE)


def quote_dlmm_directional_bins(
    pool: DlmmPoolState,
    amount_in: int,
    swap_for_y: bool,
    *,
    clock_unix_ts: int,
    current_epoch: int | None = None,
) -> DlmmQuoteResult:
    """Exact Meteora DLMM directional discrete-bin swap quote.

    Strictly enforces directional bin traversal from ``pool.active_id``:
      - ``swap_for_y=True`` (X -> Y): traverses ONLY ``bin_id <= active_id`` descending,
        ignoring all opposite-side bins (``bin_id > active_id``).
      - ``swap_for_y=False`` (Y -> X): traverses ONLY ``bin_id >= active_id`` ascending,
        ignoring all opposite-side bins (``bin_id < active_id``).

    Variable volatility fee decay is strictly pinned to the explicit caller-supplied
    ``clock_unix_ts`` (never wall-clock time). Fails closed if ``clock_unix_ts``
    precedes ``pool.last_update_timestamp``.
    """
    if not isinstance(pool, DlmmPoolState):
        raise TypeError("pool must be a DlmmPoolState")
    assert_not_drift(pool.pool_id, pool.venue, pool.program_id, context="quote_dlmm_directional_bins")
    amt_in = _require_int(amount_in, "amount_in", min_value=1)
    ts = _require_int(clock_unix_ts, "clock_unix_ts", min_value=0)
    if ts < pool.last_update_timestamp:
        raise ValueError(
            f"clock_unix_ts ({ts}) cannot precede pool.last_update_timestamp ({pool.last_update_timestamp})"
        )
    s_for_y = bool(swap_for_y)

    in_tf_cfg = pool.transfer_fee_x if s_for_y else pool.transfer_fee_y
    out_tf_cfg = pool.transfer_fee_y if s_for_y else pool.transfer_fee_x
    token_in = pool.token_x if s_for_y else pool.token_y
    token_out = pool.token_y if s_for_y else pool.token_x

    eff_amt_in, in_tf_fee = calculate_token2022_transfer_fee(amt_in, in_tf_cfg, current_epoch)

    # Pure local volatility reference update pinned to explicit clock_unix_ts
    elapsed = ts - pool.last_update_timestamp
    if elapsed >= pool.filter_period:
        index_ref = pool.active_id
        if elapsed < pool.decay_period:
            vol_ref = (pool.volatility_accumulator * pool.reduction_factor) // BPS_DENOM_INT
        else:
            vol_ref = 0
    else:
        index_ref = pool.active_id if pool.index_reference is None else pool.index_reference
        vol_ref = pool.volatility_reference

    base_fee_rate = _dlmm_base_fee_rate(pool)
    max_var_fee_rate = 0
    max_total_fee_rate = base_fee_rate

    if s_for_y:
        directional_bins = sorted(
            (b for b in pool.bins if b.bin_id <= pool.active_id),
            key=lambda b: b.bin_id,
            reverse=True,
        )
    else:
        directional_bins = sorted(
            (b for b in pool.bins if b.bin_id >= pool.active_id),
            key=lambda b: b.bin_id,
        )
    ignored_opposite = len(pool.bins) - len(directional_bins)

    amount_remaining = eff_amt_in
    total_out_gross = 0
    total_fee_in = 0
    traversed: list[int] = []
    end_active_id = pool.active_id

    for b in directional_bins:
        if amount_remaining <= 0:
            break
        avail_out = b.amount_y if s_for_y else b.amount_x
        if avail_out <= 0:
            continue

        delta_id = abs(index_ref - b.bin_id)
        va = min(vol_ref + delta_id * BPS_DENOM_INT, pool.max_volatility_accumulator)
        var_fee_rate = _dlmm_variable_fee_rate(pool, va)
        total_fee_rate = min(base_fee_rate + var_fee_rate, DLMM_MAX_FEE_RATE)
        if var_fee_rate > max_var_fee_rate:
            max_var_fee_rate = var_fee_rate
        if total_fee_rate > max_total_fee_rate:
            max_total_fee_rate = total_fee_rate

        price_x64 = b.price_x64 if b.price_x64 is not None else bin_id_to_price_x64(b.bin_id, pool.bin_step)

        # Max effective curve input (after fee) needed to exhaust avail_out in this bin (ceiling)
        if s_for_y:
            max_in_after_fee = _ceil_div(avail_out << 64, price_x64)
        else:
            max_in_after_fee = _ceil_div(avail_out * price_x64, Q64)

        fee_for_full_bin = (
            _ceil_div(max_in_after_fee * total_fee_rate, DLMM_FEE_PRECISION - total_fee_rate)
            if total_fee_rate > 0
            else 0
        )
        max_gross_in_bin = max_in_after_fee + fee_for_full_bin

        end_active_id = b.bin_id
        traversed.append(b.bin_id)

        if amount_remaining >= max_gross_in_bin:
            # Consume full bin
            total_out_gross += avail_out
            total_fee_in += fee_for_full_bin
            amount_remaining -= max_gross_in_bin
        else:
            # Partial fill inside this bin (ceiling fee, floor output)
            fee_bin = _ceil_div(amount_remaining * total_fee_rate, DLMM_FEE_PRECISION)
            if fee_bin >= amount_remaining:
                total_fee_in += amount_remaining
                amount_remaining = 0
                break
            in_after_fee = amount_remaining - fee_bin
            if s_for_y:
                out_bin = (in_after_fee * price_x64) >> 64
            else:
                out_bin = (in_after_fee << 64) // price_x64
            out_bin = min(out_bin, avail_out)
            total_out_gross += out_bin
            total_fee_in += fee_bin
            amount_remaining = 0
            break

    net_out, out_tf_fee = calculate_token2022_transfer_fee(total_out_gross, out_tf_cfg, current_epoch)
    amt_used = eff_amt_in - amount_remaining

    return DlmmQuoteResult(
        pool_id=pool.pool_id,
        venue=pool.venue,
        token_in=token_in,
        token_out=token_out,
        swap_for_y=s_for_y,
        clock_unix_ts=ts,
        amount_in=amt_in,
        amount_in_after_transfer_fee=eff_amt_in,
        amount_in_used=amt_used,
        amount_in_unfilled=amount_remaining,
        gross_amount_out=total_out_gross,
        amount_out=net_out,
        fee_paid_in=total_fee_in,
        input_transfer_fee=in_tf_fee,
        output_transfer_fee=out_tf_fee,
        base_fee_rate=base_fee_rate,
        max_variable_fee_rate=max_var_fee_rate,
        max_total_fee_rate=max_total_fee_rate,
        start_active_id=pool.active_id,
        end_active_id=end_active_id,
        bins_traversed=tuple(traversed),
        ignored_opposite_bins=ignored_opposite,
        exhausted_liquidity=(amount_remaining > 0),
    )


# ---------------------------------------------------------------------------
# 3. Exact Integer CPMM / PumpSwap Quoting (quote_cpmm_exact)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CpmmPoolState:
    """Immutable exact-integer CPMM / PumpSwap pool state."""

    pool_id: str
    venue: str
    token0: str
    token1: str
    reserve0: int
    reserve1: int
    fee_ppm: int = 2_500
    protocol_fee_ppm: int = 0
    creator_fee_ppm: int = 0
    fee_mode: Literal["input", "output"] = "input"
    program_id: str = ""
    transfer_fee_0: TransferFeeConfig | None = None
    transfer_fee_1: TransferFeeConfig | None = None

    def __post_init__(self) -> None:
        if not self.pool_id or not self.venue:
            raise ValueError("pool_id and venue must be non-empty")
        assert_not_drift(self.pool_id, self.venue, self.program_id, context="CpmmPoolState")
        if not self.token0 or not self.token1 or self.token0 == self.token1:
            raise ValueError("token0 and token1 must be distinct non-empty symbols")
        _require_int(self.reserve0, "reserve0", min_value=1)
        _require_int(self.reserve1, "reserve1", min_value=1)
        f_lp = _require_int(self.fee_ppm, "fee_ppm", min_value=0, max_value=FEE_RATE_DENOM_PPM - 1)
        f_pr = _require_int(self.protocol_fee_ppm, "protocol_fee_ppm", min_value=0, max_value=FEE_RATE_DENOM_PPM - 1)
        f_cr = _require_int(self.creator_fee_ppm, "creator_fee_ppm", min_value=0, max_value=FEE_RATE_DENOM_PPM - 1)
        if f_lp + f_pr + f_cr >= FEE_RATE_DENOM_PPM:
            raise ValueError("sum of CPMM fee_ppm components must be < 1_000_000")
        if self.fee_mode not in ("input", "output"):
            raise ValueError(f"unsupported fee_mode: {self.fee_mode!r}")

    @property
    def total_fee_ppm(self) -> int:
        return self.fee_ppm + self.protocol_fee_ppm + self.creator_fee_ppm


@dataclass(frozen=True)
class CpmmQuoteResult:
    """Exact integer output of a CPMM / PumpSwap swap quote."""

    pool_id: str
    venue: str
    token_in: str
    token_out: str
    zero_for_one: bool
    fee_mode: Literal["input", "output"]
    amount_in: int
    amount_in_after_transfer_fee: int
    amount_in_after_fee: int
    gross_amount_out: int
    amount_out: int
    lp_fee: int
    protocol_fee: int
    creator_fee: int
    total_swap_fee: int
    input_transfer_fee: int
    output_transfer_fee: int
    new_reserve_in: int
    new_reserve_out: int


def quote_cpmm_exact(
    pool: CpmmPoolState,
    amount_in: int,
    zero_for_one: bool = True,
    *,
    current_epoch: int | None = None,
) -> CpmmQuoteResult:
    """Exact arbitrary-precision integer CPMM / PumpSwap quote (ceil fees, floor output)."""
    if not isinstance(pool, CpmmPoolState):
        raise TypeError("pool must be a CpmmPoolState")
    assert_not_drift(pool.pool_id, pool.venue, pool.program_id, context="quote_cpmm_exact")
    amt_in = _require_int(amount_in, "amount_in", min_value=1)
    zfo = bool(zero_for_one)

    if zfo:
        token_in, token_out = pool.token0, pool.token1
        reserve_in, reserve_out = pool.reserve0, pool.reserve1
        in_tf_cfg, out_tf_cfg = pool.transfer_fee_0, pool.transfer_fee_1
    else:
        token_in, token_out = pool.token1, pool.token0
        reserve_in, reserve_out = pool.reserve1, pool.reserve0
        in_tf_cfg, out_tf_cfg = pool.transfer_fee_1, pool.transfer_fee_0

    eff_in, in_tf_fee = calculate_token2022_transfer_fee(amt_in, in_tf_cfg, current_epoch)

    if pool.fee_mode == "input":
        lp_fee = _ceil_div(eff_in * pool.fee_ppm, FEE_RATE_DENOM_PPM)
        proto_fee = _ceil_div(eff_in * pool.protocol_fee_ppm, FEE_RATE_DENOM_PPM)
        creator_fee = _ceil_div(eff_in * pool.creator_fee_ppm, FEE_RATE_DENOM_PPM)
        total_fee = lp_fee + proto_fee + creator_fee
        if total_fee >= eff_in:
            in_after_fee = 0
            gross_out = 0
        else:
            in_after_fee = eff_in - total_fee
            gross_out = (reserve_out * in_after_fee) // (reserve_in + in_after_fee)
        new_r_in = reserve_in + in_after_fee
        new_r_out = reserve_out - gross_out
    else:
        # Output-fee mode (e.g., PumpSwap sell-base-for-quote charging fees in quote output)
        in_after_fee = eff_in
        raw_out = (reserve_out * eff_in) // (reserve_in + eff_in)
        lp_fee = _ceil_div(raw_out * pool.fee_ppm, FEE_RATE_DENOM_PPM)
        proto_fee = _ceil_div(raw_out * pool.protocol_fee_ppm, FEE_RATE_DENOM_PPM)
        creator_fee = _ceil_div(raw_out * pool.creator_fee_ppm, FEE_RATE_DENOM_PPM)
        total_fee = lp_fee + proto_fee + creator_fee
        gross_out = max(0, raw_out - total_fee)
        new_r_in = reserve_in + eff_in
        new_r_out = reserve_out - raw_out

    net_out, out_tf_fee = calculate_token2022_transfer_fee(gross_out, out_tf_cfg, current_epoch)

    return CpmmQuoteResult(
        pool_id=pool.pool_id,
        venue=pool.venue,
        token_in=token_in,
        token_out=token_out,
        zero_for_one=zfo,
        fee_mode=pool.fee_mode,
        amount_in=amt_in,
        amount_in_after_transfer_fee=eff_in,
        amount_in_after_fee=in_after_fee,
        gross_amount_out=gross_out,
        amount_out=net_out,
        lp_fee=lp_fee,
        protocol_fee=proto_fee,
        creator_fee=creator_fee,
        total_swap_fee=total_fee,
        input_transfer_fee=in_tf_fee,
        output_transfer_fee=out_tf_fee,
        new_reserve_in=new_r_in,
        new_reserve_out=new_r_out,
    )


# ---------------------------------------------------------------------------
# 4. Real Kamino Flash Fee (Decimal ROUND_CEILING) & Verified MarginFi V2 0 bp
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class KaminoReserveConfig:
    """Immutable Kamino Klend reserve fee parameters."""

    reserve_id: str
    mint: str
    flash_loan_fee_sf: int
    referral_fee_bps: int = 0
    available_liquidity: int = 0
    active: bool = True
    program_id: str = KAMINO_KLEND_PROGRAM_ID
    venue: str = "kamino"

    def __post_init__(self) -> None:
        if not self.reserve_id or not self.mint:
            raise ValueError("reserve_id and mint must be non-empty")
        assert_not_drift(self.reserve_id, self.venue, self.program_id, context="KaminoReserveConfig")
        _require_int(self.flash_loan_fee_sf, "flash_loan_fee_sf", min_value=0, max_value=U64_MAX)
        _require_int(self.referral_fee_bps, "referral_fee_bps", min_value=0, max_value=BPS_DENOM_INT)
        _require_int(self.available_liquidity, "available_liquidity", min_value=0)
        if not isinstance(self.active, bool):
            raise TypeError("active must be a bool")


@dataclass(frozen=True)
class FlashLoanFeeResult:
    """Exact flash-loan fee quote with provider verification metadata."""

    provider: str
    program_id: str
    amount_lamports: int
    fee_lamports: int
    protocol_fee_decimal: Decimal
    referrer_fee_decimal: Decimal
    effective_fee_bp: Decimal
    verified_zero_bp: bool


def calculate_kamino_flash_fee_from_decimals(
    protocol_fees: Decimal | int,
    referrer_fees: Decimal | int,
) -> int:
    """Ceiling-round the sum of exact Decimal Kamino protocol + referrer flash fees."""
    p_dec = _require_decimal(protocol_fees, "protocol_fees", allow_float=False, min_value=Decimal(0))
    r_dec = _require_decimal(referrer_fees, "referrer_fees", allow_float=False, min_value=Decimal(0))
    with localcontext() as ctx:
        ctx.prec = _EXACT_DEC_PREC
        ctx.rounding = ROUND_CEILING
        total = p_dec + r_dec
        if not total.is_finite() or total < Decimal(0):
            raise ValueError(f"Kamino flash total fee must be finite and non-negative, got {total!r}")
        if total == Decimal(0):
            return 0
        return int(total.to_integral_value(rounding=ROUND_CEILING))


def calculate_kamino_flash_fee_lamports(
    amount_lamports: int,
    flash_loan_fee_sf: int,
    *,
    referral_fee_bps: int = 0,
    has_referrer: bool = False,
    extra_protocol_fee: Decimal | int = Decimal(0),
    extra_referrer_fee: Decimal | int = Decimal(0),
    reserve_active: bool = True,
    available_liquidity: int | None = None,
    provider: str = "kamino",
    program_id: str = KAMINO_KLEND_PROGRAM_ID,
) -> int:
    """Compute exact Kamino Klend flash-loan fee in lamports using ``Decimal`` ``ROUND_CEILING``.

    Rejects fail-closed when:
      - provider/program_id references blocked Drift,
      - ``reserve_active`` is False,
      - ``flash_loan_fee_sf == (1 << 64) - 1`` (Kamino disabled-reserve sentinel),
      - ``flash_loan_fee_sf > (1 << 60)`` (invalid > 100% scaled fraction),
      - ``available_liquidity`` is supplied and ``amount_lamports > available_liquidity``.
    """
    assert_not_drift(provider, program_id, context="calculate_kamino_flash_fee_lamports")
    if not isinstance(reserve_active, bool):
        raise TypeError("reserve_active must be a bool")
    if not reserve_active:
        raise ValueError("Kamino reserve is inactive; flash loan refused fail-closed")

    amt = _require_int(amount_lamports, "amount_lamports", min_value=0)
    sf = _require_int(flash_loan_fee_sf, "flash_loan_fee_sf", min_value=0, max_value=U64_MAX)
    ref_bps = _require_int(referral_fee_bps, "referral_fee_bps", min_value=0, max_value=BPS_DENOM_INT)
    if sf == KAMINO_FLASH_LOAN_DISABLED_SF:
        raise ValueError(
            f"Kamino flash loan is disabled on this reserve (flash_loan_fee_sf == {KAMINO_FLASH_LOAN_DISABLED_SF})"
        )
    if sf > KAMINO_SF_SCALE:
        raise ValueError(f"Kamino flash_loan_fee_sf ({sf}) exceeds 100% scale ({KAMINO_SF_SCALE})")
    if available_liquidity is not None:
        avail = _require_int(available_liquidity, "available_liquidity", min_value=0)
        if amt > avail:
            raise ValueError(
                f"Kamino reserve liquidity insufficient: requested {amt} > available {avail}"
            )

    extra_p = _require_decimal(extra_protocol_fee, "extra_protocol_fee", allow_float=False, min_value=Decimal(0))
    extra_r = _require_decimal(extra_referrer_fee, "extra_referrer_fee", allow_float=False, min_value=Decimal(0))

    with localcontext() as ctx:
        ctx.prec = _EXACT_DEC_PREC
        total_raw = (Decimal(amt) * Decimal(sf)) / Decimal(KAMINO_SF_SCALE)
        if has_referrer and ref_bps > 0:
            referrer_dec = (total_raw * Decimal(ref_bps)) / Decimal(BPS_DENOM_INT)
            protocol_dec = total_raw - referrer_dec
        else:
            referrer_dec = Decimal(0)
            protocol_dec = total_raw
        return calculate_kamino_flash_fee_from_decimals(protocol_dec + extra_p, referrer_dec + extra_r)


def quote_flash_loan_fee_lamports(
    provider: str,
    amount_lamports: int,
    *,
    kamino_reserve: KaminoReserveConfig | None = None,
    has_referrer: bool = False,
    verified_marginfi_v2: bool = False,
    program_id: str = "",
) -> FlashLoanFeeResult:
    """Resolve exact flash-loan fee across providers; ``0 bp`` strictly for verified MarginFi V2."""
    if not isinstance(provider, str) or not provider.strip():
        raise ValueError("provider must be a non-empty string")
    prov = provider.strip().lower()
    assert_not_drift(prov, program_id, context="quote_flash_loan_fee_lamports")
    amt = _require_int(amount_lamports, "amount_lamports", min_value=0)

    if prov == "marginfi_v2":
        resolved_pid = program_id.strip() if program_id else MARGINFI_V2_PROGRAM_ID
        assert_not_drift(resolved_pid, context="quote_flash_loan_fee_lamports")
        if not verified_marginfi_v2:
            raise ValueError(
                "0 bp flash loan requires explicit verified_marginfi_v2=True attestation"
            )
        if resolved_pid != MARGINFI_V2_PROGRAM_ID:
            raise ValueError(
                f"MarginFi V2 0 bp flash loan requires program_id={MARGINFI_V2_PROGRAM_ID}, got {resolved_pid!r}"
            )
        return FlashLoanFeeResult(
            provider="marginfi_v2",
            program_id=resolved_pid,
            amount_lamports=amt,
            fee_lamports=0,
            protocol_fee_decimal=Decimal(0),
            referrer_fee_decimal=Decimal(0),
            effective_fee_bp=Decimal(0),
            verified_zero_bp=True,
        )

    if prov == "kamino":
        if kamino_reserve is None or not isinstance(kamino_reserve, KaminoReserveConfig):
            raise ValueError("kamino provider requires an explicit KaminoReserveConfig (never assume 0 bp)")
        assert_not_drift(
            kamino_reserve.reserve_id,
            kamino_reserve.venue,
            kamino_reserve.program_id,
            context="quote_flash_loan_fee_lamports",
        )
        if kamino_reserve.flash_loan_fee_sf == KAMINO_FLASH_LOAN_DISABLED_SF:
            raise ValueError(
                f"Kamino reserve {kamino_reserve.reserve_id!r} flash loan is disabled (u64::MAX)"
            )
        if kamino_reserve.flash_loan_fee_sf == 0:
            raise ValueError(
                "Kamino 0 bp flash fee is refused fail-closed; 0 bp is reserved strictly for verified MarginFi V2"
            )
        fee_lamports = calculate_kamino_flash_fee_lamports(
            amt,
            kamino_reserve.flash_loan_fee_sf,
            referral_fee_bps=kamino_reserve.referral_fee_bps,
            has_referrer=has_referrer,
            reserve_active=kamino_reserve.active,
            available_liquidity=kamino_reserve.available_liquidity if kamino_reserve.available_liquidity > 0 else None,
            provider=kamino_reserve.venue,
            program_id=kamino_reserve.program_id,
        )
        with localcontext() as ctx:
            ctx.prec = _EXACT_DEC_PREC
            total_raw = (Decimal(amt) * Decimal(kamino_reserve.flash_loan_fee_sf)) / Decimal(KAMINO_SF_SCALE)
            if has_referrer and kamino_reserve.referral_fee_bps > 0:
                ref_dec = (total_raw * Decimal(kamino_reserve.referral_fee_bps)) / Decimal(BPS_DENOM_INT)
                proto_dec = total_raw - ref_dec
            else:
                ref_dec = Decimal(0)
                proto_dec = total_raw
            eff_bp = (Decimal(fee_lamports) * Decimal(BPS_DENOM_INT) / Decimal(amt)) if amt > 0 else Decimal(0)
        return FlashLoanFeeResult(
            provider="kamino",
            program_id=kamino_reserve.program_id,
            amount_lamports=amt,
            fee_lamports=fee_lamports,
            protocol_fee_decimal=proto_dec,
            referrer_fee_decimal=ref_dec,
            effective_fee_bp=eff_bp,
            verified_zero_bp=False,
        )

    raise ValueError(
        f"unsupported flash-loan provider {provider!r}; supported: 'kamino', 'marginfi_v2'"
    )


# ---------------------------------------------------------------------------
# 5. Exact Fee-Adjusted 2-4 Hop Cycle Pre-Screen (fee_adjusted_cycle_prescreen)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CycleHopSpec:
    """Exact hop specification for fee-adjusted cyclic pre-screening."""

    pool_id: str
    venue: str
    token_in: str
    token_out: str
    spot_price: Decimal | int | str
    fee_ppm: int = 0
    program_id: str = ""
    input_transfer_fee_bps: int = 0
    output_transfer_fee_bps: int = 0

    def __post_init__(self) -> None:
        if not self.pool_id or not self.venue:
            raise ValueError("pool_id and venue must be non-empty")
        assert_not_drift(self.pool_id, self.venue, self.program_id, context="CycleHopSpec")
        if not self.token_in or not self.token_out or self.token_in == self.token_out:
            raise ValueError("token_in and token_out must be distinct non-empty symbols")
        sp = _require_decimal(self.spot_price, "spot_price", allow_float=False, strictly_positive=True)
        object.__setattr__(self, "spot_price", sp)
        _require_int(self.fee_ppm, "fee_ppm", min_value=0, max_value=FEE_RATE_DENOM_PPM - 1)
        _require_int(self.input_transfer_fee_bps, "input_transfer_fee_bps", min_value=0, max_value=BPS_DENOM_INT - 1)
        _require_int(self.output_transfer_fee_bps, "output_transfer_fee_bps", min_value=0, max_value=BPS_DENOM_INT - 1)


@dataclass(frozen=True)
class CyclePrescreenResult:
    """Exact rational/Decimal result of ``fee_adjusted_cycle_prescreen``."""

    passed: bool
    hop_count: int
    spot_product: Decimal
    fee_retention: Decimal
    net_multiplier: Decimal
    net_edge_bps: Decimal
    net_num: int
    net_den: int
    pool_ids: tuple[str, ...]
    reject_reason: str | None


def _coerce_prescreen_hop(item: Any, idx: int) -> tuple[str, str, str, str, str, int, int, int, int, int]:
    """Return (pool_id, venue, program_id, token_in, token_out, spot_num, spot_den, fee_ppm, in_tf_bps, out_tf_bps)."""
    if isinstance(item, CycleHopSpec):
        assert_not_drift(item.pool_id, item.venue, item.program_id, context=f"prescreen_hop_{idx}")
        assert isinstance(item.spot_price, Decimal)
        s_num, s_den = item.spot_price.as_integer_ratio()
        return (
            item.pool_id,
            item.venue,
            item.program_id,
            item.token_in,
            item.token_out,
            s_num,
            s_den,
            item.fee_ppm,
            item.input_transfer_fee_bps,
            item.output_transfer_fee_bps,
        )

    if isinstance(item, tuple) and len(item) == 2 and isinstance(item[0], SolanaPool):
        pool, zfo = item[0], bool(item[1])
        assert_not_drift(pool.pool_id, pool.venue, context=f"prescreen_hop_{idx}")
        tin = pool.token0 if zfo else pool.token1
        tout = pool.token1 if zfo else pool.token0
        spot = _require_decimal(
            pool.spot_price_0_to_1 if zfo else pool.spot_price_1_to_0,
            "spot_price",
            allow_float=True,
            strictly_positive=True,
        )
        s_num, s_den = spot.as_integer_ratio()
        fee_ppm = int((_require_decimal(pool.fee_bp, "fee_bp", allow_float=True) * Decimal(100)).to_integral_value(rounding=ROUND_CEILING))
        if fee_ppm < 0 or fee_ppm >= FEE_RATE_DENOM_PPM:
            raise ValueError(f"hop {idx} fee_ppm out of range: {fee_ppm}")
        return pool.pool_id, pool.venue, "", tin, tout, s_num, s_den, fee_ppm, 0, 0

    if isinstance(item, Mapping):
        pid = str(item.get("pool_id") or item.get("id") or "")
        venue = str(item.get("venue") or item.get("protocol") or "")
        prog_id = str(item.get("program_id") or "")
        assert_not_drift(pid, venue, prog_id, context=f"prescreen_hop_{idx}")
        if not pid:
            raise ValueError(f"hop {idx} requires non-empty pool_id")
        tin = str(item.get("token_in") or "")
        tout = str(item.get("token_out") or "")
        if "spot_num" in item and "spot_den" in item:
            s_num = _require_int(item["spot_num"], f"hop[{idx}].spot_num", min_value=1)
            s_den = _require_int(item["spot_den"], f"hop[{idx}].spot_den", min_value=1)
        elif "spot_price" in item:
            sp = _require_decimal(item["spot_price"], f"hop[{idx}].spot_price", allow_float=False, strictly_positive=True)
            s_num, s_den = sp.as_integer_ratio()
        else:
            raise ValueError(f"hop {idx} requires 'spot_price' or ('spot_num', 'spot_den')")

        if "fee_ppm" in item:
            fee_ppm = _require_int(item["fee_ppm"], f"hop[{idx}].fee_ppm", min_value=0, max_value=FEE_RATE_DENOM_PPM - 1)
        elif "fee_rate" in item:
            fr = _require_decimal(item["fee_rate"], f"hop[{idx}].fee_rate", allow_float=False, min_value=Decimal(0))
            if fr >= Decimal(1):
                raise ValueError(f"hop {idx} fee_rate must be < 1, got {fr}")
            fee_ppm = int((fr * Decimal(FEE_RATE_DENOM_PPM)).to_integral_value(rounding=ROUND_CEILING))
        elif "fee_bps" in item or "fee_bp" in item:
            fb_raw = item["fee_bps"] if "fee_bps" in item else item["fee_bp"]
            fb = _require_decimal(fb_raw, f"hop[{idx}].fee_bps", allow_float=False, min_value=Decimal(0))
            fee_ppm = int((fb * Decimal(100)).to_integral_value(rounding=ROUND_CEILING))
            if fee_ppm >= FEE_RATE_DENOM_PPM:
                raise ValueError(f"hop {idx} fee_bps >= 10000")
        else:
            fee_ppm = 0

        in_tf = _require_int(
            item.get("input_transfer_fee_bps", 0),
            f"hop[{idx}].input_transfer_fee_bps",
            min_value=0,
            max_value=BPS_DENOM_INT - 1,
        )
        out_tf = _require_int(
            item.get("output_transfer_fee_bps", 0),
            f"hop[{idx}].output_transfer_fee_bps",
            min_value=0,
            max_value=BPS_DENOM_INT - 1,
        )
        return pid, venue, prog_id, tin, tout, s_num, s_den, fee_ppm, in_tf, out_tf

    raise TypeError(f"unsupported prescreen hop type at index {idx}: {type(item).__name__}")


def fee_adjusted_cycle_prescreen(
    hops: Sequence[Any],
    *,
    min_hops: int = 2,
    max_hops: int = 4,
) -> CyclePrescreenResult:
    """Exact integer/Decimal 2-4 hop cycle pre-screen: ``spot_prod * Prod(1 - fee_rate) > 1``.

    Uses exact integer rational multiplication (``net_num > net_den``) so rounding drift
    can never pass a fee-negative cycle or reject a genuinely fee-positive cycle.
    Hard-blocks Drift across every hop before evaluation.
    """
    lo_hops = _require_int(min_hops, "min_hops", min_value=2)
    hi_hops = _require_int(max_hops, "max_hops", min_value=lo_hops)
    hop_list = list(hops)

    parsed = [_coerce_prescreen_hop(h, i) for i, h in enumerate(hop_list)]
    pool_ids = tuple(p[0] for p in parsed)

    if not (lo_hops <= len(parsed) <= hi_hops):
        return CyclePrescreenResult(
            passed=False,
            hop_count=len(parsed),
            spot_product=Decimal(0),
            fee_retention=Decimal(0),
            net_multiplier=Decimal(0),
            net_edge_bps=Decimal(0),
            net_num=0,
            net_den=1,
            pool_ids=pool_ids,
            reject_reason="hop_count_out_of_range",
        )

    if len(set(pool_ids)) != len(pool_ids):
        return CyclePrescreenResult(
            passed=False,
            hop_count=len(parsed),
            spot_product=Decimal(0),
            fee_retention=Decimal(0),
            net_multiplier=Decimal(0),
            net_edge_bps=Decimal(0),
            net_num=0,
            net_den=1,
            pool_ids=pool_ids,
            reject_reason="duplicate_pool_id",
        )

    # Enforce token continuity & cycle closure whenever token labels are present
    has_tokens = any(p[3] or p[4] for p in parsed)
    if has_tokens:
        for i in range(len(parsed)):
            if not parsed[i][3] or not parsed[i][4]:
                return CyclePrescreenResult(
                    passed=False,
                    hop_count=len(parsed),
                    spot_product=Decimal(0),
                    fee_retention=Decimal(0),
                    net_multiplier=Decimal(0),
                    net_edge_bps=Decimal(0),
                    net_num=0,
                    net_den=1,
                    pool_ids=pool_ids,
                    reject_reason="token_discontinuity",
                )
        for i in range(len(parsed) - 1):
            if parsed[i][4] != parsed[i + 1][3]:
                return CyclePrescreenResult(
                    passed=False,
                    hop_count=len(parsed),
                    spot_product=Decimal(0),
                    fee_retention=Decimal(0),
                    net_multiplier=Decimal(0),
                    net_edge_bps=Decimal(0),
                    net_num=0,
                    net_den=1,
                    pool_ids=pool_ids,
                    reject_reason="token_discontinuity",
                )
        if parsed[-1][4] != parsed[0][3]:
            return CyclePrescreenResult(
                passed=False,
                hop_count=len(parsed),
                spot_product=Decimal(0),
                fee_retention=Decimal(0),
                net_multiplier=Decimal(0),
                net_edge_bps=Decimal(0),
                net_num=0,
                net_den=1,
                pool_ids=pool_ids,
                reject_reason="non_cyclic",
            )

    spot_num = 1
    spot_den = 1
    fee_num = 1
    fee_den = 1

    for _pid, _venue, _prog, _tin, _tout, s_num, s_den, fee_ppm, in_tf, out_tf in parsed:
        spot_num *= s_num
        spot_den *= s_den
        fee_num *= FEE_RATE_DENOM_PPM - fee_ppm
        fee_den *= FEE_RATE_DENOM_PPM
        if in_tf > 0:
            fee_num *= BPS_DENOM_INT - in_tf
            fee_den *= BPS_DENOM_INT
        if out_tf > 0:
            fee_num *= BPS_DENOM_INT - out_tf
            fee_den *= BPS_DENOM_INT

    net_num = spot_num * fee_num
    net_den = spot_den * fee_den
    passed = net_num > net_den

    with localcontext() as ctx:
        ctx.prec = 40
        spot_prod = Decimal(spot_num) / Decimal(spot_den)
        fee_ret = Decimal(fee_num) / Decimal(fee_den)
        net_mult = Decimal(net_num) / Decimal(net_den)
        edge_bps = (net_mult - Decimal(1)) * Decimal(BPS_DENOM_INT)

    return CyclePrescreenResult(
        passed=passed,
        hop_count=len(parsed),
        spot_product=spot_prod,
        fee_retention=fee_ret,
        net_multiplier=net_mult,
        net_edge_bps=edge_bps,
        net_num=net_num,
        net_den=net_den,
        pool_ids=pool_ids,
        reject_reason=None if passed else "fee_negative_cycle",
    )


# ---------------------------------------------------------------------------
# 6. Bounded Dynamic Liquidity-Aware Beam Search (search_liquidity_aware_route)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BeamHopOption:
    """Candidate pool hop evaluated during bounded liquidity-aware beam search."""

    pool_id: str
    venue: str
    token_in: str = ""
    token_out: str = ""
    liquidity: int = 0
    program_id: str = ""
    payload: Any = None

    def __post_init__(self) -> None:
        if not self.pool_id or not self.venue:
            raise ValueError("pool_id and venue must be non-empty")
        assert_not_drift(self.pool_id, self.venue, self.program_id, context="BeamHopOption")
        _require_int(self.liquidity, "liquidity", min_value=0)


@dataclass(frozen=True)
class BeamSearchResult:
    """Winning route from bounded liquidity-aware beam search."""

    hops: tuple[Any, ...]
    pool_ids: tuple[str, ...]
    amount_in: int
    expected_out: int
    net_profit_units: int
    bottleneck_liquidity: int
    beam_width: int
    slippage_bps: int
    quotes_evaluated: int
    drift_excluded: int


def _extract_beam_hop_meta(hop: Any) -> tuple[str, str, str, int, str, str]:
    """Extract (pool_id, venue, program_id, liquidity, token_in, token_out) from any hop object."""
    if isinstance(hop, Mapping):
        pool_obj = hop.get("pool")
        pid = str(
            hop.get("pool_id")
            or hop.get("id")
            or (pool_obj.get("pool_id") or pool_obj.get("id") if isinstance(pool_obj, Mapping) else "")
            or getattr(pool_obj, "pool_id", "")
            or getattr(pool_obj, "id", "")
            or ""
        )
        venue = str(
            hop.get("venue")
            or hop.get("protocol")
            or (pool_obj.get("venue") or pool_obj.get("protocol") if isinstance(pool_obj, Mapping) else "")
            or getattr(pool_obj, "venue", "")
            or ""
        )
        prog_id = str(
            hop.get("program_id")
            or (pool_obj.get("program_id") if isinstance(pool_obj, Mapping) else "")
            or getattr(pool_obj, "program_id", "")
            or ""
        )
        liq_raw = hop.get("liquidity")
        if liq_raw is None and pool_obj is not None:
            liq_raw = pool_obj.get("liquidity") if isinstance(pool_obj, Mapping) else getattr(pool_obj, "liquidity", 0)
        tin = str(hop.get("token_in") or "")
        tout = str(hop.get("token_out") or "")
    else:
        pool_obj = getattr(hop, "pool", None)
        pid = str(
            getattr(hop, "pool_id", "")
            or getattr(hop, "id", "")
            or getattr(pool_obj, "pool_id", "")
            or getattr(pool_obj, "id", "")
            or ""
        )
        venue = str(
            getattr(hop, "venue", "")
            or getattr(hop, "protocol", "")
            or getattr(pool_obj, "venue", "")
            or ""
        )
        prog_id = str(
            getattr(hop, "program_id", "")
            or getattr(pool_obj, "program_id", "")
            or ""
        )
        liq_raw = getattr(hop, "liquidity", None)
        if liq_raw is None and pool_obj is not None:
            liq_raw = getattr(pool_obj, "liquidity", 0)
        tin = str(getattr(hop, "token_in", "") or "")
        tout = str(getattr(hop, "token_out", "") or "")

    if not pid:
        raise ValueError(f"beam search hop option missing non-empty pool_id: {hop!r}")
    if liq_raw is None:
        liq = 0
    elif isinstance(liq_raw, (bool, np.bool_)):
        raise TypeError(f"hop liquidity must be numeric, not bool: {liq_raw!r}")
    elif isinstance(liq_raw, (int, np.integer)):
        liq = max(0, int(liq_raw))
    elif isinstance(liq_raw, (float, np.floating)):
        if not math.isfinite(float(liq_raw)):
            raise ValueError(f"hop liquidity must be finite, got {liq_raw!r}")
        liq = max(0, int(float(liq_raw)))
    else:
        raise TypeError(f"unsupported liquidity type: {type(liq_raw).__name__}")
    return pid, venue, prog_id, liq, tin, tout


def search_liquidity_aware_route(
    options_by_hop: Sequence[Sequence[Any]],
    amount_in: int,
    quote_fn: Callable[[Any, int], int | None],
    beam_width: int = 4,
    slippage_bps: int = 2,
    *,
    strict_drift_error: bool = False,
) -> BeamSearchResult | None:
    """Bounded liquidity-aware beam search across candidate pools per hop.

    Enforces:
      - Bounded beam width clamped to ``[1, 16]`` (never Cartesian enumeration),
      - Strict Drift exclusion (Drift options are never quoted or selected; raises
        ``DriftBlockedError`` when ``strict_drift_error=True``),
      - Distinct ``pool_id`` across every leg of a route (never reuses a pool in a cycle),
      - Exact integer floor per-hop slippage haircut ``floor(out * (10000 - slippage_bps) / 10000)``,
      - Deterministic ranking: highest ``expected_out``, tie-broken by highest bottleneck
        liquidity, then lexicographically by ``pool_ids``.
    """
    amt_in = _require_int(amount_in, "amount_in")
    raw_width = _require_int(beam_width, "beam_width", min_value=1)
    eff_width = min(16, raw_width)
    slip_bps = _require_int(slippage_bps, "slippage_bps", min_value=0, max_value=BPS_DENOM_INT - 1)
    if not callable(quote_fn):
        raise TypeError("quote_fn must be callable")
    if amt_in <= 0 or not options_by_hop or any(len(opts) == 0 for opts in options_by_hop):
        return None

    # Each partial beam entry: (hops, pool_ids, amount, bottleneck_liq, last_token)
    beam: list[tuple[tuple[Any, ...], tuple[str, ...], int, int | None, str]] = [
        ((), (), amt_in, None, "")
    ]
    quotes_evaluated = 0
    drift_excluded = 0

    for hop_idx, hop_options in enumerate(options_by_hop):
        next_beam: list[tuple[tuple[Any, ...], tuple[str, ...], int, int | None, str]] = []
        for partial_hops, partial_pids, cur_amt, bottleneck_liq, last_tok in beam:
            for hop in hop_options:
                pid, venue, prog_id, hop_liq, tin, tout = _extract_beam_hop_meta(hop)
                if is_drift_blocked(pid) or is_drift_blocked(venue) or is_drift_blocked(prog_id):
                    drift_excluded += 1
                    if strict_drift_error:
                        raise DriftBlockedError(
                            f"Drift protocol is hard-blocked in beam search hop {hop_idx}: "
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
                q_out = _require_int(raw_out, f"quote_fn(hop_{hop_idx})")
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

        next_beam.sort(
            key=lambda item: (
                -item[2],                         # higher expected output first
                -(item[3] or 0),                  # higher bottleneck liquidity tie-breaker
                item[1],                          # deterministic lexicographical pool_ids
            )
        )
        beam = next_beam[:eff_width]

    win_hops, win_pids, win_out, win_liq, _win_tok = beam[0]
    return BeamSearchResult(
        hops=win_hops,
        pool_ids=win_pids,
        amount_in=amt_in,
        expected_out=win_out,
        net_profit_units=win_out - amt_in,
        bottleneck_liquidity=0 if win_liq is None else win_liq,
        beam_width=eff_width,
        slippage_bps=slip_bps,
        quotes_evaluated=quotes_evaluated,
        drift_excluded=drift_excluded,
    )


# ---------------------------------------------------------------------------
# 7. Exact Account-Delta Causal Scanner & prefix_sha256 Proof (GROUND_TRUTH §6.5)
# ---------------------------------------------------------------------------

ExactPoolState = ClmmPoolState | DlmmPoolState | CpmmPoolState


@dataclass(frozen=True)
class AccountDeltaEvent:
    """Single chronological Solana account-delta update for causal exact quoting."""

    recv_ms: int | None
    event_ms: int | None
    slot: int
    pool_state: ExactPoolState
    clock_unix_ts: int
    amount_in: int = 1_000_000
    zero_for_one: bool = True
    current_epoch: int | None = None

    def __post_init__(self) -> None:
        _require_int(self.slot, "slot", min_value=0)
        if not isinstance(self.pool_state, (ClmmPoolState, DlmmPoolState, CpmmPoolState)):
            raise TypeError("pool_state must be ClmmPoolState, DlmmPoolState, or CpmmPoolState")
        assert_not_drift(
            self.pool_state.pool_id,
            self.pool_state.venue,
            self.pool_state.program_id,
            context="AccountDeltaEvent",
        )
        _require_int(self.clock_unix_ts, "clock_unix_ts", min_value=0)
        _require_int(self.amount_in, "amount_in", min_value=1)


@dataclass(frozen=True)
class AccountDeltaDecision:
    """Causal exact-integer decision emitted on an ``AccountDeltaEvent``."""

    event_idx: int
    recv_ms: int
    event_ms: int
    slot: int
    pool_id: str
    venue: str
    amount_in: int
    amount_out: int
    accepted: bool
    reject_reason: str | None


@dataclass(frozen=True)
class AccountDeltaScanResult:
    """Chronological result of scanning ``AccountDeltaEvent`` updates."""

    total_events: int
    decisions: tuple[AccountDeltaDecision, ...]
    stale_rejections: int


def scan_account_delta_stream(
    events: Iterable[AccountDeltaEvent],
    *,
    max_age_ms: int = 2_000,
    max_skew_ms: int = 0,
    strict_order: bool = True,
) -> AccountDeltaScanResult:
    """Strictly chronological, single-pass exact-integer account-delta scanner."""
    age_lim = _require_int(max_age_ms, "max_age_ms", min_value=0)
    skew_lim = _require_int(max_skew_ms, "max_skew_ms", min_value=0)

    latest_event_ms: dict[str, int] = {}
    decisions: list[AccountDeltaDecision] = []
    stale_rejections = 0
    last_recv_ms: int | None = None
    total_events = 0

    for idx, ev in enumerate(events):
        total_events += 1
        if not isinstance(ev, AccountDeltaEvent):
            raise TypeError(f"event {idx} must be an AccountDeltaEvent")
        ps = ev.pool_state
        assert_not_drift(ps.pool_id, ps.venue, ps.program_id, context=f"account_delta_{idx}")

        if ev.recv_ms is None or ev.event_ms is None:
            stale_rejections += 1
            decisions.append(
                AccountDeltaDecision(
                    event_idx=idx,
                    recv_ms=last_recv_ms or 0,
                    event_ms=-1,
                    slot=ev.slot,
                    pool_id=ps.pool_id,
                    venue=ps.venue,
                    amount_in=ev.amount_in,
                    amount_out=0,
                    accepted=False,
                    reject_reason="missing_timestamp",
                )
            )
            continue

        now_ms = _require_int(ev.recv_ms, f"event[{idx}].recv_ms")
        ev_ms = _require_int(ev.event_ms, f"event[{idx}].event_ms")

        if last_recv_ms is not None and now_ms < last_recv_ms:
            if strict_order:
                raise ValueError(
                    f"non-chronological account-delta stream at index {idx}: recv_ms {now_ms} < {last_recv_ms}"
                )
            continue
        last_recv_ms = now_ms

        if ev_ms > now_ms + skew_lim:
            stale_rejections += 1
            decisions.append(
                AccountDeltaDecision(
                    event_idx=idx,
                    recv_ms=now_ms,
                    event_ms=ev_ms,
                    slot=ev.slot,
                    pool_id=ps.pool_id,
                    venue=ps.venue,
                    amount_in=ev.amount_in,
                    amount_out=0,
                    accepted=False,
                    reject_reason="future_timestamp",
                )
            )
            continue

        prev_ev_ms = latest_event_ms.get(ps.pool_id)
        if prev_ev_ms is not None and ev_ms < prev_ev_ms:
            continue
        latest_event_ms[ps.pool_id] = ev_ms

        if (now_ms - ev_ms) > age_lim:
            stale_rejections += 1
            decisions.append(
                AccountDeltaDecision(
                    event_idx=idx,
                    recv_ms=now_ms,
                    event_ms=ev_ms,
                    slot=ev.slot,
                    pool_id=ps.pool_id,
                    venue=ps.venue,
                    amount_in=ev.amount_in,
                    amount_out=0,
                    accepted=False,
                    reject_reason="stale_account_delta",
                )
            )
            continue

        if isinstance(ps, ClmmPoolState):
            q = quote_clmm_multi_tick(
                ps,
                ev.amount_in,
                ev.zero_for_one,
                clock_unix_ts=ev.clock_unix_ts if ps.adaptive_fee is not None else None,
                current_epoch=ev.current_epoch,
            )
            out_amt = q.amount_out
            ok = (not q.exhausted_liquidity) and out_amt > 0
            reason = None if ok else ("exhausted_liquidity" if q.exhausted_liquidity else "zero_output")
        elif isinstance(ps, DlmmPoolState):
            q = quote_dlmm_directional_bins(
                ps,
                ev.amount_in,
                ev.zero_for_one,
                clock_unix_ts=ev.clock_unix_ts,
                current_epoch=ev.current_epoch,
            )
            out_amt = q.amount_out
            ok = (not q.exhausted_liquidity) and out_amt > 0
            reason = None if ok else ("exhausted_liquidity" if q.exhausted_liquidity else "zero_output")
        else:
            q = quote_cpmm_exact(
                ps,
                ev.amount_in,
                ev.zero_for_one,
                current_epoch=ev.current_epoch,
            )
            out_amt = q.amount_out
            ok = out_amt > 0
            reason = None if ok else "zero_output"

        decisions.append(
            AccountDeltaDecision(
                event_idx=idx,
                recv_ms=now_ms,
                event_ms=ev_ms,
                slot=ev.slot,
                pool_id=ps.pool_id,
                venue=ps.venue,
                amount_in=ev.amount_in,
                amount_out=out_amt,
                accepted=ok,
                reject_reason=reason,
            )
        )

    return AccountDeltaScanResult(
        total_events=total_events,
        decisions=tuple(decisions),
        stale_rejections=stale_rejections,
    )


def _canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _encode_stream_decision(dec: StreamDecision) -> dict[str, Any]:
    return {
        "event_idx": int(dec.event_idx),
        "recv_ms": int(dec.recv_ms),
        "event_ms": int(dec.event_ms),
        "kind": dec.kind,
        "target_id": dec.target_id,
        "accepted": bool(dec.accepted),
        "expected_profit_usd": round(float(dec.expected_profit_usd), 10) + 0.0,
        "reject_reason": dec.reject_reason,
    }


def _encode_account_delta_decision(dec: AccountDeltaDecision) -> dict[str, Any]:
    return {
        "event_idx": int(dec.event_idx),
        "recv_ms": int(dec.recv_ms),
        "event_ms": int(dec.event_ms),
        "slot": int(dec.slot),
        "pool_id": dec.pool_id,
        "venue": dec.venue,
        "amount_in": int(dec.amount_in),
        "amount_out": int(dec.amount_out),
        "accepted": bool(dec.accepted),
        "reject_reason": dec.reject_reason,
    }


def _mutate_future_stream_event(ev: SolanaStreamEvent, step: int) -> SolanaStreamEvent:
    factor = 1.75 + 0.13 * ((step % 5) + 1)
    if ev.kind == "pool_update" and ev.pool is not None:
        p = ev.pool
        if p.pool_type == "cpmm":
            mut_p = SolanaPool(
                pool_id=p.pool_id,
                venue=p.venue,
                token0=p.token0,
                token1=p.token1,
                pool_type="cpmm",
                fee_bp=p.fee_bp,
                reserve0=p.reserve0 * factor,
                reserve1=p.reserve1 / factor,
            )
        else:
            mut_p = SolanaPool(
                pool_id=p.pool_id,
                venue=p.venue,
                token0=p.token0,
                token1=p.token1,
                pool_type="clmm_band",
                fee_bp=p.fee_bp,
                liquidity=p.liquidity * factor,
                sqrt_price=p.sqrt_price,
                sqrt_price_lower=p.sqrt_price_lower,
                sqrt_price_upper=p.sqrt_price_upper,
            )
        return SolanaStreamEvent(
            recv_ms=ev.recv_ms,
            event_ms=ev.event_ms,
            kind="pool_update",
            slot=ev.slot,
            pool=mut_p,
        )
    if ev.kind == "hl_l2" and ev.hl_l2 is not None:
        bids, asks = _extract_l2(ev.hl_l2)
        mut_bids = tuple((px * factor, max(1.0, sz * 0.5)) for px, sz in bids) or ((100.0 * factor, 10.0),)
        mut_asks = tuple((px * factor + 2.0, max(1.0, sz * 0.5)) for px, sz in asks) or ((102.0 * factor, 10.0),)
        return SolanaStreamEvent(
            recv_ms=ev.recv_ms,
            event_ms=ev.event_ms,
            kind="hl_l2",
            slot=ev.slot,
            coin=ev.coin,
            hl_l2=L2Book(bids=mut_bids, asks=mut_asks),
        )
    if ev.kind == "sol_spot" and ev.sol_dex_px is not None:
        return SolanaStreamEvent(
            recv_ms=ev.recv_ms,
            event_ms=ev.event_ms,
            kind="sol_spot",
            slot=ev.slot,
            coin=ev.coin,
            sol_dex_px=float(ev.sol_dex_px) * factor,
            sol_impact_bp=min(999.0, float(ev.sol_impact_bp) + 5.0),
        )
    return ev


def _mutate_future_account_delta(ev: AccountDeltaEvent, step: int) -> AccountDeltaEvent:
    ps = ev.pool_state
    mult = 2 + (step % 3)
    if isinstance(ps, CpmmPoolState):
        mut_ps: ExactPoolState = CpmmPoolState(
            pool_id=ps.pool_id,
            venue=ps.venue,
            token0=ps.token0,
            token1=ps.token1,
            reserve0=max(1, ps.reserve0 * mult),
            reserve1=max(1, ps.reserve1 // mult),
            fee_ppm=ps.fee_ppm,
            protocol_fee_ppm=ps.protocol_fee_ppm,
            creator_fee_ppm=ps.creator_fee_ppm,
            fee_mode=ps.fee_mode,
            program_id=ps.program_id,
            transfer_fee_0=ps.transfer_fee_0,
            transfer_fee_1=ps.transfer_fee_1,
        )
    elif isinstance(ps, ClmmPoolState):
        new_sqrt = min(MAX_SQRT_PRICE_X64, max(MIN_SQRT_PRICE_X64, (ps.sqrt_price_x64 * (100 + mult * 7)) // 100))
        mut_ps = ClmmPoolState(
            pool_id=ps.pool_id,
            venue=ps.venue,
            token0=ps.token0,
            token1=ps.token1,
            sqrt_price_x64=new_sqrt,
            liquidity=max(1, ps.liquidity * mult),
            tick_current=ps.tick_current,
            fee_ppm=ps.fee_ppm,
            ticks=ps.ticks,
            dynamic_fee_ppm=ps.dynamic_fee_ppm,
            adaptive_fee=ps.adaptive_fee,
            program_id=ps.program_id,
            transfer_fee_0=ps.transfer_fee_0,
            transfer_fee_1=ps.transfer_fee_1,
        )
    else:
        mut_bins = tuple(
            DlmmBin(
                bin_id=b.bin_id,
                amount_x=b.amount_x * mult,
                amount_y=max(1, b.amount_y // mult) if b.amount_y > 0 else 0,
                price_x64=(
                    max(1, (b.price_x64 * (100 + mult * 5)) // 100)
                    if b.price_x64 is not None
                    else None
                ),
            )
            for b in ps.bins
        )
        mut_ps = DlmmPoolState(
            pool_id=ps.pool_id,
            token_x=ps.token_x,
            token_y=ps.token_y,
            active_id=ps.active_id,
            bin_step=min(DLMM_MAX_BIN_STEP, ps.bin_step + mult * 5),
            base_factor=ps.base_factor + 500 * mult,
            bins=mut_bins,
            venue=ps.venue,
            base_fee_power_factor=ps.base_fee_power_factor,
            variable_fee_control=ps.variable_fee_control,
            filter_period=ps.filter_period,
            decay_period=ps.decay_period,
            reduction_factor=ps.reduction_factor,
            max_volatility_accumulator=ps.max_volatility_accumulator,
            volatility_accumulator=ps.volatility_accumulator,
            volatility_reference=ps.volatility_reference,
            index_reference=ps.index_reference,
            last_update_timestamp=ps.last_update_timestamp,
            program_id=ps.program_id,
            transfer_fee_x=ps.transfer_fee_x,
            transfer_fee_y=ps.transfer_fee_y,
        )
    return AccountDeltaEvent(
        recv_ms=ev.recv_ms,
        event_ms=ev.event_ms,
        slot=ev.slot,
        pool_state=mut_ps,
        clock_unix_ts=ev.clock_unix_ts,
        amount_in=ev.amount_in,
        zero_for_one=ev.zero_for_one,
        current_epoch=ev.current_epoch,
    )


def prove_causality_prefix_sha256(
    events: Sequence[SolanaStreamEvent] | Sequence[AccountDeltaEvent],
    *,
    cutoff_indices: Sequence[int] | None = None,
    **scan_kwargs: Any,
) -> dict[str, Any]:
    """Cryptographic ``prefix_sha256`` causality proof per ``docs/GROUND_TRUTH.md`` §6.5.

    Verifies that violently mutating OR truncating all future events strictly after
    each cutoff leaves the SHA-256 digest of all decisions at ``event_idx <= cutoff``
    bit-for-bit invariant, for both ``AccountDeltaEvent`` and ``SolanaStreamEvent``
    chronological streams.
    """
    ev_list = list(events)
    n = len(ev_list)
    if n < 2:
        raise ValueError(f"prove_causality_prefix_sha256 requires at least 2 events, got {n}")

    first = ev_list[0]
    if isinstance(first, AccountDeltaEvent):
        if not all(isinstance(e, AccountDeltaEvent) for e in ev_list):
            raise TypeError("all events must share the same event class (AccountDeltaEvent)")
        mode_tag = "account_delta"
    elif isinstance(first, SolanaStreamEvent):
        if not all(isinstance(e, SolanaStreamEvent) for e in ev_list):
            raise TypeError("all events must share the same event class (SolanaStreamEvent)")
        mode_tag = "solana_stream"
    else:
        raise TypeError(f"unsupported event type for causality proof: {type(first).__name__}")

    if cutoff_indices is None:
        raw_cuts = [0, max(0, (n // 2) - 1), n - 2]
        cuts = sorted({c for c in raw_cuts if 0 <= c <= n - 2})
    else:
        cuts = sorted({_require_int(c, "cutoff_idx", min_value=0, max_value=n - 2) for c in cutoff_indices})
        if not cuts:
            raise ValueError("cutoff_indices must be non-empty")

    def _run_and_encode(seq: Iterable[Any]) -> list[dict[str, Any]]:
        if mode_tag == "account_delta":
            res = scan_account_delta_stream(seq, **scan_kwargs)
            return [_encode_account_delta_decision(d) for d in res.decisions]
        res_s = scan_solana_stream(seq, **scan_kwargs)
        return [_encode_stream_decision(d) for d in res_s.decisions]

    base_encoded = _run_and_encode(ev_list)
    base_full_sha = hashlib.sha256(_canonical_json_bytes(base_encoded)).hexdigest()

    cutoff_reports: list[dict[str, Any]] = []
    all_passed = True

    for cut in cuts:
        base_prefix = [d for d in base_encoded if d["event_idx"] <= cut]
        base_prefix_sha = hashlib.sha256(_canonical_json_bytes(base_prefix)).hexdigest()

        if mode_tag == "account_delta":
            mutated = [
                ev_list[i] if i <= cut else _mutate_future_account_delta(ev_list[i], i)  # type: ignore[arg-type]
                for i in range(n)
            ]
        else:
            mutated = [
                ev_list[i] if i <= cut else _mutate_future_stream_event(ev_list[i], i)  # type: ignore[arg-type]
                for i in range(n)
            ]

        mut_encoded = _run_and_encode(mutated)
        mut_prefix = [d for d in mut_encoded if d["event_idx"] <= cut]
        mut_prefix_sha = hashlib.sha256(_canonical_json_bytes(mut_prefix)).hexdigest()
        mut_full_sha = hashlib.sha256(_canonical_json_bytes(mut_encoded)).hexdigest()

        trunc_encoded = _run_and_encode(iter(ev_list[: cut + 1]))
        trunc_prefix_sha = hashlib.sha256(_canonical_json_bytes(trunc_encoded)).hexdigest()

        inv_ok = (base_prefix_sha == mut_prefix_sha == trunc_prefix_sha)
        all_passed = all_passed and inv_ok
        cutoff_reports.append(
            {
                "cutoff_idx": cut,
                "prefix_decisions": len(base_prefix),
                "prefix_sha256_original": base_prefix_sha,
                "prefix_sha256_mutated_future": mut_prefix_sha,
                "prefix_sha256_truncated_future": trunc_prefix_sha,
                "invariant": inv_ok,
                "future_full_digest_changed": (mut_full_sha != base_full_sha),
            }
        )

    primary = cutoff_reports[-1]
    return {
        "schema": SCHEMA_VERSION,
        "PAPER_SHADOW_ONLY": PAPER_SHADOW_ONLY,
        "LIVE_ORDER_CAPABLE": LIVE_ORDER_CAPABLE,
        "stream_mode": mode_tag,
        "event_count": n,
        "passed": all_passed,
        "primary_cutoff_idx": primary["cutoff_idx"],
        "prefix_sha256": primary["prefix_sha256_original"],
        "prefix_sha256_16": primary["prefix_sha256_original"][:16],
        "prefix_sha256_original": primary["prefix_sha256_original"],
        "prefix_sha256_mutated_future": primary["prefix_sha256_mutated_future"],
        "prefix_sha256_truncated_future": primary["prefix_sha256_truncated_future"],
        "future_mutated_full_differs": any(r["future_full_digest_changed"] for r in cutoff_reports),
        "cutoffs": cutoff_reports,
    }


# ---------------------------------------------------------------------------
# 8. Deterministic Viewer-Safe Snapshot Export (apex.solana_arb_engine.v2)
# ---------------------------------------------------------------------------


def _mask_hex_tokens(text: str) -> str:
    """Mask any 0x-prefixed hex addresses/hashes >= 16 hex chars in free-form text."""
    if "0x" not in text and "0X" not in text:
        return text
    out: list[str] = []
    i = 0
    n = len(text)
    hex_chars = frozenset("0123456789abcdefABCDEF")
    while i < n:
        if i + 2 <= n and text[i : i + 2] in ("0x", "0X"):
            j = i + 2
            while j < n and text[j] in hex_chars:
                j += 1
            if j - (i + 2) >= 16:
                out.append(text[i : i + 6] + "..." + text[j - 4 : j])
                i = j
                continue
        out.append(text[i])
        i += 1
    return "".join(out)


def _sanitize_viewer_value(val: Any) -> Any:
    if val is None or isinstance(val, bool):
        return val
    if isinstance(val, (int, np.integer)):
        return int(val)
    if isinstance(val, Decimal):
        if not val.is_finite():
            raise ValueError(f"non-finite Decimal in snapshot: {val!r}")
        return format(val.normalize(), "f") if val != Decimal(0) else "0"
    if isinstance(val, (float, np.floating)):
        fval = float(val)
        if not math.isfinite(fval):
            raise ValueError(f"non-finite float in snapshot: {val!r}")
        return 0.0 if fval == 0.0 else fval
    if isinstance(val, str):
        return _mask_hex_tokens(val)
    if isinstance(val, (list, tuple)):
        return [_sanitize_viewer_value(v) for v in val]
    if isinstance(val, Mapping):
        clean: dict[str, Any] = {}
        for k, v in sorted(val.items(), key=lambda kv: str(kv[0])):
            ks = str(k)
            k_low = ks.lower()
            if any(m in k_low for m in _SENSITIVE_KEY_MARKERS):
                continue
            clean[ks] = _sanitize_viewer_value(v)
        return clean
    raise TypeError(f"unsupported viewer-safe snapshot value type: {type(val).__name__}")


def _serialize_quote_summary(q: ClmmQuoteResult | DlmmQuoteResult | CpmmQuoteResult) -> dict[str, Any]:
    assert_not_drift(q.pool_id, q.venue, context="viewer_snapshot_quote")
    if isinstance(q, ClmmQuoteResult):
        return {
            "protocol": "clmm_multi_tick",
            "pool_id": q.pool_id,
            "venue": q.venue,
            "token_in": q.token_in,
            "token_out": q.token_out,
            "amount_in": str(q.amount_in),
            "amount_out": str(q.amount_out),
            "fee_paid_in": str(q.fee_paid_in),
            "input_transfer_fee": str(q.input_transfer_fee),
            "output_transfer_fee": str(q.output_transfer_fee),
            "effective_fee_ppm": q.effective_fee_ppm,
            "ticks_crossed": q.ticks_crossed,
            "exhausted_liquidity": q.exhausted_liquidity,
        }
    if isinstance(q, DlmmQuoteResult):
        return {
            "protocol": "meteora_dlmm",
            "pool_id": q.pool_id,
            "venue": q.venue,
            "token_in": q.token_in,
            "token_out": q.token_out,
            "clock_unix_ts": q.clock_unix_ts,
            "amount_in": str(q.amount_in),
            "amount_out": str(q.amount_out),
            "fee_paid_in": str(q.fee_paid_in),
            "input_transfer_fee": str(q.input_transfer_fee),
            "output_transfer_fee": str(q.output_transfer_fee),
            "bins_traversed": list(q.bins_traversed),
            "ignored_opposite_bins": q.ignored_opposite_bins,
            "exhausted_liquidity": q.exhausted_liquidity,
        }
    if isinstance(q, CpmmQuoteResult):
        return {
            "protocol": "cpmm_exact",
            "pool_id": q.pool_id,
            "venue": q.venue,
            "token_in": q.token_in,
            "token_out": q.token_out,
            "fee_mode": q.fee_mode,
            "amount_in": str(q.amount_in),
            "amount_out": str(q.amount_out),
            "total_swap_fee": str(q.total_swap_fee),
            "input_transfer_fee": str(q.input_transfer_fee),
            "output_transfer_fee": str(q.output_transfer_fee),
        }
    raise TypeError(f"unsupported quote type in snapshot: {type(q).__name__}")


def _serialize_beam_route(r: BeamSearchResult) -> dict[str, Any]:
    for pid in r.pool_ids:
        assert_not_drift(pid, context="viewer_snapshot_beam_route")
    return {
        "pool_ids": list(r.pool_ids),
        "amount_in": str(r.amount_in),
        "expected_out": str(r.expected_out),
        "net_profit_units": str(r.net_profit_units),
        "bottleneck_liquidity": str(r.bottleneck_liquidity),
        "beam_width": r.beam_width,
        "slippage_bps": r.slippage_bps,
        "quotes_evaluated": r.quotes_evaluated,
        "drift_excluded": r.drift_excluded,
    }


def _serialize_prescreen(p: CyclePrescreenResult) -> dict[str, Any]:
    for pid in p.pool_ids:
        assert_not_drift(pid, context="viewer_snapshot_prescreen")
    return {
        "passed": p.passed,
        "hop_count": p.hop_count,
        "pool_ids": list(p.pool_ids),
        "spot_product": _sanitize_viewer_value(p.spot_product),
        "fee_retention": _sanitize_viewer_value(p.fee_retention),
        "net_multiplier": _sanitize_viewer_value(p.net_multiplier),
        "net_edge_bps": _sanitize_viewer_value(p.net_edge_bps),
        "reject_reason": p.reject_reason,
    }


def build_viewer_safe_snapshot(
    *,
    as_of_unix_ts: int,
    quotes: Sequence[ClmmQuoteResult | DlmmQuoteResult | CpmmQuoteResult] = (),
    beam_routes: Sequence[BeamSearchResult] = (),
    prescreens: Sequence[CyclePrescreenResult] = (),
    flash_fees: Sequence[FlashLoanFeeResult] = (),
    causality_proof: Mapping[str, Any] | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a deterministic, viewer-safe ``apex.solana_arb_engine.v2`` snapshot."""
    ts = _require_int(as_of_unix_ts, "as_of_unix_ts", min_value=0)
    flash_rows: list[dict[str, Any]] = []
    for f in flash_fees:
        if not isinstance(f, FlashLoanFeeResult):
            raise TypeError("flash_fees must contain FlashLoanFeeResult instances")
        assert_not_drift(f.provider, f.program_id, context="viewer_snapshot_flash_fee")
        flash_rows.append(
            {
                "provider": f.provider,
                "program_id": f.program_id,
                "amount_lamports": str(f.amount_lamports),
                "fee_lamports": str(f.fee_lamports),
                "effective_fee_bp": _sanitize_viewer_value(f.effective_fee_bp),
                "verified_zero_bp": f.verified_zero_bp,
            }
        )

    payload: dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "engine_id": ENGINE_ID,
        "engine_version": ENGINE_VERSION,
        "execution_mode": EXECUTION_MODE,
        "PAPER_SHADOW_ONLY": PAPER_SHADOW_ONLY,
        "LIVE_ORDER_CAPABLE": LIVE_ORDER_CAPABLE,
        "as_of_unix_ts": ts,
        "blocked_protocols": sorted(BLOCKED_DRIFT_IDENTIFIERS),
        "zero_bp_flash_providers": sorted(FLASH_LOAN_ZERO_BP_PROVIDERS),
        "quotes": [_serialize_quote_summary(q) for q in quotes],
        "beam_routes": [_serialize_beam_route(r) for r in beam_routes],
        "prescreens": [_serialize_prescreen(p) for p in prescreens],
        "flash_fees": flash_rows,
        "causality_proof": _sanitize_viewer_value(causality_proof) if causality_proof is not None else None,
        "metadata": _sanitize_viewer_value(metadata) if metadata is not None else {},
    }
    digest = hashlib.sha256(_canonical_json_bytes(payload)).hexdigest()
    payload["snapshot_sha256"] = digest
    return payload


def export_viewer_safe_snapshot_json(
    *,
    as_of_unix_ts: int,
    quotes: Sequence[ClmmQuoteResult | DlmmQuoteResult | CpmmQuoteResult] = (),
    beam_routes: Sequence[BeamSearchResult] = (),
    prescreens: Sequence[CyclePrescreenResult] = (),
    flash_fees: Sequence[FlashLoanFeeResult] = (),
    causality_proof: Mapping[str, Any] | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> str:
    """Export canonical RFC-8259 viewer-safe JSON for ``apex.solana_arb_engine.v2``."""
    snap = build_viewer_safe_snapshot(
        as_of_unix_ts=as_of_unix_ts,
        quotes=quotes,
        beam_routes=beam_routes,
        prescreens=prescreens,
        flash_fees=flash_fees,
        causality_proof=causality_proof,
        metadata=metadata,
    )
    return json.dumps(snap, sort_keys=True, separators=(",", ":"), allow_nan=False)
