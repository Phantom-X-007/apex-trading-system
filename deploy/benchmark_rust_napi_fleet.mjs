#!/usr/bin/env node
/**
 * APEX Wave 49 S2-A — End-to-End 11/11 Fleet Rust N-API Parity & Latency Benchmark (Pure Lane A).
 *
 * Exercises ALL 11/11 bots in the zero-capital fleet (10 standalone Lane A bots + `mev_bot/v3`
 * reference vector, 17 bot-kernel entries total):
 *   Core 13-kernel group (6 bots):
 *     1. `sui_mev_bot/deepbook_v3_prescreen.mjs`       -> `mc_sui_deepbook_clob_quote`
 *     2. `sol_jito_bot/native_speed_kernels.mjs`       -> `solana_cpmm_quote`, `solana_clmm_quote`,
 *                                                         `solana_dlmm_quote`, `solana_cycle_prescreen`,
 *                                                         `solana_optimal_cycle_borrow`, `eval_jito_ev_lamports`
 *     3. `meme_jito_bot/native_shield_kernel.mjs`      -> `eval_meme_shield_bitmask`
 *     4. `stablecoin_depeg_bot/psm_depeg_scanner.mjs`  -> `mc_curve_stableswap_quote`
 *     5. `univ4_fluid_bot/univ4_fluid_runner.mjs`      -> `mc_evm_v3_v4_quote`
 *     6. `mev_bot/v3` (reference vector, zero-dep)     -> `mc_evm_v3_v4_quote` (6 `PARITY_VECTORS`)
 *   `fleet_kernels/1` group (5 bots — PR #438 compatible, fail-closed auto-switch):
 *     7. `oracle_rebase_bot/native_fleet_kernel.mjs`   -> `mc_erc4626_pendle_quote`
 *     8. `keepers_evm/native_fleet_kernels.mjs`        -> `mc_erc4626_pendle_quote`, `mc_pga_nash_tip_wei`
 *     9. `evm_hidden_edges_bot/native_pga_kernel.mjs`  -> `mc_pga_nash_tip_wei`
 *    10. `pga_gas_optimizer/native_pga_kernel.mjs`     -> `mc_pga_nash_tip_wei`
 *    11. `hypercore_evm_arb/native_hypercore_kernel.mjs` -> `mc_hypercore_evm_arb_quote`
 *
 * Proves 0 bit-level mismatches across all vectors under BOTH default mode (native Release Rust
 * N-API where loaded, fail-closed exact JS BigInt twin otherwise) and `APEX_NAPI_DISABLE=1`, and
 * measures `process.hrtime.bigint()` p50 / p95 / p99 latencies in microseconds.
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
import {
  FLEET_KERNELS_CONTRACT as ORACLE_FK_CONTRACT,
  loadNativeFleetKernel as loadOracleFleetKernel,
  mcErc4626PendleQuoteTwin as oracleErc4626Twin,
  nativeFleetStatus as oracleFleetStatus,
  quoteErc4626Pendle as quoteOracleErc4626Pendle,
} from "../oracle_rebase_bot/native_fleet_kernel.mjs";
import {
  FLEET_KERNELS_CONTRACT as KEEPER_FK_CONTRACT,
  loadNativeKeeperKernels,
  mcErc4626PendleQuoteTwin as keeperErc4626Twin,
  mcPgaNashTipWeiTwin as keeperPgaTwin,
  nativeKeeperKernelsStatus,
  quoteKeeperVaultErc4626,
  solveKeeperPgaNashTipWei,
} from "../keepers_evm/native_fleet_kernels.mjs";
import {
  FLEET_KERNELS_CONTRACT as HIDDEN_FK_CONTRACT,
  loadNativePgaKernel as loadHiddenEdgePgaKernel,
  mcPgaNashTipWeiTwin as hiddenEdgePgaTwin,
  nativePgaKernelStatus as hiddenEdgePgaStatus,
  solveHiddenEdgePgaTipWei,
} from "../evm_hidden_edges_bot/native_pga_kernel.mjs";
import {
  FLEET_KERNELS_CONTRACT as PGA_FK_CONTRACT,
  loadNativePgaKernel as loadPgaOptimizerKernel,
  mcPgaNashTipWeiTwin as pgaOptimizerTwin,
  nativePgaKernelStatus as pgaOptimizerStatus,
  solvePgaNashTipWei,
} from "../pga_gas_optimizer/native_pga_kernel.mjs";
import {
  DEFAULT_HYPERCORE_PERP_FEE_PPM,
  FLEET_KERNELS_CONTRACT as HYPERCORE_FK_CONTRACT,
  loadNativeHypercoreKernel,
  mcHypercoreEvmArbQuoteTwin,
  nativeHypercoreKernelStatus,
  quoteHypercoreEvmArb,
} from "../hypercore_evm_arb/native_hypercore_kernel.mjs";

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
  "ORACLE_REBASE_LIVE_ARMED",
  "KEEPER_LIVE_ARMED",
  "HIDDEN_EDGES_LIVE_ARMED",
  "PGA_LIVE_ARMED",
  "HYPERCORE_ARB_LIVE_ARMED",
  "APEX_MEV_LIVE_ARMED",
]);

const Q64 = 1n << 64n;
const Q96 = 1n << 96n;
const WAD = 10n ** 18n;
const E18 = 10n ** 18n;
const U64_MAX = (1n << 64n) - 1n;
const I128_MAX = (1n << 127n) - 1n;
const MIN_SQRT_X64 = 4_295_048_016n;
const MAX_SQRT_X64 = 79_226_673_521_066_979_257_578_248_091n;
const FEE_DEN = 1_000_000n;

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

function checkRefusal(fn, errorClass) {
  try {
    fn();
    return false;
  } catch (err) {
    return err instanceof errorClass;
  }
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

  await loadDeepBookNativeKernel({ env: { ...env, APEX_NAPI_DISABLE: "1" }, force: true });
  const jsResults = vectors.map((v) => quoteDeepBookV3Clob(v.amountIn, v.pool));
  const jsPrescreen = prescreenDeepBookCandidate({ deepbookPool: { ...bidsPool, amountIn: 123_456n, minOutUnits: 100_000n } });
  const jsLatency = measureLatencyUs(() => quoteDeepBookV3Clob(123_456n, bidsPool), { iterations, warmup });

  let mismatches = 0;
  if (jsResults[0].amountOut !== 248_499n || jsResults[5].amountOut !== 0n || jsPrescreen.passed !== true) {
    mismatches += 1;
  }

  const st = await loadDeepBookNativeKernel({ env, force: true });
  const nativeLoaded = st.nativeLoaded === true;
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
    kernelGroup: "core_13",
    nativeLoaded,
    jsFallbackParityVerified: mismatches === 0,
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
    kernelGroup: "core_13",
    nativeLoaded,
    jsFallbackParityVerified: kernels.every((k) => k.mismatches === 0),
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

  let mismatches = 0;
  if (jsResults[0].passed !== true || jsResults[1].passed !== true || jsResults[2].passed !== false || jsResults[3].passed !== false) {
    mismatches += 1;
  }

  const st = await loadNativeShieldKernel({ env: baseEnv, force: true });
  const nativeLoaded = st.impl === "native" && st.nativeLoaded === true;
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
    kernelGroup: "core_13",
    nativeLoaded,
    jsFallbackParityVerified: mismatches === 0,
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

  const fixedNowMs = 1_795_996_800_000;
  const sampleCurveOpp = buildSampleScenarios(fixedNowMs).find((s) => s.routeKind === "CURVE_CLMM_ARB");
  const jsArb = evaluateCurveClmmArb(sampleCurveOpp, { curveQuoteHook: jsHook }, fixedNowMs);

  const benchVec = quoteVectors[0];
  const jsLatency = measureLatencyUs(() => jsHook.quote(benchVec.args), { iterations, warmup });

  let mismatches = 0;
  if (jsResults[0].dy <= 0n || jsResults[2].dy <= 0n) mismatches += 1;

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
    kernelGroup: "core_13",
    nativeLoaded,
    jsFallbackParityVerified: mismatches === 0,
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
  if (jsResults[0].amountOut <= 0n || jsResults[1].amountOut <= 0n) mismatches += 1;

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
    kernelGroup: "core_13",
    nativeLoaded,
    jsFallbackParityVerified: mismatches === 0,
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
// Shared Golden Vectors for `fleet_kernels/1` (Bots 6–10, PR #438 exact spec)
// -----------------------------------------------------------------------------

const ERC4626_GOLDEN_VECTORS = Object.freeze([
  {
    input: {
      total_assets: 1_000_000n,
      total_supply: 999_000n,
      decimals_offset: 3n,
      assets_in: 12_345n,
      shares_in: 12_345n,
      pendle: {
        pt_to_sy_rate_e18: (95n * E18) / 100n,
        sy_exchange_rate_e18: E18,
        expiry_ts: 15_768_000n,
        now_ts: 0n,
        reference_apr_bps: 800n,
      },
      oracle: {
        fast_price_e18: 2_010n * E18,
        fast_publish_ts: 1_700_000_000n,
        slow_price_e18: 2_000n * E18,
        slow_updated_ts: 1_699_999_000n,
        now_ts: 1_700_000_005n,
        max_fast_age_secs: 10n,
        max_slow_age_secs: 3_600n,
        cost_bps: 10n,
        min_edge_bps: 20n,
      },
    },
    expected: {
      preview_deposit: 12_344n,
      preview_mint: 12_346n,
      preview_withdraw: 12_345n,
      preview_redeem: 12_345n,
      assets_per_share_e18: 1_000_001_000_000_000_000n,
      pendle: {
        pt_to_asset_e18: 950_000_000_000_000_000n,
        seconds_to_expiry: 15_768_000n,
        discount_to_par_e18: 50_000_000_000_000_000n,
        discount_to_par_bps: 500n,
        implied_apr_bps: 1_052n,
        yield_spread_bps: 252n,
      },
      oracle: {
        gap_bps: 50n,
        conf_adjusted_gap_bps: 50n,
        edge_bps: 40n,
        direction: 1n,
        fast_age_secs: 5n,
        slow_age_secs: 1_005n,
        edge_ok: true,
      },
    },
  },
  {
    input: { total_assets: 0n, total_supply: 0n, assets_in: E18, shares_in: E18, pendle: null },
    expected: {
      preview_deposit: E18,
      preview_mint: E18,
      preview_withdraw: E18,
      preview_redeem: E18,
      assets_per_share_e18: E18,
      pendle: null,
      oracle: null,
    },
  },
  {
    input: {
      total_assets: "123456789012345678901234",
      total_supply: "120000000000000000000000000",
      decimals_offset: "6",
      assets_in: "999999999999999999",
      shares_in: "1000000000000000000000",
      pendle: {
        pt_to_sy_rate_e18: "920000000000000000",
        sy_exchange_rate_e18: "1100000000000000000",
        expiry_ts: "1800000000",
        now_ts: "1700000000",
        reference_apr_bps: "-50",
      },
      oracle: {
        fast_price_e18: "1990000000000000000000",
        fast_conf_e18: "4000000000000000000",
        fast_publish_ts: "1700000000",
        slow_price_e18: "2000000000000000000000",
        slow_updated_ts: "1699996400",
        now_ts: "1700000000",
        max_fast_age_secs: "5",
        max_slow_age_secs: "3600",
        min_edge_bps: "25",
      },
    },
    expected: null, // cross-checked across oracle_rebase_bot & keepers_evm twins
  },
]);

const ERC4626_REFUSAL_VECTORS = Object.freeze([
  { input: { total_assets: 10n, total_supply: 10n, decimals_offset: 19n }, errorClass: RangeError },
  {
    input: { total_assets: 10n, total_supply: 10n, pendle: { pt_to_sy_rate_e18: E18, sy_exchange_rate_e18: E18, expiry_ts: 100n, now_ts: 100n } },
    errorClass: RangeError,
  },
  { input: { total_assets: 1.5, total_supply: 10n }, errorClass: TypeError },
]);

const PGA_GOLDEN_VECTORS = Object.freeze([
  {
    args: [E18, E18 / 100n, 3n, 10_000n, 9_000n],
    expected: {
      tip_wei: 185_625_000_000_000_000n,
      net_ev_wei: 61_875_000_000_000_000n,
      should_bid: true,
      prize_wei: 990_000_000_000_000_000n,
      nash_tip_wei: 185_625_000_000_000_000n,
      tip_cap_wei: 900_000_000_000_000_000n,
      win_prob_bps: 2_500n,
      capped: false,
    },
  },
  {
    args: [1_000_000n, 100_000n, 0n, 5_000n, 5_000n],
    expected: {
      tip_wei: 0n,
      net_ev_wei: 450_000n,
      should_bid: true,
      prize_wei: 450_000n,
      nash_tip_wei: 0n,
      tip_cap_wei: 500_000n,
      win_prob_bps: 10_000n,
      capped: false,
    },
  },
  {
    args: [1_000_000_000n, 0n, 1n, 10_000n, 100n],
    expected: {
      tip_wei: 10_000_000n,
      net_ev_wei: 28_461_538n,
      should_bid: true,
      prize_wei: 1_000_000_000n,
      nash_tip_wei: 250_000_000n,
      tip_cap_wei: 10_000_000n,
      win_prob_bps: 384n,
      capped: true,
    },
  },
  {
    args: [100n, 1_001n, 5n, 5_000n, 9_000n],
    expected: {
      tip_wei: 0n,
      net_ev_wei: -451n,
      should_bid: false,
      prize_wei: 0n,
      nash_tip_wei: 0n,
      tip_cap_wei: 90n,
      win_prob_bps: 0n,
      capped: false,
    },
  },
  {
    args: [I128_MAX, 0n, 10_000n, 10_000n, 10_000n],
    expected: null, // cross-checked across all 3 PGA bots
  },
  {
    args: ["1000000000000000000", "0", "1", "7500", "5000"],
    expected: null,
  },
]);

const PGA_REFUSAL_VECTORS = Object.freeze([
  { args: [E18, 0n, 1n, 10_001n, 5_000n], errorClass: RangeError },
  { args: [I128_MAX + 1n, 0n, 1n, 10_000n, 5_000n], errorClass: RangeError },
  { args: [1e18, 0n, 1n, 10_000n, 5_000n], errorClass: TypeError },
]);

function makeHyperArb(over = {}) {
  return {
    size_e18: 1_000n * E18,
    core_px_e18: 25n * E18 + E18 / 10n,
    evm_px_e18: 25n * E18,
    buy_on_evm: true,
    core_fee_ppm: DEFAULT_HYPERCORE_PERP_FEE_PPM, // 450 ppm = 4.5 bp
    slippage_bps: 5n,
    gas_cost_wei: 600_000_000_000_000n,
    hype_px_e18: 25n * E18,
    min_profit_usd_e6: 5_000_000n,
    now_ms: 1_700_000_000_500n,
    core_quote_ms: 1_700_000_000_400n,
    evm_quote_ms: 1_700_000_000_300n,
    hype_px_ms: 1_700_000_000_000n,
    max_quote_age_ms: 1_000n,
    ...over,
  };
}

const HYPERCORE_GOLDEN_VECTORS = Object.freeze([
  {
    input: makeHyperArb(),
    expected: {
      buy_px_e18: 25_012_500_000_000_000_000n,
      sell_px_e18: 25_087_450_000_000_000_000n,
      buy_notional_usd_e6: 25_012_500_000n,
      sell_notional_usd_e6: 25_087_450_000n,
      fees_usd_e6: 11_289_353n,
      gas_usd_e6: 15_000n,
      gross_pnl_usd_e6: 74_950_000n,
      net_ev_usd_e6: 63_645_647n,
      basis_bps: 40n,
      edge_bps: 25n,
      profitable: true,
    },
  },
  {
    input: makeHyperArb({ buy_on_evm: false }),
    expected: null,
  },
  {
    input: makeHyperArb({
      size_e18: "123456789000000000000",
      core_px_e18: "38912345678901234567",
      evm_px_e18: "39012345678901234567",
      buy_on_evm: false,
      core_fee_ppm: "405",
      evm_fee_ppm: "3000",
      slippage_bps: "3",
      gas_cost_wei: "12345678901234567",
      min_profit_usd_e6: "0",
    }),
    expected: null,
  },
]);

const HYPERCORE_REFUSAL_VECTORS = Object.freeze([
  { input: makeHyperArb({ hype_px_ms: 1_700_000_000_500n - 1_001n }), errorClass: RangeError },
  { input: makeHyperArb({ evm_quote_ms: 1_700_000_000_501n }), errorClass: RangeError },
  { input: makeHyperArb({ size_e18: 0n }), errorClass: RangeError },
  { input: makeHyperArb({ core_px_e18: 25.1 }), errorClass: TypeError },
]);

// -----------------------------------------------------------------------------
// Bot 6: oracle_rebase_bot (`mc_erc4626_pendle_quote`)
// -----------------------------------------------------------------------------
async function benchmarkOracleRebase({ env, iterations, warmup }) {
  const baseEnv = { ...env, ORACLE_REBASE_LIVE_ARMED: "0" };
  const disStatus = await loadOracleFleetKernel({ env: { ...baseEnv, APEX_NAPI_DISABLE: "1" }, force: true });
  let mismatches = disStatus.reason === "NAPI_DISABLED" && disStatus.nativeLoaded === false ? 0 : 1;

  const jsResults = ERC4626_GOLDEN_VECTORS.map((v) => quoteOracleErc4626Pendle(v.input));
  for (let i = 0; i < ERC4626_GOLDEN_VECTORS.length; i += 1) {
    const v = ERC4626_GOLDEN_VECTORS[i];
    if (jsResults[i].engine !== "js_twin") mismatches += 1;
    if (v.expected && canonicalExact(jsResults[i], ["engine"]) !== canonicalExact(v.expected)) {
      mismatches += 1;
    }
    if (canonicalExact(jsResults[i], ["engine"]) !== canonicalExact(keeperErc4626Twin(v.input))) {
      mismatches += 1;
    }
  }
  for (const rv of ERC4626_REFUSAL_VECTORS) {
    if (!checkRefusal(() => quoteOracleErc4626Pendle(rv.input), rv.errorClass)) mismatches += 1;
  }

  const jsLatency = measureLatencyUs(() => quoteOracleErc4626Pendle(ERC4626_GOLDEN_VECTORS[0].input), { iterations, warmup });

  const st = await loadOracleFleetKernel({ env: baseEnv, force: true });
  const nativeLoaded = st.nativeLoaded === true;
  let nativeLatency = null;

  if (nativeLoaded) {
    for (let i = 0; i < ERC4626_GOLDEN_VECTORS.length; i += 1) {
      const nr = quoteOracleErc4626Pendle(ERC4626_GOLDEN_VECTORS[i].input);
      if (nr.engine !== "rust_napi") mismatches += 1;
      if (canonicalExact(nr, ["engine", "parityChecked", "parityMismatch"]) !== canonicalExact(jsResults[i], ["engine"])) {
        mismatches += 1;
      }
    }
    for (const rv of ERC4626_REFUSAL_VECTORS) {
      if (!checkRefusal(() => quoteOracleErc4626Pendle(rv.input), rv.errorClass)) mismatches += 1;
    }
    nativeLatency = measureLatencyUs(() => quoteOracleErc4626Pendle(ERC4626_GOLDEN_VECTORS[0].input), { iterations, warmup });
  }

  return {
    bot: "oracle_rebase_bot",
    kernelGroup: "fleet_kernels_1",
    nativeLoaded,
    jsFallbackParityVerified: mismatches === 0,
    loadReason: oracleFleetStatus().loadReason,
    kernels: [
      makeBenchSummary({
        bot: "oracle_rebase_bot",
        kernel: "mc_erc4626_pendle_quote",
        vectorsChecked: ERC4626_GOLDEN_VECTORS.length + ERC4626_REFUSAL_VECTORS.length,
        mismatches,
        nativeLoaded,
        nativeLatency,
        jsLatency,
      }),
    ],
  };
}

// -----------------------------------------------------------------------------
// Bot 7: keepers_evm (`mc_erc4626_pendle_quote` + `mc_pga_nash_tip_wei`)
// -----------------------------------------------------------------------------
async function benchmarkKeepersEvm({ env, iterations, warmup }) {
  const baseEnv = { ...env, KEEPER_LIVE_ARMED: "0" };
  const disStatus = await loadNativeKeeperKernels({ env: { ...baseEnv, APEX_NAPI_DISABLE: "1" }, force: true });
  let ercMismatches = disStatus.reason === "NAPI_DISABLED" && disStatus.nativeLoaded === false ? 0 : 1;
  let pgaMismatches = disStatus.reason === "NAPI_DISABLED" && disStatus.nativeLoaded === false ? 0 : 1;
  if (KEEPER_FK_CONTRACT !== ORACLE_FK_CONTRACT) ercMismatches += 1;

  const jsErc = ERC4626_GOLDEN_VECTORS.map((v) => quoteKeeperVaultErc4626(v.input));
  for (let i = 0; i < ERC4626_GOLDEN_VECTORS.length; i += 1) {
    const v = ERC4626_GOLDEN_VECTORS[i];
    if (jsErc[i].engine !== "js_twin") ercMismatches += 1;
    if (v.expected && canonicalExact(jsErc[i], ["engine"]) !== canonicalExact(v.expected)) ercMismatches += 1;
    if (canonicalExact(jsErc[i], ["engine"]) !== canonicalExact(oracleErc4626Twin(v.input))) ercMismatches += 1;
  }
  for (const rv of ERC4626_REFUSAL_VECTORS) {
    if (!checkRefusal(() => quoteKeeperVaultErc4626(rv.input), rv.errorClass)) ercMismatches += 1;
  }

  const jsPga = PGA_GOLDEN_VECTORS.map((v) => solveKeeperPgaNashTipWei(...v.args));
  for (let i = 0; i < PGA_GOLDEN_VECTORS.length; i += 1) {
    const v = PGA_GOLDEN_VECTORS[i];
    if (jsPga[i].engine !== "js_twin") pgaMismatches += 1;
    if (v.expected && canonicalExact(jsPga[i], ["engine"]) !== canonicalExact(v.expected)) pgaMismatches += 1;
    if (canonicalExact(jsPga[i], ["engine"]) !== canonicalExact(pgaOptimizerTwin(...v.args))) pgaMismatches += 1;
  }
  for (const rv of PGA_REFUSAL_VECTORS) {
    if (!checkRefusal(() => solveKeeperPgaNashTipWei(...rv.args), rv.errorClass)) pgaMismatches += 1;
  }

  const jsErcLatency = measureLatencyUs(() => quoteKeeperVaultErc4626(ERC4626_GOLDEN_VECTORS[0].input), { iterations, warmup });
  const jsPgaLatency = measureLatencyUs(() => solveKeeperPgaNashTipWei(...PGA_GOLDEN_VECTORS[0].args), { iterations, warmup });

  const st = await loadNativeKeeperKernels({ env: baseEnv, force: true });
  const nativeLoaded = st.nativeLoaded === true;
  let nativeErcLatency = null;
  let nativePgaLatency = null;

  if (nativeLoaded) {
    for (let i = 0; i < ERC4626_GOLDEN_VECTORS.length; i += 1) {
      const nr = quoteKeeperVaultErc4626(ERC4626_GOLDEN_VECTORS[i].input);
      if (nr.engine !== "rust_napi") ercMismatches += 1;
      if (canonicalExact(nr, ["engine", "parityChecked", "parityMismatch"]) !== canonicalExact(jsErc[i], ["engine"])) {
        ercMismatches += 1;
      }
    }
    for (const rv of ERC4626_REFUSAL_VECTORS) {
      if (!checkRefusal(() => quoteKeeperVaultErc4626(rv.input), rv.errorClass)) ercMismatches += 1;
    }
    for (let i = 0; i < PGA_GOLDEN_VECTORS.length; i += 1) {
      const nr = solveKeeperPgaNashTipWei(...PGA_GOLDEN_VECTORS[i].args);
      if (nr.engine !== "rust_napi") pgaMismatches += 1;
      if (canonicalExact(nr, ["engine", "parityChecked", "parityMismatch"]) !== canonicalExact(jsPga[i], ["engine"])) {
        pgaMismatches += 1;
      }
    }
    for (const rv of PGA_REFUSAL_VECTORS) {
      if (!checkRefusal(() => solveKeeperPgaNashTipWei(...rv.args), rv.errorClass)) pgaMismatches += 1;
    }
    nativeErcLatency = measureLatencyUs(() => quoteKeeperVaultErc4626(ERC4626_GOLDEN_VECTORS[0].input), { iterations, warmup });
    nativePgaLatency = measureLatencyUs(() => solveKeeperPgaNashTipWei(...PGA_GOLDEN_VECTORS[0].args), { iterations, warmup });
  }

  return {
    bot: "keepers_evm",
    kernelGroup: "fleet_kernels_1",
    nativeLoaded,
    jsFallbackParityVerified: ercMismatches === 0 && pgaMismatches === 0,
    loadReason: nativeKeeperKernelsStatus().loadReason,
    kernels: [
      makeBenchSummary({
        bot: "keepers_evm",
        kernel: "mc_erc4626_pendle_quote",
        vectorsChecked: ERC4626_GOLDEN_VECTORS.length + ERC4626_REFUSAL_VECTORS.length,
        mismatches: ercMismatches,
        nativeLoaded,
        nativeLatency: nativeErcLatency,
        jsLatency: jsErcLatency,
      }),
      makeBenchSummary({
        bot: "keepers_evm",
        kernel: "mc_pga_nash_tip_wei",
        vectorsChecked: PGA_GOLDEN_VECTORS.length + PGA_REFUSAL_VECTORS.length,
        mismatches: pgaMismatches,
        nativeLoaded,
        nativeLatency: nativePgaLatency,
        jsLatency: jsPgaLatency,
      }),
    ],
  };
}

// -----------------------------------------------------------------------------
// Bot 8: evm_hidden_edges_bot (`mc_pga_nash_tip_wei`)
// -----------------------------------------------------------------------------
async function benchmarkHiddenEdges({ env, iterations, warmup }) {
  const baseEnv = { ...env, HIDDEN_EDGES_LIVE_ARMED: "0" };
  const disStatus = await loadHiddenEdgePgaKernel({ env: { ...baseEnv, APEX_NAPI_DISABLE: "1" }, force: true });
  let mismatches = disStatus.reason === "NAPI_DISABLED" && disStatus.nativeLoaded === false ? 0 : 1;
  if (HIDDEN_FK_CONTRACT !== PGA_FK_CONTRACT) mismatches += 1;

  const jsResults = PGA_GOLDEN_VECTORS.map((v) => solveHiddenEdgePgaTipWei(...v.args));
  for (let i = 0; i < PGA_GOLDEN_VECTORS.length; i += 1) {
    const v = PGA_GOLDEN_VECTORS[i];
    if (jsResults[i].engine !== "js_twin") mismatches += 1;
    if (v.expected && canonicalExact(jsResults[i], ["engine"]) !== canonicalExact(v.expected)) mismatches += 1;
    if (canonicalExact(jsResults[i], ["engine"]) !== canonicalExact(keeperPgaTwin(...v.args))) mismatches += 1;
  }
  for (const rv of PGA_REFUSAL_VECTORS) {
    if (!checkRefusal(() => solveHiddenEdgePgaTipWei(...rv.args), rv.errorClass)) mismatches += 1;
  }

  const jsLatency = measureLatencyUs(() => solveHiddenEdgePgaTipWei(...PGA_GOLDEN_VECTORS[0].args), { iterations, warmup });

  const st = await loadHiddenEdgePgaKernel({ env: baseEnv, force: true });
  const nativeLoaded = st.nativeLoaded === true;
  let nativeLatency = null;

  if (nativeLoaded) {
    for (let i = 0; i < PGA_GOLDEN_VECTORS.length; i += 1) {
      const nr = solveHiddenEdgePgaTipWei(...PGA_GOLDEN_VECTORS[i].args);
      if (nr.engine !== "rust_napi") mismatches += 1;
      if (canonicalExact(nr, ["engine", "parityChecked", "parityMismatch"]) !== canonicalExact(jsResults[i], ["engine"])) {
        mismatches += 1;
      }
    }
    for (const rv of PGA_REFUSAL_VECTORS) {
      if (!checkRefusal(() => solveHiddenEdgePgaTipWei(...rv.args), rv.errorClass)) mismatches += 1;
    }
    nativeLatency = measureLatencyUs(() => solveHiddenEdgePgaTipWei(...PGA_GOLDEN_VECTORS[0].args), { iterations, warmup });
  }

  return {
    bot: "evm_hidden_edges_bot",
    kernelGroup: "fleet_kernels_1",
    nativeLoaded,
    jsFallbackParityVerified: mismatches === 0,
    loadReason: hiddenEdgePgaStatus().loadReason,
    kernels: [
      makeBenchSummary({
        bot: "evm_hidden_edges_bot",
        kernel: "mc_pga_nash_tip_wei",
        vectorsChecked: PGA_GOLDEN_VECTORS.length + PGA_REFUSAL_VECTORS.length,
        mismatches,
        nativeLoaded,
        nativeLatency,
        jsLatency,
      }),
    ],
  };
}

// -----------------------------------------------------------------------------
// Bot 9: pga_gas_optimizer (`mc_pga_nash_tip_wei`)
// -----------------------------------------------------------------------------
async function benchmarkPgaOptimizer({ env, iterations, warmup }) {
  const baseEnv = { ...env, PGA_LIVE_ARMED: "0" };
  const disStatus = await loadPgaOptimizerKernel({ env: { ...baseEnv, APEX_NAPI_DISABLE: "1" }, force: true });
  let mismatches = disStatus.reason === "NAPI_DISABLED" && disStatus.nativeLoaded === false ? 0 : 1;

  const jsResults = PGA_GOLDEN_VECTORS.map((v) => solvePgaNashTipWei(...v.args));
  for (let i = 0; i < PGA_GOLDEN_VECTORS.length; i += 1) {
    const v = PGA_GOLDEN_VECTORS[i];
    if (jsResults[i].engine !== "js_twin") mismatches += 1;
    if (v.expected && canonicalExact(jsResults[i], ["engine"]) !== canonicalExact(v.expected)) mismatches += 1;
    if (canonicalExact(jsResults[i], ["engine"]) !== canonicalExact(hiddenEdgePgaTwin(...v.args))) mismatches += 1;
  }
  for (const rv of PGA_REFUSAL_VECTORS) {
    if (!checkRefusal(() => solvePgaNashTipWei(...rv.args), rv.errorClass)) mismatches += 1;
  }

  const jsLatency = measureLatencyUs(() => solvePgaNashTipWei(...PGA_GOLDEN_VECTORS[0].args), { iterations, warmup });

  const st = await loadPgaOptimizerKernel({ env: baseEnv, force: true });
  const nativeLoaded = st.nativeLoaded === true;
  let nativeLatency = null;

  if (nativeLoaded) {
    for (let i = 0; i < PGA_GOLDEN_VECTORS.length; i += 1) {
      const nr = solvePgaNashTipWei(...PGA_GOLDEN_VECTORS[i].args);
      if (nr.engine !== "rust_napi") mismatches += 1;
      if (canonicalExact(nr, ["engine", "parityChecked", "parityMismatch"]) !== canonicalExact(jsResults[i], ["engine"])) {
        mismatches += 1;
      }
    }
    for (const rv of PGA_REFUSAL_VECTORS) {
      if (!checkRefusal(() => solvePgaNashTipWei(...rv.args), rv.errorClass)) mismatches += 1;
    }
    nativeLatency = measureLatencyUs(() => solvePgaNashTipWei(...PGA_GOLDEN_VECTORS[0].args), { iterations, warmup });
  }

  return {
    bot: "pga_gas_optimizer",
    kernelGroup: "fleet_kernels_1",
    nativeLoaded,
    jsFallbackParityVerified: mismatches === 0,
    loadReason: pgaOptimizerStatus().loadReason,
    kernels: [
      makeBenchSummary({
        bot: "pga_gas_optimizer",
        kernel: "mc_pga_nash_tip_wei",
        vectorsChecked: PGA_GOLDEN_VECTORS.length + PGA_REFUSAL_VECTORS.length,
        mismatches,
        nativeLoaded,
        nativeLatency,
        jsLatency,
      }),
    ],
  };
}

// -----------------------------------------------------------------------------
// Bot 10: hypercore_evm_arb (`mc_hypercore_evm_arb_quote`)
// -----------------------------------------------------------------------------
async function benchmarkHypercoreEvmArb({ env, iterations, warmup }) {
  const baseEnv = { ...env, HYPERCORE_ARB_LIVE_ARMED: "0" };
  const disStatus = await loadNativeHypercoreKernel({ env: { ...baseEnv, APEX_NAPI_DISABLE: "1" }, force: true });
  let mismatches = disStatus.reason === "NAPI_DISABLED" && disStatus.nativeLoaded === false ? 0 : 1;
  if (HYPERCORE_FK_CONTRACT !== ORACLE_FK_CONTRACT) mismatches += 1;

  const jsResults = HYPERCORE_GOLDEN_VECTORS.map((v) => quoteHypercoreEvmArb(v.input));
  for (let i = 0; i < HYPERCORE_GOLDEN_VECTORS.length; i += 1) {
    const v = HYPERCORE_GOLDEN_VECTORS[i];
    if (jsResults[i].engine !== "js_twin") mismatches += 1;
    if (v.expected && canonicalExact(jsResults[i], ["engine"]) !== canonicalExact(v.expected)) mismatches += 1;
    if (canonicalExact(jsResults[i], ["engine"]) !== canonicalExact(mcHypercoreEvmArbQuoteTwin(v.input))) mismatches += 1;
  }
  if (jsResults[1].profitable !== false || jsResults[1].net_ev_usd_e6 >= 0n) mismatches += 1;
  for (const rv of HYPERCORE_REFUSAL_VECTORS) {
    if (!checkRefusal(() => quoteHypercoreEvmArb(rv.input), rv.errorClass)) mismatches += 1;
  }

  const jsLatency = measureLatencyUs(() => quoteHypercoreEvmArb(HYPERCORE_GOLDEN_VECTORS[0].input), { iterations, warmup });

  const st = await loadNativeHypercoreKernel({ env: baseEnv, force: true });
  const nativeLoaded = st.nativeLoaded === true;
  let nativeLatency = null;

  if (nativeLoaded) {
    for (let i = 0; i < HYPERCORE_GOLDEN_VECTORS.length; i += 1) {
      const nr = quoteHypercoreEvmArb(HYPERCORE_GOLDEN_VECTORS[i].input);
      if (nr.engine !== "rust_napi") mismatches += 1;
      if (canonicalExact(nr, ["engine", "parityChecked", "parityMismatch"]) !== canonicalExact(jsResults[i], ["engine"])) {
        mismatches += 1;
      }
    }
    for (const rv of HYPERCORE_REFUSAL_VECTORS) {
      if (!checkRefusal(() => quoteHypercoreEvmArb(rv.input), rv.errorClass)) mismatches += 1;
    }
    nativeLatency = measureLatencyUs(() => quoteHypercoreEvmArb(HYPERCORE_GOLDEN_VECTORS[0].input), { iterations, warmup });
  }

  return {
    bot: "hypercore_evm_arb",
    kernelGroup: "fleet_kernels_1",
    nativeLoaded,
    jsFallbackParityVerified: mismatches === 0,
    loadReason: nativeHypercoreKernelStatus().loadReason,
    kernels: [
      makeBenchSummary({
        bot: "hypercore_evm_arb",
        kernel: "mc_hypercore_evm_arb_quote",
        vectorsChecked: HYPERCORE_GOLDEN_VECTORS.length + HYPERCORE_REFUSAL_VECTORS.length,
        mismatches,
        nativeLoaded,
        nativeLatency,
        jsLatency,
      }),
    ],
  };
}

// -----------------------------------------------------------------------------
// Bot 11: mev_bot/v3 reference vector (`mc_evm_v3_v4_quote` vs exact SqrtPriceMath)
// Mirrors `mev_bot/v3/v3_local_sizer.mjs::PARITY_VECTORS` with ZERO external deps!
// -----------------------------------------------------------------------------
const MEV_V3_PARITY_VECTORS = Object.freeze([
  { sqrtPriceX96: Q96, liquidity: 10n ** 18n, feePpm: 500, zeroForOne: true, amount: 10n ** 17n },
  { sqrtPriceX96: Q96, liquidity: 10n ** 18n, feePpm: 500, zeroForOne: false, amount: 10n ** 17n },
  { sqrtPriceX96: Q96, liquidity: 10n ** 18n, feePpm: 3000, zeroForOne: true, amount: 12_345_678_901_234n },
  { sqrtPriceX96: 79228162514264337593543950336n * 3n, liquidity: 7n * 10n ** 21n, feePpm: 100, zeroForOne: false, amount: 5n * 10n ** 18n },
  { sqrtPriceX96: 1_771_595_571_142_957_166_518_320_255_467_520n, liquidity: 4_200_000_000_000_000n, feePpm: 10_000, zeroForOne: true, amount: 99_999n },
  { sqrtPriceX96: 3_543_191_142_285_914_205_922_034n, liquidity: 123_456_789_012_345_678n, feePpm: 2_900, zeroForOne: false, amount: 1_000_000n },
]);

function mulDivUpV3(a, b, d) {
  const p = a * b;
  return p % d === 0n ? p / d : p / d + 1n;
}

function mevV3SwapExactInRef({ sqrtPriceX96, liquidity, feePpm, zeroForOne, amountIn }) {
  const lessFee = (amountIn * (FEE_DEN - BigInt(feePpm))) / FEE_DEN;
  let next;
  if (zeroForOne) {
    const num1 = liquidity << 96n;
    next = mulDivUpV3(num1, sqrtPriceX96, num1 + lessFee * sqrtPriceX96);
  } else {
    next = sqrtPriceX96 + (lessFee << 96n) / liquidity;
  }
  const [a, b] = next <= sqrtPriceX96 ? [next, sqrtPriceX96] : [sqrtPriceX96, next];
  const amountOut = zeroForOne ? (liquidity * (b - a)) / Q96 : ((liquidity << 96n) * (b - a)) / b / a;
  return { ok: true, amountOut, sqrtAfter: next };
}

async function benchmarkMevBotV3({ env, iterations, warmup }) {
  const baseEnv = { ...env, APEX_MEV_LIVE_ARMED: "0", UNIV4_FLUID_LIVE_ARMED: "0" };
  const jsHook = createEvmV3V4QuoteHook({ env: { ...baseEnv, APEX_NAPI_DISABLE: "1" } });
  const nativeHook = createEvmV3V4QuoteHook({ env: baseEnv });
  const nativeLoaded = nativeHook.nativeLoaded === true;

  const toPool = (v) => ({
    sqrt_price_x96: v.sqrtPriceX96,
    liquidity: v.liquidity,
    ticks: [],
    zero_for_one: v.zeroForOne,
    fee_ppm: BigInt(v.feePpm),
    hook_fee_ppm: 0n,
    sqrt_price_limit_x96: v.zeroForOne ? MC_MIN_SQRT_PRICE_X96 : MC_MAX_SQRT_PRICE_X96,
  });

  const refResults = MEV_V3_PARITY_VECTORS.map((v) =>
    mevV3SwapExactInRef({
      sqrtPriceX96: v.sqrtPriceX96,
      liquidity: v.liquidity,
      feePpm: v.feePpm,
      zeroForOne: v.zeroForOne,
      amountIn: v.amount,
    }),
  );

  let mismatches = 0;
  const jsResults = MEV_V3_PARITY_VECTORS.map((v, idx) => {
    const q = jsHook.quotePool(v.amount, toPool(v));
    if (q.amountOut !== refResults[idx].amountOut || q.sqrtPriceEndX96 !== refResults[idx].sqrtAfter || q.exhausted !== false) {
      mismatches += 1;
    }
    return q;
  });

  const firstVec = MEV_V3_PARITY_VECTORS[0];
  const firstPool = toPool(firstVec);
  const jsLatency = measureLatencyUs(() => jsHook.quotePool(firstVec.amount, firstPool), { iterations, warmup });

  let nativeLatency = null;
  if (nativeLoaded) {
    for (let i = 0; i < MEV_V3_PARITY_VECTORS.length; i += 1) {
      const v = MEV_V3_PARITY_VECTORS[i];
      const nr = nativeHook.quotePool(v.amount, toPool(v));
      if (nr.engine !== "rust_napi") mismatches += 1;
      if (
        nr.amountOut !== refResults[i].amountOut ||
        nr.sqrtPriceEndX96 !== refResults[i].sqrtAfter ||
        canonicalExact(nr, ["engine"]) !== canonicalExact(jsResults[i], ["engine"])
      ) {
        mismatches += 1;
      }
    }
    nativeLatency = measureLatencyUs(() => nativeHook.quotePool(firstVec.amount, firstPool), { iterations, warmup });
  }

  return {
    bot: "mev_bot/v3",
    kernelGroup: "core_13",
    nativeLoaded,
    jsFallbackParityVerified: mismatches === 0,
    loadReason: nativeHook.loadReason,
    kernels: [
      makeBenchSummary({
        bot: "mev_bot/v3",
        kernel: "mc_evm_v3_v4_quote",
        vectorsChecked: MEV_V3_PARITY_VECTORS.length,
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
    await benchmarkOracleRebase({ env, iterations: safeIters, warmup: safeWarmup }),
    await benchmarkKeepersEvm({ env, iterations: safeIters, warmup: safeWarmup }),
    await benchmarkHiddenEdges({ env, iterations: safeIters, warmup: safeWarmup }),
    await benchmarkPgaOptimizer({ env, iterations: safeIters, warmup: safeWarmup }),
    await benchmarkHypercoreEvmArb({ env, iterations: safeIters, warmup: safeWarmup }),
    await benchmarkMevBotV3({ env, iterations: safeIters, warmup: safeWarmup }),
  ];

  const kernels = bots.flatMap((b) => b.kernels);
  const totalVectors = kernels.reduce((acc, k) => acc + k.vectorsChecked, 0);
  const totalMismatches = kernels.reduce((acc, k) => acc + k.mismatches, 0);
  const botsNativeLoaded = bots.filter((b) => b.nativeLoaded).length;
  const jsFallbackParityVerified = bots.filter((b) => b.jsFallbackParityVerified).length;
  const allBotsNativeLoaded = botsNativeLoaded === bots.length;

  // Consistency check per kernel contract family:
  // - core_13 group (6 bots) must agree (all 6 or 0 nativeLoaded)
  // - fleet_kernels_1 group (5 bots) must agree (all 5 or 0 nativeLoaded)
  const core13 = bots.filter((b) => b.kernelGroup === "core_13");
  const core13Native = core13.filter((b) => b.nativeLoaded).length;
  const fk1 = bots.filter((b) => b.kernelGroup === "fleet_kernels_1");
  const fk1Native = fk1.filter((b) => b.nativeLoaded).length;
  const consistentLoadState =
    (core13Native === 0 || core13Native === core13.length) &&
    (fk1Native === 0 || fk1Native === fk1.length);

  const mode = allBotsNativeLoaded
    ? "native_vs_js_parity"
    : botsNativeLoaded === 0
      ? "js_twin_fallback_only"
      : "mixed_native_and_js_fallback";

  const ok =
    totalMismatches === 0 &&
    jsFallbackParityVerified === bots.length &&
    consistentLoadState &&
    (!requireNative || allBotsNativeLoaded);

  return {
    schema: SCHEMA,
    ok,
    mode,
    disarmedOnly: true,
    nodeVersion: process.version,
    platform: `${process.platform}-${process.arch}`,
    iterations: safeIters,
    warmup: safeWarmup,
    summary: {
      botsTotal: bots.length,
      botsNativeLoaded,
      native_loaded: botsNativeLoaded,
      js_fallback_parity_verified: jsFallbackParityVerified,
      jsFallbackParityVerified,
      allBotsNativeLoaded,
      core13NativeLoaded: core13Native,
      fleetKernels1NativeLoaded: fk1Native,
      kernelsTotal: kernels.length,
      totalVectorsChecked: totalVectors,
      totalMismatches,
    },
    bots: bots.map((b) => ({
      bot: b.bot,
      kernelGroup: b.kernelGroup,
      nativeLoaded: b.nativeLoaded,
      jsFallbackParityVerified: b.jsFallbackParityVerified,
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
    `APEX Rust N-API 11/11 Fleet Benchmark (${report.mode}, node ${report.nodeVersion}, ${report.platform})`,
    `Bots native_loaded: ${report.summary.native_loaded}/${report.summary.botsTotal} | js_fallback_parity_verified: ${report.summary.js_fallback_parity_verified}/${report.summary.botsTotal} | Kernels: ${report.summary.kernelsTotal} | Vectors: ${report.summary.totalVectorsChecked} | Mismatches: ${report.summary.totalMismatches}`,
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
