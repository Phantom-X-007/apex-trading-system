"""Offline exact-Decimal flash-loan trade sizing for HyperEVM (paper / shadow only).

This module never sends, signs or builds a transaction. It sizes the opportunities
the sealed MEV kit (``mev_bot/keeper_engine.mjs``) prices with fixed grids, using
the kit's own HyperEVM parameters, so a research run can see what the grid leaves
on the table. Every result is ``dry_run_only`` and needs owner approval to act on.

Math specification
------------------
Swap legs (amounts in human token units, fee ``f`` taken on the input):

* V2 constant product, reserves ``(R_in, R_out)``:
  ``out(x) = R_out * g * x / (R_in + g * x)`` with ``g = 1 - f``.
* V3 / Algebra concentrated liquidity: contiguous or gapped tick segments
  ``[t_lo, t_hi)`` with liquidity ``L``; ``sqrtP(t) = 1.0001 ** (t / 2)``.
  token0 in: ``sqrtP' = L * sqrtP / (L + dx * sqrtP)``, ``dy = L * (sqrtP - sqrtP')``;
  token1 in: ``sqrtP' = sqrtP + dy / L``, ``dx = L * (1 / sqrtP - 1 / sqrtP')``.
  Input beyond the last segment buys nothing (it is counted as spent).

Every leg is increasing and concave in its input (the marginal rate is the current
price, which only worsens), so any composition is increasing and concave.

Flash cycle ``A -> ... -> A`` borrowing ``x`` of ``A`` from a lender with premium
``p`` (Morpho Blue 0, HyperLend 4 bp) has trade profit
``pi(x) = P_A * (out(x) - (1 + p) * x)``: concave, so it is unimodal on
``[0, U]`` with ``U = min(lender liquidity, first-leg capacity)``.

* All-V2 cycles compose to one Mobius map ``out(x) = a x / (b + c x)``
  (start ``a=b=1, c=0``; each leg ``a <- R_out g a, b <- R_in b, c <- R_in c + g a``).
  ``pi'(x) = P_A (a b / (b + c x)^2 - (1 + p))``, ``pi''(x) = -2 P_A a b c / (b + c x)^3 < 0``,
  so ``x* = (sqrt(a b / (1 + p)) - b) / c`` clipped to ``[0, U]``; profitable iff ``a / b > 1 + p``.
* Mixed V2 / V3 cycles use a deterministic Decimal golden-section search
  (``GOLDEN_ITERATIONS`` steps), then compare against both bounds.

Flash liquidation (HyperLend / Aave rules): liquidatable iff ``HF < 1``; close
factor 1.0 when ``HF < close_factor_full_hf`` (0.95) else ``close_factor_normal``
(0.50). Repaying ``t`` debt tokens seizes ``t * P_debt * (1 + bonus) / P_col``
collateral tokens, swapped back to the debt asset. Profit
``P_debt * (out(k t) - (1 + p) t)`` with ``k = P_debt (1 + bonus) / P_col`` is the
same concave form, so the optimal repay equates the marginal bonus with the
marginal swap impact, and can be far below the maximum repayable on a thin pool.

Gas and bid (owner rule 2026-11-26, mirrored from ``priorityBid()`` in wei):
``perGas = clamp(share * net / gas, floor, min(maxPerGas, maxSpend / gas, dayBudget / gas))``
with ``share`` clamped to the 0.85 hard maximum (default 0.30), lowered so the net
after the bid stays above ``min_profit_usd`` or rejected. Bundles fit inside the
HyperEVM 3,000,000-gas small block at the keeper's 9/10 safe budget (2,700,000),
with disjoint pools and daily budgets consumed in bundle order.

``mev_optimizer_digest_series`` returns one integer per independent frame for
``apex.replay_harness.prove_causality``; a malformed, stale or future-dated frame
returns ``-1``.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import MISSING, dataclass, fields
from decimal import (
    ROUND_CEILING,
    ROUND_FLOOR,
    ROUND_HALF_EVEN,
    Context,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
    localcontext,
)
from pathlib import Path
from tempfile import NamedTemporaryFile

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
SCHEMA = "apex.mev_profit_optimizer.v1"

D = Decimal
Numeric = Decimal | int | str

_CTX = Context(prec=60, rounding=ROUND_HALF_EVEN, traps=[InvalidOperation, DivisionByZero, Overflow])
_ZERO = D(0)
_ONE = D(1)
_AMOUNT_STEP = D("1e-18")
_USD_STEP = D("1e-8")
_PCT_STEP = D("1e-6")
_INPUT_MAX = D(10) ** 24
_WEI = D(10) ** 18
_GWEI = D(10) ** 9
_TICK_BASE = D("1.0001")
_ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}")
_SHA256 = re.compile(r"[0-9a-f]{64}")

# HyperEVM parameters, read from the sealed kit (mev_bot/hyperevm_common.mjs, keeper_engine.mjs).
SMALL_BLOCK_GAS_LIMIT = 3_000_000          # SMALL_BLOCK_GAS_FALLBACK
SMALL_BLOCK_SAFE_GAS = SMALL_BLOCK_GAS_LIMIT * 9 // 10   # the keeper's cap: smallBlockLimit * 9 / 10
SMALL_BLOCK_MAX_TX_GAS = 2_900_000
DEFAULT_MAX_TX_GAS = 2_500_000             # APEX_MAX_TX_GAS default
MORPHO_ZERO_FEE = "MORPHO_ZERO_FEE"
HYPERLEND_4BP = "HYPERLEND_4BP"
FLASH_PREMIUM = {MORPHO_ZERO_FEE: D("0"), HYPERLEND_4BP: D("0.0004")}
LENDER_ORDER = (MORPHO_ZERO_FEE, HYPERLEND_4BP)   # ties go to the fee-free lender
DEFAULT_BID_SHARE = D("0.30")
MAX_BID_SHARE = D("0.85")              # = keeper_engine.mjs APEX_(LIQ_)PRIORITY_BID_SHARE max (PR #488)
DEFAULT_FIXED_GRID_USD = (D(1000), D(10000), D(50000))
DEFAULT_MAX_AGE_MS = 5_000
DEFAULT_LIQUIDATION_GAS = 900_000
HOP_GAS = 150_000
BASE_CYCLE_GAS = 50_000
GOLDEN_ITERATIONS = 160
MAX_BUNDLE_CANDIDATES = 16
MAX_TICK = 887_272
V2_KIND = "V2_CONSTANT_PRODUCT"
CL_KIND = "V3_CONCENTRATED"
METHOD_AUTO = "AUTO"
METHOD_CLOSED_FORM = "CLOSED_FORM_MOBIUS"
METHOD_GOLDEN = "GOLDEN_SECTION"
_PROOF_EPS = (D("1e-12"), D("1e-9"), D("1e-6"), D("1e-3"), D("1e-1"))


# ---------------------------------------------------------------------------------------------------------------
# Public input records (dataclasses or plain mappings with the same keys)
# ---------------------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class ConstantProductPool:
    pool_id: str
    token0: str
    token1: str
    reserve0: Numeric
    reserve1: Numeric
    fee: Numeric
    observed_ms: int
    kind: str = V2_KIND


@dataclass(frozen=True)
class TickSegment:
    tick_lower: int
    tick_upper: int
    liquidity: Numeric


@dataclass(frozen=True)
class ConcentratedPoolLiquidity:
    pool_id: str
    token0: str
    token1: str
    fee: Numeric
    current_tick: int
    segments: Sequence
    observed_ms: int
    kind: str = CL_KIND


@dataclass(frozen=True)
class CycleHop:
    pool: object
    token_in: str


@dataclass(frozen=True)
class ArbCycle:
    cycle_id: str
    borrow_asset: str
    borrow_asset_price_usd: Numeric
    hops: Sequence
    gas_estimate: int | None = None


@dataclass(frozen=True)
class FlashLenderLiquidity:
    lender: str
    asset: str
    available_amount: Numeric
    observed_ms: int


@dataclass(frozen=True)
class HyperEvmGasPolicy:
    base_fee_gwei: Numeric
    hype_usd: Numeric
    observed_ms: int
    bid_share: Numeric = "0.30"
    bid_floor_gwei: Numeric = "0.01"
    max_priority_gwei: Numeric = 50_000
    max_priority_spend_usd: Numeric = 250
    daily_priority_budget_left_usd: Numeric = 250
    daily_gas_budget_left_hype: Numeric = "0.5"
    min_profit_usd: Numeric = "0.5"
    max_tx_gas: int = DEFAULT_MAX_TX_GAS
    block_gas_limit: int = SMALL_BLOCK_GAS_LIMIT
    profit_slack: Numeric = "0.3"


@dataclass(frozen=True)
class UnderwaterPosition:
    position_id: str
    borrower: str
    debt_asset: str
    debt_amount_usd: Numeric
    collateral_asset: str
    collateral_amount_usd: Numeric
    health_factor: Numeric
    liquidation_bonus_bps: Numeric
    collateral_price_usd: Numeric
    observed_ms: int
    debt_price_usd: Numeric = 1
    close_factor_normal: Numeric = "0.50"
    close_factor_full_hf: Numeric = "0.95"
    gas_estimate: int = DEFAULT_LIQUIDATION_GAS
    swap_pool: object = None


@dataclass(frozen=True)
class BundleCandidate:
    opportunity_id: str
    gas_estimate: int
    net_profit_usd: Numeric
    lender: str
    pools_touched: Sequence


# ---------------------------------------------------------------------------------------------------------------
# Validation (fail closed: bool, float, NaN, Inf, negatives, zero liquidity, stale or future clocks)
# ---------------------------------------------------------------------------------------------------------------
def _number(value: object, name: str, *, positive: bool = False, maximum: D = _INPUT_MAX, signed: bool = False) -> D:
    if isinstance(value, bool) or not isinstance(value, (Decimal, int, str)):
        raise ValueError(f"{name} must be a Decimal, int or decimal string")
    try:
        number = value if isinstance(value, Decimal) else D(value.strip() if isinstance(value, str) else value)
    except (InvalidOperation, ValueError):
        raise ValueError(f"{name} must be a finite decimal") from None
    if not number.is_finite():
        raise ValueError(f"{name} must be finite")
    if (number < 0 and not signed) or abs(number) > maximum or (positive and number == 0):
        raise ValueError(f"{name} is outside its {'positive' if positive else 'nonnegative'} range")
    return number + 0


def _integer(value: object, name: str, *, minimum: int = 0, maximum: int = 10 ** 15) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} is outside [{minimum}, {maximum}]")
    return int(value)


def _mask(text: str) -> str:
    return _ADDRESS.sub(lambda m: f"{m[0][:6]}...{m[0][-4:]}", text)


def _text(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 128:
        raise ValueError(f"{name} must be a non-empty string of at most 128 characters")
    if any(ord(ch) < 32 for ch in value):
        raise ValueError(f"{name} contains control characters")
    return _mask(value.strip())


def _clock(observed: object, name: str, now_ms: int, max_age_ms: int) -> int:
    stamp = _integer(observed, name)
    if stamp > now_ms:
        raise ValueError(f"{name} is after now_ms (lookahead)")
    if now_ms - stamp > max_age_ms:
        raise ValueError(f"{name} is stale")
    return stamp


def _coerce(obj: object, cls: type, name: str):
    if isinstance(obj, cls):
        return obj
    if isinstance(obj, Mapping):
        names = {f.name for f in fields(cls)}
        if not all(isinstance(key, str) for key in obj):
            raise ValueError(f"{name} keys must be strings")
        unknown = set(obj) - names
        if unknown:
            raise ValueError(f"{name} has unknown fields: {sorted(unknown)}")
        required = {f.name for f in fields(cls) if f.default is MISSING and f.default_factory is MISSING}
        missing = required - set(obj)
        if missing:
            raise ValueError(f"{name} is missing fields: {sorted(missing)}")
        return cls(**dict(obj))
    raise ValueError(f"{name} must be a {cls.__name__} or a mapping")


def _sequence(value: object, name: str) -> list:
    if isinstance(value, (str, bytes, Mapping)) or not isinstance(value, Iterable):
        raise ValueError(f"{name} must be a list")
    return list(value)


def _check_now(now_ms: object, max_age_ms: object) -> tuple[int, int]:
    return _integer(now_ms, "now_ms"), _integer(max_age_ms, "max_age_ms", minimum=1, maximum=86_400_000)


# ---------------------------------------------------------------------------------------------------------------
# Parsed internal pools
# ---------------------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class _V2:
    pool_id: str
    token0: str
    token1: str
    reserve0: D
    reserve1: D
    gamma: D


@dataclass(frozen=True)
class _CL:
    pool_id: str
    token0: str
    token1: str
    gamma: D
    sqrt_price: D
    segments: tuple          # ((sqrt_lower, sqrt_upper, liquidity), ...) ascending, non-overlapping


@dataclass(frozen=True)
class _Hop:
    pool: object
    zero_for_one: bool
    token_in: str
    token_out: str


def _sqrt_at_tick(tick: int) -> D:
    return _TICK_BASE ** (D(tick) / 2)


def _fee(value: object, name: str) -> D:
    fee = _number(value, name, maximum=D("0.1"))
    return _ONE - fee


def _parse_pool(obj: object, now_ms: int, max_age_ms: int):
    kind = obj.get("kind") if isinstance(obj, Mapping) else getattr(obj, "kind", None)
    if kind == V2_KIND:
        pool = _coerce(obj, ConstantProductPool, "pool")
        if pool.kind != V2_KIND:
            raise ValueError("pool kind mismatch")
        pid = _text(pool.pool_id, "pool_id")
        t0, t1 = _text(pool.token0, "token0"), _text(pool.token1, "token1")
        if t0 == t1:
            raise ValueError(f"{pid}: token0 equals token1")
        _clock(pool.observed_ms, f"{pid}.observed_ms", now_ms, max_age_ms)
        return _V2(pid, t0, t1, _number(pool.reserve0, f"{pid}.reserve0", positive=True),
                   _number(pool.reserve1, f"{pid}.reserve1", positive=True), _fee(pool.fee, f"{pid}.fee"))
    if kind == CL_KIND:
        pool = _coerce(obj, ConcentratedPoolLiquidity, "pool")
        if pool.kind != CL_KIND:
            raise ValueError("pool kind mismatch")
        pid = _text(pool.pool_id, "pool_id")
        t0, t1 = _text(pool.token0, "token0"), _text(pool.token1, "token1")
        if t0 == t1:
            raise ValueError(f"{pid}: token0 equals token1")
        _clock(pool.observed_ms, f"{pid}.observed_ms", now_ms, max_age_ms)
        tick = _integer(pool.current_tick, f"{pid}.current_tick", minimum=-MAX_TICK, maximum=MAX_TICK)
        raw = [_coerce(seg, TickSegment, f"{pid}.segment") for seg in _sequence(pool.segments, f"{pid}.segments")]
        if not raw:
            raise ValueError(f"{pid}: no liquidity segments")
        ticks = []
        for seg in raw:
            lo = _integer(seg.tick_lower, f"{pid}.tick_lower", minimum=-MAX_TICK, maximum=MAX_TICK)
            hi = _integer(seg.tick_upper, f"{pid}.tick_upper", minimum=-MAX_TICK, maximum=MAX_TICK)
            if lo >= hi:
                raise ValueError(f"{pid}: tick_lower must be below tick_upper")
            ticks.append((lo, hi, _number(seg.liquidity, f"{pid}.liquidity", positive=True)))
        ticks.sort()
        for (_, prev_hi, _), (next_lo, _, _) in zip(ticks, ticks[1:]):
            if next_lo < prev_hi:
                raise ValueError(f"{pid}: overlapping liquidity segments")
        if not ticks[0][0] <= tick <= ticks[-1][1]:
            raise ValueError(f"{pid}: current tick outside the liquidity segments")
        segments = tuple((_sqrt_at_tick(lo), _sqrt_at_tick(hi), liq) for lo, hi, liq in ticks)
        return _CL(pid, t0, t1, _fee(pool.fee, f"{pid}.fee"), _sqrt_at_tick(tick), segments)
    raise ValueError(f"pool kind must be {V2_KIND} or {CL_KIND}")


def _cl_capacity(pool: _CL, zero_for_one: bool) -> D:
    """Pre-fee input that moves the price through every segment in the swap direction."""
    sp, total = pool.sqrt_price, _ZERO
    for lo, hi, liq in pool.segments:
        if zero_for_one and lo < sp:
            total += liq * (_ONE / lo - _ONE / min(sp, hi))
        elif not zero_for_one and hi > sp:
            total += liq * (hi - max(sp, lo))
    return total / pool.gamma if pool.gamma else _ZERO


def _cl_swap(pool: _CL, amount_in: D, zero_for_one: bool) -> D:
    remaining = amount_in * pool.gamma
    sp, out = pool.sqrt_price, _ZERO
    if zero_for_one:
        for lo, hi, liq in reversed(pool.segments):
            if lo >= sp:
                continue
            top = min(sp, hi)
            cap = liq * (_ONE / lo - _ONE / top)
            if remaining <= cap:
                new = liq * top / (liq + remaining * top)
                return out + liq * (top - new)
            out += liq * (top - lo)
            remaining -= cap
            sp = lo
    else:
        for lo, hi, liq in pool.segments:
            if hi <= sp:
                continue
            bottom = max(sp, lo)
            cap = liq * (hi - bottom)
            if remaining <= cap:
                new = bottom + remaining / liq
                return out + liq * (_ONE / bottom - _ONE / new)
            out += liq * (_ONE / bottom - _ONE / hi)
            remaining -= cap
            sp = hi
    return out                  # liquidity exhausted: the rest of the input buys nothing


def _swap(hop: _Hop, amount: D) -> D:
    pool = hop.pool
    if isinstance(pool, _V2):
        r_in, r_out = (pool.reserve0, pool.reserve1) if hop.zero_for_one else (pool.reserve1, pool.reserve0)
        net = amount * pool.gamma
        return r_out * net / (r_in + net)
    return _cl_swap(pool, amount, hop.zero_for_one)


def _route_out(hops: Sequence[_Hop], amount: D) -> D:
    for hop in hops:
        amount = _swap(hop, amount)
    return amount


def _mobius(hops: Sequence[_Hop], scale: D = _ONE) -> tuple[D, D, D] | None:
    """(a, b, c) with out(scale * x) = a x / (b + c x) for an all-V2 route, else None."""
    a, b, c = scale, _ONE, _ZERO
    for hop in hops:
        pool = hop.pool
        if not isinstance(pool, _V2):
            return None
        r_in, r_out = (pool.reserve0, pool.reserve1) if hop.zero_for_one else (pool.reserve1, pool.reserve0)
        a, b, c = r_out * pool.gamma * a, r_in * b, r_in * c + pool.gamma * a
    return a, b, c


def _make_hop(pool, token_in: str) -> _Hop:
    if token_in == pool.token0:
        return _Hop(pool, True, pool.token0, pool.token1)
    if token_in == pool.token1:
        return _Hop(pool, False, pool.token1, pool.token0)
    raise ValueError(f"{pool.pool_id}: token_in {token_in} is not in the pool")


def _first_leg_capacity(hops: Sequence[_Hop], scale: D = _ONE) -> D | None:
    if not hops or isinstance(hops[0].pool, _V2):
        return None
    return _cl_capacity(hops[0].pool, hops[0].zero_for_one) / scale


@dataclass(frozen=True)
class _Cycle:
    cycle_id: str
    asset: str
    price: D
    hops: tuple
    gas: int


def _parse_cycle(obj: object, now_ms: int, max_age_ms: int) -> _Cycle:
    cycle = _coerce(obj, ArbCycle, "cycle")
    cid = _text(cycle.cycle_id, "cycle_id")
    asset = _text(cycle.borrow_asset, f"{cid}.borrow_asset")
    price = _number(cycle.borrow_asset_price_usd, f"{cid}.borrow_asset_price_usd", positive=True)
    raw = _sequence(cycle.hops, f"{cid}.hops")
    if not 2 <= len(raw) <= 4:
        raise ValueError(f"{cid}: a cycle has 2 to 4 hops")
    hops, token, seen = [], asset, set()
    for item in raw:
        hop = _coerce(item, CycleHop, f"{cid}.hop")
        pool = _parse_pool(hop.pool, now_ms, max_age_ms)
        if pool.pool_id in seen:
            raise ValueError(f"{cid}: pool {pool.pool_id} reused in one cycle")
        seen.add(pool.pool_id)
        token_in = _text(hop.token_in, f"{cid}.token_in")
        if token_in != token:
            raise ValueError(f"{cid}: hop input {token_in} does not follow {token}")
        parsed = _make_hop(pool, token_in)
        hops.append(parsed)
        token = parsed.token_out
    if token != asset:
        raise ValueError(f"{cid}: cycle does not return to {asset}")
    gas = (BASE_CYCLE_GAS + HOP_GAS * len(hops) if cycle.gas_estimate is None
           else _integer(cycle.gas_estimate, f"{cid}.gas_estimate", minimum=21_000, maximum=SMALL_BLOCK_GAS_LIMIT))
    return _Cycle(cid, asset, price, tuple(hops), gas)


def _parse_lenders(lenders: Iterable, now_ms: int, max_age_ms: int) -> dict[tuple[str, str], D]:
    book: dict[tuple[str, str], D] = {}
    for item in _sequence(lenders, "lenders"):
        row = _coerce(item, FlashLenderLiquidity, "lender")
        if row.lender not in FLASH_PREMIUM:
            raise ValueError(f"lender must be one of {LENDER_ORDER}")
        asset = _text(row.asset, "lender.asset")
        _clock(row.observed_ms, f"{row.lender}.observed_ms", now_ms, max_age_ms)
        key = (row.lender, asset)
        if key in book:
            raise ValueError(f"duplicate lender row {key}")
        book[key] = _number(row.available_amount, f"{row.lender}.available_amount")
    return book


@dataclass(frozen=True)
class _Policy:
    base_fee_gwei: D
    hype_usd: D
    bid_share: D
    bid_floor_gwei: D
    max_priority_gwei: D
    max_priority_spend_usd: D
    daily_priority_budget_left_usd: D
    daily_gas_budget_left_hype: D
    min_profit_usd: D
    max_tx_gas: int
    block_gas_limit: int
    profit_slack: D

    @property
    def safe_block_gas(self) -> int:
        return self.block_gas_limit * 9 // 10

    def gas_usd(self, gas: int) -> D:
        return D(gas) * self.base_fee_gwei / _GWEI * self.hype_usd

    def as_json(self) -> dict:
        return {f.name: getattr(self, f.name) for f in fields(self)} | {"safe_block_gas": self.safe_block_gas}


def _parse_policy(obj: object, now_ms: int, max_age_ms: int) -> _Policy:
    p = _coerce(obj, HyperEvmGasPolicy, "policy")
    _clock(p.observed_ms, "policy.observed_ms", now_ms, max_age_ms)
    share = _number(p.bid_share, "policy.bid_share", maximum=_ONE)
    floor = _number(p.bid_floor_gwei, "policy.bid_floor_gwei", maximum=D(100))
    cap = _number(p.max_priority_gwei, "policy.max_priority_gwei", maximum=D(1_000_000))
    if floor > cap:
        raise ValueError("policy.bid_floor_gwei is above policy.max_priority_gwei")
    return _Policy(
        base_fee_gwei=_number(p.base_fee_gwei, "policy.base_fee_gwei", maximum=D(1000)),
        hype_usd=_number(p.hype_usd, "policy.hype_usd", positive=True),
        bid_share=min(share, MAX_BID_SHARE),            # the 0.85 hard maximum
        bid_floor_gwei=floor, max_priority_gwei=cap,
        max_priority_spend_usd=_number(p.max_priority_spend_usd, "policy.max_priority_spend_usd"),
        daily_priority_budget_left_usd=_number(p.daily_priority_budget_left_usd, "policy.daily_priority_budget_left_usd"),
        daily_gas_budget_left_hype=_number(p.daily_gas_budget_left_hype, "policy.daily_gas_budget_left_hype"),
        min_profit_usd=_number(p.min_profit_usd, "policy.min_profit_usd", positive=True),
        max_tx_gas=_integer(p.max_tx_gas, "policy.max_tx_gas", minimum=100_000, maximum=SMALL_BLOCK_MAX_TX_GAS),
        block_gas_limit=_integer(p.block_gas_limit, "policy.block_gas_limit", minimum=100_000,
                                 maximum=SMALL_BLOCK_GAS_LIMIT),
        profit_slack=_number(p.profit_slack, "policy.profit_slack", maximum=D("0.95")),
    )


# ---------------------------------------------------------------------------------------------------------------
# Solver
# ---------------------------------------------------------------------------------------------------------------
def _floor(value: D, step: D = _AMOUNT_STEP) -> D:
    return value.quantize(step, rounding=ROUND_FLOOR)


def _usd(value: D) -> D:
    return value.quantize(_USD_STEP, rounding=ROUND_FLOOR) + 0


def _golden_max(fn: Callable[[D], D], lo: D, hi: D) -> D:
    inv_phi = (D(5).sqrt() - 1) / 2
    a, b = lo, hi
    c, d = b - inv_phi * (b - a), a + inv_phi * (b - a)
    fc, fd = fn(c), fn(d)
    for _ in range(GOLDEN_ITERATIONS):
        if fc >= fd:
            b, d, fd = d, c, fc
            c = b - inv_phi * (b - a)
            fc = fn(c)
        else:
            a, c, fc = c, d, fd
            d = a + inv_phi * (b - a)
            fd = fn(d)
    mid = (a + b) / 2
    best_x, best_f = lo, fn(lo)
    for x in (mid, hi):
        fx = fn(x)
        if fx > best_f:
            best_x, best_f = x, fx
    return best_x


class _Problem:
    """Borrow ``x`` of an asset priced ``price`` USD, receive ``out(x)`` of it back, repay ``(1 + p) x``."""

    def __init__(self, out: Callable[[D], D], price: D, mobius: tuple[D, D, D] | None, capacity: D | None):
        self.out, self.price, self.mobius, self.capacity = out, price, mobius, capacity

    def trade_profit(self, x: D, premium: D) -> D:
        return self.price * (self.out(x) - (_ONE + premium) * x)

    def solve(self, premium: D, upper: D, method: str) -> tuple[D, str]:
        if upper <= 0:
            return _ZERO, METHOD_CLOSED_FORM if self.mobius and method != METHOD_GOLDEN else METHOD_GOLDEN
        if self.mobius is not None and method != METHOD_GOLDEN:
            a, b, c = self.mobius
            if a <= b * (_ONE + premium):
                x = _ZERO
            elif c == 0:
                x = upper            # linear route (no swap): the bound binds
            else:
                x = min(upper, max(_ZERO, ((a * b / (_ONE + premium)).sqrt() - b) / c))
            used = METHOD_CLOSED_FORM
        else:
            if method == METHOD_CLOSED_FORM:
                raise ValueError("closed form needs an all-V2 route")
            x = _golden_max(lambda v: self.trade_profit(v, premium), _ZERO, upper)
            used = METHOD_GOLDEN
        x = _floor(x)
        if self.trade_profit(x, premium) <= 0:
            x = _ZERO
        return x, used

    def derivative(self, x: D, premium: D) -> D:
        if self.mobius is not None:
            a, b, c = self.mobius
            return self.price * (a * b / (b + c * x) ** 2 - (_ONE + premium))
        h = max(x, _ONE) * D("1e-20")
        lo = max(_ZERO, x - h)
        return (self.trade_profit(x + h, premium) - self.trade_profit(lo, premium)) / (x + h - lo)

    def proof(self, x: D, premium: D, upper: D) -> dict:
        f0 = self.trade_profit(x, premium)
        checks, optimal, concave = [], True, True
        for eps in _PROOF_EPS:
            h = max(x, _ONE) * eps
            minus = self.trade_profit(x - h, premium) <= f0 if x - h >= 0 else None
            plus = self.trade_profit(x + h, premium) <= f0 if x + h <= upper else None
            if minus is not None and plus is not None:
                second = (self.trade_profit(x + h, premium) + self.trade_profit(x - h, premium) - 2 * f0)
                concave = concave and second <= 0
            optimal = optimal and minus is not False and plus is not False
            checks.append({"relative_eps": eps, "minus_not_better": minus, "plus_not_better": plus})
        proof = {
            "first_derivative_usd_per_unit": self.derivative(x, premium),
            "perturbation_checks": checks,
            "perturbations_never_beat_optimum": optimal,
            "concave_second_difference": concave,
        }
        if self.mobius is not None:
            a, b, c = self.mobius
            proof["second_derivative_usd_per_unit2"] = -2 * self.price * a * b * c / (b + c * x) ** 3
            proof["marginal_rate_at_zero"] = a / b
            proof["break_even_rate"] = _ONE + premium
        return proof


def _bound_reason(x: D, bounds: Sequence[tuple[str, D]]) -> str:
    for name, value in bounds:
        if value is not None and x > 0 and x == _floor(value):
            return name
    return "INTERIOR" if x > 0 else "UNPROFITABLE_AT_ZERO"


def _min_profit_guard(trade_profit: D, gas_usd: D, policy: _Policy) -> D:
    """The keeper's on-chain floor: within slack of the simulation and never below 1.2x the gas cost."""
    return max(trade_profit * (_ONE - policy.profit_slack), gas_usd * D("1.2"))


# ---------------------------------------------------------------------------------------------------------------
# Priority bid (mirror of keeper_engine.mjs priorityBid, in integer wei)
# ---------------------------------------------------------------------------------------------------------------
def _wei_floor(usd: D, hype_usd: D) -> int:
    return int((usd / hype_usd * _WEI).to_integral_value(rounding=ROUND_FLOOR))


def _bid(net_usd: D, gas: int, policy: _Policy, priority_left_usd: D, gas_left_hype: D) -> dict:
    hype = policy.hype_usd
    base_wei = int((policy.base_fee_gwei * _GWEI).to_integral_value(rounding=ROUND_CEILING))
    reject = {"ok": False, "per_gas_wei": 0, "spend_wei": 0, "priority_bid_usd": _ZERO, "net_after_bid_usd": net_usd}
    if gas <= 0:
        return reject | {"reason": "NO_GAS_LIMIT"}
    net_wei = _wei_floor(net_usd, hype)
    min_wei = int((policy.min_profit_usd / hype * _WEI).to_integral_value(rounding=ROUND_CEILING))
    if net_wei <= min_wei:
        return reject | {"reason": "NET_AT_OR_BELOW_MIN_PROFIT_BEFORE_BID"}
    gas_left_wei = int((gas_left_hype * _WEI).to_integral_value(rounding=ROUND_FLOOR))
    if gas * base_wei > gas_left_wei:
        return reject | {"reason": "DAILY_GAS_BUDGET"}
    share_bp = int((policy.bid_share * 10_000).to_integral_value(rounding=ROUND_FLOOR))
    floor_wei = int((policy.bid_floor_gwei * _GWEI).to_integral_value(rounding=ROUND_CEILING))
    cap, cap_by = int((policy.max_priority_gwei * _GWEI).to_integral_value(rounding=ROUND_FLOOR)), "perGasCap"
    per_tx = _wei_floor(policy.max_priority_spend_usd, hype) // gas
    if per_tx < cap:
        cap, cap_by = per_tx, "perTxCap"
    budget = min(_wei_floor(priority_left_usd, hype) if priority_left_usd > 0 else 0, gas_left_wei - gas * base_wei)
    by_day = max(budget, 0) // gas
    if by_day < cap:
        cap, cap_by = by_day, "dailyBudget"
    if cap < floor_wei:
        return reject | {"reason": f"PRIORITY_CAP_BELOW_FLOOR ({cap_by})", "limited_by": cap_by}
    per, limited = net_wei * share_bp // 10_000 // gas, "share"
    if per < floor_wei:
        per, limited = floor_wei, "floor"
    if per > cap:
        per, limited = cap, cap_by
    if net_wei - per * gas <= min_wei:
        keep = (net_wei - min_wei - 1) // gas
        if keep < floor_wei:
            return reject | {"reason": "NET_AFTER_BID_AT_OR_BELOW_MIN_PROFIT"}
        per, limited = keep, "minProfit"
    spend = per * gas
    bid_usd = D(spend) / _WEI * hype
    return {"ok": True, "reason": None, "per_gas_wei": per, "spend_wei": spend, "priority_bid_usd": bid_usd,
            "net_after_bid_usd": net_usd - bid_usd, "limited_by": limited, "share_bp": share_bp,
            "gas_spend_hype": D(gas * (base_wei + per)) / _WEI}


def plan_priority_bid(net_profit_usd: Numeric, gas_limit: int, policy, *, now_ms: int,
                      max_age_ms: int = DEFAULT_MAX_AGE_MS) -> dict:
    """The owner-locked priority bid for one transaction against the policy's full daily budgets."""
    with localcontext(_CTX):
        now_ms, max_age_ms = _check_now(now_ms, max_age_ms)
        pol = _parse_policy(policy, now_ms, max_age_ms)
        net = _number(net_profit_usd, "net_profit_usd")
        gas = _integer(gas_limit, "gas_limit", minimum=1, maximum=SMALL_BLOCK_GAS_LIMIT)
        return _bid_json(_bid(net, gas, pol, pol.daily_priority_budget_left_usd, pol.daily_gas_budget_left_hype))


def _bid_json(bid: dict) -> dict:
    out = dict(bid)
    out["priority_bid_usd"] = _usd(bid["priority_bid_usd"])
    out["net_after_bid_usd"] = _usd(bid["net_after_bid_usd"])
    out.pop("gas_spend_hype", None)
    return out


# ---------------------------------------------------------------------------------------------------------------
# Arbitrage
# ---------------------------------------------------------------------------------------------------------------
def _lender_rows(asset: str, book: Mapping) -> list[tuple[str, D, D]]:
    return [(name, FLASH_PREMIUM[name], book[(name, asset)]) for name in LENDER_ORDER if (name, asset) in book]


def _cycle_result(cycle: _Cycle, book: Mapping, policy: _Policy, grid_usd: Sequence[D], method: str) -> dict:
    hops = cycle.hops
    problem = _Problem(lambda x: _route_out(hops, x), cycle.price, _mobius(hops), _first_leg_capacity(hops))
    gas_usd = policy.gas_usd(cycle.gas)
    base = {
        "cycle_id": cycle.cycle_id, "borrow_asset": cycle.asset, "hop_count": len(hops),
        "route": [{"pool_id": h.pool.pool_id, "kind": V2_KIND if isinstance(h.pool, _V2) else CL_KIND,
                   "token_in": h.token_in, "token_out": h.token_out} for h in hops],
        "pools_touched": [h.pool.pool_id for h in hops], "gas_estimate": cycle.gas,
        "gas_base_cost_usd": _usd(gas_usd), "dry_run_only": True, "requires_owner_approval": True,
    }
    lenders = _lender_rows(cycle.asset, book)
    if not lenders:
        return base | _empty_result("NO_FLASH_LIQUIDITY", gas_usd)
    per_lender, best = [], None
    for name, premium, available in lenders:
        upper = available if problem.capacity is None else min(available, problem.capacity)
        x, used = problem.solve(premium, upper, method)
        trade = problem.trade_profit(x, premium)
        row = {
            "lender": name, "flash_premium": premium, "available_amount": available, "upper_bound": _floor(upper),
            "bound": _bound_reason(x, [("LENDER_LIQUIDITY", available), ("POOL_CAPACITY", problem.capacity)]),
            "method": used, "optimal_borrow_amount": x, "trade_profit_usd": _usd(trade),
            "net_profit_before_bid_usd": _usd(trade - gas_usd), "_trade": trade, "_upper": upper,
            "_premium": premium,
        }
        per_lender.append(row)
        if best is None or trade > best["_trade"]:
            best = row
    x, premium, upper = best["optimal_borrow_amount"], best["_premium"], best["_upper"]
    out_amount = problem.out(x)
    gross = cycle.price * (out_amount - x)
    flash_fee = cycle.price * x * premium
    trade = best["_trade"]
    net_before = trade - gas_usd
    grid, best_grid = [], None
    for size in grid_usd:
        gx = _floor(size / cycle.price)
        if gx > upper:
            grid.append({"size_usd": size, "borrow_amount": gx, "status": "INFEASIBLE_ABOVE_LIQUIDITY",
                         "net_profit_before_bid_usd": None})
            continue
        g_net = problem.trade_profit(gx, premium) - gas_usd
        grid.append({"size_usd": size, "borrow_amount": gx, "status": "FEASIBLE", "net_profit_before_bid_usd": _usd(g_net)})
        best_grid = g_net if best_grid is None else max(best_grid, g_net)
    uplift = None
    if best_grid is not None and best_grid > 0:
        uplift = ((net_before - best_grid) / best_grid * 100).quantize(_PCT_STEP, rounding=ROUND_FLOOR)
    result = base | {
        "recommended_lender": best["lender"], "flash_premium": premium, "method": best["method"],
        "bound": best["bound"], "optimal_borrow_amount": x, "optimal_borrow_usd": _usd(x * cycle.price),
        "amount_out": _floor(out_amount), "gross_profit_usd": _usd(gross), "flash_fee_usd": _usd(flash_fee),
        "trade_profit_usd": _usd(trade), "net_profit_before_bid_usd": _usd(net_before),
        "fixed_grid": grid, "best_fixed_grid_net_usd": None if best_grid is None else _usd(best_grid),
        "uplift_vs_fixed_grid_pct": uplift,
        "optimality_proof": _proof_json(problem.proof(x, premium, upper)),
        "per_lender": [{k: v for k, v in row.items() if not k.startswith("_")} for row in per_lender],
    }
    return result | _execution_fields(trade, gas_usd, net_before, cycle.gas, policy)


def _empty_result(status: str, gas_usd: D) -> dict:
    return {
        "status": status, "executable": False, "recommended_lender": None, "optimal_borrow_amount": _ZERO,
        "gross_profit_usd": _ZERO, "flash_fee_usd": _ZERO, "trade_profit_usd": _ZERO,
        "net_profit_before_bid_usd": _usd(-gas_usd), "priority_bid_usd": _ZERO,
        "net_profit_after_bid_usd": _usd(-gas_usd), "priority_bid": None, "min_profit_guard_usd": None,
    }


def _execution_fields(trade: D, gas_usd: D, net_before: D, gas: int, policy: _Policy) -> dict:
    guard = _min_profit_guard(trade, gas_usd, policy)
    fields_ = {"min_profit_guard_usd": _usd(guard), "revert_if_profit_below_usd": _usd(guard)}
    if trade <= 0 or net_before <= policy.min_profit_usd or guard > trade:
        return fields_ | {"status": "UNPROFITABLE_REVERT_GUARD", "executable": False, "priority_bid": None,
                          "priority_bid_usd": _ZERO, "net_profit_after_bid_usd": _usd(net_before)}
    if gas > policy.max_tx_gas or gas > policy.safe_block_gas:
        return fields_ | {"status": "REJECTED_GAS_ABOVE_TX_CAP", "executable": False, "priority_bid": None,
                          "priority_bid_usd": _ZERO, "net_profit_after_bid_usd": _usd(net_before)}
    bid = _bid(net_before, gas, policy, policy.daily_priority_budget_left_usd, policy.daily_gas_budget_left_hype)
    if not bid["ok"]:
        return fields_ | {"status": f"REJECTED_BID_{bid['reason'].split(' ')[0]}", "executable": False,
                          "priority_bid": _bid_json(bid), "priority_bid_usd": _ZERO,
                          "net_profit_after_bid_usd": _usd(net_before)}
    return fields_ | {"status": "PROFITABLE_SIM_ONLY", "executable": True, "priority_bid": _bid_json(bid),
                      "priority_bid_usd": _usd(bid["priority_bid_usd"]),
                      "net_profit_after_bid_usd": _usd(bid["net_after_bid_usd"])}


def _fine(value: D) -> D:
    """Quantize a proof statistic to 1e-30 when it fits the 60-digit context."""
    return value.quantize(D("1e-30")) + 0 if abs(value) < D(10) ** 20 else value


def _proof_json(proof: dict) -> dict:
    out = dict(proof)
    for key in ("first_derivative_usd_per_unit", "second_derivative_usd_per_unit2", "marginal_rate_at_zero"):
        if key in out:
            out[key] = _fine(out[key])
    return out


def _grid(grid_usd: Iterable) -> tuple[D, ...]:
    sizes = tuple(_number(size, "grid size", positive=True) for size in _sequence(grid_usd, "grid_usd"))
    if not sizes:
        raise ValueError("grid_usd is empty")
    return sizes


def optimize_multi_hop_arb(cycle, *, lenders: Iterable, policy, now_ms: int, max_age_ms: int = DEFAULT_MAX_AGE_MS,
                           grid_usd: Iterable = DEFAULT_FIXED_GRID_USD, method: str = METHOD_AUTO) -> dict:
    """Optimal flash-loan size for a 2-4 hop cycle of V2 and V3/Algebra pools (closed form when all V2)."""
    if method not in (METHOD_AUTO, METHOD_CLOSED_FORM, METHOD_GOLDEN):
        raise ValueError("method must be AUTO, CLOSED_FORM_MOBIUS or GOLDEN_SECTION")
    with localcontext(_CTX):
        now_ms, max_age_ms = _check_now(now_ms, max_age_ms)
        parsed = _parse_cycle(cycle, now_ms, max_age_ms)
        return _cycle_result(parsed, _parse_lenders(lenders, now_ms, max_age_ms),
                             _parse_policy(policy, now_ms, max_age_ms), _grid(grid_usd), method)


def optimize_two_pool_arb(pool_buy, pool_sell, *, borrow_asset: str, borrow_asset_price_usd: Numeric,
                          lenders: Iterable, policy, now_ms: int, cycle_id: str | None = None,
                          gas_estimate: int | None = None, max_age_ms: int = DEFAULT_MAX_AGE_MS,
                          grid_usd: Iterable = DEFAULT_FIXED_GRID_USD, method: str = METHOD_AUTO) -> dict:
    """A -> B on ``pool_buy`` then B -> A on ``pool_sell``; exact closed form for two V2 pools."""
    with localcontext(_CTX):
        now_ms, max_age_ms = _check_now(now_ms, max_age_ms)
        first = _parse_pool(pool_buy, now_ms, max_age_ms)
        second = _parse_pool(pool_sell, now_ms, max_age_ms)
        asset = _text(borrow_asset, "borrow_asset")
        other = _make_hop(first, asset).token_out
    cycle = ArbCycle(cycle_id or f"{asset}:{first.pool_id}>{second.pool_id}", asset, borrow_asset_price_usd,
                     [CycleHop(pool_buy, asset), CycleHop(pool_sell, other)], gas_estimate)
    return optimize_multi_hop_arb(cycle, lenders=lenders, policy=policy, now_ms=now_ms, max_age_ms=max_age_ms,
                                  grid_usd=grid_usd, method=method)


def cycle_trade_profit_usd(cycle, borrow_amount: Numeric, *, lender: str, now_ms: int,
                           max_age_ms: int = DEFAULT_MAX_AGE_MS) -> D:
    """Exact trade profit (after the flash premium, before gas and bid) of borrowing ``borrow_amount``."""
    if lender not in FLASH_PREMIUM:
        raise ValueError(f"lender must be one of {LENDER_ORDER}")
    with localcontext(_CTX):
        now_ms, max_age_ms = _check_now(now_ms, max_age_ms)
        parsed = _parse_cycle(cycle, now_ms, max_age_ms)
        x = _number(borrow_amount, "borrow_amount")
        return parsed.price * (_route_out(parsed.hops, x) - (_ONE + FLASH_PREMIUM[lender]) * x)


# ---------------------------------------------------------------------------------------------------------------
# Flash liquidation
# ---------------------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class _Liquidation:
    position_id: str
    borrower: str
    debt_asset: str
    collateral_asset: str
    debt_usd: D
    collateral_usd: D
    hf: D
    bonus: D
    debt_price: D
    collateral_price: D
    close_normal: D
    close_full_hf: D
    gas: int
    hops: tuple


def _parse_liquidation(obj: object, swap_pool, now_ms: int, max_age_ms: int) -> _Liquidation:
    pos = _coerce(obj, UnderwaterPosition, "position")
    pid = _text(pos.position_id, "position_id")
    _clock(pos.observed_ms, f"{pid}.observed_ms", now_ms, max_age_ms)
    debt_asset, col_asset = _text(pos.debt_asset, "debt_asset"), _text(pos.collateral_asset, "collateral_asset")
    debt_price = _number(pos.debt_price_usd, f"{pid}.debt_price_usd", positive=True)
    col_price = _number(pos.collateral_price_usd, f"{pid}.collateral_price_usd", positive=True)
    pool_obj = swap_pool if swap_pool is not None else pos.swap_pool
    hops: tuple = ()
    if debt_asset == col_asset:
        if pool_obj is not None:
            raise ValueError(f"{pid}: same-asset liquidation takes no swap pool")
        if debt_price != col_price:
            raise ValueError(f"{pid}: same asset priced twice")
    else:
        if pool_obj is None:
            raise ValueError(f"{pid}: a swap-back pool is required")
        pool = _parse_pool(pool_obj, now_ms, max_age_ms)
        hop = _make_hop(pool, col_asset)
        if hop.token_out != debt_asset:
            raise ValueError(f"{pid}: swap pool does not pay out {debt_asset}")
        hops = (hop,)
    close_normal = _number(pos.close_factor_normal, f"{pid}.close_factor_normal", positive=True, maximum=_ONE)
    return _Liquidation(
        pid, _text(pos.borrower, "borrower"), debt_asset, col_asset,
        _number(pos.debt_amount_usd, f"{pid}.debt_amount_usd", positive=True),
        _number(pos.collateral_amount_usd, f"{pid}.collateral_amount_usd", positive=True),
        _number(pos.health_factor, f"{pid}.health_factor", positive=True, maximum=D(1000)),
        _number(pos.liquidation_bonus_bps, f"{pid}.liquidation_bonus_bps", maximum=D(5000)) / 10_000,
        debt_price, col_price, close_normal,
        _number(pos.close_factor_full_hf, f"{pid}.close_factor_full_hf", positive=True, maximum=_ONE),
        _integer(pos.gas_estimate, f"{pid}.gas_estimate", minimum=21_000, maximum=SMALL_BLOCK_GAS_LIMIT), hops,
    )


def _liquidation_result(liq: _Liquidation, book: Mapping, policy: _Policy, method: str) -> dict:
    gas_usd = policy.gas_usd(liq.gas)
    resources = [h.pool.pool_id for h in liq.hops] + [f"borrower:{liq.borrower}"]
    base = {
        "position_id": liq.position_id, "borrower": liq.borrower, "debt_asset": liq.debt_asset,
        "collateral_asset": liq.collateral_asset, "health_factor": liq.hf, "pools_touched": resources,
        "gas_estimate": liq.gas, "gas_base_cost_usd": _usd(gas_usd), "dry_run_only": True,
        "requires_owner_approval": True,
    }
    if liq.hf >= 1:
        return base | _empty_result("NOT_LIQUIDATABLE", gas_usd) | {"close_factor_applied": _ZERO,
                                                                     "max_repayable_usd": _ZERO}
    close = _ONE if liq.hf < liq.close_full_hf else liq.close_normal
    k = liq.debt_price * (_ONE + liq.bonus) / liq.collateral_price      # collateral tokens seized per debt token
    by_close = liq.debt_usd * close / liq.debt_price                     # in debt tokens
    by_collateral = liq.collateral_usd / (_ONE + liq.bonus) / liq.debt_price
    hops = liq.hops
    cap = _first_leg_capacity(hops, k)
    problem = _Problem(lambda t: _route_out(hops, k * t), liq.debt_price, _mobius(hops, k), cap)
    max_repay_tokens = min(by_close, by_collateral)
    base |= {"close_factor_applied": close, "max_repayable_usd": _usd(max_repay_tokens * liq.debt_price),
             "max_by_close_factor_usd": _usd(by_close * liq.debt_price),
             "max_by_collateral_usd": _usd(by_collateral * liq.debt_price)}
    lenders = _lender_rows(liq.debt_asset, book)
    if not lenders:
        return base | _empty_result("NO_FLASH_LIQUIDITY", gas_usd)
    per_lender, best = [], None
    for name, premium, available in lenders:
        upper = min(max_repay_tokens, available) if cap is None else min(max_repay_tokens, available, cap)
        t, used = problem.solve(premium, upper, method)
        trade = problem.trade_profit(t, premium)
        row = {"lender": name, "flash_premium": premium, "available_amount": available, "method": used,
               "bound": _bound_reason(t, [("CLOSE_FACTOR", by_close), ("COLLATERAL", by_collateral),
                                          ("LENDER_LIQUIDITY", available), ("POOL_CAPACITY", cap)]),
               "optimal_repay_debt_tokens": t, "trade_profit_usd": _usd(trade),
               "net_profit_before_bid_usd": _usd(trade - gas_usd), "_trade": trade, "_upper": upper,
               "_premium": premium}
        per_lender.append(row)
        if best is None or trade > best["_trade"]:
            best = row
    t, premium, upper, trade = best["optimal_repay_debt_tokens"], best["_premium"], best["_upper"], best["_trade"]
    upper_q = _floor(upper)
    full_trade = problem.trade_profit(upper_q, premium)
    swap_out = problem.out(t)
    net_before = trade - gas_usd
    result = base | {
        "recommended_lender": best["lender"], "flash_premium": premium, "method": best["method"],
        "bound": best["bound"], "optimal_repay_debt_tokens": t,
        "optimal_repay_amount_usd": _usd(t * liq.debt_price),
        "seized_collateral_tokens": _floor(k * t), "seized_collateral_usd": _usd(k * t * liq.collateral_price),
        "swap_out_debt_tokens": _floor(swap_out),
        "gross_profit_usd": _usd(liq.debt_price * (swap_out - t)), "flash_fee_usd": _usd(liq.debt_price * t * premium),
        "trade_profit_usd": _usd(trade), "net_profit_before_bid_usd": _usd(net_before),
        "max_feasible_repay_usd": _usd(upper_q * liq.debt_price),
        "profit_at_max_repay_usd": _usd(full_trade - gas_usd),
        "optimal_fraction_of_max_repay": (t / upper_q).quantize(_PCT_STEP, rounding=ROUND_FLOOR) if upper_q else _ZERO,
        "partial_beats_full": trade > full_trade,
        "marginal_bonus_minus_impact_usd_per_token": _fine(problem.derivative(t, premium)),
        "optimality_proof": _proof_json(problem.proof(t, premium, upper)),
        "per_lender": [{k_: v for k_, v in row.items() if not k_.startswith("_")} for row in per_lender],
    }
    return result | _execution_fields(trade, gas_usd, net_before, liq.gas, policy)


def optimize_flash_liquidation(position, *, swap_pool=None, lenders: Iterable, policy, now_ms: int,
                               max_age_ms: int = DEFAULT_MAX_AGE_MS, method: str = METHOD_AUTO) -> dict:
    """Profit-maximising repay amount for a zero-capital flash liquidation of one underwater position."""
    if method not in (METHOD_AUTO, METHOD_CLOSED_FORM, METHOD_GOLDEN):
        raise ValueError("method must be AUTO, CLOSED_FORM_MOBIUS or GOLDEN_SECTION")
    with localcontext(_CTX):
        now_ms, max_age_ms = _check_now(now_ms, max_age_ms)
        liq = _parse_liquidation(position, swap_pool, now_ms, max_age_ms)
        return _liquidation_result(liq, _parse_lenders(lenders, now_ms, max_age_ms),
                                   _parse_policy(policy, now_ms, max_age_ms), method)


def liquidation_trade_profit_usd(position, repay_debt_tokens: Numeric, *, lender: str, now_ms: int,
                                 swap_pool=None, max_age_ms: int = DEFAULT_MAX_AGE_MS) -> D:
    """Exact liquidation trade profit (swap-back value minus repay and flash premium), before gas."""
    if lender not in FLASH_PREMIUM:
        raise ValueError(f"lender must be one of {LENDER_ORDER}")
    with localcontext(_CTX):
        now_ms, max_age_ms = _check_now(now_ms, max_age_ms)
        liq = _parse_liquidation(position, swap_pool, now_ms, max_age_ms)
        t = _number(repay_debt_tokens, "repay_debt_tokens")
        k = liq.debt_price * (_ONE + liq.bonus) / liq.collateral_price
        return liq.debt_price * (_route_out(liq.hops, k * t) - (_ONE + FLASH_PREMIUM[lender]) * t)


# ---------------------------------------------------------------------------------------------------------------
# HyperEVM small-block bundle packing
# ---------------------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class _Candidate:
    opportunity_id: str
    gas: int
    net: D
    lender: str
    pools: frozenset


def _parse_candidate(obj: object) -> _Candidate:
    cand = _coerce(obj, BundleCandidate, "candidate")
    oid = _text(cand.opportunity_id, "opportunity_id")
    if cand.lender not in FLASH_PREMIUM:
        raise ValueError(f"{oid}: lender must be one of {LENDER_ORDER}")
    pools = frozenset(_text(p, f"{oid}.pools_touched") for p in _sequence(cand.pools_touched, f"{oid}.pools_touched"))
    if not pools:
        raise ValueError(f"{oid}: pools_touched is empty")
    net = _number(cand.net_profit_usd, f"{oid}.net_profit_usd", signed=True)   # a loser is rejected below
    return _Candidate(oid, _integer(cand.gas_estimate, f"{oid}.gas_estimate", minimum=21_000,
                                    maximum=10 ** 9), net, cand.lender, pools)


def _pack(cands: Sequence[_Candidate], policy: _Policy) -> tuple[D, list]:
    eligible = sorted(cands, key=lambda c: (-c.net, c.opportunity_id))
    suffix = [_ZERO] * (len(eligible) + 1)
    for i in range(len(eligible) - 1, -1, -1):
        suffix[i] = suffix[i + 1] + eligible[i].net
    best = [_ZERO, []]
    safe = policy.safe_block_gas

    def visit(i: int, gas: int, pools: frozenset, p_left: D, g_left: D, value: D, chosen: list) -> None:
        if value > best[0]:
            best[0], best[1] = value, list(chosen)
        if i == len(eligible) or value + suffix[i] <= best[0]:
            return
        cand = eligible[i]
        if gas + cand.gas <= safe and pools.isdisjoint(cand.pools):
            bid = _bid(cand.net, cand.gas, policy, p_left, g_left)
            if bid["ok"]:
                chosen.append((cand, bid))
                visit(i + 1, gas + cand.gas, pools | cand.pools, p_left - bid["priority_bid_usd"],
                      g_left - bid["gas_spend_hype"], value + bid["net_after_bid_usd"], chosen)
                chosen.pop()
        visit(i + 1, gas, pools, p_left, g_left, value, chosen)

    visit(0, 0, frozenset(), policy.daily_priority_budget_left_usd, policy.daily_gas_budget_left_hype, _ZERO, [])
    return best[0], best[1]


def _bundle(candidates: Iterable, policy: _Policy, max_candidates: int) -> dict:
    parsed = [_parse_candidate(c) for c in _sequence(candidates, "candidates")]
    ids = [c.opportunity_id for c in parsed]
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate opportunity_id")
    rows, eligible = {}, []
    for cand in sorted(parsed, key=lambda c: (-c.net, c.opportunity_id)):
        if cand.gas > policy.max_tx_gas or cand.gas > policy.safe_block_gas:
            rows[cand.opportunity_id] = {"status": "REJECTED_GAS_ABOVE_TX_CAP"}
        elif cand.net <= policy.min_profit_usd:
            rows[cand.opportunity_id] = {"status": "REJECTED_NET_AT_OR_BELOW_MIN_PROFIT"}
        else:
            solo = _bid(cand.net, cand.gas, policy, policy.daily_priority_budget_left_usd,
                        policy.daily_gas_budget_left_hype)
            if not solo["ok"]:
                rows[cand.opportunity_id] = {"status": f"REJECTED_BID_{solo['reason'].split(' ')[0]}"}
            elif len(eligible) >= max_candidates:
                rows[cand.opportunity_id] = {"status": "SKIPPED_CANDIDATE_LIMIT"}
            else:
                eligible.append(cand)
    _, chosen = _pack(eligible, policy)
    included = []
    for order, (cand, bid) in enumerate(chosen):
        rows[cand.opportunity_id] = {"status": "INCLUDED", "bundle_position": order}
        included.append({
            "opportunity_id": cand.opportunity_id, "lender": cand.lender, "gas_estimate": cand.gas,
            "pools_touched": sorted(cand.pools), "net_profit_before_bid_usd": _usd(cand.net),
            "priority_bid": _bid_json(bid), "priority_bid_usd": _usd(bid["priority_bid_usd"]),
            "net_profit_after_bid_usd": _usd(bid["net_after_bid_usd"]),
        })
    for cand in eligible:
        rows.setdefault(cand.opportunity_id, {"status": "NOT_SELECTED_CONFLICT_OR_GAS"})
    gas_used = sum(c.gas for c, _ in chosen)
    return {
        "block_gas_limit": policy.block_gas_limit, "safe_block_gas": policy.safe_block_gas,
        "gas_used": gas_used, "gas_headroom": policy.safe_block_gas - gas_used,
        "included": included,
        "total_priority_bid_usd": sum((row["priority_bid_usd"] for row in included), _ZERO),
        "total_net_profit_after_bid_usd": sum((row["net_profit_after_bid_usd"] for row in included), _ZERO),
        "candidates": [{"opportunity_id": oid} | rows[oid] for oid in sorted(rows)],
        "dry_run_only": True, "requires_owner_approval": True,
    }


def pack_hyperevm_block_bundle(candidates: Iterable, *, policy, now_ms: int, max_age_ms: int = DEFAULT_MAX_AGE_MS,
                               max_candidates: int = MAX_BUNDLE_CANDIDATES) -> dict:
    """Exact best non-conflicting bundle inside the 2,700,000-gas safe small-block budget, bids included."""
    with localcontext(_CTX):
        now_ms, max_age_ms = _check_now(now_ms, max_age_ms)
        limit = _integer(max_candidates, "max_candidates", minimum=1, maximum=MAX_BUNDLE_CANDIDATES)
        return _bundle(candidates, _parse_policy(policy, now_ms, max_age_ms), limit)


# ---------------------------------------------------------------------------------------------------------------
# Snapshot, verification, replay digest and CLI
# ---------------------------------------------------------------------------------------------------------------
def _json_decimal(value: object) -> str:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise TypeError("expected a finite Decimal")
    if not value:
        return "0"
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _canonical_json(payload: dict) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False,
                      default=_json_decimal).encode("ascii")


_SNAPSHOT_FIELDS = frozenset({
    "schema", "paper_shadow_only", "live_order_capable", "dry_run_only", "requires_owner_approval", "venue",
    "summary", "policy", "arbitrage", "liquidations", "bundle", "content_sha256",
})


def build_mev_optimizer_snapshot(*, now_ms: int, policy, lenders: Iterable, cycles: Iterable = (),
                                 liquidations: Iterable = (), max_age_ms: int = DEFAULT_MAX_AGE_MS,
                                 grid_usd: Iterable = DEFAULT_FIXED_GRID_USD) -> dict:
    """Optimise every cycle and liquidation, pack the executable ones into one block, and seal it with SHA-256."""
    with localcontext(_CTX):
        now_ms, max_age_ms = _check_now(now_ms, max_age_ms)
        pol = _parse_policy(policy, now_ms, max_age_ms)
        book = _parse_lenders(lenders, now_ms, max_age_ms)
        grid = _grid(grid_usd)
        arbs = [_cycle_result(_parse_cycle(c, now_ms, max_age_ms), book, pol, grid, METHOD_AUTO)
                for c in _sequence(cycles, "cycles")]
        liqs = [_liquidation_result(_parse_liquidation(p, None, now_ms, max_age_ms), book, pol, METHOD_AUTO)
                for p in _sequence(liquidations, "liquidations")]
        ids = [r["cycle_id"] for r in arbs] + [r["position_id"] for r in liqs]
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate cycle_id or position_id")
        candidates = [
            BundleCandidate(r.get("cycle_id") or r["position_id"], r["gas_estimate"], r["net_profit_before_bid_usd"],
                            r["recommended_lender"], r["pools_touched"])
            for r in arbs + liqs if r["executable"]
        ]
        bundle = _bundle(candidates, pol, MAX_BUNDLE_CANDIDATES)
        payload = {
            "schema": SCHEMA, "paper_shadow_only": PAPER_SHADOW_ONLY, "live_order_capable": LIVE_ORDER_CAPABLE,
            "dry_run_only": True, "requires_owner_approval": True, "venue": "HYPEREVM",
            "summary": {
                "now_ms": now_ms, "max_age_ms": max_age_ms, "cycle_count": len(arbs),
                "liquidation_count": len(liqs), "executable_count": len(candidates),
                "bundle_size": len(bundle["included"]), "bundle_gas_used": bundle["gas_used"],
                "bundle_net_profit_after_bid_usd": bundle["total_net_profit_after_bid_usd"],
            },
            "policy": pol.as_json(), "arbitrage": arbs, "liquidations": liqs, "bundle": bundle,
        }
        canonical = _canonical_json(payload)
    return json.loads(canonical) | {"content_sha256": hashlib.sha256(canonical).hexdigest()}


def _check_snapshot_json(value: object, depth: int = 0) -> None:
    if depth > 32:
        raise ValueError("snapshot nests too deeply")
    if type(value) is dict:
        for key, item in value.items():
            if type(key) is not str or _ADDRESS.search(key):
                raise ValueError("snapshot key is not a masked string")
            _check_snapshot_json(item, depth + 1)
    elif type(value) is list:
        for item in value:
            _check_snapshot_json(item, depth + 1)
    elif type(value) is str:
        if _ADDRESS.search(value):
            raise ValueError("snapshot contains an unmasked address")
    elif value is not None and type(value) not in (bool, int):
        raise ValueError("snapshot contains a noncanonical JSON value")


def verify_mev_optimizer_snapshot(snapshot: Mapping) -> bool:
    """Check schema, offline flags, privacy and the SHA-256 seal of a decoded snapshot."""
    try:
        if type(snapshot) is not dict or set(snapshot) != _SNAPSHOT_FIELDS:
            return False
        payload = dict(snapshot)
        claimed = payload.pop("content_sha256")
        if not isinstance(claimed, str) or not _SHA256.fullmatch(claimed):
            return False
        if (payload["schema"] != SCHEMA or payload["paper_shadow_only"] is not True
                or payload["live_order_capable"] is not False or payload["dry_run_only"] is not True
                or payload["requires_owner_approval"] is not True):
            return False
        _check_snapshot_json(payload)
        bundle = payload["bundle"]
        if type(bundle) is not dict or bundle.get("dry_run_only") is not True:
            return False
        for section in ("arbitrage", "liquidations"):
            rows = payload[section]
            if type(rows) is not list or not all(type(r) is dict and r.get("dry_run_only") is True for r in rows):
                return False
        return hmac.compare_digest(claimed, hashlib.sha256(_canonical_json(payload)).hexdigest())
    except (ValueError, TypeError, KeyError, RecursionError):
        return False


_FRAME_FIELDS = {"now_ms", "policy", "lenders"}
_FRAME_OPTIONAL = frozenset({"cycles", "liquidations"})


def mev_optimizer_digest_series(frames: Iterable[Mapping], *, max_age_ms: int = DEFAULT_MAX_AGE_MS) -> list[int]:
    """One integer SHA-256 per independent frame for ``prove_causality``; -1 for a malformed frame."""
    digests = []
    for frame in frames:
        try:
            if not isinstance(frame, Mapping) or not _FRAME_FIELDS <= set(frame) \
                    or set(frame) - _FRAME_FIELDS - _FRAME_OPTIONAL:
                raise ValueError("frame fields")
            snapshot = build_mev_optimizer_snapshot(
                now_ms=frame["now_ms"], policy=frame["policy"], lenders=frame["lenders"],
                cycles=frame.get("cycles", ()), liquidations=frame.get("liquidations", ()), max_age_ms=max_age_ms,
            )
            digests.append(int(snapshot["content_sha256"], 16))
        except (ValueError, TypeError, ArithmeticError):
            digests.append(-1)
    return digests


def _write_snapshot(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(mode="wb", dir=path.parent, prefix=f".{path.name}.", suffix=".tmp",
                                delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(_canonical_json(payload) + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def offline_sample_inputs(now_ms: int = 1_795_000_000_000) -> dict:
    """A deterministic sample frame: a 2-pool V2 arb, a 3-hop V3+V2 cycle and a whale liquidation."""
    seen = now_ms - 500
    cheap = ConstantProductPool("hyperswap_v2_WHYPE_USDT0", "WHYPE", "USDT0", 100_000, 3_000_000, "0.003", seen)
    rich = ConstantProductPool("kittenswap_v2_WHYPE_USDT0", "WHYPE", "USDT0", 80_000, 2_480_000, "0.003", seen)
    cl = ConcentratedPoolLiquidity(
        "0x337b56d87A6185cD46AF3Ac2cDF03CBC37070C30", "WHYPE", "USDT0", "0.0005", 34_013,
        [TickSegment(32_000, 33_500, 1_500_000), TickSegment(33_500, 34_600, 4_000_000),
         TickSegment(34_600, 36_000, 1_200_000)], seen)
    hype_btc = ConstantProductPool("prjx_v2_WHYPE_UBTC", "WHYPE", "UBTC", 90_000, 30, "0.003", seen)
    btc_usd = ConstantProductPool("prjx_v2_UBTC_USDT0", "UBTC", "USDT0", 40, 3_640_000, "0.003", seen)
    thin = ConstantProductPool("ramses_v2_WHYPE_USDT0_thin", "WHYPE", "USDT0", 10_000, 300_000, "0.003", seen)
    return {
        "now_ms": now_ms,
        "policy": HyperEvmGasPolicy(base_fee_gwei="0.5", hype_usd=30, observed_ms=seen, daily_gas_budget_left_hype=10),
        "lenders": [FlashLenderLiquidity(MORPHO_ZERO_FEE, "USDT0", 1_820_000, seen),
                    FlashLenderLiquidity(HYPERLEND_4BP, "USDT0", 5_000_000, seen),
                    FlashLenderLiquidity(MORPHO_ZERO_FEE, "WHYPE", 457_000, seen)],
        "cycles": [
            ArbCycle("two_pool_WHYPE_USDT0", "USDT0", 1, [CycleHop(cheap, "USDT0"), CycleHop(rich, "WHYPE")], 350_000),
            ArbCycle("tri_USDT0_WHYPE_UBTC", "USDT0", 1,
                     [CycleHop(cl, "USDT0"), CycleHop(hype_btc, "WHYPE"), CycleHop(btc_usd, "UBTC")], 500_000),
        ],
        "liquidations": [UnderwaterPosition(
            "whale_WHYPE_collateral", "0x" + "ab" * 20, "USDT0", 2_000_000, "WHYPE", 2_050_000, "0.97", 500,
            30, seen, swap_pool=thin)],
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write an offline HyperEVM flash-loan sizing sample (paper only)")
    parser.add_argument("--offline-sample", action="store_true", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    sample = offline_sample_inputs()
    snapshot = build_mev_optimizer_snapshot(**sample)
    if not verify_mev_optimizer_snapshot(snapshot):
        raise SystemExit("sample snapshot failed verification")
    _write_snapshot(args.out, snapshot)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
