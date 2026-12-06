/**
 * APEX MEV kit v3 — exact-BigInt multi-pool split-swap and 2-hop bridge router for seized liquidation collateral
 * (WHYPE / wstHYPE / kHYPE / UBTC -> debt asset). PLANNING ONLY: pure functions, no I/O, no keys, no broadcasts.
 *
 * Pools (all amounts BigInt raw token units, every pool quoted exact-input in the swap direction):
 *   { id, kind: "v2", reserveIn, reserveOut, feeBps }                          constant product (UniswapV2 getAmountOut)
 *   { id, kind: "v3", sqrtPriceX96, feePpm, zeroForOne, ranges: [{ liquidity, sqrtTargetX96 }, ...] }
 *       concentrated liquidity: `ranges` are the initialized-tick segments in swap order, the first one starting at the
 *       current price; each step is Uniswap V3 SwapMath.computeSwapStep exactly (v3_local_sizer's SqrtPriceMath)
 * Bridges: { id, via, hops: [[pools collateral->via], [pools via->debt]] }: each hop is itself split optimally, and the
 * composition is exact because the second hop's best output is monotone in the first hop's output.
 *
 * Optimizer: discrete water-filling (greedy marginal-output chunks) refined by halving pairwise transfers, then compared
 * with every all-in single venue and the direct-only split. The result is the best of those candidates, so its output is
 * >= the best single-pool output for every input size (the invariant the tests check), and its leg amounts always sum to
 * exactly amountIn. A pool with a zero reserve / liquidity, an invalid field, or a size it cannot absorb is fail-closed
 * (quote null); duplicate pool ids across venues make the whole request invalid (two venues would double-spend one pool).
 */
import { FEE_DEN, amount0Delta, amount1Delta, nextSqrtFromAmount0RoundingUp, nextSqrtFromAmount1RoundingDown } from "./v3_local_sizer.mjs";

export const LIVE_ORDER_CAPABLE = false;
const BPS = 10_000n;
const positive = (n) => typeof n === "bigint" && n > 0n;
const nonnegative = (n) => typeof n === "bigint" && n >= 0n;
const mulDivUp = (a, b, d) => (a * b + d - 1n) / d;

/**
 * The comparison key of a pool / bridge / borrower / feed id, "" when the value is not an id. The one rule every v3
 * planner applies (duplicate checks and lookups compare this key, never the raw spelling; outputs keep the caller's):
 *   1. REJECTED (""): anything that is not a string, the empty string, and a string with leading or trailing
 *      whitespace. A padded id is never trimmed: the plan would emit the padded spelling, which is no address on chain.
 *   2. FOLDED: exactly 40 hex digits (a 20-byte address) or exactly 64 hex digits (a 32-byte feed / market id), with
 *      or without a "0x" / "0X" prefix, becomes "0x" + the digits lower-cased. So the EIP-55, lower-case, upper-case
 *      and prefix-less (Pyth Hermes) spellings of one address or one feed are ONE id.
 *   3. KEPT BYTE FOR BYTE: every other string ("WHYPE", a base58 id, a short "0xabc", a composite "a:0xAb…"). It is
 *      NOT case-folded, because such ids are case-sensitive: "Abc" and "abc" are two ids.
 */
const HEX_ID = /^(?:0[xX])?([0-9a-fA-F]{40}|[0-9a-fA-F]{64})$/;
export function canonicalId(id) {
  if (typeof id !== "string" || id === "" || id !== id.trim()) return "";
  const hex = HEX_ID.exec(id);
  return hex ? `0x${hex[1].toLowerCase()}` : id;
}

function validV2(p) {
  return positive(p.reserveIn) && positive(p.reserveOut) && nonnegative(p.feeBps) && p.feeBps < BPS;
}

function validV3(p) {
  if (!positive(p.sqrtPriceX96) || !Number.isInteger(p.feePpm) || p.feePpm < 0 || p.feePpm >= 1_000_000 ||
      typeof p.zeroForOne !== "boolean" || !Array.isArray(p.ranges) || !p.ranges.length) return false;
  let sqrt = p.sqrtPriceX96;
  let anyLiquidity = false;
  for (const r of p.ranges) {
    if (!nonnegative(r?.liquidity) || !positive(r.sqrtTargetX96)) return false;
    if (p.zeroForOne ? r.sqrtTargetX96 >= sqrt : r.sqrtTargetX96 <= sqrt) return false;
    if (r.liquidity > 0n) anyLiquidity = true;
    sqrt = r.sqrtTargetX96;
  }
  return anyLiquidity;
}

/** Validates a pool; null when it is unusable (fail closed). */
export function normalizePool(pool) {
  if (!pool || !canonicalId(pool.id)) return null;
  if (pool.kind === "v2") return validV2(pool) ? pool : null;
  if (pool.kind === "v3") return validV3(pool) ? pool : null;
  return null;
}

/** UniswapV2-style getAmountOut with a bps fee. */
export function quoteV2({ reserveIn, reserveOut, feeBps }, amountIn) {
  const inWithFee = amountIn * (BPS - feeBps);
  return reserveOut * inWithFee / (reserveIn * BPS + inWithFee);
}

/** Exact-input swap across the pool's tick ranges; null when the ranges cannot absorb the whole input. */
export function quoteV3({ sqrtPriceX96, feePpm, zeroForOne, ranges }, amountIn) {
  const fee = BigInt(feePpm);
  let sqrt = sqrtPriceX96;
  let remaining = amountIn;
  let out = 0n;
  for (const { liquidity, sqrtTargetX96: target } of ranges) {
    if (remaining === 0n) break;
    if (liquidity === 0n) {
      sqrt = target;
      continue;
    }
    const lessFee = remaining * (FEE_DEN - fee) / FEE_DEN;
    const toTarget = zeroForOne ? amount0Delta(target, sqrt, liquidity, true) : amount1Delta(sqrt, target, liquidity, true);
    if (toTarget === null) return null;
    let next;
    let stepIn;
    if (lessFee >= toTarget) {
      next = target;
      stepIn = toTarget;
    } else {
      next = zeroForOne
        ? nextSqrtFromAmount0RoundingUp(sqrt, liquidity, lessFee, true)
        : nextSqrtFromAmount1RoundingDown(sqrt, liquidity, lessFee, true);
      if (next === null) return null;
      stepIn = zeroForOne ? amount0Delta(next, sqrt, liquidity, true) : amount1Delta(sqrt, next, liquidity, true);
    }
    const stepOut = zeroForOne ? amount1Delta(next, sqrt, liquidity, false) : amount0Delta(sqrt, next, liquidity, false);
    if (stepIn === null || stepOut === null) return null;
    const feeAmount = next !== target ? remaining - stepIn : mulDivUp(stepIn, fee, FEE_DEN - fee);
    out += stepOut;
    sqrt = next;
    if (next !== target || stepIn + feeAmount >= remaining) {
      remaining = 0n;
      break;
    }
    remaining -= stepIn + feeAmount;
  }
  return remaining === 0n ? out : null;
}

/** Output of one validated pool for `amountIn` (0n in -> 0n out); null when infeasible. */
export function quotePool(pool, amountIn) {
  if (amountIn === 0n) return 0n;
  if (!positive(amountIn)) return null;
  return pool.kind === "v2" ? quoteV2(pool, amountIn) : quoteV3(pool, amountIn);
}

// ------------------------------------------------------------------------------------------------- split engine
function makeBudget(workLimit) {
  return { left: workLimit };
}

/**
 * venues: [{ quote(x) -> bigint | null }]. Returns { alloc, out, total } with sum(alloc) === amount, or null when no
 * allocation is feasible. Deterministic: ties go to the lower venue index.
 */
function waterFill(venues, amount, { chunks, budget, refineBits = 256 }) {
  const n = venues.length;
  const alloc = Array(n).fill(0n);
  const out = Array(n).fill(0n);
  let step = amount / BigInt(chunks);
  if (step === 0n) step = 1n;
  let remaining = amount;
  let chunk = step;
  while (remaining > 0n) {
    if (budget.left <= 0) return null;                   // workLimit is a hard cap: the singles remain candidates
    const c = remaining < chunk ? remaining : chunk;
    let pick = -1;
    let pickOut = 0n;
    let pickGain = 0n;
    for (let i = 0; i < n; i++) {
      budget.left--;
      const next = venues[i].quote(alloc[i] + c);
      if (next === null) continue;
      const gain = next - out[i];
      if (pick < 0 || gain > pickGain) [pick, pickOut, pickGain] = [i, next, gain];
    }
    if (pick < 0) {
      // Near capacity no venue may absorb a whole chunk: halve it down to one raw unit before giving up.
      if (c === 1n) return null;
      chunk = c / 2n;
      continue;
    }
    alloc[pick] += c;
    out[pick] = pickOut;
    remaining -= c;
  }
  // Pairwise transfer refinement with halving step sizes down to minStep (one raw unit at the top level).
  const minStep = (amount >> BigInt(refineBits)) > 0n ? amount >> BigInt(refineBits) : 1n;
  for (let s = step; s >= minStep && budget.left > 0; s /= 2n) {
    let improved = true;
    while (improved && budget.left > 0) {
      improved = false;
      for (let i = 0; i < n && budget.left > 0; i++) {
        if (alloc[i] < s) continue;
        const fromOut = venues[i].quote(alloc[i] - s);
        budget.left--;
        if (fromOut === null) continue;
        for (let j = 0; j < n && budget.left > 0; j++) {
          if (j === i) continue;
          budget.left--;
          const toOut = venues[j].quote(alloc[j] + s);
          if (toOut === null || fromOut + toOut <= out[i] + out[j]) continue;
          alloc[i] -= s;
          alloc[j] += s;
          out[i] = fromOut;
          out[j] = toOut;
          improved = true;
          break;
        }
      }
    }
  }
  return { alloc, out, total: out.reduce((a, b) => a + b, 0n) };
}

/** Best of the water-filled split and every all-in single venue. Ties prefer the single venue (fewer legs), then index. */
function bestSplit(venues, amount, options) {
  let best = null;
  venues.forEach((venue, i) => {
    const total = venue.quote(amount);
    if (total === null) return;
    if (!best || total > best.total) {
      const alloc = Array(venues.length).fill(0n);
      const out = Array(venues.length).fill(0n);
      alloc[i] = amount;
      out[i] = total;
      best = { alloc, out, total, single: i };
    }
  });
  if (venues.length > 1) {
    const split = waterFill(venues, amount, options);
    if (split && (!best || split.total > best.total)) best = { ...split, single: -1 };
  }
  return best;
}

function cached(fn) {
  const memo = new Map();
  return (x) => {
    const key = x.toString();
    if (!memo.has(key)) memo.set(key, fn(x));
    return memo.get(key);
  };
}

function hopVenues(pools) {
  return pools.map((pool) => ({ pool, quote: cached((x) => quotePool(pool, x)) }));
}

function hopSplit(venues, amount, options) {
  if (amount === 0n) return { alloc: venues.map(() => 0n), out: venues.map(() => 0n), total: 0n };
  return bestSplit(venues, amount, options);
}

/**
 * splitSwap({ amountIn, pools, bridges, chunks, innerChunks, workLimit }) -> null | {
 *   amountIn, amountOut, legs: [{ venueId, kind, amountIn, amountOut, hops? }], bestSingle: { venueId, amountOut } | null,
 *   directOnlyOut, gainWei, gainBps, exhausted }
 * gainBps compares with the best single DIRECT pool (the router an unsplit liquidator would use).
 */
export function splitSwap({ amountIn, pools = [], bridges = [], chunks = 64, innerChunks = 16, workLimit = 200_000 } = {}) {
  if (!positive(amountIn) || !Array.isArray(pools) || !Array.isArray(bridges) ||
      ![chunks, innerChunks, workLimit].every((n) => Number.isSafeInteger(n) && n > 0)) return null;
  const ids = new Set();
  const claim = (pool) => {
    const ok = normalizePool(pool);
    // one pool under two spellings would be quoted as two independent pools (its depth counted twice)
    if (!ok || ids.has(canonicalId(ok.id))) throw new RangeError("invalid or duplicate pool");
    ids.add(canonicalId(ok.id));
    return ok;
  };
  let direct;
  let bridged;
  try {
    direct = pools.map(claim);
    const bridgeIds = new Set();
    bridged = bridges.map((bridge) => {
      const key = canonicalId(bridge?.id);
      if (!key || bridgeIds.has(key) || !Array.isArray(bridge.hops) ||
          bridge.hops.length !== 2 || bridge.hops.some((hop) => !Array.isArray(hop) || !hop.length)) throw new RangeError("invalid bridge");
      bridgeIds.add(key);
      return { id: bridge.id, via: bridge.via ?? null, hops: bridge.hops.map((hop) => hop.map(claim)) };
    });
    // A leg is named by its venue id: a bridge id may not shadow any pool id.
    if (bridged.some((bridge) => ids.has(canonicalId(bridge.id)))) throw new RangeError("bridge id collides with a pool id");
  } catch {
    return null;
  }
  if (!direct.length && !bridged.length) return null;
  const budget = makeBudget(workLimit);
  const outer = { chunks, budget };
  const inner = { chunks: innerChunks, budget, refineBits: 24 };   // a hop is refined to 2^-24 of its input
  const directVenues = direct.map((pool) => ({ id: pool.id, kind: "direct", pool, quote: cached((x) => quotePool(pool, x)) }));
  const bridgeVenues = bridged.map((bridge) => {
    const [first, second] = bridge.hops.map(hopVenues);
    const plan = cached((x) => {
      const a = hopSplit(first, x, inner);
      if (!a) return null;
      const b = hopSplit(second, a.total, inner);
      return b ? { a, b } : null;
    });
    return { id: bridge.id, kind: "bridge", via: bridge.via, first, second, plan, quote: (x) => plan(x)?.b.total ?? null };
  });
  const venues = [...directVenues, ...bridgeVenues];
  let best = bestSplit(venues, amountIn, outer);
  let directOnly = null;
  if (bridgeVenues.length && directVenues.length) {
    directOnly = bestSplit(directVenues, amountIn, outer);
    if (directOnly && (!best || directOnly.total > best.total)) {
      best = { ...directOnly, alloc: [...directOnly.alloc, ...bridgeVenues.map(() => 0n)], out: [...directOnly.out, ...bridgeVenues.map(() => 0n)] };
    }
  }
  // Fail closed on a route that turns collateral into nothing: zero output overall, or any leg with zero output (e.g. a
  // dust bridge whose first hop rounds to 0 and leaves an empty second hop).
  if (!best || best.total === 0n || best.alloc.some((a, i) => a > 0n && best.out[i] === 0n)) return null;
  let bestSingle = null;
  for (const venue of directVenues) {
    const out = venue.quote(amountIn);
    if (out !== null && (!bestSingle || out > bestSingle.amountOut)) bestSingle = { venueId: venue.id, amountOut: out };
  }
  const legs = [];
  venues.forEach((venue, i) => {
    if (best.alloc[i] === 0n) return;
    const leg = { venueId: venue.id, kind: venue.kind, amountIn: best.alloc[i], amountOut: best.out[i] };
    if (venue.kind === "bridge") {
      const { a, b } = venue.plan(best.alloc[i]);
      const hop = (hv, split) => hv.flatMap((v, k) => split.alloc[k] === 0n ? [] : [{ poolId: v.pool.id, amountIn: split.alloc[k], amountOut: split.out[k] }]);
      leg.via = venue.via;
      leg.hops = [hop(venue.first, a), hop(venue.second, b)];
    } else {
      leg.poolId = venue.pool.id;
    }
    legs.push(leg);
  });
  const single = bestSingle?.amountOut ?? 0n;
  const gainWei = best.total - single;
  return {
    amountIn, amountOut: best.total, legs, bestSingle,
    directOnlyOut: directOnly ? directOnly.total : bridgeVenues.length ? null : best.total,
    gainWei, gainBps: single > 0n ? gainWei * BPS / single : null, exhausted: budget.left <= 0,
  };
}

/** Executor-ready ordered leg amounts (venue order, then hop order); they sum to exactly the seized amount. */
export function legAmounts(route) {
  return route ? route.legs.map(({ venueId, amountIn }) => ({ venueId, amountIn })) : [];
}
