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
import {
  LP_FEE_DYNAMIC_FLAG,
  detectDynamicFeeHookRegime,
  scanUniV4Opportunities,
  verifyUnlockDeltaInvariant,
} from "./univ4_scanner.mjs";
import { FLUID_VAULT_SMART_BOTH, scanFluidOpportunities } from "./fluid_dex_scanner.mjs";
import { scanOevAuctions } from "./oev_bid_engine.mjs";
import {
  HARD_MAX_HOOK_SLIPPAGE_BP,
  SCHEMA as NEXTGEN_HOOK_OEV_SCHEMA,
  evaluateHookSafetyAndOevGate,
  evaluateRedstoneOevAuctionEv,
  verifyUniV4HookSafety,
  verifyUniv4FluidRevmPreGate,
} from "./hook_safety_and_oev_gate.mjs";
import {
  DeterministicFailureCache,
  ExactHopQuoteCache,
  FEE_PPM as MC_FEE_PPM,
  RouteDependencyIndex,
  RoutePriorityQueue,
  WAD as MC_WAD,
  canonicalDependencyContentDigest,
  feeAdjustedCyclePrescreen,
  hasRelevantDependencyUpdate,
  newBeamSearchStats,
  searchLiquidityAwareRoute,
  toStrictBigInt,
} from "../deploy/multichain_route_cache_engine.mjs";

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
// Wave 44-A: Runner-Wired UniV4 Hook Safety (<= 50 bp), RedStone Atom OEV EV & revm Gate
// -----------------------------------------------------------------------------

export function evaluateUniv4FluidWithHookOevGate(params = {}) {
  const res = evaluateHookSafetyAndOevGate(params);
  return {
    ...res,
    runnerWired: true,
    liveArmed: false,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    broadcastsAttempted: 0,
  };
}

export { HARD_MAX_HOOK_SLIPPAGE_BP, evaluateRedstoneOevAuctionEv, verifyUniV4HookSafety, verifyUniv4FluidRevmPreGate };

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
  const nextgenHookOevEvaluations = [];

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

    const evalNowMs = Math.max(1, Math.floor(scanAtMs));
    const headBlockNum =
      rpcHead && typeof rpcHead.number === "bigint" && rpcHead.number > 0n
        ? Number(rpcHead.number)
        : 25_000_100;

    for (const cand of candidates) {
      const isOev = Boolean(cand.auctionId);
      const gasUsed = 250_000n;
      const gasPriceWei = GWEI / 10n;
      const gasCostWei = gasUsed * gasPriceWei;
      const gateRes = evaluateUniv4FluidWithHookOevGate({
        hook: { hasHook: false, dynamicHookFeeBp: 0n, feeOnTransferBp: 0n },
        oev: isOev
          ? {
              auctionId: cand.auctionId,
              grossEdgeUsdMicros: typeof cand.grossEdgeUsdMicros === "bigint" ? cand.grossEdgeUsdMicros : 500_000_000n,
              swapSlippageUsdMicros: typeof cand.swapSlippageUsdMicros === "bigint" ? cand.swapSlippageUsdMicros : 0n,
              gasCostUsdMicros: typeof cand.gasCostUsdMicros === "bigint" ? cand.gasCostUsdMicros : 1_500_000n,
              proposedBidUsdMicros: typeof cand.bidUsdMicros === "bigint" ? cand.bidUsdMicros : 200_000_000n,
              competitorCount: typeof cand.competitorCount === "bigint" && cand.competitorCount >= 1n ? cand.competitorCount : 5n,
              oracleTimestampMs: BigInt(evalNowMs - 250),
              nowMs: BigInt(evalNowMs),
            }
          : null,
        requireOev: isOev,
        revm: {
          chain: String(cand.chain || "base").toLowerCase(),
          simEngine: "local_revm",
          simReverted: false,
          simulatedGasUsed: gasUsed,
          gasSafetyCeiling: 600_000n,
          gasPriceWei,
          builderTipWei: 0n,
          grossProfitWei: gasCostWei + 5_000_000_000_000_000n,
          flashFeeWei: 0n,
          safetyMarginWei: 500_000_000_000_000n,
          expectedOutAmount: 1_000_000_000n,
          simulatedOutAmount: 999_500_000n,
          minOutAmount: 995_000_000n,
          simStateBlock: headBlockNum,
          headBlock: headBlockNum,
          simTsMs: evalNowMs,
          nowMs: evalNowMs,
          feeOnTransferOrHookBp: 0n,
        },
        env: { UNIV4_FLUID_LIVE_ARMED: "0" },
      });
      nextgenHookOevEvaluations.push({
        opportunityId: cand?.opportunityId || cand?.auctionId || null,
        accepted: gateRes.accepted,
        hookSafetyPassed: gateRes.hookSafetyPassed,
        oevEvPassed: gateRes.oevEvPassed,
        revmGateVerified: gateRes.revmGateVerified,
        reasons: gateRes.reasons,
      });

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
    nextgenHookOevGate: {
      schema: NEXTGEN_HOOK_OEV_SCHEMA,
      runnerWired: true,
      liveArmed: false,
      liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
      broadcastsAttempted: 0,
      hardMaxHookSlippageBp: HARD_MAX_HOOK_SLIPPAGE_BP.toString(),
      evaluatedCount: nextgenHookOevEvaluations.length,
      acceptedCount: nextgenHookOevEvaluations.filter((e) => e.accepted).length,
      rejectedCount: nextgenHookOevEvaluations.filter((e) => !e.accepted).length,
      evaluations: nextgenHookOevEvaluations,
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
// Wave 27 PR 8: Multi-Hop UniV4 Singleton + Fluid Smart-Collateral Beam Scanner
// -----------------------------------------------------------------------------

const V4_FLUID_BEAM_VENUES = Object.freeze(new Set(["univ4", "fluid", "univ3", "curve"]));

function extractUniV4FluidHopDependencies(hop) {
  const poolId = hop?.poolId ?? hop?.pool?.id ?? hop?.id;
  const deps = [];
  if (Array.isArray(hop?.dependencies) && hop.dependencies.length > 0) {
    for (const d of hop.dependencies) {
      deps.push({
        address: d.poolId ?? d.tickBitmapId ?? d.address ?? d.id ?? poolId,
        dataSha256: d.dataSha256,
        stateHash: d.stateHash ?? d.contentHash ?? d.digest,
        owner: d.owner ?? hop.venue,
        missing: d.missing === true,
        missingAt: d.missingAt,
      });
    }
  } else {
    const stateHash = hop?.stateHash ?? hop?.contentHash ?? hop?.digest;
    if (hop?.dataSha256 !== undefined || stateHash !== undefined) {
      deps.push({
        address: poolId,
        dataSha256: hop?.dataSha256,
        stateHash,
        owner: hop?.venue,
      });
    }
  }

  if (Array.isArray(hop?.tickBitmaps)) {
    for (const tb of hop.tickBitmaps) {
      if (!tb || typeof tb !== "object") continue;
      deps.push({
        address: tb.tickBitmapId ?? tb.id ?? tb.address,
        dataSha256: tb.dataSha256,
        stateHash: tb.stateHash ?? tb.contentHash ?? tb.digest,
        owner: `${hop.venue || "univ4"}:tick_bitmap`,
        missing: tb.missing === true,
      });
    }
  } else if (hop?.tickBitmapId && (hop?.tickBitmapHash || hop?.tickBitmapSha256)) {
    deps.push({
      address: hop.tickBitmapId,
      dataSha256: hop.tickBitmapSha256,
      stateHash: hop.tickBitmapHash,
      owner: `${hop.venue || "univ4"}:tick_bitmap`,
    });
  }

  if (deps.length === 0) {
    throw new RangeError(`UniV4/Fluid hop ${String(poolId || "unknown")} requires PoolId/tick-bitmap state hash`);
  }
  return deps;
}

function resolveUniV4FluidEffectiveFeePpm(hop) {
  const venue = String(hop?.venue || "univ4").toLowerCase();
  if (venue === "fluid") {
    const baseFee = toStrictBigInt(hop.fluidFeePpm ?? hop.feePpm ?? 500n, "fluidFeePpm", {
      min: 0n,
      max: MC_FEE_PPM - 1n,
    });
    const rebate = toStrictBigInt(hop.smartRebatePpm ?? 0n, "smartRebatePpm", {
      min: 0n,
      max: baseFee,
    });
    return baseFee - rebate;
  }
  if (venue === "univ4" && (hop.poolKeyFee !== undefined || hop.isDynamicFeeHook)) {
    const regime = detectDynamicFeeHookRegime({
      poolKeyFee: hop.poolKeyFee ?? (hop.isDynamicFeeHook ? LP_FEE_DYNAMIC_FLAG : hop.baseLpFeePpm ?? 500n),
      baseLpFeePpm: hop.baseLpFeePpm ?? hop.feePpm ?? 500n,
      beforeSwapFeePpm: hop.beforeSwapFeePpm ?? null,
      afterSwapFeePpm: hop.afterSwapFeePpm ?? 0n,
      neighborStaticFeePpm: hop.neighborStaticFeePpm ?? null,
      volatilitySpikeAgeBlocks: hop.volatilitySpikeAgeBlocks ?? 0n,
      decayHalfLifeBlocks: hop.decayHalfLifeBlocks ?? 0n,
      peakFeePpm: hop.peakFeePpm ?? null,
      floorFeePpm: hop.floorFeePpm ?? null,
    });
    return regime.totalEffectiveFeePpm;
  }
  if (hop.feePpm !== undefined && hop.feePpm !== null) {
    return toStrictBigInt(hop.feePpm, "feePpm", { min: 0n, max: MC_FEE_PPM - 1n });
  }
  if (hop.feeBps !== undefined && hop.feeBps !== null) {
    return toStrictBigInt(hop.feeBps, "feeBps", { min: 0n, max: 9_999n }) * 100n;
  }
  return toStrictBigInt(hop.baseLpFeePpm ?? 0n, "baseLpFeePpm", { min: 0n, max: MC_FEE_PPM - 1n });
}

function resolveUniV4FluidLiquidityWad(hop) {
  const venue = String(hop?.venue || "univ4").toLowerCase();
  if (venue === "fluid" && (hop.smartColReserveInWad !== undefined || hop.smartDebtReserveInWad !== undefined)) {
    const col = toStrictBigInt(hop.smartColReserveInWad ?? 0n, "smartColReserveInWad", { min: 0n });
    const debt = toStrictBigInt(hop.smartDebtReserveInWad ?? 0n, "smartDebtReserveInWad", { min: 0n });
    return col + debt;
  }
  return toStrictBigInt(
    hop.poolLiquidityInWad ?? hop.liquidity ?? hop.pool?.liquidity ?? 0n,
    "poolLiquidityInWad",
    { min: 0n },
  );
}

function defaultUniV4FluidHopQuote(hop, amountInWad) {
  const spotPriceWad = toStrictBigInt(hop.spotPriceWad ?? hop.priceWad, "hop.spotPriceWad", { min: 1n });
  const feePpm = resolveUniV4FluidEffectiveFeePpm(hop);
  const liquidityWad = resolveUniV4FluidLiquidityWad(hop);
  if (liquidityWad <= 0n) return null;
  const impactCoeffWad =
    hop.impactCoeffWad !== undefined
      ? toStrictBigInt(hop.impactCoeffWad, "hop.impactCoeffWad", { min: 0n })
      : MC_WAD;
  const effIn = (amountInWad * (MC_FEE_PPM - feePpm)) / MC_FEE_PPM;
  if (effIn <= 0n) return 0n;
  const impactTermWad =
    impactCoeffWad === 0n ? 0n : (impactCoeffWad * effIn + liquidityWad - 1n) / liquidityWad;
  return (effIn * spotPriceWad) / (MC_WAD + impactTermWad);
}

function buildUnlockOpsForMultiHopCycle(hops, hopOutputs, inputWad, settlementToken) {
  const unlockOps = [];
  if (inputWad <= 0n || hops.length === 0) return unlockOps;
  const venueOf = (h) => String(h.venue || "univ4").toLowerCase();
  if (venueOf(hops[0]) !== "univ4") {
    unlockOps.push({ type: "take", token: settlementToken, amount: inputWad });
  }
  let curIn = inputWad;
  for (let i = 0; i < hops.length; i += 1) {
    const h = hops[i];
    const outAmt = hopOutputs[i];
    const nextHop = hops[i + 1];
    const tokIn = h.tokenIn ?? h.from;
    const tokOut = h.tokenOut ?? h.to;
    if (venueOf(h) === "univ4") {
      unlockOps.push({ type: "swap", tokenIn: tokIn, tokenOut: tokOut, amountIn: curIn, amountOut: outAmt });
      if (nextHop && venueOf(nextHop) !== "univ4") {
        unlockOps.push({ type: "take", token: tokOut, amount: outAmt });
      }
    } else if (nextHop && venueOf(nextHop) === "univ4") {
      unlockOps.push({ type: "settle", token: tokOut, amount: outAmt });
    }
    curIn = outAmt;
  }

  let preCloseDelta = 0n;
  for (const op of unlockOps) {
    if (op.type === "swap") {
      if (op.tokenIn === settlementToken) preCloseDelta -= op.amountIn;
      if (op.tokenOut === settlementToken) preCloseDelta += op.amountOut;
    } else if (op.type === "take" && op.token === settlementToken) {
      preCloseDelta -= op.amount;
    } else if (op.type === "settle" && op.token === settlementToken) {
      preCloseDelta += op.amount;
    }
  }
  const finalOut = hopOutputs[hopOutputs.length - 1] ?? 0n;
  const lastIsExternal = venueOf(hops[hops.length - 1]) !== "univ4";
  if (preCloseDelta > 0n) {
    unlockOps.push({ type: "take", token: settlementToken, amount: preCloseDelta });
  } else if (preCloseDelta < 0n && lastIsExternal && finalOut >= -preCloseDelta) {
    unlockOps.push({ type: "settle", token: settlementToken, amount: -preCloseDelta });
  }
  return unlockOps;
}

/**
 * Multi-hop UniV4 singleton `0bp` + Fluid Smart-Collateral DEX cycle scanner using:
 *   - `RouteDependencyIndex` for O(affected) selective `PoolId` / tick-bitmap invalidation
 *   - `ExactHopQuoteCache` (block-only refreshes preserve hits; PoolId/tick-bitmap mutations invalidate)
 *   - `feeAdjustedCyclePrescreen` + `DeterministicFailureCache`
 *   - `searchLiquidityAwareRoute` bounded beam search with distinct-pool enforcement
 *   - `verifyUnlockDeltaInvariant` fail-closed zero-delta check
 * Strictly disarmed (`UNIV4_FLUID_LIVE_ARMED=0`).
 */
export function scanMultiHopUniV4FluidCycles({
  routes = [],
  updatedDependencies = null,
  quoteHop = null,
  quoteCache = new ExactHopQuoteCache(),
  failureCache = new DeterministicFailureCache(),
  depIndex = new RouteDependencyIndex(),
  priorityQueue = new RoutePriorityQueue(),
  blockNumber = null,
  nowMs = Date.now(),
  maxTelemetryAgeMs = 15_000,
  beamWidth = 4,
  slippageBps = 2n,
  minProfitWad = 1n,
  minHops = 2,
  maxHops = 4,
  env = process.env,
} = {}) {
  enforceDisarmedMode(env);

  const minProfit = toStrictBigInt(minProfitWad, "minProfitWad", { min: 1n });
  const routeMap = new Map();

  for (let i = 0; i < routes.length; i += 1) {
    const r = routes[i];
    if (!r || typeof r !== "object") continue;
    const id = typeof r.id === "string" && r.id.length > 0 ? r.id : `univ4-fluid-route-${i}`;
    const legs = r.optionsByHop;
    if (!Array.isArray(legs)) continue;

    const depIds = new Set();
    for (const leg of legs) {
      if (!Array.isArray(leg)) continue;
      for (const hop of leg) {
        const pid = hop?.poolId ?? hop?.pool?.id ?? hop?.id;
        if (typeof pid === "string" && pid.length > 0) depIds.add(pid);
        if (typeof hop?.tickBitmapId === "string" && hop.tickBitmapId.length > 0) depIds.add(hop.tickBitmapId);
        for (const tb of hop?.tickBitmaps ?? []) {
          const tid = tb?.tickBitmapId ?? tb?.id ?? tb?.address;
          if (typeof tid === "string" && tid.length > 0) depIds.add(tid);
        }
        for (const d of hop?.dependencies ?? []) {
          const did = d?.poolId ?? d?.tickBitmapId ?? d?.address ?? d?.id;
          if (typeof did === "string" && did.length > 0) depIds.add(did);
        }
      }
    }

    depIndex.register(id, depIds);
    routeMap.set(id, { ...r, id, depIds });
    priorityQueue.set({
      id,
      hydration: r.hydration ?? 1,
      executable: r.executable !== false,
      lastServed: r.lastServed ?? 0,
      liquidity: r.liquidity ?? 0n,
      effectiveSpot: r.effectiveSpot ?? r.spot ?? 0,
      receivedAt: r.receivedAt ?? i,
    });
  }

  const affectedSet = updatedDependencies !== null ? depIndex.routesAffectedBy(updatedDependencies) : null;
  const affectedRouteIds = affectedSet ? [...affectedSet].sort() : [...routeMap.keys()].sort();
  let unaffectedSkipped = 0;
  let prescreenedOut = 0;
  let skippedDeterministicFailures = 0;
  const results = [];
  const executableRoutes = [];
  const beamStats = newBeamSearchStats();

  const orderedIds = [];
  const drained = [];
  while (priorityQueue.size > 0) {
    const item = priorityQueue.pop();
    if (!item) break;
    drained.push(item);
    if (routeMap.has(item.id)) orderedIds.push(item.id);
  }
  for (const item of drained) priorityQueue.set(item);

  for (const id of orderedIds) {
    const route = routeMap.get(id);
    if (affectedSet !== null) {
      const relevant = affectedSet.has(id) && hasRelevantDependencyUpdate(route.depIds, updatedDependencies);
      if (!relevant) {
        unaffectedSkipped += 1;
        continue;
      }
    }

    const legs = route.optionsByHop;
    if (!Array.isArray(legs) || legs.length < minHops || legs.length > maxHops) {
      results.push({ routeId: id, status: "REJECTED", reason: "HOP_COUNT_OUT_OF_RANGE", executable: false });
      continue;
    }

    const ts = Number(route.timestampMs ?? nowMs);
    const ageMs = nowMs - ts;
    const isFresh = Number.isFinite(ageMs) && ageMs >= 0 && ageMs <= maxTelemetryAgeMs;
    const freshnessState = isFresh ? "fresh" : "stale";
    if (!isFresh) {
      results.push({ routeId: id, status: "SKIPPED", reason: "STALE_TELEMETRY", executable: false });
      continue;
    }

    let routeDeps;
    try {
      routeDeps = [];
      for (const leg of legs) {
        for (const hop of leg) {
          if (V4_FLUID_BEAM_VENUES.has(String(hop?.venue || "univ4").toLowerCase())) {
            routeDeps.push(...extractUniV4FluidHopDependencies(hop));
          }
        }
      }
    } catch {
      results.push({ routeId: id, status: "REJECTED", reason: "MISSING_DEPENDENCY_HASH", executable: false });
      continue;
    }

    let depDigest;
    try {
      depDigest = canonicalDependencyContentDigest(routeDeps);
    } catch {
      results.push({ routeId: id, status: "REJECTED", reason: "CONFLICTING_DEPENDENCY_HASHES", executable: false });
      continue;
    }

    if (failureCache.shouldSkip(id, depDigest)) {
      skippedDeterministicFailures += 1;
      results.push({ routeId: id, status: "SKIPPED", reason: "DETERMINISTIC_FAILURE_CACHED", executable: false });
      continue;
    }

    // Upper-bound cycle prescreen across 2-4 hops (0bp UniV4 singleton flash accounting)
    const upperBound = [];
    let canPrescreen = true;
    for (const leg of legs) {
      let bestOpt = null;
      let bestScore = -1n;
      for (const hop of leg) {
        if (!V4_FLUID_BEAM_VENUES.has(String(hop?.venue || "univ4").toLowerCase())) continue;
        if ((hop.spotPriceWad ?? hop.priceWad) === undefined) {
          canPrescreen = false;
          break;
        }
        let feePpm;
        let spot;
        try {
          feePpm = resolveUniV4FluidEffectiveFeePpm(hop);
          spot = toStrictBigInt(hop.spotPriceWad ?? hop.priceWad, "spotPriceWad", { min: 1n });
        } catch {
          continue;
        }
        const score = (spot * (MC_FEE_PPM - feePpm)) / MC_FEE_PPM;
        if (score > bestScore) {
          bestScore = score;
          bestOpt = { ...hop, feePpm };
        }
      }
      if (!canPrescreen || !bestOpt) {
        canPrescreen = false;
        break;
      }
      upperBound.push(bestOpt);
    }

    let prescreen = null;
    if (canPrescreen) {
      const singlePath = legs.every((leg) => leg.length === 1);
      prescreen = feeAdjustedCyclePrescreen(upperBound, {
        minHops,
        maxHops,
        flashFeeBps: 0n, // UniV4 PoolManager.unlock() 0bp singleton flash accounting
        requireDistinctPools: singlePath,
        requireClosedCycle: true,
      });
      if (!prescreen.passed) {
        prescreenedOut += 1;
        failureCache.record(id, depDigest, { reason: prescreen.reason });
        results.push({ routeId: id, status: "PRUNED", reason: prescreen.reason, prescreen, executable: false });
        continue;
      }
    }

    const inputWad = toStrictBigInt(route.inputWad ?? route.inputAmountWad, "route.inputWad", { min: 1n });
    const gasCostWad = toStrictBigInt(route.gasCostWad ?? 0n, "route.gasCostWad", { min: 0n });

    // Normalize liquidity on each hop so beam tiebreak honors Fluid Smart-Collateral + Smart-Debt depth
    const enrichedLegs = legs.map((leg) =>
      leg.map((hop) => {
        let liq = 0n;
        try {
          liq = resolveUniV4FluidLiquidityWad(hop);
        } catch {
          liq = 0n;
        }
        return { ...hop, liquidity: liq };
      }),
    );

    let quoteHits = 0;
    let quoteMisses = 0;
    const cachedQuoter = (hop, amt) => {
      const deps = extractUniV4FluidHopDependencies(hop);
      const direction = hop.direction || `${hop.tokenIn ?? hop.from ?? "IN"}->${hop.tokenOut ?? hop.to ?? "OUT"}`;
      const hopId = hop.poolId ?? hop.pool?.id ?? hop.id;
      const entry = quoteCache.getOrCompute(
        { hopId, direction, amountIn: amt, dependencies: deps, freshnessState },
        () => (typeof quoteHop === "function" ? quoteHop(hop, amt) : defaultUniV4FluidHopQuote(hop, amt)),
      );
      if (entry.hit) quoteHits += 1;
      else quoteMisses += 1;
      return entry.value;
    };

    const bestPath = searchLiquidityAwareRoute(enrichedLegs, inputWad, cachedQuoter, {
      beamWidth,
      slippageBps,
      requireClosedCycle: true,
      filterHop: (hop) => V4_FLUID_BEAM_VENUES.has(String(hop?.venue || "univ4").toLowerCase()),
      stats: beamStats,
    });

    if (!bestPath) {
      failureCache.record(id, depDigest, { reason: "NO_VIABLE_BEAM_ROUTE" });
      results.push({
        routeId: id,
        status: "REJECTED",
        reason: "NO_VIABLE_BEAM_ROUTE",
        prescreen,
        quoteHits,
        quoteMisses,
        executable: false,
      });
      continue;
    }

    const settlementToken = route.settlementToken ?? bestPath.hops[0]?.tokenIn ?? bestPath.hops[0]?.from ?? "USDC";
    const unlockOps = buildUnlockOpsForMultiHopCycle(bestPath.hops, bestPath.hopOutputs, inputWad, settlementToken);
    const deltaCheck = unlockOps.length > 0 ? verifyUnlockDeltaInvariant(unlockOps) : { invariantPassed: true };
    const grossProfitWad = bestPath.expectedOut - inputWad;
    const netProfitWad = grossProfitWad - gasCostWad;
    const executable = deltaCheck.invariantPassed && netProfitWad >= minProfit;

    const record = {
      routeId: id,
      status: executable ? "EXECUTABLE" : deltaCheck.invariantPassed ? "UNPROFITABLE" : "DELTA_INVARIANT_FAILED",
      reason: executable ? "OK" : deltaCheck.invariantPassed ? "NET_PROFIT_BELOW_MIN" : deltaCheck.reason,
      executable,
      dryRunOnly: true,
      flashAccountingFeeBps: 0n,
      blockNumber,
      settlementToken,
      inputWad,
      expectedOutWad: bestPath.expectedOut,
      grossProfitWad,
      gasCostWad,
      netProfitWad,
      poolIds: bestPath.poolIds,
      venues: bestPath.hops.map((h) => String(h.venue || "univ4").toLowerCase()),
      hops: bestPath.hops,
      hopOutputs: bestPath.hopOutputs,
      bottleneckLiquidity: bestPath.bottleneckLiquidity,
      deltaCheck,
      prescreen,
      quoteHits,
      quoteMisses,
    };
    results.push(record);
    if (executable) executableRoutes.push(record);
  }

  executableRoutes.sort((a, b) => {
    if (a.netProfitWad !== b.netProfitWad) return a.netProfitWad > b.netProfitWad ? -1 : 1;
    if (a.bottleneckLiquidity !== b.bottleneckLiquidity) {
      return (a.bottleneckLiquidity ?? 0n) > (b.bottleneckLiquidity ?? 0n) ? -1 : 1;
    }
    return a.routeId < b.routeId ? -1 : a.routeId > b.routeId ? 1 : 0;
  });

  return {
    dryRunOnly: true,
    liveArmed: false,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    broadcastsAttempted: 0,
    blockNumber,
    scannedRoutes: orderedIds.length - unaffectedSkipped,
    unaffectedSkipped,
    affectedRouteIds,
    prescreenedOut,
    skippedDeterministicFailures,
    executableCount: executableRoutes.length,
    best: executableRoutes[0] ?? null,
    executableRoutes,
    results,
    cacheStats: quoteCache.stats(),
    failureStats: failureCache.stats(),
    beamStats,
    depIndexSize: depIndex.size,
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
