/**
 * Wave 68 Track 5: seeded native-vs-JS-twin parity sweep and hrtime latency for the 3 Wave 67-Max JSON-ABI kernels.
 *
 *   curve_stableswap_ng_quote     vs stablecoin_depeg_bot/stableswap_math.mjs getDyDetailed (all 9 output fields)
 *   split_swap_waterfill_quote    vs univ4_fluid_bot/flashloan_optimal_sizer.mjs quoteSplitExit over the same venues
 *   multihop_cycle_eval_and_size  vs an exact BigInt rational pre-filter + sizeFlashloan per cycle, best cycle picked
 *
 * Every comparison is exact (BigInt values and the ok/refusal flag). Used by `test_napi_parity.mjs`; also runnable alone:
 *   node rust/apex-napi/w67max_parity.mjs [--json]
 */

import assert from "node:assert/strict";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

import {
  balancesToXp,
  computeD,
  dynamicFee,
  getDy,
  getDyDetailed,
} from "../../stablecoin_depeg_bot/stableswap_math.mjs";
import {
  makeUniV4MultiTickQuote,
  quoteSplitExit,
  sizeFlashloan,
  tickToSqrtPriceX96,
} from "../../univ4_fluid_bot/flashloan_optimal_sizer.mjs";

const U128_MAX = (1n << 128n) - 1n;
const Q192 = 1n << 192n;
const PPM = 1_000_000n;
const FEE_DEN = 10_000_000_000n;
const E18 = 10n ** 18n;

// ------------------------------------------------------------------------------------------------ deterministic PRNG
function mulberry32(seed) {
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6d2b79f5) >>> 0;
    let t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return (t ^ (t >>> 14)) >>> 0;
  };
}

function makeRng(seed) {
  const next = mulberry32(seed);
  const int = (n) => next() % n;
  const big = (lo, hi) => {
    // uniform-ish BigInt in [lo, hi]
    const span = hi - lo + 1n;
    let r = 0n;
    for (let i = 0; i < 8; i++) r = (r << 32n) | BigInt(next());
    return lo + (r % span);
  };
  const pick = (arr) => arr[int(arr.length)];
  return { int, big, pick };
}

function isqrt(n) {
  if (n < 2n) return n;
  let x = 1n << BigInt(Math.ceil(n.toString(2).length / 2));
  for (let y = (x + n / x) / 2n; y < x; y = (x + n / x) / 2n) x = y;
  return x;
}

// ------------------------------------------------------------------------------------------------ JS twins of the venue model
/** The same venue as the native `Venue::quote`: `(amount) => BigInt | null`, every failure is `null`. */
export function makeJsVenue(spec) {
  if (spec.kind === "v2") {
    const fee = BigInt(spec.feePpm ?? 3000n);
    const rIn = BigInt(spec.reserveIn);
    const rOut = BigInt(spec.reserveOut);
    return (amount) => {
      if (amount === 0n) return 0n;
      const net = amount * (PPM - fee);
      const out = (net * rOut) / (rIn * PPM + net);
      return out <= U128_MAX ? out : null;
    };
  }
  if (spec.kind === "v4" || spec.kind === "v3") {
    return makeUniV4MultiTickQuote(spec);
  }
  if (spec.kind === "curve") {
    const xp = spec.xp ?? balancesToXp(spec.balances, { rates: spec.rates });
    const amp = spec.amp ?? BigInt(spec.A) * 100n;
    const fee = spec.fee1e10 ?? (spec.feePpm !== undefined ? BigInt(spec.feePpm) * 10_000n : 0n);
    const offpeg = spec.offpegFeeMultiplier ?? 0n;
    const opts = spec.rates ? { rates: spec.rates } : {};
    return (amount) => {
      try {
        const out = getDy(spec.i, spec.j, amount, xp, amp, fee, offpeg, opts);
        return out <= U128_MAX ? out : null;
      } catch {
        return null;
      }
    };
  }
  throw new RangeError("unknown venue kind");
}

/**
 * Twin of `v4_first_active_sqrt`: the sqrt price where input first trades, walking like runUniV4MultiTick (ticks at the
 * current price are crossed first; zero-liquidity stretches jump to the next tick). `null` when nothing can trade.
 */
function v4FirstActiveSqrt(spec) {
  const q = makeUniV4MultiTickQuote(spec);
  const limit = q.sqrtPriceLimitX96;
  const ticks = q.ticks;
  const zeroForOne = spec.zeroForOne;
  let s = BigInt(spec.sqrtPriceX96);
  let liq = BigInt(spec.liquidity);
  if (zeroForOne ? limit >= s : limit <= s) return null;
  for (let i = 0; ; i++) {
    if (s === limit) return null;
    const tick = i < ticks.length && (zeroForOne ? ticks[i][0] >= limit : ticks[i][0] <= limit) ? ticks[i] : null;
    const target = tick === null ? limit : tick[0];
    if (target !== s && liq > 0n) return s;
    if (tick === null) return null;
    s = target;
    liq = zeroForOne ? liq - tick[1] : liq + tick[1];
    if (liq < 0n || liq > U128_MAX) return null;
  }
}

/** Canonical hop pool id (poolId, else address; trimmed, lowercased); null when absent or empty. */
function hopPoolId(spec) {
  const raw = spec.poolId ?? spec.address;
  if (raw === undefined || raw === null) return null;
  const id = String(raw).trim().toLowerCase();
  return id === "" ? null : id;
}

/** Exact marginal output/input rational at zero size (twin of `Venue::marginal_rate`). */
function jsMarginalRate(spec) {
  if (spec.kind === "v2") {
    const fee = BigInt(spec.feePpm ?? 3000n);
    return [BigInt(spec.reserveOut) * (PPM - fee), BigInt(spec.reserveIn) * PPM];
  }
  if (spec.kind === "v4" || spec.kind === "v3") {
    const s = v4FirstActiveSqrt(spec);
    if (s === null) return [0n, 1n];
    const fee = BigInt(spec.feePpm) + BigInt(spec.hookFeePpm ?? 0n);
    const s2 = s ** 2n;
    return spec.zeroForOne ? [s2 * (PPM - fee), Q192 * PPM] : [Q192 * (PPM - fee), s2 * PPM];
  }
  const xp = spec.xp ?? balancesToXp(spec.balances, { rates: spec.rates });
  const amp = spec.amp ?? BigInt(spec.A) * 100n;
  const fee = spec.fee1e10 ?? (spec.feePpm !== undefined ? BigInt(spec.feePpm) * 10_000n : 0n);
  const D = computeD(xp, amp);
  const n = BigInt(xp.length);
  let g = amp * n ** (n + 1n);
  for (const x of xp) g *= x;
  const h = 100n * D ** (n + 1n);
  const { i, j } = spec;
  const offpeg = spec.offpegFeeMultiplier ?? 0n;
  // Off-peg rebalancing (xp[i] < xp[j]) lowers the dynamic fee as dx grows: use its floor, the base fee.
  const f = xp[i] < xp[j] && offpeg > FEE_DEN ? fee : dynamicFee(xp[i], xp[j], fee, offpeg);
  const keep = FEE_DEN > f ? FEE_DEN - f : 0n;
  const ri = spec.rates ? spec.rates[i] : 1n;
  const rj = spec.rates ? spec.rates[j] : 1n;
  return [xp[j] * (g * xp[i] + h) * keep * ri, xp[i] * (g * xp[j] + h) * FEE_DEN * rj];
}

/** JS twin of `multihop_cycle_eval_and_size` built from the bots' exact BigInt code. */
export function jsCycleBatch(input) {
  const prefilter = input.prefilter ?? true;
  const rows = [];
  let best = null;
  input.cycles.forEach((c, ci) => {
    const index = BigInt(ci);
    const ids = c.hops.map(hopPoolId).filter((x) => x !== null);
    if (new Set(ids).size !== ids.length) {
      rows.push({ index, status: "refused" });
      return;
    }
    if (prefilter) {
      let num = 1n;
      let den = 1n;
      try {
        for (const h of c.hops) {
          const [a, b] = jsMarginalRate(h);
          num *= a;
          den *= b;
        }
      } catch {
        rows.push({ index, status: "refused" });
        return;
      }
      if (num <= den) {
        rows.push({ index, status: "prefilter_reject" });
        return;
      }
    }
    const fns = c.hops.map(makeJsVenue);
    const quote = (amount) => {
      let a = amount;
      for (const f of fns) {
        a = f(a);
        if (a === null) return null;
      }
      return a;
    };
    const lenders = (c.lenders ?? input.lenders).map((l, k) => ({ ...l, index: k }));
    let w;
    try {
      w = sizeFlashloan({
        sources: lenders,
        quote,
        maxBorrow: c.maxBorrow,
        lotSize: c.lotSize ?? null,
        gasUnits: c.gasUnits ?? input.gasUnits,
        baseFeePerGasWei: input.baseFeePerGasWei,
        l1DataFeeWei: input.l1DataFeeWei ?? 0n,
        weiNumerator: c.weiNumerator,
        weiDenominator: c.weiDenominator,
        maxPriorityCapWei: input.maxPriorityCapWei ?? U128_MAX,
        maxTxCostWei: input.maxTxCostWei ?? U128_MAX,
        rollingBudgetWei: input.rollingBudgetWei ?? U128_MAX,
        bidShareBps: input.bidShareBps ?? 5000n,
      });
    } catch {
      rows.push({ index, status: "refused" });
      return;
    }
    if (w === null) {
      rows.push({ index, status: "no_profit" });
      return;
    }
    const sized = {
      lenderIndex: BigInt(w.source.index),
      lenderKind: w.source.kind,
      borrowAmount: w.borrowAmount,
      expectedOut: quote(w.borrowAmount),
      lotSize: w.lotSize,
      flashFee: w.flashFee,
      grossProfitWei: w.grossProfitWei,
      gasCostWei: w.gasCostWei,
      netProfitWei: w.netProfitWei,
      priorityBidWei: w.priorityBidWei,
      priorityFeePerGasWei: w.priorityFeePerGasWei,
      optimalityGapRaw: w.optimalityGapRaw,
    };
    rows.push({ index, status: "sized", sized });
    if (best === null || sized.netProfitWei > best.netProfitWei) best = { ...sized, cycleIndex: index };
  });
  return { best, cycles: rows, evaluated: BigInt(input.cycles.length) };
}

/** JS twin of `split_swap_waterfill_quote` (quoteSplitExit over the same venue specs). */
export function jsSplit(input) {
  const res = quoteSplitExit(input.amountIn, input.pools.map(makeJsVenue), {
    gridPoints: Number(input.gridPoints ?? 12n),
    maxSteps: Number(input.maxSteps ?? 28n),
  });
  if (res === null) return { feasible: false };
  return {
    feasible: true,
    totalOut: res.totalOut,
    allocations: res.allocations,
    outputs: res.outputs,
    singleBestOut: res.singleBestOut,
    singleBestIndex: BigInt(res.singleBestIndex),
  };
}

/** JS twin of `curve_stableswap_ng_quote` (getDyDetailed; the native side returns the same 9 fields). */
export function jsCurve(input) {
  const xp = input.xp ?? balancesToXp(input.balances, { rates: input.rates });
  const amp = input.amp ?? BigInt(input.A) * 100n;
  const fee = input.fee1e10 ?? (input.feePpm !== undefined ? BigInt(input.feePpm) * 10_000n : 0n);
  const r = getDyDetailed(input.i, input.j, input.dx, xp, amp, fee, input.offpegFeeMultiplier ?? 0n,
    input.rates ? { rates: input.rates } : {});
  return {
    dy: r.dy, dyBeforeFee: r.dyBeforeFee, feeAmount: r.feeAmount, dynamicFee1e10: r.dynamicFee1e10,
    D: r.D, y: r.y, newXpI: r.newXpI, newXpJ: r.newXpJ, effectivePriceWad: r.effectivePriceWad,
  };
}

// ------------------------------------------------------------------------------------------------ vector generators
function genCurve(rng) {
  const n = 2 + rng.int(3);
  const decimals = Array.from({ length: n }, () => rng.pick([6, 8, 18]));
  const useRates = rng.int(2) === 0;
  const base = 10n ** BigInt(3 + rng.int(9)); // 1e3 .. 1e11 whole tokens
  const xp = Array.from({ length: n }, () => {
    const skew = rng.int(6) === 0 ? rng.big(1n, 50n) : rng.big(80n, 120n);
    return (base * E18 * skew) / 100n + rng.big(0n, E18);
  });
  const i = rng.int(n);
  let j = rng.int(n - 1);
  if (j >= i) j += 1;
  const rates = useRates ? decimals.map((d) => 10n ** BigInt(36 - d)) : undefined;
  const dxScale = rng.pick([0n, 1n, 1000n, base / 1000n + 1n, base, base * 2n, base * 10n]);
  const dxUnits = useRates ? 10n ** BigInt(decimals[i]) : E18;
  const dx = rng.int(9) === 0 ? rng.big(0n, 5n) : dxScale * dxUnits + rng.big(0n, dxUnits);
  const vec = {
    i, j, dx, xp,
    amp: rng.pick([100n, 1_000n, 20_000n, 200_000n, 500_000n, 100_000_000n, rng.big(100n, 100_000_000n)]),
    fee1e10: rng.pick([0n, 1_000_000n, 4_000_000n, 30_000_000n, rng.big(0n, 5_000_000_000n)]),
    offpegFeeMultiplier: rng.pick([0n, 10_000_000_000n, 20_000_000_000n, 50_000_000_000n, rng.big(0n, 10n ** 13n)]),
  };
  if (rates) vec.rates = rates;
  return vec;
}

function genV2(rng, scaleIn, scaleOut, depth) {
  return {
    kind: "v2",
    reserveIn: depth * scaleIn + rng.big(0n, scaleIn),
    reserveOut: (depth * scaleOut * rng.big(9_800n, 10_200n)) / 10_000n + 1n,
    feePpm: rng.pick([0n, 500n, 3_000n, 10_000n]),
  };
}

/** A V4 pool selling token-in for token-out at a raw price near outPerIn (scaled by 1e18), with 0..3 crossed ticks. */
// The shared exact V4 quoter (Rust multichain_amm and its JS twin) caps sqrtPriceX96 at 2^127 - 1.
const MIN_SQRT = 4_295_128_740n;
const MAX_SQRT = (1n << 127n) - 1n;

function genV4(rng, outPerInE18, liquidityScale) {
  const noise = rng.big(9_900n, 10_100n);
  // price = token1/token0 raw; zeroForOne sells token0 -> outPerIn = price; else outPerIn = 1/price
  const sqrtFor = (z) => isqrt(((z ? outPerInE18 : E18 * E18) * noise * Q192) / ((z ? E18 : outPerInE18) * 10_000n));
  let zeroForOne = rng.int(2) === 0;
  let s0 = sqrtFor(zeroForOne);
  if (s0 < MIN_SQRT * 2n || s0 > MAX_SQRT / 2n) {
    zeroForOne = !zeroForOne;
    s0 = sqrtFor(zeroForOne);
  }
  if (s0 < MIN_SQRT) s0 = MIN_SQRT;
  if (s0 > MAX_SQRT) s0 = MAX_SQRT;
  const liquidity = liquidityScale * rng.big(1n, 1_000n);
  const ticks = [];
  let prev = s0;
  let liq = liquidity;
  const nt = rng.int(4);
  for (let t = 0; t < nt; t++) {
    const step = prev / BigInt(200 + rng.int(800));
    const sp = zeroForOne ? prev - step : prev + step;
    if (sp < MIN_SQRT || sp > MAX_SQRT) break;
    const net = rng.int(3) === 0 ? -rng.big(0n, liq) : rng.big(0n, liq / 2n + 1n);
    // zeroForOne crossing subtracts net; otherwise adds: keep liquidity >= 0
    const after = zeroForOne ? liq - net : liq + net;
    if (after < 0n) break;
    ticks.push({ sqrtPriceX96: sp, liquidityNet: net });
    liq = after;
    prev = sp;
  }
  const spec = { kind: "v4", sqrtPriceX96: s0, liquidity, zeroForOne, feePpm: rng.pick([100n, 500n, 3_000n, 10_000n]), ticks };
  if (rng.int(4) === 0) spec.hookFeePpm = rng.pick([0n, 100n, 2_500n]);
  if (rng.int(3) === 0 && ticks.length > 0) {
    const last = ticks[ticks.length - 1].sqrtPriceX96;
    const lim = zeroForOne ? last - last / 1000n : last + last / 1000n;
    if (lim >= MIN_SQRT && lim <= MAX_SQRT) spec.sqrtPriceLimitX96 = lim;
  }
  return spec;
}

function genCurvePool2(rng, depth) {
  const xp = [depth * E18 * rng.big(90n, 110n) / 100n, depth * E18 * rng.big(90n, 110n) / 100n];
  return {
    kind: "curve", i: 0, j: 1, xp,
    rates: [E18, E18],
    amp: rng.pick([20_000n, 200_000n, 1_000n]),
    fee1e10: rng.pick([1_000_000n, 4_000_000n]),
    offpegFeeMultiplier: rng.pick([0n, 20_000_000_000n]),
  };
}

function genSplit(rng) {
  const k = rng.pick([1, 2, 2, 3, 3, 4, 5, 6, 8, 16]);
  const depth = 10n ** BigInt(4 + rng.int(4));
  const pools = [];
  for (let t = 0; t < k; t++) {
    const kind = rng.int(5);
    if (kind <= 1) pools.push(genV2(rng, E18, E18, depth * rng.big(1n, 20n)));
    else if (kind <= 3) pools.push(genV4(rng, E18, depth * E18 / 1000n));
    else pools.push(genCurvePool2(rng, depth * rng.big(1n, 20n)));
  }
  const amountIn = rng.int(8) === 0 ? rng.big(0n, 3n) : depth * E18 * rng.big(1n, 400n) / 100n + rng.big(0n, E18);
  return { amountIn, pools, gridPoints: rng.pick([12n, 12n, 8n, 16n]), maxSteps: 28n };
}

// Token universe for the cycle batches: decimals and an integer USD price.
const TOKENS = [
  { sym: "DAI", d: 18, usd: 1n },
  { sym: "USDC", d: 6, usd: 1n },
  { sym: "USDT", d: 6, usd: 1n },
  { sym: "WBTC", d: 8, usd: 60_000n },
  { sym: "WETH", d: 18, usd: 3_000n },
];
const ETH_USD = 3_000n;

function hopBetween(rng, a, b, depthUsd) {
  const sa = 10n ** BigInt(a.d);
  const sb = 10n ** BigInt(b.d);
  const stable = a.usd === 1n && b.usd === 1n;
  const kind = stable && rng.int(3) === 0 ? "curve" : rng.int(2) === 0 ? "v2" : "v4";
  if (kind === "curve") {
    const ra = 10n ** BigInt(36 - a.d);
    const rb = 10n ** BigInt(36 - b.d);
    const balA = depthUsd * sa * rng.big(95n, 105n) / 100n;
    const balB = depthUsd * sb * rng.big(95n, 105n) / 100n;
    return {
      kind: "curve", i: 0, j: 1, balances: [balA, balB], rates: [ra, rb],
      A: rng.pick([200n, 1_000n, 2_000n]), fee1e10: rng.pick([1_000_000n, 4_000_000n]),
    };
  }
  if (kind === "v2") {
    return {
      kind: "v2",
      reserveIn: (depthUsd / a.usd) * sa,
      reserveOut: ((depthUsd / b.usd) * sb * rng.big(9_850n, 10_150n)) / 10_000n,
      feePpm: rng.pick([500n, 3_000n]),
    };
  }
  // outPerIn raw (x1e18) = (usd_a / usd_b) * 10^(db - da)
  const outPerInE18 = (a.usd * sb * E18) / (b.usd * sa);
  return genV4(rng, outPerInE18 > 0n ? outPerInE18 : 1n, isqrt(((depthUsd / a.usd) * sa) * ((depthUsd / b.usd) * sb)) / 1000n + 1n);
}

function genCycle(rng) {
  const hops = 2 + rng.int(3);
  const path = [rng.pick(TOKENS)];
  for (let h = 1; h < hops; h++) {
    let t = rng.pick(TOKENS);
    while (t === path[h - 1]) t = rng.pick(TOKENS);
    path.push(t);
  }
  while (path[path.length - 1] === path[0] && hops > 1) path[path.length - 1] = rng.pick(TOKENS.filter((t) => t !== path[0] && t !== path[path.length - 2]));
  const depthUsd = 10n ** BigInt(5 + rng.int(3));
  const specs = [];
  for (let h = 0; h < hops; h++) specs.push(hopBetween(rng, path[h], path[(h + 1) % hops], depthUsd));
  const start = path[0];
  const s = 10n ** BigInt(start.d);
  const cycle = {
    hops: specs,
    maxBorrow: (depthUsd / start.usd) * s / 10n + 1n,
    weiNumerator: start.usd * E18,
    weiDenominator: ETH_USD * s,
    lenders: [
      { kind: "AAVE", capacity: (depthUsd / start.usd) * s, provider: "aave-v3" },
      { kind: "BALANCER", capacity: (depthUsd / start.usd) * s / 20n, provider: "balancer-v2" },
      { kind: "MORPHO", feeBps: rng.pick([0n, 1n]), capacity: (depthUsd / start.usd) * s / 4n, provider: "morpho-blue" },
    ],
  };
  if (rng.int(4) === 0) cycle.gasUnits = BigInt(150_000 * hops);
  return cycle;
}

/** The mainnet mixed-decimal DAI(18) -> USDC(6) -> WBTC(8) -> DAI(18) cycle with a 0.6 % edge on the last leg. */
export function daiUsdcWbtcCycle() {
  return {
    hops: [
      { kind: "curve", i: 0, j: 1, balances: [50_000_000n * E18, 50_000_000n * 10n ** 6n], rates: [E18, 10n ** 30n], A: 2_000n, fee1e10: 1_000_000n },
      { kind: "v2", reserveIn: 30_000_000n * 10n ** 6n, reserveOut: 500n * 10n ** 8n, feePpm: 500n },
      { kind: "v2", reserveIn: 400n * 10n ** 8n, reserveOut: 24_144_000n * E18, feePpm: 500n },
    ],
    maxBorrow: 2_000_000n * E18,
    weiNumerator: E18,
    weiDenominator: ETH_USD * E18,
  };
}

function genBatch(rng, count) {
  return {
    cycles: Array.from({ length: count }, () => genCycle(rng)),
    lenders: [{ kind: "AAVE", capacity: 10n ** 30n }],
    gasUnits: 350_000n,
    baseFeePerGasWei: rng.pick([1_000_000_000n, 5_000_000_000n, 30_000_000_000n]),
    l1DataFeeWei: rng.pick([0n, 10n ** 13n]),
    bidShareBps: rng.pick([5_000n, 9_000n]),
    maxTxCostWei: rng.pick([U128_MAX, 10n ** 17n]),
  };
}

// ------------------------------------------------------------------------------------------------ comparison helpers
function norm(v) {
  if (typeof v === "bigint") return v.toString();
  if (Array.isArray(v)) return v.map(norm);
  if (v !== null && typeof v === "object") {
    const out = {};
    for (const k of Object.keys(v).sort()) if (k !== "reason") out[k] = norm(v[k]);
    return out;
  }
  return v;
}

function both(nativeFn, jsFn, input) {
  let n;
  let j;
  try {
    n = { ok: true, value: norm(nativeFn(input)) };
  } catch (err) {
    n = { ok: false, error: `${err.name}: ${err.message}` };
  }
  try {
    j = { ok: true, value: norm(jsFn(input)) };
  } catch (err) {
    j = { ok: false, error: `${err?.name}: ${err?.message}` };
  }
  return { n, j };
}

function latency(fn, { warmup = 200, samples = 1000 } = {}) {
  for (let i = 0; i < warmup; i++) fn();
  const t = new Array(samples);
  for (let i = 0; i < samples; i++) {
    const a = process.hrtime.bigint();
    fn();
    t[i] = Number(process.hrtime.bigint() - a) / 1000;
  }
  t.sort((x, y) => x - y);
  const at = (q) => Number(t[Math.min(samples - 1, Math.floor(q * samples))].toFixed(2));
  return { p50_us: at(0.5), p95_us: at(0.95), p99_us: at(0.99) };
}

// ------------------------------------------------------------------------------------------------ review regressions
const S0 = 1n << 96n;
const deadV4 = () => ({ kind: "v4", sqrtPriceX96: S0, liquidity: 0n, zeroForOne: true, feePpm: 3000n });
const liveV2 = () => ({ kind: "v2", reserveIn: 10n ** 30n, reserveOut: 10n ** 30n, feePpm: 3000n });
const DAI_CYCLE_LENDERS = [{ kind: "AAVE", capacity: 10n ** 30n }];

function regressionBatch(cycles, extra = {}) {
  return { cycles, lenders: DAI_CYCLE_LENDERS, gasUnits: 450_000n, baseFeePerGasWei: 5_000_000_000n, ...extra };
}

/** One check per review item: native and JS twin must agree, and the native result must be the fixed behaviour. */
export function runReviewRegressions(bridge, fail) {
  const out = { cases: 0, mismatches: 0 };
  const check = (label, nativeFn, jsFn, input, expect) => {
    const r = both(nativeFn, jsFn, input);
    out.cases += 1;
    if (r.n.ok !== r.j.ok || (r.n.ok && JSON.stringify(r.n.value) !== JSON.stringify(r.j.value))) {
      out.mismatches += 1;
      fail(`regression ${label}`, input, r);
    }
    expect(r.n);
  };
  const U = U128_MAX;
  // P0-1: [live_v2, dead_v4] (k = 2) and [dead, live, dead] (k = 3) at amountIn == u128::MAX
  check("P0-1 k=2", bridge.split_swap_waterfill_quote, jsSplit, { amountIn: U, pools: [liveV2(), deadV4()] },
    (n) => assert.deepEqual(n.value.allocations, [U.toString(), "0"]));
  check("P0-1 k=3", bridge.split_swap_waterfill_quote, jsSplit, { amountIn: U, pools: [deadV4(), liveV2(), deadV4()] },
    (n) => assert.deepEqual(n.value.allocations, ["0", U.toString(), "0"]));
  // P1-2: 10^36 V2 reserves (numerator > 256 bits) in a split and in a cycle
  const deep = (fee, extra = 0n) => ({ kind: "v2", reserveIn: 10n ** 36n, reserveOut: 10n ** 36n + extra, feePpm: fee });
  check("P1-2 split", bridge.split_swap_waterfill_quote, jsSplit, { amountIn: 10n ** 36n, pools: [deep(3000n), deep(500n, 7n)] },
    (n) => assert.ok(n.value.feasible && n.value.outputs.every((o) => o !== "0")));
  check("P1-2 cycle", bridge.multihop_cycle_eval_and_size, jsCycleBatch,
    regressionBatch([{ hops: [deep(500n, 10n ** 34n), deep(500n)], maxBorrow: 10n ** 35n, weiNumerator: 1n, weiDenominator: 10n ** 9n }],
      { lenders: [{ kind: "BALANCER", capacity: 10n ** 36n }], gasUnits: 1n, baseFeePerGasWei: 1n }),
    (n) => assert.equal(n.value.cycles[0].status, "sized"));
  // P1-3: V4 hop at liquidity 0 with an activating tick at s0
  const v4Zero = { kind: "v4", sqrtPriceX96: S0, liquidity: 0n, zeroForOne: true, feePpm: 500n,
    ticks: [{ sqrtPriceX96: S0, liquidityNet: -(10n ** 24n) }] };
  check("P1-3", bridge.multihop_cycle_eval_and_size, jsCycleBatch,
    regressionBatch([{ hops: [v4Zero, { kind: "v2", reserveIn: 10n ** 27n, reserveOut: 10n ** 27n + 10n ** 25n, feePpm: 500n }],
      maxBorrow: 1_000n * E18, weiNumerator: 1n, weiDenominator: 1n }], { gasUnits: 1n, baseFeePerGasWei: 1n }),
    (n) => assert.equal(n.value.cycles[0].status, "sized"));
  // P1-4: off-peg rebalancing Curve NG hop (xp[i] < xp[j], 10x multiplier)
  check("P1-4", bridge.multihop_cycle_eval_and_size, jsCycleBatch,
    regressionBatch([{ hops: [
      { kind: "curve", i: 0, j: 1, xp: [2_000_000n * E18, 8_000_000n * E18], amp: 100_000n, fee1e10: 100_000_000n, offpegFeeMultiplier: 100_000_000_000n },
      { kind: "v2", reserveIn: 10n ** 36n, reserveOut: 1_012_023_739_409_917_026_480_598_805_101_370_874n, feePpm: 0n }],
      maxBorrow: 1_000_000n * E18, weiNumerator: 1n, weiDenominator: 1n }],
      { lenders: [{ kind: "BALANCER", capacity: 10n ** 30n }], gasUnits: 1n, baseFeePerGasWei: 1n }),
    (n) => assert.equal(n.value.best.netProfitWei, "821127422275682538460"));
  // P2-5: a V4 venue without feePpm is refused on both sides
  const noFee = { kind: "v4", sqrtPriceX96: S0, liquidity: 10n ** 24n, zeroForOne: true };
  check("P2-5", bridge.split_swap_waterfill_quote, jsSplit, { amountIn: E18, pools: [noFee, liveV2()] },
    (n) => assert.equal(n.ok, false));
  // P2-6: provider null sorts as "null" before an absent provider ("undefined")
  check("P2-6", bridge.multihop_cycle_eval_and_size, jsCycleBatch,
    regressionBatch([{ ...daiUsdcWbtcCycle(), lenders: [
      { kind: "MORPHO", capacity: 300_000n * E18 }, { kind: "MORPHO", capacity: 300_000n * E18, provider: null }] }]),
    (n) => assert.equal(n.value.best.lenderIndex, "1"));
  // P2-7: maxBorrow = 2^120 refused, 2^120 - 1 accepted (identical status on both sides)
  check("P2-7", bridge.multihop_cycle_eval_and_size, (input) => {
    const res = jsCycleBatch({ ...input, cycles: [input.cycles[1]] });
    return { ...res, cycles: [{ index: 0n, status: "refused" }, { ...res.cycles[0], index: 1n }], best: res.best && { ...res.best, cycleIndex: 1n }, evaluated: 2n };
  }, regressionBatch([{ ...daiUsdcWbtcCycle(), maxBorrow: 1n << 120n }, { ...daiUsdcWbtcCycle(), maxBorrow: (1n << 120n) - 1n }]),
    (n) => {
      assert.equal(n.value.cycles[0].status, "refused");
      assert.notEqual(n.value.cycles[1].status, "refused");
    });
  // P2-8: duplicate canonical pool ids within one cycle refuse that cycle only
  const ids = (a, b, c) => {
    const cyc = daiUsdcWbtcCycle();
    cyc.hops = [{ ...cyc.hops[0], poolId: a }, { ...cyc.hops[1], address: b }, { ...cyc.hops[2], poolId: c }];
    return cyc;
  };
  check("P2-8", bridge.multihop_cycle_eval_and_size, jsCycleBatch,
    regressionBatch([ids("0xAbC", "0xdef", " 0xabc "), ids("0xabc", "0xdef", "0x123"), ids("", "0xdef", "")]),
    (n) => assert.deepEqual(n.value.cycles.map((c) => c.status), ["refused", "sized", "sized"]));
  // PR #759 review P1-1a: an off-peg Curve NG cycle whose only profitable sizes sit inside the (2^81, 2^82) octave
  // gap (both seeds lose). The geometric-seed + golden-section search returned no_profit; the 4,096-lot grid nets
  // 7833354622793763 wei; branch-and-bound must size it at or above that, inside the gap.
  const offpegCurve = { kind: "curve", i: 0, j: 1, xp: [2_000_000n * E18, 8_000_000n * E18], amp: 100_000n,
    fee1e10: 100_000_000n, offpegFeeMultiplier: 100_000_000_000n };
  const tightV2 = { kind: "v2", reserveIn: 10n ** 36n, reserveOut: 1_009_798_040_374_237_068_391_070_668_660_172_820n, feePpm: 0n };
  check("#759 P1-1a octave gap", bridge.multihop_cycle_eval_and_size, jsCycleBatch,
    regressionBatch([{ hops: [offpegCurve, tightV2], maxBorrow: 20_000_000n * E18, weiNumerator: 1n, weiDenominator: 3000n }],
      { lenders: [{ kind: "BALANCER", capacity: 20_000_000n * E18 }], gasUnits: 350_000n, baseFeePerGasWei: 10n ** 9n, prefilter: false }),
    (n) => {
      const s = n.value.cycles[0].sized;
      assert.equal(n.value.cycles[0].status, "sized");
      assert.ok(BigInt(s.netProfitWei) >= 7_833_354_622_793_763n, `net ${s.netProfitWei}`);
      assert.ok(BigInt(s.borrowAmount) > 1n << 81n && BigInt(s.borrowAmount) < 1n << 82n, `borrow ${s.borrowAmount}`);
    });
  // P1-4's pool at maxBorrow 10M: the optimum is interior; the 4,096-lot grid nets 11556672307226702384873 wei.
  check("#759 P1-4 interior", bridge.multihop_cycle_eval_and_size, jsCycleBatch,
    regressionBatch([{ hops: [offpegCurve,
      { kind: "v2", reserveIn: 10n ** 36n, reserveOut: 1_012_023_739_409_917_026_480_598_805_101_370_874n, feePpm: 0n }],
    maxBorrow: 10_000_000n * E18, weiNumerator: 1n, weiDenominator: 1n }],
    { lenders: [{ kind: "BALANCER", capacity: 10n ** 30n }], gasUnits: 1n, baseFeePerGasWei: 1n }),
    (n) => assert.ok(BigInt(n.value.best.netProfitWei) >= 11_556_672_307_226_702_384_873n, `net ${n.value.best.netProfitWei}`));
  return out;
}

// ------------------------------------------------------------------------------------------------ PR #759 sizer cases
const E6 = 10n ** 6n;
const usd = (n) => n * E6; // USDC, 6 decimals: the borrowed and repaid token
/** UniV4 USDC -> USDT at tick 60 (USDT ~0.6% cheap), the #759 fixture's first leg; `limited` adds 2 ticks + a limit at 52. */
function sizerV4Hop(limited) {
  const hop = { kind: "v4", sqrtPriceX96: tickToSqrtPriceX96(60n), liquidity: 89n * 10n ** 12n, feePpm: 100n, zeroForOne: true };
  if (!limited) return hop;
  return {
    ...hop,
    ticks: [
      { sqrtPriceX96: tickToSqrtPriceX96(58n), liquidityNet: -10n * 10n ** 12n },
      { sqrtPriceX96: tickToSqrtPriceX96(55n), liquidityNet: -5n * 10n ** 12n },
    ],
    sqrtPriceLimitX96: tickToSqrtPriceX96(52n) + 1n,
  };
}
/** Deep 1:1 USDT -> USDC exit (stands in for the #759 Fluid T1 leg, which has no native venue twin). */
const sizerExitHop = () => ({ kind: "v2", reserveIn: usd(5_000_000_000n), reserveOut: usd(5_000_000_000n), feePpm: 100n });
/** The audit's CPMM pair: USDC -> ETH 40M/13k, ETH -> USDC 13k/41M, both 5 bp. */
const sizerCpmmHops = () => [
  { kind: "v2", reserveIn: 40_000_000n * E6, reserveOut: 13_000n * E18, feePpm: 500n },
  { kind: "v2", reserveIn: 13_000n * E18, reserveOut: 41_000_000n * E6, feePpm: 500n },
];
const SIZER_CAPS = [usd(1_000_000n), usd(10_000_000n), usd(100_000_000n), usd(1_000_000_000n), usd(2_000_000_000n), usd(2_550_000_000n)];

/**
 * The PR #759 search (geometric brackets, golden-section to <= 8 lots, quote-failure capping) at capacities
 * $1M..$2.55B, native vs JS twin, plus the expected outcomes: every cycle sizes, never above its capacity, and the
 * tick-limited route stays at or below its last quotable size.
 */
export function runSizerExactOptimumCases(bridge, fail) {
  const out = { cases: 0, cycles: 0, mismatches: 0 };
  const morpho = (capacity) => [{ kind: "MORPHO", provider: "0x01", capacity }];
  const base = { maxBorrow: 10n ** 30n, weiNumerator: 10n ** 12n / 3000n, weiDenominator: 1n };
  const cycles = [];
  for (const cap of SIZER_CAPS) {
    cycles.push({ ...base, hops: [sizerV4Hop(false), sizerExitHop()], lenders: morpho(cap) });
    cycles.push({ ...base, hops: [sizerV4Hop(true), sizerExitHop()], lenders: morpho(cap) });
    cycles.push({ ...base, hops: sizerCpmmHops(), lenders: morpho(cap) });
  }
  // a capacity below the optimum, an explicit $1,000 lot at $2B, and Aave 5 bp vs capped 0 bp sources
  cycles.push({ ...base, hops: [sizerV4Hop(false), sizerExitHop()], lenders: morpho(usd(100_000n)) });
  cycles.push({ ...base, hops: [sizerV4Hop(false), sizerExitHop()], lotSize: usd(1_000n), lenders: morpho(usd(2_000_000_000n)) });
  cycles.push({ ...base, hops: [sizerV4Hop(false), sizerExitHop()], lenders: [
    { kind: "AAVE", provider: "0x03", capacity: usd(2_000_000_000n) },
    { kind: "BALANCER", provider: "0x02", capacity: usd(120_000n) },
    { kind: "UNIV4", provider: "0x04", capacity: usd(50_000n) },
  ] });
  const input = { cycles, lenders: morpho(usd(1_000_000n)), gasUnits: 400_000n, baseFeePerGasWei: 10n ** 9n, prefilter: false };
  const r = both(bridge.multihop_cycle_eval_and_size, jsCycleBatch, input);
  out.cases += 1;
  out.cycles += cycles.length;
  if (r.n.ok !== r.j.ok || (r.n.ok && JSON.stringify(r.n.value) !== JSON.stringify(r.j.value))) {
    out.mismatches += 1;
    fail("sizer #759 cases", input, r);
  }
  assert.ok(r.n.ok, "sizer #759 batch must evaluate");
  // frontier of the tick-limited route: the largest quotable borrow
  const v4 = makeJsVenue(sizerV4Hop(true));
  let lo = 1n;
  let hi = usd(2_000_000_000n);
  while (lo + 1n < hi) {
    const mid = (lo + hi) / 2n;
    if (v4(mid) === null) hi = mid; else lo = mid;
  }
  r.n.value.cycles.forEach((row, k) => {
    assert.equal(row.status, "sized", `sizer #759 cycle ${k} must size`);
    const borrow = BigInt(row.sized.borrowAmount);
    const caps = cycles[k].lenders.map((l) => l.capacity);
    assert.ok(caps.some((c) => borrow <= c), `sizer #759 cycle ${k} borrow above capacity`);
    if (k < SIZER_CAPS.length * 3 && k % 3 === 1) {
      assert.ok(borrow <= lo && borrow >= lo - 1_000n, `sizer #759 limited cycle ${k}: ${borrow} vs frontier ${lo}`);
    }
  });
  return out;
}

// ------------------------------------------------------------------------------------------------ PR #760 round 4
/**
 * A non-concave cycle: an off-peg Curve StableSwap-NG leg (its dynamic fee bends the curve) and a back leg priced
 * to break even near a random mid-scale size, so profitable pockets sit between the geometric seeds. Lenders mix a
 * deep zero-fee MORPHO with a small BALANCER (and sometimes AAVE 5 bp, a lot size), so the relative gap order, the
 * dropped stale gaps, the stall push-back and the re-split after an in-loop refine all run on both sides.
 */
function genRelativeOrderCycle(rng) {
  const depth = 10n ** BigInt(6 + rng.int(3)); // $1M..$100M per side
  const share = rng.big(15n, 45n);
  const xp = [(depth * share * E18) / 100n, (depth * (100n - share) * E18) / 100n];
  const curve = { kind: "curve", i: 0, j: 1, xp, amp: rng.pick([2_000n, 20_000n, 100_000n, rng.big(1_000n, 200_000n)]),
    fee1e10: rng.pick([1_000_000n, 4_000_000n, 100_000_000n]), offpegFeeMultiplier: rng.pick([20_000_000_000n, 100_000_000_000n]) };
  const x0 = (depth * E18 * rng.big(1n, 200n)) / 1_000n;
  const dy = getDy(0, 1, x0, xp, curve.amp, curve.fee1e10, curve.offpegFeeMultiplier);
  const premium = rng.big(9_990n, 10_030n);
  const back = rng.int(3) === 0
    ? genV4(rng, (x0 * premium * E18) / (dy * 10_000n), depth * E18 / 50n)
    : { kind: "v2", reserveIn: 10n ** 36n, reserveOut: (10n ** 36n * x0 * premium) / (dy * 10_000n), feePpm: rng.pick([0n, 100n]) };
  const cap = depth * E18 * rng.pick([50n, 2_000n]);
  const lenders = [
    { kind: "MORPHO", provider: "morpho-blue", capacity: cap },
    { kind: "BALANCER", provider: "balancer-v2", capacity: (x0 * rng.big(5n, 30n)) / 10n },
  ];
  if (rng.int(3) === 0) lenders.push({ kind: "AAVE", provider: "aave-v3", capacity: cap });
  const cycle = { hops: [curve, back], maxBorrow: cap, weiNumerator: 1n, weiDenominator: 3_000n, lenders };
  if (rng.int(5) === 0) cycle.lotSize = E18 * rng.pick([1n, 1_000n]);
  return cycle;
}

/** Tiny integer reserves: the rounded quote is a staircase, so in-loop gains make queued gaps stale (dropped unsplit). */
function genStaircaseCycle(rng) {
  const r = () => rng.big(200n, 5_000n);
  const hop = () => ({ kind: "v2", reserveIn: r(), reserveOut: r(), feePpm: rng.pick([0n, 3_000n]) });
  const cap = rng.big(500n, 4_000n);
  return { hops: [hop(), hop()], maxBorrow: cap, weiNumerator: 1n, weiDenominator: 1n,
    lenders: [{ kind: "MORPHO", provider: "morpho-blue", capacity: cap }, { kind: "BALANCER", provider: "balancer-v2", capacity: rng.big(1n, cap) }] };
}

/** Round 4 (bound^2 / amountAt(l) gap order, w67max_kernels/4): native vs JS twin on non-concave and staircase cycles. */
export function runSizerRelativeOrderCases(bridge, fail, { cycles: count = 160, seed = 0x7600_0004 } = {}) {
  const rng = makeRng(seed);
  const out = { cases: 0, cycles: 0, sized: 0, mismatches: 0 };
  for (let b = 0; b < 3; b++) {
    const staircase = b === 2;
    const cycles = Array.from({ length: count / 2 }, () => (staircase ? genStaircaseCycle(rng) : genRelativeOrderCycle(rng)));
    const input = staircase
      ? { cycles, lenders: [{ kind: "BALANCER", capacity: 1n }], gasUnits: 1n, baseFeePerGasWei: 1n, prefilter: false }
      : { cycles, lenders: [{ kind: "BALANCER", capacity: E18 }], gasUnits: 350_000n,
        baseFeePerGasWei: rng.pick([10n ** 9n, 5n * 10n ** 9n]), prefilter: false };
    const r = both(bridge.multihop_cycle_eval_and_size, jsCycleBatch, input);
    out.cases += 1;
    out.cycles += cycles.length;
    if (r.n.ok !== r.j.ok || (r.n.ok && JSON.stringify(r.n.value) !== JSON.stringify(r.j.value))) {
      out.mismatches += 1;
      fail("sizer #760 round 4 relative order", input, r);
    }
    assert.ok(r.n.ok, "sizer #760 round 4 batch must evaluate");
    r.n.value.cycles.forEach((row, k) => {
      if (row.status !== "sized") return;
      out.sized += 1;
      const borrow = BigInt(row.sized.borrowAmount);
      assert.ok(cycles[k].lenders.some((l) => borrow <= l.capacity), `round 4 cycle ${k} borrow above capacity`);
      assert.ok(BigInt(row.sized.netProfitWei) > 0n, `round 4 cycle ${k} net must be positive`);
    });
  }
  return out;
}

// ------------------------------------------------------------------------------------------------ the sweep
export function runW67MaxParity(bridge, { curveCases = 1_500, splitCases = 300, batches = 4, batchSize = 120, seed = 0x5eed_6805 } = {}) {
  assert.equal(bridge.w67maxLoaded, true, `Expected the w67max kernel group to load (${bridge.w67maxLoadReason})`);
  assert.equal(bridge.w67max_kernels_contract(), bridge.EXPECTED_W67MAX_CONTRACTS.w67max_kernels);
  const rng = makeRng(seed);
  const report = { curve: { cases: 0, values: 0, refusals: 0, mismatches: 0 }, split: { cases: 0, feasible: 0, mismatches: 0, splitWins: 0 }, cycles: { batches: 0, cycles: 0, sized: 0, prefilterRejects: 0, mismatches: 0 } };
  const fail = (what, input, r) => {
    throw new assert.AssertionError({ message: `${what} native vs JS twin mismatch\n input=${JSON.stringify(norm(input))}\n native=${JSON.stringify(r.n)}\n js=${JSON.stringify(r.j)}` });
  };

  // 1. Curve StableSwap-NG
  const curveInputs = [];
  for (let c = 0; c < curveCases; c++) curveInputs.push(genCurve(rng));
  // fixed edge vectors: dxXp === 0 with 6-dec rates, balances+rates mode, refusals (zero balance, i === j, 5 coins)
  curveInputs.push({ i: 0, j: 1, dx: 999_999_999_999n, xp: [10n ** 24n, 10n ** 24n], rates: [1n, E18], amp: 200_000n });
  curveInputs.push({ i: 1, j: 0, dx: 1_000_000n, balances: [10n ** 24n, 10n ** 12n], rates: [E18, 10n ** 30n], A: 2_000n, feePpm: 100n });
  curveInputs.push({ i: 0, j: 1, dx: E18, xp: [0n, 10n ** 24n], amp: 200_000n });
  curveInputs.push({ i: 0, j: 0, dx: E18, xp: [10n ** 24n, 10n ** 24n], amp: 200_000n });
  curveInputs.push({ i: 0, j: 1, dx: E18, xp: [E18, E18, E18, E18, E18], amp: 200_000n });
  curveInputs.push({ i: 0, j: 1, dx: 10n ** 61n, xp: [10n ** 24n, 10n ** 24n], amp: 200_000n });
  for (const input of curveInputs) {
    const r = both(bridge.curve_stableswap_ng_quote, jsCurve, input);
    report.curve.cases += 1;
    if (r.n.ok !== r.j.ok || (r.n.ok && JSON.stringify(r.n.value) !== JSON.stringify(r.j.value))) {
      // The native kernel supports 2..=4 coins; the JS twin also accepts 5..8 (the native side refuses them).
      if (!(input.xp && input.xp.length > 4 && !r.n.ok)) {
        report.curve.mismatches += 1;
        fail("curve_stableswap_ng_quote", input, r);
      }
    }
    if (r.n.ok) report.curve.values += 1;
    else report.curve.refusals += 1;
  }

  // 2. split-swap water-fill (+ the 2 hard invariants on every feasible native result)
  for (let c = 0; c < splitCases; c++) {
    const input = genSplit(rng);
    const r = both(bridge.split_swap_waterfill_quote, jsSplit, input);
    report.split.cases += 1;
    if (r.n.ok !== r.j.ok || (r.n.ok && JSON.stringify(r.n.value) !== JSON.stringify(r.j.value))) {
      report.split.mismatches += 1;
      fail("split_swap_waterfill_quote", input, r);
    }
    if (r.n.ok && r.n.value.feasible) {
      report.split.feasible += 1;
      const v = r.n.value;
      const sum = v.allocations.reduce((a, x) => a + BigInt(x), 0n);
      assert.equal(sum, input.amountIn, "sum(allocations) must equal amountIn");
      if (v.singleBestOut !== null) assert.ok(BigInt(v.totalOut) >= BigInt(v.singleBestOut), "split must dominate the best single pool");
      if (v.allocations.filter((x) => x !== "0").length > 1) report.split.splitWins += 1;
      // dominance against every pool quoted directly at the full amount
      input.pools.forEach((spec) => {
        const direct = makeJsVenue(spec)(input.amountIn);
        if (direct !== null) assert.ok(BigInt(v.totalOut) >= direct, "split must dominate every single pool");
      });
    }
  }

  // 3. multi-hop cycle batches (+ the DAI(18) -> USDC(6) -> WBTC(8) -> DAI(18) mixed-decimal cycle in batch 0)
  for (let b = 0; b < batches; b++) {
    const input = genBatch(rng, batchSize);
    if (b === 0) input.cycles[0] = daiUsdcWbtcCycle();
    if (b === 1) input.prefilter = false;
    const r = both(bridge.multihop_cycle_eval_and_size, jsCycleBatch, input);
    report.cycles.batches += 1;
    report.cycles.cycles += input.cycles.length;
    if (r.n.ok !== r.j.ok || (r.n.ok && JSON.stringify(r.n.value) !== JSON.stringify(r.j.value))) {
      report.cycles.mismatches += 1;
      fail("multihop_cycle_eval_and_size", input, r);
    }
    assert.ok(r.n.ok, "cycle batch must evaluate");
    for (const row of r.n.value.cycles) {
      if (row.status === "sized") report.cycles.sized += 1;
      if (row.status === "prefilter_reject") report.cycles.prefilterRejects += 1;
    }
    if (b === 0) {
      assert.equal(r.n.value.cycles[0].status, "sized", "the DAI->USDC->WBTC->DAI cycle must pass the exact pre-filter and size");
    }
  }

  // 4. PR #724 review regressions: every item checked native vs JS twin, plus the expected native outcome.
  report.regressions = runReviewRegressions(bridge, fail);
  // 4b. PR #759 capacity-independent sizer: capacities $1M..$2.55B, quote failure past the verified ticks.
  report.sizerExactOptimum = runSizerExactOptimumCases(bridge, fail);
  // 4c. PR #760 round 4: relative gap order on non-concave cycles with mixed lender sets.
  report.sizerRelativeOrder = runSizerRelativeOrderCases(bridge, fail);

  // 5. latency (hrtime.bigint) on representative inputs
  const lat = {};
  const curveVec = { i: 0, j: 1, dx: 1_000n * 10n ** 6n, balances: [10n ** 30n, 10n ** 18n], rates: [E18, 10n ** 30n], A: 2_000n, fee1e10: 1_000_000n, offpegFeeMultiplier: 20_000_000_000n };
  lat.curve_stableswap_ng_quote = latency(() => bridge.curve_stableswap_ng_quote(curveVec));
  const r2 = makeRng(7);
  const splitVec = { amountIn: 50_000n * E18, pools: [genV2(r2, E18, E18, 1_000_000n), genV4(r2, E18, 10n ** 21n), genCurvePool2(r2, 1_000_000n)] };
  lat.split_swap_waterfill_quote_3pool = latency(() => bridge.split_swap_waterfill_quote(splitVec), { warmup: 50, samples: 300 });
  const oneCycle = { ...genBatch(makeRng(11), 1), cycles: [daiUsdcWbtcCycle()] };
  lat.multihop_cycle_eval_and_size_1cycle = latency(() => bridge.multihop_cycle_eval_and_size(oneCycle), { warmup: 20, samples: 200 });
  const batch = genBatch(makeRng(13), 100);
  lat.multihop_cycle_eval_and_size_100cycles = latency(() => bridge.multihop_cycle_eval_and_size(batch), { warmup: 3, samples: 30 });
  const jsBatchUs = latency(() => jsCycleBatch(batch), { warmup: 1, samples: 5 });
  report.latency = lat;
  report.jsTwinLatency = { multihop_cycle_eval_and_size_100cycles: jsBatchUs };
  report.mismatches = report.curve.mismatches + report.split.mismatches + report.cycles.mismatches + report.regressions.mismatches
    + report.sizerExactOptimum.mismatches + report.sizerRelativeOrder.mismatches;
  return report;
}

const isMain = process.argv[1] && pathToFileURL(path.resolve(process.argv[1])).href === import.meta.url;
if (isMain) {
  const { default: bridge } = await import("./index.mjs");
  const report = runW67MaxParity(bridge);
  if (process.argv.includes("--json")) console.log(JSON.stringify(report, null, 2));
  else console.log(report);
}
void fileURLToPath;
