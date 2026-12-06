/**
 * APEX Wave 20-B — Unified Coalesced HyperCore <-> HyperEVM Precompile & Cross-Pool Arb Dry-Run Runner.
 *
 * Strictly disarmed dry-run CLI / daemon (Pure Lane A):
 *   - Enforces HYPERCORE_ARB_LIVE_ARMED=0 before ANY network or disk I/O (any other value exits 2).
 *   - Coalesced non-overlapping scan loop (--once, --poll-ms <ms>, --sample, --state-dir <dir>).
 *   - Strict 5-method read-only RPC allowlist + chainId === 999 verification + multi-endpoint failover.
 *   - HALT kill switch at state/paper/hypercore_evm_arb/HALT (fail-closed -> exit 3 under --once).
 *   - Persisted rolling breaker (breaker_state.json -> trips & writes HALT).
 *   - Atomic keeper_status.json / keeper_status.sample.json + size-rotated events.jsonl.
 *
 * ZERO EXTERNAL RUNTIME DEPENDENCIES: Node 20+/22 ESM built-ins only.
 */
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import {
  BPS,
  BROADCAST_CAPABLE,
  DEFAULT_STATE_DIR,
  FN_AGGREGATE3,
  HYPEREVM_CHAIN_ID,
  MULTICALL3_ADDRESS,
  SCHEMA_VERSION,
  SafetyError,
  USD_MICRO,
  WAD,
  abiEncode,
  abiFn,
  abiWord,
  appendEvent,
  assertDisarmed,
  assertReadOnlyMethod,
  atomicWriteFileSync,
  checkHalt,
  ethCall,
  createCircuitBreaker,
  createCoalescedRunner,
  errText,
  getGasPriceWei,
  getHead,
  loadEnvFile,
  makeFailoverRpc,
  parseDecimalToScaled,
  readJsonFile,
  redactUrl,
  reqAddress,
  reqInt,
  safeJson,
  sleep,
  splitList,
  toQuantity,
} from "./rpc_safety.mjs";
import {
  FN_GET_RESERVES,
  FN_GLOBAL_STATE,
  FN_SLOT0,
  FN_WOOFI_QUERY_SWAP,
  PRECOMPILE_ADDRESSES,
  createHyperEvmWsNewHeadsTrigger,
  parseWsNewHeadNotification,
  readCoreAndPoolsSnapshot,
  validateHyperEvmWsUrl,
  wadPriceToSqrtPriceX96,
  wadToPerpRawPx,
  wadToSpotRawPx,
} from "./precompile_reader.mjs";
import {
  DEFAULT_CORE_ASSETS,
  DEFAULT_HYPEREVM_POOLS,
  DEFAULT_SCAN_CONFIG,
  scanDislocations,
} from "./dislocation_scanner.mjs";
import {
  COREWRITER_REPAYS_FLASH,
  COREWRITER_SETTLEMENT_MODE,
  COREWRITER_SINGLE_TX_ATOMIC,
  DEFAULT_BUFFER_Z_SCALE100,
  DEFAULT_CORE_PERP_TAKER_FEE_BP,
  DEFAULT_MIN_HYPE_GAS_RESERVE_WEI,
  DEFAULT_SIGMA_1D_BP,
  HYPEREVM_SMALL_BLOCK_GAS_CAP,
  MAX_COREWRITER_DELAY_MS,
  SCHEMA as COREWRITER_BUFFER_SCHEMA,
  computeAdverseMoveBuffer,
  evaluateCoreWriterAsyncBuffer,
} from "./corewriter_async_buffer.mjs";
import {
  DeterministicFailureCache,
  ExactHopQuoteCache,
  RouteDependencyIndex,
  RoutePriorityQueue,
  canonicalDependencyContentDigest,
  computeMonotonicLatencyBreakdown,
  feeAdjustedCyclePrescreen,
  hasRelevantDependencyUpdate,
  newBeamSearchStats,
  readMonotonicNs,
  searchLiquidityAwareRoute,
} from "../deploy/multichain_route_cache_engine.mjs";
import {
  DEFAULT_HYPERCORE_PERP_FEE_PPM,
  DEFAULT_HYPERCORE_SPOT_FEE_PPM,
  FLEET_KERNELS_CONTRACT,
  fleetKernelsContract,
  loadNativeHypercoreKernel,
  mcHypercoreEvmArbQuoteTwin,
  nativeHypercoreKernelStatus,
  quoteHypercoreEvmArb,
  resetNativeHypercoreKernel,
} from "./native_hypercore_kernel.mjs";
import {
  BASIS_DIRECTIONS,
  BLOCK_LANES,
  HYPEREVM_BIG_BLOCK_GAS_LIMIT,
  HYPEREVM_BIG_BLOCK_SAFETY_CEILING,
  HYPEREVM_SMALL_BLOCK_GAS_LIMIT,
  HYPEREVM_SMALL_BLOCK_SAFETY_CEILING,
  L1READ_PRECOMPILES,
  LIVE_ORDER_CAPABLE as BASIS_OVERDRIVE_LIVE_ORDER_CAPABLE,
  SCHEMA as BASIS_OVERDRIVE_SCHEMA,
  checkL1BlockLagAndFreshness,
  classifyDualBlockOpportunity,
  compareProfitDensity,
  computeEip1559PriorityBid,
  decodeL1ReadBbo,
  decodeL1ReadBundle,
  decodeL1ReadL1BlockNumber,
  decodeL1ReadMarkPx,
  decodeL1ReadOraclePx,
  decodeL1ReadPerpAssetInfo,
  decodeL1ReadSpotInfo,
  decodeL1ReadSpotPx,
  evaluateCoreWriterLatencyGuard,
  optimizeHyperCoreBasisArb,
  packBigBlockCascade,
  planHyperCoreBasisOverdrive,
  scheduleDualBlockAuction,
  splitRouteHyperEvmSwap,
} from "./hypercore_basis_overdrive.mjs";

const MODULE_DIR = path.dirname(fileURLToPath(import.meta.url));
export const DEFAULT_POLL_MS = 1_000;
const REALERT_EVERY_CYCLES = 20;
export const TRACK2_COREWRITER_ATOMIC_STATUS = "BLOCKED_ASYNC_SETTLEMENT";
export const PGA_ADVISORY_SCHEMA = "apex.pga_gas_optimizer.fee_advisory.v1";
export const DEFAULT_PGA_ADVISORY_PATH = path.resolve(MODULE_DIR, "..", "state", "paper", "pga_gas_optimizer", "fee_advisory.json");

function sortJsonKeys(x) {
  if (Array.isArray(x)) return x.map(sortJsonKeys);
  if (x && typeof x === "object") {
    return Object.fromEntries(Object.keys(x).sort().map((k) => [k, sortJsonKeys(x[k])]));
  }
  return x;
}

function parseNonNegBigInt(val) {
  if (typeof val === "bigint" && val >= 0n) return val;
  if (typeof val === "string" && /^(0|[1-9][0-9]{0,77})$/.test(val)) return BigInt(val);
  if (typeof val === "number" && Number.isSafeInteger(val) && val >= 0) return BigInt(val);
  return null;
}

function verifyPgaAdvisorySeal(adv) {
  if (!adv || typeof adv !== "object" || typeof adv.sha256 !== "string") return false;
  const { sha256, ...body } = adv;
  if (!/^[0-9a-fA-F]{64}$/.test(sha256)) return false;
  const want = crypto.createHash("sha256").update(JSON.stringify(sortJsonKeys(body))).digest();
  const got = Buffer.from(sha256, "hex");
  return got.length === want.length && crypto.timingSafeEqual(got, want);
}

/**
 * Optional, fail-closed reader for `pga_gas_optimizer/fee_advisory.json` (HyperEVM chainId=999).
 * Verifies schema, disarmed flags, canonical SHA-256 seal, HALT state, mode, and TTL before
 * returning exact `BigInt` wei fee bounds. Never throws on missing/stale/corrupt files.
 */
export function readPgaFeeAdvisory({
  filePath = DEFAULT_PGA_ADVISORY_PATH,
  chainId = Number(HYPEREVM_CHAIN_ID),
  nowMs = Date.now(),
  requireLive = true,
  verifySeal = true,
  fsImpl = fs,
} = {}) {
  const fail = (reason, extra = {}) => ({ ok: false, reason, chainId: chainId ?? null, ...extra });
  if (!filePath || typeof filePath !== "string") return fail("ADVISORY_PATH_MISSING");
  let text;
  try {
    text = fsImpl.readFileSync(filePath, "utf8");
  } catch (err) {
    return fail(err && err.code === "ENOENT" ? "ADVISORY_NOT_FOUND" : "ADVISORY_UNREADABLE");
  }
  let adv;
  try {
    adv = JSON.parse(text);
  } catch {
    return fail("ADVISORY_INVALID_JSON");
  }
  if (!adv || typeof adv !== "object" || Array.isArray(adv)) return fail("ADVISORY_MALFORMED");
  if (adv.schema !== PGA_ADVISORY_SCHEMA) return fail("ADVISORY_SCHEMA_MISMATCH");
  if (adv.armed !== false || adv.liveOrderCapable !== false) return fail("ADVISORY_DISARMED_INVARIANT_VIOLATED");
  if (verifySeal && !verifyPgaAdvisorySeal(adv)) return fail("ADVISORY_SHA256_MISMATCH");
  if (adv.halted === true) return fail("ADVISORY_HALTED", { haltFile: adv.haltFile ?? null });
  if (requireLive && adv.mode !== "live") return fail("ADVISORY_NOT_LIVE", { mode: adv.mode ?? null });
  if (typeof adv.validUntilMs !== "number" || !Number.isFinite(adv.validUntilMs) || nowMs > adv.validUntilMs) {
    return fail("ADVISORY_EXPIRED", { validUntilMs: adv.validUntilMs ?? null });
  }
  const key = String(chainId);
  const fast = adv.fleetFastRead?.chains?.[key] ?? null;
  const full = adv.chains?.[key] ?? null;
  if (!fast && !full) return fail("ADVISORY_CHAIN_MISSING");
  if (fast && fast.status !== "OK") return fail("ADVISORY_CHAIN_NO_ADVICE", { error: fast.error ?? null });
  if (!fast && full && full.status !== "OK") return fail("ADVISORY_CHAIN_NO_ADVICE", { error: full.error ?? null });

  const gasWar = Boolean(fast?.gasWar ?? full?.gasWarAnyTier ?? false);
  const bidTier = !fast && Array.isArray(full?.tiers) ? full.tiers.find((t) => t.decision === "BID") ?? null : null;
  const maxPriorityFeePerGasWei = parseNonNegBigInt(fast?.recommendedPriorityFeeWei ?? bidTier?.maxPriorityFeePerGasWei);
  const maxFeePerGasWei = parseNonNegBigInt(fast?.recommendedMaxFeePerGasWei ?? bidTier?.maxFeePerGasWei);
  const nextBaseFeeWei = parseNonNegBigInt(fast?.nextBaseFeeWei ?? full?.head?.nextBaseFeeWei);
  const blockNumber = parseNonNegBigInt(fast?.blockNumber ?? full?.head?.blockNumber);
  const decision = fast?.decision ?? (gasWar ? "BACKOFF_GAS_WAR" : maxPriorityFeePerGasWei !== null ? "BID" : "NO_BID_TIER");

  return {
    ok: true,
    reason: null,
    chainId: Number(chainId),
    schema: adv.schema,
    generatedAtMs: adv.generatedAtMs ?? null,
    validUntilMs: adv.validUntilMs,
    blockNumber,
    nextBaseFeeWei,
    maxPriorityFeePerGasWei,
    maxFeePerGasWei,
    gasWar,
    decision,
  };
}

export const HELP = `APEX Wave 20-B HyperCore <-> HyperEVM Precompile Read & Cross-Pool Lag Arb Radar (DRY RUN ONLY)

Usage:
  node hypercore_arb_runner.mjs [--once] [--poll-ms <ms>] [--sample] [--state-dir <path>]

Options:
  --once             Run a single scan cycle and exit (0=ok, 1=error, 2=refused, 3=halted/tripped)
  --poll-ms <ms>     Polling interval in continuous dry-run loop (default: ${DEFAULT_POLL_MS})
  --sample           Offline chain-999 Multicall3 sample mode (0 network I/O, writes keeper_status.sample.json)
  --state-dir <dir>  Override state directory (default: state/paper/hypercore_evm_arb)
  -h, --help         Show this help text

Safety invariants:
  - HYPERCORE_ARB_LIVE_ARMED=0 strictly enforced (any other value exits 2 before network I/O)
  - BROADCAST_CAPABLE=${BROADCAST_CAPABLE} (read-only 5-method RPC allowlist; chainId === 999)
  - Kill switch: create HALT inside the state directory to halt fail-closed`;

export function parseArgs(argv = []) {
  let once = false;
  let pollMs = DEFAULT_POLL_MS;
  let offlineSample = false;
  let stateDir = null;
  let help = false;

  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a === "--once") once = true;
    else if (a === "--sample") {
      offlineSample = true;
      once = true;
    } else if (a === "--help" || a === "-h") help = true;
    else if (a === "--poll-ms") {
      const next = argv[++i];
      if (next === undefined || !/^\d+$/.test(next)) {
        throw new SafetyError("BAD_ARGS", "--poll-ms requires a positive integer");
      }
      pollMs = reqInt("pollMs", Number(next), { min: 200, max: 3_600_000 });
    } else if (a === "--state-dir") {
      const next = argv[++i];
      if (!next) throw new SafetyError("BAD_ARGS", "--state-dir requires a path");
      stateDir = path.resolve(next);
    } else {
      throw new SafetyError("BAD_ARGS", `unknown argument: ${a}`);
    }
  }
  return { once, pollMs, offlineSample, stateDir, help };
}

function parseIntEnv(name, val, def, { min = 0, max = Number.MAX_SAFE_INTEGER } = {}) {
  if (val === undefined || val === null || val === "") return def;
  const s = String(val).trim();
  if (!/^\d+$/.test(s)) throw new SafetyError("BAD_CONFIG", `${name} must be a non-negative integer`);
  return reqInt(name, Number(s), { min, max });
}

function parseBigEnv(name, val, def, { min = 0n, max = 10_000n } = {}) {
  if (val === undefined || val === null || val === "") return def;
  const s = String(val).trim();
  if (!/^\d+$/.test(s)) throw new SafetyError("BAD_CONFIG", `${name} must be a non-negative integer`);
  const b = BigInt(s);
  if (b < min || b > max) throw new SafetyError("BAD_CONFIG", `${name} out of range [${min}, ${max}]`);
  return b;
}

function loadOptionalPoolsConfig(filePath) {
  if (!filePath) return null;
  const resolved = path.resolve(filePath);
  const raw = readJsonFile(resolved);
  if (!Array.isArray(raw) || raw.length === 0) {
    throw new SafetyError("BAD_CONFIG", "HYPERCORE_ARB_POOLS_FILE must be a non-empty JSON array");
  }
  return raw.map((p, idx) => ({
    ...p,
    poolId: String(p.poolId || `pool_${idx}`),
    address: reqAddress(`pools[${idx}].address`, p.address),
    feeBp: BigInt(p.feeBp ?? 5),
    flashNotionalUsdMicro: p.flashNotionalUsdMicro != null ? BigInt(p.flashNotionalUsdMicro) : DEFAULT_SCAN_CONFIG.defaultFlashNotionalUsdMicro,
    probeAmount: p.probeAmount != null ? BigInt(p.probeAmount) : undefined,
  }));
}

export function buildConfig(env = process.env, args = {}) {
  const stateDir = args.stateDir
    ? path.resolve(args.stateDir)
    : env.HYPERCORE_ARB_STATE_DIR
      ? path.resolve(env.HYPERCORE_ARB_STATE_DIR)
      : DEFAULT_STATE_DIR;

  const rpcUrls = splitList(env.HYPERCORE_ARB_RPC_URLS);
  const wsUrls = splitList(env.HYPERCORE_ARB_WS_URLS).map((u) => validateHyperEvmWsUrl(u).url);
  const pgaAdvisoryPath = env.HYPERCORE_ARB_PGA_ADVISORY_FILE
    ? path.resolve(env.HYPERCORE_ARB_PGA_ADVISORY_FILE)
    : null;
  const precompileAddresses = {
    markPx: env.HYPERCORE_ARB_PRECOMPILE_MARK_PX
      ? reqAddress("HYPERCORE_ARB_PRECOMPILE_MARK_PX", env.HYPERCORE_ARB_PRECOMPILE_MARK_PX)
      : PRECOMPILE_ADDRESSES.markPx,
    oraclePx: env.HYPERCORE_ARB_PRECOMPILE_ORACLE_PX
      ? reqAddress("HYPERCORE_ARB_PRECOMPILE_ORACLE_PX", env.HYPERCORE_ARB_PRECOMPILE_ORACLE_PX)
      : PRECOMPILE_ADDRESSES.oraclePx,
    spotPx: env.HYPERCORE_ARB_PRECOMPILE_SPOT_PX
      ? reqAddress("HYPERCORE_ARB_PRECOMPILE_SPOT_PX", env.HYPERCORE_ARB_PRECOMPILE_SPOT_PX)
      : PRECOMPILE_ADDRESSES.spotPx,
    l1BlockNumber: env.HYPERCORE_ARB_PRECOMPILE_L1_BLOCK_NUMBER
      ? reqAddress("HYPERCORE_ARB_PRECOMPILE_L1_BLOCK_NUMBER", env.HYPERCORE_ARB_PRECOMPILE_L1_BLOCK_NUMBER)
      : PRECOMPILE_ADDRESSES.l1BlockNumber,
    bbo: env.HYPERCORE_ARB_PRECOMPILE_BBO
      ? reqAddress("HYPERCORE_ARB_PRECOMPILE_BBO", env.HYPERCORE_ARB_PRECOMPILE_BBO)
      : PRECOMPILE_ADDRESSES.bbo,
  };
  // Public operator address only (never a key): enables the read-only Multicall3 getEthBalance probe.
  const operatorAddress = env.HYPERCORE_ARB_OPERATOR_ADDRESS
    ? reqAddress("HYPERCORE_ARB_OPERATOR_ADDRESS", env.HYPERCORE_ARB_OPERATOR_ADDRESS).toLowerCase()
    : null;

  const scanCfg = {
    ...DEFAULT_SCAN_CONFIG,
    defaultFlashNotionalUsdMicro: env.HYPERCORE_ARB_FLASH_NOTIONAL_USD
      ? parseDecimalToScaled("HYPERCORE_ARB_FLASH_NOTIONAL_USD", env.HYPERCORE_ARB_FLASH_NOTIONAL_USD, 6)
      : DEFAULT_SCAN_CONFIG.defaultFlashNotionalUsdMicro,
    minNetEdgeBp: parseBigEnv("HYPERCORE_ARB_MIN_NET_EDGE_BP", env.HYPERCORE_ARB_MIN_NET_EDGE_BP, DEFAULT_SCAN_CONFIG.minNetEdgeBp, {
      min: 0n,
      max: 5_000n,
    }),
    minNetProfitUsdMicro: env.HYPERCORE_ARB_MIN_NET_PROFIT_USD
      ? parseDecimalToScaled("HYPERCORE_ARB_MIN_NET_PROFIT_USD", env.HYPERCORE_ARB_MIN_NET_PROFIT_USD, 6)
      : DEFAULT_SCAN_CONFIG.minNetProfitUsdMicro,
    maxLeaderDivergenceBp: parseBigEnv(
      "HYPERCORE_ARB_MAX_LEADER_DIV_BP",
      env.HYPERCORE_ARB_MAX_LEADER_DIV_BP,
      DEFAULT_SCAN_CONFIG.maxLeaderDivergenceBp,
      { min: 0n, max: 1_000n },
    ),
    maxTelemetryAgeMs: parseIntEnv(
      "HYPERCORE_ARB_MAX_TELEMETRY_AGE_MS",
      env.HYPERCORE_ARB_MAX_TELEMETRY_AGE_MS,
      DEFAULT_SCAN_CONFIG.maxTelemetryAgeMs,
      { min: 1_000, max: 600_000 },
    ),
    basisAlertThresholdBp: parseBigEnv(
      "HYPERCORE_ARB_BASIS_ALERT_BP",
      env.HYPERCORE_ARB_BASIS_ALERT_BP,
      DEFAULT_SCAN_CONFIG.basisAlertThresholdBp,
      { min: 1n, max: 5_000n },
    ),
    markOracleAlertBp: parseBigEnv(
      "HYPERCORE_ARB_MARK_ORACLE_ALERT_BP",
      env.HYPERCORE_ARB_MARK_ORACLE_ALERT_BP,
      DEFAULT_SCAN_CONFIG.markOracleAlertBp,
      { min: 1n, max: 5_000n },
    ),
    oiSqueezeAlertBp: parseBigEnv(
      "HYPERCORE_ARB_OI_SQUEEZE_BP",
      env.HYPERCORE_ARB_OI_SQUEEZE_BP,
      DEFAULT_SCAN_CONFIG.oiSqueezeAlertBp,
      { min: 1n, max: 5_000n },
    ),
  };

  const breaker = {
    maxRevertGasUsdMicro: env.HYPERCORE_ARB_MAX_REVERT_GAS_USD
      ? parseDecimalToScaled("HYPERCORE_ARB_MAX_REVERT_GAS_USD", env.HYPERCORE_ARB_MAX_REVERT_GAS_USD, 6)
      : 25n * USD_MICRO,
    revertWindowMs: parseIntEnv("HYPERCORE_ARB_REVERT_WINDOW_S", env.HYPERCORE_ARB_REVERT_WINDOW_S, 3600, { min: 60, max: 604_800 }) * 1000,
    maxConsecutiveReverts: parseIntEnv("HYPERCORE_ARB_MAX_CONSECUTIVE_REVERTS", env.HYPERCORE_ARB_MAX_CONSECUTIVE_REVERTS, 3, {
      min: 1,
      max: 100,
    }),
  };

  const customPools = loadOptionalPoolsConfig(env.HYPERCORE_ARB_POOLS_FILE);
  return {
    stateDir,
    rpcUrls,
    wsUrls,
    pgaAdvisoryPath,
    multicallAddress: env.HYPERCORE_ARB_MULTICALL3_ADDRESS
      ? reqAddress("HYPERCORE_ARB_MULTICALL3_ADDRESS", env.HYPERCORE_ARB_MULTICALL3_ADDRESS)
      : MULTICALL3_ADDRESS,
    precompileAddresses,
    operatorAddress,
    assets: DEFAULT_CORE_ASSETS,
    pools: customPools ?? DEFAULT_HYPEREVM_POOLS,
    scanCfg,
    breaker,
  };
}

// ---------------------------------------------------------------------------------------------------------------
// Offline Chain-999 Sample Multicall3 RPC (Zero Network I/O, Full Real Precompile + DEX ABI Round-Trip)
// ---------------------------------------------------------------------------------------------------------------
const SAMPLE_CORE_FIXTURES = Object.freeze({
  // Perp idx -> { szDecimals, markWad, oracleWad }
  perps: {
    159: { szDecimals: 2, markWad: 25_6785n * 10n ** 14n, oracleWad: 25_5000n * 10n ** 14n }, // HYPE +70 bp OI_SQUEEZE!
    0: { szDecimals: 5, markWad: 95_2100n * 10n ** 17n, oracleWad: 95_2000n * 10n ** 17n },   // BTC +1 bp NORMAL
    1: { szDecimals: 4, markWad: 3_19300n * 10n ** 16n, oracleWad: 3_20000n * 10n ** 16n },   // ETH -21 bp MODERATE_STRESS
  },
  // Spot idx -> { baseSzDecimals, spotWad }
  spots: {
    107: { baseSzDecimals: 2, spotWad: 25_5000n * 10n ** 14n },    // HYPE/USDC
    142: { baseSzDecimals: 5, spotWad: 95_2000n * 10n ** 17n },    // UBTC/USDC
    151: { baseSzDecimals: 4, spotWad: 3_20000n * 10n ** 16n },    // UETH/USDC
    0: { baseSzDecimals: 0, spotWad: 1852n * 10n ** 14n },         // PURR/USDC ($0.1852)
  },
  // BBO assetIdx -> { marketKind, szDecimals, bidWad, askWad }
  bbos: {
    10_107: { marketKind: "spot", szDecimals: 2, bidWad: 25_4900n * 10n ** 14n, askWad: 25_5100n * 10n ** 14n },
    10_142: { marketKind: "spot", szDecimals: 5, bidWad: 95_1800n * 10n ** 17n, askWad: 95_2200n * 10n ** 17n },
    10_151: { marketKind: "spot", szDecimals: 4, bidWad: 3_19900n * 10n ** 16n, askWad: 3_20100n * 10n ** 16n },
    10_000: { marketKind: "spot", szDecimals: 0, bidWad: 1850n * 10n ** 14n, askWad: 1854n * 10n ** 14n },
  },
});

const SAMPLE_POOL_PRICES_WAD = Object.freeze({
  prjx_WHYPE_USDC_5bp: 25_5020n * 10n ** 14n,       // repriced to Core mid ($25.502) -> LEADER
  hyperswap_WHYPE_USDC_30bp: 25_3000n * 10n ** 14n, // lags Core ($25.300) -> LAGGARD (~79 bp vs PRJX, 30 bp tier)
  kittenswap_WHYPE_USDC_alg: 25_4950n * 10n ** 14n, // near Core ($25.495), dynamic 15 bp
  woofi_WHYPE_USDC_pmm: 25_5050n * 10n ** 14n,      // repriced to Core ($25.505) -> LEADER
  nest_UBTC_USDC_alg: 94_9500n * 10n ** 17n,        // lags Core ($94,950) -> LAGGARD (Nest dynamic 16 bp)
  woofi_UBTC_USDC_pmm: 95_2050n * 10n ** 17n,       // repriced to Core ($95,205) -> LEADER (~26 bp vs Nest!)
  hyperswap_WHYPE_UETH_v3: 7_968_750_000_000_000n,  // 0.00796875 UETH/WHYPE = Core cross mid ($25.50 / $3,200)
  prjx_WHYPE_UETH_v3: 7_869_140_625_000_000n,       // 0.0078691 lags Core cross (-125 bp) -> LAGGARD
  prjx_HYPE_USDT0_5bp: 25_5000n * 10n ** 14n,       // at Core
  hyperswap_HYPE_USDT0_5bp: 25_5050n * 10n ** 14n,  // ~1 bp spread -> MONITOR
  prjx_kHYPE_WHYPE_1bp: 1_0289n * 10n ** 14n,       // at NAV (1.0289) -> LEADER
  nest_kHYPE_WHYPE_alg: 1_0265n * 10n ** 14n,       // lags NAV (1.0265) -> LAGGARD (~23 bp vs PRJX!)
  prjx_WHYPE_UBTC_v3: 267_857_142_857_142n,         // 0.00026786 UBTC/WHYPE = Core cross mid ($25.50 / $95,200)
  hyperswap_WHYPE_UBTC_v3: 263_000_000_000_000n,    // 0.000263 (-181 bp to Core cross bid -> Track 2 EXTREME basis!)
});

/** Multicall3 `getEthBalance(address)` (read-only eth_call; keeps the 5-method RPC allowlist intact). */
export const FN_MULTICALL3_GET_ETH_BALANCE = abiFn("getEthBalance(address)", ["address"], ["uint256"]);

/** Mask a public operator address for status files (`0x1234...abcd`). */
export function maskAddress(addr) {
  if (typeof addr !== "string" || !/^0x[0-9a-fA-F]{40}$/.test(addr)) return null;
  return `${addr.slice(0, 6)}...${addr.slice(-4)}`.toLowerCase();
}

/**
 * Read-only native HYPE balance probe for the (public) operator address via Multicall3 `getEthBalance`.
 * Returns `{ ok, operatorBalanceWei, nativeBalanceBase }` or `{ ok: false, reason }`; never throws.
 */
export async function probeOperatorBalance(rpc, { operatorAddress, multicallAddress = MULTICALL3_ADDRESS, blockTag = "latest" } = {}) {
  if (!operatorAddress) return { ok: false, reason: "OPERATOR_ADDRESS_NOT_CONFIGURED", operatorBalanceWei: null, nativeBalanceBase: null };
  try {
    const out = await ethCall(rpc, multicallAddress, FN_MULTICALL3_GET_ETH_BALANCE.data([operatorAddress]), blockTag);
    if (out.length !== 2 + 64) return { ok: false, reason: "BALANCE_DECODE_FAILED", operatorBalanceWei: null, nativeBalanceBase: null };
    const wei = abiWord(out, 0);
    if (typeof wei !== "bigint" || wei < 0n) return { ok: false, reason: "BALANCE_DECODE_FAILED", operatorBalanceWei: null, nativeBalanceBase: null };
    return { ok: true, reason: null, operatorBalanceWei: wei, nativeBalanceBase: wei };
  } catch (err) {
    return { ok: false, reason: `BALANCE_PROBE_FAILED:${errText(err).slice(0, 80)}`, operatorBalanceWei: null, nativeBalanceBase: null };
  }
}

/**
 * Resolve the live HYPE USD price (1e6 micro) from the decoded HyperCore snapshot (keyed by assetId), preferring the
 * WHYPE/USDC BBO mid, then spot / oracle / mark, then the scanner-resolved price. Returns `hypeUsdMicro: null`
 * (fail closed) when nothing live is available; never a static fallback.
 */
export function resolveLiveHypeUsdMicro(snapshot, scan = null) {
  const core = snapshot?.coreAssets ?? {};
  for (const assetId of ["WHYPE/USDC", "HYPE/USDT0"]) {
    const a = core[assetId];
    if (!a) continue;
    for (const [field, source] of [
      ["bboMidWad", "CORE_BBO_MID"],
      ["spotPxWad", "CORE_SPOT_PX"],
      ["oraclePxWad", "CORE_ORACLE_PX"],
      ["markPxWad", "CORE_MARK_PX"],
    ]) {
      const v = a[field];
      if (typeof v === "bigint" && v > 0n) {
        const micro = (v * USD_MICRO) / WAD;
        if (micro > 0n) return { hypeUsdMicro: micro, source: `${assetId}:${source}` };
      }
    }
  }
  if (typeof scan?.hypeUsdMicro === "bigint" && scan.hypeUsdMicro > 0n) {
    return { hypeUsdMicro: scan.hypeUsdMicro, source: "SCANNER_RESOLVED" };
  }
  return { hypeUsdMicro: null, source: "UNAVAILABLE" };
}

/** Sample HyperCore L1 block answered by the `0x...0809` l1BlockNumber precompile. */
const SAMPLE_L1_BLOCK_NUMBER = 812_345_678n;

function encodeSamplePoolReturn(pool, priceWad) {
  if (pool.poolKind === "v3") {
    const sqrtP = wadPriceToSqrtPriceX96(priceWad, pool);
    return abiEncode(["uint160", "int24", "uint16", "uint16", "uint16", "uint8", "bool"], [sqrtP, 0n, 0n, 1n, 1n, 0n, true]);
  }
  if (pool.poolKind === "algebra") {
    const sqrtP = wadPriceToSqrtPriceX96(priceWad, pool);
    const dynamicFeePpm = pool.feeBp * 100n;
    return abiEncode(["uint160", "int24", "uint16", "uint8", "uint16", "bool"], [sqrtP, 0n, dynamicFeePpm, 0n, 0n, true]);
  }
  if (pool.poolKind === "v2") {
    // Choose clean integer reserves with baseReserve = 1000 * 10^baseDecimals (fits uint112)
    const baseReserve = 1_000n * 10n ** BigInt(pool.baseDecimals);
    const quoteReserve = (baseReserve * priceWad * 10n ** BigInt(pool.quoteDecimals)) / (WAD * 10n ** BigInt(pool.baseDecimals));
    const [r0, r1] = pool.baseIsToken0 ? [baseReserve, quoteReserve] : [quoteReserve, baseReserve];
    return abiEncode(["uint112", "uint112", "uint32"], [r0, r1, 1_764_220_000n]);
  }
  if (pool.poolKind === "woofi") {
    const probe = pool.probeAmount ?? 10n ** BigInt(pool.baseDecimals);
    const toAmount = (probe * priceWad * 10n ** BigInt(pool.quoteDecimals)) / (WAD * 10n ** BigInt(pool.baseDecimals));
    return abiEncode(["uint256"], [toAmount]);
  }
  return "0x";
}

/**
 * Create a strictly read-only, zero-network-I/O HyperEVM chain-999 sample RPC answering Multicall3 `aggregate3`
 * with exact ABI-encoded HyperCore precompile responses and HyperEVM DEX pool payloads.
 */
export function createSampleRpc({
  nowMs = Date.now(),
  blockNumber = 52_400_123n,
  gasPriceWei = 100_000_000n, // 0.1 gwei
  pools = DEFAULT_HYPEREVM_POOLS,
  precompileAddresses = PRECOMPILE_ADDRESSES,
  sampleOperatorBalanceWei = 5n * 10n ** 18n, // 5 HYPE
} = {}) {
  const poolByKey = new Map();
  for (const p of pools) {
    const key =
      p.poolKind === "woofi"
        ? `${p.address.toLowerCase()}:${p.baseToken.toLowerCase()}:${p.quoteToken.toLowerCase()}`
        : p.address.toLowerCase();
    poolByKey.set(key, p);
  }
  const markAddr = precompileAddresses.markPx.toLowerCase();
  const oracleAddr = precompileAddresses.oraclePx.toLowerCase();
  const spotAddr = precompileAddresses.spotPx.toLowerCase();
  const bboAddr = precompileAddresses.bbo.toLowerCase();
  const l1BlockAddr = (precompileAddresses.l1BlockNumber ?? PRECOMPILE_ADDRESSES.l1BlockNumber).toLowerCase();
  const multicallAddr = MULTICALL3_ADDRESS.toLowerCase();

  function dispatchSubcall(target, callData) {
    const t = target.toLowerCase();
    if (t === l1BlockAddr) {
      return [true, abiEncode(["uint64"], [SAMPLE_L1_BLOCK_NUMBER])];
    }
    if (t === multicallAddr && callData.startsWith(FN_MULTICALL3_GET_ETH_BALANCE.selector)) {
      return [true, abiEncode(["uint256"], [sampleOperatorBalanceWei])];
    }
    if (t === markAddr) {
      const idx = Number(BigInt(callData));
      const f = SAMPLE_CORE_FIXTURES.perps[idx];
      if (!f) return [false, "0x"];
      return [true, abiEncode(["uint64"], [wadToPerpRawPx(f.markWad, f.szDecimals)])];
    }
    if (t === oracleAddr) {
      const idx = Number(BigInt(callData));
      const f = SAMPLE_CORE_FIXTURES.perps[idx];
      if (!f) return [false, "0x"];
      return [true, abiEncode(["uint64"], [wadToPerpRawPx(f.oracleWad, f.szDecimals)])];
    }
    if (t === spotAddr) {
      const idx = Number(BigInt(callData));
      const f = SAMPLE_CORE_FIXTURES.spots[idx];
      if (!f) return [false, "0x"];
      return [true, abiEncode(["uint64"], [wadToSpotRawPx(f.spotWad, f.baseSzDecimals)])];
    }
    if (t === bboAddr) {
      const idx = Number(BigInt(callData));
      const f = SAMPLE_CORE_FIXTURES.bbos[idx];
      if (!f) return [false, "0x"];
      const bidRaw = f.marketKind === "spot" ? wadToSpotRawPx(f.bidWad, f.szDecimals) : wadToPerpRawPx(f.bidWad, f.szDecimals);
      const askRaw = f.marketKind === "spot" ? wadToSpotRawPx(f.askWad, f.szDecimals) : wadToPerpRawPx(f.askWad, f.szDecimals);
      return [true, abiEncode(["uint64", "uint64"], [bidRaw, askRaw])];
    }

    // HyperEVM DEX pool calls
    if (callData.startsWith(FN_WOOFI_QUERY_SWAP.selector)) {
      const fromTok = `0x${callData.slice(10 + 24, 10 + 64)}`.toLowerCase();
      const toTok = `0x${callData.slice(10 + 64 + 24, 10 + 128)}`.toLowerCase();
      const pool = poolByKey.get(`${t}:${fromTok}:${toTok}`);
      if (!pool) return [false, "0x"];
      const px = SAMPLE_POOL_PRICES_WAD[pool.poolId];
      return px ? [true, encodeSamplePoolReturn(pool, px)] : [false, "0x"];
    }
    if (callData.startsWith(FN_SLOT0.selector) || callData.startsWith(FN_GLOBAL_STATE.selector) || callData.startsWith(FN_GET_RESERVES.selector)) {
      const pool = poolByKey.get(t);
      if (!pool) return [false, "0x"];
      const px = SAMPLE_POOL_PRICES_WAD[pool.poolId];
      return px ? [true, encodeSamplePoolReturn(pool, px)] : [false, "0x"];
    }
    return [false, "0x"];
  }

  async function call(method, params = []) {
    assertReadOnlyMethod(method);
    if (method === "eth_chainId") return toQuantity(HYPEREVM_CHAIN_ID);
    if (method === "eth_blockNumber") return toQuantity(blockNumber);
    if (method === "eth_gasPrice") return toQuantity(gasPriceWei);
    if (method === "eth_getBlockByNumber") {
      return {
        number: toQuantity(blockNumber),
        timestamp: toQuantity(BigInt(Math.floor(nowMs / 1000))),
        baseFeePerGas: toQuantity(gasPriceWei),
      };
    }
    if (method === "eth_call") {
      const tx = params[0] ?? {};
      if (tx.to?.toLowerCase() === MULTICALL3_ADDRESS.toLowerCase() && tx.data?.startsWith(FN_AGGREGATE3.selector)) {
        const [subcalls] = abiDecodeAggregate3Input(tx.data);
        const rows = subcalls.map(([target, _allowFailure, data]) => dispatchSubcall(target, data));
        return abiEncode([{ array: { tuple: ["bool", "bytes"] } }], [rows]);
      }
      const [ok, out] = dispatchSubcall(tx.to ?? "", tx.data ?? "0x");
      if (!ok) throw new SafetyError("SAMPLE_CALL_REVERTED", "sample eth_call reverted");
      return out;
    }
    throw new SafetyError("RPC_METHOD_FORBIDDEN", `unsupported method ${method}`);
  }

  return { call, endpoints: ["offline://sample-hyperevm-999"], activeEndpoint: "offline://sample-hyperevm-999", failures: [0] };
}

function abiDecodeAggregate3Input(calldataHex) {
  // Strip 4-byte selector and decode `(address,bool,bytes)[]`
  const body = `0x${calldataHex.slice(10)}`;
  // Lightweight direct decode matching our own FN_AGGREGATE3 encoder layout
  const hex = body.slice(2).toLowerCase();
  const word = (offBytes) => BigInt(`0x${hex.slice(offBytes * 2, offBytes * 2 + 64)}`);
  const arrOff = Number(word(0));
  const len = Number(word(arrOff));
  const elemBase = arrOff + 32;
  const rows = [];
  for (let i = 0; i < len; i++) {
    const tOff = elemBase + Number(word(elemBase + i * 32));
    const addr = `0x${word(tOff).toString(16).padStart(40, "0")}`;
    const allow = word(tOff + 32) === 1n;
    const dataOff = tOff + Number(word(tOff + 64));
    const dataLen = Number(word(dataOff));
    const dataStart = (dataOff + 32) * 2;
    const dataHex = `0x${hex.slice(dataStart, dataStart + dataLen * 2)}`;
    rows.push([addr, allow, dataHex]);
  }
  return [rows];
}

/**
 * Wave 42-C — Cross-domain HyperEVM <-> HyperCore dislocation evaluator wired directly to
 * `corewriter_async_buffer.mjs`. Enforces:
 *   - Asynchronous non-atomic `CoreWriter` settlement (`COREWRITER_SETTLEMENT_MODE = "ASYNCHRONOUS"`,
 *     strictly refusing instant-atomic `FL05` assumptions!)
 *   - Settlement-lag adverse-move volatility reserve (`computeAdverseMoveBuffer`) + Core perp taker fee
 *   - HyperEVM `2,700,000` small-block gas cap & `1.00 HYPE` reserve floor
 *   - Atomic EVM-only flash-loan repayment & `HYPERCORE_ARB_LIVE_ARMED=0` disarmed guard
 */
export function evaluateDislocationWithCoreWriterBuffer(params = {}) {
  const {
    basisAlert = null,
    dislocation = null,
    env = process.env,
    ...rest
  } = params ?? {};
  assertDisarmed(env);

  const source = basisAlert ?? dislocation ?? null;
  let derived = {};
  if (source && typeof source === "object") {
    const pairStr = String(source.pair || source.asset || "HYPE/USDC");
    const assetFromPair = pairStr.split("/")[0].replace(/^W(?=HYPE$)/i, "") || "HYPE";
    const sideStr = String(source.side || source.direction || "DISCOUNT").toUpperCase();
    const direction = sideStr.includes("PREMIUM") ? "PREMIUM" : "DISCOUNT";
    const principal =
      rest.flashPrincipalUsdMicro ??
      source.flashPrincipalUsdMicro ??
      DEFAULT_SCAN_CONFIG.defaultFlashNotionalUsdMicro;
    const residual =
      rest.residualNotionalUsdMicro ??
      source.residualNotionalUsdMicro ??
      (principal > 0n ? principal / 5n : 10_000n * USD_MICRO);
    const basisBp =
      typeof source.actionableBasisBp === "bigint" && source.actionableBasisBp > 0n
        ? source.actionableBasisBp
        : 0n;
    const derivedGrossEdge =
      rest.grossEdgeUsdMicro ??
      source.grossEdgeUsdMicro ??
      (basisBp > 0n ? (residual * basisBp) / BPS : 0n);

    derived = {
      asset: assetFromPair,
      direction,
      flashPrincipalUsdMicro: principal,
      atomicEvmRepaymentUsdMicro: rest.atomicEvmRepaymentUsdMicro ?? principal,
      residualNotionalUsdMicro: residual,
      grossEdgeUsdMicro: derivedGrossEdge,
      coreTakerFeeBp:
        typeof source.coreTakerFeeBp === "bigint"
          ? source.coreTakerFeeBp
          : DEFAULT_CORE_PERP_TAKER_FEE_BP,
    };
  }

  const evaluation = evaluateCoreWriterAsyncBuffer({
    ...derived,
    ...rest,
    env,
  });

  return {
    ...evaluation,
    runnerWired: true,
    dryRunOnly: true,
    liveArmed: false,
    broadcastCapable: BROADCAST_CAPABLE,
    bufferSchema: COREWRITER_BUFFER_SCHEMA,
    track2AtomicStatus: TRACK2_COREWRITER_ATOMIC_STATUS,
    zeroDirectionalRiskAtomic: false,
    coreWriterBlockReason: "COREWRITER_DELAYED_ASYNC_SETTLEMENT_DIRECTIONAL_RISK",
  };
}

/**
 * Wave 49 S2-A: Runner-wired `fleet_kernels/1` (`mc_hypercore_evm_arb_quote`) two-leg basis pricer
 * with exact ppm fees (4.5 bp = 450 ppm), exact USD e6 net EV, and stale/clock-skew refusal.
 */
export function evaluateHypercoreEvmArbQuote(input, { env = process.env } = {}) {
  assertDisarmed(env);
  const quote = quoteHypercoreEvmArb(input);
  return {
    ...quote,
    runnerWired: true,
    liveArmed: false,
    liveBroadcastCapable: BROADCAST_CAPABLE,
    broadcastsAttempted: 0,
  };
}

/**
 * Wave 68 Track 4: Runner-wired, strictly disarmed read-only basis overdrive hook
 * (L1Read decoder + multi-DEX HyperEVM split-route basis optimizer + dual-block auction scheduler).
 */
export function evaluateHyperCoreBasisOverdrive(params = {}, { env = process.env } = {}) {
  assertDisarmed(env);
  const plan = planHyperCoreBasisOverdrive(params);
  return {
    ...plan,
    runnerWired: true,
    liveArmed: false,
    liveOrderCapable: BASIS_OVERDRIVE_LIVE_ORDER_CAPABLE,
    liveBroadcastCapable: BROADCAST_CAPABLE,
    broadcastsAttempted: 0,
  };
}

export {
  BASIS_DIRECTIONS,
  BASIS_OVERDRIVE_LIVE_ORDER_CAPABLE,
  BASIS_OVERDRIVE_SCHEMA,
  BLOCK_LANES,
  COREWRITER_SETTLEMENT_MODE,
  COREWRITER_SINGLE_TX_ATOMIC,
  COREWRITER_REPAYS_FLASH,
  DEFAULT_HYPERCORE_PERP_FEE_PPM,
  DEFAULT_HYPERCORE_SPOT_FEE_PPM,
  FLEET_KERNELS_CONTRACT,
  HYPEREVM_BIG_BLOCK_GAS_LIMIT,
  HYPEREVM_BIG_BLOCK_SAFETY_CEILING,
  HYPEREVM_SMALL_BLOCK_GAS_CAP,
  HYPEREVM_SMALL_BLOCK_GAS_LIMIT,
  HYPEREVM_SMALL_BLOCK_SAFETY_CEILING,
  L1READ_PRECOMPILES,
  MAX_COREWRITER_DELAY_MS,
  DEFAULT_MIN_HYPE_GAS_RESERVE_WEI,
  DEFAULT_SIGMA_1D_BP,
  DEFAULT_BUFFER_Z_SCALE100,
  checkL1BlockLagAndFreshness,
  classifyDualBlockOpportunity,
  compareProfitDensity,
  computeAdverseMoveBuffer,
  computeEip1559PriorityBid,
  createHyperEvmWsNewHeadsTrigger,
  decodeL1ReadBbo,
  decodeL1ReadBundle,
  decodeL1ReadL1BlockNumber,
  decodeL1ReadMarkPx,
  decodeL1ReadOraclePx,
  decodeL1ReadPerpAssetInfo,
  decodeL1ReadSpotInfo,
  decodeL1ReadSpotPx,
  evaluateCoreWriterLatencyGuard,
  fleetKernelsContract,
  loadNativeHypercoreKernel,
  mcHypercoreEvmArbQuoteTwin,
  nativeHypercoreKernelStatus,
  optimizeHyperCoreBasisArb,
  packBigBlockCascade,
  parseWsNewHeadNotification,
  planHyperCoreBasisOverdrive,
  quoteHypercoreEvmArb,
  resetNativeHypercoreKernel,
  scheduleDualBlockAuction,
  splitRouteHyperEvmSwap,
  validateHyperEvmWsUrl,
};

// ---------------------------------------------------------------------------------------------------------------
// Single Scan Cycle & Atomic Persistence
// ---------------------------------------------------------------------------------------------------------------
export async function runCycle({
  cfg,
  now,
  cycle,
  sample,
  breaker,
  rpc,
  lastAlerts,
  say,
  wsHead = null,
  pgaAdvisoryPath = null,
  fsImpl = fs,
  l1State = null,
}) {
  const nowMs = now();
  const statusFile = path.join(cfg.stateDir, sample ? "keeper_status.sample.json" : "keeper_status.json");
  const eventsFile = path.join(cfg.stateDir, "events.jsonl");

  const base = {
    schema: SCHEMA_VERSION,
    ts: nowMs,
    cycle,
    mode: sample ? "OFFLINE_SAMPLE" : "DRY_RUN_READ_ONLY",
    chainId: HYPEREVM_CHAIN_ID,
    liveArmed: false,
    broadcastCapable: BROADCAST_CAPABLE,
    activeEndpoint: rpc?.activeEndpoint ?? null,
    endpoints: rpc?.endpoints ?? [],
    triggerSource: wsHead ? "ws_newHeads" : "http_poll",
  };

  // Fail-closed HALT file & circuit breaker check BEFORE any RPC reads
  const halt = checkHalt(cfg.stateDir);
  const brk = breaker.status();
  if (halt.halted || brk.tripped) {
    const haltReason = halt.halted ? halt.reason : brk.reason;
    const doc = {
      ...base,
      halted: true,
      haltReason,
      breaker: brk,
      scanner: null,
      alerts: 0,
    };
    atomicWriteFileSync(statusFile, safeJson(doc));
    appendEvent(eventsFile, { ts: nowMs, type: "HALTED", cycle, reason: haltReason, breaker: brk });
    say(`HALTED (fail-closed): ${haltReason}`);
    return doc;
  }

  if (!rpc) {
    throw new SafetyError("RPC_NO_ENDPOINTS", "configure HYPERCORE_ARB_RPC_URLS or pass --sample");
  }

  const hasValidWsHead =
    wsHead &&
    typeof wsHead.number === "bigint" &&
    wsHead.number >= 0n &&
    typeof wsHead.timestampS === "bigint" &&
    wsHead.timestampS > 0n;
  const head = hasValidWsHead
    ? {
        number: wsHead.number,
        timestampS: wsHead.timestampS,
        timestampMs: wsHead.timestampMs ?? wsHead.timestampS * 1000n,
        baseFeePerGas: typeof wsHead.baseFeePerGas === "bigint" ? wsHead.baseFeePerGas : null,
      }
    : await getHead(rpc);

  const effectiveAdvisoryPath = pgaAdvisoryPath ?? cfg.pgaAdvisoryPath ?? null;
  let pgaAdvisory = null;
  if (effectiveAdvisoryPath && !sample) {
    pgaAdvisory = readPgaFeeAdvisory({
      filePath: effectiveAdvisoryPath,
      chainId: Number(HYPEREVM_CHAIN_ID),
      nowMs,
      fsImpl,
    });
  }

  const baseGasPriceWei = head.baseFeePerGas && head.baseFeePerGas > 0n ? head.baseFeePerGas : await getGasPriceWei(rpc);
  const advisoryApplied = Boolean(
    pgaAdvisory &&
      pgaAdvisory.ok &&
      !pgaAdvisory.gasWar &&
      pgaAdvisory.maxFeePerGasWei !== null &&
      pgaAdvisory.maxFeePerGasWei > 0n,
  );
  const gasPriceWei = advisoryApplied ? pgaAdvisory.maxFeePerGasWei : baseGasPriceWei;

  const snapshot = await readCoreAndPoolsSnapshot(rpc, {
    assets: cfg.assets,
    pools: cfg.pools,
    precompileAddresses: cfg.precompileAddresses,
    multicallAddress: cfg.multicallAddress,
    blockTag: hasValidWsHead ? toQuantity(head.number) : "latest",
    readL1BlockNumber: true,
    prevL1BlockNumber: typeof l1State?.lastL1BlockNumber === "bigint" ? l1State.lastL1BlockNumber : null,
  });
  if (l1State && snapshot.l1BlockOk && typeof snapshot.l1BlockNumber === "bigint") {
    l1State.lastL1BlockNumber = snapshot.l1BlockNumber;
  }

  const balanceProbe = cfg.operatorAddress
    ? await probeOperatorBalance(rpc, {
        operatorAddress: cfg.operatorAddress,
        multicallAddress: cfg.multicallAddress,
        blockTag: hasValidWsHead ? toQuantity(head.number) : "latest",
      })
    : null;

  const scan = scanDislocations({
    snapshot,
    assetSpecs: cfg.assets,
    blockNumber: head.number,
    blockTimestampMs: head.timestampMs,
    nowMs: BigInt(nowMs),
    gasPriceWei,
    cfg: cfg.scanCfg,
  });

  let alerts = 0;

  // Emit deduplicated Track 1 cross-pool lead-lag arb alerts
  for (const opp of scan.track1.actionable) {
    const prev = lastAlerts.get(opp.opportunityId);
    if (prev !== undefined && cycle - prev < REALERT_EVERY_CYCLES) continue;
    lastAlerts.set(opp.opportunityId, cycle);
    alerts++;
    appendEvent(eventsFile, {
      ts: nowMs,
      type: opp.leadLagConfirmed ? "TRACK1_IMMEDIATE_LEAD_LAG_ARB" : "TRACK1_CROSS_POOL_ARB",
      cycle,
      blockNumber: head.number,
      opportunityId: opp.opportunityId,
      pair: opp.pair,
      priority: opp.priority,
      leadLagConfirmed: opp.leadLagConfirmed,
      lagDirection: opp.lagDirection,
      buyPool: opp.buyPool.poolId,
      sellPool: opp.sellPool.poolId,
      spreadBp: opp.spreadBp,
      netEdgeBp: opp.netEdgeBp,
      netProfitUsd: opp.netProfitUsd,
      dryRunOnly: true,
    });
    say(
      `TRACK1 ${opp.priority} ${opp.opportunityId} spread=${opp.spreadBp}bp net=${opp.netEdgeBp}bp ($${opp.netProfitUsd}) dry-run only`,
    );
  }

  // Wave 42-C: Evaluate every cross-domain Track 2 basis dislocation through the non-atomic CoreWriter async buffer
  // Wave 58 fix: coreAssets are keyed by assetId ("WHYPE/USDC"), so the old `coreAssets.HYPE` lookup never matched
  // and every evaluation silently priced HYPE gas at a static $25. Resolve the live HYPE price instead.
  const hypePrice = resolveLiveHypeUsdMicro(snapshot, scan);
  const hypeUsdMicro = hypePrice.hypeUsdMicro;
  const safeGasPriceWei = gasPriceWei > 0n ? gasPriceWei : 100_000_000n;
  const snapTsMs = Math.min(nowMs, Math.max(1, Number(head.timestampMs)));
  const coreWriterEvaluations = [];

  // Emit Track 2 basis dislocation alerts (STRICTLY BLOCKED_ASYNC_SETTLEMENT — NEVER zero-directional-risk atomic!)
  for (const basis of scan.track2.basisAlerts) {
    if (hypeUsdMicro === null) {
      // Fail closed: no live HYPE price -> no CoreWriter buffer evaluation (never a static fallback price).
      coreWriterEvaluations.push({
        alertId: basis.alertId,
        pair: basis.pair,
        poolId: basis.poolId,
        accepted: false,
        status: "HYPE_PRICE_UNAVAILABLE",
        atomicExecutionStatus: TRACK2_COREWRITER_ATOMIC_STATUS,
        zeroDirectionalRiskAtomic: false,
        reasons: ["HYPE_PRICE_UNAVAILABLE"],
      });
      continue;
    }
    const cwEval = evaluateDislocationWithCoreWriterBuffer({
      basisAlert: basis,
      flashPrincipalUsdMicro: cfg.scanCfg.defaultFlashNotionalUsdMicro,
      gasPriceWei: safeGasPriceWei,
      hypeUsdMicro,
      quoteTsMs: snapTsMs,
      coreMarkTsMs: snapTsMs,
      nowMs,
      maxTelemetryAgeMs: cfg.scanCfg.maxTelemetryAgeMs,
      env: { HYPERCORE_ARB_LIVE_ARMED: "0" },
    });
    coreWriterEvaluations.push({
      alertId: basis.alertId,
      pair: basis.pair,
      poolId: basis.poolId,
      accepted: cwEval.accepted,
      status: cwEval.status,
      atomicExecutionStatus: TRACK2_COREWRITER_ATOMIC_STATUS,
      zeroDirectionalRiskAtomic: false,
      settlementMode: cwEval.corewriterSettlementMode,
      singleTxAtomic: cwEval.corewriterSingleTxAtomic,
      totalDelayMs: cwEval.totalDelayMs,
      adverseMoveBufferBp: cwEval.adverseMoveBufferBp,
      requiredRiskReserveUsd: cwEval.requiredRiskReserveUsd,
      netExpectedProfitUsd: cwEval.netExpectedProfitUsd,
      reasons: cwEval.reasons,
    });
    const prev = lastAlerts.get(basis.alertId);
    if (prev !== undefined && cycle - prev < REALERT_EVERY_CYCLES) continue;
    lastAlerts.set(basis.alertId, cycle);
    alerts++;
    appendEvent(eventsFile, {
      ts: nowMs,
      type: "TRACK2_BASIS_DISLOCATION",
      cycle,
      blockNumber: head.number,
      alertId: basis.alertId,
      pair: basis.pair,
      poolId: basis.poolId,
      side: basis.side,
      severity: basis.severity,
      actionableBasisBp: basis.actionableBasisBp,
      signedBasisBp: basis.signedBasisBp,
      nonAtomicReadOnly: true,
      atomicExecutionStatus: TRACK2_COREWRITER_ATOMIC_STATUS,
      zeroDirectionalRiskAtomic: false,
      coreWriterAsyncBuffer: {
        accepted: cwEval.accepted,
        status: cwEval.status,
        atomicExecutionStatus: TRACK2_COREWRITER_ATOMIC_STATUS,
        zeroDirectionalRiskAtomic: false,
        settlementMode: cwEval.corewriterSettlementMode,
        singleTxAtomic: cwEval.corewriterSingleTxAtomic,
        adverseMoveBufferBp: cwEval.adverseMoveBufferBp,
        netExpectedProfitUsd: cwEval.netExpectedProfitUsd,
      },
    });
    say(
      `TRACK2 BASIS_${basis.severity} ${basis.pair} ${basis.poolId} ${basis.side} basis=${basis.actionableBasisBp}bp cw_buf=${cwEval.adverseMoveBufferBp}bp cw_status=${cwEval.status} atomic=${TRACK2_COREWRITER_ATOMIC_STATUS} (read-only)`,
    );
  }

  // Emit Track 2 funding-stress / OI-squeeze alerts
  for (const fund of scan.track2.fundingAlerts) {
    const prev = lastAlerts.get(fund.alertId);
    if (prev !== undefined && cycle - prev < REALERT_EVERY_CYCLES) continue;
    lastAlerts.set(fund.alertId, cycle);
    alerts++;
    appendEvent(eventsFile, {
      ts: nowMs,
      type: "TRACK2_FUNDING_OI_SQUEEZE",
      cycle,
      blockNumber: head.number,
      alertId: fund.alertId,
      pair: fund.pair,
      regime: fund.regime,
      direction: fund.direction,
      markOraclePremiumBp: fund.markOraclePremiumBp,
      perpSpotBasisBp: fund.perpSpotBasisBp,
      impliedFunding1hBp: fund.impliedFunding1hBp,
      nonAtomicReadOnly: true,
    });
    say(
      `TRACK2 ${fund.regime} ${fund.pair} mark-oracle=${fund.markOraclePremiumBp}bp dir=${fund.direction} (read-only)`,
    );
  }

  breaker.recordSuccess();

  const doc = {
    ...base,
    halted: false,
    haltReason: null,
    breaker: breaker.status(),
    blockNumber: head.number,
    blockTimestampS: head.timestampS,
    gasPriceWei,
    pgaAdvisory: pgaAdvisory
      ? {
          ok: pgaAdvisory.ok,
          applied: advisoryApplied,
          reason: pgaAdvisory.reason ?? null,
          gasWar: pgaAdvisory.gasWar ?? false,
          decision: pgaAdvisory.decision ?? null,
          maxFeePerGasWei: pgaAdvisory.maxFeePerGasWei ?? null,
          maxPriorityFeePerGasWei: pgaAdvisory.maxPriorityFeePerGasWei ?? null,
        }
      : null,
    multicallSubcalls: snapshot.totalSubcalls,
    l1BlockNumber: snapshot.l1BlockNumber ?? null,
    l1BlockOk: snapshot.l1BlockOk ?? null,
    l1BlockError: snapshot.l1BlockError ?? null,
    hypeUsdMicro,
    hypePriceSource: hypePrice.source,
    operatorAddressMasked: cfg.operatorAddress ? maskAddress(cfg.operatorAddress) : null,
    operatorBalanceWei: balanceProbe?.ok ? balanceProbe.operatorBalanceWei : null,
    nativeBalanceBase: balanceProbe?.ok ? balanceProbe.nativeBalanceBase : null,
    nativeBalanceProbe: balanceProbe ? { ok: balanceProbe.ok, reason: balanceProbe.reason } : null,
    scanner: {
      name: scan.scanner,
      status: scan.status,
      error: scan.error,
      gasCostUsd: scan.gasCostUsd,
      summary: scan.summary,
      track1Actionable: scan.track1.actionable,
      track2BasisAlerts: scan.track2.basisAlerts,
      track2FundingAlerts: scan.track2.fundingAlerts,
      coreWriterAsyncBuffer: {
        schema: COREWRITER_BUFFER_SCHEMA,
        atomicExecutionStatus: TRACK2_COREWRITER_ATOMIC_STATUS,
        zeroDirectionalRiskAtomic: false,
        settlementMode: COREWRITER_SETTLEMENT_MODE,
        singleTxAtomic: COREWRITER_SINGLE_TX_ATOMIC,
        repaysFlash: COREWRITER_REPAYS_FLASH,
        smallBlockGasCap: HYPEREVM_SMALL_BLOCK_GAS_CAP,
        minHypeGasReserveWei: DEFAULT_MIN_HYPE_GAS_RESERVE_WEI,
        evaluatedCount: coreWriterEvaluations.length,
        approvedCount: coreWriterEvaluations.filter((e) => e.accepted).length,
        rejectedCount: coreWriterEvaluations.filter((e) => !e.accepted).length,
        evaluations: coreWriterEvaluations,
      },
      rejectedAssets: scan.rejectedAssets,
      rejectedPools: scan.rejectedPools,
    },
    nativeHypercoreKernel: nativeHypercoreKernelStatus(),
    alerts,
  };

  atomicWriteFileSync(statusFile, safeJson(doc));
  say(
    `cycle ${cycle} block=${head.number} status=${scan.status} subcalls=${snapshot.totalSubcalls} track1_actionable=${scan.summary.track1Actionable} immediate_lag=${scan.summary.track1ImmediateLeadLag} basis_alerts=${scan.summary.track2BasisAlerts} funding_alerts=${scan.summary.track2FundingAlerts}`,
  );
  return doc;
}

// ---------------------------------------------------------------------------------------------------------------
// Wave 27 PR 8: HyperCore <-> HyperEVM Block-Versioned Quote Accelerator & Monotonic Latency Separator
// ---------------------------------------------------------------------------------------------------------------

/**
 * Creates a strictly disarmed (`HYPERCORE_ARB_LIVE_ARMED=0`) HyperCore <-> HyperEVM quote
 * accelerator combining:
 *   - Block/content-versioned `ExactHopQuoteCache` (block-only refreshes preserve hits;
 *     content hash changes invalidate immediately)
 *   - Selective pool invalidation via `RouteDependencyIndex`
 *   - Fairness-rotating `RoutePriorityQueue` + `DeterministicFailureCache`
 *   - `process.hrtime.bigint()` monotonic latest-event latency separation (wall-clock provider
 *     timestamps are quarantined as `uncalibratedProviderDelivery`, never mixed into local clocks)
 */
export function createHyperCoreQuoteAccelerator({
  env = process.env,
  maxQuoteEntries = 50_000,
  maxFailureEntries = 50_000,
  maxLatencySamples = 2_048,
  clockNs = readMonotonicNs,
} = {}) {
  assertDisarmed(env);

  const quoteCache = new ExactHopQuoteCache({ maxEntries: maxQuoteEntries });
  const failureCache = new DeterministicFailureCache({ maxEntries: maxFailureEntries });
  const depIndex = new RouteDependencyIndex();
  const priorityQueue = new RoutePriorityQueue();
  const poolSnapshots = new Map(); // poolId -> { poolId, contentHash, dep, blockNumber, lastRefreshedBlock, insertedMonoNs, data }
  const routeDeps = new Map(); // routeId -> Set<poolId>
  const latencyLog = [];
  let currentBlockNumber = null;
  let latestLocalEventNs = null;

  function recordLatency(breakdown) {
    latencyLog.push(breakdown);
    if (latencyLog.length > maxLatencySamples) {
      latencyLog.splice(0, latencyLog.length - maxLatencySamples);
    }
  }

  function resolveSnapshotDeps(dependencies, poolIds, fallbackHopId) {
    if (Array.isArray(dependencies) && dependencies.length > 0) return dependencies;
    const ids = Array.isArray(poolIds) && poolIds.length > 0 ? poolIds : [fallbackHopId];
    const resolved = [];
    for (const id of ids) {
      const snap = poolSnapshots.get(id);
      if (!snap) {
        throw new SafetyError("POOL_SNAPSHOT_MISSING", `no block snapshot registered for pool ${String(id)}`);
      }
      resolved.push(snap.dep);
    }
    return resolved;
  }

  function latestSnapshotStampFor(deps, fallbackNs) {
    let newest = null;
    for (const d of deps) {
      const id = d?.address ?? d?.poolId ?? d?.id;
      const snap = id ? poolSnapshots.get(id) : null;
      if (snap && (newest === null || snap.insertedMonoNs > newest)) {
        newest = snap.insertedMonoNs;
      }
    }
    return newest ?? fallbackNs;
  }

  function registerRoute(routeId, dependencies, priorityMeta = {}) {
    depIndex.register(routeId, dependencies);
    const deps = depIndex.dependenciesOf(routeId);
    routeDeps.set(routeId, deps);
    priorityQueue.set({
      id: routeId,
      hydration: priorityMeta.hydration ?? 1,
      executable: priorityMeta.executable !== false,
      lastServed: priorityMeta.lastServed ?? 0,
      liquidity: priorityMeta.liquidity ?? 0n,
      effectiveSpot: priorityMeta.effectiveSpot ?? priorityMeta.spot ?? 0,
      receivedAt: priorityMeta.receivedAt ?? 0,
    });
    return deps;
  }

  function unregisterRoute(routeId) {
    depIndex.unregister(routeId);
    routeDeps.delete(routeId);
    priorityQueue.delete(routeId);
    failureCache.forget(routeId);
  }

  function ingestBlockUpdate({
    blockNumber,
    poolUpdates = [],
    providerCreatedAtWallMs = null,
    localReceiptWallMs = null,
  } = {}) {
    const eventMonoNs = clockNs();
    if (typeof eventMonoNs !== "bigint" || eventMonoNs < 0n) {
      throw new SafetyError("INVALID_CLOCK", "clockNs() must return a non-negative BigInt");
    }
    const contentChangedPools = [];
    let blockOnlyRefreshes = 0;

    for (const u of poolUpdates) {
      if (!u || typeof u !== "object") continue;
      const pid = u.poolId ?? u.id ?? u.address;
      if (typeof pid !== "string" || pid.length === 0) {
        throw new SafetyError("INVALID_POOL_UPDATE", "pool update requires poolId / address");
      }
      const prev = poolSnapshots.get(pid);
      const dep = {
        address: pid,
        dataSha256: u.dataSha256,
        contentHash: u.contentHash ?? u.stateHash ?? u.digest,
        owner: u.owner ?? u.dex ?? prev?.dep?.owner ?? "hyperevm",
        missing: u.missing === true,
      };
      const contentHash = canonicalDependencyContentDigest([dep]);
      if (prev && prev.contentHash === contentHash) {
        // Block-only refresh with identical pool state bytes: keep cache hits intact!
        prev.lastRefreshedBlock = blockNumber;
        blockOnlyRefreshes += 1;
      } else {
        contentChangedPools.push(pid);
        poolSnapshots.set(pid, {
          poolId: pid,
          contentHash,
          dep,
          blockNumber,
          lastRefreshedBlock: blockNumber,
          insertedMonoNs: eventMonoNs,
          data: u.data ?? null,
        });
      }
    }

    currentBlockNumber = blockNumber;
    latestLocalEventNs = eventMonoNs;

    const affected = depIndex.routesAffectedBy(contentChangedPools);
    const affectedRoutes = [...affected].filter((rid) =>
      hasRelevantDependencyUpdate(routeDeps.get(rid) ?? [], contentChangedPools),
    ).sort();

    return {
      blockNumber,
      eventMonoNs,
      totalUpdates: poolUpdates.length,
      contentChangedPools,
      blockOnlyRefreshes,
      affectedRoutes,
      unaffectedRoutesCount: routeDeps.size - affectedRoutes.length,
      providerCreatedAtWallMs,
      localReceiptWallMs,
    };
  }

  function quoteHop({
    hopId,
    direction,
    amountIn,
    dependencies = null,
    poolIds = null,
    freshnessState = "fresh",
    compute,
    eventMonoNs = null,
    snapshotInsertedNs = null,
    providerCreatedAtWallMs = null,
    localReceiptWallMs = null,
  }) {
    const resolvedDeps = resolveSnapshotDeps(dependencies, poolIds, hopId);
    const calcStartNs = clockNs();
    const res = quoteCache.getOrCompute(
      { hopId, direction, amountIn, dependencies: resolvedDeps, freshnessState },
      compute,
    );
    const calcEndNs = clockNs();
    const decisionNs = clockNs();

    const effectiveEventNs = eventMonoNs !== null ? eventMonoNs : (latestLocalEventNs ?? calcStartNs);
    const effectiveSnapNs = snapshotInsertedNs !== null ? snapshotInsertedNs : latestSnapshotStampFor(resolvedDeps, effectiveEventNs);

    const latency = computeMonotonicLatencyBreakdown({
      latestLocalEventNs: effectiveEventNs,
      calcStartNs,
      calcEndNs,
      decisionNs,
      snapshotInsertedNs: effectiveSnapNs,
      providerCreatedAtWallMs,
      localReceiptWallMs,
    });
    recordLatency(latency);

    return {
      hit: res.hit,
      value: res.value,
      key: res.key,
      blockNumber: currentBlockNumber,
      latency,
    };
  }

  function searchRoute({
    routeId = "hypercore-beam-route",
    optionsByHop,
    inputAmount,
    quoteHopFn,
    beamWidth = 4,
    slippageBps = 2n,
    freshnessState = "fresh",
    eventMonoNs = null,
    providerCreatedAtWallMs = null,
    localReceiptWallMs = null,
  }) {
    const calcStartNs = clockNs();
    const allDeps = [];
    for (const leg of optionsByHop ?? []) {
      for (const hop of leg ?? []) {
        const pid = hop?.poolId ?? hop?.pool?.id ?? hop?.id;
        const deps = resolveSnapshotDeps(hop?.dependencies, hop?.poolIds, pid);
        allDeps.push(...deps);
      }
    }
    const routeDigest = canonicalDependencyContentDigest(allDeps);
    if (failureCache.shouldSkip(routeId, routeDigest)) {
      const calcEndNs = clockNs();
      const decisionNs = clockNs();
      const baseEventNs = eventMonoNs ?? latestLocalEventNs ?? calcStartNs;
      const latency = computeMonotonicLatencyBreakdown({
        latestLocalEventNs: baseEventNs <= calcStartNs ? baseEventNs : calcStartNs,
        calcStartNs,
        calcEndNs,
        decisionNs,
        snapshotInsertedNs: latestSnapshotStampFor(allDeps, baseEventNs <= calcStartNs ? baseEventNs : calcStartNs),
        providerCreatedAtWallMs,
        localReceiptWallMs,
      });
      recordLatency(latency);
      return {
        dryRunOnly: true,
        liveArmed: false,
        broadcastCapable: BROADCAST_CAPABLE,
        routeId,
        blockNumber: currentBlockNumber,
        skippedByFailureCache: true,
        prescreen: null,
        route: null,
        quoteHits: 0,
        quoteMisses: 0,
        latency,
        cacheStats: quoteCache.stats(),
      };
    }

    let prescreen = null;
    if (Array.isArray(optionsByHop) && optionsByHop.length >= 2 && optionsByHop.length <= 4 &&
        optionsByHop.every((leg) => Array.isArray(leg) && leg.length === 1 && (leg[0]?.spotPriceWad ?? leg[0]?.priceWad) !== undefined)) {
      prescreen = feeAdjustedCyclePrescreen(optionsByHop.map((leg) => leg[0]), {
        minHops: 2,
        maxHops: 4,
        flashFeeBps: 0n,
        requireDistinctPools: true,
        requireClosedCycle: true,
      });
      if (!prescreen.passed) {
        failureCache.record(routeId, routeDigest, { reason: prescreen.reason });
        const calcEndNs = clockNs();
        const decisionNs = clockNs();
        const baseEventNs = eventMonoNs ?? latestLocalEventNs ?? calcStartNs;
        const latency = computeMonotonicLatencyBreakdown({
          latestLocalEventNs: baseEventNs <= calcStartNs ? baseEventNs : calcStartNs,
          calcStartNs,
          calcEndNs,
          decisionNs,
          snapshotInsertedNs: latestSnapshotStampFor(allDeps, baseEventNs <= calcStartNs ? baseEventNs : calcStartNs),
          providerCreatedAtWallMs,
          localReceiptWallMs,
        });
        recordLatency(latency);
        return {
          dryRunOnly: true,
          liveArmed: false,
          broadcastCapable: BROADCAST_CAPABLE,
          routeId,
          blockNumber: currentBlockNumber,
          skippedByFailureCache: false,
          prescreen,
          route: null,
          quoteHits: 0,
          quoteMisses: 0,
          latency,
          cacheStats: quoteCache.stats(),
        };
      }
    }

    const beamStats = newBeamSearchStats();
    let quoteHits = 0;
    let quoteMisses = 0;
    const route = searchLiquidityAwareRoute(
      optionsByHop,
      inputAmount,
      (hop, amt) => {
        const pid = hop?.poolId ?? hop?.pool?.id ?? hop?.id;
        const deps = resolveSnapshotDeps(hop?.dependencies, hop?.poolIds, pid);
        const dir = hop.direction || `${hop.tokenIn ?? hop.from ?? "IN"}->${hop.tokenOut ?? hop.to ?? "OUT"}`;
        const entry = quoteCache.getOrCompute(
          { hopId: pid, direction: dir, amountIn: amt, dependencies: deps, freshnessState },
          () => quoteHopFn(hop, amt),
        );
        if (entry.hit) quoteHits += 1;
        else quoteMisses += 1;
        return entry.value;
      },
      { beamWidth, slippageBps, requireClosedCycle: true, stats: beamStats },
    );
    if (!route) {
      failureCache.record(routeId, routeDigest, { reason: "NO_VIABLE_HYPERCORE_ROUTE" });
    }
    const calcEndNs = clockNs();
    const decisionNs = clockNs();
    const baseEventNs = eventMonoNs ?? latestLocalEventNs ?? calcStartNs;
    const clampedEventNs = baseEventNs <= calcStartNs ? baseEventNs : calcStartNs;
    const latency = computeMonotonicLatencyBreakdown({
      latestLocalEventNs: clampedEventNs,
      calcStartNs,
      calcEndNs,
      decisionNs,
      snapshotInsertedNs: latestSnapshotStampFor(allDeps, clampedEventNs),
      providerCreatedAtWallMs,
      localReceiptWallMs,
    });
    recordLatency(latency);

    return {
      dryRunOnly: true,
      liveArmed: false,
      broadcastCapable: BROADCAST_CAPABLE,
      routeId,
      blockNumber: currentBlockNumber,
      skippedByFailureCache: false,
      prescreen,
      route,
      quoteHits,
      quoteMisses,
      beamStats,
      latency,
      cacheStats: quoteCache.stats(),
    };
  }

  return Object.freeze({
    quoteCache,
    failureCache,
    depIndex,
    priorityQueue,
    registerRoute,
    unregisterRoute,
    ingestBlockUpdate,
    quoteHop,
    searchRoute,
    getPoolSnapshot: (poolId) => poolSnapshots.get(poolId) ?? null,
    stats: () => ({
      dryRunOnly: true,
      liveArmed: false,
      broadcastCapable: BROADCAST_CAPABLE,
      blockNumber: currentBlockNumber,
      trackedPools: poolSnapshots.size,
      registeredRoutes: routeDeps.size,
      depIndexSize: depIndex.size,
      queueSize: priorityQueue.size,
      quoteCache: quoteCache.stats(),
      failureCache: failureCache.stats(),
      latencyCount: latencyLog.length,
      latestLatency: latencyLog.at(-1) ?? null,
    }),
  });
}

/**
 * CLI entry point. Exit codes:
 *   0 = OK
 *   1 = internal runtime error
 *   2 = refused (HYPERCORE_ARB_LIVE_ARMED !== "0", invalid config, bad CLI args, wrong chainId)
 *   3 = HALT file present or circuit breaker tripped (under --once / --sample)
 */
export async function main(argv = process.argv.slice(2), deps = {}) {
  const env = deps.env ?? process.env;
  const now = deps.now ?? (() => Date.now());
  const stdout = deps.stdout ?? process.stdout;
  const say = (line) => stdout.write(`${redactUrl(`[hypercore-arb] ${line}`)}\n`);

  try {
    if (deps.loadDotenv !== false && env === process.env) loadEnvFile(path.join(MODULE_DIR, ".env"), env);
    // CRITICAL: refuse any non-"0" HYPERCORE_ARB_LIVE_ARMED BEFORE any network or disk I/O
    assertDisarmed(env);
    const args = parseArgs(argv);
    if (args.help) {
      stdout.write(`${HELP}\n`);
      return 0;
    }
    const cfg = buildConfig(env, args);
    const breaker = createCircuitBreaker({ stateDir: cfg.stateDir, ...cfg.breaker, now });

    let rpc;
    if (args.offlineSample) {
      rpc = createSampleRpc({ nowMs: now(), pools: cfg.pools, precompileAddresses: cfg.precompileAddresses });
    } else if (deps.rpc) {
      rpc = deps.rpc;
    } else if (cfg.rpcUrls.length > 0) {
      rpc = makeFailoverRpc(cfg.rpcUrls, {
        expectChainId: HYPEREVM_CHAIN_ID,
        fetchImpl: deps.fetchImpl ?? globalThis.fetch,
        onSwitch: (a, b) => say(`rpc failover ${a} -> ${b}`),
      });
    } else {
      throw new SafetyError("RPC_NO_ENDPOINTS", "HYPERCORE_ARB_RPC_URLS is empty (or use --sample for offline mode)");
    }

    say(
      `DRY RUN ONLY, HYPERCORE_ARB_LIVE_ARMED=0, chainId=${HYPEREVM_CHAIN_ID}, broadcast_capable=${BROADCAST_CAPABLE}, state=${path.relative(process.cwd(), cfg.stateDir) || "."}${args.offlineSample ? ", offline sample" : ""}`,
    );

    const lastAlerts = new Map();
    const l1State = { lastL1BlockNumber: null };
    let cycle = 0;
    let last = null;
    let cycleErr = null;
    let pendingWsHead = null;

    const runner = createCoalescedRunner(
      async () => {
        cycle++;
        const wsHead = pendingWsHead;
        pendingWsHead = null;
        last = await runCycle({
          cfg,
          now,
          cycle,
          sample: args.offlineSample,
          breaker,
          rpc,
          lastAlerts,
          say,
          wsHead,
          pgaAdvisoryPath: deps.pgaAdvisoryPath ?? cfg.pgaAdvisoryPath,
          fsImpl: deps.fsImpl ?? fs,
          l1State,
        });
      },
      {
        onError: (e) => {
          cycleErr = e;
          say(`cycle error: ${errText(e)}`);
        },
      },
    );

    if (args.once) {
      await runner.trigger();
      if (cycleErr) return cycleErr instanceof SafetyError ? 2 : 1;
      if (last === null) return 1;
      return last.halted ? 3 : 0;
    }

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
        const finish = () => {
          if (done) return;
          done = true;
          clearTimeout(timer);
          if (wakeWait === finish) wakeWait = null;
          resolve();
        };
        const timer = setTimeout(finish, ms);
        wakeWait = finish;
      });
    };

    const onStop = () => {
      stop = true;
      triggerWake();
    };
    process.once("SIGINT", onStop);
    process.once("SIGTERM", onStop);

    let wsTrigger = null;
    if (!args.offlineSample && cfg.wsUrls.length > 0) {
      wsTrigger = createHyperEvmWsNewHeadsTrigger({
        urls: cfg.wsUrls,
        WebSocketImpl: deps.WebSocketImpl ?? globalThis.WebSocket,
        env,
        onHead: (h) => {
          pendingWsHead = h;
          if (!stop) triggerWake();
        },
        onError: ({ endpoint, error }) => say(`ws newHeads warning (${endpoint}): ${error}`),
      });
      if (wsTrigger.active) {
        say(`ws newHeads trigger active (${cfg.wsUrls.length} endpoint(s)); http poll fallback=${args.pollMs}ms`);
      }
    }

    try {
      while (!stop) {
        await runner.trigger();
        if (deps.maxCycles && cycle >= deps.maxCycles) break;
        if (stop) break;
        if (pendingWsHead) continue;
        await waitPollOrWake(args.pollMs);
      }
    } finally {
      if (wsTrigger) wsTrigger.close();
      process.removeListener("SIGINT", onStop);
      process.removeListener("SIGTERM", onStop);
    }
    return 0;
  } catch (e) {
    say(`refused: ${errText(e)}`);
    return e instanceof SafetyError ? 2 : 1;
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
