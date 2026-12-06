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
  WAD,
  ZERO_ADDRESS,
  atomicWriteJson,
  createKeeperBreaker,
  decodeAddressAt,
  decodeUint256At,
  errText,
  isValidAddress,
  makeFailoverEvmRpc,
  parseDecimalToBigInt,
  redactUrl,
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
import { o1LatencyPath, startMonotonicTimer, updateO1LatencyFile } from "./o1_measured_latency.mjs";

// Wave 61 B10: process-lifetime soak totals embedded in keeper_status.json (observation only, never raises).
const KEEPER_SOAK_METRICS = new SoakMetrics();
import {
  KEEPER_DYNAMIC_PRIORITY_CEILING_GWEI,
  LiveSignerError,
  POLICY_SELECTORS,
  buildEvmCallPolicy,
  defaultHaltFiles,
  functionSelector,
  maskAddress,
  nativeUsdMicroFromEnv,
  openEvmLiveSession,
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

/**
 * Read a Chainlink AggregatorV3 ETH/USD price (read-only eth_call) as 1e18 WAD. Fails closed (`ok: false`) on a
 * non-positive answer, an incomplete round (`answeredInRound < roundId`), a future or stale `updatedAt`, or any
 * RPC / decode failure. Never throws.
 */
export async function readChainlinkEthUsd(rpc, { feed, nowS, maxAgeS = DEFAULT_ETH_USD_MAX_AGE_S, blockTag = "latest" } = {}) {
  try {
    if (!rpc || typeof rpc.eth_call !== "function" || !feed) return { ok: false, reason: "ORACLE_UNCONFIGURED", priceUsdWad: null };
    const [rd, dec] = await Promise.all([
      rpc.eth_call({ to: feed, data: SEL_LATEST_ROUND_DATA }, blockTag),
      rpc.eth_call({ to: feed, data: SEL_DECIMALS }, blockTag),
    ]);
    if (typeof rd !== "string" || rd.length < 2 + 64 * 5) return { ok: false, reason: "ORACLE_DECODE_FAILED", priceUsdWad: null };
    const roundId = decodeUint256At(rd, 0);
    const answerRaw = decodeUint256At(rd, 1);
    const updatedAt = decodeUint256At(rd, 3);
    const answeredInRound = decodeUint256At(rd, 4);
    const decimals = decodeUint256At(dec, 0);
    if (answerRaw === 0n || answerRaw >= 1n << 255n) return { ok: false, reason: "ORACLE_NON_POSITIVE_ANSWER", priceUsdWad: null };
    if (decimals > 36n) return { ok: false, reason: "ORACLE_DECODE_FAILED", priceUsdWad: null };
    if (answeredInRound < roundId) return { ok: false, reason: "ORACLE_INCOMPLETE_ROUND", priceUsdWad: null };
    const now = BigInt(Math.floor(Number(nowS)));
    if (updatedAt > now + 60n) return { ok: false, reason: "ORACLE_FUTURE_TIMESTAMP", priceUsdWad: null };
    if (now - updatedAt > BigInt(maxAgeS)) return { ok: false, reason: "ORACLE_STALE", priceUsdWad: null, ageS: Number(now - updatedAt) };
    const priceUsdWad = decimals <= 18n ? answerRaw * 10n ** (18n - decimals) : answerRaw / 10n ** (decimals - 18n);
    return { ok: true, reason: null, priceUsdWad, updatedAt, ageS: Number(now - updatedAt), feed };
  } catch (err) {
    return { ok: false, reason: "ORACLE_READ_FAILED", priceUsdWad: null };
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
export function createWsNewHeadsTrigger({
  urls = [],
  label = "evm",
  onHead = () => {},
  onError = () => {},
  WebSocketImpl = globalThis.WebSocket,
  reconnectDelayMs = 2_000,
  maxReconnectDelayMs = 30_000,
  env = process.env,
} = {}) {
  assertKeeperDisarmed(env);
  const normalized = (Array.isArray(urls) ? urls : []).filter(Boolean).map((u) => validateWsUrl(u));
  if (normalized.length === 0 || typeof WebSocketImpl !== "function") {
    return Object.freeze({
      active: false,
      close: () => {},
      stats: () => ({ active: false, label, endpoints: [], highestBlock: null, headsReceived: 0, triggersEmitted: 0, errors: 0 }),
    });
  }

  let closed = false;
  let highestBlock = null;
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

    const handleOpen = () => {
      if (closed) {
        try { ws.close(); } catch { /* ignore */ }
        return;
      }
      retries.set(idx, 0);
      try {
        ws.send(JSON.stringify({ jsonrpc: "2.0", id: 1, method: "eth_subscribe", params: ["newHeads"] }));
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
      if (!msg || msg.method !== "eth_subscription") return;
      const res = msg.params?.result;
      if (!res || typeof res.number !== "string" || !HEX_QTY_RE.test(res.number)) return;
      const blockNumber = BigInt(res.number);
      const timestampS = typeof res.timestamp === "string" && HEX_QTY_RE.test(res.timestamp) ? BigInt(res.timestamp) : null;
      const baseFeePerGas = typeof res.baseFeePerGas === "string" && HEX_QTY_RE.test(res.baseFeePerGas) ? BigInt(res.baseFeePerGas) : null;
      headsReceived++;
      if (highestBlock === null || blockNumber > highestBlock) {
        highestBlock = blockNumber;
        triggersEmitted++;
        onHead({ label, endpoint: ep.redacted, blockNumber, timestampS, baseFeePerGas });
      }
    };

    const handleError = (ev) => {
      errorCount++;
      onError({ label, endpoint: ep.redacted, error: redactUrl(ev?.error?.message || ev?.message || "ws error").slice(0, 160) });
    };

    const handleClose = () => {
      if (sockets.get(idx) === ws) sockets.delete(idx);
      if (!closed) schedule(idx, ep);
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
      highestBlock: highestBlock === null ? null : highestBlock.toString(),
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

/**
 * R-027 / #632 parity: the clippers Sky discovery may list are exactly the clippers this bot's signer call policy allows
 * Clipper.redo on for chain 1 (KEEPER_SKY_AUCTIONS_JSON clippers + KEEPER_ALLOWED_CALLS_JSON redo rows), labelled with
 * the configured ilk where known. Discovery reads this set and never adds to it.
 */
export function skyConfiguredClippers(env = {}) {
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
    if (cid === "1" && sel === POLICY_SELECTORS.clipperRedo) out.set(to, null);
  }
  for (const a of parseJsonEnv(env.KEEPER_SKY_AUCTIONS_JSON, [], "KEEPER_SKY_AUCTIONS_JSON")) {
    const c = String(a?.clipper ?? "").toLowerCase();
    if (out.get(c) === null && a?.ilk) out.set(c, String(a.ilk));
  }
  return out;
}

export function loadRunnerConfig(env = process.env, overrides = {}) {
  assertKeeperDisarmed(env);
  const stateDir = path.resolve(overrides.stateDir || env.KEEPER_STATE_DIR || DEFAULT_STATE_DIR);
  const haltPath = path.resolve(overrides.haltPath || env.KEEPER_HALT_FILE || path.join(stateDir, "HALT"));
  const breakerStatePath = path.join(stateDir, "breaker_state.json");
  const statusPath = path.join(stateDir, "keeper_status.json");
  const eventsPath = path.join(stateDir, "events.jsonl");

  const pollMsRaw = overrides.pollMs ?? (env.KEEPER_POLL_MS ? Number(env.KEEPER_POLL_MS) : 3000);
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
      pools: parseJsonEnv(env.KEEPER_PEGKEEPER_POOLS_JSON, [], "KEEPER_PEGKEEPER_POOLS_JSON"),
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
      discoveryIlks: String(env.KEEPER_SKY_ILKS || "").split(",").map((x) => x.trim()).filter(Boolean),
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
      out.push({ ...p, to: multicallAddress.toLowerCase(), data: encodeSkyPokeBark({ spotter, dog: p.to, ilk: o.ilkBytes32, barkData: p.data }), pokeSpotter: spotter, barkTarget: p.to });
    }
  }
  return { plans: out, skipped };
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
  fsImpl = fs,
  live = null,
  soakMetrics = KEEPER_SOAK_METRICS,
  cascade = null,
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
  let cascadeOverdrive = null;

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
            onSwitch: (sw) =>
              events.push({ ts: new Date(now()).toISOString(), level: "warn", event: "eth_rpc_failover", ...sw }),
          })
        : null);

    const resolvedBaseRpc =
      baseRpc ||
      (config.baseRpcUrls.length > 0
        ? makeFailoverEvmRpc(config.baseRpcUrls, {
            expectedChainId: BASE_CHAIN_ID,
            onSwitch: (sw) =>
              events.push({ ts: new Date(now()).toISOString(), level: "warn", event: "base_rpc_failover", ...sw }),
          })
        : null);

    // Wave 58: live ETH/USD per cycle (never a static $3,000). Ethereum keepers use the L1 feed; Avantis uses the
    // Base feed (falling back to the L1 reading). Unreadable / stale -> those keepers fail closed this cycle.
    const nowS = Math.floor(now() / 1000);
    let ethOracle = { ok: false, reason: "NO_ETH_RPC", priceUsdWad: null };
    if (config.ethPriceUsdWad !== null && config.ethPriceUsdWad !== undefined && config.ethPriceUsdWad > 0n) {
      ethOracle = { ok: true, reason: null, priceUsdWad: config.ethPriceUsdWad, source: "STATIC_OVERRIDE" };
    } else if (resolvedEthRpc) {
      ethOracle = { ...(await readChainlinkEthUsd(resolvedEthRpc, { feed: config.ethUsdFeed, nowS, maxAgeS: config.ethUsdMaxAgeS })), source: "CHAINLINK_L1" };
    }
    let baseOracle = ethOracle;
    if (resolvedBaseRpc && !(ethOracle.ok && ethOracle.source === "STATIC_OVERRIDE")) {
      const b = await readChainlinkEthUsd(resolvedBaseRpc, { feed: config.baseEthUsdFeed, nowS, maxAgeS: config.ethUsdMaxAgeS });
      baseOracle = b.ok ? { ...b, source: "CHAINLINK_BASE" } : ethOracle;
    }
    const ethPriceUsdWad = ethOracle.ok ? ethOracle.priceUsdWad : null;
    liveEthPriceUsdWad = ethPriceUsdWad;
    const basePriceUsdWad = baseOracle.ok ? baseOracle.priceUsdWad : null;
    ethUsdOracleSummary = {
      ethereum: { ok: ethOracle.ok, reason: ethOracle.reason ?? null, source: ethOracle.source ?? null, priceUsdWad: ethPriceUsdWad, ageS: ethOracle.ageS ?? null },
      base: { ok: baseOracle.ok, reason: baseOracle.reason ?? null, source: baseOracle.source ?? null, priceUsdWad: basePriceUsdWad, ageS: baseOracle.ageS ?? null },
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
        promise: timedScan("curve_pegkeeper_v2", () => scanPegKeepersV2({
          rpc: resolvedEthRpc,
          pools: config.pegKeeper.pools,
          ethPriceUsdWad,
          keeperAddress: config.keeperAddress,
          minProfitUsdWad: config.pegKeeper.minProfitUsdWad,
          maxBaseFeeWei: config.pegKeeper.maxBaseFeeWei,
          priorityFeeWei: ethPriorityFeeWei,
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
          const disc = await skyCycleAuctions({ rpc: resolvedEthRpc, sky: config.sky, events, now });
          const res = await scanSkyBarkRedo({
            rpc: resolvedEthRpc,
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
        promise: timedScan("avantis_base", () => scanAvantisBase({
          rpc: resolvedBaseRpc,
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
        }
      } catch (err) {
        cascadeOverdrive = { schema: CASCADE_OVERDRIVE_SCHEMA, error: errText(err, 200), entries: [], signerPlans: [] };
        events.push({ ts: new Date(now()).toISOString(), level: "error", event: "cascade_overdrive_error", error: errText(err, 180) });
      }
    }

    // Armed only: the live session re-simulates, caps, signs, journals and privately submits the best plan.
    if (live) {
      try {
        const cascadePlans = cascadeOverdrive?.liveForwarding === true ? cascadeOverdrive.signerPlans : [];
        liveExecution = await live.execute({ keepers, ethPriceUsdWad: liveEthPriceUsdWad, ...(cascadePlans.length ? { cascadePlans } : {}) });
      } catch (err) {
        liveExecution = { error: errText(err, 200), planned: 0, broadcast: 0, results: [] };
        events.push({ ts: new Date(now()).toISOString(), level: "error", event: "live_execution_error", error: errText(err, 180) });
      }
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
  const statusDoc = jsonSafe({
    schema: SCHEMA,
    mode: live ? "LIVE_ARMED_EOA_SIGNER" : "DRY_RUN_SIMULATION_ONLY",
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
 *   candidates = { aaveV3: [{ id, input, conflictKey?, livePlan? }], compoundV3: [...], skyClipper: [{ ..., gasUnits, clipper? }] }
 *   baseFeeWei (BigInt, required), revertBudgetRemainingWei? (BigInt), baseNonce? (relative offset; the signer owns
 *   real nonces), settings (keeperCascadeSettings).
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
  settings = keeperCascadeSettings({}),
} = {}) {
  if (typeof baseFeeWei !== "bigint" || baseFeeWei < 0n) throw new RangeError("cascade baseFeeWei must be a non-negative BigInt");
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
      const conflictKey = typeof c.conflictKey === "string" && c.conflictKey ? c.conflictKey : sized.defaultConflictKey ?? id;
      byId.set(id, { source, candidate: c, sized });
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
    const { source, candidate, sized } = byId.get(e.id);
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
    signerPlans.push({
      ...lp,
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
  const pegById = new Map((keepers?.curve_pegkeeper_v2?.opportunities ?? []).map((o) => [`curve_pegkeeper_v2:${o?.poolId}`, o]));
  return plans.map((p) => {
    if ((p.source === "sky_dog_bark" || p.source === "sky_clipper_redo") && vat) {
      return { ...p, realizedProbe: { to: vat, data: `${SEL_VAT_DAI}${addrWord(beneficiary)}`, scaleNum: WAD, scaleDen: 10n ** 27n * ethPriceUsdWad } };
    }
    if (p.source === "curve_pegkeeper_v2") {
      const o = pegById.get(p.id);
      if (!o || !isValidAddress(p.to)) return p;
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
 * Open the armed live session of keepers_evm (only after resolveLiveArming passed). The scanners then encode and
 * simulate with the live beneficiary; reverted live transactions are charged to this runner's own breaker.
 */
export async function openKeeperLive({ env, config, armedConfig, breaker, deps = {} }) {
  const fallbackNativeUsdMicro = nativeUsdMicroFromEnv(env, "KEEPER", 5_000_000_000n);
  const state = { ethUsdWad: null };
  // W67 KEEPERS-A-2/-3: the signer charges reverted gas (REVERTED), the net loss of a mined success whose measured
  // reward was below its gas (SUCCESS_NET_LOSS) and the worst case of a consumed nonce with no receipt on any endpoint
  // (UNKNOWN_OUTCOME); each counts toward the rolling USD budget and the consecutive streak. Measured winners only
  // reset the streak.
  const BREAKER_REASONS = { REVERTED: "LIVE_TX_REVERTED", SUCCESS_NET_LOSS: "LIVE_TX_SUCCESS_NET_LOSS", UNKNOWN_OUTCOME: "LIVE_TX_UNKNOWN_OUTCOME" };
  const bridge = {
    check: () => breaker.check(),
    recordRevert: ({ gasCostWei, outcome = "REVERTED" } = {}) => {
      const usdMicro = state.ethUsdWad ? state.ethUsdWad / 1_000_000_000_000n : fallbackNativeUsdMicro;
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
      haltFiles,
      now: deps.now,
      breaker: bridge,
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
    return {
      signerAddress: session.signerAddress,
      chains: session.chains,
      session,
      async execute({ keepers, ethPriceUsdWad, cascadePlans = [] }) {
        if (typeof ethPriceUsdWad === "bigint" && ethPriceUsdWad > 0n) state.ethUsdWad = ethPriceUsdWad;
        const built = buildKeeperLivePlans({ keepers, ethPriceUsdWad, beneficiary, takes });
        const pegKeepers = built.plans.filter((p) => p.source === "curve_pegkeeper_v2").map((p) => p.to);
        if (pegKeepers.length) {
          await resolvePegKeeperLpTokens({ pools: config.pegKeeper.pools, pegKeepers, ethCall: (call) => session.ethCall(1, call), cache: lpTokenCache });
        }
        const probed = attachKeeperRealizedProbes({ plans: built.plans, keepers, beneficiary, ethPriceUsdWad, vatAddress: config.sky.vatAddress, lpTokenFor: lpTokenCache });
        const poked = applySkyPokeBark({ plans: probed, keepers, spotterAddress: config.sky.spotterAddress });
        // W68: cascade plans arrive already sized, packed and bid (priorityFeeHintWei); the session re-simulates them
        // and its call policy, caps and minimum net still decide exactly as for every other plan.
        const res = await session.executePlans([...poked.plans, ...(Array.isArray(cascadePlans) ? cascadePlans : [])]);
        return { ...res, planSkips: [...built.skipped, ...poked.skipped] };
      },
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
    arming = resolveLiveArming(env, keeperLiveSpec(env));
    if (!arming.armed) assertKeeperDisarmed(env);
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
  try {
    config.cascade = keeperCascadeSettings(env);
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
        cascade: deps.cascade ?? null,
      });
      stdout.write(`${redactUrl(JSON.stringify(out))}\n`);
      return out.breaker?.ok === false ? 3 : 0;
    } finally {
      live?.close();
    }
  }

  let cycles = 0;
  let onCycleDone = null;
  const loop = createCoalescedLoop(
    async () => {
      cycles += 1;
      const out = await runKeeperCycle({
        config,
        breaker,
        ethRpc: deps.ethRpc ?? null,
        baseRpc: deps.baseRpc ?? null,
        now: deps.now ?? (() => Date.now()),
        live,
        cascade: deps.cascade ?? null,
      });
      stdout.write(
        `${redactUrl(JSON.stringify({ ts: out.updatedUtc, mode: out.mode, halted: out.breaker.halted, totalReady: out.totalReady, durationMs: out.durationMs }))}\n`,
      );
      if (typeof onCycleDone === "function") onCycleDone();
    },
    {
      onError: (err) => {
        stderr.write(`${redactUrl(`[keeper_runner] cycle error: ${errText(err, 200)}`)}\n`);
      },
    },
  );

  const wsTriggers = [];
  const startWs = (urls, label) => {
    if (!urls.length) return;
    const trig = createWsNewHeadsTrigger({
      urls,
      label,
      WebSocketImpl: deps.WebSocketImpl ?? globalThis.WebSocket,
      env: scanEnv,
      onHead: () => {
        void loop.trigger();
      },
      onError: (e) => {
        stderr.write(`${redactUrl(`[keeper_runner] ws(${e.label}) ${e.endpoint}: ${e.error}`)}\n`);
      },
    });
    wsTriggers.push(trig);
  };
  startWs(config.ethWsUrls, "ethereum");
  startWs(config.baseWsUrls, "base");

  await loop.trigger();
  if (deps.maxCycles !== undefined && cycles >= deps.maxCycles) {
    for (const t of wsTriggers) t.close();
    live?.close();
    return 0;
  }

  return await new Promise((resolve) => {
    let settled = false;
    const finish = (code) => {
      if (settled) return;
      settled = true;
      clearInterval(timer);
      onCycleDone = null;
      for (const t of wsTriggers) t.close();
      live?.close();
      process.removeListener("SIGINT", shutdown);
      process.removeListener("SIGTERM", shutdown);
      resolve(code);
    };
    const checkMax = () => {
      if (deps.maxCycles !== undefined && cycles >= deps.maxCycles) finish(0);
    };
    onCycleDone = checkMax;
    const timer = setInterval(() => {
      void loop.trigger();
    }, config.pollMs);

    const shutdown = () => {
      stdout.write("[keeper_runner] shutting down cleanly\n");
      finish(0);
    };
    process.on("SIGINT", shutdown);
    process.on("SIGTERM", shutdown);
    checkMax();
  });
}

const isDirectRun =
  process.argv[1] &&
  path.resolve(process.argv[1]).toLowerCase() === path.resolve(__filename).toLowerCase();

if (isDirectRun) {
  main().then(
    (code) => {
      process.exitCode = code;
    },
    (err) => {
      process.stderr.write(`${redactUrl(`[keeper_runner] fatal: ${errText(err, 240)}`)}\n`);
      process.exit(1);
    },
  );
}
