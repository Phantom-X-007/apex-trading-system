#!/usr/bin/env node
/**
 * APEX Wave 17-C — Unified Coalesced Dry-Run Loop for Zero-Collateral EVM Protocol Keepers.
 *
 * Lane B runner (Wave 58 PR-B8):
 *   - Strictly DISARMED by default (`KEEPER_LIVE_ARMED=0`): the dry-run scan plane never reads a key, signs or sends
 *     (`LIVE_BROADCAST_CAPABLE = false` describes that plane's attemptBroadcastGuard choke point).
 *   - `KEEPER_LIVE_ARMED=1` arms ONLY after the shared preflight (evm_live_signer.mjs) passes: operator key, https://
 *     RPCs, a private relay (chain 1 never uses the public mempool), gas caps; otherwise exit 2 before any I/O. Armed,
 *     SIMULATED_READY Curve PegKeeperV2.update / Sky Dog.bark / Clipper.redo (+ owner-configured Clipper.take) go
 *     through the live session: re-simulation, caps, signing, durable journal, X-Flashbots-Signature private submit.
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
  MULTICALL3_ADDRESS,
  MULTICALL3_ATTESTATION_EXCEPTIONS,
  MULTICALL3_GET_BLOCK_NUMBER_SELECTOR,
  MULTICALL3_GET_CHAIN_ID_SELECTOR,
  MULTICALL3_GET_LAST_BLOCK_HASH_SELECTOR,
  WAD,
  ZERO_ADDRESS,
  atomicWriteJson,
  createKeeperBreaker,
  decodeAddressAt,
  decodeAggregate3,
  decodeUint256At,
  encodeAggregate3,
  errText,
  isValidAddress,
  makeFailoverEvmRpc,
  openScan,
  parseDecimalToBigInt,
  redactUrl,
  rpcProviderKey,
} from "./evm_rpc.mjs";
import { scanPegKeepersV2 } from "./pegkeeper_v2.mjs";
import { SKY_DISCOVERY_MAX_AUCTIONS, discoverSkyAuctions, encodeSkyPokeBark, scanSkyBarkRedo } from "./sky_bark_redo.mjs";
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
import { SoakMetrics, elapsedMs } from "./soak_metrics.mjs";
import { EVM_STATUS_MODE_ARMED, EVM_STATUS_MODE_DISARMED } from "./evm_status_mode.mjs";
import { o1LatencyPath, startMonotonicTimer, updateO1LatencyFile } from "./o1_measured_latency.mjs";

// Wave 61 B10: process-lifetime soak totals embedded in keeper_status.json (observation only, never raises).
const KEEPER_SOAK_METRICS = new SoakMetrics();
import {
  KEEPER_DYNAMIC_PRIORITY_CEILING_GWEI,
  LiveSignerError,
  POLICY_SELECTORS,
  buildEvmCallPolicy,
  createLiveReadRpc,
  defaultHaltFiles,
  functionSelector,
  isValidAddress as isChecksummedAddress,
  maskAddress,
  nativeUsdMicroForChain,
  nativeUsdMicroFromEnv,
  openEvmLiveSession,
  parsePegKeeperPools,
  parseSkyClippers,
  resolveLiveArming,
  scanPlaneEnv,
  weiToUsdUnits,
} from "./evm_live_signer.mjs";
import { buildKeeperLivePlans, keeperLiveSpec as baseKeeperLiveSpec, parseSkyTakes, resolveKeeperBeneficiary } from "./keeper_live_plans.mjs";
import {
  FLEET_KERNELS_CONTRACT,
  fleetKernelsContract,
  loadNativeKeeperKernels,
  mcErc4626PendleQuoteTwin,
  mcPgaNashTipWeiTwin,
  nativeKeeperKernelsStatus,
  quoteKeeperVaultErc4626,
  resetNativeKeeperKernels,
  solveKeeperPgaNashTipWei,
} from "./native_fleet_kernels.mjs";
import {
  DEFAULT_MAX_TX_COST_CAP_WEI as CASCADE_MAX_TX_COST_CAP_WEI,
  SCHEMA as CASCADE_PLANNER_SCHEMA,
  computeKeeperPriorityBid,
  packCascadeBatch,
  planCompoundV3AtomicAbsorbBuy,
  planSkyDutchAuctionSnipe,
  sizeEvmFlashloanLiquidation,
} from "./flashloan_cascade_planner.mjs";
import {
  BackrunEngineRefusal,
  PLACEMENT_BACKRUN_ONLY,
  ROLE_OURS,
  ROLE_TARGET,
  assertBackrunOnlyOrder,
  buildExecutorPlan,
  buildMultiBuilderFanoutPlan,
  canonicalId,
  createAdaptiveAuctionBidder,
  findBestMultiHopFlashArb,
  normalizePool,
  planPendingWhaleSwapBackrun,
  sizeBucketForUsdWad,
  splitBidPriorityAndCoinbase,
  validateBuilderEndpoint,
} from "./backrun_multihop_auction_engine.mjs";
import { keeperLiveOverdriveSources } from "./multihop_live_source.mjs";
import { AAVE_V3_SCAN_SCHEMA, aaveV3DiscoveryConfig, createAaveV3DiscoverySource } from "./aave_v3_borrower_scan.mjs";
import { aaveV3ExecutorsFromEnv, aaveV3LivePlans, createAaveV3ExecPlanner } from "./aave_v3_liquidation_exec.mjs";
import { aaveHandoffStatus, openAaveV3HandoffJournal } from "./aave_v3_handoff_journal.mjs";
import { compoundV3DiscoveryConfig, compoundV3StatusDoc, createCompoundV3DiscoverySource } from "./compound_v3_borrower_scan.mjs";
import { compoundV3LivePlans, createCompoundV3ExecPlanner } from "./compound_v3_liquidation_exec.mjs";
import { FLASH_KIND, bindV3Call, buildStepsFromTemplate, isWrappedNativeToken, ownDispatch } from "./executor_v3_encoder.mjs";
import { createEvmPushSet, drainInFlight, evmHeadToGateHead, SHUTDOWN_DRAIN_TIMEOUT_EXIT_CODE, SHUTDOWN_DRAIN_TIMEOUT_MS, WS_CHAIN_ID_REQUEST, WS_CHAIN_ID_TIMEOUT_MS, parseExpectedChainId, wsChainIdVerdict } from "./push_trigger.mjs";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
export const REPO_ROOT = path.resolve(__dirname, "..");
export const DEFAULT_STATE_DIR = path.join(REPO_ROOT, "state", "paper", "keepers_evm");

// The dry-run scan plane (attemptBroadcastGuard) never broadcasts. Live sends exist only inside an armed
// evm_live_signer session (KEEPER_LIVE_ARMED=1 + full preflight), never through this guard.
export const LIVE_BROADCAST_CAPABLE = false;
export const SCHEMA = "APEX_KEEPERS_EVM_STATUS_V1";
export const PGA_ADVISORY_SCHEMA = "apex.pga_gas_optimizer.fee_advisory.v1";
// Wave 58: live Chainlink ETH/USD (8 decimals) instead of a static $3,000. Stale or unreadable -> fail closed.
export const CHAINLINK_ETH_USD_MAINNET = "0x5f4ec3df9cbd43714fe2740f5e3616155c5b8419";
export const CHAINLINK_ETH_USD_BASE = "0x71041dddad3595f9ced3dccfbe3d1f4b0a16bb70";
export const DEFAULT_ETH_USD_MAX_AGE_S = 3_900; // 3,600 s heartbeat + 300 s grace
const SEL_LATEST_ROUND_DATA = "0xfeaf968c";
const SEL_DECIMALS = "0x313ce567";

/** Head freshness (s, against the cycle clock) of the scan an ETH/USD read is pinned to: the scanners' own default. */
export const DEFAULT_SCAN_MAX_HEAD_AGE_S = 30;

/**
 * W69 round 2: the gas ceiling the PegKeeper and Sky scans qualify a trade on (TX_GAS_ABOVE_CAP: the scan's
 * eth_estimateGas x 1.15 above 1.5M). That estimate is ONE scan provider's word, so each such plan also carries the
 * largest raw estimate this ceiling admits (maxEstimateGas) and the signer refuses when its own estimate is above it.
 */
export const KEEPER_SCAN_MAX_TX_GAS = 1_500_000n;
export const KEEPER_SCAN_GAS_BUFFER_BPS = 11_500n;
export const KEEPER_SCAN_MAX_ESTIMATE_GAS = (KEEPER_SCAN_MAX_TX_GAS * 10_000n) / KEEPER_SCAN_GAS_BUFFER_BPS;
const SCAN_ESTIMATED_SOURCES = new Set(["curve_pegkeeper_v2", "sky_dog_bark", "sky_clipper_redo"]);

/**
 * Read a Chainlink AggregatorV3 ETH/USD price as 1e18 WAD INSIDE `scan` (an `openScan` scan): latestRoundData() and
 * decimals() are one Multicall3 batch at the scan's block hash, so the price comes from the same endpoint and the same
 * block as the state the scanners price with it; on a scan of this module's clients the batch also attests chain id,
 * block number and parent hash in-batch. Freshness is measured against THAT BLOCK's timestamp (`ageS`), and the block
 * itself must be fresh by the scan's clock (a lagging endpoint's consistent-but-old pair is refused).
 *
 * Fails closed (`ok: false`, never throws) on: no scan / no feed (ORACLE_UNCONFIGURED), a scan without a pinned head
 * (ORACLE_UNPINNED), an invalid `maxAgeS` (ORACLE_MAX_AGE_INVALID), a head that is stale, in the future or unclocked
 * (ORACLE_HEAD_<reason>), a failed or unattested read (ORACLE_READ_FAILED / ORACLE_UNATTESTED), a zero or negative
 * answer (ORACLE_NON_POSITIVE_ANSWER), an incomplete round, a missing (zero) `updatedAt` (ORACLE_MISSING_TIMESTAMP), an
 * `updatedAt` after the block (ORACLE_FUTURE_TIMESTAMP) or older than `maxAgeS` before it (ORACLE_STALE).
 */
export async function readChainlinkEthUsd(scan, { feed, maxAgeS = DEFAULT_ETH_USD_MAX_AGE_S, requireAttested = true } = {}) {
  const fail = (reason, extra = {}) => ({ ok: false, reason, priceUsdWad: null, ...extra });
  try {
    if (!scan || typeof scan.multicall3 !== "function" || !isValidAddress(feed)) return fail("ORACLE_UNCONFIGURED");
    const block = scan.block;
    if (!scan.blockTag || !block || typeof block.timestamp !== "bigint" || typeof block.number !== "bigint" || typeof block.hash !== "string") {
      return fail("ORACLE_UNPINNED");
    }
    const maxAge = Number(maxAgeS);
    if (!Number.isSafeInteger(maxAge) || maxAge <= 0) return fail("ORACLE_MAX_AGE_INVALID");
    const pinned = { blockHash: block.hash, blockNumber: block.number.toString(), blockTimestamp: Number(block.timestamp), headAgeS: scan.headAgeS ?? null };
    if (scan.staleReason) return fail(`ORACLE_HEAD_${scan.staleReason}`, pinned);
    if (!Number.isFinite(scan.headAgeS)) return fail("ORACLE_HEAD_AGE_UNKNOWN", pinned);
    if (requireAttested && scan.attests !== true) return fail("ORACLE_UNATTESTED", pinned);
    const [rd, dec] = await scan.multicall3([
      { target: feed, allowFailure: true, callData: SEL_LATEST_ROUND_DATA },
      { target: feed, allowFailure: true, callData: SEL_DECIMALS },
    ]);
    if (!rd?.success || !dec?.success) return fail("ORACLE_READ_FAILED", pinned);
    if (requireAttested && scan.attested !== true) return fail("ORACLE_UNATTESTED", pinned);
    if (typeof rd.returnData !== "string" || rd.returnData.length < 2 + 64 * 5) return fail("ORACLE_DECODE_FAILED", pinned);
    const roundId = decodeUint256At(rd.returnData, 0);
    const answerRaw = decodeUint256At(rd.returnData, 1);
    const updatedAt = decodeUint256At(rd.returnData, 3);
    const answeredInRound = decodeUint256At(rd.returnData, 4);
    const decimals = decodeUint256At(dec.returnData, 0);
    if (answerRaw === 0n || answerRaw >= 1n << 255n) return fail("ORACLE_NON_POSITIVE_ANSWER", pinned);
    if (decimals > 36n) return fail("ORACLE_DECODE_FAILED", pinned);
    if (answeredInRound < roundId) return fail("ORACLE_INCOMPLETE_ROUND", pinned);
    if (updatedAt === 0n) return fail("ORACLE_MISSING_TIMESTAMP", pinned);
    if (updatedAt > block.timestamp) return fail("ORACLE_FUTURE_TIMESTAMP", pinned);
    const ageS = block.timestamp - updatedAt;
    if (ageS > BigInt(maxAge)) return fail("ORACLE_STALE", { ...pinned, ageS: Number(ageS) });
    const priceUsdWad = decimals <= 18n ? answerRaw * 10n ** (18n - decimals) : answerRaw / 10n ** (decimals - 18n);
    return { ok: true, reason: null, priceUsdWad, updatedAt, ageS: Number(ageS), feed, ...pinned };
  } catch {
    return fail("ORACLE_READ_FAILED");
  }
}

export const DEFAULT_PGA_ADVISORY_PATH = path.join(REPO_ROOT, "state", "paper", "pga_gas_optimizer", "fee_advisory.json");

const WS_LOOPBACK_HOSTS = new Set(["localhost", "127.0.0.1", "[::1]"]);
const HEX_QTY_RE = /^0x(0|[1-9a-fA-F][0-9a-fA-F]{0,31})$/;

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

/**
 * Verifies canonical SHA-256 seal on a `pga_gas_optimizer/fee_advisory.json` document.
 */
function verifyPgaAdvisorySeal(adv) {
  if (!adv || typeof adv !== "object" || typeof adv.sha256 !== "string") return false;
  const { sha256, ...body } = adv;
  if (!/^[0-9a-fA-F]{64}$/.test(sha256)) return false;
  const want = crypto.createHash("sha256").update(JSON.stringify(sortJsonKeys(body))).digest();
  const got = Buffer.from(sha256, "hex");
  return got.length === want.length && crypto.timingSafeEqual(got, want);
}

/**
 * Optional, fail-closed reader for `pga_gas_optimizer/fee_advisory.json`.
 * Verifies schema, disarmed flags, canonical SHA-256 seal, HALT state, mode, and TTL before
 * returning exact `BigInt` wei fee bounds. Never throws on missing/stale/corrupt files.
 */
export function readPgaFeeAdvisory({
  filePath = DEFAULT_PGA_ADVISORY_PATH,
  chainId,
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
  const baseNextgen = key === String(BASE_CHAIN_ID) ? adv.nextgenMultiChainGas?.baseFlashblocks ?? null : null;
  if (!fast && !full && !baseNextgen) return fail("ADVISORY_CHAIN_MISSING");
  if (fast && fast.status !== "OK") return fail("ADVISORY_CHAIN_NO_ADVICE", { error: fast.error ?? null });
  if (!fast && full && full.status !== "OK") return fail("ADVISORY_CHAIN_NO_ADVICE", { error: full.error ?? null });

  const gasWar = Boolean(fast?.gasWar ?? full?.gasWarAnyTier ?? false);
  const bidTier = !fast && Array.isArray(full?.tiers) ? full.tiers.find((t) => t.decision === "BID") ?? null : null;
  const maxPriorityFeePerGasWei = parseNonNegBigInt(
    fast?.recommendedPriorityFeeWei ?? bidTier?.maxPriorityFeePerGasWei ?? baseNextgen?.recommendedPriorityFeeWei,
  );
  const maxFeePerGasWei = parseNonNegBigInt(
    fast?.recommendedMaxFeePerGasWei ?? bidTier?.maxFeePerGasWei ?? baseNextgen?.maxFeePerGasWei,
  );
  const nextBaseFeeWei = parseNonNegBigInt(fast?.nextBaseFeeWei ?? full?.head?.nextBaseFeeWei);
  const blockNumber = parseNonNegBigInt(fast?.blockNumber ?? full?.head?.blockNumber);
  const decision = fast?.decision ?? (gasWar ? "BACKOFF_GAS_WAR" : maxPriorityFeePerGasWei !== null ? "BID" : "NO_BID_TIER");

  return {
    ok: true,
    reason: null,
    schema: adv.schema,
    chainId: Number(chainId),
    decision,
    gasWar,
    blockNumber,
    nextBaseFeeWei,
    maxPriorityFeePerGasWei,
    maxFeePerGasWei,
    validUntilMs: adv.validUntilMs,
    wsRaceActive: Boolean(fast?.wsRaceActive),
    sha256: adv.sha256,
  };
}

/** Validates a read-only WS URL (`wss://`, or `ws://` strictly on loopback, zero credentials). */
export function validateWsUrl(url) {
  if (typeof url !== "string" || !url.trim()) throw new RangeError("WS URL must be a non-empty string");
  const raw = url.trim();
  let parsed;
  try {
    parsed = new URL(raw);
  } catch {
    throw new RangeError(`invalid WS URL: ${redactUrl(raw).slice(0, 64)}`);
  }
  if (parsed.username || parsed.password) {
    throw new RangeError(`WS URL must not contain credentials: ${redactUrl(raw).slice(0, 64)}`);
  }
  const loopback = WS_LOOPBACK_HOSTS.has(parsed.hostname);
  if (parsed.protocol !== "wss:" && !(parsed.protocol === "ws:" && loopback)) {
    throw new RangeError(`WS URL must be wss:// (or loopback ws://): ${redactUrl(raw).slice(0, 64)}`);
  }
  return { url: raw, redacted: redactUrl(raw), loopback };
}

/**
 * Event-driven WS `eth_subscribe("newHeads")` trigger using Node 22 built-in `WebSocket`
 * (injectable via `WebSocketImpl` for deterministic tests). Falls back gracefully to HTTP polling
 * when WS URLs are empty or connections drop. Strictly disarmed (`KEEPER_LIVE_ARMED=0`).
 */
const NEW_HEADS_SUBSCRIBE = JSON.stringify({ jsonrpc: "2.0", id: 1, method: "eth_subscribe", params: ["newHeads"] });

export function createWsNewHeadsTrigger({
  urls = [],
  label = "evm",
  onHead = () => {},
  onError = () => {},
  onClose = () => {}, // W68: { endpoint, openSockets } on every socket close (0 open => the stream is down)
  expectedChainId = null, // W68 round 3: each socket must prove this chain (eth_chainId) before it subscribes
  WebSocketImpl = globalThis.WebSocket,
  reconnectDelayMs = 2_000,
  maxReconnectDelayMs = 30_000,
  chainIdTimeoutMs = WS_CHAIN_ID_TIMEOUT_MS,
  env = process.env,
} = {}) {
  assertKeeperDisarmed(env);
  const normalized = (Array.isArray(urls) ? urls : []).filter(Boolean).map((u) => validateWsUrl(u));
  if (normalized.length === 0 || typeof WebSocketImpl !== "function") {
    return Object.freeze({
      active: false,
      close: () => {},
      stats: () => ({ active: false, label, endpoints: [], lastAcceptedBlock: null, refusedEndpoints: 0, headsReceived: 0, triggersEmitted: 0, errors: 0 }),
    });
  }

  let closed = false;
  // W68 round 4: a pushed head is a wake-up only (every cycle reads its own head over HTTP). The trigger filters nothing
  // but an exact repeat (same number + hash) of the last head it passed on (multi-endpoint fan-in); it never refuses a
  // different head. `lastAcceptedBlock` is observation only.
  const wantChainId = parseExpectedChainId(expectedChainId);
  const refusedEndpoints = new Set(); // wrong-chain sockets: closed and never reconnected
  let lastAcceptedBlock = null;
  let lastAcceptedHash = null;
  let headsReceived = 0;
  let triggersEmitted = 0;
  let errorCount = 0;
  const sockets = new Map();
  const timers = new Map();
  const retries = new Map();

  function schedule(idx, ep) {
    if (closed) return;
    const n = (retries.get(idx) ?? 0) + 1;
    retries.set(idx, n);
    const delay = Math.min(maxReconnectDelayMs, reconnectDelayMs * 2 ** Math.min(n - 1, 6));
    const prev = timers.get(idx);
    if (prev) clearTimeout(prev);
    const t = setTimeout(() => {
      timers.delete(idx);
      connect(idx, ep);
    }, delay);
    if (typeof t.unref === "function") t.unref();
    timers.set(idx, t);
  }

  function connect(idx, ep) {
    if (closed) return;
    let ws;
    try {
      ws = new WebSocketImpl(ep.url);
    } catch (err) {
      errorCount++;
      onError({ label, endpoint: ep.redacted, error: errText(err, 160) });
      schedule(idx, ep);
      return;
    }
    sockets.set(idx, ws);
    let chainOk = wantChainId === null; // per connection: a reconnect proves its chain again
    // W68 round 4: an unproven socket must answer eth_chainId within chainIdTimeoutMs (from construction, so a socket that
    // never opens is covered too); silence closes it and the normal backoff reconnects it.
    let chainTimer = null;
    const clearChainTimer = () => {
      if (chainTimer) clearTimeout(chainTimer);
      chainTimer = null;
    };
    if (!chainOk) {
      chainTimer = setTimeout(() => {
        chainTimer = null;
        if (closed || chainOk) return;
        errorCount++;
        onError({ label, endpoint: ep.redacted, error: "CHAIN_ID_TIMEOUT: no eth_chainId reply, reconnecting" });
        try { ws.close(); } catch { /* ignore */ }
      }, chainIdTimeoutMs);
      if (typeof chainTimer.unref === "function") chainTimer.unref();
    }

    const handleOpen = () => {
      if (closed) {
        try { ws.close(); } catch { /* ignore */ }
        return;
      }
      if (chainOk) retries.set(idx, 0);
      try {
        ws.send(chainOk ? NEW_HEADS_SUBSCRIBE : WS_CHAIN_ID_REQUEST);
      } catch (err) {
        errorCount++;
        onError({ label, endpoint: ep.redacted, error: errText(err, 160) });
      }
    };

    const handleMessage = (ev) => {
      if (closed) return;
      const raw = ev && typeof ev === "object" && "data" in ev ? ev.data : ev;
      let msg;
      try {
        msg = JSON.parse(typeof raw === "string" ? raw : Buffer.isBuffer(raw) ? raw.toString("utf8") : String(raw ?? ""));
      } catch {
        return;
      }
      if (!chainOk) {
        const verdict = wsChainIdVerdict(msg, wantChainId);
        if (verdict === null) return; // nothing is read from a socket before its chain is proven
        clearChainTimer();
        if (verdict !== "OK") {
          errorCount++;
          if (verdict === "WRONG_CHAIN") refusedEndpoints.add(idx);
          onError({ label, endpoint: ep.redacted, error: verdict === "WRONG_CHAIN" ? `WRONG_CHAIN: socket refused (expected chain ${wantChainId})` : "CHAIN_ID_UNVERIFIED: reconnecting" });
          try { ws.close(); } catch { /* ignore */ }
          return;
        }
        chainOk = true;
        retries.set(idx, 0);
        try {
          ws.send(NEW_HEADS_SUBSCRIBE);
        } catch (err) {
          errorCount++;
          onError({ label, endpoint: ep.redacted, error: errText(err, 160) });
        }
        return;
      }
      if (!msg || msg.method !== "eth_subscription") return;
      const res = msg.params?.result;
      if (!res || typeof res.number !== "string" || !HEX_QTY_RE.test(res.number)) return;
      const blockNumber = BigInt(res.number);
      const timestampS = typeof res.timestamp === "string" && HEX_QTY_RE.test(res.timestamp) ? BigInt(res.timestamp) : null;
      const baseFeePerGas = typeof res.baseFeePerGas === "string" && HEX_QTY_RE.test(res.baseFeePerGas) ? BigInt(res.baseFeePerGas) : null;
      const hash = typeof res.hash === "string" && /^0x[0-9a-fA-F]{64}$/.test(res.hash) ? res.hash.toLowerCase() : null;
      headsReceived++;
      if (lastAcceptedBlock !== null && blockNumber === lastAcceptedBlock && hash === lastAcceptedHash) return; // fan-in repeat
      triggersEmitted++;
      lastAcceptedBlock = blockNumber; // fan-in filter + observation (never a refusal of a different head)
      lastAcceptedHash = hash;
      onHead({ label, endpoint: ep.redacted, blockNumber, timestampS, baseFeePerGas, hash });
    };

    const handleError = (ev) => {
      errorCount++;
      onError({ label, endpoint: ep.redacted, error: redactUrl(ev?.error?.message || ev?.message || "ws error").slice(0, 160) });
    };

    const handleClose = () => {
      clearChainTimer();
      if (sockets.get(idx) === ws) sockets.delete(idx);
      if (!closed) {
        try { onClose({ endpoint: ep.redacted, openSockets: sockets.size }); } catch { /* observer never breaks reconnects */ }
      }
      if (!closed && !refusedEndpoints.has(idx)) schedule(idx, ep);
    };

    if (typeof ws.addEventListener === "function") {
      ws.addEventListener("open", handleOpen);
      ws.addEventListener("message", handleMessage);
      ws.addEventListener("error", handleError);
      ws.addEventListener("close", handleClose);
    } else {
      ws.onopen = handleOpen;
      ws.onmessage = handleMessage;
      ws.onerror = handleError;
      ws.onclose = handleClose;
    }
  }

  normalized.forEach((ep, idx) => connect(idx, ep));

  function close() {
    if (closed) return;
    closed = true;
    for (const t of timers.values()) clearTimeout(t);
    timers.clear();
    for (const ws of sockets.values()) {
      try { ws.close(); } catch { /* ignore */ }
    }
    sockets.clear();
  }

  return Object.freeze({
    active: true,
    close,
    stats: () => ({
      active: !closed,
      label,
      endpoints: normalized.map((e) => e.redacted),
      lastAcceptedBlock: lastAcceptedBlock === null ? null : lastAcceptedBlock.toString(),
      refusedEndpoints: refusedEndpoints.size,
      headsReceived,
      triggersEmitted,
      errors: errorCount,
    }),
  });
}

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

  /** Resolves once no cycle is running (immediately when idle). Never rejects (task errors go to onError). */
  async function idle() {
    while (active) await active;
  }

  return {
    trigger,
    idle,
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

/**
 * W69: target files. Each names a JSON array that main() (and loadRunnerConfig) inline into its *_JSON variable before
 * anything reads the env, so the scan config and the live signer's call policy (buildEvmCallPolicy) read the very same
 * rows:
 *   KEEPER_PEGKEEPER_POOLS_FILE -> KEEPER_PEGKEEPER_POOLS_JSON  (keepers_evm/targets/pegkeeper_pools.json; validator
 *                                  parsePegKeeperPools; PegKeeperV2.update() on chain 1)
 *   KEEPER_SKY_CLIPPERS_FILE    -> KEEPER_SKY_CLIPPERS_JSON     (keepers_evm/targets/sky_clippers.json; validator
 *                                  parseSkyClippers; Clipper.redo on chain 1)
 * A file plus a non-empty *_JSON (anything but blank or "[]") is refused as ambiguous; an unreadable file, a symlink, a
 * non-regular file, a file over 256 KiB or one that is not a JSON array is refused. Round 2 (PR #776 review P1-1): every
 * row, from the file OR from the *_JSON variable, is validated by the shared validator (evm_live_signer) before any I/O
 * (CONFIG_INVALID; main() exits 2). File rows are inlined in the validator's normal form (lowercase addresses). Returns a
 * new env object when a file is inlined (the input is never mutated), else the input itself; idempotent.
 */
export const PEGKEEPER_POOLS_FILE_MAX_BYTES = 256 * 1024;
export const KEEPER_TARGET_FILE_MAX_BYTES = PEGKEEPER_POOLS_FILE_MAX_BYTES;
export const KEEPER_TARGET_FILES = Object.freeze([
  Object.freeze({ envFile: "KEEPER_PEGKEEPER_POOLS_FILE", envJson: "KEEPER_PEGKEEPER_POOLS_JSON", parse: (rows, source) => parsePegKeeperPools(rows, { source }) }),
  Object.freeze({ envFile: "KEEPER_SKY_CLIPPERS_FILE", envJson: "KEEPER_SKY_CLIPPERS_JSON", parse: (rows, source) => parseSkyClippers(rows, { source }) }),
]);
function readKeeperTargetFile(envFile, file) {
  const abs = path.resolve(file);
  let rows;
  try {
    const st = fs.lstatSync(abs);
    if (st.isSymbolicLink()) throw new LiveSignerError("CONFIG_INVALID", `${envFile} must not be a symlink`);
    if (!st.isFile()) throw new LiveSignerError("CONFIG_INVALID", `${envFile} must be a regular file`);
    if (st.size > KEEPER_TARGET_FILE_MAX_BYTES) throw new LiveSignerError("CONFIG_INVALID", `${envFile} is over ${KEEPER_TARGET_FILE_MAX_BYTES} bytes`);
    rows = JSON.parse(fs.readFileSync(abs, "utf8"));
  } catch (err) {
    if (err instanceof LiveSignerError) throw err;
    throw new LiveSignerError("CONFIG_INVALID", `${envFile} is unreadable or not JSON: ${errText(err, 80)}`);
  }
  if (!Array.isArray(rows)) throw new LiveSignerError("CONFIG_INVALID", `${envFile} must contain a JSON array`);
  return rows;
}
export function resolveKeeperTargetFiles(env = {}) {
  let out = env;
  for (const { envFile, envJson, parse } of KEEPER_TARGET_FILES) {
    const file = String(out[envFile] ?? "").trim();
    if (!file) {
      parse(out[envJson], envJson);
      continue;
    }
    const inline = String(out[envJson] ?? "").trim();
    if (inline && inline !== "[]") throw new LiveSignerError("CONFIG_INVALID", `${envFile} and a non-empty ${envJson} are both set: keep one`);
    const valid = parse(readKeeperTargetFile(envFile, file), envFile);
    out = { ...out, [envJson]: JSON.stringify(valid) };
    delete out[envFile];
  }
  return out;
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

/**
 * R-027 / #632 parity: the clippers Sky discovery may list are exactly the clippers this bot's signer call policy allows
 * Clipper.redo on for chain 1 (KEEPER_SKY_AUCTIONS_JSON clippers + KEEPER_ALLOWED_CALLS_JSON redo rows), labelled with
 * the configured ilk where known. Discovery reads this set and never adds to it.
 */
export function skyConfiguredClippers(env = {}) {
  // W69: KEEPER_SKY_CLIPPERS_JSON rows enter the policy as chain-1 redo rules (buildEvmCallPolicy) and label their ilk
  const rowIlk = new Map(parseSkyClippers(env.KEEPER_SKY_CLIPPERS_JSON).map((r) => [r.clipper, r.ilk]));
  const cfg = { prefix: "KEEPER", chains: new Map([[1, { chainId: 1 }]]) };
  let policy;
  try {
    policy = buildEvmCallPolicy({ config: cfg, env });
  } catch {
    policy = buildEvmCallPolicy({ config: cfg, env: { ...env, KEEPER_ALLOWED_CALLS_JSON: "" } }); // the session refuses to open anyway
  }
  const out = new Map();
  for (const key of policy.rules.keys()) {
    const [cid, to, sel] = key.split("|");
    if (cid === "1" && sel === POLICY_SELECTORS.clipperRedo) out.set(to, rowIlk.get(to) ?? null);
  }
  for (const a of parseJsonEnv(env.KEEPER_SKY_AUCTIONS_JSON, [], "KEEPER_SKY_AUCTIONS_JSON")) {
    const c = String(a?.clipper ?? "").toLowerCase();
    if (out.get(c) === null && a?.ilk) out.set(c, String(a.ilk));
  }
  return out;
}

export function loadRunnerConfig(env = process.env, overrides = {}) {
  env = resolveKeeperTargetFiles(env);
  assertKeeperDisarmed(env);
  const stateDir = path.resolve(overrides.stateDir || env.KEEPER_STATE_DIR || DEFAULT_STATE_DIR);
  const haltPath = path.resolve(overrides.haltPath || env.KEEPER_HALT_FILE || path.join(stateDir, "HALT"));
  const breakerStatePath = path.join(stateDir, "breaker_state.json");
  const statusPath = path.join(stateDir, "keeper_status.json");
  const eventsPath = path.join(stateDir, "events.jsonl");

  // W68: 1,000 ms is the FALLBACK poll (no WS configured, or the newHeads stream went stale); a healthy push stream
  // suppresses it. Base blocks are 2 s, so a 3 s poll missed heads outright (cost: ~3x the polled RPC reads).
  const pollMsRaw = overrides.pollMs ?? (env.KEEPER_POLL_MS ? Number(env.KEEPER_POLL_MS) : 1000);
  if (!Number.isFinite(pollMsRaw) || pollMsRaw < 250 || pollMsRaw > 3_600_000) {
    throw new RangeError(`invalid pollMs: ${pollMsRaw} (must be in [250, 3600000])`);
  }

  const ethWsUrls = parseUrlList(env.KEEPER_ETH_WS_URLS || env.KEEPER_ETH_WS_URL);
  const baseWsUrls = parseUrlList(env.KEEPER_BASE_WS_URLS || env.KEEPER_BASE_WS_URL);
  for (const u of [...ethWsUrls, ...baseWsUrls]) validateWsUrl(u);

  const pgaAdvisoryRaw = String(overrides.pgaAdvisoryPath ?? env.KEEPER_PGA_ADVISORY_FILE ?? "").trim();

  return {
    liveArmed: false,
    stateDir,
    haltPath,
    breakerStatePath,
    statusPath,
    eventsPath,
    o1LatencyDir: stateDir, // W62 B16: measured detect_ms per chain for the O1 shadow log (--latency-overrides)
    pgaAdvisoryPath: pgaAdvisoryRaw ? path.resolve(pgaAdvisoryRaw) : null,
    pollMs: Math.floor(pollMsRaw),
    maxLogBytes: Number(env.KEEPER_LOG_MAX_BYTES || 10 * 1024 * 1024),
    maxLogFiles: Number(env.KEEPER_LOG_MAX_FILES || 3),
    keeperAddress: String(env.KEEPER_BENEFICIARY_ADDRESS || ZERO_ADDRESS).trim() || ZERO_ADDRESS,
    // A static ETH price is only honoured as an explicit offline override (KEEPER_ALLOW_STATIC_ETH_PRICE=1);
    // otherwise the live Chainlink ETH/USD feed is read every cycle and a stale/unreadable feed fails closed.
    ethPriceUsdWad:
      env.KEEPER_ALLOW_STATIC_ETH_PRICE === "1" && env.KEEPER_ETH_PRICE_USD
        ? parseDecimalToBigInt(env.KEEPER_ETH_PRICE_USD, 18)
        : null,
    ethUsdFeed: String(env.KEEPER_ETH_USD_FEED || CHAINLINK_ETH_USD_MAINNET).trim().toLowerCase(),
    baseEthUsdFeed: String(env.KEEPER_BASE_ETH_USD_FEED || CHAINLINK_ETH_USD_BASE).trim().toLowerCase(),
    ethUsdMaxAgeS: Number(env.KEEPER_ETH_USD_MAX_AGE_S || DEFAULT_ETH_USD_MAX_AGE_S),
    maxRollingGasUsd: env.KEEPER_MAX_ROLLING_GAS_USD || "5.00",
    breakerWindowS: Number(env.KEEPER_BREAKER_WINDOW_S || 3600),
    maxConsecutiveReverts: Number(env.KEEPER_MAX_CONSECUTIVE_REVERTS || 3),
    ethRpcUrls: parseUrlList(env.KEEPER_ETH_RPC_URLS || env.KEEPER_ETH_RPC_URL),
    baseRpcUrls: parseUrlList(env.KEEPER_BASE_RPC_URLS || env.KEEPER_BASE_RPC_URL),
    ethWsUrls,
    baseWsUrls,
    pegKeeper: {
      enabled: env.KEEPER_ENABLE_PEGKEEPER !== "0",
      minProfitUsdWad: parseDecimalToBigInt(env.KEEPER_PEG_MIN_PROFIT_USD || "2.00", 18),
      maxBaseFeeWei: parseDecimalToBigInt(env.KEEPER_ETH_MAX_GAS_GWEI || "50", 9),
      priorityFeeWei: parseDecimalToBigInt(env.KEEPER_ETH_PRIORITY_GWEI || "0.1", 9),
      maxPriorityFeeWei: parseDecimalToBigInt(env.KEEPER_ETH_MAX_PRIORITY_GWEI || "2", 9),
      // W69 round 2: the same validator (and lowercase normal form) as the signer's call policy
      pools: parsePegKeeperPools(env.KEEPER_PEGKEEPER_POOLS_JSON, { source: "KEEPER_PEGKEEPER_POOLS_JSON" }),
    },
    sky: {
      enabled: env.KEEPER_ENABLE_SKY !== "0",
      minProfitUsdWad: parseDecimalToBigInt(env.KEEPER_SKY_MIN_PROFIT_USD || "5.00", 18),
      maxBaseFeeWei: parseDecimalToBigInt(env.KEEPER_ETH_MAX_GAS_GWEI || "50", 9),
      priorityFeeWei: parseDecimalToBigInt(env.KEEPER_ETH_PRIORITY_GWEI || "0.1", 9),
      maxPriorityFeeWei: parseDecimalToBigInt(env.KEEPER_ETH_MAX_PRIORITY_GWEI || "2", 9),
      dogAddress: String(env.KEEPER_SKY_DOG_ADDRESS || "").trim() || null,
      vatAddress: String(env.KEEPER_SKY_VAT_ADDRESS || "").trim() || null,
      spotterAddress: String(env.KEEPER_SKY_SPOTTER_ADDRESS || "").trim() || null,
      vaults: parseJsonEnv(env.KEEPER_SKY_VAULTS_JSON, [], "KEEPER_SKY_VAULTS_JSON"),
      auctions: parseJsonEnv(env.KEEPER_SKY_AUCTIONS_JSON, [], "KEEPER_SKY_AUCTIONS_JSON"),
      // R-027: per-cycle Clipper.list() discovery on the configured clippers; Dog.ilks(ilk).clip is checked for these ilks.
      clippers: env.KEEPER_ENABLE_SKY !== "0" ? skyConfiguredClippers(env) : new Map(),
      // W69: the clipper rows' ilks are always checked (Dog.ilks(ilk).clip); KEEPER_SKY_ILKS adds more
      discoveryIlks: [...new Set([
        ...String(env.KEEPER_SKY_ILKS || "").split(",").map((x) => x.trim()).filter(Boolean),
        ...(env.KEEPER_ENABLE_SKY !== "0" ? parseSkyClippers(env.KEEPER_SKY_CLIPPERS_JSON).map((r) => r.ilk) : []),
      ])],
      maxDiscoveredAuctions: Math.min(Math.max(Math.floor(Number(env.KEEPER_SKY_MAX_DISCOVERED_AUCTIONS || 64)) || 64, 1), SKY_DISCOVERY_MAX_AUCTIONS),
    },
    avantis: {
      enabled: env.KEEPER_ENABLE_AVANTIS !== "0",
      minProfitUsdWad: parseDecimalToBigInt(env.KEEPER_AVANTIS_MIN_PROFIT_USD || "0.25", 18),
      maxOracleAgeS: Number(env.KEEPER_AVANTIS_MAX_ORACLE_AGE_S || 15),
      maxL2BaseFeeWei: parseDecimalToBigInt(env.KEEPER_BASE_MAX_GAS_GWEI || "1.0", 9),
      l2PriorityFeeWei: parseDecimalToBigInt(env.KEEPER_BASE_PRIORITY_GWEI || "0.001", 9),
      maxL2PriorityFeeWei: parseDecimalToBigInt(env.KEEPER_BASE_MAX_PRIORITY_GWEI || "0.05", 9),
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

/**
 * R-027 Sky part: configured auctions plus this cycle's read-only discovery on the configured clippers (deduped, bounded).
 * Never throws: a discovery failure is logged and the cycle scans the configured auctions only.
 */
async function skyCycleAuctions({ rpc, sky, events, now }) {
  const configured = Array.isArray(sky.auctions) ? sky.auctions : [];
  if (!(sky.clippers?.size > 0)) return { auctions: configured, summary: null };
  const ts = () => new Date(now()).toISOString();
  let d;
  try {
    const ilks = [...sky.discoveryIlks, ...sky.vaults.map((v) => v?.ilk), ...configured.map((a) => a?.ilk)].filter((x) => typeof x === "string" && x);
    d = await discoverSkyAuctions(rpc, { dogAddress: sky.dogAddress, ilks, configuredClippers: sky.clippers, maxAuctions: sky.maxDiscoveredAuctions });
  } catch (err) {
    events.push({ ts: ts(), level: "warn", event: "sky_discovery_error", error: errText(err, 180) });
    return { auctions: configured, summary: { ok: false, discovered: 0 } };
  }
  for (const s of d.skipped) events.push({ ts: ts(), level: "warn", event: "sky_clipper_not_configured", ilk: s.ilk, clipper: s.clipper });
  for (const e of d.errors) events.push({ ts: ts(), level: "warn", event: "sky_discovery_error", clipper: e.clipper, error: e.error });
  const seen = new Set();
  const auctions = [];
  for (const a of [...configured, ...d.auctions]) {
    let key;
    try {
      key = `${String(a.clipper).toLowerCase()}|${BigInt(a.auctionId)}`;
    } catch {
      key = `bad|${auctions.length}`; // left for the scanner to reject exactly as before
    }
    if (seen.has(key)) continue;
    seen.add(key);
    auctions.push(a);
  }
  const summary = { ok: true, clippersListed: d.clippersListed, discovered: d.auctions.length, truncated: d.truncated, notConfigured: d.skipped.length, errors: d.errors.length };
  return { auctions, summary };
}

/**
 * Return check of a poke+bark plan (Multicall3.aggregate3 [poke, bark]): exactly two results, both succeeded, the poke
 * returned nothing and the bark returned one word, a non-zero auction id (an address without code returns nothing).
 */
function pokeBarkReturn(ret) {
  let res;
  try {
    res = decodeAggregate3(ret, { maxResults: 2 });
  } catch {
    return "NO_AGGREGATE3_RETURN";
  }
  if (res.length !== 2 || !res[0].success || !res[1].success) return "POKE_BARK_RESULT_SHAPE";
  if (res[0].returnData !== "0x") return "UNEXPECTED_POKE_RETURN_DATA";
  if (!/^0x[0-9a-fA-F]{64}$/.test(res[1].returnData)) return "NO_AUCTION_ID";
  return BigInt(res[1].returnData) > 0n ? null : "ZERO_AUCTION_ID";
}

/**
 * EARN-2 / R-072 fix 3: a SIMULATED_READY bark the scanner found unsafe only after Spotter.poke(ilk) becomes one
 * Multicall3.aggregate3 tx [poke(configured Spotter), bark(plan's own calldata)] -- poke first. A poke target that is not
 * the configured Spotter drops the plan. The signer's call policy still decides: (Multicall3, aggregate3) must be an
 * owner KEEPER_ALLOWED_CALLS_JSON row, else the session refuses it (CALL_NOT_ALLOWLISTED). Other plans are unchanged.
 */
export function applySkyPokeBark({ plans = [], keepers, spotterAddress, multicallAddress = MULTICALL3_ADDRESS }) {
  const spotter = isValidAddress(spotterAddress) ? spotterAddress.toLowerCase() : null;
  const needs = new Map();
  for (const o of keepers?.sky_bark_redo?.opportunities ?? []) {
    if (o?.keeper === "sky_dog_bark" && o.pokeRequired === true) needs.set(`sky_dog_bark:${o.ilk}:${String(o.urn).toLowerCase()}`, o);
  }
  const out = [];
  const skipped = [];
  for (const p of plans) {
    const o = p?.source === "sky_dog_bark" ? needs.get(p.id) : undefined;
    if (!o) {
      out.push(p);
    } else if (!spotter || String(o.spotterAddress).toLowerCase() !== spotter) {
      skipped.push({ id: p.id, reason: "POKE_TARGET_NOT_CONFIGURED_SPOTTER" });
    } else {
      out.push({ ...p, to: multicallAddress.toLowerCase(), data: encodeSkyPokeBark({ spotter, dog: p.to, ilk: o.ilkBytes32, barkData: p.data }), pokeSpotter: spotter, barkTarget: p.to, checkReturn: pokeBarkReturn });
    }
  }
  return { plans: out, skipped };
}

/**
 * W69 PR 3 round 2: the Aave v3 forwarding boundary. Lookup + record in the durable handoff journal FIRST (R6), then
 * ONE live.execute call with only the admitted plans and the existing call's scan / price context (no keeper plans; no
 * call at all when nothing is admitted or that context is missing). Returns the status block (closed-form fields only,
 * R4: no provider text); never throws.
 */
export async function handOverAaveV3Plans({ live, plans, args, journal, onError = () => {} }) {
  const admitted = journal && typeof journal.admit === "function" ? journal.admit(plans) : { forward: [], refused: plans.map((p) => ({ id: p?.id, chainId: p?.chainId, kind: p?.kind, outcome: "SKIPPED", reason: "AAVE_HANDOFF_JOURNAL_UNREADABLE" })), compactionFailed: false };
  let res = { planned: 0, broadcast: 0, skipped: 0, results: [] };
  if (admitted.forward.length && args) {
    try {
      res = await live.execute({ ...args, keepers: {}, cascadePlans: admitted.forward });
    } catch {
      res = { error: true, planned: 0, broadcast: 0, results: [] };
      onError();
    }
  } else if (admitted.forward.length) {
    // the existing call failed before its scan context was read: the admitted plans are recorded and not handed over
    // (at-most-once: never retried under the same id)
    res = { planned: 0, broadcast: 0, skipped: admitted.forward.length, results: admitted.forward.map((p) => ({ id: p.id, chainId: p.chainId, kind: p.kind, outcome: "SKIPPED", reason: "AAVE_LIVE_CONTEXT_MISSING" })) };
  }
  const out = aaveHandoffStatus(res);
  const refused = aaveHandoffStatus({ results: admitted.refused }).results;
  return {
    offered: plans.length, handedOver: args ? admitted.forward.length : 0, refused: refused.length,
    ...(admitted.compactionFailed ? { journalCompactionFailed: true } : {}),
    ...out, results: [...out.results, ...refused],
  };
}

export async function runKeeperCycle({
  config,
  breaker = null,
  ethRpc = null,
  baseRpc = null,
  broadcastFn = null,
  accelerator = null,
  pgaAdvisoryPath = null,
  now = () => Date.now(),
  monotonicNow = null, // ms; the RPC clients' head-evidence clock (default performance.now())
  fsImpl = fs,
  live = null,
  soakMetrics = KEEPER_SOAK_METRICS,
  cascade = null,
  backrunMultihop = null,
  aaveV3Discovery = null, // W69: read-only Aave v3 borrower health feed (aave_v3_borrower_scan.mjs); status only
  aaveV3Journal = null, // W69 PR 3 r2: the Aave handoff journal (default: opened on config.stateDir when a plan is to be handed over)
  compoundV3Discovery = null, // W69: read-only Compound v3 (Comet) borrower health feed (compound_v3_borrower_scan.mjs)
} = {}) {
  const startedMs = now();
  const soakStartNs = process.hrtime.bigint();
  let liveEthPriceUsdWad = null;
  let liveExecution = null;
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
  let pgaAdvisorySummary = null;
  let ethUsdOracleSummary = null;
  let o1Latency = null;
  // review r6 P1-2: chains whose cycle scan the monotonic anchor ALONE refused (chain id -> { reason, sinceMs, ... })
  const anchorBlocked = {};
  let cascadeOverdrive = null;
  let cascadeRevertBudgetWei = null;
  let backrunOverdrive = null;
  let overdriveRanking = null;
  let aaveV3P = null;
  let aaveLiveArgs = null; // the existing call's scan / price context, reused by the separate Aave call
  let aaveV3Handoff = null;
  let compoundV3P = null;
  let compoundV3Handoff = null;

  if (!breakerStatus.ok) {
    events.push({
      ts: new Date(now()).toISOString(),
      level: "warn",
      event: "cycle_halted",
      reason: redactUrl(breakerStatus.reason),
    });
  } else {
    const resolvedAdvisoryPath = pgaAdvisoryPath ?? config.pgaAdvisoryPath ?? null;
    let ethPriorityFeeWei = config.pegKeeper.priorityFeeWei;
    let skyPriorityFeeWei = config.sky.priorityFeeWei;
    let basePriorityFeeWei = config.avantis.l2PriorityFeeWei;
    if (resolvedAdvisoryPath) {
      const ethAdv = readPgaFeeAdvisory({ filePath: resolvedAdvisoryPath, chainId: ETH_L1_CHAIN_ID, nowMs: startedMs, fsImpl });
      const baseAdv = readPgaFeeAdvisory({ filePath: resolvedAdvisoryPath, chainId: Number(BASE_CHAIN_ID), nowMs: startedMs, fsImpl });
      if (ethAdv.ok && !ethAdv.gasWar && ethAdv.maxPriorityFeePerGasWei !== null && ethAdv.maxPriorityFeePerGasWei <= config.pegKeeper.maxPriorityFeeWei) {
        ethPriorityFeeWei = ethAdv.maxPriorityFeePerGasWei;
      }
      if (ethAdv.ok && !ethAdv.gasWar && ethAdv.maxPriorityFeePerGasWei !== null && ethAdv.maxPriorityFeePerGasWei <= config.sky.maxPriorityFeeWei) {
        skyPriorityFeeWei = ethAdv.maxPriorityFeePerGasWei;
      }
      if (baseAdv.ok && !baseAdv.gasWar && baseAdv.maxPriorityFeePerGasWei !== null && baseAdv.maxPriorityFeePerGasWei <= config.avantis.maxL2PriorityFeeWei) {
        basePriorityFeeWei = baseAdv.maxPriorityFeePerGasWei;
      }
      pgaAdvisorySummary = {
        schema: PGA_ADVISORY_SCHEMA,
        ethereum: {
          ok: ethAdv.ok,
          reason: ethAdv.reason,
          gasWar: ethAdv.gasWar ?? false,
          appliedPriorityFeeWei: ethPriorityFeeWei,
        },
        base: {
          ok: baseAdv.ok,
          reason: baseAdv.reason,
          gasWar: baseAdv.gasWar ?? false,
          appliedPriorityFeeWei: basePriorityFeeWei,
        },
      };
    }

    const resolvedEthRpc =
      ethRpc ||
      (config.ethRpcUrls.length > 0
        ? makeFailoverEvmRpc(config.ethRpcUrls, {
            expectedChainId: ETH_L1_CHAIN_ID,
            now, // the cycle's clock also governs the routing retry timers
            ...(monotonicNow ? { monotonicNow } : {}),
            onSwitch: (sw) =>
              events.push({ ts: new Date(now()).toISOString(), level: "warn", event: "eth_rpc_failover", ...sw }),
          })
        : null);

    const resolvedBaseRpc =
      baseRpc ||
      (config.baseRpcUrls.length > 0
        ? makeFailoverEvmRpc(config.baseRpcUrls, {
            expectedChainId: BASE_CHAIN_ID,
            now,
            ...(monotonicNow ? { monotonicNow } : {}),
            onSwitch: (sw) =>
              events.push({ ts: new Date(now()).toISOString(), level: "warn", event: "base_rpc_failover", ...sw }),
          })
        : null);

    // Wave 58: live ETH/USD per cycle (never a static $3,000). Review r3: ONE scan per chain per cycle (one endpoint,
    // one block hash, its chain id verified in the same round trip as its head). The ETH/USD read is a batch OF that
    // scan (attested in-batch), its age is measured against that block's timestamp, and the scanners of that chain
    // read and simulate on that same scan: a price never comes from another endpoint, block or chain than the state it
    // prices. Ethereum keepers use the L1 feed, Avantis the Base feed (no L1 fallback: another chain's block).
    // Unreadable / stale -> those keepers fail closed this cycle.
    const nowS = Math.floor(now() / 1000);
    const openCycleScan = (rpc, chainId) => {
      if (!rpc) return null;
      // an injected client of this module must be bound to this chain (one built without its chain is never used)
      const p = "expectedChainId" in rpc && (rpc.expectedChainId === null || BigInt(rpc.expectedChainId) !== BigInt(chainId))
        ? Promise.reject(new Error(`RPC_CHAIN_UNBOUND: the injected client is bound to chain ${rpc.expectedChainId ?? "none"}, this scan is for chain ${chainId}`))
        // armed (W69 keepers trust): the scan block is the highest one 2 distinct scan providers both have, so honest
        // providers a block apart can both confirm it and the state read at it (see openKeeperLive confirmScanState)
        : openScan(rpc, { expectedChainId: chainId, nowS, maxHeadAgeS: DEFAULT_SCAN_MAX_HEAD_AGE_S, requireBaseFee: false, ...(live ? { commonHead: true } : {}) });
      p.catch(() => {}); // awaited by the oracle read and by every scan task of the chain
      return p;
    };
    const ethScanP = openCycleScan(resolvedEthRpc, ETH_L1_CHAIN_ID);
    const baseScanP = openCycleScan(resolvedBaseRpc, BASE_CHAIN_ID);
    // W69: a function backrun / multi-hop source starts NOW with this cycle's scans, so its reads (one batch pinned to
    // the scan block, multihop_live_source.mjs) run alongside the ETH/USD read and the keeper scans: 0 sequential round
    // trips on the scan path. Awaited (and its failure handled) at the planning step below, exactly as before.
    const backrunSrcP = typeof backrunMultihop === "function"
      ? Promise.resolve().then(() => backrunMultihop({ nowMs: startedMs, scans: new Map([[Number(ETH_L1_CHAIN_ID), ethScanP], [Number(BASE_CHAIN_ID), baseScanP]]) }))
      : null;
    backrunSrcP?.catch(() => {});
    // W69: Aave v3 discovery runs alongside the scans (its own 2-provider pin + one multicall round per provider); its
    // candidates are a disarmed target list recorded in the status file, never a signer plan
    aaveV3P = typeof aaveV3Discovery === "function" ? Promise.resolve().then(() => aaveV3Discovery({ nowMs: startedMs })) : null;
    aaveV3P?.catch(() => {});
    // W69: Compound v3 discovery (its own 2-provider pin, health and verify rounds). #847 r2 (Codex blocker 4): with a
    // live session it starts only once the existing live.execute call has STARTED (releaseCompound, below), so none of
    // its work runs ahead of that call; without one, it starts now
    let releaseCompound = () => {};
    const compoundGate = live ? new Promise((r) => { releaseCompound = r; }) : Promise.resolve();
    compoundV3P = typeof compoundV3Discovery === "function" ? compoundGate.then(() => compoundV3Discovery({ nowMs: startedMs })) : null;
    compoundV3P?.catch(() => {});
    const settledScan = async (p) => {
      if (!p) return null;
      try {
        return await p;
      } catch {
        return null;
      }
    };
    const staticPrice = config.ethPriceUsdWad !== null && config.ethPriceUsdWad !== undefined && config.ethPriceUsdWad > 0n;
    const readCycleOracle = async (scanP, feed, source, noRpcReason) => {
      if (!scanP) return { ok: false, reason: noRpcReason, priceUsdWad: null };
      const scan = await settledScan(scanP);
      if (!scan) return { ok: false, reason: "ORACLE_READ_FAILED", priceUsdWad: null, source };
      return { ...(await readChainlinkEthUsd(scan, { feed, maxAgeS: config.ethUsdMaxAgeS })), source };
    };
    let ethOracle;
    let baseOracle;
    if (staticPrice) {
      ethOracle = { ok: true, reason: null, priceUsdWad: config.ethPriceUsdWad, source: "STATIC_OVERRIDE" };
      baseOracle = ethOracle;
    } else {
      [ethOracle, baseOracle] = await Promise.all([
        readCycleOracle(ethScanP, config.ethUsdFeed, "CHAINLINK_L1", "NO_ETH_RPC"),
        readCycleOracle(baseScanP, config.baseEthUsdFeed, "CHAINLINK_BASE", "NO_BASE_RPC"),
      ]);
    }
    // review r6 P1-2: an anchor-only refusal is never silent (status headEvidence.anchorBlocked, unhealthy, frozen
    // heartbeat_ms: see the status document below)
    // (after the oracle reads: both scans have settled by now, nothing on the hot path waits for this)
    for (const [cid, p] of [[ETH_L1_CHAIN_ID, ethScanP], [BASE_CHAIN_ID, baseScanP]]) {
      const blocked = (await settledScan(p))?.anchorBlocked;
      if (blocked && typeof blocked === "object") {
        const sinceMs = Number.isFinite(blocked.sinceMs) ? blocked.sinceMs : Math.floor(now());
        anchorBlocked[String(cid)] = {
          reason: String(blocked.reason ?? "ANCHOR").slice(0, 48),
          sinceMs,
          sinceUtc: new Date(sinceMs).toISOString(),
          leadS: Number.isFinite(blocked.leadS) ? Math.round(blocked.leadS * 1_000) / 1_000 : null,
          ageS: Number.isFinite(blocked.ageS) ? Math.round(blocked.ageS * 1_000) / 1_000 : null,
        };
      }
    }
    // the block a scanner must be on for the price to apply (null: an operator's static override, not a read)
    const ethPriceBlockHash = ethOracle.ok && !staticPrice ? ethOracle.blockHash : null;
    const basePriceBlockHash = baseOracle.ok && !staticPrice ? baseOracle.blockHash : null;
    const ethPriceUsdWad = ethOracle.ok ? ethOracle.priceUsdWad : null;
    liveEthPriceUsdWad = ethPriceUsdWad;
    const basePriceUsdWad = baseOracle.ok ? baseOracle.priceUsdWad : null;
    ethUsdOracleSummary = {
      ethereum: { ok: ethOracle.ok, reason: ethOracle.reason ?? null, source: ethOracle.source ?? null, priceUsdWad: ethPriceUsdWad, ageS: ethOracle.ageS ?? null, blockNumber: ethOracle.blockNumber ?? null, blockHash: ethOracle.blockHash ?? null },
      base: { ok: baseOracle.ok, reason: baseOracle.reason ?? null, source: baseOracle.source ?? null, priceUsdWad: basePriceUsdWad, ageS: baseOracle.ageS ?? null, blockNumber: baseOracle.blockNumber ?? null, blockHash: baseOracle.blockHash ?? null },
    };
    const oracleBlocked = (oracle) => ({
      status: "idle_fail_closed",
      reason: `ETH_USD_${oracle.reason || "ORACLE_UNAVAILABLE"}`,
      ready: 0,
      opportunities: [],
    });

    // Run Curve PegKeeperV2, Sky Dog.bark()/Clipper.redo(), and Avantis Base concurrently via Promise.allSettled!
    const hasSkyTargets = config.sky.vaults.length > 0 || config.sky.auctions.length > 0 || (config.sky.clippers?.size ?? 0) > 0;
    const scanTasks = [];
    const scanMs = {}; // W62 B16: monotonic wall time of each fulfilled scan (whole scan, idle or not)
    const timedScan = (key, fn) => {
      const elapsed = startMonotonicTimer();
      return fn().then((value) => {
        scanMs[key] = elapsed();
        return value;
      });
    };

    if (config.pegKeeper.enabled && resolvedEthRpc && config.pegKeeper.pools.length > 0 && ethPriceUsdWad === null) {
      keepers.curve_pegkeeper_v2 = oracleBlocked(ethOracle);
    } else if (config.pegKeeper.enabled && resolvedEthRpc && config.pegKeeper.pools.length > 0) {
      scanTasks.push({
        key: "curve_pegkeeper_v2",
        errorEvent: "pegkeeper_scan_error",
        promise: timedScan("curve_pegkeeper_v2", async () => scanPegKeepersV2({
          rpc: await ethScanP,
          pools: config.pegKeeper.pools,
          ethPriceUsdWad,
          ethPriceBlockHash,
          keeperAddress: config.keeperAddress,
          minProfitUsdWad: config.pegKeeper.minProfitUsdWad,
          maxBaseFeeWei: config.pegKeeper.maxBaseFeeWei,
          priorityFeeWei: ethPriorityFeeWei,
          maxTxGas: KEEPER_SCAN_MAX_TX_GAS,
          gasBufferBps: KEEPER_SCAN_GAS_BUFFER_BPS,
          nowS: () => Math.floor(now() / 1000),
        })),
      });
    } else if (config.pegKeeper.enabled) {
      keepers.curve_pegkeeper_v2 = {
        status: "idle_unconfigured",
        reason: !resolvedEthRpc ? "NO_ETH_RPC" : "NO_PEGKEEPER_POOLS",
        ready: 0,
        opportunities: [],
      };
    }

    if (config.sky.enabled && resolvedEthRpc && hasSkyTargets && ethPriceUsdWad === null) {
      keepers.sky_bark_redo = oracleBlocked(ethOracle);
    } else if (config.sky.enabled && resolvedEthRpc && hasSkyTargets) {
      scanTasks.push({
        key: "sky_bark_redo",
        errorEvent: "sky_scan_error",
        promise: timedScan("sky_bark_redo", async () => {
          const ethScan = await ethScanP;
          const disc = await skyCycleAuctions({ rpc: ethScan, sky: config.sky, events, now });
          const res = await scanSkyBarkRedo({
            rpc: ethScan,
            nowS: () => Math.floor(now() / 1000),
            ethPriceBlockHash,
            dogAddress: config.sky.dogAddress,
            vatAddress: config.sky.vatAddress,
            spotterAddress: config.sky.spotterAddress,
            keeperAddress: config.keeperAddress,
            vaults: config.sky.vaults,
            auctions: disc.auctions,
            ethPriceUsdWad,
            minProfitUsdWad: config.sky.minProfitUsdWad,
            maxBaseFeeWei: config.sky.maxBaseFeeWei,
            priorityFeeWei: skyPriorityFeeWei,
            maxTxGas: KEEPER_SCAN_MAX_TX_GAS,
            gasBufferBps: KEEPER_SCAN_GAS_BUFFER_BPS,
          });
          return { ...res, discovery: disc.summary };
        }),
      });
    } else if (config.sky.enabled) {
      keepers.sky_bark_redo = {
        status: "idle_unconfigured",
        reason: !resolvedEthRpc ? "NO_ETH_RPC" : "NO_SKY_TARGETS",
        ready: 0,
        opportunities: [],
      };
    }

    if (config.avantis.enabled && resolvedBaseRpc && config.avantis.tradingContract && config.avantis.trades.length > 0 && basePriceUsdWad === null) {
      keepers.avantis_base = oracleBlocked(baseOracle);
    } else if (config.avantis.enabled && resolvedBaseRpc && config.avantis.tradingContract && config.avantis.trades.length > 0) {
      scanTasks.push({
        key: "avantis_base",
        errorEvent: "avantis_scan_error",
        promise: timedScan("avantis_base", async () => scanAvantisBase({
          rpc: await baseScanP,
          ethPriceBlockHash: basePriceBlockHash,
          tradingContract: config.avantis.tradingContract,
          keeperAddress: config.keeperAddress,
          trades: config.avantis.trades,
          oracleQuotes: config.avantis.oracleQuotes,
          ethPriceUsdWad: basePriceUsdWad,
          expectedChainId: BASE_CHAIN_ID,
          maxOracleAgeS: config.avantis.maxOracleAgeS,
          minProfitUsdWad: config.avantis.minProfitUsdWad,
          maxL2BaseFeeWei: config.avantis.maxL2BaseFeeWei,
          l2PriorityFeeWei: basePriorityFeeWei,
          nowS: () => Math.floor(now() / 1000),
        })),
      });
    } else if (config.avantis.enabled) {
      keepers.avantis_base = {
        status: "idle_unconfigured",
        reason: !resolvedBaseRpc ? "NO_BASE_RPC" : !config.avantis.tradingContract ? "NO_AVANTIS_CONTRACT" : "NO_AVANTIS_TRADES",
        ready: 0,
        opportunities: [],
      };
    }

    if (scanTasks.length > 0) {
      const settled = await Promise.allSettled(scanTasks.map((t) => t.promise));
      for (let i = 0; i < scanTasks.length; i++) {
        const task = scanTasks[i];
        const outcome = settled[i];
        if (outcome.status === "fulfilled") {
          keepers[task.key] = { status: "ok", ...outcome.value };
          if (typeof scanMs[task.key] === "number") {
            // W62 B16: did this scan carry at least one candidate through eth_call + eth_estimateGas?
            const opps = Array.isArray(outcome.value?.opportunities) ? outcome.value.opportunities : [];
            scanMs[task.key] = { ms: scanMs[task.key], simulated: opps.some((o) => o?.simulated === true) };
          }
        } else {
          const msg = errText(outcome.reason, 180);
          keepers[task.key] = { status: "error", error: msg, ready: 0, opportunities: [] };
          events.push({ ts: new Date(now()).toISOString(), level: "error", event: task.errorEvent, error: msg });
        }
      }
    }

    // Run every SIMULATED_READY opportunity through the Wave 41-C next-gen router planner
    // (mandatory revm pre-gate + Base 200ms Flashblocks / L1 4-builder private fan-out)
    // AND the hard disarmed broadcast guard.
    const cycleNowMs = Math.max(1, Math.floor(now()));
    for (const [keeperName, kRes] of Object.entries(keepers)) {
      const targetChain = keeperName === "avantis_base" ? "base" : "ethereum";
      for (const opp of kRes.opportunities || []) {
        if (opp?.executable) {
          // Wave 58: the pre-trade gate only receives evidence this cycle actually produced (the scanner's eth_call +
          // eth_estimateGas at the scanned block, the live ETH/USD oracle and the on-chain bounty). No hardcoded
          // `simReverted: false`, no static $3,000 ETH, no invented block numbers or out amounts.
          const ethUsdWad = targetChain === "base" ? basePriceUsdWad : ethPriceUsdWad;
          const evidence = keeperSimulationEvidence(opp, kRes, { ethUsdWad, chain: targetChain });
          if (!evidence.ok) {
            nextgenRoutingPlans.push({
              keeper: keeperName,
              opportunityId: opp?.poolId || opp?.tradeId || opp?.urn || opp?.auctionId || null,
              chain: targetChain,
              chainId: null,
              accepted: false,
              inclusionPath: "NONE",
              status: `REJECTED_${evidence.reason}`,
              revmGateVerified: false,
              publicMempoolAllowed: false,
              reasons: [evidence.reason],
            });
          } else {
          const routerPlan = planKeeperBundleWithNextgenRouter({
            chain: targetChain,
            opportunityKind: "keeper",
            expectedNetProfitWei: evidence.expectedNetWei,
            estimatedGasUnits: evidence.gasUnits,
            revm: {
              simEngine: "local_eth_call",
              simReverted: false, // the scanner's eth_call at `simStateBlock` returned without revert
              simulatedGasUsed: evidence.gasUnits,
              gasSafetyCeiling: evidence.gasUnits * 2n,
              gasPriceWei: evidence.gasPriceWei,
              grossProfitWei: evidence.grossWei,
              expectedOutAmount: evidence.grossWei,
              simulatedOutAmount: evidence.grossWei,
              minOutAmount: evidence.grossWei,
              simStateBlock: evidence.blockNumber,
              headBlock: evidence.blockNumber,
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
          }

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

    // W68: optional overdrive cascade (Aave V3 / Compound V3 / Sky Clipper) sized, packed and bid per cycle. Planning
    // never throws into the cycle: a bad source or candidate is reported and vetoed (fail closed).
    if (cascade) {
      try {
        const src = typeof cascade === "function" ? await cascade({ nowMs: startedMs }) : cascade;
        if (src) {
          // the runner's own settings win; a source may only tighten planning knobs, never enable signer forwarding
          const settings = {
            ...keeperCascadeSettings({}),
            ...(src.settings && typeof src.settings === "object" ? src.settings : {}),
            ...(config.cascade ?? {}),
            liveForwarding: config.cascade?.liveForwarding === true,
          };
          cascadeOverdrive = planKeeperCascadeOverdrive({ ...src, settings });
          if (typeof src.revertBudgetRemainingWei === "bigint" && src.revertBudgetRemainingWei >= 0n) cascadeRevertBudgetWei = src.revertBudgetRemainingWei;
        }
      } catch (err) {
        cascadeOverdrive = { schema: CASCADE_OVERDRIVE_SCHEMA, error: errText(err, 200), entries: [], signerPlans: [] };
        events.push({ ts: new Date(now()).toISOString(), level: "error", event: "cascade_overdrive_error", error: errText(err, 180) });
      }
    }

    // W68: optional legal backrun ([targetTx, ourTx]) + 2/3/4-hop flashloan arb + adaptive builder bid (PR #710 engine).
    // Same contract as the cascade: planning never throws into the cycle, and a source can never enable forwarding.
    let sharedRevertBudgetWei = null;
    if (backrunMultihop) {
      // A shadow-only planner (KEEPER_BACKRUN_MULTIHOP_LIVE_PLANS=0) can never affect live execution: nothing its
      // source says or fails to say, budget included, reaches the cascade's live plans.
      const backrunLive = config.backrunMultihop?.liveForwarding === true;
      try {
        // A source that THROWS has supplied no budget: its plans are not forwarded, and the cascade proceeds under its
        // own revertBudgetRemainingWei and the persisted breaker (a flaky feed never starves live liquidations).
        const src = backrunSrcP ? await backrunSrcP : backrunMultihop;
        if (src) {
          if (backrunLive) {
            // The source has answered: until its budget has been read the shared budget is 0, so a MALFORMED explicit
            // budget fails closed for this cycle's merged plans instead of reading as "no limit". The tighter of every
            // supplied budget (backrun shared / auction budget and the cascade's own) binds the merge, whichever
            // planner produced plans; it is read before planning so a later planner refusal keeps it.
            sharedRevertBudgetWei = 0n;
            sharedRevertBudgetWei = sharedRevertBudgetOf(src);
          }
          const brSettings = { ...keeperBackrunMultihopSettings({}), ...(config.backrunMultihop ?? {}), liveForwarding: backrunLive };
          backrunOverdrive = planKeeperBackrunMultihopOverdrive(src, brSettings);
          if (src.liveInputs && typeof src.liveInputs === "object") backrunOverdrive.liveInputs = src.liveInputs;
        }
      } catch (err) {
        backrunOverdrive = { schema: BACKRUN_MULTIHOP_SCHEMA, error: `${refusalCode(err)}: ${errText(err, 160)}`, accepted: [], rejected: [], signerPlans: [] };
        events.push({ ts: new Date(now()).toISOString(), level: "error", event: "backrun_multihop_error", error: errText(err, 180) });
      }
    }

    // Armed only: the live session re-simulates, caps, signs, journals and privately submits the best plan.
    if (live) {
      try {
        const cascadeFwd = cascadeOverdrive?.liveForwarding === true ? cascadeOverdrive.signerPlans : [];
        // The armed session's forwarding gate (signer cost cap <= plan cap, no-data-fee chain) is asked before the
        // ranking, so a plan the signer boundary refuses neither spends the shared budget nor outranks a cascade plan.
        const backrunAccepted = [];
        if (backrunOverdrive?.liveForwarding === true) {
          const gateRefused = [];
          for (const a of backrunOverdrive.accepted.filter((x) => x.forwardable)) {
            const why = typeof live.overdrivePlanRefusal === "function" ? live.overdrivePlanRefusal(a.signerPlan) : null;
            if (why) gateRefused.push({ id: a.signerPlan.id, reason: String(why).slice(0, 64) });
            else backrunAccepted.push(a);
          }
          backrunOverdrive.signerGateRefused = gateRefused;
        }
        const backrunFwd = backrunAccepted.map((a) => a.signerPlan);
        let cascadePlans = cascadeFwd;
        // Each chain's cycle scan, as the armed boundary reads it: the head block the keeper scanners priced at, or a
        // FAILED scan ({ failed }: it threw, or its head was refused as not fresh), which refuses every plan of that
        // chain (SCAN_FAILED) and is never read as "not scanned". A chain with no scan configured has no entry.
        // Round 2 P1-1: read BEFORE the ranking (both scans have settled by now: 0 added round trips), so a plan the gate
        // will refuse SCAN_FAILED never spends the shared revert budget ahead of another chain's live plan.
        const scanHeads = new Map();
        const [ethStatus, baseStatus] = await Promise.all([cycleScanStatus(ethScanP), cycleScanStatus(baseScanP)]);
        if (ethStatus !== undefined) scanHeads.set(Number(ETH_L1_CHAIN_ID), ethStatus);
        if (baseStatus !== undefined) scanHeads.set(Number(BASE_CHAIN_ID), baseStatus);
        // A shared budget supplied by a live-forwarding backrun source binds whichever planner produced plans: cascade
        // plans are ranked under it even when the backrun planner forwards nothing (budget exhausted, no edge, refusal).
        if (backrunFwd.length || (sharedRevertBudgetWei !== null && cascadeFwd.length)) {
          // both planners compete on one exact-BigInt ranking under the shared revert budget
          const cascadeEntry = new Map((cascadeOverdrive?.entries ?? []).map((e) => [`cascade:${e.id}`, e]));
          let budget = sharedRevertBudgetWei;
          if (cascadeRevertBudgetWei !== null && (budget === null || cascadeRevertBudgetWei < budget)) budget = cascadeRevertBudgetWei;
          overdriveRanking = rankKeeperOverdrivePlans({
            candidates: [
              // cascade plans score on their already-capped expectedProfitWei (never the uncapped planner net)
              ...cascadeFwd.map((p) => {
                const e = cascadeEntry.get(p.id);
                return { plan: p, netProfitWei: p.expectedProfitWei, gasUnits: e?.gasUnits, worstCaseTxCostWei: e?.worstCaseTxCostWei ?? null };
              }),
              // charged the signer-boundary worst case (planner quote or what the signer could sign, L1 fee included)
              ...backrunAccepted.map((a) => ({ plan: a.signerPlan, netProfitWei: a.netProfitWei, gasUnits: a.gasUnits, worstCaseTxCostWei: a.worstCaseTxCostWei })),
            ],
            revertBudgetRemainingWei: budget,
            scanHeads,
          });
          cascadePlans = overdriveRanking.plans;
        }
        // W68 scan price trust: the hash of every scan block, and the block the ETH/USD price was read at (the armed
        // boundary proves it canonical before the price prices a plan or the breaker); STATIC: an operator override
        const scanBlocks = new Map();
        const scanBatches = new Map();
        for (const [cid, p] of [[ETH_L1_CHAIN_ID, ethScanP], [BASE_CHAIN_ID, baseScanP]]) {
          const s = await settledScan(p);
          const blk = s?.block;
          if (typeof blk?.number === "bigint" && typeof blk.hash === "string") {
            scanBlocks.set(Number(cid), { number: blk.number, hash: blk.hash, ...(typeof blk.baseFeePerGas === "bigint" ? { baseFeePerGas: blk.baseFeePerGas } : {}) });
          }
          if (Array.isArray(s?.pinnedReads) && s.pinnedReads.length > 0) scanBatches.set(Number(cid), s.pinnedReads);
        }
        const ethPriceAt = staticPrice ? "STATIC" : ethOracle.ok ? { number: ethOracle.blockNumber, hash: ethOracle.blockHash } : null;
        // round 2 F2: the Base feed too (read on Base's own scan): a session that arms Base but not chain 1 proves its
        // ETH/USD on 8453's signer URLs; the armed session picks the feed of a chain it probes (chain 1 first)
        const basePriceAt = staticPrice ? "STATIC" : baseOracle.ok ? { number: baseOracle.blockNumber, hash: baseOracle.blockHash } : null;
        aaveLiveArgs = { ethPriceUsdWad: liveEthPriceUsdWad, ethPriceAt, basePriceUsdWad, basePriceAt, scanBlocks, scanBatches, scanHeads };
        const execP = live.execute({ keepers, ethPriceUsdWad: liveEthPriceUsdWad, ethPriceAt, basePriceUsdWad, basePriceAt, scanBlocks, scanBatches, scanHeads, ...(cascadePlans.length ? { cascadePlans } : {}) });
        releaseCompound(); // (#847 r2: the existing call has started; the Compound scan may run while it is awaited)
        liveExecution = await execP;
      } catch (err) {
        liveExecution = { error: errText(err, 200), planned: 0, broadcast: 0, results: [] };
        events.push({ ts: new Date(now()).toISOString(), level: "error", event: "live_execution_error", error: errText(err, 180) });
      }
    }
    releaseCompound(); // (a cycle whose execution call was never made, or threw before starting)

    // W69 PR 3 round 2 (Codex F5 + F4): the Aave v3 scan is never on the existing execution / reconciliation path. The
    // call above happens exactly when it does without Aave (it never awaits the scan); Aave plans (simulated on >= 2
    // providers, bid by the cascade rule, KEEPER_CASCADE_LIVE_PLANS=1 only) go in their OWN live.execute call once the
    // scan has resolved (the cycle awaits it for the status document anyway), with the same scan / price context and
    // no keeper plans. A rejected scan forwards nothing. Every plan passes the durable handoff journal first (R6: lookup,
    // record + fsync, then hand over; AAVE_PLAN_ALREADY_FORWARDED forever after, across restarts).
    if (live && config.cascade?.liveForwarding === true && aaveV3P) {
      const plans = aaveV3LivePlans(await aaveV3P.catch(() => null));
      if (plans.length) aaveV3Handoff = await handOverAaveV3Plans({ live, plans, args: aaveLiveArgs, journal: aaveV3Journal ?? openAaveV3HandoffJournal({ dir: config.stateDir }), onError: () => events.push({ ts: new Date(now()).toISOString(), level: "error", event: "aave_v3_live_execution_error", error: "AAVE_LIVE_EXECUTION_ERROR" }) });
    }
    // W69 Compound v3 (#848 R6 / R7): the same boundary for absorb + buyCollateral plans — never in the existing call,
    // the SAME durable journal (lookup, record + fsync, then hand over; at most once across cycles and restarts), then
    // their OWN live.execute call after the Aave one, with the same scan / price context
    if (live && config.cascade?.liveForwarding === true && compoundV3P) {
      const plans = compoundV3LivePlans(await compoundV3P.catch(() => null));
      if (plans.length) compoundV3Handoff = await handOverAaveV3Plans({ live, plans, args: aaveLiveArgs, journal: aaveV3Journal ?? openAaveV3HandoffJournal({ dir: config.stateDir }), onError: () => events.push({ ts: new Date(now()).toISOString(), level: "error", event: "compound_v3_live_execution_error", error: "COMPOUND_LIVE_EXECUTION_ERROR" }) });
    }

    // W62 B16: observation only, after the money path. Runs every cycle the scan block runs - even when every scan
    // errored or none was configured - so an existing per-chain file is rewritten and its samples age out while the
    // keeper is alive (a dead keeper stops refreshing asOfMs; the O1 reader rejects the file by age). Never throws.
    if (typeof config.o1LatencyDir === "string") {
      o1Latency = recordO1ScanLatency(config.o1LatencyDir, scanMs, Math.floor(now()), fsImpl);
    }
  }

  const totalReady = Object.values(keepers).reduce((sum, k) => sum + (k.ready || 0), 0);
  const keeperStates = Object.entries(keepers);
  soakMetrics.recordCycle({
    latencyMs: elapsedMs(soakStartNs),
    opportunities: totalReady,
    profit: keeperStates.flatMap(([, k]) =>
      (Array.isArray(k.opportunities) ? k.opportunities : []).filter((o) => o?.executable).map((o) => ({ usdWad: o.netProfitUsdWad }))),
    rpcOk: keeperStates.some(([, k]) => k.status === "error") ? false : keeperStates.some(([, k]) => k.status === "ok") ? true : null,
    errors: keeperStates.filter(([, k]) => k.status === "error").map(([key]) => `${key}_error`),
  });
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
  // Review r6 P1-2: while the monotonic anchor ALONE refuses a chain's head, the keeper is not healthy and says so:
  // headEvidence.anchorBlocked names the chain(s) and since when, `healthy` is false, and `heartbeat_ms` (the stamp
  // deploy/fleet_supervisor's deadman reads first) stays at the moment the block began. Past the supervisor's
  // heartbeatStaleMs the deadman stops and restarts the keeper; the anchor is process memory, so the restart clears
  // it. A short block (under heartbeatStaleMs) restarts nothing.
  const aaveV3Status = aaveV3P ? await aaveV3P.catch((e) => ({ schema: AAVE_V3_SCAN_SCHEMA, error: errText(e, 200), chains: [] })) : null;
  // R7 / R8 (#847 hardening): a rejected Compound scan is a closed code in the status file (never its message), the cycle goes on
  const compoundV3Status = compoundV3P ? await compoundV3P.catch(() => compoundV3StatusDoc({ status: "SCAN_ERROR" })) : null;
  const anchorBlockedChains = Object.keys(anchorBlocked);
  const anchorBlockedSinceMs = anchorBlockedChains.length ? Math.min(...anchorBlockedChains.map((c) => anchorBlocked[c].sinceMs)) : null;
  const statusDoc = jsonSafe({
    schema: SCHEMA,
    // W69: the one EVM mode vocabulary (evm_status_mode.mjs) the hidden_edges / oracle_rebase / depeg / univ4 bots share
    mode: live ? EVM_STATUS_MODE_ARMED : EVM_STATUS_MODE_DISARMED,
    healthy: anchorBlockedChains.length === 0,
    ...(anchorBlockedChains.length ? { unhealthyReasons: ["HEAD_ANCHOR_BLOCKED"], heartbeat_ms: anchorBlockedSinceMs } : {}),
    headEvidence: { anchorBlocked: anchorBlockedChains.length ? anchorBlocked : null },
    liveBroadcastCapable: live ? true : LIVE_BROADCAST_CAPABLE,
    liveArmedFlag: live ? true : config.liveArmed,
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
    ethUsdOracle: ethUsdOracleSummary,
    scanConcurrency: "parallel_allSettled",
    ...(pgaAdvisorySummary ? { pgaAdvisory: pgaAdvisorySummary } : {}),
    ...(acceleratorTelemetry ? { accelerator: acceleratorTelemetry } : {}),
    ...(o1Latency ? { o1MeasuredLatency: o1Latency } : {}),
    nativeFleetKernels: nativeKeeperKernelsStatus(),
    ...(cascadeOverdrive ? { cascadeOverdrive: summarizeCascadeOverdrive(cascadeOverdrive) } : {}),
    ...(backrunOverdrive ? { backrunMultihop: summarizeBackrunMultihop(backrunOverdrive) } : {}),
    ...(aaveV3Status ? { aaveV3Discovery: aaveV3Status } : {}),
    ...(aaveV3Handoff ? { aaveV3Handoff } : {}),
    ...(compoundV3Status ? { compoundV3Discovery: compoundV3Status } : {}),
    ...(compoundV3Handoff ? { compoundV3Handoff } : {}),
    ...(overdriveRanking ? { overdriveRanking: { forwardedIds: overdriveRanking.ids, dropped: overdriveRanking.dropped, ...(overdriveRanking.unranked ? { unranked: overdriveRanking.unranked } : {}) } } : {}),
    ...(live ? { liveExecution, ...live.statusFields() } : {}),
    soakMetrics: soakMetrics.snapshot(),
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
      liveBroadcast: liveExecution?.broadcast ?? 0,
      ...(aaveV3Handoff ? { aaveLiveBroadcast: aaveV3Handoff.broadcast } : {}),
      ...(compoundV3Handoff ? { compoundLiveBroadcast: compoundV3Handoff.broadcast } : {}),
      durationMs: statusDoc.durationMs,
      subEvents: events,
    },
    { maxBytes: config.maxLogBytes, maxFiles: config.maxLogFiles },
  );

  return statusDoc;
}

/**
 * W62 B16 (W61_LIQ_LANE_B_GAPS B2): fold this cycle's fulfilled scan wall times into the per-chain O1 latency files.
 *
 * - `detect_ms_proxy_scan` (every fulfilled scan): the WHOLE scan's wall time on the monotonic clock. On an idle cycle
 *   that is mostly one multicall eth_call, and pegkeeper + sky share the ethereum file, so it is NOT O1's
 *   "health check + bundle build" for Aave; it is not an O1 override key and O1 never reads it.
 * - `detect_ms` (only scans that carried >= 1 candidate through eth_call + eth_estimateGas, i.e. an opportunity with
 *   `simulated: true`): eligibility reads + candidate calldata + simulation, the closest local analogue of O1's detect
 *   step. It includes every candidate simulated that scan, so it errs slow (the conservative side for "would we have
 *   landed first"). O1 reads it only once >= minSamples such samples are fresh.
 *
 * `scansByKeeper` = {keeper: {ms, simulated} | ms}. Called every cycle the scan block runs, even with no samples: a
 * chain whose file already exists is rewritten so its samples expire on schedule; a chain without a file and without
 * samples is left alone (no empty files). Errored scans add nothing. Returns a per-chain summary; never throws.
 */
export const O1_SCAN_CHAINS = Object.freeze({ curve_pegkeeper_v2: "ethereum", sky_bark_redo: "ethereum", avantis_base: "base" });

export function recordO1ScanLatency(dir, scansByKeeper, nowMs, fsImpl = fs) {
  const byChain = {};
  for (const chain of new Set(Object.values(O1_SCAN_CHAINS))) byChain[chain] = { detect_ms_proxy_scan: [], detect_ms: [] };
  for (const [keeper, scan] of Object.entries(scansByKeeper || {})) {
    const chain = O1_SCAN_CHAINS[keeper];
    if (!chain) continue;
    const ms = typeof scan === "number" ? scan : scan?.ms;
    byChain[chain].detect_ms_proxy_scan.push({ ms, what: "keeper whole-scan wall time, idle or not (proxy; O1 does not read it)" });
    if (scan?.simulated === true) {
      byChain[chain].detect_ms.push({ ms, what: "keeper scan that eth_call + eth_estimateGas simulated >= 1 candidate" });
    }
  }
  const out = {};
  for (const [chain, add] of Object.entries(byChain)) {
    const filePath = o1LatencyPath(dir, chain);
    const hasSamples = add.detect_ms_proxy_scan.length > 0;
    let exists = false;
    try {
      exists = fsImpl.existsSync(filePath);
    } catch {
      exists = false;
    }
    if (!hasSamples && !exists) continue;
    const res = updateO1LatencyFile(filePath, { chain, nowMs, add, fsImpl });
    out[chain] = res.ok
      ? {
          ok: true,
          detectMs: res.doc.detect_ms ?? null,
          samples: res.doc.measurements.detect_ms?.count ?? 0,
          proxyScanMs: res.doc.detect_ms_proxy_scan ?? null,
          proxySamples: res.doc.measurements.detect_ms_proxy_scan?.count ?? 0,
        }
      : { ok: false, error: res.error };
  }
  return out;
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
/**
 * Build pre-trade gate inputs strictly from evidence the scan produced: a `simulated` opportunity with raw gas units
 * from `eth_estimateGas`, the scanned block number, the live ETH/USD price and the on-chain net bounty in USD.
 */
export function keeperSimulationEvidence(opp, kRes, { ethUsdWad, chain = "ethereum" } = {}) {
  if (!opp || opp.simulated !== true) return { ok: false, reason: "NO_SIMULATION_EVIDENCE" };
  if (typeof ethUsdWad !== "bigint" || ethUsdWad <= 0n) return { ok: false, reason: "ETH_USD_ORACLE_UNAVAILABLE" };
  const gasRaw = opp.simRawGasUnits ?? opp.simRawL2GasUnits ?? null;
  let gasUnits;
  let blockNumber;
  try {
    gasUnits = BigInt(gasRaw);
    blockNumber = Number(BigInt(kRes?.blockNumber ?? opp.blockNumber));
  } catch {
    return { ok: false, reason: "NO_SIMULATION_EVIDENCE" };
  }
  if (gasUnits <= 0n || !Number.isSafeInteger(blockNumber) || blockNumber <= 0) return { ok: false, reason: "NO_SIMULATION_EVIDENCE" };
  let gasPriceWei;
  try {
    const gasCostWei = BigInt(opp.gasCostWei ?? opp.l2GasCostWei ?? -1);
    gasPriceWei = gasCostWei >= 0n && BigInt(opp.gasUnits ?? opp.l2GasUnits ?? gasUnits) > 0n
      ? gasCostWei / BigInt(opp.gasUnits ?? opp.l2GasUnits ?? gasUnits)
      : null;
  } catch {
    gasPriceWei = null;
  }
  if (gasPriceWei === null) {
    try {
      gasPriceWei = BigInt(kRes?.baseFeeWei ?? kRes?.l2BaseFeeWei);
    } catch {
      return { ok: false, reason: "NO_GAS_PRICE_EVIDENCE" };
    }
  }
  const netUsdWad = typeof opp.netProfitUsdWad === "bigint" ? opp.netProfitUsdWad : null;
  if (netUsdWad === null || netUsdWad <= 0n) return { ok: false, reason: "NO_POSITIVE_NET_EVIDENCE" };
  const expectedNetWei = (netUsdWad * WAD) / ethUsdWad;
  if (expectedNetWei <= 0n) return { ok: false, reason: "NO_POSITIVE_NET_EVIDENCE" };
  const grossWei = expectedNetWei + gasUnits * gasPriceWei + 1n;
  return { ok: true, reason: null, chain, gasUnits, blockNumber, gasPriceWei, expectedNetWei, grossWei };
}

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

/**
 * Wave 49 S2-A: Runner-wired vault preview (`mc_erc4626_pendle_quote`) + keeper PGA Tullock-Nash
 * bid sizer (`mc_pga_nash_tip_wei`), strictly disarmed (`KEEPER_LIVE_ARMED=0`).
 */
export function sizeKeeperVaultAndPgaBid({
  vaultInput = null,
  grossEvWei,
  baseGasCostWei,
  competitorCount = 3n,
  inclusionProbBps = 10_000n,
  maxTipShareBps = 5_000n,
  env = process.env,
} = {}) {
  assertKeeperDisarmed(env);
  const vaultQuote = vaultInput !== null && vaultInput !== undefined ? quoteKeeperVaultErc4626(vaultInput) : null;
  const pgaBid = solveKeeperPgaNashTipWei(
    grossEvWei,
    baseGasCostWei,
    competitorCount,
    inclusionProbBps,
    maxTipShareBps,
  );
  return {
    runnerWired: true,
    liveArmed: false,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    broadcastsAttempted: 0,
    vaultQuote,
    pgaBid,
    shouldBid: pgaBid.should_bid === true,
    recommendedTipWei: pgaBid.tip_wei,
    netEvWei: pgaBid.net_ev_wei,
  };
}

export {
  FLEET_KERNELS_CONTRACT,
  FOUR_PRIVATE_BUILDERS,
  fleetKernelsContract,
  loadNativeKeeperKernels,
  mcErc4626PendleQuoteTwin,
  mcPgaNashTipWeiTwin,
  nativeKeeperKernelsStatus,
  quoteKeeperVaultErc4626,
  resetNativeKeeperKernels,
  solveKeeperPgaNashTipWei,
  verifyRevmPreGate,
};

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
// W68: overdrive cascade wiring (PR #702 flashloan_cascade_planner + SPEED-8 armed native kernels)
// -----------------------------------------------------------------------------

export const CASCADE_OVERDRIVE_SCHEMA = "apex.keepers_evm.cascade_overdrive.v1";
export const CASCADE_SOURCES = Object.freeze(["aaveV3", "compoundV3", "skyClipper"]);
const MAX_CASCADE_CANDIDATES_PER_SOURCE = 64;
const CASCADE_MAX_CANDIDATE_GAS = 30_000_000n;
export const CASCADE_BATCH_MODES = Object.freeze(["NONCE_SEQUENCE", "BATCH_STEPS"]);

function boundedIntEnv(env, key, dflt, { min, max }) {
  const raw = String(env?.[key] ?? "").trim();
  if (raw === "") return dflt;
  if (!/^\d{1,12}$/.test(raw)) throw new RangeError(`${key} must be an integer in [${min}, ${max}]`);
  const v = Number(raw);
  if (v < min || v > max) throw new RangeError(`${key} must be an integer in [${min}, ${max}]`);
  return v;
}

function strictFlagEnv(env, key) {
  const raw = env?.[key];
  if (raw === undefined || raw === null || raw === "" || raw === "0") return false;
  if (raw === "1") return true;
  throw new RangeError(`${key} must be "0" or "1"`);
}

/**
 * Cascade settings (all exact BigInt). KEEPER_CASCADE_LIVE_PLANS=1 is an extra opt-in that lets sized + bid cascade
 * plans reach the armed signer; it arms nothing by itself (KEEPER_LIVE_ARMED + the live preflight still decide).
 */
export function keeperCascadeSettings(env = {}) {
  const maxTxCostCapWei = parseDecimalToBigInt(String(env.KEEPER_CASCADE_MAX_TX_COST_ETH || "0.05"), 18);
  if (maxTxCostCapWei <= 0n || maxTxCostCapWei > CASCADE_MAX_TX_COST_CAP_WEI) {
    throw new RangeError("KEEPER_CASCADE_MAX_TX_COST_ETH must be in (0, 0.05]");
  }
  const minNetProfitWei = parseDecimalToBigInt(String(env.KEEPER_CASCADE_MIN_NET_PROFIT_ETH || "0.001"), 18);
  if (minNetProfitWei <= 0n) throw new RangeError("KEEPER_CASCADE_MIN_NET_PROFIT_ETH must be > 0");
  return {
    bidShareBps: BigInt(boundedIntEnv(env, "KEEPER_CASCADE_BID_SHARE_BPS", 5_000, { min: 0, max: 9_500 })),
    maxBatchCount: BigInt(boundedIntEnv(env, "KEEPER_CASCADE_MAX_BATCH_COUNT", 4, { min: 1, max: 256 })),
    maxBatchGas: BigInt(boundedIntEnv(env, "KEEPER_CASCADE_MAX_BATCH_GAS", 12_000_000, { min: 21_000, max: 60_000_000 })),
    minNetProfitWei,
    maxTxCostCapWei,
    batchMode: (() => {
      const m = String(env.KEEPER_CASCADE_BATCH_MODE || "NONCE_SEQUENCE").trim();
      if (!CASCADE_BATCH_MODES.includes(m)) throw new RangeError("KEEPER_CASCADE_BATCH_MODE must be NONCE_SEQUENCE or BATCH_STEPS");
      return m;
    })(),
    liveForwarding: strictFlagEnv(env, "KEEPER_CASCADE_LIVE_PLANS"),
  };
}

const lcStr = (v) => String(v ?? "").toLowerCase();
/** A block number as plans carry it: a non-negative BigInt. */
const isBlockNumber = (v) => typeof v === "bigint" && v >= 0n;

/** A cascade candidate's prebuilt signer plan: only a well-formed EOA call or a bound V3 call is ever forwarded. */
function cascadeLivePlanProblem(lp) {
  if (lp === undefined || lp === null) return "NO_LIVE_PLAN";
  if (typeof lp !== "object" || Array.isArray(lp)) return "LIVE_PLAN_INVALID";
  if (!Number.isSafeInteger(lp.chainId) || lp.chainId <= 0) return "LIVE_PLAN_BAD_CHAIN";
  if (lp.kind !== "EOA" && lp.kind !== "V3") return "LIVE_PLAN_BAD_KIND";
  if (!isValidAddress(lp.to) || lcStr(lp.to) === ZERO_ADDRESS) return "LIVE_PLAN_BAD_TARGET";
  if (typeof lp.data !== "string" || !/^0x(?:[0-9a-fA-F]{2}){4,}$/.test(lp.data)) return "LIVE_PLAN_BAD_CALLDATA";
  if (lp.kind === "V3") {
    // the signer's V3 contract (evm_live_signer executeOne): { kind: "V3", to: executor, data, v3: { encode, floor, profitToWei } }
    const v3 = lp.v3;
    if (!v3 || typeof v3 !== "object") return "LIVE_PLAN_NO_V3_BINDING";
    if (typeof v3.encode !== "function") return "LIVE_PLAN_V3_NO_ENCODE";
    if (typeof v3.floor !== "bigint" || v3.floor <= 0n) return "LIVE_PLAN_V3_BAD_FLOOR";
    if (typeof v3.profitToWei !== "function") return "LIVE_PLAN_V3_NO_PROFIT_TO_WEI";
  }
  return null;
}

function sizeCascadeCandidate(source, c) {
  if (source === "aaveV3") {
    const r = sizeEvmFlashloanLiquidation(c.input);
    if (!r.profitable) return { ok: false, reason: r.reason || "NOT_PROFITABLE" };
    const borrower = typeof c.input?.borrower === "string" && c.input.borrower ? lcStr(c.input.borrower) : null;
    return {
      ok: true, netProfitWei: r.plan.netProfitWei, gasUnits: r.plan.gasUnits, sized: r.plan, kind: r.kind,
      ...(borrower ? { defaultConflictKey: `aaveV3:${borrower}` } : {}),
    };
  }
  if (source === "compoundV3") {
    const r = planCompoundV3AtomicAbsorbBuy(c.input);
    if (!r.profitable) return { ok: false, reason: r.reason || "NOT_PROFITABLE" };
    return {
      ok: true, netProfitWei: r.plan.netProfitWei, gasUnits: r.plan.gasUnits, sized: r.plan, kind: r.kind,
      defaultConflictKey: `compoundV3:${lcStr(c.input?.comet?.address)}`,
    };
  }
  const r = planSkyDutchAuctionSnipe(c.input);
  if (!r.ready) return { ok: false, reason: r.reason || "NOT_READY" };
  if (!r.readyNow) return { ok: false, reason: "NOT_READY_NOW", waitBlocks: r.waitBlocks ?? null };
  if (typeof r.plan?.expectedNetProfitWei !== "bigint") return { ok: false, reason: "NO_WEI_CONVERSION" };
  if (typeof c.gasUnits !== "bigint" || c.gasUnits <= 0n) return { ok: false, reason: "GAS_UNITS_REQUIRED" };
  return {
    ok: true, netProfitWei: r.plan.expectedNetProfitWei, gasUnits: c.gasUnits, sized: r.plan, kind: r.kind,
    defaultConflictKey: `skyClipper:${lcStr(c.clipper)}:${String(r.auctionId)}`,
  };
}

/**
 * W68: size every supplied cascade candidate (Aave V3 flashloan liquidation, Compound V3 absorb + buyCollateral, Sky
 * Clipper Dutch-auction snipe), pack the non-conflicting ones strictly by profit per gas (packCascadeBatch) and bid each
 * packed entry with computeKeeperPriorityBid; the bid's per-gas tip becomes the signer's `priorityFeeHintWei`.
 *
 *   candidates = { aaveV3: [{ id, input, conflictKey?, livePlan?, pricedAtBlock? }], compoundV3: [...], skyClipper: [{ ..., gasUnits, clipper? }] }
 *   baseFeeWei (BigInt, required), revertBudgetRemainingWei? (BigInt), baseNonce? (relative offset; the signer owns
 *   real nonces), pricedAtBlock? (BigInt: the block of the source snapshot every candidate was priced at; a candidate's
 *   own pricedAtBlock wins), settings (keeperCascadeSettings). A Sky Clipper candidate is priced at its own
 *   `input.currentBlock` (review r6): every stated pricedAtBlock (candidate, livePlan, batch) must equal it, else the
 *   candidate is rejected PRICED_AT_BLOCK_MISMATCH.
 *
 * Every signer plan carries the chain id (its livePlan's) and the block it was priced at (`pricedAtBlock`); a plan
 * without one is still planned but the armed boundary refuses it (SCAN_SIGNER_HEAD_UNBOUND, see signerHeadGate).
 *
 * Fail closed: a malformed or unprofitable candidate is rejected (never packed), a refused bid vetoes its entry, a
 * packed entry without a valid prebuilt livePlan is planning evidence only, and the revert budget shrinks by every
 * accepted entry's worst-case cost. Pure and synchronous; never signs or sends.
 */
export function planKeeperCascadeOverdrive({
  candidates = {},
  baseFeeWei,
  baseFeeHeadroomWei,
  revertBudgetRemainingWei,
  baseNonce = 0n,
  pricedAtBlock,
  pricedAtBlockHash,
  settings = keeperCascadeSettings({}),
} = {}) {
  if (typeof baseFeeWei !== "bigint" || baseFeeWei < 0n) throw new RangeError("cascade baseFeeWei must be a non-negative BigInt");
  if (pricedAtBlock !== undefined && !isBlockNumber(pricedAtBlock)) throw new RangeError("cascade pricedAtBlock must be a non-negative BigInt block number");
  if (!candidates || typeof candidates !== "object" || Array.isArray(candidates)) throw new RangeError("cascade candidates must be an object");
  for (const key of Object.keys(candidates)) {
    if (!CASCADE_SOURCES.includes(key)) throw new RangeError(`unknown cascade source ${String(key).slice(0, 32)}`);
  }
  const batchMode = settings.batchMode ?? "NONCE_SEQUENCE";
  if (!CASCADE_BATCH_MODES.includes(batchMode)) throw new RangeError("cascade batchMode must be NONCE_SEQUENCE or BATCH_STEPS");
  const rejected = [];
  const packable = [];
  const byId = new Map();
  const seenIds = new Set();
  let considered = 0;
  for (const source of CASCADE_SOURCES) {
    if (!Object.hasOwn(candidates, source)) continue;
    const list = candidates[source];
    if (!Array.isArray(list)) throw new RangeError(`cascade candidates.${source} must be an array`);
    if (list.length > MAX_CASCADE_CANDIDATES_PER_SOURCE) throw new RangeError(`cascade candidates.${source} exceeds ${MAX_CASCADE_CANDIDATES_PER_SOURCE}`);
    for (const c of list) {
      considered += 1;
      const id = typeof c?.id === "string" && c.id.length > 0 && c.id.length <= 96 ? `${source}:${c.id}` : null;
      if (!id) {
        rejected.push({ id: null, source, reason: "BAD_CANDIDATE_ID" });
        continue;
      }
      if (seenIds.has(id)) {
        rejected.push({ id, source, reason: "DUPLICATE_CANDIDATE" });
        continue;
      }
      seenIds.add(id);
      let sized;
      try {
        sized = sizeCascadeCandidate(source, c);
      } catch (err) {
        rejected.push({ id, source, reason: err?.code ? `PLANNER_${err.code}` : "PLANNER_ERROR", detail: errText(err, 160) });
        continue;
      }
      if (!sized.ok) {
        rejected.push({ id, source, reason: sized.reason, ...(sized.waitBlocks !== undefined ? { waitBlocks: sized.waitBlocks } : {}) });
        continue;
      }
      if (typeof sized.netProfitWei !== "bigint" || sized.netProfitWei <= 0n) {
        rejected.push({ id, source, reason: "NON_POSITIVE_PROFIT" });
        continue;
      }
      // one oversized candidate is rejected on its own (packCascadeBatch would otherwise throw for the whole cycle)
      if (typeof sized.gasUnits !== "bigint" || sized.gasUnits < 1n || sized.gasUnits > CASCADE_MAX_CANDIDATE_GAS) {
        rejected.push({ id, source, reason: "GAS_UNITS_OUT_OF_RANGE" });
        continue;
      }
      // PR #731 review r6 P2-1: a Sky Clipper snipe is priced at its own `input.currentBlock` (a BigInt the planner
      // requires): that IS the block of the plan, whatever the batch says. A stated pricedAtBlock (candidate, livePlan
      // or batch) that disagrees with it is refused: never stamp a stale auction snapshot with a fresher batch block.
      let ownPricedAt;
      if (source === "skyClipper") {
        ownPricedAt = c.input.currentBlock;
        const stated = [["candidate", c.pricedAtBlock], ["livePlan", c.livePlan?.pricedAtBlock], ["batch", pricedAtBlock]]
          .filter(([, b]) => b !== undefined && b !== null);
        const off = stated.find(([, b]) => b !== ownPricedAt);
        if (off) {
          rejected.push({ id, source, reason: "PRICED_AT_BLOCK_MISMATCH", detail: `${off[0]} pricedAtBlock ${String(off[1]).slice(0, 24)} != input.currentBlock ${ownPricedAt}` });
          continue;
        }
      }
      const conflictKey = typeof c.conflictKey === "string" && c.conflictKey ? c.conflictKey : sized.defaultConflictKey ?? id;
      byId.set(id, { source, candidate: c, sized, ownPricedAt });
      packable.push({ id, netProfitWei: sized.netProfitWei, gasUnits: sized.gasUnits, conflictKey: conflictKey.slice(0, 128) });
    }
  }
  const batch = packCascadeBatch({
    candidates: packable,
    maxBatchGas: settings.maxBatchGas,
    maxBatchCount: settings.maxBatchCount,
    mode: batchMode,
    ...(batchMode === "NONCE_SEQUENCE" ? { baseNonce } : {}),
  });
  // a supplied revert budget is shared by the whole batch (each accepted entry spends its worst case); absent, each
  // entry is bounded by the per-transaction cost cap alone
  let budget = typeof revertBudgetRemainingWei === "bigint" ? revertBudgetRemainingWei : null;
  const entries = [];
  const signerPlans = [];
  for (const e of batch.entries) {
    const { source, candidate, sized, ownPricedAt } = byId.get(e.id);
    const bid = computeKeeperPriorityBid({
      netProfitWei: e.netProfitWei,
      gasUnits: e.gasUnits,
      baseFeeWei,
      ...(typeof baseFeeHeadroomWei === "bigint" ? { baseFeeHeadroomWei } : {}),
      bidShareBps: settings.bidShareBps,
      minNetProfitWei: settings.minNetProfitWei,
      maxTxCostCapWei: settings.maxTxCostCapWei,
      ...(budget !== null ? { revertBudgetRemainingWei: budget < 0n ? 0n : budget } : {}),
    });
    const livePlanProblem = cascadeLivePlanProblem(candidate.livePlan);
    const entry = {
      id: e.id,
      source,
      kind: sized.kind,
      ...(batchMode === "NONCE_SEQUENCE" ? { relativeNonce: e.nonce } : { stepIndex: e.stepIndex }),
      netProfitWei: e.netProfitWei,
      gasUnits: e.gasUnits,
      shouldSend: bid.shouldSend,
      vetoReason: bid.shouldSend ? livePlanProblem : bid.reason,
      priorityFeeHintWei: bid.shouldSend ? bid.maxPriorityFeePerGasWei : 0n,
      priorityBidWei: bid.priorityBidWei,
      worstCaseTxCostWei: bid.worstCaseTxCostWei ?? null,
      netAfterBidWei: bid.netAfterBidWei,
    };
    entries.push(entry);
    if (!bid.shouldSend || livePlanProblem) continue;
    // only an entry that can actually reach the signer spends the shared revert budget
    if (budget !== null) budget -= bid.worstCaseTxCostWei;
    const lp = candidate.livePlan;
    const prior = typeof lp.expectedProfitWei === "bigint" ? lp.expectedProfitWei : null;
    // the block whose state priced this candidate: its own (candidate or livePlan), else the source snapshot's (never
    // the runner's scan: a cascade source does not read the cycle's scan); absent -> the armed boundary refuses it.
    // A Sky Clipper snipe's is always its input.currentBlock (checked against every stated one above).
    const priced = isBlockNumber(ownPricedAt) ? ownPricedAt : [candidate.pricedAtBlock, lp.pricedAtBlock, pricedAtBlock].find(isBlockNumber);
    // W68 scan price trust: the hash of that block, from the same place as its number (the armed boundary proves the
    // pair canonical; a hash from another block than the number is refused there, never repaired here)
    const pairs = [[candidate.pricedAtBlock, candidate.pricedAtBlockHash], [lp.pricedAtBlock, lp.pricedAtBlockHash], [pricedAtBlock, pricedAtBlockHash]];
    const pricedHash = isBlockNumber(ownPricedAt)
      ? [candidate.input?.currentBlockHash, ...pairs.filter(([b]) => b === ownPricedAt).map(([, h]) => h)].find((h) => h !== undefined && h !== null)
      : pairs.find(([b]) => isBlockNumber(b))?.[1];
    const { pricedAtBlock: _lpPriced, pricedAtBlockHash: _lpHash, ...lpRest } = lp;
    signerPlans.push({
      ...lpRest,
      ...(priced !== undefined ? { pricedAtBlock: priced } : {}),
      ...(priced !== undefined && pricedHash !== undefined ? { pricedAtBlockHash: pricedHash } : {}),
      id: `cascade:${e.id}`,
      source: `cascade_${source}`,
      // never overstate: the planner's exact net (after its own gas model) caps any prebuilt figure
      expectedProfitWei: prior !== null && prior < e.netProfitWei ? prior : e.netProfitWei,
      priorityFeeHintWei: bid.maxPriorityFeePerGasWei,
    });
  }
  return {
    schema: CASCADE_OVERDRIVE_SCHEMA,
    plannerSchema: CASCADE_PLANNER_SCHEMA,
    liveBroadcastCapable: false,
    liveForwarding: settings.liveForwarding === true,
    considered,
    rejected,
    batch: { mode: batchMode, count: batch.count, totalGasUnits: batch.totalGasUnits, totalNetProfitWei: batch.totalNetProfitWei, skipped: batch.skipped },
    entries,
    signerPlans,
  };
}

/** Status-file view of a cascade plan (signer plans reduced to ids: no calldata in keeper_status.json). */
export function summarizeCascadeOverdrive(o) {
  if (!o || typeof o !== "object") return null;
  const { signerPlans = [], ...rest } = o;
  return { ...rest, signerPlanIds: signerPlans.map((p) => p.id) };
}

/**
 * W68 SPEED-8: opt into armed native kernel loading only when armed AND KEEPER_ARMED_NATIVE_KERNELS=1. The armed load
 * runs the golden self-test, keeps the sampled runtime cross-check on and honours the process-wide demotion latch; any
 * failure leaves the exact JS twins deciding. A malformed flag refuses. Disarmed or not opted in -> null (no change).
 */
export async function activateKeeperArmedNativeKernels({ env = process.env, armed = false, importFn = null } = {}) {
  const optIn = strictFlagEnv(env, "KEEPER_ARMED_NATIVE_KERNELS");
  if (armed === true && !optIn) {
    // armed without the opt-in: drop any earlier native load so the exact JS twins govern armed execution
    resetNativeKeeperKernels();
    return null;
  }
  if (!optIn || armed !== true) return null;
  return loadNativeKeeperKernels({ env, armedNativeLoad: true, force: true, ...(typeof importFn === "function" ? { importFn } : {}) });
}

// -----------------------------------------------------------------------------
// W68: backrun + 2/3/4-hop flashloan + multi-builder auction wiring (PR #710 backrun_multihop_auction_engine)
// -----------------------------------------------------------------------------

export const BACKRUN_MULTIHOP_SCHEMA = "apex.keepers_evm.backrun_multihop.v1";
/** Hard bid ceiling of this runner (the engine's own hard line is 9,600 bps; the runner keeps 9,500). */
export const BACKRUN_MAX_BID_SHARE_CAP_BPS = 9_500n;
export const BACKRUN_MIN_BID_SHARE_BPS = 4_500n;
/**
 * Allowlist of chains with no L1 data fee (Ethereum, HyperEVM, Avalanche C-Chain): the only chains whose plans may
 * reach the signer. Every other chain is treated as a rollup: it must state a positive auctionContext.l1DataFeeWei
 * (fail closed) and its plans are shadow-only (ROLLUP_SIGNER_L1_FEE_REQUIRED) until the signer itself reads and
 * accounts for the L1 data fee. Frozen array export; private Set lookup.
 */
export const BACKRUN_L1_CHAIN_IDS = Object.freeze([1, 999, 43114]);
const BACKRUN_L1_CHAIN_SET = new Set(BACKRUN_L1_CHAIN_IDS);
/** Venue step kinds an owner-allowlisted model pool may map to (dispatched through ownDispatch(STEP_BUILDERS, kind)). */
export const BACKRUN_STEP_KINDS = Object.freeze(["uniV3ExactInputSingle", "curveExchange", "fluidSwapIn"]);
const MAX_BACKRUN_TARGETS = 32;
const MAX_STANDALONE_ARBS = 8;

/**
 * Backrun / multi-hop settings (all exact BigInt). KEEPER_BACKRUN_MULTIHOP_LIVE_PLANS=1 lets standalone multi-hop plans
 * on a no-data-fee chain reach the armed signer (whale backruns and rollup plans never do); it arms nothing by itself
 * (KEEPER_LIVE_ARMED=1 + the live preflight still decide). "0"/unset = shadow planning only, which never affects live
 * execution; any other value throws (main exits 2). minNetProfitWei is held at the signing step (see
 * buildBackrunMultihopLivePlan); maxTxCostCapWei holds because a plan is forwarded only to a signer whose own
 * per-transaction cost cap is not larger (see backrunSignerForwardRefusal).
 */
export function keeperBackrunMultihopSettings(env = {}) {
  const maxTxCostCapWei = parseDecimalToBigInt(String(env.KEEPER_BACKRUN_MAX_TX_COST_ETH || "0.05"), 18);
  if (maxTxCostCapWei <= 0n || maxTxCostCapWei > CASCADE_MAX_TX_COST_CAP_WEI) {
    throw new RangeError("KEEPER_BACKRUN_MAX_TX_COST_ETH must be in (0, 0.05]");
  }
  const minNetProfitWei = parseDecimalToBigInt(String(env.KEEPER_BACKRUN_MIN_NET_PROFIT_ETH || "0.001"), 18);
  if (minNetProfitWei <= 0n) throw new RangeError("KEEPER_BACKRUN_MIN_NET_PROFIT_ETH must be > 0");
  return {
    maxBidShareBps: BigInt(boundedIntEnv(env, "KEEPER_BACKRUN_MAX_BID_SHARE_BPS", 9_200, { min: 4_500, max: 9_500 })),
    minNetProfitWei,
    maxTxCostCapWei,
    liveForwarding: strictFlagEnv(env, "KEEPER_BACKRUN_MULTIHOP_LIVE_PLANS"),
  };
}

class BackrunWiringRefusal extends Error {
  constructor(code, detail = "") {
    super(`${code}${detail ? `: ${detail}` : ""}`);
    this.name = "BackrunWiringRefusal";
    this.code = code;
  }
}
const brRefuse = (code, detail) => {
  throw new BackrunWiringRefusal(code, detail);
};
const refusalCode = (err) => (typeof err?.code === "string" && err.code ? err.code.slice(0, 64) : "PLANNER_ERROR");
const isPosChainId = (v) => Number.isSafeInteger(v) && v > 0;
const mulDivFloor = (a, b, d) => (a * b) / d;

const ADDRESS_SHAPE_RE = /^0x[0-9a-fA-F]{40}$/;

/**
 * Canonical id (EVM addresses lower-cased, exactly as the engine keys pools, tokens and anchors). An address-shaped id
 * is validated BEFORE it is lower-cased: a mixed-case id must carry a valid EIP-55 checksum and the zero address
 * refuses, so a mistyped address is never normalised into a valid-looking one.
 */
function canonId(x, what) {
  // the signer's validator, not evm_rpc's shape-only isValidAddress: it checks the EIP-55 checksum and the zero address
  if (typeof x === "string" && ADDRESS_SHAPE_RE.test(x) && !isChecksummedAddress(x)) {
    brRefuse("ADDRESS_INVALID", `${what}: ${x.slice(0, 48)} must be a non-zero address, all one case or a valid EIP-55 checksum`);
  }
  return canonicalId(x, what);
}

/**
 * Owner map (plain object or Map) keyed by any id form -> Map keyed by the canonical id (own keys only; duplicates
 * after canonicalisation refuse). A Map is re-keyed too, so a caller's EIP-55 keys can never miss a canonical lookup.
 * For maps whose VALUES carry no token identity (poolSteps, lender liquidity); src.tokens goes through buildTokenIndex.
 */
function canonicalKeyMap(obj, what) {
  const out = new Map();
  if (!obj || typeof obj !== "object") return out;
  const entries = obj instanceof Map ? [...obj.entries()] : Object.keys(obj).map((k) => [k, obj[k]]);
  for (const [k, v] of entries) {
    const c = canonId(k, `${what} key`);
    if (out.has(c)) brRefuse("DUPLICATE_CANONICAL_ID", `${what}: ${c.slice(0, 48)}`);
    out.set(c, v);
  }
  return out;
}

function decimalsInt(v, what) {
  const n = typeof v === "bigint" ? v : Number.isSafeInteger(v) ? BigInt(v) : null;
  if (n === null || n < 0n || n > 36n) brRefuse("DECIMALS_REQUIRED", `${what}: explicit integer decimals in [0, 36] required`);
  return n;
}

/** The one canonical token registry of a source: contract address -> { address, decimals }, plus symbol -> address. */
class BackrunTokenIndex {
  constructor() {
    this.byAddress = new Map();
    this.alias = new Map();
  }
}

/**
 * Build the token registry from EVERY entry of src.tokens (plain object or Map), keyed by the lower-case contract
 * address each entry names, never by the map key alone. An entry is { address, decimals } under a symbol key, or under
 * the address itself (then `address` may be omitted, and if present must be that same address). Rules:
 *   - every address is validated (non-zero; a mixed-case one needs a valid EIP-55 checksum) before it is lower-cased;
 *   - every entry states integer decimals in [0, 36] (DECIMALS_REQUIRED): decimals never default;
 *   - two entries that name the same contract refuse: DECIMALS_MISMATCH when their decimals differ, otherwise
 *     DUPLICATE_CANONICAL_ID (an exact duplicate is refused too, not merged: one contract, one entry).
 */
function buildTokenIndex(tokens) {
  if (tokens instanceof BackrunTokenIndex) return tokens;
  const idx = new BackrunTokenIndex();
  if (tokens === undefined || tokens === null) return idx;
  if (typeof tokens !== "object" || Array.isArray(tokens)) brRefuse("TOKENS_INVALID", "tokens must be a plain object or a Map");
  const entries = tokens instanceof Map ? [...tokens.entries()] : Object.keys(tokens).map((k) => [k, tokens[k]]);
  for (const [k, v] of entries) {
    const key = canonId(k, "tokens key");
    const label = key.slice(0, 48);
    const keyIsAddress = ADDRESS_SHAPE_RE.test(key);
    const rawAddress = typeof v === "string" ? v : v && typeof v === "object" ? v.address : undefined;
    if (rawAddress === undefined && !keyIsAddress) brRefuse("TOKEN_ADDRESS_UNKNOWN", `tokens.${label} names no address`);
    if (rawAddress !== undefined && !isChecksummedAddress(rawAddress)) brRefuse("TOKEN_ADDRESS_INVALID", `tokens.${label}.address`);
    const address = rawAddress === undefined ? key : lcStr(rawAddress);
    if (keyIsAddress && key !== address) brRefuse("TOKEN_KEY_ADDRESS_MISMATCH", `tokens.${label} names another address`);
    const rawDecimals = v && typeof v === "object" ? v.decimals : undefined;
    const prev = idx.byAddress.get(address);
    if (prev) {
      if (rawDecimals !== undefined && decimalsInt(rawDecimals, `tokens.${label}`) !== prev.decimals) brRefuse("DECIMALS_MISMATCH", `tokens.${label}: ${address} is listed twice with different decimals`);
      brRefuse("DUPLICATE_CANONICAL_ID", `tokens.${label}: ${address} is listed twice`);
    }
    idx.byAddress.set(address, Object.freeze({ address, decimals: decimalsInt(rawDecimals, `tokens.${label}`) }));
    if (!keyIsAddress) idx.alias.set(key, address);
  }
  return idx;
}

/**
 * The registry entry of a token referred to by symbol OR by address (any case): always resolved to the contract
 * address first, then read from the index. A token the registry does not hold refuses (TOKEN_ADDRESS_UNKNOWN).
 */
function tokenEntry(index, id, what = "token") {
  if (typeof id !== "string") brRefuse("TOKEN_ADDRESS_UNKNOWN", `${what} must be a symbol or an address`);
  const c = canonId(id, what);
  const address = ADDRESS_SHAPE_RE.test(c) ? c : index.alias.get(c);
  const t = address === undefined ? undefined : index.byAddress.get(address);
  if (!t) brRefuse("TOKEN_ADDRESS_UNKNOWN", `${what} ${c.slice(0, 48)} is not in the token registry`);
  return t;
}

/**
 * Anchor pricing in exact units. weiPerTokenWad = native wei per WHOLE token x 1e18; decimals is explicit (0..36), so
 * wei(atoms) = atoms x weiPerTokenWad / 10^decimals. The canonical wrapped native token is pinned 1:1 (18 dec, WAD).
 * The anchor must be in the token registry (by symbol or by address) and its decimals must equal the registry's
 * (DECIMALS_MISMATCH): decimals are never taken from the anchor alone.
 */
function resolveAnchor(a, { chainId, tokens }) {
  const token = canonId(a?.token, "anchor.token");
  const weiPerTokenWad = a?.weiPerTokenWad;
  if (typeof weiPerTokenWad !== "bigint" || weiPerTokenWad <= 0n) brRefuse("ANCHOR_PRICE_INVALID", `${token.slice(0, 48)}: weiPerTokenWad must be a positive BigInt`);
  const decimals = decimalsInt(a.decimals, `anchor ${token.slice(0, 48)}`);
  const registered = tokenEntry(tokens, token, "anchor");
  if (registered.decimals !== decimals) brRefuse("DECIMALS_MISMATCH", `anchor ${token.slice(0, 48)}: ${decimals} != registry ${registered.decimals}`);
  const address = registered.address;
  if (isWrappedNativeToken(chainId, address) && (decimals !== 18n || weiPerTokenWad !== WAD)) {
    brRefuse("WRAPPED_NATIVE_NOT_1_TO_1", `${token.slice(0, 48)} is the wrapped native token: decimals 18 and weiPerTokenWad = 1e18 required`);
  }
  const scale = 10n ** decimals;
  return {
    token, address, decimals, scale, weiPerTokenWad,
    // the engine values raw atoms as atoms x X / 1e18: X = weiPerTokenWad x 1e18 / 10^decimals (floor: never overstates)
    engineWeiPerAtomWad: (weiPerTokenWad * WAD) / scale,
    weiOf: (atoms) => (atoms * weiPerTokenWad) / scale,
    atomsCeil: (wei) => (wei <= 0n ? 0n : (wei * scale + weiPerTokenWad - 1n) / weiPerTokenWad),
  };
}

/** One engine leg -> one executor step template (venue from the owner pool map; every step target allowlisted). */
function legStepTemplate(leg, { poolSteps, poolsById, tokens, stepTargets }) {
  const pid = canonId(leg.poolId, "leg.poolId");
  const tpl = poolSteps.get(pid);
  if (!tpl || typeof tpl !== "object") brRefuse("POOL_STEP_UNMAPPED", pid.slice(0, 64));
  const kind = typeof tpl.kind === "string" ? tpl.kind : "";
  if (!BACKRUN_STEP_KINDS.includes(kind)) brRefuse("POOL_STEP_KIND_UNSUPPORTED", kind.slice(0, 32));
  const pool = poolsById.get(pid);
  if (!pool) brRefuse("POOL_STEP_UNMAPPED", pid.slice(0, 64));
  // both sides canonical: an EIP-55 checksummed token0 can never invert the swap direction
  const legIn = canonId(leg.tokenIn, "leg.tokenIn");
  const tokenIn = tokenEntry(tokens, legIn, "leg.tokenIn").address;
  const tokenOut = tokenEntry(tokens, leg.tokenOut, "leg.tokenOut").address;
  if (legIn !== pool.token0 && legIn !== pool.token1) brRefuse("TOKEN_NOT_IN_POOL", pid.slice(0, 64));
  const zeroForOne = legIn === pool.token0;
  const rawTarget = { uniV3ExactInputSingle: tpl.router, curveExchange: tpl.pool, fluidSwapIn: tpl.dex }[kind];
  if (!isChecksummedAddress(rawTarget) || !stepTargets.has(lcStr(rawTarget))) brRefuse("STEP_TARGET_NOT_ALLOWLISTED", pid.slice(0, 64));
  const targetOf = lcStr(rawTarget); // the encoded target is the canonical form the allowlist was checked against
  if (kind === "uniV3ExactInputSingle") {
    return { kind, router: targetOf, tokenIn, tokenOut, fee: tpl.fee, recipient: "$EXECUTOR", ...(tpl.routerVersion ? { routerVersion: tpl.routerVersion } : {}) };
  }
  if (kind === "curveExchange") return { kind, pool: targetOf, tokenIn, tokenOut, i: zeroForOne ? 0n : 1n, j: zeroForOne ? 1n : 0n };
  return { kind, dex: targetOf, tokenIn, tokenOut, swap0to1: zeroForOne, to: "$EXECUTOR" };
}

function normalizedPoolsById(pools) {
  const out = new Map();
  for (const p of Array.isArray(pools) ? pools : []) {
    try {
      const n = normalizePool(p);
      out.set(n.id, n);
    } catch {
      // the engine refuses a malformed pool on its own; it is simply never mapped to a step here
    }
  }
  return out;
}

/**
 * Our own deterministic ApexAtomicFlashExecutorV3.executeFlashSteps binding for one engine cycle. One lender per
 * executor tx, loanToken === profitToken (the anchor), minProfit > 0 (minProfitFloor may only raise it), every step
 * built via the own-property dispatch of executor_v3_encoder (no rival calldata is ever an input). Returns the
 * signer's { kind: "V3", to, data, v3 } shape.
 *
 * profitToWei is what evm_live_signer.executeOne spends from: its bid and its NET_BELOW_MIN gate run on
 * min(plan.expectedProfitWei, profitToWei(probed minProfit)), and its own minimum net defaults to 1 wei. So the owner's
 * minimum net profit is reserved here, where the signer cannot spend it:
 *     profitToWei(atoms) = floor(atoms x weiPerTokenWad / 10^decimals) - l1DataFeeWei - (minNetProfitWei - 1)
 * floored at 0 (the signer refuses a 0-wei profit). The signer signs only when
 *     profitToWei(minProfit) - gasLimit x (windowBaseFee + priority) >= 1
 * and a succeeding transaction realises at least its signed minProfit, hence at the signer's judged base fee
 *     realised wei - gasLimit x (windowBaseFee + priority) - l1DataFeeWei >= minNetProfitWei.
 * minNetProfitWei = 1n (the default) reserves nothing beyond the signer's own 1 wei; the planner always passes the
 * configured KEEPER_BACKRUN_MIN_NET_PROFIT_ETH. Off the L1 allowlist a positive l1DataFeeWei is required (fail closed);
 * such a plan is shadow-only anyway (ROLLUP_SIGNER_L1_FEE_REQUIRED), the L1 term keeps the binding conservative.
 */
export function buildBackrunMultihopLivePlan({
  cycle, chainId, executor, tokens, poolSteps, pools, lenders, stepTargetAllowlist, weiPerTokenWad, decimals, profitToken = null, minProfitFloor = 0n,
  l1DataFeeWei = 0n, minNetProfitWei = 1n,
}) {
  if (!isPosChainId(chainId)) brRefuse("CHAIN_ID_INVALID", "chainId must be a positive safe integer");
  if (!isChecksummedAddress(executor)) brRefuse("EXECUTOR_INVALID", "executor address required (non-zero, valid checksum)");
  if (!cycle || typeof cycle !== "object") brRefuse("INPUT_INVALID", "cycle required");
  if (typeof l1DataFeeWei !== "bigint" || l1DataFeeWei < 0n) brRefuse("L1_DATA_FEE_INVALID", "l1DataFeeWei must be a non-negative BigInt");
  if (!BACKRUN_L1_CHAIN_SET.has(chainId) && l1DataFeeWei <= 0n) brRefuse("L1_DATA_FEE_REQUIRED", `chain ${chainId} is not on the L1 allowlist: l1DataFeeWei > 0 (BigInt) is required`);
  if (typeof minNetProfitWei !== "bigint" || minNetProfitWei <= 0n) brRefuse("MIN_NET_PROFIT_INVALID", "minNetProfitWei must be a positive BigInt");
  const signerReserveWei = l1DataFeeWei + (minNetProfitWei - 1n);
  const tokenMap = buildTokenIndex(tokens);
  const anchor = resolveAnchor({ token: cycle.anchor, weiPerTokenWad, decimals }, { chainId, tokens: tokenMap });
  if (typeof minProfitFloor !== "bigint" || minProfitFloor < 0n) brRefuse("INPUT_INVALID", "minProfitFloor must be a non-negative BigInt");
  const minProfit = cycle.minProfit > minProfitFloor ? cycle.minProfit : minProfitFloor;
  const engPlan = buildExecutorPlan({ ...cycle, minProfit }); // re-proves minProfit > 0 and _checkNoLoss exactly
  if (!Array.isArray(engPlan.flashLoans) || engPlan.flashLoans.length !== 1) brRefuse("ONE_LENDER_PER_TX", "the V3 executor takes exactly one flash loan per tx");
  const loan = engPlan.flashLoans[0];
  const lender = (Array.isArray(lenders) ? lenders : []).find((l) => l?.name === loan.lender);
  const flashKind = typeof lender?.flashKind === "string" ? ownDispatch(FLASH_KIND, lender.flashKind.toUpperCase()) : undefined;
  if (typeof flashKind !== "number") brRefuse("LENDER_FLASH_KIND_UNKNOWN", String(loan.lender).slice(0, 32));
  if (!isChecksummedAddress(lender.provider)) brRefuse("LENDER_PROVIDER_INVALID", String(loan.lender).slice(0, 32));
  const loanToken = anchor.address;
  const profit = profitToken === null ? loanToken : tokenEntry(tokenMap, profitToken, "profitToken").address;
  if (profit !== loanToken) brRefuse("PROFIT_TOKEN_NOT_LOAN_TOKEN", "profitToken must equal loanToken");
  const stepTargets = new Set((Array.isArray(stepTargetAllowlist) ? stepTargetAllowlist : []).filter((t) => isChecksummedAddress(t)).map(lcStr));
  if (stepTargets.size === 0) brRefuse("STEP_TARGET_ALLOWLIST_REQUIRED", "an owner step-target allowlist is required");
  const stepMap = poolSteps instanceof Map ? poolSteps : canonicalKeyMap(poolSteps, "poolSteps");
  const poolsById = pools instanceof Map ? pools : normalizedPoolsById(pools);
  const templates = cycle.legs.map((leg) => legStepTemplate(leg, { poolSteps: stepMap, poolsById, tokens: tokenMap, stepTargets }));
  const steps = buildStepsFromTemplate(templates, { executor: lcStr(executor) });
  const binding = bindV3Call("FLASH_STEPS", {
    flashKind, provider: lcStr(lender.provider), loanToken, amount: loan.amount, steps, profitToken: profit, minProfit: engPlan.minProfit,
    // exact floor conversion of raw anchor atoms to native wei at the anchor's own decimals, less what the signer must
    // never spend on gas + bid: the L1 data fee and the owner's minimum net profit (all but the signer's own 1 wei)
    profitToWei: (raw) => {
      if (typeof raw !== "bigint" || raw < 0n) return null;
      const spendable = anchor.weiOf(raw) - signerReserveWei;
      return spendable > 0n ? spendable : 0n;
    },
  });
  return { chainId, kind: "V3", to: lcStr(executor), data: binding.data, value: 0n, v3: binding, loanToken, profitToken: profit, minProfit: engPlan.minProfit };
}

const LEGAL_PLACEMENTS = new Set(["BACKRUN", "BACKRUN_ONLY"]);

/**
 * I11 input guard on one caller target: a declared leg order must be exactly [TARGET, OURS] (anything else refuses with
 * the engine's own code), a caller-supplied bundle (txs) is never accepted, and any mode / placement other than
 * BACKRUN / BACKRUN_ONLY (frontrun, sandwich, ...) refuses.
 */
function assertTargetIsBackrunOnly(t) {
  for (const [k, v] of [["txs", t.txs], ["bundle", t.bundle], ["pendingSwap.txs", t.pendingSwap?.txs], ["pendingSwap.order", t.pendingSwap?.order], ["pendingSwap.bundle", t.pendingSwap?.bundle]]) {
    if (v !== undefined) brRefuse("I11_CALLER_BUNDLE_FORBIDDEN", `a target may not carry its own bundle (${k})`);
  }
  for (const [k, v] of [["mode", t.mode], ["placement", t.placement], ["pendingSwap.mode", t.pendingSwap?.mode], ["pendingSwap.placement", t.pendingSwap?.placement]]) {
    if (v === undefined) continue;
    if (typeof v !== "string" || !LEGAL_PLACEMENTS.has(v.trim().toUpperCase())) brRefuse("I11_PLACEMENT_FORBIDDEN", `${k} ${String(v).slice(0, 24)}`);
  }
  const order = t.order;
  if (order === undefined) return;
  if (!Array.isArray(order) || order.length > 8) brRefuse("I11_BUNDLE_INVALID", "order must be a short role array");
  if (order.length === 2 && order[0] === ROLE_TARGET && order[1] === ROLE_OURS) return;
  // roles only: the engine's leg-order checks run before any plan check, so its exact refusal code surfaces
  const txs = order.map((r) => (r === ROLE_TARGET ? { role: ROLE_TARGET, txHash: t.pendingSwap?.targetTxHash } : { role: r }));
  assertBackrunOnlyOrder({ placement: PLACEMENT_BACKRUN_ONLY, targetIndex: 0, ourIndex: 1, txs });
  brRefuse("I11_BUNDLE_SHAPE_REFUSED", "only [TARGET, OURS] is allowed");
}

/**
 * Adaptive bid for one candidate. The worst case charged everywhere is the L2 execution worst case (units x maxFeePerGas)
 * PLUS the L1 data fee, and it must fit the per-transaction cost cap. ApexAtomicFlashExecutorV3 has no block.coinbase
 * step, so the encodable bid is the EIP-1559 priority fee.
 */
function quoteAuction({ ctx, settings, chainId, netProfitWei, gasUnits, baseFeeWei, l1DataFeeWei }) {
  const bidder = createAdaptiveAuctionBidder({
    maxBidShareBps: ctx.maxBidShareBps, minBidShareBps: BACKRUN_MIN_BID_SHARE_BPS, shadeFloorBps: BACKRUN_MIN_BID_SHARE_BPS,
  });
  const venue = ctx.venue;
  const sizeBucket = typeof ctx.nativeUsdWad === "bigint" && ctx.nativeUsdWad > 0n ? sizeBucketForUsdWad((netProfitWei * ctx.nativeUsdWad) / WAD) : "UNPRICED";
  for (const h of ctx.history) {
    if (h?.sizeBucket !== undefined && h.sizeBucket !== sizeBucket) continue;
    bidder.recordOutcome({ chainId, venue, sizeBucket, won: h.won === true, contested: h.contested === true,
      ...(h.winningBidShareBps !== undefined ? { winningBidShareBps: h.winningBidShareBps } : {}),
      ...(h.ourBidShareBps !== undefined ? { ourBidShareBps: h.ourBidShareBps } : {}) });
  }
  const l2CapWei = settings.maxTxCostCapWei - l1DataFeeWei;
  if (l2CapWei <= 0n) return { ok: false, reason: "TX_COST_EXCEEDS_CAP" };
  const nextBase = (baseFeeWei * 1_125n + 999n) / 1_000n;
  const headroom = l2CapWei - gasUnits * nextBase;
  if (headroom <= 0n) return { ok: false, reason: "TX_COST_EXCEEDS_CAP" };
  const q = bidder.quoteBid({
    chainId, venue, sizeBucket, netProfitWei, minNetProfitWei: settings.minNetProfitWei, gasCostWei: gasUnits * baseFeeWei + l1DataFeeWei,
    maxTxCostWei: settings.maxTxCostCapWei, ...(ctx.radarPriorBps !== undefined ? { radarPriorBps: ctx.radarPriorBps } : {}),
  });
  if (q.status !== "BID") return { ok: false, reason: q.reason ?? "BID_UNPROFITABLE" };
  if (q.bidShareBps > BACKRUN_MAX_BID_SHARE_CAP_BPS) return { ok: false, reason: "BID_SHARE_ABOVE_CAP" };
  const liveBidWei = q.totalBidWei < headroom ? q.totalBidWei : headroom;
  const split = splitBidPriorityAndCoinbase({ totalBidWei: liveBidWei, gasUnits, baseFeeWei, priorityShareBps: 10_000n, maxTxCostWei: l2CapWei });
  const revertExposureWei = split.revertExposureWei + l1DataFeeWei;
  if (revertExposureWei > settings.maxTxCostCapWei) return { ok: false, reason: "TX_COST_EXCEEDS_CAP" };
  return {
    ok: true, sizeBucket, bidShareBps: q.bidShareBps, auctionBidWei: q.totalBidWei, retainedWei: q.retainedWei,
    liveBidWei: split.priorityWei, priorityFeeHintWei: split.maxPriorityFeePerGas, coinbaseBidWei: 0n,
    coinbaseMode: "PRIORITY_FEE_ONLY_EXECUTOR_V3", bidCappedByTxCost: liveBidWei < q.totalBidWei,
    l2WorstCaseWei: split.revertExposureWei, l1DataFeeWei, revertExposureWei,
  };
}

function normalizeAuctionContext(src, settings) {
  const ctx = src.auctionContext && typeof src.auctionContext === "object" ? src.auctionContext : {};
  const chainId = src.chainId;
  if (!isPosChainId(chainId)) brRefuse("CHAIN_ID_INVALID", "backrunMultihop.chainId must be a positive safe integer");
  if (ctx.chainId !== undefined && ctx.chainId !== chainId) brRefuse("CHAIN_ID_MISMATCH", `auctionContext.chainId ${String(ctx.chainId).slice(0, 12)} != ${chainId}`);
  if (typeof ctx.baseFeeWei !== "bigint" || ctx.baseFeeWei < 0n) brRefuse("BASE_FEE_REQUIRED", "auctionContext.baseFeeWei must be a non-negative BigInt");
  // allowlist of chains with no L1 data fee; every other chain must state a positive L1 data fee (fail closed)
  const isL1 = BACKRUN_L1_CHAIN_SET.has(chainId);
  const fee = ctx.l1DataFeeWei;
  if (fee !== undefined && (typeof fee !== "bigint" || fee < 0n)) brRefuse("L1_DATA_FEE_INVALID", "l1DataFeeWei must be a non-negative BigInt");
  if (!isL1 && (typeof fee !== "bigint" || fee <= 0n)) brRefuse("L1_DATA_FEE_REQUIRED", `chain ${chainId} is not on the L1 allowlist: auctionContext.l1DataFeeWei > 0 (BigInt) is required`);
  const maxBidShareBps = ctx.maxBidShareBps === undefined ? settings.maxBidShareBps : ctx.maxBidShareBps;
  if (typeof maxBidShareBps !== "bigint" || maxBidShareBps > BACKRUN_MAX_BID_SHARE_CAP_BPS || maxBidShareBps < BACKRUN_MIN_BID_SHARE_BPS) {
    brRefuse("BID_SHARE_ABOVE_CAP", `maxBidShareBps must be a BigInt in [${BACKRUN_MIN_BID_SHARE_BPS}, ${BACKRUN_MAX_BID_SHARE_CAP_BPS}]`);
  }
  const builders = Array.isArray(ctx.builders) ? ctx.builders : [];
  const builderNames = builders.map((b) => validateBuilderEndpoint(b).name); // SSRF: pinned https builder hosts only
  // the block the auction targets is part of what the armed boundary checks (signerHeadGate): a stated one must be a
  // positive BigInt, never silently dropped
  if (ctx.targetBlock !== undefined && ctx.targetBlock !== null && (typeof ctx.targetBlock !== "bigint" || ctx.targetBlock <= 0n)) {
    brRefuse("TARGET_BLOCK_INVALID", "auctionContext.targetBlock must be a positive BigInt");
  }
  if (ctx.revertBudgetRemainingWei !== undefined && (typeof ctx.revertBudgetRemainingWei !== "bigint" || ctx.revertBudgetRemainingWei < 0n)) {
    brRefuse("REVERT_BUDGET_INVALID", "revertBudgetRemainingWei must be a non-negative BigInt");
  }
  return {
    chainId, isL1, baseFeeWei: ctx.baseFeeWei, l1DataFeeWei: typeof fee === "bigint" ? fee : 0n, maxBidShareBps, builders, builderNames,
    history: Array.isArray(ctx.history) ? ctx.history.slice(-64) : [], venue: typeof ctx.venue === "string" && ctx.venue ? ctx.venue.slice(0, 32) : "private_relays",
    radarPriorBps: ctx.radarPriorBps, nativeUsdWad: ctx.nativeUsdWad,
    targetBlock: ctx.targetBlock === undefined || ctx.targetBlock === null ? null : ctx.targetBlock > 0n ? ctx.targetBlock : null,
    revertBudgetRemainingWei: typeof ctx.revertBudgetRemainingWei === "bigint" ? ctx.revertBudgetRemainingWei : null,
  };
}

/** Optional native sizer (e.g. multihop_cycle_eval_and_size): advisory only, exact parity with the JS BigInt result or it is ignored. */
function nativeParity(nativeCycleSizer, cycle) {
  if (typeof nativeCycleSizer !== "function") return "JS_BIGINT";
  try {
    const n = nativeCycleSizer({ path: cycle.path, borrowAmount: cycle.borrowAmount });
    return n && n.borrowAmount === cycle.borrowAmount && n.grossProfit === cycle.grossProfit ? "NATIVE_PARITY_VERIFIED" : "JS_BIGINT_FALLBACK_PARITY_MISMATCH";
  } catch {
    return "JS_BIGINT_FALLBACK_NATIVE_ERROR";
  }
}

/**
 * The shared revert budget a backrun / multi-hop source supplies: the tighter of src.sharedRevertBudgetWei and
 * src.auctionContext.revertBudgetRemainingWei, or null when neither is stated. A stated value must be a non-negative
 * BigInt: -1n, 0 (number), "0", NaN and null all refuse (REVERT_BUDGET_INVALID) instead of reading as "no limit".
 */
export function sharedRevertBudgetOf(src) {
  if (!src || typeof src !== "object") brRefuse("INPUT_INVALID", "backrunMultihop must be an object");
  let budget = null;
  for (const [name, b] of [["sharedRevertBudgetWei", src.sharedRevertBudgetWei], ["auctionContext.revertBudgetRemainingWei", src.auctionContext?.revertBudgetRemainingWei]]) {
    if (b === undefined) continue;
    if (typeof b !== "bigint" || b < 0n) brRefuse("REVERT_BUDGET_INVALID", `${name} must be a non-negative BigInt`);
    if (budget === null || b < budget) budget = b;
  }
  return budget;
}

/** `source` of every signer plan this planner builds (a plan with any other source is not judged by the gate below). */
export const BACKRUN_PLAN_SOURCES = Object.freeze(["backrun_whale", "multihop_flash_arb"]);
const BACKRUN_PLAN_SOURCE_SET = new Set(BACKRUN_PLAN_SOURCES);

/**
 * Signer-boundary forwarding gate (PR #728 review round 3). The runner cannot make a transaction safe that the signer
 * itself does not account for, so a backrun / multi-hop plan reaches evm_live_signer only when the signer's own checks
 * already bound it; the gate only ever REFUSES (returns a reason code), it never rewrites a plan:
 *   - a whale backrun needs a [targetTx, ourTx] bundle the signer cannot submit: BACKRUN_BUNDLE_SIGNER_REQUIRED;
 *   - a chain off the no-data-fee list (1, 999, 43114), or any plan with a stated L1 data fee, needs a signer that
 *     reads the L1 fee of the bytes it signs and counts it in its cost cap and breaker: ROLLUP_SIGNER_L1_FEE_REQUIRED;
 *   - the signer refuses gasLimit x maxFeePerGas above <chain>.maxTxCostWei (KEEPER_MAX_TX_COST_ETH_<chainId>), so the
 *     plan's own cap (KEEPER_BACKRUN_MAX_TX_COST_ETH) holds exactly when that signer cap is not larger; otherwise
 *     SIGNER_COST_CAP_ABOVE_PLAN_CAP (lower that signer cap to the plan cap or below; nothing is clamped).
 * Returns null for a plan that may be forwarded and for a plan of another source (its own gates apply).
 */
export function backrunSignerForwardRefusal(plan, signerMaxTxCostWei) {
  if (!plan || typeof plan !== "object" || !BACKRUN_PLAN_SOURCE_SET.has(plan.source)) return null;
  if (plan.source !== "multihop_flash_arb") return "BACKRUN_BUNDLE_SIGNER_REQUIRED";
  if (!BACKRUN_L1_CHAIN_SET.has(plan.chainId) || plan.l1DataFeeWei !== 0n) return "ROLLUP_SIGNER_L1_FEE_REQUIRED";
  if (typeof plan.maxTxCostCapWei !== "bigint" || plan.maxTxCostCapWei <= 0n) return "PLAN_COST_CAP_REQUIRED";
  if (typeof signerMaxTxCostWei !== "bigint" || signerMaxTxCostWei <= 0n) return "SIGNER_COST_CAP_UNKNOWN";
  if (signerMaxTxCostWei > plan.maxTxCostCapWei) return "SIGNER_COST_CAP_ABOVE_PLAN_CAP";
  return null;
}

const isPlannerRefusal = (err) => err instanceof BackrunEngineRefusal || err instanceof BackrunWiringRefusal || err instanceof LiveSignerError;
const byNetDesc = (a, b) => {
  if (a.netProfitWei !== b.netProfitWei) return b.netProfitWei > a.netProfitWei ? 1 : -1;
  const l = a.netProfitWei * b.gasUnits;
  const r = b.netProfitWei * a.gasUnits;
  if (l !== r) return r > l ? 1 : -1;
  return a.id < b.id ? -1 : a.id > b.id ? 1 : 0;
};

/**
 * W68: plan legal backruns ([targetTx, ourTx] only) against pending whale swaps and standalone 2/3/4-hop dirty-edge
 * flashloan cycles with PR #710's exact-BigInt engine, bid each with the adaptive 45-95 % multi-builder auction bidder
 * and bind our own ApexAtomicFlashExecutorV3.executeFlashSteps call.
 *
 * Only standalone multihop_flash_arb plans (atomic on current state) on a chain with no L1 data fee (1, 999, 43114)
 * become signerPlans. Everything else is planned, scored and reported, never forwarded:
 *   - backrun_whale (BACKRUN_BUNDLE_SIGNER_REQUIRED): evm_live_signer submits a lone [ourTx], never a [targetTx, ourTx]
 *     bundle, so a forwarded whale backrun could be ordered before its target (a frontrun);
 *   - every rollup plan, and any plan with a stated L1 data fee (ROLLUP_SIGNER_L1_FEE_REQUIRED): the L1 fee is whatever
 *     the source states; only the signer can read it for the bytes it signs and count it in its cap and its breaker.
 *
 *   src = { chainId, executor, tokens, poolSteps, stepTargetAllowlist, pools | graphState.pools, poolAllowlist,
 *           dirtyPools | dirtyPoolIds, anchors [{ token, decimals, weiPerTokenWad }], lenders [{ name, feeBps,
 *           liquidity, flashKind, provider }], maxHops, backrunTargets [{ id, pendingSwap, order?, chainId? }],
 *           auctionContext { chainId, baseFeeWei, l1DataFeeWei (every chain off the L1 allowlist), builders, history,
 *           radarPriorBps, maxBidShareBps, revertBudgetRemainingWei, nativeUsdWad, targetBlock }, nativeCycleSizer?,
 *           pricedAtBlock? (BigInt: the block of the graph / anchor snapshot) }
 *
 * Every signer plan carries its chain id, the snapshot block it was priced at (`pricedAtBlock`) and the auction's
 * `targetBlock` when stated; the armed boundary refuses a plan without `pricedAtBlock` (see signerHeadGate).
 *
 * src.tokens is the one token registry ({ SYMBOL | address: { address, decimals } }, see buildTokenIndex): every
 * anchor, loan / profit token and leg token is resolved to its contract address and read from it, whether the source
 * named it by symbol or by address; a token the registry does not hold refuses.
 *
 * Every candidate is scored first; the revert budget (the tighter of src.sharedRevertBudgetWei and
 * auctionContext.revertBudgetRemainingWei) is then spent strictly by exact net (profit per gas on ties), each plan
 * charged its worstCaseTxCostWei: the larger of the planner's quote and what the signer could sign (L1 fee included).
 * Context faults throw; per-candidate faults are rejected one by one. Pure and synchronous; never signs or sends.
 */
export function planKeeperBackrunMultihopOverdrive(src = {}, settings = keeperBackrunMultihopSettings({})) {
  if (!src || typeof src !== "object") brRefuse("INPUT_INVALID", "backrunMultihop must be an object");
  const ctx = normalizeAuctionContext(src, settings);
  // the block of the graph snapshot every candidate is priced at (absent -> its plans are refused at the armed boundary)
  if (src.pricedAtBlock !== undefined && !isBlockNumber(src.pricedAtBlock)) brRefuse("PRICED_AT_BLOCK_INVALID", "pricedAtBlock must be a non-negative BigInt block number");
  const pricedAtBlock = isBlockNumber(src.pricedAtBlock) ? src.pricedAtBlock : undefined;
  // W68 scan price trust: the snapshot block's hash (absent -> SCAN_BLOCK_HASH_UNBOUND at the armed boundary)
  const pricedAtBlockHash = pricedAtBlock !== undefined && src.pricedAtBlockHash !== undefined ? src.pricedAtBlockHash : undefined;
  const pricedAtBaseFeeWei = pricedAtBlock !== undefined && typeof src.pricedAtBaseFeeWei === "bigint" && src.pricedAtBaseFeeWei >= 0n ? src.pricedAtBaseFeeWei : undefined;
  const revertBudgetWei = sharedRevertBudgetOf(src); // a malformed budget refuses; it never reads as unlimited
  const tokens = buildTokenIndex(src.tokens); // one registry keyed by contract address, built from every entry
  const rawPools = Array.isArray(src.pools) ? src.pools : Array.isArray(src.graphState?.pools) ? src.graphState.pools : [];
  // the engine lower-cases address-shaped pool ids and tokens on its own: validate their checksums first
  for (const p of rawPools) {
    if (!p || typeof p !== "object") continue;
    for (const [k, v] of [["id", p.id], ["token0", p.token0], ["token1", p.token1]]) if (typeof v === "string") canonId(v, `pool.${k}`);
  }
  const dirtyPoolIds = Array.isArray(src.dirtyPoolIds) ? src.dirtyPoolIds : Array.isArray(src.dirtyPools) ? src.dirtyPools : [];
  const targets = Array.isArray(src.backrunTargets) ? src.backrunTargets : [];
  if (targets.length > MAX_BACKRUN_TARGETS) brRefuse("TOO_MANY_TARGETS", `at most ${MAX_BACKRUN_TARGETS} backrun targets`);
  const rejected = [];
  const anchors = new Map();
  const anchorAddresses = new Set();
  for (const a of Array.isArray(src.anchors) ? src.anchors : []) {
    const r = resolveAnchor(a, { chainId: ctx.chainId, tokens });
    // one anchor per contract, whether it was named by symbol or by address
    if (anchors.has(r.token) || anchorAddresses.has(r.address)) brRefuse("DUPLICATE_CANONICAL_ID", `anchor ${r.token.slice(0, 48)}`);
    anchorAddresses.add(r.address);
    if (r.engineWeiPerAtomWad <= 0n) {
      rejected.push({ id: `anchor:${r.token.slice(0, 64)}`, reason: "ANCHOR_PRICE_UNDERFLOW" });
      continue;
    }
    anchors.set(r.token, r);
  }
  // lender liquidity keyed canonically, so an EIP-55 checksummed key still reaches the engine's canonical anchor
  const lenders = (Array.isArray(src.lenders) ? src.lenders : []).map((l) => (l && typeof l === "object" && l.liquidity && typeof l.liquidity === "object"
    ? { ...l, liquidity: Object.fromEntries(canonicalKeyMap(l.liquidity, `${String(l.name).slice(0, 32)}.liquidity`)) }
    : l));
  const poolSteps = canonicalKeyMap(src.poolSteps, "poolSteps");
  const poolsById = normalizedPoolsById(rawPools);
  const arbOpts = {
    pools: rawPools, poolAllowlist: src.poolAllowlist, lenders, maxHops: src.maxHops ?? 4n,
    anchors: [...anchors.values()].map((a) => ({ token: a.token, weiPerTokenWad: a.engineWeiPerAtomWad })),
    gasPriceWei: ctx.baseFeeWei, minNetProfitWei: settings.minNetProfitWei, ...(src.maxCycles !== undefined ? { maxCycles: src.maxCycles } : {}),
  };
  const scored = [];
  let considered = 0;

  /** Score one engine cycle exactly (decimals-aware wei, L1 fee, bid, on-chain minProfit floor, binding). */
  const score = ({ id, source, routeKind, cycle, bundle }) => {
    const anchor = anchors.get(cycle.anchor);
    if (!anchor) return rejected.push({ id, reason: "ANCHOR_UNKNOWN" });
    const l1 = ctx.l1DataFeeWei;
    const grossProfitWei = anchor.weiOf(cycle.grossProfit);
    const netProfitWei = grossProfitWei - cycle.gasUnits * ctx.baseFeeWei - l1;
    if (netProfitWei <= 0n || netProfitWei < settings.minNetProfitWei) return rejected.push({ id, reason: "NON_POSITIVE_NET_AFTER_FEES" });
    const bid = quoteAuction({ ctx, settings, chainId: ctx.chainId, netProfitWei, gasUnits: cycle.gasUnits, baseFeeWei: ctx.baseFeeWei, l1DataFeeWei: l1 });
    if (!bid.ok) return rejected.push({ id, reason: bid.reason });
    // on-chain floor: even if the realised profit slips to minProfit, it still pays the L1 fee + the L2 worst case + the
    // owner's minimum net (rounded up into profit-token atoms)
    const floorAtoms = anchor.atomsCeil(l1 + bid.l2WorstCaseWei + settings.minNetProfitWei);
    if (floorAtoms > cycle.grossProfit) return rejected.push({ id, reason: "MIN_PROFIT_FLOOR_UNREACHABLE" });
    const live = buildBackrunMultihopLivePlan({
      cycle, chainId: ctx.chainId, executor: src.executor, tokens, poolSteps, pools: poolsById, lenders,
      stepTargetAllowlist: src.stepTargetAllowlist, weiPerTokenWad: anchor.weiPerTokenWad, decimals: anchor.decimals, minProfitFloor: floorAtoms,
      l1DataFeeWei: l1, minNetProfitWei: settings.minNetProfitWei,
    });
    // Charged to the revert budget: never less than the planner's own quote, never more than the cap. For every
    // transaction it signs the signer holds gasLimit x (windowBaseFee + priority) < the profit it spends from
    // (<= netProfitWei) and maxFeePerGas <= 2 x windowBaseFee + priority, so gasLimit x maxFeePerGas < 2 x netProfitWei;
    // and it refuses gasLimit x maxFeePerGas above its own cost cap, which the forwarding gate holds <= this cap.
    const l2AllowanceWei = settings.maxTxCostCapWei - l1; // > 0: quoteAuction refused the candidate otherwise
    const signerL2WorstWei = 2n * netProfitWei < l2AllowanceWei ? 2n * netProfitWei : l2AllowanceWei;
    const worstCaseTxCostWei = l1 + signerL2WorstWei > bid.revertExposureWei ? l1 + signerL2WorstWei : bid.revertExposureWei;
    let fanout = null;
    if (bundle && ctx.builders.length && ctx.targetBlock !== null) {
      fanout = buildMultiBuilderFanoutPlan({ bundle, builders: ctx.builders, targetBlock: ctx.targetBlock });
    }
    // shadow-only unless the signer's own checks already bound the transaction (see backrunSignerForwardRefusal)
    const shadowReason = bundle !== null ? "BACKRUN_BUNDLE_SIGNER_REQUIRED" : !ctx.isL1 || l1 !== 0n ? "ROLLUP_SIGNER_L1_FEE_REQUIRED" : null;
    const forwardable = shadowReason === null;
    scored.push({
      id, source, routeKind, hops: cycle.hops, anchor: cycle.anchor, netProfitWei, gasUnits: cycle.gasUnits, minProfit: live.minProfit,
      borrowAmount: cycle.borrowAmount, engine: nativeParity(src.nativeCycleSizer, cycle), bid, forwardable, standalone: bundle === null,
      worstCaseTxCostWei,
      ...(forwardable ? {} : { shadowReason }),
      ...(bundle ? { backrun: { placement: bundle.placement, order: [ROLE_TARGET, ROLE_OURS], targetTxHash: bundle.txs[0].txHash } } : {}),
      ...(fanout ? { fanout: { clientId: fanout.clientId, builders: fanout.builders.map((b) => b.builder) } } : {}),
      signerPlan: {
        ...live,
        id: `${source}:${id}`,
        source,
        // the exact decimals-aware net after the gas model and the L1 data fee, before the bid: the same number the
        // runner ranks on, so the signer session's own best-first order agrees with it (it is never clamped)
        expectedProfitWei: netProfitWei,
        priorityFeeHintWei: bid.priorityFeeHintWei,
        worstCaseTxCostWei,
        // read by the forwarding gate: the plan's own per-transaction cost cap and its stated L1 data fee
        maxTxCostCapWei: settings.maxTxCostCapWei,
        l1DataFeeWei: l1,
        // read by the armed boundary (signerHeadGate): the snapshot block that priced it and the block it targets
        ...(pricedAtBlock !== undefined ? { pricedAtBlock } : {}),
        ...(pricedAtBlockHash !== undefined ? { pricedAtBlockHash } : {}),
        ...(pricedAtBaseFeeWei !== undefined ? { pricedAtBaseFeeWei } : {}),
        ...(ctx.targetBlock !== null ? { targetBlock: ctx.targetBlock } : {}),
      },
    });
    return null;
  };

  for (const t of targets) {
    considered += 1;
    const id = typeof t?.id === "string" && t.id.length > 0 && t.id.length <= 96 ? t.id : null;
    if (!id) {
      rejected.push({ id: null, reason: "BAD_TARGET_ID" });
      continue;
    }
    try {
      if (t.chainId !== undefined && t.chainId !== ctx.chainId) brRefuse("CHAIN_ID_MISMATCH", `target chain ${String(t.chainId).slice(0, 12)}`);
      assertTargetIsBackrunOnly(t);
      for (const [k, v] of [["poolId", t.pendingSwap?.poolId], ["tokenIn", t.pendingSwap?.tokenIn]]) if (typeof v === "string") canonId(v, `pendingSwap.${k}`);
      const r = planPendingWhaleSwapBackrun({ pendingSwap: t.pendingSwap, ...arbOpts });
      if (r.status !== "PLANNED") {
        rejected.push({ id, reason: r.status });
        continue;
      }
      assertBackrunOnlyOrder(r.bundle);
      score({ id, source: "backrun_whale", routeKind: `WHALE_BACKRUN_${r.opportunity.hops}HOP`, cycle: r.opportunity, bundle: r.bundle });
    } catch (err) {
      if (!isPlannerRefusal(err)) throw err;
      rejected.push({ id, reason: refusalCode(err) });
    }
  }

  if (dirtyPoolIds.length) {
    considered += 1;
    try {
      const r = findBestMultiHopFlashArb({ ...arbOpts, dirtyPoolIds, topK: MAX_STANDALONE_ARBS });
      if (!r.best) rejected.push({ id: "standalone", reason: "NO_EDGE" });
      for (const cycle of r.ranked.filter(Boolean)) {
        const id = `${cycle.anchor}:${cycle.path.map((e) => e.poolId).join(">")}`.slice(0, 160);
        try {
          score({ id, source: "multihop_flash_arb", routeKind: `FLASH_ARB_${cycle.hops}HOP`, cycle, bundle: null });
        } catch (err) {
          if (!isPlannerRefusal(err)) throw err;
          rejected.push({ id, reason: refusalCode(err) });
        }
      }
    } catch (err) {
      if (!isPlannerRefusal(err)) throw err;
      rejected.push({ id: "standalone", reason: refusalCode(err) });
    }
  }

  // budget only after every candidate is scored: strictly highest exact net first, so a small one never starves a large one
  scored.sort(byNetDesc);
  let budget = revertBudgetWei;
  const accepted = [];
  const usedAnchors = new Set();
  for (const s of scored) {
    if (s.standalone) {
      // one standalone arb per anchor token per cycle (the signer keeps one in flight per chain anyway); a shadow-only
      // rollup arb is budgeted the same way, so its telemetry shows what would be forwarded
      if (usedAnchors.has(s.anchor)) {
        rejected.push({ id: s.id, reason: "ANCHOR_ALREADY_PLANNED" });
        continue;
      }
      if (budget !== null) {
        if (s.worstCaseTxCostWei > budget) {
          rejected.push({ id: s.id, reason: "REVERT_BUDGET_EXHAUSTED" });
          continue;
        }
        budget -= s.worstCaseTxCostWei;
      }
      usedAnchors.add(s.anchor);
    }
    accepted.push(s);
  }
  const forwarded = accepted.filter((a) => a.forwardable);
  return {
    schema: BACKRUN_MULTIHOP_SCHEMA,
    liveBroadcastCapable: false,
    liveForwarding: settings.liveForwarding === true,
    chainId: ctx.chainId,
    builders: ctx.builderNames,
    considered,
    rejected,
    accepted,
    shadowOnlyBackrunCount: accepted.filter((a) => a.shadowReason === "BACKRUN_BUNDLE_SIGNER_REQUIRED").length,
    shadowOnlyRollupCount: accepted.filter((a) => a.shadowReason === "ROLLUP_SIGNER_L1_FEE_REQUIRED").length,
    signerPlans: forwarded.map((a) => a.signerPlan),
  };
}

/** Status-file view: counts, reasons, winning route, bid bps and expected net; no calldata, no bindings, no URLs. */
export function summarizeBackrunMultihop(o) {
  if (!o || typeof o !== "object") return null;
  if (o.error) return { schema: BACKRUN_MULTIHOP_SCHEMA, error: o.error, plannedCount: 0, acceptedCount: 0, shadowOnlyBackrunCount: 0, shadowOnlyRollupCount: 0, rejected: [], signerPlanIds: [], signerGateRefused: [] };
  const view = (a) => (a
    ? { id: a.signerPlan.id, routeKind: a.routeKind, hops: a.hops, engine: a.engine, bidShareBps: a.bid.bidShareBps,
      priorityFeeHintWei: a.bid.priorityFeeHintWei, coinbaseMode: a.bid.coinbaseMode, revertExposureWei: a.bid.revertExposureWei,
      worstCaseTxCostWei: a.worstCaseTxCostWei, expectedNetWei: a.netProfitWei, ...(a.forwardable ? {} : { shadowReason: a.shadowReason, order: a.backrun?.order ?? null }) }
    : null);
  return {
    schema: o.schema,
    liveForwarding: o.liveForwarding,
    chainId: o.chainId,
    builders: o.builders,
    plannedCount: o.considered,
    acceptedCount: o.accepted.length,
    shadowOnlyBackrunCount: o.shadowOnlyBackrunCount,
    shadowOnlyRollupCount: o.shadowOnlyRollupCount,
    rejected: o.rejected.map((r) => ({ id: r.id, reason: r.reason })),
    winning: view(o.accepted[0] ?? null),
    winningForwardable: view(o.accepted.find((a) => a.forwardable) ?? null),
    // every accepted plan that is planning-only (whale backruns and rollup plans), each with its shadowReason
    shadowBackruns: o.accepted.filter((a) => !a.forwardable).map(view),
    signerPlanIds: o.signerPlans.map((p) => p.id),
    // planner signer plans the armed session's forwarding gate refused this cycle (e.g. SIGNER_COST_CAP_ABOVE_PLAN_CAP)
    signerGateRefused: Array.isArray(o.signerGateRefused) ? o.signerGateRefused.map((r) => ({ id: r.id, reason: r.reason })) : [],
    // W69: what the live source read at the scan block (pool / lender counts and each dropped pool or lender, with why)
    ...(o.liveInputs ? { liveInputs: o.liveInputs } : {}),
  };
}

/**
 * W68: one ranked list of live plans from the cascade and the backrun / multi-hop planners. Strictly by exact BigInt
 * net profit (ties: higher profit per gas, then id); a supplied shared revert budget is spent in that order by each
 * plan's worst-case cost, and a plan that no longer fits is dropped (REVERT_BUDGET_EXHAUSTED). null / undefined mean
 * "no budget"; any other value must be a non-negative BigInt (REVERT_BUDGET_INVALID: never read as unlimited).
 * W69 round 2 P1-1 (defense in depth): `scanHeads` is the armed boundary's own map (see cycleScanStatus). A plan whose
 * chain's cycle scan FAILED (it threw, or its head was refused: staleReason) is one signerHeadGate refuses SCAN_FAILED
 * by the same predicate, so it never competes: it is ranked after every other plan, spends no budget, and is passed on
 * only so the boundary records that refusal (`unranked`). A phantom plan from a stale chain can never starve a live one.
 */
export function rankKeeperOverdrivePlans({ candidates = [], revertBudgetRemainingWei = null, scanHeads = null } = {}) {
  if (revertBudgetRemainingWei !== null && revertBudgetRemainingWei !== undefined && (typeof revertBudgetRemainingWei !== "bigint" || revertBudgetRemainingWei < 0n)) {
    brRefuse("REVERT_BUDGET_INVALID", "revertBudgetRemainingWei must be a non-negative BigInt");
  }
  const valid = candidates.filter((c) => c && typeof c.netProfitWei === "bigint" && c.netProfitWei > 0n && typeof c.gasUnits === "bigint" && c.gasUnits > 0n);
  const scanFailed = (c) => {
    const cid = c.plan?.chainId;
    if (!(scanHeads instanceof Map) || !scanHeads.has(cid)) return false;
    return typeof scanHeads.get(cid) !== "bigint";
  };
  const unrankedList = valid.filter(scanFailed);
  const list = valid.filter((c) => !scanFailed(c));
  list.sort((a, b) => {
    if (a.netProfitWei !== b.netProfitWei) return b.netProfitWei > a.netProfitWei ? 1 : -1;
    const l = a.netProfitWei * b.gasUnits;
    const r = b.netProfitWei * a.gasUnits;
    if (l !== r) return r > l ? 1 : -1;
    const [x, y] = [String(a.plan.id), String(b.plan.id)];
    return x < y ? -1 : x > y ? 1 : 0;
  });
  let budget = typeof revertBudgetRemainingWei === "bigint" ? revertBudgetRemainingWei : null;
  const plans = [];
  const dropped = [];
  for (const c of list) {
    const worst = typeof c.worstCaseTxCostWei === "bigint" ? c.worstCaseTxCostWei : null;
    if (budget !== null) {
      if (worst === null || worst > budget) {
        dropped.push({ id: c.plan.id, reason: "REVERT_BUDGET_EXHAUSTED" });
        continue;
      }
      budget -= worst;
    }
    plans.push(c.plan);
  }
  const unranked = unrankedList.map((c) => ({ id: c.plan.id, reason: "SCAN_FAILED" }));
  for (const c of unrankedList) plans.push(c.plan);
  return { plans, dropped, ids: plans.map((p) => p.id), ...(unranked.length ? { unranked } : {}) };
}

// -----------------------------------------------------------------------------
// CLI Entrypoint
// -----------------------------------------------------------------------------

/**
 * W67 KEEPERS-A: the keepers_evm live spec with the dynamic profit-share priority ceiling. keeperLiveSpec defaults the
 * Ethereum / Base tip cap to 2 / 0.05 gwei, which loses every contested auction; when the owner has NOT set
 * KEEPER_ETH_MAX_PRIORITY_GWEI / KEEPER_BASE_MAX_PRIORITY_GWEI the ceiling becomes KEEPER_DYNAMIC_PRIORITY_CEILING_GWEI
 * (500 / 50 gwei). An explicit value (e.g. KEEPER_ETH_MAX_PRIORITY_GWEI=2) or KEEPER_MAX_PRIORITY_GWEI_<id> still wins.
 * The bid itself is KEEPER_PRIORITY_BID_BPS of the simulated net; the per-transaction cost cap stays the bound.
 */
export function keeperDynamicBidSpec(env = {}) {
  const base = baseKeeperLiveSpec(env);
  const explicit = { 1: env.KEEPER_ETH_MAX_PRIORITY_GWEI, 8453: env.KEEPER_BASE_MAX_PRIORITY_GWEI };
  return {
    ...base,
    // keepers read KEEPER_*_MAX_GAS_GWEI / KEEPER_MAX_FEE_GWEI_<id> as the base-fee cap; the tip rides on top (opt-in)
    maxFeeCapsBaseOnly: true,
    capDefaults: (cid, e) => {
      const caps = { ...(base.capDefaults ? base.capDefaults(cid, e) ?? {} : {}) };
      const ceiling = KEEPER_DYNAMIC_PRIORITY_CEILING_GWEI[cid];
      if (ceiling && !String(explicit[cid] ?? "").trim()) caps.maxPriorityGwei = ceiling;
      return caps;
    },
  };
}

/** The armed plane's keeper spec (keepers_evm live spec + the W67 dynamic ceiling). */
const keeperLiveSpec = keeperDynamicBidSpec;

const SEL_BALANCE_OF = functionSelector("balanceOf(address)");
const SEL_PEGKEEPER_POOL = functionSelector("pool()");
const SEL_VAT_DAI = functionSelector("dai(address)");
const addrWord = (a) => String(a).toLowerCase().replace(/^0x/, "").padStart(64, "0");
const posBig = (v) => {
  try {
    const b = typeof v === "bigint" ? v : BigInt(String(v));
    return b > 0n ? b : null;
  } catch {
    return null;
  }
};

/**
 * W67 KEEPERS-A-2: attach a realised-reward probe to each keeper plan so the signer can charge a mined transaction that
 * succeeded but delivered less than its gas. Sky Dog.bark / Clipper.redo pay the keeper through vat.suck into
 * vat.dai(kpr) (rad, 1e45 = 1 DAI; valued at $1 like the plan): wei = rad x 1e18 / (1e27 x ethUsdWad), probed only
 * when KEEPER_SKY_VAT_ADDRESS is configured. PegKeeperV2.update(beneficiary) pays LP tokens of its Curve pool, a
 * DIFFERENT contract from the PegKeeper (plan.to): lpToken.balanceOf(beneficiary), scaled exactly as the plan's profit
 * (explicit reward price, else the scan's ratio). `lpTokenFor` maps a PegKeeper address to its LP token (see
 * resolvePegKeeperLpTokens); without one, or when it equals the PegKeeper itself, the plan stays unprobed.
 * A plan without a usable probe is left as it was (the signer then accounts it as before).
 */
export function attachKeeperRealizedProbes({ plans = [], keepers = null, beneficiary, ethPriceUsdWad, vatAddress = null, lpTokenFor = new Map() }) {
  if (!isValidAddress(beneficiary) || typeof ethPriceUsdWad !== "bigint" || ethPriceUsdWad <= 0n) return plans;
  const vat = isValidAddress(vatAddress) ? String(vatAddress).toLowerCase() : null;
  // Review r2 P2-1: match each PegKeeper plan to the READY opportunity for the same PegKeeper address (the plan's `to`),
  // never by pool id alone, and never let a SKIP row stand in for a ready one.
  const pegByAddress = new Map();
  for (const o of keepers?.curve_pegkeeper_v2?.opportunities ?? []) {
    if (o?.action === "SIMULATED_READY" && isValidAddress(o.poolAddress)) pegByAddress.set(String(o.poolAddress).toLowerCase(), o);
  }
  return plans.map((p) => {
    if ((p.source === "sky_dog_bark" || p.source === "sky_clipper_redo") && vat) {
      return { ...p, realizedProbe: { to: vat, data: `${SEL_VAT_DAI}${addrWord(beneficiary)}`, scaleNum: WAD, scaleDen: 10n ** 27n * ethPriceUsdWad } };
    }
    if (p.source === "curve_pegkeeper_v2") {
      if (!isValidAddress(p.to)) return p;
      const o = pegByAddress.get(String(p.to).toLowerCase());
      if (!o || `curve_pegkeeper_v2:${o.poolId}` !== p.id) return p;
      const lp = lpTokenFor.get(String(p.to).toLowerCase());
      if (!isValidAddress(lp) || String(lp).toLowerCase() === String(p.to).toLowerCase()) return p; // never balanceOf on the PegKeeper
      const dec = o.rewardDecimals !== undefined && o.rewardDecimals !== null ? Number(o.rewardDecimals) : null;
      const price = posBig(o.rewardTokenPriceUsdWad);
      let scale = null;
      if (dec !== null && Number.isSafeInteger(dec) && dec >= 0 && dec <= 36 && price) {
        scale = { scaleNum: price * WAD, scaleDen: 10n ** BigInt(dec) * ethPriceUsdWad };
      } else {
        const raw = posBig(o.simReturnedProfitRaw ?? o.estimatedCallerProfitRaw);
        const usd = posBig(o.grossRewardUsdWad);
        if (raw && usd) scale = { scaleNum: usd * WAD, scaleDen: raw * ethPriceUsdWad };
      }
      return scale ? { ...p, realizedProbe: { to: String(lp).toLowerCase(), data: `${SEL_BALANCE_OF}${addrWord(beneficiary)}`, ...scale } } : p;
    }
    return p;
  });
}

/**
 * W67 KEEPERS-A-2: PegKeeper address -> Curve LP token. An explicit pool row `lpTokenAddress` (KEEPER_PEGKEEPER_POOLS_JSON)
 * wins; otherwise PegKeeperV2.pool() is read once (eth_call, cached on success). An answer that is not a valid address,
 * or that names the PegKeeper itself, is ignored (the plan stays unprobed, never mis-probed).
 */
export async function resolvePegKeeperLpTokens({ pools = [], pegKeepers = [], ethCall, cache = new Map() }) {
  const lower = (a) => String(a).toLowerCase();
  for (const row of Array.isArray(pools) ? pools : []) {
    const pk = row?.address;
    const lp = row?.lpTokenAddress;
    if (isValidAddress(pk) && isValidAddress(lp) && lower(lp) !== lower(pk)) cache.set(lower(pk), lower(lp));
  }
  for (const pk of pegKeepers) {
    if (!isValidAddress(pk) || cache.has(lower(pk)) || typeof ethCall !== "function") continue;
    try {
      const ret = String(await ethCall({ to: lower(pk), data: SEL_PEGKEEPER_POOL }));
      if (!/^0x0{24}[0-9a-fA-F]{40}$/.test(ret.slice(0, 66)) || ret.length < 66) continue;
      const lp = `0x${ret.slice(26, 66).toLowerCase()}`;
      if (isValidAddress(lp) && lp !== lower(pk)) cache.set(lower(pk), lp);
    } catch {
      // unresolved this cycle: the plan stays unprobed
    }
  }
  return cache;
}

/**
 * W69 round 2 (PR #776 review P1-2): armed-startup membership proof for every configured PegKeeper. The call policy
 * allows PegKeeperV2.update() on every configured row, so a tampered or attacker-pointed row would otherwise let the
 * signer pay for calls to an arbitrary contract. Before the armed session signs anything, each of the session's
 * chain-1 read clients (chain-verified, one per configured read URL: two providers when the session has them) is asked,
 * at its own pinned head, exactly what the generator walks:
 *   crvUSD.minter() = ControllerFactory, factory.stablecoin() == crvUSD, factory.controllers(i) for i < n_collaterals(),
 *   controller.monetary_policy(), policy.peg_keepers(i) until the zero address (or an error, which only shortens the
 *   list: membership can then only be refused, never granted),
 * plus PegKeeper.pool() for every configured row. Every row must be listed by some monetary policy and its pool() must
 * equal its lpTokenAddress, on EVERY read client; anything else (an unreadable step, a disagreement, no read client)
 * throws PEGKEEPER_NOT_VERIFIED. Sequential round trips per client: head, minter, stablecoin+n_collaterals, controllers,
 * monetary_policy, then one per 8 peg_keepers indexes (1 for crvUSD today): ~6 RTTs, clients in parallel; pool() reads
 * overlap the walk. A one-time startup cost, never on the scan or signing hot path.
 */
export const CRVUSD_MAINNET = "0xf939e0a03fb07f59a73314e73794be0e57ac1b4e";
export const PEGKEEPER_VERIFY_MAX_CONTROLLERS = 64;
export const PEGKEEPER_VERIFY_MAX_PER_POLICY = 32;
const PK_SEL = Object.freeze({
  minter: functionSelector("minter()"),
  stablecoin: functionSelector("stablecoin()"),
  nCollaterals: functionSelector("n_collaterals()"),
  controllers: functionSelector("controllers(uint256)"),
  monetaryPolicy: functionSelector("monetary_policy()"),
  pegKeepers: functionSelector("peg_keepers(uint256)"),
});
const uintArg = (n) => BigInt(n).toString(16).padStart(64, "0");

export async function verifyPegKeeperMembership({ pools = [], probes = [], crvusd = CRVUSD_MAINNET }) {
  const rows = Array.isArray(pools) ? pools : [];
  if (!rows.length) return { verified: 0, clients: 0 };
  const fail = (why) => new LiveSignerError("PEGKEEPER_NOT_VERIFIED", why);
  const list = (Array.isArray(probes) ? probes : []).filter((p) => p && typeof p.call === "function");
  if (!list.length) throw fail("no chain-1 read client to prove PegKeeper membership");
  const want = String(crvusd).toLowerCase();
  const verifyOne = async (probe, idx) => {
    let head;
    try {
      head = await readMaxSignerHead([probe], 1);
    } catch (err) {
      throw fail(`read client ${idx}: head unreadable (${errText(err, 80)})`);
    }
    const tag = `0x${head.toString(16)}`;
    const call = async (to, data, what) => {
      let ret;
      try {
        ret = String(await probe.call("eth_call", [{ to, data }, tag], { pinned: true }));
      } catch (err) {
        throw fail(`read client ${idx}: ${what} unreadable (${errText(err, 80)})`);
      }
      if (!/^0x[0-9a-fA-F]{64}/.test(ret)) throw fail(`read client ${idx}: ${what} answered no word`);
      return ret.slice(0, 66).toLowerCase();
    };
    const addr = async (to, data, what) => {
      const w = await call(to, data, what);
      if (!/^0x0{24}[0-9a-f]{40}$/.test(w)) throw fail(`read client ${idx}: ${what} is not an address word`);
      return `0x${w.slice(26)}`;
    };
    const pools = Promise.all(rows.map((r) => addr(r.address, SEL_PEGKEEPER_POOL, `pool() of ${maskAddress(r.address)}`)));
    pools.catch(() => {}); // awaited below; never an unhandled rejection while the walk runs
    const factory = await addr(want, PK_SEL.minter, "crvUSD.minter()");
    if (factory === ZERO_ADDRESS) throw fail(`read client ${idx}: crvUSD.minter() is the zero address`);
    const [stable, nWord] = await Promise.all([addr(factory, PK_SEL.stablecoin, "factory.stablecoin()"), call(factory, PK_SEL.nCollaterals, "factory.n_collaterals()")]);
    if (stable !== want) throw fail(`read client ${idx}: crvUSD.minter().stablecoin() is not crvUSD`);
    const n = BigInt(nWord);
    if (n < 1n || n > BigInt(PEGKEEPER_VERIFY_MAX_CONTROLLERS)) throw fail(`read client ${idx}: n_collaterals() = ${n} outside [1, ${PEGKEEPER_VERIFY_MAX_CONTROLLERS}]`);
    const controllers = await Promise.all(Array.from({ length: Number(n) }, (_, i) => addr(factory, `${PK_SEL.controllers}${uintArg(i)}`, `factory.controllers(${i})`)));
    const policies = [...new Set(await Promise.all(controllers.map((c) => addr(c, PK_SEL.monetaryPolicy, `monetary_policy() of controller ${maskAddress(c)}`))))].filter((p) => p !== ZERO_ADDRESS);
    const listed = new Set();
    await Promise.all(policies.map(async (policy) => {
      for (let start = 0; start < PEGKEEPER_VERIFY_MAX_PER_POLICY; start += 8) {
        const got = await Promise.all(Array.from({ length: 8 }, (_, k) => addr(policy, `${PK_SEL.pegKeepers}${uintArg(start + k)}`, "peg_keepers(i)").catch(() => ZERO_ADDRESS)));
        const end = got.indexOf(ZERO_ADDRESS);
        for (const pk of end < 0 ? got : got.slice(0, end)) listed.add(pk);
        if (end >= 0) return;
      }
    }));
    rows.forEach((r, i) => {
      if (!listed.has(String(r.address).toLowerCase())) throw fail(`read client ${idx}: ${maskAddress(r.address)} (row ${i}) is not a crvUSD monetary policy PegKeeper`);
    });
    const lps = await pools;
    rows.forEach((r, i) => {
      if (lps[i] !== String(r.lpTokenAddress).toLowerCase()) throw fail(`read client ${idx}: pool() of ${maskAddress(r.address)} (row ${i}) is not its lpTokenAddress`);
    });
    return listed.size;
  };
  await Promise.all(list.map((p, i) => verifyOne(p, i)));
  return { verified: rows.length, clients: list.length };
}

/**
 * W69 (Sky targets): armed-startup proof for every Sky clipper row. Each row adds a chain-1 Clipper.redo rule to the
 * call policy, so a tampered or attacker-pointed row would otherwise let the signer pay gas to call `redo` on an
 * arbitrary contract. Before the armed session signs anything, each chain-1 read client (chain-verified, one per
 * configured read URL) is asked at its own pinned head, starting from the pinned Sky ChainLog address (the root of
 * trust: never an env value):
 *   ChainLog.getAddress("CHANGELOG") == ChainLog; Dog = getAddress("MCD_DOG"), Vat = getAddress("MCD_VAT"),
 *   Spotter = getAddress("MCD_SPOT"); a configured KEEPER_SKY_DOG_ADDRESS / _VAT_ADDRESS / _SPOTTER_ADDRESS must equal
 *   them; then per row: getAddress(row.chainlogKey) == clipper, Dog.ilks(ilk).clip == clipper (the Dog liquidates this
 *   ilk through exactly this clipper), Clipper.ilk() == ilk, Clipper.dog() == Dog and Clipper.vat() == Vat.
 * Any unreadable step, mismatch or missing read client throws SKY_CLIPPER_NOT_VERIFIED (the session closes; the runner
 * exits 2, nothing signed). Sequential round trips per client: head, the CHANGELOG / Dog / Vat / Spotter keys, then all
 * row reads in parallel (~3 RTTs; clients in parallel). A one-time startup cost, never on the scan or signing path.
 */
export const SKY_CHAINLOG_MAINNET = "0xda0ab1e0017debcd72be8599041a2aa3ba7e740f";
const SKY_SEL = Object.freeze({
  getAddress: functionSelector("getAddress(bytes32)"),
  dogIlks: functionSelector("ilks(bytes32)"),
  clipIlk: functionSelector("ilk()"),
  clipDog: functionSelector("dog()"),
  clipVat: functionSelector("vat()"),
});
/** ASCII (<= 32 bytes) -> bytes32 word, right-padded with zeros. */
export const asciiBytes32Word = (s) => {
  const hex = Buffer.from(String(s), "ascii").toString("hex");
  if (hex.length > 64) throw new RangeError("longer than 32 bytes");
  return hex.padEnd(64, "0");
};

export async function verifySkyClippers({ rows = [], probes = [], chainlog = SKY_CHAINLOG_MAINNET, env = {} }) {
  const list = Array.isArray(rows) ? rows : [];
  if (!list.length) return { verified: 0, clients: 0 };
  const fail = (why) => new LiveSignerError("SKY_CLIPPER_NOT_VERIFIED", why);
  const clients = (Array.isArray(probes) ? probes : []).filter((p) => p && typeof p.call === "function");
  if (!clients.length) throw fail("no chain-1 read client to prove the Sky clippers");
  const root = String(chainlog).toLowerCase();
  const configured = { MCD_DOG: env.KEEPER_SKY_DOG_ADDRESS, MCD_VAT: env.KEEPER_SKY_VAT_ADDRESS, MCD_SPOT: env.KEEPER_SKY_SPOTTER_ADDRESS };
  const verifyOne = async (probe, idx) => {
    let head;
    try {
      head = await readMaxSignerHead([probe], 1);
    } catch (err) {
      throw fail(`read client ${idx}: head unreadable (${errText(err, 80)})`);
    }
    const tag = `0x${head.toString(16)}`;
    const word = async (to, data, what) => {
      let ret;
      try {
        ret = String(await probe.call("eth_call", [{ to, data }, tag], { pinned: true }));
      } catch (err) {
        throw fail(`read client ${idx}: ${what} unreadable (${errText(err, 80)})`);
      }
      if (!/^0x[0-9a-fA-F]{64}/.test(ret)) throw fail(`read client ${idx}: ${what} answered no word`);
      return ret.slice(0, 66).toLowerCase();
    };
    const addr = async (to, data, what) => {
      const w = await word(to, data, what);
      if (!/^0x0{24}[0-9a-f]{40}$/.test(w)) throw fail(`read client ${idx}: ${what} is not an address word`);
      return `0x${w.slice(26)}`;
    };
    const key = (k) => addr(root, `${SKY_SEL.getAddress}${asciiBytes32Word(k)}`, `ChainLog.getAddress("${k}")`);
    const [self, dog, vat, spot] = await Promise.all([key("CHANGELOG"), key("MCD_DOG"), key("MCD_VAT"), key("MCD_SPOT")]);
    if (self !== root) throw fail(`read client ${idx}: ChainLog.getAddress("CHANGELOG") is not the pinned ChainLog`);
    for (const [k, got] of [["MCD_DOG", dog], ["MCD_VAT", vat], ["MCD_SPOT", spot]]) {
      if (got === ZERO_ADDRESS) throw fail(`read client ${idx}: ChainLog ${k} is the zero address`);
      const want = String(configured[k] ?? "").trim().toLowerCase();
      if (want && want !== got) throw fail(`read client ${idx}: the configured ${k === "MCD_SPOT" ? "KEEPER_SKY_SPOTTER_ADDRESS" : `KEEPER_SKY_${k.slice(4)}_ADDRESS`} is not the ChainLog ${k}`);
    }
    await Promise.all(list.map(async (r, i) => {
      const clip = String(r.clipper).toLowerCase();
      const ilkWord = asciiBytes32Word(r.ilk);
      const at = `read client ${idx}: row ${i} (${r.ilk}, ${maskAddress(clip)})`;
      // The ChainLog and the Dog (both reached from the pinned root) vouch first: a row they do not name is refused
      // before its own address is ever called.
      const [named, dogClip] = await Promise.all([key(r.chainlogKey), addr(dog, `${SKY_SEL.dogIlks}${ilkWord}`, `Dog.ilks(${r.ilk}).clip`)]);
      if (named !== clip) throw fail(`${at}: ChainLog ${r.chainlogKey} is not this clipper`);
      if (dogClip !== clip) throw fail(`${at}: Dog.ilks(ilk).clip is not this clipper`);
      const [clipIlk, clipDog, clipVat] = await Promise.all([
        word(clip, SKY_SEL.clipIlk, `ilk() of ${maskAddress(clip)}`),
        addr(clip, SKY_SEL.clipDog, `dog() of ${maskAddress(clip)}`),
        addr(clip, SKY_SEL.clipVat, `vat() of ${maskAddress(clip)}`),
      ]);
      if (clipIlk !== `0x${ilkWord}`) throw fail(`${at}: Clipper.ilk() is not ${r.ilk}`);
      if (clipDog !== dog) throw fail(`${at}: Clipper.dog() is not the ChainLog MCD_DOG`);
      if (clipVat !== vat) throw fail(`${at}: Clipper.vat() is not the ChainLog MCD_VAT`);
    }));
  };
  await Promise.all(clients.map((p, i) => verifyOne(p, i)));
  return { verified: list.length, clients: clients.length };
}

/** A plan may reach the signer only while the signer's head is at most this many blocks past the block it was priced at. */
export const SCAN_SIGNER_MAX_HEAD_DRIFT_BLOCKS = 3n;
/** A plan may be priced at most this many blocks past the signer's head (the propagation race: its source saw the next block first). */
export const SCAN_SIGNER_MAX_HEAD_LEAD_BLOCKS = 1n;

/**
 * The cycle scan of one chain as the armed boundary reads it (see runKeeperCycle): undefined = no scan configured;
 * a BigInt = the head block it was opened on (fresh); { failed } = it threw, or its head was refused as not fresh.
 */
async function cycleScanStatus(scanP) {
  if (!scanP) return undefined;
  try {
    const scan = await scanP;
    if (scan?.staleReason) return { failed: `HEAD_${String(scan.staleReason).slice(0, 48)}` };
    return typeof scan?.block?.number === "bigint" ? scan.block.number : { failed: "NO_HEAD" };
  } catch (err) {
    return { failed: errText(err, 100) };
  }
}

/** Multicall3's own views in ONE aggregate3: the chain id and block number the answering backend executes at. */
const SIGNER_HEAD_BATCH = encodeAggregate3([
  { target: MULTICALL3_ADDRESS, allowFailure: false, callData: MULTICALL3_GET_CHAIN_ID_SELECTOR },
  { target: MULTICALL3_ADDRESS, allowFailure: false, callData: MULTICALL3_GET_BLOCK_NUMBER_SELECTOR },
  // (the scans' third attestation read, unused here: it keeps the batch the shape every attesting node fixture knows)
  { target: MULTICALL3_ADDRESS, allowFailure: false, callData: MULTICALL3_GET_LAST_BLOCK_HASH_SELECTOR },
]);

/**
 * The signer-side head of `chainId`: `Multicall3.aggregate3([getChainId(), getBlockNumber()])` at "latest" on EVERY
 * read URL of the armed chain (`probes`: one read client per URL), all in parallel. An answer from another chain id
 * (or a malformed one) is refused; the head is the HIGHEST chain-verified block number, so a lagging or load-balanced
 * replica can only make the gate stricter. Throws SCAN_SIGNER_HEAD_UNREADABLE when no URL answers a chain-verified
 * head, and on a chain whose Multicall3 `block.number` is not the chain's own (Arbitrum Nitro: the parent chain's).
 */
export async function readMaxSignerHead(probes, chainId) {
  const want = BigInt(chainId);
  const unreadable = (detail) => Object.assign(new Error(`SCAN_SIGNER_HEAD_UNREADABLE: chain ${want}: ${detail}`), { code: "SCAN_SIGNER_HEAD_UNREADABLE" });
  if (MULTICALL3_ATTESTATION_EXCEPTIONS.get(want)?.blockNumber === "PARENT_CHAIN") throw unreadable("Multicall3 block.number is the parent chain's");
  const list = Array.isArray(probes) ? probes.filter((p) => p && typeof p.call === "function") : [];
  if (!list.length) throw unreadable("no read URL");
  const answers = await Promise.allSettled(list.map((p) => p.call("eth_call", [{ to: MULTICALL3_ADDRESS.toLowerCase(), data: SIGNER_HEAD_BATCH }, "latest"])));
  let head = null;
  let wrongChain = 0;
  let failed = 0;
  for (const a of answers) {
    try {
      if (a.status !== "fulfilled") throw a.reason;
      const res = decodeAggregate3(a.value);
      if (res.length !== 3 || !res[0]?.success || !res[1]?.success) throw new Error("malformed");
      const chain = decodeUint256At(res[0].returnData, 0);
      const number = decodeUint256At(res[1].returnData, 0);
      if (chain !== want) {
        wrongChain += 1;
        continue;
      }
      if (head === null || number > head) head = number;
    } catch {
      failed += 1;
    }
  }
  if (head === null) throw unreadable(`no read URL answered a chain-verified head (${wrongChain} on another chain, ${failed} failed)`);
  return head;
}

/**
 * The ONE rule of the armed boundary (PR #731 review r5). A plan reaches the signer only if it carries its chain id and
 * the block it was priced at (`pricedAtBlock`, a BigInt) and `−1 ≤ signerHead − pricedAtBlock ≤ SCAN_SIGNER_MAX_HEAD_DRIFT_BLOCKS`,
 * where signerHead is the highest chain-verified head of the armed chain's read URLs (readHead). No plan kind is exempt
 * (keeper, cascade, backrun, multi-hop). In order, per plan:
 *   - SCAN_FAILED: this cycle's scan of the plan's chain failed or its head was refused (`scanHeads` entry { failed }
 *     or null): that chain's view this cycle is broken, so none of its plans is forwarded, whoever priced them;
 *   - SCAN_SIGNER_HEAD_UNBOUND: no chain id, or no `pricedAtBlock`;
 *   - SCAN_SIGNER_TARGET_BLOCK_STALE: a stated `targetBlock` not after `pricedAtBlock`;
 *   - SCAN_SIGNER_HEAD_UNREADABLE: the signer head of a chain with a plan to forward could not be read: the WHOLE cycle
 *     is refused (fail closed);
 *   - SCAN_SIGNER_HEAD_AHEAD: pricedAtBlock > signerHead + 1 (review r6: priced on a head no signer read URL has
 *     reached: a forked / foreign scan URL, or lagging signer hosts on a non-expiring submit mode);
 *   - SCAN_SIGNER_HEAD_DRIFT: signerHead − pricedAtBlock > 3;
 *   - SCAN_SIGNER_TARGET_BLOCK_AHEAD / SCAN_SIGNER_TARGET_BLOCK_STALE: a stated `targetBlock` above signerHead + 1, or
 *     more than 3 blocks below it (bound like the source block).
 * W68 scan price trust: the number alone never proves the plan's prices came from the signer's chain (a consistent fork
 * inside every clock tolerance passes the window). Every plan also carries `pricedAtBlockHash`, and the signer's read
 * URLs must agree that it IS block `pricedAtBlock`, read in the SAME parallel round as the head (0 added round trips):
 *   - SCAN_BLOCK_HASH_UNBOUND: no 32-byte `pricedAtBlockHash` (its block is never read);
 *   - SCAN_BLOCK_NOT_CANONICAL: a signer URL answered another hash (or another block) for pricedAtBlock;
 *   - SCAN_BLOCK_UNCONFIRMED: fewer than 2 DISTINCT providers (rpcProviderKey) answered it (missing, error, one host).
 * `scanHeads`: Map chain id (number) -> BigInt | { failed } | null (absent: the cycle has no scan of that chain).
 * readBlockHashes(chainId, numbers BigInt[]) -> Promise<Map<BigInt, [{ provider, number, hash }]>> (absent: every plan
 * is UNCONFIRMED). extraBlocks [{ chainId, number, hash }]: other blocks to prove in the same round (the ETH/USD read's).
 * Review round 2 F1: an extra block passes the same gates as a plan's own block (every historical block is canonical,
 * so the hash alone never proves it fresh): its chain's head is read in the same round even without a plan there; it
 * is proven only when no head this round was unreadable, its chain's scan did not fail, and
 * −1 ≤ signerHead − number ≤ SCAN_SIGNER_MAX_HEAD_DRIFT_BLOCKS, then canonical. An extra-only chain's unreadable head
 * voids the extra blocks, never the other chains' plans.
 * Returns { forward, refused: [{ plan, reason, detail, chainId, pricedAtBlock, signerHead }], first, canonical,
 * extraRefused: [{ chainId, number, reason, detail }] } (first: the first refusal, or null; canonical: Set of
 * `chainId:number:hash` proven this cycle). readHead(chainId) -> Promise<BigInt> (throws when unreadable).
 */
export async function signerHeadGate({ plans = [], scanHeads = null, readHead, readBlockHashes = null, extraBlocks = [] }) {
  const list = Array.isArray(plans) ? plans : [];
  const refused = [];
  const refuse = (plan, reason, detail, extra = {}) => refused.push({ plan, reason, detail, chainId: Number.isSafeInteger(plan?.chainId) ? plan.chainId : null, pricedAtBlock: plan?.pricedAtBlock ?? null, ...extra });
  const pending = [];
  for (const p of list) {
    const cid = p?.chainId;
    if (!Number.isSafeInteger(cid) || cid <= 0) {
      refuse(p, "SCAN_SIGNER_HEAD_UNBOUND", "plan has no chain id");
      continue;
    }
    const scan = scanHeads instanceof Map && scanHeads.has(cid) ? scanHeads.get(cid) : undefined;
    if (scan !== undefined && typeof scan !== "bigint") {
      refuse(p, "SCAN_FAILED", `chain ${cid}: this cycle's scan failed (${String(scan?.failed ?? "no head").slice(0, 100)})`);
      continue;
    }
    if (typeof p.pricedAtBlock !== "bigint" || p.pricedAtBlock < 0n) {
      refuse(p, "SCAN_SIGNER_HEAD_UNBOUND", `chain ${cid}: plan carries no pricedAtBlock`);
      continue;
    }
    if (p.targetBlock !== undefined && (typeof p.targetBlock !== "bigint" || p.targetBlock <= p.pricedAtBlock)) {
      refuse(p, "SCAN_SIGNER_TARGET_BLOCK_STALE", `chain ${cid}: targetBlock ${String(p.targetBlock).slice(0, 24)} is not after pricedAtBlock ${p.pricedAtBlock}`);
      continue;
    }
    pending.push(p);
  }
  const chains = [...new Set(pending.map((p) => p.chainId))];
  // (extra blocks are proven only in a cycle with a plan to forward: an idle cycle sends nothing new)
  const extras = pending.length ? (Array.isArray(extraBlocks) ? extraBlocks : []).filter((b) => Number.isSafeInteger(b?.chainId) && isBlockNumber(b.number) && isBlockHash(b.hash)) : [];
  const heads = new Map();
  const answersOf = new Map(); // chain id -> Map(number -> [{ provider, number, hash }])
  const unreadable = [];
  // one parallel round per chain: the head batch and every canonical-block read go out together (0 added round trips).
  // Round 2 F1: an extra block's chain has its head read too (in the same round), whether or not it has a plan.
  await Promise.all([...new Set([...chains, ...extras.map((b) => b.chainId)])].map(async (cid) => {
    const numbers = [...new Set([...pending.filter((p) => isBlockHash(p.pricedAtBlockHash)), ...extras].filter((x) => x.chainId === cid).map((x) => x.pricedAtBlock ?? x.number))];
    const hashesP = typeof readBlockHashes === "function" ? Promise.resolve().then(() => readBlockHashes(cid, numbers)) : Promise.resolve(new Map());
    hashesP.catch(() => {});
    try {
      const h = await readHead(cid);
      if (typeof h !== "bigint" || h < 0n) throw new Error("no head");
      heads.set(cid, h);
    } catch (err) {
      unreadable.push({ cid, detail: `chain ${cid}: ${errText(err, 140)}` });
    }
    answersOf.set(cid, await hashesP.catch(() => new Map()));
  }));
  // a plan chain's unreadable head refuses the whole cycle; an extra-only chain's head only voids the extra blocks
  const planUnreadable = unreadable.filter((u) => chains.includes(u.cid));
  /** null when (number, hash) is proven on 2+ distinct providers and contradicted by none, else [reason, detail]. */
  const canonicalProblem = (cid, number, hash) => {
    const got = answersOf.get(cid)?.get(number) ?? [];
    const want = lcHash(hash);
    const wrong = got.find((a) => a?.hash != null && (a.number !== number || lcHash(a.hash) !== want));
    if (wrong) return ["SCAN_BLOCK_NOT_CANONICAL", `chain ${cid}: signer provider ${String(wrong.provider).slice(0, 48)} has block ${number} as ${String(wrong.hash).slice(0, 18)}…, the plan was priced on ${want.slice(0, 18)}…`];
    const confirmed = new Set(got.filter((a) => a?.number === number && lcHash(a.hash) === want && a.provider).map((a) => a.provider));
    return confirmed.size >= 2 ? null : ["SCAN_BLOCK_UNCONFIRMED", `chain ${cid}: block ${number} ${want.slice(0, 18)}… confirmed by ${confirmed.size} distinct signer provider(s), 2 required`];
  };
  const baseFeeProblem = (cid, number, hash, wantFee) => {
    if (typeof wantFee !== "bigint" || wantFee < 0n) return ["SCAN_BASE_FEE_UNBOUND", `chain ${cid}: plan carries ${wantFee === null ? "no" : "an invalid"} base fee for block ${number}`];
    const got = answersOf.get(cid)?.get(number) ?? [];
    const want = lcHash(hash);
    const matching = got.filter((a) => a?.number === number && lcHash(a.hash) === want);
    const wrong = matching.find((a) => a.baseFeePerGas !== undefined && a.baseFeePerGas !== wantFee);
    if (wrong) return ["SCAN_BASE_FEE_MISMATCH", `chain ${cid}: signer provider ${String(wrong.provider).slice(0, 48)} has block ${number} baseFeePerGas ${String(wrong.baseFeePerGas).slice(0, 32)}, the plan was priced on ${wantFee}`];
    const confirmed = new Set(matching.filter((a) => a.baseFeePerGas === wantFee && a.provider).map((a) => a.provider));
    return confirmed.size >= 2 ? null : ["SCAN_BASE_FEE_UNCONFIRMED", `chain ${cid}: block ${number} baseFeePerGas ${wantFee} confirmed by ${confirmed.size} distinct signer provider(s), 2 required`];
  };
  const canonical = new Set();
  // Round 2 F1: an extra block (the ETH/USD read's) passes EVERY gate a plan's own block passes: every historical block
  // is canonical, so the hash alone never proves it fresh. In order: no unreadable head this round, its chain's scan
  // did not fail, -1 <= signerHead - number <= DRIFT, then the canonical proof.
  const extraRefused = [];
  for (const b of extras) {
    const scan = scanHeads instanceof Map && scanHeads.has(b.chainId) ? scanHeads.get(b.chainId) : undefined;
    const signerHead = heads.get(b.chainId);
    let why = null;
    if (unreadable.length) why = ["SCAN_SIGNER_HEAD_UNREADABLE", unreadable.sort((x, y) => x.cid - y.cid)[0].detail];
    else if (scan !== undefined && typeof scan !== "bigint") why = ["SCAN_FAILED", `chain ${b.chainId}: this cycle's scan failed (${String(scan?.failed ?? "no head").slice(0, 100)})`];
    else if (b.number > signerHead + SCAN_SIGNER_MAX_HEAD_LEAD_BLOCKS) why = ["SCAN_SIGNER_HEAD_AHEAD", `chain ${b.chainId}: block ${b.number} is past signer head ${signerHead} + ${SCAN_SIGNER_MAX_HEAD_LEAD_BLOCKS}`];
    else if (signerHead - b.number > SCAN_SIGNER_MAX_HEAD_DRIFT_BLOCKS) why = ["SCAN_SIGNER_HEAD_DRIFT", `chain ${b.chainId}: signer head ${signerHead} is ${signerHead - b.number} blocks past block ${b.number}`];
    else why = canonicalProblem(b.chainId, b.number, b.hash);
    if (why) extraRefused.push({ chainId: b.chainId, number: b.number, reason: why[0], detail: why[1] });
    else canonical.add(`${b.chainId}:${b.number}:${lcHash(b.hash)}`);
  }
  const forward = [];
  if (planUnreadable.length) {
    const why = planUnreadable.sort((a, b) => a.cid - b.cid)[0];
    for (const p of pending) refuse(p, "SCAN_SIGNER_HEAD_UNREADABLE", why.detail);
  } else {
    for (const p of pending) {
      const signerHead = heads.get(p.chainId);
      const max = SCAN_SIGNER_MAX_HEAD_DRIFT_BLOCKS;
      if (p.pricedAtBlock > signerHead + SCAN_SIGNER_MAX_HEAD_LEAD_BLOCKS) {
        // review r6 P1-1: priced AHEAD of every signer read URL (a forked / foreign scan URL, or signer hosts that lag
        // the plan's source): the signer would simulate and sign against state older than the plan's. Only the
        // one-block propagation race (the plan's source saw the next block first) is admitted.
        refuse(p, "SCAN_SIGNER_HEAD_AHEAD", `chain ${p.chainId}: pricedAtBlock ${p.pricedAtBlock} is past signer head ${signerHead} + ${SCAN_SIGNER_MAX_HEAD_LEAD_BLOCKS}`, { signerHead });
      } else if (signerHead - p.pricedAtBlock > max) {
        refuse(p, "SCAN_SIGNER_HEAD_DRIFT", `chain ${p.chainId}: signer head ${signerHead} is ${signerHead - p.pricedAtBlock} blocks past pricedAtBlock ${p.pricedAtBlock}`, { signerHead });
      } else if (typeof p.targetBlock === "bigint" && p.targetBlock > signerHead + 1n) {
        refuse(p, "SCAN_SIGNER_TARGET_BLOCK_AHEAD", `chain ${p.chainId}: targetBlock ${p.targetBlock} is past signer head ${signerHead} + 1`, { signerHead });
      } else if (typeof p.targetBlock === "bigint" && signerHead + 1n - p.targetBlock > max) {
        refuse(p, "SCAN_SIGNER_TARGET_BLOCK_STALE", `chain ${p.chainId}: targetBlock ${p.targetBlock} is ${signerHead + 1n - p.targetBlock} blocks before signer head ${signerHead} + 1`, { signerHead });
      } else if (!isBlockHash(p.pricedAtBlockHash)) {
        refuse(p, "SCAN_BLOCK_HASH_UNBOUND", `chain ${p.chainId}: plan carries no pricedAtBlockHash for block ${p.pricedAtBlock}`, { signerHead });
      } else {
        const bad = canonicalProblem(p.chainId, p.pricedAtBlock, p.pricedAtBlockHash)
          ?? (p.pricedAtBaseFeeWei !== undefined ? baseFeeProblem(p.chainId, p.pricedAtBlock, p.pricedAtBlockHash, p.pricedAtBaseFeeWei) : null);
        if (bad) {
          refuse(p, bad[0], bad[1], { signerHead });
        } else {
          canonical.add(`${p.chainId}:${p.pricedAtBlock}:${lcHash(p.pricedAtBlockHash)}`);
          forward.push(p);
        }
      }
    }
  }
  // the first refusal in plan order (the status file's headDriftRefusal)
  const order = new Map(list.map((p, i) => [p, i]));
  refused.sort((a, b) => (order.get(a.plan) ?? 0) - (order.get(b.plan) ?? 0));
  return { forward, refused, first: refused[0] ?? null, canonical, extraRefused };
}

const isBlockHash = (h) => typeof h === "string" && /^0x[0-9a-fA-F]{64}$/.test(h);
const lcHash = (h) => String(h ?? "").toLowerCase();

/**
 * The signer side of the canonical-block proof: `eth_getBlockByNumber(n, false)` for every n on every probe (one read
 * client per signer URL, tagged with its `provider` = rpcProviderKey), all in parallel. Returns Map(n -> [{ provider,
 * number, hash }]): hash null for a missing block or a failed read (counts as no answer, never as a confirmation).
 * Round 2: a probe's own endpoint is asked once (`callAt(0, …)` when the client has it: no failover, no single-URL retry
 * pause). Any non-null block object IS an answer: a missing or malformed `number` (null here) or hash contradicts the
 * block (SCAN_BLOCK_NOT_CANONICAL), it never reads as "no answer".
 *
 * A null answer for a block (the provider does not have it) stays "missing", even from a provider whose head is at or
 * past that block: a load-balanced replica answers the head and the block from different backends, and pruned or
 * lagging replicas answer null for blocks they will have a moment later, so counting null as a contradiction would let
 * any one flaky provider veto every plan. Safety does not rest on it: 2 DISTINCT providers must still confirm the
 * block, and every forwarded plan carries minBlockNumber = pricedAtBlock, so the signer never simulates or signs on an
 * endpoint (forked or honest) whose head is below the block the plan was priced at.
 */
export async function readCanonicalBlockHashes(probes, numbers, { chainId = null } = {}) {
  const out = new Map(numbers.map((n) => [n, []]));
  const list = Array.isArray(probes) ? probes.filter((p) => p && (typeof p.callAt === "function" || typeof p.call === "function")) : [];
  const ask = (p, method, params) => (typeof p.callAt === "function" ? p.callAt(0, method, params) : p.call(method, params));
  // Round 2 F4: with `chainId`, each probe also answers eth_chainId in the SAME parallel round (0 added sequential
  // round trips): a probe on another chain (a URL rerouted after its last chain check) or one that cannot say is no
  // answer for any block, never a contradiction.
  const want = chainId === null || chainId === undefined ? null : BigInt(chainId);
  await Promise.all(list.map(async (p) => {
    const chainOk = want === null
      ? Promise.resolve(true)
      : Promise.resolve().then(() => ask(p, "eth_chainId", [])).then((r) => typeof r === "string" && /^0x[0-9a-fA-F]{1,16}$/.test(r) && BigInt(r) === want, () => false);
    const got = await Promise.all(numbers.map(async (n) => {
      try {
        return await ask(p, "eth_getBlockByNumber", [`0x${n.toString(16)}`, false]);
      } catch {
        return null; // a failed read is no answer
      }
    }));
    const onChain = await chainOk;
    numbers.forEach((n, i) => {
      const b = onChain ? got[i] : null;
      let number = null;
      let hash = null;
      let baseFeePerGas;
      if (b && typeof b === "object") {
        number = typeof b.number === "string" && /^0x[0-9a-fA-F]{1,64}$/.test(b.number) ? BigInt(b.number) : null;
        hash = isBlockHash(b.hash) ? lcHash(b.hash) : `malformed:${String(b.hash).slice(0, 18)}`;
        if (b.baseFeePerGas !== undefined) {
          baseFeePerGas = typeof b.baseFeePerGas === "string" && /^0x[0-9a-fA-F]{1,64}$/.test(b.baseFeePerGas)
            ? BigInt(b.baseFeePerGas)
            : `malformed:${String(b.baseFeePerGas).slice(0, 18)}`;
        }
      }
      out.get(n).push({ provider: p.provider ?? null, number, hash, ...(baseFeePerGas !== undefined ? { baseFeePerGas } : {}) });
    });
  }));
  return out;
}

/**
 * Armed preflight (PR #731 review r5): every armed chain needs read URLs on at least two DISTINCT hosts, so the signer
 * head is never one provider's word (a non-expiring submit mode such as a sequencer or a raw relay can land a
 * stale-priced transaction on the live tip). Returns the problems (empty: none).
 */
function distinctRpcHosts(urls) {
  // review r7 P1-1: one provider per registrable domain (rpcProviderKey): two subdomains of one provider are one host
  const hosts = new Set();
  for (const u of Array.isArray(urls) ? urls : []) {
    // an unparseable URL counts for no host (the signer's own preflight and the scan client refuse it anyway)
    const key = rpcProviderKey(u);
    if (key) hosts.add(key);
  }
  return hosts;
}

export function armedChainRpcHostProblems(armedConfig) {
  const problems = [];
  const chains = armedConfig?.chains instanceof Map ? [...armedConfig.chains.values()] : [];
  for (const c of chains) {
    const hosts = distinctRpcHosts(c?.readRpcUrls);
    if (hosts.size < 2) problems.push(`ARMED_CHAIN_NEEDS_TWO_RPC_HOSTS: chain ${c?.chainId}: ${hosts.size} distinct read RPC host(s); set <PREFIX>_LIVE_RPC_URLS_${c?.chainId} to at least two providers`);
  }
  return problems;
}

/**
 * Armed preflight (PR #731 review r6 P1-2c): every armed chain this runner SCANS (chain 1: KEEPER_ETH_RPC_URLS, chain
 * 8453: KEEPER_BASE_RPC_URLS; `config` from loadRunnerConfig) needs scan URLs on at least two DISTINCT hosts, so a
 * head the monotonic anchor doubts can be corroborated by a second provider (and one forked or lagging provider is
 * never the only view). An armed chain without a scan list has no scan plane (its plans carry their own pricedAtBlock
 * to the armed boundary). Returns the problems (empty: none).
 */
export function armedChainScanHostProblems(armedConfig, config) {
  const problems = [];
  const scanLists = new Map([
    [Number(ETH_L1_CHAIN_ID), { urls: config?.ethRpcUrls, env: "KEEPER_ETH_RPC_URLS" }],
    [Number(BASE_CHAIN_ID), { urls: config?.baseRpcUrls, env: "KEEPER_BASE_RPC_URLS" }],
  ]);
  const chains = armedConfig?.chains instanceof Map ? [...armedConfig.chains.values()] : [];
  for (const c of chains) {
    const scan = scanLists.get(Number(c?.chainId));
    if (!scan || !Array.isArray(scan.urls) || scan.urls.length === 0) continue;
    const hosts = distinctRpcHosts(scan.urls);
    if (hosts.size < 2) problems.push(`ARMED_CHAIN_NEEDS_TWO_SCAN_RPC_HOSTS: chain ${c.chainId}: ${hosts.size} distinct scan RPC host(s); set ${scan.env} to at least two providers`);
  }
  return problems;
}

/**
 * Chains whose gas token is ETH (the signer's L1_FEE_MODELS rows that pay gas in ETH): Ethereum, Sepolia, Base, Base
 * Sepolia, Arbitrum One, OP Mainnet, OP Sepolia, Unichain, World Chain. Their gas may be priced with a proven ETH/USD
 * read; any other chain (Avalanche 43114 = AVAX, HyperEVM 999 = HYPE) only with its own configured price.
 */
export const KEEPER_ETH_GAS_CHAIN_IDS = Object.freeze(new Set([1, 11155111, 8453, 84532, 42161, 10, 11155420, 130, 480]));

/**
 * Round 2 (breaker accounting per chain): native USD (micro) for `chainId`'s gas, null when this session has no price
 * for that chain's token. `armedChainIds`: the armed chains. Resolution:
 *   1. an ETH-gas chain with a proven ETH/USD (`ethUsdWad`, the last canonical-block-verified read): that price;
 *   2. the chain's own KEEPER_NATIVE_USD_<chainId>;
 *   3. KEEPER_NATIVE_USD (the keeper spec's gas asset is ETH): for an ETH-gas chain, or for the SINGLE armed chain;
 *   4. null (the caller's last resort). No chain is ever priced with another chain's token.
 * Prices of the armed chains are parsed eagerly (a malformed value throws CONFIG_INVALID before anything opens).
 */
export function keeperNativeUsdResolver(env, armedChainIds) {
  const ids = [...new Set([...(armedChainIds ?? [])].filter((cid) => Number.isSafeInteger(cid) && cid > 0))];
  const single = ids.length === 1 ? ids[0] : null;
  // Round 3 (review R2-1 / R2-2): a price is the divisor of every revert the breaker charges, so "0" would charge $0
  // (the breaker could never trip) and a misspelt suffix (KEEPER_NATIVE_USD_043114, _0xa86a, _avax) would silently fall
  // back to the global ETH price. Every set KEEPER_NATIVE_USD[_<chainId>] must be > 0 with a canonical decimal chain id.
  for (const [key, raw] of Object.entries(env ?? {})) {
    const m = /^KEEPER_NATIVE_USD(?:_(.*))?$/.exec(key);
    if (!m || raw === undefined || raw === null || String(raw).trim() === "") continue;
    if (m[1] !== undefined && !(/^[1-9]\d{0,15}$/.test(m[1]) && Number.isSafeInteger(Number(m[1])))) {
      throw new LiveSignerError("CONFIG_INVALID", `${key}: the suffix must be a decimal chain id (e.g. KEEPER_NATIVE_USD_43114)`);
    }
    const micro = m[1] === undefined
      ? nativeUsdMicroFromEnv(env, "KEEPER", null)
      : nativeUsdMicroForChain({ ...env, KEEPER_NATIVE_USD: "" }, "KEEPER", Number(m[1]), null);
    if (micro === null || micro <= 0n) throw new LiveSignerError("CONFIG_INVALID", `${key} must be a USD price > 0`);
  }
  const perChainEnv = { ...env, KEEPER_NATIVE_USD: "" };
  const global = nativeUsdMicroFromEnv(env, "KEEPER", null);
  const own = new Map(ids.map((cid) => [cid, nativeUsdMicroForChain(perChainEnv, "KEEPER", cid, null)]));
  return (chainId, ethUsdWad = null) => {
    const cid = Number(chainId);
    const ethGas = KEEPER_ETH_GAS_CHAIN_IDS.has(cid);
    if (ethGas && typeof ethUsdWad === "bigint" && ethUsdWad >= 1_000_000_000_000n) return ethUsdWad / 1_000_000_000_000n;
    let mine = own.has(cid) ? own.get(cid) : null;
    if (mine === null && !own.has(cid) && Number.isSafeInteger(cid) && cid > 0) {
      try {
        mine = nativeUsdMicroForChain(perChainEnv, "KEEPER", cid, null);
      } catch {
        mine = null;
      }
    }
    if (mine !== null) return mine;
    return (ethGas || (single !== null && cid === single)) && global !== null ? global : null;
  };
}

/**
 * Armed preflight (round 2): every armed chain must have a price for its gas token before the breaker can charge its
 * reverts. An ETH-gas chain has one when the session scans a provable ETH/USD feed (chain 1 armed with
 * KEEPER_ETH_RPC_URLS, or Base 8453 armed with KEEPER_BASE_RPC_URLS: the read is proven on that chain's own signer
 * URLs) or the operator set a static ETH price; any other armed chain needs KEEPER_NATIVE_USD_<chainId> (or
 * KEEPER_NATIVE_USD when it is the only armed chain). Returns the problems (empty: none). Throws CONFIG_INVALID on a
 * malformed price. `ethScan` / `baseScan` (true / false) override "this chain is scanned" (main(): an injected scan
 * client is a scan); null derives it from the configured scan URLs.
 */
export function armedChainNativeUsdProblems(armedConfig, config, env, { ethScan = null, baseScan = null } = {}) {
  const ids = armedConfig?.chains instanceof Map ? [...armedConfig.chains.values()].map((c) => Number(c?.chainId)) : [];
  const resolve = keeperNativeUsdResolver(env, ids);
  const scans = (forced, urls) => (typeof forced === "boolean" ? forced : Array.isArray(urls) && urls.length > 0);
  const ethFeed = (typeof config?.ethPriceUsdWad === "bigint" && config.ethPriceUsdWad > 0n)
    || (ids.includes(Number(ETH_L1_CHAIN_ID)) && scans(ethScan, config?.ethRpcUrls))
    || (ids.includes(Number(BASE_CHAIN_ID)) && scans(baseScan, config?.baseRpcUrls));
  const problems = [];
  for (const cid of ids) {
    if (KEEPER_ETH_GAS_CHAIN_IDS.has(cid) && ethFeed) continue;
    if (resolve(cid, null) !== null) continue;
    problems.push(`ARMED_CHAIN_NEEDS_NATIVE_USD: chain ${cid} has no proven native/USD scan feed; set KEEPER_NATIVE_USD_${cid}${ids.length === 1 ? " (or KEEPER_NATIVE_USD)" : ""} to its gas token's USD price`);
  }
  return problems;
}

/**
 * Open the armed live session of keepers_evm (only after resolveLiveArming passed). The scanners then encode and
 * simulate with the live beneficiary; reverted live transactions are charged to this runner's own breaker.
 */
export async function openKeeperLive({ env, config, armedConfig, breaker, deps = {} }) {
  // Round 2: each chain's gas is charged in its own token's USD price (keeperNativeUsdResolver); $5,000 is only the
  // last-resort, non-throwing fallback (the armed preflight requires a price for every armed chain)
  const nativeUsdFor = keeperNativeUsdResolver(env, armedConfig?.chains instanceof Map ? [...armedConfig.chains.keys()] : []);
  const LAST_RESORT_NATIVE_USD_MICRO = 5_000_000_000n;
  const state = { ethUsdWad: null };
  // W67 KEEPERS-A-2/-3: the signer charges reverted gas (REVERTED), the net loss of a mined success whose measured
  // reward was below its gas (SUCCESS_NET_LOSS) and the worst case of a consumed nonce with no receipt on any endpoint
  // (UNKNOWN_OUTCOME); each counts toward the rolling USD budget and the consecutive streak. Measured winners only
  // reset the streak.
  const BREAKER_REASONS = { REVERTED: "LIVE_TX_REVERTED", SUCCESS_NET_LOSS: "LIVE_TX_SUCCESS_NET_LOSS", UNKNOWN_OUTCOME: "LIVE_TX_UNKNOWN_OUTCOME" };
  const bridge = {
    check: () => breaker.check(),
    recordRevert: ({ chainId, gasCostWei, outcome = "REVERTED" } = {}) => {
      // a non-positive price would charge $0 and the breaker could never trip: treat it as missing (review R2-1)
      const priced = nativeUsdFor(chainId, state.ethUsdWad);
      const usdMicro = typeof priced === "bigint" && priced > 0n ? priced : LAST_RESORT_NATIVE_USD_MICRO;
      breaker.recordRevert({ gasUsdWad: weiToUsdUnits(gasCostWei, usdMicro, 18), reason: BREAKER_REASONS[outcome] ?? "LIVE_TX_REVERTED" });
    },
    recordSuccess: () => breaker.recordSuccess(),
  };
  const haltFiles = deps.live?.haltFiles ?? [
    ...new Set([
      ...defaultHaltFiles({ stateDir: config.stateDir, ...(deps.live?.repoRoot ? { repoRoot: deps.live.repoRoot } : {}) }),
      ...(config.haltPath ? [path.resolve(config.haltPath)] : []),
    ]),
  ];
  const session = await openEvmLiveSession({
    config: armedConfig,
    env,
    stateDir: config.stateDir,
    deps: {
      ...(deps.live ?? {}),
      // W69 keepers trust: the signer's head, probe and simulation agree on 2 distinct providers (the armed preflight
      // guarantees 2 hosts per chain); a test's single injected read client (readRpcFactory) keeps the 1-provider path
      ...(deps.live?.readRpcFactory ? {} : { quorumProviders: deps.live?.quorumProviders ?? 2, providerKeyOf: rpcProviderKey }),
      haltFiles,
      now: deps.now,
      breaker: bridge,
      isNativeProfitToken: isWrappedNativeToken, // W69: realized profit nets the wrapped native coin against gas
      onEvent: (ev) => {
        try {
          appendRotatedEvent(config.eventsPath, ev, { maxBytes: config.maxLogBytes, maxFiles: config.maxLogFiles });
        } catch {
          // the event log never blocks the signer
        }
      },
    },
  });
  try {
    const beneficiary = resolveKeeperBeneficiary(env, session.signerAddress);
    const takes = parseSkyTakes(env.KEEPER_SKY_TAKES_JSON, { callees: env.KEEPER_SKY_TAKE_CALLEES });
    const lpTokenCache = new Map();
    config.keeperAddress = beneficiary;
    /** Reason a backrun / multi-hop plan may not reach this armed session's signer, else null (see the gate's doc). */
    const overdrivePlanRefusal = (p) => backrunSignerForwardRefusal(p, armedConfig?.chains instanceof Map ? armedConfig.chains.get(p?.chainId)?.maxTxCostWei : undefined);
    // One read client per configured read URL of each armed chain (the signer's own failover client asks one URL at a
    // time): the signer head is read from ALL of them each cycle that forwards a plan (readMaxSignerHead).
    // Each probe is tagged with its provider (rpcProviderKey): the canonical-block proof counts DISTINCT providers.
    // Round 2 F4: each probe is bound to its chain id (createLiveReadRpc `chainId`: an endpoint is never used until it
    // answered eth_chainId == chainId, re-checked on a TTL), so a URL rerouted to another chain is no answer, never a
    // contradiction. Every probe's chain id is proven once here, in the background, at session open: the first cycle
    // that forwards a plan does not wait for it (0 added sequential round trips on the hot path).
    const headProbes = new Map();
    for (const c of armedConfig?.chains instanceof Map ? armedConfig.chains.values() : []) {
      const probes = deps.live?.readRpcFactory
        ? [Object.assign(deps.live.readRpcFactory(c), { provider: "readRpcFactory" })]
        : c.readRpcUrls.map((u) => Object.assign(createLiveReadRpc([u], {
          ...(deps.live?.fetchImpl ? { fetchImpl: deps.live.fetchImpl } : {}),
          ...(typeof deps.now === "function" ? { now: deps.now } : {}),
          chainId: c.chainId,
        }), { provider: rpcProviderKey(u) }));
      for (const p of probes) if (typeof p.verifyEndpoint === "function") Promise.resolve().then(() => p.verifyEndpoint(0)).catch(() => {});
      headProbes.set(c.chainId, probes);
    }
    // W69 round 2 (PR #776 P1-2): before anything is signed, every PegKeeper the call policy allows update() on (the
    // same validated rows, chain 1 only) must be listed by a crvUSD monetary policy and have pool() == lpTokenAddress
    // on every chain-1 read client; otherwise the session closes (catch below) and the runner refuses to arm.
    if (env.KEEPER_ENABLE_PEGKEEPER !== "0" && headProbes.has(1)) {
      const pegRows = parsePegKeeperPools(env.KEEPER_PEGKEEPER_POOLS_JSON, { code: "CALL_POLICY_INVALID" });
      if (pegRows.length) {
        const t0 = Date.now();
        const proof = await verifyPegKeeperMembership({ pools: pegRows, probes: headProbes.get(1) });
        try {
          appendRotatedEvent(config.eventsPath, { ts: new Date().toISOString(), event: "PEGKEEPER_MEMBERSHIP_VERIFIED", rows: proof.verified, clients: proof.clients, ms: Date.now() - t0 }, { maxBytes: config.maxLogBytes, maxFiles: config.maxLogFiles });
        } catch {
          // the event log never blocks the signer
        }
      }
    }
    // W69 (Sky targets): every Sky clipper row the call policy allows redo on (the same validated rows, chain 1 only)
    // must be the ChainLog's and the Dog's clipper for its ilk on every chain-1 read client; otherwise the session
    // closes (catch below) and the runner refuses to arm (SKY_CLIPPER_NOT_VERIFIED).
    if (env.KEEPER_ENABLE_SKY !== "0" && headProbes.has(1)) {
      const skyRows = parseSkyClippers(env.KEEPER_SKY_CLIPPERS_JSON, { code: "CALL_POLICY_INVALID" });
      if (skyRows.length) {
        const t0 = Date.now();
        const proof = await verifySkyClippers({ rows: skyRows, probes: headProbes.get(1), env });
        try {
          appendRotatedEvent(config.eventsPath, { ts: new Date().toISOString(), event: "SKY_CLIPPERS_VERIFIED", rows: proof.verified, clients: proof.clients, ms: Date.now() - t0 }, { maxBytes: config.maxLogBytes, maxFiles: config.maxLogFiles });
        } catch {
          // the event log never blocks the signer
        }
      }
    }
    const readHead = (cid) => {
      if (!headProbes.has(cid)) throw new LiveSignerError("CHAIN_NOT_ARMED", `chain ${cid} is not armed`);
      return readMaxSignerHead(headProbes.get(cid), cid);
    };
    const readBlockHashes = (cid, numbers) => readCanonicalBlockHashes(headProbes.get(cid) ?? [], numbers, { chainId: cid });
    /** A block reference { number, hash } from a scan result / oracle summary (null when either is unusable). */
    const blockRef = (number, hash) => {
      try {
        const n = BigInt(String(number));
        return n >= 0n && isBlockHash(hash) ? { number: n, hash: lcHash(hash) } : null;
      } catch {
        return null;
      }
    };
    /**
     * The block a keeper plan was priced at, number AND hash. Every keeper plan is converted to wei at the cycle's
     * ETH/USD read, so it binds to THAT read's block (`priceAt`); a scanner result (PegKeeper / Sky) on another block
     * leaves it unbound (refused). Under an operator static price (no read) it binds to its scanner's block, else the
     * cycle scan of its chain.
     * Round 2 F5a: a scanner result that NAMES a block (a number or a hash) without a usable (number, hash) pair is
     * refused as unbound (hash null), never re-stamped with the price's block; under a static price it carries no block.
     */
    const keeperPricedAt = (p, keepers, priceAt, scanBlocks) => {
      const res = p.source === "curve_pegkeeper_v2" ? keepers?.curve_pegkeeper_v2 : String(p.source).startsWith("sky_") && p.source !== "sky_clipper_take" ? keepers?.sky_bark_redo : null;
      const named = Boolean(res) && ((res.blockNumber !== undefined && res.blockNumber !== null) || (res.blockHash !== undefined && res.blockHash !== null));
      const own = named ? blockRef(res.blockNumber, res.blockHash) : null;
      const scan = scanBlocks instanceof Map ? scanBlocks.get(p.chainId) ?? null : null;
      if (priceAt === "STATIC") return named ? own : scan;
      if (!priceAt || p.chainId !== Number(ETH_L1_CHAIN_ID)) return null;
      if (named && (!own || own.number !== priceAt.number || own.hash !== priceAt.hash)) return { number: priceAt.number, hash: null };
      return priceAt;
    };
    const keeperBaseFeeOf = (p, keepers, scanBlocks) => {
      const res = p.source === "curve_pegkeeper_v2" ? keepers?.curve_pegkeeper_v2 : String(p.source).startsWith("sky_") && p.source !== "sky_clipper_take" ? keepers?.sky_bark_redo : null;
      if (res?.baseFeeWei !== undefined && res?.baseFeeWei !== null && /^\d+$/.test(String(res.baseFeeWei))) return BigInt(String(res.baseFeeWei));
      const sb = scanBlocks instanceof Map ? scanBlocks.get(p.chainId) : null;
      return typeof sb?.baseFeePerGas === "bigint" ? sb.baseFeePerGas : undefined;
    };
    /**
     * W69 keepers trust (REORG_BETWEEN_READS): the in-batch attestation binds a batch to (number, PARENT hash), which a
     * sibling of the block shares, and signerHeadGate proves the block, not that the state was read at it. So every
     * pinned read of the chain's scan (ETH/USD round, PegKeeper estimate_caller_profit, multi-hop pool state, ...) is
     * re-run, exactly as sent, at its block HASH (requireCanonical) on every signer read URL of the chain, all in
     * parallel (and in parallel with the gate's own round): 2 DISTINCT providers must return the scan's bytes (compared
     * lower-cased), and any provider that returns other bytes refuses. A failed or non-hex answer, or one from a URL
     * whose eth_chainId (same round, as readCanonicalBlockHashes) is not this chain's, is no answer, never agreement.
     * Returns null or [reason, detail].
     */
    const confirmScanState = async (cid, batches) => {
      const probes = headProbes.get(cid) ?? [];
      if (!Array.isArray(batches) || !batches.length) return null;
      const ask = (p, method, params) => Promise.resolve().then(() => (typeof p.callAt === "function" ? p.callAt(0, method, params) : p.call(method, params)));
      const onChain = Promise.all(probes.map((p) => ask(p, "eth_chainId", []).then((r) => typeof r === "string" && /^0x[0-9a-fA-F]{1,16}$/.test(r) && BigInt(r) === BigInt(cid), () => false)));
      const verdicts = await Promise.all(batches.map(async (b) => {
        const hash = lcHash(b?.blockTag?.blockHash);
        if (!isBlockHash(hash) || typeof b.raw !== "string") return ["SCAN_STATE_UNBOUND", `chain ${cid}: a scan batch carries no block hash or answer`];
        const got = await Promise.allSettled(probes.map((p) => ask(p, "eth_call", [b.tx, { blockHash: hash, requireCanonical: true }])));
        const chainOk = await onChain;
        const confirmed = new Set();
        for (let i = 0; i < probes.length; i++) {
          const v = chainOk[i] && got[i].status === "fulfilled" && typeof got[i].value === "string" && /^0x([0-9a-fA-F]{2})*$/.test(got[i].value) ? got[i].value.toLowerCase() : null;
          if (v === null) continue;
          if (v !== b.raw.toLowerCase()) return ["SCAN_STATE_DISAGREEMENT", `chain ${cid}: signer provider ${String(probes[i].provider ?? i).slice(0, 48)} returned other state at ${hash.slice(0, 18)}… than the scan read`];
          if (probes[i].provider) confirmed.add(probes[i].provider);
        }
        return confirmed.size >= 2 ? null : ["SCAN_STATE_UNCONFIRMED", `chain ${cid}: scan state at ${hash.slice(0, 18)}… confirmed by ${confirmed.size} distinct signer provider(s), 2 required`];
      }));
      return verdicts.find((v) => v === null ? false : v[0] === "SCAN_STATE_DISAGREEMENT") ?? verdicts.find((v) => v !== null) ?? null;
    };
    return {
      signerAddress: session.signerAddress,
      chains: session.chains,
      session,
      async execute({ keepers, ethPriceUsdWad, ethPriceAt = null, basePriceUsdWad = null, basePriceAt = null, scanBlocks = null, scanBatches = null, cascadePlans = [], scanHeads = null }) {
        // W68 scan price trust: the breaker's USD divisor (state.ethUsdWad) only moves once the price's block is proven
        // canonical below (or the price is the operator's static override, not a read); until then it keeps the last
        // verified value.
        const positive = (v) => typeof v === "bigint" && v > 0n;
        const pricedOk = positive(ethPriceUsdWad);
        // the L1 read's block: what every Ethereum keeper plan (converted to wei at that price) binds to
        const priceAt = ethPriceAt === "STATIC" ? "STATIC" : blockRef(ethPriceAt?.number, ethPriceAt?.hash);
        if (pricedOk && priceAt === "STATIC") state.ethUsdWad = ethPriceUsdWad;
        // Round 2 F2: the scanned ETH/USD read that may move the divisor comes only from a chain this session PROBES
        // (its block can be proven on that chain's own signer URLs): chain 1 when armed, else Base 8453 when armed (its
        // own feed). An L1 read of a session that does not arm chain 1 is a dry-run read: ignored, never "unverified".
        const feed = priceAt === "STATIC"
          ? null
          : [{ chainId: Number(ETH_L1_CHAIN_ID), priceUsdWad: ethPriceUsdWad, at: ethPriceAt }, { chainId: Number(BASE_CHAIN_ID), priceUsdWad: basePriceUsdWad, at: basePriceAt }]
            .find((f) => headProbes.has(f.chainId) && positive(f.priceUsdWad)) ?? null;
        const feedRef = feed ? blockRef(feed.at?.number, feed.at?.hash) : null;
        const built = buildKeeperLivePlans({ keepers, ethPriceUsdWad, beneficiary, takes });
        const pegKeepers = built.plans.filter((p) => p.source === "curve_pegkeeper_v2").map((p) => p.to);
        if (pegKeepers.length) {
          await resolvePegKeeperLpTokens({ pools: config.pegKeeper.pools, pegKeepers, ethCall: (call) => session.ethCall(1, call), cache: lpTokenCache });
        }
        const probed = attachKeeperRealizedProbes({ plans: built.plans, keepers, beneficiary, ethPriceUsdWad, vatAddress: config.sky.vatAddress, lpTokenFor: lpTokenCache });
        const poked = applySkyPokeBark({ plans: probed, keepers, spotterAddress: config.sky.spotterAddress });
        // W68: cascade plans arrive already sized, packed and bid (priorityFeeHintWei); the session re-simulates them
        // and its call policy, caps and minimum net still decide exactly as for every other plan. Backrun / multi-hop
        // plans pass the forwarding gate first (last check before the signer, whoever built the list): no whale
        // backrun, no rollup plan, and no plan whose cost cap this armed chain's own cap would not hold. Nothing is
        // rewritten: a plan is forwarded exactly as planned, or not at all.
        const overdrive = [];
        const refused = [];
        for (const p of Array.isArray(cascadePlans) ? cascadePlans : []) {
          const why = overdrivePlanRefusal(p);
          if (!why) overdrive.push(p);
          else refused.push({ id: String(p?.id ?? "?").slice(0, 120), chainId: p?.chainId ?? null, kind: p?.kind ?? null, source: p?.source ?? null, outcome: "SKIPPED", reason: why });
        }
        // Every keeper plan is priced at the ETH/USD read's block (number + hash); overdrive plans carry the block (and
        // its hash) their planner priced at.
        const keeperPlans = poked.plans.map((p) => {
          const at = keeperPricedAt(p, keepers, priceAt, scanBlocks);
          // W69 round 2: a plan bound to a scan block always states that block's base fee; none known (a scan header
          // without baseFeePerGas) is null, which the gate refuses (SCAN_BASE_FEE_UNBOUND), never "nothing to check"
          const bf = keeperBaseFeeOf(p, keepers, scanBlocks) ?? null;
          const ceil = SCAN_ESTIMATED_SOURCES.has(p.source) ? { maxEstimateGas: KEEPER_SCAN_MAX_ESTIMATE_GAS } : {};
          return at ? { ...p, ...ceil, pricedAtBlock: at.number, pricedAtBlockHash: at.hash ?? undefined, pricedAtBaseFeeWei: bf } : { ...p, ...ceil };
        });
        // A plan on a chain this session does not arm can never be signed: it is refused alone, so it never refuses the
        // armed chains' plans as SCAN_SIGNER_HEAD_UNREADABLE (round 2: an L1 keeper plan in a Base-only session).
        const gatePlans = [];
        for (const p of [...keeperPlans, ...overdrive]) {
          if (Number.isSafeInteger(p?.chainId) && p.chainId > 0 && !headProbes.has(p.chainId)) {
            refused.push({ id: String(p?.id ?? "?").slice(0, 120), chainId: p.chainId, kind: p?.kind ?? null, source: p?.source ?? null, outcome: "SKIPPED", reason: "CHAIN_NOT_ARMED", detail: `chain ${p.chainId} is not armed in this session` });
          } else {
            gatePlans.push(p);
          }
        }
        // The signer simulates and signs at its own head: ONE rule for every plan kind (signerHeadGate), which also
        // proves each plan's block (and the ETH/USD read's) canonical on 2+ signer providers in the same round. The
        // session still reconciles its chains when nothing is forwarded (executePlans([])).
        const priceBlock = feedRef ? { chainId: feed.chainId, ...feedRef } : null;
        // W69 keepers trust: the state every plan (and the ETH/USD read) was priced on, re-read at its block hash on the
        // signer URLs, in the same parallel round as the gate (0 added sequential round trips)
        const stateChains = gatePlans.length && scanBatches instanceof Map ? [...new Set([...gatePlans.map((p) => p.chainId), ...(priceBlock ? [priceBlock.chainId] : [])])].filter((cid) => headProbes.has(cid)) : [];
        const stateP = Promise.all(stateChains.map(async (cid) => [cid, await confirmScanState(cid, scanBatches.get(cid))]));
        stateP.catch(() => {});
        const gate = gatePlans.length
          ? await signerHeadGate({ plans: gatePlans, scanHeads, readHead, readBlockHashes, extraBlocks: priceBlock ? [priceBlock] : [] })
          : { forward: [], refused: [], first: null, canonical: new Set(), extraRefused: [] };
        const stateProblems = new Map((await stateP).filter(([, why]) => why !== null));
        if (stateProblems.size) {
          const kept = [];
          for (const p of gate.forward) {
            const why = stateProblems.get(p.chainId);
            if (why) gate.refused.push({ plan: p, reason: why[0], detail: why[1], chainId: p.chainId, pricedAtBlock: p.pricedAtBlock ?? null });
            else kept.push(p);
          }
          gate.forward = kept;
          gate.first = gate.first ?? gate.refused[0] ?? null;
          const priceWhy = priceBlock ? stateProblems.get(priceBlock.chainId) : null;
          if (priceWhy) {
            gate.canonical.delete(`${priceBlock.chainId}:${priceBlock.number}:${priceBlock.hash}`); // its state is not proven
            gate.extraRefused.push({ chainId: priceBlock.chainId, number: priceBlock.number, reason: priceWhy[0], detail: priceWhy[1] });
          }
        }
        const proven = priceBlock !== null && gate.canonical.has(`${priceBlock.chainId}:${priceBlock.number}:${priceBlock.hash}`);
        // fail closed: a scan price was offered but not proven, and no earlier one was -> no plan opens risk this cycle
        // (with no scan price at all the breaker keeps the operator's configured native price, never a read)
        if (feed && !proven && state.ethUsdWad === null && gate.forward.length) {
          const why = gate.extraRefused?.[0];
          const detail = why ? `no ETH/USD price from a canonical block yet (chain ${why.chainId} block ${why.number}: ${why.reason})` : "no ETH/USD price from a canonical block yet";
          for (const p of gate.forward.splice(0)) gate.refused.push({ plan: p, reason: "ETH_USD_UNVERIFIED", detail, chainId: p.chainId, pricedAtBlock: p.pricedAtBlock ?? null });
          gate.first = gate.first ?? gate.refused[0];
        }
        for (const r of gate.refused) {
          const p = r.plan;
          refused.push({ id: String(p?.id ?? "?").slice(0, 120), chainId: p?.chainId ?? null, kind: p?.kind ?? null, source: p?.source ?? null, outcome: "SKIPPED", reason: r.reason, detail: r.detail });
        }
        // Round 2 F3: a forwarded plan is never simulated or signed below the block it was priced at (minBlockNumber =
        // max(minBlockNumber, pricedAtBlock)): an endpoint whose head is behind it (a fork one block back answers null
        // for the priced block, which the proof counts as missing) is HEAD_BEHIND_PLAN, and the signer asks its other
        // endpoints in parallel (readSignerHead). A stated higher floor is kept; an invalid one is the signer's refusal.
        const forward = gate.forward.map((p) => (
          typeof p.pricedAtBlock === "bigint" && p.pricedAtBlock > 0n && (p.minBlockNumber === undefined || p.minBlockNumber === null || (typeof p.minBlockNumber === "bigint" && p.minBlockNumber < p.pricedAtBlock))
            ? { ...p, minBlockNumber: p.pricedAtBlock }
            : p
        ));
        // Round 2 F1: the divisor moves only AFTER this cycle's reconciliation (inside executePlans): a revert being
        // settled now is charged at the price verified when it was sent (or since, before this cycle), never at one
        // that arrived in the same cycle as its receipt.
        let res;
        try {
          res = await session.executePlans(forward);
        } finally {
          if (proven) state.ethUsdWad = feed.priceUsdWad;
        }
        const gated = refused.length ? { planned: res.planned + refused.length, skipped: res.skipped + refused.length, results: [...res.results, ...refused] } : {};
        const f = gate.first;
        const headGate = f
          ? { headDriftRefusal: { reason: f.reason, chainId: f.chainId, pricedAtBlock: typeof f.pricedAtBlock === "bigint" ? f.pricedAtBlock.toString() : null, signerHead: typeof f.signerHead === "bigint" ? f.signerHead.toString() : null } }
          : {};
        return { ...res, ...gated, ...headGate, planSkips: [...built.skipped, ...poked.skipped] };
      },
      overdrivePlanRefusal,
      statusFields: () => session.statusFields(),
      close: () => session.close(),
    };
  } catch (err) {
    session.close();
    throw err;
  }
}

export async function main(argv = process.argv.slice(2), env = process.env, deps = {}) {
  const stdout = deps.stdout ?? process.stdout;
  const stderr = deps.stderr ?? process.stderr;
  let cli;
  let config;
  let arming = { armed: false, config: null };
  try {
    // KEEPER_LIVE_ARMED=1 arms only with a complete live preflight (else LIVE_ARMED_REFUSED, exit 2, before any I/O);
    // "0" / unset run the dry-run scan plane; any other value is refused by assertKeeperDisarmed exactly as before.
    // W69: a PegKeeper pools file is inlined first, so the scan and the signer's call policy see the same rows.
    env = resolveKeeperTargetFiles(env);
    arming = resolveLiveArming(env, keeperLiveSpec(env));
    if (!arming.armed) assertKeeperDisarmed(env);
    if (arming.armed) {
      // every armed chain reads its signer head from at least two providers (before any I/O)
      const hostProblems = armedChainRpcHostProblems(arming.config);
      if (hostProblems.length) throw new LiveSignerError("LIVE_ARMED_REFUSED", `armed preflight failed: ${hostProblems.join("; ")}`);
    }
    cli = parseCliArgs(argv);
    if (cli.help) {
      stdout.write(
        [
          "APEX Wave 17-C — Zero-Collateral Permissionless EOA Protocol Keepers (Pure Lane A Dry-Run)",
          "Usage:",
          "  node keeper_runner.mjs --once [--state-dir <path>]",
          "  node keeper_runner.mjs --poll-ms 3000 [--state-dir <path>]",
          "",
          "Safety: KEEPER_LIVE_ARMED=0 by default; KEEPER_LIVE_ARMED=1 without a complete live preflight (key, https RPC,",
          "        private relay, caps) exits 2 before any I/O; any other non-0 value exits 2.",
          "Kill-switch: create state/paper/keepers_evm/HALT to immediately halt execution.",
        ].join("\n") + "\n",
      );
      return 0;
    }
    config = loadRunnerConfig(arming.armed ? scanPlaneEnv(env, "KEEPER_LIVE_ARMED") : env, {
      ...(cli.pollMs != null ? { pollMs: cli.pollMs } : {}),
      ...(cli.stateDir != null ? { stateDir: cli.stateDir } : {}),
    });
    if (arming.armed) {
      // every armed chain this runner scans reads its scan head from at least two providers too (before any I/O)
      const scanProblems = armedChainScanHostProblems(arming.config, config);
      if (scanProblems.length) throw new LiveSignerError("LIVE_ARMED_REFUSED", `armed preflight failed: ${scanProblems.join("; ")}`);
      // round 2: every armed chain has a USD price for its own gas token (the breaker charges reverts in it)
      let priceProblems;
      try {
        priceProblems = armedChainNativeUsdProblems(arming.config, config, env, {
          ethScan: Boolean(deps.ethRpc) || config.ethRpcUrls.length > 0,
          baseScan: Boolean(deps.baseRpc) || config.baseRpcUrls.length > 0,
        });
      } catch (err) {
        priceProblems = [`ARMED_CHAIN_NATIVE_USD_INVALID: ${errText(err, 160)}`];
      }
      if (priceProblems.length) throw new LiveSignerError("LIVE_ARMED_REFUSED", `armed preflight failed: ${priceProblems.join("; ")}`);
    }
  } catch (err) {
    stderr.write(`${redactUrl(`[keeper_runner] refused: ${errText(err, 240)}`)}\n`);
    return 2;
  }

  const breaker = createKeeperBreaker({
    statePath: config.breakerStatePath,
    haltPath: config.haltPath,
    maxRollingGasUsd: config.maxRollingGasUsd,
    windowS: config.breakerWindowS,
    maxConsecutiveReverts: config.maxConsecutiveReverts,
    now: deps.now,
  });
  const scanEnv = arming.armed ? scanPlaneEnv(env, "KEEPER_LIVE_ARMED") : env;
  let liveSources;
  try {
    config.cascade = keeperCascadeSettings(env);
    config.backrunMultihop = keeperBackrunMultihopSettings(env);
    // W69: real planner inputs (null unless KEEPER_BACKRUN_MULTIHOP_LIVE_PLANS=1 and its pool registry file is set)
    liveSources = keeperLiveOverdriveSources(env, config);
    // W69: null unless KEEPER_AAVE_V3_DISCOVERY=1 (a chain without >= 2 distinct providers is refused alone, r2)
    const aaveCfg = aaveV3DiscoveryConfig(env, { stateDir: config.stateDir, ...(deps.aaveV3RpcFactory ? { rpcFactory: deps.aaveV3RpcFactory } : {}) });
    // W69 PR 3: each sized candidate is quoted and simulated on the executor; a plan reaches the signer only when armed
    // AND KEEPER_CASCADE_LIVE_PLANS=1 (runKeeperCycle), else it is recorded in keeper_status.json only
    const exec = aaveCfg ? createAaveV3ExecPlanner({ executors: aaveV3ExecutorsFromEnv(env, aaveCfg.chains.map((c) => c.chainId)), settings: config.cascade }) : null;
    liveSources.aaveV3Discovery = aaveCfg ? createAaveV3DiscoverySource(aaveCfg, { exec }) : null;
    // W69: null unless KEEPER_COMPOUND_V3_DISCOVERY=1 (a chain without >= 2 distinct providers is refused alone, r2)
    const compCfg = compoundV3DiscoveryConfig(env, { stateDir: config.stateDir, ...(deps.compoundV3RpcFactory ? { rpcFactory: deps.compoundV3RpcFactory } : {}) });
    // W69 PR 2: each Comet with live candidates is quoted and simulated on the executor (FLASH_MORPHO); a plan reaches
    // the signer only when armed AND KEEPER_CASCADE_LIVE_PLANS=1, through the handoff journal, else keeper_status.json only
    const compExec = compCfg ? createCompoundV3ExecPlanner({ executors: aaveV3ExecutorsFromEnv(env, compCfg.chains.map((c) => c.chainId)), settings: config.cascade }) : null;
    liveSources.compoundV3Discovery = compCfg ? createCompoundV3DiscoverySource(compCfg, { exec: compExec }) : null;
  } catch (err) {
    stderr.write(`${redactUrl(`[keeper_runner] refused: ${errText(err, 240)}`)}\n`);
    return 2;
  }

  let live = null;
  if (arming.armed) {
    try {
      live = await openKeeperLive({ env, config, armedConfig: arming.config, breaker, deps });
    } catch (err) {
      const code = err instanceof LiveSignerError ? err.code : "LIVE_PREFLIGHT_FAILED";
      stderr.write(`${redactUrl(`[keeper_runner] refused: LIVE_ARMED_REFUSED: live preflight failed (${code}: ${errText(err, 200)})`)}\n`);
      return 2;
    }
    stderr.write(`[keeper_runner] LIVE ARMED: signer ${maskAddress(live.signerAddress)} on chain(s) ${live.chains.join(",")}\n`);
  }
  // W68 SPEED-8: armed native kernels only on explicit opt-in (golden self-test + runtime cross-check + demotion latch).
  try {
    const nat = await activateKeeperArmedNativeKernels({ env, armed: arming.armed, importFn: deps.nativeImportFn ?? null });
    if (nat) stderr.write(`[keeper_runner] armed native kernels: ${nat.activeEngine}${nat.reason ? ` (${nat.reason})` : ""}\n`);
  } catch (err) {
    live?.close();
    stderr.write(`${redactUrl(`[keeper_runner] refused: ${errText(err, 240)}`)}\n`);
    return 2;
  }

  if (cli.once) {
    try {
      const out = await runKeeperCycle({
        config,
        breaker,
        ethRpc: deps.ethRpc ?? null,
        baseRpc: deps.baseRpc ?? null,
        now: deps.now ?? (() => Date.now()),
        live,
        cascade: deps.cascade ?? liveSources.cascade,
        backrunMultihop: deps.backrunMultihop ?? liveSources.backrunMultihop,
        aaveV3Discovery: liveSources.aaveV3Discovery,
        compoundV3Discovery: liveSources.compoundV3Discovery,
      });
      stdout.write(`${redactUrl(JSON.stringify(out))}\n`);
      await liveSources.aaveV3Discovery?.indexing(); // --once: the background log index run finishes before exit
      await liveSources.compoundV3Discovery?.indexing();
      return out.breaker?.ok === false ? 3 : 0;
    } finally {
      live?.close();
    }
  }

  // W68 push-by-default: a configured newHeads stream wakes cycles (each cycle reads its own head over HTTP); the poll
  // timer runs on its own interval and starts a cycle while some scanned chain has no healthy stream. See push_trigger.mjs.
  const push = createEvmPushSet({
    chains: [
      { label: "ethereum", wsUrls: config.ethWsUrls, rpcUrls: config.ethRpcUrls },
      { label: "base", wsUrls: config.baseWsUrls, rpcUrls: config.baseRpcUrls },
    ],
    pollMs: config.pollMs,
    now: deps.now ?? Date.now,
    ...(deps.pushMinWakeSpacingMs !== undefined ? { minWakeSpacingMs: deps.pushMinWakeSpacingMs } : {}),
  });
  KEEPER_SOAK_METRICS.attachPushTrigger(() => push.set.health());
  let pollDue = true; // the first cycle always runs

  // W68 round 5 (Gemini P1, starvation): the poll timer, the SIGINT / SIGTERM handlers and the maxCycles check are all in
  // place BEFORE any stream opens, and nothing on the startup or control path awaits the coalesced loop (its trigger()
  // drains until idle, which a steady stream of wakes can postpone forever). `stopped` makes every run queued after
  // shutdown a no-op, so a stream can never extend the process past SIGTERM / maxCycles.
  let cycles = 0;
  let stopped = false;
  let onCycleDone = null;
  const loop = createCoalescedLoop(
    async () => {
      if (stopped) return;
      const woken = await push.set.takeWakes();
      if (stopped) return; // shut down during the wake spacing
      const polled = pollDue;
      pollDue = false;
      if (!polled && Object.keys(woken).length === 0) return; // a queued run whose wake an earlier cycle consumed
      cycles += 1;
      try {
        const out = await runKeeperCycle({
          config,
          breaker,
          ethRpc: deps.ethRpc ?? null,
          baseRpc: deps.baseRpc ?? null,
          now: deps.now ?? (() => Date.now()),
          live,
          cascade: deps.cascade ?? liveSources.cascade,
          backrunMultihop: deps.backrunMultihop ?? liveSources.backrunMultihop,
          aaveV3Discovery: liveSources.aaveV3Discovery,
          compoundV3Discovery: liveSources.compoundV3Discovery,
        });
        stdout.write(
          `${redactUrl(JSON.stringify({ ts: out.updatedUtc, mode: out.mode, halted: out.breaker.halted, totalReady: out.totalReady, durationMs: out.durationMs }))}\n`,
        );
      } finally {
        if (typeof onCycleDone === "function") onCycleDone(); // a failed cycle still counts toward maxCycles
      }
    },
    {
      onError: (err) => {
        stderr.write(`${redactUrl(`[keeper_runner] cycle error: ${errText(err, 200)}`)}\n`);
      },
    },
  );

  const wsTriggers = [];
  const startWs = (urls, label, expectedChainId) => {
    if (!urls.length) return;
    const trig = createWsNewHeadsTrigger({
      urls,
      label,
      expectedChainId,
      WebSocketImpl: deps.WebSocketImpl ?? globalThis.WebSocket,
      env: scanEnv,
      onHead: (h) => {
        if (stopped) return false;
        const gate = push.gates[label];
        if (gate && !gate.offer(evmHeadToGateHead(h))) return false; // exact repeat (fan-in): no extra wake
        push.set.notePush();
        void loop.trigger();
        return true;
      },
      onClose: ({ openSockets }) => {
        if (openSockets === 0) push.gates[label]?.markDown();
      },
      onError: (e) => {
        stderr.write(`${redactUrl(`[keeper_runner] ws(${e.label}) ${e.endpoint}: ${e.error}`)}\n`);
      },
    });
    wsTriggers.push(trig);
  };

  let resolveDone;
  const done = new Promise((resolve) => {
    resolveDone = resolve;
  });
  let timer = null;
  // W68 round 6 (Gemini P1, finding 2): drain BEFORE release. Synchronously: stop (queued runs become no-ops), clear the
  // poll timer, close the newHeads sockets, drop the signal handlers. Then await the ONE in-flight cycle and only then
  // close the live session (which releases the signer lock): a replacement process can never take the lock while this
  // one is still between sign and broadcast, and an in-flight reduce-only / FLATTEN finishes with the lock held. The
  // drain is bounded (SHUTDOWN_DRAIN_TIMEOUT_MS): on timeout the lock is NOT released here; main() resolves
  // SHUTDOWN_DRAIN_TIMEOUT_EXIT_CODE and the direct run exits the process (the session's exit hook then removes the lock
  // when no JS can sign any more; otherwise a dead holder's lock is reaped by the stale-lock takeover).
  let finishing = null;
  const finish = (code) => {
    if (finishing) return finishing;
    stopped = true;
    clearInterval(timer);
    onCycleDone = null;
    for (const t of wsTriggers) t.close();
    process.removeListener("SIGINT", shutdown);
    process.removeListener("SIGTERM", shutdown);
    finishing = (async () => {
      const { drained } = await drainInFlight(() => loop.idle(), { timeoutMs: deps.shutdownDrainTimeoutMs ?? SHUTDOWN_DRAIN_TIMEOUT_MS });
      if (!drained) {
        stderr.write("[keeper_runner] SHUTDOWN_DRAIN_TIMEOUT: the in-flight cycle did not finish; exiting with the signer lock held\n");
        resolveDone(SHUTDOWN_DRAIN_TIMEOUT_EXIT_CODE);
        return;
      }
      live?.close();
      resolveDone(code);
    })();
    return finishing;
  };
  const shutdown = () => {
    stdout.write("[keeper_runner] shutting down cleanly\n");
    finish(0);
  };
  onCycleDone = () => {
    if (deps.maxCycles !== undefined && cycles >= deps.maxCycles) finish(0);
  };
  timer = setInterval(() => {
    if (stopped || !push.set.onPollTick()) return;
    pollDue = true;
    void loop.trigger();
  }, config.pollMs);
  process.on("SIGINT", shutdown);
  process.on("SIGTERM", shutdown);

  // Streams open only now, with every control already armed; the first cycle is started, never awaited.
  try {
    startWs(config.ethWsUrls, "ethereum", 1);
    startWs(config.baseWsUrls, "base", 8453);
  } catch (err) {
    finish(1);
    throw err;
  }
  void loop.trigger();
  return await done;
}

const isDirectRun =
  process.argv[1] &&
  path.resolve(process.argv[1]).toLowerCase() === path.resolve(__filename).toLowerCase();

if (isDirectRun) {
  main().then(
    (code) => {
      // a timed-out shutdown drain leaves a hung cycle holding the event loop: exit now (the lock is never released early)
      if (code === SHUTDOWN_DRAIN_TIMEOUT_EXIT_CODE) process.exit(code);
      process.exitCode = code;
    },
    (err) => {
      process.stderr.write(`${redactUrl(`[keeper_runner] fatal: ${errText(err, 240)}`)}\n`);
      process.exit(1);
    },
  );
}
