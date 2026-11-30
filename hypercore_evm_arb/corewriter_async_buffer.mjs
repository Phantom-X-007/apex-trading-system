#!/usr/bin/env node
/**
 * APEX Wave 41-C — HyperEVM <-> HyperCore Async `CoreWriter` Settlement-Lag Buffer &
 * Adverse-Move Risk-Reserve Calculator (Pure Lane A, `hypercore_evm_arb/`).
 *
 * Mirrors Wave 37 Primitive 2 + `FL05` (`apex/atomic_flash_loan_engine.py`) as an executable,
 * zero-dependency, exact-BigInt Node.js hot-path module inside `hypercore_evm_arb/`:
 *   - Explicitly enforces `COREWRITER_SETTLEMENT_MODE = "ASYNCHRONOUS"`, `singleTxAtomic = false`,
 *     and `repaysFlash = false` so `FL05` NEVER assumes instant atomic settlement across EVM <-> Core!
 *   - Models cross-domain settlement lag (`evmBlockLatencyMs + coreSettlementBlocks * coreBlockLatencyMs + bridgeQueueDelayMs`),
 *     computes conservative exact-BigInt adverse-price volatility buffer in bps (`ceil(z * sigma_1d * sqrt(delay / 86400s))`)
 *     using integer square root (`isqrt`), and validates HyperCore perp hedge taker fee + HYPE gas reserve!
 *   - Enforces HyperEVM `2,700,000` small-block gas cap, `<= 10,000 ms` max CoreWriter delay,
 *     atomic EVM-only flash-loan repayment invariant, and `HYPERCORE_ARB_LIVE_ARMED=0` disarmed guard.
 */

import fs from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

import {
  BPS,
  BROADCAST_CAPABLE,
  HYPEREVM_CHAIN_ID,
  SafetyError,
  USD_MICRO,
  WAD,
  assertDisarmed,
  ceilDiv,
  computeGasCostUsdMicro,
  formatScaled,
  freshnessSkip,
  isqrt,
  reqBig,
  reqBool,
  reqBps,
  reqInt,
  reqPos,
} from "./rpc_safety.mjs";

export const SCHEMA = "apex.hypercore_evm_arb.corewriter_async_buffer.v1";
export const LIVE_BROADCAST_CAPABLE = BROADCAST_CAPABLE; // false
export const ENV_LIVE_ARMED_KEY = "HYPERCORE_ARB_LIVE_ARMED";

export { HYPEREVM_CHAIN_ID, BPS, WAD, USD_MICRO, SafetyError };

// Canonical HyperEVM & FL05 CoreWriter protocol constants
export const HYPEREVM_SMALL_BLOCK_GAS_CAP = 2_700_000n;
export const HYPEREVM_SMALL_BLOCK_MS = 1_000;
export const HYPERCORE_BLOCK_MS = 200;
export const MAX_COREWRITER_DELAY_MS = 10_000;
export const COREWRITER_SETTLEMENT_MODE = "ASYNCHRONOUS";
export const COREWRITER_SINGLE_TX_ATOMIC = false;
export const COREWRITER_REPAYS_FLASH = false;

export const DEFAULT_MIN_HYPE_GAS_RESERVE_WEI = 1_000_000_000_000_000_000n; // 1.00 HYPE reserve floor
export const DEFAULT_CORE_PERP_TAKER_FEE_BP = 5n; // conservative ceil of 4.5 bp HL base perp taker
export const DEFAULT_SIGMA_1D_BP = 500n; // 5.00% daily realized/implied volatility
export const DEFAULT_BUFFER_Z_SCALE100 = 300n; // 3.00 sigma adverse-move buffer
export const DAY_MS_BIG = 86_400_000n;
const SQRT_SCALE = 1_000_000_000n; // 1e9 precision for integer sqrt ratio

/** Exact ceiling integer square root: smallest BigInt r with r*r >= n. */
export function isqrtCeil(n) {
  reqBig("n", n, { min: 0n, max: 10n ** 60n });
  if (n === 0n) return 0n;
  const r = isqrt(n);
  return r * r === n ? r : r + 1n;
}

/**
 * Pure-BigInt adverse-move volatility buffer calculator over an asynchronous CoreWriter delay window:
 *   adverseMoveBufferBp = ceil( (zScale100 / 100) * sigma1dBp * sqrt(totalDelayMs / 86_400_000) )
 * Plus optional discrete jump/slippage cushion in bps.
 */
export function computeAdverseMoveBuffer({
  totalDelayMs,
  sigma1dBp = DEFAULT_SIGMA_1D_BP,
  zScale100 = DEFAULT_BUFFER_Z_SCALE100,
  residualNotionalUsdMicro,
  extraJumpCushionBp = 0n,
} = {}) {
  const delayMs = reqInt("totalDelayMs", totalDelayMs, { min: 1, max: 3_600_000 });
  const sigmaBp = reqBig("sigma1dBp", sigma1dBp, { min: 1n, max: 50_000n }); // up to 500% daily vol
  const z100 = reqBig("zScale100", zScale100, { min: 100n, max: 1_000n }); // z in [1.0, 10.0]
  const notional = reqBig("residualNotionalUsdMicro", residualNotionalUsdMicro, { min: 0n });
  const jumpBp = reqBps("extraJumpCushionBp", extraJumpCushionBp, { max: 5_000n });

  // ceil( sqrt(delayMs / DAY_MS) * 1e9 ) = isqrtCeil( ceil(delayMs * 1e18 / DAY_MS) )
  const ratioScaled1e18Ceil = ceilDiv(BigInt(delayMs) * SQRT_SCALE * SQRT_SCALE, DAY_MS_BIG);
  const sqrtRatioScaled1e9 = isqrtCeil(ratioScaled1e18Ceil);
  const volBufferBp = ceilDiv(z100 * sigmaBp * sqrtRatioScaled1e9, 100n * SQRT_SCALE);
  const totalAdverseBufferBp = volBufferBp + jumpBp;
  const adverseMoveReserveUsdMicro = ceilDiv(notional * totalAdverseBufferBp, BPS);

  return {
    totalDelayMs: delayMs,
    sigma1dBp: sigmaBp,
    zScale100: z100,
    volBufferBp,
    extraJumpCushionBp: jumpBp,
    adverseMoveBufferBp: totalAdverseBufferBp,
    residualNotionalUsdMicro: notional,
    adverseMoveReserveUsdMicro,
    adverseMoveReserveUsd: formatScaled(adverseMoveReserveUsdMicro, 6),
  };
}

/**
 * Evaluates a non-atomic HyperEVM <-> HyperCore `CoreWriter` FL05 residual-hedged execution plan.
 *
 * Fail-closed invariants:
 *   1. `HYPERCORE_ARB_LIVE_ARMED` MUST be `"0"` (or unset).
 *   2. NEVER assumes instant atomic settlement across EVM <-> Core: any request setting
 *      `assumeAtomicSettlement=true`, `requireSingleTxAtomic=true`, or `repaysFlashViaCoreWriter=true`
 *      is hard-refused immediately (`COREWRITER_NON_ATOMIC_INSTANT_SETTLEMENT_REFUSED`).
 *   3. Flash loan principal + fee MUST be 100% repayable from atomic HyperEVM legs alone.
 *   4. Models total bridge settlement lag (`evmBlockLatencyMs + coreSettlementBlocks * coreBlockLatencyMs + bridgeQueueDelayMs`),
 *      refusing `0 ms` (impossible zero-latency cross-domain assumption) and `> 10,000 ms`.
 *   5. Enforces HyperEVM `2,700,000` small-block gas cap and HYPE gas reserve floor (`>= txGasCostWei + minHypeGasReserveWei`).
 *   6. Deducts adverse-move volatility reserve + Core perp hedge taker fee + gas + safety margin in exact BigInt.
 */
export function evaluateCoreWriterAsyncBuffer({
  asset = "HYPE",
  direction = "DISCOUNT",
  settlementMode = "COREWRITER_HEDGED_RESIDUAL",
  assumeAtomicSettlement = false,
  requireSingleTxAtomic = false,
  repaysFlashViaCoreWriter = false,
  evmBlockLatencyMs = HYPEREVM_SMALL_BLOCK_MS,
  coreSettlementBlocks = 4,
  coreBlockLatencyMs = HYPERCORE_BLOCK_MS,
  bridgeQueueDelayMs = 1_200,
  corewriterDelayMsOverride = null,
  sigma1dBp = DEFAULT_SIGMA_1D_BP,
  zScale100 = DEFAULT_BUFFER_Z_SCALE100,
  extraJumpCushionBp = 2n,
  coreTakerFeeBp = DEFAULT_CORE_PERP_TAKER_FEE_BP,
  flashPrincipalUsdMicro,
  flashFeeUsdMicro = 0n,
  atomicEvmRepaymentUsdMicro,
  residualNotionalUsdMicro,
  grossEdgeUsdMicro,
  minNetProfitUsdMicro = 1n * USD_MICRO,
  safetyMarginUsdMicro = 500_000n, // $0.50
  estimatedGasUnits = 640_000n,
  gasPriceWei = 100_000_000n, // 0.1 gwei
  hypeUsdMicro = 25n * USD_MICRO,
  hypeGasReserveWei = 2_000_000_000_000_000_000n, // 2.0 HYPE
  minHypeGasReserveWei = DEFAULT_MIN_HYPE_GAS_RESERVE_WEI,
  quoteTsMs = 1_795_996_799_500,
  coreMarkTsMs = 1_795_996_799_600,
  nowMs = 1_795_996_800_000,
  maxTelemetryAgeMs = 5_000,
  env = process.env,
} = {}) {
  assertDisarmed(env);

  if (typeof asset !== "string" || !asset.trim()) throw new SafetyError("INVALID_INPUT", "asset must be non-empty string");
  if (typeof direction !== "string" || !["DISCOUNT", "PREMIUM"].includes(direction)) {
    throw new SafetyError("INVALID_INPUT", "direction must be DISCOUNT or PREMIUM");
  }
  if (typeof settlementMode !== "string" || !["ATOMIC_EVM_EXIT", "COREWRITER_HEDGED_RESIDUAL"].includes(settlementMode)) {
    throw new SafetyError("INVALID_INPUT", "settlementMode must be ATOMIC_EVM_EXIT or COREWRITER_HEDGED_RESIDUAL");
  }

  const assumeAtomic = reqBool("assumeAtomicSettlement", assumeAtomicSettlement);
  const reqAtomic = reqBool("requireSingleTxAtomic", requireSingleTxAtomic);
  const repaysViaCore = reqBool("repaysFlashViaCoreWriter", repaysFlashViaCoreWriter);

  const evmLatMs = reqInt("evmBlockLatencyMs", evmBlockLatencyMs, { min: 0, max: 60_000 });
  const coreBlocks = reqInt("coreSettlementBlocks", coreSettlementBlocks, { min: 0, max: 100 });
  const coreBlkMs = reqInt("coreBlockLatencyMs", coreBlockLatencyMs, { min: 1, max: 10_000 });
  const queueMs = reqInt("bridgeQueueDelayMs", bridgeQueueDelayMs, { min: 0, max: 60_000 });
  const totalDelayMs =
    corewriterDelayMsOverride !== null && corewriterDelayMsOverride !== undefined
      ? reqInt("corewriterDelayMsOverride", corewriterDelayMsOverride, { min: 0, max: 3_600_000 })
      : evmLatMs + coreBlocks * coreBlkMs + queueMs;

  const principal = reqPos("flashPrincipalUsdMicro", flashPrincipalUsdMicro);
  const flashFee = reqBig("flashFeeUsdMicro", flashFeeUsdMicro, { min: 0n });
  const atomicRepay = reqBig("atomicEvmRepaymentUsdMicro", atomicEvmRepaymentUsdMicro, { min: 0n });
  const residualNotional = reqBig("residualNotionalUsdMicro", residualNotionalUsdMicro, { min: 0n });
  const grossEdge = reqBig("grossEdgeUsdMicro", grossEdgeUsdMicro, { min: -(10n ** 30n), max: 10n ** 30n });
  const minNet = reqBig("minNetProfitUsdMicro", minNetProfitUsdMicro, { min: 0n });
  const safetyMargin = reqBig("safetyMarginUsdMicro", safetyMarginUsdMicro, { min: 0n });
  const takerBp = reqBps("coreTakerFeeBp", coreTakerFeeBp, { max: 500n });

  const gasUnits = reqPos("estimatedGasUnits", estimatedGasUnits);
  const gasPxWei = reqPos("gasPriceWei", gasPriceWei);
  const hypeUsd = reqPos("hypeUsdMicro", hypeUsdMicro);
  const hypeReserve = reqBig("hypeGasReserveWei", hypeGasReserveWei, { min: 0n });
  const minHypeReserve = reqPos("minHypeGasReserveWei", minHypeGasReserveWei);

  const qTs = reqInt("quoteTsMs", quoteTsMs, { min: 1 });
  const mTs = reqInt("coreMarkTsMs", coreMarkTsMs, { min: 1 });
  const clockMs = reqInt("nowMs", nowMs, { min: 1 });
  const maxAge = reqInt("maxTelemetryAgeMs", maxTelemetryAgeMs, { min: 0, max: 300_000 });

  const reasons = [];

  // Hard Non-Atomic Invariant: CoreWriter is NEVER single-tx atomic and NEVER repays flash loans!
  if (assumeAtomic || reqAtomic || repaysViaCore) {
    reasons.push("COREWRITER_NON_ATOMIC_INSTANT_SETTLEMENT_REFUSED");
  }
  if (settlementMode === "COREWRITER_HEDGED_RESIDUAL" && direction !== "DISCOUNT") {
    reasons.push("COREWRITER_MODE_DISCOUNT_ONLY");
  }
  if (gasUnits > HYPEREVM_SMALL_BLOCK_GAS_CAP) {
    reasons.push("HYPEREVM_SMALL_BLOCK_2_7M_GAS_CAP_EXCEEDED");
  }

  // Freshness checks
  const qSkip = freshnessSkip(qTs, clockMs, maxAge);
  if (qSkip) reasons.push(`QUOTE_${qSkip}`);
  const mSkip = freshnessSkip(mTs, clockMs, maxAge);
  if (mSkip) reasons.push(`CORE_MARK_${mSkip}`);

  // Delay bounds check (zero delay is impossible for async CoreWriter bridge; > 10s exceeds FL05 bound)
  if (settlementMode === "COREWRITER_HEDGED_RESIDUAL") {
    if (totalDelayMs <= 0) reasons.push("COREWRITER_ZERO_DELAY_ASSUMPTION_REFUSED");
    else if (totalDelayMs > MAX_COREWRITER_DELAY_MS) reasons.push("COREWRITER_DELAY_ABOVE_10S_MAX");
  }

  // HYPE gas reserve floor guard
  const txGasCostWei = gasUnits * gasPxWei;
  const txGasCostUsdMicro = computeGasCostUsdMicro({ gasUnits, gasPriceWei: gasPxWei, hypeUsdMicro: hypeUsd });
  const hypeReserveAfterTxWei = hypeReserve - txGasCostWei;
  if (hypeReserve < minHypeReserve || hypeReserveAfterTxWei < minHypeReserve) {
    reasons.push("HYPE_GAS_RESERVE_BELOW_FLOOR");
  }

  // Flash loan MUST be 100% repayable from atomic HyperEVM legs alone
  const requiredFlashRepay = principal + flashFee;
  const atomicRepayable = atomicRepay >= requiredFlashRepay;
  if (!atomicRepayable) {
    reasons.push("FLASH_NOT_REPAYABLE_FROM_ATOMIC_EVM_LEGS");
  }

  // Adverse-move volatility buffer & hedge fee calculation (pure BigInt)
  const delayForCalc = totalDelayMs > 0 ? totalDelayMs : 1;
  const bufferCalc =
    settlementMode === "COREWRITER_HEDGED_RESIDUAL"
      ? computeAdverseMoveBuffer({
          totalDelayMs: delayForCalc,
          sigma1dBp,
          zScale100,
          residualNotionalUsdMicro: residualNotional,
          extraJumpCushionBp,
        })
      : {
          totalDelayMs: 0,
          sigma1dBp,
          zScale100,
          volBufferBp: 0n,
          extraJumpCushionBp: 0n,
          adverseMoveBufferBp: 0n,
          residualNotionalUsdMicro: 0n,
          adverseMoveReserveUsdMicro: 0n,
          adverseMoveReserveUsd: "0",
        };

  const coreHedgeTakerFeeUsdMicro =
    settlementMode === "COREWRITER_HEDGED_RESIDUAL" ? ceilDiv(residualNotional * takerBp, BPS) : 0n;
  const requiredRiskReserveUsdMicro =
    bufferCalc.adverseMoveReserveUsdMicro + coreHedgeTakerFeeUsdMicro + txGasCostUsdMicro + safetyMargin;
  const netExpectedProfitUsdMicro = grossEdge - flashFee - requiredRiskReserveUsdMicro;

  if (netExpectedProfitUsdMicro < minNet) {
    reasons.push("NET_PROFIT_BELOW_ASYNC_BUFFER_FLOOR");
  }

  const uniqueReasons = [...new Set(reasons)];
  const accepted = uniqueReasons.length === 0;

  return {
    schema: SCHEMA,
    ok: accepted,
    accepted,
    failClosed: !accepted,
    liveArmed: false,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    broadcastsAttempted: 0,
    chainId: HYPEREVM_CHAIN_ID,
    asset: asset.trim(),
    direction,
    settlementMode,
    corewriterSettlementMode: COREWRITER_SETTLEMENT_MODE,
    corewriterSingleTxAtomic: COREWRITER_SINGLE_TX_ATOMIC,
    corewriterRepaysFlash: COREWRITER_REPAYS_FLASH,
    atomicEvmFlashRepayable: atomicRepayable,
    status: accepted ? "FL05_ASYNC_BUFFERED_APPROVED" : `REJECTED_${uniqueReasons[0]}`,
    reasons: uniqueReasons,
    totalDelayMs,
    maxCoreWriterDelayMs: MAX_COREWRITER_DELAY_MS,
    adverseMoveBufferBp: bufferCalc.adverseMoveBufferBp,
    adverseMoveReserveUsdMicro: bufferCalc.adverseMoveReserveUsdMicro,
    adverseMoveReserveUsd: bufferCalc.adverseMoveReserveUsd,
    coreHedgeTakerFeeUsdMicro,
    txGasCostWei,
    txGasCostUsdMicro,
    hypeGasReserveWei: hypeReserve,
    minHypeGasReserveWei: minHypeReserve,
    hypeReserveAfterTxWei,
    hypeGasReserveHealthy: hypeReserve >= minHypeReserve && hypeReserveAfterTxWei >= minHypeReserve,
    requiredRiskReserveUsdMicro,
    requiredRiskReserveUsd: formatScaled(requiredRiskReserveUsdMicro, 6),
    grossEdgeUsdMicro: grossEdge,
    flashFeeUsdMicro: flashFee,
    netExpectedProfitUsdMicro,
    netExpectedProfitUsd: formatScaled(netExpectedProfitUsdMicro, 6),
  };
}

// -----------------------------------------------------------------------------
// Deterministic Self-Check Suite (called by deploy/soak_all_bots.mjs)
// -----------------------------------------------------------------------------

export function runSelfCheck(env = { HYPERCORE_ARB_LIVE_ARMED: "0" }) {
  const checks = [];
  const add = (id, ok, detail) => checks.push({ id, ok: ok === true, detail });

  const baseReq = {
    asset: "HYPE",
    direction: "DISCOUNT",
    settlementMode: "COREWRITER_HEDGED_RESIDUAL",
    evmBlockLatencyMs: 1_000,
    coreSettlementBlocks: 5,
    coreBlockLatencyMs: 200,
    bridgeQueueDelayMs: 3_000, // total 5,000 ms
    sigma1dBp: 500n, // 5% daily sigma
    zScale100: 300n, // 3-sigma
    extraJumpCushionBp: 2n,
    flashPrincipalUsdMicro: 50_000n * USD_MICRO,
    flashFeeUsdMicro: 0n,
    atomicEvmRepaymentUsdMicro: 50_000n * USD_MICRO,
    residualNotionalUsdMicro: 10_000n * USD_MICRO,
    grossEdgeUsdMicro: 120n * USD_MICRO, // $120 gross edge
    minNetProfitUsdMicro: 5n * USD_MICRO,
    safetyMarginUsdMicro: 2n * USD_MICRO,
    estimatedGasUnits: 640_000n,
    gasPriceWei: 100_000_000n,
    hypeUsdMicro: 25n * USD_MICRO,
    hypeGasReserveWei: 2_000_000_000_000_000_000n, // 2.0 HYPE
    env,
  };

  // 1. Valid buffered FL05 CoreWriter plan passes with exact BigInt risk reserve
  const good = evaluateCoreWriterAsyncBuffer(baseReq);
  add(
    "fl05_async_buffered_plan_passes",
    good.accepted &&
      good.corewriterSettlementMode === "ASYNCHRONOUS" &&
      good.corewriterSingleTxAtomic === false &&
      good.totalDelayMs === 5_000 &&
      good.adverseMoveBufferBp === 14n && // ceil(11.41) = 12 + 2 jump = 14 bp
      good.netExpectedProfitUsdMicro > 0n,
    `delay=${good.totalDelayMs}ms bufBp=${good.adverseMoveBufferBp} netUsd=${good.netExpectedProfitUsd}`,
  );

  // 2. Hard refusal when caller assumes instant atomic CoreWriter settlement
  const atomicAssumption = evaluateCoreWriterAsyncBuffer({ ...baseReq, assumeAtomicSettlement: true });
  const singleTxReq = evaluateCoreWriterAsyncBuffer({ ...baseReq, requireSingleTxAtomic: true });
  const repayViaCore = evaluateCoreWriterAsyncBuffer({ ...baseReq, repaysFlashViaCoreWriter: true });
  add(
    "instant_atomic_assumption_refused",
    !atomicAssumption.accepted &&
      atomicAssumption.reasons.includes("COREWRITER_NON_ATOMIC_INSTANT_SETTLEMENT_REFUSED") &&
      !singleTxReq.accepted &&
      !repayViaCore.accepted,
    `status=${atomicAssumption.status}`,
  );

  // 3. Zero-delay and >10s delay both refused
  const zeroDelay = evaluateCoreWriterAsyncBuffer({ ...baseReq, corewriterDelayMsOverride: 0 });
  const slowDelay = evaluateCoreWriterAsyncBuffer({ ...baseReq, corewriterDelayMsOverride: 15_000 });
  add(
    "delay_bounds_enforced",
    !zeroDelay.accepted &&
      zeroDelay.reasons.includes("COREWRITER_ZERO_DELAY_ASSUMPTION_REFUSED") &&
      !slowDelay.accepted &&
      slowDelay.reasons.includes("COREWRITER_DELAY_ABOVE_10S_MAX"),
    `zero=${zeroDelay.reasons[0]} slow=${slowDelay.reasons[0]}`,
  );

  // 4. HyperEVM 2.7M small-block gas cap enforced
  const overGas = evaluateCoreWriterAsyncBuffer({ ...baseReq, estimatedGasUnits: 2_800_000n });
  add(
    "hyperevm_2_7m_gas_cap_enforced",
    !overGas.accepted && overGas.reasons.includes("HYPEREVM_SMALL_BLOCK_2_7M_GAS_CAP_EXCEEDED"),
    `status=${overGas.status}`,
  );

  // 5. HYPE gas reserve floor enforced
  const lowHype = evaluateCoreWriterAsyncBuffer({ ...baseReq, hypeGasReserveWei: 400_000_000_000_000_000n }); // 0.4 HYPE < 1.0 HYPE floor
  add(
    "hype_gas_reserve_floor_enforced",
    !lowHype.accepted && !lowHype.hypeGasReserveHealthy && lowHype.reasons.includes("HYPE_GAS_RESERVE_BELOW_FLOOR"),
    `status=${lowHype.status}`,
  );

  // 6. Atomic EVM flash repayment shortfall refused
  const shortRepay = evaluateCoreWriterAsyncBuffer({ ...baseReq, atomicEvmRepaymentUsdMicro: 49_000n * USD_MICRO });
  add(
    "atomic_evm_flash_repayment_enforced",
    !shortRepay.accepted && !shortRepay.atomicEvmFlashRepayable && shortRepay.reasons.includes("FLASH_NOT_REPAYABLE_FROM_ATOMIC_EVM_LEGS"),
    `status=${shortRepay.status}`,
  );

  // 7. Disarmed guard enforced
  let armedRejected = false;
  try {
    evaluateCoreWriterAsyncBuffer({ ...baseReq, env: { HYPERCORE_ARB_LIVE_ARMED: "1" } });
  } catch (err) {
    armedRejected = err instanceof SafetyError && err.code === "LIVE_ARMED_REFUSED";
  }
  add("disarmed_guard_enforced", armedRejected, armedRejected ? "refused HYPERCORE_ARB_LIVE_ARMED=1" : "did not refuse");

  const passed = checks.filter((c) => c.ok).length;
  const failed = checks.length - passed;
  return {
    schema: SCHEMA,
    ok: failed === 0,
    live_armed: false,
    live_broadcast_capable: LIVE_BROADCAST_CAPABLE,
    checks_total: checks.length,
    checks_passed: passed,
    checks_failed: failed,
    settlement_mode: COREWRITER_SETTLEMENT_MODE,
    checks,
  };
}

function isDirectRun() {
  try {
    return Boolean(process.argv[1]) && import.meta.url === pathToFileURL(fs.realpathSync(process.argv[1])).href;
  } catch {
    return false;
  }
}

if (isDirectRun()) {
  const args = new Set(process.argv.slice(2));
  if (args.has("--self-check")) {
    const res = runSelfCheck(process.env);
    process.stdout.write(`${JSON.stringify(res, (_k, v) => (typeof v === "bigint" ? v.toString() : v), 2)}\n`);
    process.exitCode = res.ok ? 0 : 1;
  } else {
    process.stderr.write(`usage: node ${path.basename(fileURLToPath(import.meta.url))} --self-check [--json]\n`);
    process.exitCode = 2;
  }
}
