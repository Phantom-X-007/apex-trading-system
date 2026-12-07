/**
 * APEX Oracle-Lag, Rebase-Block & Pendle Bot — unified coalesced DRY-RUN loop (Wave 18-B, Pure Lane A).
 *
 * Orchestrates all three read-only scanners in a single coalesced polling loop:
 *   1. Oracle-Lag Deviation & Heartbeat Pre-Stager (`oracle_lag_watcher.mjs`)
 *   2. LST / ERC-4626 Rebase-Block Arb Scanner (`rebase_arb_scanner.mjs`)
 *   3. Pendle `SY <-> PT + YT` Flash-Mint / Maturity Convergence Scanner (`pendle_arb_scanner.mjs`)
 *
 * Each cycle enforces HALT + persisted rolling revert-gas circuit breaker -> runs scanners -> deduplicates
 * alerts -> writes atomic `state/paper/oracle_rebase_bot/keeper_status.json` + rotated `events.jsonl`.
 *
 * DISARMED BY DEFAULT: `ORACLE_REBASE_LIVE_ARMED=0` (or unset) runs the read-only scan plane; any value other than "0" /
 * "1" exits 2. Wave 58 PR-B8 (Lane B): "1" arms ONLY after the shared live preflight (keepers_evm/evm_live_signer.mjs:
 * key, https RPC, private relay / sequencer, caps, V3 executor) passes and never with --offline-sample (else exit 2
 * before any I/O). Armed, gate-accepted plans with an owner-verified route go through ApexAtomicFlashExecutorV3
 * executeFlashSteps / executeBatchSteps (profit probe, minProfit, caps, journal, private submission).
 */
import crypto from "node:crypto";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import {
  SCHEMA_VERSION,
  BROADCAST_CAPABLE,
  DEFAULT_STATE_DIR,
  CHAIN_IDS_BY_NAME,
  SafetyError,
  assertDisarmed,
  atomicWriteFileSync,
  appendEvent,
  chainNameForId,
  checkHalt,
  createCircuitBreaker,
  errText,
  loadEnvFile,
  makeFailoverRpc,
  parseDecimalToScaled,
  redactUrl,
  reqInt,
  revertLaneFor,
  safeJson,
  sleep,
} from "./rpc_safety.mjs";
import {
  SUPPORTED_WS_REF_PROTOCOLS,
  createLiveRefPriceStreamAdapter,
  oracleLagConfigFromEnv,
  scanOracleLag,
  trustedTimesOf,
  validateWsUrl,
} from "./oracle_lag_watcher.mjs";
import { rebaseArbConfigFromEnv, scanRebaseArb } from "./rebase_arb_scanner.mjs";
import { O3_ONCHAIN_AGE_FILE, appendO3OnchainAgeRows } from "./o3_onchain_age_log.mjs";
import { guardExclusiveResult, liveOracleLagEvidenceFromConfig, oracleLagEvidenceProbes } from "./oracle_lag_live_inputs.mjs";
import { createCoalescedOracleLagSource, createLiveOracleLagSimulationSource, guardSimulationResult } from "./oracle_lag_sim_evidence.mjs";
import {
  LiveSignerError, isValidAddress, maskAddress, nativeUsdMicroForChain, nativeUsdMicroFromEnv, openEvmLiveSession, resolveLiveArming, scanPlaneEnv, weiToUsdUnits,
} from "../keepers_evm/evm_live_signer.mjs";
import { SoakMetrics, elapsedMs } from "../keepers_evm/soak_metrics.mjs";
import { createPollDeadline, createPushHeadGate, createPushTriggerSet } from "../keepers_evm/push_trigger.mjs";
import { evmStatusModeFields } from "../keepers_evm/evm_status_mode.mjs";
import { isWrappedNativeToken } from "../keepers_evm/executor_v3_encoder.mjs";

// Wave 61 B10: process-lifetime soak totals embedded in keeper_status.json (observation only, never raises).
const ORACLE_REBASE_SOAK_METRICS = new SoakMetrics();
import { buildOracleRebaseLivePlans, isBindableAtomicOracleRebaseRoute, loadOracleRebaseRoutes, oracleRebaseLiveSpec, routeChainIdOf } from "./oracle_rebase_live_plans.mjs";
import { MATURITY_MODE_ATOMIC_REDEEM, pendleArbConfigFromEnv, scanPendleArb } from "./pendle_arb_scanner.mjs";
import {
  SCHEMA as ORACLE_EVIDENCE_SCHEMA,
  applyL2DataFeeToOracleRebasePlan,
  attachVerifiedOracleLagEvidence,
  buildOracleLagEvidence,
  lintOracleRebaseV3Route,
} from "./oracle_lag_evidence.mjs";
import {
  DEFAULT_PENDLE_LIVE_STATE_REL_PATH,
  GWEI as NEXTGEN_GWEI,
  REPO_ROOT as ORACLE_REPO_ROOT,
  SCHEMA as NEXTGEN_PENDLE_PYTH_SCHEMA,
  evaluatePendlePtYtImpliedYieldSpread,
  evaluatePendlePythLatencyGate,
  loadVerifiedPendleLiveState,
  verifyOracleFreshnessAndConfidence,
  verifyOracleRebaseRevmPreGate,
} from "./pendle_pyth_latency_gate.mjs";
import {
  DETERMINISTIC_FAILURE_CACHE_MAX_ENTRIES,
  DeterministicFailureCache,
  EXACT_HOP_QUOTE_CACHE_MAX_ENTRIES,
  ExactHopQuoteCache,
  RouteDependencyIndex,
  canonicalDependencyContentDigest,
  computeMonotonicLatencyBreakdown,
  hasRelevantDependencyUpdate,
  readMonotonicNs,
  stripSensitiveWorkerEnv,
} from "../deploy/multichain_route_cache_engine.mjs";
import {
  FLEET_KERNELS_CONTRACT,
  fleetKernelsContract,
  loadNativeFleetKernel,
  mcErc4626PendleQuoteTwin,
  nativeFleetStatus,
  quoteErc4626Pendle,
  resetNativeFleetKernel,
} from "./native_fleet_kernel.mjs";

const MODULE_DIR = path.dirname(fileURLToPath(import.meta.url));
const REALERT_EVERY_CYCLES = 30;

export const HELP = `usage: node oracle_rebase_runner.mjs [--once] [--poll-ms N] [--offline-sample] [--state-dir DIR] [--help]
  --once             run one cycle and exit (exit 3 if HALT or the circuit breaker is tripped); with pyth_hermes it
                     first waits up to 15 s for a head-liveness witness (exit 1 if none: no plan without Hermes)
  --poll-ms N        coalesced loop interval in ms (500..600000, default 3000)
  --offline-sample   run all 3 scanners on built-in fixtures with zero network access
  --state-dir DIR    state directory (default state/paper/oracle_rebase_bot; ORACLE_REBASE_STATE_DIR overrides)
STRICTLY DISARMED by default: ORACLE_REBASE_LIVE_ARMED=0 runs read-only and cannot broadcast. ORACLE_REBASE_LIVE_ARMED=1
arms only with a complete live preflight (key, https RPC, private relay, caps, V3 executor), never with --offline-sample.`;

export function parseArgs(argv) {
  // W68: 1,000 ms is the FALLBACK poll (no reference stream, or it went stale); a live stream suppresses it.
  const out = { once: false, pollMs: 1000, offlineSample: false, stateDir: null, help: false };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a === "--once") out.once = true;
    else if (a === "--offline-sample") out.offlineSample = true;
    else if (a === "--help" || a === "-h") out.help = true;
    else if (a === "--poll-ms") {
      const v = argv[++i];
      if (!/^\d{1,7}$/.test(v ?? "")) throw new SafetyError("USAGE", "--poll-ms needs an integer");
      out.pollMs = reqInt("--poll-ms", Number(v), { min: 500, max: 600_000 });
    } else if (a === "--state-dir") {
      const v = argv[++i];
      if (!v) throw new SafetyError("USAGE", "--state-dir needs a path");
      out.stateDir = v;
    } else {
      throw new SafetyError("USAGE", `unknown argument ${String(a).slice(0, 40)}`);
    }
  }
  return out;
}

/**
 * Coalesce triggers of an async cycle: triggers arriving while a cycle is active queue at most one follow-up run.
 */
export function createCoalescedRunner(task, { onError = () => {} } = {}) {
  let running = null;
  let queued = false;
  async function loop() {
    do {
      queued = false;
      try {
        await task();
      } catch (e) {
        onError(e);
      }
    } while (queued);
  }
  function trigger() {
    if (running) {
      queued = true;
      return running;
    }
    running = loop().finally(() => {
      running = null;
    });
    return running;
  }
  return {
    trigger,
    get busy() {
      return running !== null;
    },
  };
}

export function buildConfig(env, args) {
  const stateDir = path.resolve(args.stateDir || env.ORACLE_REBASE_STATE_DIR || DEFAULT_STATE_DIR);
  return {
    stateDir,
    oracleLag: oracleLagConfigFromEnv(env),
    rebaseArb: rebaseArbConfigFromEnv(env),
    pendleArb: pendleArbConfigFromEnv(env),
    breaker: {
      maxRollingRevertGasUsdMicro: parseDecimalToScaled(
        "ORACLE_REBASE_MAX_REVERT_GAS_USD",
        env.ORACLE_REBASE_MAX_REVERT_GAS_USD || "25",
        6,
      ),
      windowS: reqInt("ORACLE_REBASE_REVERT_WINDOW_S", Number(env.ORACLE_REBASE_REVERT_WINDOW_S || 3600), { min: 1 }),
      maxConsecutiveReverts: reqInt(
        "ORACLE_REBASE_MAX_CONSECUTIVE_REVERTS",
        Number(env.ORACLE_REBASE_MAX_CONSECUTIVE_REVERTS || 3),
        { min: 1 },
      ),
      l2MaxConsecutiveReverts: reqInt("ORACLE_REBASE_L2_MAX_CONSECUTIVE_REVERTS", Number(env.ORACLE_REBASE_L2_MAX_CONSECUTIVE_REVERTS || 10), { min: 1 }),
      l2MaxCooldownsPerDay: reqInt("ORACLE_REBASE_L2_MAX_COOLDOWNS_PER_DAY", Number(env.ORACLE_REBASE_L2_MAX_COOLDOWNS_PER_DAY || 3), { min: 1 }),
    },
  };
}

function alertKey(plan) {
  return `${plan.kind}:${plan.opportunityId}:${plan.level ?? "READY"}`;
}

/**
 * Wave 44-A: Runner-wired Pyth Hermes / Chainlink freshness & confidence gate,
 * exact-BigInt Pendle PT/YT implied yield spread evaluator (optional read-only
 * `state/defi_yields_pendle_live.json`), and mandatory `revm` simulation pre-gate.
 */
export function evaluateOracleRebaseWithLatencyGate(params = {}) {
  const res = evaluatePendlePythLatencyGate(params);
  return {
    ...res,
    runnerWired: true,
    liveArmed: false,
    liveBroadcastCapable: BROADCAST_CAPABLE,
    broadcastsAttempted: 0,
  };
}

const gateMs = (s, capMs) => (typeof s === "bigint" && s >= 0n ? Number(s * 1_000n > BigInt(capMs) ? BigInt(capMs) : s * 1_000n) : undefined);
const gateBp = (v) => (typeof v === "bigint" && v >= 0n ? (v > 10_000n ? 10_000n : v) : undefined);

/**
 * Wave 58: build the Pyth/Chainlink freshness, Pendle spread and revm gate inputs for one plan.
 *   - `sample === true`: deterministic offline fixtures, explicitly labelled `SAMPLE_FIXTURE`.
 *   - live: only evidence carried by the plan (`plan.oracleEvidence = { pyth, chainlink }`,
 *     `plan.pendleEvidence`, `plan.simulation`); anything missing stays `null` and the gate fails closed.
 *   - W69: `simulation` is the live supplier's record for this plan object (oracle_lag_sim_evidence.mjs; it wins over
 *     `plan.simulation`), judged against `gateNowMs` (the PC clock read after the simulation ran). Oracle evidence is
 *     re-checked under the bounds it was verified under (its feed's heartbeat + grace, Pyth age, confidence, sanity
 *     divergence), clamped to the gate's own maxima; evidence that names none keeps the gate's legacy defaults.
 */
export function latencyGateInputsForPlan(plan, { sample = false, evalNowMs, cycle = 1, isPendle = false, livePendleState = null, simulation = undefined, gateNowMs = evalNowMs } = {}) {
  if (sample) {
    const gasUsed = 300_000n;
    const gasPriceWei = 10n * NEXTGEN_GWEI;
    const gasCostWei = gasUsed * gasPriceWei;
    return {
      evidenceSource: "SAMPLE_FIXTURE",
      oracle: {
        pyth: { price: 320_000_000_000n, conf: 200_000_000n, expo: -8, publishTimeMs: evalNowMs - 250 },
        chainlink: { answer: 320_050_000_000n, decimals: 8, roundId: 100n, answeredInRound: 100n, updatedAtMs: evalNowMs - 5_000 },
        nowMs: evalNowMs,
      },
      pendle: isPendle
        ? {
            marketId: plan.opportunityId ?? "pendle-sample",
            asset: String(plan.marketSymbol || "SY").slice(0, 24),
            ptImpliedFixedApyBp: 1_150n,
            underlyingFloatingApyBp: 900n,
            daysToMaturity: 90n,
            liquidityUsdMicro: 5_000_000_000_000n,
            pendleLiveState: livePendleState,
          }
        : null,
      revm: {
        chain: String(plan.chain || "ethereum").toLowerCase(),
        simEngine: "local_revm",
        simReverted: false,
        simulatedGasUsed: gasUsed,
        gasSafetyCeiling: 600_000n,
        gasPriceWei,
        builderTipWei: 1_000_000_000_000_000n,
        flashFeeWei: 0n,
        grossProfitWei: gasCostWei + 5_000_000_000_000_000n,
        safetyMarginWei: 500_000_000_000_000n,
        simStateBlock: 22_000_800 + cycle,
        headBlock: 22_000_800 + cycle,
        simTsMs: evalNowMs,
        nowMs: evalNowMs,
      },
    };
  }
  // Oracle ages are judged against the BLOCK time the evidence was verified at (ev.nowS), never the PC clock.
  const ev = plan?.oracleEvidence;
  const oracle = ev && typeof ev === "object" && ev.pyth && ev.chainlink && typeof ev.nowS === "bigint" && ev.nowS > 0n
    ? {
        pyth: ev.pyth, chainlink: ev.chainlink, nowMs: Number(ev.nowS * 1_000n),
        maxChainlinkAgeMs: gateMs(ev.maxChainlinkAgeS, 86_400_000), maxPythAgeMs: gateMs(ev.maxPythAgeS, 300_000),
        maxConfidenceBp: gateBp(ev.maxConfidenceRatioBps), maxOracleDivergenceBp: gateBp(ev.maxSanityDivergenceBps),
      }
    : null;
  const pe = plan?.pendleEvidence;
  const pendle =
    isPendle && pe && typeof pe === "object" &&
    ["ptImpliedFixedApyBp", "underlyingFloatingApyBp", "daysToMaturity", "liquidityUsdMicro"].every((k) => typeof pe[k] === "bigint")
      ? {
          marketId: plan.opportunityId ?? "pendle",
          asset: String(plan.marketSymbol || "SY").slice(0, 24),
          ptImpliedFixedApyBp: pe.ptImpliedFixedApyBp,
          underlyingFloatingApyBp: pe.underlyingFloatingApyBp,
          daysToMaturity: pe.daysToMaturity,
          liquidityUsdMicro: pe.liquidityUsdMicro,
          pendleLiveState: livePendleState,
        }
      : null;
  const sim = simulation !== undefined ? simulation : plan?.simulation;
  const simBlockOk = (typeof sim?.blockNumber === "bigint" || typeof sim?.blockNumber === "number") &&
    Number.isSafeInteger(Number(sim.blockNumber)) && Number(sim.blockNumber) > 0;
  const revm =
    sim && typeof sim === "object" && typeof sim.simReverted === "boolean" && typeof sim.gasUsed === "bigint" && sim.gasUsed > 0n &&
    simBlockOk &&
    typeof sim.gasPriceWei === "bigint" && typeof sim.grossProfitWei === "bigint"
      ? {
          chain: String(plan.chain || "ethereum").toLowerCase(),
          simEngine: sim.simEngine || "local_revm",
          simReverted: sim.simReverted,
          simulatedGasUsed: sim.gasUsed,
          gasSafetyCeiling: sim.gasSafetyCeiling ?? sim.gasUsed * 2n,
          gasPriceWei: sim.gasPriceWei,
          builderTipWei: sim.builderTipWei ?? 0n,
          flashFeeWei: sim.flashFeeWei ?? 0n,
          grossProfitWei: sim.grossProfitWei,
          safetyMarginWei: sim.safetyMarginWei ?? 0n,
          simStateBlock: Number(sim.blockNumber),
          headBlock: Number(sim.headBlock ?? sim.blockNumber),
          simTsMs: Number(sim.simTsMs ?? evalNowMs),
          nowMs: sim.simTsMs === undefined ? evalNowMs : gateNowMs,
        }
      : null;
  // A Pendle plan without its own spread evidence must not slip through the (optional) Pendle sub-gate.
  const missingEvidence = [];
  if (!oracle) missingEvidence.push("ORACLE_EVIDENCE_MISSING");
  if (isPendle && pendle === null) missingEvidence.push("PENDLE_EVIDENCE_MISSING");
  if (!revm) missingEvidence.push("NO_SIMULATION_EVIDENCE");
  return {
    evidenceSource: oracle || pendle || revm ? "PLAN_EVIDENCE" : "NONE",
    oracle,
    pendle,
    revm,
    missingEvidence,
  };
}

/**
 * KEEPERS-B-1: plan kinds that are one atomic flash / batch transaction ending flat and read no oracle (LST / ERC-4626
 * rebase-block arb, Pendle SY <-> PT + YT parity, matured-PT atomic redeem). Oracle-lag pre-stage and near-maturity
 * pull-to-par plans are not in this set and keep the full latency / spread / simulation gate.
 */
export function isAtomicSignerSimulatedPlan(plan) {
  const kind = plan?.kind;
  return kind === "LST_REBASE_ARB_PLAN" || kind === "PENDLE_PARITY_ARB_PLAN" ||
    (kind === "PENDLE_MATURITY_CONVERGENCE_PLAN" && plan?.convergenceMode === MATURITY_MODE_ATOMIC_REDEEM);
}

/**
 * KEEPERS-B-1: gate for an atomic plan bound to an owner V3 FLASH_STEPS / BATCH_STEPS route. The Pyth + Chainlink pair
 * says nothing about a rebase or Pendle parity edge, and the separate "revm" record is weaker than what the signer runs
 * on the exact calldata before every send (eth_call, eth_estimateGas, V3 profit probe, on-chain minProfit), so neither
 * is required. Kept, fail closed: the atomic route, the plan kind, a positive scanner net profit; the runner's HALT /
 * breaker checks, the scanners' own stale-telemetry refusals and the signer's call policy and caps all still apply.
 */
export function signerSimulatedGate(plan, { atomicRoute = false } = {}) {
  const reasons = [];
  if (!isAtomicSignerSimulatedPlan(plan)) reasons.push("NOT_AN_ATOMIC_PLAN_KIND");
  if (atomicRoute !== true) reasons.push("NO_ATOMIC_V3_ROUTE");
  if (typeof plan?.netProfitUsdMicro !== "bigint" || plan.netProfitUsdMicro <= 0n) reasons.push("NON_POSITIVE_NET_PROFIT");
  return { accepted: reasons.length === 0, evidenceSource: "SIGNER_SIMULATION", reasons };
}

/**
 * Wave 49 S2-A: Runner-wired `fleet_kernels/1` (`mc_erc4626_pendle_quote`) evaluator
 * with fail-closed Rust N-API auto-load and bit-exact BigInt twin fallback.
 */
export function evaluateOracleRebaseFleetKernel(input, { env = process.env } = {}) {
  assertDisarmed(env);
  const quote = quoteErc4626Pendle(input);
  return {
    ...quote,
    runnerWired: true,
    liveArmed: false,
    liveBroadcastCapable: BROADCAST_CAPABLE,
    broadcastsAttempted: 0,
  };
}

export {
  FLEET_KERNELS_CONTRACT,
  SUPPORTED_WS_REF_PROTOCOLS,
  createLiveRefPriceStreamAdapter,
  evaluatePendlePtYtImpliedYieldSpread,
  fleetKernelsContract,
  loadNativeFleetKernel,
  loadVerifiedPendleLiveState,
  mcErc4626PendleQuoteTwin,
  nativeFleetStatus,
  quoteErc4626Pendle,
  resetNativeFleetKernel,
  validateWsUrl,
  verifyOracleFreshnessAndConfidence,
  verifyOracleRebaseRevmPreGate,
};

/** Execute one cycle and atomically write `keeper_status.json` + rotated `events.jsonl`. */
export async function runCycle(ctx) {
  const {
    cfg,
    now,
    cycle,
    sample,
    breaker,
    rpcFor,
    fetchImpl,
    lastAlerts,
    rateHistory,
    say,
    accelerator = null,
    refStream = null,
    decimalsCache = null,
    triggerSource = "http_poll",
    live = null,
    soakMetrics = ORACLE_REBASE_SOAK_METRICS,
    oracleEvidence = null,
    simulationEvidence = null, // W69: ({ scans, evidence }) => Map(plan object -> { simulation } | { refusedReason })
    oracleLagCoalesced = null, // W69 (#808): ({ scans }) => { evidence, simulations } pinned to latest >=2-provider head
    headLivenessFor = null, // (scannerName) => head-liveness tracker; default: one per RPC client (rpc_safety)
  } = ctx;
  const nowMs = now();
  const soakStartNs = process.hrtime.bigint();
  const cycleMonoStartNs = accelerator ? readMonotonicNs() : null;
  const halt = checkHalt(cfg.stateDir);
  const brk = breaker.status();
  const statusFile = path.join(cfg.stateDir, "keeper_status.json");
  const eventsFile = path.join(cfg.stateDir, "events.jsonl");
  const base = {
    schema: SCHEMA_VERSION,
    ts: nowMs,
    cycle,
    // W69 status truth: the shared EVM mode fields (keepers_evm/evm_status_mode.mjs) name the effective mode.
    ...evmStatusModeFields(live, { disarmedBroadcastCapable: BROADCAST_CAPABLE }),
    armed: Boolean(live),
    dryRun: !live,
    broadcastCapable: live ? true : BROADCAST_CAPABLE,
    offlineSample: sample,
    triggerSource,
  };

  if (halt.halted || brk.tripped) {
    const reason = halt.halted ? `HALT: ${halt.reason}` : `BREAKER: ${brk.reasons.join(",")}`;
    soakMetrics.recordCycle({ latencyMs: elapsedMs(soakStartNs), opportunities: 0 });
    const doc = {
      ...base, halted: true, haltReason: reason, breaker: brk, scanners: {}, alerts: 0, ...(live ? live.statusFields() : {}),
      soakMetrics: soakMetrics.snapshot(),
    };
    atomicWriteFileSync(statusFile, safeJson(doc));
    appendEvent(eventsFile, { ts: nowMs, type: "HALTED", cycle, reason });
    say(`cycle ${cycle} HALTED (${reason}); no scanner ran`);
    return doc;
  }

  // Fresh post-connect Hermes publish times in hand are the ONLY head-liveness witnesses, for every scanner.
  const trustedTimes = sample ? [] : trustedTimesOf(refStream, { nowMs, maxAgeMs: cfg.oracleLag.maxRefAgeMs ?? 15_000n });
  const tracker = (name) => (typeof headLivenessFor === "function" ? headLivenessFor(name) : null);
  const [oracleLag, rebaseArb, pendleArb] = await Promise.all([
    scanOracleLag({
      cfg: cfg.oracleLag,
      rpc: sample ? null : rpcFor("oracle_lag", cfg.oracleLag),
      refStream: sample ? null : refStream,
      decimalsCache,
      fetchImpl,
      nowMs,
      sample,
      headLiveness: tracker("oracle_lag"),
    }),
    scanRebaseArb({
      cfg: cfg.rebaseArb,
      rpc: sample ? null : rpcFor("rebase_arb", cfg.rebaseArb),
      nowMs,
      sample,
      rateHistory,
      trustedTimes,
      headLiveness: tracker("rebase_arb"),
    }),
    scanPendleArb({
      cfg: cfg.pendleArb,
      rpc: sample ? null : rpcFor("pendle_arb", cfg.pendleArb),
      nowMs,
      sample,
      trustedTimes,
      headLiveness: tracker("pendle_arb"),
    }),
  ]);

  // W68: resolve supplied oracle evidence BEFORE the latency gate, so verified Chainlink-vs-Pyth evidence is attached
  // to its ORACLE_LAG_PRESTAGE_PLAN (att.plan) and qualifies it in latencyGateInputsForPlan.
  let evidenceSrc = null;
  let evidenceError = null;
  let planVerdicts = null;
  let oracleVerdicts = null; // W69 status: every oracle-lag plan's evidence verdict, before the latency gate decides
  let simFor = null;
  let simulationMs = null;
  if (oracleLagCoalesced) {
    const [simStartNs, origLagPlans] = [process.hrtime.bigint(), Array.isArray(oracleLag?.plans) ? [...oracleLag.plans] : []];
    try {
      const coal = await oracleLagCoalesced({ scans: [oracleLag, rebaseArb, pendleArb], nowMs });
      evidenceSrc = coal?.evidence && typeof coal.evidence === "object" ? coal.evidence : null;
      if (!evidenceSrc) evidenceError = "ORACLE_EVIDENCE_SOURCE_EMPTY";
      else {
        ({ planVerdicts, oracleResults: oracleVerdicts } = attachOracleEvidenceToScans({ scans: [oracleLag, rebaseArb, pendleArb], evidence: evidenceSrc }));
        if (coal.simulations instanceof Map) {
          simFor = new Map(origLagPlans.flatMap((orig, i) => (oracleLag.plans[i]?.oracleEvidence && coal.simulations.has(orig) ? [[oracleLag.plans[i], guardSimulationResult(coal.simulations.get(orig))]] : [])));
        }
      }
    } catch (e) { evidenceSrc = null; evidenceError = errText(e); }
    simulationMs = elapsedMs(simStartNs);
    if (evidenceError) appendEvent(eventsFile, { ts: nowMs, type: "ORACLE_EVIDENCE_ERROR", cycle, error: evidenceError });
  }
  if (!oracleLagCoalesced && oracleEvidence) {
    try {
      evidenceSrc = typeof oracleEvidence === "function" ? await oracleEvidence({ scans: [oracleLag, rebaseArb, pendleArb], nowMs }) : oracleEvidence;
      if (!evidenceSrc || typeof evidenceSrc !== "object") {
        evidenceSrc = null;
        evidenceError = "ORACLE_EVIDENCE_SOURCE_EMPTY"; // a configured source returning nothing vetoes everything
      } else {
        ({ planVerdicts, oracleResults: oracleVerdicts } = attachOracleEvidenceToScans({ scans: [oracleLag, rebaseArb, pendleArb], evidence: evidenceSrc }));
      }
    } catch (e) {
      evidenceSrc = null;
      evidenceError = errText(e);
    }
    if (evidenceError) appendEvent(eventsFile, { ts: nowMs, type: "ORACLE_EVIDENCE_ERROR", cycle, error: evidenceError });
  }

  // W69: simulate every oracle-lag plan that now carries verified evidence, at that evidence's own attested block
  // (read-only eth_call on >= 2 providers). A supplier fault leaves no record: the gate refuses NO_SIMULATION_EVIDENCE.
  if (!oracleLagCoalesced && simulationEvidence && evidenceSrc) {
    const simStartNs = process.hrtime.bigint();
    try {
      const got = await simulationEvidence({ scans: [oracleLag, rebaseArb, pendleArb], evidence: evidenceSrc });
      simFor = got instanceof Map ? new Map([...got].map(([p, r]) => [p, guardSimulationResult(r)])) : null;
    } catch (e) {
      appendEvent(eventsFile, { ts: nowMs, type: "SIMULATION_EVIDENCE_ERROR", cycle, error: errText(e) });
    }
    simulationMs = elapsedMs(simStartNs);
  }

  let alerts = 0;
  const evalNowMs = Math.max(1, Math.floor(nowMs));
  const gateNowMs = Math.max(evalNowMs, Math.floor(now())); // after the simulation: its age is judged on this clock
  const pendleStatePath = ctx.pendleStatePath ?? path.join(ORACLE_REPO_ROOT, DEFAULT_PENDLE_LIVE_STATE_REL_PATH);
  const livePendleState = sample ? null : loadVerifiedPendleLiveState(pendleStatePath, { nowMs: evalNowMs });
  const latencyEvaluations = [];
  // The latency-gate decision stays attached to the PLAN OBJECT it was made on: these are the candidates the evidence
  // gate sees. Nothing downstream looks a decision up by opportunity id.
  const latencyAccepted = [];
  const allCandidates = oracleRebaseCandidates([oracleLag, rebaseArb, pendleArb]);

  for (const scan of [oracleLag, rebaseArb, pendleArb]) {
    for (const plan of scan.plans) {
      const isPendle = scan.scanner === "pendle_arb";
      // KEEPERS-B-1: an atomic rebase / Pendle plan on an owner atomic V3 route is judged by the signer-simulation gate.
      const atomicRoute = typeof live?.isAtomicRoute === "function" && live.isAtomicRoute(plan.opportunityId) === true;
      if (atomicRoute && isAtomicSignerSimulatedPlan(plan)) {
        const g = signerSimulatedGate(plan, { atomicRoute });
        latencyEvaluations.push({
          scanner: scan.scanner,
          opportunityId: plan.opportunityId ?? null,
          accepted: g.accepted,
          oraclePassed: null,
          pendleSpreadPassed: null,
          revmGateVerified: null,
          evidenceSource: g.evidenceSource,
          reasons: g.reasons,
        });
      } else {
        // Wave 58: live scans never receive the $3,200 Pyth / $3,200.5 Chainlink / fixed Pendle APY / fabricated sim
        // fixtures; only `--sample` mode uses them (labelled SAMPLE_FIXTURE). Live gate inputs come from the plan's
        // own evidence, and missing evidence fails the gate closed.
        const rawSim = simFor?.get(plan);
        const simRes = rawSim !== undefined ? guardSimulationResult(rawSim) : null;
        const simBlock = typeof simRes?.simulation?.blockNumber === "bigint" && simRes.simulation.blockNumber > 0n ? simRes.simulation.blockNumber : null;
        if (simBlock !== null && !Object.isFrozen(plan) && (typeof plan.minBlockNumber !== "bigint" || simBlock > plan.minBlockNumber)) {
          plan.minBlockNumber = simBlock;
        }
        const gateInputs = latencyGateInputsForPlan(plan, { sample, evalNowMs, cycle, isPendle, livePendleState, simulation: simFor ? (simRes?.simulation ?? null) : undefined, gateNowMs });
        const { missingEvidence = [], evidenceSource, ...gateArgs } = gateInputs;
        const gated = evaluateOracleRebaseWithLatencyGate({ ...gateArgs, env: { ORACLE_REBASE_LIVE_ARMED: "0" } });
        latencyEvaluations.push({
          scanner: scan.scanner,
          opportunityId: plan.opportunityId ?? null,
          accepted: gated.accepted && missingEvidence.length === 0,
          oraclePassed: gated.oraclePassed,
          pendleSpreadPassed: gated.pendleSpreadPassed,
          revmGateVerified: gated.revmGateVerified,
          evidenceSource,
          reasons: [...new Set([...missingEvidence, ...(simRes?.refusedReason ? [simRes.refusedReason] : []), ...gated.reasons])],
        });
      }

      if (latencyEvaluations.at(-1).accepted) latencyAccepted.push(allCandidates.find((c) => c.plan === plan));

      const key = alertKey(plan);
      const last = lastAlerts.get(key);
      if (last !== undefined && cycle - last < REALERT_EVERY_CYCLES) continue;
      lastAlerts.set(key, cycle);
      alerts++;
      appendEvent(eventsFile, { ts: nowMs, type: "ALERT", cycle, scanner: scan.scanner, plan });
      say(`ALERT ${plan.kind} ${scan.scanner} ${plan.opportunityId} net_usd_micro=${plan.netProfitUsdMicro} ${live ? "armed session open (live outcome in liveExecution)" : "dry-run only"}`);
    }
  }

  // W62 B16 (B6): live on-chain oracle reads only (never the --sample fixtures) go to the O3 evidence log.
  const o3OnchainLog = !sample && Array.isArray(oracleLag.o3Rows) && oracleLag.o3Rows.length > 0
    ? appendO3OnchainAgeRows(path.join(cfg.stateDir, O3_ONCHAIN_AGE_FILE), oracleLag.o3Rows)
    : null;
  const scanners = {};
  for (const scan of [oracleLag, rebaseArb, pendleArb]) {
    scanners[scan.scanner] = {
      status: scan.status,
      error: scan.error ?? null,
      evaluated: scan.results.length,
      plans: scan.plans.length,
      summary: scan.summary,
    };
    if (scan.status === "ERROR") {
      appendEvent(eventsFile, {
        ts: nowMs,
        type: "SCANNER_ERROR",
        cycle,
        scanner: scan.scanner,
        error: scan.error,
        detail: scan.summary?.detail,
      });
    }
  }

  // W68: Chainlink-vs-Pyth oracle-lag evidence + L2 execution-gas accounting (only when evidence inputs are supplied;
  // absent, the cycle is unchanged). Any failed verification removes the opportunity before the signer.
  let evidenceGate = null;
  const gateRefused = (error) => ({ schema: ORACLE_EVIDENCE_WIRING_SCHEMA, error, accepted: [], acceptedIds: new Set(), profitCapsWei: new Map(), evaluations: [] });
  // An armed session ALWAYS runs this gate. With no evidence source (the CLI wires none) it runs on empty evidence, so a
  // plan on an unverified or unknown chain is vetoed (PLAN_CHAIN_UNVERIFIED / PLAN_CHAIN_UNKNOWN) before the signer. The
  // rollup L1 data fee is NOT charged here: the signer reads it for the exact transaction and charges it once (W70).
  if (oracleLagCoalesced || oracleEvidence || live) {
    if (evidenceError) {
      evidenceGate = gateRefused(evidenceError);
    } else {
      try {
        evidenceGate = applyOracleRebaseEvidenceGates({ candidates: latencyAccepted, scans: [oracleLag, rebaseArb, pendleArb], evidence: evidenceSrc ?? {}, planVerdicts });
      } catch (e) {
        evidenceGate = gateRefused(errText(e));
        appendEvent(eventsFile, { ts: nowMs, type: "ORACLE_EVIDENCE_ERROR", cycle, error: errText(e) });
      }
    }
  }

  let liveExecution = null;
  if (live) {
    try {
      // Only the evidence gate's own accepted entries ({ scanner, chainId, plan, profitCap }) reach the signer session:
      // each carries the plan object it was decided on, its verified chain and its profit cap.
      liveExecution = await live.execute({ accepted: evidenceGate ? evidenceGate.accepted : [] });
    } catch (e) {
      liveExecution = { error: errText(e), planned: 0, broadcast: 0, results: [] };
      appendEvent(eventsFile, { ts: nowMs, type: "LIVE_EXECUTION_ERROR", cycle, error: errText(e) });
    }
  }

  const nextgenPendlePythGate = {
    schema: NEXTGEN_PENDLE_PYTH_SCHEMA,
    runnerWired: true,
    // W69 status truth: the effective mode and this cycle's real broadcast count (the gate itself never sends)
    liveArmed: Boolean(live),
    liveBroadcastCapable: live ? true : BROADCAST_CAPABLE,
    broadcastsAttempted: Number.isSafeInteger(liveExecution?.broadcast) ? liveExecution.broadcast : 0,
    liveStateAvailable: livePendleState?.available === true,
    liveStateVerified: livePendleState?.verified === true,
    evaluatedCount: latencyEvaluations.length,
    acceptedCount: latencyEvaluations.filter((e) => e.accepted).length,
    rejectedCount: latencyEvaluations.filter((e) => !e.accepted).length,
    evaluations: latencyEvaluations,
  };

  let acceleratorTelemetry = null;
  if (accelerator && typeof accelerator.recordCycleLatency === "function" && cycleMonoStartNs !== null) {
    const cycleMonoEndNs = readMonotonicNs();
    const cycleLatency = accelerator.recordCycleLatency({
      latestLocalEventNs: cycleMonoStartNs,
      calcStartNs: cycleMonoStartNs,
      calcEndNs: cycleMonoEndNs,
      decisionNs: cycleMonoEndNs,
      snapshotInsertedNs: cycleMonoStartNs,
    });
    acceleratorTelemetry = {
      cycleLatency,
      stats: typeof accelerator.stats === "function" ? accelerator.stats() : null,
    };
  }

  const scans = [oracleLag, rebaseArb, pendleArb];
  soakMetrics.recordCycle({
    latencyMs: elapsedMs(soakStartNs),
    opportunities: scans.reduce((n, sc) => n + (Array.isArray(sc.plans) ? sc.plans.length : 0), 0),
    profit: scans.flatMap((sc) => (Array.isArray(sc.plans) ? sc.plans : []).map((pl) => ({
      usdMicro: typeof pl.netProfitUsdMicro === "bigint" ? pl.netProfitUsdMicro : undefined,
    }))),
    rpcOk: sample ? null : scans.some((sc) => sc.status === "ERROR") ? false : scans.some((sc) => sc.status === "OK") ? true : null,
    errors: scans.filter((sc) => sc.status === "ERROR").map((sc) => `${sc.scanner}_${sc.error ?? "SCAN_FAILED"}`),
  });
  const doc = {
    ...base,
    halted: false,
    haltReason: null,
    breaker: brk,
    scanners,
    nextgenPendlePythGate,
    ...(evidenceGate ? { oracleEvidenceGate: summarizeOracleEvidenceGate(evidenceGate) } : {}),
    ...(oracleVerdicts ? { oracleEvidenceVerdicts: Object.fromEntries(oracleVerdicts) } : {}),
    ...(simFor ? { simulationEvidence: { latencyMs: simulationMs, byOpportunity: Object.fromEntries([...simFor].map(([p, r]) => [p.opportunityId, simulationStatusView(r)])) } } : {}),
    nativeFleetKernel: nativeFleetStatus(),
    alerts,
    ...(o3OnchainLog ? { o3OnchainLog } : {}),
    ...(refStream && typeof refStream.stats === "function" ? { refStream: refStream.stats() } : {}),
    ...(acceleratorTelemetry ? { accelerator: acceleratorTelemetry } : {}),
    ...(live ? { liveExecution, ...live.statusFields() } : {}),
    soakMetrics: soakMetrics.snapshot(),
  };
  atomicWriteFileSync(statusFile, safeJson(doc));
  say(`cycle ${cycle} ${Object.entries(scanners).map(([k, v]) => `${k}=${v.status}`).join(" ")} alerts=${alerts}${live ? ` live_broadcast=${liveExecution?.broadcast ?? 0}` : ""}`);
  return doc;
}

// ---------------------------------------------------------------------------------------------------------------
// W68: PR #709 oracle_lag_evidence wiring (evidence gate, KEEPERS-B-7 route lint, KEEPERS-B-11 L1 data fee)
// ---------------------------------------------------------------------------------------------------------------

export const ORACLE_EVIDENCE_WIRING_SCHEMA = "apex.oracle_rebase_bot.evidence_gate_wiring.v1";
/** Chain names the scanners emit (one table, rpc_safety.CHAIN_IDS_BY_NAME); any other name is UNKNOWN and fails closed. */
export const ORACLE_REBASE_CHAIN_IDS_BY_NAME = CHAIN_IDS_BY_NAME;

function ownEvidenceEntry(table, key) {
  if (!table || typeof table !== "object" || typeof key !== "string") return undefined;
  if (table instanceof Map) return table.get(key);
  return Object.hasOwn(table, key) ? table[key] : undefined;
}

const strictChainId = (v) => (typeof v === "number" && Number.isSafeInteger(v) && v > 0 ? v : null);
const lcId = (plan) => (typeof plan?.opportunityId === "string" ? plan.opportunityId.toLowerCase() : null);

/**
 * One gate candidate per PLAN OBJECT: { scanner, chainId, plan }. `chainId` is the chain the scan's RPC was VERIFIED to
 * be (`scan.chainId`, set by the scanner from the RPC's own eth_chainId answer): never a label on a row, a plan or a
 * route. A scan without one yields chainId null and its plans are vetoed PLAN_CHAIN_UNVERIFIED. The built-in
 * --offline-sample fixtures have no RPC; each fixture plan carries its own declared chainId (main() refuses to arm with
 * --offline-sample, so those never reach a real signer).
 */
export function oracleRebaseCandidates(scans) {
  const out = [];
  for (const scan of Array.isArray(scans) ? scans : []) {
    const fixture = scan?.summary?.mode === "offline_sample";
    for (const plan of Array.isArray(scan?.plans) ? scan.plans : []) {
      if (!plan || typeof plan !== "object") continue;
      out.push({ scanner: scan.scanner ?? null, chainId: strictChainId(scan.chainId) ?? (fixture ? strictChainId(plan.chainId) : null), plan });
    }
  }
  return out;
}

/** Lower-cased opportunity ids carried by more than one plan this cycle (routes are keyed by lower-cased id). */
export function duplicateOpportunityIds(candidates) {
  const seen = new Set();
  const dup = new Set();
  for (const c of candidates) {
    const k = lcId(c?.plan);
    if (k === null) continue;
    if (seen.has(k)) dup.add(k);
    seen.add(k);
  }
  return dup;
}

/** Why a candidate's chain cannot be used (null when its plan agrees with the verified scan chain). */
export function candidateChainVeto({ chainId, plan }) {
  if (strictChainId(chainId) === null) return "PLAN_CHAIN_UNVERIFIED";
  if (plan.chainId !== undefined && plan.chainId !== null && plan.chainId !== chainId) {
    return strictChainId(plan.chainId) === null ? "PLAN_CHAIN_INVALID" : "PLAN_CHAIN_MISMATCH";
  }
  if (plan.chain === undefined || plan.chain === null) return null;
  const name = typeof plan.chain === "string" ? plan.chain.trim().toLowerCase() : "";
  if (name === chainNameForId(chainId)) return null;
  if (!Object.hasOwn(CHAIN_IDS_BY_NAME, name)) return "PLAN_CHAIN_UNKNOWN";
  return CHAIN_IDS_BY_NAME[name] === chainId ? null : "PLAN_CHAIN_MISMATCH";
}

/**
 * Verify every ORACLE_LAG_PRESTAGE_PLAN that carries `oracle` evidence inputs and, when it qualifies, replace it in
 * its scan with `att.plan` (verified `oracleEvidence` attached) so the latency gate sees the evidence. Ages are
 * computed against BLOCK time only: the oracle-lag scan's own head time (`scan.summary.blockTimestampS`), else the
 * block time the evidence source states (`oracle.nowS`, BigInt seconds). The PC clock is never used; an `oracle.nowMs`
 * is ignored and evidence with no block time is refused (EVIDENCE_BLOCK_TIME_MISSING).
 * Returns `planVerdicts` (Map keyed by PLAN OBJECT, read by the evidence gate) and `oracleResults` (the same verdicts
 * by opportunity id, for status output only). Mutates only the per-cycle `scan.plans` arrays.
 */
export function attachOracleEvidenceToScans({ scans = [], evidence = {} } = {}) {
  const byOpportunity = evidence?.byOpportunity ?? {};
  const oracleResults = new Map();
  const planVerdicts = new Map();
  for (const scan of Array.isArray(scans) ? scans : []) {
    if (!Array.isArray(scan?.plans)) continue;
    const scanBlock = typeof scan.summary?.blockNumber === "bigint" && scan.summary.blockNumber > 0n ? scan.summary.blockNumber : null;
    const scanBlockS = typeof scan.summary?.blockTimestampS === "bigint" && scan.summary.blockTimestampS > 0n ? scan.summary.blockTimestampS : null;
    scan.plans = scan.plans.map((plan) => {
      if (plan?.kind !== "ORACLE_LAG_PRESTAGE_PLAN" || typeof plan.opportunityId !== "string") return plan;
      const settle = (out, verdict) => {
        oracleResults.set(plan.opportunityId, verdict);
        planVerdicts.set(plan, verdict);
        planVerdicts.set(out, verdict);
        return out;
      };
      const entry = ownEvidenceEntry(byOpportunity, plan.opportunityId);
      // W69: a live source that refused this feed says why (oracle_lag_live_inputs.mjs); enforce strict XOR guard
      if (entry === undefined) return settle(plan, { qualified: false, reason: "ORACLE_EVIDENCE_MISSING" });
      const guarded = guardExclusiveResult(entry, "oracle", "ORACLE_EVIDENCE_RESULT_INVALID");
      if (guarded.refusedReason) return settle(plan, { qualified: false, reason: guarded.refusedReason });
      const prov = guarded.provenance?.chainlink;
      const provBlock = typeof prov?.blockNumber === "bigint" && prov.blockNumber > 0n ? prov.blockNumber : null;
      const attestedBlock = provBlock !== null && (scanBlock === null || provBlock >= scanBlock) ? provBlock : scanBlock;
      const coalescedS = provBlock !== null && scanBlock !== null && provBlock > scanBlock &&
        Array.isArray(prov?.providers) && prov.providers.length >= 2 &&
        typeof prov?.blockTimestampS === "bigint" && (scanBlockS === null || prov.blockTimestampS >= scanBlockS)
        ? prov.blockTimestampS
        : null;
      const nowS = coalescedS ?? scanBlockS ?? (typeof guarded.oracle.nowS === "bigint" && guarded.oracle.nowS > 0n ? guarded.oracle.nowS : null);
      if (nowS === null) return settle(plan, { qualified: false, reason: "EVIDENCE_BLOCK_TIME_MISSING" });
      try {
        const { nowMs: _pcClockNeverUsed, ...inputs } = guarded.oracle;
        const built = buildOracleLagEvidence({ ...inputs, nowS });
        const att = attachVerifiedOracleLagEvidence(plan, built);
        const nextPlan = att.qualified && attestedBlock !== null ? { ...att.plan, minBlockNumber: attestedBlock } : (att.qualified ? att.plan : plan);
        const summary = { divergenceBps: built.divergenceBps, chainlinkAgeS: built.chainlinkAgeS, pythAgeS: built.pythAgeS, reasons: built.reasons };
        return settle(nextPlan, { qualified: att.qualified, reason: att.qualified ? null : att.reason || "ORACLE_EVIDENCE_UNVERIFIED", summary });
      } catch (err) {
        return settle(plan, { qualified: false, reason: String(err?.code || "ORACLE_EVIDENCE_ERROR"), detail: errText(err).slice(0, 160) });
      }
    });
  }
  return { scans, oracleResults, planVerdicts };
}

const ITEMIZED_NON_GAS_FIELDS = ["flashFeeUsdMicro", "dexCostUsdMicro", "swapFeeUsdMicro", "vaultFeeUsdMicro", "slippageCostUsdMicro"];

/**
 * P1-4: scanner plans (oracle_lag_watcher, rebase_arb_scanner, pendle_arb_scanner) carry an aggregate
 * `totalCostUsdMicro` / `netProfitUsdMicro`, not the itemized fields applyL2DataFeeToOracleRebasePlan subtracts.
 * Without itemized costs the whole scanner cost is charged as non-gas (it double counts the scanner's own gas
 * estimate: conservative); with neither, gross is capped at the scanner net. Nothing at all -> null (veto).
 */
export function conservativeL2AccountingPlan(plan) {
  if (ITEMIZED_NON_GAS_FIELDS.some((k) => typeof plan?.[k] === "bigint")) return plan;
  if (typeof plan?.grossProfitUsdMicro === "bigint" && typeof plan.totalCostUsdMicro === "bigint" && plan.totalCostUsdMicro >= 0n) {
    return { ...plan, dexCostUsdMicro: plan.totalCostUsdMicro };
  }
  if (typeof plan?.netProfitUsdMicro === "bigint") {
    const net = plan.netProfitUsdMicro > 0n ? plan.netProfitUsdMicro : 0n;
    const gross = typeof plan.grossProfitUsdMicro === "bigint" && plan.grossProfitUsdMicro < net ? plan.grossProfitUsdMicro : net;
    return { ...plan, grossProfitUsdMicro: gross };
  }
  return null;
}

/**
 * Gate every candidate ({ scanner, chainId, plan }: the plan objects the latency gate accepted, see
 * oracleRebaseCandidates) on supplied evidence. Every decision is made on, and returned with, the PLAN OBJECT: the
 * result's `accepted` is [{ scanner, chainId, plan, profitCap }] and is the only thing the signer path reads.
 *   - duplicate: an opportunity id carried by more than one plan this cycle (`scans`, any scanner, any case) vetoes
 *     every plan carrying it (DUPLICATE_OPPORTUNITY_ID): evidence and routes are per opportunity id, so a second
 *     plan under the same id is ambiguous and fails closed.
 *   - chain: the candidate's verified scan chain decides. No verified chain (PLAN_CHAIN_UNVERIFIED), or a plan chainId
 *     / chain name that disagrees with it (PLAN_CHAIN_INVALID / PLAN_CHAIN_UNKNOWN / PLAN_CHAIN_MISMATCH), vetoes. An
 *     `l2.chainId` that is not a strict positive integer (L2_CHAIN_INVALID) or differs (L2_CHAIN_MISMATCH) vetoes.
 *   - `oracle`: every ORACLE_LAG_PRESTAGE_PLAN must have verified Chainlink-vs-Pyth evidence (`planVerdicts` from
 *     attachOracleEvidenceToScans, keyed by plan object) or it is vetoed.
 *   - `l2`: applyL2DataFeeToOracleRebasePlan over conservative costs and L2 execution gas only. The rollup L1 data fee
 *     is never charged here (an `l2.l1DataFeeWei` is ignored) and a rollup plan without `l2` is not vetoed for it: the
 *     signer reads the fee for the exact transaction it signs and charges it in every money check (keepers_evm/
 *     evm_live_signer.mjs l1FeeModelOf / readOpStackFee; a chain off its table is refused NO_L1_FEE_SOURCE). W70.
 * `acceptedIds` / `profitCapsWei` in the result are status views of `accepted`; nothing on the signer path reads them.
 */
export function applyOracleRebaseEvidenceGates({ candidates = [], scans = [], evidence = {}, planVerdicts = null } = {}) {
  const byOpportunity = evidence?.byOpportunity ?? {};
  const list = (Array.isArray(candidates) ? candidates : []).filter((c) => c && typeof c === "object" && c.plan && typeof c.plan === "object");
  const counted = new Set(); // every plan object of the cycle once: the scans' plans plus any candidate not among them
  const duplicates = duplicateOpportunityIds([...oracleRebaseCandidates(scans), ...list].filter((c) => !counted.has(c.plan) && counted.add(c.plan)));
  const verdicts = planVerdicts ?? attachOracleEvidenceToScans({ scans: [{ plans: list.map((c) => c.plan) }], evidence }).planVerdicts;
  const accepted = [];
  const evaluations = [];
  for (const cand of list) {
    const { plan } = cand;
    const id = typeof plan.opportunityId === "string" ? plan.opportunityId : null;
    if (!id) continue;
    const entry = ownEvidenceEntry(byOpportunity, id) ?? null;
    const ev = { scanner: cand.scanner ?? null, opportunityId: id, planKind: plan.kind ?? null };
    const veto = (reason, extra = {}) => evaluations.push({ ...ev, ...extra, status: "VETOED", reason });

    if (duplicates.has(id.toLowerCase())) {
      veto("DUPLICATE_OPPORTUNITY_ID");
      continue;
    }
    const chainVeto = candidateChainVeto(cand);
    if (chainVeto) {
      veto(chainVeto, { chainId: strictChainId(cand.chainId), chain: typeof plan.chain === "string" ? plan.chain.slice(0, 32) : null });
      continue;
    }
    const chainId = cand.chainId;

    let oracleSummary = null;
    if (plan.kind === "ORACLE_LAG_PRESTAGE_PLAN") {
      const r = verdicts.get(plan) ?? { qualified: false, reason: "ORACLE_EVIDENCE_MISSING" };
      oracleSummary = r.summary ?? null;
      if (!r.qualified) {
        veto(r.reason, { chainId, ...(oracleSummary ? { oracle: oracleSummary } : {}), ...(r.detail ? { detail: r.detail } : {}) });
        continue;
      }
    }

    let l2Summary = null;
    let profitCap = null;
    if (entry?.l2 !== undefined && entry?.l2 !== null) {
      if (typeof entry.l2 !== "object") {
        veto("L2_ACCOUNTING_INVALID", { chainId });
        continue;
      }
      if (entry.l2.chainId !== undefined) {
        const declared = strictChainId(entry.l2.chainId);
        if (declared === null) {
          veto("L2_CHAIN_INVALID", { chainId });
          continue;
        }
        if (declared !== chainId) {
          veto("L2_CHAIN_MISMATCH", { chainId });
          continue;
        }
      }
      const costed = conservativeL2AccountingPlan(plan);
      if (!costed) {
        veto("L2_COSTS_UNKNOWN", { chainId });
        continue;
      }
      let acct;
      try {
        acct = applyL2DataFeeToOracleRebasePlan(costed, { ...entry.l2, chainId, l1DataFeeWei: 0n, requireL1FeeOnL2: false });
      } catch (err) {
        veto(String(err?.code || "L2_ACCOUNTING_ERROR"), { chainId, detail: errText(err).slice(0, 160) });
        continue;
      }
      l2Summary = {
        chainId: acct.chainId, isL2Rollup: acct.isL2Rollup, l1DataFeeChargedBy: "SIGNER",
        totalGasCostWei: acct.totalGasCostWei, netProfitUsdMicro: acct.netProfitUsdMicro,
      };
      if (!acct.accepted) {
        veto(acct.reason, { chainId, l2: l2Summary });
        continue;
      }
      const capWei = ((acct.grossProfitUsdMicro - acct.nonGasCostsUsdMicro) * 10n ** 18n) / entry.l2.nativeUsdMicro;
      if (capWei <= 0n) {
        veto("PROFIT_CAP_NOT_POSITIVE", { chainId, l2: l2Summary });
        continue;
      }
      profitCap = { capWei, chainId };
    }
    accepted.push({ scanner: cand.scanner ?? null, chainId, plan, profitCap });
    evaluations.push({ ...ev, chainId, status: "PASSED", ...(oracleSummary ? { oracle: oracleSummary } : {}), ...(l2Summary ? { l2: l2Summary } : {}) });
  }
  return {
    schema: ORACLE_EVIDENCE_WIRING_SCHEMA, evidenceSchema: ORACLE_EVIDENCE_SCHEMA, accepted, evaluations,
    acceptedIds: new Set(accepted.map((e) => e.plan.opportunityId)),
    profitCapsWei: new Map(accepted.filter((e) => e.profitCap).map((e) => [e.plan.opportunityId, e.profitCap])),
  };
}

/** Status view of one simulation verdict: the record as supplied, its two addresses masked like every other status address. */
const simulationStatusView = (r) => {
  const g = guardSimulationResult(r);
  return g.simulation ? { simulation: { ...g.simulation, from: maskAddress(g.simulation.from), to: maskAddress(g.simulation.to) } } : g;
};

/** Status view of an evidence-gate pass (Sets/Maps flattened). */
export function summarizeOracleEvidenceGate(g) {
  if (!g) return null;
  const evaluations = Array.isArray(g.evaluations) ? g.evaluations : [];
  return {
    schema: g.schema,
    ...(g.evidenceSchema ? { evidenceSchema: g.evidenceSchema } : {}),
    ...(g.error ? { error: g.error } : {}),
    acceptedIds: [...(g.acceptedIds ?? [])],
    passedCount: evaluations.filter((e) => e.status === "PASSED").length,
    vetoedCount: evaluations.filter((e) => e.status === "VETOED").length,
    evaluations,
  };
}

/**
 * ORACLE_REBASE_V3_ALLOWED_TARGETS: optional comma-separated target allowlist for the route lint. Every entry must be
 * a non-zero address with a valid EIP-55 checksum when mixed-case (isValidAddress, allowZero false).
 */
export function parseRouteLintTargets(raw) {
  const parts = String(raw ?? "").split(",").map((x) => x.trim()).filter(Boolean);
  if (parts.length === 0) return null;
  for (const a of parts) {
    if (!isValidAddress(a, { allowZero: false })) {
      throw new LiveSignerError("ROUTE_INVALID", "ORACLE_REBASE_V3_ALLOWED_TARGETS must list non-zero, checksum-valid 0x addresses");
    }
  }
  return new Set(parts.map((a) => a.toLowerCase()));
}

/**
 * KEEPERS-B-7 mandatory lint of every accepted entry's V3 route (approved targets / selectors, positive minProfit,
 * executor-only recipients, flat settlement, bound borrow). Input and output are the evidence gate's entries
 * ({ scanner, chainId, plan, profitCap }): an entry leaves this function only as the same object. The route must be on
 * the entry's VERIFIED chain (ROUTE_CHAIN_MISMATCH otherwise) and the executor is the armed one for that chain (never
 * route.executor). An entry with no route passes through (buildOracleRebaseLivePlans reports NO_EXECUTION_ROUTE).
 */
export function lintAcceptedOracleRebaseRoutes({ accepted = [], routes = new Map(), executorByChain = new Map(), allowedTargets = null } = {}) {
  const out = [];
  const skipped = [];
  const lints = [];
  for (const entry of Array.isArray(accepted) ? accepted : []) {
    const id = entry?.plan?.opportunityId;
    if (typeof id !== "string" || !id) continue;
    const sid = `${entry.scanner}:${id}`;
    if (strictChainId(entry.chainId) === null) {
      skipped.push({ id: sid, reason: "ROUTE_LINT_REFUSED: PLAN_CHAIN_UNVERIFIED" });
      continue;
    }
    const route = routes.get(id.toLowerCase());
    if (!route) {
      out.push(entry);
      continue;
    }
    if (routeChainIdOf(route) !== entry.chainId) {
      skipped.push({ id: sid, reason: `ROUTE_LINT_REFUSED: ROUTE_CHAIN_MISMATCH (route ${String(route.chainId).slice(0, 12)} != verified scan chain ${entry.chainId})` });
      continue;
    }
    const executor = executorByChain.get(entry.chainId) ?? null;
    if (!executor) {
      skipped.push({ id: sid, reason: "ROUTE_LINT_REFUSED: NO_EXECUTOR_FOR_CHAIN" });
      continue;
    }
    const lint = lintOracleRebaseV3Route(route, { executor, ...(allowedTargets ? { allowedTargets } : {}) });
    lints.push({ opportunityId: id, ok: lint.ok, reasons: lint.reasons });
    if (lint.ok) out.push(entry);
    else skipped.push({ id: sid, reason: `ROUTE_LINT_REFUSED: ${lint.reasons.join(",").slice(0, 160)}` });
  }
  return { accepted: out, skipped, lints };
}

/**
 * Cap each built plan's judged profit at its OWN figure (`bp.profitCap`, carried from the evidence gate entry the plan
 * was built from; never raised). Gross of the rollup L1 data fee on purpose (W70): the signer subtracts the fee it
 * reads for the exact transaction from this figure and from the live V3 probe, so subtracting it here too charged it
 * twice and refused plans that were profitable after one charge.
 */
export function applyOracleRebaseProfitCaps(builtPlans) {
  return (Array.isArray(builtPlans) ? builtPlans : []).map((bp) => {
    const cap = bp?.profitCap?.capWei;
    if (typeof cap !== "bigint") return bp;
    const prior = typeof bp.expectedProfitWei === "bigint" ? bp.expectedProfitWei : null;
    return { ...bp, expectedProfitWei: prior !== null && prior < cap ? prior : cap };
  });
}

// ---------------------------------------------------------------------------------------------------------------
// Wave 27 PR 12: Oracle-Lag / ERC-4626 Rebase / Pendle Accelerator & O3 Monotonic Latency Separator
// ---------------------------------------------------------------------------------------------------------------

const ORACLE_REBASE_SCANNERS = Object.freeze(new Set(["oracle_lag", "rebase_arb", "pendle_arb"]));

/**
 * Creates a strictly disarmed (`ORACLE_REBASE_LIVE_ARMED=0`) accelerator wiring
 * `deploy/multichain_route_cache_engine.mjs` directly into `oracle_rebase_bot`:
 *   - `ExactHopQuoteCache` (50k content-versioned LRU, 43-char base64url digest) + `DeterministicFailureCache`
 *   - `RouteDependencyIndex` selective invalidation across Pyth/Chainlink feeds, ERC-4626/LST vaults,
 *     and Pendle SY/PT/YT markets (unchanged refreshes preserve 100% of cache hits)
 *   - Monotonic `process.hrtime.bigint()` latest-event latency separation strictly isolating uncalibrated
 *     provider wall-clock timestamps (Pyth publishTime / CEX server time / RPC headers) from O3 oracle-lag
 *     decision measurements
 *   - `stripSensitiveWorkerEnv` credential & RPC URL isolation for worker threads
 */
export function createOracleRebaseAccelerator({
  env = process.env,
  quoteCache = null,
  failureCache = null,
  depIndex = null,
  maxQuoteEntries = EXACT_HOP_QUOTE_CACHE_MAX_ENTRIES,
  maxFailureEntries = DETERMINISTIC_FAILURE_CACHE_MAX_ENTRIES,
  maxLatencySamples = 2_048,
  clockNs = readMonotonicNs,
} = {}) {
  assertDisarmed(env);
  if (typeof clockNs !== "function") {
    throw new SafetyError("INVALID_CLOCK", "clockNs must be a function returning BigInt nanoseconds");
  }
  reqInt("maxLatencySamples", maxLatencySamples, { min: 1 });

  const activeQuoteCache =
    quoteCache instanceof ExactHopQuoteCache ? quoteCache : new ExactHopQuoteCache({ maxEntries: maxQuoteEntries });
  const activeFailureCache =
    failureCache instanceof DeterministicFailureCache
      ? failureCache
      : new DeterministicFailureCache({ maxEntries: maxFailureEntries });
  const activeDepIndex = depIndex instanceof RouteDependencyIndex ? depIndex : new RouteDependencyIndex();

  const depSnapshots = new Map(); // depId -> { depId, contentHash, dep, kind, blockNumber, lastRefreshedBlock, insertedMonoNs, providerPublishWallMs }
  const strategyMeta = new Map(); // strategyId -> { strategyId, scanner, deps: Set<string> }
  const latencyLog = [];
  let currentBlockNumber = null;
  let latestLocalEventNs = null;
  let maxDecisionLatencyNs = 0n;
  let uncalibratedWallSamplesQuarantined = 0;

  function readClockStrict() {
    const t = clockNs();
    if (typeof t !== "bigint" || t < 0n) {
      throw new SafetyError("INVALID_CLOCK", "clockNs() must return a non-negative BigInt");
    }
    return t;
  }

  function assertScanner(scanner) {
    const s = String(scanner || "").toLowerCase();
    if (!ORACLE_REBASE_SCANNERS.has(s)) {
      throw new SafetyError(
        "INVALID_SCANNER",
        `unsupported scanner "${redactUrl(s).slice(0, 32)}" (expected oracle_lag, rebase_arb, or pendle_arb)`,
      );
    }
    return s;
  }

  function recordLatency(breakdown) {
    latencyLog.push(breakdown);
    if (latencyLog.length > maxLatencySamples) {
      latencyLog.splice(0, latencyLog.length - maxLatencySamples);
    }
    if (breakdown?.ok === true) {
      if (breakdown.decisionLatencyNs > maxDecisionLatencyNs) {
        maxDecisionLatencyNs = breakdown.decisionLatencyNs;
      }
      if (breakdown.uncalibratedProviderDelivery !== null) {
        uncalibratedWallSamplesQuarantined += 1;
      }
    }
    return breakdown;
  }

  function resolveSnapshotDeps(dependencies, depIds, fallbackId) {
    if (Array.isArray(dependencies) && dependencies.length > 0) return dependencies;
    const ids = Array.isArray(depIds) && depIds.length > 0 ? depIds : [fallbackId];
    const resolved = [];
    for (const id of ids) {
      const snap = depSnapshots.get(id);
      if (!snap) {
        throw new SafetyError("DEPENDENCY_SNAPSHOT_MISSING", `no snapshot registered for dependency ${redactUrl(String(id)).slice(0, 64)}`);
      }
      resolved.push(snap.dep);
    }
    return resolved;
  }

  function latestSnapshotStampFor(deps, fallbackNs) {
    let newest = null;
    for (const d of deps) {
      const id = d?.address ?? d?.objectId ?? d?.poolId ?? d?.id;
      const snap = id ? depSnapshots.get(id) : null;
      if (snap && (newest === null || snap.insertedMonoNs > newest)) {
        newest = snap.insertedMonoNs;
      }
    }
    return newest ?? fallbackNs;
  }

  function registerStrategy(strategyId, dependencies, { scanner = "oracle_lag" } = {}) {
    const s = assertScanner(scanner);
    activeDepIndex.register(strategyId, dependencies);
    const deps = activeDepIndex.dependenciesOf(strategyId);
    strategyMeta.set(strategyId, { strategyId, scanner: s, deps });
    return deps;
  }

  function unregisterStrategy(strategyId) {
    activeDepIndex.unregister(strategyId);
    activeFailureCache.forget(strategyId);
    return strategyMeta.delete(strategyId);
  }

  function ingestFeedOrStateUpdate({
    blockNumber = null,
    updates = [],
    providerCreatedAtWallMs = null,
    localReceiptWallMs = null,
  } = {}) {
    const eventMonoNs = readClockStrict();
    const contentChangedDeps = [];
    let unchangedRefreshes = 0;

    for (const u of updates) {
      if (!u || typeof u !== "object") continue;
      const depId = u.depId ?? u.feedId ?? u.vaultId ?? u.marketId ?? u.poolId ?? u.address ?? u.id;
      if (typeof depId !== "string" || depId.length === 0) {
        throw new SafetyError("INVALID_UPDATE", "feed/state update requires depId / feedId / vaultId / marketId / address");
      }
      const prev = depSnapshots.get(depId);
      let dataSha256 = u.dataSha256;
      if (dataSha256 === undefined && u.contentHash === undefined && u.stateHash === undefined && u.digest === undefined) {
        if (u.rawBytes instanceof Uint8Array) {
          dataSha256 = crypto.createHash("sha256").update(u.rawBytes).digest("hex");
        }
      }
      const kind = String(u.kind ?? u.owner ?? prev?.kind ?? "oracle_rebase").toLowerCase();
      const dep = {
        address: depId,
        dataSha256,
        contentHash: u.contentHash ?? u.stateHash ?? u.digest,
        owner: kind,
        missing: u.missing === true,
      };
      const contentHash = canonicalDependencyContentDigest([dep]);

      if (prev && prev.contentHash === contentHash) {
        prev.lastRefreshedBlock = blockNumber;
        unchangedRefreshes += 1;
      } else {
        contentChangedDeps.push(depId);
        depSnapshots.set(depId, {
          depId,
          kind,
          contentHash,
          dep,
          blockNumber,
          lastRefreshedBlock: blockNumber,
          insertedMonoNs: eventMonoNs,
          // Strictly quarantined wall-clock metadata: NEVER used in monotonic O3 latency arithmetic.
          providerPublishWallMs:
            typeof u.providerPublishWallMs === "number" && Number.isFinite(u.providerPublishWallMs)
              ? u.providerPublishWallMs
              : null,
        });
      }
    }

    if (blockNumber !== null) currentBlockNumber = blockNumber;
    latestLocalEventNs = eventMonoNs;

    const affected = activeDepIndex.routesAffectedBy(contentChangedDeps);
    const affectedStrategies = [...affected]
      .filter((sid) => hasRelevantDependencyUpdate(strategyMeta.get(sid)?.deps ?? [], contentChangedDeps))
      .sort();

    const hasWall =
      typeof providerCreatedAtWallMs === "number" &&
      Number.isFinite(providerCreatedAtWallMs) &&
      typeof localReceiptWallMs === "number" &&
      Number.isFinite(localReceiptWallMs);

    return {
      blockNumber: currentBlockNumber,
      eventMonoNs,
      totalUpdates: updates.length,
      contentChangedDeps,
      unchangedRefreshes,
      affectedStrategies,
      unaffectedStrategiesCount: strategyMeta.size - affectedStrategies.length,
      uncalibratedProviderDelivery: hasWall
        ? {
            calibrated: false,
            usedForGate: false,
            providerDeliveryEstimateMs: localReceiptWallMs - providerCreatedAtWallMs,
          }
        : null,
    };
  }

  function evaluateCachedQuote({
    scanner = "rebase_arb",
    strategyId,
    direction = "QUOTE",
    amountIn,
    dependencies = null,
    depIds = null,
    freshnessState = "fresh",
    useFailureCache = false,
    compute,
    eventMonoNs = null,
    snapshotInsertedNs = null,
    providerCreatedAtWallMs = null,
    providerPublishWallMs = null,
    localReceiptWallMs = null,
  } = {}) {
    const s = assertScanner(scanner);
    if (typeof strategyId !== "string" || strategyId.length === 0) {
      throw new SafetyError("INVALID_INPUT", "strategyId must be a non-empty string");
    }
    const resolvedDeps = resolveSnapshotDeps(
      dependencies,
      depIds ?? (strategyMeta.has(strategyId) ? [...strategyMeta.get(strategyId).deps] : null),
      strategyId,
    );
    const contentDigest = canonicalDependencyContentDigest(resolvedDeps);
    const effectiveProviderWallMs = providerCreatedAtWallMs ?? providerPublishWallMs;

    if (useFailureCache && activeFailureCache.shouldSkip(strategyId, contentDigest)) {
      const calcStartNs = readClockStrict();
      const calcEndNs = readClockStrict();
      const decisionNs = readClockStrict();
      const effectiveEventNs = eventMonoNs !== null ? eventMonoNs : (latestLocalEventNs ?? calcStartNs);
      const effectiveSnapNs =
        snapshotInsertedNs !== null ? snapshotInsertedNs : latestSnapshotStampFor(resolvedDeps, effectiveEventNs);
      const latency = recordLatency(
        computeMonotonicLatencyBreakdown({
          latestLocalEventNs: effectiveEventNs,
          calcStartNs,
          calcEndNs,
          decisionNs,
          snapshotInsertedNs: effectiveSnapNs,
          providerCreatedAtWallMs: effectiveProviderWallMs,
          localReceiptWallMs,
        }),
      );
      return {
        dryRunOnly: true,
        armed: false,
        broadcastCapable: BROADCAST_CAPABLE,
        scanner: s,
        strategyId,
        skippedByFailureCache: true,
        hit: false,
        value: null,
        key: null,
        blockNumber: currentBlockNumber,
        latency,
      };
    }

    const calcStartNs = readClockStrict();
    const res = activeQuoteCache.getOrCompute(
      { hopId: `${s}:${strategyId}`, direction, amountIn, dependencies: resolvedDeps, freshnessState },
      compute,
    );
    if (useFailureCache && res.value === null) {
      activeFailureCache.record(strategyId, contentDigest, { reason: "NO_EXECUTABLE_EDGE" });
    }
    const calcEndNs = readClockStrict();
    const decisionNs = readClockStrict();

    const effectiveEventNs = eventMonoNs !== null ? eventMonoNs : (latestLocalEventNs ?? calcStartNs);
    const effectiveSnapNs =
      snapshotInsertedNs !== null ? snapshotInsertedNs : latestSnapshotStampFor(resolvedDeps, effectiveEventNs);

    const latency = recordLatency(
      computeMonotonicLatencyBreakdown({
        latestLocalEventNs: effectiveEventNs,
        calcStartNs,
        calcEndNs,
        decisionNs,
        snapshotInsertedNs: effectiveSnapNs,
        providerCreatedAtWallMs: effectiveProviderWallMs,
        localReceiptWallMs,
      }),
    );

    return {
      dryRunOnly: true,
      armed: false,
      broadcastCapable: BROADCAST_CAPABLE,
      scanner: s,
      strategyId,
      skippedByFailureCache: false,
      hit: res.hit,
      value: res.value,
      key: res.key,
      blockNumber: currentBlockNumber,
      latency,
    };
  }

  /**
   * O3 Oracle-Lag evaluation wrapper enforcing strict monotonic `process.hrtime.bigint()` latency
   * measurement completely isolated from uncalibrated Pyth/Chainlink/CEX wall-clock timestamps.
   */
  function evaluateO3OracleLag({
    strategyId,
    feedId = null,
    direction = "O3_ORACLE_LAG",
    amountIn,
    dependencies = null,
    depIds = null,
    freshnessState = "fresh",
    useFailureCache = true,
    compute,
    eventMonoNs = null,
    snapshotInsertedNs = null,
    providerCreatedAtWallMs = null,
    providerPublishWallMs = null,
    localReceiptWallMs = null,
  } = {}) {
    const fallbackDeps = depIds ?? (feedId ? [feedId] : null);
    const snapWallMs =
      providerCreatedAtWallMs ??
      providerPublishWallMs ??
      (feedId ? depSnapshots.get(feedId)?.providerPublishWallMs ?? null : null);
    return evaluateCachedQuote({
      scanner: "oracle_lag",
      strategyId,
      direction,
      amountIn,
      dependencies,
      depIds: fallbackDeps,
      freshnessState,
      useFailureCache,
      compute,
      eventMonoNs,
      snapshotInsertedNs,
      providerCreatedAtWallMs: snapWallMs,
      localReceiptWallMs,
    });
  }

  function recordCycleLatency(obs) {
    return recordLatency(computeMonotonicLatencyBreakdown(obs));
  }

  function sanitizeWorkerEnv(rawEnv = env, opts = {}) {
    return stripSensitiveWorkerEnv(rawEnv, opts);
  }

  return Object.freeze({
    quoteCache: activeQuoteCache,
    failureCache: activeFailureCache,
    depIndex: activeDepIndex,
    registerStrategy,
    unregisterStrategy,
    ingestFeedOrStateUpdate,
    evaluateO3OracleLag,
    evaluateCachedQuote,
    recordCycleLatency,
    sanitizeWorkerEnv,
    getDependencySnapshot: (depId) => depSnapshots.get(depId) ?? null,
    stats: () => ({
      dryRunOnly: true,
      armed: false,
      broadcastCapable: BROADCAST_CAPABLE,
      blockNumber: currentBlockNumber,
      trackedDependencies: depSnapshots.size,
      registeredStrategies: strategyMeta.size,
      depIndexSize: activeDepIndex.size,
      quoteCache: activeQuoteCache.stats(),
      failureCache: activeFailureCache.stats(),
      latencyCount: latencyLog.length,
      latestLatency: latencyLog.at(-1) ?? null,
      maxDecisionLatencyNs,
      uncalibratedWallSamplesQuarantined,
    }),
  });
}

/**
 * The signer's breaker bridge. KEEPERS-B-8: a revert on an L2 rollup in sequencer / public mode is charged to the
 * breaker's cost lane (rolling USD cap + higher count, auto-clearing, paged); Ethereum mainnet relay routes and every
 * other chain keep the strict 3-revert latching HALT.
 */
export function signerBreakerBridge({ breaker, armedConfig, nativeUsdFor }) {
  return {
    check: () => {
      const b = breaker.status();
      return { ok: !b.tripped, reason: b.tripped ? `BREAKER: ${(b.reasons ?? []).join(",")}` : null };
    },
    recordRevert: ({ chainId, gasCostWei }) => {
      const usdMicro = nativeUsdFor(chainId) ?? 5_000_000_000n;
      const lane = revertLaneFor(chainId, armedConfig?.chains?.get(chainId)?.submitMode);
      return breaker.recordRevert({ gasUsdMicro: weiToUsdUnits(gasCostWei, usdMicro, 6), lane });
    },
    // P1-2: a fill clears only its own lane (an L2 fill never resets the mainnet strict 3-revert count).
    recordSuccess: ({ chainId } = {}) => breaker.recordSuccess({ lane: revertLaneFor(chainId, armedConfig?.chains?.get(chainId)?.submitMode) }),
  };
}

/** KEEPERS-B-8 / P1-4: the L2 cooldown pager; the event keeps type BREAKER_L2_ALERT and carries the breaker's alertType. */
export function breakerAlertHandler({ stateDir, now = () => Date.now(), say = () => {} }) {
  return (a) => {
    appendEvent(path.join(stateDir, "events.jsonl"), { ts: now(), ...a, alertType: a.type, type: "BREAKER_L2_ALERT" });
    say(`PAGE ${a.type} reasons=${a.reasons.join(",")} rolling_usd_micro=${a.rollingRevertGasUsdMicro} cooldowns_24h=${a.l2CooldownsToday}`);
  };
}

/**
 * CLI entry point. Exit codes:
 *   0 = OK
 *   1 = internal runtime error
 *   2 = refused (ORACLE_REBASE_LIVE_ARMED !== "0", invalid config, bad CLI args)
 *   3 = HALT file present or circuit breaker tripped (under --once)
 */
/**
 * Open the armed live session of oracle_rebase_bot (after resolveLiveArming passed). Routes are parsed before any key
 * is read; reverted live transactions charge this bot's circuit breaker.
 */
export async function openOracleRebaseLive({ env, cfg, armedConfig, breaker, deps = {}, now = () => Date.now() }) {
  const routes = loadOracleRebaseRoutes(env);
  const routeLintTargets = parseRouteLintTargets(env.ORACLE_REBASE_V3_ALLOWED_TARGETS);
  const nativeUsdMicro = nativeUsdMicroFromEnv(env, "ORACLE_REBASE", null);
  const nativeUsdByChain = new Map([...armedConfig.chains.keys()].map((cid) => [cid, nativeUsdMicroForChain(env, "ORACLE_REBASE", cid, null)]));
  const nativeUsdFor = (cid) => (nativeUsdByChain.has(cid) ? nativeUsdByChain.get(cid) : nativeUsdMicro);
  const bridge = signerBreakerBridge({ breaker, armedConfig, nativeUsdFor });
  const eventsFile = path.join(cfg.stateDir, "events.jsonl");
  const session = await openEvmLiveSession({
    config: armedConfig,
    env,
    stateDir: cfg.stateDir,
    deps: {
      ...(deps.live ?? {}),
      now,
      breaker: bridge,
      isNativeProfitToken: isWrappedNativeToken, // W69: realized profit nets the wrapped native coin against gas
      onEvent: (ev) => {
        try {
          appendEvent(eventsFile, ev);
        } catch {
          // the event log never blocks the signer
        }
      },
    },
  });
  const executorByChain = new Map([...armedConfig.chains.values()].filter((c) => c.executorV3).map((c) => [c.chainId, c.executorV3]));
  // P2-2: only routes that bind on an armed executor count as atomic (routes are fixed for the process lifetime).
  // W68: an atomic route must also pass the KEEPERS-B-7 lint, so the signer-simulation gate never accepts a plan that
  // execute() would refuse.
  const atomicRouteIds = new Set([...routes].filter(([, r]) => {
    if (!isBindableAtomicOracleRebaseRoute(r, { executorByChain, nativeUsdMicro: nativeUsdFor })) return false;
    const executor = executorByChain.get(Number(r.chainId));
    return Boolean(executor) && lintOracleRebaseV3Route(r, { executor, ...(routeLintTargets ? { allowedTargets: routeLintTargets } : {}) }).ok === true;
  }).map(([k]) => k));
  return {
    signerAddress: session.signerAddress,
    chains: session.chains,
    session,
    isAtomicRoute: (opportunityId) => atomicRouteIds.has(String(opportunityId ?? "").toLowerCase()),
    /** `accepted`: the evidence gate's own entries ({ scanner, chainId, plan, profitCap }), nothing else. */
    async execute({ accepted = [] } = {}) {
      // KEEPERS-B-7 (mandatory): every accepted V3 route is linted before it is bound or signed.
      const linted = lintAcceptedOracleRebaseRoutes({ accepted, routes, executorByChain, allowedTargets: routeLintTargets });
      const built = buildOracleRebaseLivePlans({ accepted: linted.accepted, routes, executorByChain, nativeUsdMicro: nativeUsdFor });
      const res = await session.executePlans(applyOracleRebaseProfitCaps(built.plans));
      return { ...res, planSkips: [...linted.skipped, ...built.skipped] };
    },
    statusFields: () => session.statusFields(),
    close: () => session.close(),
  };
}

/**
 * W69: the exact V3 plan live.execute() builds for one oracle-lag plan (same KEEPERS-B-7 route lint, same binder), for
 * the read-only simulation supplier. Nothing here needs a key or an armed session: the route table, the executor
 * address and the native price are the same env values an armed run reads. Returns ({ scanner, chainId, plan }) =>
 * { plan: { to, data, v3 } } or { reason, detail }.
 */
export function oracleLagSimPlanBuilder(env = {}) {
  let table = null; // parsed once (routes are fixed for the process lifetime); a bad table throws every cycle
  return (entry) => {
    const cid = entry.chainId;
    const raw = String(env[`ORACLE_REBASE_EXECUTOR_V3_ADDRESS_${cid}`] || env[`APEX_EXECUTOR_V3_ADDRESS_${cid}`] || "").trim();
    if (!isValidAddress(raw)) return { reason: "SIM_NO_EXECUTOR", detail: `no valid V3 executor address for chain ${cid}` };
    const executorByChain = new Map([[cid, raw.toLowerCase()]]);
    const { routes, allowedTargets } = (table ??= { routes: loadOracleRebaseRoutes(env), allowedTargets: parseRouteLintTargets(env.ORACLE_REBASE_V3_ALLOWED_TARGETS) });
    const linted = lintAcceptedOracleRebaseRoutes({ accepted: [{ ...entry, profitCap: null }], routes, executorByChain, allowedTargets });
    const built = buildOracleRebaseLivePlans({ accepted: linted.accepted, routes, executorByChain, nativeUsdMicro: nativeUsdMicroForChain(env, "ORACLE_REBASE", cid, null) });
    if (built.plans[0]) return { plan: built.plans[0] };
    const why = [...linted.skipped, ...built.skipped][0]?.reason ?? "";
    return { reason: why.startsWith("NO_EXECUTION_ROUTE") ? "SIM_NO_ROUTE" : "SIM_ROUTE_REFUSED", detail: why };
  };
}

/** --once: how long to wait for a head-liveness witness (a fresh post-connect Hermes publish time) before the cycle. */
export const ONCE_WITNESS_TIMEOUT_MS = 15_000;

/**
 * Wait, bounded by `timeoutMs` on the monotonic clock, until `stream.trustedTimes()` holds at least one witness (the
 * stream decides what qualifies). Resolves true when one is in hand, false on timeout.
 */
export async function waitForHeadWitness(stream, { now = () => Date.now(), maxAgeMs = 15_000n, timeoutMs = ONCE_WITNESS_TIMEOUT_MS, pollMs = 50 } = {}) {
  const deadline = performance.now() + Math.max(0, Number(timeoutMs) || 0);
  for (;;) {
    if (trustedTimesOf(stream, { nowMs: now(), maxAgeMs }).length > 0) return true;
    const left = deadline - performance.now();
    if (left <= 0) return false;
    await new Promise((resolve) => setTimeout(resolve, Math.max(1, Math.min(pollMs, left))));
  }
}

/** The same stream with its head-liveness witnesses withheld (prices and close() pass through). */
export function withoutHeadWitnesses(stream) {
  return Object.freeze({
    active: stream.active,
    protocol: stream.protocol,
    getFreshMids: (...a) => stream.getFreshMids(...a),
    getFreshPythQuotes: (...a) => (typeof stream.getFreshPythQuotes === "function" ? stream.getFreshPythQuotes(...a) : {}),
    trustedTimes: () => [],
    close: () => stream.close(),
    stats: () => (typeof stream.stats === "function" ? stream.stats() : {}),
  });
}

/**
 * Why an armed run has no head-liveness witness, or null when it has one: the Pyth Hermes stream needs
 * ORACLE_LAG_WS_PROTOCOL=pyth_hermes, ORACLE_LAG_WS_URL and at least one price id.
 */
export function armedHeadWitnessGap(oracleLag = {}) {
  if (oracleLag.wsProtocol !== "pyth_hermes") {
    return `armed run needs the Pyth Hermes head witness: ORACLE_LAG_WS_PROTOCOL=pyth_hermes (got ${String(oracleLag.wsProtocol || "unset").slice(0, 32)})`;
  }
  if (!oracleLag.wsUrl) return "armed run needs the Pyth Hermes head witness: ORACLE_LAG_WS_URL is empty";
  if (Object.keys(oracleLag.wsPriceIds ?? {}).length === 0) {
    return "armed run needs the Pyth Hermes head witness: no price id (set ORACLE_LAG_WS_PRICE_SYMBOLS or ORACLE_LAG_WS_PRICE_IDS_JSON)";
  }
  return null;
}

export async function main(argv = process.argv.slice(2), deps = {}) {
  const env = deps.env ?? process.env;
  const now = deps.now ?? (() => Date.now());
  const stdout = deps.stdout ?? process.stdout;
  const say = (line) => stdout.write(`${redactUrl(`[oracle-rebase] ${line}`)}\n`);

  try {
    if (deps.loadDotenv !== false && env === process.env) loadEnvFile(path.join(MODULE_DIR, ".env"), env);
    const args = parseArgs(argv);
    // ORACLE_REBASE_LIVE_ARMED=1 needs the complete live preflight and is never honoured with --offline-sample
    // (LIVE_ARMED_REFUSED, exit 2, before any I/O); every other non-"0" value is refused by assertDisarmed as before.
    const arming = resolveLiveArming(env, oracleRebaseLiveSpec(env), { sampleMode: args.offlineSample });
    if (!arming.armed) assertDisarmed(env);
    const scanEnv = arming.armed ? scanPlaneEnv(env, "ORACLE_REBASE_LIVE_ARMED") : env;
    if (args.help) {
      stdout.write(`${HELP}\n`);
      return 0;
    }
    const cfg = buildConfig(scanEnv, args);
    // An armed run must be able to prove its heads live: without an injected witness, the Pyth Hermes stream is the
    // only one (createHeadLiveness), whatever ORACLE_LAG_ENABLED says (rebase and pendle need it too). Refused here,
    // before the key is read, the signer lock taken or any RPC opened.
    if (arming.armed && !deps.refStream && typeof deps.headLivenessFor !== "function") {
      const witnessGap = armedHeadWitnessGap(cfg.oracleLag);
      if (witnessGap) {
        say(`refused: LIVE_ARMED_REFUSED: ${witnessGap}`);
        return 2;
      }
    }
    const breaker = createCircuitBreaker({
      stateDir: cfg.stateDir,
      ...cfg.breaker,
      now,
      // KEEPERS-B-8: an L2 cooldown pages loudly (events.jsonl + stdout) instead of latching a manual HALT.
      onAlert: breakerAlertHandler({ stateDir: cfg.stateDir, now, say }),
    });
    let live = null;
    if (arming.armed) {
      try {
        live = await openOracleRebaseLive({ env, cfg, armedConfig: arming.config, breaker, deps, now });
      } catch (e) {
        say(`refused: LIVE_ARMED_REFUSED: live preflight failed (${e?.code || "ERROR"}: ${errText(e)})`);
        return 2;
      }
    }
    // Everything after the live session opened runs under this try: a throw anywhere below (a BAD_CONFIG stream, a
    // cycle setup error) still closes the stream and the live session (signer lock, telemetry timer).
    let refStream = deps.refStream ?? null;
    let ownedStream = false;
    try {
      const rpcCache = new Map();
      const rpcFor = (name, scfg) => {
        if (deps.rpcFactory) return deps.rpcFactory(name, scfg);
        if (!scfg.enabled || !scfg.rpcUrls?.length) return null;
        const key = `${scfg.chainId}|${scfg.rpcUrls.join(",")}`;
        if (!rpcCache.has(key)) {
          rpcCache.set(
            key,
            makeFailoverRpc(scfg.rpcUrls, {
              expectChainId: scfg.chainId,
              fetchImpl: deps.fetchImpl ?? globalThis.fetch,
              onSwitch: (a, b) => say(`rpc failover ${a} -> ${b}`),
            }),
          );
        }
        return rpcCache.get(key);
      };

      say(
        live
          ? `LIVE ARMED, signer=${maskAddress(live.signerAddress)}, chains=${live.chains.join(",")}, state=${path.relative(process.cwd(), cfg.stateDir) || "."}`
          : `DRY RUN ONLY, ORACLE_REBASE_LIVE_ARMED=0, broadcast_capable=${BROADCAST_CAPABLE}, state=${path.relative(process.cwd(), cfg.stateDir) || "."}${args.offlineSample ? ", offline sample" : ""}`,
      );

      // W69: the live oracle-lag evidence source (on-chain rounds attested by >= 2 providers + the Hermes stream's exact
      // quote); an injected deps.oracleEvidence wins. With deps.rpcFactory (mock scans) and no deps.oracleEvidenceProbes
      // it gets no probe, so it never reaches a real network: every oracle-lag plan is refused ONCHAIN_UNATTESTED.
      const lagLive = !args.offlineSample && cfg.oracleLag.enabled && Boolean(cfg.oracleLag.feedsFile) && cfg.oracleLag.rpcUrls?.length > 0;
      const lagProbes = deps.oracleEvidenceProbes ?? (deps.rpcFactory || !lagLive ? [] : oracleLagEvidenceProbes(cfg.oracleLag.rpcUrls, { fetchImpl: deps.fetchImpl ?? globalThis.fetch }));
      const lagPlanBuilder = lagLive ? oracleLagSimPlanBuilder(env) : null;
      const oracleLagCoalesced = deps.oracleLagCoalesced ?? (lagLive && !deps.oracleEvidence && !deps.simulationEvidence
        ? createCoalescedOracleLagSource({ cfg: cfg.oracleLag, probes: lagProbes, buildPlan: lagPlanBuilder, refStream: () => refStream, now })
        : null);
      const oracleEvidence = oracleLagCoalesced ? null : (deps.oracleEvidence ?? liveOracleLagEvidenceFromConfig({
        cfg: cfg.oracleLag, sample: args.offlineSample, fetchImpl: deps.fetchImpl ?? globalThis.fetch, probes: lagProbes, refStream: () => refStream, now,
      }));
      // W69: the live simulation supplier, on the same per-provider read clients (read-only; nothing is signed or sent)
      const simulationEvidence = oracleLagCoalesced ? null : (deps.simulationEvidence ?? (lagLive ? createLiveOracleLagSimulationSource({ probes: lagProbes, buildPlan: lagPlanBuilder, now }) : null));
      const lastAlerts = new Map();
      const rateHistory = new Map();
      const decimalsCache = deps.decimalsCache ?? new Map();
      let cycle = 0;
      let last = null;
      let failed = false;
      let pendingWsUpdate = false;

      // W68 push-by-default: the reference stream (Pyth Hermes by default) triggers cycles; the poll timer runs a cycle
      // only while the stream is missing or silent for 5 s. Frames carry no sequence (no gap rule) and publish-time
      // freshness is already enforced when a frame is parsed, so this gate tracks liveness and latest-wins only.
      const streamGate = !args.offlineSample && !args.once && !refStream && cfg.oracleLag.wsUrl
        ? createPushHeadGate({ label: `ref_stream:${cfg.oracleLag.wsProtocol}`, unit: "update", expectedIntervalMs: 1_000, staleAfterMs: 5_000, requireSeq: false, now })
        : null;
      const push = createPushTriggerSet({
        gates: [streamGate],
        coversAllChains: true,
        pollMs: args.pollMs,
        now,
        ...(deps.pushMinWakeSpacingMs !== undefined ? { minWakeSpacingMs: deps.pushMinWakeSpacingMs } : {}),
      });
      ORACLE_REBASE_SOAK_METRICS.attachPushTrigger(() => push.health());
      let pollDue = true; // the first cycle always runs

      const runner = createCoalescedRunner(
        async () => {
          await push.takeWakes(); // min wake spacing; the frame itself carries nothing the cycle uses
          const polled = pollDue;
          pollDue = false;
          if (!polled && !pendingWsUpdate) return; // wake with nothing new: no cycle
          cycle++;
          const triggeredByWs = pendingWsUpdate;
          pendingWsUpdate = false;
          last = await runCycle({
            cfg,
            now,
            cycle,
            sample: args.offlineSample,
            breaker,
            rpcFor,
            fetchImpl: deps.fetchImpl ?? globalThis.fetch,
            lastAlerts,
            rateHistory,
            say,
            refStream,
            decimalsCache,
            triggerSource: triggeredByWs ? "ws_ref_stream" : "http_poll",
            live,
            oracleEvidence,
            simulationEvidence,
            oracleLagCoalesced,
            headLivenessFor: deps.headLivenessFor ?? null,
          });
        },
        {
          onError: (e) => {
            failed = true;
            say(`cycle error: ${errText(e)}`);
          },
        },
      );

      let stop = false;
      let wakeWait = null;
      const triggerWake = () => {
        if (wakeWait) {
          const fn = wakeWait;
          wakeWait = null;
          fn();
        }
      };
      const waitPollOrWake = (ms) => {
        if (deps.sleep) return deps.sleep(ms);
        return new Promise((resolve) => {
          let done = false;
          const finish = (why = "wake") => {
            if (done) return;
            done = true;
            clearTimeout(timer);
            if (wakeWait === finish) wakeWait = null;
            resolve(why);
          };
          const timer = setTimeout(() => finish("timeout"), ms);
          wakeWait = finish;
        });
      };

      // The reference stream. A Pyth Hermes stream is also the ONLY head-liveness witness (rpc_safety
      // createHeadLiveness): it is opened in --once too, so a single cycle can prove its heads live.
      const hermes = cfg.oracleLag.wsProtocol === "pyth_hermes";
      if (!args.offlineSample && !refStream && cfg.oracleLag.wsUrl && (!args.once || hermes)) {
        refStream = createLiveRefPriceStreamAdapter({
          url: cfg.oracleLag.wsUrl,
          protocol: cfg.oracleLag.wsProtocol,
          priceIdToSymbol: cfg.oracleLag.wsPriceIds,
          WebSocketImpl: deps.WebSocketImpl ?? globalThis.WebSocket,
          nowMs: now,
          maxPublishAgeMs: cfg.oracleLag.maxRefAgeMs ?? 15_000n,
          env: scanEnv,
          onPriceUpdate: () => {
            if (streamGate && !streamGate.offer({})) return;
            if (streamGate) push.notePush();
            pendingWsUpdate = true;
            if (!stop) triggerWake();
          },
          onClose: () => streamGate?.markDown(),
          onError: ({ endpoint, error }) => say(`ws ref stream warning (${endpoint}): ${error}`),
        });
        ownedStream = true;
        if (refStream.active) {
          say(`ws ref stream active (${cfg.oracleLag.wsProtocol}); ${args.once ? "once" : `poll fallback=${args.pollMs}ms`}`);
        }
      }

      if (args.once) {
        let witnessed = true;
        // --once with a witness stream: wait (bounded) for a fresh post-connect publish time before the single cycle.
        // None in time -> HEAD_LIVENESS_UNPROVEN: the cycle runs with the witnesses withheld (every scanner refuses and
        // says so in keeper_status.json) and the exit code is the failure code.
        if (!args.offlineSample && refStream && typeof refStream.trustedTimes === "function") {
          witnessed = await waitForHeadWitness(refStream, {
            now,
            maxAgeMs: cfg.oracleLag.maxRefAgeMs ?? 15_000n,
            timeoutMs: deps.onceWitnessTimeoutMs ?? ONCE_WITNESS_TIMEOUT_MS,
            pollMs: deps.onceWitnessPollMs ?? 50,
          });
          if (!witnessed) {
            say("refused: HEAD_LIVENESS_UNPROVEN: no fresh Hermes publish_time after the connect snapshot arrived in time; no head can be proven live, no plan this run");
            refStream = withoutHeadWitnesses(refStream);
          }
        }
        await runner.trigger();
        if (!witnessed || failed || last === null) return 1;
        return last.halted ? 3 : 0;
      }

      const onStop = () => {
        stop = true;
        triggerWake();
      };
      process.once("SIGINT", onStop);
      process.once("SIGTERM", onStop);

      // W68 round 4: the fallback poll has its own deadline; a wake neither resets nor postpones it.
      const pollClock = createPollDeadline({ pollMs: args.pollMs, ...(deps.monoNow ? { monoNow: deps.monoNow } : {}) });
      try {
        while (!stop) {
          await runner.trigger();
          if (deps.maxCycles && cycle >= deps.maxCycles) break;
          if (stop) break;
          let elapsed = false;
          if (!pendingWsUpdate) elapsed = (await waitPollOrWake(pollClock.remainingMs())) !== "wake";
          if (pollClock.consumeIfDue(elapsed) && push.onPollTick()) pollDue = true;
        }
      } finally {
        process.removeListener("SIGINT", onStop);
        process.removeListener("SIGTERM", onStop);
      }
      return 0;
    } finally {
      if (ownedStream && refStream) refStream.close();
      live?.close();
    }
  } catch (e) {
    say(`refused: ${errText(e)}`);
    return e instanceof SafetyError || (e instanceof LiveSignerError && e.code === "LIVE_ARMED_REFUSED") ? 2 : 1;
  }
}

const isMain = process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href;
if (isMain) {
  main().then(
    (code) => process.exit(code),
    (e) => {
      process.stderr.write(`${errText(e)}\n`);
      process.exit(1);
    },
  );
}
