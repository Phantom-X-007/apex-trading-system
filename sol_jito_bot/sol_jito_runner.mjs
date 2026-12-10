/**
 * APEX Wave 19-A — Unified Solana Jito Atomic Zero-Revert-Burn Scanner Runner
 * (Wave 58 PR-B9, Lane B: full-live armed execution, disarmed by default).
 *
 * Standalone runner:
 *   - ZERO external runtime dependencies (Node 22 ESM built-ins + global fetch ONLY).
 *   - DISARMED BY DEFAULT: `SOL_JITO_LIVE_ARMED` unset or "0" keeps the scanner / shadow runner exactly as before:
 *     no key is read, no lock is taken, nothing is signed or broadcast (`broadcastsAttempted === 0`). Any value other
 *     than "0" / "1" exits 2 before any I/O, and so do the offline modes (`--sample`, `--emit-shadow-telemetry`) when armed.
 *   - ARMED (`SOL_JITO_LIVE_ARMED=1`): `sol_live_executor.mjs` runs the fail-closed preflight (https RPC + Block
 *     Engine, Ed25519 key, signer lock, mainnet genesis, fresh SOL balance, fresh blockhash, no GLOBAL_HALT / HALT,
 *     verified tip accounts) and exits 2 on any refusal; afterwards each scan's executable candidates go through the
 *     shared live pipeline (atomic v0 flash-loan transaction with the Jito tip inside, simulateTransaction with
 *     sigVerify, durable pre-send journal, Jito `sendBundle`, lookup-first reconciliation). This runner never signs or
 *     broadcasts itself; the scanners below always receive a keyless, disarmed environment (`deriveScannerEnv`).
 *   - READ-ONLY SCAN RPC: uses `createSolanaReadOnlyRpcClient` (8 allowlisted read-only methods).
 *   - DRIFT STRICTLY BLOCKED: Kamino Lend (`klend`), MarginFi (`marginfi`), Save (`save`),
 *     Sanctum Infinity (`JitoSOL`/`mSOL`/`bSOL`/`INF`/`dSOL`) + Orca/Raydium/Meteora/Phoenix ONLY.
 *   - OPT-IN `--live-catalog` (Wave 27 PR 1): read-only pool discovery + account hydration + 2-4 hop
 *     route-graph pre-screen. Never combined with `--sample`; off by default so `--sample`, `--once`
 *     and every existing test stay deterministic. Adds a `liveCatalog` block to the status only when on.
 *   - ATOMIC STATE: writes `state/paper/sol_jito_bot/keeper_status.json`,
 *     `state/paper/sol_jito_bot/keeper_status.sample.json` (in `--sample` mode), and rotated
 *     `state/paper/sol_jito_bot/events.jsonl`.
 *   - W67 (Lane B):
 *     SPEED-2 / R-230: the armed loop runs the same speed stack as the disarmed soak (background blockhash / fee / leader
 *       cache, leader-aware tip controller, contract- and self-test-verified native N-API kernels), built from the keyless
 *       scanner env; every cache read fails closed on staleness and falls back to the RPC head.
 *     SOLJITO-1: `live_opportunity_producer.mjs` sizes exact zero-collateral KLend flash borrows from a read-only pool snapshot
 *       (`SOL_JITO_POOL_SNAPSHOT_FILE`) and feeds the scan when the opportunity file is absent, or supplements it (file entries win
 *       on an id collision; explicit inputs and `--sample` are untouched). One deep-pool slippage figure
 *       (`SOL_JITO_LST_SLIPPAGE_BPS`, default 8 bp) prices scanner, producer and, unless `SOL_JITO_LIVE_SLIPPAGE_BPS` is set,
 *       the live Jupiter legs.
 *     SOLJITO-9 / R-225: armed cycles walk the top `SOL_JITO_MAX_CANDIDATES_PER_CYCLE` (default 5, 1..16) candidates by net
 *       profit (then id) until one bundle is sent, so a refused #1 no longer starves #2..#K; only confirmed sends count against
 *       `SOL_JITO_MAX_SUBMISSIONS_PER_CYCLE`, and any global refusal (halt, gas, blockhash, pending cap, latch) or a send of
 *       unconfirmed outcome stops the walk.
 *     Producer, speed stack and native kernels only ever receive the keyless scanner env (`deriveScannerEnv`), armed or not;
 *       a key-bearing env reaching them raises `LiveArmViolationError` and the process exits 2.
 */

import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import {
  DEFAULT_MAX_SLOT_LAG,
  DEFAULT_STATE_DIR,
  LIVE_BROADCAST_CAPABLE,
  LiveArmViolationError,
  SOL_BASE_SIGNATURE_FEE_LAMPORTS,
  SOL_MAX_TX_COMPUTE_UNITS,
  appendRotatedEvent,
  atomicWriteFile,
  atomicWriteJson,
  checkSlotFreshness,
  createCoalescedLoop,
  createSolanaReadOnlyRpcClient,
  createSolanaSafetyBreaker,
  enforceDisarmedMode,
  errText,
  evaluateDryRunGuard,
  formatLamportsAsSol,
  formatUsdMicros,
  isBlockedProtocol,
  lamportsToUsdMicrosDown,
  redactUrl,
  serializeJsonSafe,
  toStrictBigInt,
} from "./sol_rpc_safety.mjs";
import { SoakMetrics, elapsedMs } from "../keepers_evm/soak_metrics.mjs";
import { createPushHeadGate, createPushTriggerSet, drainInFlight, SHUTDOWN_DRAIN_TIMEOUT_EXIT_CODE, SHUTDOWN_DRAIN_TIMEOUT_MS } from "../keepers_evm/push_trigger.mjs";
import { createLoopbackBusTrigger } from "../keepers_evm/loopback_bus_trigger.mjs";
import {
  DEFAULT_MAX_TIP_SHARE_BP,
  DEFAULT_MIN_PROFIT_LAMPORTS,
  DEFAULT_SOL_PRICE_USD_MICROS,
  DEFAULT_TARGET_TIP_SHARE_BP,
  TIP_FLOOR_SOURCES,
  URGENCY_TIERS,
} from "./jito_tip_engine.mjs";
import {
  KAMINO_MAIN_MARKET,
  KAMINO_U64_MAX,
  SAMPLE_LENDING_OBLIGATIONS,
  VERIFIED_LENDING_PROTOCOLS,
  scanLendingLiquidations,
} from "./lending_liq_scanner.mjs";
import { createKlendFeedRpcClient, createKlendLiquidationFeed, evaluateKlendObligation } from "./kamino_liquidation_feed.mjs";
import { encodeVerifiedKlendLiquidation } from "./klend_liquidation_encoder.mjs";
import {
  DEFAULT_LST_SLIPPAGE_BUFFER_BP,
  SAMPLE_LST_CLMM_OPPORTUNITIES,
  SUPPORTED_LSTS,
  VERIFIED_CLMM_VENUES,
  scanLstClmmOpportunities,
} from "./lst_clmm_scanner.mjs";
import {
  TRIANGULAR_KIND,
  createLiveOpportunityProducer,
  createPoolSnapshotFileSource,
  loadProducerConfig,
} from "./live_opportunity_producer.mjs";
import {
  USDC_MINT,
  WSOL_MINT,
  createPoolDiscoveryFeeder,
} from "./pool_discovery_feeder.mjs";
import { RouteGraph } from "./route_graph.mjs";
import {
  BENCHMARK_5HOP_KAMINO_ALTS,
  BENCHMARK_5HOP_KAMINO_INSTRUCTIONS,
  DEFAULT_STAKED_ENDPOINTS,
  JITO_MIN_TIP_LAMPORTS,
  SCHEMA as ALT_ADAPTER_SCHEMA,
  SOLANA_MAX_TX_BYTES,
  createAltLookupResolver,
  packSolanaV0AltTransaction,
  planMultiLandSubmission,
  scoreShredstreamSwqosRouting,
  validateJitoTipBounds,
} from "./alt_shredstream_adapter.mjs";
import { LeaderScheduleTipController, ROUTE_MODES } from "./leader_tip_controller.mjs";
import {
  DeterministicFailureCache,
  ExactHopQuoteCache,
  canonicalDependencyVersion,
  exactHopQuoteKey,
} from "./route_optimizer_cache.mjs";
import { verifyPreSimInvariants } from "./unsigned_tx_verifier.mjs";
import { createBlockhashLeaderCache, createLeaderScheduleReader } from "./blockhash_leader_cache.mjs";
import {
  SpeedKernelRefusal,
  evalJitoEvLamports,
  keylessEnv,
  loadNativeSpeedKernels,
  nativeSpeedStatus,
  normalizeCpmmPool,
  normalizeClmmPool,
  normalizeDlmmPool,
  solanaClmmQuote,
  solanaCpmmQuote,
  solanaDlmmQuote,
} from "./native_speed_kernels.mjs";
import { LiveExecutionRefusal, deriveScannerEnv, readLiveArmFlag } from "./jito_bundle_broadcaster.mjs";
import {
  DEFAULT_FLASH_MAX_TIP_LAMPORTS,
  RESIZE_BUDGET_MS_MAX,
  RESIZE_BUDGET_MS_MIN,
  SOL_ARMED_KEY,
  calibrateFlashArbTipLamports,
  createSolLiveRuntime,
  parseMaxBorrowLamportsEnv,
  parseResizeBudgetMsEnv,
  readLiveTriangularFlag,
  readOpportunitySnapshot,
  validateTriangularOpportunity,
} from "./sol_live_executor.mjs";
import {
  DRIFT_DSOL_MINT,
  POOL_SNAPSHOT_SCHEMA as LIVE_POOL_SNAPSHOT_SCHEMA,
  SNAPSHOT_READ_ONLY_RPC_METHODS,
  createSnapshotRpcClient,
  fetchLivePoolSnapshot,
  isDriftLst,
  normalizeWriterConfig,
  serializeSnapshot,
  writeLivePoolSnapshotAtomic,
} from "./live_pool_snapshot_writer.mjs";
import { createLiveTipFloorFeed, fixedTipFloorStatus, readLiveTipFloorFlag } from "./jito_tip_floor_feed.mjs";
import { simulateKlendLiquidationLeg } from "./klend_liquidation_shadow.mjs";

const __filename = fileURLToPath(import.meta.url);

export const SCHEMA = "apex.sol_jito_bot.keeper_status.v1";
// Wave 61 B10: process-lifetime soak totals embedded in keeper_status.json (observation only, never raises).
const SOL_JITO_SOAK_METRICS = new SoakMetrics();
export const SHADOW_TELEMETRY_SCHEMA = "apex.sol_jito_bot.shadow_replay_summary.v1";

// Public read-only Solana mainnet fallback (never contains private tokens)
export const DEFAULT_PUBLIC_SOL_RPC_URL = "https://api.mainnet-beta.solana.com";

export function parseCliArgs(argv = []) {
  let once = false;
  let useSample = false;
  let liveCatalog = false;
  let pollMs = null;
  let stateDir = null;
  let emitShadowTelemetryDir = null;

  for (let i = 0; i < argv.length; i++) {
    const arg = String(argv[i]);
    if (arg === "--once") {
      once = true;
    } else if (arg === "--live-catalog") {
      liveCatalog = true;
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
    } else if (arg === "--emit-shadow-telemetry") {
      const next = argv[++i];
      if (!next || String(next).startsWith("--")) {
        throw new RangeError("--emit-shadow-telemetry requires a target directory path");
      }
      emitShadowTelemetryDir = path.resolve(String(next));
      once = true;
    } else if (arg.startsWith("--emit-shadow-telemetry=")) {
      const val = arg.slice("--emit-shadow-telemetry=".length);
      if (!val) {
        throw new RangeError("--emit-shadow-telemetry requires a target directory path");
      }
      emitShadowTelemetryDir = path.resolve(val);
      once = true;
    } else {
      throw new RangeError(`Unknown CLI flag: ${redactUrl(arg).slice(0, 64)}`);
    }
  }

  if (liveCatalog && useSample) {
    throw new RangeError("--live-catalog cannot be combined with --sample (sample mode is offline)");
  }
  if (liveCatalog && emitShadowTelemetryDir) {
    throw new RangeError("--live-catalog cannot be combined with --emit-shadow-telemetry (shadow telemetry is offline)");
  }

  // Optional flags are only attached when requested so the default parse shape is unchanged.
  return {
    once,
    useSample,
    pollMs,
    stateDir,
    ...(liveCatalog ? { liveCatalog: true } : {}),
    ...(emitShadowTelemetryDir ? { emitShadowTelemetryDir } : {}),
  };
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

/**
 * #766 round 3/4: SOL_JITO_MAX_BORROW_LAMPORTS / SOL_JITO_RESIZE_BUDGET_MS use the executor's strict parsers (one parser for
 * runner config, live runtime preflight and producer). Malformed ("12.5", "1e10", "-1", "0", "12 SOL") refuses startup.
 */
export { RESIZE_BUDGET_MS_MIN, RESIZE_BUDGET_MS_MAX };
const parseMaxBorrowLamports = parseMaxBorrowLamportsEnv;
const parseResizeBudgetMs = parseResizeBudgetMsEnv;

export const DEFAULT_MAX_CANDIDATES_PER_CYCLE = 5;
export const MAX_CANDIDATES_PER_CYCLE_CEILING = 16;

/** SOLJITO-9: how many ranked candidates one armed cycle may try (strict integer 1..16, default 5). */
function parseMaxCandidatesPerCycle(env) {
  const raw = env?.SOL_JITO_MAX_CANDIDATES_PER_CYCLE;
  if (raw === undefined || String(raw).trim() === "") return DEFAULT_MAX_CANDIDATES_PER_CYCLE;
  const s = String(raw).trim();
  const n = /^\d{1,3}$/.test(s) ? Number(s) : NaN;
  if (!Number.isSafeInteger(n) || n < 1 || n > MAX_CANDIDATES_PER_CYCLE_CEILING) {
    throw new RangeError(`SOL_JITO_MAX_CANDIDATES_PER_CYCLE must be an integer in [1, ${MAX_CANDIDATES_PER_CYCLE_CEILING}]`);
  }
  return n;
}

/** Bundles one cycle may SEND: the executor's own `SOL_JITO_MAX_SUBMISSIONS_PER_CYCLE` rule (1..4, default 1), mirrored. */
function parseMaxSendsPerCycle(env) {
  return Math.max(1, Math.min(4, Number.parseInt(env?.SOL_JITO_MAX_SUBMISSIONS_PER_CYCLE ?? "1", 10) || 1));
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
    liveCatalog: Boolean(overrides.liveCatalog),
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
    maxCandidatesPerCycle: parseMaxCandidatesPerCycle(env),
    maxSendsPerCycle: parseMaxSendsPerCycle(env),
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
      // SOLJITO-1: one deep-pool slippage figure for scanner, producer and (by default) the live Jupiter legs.
      lstSlippageBufferBp: parseOptionalBigIntEnv(env, "SOL_JITO_LST_SLIPPAGE_BPS", DEFAULT_LST_SLIPPAGE_BUFFER_BP, {
        min: 0n,
        max: 500n,
      }),
      // SOLJITO-6: optional absolute per-bundle tip ceiling (unset = share-of-profit tip only, never a flat low cap).
      maxTipLamports: parseOptionalBigIntEnv(env, "SOL_JITO_MAX_TIP_LAMPORTS", null, { min: 1_000n }),
      // #766 round 3: operator borrow cap (scanner + executor final-borrow ceiling) and the re-size budget. Absent keys
      // keep the defaults (no operator cap; 400 ms budget).
      ...(() => {
        const maxBorrowLamports = parseMaxBorrowLamports(env);
        const resizeBudgetMs = parseResizeBudgetMs(env);
        return { ...(maxBorrowLamports !== null ? { maxBorrowLamports } : {}), ...(resizeBudgetMs !== null ? { resizeBudgetMs } : {}) };
      })(),
    },
    // W68: live Jito tip floor (background read; fixed floors above when off, missing, failed, malformed or stale).
    liveTipFloor: {
      enabled: readLiveTipFloorFlag(env),
      maxAgeMs: parseOptionalPositiveIntEnv(env, "SOL_JITO_LIVE_TIP_FLOOR_MAX_AGE_MS", 60_000, 1_000),
      refreshMs: parseOptionalPositiveIntEnv(env, "SOL_JITO_LIVE_TIP_FLOOR_REFRESH_MS", 10_000, 1_000),
    },
  };
}

/**
 * The background live tip-floor feed for a loop run: null in --once (PR #748: no background cache to warm, so nothing is
 * built, no timer and no fetch), in --sample, or when SOL_JITO_LIVE_TIP_FLOOR is off.
 */
export function buildRunnerTipFloorFeed(cfg, deps = {}, fetchImpl = globalThis.fetch, { once = false } = {}) {
  if (once) return null;
  if (deps.tipFloorFeed !== undefined) return deps.tipFloorFeed;
  if (cfg.useSample || !cfg.liveTipFloor?.enabled) return null;
  return createLiveTipFloorFeed({ fetchImpl, maxAgeMs: cfg.liveTipFloor.maxAgeMs, refreshMs: cfg.liveTipFloor.refreshMs });
}

export const LIVE_CATALOG_GRAPH_BASES = Object.freeze([WSOL_MINT, USDC_MINT]);
/**
 * Live-data ceiling on a cycle's fee-adjusted SPOT edge (10%, in route_graph SCORE_SCALE = 1e12). A real
 * read-only run showed 199 of 569 quotable cycles above 10% on thin / stale catalog prices; anything above
 * the ceiling is treated as bad data (IMPLAUSIBLE), consistent with "high Sharpe is a bug until proven".
 */
export const LIVE_CATALOG_MAX_PLAUSIBLE_SCORE = 100_000_000_000n;

/**
 * Wave 27 PR 1 read-only stage: discovery feeder -> on-chain hydration -> 2-4 hop route graph
 * pre-screen. Pure reporting: it never plans, signs or sends anything.
 */
export async function runLiveCatalogStage({
  feeder,
  rpc,
  headSlot,
  graphBases = LIVE_CATALOG_GRAPH_BASES,
  maxPlausibleScoreScaled = LIVE_CATALOG_MAX_PLAUSIBLE_SCORE,
  force = false,
} = {}) {
  const refreshed = await feeder.refresh({
    headSlot,
    getHeadSlot: () => rpc.getSlot("confirmed"),
    force,
  });
  const venues = {};
  const unpricedByVenue = {};
  for (const p of refreshed.pools) {
    venues[p.venue] = (venues[p.venue] ?? 0) + 1;
    if (!p.priced) unpricedByVenue[p.venue] = (unpricedByVenue[p.venue] ?? 0) + 1;
  }
  // Fail closed: pools without a verifiable price never enter route enumeration (they would also crowd
  // priced routes out of the per-first-mint caps, since their TVL sorts first).
  const pricedPools = refreshed.pools.filter((p) => p.priced);
  const graphs = {};
  const topCandidates = [];
  for (const base of graphBases) {
    const graph = new RouteGraph(pricedPools, {
      baseMint: base,
      mintTransferFeePpm: refreshed.mintTransferFeePpm,
      maxPlausibleScoreScaled,
    });
    graphs[base] = graph.summary();
    for (const route of graph.quotable(5)) {
      topCandidates.push({
        baseMint: base,
        routeId: route.id,
        hopCount: route.hopCount,
        scoreScaled: route.scoreScaled,
      });
    }
  }
  return {
    enabled: true,
    ok: refreshed.ok,
    readOnly: true,
    wallClockTtlUsed: false,
    headSlot: refreshed.headSlot,
    catalogSlot: refreshed.catalogSlot,
    catalogRefetched: refreshed.catalogRefetched,
    sources: refreshed.sources,
    verifiedPoolCount: refreshed.pools.length,
    verifiedPoolsByVenue: venues,
    pricedPoolCount: pricedPools.length,
    unpricedPoolsByVenue: unpricedByVenue,
    rejections: {
      counts: refreshed.rejections.counts,
      samples: refreshed.rejections.samples.slice(0, 10),
    },
    hydration: refreshed.hydration,
    graphs,
    // Coarse catalog-price screen output, ordered best-first. NOT an executable edge: no depth, impact,
    // tick-liquidity or on-chain state has been quoted yet.
    topCandidates: topCandidates.slice(0, 10),
    notice: "prescreen-only: catalog spot prices; no depth/impact/on-chain quote; not executable",
    maxPlausibleScoreScaled,
    error: refreshed.error,
  };
}

function sortCanonicalJson(value) {
  if (value === null || value === undefined) return null;
  if (typeof value === "bigint") return value.toString();
  if (Array.isArray(value)) return value.map(sortCanonicalJson);
  if (typeof value === "object") {
    const out = {};
    for (const key of Object.keys(value).sort()) {
      out[key] = sortCanonicalJson(value[key]);
    }
    return out;
  }
  return value;
}

function canonicalCompactJson(value) {
  return JSON.stringify(sortCanonicalJson(value));
}

function sha256Hex(text) {
  return crypto.createHash("sha256").update(text, "utf8").digest("hex");
}

function formatIsoUtcSeconds(ms) {
  const iso = new Date(ms).toISOString();
  return `${iso.slice(0, 19)}Z`;
}

function buildInstructionsFromOpportunity(opportunity) {
  const planSteps = Array.isArray(opportunity?.atomicV0Plan?.instructions)
    ? opportunity.atomicV0Plan.instructions
    : null;
  if (planSteps && planSteps.length > 0) {
    return planSteps.map((step, idx) => {
      const programId = String(step.program || step.venue || `prog_step_${idx}`);
      const accts = [["fee_payer_signer", true, true]];
      if (step.venue) accts.push([`venue_${String(step.venue)}`, false, true]);
      if (step.obligationId) accts.push([`obl_${String(step.obligationId)}`, false, true]);
      if (step.lstMint) accts.push([`mint_${String(step.lstMint)}`, false, false]);
      if (step.tipAccount) accts.push([`tip_${String(step.tipAccount)}`, false, true]);
      return { programId, accounts: accts, dataBytes: 24 };
    });
  }
  const prog = String(
    opportunity?.programId ||
      opportunity?.protocol ||
      opportunity?.dexVenue ||
      "prog_sol_jito_shadow",
  );
  return [
    {
      programId: prog,
      accounts: [
        ["fee_payer_signer", true, true],
        [`acct_${String(opportunity?.obligationId || opportunity?.opportunityId || "shadow")}`, false, true],
      ],
      dataBytes: 24,
    },
  ];
}

function deriveOpportunityParams(opportunity, jitoConfig = {}) {
  const isLending = opportunity?.kind === "SOL_LENDING_LIQUIDATION";
  const routeId = String(
    opportunity?.obligationId || opportunity?.opportunityId || "sol_jito_shadow_bundle",
  );
  const venues = [];
  if (opportunity?.protocol) venues.push(String(opportunity.protocol));
  if (opportunity?.swapVenue) venues.push(String(opportunity.swapVenue));
  if (opportunity?.dexVenue) venues.push(String(opportunity.dexVenue));
  if (opportunity?.sanctumVenue) venues.push(String(opportunity.sanctumVenue));
  const resolvedVenues = venues.length > 0 ? [...new Set(venues)] : ["raydium_clmm"];

  const flashRaw = String(opportunity?.flashProvider || "klend").trim().toLowerCase();
  const flashLender = flashRaw === "klend" ? "kamino" : flashRaw;
  const flashFeeLamports = opportunity?.flashFeeLamports ?? 0n;
  const flashFee = opportunity?.kaminoFlash;
  const uncappedFeePpm = flashFee?.uncappedFeeRatePpm
    ?? (typeof flashFee?.effectiveFeeBpCeil === "bigint" ? flashFee.effectiveFeeBpCeil * 100n : null);
  const flashFeePpm = flashLender === "kamino"
    ? (flashFee?.withinFeeCeiling === true && uncappedFeePpm > 100n ? 100n : uncappedFeePpm ?? 100n)
    : 0n;
  const grossEvLamports = opportunity?.surplusBeforeFlashLamports
    ?? (typeof opportunity?.grossProfitLamports === "bigint" ? opportunity.grossProfitLamports + flashFeeLamports : 0n);

  return {
    routeId,
    venues: resolvedVenues,
    flashLender,
    flashFeePpm,
    flashFeeLamports,
    grossEvLamports,
    baseFeeLamports: opportunity?.jito?.baseFeeLamports ?? SOL_BASE_SIGNATURE_FEE_LAMPORTS,
    priorityFeeLamports: opportunity?.jito?.priorityFeeLamports ?? 15_000n,
    minNetProfitLamports: jitoConfig.minProfitLamports ?? DEFAULT_MIN_PROFIT_LAMPORTS,
    competitorP75TipLamports: jitoConfig.tipFloorP75Lamports ?? 60_000n,
    proposedTipLamports:
      typeof opportunity?.jito?.optimalTipLamports === "bigint"
        ? opportunity.jito.optimalTipLamports
        : null,
    maxTipShareBp: jitoConfig.maxTipShareBp ?? DEFAULT_MAX_TIP_SHARE_BP,
    opportunityKind: isLending ? "liquidation" : "atomic_arb",
    instructions: buildInstructionsFromOpportunity(opportunity),
  };
}

/**
 * Wave 42-C — Next-Gen Shadow Bundle Gate wiring `alt_shredstream_adapter.mjs` directly into
 * `sol_jito_runner.mjs`:
 *   1. Enforces `SOL_JITO_LIVE_ARMED=0` fail-closed before any evaluation.
 *   2. Runs v0 Address Lookup Table (ALT) compression & strictly rejects legacy routes > 1,232 B
 *      unless ALT-compressed <= 1,232 B (with Drift permanently hard-blocked).
 *   3. Validates exact BigInt Jito tip floor (>= 1,000n lamports) & strict EV ceiling.
 *   4. Scores ShredStream pre-slot lead + SWQoS RTT advantage + Jito BAM 20 ms window + Kamino
 *      unverified 0 bp refusal.
 */
export function evaluateNextgenShadowBundle({
  routeId = null,
  opportunity = null,
  instructions = null,
  altTables = {},
  feePayer = "fee_payer_signer",
  extraSigners = [],
  maxTxBytes = SOLANA_MAX_TX_BYTES,
  useBenchmarkFixture = false,
  venues = null,
  grossEvLamports = null,
  flashLender = null,
  flashFeePpm = null,
  flashFeeVerified = true,
  borrowLamports = 0n,
  flashFeeLamports = null,
  baseFeeLamports = SOL_BASE_SIGNATURE_FEE_LAMPORTS,
  priorityFeeLamports = 15_000n,
  minNetProfitLamports = DEFAULT_MIN_PROFIT_LAMPORTS,
  tipFloorLamports = JITO_MIN_TIP_LAMPORTS,
  competitorP75TipLamports = 60_000n,
  proposedTipLamports = null,
  maxTipShareBp = DEFAULT_MAX_TIP_SHARE_BP,
  shredstreamLeadMs = 120,
  standardRpcLagMs = 260,
  swqosRttMs = 14,
  standardRpcRttMs = 85,
  bamElapsedMs = 8,
  slotDurationMs = undefined,
  leaderIsJito = true,
  leaderVerified = true,
  leaderSlot = 310_000_102n,
  requireAtomicBundle = true,
  endpoints = DEFAULT_STAKED_ENDPOINTS,
  opportunityKind = null,
  txBytes = null,
  telemetryTsMs = null,
  nowMs = Date.now(),
  maxTelemetryAgeMs = 2_000,
  jitoConfig = {},
  env = process.env,
} = {}) {
  enforceDisarmedMode(env);

  const fromOpp = opportunity ? deriveOpportunityParams(opportunity, jitoConfig) : null;
  const resolvedInstructions = Array.isArray(instructions)
    ? instructions
    : useBenchmarkFixture
      ? BENCHMARK_5HOP_KAMINO_INSTRUCTIONS
      : fromOpp
        ? fromOpp.instructions
        : null;
  const resolvedAltTables =
    useBenchmarkFixture && Object.keys(altTables || {}).length === 0
      ? BENCHMARK_5HOP_KAMINO_ALTS
      : altTables;

  const altPack = resolvedInstructions
    ? packSolanaV0AltTransaction({
        instructions: resolvedInstructions,
        altTables: resolvedAltTables,
        feePayer,
        extraSigners,
        maxTxBytes,
        env,
      })
    : null;

  const effectiveTxBytes =
    altPack !== null
      ? altPack.v0TxBytes > 0
        ? altPack.v0TxBytes
        : null
      : txBytes;

  const resolvedRouteId =
    routeId ??
    fromOpp?.routeId ??
    (useBenchmarkFixture ? "sol_kamino_5hop_ray_orca_met_ps_phx" : "sol_jito_shadow_bundle");
  const resolvedVenues =
    venues ??
    fromOpp?.venues ??
    (useBenchmarkFixture
      ? ["raydium_clmm", "orca_whirlpool", "meteora_dlmm", "pumpswap", "phoenix"]
      : ["raydium_clmm", "orca_whirlpool"]);
  const resolvedGrossEv = grossEvLamports ?? fromOpp?.grossEvLamports ?? 450_000n;
  const resolvedFlashLender = flashLender ?? fromOpp?.flashLender ?? "kamino";
  const resolvedFlashFeePpm = flashFeePpm ?? fromOpp?.flashFeePpm ?? 10n;
  const resolvedFlashFeeLamports =
    flashFeeLamports !== null && flashFeeLamports !== undefined
      ? flashFeeLamports
      : fromOpp?.flashFeeLamports ?? null;
  const resolvedBaseFee = baseFeeLamports ?? fromOpp?.baseFeeLamports ?? SOL_BASE_SIGNATURE_FEE_LAMPORTS;
  const resolvedPrioFee = priorityFeeLamports ?? fromOpp?.priorityFeeLamports ?? 15_000n;
  const resolvedMinNet = minNetProfitLamports ?? fromOpp?.minNetProfitLamports ?? DEFAULT_MIN_PROFIT_LAMPORTS;
  const resolvedCompTip = competitorP75TipLamports ?? fromOpp?.competitorP75TipLamports ?? 60_000n;
  const resolvedPropTip = proposedTipLamports !== undefined && proposedTipLamports !== null
    ? proposedTipLamports
    : fromOpp?.proposedTipLamports ?? null;
  const resolvedMaxTipShareBp = maxTipShareBp ?? fromOpp?.maxTipShareBp ?? DEFAULT_MAX_TIP_SHARE_BP;
  const resolvedOppKind = opportunityKind ?? fromOpp?.opportunityKind ?? "atomic_arb";

  const routing = scoreShredstreamSwqosRouting({
    routeId: resolvedRouteId,
    venues: resolvedVenues,
    grossEvLamports: resolvedGrossEv,
    flashLender: resolvedFlashLender,
    flashFeePpm: resolvedFlashFeePpm,
    flashFeeVerified,
    borrowLamports,
    flashFeeLamports: resolvedFlashFeeLamports,
    baseFeeLamports: resolvedBaseFee,
    priorityFeeLamports: resolvedPrioFee,
    minNetProfitLamports: resolvedMinNet,
    tipFloorLamports,
    competitorP75TipLamports: resolvedCompTip,
    proposedTipLamports: resolvedPropTip,
    maxTipShareBp: resolvedMaxTipShareBp,
    shredstreamLeadMs,
    standardRpcLagMs,
    swqosRttMs,
    standardRpcRttMs,
    bamElapsedMs,
    slotDurationMs,
    leaderIsJito,
    leaderVerified,
    leaderSlot,
    requireAtomicBundle,
    endpoints,
    opportunityKind: resolvedOppKind,
    txBytes: effectiveTxBytes,
    telemetryTsMs: telemetryTsMs ?? (useBenchmarkFixture ? nowMs : null),
    nowMs,
    maxTelemetryAgeMs,
    env,
  });

  const tipBounds = validateJitoTipBounds({
    grossEvLamports: resolvedGrossEv,
    baseFeeLamports: resolvedBaseFee,
    priorityFeeLamports: resolvedPrioFee,
    flashFeeLamports: routing.flashFeeLamports,
    minNetProfitLamports: resolvedMinNet,
    tipFloorLamports,
    competitorP75TipLamports: resolvedCompTip,
    proposedTipLamports: resolvedPropTip,
    maxTipShareBp: resolvedMaxTipShareBp,
    requireAtomicBundle,
  });

  const reasons = [
    ...new Set([
      ...(altPack ? altPack.reasons : []),
      ...routing.reasons,
      ...tipBounds.reasons,
    ]),
  ];
  const driftBlocked = Boolean(altPack?.driftBlocked || routing.driftBlocked);
  const altOk = altPack === null ? true : altPack.accepted && altPack.fitsMtu;
  const accepted = altOk && routing.accepted && tipBounds.ok && !driftBlocked && reasons.length === 0;

  return {
    schema: ALT_ADAPTER_SCHEMA,
    runnerWired: true,
    accepted,
    failClosed: !accepted,
    driftBlocked,
    liveArmed: false,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    broadcastsAttempted: 0,
    status: accepted ? "SHADOW_ROUTE_SCORED" : `REJECTED_${reasons[0] || "UNKNOWN"}`,
    zeroRevertBurnVerified: false,
    reasons,
    routeId: resolvedRouteId,
    legacyTxBytes: altPack ? altPack.legacyTxBytes : effectiveTxBytes,
    v0TxBytes: altPack ? altPack.v0TxBytes : effectiveTxBytes,
    bytesSaved: altPack ? altPack.bytesSaved : 0,
    fitsMtu: altPack ? altPack.fitsMtu : (effectiveTxBytes === null || effectiveTxBytes <= maxTxBytes),
    legacyFitsMtu: altPack ? altPack.legacyFitsMtu : (effectiveTxBytes === null || effectiveTxBytes <= maxTxBytes),
    slotAdvantageBp: routing.slotAdvantageBp,
    totalLatencyAdvantageMs: routing.totalLatencyAdvantageMs,
    plannedTipLamports: accepted ? routing.plannedTipLamports : 0n,
    netEvLamports: accepted ? routing.netEvLamports : 0n,
    altPack,
    tipBounds,
    routing,
  };
}

// -----------------------------------------------------------------------------
// Speed stack: zero hot-path RTT shadow planning (background chain-head cache, leader-aware EV-optimal tip, exact cached
// hop quotes with native N-API kernels when present, unsigned pre-sim invariants, ALT resolver, multi-land lane plan).
// Everything below is disarmed shadow planning: it never signs, never submits (`broadcastsAttempted === 0`).
// -----------------------------------------------------------------------------

export const SPEED_STACK_SCHEMA = "apex.sol_jito_bot.speed_stack.v1";

/**
 * Builds the runner's speed stack. `rpcClient` is the sol_rpc_safety read-only client (blockhash, fees, ALT accounts);
 * `leaderReader` the 2-method leader reader. Nothing starts until `start()`; importing the runner has no side effects.
 */
export function createSolJitoSpeedStack({
  env = process.env,
  rpcClient,
  leaderReader = null,
  controller = null,
  jitoValidatorIdentities = [],
  hopQuoteCacheEntries = 50_000,
  failureCacheEntries = 50_000,
  cacheOptions = {},
  nowFn = () => Date.now(),
} = {}) {
  enforceDisarmedMode(env);
  const leaderController = controller ?? new LeaderScheduleTipController({ env });
  const cache = createBlockhashLeaderCache({
    rpc: rpcClient,
    leaderReader,
    controller: leaderController,
    jitoValidatorIdentities,
    nowFn,
    env,
    ...cacheOptions,
  });
  const altResolver = typeof rpcClient?.getMultipleAccounts === "function" ? createAltLookupResolver({ rpc: rpcClient, env }) : null;
  const hopQuotes = new ExactHopQuoteCache({ maxEntries: hopQuoteCacheEntries });
  const failures = new DeterministicFailureCache({ maxEntries: failureCacheEntries });
  return {
    schema: SPEED_STACK_SCHEMA,
    controller: leaderController,
    cache,
    altResolver,
    hopQuotes,
    failures,
    start() {
      enforceDisarmedMode(env);
      cache.start();
      return this;
    },
    stop() {
      return cache.stop();
    },
    /** Anchors a slot's local monotonic start (from a slot / shred notification) for the controller's phase clock. */
    markSlot(slot, startedAtNs = null) {
      return leaderController.markSlotStart(slot, startedAtNs);
    },
    snapshot({ nowMs = nowFn() } = {}) {
      return {
        schema: SPEED_STACK_SCHEMA,
        liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
        chainHeadCache: cache.snapshot({ nowMs }),
        hopQuoteCache: hopQuotes.stats(),
        deterministicFailureCache: failures.stats(),
        altResolver: altResolver ? altResolver.stats() : null,
        nativeKernels: nativeSpeedStatus(),
        leaderTipController: leaderController.buildTelemetrySnapshot(),
      };
    },
  };
}

const HOP_KERNELS = Object.freeze({
  cpmm: { quote: solanaCpmmQuote, normalize: normalizeCpmmPool, direction: () => "in_to_out" },
  clmm: { quote: solanaClmmQuote, normalize: normalizeClmmPool, direction: (pool) => pool[3] ? "a_to_b" : "b_to_a" },
  dlmm: { quote: solanaDlmmQuote, normalize: normalizeDlmmPool, direction: (pool) => pool[3] ? "x_to_y" : "y_to_x" },
});

/**
 * One exact hop quote through the speed stack: native kernel when loaded (exact JS BigInt twin otherwise), memoised in the
 * content-keyed `ExactHopQuoteCache` (slot-only refreshes hit, any content / freshness change misses), and skipped while a
 * content-deterministic refusal is cached for the same dependency content. Never throws for a kernel refusal.
 */
export function quoteHopWithSpeedStack(speedStack, { hopId, kind, pool, amountIn, dependencies = [], freshnessState = "fresh" } = {}) {
  const kernel = HOP_KERNELS[kind];
  if (!kernel) return { ok: false, reason: "UNSUPPORTED_HOP_KIND", cacheHit: false };
  const identifiers = [hopId, pool?.protocol, pool?.venue, pool?.programId];
  if (Array.isArray(dependencies)) {
    for (const dep of dependencies) identifiers.push(dep?.address, dep?.owner);
  }
  if (identifiers.some(isBlockedProtocol)) return { ok: false, reason: "BLOCKED_PROTOCOL_DRIFT", cacheHit: false };
  let cached = null;
  try {
    const deps = canonicalDependencyVersion(dependencies);
    if (deps.length && deps.every((dep) => !dep[3])) {
      const normalized = kernel.normalize(pool);
      const poolState = JSON.stringify(normalized, (_key, value) => typeof value === "bigint" ? value.toString() : value);
      const descriptor = { hopId, direction: kind + ":" + kernel.direction(normalized), amountIn, dependencies, freshnessState, poolState };
      const key = exactHopQuoteKey(descriptor);
      if (speedStack.failures.shouldSkip(key, key)) {
        return { ok: false, reason: "DETERMINISTIC_FAILURE_CACHED", cacheHit: true, skipped: true };
      }
      cached = { descriptor, key };
      const hit = speedStack.hopQuotes.get(descriptor);
      if (hit.hit) return { ok: true, quote: hit.value, cacheHit: true };
    }
  } catch (err) {
    if (!(err instanceof TypeError || err instanceof RangeError || err instanceof SpeedKernelRefusal)) throw err;
    // Malformed or incomplete dependency evidence must never serve or populate caches.
  }
  try {
    const quote = kernel.quote(amountIn, pool);
    if (cached) speedStack.hopQuotes.set(cached.descriptor, quote);
    return { ok: true, quote, cacheHit: false };
  } catch (err) {
    if (!(err instanceof SpeedKernelRefusal)) throw err;
    const reason = "KERNEL_REFUSED: " + err.message;
    // Cache only explicitly understood, state-deterministic kernel refusals.
    if (cached && /^(?:reserve(In|Out) must be|zero liquidity where input remains|CPMM reserve(s)? (are|is) zero|CLMM tick|DLMM bin)/i.test(err.message)) {
      speedStack.failures.record(cached.key, cached.key, { reason });
    }
    return { ok: false, reason, cacheHit: false };
  }
}

/**
 * Zero-RTT shadow bundle plan for one candidate: cached processed blockhash (fail closed when stale), leader-aware
 * EV-optimal tip + CU price (`LeaderScheduleTipController`), exact Jito EV re-check (native kernel or BigInt twin),
 * unsigned v0 pre-sim invariants (`unsigned_tx_verifier.mjs`, no RPC), cached ALT tables, and a multi-land lane plan.
 * `hotPathRpcCalls` is always 0: every read is a synchronous cache read.
 */
export function evaluateSpeedStackShadowBundle({
  speedStack,
  slot = null,
  slotElapsedMs = null,
  grossProfitLamports,
  computeUnits = 400_000n,
  signatureCount = 1n,
  writeLockAccounts = [],
  programs = [],
  protocol = null,
  venue = null,
  routeMode = ROUTE_MODES.JITO_BUNDLE,
  minNetProfitLamports = DEFAULT_MIN_PROFIT_LAMPORTS,
  maxTipShareBps = DEFAULT_MAX_TIP_SHARE_BP,
  plan = null,
  unsignedTx = null,
  lookupTables = null,
  altPubkeys = [],
  requireAtomicBundle = true,
  landingEndpoints = DEFAULT_STAKED_ENDPOINTS,
  nowMs = Date.now(),
  env = process.env,
} = {}) {
  enforceDisarmedMode(env);
  if (!speedStack || !speedStack.cache || !speedStack.controller) throw new TypeError("speedStack is required");
  const t0 = process.hrtime.bigint();
  const reasons = [];

  const blockhash = speedStack.cache.getBlockhash({ nowMs });
  if (!blockhash.ok) reasons.push(blockhash.reason);

  let targetSlot = slot;
  if (targetSlot === null && blockhash.ok && blockhash.contextSlot !== null) {
    targetSlot = speedStack.cache.getUpcomingLeaders(blockhash.contextSlot + 1n, 1)[0]?.slot ?? null;
  }
  let bid = null;
  if (targetSlot === null) reasons.push("LEADER_SLOT_UNKNOWN");
  else {
    bid = speedStack.controller.optimizeBid({
      slot: targetSlot,
      slotElapsedMs,
      grossProfitLamports,
      computeUnits,
      signatureCount,
      writeLockAccounts,
      programs,
      protocol,
      venue,
      routeMode,
      minNetProfitLamports,
      maxTipShareBps,
    });
    if (!bid.executable) reasons.push(`LEADER_TIP_${bid.reason}`);
  }

  let jitoEv = null;
  if (bid?.executable) {
    jitoEv = evalJitoEvLamports({
      grossEdgeLamports: grossProfitLamports,
      jitoTipLamports: bid.optimalTipLamports,
      priorityFeeLamports: bid.cuFeeLamports,
      baseFeeLamports: bid.baseFeeLamports,
      minNetLamports: minNetProfitLamports,
    });
    if (!jitoEv.passed) reasons.push(jitoEv.invalid ? "JITO_EV_INVALID_INPUT" : "JITO_EV_BELOW_FLOOR");
  }

  let tables = Array.isArray(lookupTables) ? lookupTables : [];
  if (!Array.isArray(lookupTables) && altPubkeys.length) {
    const cached = speedStack.altResolver ? speedStack.altResolver.toAltTables(altPubkeys, { headSlot: blockhash.contextSlot ?? null, targetSlot }) : {};
    const missing = altPubkeys.filter((k) => !cached[k]);
    if (missing.length) reasons.push("ALT_TABLE_NOT_CACHED");
    tables = Object.entries(cached).map(([key, addresses]) => ({ key, addresses }));
  }

  let preSim = null;
  if (plan !== null || unsignedTx !== null) {
    preSim = verifyPreSimInvariants({ plan, unsignedTx, lookupTables: tables });
    if (!preSim.ok) reasons.push(`PRE_SIM_${preSim.reason}`);
  }

  const zeroRevertBurnVerified = preSim?.ok === true && preSim.serializedBytes > 0 && requireAtomicBundle;
  if (preSim === null) reasons.push("PRE_SIM_UNVERIFIED");

  const landing = planMultiLandSubmission({
    endpoints: landingEndpoints,
    requireAtomicBundle,
    leaderIsJito: Boolean(bid?.jitoBamEnabled),
    leaderVerified: Boolean(bid?.executable),
    txBytes: preSim?.serializedBytes ?? null,
    env,
  });
  if (!landing.accepted) reasons.push(`LANDING_${landing.reasons[0] ?? "REFUSED"}`);

  const accepted = reasons.length === 0;
  return {
    schema: SPEED_STACK_SCHEMA,
    runnerWired: true,
    accepted,
    failClosed: !accepted,
    reasons: [...new Set(reasons)],
    hotPathRpcCalls: 0,
    blockhash: blockhash.ok
      ? { ok: true, contextSlot: blockhash.contextSlot, lastValidBlockHeight: blockhash.lastValidBlockHeight, ageMs: blockhash.ageMs }
      : { ok: false, reason: blockhash.reason },
    leader: bid
      ? {
          executable: bid.executable,
          reason: bid.reason,
          slot: bid.slot ?? targetSlot,
          leaderPubkey: bid.leaderPubkey ?? null,
          jitoBamEnabled: Boolean(bid.jitoBamEnabled),
          optimalTipLamports: bid.optimalTipLamports,
          optimalCuPriceMicroLamports: bid.optimalCuPriceMicroLamports,
          expectedValueLamports: bid.expectedValueLamports,
          jitoTipAccount: bid.jitoTipAccount ?? null,
        }
      : null,
    jitoEv,
    zeroRevertBurnVerified,
    preSim: preSim ? { ok: preSim.ok, reason: preSim.reason, serializedBytes: preSim.serializedBytes ?? null, rpcCallsMade: preSim.rpcCallsMade } : null,
    landing,
    liveArmed: false,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    broadcastsAttempted: 0,
    elapsedUs: Number(process.hrtime.bigint() - t0) / 1000,
  };
}

/**
 * Wave 42-C — Deterministic, canonical, viewer-safe shadow replay telemetry emitter for `sol_jito_bot`.
 * Strictly disarmed (`SOL_JITO_LIVE_ARMED=0`), zero network I/O, zero host paths / URLs / secrets.
 * Writes `shadow_replay_summary.json` matching `apex/paper_book_health_auditor.py` schema conventions.
 */
/**
 * W69 status truth: the SOL/USD price behind this cycle's USD figures and lending-liquidation sizing is a STATIC
 * assumption (DEFAULT_SOL_PRICE_USD_MICROS, $150, or the operator's SOL_JITO_SOL_PRICE_USD_MICROS), never a live read.
 * The status names it so no USD figure reads as live-priced. Status only: the price used for sizing is unchanged.
 */
export function solPriceStatus(solPriceUsdMicros) {
  const usdMicros = typeof solPriceUsdMicros === "bigint" && solPriceUsdMicros > 0n ? solPriceUsdMicros : null;
  return {
    usdMicros: usdMicros === null ? null : usdMicros.toString(),
    static: true,
    live: false,
    source: usdMicros === null ? "unavailable" : usdMicros === DEFAULT_SOL_PRICE_USD_MICROS ? "STATIC_DEFAULT_ASSUMPTION" : "STATIC_OPERATOR_ASSUMPTION",
    usedFor: ["usd_display", "lending_liquidation_sizing"],
    note: "static SOL/USD assumption, not a live price",
  };
}

export function emitShadowReplayTelemetry({
  targetDir,
  nowMs = Date.now(),
  env = process.env,
} = {}) {
  enforceDisarmedMode(env);

  if (typeof targetDir !== "string" || !targetDir.trim()) {
    throw new RangeError("targetDir must be a non-empty directory path");
  }
  const resolvedDir = path.resolve(targetDir);
  const clockMs =
    typeof nowMs === "number" && Number.isSafeInteger(nowMs) && nowMs >= 946_684_800_000
      ? nowMs
      : Date.now();

  const sampleJitoConfig = {
    tipFloorP50Lamports: 15_000n,
    tipFloorP75Lamports: 60_000n,
    tipFloorP95Lamports: 250_000n,
    microLamportsPerCu: 25_000n,
    targetTipShareBp: DEFAULT_TARGET_TIP_SHARE_BP,
    maxTipShareBp: DEFAULT_MAX_TIP_SHARE_BP,
    minProfitLamports: DEFAULT_MIN_PROFIT_LAMPORTS,
    maxSlotLag: DEFAULT_MAX_SLOT_LAG,
    solPriceUsdMicros: DEFAULT_SOL_PRICE_USD_MICROS,
    urgencyTier: URGENCY_TIERS.COMPETITIVE,
    currentSlot: 310_000_102n,
  };

  const lendingSummary = scanLendingLiquidations(SAMPLE_LENDING_OBLIGATIONS, sampleJitoConfig);
  const lstSummary = scanLstClmmOpportunities(SAMPLE_LST_CLMM_OPPORTUNITIES, sampleJitoConfig);

  const executableCandidates = [
    ...lendingSummary.results.filter((r) => r.executable),
    ...lstSummary.results.filter((r) => r.executable),
  ];

  const bundleEvals = executableCandidates.map((cand) =>
    evaluateNextgenShadowBundle({
      opportunity: cand,
      jitoConfig: sampleJitoConfig,
      leaderSlot: sampleJitoConfig.currentSlot,
      telemetryTsMs: clockMs - 100,
      nowMs: clockMs,
      env,
    }),
  );

  const benchmarkBundle = evaluateNextgenShadowBundle({
    useBenchmarkFixture: true,
    borrowLamports: 10_000_000_000n,
    grossEvLamports: 450_000n,
    flashLender: "kamino",
    flashFeePpm: 10n,
    flashFeeVerified: true,
    minNetProfitLamports: 25_000n,
    competitorP75TipLamports: 60_000n,
    maxTipShareBp: 4_500n,
    leaderSlot: sampleJitoConfig.currentSlot,
    telemetryTsMs: clockMs - 100,
    nowMs: clockMs,
    env,
  });

  const totalExecutableNetLamports = executableCandidates.reduce((acc, r) => acc + r.netProfitLamports, 0n);
  const totalExecutableNetUsdMicros = lamportsToUsdMicrosDown(
    totalExecutableNetLamports,
    sampleJitoConfig.solPriceUsdMicros,
  );
  const nextgenAcceptedCount = bundleEvals.filter((b) => b.accepted).length;
  const solPx = solPriceStatus(sampleJitoConfig.solPriceUsdMicros);

  const body = {
    schema: SHADOW_TELEMETRY_SCHEMA,
    book_name: "sol_jito_bot",
    status: "SHADOW_REPLAY_OK",
    mode: "PAPER_SHADOW_ONLY",
    engine_role: "SOLANA_JITO_SHADOW_REPLAY_SCANNER",
    paper_shadow_only: true,
    live_armed: false,
    live_order_capable: false,
    live_broadcast_capable: LIVE_BROADCAST_CAPABLE,
    broadcasts_attempted: 0,
    viewer_safe: true,
    last_updated_utc: formatIsoUtcSeconds(clockMs),
    as_of_ms: clockMs,
    open_positions_count: 0,
    pnl_usd: "0.00",
    zero_revert_burn_model: true,
    revert_tip_burn_lamports: "0",
    blocked_protocols: ["drift", "drift_v2"],
    // W69 status truth: aggregate_executable_net_profit_usd below is priced at this static SOL/USD assumption
    sol_price_usd: { usd_micros: solPx.usdMicros, static: solPx.static, live: solPx.live, source: solPx.source, note: solPx.note },
    shadow_replay_metrics: {
      replay_slot: sampleJitoConfig.currentSlot.toString(),
      lending_scanned: lendingSummary.scannedCount,
      lending_executable: lendingSummary.executableCount,
      lending_blocked_drift: lendingSummary.blockedDriftCount,
      lst_clmm_scanned: lstSummary.scannedCount,
      lst_clmm_executable: lstSummary.executableCount,
      lst_clmm_blocked_drift: lstSummary.blockedDriftCount,
      aggregate_executable_net_profit_lamports: totalExecutableNetLamports.toString(),
      aggregate_executable_net_profit_sol: formatLamportsAsSol(totalExecutableNetLamports),
      aggregate_executable_net_profit_usd: formatUsdMicros(totalExecutableNetUsdMicros),
    },
    nextgen_alt_shredstream: {
      adapter_schema: ALT_ADAPTER_SCHEMA,
      candidates_evaluated: bundleEvals.length,
      candidates_accepted: nextgenAcceptedCount,
      candidates_rejected: bundleEvals.length - nextgenAcceptedCount,
      benchmark_accepted: benchmarkBundle.accepted,
      benchmark_legacy_tx_bytes: benchmarkBundle.legacyTxBytes,
      benchmark_v0_tx_bytes: benchmarkBundle.v0TxBytes,
      benchmark_bytes_saved: benchmarkBundle.bytesSaved,
      benchmark_fits_mtu: benchmarkBundle.fitsMtu,
      benchmark_latency_advantage_ms: benchmarkBundle.totalLatencyAdvantageMs,
      benchmark_slot_advantage_bp: benchmarkBundle.slotAdvantageBp.toString(),
      benchmark_planned_tip_lamports: benchmarkBundle.plannedTipLamports.toString(),
      benchmark_net_ev_lamports: benchmarkBundle.netEvLamports.toString(),
    },
    notes: [
      "Deterministic offline shadow replay (SOL_JITO_LIVE_ARMED=0, zero live RPC broadcast).",
      "Wave 41-C ALT v0 compression and ShredStream/SWQoS routing gate active.",
    ],
  };

  const digest = sha256Hex(canonicalCompactJson(body));
  const payload = sortCanonicalJson({
    ...body,
    integrity_sha256: digest,
    snapshot_sha256: digest,
  });

  const outputPath = path.join(resolvedDir, "shadow_replay_summary.json");
  atomicWriteFile(outputPath, `${JSON.stringify(payload, null, 2)}\n`);
  return { outputPath, payload };
}

// -----------------------------------------------------------------------------
// SOLJITO-9 / R-225: armed top-K candidate walk (no head-of-line blocking)
// -----------------------------------------------------------------------------

const liveCandidateId = (c) => String(c?.obligationId ?? c?.opportunityId ?? c?.routeId ?? "");

/** Executable candidates in deterministic order: net profit descending, then id ascending. */
export function rankLiveCandidates(candidates = []) {
  return [...(Array.isArray(candidates) ? candidates : [])]
    .filter((c) => c?.executable === true && typeof c.netProfitLamports === "bigint")
    .sort((a, b) => {
      if (a.netProfitLamports !== b.netProfitLamports) return a.netProfitLamports > b.netProfitLamports ? -1 : 1;
      const ia = liveCandidateId(a);
      const ib = liveCandidateId(b);
      return ia < ib ? -1 : ia > ib ? 1 : 0;
    });
}

const CANDIDATE_LOCAL_STAGES = Object.freeze(new Set(["build", "guard", "bundle_order"]));
/** W68 #766 P1-3: a Jupiter rate limit or transport failure at build is global (every candidate quotes the same API). */
const GLOBAL_BUILD_REASON_RE = /^(?:JUPITER_RATE_LIMITED|JUPITER_TRANSPORT_ERROR)\b/;
const CANDIDATE_LOCAL_JOURNAL_RE = /^(?:INTENT_IN_FLIGHT|INTENT_ALREADY_LANDED|INTENT_NOT_RETRYABLE|ALREADY_JOURNALED)\b/;

/**
 * One executor result row -> "sent" (the Block Engine confirmed `SENT`), "next" (refused for this candidate only: unresolved
 * plan, build, simulation error, profit guard, own journal intent) or "stop" (global: halt, gas, blockhash, pre-state or
 * simulation RPC failure, pending cap, on-chain latch, unknown). A send whose outcome is not a confirmed `SENT` (`SEND_UNKNOWN`
 * / rejected, both mapped to `REFUSED` at stage "send") may still land, so it stops the walk whatever `maxSends` allows: no
 * second bundle ever goes out on top of it. Unknown shapes stop the walk (fail closed).
 */
export function classifyLiveResult(row) {
  if (!row || typeof row !== "object") return "stop";
  if (row.status === "SKIPPED") return "next";
  const reason = String(row.reason ?? "");
  if (row.stage === "send") return row.status === "SENT" ? "sent" : "stop";
  if (row.stage === "build" && GLOBAL_BUILD_REASON_RE.test(reason)) return "stop";
  if (CANDIDATE_LOCAL_STAGES.has(row.stage)) return "next";
  if (row.stage === "simulate") return reason.startsWith("SIM_RPC_FAILED") ? "stop" : "next";
  if (row.stage === "journal") return CANDIDATE_LOCAL_JOURNAL_RE.test(reason) ? "next" : "stop";
  return "stop";
}

/**
 * Walks the top `maxCandidates` ranked candidates through `live.runCycle`, ONE candidate per call, until `maxSends` bundles were
 * broadcast or a global refusal stops it. Each call keeps the executor's own guarantees (lookup-first reconcile before submit,
 * at most one submission, gas refresh). With no candidate it still runs one empty cycle (reconcile + gas telemetry).
 */
export async function runLiveCycleTopK({
  live,
  candidates = [],
  jitoConfig = {},
  maxCandidates = DEFAULT_MAX_CANDIDATES_PER_CYCLE,
  maxSends = 1,
} = {}) {
  const k = Math.max(1, Math.min(MAX_CANDIDATES_PER_CYCLE_CEILING, Number.isSafeInteger(maxCandidates) ? maxCandidates : DEFAULT_MAX_CANDIDATES_PER_CYCLE));
  const sendCap = Math.max(1, Math.min(4, Number.isSafeInteger(maxSends) ? maxSends : 1));
  const ranked = rankLiveCandidates(candidates);
  const top = ranked.slice(0, k);
  if (!top.length) {
    const empty = await live.runCycle({ candidates: [], jitoConfig });
    return { ...empty, candidates: ranked.length, attempted: 0, sends: 0, broadcastAttempts: 0, maxCandidatesPerCycle: k, stopReason: "NO_CANDIDATES" };
  }
  const results = [];
  let submitted = 0;
  let sends = 0;
  let broadcastAttempts = 0;
  let attempted = 0;
  let reconciled = null;
  let stopReason = "CANDIDATES_EXHAUSTED";
  for (const cand of top) {
    attempted += 1;
    const cycle = await live.runCycle({ candidates: [cand], jitoConfig });
    submitted += Number(cycle?.submitted ?? 0);
    reconciled = cycle?.reconciled ?? reconciled;
    const rows = Array.isArray(cycle?.results) ? cycle.results : [];
    results.push(...rows);
    const verdicts = rows.map(classifyLiveResult);
    sends += verdicts.filter((v) => v === "sent").length;
    broadcastAttempts += rows.filter((r) => r?.stage === "send").length;
    const unconfirmed = rows.find((r) => r?.stage === "send" && r.status !== "SENT");
    if (unconfirmed) {
      // Counted as a broadcast attempt above; it may still land, so nothing else goes out this cycle.
      stopReason = `SEND_UNCONFIRMED: ${String(unconfirmed.reason ?? unconfirmed.status ?? "UNKNOWN").slice(0, 80)}`;
      break;
    }
    if (verdicts.includes("stop") || !rows.length) {
      stopReason = `GLOBAL_REFUSAL: ${String(rows.find((r) => classifyLiveResult(r) === "stop")?.reason ?? "NO_RESULT").slice(0, 80)}`;
      break;
    }
    if (sends >= sendCap) {
      stopReason = "SEND_CAP_REACHED";
      break;
    }
  }
  return {
    candidates: ranked.length,
    attempted,
    submitted,
    sends,
    broadcastAttempts,
    maxCandidatesPerCycle: k,
    stopReason,
    results: results.slice(0, 16),
    reconciled,
  };
}

function mergeLstInputs(base, produced) {
  if (!produced.length) return base;
  const ids = new Set(base.map((o) => String(o?.opportunityId ?? "")));
  return [...base, ...produced.filter((o) => !ids.has(String(o?.opportunityId ?? "")))];
}

export const LIVE_SNAPSHOT_SOURCE_SCHEMA = "apex.sol_jito_bot.live_snapshot_refresh.v1";
const SNAPSHOT_REASON_RE = /^[A-Z][A-Z0-9_]{1,63}$/;
const MAX_WRITER_CONFIG_BYTES = 256 * 1024;

function namesDrift(...values) {
  return values.some((v) => v !== undefined && v !== null && (isBlockedProtocol(v) || isDriftLst(v) || String(v) === DRIFT_DSOL_MINT));
}

/** Hard Line 5 re-check of a fetched snapshot's identity fields (LST symbols / mints, pool accounts / programs, cross tokens). */
export function liveSnapshotNamesDrift(doc) {
  const kr = doc?.kaminoWsolReserve ?? {};
  if (namesDrift(kr.address, kr.lendingMarket, kr.liquidityMint, kr.programId)) return true;
  for (const l of Array.isArray(doc?.lsts) ? doc.lsts : []) {
    if (namesDrift(l?.lstSymbol, l?.lstMint, l?.programId, l?.sanctum?.venue)) return true;
    for (const p of Array.isArray(l?.pools) ? l.pools : []) if (namesDrift(p?.dexVenue, p?.address, p?.programId, p?.kind)) return true;
  }
  for (const p of Array.isArray(doc?.crossPools) ? doc.crossPools : []) {
    if (namesDrift(p?.dexVenue, p?.address, p?.programId, p?.kind, p?.tokenA, p?.tokenB)) return true;
  }
  return false;
}

function snapshotRpcUrlsFrom(env) {
  const raw = [env.SOL_JITO_SNAPSHOT_RPC_URLS].filter(Boolean).join(",") ||
    [env.SOL_RPC_PRIMARY_URL, env.SOL_RPC_FALLBACK_URL, env.SOL_RPC_URLS].filter(Boolean).join(",");
  const urls = String(raw).split(/[,\s]+/).map((u) => u.trim()).filter(Boolean);
  return urls.length ? urls : [DEFAULT_PUBLIC_SOL_RPC_URL];
}

/**
 * W68: live snapshot refresh source. Each `readSnapshot({ headSlot, nowMs })` fetches one single-slot-consistent snapshot with
 * PR #705's writer (`fetchLivePoolSnapshot`) over the strictly read-only 3-method allowlist (`getMultipleAccounts`, `getSlot`,
 * `getEpochInfo`), using ONLY the keyless, disarmed scanner env. The fresh, validated document is handed to the producer in
 * memory (the same JSON round trip the file path takes) and, when `writeFile` is set, also written atomically with
 * `writeLivePoolSnapshotAtomic` for any other reader. Fails closed (no candidates, structured `reason`, never throws) on
 * `SNAPSHOT_SLOT_SKEW`, `SNAPSHOT_STALE`, `BLOCKED_PROTOCOL_DRIFT` or any fetch / decode refusal. A failed atomic write is
 * counted in telemetry; it never blocks the in-memory hand-off.
 */
export function createLiveSnapshotRefreshSource({
  env,
  writerConfig,
  snapshotFetcher = null,
  rpc = null,
  fetchImpl = globalThis.fetch,
  writeFile = null,
  maxAgeMs = 2_000,
  timeoutMs = 4_000,
  writeAtomic = writeLivePoolSnapshotAtomic,
} = {}) {
  assertKeylessEnv(env, "the live snapshot refresh");
  enforceDisarmedMode(env);
  if (!Number.isSafeInteger(maxAgeMs) || maxAgeMs < 100) throw new RangeError("live snapshot maxAgeMs must be an integer >= 100");
  // Validates (and refuses Drift / dSOL in) the writer config before any network I/O.
  const cfg = normalizeWriterConfig(writerConfig);
  let fetcher = snapshotFetcher;
  if (fetcher === null) {
    const client = rpc ?? createSnapshotRpcClient({ rpcUrls: snapshotRpcUrlsFrom(env), fetchImpl, timeoutMs });
    fetcher = ({ nowMs }) => fetchLivePoolSnapshot({ config: cfg, rpc: client, nowMs: () => nowMs });
  }
  if (typeof fetcher !== "function") throw new TypeError("snapshotFetcher must be a function");
  const stats = { refreshes: 0, ok: 0, failures: 0, writes: 0, writeErrors: 0, reasonCounts: {}, lastReason: null, lastSlot: null };
  const fail = (reason, detail = "") => {
    const code = SNAPSHOT_REASON_RE.test(String(reason)) ? String(reason) : "LIVE_SNAPSHOT_FETCH_FAILED";
    stats.failures += 1;
    stats.lastReason = code;
    stats.reasonCounts[code] = (stats.reasonCounts[code] ?? 0) + 1;
    return { ok: false, reason: code, detail: redactUrl(errText(detail, 160)) };
  };
  return Object.freeze({
    kind: "live_rpc",
    schema: LIVE_SNAPSHOT_SOURCE_SCHEMA,
    readOnlyRpcMethods: [...SNAPSHOT_READ_ONLY_RPC_METHODS],
    async readSnapshot({ nowMs = Date.now() } = {}) {
      enforceDisarmedMode(env);
      stats.refreshes += 1;
      let doc;
      try {
        const raw = await fetcher({ nowMs, config: cfg });
        doc = JSON.parse(serializeSnapshot(raw)); // identical shape to what the file source hands over
      } catch (err) {
        return fail(err?.code ?? "LIVE_SNAPSHOT_FETCH_FAILED", err);
      }
      if (!doc || doc.schema !== LIVE_POOL_SNAPSHOT_SCHEMA) return fail("SNAPSHOT_SCHEMA_MISMATCH");
      if (liveSnapshotNamesDrift(doc)) return fail("BLOCKED_PROTOCOL_DRIFT", "snapshot names Drift / dSOL (Hard Line 5)");
      if (doc.asOfMs > nowMs + 1_000) return fail("SNAPSHOT_FUTURE_DATED");
      if (nowMs - doc.asOfMs > maxAgeMs) return fail("SNAPSHOT_STALE", `age ${nowMs - doc.asOfMs} ms > ${maxAgeMs} ms`);
      // P1-2: the writer's own verified head (`getSlot` after the accounts). A snapshot ahead of it is refused; the head is
      // reported so the producer prices against max(scan head, snapshot head) instead of a pre-fetch head.
      let snapHead = null;
      if (doc.headSlot !== undefined && doc.headSlot !== null) {
        try {
          snapHead = toStrictBigInt(doc.headSlot, "headSlot", { min: 1n });
          const docSlot = toStrictBigInt(doc.slot, "slot", { min: 1n });
          if (docSlot > snapHead) return fail("SNAPSHOT_SLOT_SKEW", `snapshot slot ${docSlot} ahead of its head ${snapHead}`);
        } catch (err) {
          return fail("SNAPSHOT_SLOT_SKEW", err);
        }
      }
      if (doc.slotSpread !== undefined && doc.slotSpread !== null) {
        let spread;
        try {
          spread = toStrictBigInt(doc.slotSpread, "slotSpread", { min: 0n });
        } catch (err) {
          return fail("SNAPSHOT_SLOT_SKEW", err);
        }
        if (spread > cfg.maxSlotSpread) return fail("SNAPSHOT_SLOT_SKEW", `slot spread ${spread} > ${cfg.maxSlotSpread}`);
      }
      if (writeFile) {
        try {
          writeAtomic(writeFile, doc);
          stats.writes += 1;
        } catch (err) {
          stats.writeErrors += 1;
          // A symlinked / non-regular target is an attack on the file other readers trust: refuse the cycle.
          if (err?.code === "SNAPSHOT_PATH_UNSAFE") return fail("SNAPSHOT_PATH_UNSAFE", err);
        }
      }
      stats.ok += 1;
      stats.lastReason = "OK";
      stats.lastSlot = String(doc.slot ?? "");
      return { ok: true, reason: "OK", doc, ...(snapHead !== null ? { headSlot: snapHead } : {}) };
    },
    /** Viewer-safe counters only (no RPC URL, no file path). */
    statusSummary() {
      return {
        schema: LIVE_SNAPSHOT_SOURCE_SCHEMA,
        kind: "live_rpc",
        refreshes: stats.refreshes,
        ok: stats.ok,
        failures: stats.failures,
        writes: stats.writes,
        writeErrors: stats.writeErrors,
        writesToFile: Boolean(writeFile),
        lastReason: stats.lastReason,
        lastSlot: stats.lastSlot,
        reasonCounts: { ...stats.reasonCounts },
      };
    },
  });
}

function readWriterConfigFile(file, fsImpl = fs) {
  // lstat: a symlinked config (pointing the writer at attacker-chosen accounts) is refused, not followed.
  const st = fsImpl.lstatSync(file);
  if (st.isSymbolicLink() || !st.isFile() || st.size > MAX_WRITER_CONFIG_BYTES) {
    throw new RangeError("SOL_JITO_LIVE_SNAPSHOT_CONFIG_FILE must be a small regular file (symlinks refused)");
  }
  return JSON.parse(fsImpl.readFileSync(file, "utf8"));
}

/**
 * W69: the read-only live Kamino KLend liquidation feed (`kamino_liquidation_feed.mjs`) when `SOL_JITO_KLEND_LIQ_SCAN=1`
 * (unset / "0" = off; anything else refuses startup). Keyless env only; never signs or sends. Window per cycle:
 * `SOL_JITO_KLEND_LIQ_MAX_OBLIGATIONS` (default 500, 1..5000).
 */
export function createRunnerKlendLiquidationFeed({ env, rpcUrls, fetchImpl = globalThis.fetch, rpc = null } = {}) {
  assertKeylessEnv(env, "the Kamino liquidation feed");
  const flag = String(env.SOL_JITO_KLEND_LIQ_SCAN ?? "0").trim() || "0";
  if (flag !== "0" && flag !== "1") throw new RangeError("SOL_JITO_KLEND_LIQ_SCAN must be 0 or 1");
  if (flag === "0") return null;
  const maxObligations = parseOptionalPositiveIntEnv(env, "SOL_JITO_KLEND_LIQ_MAX_OBLIGATIONS", 500, 1);
  if (maxObligations > 5_000) throw new RangeError("SOL_JITO_KLEND_LIQ_MAX_OBLIGATIONS must be <= 5000");
  const timeoutMs = parseOptionalPositiveIntEnv(env, "SOL_JITO_RPC_TIMEOUT_MS", 8_000, 500);
  return createKlendLiquidationFeed({ rpc: rpc ?? createKlendFeedRpcClient({ rpcUrls, fetchImpl, timeoutMs }), maxObligations });
}

/**
 * Builds the read-only live opportunity producer (SOLJITO-1) from, in order: an injected source; W68's live snapshot refresh
 * (`SOL_JITO_LIVE_SNAPSHOT_CONFIG_FILE`, a PR #705 writer config, optionally also writing `SOL_JITO_POOL_SNAPSHOT_FILE`);
 * or the `SOL_JITO_POOL_SNAPSHOT_FILE` reader. Returns null when no source is configured or `SOL_JITO_PRODUCER=0`. Throws on an
 * invalid producer / writer config, Drift / dSOL in it, or a key-bearing env (fail closed). The producer always gets the
 * PR #707 `calibrateFlashArbTipLamports` calibrator; it is used only under `SOL_JITO_PRODUCER_DYNAMIC_TIP=1`.
 */
export function createRunnerOpportunityProducer({
  env,
  source = null,
  snapshotFetcher = null,
  snapshotRpc = null,
  fetchImpl = globalThis.fetch,
  writerConfig = null,
  fsImpl = fs,
} = {}) {
  assertKeylessEnv(env, "the live opportunity producer");
  const config = loadProducerConfig(env);
  if (!config.enabled) return null;
  const liveConfigFile = env.SOL_JITO_LIVE_SNAPSHOT_CONFIG_FILE ? String(env.SOL_JITO_LIVE_SNAPSHOT_CONFIG_FILE).trim() : "";
  let resolved = source;
  if (!resolved && (liveConfigFile || writerConfig)) {
    resolved = createLiveSnapshotRefreshSource({
      env,
      writerConfig: writerConfig ?? readWriterConfigFile(path.resolve(liveConfigFile), fsImpl),
      snapshotFetcher,
      rpc: snapshotRpc,
      fetchImpl,
      writeFile: config.snapshotFile ? path.resolve(config.snapshotFile) : null,
      maxAgeMs: config.snapshotMaxAgeMs,
      timeoutMs: parseOptionalPositiveIntEnv(env, "SOL_JITO_RPC_TIMEOUT_MS", 4_000, 500),
    });
  }
  if (!resolved && config.snapshotFile) {
    resolved = createPoolSnapshotFileSource({ file: path.resolve(config.snapshotFile), maxAgeMs: config.snapshotMaxAgeMs });
  }
  if (!resolved) return null;
  return createLiveOpportunityProducer({ source: resolved, config, env, tipCalibrator: calibrateFlashArbTipLamports });
}

/**
 * W68 (closes PR #707 P2-1): snapshot-backed SOLJITO-8 `klendFlashFeeReader` for `createSolLiveRuntime`. Answers from the
 * snapshot the producer last priced, so the live floor checks the same on-chain `flashLoanFeeSf` (2^60-scaled) the candidate was
 * sized with; the executor then refuses `KLEND_FLASH_FEE_EXCEEDS_CONFIG` / `KLEND_FLASH_LOAN_DISABLED`. Fails closed with a
 * `LiveExecutionRefusal` when there is no snapshot or it lacks the fee (`KLEND_FEE_TELEMETRY_MISSING`), when it is older than
 * `maxAgeMs` (`SNAPSHOT_STALE`), or when its reserve / market is not the one being borrowed from.
 */
export function createSnapshotKlendFlashFeeReader({
  latestSnapshot,
  maxAgeMs,
  nowFn = () => Date.now(),
  latestHeadSlot = null,
  maxSlotLag = DEFAULT_MAX_SLOT_LAG,
} = {}) {
  if (typeof latestSnapshot !== "function") throw new TypeError("latestSnapshot() is required");
  if (!Number.isSafeInteger(maxAgeMs) || maxAgeMs < 100) throw new RangeError("maxAgeMs must be an integer >= 100");
  const lagBound = toStrictBigInt(maxSlotLag, "maxSlotLag", { min: 0n });
  const missing = (detail) => new LiveExecutionRefusal("KLEND_FEE_TELEMETRY_MISSING", detail);
  return async function klendFlashFeeReader({ reserve = null } = {}) {
    const doc = latestSnapshot();
    if (!doc || typeof doc !== "object") throw missing("no live pool snapshot this cycle");
    const now = nowFn();
    if (!Number.isSafeInteger(doc.asOfMs) || now - doc.asOfMs > maxAgeMs || doc.asOfMs > now + 1_000) {
      throw new LiveExecutionRefusal("SNAPSHOT_STALE", `klend fee telemetry older than ${maxAgeMs} ms`);
    }
    if (doc.schema !== LIVE_POOL_SNAPSHOT_SCHEMA) throw missing("snapshot schema mismatch");
    const kr = doc.kaminoWsolReserve;
    if (!kr || typeof kr !== "object" || kr.flashLoanFeeSf === undefined || kr.flashLoanFeeSf === null || kr.flashLoanFeeSf === "") {
      throw missing("snapshot kaminoWsolReserve.flashLoanFeeSf missing");
    }
    let docSlot;
    let reserveSlot;
    try {
      docSlot = toStrictBigInt(doc.slot, "slot", { min: 1n });
      reserveSlot = toStrictBigInt(kr.slot, "kaminoWsolReserve.slot", { min: 1n });
    } catch (err) {
      throw missing(`snapshot slots invalid: ${errText(err, 80)}`);
    }
    const head = typeof latestHeadSlot === "function" ? latestHeadSlot() : null;
    if (head !== null && head !== undefined) {
      for (const [label, dataSlot] of [["snapshotSlot", docSlot], ["kaminoReserveSlot", reserveSlot]]) {
        const fresh = checkSlotFreshness({ dataSlot, currentSlot: head, maxSlotLag: lagBound, label });
        if (!fresh.ok) throw new LiveExecutionRefusal("SNAPSHOT_STALE", `${fresh.reason}: ${fresh.detail}`);
      }
    }
    if (String(kr.lendingMarket ?? "") !== KAMINO_MAIN_MARKET) throw missing("snapshot reserve is not on the Kamino Main Market");
    if (!reserve || !kr.address || String(kr.address) !== String(reserve)) throw missing("snapshot reserve does not match the borrowed reserve");
    let flashLoanFeeSf;
    try {
      flashLoanFeeSf = toStrictBigInt(kr.flashLoanFeeSf, "flashLoanFeeSf", { min: 0n, max: KAMINO_U64_MAX });
    } catch (err) {
      throw missing(errText(err, 80));
    }
    // W68: the same snapshot's KLend WSOL liquidity bounds the final borrow. Absent = no live bound (and no re-size); present
    // but malformed ("-1", "NaN", ...) refuses (#766 P1-1c: never fails open by dropping the bound).
    let availableLiquidityLamports = null;
    if (kr.availableLiquidityLamports !== undefined && kr.availableLiquidityLamports !== null) {
      try {
        availableLiquidityLamports = toStrictBigInt(kr.availableLiquidityLamports, "availableLiquidityLamports", { min: 0n, max: KAMINO_U64_MAX });
      } catch (err) {
        throw new LiveExecutionRefusal("KLEND_LIQUIDITY_TELEMETRY_INVALID", errText(err, 80));
      }
    }
    return { flashLoanFeeSf, availableLiquidityLamports, source: "live_pool_snapshot", snapshotSlot: String(doc.slot ?? "") };
  };
}

/** Refuses (LiveArmViolationError) an env that still carries a key-named variable: it must come from `deriveScannerEnv`. */
function assertKeylessEnv(env, what) {
  if (!env || typeof env !== "object" || Object.keys(keylessEnv(env)).length !== Object.keys(env).length) {
    throw new LiveArmViolationError(`${what} takes the keyless scanner env (deriveScannerEnv); a key-named variable is present`);
  }
}

/**
 * SPEED-2 / R-230: one speed-stack builder for the disarmed soak and the armed loop. `env` must be the keyless, disarmed scanner
 * env (`deriveScannerEnv`): a key-bearing or armed env throws `LiveArmViolationError`, which is never swallowed. Native kernels
 * load with the contract gate plus the startup parity self-test, then the read-only blockhash / fee / leader cache starts.
 * `SOL_JITO_SPEED_STACK=0` disables it; any other failure degrades to no speed stack (each scan then reads its head over RPC),
 * never to an unverified one.
 */
export async function startRunnerSpeedStack({
  env,
  cfg,
  rpcClient = null,
  fetchImpl = globalThis.fetch,
  log = (s) => process.stderr.write(s),
  createStack = createSolJitoSpeedStack,
  loadKernels = loadNativeSpeedKernels,
} = {}) {
  assertKeylessEnv(env, "the speed stack");
  enforceDisarmedMode(env);
  if (env.SOL_JITO_SPEED_STACK === "0") return { speedStack: null, rpcClient, reason: "SPEED_STACK_DISABLED" };
  try {
    await loadKernels({ scannerEnv: env, selfTest: true });
  } catch (err) {
    if (err instanceof LiveArmViolationError) throw err;
    log(`[sol_jito_runner] native kernels unavailable (exact JS twins decide): ${errText(err, 160)}\n`);
  }
  try {
    const rpc = rpcClient ?? createSolanaReadOnlyRpcClient({ rpcUrls: cfg.rpcUrls, timeoutMs: cfg.rpcTimeoutMs, env, fetchImpl });
    const leaderReader = createLeaderScheduleReader({ rpcUrls: cfg.rpcUrls, timeoutMs: cfg.rpcTimeoutMs, env, fetchImpl });
    const speedStack = createStack({
      env,
      rpcClient: rpc,
      leaderReader,
      jitoValidatorIdentities: String(env.SOL_JITO_JITO_VALIDATORS ?? "")
        .split(/[,\s]+/)
        .map((v) => v.trim())
        .filter(Boolean),
    });
    speedStack.start();
    return { speedStack, rpcClient: rpc, reason: "OK" };
  } catch (err) {
    if (err instanceof LiveArmViolationError) throw err;
    log(`[sol_jito_runner] speed stack disabled: ${errText(err, 200)}\n`);
    return { speedStack: null, rpcClient, reason: "SPEED_STACK_FAILED" };
  }
}

/**
 * P1-3: scanner config under `SOL_JITO_PRODUCER_DYNAMIC_TIP=1`. The scanner stays the executable / EV gate, but its legacy
 * urgency-anchored floor (P75 for `competitive`) would refuse thin arbs the dynamic auction prices, and its share bid had no
 * absolute cap. Floors drop to Jito's static minimum (the calibrator's own acceptance bound, `gross - minNet >= minTip`) and
 * the bid is capped at SOL_JITO_MAX_TIP_LAMPORTS or the executor's 5 SOL ceiling. The live executor then re-bids exactly.
 */
export function dynamicTipScanConfig(jitoConfig) {
  return {
    ...jitoConfig,
    tipFloorP50Lamports: 0n,
    tipFloorP75Lamports: 0n,
    tipFloorP95Lamports: 0n,
    maxTipLamports:
      jitoConfig.maxTipLamports !== null && jitoConfig.maxTipLamports !== undefined && jitoConfig.maxTipLamports < DEFAULT_FLASH_MAX_TIP_LAMPORTS
        ? jitoConfig.maxTipLamports
        : DEFAULT_FLASH_MAX_TIP_LAMPORTS,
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
  triangularOpportunities = null,
  catalogFeeder = null,
  fetchImpl = globalThis.fetch,
  nowFn = () => Date.now(),
  speedStack = null,
  live = null,
  opportunityProducer = null,
  tipFloorFeed = null,
  liquidationFeed = null,
  soakMetrics = SOL_JITO_SOAK_METRICS,
} = {}) {
  const soakStartNs = process.hrtime.bigint();
  // 1. Hard fail-closed disarmed guard BEFORE any I/O. The scan itself is always read-only: an armed process passes
  //    the keyless, disarmed scanner env here and the separate `live` runtime (sol_live_executor.mjs) for execution.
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
  // Speed stack: a warm, fresh background chain-head cache replaces the 4 chain-head RTTs (zero hot-path RPC).
  const cachedHead = speedStack && !cfg.useSample && breakerStatus.ok ? speedStack.cache.getChainHead({ nowMs: scanAtMs }) : null;
  const chainHeadSource = cachedHead ? "background_cache" : "rpc";

  // 2. Query read-only Solana RPC head when NOT in offline --sample mode and NOT halted
  if (cachedHead) {
    rpcHead = cachedHead;
    breakerStatus = safetyBreaker.recordSuccess();
  } else if (!cfg.useSample && breakerStatus.ok) {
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

  // 2b. Opt-in read-only live catalog (never in --sample; advisory: never fails the main scan)
  let liveCatalog = null;
  if (cfg.liveCatalog && !cfg.useSample) {
    if (!breakerStatus.ok || rpcError || !rpcHead || !activeRpc) {
      liveCatalog = {
        enabled: true,
        ok: false,
        skipped: breakerStatus.ok ? "NO_RPC_HEAD" : "BREAKER_HALTED",
      };
    } else {
      try {
        const feeder =
          catalogFeeder ||
          createPoolDiscoveryFeeder({
            rpc: activeRpc,
            fetchImpl,
            env,
            solPriceUsdMicros: cfg.jitoConfig.solPriceUsdMicros,
          });
        liveCatalog = await runLiveCatalogStage({ feeder, rpc: activeRpc, headSlot: rpcHead.slot });
      } catch (err) {
        // Advisory stage: report, but never let a flaky catalog feed trip the breaker that guards the
        // lending / LST engines (chain-head failures above are what feed the breaker).
        liveCatalog = { enabled: true, ok: false, error: errText(err, 200) };
      }
    }
  }

  // 3. Build scan context. The live tip floor is a synchronous cache read (never awaited here); caps apply downstream.
  const tipFloorRead = tipFloorFeed ? tipFloorFeed.resolve(cfg.jitoConfig) : null;
  const effectiveJitoConfig = {
    ...cfg.jitoConfig,
    ...(tipFloorRead ? tipFloorRead.floors : {}),
    // W68 PR #748 P1-2: only a fresh live read is "live"; a live floor above the caps is clamped (bid below_floor), never a
    // refusal. Fixed / fallback floors keep their refusal semantics.
    tipFloorSource: tipFloorRead?.status?.source === "live" ? TIP_FLOOR_SOURCES.LIVE : TIP_FLOOR_SOURCES.FIXED,
    // #822 r5: per percentile, whether the live read strictly lowered it (only those may bid below their floor)
    liveTipFloorLowered: tipFloorRead?.status?.source === "live" ? (tipFloorRead.lowered ?? null) : null,
    currentSlot: rpcHead?.slot ?? null,
    microLamportsPerCu:
      rpcHead && rpcHead.p75MicroLamportsPerCu > 0n
        ? rpcHead.p75MicroLamportsPerCu
        : cfg.jitoConfig.microLamportsPerCu,
  };

  const baseLendingInputs = Array.isArray(obligations)
    ? obligations
    : cfg.useSample
      ? SAMPLE_LENDING_OBLIGATIONS
      : [];
  // W69: live Kamino obligations (never in --sample, halted or headless); explicit / file entries win on an id collision.
  // Round 2 F4: the feed's sequential reads run CONCURRENTLY with the opportunity producer (awaited after it), so they never
  // sit ahead of the producer on the armed hot path. The scan never rejects here (its refusal becomes the cycle's reason).
  const liqFeedHeadSlot = rpcHead?.slot ?? null;
  const liqFeedPromise =
    liquidationFeed && !cfg.useSample && breakerStatus.ok && !rpcError && liqFeedHeadSlot
      ? Promise.resolve()
          .then(() => liquidationFeed.scan({ headSlot: liqFeedHeadSlot }))
          .catch((err) => ({ ok: false, reason: err?.code ?? "KLEND_FEED_ERROR", detail: errText(err, 160), obligations: [] }))
      : null;
  const baseLstInputs = Array.isArray(lstOpportunities)
    ? lstOpportunities
    : cfg.useSample
      ? SAMPLE_LST_CLMM_OPPORTUNITIES
      : [];

  // 3a. SOLJITO-1: read-only live producer (never in --sample, never while halted or without a head). Its entries supplement
  //     the explicit / file inputs; on an id collision the explicit entry wins.
  let producerCycle = null;
  let producerSkipped = null;
  if (opportunityProducer) {
    if (cfg.useSample) producerSkipped = "SAMPLE_MODE";
    else if (!breakerStatus.ok) producerSkipped = "BREAKER_HALTED";
    else if (rpcError || !rpcHead?.slot) producerSkipped = "NO_RPC_HEAD";
    else {
      try {
        producerCycle = await opportunityProducer.produce({ headSlot: rpcHead.slot, nowMs: scanAtMs, jitoConfig: effectiveJitoConfig });
        // P1-2: the live snapshot verified a newer head during its fetch; the scanner re-checks against the same head.
        if (producerCycle?.ok && typeof producerCycle.headSlot === "bigint" && producerCycle.headSlot > rpcHead.slot) {
          effectiveJitoConfig.currentSlot = producerCycle.headSlot;
        }
      } catch (err) {
        producerCycle = { ok: false, reason: "PRODUCER_ERROR", detail: errText(err, 160), lstOpportunities: [] };
      }
    }
  }
  const liqFeedCycle = liqFeedPromise ? await liqFeedPromise : null;
  // Same rule as the producer (P1-2): reserves read after the head prove a newer head for the scanner's slot gate.
  if (typeof liqFeedCycle?.observedSlot === "bigint" && liqFeedCycle.observedSlot > (effectiveJitoConfig.currentSlot ?? liqFeedHeadSlot)) {
    effectiveJitoConfig.currentSlot = liqFeedCycle.observedSlot;
  }
  const liveObligations = Array.isArray(liqFeedCycle?.obligations) ? liqFeedCycle.obligations : [];
  // W69: DISARMED only, one per cycle: shadow-simulate the verified liquidation leg of the first live Kamino row (status only).
  const kaminoShadowSim = !live && liquidationFeed && liveObligations.length && typeof activeRpc?.simulateTransaction === "function"
    ? await simulateKlendLiquidationLeg({ feed: liquidationFeed, rpc: activeRpc, row: liveObligations[0], headSlot: liqFeedCycle?.observedSlot ?? null })
    : null;
  const baseIds = new Set(baseLendingInputs.map((o) => String(o?.obligationId ?? "")));
  const lendingInputs = [...baseLendingInputs, ...liveObligations.filter((o) => !baseIds.has(String(o?.obligationId ?? "")))];
  const dynamicTip = opportunityProducer?.config?.dynamicTip === true;
  const lstInputs = mergeLstInputs(
    baseLstInputs,
    Array.isArray(producerCycle?.lstOpportunities) ? producerCycle.lstOpportunities : [],
  );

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
  const nextgenBundleEvaluations = [];
  const speedStackEvaluations = [];

  if (breakerStatus.ok && !rpcError) {
    lendingSummary = scanLendingLiquidations(lendingInputs, effectiveJitoConfig);
    lstSummary = scanLstClmmOpportunities(lstInputs, dynamicTip ? dynamicTipScanConfig(effectiveJitoConfig) : effectiveJitoConfig);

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
      nextgenBundleEvaluations.push(
        evaluateNextgenShadowBundle({
          opportunity: cand,
          jitoConfig: effectiveJitoConfig,
          leaderSlot: rpcHead?.slot ?? 310_000_102n,
          telemetryTsMs: cfg.useSample ? scanAtMs - 100 : cand.routingTelemetry?.observedMs ?? null,
          nowMs: scanAtMs,
          env,
        }),
      );
      if (speedStack) {
        speedStackEvaluations.push(
          evaluateSpeedStackShadowBundle({
            speedStack,
            grossProfitLamports:
              cand.surplusAfterFlashLamports ?? cand.grossProfitLamports ?? 0n,
            protocol: cand.protocol ?? null,
            venue: cand.dexVenue ?? cand.swapVenue ?? null,
            minNetProfitLamports: effectiveJitoConfig.minProfitLamports,
            nowMs: scanAtMs,
            env,
          }),
        );
      }
    }
  }

  const executableCandidates = [
    ...lendingSummary.results.filter((r) => r.executable),
    ...lstSummary.results.filter((r) => r.executable),
  ];
  const totalExecutableNetLamports = executableCandidates.reduce((acc, r) => acc + r.netProfitLamports, 0n);

  // 3b. Armed only: live execution of the executable candidates (fail closed per candidate; never while halted).
  const rawTriangular = Array.isArray(triangularOpportunities)
    ? triangularOpportunities
    : Array.isArray(producerCycle?.triangularOpportunities)
      ? producerCycle.triangularOpportunities
      : [];
  const liveTriangularEnabled = Boolean(live && live.liveTriangularEnabled === true);
  const promotedTriangularIds = new Set();
  let liveCycle = null;
  let liveError = null;
  let lendingShadowOnlyCount = 0;
  if (live && breakerStatus.ok && !rpcError) {
    try {
      // Upstream inputs may carry a resolved `execution` block (verified encoders); the scanners rebuild their results,
      // so it is re-attached here by id.
      const inputById = new Map(
        [...lendingInputs, ...lstInputs].map((o) => [String(o?.obligationId ?? o?.opportunityId ?? ""), o]),
      );
      const promotedTriangular = [];
      if (liveTriangularEnabled && rawTriangular.length) {
        for (const tri of rawTriangular) {
          const check = validateTriangularOpportunity(tri, {
            currentSlot: effectiveJitoConfig.currentSlot,
            maxSlotLag: effectiveJitoConfig.maxSlotLag,
          });
          if (!check.ok) continue;
          if (typeof tri.netProfitLamports !== "bigint" || tri.netProfitLamports < effectiveJitoConfig.minProfitLamports) continue;
          const tid = String(tri.opportunityId ?? "");
          if (!tid || promotedTriangularIds.has(tid)) continue;
          promotedTriangularIds.add(tid);
          promotedTriangular.push({ ...tri, executable: true, executionStatus: "LIVE_TRIANGULAR_ENABLED" });
        }
      }
      // Round 2 F4: a lending liquidation with no resolved `execution` block is refused by the executor
      // (EXECUTION_UNRESOLVED: NO_VERIFIED_ENCODER), so it never takes one of the K live slots; it stays in lendingSummary
      // and the shadow / keeper telemetry (counted below as shadowOnly).
      const liveCandidates = [
        ...executableCandidates.flatMap((c) => {
          const src = inputById.get(String(c.obligationId ?? c.opportunityId ?? ""));
          if (src?.execution) return [{ ...c, execution: src.execution }];
          // W69: a live-feed Kamino row goes to the verified encoder (sol_live_executor re-reads and re-checks it at build).
          if (c.kind === "SOL_LENDING_LIQUIDATION" && src?.protocol === "klend" && src?.kaminoLiquidation && live.klendLiquidationReserve && src.kaminoLiquidation.repayReserve === live.klendLiquidationReserve) {
            return [{ ...c, kaminoLiquidation: src.kaminoLiquidation }];
          }
          if (c.kind === "SOL_LENDING_LIQUIDATION") {
            lendingShadowOnlyCount += 1;
            return [];
          }
          return [c];
        }),
        ...promotedTriangular,
      ];
      // SOLJITO-9: a refused #1 no longer ends the cycle; the walk stops at the first sent bundle or a global refusal.
      liveCycle = await runLiveCycleTopK({
        live,
        candidates: liveCandidates,
        // P1-3: under the dynamic auction the executor re-bids every candidate with calibrateFlashArbTipLamports (live
        // P50 / P75 / P95, SOL_JITO_MAX_TIP_LAMPORTS or the 5 SOL cap) instead of the scanner's legacy bid.
        jitoConfig: dynamicTip ? { ...effectiveJitoConfig, recalibrateTip: true } : effectiveJitoConfig,
        maxCandidates: cfg.maxCandidatesPerCycle ?? DEFAULT_MAX_CANDIDATES_PER_CYCLE,
        maxSends: cfg.maxSendsPerCycle ?? 1,
      });
    } catch (err) {
      liveError = errText(err, 200);
      breakerStatus = safetyBreaker.recordFailure({ kind: "SOL_LIVE_CYCLE_ERROR", detail: liveError, revertBurnLamports: 0n });
    }
  }
  const triangularSubmittedThisCycle = (liveCycle?.results ?? []).filter(
    (r) => (promotedTriangularIds.has(r.id) || r.kind === TRIANGULAR_KIND) && r.status === "SENT",
  ).length;

  const nextgenAcceptedCount = nextgenBundleEvaluations.filter((b) => b.accepted).length;
  const nextgenDriftBlockedCount = nextgenBundleEvaluations.filter((b) => b.driftBlocked).length;
  const nextgenTotalNetEvLamports = nextgenBundleEvaluations
    .filter((b) => b.accepted)
    .reduce((acc, b) => acc + b.netEvLamports, 0n);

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
      tipFloorSource: tipFloorRead ? tipFloorRead.status : fixedTipFloorStatus(),
      // Executable bids this cycle that sit below the live tip floor because a cap clamped them (W68 PR #748 P1-2).
      tipBelowFloorCount: [...(lendingSummary.results ?? []), ...(lstSummary.results ?? [])].filter(
        (r) => r?.executable === true && r?.jito?.belowFloor === true,
      ).length,
      maxTipShareBp: effectiveJitoConfig.maxTipShareBp.toString(),
      minProfitLamports: effectiveJitoConfig.minProfitLamports.toString(),
      microLamportsPerCu: effectiveJitoConfig.microLamportsPerCu.toString(),
      lstSlippageBufferBp: String(effectiveJitoConfig.lstSlippageBufferBp ?? DEFAULT_LST_SLIPPAGE_BUFFER_BP),
      maxTipLamports: effectiveJitoConfig.maxTipLamports == null ? null : String(effectiveJitoConfig.maxTipLamports),
    },
    // W69 status truth: every USD figure below (bestNetProfitUsd, ...) is priced at this static SOL/USD assumption
    solPriceUsd: solPriceStatus(effectiveJitoConfig.solPriceUsdMicros),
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
        ...(live ? { liveExcludedNoEncoderCount: lendingShadowOnlyCount } : {}),
        ...(liquidationFeed
          ? { kaminoLiveFeed: liqFeedCycle ? { ok: liqFeedCycle.ok === true, ...(liqFeedCycle.ok ? { stats: liqFeedCycle.stats } : { reason: liqFeedCycle.reason, detail: liqFeedCycle.detail }) } : { ok: false, reason: "NOT_RUN" },
              ...(kaminoShadowSim ? { kaminoShadowSimulation: kaminoShadowSim } : {}) }
          : {}),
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
    nextgenAltShredstream: {
      adapterSchema: ALT_ADAPTER_SCHEMA,
      evaluatedCount: nextgenBundleEvaluations.length,
      acceptedCount: nextgenAcceptedCount,
      rejectedCount: nextgenBundleEvaluations.length - nextgenAcceptedCount,
      driftBlockedCount: nextgenDriftBlockedCount,
      aggregateNetEvLamports: nextgenTotalNetEvLamports.toString(),
      mtuCeilingBytes: SOLANA_MAX_TX_BYTES,
    },
    aggregateExecutableNetProfitLamports: totalExecutableNetLamports.toString(),
    aggregateExecutableNetProfitSol: formatLamportsAsSol(totalExecutableNetLamports),
    dryRunGuardDecisionsCount: guardDecisions.length,
    broadcastsAttempted: 0,
    ...(liveCatalog ? { liveCatalog } : {}),
    ...(opportunityProducer
      ? {
          liveProducer: {
            ...opportunityProducer.statusSummary(),
            ranThisCycle: producerCycle !== null,
            ...(producerSkipped ? { skipped: producerSkipped } : {}),
            ...(producerCycle?.reason === "PRODUCER_ERROR" ? { ok: false, reason: "PRODUCER_ERROR" } : {}),
            producedThisCycle: Array.isArray(producerCycle?.lstOpportunities) ? producerCycle.lstOpportunities.length : 0,
            // W68: 3-hop cycles stay shadow telemetry unless SOL_JITO_LIVE_ARMED=1 AND SOL_JITO_LIVE_TRIANGULAR=1.
            triangularThisCycle: Array.isArray(producerCycle?.triangularOpportunities) ? producerCycle.triangularOpportunities.length : 0,
            triangularLiveEnabled: liveTriangularEnabled,
            triangularSubmittedThisCycle,
          },
        }
      : {}),
    ...(speedStack
      ? {
          speedStack: {
            schema: SPEED_STACK_SCHEMA,
            chainHeadSource,
            evaluatedCount: speedStackEvaluations.length,
            acceptedCount: speedStackEvaluations.filter((e) => e.accepted).length,
            hotPathRpcCalls: 0,
            rejectionReasons: [...new Set(speedStackEvaluations.flatMap((e) => e.reasons))].slice(0, 16),
            snapshot: speedStack.snapshot({ nowMs: scanAtMs }),
          },
        }
      : {}),
    // Armed only: mode / liveArmed / broadcastsAttempted from the live executor, plus the fleet supervisor's gas keys
    // (`gas_balance_base_units`, `gasObservedAtMs`) at the top level, present only while the balance read is fresh.
    ...(live ? { ...live.statusFields(), liveError } : {}),
  };
  soakMetrics.recordCycle({
    latencyMs: elapsedMs(soakStartNs),
    opportunities: lendingSummary.executableCount + lstSummary.executableCount,
    profit: [lendingSummary.best, lstSummary.best].filter(Boolean).map((b) => ({
      usd: b.netProfitUsd ?? undefined,
      baseUnits: typeof b.netProfitLamports === "bigint" ? b.netProfitLamports : undefined,
      unit: "lamports",
    })),
    rpcOk: cfg.useSample ? null : rpcError ? false : rpcHead ? true : null,
    errors: rpcError ? ["RPC_HEAD_ERROR"] : [],
  });
  statusPayload.soakMetrics = soakMetrics.snapshot();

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
      nextgenShadowEvaluated: nextgenBundleEvaluations.length,
      nextgenShadowAccepted: nextgenAcceptedCount,
      aggregateNetProfitLamports: totalExecutableNetLamports.toString(),
      revertTipBurnLamports: "0",
      broadcastsAttempted: live ? statusPayload.broadcastsAttempted : 0,
      ...(live
        ? {
            liveArmed: true,
            liveTriangularEnabled,
            liveTriangularSubmitted: triangularSubmittedThisCycle,
            liveSubmitted: liveCycle?.submitted ?? 0,
            liveAttempted: liveCycle?.attempted ?? 0,
            liveStopReason: liveCycle?.stopReason ?? null,
            liveResults: (liveCycle?.results ?? []).map((r) => ({ id: r.id, status: r.status, reason: r.reason })),
            liveError,
          }
        : {}),
      ...(opportunityProducer
        ? { liveProducerProduced: Array.isArray(producerCycle?.lstOpportunities) ? producerCycle.lstOpportunities.length : 0 }
        : {}),
      ...(liveCatalog
        ? {
            liveCatalogOk: Boolean(liveCatalog.ok),
            liveCatalogVerifiedPools: liveCatalog.verifiedPoolCount ?? 0,
          }
        : {}),
    },
    { maxBytes: cfg.maxLogBytes, maxFiles: cfg.maxLogFiles },
  );

  return {
    status: statusPayload,
    lendingSummary,
    lstSummary,
    guardDecisions,
    nextgenBundleEvaluations,
    ...(speedStack ? { speedStackEvaluations } : {}),
    ...(live ? { liveCycle } : {}),
  };
}

// -----------------------------------------------------------------------------
// Armed entrypoint (SOL_JITO_LIVE_ARMED=1)
// -----------------------------------------------------------------------------

/**
 * Armed CLI path: builds the live runtime (fail-closed preflight -> exit 2 with every problem listed, no key material),
 * then scans with the disarmed scanner env and executes through the runtime. The signer lock is released on stop,
 * process exit, SIGINT / SIGTERM and any startup error.
 */
async function runArmedMain({ cli, cfg, env, scannerEnv, deps = {} }) {
  const log = deps.stderr ?? ((s) => process.stderr.write(s));
  const breaker = createSolanaSafetyBreaker({
    statePath: cfg.breakerStatePath,
    haltPath: cfg.haltPath,
    windowS: cfg.breakerWindowS,
    maxRollingFailures: cfg.maxRollingFailures,
    maxConsecutiveFailures: cfg.maxConsecutiveFailures,
  });
  // SOLJITO-1: the read-only producer is configured from the keyless scanner env BEFORE the key / lock / network, so a bad
  // producer config refuses with nothing held. Explicit inputs (deps) override it, as the opportunity file always did.
  let opportunityProducer = null;
  if (!deps.obligations && !deps.lstOpportunities) {
    try {
      opportunityProducer =
        deps.opportunityProducer !== undefined
          ? deps.opportunityProducer
          : createRunnerOpportunityProducer({
              env: scannerEnv,
              source: deps.poolSnapshotSource ?? null,
              snapshotFetcher: deps.snapshotFetcher ?? null,
              snapshotRpc: deps.snapshotRpc ?? null,
              fetchImpl: deps.fetchImpl ?? globalThis.fetch,
            });
    } catch (err) {
      log(`[sol_jito_runner] ARMED PREFLIGHT REFUSED (${SOL_ARMED_KEY}=1): producer config: ${errText(err, 200)}\n`);
      process.exitCode = 2;
      return { ok: false, exitCode: 2, armed: true, problems: [`PRODUCER_CONFIG_INVALID (${errText(err, 160)})`] };
    }
  }
  // W69: the read-only Kamino liquidation feed, also configured before the key / lock / network (bad config refuses here).
  let liquidationFeed = null;
  try {
    if (!deps.obligations) {
      liquidationFeed = (deps.createLiquidationFeed ?? createRunnerKlendLiquidationFeed)({ env: scannerEnv, rpcUrls: cfg.rpcUrls, fetchImpl: deps.fetchImpl ?? globalThis.fetch });
    }
  } catch (err) {
    log(`[sol_jito_runner] ARMED PREFLIGHT REFUSED (${SOL_ARMED_KEY}=1): klend liquidation feed: ${errText(err, 200)}\n`);
    process.exitCode = 2;
    return { ok: false, exitCode: 2, armed: true, problems: [`KLEND_LIQ_FEED_CONFIG_INVALID (${errText(err, 160)})`] };
  }
  // The live Jupiter legs take the same deep-pool slippage the scanner and producer price with, unless the operator set
  // SOL_JITO_LIVE_SLIPPAGE_BPS explicitly (the leg-2 on-chain profit floor of R-219 is unchanged either way).
  const liveSlippageExplicit = env.SOL_JITO_LIVE_SLIPPAGE_BPS !== undefined && String(env.SOL_JITO_LIVE_SLIPPAGE_BPS).trim() !== "";
  const runtimeEnv = liveSlippageExplicit ? env : { ...env, SOL_JITO_LIVE_SLIPPAGE_BPS: String(cfg.jitoConfig.lstSlippageBufferBp) };
  // W68 (PR #707 P2-1): with a snapshot-backed producer the live floor re-checks the KLend fee against that snapshot
  // (SOLJITO-8 enforced instead of null). SOL_JITO_KLEND_FEE_FROM_SNAPSHOT=0 opts out; anything but 0 / 1 refuses.
  let klendFlashFeeReader = deps.klendFlashFeeReader !== undefined ? deps.klendFlashFeeReader : null;
  try {
    const feeFlag = String(env.SOL_JITO_KLEND_FEE_FROM_SNAPSHOT ?? "1").trim() || "1";
    if (feeFlag !== "0" && feeFlag !== "1") throw new RangeError("SOL_JITO_KLEND_FEE_FROM_SNAPSHOT must be 0 or 1");
    if (klendFlashFeeReader === null && feeFlag === "1" && opportunityProducer && typeof opportunityProducer.latestSnapshot === "function") {
      klendFlashFeeReader = createSnapshotKlendFlashFeeReader({
        latestSnapshot: () => opportunityProducer.latestSnapshot(),
        latestHeadSlot: typeof opportunityProducer.latestHeadSlot === "function" ? () => opportunityProducer.latestHeadSlot() : null,
        maxSlotLag: cfg.jitoConfig.maxSlotLag,
        maxAgeMs: opportunityProducer.config?.snapshotMaxAgeMs ?? 2_000,
        nowFn: deps.nowFn ?? (() => Date.now()),
      });
    }
  } catch (err) {
    log(`[sol_jito_runner] ARMED PREFLIGHT REFUSED (${SOL_ARMED_KEY}=1): ${errText(err, 200)}\n`);
    process.exitCode = 2;
    return { ok: false, exitCode: 2, armed: true, problems: [`KLEND_FEE_READER_CONFIG_INVALID (${errText(err, 160)})`] };
  }
  let runtime;
  try {
    runtime = await (deps.createRuntime ?? createSolLiveRuntime)({
      env: runtimeEnv,
      cfg,
      fetchImpl: deps.fetchImpl ?? globalThis.fetch,
      nowFn: deps.nowFn,
      signerLockDir: deps.signerLockDir,
      haltPaths: deps.haltPaths ?? null,
      breaker,
      requireMainnetGenesis: deps.requireMainnetGenesis ?? true,
      klendFlashFeeReader,
      // W69: the verified Kamino liquidation slice re-reads its obligation on every provider at build time.
      // #845 round 2: the reader gets the cycle head bound ({ headSlot, maxSlotLag }) and reads every account at one slot.
      klendLiquidationReader: liquidationFeed ? (address, opts) => liquidationFeed.readObligation(address, opts) : null,
      klendLiquidationCodec: liquidationFeed ? Object.freeze({ evaluate: evaluateKlendObligation, encode: encodeVerifiedKlendLiquidation }) : null,
      // W69: Kamino's + Jupiter's lookup tables are read through the same quorum and reply validator as the plan (#845 round 3).
      klendLookupTableReader: liquidationFeed ? (keys, opts) => liquidationFeed.readAccounts(keys, opts) : null,
      triangularLegBuilders: deps.triangularLegBuilders ?? null,
      onEvent: (type, payload) => {
        try {
          appendRotatedEvent(cfg.eventsPath, { ts: new Date().toISOString(), event: type, ...payload }, { maxBytes: cfg.maxLogBytes, maxFiles: cfg.maxLogFiles });
        } catch {
          // event log failures never break the live pipeline
        }
      },
    });
  } catch (err) {
    const problems = Array.isArray(err?.problems) ? err.problems : [errText(err, 200)];
    log(`[sol_jito_runner] ARMED PREFLIGHT REFUSED (${SOL_ARMED_KEY}=1): ${redactUrl(problems.join("; ")).slice(0, 900)}\n`);
    process.exitCode = 2;
    return { ok: false, exitCode: 2, armed: true, problems };
  }

  const releaseOnExit = () => runtime.release();
  process.once("exit", releaseOnExit);
  const fetchImpl = deps.fetchImpl ?? globalThis.fetch;
  let scanRpc;
  try {
    scanRpc = createSolanaReadOnlyRpcClient({ rpcUrls: cfg.rpcUrls, timeoutMs: cfg.rpcTimeoutMs, env: scannerEnv, fetchImpl });
  } catch (err) {
    runtime.release();
    process.removeListener("exit", releaseOnExit);
    log(`[sol_jito_runner] ARMED PREFLIGHT REFUSED (${SOL_ARMED_KEY}=1): ${errText(err, 200)}\n`);
    process.exitCode = 2;
    return { ok: false, exitCode: 2, armed: true, problems: [errText(err, 200)] };
  }
  // SPEED-2 / R-230: the armed loop runs the same speed stack as the disarmed soak, from the keyless scanner env and the same
  // read-only client. `--once` has no background cache to warm, so it only loads the verified kernels. A LiveArmViolationError
  // (key-bearing or armed env reaching a read-only module) is never swallowed: the runtime and lock are released and it is
  // rethrown, so `main()` exits 2.
  const refuseArmViolation = (err) => {
    runtime.release();
    process.removeListener("exit", releaseOnExit);
    throw err;
  };
  let speedStack = null;
  if (!cli.once) {
    try {
      const built = await (deps.startSpeedStack ?? startRunnerSpeedStack)({ env: scannerEnv, cfg, rpcClient: scanRpc, fetchImpl, log });
      speedStack = built?.speedStack ?? null;
    } catch (err) {
      if (err instanceof LiveArmViolationError) refuseArmViolation(err);
      log(`[sol_jito_runner] speed stack disabled: ${errText(err, 200)}\n`);
      speedStack = null;
    }
  } else {
    try {
      await (deps.loadKernels ?? loadNativeSpeedKernels)({ scannerEnv, selfTest: true });
    } catch (err) {
      if (err instanceof LiveArmViolationError) refuseArmViolation(err);
      log(`[sol_jito_runner] native kernels unavailable (exact JS twins decide): ${errText(err, 160)}\n`);
    }
  }
  const tipFloorFeed = buildRunnerTipFloorFeed(cfg, deps, fetchImpl, { once: cli.once });
  const scanArgs = {
    env: scannerEnv,
    liquidationFeed,
    config: cfg,
    breaker,
    ...(deps.nowFn ? { nowFn: deps.nowFn } : {}),
    fetchImpl,
    rpcClient: scanRpc,
    live: runtime,
    speedStack,
    opportunityProducer,
    tipFloorFeed,
    obligations: deps.obligations ?? null,
    lstOpportunities: deps.lstOpportunities ?? null,
    triangularOpportunities: deps.triangularOpportunities ?? null,
  };
  // Candidate source when armed: SOL_JITO_OPPORTUNITY_FILE (fresh snapshot per cycle; stale / missing = no candidates).
  const opportunityFile = env.SOL_JITO_OPPORTUNITY_FILE ? path.resolve(String(env.SOL_JITO_OPPORTUNITY_FILE)) : null;
  const opportunityMaxAgeMs = parseOptionalPositiveIntEnv(env, "SOL_JITO_OPPORTUNITY_MAX_AGE_MS", 2_000, 100);
  const argsForCycle = () => {
    if (!opportunityFile || deps.obligations || deps.lstOpportunities) return scanArgs;
    const snap = readOpportunitySnapshot(opportunityFile, { nowMs: Date.now(), maxAgeMs: opportunityMaxAgeMs });
    return { ...scanArgs, obligations: snap.obligations, lstOpportunities: snap.lstOpportunities };
  };
  if (cli.once) {
    try {
      const res = await runScanOnce(argsForCycle());
      (deps.stdout ?? ((s) => process.stdout.write(s)))(`${redactUrl(serializeJsonSafe(res.status, 0))}\n`);
      return { ok: true, exitCode: 0, armed: true, status: res.status, liveCycle: res.liveCycle };
    } finally {
      runtime.release();
      process.removeListener("exit", releaseOnExit);
    }
  }

  runtime.start();
  if (tipFloorFeed) tipFloorFeed.start();
  const { loop, stop: shutdown } = await startSolPushLoop({
    cfg,
    deps,
    log,
    label: "armed scan",
    runCycle: () => runScanOnce(argsForCycle()),
    onStop: () => {
      if (speedStack) speedStack.stop();
      if (tipFloorFeed) tipFloorFeed.stop();
      runtime.release();
      process.removeListener("exit", releaseOnExit);
    },
  });
  return { ok: true, exitCode: 0, armed: true, loop, stop: shutdown, runtime, speedStack, opportunityProducer, tipFloorFeed };
}

/**
 * W68 round 5 (Gemini P1, starvation): the one loop shape both sol_jito main() paths (armed and disarmed) run. The poll
 * timer and the SIGINT / SIGTERM handlers are in place BEFORE the relay bus opens; the first cycle is started and only
 * IT is awaited (a one-shot latch), never the coalesced loop going idle (its trigger() drains until idle, which a steady
 * stream of bus wakes can postpone forever). After stop() every queued run is a no-op and no bus event wakes anything.
 * Resolves to { loop, solPush, stop } once the first cycle is done.
 */
async function startSolPushLoop({ cfg, deps, log, label, runCycle, onStop }) {
  let stopped = false;
  let solPush = null;
  let firstCycleDone;
  const firstCycle = new Promise((resolve) => {
    firstCycleDone = resolve;
  });
  const loop = createCoalescedLoop(
    async () => {
      try {
        if (stopped || !(await solPush.beginCycle()) || stopped) return;
        await runCycle();
      } finally {
        firstCycleDone();
      }
    },
    {
      onError: (err) => {
        log(`[sol_jito_runner] ${label} error: ${errText(err, 200)}\n`);
      },
    },
  );
  const timer = setInterval(() => {
    if (!stopped && solPush?.pollTick()) void loop.trigger();
  }, cfg.pollMs);
  // W68 round 6 (Gemini P1, finding 2): drain BEFORE release. Synchronously stop (queued runs become no-ops), clear the
  // poll timer, close the relay bus and drop the signal handlers; then await the ONE in-flight cycle and only then run
  // onStop (which releases the armed runtime's signer lock): a replacement can never take the lock while a bundle of
  // this process is between sign and send, and an in-flight reduce-only bundle finishes with the lock held. Bounded by
  // SHUTDOWN_DRAIN_TIMEOUT_MS: on timeout onStop is NOT run (the lock stays held) and a direct run exits the process
  // (see push_trigger.mjs for the trade-off). Returns a promise resolving { drained }.
  let stopping = null;
  const stop = () => {
    if (stopping) return stopping;
    stopped = true;
    clearInterval(timer);
    solPush?.close();
    process.removeListener("SIGINT", stop);
    process.removeListener("SIGTERM", stop);
    stopping = (async () => {
      const { drained } = await drainInFlight(() => loop.idle(), { timeoutMs: deps.shutdownDrainTimeoutMs ?? SHUTDOWN_DRAIN_TIMEOUT_MS });
      if (!drained) {
        log("[sol_jito_runner] SHUTDOWN_DRAIN_TIMEOUT: the in-flight cycle did not finish; exiting with the signer lock held\n");
        process.exitCode = SHUTDOWN_DRAIN_TIMEOUT_EXIT_CODE;
        const exit = deps.exitOnDrainTimeout ?? (isDirectRun ? (c) => process.exit(c) : null);
        if (typeof exit === "function") exit(SHUTDOWN_DRAIN_TIMEOUT_EXIT_CODE);
        return { drained: false };
      }
      onStop();
      process.exitCode = 0;
      return { drained: true };
    })();
    return stopping;
  };
  process.once("SIGINT", stop);
  process.once("SIGTERM", stop);
  try {
    solPush = createSolPushTrigger({
      busConfig: cfg.pushBus ?? null,
      pollMs: cfg.pollMs,
      onTrigger: () => {
        if (!stopped) void loop.trigger();
      },
      log,
      ...(deps.nowFn ? { now: deps.nowFn } : {}),
      connectImpl: deps.busConnectImpl,
      ...(deps.pushMinWakeSpacingMs !== undefined ? { minWakeSpacingMs: deps.pushMinWakeSpacingMs } : {}),
    });
  } catch (err) {
    stop();
    throw err;
  }
  void loop.trigger(); // the first cycle (polled)
  await firstCycle;
  return { loop, solPush, stop };
}

// -----------------------------------------------------------------------------
// W68 push trigger: the relay's loopback event bus (account deltas + slot heartbeats)
// -----------------------------------------------------------------------------

/**
 * `SOL_JITO_EVENT_BUS_PORT` (loopback TCP) or `SOL_JITO_EVENT_BUS_SOCKET` (unix socket) of
 * deploy/solana_laserstream_relay.mjs `--event-bus-port / --event-bus-socket`. Set => push is the default trigger.
 * Both set, or a port outside 1-65535, is refused. Empty => null (poll only, unchanged).
 */
export function solPushBusConfig(env = process.env) {
  const portRaw = String(env.SOL_JITO_EVENT_BUS_PORT ?? "").trim();
  const socketRaw = String(env.SOL_JITO_EVENT_BUS_SOCKET ?? "").trim();
  if (portRaw && socketRaw) throw new RangeError("set only one of SOL_JITO_EVENT_BUS_PORT / SOL_JITO_EVENT_BUS_SOCKET");
  if (socketRaw) return { socketPath: path.resolve(socketRaw) };
  if (!portRaw) return null;
  const port = /^\d{1,5}$/.test(portRaw) ? Number(portRaw) : NaN;
  if (!Number.isSafeInteger(port) || port < 1 || port > 65_535) throw new RangeError("SOL_JITO_EVENT_BUS_PORT must be 1-65535");
  return { port, host: "127.0.0.1" };
}

/**
 * W69 r3 (#779): how long after the last account delta (`sol_delta`, changed or not) the bus's other topics (slot heartbeats,
 * meme frames, logs) still count as proof that the push is live. A relay that streams slots but no account (subscribed to
 * nothing, a wrong program id, an x-token the account stream refuses) never proves it: the poll fallback keeps running.
 */
export const SOL_PUSH_DELTA_LIVENESS_MS = 10_000;

/**
 * Push trigger over the relay bus. A changed account delta (`sol_delta`) wakes a cycle (wake-up only: every cycle takes
 * its own single-slot RPC snapshot); every other topic (slot heartbeats, meme frames, logs) only proves the stream live,
 * and (W69 r3) only within `deltaLivenessMs` of the last sol_delta: slot heartbeats alone never mark the push healthy.
 * W68 round 4: no sequence bookkeeping (a relay reconnect restarting its seq can never wedge the trigger). A socket close
 * marks the stream down at once and no event for 2 s marks it stale: either way the poll timer (its own setInterval)
 * runs cycles again and keeper_status.json reports soakMetrics.pushTrigger.healthy=false. Wake-driven cycles are spaced
 * at least `minWakeSpacingMs` apart. Every candidate still passes the snapshot slot-freshness and
 * SOL_JITO_OPPORTUNITY_MAX_AGE_MS gates.
 */
export function createSolPushTrigger({ busConfig = null, pollMs = null, onTrigger = () => {}, log = () => {}, now = Date.now, connectImpl = undefined, minWakeSpacingMs = undefined, deltaLivenessMs = SOL_PUSH_DELTA_LIVENESS_MS } = {}) {
  const livenessMs = Number(deltaLivenessMs);
  if (!Number.isSafeInteger(livenessMs) || livenessMs <= 0) throw new RangeError("deltaLivenessMs must be a positive integer");
  let lastDeltaMs = null;
  let unprovenEvents = 0; // non-delta events that arrived with no recent delta (a slot-only stream)
  const gate = busConfig ? createPushHeadGate({ label: "relay_event_bus", unit: "bus_event", expectedIntervalMs: 400, staleAfterMs: 2_000, requireSeq: false, now }) : null;
  const set = createPushTriggerSet({ gates: [gate], coversAllChains: true, pollMs, now, ...(minWakeSpacingMs !== undefined ? { minWakeSpacingMs } : {}) });
  SOL_JITO_SOAK_METRICS.attachPushTrigger(() => set.health());
  let pollDue = true; // the first cycle always runs
  const bus = gate
    ? createLoopbackBusTrigger({
        ...busConfig,
        topics: null, // every topic proves the stream live; only a changed sol_delta wakes a cycle
        ...(connectImpl ? { connectImpl } : {}),
        onClose: () => gate.markDown(),
        onEvent: ({ topic, payload }) => {
          const t = Number(now());
          if (topic === "sol_delta") lastDeltaMs = t;
          else if (lastDeltaMs === null || !(t - lastDeltaMs <= livenessMs)) {
            unprovenEvents += 1;
            return; // a heartbeat with no account delta behind it proves nothing about the deltas the bot waits for
          }
          const trigger = topic === "sol_delta" && payload?.contentChanged !== false;
          if (gate.offer({ topic }, { trigger })) {
            set.notePush();
            onTrigger();
          }
        },
        onError: ({ error }) => log(`[sol_jito_runner] event bus: ${error}\n`),
      })
    : null;
  return {
    set,
    gate,
    /** Cycle start: consumes the pending wake; false => a queued run whose wake an earlier cycle consumed (skip). */
    async beginCycle() {
      const woken = await set.takeWakes();
      const polled = pollDue;
      pollDue = false;
      return polled || Object.keys(woken).length > 0;
    },
    /** Poll-timer tick: true => run a polled cycle now (no bus, or the bus is stale). */
    pollTick() {
      if (!set.onPollTick()) return false;
      pollDue = true;
      return true;
    },
    /** W69 r3: the delta-liveness view (non-delta events ignored for want of a recent sol_delta). */
    liveness: () => ({ lastDeltaMs, deltaLivenessMs: livenessMs, unprovenEvents }),
    close: () => bus?.close(),
  };
}

// -----------------------------------------------------------------------------
// CLI Entrypoint
// -----------------------------------------------------------------------------

export async function main(argv = process.argv.slice(2), env = process.env, deps = {}) {
  let cli;
  let cfg;
  let armed = false;
  try {
    // Hard fail-closed arm check BEFORE any CLI/RPC/file side effects: "0"/unset = disarmed, "1" = armed live,
    // anything else exits 2. Armed runs are live-only: the offline modes would silently skip the live preflight.
    armed = readLiveArmFlag(env, SOL_ARMED_KEY);
    // W68: SOL_JITO_LIVE_TRIANGULAR must be unset/"0"/"1" (any other value exits 2 before I/O); never arms by itself.
    readLiveTriangularFlag(env);
    if (!armed) enforceDisarmedMode(env);
    cli = parseCliArgs(argv);
    if (armed && (cli.useSample || cli.emitShadowTelemetryDir)) {
      throw new LiveArmViolationError(
        `${SOL_ARMED_KEY}=1 refuses the offline --sample / --emit-shadow-telemetry modes (disarm with ${SOL_ARMED_KEY}=0)`,
      );
    }
    if (armed) {
      const scannerEnv = deriveScannerEnv(env);
      cfg = loadRunnerConfig(scannerEnv, {
        pollMs: cli.pollMs,
        stateDir: cli.stateDir,
        useSample: false,
        liveCatalog: Boolean(cli.liveCatalog),
      });
      cfg.pushBus = solPushBusConfig(env); // W68: a configured relay bus is the default trigger (bad value exits here)
      return await runArmedMain({ cli, cfg, env, scannerEnv, deps });
    }
    if (cli.emitShadowTelemetryDir) {
      const emitted = emitShadowReplayTelemetry({
        targetDir: cli.emitShadowTelemetryDir,
        env,
      });
      process.stdout.write(`${redactUrl(serializeJsonSafe(emitted.payload, 0))}\n`);
      return { ok: true, exitCode: 0, outputPath: emitted.outputPath, telemetry: emitted.payload };
    }
    cfg = loadRunnerConfig(env, {
      pollMs: cli.pollMs,
      stateDir: cli.stateDir,
      useSample: cli.useSample,
      liveCatalog: Boolean(cli.liveCatalog),
    });
    cfg.pushBus = cfg.useSample ? null : solPushBusConfig(env); // W68: a configured relay bus is the default trigger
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

  // The live catalog keeps ONE read-only RPC client + feeder across loop iterations so the slot-keyed
  // static snapshot cache survives (no per-poll re-hydration of mints / pool owners).
  let sharedRpc = null;
  let sharedFeeder = null;
  if (cfg.liveCatalog) {
    try {
      sharedRpc = createSolanaReadOnlyRpcClient({
        rpcUrls: cfg.rpcUrls,
        timeoutMs: cfg.rpcTimeoutMs,
        env,
      });
      sharedFeeder = createPoolDiscoveryFeeder({
        rpc: sharedRpc,
        env,
        solPriceUsdMicros: cfg.jitoConfig.solPriceUsdMicros,
      });
    } catch (err) {
      process.stderr.write(`[sol_jito_runner] FATAL: ${errText(err, 240)}\n`);
      process.exitCode = 1;
      return { ok: false, exitCode: 1, error: errText(err, 240) };
    }
  }
  // A disarmed host may still carry a signing key in its env (e.g. one shared with another bot): the producer, the speed stack
  // and the native kernels only ever see the keyless copy, exactly as in the armed path.
  const keylessScanEnv = deriveScannerEnv(env);
  const fatal = (err, what) => {
    const code = err instanceof LiveArmViolationError ? 2 : 1;
    process.stderr.write(`[sol_jito_runner] FATAL: ${what}: ${errText(err, 240)}\n`);
    process.exitCode = code;
    return { ok: false, exitCode: code, error: errText(err, 240) };
  };
  // SOLJITO-1: the same read-only producer the armed loop uses (shadow here; never in --sample).
  let opportunityProducer = null;
  if (!cfg.useSample) {
    try {
      opportunityProducer = (deps.createProducer ?? createRunnerOpportunityProducer)({
        env: keylessScanEnv,
        source: deps.poolSnapshotSource ?? null,
        snapshotFetcher: deps.snapshotFetcher ?? null,
        snapshotRpc: deps.snapshotRpc ?? null,
        fetchImpl: deps.fetchImpl ?? globalThis.fetch,
      });
    } catch (err) {
      return fatal(err, "producer config");
    }
  }
  // Speed stack (loop mode only; SOL_JITO_SPEED_STACK=0 disables): background processed-blockhash / fee / leader-schedule
  // cache so each scan reads its chain head with zero RTTs, plus contract- and self-test-verified native N-API kernels. The
  // armed loop builds it with the same `startRunnerSpeedStack`, so the soak measures the path that trades (SPEED-2).
  let speedStack = null;
  if (!cli.once && !cfg.useSample) {
    try {
      const built = await (deps.startSpeedStack ?? startRunnerSpeedStack)({ env: keylessScanEnv, cfg, rpcClient: sharedRpc });
      speedStack = built?.speedStack ?? null;
      sharedRpc = built?.rpcClient ?? sharedRpc;
    } catch (err) {
      return fatal(err, "speed stack");
    }
  }
  const tipFloorFeed = buildRunnerTipFloorFeed(cfg, deps, deps.fetchImpl ?? globalThis.fetch, { once: cli.once });
  let liquidationFeed = null;
  if (!cfg.useSample) {
    try {
      liquidationFeed = (deps.createLiquidationFeed ?? createRunnerKlendLiquidationFeed)({ env: keylessScanEnv, rpcUrls: cfg.rpcUrls, fetchImpl: deps.fetchImpl ?? globalThis.fetch });
    } catch (err) {
      return fatal(err, "klend liquidation feed");
    }
  }
  const scanArgs = {
    env,
    liquidationFeed,
    config: cfg,
    breaker,
    rpcClient: sharedRpc,
    catalogFeeder: sharedFeeder,
    speedStack,
    opportunityProducer,
    tipFloorFeed,
    ...(deps.nowFn ? { nowFn: deps.nowFn } : {}),
  };

  if (cli.once) {
    const res = await runScanOnce(scanArgs);
    process.stdout.write(`${redactUrl(serializeJsonSafe(res.status, 0))}\n`);
    return { ok: true, exitCode: 0, status: res.status };
  }

  if (tipFloorFeed) tipFloorFeed.start();
  const { loop, stop: shutdown } = await startSolPushLoop({
    cfg,
    deps,
    log: (s) => process.stderr.write(s),
    label: "scan",
    runCycle: () => runScanOnce(scanArgs),
    onStop: () => {
      if (speedStack) speedStack.stop();
      if (tipFloorFeed) tipFloorFeed.stop();
    },
  });
  return { ok: true, exitCode: 0, loop, stop: shutdown, speedStack, tipFloorFeed };
}

const isDirectRun =
  process.argv[1] && path.resolve(process.argv[1]) === path.resolve(__filename);
if (isDirectRun) {
  main().catch((err) => {
    process.stderr.write(`[sol_jito_runner] unhandled error: ${errText(err, 240)}\n`);
    process.exitCode = 1;
  });
}
