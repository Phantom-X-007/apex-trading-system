#!/usr/bin/env node
/**
 * APEX Wave 44-A — Mandatory `revm` Simulation Gate, 4-Builder Private Fan-Out
 * (`Flashbots`, `Titan`, `Beaver`, `rsync`) & Base 200ms Flashblocks Sub-Block
 * Priority Router for EVM Hidden Edges (Morpho PreLiq / Euler EVC / Firepit)
 * (Pure Lane A, `evm_hidden_edges_bot/`).
 *
 * Guarantees:
 *   - 100% DISARMED (`HIDDEN_EDGES_LIVE_ARMED=0`), `LIVE_BROADCAST_CAPABLE = false`,
 *     zero private-key signing, zero live RPC broadcast, zero external npm packages.
 *   - Exact `BigInt` wei arithmetic everywhere (ZERO float money bugs!):
 *       `gasCostWei = simulatedGasUsed * gasPriceWei`
 *       `netProfitWei = grossProfitWei - gasCostWei - builderTipWei - flashFeeWei`
 *       Strict profitability invariant: `netProfitWei > safetyMarginWei`!
 *   - Mandatory zero-block lag (`simStateBlock === headBlock`, `maxBlockLag = 0`),
 *     non-reverted simulation, gas <= ceiling, and fresh timestamp (`nowMs - simTsMs <= maxSimAgeMs`).
 *   - Simultaneous 4-builder private bundle fan-out (`Flashbots`, `Titan`, `Beaver`, `rsync`)
 *     with ZERO public mempool leakage (`publicMempoolAllowed: false`, `zeroMempoolLeakage: true`).
 *   - Base `200 ms` Flashblocks sub-block priority routing (`1,800 ms` / `10.00x` speedup over
 *     `2,000 ms` standard Base blocks) for Morpho PreLiq, Euler EVC, and Firepit.
 *   - Hard Line 1 clean-edge only (strictly refuses sandwich / frontrun / spoof / wash).
 */

import { createHash } from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

import {
  BPS,
  BROADCAST_CAPABLE,
  SafetyError,
  assertDryRunOnly,
  mulDivCeil,
  redactUrl,
  reqBig,
  reqBool,
  reqInt,
} from "./rpc_and_safety.mjs";

export const SCHEMA = "apex.evm_hidden_edges_bot.revm_multibuilder_gate.v1";

// Wave 58: only gate results issued by `verifyRevmSimulationGate` in this process (and unmodified since) count as
// simulation evidence. A caller-injected `{ passed: true }` (or a mutated issued result) is refused.
const ISSUED_REVM_GATE_RESULTS = new WeakSet();

function revmEvidenceDigest(r) {
  const fields = [
    r.schema, r.chain, r.protocol, r.simEngine, r.simReverted, r.simulatedGasUsed, r.simStateBlock, r.headBlock,
    r.simTsMs, r.gasPriceWei, r.grossProfitWei, r.netProfitWei, r.safetyMarginWei, r.builderTipWei, r.flashFeeWei, r.passed,
  ].map((v) => (typeof v === "bigint" ? `${v}n` : String(v)));
  return createHash("sha256").update(fields.join("|")).digest("hex");
}

/**
 * True only for an unmodified, passing gate result issued by `verifyRevmSimulationGate` that carries verifiable
 * simulation evidence (`simReverted === false`, `simulatedGasUsed > 0`, `simStateBlock` block number).
 */
export function isVerifiedRevmGateResult(r) {
  if (!r || typeof r !== "object" || !ISSUED_REVM_GATE_RESULTS.has(r)) return false;
  if (r.passed !== true || r.simReverted !== false) return false;
  if (typeof r.simulatedGasUsed !== "bigint" || r.simulatedGasUsed <= 0n) return false;
  if (!Number.isSafeInteger(r.simStateBlock) || r.simStateBlock <= 0) return false;
  return r.evidenceDigest === revmEvidenceDigest(r);
}
export const LIVE_BROADCAST_CAPABLE = BROADCAST_CAPABLE; // strictly false
export const ENV_LIVE_ARMED_KEY = "HIDDEN_EDGES_LIVE_ARMED";

export const GWEI = 1_000_000_000n;
export const ETH_L1_CHAIN_ID = 1;
export const BASE_CHAIN_ID = 8453;
export const ARBITRUM_CHAIN_ID = 42161;

export const BASE_STANDARD_BLOCK_MS = 2_000;
export const BASE_FLASHBLOCKS_SUB_BLOCK_MS = 200;

export const FOUR_PRIVATE_BUILDERS = Object.freeze(["Flashbots", "Titan", "Beaver", "rsync"]);
export const VALID_SIM_ENGINES = Object.freeze(new Set(["local_revm", "local_eth_call"]));
export const HIDDEN_EDGE_PROTOCOLS = Object.freeze(
  new Set(["firepit", "morpho_preliq", "morpho", "euler_evc", "euler"]),
);

const CLEAN_EDGE_KINDS = Object.freeze(
  new Set(["atomic_arb", "liquidation", "preliquidation", "backrun", "keeper", "firepit_release"]),
);
const FORBIDDEN_EDGE_TOKENS = Object.freeze(
  new Set(["sandwich", "frontrun", "front_run", "spoof", "spoofing", "wash", "wash_trade", "wash_volume"]),
);

// -----------------------------------------------------------------------------
// Validation & Disarmed Enforcement
// -----------------------------------------------------------------------------

export class RevmGateValidationError extends SafetyError {
  constructor(code, message) {
    super(code, message);
    this.name = "RevmGateValidationError";
  }
}

/** Fail-closed disarmed guard: HIDDEN_EDGES_LIVE_ARMED must be unset, empty, or "0". */
export function assertHiddenEdgesDisarmed(env = process.env) {
  assertDryRunOnly(env);
  return false;
}

function reqSignedBig(name, value) {
  if (typeof value !== "bigint") {
    throw new RevmGateValidationError("INVALID_BIGINT", `${name} must be a BigInt`);
  }
  return value;
}

function reqNonEmptyStr(name, value) {
  if (typeof value !== "string" || value.trim().length === 0) {
    throw new RevmGateValidationError("INVALID_STR", `${name} must be a non-empty string`);
  }
  return value.trim();
}

function isForbiddenEdgeKind(kind) {
  const norm = kind.toLowerCase().replace(/-/g, "_");
  if (FORBIDDEN_EDGE_TOKENS.has(norm)) return true;
  return norm.split(/[^a-z0-9]+/).some((tok) => FORBIDDEN_EDGE_TOKENS.has(tok));
}

function strictShareCeilingWei(profitWei, maxShareBp) {
  if (profitWei <= 0n) return 0n;
  const num = profitWei * maxShareBp;
  return num === 0n ? 0n : (num - 1n) / BPS;
}

export function normalizeHiddenEdgeChain(chain) {
  if (chain === 1 || chain === 1n) return { name: "ethereum", chainId: ETH_L1_CHAIN_ID };
  if (chain === 8453 || chain === 8453n) return { name: "base", chainId: BASE_CHAIN_ID };
  if (chain === 42161 || chain === 42161n) return { name: "arbitrum", chainId: ARBITRUM_CHAIN_ID };
  const s = String(chain || "").trim().toLowerCase();
  if (s === "ethereum" || s === "eth" || s === "mainnet" || s === "1") {
    return { name: "ethereum", chainId: ETH_L1_CHAIN_ID };
  }
  if (s === "base" || s === "base_mainnet" || s === "8453") {
    return { name: "base", chainId: BASE_CHAIN_ID };
  }
  if (s === "arbitrum" || s === "arb" || s === "42161") {
    return { name: "arbitrum", chainId: ARBITRUM_CHAIN_ID };
  }
  return null;
}

// -----------------------------------------------------------------------------
// 1. Mandatory `revm` Pre-Broadcast Simulation Gate (Exact BigInt)
// -----------------------------------------------------------------------------

/**
 * Enforces mandatory local `revm` / `eth_call` simulation prior to any bundle planning:
 *   - zero-block lag (`simStateBlock === headBlock` when `maxBlockLag = 0`)
 *   - non-reverted execution (`simReverted === false`)
 *   - gas strictly within ceiling (`simulatedGasUsed <= gasSafetyCeiling`)
 *   - fresh simulation timestamp (`0 <= nowMs - simTsMs <= maxSimAgeMs`)
 *   - exact BigInt net profit:
 *       `netProfitWei = grossProfitWei - gasCostWei - builderTipWei - flashFeeWei > safetyMarginWei`
 */
export function verifyRevmSimulationGate({
  chain = "ethereum",
  protocol = "morpho_preliq",
  simEngine = "local_revm",
  simReverted,
  simRevertReason = "",
  simulatedGasUsed,
  gasSafetyCeiling,
  gasPriceWei,
  builderTipWei = 0n,
  grossProfitWei,
  flashFeeWei = 0n,
  flashLoanFeeWei = null,
  safetyMarginWei = 0n,
  simStateBlock,
  headBlock,
  simTsMs,
  nowMs,
  maxBlockLag = 0,
  maxSimAgeMs = 1_000,
  expectedOutAmount = null,
  simulatedOutAmount = null,
  minOutAmount = null,
  feeOnTransferBp = 0n,
  maxAllowedFotBp = 50n,
  env = process.env,
} = {}) {
  assertHiddenEdgesDisarmed(env);

  const engine = reqNonEmptyStr("simEngine", simEngine).toLowerCase();
  if (!VALID_SIM_ENGINES.has(engine)) {
    throw new RevmGateValidationError("INVALID_SIM_ENGINE", "simEngine must be local_revm or local_eth_call");
  }
  const chainName = reqNonEmptyStr("chain", String(chain)).toLowerCase();
  const protoName = reqNonEmptyStr("protocol", protocol).toLowerCase();
  if (!HIDDEN_EDGE_PROTOCOLS.has(protoName)) {
    throw new RevmGateValidationError("INVALID_PROTOCOL", `unsupported protocol ${protoName}`);
  }

  const reverted = reqBool("simReverted", simReverted);
  const gasUsed = reqBig("simulatedGasUsed", simulatedGasUsed, { min: 1n });
  const gasCeil = reqBig("gasSafetyCeiling", gasSafetyCeiling, { min: 1n });
  const gasPx = reqBig("gasPriceWei", gasPriceWei, { min: 0n });
  const tipWei = reqBig("builderTipWei", builderTipWei, { min: 0n });
  const grossWei = reqSignedBig("grossProfitWei", grossProfitWei);
  const flashWei = reqBig("flashFeeWei", flashLoanFeeWei !== null && flashLoanFeeWei !== undefined ? flashLoanFeeWei : flashFeeWei, {
    min: 0n,
  });
  const marginWei = reqBig("safetyMarginWei", safetyMarginWei, { min: 0n });
  const fotBp = reqBig("feeOnTransferBp", feeOnTransferBp, { min: 0n, max: BPS });
  const maxFotBp = reqBig("maxAllowedFotBp", maxAllowedFotBp, { min: 0n, max: BPS });

  const sBlock = reqInt("simStateBlock", simStateBlock, { min: 1 });
  const hBlock = reqInt("headBlock", headBlock, { min: 1 });
  const sTs = reqInt("simTsMs", simTsMs, { min: 1 });
  const clockMs = reqInt("nowMs", nowMs, { min: 1 });
  const blkLagCap = reqInt("maxBlockLag", maxBlockLag, { min: 0, max: 10 });
  const ageCapMs = reqInt("maxSimAgeMs", maxSimAgeMs, { min: 0, max: 60_000 });

  const reasons = [];
  if (reverted) reasons.push("REVM_SIMULATION_REVERTED");
  if (gasUsed > gasCeil) reasons.push("GAS_EXCEEDS_SAFETY_CEILING");
  if (sBlock > hBlock) reasons.push("FUTURE_SIMULATION_BLOCK");
  else if (hBlock - sBlock > blkLagCap) reasons.push("STALE_SIMULATION_BLOCK");
  if (sTs > clockMs) reasons.push("FUTURE_SIMULATION_TIMESTAMP");
  else if (clockMs - sTs > ageCapMs) reasons.push("STALE_SIMULATION_TIMESTAMP");
  if (fotBp > maxFotBp) reasons.push("FEE_ON_TRANSFER_BPS_EXCEEDED");

  let effectiveOutAfterFot = null;
  if (expectedOutAmount !== null || simulatedOutAmount !== null || minOutAmount !== null) {
    const expOut = reqBig("expectedOutAmount", expectedOutAmount, { min: 1n });
    const simOut = reqBig("simulatedOutAmount", simulatedOutAmount, { min: 0n });
    const minOut = reqBig("minOutAmount", minOutAmount, { min: 1n });
    const fotDeduction = mulDivCeil(simOut, fotBp, BPS);
    effectiveOutAfterFot = simOut > fotDeduction ? simOut - fotDeduction : 0n;
    if (simOut < minOut || effectiveOutAfterFot < minOut || expOut < minOut) {
      reasons.push("SIMULATED_OUTPUT_BELOW_MIN_OUT");
    }
  }

  // Exact BigInt profit equation:
  // netProfitWei = grossProfitWei - gasCostWei - builderTipWei - flashFeeWei > safetyMarginWei
  const gasCostWei = gasUsed * gasPx;
  const totalCostWei = gasCostWei + tipWei + flashWei;
  const netProfitWei = grossWei - totalCostWei;
  const surplusAboveMarginWei = netProfitWei - marginWei;
  if (netProfitWei <= marginWei) {
    reasons.push("NET_PROFIT_AT_OR_BELOW_SAFETY_MARGIN");
  }

  const uniqueReasons = [...new Set(reasons)];
  const passed = uniqueReasons.length === 0;

  const result = {
    schema: SCHEMA,
    passed,
    failClosed: !passed,
    liveArmed: false,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    broadcastsAttempted: 0,
    chain: chainName,
    protocol: protoName,
    simEngine: engine,
    simReverted: reverted,
    simRevertReason: typeof simRevertReason === "string" ? redactUrl(simRevertReason).slice(0, 96) : "",
    blockLag: hBlock >= sBlock ? hBlock - sBlock : -1,
    simAgeMs: clockMs >= sTs ? clockMs - sTs : -1,
    simulatedGasUsed: gasUsed,
    simStateBlock: sBlock,
    headBlock: hBlock,
    simTsMs: sTs,
    gasSafetyCeiling: gasCeil,
    gasPriceWei: gasPx,
    gasCostWei,
    builderTipWei: tipWei,
    flashFeeWei: flashWei,
    grossProfitWei: grossWei,
    netProfitWei,
    safetyMarginWei: marginWei,
    surplusAboveMarginWei,
    effectiveOutAfterFot,
    revertGasSavedWei: passed ? 0n : gasCostWei,
    reasons: uniqueReasons,
    status: passed ? "REVM_SIMULATION_GATE_PASSED" : `BLOCKED_${uniqueReasons[0]}`,
  };
  result.evidenceDigest = revmEvidenceDigest(result);
  ISSUED_REVM_GATE_RESULTS.add(result);
  return result;
}

// -----------------------------------------------------------------------------
// 2. 4-Builder Private Fan-Out & Base 200ms Flashblocks Priority Router
// -----------------------------------------------------------------------------

/**
 * Plans private bundle inclusion with ZERO public mempool leakage:
 *   - Ethereum L1 (`ethereum` / 1): 4-builder simultaneous private fan-out
 *     (`Flashbots`, `Titan`, `Beaver`, `rsync`).
 *   - Base (`base` / 8453): `200 ms` Flashblocks sub-block priority routing
 *     (`1,800 ms` / `10.00x` speedup) for Morpho PreLiq / Euler EVC / Firepit.
 * Requires a passing `revmGateResult`.
 */
export function planMultiBuilderPrivateFanout({
  chain = "ethereum",
  protocol = "morpho_preliq",
  opportunityKind = "preliquidation",
  revmGateResult = null,
  builderHealth = null,
  maxTipShareBp = 4_000n,
  subBlockIndex = 0,
  flashblocksElapsedMs = 40,
  rpcRttMs = 15,
  env = process.env,
} = {}) {
  assertHiddenEdgesDisarmed(env);

  const normChain = normalizeHiddenEdgeChain(chain);
  const protoName = reqNonEmptyStr("protocol", protocol).toLowerCase();
  const oppKind = reqNonEmptyStr("opportunityKind", opportunityKind).toLowerCase();
  const tipShareBp = reqBig("maxTipShareBp", maxTipShareBp, { min: 1n, max: BPS - 1n });
  const subIdx = reqInt("subBlockIndex", subBlockIndex, { min: 0, max: 9 });
  const fbElapsed = reqInt("flashblocksElapsedMs", flashblocksElapsedMs, { min: 0, max: 10_000 });
  const rttMs = reqInt("rpcRttMs", rpcRttMs, { min: 0, max: 10_000 });

  const reasons = [];
  if (!normChain) {
    reasons.push("UNSUPPORTED_CHAIN_FOR_MULTIBUILDER_ROUTE");
  }
  if (!HIDDEN_EDGE_PROTOCOLS.has(protoName)) {
    reasons.push("UNSUPPORTED_HIDDEN_EDGE_PROTOCOL");
  }
  if (isForbiddenEdgeKind(oppKind) || !CLEAN_EDGE_KINDS.has(oppKind)) {
    reasons.push("SANDWICH_OR_FORBIDDEN_EDGE_BLOCKED");
  }
  if (!revmGateResult || revmGateResult.passed !== true) {
    reasons.push("REVM_PREGATE_REQUIRED_OR_FAILED");
  } else if (!isVerifiedRevmGateResult(revmGateResult)) {
    // Fabricated / caller-injected `{ passed: true }` without verifiable simulation evidence.
    reasons.push("REVM_SIMULATION_EVIDENCE_UNVERIFIED");
  }

  const preTipSurplusWei =
    revmGateResult && typeof revmGateResult.grossProfitWei === "bigint"
      ? revmGateResult.grossProfitWei - (revmGateResult.gasCostWei ?? 0n) - (revmGateResult.flashFeeWei ?? 0n)
      : 0n;
  const builderTipWei = typeof revmGateResult?.builderTipWei === "bigint" ? revmGateResult.builderTipWei : 0n;
  const strictTipCeilingWei = strictShareCeilingWei(preTipSurplusWei, tipShareBp);
  if (revmGateResult?.passed === true && builderTipWei > 0n && builderTipWei > strictTipCeilingWei) {
    reasons.push("BUILDER_TIP_EXCEEDS_MAX_SHARE");
  }

  if (normChain?.name === "base") {
    if (fbElapsed + rttMs > BASE_FLASHBLOCKS_SUB_BLOCK_MS) {
      reasons.push("BASE_FLASHBLOCKS_200MS_WINDOW_MISSED");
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
      publicMempoolAllowed: false,
      zeroMempoolLeakage: true,
      chain: "base",
      chainId: BASE_CHAIN_ID,
      protocol: protoName,
      inclusionPath: accepted ? "BASE_200MS_FLASHBLOCKS" : "NONE",
      selectedBuilders: accepted ? ["BaseFlashblocksSequencer"] : [],
      builderCount: accepted ? 1 : 0,
      subBlockIndex: subIdx,
      subBlockIntervalMs: BASE_FLASHBLOCKS_SUB_BLOCK_MS,
      standardBlockMs: BASE_STANDARD_BLOCK_MS,
      latencyReductionMs,
      speedupFactorX: `${Math.floor(BASE_STANDARD_BLOCK_MS / BASE_FLASHBLOCKS_SUB_BLOCK_MS)}.00x`,
      subBlockRemainingMs,
      revmGateVerified: revmGateResult?.passed === true,
      strictTipCeilingWei,
      plannedTipWei: accepted ? builderTipWei : 0n,
      netProfitWei: accepted ? revmGateResult.netProfitWei : 0n,
      safetyMarginWei: revmGateResult?.safetyMarginWei ?? 0n,
      reasons: uniqueReasons,
      status: accepted ? "PLANNED_BASE_200MS_FLASHBLOCKS" : `REJECTED_${uniqueReasons[0]}`,
    };
  }

  // Ethereum L1 / EVM 4-builder private bundle fan-out (zero public mempool leakage)
  const healthMap = new Map(FOUR_PRIVATE_BUILDERS.map((b) => [b.toLowerCase(), true]));
  if (builderHealth !== null && builderHealth !== undefined) {
    if (typeof builderHealth !== "object" || Array.isArray(builderHealth)) {
      throw new RevmGateValidationError("INVALID_BUILDER_HEALTH", "builderHealth must be an object");
    }
    for (const [k, v] of Object.entries(builderHealth)) {
      const norm = k.trim().toLowerCase();
      if (healthMap.has(norm)) healthMap.set(norm, reqBool(`builderHealth[${k}]`, v));
    }
  }
  const selectedBuilders = FOUR_PRIVATE_BUILDERS.filter((b) => healthMap.get(b.toLowerCase()) === true);
  if (selectedBuilders.length === 0) {
    reasons.push("NO_HEALTHY_PRIVATE_BUILDERS");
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
    publicMempoolAllowed: false,
    zeroMempoolLeakage: true,
    chain: normChain ? normChain.name : redactUrl(String(chain)).slice(0, 32),
    chainId: normChain ? normChain.chainId : null,
    protocol: protoName,
    inclusionPath: accepted ? "ETH_L1_PRIVATE_4BUILDER_FANOUT" : "NONE",
    selectedBuilders: accepted ? selectedBuilders : [],
    builderCount: accepted ? selectedBuilders.length : 0,
    revmGateVerified: revmGateResult?.passed === true,
    strictTipCeilingWei,
    plannedTipWei: accepted ? builderTipWei : 0n,
    netProfitWei: accepted ? revmGateResult.netProfitWei : 0n,
    safetyMarginWei: revmGateResult?.safetyMarginWei ?? 0n,
    reasons: uniqueReasons,
    status: accepted ? "PLANNED_ETH_L1_PRIVATE_4BUILDER_FANOUT" : `REJECTED_${uniqueReasons[0]}`,
  };
}

// -----------------------------------------------------------------------------
// 3. Unified Entrypoint for Hidden Edges Runner
// -----------------------------------------------------------------------------

export function evaluateHiddenEdgeBundle({
  chain = "ethereum",
  protocol = "morpho_preliq",
  opportunityKind = "preliquidation",
  revm = null,
  revmGateResult = null,
  builderHealth = null,
  maxTipShareBp = 4_000n,
  subBlockIndex = 0,
  flashblocksElapsedMs = 40,
  rpcRttMs = 15,
  env = process.env,
} = {}) {
  assertHiddenEdgesDisarmed(env);

  const normChain = normalizeHiddenEdgeChain(chain);
  const activeRevm =
    revmGateResult !== null && revmGateResult !== undefined
      ? revmGateResult
      : revm && typeof revm === "object"
        ? verifyRevmSimulationGate({
            chain: normChain ? normChain.name : String(chain || "ethereum"),
            protocol,
            ...revm,
            env,
          })
        : null;

  const routePlan = planMultiBuilderPrivateFanout({
    chain,
    protocol,
    opportunityKind,
    revmGateResult: activeRevm,
    builderHealth,
    maxTipShareBp,
    subBlockIndex,
    flashblocksElapsedMs,
    rpcRttMs,
    env,
  });

  const reasons = [
    ...new Set([
      ...(activeRevm && !activeRevm.passed ? activeRevm.reasons : []),
      ...routePlan.reasons,
    ]),
  ];
  const revmOk = isVerifiedRevmGateResult(activeRevm);
  const accepted = revmOk && routePlan.accepted === true && reasons.length === 0;

  return {
    schema: SCHEMA,
    accepted,
    failClosed: !accepted,
    liveArmed: false,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    broadcastsAttempted: 0,
    publicMempoolAllowed: false,
    zeroMempoolLeakage: true,
    chain: routePlan.chain,
    chainId: routePlan.chainId,
    protocol: routePlan.protocol,
    inclusionPath: accepted ? routePlan.inclusionPath : "NONE",
    selectedBuilders: accepted ? routePlan.selectedBuilders : [],
    builderCount: accepted ? routePlan.builderCount : 0,
    revmGateVerified: revmOk,
    netProfitWei: activeRevm ? activeRevm.netProfitWei : 0n,
    safetyMarginWei: activeRevm ? activeRevm.safetyMarginWei : 0n,
    revmGate: activeRevm,
    routePlan,
    reasons,
    status: accepted ? routePlan.status : `REJECTED_${reasons[0] || "UNKNOWN"}`,
  };
}

// -----------------------------------------------------------------------------
// Deterministic Self-Check Suite (called by deploy/soak_all_bots.mjs)
// -----------------------------------------------------------------------------

export function runSelfCheck(env = { HIDDEN_EDGES_LIVE_ARMED: "0" }) {
  const checks = [];
  const add = (id, ok, detail) => checks.push({ id, ok: ok === true, detail });
  const nowMs = 1_795_996_800_000;

  const baseRevm = {
    simEngine: "local_revm",
    simReverted: false,
    simulatedGasUsed: 280_000n,
    gasSafetyCeiling: 500_000n,
    gasPriceWei: 15n * GWEI, // gasCostWei = 4.2e15
    builderTipWei: 3_000_000_000_000_000n, // 3.0e15
    flashFeeWei: 800_000_000_000_000n, // 0.8e15
    grossProfitWei: 20_000_000_000_000_000n, // 20.0e15 -> net = 12.0e15
    safetyMarginWei: 2_000_000_000_000_000n, // 2.0e15 -> 12e15 > 2e15 PASS
    simStateBlock: 22_000_500,
    headBlock: 22_000_500,
    simTsMs: nowMs - 40,
    nowMs,
  };

  // 1. Exact BigInt revm simulation pass & revert refusal
  const gPass = verifyRevmSimulationGate({ chain: "ethereum", protocol: "morpho_preliq", ...baseRevm, env });
  const gRev = verifyRevmSimulationGate({
    chain: "ethereum",
    protocol: "morpho_preliq",
    ...baseRevm,
    simReverted: true,
    simRevertReason: "HEALTH_FACTOR_OK",
    env,
  });
  add(
    "revm_gate_exact_bigint_profit_and_revert_refusal",
    gPass.passed &&
      gPass.netProfitWei === 12_000_000_000_000_000n &&
      gPass.surplusAboveMarginWei === 10_000_000_000_000_000n &&
      !gRev.passed &&
      gRev.reasons.includes("REVM_SIMULATION_REVERTED") &&
      gRev.revertGasSavedWei === 4_200_000_000_000_000n,
    `netWei=${gPass.netProfitWei} revBlocked=${!gRev.passed}`,
  );

  // 2. Zero-block lag, gas ceiling, and safety-margin equality refusals
  const gStale = verifyRevmSimulationGate({
    chain: "ethereum",
    protocol: "euler_evc",
    ...baseRevm,
    simStateBlock: 22_000_499,
    headBlock: 22_000_500,
    env,
  });
  const gGasOver = verifyRevmSimulationGate({
    chain: "ethereum",
    protocol: "firepit",
    ...baseRevm,
    simulatedGasUsed: 500_001n,
    env,
  });
  const gEdgeMargin = verifyRevmSimulationGate({
    chain: "ethereum",
    protocol: "morpho_preliq",
    ...baseRevm,
    safetyMarginWei: 12_000_000_000_000_000n, // net == safetyMargin -> must refuse (strict >)
    env,
  });
  add(
    "revm_zero_block_lag_gas_cap_and_strict_margin",
    !gStale.passed &&
      gStale.reasons.includes("STALE_SIMULATION_BLOCK") &&
      !gGasOver.passed &&
      gGasOver.reasons.includes("GAS_EXCEEDS_SAFETY_CEILING") &&
      !gEdgeMargin.passed &&
      gEdgeMargin.reasons.includes("NET_PROFIT_AT_OR_BELOW_SAFETY_MARGIN"),
    `stale=${gStale.reasons[0]} gas=${gGasOver.reasons[0]} margin=${gEdgeMargin.reasons[0]}`,
  );

  // 3. 4-builder private fan-out (Flashbots, Titan, Beaver, rsync), zero public mempool leakage
  const fan4 = evaluateHiddenEdgeBundle({
    chain: "ethereum",
    protocol: "euler_evc",
    opportunityKind: "liquidation",
    revm: baseRevm,
    env,
  });
  const fanNoRevm = evaluateHiddenEdgeBundle({
    chain: "ethereum",
    protocol: "euler_evc",
    opportunityKind: "liquidation",
    revm: null,
    env,
  });
  add(
    "four_builder_private_fanout_and_mandatory_revm",
    fan4.accepted &&
      fan4.builderCount === 4 &&
      fan4.selectedBuilders.join(",") === "Flashbots,Titan,Beaver,rsync" &&
      fan4.publicMempoolAllowed === false &&
      fan4.zeroMempoolLeakage === true &&
      !fanNoRevm.accepted &&
      fanNoRevm.reasons.includes("REVM_PREGATE_REQUIRED_OR_FAILED"),
    `builders=${fan4.selectedBuilders.join(",")} noRevm=${fanNoRevm.reasons[0]}`,
  );

  // 4. Base 200ms Flashblocks sub-block priority routing for Morpho PreLiq / Euler EVC / Firepit
  const baseFbOk = evaluateHiddenEdgeBundle({
    chain: "base",
    protocol: "morpho_preliq",
    opportunityKind: "preliquidation",
    revm: { ...baseRevm, gasPriceWei: 50_000_000n },
    flashblocksElapsedMs: 65,
    rpcRttMs: 20,
    env,
  });
  const baseFbLate = evaluateHiddenEdgeBundle({
    chain: "base",
    protocol: "firepit",
    opportunityKind: "firepit_release",
    revm: { ...baseRevm, gasPriceWei: 50_000_000n },
    flashblocksElapsedMs: 180,
    rpcRttMs: 35,
    env,
  });
  add(
    "base_200ms_flashblocks_priority_and_window_gate",
    baseFbOk.accepted &&
      baseFbOk.inclusionPath === "BASE_200MS_FLASHBLOCKS" &&
      baseFbOk.routePlan.latencyReductionMs === 1_800 &&
      !baseFbLate.accepted &&
      baseFbLate.reasons.includes("BASE_FLASHBLOCKS_200MS_WINDOW_MISSED"),
    `path=${baseFbOk.inclusionPath} late=${baseFbLate.reasons[0]}`,
  );

  // 5. Sandwich hard-blocked & HIDDEN_EDGES_LIVE_ARMED=1 strictly refused
  const sandwich = evaluateHiddenEdgeBundle({
    chain: "ethereum",
    protocol: "morpho_preliq",
    opportunityKind: "retail_sandwich",
    revm: baseRevm,
    env,
  });
  let armedRefused = false;
  try {
    evaluateHiddenEdgeBundle({
      chain: "ethereum",
      protocol: "morpho_preliq",
      revm: baseRevm,
      env: { HIDDEN_EDGES_LIVE_ARMED: "1" },
    });
  } catch (err) {
    armedRefused = err instanceof SafetyError && err.code === "LIVE_ARMED_REFUSED";
  }
  add(
    "clean_edge_and_disarmed_guard",
    !sandwich.accepted && sandwich.reasons.includes("SANDWICH_OR_FORBIDDEN_EDGE_BLOCKED") && armedRefused,
    `sandwichBlocked=${!sandwich.accepted} armedRefused=${armedRefused}`,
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
