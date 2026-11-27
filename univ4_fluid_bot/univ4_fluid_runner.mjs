#!/usr/bin/env node
/**
 * APEX Wave 18-A — Unified Coalesced Dry-Run Runner for Uniswap V4 Singleton Flash-Accounting,
 * Fluid DEX / Vault Liquidation, and RedStone Atom OEV Bid Calibration (Pure Lane A).
 *
 * Security & Lane A Guarantees:
 *   - Strictly DISARMED by default (`UNIV4_FLUID_LIVE_ARMED=0`). Any set value !== "0" exits
 *     non-zero immediately (fail-closed) before any RPC call or disk write.
 *   - ZERO private key reads, ZERO signing, ZERO transaction broadcasting
 *     (`LIVE_BROADCAST_CAPABLE === false`, read-only JSON-RPC allowlist).
 *   - Enforces HALT file (`state/paper/univ4_fluid_bot/HALT`) and atomic persisted rolling
 *     revert-gas circuit breaker (`state/paper/univ4_fluid_bot/breaker_state.json`).
 *   - Writes atomic `state/paper/univ4_fluid_bot/keeper_status.json` and size-rotated
 *     `state/paper/univ4_fluid_bot/events.jsonl` with every line scrubbed via `redactUrl()`.
 *
 * Usage:
 *   node univ4_fluid_runner.mjs --once
 *   node univ4_fluid_runner.mjs --once --sample
 *   node univ4_fluid_runner.mjs --poll-ms 3000
 */

import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import {
  DEFAULT_STATE_DIR,
  GWEI,
  LIVE_BROADCAST_CAPABLE,
  LiveArmViolationError,
  WAD,
  atomicWriteJson,
  createSafetyBreaker,
  enforceDisarmedMode,
  errText,
  makeFailoverReadOnlyRpc,
  parseDecimalToBigInt,
  redactUrl,
  serializeJsonSafe,
} from "./rpc_safety.mjs";
import { LP_FEE_DYNAMIC_FLAG, scanUniV4Opportunities } from "./univ4_scanner.mjs";
import { FLUID_VAULT_SMART_BOTH, scanFluidOpportunities } from "./fluid_dex_scanner.mjs";
import { scanOevAuctions } from "./oev_bid_engine.mjs";

const __filename = fileURLToPath(import.meta.url);
export const SCHEMA = "APEX_UNIV4_FLUID_STATUS_V1";

// -----------------------------------------------------------------------------
// Coalesced Non-Overlapping Loop & Size-Rotated Redacted Event Logger
// -----------------------------------------------------------------------------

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
 * Append a redacted JSONL event line, rotating `events.jsonl` -> `events.jsonl.1`..`.N`
 * when file size reaches `maxBytes`.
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
    // best-effort rotation; still append safely
  }
  const safeLine = redactUrl(serializeJsonSafe(record, 0));
  fs.appendFileSync(eventsPath, `${safeLine}\n`, "utf8");
}

// -----------------------------------------------------------------------------
// Single Choke-Point Dry-Run Execution Guard (NEVER Broadcasts in Lane A)
// -----------------------------------------------------------------------------

export async function attemptExecutionGuard({
  opportunity = null,
  env = process.env,
  breaker = null,
  submitFn = null,
} = {}) {
  // Enforce UNIV4_FLUID_LIVE_ARMED=0 first (throws LiveArmViolationError if !== "0")
  enforceDisarmedMode(env);

  if (breaker) {
    const b = breaker.check();
    if (!b.ok) {
      return {
        executed: false,
        dryRunOnly: true,
        reason: `BREAKER_HALTED: ${b.reason}`,
        opportunityId: opportunity?.opportunityId || opportunity?.auctionId || null,
      };
    }
  }

  if (!LIVE_BROADCAST_CAPABLE || typeof submitFn !== "function") {
    return {
      executed: false,
      dryRunOnly: true,
      reason: "DISARMED_DRY_RUN_ONLY",
      opportunityId: opportunity?.opportunityId || opportunity?.auctionId || null,
    };
  }

  // Unreachable while LIVE_BROADCAST_CAPABLE === false
  return {
    executed: false,
    dryRunOnly: true,
    reason: "DISARMED_DRY_RUN_ONLY",
    opportunityId: opportunity?.opportunityId || opportunity?.auctionId || null,
  };
}

// -----------------------------------------------------------------------------
// Deterministic Offline Sample Fixture (for `--once --sample` dry-run checks)
// -----------------------------------------------------------------------------

export function buildSampleOpportunities(nowMs = Date.now()) {
  const ts = BigInt(Math.floor(nowMs));
  return {
    univ4Opportunities: [
      {
        opportunityId: "sample-univ4-v4hook-3hop",
        chain: "base",
        settlementToken: "USDC",
        settlementTokenPriceUsdMicros: 1_000_000n,
        maxFlashAmountWad: 100_000n * WAD,
        baseFeePerGasWei: GWEI / 20n, // 0.05 gwei
        priorityFeePerGasWei: GWEI / 100n,
        nativePriceUsdMicros: 3_000_000_000n,
        l1DataFeeUsdMicros: 50_000n,
        timestampMs: ts,
        hops: [
          {
            hopId: "hop-v4-usdc-weth",
            poolId: "v4-base-usdc-weth-dyn",
            venue: "univ4",
            tokenIn: "USDC",
            tokenOut: "WETH",
            spotPriceWad: (WAD * 1000n) / 3_000_000n, // 1/3000 WETH per USDC
            poolLiquidityInWad: 5_000_000n * WAD,
            poolKeyFee: LP_FEE_DYNAMIC_FLAG,
            beforeSwapFeePpm: 300n,
            neighborStaticFeePpm: 500n,
            volatilitySpikeAgeBlocks: 12n,
            decayHalfLifeBlocks: 6n,
            peakFeePpm: 1500n,
            floorFeePpm: 200n,
          },
          {
            hopId: "hop-v4-weth-usdc",
            poolId: "v4-base-weth-usdc-static",
            venue: "univ4",
            tokenIn: "WETH",
            tokenOut: "USDC",
            spotPriceWad: 3_018n * WAD, // +60 bps gross spread
            poolLiquidityInWad: 1_800n * WAD,
            baseLpFeePpm: 500n,
          },
        ],
      },
    ],
    fluidDexSpreads: [
      {
        opportunityId: "sample-fluid-smart-dex-arb",
        chain: "arbitrum",
        fluidPoolId: "fluid-arb-weth-usdc-smart",
        poolType: FLUID_VAULT_SMART_BOTH,
        neighborVenue: "univ4",
        token0: "WETH",
        token1: "USDC",
        smartColReserve0UsdMicros: 3_000_000_000_000n, // $3M
        smartColReserve1UsdMicros: 3_000_000_000_000n,
        smartDebtReserve0UsdMicros: 2_000_000_000_000n, // $2M
        smartDebtReserve1UsdMicros: 2_000_000_000_000n,
        neighborDepthUsdMicros: 4_000_000_000_000n, // $4M
        fluidPriceWad: 3_000n * WAD,
        neighborPriceWad: 3_015n * WAD, // +50 bps
        fluidFeePpm: 500n,
        smartRebatePpm: 300n, // 2 bps effective Fluid fee
        neighborFeePpm: 500n,
        flashLoanFeePpm: 0n,
        maxFlashLoanUsdMicros: 150_000_000_000n, // $150k
        baseFeePerGasWei: GWEI / 10n,
        priorityFeePerGasWei: 0n,
        nativePriceUsdMicros: 3_000_000_000n,
        timestampMs: ts,
      },
    ],
    fluidVaultLiquidations: [
      {
        opportunityId: "sample-fluid-arb-tick-batch",
        chain: "arbitrum",
        vaultId: "fluid-vault-weth-usdc-t1",
        vaultType: FLUID_VAULT_SMART_BOTH,
        collateralSymbol: "WETH",
        debtSymbol: "USDC",
        liquidationThresholdBps: 8500n,
        liquidationPenaltyBps: 300n,
        branchTicks: [
          {
            tickId: 104,
            branchId: 1,
            positionCount: 14,
            tickDebtUsdMicros: 45_000_000_000n, // $45k
            tickCollateralUsdMicros: 50_000_000_000n, // $50k
            tickRatioLtvBps: 9000n,
          },
          {
            tickId: 102,
            branchId: 1,
            positionCount: 9,
            tickDebtUsdMicros: 30_000_000_000n, // $30k
            tickCollateralUsdMicros: 34_500_000_000n, // $34.5k
            tickRatioLtvBps: 8695n,
          },
        ],
        dexUnwindLiquidityUsdMicros: 8_000_000_000_000n, // $8M
        maxFlashLoanUsdMicros: 500_000_000_000n, // $500k
        dexSwapFeeBps: 5n,
        smartLiquidityFeeRebateBps: 3n,
        flashLoanFeeBps: 0n,
        baseFeePerGasWei: GWEI / 10n,
        priorityFeePerGasWei: 0n,
        nativePriceUsdMicros: 3_000_000_000n,
        timestampMs: ts,
      },
    ],
    oevAuctions: [
      {
        auctionId: "sample-redstone-atom-001",
        protocol: "morpho_blue_hyperevm",
        grossEdgeUsdMicros: 500_000_000n, // $500
        swapSlippageUsdMicros: 12_000_000n, // $12
        gasCostUsdMicros: 1_500_000n, // $1.50
        revertGasUsdMicros: 0n,
        nativePriceUsdMicros: 25_000_000n, // $25 HYPE
        competitorCount: 5n, // Nash (4/5 = 80%)
        oracleTimestampMs: ts - 500n,
      },
    ],
  };
}

// -----------------------------------------------------------------------------
// Config & CLI Parsing
// -----------------------------------------------------------------------------

function parseUrlList(raw) {
  return String(raw || "")
    .split(",")
    .map((s) => s.trim())
    .filter(Boolean);
}

function parseJsonEnv(raw, fallback, label) {
  const s = String(raw || "").trim();
  if (!s) return fallback;
  try {
    return JSON.parse(s);
  } catch (err) {
    throw new RangeError(`invalid JSON in ${label}: ${errText(err, 80)}`);
  }
}

export function loadRunnerConfig(env = process.env, overrides = {}) {
  // Fail-closed disarmed validation
  const posture = enforceDisarmedMode(env);

  const stateDir = path.resolve(overrides.stateDir || env.UNIV4_FLUID_STATE_DIR || DEFAULT_STATE_DIR);
  const haltPath = path.resolve(overrides.haltPath || env.UNIV4_FLUID_HALT_FILE || path.join(stateDir, "HALT"));
  const breakerStatePath = path.join(stateDir, "breaker_state.json");
  const statusPath = path.join(stateDir, "keeper_status.json");
  const eventsPath = path.join(stateDir, "events.jsonl");

  const pollMsRaw = overrides.pollMs ?? (env.UNIV4_FLUID_POLL_MS ? Number(env.UNIV4_FLUID_POLL_MS) : 3000);
  if (!Number.isFinite(pollMsRaw) || pollMsRaw < 250 || pollMsRaw > 3_600_000) {
    throw new RangeError(`invalid pollMs: ${pollMsRaw} (must be in [250, 3600000])`);
  }

  return {
    posture,
    liveArmed: false,
    stateDir,
    haltPath,
    breakerStatePath,
    statusPath,
    eventsPath,
    pollMs: Math.floor(pollMsRaw),
    useSample: Boolean(overrides.useSample || env.UNIV4_FLUID_USE_SAMPLE === "1"),
    maxLogBytes: Math.max(1024, Number(env.UNIV4_FLUID_LOG_MAX_BYTES || 10 * 1024 * 1024)),
    maxLogFiles: Math.max(1, Number(env.UNIV4_FLUID_LOG_MAX_FILES || 3)),
    maxRollingGasUsd: env.UNIV4_FLUID_MAX_ROLLING_GAS_USD || "5.00",
    breakerWindowS: Number(env.UNIV4_FLUID_BREAKER_WINDOW_S || 3600),
    maxConsecutiveReverts: Number(env.UNIV4_FLUID_MAX_CONSECUTIVE_REVERTS || 3),
    rpcUrls: parseUrlList(env.UNIV4_FLUID_RPC_URLS || env.UNIV4_FLUID_RPC_URL),
    univ4Config: {
      minNetProfitUsdMicros: parseDecimalToBigInt(env.UNIV4_MIN_PROFIT_USD || "1.50", 6),
      maxTelemetryAgeMs: BigInt(Number(env.UNIV4_MAX_TELEMETRY_AGE_MS || 15_000)),
    },
    fluidArbConfig: {
      minNetProfitUsdMicros: parseDecimalToBigInt(env.FLUID_ARB_MIN_PROFIT_USD || "2.00", 6),
      maxTelemetryAgeMs: BigInt(Number(env.FLUID_MAX_TELEMETRY_AGE_MS || 15_000)),
    },
    fluidLiqConfig: {
      minNetProfitUsdMicros: parseDecimalToBigInt(env.FLUID_LIQ_MIN_PROFIT_USD || "5.00", 6),
      maxTelemetryAgeMs: BigInt(Number(env.FLUID_MAX_TELEMETRY_AGE_MS || 20_000)),
    },
    oevConfig: {
      maxBidShareBp: BigInt(Number(env.UNIV4_FLUID_OEV_MAX_BID_SHARE_BP || 8500)),
      minProfitUsdMicros: parseDecimalToBigInt(env.UNIV4_FLUID_OEV_MIN_PROFIT_USD || "1.50", 6),
      maxOracleAgeMs: BigInt(Number(env.UNIV4_FLUID_OEV_MAX_ORACLE_AGE_MS || 5000)),
    },
    univ4Opportunities: parseJsonEnv(env.UNIV4_OPPORTUNITIES_JSON, [], "UNIV4_OPPORTUNITIES_JSON"),
    fluidDexSpreads: parseJsonEnv(env.FLUID_DEX_SPREADS_JSON, [], "FLUID_DEX_SPREADS_JSON"),
    fluidVaultLiquidations: parseJsonEnv(env.FLUID_VAULT_LIQS_JSON, [], "FLUID_VAULT_LIQS_JSON"),
    oevAuctions: parseJsonEnv(env.OEV_AUCTIONS_JSON, [], "OEV_AUCTIONS_JSON"),
  };
}

export function parseCliArgs(argv = process.argv.slice(2)) {
  const args = { once: false, pollMs: undefined, stateDir: undefined, useSample: false };
  for (let i = 0; i < argv.length; i++) {
    const tok = argv[i];
    if (tok === "--once") {
      args.once = true;
    } else if (tok === "--sample") {
      args.useSample = true;
    } else if (tok === "--poll-ms") {
      const next = argv[++i];
      if (next === undefined) throw new RangeError("--poll-ms requires a numeric value");
      args.pollMs = Number(next);
    } else if (tok === "--state-dir") {
      const next = argv[++i];
      if (!next) throw new RangeError("--state-dir requires a path");
      args.stateDir = next;
    } else {
      throw new RangeError(`unknown CLI flag: ${redactUrl(tok).slice(0, 64)}`);
    }
  }
  return args;
}

// -----------------------------------------------------------------------------
// Single Scan Execution + Status / Event Persistence
// -----------------------------------------------------------------------------

export async function runScanOnce({
  env = process.env,
  config = null,
  rpc = null,
  inputs = null,
  breaker = null,
  now = () => Date.now(),
} = {}) {
  const cfg = config || loadRunnerConfig(env);
  enforceDisarmedMode(env);

  const safetyBreaker =
    breaker ||
    createSafetyBreaker({
      statePath: cfg.breakerStatePath,
      haltPath: cfg.haltPath,
      maxRollingGasUsd: cfg.maxRollingGasUsd,
      windowS: cfg.breakerWindowS,
      maxConsecutiveReverts: cfg.maxConsecutiveReverts,
      now,
    });

  const scanAtMs = now();
  const breakerStatus = safetyBreaker.check();

  let rpcHead = null;
  let rpcError = null;
  const activeRpc =
    rpc ||
    (cfg.rpcUrls.length > 0 && !cfg.useSample ? makeFailoverReadOnlyRpc(cfg.rpcUrls, { now }) : null);

  if (activeRpc && breakerStatus.ok) {
    try {
      rpcHead = await activeRpc.getLatestBlockSummary();
    } catch (err) {
      rpcError = errText(err, 180);
    }
  }

  let univ4Summary = { scannedCount: 0, executableCount: 0, skippedCount: 0, best: null, results: [] };
  let fluidSummary = {
    scannedCount: 0,
    spreadScannedCount: 0,
    liquidationScannedCount: 0,
    executableCount: 0,
    skippedCount: 0,
    best: null,
    spreadResults: [],
    liquidationResults: [],
  };
  let oevSummary = { scannedCount: 0, biddableCount: 0, skippedCount: 0, best: null, results: [] };
  const guardDecisions = [];

  if (breakerStatus.ok) {
    const feed = inputs || (cfg.useSample ? buildSampleOpportunities(scanAtMs) : {
      univ4Opportunities: cfg.univ4Opportunities,
      fluidDexSpreads: cfg.fluidDexSpreads,
      fluidVaultLiquidations: cfg.fluidVaultLiquidations,
      oevAuctions: cfg.oevAuctions,
    });

    univ4Summary = scanUniV4Opportunities(feed.univ4Opportunities || [], cfg.univ4Config, scanAtMs);
    fluidSummary = scanFluidOpportunities(
      {
        dexSpreads: feed.fluidDexSpreads || [],
        vaultLiquidations: feed.fluidVaultLiquidations || [],
      },
      { arbConfig: cfg.fluidArbConfig, liqConfig: cfg.fluidLiqConfig },
      scanAtMs,
    );
    oevSummary = scanOevAuctions(feed.oevAuctions || [], cfg.oevConfig, scanAtMs);

    const candidates = [
      ...univ4Summary.results.filter((r) => r.executable),
      ...fluidSummary.spreadResults.filter((r) => r.executable),
      ...fluidSummary.liquidationResults.filter((r) => r.executable),
      ...oevSummary.results.filter((r) => r.shouldBid),
    ];

    for (const cand of candidates) {
      guardDecisions.push(
        await attemptExecutionGuard({
          opportunity: cand,
          env,
          breaker: safetyBreaker,
          submitFn: null,
        }),
      );
    }
  }

  const statusPayload = {
    schema: SCHEMA,
    updatedUtc: new Date(scanAtMs).toISOString(),
    timestampMs: scanAtMs,
    mode: "DISARMED_DRY_RUN_ONLY",
    liveArmed: false,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    rpcEndpoints: activeRpc ? activeRpc.redactedUrls || [activeRpc.redacted] : cfg.rpcUrls.map(redactUrl),
    rpcHead,
    rpcError,
    breaker: breakerStatus,
    engines: {
      univ4: {
        scannedCount: univ4Summary.scannedCount,
        executableCount: univ4Summary.executableCount,
        skippedCount: univ4Summary.skippedCount,
        bestId: univ4Summary.best?.opportunityId || null,
        bestNetProfitUsd: univ4Summary.best?.rawNetProfitUsd || "0",
      },
      fluid: {
        scannedCount: fluidSummary.scannedCount,
        spreadScannedCount: fluidSummary.spreadScannedCount,
        liquidationScannedCount: fluidSummary.liquidationScannedCount,
        executableCount: fluidSummary.executableCount,
        skippedCount: fluidSummary.skippedCount,
        bestId: fluidSummary.best?.opportunityId || null,
        bestNetProfitUsd: fluidSummary.best?.rawNetProfitUsd || "0",
      },
      redstoneOev: {
        scannedCount: oevSummary.scannedCount,
        biddableCount: oevSummary.biddableCount,
        skippedCount: oevSummary.skippedCount,
        bestId: oevSummary.best?.auctionId || null,
        bestBidWei: oevSummary.best?.bidWei?.toString() || "0",
        bestNetAfterBidUsd: oevSummary.best?.netAfterBidUsd || "0",
      },
    },
    dryRunGuardDecisionsCount: guardDecisions.length,
    broadcastsAttempted: 0,
  };

  atomicWriteJson(cfg.statusPath, statusPayload);
  appendRotatedEvent(
    cfg.eventsPath,
    {
      ts: new Date(scanAtMs).toISOString(),
      event: breakerStatus.ok ? "SCAN_COMPLETE" : "SCAN_HALTED",
      halted: !breakerStatus.ok,
      haltReason: breakerStatus.reason,
      rpcError,
      univ4Executable: univ4Summary.executableCount,
      fluidExecutable: fluidSummary.executableCount,
      oevBiddable: oevSummary.biddableCount,
      broadcastsAttempted: 0,
    },
    { maxBytes: cfg.maxLogBytes, maxFiles: cfg.maxLogFiles },
  );

  return {
    status: statusPayload,
    univ4Summary,
    fluidSummary,
    oevSummary,
    guardDecisions,
  };
}

// -----------------------------------------------------------------------------
// CLI Entrypoint
// -----------------------------------------------------------------------------

export async function main(argv = process.argv.slice(2), env = process.env) {
  let cli;
  let cfg;
  try {
    // Hard fail-closed check BEFORE anything else
    enforceDisarmedMode(env);
    cli = parseCliArgs(argv);
    cfg = loadRunnerConfig(env, {
      pollMs: cli.pollMs,
      stateDir: cli.stateDir,
      useSample: cli.useSample,
    });
  } catch (err) {
    const code = err instanceof LiveArmViolationError ? 2 : 1;
    process.stderr.write(`[univ4_fluid_runner] FATAL: ${errText(err, 240)}\n`);
    process.exitCode = code;
    return { ok: false, exitCode: code, error: errText(err, 240) };
  }

  const breaker = createSafetyBreaker({
    statePath: cfg.breakerStatePath,
    haltPath: cfg.haltPath,
    maxRollingGasUsd: cfg.maxRollingGasUsd,
    windowS: cfg.breakerWindowS,
    maxConsecutiveReverts: cfg.maxConsecutiveReverts,
  });

  if (cli.once) {
    const res = await runScanOnce({ env, config: cfg, breaker });
    process.stdout.write(`${redactUrl(serializeJsonSafe(res.status, 0))}\n`);
    return { ok: true, exitCode: 0, status: res.status };
  }

  const loop = createCoalescedLoop(
    async () => {
      await runScanOnce({ env, config: cfg, breaker });
    },
    {
      onError: (err) => {
        process.stderr.write(`[univ4_fluid_runner] scan error: ${errText(err, 200)}\n`);
      },
    },
  );

  await loop.trigger();
  const timer = setInterval(() => {
    void loop.trigger();
  }, cfg.pollMs);

  const shutdown = () => {
    clearInterval(timer);
    process.exitCode = 0;
  };
  process.once("SIGINT", shutdown);
  process.once("SIGTERM", shutdown);
  return { ok: true, exitCode: 0, loop, stop: shutdown };
}

const isDirectRun =
  process.argv[1] && path.resolve(process.argv[1]) === path.resolve(__filename);
if (isDirectRun) {
  main().catch((err) => {
    process.stderr.write(`[univ4_fluid_runner] unhandled error: ${errText(err, 240)}\n`);
    process.exitCode = 1;
  });
}
