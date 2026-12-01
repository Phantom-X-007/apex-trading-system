#!/usr/bin/env node
/**
 * APEX Wave 48-B — End-to-End Rust N-API Fleet Parity & Latency Benchmark (Pure Lane A).
 *
 * Exercises ALL 5 Lane A zero-collateral bots wired to `rust/apex-napi/index.mjs` (10 kernels total):
 *   1. `sui_mev_bot/deepbook_v3_prescreen.mjs`       -> `mc_sui_deepbook_clob_quote`
 *   2. `sol_jito_bot/native_speed_kernels.mjs`       -> `solana_cpmm_quote`, `solana_clmm_quote`,
 *                                                       `solana_dlmm_quote`, `solana_cycle_prescreen`,
 *                                                       `solana_optimal_cycle_borrow`, `eval_jito_ev_lamports`
 *   3. `meme_jito_bot/native_shield_kernel.mjs`      -> `eval_meme_shield_bitmask`
 *   4. `stablecoin_depeg_bot/psm_depeg_scanner.mjs`  -> `mc_curve_stableswap_quote`
 *   5. `univ4_fluid_bot/univ4_fluid_runner.mjs`      -> `mc_evm_v3_v4_quote`
 *
 * Proves 0 bit-level mismatches between the live compiled Release Rust N-API addon (`nativeLoaded: true`)
 * and each bot's exact JS BigInt twin (`APEX_NAPI_DISABLE=1`), and measures exact `process.hrtime.bigint()`
 * p50 / p95 / p99 latencies in microseconds.
 *
 * Zero external npm dependencies, strictly disarmed (`*_LIVE_ARMED=0`), zero network/disk writes.
 *
 * Usage:
 *   node deploy/benchmark_rust_napi_fleet.mjs [--json] [--iterations N] [--warmup N] [--require-native]
 */

import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import {
  MC_Q64_ONE,
  getDeepBookKernelStatus,
  loadDeepBookNativeKernel,
  prescreenDeepBookCandidate,
  quoteDeepBookV3Clob,
} from "../sui_mev_bot/deepbook_v3_prescreen.mjs";
import {
  evalJitoEvLamports,
  loadNativeSpeedKernels,
  nativeSpeedStatus,
  solanaClmmQuote,
  solanaCpmmQuote,
  solanaCyclePrescreen,
  solanaDlmmQuote,
  solanaOptimalCycleBorrow,
} from "../sol_jito_bot/native_speed_kernels.mjs";
import {
  evalMemeShieldBitmask,
  loadNativeShieldKernel,
  nativeShieldStatus,
} from "../meme_jito_bot/native_shield_kernel.mjs";
import {
  buildSampleScenarios,
  createCurveStableswapQuoteHook,
  evaluateCurveClmmArb,
} from "../stablecoin_depeg_bot/psm_depeg_scanner.mjs";
import {
  MC_MAX_SQRT_PRICE_X96,
  MC_MIN_SQRT_PRICE_X96,
  createEvmV3V4QuoteHook,
  scanMultiHopUniV4FluidCycles,
} from "../univ4_fluid_bot/univ4_fluid_runner.mjs";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const REPO_ROOT = path.resolve(__dirname, "..");

export const SCHEMA = "apex.rust_napi_fleet_benchmark.v1";

export const ARMED_ENV_KEYS = Object.freeze([
  "SUI_MEV_LIVE_ARMED",
  "SOL_JITO_LIVE_ARMED",
  "MEME_JITO_LIVE_ARMED",
  "STABLE_DEPEG_LIVE_ARMED",
  "UNIV4_FLUID_LIVE_ARMED",
]);

const Q64 = 1n << 64n;
const Q96 = 1n << 96n;
const WAD = 10n ** 18n;
const U64_MAX = (1n << 64n) - 1n;
const MIN_SQRT_X64 = 4_295_048_016n;
const MAX_SQRT_X64 = 79_226_673_521_066_979_257_578_248_091n;

export function assertFleetDisarmed(env = process.env) {
  for (const key of ARMED_ENV_KEYS) {
    const val = env?.[key];
    if (val !== undefined && val !== "" && val !== "0") {
      const err = new Error(`Refused: ${key} must be unset or "0" (pure Lane A disarmed benchmark)`);
      err.code = "LIVE_ARM_FORBIDDEN";
      throw err;
    }
  }
}

function canonicalExact(value, dropKeys = []) {
  const drop = new Set(dropKeys);
  const norm = (v) => {
    if (typeof v === "bigint") return `${v}n`;
    if (Array.isArray(v)) return v.map(norm);
    if (v !== null && typeof v === "object") {
      const out = {};
      for (const k of Object.keys(v).sort()) {
        if (!drop.has(k)) out[k] = norm(v[k]);
      }
      return out;
    }
    return v;
  };
  return JSON.stringify(norm(value));
}

function roundUs(ns) {
  return Math.round(Number(ns) / 10) / 100; // ns -> microseconds with 2 decimals
}

function measureLatencyUs(fn, { iterations, warmup }) {
  for (let i = 0; i < warmup; i += 1) fn();
  const samples = new Array(iterations);
  for (let i = 0; i < iterations; i += 1) {
    const t0 = process.hrtime.bigint();
    fn();
    samples[i] = process.hrtime.bigint() - t0;
  }
  samples.sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));
  const at = (p) => samples[Math.min(samples.length - 1, Math.floor((samples.length - 1) * p))];
  const sum = samples.reduce((acc, v) => acc + v, 0n);
  return {
    iterations,
    p50_us: roundUs(at(0.5)),
    p95_us: roundUs(at(0.95)),
    p99_us: roundUs(at(0.99)),
    mean_us: roundUs(sum / BigInt(Math.max(1, samples.length))),
    min_us: roundUs(samples[0] ?? 0n),
    max_us: roundUs(samples[samples.length - 1] ?? 0n),
  };
}

function speedupRatio(jsP50Us, nativeP50Us) {
  if (!Number.isFinite(jsP50Us) || !Number.isFinite(nativeP50Us) || nativeP50Us <= 0) return null;
  return Math.round((jsP50Us / nativeP50Us) * 100) / 100;
}

function makeBenchSummary({ bot, kernel, vectorsChecked, mismatches, nativeLoaded, nativeLatency, jsLatency }) {
  return {
    bot,
    kernel,
    nativeLoaded,
    vectorsChecked,
    mismatches,
    parityPass: mismatches === 0,
    native: nativeLatency,
    jsTwin: jsLatency,
    speedupP50x: nativeLatency ? speedupRatio(jsLatency.p50_us, nativeLatency.p50_us) : null,
    speedupP99x: nativeLatency ? speedupRatio(jsLatency.p99_us, nativeLatency.p99_us) : null,
  };
}

// -----------------------------------------------------------------------------
// Bot 1: sui_mev_bot (`mc_sui_deepbook_clob_quote`)
// -----------------------------------------------------------------------------
async function benchmarkSuiDeepBook({ env, iterations, warmup }) {
  const bidsPool = {
    levels: [
      [(MC_Q64_ONE * 205n) / 100n, 50_000n],
      [MC_Q64_ONE * 2n, 80_000n],
      [(MC_Q64_ONE * 195n) / 100n, 120_000n],
    ],
    sellBase: true,
    takerFeePpm: 500n,
    lotSize: 1_000n,
    minSize: 5_000n,
  };
  const asksPool = {
    levels: [
      [(MC_Q64_ONE * 49n) / 100n, 50_000n],
      [(MC_Q64_ONE * 50n) / 100n, 100_000n],
      [(MC_Q64_ONE * 52n) / 100n, 200_000n],
    ],
    sellBase: false,
    takerFeePpm: 250n,
    lotSize: 500n,
    minSize: 1_000n,
  };
  const vectors = [
    { amountIn: 123_456n, pool: bidsPool },
    { amountIn: 50_026n, pool: bidsPool },
    { amountIn: 300_000n, pool: bidsPool },
    { amountIn: 45_000n, pool: asksPool },
    { amountIn: 120_000n, pool: asksPool },
    { amountIn: 0n, pool: bidsPool },
  ];

  // JS twin run (APEX_NAPI_DISABLE=1)
  await loadDeepBookNativeKernel({ env: { ...env, APEX_NAPI_DISABLE: "1" }, force: true });
  const jsResults = vectors.map((v) => quoteDeepBookV3Clob(v.amountIn, v.pool));
  const jsPrescreen = prescreenDeepBookCandidate({ deepbookPool: { ...bidsPool, amountIn: 123_456n, minOutUnits: 100_000n } });
  const jsLatency = measureLatencyUs(() => quoteDeepBookV3Clob(123_456n, bidsPool), { iterations, warmup });

  // Native run (auto-load rust/apex-napi)
  const st = await loadDeepBookNativeKernel({ env, force: true });
  const nativeLoaded = st.nativeLoaded === true;
  let mismatches = 0;
  let nativeLatency = null;

  if (nativeLoaded) {
    for (let i = 0; i < vectors.length; i += 1) {
      const nr = quoteDeepBookV3Clob(vectors[i].amountIn, vectors[i].pool);
      if (nr.kernel !== "rust_napi") mismatches += 1;
      if (canonicalExact(nr, ["kernel"]) !== canonicalExact(jsResults[i], ["kernel"])) {
        mismatches += 1;
      }
    }
    const nPrescreen = prescreenDeepBookCandidate({ deepbookPool: { ...bidsPool, amountIn: 123_456n, minOutUnits: 100_000n } });
    if (canonicalExact(nPrescreen, ["kernel"]) !== canonicalExact(jsPrescreen, ["kernel"])) {
      mismatches += 1;
    }
    nativeLatency = measureLatencyUs(() => quoteDeepBookV3Clob(123_456n, bidsPool), { iterations, warmup });
  }

  return {
    bot: "sui_mev_bot",
    nativeLoaded,
    loadReason: getDeepBookKernelStatus().loadReason,
    kernels: [
      makeBenchSummary({
        bot: "sui_mev_bot",
        kernel: "mc_sui_deepbook_clob_quote",
        vectorsChecked: vectors.length + 1,
        mismatches,
        nativeLoaded,
        nativeLatency,
        jsLatency,
      }),
    ],
  };
}

// -----------------------------------------------------------------------------
// Bot 2: sol_jito_bot (6 Solana speed-stack kernels + full 84-vector fixture)
// -----------------------------------------------------------------------------
const camelKey = (s) => s.replace(/_([a-z0-9])/g, (_, c) => c.toUpperCase());
function decodeFixtureVal(v) {
  if (typeof v === "string" && /^-?\d+$/.test(v)) return BigInt(v);
  if (Array.isArray(v)) return v.map(decodeFixtureVal);
  if (v && typeof v === "object") {
    return Object.fromEntries(Object.entries(v).map(([k, x]) => [camelKey(k), decodeFixtureVal(x)]));
  }
  return v;
}

async function benchmarkSolJito({ env, iterations, warmup }) {
  const fixturePath = path.join(REPO_ROOT, "sol_jito_bot", "test", "fixtures", "native_speed_kernel_parity.v1.json");
  const fixture = JSON.parse(fs.readFileSync(fixturePath, "utf8"));
  const baseEnv = { ...env, SOL_JITO_LIVE_ARMED: "0" };

  const cpmmPool = {
    reserveIn: 1_000_000_000_000n,
    reserveOut: 2_050_000_000_000n,
    feeNum: 25n,
    feeDen: 10_000n,
    feeOnOutput: false,
    transferFeeInBps: 50n,
    transferFeeInMax: U64_MAX,
    transferFeeOutBps: 25n,
    transferFeeOutMax: 10_000_000n,
  };
  const cpmmPoolB = {
    reserveIn: 2_000_000_000_000n,
    reserveOut: 1_040_000_000_000n,
    feeNum: 30n,
    feeDen: 10_000n,
    feeOnOutput: true,
  };
  const clmmPool = {
    sqrtPriceX64: Q64 * 2n,
    liquidity: 10_000_000_000_000n,
    ticks: [
      [(Q64 * 19n) / 10n, 4_000_000_000_000n],
      [(Q64 * 18n) / 10n, -2_000_000_000_000n],
    ],
    aToB: true,
    feePpm: 2_500n,
    sqrtPriceLimitX64: MIN_SQRT_X64,
    segmentFeePpm: [2_500n, 3_000n, 4_000n],
    transferFeeInBps: 50n,
    transferFeeInMax: U64_MAX,
    transferFeeOutBps: 25n,
    transferFeeOutMax: 10_000_000n,
  };
  const dlmmPool = {
    activeId: 100n,
    binStep: 20n,
    bins: [
      [100n, (Q64 * 102n) / 100n, 500_000n, 2_000_000n],
      [99n, Q64, 500_000n, 3_000_000n],
      [98n, (Q64 * 98n) / 100n, 500_000n, 5_000_000n],
    ],
    swapForY: true,
    clockUnixTs: 1_700_000_045n,
    baseFactor: 1_000n,
    filterPeriod: 30n,
    decayPeriod: 600n,
    reductionFactor: 5_000n,
    variableFeeControl: 40_000n,
    maxVolatilityAccumulator: 350_000n,
    volatilityAccumulator: 20_000n,
    volatilityReference: 10_000n,
    indexReference: 100n,
    lastUpdateTimestamp: 1_700_000_000n,
    transferFeeInBps: 10n,
    transferFeeInMax: U64_MAX,
    transferFeeOutBps: 20n,
    transferFeeOutMax: 500_000n,
  };
  const prescreenHops = [
    [(Q64 * 205n) / 100n, 25n, 10_000n],
    [(Q64 * 52n) / 100n, 30n, 10_000n],
  ];
  const mixedBorrowArgs = {
    hops: [
      { kind: "cpmm", reserveIn: 50_000_000n, reserveOut: 60_000_000n, feeNum: 25n, feeDen: 10_000n },
      {
        kind: "clmm",
        sqrtPriceX64: Q64,
        liquidity: 80_000_000n,
        ticks: [[(Q64 * 12n) / 10n, 20_000_000n]],
        aToB: false,
        feePpm: 500n,
        sqrtPriceLimitX64: MAX_SQRT_X64,
      },
      { kind: "dlmm", ...dlmmPool },
    ],
    flashFeeNum: 1n,
    flashFeeDen: 10_000n,
    flashReferralBps: 0n,
    borrowMin: 0n,
    borrowMax: 2_000_000n,
  };
  const jitoArgs = {
    grossEdgeLamports: 1_000_000n,
    jitoTipLamports: 50_000n,
    priorityFeeLamports: 10_000n,
    baseFeeLamports: 5_000n,
    minNetLamports: 100_000n,
  };

  const kernelSpecs = [
    {
      name: "solana_cpmm_quote",
      fixtureKey: "cpmm",
      callFixture: (a) => solanaCpmmQuote(a.amountIn, a),
      benchCall: () => solanaCpmmQuote(1_000_000_000n, cpmmPool),
      extraCheck: () => [solanaCpmmQuote(1_000_000_000n, cpmmPool), solanaCpmmQuote(2_500_000_000n, cpmmPoolB)],
    },
    {
      name: "solana_clmm_quote",
      fixtureKey: "clmm",
      callFixture: (a) => solanaClmmQuote(a.amountIn, a),
      benchCall: () => solanaClmmQuote(800_000_000_000n, clmmPool),
      extraCheck: () => [solanaClmmQuote(800_000_000_000n, clmmPool)],
    },
    {
      name: "solana_dlmm_quote",
      fixtureKey: "dlmm",
      callFixture: (a) => solanaDlmmQuote(a.amountIn, a),
      benchCall: () => solanaDlmmQuote(3_500_000n, dlmmPool),
      extraCheck: () => [solanaDlmmQuote(3_500_000n, dlmmPool)],
    },
    {
      name: "solana_cycle_prescreen",
      fixtureKey: "prescreen",
      callFixture: (a) => solanaCyclePrescreen(a.hops),
      benchCall: () => solanaCyclePrescreen(prescreenHops),
      extraCheck: () => [solanaCyclePrescreen(prescreenHops)],
    },
    {
      name: "solana_optimal_cycle_borrow",
      fixtureKey: "borrow",
      callFixture: (a) => solanaOptimalCycleBorrow(a),
      benchCall: () => solanaOptimalCycleBorrow(mixedBorrowArgs),
      extraCheck: () => [solanaOptimalCycleBorrow(mixedBorrowArgs)],
    },
    {
      name: "eval_jito_ev_lamports",
      fixtureKey: "jito",
      callFixture: (a) => {
        const [g, t, p, b, m] = a;
        return evalJitoEvLamports({
          grossEdgeLamports: g,
          jitoTipLamports: t,
          priorityFeeLamports: p,
          baseFeeLamports: b,
          minNetLamports: m,
        });
      },
      benchCall: () => evalJitoEvLamports(jitoArgs),
      extraCheck: () => [evalJitoEvLamports(jitoArgs)],
    },
  ];

  // 1. JS twin baseline + latencies
  await loadNativeSpeedKernels({ env: { ...baseEnv, APEX_NAPI_DISABLE: "1" }, force: true });
  const jsOutByKernel = new Map();
  const jsLatencyByKernel = new Map();

  for (const spec of kernelSpecs) {
    const outs = [];
    for (const vec of fixture[spec.fixtureKey]) {
      const decArgs = decodeFixtureVal(vec.args);
      if (spec.fixtureKey === "jito" || vec.ok) {
        outs.push({ ok: true, value: spec.callFixture(decArgs) });
      } else {
        let threw = false;
        try {
          spec.callFixture(decArgs);
        } catch {
          threw = true;
        }
        outs.push({ ok: false, threw });
      }
    }
    for (const extra of spec.extraCheck()) outs.push({ ok: true, value: extra });
    jsOutByKernel.set(spec.name, outs);
    jsLatencyByKernel.set(
      spec.name,
      measureLatencyUs(spec.benchCall, {
        iterations: spec.name === "solana_optimal_cycle_borrow" ? Math.min(iterations, 250) : iterations,
        warmup: Math.min(warmup, 25),
      }),
    );
  }

  // 2. Native Rust N-API run
  const st = await loadNativeSpeedKernels({ env: baseEnv, force: true });
  const nativeLoaded = st.source === "native" && st.nativeLoaded === true;
  const kernels = [];

  for (const spec of kernelSpecs) {
    const jsOuts = jsOutByKernel.get(spec.name);
    let mismatches = 0;
    let nativeLatency = null;
    if (nativeLoaded) {
      let idx = 0;
      for (const vec of fixture[spec.fixtureKey]) {
        const decArgs = decodeFixtureVal(vec.args);
        const expected = jsOuts[idx++];
        if (spec.fixtureKey === "jito" || vec.ok) {
          const got = spec.callFixture(decArgs);
          if (spec.fixtureKey !== "jito" && got.impl !== "native") mismatches += 1;
          if (canonicalExact(got, ["impl", "parityChecked", "parityMismatch"]) !== canonicalExact(expected.value, ["impl", "parityChecked", "parityMismatch"])) {
            mismatches += 1;
          }
        } else {
          let threw = false;
          try {
            spec.callFixture(decArgs);
          } catch {
            threw = true;
          }
          if (threw !== expected.threw) mismatches += 1;
        }
      }
      for (const extra of spec.extraCheck()) {
        const expected = jsOuts[idx++];
        if (extra.impl !== "native") mismatches += 1;
        if (canonicalExact(extra, ["impl", "parityChecked", "parityMismatch"]) !== canonicalExact(expected.value, ["impl", "parityChecked", "parityMismatch"])) {
          mismatches += 1;
        }
      }
      nativeLatency = measureLatencyUs(spec.benchCall, {
        iterations: spec.name === "solana_optimal_cycle_borrow" ? Math.min(iterations, 250) : iterations,
        warmup: Math.min(warmup, 25),
      });
    }
    kernels.push(
      makeBenchSummary({
        bot: "sol_jito_bot",
        kernel: spec.name,
        vectorsChecked: jsOuts.length,
        mismatches,
        nativeLoaded,
        nativeLatency,
        jsLatency: jsLatencyByKernel.get(spec.name),
      }),
    );
  }

  return {
    bot: "sol_jito_bot",
    nativeLoaded,
    loadReason: nativeSpeedStatus().reason,
    kernels,
  };
}

// -----------------------------------------------------------------------------
// Bot 3: meme_jito_bot (`eval_meme_shield_bitmask`)
// -----------------------------------------------------------------------------
async function benchmarkMemeShield({ env, iterations, warmup }) {
  const baseEnv = { ...env, MEME_JITO_LIVE_ARMED: "0" };
  const vectors = [
    { mintAuthRevoked: true, freezeAuthRevoked: true, lpBurnedOrLocked: true, top10Bps: 1200n, devHoldBps: 500n, bundlerBps: 0n, liquidityUsdCents: 5_000_000n, taxBps: 0n, honeypot: false, wash: false },
    { mintAuthRevoked: true, freezeAuthRevoked: true, lpBurnedOrLocked: true, top10Bps: 3000n, devHoldBps: 2000n, bundlerBps: 1000n, liquidityUsdCents: 100_000n, taxBps: 500n, honeypot: false, wash: false },
    { mintAuthRevoked: false, freezeAuthRevoked: false, lpBurnedOrLocked: false, top10Bps: 3001n, devHoldBps: 2001n, bundlerBps: 1001n, liquidityUsdCents: 99_999n, taxBps: 501n, honeypot: true, wash: true },
    { mintAuthRevoked: true, freezeAuthRevoked: true, lpBurnedOrLocked: true, top10Bps: 10_001n, devHoldBps: 0n, bundlerBps: 0n, liquidityUsdCents: 100_000n, taxBps: 0n, honeypot: false, wash: false },
    { mintAuthRevoked: true, freezeAuthRevoked: true, lpBurnedOrLocked: true, top10Bps: 0n, devHoldBps: 0n, bundlerBps: 0n, liquidityUsdCents: U64_MAX, taxBps: 10_000n, honeypot: false, wash: false },
  ];

  await loadNativeShieldKernel({ env: { ...baseEnv, APEX_NAPI_DISABLE: "1" }, force: true });
  const jsResults = vectors.map((v) => evalMemeShieldBitmask(v));
  const jsLatency = measureLatencyUs(() => evalMemeShieldBitmask(vectors[0]), { iterations, warmup });

  const st = await loadNativeShieldKernel({ env: baseEnv, force: true });
  const nativeLoaded = st.impl === "native" && st.nativeLoaded === true;
  let mismatches = 0;
  let nativeLatency = null;

  if (nativeLoaded) {
    for (let i = 0; i < vectors.length; i += 1) {
      const nr = evalMemeShieldBitmask(vectors[i]);
      if (nr.impl !== "native") mismatches += 1;
      if (canonicalExact(nr, ["impl", "parityChecked", "parityMismatch"]) !== canonicalExact(jsResults[i], ["impl", "parityChecked", "parityMismatch"])) {
        mismatches += 1;
      }
    }
    nativeLatency = measureLatencyUs(() => evalMemeShieldBitmask(vectors[0]), { iterations, warmup });
  }

  return {
    bot: "meme_jito_bot",
    nativeLoaded,
    loadReason: nativeShieldStatus().reason,
    kernels: [
      makeBenchSummary({
        bot: "meme_jito_bot",
        kernel: "eval_meme_shield_bitmask",
        vectorsChecked: vectors.length,
        mismatches,
        nativeLoaded,
        nativeLatency,
        jsLatency,
      }),
    ],
  };
}

// -----------------------------------------------------------------------------
// Bot 4: stablecoin_depeg_bot (`mc_curve_stableswap_quote`)
// -----------------------------------------------------------------------------
async function benchmarkStablecoinDepeg({ env, iterations, warmup }) {
  const baseEnv = { ...env, STABLE_DEPEG_LIVE_ARMED: "0" };
  const jsHook = createCurveStableswapQuoteHook({ env: { ...baseEnv, APEX_NAPI_DISABLE: "1" } });
  const nativeHook = createCurveStableswapQuoteHook({ env: baseEnv });
  const nativeLoaded = nativeHook.nativeLoaded === true;

  const quoteVectors = [
    {
      kind: "quote",
      args: {
        idxIn: 0,
        idxOut: 1,
        dx: 500_000n * WAD,
        xp: [95_000_000n * WAD, 95_000_000n * WAD],
        amp: 200_000n,
        fee1e10: 1_000_000n,
        offpegFeeMultiplier: 20_000_000_000n,
      },
    },
    {
      kind: "quote",
      args: {
        idxIn: 0,
        idxOut: 1,
        dx: 250_000n * WAD,
        xp: [48_000_000n * WAD, 46_000_000n * WAD, 44_000_000n * WAD],
        amp: 150_000n,
        fee1e10: 1_000_000n,
        offpegFeeMultiplier: 30_000_000_000n,
      },
    },
    {
      kind: "quoteRaw",
      amountIn: 250_000_000_000n,
      pool: {
        balances: [5_000_000_000_000n, 5_100_000_000_000_000_000_000_000n, 4_950_000_000_000n],
        precision_multipliers: [1_000_000_000_000n, 1n, 1_000_000_000_000n],
        coin_in: 0n,
        coin_out: 1n,
        a_precise: 50_000n,
        fee_ppm: 100n,
        offpeg_fee_multiplier_ppm: 5_000_000n,
        max_iterations: 255n,
      },
    },
  ];

  const runVec = (hook, v) => (v.kind === "quote" ? hook.quote(v.args) : hook.quoteRaw(v.amountIn, v.pool));
  const jsResults = quoteVectors.map((v) => runVec(jsHook, v));

  // End-to-end Curve-CLMM sample scenario parity check
  const fixedNowMs = 1_795_996_800_000;
  const sampleCurveOpp = buildSampleScenarios(fixedNowMs).find((s) => s.routeKind === "CURVE_CLMM_ARB");
  const jsArb = evaluateCurveClmmArb(sampleCurveOpp, { curveQuoteHook: jsHook }, fixedNowMs);

  const benchVec = quoteVectors[0];
  const jsLatency = measureLatencyUs(() => jsHook.quote(benchVec.args), { iterations, warmup });

  let mismatches = 0;
  let nativeLatency = null;
  if (nativeLoaded) {
    for (let i = 0; i < quoteVectors.length; i += 1) {
      const nr = runVec(nativeHook, quoteVectors[i]);
      if (nr.engine !== "rust_napi") mismatches += 1;
      if (canonicalExact(nr, ["engine"]) !== canonicalExact(jsResults[i], ["engine"])) {
        mismatches += 1;
      }
    }
    const nativeArb = evaluateCurveClmmArb(sampleCurveOpp, { curveQuoteHook: nativeHook }, fixedNowMs);
    if (canonicalExact(nativeArb) !== canonicalExact(jsArb)) {
      mismatches += 1;
    }
    nativeLatency = measureLatencyUs(() => nativeHook.quote(benchVec.args), { iterations, warmup });
  }

  return {
    bot: "stablecoin_depeg_bot",
    nativeLoaded,
    loadReason: nativeHook.loadReason,
    kernels: [
      makeBenchSummary({
        bot: "stablecoin_depeg_bot",
        kernel: "mc_curve_stableswap_quote",
        vectorsChecked: quoteVectors.length + 1,
        mismatches,
        nativeLoaded,
        nativeLatency,
        jsLatency,
      }),
    ],
  };
}

// -----------------------------------------------------------------------------
// Bot 5: univ4_fluid_bot (`mc_evm_v3_v4_quote`)
// -----------------------------------------------------------------------------
async function benchmarkUniV4Fluid({ env, iterations, warmup }) {
  const baseEnv = { ...env, UNIV4_FLUID_LIVE_ARMED: "0" };
  const jsHook = createEvmV3V4QuoteHook({ env: { ...baseEnv, APEX_NAPI_DISABLE: "1" } });
  const nativeHook = createEvmV3V4QuoteHook({ env: baseEnv });
  const nativeLoaded = nativeHook.nativeLoaded === true;

  const poolVectors = [
    {
      amountIn: 10n ** 20n,
      pool: {
        sqrt_price_x96: Q96 * 2n,
        liquidity: 10n ** 21n,
        ticks: [
          [(Q96 * 195n) / 100n, 3n * 10n ** 20n],
          [(Q96 * 190n) / 100n, -(10n ** 20n)],
        ],
        zero_for_one: true,
        fee_ppm: 3_000n,
        hook_fee_ppm: 500n,
        sqrt_price_limit_x96: MC_MIN_SQRT_PRICE_X96,
      },
    },
    {
      amountIn: 5n * 10n ** 19n,
      pool: {
        sqrt_price_x96: Q96,
        liquidity: 5n * 10n ** 21n,
        ticks: [[(Q96 * 105n) / 100n, 10n ** 21n]],
        zero_for_one: false,
        fee_ppm: 500n,
        hook_fee_ppm: 0n,
        sqrt_price_limit_x96: MC_MAX_SQRT_PRICE_X96,
      },
    },
    {
      amountIn: 10n ** 18n,
      pool: {
        sqrt_price_x96: Q96 * 2n,
        liquidity: 0n,
        ticks: [[(Q96 * 18n) / 10n, -(5n * 10n ** 20n)]],
        zero_for_one: true,
        fee_ppm: 3_000n,
        hook_fee_ppm: 0n,
        sqrt_price_limit_x96: MC_MIN_SQRT_PRICE_X96,
      },
    },
  ];

  const q96Route = {
    id: "bench-q96-v4-cycle",
    inputWad: 10n ** 19n,
    gasCostWad: 0n,
    timestampMs: 1_795_996_800_000,
    optionsByHop: [
      [
        {
          poolId: "pool-bench-v4-1",
          venue: "univ4",
          tokenIn: "USDC",
          tokenOut: "WETH",
          spotPriceWad: 4n * WAD,
          sqrtPriceX96: Q96 * 2n,
          liquidity: 10n ** 22n,
          poolLiquidityInWad: 10n ** 22n,
          zeroForOne: true,
          feePpm: 500n,
          hookFeePpm: 100n,
          stateHash: "11".repeat(32),
        },
      ],
      [
        {
          poolId: "pool-bench-v4-2",
          venue: "univ4",
          tokenIn: "WETH",
          tokenOut: "USDC",
          spotPriceWad: WAD / 2n,
          sqrtPriceX96: (Q96 * 19n) / 10n,
          liquidity: 10n ** 22n,
          poolLiquidityInWad: 10n ** 22n,
          zeroForOne: false,
          feePpm: 500n,
          hookFeePpm: 0n,
          stateHash: "22".repeat(32),
        },
      ],
    ],
  };

  const jsResults = poolVectors.map((v) => jsHook.quotePool(v.amountIn, v.pool));
  const jsCycle = scanMultiHopUniV4FluidCycles({
    routes: [q96Route],
    rustQuoteHook: jsHook,
    nowMs: 1_795_996_800_000,
    env: { ...baseEnv, APEX_NAPI_DISABLE: "1" },
  });
  const jsLatency = measureLatencyUs(() => jsHook.quotePool(poolVectors[0].amountIn, poolVectors[0].pool), { iterations, warmup });

  let mismatches = 0;
  let nativeLatency = null;
  if (nativeLoaded) {
    for (let i = 0; i < poolVectors.length; i += 1) {
      const nr = nativeHook.quotePool(poolVectors[i].amountIn, poolVectors[i].pool);
      if (nr.engine !== "rust_napi") mismatches += 1;
      if (canonicalExact(nr, ["engine"]) !== canonicalExact(jsResults[i], ["engine"])) {
        mismatches += 1;
      }
    }
    const nativeCycle = scanMultiHopUniV4FluidCycles({
      routes: [q96Route],
      rustQuoteHook: nativeHook,
      nowMs: 1_795_996_800_000,
      env: baseEnv,
    });
    if (
      nativeCycle.executableCount !== jsCycle.executableCount ||
      nativeCycle.results[0].expectedOutWad !== jsCycle.results[0].expectedOutWad ||
      nativeCycle.results[0].netProfitWad !== jsCycle.results[0].netProfitWad
    ) {
      mismatches += 1;
    }
    nativeLatency = measureLatencyUs(() => nativeHook.quotePool(poolVectors[0].amountIn, poolVectors[0].pool), { iterations, warmup });
  }

  return {
    bot: "univ4_fluid_bot",
    nativeLoaded,
    loadReason: nativeHook.loadReason,
    kernels: [
      makeBenchSummary({
        bot: "univ4_fluid_bot",
        kernel: "mc_evm_v3_v4_quote",
        vectorsChecked: poolVectors.length + 1,
        mismatches,
        nativeLoaded,
        nativeLatency,
        jsLatency,
      }),
    ],
  };
}

// -----------------------------------------------------------------------------
// Fleet Orchestrator & CLI
// -----------------------------------------------------------------------------

export async function runRustNapiFleetBenchmark({
  env = process.env,
  iterations = 500,
  warmup = 50,
  requireNative = false,
} = {}) {
  assertFleetDisarmed(env);
  const safeIters = Math.max(10, Math.min(20_000, Math.floor(Number(iterations) || 500)));
  const safeWarmup = Math.max(0, Math.min(5_000, Math.floor(Number(warmup) || 50)));

  const bots = [
    await benchmarkSuiDeepBook({ env, iterations: safeIters, warmup: safeWarmup }),
    await benchmarkSolJito({ env, iterations: safeIters, warmup: safeWarmup }),
    await benchmarkMemeShield({ env, iterations: safeIters, warmup: safeWarmup }),
    await benchmarkStablecoinDepeg({ env, iterations: safeIters, warmup: safeWarmup }),
    await benchmarkUniV4Fluid({ env, iterations: safeIters, warmup: safeWarmup }),
  ];

  const kernels = bots.flatMap((b) => b.kernels);
  const totalVectors = kernels.reduce((acc, k) => acc + k.vectorsChecked, 0);
  const totalMismatches = kernels.reduce((acc, k) => acc + k.mismatches, 0);
  const botsNativeLoaded = bots.filter((b) => b.nativeLoaded).length;
  const allBotsNativeLoaded = botsNativeLoaded === bots.length;
  const anyBotNativeLoaded = botsNativeLoaded > 0;
  const consistentLoadState = allBotsNativeLoaded || !anyBotNativeLoaded;
  const ok =
    totalMismatches === 0 &&
    consistentLoadState &&
    (!requireNative || allBotsNativeLoaded);

  return {
    schema: SCHEMA,
    ok,
    mode: allBotsNativeLoaded ? "native_vs_js_parity" : "js_twin_fallback_only",
    disarmedOnly: true,
    nodeVersion: process.version,
    platform: `${process.platform}-${process.arch}`,
    iterations: safeIters,
    warmup: safeWarmup,
    summary: {
      botsTotal: bots.length,
      botsNativeLoaded,
      allBotsNativeLoaded,
      kernelsTotal: kernels.length,
      totalVectorsChecked: totalVectors,
      totalMismatches,
    },
    bots: bots.map((b) => ({
      bot: b.bot,
      nativeLoaded: b.nativeLoaded,
      loadReason: b.loadReason,
      kernelsCount: b.kernels.length,
      mismatches: b.kernels.reduce((acc, k) => acc + k.mismatches, 0),
    })),
    kernels,
  };
}

function parseArgs(argv) {
  const opts = { json: false, iterations: 500, warmup: 50, requireNative: false };
  for (let i = 0; i < argv.length; i += 1) {
    const a = argv[i];
    if (a === "--json") opts.json = true;
    else if (a === "--require-native") opts.requireNative = true;
    else if (a === "--iterations") opts.iterations = Number(argv[++i]);
    else if (a === "--warmup") opts.warmup = Number(argv[++i]);
    else throw new RangeError(`Unknown CLI flag: ${a}`);
  }
  return opts;
}

function formatTable(report) {
  const lines = [
    `APEX Rust N-API 5-Bot Fleet Benchmark (${report.mode}, node ${report.nodeVersion}, ${report.platform})`,
    `Bots native loaded: ${report.summary.botsNativeLoaded}/${report.summary.botsTotal} | Kernels: ${report.summary.kernelsTotal} | Vectors: ${report.summary.totalVectorsChecked} | Mismatches: ${report.summary.totalMismatches}`,
    "",
    "| Bot | Kernel | Native p50 / p95 / p99 (us) | JS Twin p50 / p95 / p99 (us) | Speedup (p50) | Mismatches |",
    "| --- | --- | --- | --- | --- | --- |",
  ];
  for (const k of report.kernels) {
    const nat = k.native
      ? `${k.native.p50_us.toFixed(2)} / ${k.native.p95_us.toFixed(2)} / ${k.native.p99_us.toFixed(2)}`
      : "fallback (unloaded)";
    const js = `${k.jsTwin.p50_us.toFixed(2)} / ${k.jsTwin.p95_us.toFixed(2)} / ${k.jsTwin.p99_us.toFixed(2)}`;
    const sp = k.speedupP50x !== null ? `${k.speedupP50x.toFixed(2)}x` : "n/a";
    lines.push(`| ${k.bot} | ${k.kernel} | ${nat} | ${js} | ${sp} | ${k.mismatches} |`);
  }
  return lines.join("\n");
}

const isDirectRun = process.argv[1] && path.resolve(process.argv[1]) === path.resolve(__filename);
if (isDirectRun) {
  try {
    const opts = parseArgs(process.argv.slice(2));
    const report = await runRustNapiFleetBenchmark(opts);
    if (opts.json) {
      process.stdout.write(`${JSON.stringify(report, null, 2)}\n`);
    } else {
      process.stdout.write(`${formatTable(report)}\n`);
    }
    process.exitCode = report.ok ? 0 : 1;
  } catch (err) {
    process.stderr.write(`[benchmark_rust_napi_fleet] ${err instanceof Error ? err.message : String(err)}\n`);
    process.exitCode = err?.code === "LIVE_ARM_FORBIDDEN" ? 2 : 1;
  }
}
