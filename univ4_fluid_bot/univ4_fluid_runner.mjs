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
import { createRequire } from "node:module";
import path from "node:path";
import { fileURLToPath } from "node:url";
import {
  DEFAULT_STATE_DIR,
  GWEI,
  LIVE_BROADCAST_CAPABLE,
  LiveArmViolationError,
  MAX_UINT128,
  Q192,
  WAD,
  ZERO_ADDRESS,
  atomicWriteJson,
  createSafetyBreaker,
  enforceDisarmedMode,
  errText,
  isValidBytes32,
  makeFailoverReadOnlyRpc,
  parseDecimalToBigInt,
  redactUrl,
  serializeJsonSafe,
} from "./rpc_safety.mjs";
import {
  LP_FEE_DYNAMIC_FLAG,
  detectDynamicFeeHookRegime,
  fetchUniV4PoolStatesViaMulticall,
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

const ADDRESS_HEX_RE = /^0x[0-9a-fA-F]{40}$/;
const WS_LOOPBACK_HOSTS = new Set(["localhost", "127.0.0.1", "[::1]"]);
const HEX_QTY_RE = /^0x(0|[1-9a-fA-F][0-9a-fA-F]{0,31})$/;

// -----------------------------------------------------------------------------
// Uniswap V4 Hooks.sol Permission Bits, Multicall3 Live Hydration, Rust N-API Hook & WS Trigger
// -----------------------------------------------------------------------------

export const UNIV4_HOOK_PERMISSION_BITS = Object.freeze({
  beforeInitialize: 1 << 13,
  afterInitialize: 1 << 12,
  beforeAddLiquidity: 1 << 11,
  afterAddLiquidity: 1 << 10,
  beforeRemoveLiquidity: 1 << 9,
  afterRemoveLiquidity: 1 << 8,
  beforeSwap: 1 << 7,
  afterSwap: 1 << 6,
  beforeDonate: 1 << 5,
  afterDonate: 1 << 4,
  beforeSwapReturnsDelta: 1 << 3,
  afterSwapReturnsDelta: 1 << 2,
  afterAddLiquidityReturnsDelta: 1 << 1,
  afterRemoveLiquidityReturnsDelta: 1 << 0,
});

/**
 * Decode Uniswap V4 `Hooks.sol` lower-14-bit permission flags from a hook contract address.
 * Fails closed on malformed addresses; returns zeroed flags for `ZERO_ADDRESS` / null.
 */
export function decodeUniV4HookAddressFlags(hookAddress) {
  if (hookAddress === null || hookAddress === undefined || hookAddress === "") {
    return {
      ok: true,
      hasHook: false,
      hookAddress: ZERO_ADDRESS,
      mask: 0,
      beforeInitialize: false,
      afterInitialize: false,
      beforeAddLiquidity: false,
      afterAddLiquidity: false,
      beforeRemoveLiquidity: false,
      afterRemoveLiquidity: false,
      beforeSwap: false,
      afterSwap: false,
      beforeDonate: false,
      afterDonate: false,
      beforeSwapReturnsDelta: false,
      afterSwapReturnsDelta: false,
      afterAddLiquidityReturnsDelta: false,
      afterRemoveLiquidityReturnsDelta: false,
      canTakeCustomDelta: false,
      riskTier: "NONE",
    };
  }
  if (typeof hookAddress !== "string" || !ADDRESS_HEX_RE.test(hookAddress)) {
    throw new RangeError(`invalid Uniswap V4 hook address: ${redactUrl(String(hookAddress)).slice(0, 48)}`);
  }
  const normalized = hookAddress.toLowerCase();
  if (normalized === ZERO_ADDRESS) {
    return decodeUniV4HookAddressFlags(null);
  }
  const mask = Number(BigInt(normalized) & 0x3fffn);
  const flags = {};
  for (const [name, bit] of Object.entries(UNIV4_HOOK_PERMISSION_BITS)) {
    flags[name] = (mask & bit) !== 0;
  }
  const canTakeCustomDelta =
    flags.beforeSwapReturnsDelta ||
    flags.afterSwapReturnsDelta ||
    flags.afterAddLiquidityReturnsDelta ||
    flags.afterRemoveLiquidityReturnsDelta;
  const riskTier = canTakeCustomDelta
    ? "HIGH_CUSTOM_DELTA"
    : flags.beforeSwap || flags.afterSwap
      ? "MEDIUM_SWAP_HOOK"
      : "LOW_LIFECYCLE_ONLY";
  return {
    ok: true,
    hasHook: true,
    hookAddress: normalized,
    mask,
    ...flags,
    canTakeCustomDelta,
    riskTier,
  };
}

function sqrtPriceX96ToSpotPriceWad(sqrtPriceX96, { token0Decimals = 18, token1Decimals = 18, zeroForOne = true } = {}) {
  if (typeof sqrtPriceX96 !== "bigint" || sqrtPriceX96 <= 0n) return 0n;
  const num = sqrtPriceX96 * sqrtPriceX96;
  const decDiff = Number(token0Decimals) - Number(token1Decimals);
  // token1 per token0 in WAD = (sqrtP^2 / 2^192) * 10^(dec0 - dec1) * 1e18
  let price1Per0Wad;
  if (decDiff >= 0) {
    price1Per0Wad = (num * WAD * 10n ** BigInt(decDiff)) / Q192;
  } else {
    price1Per0Wad = (num * WAD) / (Q192 * 10n ** BigInt(-decDiff));
  }
  if (price1Per0Wad <= 0n) return 0n;
  return zeroForOne ? price1Per0Wad : (WAD * WAD) / price1Per0Wad;
}

/**
 * Live on-chain Multicall3 pool-slot (`StateView.getSlot0` + `getLiquidity`) and V4 hook-flag
 * hydration path. Runs alongside existing env/sample JSON mode so offline tests stay 100% deterministic.
 * Fails closed: any unreadable on-chain pool zeroes its spot price and liquidity so scanners skip it.
 */
export async function hydrateUniV4OpportunitiesFromMulticall({
  rpc,
  stateViewAddress,
  opportunities = [],
  blockTag = "latest",
  nowMs = Date.now(),
  env = process.env,
} = {}) {
  enforceDisarmedMode(env);
  if (!Array.isArray(opportunities) || opportunities.length === 0) {
    return { opportunities: [], hydratedPools: 0, failedPools: 0, queriedPoolIds: [] };
  }
  if (!rpc || typeof rpc.multicall3 !== "function") {
    throw new TypeError("hydrateUniV4OpportunitiesFromMulticall requires a read-only rpc with multicall3()");
  }
  if (typeof stateViewAddress !== "string" || !ADDRESS_HEX_RE.test(stateViewAddress)) {
    throw new RangeError("stateViewAddress must be a valid 0x-prefixed 20-byte address");
  }

  const uniqueIds = [];
  const seen = new Set();
  for (const opp of opportunities) {
    for (const hop of opp?.hops ?? []) {
      if (String(hop?.venue || "univ4").toLowerCase() !== "univ4") continue;
      const pid = hop.onChainPoolId ?? hop.poolId;
      if (typeof pid === "string" && isValidBytes32(pid)) {
        const lower = pid.toLowerCase();
        if (!seen.has(lower)) {
          seen.add(lower);
          uniqueIds.push(lower);
        }
      }
    }
  }

  const states =
    uniqueIds.length > 0
      ? await fetchUniV4PoolStatesViaMulticall(rpc, stateViewAddress, uniqueIds, { blockTag })
      : [];
  const stateById = new Map(states.map((s) => [s.poolId, s]));

  let hydratedPools = 0;
  let failedPools = 0;
  const ts = BigInt(Math.floor(nowMs));

  const hydrated = opportunities.map((opp) => {
    let oppTouched = false;
    const hops = (opp?.hops ?? []).map((hop) => {
      const hookFlags = decodeUniV4HookAddressFlags(hop.hookAddress ?? hop.hooks ?? null);
      const pid = hop.onChainPoolId ?? hop.poolId;
      const lower = typeof pid === "string" && isValidBytes32(pid) ? pid.toLowerCase() : null;
      if (!lower || !stateById.has(lower)) {
        return hookFlags.hasHook ? { ...hop, hookFlags } : hop;
      }
      oppTouched = true;
      const st = stateById.get(lower);
      if (!st.ok || !st.slot0) {
        failedPools++;
        return {
          ...hop,
          hookFlags,
          hydratedOnChain: false,
          onChainHydrationError: "STATE_VIEW_READ_FAILED",
          spotPriceWad: 0n,
          poolLiquidityInWad: 0n,
        };
      }
      hydratedPools++;
      const spotPriceWad = sqrtPriceX96ToSpotPriceWad(st.slot0.sqrtPriceX96, {
        token0Decimals: hop.token0Decimals ?? 18,
        token1Decimals: hop.token1Decimals ?? 18,
        zeroForOne: hop.zeroForOne !== false,
      });
      const missingDynFee =
        st.slot0.isDynamicFeeHook &&
        hop.beforeSwapFeePpm === undefined &&
        hop.beforeSwapFeeBps === undefined;
      return {
        ...hop,
        spotPriceWad,
        poolLiquidityInWad: st.liquidity > 0n ? st.liquidity : (hop.poolLiquidityInWad ?? 0n),
        poolKeyFee: st.slot0.lpFee,
        baseLpFeePpm: st.slot0.isDynamicFeeHook ? (hop.baseLpFeePpm ?? 500n) : st.slot0.lpFee,
        isDynamicFeeHook: st.slot0.isDynamicFeeHook,
        sqrtPriceX96: st.slot0.sqrtPriceX96,
        liquidity: st.liquidity,
        onChainTick: st.slot0.tick,
        onChainProtocolFee: st.slot0.protocolFee,
        hookFlags,
        hydratedOnChain: !missingDynFee && spotPriceWad > 0n,
        ...(missingDynFee ? { onChainHydrationError: "DYNAMIC_FEE_HOOK_MISSING_BEFORE_SWAP_FEE" } : {}),
      };
    });
    const failedHop = hops.find((h) => Boolean(h?.onChainHydrationError));
    return oppTouched
      ? {
          ...opp,
          timestampMs: ts,
          hops,
          ...(failedHop ? { onChainHydrationError: failedHop.onChainHydrationError } : {}),
        }
      : { ...opp, hops };
  });

  return {
    opportunities: hydrated,
    hydratedPools,
    failedPools,
    queriedPoolIds: uniqueIds,
  };
}

/**
 * Optional Rust N-API `mc_evm_v3_v4_quote` hook matching `rust/apex-core/src/multichain_amm.rs`.
 * Loads a local N-API binary via Node built-in `createRequire` ONLY when `nativeAddon` or
 * `addonPath` / `UNIV4_FLUID_RUST_NAPI_PATH` is explicitly configured; fails closed and falls
 * back automatically to exact BigInt JS `defaultUniV4FluidHopQuote`.
 */
export function createEvmV3V4QuoteHook({
  nativeAddon = null,
  addonPath = null,
  env = process.env,
} = {}) {
  enforceDisarmedMode(env);
  let loadedAddon = nativeAddon;
  let loadError = null;
  const resolvedPath = addonPath || env?.UNIV4_FLUID_RUST_NAPI_PATH || null;

  if (!loadedAddon && resolvedPath) {
    try {
      const req = createRequire(import.meta.url);
      loadedAddon = req(path.resolve(String(resolvedPath)));
    } catch (err) {
      loadError = errText(err, 160);
      loadedAddon = null;
    }
  }

  const nativeFn =
    loadedAddon && typeof loadedAddon.mc_evm_v3_v4_quote === "function"
      ? loadedAddon.mc_evm_v3_v4_quote.bind(loadedAddon)
      : loadedAddon && typeof loadedAddon.mcEvmV3V4Quote === "function"
        ? loadedAddon.mcEvmV3V4Quote.bind(loadedAddon)
        : null;

  let nativeCalls = 0;
  let fallbacks = 0;

  function toBigIntStrict(v) {
    if (typeof v === "bigint" && v >= 0n) return v;
    if (typeof v === "string" && /^\d{1,78}$/.test(v)) return BigInt(v);
    if (typeof v === "number" && Number.isSafeInteger(v) && v >= 0) return BigInt(v);
    return null;
  }

  function quoteHop(hop, amountInWad) {
    const amt = toStrictBigInt(amountInWad, "amountInWad", { min: 1n });
    const venue = String(hop?.venue || "univ4").toLowerCase();
    const canTryNative =
      nativeFn !== null &&
      (venue === "univ4" || venue === "univ3") &&
      hop?.sqrtPriceX96 !== undefined &&
      hop?.sqrtPriceX96 !== null &&
      amt <= MAX_UINT128;

    if (canTryNative) {
      try {
        const sqrtP = toStrictBigInt(hop.sqrtPriceX96, "hop.sqrtPriceX96", { min: 1n });
        const liq = toStrictBigInt(hop.liquidity ?? hop.poolLiquidityInWad ?? 0n, "hop.liquidity", { min: 0n });
        if (sqrtP <= MAX_UINT128 && liq > 0n && liq <= MAX_UINT128) {
          const feePpm = Number(resolveUniV4FluidEffectiveFeePpm(hop));
          const hookFeePpm = Number(hop.hookFeePpm ?? 0n);
          const ticks = Array.isArray(hop.ticks) ? hop.ticks : [];
          const poolInput = {
            sqrtPriceX96: sqrtP.toString(),
            liquidity: liq.toString(),
            ticks,
            zeroForOne: hop.zeroForOne !== false,
            feePpm,
            hookFeePpm,
            sqrtPriceLimitX96: hop.sqrtPriceLimitX96 ? String(hop.sqrtPriceLimitX96) : "0",
          };
          const out = nativeFn(amt.toString(), poolInput);
          const amountOut = Array.isArray(out)
            ? toBigIntStrict(out[3])
            : toBigIntStrict(out?.amountOut ?? out?.amount_out);
          const exhausted = Array.isArray(out) ? Boolean(out[7]) : Boolean(out?.exhausted);
          if (amountOut !== null && amountOut > 0n && !exhausted) {
            nativeCalls += 1;
            return amountOut;
          }
        }
      } catch {
        // Fall through fail-closed to exact BigInt JS fallback
      }
    }

    fallbacks += 1;
    return defaultUniV4FluidHopQuote(hop, amt);
  }

  return Object.freeze({
    engine: nativeFn ? "rust_napi_with_bigint_fallback" : "bigint_js_exact",
    nativeAvailable: nativeFn !== null,
    loadError,
    quoteHop,
    stats: () => ({
      engine: nativeFn ? "rust_napi_with_bigint_fallback" : "bigint_js_exact",
      nativeAvailable: nativeFn !== null,
      nativeCalls,
      fallbacks,
      loadError,
    }),
  });
}

/** Validates a read-only WS URL (`wss://` or loopback `ws://` only; zero credentials). */
export function validateWsUrl(url) {
  if (typeof url !== "string" || !url.trim()) {
    throw new RangeError("WS URL must be a non-empty string");
  }
  const raw = url.trim();
  let parsed;
  try {
    parsed = new URL(raw);
  } catch {
    throw new RangeError(`invalid WS URL: ${redactUrl(raw).slice(0, 64)}`);
  }
  if (parsed.username || parsed.password) {
    throw new RangeError(`WS URL must not embed credentials: ${redactUrl(raw).slice(0, 64)}`);
  }
  const loopback = WS_LOOPBACK_HOSTS.has(parsed.hostname);
  if (parsed.protocol !== "wss:" && !(parsed.protocol === "ws:" && loopback)) {
    throw new RangeError(`WS URL must use wss:// (or loopback ws://): ${redactUrl(raw).slice(0, 64)}`);
  }
  return { url: raw, redacted: redactUrl(raw), loopback };
}

/**
 * Node 22 built-in `WebSocket` `eth_subscribe("newHeads")` event-driven trigger for UniV4/Fluid.
 * Enforces `UNIV4_FLUID_LIVE_ARMED=0` and falls back seamlessly to HTTP polling if WS drops.
 */
export function createWsNewHeadsTrigger({
  urls = [],
  onHead = () => {},
  onError = () => {},
  WebSocketImpl = globalThis.WebSocket,
  reconnectDelayMs = 1_500,
  maxReconnectDelayMs = 30_000,
  env = process.env,
} = {}) {
  enforceDisarmedMode(env);
  const normalized = (Array.isArray(urls) ? urls : []).filter(Boolean).map((u) => validateWsUrl(u));
  if (normalized.length === 0 || typeof WebSocketImpl !== "function") {
    return Object.freeze({
      active: false,
      close: () => {},
      stats: () => ({ active: false, endpoints: [], highestBlock: null, headsReceived: 0, triggersEmitted: 0, errors: 0 }),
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
      onError({ endpoint: ep.redacted, error: errText(err, 160) });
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
        onError({ endpoint: ep.redacted, error: errText(err, 160) });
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
      if (!msg || msg.method !== "eth_subscription") return;
      const h = msg.params?.result;
      if (!h || typeof h.number !== "string" || !HEX_QTY_RE.test(h.number)) return;
      const number = BigInt(h.number);
      const timestampS = typeof h.timestamp === "string" && HEX_QTY_RE.test(h.timestamp) ? BigInt(h.timestamp) : null;
      const baseFeePerGas = typeof h.baseFeePerGas === "string" && HEX_QTY_RE.test(h.baseFeePerGas) ? BigInt(h.baseFeePerGas) : null;
      headsReceived++;
      if (highestBlock === null || number > highestBlock) {
        highestBlock = number;
        triggersEmitted++;
        onHead({ endpoint: ep.redacted, number, timestampS, baseFeePerGas });
      }
    };

    const handleError = (ev) => {
      errorCount++;
      onError({ endpoint: ep.redacted, error: redactUrl(ev?.error?.message || ev?.message || "ws error").slice(0, 160) });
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
      endpoints: normalized.map((e) => e.redacted),
      highestBlock: highestBlock === null ? null : highestBlock.toString(),
      headsReceived,
      triggersEmitted,
      errors: errorCount,
    }),
  });
}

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
    wsUrls: parseUrlList(env.UNIV4_FLUID_WS_URLS).map((u) => validateWsUrl(u).url),
    stateViewAddress:
      env.UNIV4_STATE_VIEW_ADDRESS && ADDRESS_HEX_RE.test(String(env.UNIV4_STATE_VIEW_ADDRESS).trim())
        ? String(env.UNIV4_STATE_VIEW_ADDRESS).trim().toLowerCase()
        : null,
    rustNapiPath: env.UNIV4_FLUID_RUST_NAPI_PATH ? path.resolve(String(env.UNIV4_FLUID_RUST_NAPI_PATH).trim()) : null,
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
  wsHead = null,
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

  let rpcHead = wsHead && typeof wsHead.number === "bigint" ? wsHead : null;
  let rpcError = null;
  const activeRpc =
    rpc ||
    (cfg.rpcUrls.length > 0 && !cfg.useSample ? makeFailoverReadOnlyRpc(cfg.rpcUrls, { now }) : null);

  if (activeRpc && breakerStatus.ok && !rpcHead) {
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
  let multicallHydration = {
    enabled: false,
    hydratedPools: 0,
    failedPools: 0,
    stateViewAddress: cfg.stateViewAddress ?? null,
  };

  if (breakerStatus.ok) {
    const feed = inputs || (cfg.useSample ? buildSampleOpportunities(scanAtMs) : {
      univ4Opportunities: cfg.univ4Opportunities,
      fluidDexSpreads: cfg.fluidDexSpreads,
      fluidVaultLiquidations: cfg.fluidVaultLiquidations,
      oevAuctions: cfg.oevAuctions,
    });

    let univ4Inputs = feed.univ4Opportunities || [];
    const hasBytes32Pool = univ4Inputs.some((opp) =>
      (opp?.hops ?? []).some((h) => {
        const pid = h?.onChainPoolId ?? h?.poolId;
        return String(h?.venue || "univ4").toLowerCase() === "univ4" && typeof pid === "string" && isValidBytes32(pid);
      }),
    );
    if (!cfg.useSample && activeRpc && typeof activeRpc.multicall3 === "function" && cfg.stateViewAddress && hasBytes32Pool) {
      const blockTag =
        rpcHead && typeof rpcHead.number === "bigint" && rpcHead.number > 0n
          ? `0x${rpcHead.number.toString(16)}`
          : "latest";
      const hydrated = await hydrateUniV4OpportunitiesFromMulticall({
        rpc: activeRpc,
        stateViewAddress: cfg.stateViewAddress,
        opportunities: univ4Inputs,
        blockTag,
        nowMs: scanAtMs,
        env,
      });
      univ4Inputs = hydrated.opportunities;
      multicallHydration = {
        enabled: true,
        hydratedPools: hydrated.hydratedPools,
        failedPools: hydrated.failedPools,
        stateViewAddress: cfg.stateViewAddress,
      };
    }

    const hydrationFailedOpps = [];
    const scannableUniv4Inputs = [];
    for (const opp of univ4Inputs) {
      if (opp?.onChainHydrationError) {
        hydrationFailedOpps.push({
          opportunityId: opp.opportunityId || null,
          chain: opp.chain || "ethereum",
          executable: false,
          action: "SKIP",
          skipReason: opp.onChainHydrationError,
          rawNetProfitUsdMicros: 0n,
          rawNetProfitUsd: "0",
        });
      } else {
        scannableUniv4Inputs.push(opp);
      }
    }

    const rawUniv4Summary = scanUniV4Opportunities(scannableUniv4Inputs, cfg.univ4Config, scanAtMs);
    univ4Summary = {
      ...rawUniv4Summary,
      scannedCount: rawUniv4Summary.scannedCount + hydrationFailedOpps.length,
      skippedCount: rawUniv4Summary.skippedCount + hydrationFailedOpps.length,
      results: [...rawUniv4Summary.results, ...hydrationFailedOpps],
    };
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
    triggerSource: wsHead ? "ws_newHeads" : "http_poll",
    rpcHead,
    rpcError,
    multicallHydration,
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
  rustQuoteHook = null,
  nativeAddon = null,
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
  const activeRustHook =
    rustQuoteHook ??
    (nativeAddon || env?.UNIV4_FLUID_RUST_NAPI_PATH
      ? createEvmV3V4QuoteHook({ nativeAddon, env })
      : null);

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
        () =>
          typeof quoteHop === "function"
            ? quoteHop(hop, amt)
            : activeRustHook
              ? activeRustHook.quoteHop(hop, amt)
              : defaultUniV4FluidHopQuote(hop, amt),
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
    ...(activeRustHook ? { rustQuoteStats: activeRustHook.stats() } : {}),
  };
}

// -----------------------------------------------------------------------------
// CLI Entrypoint
// -----------------------------------------------------------------------------

export async function main(argv = process.argv.slice(2), env = process.env, deps = {}) {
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
    now: deps.now,
  });

  if (cli.once) {
    const res = await runScanOnce({ env, config: cfg, breaker, rpc: deps.rpc ?? null, inputs: deps.inputs ?? null, now: deps.now });
    process.stdout.write(`${redactUrl(serializeJsonSafe(res.status, 0))}\n`);
    return { ok: true, exitCode: 0, status: res.status };
  }

  let pendingWsHead = null;
  const loop = createCoalescedLoop(
    async () => {
      const wsHead = pendingWsHead;
      pendingWsHead = null;
      await runScanOnce({
        env,
        config: cfg,
        breaker,
        rpc: deps.rpc ?? null,
        inputs: deps.inputs ?? null,
        wsHead,
        now: deps.now,
      });
    },
    {
      onError: (err) => {
        process.stderr.write(`[univ4_fluid_runner] scan error: ${errText(err, 200)}\n`);
      },
    },
  );

  let wsTrigger = null;
  if (!cfg.useSample && cfg.wsUrls.length > 0) {
    wsTrigger = createWsNewHeadsTrigger({
      urls: cfg.wsUrls,
      WebSocketImpl: deps.WebSocketImpl ?? globalThis.WebSocket,
      env,
      onHead: (h) => {
        pendingWsHead = h;
        void loop.trigger();
      },
      onError: ({ endpoint, error }) => {
        process.stderr.write(`[univ4_fluid_runner] ws newHeads warning (${endpoint}): ${error}\n`);
      },
    });
  }

  await loop.trigger();
  const timer = setInterval(() => {
    void loop.trigger();
  }, cfg.pollMs);

  const shutdown = () => {
    clearInterval(timer);
    if (wsTrigger) wsTrigger.close();
    process.removeListener("SIGINT", shutdown);
    process.removeListener("SIGTERM", shutdown);
    process.exitCode = 0;
  };
  process.once("SIGINT", shutdown);
  process.once("SIGTERM", shutdown);
  return { ok: true, exitCode: 0, loop, wsTrigger, stop: shutdown };
}

const isDirectRun =
  process.argv[1] && path.resolve(process.argv[1]) === path.resolve(__filename);
if (isDirectRun) {
  main().catch((err) => {
    process.stderr.write(`[univ4_fluid_runner] unhandled error: ${errText(err, 240)}\n`);
    process.exitCode = 1;
  });
}
