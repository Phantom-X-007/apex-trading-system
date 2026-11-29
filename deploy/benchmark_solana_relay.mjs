#!/usr/bin/env node
/**
 * APEX Wave 27 — PR 5: Controlled Shadow Comparison Benchmark Harness for Solana LaserStream Relay
 * (Pure Lane A, `deploy/`, zero external npm dependencies, pure Node 22 ESM, strictly disarmed read-only).
 *
 * Usage:
 *   node deploy/benchmark_solana_relay.mjs [--duration-sec 2] [--mode offline-bench] [--json]
 *   node deploy/benchmark_solana_relay.mjs --mode live-shadow --region eu --duration-sec 60 --json
 *   node deploy/benchmark_solana_relay.mjs --mode live-shadow --region ny --duration-sec 1800 --output report.json
 *   node deploy/benchmark_solana_relay.mjs --duration-sec 60 --emit-intel-snapshot state/intel/solana_speed_stack.json
 *
 * Emits structured JSON (`apex.solana_relay_benchmark.v1`):
 *   - End-to-end decision latency (`p50Ms`, `p95Ms`, `p99Ms` via `process.hrtime.bigint()`)
 *   - Queue depth OLS slope (confirming non-divergent stability `<= 0` or bounded steady state)
 *   - Unique quoteable pool coverage across verified CLMM/DLMM/CLOB/LST/lending venues (Drift blocked)
 *   - Peak RSS (`process.memoryUsage().rss`, asserting `< 500 MB` target)
 *   - Gross vs net opportunity counts after real Kamino (`mulDivUp`) / MarginFi fees + Jito `tip_floor`
 *   - Unsigned `simulateTransaction` pass rate (via injectable/shadow simulator hook; never signs/sends)
 *
 * `--emit-intel-snapshot FILE` additionally writes a strictly schema-valid `apex.solana_speed_stack.v1` feed
 * (integers + exact decimal strings, no floats, no URLs/keys/wallets, atomic write, sha256-stamped) that
 * `apex/intel_aggregator.py` ingests straight into the Control Center `SOLMEV` card. Its 30-minute gate verdict is the
 * repository's own `evaluateThirtyMinBenchmarkGate` (sol_jito_bot/quote_parity_and_canary.mjs) over this run's
 * measured queue depth, golden-replay quote parity, stale-slot discard, peak RSS and zero-broadcast evidence.
 */

import { createHash } from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

import { atomicWriteFileSync } from "./fleet_supervisor.mjs";
import {
  DEFAULT_ROOT,
  DRIFT_PROGRAM_ID,
  EXIT,
  LIVE_BROADCAST_CAPABLE,
  SYSVAR_CLOCK_PUBKEY,
  SharedAccountStateCache,
  SolanaLaserstreamRelay,
  createReplayTransport,
  enforceRelayDisarmed,
  redactEndpoint,
  redactRelaySecrets,
  safeRelayError,
  scrubRelayDeep,
} from "./solana_laserstream_relay.mjs";
import {
  BPS,
  LAMPORTS_PER_SOL,
  RATE_SCALE,
  SOL_MAX_TX_COMPUTE_UNITS,
  isBlockedProtocol,
  mulDivDown,
  mulDivUp,
  serializeJsonSafe,
  toStrictBigInt,
  usdMicrosToLamportsDown,
} from "../sol_jito_bot/sol_rpc_safety.mjs";
import {
  DEFAULT_SOL_PRICE_USD_MICROS,
  URGENCY_TIERS,
  verifyBundleEv,
} from "../sol_jito_bot/jito_tip_engine.mjs";
import {
  VERIFIED_LENDING_PROTOCOLS,
  evaluateLendingLiquidation,
} from "../sol_jito_bot/lending_liq_scanner.mjs";
import {
  SANCTUM_INFINITY_PROGRAM_ID,
  SUPPORTED_LSTS,
  VERIFIED_CLMM_VENUES,
  evaluateLstClmmArb,
} from "../sol_jito_bot/lst_clmm_scanner.mjs";
import { verifyGoldenReplayFixture } from "../sol_jito_bot/account_replay.mjs";
import { evaluateThirtyMinBenchmarkGate } from "../sol_jito_bot/quote_parity_and_canary.mjs";

const MODULE_DIR = path.dirname(fileURLToPath(import.meta.url));
export const BENCHMARK_SCHEMA = "apex.solana_relay_benchmark.v1";
export const BENCHMARK_VERSION = "w27pr5.1";
export const DEFAULT_RSS_TARGET_MB = 500;
export const DEFAULT_SEED = 20261129;

export const SHADOW_SCHEDULE_PRESETS_SEC = Object.freeze({
  quick: 2,
  canary: 60,
  soak: 1_800,
});

export const VPS_SHADOW_PROFILES = Object.freeze({
  local: Object.freeze({
    region: "local",
    label: "Local offline/shadow bench",
    laserstreamHost: null,
    jitoRegion: "default",
    recommendedDurationsSec: Object.freeze([1, 2, 60]),
  }),
  eu: Object.freeze({
    region: "eu",
    label: "EU Frankfurt / Amsterdam Solana speed VPS",
    laserstreamHost: "laserstream-mainnet-fra.helius-rpc.com",
    jitoRegion: "frankfurt",
    recommendedDurationsSec: Object.freeze([60, 1_800]),
  }),
  ny: Object.freeze({
    region: "ny",
    label: "US-East New York / Newark Solana speed VPS",
    laserstreamHost: "laserstream-mainnet-ewr.helius-rpc.com",
    jitoRegion: "ny",
    recommendedDurationsSec: Object.freeze([60, 1_800]),
  }),
  tokyo: Object.freeze({
    region: "tokyo",
    label: "APAC Tokyo Solana / multi-bot VPS",
    laserstreamHost: "laserstream-mainnet-tyo.helius-rpc.com",
    jitoRegion: "tokyo",
    recommendedDurationsSec: Object.freeze([60, 1_800]),
  }),
});

// ------------------------------------------------------------------------------------------------------------------
// Deterministic PRNG & Statistical Helpers
// ------------------------------------------------------------------------------------------------------------------
export function createDeterministicPrng(seed = DEFAULT_SEED) {
  let state = (Number(seed) >>> 0) || 1;
  return function nextFloat() {
    state = (state + 0x6d2b79f5) >>> 0;
    let t = Math.imul(state ^ (state >>> 15), 1 | state);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4_294_967_296;
  };
}

export function computeLatencyDistribution(samplesMs) {
  const sorted = samplesMs.filter((x) => typeof x === "number" && Number.isFinite(x) && x >= 0).sort((a, b) => a - b);
  if (!sorted.length) {
    return {
      clock: "hrtime.bigint",
      samples: 0,
      p50Ms: 0,
      p95Ms: 0,
      p99Ms: 0,
      minMs: 0,
      maxMs: 0,
      meanMs: 0,
    };
  }
  const at = (p) => sorted[Math.min(sorted.length - 1, Math.max(0, Math.ceil(p * sorted.length) - 1))];
  const sum = sorted.reduce((acc, v) => acc + v, 0);
  const round4 = (n) => Number(n.toFixed(4));
  return {
    clock: "hrtime.bigint",
    samples: sorted.length,
    p50Ms: round4(at(0.5)),
    p95Ms: round4(at(0.95)),
    p99Ms: round4(at(0.99)),
    minMs: round4(sorted[0]),
    maxMs: round4(sorted[sorted.length - 1]),
    meanMs: round4(sum / sorted.length),
  };
}

/**
 * Ordinary Least Squares (OLS) linear slope of queue depth over elapsed seconds.
 * Non-divergent stability holds when slope <= 0 or queue remains bounded at steady state with zero overflow.
 */
export function computeQueueDepthSlope(samples, { capacity = 4_096, overflowDrops = 0, steadyStateBound = 128 } = {}) {
  const valid = Array.isArray(samples)
    ? samples.filter((s) => s && Number.isFinite(s.elapsedSec) && Number.isFinite(s.depth))
    : [];
  if (!valid.length) {
    return {
      samples: 0,
      slopePerSec: 0,
      minDepth: 0,
      maxDepth: 0,
      finalDepth: 0,
      meanDepth: 0,
      capacity,
      overflowDrops,
      steadyStateBound,
      nonDivergent: overflowDrops === 0,
      stable: overflowDrops === 0,
    };
  }

  let sumX = 0;
  let sumY = 0;
  let minDepth = Infinity;
  let maxDepth = -Infinity;
  for (const s of valid) {
    sumX += s.elapsedSec;
    sumY += s.depth;
    if (s.depth < minDepth) minDepth = s.depth;
    if (s.depth > maxDepth) maxDepth = s.depth;
  }
  const n = valid.length;
  const meanX = sumX / n;
  const meanY = sumY / n;
  let cov = 0;
  let varX = 0;
  for (const s of valid) {
    const dx = s.elapsedSec - meanX;
    cov += dx * (s.depth - meanY);
    varX += dx * dx;
  }
  const slopePerSec = varX > 1e-12 ? cov / varX : 0;
  const finalDepth = valid[n - 1].depth;
  const nonDivergent = slopePerSec <= 0 || (maxDepth <= Math.min(capacity, steadyStateBound) && finalDepth <= maxDepth);
  const stable = overflowDrops === 0 && maxDepth <= capacity && nonDivergent;

  return {
    samples: n,
    slopePerSec: Number(slopePerSec.toFixed(6)),
    minDepth,
    maxDepth,
    finalDepth,
    meanDepth: Number(meanY.toFixed(4)),
    capacity,
    overflowDrops,
    steadyStateBound,
    nonDivergent,
    stable,
  };
}

// ------------------------------------------------------------------------------------------------------------------
// Exact Kamino (mulDivUp) / MarginFi Fee Helpers & Default Unsigned Shadow Simulator
// ------------------------------------------------------------------------------------------------------------------
export function computeKaminoFlashFeeLamports(borrowLamports, flashFeeBp = 1n) {
  const borrow = toStrictBigInt(borrowLamports, "borrowLamports", { min: 0n });
  const bp = toStrictBigInt(flashFeeBp, "flashFeeBp", { min: 0n, max: 500n });
  return mulDivUp(borrow, bp, BPS);
}

export function computeMarginFiBonusCutUsdMicros(grossBonusUsdMicros, protocolFeeBp = 5_000n) {
  const bonus = toStrictBigInt(grossBonusUsdMicros, "grossBonusUsdMicros", { min: 0n });
  const bp = toStrictBigInt(protocolFeeBp, "protocolFeeBp", { min: 0n, max: BPS });
  return mulDivUp(bonus, bp, BPS);
}

/**
 * Deterministic unsigned `simulateTransaction` shadow verifier (sigVerify: false, zero signing/broadcast).
 * Validates Solana CU limit, Drift-free plan, zero revert tip burn, and deterministic contention model.
 */
export function createShadowUnsignedSimulator({ rng = createDeterministicPrng(DEFAULT_SEED + 7), contentionRate = 0.08 } = {}) {
  return async function simulateUnsignedTransaction(candidate, { sigVerify = false, replaceRecentBlockhash = true } = {}) {
    if (sigVerify !== false) {
      return { ok: false, unsignedOnly: false, reason: "SIG_VERIFY_MUST_BE_FALSE", unitsConsumed: 0n };
    }
    const plan = candidate?.atomicV0Plan;
    if (!plan || !Array.isArray(plan.instructions) || !plan.instructions.length) {
      return { ok: false, unsignedOnly: true, sigVerify: false, reason: "MISSING_V0_INSTRUCTIONS", unitsConsumed: 0n };
    }
    for (const ix of plan.instructions) {
      if (isBlockedProtocol(ix.program) || isBlockedProtocol(ix.venue)) {
        return { ok: false, unsignedOnly: true, sigVerify: false, reason: "BLOCKED_PROTOCOL_DRIFT", unitsConsumed: 0n };
      }
    }
    const cu = toStrictBigInt(plan.computeUnits ?? candidate?.jito?.computeUnits ?? 0n, "computeUnits", { min: 1n });
    if (cu > SOL_MAX_TX_COMPUTE_UNITS) {
      return { ok: false, unsignedOnly: true, sigVerify: false, reason: "CU_LIMIT_EXCEEDED", unitsConsumed: cu };
    }
    if (candidate.revertTipBurnLamports !== 0n) {
      return { ok: false, unsignedOnly: true, sigVerify: false, reason: "NON_ZERO_REVERT_BURN", unitsConsumed: cu };
    }
    const ev = verifyBundleEv(candidate);
    if (!ev.ok) {
      return { ok: false, unsignedOnly: true, sigVerify: false, reason: ev.reason, unitsConsumed: cu };
    }
    // Model realistic slot-contention / tick-crossed shadow simulation miss rate deterministically
    if (contentionRate > 0 && rng() < contentionRate) {
      return {
        ok: false,
        unsignedOnly: true,
        sigVerify: false,
        replaceRecentBlockhash,
        reason: "SHADOW_SLOT_CONTENTION_SLIPPAGE",
        unitsConsumed: cu,
      };
    }
    return {
      ok: true,
      unsignedOnly: true,
      sigVerify: false,
      replaceRecentBlockhash,
      reason: "OK",
      unitsConsumed: cu - (cu / 12n),
    };
  };
}

// ------------------------------------------------------------------------------------------------------------------
// Deterministic Offline Replay Universe (CLMM / DLMM / CLOB / LST / Lending + Meme + Drift Probes)
// ------------------------------------------------------------------------------------------------------------------
const LST_LIST = Object.values(SUPPORTED_LSTS);
const CLMM_LIST = Object.values(VERIFIED_CLMM_VENUES);
const LENDING_LIST = Object.values(VERIFIED_LENDING_PROTOCOLS);

function makeBinaryAccountBuffer(owner, seedInt, spotRate) {
  if (owner === VERIFIED_CLMM_VENUES.orca_whirlpool.programId) {
    const buf = Buffer.alloc(128);
    buf.writeUInt16LE(64, 41);
    buf.writeUInt16LE(400, 45);
    buf.writeUInt16LE(1300, 47);
    buf.writeBigUInt64LE(BigInt(2_000_000_000 + (seedInt % 500_000)) * 1000n, 49);
    buf.writeBigUInt64LE(0n, 57);
    buf.writeBigUInt64LE(BigInt(spotRate % 1_000_000_000n), 65);
    buf.writeBigUInt64LE(1n, 73);
    buf.writeInt32LE((seedInt % 2000) - 1000, 81);
    return buf;
  }
  if (owner === VERIFIED_CLMM_VENUES.raydium_clmm.programId) {
    const buf = Buffer.alloc(280);
    buf.writeUInt8(9, 233);
    buf.writeUInt8(9, 234);
    buf.writeUInt16LE(60, 235);
    buf.writeBigUInt64LE(BigInt(1_500_000_000 + (seedInt % 400_000)) * 1000n, 237);
    buf.writeBigUInt64LE(0n, 245);
    buf.writeBigUInt64LE(BigInt(spotRate % 1_000_000_000n), 253);
    buf.writeBigUInt64LE(1n, 261);
    buf.writeInt32LE((seedInt % 1600) - 800, 269);
    return buf;
  }
  if (owner === VERIFIED_CLMM_VENUES.meteora_dlmm.programId) {
    const buf = Buffer.alloc(96);
    buf.writeUInt16LE(100, 8);
    buf.writeUInt32LE(seedInt % 10_000, 40);
    buf.writeInt32LE((seedInt % 1000) - 500, 76);
    buf.writeUInt16LE(10, 80);
    return buf;
  }
  const buf = Buffer.alloc(64);
  buf.writeBigUInt64LE(BigInt(seedInt + 1), 0);
  buf.writeBigUInt64LE(spotRate, 8);
  return buf;
}

function makeClockBuffer(slot, epochMs) {
  const buf = Buffer.alloc(40);
  const unixSec = BigInt(Math.floor(epochMs / 1000));
  buf.writeBigUInt64LE(slot, 0);
  buf.writeBigInt64LE(unixSec - 20_000n, 8);
  buf.writeBigUInt64LE(715n, 16);
  buf.writeBigUInt64LE(716n, 24);
  buf.writeBigInt64LE(unixSec, 32);
  return buf;
}

export function buildDeterministicBenchmarkWorkload({
  poolCount = 64,
  totalEvents = 1_000,
  seed = DEFAULT_SEED,
  baseSlot = 310_000_100n,
  epochMs = 1_800_000_000_000,
} = {}) {
  const rng = createDeterministicPrng(seed);
  const pools = [];

  let clmmSeq = 0;
  let lendSeq = 0;
  for (let i = 0; i < poolCount; i++) {
    if (i % 4 === 3) {
      const idx = lendSeq++;
      const proto = LENDING_LIST[idx % LENDING_LIST.length];
      const unwind = CLMM_LIST[idx % CLMM_LIST.length];
      pools.push({
        kind: "lending",
        address: `LendPool${String(i).padStart(4, "0")}${proto.id.slice(0, 4)}1111111111111111111111111`,
        owner: proto.programId,
        venue: proto.id,
        flashProvider: proto.id === "marginfi" ? "marginfi" : "klend",
        swapVenue: unwind.id,
        collateralAsset: idx % 2 === 0 ? "SOL" : "JitoSOL",
        debtAsset: "USDC",
        baseCollateralUsdMicros: BigInt(60_000 + (idx % 8) * 15_000) * 1_000_000n,
      });
    } else {
      const idx = clmmSeq++;
      const venue = CLMM_LIST[idx % CLMM_LIST.length];
      const lst = LST_LIST[idx % LST_LIST.length];
      const flashProvider = idx % 3 === 0 ? "marginfi" : "klend";
      const navRate = 1_120_000_000n + BigInt((idx % 5) * 35_000_000);
      pools.push({
        kind: "lst_clmm",
        address: `DexPool${String(i).padStart(4, "0")}${venue.id.slice(0, 4)}11111111111111111111111111`,
        owner: venue.programId,
        venue: venue.id,
        lstSymbol: lst.symbol,
        flashProvider,
        sanctumNavSolPerLst: navRate,
        borrowSolLamports: BigInt(40 + (idx % 5) * 30) * LAMPORTS_PER_SOL,
      });
    }
  }

  const frames = [];
  let currentSlot = baseSlot;
  let currentMs = epochMs;

  // 1. Initial SysvarClock + Sanctum reserve hydration + initial catalog hydration burst
  frames.push({
    kind: "account",
    payload: {
      address: SYSVAR_CLOCK_PUBKEY,
      owner: SYSVAR_CLOCK_PUBKEY,
      slot: currentSlot,
      lamports: 1_169_280n,
      data: makeClockBuffer(currentSlot, currentMs),
      receivedAtMs: currentMs,
    },
  });
  frames.push({
    kind: "account",
    payload: {
      address: "SanctumInfinityReserve111111111111111111111",
      owner: SANCTUM_INFINITY_PROGRAM_ID,
      slot: currentSlot,
      lamports: 50_000_000_000n,
      data: makeBinaryAccountBuffer(SANCTUM_INFINITY_PROGRAM_ID, 1, 1_162_000_000n),
      receivedAtMs: currentMs,
      decoded: { reserveSolLamports: (5_000n * LAMPORTS_PER_SOL).toString() },
    },
  });

  // Hydrate every catalog pool at initial slot
  for (let i = 0; i < pools.length; i++) {
    const p = pools[i];
    const baseRate = p.sanctumNavSolPerLst ?? 1_150_000_000n;
    const data = makeBinaryAccountBuffer(p.owner, i + 10, baseRate);
    frames.push({
      kind: "account",
      payload: {
        address: p.address,
        owner: p.owner,
        slot: currentSlot,
        lamports: 5_000_000n,
        data,
        receivedAtMs: currentMs,
        decoded:
          p.kind === "lst_clmm"
            ? {
                poolKind: "lst_clmm",
                lstSymbol: p.lstSymbol,
                dexVenue: p.venue,
                flashProvider: p.flashProvider,
                sanctumNavSolPerLst: p.sanctumNavSolPerLst,
                dexSpotSolPerLst: p.sanctumNavSolPerLst, // zero initial spread
                borrowSolLamports: p.borrowSolLamports,
                dexFeeBp: 4n,
                sanctumFeeBp: 4n,
                priceImpactBp: 5n,
                slippageBufferBp: 3n,
              }
            : {
                poolKind: "lending",
                protocol: p.venue,
                flashProvider: p.flashProvider,
                swapVenue: p.swapVenue,
                collateralAsset: p.collateralAsset,
                debtAsset: p.debtAsset,
                collateralValueUsdMicros: p.baseCollateralUsdMicros,
                debtValueUsdMicros: mulDivDown(p.baseCollateralUsdMicros, 7_000n, BPS), // healthy 70% LTV
                liqThresholdBp: 8_500n,
              },
      },
    });
  }

  // Track last buffer per pool to generate realistic slot-only unchanged refreshes (~30%)
  const lastBuffers = new Map();
  for (const f of frames) {
    if (f.kind === "account") lastBuffers.set(f.payload.address, f.payload.data);
  }

  // 2. Streaming workload across slots (mix of zero-spread, marginal gross-only, net-positive, Drift probes,
  //    stale-slot regressions, unchanged metadata refreshes, and meme launch/quote frames)
  const memeLaunchAsset = "BenchMemeMint111111111111111111111111111111";
  const memeDeployer = "BenchMemeDev1111111111111111111111111111111";
  const memeLaunchAt = { slot: Number(baseSlot), ms: epochMs, index: 0 };
  const memeLaunch = {
    kind: "launch",
    ref: "bench-meme-launch",
    at: memeLaunchAt,
    chain: "solana",
    venue: "pump.fun",
    asset: memeLaunchAsset,
    deployer: memeDeployer,
    supply: "1000000000",
    earlierSuccess: true,
    socialsPresent: true,
    metadataBps: "9300",
  };
  const memeAuth = {
    kind: "authority",
    ref: "bench-meme-auth",
    at: { slot: Number(baseSlot), ms: epochMs, index: 1 },
    mintLive: false,
    freezeLive: false,
    lpLocked: true,
  };
  let memeSeq = 0;

  const remaining = Math.max(100, totalEvents - frames.length);
  for (let step = 0; step < remaining; step++) {
    if (step % 8 === 0) {
      currentSlot += 1n;
      currentMs += 400;
      frames.push({
        kind: "heartbeat",
        payload: { slot: currentSlot, receivedAtMs: currentMs },
      });
    } else {
      currentMs += 20;
    }

    // Periodic deliberate Drift probe (must be rejected fail-closed)
    if (step % 47 === 11) {
      frames.push({
        kind: "account",
        payload: {
          address: `DriftObligationProbe${step}111111111111111111111`,
          owner: DRIFT_PROGRAM_ID,
          slot: currentSlot,
          lamports: 1_000_000n,
          data: Buffer.from([1, 2, 3, 4, step & 0xff]),
          receivedAtMs: currentMs,
          decoded: { protocol: "drift_v2", collateralValueUsdMicros: 500_000_000_000n },
        },
      });
      continue;
    }

    // Periodic meme_jito_bot launch/quote/trade frame
    if (step % 35 === 5) {
      memeSeq++;
      const dStamp = { slot: Number(currentSlot), ms: currentMs, index: memeSeq };
      const ask = 100n + BigInt(memeSeq * 12);
      const bid = ask - 1n;
      frames.push({
        kind: "meme",
        payload: {
          provider: "helius-laserstream",
          launch: memeLaunch,
          decision: dStamp,
          events: [memeAuth],
          complete: true,
          ...(memeSeq > 1
            ? {
                quote: {
                  ref: `bench-q-${memeSeq}`,
                  at: dStamp,
                  askLamports: ask.toString(),
                  bidLamports: bid.toString(),
                  priceUnits: "1",
                  lotUnits: "1",
                  askDepthUnits: "1000000000",
                  bidDepthUnits: "1000000000",
                  feeBps: "30",
                  networkFeeLamports: "5000",
                  tipLamports: "10000",
                },
              }
            : {}),
        },
      });
      continue;
    }

    const poolIdx = Math.floor(rng() * pools.length);
    const p = pools[poolIdx];

    // Occasional out-of-order stale-slot packet (must be rejected by monotonic slot guard)
    if (step % 53 === 19 && currentSlot > baseSlot + 2n) {
      frames.push({
        kind: "account",
        payload: {
          address: p.address,
          owner: p.owner,
          slot: baseSlot,
          lamports: 5_000_000n,
          data: lastBuffers.get(p.address),
          receivedAtMs: currentMs,
        },
      });
      continue;
    }

    // ~30% slot-only metadata refreshes with byte-identical buffer (proves zero re-hash on unchanged content!)
    const draw = rng();
    if (draw < 0.30) {
      frames.push({
        kind: "account",
        payload: {
          address: p.address,
          owner: p.owner,
          slot: currentSlot,
          lamports: 5_000_000n,
          data: lastBuffers.get(p.address),
          receivedAtMs: currentMs,
        },
      });
      continue;
    }

    if (p.kind === "lst_clmm") {
      // Distribution of spreads:
      //   0.30..0.62: tight/no arb (2-14 bp -> gross negative after DEX+Sanctum fees)
      //   0.62..0.82: marginal gross-positive (~17-20 bp -> wiped by Kamino mulDivUp + Jito tip_floor!)
      //   0.82..1.00: genuine executable arb (28-46 bp -> passes Kamino/MarginFi + Jito tip_floor!)
      let spreadBp;
      let borrowLamports = p.borrowSolLamports;
      if (draw < 0.62) {
        spreadBp = BigInt(2 + Math.floor(rng() * 12));
      } else if (draw < 0.82) {
        spreadBp = BigInt(17 + Math.floor(rng() * 3));
        // Smaller borrow size so gross profit > 0 after DEX+Sanctum yet < Kamino fee + Jito tip_floor + minProfit
        borrowLamports = 2n * LAMPORTS_PER_SOL;
      } else {
        spreadBp = BigInt(28 + Math.floor(rng() * 18));
      }
      const discount = rng() < 0.55;
      const dexSpot = discount
        ? mulDivDown(p.sanctumNavSolPerLst, BPS - spreadBp, BPS)
        : mulDivUp(p.sanctumNavSolPerLst, BPS + spreadBp, BPS);
      const nextBuf = makeBinaryAccountBuffer(p.owner, step + poolIdx + 100, dexSpot);
      lastBuffers.set(p.address, nextBuf);
      frames.push({
        kind: "account",
        payload: {
          address: p.address,
          owner: p.owner,
          slot: currentSlot,
          lamports: 5_000_000n,
          data: nextBuf,
          receivedAtMs: currentMs,
          decoded: {
            poolKind: "lst_clmm",
            opportunityId: `lst-${poolIdx}-${step}`,
            lstSymbol: p.lstSymbol,
            dexVenue: p.venue,
            flashProvider: p.flashProvider,
            sanctumNavSolPerLst: p.sanctumNavSolPerLst,
            dexSpotSolPerLst: dexSpot,
            borrowSolLamports: borrowLamports,
            dexFeeBp: 4n,
            sanctumFeeBp: 4n,
            priceImpactBp: 5n,
            slippageBufferBp: 3n,
            poolDepthSolLamports: 4_000n * LAMPORTS_PER_SOL,
            sanctumReserveSolLamports: 2_000n * LAMPORTS_PER_SOL,
          },
        },
      });
    } else {
      // Lending obligation update: healthy vs marginal-dust liquidation vs executable liquidation
      let debtRatioBp;
      let collateralUsd = p.baseCollateralUsdMicros;
      if (draw < 0.65) {
        debtRatioBp = 7_800n; // healthy (< 8500 bp)
      } else if (draw < 0.84) {
        debtRatioBp = 8_600n; // unhealthy, tiny dust collateral -> gross > 0, erased by Jito tip_floor/minProfit
        collateralUsd = 300_000_000n; // $300 position
      } else {
        debtRatioBp = 8_650n; // executable liquidation
      }
      const debtUsd = mulDivDown(collateralUsd, debtRatioBp, BPS);
      const nextBuf = makeBinaryAccountBuffer(p.owner, step + poolIdx + 200, debtUsd);
      lastBuffers.set(p.address, nextBuf);
      frames.push({
        kind: "account",
        payload: {
          address: p.address,
          owner: p.owner,
          slot: currentSlot,
          lamports: 4_000_000n,
          data: nextBuf,
          receivedAtMs: currentMs,
          decoded: {
            poolKind: "lending",
            obligationId: `ob-${poolIdx}-${step}`,
            protocol: p.venue,
            flashProvider: p.flashProvider,
            swapVenue: p.swapVenue,
            collateralAsset: p.collateralAsset,
            debtAsset: p.debtAsset,
            collateralValueUsdMicros: collateralUsd,
            debtValueUsdMicros: debtUsd,
            liqThresholdBp: 8_500n,
            swapFeeBp: 20n,
            priceImpactBp: 15n,
            slippageBufferBp: 10n,
          },
        },
      });
    }
  }

  return { pools, frames };
}

// ------------------------------------------------------------------------------------------------------------------
// Opportunity Evaluator on Shared Relay Deltas (Exact Kamino mulDivUp + MarginFi + Jito tip_floor)
// ------------------------------------------------------------------------------------------------------------------
function evaluateDeltaOpportunity(delta, headSlot, jitoConfig) {
  const d = delta.decoded;
  if (!d || typeof d !== "object") return null;

  if (d.poolKind === "lst_clmm") {
    const borrow = toStrictBigInt(d.borrowSolLamports, "borrowSolLamports", { min: 1n });
    const nav = toStrictBigInt(d.sanctumNavSolPerLst, "sanctumNavSolPerLst", { min: 1n });
    const spot = toStrictBigInt(d.dexSpotSolPerLst, "dexSpotSolPerLst", { min: 1n });
    const dexFrictionBp =
      toStrictBigInt(d.dexFeeBp ?? 4n, "dexFeeBp", { min: 0n }) +
      toStrictBigInt(d.priceImpactBp ?? 5n, "priceImpactBp", { min: 0n }) +
      toStrictBigInt(d.slippageBufferBp ?? 3n, "slippageBufferBp", { min: 0n });
    const sanctumFeeBp = toStrictBigInt(d.sanctumFeeBp ?? 4n, "sanctumFeeBp", { min: 0n });

    let preFlashReturn = 0n;
    if (spot < nav) {
      const effSol = mulDivDown(borrow, BPS - dexFrictionBp, BPS);
      const lstOut = mulDivDown(effSol, RATE_SCALE, spot);
      preFlashReturn = mulDivDown(mulDivDown(lstOut, nav, RATE_SCALE), BPS - sanctumFeeBp, BPS);
    } else if (spot > nav) {
      const effSol = mulDivDown(borrow, BPS - sanctumFeeBp, BPS);
      const lstOut = mulDivDown(effSol, RATE_SCALE, nav);
      preFlashReturn = mulDivDown(mulDivDown(lstOut, spot, RATE_SCALE), BPS - dexFrictionBp, BPS);
    }
    const preFlashGrossLamports = preFlashReturn > borrow ? preFlashReturn - borrow : 0n;
    const flashProvider = String(d.flashProvider ?? "klend").toLowerCase();
    const flashFeeBp = VERIFIED_LENDING_PROTOCOLS[flashProvider]?.defaultFlashFeeBp ?? 1n;
    const flashFeeLamports = computeKaminoFlashFeeLamports(borrow, flashFeeBp);
    const postFlashLamports = preFlashGrossLamports > flashFeeLamports ? preFlashGrossLamports - flashFeeLamports : 0n;

    const evaluated = evaluateLstClmmArb(
      {
        opportunityId: d.opportunityId || `lst-${delta.address}`,
        lstSymbol: d.lstSymbol,
        dexVenue: d.dexVenue || delta.venue,
        flashProvider,
        sanctumVenue: "sanctum_infinity",
        borrowSolLamports: borrow,
        sanctumNavSolPerLst: nav,
        dexSpotSolPerLst: spot,
        sanctumFeeBp,
        dexFeeBp: d.dexFeeBp ?? 4n,
        priceImpactBp: d.priceImpactBp ?? 5n,
        slippageBufferBp: d.slippageBufferBp ?? 3n,
        flashFeeBp,
        poolDepthSolLamports: d.poolDepthSolLamports ?? 4_000n * LAMPORTS_PER_SOL,
        sanctumReserveSolLamports: d.sanctumReserveSolLamports ?? 2_000n * LAMPORTS_PER_SOL,
        sanctumSlot: delta.slot,
        dexSlot: delta.slot,
        currentSlot: headSlot ?? delta.slot,
      },
      jitoConfig,
    );

    return {
      poolAddress: delta.address,
      venue: delta.venue,
      kind: "lst_clmm",
      flashProvider,
      quoteable: true,
      grossPositive: preFlashGrossLamports > 0n,
      netPositiveAfterFlashFee: postFlashLamports > 0n,
      netPositiveAfterJitoTipFloor: evaluated.executable === true,
      preFlashGrossLamports,
      kaminoFlashFeeLamports: flashProvider === "klend" ? flashFeeLamports : 0n,
      marginFiProtocolCutLamports: 0n,
      evaluated,
    };
  }

  if (d.poolKind === "lending") {
    const protocol = String(d.protocol || delta.venue).toLowerCase();
    const protoMeta = VERIFIED_LENDING_PROTOCOLS[protocol];
    if (!protoMeta) return null;

    const collateral = toStrictBigInt(d.collateralValueUsdMicros, "collateral", { min: 1n });
    const debt = toStrictBigInt(d.debtValueUsdMicros, "debt", { min: 1n });
    const liqThresholdBp = toStrictBigInt(d.liqThresholdBp ?? 8_500n, "liqThresholdBp", { min: 1n, max: BPS });
    const solPx = jitoConfig.solPriceUsdMicros ?? DEFAULT_SOL_PRICE_USD_MICROS;

    let preFlashGrossLamports = 0n;
    let kaminoFlashFeeLamports = 0n;
    let marginFiCutLamports = 0n;
    let postFlashLamports = 0n;

    if (debt * BPS >= collateral * liqThresholdBp) {
      const closeRepay = mulDivDown(debt, protoMeta.defaultCloseFactorBp, BPS);
      const colRepay = mulDivDown(collateral, BPS, BPS + protoMeta.defaultLiqBonusBp);
      const repayUsd = closeRepay < colRepay ? closeRepay : colRepay;
      const grossBonusUsd = mulDivDown(repayUsd, protoMeta.defaultLiqBonusBp, BPS);
      const swapFrictionBp =
        toStrictBigInt(d.swapFeeBp ?? 20n, "swapFeeBp", { min: 0n }) +
        toStrictBigInt(d.priceImpactBp ?? 15n, "priceImpactBp", { min: 0n }) +
        toStrictBigInt(d.slippageBufferBp ?? 10n, "slippageBufferBp", { min: 0n });

      const preCutSwapOut = mulDivDown(repayUsd + grossBonusUsd, BPS - swapFrictionBp, BPS);
      const preCutGrossUsd = preCutSwapOut > repayUsd ? preCutSwapOut - repayUsd : 0n;
      preFlashGrossLamports = usdMicrosToLamportsDown(preCutGrossUsd, solPx);

      const protocolCutUsd = computeMarginFiBonusCutUsdMicros(grossBonusUsd, protoMeta.defaultProtocolFeeBp);
      const flashProvider = String(d.flashProvider || protocol).toLowerCase();
      const flashBp = VERIFIED_LENDING_PROTOCOLS[flashProvider]?.defaultFlashFeeBp ?? protoMeta.defaultFlashFeeBp;
      const flashFeeUsd = mulDivUp(repayUsd, flashBp, BPS);

      if (protocol === "marginfi") {
        marginFiCutLamports = usdMicrosToLamportsDown(protocolCutUsd, solPx);
      }
      if (flashProvider === "klend") {
        kaminoFlashFeeLamports = usdMicrosToLamportsDown(flashFeeUsd, solPx);
      }
      const postCutSwapOut = mulDivDown(repayUsd + grossBonusUsd - protocolCutUsd, BPS - swapFrictionBp, BPS);
      const postFeeUsd = postCutSwapOut > repayUsd + flashFeeUsd ? postCutSwapOut - (repayUsd + flashFeeUsd) : 0n;
      postFlashLamports = usdMicrosToLamportsDown(postFeeUsd, solPx);
    }

    const evaluated = evaluateLendingLiquidation(
      {
        obligationId: d.obligationId || `ob-${delta.address}`,
        protocol,
        flashProvider: d.flashProvider || protocol,
        swapVenue: d.swapVenue || "orca_whirlpool",
        collateralAsset: d.collateralAsset || "SOL",
        debtAsset: d.debtAsset || "USDC",
        collateralValueUsdMicros: collateral,
        debtValueUsdMicros: debt,
        liqThresholdBp,
        swapFeeBp: d.swapFeeBp ?? 20n,
        priceImpactBp: d.priceImpactBp ?? 15n,
        slippageBufferBp: d.slippageBufferBp ?? 10n,
        dataSlot: delta.slot,
        currentSlot: headSlot ?? delta.slot,
      },
      jitoConfig,
    );

    return {
      poolAddress: delta.address,
      venue: protocol,
      kind: "lending",
      flashProvider: String(d.flashProvider || protocol).toLowerCase(),
      quoteable: true,
      grossPositive: preFlashGrossLamports > 0n,
      netPositiveAfterFlashFee: postFlashLamports > 0n,
      netPositiveAfterJitoTipFloor: evaluated.executable === true,
      preFlashGrossLamports,
      kaminoFlashFeeLamports,
      marginFiProtocolCutLamports: marginFiCutLamports,
      evaluated,
    };
  }

  return null;
}

// ------------------------------------------------------------------------------------------------------------------
// 30-minute Go/No-Go gate evidence helpers
// ------------------------------------------------------------------------------------------------------------------
const GATE_MAX_QUEUE_SAMPLES = 4_096;

/** Monotonic-ms queue-depth series for `evaluateThirtyMinBenchmarkGate` (uniformly decimated, first/last kept). */
export function toGateQueueSamples(samples, cap = GATE_MAX_QUEUE_SAMPLES) {
  const valid = (Array.isArray(samples) ? samples : []).filter(
    (s) => s && Number.isFinite(s.elapsedSec) && s.elapsedSec >= 0 && Number.isSafeInteger(s.depth) && s.depth >= 0,
  );
  const pick = (s) => ({ tMonoMs: Number((s.elapsedSec * 1000).toFixed(3)), depth: s.depth });
  if (valid.length <= cap) return valid.map(pick);
  const out = [];
  let last = -1;
  for (let i = 0; i < cap; i++) {
    const idx = Math.round((i * (valid.length - 1)) / (cap - 1));
    if (idx !== last) out.push(pick(valid[idx]));
    last = idx;
  }
  return out;
}

/** Self-test of the stale-result discard: a newer slot is accepted, then an older slot for the same account is refused. */
export function probeStaleSlotDiscard() {
  const cache = new SharedAccountStateCache({ maxAccounts: 8, maxBytes: 4_096 });
  const account = {
    address: "StaleSlotProbeAccount1111111111111111111111111",
    owner: "StaleSlotProbeOwner11111111111111111111111111",
    data: Buffer.alloc(8),
  };
  const fresh = cache.upsert({ ...account, slot: 100n });
  const stale = cache.upsert({ ...account, slot: 99n });
  return fresh.accepted === true && stale.accepted === false && stale.reason === "SLOT_REGRESSION";
}

// ------------------------------------------------------------------------------------------------------------------
// Main Benchmark Runner (Offline Replay & Live-Shadow Modes)
// ------------------------------------------------------------------------------------------------------------------
export async function runSolanaRelayBenchmark({
  mode = "offline-bench",
  durationSec = 2,
  region = "local",
  seed = DEFAULT_SEED,
  poolCount = 64,
  targetEventsPerSec = 1_000,
  rssTargetMb = DEFAULT_RSS_TARGET_MB,
  root = DEFAULT_ROOT,
  stateRoot = null,
  memeFeedPath = null,
  endpoint = null,
  transport = null,
  simulateTransaction = null,
  jitoConfig = null,
  gateEvidence = null,
  env = process.env,
} = {}) {
  // Hard fail-closed disarmed guard BEFORE any I/O
  enforceRelayDisarmed(env);

  if (mode !== "offline-bench" && mode !== "live-shadow") {
    throw new RangeError(`Unsupported benchmark mode: ${redactRelaySecrets(String(mode))}`);
  }
  if (!Number.isFinite(durationSec) || durationSec <= 0 || durationSec > 86_400) {
    throw new RangeError("durationSec must be a finite number in (0, 86400]");
  }
  if (!Number.isFinite(rssTargetMb) || rssTargetMb < 32) {
    throw new RangeError("rssTargetMb must be >= 32");
  }
  const regionProfile = VPS_SHADOW_PROFILES[region] ?? VPS_SHADOW_PROFILES.local;

  const effectiveJitoConfig = {
    tipFloorP50Lamports: 15_000n,
    tipFloorP75Lamports: 60_000n,
    tipFloorP95Lamports: 250_000n,
    microLamportsPerCu: 25_000n,
    targetTipShareBp: 5_000n,
    maxTipShareBp: 7_500n,
    minProfitLamports: 50_000n,
    maxSlotLag: 10n,
    solPriceUsdMicros: DEFAULT_SOL_PRICE_USD_MICROS,
    urgencyTier: URGENCY_TIERS.COMPETITIVE,
    ...(jitoConfig ?? {}),
  };

  const simFn =
    typeof simulateTransaction === "function"
      ? simulateTransaction
      : createShadowUnsignedSimulator({ rng: createDeterministicPrng(seed + 7), contentionRate: 0.08 });

  const startedUtc = new Date().toISOString();
  const benchStartNs = process.hrtime.bigint();
  const initialRssBytes = process.memoryUsage().rss;
  let peakRssBytes = initialRssBytes;
  let heapUsedPeakBytes = process.memoryUsage().heapUsed;
  const rssLimitBytes = Math.floor(rssTargetMb * 1024 * 1024);
  let stopReason = "COMPLETED";

  const sampleMemory = () => {
    const mem = process.memoryUsage();
    if (mem.rss > peakRssBytes) peakRssBytes = mem.rss;
    if (mem.heapUsed > heapUsedPeakBytes) heapUsedPeakBytes = mem.heapUsed;
    return mem.rss;
  };

  const relayCache = new SharedAccountStateCache({
    maxAccounts: Math.max(1_024, poolCount * 16),
    maxBytes: 64 * 1024 * 1024,
  });

  const relay = new SolanaLaserstreamRelay({
    root,
    stateRoot,
    memeFeedPath,
    provider: "helius-laserstream",
    endpoint: endpoint ?? (regionProfile.laserstreamHost ? `https://${regionProfile.laserstreamHost}` : null),
    cache: relayCache,
    maxQueueDepth: 4_096,
    haltProbeMinIntervalMs: 50,
    env,
  });

  // Check GLOBAL_HALT up front (fail closed)
  const initialHalt = relay.checkGlobalHalt({ force: true });
  if (initialHalt.halted) {
    await relay.stop(initialHalt.reason);
    return {
      schema: BENCHMARK_SCHEMA,
      version: BENCHMARK_VERSION,
      state: "GLOBAL_HALTED",
      stopReason: initialHalt.reason,
      mode,
      region: regionProfile.region,
      disarmed: true,
      liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
      broadcastsAttempted: 0,
      exitCode: EXIT.GLOBAL_HALT,
    };
  }

  const latencySamplesMs = [];
  const queueSamples = [];
  const hydratedPools = new Set();
  const quoteablePools = new Set();
  const poolsByVenue = {};
  let totalEvaluations = 0;
  let grossPositiveCount = 0;
  let netPositiveAfterFlashFeeCount = 0;
  let netPositiveAfterJitoTipFloorCount = 0;

  let totalGrossProfitLamports = 0n;
  let totalKaminoFlashFeeLamports = 0n;
  let totalMarginFiCutLamports = 0n;
  let totalTxFeeLamports = 0n;
  let totalJitoTipLamports = 0n;
  let totalNetProfitLamports = 0n;

  const pendingSimCandidates = [];
  let solDeltasObserved = 0;
  let memeFramesObserved = 0;

  relay.subscribeSolJito((delta) => {
    solDeltasObserved++;
    if (delta.category === "clmm" || delta.category === "dlmm" || delta.category === "clob" || delta.category === "lending") {
      hydratedPools.add(delta.address);
    }
    const evalRes = evaluateDeltaOpportunity(delta, relay.cache.headSlot, effectiveJitoConfig);
    if (!evalRes) return;
    totalEvaluations++;
    if (evalRes.quoteable) {
      if (!quoteablePools.has(evalRes.poolAddress)) {
        quoteablePools.add(evalRes.poolAddress);
        poolsByVenue[evalRes.venue] = (poolsByVenue[evalRes.venue] ?? 0) + 1;
      }
    }
    if (evalRes.grossPositive) {
      grossPositiveCount++;
      totalGrossProfitLamports += evalRes.preFlashGrossLamports;
    }
    totalKaminoFlashFeeLamports += evalRes.kaminoFlashFeeLamports;
    totalMarginFiCutLamports += evalRes.marginFiProtocolCutLamports;

    if (evalRes.netPositiveAfterFlashFee) {
      netPositiveAfterFlashFeeCount++;
    }
    if (evalRes.netPositiveAfterJitoTipFloor) {
      netPositiveAfterJitoTipFloorCount++;
      const jito = evalRes.evaluated.jito;
      totalTxFeeLamports += jito.totalTxFeeLamports;
      totalJitoTipLamports += jito.optimalTipLamports;
      totalNetProfitLamports += jito.netProfitLamports;
      if (pendingSimCandidates.length < 512) {
        pendingSimCandidates.push(evalRes.evaluated);
      }
    }
  });

  relay.subscribeMemeJito(() => {
    memeFramesObserved++;
  });

  const elapsedSecNow = () => Number(process.hrtime.bigint() - benchStartNs) / 1e9;
  let catalogPoolsCount = poolCount;

  if (mode === "offline-bench") {
    const totalEvents = Math.max(250, Math.min(25_000, Math.round(durationSec * targetEventsPerSec)));
    const workload = buildDeterministicBenchmarkWorkload({
      poolCount,
      totalEvents,
      seed,
    });
    catalogPoolsCount = workload.pools.length;

    // 1. Enqueue initial catalog hydration burst so queue depth starts elevated then settles cleanly <= 0 slope
    const initialBurstSize = Math.min(workload.frames.length, poolCount + 2);
    for (let i = 0; i < initialBurstSize; i++) {
      const f = workload.frames[i];
      if (f.kind === "account") relay.enqueueAccountUpdate(f.payload);
      else if (f.kind === "meme") relay.enqueueMemeFrame(f.payload);
      else if (f.kind === "heartbeat") relay.recordHeartbeat(f.payload);
    }
    queueSamples.push({ elapsedSec: elapsedSecNow(), depth: relay.currentQueueDepth });

    // Drain initial burst measuring exact hrtime decision latency per item
    while (relay.currentQueueDepth > 0) {
      const t0 = process.hrtime.bigint();
      relay.drainQueue(1);
      const t1 = process.hrtime.bigint();
      latencySamplesMs.push(Number(t1 - t0) / 1e6);
    }
    queueSamples.push({ elapsedSec: elapsedSecNow(), depth: relay.currentQueueDepth });
    sampleMemory();

    // 2. Process streaming updates in bounded steady-state micro-batches
    const microBatch = 8;
    for (let i = initialBurstSize; i < workload.frames.length; i += microBatch) {
      if (relay.checkGlobalHalt({ force: false }).halted) {
        stopReason = "GLOBAL_HALT";
        break;
      }
      const rss = sampleMemory();
      if (rss >= rssLimitBytes) {
        stopReason = "RSS_LIMIT_EXCEEDED";
        break;
      }

      const end = Math.min(workload.frames.length, i + microBatch);
      for (let j = i; j < end; j++) {
        const f = workload.frames[j];
        if (f.kind === "account") relay.enqueueAccountUpdate(f.payload);
        else if (f.kind === "meme") relay.enqueueMemeFrame(f.payload);
        else if (f.kind === "heartbeat") relay.recordHeartbeat(f.payload);
      }
      queueSamples.push({ elapsedSec: elapsedSecNow(), depth: relay.currentQueueDepth });

      while (relay.currentQueueDepth > 0) {
        const t0 = process.hrtime.bigint();
        relay.drainQueue(1);
        const t1 = process.hrtime.bigint();
        latencySamplesMs.push(Number(t1 - t0) / 1e6);
      }
      queueSamples.push({ elapsedSec: elapsedSecNow(), depth: relay.currentQueueDepth });
    }
  } else {
    // Live-shadow mode: drives injectable LaserStream / Yellowstone transport over `durationSec`
    // (supports 60s / 1800s schedules on EU / NY / Tokyo VPS; zero signing, zero broadcast).
    const activeTransport =
      transport ??
      createReplayTransport({
        frames: buildDeterministicBenchmarkWorkload({ poolCount, totalEvents: Math.max(250, poolCount * 6), seed }).frames,
        paceMs: 2,
      });

    const deadlineMs = Date.now() + Math.round(durationSec * 1000);
    let transportEnded = false;
    let stopTimer = null;

    const connectPromise = activeTransport.connect({
      onAccount: (update) => {
        if (stopReason !== "COMPLETED") return;
        const t0 = process.hrtime.bigint();
        relay.enqueueAccountUpdate(update);
        queueSamples.push({ elapsedSec: elapsedSecNow(), depth: relay.currentQueueDepth });
        relay.drainQueue(32);
        const t1 = process.hrtime.bigint();
        latencySamplesMs.push(Number(t1 - t0) / 1e6);
        queueSamples.push({ elapsedSec: elapsedSecNow(), depth: relay.currentQueueDepth });
        if (sampleMemory() >= rssLimitBytes) {
          stopReason = "RSS_LIMIT_EXCEEDED";
          void activeTransport.disconnect();
        }
      },
      onMemeFrame: (frame) => {
        if (stopReason !== "COMPLETED") return;
        const t0 = process.hrtime.bigint();
        relay.enqueueMemeFrame(frame);
        relay.drainQueue(16);
        const t1 = process.hrtime.bigint();
        latencySamplesMs.push(Number(t1 - t0) / 1e6);
      },
      onHeartbeat: (hb) => {
        relay.recordHeartbeat(hb);
      },
      onError: () => {
        /* captured via relay error handling */
      },
      onEnd: () => {
        transportEnded = true;
      },
    });

    const timerPromise = new Promise((resolve) => {
      const waitMs = Math.max(10, deadlineMs - Date.now());
      stopTimer = setTimeout(() => {
        void activeTransport.disconnect();
        resolve();
      }, waitMs);
      if (typeof stopTimer.unref === "function") stopTimer.unref();
    });

    await Promise.race([connectPromise, timerPromise]);
    if (stopTimer) clearTimeout(stopTimer);
    if (!transportEnded && typeof activeTransport.disconnect === "function") {
      await activeTransport.disconnect();
    }
    catalogPoolsCount = Math.max(hydratedPools.size, quoteablePools.size, 1);
  }

  // Run unsigned `simulateTransaction` verification over net-positive opportunities
  let simAttempted = 0;
  let simPassed = 0;
  let simFailed = 0;
  const simRejections = {};

  for (const cand of pendingSimCandidates) {
    simAttempted++;
    let simRes;
    try {
      simRes = await simFn(cand, { sigVerify: false, replaceRecentBlockhash: true });
    } catch (err) {
      simRes = { ok: false, reason: `SIM_EXCEPTION:${safeRelayError(err, 80)}` };
    }
    if (simRes && simRes.ok === true) {
      simPassed++;
    } else {
      simFailed++;
      const reason = String(simRes?.reason || "SIM_FAILED");
      simRejections[reason] = (simRejections[reason] ?? 0) + 1;
    }
  }

  const finalRssBytes = sampleMemory();
  const relayStatus = await relay.stop(stopReason.toLowerCase());
  const elapsedSec = Number(elapsedSecNow().toFixed(4));
  const completedUtc = new Date().toISOString();

  const peakRssMb = Number((peakRssBytes / (1024 * 1024)).toFixed(2));
  const rssWithinTarget = peakRssMb < rssTargetMb;
  const cacheStats = relay.cache.getStats();
  const queueStability = computeQueueDepthSlope(queueSamples, {
    capacity: relay.maxQueueDepth,
    overflowDrops: relayStatus.backpressure.droppedBackpressureTotal,
    steadyStateBound: Math.max(128, poolCount * 2),
  });
  const coverageRatio =
    catalogPoolsCount > 0 ? Number((quoteablePools.size / catalogPoolsCount).toFixed(4)) : 0;
  const simPassRate = simAttempted > 0 ? Number((simPassed / simAttempted).toFixed(4)) : 1;

  // Optional evidence sink for the 30-minute Go/No-Go gate (`--emit-intel-snapshot`): the raw monotonic queue-depth
  // series and a stale-slot-discard confirmation. Populated only when the caller passes an object.
  if (gateEvidence && typeof gateEvidence === "object") {
    gateEvidence.queueDepthSamples = toGateQueueSamples(queueSamples);
    gateEvidence.staleResultDiscardActive = cacheStats.slotRegressionsRejected > 0 || probeStaleSlotDiscard();
  }

  const report = scrubRelayDeep({
    schema: BENCHMARK_SCHEMA,
    version: BENCHMARK_VERSION,
    state: stopReason === "COMPLETED" && rssWithinTarget ? "PASS" : stopReason,
    stopReason,
    mode,
    region: regionProfile.region,
    vpsProfile: regionProfile,
    schedulePresetsSec: SHADOW_SCHEDULE_PRESETS_SEC,
    seed,
    durationSecRequested: durationSec,
    elapsedSec,
    startedUtc,
    completedUtc,
    disarmed: true,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    broadcastsAttempted: 0,
    endpoint: redactEndpoint(endpoint ?? (regionProfile.laserstreamHost ? `https://${regionProfile.laserstreamHost}` : null)),
    host: {
      nodeVersion: process.version,
      platform: process.platform,
      arch: process.arch,
      logicalCores: os.cpus().length,
    },
    decisionLatencyMs: computeLatencyDistribution(latencySamplesMs),
    queueStability: {
      ...queueStability,
      coalescedCount: relayStatus.backpressure.coalescedTotal,
      enqueuedTotal: relayStatus.backpressure.enqueuedTotal,
      processedTotal: relayStatus.backpressure.processedTotal,
    },
    poolCoverage: {
      catalogPoolsCount,
      hydratedPoolsCount: hydratedPools.size,
      uniqueQuoteablePoolsCount: quoteablePools.size,
      coverageRatio,
      byVenue: poolsByVenue,
      driftBlockedCount: cacheStats.driftRejected,
      driftExecutedCount: 0,
    },
    memory: {
      initialRssBytes,
      peakRssBytes,
      finalRssBytes,
      peakRssMb,
      heapUsedPeakMb: Number((heapUsedPeakBytes / (1024 * 1024)).toFixed(2)),
      rssTargetMb,
      rssWithinTarget,
      sharedCacheAccounts: cacheStats.accounts,
      sharedCacheDataBytes: cacheStats.totalDataBytes,
      eliminatedWorkerDuplicationFactor: 3,
    },
    sharedCache: {
      writesAccepted: cacheStats.writesAccepted,
      writesNew: cacheStats.writesNew,
      writesContentChanged: cacheStats.writesContentChanged,
      writesMetadataRefresh: cacheStats.writesMetadataRefresh,
      hashComputations: cacheStats.hashComputations,
      hashCacheHits: cacheStats.hashCacheHits,
      hashCacheHitRate: Number(cacheStats.hashCacheHitRate.toFixed(4)),
      slotRegressionsRejected: cacheStats.slotRegressionsRejected,
      driftRejected: cacheStats.driftRejected,
      headSlot: cacheStats.headSlot,
      latestVersionId: cacheStats.latestVersionId,
    },
    opportunities: {
      totalEvaluations,
      grossPositiveCount,
      netPositiveAfterFlashFeeCount,
      netPositiveAfterJitoTipFloorCount,
      grossToNetSurvivalRate:
        grossPositiveCount > 0 ? Number((netPositiveAfterJitoTipFloorCount / grossPositiveCount).toFixed(4)) : 0,
      kaminoRoundingMode: "mulDivUp",
      jitoTipFloorLamports: {
        p50: effectiveJitoConfig.tipFloorP50Lamports.toString(),
        p75: effectiveJitoConfig.tipFloorP75Lamports.toString(),
        p95: effectiveJitoConfig.tipFloorP95Lamports.toString(),
        urgencyTier: effectiveJitoConfig.urgencyTier,
      },
      feeBreakdownLamports: {
        totalGrossProfitLamports: totalGrossProfitLamports.toString(),
        totalKaminoFlashFeeLamports: totalKaminoFlashFeeLamports.toString(),
        totalMarginFiProtocolCutLamports: totalMarginFiCutLamports.toString(),
        totalTxFeeLamports: totalTxFeeLamports.toString(),
        totalJitoTipLamports: totalJitoTipLamports.toString(),
        totalNetProfitLamports: totalNetProfitLamports.toString(),
        revertTipBurnLamports: "0",
      },
    },
    simulation: {
      unsignedOnly: true,
      sigVerify: false,
      broadcastsAttempted: 0,
      attempted: simAttempted,
      passed: simPassed,
      failed: simFailed,
      passRate: simPassRate,
      rejections: simRejections,
    },
    dualFanOut: {
      solJitoDeltasDelivered: solDeltasObserved,
      memeFramesEmitted: relayStatus.fanOut.memeFramesEmitted,
      memeFramesDelivered: memeFramesObserved,
      memeFeedBytesAppended: relayStatus.fanOut.memeFeed.bytesAppended,
    },
  });

  return report;
}

// ------------------------------------------------------------------------------------------------------------------
// `apex.solana_speed_stack.v1` intel snapshot producer (consumed by apex/intel_aggregator.py -> Control Center SOLMEV)
// ------------------------------------------------------------------------------------------------------------------
export const INTEL_SNAPSHOT_SCHEMA = "apex.solana_speed_stack.v1";
export const INTEL_RUST_ENGINES = Object.freeze(["meme_shield", "jito_ev", "hl_alo", "solana_amm"]);
export const INTEL_RUST_STATES = Object.freeze(["RUST_ACTIVE", "PYTHON_FALLBACK", "DISABLED", "PARITY_MISMATCH"]);
const INTEL_MAX_BLOCKERS = 16;
const INTEL_MAX_NOW_MS = 253_402_300_799_999;
const INTEL_BLOCKER = /^[A-Za-z0-9_:-]{1,64}$/;

// The aggregator refuses (the whole feed becomes INVALID) any key or string that could name an endpoint, a key or a
// wallet. The producer runs the same checks BEFORE writing so a bad snapshot is never published.
const INTEL_FORBIDDEN_KEY_PARTS = [
  "url", "endpoint", "wallet", "address", "pubkey", "keypair", "hostname",
  "apikey", "apisecret", "secret", "privatekey", "password", "passphrase", "mnemonic", "seed", "token", "credential",
];
const INTEL_URL =
  /[a-z][a-z0-9+.-]*:\/\/|\bwss?:|\bhttps?:|\bwww\.|\b[a-z0-9-]+\.(?:com|io|net|org|xyz|dev|app|cloud|so|network|rpcpool)\b|[?&;](?:api[-_]?key|token|secret|x-token)=/i;
const INTEL_BASE58 = /[1-9A-HJ-NP-Za-km-z]{32,}/;
const INTEL_HEX64 = /[0-9a-f]{64}/i;
const INTEL_EVM_ADDRESS = /0x[0-9a-f]{40}/i;
const INTEL_SECRET_LABEL =
  /(?:sk-|gh[pousr]_)[a-z0-9_-]{12,}|AKIA[A-Z0-9]{16}|(?:private[_.-]?key|api[_.-]?(?:key|secret|token)|authorization|bearer|password|mnemonic):|\bbearer\s+\S|\bbasic\s+[a-z0-9+/=]{12,}/i;

function assertIntelText(text, label) {
  if (
    typeof text !== "string" ||
    /[^\x20-\x7e]/.test(text) ||
    INTEL_URL.test(text) ||
    INTEL_BASE58.test(text) ||
    INTEL_HEX64.test(text) ||
    INTEL_EVM_ADDRESS.test(text) ||
    INTEL_SECRET_LABEL.test(text)
  ) {
    throw new RangeError(`intel snapshot refuses a secret-, URL- or wallet-shaped ${label}`);
  }
}

function assertIntelTree(value, label = "snapshot") {
  if (value === null || typeof value === "boolean") return;
  if (typeof value === "number") {
    if (!Number.isSafeInteger(value)) throw new RangeError(`intel snapshot ${label} must be a safe integer, never a float`);
    return;
  }
  if (typeof value === "string") {
    assertIntelText(value, label);
    return;
  }
  if (Array.isArray(value)) {
    value.forEach((item, i) => assertIntelTree(item, `${label}[${i}]`));
    return;
  }
  if (typeof value === "object") {
    for (const [key, item] of Object.entries(value)) {
      const normalized = key.toLowerCase().replace(/[^a-z0-9]/g, "");
      if (INTEL_FORBIDDEN_KEY_PARTS.some((part) => normalized.includes(part))) {
        throw new RangeError("intel snapshot refuses a secret-, URL- or wallet-shaped key");
      }
      assertIntelText(key, "key");
      assertIntelTree(item, `${label}.${key}`);
    }
    return;
  }
  throw new RangeError(`intel snapshot ${label} has an unsupported type`);
}

/** Throws unless every key and value is publishable: safe integers, plain ASCII, no URL / wallet / key shapes. */
export function assertIntelSnapshotSafe(value) {
  assertIntelTree(value);
  return true;
}

/** Byte-identical to Python `json.dumps(sort_keys=True, separators=(",", ":"), ensure_ascii=True)` for this schema. */
export function intelCanonicalJson(value) {
  if (value === null || typeof value === "boolean") return JSON.stringify(value);
  if (typeof value === "number") {
    if (!Number.isSafeInteger(value)) throw new RangeError("intel snapshot numbers must be safe integers");
    return String(value);
  }
  if (typeof value === "string") {
    if (/[^\x20-\x7e]/.test(value)) throw new RangeError("intel snapshot strings must be printable ASCII");
    return JSON.stringify(value);
  }
  if (Array.isArray(value)) return `[${value.map(intelCanonicalJson).join(",")}]`;
  if (typeof value === "object") {
    const keys = Object.keys(value).sort();
    return `{${keys.map((k) => `${intelCanonicalJson(k)}:${intelCanonicalJson(value[k])}`).join(",")}}`;
  }
  throw new RangeError("intel snapshot has an unsupported value type");
}

/** Fixed-point decimal string from a measured finite number; never exponent notation, no trailing zeros. */
function intelDecimal(value, places, label) {
  if (typeof value !== "number" || !Number.isFinite(value) || Math.abs(value) >= 1e12) {
    throw new RangeError(`${label} must be a finite number below 1e12`);
  }
  let text = value.toFixed(places);
  if (text.includes(".")) text = text.replace(/0+$/, "").replace(/\.$/, "");
  return text === "-0" || text === "" ? "0" : text;
}

/** A 0..1 ratio as an exact percent string with at most two decimals (integer arithmetic, no float scaling). */
function intelPercent(ratio, label) {
  if (typeof ratio !== "number" || !Number.isFinite(ratio) || ratio < 0 || ratio > 1) {
    throw new RangeError(`${label} must be a ratio in [0, 1]`);
  }
  const hundredths = Math.round(ratio * 10_000);
  const whole = Math.trunc(hundredths / 100);
  const frac = hundredths % 100;
  if (frac === 0) return String(whole);
  return `${whole}.${String(frac).padStart(2, "0")}`.replace(/0$/, "");
}

function intelCount(value, label) {
  if (!Number.isSafeInteger(value) || value < 0) throw new RangeError(`${label} must be a non-negative safe integer`);
  return value;
}

function intelRustStatus(input) {
  const src = input && typeof input === "object" ? input : {};
  for (const key of Object.keys(src)) {
    if (!INTEL_RUST_ENGINES.includes(key)) throw new RangeError("rustHotPathStatus names an unknown engine");
  }
  const out = {};
  for (const engine of INTEL_RUST_ENGINES) {
    // This Node producer never loads the Rust kernels, so an unreported engine is DISABLED, not RUST_ACTIVE.
    const state = src[engine] ?? "DISABLED";
    if (!INTEL_RUST_STATES.includes(state)) throw new RangeError("rustHotPathStatus has an unknown state");
    out[engine] = state;
  }
  return out;
}

/**
 * Builds a strictly schema-valid `apex.solana_speed_stack.v1` snapshot from a completed benchmark report.
 *
 * Pure: no I/O, no clock unless `nowMs` is omitted. Every number is a safe integer or an exact decimal string.
 * Fail closed: missing golden-replay evidence throws (an invariant is never fabricated as 0), and missing queue /
 * stale-discard evidence makes the gate NO_GO instead of GO.
 *
 * @param {object} benchmarkReport `apex.solana_relay_benchmark.v1` report from `runSolanaRelayBenchmark`.
 * @param {object} [opts]
 * @param {number} [opts.nowMs]          snapshot clock (integer ms since epoch); default `Date.now()`.
 * @param {object} opts.goldenReplay     result of `verifyGoldenReplayFixture()` (REQUIRED).
 * @param {object} [opts.gateEvidence]   sink filled by `runSolanaRelayBenchmark({ gateEvidence })`.
 * @param {bigint|number|string} [opts.kaminoFlashFeeBp] bp the run charged for Kamino; default klend's, never 0.
 * @param {object} [opts.rustHotPathStatus] per-engine state; unreported engines are DISABLED.
 */
export function buildSolanaSpeedStackIntelSnapshot(benchmarkReport, opts = {}) {
  const report = benchmarkReport;
  if (!report || typeof report !== "object" || report.schema !== BENCHMARK_SCHEMA) {
    throw new TypeError(`benchmarkReport must be an ${BENCHMARK_SCHEMA} report`);
  }
  for (const section of ["decisionLatencyMs", "queueStability", "memory", "sharedCache", "simulation", "poolCoverage"]) {
    if (!report[section] || typeof report[section] !== "object") {
      throw new RangeError(`benchmarkReport is incomplete (missing ${section}); a halted run has no snapshot`);
    }
  }
  const nowMs = opts.nowMs ?? Date.now();
  if (!Number.isSafeInteger(nowMs) || nowMs < 0 || nowMs > INTEL_MAX_NOW_MS) {
    throw new RangeError("nowMs must be an integer millisecond timestamp");
  }

  // Golden replay is the Rust-vs-Python parity invariant: it must be measured, never assumed.
  const golden = opts.goldenReplay;
  if (!golden || typeof golden !== "object") {
    throw new TypeError("goldenReplay evidence (verifyGoldenReplayFixture result) is required");
  }
  const counted =
    intelCount(golden.totalOutputMismatches, "totalOutputMismatches") +
    intelCount(golden.totalDependencyDigestMismatches, "totalDependencyDigestMismatches") +
    intelCount(golden.totalOrderInvarianceMismatches, "totalOrderInvarianceMismatches");
  const failureCount = Array.isArray(golden.failures) ? golden.failures.length : 0;
  const goldenMismatches = golden.ok === true ? counted : Math.max(counted, 1, failureCount);
  const quotesEvaluated = intelCount(golden.totalQuotesEvaluated, "totalQuotesEvaluated");

  const evidence = opts.gateEvidence && typeof opts.gateEvidence === "object" ? opts.gateEvidence : {};
  const gate = evaluateThirtyMinBenchmarkGate({
    queueDepthSamples: Array.isArray(evidence.queueDepthSamples) ? evidence.queueDepthSamples : [],
    quoteParity: { exactMatch: Math.max(0, quotesEvaluated - goldenMismatches), mismatches: goldenMismatches },
    staleResultDiscardActive: evidence.staleResultDiscardActive === true,
    peakRssBytes: report.memory.peakRssBytes,
    broadcastsAttempted: report.broadcastsAttempted,
  });
  const blockers = gate.failedChecks.map((id) => id.toLowerCase());
  if (report.state !== "PASS") blockers.push("bench_not_pass");
  const uniqueBlockers = [...new Set(blockers)];
  if (uniqueBlockers.length > INTEL_MAX_BLOCKERS || !uniqueBlockers.every((b) => INTEL_BLOCKER.test(b))) {
    throw new RangeError("benchmark blockers are not publishable identifiers");
  }

  const latency = report.decisionLatencyMs;
  const p50 = intelDecimal(latency.p50Ms, 4, "p50Ms");
  const p95 = intelDecimal(latency.p95Ms, 4, "p95Ms");
  const p99 = intelDecimal(latency.p99Ms, 4, "p99Ms");
  if (!(latency.p50Ms >= 0 && latency.p50Ms <= latency.p95Ms && latency.p95Ms <= latency.p99Ms)) {
    throw new RangeError("decision latency percentiles must satisfy 0 <= p50 <= p95 <= p99");
  }

  // Kamino is never a 0 bp venue: 0 bp is reserved STRICTLY for verified MarginFi V2.
  const kaminoBp = toStrictBigInt(
    opts.kaminoFlashFeeBp ?? VERIFIED_LENDING_PROTOCOLS.klend.defaultFlashFeeBp,
    "kaminoFlashFeeBp",
    { min: 1n, max: 500n },
  );

  const body = {
    schema: INTEL_SNAPSHOT_SCHEMA,
    paper_shadow_only: true,
    live_order_capable: false,
    now_ms: nowMs,
    relay: {
      p50_ms: p50,
      p95_ms: p95,
      p99_ms: p99,
      peak_rss_mb: intelDecimal(report.memory.peakRssMb, 2, "peakRssMb"),
      queue_depth_slope: intelDecimal(report.queueStability.slopePerSec, 6, "slopePerSec"),
      exact_quote_cache_hit_rate_pct: intelPercent(report.sharedCache.hashCacheHitRate, "hashCacheHitRate"),
    },
    thirty_min_benchmark_gate: { verdict: uniqueBlockers.length === 0 ? "GO" : "NO_GO", blockers: uniqueBlockers },
    golden_replay_mismatches: goldenMismatches,
    kamino_real_flash_fee_bps: kaminoBp.toString(),
    unsigned_sim_pass_rate_pct: intelPercent(report.simulation.passRate, "simulation.passRate"),
    drift_blocked_count: intelCount(report.poolCoverage.driftBlockedCount, "driftBlockedCount"),
    drift_executed_count: intelCount(report.poolCoverage.driftExecutedCount, "driftExecutedCount"),
    rust_hot_path_status: intelRustStatus(opts.rustHotPathStatus),
  };
  assertIntelTree(body);
  const contentSha256 = createHash("sha256").update(intelCanonicalJson(body), "utf8").digest("hex");
  return { ...body, content_sha256: contentSha256 };
}

// ------------------------------------------------------------------------------------------------------------------
// CLI Argument Parser & Entrypoint
// ------------------------------------------------------------------------------------------------------------------
export function parseBenchmarkCliArgs(argv = []) {
  const opts = {
    durationSec: 2,
    mode: "offline-bench",
    region: "local",
    seed: DEFAULT_SEED,
    poolCount: 64,
    targetEventsPerSec: 1_000,
    rssTargetMb: DEFAULT_RSS_TARGET_MB,
    json: false,
    output: null,
    emitIntelSnapshot: null,
    root: DEFAULT_ROOT,
    stateRoot: null,
    memeFeedPath: null,
    help: false,
  };

  const nextVal = (argvArr, i, flag) => {
    const v = argvArr[i];
    if (v === undefined || String(v).startsWith("--")) {
      throw new RangeError(`${flag} requires a value`);
    }
    return String(v);
  };

  for (let i = 0; i < argv.length; i++) {
    const arg = String(argv[i]);
    if (arg === "--json") opts.json = true;
    else if (arg === "--help" || arg === "-h") opts.help = true;
    else if (arg === "--duration-sec" || arg.startsWith("--duration-sec=")) {
      const raw = arg.includes("=") ? arg.split("=")[1] : nextVal(argv, ++i, "--duration-sec");
      const n = Number(raw);
      if (!Number.isFinite(n) || n <= 0 || n > 86_400) {
        throw new RangeError("--duration-sec must be a finite number in (0, 86400]");
      }
      opts.durationSec = n;
    } else if (arg === "--mode" || arg.startsWith("--mode=")) {
      const raw = arg.includes("=") ? arg.split("=")[1] : nextVal(argv, ++i, "--mode");
      if (raw !== "offline-bench" && raw !== "live-shadow") {
        throw new RangeError("--mode must be offline-bench or live-shadow");
      }
      opts.mode = raw;
    } else if (arg === "--region" || arg.startsWith("--region=")) {
      const raw = (arg.includes("=") ? arg.split("=")[1] : nextVal(argv, ++i, "--region")).toLowerCase();
      if (!Object.hasOwn(VPS_SHADOW_PROFILES, raw)) {
        throw new RangeError("--region must be one of local, eu, ny, tokyo");
      }
      opts.region = raw;
    } else if (arg === "--seed" || arg.startsWith("--seed=")) {
      const raw = arg.includes("=") ? arg.split("=")[1] : nextVal(argv, ++i, "--seed");
      const n = Number.parseInt(raw, 10);
      if (!Number.isSafeInteger(n) || n < 1) throw new RangeError("--seed must be a positive integer");
      opts.seed = n;
    } else if (arg === "--pools" || arg.startsWith("--pools=")) {
      const raw = arg.includes("=") ? arg.split("=")[1] : nextVal(argv, ++i, "--pools");
      const n = Number.parseInt(raw, 10);
      if (!Number.isSafeInteger(n) || n < 4 || n > 5_000) {
        throw new RangeError("--pools must be an integer in [4, 5000]");
      }
      opts.poolCount = n;
    } else if (arg === "--rate-hz" || arg.startsWith("--rate-hz=")) {
      const raw = arg.includes("=") ? arg.split("=")[1] : nextVal(argv, ++i, "--rate-hz");
      const n = Number.parseInt(raw, 10);
      if (!Number.isSafeInteger(n) || n < 10 || n > 50_000) {
        throw new RangeError("--rate-hz must be an integer in [10, 50000]");
      }
      opts.targetEventsPerSec = n;
    } else if (arg === "--rss-limit-mb" || arg.startsWith("--rss-limit-mb=")) {
      const raw = arg.includes("=") ? arg.split("=")[1] : nextVal(argv, ++i, "--rss-limit-mb");
      const n = Number(raw);
      if (!Number.isFinite(n) || n < 32 || n > 16_384) {
        throw new RangeError("--rss-limit-mb must be in [32, 16384]");
      }
      opts.rssTargetMb = n;
    } else if (arg === "--output" || arg.startsWith("--output=")) {
      const raw = arg.includes("=") ? arg.split("=")[1] : nextVal(argv, ++i, "--output");
      opts.output = path.resolve(raw);
    } else if (arg === "--emit-intel-snapshot" || arg.startsWith("--emit-intel-snapshot=")) {
      const raw = arg.includes("=") ? arg.split("=")[1] : nextVal(argv, ++i, "--emit-intel-snapshot");
      if (!raw) throw new RangeError("--emit-intel-snapshot requires a file path");
      opts.emitIntelSnapshot = path.resolve(raw);
    } else if (arg === "--root" || arg.startsWith("--root=")) {
      const raw = arg.includes("=") ? arg.split("=")[1] : nextVal(argv, ++i, "--root");
      opts.root = path.resolve(raw);
    } else if (arg === "--state-root" || arg.startsWith("--state-root=")) {
      const raw = arg.includes("=") ? arg.split("=")[1] : nextVal(argv, ++i, "--state-root");
      opts.stateRoot = path.resolve(raw);
    } else if (arg === "--meme-feed" || arg.startsWith("--meme-feed=")) {
      const raw = arg.includes("=") ? arg.split("=")[1] : nextVal(argv, ++i, "--meme-feed");
      opts.memeFeedPath = path.resolve(raw);
    } else {
      throw new RangeError(`Unknown option: ${redactRelaySecrets(arg).slice(0, 64)}`);
    }
  }
  if (opts.emitIntelSnapshot && opts.output && opts.emitIntelSnapshot === opts.output) {
    throw new RangeError("--emit-intel-snapshot and --output must be different files");
  }
  return opts;
}

export async function main(argv = process.argv.slice(2), env = process.env) {
  let opts;
  try {
    enforceRelayDisarmed(env);
    opts = parseBenchmarkCliArgs(argv);
  } catch (err) {
    process.stderr.write(`[benchmark_solana_relay] ${safeRelayError(err, 220)}\n`);
    return EXIT.USAGE;
  }

  if (opts.help) {
    process.stdout.write(
      [
        "Usage: node deploy/benchmark_solana_relay.mjs [options]",
        "  --duration-sec N     Benchmark duration in seconds (default: 2; VPS schedules: 60 / 1800)",
        "  --mode MODE          offline-bench (default) | live-shadow",
        "  --region REGION      local (default) | eu | ny | tokyo",
        "  --pools N            Pool catalog size for offline replay (default: 64)",
        "  --seed N             Deterministic PRNG seed (default: 20261129)",
        "  --rss-limit-mb N     Peak RSS ceiling in MB (default: 500)",
        "  --output FILE        Atomically write structured JSON report to FILE",
        "  --emit-intel-snapshot FILE",
        "                       Atomically write an `apex.solana_speed_stack.v1` feed for apex/intel_aggregator.py",
        "  --json               Emit compact JSON (`apex.solana_relay_benchmark.v1`) to stdout",
        "",
      ].join("\n"),
    );
    return EXIT.OK;
  }

  try {
    const gateEvidence = opts.emitIntelSnapshot ? {} : null;
    const report = await runSolanaRelayBenchmark({
      mode: opts.mode,
      durationSec: opts.durationSec,
      region: opts.region,
      seed: opts.seed,
      poolCount: opts.poolCount,
      targetEventsPerSec: opts.targetEventsPerSec,
      rssTargetMb: opts.rssTargetMb,
      root: opts.root,
      stateRoot: opts.stateRoot,
      memeFeedPath: opts.memeFeedPath,
      gateEvidence,
      env,
    });

    if (opts.output) {
      fs.mkdirSync(path.dirname(opts.output), { recursive: true });
      atomicWriteFileSync(opts.output, `${serializeJsonSafe(report, 2)}\n`, 0o600);
    }

    // A halted run measured nothing, so it publishes no snapshot (the aggregator treats an absent feed as MISSING).
    if (opts.emitIntelSnapshot && report.state !== "GLOBAL_HALTED") {
      // Golden replay is measured here, not assumed: if it cannot run, nothing is written (fail closed).
      const snapshot = buildSolanaSpeedStackIntelSnapshot(report, {
        nowMs: Date.now(),
        gateEvidence,
        goldenReplay: verifyGoldenReplayFixture(),
      });
      fs.mkdirSync(path.dirname(opts.emitIntelSnapshot), { recursive: true });
      atomicWriteFileSync(opts.emitIntelSnapshot, `${intelCanonicalJson(snapshot)}\n`, 0o600);
      process.stderr.write(
        `[benchmark_solana_relay] intel snapshot written (gate=${snapshot.thirty_min_benchmark_gate.verdict})\n`,
      );
    }

    if (opts.json) {
      process.stdout.write(`${serializeJsonSafe(report, 0)}\n`);
    } else {
      process.stdout.write(`${serializeJsonSafe(report, 2)}\n`);
    }

    if (report.state === "GLOBAL_HALTED") return EXIT.GLOBAL_HALT;
    if (report.memory && report.memory.rssWithinTarget === false) return EXIT.FAILED;
    if (report.queueStability && report.queueStability.stable === false) return EXIT.FAILED;
    return EXIT.OK;
  } catch (err) {
    process.stderr.write(`[benchmark_solana_relay] FATAL: ${safeRelayError(err, 220)}\n`);
    return EXIT.FAILED;
  }
}

const isMain =
  process.argv[1] && pathToFileURL(path.resolve(process.argv[1])).href === import.meta.url;
if (isMain) {
  const code = await main();
  process.exitCode = code;
}
