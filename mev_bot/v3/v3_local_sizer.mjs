/**
 * APEX MEV kit v3.0 — local AMM pre-sizing (additive; the sealed v2.5 kit is unchanged).
 *
 * v2.5 sized every arbitrage route by asking the (virtual) executor: 5 ARB_BRACKET points, then 2 GOLDEN points, then a
 * gas estimate, per stage (2-hop / WOOFi first, 3-hop cycles only after), i.e. 6-21 sequential round trips. v3 finds the
 * optimum LOCALLY from the pool state the per-block Multicall3 read already returned (sqrtPriceX96, in-range
 * liquidity, fee), then verifies the chosen sizes with ONE batched JSON-RPC round trip of executor simulations (the
 * executor's own InsufficientProfit revert stays the only source of truth for profit).
 *
 * Math: exact Uniswap V3 SqrtPriceMath / SwapMath in BigInt (Algebra uses the same price-movement math, with its
 * dynamic fee from globalState's third word). It models the swap inside the ACTIVE tick range only; a size that would
 * cross the range is still verified on chain (and the verification batch also probes smaller sizes), so a model error
 * can only cost a missed opportunity, never a wrong send.
 *
 * Optional Rust N-API: rust/apex-napi/index.mjs exposes `mc_evm_v3_v4_quote` (along with `nativeLoaded`, refusing JS
 * floats) or legacy `v3SwapExactIn` / `v3SwapExactOut` exports. It is used only when `nativeLoaded === true` (and
 * `APEX_NAPI_DISABLE !== "1"`) AND it reproduces the exact JS results bit for bit on every PARITY_VECTORS case;
 * otherwise (including CI without a compiled `.node` binary) the exact JS BigInt implementation runs fail closed.
 */

import fs from "node:fs";
import path from "node:path";
import { pathToFileURL } from "node:url";
import { ROOT } from "../hyperevm_common.mjs";

export const Q96 = 1n << 96n;
export const FEE_DEN = 1_000_000n;
export const NAPI_PATH = path.join(ROOT, "rust", "apex-napi", "index.mjs");

const mulDivUp = (a, b, d) => {
  const p = a * b;
  return p % d === 0n ? p / d : p / d + 1n;
};
const divUp = (a, b) => (a % b === 0n ? a / b : a / b + 1n);

// ---------------------------------------------------------------------------------------------------------------
// Uniswap V3 SqrtPriceMath (BigInt, no overflow branch needed)
// ---------------------------------------------------------------------------------------------------------------
/** getNextSqrtPriceFromAmount0RoundingUp; null when removing `amount` would cross price zero (infeasible). */
export function nextSqrtFromAmount0RoundingUp(sqrtP, liquidity, amount, add) {
  if (amount === 0n) return sqrtP;
  const num1 = liquidity << 96n;
  const product = amount * sqrtP;
  if (add) return mulDivUp(num1, sqrtP, num1 + product);
  if (num1 <= product) return null;
  return mulDivUp(num1, sqrtP, num1 - product);
}

/** getNextSqrtPriceFromAmount1RoundingDown; null when removing `amount` would cross price zero. */
export function nextSqrtFromAmount1RoundingDown(sqrtP, liquidity, amount, add) {
  if (add) return sqrtP + (amount << 96n) / liquidity;
  const q = mulDivUp(amount, Q96, liquidity);
  if (sqrtP <= q) return null;
  return sqrtP - q;
}

/** getAmount0Delta(sqrtA, sqrtB, L, roundUp). */
export function amount0Delta(sqrtA, sqrtB, liquidity, roundUp) {
  let a = sqrtA;
  let b = sqrtB;
  if (a > b) [a, b] = [b, a];
  if (a <= 0n) return null;
  const n1 = liquidity << 96n;
  const n2 = b - a;
  return roundUp ? divUp(mulDivUp(n1, n2, b), a) : (n1 * n2) / b / a;
}

/** getAmount1Delta(sqrtA, sqrtB, L, roundUp). */
export function amount1Delta(sqrtA, sqrtB, liquidity, roundUp) {
  let a = sqrtA;
  let b = sqrtB;
  if (a > b) [a, b] = [b, a];
  return roundUp ? mulDivUp(liquidity, b - a, Q96) : (liquidity * (b - a)) / Q96;
}

function poolOk(p) {
  return p && typeof p.sqrtPriceX96 === "bigint" && p.sqrtPriceX96 > 0n && typeof p.liquidity === "bigint" && p.liquidity > 0n
    && Number.isInteger(p.feePpm) && p.feePpm >= 0 && p.feePpm < 1_000_000;
}

/**
 * Exact-input swap inside the active range: { ok, amountOut, sqrtAfter }. The fee is taken from the input
 * (amountIn x (1e6 - fee) / 1e6, rounded down) exactly as SwapMath.computeSwapStep does when the step ends in range.
 */
export function swapExactIn({ sqrtPriceX96, liquidity, feePpm, zeroForOne, amountIn }) {
  if (!poolOk({ sqrtPriceX96, liquidity, feePpm }) || typeof amountIn !== "bigint" || amountIn <= 0n) return { ok: false, amountOut: 0n };
  const lessFee = (amountIn * (FEE_DEN - BigInt(feePpm))) / FEE_DEN;
  const next = zeroForOne
    ? nextSqrtFromAmount0RoundingUp(sqrtPriceX96, liquidity, lessFee, true)
    : nextSqrtFromAmount1RoundingDown(sqrtPriceX96, liquidity, lessFee, true);
  const out = zeroForOne ? amount1Delta(next, sqrtPriceX96, liquidity, false) : amount0Delta(sqrtPriceX96, next, liquidity, false);
  if (out == null) return { ok: false, amountOut: 0n };
  return { ok: true, amountOut: out, sqrtAfter: next };
}

/**
 * Exact-output swap inside the active range: { ok, amountIn (fee included), sqrtAfter }, or { ok: false } when the
 * range cannot deliver `amountOut`. Mirrors getNextSqrtPriceFromOutput + getAmountXDelta(roundUp) + the fee
 * mulDivRoundingUp(amountIn, fee, 1e6 - fee).
 */
export function swapExactOut({ sqrtPriceX96, liquidity, feePpm, zeroForOne, amountOut }) {
  if (!poolOk({ sqrtPriceX96, liquidity, feePpm }) || typeof amountOut !== "bigint" || amountOut <= 0n) return { ok: false, amountIn: 0n };
  const next = zeroForOne
    ? nextSqrtFromAmount1RoundingDown(sqrtPriceX96, liquidity, amountOut, false)
    : nextSqrtFromAmount0RoundingUp(sqrtPriceX96, liquidity, amountOut, false);
  if (next == null || next <= 0n) return { ok: false, amountIn: 0n };
  const inNet = zeroForOne ? amount0Delta(next, sqrtPriceX96, liquidity, true) : amount1Delta(sqrtPriceX96, next, liquidity, true);
  if (inNet == null) return { ok: false, amountIn: 0n };
  const fee = BigInt(feePpm);
  return { ok: true, amountIn: inNet + mulDivUp(inNet, fee, FEE_DEN - fee), sqrtAfter: next };
}

export const JS_IMPL = Object.freeze({ source: "js-bigint", swapExactIn, swapExactOut });

// ---------------------------------------------------------------------------------------------------------------
// Route profits (exact, in the route's profit token; null = infeasible at that size)
// ---------------------------------------------------------------------------------------------------------------
/**
 * The 2-hop flash arbitrage of keeper_engine v3ArbCall: borrow x of token0 from `lo` (exact output, token1 in), sell
 * x of token0 on `hi` (exact input), repay lo in token1. Profit in token1 = hiOut(x) - loIn(x).
 */
export function twoHopProfit(lo, hi, x, impl = JS_IMPL) {
  const pay = impl.swapExactOut({ ...lo, zeroForOne: false, amountOut: x });
  if (!pay.ok) return null;
  const got = impl.swapExactIn({ ...hi, zeroForOne: true, amountIn: x });
  if (!got.ok) return null;
  return got.amountOut - pay.amountIn;
}

/** A path of exact-input legs [{ pool, from }] starting with x of the root token: out - x (the 3-hop cycles). */
export function pathProfit(legs, x, impl = JS_IMPL) {
  let amt = x;
  for (const leg of legs) {
    const r = impl.swapExactIn({ ...leg.pool, zeroForOne: String(leg.from).toLowerCase() === String(leg.pool.token0).toLowerCase(), amountIn: amt });
    if (!r.ok || r.amountOut <= 0n) return null;
    amt = r.amountOut;
  }
  return amt - x;
}

/**
 * The WOOFi round trip of keeper_engine woofiArbCall: x of `from` into WOOFi at the per-block quote (outRaw / inRaw,
 * linear: WOOFi's sPMM impact is small and the on-chain verification decides), then the exit pool back to `from`.
 * Above capInRaw (50 % of WOOFi's poolSize(to)) it is infeasible.
 */
export function woofiProfit(quote, exit, x, impl = JS_IMPL) {
  if (!(quote?.inRaw > 0n) || !(quote?.outRaw > 0n)) return null;
  if (quote.capInRaw != null && x > quote.capInRaw) return null;
  const toAmt = (x * quote.outRaw) / quote.inRaw;
  if (toAmt <= 0n) return null;
  const r = impl.swapExactIn({ ...exit, zeroForOne: String(quote.to).toLowerCase() === String(exit.token0).toLowerCase(), amountIn: toAmt });
  if (!r.ok) return null;
  return r.amountOut - x;
}

// ---------------------------------------------------------------------------------------------------------------
// Optimisation: golden-section search in log(size) (a scale: 25 USD .. 250k USD is 4 decades), exact BigInt profits
// ---------------------------------------------------------------------------------------------------------------
const PHI = (Math.sqrt(5) - 1) / 2;

/**
 * The size in [lo, hi] (BigInt raw units) maximising f (BigInt profit, null = infeasible = worst), by golden-section
 * search on log(x): profit is concave in x within the active range, so unimodal in log(x). `iterations` golden steps
 * (default 30: a 1e4 range narrows to ~0.02 %), every evaluation memoised. { x, profit, evals } with profit null when
 * no size is feasible.
 */
export function goldenMaxLog(f, lo, hi, { iterations = 30 } = {}) {
  if (typeof lo !== "bigint" || typeof hi !== "bigint" || lo <= 0n || hi < lo) return { x: null, profit: null, evals: 0 };
  const memo = new Map();
  const evalAt = (x) => {
    const k = x.toString();
    if (!memo.has(k)) {
      let v = null;
      try {
        v = f(x);
      } catch {
        v = null;
      }
      memo.set(k, typeof v === "bigint" ? v : null);
    }
    return memo.get(k);
  };
  const better = (a, b) => (a == null ? false : b == null ? true : a > b);
  if (hi === lo) return { x: lo, profit: evalAt(lo), evals: memo.size };
  const L = Math.log(Number(lo));
  const H = Math.log(Number(hi));
  const toX = (u) => {
    let x;
    try {
      x = BigInt(Math.round(Math.exp(u)));
    } catch {
      x = lo;
    }
    return x < lo ? lo : x > hi ? hi : x;
  };
  let a = L;
  let b = H;
  let c = b - PHI * (b - a);
  let d = a + PHI * (b - a);
  let fc = evalAt(toX(c));
  let fd = evalAt(toX(d));
  for (let i = 0; i < iterations; i++) {
    // ties and two infeasible points move towards SMALLER sizes (infeasibility grows with size)
    if (better(fd, fc)) {
      a = c;
      c = d;
      fc = fd;
      d = a + PHI * (b - a);
      fd = evalAt(toX(d));
    } else {
      b = d;
      d = c;
      fd = fc;
      c = b - PHI * (b - a);
      fc = evalAt(toX(c));
    }
  }
  let best = null;
  for (const x of [lo, toX(c), toX(d), toX((a + b) / 2)]) {
    const v = evalAt(x);
    if (best == null || better(v, best.profit)) best = { x, profit: v };
  }
  return { x: best?.x ?? null, profit: best?.profit ?? null, evals: memo.size };
}

/**
 * The verification sizes for a local optimum x*: x* times each fraction (default 1 and 0.5), clamped to [lo, hi],
 * de-duplicated, largest first.
 */
export function verificationSizes(xStar, lo, hi, fractions = [1, 0.5]) {
  if (typeof xStar !== "bigint" || xStar <= 0n) return [];
  const out = new Set();
  for (const f of fractions) {
    const bp = BigInt(Math.max(1, Math.min(10_000, Math.round(Number(f) * 10_000))));
    let x = (xStar * bp) / 10_000n;
    if (x < lo) x = lo;
    if (x > hi) x = hi;
    if (x > 0n) out.add(x.toString());
  }
  return [...out].map((s) => BigInt(s)).sort((p, q) => (p > q ? -1 : p < q ? 1 : 0));
}

/**
 * The local sizer: sizeTwoHop / sizeCycle / sizeWoofi each return { ok, x, profit, evals, source } with ok only for a
 * strictly positive local profit (a route the model already rejects is not simulated at all).
 */
export function createLocalSizer({ impl = JS_IMPL, iterations = 30 } = {}) {
  const wrap = (f, lo, hi) => {
    const r = goldenMaxLog(f, lo, hi, { iterations });
    return { ok: r.profit != null && r.profit > 0n, x: r.x, profit: r.profit, evals: r.evals, source: impl.source };
  };
  return {
    source: impl.source,
    sizeTwoHop: (lo, hi, minRaw, maxRaw) => wrap((x) => twoHopProfit(lo, hi, x, impl), minRaw, maxRaw),
    sizeCycle: (legs, minRaw, maxRaw) => wrap((x) => pathProfit(legs, x, impl), minRaw, maxRaw),
    sizeWoofi: (quote, exit, minRaw, maxRaw) => wrap((x) => woofiProfit(quote, exit, x, impl), minRaw, maxRaw),
  };
}

// ---------------------------------------------------------------------------------------------------------------
// Optional Rust N-API, behind an exact-parity gate
// ---------------------------------------------------------------------------------------------------------------
// Fixed cases every N-API build must reproduce bit for bit (price 1:1 and skewed, 5 bp .. 1 % fees, both directions).
export const PARITY_VECTORS = Object.freeze([
  { sqrtPriceX96: Q96, liquidity: 10n ** 18n, feePpm: 500, zeroForOne: true, amount: 10n ** 17n },
  { sqrtPriceX96: Q96, liquidity: 10n ** 18n, feePpm: 500, zeroForOne: false, amount: 10n ** 17n },
  { sqrtPriceX96: Q96, liquidity: 10n ** 18n, feePpm: 3000, zeroForOne: true, amount: 12_345_678_901_234n },
  { sqrtPriceX96: 79228162514264337593543950336n * 3n, liquidity: 7n * 10n ** 21n, feePpm: 100, zeroForOne: false, amount: 5n * 10n ** 18n },
  { sqrtPriceX96: 1_771_595_571_142_957_166_518_320_255_467_520n, liquidity: 4_200_000_000_000_000n, feePpm: 10_000, zeroForOne: true, amount: 99_999n },
  { sqrtPriceX96: 3_543_191_142_285_914_205_922_034n, liquidity: 123_456_789_012_345_678n, feePpm: 2_900, zeroForOne: false, amount: 1_000_000n },
]);

const MC_MIN_SQRT_PRICE_X96 = 4_295_128_739n;
const MC_MAX_SQRT_PRICE_X96 = 170_141_183_460_469_231_731_687_303_715_884_105_727n;
const U128_MAX = (1n << 128n) - 1n;

function napiWrap(mod) {
  const asIn = (r) => (r == null ? { ok: false, amountOut: 0n } : { ok: true, amountOut: BigInt(r) });
  const asOut = (r) => (r == null ? { ok: false, amountIn: 0n } : { ok: true, amountIn: BigInt(r) });
  return Object.freeze({
    source: "napi",
    swapExactIn: ({ sqrtPriceX96, liquidity, feePpm, zeroForOne, amountIn }) => {
      if (!poolOk({ sqrtPriceX96, liquidity, feePpm }) || typeof amountIn !== "bigint" || amountIn <= 0n) return { ok: false, amountOut: 0n };
      return asIn(mod.v3SwapExactIn(String(sqrtPriceX96), String(liquidity), feePpm, Boolean(zeroForOne), String(amountIn)));
    },
    swapExactOut: ({ sqrtPriceX96, liquidity, feePpm, zeroForOne, amountOut }) => {
      if (!poolOk({ sqrtPriceX96, liquidity, feePpm }) || typeof amountOut !== "bigint" || amountOut <= 0n) return { ok: false, amountIn: 0n };
      return asOut(mod.v3SwapExactOut(String(sqrtPriceX96), String(liquidity), feePpm, Boolean(zeroForOne), String(amountOut)));
    },
  });
}

function napiWrapMcEvm(mod) {
  return Object.freeze({
    source: "napi",
    swapExactIn: ({ sqrtPriceX96, liquidity, feePpm, zeroForOne, amountIn }) => {
      if (!poolOk({ sqrtPriceX96, liquidity, feePpm }) || typeof amountIn !== "bigint" || amountIn <= 0n) {
        return { ok: false, amountOut: 0n };
      }
      const zfo = Boolean(zeroForOne);
      const inDomain =
        amountIn <= U128_MAX &&
        liquidity <= U128_MAX &&
        (zfo
          ? sqrtPriceX96 > MC_MIN_SQRT_PRICE_X96 && sqrtPriceX96 <= MC_MAX_SQRT_PRICE_X96
          : sqrtPriceX96 >= MC_MIN_SQRT_PRICE_X96 && sqrtPriceX96 < MC_MAX_SQRT_PRICE_X96);
      if (!inDomain) {
        return swapExactIn({ sqrtPriceX96, liquidity, feePpm, zeroForOne: zfo, amountIn });
      }
      const q = mod.mc_evm_v3_v4_quote(amountIn, {
        sqrt_price_x96: sqrtPriceX96,
        liquidity,
        ticks: [],
        zero_for_one: zfo,
        fee_ppm: BigInt(feePpm),
        hook_fee_ppm: 0n,
        sqrt_price_limit_x96: zfo ? MC_MIN_SQRT_PRICE_X96 : MC_MAX_SQRT_PRICE_X96,
      });
      if (!q || typeof q.amount_out !== "bigint" || typeof q.sqrt_price_end_x96 !== "bigint" || typeof q.exhausted !== "boolean") {
        throw new TypeError("mc_evm_v3_v4_quote returned malformed quote");
      }
      if (q.exhausted) return { ok: false, amountOut: 0n };
      return { ok: true, amountOut: q.amount_out, sqrtAfter: q.sqrt_price_end_x96 };
    },
    swapExactOut,
  });
}

/** Whether `impl` reproduces JS_IMPL exactly on every parity vector (both functions). */
export function napiParity(impl) {
  for (const v of PARITY_VECTORS) {
    const base = { sqrtPriceX96: v.sqrtPriceX96, liquidity: v.liquidity, feePpm: v.feePpm, zeroForOne: v.zeroForOne };
    const a = JS_IMPL.swapExactIn({ ...base, amountIn: v.amount });
    const b = impl.swapExactIn({ ...base, amountIn: v.amount });
    if (a.ok !== b.ok || a.amountOut !== b.amountOut || (b.sqrtAfter !== undefined && a.sqrtAfter !== b.sqrtAfter)) return false;
    const c = JS_IMPL.swapExactOut({ ...base, amountOut: v.amount });
    const d = impl.swapExactOut({ ...base, amountOut: v.amount });
    if (c.ok !== d.ok || c.amountIn !== d.amountIn) return false;
  }
  return true;
}

/**
 * Load the optional N-API sizer: { ok: true, impl } only when the module exists, is enabled (`APEX_NAPI_DISABLE !== "1"`),
 * exports either `mc_evm_v3_v4_quote` (with `nativeLoaded === true`) or legacy `v3SwapExactIn`/`v3SwapExactOut`, and passes
 * napiParity(); otherwise { ok: false, reason, impl: JS_IMPL } (NAPI_DISABLED / NAPI_ABSENT / NAPI_LOAD_FAILED /
 * NAPI_NATIVE_UNLOADED / NAPI_API_MISSING / NAPI_PARITY_MISMATCH). Never throws.
 */
export async function loadNapiSizer(options = {}) {
  const { modulePath = NAPI_PATH, exists = fs.existsSync, importer } = options;
  const useDefaultImporter = importer === undefined;
  const env = options.env !== undefined ? options.env : process.env;
  let present = false;
  try {
    present = Boolean(exists(modulePath));
  } catch {
    present = false;
  }
  if (!present) return { ok: false, reason: "NAPI_ABSENT", impl: JS_IMPL };
  if ((useDefaultImporter || options.env !== undefined) && env?.APEX_NAPI_DISABLE === "1") {
    return { ok: false, reason: "NAPI_DISABLED", impl: JS_IMPL };
  }
  let mod;
  try {
    const load = useDefaultImporter ? (p) => import(pathToFileURL(p).href) : importer;
    mod = await load(modulePath);
  } catch {
    return { ok: false, reason: "NAPI_LOAD_FAILED", impl: JS_IMPL };
  }
  const fns = mod?.default && typeof mod.default === "object" ? mod.default : mod;
  let impl = null;
  if (typeof fns?.v3SwapExactIn === "function" && typeof fns?.v3SwapExactOut === "function") {
    impl = napiWrap(fns);
  } else if (typeof fns?.mc_evm_v3_v4_quote === "function") {
    if (fns.nativeLoaded !== true) {
      return { ok: false, reason: "NAPI_NATIVE_UNLOADED", impl: JS_IMPL };
    }
    impl = napiWrapMcEvm(fns);
  } else {
    return { ok: false, reason: "NAPI_API_MISSING", impl: JS_IMPL };
  }
  let same = false;
  try {
    same = napiParity(impl);
  } catch {
    same = false;
  }
  return same ? { ok: true, reason: null, impl } : { ok: false, reason: "NAPI_PARITY_MISMATCH", impl: JS_IMPL };
}

/** fn over items with at most `limit` in flight, results in input order (one failure rejects, like Promise.all). */
export async function mapBounded(items, limit, fn) {
  const out = new Array(items.length);
  let next = 0;
  const worker = async () => {
    for (let i = next++; i < items.length; i = next++) out[i] = await fn(items[i], i);
  };
  await Promise.all(Array.from({ length: Math.max(1, Math.min(limit | 0 || 1, items.length)) }, worker));
  return out;
}

// Aave v3.3+: the close factor is 100% when HF < 0.95 or the position is under $2,000, and a liquidation leaving under
// $1,000 behind reverts, so such a position is closed in full: debtToCover = ceil(debt * 1.001) + 1 (Aave caps it at the
// debt owed; the margin covers interest accrued until inclusion). null: not eligible.
export const AAVE_FULL_CLOSE_HF_WAD = 95n * 10n ** 16n;
export const AAVE_FULL_CLOSE_DEBT_USD = 2_000;
export function aaveFullCloseCover({ debtRaw, hfWad, debtUsd }) {
  if (typeof debtRaw !== "bigint" || debtRaw <= 0n || typeof hfWad !== "bigint") return null;
  if (!(hfWad < AAVE_FULL_CLOSE_HF_WAD || (Number.isFinite(debtUsd) && debtUsd < AAVE_FULL_CLOSE_DEBT_USD))) return null;
  return (debtRaw * 1001n + 999n) / 1000n + 1n;
}

/** An upper bound of the debt behind a sealed planLiquidation cover: cover = floor(debt * ppm * 999 / 1e9). */
export function debtUpperFromCover(cover, ppm) {
  const k = BigInt(ppm) * 999n;
  return ((BigInt(cover) + 1n) * 1_000_000_000n + k - 1n) / k;
}
