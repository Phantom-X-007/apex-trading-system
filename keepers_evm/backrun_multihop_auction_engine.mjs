/**
 * W67-MAX (lane-b): backrun-only pending-tx simulator, 2/3/4-hop dirty-edge flash-arb graph engine and adaptive
 * multi-builder auction bidder. PLANNING ONLY: ships disarmed (LIVE_BROADCAST_CAPABLE = false), signs nothing, opens
 * no socket, reads no key, writes no file. Every amount is an exact BigInt; floats never touch a size or a price.
 *
 * I11 (hard line 1): every bundle this module emits is exactly [targetTx, ourBackrun] (placement BACKRUN_ONLY,
 * targetIndex 0, ourIndex 1). assertBackrunOnlyOrder() refuses a frontrun ([ours, target]) with
 * I11_FRONTRUN_FORBIDDEN and a sandwich ([ours, target, ours]) with I11_SANDWICH_FORBIDDEN. Our leg is always our own
 * deterministic ApexAtomicFlashExecutorV3 plan (minProfit > 0, _checkNoLoss) and never carries raw calldata, a raw
 * or signed tx or a signature; only owner-allowlisted pools are ever simulated or routed (bait / honeypot pools refuse
 * with I11_POOL_NOT_ALLOWLISTED).
 *
 * Engines:
 *   1. findBestMultiHopFlashArb      - iterative-deepening search over 2/3/4-hop simple cycles from a flash-borrowable
 *                                      anchor that cross >= 1 dirty pool; exact rational spot-product prune (no
 *                                      per-hop rounding, so mixed 6/8/18-decimal cycles survive); borrow sizing from
 *                                      ONE lender per executor tx (the V3 executor's _activePhase lock forbids nested
 *                                      flash callbacks) unless the caller opts into a split.
 *   2. planPendingWhaleSwapBackrun   - post-swap pool state (base graph never mutated) -> arb -> [target, ours].
 *      planPendingOracleBackrun      - complete Chainlink round -> post-oracle health factors -> newly liquidatable
 *                                      borrowers (Aave 3.3 close-factor and dust rules) -> [oracle, ours] landing at
 *                                      txIndex + 1 of the same block.
 *   3. createAdaptiveAuctionBidder   - per (chainId, venue, sizeBucket) shade / escalate, hard ceiling 96 %.
 *      splitBidPriorityAndCoinbase   - EIP-1559 priority part + conditional coinbase bribe (0 wei on revert); the
 *                                      worst-case revert cost units * maxFeePerGas stays within maxTxCostWei.
 *      buildMultiBuilderFanoutPlan   - per-builder payloads to pinned builder hostnames only (no IP literals, no
 *                                      private / loopback / metadata hosts), HTTPS on 443, no credentials, secret
 *                                      field scan over inputs and output, I11 re-checked per bundle.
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
// Aave V3.3 liquidation rules apply to Aave and its HyperLend fork.
export const AAVE_RULE_PROTOCOLS = Object.freeze(["AAVE_V3", "HYPERLEND"]);
export const AAVE_DEFAULT_CLOSE_FACTOR_BPS = 5_000n;
export const AAVE_FULL_CLOSE_HF_WAD = (95n * WAD) / 100n;
export const AAVE_FULL_CLOSE_BASE_USD_WAD = 2_000n * WAD;
export const AAVE_MIN_LEFTOVER_USD_WAD = 1_000n * WAD;

export const PRIVATE_BUILDERS = Object.freeze(["beaverbuild", "titan", "flashbots", "rsync", "mev-share"]);
// Exact hostnames per builder (documented public endpoints). Anything else, any IP literal, refuses.
export const BUILDER_HOSTS = Object.freeze({
  beaverbuild: Object.freeze(["rpc.beaverbuild.org"]),
  titan: Object.freeze(["rpc.titanbuilder.xyz", "eu.rpc.titanbuilder.xyz", "us.rpc.titanbuilder.xyz", "ap.rpc.titanbuilder.xyz"]),
  flashbots: Object.freeze(["relay.flashbots.net"]),
  rsync: Object.freeze(["rsync-builder.xyz"]),
  "mev-share": Object.freeze(["relay.flashbots.net", "mev-share.flashbots.net"]),
});

export const MAX_HOPS = 4;
export const MAX_TOKEN_DECIMALS = 36n;
export const HARD_MAX_BID_SHARE_BPS = 9_600n;
export const DEFAULT_MAX_BID_SHARE_BPS = 9_200n;
export const SHADE_FLOOR_BPS = 4_500n;
// EIP-1559: base fee can rise at most 12.5 % per block.
export const NEXT_BLOCK_BASE_FEE_NUM = 1_125n;
export const NEXT_BLOCK_BASE_FEE_DEN = 1_000n;

const TX_HASH_RE = /^0x[0-9a-fA-F]{64}$/;
const ZERO_HASH_RE = /^0x0{64}$/;
const ADDRESS_RE = /^0x[0-9a-fA-F]{40}$/;
const IPV4_LITERAL_RE = /^\d{1,3}(?:\.\d{1,3}){3}$/;
// Field names that must never appear in a builder payload or its inputs (credential / signing material).
const FORBIDDEN_PAYLOAD_FIELD_RE = /(priv|secret|mnemonic|seed|passw|auth|signature|apikey|api_key|bearer|cookie)/i;
// Fields our own leg / plan may never carry: raw or signed bytes, signature parts, raw calldata.
const OUR_LEG_FORBIDDEN_FIELDS = Object.freeze(["rawTx", "signedTx", "signature", "v", "r", "s", "calldata", "data", "input"]);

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

/** 0 <= x < BPS (a haircut / slippage share that must leave something). */
function bpsBelowOne(x, name) {
  const v = nonNeg(x, name);
  if (v >= BPS) refuse("INPUT_INVALID", `${name} must be < 10000`);
  return v;
}

function decimalsOf(x, name) {
  const v = big(x, name);
  if (v < 0n || v > MAX_TOKEN_DECIMALS) refuse("DECIMALS_INVALID", `${name} must be 0..${MAX_TOKEN_DECIMALS}`);
  return v;
}

export function ceilDiv(a, b) {
  if (b <= 0n) refuse("DIV_BY_ZERO", "ceilDiv denominator <= 0");
  return a === 0n ? 0n : (a + b - 1n) / b;
}

export function isqrt(n) {
  if (typeof n !== "bigint") refuse("INPUT_NOT_BIGINT", `isqrt needs a BigInt (got ${typeof n})`);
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

function canonicalValue(v) {
  if (typeof v === "bigint") return `${v}n`;
  if (Array.isArray(v)) return v.map(canonicalValue);
  if (v && typeof v === "object") {
    const out = {};
    for (const k of Object.keys(v).sort()) out[k] = canonicalValue(v[k]);
    return out;
  }
  return v;
}

/** JSON with recursively sorted keys and BigInts as "<n>n": key order never changes a hash. */
export function stableJson(v) {
  return JSON.stringify(canonicalValue(v));
}

function sha256Hex(s) {
  return createHash("sha256").update(s).digest("hex");
}

// ------------------------------------------------------------------------------------------------ ids / pools

/** Canonical pool / token id: non-empty, no surrounding whitespace, EVM addresses lowercased. */
export function canonicalId(x, name = "id") {
  if (typeof x !== "string") refuse("ID_INVALID", `${name} must be a string`);
  if (x.length === 0 || x.trim() !== x) refuse("ID_INVALID", `${name} must be non-empty with no surrounding whitespace`);
  return ADDRESS_RE.test(x) ? x.toLowerCase() : x;
}

/** Canonical lowercase tx hash; refuses malformed and all-zero hashes. */
export function canonicalTxHash(h, name = "txHash") {
  if (typeof h !== "string" || !TX_HASH_RE.test(h)) refuse("TX_HASH_INVALID", `${name} must be 0x + 64 hex`);
  if (ZERO_HASH_RE.test(h)) refuse("TX_HASH_INVALID", `${name} is the zero hash`);
  return h.toLowerCase();
}

function curveXp(balances, rates, id) {
  const xp = balances.map((b, k) => (b * rates[k]) / WAD);
  if (xp.some((x) => x === 0n)) refuse("CURVE_BALANCE_ZERO", `${id}: a scaled balance is 0`);
  return xp;
}

/** Validate one pool record; returns a normalised frozen copy. Unknown kinds refuse (fail closed). */
export function normalizePool(p) {
  if (!p || typeof p !== "object") refuse("POOL_INVALID", "pool must be an object");
  const id = canonicalId(p.id, "pool.id");
  const { kind } = p;
  if (!POOL_KINDS.includes(kind)) refuse("POOL_KIND_UNSUPPORTED", `${id}: kind ${kind}`);
  const token0 = canonicalId(p.token0, `${id}.token0`);
  const token1 = canonicalId(p.token1, `${id}.token1`);
  if (token0.toLowerCase() === token1.toLowerCase()) refuse("POOL_INVALID", `${id}: token0 and token1 are the same token`);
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
    curveXp(balances, rates, id);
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
  let activeIndex = -1;
  if (p.activeIndex !== undefined) {
    const ai = p.activeIndex;
    if (!(typeof ai === "bigint" || Number.isSafeInteger(ai))) refuse("POOL_INVALID", `${id}: activeIndex must be an integer`);
    activeIndex = Number(ai);
    if (activeIndex < 0 || activeIndex >= segments.length) refuse("POOL_INVALID", `${id}: activeIndex out of range`);
  }
  if (!(activeIndex >= 0 && segments[activeIndex].sqrtLowerX96 <= sqrtPriceX96 && sqrtPriceX96 <= segments[activeIndex].sqrtUpperX96)) {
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

// Curve StableSwap 2-coin invariant (Curve v1 math: Ann = A * N; Ann*S + D = Ann*D + D^3 / (4xy)).
function curveD(xp, amp) {
  if (xp.some((x) => x <= 0n)) refuse("CURVE_BALANCE_ZERO", "get_D with a zero scaled balance");
  const S = xp[0] + xp[1];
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
  if (xOther <= 0n) refuse("CURVE_BALANCE_ZERO", "get_y with a zero scaled balance");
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

/** v3 swap across contiguous segments. If modeled liquidity runs out with input left, fail closed (exhausted). */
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
  if (rem > 0n) return { amountOut: 0n, exhausted: true, unspentIn: rem, nextPool: pool };
  return { amountOut: out, exhausted: false, nextPool: Object.freeze({ ...pool, sqrtPriceX96: p, activeIndex: i }) };
}

/**
 * Exact quote of `amountIn` of `tokenIn` through one pool. Pure: returns { amountOut, tokenOut, exhausted, nextPool }
 * and never mutates `pool`. Input beyond modeled liquidity (v3 segments, Fluid real reserves) returns amountOut 0
 * with exhausted = true: the state after such a swap is not modeled, so nothing is planned on it.
 */
export function quotePool(pool, tokenIn, amountIn) {
  const a = nonNeg(amountIn, "amountIn");
  const { zeroForOne, tokenOut } = direction(pool, tokenIn);
  const zero = { amountOut: 0n, tokenOut, exhausted: false, nextPool: pool };
  if (a === 0n) return zero;
  if (pool.kind === "v2") {
    const [rIn, rOut] = zeroForOne ? [pool.reserve0, pool.reserve1] : [pool.reserve1, pool.reserve0];
    const out = cpOut(a, rIn, rOut, pool.feePpm);
    const next = zeroForOne
      ? { ...pool, reserve0: pool.reserve0 + a, reserve1: pool.reserve1 - out }
      : { ...pool, reserve0: pool.reserve0 - out, reserve1: pool.reserve1 + a };
    return { amountOut: out, tokenOut, exhausted: false, nextPool: Object.freeze(next) };
  }
  if (pool.kind === "fluid") {
    const [iIn, iOut, realOut] = zeroForOne
      ? [pool.imaginaryReserve0, pool.imaginaryReserve1, pool.realReserve1]
      : [pool.imaginaryReserve1, pool.imaginaryReserve0, pool.realReserve0];
    const out = cpOut(a, iIn, iOut, pool.feePpm);
    if (out > realOut) return { ...zero, exhausted: true };
    const next = zeroForOne
      ? { ...pool, imaginaryReserve0: iIn + a, imaginaryReserve1: iOut - out, realReserve0: pool.realReserve0 + a, realReserve1: realOut - out }
      : { ...pool, imaginaryReserve1: iIn + a, imaginaryReserve0: iOut - out, realReserve1: pool.realReserve1 + a, realReserve0: realOut - out };
    return { amountOut: out, tokenOut, exhausted: false, nextPool: Object.freeze(next) };
  }
  if (pool.kind === "curve") {
    const [iIn, iOut] = zeroForOne ? [0, 1] : [1, 0];
    const xp = curveXp(pool.balances, pool.rates, pool.id);
    const dxXp = (a * pool.rates[iIn]) / WAD;
    // Zero effective input can never produce output (no phantom 1-wei from Newton tolerance).
    if (dxXp === 0n) return zero;
    const D = curveD(xp, pool.amp);
    // y rounded up by 1 (StableSwap-NG safety margin) so tolerance error always favours the pool.
    const y = curveY(xp[iIn] + dxXp, D, pool.amp) + 1n;
    if (y + 1n >= xp[iOut]) return zero;
    const dyXp = xp[iOut] - y - 1n;
    const dyAfterFee = dyXp - (dyXp * pool.feePpm) / PPM;
    const out = (dyAfterFee * WAD) / pool.rates[iOut];
    if (out === 0n) return zero;
    const balances = [...pool.balances];
    balances[iIn] += a;
    balances[iOut] -= out;
    return { amountOut: out, tokenOut, exhausted: false, nextPool: Object.freeze({ ...pool, balances: Object.freeze(balances) }) };
  }
  return { ...v3Swap(pool, zeroForOne, a), tokenOut };
}

/**
 * Exact marginal out-per-in rate (fee included) as a rational [num, den] in raw token units. No rounding, so a
 * product over a cycle of 6-, 8- and 18-decimal tokens is exact. Curve uses the implicit derivative of the invariant:
 * dy/dx = (4*Ann*x^2*y^2 + D^3*y) / (4*Ann*x^2*y^2 + D^3*x) in scaled units.
 */
export function spotRateFraction(pool, tokenIn) {
  const { zeroForOne } = direction(pool, tokenIn);
  const feeMul = PPM - pool.feePpm;
  if (pool.kind === "v2" || pool.kind === "fluid") {
    const r0 = pool.kind === "v2" ? pool.reserve0 : pool.imaginaryReserve0;
    const r1 = pool.kind === "v2" ? pool.reserve1 : pool.imaginaryReserve1;
    const [rIn, rOut] = zeroForOne ? [r0, r1] : [r1, r0];
    return [rOut * feeMul, rIn * PPM];
  }
  if (pool.kind === "v3") {
    const p2 = pool.sqrtPriceX96 * pool.sqrtPriceX96;
    return zeroForOne ? [p2 * feeMul, Q192 * PPM] : [Q192 * feeMul, p2 * PPM];
  }
  const [iIn, iOut] = zeroForOne ? [0, 1] : [1, 0];
  const xp = curveXp(pool.balances, pool.rates, pool.id);
  const D = curveD(xp, pool.amp);
  const Ann = pool.amp * 2n;
  const x = xp[iIn];
  const y = xp[iOut];
  const common = 4n * Ann * x * x * y * y;
  const D3 = D * D * D;
  return [(common + D3 * y) * pool.rates[iIn] * feeMul, (common + D3 * x) * pool.rates[iOut] * PPM];
}

/** Display-only WAD form of spotRateFraction (pruning never uses this rounded value). */
export function spotRateWad(pool, tokenIn) {
  const [n, d] = spotRateFraction(pool, tokenIn);
  return (n * WAD) / d;
}

// ------------------------------------------------------------------------------------------------ allowlist / graph

function toAllowSet(poolAllowlist) {
  let items;
  if (poolAllowlist instanceof Set) items = [...poolAllowlist];
  else if (Array.isArray(poolAllowlist)) items = poolAllowlist;
  else return refuse("POOL_ALLOWLIST_REQUIRED", "an owner pool allowlist (Set or array of pool ids) is required");
  return new Set(items.map((x) => canonicalId(x, "allowlist entry")));
}

/** Normalise pools and refuse any pool not on the owner allowlist (honeypot / bait-contract defense). */
export function buildPoolGraph(pools, poolAllowlist) {
  const allow = toAllowSet(poolAllowlist);
  if (!Array.isArray(pools) || pools.length === 0) refuse("POOLS_REQUIRED", "pools must be a non-empty array");
  const byId = new Map();
  const seenLower = new Set();
  const adj = new Map();
  for (const raw of pools) {
    const pool = normalizePool(raw);
    if (!allow.has(pool.id)) refuse("I11_POOL_NOT_ALLOWLISTED", `${pool.id} is not on the owner pool allowlist`);
    if (seenLower.has(pool.id.toLowerCase())) refuse("POOL_DUPLICATE", pool.id);
    seenLower.add(pool.id.toLowerCase());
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
    const feeBps = bpsBelowOne(l.feeBps ?? 0n, `${l.name}.feeBps`);
    const liq = l.liquidity?.[token];
    if (liq === undefined) continue;
    const cap = nonNeg(liq, `${l.name}.liquidity.${token}`);
    if (cap > 0n) out.push({ name: l.name, feeBps, cap });
  }
  // Cheapest first; ties broken by name so the allocation is deterministic.
  out.sort((a, b) => (a.feeBps === b.feeBps ? (a.name < b.name ? -1 : a.name > b.name ? 1 : 0) : a.feeBps < b.feeBps ? -1 : 1));
  return out;
}

const lenderFee = (amount, l) => ceilDiv(amount * l.feeBps, BPS);

/**
 * Flash-borrow allocation of `amount` over `sortedLenders` (cheapest first).
 * Default (one ApexAtomicFlashExecutorV3 tx): ONE lender only - the cheapest that covers the whole amount, because
 * the executor's _activePhase lock reverts nested flash callbacks. With allowSplit, the cheapest-first split is used
 * only when it is strictly cheaper than the best single lender that covers the amount. Null when nothing covers it.
 */
export function allocateFlashBorrow(amount, sortedLenders, { allowSplit = false } = {}) {
  const single = sortedLenders.find((l) => l.cap >= amount);
  const singleAlloc = single
    ? { parts: [{ lender: single.name, amount, feeBps: single.feeBps, fee: lenderFee(amount, single) }], fee: lenderFee(amount, single) }
    : null;
  if (!allowSplit) return singleAlloc;
  let left = amount;
  let fee = 0n;
  const parts = [];
  for (const l of sortedLenders) {
    if (left === 0n) break;
    const take = minBig(left, l.cap);
    const f = lenderFee(take, l);
    parts.push({ lender: l.name, amount: take, feeBps: l.feeBps, fee: f });
    fee += f;
    left -= take;
  }
  const split = left > 0n ? null : { parts, fee };
  if (singleAlloc && (!split || singleAlloc.fee <= split.fee)) return singleAlloc;
  return split;
}

const NEG_INF = -(1n << 512n);

/**
 * Borrow size maximising out(x) - x - fee(x) on [1, cap]. Coarse probes first (cap >> k for every k, plus a uniform
 * grid) so quantisation plateaus such as an 18 -> 6 -> 18 decimal round trip (profit = -x until x reaches 1e12) are
 * bracketed; then ternary refinement inside the best probe's bracket and a unit polish. O(log cap) evaluations, so
 * cap = 2^256 - 1 terminates quickly.
 */
function optimiseBorrow(byId, path, cap, allocate) {
  const memo = new Map();
  const evalAt = (x) => {
    const k = x.toString();
    if (memo.has(k)) return memo.get(k);
    let r;
    const alloc = allocate(x);
    if (!alloc) r = { x, profit: NEG_INF };
    else {
      try {
        const { amountOut, legs } = simulatePath(byId, path, x);
        r = { x, profit: amountOut - x - alloc.fee, amountOut, legs, alloc };
      } catch (err) {
        if (!(err instanceof BackrunEngineRefusal) || !err.code.startsWith("CURVE_")) throw err;
        r = { x, profit: NEG_INF };
      }
    }
    memo.set(k, r);
    return r;
  };
  const probes = new Set();
  for (let v = cap; v > 0n; v >>= 1n) probes.add(v);
  const GRID = 32n;
  for (let i = 1n; i <= GRID; i += 1n) {
    const v = (cap * i) / GRID;
    if (v > 0n) probes.add(v);
  }
  const xs = [...probes].sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));
  let j = 0;
  let best = evalAt(xs[0]);
  for (let i = 1; i < xs.length; i += 1) {
    const r = evalAt(xs[i]);
    if (r.profit > best.profit) { best = r; j = i; }
  }
  let lo = j > 0 ? xs[j - 1] : 1n;
  let hi = j < xs.length - 1 ? xs[j + 1] : cap;
  while (hi - lo > 2n) {
    const third = (hi - lo) / 3n;
    const m1 = lo + third;
    const m2 = hi - third;
    if (evalAt(m1).profit < evalAt(m2).profit) lo = m1 + 1n;
    else hi = m2 - 1n;
  }
  for (let x = lo; x <= hi; x += 1n) {
    const r = evalAt(x);
    if (r.profit > best.profit) best = r;
  }
  for (const x of [best.x - 1n, best.x + 1n]) {
    if (x >= 1n && x <= cap) {
      const r = evalAt(x);
      if (r.profit > best.profit) best = r;
    }
  }
  return best;
}

// ------------------------------------------------------------------------------------------------ engine 1

/** Iterative deepening: every 2-hop cycle first, then 3-hop, then 4-hop, so long cycles never starve short ones. */
function enumerateCycles(graph, anchor, dirty, maxHops, budget, stats) {
  const cycles = [];
  for (let depth = 2; depth <= maxHops; depth += 1) {
    const path = [];
    const usedTokens = new Set([anchor]);
    const usedPools = new Set();
    const dfs = (token, dirtyHits) => {
      if (budget.left <= 0) return;
      for (const e of graph.adj.get(token) ?? []) {
        if (budget.left <= 0) return;
        if (usedPools.has(e.poolId)) continue;
        const hits = dirtyHits + (dirty.has(e.poolId) ? 1 : 0);
        if (path.length + 1 === depth) {
          if (e.tokenOut === anchor && hits > 0) {
            stats.cyclesExamined += 1;
            stats.cyclesByHops[depth] = (stats.cyclesByHops[depth] ?? 0) + 1;
            budget.left -= 1;
            cycles.push([...path, e]);
          }
          continue;
        }
        if (e.tokenOut === anchor || usedTokens.has(e.tokenOut)) continue;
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
  }
  return cycles;
}

/**
 * Search 2..maxHops simple cycles starting and ending at a flash-borrowable anchor and crossing >= 1 dirty pool;
 * prune cycles whose exact rational spot product is <= 1, then size the borrow and rank by net profit in wei.
 * Pure: the input pools are never mutated.
 *
 * opts: pools, poolAllowlist, dirtyPoolIds, anchors [{ token, weiPerTokenWad }], lenders [{ name, feeBps, liquidity }],
 *       maxHops (2..4), topK, gasPriceWei, gasUnitsBase, gasUnitsPerHop, minNetProfitWei, profitHaircutBps,
 *       maxCycles, allowMultiLenderSplit (default false: one lender per V3 executor tx).
 */
export function findBestMultiHopFlashArb(opts) {
  const {
    pools, poolAllowlist, dirtyPoolIds, anchors, lenders,
    maxHops = MAX_HOPS, topK = 5, maxCycles = 5_000, allowMultiLenderSplit = false,
  } = opts ?? {};
  const hops = Number(maxHops);
  if (!Number.isInteger(hops) || hops < 2 || hops > MAX_HOPS) refuse("MAX_HOPS_INVALID", `maxHops must be 2..${MAX_HOPS}`);
  const cyclesCap = Number(maxCycles);
  if (!Number.isSafeInteger(cyclesCap) || cyclesCap < 1) refuse("INPUT_INVALID", "maxCycles must be a positive integer");
  const gasPriceWei = nonNeg(opts.gasPriceWei ?? 0n, "gasPriceWei");
  const gasUnitsBase = nonNeg(opts.gasUnitsBase ?? 150_000n, "gasUnitsBase");
  const gasUnitsPerHop = nonNeg(opts.gasUnitsPerHop ?? 110_000n, "gasUnitsPerHop");
  const minNetProfitWei = pos(opts.minNetProfitWei ?? 1n, "minNetProfitWei");
  const haircutBps = bpsBelowOne(opts.profitHaircutBps ?? 1_000n, "profitHaircutBps");

  const graph = buildPoolGraph(pools, poolAllowlist);
  const dirty = new Set((dirtyPoolIds ?? []).map((d) => canonicalId(d, "dirtyPoolId")));
  if (dirty.size === 0) refuse("DIRTY_POOLS_REQUIRED", "at least one dirty pool id is required");
  for (const d of dirty) if (!graph.byId.has(d)) refuse("I11_POOL_NOT_ALLOWLISTED", `dirty pool ${d} is not an allowlisted graph pool`);
  if (!Array.isArray(anchors) || anchors.length === 0) refuse("ANCHORS_REQUIRED", "anchors required");

  const stats = { cyclesExamined: 0, cyclesByHops: {}, prunedBySpot: 0, sized: 0, unprofitable: 0, maxHops: hops };
  const budget = { left: cyclesCap };
  const results = [];
  for (const anchor of anchors) {
    const token = canonicalId(anchor?.token, "anchor.token");
    const weiPerTokenWad = pos(anchor.weiPerTokenWad, `${token}.weiPerTokenWad`);
    const ls = normalizeLenders(lenders, token);
    if (ls.length === 0) continue;
    for (const path of enumerateCycles(graph, token, dirty, hops, budget, stats)) {
      let num = 1n;
      let den = 1n;
      for (const e of path) {
        const [n, d] = spotRateFraction(graph.byId.get(e.poolId), e.tokenIn);
        num *= n;
        den *= d;
      }
      if (num <= den) { stats.prunedBySpot += 1; continue; }
      stats.sized += 1;
      let best = null;
      if (allowMultiLenderSplit) {
        const cap = ls.reduce((s, l) => s + l.cap, 0n);
        best = optimiseBorrow(graph.byId, path, cap, (x) => allocateFlashBorrow(x, ls, { allowSplit: true }));
      } else {
        // Every lender up to its own depth; a shallow 0-bps lender never hides a deeper one that nets more.
        for (const l of ls) {
          const r = optimiseBorrow(graph.byId, path, l.cap, (x) => allocateFlashBorrow(x, [l]));
          if (!best || r.profit > best.profit) best = r;
        }
      }
      if (!best || best.profit <= 0n) { stats.unprofitable += 1; continue; }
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
        spotProductNum: num,
        spotProductDen: den,
        spotProductWad: (num * WAD) / den,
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
    action: "FLASH_ARB",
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

function hasOwn(o, k) {
  return o !== null && typeof o === "object" && Object.prototype.hasOwnProperty.call(o, k);
}

function txIndexOf(leg, name) {
  const t = leg.txIndex;
  if (!(typeof t === "bigint" || Number.isSafeInteger(t)) || BigInt(t) < 0n) refuse("I11_TX_INDEX_ORDER", `${name}.txIndex must be an integer >= 0`);
  return BigInt(t);
}

/**
 * I11 backrun-only order check. Accepts only { placement: "BACKRUN_ONLY", targetIndex: 0, ourIndex: 1,
 * txs: [{ role: "TARGET", txHash }, { role: "OURS", plan }] } with our plan built by our own executor: no raw / signed
 * tx, no signature parts, no raw calldata (so rival calldata can never ride along), non-empty legs or a sized
 * liquidation, and, when tx indexes are given, ours strictly after the target.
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
  const [target, ours] = bundle.txs;
  canonicalTxHash(target.txHash, "target txHash");
  const plan = ours.plan;
  for (const k of OUR_LEG_FORBIDDEN_FIELDS) {
    if (hasOwn(ours, k) || hasOwn(plan, k)) {
      const copy = k === "calldata" || k === "data" || k === "input";
      refuse(copy ? "I11_CALLDATA_COPY_FORBIDDEN" : "I11_RAW_OR_SIGNED_TX_FORBIDDEN", `our leg carries ${k}`);
    }
  }
  if (!plan || plan.executor !== EXECUTOR_NAME || plan.calldataOrigin !== OWN_CALLDATA_ORIGIN) {
    refuse("I11_CALLDATA_COPY_FORBIDDEN", "our leg must be our own deterministic executor plan");
  }
  if (typeof plan.minProfit !== "bigint" || plan.minProfit <= 0n) refuse("I11_MIN_PROFIT_REQUIRED", "minProfit must be > 0");
  if (plan.checkNoLoss !== true) refuse("I11_CHECK_NO_LOSS_REQUIRED", "executor _checkNoLoss must be on");
  if (plan.signed !== false || plan.broadcast !== false) refuse("DISARMED_PLAN_REQUIRED", "this module never signs or broadcasts");
  if (!Array.isArray(plan.flashLoans) || plan.flashLoans.length === 0) refuse("I11_PLAN_EMPTY", "plan has no flash loan");
  if (plan.action === "FLASH_LIQUIDATE") {
    if (typeof plan.repayAmount !== "bigint" || plan.repayAmount <= 0n) refuse("I11_PLAN_EMPTY", "liquidation repay must be > 0");
  } else if (plan.action === "FLASH_ARB") {
    if (!Array.isArray(plan.legs) || plan.legs.length < 2 || plan.legs.some((l) => typeof l?.poolId !== "string" || !l.poolId)) {
      refuse("I11_PLAN_EMPTY", "arb plan needs >= 2 validated legs");
    }
  } else {
    refuse("I11_PLAN_EMPTY", `unknown plan action ${plan.action}`);
  }
  if (target.txIndex !== undefined || ours.txIndex !== undefined) {
    if (txIndexOf(ours, "ours") <= txIndexOf(target, "target")) refuse("I11_TX_INDEX_ORDER", "our tx must land after the target tx");
  }
  return true;
}

function backrunBundle(targetTxHash, plan, extra = {}, { targetTxIndex } = {}) {
  const t = { role: ROLE_TARGET, txHash: canonicalTxHash(targetTxHash, "targetTxHash") };
  const o = { role: ROLE_OURS, plan };
  if (targetTxIndex !== undefined) {
    t.txIndex = targetTxIndex;
    o.txIndex = targetTxIndex + 1n;
  }
  const bundle = Object.freeze({
    placement: PLACEMENT_BACKRUN_ONLY,
    targetIndex: 0,
    ourIndex: 1,
    txs: Object.freeze([Object.freeze(t), Object.freeze(o)]),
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
  const targetTxHash = canonicalTxHash(pendingSwap.targetTxHash, "targetTxHash");
  if (!["MEV_SHARE_HINT", "POOL_IMPACT_DECODE"].includes(pendingSwap.source)) refuse("PENDING_SOURCE_UNSUPPORTED", `${pendingSwap.source}`);
  const poolId = canonicalId(pendingSwap.poolId, "pendingSwap.poolId");
  const allow = toAllowSet(arbOpts.poolAllowlist);
  if (!allow.has(poolId)) refuse("I11_POOL_NOT_ALLOWLISTED", `target pool ${poolId} is not allowlisted`);
  if (!Array.isArray(arbOpts.pools)) refuse("POOLS_REQUIRED", "pools must be an array");
  const sameId = (p) => typeof p?.id === "string" && p.id.length > 0 && canonicalId(p.id, "pool.id") === poolId;
  const raw = arbOpts.pools.find(sameId);
  if (!raw) refuse("I11_POOL_NOT_ALLOWLISTED", `target pool ${poolId} is not in the pool set`);
  const amountIn = pos(pendingSwap.amountIn, "pendingSwap.amountIn");
  const before = normalizePool(raw);
  const whale = quotePool(before, canonicalId(pendingSwap.tokenIn, "pendingSwap.tokenIn"), amountIn);
  if (whale.exhausted) refuse("PENDING_SWAP_EXCEEDS_MODELED_LIQUIDITY", "post-swap state is outside modeled liquidity; not planned");
  if (whale.amountOut === 0n) refuse("PENDING_SWAP_WOULD_REVERT", "the target swap returns 0 on the modeled pool");
  const mutatedPools = arbOpts.pools.map((p) => (sameId(p) ? whale.nextPool : p));
  const arb = findBestMultiHopFlashArb({ ...arbOpts, pools: mutatedPools, dirtyPoolIds: [poolId] });
  const base = { targetTxHash, targetPoolId: poolId, whaleAmountOut: whale.amountOut, postSwapPool: whale.nextPool, stats: arb.stats };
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
 * pendingOracle: { feedId, roundId, answeredInRound, newAnswer, updatedAt, targetTxHash, blockNumber, txIndex }.
 * feeds: { [feedId]: { asset, decimals } }, pricesWad: { token: usdWad }, tokenDecimals: { token: 0..36 },
 * borrowers: [{ id, protocol, collateralToken, collateralAmount, debtToken, debtAmount, liquidationThresholdBps,
 *               liquidationBonusBps, closeFactorBps }], lenders, nativeUsdWad, gasPriceWei, gasUnits, swapSlippageBps,
 * maxOracleAgeSec (120), maxFutureSkewSec (0: a future-dated round refuses), allowMultiLenderSplit (false).
 */
export function planPendingOracleBackrun(opts) {
  const { pendingOracle: o, feeds, pricesWad, tokenDecimals, borrowers, lenders } = opts ?? {};
  if (!o || typeof o !== "object") refuse("PENDING_ORACLE_REQUIRED", "pendingOracle required");
  const targetTxHash = canonicalTxHash(o.targetTxHash, "oracle targetTxHash");
  const feed = feeds?.[o.feedId];
  if (!feed) refuse("ORACLE_FEED_UNKNOWN", `${o.feedId}`);
  const roundId = big(o.roundId, "roundId");
  const answeredInRound = big(o.answeredInRound, "answeredInRound");
  if (roundId <= 0n) refuse("ORACLE_ROUND_INCOMPLETE", `roundId ${roundId} must be > 0`);
  if (answeredInRound < roundId) refuse("ORACLE_ROUND_INCOMPLETE", `answeredInRound ${answeredInRound} < roundId ${roundId}`);
  const newAnswer = big(o.newAnswer, "newAnswer");
  if (newAnswer <= 0n) refuse("ORACLE_ANSWER_NON_POSITIVE", `${o.feedId}: ${newAnswer}`);
  const nowSec = big(opts.nowSec, "nowSec");
  const updatedAt = big(o.updatedAt, "updatedAt");
  if (updatedAt <= 0n) refuse("ORACLE_ROUND_INCOMPLETE", "updatedAt must be > 0");
  const maxAge = nonNeg(opts.maxOracleAgeSec ?? 120n, "maxOracleAgeSec");
  const maxSkew = nonNeg(opts.maxFutureSkewSec ?? 0n, "maxFutureSkewSec");
  if (updatedAt > nowSec + maxSkew) refuse("ORACLE_UPDATE_FUTURE", `updatedAt ${updatedAt} > now ${nowSec} + ${maxSkew}`);
  if (nowSec - updatedAt > maxAge) refuse("ORACLE_UPDATE_STALE", `age ${nowSec - updatedAt}s > ${maxAge}s`);
  const blockNumber = pos(o.blockNumber, "blockNumber");
  const txIndex = nonNeg(o.txIndex, "txIndex");
  const feedDecimals = decimalsOf(feed.decimals, "feed.decimals");
  if (feedDecimals > 18n) refuse("ORACLE_DECIMALS_UNSUPPORTED", `${feedDecimals}`);
  const newPriceWad = newAnswer * 10n ** (18n - feedDecimals);
  const nativeUsdWad = pos(opts.nativeUsdWad, "nativeUsdWad");
  const gasPriceWei = nonNeg(opts.gasPriceWei ?? 0n, "gasPriceWei");
  const gasUnits = nonNeg(opts.gasUnits ?? 650_000n, "gasUnits");
  const slipBps = bpsBelowOne(opts.swapSlippageBps ?? 30n, "swapSlippageBps");
  const minNetProfitWei = pos(opts.minNetProfitWei ?? 1n, "minNetProfitWei");
  const haircutBps = bpsBelowOne(opts.profitHaircutBps ?? 1_000n, "profitHaircutBps");
  const allowSplit = Boolean(opts.allowMultiLenderSplit);

  const priceBefore = (t) => pos(pricesWad?.[t], `price ${t}`);
  const priceAfter = (t) => (t === feed.asset ? newPriceWad : priceBefore(t));
  const dec = (t) => decimalsOf(tokenDecimals?.[t], `decimals ${t}`);
  const usdToWei = (usdWad) => (usdWad * WAD) / nativeUsdWad;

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

    let closeFactorBps = pos(b.closeFactorBps ?? AAVE_DEFAULT_CLOSE_FACTOR_BPS, "closeFactorBps");
    if (closeFactorBps > BPS) refuse("INPUT_INVALID", `${b.id}: closeFactorBps must be <= 10000`);
    const bonusBps = nonNeg(b.liquidationBonusBps ?? 500n, "liquidationBonusBps");
    const debtUsd = valueUsdWad(pos0.debtAmount, debtPx, pos0.debtDecimals);
    const collUsd = valueUsdWad(pos0.collateralAmount, colPx, pos0.collateralDecimals);
    const aaveRules = AAVE_RULE_PROTOCOLS.includes(b.protocol);
    if (aaveRules) {
      // Aave V3.3: 100 % close when HF < 0.95 or either side is below $2,000; otherwise at most 50 %.
      const fullClose = hfAfter < AAVE_FULL_CLOSE_HF_WAD || debtUsd < AAVE_FULL_CLOSE_BASE_USD_WAD || collUsd < AAVE_FULL_CLOSE_BASE_USD_WAD;
      closeFactorBps = fullClose ? BPS : minBig(closeFactorBps, AAVE_DEFAULT_CLOSE_FACTOR_BPS);
    }
    let repay = (pos0.debtAmount * closeFactorBps) / BPS;
    if (repay <= 0n) { skipped.push({ id: b.id, reason: "ZERO_SIZE" }); continue; }
    const colScale = 10n ** pos0.collateralDecimals;
    let repayUsd = valueUsdWad(repay, debtPx, pos0.debtDecimals);
    let seize = (repayUsd * (BPS + bonusBps) * colScale) / (BPS * colPx);
    if (seize > pos0.collateralAmount) {
      // Bad-debt edge: cap seizure at the collateral and shrink repay to match (rounded up, never to zero).
      seize = pos0.collateralAmount;
      const cappedRepayUsd = (valueUsdWad(seize, colPx, pos0.collateralDecimals) * BPS) / (BPS + bonusBps);
      repay = minBig(pos0.debtAmount, ceilDiv(cappedRepayUsd * 10n ** pos0.debtDecimals, debtPx));
      repayUsd = valueUsdWad(repay, debtPx, pos0.debtDecimals);
    }
    if (repay <= 0n || seize <= 0n) { skipped.push({ id: b.id, reason: "ZERO_SIZE" }); continue; }
    if (aaveRules && repay < pos0.debtAmount) {
      // Aave V3.3 dust rule: a partial liquidation must leave >= $1,000 of debt and of collateral.
      const leftDebtUsd = valueUsdWad(pos0.debtAmount - repay, debtPx, pos0.debtDecimals);
      const leftCollUsd = valueUsdWad(pos0.collateralAmount - seize, colPx, pos0.collateralDecimals);
      if (leftDebtUsd < AAVE_MIN_LEFTOVER_USD_WAD || leftCollUsd < AAVE_MIN_LEFTOVER_USD_WAD) {
        skipped.push({ id: b.id, reason: "AAVE_DUST_RULE", leftDebtUsd, leftCollUsd });
        continue;
      }
    }
    const alloc = allocateFlashBorrow(repay, normalizeLenders(lenders, b.debtToken), { allowSplit });
    if (!alloc) { skipped.push({ id: b.id, reason: "FLASH_LIQUIDITY_SHORT" }); continue; }
    const seizeUsd = valueUsdWad(seize, colPx, pos0.collateralDecimals);
    const proceedsUsd = seizeUsd - ceilDiv(seizeUsd * slipBps, BPS);
    const feeUsd = valueUsdWad(alloc.fee, debtPx, pos0.debtDecimals);
    const grossUsd = proceedsUsd - repayUsd - feeUsd;
    const grossProfitWei = usdToWei(grossUsd);
    const gasCostWei = gasUnits * gasPriceWei;
    const netProfitWei = grossProfitWei - gasCostWei;
    if (netProfitWei < minNetProfitWei) { skipped.push({ id: b.id, reason: "UNPROFITABLE", netProfitWei }); continue; }
    // Executor floor in debt-token units: repaid debt + fee + haircut profit must come back from the collateral swap.
    const grossDebtUnits = (grossUsd * 10n ** pos0.debtDecimals) / debtPx;
    const minProfit = (grossDebtUnits * (BPS - haircutBps)) / BPS;
    if (minProfit <= 0n) { skipped.push({ id: b.id, reason: "MIN_PROFIT_NOT_POSITIVE" }); continue; }
    candidates.push({
      borrower: b.id, protocol: b.protocol, hfBefore, hfAfter, closeFactorBps, repay, seize, debtToken: b.debtToken,
      collateralToken: b.collateralToken, lenderAllocation: alloc.parts, flashFee: alloc.fee,
      grossProfitUsdWad: grossUsd, grossProfitWei, gasCostWei, netProfitWei, minProfit,
    });
  }
  candidates.sort((a, b) => cmpDesc(a.netProfitWei, b.netProfitWei));
  const base = { targetTxHash, feedId: o.feedId, roundId, newPriceWad, skipped, candidates };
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
    bundle: backrunBundle(targetTxHash, plan, { kind: "ORACLE_UPDATE_BACKRUN", blockNumber }, { targetTxIndex: txIndex }),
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

function shareBps(x, name) {
  const v = big(x, name);
  if (v < 0n || v > BPS) refuse("BID_SHARE_INVALID", `${name} must be 0..10000 bps`);
  return v;
}

/**
 * Adaptive per-(chainId, venue, sizeBucket) bid-share controller.
 *   loss -> next = max(last + escalateStepBps, rivalWinningBps + margin) (margin larger when contested), <= maxBidShareBps
 *   uncontested win with high win rate -> step down by shadeStepBps toward shadeFloorBps (never a cliff, never up)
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
    highWinRateBps: big(cfg.highWinRateBps ?? 7_000n, "highWinRateBps"),
    window: cfg.window ?? 20,
  };
  for (const k of ["defaultStartBps", "escalateStepBps", "outbidMarginBps", "contestedOutbidMarginBps", "shadeStepBps", "shadeFloorBps", "highWinRateBps"]) {
    if (c[k] < 0n || c[k] > BPS) refuse("BID_CONFIG_INVALID", `${k} must be 0..10000`);
  }
  if (!Number.isSafeInteger(c.window) || c.window < 1) refuse("BID_CONFIG_INVALID", "window must be an integer >= 1");
  if (c.shadeFloorBps < minBidShareBps || c.shadeFloorBps > maxBidShareBps) refuse("BID_CONFIG_INVALID", "minBidShareBps <= shadeFloorBps <= maxBidShareBps");
  const clamp = (bps) => maxBig(minBidShareBps, minBig(maxBidShareBps, bps));
  const state = new Map();
  const keyOf = (chainId, venue, sizeBucket) => {
    if (chainId === undefined || typeof venue !== "string" || !venue || typeof sizeBucket !== "string" || !sizeBucket) {
      refuse("BID_KEY_INVALID", "chainId, venue, sizeBucket required");
    }
    const id = big(chainId, "chainId");
    if (id <= 0n) refuse("BID_KEY_INVALID", "chainId must be > 0");
    return `${id}|${venue}|${sizeBucket}`;
  };
  const get = (k) => {
    if (!state.has(k)) state.set(k, { lastBps: null, outcomes: [], lastRivalBps: 0n });
    return state.get(k);
  };
  const winRateBps = (st) => (st.outcomes.length === 0 ? 0n : (BigInt(st.outcomes.filter(Boolean).length) * BPS) / BigInt(st.outcomes.length));

  function nextShareBps({ chainId, venue, sizeBucket, radarPriorBps }) {
    const st = get(keyOf(chainId, venue, sizeBucket));
    if (st.lastBps !== null) return clamp(st.lastBps);
    if (radarPriorBps !== undefined && radarPriorBps !== null) return clamp(shareBps(radarPriorBps, "radarPriorBps") + c.outbidMarginBps);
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
    const ours = clamp(shareBps(r.ourBidShareBps ?? st.lastBps ?? c.defaultStartBps, "ourBidShareBps"));
    const rivalIn = r.winningBidShareBps === undefined ? undefined : shareBps(r.winningBidShareBps, "winningBidShareBps");
    const contested = Boolean(r.contested);
    st.outcomes.push(Boolean(r.won));
    if (st.outcomes.length > c.window) st.outcomes.shift();
    if (!r.won) {
      const rival = rivalIn ?? minBig(BPS, ours + c.escalateStepBps);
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
      // Smooth step toward the floor; a bid already at or below the floor is never raised by shading.
      st.lastBps = ours > c.shadeFloorBps ? clamp(maxBig(c.shadeFloorBps, ours - c.shadeStepBps)) : ours;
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
 * Split a total bid between an EIP-1559 priority fee (paid whenever the tx is included) and a coinbase bribe paid by
 * the executor only after the atomic arb succeeds (0 wei on revert). Worst-case revert cost is
 * gasUnits * maxFeePerGas; maxFeePerGas (default 2 * baseFee + priority) is capped to fit maxTxCostWei, and refuses
 * when the cap would not cover a +12.5 % next-block base fee plus the priority fee.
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
  const minMaxFee = ceilDiv(baseFee * NEXT_BLOCK_BASE_FEE_NUM, NEXT_BLOCK_BASE_FEE_DEN) + maxPriorityFeePerGas;
  const maxFeePerGas = minBig(baseFee * 2n + maxPriorityFeePerGas, cap / units);
  if (maxFeePerGas < minMaxFee) {
    refuse("TX_COST_EXCEEDS_CAP", `cap ${cap} cannot cover ${units} gas at next-block base fee + priority (${minMaxFee}/gas)`);
  }
  const revertExposureWei = units * maxFeePerGas;
  return Object.freeze({
    maxPriorityFeePerGas,
    maxFeePerGas,
    maxFeeCappedByTxCost: maxFeePerGas < baseFee * 2n + maxPriorityFeePerGas,
    priorityWei,
    coinbaseBribeWei,
    coinbaseBribePaidOnlyOnSuccess: true,
    coinbaseBribeCostOnRevertWei: 0n,
    revertExposureWei,
    totalBidWei: priorityWei + coinbaseBribeWei,
  });
}

function assertNoSecretFields(v, where = "payload", seen = new Set()) {
  if (v === null || typeof v !== "object") return;
  if (seen.has(v)) return;
  seen.add(v);
  if (Array.isArray(v)) { v.forEach((x, i) => assertNoSecretFields(x, `${where}[${i}]`, seen)); return; }
  for (const [k, x] of Object.entries(v)) {
    if (FORBIDDEN_PAYLOAD_FIELD_RE.test(k)) refuse("BUILDER_PAYLOAD_SECRET_FIELD", `${where}.${k}`);
    assertNoSecretFields(x, `${where}.${k}`, seen);
  }
}

/**
 * Validate one builder endpoint: known private builder, https on the default port, hostname pinned to that
 * builder's documented hosts, no IP literal (loopback, RFC1918, link-local, metadata, mapped IPv6), no credentials,
 * no query or fragment.
 */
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
  if (u.port !== "") refuse("BUILDER_URL_PORT_FORBIDDEN", `${name}: only the default https port`);
  const host = u.hostname.toLowerCase();
  if (IPV4_LITERAL_RE.test(host) || host.startsWith("[") || host.includes(":")) refuse("BUILDER_URL_IP_LITERAL", `${name}: IP literal host`);
  if (!BUILDER_HOSTS[name].includes(host)) refuse("BUILDER_HOST_NOT_ALLOWLISTED", `${name}: host ${host} is not a pinned ${name} host`);
  return Object.freeze({ name, url: `https://${host}${u.pathname}`, host });
}

/**
 * Per-builder payload plans for one backrun bundle. Scans every caller input for secret-like fields, re-checks I11
 * for the bundle, builds an idempotent client id from the canonical (sorted-key, lowercase-hash) bundle content, and
 * returns DISARMED plans (our tx is an unsigned plan reference, never signed here). Only the mev-share builder gets a
 * payload (mev_sendBundle); every other builder is REFUSED with BUNDLE_HASH_NEEDS_MEVSHARE (OEV P4).
 */
export function buildMultiBuilderFanoutPlan({ bundle, builders, targetBlock, bidSplit = null, maxBlocks = 1n }) {
  assertNoSecretFields(bundle, "bundle");
  assertNoSecretFields(builders, "builders");
  assertNoSecretFields(bidSplit, "bidSplit");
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
  const targetHash = canonicalTxHash(bundle.txs[0].txHash, "target txHash");
  const planRef = `plan-${sha256Hex(stableJson(bundle.txs[1].plan)).slice(0, 32)}`;
  const clientId = `apexbr-${sha256Hex(`${targetHash}|${planRef}|${block}`).slice(0, 32)}`;
  const plans = endpoints.map((ep) => {
    // OEV P4: eth_sendBundle carries signed raw transactions only, so a bundle that references the target by {hash}
    // goes ONLY through MEV-Share mev_sendBundle; every other builder gets no payload (REFUSED), never a {hash} entry.
    if (ep.name !== "mev-share") {
      return Object.freeze({ builder: ep.name, url: ep.url, host: ep.host, clientId, payload: null, dispatch: "REFUSED", refusal: "BUNDLE_HASH_NEEDS_MEVSHARE" });
    }
    const payload = {
      method: "mev_sendBundle",
      params: [{
        version: "v0.1",
        inclusion: { block: `0x${block.toString(16)}`, maxBlock: `0x${(block + span - 1n).toString(16)}` },
        body: [{ hash: targetHash }, { unsignedPlanRef: planRef, canRevert: false }],
      }],
    };
    // Every per-builder bundle keeps the exact [target, ours] order.
    assertBackrunOnlyOrder(bundle);
    return Object.freeze({ builder: ep.name, url: ep.url, host: ep.host, clientId, payload, dispatch: "DISARMED" });
  });
  const result = Object.freeze({
    clientId,
    planRef,
    targetTxHash: targetHash,
    targetBlock: block,
    bidSplit,
    builders: Object.freeze(plans),
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    signsTransactions: SIGNS_TRANSACTIONS,
  });
  assertNoSecretFields(result, "fanout");
  return result;
}
