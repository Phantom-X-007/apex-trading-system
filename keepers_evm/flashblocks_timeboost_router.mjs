#!/usr/bin/env node
/**
 * APEX Wave 41-C — Base 200ms Flashblocks Sub-Block Sequencer, Arbitrum Timeboost Express-Lane
 * Bid EV Calculator & Ethereum L1 4-Builder Private Fan-Out Planner (Pure Lane A, `keepers_evm/`).
 *
 * Mirrors Wave 37 Primitive 2 (`apex/nextgen_zero_cap_infra_kit.py`) as an executable, zero-dependency,
 * exact-BigInt Node.js hot-path module inside `keepers_evm/`:
 *   - `verifyRevmPreGate(...)`: mandatory local `revm` / `eth_call` simulation gate blocking
 *     reverts, gas breaches, stale block/timestamps, hook/fee-on-transfer slippage, and negative net profit.
 *   - `scoreBaseFlashblocksInclusion(...)`: scores Base `200 ms` Flashblocks sub-block pre-confirmation
 *     advantage vs standard `2,000 ms` Base L2 blocks (`1,800 ms` / `10.00x` speedup).
 *   - `evaluateArbitrumTimeboostBid(...)`: exact-BigInt Arbitrum Timeboost express-lane auction EV
 *     calculator — strictly refuses negative-EV bids and falls back cleanly to standard FCFS when
 *     express-lane bid EV is unfavorable.
 *   - `planFourBuilderBundleFanout(...)`: simultaneous private bundle fan-out across all 4 builders
 *     (`Flashbots`, `Titan`, `Beaver`, `rsync`) with zero public mempool leakage and mandatory `revm` pre-gate.
 *   - Strictly disarmed (`KEEPER_LIVE_ARMED=0`), `LIVE_BROADCAST_CAPABLE = false`, Hard Line 1 clean-edge only.
 */

import fs from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

import { BPS, GWEI, WAD, mulDivDown, mulDivUp, redactUrl } from "./evm_rpc.mjs";
import { assertEvmBackrunBundle } from "./bundle_order_guard.mjs";

export const SCHEMA = "apex.keepers_evm.flashblocks_timeboost_router.v1";
export const LIVE_BROADCAST_CAPABLE = false;
export const ENV_LIVE_ARMED_KEY = "KEEPER_LIVE_ARMED";

export const ETH_L1_CHAIN_ID = 1;
export const BASE_CHAIN_ID = 8453;
export const ARBITRUM_CHAIN_ID = 42161;

export const BASE_STANDARD_BLOCK_MS = 2_000;
export const BASE_FLASHBLOCKS_SUB_BLOCK_MS = 200;
export const ARBITRUM_EXPRESS_LANE_ADVANTAGE_MS = 200;

export const FOUR_PRIVATE_BUILDERS = Object.freeze(["Flashbots", "Titan", "Beaver", "rsync"]);
export const VALID_SIM_ENGINES = Object.freeze(new Set(["local_revm", "local_eth_call"]));

const CLEAN_EDGE_KINDS = Object.freeze(
  new Set(["atomic_arb", "liquidation", "backrun", "ofa_backrun", "keeper", "maker_passive"]),
);
const FORBIDDEN_EDGE_TOKENS = Object.freeze(
  new Set(["sandwich", "frontrun", "front_run", "spoof", "spoofing", "wash", "wash_trade", "wash_volume"]),
);

// -----------------------------------------------------------------------------
// Validation, Errors & Disarmed Guard
// -----------------------------------------------------------------------------

export class RouterValidationError extends Error {
  constructor(code, message) {
    super(`[${code}] ${redactUrl(message)}`);
    this.name = "RouterValidationError";
    this.code = code;
  }
}

export class KeeperLiveArmError extends RouterValidationError {
  constructor(message) {
    super("LIVE_ARMED_REFUSED", message);
    this.name = "KeeperLiveArmError";
  }
}

/** Fail-closed disarmed guard: KEEPER_LIVE_ARMED must be unset, empty, or "0". */
export function assertKeeperDisarmed(env = process.env) {
  const raw = env?.[ENV_LIVE_ARMED_KEY];
  if (raw === undefined || raw === null || raw === "" || raw === "0") {
    return false;
  }
  throw new KeeperLiveArmError(
    `${ENV_LIVE_ARMED_KEY} must be "0" in Pure Lane A dry-run mode (got ${redactUrl(String(raw)).slice(0, 16)})`,
  );
}

function reqBigInt(value, name, { min = null, max = null } = {}) {
  if (typeof value !== "bigint") {
    throw new RouterValidationError("INVALID_BIGINT", `${name} must be a BigInt`);
  }
  if (min !== null && value < min) throw new RouterValidationError("BIGINT_BELOW_MIN", `${name}=${value} < ${min}`);
  if (max !== null && value > max) throw new RouterValidationError("BIGINT_ABOVE_MAX", `${name}=${value} > ${max}`);
  return value;
}

function reqSafeInt(value, name, min = 0, max = Number.MAX_SAFE_INTEGER) {
  if (typeof value !== "number" || !Number.isSafeInteger(value)) {
    throw new RouterValidationError("INVALID_INT", `${name} must be a safe integer`);
  }
  if (value < min || value > max) {
    throw new RouterValidationError("INT_OUT_OF_RANGE", `${name}=${value} outside [${min}, ${max}]`);
  }
  return value;
}

function reqBool(value, name) {
  if (typeof value !== "boolean") {
    throw new RouterValidationError("INVALID_BOOL", `${name} must be boolean`);
  }
  return value;
}

function reqStr(value, name) {
  if (typeof value !== "string" || value.trim().length === 0) {
    throw new RouterValidationError("INVALID_STR", `${name} must be non-empty string`);
  }
  return value.trim();
}

function isForbiddenEdgeKind(kind) {
  const norm = kind.toLowerCase().replace(/-/g, "_");
  if (FORBIDDEN_EDGE_TOKENS.has(norm)) return true;
  return norm.split(/[^a-z0-9]+/).some((tok) => FORBIDDEN_EDGE_TOKENS.has(tok));
}

/**
 * Backrun-only order (hard line 1) read from the SIGNED bundle bytes, never from `opportunityKind`: when the caller hands the
 * signed raw txs (`bundleTxs`) and our signer address, any non-backrun shape is a refusal reason. Without bytes the order is
 * unverified (`bundleOrderVerified: false`); the label can only ever refuse, never prove a shape.
 */
function bundleOrderGate(bundleTxs, ourSignerAddress, foreignSignerAllowlist) {
  if (bundleTxs === null || bundleTxs === undefined) return { verified: false, reason: null };
  try {
    assertEvmBackrunBundle(bundleTxs, { ourAddress: ourSignerAddress, foreignSignerAllowlist });
    return { verified: true, reason: null };
  } catch (err) {
    return { verified: false, reason: err?.code ?? "BUNDLE_ORDER_REFUSED" };
  }
}

function strictShareCeilingWei(profitWei, maxShareBp) {
  if (profitWei <= 0n) return 0n;
  const num = profitWei * maxShareBp;
  return num === 0n ? 0n : (num - 1n) / BPS;
}

// -----------------------------------------------------------------------------
// 1. Mandatory Pre-Broadcast `revm` / `eth_call` Simulation Gate
// -----------------------------------------------------------------------------

export function verifyRevmPreGate({
  chain = "ethereum",
  simEngine = "local_revm",
  simReverted,
  simRevertReason = "",
  simulatedGasUsed,
  gasSafetyCeiling,
  gasPriceWei,
  builderTipWei = 0n,
  grossProfitWei,
  flashLoanFeeWei = 0n,
  safetyMarginWei = 0n,
  expectedOutAmount,
  simulatedOutAmount,
  minOutAmount,
  simStateBlock,
  headBlock,
  simTsMs,
  nowMs,
  maxBlockLag = 0,
  maxSimAgeMs = 1_000,
  feeOnTransferOrHookBp = 0n,
  maxAllowedHookSlippageBp = 50n,
  env = process.env,
} = {}) {
  assertKeeperDisarmed(env);

  const engine = reqStr(simEngine, "simEngine").toLowerCase();
  if (!VALID_SIM_ENGINES.has(engine)) {
    throw new RouterValidationError("INVALID_SIM_ENGINE", `simEngine must be local_revm or local_eth_call`);
  }
  const chainName = reqStr(chain, "chain").toLowerCase();
  const reverted = reqBool(simReverted, "simReverted");
  const gasUsed = reqBigInt(simulatedGasUsed, "simulatedGasUsed", { min: 1n });
  const gasCeil = reqBigInt(gasSafetyCeiling, "gasSafetyCeiling", { min: 1n });
  const gasPx = reqBigInt(gasPriceWei, "gasPriceWei", { min: 0n });
  const tipWei = reqBigInt(builderTipWei, "builderTipWei", { min: 0n });
  const grossWei = reqBigInt(grossProfitWei, "grossProfitWei");
  const flashWei = reqBigInt(flashLoanFeeWei, "flashLoanFeeWei", { min: 0n });
  const marginWei = reqBigInt(safetyMarginWei, "safetyMarginWei", { min: 0n });
  const expOut = reqBigInt(expectedOutAmount, "expectedOutAmount", { min: 1n });
  const simOut = reqBigInt(simulatedOutAmount, "simulatedOutAmount", { min: 0n });
  const minOut = reqBigInt(minOutAmount, "minOutAmount", { min: 1n });
  const hookBp = reqBigInt(feeOnTransferOrHookBp, "feeOnTransferOrHookBp", { min: 0n, max: BPS });
  const maxHookBp = reqBigInt(maxAllowedHookSlippageBp, "maxAllowedHookSlippageBp", { min: 0n, max: BPS });

  const sBlock = reqSafeInt(simStateBlock, "simStateBlock", 1);
  const hBlock = reqSafeInt(headBlock, "headBlock", 1);
  const sTs = reqSafeInt(simTsMs, "simTsMs", 1);
  const clockMs = reqSafeInt(nowMs, "nowMs", 1);
  const blkLagCap = reqSafeInt(maxBlockLag, "maxBlockLag", 0, 10);
  const ageCapMs = reqSafeInt(maxSimAgeMs, "maxSimAgeMs", 0, 60_000);

  const reasons = [];
  if (reverted) reasons.push("REVM_SIMULATION_REVERTED");
  if (gasUsed > gasCeil) reasons.push("GAS_EXCEEDS_SAFETY_CEILING");
  if (sBlock > hBlock) reasons.push("FUTURE_SIMULATION_BLOCK");
  else if (hBlock - sBlock > blkLagCap) reasons.push("STALE_SIMULATION_BLOCK");
  if (sTs > clockMs) reasons.push("FUTURE_SIMULATION_TIMESTAMP");
  else if (clockMs - sTs > ageCapMs) reasons.push("STALE_SIMULATION_TIMESTAMP");

  const hookDeduction = mulDivUp(simOut, hookBp, BPS);
  const effectiveOutAfterHook = simOut > hookDeduction ? simOut - hookDeduction : 0n;
  if (hookBp > maxHookBp) reasons.push("FEE_ON_TRANSFER_OR_HOOK_BPS_EXCEEDED");
  if (simOut < minOut || effectiveOutAfterHook < minOut) reasons.push("HOOK_OR_SLIPPAGE_BREACHED_MIN_OUT");

  const gasCostWei = gasUsed * gasPx;
  const netProfitWei = grossWei - flashWei;
  const requiredThresholdWei = gasCostWei + tipWei + marginWei;
  const surplusWei = netProfitWei - requiredThresholdWei;
  if (netProfitWei <= requiredThresholdWei) {
    reasons.push("NET_PROFIT_BELOW_GAS_TIP_AND_MARGIN");
  }

  const uniqueReasons = [...new Set(reasons)];
  const passed = uniqueReasons.length === 0;

  return {
    schema: SCHEMA,
    passed,
    allowPlan: passed,
    failClosed: !passed,
    liveArmed: false,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    chain: chainName,
    simEngine: engine,
    simReverted: reverted,
    simRevertReason: typeof simRevertReason === "string" ? redactUrl(simRevertReason).slice(0, 96) : "",
    status: passed ? "REVM_PREGATE_PASSED" : `BLOCKED_${uniqueReasons[0]}`,
    reasons: uniqueReasons,
    simulatedGasUsed: gasUsed,
    gasSafetyCeiling: gasCeil,
    gasCostWei,
    builderTipWei: tipWei,
    safetyMarginWei: marginWei,
    grossProfitWei: grossWei,
    flashLoanFeeWei: flashWei,
    netProfitWei,
    requiredThresholdWei,
    surplusWei,
    effectiveOutAfterHook,
    expectedOutAmount: expOut,
    minOutAmount: minOut,
    revertGasSavedWei: passed ? 0n : gasCostWei,
  };
}

// -----------------------------------------------------------------------------
// 2. Base 200ms Flashblocks Sub-Block Sequencer Inclusion Scorer
// -----------------------------------------------------------------------------

export function scoreBaseFlashblocksInclusion({
  expectedNetProfitWei,
  estimatedGasUnits,
  minNetProfitWei = 1n,
  subBlockIndex = 0,
  flashblocksElapsedMs = 45,
  rpcRttMs = 18,
  builderTipWei = null,
  maxTipShareBp = 3_500n,
  opportunityKind = "atomic_arb",
  revmGateResult = null,
  bundleTxs = null,
  ourSignerAddress = null,
  foreignSignerAllowlist = [],
  env = process.env,
} = {}) {
  assertKeeperDisarmed(env);
  const order = bundleOrderGate(bundleTxs, ourSignerAddress, foreignSignerAllowlist);

  const expProfit = reqBigInt(expectedNetProfitWei, "expectedNetProfitWei");
  const gasUnits = reqBigInt(estimatedGasUnits, "estimatedGasUnits", { min: 1n });
  const minNet = reqBigInt(minNetProfitWei, "minNetProfitWei", { min: 0n });
  const tipShareBp = reqBigInt(maxTipShareBp, "maxTipShareBp", { min: 1n, max: BPS - 1n });
  const tipOverride = builderTipWei === null || builderTipWei === undefined ? null : reqBigInt(builderTipWei, "builderTipWei", { min: 0n });
  const subIdx = reqSafeInt(subBlockIndex, "subBlockIndex", 0, 9);
  const fbElapsed = reqSafeInt(flashblocksElapsedMs, "flashblocksElapsedMs", 0, 10_000);
  const rttMs = reqSafeInt(rpcRttMs, "rpcRttMs", 0, 10_000);
  const oppKind = reqStr(opportunityKind, "opportunityKind").toLowerCase();

  const reasons = [];
  if (isForbiddenEdgeKind(oppKind) || !CLEAN_EDGE_KINDS.has(oppKind)) {
    reasons.push("SANDWICH_OR_FORBIDDEN_EDGE_BLOCKED");
  }
  if (!revmGateResult || revmGateResult.passed !== true) {
    reasons.push("REVM_PREGATE_REQUIRED_OR_FAILED");
  }
  if (order.reason) reasons.push(order.reason);
  if (expProfit <= minNet) {
    reasons.push("EXPECTED_NET_PROFIT_BELOW_MIN_FLOOR");
  }
  if (fbElapsed + rttMs > BASE_FLASHBLOCKS_SUB_BLOCK_MS) {
    reasons.push("BASE_FLASHBLOCKS_200MS_WINDOW_MISSED");
  }

  const shareCeil = strictShareCeilingWei(expProfit, tipShareBp);
  const floorCeil = expProfit > minNet ? expProfit - minNet - 1n : 0n;
  const effectiveCeil = shareCeil < floorCeil ? shareCeil : floorCeil;

  let plannedTipWei = 0n;
  if (tipOverride !== null) {
    if (expProfit <= 0n || tipOverride * BPS >= expProfit * tipShareBp) {
      reasons.push("BUILDER_TIP_EXCEEDS_MAX_BID_SHARE");
    } else if (expProfit - tipOverride <= minNet) {
      reasons.push("BUILDER_TIP_BREACHES_MIN_NET_PROFIT");
    } else {
      plannedTipWei = tipOverride;
    }
  } else {
    plannedTipWei = effectiveCeil > 0n ? effectiveCeil : 0n;
  }

  const uniqueReasons = [...new Set(reasons)];
  const accepted = uniqueReasons.length === 0;
  const subBlockRemainingMs = Math.max(0, BASE_FLASHBLOCKS_SUB_BLOCK_MS - (fbElapsed + rttMs));
  const latencyReductionMs = BASE_STANDARD_BLOCK_MS - BASE_FLASHBLOCKS_SUB_BLOCK_MS;

  return {
    schema: SCHEMA,
    accepted,
    failClosed: !accepted,
    liveArmed: false,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    broadcastsAttempted: 0,
    chain: "base",
    chainId: BASE_CHAIN_ID,
    inclusionPath: accepted ? "BASE_200MS_FLASHBLOCKS" : "NONE",
    status: accepted ? "PLANNED_BASE_200MS_FLASHBLOCKS" : `REJECTED_${uniqueReasons[0]}`,
    reasons: uniqueReasons,
    publicMempoolAllowed: false,
    zeroMempoolLeakage: true,
    revmGateVerified: revmGateResult?.passed === true,
    bundleOrderVerified: order.verified,
    subBlockIndex: subIdx,
    subBlockIntervalMs: BASE_FLASHBLOCKS_SUB_BLOCK_MS,
    standardBlockMs: BASE_STANDARD_BLOCK_MS,
    latencyReductionMs,
    speedupFactorX: `${Math.floor(BASE_STANDARD_BLOCK_MS / BASE_FLASHBLOCKS_SUB_BLOCK_MS)}.00x`,
    subBlockRemainingMs,
    estimatedGasUnits: gasUnits,
    expectedNetProfitWei: expProfit,
    strictTipCeilingWei: effectiveCeil > 0n ? effectiveCeil : 0n,
    plannedTipWei: accepted ? plannedTipWei : 0n,
    netProfitAfterTipWei: accepted ? expProfit - plannedTipWei : 0n,
  };
}

// -----------------------------------------------------------------------------
// 3. Arbitrum Timeboost Express-Lane Auction Bid EV Calculator
// -----------------------------------------------------------------------------

/**
 * Computes exact BigInt Arbitrum Timeboost express-lane bid EV vs standard FCFS.
 * STRICTLY REFUSES negative-EV bids (`expressLaneEvWei <= 0n`, `expressLaneBidWei >= expectedNetProfitWei`,
 * or `marginalExpressEvWei <= 0n` / exceeding `maxBidShareBp`) and enforces mandatory `revm` pre-gate.
 */
export function evaluateArbitrumTimeboostBid({
  expectedNetProfitWei,
  expressLaneBidWei,
  minAuctionBidWei = 1n,
  minNetProfitWei = 1n,
  maxBidShareBp = 3_500n,
  expressWinProbBp = 8_500n, // 85.00% inclusion probability on express lane
  fcfsWinProbBp = 3_000n, // 30.00% inclusion probability on standard FCFS
  opportunityKind = "atomic_arb",
  revmGateResult = null,
  bundleTxs = null,
  ourSignerAddress = null,
  foreignSignerAllowlist = [],
  env = process.env,
} = {}) {
  assertKeeperDisarmed(env);
  const order = bundleOrderGate(bundleTxs, ourSignerAddress, foreignSignerAllowlist);

  const expProfit = reqBigInt(expectedNetProfitWei, "expectedNetProfitWei");
  const bidWei = reqBigInt(expressLaneBidWei, "expressLaneBidWei", { min: 0n });
  const minBid = reqBigInt(minAuctionBidWei, "minAuctionBidWei", { min: 0n });
  const minNet = reqBigInt(minNetProfitWei, "minNetProfitWei", { min: 0n });
  const maxShareBp = reqBigInt(maxBidShareBp, "maxBidShareBp", { min: 1n, max: BPS - 1n });
  const expressProb = reqBigInt(expressWinProbBp, "expressWinProbBp", { min: 1n, max: BPS });
  const fcfsProb = reqBigInt(fcfsWinProbBp, "fcfsWinProbBp", { min: 0n, max: BPS });
  const oppKind = reqStr(opportunityKind, "opportunityKind").toLowerCase();

  const reasons = [];
  if (isForbiddenEdgeKind(oppKind) || !CLEAN_EDGE_KINDS.has(oppKind)) {
    reasons.push("SANDWICH_OR_FORBIDDEN_EDGE_BLOCKED");
  }
  if (!revmGateResult || revmGateResult.passed !== true) {
    reasons.push("REVM_PREGATE_REQUIRED_OR_FAILED");
  }
  if (order.reason) reasons.push(order.reason);
  if (expProfit <= minNet) {
    reasons.push("EXPECTED_NET_PROFIT_BELOW_MIN_FLOOR");
  }

  const strictBidCeilingWei = strictShareCeilingWei(expProfit, maxShareBp);
  const grossExpressEvWei = expProfit > 0n ? mulDivDown(expProfit, expressProb, BPS) : 0n;
  const expressLaneEvWei = grossExpressEvWei - bidWei;
  const fcfsBaselineEvWei = expProfit > 0n ? mulDivDown(expProfit, fcfsProb, BPS) : 0n;
  const marginalExpressEvWei = expressLaneEvWei - fcfsBaselineEvWei;

  const bidNegativeEv = bidWei > 0n && (expressLaneEvWei <= 0n || bidWei >= expProfit);
  const bidExceedsShare = bidWei > strictBidCeilingWei;
  const bidBreachesMinNet = expProfit - bidWei <= minNet;
  const bidBelowMinAuction = bidWei < minBid || bidWei === 0n;
  const marginalNonPositive = marginalExpressEvWei <= 0n;

  if (reasons.length > 0) {
    return {
      schema: SCHEMA,
      accepted: false,
      expressBidAccepted: false,
      negativeEvRefused: bidNegativeEv,
      failClosed: true,
      liveArmed: false,
      liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
      broadcastsAttempted: 0,
      chain: "arbitrum",
      chainId: ARBITRUM_CHAIN_ID,
      inclusionPath: "NONE",
      status: `REJECTED_${reasons[0]}`,
      reasons,
      notes: [],
      publicMempoolAllowed: false,
      zeroMempoolLeakage: true,
      revmGateVerified: revmGateResult?.passed === true,
      bundleOrderVerified: order.verified,
      expectedNetProfitWei: expProfit,
      expressLaneBidWei: bidWei,
      strictBidCeilingWei,
      expressLaneEvWei,
      fcfsBaselineEvWei,
      marginalExpressEvWei,
      plannedBidWei: 0n,
      netProfitAfterBidWei: 0n,
    };
  }

  if (bidNegativeEv) {
    return {
      schema: SCHEMA,
      accepted: false,
      expressBidAccepted: false,
      negativeEvRefused: true,
      failClosed: true,
      liveArmed: false,
      liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
      broadcastsAttempted: 0,
      chain: "arbitrum",
      chainId: ARBITRUM_CHAIN_ID,
      inclusionPath: "NONE",
      status: "REJECTED_TIMEBOOST_NEGATIVE_EV_BID_REFUSED",
      reasons: ["TIMEBOOST_NEGATIVE_EV_BID_REFUSED"],
      notes: ["EXPRESS_LANE_NEGATIVE_EV_BID_STRICTLY_REFUSED"],
      publicMempoolAllowed: false,
      zeroMempoolLeakage: true,
      revmGateVerified: true,
      bundleOrderVerified: order.verified,
      expectedNetProfitWei: expProfit,
      expressLaneBidWei: bidWei,
      strictBidCeilingWei,
      expressLaneEvWei,
      fcfsBaselineEvWei,
      marginalExpressEvWei,
      plannedBidWei: 0n,
      netProfitAfterBidWei: 0n,
    };
  }

  // Positive express EV, below strict share cap, above min auction bid, beats FCFS baseline
  const useExpress = !bidBelowMinAuction && !bidExceedsShare && !bidBreachesMinNet && !marginalNonPositive;
  if (useExpress) {
    return {
      schema: SCHEMA,
      accepted: true,
      expressBidAccepted: true,
      negativeEvRefused: false,
      failClosed: false,
      liveArmed: false,
      liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
      broadcastsAttempted: 0,
      chain: "arbitrum",
      chainId: ARBITRUM_CHAIN_ID,
      inclusionPath: "ARBITRUM_TIMEBOOST_EXPRESS_LANE",
      status: "PLANNED_ARBITRUM_TIMEBOOST_EXPRESS_LANE",
      reasons: [],
      notes: [],
      expressAdvantageMs: ARBITRUM_EXPRESS_LANE_ADVANTAGE_MS,
      publicMempoolAllowed: false,
      zeroMempoolLeakage: true,
      revmGateVerified: true,
      bundleOrderVerified: order.verified,
      expectedNetProfitWei: expProfit,
      expressLaneBidWei: bidWei,
      strictBidCeilingWei,
      expressLaneEvWei,
      fcfsBaselineEvWei,
      marginalExpressEvWei,
      plannedBidWei: bidWei,
      netProfitAfterBidWei: expProfit - bidWei,
    };
  }

  // Express bid is unprofitable relative to share cap or FCFS -> clean fallback to standard FCFS (bid = 0n)
  return {
    schema: SCHEMA,
    accepted: true,
    expressBidAccepted: false,
    negativeEvRefused: false,
    failClosed: false,
    liveArmed: false,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    broadcastsAttempted: 0,
    chain: "arbitrum",
    chainId: ARBITRUM_CHAIN_ID,
    inclusionPath: "ARBITRUM_STANDARD_FCFS",
    status: "PLANNED_ARBITRUM_STANDARD_FCFS",
    reasons: [],
    notes: [
      bidExceedsShare
        ? "TIMEBOOST_BID_EXCEEDS_MAX_SHARE_FALLBACK_FCFS"
        : marginalNonPositive
          ? "TIMEBOOST_MARGINAL_EV_BELOW_FCFS_FALLBACK_FCFS"
          : "TIMEBOOST_NO_ELIGIBLE_BID_FALLBACK_FCFS",
    ],
    publicMempoolAllowed: false,
    zeroMempoolLeakage: true,
    revmGateVerified: true,
    bundleOrderVerified: order.verified,
    expectedNetProfitWei: expProfit,
    expressLaneBidWei: bidWei,
    strictBidCeilingWei,
    expressLaneEvWei,
    fcfsBaselineEvWei,
    marginalExpressEvWei,
    plannedBidWei: 0n,
    netProfitAfterBidWei: expProfit,
  };
}

// -----------------------------------------------------------------------------
// 4. Ethereum L1 4-Builder Private Bundle Fan-Out Planner (revm Pre-Gate Required)
// -----------------------------------------------------------------------------

export function planFourBuilderBundleFanout({
  expectedNetProfitWei,
  estimatedGasUnits,
  minNetProfitWei = 1n,
  maxTipShareBp = 4_000n,
  builderTipWei = null,
  builderHealth = null,
  opportunityKind = "atomic_arb",
  revmGateResult = null,
  bundleTxs = null,
  ourSignerAddress = null,
  foreignSignerAllowlist = [],
  env = process.env,
} = {}) {
  assertKeeperDisarmed(env);
  const order = bundleOrderGate(bundleTxs, ourSignerAddress, foreignSignerAllowlist);

  const expProfit = reqBigInt(expectedNetProfitWei, "expectedNetProfitWei");
  const gasUnits = reqBigInt(estimatedGasUnits, "estimatedGasUnits", { min: 1n });
  const minNet = reqBigInt(minNetProfitWei, "minNetProfitWei", { min: 0n });
  const tipShareBp = reqBigInt(maxTipShareBp, "maxTipShareBp", { min: 1n, max: BPS - 1n });
  const tipOverride = builderTipWei === null || builderTipWei === undefined ? null : reqBigInt(builderTipWei, "builderTipWei", { min: 0n });
  const oppKind = reqStr(opportunityKind, "opportunityKind").toLowerCase();

  const reasons = [];
  if (isForbiddenEdgeKind(oppKind) || !CLEAN_EDGE_KINDS.has(oppKind)) {
    reasons.push("SANDWICH_OR_FORBIDDEN_EDGE_BLOCKED");
  }
  if (!revmGateResult || revmGateResult.passed !== true) {
    reasons.push("REVM_PREGATE_REQUIRED_OR_FAILED");
  }
  if (order.reason) reasons.push(order.reason);
  if (expProfit <= minNet) {
    reasons.push("EXPECTED_NET_PROFIT_BELOW_MIN_FLOOR");
  }

  const healthMap = new Map(FOUR_PRIVATE_BUILDERS.map((b) => [b.toLowerCase(), true]));
  if (builderHealth !== null && builderHealth !== undefined) {
    if (typeof builderHealth !== "object" || Array.isArray(builderHealth)) {
      throw new RouterValidationError("INVALID_BUILDER_HEALTH", "builderHealth must be an object");
    }
    for (const [k, v] of Object.entries(builderHealth)) {
      const norm = k.trim().toLowerCase();
      if (healthMap.has(norm)) healthMap.set(norm, reqBool(v, `builderHealth[${k}]`));
    }
  }
  const selectedBuilders = FOUR_PRIVATE_BUILDERS.filter((b) => healthMap.get(b.toLowerCase()) === true);
  if (selectedBuilders.length === 0) {
    reasons.push("NO_HEALTHY_PRIVATE_BUILDERS");
  }

  const shareCeil = strictShareCeilingWei(expProfit, tipShareBp);
  const floorCeil = expProfit > minNet ? expProfit - minNet - 1n : 0n;
  const effectiveCeil = shareCeil < floorCeil ? shareCeil : floorCeil;

  let plannedTipWei = 0n;
  if (tipOverride !== null) {
    if (expProfit <= 0n || tipOverride * BPS >= expProfit * tipShareBp) {
      reasons.push("BUILDER_TIP_EXCEEDS_MAX_BID_SHARE");
    } else if (expProfit - tipOverride <= minNet) {
      reasons.push("BUILDER_TIP_BREACHES_MIN_NET_PROFIT");
    } else {
      plannedTipWei = tipOverride;
    }
  } else {
    plannedTipWei = effectiveCeil > 0n ? effectiveCeil : 0n;
  }

  const uniqueReasons = [...new Set(reasons)];
  const accepted = uniqueReasons.length === 0;

  return {
    schema: SCHEMA,
    accepted,
    failClosed: !accepted,
    liveArmed: false,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    broadcastsAttempted: 0,
    chain: "ethereum",
    chainId: ETH_L1_CHAIN_ID,
    inclusionPath: accepted ? "ETH_L1_PRIVATE_4BUILDER_FANOUT" : "NONE",
    status: accepted ? "PLANNED_ETH_L1_PRIVATE_4BUILDER_FANOUT" : `REJECTED_${uniqueReasons[0]}`,
    reasons: uniqueReasons,
    selectedBuilders: accepted ? selectedBuilders : [],
    builderCount: accepted ? selectedBuilders.length : 0,
    publicMempoolAllowed: false,
    zeroMempoolLeakage: true,
    revmGateVerified: revmGateResult?.passed === true,
    bundleOrderVerified: order.verified,
    estimatedGasUnits: gasUnits,
    expectedNetProfitWei: expProfit,
    strictTipCeilingWei: effectiveCeil > 0n ? effectiveCeil : 0n,
    plannedTipWei: accepted ? plannedTipWei : 0n,
    netProfitAfterTipWei: accepted ? expProfit - plannedTipWei : 0n,
  };
}

// -----------------------------------------------------------------------------
// Deterministic Self-Check Suite (called by deploy/soak_all_bots.mjs)
// -----------------------------------------------------------------------------

export function runSelfCheck(env = { KEEPER_LIVE_ARMED: "0" }) {
  const checks = [];
  const add = (id, ok, detail) => checks.push({ id, ok: ok === true, detail });
  const nowMs = 1_795_996_800_000;

  // 1. Local revm pre-gate pass & revert block
  const revmPass = verifyRevmPreGate({
    chain: "ethereum",
    simEngine: "local_revm",
    simReverted: false,
    simulatedGasUsed: 260_000n,
    gasSafetyCeiling: 500_000n,
    gasPriceWei: 15n * GWEI,
    builderTipWei: 4_000_000_000_000_000n,
    grossProfitWei: 20_000_000_000_000_000n,
    flashLoanFeeWei: 1_000_000_000_000_000n,
    safetyMarginWei: 1_500_000_000_000_000n,
    expectedOutAmount: 1_000_000_000n,
    simulatedOutAmount: 999_500_000n,
    minOutAmount: 995_000_000n,
    simStateBlock: 22_000_100,
    headBlock: 22_000_100,
    simTsMs: nowMs - 40,
    nowMs,
    feeOnTransferOrHookBp: 10n,
    env,
  });
  const revmRevert = verifyRevmPreGate({
    chain: "ethereum",
    simEngine: "local_revm",
    simReverted: true,
    simRevertReason: "INSUFFICIENT_OUTPUT_AMOUNT",
    simulatedGasUsed: 260_000n,
    gasSafetyCeiling: 500_000n,
    gasPriceWei: 15n * GWEI,
    grossProfitWei: 20_000_000_000_000_000n,
    expectedOutAmount: 1_000_000_000n,
    simulatedOutAmount: 0n,
    minOutAmount: 995_000_000n,
    simStateBlock: 22_000_100,
    headBlock: 22_000_100,
    simTsMs: nowMs - 40,
    nowMs,
    env,
  });
  add(
    "revm_pregate_pass_and_revert_block",
    revmPass.passed && !revmRevert.passed && revmRevert.revertGasSavedWei > 0n,
    `pass=${revmPass.passed} revertSavedWei=${revmRevert.revertGasSavedWei}`,
  );

  // 2. Base 200ms Flashblocks pass & window-missed rejection
  const baseOk = scoreBaseFlashblocksInclusion({
    expectedNetProfitWei: 8_000_000_000_000_000n,
    estimatedGasUnits: 280_000n,
    flashblocksElapsedMs: 55,
    rpcRttMs: 18,
    revmGateResult: revmPass,
    env,
  });
  const baseLate = scoreBaseFlashblocksInclusion({
    expectedNetProfitWei: 8_000_000_000_000_000n,
    estimatedGasUnits: 280_000n,
    flashblocksElapsedMs: 185,
    rpcRttMs: 30,
    revmGateResult: revmPass,
    env,
  });
  add(
    "base_200ms_flashblocks_window_and_advantage",
    baseOk.accepted && baseOk.latencyReductionMs === 1_800 && !baseLate.accepted && baseLate.reasons.includes("BASE_FLASHBLOCKS_200MS_WINDOW_MISSED"),
    `reduction=${baseOk.latencyReductionMs}ms late=${baseLate.reasons[0]}`,
  );

  // 3. Arbitrum express-lane positive EV vs strict negative-EV refusal & FCFS fallback
  const arbExpress = evaluateArbitrumTimeboostBid({
    expectedNetProfitWei: 12_000_000_000_000_000n,
    expressLaneBidWei: 3_000_000_000_000_000n,
    maxBidShareBp: 3_500n,
    revmGateResult: revmPass,
    env,
  });
  const arbNegEv = evaluateArbitrumTimeboostBid({
    expectedNetProfitWei: 12_000_000_000_000_000n,
    expressLaneBidWei: 11_000_000_000_000_000n, // exceeds expected EV (85% * 12e15 = 10.2e15) -> negative EV!
    maxBidShareBp: 3_500n,
    revmGateResult: revmPass,
    env,
  });
  const arbFcfs = evaluateArbitrumTimeboostBid({
    expectedNetProfitWei: 12_000_000_000_000_000n,
    expressLaneBidWei: 6_000_000_000_000_000n, // positive EV, but > 35% share cap -> FCFS fallback
    maxBidShareBp: 3_500n,
    revmGateResult: revmPass,
    env,
  });
  add(
    "arbitrum_express_ev_and_negative_ev_refusal",
    arbExpress.accepted &&
      arbExpress.expressBidAccepted &&
      !arbNegEv.accepted &&
      arbNegEv.negativeEvRefused &&
      arbFcfs.accepted &&
      arbFcfs.inclusionPath === "ARBITRUM_STANDARD_FCFS",
    `express=${arbExpress.inclusionPath} negEvRefused=${arbNegEv.negativeEvRefused} fcfs=${arbFcfs.inclusionPath}`,
  );

  // 4. 4-builder private fan-out (Flashbots, Titan, Beaver, rsync) requires revm pre-gate
  const fanoutOk = planFourBuilderBundleFanout({
    expectedNetProfitWei: 25_000_000_000_000_000n,
    estimatedGasUnits: 320_000n,
    revmGateResult: revmPass,
    env,
  });
  const fanoutBlockedNoRevm = planFourBuilderBundleFanout({
    expectedNetProfitWei: 25_000_000_000_000_000n,
    estimatedGasUnits: 320_000n,
    revmGateResult: revmRevert,
    env,
  });
  add(
    "four_builder_fanout_and_revm_gate_required",
    fanoutOk.accepted &&
      fanoutOk.builderCount === 4 &&
      fanoutOk.selectedBuilders.join(",") === "Flashbots,Titan,Beaver,rsync" &&
      !fanoutOk.publicMempoolAllowed &&
      !fanoutBlockedNoRevm.accepted &&
      fanoutBlockedNoRevm.reasons.includes("REVM_PREGATE_REQUIRED_OR_FAILED"),
    `builders=${fanoutOk.selectedBuilders.join(",")} noRevm=${fanoutBlockedNoRevm.reasons[0]}`,
  );

  // 5. Sandwich hard-blocked & disarmed guard enforced
  const sandwich = planFourBuilderBundleFanout({
    expectedNetProfitWei: 25_000_000_000_000_000n,
    estimatedGasUnits: 320_000n,
    opportunityKind: "retail_sandwich",
    revmGateResult: revmPass,
    env,
  });
  let armedRejected = false;
  try {
    planFourBuilderBundleFanout({
      expectedNetProfitWei: 25_000_000_000_000_000n,
      estimatedGasUnits: 320_000n,
      revmGateResult: revmPass,
      env: { KEEPER_LIVE_ARMED: "1" },
    });
  } catch (err) {
    armedRejected = err instanceof KeeperLiveArmError;
  }
  add(
    "clean_edge_and_disarmed_guard",
    !sandwich.accepted && sandwich.reasons.includes("SANDWICH_OR_FORBIDDEN_EDGE_BLOCKED") && armedRejected,
    `sandwichBlocked=${!sandwich.accepted} armedRejected=${armedRejected}`,
  );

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
    private_builders: [...FOUR_PRIVATE_BUILDERS],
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
