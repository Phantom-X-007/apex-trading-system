/**
 * APEX Unified Multi-Chain Stablecoin Depeg, Curve StableSwap-NG & Protocol PSM Runner (Wave 19-B, Pure Lane A).
 *
 * Disarmed-by-default daemon / CLI (Lane B since Wave 58 PR-B8):
 *   - STABLE_DEPEG_LIVE_ARMED=0 (or unset) runs the read-only scan plane; any value other than "0" / "1" exits 2 before
 *     network I/O; "1" arms ONLY after the shared live preflight (keepers_evm/evm_live_signer.mjs: key, https RPC,
 *     private relay / sequencer, caps, V3 executor) passes and never with --sample, else exit 2 before any I/O. Armed,
 *     gate-accepted plans with an owner-verified route go through ApexAtomicFlashExecutorV3 executeBatchSteps /
 *     executeFlashSteps (profit probe, minProfit, caps, durable journal, private submission).
 *   - Coalesced non-overlapping scan loop (--once, --poll-ms <ms>, --sample, --state-dir <dir>)
 *   - Read-only EVM RPC allowlist + endpoint failover per chain
 *   - HALT kill switch at state/paper/stablecoin_depeg_bot/HALT (fail-closed -> exit 3 under --once)
 *   - Persisted rolling revert-gas circuit breaker (breaker_state.json -> trips & writes HALT)
 *   - Atomic keeper_status.json / keeper_status.sample.json + size-rotated events.jsonl
 *
 * ZERO EXTERNAL RUNTIME DEPENDENCIES: pure Node 20+/22 ESM built-ins only.
 */
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import {
  BROADCAST_CAPABLE,
  DEFAULT_STATE_DIR,
  SCHEMA_VERSION,
  SafetyError,
  USD_MICRO,
  BPS,
  appendEvent,
  assertDisarmed,
  atomicWriteFileSync,
  checkHalt,
  createCircuitBreaker,
  errText,
  loadEnvFile,
  makeFailoverRpc,
  parseDecimalToScaled,
  readJsonFile,
  redactUrl,
  reqInt,
  revertLaneFor,
  safeJson,
  sleep,
  splitList,
} from "./rpc_safety.mjs";
import {
  DEFAULT_HYDRATION_CONCURRENCY,
  DEFAULT_STRESS_THRESHOLDS,
  MAX_HYDRATION_CONCURRENCY,
  SUPPORTED_CHAINS,
  classifyDepegStress,
  clmmSwapOutWad,
  computeDepegBp,
  computePsmOutWad,
  createCurveStableswapQuoteHook,
  scanStableDepegs,
} from "./psm_depeg_scanner.mjs";
import { computeD, getDyDetailed, getSpotPriceWad } from "./stableswap_math.mjs";
import {
  LiveSignerError, createLiveReadRpc, l1FeeModelOf, maskAddress, nativeUsdMicroForChain, nativeUsdMicroFromEnv,
  openEvmLiveSession, resolveLiveArming, scanPlaneEnv, weiToUsdUnits,
} from "../keepers_evm/evm_live_signer.mjs";
import { armedChainRpcHostProblems, readCanonicalBlockHashes, readMaxSignerHead, signerHeadGate } from "../keepers_evm/keeper_runner.mjs";
import { MULTICALL3_ATTESTATION_EXCEPTIONS, rpcProviderKey } from "../keepers_evm/evm_rpc.mjs";
import { isWrappedNativeToken, usdMicroToWei } from "../keepers_evm/executor_v3_encoder.mjs";
import { SoakMetrics, elapsedMs } from "../keepers_evm/soak_metrics.mjs";
import { createEvmPushSet, createPollDeadline, evmHeadToGateHead, WS_CHAIN_ID_REQUEST, WS_CHAIN_ID_TIMEOUT_MS, parseExpectedChainId, wsChainIdVerdict } from "../keepers_evm/push_trigger.mjs";
import { evmStatusModeFields } from "../keepers_evm/evm_status_mode.mjs";

// Wave 61 B10: process-lifetime soak totals embedded in keeper_status.json (observation only, never raises).
const DEPEG_SOAK_METRICS = new SoakMetrics();
import { createDepegProductionSizing, parseFlashUsdMicroToRaw, rebindDepegRouteFlash } from "./depeg_lender_liquidity.mjs";
import {
  buildDepegLivePlans, depegLiveSpec, depegRoutePredicate, hasDepegTokenAllowlistFor, isBindableAtomicDepegRoute, isDryRunAtomicDepegRoute,
  loadDepegRoutes, loadDepegTokenAllowlist, resolveDepegTargetFiles, selectDepegCycleRoutes,
} from "./depeg_live_plans.mjs";
import {
  SCHEMA as DEPEG_OPTIMIZER_SCHEMA,
  computeDepegGasAccounting,
  sizeDepegFlashloan,
} from "./depeg_flashloan_optimizer.mjs";
import {
  ACTIVE_REDEMPTION_RAILS,
  DEFAULT_DEPEG_LIVE_STATE_REL_PATH,
  REPO_ROOT as DEPEG_REPO_ROOT,
  SCHEMA as NEXTGEN_REDEMPTION_GATE_SCHEMA,
  VERIFIED_REDEMPTION_RAIL_IDS,
  evaluateAtomicDepegRouteGate,
  evaluateRedemptionParArbGate,
  loadVerifiedDepegLiveState,
} from "./redemption_par_arb_gate.mjs";
import {
  BPS as MC_BPS,
  BoundedDecodeCache,
  ExactHopQuoteCache,
  WAD as MC_WAD,
  feeAdjustedCyclePrescreen,
  newBeamSearchStats,
  searchLiquidityAwareRoute,
  toStrictBigInt,
} from "../deploy/multichain_route_cache_engine.mjs";

const MODULE_DIR = path.dirname(fileURLToPath(import.meta.url));
// W68: the FALLBACK poll (no WS for a scanned chain, or its newHeads stream went stale); a healthy push stream on every
// scanned chain suppresses it. Base / Arbitrum / HyperEVM heads are 0.25-2 s, so 3 s missed heads (cost: ~3x RPC reads).
export const DEFAULT_POLL_MS = 1_000;
const REALERT_EVERY_CYCLES = 20;
const WS_LOOPBACK_HOSTS = new Set(["localhost", "127.0.0.1", "[::1]"]);
const HEX_QTY_RE = /^0x(0|[1-9a-fA-F][0-9a-fA-F]{0,31})$/;

export { createCurveStableswapQuoteHook };

/** Validates a read-only WS URL (`wss://`, or loopback `ws://` only; zero credentials). */
export function validateWsUrl(url) {
  if (typeof url !== "string" || !url.trim()) throw new SafetyError("BAD_CONFIG", "WS URL must be a non-empty string");
  const raw = url.trim();
  let parsed;
  try {
    parsed = new URL(raw);
  } catch {
    throw new SafetyError("BAD_CONFIG", `invalid WS URL: ${redactUrl(raw).slice(0, 64)}`);
  }
  if (parsed.username || parsed.password) {
    throw new SafetyError("BAD_CONFIG", `WS URL must not contain credentials: ${redactUrl(raw).slice(0, 64)}`);
  }
  const loopback = WS_LOOPBACK_HOSTS.has(parsed.hostname);
  if (parsed.protocol !== "wss:" && !(parsed.protocol === "ws:" && loopback)) {
    throw new SafetyError("BAD_CONFIG", `WS URL must be wss:// (or loopback ws://): ${redactUrl(raw).slice(0, 64)}`);
  }
  return { url: raw, redacted: redactUrl(raw), loopback };
}

/**
 * Event-driven WS `eth_subscribe("newHeads")` trigger using Node 22 built-in `WebSocket`
 * (injectable via `WebSocketImpl` for deterministic tests). Enforces `STABLE_DEPEG_LIVE_ARMED=0`
 * and falls back seamlessly to HTTP polling when unavailable or disconnected.
 */
const NEW_HEADS_SUBSCRIBE = JSON.stringify({ jsonrpc: "2.0", id: 1, method: "eth_subscribe", params: ["newHeads"] });

export function createWsNewHeadsTrigger({
  urls = [],
  label = "stable-depeg",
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
  assertDisarmed(env);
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
      const hash = typeof res.hash === "string" && /^0x[0-9a-fA-F]{64}$/.test(res.hash) ? res.hash.toLowerCase() : null;
      headsReceived++;
      if (lastAcceptedBlock !== null && blockNumber === lastAcceptedBlock && hash === lastAcceptedHash) return; // fan-in repeat
      triggersEmitted++;
      lastAcceptedBlock = blockNumber; // fan-in filter + observation (never a refusal of a different head)
      lastAcceptedHash = hash;
      onHead({ label, endpoint: ep.redacted, blockNumber, timestampS, hash });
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

export const HELP = `APEX Wave 19-B Multi-Chain Stablecoin Depeg, Curve StableSwap-NG & Protocol PSM Scanner (DRY RUN ONLY)

Usage:
  node depeg_runner.mjs [--once] [--poll-ms <ms>] [--sample] [--state-dir <path>]

Options:
  --once             Run a single scan cycle and exit (0=ok, 1=error, 2=refused, 3=halted/tripped)
  --poll-ms <ms>     Polling interval in continuous dry-run loop (default: ${DEFAULT_POLL_MS})
  --sample           Offline multi-chain sample mode (6 chains, 0 network I/O, writes keeper_status.sample.json)
  --state-dir <dir>  Override state directory (default: state/paper/stablecoin_depeg_bot)
  -h, --help         Show this help text

Safety invariants:
  - STABLE_DEPEG_LIVE_ARMED=0 by default (values other than 0 / 1 exit 2 before network I/O); 1 arms only with a
    complete live preflight (key, https RPC, private relay, caps, V3 executor) and never with --sample
  - BROADCAST_CAPABLE=${BROADCAST_CAPABLE} for the scan plane (read-only RPC allowlist; the signer is a separate session)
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
      pollMs = reqInt("pollMs", Number(next), { min: 250, max: 3_600_000 });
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
  if (!/^\d+$/.test(String(val).trim())) throw new SafetyError("BAD_CONFIG", `${name} must be a non-negative integer`);
  return reqInt(name, Number(String(val).trim()), { min, max });
}

function parseBigEnv(name, val, def, { min = 0n, max = 10_000n } = {}) {
  if (val === undefined || val === null || val === "") return def;
  if (!/^\d+$/.test(String(val).trim())) throw new SafetyError("BAD_CONFIG", `${name} must be a non-negative integer`);
  const b = BigInt(String(val).trim());
  if (b < min || b > max) throw new SafetyError("BAD_CONFIG", `${name} out of range [${min}, ${max}]`);
  return b;
}

/**
 * STABLE_DEPEG_MIN_NET_PROFIT_USD in USD micro: unset / empty -> $2. "0" / "0.00" is refused (BAD_CONFIG), like
 * STABLE_DEPEG_MIN_NET_PROFIT_WEI_<id> refuses <= 0: a zero USD floor converted to no wei floor at all, which left the
 * live signer at its 1 wei default.
 */
function parseMinNetProfitUsdMicro(raw) {
  if (raw === undefined || raw === null || raw === "") return 2n * USD_MICRO;
  const v = parseDecimalToScaled("STABLE_DEPEG_MIN_NET_PROFIT_USD", raw, 6);
  if (v <= 0n) throw new SafetyError("BAD_CONFIG", "STABLE_DEPEG_MIN_NET_PROFIT_USD must be greater than 0");
  return v;
}

/** Every chain's scan RPC URL list, from the env alone (no I/O: the armed scan preflight reads it before any file). */
export function depegChainRpcUrls(env = process.env) {
  const own = (v) => splitList(env[v] || "");
  return {
    ethereum: own("STABLE_DEPEG_ETH_RPC_URLS").length ? own("STABLE_DEPEG_ETH_RPC_URLS") : splitList(env.STABLE_DEPEG_RPC_URLS),
    hyperevm: own("STABLE_DEPEG_HYPEREVM_RPC_URLS"),
    avalanche: own("STABLE_DEPEG_AVAX_RPC_URLS"),
    xlayer: own("STABLE_DEPEG_XLAYER_RPC_URLS"),
    base: own("STABLE_DEPEG_BASE_RPC_URLS"),
    plasma: own("STABLE_DEPEG_PLASMA_RPC_URLS"),
    arbitrum: own("STABLE_DEPEG_ARBITRUM_RPC_URLS"),
  };
}

export function buildConfig(env = process.env, args = {}) {
  const stateDir = args.stateDir
    ? path.resolve(args.stateDir)
    : env.STABLE_DEPEG_STATE_DIR
      ? path.resolve(env.STABLE_DEPEG_STATE_DIR)
      : DEFAULT_STATE_DIR;

  const chainRpcUrls = depegChainRpcUrls(env);

  const poolsFile = env.STABLE_DEPEG_POOLS_FILE ? path.resolve(env.STABLE_DEPEG_POOLS_FILE) : null;
  const opportunities = poolsFile ? readJsonFile("STABLE_DEPEG_POOLS_FILE", poolsFile) : [];
  if (!Array.isArray(opportunities)) {
    throw new SafetyError("BAD_CONFIG", "STABLE_DEPEG_POOLS_FILE must contain a JSON array");
  }

  const moderateDislocationBp = parseBigEnv(
    "STABLE_DEPEG_MODERATE_BP",
    env.STABLE_DEPEG_MODERATE_BP,
    DEFAULT_STRESS_THRESHOLDS.moderateDislocationBp,
    { min: 1n, max: 10_000n },
  );
  const depegPanicBp = parseBigEnv(
    "STABLE_DEPEG_PANIC_BP",
    env.STABLE_DEPEG_PANIC_BP,
    DEFAULT_STRESS_THRESHOLDS.depegPanicBp,
    { min: moderateDislocationBp, max: 10_000n },
  );
  const hardDepegCircuitBreakerBp = parseBigEnv(
    "STABLE_DEPEG_HARD_BREAKER_BP",
    env.STABLE_DEPEG_HARD_BREAKER_BP,
    DEFAULT_STRESS_THRESHOLDS.hardDepegCircuitBreakerBp,
    { min: depegPanicBp, max: 10_000n },
  );

  const fallbackWsUrls = splitList(env.STABLE_DEPEG_WS_URLS);
  const chainWsUrls = {
    ethereum: splitList(env.STABLE_DEPEG_ETH_WS_URLS || "").length ? splitList(env.STABLE_DEPEG_ETH_WS_URLS) : fallbackWsUrls,
    hyperevm: splitList(env.STABLE_DEPEG_HYPEREVM_WS_URLS || ""),
    avalanche: splitList(env.STABLE_DEPEG_AVAX_WS_URLS || ""),
    xlayer: splitList(env.STABLE_DEPEG_XLAYER_WS_URLS || ""),
    base: splitList(env.STABLE_DEPEG_BASE_WS_URLS || ""),
    plasma: splitList(env.STABLE_DEPEG_PLASMA_WS_URLS || ""),
    arbitrum: splitList(env.STABLE_DEPEG_ARBITRUM_WS_URLS || ""),
  };
  for (const list of Object.values(chainWsUrls)) {
    for (const u of list) validateWsUrl(u);
  }
  const hydrationConcurrency = parseIntEnv(
    "STABLE_DEPEG_HYDRATION_CONCURRENCY",
    env.STABLE_DEPEG_HYDRATION_CONCURRENCY,
    DEFAULT_HYDRATION_CONCURRENCY,
    { min: 1, max: MAX_HYDRATION_CONCURRENCY },
  );
  const rustNapiPath = env.STABLE_DEPEG_RUST_NAPI_PATH ? String(env.STABLE_DEPEG_RUST_NAPI_PATH).trim() : null;

  return {
    stateDir,
    chainRpcUrls,
    chainWsUrls,
    rustNapiPath,
    poolsFile,
    opportunities,
    scanner: {
      minNetProfitUsdMicro: parseMinNetProfitUsdMicro(env.STABLE_DEPEG_MIN_NET_PROFIT_USD),
      minNetMarginBps: parseBigEnv("STABLE_DEPEG_MIN_NET_MARGIN_BPS", env.STABLE_DEPEG_MIN_NET_MARGIN_BPS, 0n, {
        min: 0n,
        max: 10_000n,
      }),
      maxTelemetryAgeMs: parseIntEnv("STABLE_DEPEG_MAX_TELEMETRY_AGE_MS", env.STABLE_DEPEG_MAX_TELEMETRY_AGE_MS, 30_000, {
        min: 1_000,
        max: 3_600_000,
      }),
      hydrationConcurrency,
      stressThresholds: {
        moderateDislocationBp,
        depegPanicBp,
        hardDepegCircuitBreakerBp,
      },
    },
    breaker: {
      maxRollingRevertGasUsdMicro: env.STABLE_DEPEG_MAX_REVERT_GAS_USD
        ? parseDecimalToScaled("STABLE_DEPEG_MAX_REVERT_GAS_USD", env.STABLE_DEPEG_MAX_REVERT_GAS_USD, 6)
        : 25n * USD_MICRO,
      windowS: parseIntEnv("STABLE_DEPEG_REVERT_WINDOW_S", env.STABLE_DEPEG_REVERT_WINDOW_S, 3600, { min: 1 }),
      maxConsecutiveReverts: parseIntEnv("STABLE_DEPEG_MAX_CONSECUTIVE_REVERTS", env.STABLE_DEPEG_MAX_CONSECUTIVE_REVERTS, 3, {
        min: 1,
      }),
      l2MaxConsecutiveReverts: parseIntEnv("STABLE_DEPEG_L2_MAX_CONSECUTIVE_REVERTS", env.STABLE_DEPEG_L2_MAX_CONSECUTIVE_REVERTS, 10, { min: 1 }),
      l2MaxCooldownsPerDay: parseIntEnv("STABLE_DEPEG_L2_MAX_COOLDOWNS_PER_DAY", env.STABLE_DEPEG_L2_MAX_COOLDOWNS_PER_DAY, 3, { min: 1 }),
    },
  };
}

/** Non-overlapping coalesced async runner so slow RPC polls can never stack concurrently. */
export function createCoalescedRunner(fn, { onError = () => {} } = {}) {
  let active = null;
  let pending = false;

  async function runLoop() {
    do {
      pending = false;
      try {
        await fn();
      } catch (e) {
        onError(e);
      }
    } while (pending);
  }

  return {
    trigger() {
      if (active) {
        pending = true;
        return active;
      }
      active = runLoop().finally(() => {
        active = null;
      });
      return active;
    },
    get running() {
      return active !== null;
    },
  };
}

function alertKey(plan) {
  return `${plan.routeKind}|${plan.chainName}|${plan.opportunityId}|${plan.direction}|${plan.regime}`;
}

/**
 * Wave 44-A: Runner-wired I2 / H15 / P15 Depeg-With-Redemption Par-Arbitrage Parity Gate
 * verifying active solvent redemption rails (`SKY_PSM`, `CIRCLE_USDC`, `ETHENA_MINT_REDEEM`),
 * hard-refusing algorithmic/unbacked/paused rails, and supporting optional read-only
 * `state/stable_depeg_kimchi_live.json` context (Pure Lane A, `STABLE_DEPEG_LIVE_ARMED=0`).
 */
export function evaluateDepegWithRedemptionGate(params = {}) {
  const res = evaluateRedemptionParArbGate(params);
  return {
    ...res,
    runnerWired: true,
    liveArmed: false,
    liveBroadcastCapable: BROADCAST_CAPABLE,
    broadcastsAttempted: 0,
  };
}

export { ACTIVE_REDEMPTION_RAILS, VERIFIED_REDEMPTION_RAIL_IDS, loadVerifiedDepegLiveState };

/**
 * Wave 58: gate inputs for an ATOMIC flash PSM plan, aligned with the scanner's exact hurdle (no double counting):
 *   - every cost comes from the plan itself: realized gross margin (DEX fee + slippage already inside it), the PSM
 *     tin/tout and the plan's gas; an atomic single-tx route carries no time value and no counterparty haircut;
 *   - the minimum net edge equals the scanner's `minNetMarginBps`;
 *   - only safety facts the scan actually established are passed (a plan exists only when the PSM read live as not
 *     frozen / not HALTED in that direction with remaining cap); unknowns stay `null` so the gate refuses them.
 */
export function atomicPsmGateInputs(plan, inferred, { minNetMarginBps = 0n } = {}) {
  const flash = typeof plan?.optimalFlashUsdMicro === "bigint" && plan.optimalFlashUsdMicro > 0n ? plan.optimalFlashUsdMicro : null;
  const parDisc = typeof plan?.depegBp === "bigint" && plan.depegBp > 0n ? plan.depegBp : 0n;
  const psmFee = typeof plan?.psmFeeBps === "bigint" && plan.psmFeeBps >= 0n ? plan.psmFeeBps : null;
  const gross = typeof plan?.grossProfitUsdMicro === "bigint" ? plan.grossProfitUsdMicro : null;
  const gas = typeof plan?.gasCostUsdMicro === "bigint" ? plan.gasCostUsdMicro : null;
  const atomic = plan?.routeKind === "PSM_DEX_ARB" && flash !== null && psmFee !== null && gross !== null && gas !== null;
  let gasBps = null;
  let swapFeeBps = null;
  if (atomic) {
    gasBps = (gas * BPS + flash - 1n) / flash; // ceil
    const grossMarginBps = gross > 0n ? (gross * BPS) / flash : 0n; // floor
    const implied = parDisc - psmFee - grossMarginBps;
    swapFeeBps = implied > 0n ? implied : 0n;
  }
  const psmLive = atomic && plan.psmCapUsdMicro > 0n;
  return {
    asset: inferred.asset,
    redemptionRail: inferred.rail,
    isBacked: inferred.backed === true ? true : null,
    isAlgorithmic: inferred.backed === true ? false : null,
    railActive: psmLive ? true : null,
    redemptionPaused: psmLive ? false : null,
    railFrozen: psmLive ? false : null,
    redemptionContractVerified: null, // contract identity is not verified by the scan -> gate refuses
    backingRatioBps: null,
    redemptionCapacityUsdMicro: typeof plan?.psmCapUsdMicro === "bigint" && plan.psmCapUsdMicro > 0n ? plan.psmCapUsdMicro : null,
    parDiscountBps: parDisc,
    gasBps: gasBps ?? 2n,
    swapFeeBps: swapFeeBps ?? 5n,
    redemptionFeeBps: psmFee ?? null,
    timeValueBps: atomic ? 0n : 5n,
    counterpartyHaircutBps: atomic ? 0n : null,
    settlementDays: atomic ? 0 : 1,
    minNetEdgeBps: atomic ? minNetMarginBps : 15n,
    notionalUsdMicro: flash ?? 50_000n * USD_MICRO,
  };
}

/** P1-1: every token symbol a depeg plan touches (stable, borrow / reserve token, intermediate token, both pair legs). */
export function depegPlanLegs(plan) {
  const legs = [plan?.protocolStable, plan?.borrowToken, plan?.intermediateToken, ...String(plan?.pair ?? "").split("/")];
  return [...new Set(legs.map((v) => (typeof v === "string" ? v.trim().toUpperCase() : "")).filter(Boolean))];
}

function inferRedemptionRailForPlan(item) {
  const stable = String(item?.protocolStable || item?.intermediateToken || item?.pair?.split("/")?.[0] || "")
    .trim()
    .toUpperCase();
  const psm = String(item?.psmProtocol || "").trim().toUpperCase();
  if (psm.includes("SKY") || stable === "USDS" || stable === "DAI") {
    return { asset: stable === "DAI" ? "DAI" : "USDS", rail: "SKY_PSM", backed: true };
  }
  if (stable === "USDC") {
    return { asset: "USDC", rail: "CIRCLE_USDC", backed: true };
  }
  if (stable === "USDE") {
    return { asset: "USDE", rail: "ETHENA_MINT_REDEEM", backed: true };
  }
  return { asset: stable || "UNKNOWN", rail: psm || "UNVERIFIED_RAIL", backed: item?.status !== "BLOCKED" };
}

export async function runCycle({
  cfg,
  now = () => Date.now(),
  cycle = 1,
  sample = false,
  breaker,
  rpcByChain = new Map(),
  lastAlerts = new Map(),
  say = () => {},
  depegStatePath = null,
  curveQuoteHook = null,
  live = null,
  soakMetrics = DEPEG_SOAK_METRICS,
  flashloanSizing = null,
  isAtomicRoute = null,
} = {}) {
  const nowMs = now();
  // W69 round 3 (P1-1): armed, the session's bindable-route predicate decides the gate; disarmed, main() may hand the
  // dry-run twin (isDryRunAtomicDepegRoute over STABLE_DEPEG_EXECUTION_ROUTES_JSON) so the report matches armed. A
  // predicate never arms anything: without `live` nothing can sign.
  const atomicRouteOf = typeof live?.isAtomicRoute === "function" ? live.isAtomicRoute : typeof isAtomicRoute === "function" ? isAtomicRoute : null;
  const soakStartNs = process.hrtime.bigint();
  const haltedSoak = () => {
    soakMetrics.recordCycle({ latencyMs: elapsedMs(soakStartNs), opportunities: 0 });
    return soakMetrics.snapshot();
  };
  const statusFile = path.join(cfg.stateDir, sample ? "keeper_status.sample.json" : "keeper_status.json");
  const eventsFile = path.join(cfg.stateDir, "events.jsonl");

  const base = {
    schema: SCHEMA_VERSION,
    ts: nowMs,
    cycle,
    // W69 status truth: the shared EVM mode fields (keepers_evm/evm_status_mode.mjs) name the effective mode.
    ...evmStatusModeFields(live, { disarmedBroadcastCapable: BROADCAST_CAPABLE }),
    dryRunOnly: !live,
    liveArmed: Boolean(live),
    broadcastCapable: live ? true : BROADCAST_CAPABLE,
    sample,
  };

  // 1. Fail-closed HALT kill switch check
  const halt = checkHalt(cfg.stateDir);
  if (halt.halted) {
    const doc = { ...base, halted: true, haltReason: halt.reason, breaker: breaker.status(), scanner: null, alerts: 0, ...(live ? live.statusFields() : {}), soakMetrics: haltedSoak() };
    atomicWriteFileSync(statusFile, safeJson(doc));
    appendEvent(eventsFile, { ts: nowMs, type: "HALTED", cycle, reason: halt.reason });
    say(`HALTED (${halt.reason}) — skipping cycle ${cycle}`);
    return doc;
  }

  // 2. Fail-closed persisted rolling circuit breaker check
  const brk = breaker.status();
  if (brk.tripped) {
    const reason = `breaker tripped: ${brk.reasons.join(",")}`;
    const doc = { ...base, halted: true, haltReason: reason, breaker: brk, scanner: null, alerts: 0, ...(live ? live.statusFields() : {}), soakMetrics: haltedSoak() };
    atomicWriteFileSync(statusFile, safeJson(doc));
    appendEvent(eventsFile, { ts: nowMs, type: "BREAKER_TRIPPED", cycle, reasons: brk.reasons });
    say(`BREAKER TRIPPED (${brk.reasons.join(",")}) — skipping cycle ${cycle}`);
    return doc;
  }

  // 3. Execute multi-chain Curve StableSwap-NG + Protocol PSM + Depeg Stress scan
  const scan = await scanStableDepegs({
    cfg: cfg.scanner,
    rpcByChain,
    opportunities: cfg.opportunities,
    nowMs,
    sample,
    curveQuoteHook,
  });

  const evalNowMs = Math.max(1, Math.floor(nowMs));
  const resolvedStatePath = depegStatePath ?? path.join(DEPEG_REPO_ROOT, DEFAULT_DEPEG_LIVE_STATE_REL_PATH);
  const liveDepegState = sample ? null : loadVerifiedDepegLiveState(resolvedStatePath, { nowMs: evalNowMs });
  const redemptionEvaluations = [];

  let alerts = 0;
  for (const plan of scan.plans) {
    const inferred = inferRedemptionRailForPlan(plan);
    // R-118 / KEEPERS-B-2: a plan bound to an owner atomic V3 route (ends flat, on-chain minProfit) is judged by the
    // atomic gate (hard broken-peg breaker + scanner hurdle); anything else keeps the full redemption-solvency gate.
    const atomicRoute = atomicRouteOf !== null && atomicRouteOf(plan.opportunityId, plan.direction) === true;
    const gated = atomicRoute
      ? evaluateAtomicDepegRouteGate({
          asset: inferred.asset,
          legs: depegPlanLegs(plan),
          regime: plan.regime,
          depegBp: plan.depegBp,
          netProfitUsdMicro: plan.netProfitUsdMicro,
          netMarginBps: plan.netMarginBps,
          minNetMarginBps: cfg.scanner?.minNetMarginBps ?? 0n,
          hardDepegCircuitBreakerBp: cfg.scanner?.stressThresholds?.hardDepegCircuitBreakerBp ?? DEFAULT_STRESS_THRESHOLDS.hardDepegCircuitBreakerBp,
          depegLiveState: liveDepegState,
          env: { STABLE_DEPEG_LIVE_ARMED: "0" },
        })
      : evaluateDepegWithRedemptionGate({
          ...atomicPsmGateInputs(plan, inferred, { minNetMarginBps: cfg.scanner?.minNetMarginBps ?? 0n }),
          observedMs: evalNowMs,
          nowMs: evalNowMs,
          depegLiveState: liveDepegState,
          env: { STABLE_DEPEG_LIVE_ARMED: "0" },
        });
    redemptionEvaluations.push({
      opportunityId: plan.opportunityId ?? null,
      gate: atomicRoute ? "ATOMIC_V3_ROUTE" : "REDEMPTION_SOLVENCY",
      asset: gated.asset,
      redemptionRail: gated.redemptionRail,
      accepted: gated.accepted,
      hardKnifeCatchBlocked: gated.hardKnifeCatchBlocked,
      parDiscountBps: gated.parDiscountBps,
      netEdgeBps: gated.netEdgeBps,
      reasons: gated.reasons,
    });

    const key = alertKey(plan);
    const last = lastAlerts.get(key);
    if (last !== undefined && cycle - last < REALERT_EVERY_CYCLES) continue;
    lastAlerts.set(key, cycle);
    alerts++;
    appendEvent(eventsFile, { ts: nowMs, type: "ALERT", cycle, scanner: scan.scanner, plan });
    say(
      `ALERT ${plan.regime} ${plan.routeKind} [${plan.chainName}] ${plan.opportunityId} dir=${plan.direction} flash=$${plan.optimalFlashUsd} net=$${plan.netProfitUsd} ${live ? "armed session open (live outcome in liveExecution)" : "dry-run only"}`,
    );
  }

  for (const res of scan.results) {
    if (res.status === "BLOCKED") {
      const inferred = inferRedemptionRailForPlan(res);
      const blockedGate = evaluateDepegWithRedemptionGate({
        asset: inferred.asset,
        redemptionRail: inferred.rail,
        isBacked: false,
        backingModel: "UNBACKED",
        parDiscountBps: typeof res.depegBp === "bigint" && res.depegBp > 0n ? res.depegBp : 100n,
        observedMs: evalNowMs,
        nowMs: evalNowMs,
        env: { STABLE_DEPEG_LIVE_ARMED: "0" },
      });
      redemptionEvaluations.push({
        opportunityId: res.opportunityId ?? null,
        asset: blockedGate.asset,
        redemptionRail: blockedGate.redemptionRail,
        accepted: blockedGate.accepted,
        hardKnifeCatchBlocked: blockedGate.hardKnifeCatchBlocked,
        parDiscountBps: blockedGate.parDiscountBps,
        netEdgeBps: blockedGate.netEdgeBps,
        reasons: blockedGate.reasons,
      });

      appendEvent(eventsFile, {
        ts: nowMs,
        type: "BROKEN_PEG_BLOCKED",
        cycle,
        opportunityId: res.opportunityId,
        chainName: res.chainName,
        pair: res.pair,
        depegBp: res.depegBp,
        reason: res.stressReason ?? res.skipReason,
      });
      say(`BLOCKED ${res.regime} [${res.chainName}] ${res.opportunityId} depeg=${res.depegBp}bp fail-closed`);
    }
  }

  if (scan.status === "ERROR") {
    appendEvent(eventsFile, {
      ts: nowMs,
      type: "SCANNER_ERROR",
      cycle,
      scanner: scan.scanner,
      error: scan.error,
      detail: scan.summary?.detail,
    });
  }

  // W68: exact multi-lender split-route flashloan sizing + KEEPERS-B-11 L2 L1-data-fee accounting (only when sizing
  // inputs are supplied; absent, the cycle is unchanged). Any veto removes the opportunity before the signer.
  const gateAcceptedIds = new Set(redemptionEvaluations.filter((e) => e.accepted && !e.hardKnifeCatchBlocked && e.opportunityId).map((e) => e.opportunityId));
  let flashSizing = null;
  if (flashloanSizing) {
    try {
      // only gate-accepted plans reach the sizing source: a rejected plan never costs a lender RPC read
      const sizingPlans = scan.plans.filter((p) => typeof p?.opportunityId === "string" && gateAcceptedIds.has(p.opportunityId));
      const src = typeof flashloanSizing === "function" ? await flashloanSizing({ plans: sizingPlans, nowMs }) : flashloanSizing;
      if (!src || typeof src !== "object") {
        // a configured sizing source that returns nothing vetoes every candidate (never falls back to unsized)
        flashSizing = { schema: DEPEG_SIZING_WIRING_SCHEMA, error: "FLASHLOAN_SIZING_SOURCE_EMPTY", acceptedIds: new Set(), hints: new Map(), evaluations: [] };
        appendEvent(eventsFile, { ts: nowMs, type: "FLASHLOAN_SIZING_ERROR", cycle, error: "FLASHLOAN_SIZING_SOURCE_EMPTY" });
      } else {
        flashSizing = applyDepegFlashloanSizing({ plans: scan.plans, acceptedIds: gateAcceptedIds, sizing: src });
      }
    } catch (e) {
      // fail closed: a broken sizing source vetoes every candidate this cycle
      flashSizing = { schema: DEPEG_SIZING_WIRING_SCHEMA, error: errText(e), acceptedIds: new Set(), hints: new Map(), evaluations: [] };
      appendEvent(eventsFile, { ts: nowMs, type: "FLASHLOAN_SIZING_ERROR", cycle, error: errText(e) });
    }
  }

  let liveExecution = null;
  if (live) {
    try {
      const acceptedIds = flashSizing ? flashSizing.acceptedIds : gateAcceptedIds;
      liveExecution = await live.execute({ plans: scan.plans, acceptedIds, ...(flashSizing ? { flashSizing: flashSizing.hints } : {}) });
    } catch (e) {
      liveExecution = { error: errText(e), planned: 0, broadcast: 0, results: [] };
      appendEvent(eventsFile, { ts: nowMs, type: "LIVE_EXECUTION_ERROR", cycle, error: errText(e) });
    }
  }

  const nextgenRedemptionParArb = {
    schema: NEXTGEN_REDEMPTION_GATE_SCHEMA,
    runnerWired: true,
    // W69 status truth: the effective mode and this cycle's real broadcast count (the gate itself never sends)
    liveArmed: Boolean(live),
    liveBroadcastCapable: live ? true : BROADCAST_CAPABLE,
    broadcastsAttempted: Number.isSafeInteger(liveExecution?.broadcast) ? liveExecution.broadcast : 0,
    verifiedRails: [...VERIFIED_REDEMPTION_RAIL_IDS],
    liveStateAvailable: liveDepegState?.available === true,
    liveStateVerified: liveDepegState?.verified === true,
    evaluatedCount: redemptionEvaluations.length,
    acceptedCount: redemptionEvaluations.filter((e) => e.accepted).length,
    rejectedCount: redemptionEvaluations.filter((e) => !e.accepted).length,
    hardKnifeCatchBlockedCount: redemptionEvaluations.filter((e) => e.hardKnifeCatchBlocked).length,
    evaluations: redemptionEvaluations,
  };

  const scanPlans = Array.isArray(scan.plans) ? scan.plans : [];
  soakMetrics.recordCycle({
    latencyMs: elapsedMs(soakStartNs),
    opportunities: scanPlans.length,
    profit: scanPlans.map((pl) => ({ usdMicro: typeof pl.netProfitUsdMicro === "bigint" ? pl.netProfitUsdMicro : undefined })),
    rpcOk: sample ? null : scan.status === "ERROR" ? false : scan.status === "OK" ? true : null,
    errors: scan.status === "ERROR" ? [`${scan.scanner}_${scan.error ?? "SCAN_FAILED"}`] : [],
  });
  const doc = {
    ...base,
    halted: false,
    haltReason: null,
    breaker: brk,
    scanner: {
      name: scan.scanner,
      status: scan.status,
      error: scan.error ?? null,
      summary: scan.summary,
      byChain: scan.byChain,
      byRegime: scan.byRegime,
      plans: scan.plans,
    },
    nextgenRedemptionParArb,
    ...(flashSizing ? { flashloanSizing: summarizeDepegFlashloanSizing(flashSizing) } : {}),
    alerts,
    ...(live ? { liveExecution, ...live.statusFields() } : {}),
    soakMetrics: soakMetrics.snapshot(),
  };
  atomicWriteFileSync(statusFile, safeJson(doc));
  say(
    `cycle ${cycle} status=${scan.status} evaluated=${scan.results.length} actionable=${scan.plans.length} blocked=${scan.summary?.blocked ?? 0} alerts=${alerts}`,
  );
  return doc;
}

// ---------------------------------------------------------------------------------------------------------------
// W68: PR #709 depeg_flashloan_optimizer wiring (global multi-lender split-route sizing + KEEPERS-B-11 L1 data fee)
// ---------------------------------------------------------------------------------------------------------------

export const DEPEG_SIZING_WIRING_SCHEMA = "apex.stablecoin_depeg_bot.flashloan_sizing_wiring.v1";

function ownEntry(table, key) {
  if (!table || typeof table !== "object" || typeof key !== "string") return undefined;
  if (table instanceof Map) return table.get(key);
  return Object.hasOwn(table, key) ? table[key] : undefined;
}

/**
 * Size each scan plan that carries sizing inputs (`sizing.byOpportunity[opportunityId]` = sizeDepegFlashloan input:
 * lenders + entryVenues/exitVenues (Curve, CLMM, PSM, UniV2) or quote, maxBorrow, gasUnits, baseFeePerGasWei,
 * l1DataFeeWei, tokenDecimals/nativeUsdMicro, ...). requireL1FeeOnL2 is forced on except on a chain whose parent-chain
 * data fee is bought as gas (the signer's IN_GAS model: Arbitrum), where gasUnits already carries it.
 *
 * The L1 data fee here is a SIZING / ranking estimate only: it picks the lender and vetoes a candidate the estimate
 * already shows losing, but it is never taken out of the profit handed to the signer. The shared signer reads the
 * rollup fee itself at signing (l1FeeModelOf) and deducts it once.
 *
 * Vetoes (removed from the accepted set, never reach the signer):
 *   - sizing returns no profitable lender (FLASHLOAN_UNPROFITABLE) or throws (its typed code, e.g.
 *     L2_L1_DATA_FEE_REQUIRED for an OP-Stack rollup without a positive L1 data fee estimate);
 *   - the estimated total tx cost (base gas + bid + L1 data fee) is not covered by the gross profit;
 *   - the sizing chain differs from the scan plan's chain;
 *   - a plan on a chain the signer has no L1 fee model for (L2_L1_DATA_FEE_UNACCOUNTED).
 * Plans without sizing inputs on a chain the signer can price keep their earlier gate decision.
 */
export function applyDepegFlashloanSizing({ plans = [], acceptedIds = new Set(), sizing = {} } = {}) {
  const byOpportunity = sizing?.byOpportunity ?? {};
  const accepted = new Set();
  const hints = new Map();
  const evaluations = [];
  for (const plan of Array.isArray(plans) ? plans : []) {
    const id = typeof plan?.opportunityId === "string" ? plan.opportunityId : null;
    if (!id || !acceptedIds.has(id)) continue;
    const planChainId = Number.isSafeInteger(plan.chainId) ? plan.chainId : null;
    const input = ownEntry(byOpportunity, id);
    if (input === undefined || input === null) {
      if (planChainId === null) {
        evaluations.push({ opportunityId: id, chainId: null, status: "VETOED", reason: "PLAN_CHAIN_UNKNOWN" });
        continue;
      }
      if (!l1FeeModelOf(planChainId)) {
        evaluations.push({ opportunityId: id, chainId: planChainId, status: "VETOED", reason: "L2_L1_DATA_FEE_UNACCOUNTED" });
        continue;
      }
      evaluations.push({ opportunityId: id, chainId: planChainId, status: "NOT_SIZED" });
      accepted.add(id);
      continue;
    }
    if (input.chainId !== undefined && (typeof input.chainId !== "number" || !Number.isSafeInteger(input.chainId) || input.chainId <= 0)) {
      evaluations.push({ opportunityId: id, chainId: planChainId, status: "VETOED", reason: "SIZING_CHAIN_INVALID" });
      continue;
    }
    const chainId = input.chainId ?? planChainId;
    if (chainId === null || chainId === undefined) {
      evaluations.push({ opportunityId: id, chainId: null, status: "VETOED", reason: "PLAN_CHAIN_UNKNOWN" });
      continue;
    }
    if (planChainId !== null && chainId !== planChainId) {
      evaluations.push({ opportunityId: id, chainId: planChainId, status: "VETOED", reason: "SIZING_CHAIN_MISMATCH" });
      continue;
    }
    if (!l1FeeModelOf(chainId)) {
      evaluations.push({ opportunityId: id, chainId, status: "VETOED", reason: "L2_L1_DATA_FEE_UNACCOUNTED" });
      continue;
    }
    const lenderLiquidity = input.lenderLiquidity ? { lenderLiquidity: input.lenderLiquidity } : {};
    if (typeof input.vetoReason === "string") {
      // the production source could not price this plan's lenders (no liquidity, chain mismatch, unreadable fee, ...)
      evaluations.push({ opportunityId: id, chainId, status: "VETOED", reason: input.vetoReason.slice(0, 120), ...lenderLiquidity });
      continue;
    }
    const requireL1FeeOnL2 = l1FeeModelOf(chainId) !== "IN_GAS";
    let sized;
    let acct;
    try {
      sized = sizeDepegFlashloan({ ...input, chainId, requireL1FeeOnL2 });
      if (sized) {
        acct = computeDepegGasAccounting({
          chainId: sized.chainId,
          gasUnits: sized.gasUnits,
          baseFeePerGasWei: sized.baseFeePerGasWei,
          l1DataFeeWei: sized.l1DataFeeWei,
          priorityBidWei: sized.priorityBidWei,
          requireL1FeeOnL2,
        });
      }
    } catch (err) {
      evaluations.push({ opportunityId: id, chainId, status: "VETOED", reason: String(err?.code || "SIZING_ERROR"), detail: errText(err).slice(0, 160) });
      continue;
    }
    if (!sized) {
      evaluations.push({ opportunityId: id, chainId, status: "VETOED", reason: "FLASHLOAN_UNPROFITABLE", ...lenderLiquidity });
      continue;
    }
    const netAfterAllWei = sized.grossProfitWei - acct.totalTxCostWei;
    if (netAfterAllWei <= 0n || sized.netProfitAfterBidWei <= 0n) {
      evaluations.push({ opportunityId: id, chainId, status: "VETOED", reason: "NET_AFTER_TOTAL_TX_COST_NON_POSITIVE", netAfterAllWei });
      continue;
    }
    accepted.add(id);
    hints.set(id, {
      chainId: acct.chainId,
      lenderId: sized.lenderId,
      borrowAmount: sized.borrowAmount,
      priorityFeeHintWei: sized.priorityFeePerGasWei,
      // gross: the signer takes out L2 execution gas AND its own rollup fee read once (the estimate is never deducted)
      maxExpectedProfitWei: sized.grossProfitWei,
    });
    evaluations.push({
      opportunityId: id,
      chainId: acct.chainId,
      status: "SIZED",
      lenderId: sized.lenderId,
      borrowAmount: sized.borrowAmount,
      grossProfitWei: sized.grossProfitWei,
      isL2Rollup: acct.isL2Rollup,
      l1DataFeeWei: acct.l1DataFeeWei,
      totalTxCostWei: acct.totalTxCostWei,
      priorityBidWei: sized.priorityBidWei,
      netProfitAfterBidWei: sized.netProfitAfterBidWei,
      usedEntryVenues: sized.splitRoute?.entry?.usedVenueCount ?? null,
      evaluatedLenders: sized.evaluatedLenders,
      ...lenderLiquidity,
    });
  }
  return { schema: DEPEG_SIZING_WIRING_SCHEMA, optimizerSchema: DEPEG_OPTIMIZER_SCHEMA, acceptedIds: accepted, hints, evaluations };
}

/** Status view of a sizing pass (Sets/Maps flattened). */
export function summarizeDepegFlashloanSizing(fs_) {
  if (!fs_) return null;
  const evaluations = Array.isArray(fs_.evaluations) ? fs_.evaluations : [];
  return {
    schema: fs_.schema,
    ...(fs_.optimizerSchema ? { optimizerSchema: fs_.optimizerSchema } : {}),
    ...(fs_.error ? { error: fs_.error } : {}),
    acceptedIds: [...(fs_.acceptedIds ?? [])],
    sizedCount: evaluations.filter((e) => e.status === "SIZED").length,
    vetoedCount: evaluations.filter((e) => e.status === "VETOED").length,
    evaluations,
  };
}

/**
 * Armed: a FLASH_STEPS route whose amount is FROM_PLAN borrows the exact sized amount (raw units / flashUsdMicroToRaw,
 * floor: never borrows more than sized). Plans without a usable scale keep the scanner amount.
 */
export function applyDepegSizedBorrow(plans, hints, routes) {
  return (Array.isArray(plans) ? plans : []).map((p) => {
    const h = hints?.get?.(p?.opportunityId);
    const route = routes?.get?.(String(p?.opportunityId ?? "").toLowerCase());
    if (!h || !route || route.path !== "FLASH_STEPS" || route.flash?.amount !== "FROM_PLAN") return p;
    const scale = parseFlashUsdMicroToRaw(route.flashUsdMicroToRaw);
    if (scale === null) return p;
    return { ...p, optimalFlashUsdMicro: h.borrowAmount / scale };
  });
}

/** Armed: attach the optimizer's per-gas bid as the signer hint and cap the profit it judges (never overstated). */
export function applyDepegSizingHints(builtPlans, hints) {
  return (Array.isArray(builtPlans) ? builtPlans : []).map((bp) => {
    const oid = String(bp?.id ?? "").startsWith("stable_depeg:") ? String(bp.id).slice("stable_depeg:".length) : null;
    const h = oid !== null ? hints?.get?.(oid) : undefined;
    if (!h) return bp;
    const prior = typeof bp.expectedProfitWei === "bigint" ? bp.expectedProfitWei : null;
    return {
      ...bp,
      priorityFeeHintWei: h.priorityFeeHintWei,
      expectedProfitWei: prior !== null && prior < h.maxExpectedProfitWei ? prior : h.maxExpectedProfitWei,
    };
  });
}

/**
 * The rollup L1 data fee is charged by the shared signer, never here (fleet rule, PR #742). At signing the signer looks
 * the chain up in its own fee table (l1FeeModelOf: L1 / IN_GAS / OP), reads the OP-Stack GasPriceOracle
 * (getL1FeeUpperBound + getOperatorFee) itself, deducts that fee once from the probed profit, keeps it inside the
 * per-transaction cost cap and refuses L1_FEE_UNAVAILABLE when it has no model or the read fails. This gate only
 * refuses, before the signer, a plan the signer could never price: a chain id that is not a positive safe integer
 * (CHAIN_ID_INVALID) or a chain with no signer fee model (L2_L1_DATA_FEE_UNACCOUNTED). Plans pass through unchanged.
 */
export function gateDepegSignerFeeModels(builtPlans) {
  const plans = [];
  const skipped = [];
  for (const bp of Array.isArray(builtPlans) ? builtPlans : []) {
    const cid = bp?.chainId;
    if (!Number.isSafeInteger(cid) || cid <= 0) {
      skipped.push({ id: bp?.id ?? null, reason: "CHAIN_ID_INVALID: plan chain id is not a positive safe integer" });
    } else if (!l1FeeModelOf(cid)) {
      skipped.push({ id: bp.id, reason: `L2_L1_DATA_FEE_UNACCOUNTED: the signer has no L1 data fee model for chain ${cid}` });
    } else {
      plans.push(bp);
    }
  }
  return { plans, skipped };
}

/** P2-3: a route whose chain differs from its scan plan's chain never binds. */
export function reconcileDepegRouteChains(plans, acceptedIds, routes) {
  const out = new Set(acceptedIds ?? []);
  const skipped = [];
  for (const p of Array.isArray(plans) ? plans : []) {
    const id = p?.opportunityId;
    if (!id || !out.has(id)) continue;
    const route = routes?.get?.(String(id).toLowerCase());
    if (!route || !Number.isSafeInteger(p.chainId)) continue;
    if (Number(route.chainId) !== p.chainId) {
      out.delete(id);
      skipped.push({ id: `stable_depeg:${id}`, reason: `ROUTE_CHAIN_MISMATCH: route ${String(route.chainId).slice(0, 12)} != plan ${p.chainId}` });
    }
  }
  return { acceptedIds: out, skipped };
}

/**
 * P1-5: a sized opportunity binds only to a route that executes what was sized: same chain, a FLASH_STEPS route (a
 * BATCH_STEPS route cannot carry the sized flash loan), the sized lender, and either a FROM_PLAN amount or a fixed
 * amount equal to the sized borrow. W69: when the sized lender differs from the route's flash leg, the leg is RE-BOUND
 * to the route's declared form for that lender (rebindDepegRouteFlash); SIZING_LENDER_MISMATCH only when the route has
 * no executable form for it, SIZING_LENDER_NOT_EXECUTABLE for SKY_FLASH / unknown lenders. Returns the cycle's routes
 * (re-bound entries replaced) for binding.
 */
export function reconcileDepegSizingWithRoutes(plans, acceptedIds, hints, routes) {
  const out = new Set(acceptedIds ?? []);
  const skipped = [];
  const bound = new Map(routes ?? []);
  const rebound = [];
  const veto = (id, reason) => {
    out.delete(id);
    skipped.push({ id: `stable_depeg:${id}`, reason });
  };
  for (const p of Array.isArray(plans) ? plans : []) {
    const id = p?.opportunityId;
    if (!id || !out.has(id)) continue;
    const h = hints?.get?.(id);
    const route = routes?.get?.(String(id).toLowerCase());
    if (!h || !route) continue;
    if (Number(route.chainId) !== h.chainId) {
      veto(id, "SIZING_ROUTE_CHAIN_MISMATCH");
      continue;
    }
    if (route.path !== "FLASH_STEPS") {
      veto(id, "SIZING_ROUTE_NOT_FLASH");
      continue;
    }
    const rb = rebindDepegRouteFlash(route, h.lenderId);
    if (!rb.route) {
      veto(id, rb.reason);
      continue;
    }
    const amt = route.flash?.amount;
    if (amt !== "FROM_PLAN") {
      let fixed = null;
      try {
        fixed = typeof amt === "bigint" ? amt : /^\d{1,78}$/.test(String(amt ?? "")) ? BigInt(String(amt)) : null;
      } catch {
        fixed = null;
      }
      if (fixed !== h.borrowAmount) {
        veto(id, "SIZING_AMOUNT_MISMATCH");
        continue;
      }
    } else {
      const scale = parseFlashUsdMicroToRaw(route.flashUsdMicroToRaw);
      if (scale === null || h.borrowAmount / scale <= 0n) {
        veto(id, "SIZING_FROM_PLAN_UNSCALABLE");
        continue;
      }
    }
    if (rb.rebound) {
      bound.set(String(id).toLowerCase(), rb.route);
      rebound.push({ id: `stable_depeg:${id}`, lenderId: h.lenderId, from: String(route.flash?.kind).slice(0, 24) });
    }
  }
  return { acceptedIds: out, skipped, routes: bound, rebound };
}

// ---------------------------------------------------------------------------------------------------------------
// Wave 27 PR 8: Multi-Hop Curve StableSwap-NG + Solvent PSM Beam Route Search with BoundedDecodeCache
// ---------------------------------------------------------------------------------------------------------------

function decodeCurveRawStateBytes(rawBytes) {
  const parsed = JSON.parse(Buffer.from(rawBytes).toString("utf8"));
  if (!parsed || !Array.isArray(parsed.xp)) {
    throw new SafetyError("INVALID_CURVE_STATE", "Curve raw state payload must contain xp array");
  }
  return {
    xp: parsed.xp.map((v, k) => toStrictBigInt(v, `curve.xp[${k}]`, { min: 1n })),
    amp: toStrictBigInt(parsed.amp, "curve.amp", { min: 100n }),
    fee1e10: toStrictBigInt(parsed.fee1e10 ?? 1_000_000n, "curve.fee1e10", { min: 0n }),
    offpegFeeMultiplier: toStrictBigInt(parsed.offpegFeeMultiplier ?? 0n, "curve.offpegFeeMultiplier", { min: 0n }),
  };
}

function resolveCurveState(hop, decodeCache) {
  const poolId = hop.poolId ?? hop.pool?.id ?? hop.id ?? "curve";
  if (hop.rawStateBytes instanceof Uint8Array) {
    const decoderKey = `curve_ng:${poolId}`;
    return decodeCache.decode(hop.rawStateBytes, decoderKey, () => {
      const base = typeof hop.decodeState === "function"
        ? hop.decodeState(hop.rawStateBytes)
        : decodeCurveRawStateBytes(hop.rawStateBytes);
      const xp = base.xp.map((v, k) => toStrictBigInt(v, `curve.xp[${k}]`, { min: 1n }));
      const amp = toStrictBigInt(base.amp, "curve.amp", { min: 100n });
      const fee1e10 = toStrictBigInt(base.fee1e10 ?? 1_000_000n, "curve.fee1e10", { min: 0n });
      const offpegFeeMultiplier = toStrictBigInt(base.offpegFeeMultiplier ?? 0n, "curve.offpegFeeMultiplier", { min: 0n });
      const D = computeD(xp, amp);
      return { xp, amp, fee1e10, offpegFeeMultiplier, D };
    });
  }
  if (!Array.isArray(hop.xp)) {
    throw new SafetyError("INVALID_CURVE_STATE", `Curve hop ${poolId} requires rawStateBytes or xp array`);
  }
  const xp = hop.xp.map((v, k) => toStrictBigInt(v, `curve.xp[${k}]`, { min: 1n }));
  const amp = toStrictBigInt(hop.amp, "curve.amp", { min: 100n });
  const fee1e10 = toStrictBigInt(hop.fee1e10 ?? 1_000_000n, "curve.fee1e10", { min: 0n });
  const offpegFeeMultiplier = toStrictBigInt(hop.offpegFeeMultiplier ?? 0n, "curve.offpegFeeMultiplier", { min: 0n });
  const D = hop.D !== undefined && hop.D !== null ? toStrictBigInt(hop.D, "curve.D", { min: 1n }) : computeD(xp, amp);
  return { xp, amp, fee1e10, offpegFeeMultiplier, D };
}

function psmEffectiveCapWad(hop) {
  const direction = hop.psmDirection ?? "REDEEM_GEM";
  if (direction === "MINT_STABLE") {
    return toStrictBigInt(hop.mintCapRemainingWad ?? hop.capWad ?? 0n, "psm.mintCapRemainingWad", { min: 0n });
  }
  const reserve = toStrictBigInt(hop.reserveAvailableWad ?? hop.liquidity ?? 0n, "psm.reserveAvailableWad", { min: 0n });
  const redeemCap = hop.redeemCapRemainingWad !== undefined && hop.redeemCapRemainingWad !== null
    ? toStrictBigInt(hop.redeemCapRemainingWad, "psm.redeemCapRemainingWad", { min: 0n })
    : reserve;
  return reserve < redeemCap ? reserve : redeemCap;
}

function stableHopLiquidityWad(hop, decodeCache) {
  const kind = String(hop.kind ?? hop.venue ?? "").toLowerCase();
  if (kind === "psm") {
    return psmEffectiveCapWad(hop);
  }
  if (kind === "curve_stableswap_ng" || kind === "curve") {
    const state = resolveCurveState(hop, decodeCache);
    const idxIn = hop.idxIn ?? 0;
    const idxOut = hop.idxOut ?? 1;
    const a = state.xp[idxIn] ?? 0n;
    const b = state.xp[idxOut] ?? 0n;
    return a < b ? a : b;
  }
  return toStrictBigInt(hop.activeLiquidityWad ?? hop.liquidity ?? hop.pool?.liquidity ?? 0n, "hop.liquidity", { min: 0n });
}

function screenStableDepegHop(hop, { stressThresholds, decodeCache, blockedLegs }) {
  const poolId = hop?.poolId ?? hop?.pool?.id ?? hop?.id ?? "unknown";
  const kind = String(hop?.kind ?? hop?.venue ?? "").toLowerCase();
  const block = (reason, extra = {}) => {
    blockedLegs.push({ poolId, kind, reason, ...extra });
    return { ok: false, reason };
  };

  // Absolute fail-closed solvency & pause/freeze guards
  if (hop.insolvent === true || hop.solvent === false) {
    return block("INSOLVENT_LEG_BLOCKED");
  }
  if (hop.frozen === true || hop.seized === true || hop.paused === true) {
    return block("FROZEN_OR_SEIZED_LEG_BLOCKED");
  }
  if (hop.backingRatioBps !== undefined && hop.backingRatioBps !== null) {
    const ratio = toStrictBigInt(hop.backingRatioBps, "backingRatioBps", { min: 0n });
    if (ratio < MC_BPS) {
      return block("UNDERCOLLATERALIZED_BACKING_BLOCKED", { backingRatioBps: ratio });
    }
  }
  if (hop.collateralRatioBps !== undefined && hop.collateralRatioBps !== null) {
    const ratio = toStrictBigInt(hop.collateralRatioBps, "collateralRatioBps", { min: 0n });
    if (ratio < MC_BPS) {
      return block("UNDERCOLLATERALIZED_COLLATERAL_BLOCKED", { collateralRatioBps: ratio });
    }
  }

  const depegCandidates = [];
  if (hop.oraclePriceWad !== undefined && hop.oraclePriceWad !== null) {
    depegCandidates.push(computeDepegBp(toStrictBigInt(hop.oraclePriceWad, "oraclePriceWad", { min: 1n })));
  }
  if (hop.pegPriceWad !== undefined && hop.pegPriceWad !== null) {
    depegCandidates.push(computeDepegBp(toStrictBigInt(hop.pegPriceWad, "pegPriceWad", { min: 1n })));
  }

  if (kind === "psm") {
    // Solvent redemption invariant: PSM must be explicitly solvent (not false), unfrozen, and have > 0 reserve cap
    let cap;
    try {
      cap = psmEffectiveCapWad(hop);
    } catch {
      return block("PSM_INVALID_CAP");
    }
    if (cap <= 0n) {
      return block("PSM_RESERVE_OR_CAP_EXHAUSTED");
    }
    const feeBps = toStrictBigInt(
      (hop.psmDirection ?? "REDEEM_GEM") === "MINT_STABLE" ? (hop.tinBps ?? hop.feeBps ?? 0n) : (hop.toutBps ?? hop.feeBps ?? 0n),
      "psm.feeBps",
      { min: 0n, max: MC_BPS - 1n },
    );
    if (feeBps >= MC_BPS) return block("PSM_INVALID_FEE");
  } else if (kind === "curve_stableswap_ng" || kind === "curve") {
    try {
      const state = resolveCurveState(hop, decodeCache);
      const idxIn = hop.idxIn ?? 0;
      const idxOut = hop.idxOut ?? 1;
      const spotWad = getSpotPriceWad(idxIn, idxOut, state.xp, state.amp, { D: state.D });
      if (spotWad <= 0n) return block("CURVE_ZERO_SPOT");
      depegCandidates.push(computeDepegBp(spotWad));
    } catch {
      return block("CURVE_STATE_DECODE_FAILED");
    }
  } else if (kind === "clmm_1bp") {
    try {
      const px = toStrictBigInt(hop.price0In1Wad ?? hop.priceWad, "clmm.price0In1Wad", { min: 1n });
      depegCandidates.push(computeDepegBp(px));
    } catch {
      return block("CLMM_INVALID_PRICE");
    }
  } else if (typeof hop.quote !== "function") {
    return block("UNSUPPORTED_STABLE_LEG_KIND");
  }

  for (const dp of depegCandidates) {
    const stress = classifyDepegStress(dp, stressThresholds);
    if (stress.blocked) {
      return block("BROKEN_PEG_BLOCKED", { depegBp: dp, regime: stress.regime });
    }
  }

  return { ok: true };
}

function quoteStableDepegHop(hop, amountInWad, decodeCache, curveQuoteHook = null) {
  if (hop.maxInputWad !== undefined && hop.maxInputWad !== null) {
    const maxIn = toStrictBigInt(hop.maxInputWad, "hop.maxInputWad", { min: 1n });
    if (amountInWad > maxIn) return null;
  }
  const kind = String(hop.kind ?? hop.venue ?? "").toLowerCase();
  if (kind === "curve_stableswap_ng" || kind === "curve") {
    const state = resolveCurveState(hop, decodeCache);
    const idxIn = hop.idxIn ?? 0;
    const idxOut = hop.idxOut ?? 1;
    const detail =
      curveQuoteHook && typeof curveQuoteHook.quote === "function"
        ? curveQuoteHook.quote({
            idxIn,
            idxOut,
            dx: amountInWad,
            xp: state.xp,
            amp: state.amp,
            fee1e10: state.fee1e10,
            offpegFeeMultiplier: state.offpegFeeMultiplier,
            D: state.D,
          })
        : getDyDetailed(
            idxIn,
            idxOut,
            amountInWad,
            state.xp,
            state.amp,
            state.fee1e10,
            state.offpegFeeMultiplier,
            { D: state.D },
          );
    return detail.dy > 0n ? detail.dy : null;
  }
  if (kind === "psm") {
    const direction = hop.psmDirection ?? "REDEEM_GEM";
    const capWad = psmEffectiveCapWad(hop);
    if (capWad <= 0n) return null;
    if (direction === "MINT_STABLE") {
      if (amountInWad > capWad) return null;
      const tinBps = toStrictBigInt(hop.tinBps ?? hop.feeBps ?? 0n, "psm.tinBps", { min: 0n, max: MC_BPS - 1n });
      const { amountOutWad } = computePsmOutWad({ amountInWad, feeBps: tinBps });
      return amountOutWad > 0n ? amountOutWad : null;
    }
    const toutBps = toStrictBigInt(hop.toutBps ?? hop.feeBps ?? 0n, "psm.toutBps", { min: 0n, max: MC_BPS - 1n });
    const { amountOutWad } = computePsmOutWad({ amountInWad, feeBps: toutBps });
    // Solvent-redemption-only hard cap: never quote redemption exceeding solvent PSM reserves
    if (amountOutWad <= 0n || amountOutWad > capWad) return null;
    return amountOutWad;
  }
  if (kind === "clmm_1bp") {
    const out = clmmSwapOutWad({
      amountInWad,
      price0In1Wad: toStrictBigInt(hop.price0In1Wad ?? hop.priceWad, "clmm.price0In1Wad", { min: 1n }),
      activeLiquidityWad: toStrictBigInt(hop.activeLiquidityWad, "clmm.activeLiquidityWad", { min: 1n }),
      feePips: toStrictBigInt(hop.feePips ?? 100n, "clmm.feePips", { min: 0n, max: 999_999n }),
      zeroForOne: hop.zeroForOne !== false,
    });
    return out > 0n ? out : null;
  }
  if (typeof hop.quote === "function") {
    return hop.quote(amountInWad);
  }
  return null;
}

/**
 * Multi-hop stablecoin depeg route search across Curve StableSwap-NG pools, 1bp CLMM pools,
 * and solvent Protocol PSM redemption legs using `searchLiquidityAwareRoute` + `BoundedDecodeCache`.
 *
 * Strictly preserves:
 *   - `STABLE_DEPEG_LIVE_ARMED=0` fail-closed disarmed guard
 *   - Solvent-redemption-only invariant (blocks insolvent, undercollateralized, frozen, seized,
 *     reserve-exhausted, and broken-peg `> hardDepegCircuitBreakerBp` legs fail-closed)
 *   - Strict distinct-pool-ID enforcement and exact `BigInt` slippage haircuts
 */
export function searchMultiHopStableDepegRoutes({
  optionsByHop,
  inputWad,
  decodeCache = new BoundedDecodeCache(),
  quoteCache = null,
  curveQuoteHook = null,
  nativeAddon = null,
  freshnessState = "fresh",
  beamWidth = 4,
  slippageBps = 2n,
  flashLoanFeeBps = 0n,
  gasCostWad = 0n,
  minNetProfitWad = 1n,
  stressThresholds = DEFAULT_STRESS_THRESHOLDS,
  requireClosedCycle = true,
  requireSolventPsmLeg = false,
  env = process.env,
} = {}) {
  assertDisarmed(env);
  const activeCurveHook = curveQuoteHook ?? (nativeAddon ? createCurveStableswapQuoteHook({ nativeAddon, env }) : null);

  const amountIn = toStrictBigInt(inputWad, "inputWad", { min: 1n });
  const flashBps = toStrictBigInt(flashLoanFeeBps, "flashLoanFeeBps", { min: 0n, max: MC_BPS - 1n });
  const gasWad = toStrictBigInt(gasCostWad, "gasCostWad", { min: 0n });
  const minNet = toStrictBigInt(minNetProfitWad, "minNetProfitWad", { min: 1n });
  const blockedLegs = [];
  const beamStats = newBeamSearchStats();

  // Attach exact resolved liquidity (decoding raw Curve bytes through BoundedDecodeCache)
  const enrichedOptions = (optionsByHop ?? []).map((leg) =>
    Array.isArray(leg)
      ? leg.map((hop) => {
          if (!hop || typeof hop !== "object") return hop;
          let liq = 0n;
          try {
            liq = stableHopLiquidityWad(hop, decodeCache);
          } catch {
            liq = 0n;
          }
          return { ...hop, liquidity: liq };
        })
      : leg,
  );

  const filterHop = (hop) => screenStableDepegHop(hop, { stressThresholds, decodeCache, blockedLegs });

  const quoter = (hop, amt) => {
    const compute = () => quoteStableDepegHop(hop, amt, decodeCache, activeCurveHook);
    if (quoteCache instanceof ExactHopQuoteCache && (Array.isArray(hop.dependencies) || hop.dataSha256 || hop.stateHash)) {
      const pid = hop.poolId ?? hop.pool?.id ?? hop.id;
      const deps = Array.isArray(hop.dependencies)
        ? hop.dependencies
        : [{ address: pid, dataSha256: hop.dataSha256, stateHash: hop.stateHash, owner: hop.kind ?? hop.venue }];
      const dir = hop.direction || `${hop.tokenIn ?? hop.from ?? "IN"}->${hop.tokenOut ?? hop.to ?? "OUT"}`;
      return quoteCache.getOrCompute(
        { hopId: pid, direction: dir, amountIn: amt, dependencies: deps, freshnessState },
        compute,
      ).value;
    }
    return compute();
  };

  let route = searchLiquidityAwareRoute(enrichedOptions, amountIn, quoter, {
    beamWidth,
    slippageBps,
    requireClosedCycle,
    filterHop,
    stats: beamStats,
  });

  if (route && requireSolventPsmLeg) {
    const hasSolventPsm = route.hops.some(
      (h) => String(h.kind ?? h.venue ?? "").toLowerCase() === "psm" && h.solvent !== false && !h.insolvent && !h.frozen && !h.seized,
    );
    if (!hasSolventPsm) {
      route = null;
    }
  }

  let prescreen = null;
  if (route && route.hops.length >= 2 && route.hops.length <= 4) {
    const prescreenHops = [];
    let okForPrescreen = true;
    for (const h of route.hops) {
      const kind = String(h.kind ?? h.venue ?? "").toLowerCase();
      if (kind === "curve_stableswap_ng" || kind === "curve") {
        const st = resolveCurveState(h, decodeCache);
        const spot = getSpotPriceWad(h.idxIn ?? 0, h.idxOut ?? 1, st.xp, st.amp, { D: st.D });
        prescreenHops.push({ poolId: h.poolId ?? h.id, tokenIn: h.tokenIn ?? h.from, tokenOut: h.tokenOut ?? h.to, spotPriceWad: spot, fee1e10: st.fee1e10 });
      } else if (kind === "psm") {
        const feeBps = (h.psmDirection ?? "REDEEM_GEM") === "MINT_STABLE" ? (h.tinBps ?? h.feeBps ?? 0n) : (h.toutBps ?? h.feeBps ?? 0n);
        prescreenHops.push({ poolId: h.poolId ?? h.id, tokenIn: h.tokenIn ?? h.from, tokenOut: h.tokenOut ?? h.to, spotPriceWad: MC_WAD, feeBps });
      } else if (kind === "clmm_1bp") {
        const px = toStrictBigInt(h.price0In1Wad ?? h.priceWad, "price", { min: 1n });
        const spot = h.zeroForOne !== false ? px : (MC_WAD * MC_WAD) / px;
        prescreenHops.push({ poolId: h.poolId ?? h.id, tokenIn: h.tokenIn ?? h.from, tokenOut: h.tokenOut ?? h.to, spotPriceWad: spot, feePpm: h.feePips ?? 100n });
      } else {
        okForPrescreen = false;
        break;
      }
    }
    if (okForPrescreen) {
      prescreen = feeAdjustedCyclePrescreen(prescreenHops, {
        minHops: 2,
        maxHops: 4,
        flashFeeBps: flashBps,
        requireDistinctPools: true,
        requireClosedCycle,
      });
    }
  }

  const flashFee = flashBps > 0n ? (amountIn * flashBps + MC_BPS - 1n) / MC_BPS : 0n;
  const expectedOutWad = route ? route.expectedOut : 0n;
  const grossProfitWad = route ? expectedOutWad - amountIn - flashFee : 0n;
  const netProfitWad = route ? grossProfitWad - gasWad : 0n;
  const profitable = route !== null && netProfitWad >= minNet;

  return {
    dryRunOnly: true,
    liveArmed: false,
    broadcastCapable: BROADCAST_CAPABLE,
    solventRedemptionEnforced: true,
    profitable,
    inputWad: amountIn,
    expectedOutWad,
    flashFeeWad: flashFee,
    gasCostWad: gasWad,
    grossProfitWad,
    netProfitWad,
    route,
    poolIds: route ? route.poolIds : [],
    venues: route ? route.hops.map((h) => String(h.kind ?? h.venue ?? "custom").toLowerCase()) : [],
    blockedLegs,
    prescreen,
    decodeCacheStats: decodeCache.stats(),
    quoteCacheStats: quoteCache instanceof ExactHopQuoteCache ? quoteCache.stats() : null,
    curveQuoteEngineStats: activeCurveHook && typeof activeCurveHook.stats === "function" ? activeCurveHook.stats() : null,
    beamStats,
  };
}

/**
 * The signer's breaker bridge. KEEPERS-B-8: a revert on an L2 rollup in sequencer / public mode is charged to the
 * breaker's cost lane (rolling USD cap + higher count, auto-clearing, paged); Ethereum mainnet relay routes and every
 * other chain keep the strict 3-revert latching HALT.
 */
export function signerBreakerBridge({ breaker, armedConfig, nativeUsdFor }) {
  return {
    check: () => {
      const b = breaker.status();
      return { ok: !b.tripped, reason: b.tripped ? `BREAKER: ${(b.reasons ?? []).join(",")}` : null };
    },
    recordRevert: ({ chainId, gasCostWei }) => {
      const usdMicro = nativeUsdFor(chainId) ?? 5_000_000_000n;
      const lane = revertLaneFor(chainId, armedConfig?.chains?.get(chainId)?.submitMode);
      return breaker.recordRevert({ gasUsdMicro: weiToUsdUnits(gasCostWei, usdMicro, 6), lane });
    },
    // P1-2: a fill clears only its own lane (an L2 fill never resets the mainnet strict 3-revert count).
    recordSuccess: ({ chainId } = {}) => breaker.recordSuccess({ lane: revertLaneFor(chainId, armedConfig?.chains?.get(chainId)?.submitMode) }),
  };
}

/** KEEPERS-B-8 / P1-4: the L2 cooldown pager; the event keeps type BREAKER_L2_ALERT and carries the breaker's alertType. */
export function breakerAlertHandler({ stateDir, now = () => Date.now(), say = () => {} }) {
  return (a) => {
    appendEvent(path.join(stateDir, "events.jsonl"), { ts: now(), ...a, alertType: a.type, type: "BREAKER_L2_ALERT" });
    say(`PAGE ${a.type} reasons=${a.reasons.join(",")} rolling_usd_micro=${a.rollingRevertGasUsdMicro} cooldowns_24h=${a.l2CooldownsToday}`);
  };
}

/**
 * The signer head of `chainId` for signerHeadGate: keepers_evm readMaxSignerHead (Multicall3 chain id + block number on
 * every signer URL), except on a chain whose Multicall3 block.number is the parent chain's (Arbitrum: readMaxSignerHead
 * refuses it), where it is the highest latest-block number of the chain-bound probes. A high claim there only makes the
 * drift window stricter; the plan's block is still proven by (number, hash) on 2 distinct providers.
 */
export async function readDepegSignerHead(probes, chainId) {
  if (MULTICALL3_ATTESTATION_EXCEPTIONS.get(BigInt(chainId))?.blockNumber !== "PARENT_CHAIN") return readMaxSignerHead(probes, chainId);
  const got = await Promise.allSettled((Array.isArray(probes) ? probes : []).map((p) => p.call("eth_getBlockByNumber", ["latest", false])));
  let head = null;
  for (const g of got) {
    const q = g.status === "fulfilled" ? g.value?.number : null;
    const n = typeof q === "string" && /^0x[0-9a-fA-F]{1,16}$/.test(q) ? BigInt(q) : null;
    if (n !== null && (head === null || n > head)) head = n;
  }
  if (head === null) throw Object.assign(new Error(`SCAN_SIGNER_HEAD_UNREADABLE: chain ${chainId}: no read URL answered a latest block number`), { code: "SCAN_SIGNER_HEAD_UNREADABLE" });
  return head;
}

/** The env list each scanned chain's URLs come from (buildConfig). */
const SCAN_URL_ENV = Object.freeze({
  ethereum: "STABLE_DEPEG_ETH_RPC_URLS", hyperevm: "STABLE_DEPEG_HYPEREVM_RPC_URLS", avalanche: "STABLE_DEPEG_AVAX_RPC_URLS", xlayer: "STABLE_DEPEG_XLAYER_RPC_URLS",
  base: "STABLE_DEPEG_BASE_RPC_URLS", plasma: "STABLE_DEPEG_PLASMA_RPC_URLS", arbitrum: "STABLE_DEPEG_ARBITRUM_RPC_URLS",
});

/**
 * W69 attack matrix (keepers_evm armedChainScanHostProblems, #774): every armed chain this process scans needs scan URLs
 * on at least two DISTINCT providers (rpcProviderKey: two subdomains of one provider are one), so its pool and lender
 * reads are always a >= 2-provider quorum (pinQuorumScan). An empty scan list is 0 hosts and refused like one host
 * (W69 review round 2: it was skipped). `cfg.chainRpcUrls`: depegChainRpcUrls(env), read before any file or network
 * I/O. Returns the problems (empty: none).
 */
export function depegArmedScanHostProblems(armedConfig, cfg) {
  const problems = [];
  for (const c of armedConfig?.chains instanceof Map ? armedConfig.chains.values() : []) {
    const name = Object.keys(SUPPORTED_CHAINS).find((n) => SUPPORTED_CHAINS[n].chainId === Number(c?.chainId));
    const urls = name ? cfg?.chainRpcUrls?.[name] ?? [] : [];
    const hosts = new Set(urls.map((u) => rpcProviderKey(u)).filter(Boolean));
    if (hosts.size < 2) problems.push(`ARMED_CHAIN_NEEDS_TWO_SCAN_RPC_HOSTS: chain ${c?.chainId}: ${hosts.size} distinct scan RPC host(s); set ${SCAN_URL_ENV[name] ?? "its scan RPC list"} to at least two providers`);
  }
  return problems;
}

/**
 * The armed scan-host problems decidable from the process environment alone, before any file is read: only for a run
 * that the raw env already arms, and only for chains whose every scan-URL key is already set in that env (an unset key
 * could still come from .env, so it is left to the full check after loading it). Never throws: anything undecidable
 * here is decided by the full preflight.
 */
function earlyArmedScanHostProblems(rawEnv, argv) {
  // W69 review round 3 (Codex @ 1462e198): decide early ONLY when every key that decides the answer is already set in
  // the process env (loadEnvFile only fills UNSET keys, so .env cannot change it): the arming flag, the armed chain list
  // (STABLE_DEPEG_LIVE_CHAIN_IDS), and each armed chain's scan URL key(s) as depegChainRpcUrls reads them. If any is
  // unset, .env may still supply it (e.g. a different chain list), so the full check after loading .env decides.
  try {
    const args = parseArgs(argv);
    const spec = depegLiveSpec(rawEnv);
    if (rawEnv[spec.armedKey] === undefined || rawEnv.STABLE_DEPEG_LIVE_CHAIN_IDS === undefined) return [];
    const arming = resolveLiveArming(rawEnv, spec, { sampleMode: args.offlineSample });
    if (!arming.armed) return [];
    for (const c of arming.config?.chains instanceof Map ? arming.config.chains.values() : []) {
      const name = Object.keys(SUPPORTED_CHAINS).find((n) => SUPPORTED_CHAINS[n].chainId === Number(c?.chainId));
      if (!name) return [];
      const own = SCAN_URL_ENV[name];
      if (rawEnv[own] === undefined) return [];
      // ethereum falls back to STABLE_DEPEG_RPC_URLS when its own list is empty
      if (name === "ethereum" && splitList(rawEnv[own] || "").length === 0 && rawEnv.STABLE_DEPEG_RPC_URLS === undefined) return [];
    }
    return depegArmedScanHostProblems(arming.config, { chainRpcUrls: depegChainRpcUrls(rawEnv) });
  } catch {
    return [];
  }
}

/**
 * CLI entry point. Exit codes:
 *   0 = OK
 *   1 = internal runtime error
 *   2 = refused (STABLE_DEPEG_LIVE_ARMED !== "0", invalid config, bad CLI args)
 *   3 = HALT file present or circuit breaker tripped (under --once)
 */
/**
 * Open the armed live session of stablecoin_depeg_bot (after resolveLiveArming passed). Routes are parsed before any
 * key is read; reverted live transactions charge this bot's circuit breaker.
 */
export async function openDepegLive({ env, cfg, armedConfig, breaker, deps = {}, now = () => Date.now() }) {
  const routes = loadDepegRoutes(env);
  const nativeUsdMicro = nativeUsdMicroFromEnv(env, "STABLE_DEPEG", null);
  const nativeUsdByChain = new Map([...armedConfig.chains.keys()].map((cid) => [cid, nativeUsdMicroForChain(env, "STABLE_DEPEG", cid, null)]));
  const nativeUsdFor = (cid) => (nativeUsdByChain.has(cid) ? nativeUsdByChain.get(cid) : nativeUsdMicro);
  const tokenAllowlist = loadDepegTokenAllowlist(env);
  // The scan hurdle STABLE_DEPEG_MIN_NET_PROFIT_USD is judged on scanner estimates. The signer judges the live probed
  // profit after gas against minNetProfitWei, which defaults to 1 wei: lift it to the same USD floor on every armed chain
  // (a higher STABLE_DEPEG_MIN_NET_PROFIT_WEI_<chainId> still wins; it is never lowered). P1-2: a floor that is not
  // positive, or a chain with no native USD price to convert it with, refuses the armed start instead of leaving that
  // chain at 1 wei.
  const usdFloorMicro = cfg.scanner?.minNetProfitUsdMicro;
  if (typeof usdFloorMicro !== "bigint" || usdFloorMicro <= 0n) throw new SafetyError("BAD_CONFIG", "STABLE_DEPEG_MIN_NET_PROFIT_USD must be greater than 0");
  for (const c of armedConfig.chains.values()) {
    const usdFloorWei = usdMicroToWei(usdFloorMicro, nativeUsdFor(c.chainId));
    if (typeof usdFloorWei !== "bigint" || usdFloorWei <= 0n) {
      throw new SafetyError("BAD_CONFIG", `chain ${c.chainId}: STABLE_DEPEG_MIN_NET_PROFIT_USD cannot be converted to wei; set STABLE_DEPEG_NATIVE_USD or STABLE_DEPEG_NATIVE_USD_${c.chainId}`);
    }
    if (typeof c.minNetProfitWei !== "bigint" || usdFloorWei > c.minNetProfitWei) c.minNetProfitWei = usdFloorWei;
  }
  // W69 review round 2: the token allowlist is mandatory to arm. The forbidden-address set has no entries at all for
  // Base, Arbitrum, HyperEVM, X Layer or Plasma, and a blocklist is never complete on any chain, so an armed chain
  // without its own non-empty allowlist entry refuses the start (before any key is read) instead of trading on symbols.
  for (const c of armedConfig.chains.values()) {
    if (!hasDepegTokenAllowlistFor(tokenAllowlist, c.chainId)) {
      throw new SafetyError("BAD_CONFIG", `chain ${c.chainId}: STABLE_DEPEG_TOKEN_ALLOWLIST_JSON has no token allowlist for this chain; it is required to arm`);
    }
  }
  const bridge = signerBreakerBridge({ breaker, armedConfig, nativeUsdFor });
  const eventsFile = path.join(cfg.stateDir, "events.jsonl");
  const session = await openEvmLiveSession({
    config: armedConfig,
    env,
    stateDir: cfg.stateDir,
    deps: {
      ...(deps.live ?? {}),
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
  const executorByChain = new Map([...armedConfig.chains.values()].filter((c) => c.executorV3).map((c) => [c.chainId, c.executorV3]));
  // W69 attack matrix (keepers_evm signerHeadGate, #774): one chain-bound read client per signer read URL, tagged with
  // its provider (rpcProviderKey). Before anything is signed, the block every plan was priced at must be canonical on
  // >= 2 DISTINCT signer providers and within the signer head's drift window, all in one parallel round.
  const headProbes = new Map();
  for (const c of armedConfig.chains.values()) {
    const probes = c.readRpcUrls.map((u) => Object.assign(createLiveReadRpc([u], {
      ...(deps.live?.fetchImpl ? { fetchImpl: deps.live.fetchImpl } : {}),
      now,
      chainId: c.chainId,
    }), { provider: rpcProviderKey(u) }));
    for (const p of probes) if (typeof p.verifyEndpoint === "function") Promise.resolve().then(() => p.verifyEndpoint(0)).catch(() => {});
    headProbes.set(c.chainId, probes);
  }
  const readHead = (cid) => {
    if (!headProbes.has(cid)) throw new LiveSignerError("CHAIN_NOT_ARMED", `chain ${cid} is not armed`);
    return readDepegSignerHead(headProbes.get(cid), cid);
  };
  const readBlockHashes = (cid, numbers) => readCanonicalBlockHashes(headProbes.get(cid) ?? [], numbers, { chainId: cid });
  // P2-2: only routes that bind on an armed executor count as atomic (routes are fixed for the process lifetime). W69:
  // judged on the route for the plan's own direction (resolveDepegRoute).
  const isAtomicRoute = depegRoutePredicate(routes, (r) => isBindableAtomicDepegRoute(r, { executorByChain, nativeUsdMicro: nativeUsdFor, tokenAllowlist }));
  return {
    signerAddress: session.signerAddress,
    chains: session.chains,
    session,
    isAtomicRoute,
    routes,
    nativeUsdFor,
    async execute({ plans, acceptedIds, flashSizing = null }) {
      // W69: each plan binds only the route for its own direction; route chain must be the plan's chain; with sizing,
      // the route must execute exactly what was sized
      const cycle = selectDepegCycleRoutes(plans, routes);
      const chainChecked = reconcileDepegRouteChains(plans, acceptedIds, cycle.routes);
      const rec = flashSizing
        ? reconcileDepegSizingWithRoutes(plans, chainChecked.acceptedIds, flashSizing, cycle.routes)
        : { acceptedIds: chainChecked.acceptedIds, skipped: [], routes: cycle.routes, rebound: [] };
      const sizedPlans = flashSizing ? applyDepegSizedBorrow(plans, flashSizing, rec.routes) : plans;
      const built = buildDepegLivePlans({ plans: sizedPlans, acceptedIds: rec.acceptedIds, routes: rec.routes, executorByChain, nativeUsdMicro: nativeUsdFor, tokenAllowlist });
      const priced = gateDepegSignerFeeModels(flashSizing ? applyDepegSizingHints(built.plans, flashSizing) : built.plans);
      // W69: each live plan carries the scan block (number AND hash) its prices were read at; signerHeadGate proves it
      // canonical on >= 2 distinct signer providers, and the signer never simulates or signs below it (minBlockNumber).
      const scanBlockOf = new Map(plans.map((p) => [`stable_depeg:${p?.opportunityId}`, p]));
      const gatePlans = priced.plans.map((lp) => {
        const sp = scanBlockOf.get(lp.id);
        return typeof sp?.scanBlockNumber === "bigint" ? { ...lp, pricedAtBlock: sp.scanBlockNumber, ...(typeof sp.scanBlockHash === "string" ? { pricedAtBlockHash: sp.scanBlockHash } : {}) } : lp;
      });
      const gate = gatePlans.length ? await signerHeadGate({ plans: gatePlans, readHead, readBlockHashes }) : { forward: [], refused: [] };
      const forward = gate.forward.map((p) => (p.pricedAtBlock > 0n && (typeof p.minBlockNumber !== "bigint" || p.minBlockNumber < p.pricedAtBlock) ? { ...p, minBlockNumber: p.pricedAtBlock } : p));
      const gateRefused = gate.refused.map((r) => ({ id: String(r.plan?.id ?? "?").slice(0, 120), chainId: r.plan?.chainId ?? null, kind: r.plan?.kind ?? null, source: r.plan?.source ?? null, outcome: "SKIPPED", reason: `${r.reason}: ${String(r.detail ?? "").slice(0, 160)}` }));
      const res = await session.executePlans(forward);
      const gated = gateRefused.length ? { planned: res.planned + gateRefused.length, skipped: res.skipped + gateRefused.length, results: [...res.results, ...gateRefused] } : {};
      return { ...res, ...gated, planSkips: [...cycle.skipped, ...chainChecked.skipped, ...rec.skipped, ...built.skipped, ...priced.skipped], lenderRebinds: rec.rebound };
    },
    statusFields: () => session.statusFields(),
    close: () => session.close(),
  };
}

export async function main(argv = process.argv.slice(2), deps = {}) {
  const rawEnv = deps.env ?? process.env;
  const now = deps.now ?? (() => Date.now());
  const stdout = deps.stdout ?? process.stdout;
  const say = (line) => stdout.write(`${redactUrl(`[stable-depeg] ${line}`)}\n`);

  try {
    // W69 review round 3: when the process environment alone already arms this run and already fixes an armed chain's
    // scan URL list, that list is final (loadEnvFile only fills UNSET keys), so a < 2-host list is refused BEFORE the
    // .env file is even read. Lists that .env could still supply are checked after it, below.
    if (deps.loadDotenv !== false && rawEnv === process.env) {
      const early = earlyArmedScanHostProblems(rawEnv, argv);
      if (early.length) {
        say(`refused: LIVE_ARMED_REFUSED: live preflight failed (${early.join("; ")})`);
        return 2;
      }
      loadEnvFile(path.join(MODULE_DIR, ".env"), rawEnv);
    }
    const args = parseArgs(argv);
    // STABLE_DEPEG_LIVE_ARMED=1 needs the complete live preflight and is never honoured with --sample (LIVE_ARMED_REFUSED,
    // exit 2) BEFORE any network or disk I/O; every other non-"0" value is refused by assertDisarmed exactly as before.
    // The arming shape and both host checks read the env alone (no *_FILE table: loadEvmLiveConfig reads none of them).
    const arming = resolveLiveArming(rawEnv, depegLiveSpec(rawEnv), { sampleMode: args.offlineSample });
    // W69 attack matrix (keepers_evm #774 port): an armed chain's signer read URLs AND its scan URLs each span >= 2
    // distinct providers (registrable domains); an empty scan list is 0. Refused before any file read, network I/O or
    // state write (W69 review round 2: the scan check ran after the pools file was read).
    const refuseArmed = (problems) => {
      say(`refused: LIVE_ARMED_REFUSED: live preflight failed (${problems.join("; ")})`);
      return 2;
    };
    if (arming.armed) {
      const hostProblems = [...armedChainRpcHostProblems(arming.config), ...depegArmedScanHostProblems(arming.config, { chainRpcUrls: depegChainRpcUrls(rawEnv) })];
      if (hostProblems.length) return refuseArmed(hostProblems);
    }
    // W69: *_FILE target tables are inlined before anything else reads the env; ambiguous / bad input exits 2
    let env;
    try {
      env = resolveDepegTargetFiles(rawEnv);
    } catch (e) {
      throw new SafetyError("BAD_CONFIG", errText(e));
    }
    if (!arming.armed) assertDisarmed(env);
    const scanEnv = arming.armed ? scanPlaneEnv(env, "STABLE_DEPEG_LIVE_ARMED") : env;
    if (args.help) {
      stdout.write(`${HELP}\n`);
      return 0;
    }
    const cfg = buildConfig(scanEnv, args);
    const breaker = createCircuitBreaker({
      stateDir: cfg.stateDir,
      ...cfg.breaker,
      now,
      // KEEPERS-B-8: an L2 cooldown pages loudly (events.jsonl + stdout) instead of latching a manual HALT.
      onAlert: breakerAlertHandler({ stateDir: cfg.stateDir, now, say }),
    });
    let live = null;
    if (arming.armed) {
      try {
        live = await openDepegLive({ env, cfg, armedConfig: arming.config, breaker, deps, now });
      } catch (e) {
        say(`refused: LIVE_ARMED_REFUSED: live preflight failed (${e?.code || "ERROR"}: ${errText(e)})`);
        return 2;
      }
    }

    const rpcByChain = new Map();
    if (!args.offlineSample) {
      for (const [chainName, meta] of Object.entries(SUPPORTED_CHAINS)) {
        const urls = cfg.chainRpcUrls[chainName] ?? [];
        if (deps.rpcFactory) {
          const r = deps.rpcFactory(chainName, meta, urls);
          if (r) rpcByChain.set(chainName, r);
        } else if (urls.length > 0) {
          rpcByChain.set(
            chainName,
            makeFailoverRpc(urls, {
              expectChainId: meta.chainId,
              fetchImpl: deps.fetchImpl ?? globalThis.fetch,
              onSwitch: (a, b) => say(`rpc failover [${chainName}] ${a} -> ${b}`),
            }),
          );
        }
      }
    }

    say(
      live
        ? `LIVE ARMED, signer=${maskAddress(live.signerAddress)}, chains=${live.chains.join(",")}, state=${path.relative(process.cwd(), cfg.stateDir) || "."}`
        : `DRY RUN ONLY, STABLE_DEPEG_LIVE_ARMED=0, broadcast_capable=${BROADCAST_CAPABLE}, state=${path.relative(process.cwd(), cfg.stateDir) || "."}${args.offlineSample ? ", offline sample" : ""}`,
    );

    const curveQuoteHook =
      deps.curveQuoteHook ??
      (deps.nativeAddon || cfg.rustNapiPath
        ? createCurveStableswapQuoteHook({ nativeAddon: deps.nativeAddon ?? null, addonPath: cfg.rustNapiPath, env: scanEnv })
        : null);

    // W69: the production multi-lender flash sizing source (on-chain lender liquidity at the scan block). Routes come from
    // the armed session, or (dry run) from STABLE_DEPEG_EXECUTION_ROUTES_JSON when set; a test may inject its own source.
    let flashloanSizing = deps.flashloanSizing ?? null;
    // P1-1: a disarmed process with routes classifies each plan's gate as armed would (dry-run route predicate); live
    // stays null, so nothing can sign.
    let dryRunRoutes = null;
    let dryRunIsAtomicRoute = null;
    if (!live && !args.offlineSample && String(scanEnv.STABLE_DEPEG_EXECUTION_ROUTES_JSON ?? "").trim()) {
      try {
        dryRunRoutes = loadDepegRoutes(scanEnv);
      } catch (e) {
        say(`flash sizing off (dry run): routes unreadable (${errText(e)})`);
      }
      if (dryRunRoutes) {
        let tokenAllowlist = null;
        let allowlistOk = true;
        try {
          tokenAllowlist = loadDepegTokenAllowlist(scanEnv);
        } catch (e) {
          allowlistOk = false;
          say(`dry run: token allowlist unreadable, every plan stays on the solvency gate (${errText(e)})`);
        }
        if (allowlistOk) {
          dryRunIsAtomicRoute = depegRoutePredicate(dryRunRoutes, (r) => isDryRunAtomicDepegRoute(r, { tokenAllowlist }));
        }
      }
    }
    if (!flashloanSizing && !args.offlineSample) {
      const sizingRoutes = live?.routes ?? dryRunRoutes;
      if (sizingRoutes && sizingRoutes.size > 0) {
        flashloanSizing = createDepegProductionSizing({
          routes: sizingRoutes,
          rpcByChain,
          nativeUsdFor: live?.nativeUsdFor ?? ((cid) => nativeUsdMicroForChain(scanEnv, "STABLE_DEPEG", cid, nativeUsdMicroFromEnv(scanEnv, "STABLE_DEPEG", null))),
          minNetProfitUsdMicro: cfg.scanner?.minNetProfitUsdMicro ?? USD_MICRO,
        });
      }
    }

    const lastAlerts = new Map();
    let cycle = 0;
    let last = null;
    let failed = false;

    // W68 push-by-default: a configured newHeads stream wakes cycles (each cycle reads its own head over HTTP); the poll
    // runs on its own deadline and starts a cycle while some scanned chain has no healthy stream. See push_trigger.mjs.
    const push = createEvmPushSet({
      chains: args.offlineSample
        ? []
        : Object.keys(SUPPORTED_CHAINS).map((name) => ({
            label: name,
            wsUrls: cfg.chainWsUrls?.[name] ?? [],
            rpcUrls: cfg.chainRpcUrls?.[name] ?? [],
            scanned: rpcByChain.has(name) || (cfg.chainRpcUrls?.[name] ?? []).length > 0,
          })),
      pollMs: args.pollMs,
      now,
      ...(deps.pushMinWakeSpacingMs !== undefined ? { minWakeSpacingMs: deps.pushMinWakeSpacingMs } : {}),
    });
    DEPEG_SOAK_METRICS.attachPushTrigger(() => push.set.health());
    let pollDue = true; // the first cycle always runs

    const runner = createCoalescedRunner(
      async () => {
        const woken = await push.set.takeWakes();
        const polled = pollDue;
        pollDue = false;
        if (!polled && Object.keys(woken).length === 0) return; // a queued run whose wake an earlier cycle consumed
        cycle++;
        last = await runCycle({
          cfg,
          now,
          cycle,
          sample: args.offlineSample,
          breaker,
          rpcByChain,
          lastAlerts,
          say,
          curveQuoteHook,
          live,
          flashloanSizing,
          isAtomicRoute: dryRunIsAtomicRoute,
        });
      },
      {
        onError: (e) => {
          failed = true;
          say(`cycle error: ${errText(e)}`);
        },
      },
    );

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
    const onStop = () => {
      stop = true;
      triggerWake();
    };
    process.once("SIGINT", onStop);
    process.once("SIGTERM", onStop);

    const wsTriggers = [];
    if (!args.offlineSample) {
      const WsCtor = deps.WebSocketImpl ?? globalThis.WebSocket;
      for (const [chainName, wsUrls] of Object.entries(cfg.chainWsUrls ?? {})) {
        if (!wsUrls.length) continue;
        wsTriggers.push(
          createWsNewHeadsTrigger({
            urls: wsUrls,
            label: chainName,
            expectedChainId: SUPPORTED_CHAINS[chainName]?.chainId ?? null,
            WebSocketImpl: WsCtor,
            env: scanEnv,
            onHead: (h) => {
              const gate = push.gates[chainName];
              if (gate && !gate.offer(evmHeadToGateHead(h))) return false; // exact repeat (fan-in): no extra wake
              push.set.notePush();
              // W68 round 5 (Gemini P1, starvation): a head only wakes the while loop below; it never calls
              // runner.trigger() itself. The loop is then the coalesced runner's ONLY caller, so each `await
              // runner.trigger()` is exactly one run and the poll deadline, maxCycles and SIGTERM are re-checked after
              // every cycle, whatever the head rate.
              if (!stop) triggerWake();
              return true;
            },
            onClose: ({ openSockets }) => {
              if (openSockets === 0) push.gates[chainName]?.markDown();
            },
            onError: (e) => say(`ws(${e.label}) ${e.endpoint}: ${e.error}`),
          }),
        );
      }
    }

    const waitPollOrWs = (ms) => {
      if (deps.sleep) return deps.sleep(ms);
      return new Promise((resolve) => {
        const t = setTimeout(() => {
          if (wakeWait === done) wakeWait = null;
          resolve("timeout");
        }, ms);
        const done = () => {
          clearTimeout(t);
          resolve("wake");
        };
        wakeWait = done;
      });
    };

    // W68 round 4: the fallback poll has its own deadline; a wake neither resets nor postpones it (Gemini P1-2).
    const pollClock = createPollDeadline({ pollMs: args.pollMs, ...(deps.monoNow ? { monoNow: deps.monoNow } : {}) });
    try {
      while (!stop) {
        await runner.trigger();
        if (deps.maxCycles && cycle >= deps.maxCycles) break;
        if (stop) break;
        let elapsed = false;
        if (!push.set.hasPending()) elapsed = (await waitPollOrWs(pollClock.remainingMs())) !== "wake";
        if (pollClock.consumeIfDue(elapsed) && push.set.onPollTick()) pollDue = true;
      }
      return 0;
    } finally {
      for (const t of wsTriggers) t.close();
      live?.close();
      process.removeListener("SIGINT", onStop);
      process.removeListener("SIGTERM", onStop);
    }
  } catch (e) {
    say(`refused: ${errText(e)}`);
    return e instanceof SafetyError || (e instanceof LiveSignerError && e.code === "LIVE_ARMED_REFUSED") ? 2 : 1;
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
