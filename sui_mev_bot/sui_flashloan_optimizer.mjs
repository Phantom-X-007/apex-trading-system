/**
 * APEX Sui Zero-Contract Hot-Potato Flashloan, Multi-Hop & Split-Route Optimizer (Lane B).
 *
 * Strictly pure, deterministic, exact-BigInt (zero Number precision loss above 2^53),
 * zero-dependency, 100% disarmed (`LIVE_BROADCAST_CAPABLE = false`, zero network calls,
 * zero disk I/O, zero key reads):
 *
 *   1. Global Multi-Lender Hot-Potato Flashloan Selection:
 *        Evaluates ALL available zero-contract Sui flashloan lenders (`DEEPBOOK_V3` 0 bps,
 *        `CETUS_FLASH_SWAP` 0 bps, `BUCKET` 0-5 bps, `SCALLOP` / `NAVI` variable bps) across
 *        their exact live liquidity caps and picks the strictly highest net-profit lender and
 *        borrow size (never stopping at a small 0-bps lender when a deeper paid lender nets
 *        more; breaking exact ties by fee ascending, then canonical source order).
 *   2. Exact-BigInt Multi-Hop (2-4 hops) & Cross-DEX Split-Execution Solver:
 *        Tick-crossing CLMM (`Cetus` / `Turbos` / `Bluefin` / `Momentum` Q64.64 & Q64.96) +
 *        exact DeepBook V3 CLOB (`quoteDeepBookV3Clob`) + CPMM / LST conversion math, paired
 *        with a marginal-price water-filling + coordinate-ascent split optimizer that proves
 *        `splitOut >= bestSinglePoolOut` across every leg.
 *   3. Shared-Object Congestion-Aware Gas Bidding:
 *        Extends dynamic gas bidding with observed shared-object congestion floor
 *        (`congestionFloorMist`) while strictly preserving `netProfitMist >= minNetProfitMist > 0`,
 *        `projectedGrossGasMist <= maxGasBudgetMist`, and `gasPrice <= ref * maxMultiple`.
 *   4. Parallel N-16 Gas-Coin Lane Scheduler:
 *        Greedily packs maximal non-conflicting opportunities (disjoint mutable shared-object
 *        IDs and owned-object IDs) onto distinct owned gas coins in the same checkpoint while
 *        serializing overlapping shared objects into subsequent waves and honoring the 1 SUI
 *        pool gas reserve floor.
 */

import {
  DeepBookV3Error,
  MC_FEE_PPM_DENOM,
  MC_MAX_LEVELS,
  MC_Q64_ONE,
  MC_Q64_SHIFT,
  quoteDeepBookV3Clob,
} from './deepbook_v3_prescreen.mjs';
import { exactUint } from './ptb_builder.mjs';
import { normalizeSuiAddress } from './sui_bcs_ptb.mjs';
import {
  SUI_DEFAULT_MIN_COIN_BALANCE_MIST,
  SUI_DEFAULT_POOL_SIZE,
  SUI_MIN_POOL_GAS_RESERVE_MIST,
} from './gas_coin_pool_n16.mjs';

export const SCHEMA = 'apex.sui_mev_bot.flashloan_optimizer.v1';
export const LIVE_BROADCAST_CAPABLE = false;

export const BPS = 10_000n;
export const FEE_PPM_DENOM = MC_FEE_PPM_DENOM; // 1_000_000n
export const WAD = 1_000_000_000_000_000_000n; // 1e18
export const RAY = 1_000_000_000_000_000_000_000_000_000n; // 1e27
export const Q64_SHIFT = MC_Q64_SHIFT; // 64n
export const Q64_ONE = MC_Q64_ONE; // 2^64
export const Q96_SHIFT = 96n;
export const Q96_ONE = 1n << Q96_SHIFT;
export const U64_MAX = (1n << 64n) - 1n;
export const U128_MAX = (1n << 128n) - 1n;

// Exact Sui CLMM (Cetus / Turbos / Bluefin) Q64.64 sqrt price bounds & EVM-style Q64.96 bounds.
export const MIN_SQRT_PRICE_X64 = 4_295_048_016n;
export const MAX_SQRT_PRICE_X64 = 79_226_673_515_401_279_992_447_579_055n;
export const MIN_SQRT_PRICE_X96 = 4_295_128_739n;
export const MAX_SQRT_PRICE_X96 = 170_141_183_460_469_231_731_687_303_715_884_105_727n;

const MAX_TICKS = 1_024;
const MAX_HOPS = 4;
const GOLDEN_NUM = 618_033_988_749n;
const GOLDEN_DEN = 1_000_000_000_000n;
const SEARCH_BRUTE_WIDTH = 8n;
// Golden-section always runs until the bracket is at most SEARCH_BRUTE_WIDTH wide (never a per-unit scan of a huge
// range). Each step keeps <= max(0.618 w, w / 2 + 1) of the bracket, so 200 steps close any width below 2^138.
const MAX_GOLDEN_ITERS = 200;

export const SUI_FLASHLOAN_LENDERS = Object.freeze({
  DEEPBOOK_V3: Object.freeze({
    source: 'DEEPBOOK_V3',
    order: 0,
    defaultFeeBps: 0n,
    protocol: 'deepbook_v3',
    zeroContract: true,
    receiptPattern: 'borrow_flashloan_*/return_flashloan_*',
  }),
  CETUS_FLASH_SWAP: Object.freeze({
    source: 'CETUS_FLASH_SWAP',
    order: 1,
    defaultFeeBps: null, // Cetus flash_swap pays pool swap fee; caller must supply explicit positive feeBps/feePpm
    requiresExplicitPositiveFee: true,
    requiresPoolDisjointFromRoute: true,
    protocol: 'cetus',
    zeroContract: true,
    receiptPattern: 'flash_swap/repay_flash_swap',
  }),
  BUCKET: Object.freeze({
    source: 'BUCKET',
    order: 2,
    defaultFeeBps: 5n,
    protocol: 'bucket_v2',
    zeroContract: true,
    receiptPattern: 'flash_borrow/flash_repay',
  }),
  SCALLOP: Object.freeze({
    source: 'SCALLOP',
    order: 3,
    defaultFeeBps: 9n,
    protocol: 'scallop',
    zeroContract: true,
    receiptPattern: 'borrow_flash_loan/repay_flash_loan',
  }),
  NAVI: Object.freeze({
    source: 'NAVI',
    order: 4,
    defaultFeeBps: 6n,
    protocol: 'navi',
    zeroContract: true,
    receiptPattern: 'flash_loan_with_ctx/flash_repay_with_ctx',
  }),
});

const LENDER_ALIASES = Object.freeze({
  deepbook: 'DEEPBOOK_V3',
  deepbook_v3: 'DEEPBOOK_V3',
  cetus: 'CETUS_FLASH_SWAP',
  cetus_flash: 'CETUS_FLASH_SWAP',
  cetus_flash_swap: 'CETUS_FLASH_SWAP',
  bucket: 'BUCKET',
  bucket_v2: 'BUCKET',
  scallop: 'SCALLOP',
  navi: 'NAVI',
});

export class SuiFlashloanOptimizerError extends Error {
  constructor(code, message) {
    super(`[${code}] ${message}`);
    this.name = 'SuiFlashloanOptimizerError';
    this.code = code;
  }
}

// -----------------------------------------------------------------------------
// Exact BigInt Math Utilities (Zero Float / Zero Number Precision Loss)
// -----------------------------------------------------------------------------

export function ceilDiv(a, b) {
  if (typeof a !== 'bigint' || typeof b !== 'bigint' || a < 0n || b <= 0n) {
    throw new SuiFlashloanOptimizerError('INVALID_DIV', 'ceilDiv requires BigInt a >= 0 and b > 0');
  }
  return a === 0n ? 0n : (a + b - 1n) / b;
}

const ISQRT_FLOAT_LIMIT = 1n << 1000n;

export function isqrt(n) {
  if (typeof n !== 'bigint' || n < 0n) {
    throw new SuiFlashloanOptimizerError('INVALID_SQRT', 'isqrt requires non-negative BigInt');
  }
  if (n < 2n) return n;
  // Newton from a seed at or above the root. Below 2^1000 the seed is a float estimate nudged up past its rounding
  // error (2 or 3 exact iterations instead of ~8 from a power of two); the result is the same exact floor.
  let x = n < ISQRT_FLOAT_LIMIT
    ? BigInt(Math.ceil(Math.sqrt(Number(n)) * 1.000000001)) + 1n
    : 1n << (BigInt(n.toString(2).length + 1) >> 1n);
  while (true) {
    const y = (x + n / x) >> 1n;
    if (y >= x) return x;
    x = y;
  }
}

export function minBig(a, b) {
  return a < b ? a : b;
}

export function maxBig(a, b) {
  return a > b ? a : b;
}

export function toExactBigInt(value, label, { min = 0n, max = null, allowNegative = false } = {}) {
  let n;
  if (typeof value === 'bigint') {
    n = value;
  } else if (typeof value === 'string') {
    const trimmed = value.trim();
    const re = allowNegative ? /^-?[0-9]{1,78}$/ : /^[0-9]{1,78}$/;
    if (!re.test(trimmed)) {
      throw new SuiFlashloanOptimizerError('INVALID_BIGINT', `Invalid ${label}`);
    }
    n = BigInt(trimmed);
  } else if (typeof value === 'number') {
    if (!Number.isSafeInteger(value)) {
      throw new SuiFlashloanOptimizerError('UNSAFE_NUMBER', `${label} must be BigInt, decimal string, or safe integer`);
    }
    n = BigInt(value);
  } else {
    throw new SuiFlashloanOptimizerError('INVALID_BIGINT', `Invalid ${label}`);
  }
  if (min !== null && n < min) {
    throw new SuiFlashloanOptimizerError('OUT_OF_RANGE', `${label} below minimum`);
  }
  if (max !== null && n > max) {
    throw new SuiFlashloanOptimizerError('OUT_OF_RANGE', `${label} above maximum`);
  }
  return n;
}

function normalizeObjectId(raw, label = 'objectId') {
  if (typeof raw !== 'string' || raw.trim().length === 0) {
    throw new SuiFlashloanOptimizerError('INVALID_OBJECT_ID', `${label} must be a non-empty string`);
  }
  const s = raw.trim();
  if (/^0x[0-9a-fA-F]{1,64}$/.test(s)) {
    return normalizeSuiAddress(s);
  }
  return s;
}

function resolveFeePpm(spec, defaultFeePpm = 0n) {
  if (spec?.feePpm !== undefined && spec?.feePpm !== null) {
    return toExactBigInt(spec.feePpm, 'feePpm', { min: 0n, max: FEE_PPM_DENOM - 1n });
  }
  if (spec?.fee_ppm !== undefined && spec?.fee_ppm !== null) {
    return toExactBigInt(spec.fee_ppm, 'fee_ppm', { min: 0n, max: FEE_PPM_DENOM - 1n });
  }
  if (spec?.feeBps !== undefined && spec?.feeBps !== null) {
    return toExactBigInt(spec.feeBps, 'feeBps', { min: 0n, max: BPS - 1n }) * 100n;
  }
  if (spec?.fee_bps !== undefined && spec?.fee_bps !== null) {
    return toExactBigInt(spec.fee_bps, 'fee_bps', { min: 0n, max: BPS - 1n }) * 100n;
  }
  return defaultFeePpm;
}

// -----------------------------------------------------------------------------
// 1. Exact-BigInt Sui CLMM (Cetus / Turbos / Bluefin / Momentum) Tick-Crossing Math
// -----------------------------------------------------------------------------

function clmmPriceConfig(pool) {
  const isQ96 = (pool.sqrtPriceX96 !== undefined && pool.sqrtPriceX96 !== null) || pool.priceShift === 96 || pool.priceShift === 96n;
  if (isQ96) {
    return {
      shift: Q96_SHIFT,
      q: Q96_ONE,
      minSqrt: MIN_SQRT_PRICE_X96,
      maxSqrt: MAX_SQRT_PRICE_X96,
      rawPrice: pool.sqrtPriceX96 ?? pool.sqrtPrice,
      rawLimit: pool.sqrtPriceLimitX96 ?? pool.sqrtPriceLimit,
    };
  }
  return {
    shift: Q64_SHIFT,
    q: Q64_ONE,
    minSqrt: MIN_SQRT_PRICE_X64,
    maxSqrt: MAX_SQRT_PRICE_X64,
    rawPrice: pool.sqrtPriceX64 ?? pool.sqrtPrice,
    rawLimit: pool.sqrtPriceLimitX64 ?? pool.sqrtPriceLimit,
  };
}

function normalizeClmmPool(rawPool) {
  if (!rawPool || typeof rawPool !== 'object') {
    throw new SuiFlashloanOptimizerError('CLMM_INVALID_POOL', 'CLMM pool must be an object');
  }
  const aToB = rawPool.aToB ?? rawPool.zeroForOne ?? rawPool.zero_for_one;
  if (typeof aToB !== 'boolean') {
    throw new SuiFlashloanOptimizerError('CLMM_INVALID_DIRECTION', 'CLMM pool requires boolean aToB / zeroForOne');
  }
  const cfg = clmmPriceConfig(rawPool);
  const sqrtPrice = toExactBigInt(cfg.rawPrice, 'sqrtPrice', { min: cfg.minSqrt, max: cfg.maxSqrt });
  const sqrtPriceLimit = cfg.rawLimit !== undefined && cfg.rawLimit !== null
    ? toExactBigInt(cfg.rawLimit, 'sqrtPriceLimit', { min: cfg.minSqrt, max: cfg.maxSqrt })
    : (aToB ? cfg.minSqrt : cfg.maxSqrt);
  if (aToB ? sqrtPriceLimit >= sqrtPrice : sqrtPriceLimit <= sqrtPrice) {
    throw new SuiFlashloanOptimizerError('CLMM_INVALID_LIMIT', 'sqrtPriceLimit must lie strictly in swap direction');
  }
  const liquidity = toExactBigInt(rawPool.liquidity ?? 0n, 'liquidity', { min: 0n, max: U128_MAX });
  const feePpm = resolveFeePpm(rawPool, 0n);
  const rawTicks = rawPool.ticks ?? [];
  if (!Array.isArray(rawTicks) || rawTicks.length > MAX_TICKS) {
    throw new SuiFlashloanOptimizerError('CLMM_INVALID_TICKS', `CLMM ticks must be an array with <= ${MAX_TICKS} entries`);
  }
  const ticks = [];
  let prev = sqrtPrice;
  for (let i = 0; i < rawTicks.length; i += 1) {
    const t = rawTicks[i];
    if (!t || typeof t !== 'object') {
      throw new SuiFlashloanOptimizerError('CLMM_INVALID_TICK', `ticks[${i}] must be an object`);
    }
    const rawTickPrice = cfg.shift === Q96_SHIFT
      ? (t.sqrtPriceX96 ?? t.sqrtPrice)
      : (t.sqrtPriceX64 ?? t.sqrtPrice);
    const tickSqrt = toExactBigInt(rawTickPrice, `ticks[${i}].sqrtPrice`, { min: cfg.minSqrt, max: cfg.maxSqrt });
    const ordered = aToB ? (i === 0 ? tickSqrt <= prev : tickSqrt < prev) : tickSqrt > prev;
    if (!ordered) {
      throw new SuiFlashloanOptimizerError('CLMM_UNORDERED_TICKS', 'CLMM ticks must run strictly in swap direction');
    }
    const liquidityNet = toExactBigInt(t.liquidityNet ?? t.liquidity_net ?? 0n, `ticks[${i}].liquidityNet`, {
      min: -U128_MAX,
      max: U128_MAX,
      allowNegative: true,
    });
    prev = tickSqrt;
    ticks.push({ sqrtPrice: tickSqrt, liquidityNet });
  }
  return {
    _normalizedClmm: true,
    kind: 'clmm',
    venue: String(rawPool.venue ?? 'cetus').toLowerCase(),
    poolId: rawPool.poolId ?? rawPool.objectId ?? rawPool.id ?? null,
    aToB,
    sqrtPrice,
    sqrtPriceLimit,
    liquidity,
    feePpm,
    ticks,
    shift: cfg.shift,
    q: cfg.q,
    minSqrt: cfg.minSqrt,
    maxSqrt: cfg.maxSqrt,
  };
}

function clmmDeltaA(lo, hi, liquidity, q, roundUp) {
  if (lo === hi || liquidity === 0n) return 0n;
  const num = liquidity * (hi - lo) * q;
  const den = hi * lo;
  return roundUp ? ceilDiv(num, den) : num / den;
}

function clmmDeltaB(lo, hi, liquidity, shift, q, roundUp) {
  if (lo === hi || liquidity === 0n) return 0n;
  const num = liquidity * (hi - lo);
  return roundUp ? ceilDiv(num, q) : (num >> shift);
}

function clmmNextSqrtFromInput(s, liquidity, netIn, aToB, q) {
  if (netIn === 0n) return s;
  if (aToB) {
    const lq = liquidity * q;
    return ceilDiv(lq * s, lq + netIn * s);
  }
  return s + (netIn * q) / liquidity;
}

function clmmCrossLiquidity(liquidity, liquidityNet, aToB) {
  const next = aToB ? liquidity - liquidityNet : liquidity + liquidityNet;
  if (next < 0n || next > U128_MAX) {
    throw new SuiFlashloanOptimizerError('CLMM_LIQUIDITY_OUT_OF_RANGE', 'Tick crossing drove liquidity out of [0, u128::MAX]');
  }
  return next;
}

function clmmMarginalRayAt(sqrtPrice, feePpm, aToB, q) {
  const alphaNum = FEE_PPM_DENOM - feePpm;
  if (alphaNum <= 0n || sqrtPrice <= 0n) return 0n;
  if (aToB) {
    return (alphaNum * sqrtPrice * sqrtPrice * RAY) / (FEE_PPM_DENOM * q * q);
  }
  return (alphaNum * q * q * RAY) / (FEE_PPM_DENOM * sqrtPrice * sqrtPrice);
}

function quoteNormalizedClmm(input, pool) {
  if (input === 0n) {
    return Object.freeze({
      ok: true,
      kind: 'clmm',
      venue: pool.venue,
      poolId: pool.poolId,
      amountInUsed: 0n,
      fee: 0n,
      amountOut: 0n,
      sqrtPriceEnd: pool.sqrtPrice,
      liquidityEnd: pool.liquidity,
      ticksCrossed: 0,
      exhausted: false,
      marginalPriceRay: clmmMarginalRayAt(pool.sqrtPrice, pool.feePpm, pool.aToB, pool.q),
    });
  }

  let s = pool.sqrtPrice;
  let liquidity = pool.liquidity;
  let remaining = input;
  let used = 0n;
  let totalFee = 0n;
  let totalOut = 0n;
  let tickIdx = 0;
  let zeroLiquidityStuck = false;
  const alphaNum = FEE_PPM_DENOM - pool.feePpm;

  while (remaining > 0n && s !== pool.sqrtPriceLimit) {
    const rawTick = tickIdx < pool.ticks.length ? pool.ticks[tickIdx] : null;
    const tick = rawTick && (pool.aToB
      ? rawTick.sqrtPrice >= pool.sqrtPriceLimit
      : rawTick.sqrtPrice <= pool.sqrtPriceLimit)
      ? rawTick
      : null;
    const target = tick ? tick.sqrtPrice : pool.sqrtPriceLimit;

    if (target !== s && liquidity === 0n) {
      if (!tick) {
        zeroLiquidityStuck = true;
        break;
      }
      s = target;
    } else if (target !== s) {
      const lessFee = (remaining * alphaNum) / FEE_PPM_DENOM;
      if (lessFee === 0n) break;
      const toTarget = pool.aToB
        ? clmmDeltaA(target, s, liquidity, pool.q, true)
        : clmmDeltaB(s, target, liquidity, pool.shift, pool.q, true);

      let next;
      let stepIn;
      let stepFee;
      if (lessFee >= toTarget) {
        next = target;
        stepIn = toTarget;
        stepFee = pool.feePpm === 0n ? 0n : ceilDiv(stepIn * pool.feePpm, alphaNum);
      } else {
        const rawNext = clmmNextSqrtFromInput(s, liquidity, lessFee, pool.aToB, pool.q);
        const loBound = pool.aToB ? target : s;
        const hiBound = pool.aToB ? s : target;
        next = rawNext < loBound ? loBound : (rawNext > hiBound ? hiBound : rawNext);
        if (next === s) {
          // Remaining input is sub-1-ULP dust unable to move sqrtPrice or yield output.
          break;
        }
        stepIn = pool.aToB
          ? clmmDeltaA(next, s, liquidity, pool.q, true)
          : clmmDeltaB(s, next, liquidity, pool.shift, pool.q, true);
        if (stepIn > remaining) {
          stepIn = remaining;
          stepFee = 0n;
        } else {
          stepFee = remaining - stepIn;
        }
      }

      const stepOut = pool.aToB
        ? clmmDeltaB(next, s, liquidity, pool.shift, pool.q, false)
        : clmmDeltaA(s, next, liquidity, pool.q, false);

      const spent = stepIn + stepFee;
      if (spent > remaining) {
        throw new SuiFlashloanOptimizerError('CLMM_INVARIANT_FAILED', 'Step input + fee exceeded remaining');
      }
      remaining -= spent;
      used += spent;
      totalFee += stepFee;
      totalOut += stepOut;
      s = next;
    }

    if (tick && s === target) {
      liquidity = clmmCrossLiquidity(liquidity, tick.liquidityNet, pool.aToB);
      tickIdx += 1;
    }
  }

  const exhausted = zeroLiquidityStuck || (remaining > 0n && s === pool.sqrtPriceLimit);
  return Object.freeze({
    ok: true,
    kind: 'clmm',
    venue: pool.venue,
    poolId: pool.poolId,
    amountInUsed: used,
    fee: totalFee,
    amountOut: totalOut,
    sqrtPriceEnd: s,
    liquidityEnd: liquidity,
    ticksCrossed: tickIdx,
    exhausted,
    marginalPriceRay: liquidity > 0n && !exhausted
      ? clmmMarginalRayAt(s, pool.feePpm, pool.aToB, pool.q)
      : 0n,
  });
}

/**
 * Exact-BigInt multi-tick Sui CLMM swap quote (Cetus / Turbos / Bluefin / Momentum).
 * Outputs round down (floor); required inputs and fees round up (ceil).
 */
export function quoteSuiClmmSwap(amountIn, rawPool) {
  const input = toExactBigInt(amountIn, 'amountIn', { min: 0n });
  const pool = rawPool?._normalizedClmm === true ? rawPool : normalizeClmmPool(rawPool);
  return quoteNormalizedClmm(input, pool);
}

// -----------------------------------------------------------------------------
// 2. Unified Sui Pool Quoter (CLMM + DeepBook V3 CLOB + CPMM + Linear/LST)
// -----------------------------------------------------------------------------

function detectPoolKind(pool) {
  if (!pool || typeof pool !== 'object') {
    throw new SuiFlashloanOptimizerError('INVALID_POOL', 'Pool must be an object');
  }
  if (typeof pool.quote === 'function' && !pool.kind) return 'custom';
  const rawKind = typeof pool.kind === 'string' ? pool.kind.toLowerCase() : '';
  if (rawKind === 'clmm' || rawKind === 'clob' || rawKind === 'cpmm' || rawKind === 'linear' || rawKind === 'lst' || rawKind === 'custom') {
    return rawKind;
  }
  if (pool.sqrtPriceX64 !== undefined || pool.sqrtPriceX96 !== undefined || pool.sqrtPrice !== undefined) return 'clmm';
  if (Array.isArray(pool.levels) || String(pool.venue ?? '').toLowerCase() === 'deepbook_v3') return 'clob';
  if (pool.reserveIn !== undefined && pool.reserveOut !== undefined) return 'cpmm';
  if (pool.rateNum !== undefined && pool.rateDen !== undefined) return 'linear';
  throw new SuiFlashloanOptimizerError('UNSUPPORTED_POOL', 'Cannot determine Sui pool kind');
}

export function quoteSuiPoolSwap(pool, amountIn, { failSoft = false } = {}) {
  const input = toExactBigInt(amountIn, 'amountIn', { min: 0n });
  const kind = detectPoolKind(pool);
  const venue = String(pool.venue ?? (kind === 'clob' ? 'deepbook_v3' : kind)).toLowerCase();
  const poolId = pool.poolId ?? pool.objectId ?? pool.id ?? null;

  if (kind === 'clmm') {
    return quoteSuiClmmSwap(input, pool);
  }

  if (kind === 'clob') {
    try {
      const q = quoteDeepBookV3Clob(input, pool);
      const feePpm = toExactBigInt(pool.takerFeePpm ?? pool.taker_fee_ppm ?? 0n, 'takerFeePpm', { min: 0n, max: FEE_PPM_DENOM - 1n });
      const alphaNum = FEE_PPM_DENOM - feePpm;
      const sellBase = Boolean(pool.sellBase ?? pool.sell_base);
      const lastP = q.lastPriceQ64;
      const marginalPriceRay = !q.bookExhausted && lastP > 0n
        ? (sellBase
          ? (alphaNum * lastP * RAY) / (FEE_PPM_DENOM * Q64_ONE)
          : (alphaNum * Q64_ONE * RAY) / (FEE_PPM_DENOM * lastP))
        : 0n;
      return Object.freeze({
        ok: true,
        kind: 'clob',
        venue,
        poolId,
        amountInUsed: q.amountInUsed,
        fee: q.fee,
        amountOut: q.amountOut,
        levelsUsed: q.levelsUsed,
        lastPriceQ64: q.lastPriceQ64,
        baseFilledTotal: q.baseFilledTotal,
        exhausted: q.bookExhausted,
        marginalPriceRay,
      });
    } catch (err) {
      if (failSoft && err instanceof DeepBookV3Error &&
          (err.code === 'DEEPBOOK_BELOW_MIN_SIZE' || err.code === 'DEEPBOOK_LOT_SIZE_DUST_ABORT')) {
        return Object.freeze({
          ok: false,
          kind: 'clob',
          venue,
          poolId,
          reason: err.code,
          amountInUsed: 0n,
          fee: 0n,
          amountOut: 0n,
          exhausted: false,
          marginalPriceRay: 0n,
        });
      }
      throw err;
    }
  }

  if (kind === 'cpmm') {
    const reserveIn = toExactBigInt(pool.reserveIn, 'reserveIn', { min: 1n });
    const reserveOut = toExactBigInt(pool.reserveOut, 'reserveOut', { min: 1n });
    const feePpm = resolveFeePpm(pool, 0n);
    const alphaNum = FEE_PPM_DENOM - feePpm;
    if (input === 0n) {
      return Object.freeze({
        ok: true,
        kind: 'cpmm',
        venue,
        poolId,
        amountInUsed: 0n,
        fee: 0n,
        amountOut: 0n,
        exhausted: false,
        marginalPriceRay: (alphaNum * reserveOut * RAY) / (FEE_PPM_DENOM * reserveIn),
      });
    }
    const effIn = (input * alphaNum) / FEE_PPM_DENOM;
    const fee = input - effIn;
    const amountOut = (effIn * reserveOut) / (reserveIn + effIn);
    const newIn = reserveIn + effIn;
    const newOut = reserveOut - amountOut;
    const marginalPriceRay = newOut > 0n
      ? (alphaNum * newOut * RAY) / (FEE_PPM_DENOM * newIn)
      : 0n;
    return Object.freeze({
      ok: true,
      kind: 'cpmm',
      venue,
      poolId,
      amountInUsed: input,
      fee,
      amountOut,
      exhausted: false,
      marginalPriceRay,
    });
  }

  if (kind === 'linear' || kind === 'lst') {
    const rateNum = toExactBigInt(pool.rateNum, 'rateNum', { min: 1n });
    const rateDen = toExactBigInt(pool.rateDen, 'rateDen', { min: 1n });
    const feePpm = resolveFeePpm(pool, 0n);
    const alphaNum = FEE_PPM_DENOM - feePpm;
    const cap = pool.maxIn !== undefined && pool.maxIn !== null
      ? toExactBigInt(pool.maxIn, 'maxIn', { min: 0n })
      : (pool.liquidityCap !== undefined && pool.liquidityCap !== null
        ? toExactBigInt(pool.liquidityCap, 'liquidityCap', { min: 0n })
        : null);
    const used = cap !== null && input > cap ? cap : input;
    const exhausted = cap !== null && input > cap;
    const effIn = (used * alphaNum) / FEE_PPM_DENOM;
    const fee = used - effIn;
    const amountOut = (effIn * rateNum) / rateDen;
    const marginalPriceRay = exhausted
      ? 0n
      : (alphaNum * rateNum * RAY) / (FEE_PPM_DENOM * rateDen);
    return Object.freeze({
      ok: true,
      kind,
      venue,
      poolId,
      amountInUsed: used,
      fee,
      amountOut,
      exhausted,
      marginalPriceRay,
    });
  }

  // Custom quote function
  const raw = pool.quote(input);
  if (typeof raw === 'bigint') {
    return Object.freeze({
      ok: raw >= 0n,
      kind: 'custom',
      venue,
      poolId,
      amountInUsed: input,
      fee: 0n,
      amountOut: raw,
      exhausted: false,
      marginalPriceRay: 0n,
    });
  }
  if (raw && typeof raw === 'object') {
    const amountOut = toExactBigInt(raw.amountOut ?? 0n, 'custom.amountOut', { min: 0n });
    const amountInUsed = raw.amountInUsed !== undefined
      ? toExactBigInt(raw.amountInUsed, 'custom.amountInUsed', { min: 0n })
      : input;
    return Object.freeze({
      ok: raw.ok !== false,
      kind: 'custom',
      venue,
      poolId,
      amountInUsed,
      fee: raw.fee !== undefined ? toExactBigInt(raw.fee, 'custom.fee', { min: 0n }) : 0n,
      amountOut,
      exhausted: raw.exhausted === true,
      marginalPriceRay: raw.marginalPriceRay !== undefined
        ? toExactBigInt(raw.marginalPriceRay, 'custom.marginalPriceRay', { min: 0n })
        : 0n,
    });
  }
  throw new SuiFlashloanOptimizerError('CUSTOM_QUOTE_INVALID', 'Custom pool quote returned invalid value');
}

// -----------------------------------------------------------------------------
// 3. Water-Filling Cross-DEX Split-Execution Optimizer (Exact BigInt)
// -----------------------------------------------------------------------------

function poolInitialMarginalRay(pool) {
  const kind = detectPoolKind(pool);
  if (kind === 'clmm') {
    const p = pool._normalizedClmm === true ? pool : normalizeClmmPool(pool);
    if (p.liquidity > 0n) return clmmMarginalRayAt(p.sqrtPrice, p.feePpm, p.aToB, p.q);
    // Zero-liquidity gap at start: inspect first initialized tick with positive liquidity.
    let liq = p.liquidity;
    for (const t of p.ticks) {
      liq = clmmCrossLiquidity(liq, t.liquidityNet, p.aToB);
      if (liq > 0n) return clmmMarginalRayAt(t.sqrtPrice, p.feePpm, p.aToB, p.q);
    }
    return 0n;
  }
  if (kind === 'clob') {
    const levels = Array.isArray(pool.levels) ? pool.levels : [];
    if (levels.length === 0) return 0n;
    const feePpm = toExactBigInt(pool.takerFeePpm ?? pool.taker_fee_ppm ?? 0n, 'takerFeePpm', { min: 0n, max: FEE_PPM_DENOM - 1n });
    const alphaNum = FEE_PPM_DENOM - feePpm;
    const sellBase = Boolean(pool.sellBase ?? pool.sell_base);
    const first = levels[0];
    const priceQ64 = toExactBigInt(
      Array.isArray(first) ? first[0] : (first.priceQ64 ?? first.price_q64 ?? first.price),
      'levels[0].priceQ64',
      { min: 1n },
    );
    return sellBase
      ? (alphaNum * priceQ64 * RAY) / (FEE_PPM_DENOM * Q64_ONE)
      : (alphaNum * Q64_ONE * RAY) / (FEE_PPM_DENOM * priceQ64);
  }
  if (kind === 'cpmm') {
    const reserveIn = toExactBigInt(pool.reserveIn, 'reserveIn', { min: 1n });
    const reserveOut = toExactBigInt(pool.reserveOut, 'reserveOut', { min: 1n });
    const feePpm = resolveFeePpm(pool, 0n);
    return ((FEE_PPM_DENOM - feePpm) * reserveOut * RAY) / (FEE_PPM_DENOM * reserveIn);
  }
  if (kind === 'linear' || kind === 'lst') {
    const rateNum = toExactBigInt(pool.rateNum, 'rateNum', { min: 1n });
    const rateDen = toExactBigInt(pool.rateDen, 'rateDen', { min: 1n });
    const feePpm = resolveFeePpm(pool, 0n);
    return ((FEE_PPM_DENOM - feePpm) * rateNum * RAY) / (FEE_PPM_DENOM * rateDen);
  }
  const probe = quoteSuiPoolSwap(pool, 1_000_000n, { failSoft: true });
  return probe.ok && probe.amountInUsed > 0n ? (probe.amountOut * RAY) / probe.amountInUsed : 0n;
}

/**
 * Computes exact-BigInt input x_i(lambdaRay) such that pool i's marginal output rate is >= lambdaRay / RAY
 * up to x_i, capped at maxIn. Monotonically non-increasing in lambdaRay.
 */
function poolInputForMarginalRay(pool, lambdaRay, maxIn) {
  if (maxIn <= 0n) return 0n;
  const kind = detectPoolKind(pool);

  if (kind === 'clmm') {
    const p = pool._normalizedClmm === true ? pool : normalizeClmmPool(pool);
    const alphaNum = FEE_PPM_DENOM - p.feePpm;
    if (alphaNum <= 0n) return 0n;
    let stopSqrt;
    if (lambdaRay <= 0n) {
      stopSqrt = p.sqrtPriceLimit;
    } else if (p.aToB) {
      // alphaNum/D * s^2 / Q^2 >= lambda / RAY => s >= sqrt(lambda * D * Q^2 / (alphaNum * RAY))
      const s2 = ceilDiv(lambdaRay * FEE_PPM_DENOM * p.q * p.q, alphaNum * RAY);
      const target = isqrt(s2);
      const exactTarget = target * target < s2 ? target + 1n : target;
      if (exactTarget >= p.sqrtPrice) return 0n;
      stopSqrt = exactTarget > p.sqrtPriceLimit ? exactTarget : p.sqrtPriceLimit;
    } else {
      // alphaNum/D * Q^2 / s^2 >= lambda / RAY => s <= sqrt(alphaNum * Q^2 * RAY / (lambda * D))
      const s2 = (alphaNum * p.q * p.q * RAY) / (lambdaRay * FEE_PPM_DENOM);
      const target = isqrt(s2);
      if (target <= p.sqrtPrice) return 0n;
      stopSqrt = target < p.sqrtPriceLimit ? target : p.sqrtPriceLimit;
    }

    let s = p.sqrtPrice;
    let liquidity = p.liquidity;
    let grossIn = 0n;
    let tickIdx = 0;
    while (s !== stopSqrt && grossIn < maxIn) {
      const rawTick = tickIdx < p.ticks.length ? p.ticks[tickIdx] : null;
      const tick = rawTick && (p.aToB ? rawTick.sqrtPrice >= stopSqrt : rawTick.sqrtPrice <= stopSqrt)
        ? rawTick
        : null;
      const target = tick ? tick.sqrtPrice : stopSqrt;
      if (target !== s && liquidity === 0n) {
        if (!tick) break;
        s = target;
      } else if (target !== s) {
        const netStep = p.aToB
          ? clmmDeltaA(target, s, liquidity, p.q, true)
          : clmmDeltaB(s, target, liquidity, p.shift, p.q, true);
        const feeStep = p.feePpm === 0n ? 0n : ceilDiv(netStep * p.feePpm, alphaNum);
        grossIn += netStep + feeStep;
        if (grossIn >= maxIn) return maxIn;
        s = target;
      }
      if (tick && s === target) {
        liquidity = clmmCrossLiquidity(liquidity, tick.liquidityNet, p.aToB);
        tickIdx += 1;
      }
    }
    return minBig(grossIn, maxIn);
  }

  if (kind === 'clob') {
    const levels = Array.isArray(pool.levels) ? pool.levels : [];
    if (levels.length === 0) return 0n;
    const feePpm = toExactBigInt(pool.takerFeePpm ?? pool.taker_fee_ppm ?? 0n, 'takerFeePpm', { min: 0n, max: FEE_PPM_DENOM - 1n });
    const alphaNum = FEE_PPM_DENOM - feePpm;
    const sellBase = Boolean(pool.sellBase ?? pool.sell_base);
    const lotSize = toExactBigInt(pool.lotSize ?? pool.lot_size, 'lotSize', { min: 1n });
    const minSize = toExactBigInt(pool.minSize ?? pool.min_size, 'minSize', { min: 1n });
    let totalIn = 0n;
    let baseAcc = 0n;
    for (let i = 0; i < levels.length && i < MC_MAX_LEVELS; i += 1) {
      const lv = levels[i];
      const priceQ64 = toExactBigInt(Array.isArray(lv) ? lv[0] : (lv.priceQ64 ?? lv.price_q64 ?? lv.price), 'priceQ64', { min: 1n });
      const qty = toExactBigInt(Array.isArray(lv) ? lv[1] : (lv.qty ?? lv.quantity), 'qty', { min: 1n });
      const marginalRay = sellBase
        ? (alphaNum * priceQ64 * RAY) / (FEE_PPM_DENOM * Q64_ONE)
        : (alphaNum * Q64_ONE * RAY) / (FEE_PPM_DENOM * priceQ64);
      if (marginalRay < lambdaRay) break;
      const maxInNet = sellBase ? qty : ceilDiv(qty * priceQ64, Q64_ONE);
      const maxFee = feePpm === 0n ? 0n : ceilDiv(maxInNet * feePpm, alphaNum);
      const withFee = maxInNet + maxFee;
      if (totalIn + withFee <= maxIn) {
        totalIn += withFee;
        baseAcc += qty;
      } else {
        const rem = maxIn - totalIn;
        const remFee = feePpm === 0n ? 0n : ceilDiv(rem * feePpm, FEE_PPM_DENOM);
        const remNet = rem > remFee ? rem - remFee : 0n;
        const rawBase = sellBase ? minBig(remNet, qty) : minBig((remNet << Q64_SHIFT) / priceQ64, qty);
        const filled = (rawBase / lotSize) * lotSize;
        if (filled > 0n) {
          const reqNet = sellBase ? filled : ceilDiv(filled * priceQ64, Q64_ONE);
          const reqFee = feePpm === 0n ? 0n : ceilDiv(reqNet * feePpm, alphaNum);
          if (reqNet + reqFee <= rem) {
            totalIn += reqNet + reqFee;
            baseAcc += filled;
          }
        }
        break;
      }
    }
    if (baseAcc < minSize) return 0n;
    return minBig(totalIn, maxIn);
  }

  if (kind === 'cpmm') {
    const reserveIn = toExactBigInt(pool.reserveIn, 'reserveIn', { min: 1n });
    const reserveOut = toExactBigInt(pool.reserveOut, 'reserveOut', { min: 1n });
    const feePpm = resolveFeePpm(pool, 0n);
    const alphaNum = FEE_PPM_DENOM - feePpm;
    if (lambdaRay <= 0n) return maxIn;
    const m0 = (alphaNum * reserveOut * RAY) / (FEE_PPM_DENOM * reserveIn);
    if (lambdaRay >= m0) return 0n;
    const rhsSq = (alphaNum * reserveIn * reserveOut * RAY) / (FEE_PPM_DENOM * lambdaRay);
    const rhs = isqrt(rhsSq);
    if (rhs <= reserveIn) return 0n;
    const x = ((rhs - reserveIn) * FEE_PPM_DENOM) / alphaNum;
    return minBig(x, maxIn);
  }

  if (kind === 'linear' || kind === 'lst') {
    const rateNum = toExactBigInt(pool.rateNum, 'rateNum', { min: 1n });
    const rateDen = toExactBigInt(pool.rateDen, 'rateDen', { min: 1n });
    const feePpm = resolveFeePpm(pool, 0n);
    const cap = pool.maxIn !== undefined && pool.maxIn !== null
      ? toExactBigInt(pool.maxIn, 'maxIn', { min: 0n })
      : (pool.liquidityCap !== undefined && pool.liquidityCap !== null
        ? toExactBigInt(pool.liquidityCap, 'liquidityCap', { min: 0n })
        : maxIn);
    const m = ((FEE_PPM_DENOM - feePpm) * rateNum * RAY) / (FEE_PPM_DENOM * rateDen);
    return m >= lambdaRay ? minBig(maxIn, cap) : 0n;
  }

  // Generic concave fallback: binary search on local slope
  let lo = 0n;
  let hi = maxIn;
  const delta = maxBig(1n, maxIn / 10_000n);
  for (let iter = 0; iter < 48 && lo < hi; iter += 1) {
    const mid = (lo + hi + 1n) >> 1n;
    const probeHi = minBig(maxIn, mid + delta);
    const step = probeHi - mid;
    if (step === 0n) break;
    const q1 = quoteSuiPoolSwap(pool, mid, { failSoft: true });
    const q2 = quoteSuiPoolSwap(pool, probeHi, { failSoft: true });
    const gain = q2.ok && q1.ok && q2.amountOut > q1.amountOut ? q2.amountOut - q1.amountOut : 0n;
    if (gain * RAY >= lambdaRay * step) lo = mid;
    else hi = mid - 1n;
  }
  return lo;
}

function clobMinInputForMinSize(pool) {
  const levels = Array.isArray(pool.levels) ? pool.levels : [];
  if (levels.length === 0) return null;
  const feePpm = toExactBigInt(pool.takerFeePpm ?? pool.taker_fee_ppm ?? 0n, 'takerFeePpm', { min: 0n, max: FEE_PPM_DENOM - 1n });
  const alphaNum = FEE_PPM_DENOM - feePpm;
  const sellBase = Boolean(pool.sellBase ?? pool.sell_base);
  const minSize = toExactBigInt(pool.minSize ?? pool.min_size, 'minSize', { min: 1n });
  let baseRem = minSize;
  let totalIn = 0n;
  for (const lv of levels) {
    const priceQ64 = toExactBigInt(Array.isArray(lv) ? lv[0] : (lv.priceQ64 ?? lv.price_q64 ?? lv.price), 'priceQ64', { min: 1n });
    const qty = toExactBigInt(Array.isArray(lv) ? lv[1] : (lv.qty ?? lv.quantity), 'qty', { min: 1n });
    const take = minBig(baseRem, qty);
    const reqNet = sellBase ? take : ceilDiv(take * priceQ64, Q64_ONE);
    const reqFee = feePpm === 0n ? 0n : ceilDiv(reqNet * feePpm, alphaNum);
    totalIn += reqNet + reqFee;
    baseRem -= take;
    if (baseRem === 0n) return totalIn;
  }
  return null;
}

function evaluateSplitAllocation(pools, amounts, totalIn) {
  const allocations = [];
  let totalOut = 0n;
  let totalUsed = 0n;
  let activeCount = 0;
  let anyExhausted = false;

  for (let i = 0; i < pools.length; i += 1) {
    const amt = amounts[i];
    if (amt <= 0n) continue;
    const q = quoteSuiPoolSwap(pools[i], amt, { failSoft: true });
    if (!q.ok) {
      return { ok: false, amountOut: 0n, amountInUsed: 0n, allocations: [], activeCount: 0, exhausted: true };
    }
    activeCount += 1;
    totalOut += q.amountOut;
    totalUsed += q.amountInUsed;
    if (q.exhausted) anyExhausted = true;
    allocations.push(Object.freeze({
      poolIndex: i,
      poolId: q.poolId,
      venue: q.venue,
      kind: q.kind,
      amountIn: amt,
      amountInUsed: q.amountInUsed,
      amountOut: q.amountOut,
      fee: q.fee,
      exhausted: q.exhausted,
      marginalPriceRay: q.marginalPriceRay,
    }));
  }

  return {
    ok: activeCount > 0,
    amountOut: totalOut,
    amountInUsed: totalUsed,
    allocations,
    activeCount,
    exhausted: anyExhausted || totalUsed < totalIn,
  };
}

function waterFillPools(pools, activeMask, totalIn) {
  const m = pools.length;
  let maxLambda = 0n;
  for (let i = 0; i < m; i += 1) {
    if (!activeMask[i]) continue;
    const initM = poolInitialMarginalRay(pools[i]);
    if (initM > maxLambda) maxLambda = initM;
  }
  if (maxLambda === 0n) return new Array(m).fill(0n);

  let lo = 0n;
  let hi = maxLambda + 1n;
  let bestAlloc = new Array(m).fill(0n);
  const tol = maxBig(1n, maxLambda / 1_000_000_000n);

  // Dual binary search on marginal price threshold lambdaRay (converges to 1e-9 relative precision in ~30 steps).
  for (let iter = 0; iter < 48 && hi - lo > tol; iter += 1) {
    const mid = (lo + hi + 1n) >> 1n;
    const alloc = new Array(m).fill(0n);
    let sum = 0n;
    for (let i = 0; i < m; i += 1) {
      if (!activeMask[i]) continue;
      const x = poolInputForMarginalRay(pools[i], mid, totalIn);
      alloc[i] = x;
      sum += x;
    }
    if (sum === totalIn) {
      lo = mid;
      bestAlloc = alloc;
      break;
    }
    if (sum > totalIn) {
      lo = mid;
      bestAlloc = alloc;
    } else {
      hi = mid - 1n;
    }
  }

  // Evaluate at lo and lo + 1 (if needed) to start <= totalIn and cleanly fill the remainder.
  const startAlloc = new Array(m).fill(0n);
  let startSum = 0n;
  const probeLambda = lo < maxLambda ? lo + 1n : lo;
  for (let i = 0; i < m; i += 1) {
    if (!activeMask[i]) continue;
    const x = poolInputForMarginalRay(pools[i], probeLambda, totalIn);
    startAlloc[i] = x;
    startSum += x;
  }

  const alloc = startSum <= totalIn ? startAlloc : bestAlloc;
  let sum = alloc.reduce((a, b) => a + b, 0n);

  // If sum > totalIn (flat plateau at lambda), trim excess proportionally from pools with lowest marginal return.
  if (sum > totalIn) {
    let excess = sum - totalIn;
    for (let i = m - 1; i >= 0 && excess > 0n; i -= 1) {
      if (!activeMask[i] || alloc[i] === 0n) continue;
      const cut = minBig(alloc[i], excess);
      alloc[i] -= cut;
      excess -= cut;
    }
    sum = alloc.reduce((a, b) => a + b, 0n);
  }

  // Reclaim any lotSize dust on CLOB pools so zero input sits unused.
  const quotes = new Array(m);
  for (let i = 0; i < m; i += 1) {
    if (!activeMask[i] || alloc[i] === 0n) {
      quotes[i] = null;
      continue;
    }
    const q = quoteSuiPoolSwap(pools[i], alloc[i], { failSoft: true });
    if (!q.ok) {
      alloc[i] = 0n;
      quotes[i] = null;
    } else if (q.amountInUsed < alloc[i]) {
      alloc[i] = q.amountInUsed;
      quotes[i] = alloc[i] > 0n ? quoteSuiPoolSwap(pools[i], alloc[i], { failSoft: true }) : null;
    } else {
      quotes[i] = q;
    }
  }
  sum = alloc.reduce((a, b) => a + b, 0n);

  // Greedy multi-scale remainder assignment to highest marginal output pool.
  const clobMinReqs = pools.map((p) => (detectPoolKind(p) === 'clob' ? clobMinInputForMinSize(p) : null));
  let remaining = totalIn - sum;
  const maxFillRounds = 48;
  for (let round = 0; round < maxFillRounds && remaining > 0n; round += 1) {
    const chunk = round < 24 && remaining > 8n ? maxBig(1n, remaining >> 2n) : remaining;
    let bestIdx = -1;
    let bestGain = -1n;
    let bestUsedDelta = 0n;
    let bestQuote = null;
    for (let i = 0; i < m; i += 1) {
      if (!activeMask[i]) continue;
      const curAmt = alloc[i];
      const curOut = quotes[i]?.ok ? quotes[i].amountOut : 0n;
      let tryDelta = chunk;
      if (clobMinReqs[i] !== null && curAmt === 0n && tryDelta < clobMinReqs[i] && clobMinReqs[i] <= remaining) {
        tryDelta = clobMinReqs[i];
      }
      let q = quoteSuiPoolSwap(pools[i], curAmt + tryDelta, { failSoft: true });
      if ((!q.ok || q.amountInUsed <= curAmt) && clobMinReqs[i] !== null && tryDelta < remaining) {
        q = quoteSuiPoolSwap(pools[i], curAmt + remaining, { failSoft: true });
      }
      if (!q.ok || q.amountInUsed <= curAmt) continue;
      const gain = q.amountOut - curOut;
      const usedDelta = q.amountInUsed - curAmt;
      // Compare exact gain / usedDelta via cross-multiplication against bestGain / bestUsedDelta.
      if (bestIdx === -1 || gain * bestUsedDelta > bestGain * usedDelta) {
        bestIdx = i;
        bestGain = gain;
        bestUsedDelta = usedDelta;
        bestQuote = q;
      }
    }
    if (bestIdx === -1 || bestUsedDelta <= 0n) break;
    alloc[bestIdx] += bestUsedDelta;
    quotes[bestIdx] = bestQuote;
    remaining -= bestUsedDelta;
  }

  // Pairwise coordinate-ascent refinement with decaying exact-BigInt step sizes.
  let step = totalIn >> 4n;
  const minStep = maxBig(1n, totalIn >> 14n);
  let moves = 0;
  const maxMoves = 32;
  while (step >= minStep && moves < maxMoves) {
    let improved = false;
    for (let j = 0; j < m && moves < maxMoves; j += 1) {
      if (!activeMask[j] || alloc[j] < step) continue;
      const curJ = quotes[j] ?? (alloc[j] > 0n ? quoteSuiPoolSwap(pools[j], alloc[j], { failSoft: true }) : null);
      const nextJAmt = alloc[j] - step;
      const qJ = nextJAmt > 0n ? quoteSuiPoolSwap(pools[j], nextJAmt, { failSoft: true }) : { ok: true, amountOut: 0n, amountInUsed: 0n };
      if (!qJ.ok) continue;
      const freed = alloc[j] - qJ.amountInUsed;
      if (freed <= 0n) continue;
      const lossJ = (curJ?.ok ? curJ.amountOut : 0n) - qJ.amountOut;

      for (let i = 0; i < m && moves < maxMoves; i += 1) {
        if (i === j || !activeMask[i]) continue;
        const curI = quotes[i] ?? (alloc[i] > 0n ? quoteSuiPoolSwap(pools[i], alloc[i], { failSoft: true }) : null);
        const tryI = alloc[i] + freed;
        const qI = quoteSuiPoolSwap(pools[i], tryI, { failSoft: true });
        if (!qI.ok || qI.amountInUsed !== tryI) continue;
        const gainI = qI.amountOut - (curI?.ok ? curI.amountOut : 0n);
        if (gainI > lossJ) {
          alloc[j] = qJ.amountInUsed;
          quotes[j] = alloc[j] > 0n ? qJ : null;
          alloc[i] = tryI;
          quotes[i] = qI;
          improved = true;
          moves += 1;
          break;
        }
      }
    }
    if (!improved) step >>= 1n;
  }

  return alloc;
}

/**
 * Splits `totalIn` across parallel Sui pools (e.g. Cetus CLMM + Turbos CLMM + Bluefin CLMM + DeepBook V3 CLOB)
 * via exact-BigInt marginal-price water-filling + coordinate ascent.
 * Mathematically guaranteed: `result.amountOut >= bestSinglePoolOut` on every valid input!
 */
export function optimizeSplitExecution(pools, totalIn, { requireFullFill = false } = {}) {
  const input = toExactBigInt(totalIn, 'totalIn', { min: 1n });
  if (!Array.isArray(pools) || pools.length === 0) {
    throw new SuiFlashloanOptimizerError('EMPTY_POOL_LIST', 'pools must be a non-empty array');
  }
  // Pre-normalize usable pools once; an at-limit or unusable pool (e.g. CLMM_INVALID_LIMIT) is skipped
  // instead of sinking the entire leg (only fails when all pools in the leg are unusable).
  const normPools = [];
  const origIndices = [];
  const skippedPools = [];
  for (let i = 0; i < pools.length; i += 1) {
    const raw = pools[i];
    try {
      const kind = detectPoolKind(raw);
      const normalized = kind === 'clmm' && raw._normalizedClmm !== true ? normalizeClmmPool(raw) : raw;
      // Validate non-CLMM pool specs upfront (e.g. malformed CLOB book / zero CPMM reserves) so broken pools skip cleanly.
      if (kind !== 'clmm' && kind !== 'custom') {
        quoteSuiPoolSwap(normalized, 0n, { failSoft: true });
      }
      normPools.push(normalized);
      origIndices.push(i);
    } catch (err) {
      if (err instanceof SuiFlashloanOptimizerError || err instanceof DeepBookV3Error) {
        skippedPools.push(Object.freeze({
          poolIndex: i,
          poolId: raw?.poolId ?? raw?.objectId ?? raw?.id ?? null,
          venue: typeof raw?.venue === 'string' ? raw.venue.toLowerCase() : null,
          reason: err.code,
        }));
        continue;
      }
      throw err;
    }
  }

  if (normPools.length === 0) {
    return Object.freeze({
      ok: false,
      totalIn: input,
      amountInUsed: 0n,
      amountOut: 0n,
      splitUsed: false,
      allocations: Object.freeze([]),
      bestSinglePoolOut: 0n,
      bestSinglePoolIndex: -1,
      splitGainOverSingle: 0n,
      exhausted: true,
      skippedPools: Object.freeze(skippedPools),
    });
  }

  const remapAllocations = (allocs) => allocs.map((a) => Object.freeze({
    ...a,
    poolIndex: origIndices[a.poolIndex],
  }));

  // 1. Evaluate every usable single pool at full `input` to establish the provable single-pool floor.
  let bestSingle = null;
  let bestSingleNormIdx = -1;
  for (let i = 0; i < normPools.length; i += 1) {
    let q;
    try {
      q = quoteSuiPoolSwap(normPools[i], input, { failSoft: true });
    } catch (err) {
      if (err instanceof SuiFlashloanOptimizerError || err instanceof DeepBookV3Error) continue;
      throw err;
    }
    if (!q.ok) continue;
    if (requireFullFill && q.exhausted) continue;
    if (bestSingle === null || q.amountOut > bestSingle.amountOut) {
      bestSingle = q;
      bestSingleNormIdx = i;
    }
  }

  const bestSingleOrigIdx = bestSingleNormIdx >= 0 ? origIndices[bestSingleNormIdx] : -1;
  const singleCandidate = bestSingle
    ? {
      ok: true,
      amountOut: bestSingle.amountOut,
      amountInUsed: bestSingle.amountInUsed,
      exhausted: bestSingle.exhausted,
      allocations: [Object.freeze({
        poolIndex: bestSingleNormIdx,
        poolId: bestSingle.poolId,
        venue: bestSingle.venue,
        kind: bestSingle.kind,
        amountIn: input,
        amountInUsed: bestSingle.amountInUsed,
        amountOut: bestSingle.amountOut,
        fee: bestSingle.fee,
        exhausted: bestSingle.exhausted,
        marginalPriceRay: bestSingle.marginalPriceRay,
      })],
      activeCount: 1,
    }
    : null;

  if (normPools.length === 1) {
    if (!singleCandidate) {
      return Object.freeze({
        ok: false,
        totalIn: input,
        amountInUsed: 0n,
        amountOut: 0n,
        splitUsed: false,
        allocations: Object.freeze([]),
        bestSinglePoolOut: 0n,
        bestSinglePoolIndex: -1,
        splitGainOverSingle: 0n,
        exhausted: true,
        skippedPools: Object.freeze(skippedPools),
      });
    }
    return Object.freeze({
      ok: true,
      totalIn: input,
      amountInUsed: singleCandidate.amountInUsed,
      amountOut: singleCandidate.amountOut,
      splitUsed: false,
      allocations: Object.freeze(remapAllocations(singleCandidate.allocations)),
      bestSinglePoolOut: singleCandidate.amountOut,
      bestSinglePoolIndex: bestSingleOrigIdx,
      splitGainOverSingle: 0n,
      exhausted: singleCandidate.exhausted,
      skippedPools: Object.freeze(skippedPools),
    });
  }

  // 2. Run water-filling across all usable pools, plus CLOB minSize-seeded variants if any CLOB pool was skipped.
  const candidates = [];
  if (singleCandidate) candidates.push(singleCandidate);

  const allMask = new Array(normPools.length).fill(true);
  const fullWaterAlloc = waterFillPools(normPools, allMask, input);
  candidates.push(evaluateSplitAllocation(normPools, fullWaterAlloc, input));

  // Handle non-convex DeepBook V3 minSize jumps without redundant full solves.
  for (let i = 0; i < normPools.length; i += 1) {
    if (detectPoolKind(normPools[i]) !== 'clob') continue;
    if (fullWaterAlloc[i] === 0n) {
      const minReq = clobMinInputForMinSize(normPools[i]);
      if (minReq !== null && minReq > 0n && minReq < input) {
        const restMask = allMask.map((v, idx) => v && idx !== i);
        const restAlloc = waterFillPools(normPools, restMask, input - minReq);
        restAlloc[i] = minReq;
        candidates.push(evaluateSplitAllocation(normPools, restAlloc, input));
      }
    } else if (normPools.length > 2) {
      const noClobMask = allMask.map((v, idx) => v && idx !== i);
      const noClobAlloc = waterFillPools(normPools, noClobMask, input);
      candidates.push(evaluateSplitAllocation(normPools, noClobAlloc, input));
    }
  }

  // 3. Pick strictly highest verified exact output (tie-breaking in favor of fewer splits / single pool).
  let winner = null;
  for (const cand of candidates) {
    if (!cand || !cand.ok) continue;
    if (requireFullFill && cand.exhausted) continue;
    if (winner === null ||
        cand.amountOut > winner.amountOut ||
        (cand.amountOut === winner.amountOut && cand.activeCount < winner.activeCount)) {
      winner = cand;
    }
  }

  // Enforce strict dominance over best single pool.
  if (singleCandidate && (!winner || singleCandidate.amountOut >= winner.amountOut)) {
    winner = singleCandidate;
  }

  const bestSingleOut = singleCandidate ? singleCandidate.amountOut : 0n;
  if (!winner) {
    return Object.freeze({
      ok: false,
      totalIn: input,
      amountInUsed: 0n,
      amountOut: 0n,
      splitUsed: false,
      allocations: Object.freeze([]),
      bestSinglePoolOut: bestSingleOut,
      bestSinglePoolIndex: bestSingleOrigIdx,
      splitGainOverSingle: 0n,
      exhausted: true,
      skippedPools: Object.freeze(skippedPools),
    });
  }

  return Object.freeze({
    ok: true,
    totalIn: input,
    amountInUsed: winner.amountInUsed,
    amountOut: winner.amountOut,
    splitUsed: winner.activeCount >= 2,
    allocations: Object.freeze(remapAllocations(winner.allocations)),
    bestSinglePoolOut: bestSingleOut,
    bestSinglePoolIndex: bestSingleOrigIdx,
    splitGainOverSingle: winner.amountOut - bestSingleOut,
    exhausted: winner.exhausted,
    skippedPools: Object.freeze(skippedPools),
  });
}

// -----------------------------------------------------------------------------
// 4. Multi-Hop Cycle Quoter (2-hop, 3-hop, up to 4-hop) with Split Legs
// -----------------------------------------------------------------------------

function normalizeLegPools(leg, legIndex) {
  if (Array.isArray(leg)) {
    if (leg.length === 0) throw new SuiFlashloanOptimizerError('EMPTY_LEG', `legs[${legIndex}] cannot be empty`);
    return leg;
  }
  if (leg && typeof leg === 'object' && Array.isArray(leg.pools)) {
    if (leg.pools.length === 0) throw new SuiFlashloanOptimizerError('EMPTY_LEG', `legs[${legIndex}].pools cannot be empty`);
    return leg.pools;
  }
  if (leg && typeof leg === 'object') return [leg];
  throw new SuiFlashloanOptimizerError('INVALID_LEG', `legs[${legIndex}] must be a pool or array of pools`);
}

/**
 * Evaluates a 2..4 hop Sui arbitrage / liquidation unwind cycle in exact BigInt.
 * Any leg with >= 2 parallel pools automatically applies `optimizeSplitExecution` when `allowSplit = true`.
 */
export function quoteMultiHopCycle(legs, borrowAmount, { allowSplit = true, requireFullFill = true } = {}) {
  if (!Array.isArray(legs) || legs.length < 2 || legs.length > MAX_HOPS) {
    throw new SuiFlashloanOptimizerError('INVALID_HOP_COUNT', `legs must contain 2..${MAX_HOPS} hops`);
  }
  const startIn = toExactBigInt(borrowAmount, 'borrowAmount', { min: 1n });
  let current = startIn;
  const hopQuotes = [];
  let splitLegsUsed = 0;

  for (let i = 0; i < legs.length; i += 1) {
    const legPools = normalizeLegPools(legs[i], i);
    let hopResult;
    if (legPools.length === 1 || !allowSplit) {
      let best = null;
      let bestIdx = -1;
      for (let p = 0; p < legPools.length; p += 1) {
        let q;
        try {
          q = quoteSuiPoolSwap(legPools[p], current, { failSoft: true });
        } catch (err) {
          if (err instanceof SuiFlashloanOptimizerError || err instanceof DeepBookV3Error) continue;
          throw err;
        }
        if (!q.ok || (requireFullFill && q.exhausted)) continue;
        if (best === null || q.amountOut > best.amountOut) {
          best = q;
          bestIdx = p;
        }
      }
      if (!best || best.amountOut <= 0n) {
        return Object.freeze({
          ok: false,
          amountIn: startIn,
          amountOut: 0n,
          hopCount: legs.length,
          hopQuotes: Object.freeze(hopQuotes),
          splitLegsUsed,
          failedLeg: i,
          exhausted: true,
        });
      }
      hopResult = Object.freeze({
        legIndex: i,
        amountIn: current,
        amountInUsed: best.amountInUsed,
        amountOut: best.amountOut,
        splitUsed: false,
        allocations: Object.freeze([Object.freeze({
          poolIndex: bestIdx,
          poolId: best.poolId,
          venue: best.venue,
          kind: best.kind,
          amountIn: current,
          amountInUsed: best.amountInUsed,
          amountOut: best.amountOut,
          fee: best.fee,
          exhausted: best.exhausted,
        })]),
        bestSinglePoolOut: best.amountOut,
        splitGainOverSingle: 0n,
        exhausted: best.exhausted,
      });
    } else {
      const split = optimizeSplitExecution(legPools, current, { requireFullFill });
      if (!split.ok || split.amountOut <= 0n) {
        return Object.freeze({
          ok: false,
          amountIn: startIn,
          amountOut: 0n,
          hopCount: legs.length,
          hopQuotes: Object.freeze(hopQuotes),
          splitLegsUsed,
          failedLeg: i,
          exhausted: true,
        });
      }
      if (split.splitUsed) splitLegsUsed += 1;
      hopResult = Object.freeze({
        legIndex: i,
        amountIn: current,
        amountInUsed: split.amountInUsed,
        amountOut: split.amountOut,
        splitUsed: split.splitUsed,
        allocations: split.allocations,
        bestSinglePoolOut: split.bestSinglePoolOut,
        splitGainOverSingle: split.splitGainOverSingle,
        exhausted: split.exhausted,
      });
    }
    hopQuotes.push(hopResult);
    current = hopResult.amountOut;
  }

  return Object.freeze({
    ok: true,
    amountIn: startIn,
    amountOut: current,
    hopCount: legs.length,
    hopQuotes: Object.freeze(hopQuotes),
    splitLegsUsed,
    failedLeg: null,
    exhausted: false,
  });
}

// -----------------------------------------------------------------------------
// 5. Global Multi-Lender Hot-Potato Flashloan Optimizer
// -----------------------------------------------------------------------------

export function normalizeFlashloanSource(rawSource) {
  const key = String(rawSource ?? '').trim().toLowerCase();
  const canonical = LENDER_ALIASES[key];
  if (!canonical) {
    throw new SuiFlashloanOptimizerError('UNSUPPORTED_LENDER', `Unsupported Sui hot-potato flashloan lender: ${key}`);
  }
  return canonical;
}

export function normalizeFlashloanLender(raw, index = 0) {
  if (!raw || typeof raw !== 'object') {
    throw new SuiFlashloanOptimizerError('INVALID_LENDER', `lenders[${index}] must be an object`);
  }
  const source = normalizeFlashloanSource(raw.source ?? raw.kind ?? raw.lender ?? raw.protocol);
  const spec = SUI_FLASHLOAN_LENDERS[source];
  const enabled = raw.enabled !== false;
  const liquidity = toExactBigInt(
    raw.liquidity ?? raw.liquidityMist ?? raw.maxBorrow ?? raw.maxBorrowMist ?? 0n,
    `lenders[${index}].liquidity`,
    { min: 0n },
  );
  const minBorrow = toExactBigInt(
    raw.minBorrow ?? raw.minBorrowMist ?? 1n,
    `lenders[${index}].minBorrow`,
    { min: 1n },
  );
  const hasExplicitFee =
    raw.feePpm !== undefined && raw.feePpm !== null ||
    raw.fee_ppm !== undefined && raw.fee_ppm !== null ||
    raw.feeBps !== undefined && raw.feeBps !== null ||
    raw.fee_bps !== undefined && raw.fee_bps !== null ||
    raw.poolFeePpm !== undefined && raw.poolFeePpm !== null ||
    raw.poolFeeBps !== undefined && raw.poolFeeBps !== null;
  if (spec.requiresExplicitPositiveFee && !hasExplicitFee) {
    throw new SuiFlashloanOptimizerError(
      'CETUS_FLASH_SWAP_FEE_REQUIRED',
      `lenders[${index}] (${source}) requires an explicit positive pool swap fee (feeBps/feePpm > 0)`,
    );
  }
  const feeSource = {
    feePpm: raw.feePpm ?? raw.poolFeePpm,
    fee_ppm: raw.fee_ppm,
    feeBps: raw.feeBps ?? raw.poolFeeBps,
    fee_bps: raw.fee_bps,
  };
  const defaultFeePpm = spec.defaultFeeBps !== null ? spec.defaultFeeBps * 100n : 0n;
  const feePpm = resolveFeePpm(feeSource, defaultFeePpm);
  if (spec.requiresExplicitPositiveFee && feePpm <= 0n) {
    throw new SuiFlashloanOptimizerError(
      'CETUS_FLASH_SWAP_FEE_REQUIRED',
      `lenders[${index}] (${source}) swap fee must be > 0 (Cetus flash_swap charges the pool swap fee)`,
    );
  }
  const rawFeeBps = raw.feeBps ?? raw.poolFeeBps ?? raw.fee_bps;
  const feeBps = rawFeeBps !== undefined && rawFeeBps !== null
    ? toExactBigInt(rawFeeBps, `lenders[${index}].feeBps`, { min: 0n, max: BPS - 1n })
    : (feePpm / 100n);
  const gasOverheadMist = toExactBigInt(
    raw.gasOverheadMist ?? 0n,
    `lenders[${index}].gasOverheadMist`,
    { min: 0n },
  );
  const rawPoolId = raw.poolId ?? raw.objectId ?? null;
  const poolId = rawPoolId !== null && rawPoolId !== undefined && String(rawPoolId).trim() !== ''
    ? normalizeObjectId(String(rawPoolId), `lenders[${index}].poolId`)
    : null;
  return Object.freeze({
    id: typeof raw.id === 'string' && raw.id.trim() ? raw.id.trim() : `${source}#${index}`,
    source,
    sourceRank: spec.order,
    sourceIndex: index,
    protocol: spec.protocol,
    zeroContract: true,
    requiresPoolDisjointFromRoute: spec.requiresPoolDisjointFromRoute === true,
    poolId,
    enabled,
    liquidity,
    minBorrow,
    feeBps,
    feePpm,
    gasOverheadMist,
  });
}

export function computeFlashloanFee(borrowAmount, lender) {
  const principal = toExactBigInt(borrowAmount, 'borrowAmount', { min: 0n });
  if (principal === 0n) return 0n;
  const feePpm = lender.feePpm !== undefined && lender.feePpm !== null
    ? toExactBigInt(lender.feePpm, 'lender.feePpm', { min: 0n, max: FEE_PPM_DENOM - 1n })
    : toExactBigInt(lender.feeBps ?? 0n, 'lender.feeBps', { min: 0n, max: BPS - 1n }) * 100n;
  if (feePpm === 0n) return 0n;
  return ceilDiv(principal * feePpm, FEE_PPM_DENOM);
}

function valueUnitsInMist(units, valuation) {
  if (!valuation) return units;
  const num = toExactBigInt(valuation.numerator, 'valuation.numerator', { min: 1n });
  const den = toExactBigInt(valuation.denominator, 'valuation.denominator', { min: 1n });
  if (units >= 0n) return (units * num) / den;
  // Floor toward -infinity for negative profits so losses are never understated.
  return -ceilDiv((-units) * num, den);
}

function isBetterLenderCandidate(a, b) {
  if (!b) return true;
  if (a.netProfitMist !== b.netProfitMist) return a.netProfitMist > b.netProfitMist;
  if (a.feePpm !== b.feePpm) return a.feePpm < b.feePpm;
  if (a.flashFee !== b.flashFee) return a.flashFee < b.flashFee;
  if (a.sourceRank !== b.sourceRank) return a.sourceRank < b.sourceRank;
  if (a.sourceIndex !== b.sourceIndex) return a.sourceIndex < b.sourceIndex;
  return a.borrowAmount < b.borrowAmount;
}

function buildCoarseGrid(lo, hi, extraHints = [], points = 32) {
  const set = new Set([lo, hi]);
  for (const h of extraHints) {
    if (typeof h === 'bigint' && h >= lo && h <= hi) set.add(h);
  }
  const span = hi - lo;
  if (span <= BigInt(points)) {
    for (let x = lo + 1n; x < hi; x += 1n) set.add(x);
  } else {
    // Log-spaced geometric steps (powers of 2 from lo) + linear fractions of span for broad coverage.
    let step = 1n;
    while (lo + step < hi) {
      set.add(lo + step);
      step <<= 1n;
    }
    const linSteps = BigInt(Math.max(8, points));
    for (let k = 1n; k < linSteps; k += 1n) {
      set.add(lo + (span * k) / linSteps);
    }
  }
  return [...set].sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));
}

// W69: `stats.converged` is false when a bracket is still wider than SEARCH_BRUTE_WIDTH after the bounded search (the
// iteration cap, or the caller's `maxEvaluations` quote budget): the result is then NOT a proven optimum.
function optimizeBorrowOnInterval(lo, hi, scoreFn, { extraHints = [], coarseGridPoints = 32, maxSearchIters = 80, maxEvaluations = null, stats = null } = {}) {
  const cache = new Map();
  let converged = true;
  const evalAt = (x) => {
    const key = x.toString();
    if (cache.has(key)) return cache.get(key);
    const res = scoreFn(x);
    cache.set(key, res);
    return res;
  };

  const grid = buildCoarseGrid(lo, hi, extraHints, coarseGridPoints);
  let bestIdx = 0;
  let bestVal = evalAt(grid[0]);
  const gridVals = new Array(grid.length);
  gridVals[0] = bestVal;

  for (let i = 1; i < grid.length; i += 1) {
    const val = evalAt(grid[i]);
    gridVals[i] = val;
    if (val.netProfitMist > bestVal.netProfitMist ||
        (val.netProfitMist === bestVal.netProfitMist && val.ok && !bestVal.ok)) {
      bestVal = val;
      bestIdx = i;
    }
  }

  // Build up to two candidate brackets (around best grid point and any local peak) for exact golden-section refinement.
  const brackets = [];
  const leftIdx = bestIdx > 0 ? bestIdx - 1 : 0;
  const rightIdx = bestIdx + 1 < grid.length ? bestIdx + 1 : grid.length - 1;
  brackets.push([grid[leftIdx], grid[rightIdx]]);

  // Also refine a secondary local peak if one exists (protects against CLOB minSize / tick jumps).
  let secondIdx = -1;
  let secondNet = null;
  for (let i = 0; i < grid.length; i += 1) {
    if (Math.abs(i - bestIdx) <= 1) continue;
    const v = gridVals[i];
    if (!v.ok) continue;
    if (secondNet === null || v.netProfitMist > secondNet) {
      secondNet = v.netProfitMist;
      secondIdx = i;
    }
  }
  if (secondIdx >= 0 && (bestVal.netProfitMist <= 0n || gridVals[secondIdx].netProfitMist > 0n)) {
    const l2 = secondIdx > 0 ? secondIdx - 1 : 0;
    const r2 = secondIdx + 1 < grid.length ? secondIdx + 1 : grid.length - 1;
    brackets.push([grid[l2], grid[r2]]);
  }

  for (const [initL, initR] of brackets) {
    let a = initL;
    let b = initR;
    const iterCap = Math.max(maxSearchIters, MAX_GOLDEN_ITERS);
    for (let iter = 0; iter < iterCap && b - a > SEARCH_BRUTE_WIDTH && (maxEvaluations === null || cache.size < maxEvaluations); iter += 1) {
      const w = b - a;
      const step = maxBig((w * GOLDEN_NUM) / GOLDEN_DEN, (w >> 1n) + 1n);
      const x1 = b - step;
      const x2 = a + step;
      const c1 = x1 <= a ? a + 1n : x1;
      const c2 = x2 >= b ? b - 1n : x2;
      const v1 = evalAt(c1);
      const v2 = evalAt(c2);
      if (v1.netProfitMist > bestVal.netProfitMist || (v1.netProfitMist === bestVal.netProfitMist && v1.ok && !bestVal.ok)) {
        bestVal = v1;
      }
      if (v2.netProfitMist > bestVal.netProfitMist || (v2.netProfitMist === bestVal.netProfitMist && v2.ok && !bestVal.ok)) {
        bestVal = v2;
      }
      if (v1.netProfitMist >= v2.netProfitMist) {
        b = c2;
      } else {
        a = c1;
      }
    }
    // Bounded final scan: every unit of a <= SEARCH_BRUTE_WIDTH bracket, else (width > 2^138 only) its ends + middle.
    const finalPoints = [];
    if (b - a > SEARCH_BRUTE_WIDTH) converged = false;
    if (b - a <= SEARCH_BRUTE_WIDTH) for (let x = a; x <= b; x += 1n) finalPoints.push(x);
    else finalPoints.push(a, a + ((b - a) >> 1n), b);
    for (const x of finalPoints) {
      const v = evalAt(x);
      if (v.netProfitMist > bestVal.netProfitMist || (v.netProfitMist === bestVal.netProfitMist && v.ok && !bestVal.ok)) {
        bestVal = v;
      }
    }
  }

  // Always check upper cap `hi` explicitly (critical when lender liquidity caps below the unconstrained peak).
  const hiVal = evalAt(hi);
  if (hiVal.netProfitMist > bestVal.netProfitMist || (hiVal.netProfitMist === bestVal.netProfitMist && hiVal.ok && !bestVal.ok)) {
    bestVal = hiVal;
  }
  if (stats) Object.assign(stats, { evaluations: cache.size, converged });

  return bestVal;
}

/**
 * Global Multi-Lender Hot-Potato Flashloan Optimizer.
 * Evaluates ALL enabled zero-contract Sui flashloan lenders across their exact liquidity caps and
 * picks the strictly highest net-profit `(lender, borrowAmount)`. Exact ties break by fee ascending,
 * then canonical source order (`DEEPBOOK_V3` < `CETUS_FLASH_SWAP` < `BUCKET` < `SCALLOP` < `NAVI`).
 */
export function optimizeSuiFlashloan({
  lenders,
  legs = null,
  evaluateCycle = null,
  minBorrow = 1n,
  maxBorrow = null,
  gasCostMist = 0n,
  minNetProfitMist = 1n,
  valuation = null,
  allowSplit = true,
  requireFullFill = true,
  coarseGridPoints = 32,
  maxSearchIters = 80,
  maxEvaluations = null,
} = {}) {
  if (!Array.isArray(lenders) || lenders.length === 0) {
    throw new SuiFlashloanOptimizerError('NO_LENDERS', 'lenders must be a non-empty array');
  }
  if (!legs && typeof evaluateCycle !== 'function') {
    throw new SuiFlashloanOptimizerError('NO_CYCLE', 'legs or evaluateCycle function is required');
  }
  const minB = toExactBigInt(minBorrow, 'minBorrow', { min: 1n });
  const maxB = maxBorrow !== null && maxBorrow !== undefined
    ? toExactBigInt(maxBorrow, 'maxBorrow', { min: 1n })
    : null;
  const baseGasMist = toExactBigInt(gasCostMist, 'gasCostMist', { min: 0n });
  const minNet = toExactBigInt(minNetProfitMist, 'minNetProfitMist', { min: 1n });

  // Collect DeepBook minSize hints from leg 0 so coarse search never misses a CLOB minSize jump.
  const extraHints = [];
  let routeHasCetusPool = false;
  if (Array.isArray(legs) && legs.length >= 2) {
    for (let li = 0; li < legs.length; li += 1) {
      const legPools = normalizeLegPools(legs[li], li);
      for (const p of legPools) {
        let kind = null;
        try {
          kind = detectPoolKind(p);
        } catch {
          // Handled per leg during full evaluation.
        }
        const rawVenue = p?.venue !== undefined && p?.venue !== null ? String(p.venue).trim().toLowerCase() : '';
        if (rawVenue === 'cetus' || (!rawVenue && kind === 'clmm')) routeHasCetusPool = true;
        if (li === 0 && kind === 'clob') {
          try {
            const minReq = clobMinInputForMinSize(p);
            if (minReq !== null && minReq > 0n) extraHints.push(minReq);
          } catch {
            // Skip unusable pool while collecting hints; full evaluation handles it per leg.
          }
        }
      }
    }
  }

  function resolveLegsForLender(lender) {
    if (!Array.isArray(legs)) {
      return { ok: true, lenderLegs: null, cacheScope: '' };
    }
    if (!lender.requiresPoolDisjointFromRoute) {
      return { ok: true, lenderLegs: legs, cacheScope: '' };
    }
    if (!lender.poolId) {
      if (routeHasCetusPool) {
        return { ok: false, reason: 'CETUS_FLASH_SWAP_POOL_ID_REQUIRED' };
      }
      return { ok: true, lenderLegs: legs, cacheScope: '' };
    }
    let excludedAny = false;
    const filteredLegs = [];
    for (let li = 0; li < legs.length; li += 1) {
      const legPools = normalizeLegPools(legs[li], li);
      const remaining = legPools.filter((p) => {
        const rawId = p?.poolId ?? p?.objectId ?? p?.id;
        if (rawId === undefined || rawId === null || String(rawId).trim() === '') return true;
        const normId = normalizeObjectId(String(rawId), `legs[${li}].poolId`);
        if (normId === lender.poolId) {
          excludedAny = true;
          return false;
        }
        return true;
      });
      if (remaining.length === 0) {
        return { ok: false, reason: 'FLASH_SWAP_POOL_REUSED_IN_ROUTE' };
      }
      filteredLegs.push(remaining);
    }
    return {
      ok: true,
      lenderLegs: excludedAny ? filteredLegs : legs,
      cacheScope: excludedAny ? `exclude:${lender.poolId}` : '',
    };
  }

  // Memoize cycle evaluations scoped by route exclusion key so a flash-swap lender never shares
  // cached cycle output with a route reusing its own borrowed pool!
  const cycleMemo = new Map();
  const runCycle = (borrow, lenderLegs, cacheScope, lender) => {
    const key = `${cacheScope}|${borrow.toString()}`;
    if (cycleMemo.has(key)) return cycleMemo.get(key);
    let res;
    if (typeof evaluateCycle === 'function') {
      const out = evaluateCycle(borrow, lender);
      if (typeof out === 'bigint') {
        res = { ok: out > 0n, amountIn: borrow, amountOut: out, splitLegsUsed: 0, hopQuotes: [] };
      } else if (out && typeof out === 'object') {
        res = {
          ok: out.ok !== false && toExactBigInt(out.amountOut ?? 0n, 'cycle.amountOut', { min: 0n }) > 0n,
          amountIn: borrow,
          amountOut: toExactBigInt(out.amountOut ?? 0n, 'cycle.amountOut', { min: 0n }),
          splitLegsUsed: out.splitLegsUsed ?? 0,
          hopQuotes: out.hopQuotes ?? [],
        };
      } else {
        res = { ok: false, amountIn: borrow, amountOut: 0n, splitLegsUsed: 0, hopQuotes: [] };
      }
    } else {
      res = quoteMultiHopCycle(lenderLegs, borrow, { allowSplit, requireFullFill });
    }
    cycleMemo.set(key, res);
    return res;
  };

  const evaluatedLenders = [];
  const rejectedLenders = [];
  let best = null;

  for (let i = 0; i < lenders.length; i += 1) {
    const lender = normalizeFlashloanLender(lenders[i], i);
    if (!lender.enabled) {
      rejectedLenders.push(Object.freeze({ lenderId: lender.id, source: lender.source, reason: 'LENDER_DISABLED' }));
      continue;
    }
    const lo = maxBig(minB, lender.minBorrow);
    const hi = maxB !== null ? minBig(lender.liquidity, maxB) : lender.liquidity;
    if (hi < lo) {
      rejectedLenders.push(Object.freeze({ lenderId: lender.id, source: lender.source, reason: 'INSUFFICIENT_LENDER_LIQUIDITY' }));
      continue;
    }
    const legResolution = resolveLegsForLender(lender);
    if (!legResolution.ok) {
      rejectedLenders.push(Object.freeze({
        lenderId: lender.id,
        source: lender.source,
        poolId: lender.poolId,
        reason: legResolution.reason,
      }));
      continue;
    }
    const cacheScope = typeof evaluateCycle === 'function' && evaluateCycle.length >= 2
      ? `lender:${lender.id}`
      : legResolution.cacheScope;

    const totalGasMist = baseGasMist + lender.gasOverheadMist;
    const scoreAt = (borrow) => {
      const cycle = runCycle(borrow, legResolution.lenderLegs, cacheScope, lender);
      const flashFee = computeFlashloanFee(borrow, lender);
      const repayment = borrow + flashFee;
      if (!cycle.ok) {
        return {
          ok: false,
          borrowAmount: borrow,
          amountOut: 0n,
          flashFee,
          repayment,
          grossProfitUnits: -repayment,
          grossProfitMist: valueUnitsInMist(-repayment, valuation),
          gasCostMist: totalGasMist,
          netProfitMist: valueUnitsInMist(-repayment, valuation) - totalGasMist,
          cycle,
        };
      }
      const grossProfitUnits = cycle.amountOut - repayment;
      const grossProfitMist = valueUnitsInMist(grossProfitUnits, valuation);
      const netProfitMist = grossProfitMist - totalGasMist;
      return {
        ok: true,
        borrowAmount: borrow,
        amountOut: cycle.amountOut,
        flashFee,
        repayment,
        grossProfitUnits,
        grossProfitMist,
        gasCostMist: totalGasMist,
        netProfitMist,
        cycle,
      };
    };

    const stats = {};
    const opt = optimizeBorrowOnInterval(lo, hi, scoreAt, {
      extraHints,
      coarseGridPoints,
      maxSearchIters,
      maxEvaluations,
      stats,
    });
    if (!stats.converged) { // W69: an unproven optimum is never a candidate
      rejectedLenders.push(Object.freeze({ lenderId: lender.id, source: lender.source, reason: 'NOT_CONVERGED' }));
      continue;
    }

    const profitable = opt.ok && opt.netProfitMist >= minNet;
    const candidate = Object.freeze({
      lenderId: lender.id,
      source: lender.source,
      protocol: lender.protocol,
      poolId: lender.poolId,
      sourceRank: lender.sourceRank,
      sourceIndex: lender.sourceIndex,
      feeBps: lender.feeBps,
      feePpm: lender.feePpm,
      liquidity: lender.liquidity,
      borrowAmount: opt.borrowAmount,
      amountOut: opt.amountOut,
      flashFee: opt.flashFee,
      repayment: opt.repayment,
      grossProfitUnits: opt.grossProfitUnits,
      grossProfitMist: opt.grossProfitMist,
      gasCostMist: opt.gasCostMist,
      netProfitMist: opt.netProfitMist,
      profitable,
      splitExecutionUsed: (opt.cycle?.splitLegsUsed ?? 0) > 0,
      cycle: opt.cycle,
    });

    evaluatedLenders.push(candidate);
    if (!profitable) {
      rejectedLenders.push(Object.freeze({
        lenderId: lender.id,
        source: lender.source,
        reason: opt.ok ? 'NET_PROFIT_BELOW_MINIMUM' : 'CYCLE_INFEASIBLE',
        bestNetProfitMist: opt.netProfitMist,
      }));
      continue;
    }

    if (isBetterLenderCandidate(candidate, best)) {
      best = candidate;
    }
  }

  evaluatedLenders.sort((a, b) => (isBetterLenderCandidate(a, b) ? -1 : isBetterLenderCandidate(b, a) ? 1 : 0));

  return Object.freeze({
    schema: SCHEMA,
    liveArmed: false,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    ok: best !== null,
    reason: best !== null ? 'OPTIMAL_FLASHLOAN_FOUND' : 'NO_PROFITABLE_LENDER',
    best,
    evaluatedLenders: Object.freeze(evaluatedLenders),
    rejectedLenders: Object.freeze(rejectedLenders),
    lendersEvaluated: evaluatedLenders.length,
  });
}

/**
 * Multi-lender water-filling (W68): ONE total borrow X is filled from the cheapest lender first (fee ppm, then
 * canonical source order, then list order), each up to its live liquidity, and every part is a loan in the same
 * PTB. X maximises exact net profit = cycle out - X - every part's fee - gas - each used lender's overhead, so the
 * next lender takes units only while the marginal unit still pays its fee. Disabled lenders and lenders whose
 * liquidity is below their minimum borrow are skipped with a reason. `borrowHints` (e.g. the owner's listed sizes)
 * and the cumulative liquidity breakpoints seed the coarse grid; `maxBorrow` bounds the total.
 *
 * u64 bounds (Sui `Coin` values are u64): the total is capped at U64_MAX - minProfitUnits, and a total whose
 * repayment (principal + every fee) + minProfitUnits, cycle output, or any intermediate hop output exceeds U64_MAX is
 * infeasible. A lender
 * whose minimum borrow exceeds what is left of the total is skipped for that total (the next lender fills it).
 * Worst case over a u64 range: <= 66 log + 32 linear + 16 hint coarse points, then 2 brackets x (2 x <= 89 golden
 * + <= 9 final) points, i.e. < 510 cycle quotes (measured <= ~430, including u128 decoded liquidity).
 * `gasCostMist` is a constant charged to every size (same unit as the profit when no `valuation` is given);
 * `maxEvaluations` bounds the cycle quotes of the refinement, and a search that stops early is `NOT_CONVERGED`.
 */
export function waterFillSuiFlashloan({
  lenders, legs, minBorrow = 1n, maxBorrow = null, gasCostMist = 0n, minNetProfitMist = 1n, valuation = null,
  borrowHints = [], allowSplit = true, requireFullFill = true, coarseGridPoints = 32, maxSearchIters = 80,
  minProfitUnits = 0n, maxEvaluations = null,
} = {}) {
  if (!Array.isArray(lenders) || lenders.length === 0 || lenders.length > 8) {
    throw new SuiFlashloanOptimizerError('NO_LENDERS', 'lenders must hold 1..8 lenders');
  }
  const minB = toExactBigInt(minBorrow, 'minBorrow', { min: 1n });
  const maxB = maxBorrow !== null && maxBorrow !== undefined ? toExactBigInt(maxBorrow, 'maxBorrow', { min: 1n }) : null;
  const baseGasMist = toExactBigInt(gasCostMist, 'gasCostMist', { min: 0n });
  const minNet = toExactBigInt(minNetProfitMist, 'minNetProfitMist', { min: 1n });
  const floorUnits = toExactBigInt(minProfitUnits, 'minProfitUnits', { min: 0n, max: U64_MAX - 1n });
  const u64Room = U64_MAX - floorUnits; // repayment and every coin amount stay <= this
  const rejectedLenders = [];
  const ladder = [];
  lenders.forEach((raw, i) => {
    const lender = normalizeFlashloanLender(raw, i);
    const reason = !lender.enabled ? 'LENDER_DISABLED'
      : lender.liquidity < lender.minBorrow ? 'INSUFFICIENT_LENDER_LIQUIDITY' : null;
    if (reason) rejectedLenders.push(Object.freeze({ lenderId: lender.id, source: lender.source, reason }));
    else ladder.push(lender);
  });
  ladder.sort((a, b) => (a.feePpm !== b.feePpm ? (a.feePpm < b.feePpm ? -1 : 1)
    : a.sourceRank - b.sourceRank || a.sourceIndex - b.sourceIndex));
  const result = (best, reason, evaluations = 0) => Object.freeze({
    schema: SCHEMA, liveArmed: false, liveBroadcastCapable: LIVE_BROADCAST_CAPABLE, ok: reason === null,
    reason: reason ?? 'OPTIMAL_WATER_FILL_FOUND', best, rejectedLenders: Object.freeze(rejectedLenders), evaluations,
  });
  const liquidity = ladder.reduce((sum, lender) => sum + lender.liquidity, 0n);
  const hi = minBig(maxB !== null && maxB < liquidity ? maxB : liquidity, u64Room);
  const lo = ladder.length ? maxBig(minB, ladder.reduce((m, lender) => minBig(m, lender.minBorrow), ladder[0].minBorrow)) : minB;
  if (ladder.length === 0 || hi < lo) return result(null, 'NO_LENDER_LIQUIDITY');
  // Valued like a real loss (units -> MIST), so an infeasible point always ranks below every feasible one.
  const infeasible = (borrow) => ({ ok: false, borrowAmount: borrow, netProfitMist: valueUnitsInMist(-borrow, valuation) - baseGasMist - 1n });

  const scoreAt = (borrow) => {
    const loans = [];
    let left = borrow;
    let flashFee = 0n;
    let gas = baseGasMist;
    for (const lender of ladder) {
      if (left === 0n) break;
      const part = minBig(left, lender.liquidity);
      // A remainder below this lender's minimum skips it; the next lender in fee order may still place it.
      if (part < lender.minBorrow) continue;
      const fee = computeFlashloanFee(part, lender);
      loans.push(Object.freeze({
        lenderId: lender.id, source: lender.source, protocol: lender.protocol, poolId: lender.poolId,
        feePpm: lender.feePpm, borrowAmount: part, flashFee: fee, repayment: part + fee,
      }));
      left -= part;
      flashFee += fee;
      gas += lender.gasOverheadMist;
    }
    // Unplaceable remainder, or a repayment that cannot fit a u64 coin with the floor on top: not fillable.
    if (left !== 0n || borrow + flashFee > u64Room) return infeasible(borrow);
    const cycle = quoteMultiHopCycle(legs, borrow, { allowSplit, requireFullFill });
    // Every Coin<T> of the route is a u64: the final output AND each intermediate hop's output (W68 round 3).
    if (cycle.ok && (cycle.amountOut > U64_MAX || (cycle.hopQuotes ?? []).some((hop) => hop.amountOut > U64_MAX))) return infeasible(borrow);
    const repayment = borrow + flashFee;
    const grossProfitUnits = (cycle.ok ? cycle.amountOut : 0n) - repayment;
    const grossProfitMist = valueUnitsInMist(grossProfitUnits, valuation);
    return {
      ok: cycle.ok, borrowAmount: borrow, loans: Object.freeze(loans), amountOut: cycle.ok ? cycle.amountOut : 0n,
      flashFee, repayment, grossProfitUnits, grossProfitMist, gasCostMist: gas, netProfitMist: grossProfitMist - gas, cycle,
    };
  };
  const hints = [];
  let cumulative = 0n;
  for (const lender of ladder) {
    cumulative += lender.liquidity;
    hints.push(cumulative);
  }
  for (const raw of borrowHints) hints.push(toExactBigInt(raw, 'borrowHint', { min: 1n }));
  const stats = { evaluations: 0 };
  const best = optimizeBorrowOnInterval(lo, hi, scoreAt, { extraHints: hints, coarseGridPoints, maxSearchIters, maxEvaluations, stats });
  // W69: the bounded search stopped before its optimality tolerance -> refuse, never size from an unproven point.
  if (!stats.converged) return result(null, 'NOT_CONVERGED', stats.evaluations);
  if (!best.ok) return result(null, 'CYCLE_INFEASIBLE', stats.evaluations);
  if (best.netProfitMist < minNet) return result(null, 'NET_PROFIT_BELOW_MINIMUM', stats.evaluations);
  return result(Object.freeze({ ...best, lenderCount: best.loans.length }), null, stats.evaluations);
}

// -----------------------------------------------------------------------------
// 6. Shared-Object Congestion-Aware Gas Bidding
// -----------------------------------------------------------------------------

/**
 * Computes exact-BigInt dynamic gas price incorporating observed shared-object congestion floor
 * (`congestionFloorMist`), while strictly preserving ALL three invariants:
 *   1. `projectedNetProfitMist >= minNetProfitMist > 0n` (before storage rebates)
 *   2. `projectedGrossGasMist <= maxGasBudgetMist`
 *   3. `referenceGasPrice <= gasPrice <= referenceGasPrice * gasPriceMaxMultiple`
 */
export function computeCongestionAwareGasBid({
  referenceGasPrice,
  computationCost,
  storageCost = 0n,
  grossEdgeMist,
  directNetMist = null,
  maxGasBudgetMist,
  minNetProfitMist = 1n,
  gasBidBps = 2_000n,
  gasPriceMaxMultiple = 10n,
  congestionFloorMist = 0n,
} = {}) {
  const reference = exactUint(referenceGasPrice, 'reference gas price', 1n);
  const comp = exactUint(computationCost, 'computation cost', 1n);
  const storage = exactUint(storageCost, 'storage cost', 0n);
  const grossEdge = exactUint(grossEdgeMist, 'gross edge', 0n);
  const maxBudget = exactUint(maxGasBudgetMist, 'gas budget', 1n, 50_000_000_000n);
  const minNet = exactUint(minNetProfitMist, 'minimum net profit', 1n);
  const bidBps = exactUint(gasBidBps, 'gas bid share', 0n, BPS);
  const maxMultiple = exactUint(gasPriceMaxMultiple, 'gas price multiple', 1n, 20n);
  const congestionFloor = exactUint(congestionFloorMist ?? 0n, 'congestion floor', 0n);

  const grossGasAtRef = comp + storage;
  const capPrice = minBig(reference * maxMultiple, U64_MAX);
  const extraBudget = maxBudget - grossGasAtRef;
  const edge = grossEdge - grossGasAtRef - minNet;

  if (extraBudget < 0n || edge < 0n) {
    return Object.freeze({
      gasPrice: reference,
      referenceGasPrice: reference,
      congestionFloorMist: congestionFloor,
      capPrice,
      maxAffordablePrice: reference,
      projectedComputationCost: comp,
      projectedGrossGasMist: grossGasAtRef,
      projectedNetProfitMist: grossEdge - grossGasAtRef,
      clearsCongestionFloor: reference >= congestionFloor,
      affordable: false,
      reason: extraBudget < 0n ? 'GAS_ABOVE_BUDGET' : 'EDGE_BELOW_MIN_NET_PROFIT',
    });
  }

  const maxExtra = minBig(edge, extraBudget);
  const hardCapPrice = minBig(reference + (maxExtra * reference) / comp, capPrice);

  // Base profit-share bid (matches existing competitiveGasPrice exactly when congestionFloor === 0n).
  const shareBase = directNetMist !== null && directNetMist !== undefined
    ? toExactBigInt(directNetMist, 'directNetMist', { allowNegative: true })
    : (grossEdge - grossGasAtRef);
  const share = shareBase > 0n ? (shareBase * bidBps) / BPS : 0n;
  const shareExtra = minBig(share, maxExtra);
  const shareBid = minBig(reference + (shareExtra * reference) / comp, capPrice);

  // Raise bid to clear observed shared-object congestion floor, NEVER exceeding hardCapPrice.
  const congestionTarget = congestionFloor > reference ? minBig(congestionFloor, hardCapPrice) : reference;
  const gasPrice = maxBig(shareBid, congestionTarget);

  const projectedComp = ceilDiv(comp * gasPrice, reference);
  const projectedGrossGasMist = projectedComp + storage;
  const projectedNetProfitMist = grossEdge - projectedGrossGasMist;
  const clearsCongestionFloor = gasPrice >= congestionFloor;
  const withinCaps = projectedGrossGasMist <= maxBudget &&
    projectedNetProfitMist >= minNet &&
    gasPrice <= capPrice &&
    gasPrice >= reference;
  const affordable = clearsCongestionFloor && withinCaps;

  return Object.freeze({
    gasPrice,
    referenceGasPrice: reference,
    congestionFloorMist: congestionFloor,
    capPrice,
    maxAffordablePrice: hardCapPrice,
    projectedComputationCost: projectedComp,
    projectedGrossGasMist,
    projectedNetProfitMist,
    clearsCongestionFloor,
    affordable,
    reason: affordable ? 'OK' : (!clearsCongestionFloor ? 'CONGESTION_FLOOR_EXCEEDS_PROFIT_OR_CAP' : 'CAP_BREACH'),
  });
}

// -----------------------------------------------------------------------------
// 7. Parallel N-16 Gas-Coin Lane Scheduler (Disjoint Mutable Shared Objects)
// -----------------------------------------------------------------------------

function extractOpportunityObjectSets(opp, idx) {
  const mutableShared = new Set();
  const readonlyShared = new Set();
  const owned = new Set();

  if (Array.isArray(opp.sharedObjects)) {
    for (let i = 0; i < opp.sharedObjects.length; i += 1) {
      const item = opp.sharedObjects[i];
      let oid;
      let mut;
      if (Array.isArray(item) && item.length >= 2) {
        oid = normalizeObjectId(item[0], `opp[${idx}].sharedObjects[${i}][0]`);
        mut = item.length >= 3 ? Boolean(item[2]) : true;
      } else if (item && typeof item === 'object') {
        oid = normalizeObjectId(item.objectId ?? item.object_id ?? item.id, `opp[${idx}].sharedObjects[${i}].objectId`);
        mut = item.mutable !== false;
      } else if (typeof item === 'string') {
        oid = normalizeObjectId(item, `opp[${idx}].sharedObjects[${i}]`);
        mut = true;
      } else {
        throw new SuiFlashloanOptimizerError('INVALID_SHARED_OBJECT', `Invalid shared object at opp[${idx}][${i}]`);
      }
      if (mut) {
        mutableShared.add(oid);
        readonlyShared.delete(oid);
      } else if (!mutableShared.has(oid)) {
        readonlyShared.add(oid);
      }
    }
  }
  if (Array.isArray(opp.mutableSharedObjectIds)) {
    for (const id of opp.mutableSharedObjectIds) {
      const oid = normalizeObjectId(id, `opp[${idx}].mutableSharedObjectIds`);
      mutableShared.add(oid);
      readonlyShared.delete(oid);
    }
  }
  if (Array.isArray(opp.readonlySharedObjectIds)) {
    for (const id of opp.readonlySharedObjectIds) {
      const oid = normalizeObjectId(id, `opp[${idx}].readonlySharedObjectIds`);
      if (!mutableShared.has(oid)) readonlyShared.add(oid);
    }
  }
  if (Array.isArray(opp.ptb?.inputs)) {
    for (const inp of opp.ptb.inputs) {
      if (inp?.kind === 'shared' && inp.objectId) {
        const oid = normalizeObjectId(inp.objectId, `opp[${idx}].ptb.inputs`);
        if (inp.mutable !== false) {
          mutableShared.add(oid);
          readonlyShared.delete(oid);
        } else if (!mutableShared.has(oid)) {
          readonlyShared.add(oid);
        }
      } else if (inp?.kind === 'owned' && inp.objectId) {
        owned.add(normalizeObjectId(inp.objectId, `opp[${idx}].ptb.inputs`));
      }
    }
  }
  if (Array.isArray(opp.ownedObjects)) {
    for (let i = 0; i < opp.ownedObjects.length; i += 1) {
      const item = opp.ownedObjects[i];
      const oid = Array.isArray(item)
        ? normalizeObjectId(item[0], `opp[${idx}].ownedObjects[${i}]`)
        : typeof item === 'string'
          ? normalizeObjectId(item, `opp[${idx}].ownedObjects[${i}]`)
          : normalizeObjectId(item?.objectId ?? item?.object_id ?? item?.id, `opp[${idx}].ownedObjects[${i}]`);
      owned.add(oid);
    }
  }
  return { mutableShared, readonlyShared, owned };
}

function normalizeAvailableGasCoins(gasCoins, quarantinedCoinIds) {
  const quarantined = new Set();
  if (quarantinedCoinIds) {
    for (const id of quarantinedCoinIds) quarantined.add(normalizeObjectId(id, 'quarantinedCoinId'));
  }
  const list = [];
  let totalPoolBalanceMist = 0n;
  let spendablePoolBalanceMist = 0n;
  const seen = new Set();

  for (let i = 0; i < gasCoins.length; i += 1) {
    const c = gasCoins[i];
    if (!c || typeof c !== 'object') {
      throw new SuiFlashloanOptimizerError('INVALID_GAS_COIN', `gasCoins[${i}] must be an object`);
    }
    const coinId = normalizeObjectId(c.coinId ?? c.coin_id ?? c.coinObjectId ?? c.objectId, `gasCoins[${i}].coinId`);
    if (seen.has(coinId)) {
      throw new SuiFlashloanOptimizerError('DUPLICATE_GAS_COIN', `Duplicate gas coin ${coinId}`);
    }
    seen.add(coinId);
    const balanceMist = toExactBigInt(c.balanceMist ?? c.balance_mist ?? c.balance ?? 0n, `gasCoins[${i}].balanceMist`, { min: 0n });
    totalPoolBalanceMist += balanceMist;
    const isLocked = c.leasedByPtb != null || c.needsResync === true || c.quarantined === true || quarantined.has(coinId);
    if (!isLocked) spendablePoolBalanceMist += balanceMist;
    list.push({
      coinId,
      version: c.version != null ? toExactBigInt(c.version, `gasCoins[${i}].version`, { min: 1n }) : null,
      digest: typeof c.digest === 'string' && c.digest ? c.digest : null,
      balanceMist,
      eligible: !isLocked,
    });
  }

  // Deterministic ordering by coinId ascending for stable round-robin lane assignment.
  list.sort((a, b) => (a.coinId < b.coinId ? -1 : a.coinId > b.coinId ? 1 : 0));
  return { coins: list, coinIdSet: seen, totalPoolBalanceMist, spendablePoolBalanceMist };
}

/**
 * Greedily schedules maximal non-conflicting opportunities onto distinct owned gas coins
 * (disjoint mutable shared-object IDs and owned-object IDs) so multiple flashloan arbs /
 * liquidations execute in parallel in the same Sui checkpoint without shared-object contention.
 * Overlapping opportunities are cleanly deferred and partitioned into subsequent execution waves.
 */
export function scheduleParallelGasCoinLanes({
  opportunities = [],
  gasCoins = null,
  gasPool = null,
  quarantinedCoinIds = null,
  minNetProfitMist = 1n,
  minCoinBalanceMist = SUI_DEFAULT_MIN_COIN_BALANCE_MIST,
  minPoolReserveMist = SUI_MIN_POOL_GAS_RESERVE_MIST,
  defaultGasBudgetMist = 50_000_000n,
  maxLanes = SUI_DEFAULT_POOL_SIZE,
  preserveOrder = false,
} = {}) {
  if (!Array.isArray(opportunities)) {
    throw new SuiFlashloanOptimizerError('INVALID_OPPORTUNITIES', 'opportunities must be an array');
  }
  if (!Number.isSafeInteger(maxLanes) || maxLanes < 1 || maxLanes > 256) {
    throw new SuiFlashloanOptimizerError('INVALID_MAX_LANES', 'maxLanes must be in [1, 256]');
  }
  const minNet = toExactBigInt(minNetProfitMist, 'minNetProfitMist', { min: 1n });
  const minCoinBal = toExactBigInt(minCoinBalanceMist, 'minCoinBalanceMist', { min: 1n });
  // Hard 1.00 SUI reserve floor (matching gas_coin_pool_n16.mjs): callers can NEVER lower below SUI_MIN_POOL_GAS_RESERVE_MIST.
  const minPoolRes = toExactBigInt(minPoolReserveMist, 'minPoolReserveMist', { min: SUI_MIN_POOL_GAS_RESERVE_MIST });
  const defBudget = toExactBigInt(defaultGasBudgetMist, 'defaultGasBudgetMist', { min: 1n });

  let rawCoins = gasCoins;
  let effectiveMinCoinBal = minCoinBal;
  let effectiveMinPoolRes = minPoolRes;
  if (!rawCoins && gasPool && gasPool._coins instanceof Map) {
    rawCoins = [...gasPool._coins.values()].map((c) => ({
      coinId: c.coinId,
      version: c.version,
      digest: c.digest,
      balanceMist: c.balanceMist,
      leasedByPtb: c.leasedByPtb,
      needsResync: c.needsResync,
    }));
    effectiveMinCoinBal = gasPool.minCoinBalanceMist ?? minCoinBal;
    if (gasPool.minPoolReserveMist !== undefined && gasPool.minPoolReserveMist !== null) {
      const poolReserve = toExactBigInt(gasPool.minPoolReserveMist, 'gasPool.minPoolReserveMist', {
        min: SUI_MIN_POOL_GAS_RESERVE_MIST,
      });
      effectiveMinPoolRes = maxBig(poolReserve, minPoolRes);
    }
  }
  if (!Array.isArray(rawCoins)) {
    throw new SuiFlashloanOptimizerError('GAS_COINS_REQUIRED', 'gasCoins array or gasPool is required');
  }

  const { coins, coinIdSet, totalPoolBalanceMist, spendablePoolBalanceMist } = normalizeAvailableGasCoins(
    rawCoins,
    quarantinedCoinIds,
  );

  const normalizedOpps = [];
  const rejected = [];
  for (let i = 0; i < opportunities.length; i += 1) {
    const opp = opportunities[i];
    if (!opp || typeof opp !== 'object') {
      rejected.push(Object.freeze({ index: i, id: `opp_${i}`, reason: 'INVALID_OPPORTUNITY' }));
      continue;
    }
    const id = typeof opp.id === 'string' && opp.id.trim()
      ? opp.id.trim()
      : (typeof opp.ptbId === 'string' && opp.ptbId.trim() ? opp.ptbId.trim() : `opp_${i}`);
    let netProfitMist;
    let budgetMist;
    try {
      netProfitMist = toExactBigInt(opp.netProfitMist ?? opp.directNetMist ?? 0n, `opp[${i}].netProfitMist`, { allowNegative: true });
      budgetMist = toExactBigInt(opp.requiredGasBudgetMist ?? opp.gasBudgetMist ?? defBudget, `opp[${i}].gasBudgetMist`, { min: 1n });
    } catch {
      rejected.push(Object.freeze({ index: i, id, reason: 'INVALID_OPPORTUNITY_AMOUNTS' }));
      continue;
    }
    if (netProfitMist < minNet) {
      rejected.push(Object.freeze({ index: i, id, netProfitMist, reason: 'NET_PROFIT_BELOW_MINIMUM' }));
      continue;
    }
    // One opportunity with unreadable object lists is one rejected opportunity, never a throw out of the whole schedule.
    let sets;
    try {
      sets = extractOpportunityObjectSets(opp, i);
    } catch (err) {
      if (!(err instanceof SuiFlashloanOptimizerError)) throw err;
      rejected.push(Object.freeze({ index: i, id, reason: 'INVALID_OPPORTUNITY_OBJECTS', detail: err.code }));
      continue;
    }
    normalizedOpps.push({
      index: i,
      id,
      netProfitMist,
      requiredGasBudgetMist: budgetMist,
      mutableShared: sets.mutableShared,
      readonlyShared: sets.readonlyShared,
      owned: sets.owned,
      opportunity: opp,
    });
  }

  if (!preserveOrder) {
    normalizedOpps.sort((a, b) => {
      if (a.netProfitMist !== b.netProfitMist) return a.netProfitMist > b.netProfitMist ? -1 : 1;
      if (a.mutableShared.size !== b.mutableShared.size) return a.mutableShared.size - b.mutableShared.size;
      return a.index - b.index;
    });
  }

  function packSingleWave(candidates) {
    const lockedMutable = new Set();
    const lockedReadonly = new Set();
    const lockedOwned = new Set();
    const usedCoins = new Set();
    let committedBudgetMist = 0n;
    const waveScheduled = [];
    const waveDeferred = [];

    for (const item of candidates) {
      const conflicts = [];
      let reason = null;

      // 1. Owned-object FastPath equivocation check
      for (const oid of item.owned) {
        if (coinIdSet.has(oid)) {
          conflicts.push(oid);
          reason = 'SUI_GAS_COIN_MANUAL_OWNED_CONFLICT';
        } else if (lockedOwned.has(oid)) {
          conflicts.push(oid);
          reason = reason ?? 'OWNED_OBJECT_EQUIVOCATION_CONFLICT';
        }
      }

      // 2. Shared-object read/write conflict check (mutable vs mutable/readonly; readonly vs mutable)
      if (!reason) {
        for (const sid of item.mutableShared) {
          if (lockedMutable.has(sid) || lockedReadonly.has(sid)) {
            conflicts.push(sid);
            reason = 'SHARED_OBJECT_MUTABLE_CONTENTION';
          }
        }
        for (const sid of item.readonlyShared) {
          if (lockedMutable.has(sid)) {
            conflicts.push(sid);
            reason = 'SHARED_OBJECT_MUTABLE_CONTENTION';
          }
        }
      }

      // 3. Lane cap, 1.00 SUI spendable pool gas reserve floor (excluding quarantined/locked coins), and disjoint gas coin
      let chosenCoin = null;
      if (!reason) {
        if (waveScheduled.length >= maxLanes) {
          reason = 'MAX_LANES_REACHED';
        } else if (spendablePoolBalanceMist < effectiveMinPoolRes ||
            spendablePoolBalanceMist - committedBudgetMist - item.requiredGasBudgetMist < effectiveMinPoolRes) {
          reason = 'SUI_POOL_GAS_RESERVE_BELOW_1_SUI_FLOOR';
        } else {
          const needed = maxBig(item.requiredGasBudgetMist, effectiveMinCoinBal);
          chosenCoin = coins.find((c) => c.eligible && !usedCoins.has(c.coinId) && c.balanceMist >= needed) ?? null;
          if (!chosenCoin) reason = 'NO_ELIGIBLE_GAS_COIN';
        }
      }

      if (reason) {
        waveDeferred.push({
          ...item,
          reason,
          conflictingObjects: Object.freeze([...new Set(conflicts)].sort()),
        });
        continue;
      }

      usedCoins.add(chosenCoin.coinId);
      committedBudgetMist += item.requiredGasBudgetMist;
      for (const sid of item.mutableShared) lockedMutable.add(sid);
      for (const sid of item.readonlyShared) lockedReadonly.add(sid);
      for (const oid of item.owned) lockedOwned.add(oid);

      waveScheduled.push(Object.freeze({
        laneIndex: waveScheduled.length,
        id: item.id,
        index: item.index,
        netProfitMist: item.netProfitMist,
        requiredGasBudgetMist: item.requiredGasBudgetMist,
        gasCoinId: chosenCoin.coinId,
        gasCoinVersion: chosenCoin.version,
        gasCoinDigest: chosenCoin.digest,
        gasCoinBalanceMist: chosenCoin.balanceMist,
        mutableSharedObjectIds: Object.freeze([...item.mutableShared].sort()),
        readonlySharedObjectIds: Object.freeze([...item.readonlyShared].sort()),
        ownedObjectIds: Object.freeze([...item.owned].sort()),
        opportunity: item.opportunity,
      }));
    }

    return { waveScheduled, waveDeferred, usedCoins, committedBudgetMist };
  }

  // Partition into checkpoint waves: wave 0 is the immediate parallel batch, subsequent waves serialize overlaps.
  const waves = [];
  let pending = normalizedOpps;
  let firstWave = null;
  const maxWaves = Math.max(1, normalizedOpps.length);

  for (let w = 0; w < maxWaves && pending.length > 0; w += 1) {
    const packed = packSingleWave(pending);
    if (w === 0) firstWave = packed;
    if (packed.waveScheduled.length === 0) break;
    waves.push(Object.freeze({
      waveIndex: w,
      scheduled: Object.freeze(packed.waveScheduled),
      totalNetProfitMist: packed.waveScheduled.reduce((acc, s) => acc + s.netProfitMist, 0n),
      distinctGasCoinsUsed: packed.usedCoins.size,
    }));
    // Only retry items deferred by transient contention/lane capacity in subsequent checkpoint waves.
    pending = packed.waveDeferred.filter((d) =>
      d.reason === 'SHARED_OBJECT_MUTABLE_CONTENTION' ||
      d.reason === 'OWNED_OBJECT_EQUIVOCATION_CONFLICT' ||
      d.reason === 'MAX_LANES_REACHED' ||
      d.reason === 'NO_ELIGIBLE_GAS_COIN',
    );
  }

  const scheduled = firstWave ? firstWave.waveScheduled : [];
  const deferred = (firstWave ? firstWave.waveDeferred : []).map((d) => Object.freeze({
    id: d.id,
    index: d.index,
    netProfitMist: d.netProfitMist,
    reason: d.reason,
    conflictingObjects: d.conflictingObjects,
  }));

  // Independent self-verification of zero mutable shared-object overlap and distinct gas coins on wave 0.
  const seenMut = new Set();
  const seenRo = new Set();
  const seenCoins = new Set();
  let disjointVerified = true;
  for (const s of scheduled) {
    if (seenCoins.has(s.gasCoinId)) disjointVerified = false;
    seenCoins.add(s.gasCoinId);
    for (const sid of s.mutableSharedObjectIds) {
      if (seenMut.has(sid) || seenRo.has(sid)) disjointVerified = false;
      seenMut.add(sid);
    }
    for (const sid of s.readonlySharedObjectIds) {
      if (seenMut.has(sid)) disjointVerified = false;
      seenRo.add(sid);
    }
  }

  return Object.freeze({
    schema: SCHEMA,
    liveArmed: false,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    scheduled: Object.freeze(scheduled),
    deferred: Object.freeze(deferred),
    rejected: Object.freeze(rejected),
    waves: Object.freeze(waves),
    scheduledCount: scheduled.length,
    deferredCount: deferred.length,
    rejectedCount: rejected.length,
    distinctGasCoinsUsed: seenCoins.size,
    totalPoolBalanceMist,
    spendablePoolBalanceMist,
    minPoolReserveMist: effectiveMinPoolRes,
    totalScheduledNetProfitMist: scheduled.reduce((acc, s) => acc + s.netProfitMist, 0n),
    disjointMutableSharedVerified: disjointVerified && seenCoins.size === scheduled.length,
  });
}
