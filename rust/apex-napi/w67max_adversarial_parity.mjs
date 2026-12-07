/**
 * Wave 69: seeded ADVERSARIAL native-vs-JS-twin parity sweep for the 3 Wave 67-Max JSON-ABI kernels (w67max_kernels/4).
 *
 * `w67max_parity.mjs` sweeps realistic pools. This sweep draws the edges of the accepted input range instead:
 *   - Curve StableSwap-NG: dust (1..1000), 10^40..10^60 and extreme-imbalance balances (D far above 2^128, so the wider
 *     arithmetic tiers run), every bound of amp / fee / off-peg multiplier / dx / rates, and values just outside
 *     each bound (refusal parity);
 *   - split water-fill: 1..16 venues with reserves from 1 to u128::MAX, V4 pools at the sqrt-price and liquidity
 *     bounds, amountIn from 0 to u128::MAX;
 *   - cycle batches: the same venues, borrow caps up to 2^120 - 1, u128::MAX capacities, 16 lenders, lot sizes, plus
 *     2-hop cycles with a built-in edge at dust and near-u128 scale, so the sizer sizes at those scales too.
 *
 * Every comparison is exact. Two native limits are the only tolerated differences; each is counted and checked:
 *   - a Curve pool with more than 4 coins (the native kernel takes 2..=4, the JS twin 2..8);
 *   - a cycle the native sizer refuses with "overflow: sizer value exceeds i128" while the JS twin's own result holds
 *     a value above i128::MAX (the native profit range; BigInt has none). `best` is then compared with the JS best
 *     over the remaining cycles.
 * The generators stay inside what both sides parse alike (V4 total fee below 100 %, tick liquidityNet within i128,
 * maxBorrow below 2^120): on those the native kernel refuses the whole call when it parses it, the lazy harness twin
 * only when it builds that venue.
 *
 * Used by `test_napi_parity.mjs`; also runnable alone: node rust/apex-napi/w67max_adversarial_parity.mjs [--json]
 */

import assert from "node:assert/strict";
import path from "node:path";
import { pathToFileURL } from "node:url";

import { jsCurve, jsCycleBatch, jsSplit } from "./w67max_parity.mjs";

export const ADVERSARIAL_SEED = 0x6900_ad01;
const U128_MAX = (1n << 128n) - 1n;
const I128_MAX = (1n << 127n) - 1n;
const E18 = 10n ** 18n;
const SANE = 10n ** 60n; // W67_MAX_SANE_POW10
const MAX_BORROW = (1n << 120n) - 1n; // W67_MAX_BORROW_BITS
const MIN_SQRT = 4_295_128_739n;
const MAX_SQRT = (1n << 127n) - 1n;
const I128_REASON = "overflow: sizer value exceeds i128";

function makeRng(seed) {
  let a = seed >>> 0;
  const next = () => {
    a = (a + 0x6d2b79f5) >>> 0;
    let t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return (t ^ (t >>> 14)) >>> 0;
  };
  const int = (n) => next() % n;
  const bits = (b) => {
    let r = 0n;
    for (let i = 0; i < Math.ceil(b / 32); i++) r = (r << 32n) | BigInt(next());
    return r & ((1n << BigInt(b)) - 1n);
  };
  const big = (lo, hi) => lo + (bits(hi.toString(2).length + 32) % (hi - lo + 1n));
  return { int, bits, big, pick: (arr) => arr[int(arr.length)] };
}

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

function run(fn, input) {
  try {
    const raw = fn(input);
    return { ok: true, raw, value: norm(raw) };
  } catch (err) {
    return { ok: false, error: `${err?.name}: ${err?.message}` };
  }
}

const same = (n, j) => n.ok === j.ok && (!n.ok || JSON.stringify(n.value) === JSON.stringify(j.value));

function fail(what, input, n, j) {
  throw new assert.AssertionError({ message: `${what} adversarial native vs JS twin mismatch\n input=${JSON.stringify(norm(input))}\n native=${JSON.stringify(n.ok ? n.value : n)}\n js=${JSON.stringify(j.ok ? j.value : j)}` });
}

// ------------------------------------------------------------------------------------------------ generators
/** A boundary-heavy unsigned value in [0, cap]. */
function edge(rng, cap) {
  const fam = rng.int(5);
  let v;
  if (fam === 0) v = BigInt(rng.int(4));
  else if (fam === 1) v = (1n << BigInt(rng.pick([32, 53, 63, 64, 96, 112, 120, 127, 128, 160, 192, 199]))) + BigInt(rng.int(3) - 1);
  else if (fam === 2) v = 10n ** BigInt(rng.int(61)) + BigInt(rng.int(3) - 1);
  else if (fam === 3) v = cap - BigInt(rng.int(3));
  else v = rng.bits(1 + rng.int(200));
  return v > cap ? cap - BigInt(rng.int(2)) : v;
}

/** In-range Curve pool at the edges: dust, 10^40..10^60, extreme imbalance, all balances at the 10^60 cap. */
function genValidCurve(rng) {
  const n = rng.pick([2, 2, 3, 4, 4]);
  const mode = rng.int(6);
  const xp = Array.from({ length: n }, (_, k) => {
    if (mode === 0) return 10n ** BigInt(40 + rng.int(21)) - BigInt(rng.int(2));
    if (mode === 1) return BigInt(1 + rng.int(1000));
    if (mode === 2) return k % 2 === 0 ? BigInt(1 + rng.int(10)) : 10n ** BigInt(30 + rng.int(31));
    if (mode === 3) return SANE - BigInt(rng.int(3));
    if (mode === 4) return rng.big(1n, 10n ** BigInt(1 + rng.int(60)));
    return (10n ** BigInt(20 + rng.int(41)) * rng.big(50n, 150n)) / 100n;
  });
  const i = rng.int(n);
  const j = (i + 1 + rng.int(n - 1)) % n;
  const vec = {
    i, j, xp,
    dx: rng.pick([0n, 1n, 2n, xp[i], xp[i] / 2n + 1n, xp[i] / 1000n + 1n, xp[j], rng.big(0n, xp[i]), rng.big(0n, xp[i] * 4n)]),
    amp: rng.pick([100n, 101n, 20_000n, 99_999_999n, 100_000_000n, rng.big(100n, 100_000_000n)]),
    fee1e10: rng.pick([0n, 1n, 1_000_000n, 4_999_999_999n, 5_000_000_000n, rng.big(0n, 5_000_000_000n)]),
    offpegFeeMultiplier: rng.pick([0n, 1n, 10_000_000_000n, 10_000_000_001n, 20_000_000_000n, 10n ** 13n, rng.big(0n, 10n ** 13n)]),
  };
  if (rng.int(3) === 0) vec.rates = Array.from({ length: n }, () => rng.pick([1n, E18, 10n ** 30n, 10n ** 36n]));
  return vec;
}

/** Any Curve input, in or out of range: 1 and 5 coins, zero / over-cap balances, bad indices, every bound +- 1. */
function genAnyCurve(rng) {
  const n = rng.pick([2, 2, 2, 3, 3, 4, 4, 4, 1, 5]);
  const xp = Array.from({ length: n }, () => rng.pick([edge(rng, SANE + 1n), BigInt(1 + rng.int(1000)), 10n ** BigInt(30 + rng.int(31))]));
  const i = rng.int(12) === 0 ? rng.pick([n, n + 1, 0]) : rng.int(n);
  let j = rng.int(12) === 0 ? i : rng.int(n);
  if (j === i && rng.int(8) !== 0) j = (i + 1) % Math.max(n, 2);
  const at = xp[Math.min(i, n - 1)];
  const vec = { i, j, dx: rng.pick([0n, 1n, at, at * 2n, SANE - 1n, SANE, SANE + 1n, U128_MAX, rng.bits(1 + rng.int(200)), edge(rng, SANE + 1n)]) };
  const useBalances = rng.int(3) === 0;
  if (useBalances || rng.int(2) === 0) {
    vec.rates = Array.from({ length: rng.int(15) === 0 ? n + 1 : n }, () => rng.pick([1n, E18, 10n ** 30n, 10n ** 36n, E18 - 1n, SANE, rng.int(40) === 0 ? 0n : E18]));
  }
  if (useBalances) vec.balances = xp;
  else vec.xp = xp;
  if (rng.int(5) === 0) vec.A = rng.pick([0n, 1n, 2n, 1_000_000n, 1_000_001n, rng.big(1n, 1_000_000n)]);
  else vec.amp = rng.pick([0n, 1n, 99n, 100n, 101n, 99_999_999n, 100_000_000n, 100_000_001n, U128_MAX, rng.big(100n, 100_000_000n)]);
  if (rng.int(5) === 0) vec.feePpm = rng.pick([0n, 1n, 499_999n, 500_000n, 500_001n]);
  else if (rng.int(6) !== 0) vec.fee1e10 = rng.pick([0n, 1n, 4_999_999_999n, 5_000_000_000n, 5_000_000_001n, 10_000_000_000n]);
  if (rng.int(4) !== 0) vec.offpegFeeMultiplier = rng.pick([0n, 1n, 9_999_999_999n, 10_000_000_001n, 10n ** 13n - 1n, 10n ** 13n, 10n ** 13n + 1n]);
  return vec;
}

function genV2(rng) {
  const m = rng.int(5);
  const r = () => {
    if (m === 0) return BigInt(1 + rng.int(10));
    if (m === 1) return U128_MAX - BigInt(rng.int(3));
    if (m === 2) return 10n ** BigInt(30 + rng.int(9));
    if (m === 3) return edge(rng, U128_MAX) || 1n;
    return rng.big(1n, 10n ** BigInt(1 + rng.int(38)));
  };
  return { kind: "v2", reserveIn: r(), reserveOut: r(), feePpm: rng.pick([0n, 1n, 500n, 3_000n, 999_999n]) };
}

function genV4(rng) {
  const zeroForOne = rng.int(2) === 0;
  const s0 = rng.pick([MIN_SQRT, MIN_SQRT + 1n, MAX_SQRT, MAX_SQRT - 1n, 1n << 96n, (1n << 96n) + 1n, rng.big(MIN_SQRT, MAX_SQRT), rng.big(1n << 80n, 1n << 112n)]);
  const liquidity = rng.pick([0n, 1n, 2n, U128_MAX, U128_MAX - 1n, E18, rng.bits(1 + rng.int(128))]);
  const ticks = [];
  let prev = s0;
  let liq = liquidity;
  for (let t = rng.int(5); t > 0; t--) {
    const step = rng.pick([1n, 2n, prev / 1000n + 1n, prev / 3n + 1n]);
    const sp = zeroForOne ? prev - step : prev + step;
    if (sp < MIN_SQRT || sp > MAX_SQRT) break;
    let mag = rng.pick([0n, 1n, liq, liq / 2n, rng.bits(1 + rng.int(127))]);
    if (mag > I128_MAX) mag = I128_MAX;
    const net = rng.int(2) === 0 ? -mag : mag;
    ticks.push({ sqrtPriceX96: sp, liquidityNet: net });
    liq = zeroForOne ? liq - net : liq + net;
    if (liq < 0n) liq = 0n;
    prev = sp;
  }
  const spec = { kind: rng.pick(["v4", "v3"]), sqrtPriceX96: s0, liquidity, zeroForOne, feePpm: rng.pick([0n, 1n, 100n, 3_000n, 999_999n]), ticks };
  if (rng.int(4) === 0 && spec.feePpm < 900_000n) spec.hookFeePpm = rng.pick([0n, 1n, 2_500n]);
  if (rng.int(3) === 0) spec.sqrtPriceLimitX96 = rng.pick([MIN_SQRT, MIN_SQRT + 1n, MAX_SQRT, prev, s0, rng.big(MIN_SQRT, MAX_SQRT)]);
  return spec;
}

function genCurveVenue(rng) {
  const m = rng.int(4);
  const x = () => (m === 0 ? BigInt(1 + rng.int(1000)) : m === 1 ? 10n ** BigInt(36 + rng.int(25)) : m === 2 ? rng.big(1n, 10n ** 30n) : SANE - BigInt(rng.int(2)));
  const n = rng.pick([2, 2, 3, 4]);
  const i = rng.int(n);
  const spec = {
    kind: "curve", i, j: (i + 1 + rng.int(n - 1)) % n, xp: Array.from({ length: n }, x),
    amp: rng.pick([100n, 101n, 20_000n, 100_000_000n]), fee1e10: rng.pick([0n, 1_000_000n, 5_000_000_000n]),
    offpegFeeMultiplier: rng.pick([0n, 20_000_000_000n, 10n ** 13n]),
  };
  if (rng.int(3) === 0) spec.rates = Array.from({ length: n }, () => rng.pick([1n, E18, 10n ** 30n]));
  return spec;
}

function genVenue(rng) {
  const k = rng.int(6);
  return k <= 2 ? genV2(rng) : k <= 4 ? genV4(rng) : genCurveVenue(rng);
}

/** A 2-hop cycle with a built-in edge at an extreme scale: dust reserves, 10^30+, near u128::MAX. */
function genEdgeCycle(rng) {
  const scale = () => rng.pick([BigInt(50 + rng.int(5000)), 10n ** BigInt(6 + rng.int(12)), 10n ** BigInt(30 + rng.int(8)), U128_MAX / BigInt(1 + rng.int(1000)), U128_MAX]);
  const a = scale();
  const mid = scale();
  let outBack = (a * BigInt(10_001 + rng.int(400))) / 10_000n;
  if (outBack > U128_MAX) outBack = U128_MAX;
  const fee = () => rng.pick([0n, 100n, 500n, 3_000n]);
  const curveBack = rng.int(4) === 0 && a >= 1000n && mid >= 1000n && a <= SANE / 2n && mid <= SANE / 2n;
  const back = curveBack
    ? { kind: "curve", i: 0, j: 1, xp: [mid, outBack], amp: rng.pick([100n, 20_000n, 100_000_000n]), fee1e10: rng.pick([0n, 1_000_000n]), offpegFeeMultiplier: rng.pick([0n, 20_000_000_000n]) }
    : { kind: "v2", reserveIn: mid, reserveOut: outBack, feePpm: fee() };
  const cap = rng.pick([a, a / 2n + 1n, a / 100n + 1n, a * 4n, 1n, 2n]);
  const maxBorrow = cap > MAX_BORROW ? MAX_BORROW - BigInt(rng.int(2)) : cap;
  const cycle = {
    hops: [{ kind: "v2", reserveIn: a, reserveOut: mid, feePpm: fee() }, back], maxBorrow,
    weiNumerator: rng.pick([1n, 1n, E18, 10n ** 12n]), weiDenominator: rng.pick([1n, 1n, 3_000n, E18]),
    lenders: [
      { kind: "MORPHO", provider: "morpho-blue", capacity: rng.pick([maxBorrow, U128_MAX, maxBorrow / 3n + 1n]) },
      { kind: "BALANCER", provider: "balancer-v2", capacity: rng.pick([1n, maxBorrow / 7n + 1n, U128_MAX]) },
      { kind: "AAVE", provider: "aave-v3", capacity: rng.pick([maxBorrow, U128_MAX]) },
    ].slice(0, 1 + rng.int(3)),
  };
  if (rng.int(5) === 0) cycle.lotSize = rng.pick([1n, 2n, 7n, maxBorrow / 1000n + 1n, maxBorrow]);
  return cycle;
}

function genCycle(rng) {
  if (rng.int(2) === 0) return genEdgeCycle(rng);
  const cap = rng.pick([1n, 2n, 1000n, E18, 10n ** 30n, MAX_BORROW, rng.bits(1 + rng.int(120)) + 1n]);
  const cycle = {
    hops: Array.from({ length: rng.pick([2, 2, 2, 3, 4]) }, () => genVenue(rng)),
    maxBorrow: rng.pick([cap, cap, 1n, MAX_BORROW, MAX_BORROW - 1n, rng.bits(1 + rng.int(119)) + 1n]),
    weiNumerator: rng.pick([1n, 1n, E18, U128_MAX, rng.bits(1 + rng.int(100)) + 1n]),
    weiDenominator: rng.pick([1n, 1n, 3_000n, E18, U128_MAX, rng.bits(1 + rng.int(100)) + 1n]),
  };
  if (rng.int(3) !== 0) {
    cycle.lenders = Array.from({ length: rng.pick([1, 2, 3, 16]) }, (_, k) => ({
      kind: rng.pick(["AAVE", "BALANCER", "MORPHO", "UNIV4"]),
      capacity: rng.pick([cap, 1n, U128_MAX, cap / 2n + 1n, rng.bits(1 + rng.int(128)) + 1n]),
      ...(rng.int(2) === 0 ? { provider: `p${k % 3}` } : {}),
      ...(rng.int(3) === 0 ? { feeBps: rng.pick([0n, 1n, 5n, 9n, 10_000n]) } : {}),
    }));
  }
  if (rng.int(4) === 0) cycle.lotSize = rng.pick([1n, 2n, 1000n, cap, cap + 1n, E18]);
  if (rng.int(5) === 0) cycle.gasUnits = rng.pick([1n, 21_000n, 30_000_000n]);
  return cycle;
}

function genBatch(rng, size) {
  const input = {
    cycles: Array.from({ length: size }, () => genCycle(rng)),
    lenders: [{ kind: "BALANCER", capacity: rng.pick([1n, 10n ** 30n, U128_MAX]) }],
    gasUnits: rng.pick([1n, 350_000n, 30_000_000n]),
    baseFeePerGasWei: rng.pick([1n, 10n ** 9n, 10n ** 12n]),
    l1DataFeeWei: rng.pick([0n, 1n, 10n ** 16n]),
    bidShareBps: rng.pick([0n, 1n, 5_000n, 10_000n]),
    maxTxCostWei: rng.pick([U128_MAX, 10n ** 17n, 1n]),
    prefilter: rng.int(2) === 0,
  };
  if (rng.int(3) === 0) input.maxPriorityCapWei = rng.pick([0n, 1n, 10n ** 9n]);
  if (rng.int(3) === 0) input.rollingBudgetWei = rng.pick([0n, 1n, E18]);
  return input;
}

// ------------------------------------------------------------------------------------------------ cycle comparison
/** True when the JS twin's sized result holds a value the native i128 profit range cannot. */
function exceedsI128(sized) {
  const abs = (v) => (v < 0n ? -v : v);
  const rawProfit = BigInt(sized.expectedOut) - BigInt(sized.borrowAmount) - BigInt(sized.flashFee);
  return [rawProfit, BigInt(sized.grossProfitWei), BigInt(sized.netProfitWei)].some((v) => abs(v) > I128_MAX);
}

/** Row-by-row batch comparison; returns the number of tolerated i128 refusals, or -1 on any other difference. */
function compareBatch(n, j) {
  if (n.ok !== j.ok) return -1;
  if (!n.ok) return 0;
  const nv = n.value;
  const jv = j.value;
  if (nv.evaluated !== jv.evaluated || nv.cycles.length !== jv.cycles.length) return -1;
  let tolerated = 0;
  let best = null;
  for (let k = 0; k < nv.cycles.length; k++) {
    const jr = jv.cycles[k];
    if (JSON.stringify(nv.cycles[k]) !== JSON.stringify(jr)) {
      const i128Refusal = nv.cycles[k].status === "refused" && n.raw.cycles[k].reason === I128_REASON;
      if (!(i128Refusal && jr.status === "sized" && exceedsI128(jr.sized))) return -1;
      tolerated += 1;
      continue;
    }
    if (jr.status === "sized" && (best === null || BigInt(jr.sized.netProfitWei) > BigInt(best.netProfitWei))) {
      best = { ...jr.sized, cycleIndex: jr.index };
    }
  }
  return JSON.stringify(nv.best) === JSON.stringify(best === null ? null : norm(best)) ? tolerated : -1;
}

// ------------------------------------------------------------------------------------------------ the sweep
export function runW67MaxAdversarialParity(bridge, { curveCases = 6_000, splitCases = 1_200, batches = 120, batchSize = 12, seed = ADVERSARIAL_SEED } = {}) {
  assert.equal(bridge.w67maxLoaded, true, `Expected the w67max kernel group to load (${bridge.w67maxLoadReason})`);
  assert.equal(bridge.w67max_kernels_contract(), bridge.EXPECTED_W67MAX_CONTRACTS.w67max_kernels);
  const rng = makeRng(seed);
  const report = {
    seed,
    curve: { cases: 0, values: 0, refusals: 0, wideD: 0, dustD: 0, toleratedOver4Coins: 0, mismatches: 0 },
    split: { cases: 0, feasible: 0, refusals: 0, mismatches: 0 },
    cycles: { batches: 0, cycles: 0, sized: 0, refused: 0, noProfit: 0, prefilterRejects: 0, batchRefusals: 0, toleratedI128: 0, mismatches: 0 },
  };

  for (let c = 0; c < curveCases; c++) {
    const input = rng.int(10) < 7 ? genValidCurve(rng) : genAnyCurve(rng);
    const n = run(bridge.curve_stableswap_ng_quote, input);
    const j = run(jsCurve, input);
    report.curve.cases += 1;
    if (!same(n, j)) {
      if ((input.xp ?? input.balances).length > 4 && !n.ok && j.ok) report.curve.toleratedOver4Coins += 1;
      else {
        report.curve.mismatches += 1;
        fail("curve_stableswap_ng_quote", input, n, j);
      }
    }
    if (n.ok) {
      report.curve.values += 1;
      if (n.raw.D > U128_MAX) report.curve.wideD += 1;
      if (n.raw.D < 10_000n) report.curve.dustD += 1;
    } else report.curve.refusals += 1;
  }

  for (let c = 0; c < splitCases; c++) {
    const input = {
      amountIn: rng.pick([0n, 1n, 2n, 3n, 17n, U128_MAX, U128_MAX - 1n, 1n << 127n, 10n ** 30n, rng.bits(1 + rng.int(128)), rng.bits(1 + rng.int(128))]),
      pools: Array.from({ length: rng.pick([1, 1, 2, 2, 3, 4, 5, 8, 16, 16]) }, () => genVenue(rng)),
    };
    if (rng.int(3) === 0) input.gridPoints = rng.pick([2n, 3n, 8n, 12n, 16n, 32n]);
    if (rng.int(4) === 0) input.maxSteps = rng.pick([1n, 2n, 28n, 40n]);
    const n = run(bridge.split_swap_waterfill_quote, input);
    const j = run(jsSplit, input);
    report.split.cases += 1;
    if (!same(n, j)) {
      report.split.mismatches += 1;
      fail("split_swap_waterfill_quote", input, n, j);
    }
    if (!n.ok) report.split.refusals += 1;
    else if (n.value.feasible) {
      report.split.feasible += 1;
      assert.equal(n.raw.allocations.reduce((a, x) => a + x, 0n), input.amountIn, "sum(allocations) must equal amountIn");
    }
  }

  for (let b = 0; b < batches; b++) {
    const input = genBatch(rng, batchSize);
    const n = run(bridge.multihop_cycle_eval_and_size, input);
    const j = run(jsCycleBatch, input);
    report.cycles.batches += 1;
    report.cycles.cycles += input.cycles.length;
    const tolerated = compareBatch(n, j);
    if (tolerated < 0) {
      report.cycles.mismatches += 1;
      fail("multihop_cycle_eval_and_size", input, n, j);
    }
    report.cycles.toleratedI128 += tolerated;
    if (!n.ok) {
      report.cycles.batchRefusals += 1;
      continue;
    }
    for (const row of n.value.cycles) {
      if (row.status === "sized") report.cycles.sized += 1;
      else if (row.status === "refused") report.cycles.refused += 1;
      else if (row.status === "no_profit") report.cycles.noProfit += 1;
      else report.cycles.prefilterRejects += 1;
    }
  }

  report.mismatches = report.curve.mismatches + report.split.mismatches + report.cycles.mismatches;
  return report;
}

const isMain = process.argv[1] && pathToFileURL(path.resolve(process.argv[1])).href === import.meta.url;
if (isMain) {
  const { default: bridge } = await import("./index.mjs");
  const report = runW67MaxAdversarialParity(bridge);
  if (process.argv.includes("--json")) console.log(JSON.stringify(report, null, 2));
  else console.log(report);
}
