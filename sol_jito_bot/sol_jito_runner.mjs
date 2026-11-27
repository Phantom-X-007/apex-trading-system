/**
 * APEX Wave 19-A — Unified Solana Jito Atomic Zero-Revert-Burn Dry-Run Scanner Runner.
 *
 * Pure Lane A standalone runner:
 *   - ZERO external runtime dependencies (Node 22 ESM built-ins + global fetch ONLY).
 *   - STRICTLY DISARMED: `SOL_JITO_LIVE_ARMED=0` enforced BEFORE any network I/O or disk write.
 *   - READ-ONLY RPC ONLY: uses `createSolanaReadOnlyRpcClient` (7 allowlisted read-only methods);
 *     never signs, never calls `sendTransaction` / `sendBundle` (`broadcastsAttempted === 0`).
 *   - DRIFT STRICTLY BLOCKED: Kamino Lend (`klend`), MarginFi (`marginfi`), Save (`save`),
 *     Sanctum Infinity (`JitoSOL`/`mSOL`/`bSOL`/`INF`/`dSOL`) + Orca/Raydium/Meteora/Phoenix ONLY.
 *   - ATOMIC STATE: writes `state/paper/sol_jito_bot/keeper_status.json`,
 *     `state/paper/sol_jito_bot/keeper_status.sample.json` (in `--sample` mode), and rotated
 *     `state/paper/sol_jito_bot/events.jsonl`.
 */

import path from "node:path";
import { fileURLToPath } from "node:url";

import {
  DEFAULT_MAX_SLOT_LAG,
  DEFAULT_STATE_DIR,
  LIVE_BROADCAST_CAPABLE,
  LiveArmViolationError,
  SOL_MAX_TX_COMPUTE_UNITS,
  appendRotatedEvent,
  atomicWriteJson,
  createCoalescedLoop,
  createSolanaReadOnlyRpcClient,
  createSolanaSafetyBreaker,
  enforceDisarmedMode,
  errText,
  evaluateDryRunGuard,
  formatLamportsAsSol,
  redactUrl,
  serializeJsonSafe,
  toStrictBigInt,
} from "./sol_rpc_safety.mjs";
import {
  DEFAULT_MAX_TIP_SHARE_BP,
  DEFAULT_MIN_PROFIT_LAMPORTS,
  DEFAULT_SOL_PRICE_USD_MICROS,
  DEFAULT_TARGET_TIP_SHARE_BP,
  URGENCY_TIERS,
} from "./jito_tip_engine.mjs";
import {
  SAMPLE_LENDING_OBLIGATIONS,
  VERIFIED_LENDING_PROTOCOLS,
  scanLendingLiquidations,
} from "./lending_liq_scanner.mjs";
import {
  SAMPLE_LST_CLMM_OPPORTUNITIES,
  SUPPORTED_LSTS,
  VERIFIED_CLMM_VENUES,
  scanLstClmmOpportunities,
} from "./lst_clmm_scanner.mjs";

const __filename = fileURLToPath(import.meta.url);

export const SCHEMA = "apex.sol_jito_bot.keeper_status.v1";

// Public read-only Solana mainnet fallback (never contains private tokens)
export const DEFAULT_PUBLIC_SOL_RPC_URL = "https://api.mainnet-beta.solana.com";

export function parseCliArgs(argv = []) {
  let once = false;
  let useSample = false;
  let pollMs = null;
  let stateDir = null;

  for (let i = 0; i < argv.length; i++) {
    const arg = String(argv[i]);
    if (arg === "--once") {
      once = true;
    } else if (arg === "--sample") {
      useSample = true;
      once = true;
    } else if (arg === "--poll-ms") {
      const next = argv[++i];
      const parsed = Number.parseInt(String(next), 10);
      if (!Number.isFinite(parsed) || parsed < 200) {
        throw new RangeError("--poll-ms must be an integer >= 200");
      }
      pollMs = parsed;
    } else if (arg.startsWith("--poll-ms=")) {
      const parsed = Number.parseInt(arg.slice("--poll-ms=".length), 10);
      if (!Number.isFinite(parsed) || parsed < 200) {
        throw new RangeError("--poll-ms must be an integer >= 200");
      }
      pollMs = parsed;
    } else if (arg === "--state-dir") {
      const next = argv[++i];
      if (!next) throw new RangeError("--state-dir requires a path");
      stateDir = path.resolve(String(next));
    } else if (arg.startsWith("--state-dir=")) {
      const val = arg.slice("--state-dir=".length);
      if (!val) throw new RangeError("--state-dir requires a path");
      stateDir = path.resolve(val);
    } else {
      throw new RangeError(`Unknown CLI flag: ${redactUrl(arg).slice(0, 64)}`);
    }
  }

  return { once, useSample, pollMs, stateDir };
}

function parseOptionalBigIntEnv(env, key, fallback, bounds = {}) {
  const raw = env?.[key];
  if (raw === undefined || String(raw).trim() === "") return fallback;
  return toStrictBigInt(String(raw).trim(), key, bounds);
}

function parseOptionalPositiveIntEnv(env, key, fallback, min = 1) {
  const raw = env?.[key];
  if (raw === undefined || String(raw).trim() === "") return fallback;
  const n = Number.parseInt(String(raw).trim(), 10);
  if (!Number.isFinite(n) || n < min) {
    throw new RangeError(`${key} must be an integer >= ${min}`);
  }
  return n;
}

export function loadRunnerConfig(env = process.env, overrides = {}) {
  enforceDisarmedMode(env);

  const stateDir = overrides.stateDir || env.SOL_JITO_STATE_DIR || DEFAULT_STATE_DIR;
  const pollMs =
    overrides.pollMs ?? parseOptionalPositiveIntEnv(env, "SOL_JITO_POLL_MS", 1000, 200);
  const rpcTimeoutMs = parseOptionalPositiveIntEnv(env, "SOL_JITO_RPC_TIMEOUT_MS", 8000, 500);

  const rawRpcUrls = [env.SOL_RPC_PRIMARY_URL, env.SOL_RPC_FALLBACK_URL, env.SOL_RPC_URLS]
    .filter(Boolean)
    .join(",");
  const rpcUrls = rawRpcUrls
    ? rawRpcUrls
        .split(/[,\s]+/)
        .map((s) => s.trim())
        .filter(Boolean)
    : [DEFAULT_PUBLIC_SOL_RPC_URL];

  const jitoBlockEngineUrl = String(
    env.JITO_BLOCK_ENGINE_URL || "https://mainnet.block-engine.jito.wtf",
  ).trim();

  const urgencyRaw = String(env.SOL_JITO_URGENCY_TIER || URGENCY_TIERS.COMPETITIVE)
    .trim()
    .toLowerCase();
  const urgencyTier = Object.values(URGENCY_TIERS).includes(urgencyRaw)
    ? urgencyRaw
    : URGENCY_TIERS.COMPETITIVE;

  return {
    stateDir,
    statusPath: path.join(stateDir, "keeper_status.json"),
    sampleStatusPath: path.join(stateDir, "keeper_status.sample.json"),
    eventsPath: path.join(stateDir, "events.jsonl"),
    haltPath: path.join(stateDir, "HALT"),
    breakerStatePath: path.join(stateDir, "breaker_state.json"),
    pollMs,
    rpcTimeoutMs,
    rpcUrls,
    jitoBlockEngineUrl,
    useSample: Boolean(overrides.useSample),
    maxLogBytes: parseOptionalPositiveIntEnv(env, "SOL_JITO_MAX_LOG_BYTES", 2 * 1024 * 1024, 1024),
    maxLogFiles: parseOptionalPositiveIntEnv(env, "SOL_JITO_MAX_LOG_FILES", 5, 1),
    breakerWindowS: parseOptionalPositiveIntEnv(env, "SOL_JITO_BREAKER_WINDOW_S", 3600, 10),
    maxRollingFailures: parseOptionalPositiveIntEnv(env, "SOL_JITO_MAX_ROLLING_FAILURES", 10, 1),
    maxConsecutiveFailures: parseOptionalPositiveIntEnv(
      env,
      "SOL_JITO_MAX_CONSECUTIVE_FAILURES",
      4,
      1,
    ),
    jitoConfig: {
      tipFloorP50Lamports: parseOptionalBigIntEnv(env, "SOL_JITO_TIP_FLOOR_P50_LAMPORTS", 15_000n, {
        min: 0n,
      }),
      tipFloorP75Lamports: parseOptionalBigIntEnv(env, "SOL_JITO_TIP_FLOOR_P75_LAMPORTS", 60_000n, {
        min: 0n,
      }),
      tipFloorP95Lamports: parseOptionalBigIntEnv(
        env,
        "SOL_JITO_TIP_FLOOR_P95_LAMPORTS",
        250_000n,
        { min: 0n },
      ),
      microLamportsPerCu: parseOptionalBigIntEnv(env, "SOL_JITO_MICRO_LAMPORTS_PER_CU", 25_000n, {
        min: 0n,
      }),
      targetTipShareBp: parseOptionalBigIntEnv(
        env,
        "SOL_JITO_TARGET_TIP_SHARE_BP",
        DEFAULT_TARGET_TIP_SHARE_BP,
        { min: 0n, max: 10_000n },
      ),
      maxTipShareBp: parseOptionalBigIntEnv(
        env,
        "SOL_JITO_MAX_TIP_SHARE_BP",
        DEFAULT_MAX_TIP_SHARE_BP,
        { min: 1n, max: 9_500n },
      ),
      minProfitLamports: parseOptionalBigIntEnv(
        env,
        "SOL_JITO_MIN_PROFIT_LAMPORTS",
        DEFAULT_MIN_PROFIT_LAMPORTS,
        { min: 1n },
      ),
      maxSlotLag: parseOptionalBigIntEnv(env, "SOL_JITO_MAX_SLOT_LAG", DEFAULT_MAX_SLOT_LAG, {
        min: 0n,
      }),
      solPriceUsdMicros: parseOptionalBigIntEnv(
        env,
        "SOL_JITO_SOL_PRICE_USD_MICROS",
        DEFAULT_SOL_PRICE_USD_MICROS,
        { min: 1n },
      ),
      urgencyTier,
    },
  };
}

/**
 * Executes a single strictly disarmed, read-only Solana Jito scan cycle.
 */
export async function runScanOnce({
  env = process.env,
  config = null,
  breaker = null,
  rpcClient = null,
  obligations = null,
  lstOpportunities = null,
  nowFn = () => Date.now(),
} = {}) {
  // 1. Hard fail-closed disarmed guard BEFORE any I/O
  enforceDisarmedMode(env);

  const cfg = config || loadRunnerConfig(env);
  const safetyBreaker =
    breaker ||
    createSolanaSafetyBreaker({
      statePath: cfg.breakerStatePath,
      haltPath: cfg.haltPath,
      windowS: cfg.breakerWindowS,
      maxRollingFailures: cfg.maxRollingFailures,
      maxConsecutiveFailures: cfg.maxConsecutiveFailures,
      nowFn,
    });

  const scanAtMs = nowFn();
  let breakerStatus = safetyBreaker.check();
  let rpcHead = null;
  let rpcError = null;
  let activeRpc = rpcClient;

  // 2. Query read-only Solana RPC head when NOT in offline --sample mode and NOT halted
  if (!cfg.useSample && breakerStatus.ok) {
    try {
      if (!activeRpc) {
        activeRpc = createSolanaReadOnlyRpcClient({
          rpcUrls: cfg.rpcUrls,
          timeoutMs: cfg.rpcTimeoutMs,
          env,
        });
      }
      rpcHead = await activeRpc.fetchChainHead("confirmed");
      breakerStatus = safetyBreaker.recordSuccess();
    } catch (err) {
      rpcError = errText(err, 220);
      breakerStatus = safetyBreaker.recordFailure({
        kind: "SOL_RPC_READ_ERROR",
        detail: rpcError,
        revertBurnLamports: 0n,
      });
    }
  } else if (cfg.useSample) {
    // Deterministic offline chain head matching built-in sample fixtures (zero network I/O)
    rpcHead = {
      slot: 310_000_102n,
      blockHeight: 289_500_044n,
      blockhash: "SampleDeterministicBlockhash1111111111111111",
      lastValidBlockHeight: 289_500_194n,
      recentFeeSamples: 16,
      p50MicroLamportsPerCu: 18_000n,
      p75MicroLamportsPerCu: 25_000n,
      syntheticSample: true,
    };
  }

  // 3. Build scan context
  const effectiveJitoConfig = {
    ...cfg.jitoConfig,
    currentSlot: rpcHead?.slot ?? null,
    microLamportsPerCu:
      rpcHead && rpcHead.p75MicroLamportsPerCu > 0n
        ? rpcHead.p75MicroLamportsPerCu
        : cfg.jitoConfig.microLamportsPerCu,
  };

  const lendingInputs = Array.isArray(obligations)
    ? obligations
    : cfg.useSample
      ? SAMPLE_LENDING_OBLIGATIONS
      : [];
  const lstInputs = Array.isArray(lstOpportunities)
    ? lstOpportunities
    : cfg.useSample
      ? SAMPLE_LST_CLMM_OPPORTUNITIES
      : [];

  let lendingSummary = {
    scannedCount: 0,
    executableCount: 0,
    blockedDriftCount: 0,
    skippedCount: 0,
    best: null,
    results: [],
  };
  let lstSummary = {
    scannedCount: 0,
    executableCount: 0,
    blockedDriftCount: 0,
    skippedCount: 0,
    best: null,
    results: [],
  };
  const guardDecisions = [];

  if (breakerStatus.ok && !rpcError) {
    lendingSummary = scanLendingLiquidations(lendingInputs, effectiveJitoConfig);
    lstSummary = scanLstClmmOpportunities(lstInputs, effectiveJitoConfig);

    const candidates = [
      ...lendingSummary.results.filter((r) => r.executable),
      ...lstSummary.results.filter((r) => r.executable),
    ];

    for (const cand of candidates) {
      guardDecisions.push(
        evaluateDryRunGuard({
          opportunity: cand,
          env,
          breaker: safetyBreaker,
        }),
      );
    }
  }

  const totalExecutableNetLamports = [
    ...lendingSummary.results.filter((r) => r.executable),
    ...lstSummary.results.filter((r) => r.executable),
  ].reduce((acc, r) => acc + r.netProfitLamports, 0n);

  const statusPayload = {
    schema: SCHEMA,
    updatedUtc: new Date(scanAtMs).toISOString(),
    timestampMs: scanAtMs,
    mode: "DISARMED_DRY_RUN_ONLY",
    sampleMode: cfg.useSample,
    liveArmed: false,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    zeroRevertBurnModel: true,
    revertTipBurnLamports: "0",
    blockedProtocols: ["drift", "drift_v2", "dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH"],
    verifiedLendingProtocols: Object.keys(VERIFIED_LENDING_PROTOCOLS),
    supportedLsts: Object.keys(SUPPORTED_LSTS),
    verifiedClmmVenues: Object.keys(VERIFIED_CLMM_VENUES),
    rpcEndpoints: activeRpc ? activeRpc.redactedUrls : cfg.rpcUrls.map(redactUrl),
    jitoBlockEngineEndpoint: redactUrl(cfg.jitoBlockEngineUrl),
    rpcHead,
    rpcError,
    breaker: breakerStatus,
    jitoEconomics: {
      maxTxComputeUnits: SOL_MAX_TX_COMPUTE_UNITS.toString(),
      urgencyTier: effectiveJitoConfig.urgencyTier,
      tipFloorP50Lamports: effectiveJitoConfig.tipFloorP50Lamports.toString(),
      tipFloorP75Lamports: effectiveJitoConfig.tipFloorP75Lamports.toString(),
      tipFloorP95Lamports: effectiveJitoConfig.tipFloorP95Lamports.toString(),
      maxTipShareBp: effectiveJitoConfig.maxTipShareBp.toString(),
      minProfitLamports: effectiveJitoConfig.minProfitLamports.toString(),
      microLamportsPerCu: effectiveJitoConfig.microLamportsPerCu.toString(),
    },
    engines: {
      lendingLiquidations: {
        scannedCount: lendingSummary.scannedCount,
        executableCount: lendingSummary.executableCount,
        blockedDriftCount: lendingSummary.blockedDriftCount,
        skippedCount: lendingSummary.skippedCount,
        bestId: lendingSummary.best?.obligationId || null,
        bestProtocol: lendingSummary.best?.protocol || null,
        bestNetProfitLamports: lendingSummary.best?.netProfitLamports?.toString() || "0",
        bestNetProfitSol: lendingSummary.best?.netProfitSol || "0",
        bestNetProfitUsd: lendingSummary.best?.netProfitUsd || "0",
      },
      sanctumLstClmm: {
        scannedCount: lstSummary.scannedCount,
        executableCount: lstSummary.executableCount,
        blockedDriftCount: lstSummary.blockedDriftCount,
        skippedCount: lstSummary.skippedCount,
        bestId: lstSummary.best?.opportunityId || null,
        bestLst: lstSummary.best?.lstSymbol || null,
        bestVenue: lstSummary.best?.dexVenue || null,
        bestDirection: lstSummary.best?.direction || null,
        bestNetProfitLamports: lstSummary.best?.netProfitLamports?.toString() || "0",
        bestNetProfitSol: lstSummary.best?.netProfitSol || "0",
        bestNetProfitUsd: lstSummary.best?.netProfitUsd || "0",
      },
    },
    aggregateExecutableNetProfitLamports: totalExecutableNetLamports.toString(),
    aggregateExecutableNetProfitSol: formatLamportsAsSol(totalExecutableNetLamports),
    dryRunGuardDecisionsCount: guardDecisions.length,
    broadcastsAttempted: 0,
  };

  atomicWriteJson(cfg.statusPath, statusPayload, 2);
  if (cfg.useSample) {
    atomicWriteJson(cfg.sampleStatusPath, statusPayload, 2);
  }
  appendRotatedEvent(
    cfg.eventsPath,
    {
      ts: new Date(scanAtMs).toISOString(),
      event: breakerStatus.ok ? (rpcError ? "SCAN_RPC_ERROR" : "SCAN_COMPLETE") : "SCAN_HALTED",
      sampleMode: cfg.useSample,
      halted: !breakerStatus.ok,
      haltReason: breakerStatus.reason,
      rpcError,
      slot: rpcHead?.slot?.toString() || null,
      lendingExecutable: lendingSummary.executableCount,
      lendingBlockedDrift: lendingSummary.blockedDriftCount,
      lstClmmExecutable: lstSummary.executableCount,
      lstClmmBlockedDrift: lstSummary.blockedDriftCount,
      aggregateNetProfitLamports: totalExecutableNetLamports.toString(),
      revertTipBurnLamports: "0",
      broadcastsAttempted: 0,
    },
    { maxBytes: cfg.maxLogBytes, maxFiles: cfg.maxLogFiles },
  );

  return {
    status: statusPayload,
    lendingSummary,
    lstSummary,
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
    // Hard fail-closed check BEFORE any CLI/RPC/file side effects
    enforceDisarmedMode(env);
    cli = parseCliArgs(argv);
    cfg = loadRunnerConfig(env, {
      pollMs: cli.pollMs,
      stateDir: cli.stateDir,
      useSample: cli.useSample,
    });
  } catch (err) {
    const code = err instanceof LiveArmViolationError ? 2 : 1;
    process.stderr.write(`[sol_jito_runner] FATAL: ${errText(err, 240)}\n`);
    process.exitCode = code;
    return { ok: false, exitCode: code, error: errText(err, 240) };
  }

  const breaker = createSolanaSafetyBreaker({
    statePath: cfg.breakerStatePath,
    haltPath: cfg.haltPath,
    windowS: cfg.breakerWindowS,
    maxRollingFailures: cfg.maxRollingFailures,
    maxConsecutiveFailures: cfg.maxConsecutiveFailures,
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
        process.stderr.write(`[sol_jito_runner] scan error: ${errText(err, 200)}\n`);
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
    process.stderr.write(`[sol_jito_runner] unhandled error: ${errText(err, 240)}\n`);
    process.exitCode = 1;
  });
}
