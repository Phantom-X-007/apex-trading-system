/**
 * W67-MAX (lane-b): backrun-only pending-tx simulator, 2/3/4-hop dirty-edge flash-arb graph engine and adaptive
 * multi-builder auction bidder. PLANNING ONLY: ships disarmed (LIVE_BROADCAST_CAPABLE = false), signs nothing, opens
 * no socket, reads no key, writes no file. Every amount is an exact BigInt; floats never touch a size or a price.
 *
 * I11 (hard line 1): every bundle this module emits is exactly [targetTx, ourBackrun] (placement BACKRUN_ONLY,
 * targetIndex 0, ourIndex 1). assertBackrunOnlyOrder() refuses a frontrun ([ours, target]) with
 * I11_FRONTRUN_FORBIDDEN and a sandwich ([ours, target, ours]) with I11_SANDWICH_FORBIDDEN. Our leg is always our own
 * deterministic ApexAtomicFlashExecutorV3 plan (minProfit > 0, _checkNoLoss); rival calldata is never copied, and only
 * owner-allowlisted pools are ever simulated or routed (bait / honeypot pools refuse with I11_POOL_NOT_ALLOWLISTED).
 *
 * Engines:
 *   1. findBestMultiHopFlashArb      - bounded DFS over 2/3/4-hop simple cycles from a flash-borrowable anchor that
 *                                      cross >= 1 dirty pool; spot-product prune; exact multi-lender borrow sizing.
 *   2. planPendingWhaleSwapBackrun   - post-swap pool state (base graph never mutated) -> arb -> [target, ours].
 *      planPendingOracleBackrun      - post-oracle health factors -> newly liquidatable borrowers -> [oracle, ours]
 *                                      landing at txIndex + 1 of the same block.
 *   3. createAdaptiveAuctionBidder   - per (chainId, venue, sizeBucket) shade / escalate, hard ceiling 96 %.
 *      splitBidPriorityAndCoinbase   - EIP-1559 priority part + conditional coinbase bribe (0 wei on revert).
 *      buildMultiBuilderFanoutPlan   - per-builder payloads, HTTPS only, no credentials, I11 re-checked per bundle.
 *
 * The competitor radar prior (observedWinningBidShareBps) comes from the offline flashloan competitor radar; this
 * module only reads the number it is handed.
 */

import { createHash } from "node:crypto";

export const LIVE_BROADCAST_CAPABLE = false;
export const SIGNS_TRANSACTIONS = false;
export const NETWORK_CALLS = false;
export const MODULE_ID = "w67max_backrun_multihop_auction_engine";

export const WAD = 10n ** 18n;
export const Q96 = 2n ** 96n;
export const Q192 = Q96 * Q96;
export const BPS = 10_000n;
export const PPM = 1_000_000n;

export const EXECUTOR_NAME = "ApexAtomicFlashExecutorV3";
export const OWN_CALLDATA_ORIGIN = "OWN_DETERMINISTIC";
export const PLACEMENT_BACKRUN_ONLY = "BACKRUN_ONLY";
export const ROLE_TARGET = "TARGET";
export const ROLE_OURS = "OURS";

export const POOL_KINDS = Object.freeze(["v2", "v3", "curve", "fluid"]);
export const DEFAULT_ANCHOR_TOKENS = Object.freeze(["WETH", "USDC", "USDT", "WHYPE", "DAI"]);
export const DEFAULT_LENDERS = Object.freeze([
  Object.freeze({ name: "BALANCER", feeBps: 0n }),
  Object.freeze({ name: "MORPHO", feeBps: 0n }),
  Object.freeze({ name: "UNIV4", feeBps: 0n }),
  Object.freeze({ name: "AAVE_V3", feeBps: 5n }),
]);
export const LIQUIDATION_PROTOCOLS = Object.freeze(["MORPHO", "AAVE_V3", "HYPERLEND", "FLUID"]);
export const PRIVATE_BUILDERS = Object.freeze(["beaverbuild", "titan", "flashbots", "rsync", "mev-share"]);

export const MAX_HOPS = 4;
export const HARD_MAX_BID_SHARE_BPS = 9_600n;
export const DEFAULT_MAX_BID_SHARE_BPS = 9_200n;
export const SHADE_FLOOR_BPS = 4_500n;
export const SHADE_CEIL_BPS = 6_000n;

const TX_HASH_RE = /^0x[0-9a-fA-F]{64}$/;
// Field names that must never appear in a builder payload (credential / signing material).
const FORBIDDEN_PAYLOAD_FIELD_RE = /(priv|secret|mnemonic|seed|passw|auth|signature|apikey|api_key|bearer|cookie)/i;

export class BackrunEngineRefusal extends Error {
  constructor(code, detail = "") {
    super(`[${code}] ${detail}`.trim());
    this.name = "BackrunEngineRefusal";
    this.code = code;
  }
}

function refuse(code, detail) {
  throw new BackrunEngineRefusal(code, detail);
}

// ------------------------------------------------------------------------------------------------ exact helpers

/** BigInt in, BigInt out; a safe integer Number is accepted for small config values. Anything else refuses. */
export function big(x, name = "value") {
  if (typeof x === "bigint") return x;
  if (typeof x === "number" && Number.isSafeInteger(x)) return BigInt(x);
  if (typeof x === "string" && /^-?\d+$/.test(x)) return BigInt(x);
  return refuse("INPUT_NOT_EXACT_INTEGER", `${name} must be an exact integer (got ${typeof x})`);
}

function nonNeg(x, name) {
  const v = big(x, name);
  if (v < 0n) refuse("INPUT_NEGATIVE", `${name} < 0`);
  return v;
}

function pos(x, name) {
  const v = big(x, name);
  if (v <= 0n) refuse("INPUT_NOT_POSITIVE", `${name} must be > 0`);
  return v;
}

export function ceilDiv(a, b) {
  if (b <= 0n) refuse("DIV_BY_ZERO", "ceilDiv denominator <= 0");
  return a === 0n ? 0n : (a + b - 1n) / b;
}

export function isqrt(n) {
  if (n < 0n) refuse("INPUT_NEGATIVE", "isqrt of negative");
  if (n < 2n) return n;
  // Newton from a power of two strictly above the root: decreases monotonically to floor(sqrt(n)).
  let x = 1n << BigInt(Math.ceil(n.toString(2).length / 2) + 1);
  for (;;) {
    const y = (x + n / x) / 2n;
    if (y >= x) return x;
    x = y;
  }
}

const maxBig = (a, b) => (a > b ? a : b);
const minBig = (a, b) => (a < b ? a : b);
const cmpDesc = (a, b) => (b > a ? 1 : b < a ? -1 : 0);

/** sqrtPriceX96 for a WAD price of token1 per token0 (raw units). */
export function sqrtPriceX96FromPriceWad(priceWad) {
  return isqrt((pos(priceWad, "priceWad") * Q192) / WAD);
}

/** Uniswap-v3 liquidity that gives `reserve0` virtual token0 at `sqrtPriceX96` (L = x * sqrtP). */
export function v3LiquidityFromReserve0(reserve0, sqrtPriceX96) {
  return (pos(reserve0, "reserve0") * pos(sqrtPriceX96, "sqrtPriceX96")) / Q96;
}

function stableJson(v) {
  return JSON.stringify(v, (_k, x) => (typeof x === "bigint" ? `${x}n` : x));
}

function sha256Hex(s) {
  return createHash("sha256").update(s).digest("hex");
}

// ------------------------------------------------------------------------------------------------ pools

function assertTxHash(h, name = "txHash") {
  if (typeof h !== "string" || !TX_HASH_RE.test(h)) refuse("TX_HASH_INVALID", `${name} must be 0x + 64 hex`);
  return h.toLowerCase();
}

/** Validate one pool record; returns a normalised frozen copy. Unknown kinds refuse (fail closed). */
export function normalizePool(p) {
  if (!p || typeof p !== "object") refuse("POOL_INVALID", "pool must be an object");
  const { id, kind, token0, token1 } = p;
  if (typeof id !== "string" || !id) refuse("POOL_INVALID", "pool.id required");
  if (!POOL_KINDS.includes(kind)) refuse("POOL_KIND_UNSUPPORTED", `${id}: kind ${kind}`);
  if (typeof token0 !== "string" || typeof token1 !== "string" || token0 === token1) refuse("POOL_INVALID", `${id}: tokens`);
  const feePpm = nonNeg(p.feePpm ?? 0n, `${id}.feePpm`);
  if (feePpm >= PPM) refuse("POOL_INVALID", `${id}: feePpm >= 1e6`);
  const base = { id, kind, token0, token1, feePpm };
  if (kind === "v2") {
    return Object.freeze({ ...base, reserve0: pos(p.reserve0, `${id}.reserve0`), reserve1: pos(p.reserve1, `${id}.reserve1`) });
  }
  if (kind === "fluid") {
    return Object.freeze({
      ...base,
      imaginaryReserve0: pos(p.imaginaryReserve0, `${id}.imaginaryReserve0`),
      imaginaryReserve1: pos(p.imaginaryReserve1, `${id}.imaginaryReserve1`),
      realReserve0: nonNeg(p.realReserve0, `${id}.realReserve0`),
      realReserve1: nonNeg(p.realReserve1, `${id}.realReserve1`),
    });
  }
  if (kind === "curve") {
    const balances = (p.balances ?? []).map((b, i) => pos(b, `${id}.balances[${i}]`));
    const rates = (p.rates ?? [WAD, WAD]).map((r, i) => pos(r, `${id}.rates[${i}]`));
    if (balances.length !== 2 || rates.length !== 2) refuse("POOL_INVALID", `${id}: curve pools are 2-coin`);
    return Object.freeze({ ...base, amp: pos(p.amp, `${id}.amp`), balances: Object.freeze(balances), rates: Object.freeze(rates) });
  }
  // v3
  const sqrtPriceX96 = pos(p.sqrtPriceX96, `${id}.sqrtPriceX96`);
  const segments = (p.segments ?? []).map((s, i) => Object.freeze({
    sqrtLowerX96: pos(s.sqrtLowerX96, `${id}.segments[${i}].sqrtLowerX96`),
    sqrtUpperX96: pos(s.sqrtUpperX96, `${id}.segments[${i}].sqrtUpperX96`),
    liquidity: nonNeg(s.liquidity, `${id}.segments[${i}].liquidity`),
  }));
  if (segments.length === 0) refuse("POOL_INVALID", `${id}: v3 needs >= 1 liquidity segment`);
  for (let i = 0; i < segments.length; i += 1) {
    if (segments[i].sqrtLowerX96 >= segments[i].sqrtUpperX96) refuse("POOL_INVALID", `${id}: segment ${i} empty`);
    if (i > 0 && segments[i].sqrtLowerX96 !== segments[i - 1].sqrtUpperX96) refuse("POOL_INVALID", `${id}: segments not contiguous`);
  }
  if (sqrtPriceX96 < segments[0].sqrtLowerX96 || sqrtPriceX96 > segments[segments.length - 1].sqrtUpperX96) {
    refuse("POOL_INVALID", `${id}: price outside liquidity segments`);
  }
  let activeIndex = p.activeIndex === undefined ? -1 : Number(p.activeIndex);
  if (!(activeIndex >= 0 && activeIndex < segments.length
    && segments[activeIndex].sqrtLowerX96 <= sqrtPriceX96 && sqrtPriceX96 <= segments[activeIndex].sqrtUpperX96)) {
    activeIndex = segments.findIndex((s) => s.sqrtLowerX96 <= sqrtPriceX96 && sqrtPriceX96 < s.sqrtUpperX96);
    if (activeIndex < 0) activeIndex = segments.length - 1;
  }
  return Object.freeze({ ...base, sqrtPriceX96, segments: Object.freeze(segments), activeIndex });
}

function direction(pool, tokenIn) {
  if (tokenIn === pool.token0) return { zeroForOne: true, tokenOut: pool.token1 };
  if (tokenIn === pool.token1) return { zeroForOne: false, tokenOut: pool.token0 };
  return refuse("TOKEN_NOT_IN_POOL", `${tokenIn} not in ${pool.id}`);
}

function cpOut(amountIn, rIn, rOut, feePpm) {
  const inAfterFee = amountIn * (PPM - feePpm);
  return (inAfterFee * rOut) / (rIn * PPM + inAfterFee);
}

// Curve StableSwap 2-coin invariant (Curve v1 math: Ann = A * N).
function curveD(xp, amp) {
  const S = xp[0] + xp[1];
  if (S === 0n) return 0n;
  const Ann = amp * 2n;
  let D = S;
  for (let i = 0; i < 255; i += 1) {
    let Dp = D;
    for (const x of xp) Dp = (Dp * D) / (x * 2n);
    const prev = D;
    D = ((Ann * S + Dp * 2n) * D) / ((Ann - 1n) * D + 3n * Dp);
    if ((D > prev ? D - prev : prev - D) <= 1n) return D;
  }
  return refuse("CURVE_D_NO_CONVERGENCE", "get_D did not converge");
}

function curveY(xOther, D, amp) {
  const Ann = amp * 2n;
  let c = (D * D) / (xOther * 2n);
  c = (c * D) / (Ann * 2n);
  const b = xOther + D / Ann;
  let y = D;
  for (let i = 0; i < 255; i += 1) {
    const prev = y;
    y = (y * y + c) / (2n * y + b - D);
    if ((y > prev ? y - prev : prev - y) <= 1n) return y;
  }
  return refuse("CURVE_Y_NO_CONVERGENCE", "get_y did not converge");
}

function v3Swap(pool, zeroForOne, amountIn) {
  const segs = pool.segments;
  let rem = (amountIn * (PPM - pool.feePpm)) / PPM;
  let p = pool.sqrtPriceX96;
  let i = pool.activeIndex;
  let out = 0n;
  if (zeroForOne) {
    while (rem > 0n && i >= 0) {
      const { sqrtLowerX96: lo, liquidity: L } = segs[i];
      if (p <= lo) { i -= 1; continue; }
      if (L === 0n) { p = lo; i -= 1; continue; }
      const need = ceilDiv(L * Q96 * (p - lo), p * lo);
      if (rem >= need) {
        rem -= need;
        out += (L * (p - lo)) / Q96;
        p = lo;
        i -= 1;
      } else {
        const pNew = ceilDiv(L * Q96 * p, L * Q96 + rem * p);
        out += (L * (p - pNew)) / Q96;
        p = pNew;
        rem = 0n;
      }
    }
    i = Math.max(i, 0);
  } else {
    while (rem > 0n && i < segs.length) {
      const { sqrtUpperX96: hi, liquidity: L } = segs[i];
      if (p >= hi) { i += 1; continue; }
      if (L === 0n) { p = hi; i += 1; continue; }
      const need = ceilDiv(L * (hi - p), Q96);
      if (rem >= need) {
        rem -= need;
        out += (L * Q96 * (hi - p)) / (hi * p);
        p = hi;
        i += 1;
      } else {
        const pNew = p + (rem * Q96) / L;
        out += (L * Q96 * (pNew - p)) / (pNew * p);
        p = pNew;
        rem = 0n;
      }
    }
    i = Math.min(i, segs.length - 1);
  }
  return { amountOut: out, nextPool: Object.freeze({ ...pool, sqrtPriceX96: p, activeIndex: i }) };
}

/**
 * Exact quote of `amountIn` of `tokenIn` through one pool. Pure: returns { amountOut, tokenOut, nextPool } and never
 * mutates `pool`. A Fluid swap larger than the real reserve returns amountOut 0 (the venue reverts).
 */
export function quotePool(pool, tokenIn, amountIn) {
  const a = nonNeg(amountIn, "amountIn");
  const { zeroForOne, tokenOut } = direction(pool, tokenIn);
  if (a === 0n) return { amountOut: 0n, tokenOut, nextPool: pool };
  if (pool.kind === "v2") {
    const [rIn, rOut] = zeroForOne ? [pool.reserve0, pool.reserve1] : [pool.reserve1, pool.reserve0];
    const out = cpOut(a, rIn, rOut, pool.feePpm);
    const next = zeroForOne
      ? { ...pool, reserve0: pool.reserve0 + a, reserve1: pool.reserve1 - out }
      : { ...pool, reserve0: pool.reserve0 - out, reserve1: pool.reserve1 + a };
    return { amountOut: out, tokenOut, nextPool: Object.freeze(next) };
  }
  if (pool.kind === "fluid") {
    const [iIn, iOut, realOut] = zeroForOne
      ? [pool.imaginaryReserve0, pool.imaginaryReserve1, pool.realReserve1]
      : [pool.imaginaryReserve1, pool.imaginaryReserve0, pool.realReserve0];
    const out = cpOut(a, iIn, iOut, pool.feePpm);
    if (out > realOut) return { amountOut: 0n, tokenOut, nextPool: pool };
    const next = zeroForOne
      ? { ...pool, imaginaryReserve0: iIn + a, imaginaryReserve1: iOut - out, realReserve0: pool.realReserve0 + a, realReserve1: realOut - out }
      : { ...pool, imaginaryReserve1: iIn + a, imaginaryReserve0: iOut - out, realReserve1: pool.realReserve1 + a, realReserve0: realOut - out };
    return { amountOut: out, tokenOut, nextPool: Object.freeze(next) };
  }
  if (pool.kind === "curve") {
    const [iIn, iOut] = zeroForOne ? [0, 1] : [1, 0];
    const xp = pool.balances.map((b, k) => (b * pool.rates[k]) / WAD);
    const D = curveD(xp, pool.amp);
    const xNew = xp[iIn] + (a * pool.rates[iIn]) / WAD;
    const y = curveY(xNew, D, pool.amp);
    if (y + 1n >= xp[iOut]) return { amountOut: 0n, tokenOut, nextPool: pool };
    const dyXp = xp[iOut] - y - 1n;
    const dyAfterFee = dyXp - (dyXp * pool.feePpm) / PPM;
    const out = (dyAfterFee * WAD) / pool.rates[iOut];
    const balances = [...pool.balances];
    balances[iIn] += a;
    balances[iOut] -= out;
    return { amountOut: out, tokenOut, nextPool: Object.freeze({ ...pool, balances: Object.freeze(balances) }) };
  }
  return { ...v3Swap(pool, zeroForOne, a), tokenOut };
}

/** Marginal out-per-in rate (fee included) in WAD of raw units. Closed form for v2/v3/fluid, probe for curve. */
export function spotRateWad(pool, tokenIn) {
  const { zeroForOne } = direction(pool, tokenIn);
  const feeMul = PPM - pool.feePpm;
  if (pool.kind === "v2" || pool.kind === "fluid") {
    const r0 = pool.kind === "v2" ? pool.reserve0 : pool.imaginaryReserve0;
    const r1 = pool.kind === "v2" ? pool.reserve1 : pool.imaginaryReserve1;
    const [rIn, rOut] = zeroForOne ? [r0, r1] : [r1, r0];
    return (rOut * WAD * feeMul) / (rIn * PPM);
  }
  if (pool.kind === "v3") {
    const p2 = pool.sqrtPriceX96 * pool.sqrtPriceX96;
    return zeroForOne ? (p2 * WAD * feeMul) / (Q192 * PPM) : (Q192 * WAD * feeMul) / (p2 * PPM);
  }
  const bal = pool.balances[zeroForOne ? 0 : 1];
  const probe = maxBig(1n, bal / 1_000_000_000n);
  return (quotePool(pool, tokenIn, probe).amountOut * WAD) / probe;
}

// ------------------------------------------------------------------------------------------------ allowlist / graph

function toAllowSet(poolAllowlist) {
  if (poolAllowlist instanceof Set) return poolAllowlist;
  if (Array.isArray(poolAllowlist)) return new Set(poolAllowlist);
  return refuse("POOL_ALLOWLIST_REQUIRED", "an owner pool allowlist (Set or array of pool ids) is required");
}

/** Normalise pools and refuse any pool not on the owner allowlist (honeypot / bait-contract defense). */
export function buildPoolGraph(pools, poolAllowlist) {
  const allow = toAllowSet(poolAllowlist);
  if (!Array.isArray(pools) || pools.length === 0) refuse("POOLS_REQUIRED", "pools must be a non-empty array");
  const byId = new Map();
  const adj = new Map();
  for (const raw of pools) {
    const pool = normalizePool(raw);
    if (!allow.has(pool.id)) refuse("I11_POOL_NOT_ALLOWLISTED", `${pool.id} is not on the owner pool allowlist`);
    if (byId.has(pool.id)) refuse("POOL_DUPLICATE", pool.id);
    byId.set(pool.id, pool);
    for (const [tIn, tOut] of [[pool.token0, pool.token1], [pool.token1, pool.token0]]) {
      if (!adj.has(tIn)) adj.set(tIn, []);
      adj.get(tIn).push({ poolId: pool.id, tokenIn: tIn, tokenOut: tOut });
    }
  }
  return { byId, adj, allow };
}

function simulatePath(byId, path, amountIn) {
  let amt = amountIn;
  const legs = [];
  for (const e of path) {
    const { amountOut } = quotePool(byId.get(e.poolId), e.tokenIn, amt);
    legs.push({ poolId: e.poolId, tokenIn: e.tokenIn, tokenOut: e.tokenOut, amountIn: amt, amountOut });
    amt = amountOut;
    if (amt === 0n) break;
  }
  return { amountOut: amt, legs };
}

// ------------------------------------------------------------------------------------------------ flash lenders

function normalizeLenders(lenders, token) {
  const out = [];
  for (const l of lenders ?? []) {
    if (!l || typeof l.name !== "string") refuse("LENDER_INVALID", "lender.name required");
    const feeBps = nonNeg(l.feeBps ?? 0n, `${l.name}.feeBps`);
    if (feeBps >= BPS) refuse("LENDER_INVALID", `${l.name}: feeBps >= 10000`);
    const liq = l.liquidity?.[token];
    if (liq === undefined) continue;
    const cap = nonNeg(liq, `${l.name}.liquidity.${token}`);
    if (cap > 0n) out.push({ name: l.name, feeBps, cap });
  }
  // Cheapest first; ties broken by name so the allocation is deterministic.
  out.sort((a, b) => (a.feeBps === b.feeBps ? (a.name < b.name ? -1 : a.name > b.name ? 1 : 0) : a.feeBps < b.feeBps ? -1 : 1));
  return out;
}

/**
 * Global multi-lender allocation of `amount`: fees are linear per lender, so filling cheapest-first minimises the
 * total fee for every size. Returns null when total capacity is short.
 */
export function allocateFlashBorrow(amount, sortedLenders) {
  let left = amount;
  let fee = 0n;
  const parts = [];
  for (const l of sortedLenders) {
    if (left === 0n) break;
    const take = minBig(left, l.cap);
    const f = ceilDiv(take * l.feeBps, BPS);
    parts.push({ lender: l.name, amount: take, feeBps: l.feeBps, fee: f });
    fee += f;
    left -= take;
  }
  if (left > 0n) return null;
  return { parts, fee };
}

/** Integer ternary search for the borrow maximising out(x) - x - fee(x) on [1, cap] (profit is unimodal). */
function optimiseBorrow(byId, path, lenders, cap) {
  const evalAt = (x) => {
    const alloc = allocateFlashBorrow(x, lenders);
    if (!alloc) return { x, profit: -(10n ** 60n) };
    const { amountOut, legs } = simulatePath(byId, path, x);
    return { x, profit: amountOut - x - alloc.fee, amountOut, legs, alloc };
  };
  let lo = 1n;
  let hi = cap;
  for (let it = 0; it < 400 && hi - lo > 2n; it += 1) {
    const m1 = lo + (hi - lo) / 3n;
    const m2 = hi - (hi - lo) / 3n;
    if (evalAt(m1).profit < evalAt(m2).profit) lo = m1 + 1n;
    else hi = m2 - 1n > lo ? m2 - 1n : m2;
  }
  let best = evalAt(lo);
  for (let x = lo + 1n; x <= hi; x += 1n) {
    const r = evalAt(x);
    if (r.profit > best.profit) best = r;
  }
  return best;
}

// ------------------------------------------------------------------------------------------------ engine 1

function enumerateCycles(graph, anchor, dirty, maxHops, maxCycles, stats) {
  const cycles = [];
  const path = [];
  const usedTokens = new Set([anchor]);
  const usedPools = new Set();
  const dfs = (token, dirtyHits) => {
    if (cycles.length >= maxCycles) return;
    for (const e of graph.adj.get(token) ?? []) {
      if (usedPools.has(e.poolId)) continue;
      const hits = dirtyHits + (dirty.has(e.poolId) ? 1 : 0);
      if (e.tokenOut === anchor) {
        const len = path.length + 1;
        if (len >= 2 && len <= maxHops && hits > 0) {
          stats.cyclesExamined += 1;
          cycles.push([...path, e]);
          if (cycles.length >= maxCycles) return;
        }
        continue;
      }
      if (path.length + 1 >= maxHops || usedTokens.has(e.tokenOut)) continue;
      path.push(e);
      usedPools.add(e.poolId);
      usedTokens.add(e.tokenOut);
      dfs(e.tokenOut, hits);
      usedTokens.delete(e.tokenOut);
      usedPools.delete(e.poolId);
      path.pop();
    }
  };
  dfs(anchor, 0);
  return cycles;
}

/**
 * Bounded DFS for 2..maxHops simple cycles starting and ending at a flash-borrowable anchor and crossing >= 1 dirty
 * pool; prunes cycles whose exact spot-rate product is <= WAD, then sizes the borrow across all lenders and ranks by
 * net profit in wei. Pure: the input pools are never mutated.
 *
 * opts: pools, poolAllowlist, dirtyPoolIds, anchors [{ token, weiPerTokenWad }], lenders [{ name, feeBps, liquidity }],
 *       maxHops (2..4), topK, gasPriceWei, gasUnitsBase, gasUnitsPerHop, minNetProfitWei, profitHaircutBps, maxCycles.
 */
export function findBestMultiHopFlashArb(opts) {
  const {
    pools, poolAllowlist, dirtyPoolIds, anchors, lenders,
    maxHops = MAX_HOPS, topK = 5, maxCycles = 5_000,
  } = opts ?? {};
  const hops = Number(maxHops);
  if (!Number.isInteger(hops) || hops < 2 || hops > MAX_HOPS) refuse("MAX_HOPS_INVALID", `maxHops must be 2..${MAX_HOPS}`);
  const gasPriceWei = nonNeg(opts.gasPriceWei ?? 0n, "gasPriceWei");
  const gasUnitsBase = nonNeg(opts.gasUnitsBase ?? 150_000n, "gasUnitsBase");
  const gasUnitsPerHop = nonNeg(opts.gasUnitsPerHop ?? 110_000n, "gasUnitsPerHop");
  const minNetProfitWei = pos(opts.minNetProfitWei ?? 1n, "minNetProfitWei");
  const haircutBps = nonNeg(opts.profitHaircutBps ?? 1_000n, "profitHaircutBps");
  if (haircutBps >= BPS) refuse("INPUT_INVALID", "profitHaircutBps >= 10000");

  const graph = buildPoolGraph(pools, poolAllowlist);
  const dirty = new Set(dirtyPoolIds ?? []);
  if (dirty.size === 0) refuse("DIRTY_POOLS_REQUIRED", "at least one dirty pool id is required");
  for (const d of dirty) if (!graph.byId.has(d)) refuse("I11_POOL_NOT_ALLOWLISTED", `dirty pool ${d} is not an allowlisted graph pool`);
  if (!Array.isArray(anchors) || anchors.length === 0) refuse("ANCHORS_REQUIRED", "anchors required");

  const stats = { cyclesExamined: 0, prunedBySpot: 0, sized: 0, unprofitable: 0, maxHops: hops };
  const results = [];
  for (const anchor of anchors) {
    const token = anchor?.token;
    if (typeof token !== "string") refuse("ANCHOR_INVALID", "anchor.token required");
    const weiPerTokenWad = pos(anchor.weiPerTokenWad, `${token}.weiPerTokenWad`);
    const ls = normalizeLenders(lenders, token);
    if (ls.length === 0) continue;
    const cap = ls.reduce((s, l) => s + l.cap, 0n);
    for (const path of enumerateCycles(graph, token, dirty, hops, maxCycles, stats)) {
      let spotProductWad = WAD;
      for (const e of path) spotProductWad = (spotProductWad * spotRateWad(graph.byId.get(e.poolId), e.tokenIn)) / WAD;
      if (spotProductWad <= WAD) { stats.prunedBySpot += 1; continue; }
      stats.sized += 1;
      const best = optimiseBorrow(graph.byId, path, ls, cap);
      if (best.profit <= 0n) { stats.unprofitable += 1; continue; }
      const grossProfitWei = (best.profit * weiPerTokenWad) / WAD;
      const gasUnits = gasUnitsBase + gasUnitsPerHop * BigInt(path.length);
      const gasCostWei = gasUnits * gasPriceWei;
      const netProfitWei = grossProfitWei - gasCostWei;
      const minProfit = (best.profit * (BPS - haircutBps)) / BPS;
      if (netProfitWei < minNetProfitWei || minProfit <= 0n) { stats.unprofitable += 1; continue; }
      results.push(Object.freeze({
        anchor: token,
        hops: path.length,
        path: Object.freeze(path.map((e) => Object.freeze({ ...e }))),
        dirtyPools: Object.freeze(path.filter((e) => dirty.has(e.poolId)).map((e) => e.poolId)),
        spotProductWad,
        borrowAmount: best.x,
        lenderAllocation: Object.freeze(best.alloc.parts.map((p) => Object.freeze(p))),
        flashFee: best.alloc.fee,
        grossOut: best.amountOut,
        grossProfit: best.profit,
        grossProfitWei,
        gasUnits,
        gasCostWei,
        netProfitWei,
        minProfit,
        legs: Object.freeze(best.legs.map((l) => Object.freeze(l))),
      }));
    }
  }
  results.sort((a, b) => cmpDesc(a.netProfitWei, b.netProfitWei));
  return { best: results[0] ?? null, ranked: results.slice(0, Math.max(1, Number(topK))), stats };
}

/**
 * Our own deterministic executor plan for one ranked cycle. Never derived from any rival tx bytes. The executor's
 * _checkNoLoss invariant (final anchor balance >= borrow + flash fee + minProfit) is re-proved here exactly.
 */
export function buildExecutorPlan(cycle, { conditionalCoinbaseBribeWei = 0n } = {}) {
  if (!cycle || cycle.minProfit <= 0n) refuse("I11_MIN_PROFIT_REQUIRED", "executor plan needs minProfit > 0");
  if (cycle.grossOut < cycle.borrowAmount + cycle.flashFee + cycle.minProfit) {
    refuse("CHECK_NO_LOSS_FAILED", "simulated output does not cover borrow + fee + minProfit");
  }
  return Object.freeze({
    executor: EXECUTOR_NAME,
    calldataOrigin: OWN_CALLDATA_ORIGIN,
    anchor: cycle.anchor,
    flashLoans: cycle.lenderAllocation,
    legs: Object.freeze(cycle.legs.map((l) => Object.freeze({
      poolId: l.poolId, tokenIn: l.tokenIn, tokenOut: l.tokenOut, amountIn: l.amountIn, minAmountOut: l.amountOut,
    }))),
    minProfit: cycle.minProfit,
    checkNoLoss: true,
    coinbaseBribe: Object.freeze({ amountWei: nonNeg(conditionalCoinbaseBribeWei, "coinbaseBribeWei"), paidOnlyOnSuccess: true }),
    signed: false,
    broadcast: false,
  });
}

// ------------------------------------------------------------------------------------------------ I11 bundle order

/**
 * I11 backrun-only order check. Accepts only { placement: "BACKRUN_ONLY", targetIndex: 0, ourIndex: 1,
 * txs: [{ role: "TARGET", txHash }, { role: "OURS", plan }] } with our plan built by our own executor.
 */
export function assertBackrunOnlyOrder(bundle) {
  if (!bundle || typeof bundle !== "object" || !Array.isArray(bundle.txs)) refuse("I11_BUNDLE_INVALID", "bundle.txs required");
  const roles = bundle.txs.map((t) => t?.role);
  roles.forEach((r, j) => {
    if (r !== ROLE_TARGET && r !== ROLE_OURS) refuse("I11_UNKNOWN_LEG", `tx ${j}: role ${r}`);
  });
  const firstTarget = roles.indexOf(ROLE_TARGET);
  const lastTarget = roles.lastIndexOf(ROLE_TARGET);
  const firstOurs = roles.indexOf(ROLE_OURS);
  const lastOurs = roles.lastIndexOf(ROLE_OURS);
  if (firstTarget < 0) refuse("I11_NO_TARGET_TX", "a backrun bundle must lead with the target tx");
  if (firstOurs < 0) refuse("I11_NO_OUR_TX", "bundle has no leg of ours");
  if (firstOurs < firstTarget && lastOurs > firstTarget) refuse("I11_SANDWICH_FORBIDDEN", "our tx wraps a target tx");
  if (firstOurs < lastTarget) {
    if (lastOurs > lastTarget) refuse("I11_SANDWICH_FORBIDDEN", "our tx wraps a target tx");
    refuse("I11_FRONTRUN_FORBIDDEN", "our tx is placed before a target tx");
  }
  if (bundle.placement !== PLACEMENT_BACKRUN_ONLY) refuse("I11_PLACEMENT_FORBIDDEN", `placement ${bundle.placement}`);
  if (bundle.txs.length !== 2 || bundle.targetIndex !== 0 || bundle.ourIndex !== 1) {
    refuse("I11_BUNDLE_SHAPE_REFUSED", "only [target, ours] with targetIndex 0 / ourIndex 1 is allowed");
  }
  assertTxHash(bundle.txs[0].txHash, "target txHash");
  const plan = bundle.txs[1].plan;
  if (!plan || plan.executor !== EXECUTOR_NAME || plan.calldataOrigin !== OWN_CALLDATA_ORIGIN) {
    refuse("I11_CALLDATA_COPY_FORBIDDEN", "our leg must be our own deterministic executor plan");
  }
  if (typeof plan.minProfit !== "bigint" || plan.minProfit <= 0n) refuse("I11_MIN_PROFIT_REQUIRED", "minProfit must be > 0");
  if (plan.checkNoLoss !== true) refuse("I11_CHECK_NO_LOSS_REQUIRED", "executor _checkNoLoss must be on");
  if (plan.signed !== false || plan.broadcast !== false) refuse("DISARMED_PLAN_REQUIRED", "this module never signs or broadcasts");
  return true;
}

function backrunBundle(targetTxHash, plan, extra = {}) {
  const bundle = Object.freeze({
    placement: PLACEMENT_BACKRUN_ONLY,
    targetIndex: 0,
    ourIndex: 1,
    txs: Object.freeze([
      Object.freeze({ role: ROLE_TARGET, txHash: assertTxHash(targetTxHash, "targetTxHash") }),
      Object.freeze({ role: ROLE_OURS, plan }),
    ]),
    ...extra,
  });
  assertBackrunOnlyOrder(bundle);
  return bundle;
}

// ------------------------------------------------------------------------------------------------ engine 2a: whale swap

/**
 * pendingSwap: { targetTxHash, poolId, tokenIn, amountIn, source: "MEV_SHARE_HINT" | "POOL_IMPACT_DECODE" }.
 * The target pool must be allowlisted; the post-swap state goes into a copy of the graph; only that pool is dirty.
 */
export function planPendingWhaleSwapBackrun({ pendingSwap, ...arbOpts }) {
  if (!pendingSwap || typeof pendingSwap !== "object") refuse("PENDING_SWAP_REQUIRED", "pendingSwap required");
  const targetTxHash = assertTxHash(pendingSwap.targetTxHash, "targetTxHash");
  if (!["MEV_SHARE_HINT", "POOL_IMPACT_DECODE"].includes(pendingSwap.source)) refuse("PENDING_SOURCE_UNSUPPORTED", `${pendingSwap.source}`);
  const allow = toAllowSet(arbOpts.poolAllowlist);
  if (!allow.has(pendingSwap.poolId)) refuse("I11_POOL_NOT_ALLOWLISTED", `target pool ${pendingSwap.poolId} is not allowlisted`);
  const raw = (arbOpts.pools ?? []).find((p) => p?.id === pendingSwap.poolId);
  if (!raw) refuse("I11_POOL_NOT_ALLOWLISTED", `target pool ${pendingSwap.poolId} is not in the pool set`);
  const amountIn = pos(pendingSwap.amountIn, "pendingSwap.amountIn");
  const before = normalizePool(raw);
  const { amountOut: whaleOut, nextPool } = quotePool(before, pendingSwap.tokenIn, amountIn);
  if (whaleOut === 0n) refuse("PENDING_SWAP_WOULD_REVERT", "the target swap returns 0 on the modeled pool");
  const mutatedPools = arbOpts.pools.map((p) => (p.id === pendingSwap.poolId ? nextPool : p));
  const arb = findBestMultiHopFlashArb({ ...arbOpts, pools: mutatedPools, dirtyPoolIds: [pendingSwap.poolId] });
  const base = { targetTxHash, targetPoolId: pendingSwap.poolId, whaleAmountOut: whaleOut, postSwapPool: nextPool, stats: arb.stats };
  if (!arb.best) return Object.freeze({ status: "NO_EDGE", ...base, ranked: [] });
  const plan = buildExecutorPlan(arb.best, { conditionalCoinbaseBribeWei: arbOpts.conditionalCoinbaseBribeWei ?? 0n });
  return Object.freeze({
    status: "PLANNED",
    ...base,
    opportunity: arb.best,
    ranked: arb.ranked,
    bundle: backrunBundle(targetTxHash, plan, { kind: "WHALE_SWAP_BACKRUN" }),
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
  });
}

// ------------------------------------------------------------------------------------------------ engine 2b: oracle

function valueUsdWad(amount, priceWad, decimals) {
  return (amount * priceWad) / 10n ** decimals;
}

/** Health factor in WAD: collateral value * LT / debt value. */
export function healthFactorWad({ collateralAmount, collateralPriceWad, collateralDecimals, debtAmount, debtPriceWad, debtDecimals, liquidationThresholdBps }) {
  const debtUsd = valueUsdWad(debtAmount, debtPriceWad, debtDecimals);
  if (debtUsd === 0n) return 2n ** 255n;
  const colUsd = valueUsdWad(collateralAmount, collateralPriceWad, collateralDecimals);
  return (colUsd * liquidationThresholdBps * WAD) / (debtUsd * BPS);
}

/**
 * pendingOracle: { feedId, newAnswer, updatedAt, targetTxHash, blockNumber, txIndex }.
 * feeds: { [feedId]: { asset, decimals } }, pricesWad: { token: usdWad }, tokenDecimals: { token: n },
 * borrowers: [{ id, protocol, collateralToken, collateralAmount, debtToken, debtAmount, liquidationThresholdBps,
 *               liquidationBonusBps, closeFactorBps }], lenders, nativeUsdWad, gasPriceWei, gasUnits, swapSlippageBps.
 */
export function planPendingOracleBackrun(opts) {
  const { pendingOracle: o, feeds, pricesWad, tokenDecimals, borrowers, lenders } = opts ?? {};
  if (!o || typeof o !== "object") refuse("PENDING_ORACLE_REQUIRED", "pendingOracle required");
  const targetTxHash = assertTxHash(o.targetTxHash, "oracle targetTxHash");
  const feed = feeds?.[o.feedId];
  if (!feed) refuse("ORACLE_FEED_UNKNOWN", `${o.feedId}`);
  const newAnswer = big(o.newAnswer, "newAnswer");
  if (newAnswer <= 0n) refuse("ORACLE_ANSWER_NON_POSITIVE", `${o.feedId}: ${newAnswer}`);
  const nowSec = big(opts.nowSec, "nowSec");
  const updatedAt = big(o.updatedAt, "updatedAt");
  const maxAge = nonNeg(opts.maxOracleAgeSec ?? 120n, "maxOracleAgeSec");
  const maxSkew = nonNeg(opts.maxFutureSkewSec ?? 15n, "maxFutureSkewSec");
  if (updatedAt > nowSec + maxSkew) refuse("ORACLE_UPDATE_FUTURE", `updatedAt ${updatedAt} > now ${nowSec} + ${maxSkew}`);
  if (nowSec - updatedAt > maxAge) refuse("ORACLE_UPDATE_STALE", `age ${nowSec - updatedAt}s > ${maxAge}s`);
  const blockNumber = pos(o.blockNumber, "blockNumber");
  const txIndex = nonNeg(o.txIndex, "txIndex");
  const feedDecimals = nonNeg(feed.decimals, "feed.decimals");
  if (feedDecimals > 18n) refuse("ORACLE_DECIMALS_UNSUPPORTED", `${feedDecimals}`);
  const newPriceWad = newAnswer * 10n ** (18n - feedDecimals);
  const nativeUsdWad = pos(opts.nativeUsdWad, "nativeUsdWad");
  const gasPriceWei = nonNeg(opts.gasPriceWei ?? 0n, "gasPriceWei");
  const gasUnits = nonNeg(opts.gasUnits ?? 650_000n, "gasUnits");
  const slipBps = nonNeg(opts.swapSlippageBps ?? 30n, "swapSlippageBps");
  const minNetProfitWei = pos(opts.minNetProfitWei ?? 1n, "minNetProfitWei");
  const haircutBps = nonNeg(opts.profitHaircutBps ?? 1_000n, "profitHaircutBps");

  const priceBefore = (t) => pos(pricesWad?.[t], `price ${t}`);
  const priceAfter = (t) => (t === feed.asset ? newPriceWad : priceBefore(t));
  const dec = (t) => nonNeg(tokenDecimals?.[t], `decimals ${t}`);

  const skipped = [];
  const candidates = [];
  for (const b of borrowers ?? []) {
    if (!LIQUIDATION_PROTOCOLS.includes(b.protocol)) { skipped.push({ id: b.id, reason: "PROTOCOL_NOT_SUPPORTED" }); continue; }
    if (b.collateralToken !== feed.asset && b.debtToken !== feed.asset) { skipped.push({ id: b.id, reason: "FEED_NOT_IN_POSITION" }); continue; }
    const pos0 = {
      collateralAmount: nonNeg(b.collateralAmount, "collateralAmount"), collateralDecimals: dec(b.collateralToken),
      debtAmount: nonNeg(b.debtAmount, "debtAmount"), debtDecimals: dec(b.debtToken),
      liquidationThresholdBps: pos(b.liquidationThresholdBps, "liquidationThresholdBps"),
    };
    const hfBefore = healthFactorWad({ ...pos0, collateralPriceWad: priceBefore(b.collateralToken), debtPriceWad: priceBefore(b.debtToken) });
    const colPx = priceAfter(b.collateralToken);
    const debtPx = priceAfter(b.debtToken);
    const hfAfter = healthFactorWad({ ...pos0, collateralPriceWad: colPx, debtPriceWad: debtPx });
    if (hfAfter >= WAD) { skipped.push({ id: b.id, reason: "STILL_HEALTHY", hfAfter }); continue; }
    if (hfBefore < WAD) { skipped.push({ id: b.id, reason: "ALREADY_LIQUIDATABLE", hfBefore }); continue; }

    const closeFactorBps = pos(b.closeFactorBps ?? 5_000n, "closeFactorBps");
    const bonusBps = nonNeg(b.liquidationBonusBps ?? 500n, "liquidationBonusBps");
    let repay = (pos0.debtAmount * closeFactorBps) / BPS;
    const colScale = 10n ** pos0.collateralDecimals;
    let repayUsd = valueUsdWad(repay, debtPx, pos0.debtDecimals);
    let seize = (repayUsd * (BPS + bonusBps) * colScale) / (BPS * colPx);
    if (seize > pos0.collateralAmount) {
      // Bad-debt edge: cap seizure at the collateral and shrink repay to match.
      seize = pos0.collateralAmount;
      repayUsd = (valueUsdWad(seize, colPx, pos0.collateralDecimals) * BPS) / (BPS + bonusBps);
      repay = (repayUsd * 10n ** pos0.debtDecimals) / debtPx;
      repayUsd = valueUsdWad(repay, debtPx, pos0.debtDecimals);
    }
    const ls = normalizeLenders(lenders, b.debtToken);
    const alloc = allocateFlashBorrow(repay, ls);
    if (!alloc) { skipped.push({ id: b.id, reason: "FLASH_LIQUIDITY_SHORT" }); continue; }
    const seizeUsd = valueUsdWad(seize, colPx, pos0.collateralDecimals);
    const proceedsUsd = seizeUsd - ceilDiv(seizeUsd * slipBps, BPS);
    const feeUsd = valueUsdWad(alloc.fee, debtPx, pos0.debtDecimals);
    const grossUsd = proceedsUsd - repayUsd - feeUsd;
    const grossProfitWei = grossUsd > 0n ? (grossUsd * WAD) / nativeUsdWad : grossUsd;
    const gasCostWei = gasUnits * gasPriceWei;
    const netProfitWei = grossProfitWei - gasCostWei;
    if (netProfitWei < minNetProfitWei) { skipped.push({ id: b.id, reason: "UNPROFITABLE", netProfitWei }); continue; }
    // Executor floor in debt-token units: repaid debt + fee + haircut profit must come back from the collateral swap.
    const grossDebtUnits = (grossUsd * 10n ** pos0.debtDecimals) / debtPx;
    const minProfit = (grossDebtUnits * (BPS - haircutBps)) / BPS;
    if (minProfit <= 0n) { skipped.push({ id: b.id, reason: "MIN_PROFIT_NOT_POSITIVE" }); continue; }
    candidates.push({
      borrower: b.id, protocol: b.protocol, hfBefore, hfAfter, repay, seize, debtToken: b.debtToken,
      collateralToken: b.collateralToken, lenderAllocation: alloc.parts, flashFee: alloc.fee,
      grossProfitUsdWad: grossUsd, grossProfitWei, gasCostWei, netProfitWei, minProfit,
    });
  }
  candidates.sort((a, b) => cmpDesc(a.netProfitWei, b.netProfitWei));
  const base = { targetTxHash, feedId: o.feedId, newPriceWad, skipped, candidates };
  if (candidates.length === 0) return Object.freeze({ status: "NO_LIQUIDATABLE", ...base });
  const best = candidates[0];
  const plan = Object.freeze({
    executor: EXECUTOR_NAME,
    calldataOrigin: OWN_CALLDATA_ORIGIN,
    action: "FLASH_LIQUIDATE",
    protocol: best.protocol,
    borrower: best.borrower,
    debtToken: best.debtToken,
    collateralToken: best.collateralToken,
    repayAmount: best.repay,
    expectedSeize: best.seize,
    flashLoans: Object.freeze(best.lenderAllocation.map((p) => Object.freeze(p))),
    minProfit: best.minProfit,
    checkNoLoss: true,
    coinbaseBribe: Object.freeze({ amountWei: nonNeg(opts.conditionalCoinbaseBribeWei ?? 0n, "coinbaseBribeWei"), paidOnlyOnSuccess: true }),
    signed: false,
    broadcast: false,
  });
  return Object.freeze({
    status: "PLANNED",
    ...base,
    opportunity: best,
    landing: Object.freeze({ blockNumber, txIndex: txIndex + 1n, sameBlock: true }),
    bundle: backrunBundle(targetTxHash, plan, { kind: "ORACLE_UPDATE_BACKRUN", blockNumber }),
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
  });
}

// ------------------------------------------------------------------------------------------------ engine 3: bidder

export function sizeBucketForUsdWad(usdWad) {
  const v = nonNeg(usdWad, "usdWad");
  if (v < 5_000n * WAD) return "LT_5K";
  if (v <= 50_000n * WAD) return "5K_50K";
  return "GT_50K";
}

/**
 * Adaptive per-(chainId, venue, sizeBucket) bid-share controller.
 *   loss -> next = max(last + escalateStepBps, rivalWinningBps + margin) (margin larger when contested), <= maxBidShareBps
 *   uncontested win with high win rate -> shade down into [4500, 6000] bps, step shadeStepBps
 *   contested win -> hold just above the last rival winning share
 * quoteBid() guarantees netProfitWei - totalBidWei >= minNetProfitWei > 0 and gasCostWei <= maxTxCostWei.
 */
export function createAdaptiveAuctionBidder(cfg = {}) {
  const maxBidShareBps = big(cfg.maxBidShareBps ?? DEFAULT_MAX_BID_SHARE_BPS, "maxBidShareBps");
  if (maxBidShareBps > HARD_MAX_BID_SHARE_BPS) refuse("BID_CEILING_EXCEEDED", `maxBidShareBps ${maxBidShareBps} > ${HARD_MAX_BID_SHARE_BPS}`);
  const minBidShareBps = big(cfg.minBidShareBps ?? 1_000n, "minBidShareBps");
  if (minBidShareBps <= 0n || minBidShareBps > maxBidShareBps) refuse("BID_CONFIG_INVALID", "0 < minBidShareBps <= maxBidShareBps");
  const c = {
    defaultStartBps: big(cfg.defaultStartBps ?? 5_500n, "defaultStartBps"),
    escalateStepBps: big(cfg.escalateStepBps ?? 1_500n, "escalateStepBps"),
    outbidMarginBps: big(cfg.outbidMarginBps ?? 200n, "outbidMarginBps"),
    contestedOutbidMarginBps: big(cfg.contestedOutbidMarginBps ?? 1_000n, "contestedOutbidMarginBps"),
    shadeStepBps: big(cfg.shadeStepBps ?? 500n, "shadeStepBps"),
    shadeFloorBps: big(cfg.shadeFloorBps ?? SHADE_FLOOR_BPS, "shadeFloorBps"),
    shadeCeilBps: big(cfg.shadeCeilBps ?? SHADE_CEIL_BPS, "shadeCeilBps"),
    highWinRateBps: big(cfg.highWinRateBps ?? 7_000n, "highWinRateBps"),
    window: Number(cfg.window ?? 20),
  };
  const clamp = (bps) => maxBig(minBidShareBps, minBig(maxBidShareBps, bps));
  const state = new Map();
  const keyOf = (chainId, venue, sizeBucket) => {
    if (chainId === undefined || typeof venue !== "string" || typeof sizeBucket !== "string") refuse("BID_KEY_INVALID", "chainId, venue, sizeBucket required");
    return `${big(chainId, "chainId")}|${venue}|${sizeBucket}`;
  };
  const get = (k) => {
    if (!state.has(k)) state.set(k, { lastBps: null, outcomes: [], lastRivalBps: 0n });
    return state.get(k);
  };
  const winRateBps = (st) => (st.outcomes.length === 0 ? 0n : (BigInt(st.outcomes.filter(Boolean).length) * BPS) / BigInt(st.outcomes.length));

  function nextShareBps({ chainId, venue, sizeBucket, radarPriorBps }) {
    const st = get(keyOf(chainId, venue, sizeBucket));
    if (st.lastBps !== null) return clamp(st.lastBps);
    if (radarPriorBps !== undefined && radarPriorBps !== null) return clamp(big(radarPriorBps, "radarPriorBps") + c.outbidMarginBps);
    return clamp(c.defaultStartBps);
  }

  function quoteBid(q) {
    const netProfitWei = big(q.netProfitWei, "netProfitWei");
    const minNetProfitWei = big(q.minNetProfitWei, "minNetProfitWei");
    if (minNetProfitWei <= 0n) refuse("BID_MIN_NET_PROFIT_REQUIRED", "minNetProfitWei must be > 0");
    const gasCostWei = nonNeg(q.gasCostWei ?? 0n, "gasCostWei");
    const maxTxCostWei = nonNeg(q.maxTxCostWei, "maxTxCostWei");
    if (gasCostWei > maxTxCostWei) refuse("TX_COST_EXCEEDS_CAP", `gas ${gasCostWei} > cap ${maxTxCostWei}`);
    const wanted = nextShareBps(q);
    if (netProfitWei <= minNetProfitWei) {
      return Object.freeze({ status: "SKIP", reason: "BID_UNPROFITABLE", bidShareBps: 0n, totalBidWei: 0n, retainedWei: netProfitWei });
    }
    let totalBidWei = (netProfitWei * wanted) / BPS;
    let cappedByMinNet = false;
    if (netProfitWei - totalBidWei < minNetProfitWei) {
      totalBidWei = netProfitWei - minNetProfitWei;
      cappedByMinNet = true;
    }
    const retainedWei = netProfitWei - totalBidWei;
    return Object.freeze({
      status: "BID",
      wantedShareBps: wanted,
      bidShareBps: (totalBidWei * BPS) / netProfitWei,
      totalBidWei,
      retainedWei,
      cappedByMinNet,
      key: keyOf(q.chainId, q.venue, q.sizeBucket),
    });
  }

  function recordOutcome(r) {
    const st = get(keyOf(r.chainId, r.venue, r.sizeBucket));
    const ours = clamp(big(r.ourBidShareBps ?? st.lastBps ?? c.defaultStartBps, "ourBidShareBps"));
    const contested = Boolean(r.contested);
    st.outcomes.push(Boolean(r.won));
    if (st.outcomes.length > c.window) st.outcomes.shift();
    if (!r.won) {
      const rival = r.winningBidShareBps === undefined ? ours + c.escalateStepBps : big(r.winningBidShareBps, "winningBidShareBps");
      st.lastRivalBps = maxBig(st.lastRivalBps, rival);
      st.lastBps = clamp(maxBig(ours + c.escalateStepBps, rival + (contested ? c.contestedOutbidMarginBps : c.outbidMarginBps)));
      return { mode: "ESCALATE", nextShareBps: st.lastBps };
    }
    if (contested) {
      st.lastBps = clamp(maxBig(ours - 100n, st.lastRivalBps + c.outbidMarginBps));
      return { mode: "HOLD", nextShareBps: st.lastBps };
    }
    st.lastRivalBps = 0n;
    if (winRateBps(st) >= c.highWinRateBps || st.outcomes.length < 3) {
      st.lastBps = clamp(maxBig(c.shadeFloorBps, minBig(ours - c.shadeStepBps, c.shadeCeilBps)));
      return { mode: "SHADE", nextShareBps: st.lastBps };
    }
    st.lastBps = ours;
    return { mode: "HOLD", nextShareBps: st.lastBps };
  }

  return Object.freeze({
    config: Object.freeze({ ...c, maxBidShareBps, minBidShareBps }),
    quoteBid,
    recordOutcome,
    nextShareBps,
    snapshot: (chainId, venue, sizeBucket) => {
      const st = get(keyOf(chainId, venue, sizeBucket));
      return Object.freeze({ lastBps: st.lastBps, winRateBps: winRateBps(st), samples: st.outcomes.length, lastRivalBps: st.lastRivalBps });
    },
  });
}

/**
 * Split a total bid between an EIP-1559 priority fee (paid whenever the tx is included, so it counts toward revert
 * exposure) and a coinbase bribe paid by the executor only after the atomic arb succeeds (0 wei on revert).
 */
export function splitBidPriorityAndCoinbase({ totalBidWei, gasUnits, baseFeeWei, priorityShareBps = 2_000n, maxTxCostWei }) {
  const total = nonNeg(totalBidWei, "totalBidWei");
  const units = pos(gasUnits, "gasUnits");
  const baseFee = nonNeg(baseFeeWei, "baseFeeWei");
  const share = nonNeg(priorityShareBps, "priorityShareBps");
  if (share > BPS) refuse("INPUT_INVALID", "priorityShareBps > 10000");
  const cap = nonNeg(maxTxCostWei, "maxTxCostWei");
  const maxPriorityFeePerGas = (total * share) / BPS / units;
  const priorityWei = maxPriorityFeePerGas * units;
  const coinbaseBribeWei = total - priorityWei;
  const revertExposureWei = units * (baseFee + maxPriorityFeePerGas);
  if (revertExposureWei > cap) refuse("TX_COST_EXCEEDS_CAP", `revert exposure ${revertExposureWei} > cap ${cap}`);
  return Object.freeze({
    maxPriorityFeePerGas,
    maxFeePerGas: baseFee * 2n + maxPriorityFeePerGas,
    priorityWei,
    coinbaseBribeWei,
    coinbaseBribePaidOnlyOnSuccess: true,
    coinbaseBribeCostOnRevertWei: 0n,
    revertExposureWei,
    totalBidWei: priorityWei + coinbaseBribeWei,
  });
}

function assertNoSecretFields(v, where = "payload") {
  if (Array.isArray(v)) { v.forEach((x, i) => assertNoSecretFields(x, `${where}[${i}]`)); return; }
  if (v && typeof v === "object") {
    for (const [k, x] of Object.entries(v)) {
      if (FORBIDDEN_PAYLOAD_FIELD_RE.test(k)) refuse("BUILDER_PAYLOAD_SECRET_FIELD", `${where}.${k}`);
      assertNoSecretFields(x, `${where}.${k}`);
    }
  }
}

/** Validate one builder endpoint: known private builder, https only, no credentials, no query or fragment. */
export function validateBuilderEndpoint(builder) {
  const name = builder?.name;
  if (!PRIVATE_BUILDERS.includes(name)) refuse("BUILDER_UNKNOWN", `${name}`);
  let u;
  try {
    u = new URL(String(builder.url));
  } catch {
    return refuse("BUILDER_URL_INVALID", `${name}`);
  }
  if (u.protocol !== "https:") refuse("BUILDER_URL_NOT_HTTPS", `${name}: ${u.protocol}`);
  if (u.username || u.password) refuse("BUILDER_URL_CREDENTIALS", `${name}: credentials in URL`);
  if (u.search || u.hash) refuse("BUILDER_URL_HAS_QUERY", `${name}: query/fragment not allowed (may carry a token)`);
  return Object.freeze({ name, url: `${u.origin}${u.pathname}`, host: u.host });
}

/**
 * Per-builder payload plans for one backrun bundle. Re-checks I11 for the bundle, builds an idempotent client id
 * from the bundle content, and returns DISARMED plans (our tx is an unsigned plan reference, never signed here).
 */
export function buildMultiBuilderFanoutPlan({ bundle, builders, targetBlock, bidSplit = null, maxBlocks = 1n }) {
  assertBackrunOnlyOrder(bundle);
  const block = pos(targetBlock, "targetBlock");
  const span = pos(maxBlocks, "maxBlocks");
  if (!Array.isArray(builders) || builders.length === 0) refuse("BUILDERS_REQUIRED", "at least one builder");
  const seen = new Set();
  const endpoints = [];
  for (const b of builders) {
    const ep = validateBuilderEndpoint(b);
    if (seen.has(ep.name)) refuse("BUILDER_DUPLICATE", ep.name);
    seen.add(ep.name);
    endpoints.push(ep);
  }
  const targetHash = bundle.txs[0].txHash;
  const planRef = `plan-${sha256Hex(stableJson(bundle.txs[1].plan)).slice(0, 32)}`;
  const clientId = `apexbr-${sha256Hex(`${targetHash}|${planRef}|${block}`).slice(0, 32)}`;
  const plans = endpoints.map((ep) => {
    const payload = ep.name === "mev-share"
      ? {
        method: "mev_sendBundle",
        params: [{
          version: "v0.1",
          inclusion: { block: `0x${block.toString(16)}`, maxBlock: `0x${(block + span - 1n).toString(16)}` },
          body: [{ hash: targetHash }, { unsignedPlanRef: planRef, canRevert: false }],
        }],
      }
      : {
        method: "eth_sendBundle",
        params: [{
          txs: [{ hash: targetHash }, { unsignedPlanRef: planRef }],
          blockNumber: `0x${block.toString(16)}`,
          revertingTxHashes: [],
          replacementUuid: clientId,
        }],
      };
    assertNoSecretFields(payload);
    // Every per-builder bundle keeps the exact [target, ours] order.
    assertBackrunOnlyOrder(bundle);
    return Object.freeze({ builder: ep.name, url: ep.url, host: ep.host, clientId, payload, dispatch: "DISARMED" });
  });
  return Object.freeze({
    clientId,
    planRef,
    targetTxHash: targetHash,
    targetBlock: block,
    bidSplit,
    builders: Object.freeze(plans),
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    signsTransactions: SIGNS_TRANSACTIONS,
  });
}
