#!/usr/bin/env node
/**
 * APEX Wave 44-A — Base 200ms Flashblocks Sub-Block Priority Fee Band Calibrator
 * & Arbitrum Timeboost Express-Lane Auction Bid EV Curve Evaluator
 * (Pure Lane A, `pga_gas_optimizer/`).
 *
 * Extends Nash PGA tip calibration with:
 *   1. Base `200 ms` Flashblocks sub-block priority fee bands (`1,800 ms` / `10.00x` speedup
 *      vs `2,000 ms` standard Base blocks) clamped strictly by max gas cap, tip share cap,
 *      and minimum net profit floor in exact `BigInt` wei!
 *   2. Arbitrum Timeboost express-lane auction bid EV curves in exact `BigInt` wei:
 *      strictly refuses negative-EV bids (`expressLaneEvWei <= 0n` or `bid >= expectedNetProfitWei`)
 *      and falls back cleanly to standard FCFS (`ARBITRUM_STANDARD_FCFS`, `plannedBidWei: 0n`)
 *      whenever an express-lane bid fails to beat FCFS baseline EV or exceeds the bid-share cap.
 *
 * Guarantees:
 *   - 100% DISARMED (`PGA_LIVE_ARMED=0`), `LIVE_BROADCAST_CAPABLE = false`,
 *     zero private-key signing, zero live RPC broadcast, zero external npm packages.
 *   - Exact `BigInt` wei arithmetic everywhere (ZERO float money bugs!).
 */

import fs from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

import { BPS, GWEI, PgaInputError, floorDiv, toBig } from "./pga_calibrator.mjs";
import { ArmedRefusedError, PGA_LIVE_CAPABLE, assertDisarmed } from "./rpc_race_monitor.mjs";

export const SCHEMA = "apex.pga_gas_optimizer.flashblocks_timeboost_calibrator.v1";
export const LIVE_BROADCAST_CAPABLE = PGA_LIVE_CAPABLE; // strictly false
export const ENV_LIVE_ARMED_KEY = "PGA_LIVE_ARMED";

export const BASE_CHAIN_ID = 8453;
export const ARBITRUM_CHAIN_ID = 42161;
export const BASE_STANDARD_BLOCK_MS = 2_000;
export const BASE_FLASHBLOCKS_SUB_BLOCK_MS = 200;
export const ARBITRUM_EXPRESS_LANE_ADVANTAGE_MS = 200;

export const DEFAULT_TIMEBOOST_CURVE_KNOTS_BP = Object.freeze([500n, 1_000n, 2_000n, 3_000n, 3_500n]);

function reqSafeInt(value, name, min = 0, max = Number.MAX_SAFE_INTEGER) {
  if (typeof value !== "number" || !Number.isSafeInteger(value) || value < min || value > max) {
    throw new PgaInputError(`${name} must be safe integer in [${min}, ${max}]`);
  }
  return value;
}

function strictShareCeilingWei(profitWei, maxShareBp) {
  if (profitWei <= 0n) return 0n;
  const num = profitWei * maxShareBp;
  return num === 0n ? 0n : (num - 1n) / BPS;
}

function clampBig(v, lo, hi) {
  if (hi < lo) return lo;
  if (v < lo) return lo;
  if (v > hi) return hi;
  return v;
}

function percentileBig(sortedAsc, pctBp) {
  const n = sortedAsc.length;
  if (n === 0) return 0n;
  const idx = Math.min(n - 1, Math.max(0, Number(((BigInt(n - 1) * pctBp) + 5_000n) / BPS)));
  return sortedAsc[idx];
}

// -----------------------------------------------------------------------------
// 1. Base 200ms Flashblocks Sub-Block Priority Fee Bands (Exact BigInt Wei)
// -----------------------------------------------------------------------------

export function calibrateBaseFlashblocksPriorityBands({
  baseFeeWei,
  observedPriorityTipsWei = [1_000_000n, 5_000_000n, 15_000_000n, 35_000_000n],
  estGas = 280_000n,
  grossProfitWei,
  minNetProfitWei = 1n,
  maxBidShareBp = 3_500n,
  maxGasPriceWei = 50n * GWEI,
  subBlockIndex = 0,
  flashblocksElapsedMs = 45,
  rpcRttMs = 18,
  env = process.env,
} = {}) {
  assertDisarmed(env);

  const baseFee = toBig(baseFeeWei, "baseFeeWei", { min: 0n });
  const gasUnits = toBig(estGas, "estGas", { min: 21_000n, max: 30_000_000n });
  const grossWei = toBig(grossProfitWei, "grossProfitWei", { min: 0n });
  const minNet = toBig(minNetProfitWei, "minNetProfitWei", { min: 1n });
  const shareBp = toBig(maxBidShareBp, "maxBidShareBp", { min: 1n, max: BPS - 1n });
  const maxGasPx = toBig(maxGasPriceWei, "maxGasPriceWei", { min: 1n });
  const subIdx = reqSafeInt(subBlockIndex, "subBlockIndex", 0, 9);
  const fbElapsed = reqSafeInt(flashblocksElapsedMs, "flashblocksElapsedMs", 0, 10_000);
  const rttMs = reqSafeInt(rpcRttMs, "rpcRttMs", 0, 10_000);

  if (!Array.isArray(observedPriorityTipsWei) || observedPriorityTipsWei.length === 0) {
    throw new PgaInputError("observedPriorityTipsWei must be a non-empty array of BigInt wei");
  }
  const tips = observedPriorityTipsWei
    .map((v, i) => toBig(v, `observedPriorityTipsWei[${i}]`, { min: 0n }))
    .sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));

  const reasons = [];
  if (fbElapsed + rttMs > BASE_FLASHBLOCKS_SUB_BLOCK_MS) {
    reasons.push("BASE_FLASHBLOCKS_200MS_WINDOW_MISSED");
  }
  if (baseFee >= maxGasPx) {
    reasons.push("BASE_FEE_EXCEEDS_MAX_GAS_CAP");
  }

  const baseGasCostWei = baseFee * gasUnits;
  const preTipSurplusWei = grossWei - baseGasCostWei;
  if (preTipSurplusWei <= minNet) {
    reasons.push("SURPLUS_BELOW_MIN_NET_PROFIT");
  }

  const gasCapPriorityWei = maxGasPx > baseFee ? maxGasPx - baseFee : 0n;
  const shareTotalCapWei = strictShareCeilingWei(preTipSurplusWei > 0n ? preTipSurplusWei : 0n, shareBp);
  const sharePriorityCapWei = floorDiv(shareTotalCapWei, gasUnits);
  const profitFloorTotalCapWei = preTipSurplusWei > minNet ? preTipSurplusWei - minNet : 0n;
  const profitFloorPriorityCapWei = floorDiv(profitFloorTotalCapWei, gasUnits);

  let maxPriorityFeeCapWei = gasCapPriorityWei;
  let bindingCap = "MAX_GAS_PRICE";
  if (sharePriorityCapWei < maxPriorityFeeCapWei) {
    maxPriorityFeeCapWei = sharePriorityCapWei;
    bindingCap = "MAX_BID_SHARE";
  }
  if (profitFloorPriorityCapWei < maxPriorityFeeCapWei) {
    maxPriorityFeeCapWei = profitFloorPriorityCapWei;
    bindingCap = "MIN_NET_PROFIT_FLOOR";
  }

  const rawP25 = percentileBig(tips, 2_500n);
  const rawP50 = percentileBig(tips, 5_000n);
  const rawP75 = percentileBig(tips, 7_500n);
  const rawP90 = percentileBig(tips, 9_000n);

  // Sub-block urgency multiplier in exact bps: later sub-blocks in the 2s L2 slot tighten slightly
  const urgencyMultiplierBp = 10_000n + BigInt(subIdx) * 150n; // 1.00x..1.135x
  const scaledTarget = (rawP75 * urgencyMultiplierBp) / BPS;

  const bandConservativeWei = clampBig(rawP25, 0n, maxPriorityFeeCapWei);
  const bandBalancedWei = clampBig(rawP50, 0n, maxPriorityFeeCapWei);
  const bandTargetWei = clampBig(scaledTarget, 0n, maxPriorityFeeCapWei);
  const bandAggressiveWei = clampBig(rawP90, 0n, maxPriorityFeeCapWei);

  const recommendedPriorityFeeWei = bandTargetWei;
  const maxFeePerGasWei = baseFee + recommendedPriorityFeeWei;
  const expectedGasCostWei = maxFeePerGasWei * gasUnits;
  const expectedNetAfterGasWei = grossWei - expectedGasCostWei;
  if (expectedNetAfterGasWei < minNet) {
    reasons.push("NET_PROFIT_AFTER_FLASHBLOCKS_FEE_BELOW_MIN");
  }

  const uniqueReasons = [...new Set(reasons)];
  const accepted = uniqueReasons.length === 0;
  const subBlockRemainingMs = Math.max(0, BASE_FLASHBLOCKS_SUB_BLOCK_MS - (fbElapsed + rttMs));
  const latencyReductionMs = BASE_STANDARD_BLOCK_MS - BASE_FLASHBLOCKS_SUB_BLOCK_MS;

  return {
    schema: SCHEMA,
    accepted,
    failClosed: !accepted,
    decision: accepted ? "BID_FLASHBLOCKS" : "SKIP_FLASHBLOCKS",
    liveArmed: false,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    broadcastsAttempted: 0,
    chain: "base",
    chainId: BASE_CHAIN_ID,
    inclusionPath: accepted ? "BASE_200MS_FLASHBLOCKS" : "NONE",
    subBlockIndex: subIdx,
    subBlockIntervalMs: BASE_FLASHBLOCKS_SUB_BLOCK_MS,
    standardBlockMs: BASE_STANDARD_BLOCK_MS,
    latencyReductionMs,
    speedupFactorX: `${Math.floor(BASE_STANDARD_BLOCK_MS / BASE_FLASHBLOCKS_SUB_BLOCK_MS)}.00x`,
    subBlockRemainingMs,
    baseFeeWei: baseFee,
    estGas: gasUnits,
    grossProfitWei: grossWei,
    preTipSurplusWei,
    bindingCap,
    bandsWei: {
      conservativePriorityFeeWei: accepted ? bandConservativeWei : 0n,
      balancedPriorityFeeWei: accepted ? bandBalancedWei : 0n,
      targetPriorityFeeWei: accepted ? bandTargetWei : 0n,
      aggressivePriorityFeeWei: accepted ? bandAggressiveWei : 0n,
      recommendedPriorityFeeWei: accepted ? recommendedPriorityFeeWei : 0n,
      maxPriorityFeeCapWei: accepted ? maxPriorityFeeCapWei : 0n,
      maxFeePerGasWei: accepted ? maxFeePerGasWei : 0n,
    },
    expectedGasCostWei: accepted ? expectedGasCostWei : 0n,
    expectedNetAfterGasWei: accepted ? expectedNetAfterGasWei : 0n,
    reasons: uniqueReasons,
    status: accepted ? "CALIBRATED_BASE_200MS_FLASHBLOCKS" : `REJECTED_${uniqueReasons[0]}`,
  };
}

// -----------------------------------------------------------------------------
// 2. Arbitrum Timeboost Express-Lane Auction Bid EV Curve (Exact BigInt Wei)
// -----------------------------------------------------------------------------

/**
 * Evaluates an Arbitrum Timeboost express-lane auction bid AND full EV curve in exact `BigInt` wei:
 *   - Strictly refuses negative-EV bids (`expressLaneEvWei <= 0n` or `expressLaneBidWei >= expectedNetProfitWei`)
 *     with `negativeEvRefused: true`, `accepted: false`, `decision: "REJECT_NEGATIVE_EV"`.
 *   - Falls back cleanly to standard FCFS (`ARBITRUM_STANDARD_FCFS`, `plannedBidWei: 0n`,
 *     `decision: "FALLBACK_FCFS"`) whenever express-lane bid EV is positive in isolation but
 *     fails to beat FCFS baseline EV, exceeds `maxBidShareBp`, or falls below `minAuctionBidWei`.
 */
export function evaluateArbitrumTimeboostEvCurve({
  expectedNetProfitWei,
  expressLaneBidWei,
  minAuctionBidWei = 1n,
  minNetProfitWei = 1n,
  maxBidShareBp = 3_500n,
  expressWinProbBp = 8_500n,
  fcfsWinProbBp = 3_000n,
  curveKnotsBp = DEFAULT_TIMEBOOST_CURVE_KNOTS_BP,
  env = process.env,
} = {}) {
  assertDisarmed(env);

  const expProfit = toBig(expectedNetProfitWei, "expectedNetProfitWei", { min: 0n });
  const bidWei = toBig(expressLaneBidWei, "expressLaneBidWei", { min: 0n });
  const minBid = toBig(minAuctionBidWei, "minAuctionBidWei", { min: 0n });
  const minNet = toBig(minNetProfitWei, "minNetProfitWei", { min: 0n });
  const maxShareBp = toBig(maxBidShareBp, "maxBidShareBp", { min: 1n, max: BPS - 1n });
  const expressProb = toBig(expressWinProbBp, "expressWinProbBp", { min: 1n, max: BPS });
  const fcfsProb = toBig(fcfsWinProbBp, "fcfsWinProbBp", { min: 0n, max: BPS });

  const strictBidCeilingWei = strictShareCeilingWei(expProfit, maxShareBp);
  const grossExpressEvWei = floorDiv(expProfit * expressProb, BPS);
  const expressLaneEvWei = grossExpressEvWei - bidWei;
  const fcfsBaselineEvWei = floorDiv(expProfit * fcfsProb, BPS);
  const marginalExpressEvWei = expressLaneEvWei - fcfsBaselineEvWei;

  // Deterministic exact-BigInt EV curve across bid-share knots
  const curvePoints = [];
  let optimalExpressBidWei = 0n;
  let bestCurveMarginalEvWei = 0n;
  for (const knotRaw of curveKnotsBp) {
    const knotBp = toBig(knotRaw, "curveKnotBp", { min: 1n, max: BPS - 1n });
    const kBidWei = floorDiv(expProfit * knotBp, BPS);
    const kExpressEv = grossExpressEvWei - kBidWei;
    const kMarginalEv = kExpressEv - fcfsBaselineEvWei;
    const eligible =
      expProfit > minNet &&
      kBidWei >= minBid &&
      kBidWei <= strictBidCeilingWei &&
      expProfit - kBidWei > minNet &&
      kExpressEv > 0n &&
      kMarginalEv > 0n;
    curvePoints.push({
      bidShareBp: knotBp,
      bidWei: kBidWei,
      expressLaneEvWei: kExpressEv,
      fcfsBaselineEvWei,
      marginalExpressEvWei: kMarginalEv,
      positiveEv: kExpressEv > 0n,
      beatsFcfs: kMarginalEv > 0n,
      eligible,
    });
    if (eligible && kMarginalEv > bestCurveMarginalEvWei) {
      bestCurveMarginalEvWei = kMarginalEv;
      optimalExpressBidWei = kBidWei;
    }
  }

  if (expProfit <= minNet) {
    return {
      schema: SCHEMA,
      accepted: false,
      expressBidAccepted: false,
      negativeEvRefused: true,
      failClosed: true,
      decision: "REJECT_NEGATIVE_EV",
      liveArmed: false,
      liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
      broadcastsAttempted: 0,
      chain: "arbitrum",
      chainId: ARBITRUM_CHAIN_ID,
      inclusionPath: "NONE",
      expressAdvantageMs: ARBITRUM_EXPRESS_LANE_ADVANTAGE_MS,
      expectedNetProfitWei: expProfit,
      expressLaneBidWei: bidWei,
      strictBidCeilingWei,
      expressLaneEvWei,
      fcfsBaselineEvWei,
      marginalExpressEvWei,
      plannedBidWei: 0n,
      netProfitAfterBidWei: 0n,
      optimalExpressBidWei: 0n,
      curvePoints,
      reasons: ["EXPECTED_NET_PROFIT_BELOW_MIN_FLOOR"],
      notes: [],
      status: "REJECTED_EXPECTED_NET_PROFIT_BELOW_MIN_FLOOR",
    };
  }

  const bidNegativeEv = bidWei > 0n && (expressLaneEvWei <= 0n || bidWei >= expProfit);
  if (bidNegativeEv) {
    return {
      schema: SCHEMA,
      accepted: false,
      expressBidAccepted: false,
      negativeEvRefused: true,
      failClosed: true,
      decision: "REJECT_NEGATIVE_EV",
      liveArmed: false,
      liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
      broadcastsAttempted: 0,
      chain: "arbitrum",
      chainId: ARBITRUM_CHAIN_ID,
      inclusionPath: "NONE",
      expressAdvantageMs: ARBITRUM_EXPRESS_LANE_ADVANTAGE_MS,
      expectedNetProfitWei: expProfit,
      expressLaneBidWei: bidWei,
      strictBidCeilingWei,
      expressLaneEvWei,
      fcfsBaselineEvWei,
      marginalExpressEvWei,
      plannedBidWei: 0n,
      netProfitAfterBidWei: 0n,
      optimalExpressBidWei,
      curvePoints,
      reasons: ["TIMEBOOST_NEGATIVE_EV_BID_REFUSED"],
      notes: ["EXPRESS_LANE_NEGATIVE_EV_BID_STRICTLY_REFUSED"],
      status: "REJECTED_TIMEBOOST_NEGATIVE_EV_BID_REFUSED",
    };
  }

  const bidBelowMinAuction = bidWei < minBid || bidWei === 0n;
  const bidExceedsShare = bidWei > strictBidCeilingWei;
  const bidBreachesMinNet = expProfit - bidWei <= minNet;
  const marginalNonPositive = marginalExpressEvWei <= 0n;

  if (!bidBelowMinAuction && !bidExceedsShare && !bidBreachesMinNet && !marginalNonPositive) {
    return {
      schema: SCHEMA,
      accepted: true,
      expressBidAccepted: true,
      negativeEvRefused: false,
      failClosed: false,
      decision: "BID_EXPRESS_LANE",
      liveArmed: false,
      liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
      broadcastsAttempted: 0,
      chain: "arbitrum",
      chainId: ARBITRUM_CHAIN_ID,
      inclusionPath: "ARBITRUM_TIMEBOOST_EXPRESS_LANE",
      expressAdvantageMs: ARBITRUM_EXPRESS_LANE_ADVANTAGE_MS,
      expectedNetProfitWei: expProfit,
      expressLaneBidWei: bidWei,
      strictBidCeilingWei,
      expressLaneEvWei,
      fcfsBaselineEvWei,
      marginalExpressEvWei,
      plannedBidWei: bidWei,
      netProfitAfterBidWei: expProfit - bidWei,
      optimalExpressBidWei,
      curvePoints,
      reasons: [],
      notes: [],
      status: "PLANNED_ARBITRUM_TIMEBOOST_EXPRESS_LANE",
    };
  }

  // Positive absolute EV, but suboptimal vs FCFS or exceeds share/min cap -> clean FCFS fallback
  const fallbackNote = bidExceedsShare
    ? "TIMEBOOST_BID_EXCEEDS_MAX_SHARE_FALLBACK_FCFS"
    : marginalNonPositive
      ? "TIMEBOOST_MARGINAL_EV_BELOW_FCFS_FALLBACK_FCFS"
      : bidBreachesMinNet
        ? "TIMEBOOST_BID_BREACHES_MIN_NET_FALLBACK_FCFS"
        : "TIMEBOOST_NO_ELIGIBLE_BID_FALLBACK_FCFS";

  return {
    schema: SCHEMA,
    accepted: true,
    expressBidAccepted: false,
    negativeEvRefused: false,
    failClosed: false,
    decision: "FALLBACK_FCFS",
    liveArmed: false,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    broadcastsAttempted: 0,
    chain: "arbitrum",
    chainId: ARBITRUM_CHAIN_ID,
    inclusionPath: "ARBITRUM_STANDARD_FCFS",
    expressAdvantageMs: 0,
    expectedNetProfitWei: expProfit,
    expressLaneBidWei: bidWei,
    strictBidCeilingWei,
    expressLaneEvWei,
    fcfsBaselineEvWei,
    marginalExpressEvWei,
    plannedBidWei: 0n,
    netProfitAfterBidWei: expProfit,
    optimalExpressBidWei,
    curvePoints,
    reasons: [],
    notes: [fallbackNote],
    status: "PLANNED_ARBITRUM_STANDARD_FCFS",
  };
}

// -----------------------------------------------------------------------------
// 3. Combined Multi-Chain Next-Gen Gas Calibrator
// -----------------------------------------------------------------------------

export function calibrateFlashblocksAndTimeboost({
  base = null,
  arbitrum = null,
  env = process.env,
} = {}) {
  assertDisarmed(env);

  const baseFlashblocks = base ? calibrateBaseFlashblocksPriorityBands({ ...base, env }) : null;
  const arbitrumTimeboost = arbitrum ? evaluateArbitrumTimeboostEvCurve({ ...arbitrum, env }) : null;

  const reasons = [];
  if (!baseFlashblocks && !arbitrumTimeboost) {
    reasons.push("NO_NEXTGEN_CHAIN_INPUTS");
  }
  if (baseFlashblocks && !baseFlashblocks.accepted) reasons.push(...baseFlashblocks.reasons);
  if (arbitrumTimeboost && !arbitrumTimeboost.accepted) reasons.push(...arbitrumTimeboost.reasons);

  const uniqueReasons = [...new Set(reasons)];
  const ok = uniqueReasons.length === 0;
  return {
    schema: SCHEMA,
    ok,
    failClosed: !ok,
    liveArmed: false,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    broadcastsAttempted: 0,
    baseFlashblocks,
    arbitrumTimeboost,
    reasons: uniqueReasons,
    status: ok ? "MULTICHAIN_NEXTGEN_GAS_CALIBRATED" : `REJECTED_${uniqueReasons[0]}`,
  };
}

// -----------------------------------------------------------------------------
// Deterministic Self-Check Suite (called by deploy/soak_all_bots.mjs)
// -----------------------------------------------------------------------------

export function runSelfCheck(env = { PGA_LIVE_ARMED: "0" }) {
  const checks = [];
  const add = (id, ok, detail) => checks.push({ id, ok: ok === true, detail });

  // 1. Base 200ms Flashblocks priority bands exact BigInt & late window rejection
  const fbOk = calibrateBaseFlashblocksPriorityBands({
    baseFeeWei: 20_000_000n, // 0.02 gwei
    observedPriorityTipsWei: [2_000_000n, 5_000_000n, 15_000_000n, 40_000_000n],
    estGas: 300_000n,
    grossProfitWei: 10_000_000_000_000_000n,
    minNetProfitWei: 1_000_000_000_000_000n,
    maxBidShareBp: 3_500n,
    subBlockIndex: 2,
    flashblocksElapsedMs: 55,
    rpcRttMs: 20,
    env,
  });
  const fbLate = calibrateBaseFlashblocksPriorityBands({
    baseFeeWei: 20_000_000n,
    estGas: 300_000n,
    grossProfitWei: 10_000_000_000_000_000n,
    flashblocksElapsedMs: 185,
    rpcRttMs: 25,
    env,
  });
  add(
    "base_200ms_flashblocks_priority_bands_and_window",
    fbOk.accepted &&
      fbOk.inclusionPath === "BASE_200MS_FLASHBLOCKS" &&
      fbOk.latencyReductionMs === 1_800 &&
      fbOk.bandsWei.recommendedPriorityFeeWei > 0n &&
      fbOk.bandsWei.maxFeePerGasWei === 20_000_000n + fbOk.bandsWei.recommendedPriorityFeeWei &&
      !fbLate.accepted &&
      fbLate.reasons.includes("BASE_FLASHBLOCKS_200MS_WINDOW_MISSED"),
    `recPrioWei=${fbOk.bandsWei.recommendedPriorityFeeWei} late=${fbLate.reasons[0]}`,
  );

  // 2. Arbitrum Timeboost positive-EV express-lane acceptance & EV curve points
  const arbExpress = evaluateArbitrumTimeboostEvCurve({
    expectedNetProfitWei: 12_000_000_000_000_000n,
    expressLaneBidWei: 3_000_000_000_000_000n,
    maxBidShareBp: 3_500n,
    env,
  });
  add(
    "arbitrum_timeboost_positive_ev_and_curve",
    arbExpress.accepted &&
      arbExpress.expressBidAccepted === true &&
      arbExpress.decision === "BID_EXPRESS_LANE" &&
      arbExpress.inclusionPath === "ARBITRUM_TIMEBOOST_EXPRESS_LANE" &&
      arbExpress.expressLaneEvWei === 7_200_000_000_000_000n &&
      arbExpress.marginalExpressEvWei === 3_600_000_000_000_000n &&
      arbExpress.curvePoints.length === 5,
    `evWei=${arbExpress.expressLaneEvWei} marginalWei=${arbExpress.marginalExpressEvWei}`,
  );

  // 3. Arbitrum Timeboost negative-EV bid strictly refused
  const arbNegEv = evaluateArbitrumTimeboostEvCurve({
    expectedNetProfitWei: 12_000_000_000_000_000n,
    expressLaneBidWei: 11_000_000_000_000_000n, // > 85% * 12e15 = 10.2e15 -> negative EV!
    maxBidShareBp: 3_500n,
    env,
  });
  add(
    "arbitrum_timeboost_negative_ev_strictly_refused",
    !arbNegEv.accepted &&
      arbNegEv.negativeEvRefused === true &&
      arbNegEv.decision === "REJECT_NEGATIVE_EV" &&
      arbNegEv.plannedBidWei === 0n &&
      arbNegEv.expressLaneEvWei < 0n &&
      arbNegEv.reasons.includes("TIMEBOOST_NEGATIVE_EV_BID_REFUSED"),
    `negEvWei=${arbNegEv.expressLaneEvWei} reason=${arbNegEv.reasons[0]}`,
  );

  // 4. Arbitrum Timeboost over-share / below-FCFS clean fallback to FCFS
  const arbFcfs = evaluateArbitrumTimeboostEvCurve({
    expectedNetProfitWei: 12_000_000_000_000_000n,
    expressLaneBidWei: 7_000_000_000_000_000n, // positive EV (3.2e15), but < FCFS (3.6e15) & > 35% share -> FCFS fallback!
    maxBidShareBp: 3_500n,
    env,
  });
  add(
    "arbitrum_timeboost_clean_fcfs_fallback",
    arbFcfs.accepted &&
      arbFcfs.expressBidAccepted === false &&
      arbFcfs.decision === "FALLBACK_FCFS" &&
      arbFcfs.inclusionPath === "ARBITRUM_STANDARD_FCFS" &&
      arbFcfs.plannedBidWei === 0n,
    `path=${arbFcfs.inclusionPath} note=${arbFcfs.notes[0]}`,
  );

  // 5. Disarmed guard strictly rejects PGA_LIVE_ARMED=1
  let armedRefused = false;
  try {
    calibrateFlashblocksAndTimeboost({
      base: { baseFeeWei: 20_000_000n, grossProfitWei: 10_000_000_000_000_000n },
      env: { PGA_LIVE_ARMED: "1" },
    });
  } catch (err) {
    armedRefused = err instanceof ArmedRefusedError;
  }
  add("disarmed_guard_enforced", armedRefused, `armedRefused=${armedRefused}`);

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
