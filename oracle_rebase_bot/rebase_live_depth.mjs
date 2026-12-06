/**
 * W68 live-depth sizing for the LST / ERC-4626 rebase arb (Lane B, read-only, ships DISARMED).
 *
 * The closed formula Q* = e·D / 2k sized every route from a STATIC pool depth D, vault buffer and flash cap. Here the
 * route is sized NUMERICALLY against an EXACT quote of the pool read on-chain at the scan's witnessed head:
 *   - V3 pool: slot0 + liquidity() + fee() + tickSpacing() in the head read (slot0's price must lie in its tick), and
 *     liquidityNet for the next `tickScanCount` spacing boundaries in the swap's direction. Those come either from the
 *     SAME head multicall (tickBitmap words + the initialized ticks around the previous scan's tick, prefetched: one
 *     block by construction) or, when that prefetch does not cover them, from ONE multicall for all rows PINNED to the
 *     head block (slot0 / tick / liquidity re-read there and required to match). The quote stops where Uniswap's swap
 *     loop stops (initialized ticks, bitmap word ends). Beyond the last read boundary nothing is assumed: a size that
 *     would cross it is infeasible (binding "pool_range").
 *   - V2 pool: getReserves() of the head read, constant-product getAmountOut.
 *   - vault capacity: redeem side = the asset balance of the redeem buffer (default the vault); deposit side =
 *     maxDeposit(receiver). Flash lender liquidity = the asset balance of the lender's holder (Aave aToken, Balancer /
 *     Morpho vault). The owner's maxFlashLoanUsd is a hard ceiling and is never raised.
 * Exact quote: a minimal copy of univ4_fluid_bot/univ4_fluid_runner.mjs::quoteEvmV3V4ExactTwin (no hook fee) and
 * univ4_fluid_bot/flashloan_optimal_sizer.mjs::tickToSqrtPriceX96 (TickMath). Other bots are not edited.
 */
import { WAD, BPS, SafetyError, defineFn, FN_SLOT0, mulDivFloor, mulDivCeil, minBig } from "./rpc_safety.mjs";

export const FN_POOL_LIQUIDITY = defineFn("liquidity()", [], ["uint128"]);
export const FN_POOL_FEE = defineFn("fee()", [], ["uint24"]);
export const FN_POOL_TICK_SPACING = defineFn("tickSpacing()", [], ["int24"]);
export const FN_POOL_TICKS = defineFn("ticks(int24)", ["int24"], ["uint128", "int128", "uint256", "uint256", "int56", "uint160", "uint32", "bool"]);
export const FN_BALANCE_OF = defineFn("balanceOf(address)", ["address"], ["uint256"]);
export const FN_MAX_DEPOSIT = defineFn("maxDeposit(address)", ["address"], ["uint256"]);
export const FN_TICK_BITMAP = defineFn("tickBitmap(int16)", ["int16"], ["uint256"]);

export const SIZING_LIVE = "live_onchain";
export const SIZING_STATIC_FALLBACK = "static_fallback";
export const DEFAULT_TICK_SCAN_COUNT = 64;
export const MAX_TICK_SCAN_COUNT = 128;

const PPM = 1_000_000n;
const MAX_U128 = (1n << 128n) - 1n;
export const MIN_TICK = -887_272n; // TickMath.MIN_TICK
export const MAX_TICK = 887_272n; // TickMath.MAX_TICK
// UniswapV3Factory.enableFeeAmount: require(tickSpacing > 0 && tickSpacing < 16384). A pool reporting anything else is
// not a V3 pool: its row is refused before its spacing ever reaches the tick cache or a tick / bitmap read.
export const MAX_V3_TICK_SPACING = 16_383n;
export const INT16_MIN = -32_768n;
export const INT16_MAX = 32_767n;
export const MIN_SQRT_RATIO = 4_295_128_739n; // TickMath.MIN_SQRT_RATIO = sqrtAtTick(MIN_TICK)
export const MAX_SQRT_RATIO = 1_461_446_703_485_210_103_287_273_052_203_988_822_378_723_970_342n; // sqrtAtTick(MAX_TICK)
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
const inSqrtRange = (x) => typeof x === "bigint" && x >= MIN_SQRT_RATIO && x <= MAX_SQRT_RATIO;
const bad = (msg) => new SafetyError("INVALID_INPUT", msg);

/**
 * slot0 consistency (the guard univ4's source applies to its pool reads): sqrtPriceX96 lies in
 * [sqrtAtTick(tick), sqrtAtTick(tick + 1)]. The upper end is the exact boundary state a zeroForOne swap leaves when it
 * stops on an initialized tick (tick = boundary - 1). Anything else is not a Uniswap V3 slot0: refuse the row.
 */
export function assertSlot0Consistent(sqrtPriceX96, tick) {
  const t = BigInt(tick);
  if (t < MIN_TICK || t >= MAX_TICK || !inSqrtRange(sqrtPriceX96) || sqrtPriceX96 < sqrtPriceAtTick(t) || sqrtPriceX96 > sqrtPriceAtTick(t + 1n)) {
    throw new SafetyError("LIVE_DEPTH_SLOT0_INCONSISTENT", "slot0 sqrtPriceX96 does not lie in its tick's range");
  }
}

/**
 * The guards of univ4_fluid_runner.mjs::quoteEvmV3V4ExactTwin: fee below 1,000,000 ppm, prices in TickMath range, the
 * limit strictly beyond the price in the swap's direction, ticks running strictly in that direction (the first may sit
 * exactly on the price: the boundary state). Throws INVALID_INPUT.
 */
export function validateV3Pool({ sqrtPriceX96: s, liquidity, zeroForOne, feePpm, ticks, limitX96 }) {
  if (typeof zeroForOne !== "boolean") throw bad("zeroForOne must be a boolean");
  if (typeof feePpm !== "bigint" || feePpm < 0n || feePpm >= PPM) throw bad("V3 fee must be below 1,000,000 ppm");
  if (typeof liquidity !== "bigint" || liquidity < 0n || liquidity > MAX_U128) throw bad("V3 liquidity out of range");
  if (!inSqrtRange(s) || !inSqrtRange(limitX96) || (zeroForOne ? limitX96 >= s : limitX96 <= s)) {
    throw bad("sqrt price / limit out of range, or the limit is not beyond the price in the swap's direction");
  }
  if (!Array.isArray(ticks)) throw bad("ticks must be an array");
  let prev = s;
  for (let k = 0; k < ticks.length; k++) {
    const v = ticks[k]?.[0];
    if (!inSqrtRange(v) || typeof ticks[k][1] !== "bigint" || !(zeroForOne ? (k === 0 ? v <= prev : v < prev) : (k === 0 ? v >= prev : v > prev))) {
      throw bad("ticks must run strictly in the swap's direction from the price");
    }
    prev = v;
  }
}

/**
 * Exact Uniswap V3 exact-input quote over the READ tick stops `ticks` ([[sqrtX96, liquidityNet], ...] in the swap's
 * direction) up to `limitX96` (a stop beyond the limit is never reached). Returns the output, or null when `amountIn`
 * cannot be filled before `limitX96`.
 */
export function quoteV3ExactIn(amountIn, pool) {
  validateV3Pool(pool);
  if (typeof amountIn !== "bigint" || amountIn < 0n) throw bad("amountIn must be a non-negative bigint");
  const { zeroForOne, feePpm, ticks, limitX96 } = pool;
  let s = pool.sqrtPriceX96;
  let l = pool.liquidity;
  let rem = amountIn;
  let out = 0n;
  let i = 0;
  while (rem > 0n) {
    if (s === limitX96) return null;
    const tick = i < ticks.length && (zeroForOne ? ticks[i][0] >= limitX96 : ticks[i][0] <= limitX96) ? ticks[i] : null;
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
      // per step, the price moves toward the target and never past it
      if (zeroForOne ? next > s || next < target : next < s || next > target) throw new SafetyError("QUOTE_INVARIANT", "V3 step left [price, target]");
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
  if (sp <= 0n || sp > MAX_V3_TICK_SPACING) throw new SafetyError("LIVE_DEPTH_POOL_INVALID", "tickSpacing is not a V3 spacing");
  const lower = t - (((t % sp) + sp) % sp);
  const out = [];
  for (let k = 0n; k <= BigInt(count); k++) {
    const b = zeroForOne ? lower - k * sp : lower + (k + 1n) * sp;
    if (b < MIN_TICK || b > MAX_TICK) throw new SafetyError("TICK_RANGE_EDGE", "read range reaches the tick bounds");
    out.push(b);
  }
  return out;
}

/** The tick-bitmap words (int16) holding every boundary within `count` spacings of `tick`, either direction. */
export function v3BitmapWords(tick, spacing, count) {
  const sp = BigInt(spacing);
  const c = BigInt(tick) / sp - (BigInt(tick) % sp < 0n ? 1n : 0n); // floor
  const out = [];
  for (let w = (c - BigInt(count) - 1n) >> 8n; w <= (c + BigInt(count) + 1n) >> 8n; w++) out.push(w);
  return out;
}

/**
 * The stops of Uniswap V3's swap loop among the read `boundaries` (all but the last, the read range's end), from
 * `info[k] = { net, initialized }`: TickBitmap.nextInitializedTickWithinOneWord stops ONLY at initialized ticks and at
 * a bitmap word's end (compressed bit 0 going down, bit 255 going up). Stopping at every spacing boundary instead would
 * round differently from the chain (and cost a step each).
 */
export function v3OnChainStops(boundaries, spacing, zeroForOne, info) {
  const sp = BigInt(spacing);
  const end = zeroForOne ? 0n : 255n;
  const out = [];
  for (let k = 0; k < boundaries.length - 1; k++) {
    const { net, initialized } = info[k];
    if (!initialized && net !== 0n) throw new SafetyError("LIVE_DEPTH_STATE_MISMATCH", "an uninitialized tick carries liquidityNet");
    if (initialized || ((boundaries[k] / sp) & 255n) === end) out.push([sqrtPriceAtTick(boundaries[k]), net]);
  }
  return out;
}

const tickInfo = (v) => ({ net: v[1], initialized: v[7] });

/**
 * Plan the tick data of one V3 row. `head` = what the head multicall read in ONE block: { sqrtPriceX96, tick, liquidity,
 * tickSpacing, bitmap: Map(word -> bits), pre: Map(tick -> ticks() reply) } (bitmap / pre are the prefetch around the
 * previous scan's tick, possibly empty). When the bitmap covers every boundary and every initialized one was prefetched,
 * the data is complete in that one block: `{ info }`, no second read. Otherwise `{ items, finish }`: `items` are read
 * PINNED to the head block (slot0 + liquidity again, then the missing ticks) and `finish(replies)` checks them and
 * returns `info`: a pool whose price, tick or liquidity differ there is LIVE_DEPTH_STATE_MISMATCH.
 */
export function planV3Ticks(pool, head, boundaries) {
  const sp = BigInt(head.tickSpacing);
  const inner = boundaries.slice(0, -1);
  const flags = inner.map((b) => {
    const c = b / sp;
    const bits = head.bitmap?.get(c >> 8n);
    return bits === undefined ? null : ((bits >> (c & 255n)) & 1n) === 1n;
  });
  const covered = flags.every((f) => f !== null);
  const known = inner.map((b, k) => {
    if (!covered) return null;
    if (!flags[k]) return { net: 0n, initialized: false };
    const p = head.pre?.get(b);
    return p && p.initialized ? p : null;
  });
  if (known.every(Boolean)) return { info: known, items: [] };
  const want = inner.filter((b, k) => known[k] === null);
  const items = [{ target: pool, fn: FN_SLOT0 }, { target: pool, fn: FN_POOL_LIQUIDITY }, ...want.map((b) => ({ target: pool, fn: FN_POOL_TICKS, args: [b] }))];
  const finish = (replies) => {
    if (!Array.isArray(replies) || replies.length !== items.length || replies.some((r) => !r.ok)) throw new SafetyError("LIVE_DEPTH_READ_FAILED", "a pinned tick read failed");
    if (replies[0].value[0] !== head.sqrtPriceX96 || replies[0].value[1] !== head.tick || replies[1].value[0] !== head.liquidity) {
      throw new SafetyError("LIVE_DEPTH_STATE_MISMATCH", "pool state at the pinned block differs from the head read");
    }
    const got = new Map(want.map((b, k) => [b, tickInfo(replies[k + 2].value)]));
    if (covered && [...got.values()].some((t) => !t.initialized)) throw new SafetyError("LIVE_DEPTH_STATE_MISMATCH", "the bitmap and ticks() disagree");
    return inner.map((b, k) => known[k] ?? got.get(b));
  };
  return { items, finish };
}

/**
 * Numerically optimal borrow (asset raw units) of one rebase route against the exact quote. `route`:
 *   { buyDexRedeem, newRateWad, vaultScale, assetScale, vaultFeeBps, flashFeeBps, quote(amountIn) -> out | null,
 *     vaultCapRaw, lenderRaw, maxFlashRaw }
 * `newRateWad` is HUMAN asset per HUMAN share (WAD, the unit the pool rate is decoded to); `vaultScale` / `assetScale`
 * are 10^decimals of the share and the asset, so raw shares <-> raw assets is exact on mixed-decimal pools.
 * BUY_DEX_REDEEM: asset -> shares on the pool, redeem at newRate (assets drawn <= vaultCapRaw).
 * DEPOSIT_VAULT_SELL_DEX: deposit asset (<= vaultCapRaw) at newRate, sell the shares on the pool.
 * Returns { amountRaw, profitRaw, drawRaw (vault capacity used), binding } with binding one of lender_liquidity |
 * max_flash_loan | vault_capacity | pool_range | interior.
 */
export function sizeRebaseRouteExact(route) {
  const { buyDexRedeem, newRateWad, vaultScale, assetScale, vaultFeeBps, flashFeeBps, quote, vaultCapRaw, lenderRaw, maxFlashRaw } = route;
  for (const [k, x] of [["newRateWad", newRateWad], ["vaultScale", vaultScale], ["assetScale", assetScale]]) {
    if (typeof x !== "bigint" || x <= 0n) throw bad(`${k} must be a positive bigint`);
  }
  const redeemDen = WAD * vaultScale;
  const mintDen = newRateWad * assetScale;
  const evalAt = (a) => {
    const repay = a + mulDivCeil(a, flashFeeBps, BPS);
    if (buyDexRedeem) {
      const shares = quote(a);
      if (shares === null) return { fail: "pool_range" };
      const assets = mulDivFloor(shares * newRateWad, assetScale, redeemDen);
      if (assets > vaultCapRaw) return { fail: "vault_capacity" };
      return { profit: assets - mulDivCeil(assets, vaultFeeBps, BPS) - repay, draw: assets };
    }
    if (a > vaultCapRaw) return { fail: "vault_capacity" };
    const minted = mulDivFloor(a * WAD, vaultScale, mintDen);
    const out = quote(minted - mulDivCeil(minted, vaultFeeBps, BPS));
    if (out === null) return { fail: "pool_range" };
    return { profit: out - repay, draw: a };
  };
  let binding = lenderRaw <= maxFlashRaw ? "lender_liquidity" : "max_flash_loan";
  let hi = minBig(lenderRaw, maxFlashRaw);
  if (!buyDexRedeem && vaultCapRaw < hi) {
    hi = vaultCapRaw; // the deposit draws the borrow itself: its cap is exact, no bisection
    binding = "vault_capacity";
  }
  if (hi <= 0n) return { amountRaw: 0n, profitRaw: 0n, drawRaw: 0n, binding };
  const atHi = evalAt(hi);
  if (atHi.fail) {
    // every constraint is monotone in the borrow: bisect the largest feasible amount (lo stays feasible) to ~1e-8 of
    // the cap; the binding constraint is the one that fails just past it
    let lo = 0n;
    let h = hi;
    const tol = 1n + (hi >> 27n);
    while (h - lo > tol) {
      const m = (lo + h) / 2n;
      if (evalAt(m).fail) h = m;
      else lo = m;
    }
    hi = lo;
    binding = evalAt(h).fail ?? atHi.fail;
  }
  // the exact profit is concave in the borrow (concave AMM output, linear redeem / fees): golden-section search (one
  // quote per step, comparing WIDELY spaced points, so the raw-unit rounding of the output never steers it) to ~6e-8
  // of the range. A sizing error d costs ~(d / Q*)^2 of the profit: the wei-exact search this replaces bought nothing
  // but ~6x the quotes.
  const P = (a) => evalAt(a).profit;
  const width = 8n + (hi >> 24n);
  const G = 618_034n; // (sqrt(5) - 1) / 2, ppm
  let lo = 0n;
  let h = hi;
  let x1 = h - ((h - lo) * G) / PPM;
  let x2 = lo + ((h - lo) * G) / PPM;
  let f1 = P(x1);
  let f2 = P(x2);
  while (h - lo > width) {
    if (f1 < f2) {
      lo = x1;
      x1 = x2;
      f1 = f2;
      x2 = lo + ((h - lo) * G) / PPM;
      if (x2 <= x1) x2 = x1 + 1n;
      f2 = P(x2);
    } else {
      h = x2;
      x2 = x1;
      f2 = f1;
      x1 = h - ((h - lo) * G) / PPM;
      if (x1 >= x2) x1 = x2 - 1n;
      f1 = P(x1);
    }
  }
  const cands = h - lo <= 8n ? Array.from({ length: Number(h - lo) + 1 }, (_, k) => lo + BigInt(k)) : [lo, x1, x2, h];
  if (cands[cands.length - 1] !== hi) cands.push(hi);
  let best = { amountRaw: 0n, profitRaw: 0n, drawRaw: 0n };
  for (const a of cands) {
    const r = evalAt(a);
    if (r.profit > best.profitRaw) best = { amountRaw: a, profitRaw: r.profit, drawRaw: r.draw };
  }
  // integer rounding in the quote leaves a few-wei noise near a cap: within 1 ppm of it, the cap is what binds
  return { ...best, binding: hi - best.amountRaw <= hi / 1_000_000n ? binding : "interior" };
}
