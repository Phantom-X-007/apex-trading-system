/**
 * W68 live-depth sizing for the LST / ERC-4626 rebase arb (Lane B, read-only, ships DISARMED).
 *
 * The closed formula Q* = e·D / 2k sized every route from a STATIC pool depth D, vault buffer and flash cap. Here the
 * route is sized NUMERICALLY against an EXACT quote of the pool read on-chain at the scan's witnessed head:
 *   - V3 pool: slot0 + liquidity() + fee() + tickSpacing() in the head read, then ticks(t).liquidityNet for the next
 *     `tickScanCount` spacing boundaries in the swap's direction, PINNED to that same block (and slot0 / liquidity
 *     re-read there and required to match). Beyond the last read boundary nothing is assumed: a size that would cross
 *     it is infeasible (binding "pool_range").
 *   - V2 pool: getReserves() of the head read, constant-product getAmountOut.
 *   - vault capacity: redeem side = the asset balance of the redeem buffer (default the vault); deposit side =
 *     maxDeposit(receiver). Flash lender liquidity = the asset balance of the lender's holder (Aave aToken, Balancer /
 *     Morpho vault). The owner's maxFlashLoanUsd is a hard ceiling and is never raised.
 * Exact quote: a minimal copy of univ4_fluid_bot/univ4_fluid_runner.mjs::quoteEvmV3V4ExactTwin (no hook fee) and
 * univ4_fluid_bot/flashloan_optimal_sizer.mjs::tickToSqrtPriceX96 (TickMath). Other bots are not edited.
 */
import { WAD, BPS, SafetyError, defineFn, callMany, toQuantity, FN_SLOT0, mulDivFloor, mulDivCeil, minBig } from "./rpc_safety.mjs";

export const FN_POOL_LIQUIDITY = defineFn("liquidity()", [], ["uint128"]);
export const FN_POOL_FEE = defineFn("fee()", [], ["uint24"]);
export const FN_POOL_TICK_SPACING = defineFn("tickSpacing()", [], ["int24"]);
export const FN_POOL_TICKS = defineFn("ticks(int24)", ["int24"], ["uint128", "int128", "uint256", "uint256", "int56", "uint160", "uint32", "bool"]);
export const FN_BALANCE_OF = defineFn("balanceOf(address)", ["address"], ["uint256"]);
export const FN_MAX_DEPOSIT = defineFn("maxDeposit(address)", ["address"], ["uint256"]);

export const SIZING_LIVE = "live_onchain";
export const SIZING_STATIC_FALLBACK = "static_fallback";
export const DEFAULT_TICK_SCAN_COUNT = 64;
export const MAX_TICK_SCAN_COUNT = 128;

const PPM = 1_000_000n;
const MAX_U128 = (1n << 128n) - 1n;
const MIN_TICK = -887_272n;
const MAX_TICK = 887_272n;
const ceilDivPos = (n, d) => (n === 0n ? 0n : (n + d - 1n) / d);
// Q128.128 multipliers for sqrt(1.0001^-2^bit), Uniswap TickMath (same constants in v3-core and v4-core).
const TICK_FACTORS = [
  0xfffcb933bd6fad37aa2d162d1a594001n, 0xfff97272373d413259a46990580e213an, 0xfff2e50f5f656932ef12357cf3c7fdccn,
  0xffe5caca7e10e4e61c3624eaa0941cd0n, 0xffcb9843d60f6159c9db58835c926644n, 0xff973b41fa98c081472e6896dfb254c0n,
  0xff2ea16466c96a3843ec78b326b52861n, 0xfe5dee046a99a2a811c461f1969c3053n, 0xfcbe86c7900a88aedcffc83b479aa3a4n,
  0xf987a7253ac413176f2b074cf7815e54n, 0xf3392b0822b70005940c7a398e4b70f3n, 0xe7159475a2c29b7443b29c7fa6e889d9n,
  0xd097f3bdfd2022b8845ad8f792aa5825n, 0xa9f746462d870fdf8a65dc1f90e061e5n, 0x70d869a156d2a1b890bb3df62baf32f7n,
  0x31be135f97d08fd981231505542fcfa6n, 0x9aa508b5b7a84e1c677de54f3e99bc9n, 0x5d6af8dedb81196699c329225ee604n,
  0x2216e584f5fa1ea926041bedfe98n, 0x48a170391f7dc42444e8fa2n,
];

/** Exact TickMath.getSqrtRatioAtTick(int24) in Q64.96. */
export function sqrtPriceAtTick(tick) {
  const t = BigInt(tick);
  if (t < MIN_TICK || t > MAX_TICK) throw new SafetyError("INVALID_INPUT", "tick out of range");
  let ratio = 1n << 128n;
  let bits = t < 0n ? -t : t;
  for (const factor of TICK_FACTORS) {
    if (bits & 1n) ratio = (ratio * factor) >> 128n;
    bits >>= 1n;
  }
  if (t > 0n) ratio = ((1n << 256n) - 1n) / ratio;
  return ceilDivPos(ratio, 1n << 32n);
}

const delta0 = (lo, hi, l, up) => (up ? ceilDivPos(ceilDivPos((l * (hi - lo)) << 96n, hi), lo) : ((l * (hi - lo)) << 96n) / hi / lo);
const delta1 = (lo, hi, l, up) => (up ? ceilDivPos(l * (hi - lo), 1n << 96n) : (l * (hi - lo)) >> 96n);

/**
 * Exact Uniswap V3 exact-input quote over the READ tick boundaries `ticks` ([[sqrtX96, liquidityNet], ...] in the swap's
 * direction) up to `limitX96`. Returns the output, or null when `amountIn` cannot be filled before `limitX96`.
 */
export function quoteV3ExactIn(amountIn, { sqrtPriceX96, liquidity, zeroForOne, feePpm, ticks, limitX96 }) {
  let s = sqrtPriceX96;
  let l = liquidity;
  let rem = amountIn;
  let out = 0n;
  let i = 0;
  while (rem > 0n) {
    if (s === limitX96) return null;
    const tick = i < ticks.length ? ticks[i] : null;
    const target = tick ? tick[0] : limitX96;
    if (l === 0n) {
      s = target;
    } else if (target !== s) {
      const lessFee = (rem * (PPM - feePpm)) / PPM;
      const toTarget = zeroForOne ? delta0(target, s, l, true) : delta1(s, target, l, true);
      const reached = toTarget <= lessFee;
      const next = reached ? target : zeroForOne
        ? ceilDivPos((l << 96n) * s, (l << 96n) + lessFee * s)
        : s + ((lessFee << 96n) / l);
      const stepIn = reached ? toTarget : zeroForOne ? delta0(next, s, l, true) : delta1(s, next, l, true);
      const fee = reached ? ceilDivPos(stepIn * feePpm, PPM - feePpm) : rem - stepIn;
      if (stepIn + fee > rem) throw new SafetyError("QUOTE_INVARIANT", "V3 step spent more than remains");
      out += zeroForOne ? delta1(next, s, l, false) : delta0(s, next, l, false);
      rem -= stepIn + fee;
      s = next;
    }
    if (tick && s === target) {
      l = zeroForOne ? l - tick[1] : l + tick[1];
      if (l < 0n || l > MAX_U128) throw new SafetyError("QUOTE_INVARIANT", "tick crossing drives liquidity out of range");
      i += 1;
    }
  }
  return out;
}

/** Exact UniswapV2Library.getAmountOut with a `feeBps` pool fee. */
export function quoteV2ExactIn(amountIn, reserveIn, reserveOut, feeBps) {
  const inWithFee = amountIn * (BPS - feeBps);
  return (inWithFee * reserveOut) / (reserveIn * BPS + inWithFee);
}

/** The `count` spacing boundaries a V3 swap crosses from `tick`, in order, plus the next one (the read range's end). */
export function v3Boundaries(tick, spacing, zeroForOne, count) {
  const t = BigInt(tick);
  const sp = BigInt(spacing);
  if (sp <= 0n) throw new SafetyError("INVALID_INPUT", "tickSpacing must be positive");
  const lower = t - (((t % sp) + sp) % sp);
  const out = [];
  for (let k = 0n; k <= BigInt(count); k++) {
    const b = zeroForOne ? lower - k * sp : lower + (k + 1n) * sp;
    if (b < MIN_TICK || b > MAX_TICK) throw new SafetyError("TICK_RANGE_EDGE", "read range reaches the tick bounds");
    out.push(b);
  }
  return out;
}

/**
 * Round 2 of a live-depth V3 read: ticks(b).liquidityNet for each boundary, plus slot0 + liquidity again, all PINNED to
 * the witnessed head block. Throws when anything is missing or the pool state differs from the head read.
 */
export async function readV3TicksAtBlock(rpc, blockNumber, { pool, boundaries, sqrtPriceX96, liquidity }) {
  const items = [{ target: pool, fn: FN_SLOT0 }, { target: pool, fn: FN_POOL_LIQUIDITY }, ...boundaries.slice(0, -1).map((b) => ({ target: pool, fn: FN_POOL_TICKS, args: [b] }))];
  const replies = await callMany(rpc, items, { blockTag: toQuantity(blockNumber) });
  if (replies.some((r) => !r.ok)) throw new SafetyError("LIVE_DEPTH_READ_FAILED", "a pinned tick read reverted");
  if (replies[0].value[0] !== sqrtPriceX96 || replies[1].value[0] !== liquidity) {
    throw new SafetyError("LIVE_DEPTH_STATE_MISMATCH", "pool state at the pinned block differs from the head read");
  }
  return replies.slice(2).map((r, k) => [sqrtPriceAtTick(boundaries[k]), r.value[1]]);
}

/**
 * Numerically optimal borrow (asset raw units) of one rebase route against the exact quote. `route`:
 *   { buyDexRedeem, newRateWad, vaultFeeBps, flashFeeBps, quote(amountIn) -> out | null, vaultCapRaw, lenderRaw, maxFlashRaw }
 * BUY_DEX_REDEEM: asset -> shares on the pool, redeem at newRate (assets drawn <= vaultCapRaw).
 * DEPOSIT_VAULT_SELL_DEX: deposit asset (<= vaultCapRaw) at newRate, sell the shares on the pool.
 * Returns { amountRaw, profitRaw, drawRaw (vault capacity used), binding } with binding one of lender_liquidity | max_flash_loan | vault_capacity |
 * pool_range | interior.
 */
export function sizeRebaseRouteExact(route) {
  const { buyDexRedeem, newRateWad, vaultFeeBps, flashFeeBps, quote, vaultCapRaw, lenderRaw, maxFlashRaw } = route;
  const evalAt = (a) => {
    const repay = a + mulDivCeil(a, flashFeeBps, BPS);
    if (buyDexRedeem) {
      const shares = quote(a);
      if (shares === null) return { fail: "pool_range" };
      const assets = mulDivFloor(shares, newRateWad, WAD);
      if (assets > vaultCapRaw) return { fail: "vault_capacity" };
      return { profit: assets - mulDivCeil(assets, vaultFeeBps, BPS) - repay, draw: assets };
    }
    if (a > vaultCapRaw) return { fail: "vault_capacity" };
    const minted = mulDivFloor(a, WAD, newRateWad);
    const out = quote(minted - mulDivCeil(minted, vaultFeeBps, BPS));
    if (out === null) return { fail: "pool_range" };
    return { profit: out - repay, draw: a };
  };
  let binding = lenderRaw <= maxFlashRaw ? "lender_liquidity" : "max_flash_loan";
  let hi = minBig(lenderRaw, maxFlashRaw);
  if (hi <= 0n) return { amountRaw: 0n, profitRaw: 0n, drawRaw: 0n, binding };
  const atHi = evalAt(hi);
  if (atHi.fail) {
    // every constraint is monotone in the borrow: bisect the largest feasible amount; the binding constraint is the one
    // that fails just past it
    let lo = 0n;
    let h = hi;
    while (h - lo > 1n) {
      const m = (lo + h) / 2n;
      if (evalAt(m).fail) h = m;
      else lo = m;
    }
    hi = lo;
    binding = evalAt(h).fail ?? atHi.fail;
  }
  // the exact profit is concave in the borrow (concave AMM output, linear redeem / fees): ternary search, then the window
  let lo = 0n;
  let h = hi;
  while (h - lo > 4n) {
    const m1 = lo + (h - lo) / 3n;
    const m2 = h - (h - lo) / 3n;
    if (evalAt(m1).profit < evalAt(m2).profit) lo = m1;
    else h = m2;
  }
  let best = { amountRaw: 0n, profitRaw: 0n, drawRaw: 0n };
  for (let a = lo; a <= h; a++) {
    const r = evalAt(a);
    if (r.profit > best.profitRaw) best = { amountRaw: a, profitRaw: r.profit, drawRaw: r.draw };
  }
  // integer rounding in the quote leaves a few-wei noise near a cap: within 1 ppm of it, the cap is what binds
  return { ...best, binding: hi - best.amountRaw <= hi / 1_000_000n ? binding : "interior" };
}
