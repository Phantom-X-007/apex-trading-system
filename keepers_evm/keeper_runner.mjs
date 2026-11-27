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

import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import {
  GWEI,
  ZERO_ADDRESS,
  atomicWriteJson,
  createKeeperBreaker,
  errText,
  makeFailoverEvmRpc,
  parseDecimalToBigInt,
  redactUrl,
} from "./evm_rpc.mjs";
import { scanPegKeepersV2 } from "./pegkeeper_v2.mjs";
import { scanSkyBarkRedo } from "./sky_bark_redo.mjs";
import { BASE_CHAIN_ID, scanAvantisBase } from "./avantis_base_keeper.mjs";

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
  now = () => Date.now(),
} = {}) {
  const startedMs = now();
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

    // Run every SIMULATED_READY opportunity through the hard disarmed broadcast guard
    for (const kRes of Object.values(keepers)) {
      for (const opp of kRes.opportunities || []) {
        if (opp?.executable) {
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
    keepers,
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
