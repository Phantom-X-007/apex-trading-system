/**
 * APEX EVM Hidden Edges Bot — unified coalesced DRY-RUN loop (Wave 17-G, Lane A).
 *
 * One loop over three scanners (Uniswap Firepit/TokenJar basket, Morpho PreLiquidation + AdaptiveCurveIRM, Euler V2
 * EVC batch liquidation). Each cycle: HALT + circuit-breaker gate -> scanners -> de-duplicated alerts ->
 * atomic state/paper/evm_hidden_edges_bot/keeper_status.json + size-rotated events.jsonl.
 *
 *   node hidden_edges_runner.mjs --once                 one cycle, then exit
 *   node hidden_edges_runner.mjs --poll-ms 3000         coalesced loop (a slow cycle queues exactly one more)
 *   node hidden_edges_runner.mjs --once --offline-sample  deterministic fixtures, no network at all
 *   kill switch: create state/paper/evm_hidden_edges_bot/HALT
 *
 * HIDDEN_EDGES_LIVE_ARMED=0 (default) runs the read-only scan plane: its RPC client has a read-only method allowlist and
 * cannot broadcast. Wave 58 PR-B8 (Lane B): HIDDEN_EDGES_LIVE_ARMED=1 arms ONLY after the shared live preflight
 * (keepers_evm/evm_live_signer.mjs: key, https RPC, private relay / sequencer, caps, V3 executor) passes — otherwise
 * exit 2 before any I/O, and never with --offline-sample. Armed, READY Morpho PreLiquidations go through
 * ApexAtomicFlashExecutorV3.executeMorphoPreLiq and executable Euler batches through a direct-EOA EVC.batch (owner
 * unwind routes ending in verifyDebtMax), each re-simulated, capped, signed, journaled and privately submitted.
 */
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import {
  SCHEMA_VERSION, BROADCAST_CAPABLE, DEFAULT_STATE_DIR, SafetyError, assertDryRunOnly, atomicWriteFileSync, appendEvent,
  checkHalt, createCircuitBreaker, errText, loadEnvFile, makeFailoverRpc, parseDecimalToScaled, redactUrl, reqInt, safeJson, sleep,
  maskAddress, splitList, toQuantity, MULTICALL3_ATTESTATION_EXCEPTIONS, rpcProviderKey,
} from "./rpc_and_safety.mjs";
import { firepitConfigFromEnv, scanFirepit } from "./firepit_basket_scanner.mjs";
import {
  LiveSignerError, createLiveReadRpc, openEvmLiveSession, resolveLiveArming, scanPlaneEnv, weiToUsdUnits,
} from "../keepers_evm/evm_live_signer.mjs";
import { armedChainRpcHostProblems, readCanonicalBlockHashes, readMaxSignerHead, signerHeadGate } from "../keepers_evm/keeper_runner.mjs";
import { SoakMetrics, elapsedMs } from "../keepers_evm/soak_metrics.mjs";
import { createEvmPushSet, createPollDeadline, WS_CHAIN_ID_REQUEST, WS_CHAIN_ID_TIMEOUT_MS, parseExpectedChainId, wsChainIdVerdict } from "../keepers_evm/push_trigger.mjs";
import { evmStatusModeFields } from "../keepers_evm/evm_status_mode.mjs";

// Wave 61 B10: process-lifetime soak totals embedded in keeper_status.json (observation only, never raises).
const HIDDEN_EDGES_SOAK_METRICS = new SoakMetrics();
import {
  SCAN_ONLY_REASON, TWELVE_SECOND_CHAIN_IDS, armedChainRefusal, armedScanHostProblems, buildEulerEvcPlans, quorumEthCall, createSimRevertCooldown, buildMorphoPreLiqPlans, eulerChainRefusal,
  eulerProfitTokenProblems,
  hiddenEdgesLiveSpec, isArmedExecutionChain, loadHiddenEdgesRoutes, nativeUsdResolver,
} from "./hidden_edges_live_plans.mjs";
import { isWrappedNativeToken, usdMicroToWei } from "../keepers_evm/executor_v3_encoder.mjs";
import { checkMorphoTargetsFile, createMorphoScanState, morphoConfigFromEnv, scanMorpho } from "./morpho_preliq_watcher.mjs";
import { morphoBlueLiqEnabled, scanMorphoBlueLiq } from "./morpho_blue_liq_scanner.mjs";
import { morphoBlueExecutorFromEnv, morphoBlueLiqLivePlans } from "./morpho_blue_liq_exec.mjs";
import {
  EVC_MIN_SUB_ACCOUNT_ID, EVC_MAX_SUB_ACCOUNT_ID, deriveEvcSubAccount, eulerConfigFromEnv, scanEuler,
} from "./euler_evc_scanner.mjs";
import {
  FOUR_PRIVATE_BUILDERS,
  SCHEMA as NEXTGEN_REVM_GATE_SCHEMA,
  evaluateHiddenEdgeBundle,
  planMultiBuilderPrivateFanout,
  verifyRevmSimulationGate,
} from "./revm_multibuilder_gate.mjs";
import {
  FLEET_KERNELS_CONTRACT,
  evaluateHiddenEdgePgaGate,
  fleetKernelsContract,
  loadNativePgaKernel,
  mcPgaNashTipWeiTwin,
  nativePgaKernelStatus,
  resetNativePgaKernel,
  solveHiddenEdgePgaTipWei,
} from "./native_pga_kernel.mjs";

const MODULE_DIR = path.dirname(fileURLToPath(import.meta.url));
const REALERT_EVERY_CYCLES = 30;
export const PGA_ADVISORY_SCHEMA = "apex.pga_gas_optimizer.fee_advisory.v1";
export const DEFAULT_PGA_ADVISORY_PATH = path.resolve(MODULE_DIR, "..", "state", "paper", "pga_gas_optimizer", "fee_advisory.json");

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

function verifyPgaAdvisorySeal(adv) {
  if (!adv || typeof adv !== "object" || typeof adv.sha256 !== "string") return false;
  const { sha256, ...body } = adv;
  if (!/^[0-9a-fA-F]{64}$/.test(sha256)) return false;
  const want = crypto.createHash("sha256").update(JSON.stringify(sortJsonKeys(body))).digest();
  const got = Buffer.from(sha256, "hex");
  return got.length === want.length && crypto.timingSafeEqual(got, want);
}

/**
 * Optional, fail-closed consumer for `pga_gas_optimizer/fee_advisory.json`.
 * Verifies schema, disarmed flags, canonical SHA-256 seal, HALT flag, mode, and TTL before
 * returning exact BigInt wei fees. Never throws on missing/stale/corrupt files.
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

/** Validates a read-only WS URL (`wss://` or loopback `ws://` only; rejects embedded credentials). */
export function validateWsUrl(url) {
  if (typeof url !== "string" || !url.trim()) {
    throw new SafetyError("BAD_CONFIG", "WS URL must be a non-empty string");
  }
  const raw = url.trim();
  let parsed;
  try {
    parsed = new URL(raw);
  } catch {
    throw new SafetyError("BAD_CONFIG", `invalid WS URL: ${redactUrl(raw).slice(0, 64)}`);
  }
  if (parsed.username || parsed.password) {
    throw new SafetyError("BAD_CONFIG", `WS URL must not embed credentials: ${redactUrl(raw).slice(0, 64)}`);
  }
  const loopback = WS_LOOPBACK_HOSTS.has(parsed.hostname);
  if (parsed.protocol !== "wss:" && !(parsed.protocol === "ws:" && loopback)) {
    throw new SafetyError("BAD_CONFIG", `WS URL must use wss:// (or loopback ws://): ${redactUrl(raw).slice(0, 64)}`);
  }
  return { url: raw, redacted: redactUrl(raw), loopback };
}

/**
 * Node 22 built-in `WebSocket` `eth_subscribe("newHeads")` event-driven trigger.
 * Enforces `HIDDEN_EDGES_LIVE_ARMED=0` and falls back seamlessly to poll timer when WS is absent/disconnected.
 */
const NEW_HEADS_SUBSCRIBE = JSON.stringify({ jsonrpc: "2.0", id: 1, method: "eth_subscribe", params: ["newHeads"] });

export function createWsNewHeadsTrigger({
  urls = [],
  onHead = () => {},
  onError = () => {},
  onClose = () => {}, // W68: { endpoint, openSockets } on every socket close (0 open => the stream is down)
  expectedChainId = null, // W68 round 3: each socket must prove this chain (eth_chainId) before it subscribes
  WebSocketImpl = globalThis.WebSocket,
  reconnectDelayMs = 1_500,
  maxReconnectDelayMs = 30_000,
  chainIdTimeoutMs = WS_CHAIN_ID_TIMEOUT_MS,
  env = process.env,
} = {}) {
  assertDryRunOnly(env);
  const normalized = (Array.isArray(urls) ? urls : []).filter(Boolean).map((u) => validateWsUrl(u));
  if (normalized.length === 0 || typeof WebSocketImpl !== "function") {
    return Object.freeze({
      active: false,
      close: () => {},
      stats: () => ({ active: false, endpoints: [], lastAcceptedBlock: null, refusedEndpoints: 0, headsReceived: 0, triggersEmitted: 0, errors: 0 }),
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
      onError({ endpoint: ep.redacted, error: errText(err) });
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
        onError({ endpoint: ep.redacted, error: "CHAIN_ID_TIMEOUT: no eth_chainId reply, reconnecting" });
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
        onError({ endpoint: ep.redacted, error: errText(err) });
      }
    };

    const handleMessage = (ev) => {
      if (closed) return;
      const raw = ev && typeof ev === "object" && "data" in ev ? ev.data : ev;
      let msg;
      try {
        const text = typeof raw === "string" ? raw : Buffer.isBuffer(raw) ? raw.toString("utf8") : String(raw ?? "");
        if (!text || text.length > 262_144) return;
        msg = JSON.parse(text);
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
          onError({ endpoint: ep.redacted, error: verdict === "WRONG_CHAIN" ? `WRONG_CHAIN: socket refused (expected chain ${wantChainId})` : "CHAIN_ID_UNVERIFIED: reconnecting" });
          try { ws.close(); } catch { /* ignore */ }
          return;
        }
        chainOk = true;
        retries.set(idx, 0);
        try {
          ws.send(NEW_HEADS_SUBSCRIBE);
        } catch (err) {
          errorCount++;
          onError({ endpoint: ep.redacted, error: errText(err, 160) });
        }
        return;
      }
      if (!msg || msg.method !== "eth_subscription") return;
      const h = msg.params?.result;
      if (!h || typeof h.number !== "string" || !HEX_QTY_RE.test(h.number)) return;
      const number = BigInt(h.number);
      const timestampS = typeof h.timestamp === "string" && HEX_QTY_RE.test(h.timestamp) ? BigInt(h.timestamp) : null;
      const baseFeePerGas = typeof h.baseFeePerGas === "string" && HEX_QTY_RE.test(h.baseFeePerGas) ? BigInt(h.baseFeePerGas) : null;
      headsReceived++;
      const hash = typeof h.hash === "string" && /^0x[0-9a-fA-F]{64}$/.test(h.hash) ? h.hash.toLowerCase() : null;
      if (lastAcceptedBlock !== null && number === lastAcceptedBlock && hash === lastAcceptedHash) return; // fan-in repeat
      triggersEmitted++;
      lastAcceptedBlock = number; // fan-in filter + observation (never a refusal of a different head)
      lastAcceptedHash = hash;
      onHead({ endpoint: ep.redacted, number, timestampS, baseFeePerGas, hash, rawHead: h });
    };

    const handleError = (ev) => {
      errorCount++;
      onError({ endpoint: ep.redacted, error: redactUrl(ev?.error?.message || ev?.message || "ws error").slice(0, 160) });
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
      endpoints: normalized.map((e) => e.redacted),
      lastAcceptedBlock: lastAcceptedBlock === null ? null : lastAcceptedBlock.toString(),
      refusedEndpoints: refusedEndpoints.size,
      headsReceived,
      triggersEmitted,
      errors: errorCount,
    }),
  });
}

/**
 * Shared chain/head/gas + bounded static-metadata cache so Firepit, Morpho PreLiq, and Euler EVC
 * coalesce per-tick `eth_getBlockByNumber("latest")` / `eth_gasPrice` / `eth_chainId` calls and
 * avoid re-fetching immutable/slow-changing metadata (`decimals()`, `Firepit.threshold()`,
 * `idToMarketParams`, `preLiquidationParams`, Euler vault discount/coolOff/LTV) on every tick.
 */
export function createHiddenEdgesContextCache({
  headTtlMs = 1_500,
  gasTtlMs = 3_000,
  staticMetaTtlMs = 300_000,
  maxStaticEntries = 4_096,
} = {}) {
  const headCache = new Map(); // chainKey -> { block, tsMs }
  const headInflight = new Map();
  const gasCache = new Map(); // chainKey -> { gasHex, tsMs }
  const gasInflight = new Map();
  const chainIdCache = new Map(); // chainKey -> chainIdHex
  const staticEntries = new Map(); // key -> { value, tsMs }

  const counters = {
    headHits: 0,
    headMisses: 0,
    gasHits: 0,
    gasMisses: 0,
    chainIdHits: 0,
    staticMetaHits: 0,
    staticMetaMisses: 0,
    headInvalidations: 0,
    blockInvalidations: 0,
  };

  const staticMeta = {
    get(key, nowMs = Date.now()) {
      const entry = staticEntries.get(key);
      if (!entry) {
        counters.staticMetaMisses++;
        return undefined;
      }
      if (nowMs - entry.tsMs > staticMetaTtlMs) {
        staticEntries.delete(key);
        counters.staticMetaMisses++;
        return undefined;
      }
      // LRU touch
      staticEntries.delete(key);
      staticEntries.set(key, entry);
      counters.staticMetaHits++;
      return entry.value;
    },
    set(key, value, nowMs = Date.now()) {
      staticEntries.delete(key);
      staticEntries.set(key, { value, tsMs: nowMs });
      while (staticEntries.size > maxStaticEntries) {
        const oldest = staticEntries.keys().next().value;
        if (oldest === undefined) break;
        staticEntries.delete(oldest);
      }
    },
    clear() {
      staticEntries.clear();
    },
    get size() {
      return staticEntries.size;
    },
  };

  function invalidateBlockState(chainId = null) {
    counters.blockInvalidations++;
    if (chainId === null || chainId === undefined) {
      headCache.clear();
      gasCache.clear();
    } else {
      const k = String(chainId);
      headCache.delete(k);
      gasCache.delete(k);
    }
  }

  // W68: a WS newHeads head is a WAKE-UP only. It is never written into the head cache (the old seedWsHead let a WS
  // head stand in for eth_getBlockByNumber("latest") for headTtlMs, bypassing STALE_HEAD on a stale HTTP RPC): every
  // cycle drops the cached head instead, so each scanner's getHead() is one fresh read of the bot's own HTTP RPC.
  function invalidateHead(chainId = null) {
    counters.headInvalidations++;
    if (chainId === null || chainId === undefined) headCache.clear();
    else headCache.delete(String(chainId));
  }

  function wrapRpc(rpc, { chainId, nowMs = Date.now(), pgaFeeWei = null } = {}) {
    if (!rpc || typeof rpc.call !== "function") return rpc;
    const k = String(chainId ?? "default");
    return {
      ...rpc,
      async call(method, params = []) {
        if (method === "eth_chainId") {
          const cached = chainIdCache.get(k);
          if (cached !== undefined) {
            counters.chainIdHits++;
            return cached;
          }
          const res = await rpc.call(method, params);
          chainIdCache.set(k, res);
          return res;
        }
        if (method === "eth_getBlockByNumber" && params[0] === "latest" && params[1] === false) {
          const cached = headCache.get(k);
          if (cached && nowMs - cached.tsMs <= headTtlMs) {
            counters.headHits++;
            return cached.block;
          }
          if (headInflight.has(k)) {
            counters.headHits++;
            return headInflight.get(k);
          }
          counters.headMisses++;
          const p = Promise.resolve(rpc.call(method, params))
            .then((block) => {
              headCache.set(k, { block, tsMs: nowMs });
              return block;
            })
            .finally(() => {
              headInflight.delete(k);
            });
          headInflight.set(k, p);
          return p;
        }
        if (method === "eth_gasPrice") {
          if (typeof pgaFeeWei === "bigint" && pgaFeeWei > 0n) {
            counters.gasHits++;
            return toQuantity(pgaFeeWei);
          }
          const cached = gasCache.get(k);
          if (cached && nowMs - cached.tsMs <= gasTtlMs) {
            counters.gasHits++;
            return cached.gasHex;
          }
          if (gasInflight.has(k)) {
            counters.gasHits++;
            return gasInflight.get(k);
          }
          counters.gasMisses++;
          const p = Promise.resolve(rpc.call(method, params))
            .then((gasHex) => {
              gasCache.set(k, { gasHex, tsMs: nowMs });
              return gasHex;
            })
            .finally(() => {
              gasInflight.delete(k);
            });
          gasInflight.set(k, p);
          return p;
        }
        return rpc.call(method, params);
      },
    };
  }

  return Object.freeze({
    staticMeta,
    invalidateBlockState,
    invalidateHead,
    wrapRpc,
    stats: () => ({
      ...counters,
      staticMetaEntries: staticEntries.size,
      headTtlMs,
      gasTtlMs,
      staticMetaTtlMs,
    }),
  });
}

export const HELP = `usage: node hidden_edges_runner.mjs [--once] [--poll-ms N] [--offline-sample] [--state-dir DIR] [--help]
  --once             run one cycle and exit (exit 3 if HALT or the circuit breaker is tripped)
  --poll-ms N        loop interval in ms (500..600000, default 3000)
  --offline-sample   run the scanners on built-in fixtures; no network access
  --state-dir DIR    state directory (default state/paper/evm_hidden_edges_bot, HIDDEN_EDGES_STATE_DIR overrides)
DRY RUN ONLY by default (HIDDEN_EDGES_LIVE_ARMED=0 never signs). HIDDEN_EDGES_LIVE_ARMED=1 arms only with a complete
live preflight (key, https RPC, private relay, caps, V3 executor for Morpho routes), never with --offline-sample; else exit 2.`;

export function parseArgs(argv) {
  // W68: 1,000 ms is the FALLBACK poll (no WS, a scanner chain without WS, or a stale stream); a healthy newHeads
  // stream suppresses it. Morpho / Euler run on 2 s rollups too, where 3 s missed heads (cost: ~3x RPC reads).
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
    } else throw new SafetyError("USAGE", `unknown argument ${String(a).slice(0, 40)}`);
  }
  return out;
}

/**
 * Coalesce triggers of an async task: a trigger while it runs queues exactly one more run, started as soon as the
 * current one finishes (a burst during a slow scan costs one rescan; no trigger is silently dropped or doubled).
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
  return { trigger, get busy() { return running !== null; } };
}

export function buildConfig(env, args) {
  const stateDir = path.resolve(args.stateDir || env.HIDDEN_EDGES_STATE_DIR || DEFAULT_STATE_DIR);
  const wsUrls = splitList(env.HIDDEN_EDGES_WS_URLS).map((u) => validateWsUrl(u).url);
  const pgaAdvisoryPath = env.HIDDEN_EDGES_PGA_ADVISORY_FILE ? path.resolve(env.HIDDEN_EDGES_PGA_ADVISORY_FILE) : null;
  const staticMetaTtlMs = reqInt("HIDDEN_EDGES_STATIC_META_TTL_MS", Number(env.HIDDEN_EDGES_STATIC_META_TTL_MS || 300_000), {
    min: 1_000,
    max: 86_400_000,
  });
  // W69: the Morpho Blue liquidation execution plan simulates against the signer's own V3 executor variable
  const morpho = { ...morphoConfigFromEnv(env), blueLiqExec: null };
  morpho.blueLiqExec = { executor: morphoBlueExecutorFromEnv(env, morpho.chainId), maxExec: 8 };
  // W69: an enabled Morpho scanner's MORPHO_TARGETS_FILE is loaded and validated once here, before any I/O (a missing,
  // symlinked, oversized or malformed file, or one for another chain / MORPHO_BLUE, is a SafetyError: exit 2). Each
  // cycle still re-reads it, so an edited file takes effect without a restart (and an edit that breaks it fails that
  // Morpho scan closed).
  checkMorphoTargetsFile(morpho);
  return {
    stateDir,
    wsUrls,
    pgaAdvisoryPath,
    staticMetaTtlMs,
    firepit: firepitConfigFromEnv(env),
    morpho,
    euler: eulerConfigFromEnv(env),
    breaker: {
      maxRollingRevertGasUsdMicro: parseDecimalToScaled("HIDDEN_EDGES_MAX_REVERT_GAS_USD", env.HIDDEN_EDGES_MAX_REVERT_GAS_USD || "25", 6),
      windowS: reqInt("HIDDEN_EDGES_REVERT_WINDOW_S", Number(env.HIDDEN_EDGES_REVERT_WINDOW_S || 3600), { min: 1 }),
      maxConsecutiveReverts: reqInt("HIDDEN_EDGES_MAX_CONSECUTIVE_REVERTS", Number(env.HIDDEN_EDGES_MAX_CONSECUTIVE_REVERTS || 3), { min: 1 }),
    },
  };
}

function alertKey(plan) {
  return `${plan.kind}:${plan.opportunityId}:${plan.level ?? "READY"}`;
}

/**
 * Wave 44-A: Runner-wired mandatory `revm` simulation pre-gate + 4-builder private fan-out
 * (`Flashbots`, `Titan`, `Beaver`, `rsync`) & Base 200ms Flashblocks priority router for
 * Morpho PreLiq / Euler EVC / Firepit dry-run bundles (Pure Lane A, zero public mempool leakage).
 */
export function evaluateHiddenEdgeWithRevmGate(params = {}) {
  const res = evaluateHiddenEdgeBundle(params);
  return {
    ...res,
    runnerWired: true,
    liveArmed: false,
    liveBroadcastCapable: BROADCAST_CAPABLE,
    broadcastsAttempted: 0,
  };
}

/**
 * W69 status truth: the revm multi-builder gate telemetry written into keeper_status.json, built ONLY from values this
 * cycle observed. Before W69 the cycle fed evaluateHiddenEdgeWithRevmGate a made-up simulation ($3000 ETH, 12 gwei /
 * 0.05 gwei, head block 22_000_500 + cycle, simReverted false, a $25 net when the plan had none) and wrote the verdict.
 * The scan plane runs no revm simulation, so no plan is accepted or rejected here: each entry says the simulation is
 * unavailable and carries the scan's real head block (`summary.block`), the PGA advisory gas price actually applied, and
 * the plan's own net estimate, each null when the cycle did not observe it. Status only: nothing here reaches a signer
 * (armed plans go to live.execute before this runs).
 */
export function hiddenEdgesRevmGateTelemetry({ scans = [], chainIdOf = () => null, feeWeiForChain = () => null, live = null, liveExecution = null } = {}) {
  const evaluations = [];
  for (const scan of scans) {
    const rawChainId = chainIdOf(scan?.scanner);
    const chainId = Number.isSafeInteger(rawChainId) && rawChainId > 0 ? rawChainId : null;
    const rawHead = scan?.summary?.block;
    const headBlock = (typeof rawHead === "bigint" && rawHead > 0n) || (Number.isSafeInteger(rawHead) && rawHead > 0) ? rawHead : null;
    const rawGas = chainId === null ? null : feeWeiForChain(chainId);
    const gasPriceWei = typeof rawGas === "bigint" && rawGas > 0n ? rawGas : null;
    for (const plan of Array.isArray(scan?.plans) ? scan.plans : []) {
      const net =
        typeof plan?.expectedNetUsdMicro === "bigint" ? plan.expectedNetUsdMicro
          : typeof plan?.netProfitUsdMicro === "bigint" ? plan.netProfitUsdMicro
            : null;
      evaluations.push({
        scanner: scan.scanner,
        opportunityId: plan?.opportunityId ?? null,
        chainId,
        simulation: "unavailable",
        accepted: null,
        reasons: ["REVM_SIMULATION_UNAVAILABLE"],
        headBlock,
        gasPriceWei,
        gasPriceSource: gasPriceWei === null ? "unavailable" : "pga_advisory",
        nativeUsdMicro: null,
        nativeUsdSource: "unavailable",
        expectedNetUsdMicro: net,
      });
    }
  }
  return {
    schema: NEXTGEN_REVM_GATE_SCHEMA,
    runnerWired: false,
    simulation: "unavailable",
    liveArmed: Boolean(live),
    liveBroadcastCapable: live ? true : BROADCAST_CAPABLE,
    broadcastsAttempted: Number.isSafeInteger(liveExecution?.broadcast) ? liveExecution.broadcast : 0,
    publicMempoolAllowed: false,
    zeroMempoolLeakage: true,
    privateBuilders: [...FOUR_PRIVATE_BUILDERS],
    planCount: evaluations.length,
    evaluatedCount: 0,
    acceptedCount: 0,
    rejectedCount: 0,
    unavailableCount: evaluations.length,
    evaluations,
  };
}

export {
  FLEET_KERNELS_CONTRACT,
  FOUR_PRIVATE_BUILDERS,
  evaluateHiddenEdgePgaGate,
  fleetKernelsContract,
  loadNativePgaKernel,
  mcPgaNashTipWeiTwin,
  nativePgaKernelStatus,
  planMultiBuilderPrivateFanout,
  resetNativePgaKernel,
  solveHiddenEdgePgaTipWei,
  verifyRevmSimulationGate,
};

/**
 * W69 r3: the Morpho Blue liquidation scan is status-only and never on any scheduling path. runCycle starts it (at most
 * one in flight per morphoState: one caller-owned state and index file) and never awaits it or a timeout for it, so a
 * stalled read delays neither live.execute nor the next cycle (main's scheduler awaits runCycle). The status document
 * carries, without waiting: this cycle's own result if it has already settled (the scan runs in parallel with the other
 * scanners and live.execute); else PENDING (this cycle's scan is running) or BUSY (an earlier cycle's scan is still in
 * flight: no second scan starts; overdue once it has run BLUE_LIQ_SCAN_OVERDUE_MS). Only a one-shot run (--once, no next
 * cycle to delay) waits for its own scan, bounded by BLUE_LIQ_SCAN_TIMEOUT_MS (TIMEOUT).
 * r4: every finished scan (success or failure) is reported exactly once, in completion order. A result that settled after
 * its cycle's document was written waits in a FIFO (at most BLUE_LIQ_UNREPORTED_MAX per state) until the next document
 * drains it: the newest drained result is the primary entry (late: true, scanCycle, unless it is this cycle's own), the
 * older ones go in earlierResults (each late: true, scanCycle). A newer result never replaces an unreported older one;
 * past the cap the oldest are dropped and counted in droppedUnreported (reported once), never silently.
 * r5: "reported" means on disk. snapshot()/wait() only read the FIFO; runCycle calls ack(report) after the atomic
 * status write succeeds, and only then are those results (and the drop count) taken out. A failed write leaves them
 * queued (still capped, overflow still counted) for the next document that does reach disk.
 */
export const BLUE_LIQ_SCAN_TIMEOUT_MS = 30_000;
export const BLUE_LIQ_SCAN_OVERDUE_MS = 30_000;
export const BLUE_LIQ_UNREPORTED_MAX = 8;
const blueLiqSlots = new WeakMap();
const blueLiqStub = (status, error, detail = {}) => ({ scanner: "morpho_blue_liq", status, error, evaluated: 0, candidates: [], summary: detail });
export function startBlueLiqScan(start, { holder = null, cycle = null, nowMs = Date.now(), overdueMs = BLUE_LIQ_SCAN_OVERDUE_MS } = {}) {
  const key = holder && typeof holder === "object" ? holder : {};
  let slot = blueLiqSlots.get(key);
  if (!slot) blueLiqSlots.set(key, (slot = { inflight: null, unreported: [], dropped: 0, last: null }));
  const pending = new WeakMap(); // report -> { items, dropped } it carries, consumed by ack() once on disk
  const lastCompleted = () => (slot.last ? { scanCycle: slot.last.cycle, status: slot.last.result.status, error: slot.last.result.error ?? null, candidates: slot.last.result.candidates?.length ?? 0 } : null);
  // Reads (never drains) every settled, unreported result (completion order) into one report: the newest is the primary
  // entry (this run's own result unmarked, any other late), the rest earlierResults; `fallback` (a stub) when nothing
  // settled. The queue changes only in ack(), after the report is durably on disk.
  const report = (own, fallback) => {
    const items = slot.unreported.slice();
    const dropped = slot.dropped;
    const view = (u) => (u.run === own ? u.run.result : { ...u.run.result, late: true, scanCycle: u.run.cycle });
    const primary = items.length ? view(items[items.length - 1]) : fallback();
    const earlier = items.slice(0, -1).map(view);
    const r = { ...primary, ...(earlier.length ? { earlierResults: earlier } : {}), ...(dropped ? { droppedUnreported: dropped } : {}) };
    pending.set(r, { items, dropped });
    return r;
  };
  // Called once the document carrying `r` is on disk: removes exactly what it reported. An entry the cap evicted after
  // the read was counted in `dropped` though it did reach disk, so it is uncounted again here. Idempotent.
  const ack = (r) => {
    const p = r && typeof r === "object" ? pending.get(r) : undefined;
    if (!p) return false;
    pending.delete(r);
    slot.dropped = Math.max(0, slot.dropped - p.dropped);
    for (const u of p.items) {
      const i = slot.unreported.indexOf(u);
      if (i >= 0) slot.unreported.splice(i, 1);
      else if (u.evicted) slot.dropped = Math.max(0, slot.dropped - 1);
      u.run.reported = true;
    }
    return true;
  };
  // #842 r5: reporting (on disk) and execution are separate. A result re-reported after a failed status write must never
  // reach the signer twice: the primary result's run is claimed for execution once, whether or not its document landed.
  const claimExecution = (r) => {
    const run = (r && typeof r === "object" ? pending.get(r) : undefined)?.items.at(-1)?.run;
    if (!run || run.executionClaimed) return false;
    run.executionClaimed = true;
    return true;
  };
  if (slot.inflight) {
    const ageMs = Math.max(0, nowMs - slot.inflight.startedMs);
    const busy = () => report(null, () => blueLiqStub("BUSY", "PREVIOUS_SCAN_IN_FLIGHT", { startedCycle: slot.inflight?.cycle ?? null, ageMs, overdue: ageMs >= overdueMs, lastCompleted: lastCompleted() }));
    return { started: false, snapshot: busy, wait: async () => busy(), ack, claimExecution };
  }
  const run = { cycle, startedMs: nowMs, settled: false, result: null, reported: false };
  slot.inflight = run;
  const promise = Promise.resolve().then(start).catch((e) => blueLiqStub("ERROR", e?.code ?? "SCAN_FAILED", { detail: errText(e, 200) })).then((result) => {
    Object.assign(run, { settled: true, result });
    slot.last = { cycle, result };
    if (slot.inflight === run) slot.inflight = null;
    slot.unreported.push({ run });
    while (slot.unreported.length > BLUE_LIQ_UNREPORTED_MAX) {
      slot.unreported.shift().evicted = true;
      slot.dropped += 1;
    }
    return result;
  });
  // one report per cycle: once this run's own result is on disk (acked), a repeated snapshot returns that same report
  let reported = null;
  const snapshot = (fallback = () => blueLiqStub("PENDING", "SCAN_IN_FLIGHT", { startedCycle: cycle, lastCompleted: lastCompleted() })) => {
    if (reported) return reported;
    return report(run, fallback);
  };
  const ackRun = (r) => {
    const items = pending.get(r)?.items ?? [];
    const ok = ack(r);
    if (ok && items.some((u) => u.run === run)) reported = r;
    return ok;
  };
  const wait = async (timeoutMs) => {
    let timer = null;
    const timeout = new Promise((resolve) => {
      timer = setTimeout(resolve, timeoutMs);
      timer.unref?.();
    });
    await Promise.race([promise, timeout]).finally(() => clearTimeout(timer));
    return snapshot(() => blueLiqStub("TIMEOUT", "SCAN_TIMEOUT", { detail: `no result within ${timeoutMs} ms; still running`, startedCycle: cycle }));
  };
  return { started: true, snapshot, wait, promise, ack: ackRun, claimExecution };
}

/** r2: one cycle's live outcome from the main call and the Blue-liq-only call (null when either is absent). */
export function mergeLiveExecutions(a, b) {
  if (!a || !b) return a ?? b ?? null;
  const n = (x) => (Number.isSafeInteger(x) ? x : 0);
  return {
    ...a, planned: n(a.planned) + n(b.planned), broadcast: n(a.broadcast) + n(b.broadcast), results: [...(a.results ?? []), ...(b.results ?? [])],
    planSkips: [...(a.planSkips ?? []), ...(b.planSkips ?? [])], ...(b.error ? { blueLiqError: b.error } : {}),
  };
}

/** One cycle. Returns the status document that was (atomically) written. */
export async function runCycle(ctx) {
  const {
    cfg,
    now,
    cycle,
    sample,
    breaker,
    rpcFor,
    lastAlerts,
    say,
    accelerator = null,
    contextCache = null,
    wsHead = null,
    pgaAdvisoryPath = null,
    fsImpl = fs,
    live = null,
    soakMetrics = HIDDEN_EDGES_SOAK_METRICS,
    morphoState = null,
    blueLiqWaitMs = 0, // r3: 0 in the continuous loop (never waits); main passes BLUE_LIQ_SCAN_TIMEOUT_MS for --once
  } = ctx;
  const nowMs = now();
  const soakStartNs = process.hrtime.bigint();
  const cycleMonoStartNs = accelerator ? process.hrtime.bigint() : null;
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
    triggerSource: wsHead ? "ws_newHeads" : "http_poll",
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

  const effectiveAdvisoryPath = pgaAdvisoryPath ?? cfg.pgaAdvisoryPath ?? null;
  const advisoryByChainId = new Map();
  if (effectiveAdvisoryPath && !sample) {
    const chainIds = new Set([cfg.firepit?.chainId, cfg.morpho?.chainId, cfg.euler?.chainId].filter((c) => Number.isSafeInteger(c) && c > 0));
    for (const cid of chainIds) {
      advisoryByChainId.set(cid, readPgaFeeAdvisory({ filePath: effectiveAdvisoryPath, chainId: cid, nowMs, fsImpl }));
    }
  }

  const feeWeiForChain = (chainId) => {
    const adv = advisoryByChainId.get(chainId);
    if (adv && adv.ok && !adv.gasWar && adv.maxFeePerGasWei !== null && adv.maxFeePerGasWei > 0n) {
      return adv.maxFeePerGasWei;
    }
    return null;
  };

  const run = (name, fn, scfg) => {
    let rpc = sample ? null : rpcFor(name, scfg);
    if (rpc && contextCache) {
      rpc = contextCache.wrapRpc(rpc, {
        chainId: scfg.chainId,
        nowMs,
        pgaFeeWei: feeWeiForChain(scfg.chainId),
      });
    }
    // W69: a scan of an armed chain reads through the >= 2-provider quorum (its plans may reach the signer)
    const quorum = Boolean(live) && Array.isArray(live.chains) && live.chains.includes(scfg?.chainId);
    // the scan block is proven on the signer plane while the scan's own batches run (live.proveEarly): 0 added RTT
    const onPin = quorum && typeof live.proveEarly === "function" ? (b) => live.proveEarly({ chainId: scfg.chainId, ...b }) : null;
    return fn({ cfg: scfg, rpc, nowMs, sample, staticCache: contextCache?.staticMeta ?? null, cycle, morphoState, quorum, onPin });
  };
  // W69: Morpho Blue standard-liquidation discovery on Base / Ethereum (MORPHO_CHAIN_ID 8453 or 1 + the index path).
  // Never alerts or gate telemetry; only an armed session (live) forwards its SIMULATED_READY plans to the signer.
  // r3: started now, in parallel, and never awaited by the cycle (startBlueLiqScan): a hung RPC here delays neither the
  // Morpho pre-liq / Euler live.execute nor the next cycle. After that call the cycle takes whatever has settled (its
  // own result, or an unreported late one; never a wait) and its plans (if any) go to the signer in a second,
  // Blue-liq-only live.execute call, where a late result's pin still passes the signer-head drift and canonical gates.
  const blueLiqRun = !sample && morphoBlueLiqEnabled(cfg.morpho)
    ? startBlueLiqScan(() => run("morpho_blue_liq", scanMorphoBlueLiq, cfg.morpho), { holder: morphoState, cycle, nowMs })
    : null;
  const [firepit, morpho, euler] = await Promise.all([
    run("firepit", scanFirepit, cfg.firepit),
    run("morpho", scanMorpho, cfg.morpho),
    run("euler", scanEuler, cfg.euler),
  ]);

  // Armed: plans go to the signer the moment the scans return. Alert files, the dry-run gate telemetry and the status
  // document below are bookkeeping and never sit between a READY plan and its simulation.
  let liveExecution = null;
  if (live) {
    try {
      liveExecution = await live.execute({ morpho, euler, blueLiq: null, nowMs });
    } catch (e) {
      liveExecution = { error: errText(e), planned: 0, broadcast: 0, results: [] };
      appendEvent(eventsFile, { ts: nowMs, type: "LIVE_EXECUTION_ERROR", cycle, error: errText(e) });
    }
  }
  // the continuous loop never waits here (blueLiqWaitMs 0); only --once waits, bounded (TIMEOUT: no plan)
  const blueLiq = !blueLiqRun ? null : blueLiqWaitMs > 0 ? await blueLiqRun.wait(blueLiqWaitMs) : blueLiqRun.snapshot();
  if (live && (blueLiq?.candidates ?? []).some((c) => c?.execution?.livePlan) && blueLiqRun.claimExecution(blueLiq)) {
    let blueExec;
    try {
      blueExec = await live.execute({ morpho: null, euler: null, blueLiq, nowMs, blueLiqOnly: true });
    } catch (e) {
      blueExec = { error: errText(e), planned: 0, broadcast: 0, results: [] };
      appendEvent(eventsFile, { ts: nowMs, type: "LIVE_EXECUTION_ERROR", cycle, scanner: "morpho_blue_liq", error: errText(e) });
    }
    liveExecution = mergeLiveExecutions(liveExecution, blueExec);
  }

  let alerts = 0;
  for (const scan of [firepit, morpho, euler]) {
    for (const plan of scan.plans) {
      const key = alertKey(plan);
      const last = lastAlerts.get(key);
      if (last !== undefined && cycle - last < REALERT_EVERY_CYCLES) continue;
      lastAlerts.set(key, cycle);
      alerts++;
      appendEvent(eventsFile, { ts: nowMs, type: "ALERT", cycle, scanner: scan.scanner, plan });
      const who = plan.borrower ?? plan.violator ?? plan.tokenJarId;
      say(`ALERT ${plan.kind} ${scan.scanner} ${String(who).startsWith("0x") ? maskAddress(who) : who} ${live ? "armed session open (live outcome in liveExecution)" : "dry-run only, nothing broadcast"}`);
    }
  }
  const scanners = {};
  for (const scan of [firepit, morpho, euler]) {
    scanners[scan.scanner] = { status: scan.status, error: scan.error ?? null, evaluated: scan.results.length, plans: scan.plans.length, summary: scan.summary };
    if (scan.status === "ERROR") appendEvent(eventsFile, { ts: nowMs, type: "SCANNER_ERROR", cycle, scanner: scan.scanner, error: scan.error, detail: scan.summary?.detail });
  }
  if (blueLiq) {
    // candidates = liquidatable now; unliquidatable = unhealthy but dead (oracle reverts, nothing to seize, bad debt, dust
    // below gas), never planned; refused = flagged rows the scan could not decide (the scan is DEGRADED)
    scanners[blueLiq.scanner] = { status: blueLiq.status, error: blueLiq.error, evaluated: blueLiq.evaluated, plans: 0, candidates: blueLiq.candidates, unliquidatable: blueLiq.unliquidatable ?? [], refused: blueLiq.refused ?? [], summary: blueLiq.summary,
      ...(blueLiq.late ? { late: true, scanCycle: blueLiq.scanCycle } : {}),
      ...(blueLiq.earlierResults ? { earlierResults: blueLiq.earlierResults.map((r) => ({ late: true, scanCycle: r.scanCycle, status: r.status, error: r.error ?? null, evaluated: r.evaluated, candidates: r.candidates, unliquidatable: r.unliquidatable ?? [], refused: r.refused ?? [], summary: r.summary })) } : {}),
      ...(blueLiq.droppedUnreported ? { droppedUnreported: blueLiq.droppedUnreported } : {}) };
  }
  const scanChainIds = { firepit: cfg.firepit?.chainId, morpho: cfg.morpho?.chainId, euler: cfg.euler?.chainId };
  const nextgenRevmMultiBuilder = hiddenEdgesRevmGateTelemetry({
    scans: [firepit, morpho, euler],
    chainIdOf: (name) => scanChainIds[name] ?? null,
    feeWeiForChain,
    live,
    liveExecution,
  });
  let acceleratorTelemetry = null;
  if (accelerator && typeof accelerator.recordCycleLatency === "function" && cycleMonoStartNs !== null) {
    const cycleMonoEndNs = process.hrtime.bigint();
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
  const pgaAdvisorySummary =
    advisoryByChainId.size > 0
      ? Object.fromEntries(
          [...advisoryByChainId.entries()].map(([cid, adv]) => [
            String(cid),
            {
              ok: adv.ok,
              applied: Boolean(adv.ok && !adv.gasWar && adv.maxFeePerGasWei !== null && adv.maxFeePerGasWei > 0n),
              reason: adv.reason ?? null,
              gasWar: adv.gasWar ?? false,
              decision: adv.decision ?? null,
              maxFeePerGasWei: adv.maxFeePerGasWei ?? null,
              maxPriorityFeePerGasWei: adv.maxPriorityFeePerGasWei ?? null,
            },
          ]),
        )
      : null;
  const scans = [firepit, morpho, euler];
  soakMetrics.recordCycle({
    latencyMs: elapsedMs(soakStartNs),
    opportunities: scans.reduce((n, sc) => n + (Array.isArray(sc.plans) ? sc.plans.length : 0), 0),
    profit: scans.flatMap((sc) => (Array.isArray(sc.plans) ? sc.plans : []).map((pl) => ({
      usdMicro: typeof pl.expectedNetUsdMicro === "bigint" ? pl.expectedNetUsdMicro : typeof pl.netProfitUsdMicro === "bigint" ? pl.netProfitUsdMicro : undefined,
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
    nextgenRevmMultiBuilder,
    nativePgaKernel: nativePgaKernelStatus(),
    alerts,
    ...(pgaAdvisorySummary ? { pgaAdvisory: pgaAdvisorySummary } : {}),
    ...(contextCache ? { contextCache: contextCache.stats() } : {}),
    ...(acceleratorTelemetry ? { accelerator: acceleratorTelemetry } : {}),
    ...(live ? { liveExecution, ...live.statusFields() } : {}),
    soakMetrics: soakMetrics.snapshot(),
  };
  atomicWriteFileSync(statusFile, safeJson(doc));
  if (blueLiq) blueLiqRun.ack(blueLiq); // r5: only now (on disk) do the reported Blue results leave the FIFO
  say(`cycle ${cycle} ${Object.entries(scanners).map(([k, v]) => `${k}=${v.status}`).join(" ")} alerts=${alerts}${live ? ` live_broadcast=${liveExecution?.broadcast ?? 0}` : ""}`);
  return doc;
}

// ---------------------------------------------------------------------------------------------------------------
// Wave 27 PR 12: Hidden Edges Accelerator (BoundedDecodeCache + ExactHopQuoteCache + RouteDependencyIndex
//                + stripSensitiveWorkerEnv + Monotonic Latency Separation)
//
// Accepts optional `engine` (from `deploy/multichain_route_cache_engine.mjs`) or individual injected cache/index
// instances; falls back to exact-parity standalone built-ins (node:crypto + process.hrtime.bigint()) so the
// evm_hidden_edges_bot package remains 100% self-contained with zero parent-directory import coupling.
// ---------------------------------------------------------------------------------------------------------------

const HIDDEN_SCANNERS = Object.freeze(new Set(["firepit", "morpho", "euler"]));
const MC_DECODE_MAX_ENTRIES = 4_096;
const MC_DECODE_MAX_BYTES = 96 * 1024 * 1024;
const MC_DECODE_MIN_WEIGHT = 4_096;
const MC_DECODE_WEIGHT_MULT = 12;
const MC_QUOTE_MAX_ENTRIES = 50_000;

const MC_HEX64_RE = /^(?:0x)?[0-9a-f]{64}$/i;
const MC_BASE58_RE = /^[1-9A-HJ-NP-Za-km-z]{32,44}$/;
const MC_B64URL_RE = /^[A-Za-z0-9_-]{43}$/;
const MC_INT_STR_RE = /^-?\d{1,78}$/;
const MC_SENSITIVE_ENV_RE = /(PRIVATE|SECRET|AUTH|API_KEY|RPC_URL|WALLET|JITO_AUTH|NODE_OPTIONS)/i;
const MC_EXTRA_SENSITIVE_ENV_RE = /(TOKEN|PASSWORD|PASSPHRASE|MNEMONIC|SEED_PHRASE|KEYPAIR|CREDENTIAL)/i;

function mcAssertPositiveInt(v, label) {
  if (!Number.isSafeInteger(v) || v < 1) throw new RangeError(`${label} must be a positive safe integer`);
  return v;
}
function mcAssertNonEmptyStr(v, label, max = 256) {
  if (typeof v !== "string" || v.length === 0 || v.length > max) {
    throw new TypeError(`${label} must be a non-empty string (<= ${max} chars)`);
  }
  return v;
}
function mcIsThenable(v) {
  return v !== null && (typeof v === "object" || typeof v === "function") && typeof v.then === "function";
}
function mcToStrictBigInt(v, label, { min = null } = {}) {
  let out;
  if (typeof v === "bigint") out = v;
  else if (typeof v === "number" && Number.isSafeInteger(v)) out = BigInt(v);
  else if (typeof v === "string" && MC_INT_STR_RE.test(v.trim())) out = BigInt(v.trim());
  else throw new TypeError(`${label} must be a BigInt, safe integer, or base-10 integer string`);
  if (min !== null && out < min) throw new RangeError(`${label} (${out}) must be >= ${min}`);
  return out;
}
function mcRate(hits, misses) {
  const total = hits + misses;
  return total === 0 ? 0 : hits / total;
}
function mcExtractDepId(dep) {
  if (typeof dep === "string") return dep;
  if (!dep || typeof dep !== "object") return null;
  for (const c of [dep.address, dep.objectId, dep.poolId, dep.id]) {
    if (typeof c === "string" && c.length > 0) return c;
  }
  return null;
}
function mcNormalizeDigest(dep, id) {
  if (dep.dataSha256 !== undefined) {
    if (typeof dep.dataSha256 !== "string" || !MC_HEX64_RE.test(dep.dataSha256)) {
      throw new TypeError(`dependency ${id.slice(0, 16)} dataSha256 must be a 64-hex string`);
    }
    return dep.dataSha256.replace(/^0x/i, "").toLowerCase();
  }
  const raw = dep.digest ?? dep.objectDigest ?? dep.contentHash ?? dep.stateHash;
  if (typeof raw !== "string" || raw.length === 0) {
    throw new TypeError(`dependency ${id.slice(0, 16)} requires dataSha256, digest, objectDigest, contentHash, or stateHash`);
  }
  if (MC_HEX64_RE.test(raw)) return raw.replace(/^0x/i, "").toLowerCase();
  if (MC_BASE58_RE.test(raw) || MC_B64URL_RE.test(raw)) return raw;
  throw new TypeError(`dependency ${id.slice(0, 16)} has invalid content digest format`);
}
function mcCanonicalDepVersion(dependencies) {
  if (!Array.isArray(dependencies)) throw new TypeError("dependencies must be an array");
  const byId = new Map();
  for (const dep of dependencies) {
    if (!dep || typeof dep !== "object") throw new TypeError("dependency must be an object");
    const id = mcAssertNonEmptyStr(mcExtractDepId(dep), "dependency id", 160);
    const missing = dep.missing === true || (dep.missingAt !== undefined && dep.missingAt !== null);
    const contentHash = missing ? null : mcNormalizeDigest(dep, id);
    const rawOwner = dep.owner ?? dep.programId ?? dep.protocol ?? null;
    const owner = typeof rawOwner === "string" && rawOwner.length > 0 ? rawOwner : null;
    const row = [id, owner, contentHash, missing];
    const prior = byId.get(id);
    if (prior) {
      if (JSON.stringify(prior) !== JSON.stringify(row)) {
        throw new RangeError(`conflicting duplicate dependency ${id.slice(0, 16)}`);
      }
      continue;
    }
    byId.set(id, row);
  }
  return [...byId.values()].sort((a, b) => (a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : 0));
}
function mcCanonicalDepContentDigest(dependencies) {
  return crypto
    .createHash("sha256")
    .update(JSON.stringify(["apex.mc_dep_content.v1", mcCanonicalDepVersion(dependencies)]))
    .digest("hex");
}
function mcDepIdList(input) {
  if (input == null) return [];
  if (typeof input === "string") return input.length > 0 ? [input] : [];
  if (typeof input === "object" && typeof input[Symbol.iterator] === "function") {
    const out = [];
    for (const item of input) {
      const id = mcExtractDepId(item);
      if (id !== null && id.length > 0) out.push(id);
    }
    return out;
  }
  const id = mcExtractDepId(input);
  return id ? [id] : [];
}
function mcHasRelevantDepUpdate(dependencies, updates) {
  if (updates == null || dependencies == null) return false;
  const changed = new Set(mcDepIdList(updates));
  if (changed.size === 0) return false;
  for (const id of mcDepIdList(dependencies)) {
    if (changed.has(id)) return true;
  }
  return false;
}
function mcStripSensitiveWorkerEnv(env = process.env, { extraPatterns = [] } = {}) {
  if (env == null || typeof env !== "object") throw new TypeError("env must be an object");
  const safeExtras = (Array.isArray(extraPatterns) ? extraPatterns : []).map((p) => {
    if (!(p instanceof RegExp)) throw new TypeError("extraPatterns must contain RegExp instances");
    return new RegExp(p.source, p.flags.replace(/[gy]/g, ""));
  });
  const out = {};
  for (const [key, value] of Object.entries(env)) {
    if (typeof value !== "string") continue;
    if (MC_SENSITIVE_ENV_RE.test(key) || MC_EXTRA_SENSITIVE_ENV_RE.test(key)) continue;
    if (safeExtras.some((re) => re.test(key))) continue;
    out[key] = value;
  }
  return out;
}
function mcComputeMonotonicLatencyBreakdown(obs) {
  if (!obs || typeof obs !== "object") return { ok: false, reason: "OBSERVATION_MISSING" };
  const fields = ["latestLocalEventNs", "calcStartNs", "calcEndNs", "decisionNs", "snapshotInsertedNs"];
  for (const f of fields) {
    if (typeof obs[f] !== "bigint" || obs[f] < 0n) return { ok: false, reason: `INVALID_${f}` };
  }
  if (
    obs.latestLocalEventNs > obs.calcStartNs ||
    obs.calcStartNs > obs.calcEndNs ||
    obs.calcEndNs > obs.decisionNs ||
    obs.snapshotInsertedNs > obs.decisionNs
  ) {
    return { ok: false, reason: "NON_MONOTONIC_ORDER" };
  }
  const queueWaitNs = obs.calcStartNs - obs.latestLocalEventNs;
  const calcNs = obs.calcEndNs - obs.calcStartNs;
  const decisionLatencyNs = obs.decisionNs - obs.latestLocalEventNs;
  const latestSnapshotAgeNs = obs.decisionNs - obs.snapshotInsertedNs;
  const hasWall =
    typeof obs.providerCreatedAtWallMs === "number" &&
    Number.isFinite(obs.providerCreatedAtWallMs) &&
    typeof obs.localReceiptWallMs === "number" &&
    Number.isFinite(obs.localReceiptWallMs);
  return {
    ok: true,
    clock: "MONOTONIC_HRTIME_BIGINT",
    queueWaitNs,
    calcNs,
    decisionLatencyNs,
    latestSnapshotAgeNs,
    queueWaitUs: queueWaitNs / 1_000n,
    calcUs: calcNs / 1_000n,
    decisionLatencyUs: decisionLatencyNs / 1_000n,
    latestSnapshotAgeUs: latestSnapshotAgeNs / 1_000n,
    uncalibratedProviderDelivery: hasWall
      ? { calibrated: false, usedForGate: false, providerDeliveryEstimateMs: obs.localReceiptWallMs - obs.providerCreatedAtWallMs }
      : null,
  };
}

class StandaloneBoundedDecodeCache {
  #entries = new Map();
  #estimatedBytes = 0;
  #hits = 0;
  #misses = 0;
  #evictions = 0;
  #oversizedSkips = 0;
  #maxEntries;
  #maxEstimatedBytes;
  constructor({ maxEntries = MC_DECODE_MAX_ENTRIES, maxEstimatedBytes = MC_DECODE_MAX_BYTES } = {}) {
    this.#maxEntries = mcAssertPositiveInt(maxEntries, "maxEntries");
    this.#maxEstimatedBytes = mcAssertPositiveInt(maxEstimatedBytes, "maxEstimatedBytes");
  }
  decode(data, key, decoder) {
    if (!(data instanceof Uint8Array)) throw new TypeError("decode cache key must be a Buffer / Uint8Array");
    mcAssertNonEmptyStr(key, "decoder key", 128);
    if (typeof decoder !== "function") throw new TypeError("decoder must be a function");
    let entry = this.#entries.get(data);
    if (entry && entry.values.has(key)) {
      this.#hits += 1;
      this.#entries.delete(data);
      this.#entries.set(data, entry);
      return entry.values.get(key);
    }
    this.#misses += 1;
    const value = decoder();
    if (mcIsThenable(value)) throw new TypeError("BoundedDecodeCache.decode requires a synchronous decoder()");
    entry = this.#entries.get(data);
    if (entry) {
      this.#entries.delete(data);
      this.#entries.set(data, entry);
      entry.values.set(key, value);
      return value;
    }
    const weight = Math.max(MC_DECODE_MIN_WEIGHT, data.byteLength * MC_DECODE_WEIGHT_MULT);
    if (weight > this.#maxEstimatedBytes) {
      this.#oversizedSkips += 1;
      return value;
    }
    this.#entries.set(data, { values: new Map([[key, value]]), weight });
    this.#estimatedBytes += weight;
    while (this.#entries.size > this.#maxEntries || this.#estimatedBytes > this.#maxEstimatedBytes) {
      const oldest = this.#entries.entries().next().value;
      if (!oldest) break;
      this.#entries.delete(oldest[0]);
      this.#estimatedBytes -= oldest[1].weight;
      this.#evictions += 1;
    }
    return value;
  }
  has(data, key) {
    return this.#entries.get(data)?.values.has(key) === true;
  }
  delete(data) {
    const entry = this.#entries.get(data);
    if (!entry) return false;
    this.#entries.delete(data);
    this.#estimatedBytes -= entry.weight;
    return true;
  }
  clear() {
    this.#entries.clear();
    this.#estimatedBytes = 0;
  }
  stats() {
    return {
      entries: this.#entries.size,
      estimatedBytes: this.#estimatedBytes,
      hits: this.#hits,
      misses: this.#misses,
      evictions: this.#evictions,
      oversizedSkips: this.#oversizedSkips,
      hitRate: mcRate(this.#hits, this.#misses),
      maxEntries: this.#maxEntries,
      maxEstimatedBytes: this.#maxEstimatedBytes,
    };
  }
}

class StandaloneExactHopQuoteCache {
  #lru = new Map();
  #latestKeyByLane = new Map();
  #maxEntries;
  #hits = 0;
  #misses = 0;
  #evictions = 0;
  #supersededPurged = 0;
  constructor({ maxEntries = MC_QUOTE_MAX_ENTRIES } = {}) {
    this.#maxEntries = mcAssertPositiveInt(maxEntries, "maxEntries");
  }
  get size() {
    return this.#lru.size;
  }
  #derive({ hopId, direction, amountIn, dependencies, freshnessState }) {
    mcAssertNonEmptyStr(hopId, "hopId", 256);
    mcAssertNonEmptyStr(direction, "direction", 64);
    mcAssertNonEmptyStr(freshnessState, "freshnessState", 64);
    const amountText = mcToStrictBigInt(amountIn, "amountIn", { min: 1n }).toString();
    const deps = mcCanonicalDepVersion(dependencies);
    const key = crypto
      .createHash("sha256")
      .update(JSON.stringify(["apex.mc_exact_hop_quote.v1", hopId, direction, amountText, deps, freshnessState]))
      .digest("base64url");
    return { key, lane: JSON.stringify([hopId, direction, amountText]) };
  }
  keyFor(descriptor) {
    return this.#derive(descriptor).key;
  }
  get(descriptor) {
    const { key } = this.#derive(descriptor);
    const entry = this.#lru.get(key);
    if (!entry) {
      this.#misses += 1;
      return { hit: false, value: undefined, key };
    }
    this.#hits += 1;
    this.#lru.delete(key);
    this.#lru.set(key, entry);
    return { hit: true, value: entry.value, key };
  }
  set(descriptor, value) {
    if (value === undefined) throw new TypeError("ExactHopQuoteCache cannot store `undefined` (use null for no quote)");
    const { key, lane } = this.#derive(descriptor);
    const prevKey = this.#latestKeyByLane.get(lane);
    if (prevKey !== undefined && prevKey !== key && this.#lru.delete(prevKey)) {
      this.#supersededPurged += 1;
    }
    this.#latestKeyByLane.set(lane, key);
    this.#lru.delete(key);
    this.#lru.set(key, { value, lane });
    while (this.#lru.size > this.#maxEntries) {
      const oldest = this.#lru.entries().next().value;
      if (!oldest) break;
      this.#lru.delete(oldest[0]);
      if (this.#latestKeyByLane.get(oldest[1].lane) === oldest[0]) this.#latestKeyByLane.delete(oldest[1].lane);
      this.#evictions += 1;
    }
    return key;
  }
  getOrCompute(descriptor, compute) {
    if (typeof compute !== "function") throw new TypeError("compute must be a function");
    const cached = this.get(descriptor);
    if (cached.hit) return cached;
    const value = compute();
    if (mcIsThenable(value)) throw new TypeError("ExactHopQuoteCache.getOrCompute requires a synchronous compute()");
    this.set(descriptor, value);
    return { hit: false, value, key: cached.key };
  }
  clear() {
    this.#lru.clear();
    this.#latestKeyByLane.clear();
  }
  stats() {
    return {
      entries: this.#lru.size,
      maxEntries: this.#maxEntries,
      hits: this.#hits,
      misses: this.#misses,
      evictions: this.#evictions,
      supersededPurged: this.#supersededPurged,
      hitRate: mcRate(this.#hits, this.#misses),
    };
  }
}

class StandaloneRouteDependencyIndex {
  #depsByRoute = new Map();
  #routesByDep = new Map();
  get size() {
    return this.#depsByRoute.size;
  }
  get dependencyCount() {
    return this.#routesByDep.size;
  }
  register(routeId, dependencies) {
    mcAssertNonEmptyStr(routeId, "routeId", 256);
    this.unregister(routeId);
    const depIds = new Set();
    const rawList =
      typeof dependencies === "string"
        ? [dependencies]
        : dependencies != null && typeof dependencies[Symbol.iterator] === "function"
          ? dependencies
          : [];
    for (const dep of rawList) {
      const id = mcExtractDepId(dep);
      if (id === null || id.length === 0) throw new TypeError("route dependency must be a non-empty id string or object");
      depIds.add(id);
    }
    this.#depsByRoute.set(routeId, depIds);
    for (const id of depIds) {
      let routes = this.#routesByDep.get(id);
      if (!routes) {
        routes = new Set();
        this.#routesByDep.set(id, routes);
      }
      routes.add(routeId);
    }
  }
  unregister(routeId) {
    const depIds = this.#depsByRoute.get(routeId);
    if (!depIds) return false;
    for (const id of depIds) {
      const routes = this.#routesByDep.get(id);
      if (!routes) continue;
      routes.delete(routeId);
      if (routes.size === 0) this.#routesByDep.delete(id);
    }
    this.#depsByRoute.delete(routeId);
    return true;
  }
  dependenciesOf(routeId) {
    const depIds = this.#depsByRoute.get(routeId);
    return depIds ? new Set(depIds) : new Set();
  }
  routesAffectedBy(updatedDependencies) {
    const affected = new Set();
    if (updatedDependencies == null) return affected;
    for (const id of mcDepIdList(updatedDependencies)) {
      const routes = this.#routesByDep.get(id);
      if (!routes) continue;
      for (const routeId of routes) affected.add(routeId);
    }
    return affected;
  }
  clear() {
    this.#depsByRoute.clear();
    this.#routesByDep.clear();
  }
}

/**
 * Creates a strictly disarmed (`HIDDEN_EDGES_LIVE_ARMED=0`) accelerator for Firepit TokenJar baskets,
 * Morpho Blue PreLiquidation + AdaptiveCurveIRM, and Euler V2 EVC 256-subaccount block-versioned evaluation.
 *
 * Wires `BoundedDecodeCache`, `ExactHopQuoteCache`, `RouteDependencyIndex`, `stripSensitiveWorkerEnv`,
 * and monotonic `process.hrtime.bigint()` latency separation (directly from `engine` when supplied from
 * `deploy/multichain_route_cache_engine.mjs`, or via exact-parity standalone built-ins).
 */
export function createHiddenEdgesAccelerator({
  env = process.env,
  engine = null,
  decodeCache = null,
  quoteCache = null,
  depIndex = null,
  stripEnv = null,
  computeLatency = null,
  canonicalContentDigest = null,
  hasRelevantUpdate = null,
  clockNs = null,
  maxDecodeEntries = MC_DECODE_MAX_ENTRIES,
  maxDecodeBytes = MC_DECODE_MAX_BYTES,
  maxQuoteEntries = MC_QUOTE_MAX_ENTRIES,
  maxLatencySamples = 2_048,
} = {}) {
  assertDryRunOnly(env);
  mcAssertPositiveInt(maxLatencySamples, "maxLatencySamples");

  const DecodeCacheCtor = engine?.BoundedDecodeCache ?? StandaloneBoundedDecodeCache;
  const QuoteCacheCtor = engine?.ExactHopQuoteCache ?? StandaloneExactHopQuoteCache;
  const DepIndexCtor = engine?.RouteDependencyIndex ?? StandaloneRouteDependencyIndex;
  const activeDecodeCache = decodeCache ?? new DecodeCacheCtor({ maxEntries: maxDecodeEntries, maxEstimatedBytes: maxDecodeBytes });
  const activeQuoteCache = quoteCache ?? new QuoteCacheCtor({ maxEntries: maxQuoteEntries });
  const activeDepIndex = depIndex ?? new DepIndexCtor();
  const activeStripEnv = stripEnv ?? engine?.stripSensitiveWorkerEnv ?? mcStripSensitiveWorkerEnv;
  const activeComputeLatency = computeLatency ?? engine?.computeMonotonicLatencyBreakdown ?? mcComputeMonotonicLatencyBreakdown;
  const activeContentDigest = canonicalContentDigest ?? engine?.canonicalDependencyContentDigest ?? mcCanonicalDepContentDigest;
  const activeHasRelevantUpdate = hasRelevantUpdate ?? engine?.hasRelevantDependencyUpdate ?? mcHasRelevantDepUpdate;
  const activeClockNs = clockNs ?? engine?.readMonotonicNs ?? (() => process.hrtime.bigint());

  if (typeof activeClockNs !== "function") {
    throw new SafetyError("INVALID_CLOCK", "clockNs must be a function returning BigInt nanoseconds");
  }

  const depSnapshots = new Map(); // depId -> { depId, contentHash, dep, blockNumber, lastRefreshedBlock, insertedMonoNs, rawBytes }
  const oppMeta = new Map(); // opportunityId -> { opportunityId, scanner, deps: Set<string> }
  const latencyLog = [];
  let currentBlockNumber = null;
  let latestLocalEventNs = null;

  function readClockStrict() {
    const t = activeClockNs();
    if (typeof t !== "bigint" || t < 0n) {
      throw new SafetyError("INVALID_CLOCK", "clockNs() must return a non-negative BigInt");
    }
    return t;
  }

  function assertScanner(scanner) {
    const s = String(scanner || "").toLowerCase();
    if (!HIDDEN_SCANNERS.has(s)) {
      throw new SafetyError("INVALID_SCANNER", `unsupported scanner "${redactUrl(s).slice(0, 32)}" (expected firepit, morpho, or euler)`);
    }
    return s;
  }

  function recordLatency(breakdown) {
    latencyLog.push(breakdown);
    if (latencyLog.length > maxLatencySamples) {
      latencyLog.splice(0, latencyLog.length - maxLatencySamples);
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
        throw new SafetyError("SNAPSHOT_MISSING", `no block snapshot registered for dependency ${redactUrl(String(id)).slice(0, 64)}`);
      }
      resolved.push(snap.dep);
    }
    return resolved;
  }

  function latestSnapshotStampFor(deps, fallbackNs) {
    let newest = null;
    for (const d of deps) {
      const id = mcExtractDepId(d);
      const snap = id ? depSnapshots.get(id) : null;
      if (snap && (newest === null || snap.insertedMonoNs > newest)) {
        newest = snap.insertedMonoNs;
      }
    }
    return newest ?? fallbackNs;
  }

  function registerOpportunity(opportunityId, dependencies, { scanner = "firepit" } = {}) {
    const s = assertScanner(scanner);
    activeDepIndex.register(opportunityId, dependencies);
    const deps = activeDepIndex.dependenciesOf(opportunityId);
    oppMeta.set(opportunityId, { opportunityId, scanner: s, deps });
    return deps;
  }

  function unregisterOpportunity(opportunityId) {
    activeDepIndex.unregister(opportunityId);
    return oppMeta.delete(opportunityId);
  }

  function ingestBlockUpdate({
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
      const depId = u.depId ?? u.vaultId ?? u.marketId ?? u.jarId ?? u.poolId ?? u.address ?? u.id;
      if (typeof depId !== "string" || depId.length === 0) {
        throw new SafetyError("INVALID_UPDATE", "block update requires depId / vaultId / marketId / jarId / address");
      }
      const prev = depSnapshots.get(depId);
      let dataSha256 = u.dataSha256;
      if (dataSha256 === undefined && u.contentHash === undefined && u.stateHash === undefined && u.digest === undefined) {
        if (u.rawBytes instanceof Uint8Array) {
          dataSha256 = crypto.createHash("sha256").update(u.rawBytes).digest("hex");
        }
      }
      const dep = {
        address: depId,
        dataSha256,
        contentHash: u.contentHash ?? u.stateHash ?? u.digest,
        owner: u.scanner ?? u.owner ?? prev?.dep?.owner ?? "evm_hidden_edges",
        missing: u.missing === true,
      };
      const contentHash = activeContentDigest([dep]);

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
    const affectedOpportunities = [...affected]
      .filter((oid) => activeHasRelevantUpdate(oppMeta.get(oid)?.deps ?? [], contentChangedDeps))
      .sort();

    return {
      blockNumber,
      eventMonoNs,
      totalUpdates: updates.length,
      contentChangedDeps,
      blockOnlyRefreshes,
      affectedOpportunities,
      unaffectedOpportunitiesCount: oppMeta.size - affectedOpportunities.length,
      providerCreatedAtWallMs,
      localReceiptWallMs,
    };
  }

  function decodeState({
    scanner,
    targetId = null,
    rawBytes,
    decoderKey = null,
    decoder,
    depIds = null,
    eventMonoNs = null,
    snapshotInsertedNs = null,
    providerCreatedAtWallMs = null,
    localReceiptWallMs = null,
  } = {}) {
    const s = assertScanner(scanner);
    if (!(rawBytes instanceof Uint8Array)) throw new TypeError("decodeState requires rawBytes as Buffer / Uint8Array");
    if (typeof decoder !== "function") throw new TypeError("decodeState requires a synchronous decoder function");

    const cacheKey = `${s}:${decoderKey ?? targetId ?? "state"}`;
    const calcStartNs = readClockStrict();
    const wasCached = activeDecodeCache.has(rawBytes, cacheKey);
    const value = activeDecodeCache.decode(rawBytes, cacheKey, () => decoder(rawBytes));
    const calcEndNs = readClockStrict();
    const decisionNs = readClockStrict();

    const resolvedIds = Array.isArray(depIds)
      ? depIds
      : targetId && oppMeta.has(targetId)
        ? [...oppMeta.get(targetId).deps]
        : [];
    const effectiveEventNs = eventMonoNs !== null ? eventMonoNs : (latestLocalEventNs ?? calcStartNs);
    const effectiveSnapNs =
      snapshotInsertedNs !== null
        ? snapshotInsertedNs
        : latestSnapshotStampFor(resolvedIds.map((id) => ({ id })), effectiveEventNs);

    const latency = recordLatency(
      activeComputeLatency({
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
      armed: false,
      broadcastCapable: BROADCAST_CAPABLE,
      scanner: s,
      targetId,
      cacheKey,
      hit: wasCached,
      value,
      blockNumber: currentBlockNumber,
      latency,
    };
  }

  function evaluateCached({
    scanner,
    opportunityId,
    direction = "EVAL",
    amountIn,
    dependencies = null,
    depIds = null,
    freshnessState = "fresh",
    compute,
    eventMonoNs = null,
    snapshotInsertedNs = null,
    providerCreatedAtWallMs = null,
    localReceiptWallMs = null,
  } = {}) {
    const s = assertScanner(scanner);
    mcAssertNonEmptyStr(opportunityId, "opportunityId", 256);
    const resolvedDeps = resolveSnapshotDeps(
      dependencies,
      depIds ?? (oppMeta.has(opportunityId) ? [...oppMeta.get(opportunityId).deps] : null),
      opportunityId,
    );
    const hopId = `${s}:${opportunityId}`;

    const calcStartNs = readClockStrict();
    const res = activeQuoteCache.getOrCompute(
      { hopId, direction, amountIn, dependencies: resolvedDeps, freshnessState },
      compute,
    );
    const calcEndNs = readClockStrict();
    const decisionNs = readClockStrict();

    const effectiveEventNs = eventMonoNs !== null ? eventMonoNs : (latestLocalEventNs ?? calcStartNs);
    const effectiveSnapNs = snapshotInsertedNs !== null ? snapshotInsertedNs : latestSnapshotStampFor(resolvedDeps, effectiveEventNs);

    const latency = recordLatency(
      activeComputeLatency({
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
      armed: false,
      broadcastCapable: BROADCAST_CAPABLE,
      scanner: s,
      opportunityId,
      hit: res.hit,
      value: res.value,
      key: res.key,
      blockNumber: currentBlockNumber,
      latency,
    };
  }

  /**
   * Block-versioned evaluation for one Euler V2 EVC virtual sub-account (`owner XOR subAccountId`, 0..255).
   * Preserves `ExactHopQuoteCache` hits across block-only refreshes and invalidates immediately when
   * any vault, controller, or sub-account dependency content hash mutates.
   */
  function evaluateEvcSubAccount({
    owner,
    subAccountId,
    vault,
    liabilityAmount,
    dependencies = null,
    depIds = null,
    freshnessState = "fresh",
    compute,
    eventMonoNs = null,
    snapshotInsertedNs = null,
    providerCreatedAtWallMs = null,
    localReceiptWallMs = null,
  } = {}) {
    mcAssertNonEmptyStr(vault, "vault", 128);
    reqInt("subAccountId", subAccountId, { min: EVC_MIN_SUB_ACCOUNT_ID, max: EVC_MAX_SUB_ACCOUNT_ID });
    const violator = deriveEvcSubAccount(owner, subAccountId);
    const normVault = vault.toLowerCase();
    const oppId = `evc:${normVault}:${violator}`;
    const res = evaluateCached({
      scanner: "euler",
      opportunityId: oppId,
      direction: `subaccount:${subAccountId}`,
      amountIn: liabilityAmount,
      dependencies,
      depIds: depIds ?? (oppMeta.has(oppId) ? [...oppMeta.get(oppId).deps] : [normVault, violator]),
      freshnessState,
      compute: () => compute({ owner: owner.toLowerCase(), subAccountId, violator, vault: normVault }),
      eventMonoNs,
      snapshotInsertedNs,
      providerCreatedAtWallMs,
      localReceiptWallMs,
    });
    return { ...res, owner: owner.toLowerCase(), subAccountId, violator, vault: normVault };
  }

  /**
   * Evaluates up to all 256 Euler V2 EVC virtual sub-accounts (`0..255`) for one `owner` on one `vault`,
   * returning exact cache hit/miss breakdown across the batch.
   */
  function evaluateEvcOwnerBatch({
    owner,
    vault,
    subAccountIds = Array.from({ length: 256 }, (_, id) => id),
    resolveAmountIn = () => 1n,
    resolveDepIds = null,
    freshnessState = "fresh",
    compute,
    eventMonoNs = null,
    providerCreatedAtWallMs = null,
    localReceiptWallMs = null,
  } = {}) {
    mcAssertNonEmptyStr(vault, "vault", 128);
    if (!Array.isArray(subAccountIds) || subAccountIds.length === 0 || subAccountIds.length > 256) {
      throw new SafetyError("INVALID_INPUT", "subAccountIds must contain 1..256 sub-account ids");
    }
    const normVault = vault.toLowerCase();
    const results = [];
    let hits = 0;
    let misses = 0;
    for (const subAccountId of subAccountIds) {
      const violator = deriveEvcSubAccount(owner, subAccountId);
      const depIds =
        typeof resolveDepIds === "function"
          ? resolveDepIds({ owner, subAccountId, violator, vault: normVault })
          : [normVault];
      const amt = resolveAmountIn({ owner, subAccountId, violator, vault: normVault });
      const r = evaluateEvcSubAccount({
        owner,
        subAccountId,
        vault: normVault,
        liabilityAmount: amt,
        depIds,
        freshnessState,
        compute,
        eventMonoNs,
        providerCreatedAtWallMs,
        localReceiptWallMs,
      });
      if (r.hit) hits += 1;
      else misses += 1;
      results.push(r);
    }
    return {
      dryRunOnly: true,
      armed: false,
      broadcastCapable: BROADCAST_CAPABLE,
      owner: owner.toLowerCase(),
      vault: normVault,
      evaluatedCount: results.length,
      hits,
      misses,
      hitRate: mcRate(hits, misses),
      blockNumber: currentBlockNumber,
      results,
    };
  }

  function recordCycleLatency(obs) {
    return recordLatency(activeComputeLatency(obs));
  }

  function sanitizeWorkerEnv(rawEnv = env, opts = {}) {
    return activeStripEnv(rawEnv, opts);
  }

  return Object.freeze({
    decodeCache: activeDecodeCache,
    quoteCache: activeQuoteCache,
    depIndex: activeDepIndex,
    engineMode: engine ? "injected_multichain_engine" : "standalone_parity",
    registerOpportunity,
    unregisterOpportunity,
    ingestBlockUpdate,
    decodeState,
    evaluateCached,
    evaluateEvcSubAccount,
    evaluateEvcOwnerBatch,
    recordCycleLatency,
    sanitizeWorkerEnv,
    getDependencySnapshot: (depId) => depSnapshots.get(depId) ?? null,
    stats: () => ({
      dryRunOnly: true,
      armed: false,
      broadcastCapable: BROADCAST_CAPABLE,
      engineMode: engine ? "injected_multichain_engine" : "standalone_parity",
      blockNumber: currentBlockNumber,
      trackedDependencies: depSnapshots.size,
      registeredOpportunities: oppMeta.size,
      depIndexSize: activeDepIndex.size,
      decodeCache: activeDecodeCache.stats(),
      quoteCache: activeQuoteCache.stats(),
      latencyCount: latencyLog.length,
      latestLatency: latencyLog.at(-1) ?? null,
    }),
  });
}

/** Distinct signer providers that must agree before the shared signer prices, simulates or signs (keepers_evm #827). */
export const HIDDEN_EDGES_SIGNER_QUORUM = 2;
const blockKey = (cid, n, hash, target = null) => `${cid}:${n}:${String(hash).toLowerCase()}${typeof target === "bigint" && target > n ? `>${target}` : ""}`;
const isHash = (h) => typeof h === "string" && /^0x[0-9a-fA-F]{64}$/.test(h);

/**
 * W69 attack matrix, the armed boundary's proof of the scan blocks ({ chainId, number, hash, target? }), all in ONE
 * parallel round over every signer probe of each chain (probesFor(chainId): one read client per URL, tagged with its
 * provider):
 *   - keepers_evm signerHeadGate: (number, hash) canonical on >= 2 DISTINCT providers and contradicted by none
 *     (SCAN_BLOCK_NOT_CANONICAL / SCAN_BLOCK_UNCONFIRMED), and within -1..3 blocks of the highest chain-verified signer
 *     head (SCAN_SIGNER_HEAD_AHEAD / _DRIFT / _UNREADABLE); r2: `target` (the scan's newest head, when above the pin)
 *     is bound the same way (SCAN_SIGNER_TARGET_BLOCK_*). On a chain whose Multicall3 block.number is the parent
 *     chain's (Arbitrum) that head is the highest latest-block number the probes answer;
 *   - base fee: two distinct providers answering one latest block hash with two base fees, or a latest block with no
 *     base fee, refuse that chain (BASE_FEE_MISMATCH / BASE_FEE_UNATTESTED).
 * r2 (#824 P1-1): the head, drift and base-fee reads are made HERE, at submit time, every call. Only the canonical-hash
 * answers may have been read earlier (hashesFor: a scan's early read), so an early proof can never outlive the drift
 * limit. Returns Map(blockKey -> null (proven) | "CODE: detail"). A block missing a number or hash is never proven.
 */
export async function proveScanBlocks({ blocks, probesFor, hashesFor = null }) {
  const out = new Map();
  const list = [];
  for (const b of blocks) {
    if (!Number.isSafeInteger(b?.chainId) || typeof b.number !== "bigint" || !isHash(b.hash)) continue;
    const target = typeof b.target === "bigint" && b.target > b.number ? b.target : undefined;
    const k = blockKey(b.chainId, b.number, b.hash, target);
    if (!out.has(k)) list.push({ id: k, chainId: b.chainId, pricedAtBlock: b.number, pricedAtBlockHash: b.hash.toLowerCase(), ...(target ? { targetBlock: target } : {}) });
    out.set(k, null);
  }
  if (!list.length) return out;
  const chains = [...new Set(list.map((b) => b.chainId))];
  const latest = new Map(chains.map((cid) => [cid, Promise.allSettled(probesFor(cid).map((p) => (typeof p.callAt === "function" ? p.callAt(0, "eth_getBlockByNumber", ["latest", false]) : p.call("eth_getBlockByNumber", ["latest", false]))))]));
  const num = (q) => (typeof q === "string" && /^0x[0-9a-fA-F]{1,64}$/.test(q) ? BigInt(q) : null);
  const heads = async (cid) => (await latest.get(cid)).map((r, i) => (r.status === "fulfilled" && r.value && typeof r.value === "object"
    ? { provider: probesFor(cid)[i].provider ?? null, number: num(r.value.number), hash: String(r.value.hash).toLowerCase(), fee: num(r.value.baseFeePerGas) } : null)).filter(Boolean);
  const readHead = async (cid) => {
    if (MULTICALL3_ATTESTATION_EXCEPTIONS.get(BigInt(cid))?.blockNumber !== "PARENT_CHAIN") return readMaxSignerHead(probesFor(cid), cid);
    const ns = (await heads(cid)).map((h) => h.number).filter((n) => n !== null);
    if (!ns.length) throw new Error(`SCAN_SIGNER_HEAD_UNREADABLE: chain ${cid}: no latest block`);
    return ns.reduce((a, b) => (a > b ? a : b));
  };
  const readBlockHashes = (cid, numbers) => (hashesFor ?? ((c, ns) => readCanonicalBlockHashes(probesFor(c), ns, { chainId: c })))(cid, numbers);
  const gate = await signerHeadGate({ plans: list, readHead, readBlockHashes });
  for (const r of gate.refused) out.set(r.plan.id, `${r.reason}: ${String(r.detail ?? "").slice(0, 160)}`);
  for (const cid of chains) {
    const hs = await heads(cid);
    const missing = hs.find((a) => isHash(a.hash) && a.fee === null);
    const clash = hs.find((a) => hs.some((b) => b.provider !== a.provider && b.hash === a.hash && b.fee !== a.fee));
    if (!missing && !clash) continue;
    const why = missing ? `BASE_FEE_UNATTESTED: chain ${cid}: a signer provider's latest block has no base fee` : `BASE_FEE_MISMATCH: chain ${cid}: signer providers disagree on the base fee of block ${clash.number}`;
    for (const b of list) if (b.chainId === cid && out.get(b.id) === null) out.set(b.id, why);
  }
  return out;
}
/** The block a plan is proven at: its scan pin, targeting its minBlockNumber (the scan's newest head) when higher. */
const planBlock = (plan) => ({ chainId: plan.chainId, number: plan.pricedAtBlock, hash: plan.pricedAtBlockHash, target: plan.minBlockNumber });
/** The armed boundary's verdict on one plan's scan block (proveScanBlocks), or null when it is proven. */
function scanBlockRefusal(proven, plan) {
  if (typeof plan.pricedAtBlock !== "bigint" || !isHash(plan.pricedAtBlockHash)) return "SCAN_BLOCK_HASH_UNBOUND: the plan carries no scan block number and hash";
  const v = proven.get(blockKey(plan.chainId, plan.pricedAtBlock, plan.pricedAtBlockHash, plan.minBlockNumber));
  return v === undefined ? "SCAN_BLOCK_UNCONFIRMED: the plan's block is not its scan's block" : v;
}

/**
 * CLI entry. Returns the process exit code: 0 ok, 2 refused / bad config / bad usage, 3 halted or breaker tripped.
 * Dependencies are injectable so the tests run it offline.
 */
/**
 * Open the armed live session of evm_hidden_edges_bot (after resolveLiveArming passed). Route tables are parsed first
 * (a malformed table refuses the start before any key is read); reverted live transactions charge this bot's breaker.
 */
export async function openHiddenEdgesLive({ env, cfg, armedConfig, breaker, deps = {}, now = () => Date.now() }) {
  const routes = loadHiddenEdgesRoutes(env);
  // W69 attack matrix: every plane of an armed chain (the signer's HIDDEN_EDGES_LIVE_RPC_URLS_<id>, the Morpho and
  // Euler scans) names >= 2 distinct providers, or the start is refused here, before any read (keepers_evm #774)
  const hostProblems = [...armedChainRpcHostProblems(armedConfig), ...armedScanHostProblems(armedConfig, cfg)];
  if (hostProblems.length) throw new LiveSignerError(hostProblems[0].split(":")[0], hostProblems.map((p) => p.slice(p.indexOf(":") + 2)).join("; ").slice(0, 400));
  const armedChainIds = [...armedConfig.chains.keys()];
  // The Morpho scanner's block-time default (12 s) is Ethereum's: on a faster chain it would shrink the discovery
  // window, the reorg overlap and the alert horizon (all in blocks) to a fraction of the intended time.
  const morphoChain = cfg.morpho?.enabled ? cfg.morpho.chainId : null;
  if (armedChainIds.includes(morphoChain) && isArmedExecutionChain(morphoChain) && !TWELVE_SECOND_CHAIN_IDS.includes(morphoChain) && String(env.MORPHO_BLOCK_TIME_MS ?? "").trim() === "") {
    throw new LiveSignerError("CONFIG_INVALID", `MORPHO_BLOCK_TIME_MS must be set for Morpho chain ${morphoChain} (the 12000 default is Ethereum's)`);
  }
  // W68 review round 5 (P1-1): prices are resolved over every chain this session touches, armed AND scanned, so the
  // un-suffixed HIDDEN_EDGES_NATIVE_USD can price only a session that is one chain end to end.
  const scanChainIds = [cfg.morpho, cfg.euler, cfg.firepit].filter((c) => c?.enabled).map((c) => c.chainId);
  const nativeUsdFor = nativeUsdResolver(env, [...armedChainIds, ...scanChainIds]);
  // W68 review round 5 (P1-2b): the scan hurdles (MORPHO_ / EULER_MIN_NET_PROFIT_USD) judge scanner estimates; the
  // signer judges the live probed profit after gas, L1 data fee and bid against minNetProfitWei (default 1 wei). Lift
  // it on every armed chain to the highest USD floor of the engines that plan on that chain (both engines' floors
  // where none does), at that chain's own native price. A higher <P>_MIN_NET_PROFIT_WEI_<id> still wins; it is never
  // lowered. A floor that is not positive, or an execution chain with no native price to convert it, refuses the armed
  // start (a scan-only chain sends nothing and needs no floor).
  const floorOf = (c) => c?.optimizer?.minNetProfitUsdMicro;
  const engineFloors = [cfg.morpho, cfg.euler].filter((c) => c?.enabled).map((c) => [c.chainId, floorOf(c)]);
  const allFloors = [floorOf(cfg.morpho), floorOf(cfg.euler)];
  for (const c of armedConfig.chains.values()) {
    if (armedChainRefusal(c.chainId) !== null) continue; // scan-only: nothing on it ever reaches the signer
    const own = engineFloors.filter(([cid]) => cid === c.chainId).map(([, f]) => f);
    const floors = own.length ? own : allFloors;
    if (floors.some((f) => typeof f !== "bigint" || f <= 0n)) throw new LiveSignerError("CONFIG_INVALID", "MORPHO_MIN_NET_PROFIT_USD and EULER_MIN_NET_PROFIT_USD must be greater than 0");
    const usdFloor = floors.reduce((a, b) => (a > b ? a : b));
    const floorWei = usdMicroToWei(usdFloor, nativeUsdFor(c.chainId));
    if (typeof floorWei !== "bigint" || floorWei <= 0n) {
      throw new LiveSignerError("CONFIG_INVALID", `chain ${c.chainId}: the USD profit floor cannot be converted to wei; set HIDDEN_EDGES_NATIVE_USD_${c.chainId} (HIDDEN_EDGES_NATIVE_USD only prices a session whose armed and scanned chains are one chain)`);
    }
    if (typeof c.minNetProfitWei !== "bigint" || floorWei > c.minNetProfitWei) c.minNetProfitWei = floorWei;
  }
  const bridge = {
    check: () => {
      const b = breaker.status();
      return { ok: !b.tripped, reason: b.tripped ? `BREAKER: ${(b.reasons ?? []).join(",")}` : null };
    },
    recordRevert: ({ chainId, gasCostWei }) => {
      const usdMicro = nativeUsdFor(chainId) ?? 5_000_000_000n;
      breaker.recordRevert({ gasUsdMicro: weiToUsdUnits(gasCostWei, usdMicro, 6) });
    },
    recordSuccess: () => breaker.recordSuccess(),
  };
  const eventsFile = path.join(cfg.stateDir, "events.jsonl");
  // W69 r2 (#824 P1-2): the shared signer's head, base fee, V3 probe, simulation and gas estimate must agree on 2
  // DISTINCT providers (keepers_evm #827 quorumProviders / providerKeyOf; set after deps.live, which cannot lower it;
  // only deps.signerQuorum, a test seam the CLI never sets, can). A signer without #827 ignores both (its fee window
  // and worst-case caps still bind); with #827 they are enforced.
  const session = await (deps.openSession ?? openEvmLiveSession)({
    config: armedConfig,
    env,
    stateDir: cfg.stateDir,
    deps: {
      ...(deps.live ?? {}),
      quorumProviders: deps.signerQuorum ?? HIDDEN_EDGES_SIGNER_QUORUM,
      providerKeyOf: rpcProviderKey,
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
  // W69: one read client per signer URL of each armed chain, tagged with its provider (keepers_evm headProbes): the
  // armed boundary reads every one of them in parallel. Each proves its chain id before its first use and again after
  // a failure, so a URL down now is asked again next time, never written off.
  const probesByChain = new Map([...armedConfig.chains.values()].map((c) => [c.chainId, deps.live?.readRpcFactory
    ? [Object.assign(deps.live.readRpcFactory(c), { provider: "readRpcFactory" })]
    : c.readRpcUrls.map((u) => Object.assign(createLiveReadRpc([u], { ...(deps.live?.fetchImpl ? { fetchImpl: deps.live.fetchImpl } : {}), now, chainId: c.chainId }), { provider: rpcProviderKey(u) }))]));
  const probesFor = (cid) => probesByChain.get(cid) ?? [];
  // (each probe's chain id is proven now, in the background: the first cycle that forwards a plan does not wait for it)
  for (const p of [...probesByChain.values()].flat()) if (typeof p.verifyEndpoint === "function") p.verifyEndpoint(0).catch(() => {});
  // W68 round 3 (P1-1): every Euler route's profitToken must be a contract that answers balanceOf on the armed Euler
  // chain, or the realised-reward probe could never be read; refuse the armed start rather than sign blind.
  const eulerChain = cfg.euler?.enabled ? cfg.euler.chainId : null;
  if (eulerChain !== null && armedConfig.chains.has(eulerChain) && eulerChainRefusal(eulerChain) === null && routes.euler.size) {
    let problems;
    try {
      problems = await eulerProfitTokenProblems({
        routes: routes.euler, chainId: eulerChain, ethCall: session.ethCall, probes: probesFor(eulerChain), signerAddress: session.signerAddress,
        liquidatorSubAccountId: cfg.euler.liquidatorSubAccountId,
      });
    } catch (err) {
      if (err?.transport === true || err?.provider === true) {
        // every read endpoint failed to answer (after failover): not a route problem, the start is retried later
        session.close();
        throw new LiveSignerError("RPC_UNAVAILABLE", `Euler route profitToken check could not be read (nothing was signed): ${String(err?.message ?? "").slice(0, 160)}`);
      }
      problems = [`PROFIT_TOKEN_UNREADABLE: ${String(err?.message ?? "").slice(0, 160)}`];
    }
    if (problems.length) {
      session.close();
      throw new LiveSignerError("CONFIG_INVALID", `Euler route profitToken check failed (nothing was signed): ${problems.slice(0, 4).join("; ")}`);
    }
  }
  const executorByChain = new Map([...armedConfig.chains.values()].filter((c) => c.executorV3).map((c) => [c.chainId, c.executorV3]));
  // Armed chains this bot only scans: the shared signer has no L1 fee model for them (isArmedExecutionChain). The
  // scan plane, alerts and dry-run output on them are unchanged.
  const scanOnlyChains = [...armedConfig.chains.keys()].filter((cid) => armedChainRefusal(cid) !== null).map((chainId) => ({ chainId, reason: SCAN_ONLY_REASON }));
  for (const c of scanOnlyChains) {
    try {
      appendEvent(eventsFile, { ts: now(), type: "LIVE_CHAIN_SCAN_ONLY", ...c });
    } catch {
      // the event log never blocks the session
    }
  }
  // Euler plans whose batch simulation reverted sit out a bounded number of cycles, so they cannot hold the signer's
  // per-cycle slots every cycle and starve the healthy plans ranked below them.
  const eulerCooldown = createSimRevertCooldown();
  let executeCycle = 0;
  // `${chainId}:${number}` -> Promise<Map> of canonical-hash answers a scan of this cycle started (proveEarly). r2: only
  // these reads start early; the head, drift and base fee are read again by every execute (proveScanBlocks)
  let earlyHashes = new Map();
  return {
    signerAddress: session.signerAddress,
    /** A scan pinned { chainId, number, hash }: its canonical-hash reads start now, in the background (used by execute). */
    proveEarly(b) {
      if (!Number.isSafeInteger(b?.chainId) || typeof b.number !== "bigint" || !isHash(b.hash)) return;
      const p = readCanonicalBlockHashes(probesFor(b.chainId), [b.number], { chainId: b.chainId }).catch(() => new Map());
      earlyHashes.set(`${b.chainId}:${b.number}`, p);
    },
    chains: session.chains,
    scanOnlyChains,
    session,
    eulerCooldown,
    async execute({ morpho, euler, blueLiq = null, nowMs, blueLiqOnly = false }) {
      // r2: the Blue-liq-only call that follows the detached scan is part of the same runner cycle (Euler cooldowns
      // count runner cycles, so it never advances them, and it builds no Morpho pre-liq or Euler plan)
      if (!blueLiqOnly) executeCycle += 1;
      const cycle = executeCycle;
      // Each builder is given the chain its scan ran on (the scan RPC must answer that chain id before any read) and
      // refuses every plan when that chain is scan-only, before any route is bound or any RPC is read.
      const m = buildMorphoPreLiqPlans({
        morphoPlans: morpho?.plans ?? [], routes: routes.morpho, executorByChain, nativeUsdMicro: nativeUsdFor, chainId: cfg.morpho?.chainId,
      });
      // W69: the scan blocks are proven on the signer plane (canonical on >= 2 providers, fresh, base fee agreed) in
      // parallel with the Euler build (0 added round trips there); the scan read every price on >= 2 providers itself.
      // r2: each targets the scan's newest head (the plan's minBlockNumber; Euler: the summary's freshBlock)
      const eulerFresh = euler?.summary?.freshBlock;
      // W69: Morpho Blue standard liquidations (simulated on the scan quorum; executor must be this chain's armed one)
      const b = morphoBlueLiqLivePlans(blueLiq, executorByChain);
      const scanBlocks = [
        ...m.plans.map(planBlock),
        ...b.plans.map(planBlock),
        ...(cfg.euler?.enabled && (euler?.plans ?? []).length ? [{ chainId: cfg.euler.chainId, number: euler.summary?.block, hash: euler.summary?.blockHash, target: eulerFresh }] : []),
      ];
      // (a block whose hashes a scan already started reading with proveEarly this cycle is not read again)
      const early = earlyHashes;
      earlyHashes = new Map();
      const hashesFor = (cid, numbers) => {
        const rest = numbers.filter((n) => !early.has(`${cid}:${n}`));
        return Promise.all([
          rest.length ? readCanonicalBlockHashes(probesFor(cid), rest, { chainId: cid }).catch(() => new Map()) : new Map(),
          ...numbers.filter((n) => early.has(`${cid}:${n}`)).map((n) => early.get(`${cid}:${n}`)),
        ]).then((maps) => new Map(maps.flatMap((mp) => [...mp])));
      };
      const provenP = proveScanBlocks({ blocks: scanBlocks, probesFor, hashesFor });
      provenP.catch(() => {});
      const e = cfg.euler?.enabled && !blueLiqOnly
        ? await buildEulerEvcPlans({
          eulerPlans: euler?.plans ?? [], routes: routes.euler, evc: cfg.euler.evc, chainId: cfg.euler.chainId, signerAddress: session.signerAddress,
          liquidatorSubAccountId: cfg.euler.liquidatorSubAccountId, nowMs, nativeUsdMicro: nativeUsdFor,
          // W69: checkLiquidation at the scan block's hash on every signer provider, used only when >= 2 agree
          ethCall: (cid, call, opts) => quorumEthCall(probesFor(cid), call, opts?.blockHash),
          maxPlans: armedConfig.maxPlansPerCycle ?? 4, cooldown: (id) => eulerCooldown.reasonFor(id, cycle),
          // W68 round 7: checkLiquidation is pinned to the block the Euler scan read (its head), never "latest"
          scanBlock: euler?.summary?.block ?? null, scanBlockHash: euler?.summary?.blockHash ?? null, freshBlock: euler?.summary?.freshBlock ?? null,
        })
        : { plans: [], skipped: [] };
      const proven = await provenP;
      // Last gate before the signer, on the built plan itself: whatever produced it, a plan whose chain id is not a
      // plain integer the signer has an L1 fee model for never leaves this function.
      const forward = [];
      const refused = [];
      for (const plan of [...m.plans, ...b.plans, ...e.plans]) {
        const reason = (plan.source === "euler_evc" ? eulerChainRefusal(plan.chainId) : armedChainRefusal(plan.chainId))
          ?? scanBlockRefusal(proven, plan);
        if (reason) refused.push({ id: plan.id, reason });
        // (minBlockNumber: the scan's newest head, never below its pin)
        else forward.push({ ...plan, minBlockNumber: typeof plan.minBlockNumber === "bigint" && plan.minBlockNumber > plan.pricedAtBlock ? plan.minBlockNumber : plan.pricedAtBlock });
      }
      const res = await session.executePlans(forward);
      eulerCooldown.record(res?.results, cycle, e.cooldownKeys);
      return { ...res, scanOnlyChains, planSkips: [...m.skipped, ...b.skipped, ...e.skipped, ...refused] };
    },
    statusFields: () => session.statusFields(),
    close: () => session.close(),
  };
}

export async function main(argv = process.argv.slice(2), deps = {}) {
  const env = deps.env ?? process.env;
  const now = deps.now ?? (() => Date.now());
  const stdout = deps.stdout ?? process.stdout;
  const say = (line) => stdout.write(`${redactUrl(`[hidden-edges] ${line}`)}\n`);
  try {
    if (deps.loadDotenv !== false && env === process.env) loadEnvFile(path.join(MODULE_DIR, ".env"), env);
    const args = parseArgs(argv);
    // HIDDEN_EDGES_LIVE_ARMED=1 arms only with a complete live preflight and never on --offline-sample (exit 2, no I/O);
    // "0" / unset run the dry-run scan plane; anything else is refused by assertDryRunOnly exactly as before.
    const arming = resolveLiveArming(env, hiddenEdgesLiveSpec(env), { sampleMode: args.offlineSample });
    if (!arming.armed) assertDryRunOnly(env);
    const scanEnv = arming.armed ? scanPlaneEnv(env, "HIDDEN_EDGES_LIVE_ARMED") : env;
    if (args.help) {
      stdout.write(`${HELP}\n`);
      return 0;
    }
    const cfg = buildConfig(scanEnv, args);
    const breaker = createCircuitBreaker({ stateDir: cfg.stateDir, ...cfg.breaker, now });
    let live = null;
    if (arming.armed) {
      try {
        live = await openHiddenEdgesLive({ env, cfg, armedConfig: arming.config, breaker, deps, now });
      } catch (e) {
        say(`refused: LIVE_ARMED_REFUSED: live preflight failed (${e?.code || "ERROR"}: ${errText(e)})`);
        return 2;
      }
    }
    const rpcCache = new Map();
    const rpcFor = (name, scfg) => {
      if (deps.rpcFactory) return deps.rpcFactory(name, scfg);
      if (!scfg.enabled || !scfg.rpcUrls?.length) return null;
      const k = `${scfg.chainId}|${scfg.rpcUrls.join(",")}`;
      if (!rpcCache.has(k)) rpcCache.set(k, makeFailoverRpc(scfg.rpcUrls, { expectChainId: scfg.chainId, fetchImpl: deps.fetchImpl ?? globalThis.fetch, onSwitch: (a, b) => say(`rpc failover ${a} -> ${b}`) }));
      return rpcCache.get(k);
    };
    say(live
      ? `LIVE ARMED, signer=${maskAddress(live.signerAddress)}, chains=${live.chains.join(",")}, state=${path.relative(process.cwd(), cfg.stateDir) || "."}${live.scanOnlyChains?.length ? `, scan-only=${live.scanOnlyChains.map((c) => c.chainId).join(",")} (${SCAN_ONLY_REASON})` : ""}`
      : `DRY RUN ONLY, armed=0, broadcast_capable=${BROADCAST_CAPABLE}, state=${path.relative(process.cwd(), cfg.stateDir) || "."}${args.offlineSample ? ", offline sample" : ""}`);

    const lastAlerts = new Map();
    const contextCache = deps.contextCache ?? createHiddenEdgesContextCache({ staticMetaTtlMs: cfg.staticMetaTtlMs });
    // W67-MAX: Morpho tier memory (HOT every tick, WARM / COLD on their cadence) lives for the runner's lifetime.
    const morphoState = deps.morphoState ?? createMorphoScanState();
    let cycle = 0;
    let last = null;
    let failed = false;

    // W68 push-by-default: the newHeads stream (primary scanner chain) wakes cycles (each cycle reads its own head over
    // HTTP); the poll runs on its own deadline and starts a cycle while some enabled scanner chain has no healthy stream.
    const primaryChainId = cfg.firepit?.chainId || cfg.morpho?.chainId || cfg.euler?.chainId || 1;
    const scannerCfgs = [cfg.firepit, cfg.morpho, cfg.euler].filter((s) => s && s.enabled);
    const primaryRpcUrls = scannerCfgs.find((s) => Number(s.chainId) === Number(primaryChainId) && s.rpcUrls?.length)?.rpcUrls ?? [];
    const push = createEvmPushSet({
      chains: args.offlineSample
        ? []
        : [
            { label: "primary", chain: primaryChainId, wsUrls: cfg.wsUrls, rpcUrls: primaryRpcUrls, scanned: true },
            ...[...new Set(scannerCfgs.map((s) => Number(s.chainId)))]
              .filter((cid) => cid !== Number(primaryChainId))
              .map((cid) => ({ label: `chain_${cid}`, chain: cid, wsUrls: [], scanned: true })),
          ],
      pollMs: args.pollMs,
      now,
      ...(deps.pushMinWakeSpacingMs !== undefined ? { minWakeSpacingMs: deps.pushMinWakeSpacingMs } : {}),
    });
    HIDDEN_EDGES_SOAK_METRICS.attachPushTrigger(() => push.set.health());
    let pollDue = true; // the first cycle always runs

    const runner = createCoalescedRunner(async () => {
      const woken = await push.set.takeWakes();
      const polled = pollDue;
      pollDue = false;
      const wsHead = woken.primary ?? null;
      if (!polled && !wsHead) return; // a queued run whose wake an earlier cycle consumed
      // The cycle head always comes from the HTTP RPC (getHead -> STALE_HEAD rule intact); the WS head only woke us.
      if (wsHead) contextCache.invalidateBlockState();
      else contextCache.invalidateHead();
      cycle++;
      last = await runCycle({
        cfg,
        now,
        cycle,
        sample: args.offlineSample,
        breaker,
        rpcFor,
        lastAlerts,
        say,
        contextCache,
        wsHead,
        pgaAdvisoryPath: deps.pgaAdvisoryPath ?? cfg.pgaAdvisoryPath,
        fsImpl: deps.fsImpl ?? fs,
        live,
        morphoState,
        blueLiqWaitMs: args.once ? BLUE_LIQ_SCAN_TIMEOUT_MS : 0, // r3: only a one-shot run (no next cycle) waits
      });
    }, { onError: (e) => {
      failed = true;
      say(`cycle error: ${errText(e)}`);
    } });

    if (args.once) {
      try {
        await runner.trigger();
      } finally {
        live?.close();
      }
      if (failed || last === null) return 1;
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

    const onStop = () => {
      stop = true;
      triggerWake();
    };
    process.once("SIGINT", onStop);
    process.once("SIGTERM", onStop);

    let wsTrigger = null;
    if (!args.offlineSample && cfg.wsUrls.length > 0) {
      wsTrigger = createWsNewHeadsTrigger({
        urls: cfg.wsUrls,
        expectedChainId: Number(primaryChainId),
        WebSocketImpl: deps.WebSocketImpl ?? globalThis.WebSocket,
        env: scanEnv,
        onHead: (h) => {
          const ts = h.timestampS !== null && h.timestampS !== undefined ? h.timestampS * 1000n : null;
          const gate = push.gates.primary;
          if (gate && !gate.offer({ ...h, seq: h.number, timestampMs: ts, hash: h.hash ?? null })) return false; // exact repeat (fan-in): no extra wake
          push.set.notePush();
          if (!stop) triggerWake();
          return true;
        },
        onClose: ({ openSockets }) => {
          if (openSockets === 0) push.gates.primary?.markDown();
        },
        onError: ({ endpoint, error }) => say(`ws newHeads warning (${endpoint}): ${error}`),
      });
      if (wsTrigger.active) {
        say(`ws newHeads trigger active (${cfg.wsUrls.length} endpoint(s)); poll fallback=${args.pollMs}ms`);
      }
    }

    // W68 round 4: the fallback poll has its own deadline; a wake neither resets nor postpones it (Gemini P1-2).
    const pollClock = createPollDeadline({ pollMs: args.pollMs, ...(deps.monoNow ? { monoNow: deps.monoNow } : {}) });
    try {
      while (!stop) {
        await runner.trigger();
        if (deps.maxCycles && cycle >= deps.maxCycles) break;
        if (stop) break;
        let elapsed = false;
        if (!push.set.hasPending()) elapsed = (await waitPollOrWake(pollClock.remainingMs())) !== "wake";
        if (pollClock.consumeIfDue(elapsed) && push.set.onPollTick()) pollDue = true;
      }
    } finally {
      if (wsTrigger) wsTrigger.close();
      live?.close();
      process.removeListener("SIGINT", onStop);
      process.removeListener("SIGTERM", onStop);
    }
    return 0;
  } catch (e) {
    say(`refused: ${errText(e)}`);
    return e instanceof SafetyError || (e instanceof LiveSignerError && e.code === "LIVE_ARMED_REFUSED") ? 2 : 1;
  }
}

const isMain = process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href;
if (isMain) {
  main().then((code) => process.exit(code), (e) => {
    process.stderr.write(`${errText(e)}\n`);
    process.exit(1);
  });
}

