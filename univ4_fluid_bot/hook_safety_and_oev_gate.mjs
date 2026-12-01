#!/usr/bin/env node
/**
 * APEX Wave 44-A — UniV4 Dynamic Hook / Fee-on-Transfer Safety Ceiling (<= 50 bp Hard Cap),
 * RedStone Atom OEV Negative-EV Bid Refusal Gate & Mandatory `revm` Simulation Pre-Gate
 * (Pure Lane A, `univ4_fluid_bot/`).
 *
 * Guarantees:
 *   - 100% DISARMED (`UNIV4_FLUID_LIVE_ARMED=0`), `LIVE_BROADCAST_CAPABLE = false`,
 *     zero private-key signing, zero live RPC tx broadcast, zero external npm packages.
 *   - Exact `BigInt` arithmetic everywhere (ZERO float money bugs!).
 *   - Enforces UniV4 dynamic hook / fee-on-transfer slippage ceiling (`<= 50 bp` hard cap)
 *     and refuses unverified or malicious hooks fail-closed.
 *   - RedStone Atom OEV auction bid EV calculator strictly refusing negative-EV bids
 *     (`expectedEvUsdMicros <= 0n` or `bidUsdMicros >= preBidSurplusUsdMicros`).
 *   - Mandatory local `revm` / `eth_call` simulation pre-gate (zero-block lag, non-reverted,
 *     gas <= ceiling, fresh timestamp, exact BigInt net profit > safety margin).
 */

import fs from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

import {
  BPS,
  GWEI,
  LIVE_BROADCAST_CAPABLE as RPC_LIVE_BROADCAST_CAPABLE,
  LiveArmViolationError,
  USD_MICROS,
  ZERO_ADDRESS,
  enforceDisarmedMode,
  isValidAddress,
  mulDivDown,
  mulDivUp,
  redactUrl,
  toStrictBigInt,
} from "./rpc_safety.mjs";
import { HARD_MAX_BID_SHARE_BP, HARD_MIN_PROFIT_FLOOR_USD_MICROS } from "./oev_bid_engine.mjs";

export const SCHEMA = "apex.univ4_fluid_bot.hook_safety_and_oev_gate.v1";
export const LIVE_BROADCAST_CAPABLE = RPC_LIVE_BROADCAST_CAPABLE; // strictly false
export const ENV_LIVE_ARMED_KEY = "UNIV4_FLUID_LIVE_ARMED";

/** Hard non-overridable ceiling on combined UniV4 dynamic hook + fee-on-transfer slippage (0.50%). */
export const HARD_MAX_HOOK_SLIPPAGE_BP = 50n;

export const VALID_SIM_ENGINES = Object.freeze(new Set(["local_revm", "local_eth_call"]));

export const MALICIOUS_HOOK_FLAGS = Object.freeze(
  new Set([
    "UNVERIFIED_BYTECODE",
    "SELFDESTRUCT_OPCODE",
    "DELEGATECALL_UNTRUSTED",
    "FEE_ON_TRANSFER_UNBOUNDED",
    "HONEYPOT_REVERT_TRAP",
    "ARBITRARY_CALL_REENTRANCY",
    "UNAUTHORIZED_HOOK_OWNER",
  ]),
);

export class HookOevGateValidationError extends Error {
  constructor(code, message) {
    super(`[${code}] ${redactUrl(message)}`);
    this.name = "HookOevGateValidationError";
    this.code = code;
  }
}

function reqBool(value, name) {
  if (typeof value !== "boolean") {
    throw new HookOevGateValidationError("INVALID_BOOL", `${name} must be boolean`);
  }
  return value;
}

function reqSafeInt(value, name, min = 0, max = Number.MAX_SAFE_INTEGER) {
  if (typeof value !== "number" || !Number.isSafeInteger(value) || value < min || value > max) {
    throw new HookOevGateValidationError("INVALID_INT", `${name} must be safe integer in [${min}, ${max}]`);
  }
  return value;
}

function reqBigInt(value, name, { min = null, max = null } = {}) {
  if (typeof value !== "bigint") {
    throw new HookOevGateValidationError("INVALID_BIGINT", `${name} must be a BigInt`);
  }
  if (min !== null && value < min) throw new HookOevGateValidationError("BIGINT_BELOW_MIN", `${name} < ${min}`);
  if (max !== null && value > max) throw new HookOevGateValidationError("BIGINT_ABOVE_MAX", `${name} > ${max}`);
  return value;
}

function reqStr(value, name) {
  if (typeof value !== "string" || value.trim().length === 0) {
    throw new HookOevGateValidationError("INVALID_STR", `${name} must be non-empty string`);
  }
  return value.trim();
}

// -----------------------------------------------------------------------------
// 1. UniV4 Dynamic Hook & Fee-on-Transfer Slippage Safety Gate (<= 50 bp Hard Cap)
// -----------------------------------------------------------------------------

export function verifyUniV4HookSafety({
  hookAddress = ZERO_ADDRESS,
  hasHook = null,
  hookVerified = false,
  isMaliciousHook = false,
  detectedFlags = [],
  dynamicHookFeeBp = 0n,
  feeOnTransferBp = 0n,
  observedHookSlippageBp = 0n,
  maxHookSlippageBp = HARD_MAX_HOOK_SLIPPAGE_BP,
  env = process.env,
} = {}) {
  enforceDisarmedMode(env);

  const addrStr = typeof hookAddress === "string" ? hookAddress.trim().toLowerCase() : "";
  const isZeroAddr = addrStr === "" || addrStr === ZERO_ADDRESS;
  const hookPresent = hasHook === null || hasHook === undefined ? !isZeroAddr : reqBool(hasHook, "hasHook");
  const verified = reqBool(hookVerified, "hookVerified");
  const malicious = reqBool(isMaliciousHook, "isMaliciousHook");

  const dynBp = reqBigInt(dynamicHookFeeBp, "dynamicHookFeeBp", { min: 0n, max: BPS });
  const fotBp = reqBigInt(feeOnTransferBp, "feeOnTransferBp", { min: 0n, max: BPS });
  const obsBp = reqBigInt(observedHookSlippageBp, "observedHookSlippageBp", { min: 0n, max: BPS });
  const reqCapBp = reqBigInt(maxHookSlippageBp, "maxHookSlippageBp", { min: 0n, max: BPS });

  const reasons = [];
  if (reqCapBp > HARD_MAX_HOOK_SLIPPAGE_BP) {
    reasons.push("HOOK_SLIPPAGE_CAP_EXCEEDS_50BP_HARD_LIMIT");
  }
  const effectiveCapBp = reqCapBp < HARD_MAX_HOOK_SLIPPAGE_BP ? reqCapBp : HARD_MAX_HOOK_SLIPPAGE_BP;

  if (hookPresent) {
    if (!isValidAddress(addrStr) || isZeroAddr) {
      reasons.push("INVALID_HOOK_ADDRESS");
    }
    if (!verified) {
      reasons.push("UNVERIFIED_UNIV4_HOOK_REFUSED");
    }
  }
  if (malicious) {
    reasons.push("MALICIOUS_UNIV4_HOOK_REFUSED");
  }

  const flagged = [];
  if (Array.isArray(detectedFlags)) {
    for (const rawFlag of detectedFlags) {
      const f = String(rawFlag || "").trim().toUpperCase();
      if (f && MALICIOUS_HOOK_FLAGS.has(f)) flagged.push(f);
    }
  }
  if (flagged.length > 0) {
    reasons.push("MALICIOUS_HOOK_FLAGS_DETECTED");
  }

  const totalHookSlippageBp = dynBp + fotBp + obsBp;
  if (totalHookSlippageBp > effectiveCapBp) {
    reasons.push("UNIV4_HOOK_SLIPPAGE_EXCEEDS_50BP_CAP");
  }

  const uniqueReasons = [...new Set(reasons)];
  const passed = uniqueReasons.length === 0;
  return {
    schema: SCHEMA,
    passed,
    failClosed: !passed,
    liveArmed: false,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    broadcastsAttempted: 0,
    hasHook: hookPresent,
    hookAddress: isValidAddress(addrStr) ? addrStr : ZERO_ADDRESS,
    hookVerified: verified,
    maliciousFlagsDetected: flagged,
    dynamicHookFeeBp: dynBp,
    feeOnTransferBp: fotBp,
    observedHookSlippageBp: obsBp,
    totalHookSlippageBp,
    effectiveCapBp,
    hardMaxHookSlippageBp: HARD_MAX_HOOK_SLIPPAGE_BP,
    reasons: uniqueReasons,
    status: passed ? "UNIV4_HOOK_SAFETY_PASSED" : `REFUSED_${uniqueReasons[0]}`,
  };
}

// -----------------------------------------------------------------------------
// 2. RedStone Atom OEV Auction Bid EV Calculator (Strict Negative-EV Refusal)
// -----------------------------------------------------------------------------

export function evaluateRedstoneOevAuctionEv({
  auctionId = "redstone_atom_auction",
  grossEdgeUsdMicros,
  swapSlippageUsdMicros = 0n,
  gasCostUsdMicros = 0n,
  proposedBidUsdMicros,
  revertLossUsdMicros = 0n,
  winProbabilityBps = null,
  competitorCount = 5n,
  maxBidShareBp = 8_500n,
  minNetProfitUsdMicros = HARD_MIN_PROFIT_FLOOR_USD_MICROS,
  oracleTimestampMs,
  nowMs,
  maxOracleAgeMs = 5_000n,
  env = process.env,
} = {}) {
  enforceDisarmedMode(env);

  const aid = reqStr(auctionId, "auctionId");
  const gross = reqBigInt(grossEdgeUsdMicros, "grossEdgeUsdMicros");
  const slip = reqBigInt(swapSlippageUsdMicros, "swapSlippageUsdMicros", { min: 0n });
  const gas = reqBigInt(gasCostUsdMicros, "gasCostUsdMicros", { min: 0n });
  const bid = reqBigInt(proposedBidUsdMicros, "proposedBidUsdMicros", { min: 0n });
  const revLoss = reqBigInt(revertLossUsdMicros, "revertLossUsdMicros", { min: 0n });
  const minNet = reqBigInt(minNetProfitUsdMicros, "minNetProfitUsdMicros", { min: 1n });
  const shareCap = reqBigInt(maxBidShareBp, "maxBidShareBp", { min: 1n, max: HARD_MAX_BID_SHARE_BP });
  const compN = toStrictBigInt(competitorCount, "competitorCount", { min: 1n, max: 1_000n });
  const oracleTs = toStrictBigInt(oracleTimestampMs, "oracleTimestampMs", { min: 1n });
  const clockMs = toStrictBigInt(nowMs, "nowMs", { min: 1n });
  const ageCapMs = toStrictBigInt(maxOracleAgeMs, "maxOracleAgeMs", { min: 0n });

  const winProbBp =
    winProbabilityBps !== null && winProbabilityBps !== undefined
      ? reqBigInt(winProbabilityBps, "winProbabilityBps", { min: 1n, max: BPS })
      : compN === 1n
        ? BPS
        : mulDivDown(BPS, 1n, compN) > 0n
          ? mulDivDown(BPS, 1n, compN)
          : 1n;

  const reasons = [];
  if (oracleTs > clockMs) reasons.push("REDSTONE_FUTURE_ORACLE_TIMESTAMP");
  else if (clockMs - oracleTs > ageCapMs) reasons.push("REDSTONE_STALE_ORACLE_TIMESTAMP");

  const preBidSurplusUsdMicros = gross - slip - gas;
  const netIfWinUsdMicros = preBidSurplusUsdMicros - bid;

  // Exact BigInt EV = P_win * (preBidSurplus - bid) - (1 - P_win) * revertLoss
  const winBranchEvUsdMicros =
    netIfWinUsdMicros >= 0n
      ? mulDivDown(netIfWinUsdMicros, winProbBp, BPS)
      : -mulDivUp(-netIfWinUsdMicros, winProbBp, BPS);
  const loseBranchLossUsdMicros = mulDivUp(revLoss, BPS - winProbBp, BPS);
  const expectedEvUsdMicros = winBranchEvUsdMicros - loseBranchLossUsdMicros;

  let negativeEvRefused = false;
  if (preBidSurplusUsdMicros <= 0n) {
    reasons.push("REDSTONE_OEV_NON_POSITIVE_SURPLUS");
    negativeEvRefused = true;
  }
  if (bid >= preBidSurplusUsdMicros || expectedEvUsdMicros <= 0n) {
    reasons.push("REDSTONE_OEV_NEGATIVE_EV_BID_REFUSED");
    negativeEvRefused = true;
  }
  const maxAllowedBidUsdMicros =
    preBidSurplusUsdMicros > 0n ? mulDivDown(preBidSurplusUsdMicros, shareCap, BPS) : 0n;
  if (bid > maxAllowedBidUsdMicros) {
    reasons.push("REDSTONE_OEV_BID_EXCEEDS_MAX_SHARE");
  }
  if (netIfWinUsdMicros < minNet) {
    reasons.push("REDSTONE_OEV_NET_PROFIT_BELOW_FLOOR");
  }

  const uniqueReasons = [...new Set(reasons)];
  const accepted = uniqueReasons.length === 0;
  return {
    schema: SCHEMA,
    auctionId: aid,
    accepted,
    negativeEvRefused,
    failClosed: !accepted,
    liveArmed: false,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    broadcastsAttempted: 0,
    preBidSurplusUsdMicros,
    proposedBidUsdMicros: bid,
    plannedBidUsdMicros: accepted ? bid : 0n,
    maxAllowedBidUsdMicros,
    netIfWinUsdMicros,
    winProbabilityBps: winProbBp,
    expectedEvUsdMicros,
    oracleAgeMs: clockMs >= oracleTs ? clockMs - oracleTs : -1n,
    reasons: uniqueReasons,
    status: accepted ? "REDSTONE_OEV_BID_ACCEPTED" : `REFUSED_${uniqueReasons[0]}`,
  };
}

// -----------------------------------------------------------------------------
// 3. Mandatory `revm` Simulation Pre-Gate (Exact BigInt)
// -----------------------------------------------------------------------------

export function verifyUniv4FluidRevmPreGate({
  chain = "base",
  simEngine = "local_revm",
  simReverted,
  simRevertReason = "",
  simulatedGasUsed,
  gasSafetyCeiling,
  gasPriceWei,
  builderTipWei = 0n,
  grossProfitWei,
  flashFeeWei = 0n,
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
  env = process.env,
} = {}) {
  enforceDisarmedMode(env);

  const engine = reqStr(simEngine, "simEngine").toLowerCase();
  if (!VALID_SIM_ENGINES.has(engine)) {
    throw new HookOevGateValidationError("INVALID_SIM_ENGINE", "simEngine must be local_revm or local_eth_call");
  }
  const chainName = reqStr(chain, "chain").toLowerCase();
  const reverted = reqBool(simReverted, "simReverted");
  const gasUsed = reqBigInt(simulatedGasUsed, "simulatedGasUsed", { min: 1n });
  const gasCeil = reqBigInt(gasSafetyCeiling, "gasSafetyCeiling", { min: 1n });
  const gasPx = reqBigInt(gasPriceWei, "gasPriceWei", { min: 0n });
  const tipWei = reqBigInt(builderTipWei, "builderTipWei", { min: 0n });
  const grossWei = reqBigInt(grossProfitWei, "grossProfitWei");
  const flashWei = reqBigInt(flashFeeWei, "flashFeeWei", { min: 0n });
  const marginWei = reqBigInt(safetyMarginWei, "safetyMarginWei", { min: 0n });
  const expOut = reqBigInt(expectedOutAmount, "expectedOutAmount", { min: 1n });
  const simOut = reqBigInt(simulatedOutAmount, "simulatedOutAmount", { min: 0n });
  const minOut = reqBigInt(minOutAmount, "minOutAmount", { min: 1n });
  const hookBp = reqBigInt(feeOnTransferOrHookBp, "feeOnTransferOrHookBp", { min: 0n, max: BPS });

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
  if (hookBp > HARD_MAX_HOOK_SLIPPAGE_BP) {
    reasons.push("UNIV4_HOOK_SLIPPAGE_EXCEEDS_50BP_CAP");
  }
  if (simOut < minOut || effectiveOutAfterHook < minOut || expOut < minOut) {
    reasons.push("HOOK_OR_SLIPPAGE_BREACHED_MIN_OUT");
  }

  const gasCostWei = gasUsed * gasPx;
  const netProfitWei = grossWei - gasCostWei - tipWei - flashWei;
  if (netProfitWei <= marginWei) {
    reasons.push("NET_PROFIT_AT_OR_BELOW_SAFETY_MARGIN");
  }

  const uniqueReasons = [...new Set(reasons)];
  const passed = uniqueReasons.length === 0;
  return {
    schema: SCHEMA,
    passed,
    failClosed: !passed,
    liveArmed: false,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    broadcastsAttempted: 0,
    chain: chainName,
    simEngine: engine,
    simReverted: reverted,
    simRevertReason: typeof simRevertReason === "string" ? redactUrl(simRevertReason).slice(0, 96) : "",
    simulatedGasUsed: gasUsed,
    gasSafetyCeiling: gasCeil,
    gasCostWei,
    builderTipWei: tipWei,
    flashFeeWei: flashWei,
    grossProfitWei: grossWei,
    netProfitWei,
    safetyMarginWei: marginWei,
    effectiveOutAfterHook,
    revertGasSavedWei: passed ? 0n : gasCostWei,
    reasons: uniqueReasons,
    status: passed ? "REVM_PREGATE_PASSED" : `BLOCKED_${uniqueReasons[0]}`,
  };
}

// -----------------------------------------------------------------------------
// 4. Unified UniV4 Hook Safety + RedStone OEV EV + Mandatory revm Pre-Gate
// -----------------------------------------------------------------------------

export function evaluateHookSafetyAndOevGate({
  hook = null,
  oev = null,
  revm = null,
  requireOev = false,
  env = process.env,
} = {}) {
  enforceDisarmedMode(env);

  const hookGate = hook ? verifyUniV4HookSafety({ ...hook, env }) : verifyUniV4HookSafety({ hasHook: false, env });
  const oevGate = oev ? evaluateRedstoneOevAuctionEv({ ...oev, env }) : null;
  const revmGate = revm ? verifyUniv4FluidRevmPreGate({ ...revm, env }) : null;

  const reasons = [];
  if (!hookGate.passed) reasons.push(...hookGate.reasons);
  if (oevGate && !oevGate.accepted) reasons.push(...oevGate.reasons);
  if (requireOev && !oevGate) reasons.push("REDSTONE_OEV_REQUIRED_MISSING");
  if (!revmGate || revmGate.passed !== true) {
    reasons.push(...(revmGate ? revmGate.reasons : ["REVM_PREGATE_REQUIRED_OR_FAILED"]));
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
    hookSafetyPassed: hookGate.passed,
    oevEvPassed: oevGate ? oevGate.accepted : true,
    oevNegativeEvRefused: oevGate ? oevGate.negativeEvRefused : false,
    revmGateVerified: revmGate?.passed === true,
    hardMaxHookSlippageBp: HARD_MAX_HOOK_SLIPPAGE_BP,
    hookGate,
    oevGate,
    revmGate,
    reasons: uniqueReasons,
    status: accepted ? "UNIV4_FLUID_NEXTGEN_GATE_PASSED" : `REJECTED_${uniqueReasons[0]}`,
  };
}

// -----------------------------------------------------------------------------
// Deterministic Self-Check Suite (called by deploy/soak_all_bots.mjs)
// -----------------------------------------------------------------------------

export function runSelfCheck(env = { UNIV4_FLUID_LIVE_ARMED: "0" }) {
  const checks = [];
  const add = (id, ok, detail) => checks.push({ id, ok: ok === true, detail });
  const nowMs = 1_795_996_800_000;
  const verifiedHookAddr = "0x" + "12".repeat(20);

  const revmGood = {
    chain: "base",
    simEngine: "local_revm",
    simReverted: false,
    simulatedGasUsed: 240_000n,
    gasSafetyCeiling: 500_000n,
    gasPriceWei: GWEI / 10n,
    builderTipWei: 500_000_000_000_000n,
    grossProfitWei: 15_000_000_000_000_000n,
    flashFeeWei: 0n,
    safetyMarginWei: 1_000_000_000_000_000n,
    expectedOutAmount: 1_000_000_000n,
    simulatedOutAmount: 999_000_000n,
    minOutAmount: 992_000_000n,
    simStateBlock: 25_000_100,
    headBlock: 25_000_100,
    simTsMs: nowMs - 30,
    nowMs,
    feeOnTransferOrHookBp: 20n,
  };

  // 1. UniV4 verified hook <= 50bp passes; >50bp refused; unverified/malicious refused
  const hookOk = verifyUniV4HookSafety({
    hookAddress: verifiedHookAddr,
    hasHook: true,
    hookVerified: true,
    dynamicHookFeeBp: 25n,
    feeOnTransferBp: 15n,
    observedHookSlippageBp: 10n, // exactly 50bp -> passes!
    env,
  });
  const hookOver50 = verifyUniV4HookSafety({
    hookAddress: verifiedHookAddr,
    hasHook: true,
    hookVerified: true,
    dynamicHookFeeBp: 35n,
    feeOnTransferBp: 16n, // 51bp > 50bp hard cap -> refused!
    env,
  });
  const hookUnverified = verifyUniV4HookSafety({
    hookAddress: verifiedHookAddr,
    hasHook: true,
    hookVerified: false,
    dynamicHookFeeBp: 5n,
    env,
  });
  const hookMalicious = verifyUniV4HookSafety({
    hookAddress: verifiedHookAddr,
    hasHook: true,
    hookVerified: true,
    detectedFlags: ["HONEYPOT_REVERT_TRAP"],
    env,
  });
  add(
    "univ4_hook_50bp_ceiling_and_verification",
    hookOk.passed &&
      hookOk.totalHookSlippageBp === 50n &&
      !hookOver50.passed &&
      hookOver50.reasons.includes("UNIV4_HOOK_SLIPPAGE_EXCEEDS_50BP_CAP") &&
      !hookUnverified.passed &&
      hookUnverified.reasons.includes("UNVERIFIED_UNIV4_HOOK_REFUSED") &&
      !hookMalicious.passed &&
      hookMalicious.reasons.includes("MALICIOUS_HOOK_FLAGS_DETECTED"),
    `ok50=${hookOk.passed} over50=${hookOver50.reasons[0]} unverified=${hookUnverified.reasons[0]}`,
  );

  // 2. RedStone Atom OEV positive-EV bid passes; negative-EV bid strictly refused
  const oevGood = evaluateRedstoneOevAuctionEv({
    auctionId: "atom-ok",
    grossEdgeUsdMicros: 500n * USD_MICROS,
    swapSlippageUsdMicros: 10n * USD_MICROS,
    gasCostUsdMicros: 2n * USD_MICROS,
    proposedBidUsdMicros: 350n * USD_MICROS,
    revertLossUsdMicros: 1n * USD_MICROS,
    competitorCount: 5n,
    oracleTimestampMs: BigInt(nowMs - 400),
    nowMs: BigInt(nowMs),
    env,
  });
  const oevNegEv = evaluateRedstoneOevAuctionEv({
    auctionId: "atom-neg-ev",
    grossEdgeUsdMicros: 100n * USD_MICROS,
    swapSlippageUsdMicros: 5n * USD_MICROS,
    gasCostUsdMicros: 5n * USD_MICROS,
    proposedBidUsdMicros: 88n * USD_MICROS, // netIfWin=$2, P_win=20% -> winEv=$0.40, loseEv=80%*$10=$8 -> EV = -$7.60!
    revertLossUsdMicros: 10n * USD_MICROS,
    competitorCount: 5n,
    oracleTimestampMs: BigInt(nowMs - 400),
    nowMs: BigInt(nowMs),
    env,
  });
  add(
    "redstone_atom_oev_positive_and_negative_ev_refusal",
    oevGood.accepted &&
      oevGood.expectedEvUsdMicros > 0n &&
      !oevNegEv.accepted &&
      oevNegEv.negativeEvRefused === true &&
      oevNegEv.expectedEvUsdMicros < 0n &&
      oevNegEv.reasons.includes("REDSTONE_OEV_NEGATIVE_EV_BID_REFUSED"),
    `posEv=${oevGood.expectedEvUsdMicros} negEv=${oevNegEv.expectedEvUsdMicros}`,
  );

  // 3. Mandatory revm pre-gate pass & revert/stale refusal
  const rPass = verifyUniv4FluidRevmPreGate({ ...revmGood, env });
  const rRev = verifyUniv4FluidRevmPreGate({ ...revmGood, simReverted: true, env });
  const rStale = verifyUniv4FluidRevmPreGate({ ...revmGood, simStateBlock: 25_000_099, env });
  add(
    "univ4_revm_pregate_and_fail_closed",
    rPass.passed &&
      !rRev.passed &&
      rRev.reasons.includes("REVM_SIMULATION_REVERTED") &&
      !rStale.passed &&
      rStale.reasons.includes("STALE_SIMULATION_BLOCK"),
    `pass=${rPass.passed} rev=${rRev.reasons[0]} stale=${rStale.reasons[0]}`,
  );

  // 4. Unified gate passes when all 3 clean and refuses when revm missing
  const unifiedOk = evaluateHookSafetyAndOevGate({
    hook: { hookAddress: verifiedHookAddr, hasHook: true, hookVerified: true, dynamicHookFeeBp: 20n },
    oev: {
      auctionId: "atom-u1",
      grossEdgeUsdMicros: 500n * USD_MICROS,
      gasCostUsdMicros: 2n * USD_MICROS,
      proposedBidUsdMicros: 300n * USD_MICROS,
      competitorCount: 4n,
      oracleTimestampMs: BigInt(nowMs - 300),
      nowMs: BigInt(nowMs),
    },
    revm: revmGood,
    requireOev: true,
    env,
  });
  const unifiedNoRevm = evaluateHookSafetyAndOevGate({
    hook: { hasHook: false },
    revm: null,
    env,
  });
  add(
    "unified_hook_oev_revm_gate",
    unifiedOk.accepted && !unifiedNoRevm.accepted && unifiedNoRevm.reasons.includes("REVM_PREGATE_REQUIRED_OR_FAILED"),
    `ok=${unifiedOk.accepted} noRevm=${unifiedNoRevm.reasons[0]}`,
  );

  // 5. Disarmed guard strictly rejects UNIV4_FLUID_LIVE_ARMED=1
  let armedRejected = false;
  try {
    evaluateHookSafetyAndOevGate({
      hook: { hasHook: false },
      revm: revmGood,
      env: { UNIV4_FLUID_LIVE_ARMED: "1" },
    });
  } catch (err) {
    armedRejected = err instanceof LiveArmViolationError;
  }
  add("disarmed_guard_enforced", armedRejected, `armedRejected=${armedRejected}`);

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
    hard_max_hook_slippage_bp: HARD_MAX_HOOK_SLIPPAGE_BP.toString(),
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
