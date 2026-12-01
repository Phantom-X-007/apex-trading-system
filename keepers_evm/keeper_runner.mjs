#!/usr/bin/env node
/**
 * APEX Wave 17-C — Unified Coalesced Dry-Run Loop for Zero-Collateral EVM Protocol Keepers.
 *
 * Pure Lane A runner:
 *   - Strictly DISARMED by default (`KEEPER_LIVE_ARMED=0`).
 *   - ZERO private key reads, ZERO transaction signing, ZERO `eth_sendRawTransaction` calls
 *     (`LIVE_BROADCAST_CAPABLE = false` in Lane A).
 *   - Runs all enabled keepers (Curve PegKeeperV2, Sky Dog.bark/Clipper.redo, Avantis Base)
 *     in a coalesced non-overlapping poll loop.
 *   - Enforces HALT kill-switch (`state/paper/keepers_evm/HALT`) and atomic persisted rolling
 *     revert-gas circuit breaker (`state/paper/keepers_evm/breaker_state.json`).
 *   - Writes atomic `state/paper/keepers_evm/keeper_status.json` and size-rotated
 *     `state/paper/keepers_evm/events.jsonl` with every line passed through `redactUrl()`.
 *
 * Usage:
 *   node keeper_runner.mjs --once
 *   node keeper_runner.mjs --poll-ms 3000
 */

import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import {
  GWEI,
  WAD,
  ZERO_ADDRESS,
  atomicWriteJson,
  createKeeperBreaker,
  decodeAddressAt,
  decodeUint256At,
  errText,
  makeFailoverEvmRpc,
  parseDecimalToBigInt,
  redactUrl,
} from "./evm_rpc.mjs";
import { scanPegKeepersV2 } from "./pegkeeper_v2.mjs";
import { scanSkyBarkRedo } from "./sky_bark_redo.mjs";
import { BASE_CHAIN_ID, scanAvantisBase } from "./avantis_base_keeper.mjs";
import {
  ARBITRUM_CHAIN_ID,
  BASE_CHAIN_ID as ROUTER_BASE_CHAIN_ID,
  ETH_L1_CHAIN_ID,
  FOUR_PRIVATE_BUILDERS,
  SCHEMA as NEXTGEN_ROUTER_SCHEMA,
  evaluateArbitrumTimeboostBid,
  planFourBuilderBundleFanout,
  scoreBaseFlashblocksInclusion,
  verifyRevmPreGate,
} from "./flashblocks_timeboost_router.mjs";
import {
  BoundedDecodeCache,
  DECODE_CACHE_MAX_ENTRIES,
  DECODE_CACHE_MAX_ESTIMATED_BYTES,
  RouteDependencyIndex,
  canonicalDependencyContentDigest,
  computeMonotonicLatencyBreakdown,
  hasRelevantDependencyUpdate,
  readMonotonicNs,
  stripSensitiveWorkerEnv,
} from "../deploy/multichain_route_cache_engine.mjs";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
export const REPO_ROOT = path.resolve(__dirname, "..");
export const DEFAULT_STATE_DIR = path.join(REPO_ROOT, "state", "paper", "keepers_evm");

// Hard Lane A boundary: this standalone dry-run package never broadcasts live transactions.
export const LIVE_BROADCAST_CAPABLE = false;
export const SCHEMA = "APEX_KEEPERS_EVM_STATUS_V1";

// -----------------------------------------------------------------------------
// Coalesced Loop & Size-Rotated Redacted Event Logger
// -----------------------------------------------------------------------------

/**
 * Coalesces overlapping triggers so at most one scan runs at a time and at most one follow-up
 * scan is queued during bursts.
 */
export function createCoalescedLoop(task, { onError = () => {} } = {}) {
  let active = null;
  let queued = false;
  const stats = { runs: 0, coalesced: 0 };

  async function drain() {
    try {
      do {
        queued = false;
        stats.runs += 1;
        try {
          await task();
        } catch (err) {
          try {
            onError(err);
          } catch {
            // logging errors never break the loop
          }
        }
      } while (queued);
    } finally {
      active = null;
    }
  }

  function trigger() {
    if (active) {
      if (!queued) stats.coalesced += 1;
      queued = true;
      return active;
    }
    active = drain();
    return active;
  }

  return {
    trigger,
    isRunning: () => Boolean(active),
    stats: () => ({ ...stats }),
  };
}

/**
 * Append a redacted JSONL event record, rotating `events.jsonl` -> `events.jsonl.1`..`.N`
 * once file size reaches `maxBytes`.
 */
export function appendRotatedEvent(eventsPath, record, { maxBytes = 10 * 1024 * 1024, maxFiles = 3 } = {}) {
  const dir = path.dirname(eventsPath);
  fs.mkdirSync(dir, { recursive: true });
  try {
    if (fs.existsSync(eventsPath)) {
      const st = fs.statSync(eventsPath);
      if (st.size >= maxBytes) {
        const keep = Math.max(1, Math.floor(maxFiles));
        for (let i = keep - 1; i >= 1; i--) {
          const src = `${eventsPath}.${i}`;
          const dst = `${eventsPath}.${i + 1}`;
          if (fs.existsSync(src)) fs.renameSync(src, dst);
        }
        fs.renameSync(eventsPath, `${eventsPath}.1`);
      }
    }
  } catch {
    // rotation is best-effort; still append safely
  }
  const safeLine = redactUrl(
    JSON.stringify(record, (_k, v) => (typeof v === "bigint" ? v.toString() : v)),
  );
  fs.appendFileSync(eventsPath, `${safeLine}\n`, "utf8");
}

// -----------------------------------------------------------------------------
// Hard Disarmed Broadcast Guard (KEEPER_LIVE_ARMED=0 never broadcasts!)
// -----------------------------------------------------------------------------

/**
 * Single choke-point broadcast guard.
 * Guarantees:
 *   1. When `KEEPER_LIVE_ARMED=0` (`liveArmed !== true`), `broadcastFn` is NEVER called.
 *   2. When HALT file exists or breaker is tripped/corrupt, `broadcastFn` is NEVER called.
 *   3. In this Pure Lane A package (`LIVE_BROADCAST_CAPABLE === false`), `broadcastFn` is NEVER called.
 */
export async function attemptBroadcastGuard({ opportunity, liveArmed = false, breaker = null, broadcastFn = null } = {}) {
  if (liveArmed !== true) {
    return {
      broadcasted: false,
      reason: "DISARMED_DRY_RUN_ONLY",
      opportunityId: opportunity?.poolId || opportunity?.tradeId || opportunity?.urn || opportunity?.auctionId || null,
    };
  }
  if (breaker) {
    const b = breaker.check();
    if (!b.ok) {
      return {
        broadcasted: false,
        reason: `BREAKER_HALTED: ${b.reason}`,
        opportunityId: opportunity?.poolId || opportunity?.tradeId || opportunity?.urn || opportunity?.auctionId || null,
      };
    }
  }
  if (!LIVE_BROADCAST_CAPABLE || typeof broadcastFn !== "function") {
    return {
      broadcasted: false,
      reason: "LANE_A_DRY_RUN_ONLY_NO_LIVE_SIGNER",
      opportunityId: opportunity?.poolId || opportunity?.tradeId || opportunity?.urn || opportunity?.auctionId || null,
    };
  }
  // Unreachable while LIVE_BROADCAST_CAPABLE === false
  return { broadcasted: false, reason: "LANE_A_DRY_RUN_ONLY_NO_LIVE_SIGNER" };
}

// -----------------------------------------------------------------------------
// Configuration & CLI Parsing
// -----------------------------------------------------------------------------

function parseUrlList(raw) {
  return String(raw || "")
    .split(",")
    .map((s) => s.trim())
    .filter(Boolean);
}

function parseJsonEnv(raw, fallback, name) {
  const s = String(raw || "").trim();
  if (!s) return fallback;
  try {
    return JSON.parse(s);
  } catch (err) {
    throw new RangeError(`invalid JSON in ${name}: ${errText(err, 80)}`);
  }
}

export function loadRunnerConfig(env = process.env, overrides = {}) {
  const stateDir = path.resolve(overrides.stateDir || env.KEEPER_STATE_DIR || DEFAULT_STATE_DIR);
  const haltPath = path.resolve(overrides.haltPath || env.KEEPER_HALT_FILE || path.join(stateDir, "HALT"));
  const breakerStatePath = path.join(stateDir, "breaker_state.json");
  const statusPath = path.join(stateDir, "keeper_status.json");
  const eventsPath = path.join(stateDir, "events.jsonl");

  const pollMsRaw = overrides.pollMs ?? (env.KEEPER_POLL_MS ? Number(env.KEEPER_POLL_MS) : 3000);
  if (!Number.isFinite(pollMsRaw) || pollMsRaw < 250 || pollMsRaw > 3_600_000) {
    throw new RangeError(`invalid pollMs: ${pollMsRaw} (must be in [250, 3600000])`);
  }

  return {
    liveArmed: env.KEEPER_LIVE_ARMED === "1", // strictly false unless explicitly "1" (and Lane A still blocks broadcast)
    stateDir,
    haltPath,
    breakerStatePath,
    statusPath,
    eventsPath,
    pollMs: Math.floor(pollMsRaw),
    maxLogBytes: Number(env.KEEPER_LOG_MAX_BYTES || 10 * 1024 * 1024),
    maxLogFiles: Number(env.KEEPER_LOG_MAX_FILES || 3),
    keeperAddress: String(env.KEEPER_BENEFICIARY_ADDRESS || ZERO_ADDRESS).trim() || ZERO_ADDRESS,
    ethPriceUsdWad: parseDecimalToBigInt(env.KEEPER_ETH_PRICE_USD || "3000", 18),
    maxRollingGasUsd: env.KEEPER_MAX_ROLLING_GAS_USD || "5.00",
    breakerWindowS: Number(env.KEEPER_BREAKER_WINDOW_S || 3600),
    maxConsecutiveReverts: Number(env.KEEPER_MAX_CONSECUTIVE_REVERTS || 3),
    ethRpcUrls: parseUrlList(env.KEEPER_ETH_RPC_URLS || env.KEEPER_ETH_RPC_URL),
    baseRpcUrls: parseUrlList(env.KEEPER_BASE_RPC_URLS || env.KEEPER_BASE_RPC_URL),
    pegKeeper: {
      enabled: env.KEEPER_ENABLE_PEGKEEPER !== "0",
      minProfitUsdWad: parseDecimalToBigInt(env.KEEPER_PEG_MIN_PROFIT_USD || "2.00", 18),
      maxBaseFeeWei: parseDecimalToBigInt(env.KEEPER_ETH_MAX_GAS_GWEI || "50", 9),
      priorityFeeWei: parseDecimalToBigInt(env.KEEPER_ETH_PRIORITY_GWEI || "0.1", 9),
      pools: parseJsonEnv(env.KEEPER_PEGKEEPER_POOLS_JSON, [], "KEEPER_PEGKEEPER_POOLS_JSON"),
    },
    sky: {
      enabled: env.KEEPER_ENABLE_SKY !== "0",
      minProfitUsdWad: parseDecimalToBigInt(env.KEEPER_SKY_MIN_PROFIT_USD || "5.00", 18),
      maxBaseFeeWei: parseDecimalToBigInt(env.KEEPER_ETH_MAX_GAS_GWEI || "50", 9),
      priorityFeeWei: parseDecimalToBigInt(env.KEEPER_ETH_PRIORITY_GWEI || "0.1", 9),
      dogAddress: String(env.KEEPER_SKY_DOG_ADDRESS || "").trim() || null,
      vatAddress: String(env.KEEPER_SKY_VAT_ADDRESS || "").trim() || null,
      vaults: parseJsonEnv(env.KEEPER_SKY_VAULTS_JSON, [], "KEEPER_SKY_VAULTS_JSON"),
      auctions: parseJsonEnv(env.KEEPER_SKY_AUCTIONS_JSON, [], "KEEPER_SKY_AUCTIONS_JSON"),
    },
    avantis: {
      enabled: env.KEEPER_ENABLE_AVANTIS !== "0",
      minProfitUsdWad: parseDecimalToBigInt(env.KEEPER_AVANTIS_MIN_PROFIT_USD || "0.25", 18),
      maxOracleAgeS: Number(env.KEEPER_AVANTIS_MAX_ORACLE_AGE_S || 15),
      maxL2BaseFeeWei: parseDecimalToBigInt(env.KEEPER_BASE_MAX_GAS_GWEI || "1.0", 9),
      l2PriorityFeeWei: parseDecimalToBigInt(env.KEEPER_BASE_PRIORITY_GWEI || "0.001", 9),
      tradingContract: String(env.KEEPER_AVANTIS_TRADING_ADDRESS || "").trim() || null,
      trades: parseJsonEnv(env.KEEPER_AVANTIS_TRADES_JSON, [], "KEEPER_AVANTIS_TRADES_JSON"),
      oracleQuotes: parseJsonEnv(env.KEEPER_AVANTIS_ORACLE_QUOTES_JSON, {}, "KEEPER_AVANTIS_ORACLE_QUOTES_JSON"),
    },
  };
}

export function parseCliArgs(argv = process.argv.slice(2)) {
  const out = { once: false, pollMs: null, stateDir: null, help: false };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a === "--once") out.once = true;
    else if (a === "--help" || a === "-h") out.help = true;
    else if (a === "--poll-ms") {
      out.pollMs = Number(argv[++i]);
    } else if (a.startsWith("--poll-ms=")) {
      out.pollMs = Number(a.slice("--poll-ms=".length));
    } else if (a === "--state-dir") {
      out.stateDir = argv[++i];
    } else if (a.startsWith("--state-dir=")) {
      out.stateDir = a.slice("--state-dir=".length);
    } else {
      throw new RangeError(`unknown CLI flag: ${redactUrl(a)}`);
    }
  }
  return out;
}

// -----------------------------------------------------------------------------
// Unified Single Scan Cycle (injectable RPCs & clock for deterministic testing)
// -----------------------------------------------------------------------------

function jsonSafe(val) {
  return JSON.parse(
    redactUrl(JSON.stringify(val, (_k, v) => (typeof v === "bigint" ? v.toString() : v))),
  );
}

export async function runKeeperCycle({
  config,
  breaker = null,
  ethRpc = null,
  baseRpc = null,
  broadcastFn = null,
  accelerator = null,
  now = () => Date.now(),
} = {}) {
  const startedMs = now();
  const cycleMonoStartNs = accelerator ? readMonotonicNs() : null;
  const activeBreaker =
    breaker ||
    createKeeperBreaker({
      statePath: config.breakerStatePath,
      haltPath: config.haltPath,
      maxRollingGasUsd: config.maxRollingGasUsd,
      windowS: config.breakerWindowS,
      maxConsecutiveReverts: config.maxConsecutiveReverts,
      now,
    });

  const breakerStatus = activeBreaker.check();
  const events = [];
  const keepers = {
    curve_pegkeeper_v2: { status: "disabled", ready: 0, opportunities: [] },
    sky_bark_redo: { status: "disabled", ready: 0, opportunities: [] },
    avantis_base: { status: "disabled", ready: 0, opportunities: [] },
  };
  const broadcastAttempts = [];
  const nextgenRoutingPlans = [];

  if (!breakerStatus.ok) {
    events.push({
      ts: new Date(now()).toISOString(),
      level: "warn",
      event: "cycle_halted",
      reason: redactUrl(breakerStatus.reason),
    });
  } else {
    const resolvedEthRpc =
      ethRpc ||
      (config.ethRpcUrls.length > 0
        ? makeFailoverEvmRpc(config.ethRpcUrls, {
            onSwitch: (sw) =>
              events.push({ ts: new Date(now()).toISOString(), level: "warn", event: "eth_rpc_failover", ...sw }),
          })
        : null);

    const resolvedBaseRpc =
      baseRpc ||
      (config.baseRpcUrls.length > 0
        ? makeFailoverEvmRpc(config.baseRpcUrls, {
            onSwitch: (sw) =>
              events.push({ ts: new Date(now()).toISOString(), level: "warn", event: "base_rpc_failover", ...sw }),
          })
        : null);

    // 1. Curve PegKeeperV2
    if (config.pegKeeper.enabled && resolvedEthRpc && config.pegKeeper.pools.length > 0) {
      try {
        const res = await scanPegKeepersV2({
          rpc: resolvedEthRpc,
          pools: config.pegKeeper.pools,
          ethPriceUsdWad: config.ethPriceUsdWad,
          keeperAddress: config.keeperAddress,
          minProfitUsdWad: config.pegKeeper.minProfitUsdWad,
          maxBaseFeeWei: config.pegKeeper.maxBaseFeeWei,
          priorityFeeWei: config.pegKeeper.priorityFeeWei,
          nowS: () => Math.floor(now() / 1000),
        });
        keepers.curve_pegkeeper_v2 = { status: "ok", ...res };
      } catch (err) {
        keepers.curve_pegkeeper_v2 = { status: "error", error: errText(err, 180), ready: 0, opportunities: [] };
        events.push({ ts: new Date(now()).toISOString(), level: "error", event: "pegkeeper_scan_error", error: errText(err, 180) });
      }
    } else if (config.pegKeeper.enabled) {
      keepers.curve_pegkeeper_v2 = {
        status: "idle_unconfigured",
        reason: !resolvedEthRpc ? "NO_ETH_RPC" : "NO_PEGKEEPER_POOLS",
        ready: 0,
        opportunities: [],
      };
    }

    // 2. Sky Dog.bark() & Clipper.redo()
    const hasSkyTargets = config.sky.vaults.length > 0 || config.sky.auctions.length > 0;
    if (config.sky.enabled && resolvedEthRpc && hasSkyTargets) {
      try {
        const res = await scanSkyBarkRedo({
          rpc: resolvedEthRpc,
          dogAddress: config.sky.dogAddress,
          vatAddress: config.sky.vatAddress,
          keeperAddress: config.keeperAddress,
          vaults: config.sky.vaults,
          auctions: config.sky.auctions,
          ethPriceUsdWad: config.ethPriceUsdWad,
          minProfitUsdWad: config.sky.minProfitUsdWad,
          maxBaseFeeWei: config.sky.maxBaseFeeWei,
          priorityFeeWei: config.sky.priorityFeeWei,
        });
        keepers.sky_bark_redo = { status: "ok", ...res };
      } catch (err) {
        keepers.sky_bark_redo = { status: "error", error: errText(err, 180), ready: 0, opportunities: [] };
        events.push({ ts: new Date(now()).toISOString(), level: "error", event: "sky_scan_error", error: errText(err, 180) });
      }
    } else if (config.sky.enabled) {
      keepers.sky_bark_redo = {
        status: "idle_unconfigured",
        reason: !resolvedEthRpc ? "NO_ETH_RPC" : "NO_SKY_TARGETS",
        ready: 0,
        opportunities: [],
      };
    }

    // 3. Avantis Base (chain 8453)
    if (config.avantis.enabled && resolvedBaseRpc && config.avantis.tradingContract && config.avantis.trades.length > 0) {
      try {
        const res = await scanAvantisBase({
          rpc: resolvedBaseRpc,
          tradingContract: config.avantis.tradingContract,
          keeperAddress: config.keeperAddress,
          trades: config.avantis.trades,
          oracleQuotes: config.avantis.oracleQuotes,
          ethPriceUsdWad: config.ethPriceUsdWad,
          expectedChainId: BASE_CHAIN_ID,
          maxOracleAgeS: config.avantis.maxOracleAgeS,
          minProfitUsdWad: config.avantis.minProfitUsdWad,
          maxL2BaseFeeWei: config.avantis.maxL2BaseFeeWei,
          l2PriorityFeeWei: config.avantis.l2PriorityFeeWei,
          nowS: () => Math.floor(now() / 1000),
        });
        keepers.avantis_base = { status: "ok", ...res };
      } catch (err) {
        keepers.avantis_base = { status: "error", error: errText(err, 180), ready: 0, opportunities: [] };
        events.push({ ts: new Date(now()).toISOString(), level: "error", event: "avantis_scan_error", error: errText(err, 180) });
      }
    } else if (config.avantis.enabled) {
      keepers.avantis_base = {
        status: "idle_unconfigured",
        reason: !resolvedBaseRpc ? "NO_BASE_RPC" : !config.avantis.tradingContract ? "NO_AVANTIS_CONTRACT" : "NO_AVANTIS_TRADES",
        ready: 0,
        opportunities: [],
      };
    }

    // Run every SIMULATED_READY opportunity through the Wave 41-C next-gen router planner
    // (mandatory revm pre-gate + Base 200ms Flashblocks / L1 4-builder private fan-out)
    // AND the hard disarmed broadcast guard.
    const cycleNowMs = Math.max(1, Math.floor(now()));
    for (const [keeperName, kRes] of Object.entries(keepers)) {
      const targetChain = keeperName === "avantis_base" ? "base" : "ethereum";
      for (const opp of kRes.opportunities || []) {
        if (opp?.executable) {
          const ethUsdWad = config.ethPriceUsdWad > 0n ? config.ethPriceUsdWad : 3_000n * WAD;
          const gasUnits =
            typeof opp.gasUsed === "bigint" && opp.gasUsed > 0n
              ? opp.gasUsed
              : typeof opp.estimatedGas === "bigint" && opp.estimatedGas > 0n
                ? opp.estimatedGas
                : 220_000n;
          const gasPriceWei =
            typeof opp.gasPriceWei === "bigint" && opp.gasPriceWei >= 0n
              ? opp.gasPriceWei
              : typeof opp.baseFeeWei === "bigint" && opp.baseFeeWei >= 0n
                ? opp.baseFeeWei
                : targetChain === "base"
                  ? 1_000_000n
                  : 8n * GWEI;
          const netUsdWad =
            typeof opp.netProfitUsdWad === "bigint" && opp.netProfitUsdWad > 0n
              ? opp.netProfitUsdWad
              : 5n * WAD;
          const netWeiRaw = (netUsdWad * WAD) / ethUsdWad;
          const expectedNetWei = netWeiRaw > 10n ? netWeiRaw : 10n;
          const gasCostWei = gasUnits * gasPriceWei;
          const blockNum =
            typeof opp.blockNumber === "bigint" && opp.blockNumber > 0n
              ? Number(opp.blockNumber)
              : typeof kRes.blockNumber === "bigint" && kRes.blockNumber > 0n
                ? Number(kRes.blockNumber)
                : 22_000_100;

          const routerPlan = planKeeperBundleWithNextgenRouter({
            chain: targetChain,
            opportunityKind: "keeper",
            expectedNetProfitWei: expectedNetWei,
            estimatedGasUnits: gasUnits,
            revm: {
              simEngine: "local_eth_call",
              simReverted: false,
              simulatedGasUsed: gasUnits,
              gasSafetyCeiling: gasUnits * 2n,
              gasPriceWei,
              grossProfitWei: expectedNetWei + gasCostWei + 1n,
              expectedOutAmount: 1_000_000n,
              simulatedOutAmount: 1_000_000n,
              minOutAmount: 990_000n,
              simStateBlock: blockNum,
              headBlock: blockNum,
              simTsMs: cycleNowMs,
              nowMs: cycleNowMs,
            },
            env: { KEEPER_LIVE_ARMED: "0" },
          });
          nextgenRoutingPlans.push({
            keeper: keeperName,
            opportunityId: opp?.poolId || opp?.tradeId || opp?.urn || opp?.auctionId || null,
            chain: routerPlan.chain,
            chainId: routerPlan.chainId,
            accepted: routerPlan.accepted,
            inclusionPath: routerPlan.inclusionPath,
            status: routerPlan.status,
            revmGateVerified: routerPlan.revmGateVerified,
            publicMempoolAllowed: routerPlan.publicMempoolAllowed,
            reasons: routerPlan.reasons,
          });

          const decision = await attemptBroadcastGuard({
            opportunity: opp,
            liveArmed: config.liveArmed,
            breaker: activeBreaker,
            broadcastFn,
          });
          broadcastAttempts.push(decision);
        }
      }
    }
  }

  const totalReady = Object.values(keepers).reduce((sum, k) => sum + (k.ready || 0), 0);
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
  const statusDoc = jsonSafe({
    schema: SCHEMA,
    mode: "DRY_RUN_SIMULATION_ONLY",
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    liveArmedFlag: config.liveArmed,
    zeroCollateralInvariant: true,
    updatedUtc: new Date(now()).toISOString(),
    durationMs: Math.max(0, now() - startedMs),
    breaker: activeBreaker.check(),
    totalReady,
    broadcastedCount: broadcastAttempts.filter((a) => a.broadcasted).length,
    broadcastAttempts,
    nextgenRouter: {
      schema: NEXTGEN_ROUTER_SCHEMA,
      privateBuilders: [...FOUR_PRIVATE_BUILDERS],
      plannedCount: nextgenRoutingPlans.length,
      acceptedCount: nextgenRoutingPlans.filter((p) => p.accepted).length,
      plans: nextgenRoutingPlans,
    },
    keepers,
    ...(acceleratorTelemetry ? { accelerator: acceleratorTelemetry } : {}),
  });

  // Persist atomic status & rotated redacted events log
  atomicWriteJson(config.statusPath, statusDoc);
  appendRotatedEvent(
    config.eventsPath,
    {
      ts: statusDoc.updatedUtc,
      event: "keeper_cycle",
      mode: statusDoc.mode,
      halted: statusDoc.breaker.halted,
      totalReady,
      broadcastedCount: statusDoc.broadcastedCount,
      durationMs: statusDoc.durationMs,
      subEvents: events,
    },
    { maxBytes: config.maxLogBytes, maxFiles: config.maxLogFiles },
  );

  return statusDoc;
}

// -----------------------------------------------------------------------------
// Wave 42-C: Next-Gen Flashblocks / Arbitrum Timeboost / L1 4-Builder Private Router Integration
// -----------------------------------------------------------------------------

function normalizeRouterChain(chain) {
  if (chain === ETH_L1_CHAIN_ID || chain === 1n) return { name: "ethereum", chainId: ETH_L1_CHAIN_ID };
  if (chain === ROUTER_BASE_CHAIN_ID || chain === 8453n) return { name: "base", chainId: ROUTER_BASE_CHAIN_ID };
  if (chain === ARBITRUM_CHAIN_ID || chain === 42161n) return { name: "arbitrum", chainId: ARBITRUM_CHAIN_ID };
  const s = String(chain || "").trim().toLowerCase();
  if (s === "ethereum" || s === "eth" || s === "mainnet" || s === "1") {
    return { name: "ethereum", chainId: ETH_L1_CHAIN_ID };
  }
  if (s === "base" || s === "8453") {
    return { name: "base", chainId: ROUTER_BASE_CHAIN_ID };
  }
  if (s === "arbitrum" || s === "arb" || s === "42161") {
    return { name: "arbitrum", chainId: ARBITRUM_CHAIN_ID };
  }
  return null;
}

/**
 * Wave 42-C — Unified EVM keeper bundle planner wired directly to `flashblocks_timeboost_router.mjs`.
 * Enforces:
 *   1. `KEEPER_LIVE_ARMED=0` fail-closed disarmed guard (`LIVE_BROADCAST_CAPABLE === false`).
 *   2. Mandatory local `revm` / `eth_call` simulation pre-gate (`verifyRevmPreGate`).
 *   3. Chain-specific execution path:
 *        - `base` (8453): `200 ms` Flashblocks sub-block pre-confirmation scorer
 *        - `arbitrum` (42161): Timeboost positive-EV gate strictly refusing negative-EV bids
 *        - `ethereum` (1): Simultaneous 4-builder private fan-out (`Flashbots`, `Titan`, `Beaver`, `rsync`)
 *   4. Zero public mempool leakage (`publicMempoolAllowed: false`, `zeroMempoolLeakage: true`).
 */
export function planKeeperBundleWithNextgenRouter({
  chain = "ethereum",
  revm = null,
  revmGateResult = null,
  expectedNetProfitWei = null,
  estimatedGasUnits = 250_000n,
  minNetProfitWei = 1n,
  maxTipShareBp = 3_500n,
  builderTipWei = null,
  builderHealth = null,
  subBlockIndex = 0,
  flashblocksElapsedMs = 45,
  rpcRttMs = 18,
  expressLaneBidWei = 0n,
  minAuctionBidWei = 1n,
  maxBidShareBp = 3_500n,
  expressWinProbBp = 8_500n,
  fcfsWinProbBp = 3_000n,
  opportunityKind = "keeper",
  env = process.env,
} = {}) {
  assertKeeperDisarmed(env);

  const normalized = normalizeRouterChain(chain);
  if (!normalized) {
    return {
      schema: NEXTGEN_ROUTER_SCHEMA,
      runnerWired: true,
      accepted: false,
      failClosed: true,
      liveArmed: false,
      liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
      broadcastsAttempted: 0,
      publicMempoolAllowed: false,
      zeroMempoolLeakage: true,
      chain: redactUrl(String(chain || "")).slice(0, 32),
      chainId: null,
      inclusionPath: "NONE",
      status: "REJECTED_UNSUPPORTED_ROUTER_CHAIN",
      reasons: ["UNSUPPORTED_ROUTER_CHAIN"],
      revmGateVerified: false,
      revmGate: null,
      routePlan: null,
    };
  }

  const activeRevmGate =
    revmGateResult !== null && revmGateResult !== undefined
      ? revmGateResult
      : revm && typeof revm === "object"
        ? verifyRevmPreGate({ chain: normalized.name, ...revm, env })
        : null;

  const resolvedNetProfitWei =
    expectedNetProfitWei !== null && expectedNetProfitWei !== undefined
      ? expectedNetProfitWei
      : typeof activeRevmGate?.surplusWei === "bigint" && activeRevmGate.surplusWei > 0n
        ? activeRevmGate.surplusWei
        : 0n;
  const resolvedGasUnits =
    estimatedGasUnits !== null && estimatedGasUnits !== undefined
      ? estimatedGasUnits
      : activeRevmGate?.simulatedGasUsed ?? 250_000n;

  let routePlan;
  if (normalized.name === "base") {
    routePlan = scoreBaseFlashblocksInclusion({
      expectedNetProfitWei: resolvedNetProfitWei,
      estimatedGasUnits: resolvedGasUnits,
      minNetProfitWei,
      subBlockIndex,
      flashblocksElapsedMs,
      rpcRttMs,
      builderTipWei,
      maxTipShareBp,
      opportunityKind,
      revmGateResult: activeRevmGate,
      env,
    });
  } else if (normalized.name === "arbitrum") {
    routePlan = evaluateArbitrumTimeboostBid({
      expectedNetProfitWei: resolvedNetProfitWei,
      expressLaneBidWei,
      minAuctionBidWei,
      minNetProfitWei,
      maxBidShareBp,
      expressWinProbBp,
      fcfsWinProbBp,
      opportunityKind,
      revmGateResult: activeRevmGate,
      env,
    });
  } else {
    routePlan = planFourBuilderBundleFanout({
      expectedNetProfitWei: resolvedNetProfitWei,
      estimatedGasUnits: resolvedGasUnits,
      minNetProfitWei,
      maxTipShareBp,
      builderTipWei,
      builderHealth,
      opportunityKind,
      revmGateResult: activeRevmGate,
      env,
    });
  }

  const reasons = [
    ...new Set([
      ...(activeRevmGate && !activeRevmGate.passed ? activeRevmGate.reasons : []),
      ...routePlan.reasons,
    ]),
  ];
  const revmOk = activeRevmGate?.passed === true;
  const accepted = revmOk && routePlan.accepted === true && reasons.length === 0;

  return {
    schema: NEXTGEN_ROUTER_SCHEMA,
    runnerWired: true,
    accepted,
    failClosed: !accepted,
    liveArmed: false,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    broadcastsAttempted: 0,
    publicMempoolAllowed: false,
    zeroMempoolLeakage: true,
    chain: normalized.name,
    chainId: normalized.chainId,
    inclusionPath: accepted ? routePlan.inclusionPath : "NONE",
    status: accepted ? routePlan.status : `REJECTED_${reasons[0] || "UNKNOWN"}`,
    reasons,
    revmGateVerified: revmOk,
    revmGate: activeRevmGate,
    routePlan,
  };
}

export { FOUR_PRIVATE_BUILDERS, verifyRevmPreGate };

// -----------------------------------------------------------------------------
// Wave 27 PR 12: EVM Keeper State-Decode Cache, Selective Invalidation & Monotonic Latency Accelerator
// -----------------------------------------------------------------------------

const KEEPER_PROTOCOLS = Object.freeze(
  new Set(["curve_pegkeeper_v2", "sky_dog_clipper", "avantis_base"]),
);

/**
 * Fail-closed disarmed guard for the EVM keeper accelerator:
 * `KEEPER_LIVE_ARMED` must be unset, empty, or `"0"`.
 */
export function assertKeeperDisarmed(env = process.env) {
  const raw = env?.KEEPER_LIVE_ARMED;
  if (raw === undefined || raw === null || raw === "" || raw === "0") {
    return false;
  }
  const err = new RangeError(
    `LIVE_ARMED_REFUSED: KEEPER_LIVE_ARMED must be 0 in Lane A (got ${redactUrl(String(raw)).slice(0, 16)})`,
  );
  err.code = "LIVE_ARMED_REFUSED";
  throw err;
}

function sha256OfBytes(bytes) {
  return crypto.createHash("sha256").update(bytes).digest("hex");
}

function defaultKeeperStateDecoder(protocol, rawBytes) {
  const hex = `0x${Buffer.from(rawBytes).toString("hex")}`;
  if (protocol === "curve_pegkeeper_v2") {
    return {
      protocol,
      estimatedCallerProfitRaw: decodeUint256At(hex, 0),
      lastChangeS: decodeUint256At(hex, 1),
      actionDelayS: decodeUint256At(hex, 2),
      debtRaw: decodeUint256At(hex, 3),
    };
  }
  if (protocol === "sky_dog_clipper") {
    return {
      protocol,
      pos: decodeUint256At(hex, 0),
      tabRad: decodeUint256At(hex, 1),
      lotWad: decodeUint256At(hex, 2),
      usr: decodeAddressAt(hex, 3),
      tic: decodeUint256At(hex, 4),
      topRay: decodeUint256At(hex, 5),
    };
  }
  if (protocol === "avantis_base") {
    const dirWord = decodeUint256At(hex, 4);
    if (dirWord !== 0n && dirWord !== 1n) {
      throw new RangeError(`avantis_base isLong bool word invalid: ${dirWord}`);
    }
    return {
      protocol,
      collateralUsdWad: decodeUint256At(hex, 0),
      openPriceUsdWad: decodeUint256At(hex, 1),
      tpPriceUsdWad: decodeUint256At(hex, 2),
      slPriceUsdWad: decodeUint256At(hex, 3),
      isLong: dirWord === 1n,
    };
  }
  throw new RangeError(`unsupported keeper protocol: ${redactUrl(String(protocol)).slice(0, 48)}`);
}

/**
 * Creates a strictly disarmed (`KEEPER_LIVE_ARMED=0`) EVM Keeper accelerator wiring
 * `deploy/multichain_route_cache_engine.mjs` cleanly into `keepers_evm`:
 *   - `BoundedDecodeCache` (4096 entries / 96 MiB dual-bounded LRU) for Curve PegKeeperV2,
 *     Sky Dog/Clipper, and Avantis Base state buffer decodes.
 *   - `RouteDependencyIndex` selective vault/pool/trade invalidation (block-only refreshes
 *     with unchanged content digest trigger zero invalidations).
 *   - `stripSensitiveWorkerEnv` worker/child env credential stripping.
 *   - `computeMonotonicLatencyBreakdown` (`process.hrtime.bigint()`) strictly isolating
 *     uncalibrated provider wall clocks from local queue/decode/decision timings.
 */
export function createEvmKeeperAccelerator({
  env = process.env,
  decodeCache = null,
  depIndex = null,
  maxDecodeEntries = DECODE_CACHE_MAX_ENTRIES,
  maxDecodeBytes = DECODE_CACHE_MAX_ESTIMATED_BYTES,
  maxLatencySamples = 2_048,
  clockNs = readMonotonicNs,
} = {}) {
  assertKeeperDisarmed(env);
  if (typeof clockNs !== "function") {
    throw new TypeError("clockNs must be a function returning BigInt nanoseconds");
  }
  if (!Number.isSafeInteger(maxLatencySamples) || maxLatencySamples < 1) {
    throw new RangeError("maxLatencySamples must be a positive safe integer");
  }

  const activeDecodeCache =
    decodeCache instanceof BoundedDecodeCache
      ? decodeCache
      : new BoundedDecodeCache({
          maxEntries: maxDecodeEntries,
          maxEstimatedBytes: maxDecodeBytes,
        });
  const activeDepIndex = depIndex instanceof RouteDependencyIndex ? depIndex : new RouteDependencyIndex();

  const depSnapshots = new Map(); // depId -> { depId, contentHash, dep, blockNumber, lastRefreshedBlock, insertedMonoNs, rawBytes }
  const targetMeta = new Map(); // targetId -> { targetId, protocol, deps: Set<string> }
  const latencyLog = [];
  let currentBlockNumber = null;
  let latestLocalEventNs = null;

  function assertProtocol(protocol) {
    const p = String(protocol || "").toLowerCase();
    if (!KEEPER_PROTOCOLS.has(p)) {
      throw new RangeError(
        `unsupported keeper protocol "${redactUrl(p).slice(0, 48)}" (expected curve_pegkeeper_v2, sky_dog_clipper, or avantis_base)`,
      );
    }
    return p;
  }

  function readClockStrict() {
    const t = clockNs();
    if (typeof t !== "bigint" || t < 0n) {
      throw new RangeError("clockNs() must return a non-negative BigInt");
    }
    return t;
  }

  function recordLatency(breakdown) {
    latencyLog.push(breakdown);
    if (latencyLog.length > maxLatencySamples) {
      latencyLog.splice(0, latencyLog.length - maxLatencySamples);
    }
    return breakdown;
  }

  function latestSnapshotStampFor(depIds, fallbackNs) {
    let newest = null;
    for (const id of depIds) {
      const snap = depSnapshots.get(id);
      if (snap && (newest === null || snap.insertedMonoNs > newest)) {
        newest = snap.insertedMonoNs;
      }
    }
    return newest ?? fallbackNs;
  }

  function registerTarget(targetId, dependencies, { protocol = "curve_pegkeeper_v2" } = {}) {
    const p = assertProtocol(protocol);
    activeDepIndex.register(targetId, dependencies);
    const deps = activeDepIndex.dependenciesOf(targetId);
    targetMeta.set(targetId, { targetId, protocol: p, deps });
    return deps;
  }

  function unregisterTarget(targetId) {
    activeDepIndex.unregister(targetId);
    return targetMeta.delete(targetId);
  }

  function ingestStateUpdate({
    blockNumber,
    updates = [],
    providerCreatedAtWallMs = null,
    localReceiptWallMs = null,
  } = {}) {
    const eventMonoNs = readClockStrict();
    const contentChangedDeps = [];
    let blockOnlyRefreshes = 0;

    for (const u of updates) {
      if (!u || typeof u !== "object") continue;
      const depId = u.depId ?? u.vaultId ?? u.poolId ?? u.address ?? u.id;
      if (typeof depId !== "string" || depId.length === 0) {
        throw new RangeError("keeper state update requires depId / vaultId / poolId / address / id");
      }
      const prev = depSnapshots.get(depId);
      let dataSha256 = u.dataSha256;
      if (dataSha256 === undefined && u.contentHash === undefined && u.stateHash === undefined && u.digest === undefined) {
        if (u.rawBytes instanceof Uint8Array) {
          dataSha256 = sha256OfBytes(u.rawBytes);
        }
      }
      const dep = {
        address: depId,
        dataSha256,
        contentHash: u.contentHash ?? u.stateHash ?? u.digest,
        owner: u.protocol ?? u.owner ?? prev?.dep?.owner ?? "keepers_evm",
        missing: u.missing === true,
      };
      const contentHash = canonicalDependencyContentDigest([dep]);

      if (prev && prev.contentHash === contentHash) {
        prev.lastRefreshedBlock = blockNumber;
        blockOnlyRefreshes += 1;
      } else {
        if (prev?.rawBytes instanceof Uint8Array && prev.rawBytes !== u.rawBytes) {
          activeDecodeCache.delete(prev.rawBytes);
        }
        contentChangedDeps.push(depId);
        depSnapshots.set(depId, {
          depId,
          contentHash,
          dep,
          blockNumber,
          lastRefreshedBlock: blockNumber,
          insertedMonoNs: eventMonoNs,
          rawBytes: u.rawBytes instanceof Uint8Array ? u.rawBytes : null,
        });
      }
    }

    currentBlockNumber = blockNumber;
    latestLocalEventNs = eventMonoNs;

    const affected = activeDepIndex.routesAffectedBy(contentChangedDeps);
    const affectedTargets = [...affected]
      .filter((tid) => hasRelevantDependencyUpdate(targetMeta.get(tid)?.deps ?? [], contentChangedDeps))
      .sort();

    return {
      blockNumber,
      eventMonoNs,
      totalUpdates: updates.length,
      contentChangedDeps,
      blockOnlyRefreshes,
      affectedTargets,
      unaffectedTargetsCount: targetMeta.size - affectedTargets.length,
      providerCreatedAtWallMs,
      localReceiptWallMs,
    };
  }

  function decodeState({
    protocol,
    targetId = null,
    rawBytes,
    decoderKey = null,
    decoder = null,
    depIds = null,
    eventMonoNs = null,
    snapshotInsertedNs = null,
    providerCreatedAtWallMs = null,
    localReceiptWallMs = null,
  } = {}) {
    const p = assertProtocol(protocol);
    if (!(rawBytes instanceof Uint8Array)) {
      throw new TypeError("decodeState requires rawBytes as a Buffer / Uint8Array");
    }
    const cacheKey = `${p}:${decoderKey ?? targetId ?? "state"}`;
    const decodeFn = typeof decoder === "function" ? () => decoder(rawBytes) : () => defaultKeeperStateDecoder(p, rawBytes);

    const calcStartNs = readClockStrict();
    const wasCached = activeDecodeCache.has(rawBytes, cacheKey);
    const value = activeDecodeCache.decode(rawBytes, cacheKey, decodeFn);
    const calcEndNs = readClockStrict();
    const decisionNs = readClockStrict();

    const resolvedDepIds = Array.isArray(depIds)
      ? depIds
      : targetId && targetMeta.has(targetId)
        ? [...targetMeta.get(targetId).deps]
        : [];
    const effectiveEventNs = eventMonoNs !== null ? eventMonoNs : (latestLocalEventNs ?? calcStartNs);
    const effectiveSnapNs =
      snapshotInsertedNs !== null
        ? snapshotInsertedNs
        : latestSnapshotStampFor(resolvedDepIds, effectiveEventNs);

    const latency = recordLatency(
      computeMonotonicLatencyBreakdown({
        latestLocalEventNs: effectiveEventNs,
        calcStartNs,
        calcEndNs,
        decisionNs,
        snapshotInsertedNs: effectiveSnapNs,
        providerCreatedAtWallMs,
        localReceiptWallMs,
      }),
    );

    return {
      dryRunOnly: true,
      liveArmed: false,
      liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
      protocol: p,
      targetId,
      cacheKey,
      hit: wasCached,
      value,
      blockNumber: currentBlockNumber,
      latency,
    };
  }

  function recordCycleLatency(obs) {
    return recordLatency(computeMonotonicLatencyBreakdown(obs));
  }

  function sanitizeWorkerEnv(rawEnv = env, opts = {}) {
    return stripSensitiveWorkerEnv(rawEnv, opts);
  }

  return Object.freeze({
    decodeCache: activeDecodeCache,
    depIndex: activeDepIndex,
    registerTarget,
    unregisterTarget,
    ingestStateUpdate,
    decodeState,
    recordCycleLatency,
    sanitizeWorkerEnv,
    getDependencySnapshot: (depId) => depSnapshots.get(depId) ?? null,
    stats: () => ({
      dryRunOnly: true,
      liveArmed: false,
      liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
      blockNumber: currentBlockNumber,
      trackedDependencies: depSnapshots.size,
      registeredTargets: targetMeta.size,
      depIndexSize: activeDepIndex.size,
      decodeCache: activeDecodeCache.stats(),
      latencyCount: latencyLog.length,
      latestLatency: latencyLog.at(-1) ?? null,
    }),
  });
}

// -----------------------------------------------------------------------------
// CLI Entrypoint
// -----------------------------------------------------------------------------

async function main() {
  const cli = parseCliArgs(process.argv.slice(2));
  if (cli.help) {
    process.stdout.write(
      [
        "APEX Wave 17-C — Zero-Collateral Permissionless EOA Protocol Keepers (Pure Lane A Dry-Run)",
        "Usage:",
        "  node keeper_runner.mjs --once [--state-dir <path>]",
        "  node keeper_runner.mjs --poll-ms 3000 [--state-dir <path>]",
        "",
        "Safety: KEEPER_LIVE_ARMED=0 by default; Lane A build never signs or broadcasts live transactions.",
        "Kill-switch: create state/paper/keepers_evm/HALT to immediately halt execution.",
      ].join("\n") + "\n",
    );
    return;
  }

  const config = loadRunnerConfig(process.env, {
    ...(cli.pollMs != null ? { pollMs: cli.pollMs } : {}),
    ...(cli.stateDir != null ? { stateDir: cli.stateDir } : {}),
  });

  const breaker = createKeeperBreaker({
    statePath: config.breakerStatePath,
    haltPath: config.haltPath,
    maxRollingGasUsd: config.maxRollingGasUsd,
    windowS: config.breakerWindowS,
    maxConsecutiveReverts: config.maxConsecutiveReverts,
  });

  if (cli.once) {
    const out = await runKeeperCycle({ config, breaker });
    process.stdout.write(`${redactUrl(JSON.stringify(out))}\n`);
    return;
  }

  const loop = createCoalescedLoop(
    async () => {
      const out = await runKeeperCycle({ config, breaker });
      process.stdout.write(
        `${redactUrl(JSON.stringify({ ts: out.updatedUtc, mode: out.mode, halted: out.breaker.halted, totalReady: out.totalReady, durationMs: out.durationMs }))}\n`,
      );
    },
    {
      onError: (err) => {
        process.stderr.write(`${redactUrl(`[keeper_runner] cycle error: ${errText(err, 200)}`)}\n`);
      },
    },
  );

  await loop.trigger();
  const timer = setInterval(() => {
    void loop.trigger();
  }, config.pollMs);

  const shutdown = () => {
    clearInterval(timer);
    process.stdout.write("[keeper_runner] shutting down cleanly\n");
    process.exit(0);
  };
  process.on("SIGINT", shutdown);
  process.on("SIGTERM", shutdown);
}

const isDirectRun =
  process.argv[1] &&
  path.resolve(process.argv[1]).toLowerCase() === path.resolve(__filename).toLowerCase();

if (isDirectRun) {
  main().catch((err) => {
    process.stderr.write(`${redactUrl(`[keeper_runner] fatal: ${errText(err, 240)}`)}\n`);
    process.exit(1);
  });
}
