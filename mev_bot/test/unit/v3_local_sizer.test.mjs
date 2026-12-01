// Kit v3.0 local AMM pre-sizing (audit item 7): exact Uniswap V3 SqrtPriceMath against the reference vectors of the
// Uniswap v3-core test suite, swap round-trip safety, golden-section optimum vs brute force, the 2-hop / 3-hop /
// WOOFi route models, the verification sizes, and the optional N-API loader with its exact-parity gate.
import { describe, test } from "node:test";
import assert from "node:assert/strict";
import {
  Q96, nextSqrtFromAmount0RoundingUp, nextSqrtFromAmount1RoundingDown, amount0Delta, amount1Delta, swapExactIn, swapExactOut, twoHopProfit,
  pathProfit, woofiProfit, goldenMaxLog, verificationSizes, createLocalSizer, loadNapiSizer, napiParity, JS_IMPL, PARITY_VECTORS,
} from "../../v3/v3_local_sizer.mjs";

const E18 = 10n ** 18n;
// encodePriceSqrt(121, 100) of the Uniswap tests: floor(sqrt(1.21) * 2^96)
const SQRT_1_21 = 87150978765690771352898345369n;

/** Deterministic PRNG (mulberry32). */
function rng(seed) {
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6d2b79f5) >>> 0;
    let t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

/** A pool at `price` (raw token1 per raw token0) holding `depth1` raw token1 of virtual reserve. */
function pool(price, depth1, feePpm, token0 = "0xaa", token1 = "0xbb") {
  const sqrtPriceX96 = BigInt(Math.floor(Math.sqrt(price) * 2 ** 96));
  const liquidity = (BigInt(Math.floor(depth1)) * Q96) / sqrtPriceX96;
  return { sqrtPriceX96, liquidity, feePpm, token0, token1 };
}

describe("SqrtPriceMath (Uniswap v3-core reference vectors)", () => {
  test("getNextSqrtPriceFromInput: 0.1 token1 and 0.1 token0 into 1e18 liquidity at price 1", () => {
    assert.equal(nextSqrtFromAmount1RoundingDown(Q96, E18, E18 / 10n, true), 87150978765690771352898345369n);
    assert.equal(nextSqrtFromAmount0RoundingUp(Q96, E18, E18 / 10n, true), 72025602285694852357767227579n);
    assert.equal(nextSqrtFromAmount0RoundingUp(Q96, E18, 0n, true), Q96);
  });

  test("getAmount0Delta / getAmount1Delta between price 1 and 1.21 (rounded up and down)", () => {
    assert.equal(amount0Delta(Q96, SQRT_1_21, E18, true), 90909090909090910n);
    assert.equal(amount0Delta(Q96, SQRT_1_21, E18, false), 90909090909090909n);
    assert.equal(amount1Delta(Q96, SQRT_1_21, E18, true), 100000000000000000n);
    assert.equal(amount1Delta(Q96, SQRT_1_21, E18, false), 99999999999999999n);
    assert.equal(amount0Delta(SQRT_1_21, Q96, E18, true), 90909090909090910n, "argument order does not matter");
  });

  test("removing more than the range holds is infeasible, never a wrapped price", () => {
    assert.equal(nextSqrtFromAmount0RoundingUp(Q96, 1n, 2n ** 200n, false), null);
    assert.equal(nextSqrtFromAmount1RoundingDown(Q96, 1n, 2n ** 200n, false), null);
    assert.equal(swapExactOut({ sqrtPriceX96: Q96, liquidity: E18, feePpm: 500, zeroForOne: false, amountOut: 2n * E18 }).ok, false);
  });
});

describe("swaps inside the active range", () => {
  test("paying exactly the exact-output quote always buys at least that output (both directions, 200 random cases)", () => {
    const r = rng(7);
    for (let i = 0; i < 200; i++) {
      const p = pool(10 ** (r() * 8 - 4), 10 ** (12 + r() * 10), [100, 500, 3000, 10_000][i % 4]);
      const zeroForOne = r() < 0.5;
      const reserveOut = zeroForOne ? (p.liquidity * p.sqrtPriceX96) / Q96 : (p.liquidity * Q96) / p.sqrtPriceX96;
      const want = BigInt(Math.max(1, Math.floor(Number(reserveOut) * r() * 0.3)));
      const q = swapExactOut({ ...p, zeroForOne, amountOut: want });
      assert.equal(q.ok, true);
      const got = swapExactIn({ ...p, zeroForOne, amountIn: q.amountIn });
      assert.ok(got.amountOut >= want, `case ${i}: paying the quote buys ${got.amountOut} < ${want}`);
      const less = swapExactIn({ ...p, zeroForOne, amountIn: q.amountIn - 1n });
      assert.ok(less.amountOut <= got.amountOut);
    }
  });

  test("outputs match the closed-form float model to 1e-9 and grow monotonically with size", () => {
    const p = pool(4e-11, 1e12, 500);                                   // WHYPE (18) / USDC (6) at $40, $1M of depth
    let prev = 0n;
    for (const usd of [25, 1_000, 25_000, 250_000]) {
      const x = BigInt(Math.floor((usd / 40) * 1e18));
      const out = swapExactIn({ ...p, zeroForOne: true, amountIn: x }).amountOut;
      const L = Number(p.liquidity);
      const s = Number(p.sqrtPriceX96) / 2 ** 96;
      const xin = Number(x) * (1 - 500 / 1e6);
      const ref = (L * xin * s * s) / (L + xin * s);                   // L (s - s') without the cancellation
      assert.ok(Math.abs(Number(out) - ref) <= Math.max(2, ref * 1e-9), `$${usd}: ${out} vs ${ref}`);
      assert.ok(out > prev);
      prev = out;
    }
  });

  test("bad pools and sizes are infeasible", () => {
    const p = pool(1, 1e18, 500);
    assert.equal(swapExactIn({ ...p, zeroForOne: true, amountIn: 0n }).ok, false);
    assert.equal(swapExactIn({ ...p, liquidity: 0n, zeroForOne: true, amountIn: 10n }).ok, false);
    assert.equal(swapExactIn({ ...p, feePpm: null, zeroForOne: true, amountIn: 10n }).ok, false);
    assert.equal(swapExactIn({ ...p, feePpm: 1_000_000, zeroForOne: true, amountIn: 10n }).ok, false);
    assert.equal(swapExactIn({ ...p, zeroForOne: true, amountIn: 10 }).ok, false, "a Number size is refused (exact BigInt only)");
  });
});

describe("route models and the golden-section optimum", () => {
  const lo = pool(4e-11, 1e12, 500);                                    // buy WHYPE here
  const hi = pool(4e-11 * 1.004, 1e12, 500);                            // 40 bp dearer: sell it here
  const minRaw = BigInt(25 / 40 * 1e18);
  const maxRaw = BigInt(250_000 / 40 * 1e18);

  test("the 2-hop profit (borrow token0 on lo, sell on hi) is positive at the optimum and equals brute force", () => {
    const f = (x) => twoHopProfit(lo, hi, x);
    const g = goldenMaxLog(f, minRaw, maxRaw);
    assert.ok(g.profit > 0n);
    let brute = { x: 0n, p: -(10n ** 30n) };
    const N = 4_000;
    for (let i = 0; i <= N; i++) {
      const x = BigInt(Math.round(Number(minRaw) * (Number(maxRaw) / Number(minRaw)) ** (i / N)));
      const v = f(x);
      if (v != null && v > brute.p) brute = { x, p: v };
    }
    assert.ok(g.profit >= brute.p - brute.p / 100_000n, `golden ${g.profit} vs brute ${brute.p}`);
    assert.ok(g.evals <= 40, `${g.evals} evaluations`);
    // analytic check: each leg of depth D costs ~x^2/D, so x(e - 2x/D) peaks at x* = e D / 4 = 0.003 x $1M / 4 = $750
    const usd = (Number(g.x) / 1e18) * 40;
    assert.ok(usd > 650 && usd < 850, `optimum $${usd.toFixed(0)}`);
  });

  test("no gap: the local sizer rejects the route (nothing is simulated)", () => {
    const s = createLocalSizer();
    const flat = s.sizeTwoHop(lo, pool(4e-11, 1e12, 500), minRaw, maxRaw);
    assert.equal(flat.ok, false);
    const wide = s.sizeTwoHop(lo, hi, minRaw, maxRaw);
    assert.equal(wide.ok, true);
    assert.equal(wide.source, "js-bigint");
    assert.ok(wide.x >= minRaw && wide.x <= maxRaw);
  });

  test("3-hop cycle and WOOFi round trip size to a positive optimum; WOOFi never exceeds its pool-size cap", () => {
    const USDC = "0xb8", WHYPE = "0x55", USDT = "0xb9";
    const a = { ...pool(4e-11, 1e12, 500, WHYPE, USDC) };                // WHYPE/USDC at 40
    const b = { ...pool(4e-11 * 1.006, 1e12, 500, WHYPE, USDT) };        // WHYPE/USDT0 at 40.24
    const c = { ...pool(1, 5e11, 100, USDC, USDT) };                     // USDC/USDT0 at par
    const legs = [{ pool: a, from: USDC }, { pool: b, from: WHYPE }, { pool: c, from: USDT }];
    const s = createLocalSizer();
    const cyc = s.sizeCycle(legs, 25_000_000n, 250_000_000_000n);
    assert.equal(cyc.ok, true);
    assert.equal(pathProfit(legs, cyc.x), cyc.profit);
    const exit = pool(4e-11, 1e12, 500, WHYPE, USDC);                    // sell WHYPE back to USDC
    const quote = { from: USDC, to: WHYPE, inRaw: 1_000_000_000n, outRaw: BigInt(Math.floor((1000 / 39.8) * 1e18)), capInRaw: 5_000_000_000n };
    const w = s.sizeWoofi(quote, exit, 25_000_000n, 250_000_000_000n);
    assert.equal(w.ok, true);
    assert.ok(w.x <= quote.capInRaw, "capped at 50 % of WOOFi poolSize");
    assert.equal(woofiProfit(quote, exit, quote.capInRaw + 1n), null);
  });

  test("verification sizes: x* and its fractions, clamped, de-duplicated, largest first", () => {
    assert.deepEqual(verificationSizes(1000n, 10n, 5000n, [1, 0.5]), [1000n, 500n]);
    assert.deepEqual(verificationSizes(15n, 10n, 5000n, [1, 0.5, 0.25]), [15n, 10n]);
    assert.deepEqual(verificationSizes(9000n, 10n, 5000n, [1]), [5000n]);
    assert.deepEqual(verificationSizes(null, 10n, 50n), []);
  });

  test("goldenMaxLog handles a degenerate range and an always-infeasible function", () => {
    assert.deepEqual(goldenMaxLog(() => 5n, 7n, 7n).profit, 5n);
    assert.equal(goldenMaxLog(() => null, 1n, 10n ** 20n).profit, null);
    assert.equal(goldenMaxLog(() => { throw new Error("boom"); }, 1n, 100n).profit, null);
    assert.equal(goldenMaxLog(() => 1n, 0n, 10n).x, null);
  });
});

describe("optional Rust N-API behind an exact-parity gate", () => {
  const delegate = {
    v3SwapExactIn: (s, l, f, z, a) => {
      const r = swapExactIn({ sqrtPriceX96: BigInt(s), liquidity: BigInt(l), feePpm: f, zeroForOne: z, amountIn: BigInt(a) });
      return r.ok ? r.amountOut.toString() : null;
    },
    v3SwapExactOut: (s, l, f, z, a) => {
      const r = swapExactOut({ sqrtPriceX96: BigInt(s), liquidity: BigInt(l), feePpm: f, zeroForOne: z, amountOut: BigInt(a) });
      return r.ok ? r.amountIn.toString() : null;
    },
  };

  test("absent or unaligned N-API exports: exact JS BigInt fallback", async () => {
    const absent = await loadNapiSizer({ exists: () => false });
    assert.equal(absent.ok, false);
    assert.equal(absent.reason, "NAPI_ABSENT");
    assert.equal(absent.impl, JS_IMPL);
    const r = await loadNapiSizer();
    assert.equal(r.ok, false);
    assert.ok(["NAPI_ABSENT", "NAPI_API_MISSING"].includes(r.reason), `unexpected reason: ${r.reason}`);
    assert.equal(r.impl, JS_IMPL);
    assert.equal(napiParity(JS_IMPL), true);
    assert.ok(PARITY_VECTORS.length >= 6);
  });

  test("a module that reproduces the JS results bit for bit is used", async () => {
    const r = await loadNapiSizer({ exists: () => true, importer: async () => ({ default: delegate }) });
    assert.equal(r.ok, true);
    assert.equal(r.impl.source, "napi");
    const s = createLocalSizer({ impl: r.impl });
    const js = createLocalSizer();
    const lo = pool(4e-11, 1e12, 500);
    const hi = pool(4e-11 * 1.004, 1e12, 500);
    const a = s.sizeTwoHop(lo, hi, 10n ** 17n, 10n ** 22n);
    const b = js.sizeTwoHop(lo, hi, 10n ** 17n, 10n ** 22n);
    assert.equal(a.source, "napi");
    assert.equal(a.x, b.x);
    assert.equal(a.profit, b.profit);
  });

  test("an off-by-one build, a missing export or a failing import falls back to JS (fail closed)", async () => {
    const offByOne = { ...delegate, v3SwapExactIn: (...a) => { const v = delegate.v3SwapExactIn(...a); return v == null ? v : (BigInt(v) + 1n).toString(); } };
    assert.equal((await loadNapiSizer({ exists: () => true, importer: async () => offByOne })).reason, "NAPI_PARITY_MISMATCH");
    assert.equal((await loadNapiSizer({ exists: () => true, importer: async () => ({ v3SwapExactIn: delegate.v3SwapExactIn }) })).reason, "NAPI_API_MISSING");
    assert.equal((await loadNapiSizer({ exists: () => true, importer: async () => { throw new Error("dlopen failed"); } })).reason, "NAPI_LOAD_FAILED");
    const thrower = { v3SwapExactIn: () => { throw new Error("panic"); }, v3SwapExactOut: () => { throw new Error("panic"); } };
    const r = await loadNapiSizer({ exists: () => true, importer: async () => thrower });
    assert.equal(r.reason, "NAPI_PARITY_MISMATCH");
    assert.equal(r.impl, JS_IMPL);
  });
});
