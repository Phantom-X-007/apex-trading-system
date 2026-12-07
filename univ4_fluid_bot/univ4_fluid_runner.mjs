#!/usr/bin/env node
/**
 * APEX Wave 18-A — Unified Coalesced Dry-Run Runner for Uniswap V4 Singleton Flash-Accounting,
 * Fluid DEX / Vault Liquidation, and RedStone Atom OEV Bid Calibration (Pure Lane A).
 *
 * Security guarantees (Lane B since Wave 58 PR-B8):
 *   - Strictly DISARMED by default (`UNIV4_FLUID_LIVE_ARMED=0`). Any value other than "0" / "1" exits non-zero
 *     immediately (fail-closed) before any RPC call or disk write; "1" arms ONLY after the shared live preflight
 *     (keepers_evm/evm_live_signer.mjs: key, https RPC, private relay / sequencer, caps, V3 executor) passes and never
 *     with --sample, else exit 2 before any I/O.
 *   - The scan plane never reads a key, signs or broadcasts (`LIVE_BROADCAST_CAPABLE === false`, read-only JSON-RPC
 *     allowlist). Armed, executable UniV4 / Fluid candidates with an owner-verified route go through
 *     ApexAtomicFlashExecutorV3 (executeUniV4Unlock / executeFlashSteps / executeBatchSteps): profit probe, minProfit,
 *     caps, signing, durable journal and X-Flashbots-Signature private submission in the live session.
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
  atomicWriteJson, createSafetyBreaker, decodeAddressAt, decodeUint256At, encodeCall, enforceDisarmedMode, errText,
  isValidBytes32, makeFailoverReadOnlyRpc, makeReadOnlyRpc, normalizeAddress, padBytes32, parseDecimalToBigInt,
  redactUrl, serializeJsonSafe,
} from "./rpc_safety.mjs";
import {
  DEFAULT_UNIV4_CONFIG, LP_FEE_DYNAMIC_FLAG, STATE_VIEW_GET_LIQUIDITY_SELECTOR, STATE_VIEW_GET_SLOT0_SELECTOR,
  decodeUniV4Slot0, detectDynamicFeeHookRegime, fetchUniV4PoolStatesViaMulticall, scanUniV4Opportunities, verifyUnlockDeltaInvariant, PIN_MAX_TELEMETRY_AGE } from "./univ4_scanner.mjs";
import { FLUID_VAULT_SMART_BOTH, scanFluidOpportunities } from "./fluid_dex_scanner.mjs";
import { FLUID_VAULT_REGISTRY, discoverFluidOpportunities } from "./fluid_live_discovery.mjs";
import { LIVE_FEED_SELECTORS, openPinnedQuorumSession, parseUniV4HookLiveFeedConfig, readUniV4HookLiveFeed } from "./univ4_hook_live_feed.mjs";
import { rpcProviderKey } from "../keepers_evm/evm_rpc.mjs";
import { armedChainRpcHostProblems } from "../keepers_evm/keeper_runner.mjs";
import {
  makeFluidSwapQuote, makeSplitExitQuote, makeUniV4MultiTickQuote, sizeFlashloan,
  V4_MIN_SQRT_PRICE_X96, v4TickPriceLimit,
} from "./flashloan_optimal_sizer.mjs";
import { bindV3Route, isWrappedNativeToken, NATIVE, usdMicroToWei } from "../keepers_evm/executor_v3_encoder.mjs";
import {
  LiveSignerError, defaultHaltFiles, keccak256Hex, maskAddress, nativeUsdMicroForChain, nativeUsdMicroFromEnv, openEvmLiveSession, resolveLiveArming, scanPlaneEnv, weiToUsdUnits,
} from "../keepers_evm/evm_live_signer.mjs";
import {
  NO_L1_DATA_FEE_CHAIN_IDS, assertBoundPlanCalls, assertRouteV4Pools, buildUniv4FluidLivePlans, candidateV4Hops,
  executionChainProblem, hopBeforeSwapFeePpm, hopCapFeePpm, hopHookAddress, hopHookFeePpm, hopV4Pool, loadUniv4FluidRoutes, parseChainAddressLists,
  strictChainId, univ4FluidLiveSpec,
} from "./univ4_fluid_live_plans.mjs";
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
import { SoakMetrics, elapsedMs } from "../keepers_evm/soak_metrics.mjs";
import { createEvmPushSet, drainInFlight, SHUTDOWN_DRAIN_TIMEOUT_EXIT_CODE, SHUTDOWN_DRAIN_TIMEOUT_MS, WS_CHAIN_ID_REQUEST, WS_CHAIN_ID_TIMEOUT_MS, parseExpectedChainId, wsChainIdVerdict } from "../keepers_evm/push_trigger.mjs";
import { evmStatusModeFields } from "../keepers_evm/evm_status_mode.mjs";

// Wave 61 B10: process-lifetime soak totals embedded in keeper_status.json (observation only, never raises).
const UNIV4_SOAK_METRICS = new SoakMetrics();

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

const LP_FEE_MAX_PPM = 1_000_000n; // LPFeeLibrary.MAX_LP_FEE: a 100% fee is how a hook pauses a pool

// The hook swap fee a hop declares (ppm, or null): one reader for the gate, the hydration and the plans.
export { hopHookFeePpm };

// The beforeSwap (LP fee override) part only, or null when none is stated or it cannot be read (the gate refuses it).
function statedBeforeSwapFeePpm(hop) {
  try {
    return hopBeforeSwapFeePpm(hop);
  } catch {
    return null;
  }
}

// Hook flags of a hop for pricing telemetry. The hook rule itself (silence, conflicts) is enforced by the gate.
function hopHookFlags(hop) {
  try {
    return decodeUniV4HookAddressFlags(hopHookAddress(hop));
  } catch (err) {
    if (err?.code === "HOOK_UNPROVEN") return decodeUniV4HookAddressFlags(null);
    throw err;
  }
}

const hydrationFail = (code) => Object.assign(new Error(code), { code });

export function verifyScanHeadFreshness(head, { nowMs, maxHeadAgeMs = DEFAULT_UNIV4_CONFIG.maxTelemetryAgeMs } = {}) {
  const num = head?.blockNumber ?? head?.number;
  const tsMs = typeof head?.timestampMs === "bigint" ? head.timestampMs
    : typeof head?.timestampS === "bigint" ? head.timestampS * 1000n
      : typeof head?.timestamp === "bigint" ? head.timestamp * 1000n : null;
  const ageMs = tsMs === null ? null : BigInt(Math.floor(nowMs)) - tsMs;
  if (typeof num !== "bigint" || num <= 0n || ageMs === null || ageMs < -2_000n || ageMs > BigInt(maxHeadAgeMs)) {
    throw hydrationFail("SCAN_HEAD_STALE");
  }
  return head;
}

/**
 * Live on-chain Multicall3 pool-slot (`StateView.getSlot0` + `getLiquidity` + `StateView.poolManager()`) and V4
 * hook-flag hydration path, quorum-attested across >=2 distinct providers at a canonical pinned blockHash and stamped
 * strictly with the attested block's timestamp (never the PC clock).
 */
export async function hydrateUniV4OpportunitiesFromMulticall({
  rpc = null, providers = null, stateViewAddress, poolManagerAddress = null, chainId = 1, quorum = 2,
  maxHeadAgeMs = DEFAULT_UNIV4_CONFIG.maxTelemetryAgeMs, maxHeadSpreadBlocks = 2n,
  opportunities = [], blockTag: _unusedLegacyBlockTag = "latest", nowMs = Date.now(), env = process.env,
} = {}) {
  enforceDisarmedMode(env);
  if (!Array.isArray(opportunities) || opportunities.length === 0) {
    return { opportunities: [], hydratedPools: 0, failedPools: 0, queriedPoolIds: [] };
  }
  if (!Array.isArray(providers) && (!rpc || (typeof rpc.multicall3 !== "function" && typeof rpc.call !== "function" && !Array.isArray(rpc.providers)))) {
    throw new TypeError("hydrateUniV4OpportunitiesFromMulticall requires providers or a read-only rpc client");
  }
  if (typeof stateViewAddress !== "string" || !ADDRESS_HEX_RE.test(stateViewAddress)) {
    throw new RangeError("stateViewAddress must be a valid 0x-prefixed 20-byte address");
  }
  const stateView = normalizeAddress(stateViewAddress, "stateViewAddress");
  if (stateView === ZERO_ADDRESS) throw new RangeError("stateViewAddress must be non-zero");
  const effectiveChainId = strictChainId(chainId) ?? (() => { throw new RangeError("invalid hydration chainId"); })();
  const batchExpectedManager = poolManagerAddress !== null && poolManagerAddress !== undefined
    ? normalizeAddress(poolManagerAddress, "poolManagerAddress") : (FLUID_VAULT_REGISTRY[effectiveChainId]?.manager ?? null);
  if (batchExpectedManager === ZERO_ADDRESS) throw new RangeError("poolManagerAddress must be non-zero");

  const uniqueIds = [];
  const seen = new Set();
  const poolKeyFees = new Map(); // poolId -> PoolKey.fee (the only place the dynamic-fee flag lives)
  for (const opp of opportunities) {
    for (const hop of opp?.hops ?? []) {
      if (String(hop?.venue || "univ4").toLowerCase() !== "univ4") continue;
      const pid = hop.onChainPoolId ?? hop.poolId;
      if (typeof pid === "string" && isValidBytes32(pid)) {
        const lower = pid.toLowerCase();
        const keyFee = hop.poolKey?.fee ?? hop.poolKeyFee ?? null;
        try {
          if (keyFee !== null && keyFee !== undefined && !poolKeyFees.has(lower)) poolKeyFees.set(lower, BigInt(keyFee));
        } catch {
          // a malformed fee leaves the pool's key fee unknown: its hops fail closed below
        }
        if (!seen.has(lower)) {
          seen.add(lower);
          uniqueIds.push(lower);
        }
      }
    }
  }

  const stateById = new Map();
  let blockTimestampMs = null; let stamp = {}; let onChainManager = null; let baseFeePerGasWei = null; let pinMaxAgeMs = null;
  if (uniqueIds.length > 0) {
    const session = await openPinnedQuorumSession({
      providers, rpc, chainId: effectiveChainId, quorum, maxHeadAgeMs, maxHeadSpreadBlocks, ns: "HYDRATION", nowMs,
    });
    const calls = [
      { target: stateView, allowFailure: true, callData: LIVE_FEED_SELECTORS.poolManager },
      ...uniqueIds.flatMap((id) => [STATE_VIEW_GET_SLOT0_SELECTOR, STATE_VIEW_GET_LIQUIDITY_SELECTOR].map((sel) =>
        ({ target: stateView, allowFailure: true, callData: encodeCall(sel, padBytes32(id)) }))),
    ];
    const { rows, attested } = await session.readBatch(calls);
    try {
      if (!rows[0]?.success || typeof rows[0].returnData !== "string" || rows[0].returnData.length < 66) throw new Error();
      onChainManager = decodeAddressAt(rows[0].returnData, 0);
    } catch { throw hydrationFail("STATE_VIEW_MANAGER_MISMATCH"); }
    if (onChainManager === ZERO_ADDRESS || (batchExpectedManager !== null && onChainManager !== batchExpectedManager)) {
      throw hydrationFail("STATE_VIEW_MANAGER_MISMATCH");
    }
    blockTimestampMs = attested.timestampS * 1000n; baseFeePerGasWei = attested.baseFeePerGasWei;
    pinMaxAgeMs = typeof session.maxPinAgeMs === "bigint" ? session.maxPinAgeMs : null; // #817: the bound the pin already met
    stamp = { blockNumber: attested.number, blockHash: session.pin.hash };
    uniqueIds.forEach((id, i) => {
      const s0 = rows[1 + i * 2]; const lq = rows[2 + i * 2];
      const slot0 = s0?.success ? decodeUniV4Slot0(s0.returnData, { poolKeyFee: poolKeyFees.get(id) ?? null }) : null;
      let liquidity = null;
      if (lq?.success) { try { const w = decodeUint256At(lq.returnData, 0); if (w <= MAX_UINT128) liquidity = w; } catch { liquidity = null; } }
      stateById.set(id, { poolId: id, ok: Boolean(slot0 && liquidity !== null), slot0, liquidity });
    });
  }

  let hydratedPools = 0;
  let failedPools = 0;
  const expectedManagerForOpp = (opp) => {
    const raw = opp?.poolManager ?? (opp?.execution?.poolManager ?? null);
    return raw !== null && raw !== undefined ? normalizeAddress(raw, "opportunity poolManager") : batchExpectedManager;
  };

  const hydrateOne = (opp) => {
    let oppTouched = false;
    let freshHops = 0;
    const hops = (opp?.hops ?? []).map((hop) => {
      const hookFlags = hopHookFlags(hop);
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
      // Wave 58: the dynamic-fee flag comes from PoolKey.fee (slot0.lpFee is the current fee, never flagged).
      const keyFeeUnknown = st.slot0.isDynamicFeeHook === null;
      const missingDynFee =
        st.slot0.isDynamicFeeHook === true &&
        hop.beforeSwapFeePpm === undefined &&
        hop.beforeSwapFeeBps === undefined;
      // The PoolKey fee must be one a pool can have, must be the fee this hop declares, must hash to the hop's pool
      // id when the hop carries a whole key, and on a static pool must equal slot0.lpFee (only a dynamic pool's
      // lpFee can differ from its key). A 100% lpFee is a paused pool.
      const keyFee = st.slot0.poolKeyFee;
      const ownKeyFee = hop.poolKey?.fee ?? hop.poolKeyFee;
      let keyError = null;
      try {
        hopV4Pool(hop);
      } catch (err) {
        if (String(err?.code).startsWith("POOL_KEY_")) keyError = err.code;
      }
      if (keyError === null && !keyFeeUnknown) {
        if (ownKeyFee !== undefined && ownKeyFee !== null && BigInt(ownKeyFee) !== keyFee) keyError = "POOL_KEY_FEE_CONFLICT";
        else if (keyFee > LP_FEE_MAX_PPM && keyFee !== LP_FEE_DYNAMIC_FLAG) keyError = "POOL_KEY_FEE_INVALID";
        else if (st.slot0.lpFee >= LP_FEE_MAX_PPM) keyError = "POOL_PAUSED_LP_FEE_100PCT";
        else if (st.slot0.isDynamicFeeHook !== true && st.slot0.lpFee !== keyFee) keyError = "POOL_KEY_FEE_SLOT0_MISMATCH";
      }
      const hydrationError = keyFeeUnknown
        ? "POOL_KEY_FEE_UNKNOWN_DYNAMIC_FLAG_UNVERIFIED"
        : keyError ?? (missingDynFee ? "DYNAMIC_FEE_HOOK_MISSING_BEFORE_SWAP_FEE" : null);
      const okHop = hydrationError === null && spotPriceWad > 0n;
      if (okHop) freshHops++;
      // A dynamic pool charges the fee its hook last wrote (slot0.lpFee), not the number in the feed. Price and gate
      // with the higher of the two: a hook override can raise the fee above slot0, the feed can never lower it.
      let liveFee = {};
      // Compared with the beforeSwap (LP fee) part only: an afterSwap fee is charged on top and stays as stated.
      const statedLpFee = statedBeforeSwapFeePpm(hop);
      if (st.slot0.isDynamicFeeHook === true && !missingDynFee && statedLpFee !== null && st.slot0.lpFee > statedLpFee) {
        liveFee = { beforeSwapFeePpm: st.slot0.lpFee, beforeSwapFeeBps: undefined };
      }
      return {
        ...hop,
        ...liveFee,
        spotPriceWad,
        poolLiquidityInWad: st.liquidity > 0n ? st.liquidity : (hop.poolLiquidityInWad ?? 0n),
        poolKeyFee: st.slot0.poolKeyFee,
        // static pool: PoolKey.fee == slot0.lpFee; dynamic pool: the hook-written current fee lives in slot0.lpFee
        baseLpFeePpm: st.slot0.lpFee,
        isDynamicFeeHook: st.slot0.isDynamicFeeHook === true,
        sqrtPriceX96: st.slot0.sqrtPriceX96,
        liquidity: st.liquidity,
        onChainTick: st.slot0.tick,
        onChainProtocolFee: st.slot0.protocolFee,
        hookFlags,
        hydratedOnChain: okHop,
        ...(okHop ? { ...stamp, timestampMs: blockTimestampMs } : {}),
        ...(hydrationError ? { onChainHydrationError: hydrationError } : {}),
      };
    });
    if (oppTouched) {
      if (opp?.chainId !== undefined && opp?.chainId !== null && strictChainId(opp.chainId) !== effectiveChainId) {
        throw hydrationFail("HYDRATION_CHAIN_MISMATCH");
      }
      const oppExpectedManager = expectedManagerForOpp(opp);
      if (!oppExpectedManager || onChainManager !== oppExpectedManager) {
        throw hydrationFail("STATE_VIEW_MANAGER_MISMATCH");
      }
    }
    const failedHop = hops.find((h) => Boolean(h?.onChainHydrationError));
    // Wave 58: refresh the opportunity timestamp only when EVERY hop was re-read on chain now; a stale non-V4 leg
    // keeps the opportunity's original (stale) timestamp so the freshness gate still rejects it.
    const allHopsFresh = hops.length > 0 && freshHops === hops.length;
    return oppTouched
      ? {
          ...opp,
          ...stamp,
          ...(allHopsFresh ? { timestampMs: blockTimestampMs, ...(pinMaxAgeMs !== null ? { [PIN_MAX_TELEMETRY_AGE]: pinMaxAgeMs } : {}) } : {}),
          hops,
          ...(failedHop ? { onChainHydrationError: failedHop.onChainHydrationError } : {}),
        }
      : { ...opp, hops };
  };
  // One malformed hop fails its own opportunity closed; it never throws out of the hydration of the others.
  const hydrated = opportunities.map((opp) => {
    try {
      return hydrateOne(opp);
    } catch (err) {
      if (err?.code === "STATE_VIEW_MANAGER_MISMATCH" || err?.code === "HYDRATION_CHAIN_MISMATCH") {
        return { ...opp, onChainHydrationError: err.code };
      }
      return { ...opp, onChainHydrationError: `HOP_MALFORMED_${err?.code ?? "FIELD"}` };
    }
  });

  return {
    opportunities: hydrated,
    hydratedPools,
    failedPools,
    queriedPoolIds: uniqueIds,
    ...(uniqueIds.length > 0 ? { ...stamp, timestampMs: blockTimestampMs, baseFeePerGasWei, providersAgreed: quorum } : {}),
  };
}

export const NATIVE_ADDON_SPECIFIERS = Object.freeze(["../rust/apex-napi/index.mjs"]);
export const NATIVE_DISABLE_SWITCH = "APEX_NAPI_DISABLE";
export const RUST_CORE_SWITCH = "APEX_RUST_CORE";
export const MC_Q96_SHIFT = 96n;
export const MC_MIN_SQRT_PRICE_X96 = 4_295_128_739n;
export const MC_MAX_SQRT_PRICE_X96 = 170_141_183_460_469_231_731_687_303_715_884_105_727n;
export const MC_MAX_TICKS = 1_024;
export const MULTICHAIN_AMM_CONTRACT_VERSION = 2;
export const MULTICHAIN_AMM_CONTRACT = [
  `multichain_amm/${MULTICHAIN_AMM_CONTRACT_VERSION}`,
  "MC_Q64_SHIFT=64",
  "MC_Q96_SHIFT=96",
  "MC_MIN_SQRT_PRICE_X96=4295128739",
  "MC_MAX_SQRT_PRICE_X96=170141183460469231731687303715884105727",
  "MC_FEE_PPM_DENOM=1000000",
  "MC_MIN_COINS=2",
  "MC_MAX_COINS=4",
  "MC_CURVE_A_PRECISION=100",
  "MC_CURVE_MAX_A_PRECISE=100000000",
  "MC_CURVE_MAX_ITERATIONS=255",
  "MC_CURVE_MAX_OFFPEG_MULTIPLIER_PPM=100000000",
  "MC_WOOFI_SCALE=1000000000000000000",
  "MC_WOOFI_FEE_RATE_DENOM=100000",
  "MC_MAX_TICKS=1024",
  "MC_MAX_LEVELS=1024",
  "MC_MIN_HOPS=2",
  "MC_MAX_HOPS=4",
  "MC_GOLDEN_NUM=618033988749",
  "MC_GOLDEN_DEN=1000000000000",
  "MC_SEARCH_BRUTE_WIDTH=4",
].join(";");

const MC_Q96_MASK = (1n << MC_Q96_SHIFT) - 1n;
const I128_MIN = -(1n << 127n);
const I128_MAX = (1n << 127n) - 1n;

function ceilDivPos(a, d) {
  if (a === 0n) return 0n;
  return (a + d - 1n) / d;
}

function toStrictU128Val(v, label) {
  let n;
  if (typeof v === "bigint") n = v;
  else if (typeof v === "string" && /^\d{1,40}$/.test(v.trim())) n = BigInt(v.trim());
  else if (typeof v === "number" && Number.isSafeInteger(v) && v >= 0) n = BigInt(v);
  else throw new RangeError(`invalid u128 ${label}`);
  if (n < 0n || n > MAX_UINT128) throw new RangeError(`${label} out of u128 range`);
  return n;
}

function toStrictI128Val(v, label) {
  let n;
  if (typeof v === "bigint") n = v;
  else if (typeof v === "string" && /^-?\d{1,40}$/.test(v.trim())) n = BigInt(v.trim());
  else if (typeof v === "number" && Number.isSafeInteger(v)) n = BigInt(v);
  else throw new RangeError(`invalid i128 ${label}`);
  if (n < I128_MIN || n > I128_MAX) throw new RangeError(`${label} out of i128 range`);
  return n;
}

function sqrtX96InRange(v) {
  return v >= MC_MIN_SQRT_PRICE_X96 && v <= MC_MAX_SQRT_PRICE_X96;
}

/** Exact nested Q64.96 token0 delta matching `rust/apex-core/src/multichain_amm.rs::delta_0_x96`. */
function delta0X96(lo, hi, liquidity, roundUp) {
  if (lo === hi) return 0n;
  const num = (liquidity * (hi - lo)) << MC_Q96_SHIFT;
  const y = roundUp ? ceilDivPos(num, hi) : num / hi;
  const q = roundUp ? ceilDivPos(y, lo) : y / lo;
  if (q > MAX_UINT128) return null;
  return q;
}

/** Exact Q64.96 token1 delta matching `rust/apex-core/src/multichain_amm.rs::delta_1_x96`. */
function delta1X96(lo, hi, liquidity, roundUp) {
  if (lo === hi) return 0n;
  const n = liquidity * (hi - lo);
  const q = n >> MC_Q96_SHIFT;
  const out = roundUp && (n & MC_Q96_MASK) !== 0n ? q + 1n : q;
  if (out > MAX_UINT128) return null;
  return out;
}

/** Exact Q64.96 next sqrt price matching `rust/apex-core/src/multichain_amm.rs::next_sqrt_x96_from_input`. */
function nextSqrtX96FromInput(s, liquidity, amount, zeroForOne) {
  if (amount === 0n) return s;
  if (zeroForOne) {
    const l96 = liquidity << MC_Q96_SHIFT;
    const num = l96 * s;
    const den = l96 + amount * s;
    const nxt = ceilDivPos(num, den);
    return nxt <= MAX_UINT128 ? nxt : null;
  }
  const nxt = s + ((amount << MC_Q96_SHIFT) / liquidity);
  return nxt <= MAX_UINT128 ? nxt : null;
}

function normalizeEvmTicks(rawTicks) {
  if (!Array.isArray(rawTicks) || rawTicks.length > MC_MAX_TICKS) {
    throw new RangeError("ticks must be an array of at most 1024 entries");
  }
  return rawTicks.map((t, i) => {
    if (Array.isArray(t) && t.length === 2) {
      return [toStrictU128Val(t[0], `ticks[${i}][0]`), toStrictI128Val(t[1], `ticks[${i}][1]`)];
    }
    if (t && typeof t === "object") {
      return [
        toStrictU128Val(t.sqrt_price_x96 ?? t.sqrtPriceX96, `ticks[${i}].sqrt_price_x96`),
        toStrictI128Val(t.liquidity_net ?? t.liquidityNet, `ticks[${i}].liquidity_net`),
      ];
    }
    throw new RangeError(`invalid EVM tick at index ${i}`);
  });
}

/**
 * Exact bit-for-bit JS BigInt twin of `rust/apex-napi::mc_evm_v3_v4_quote`
 * (`rust/apex-core/src/multichain_amm.rs::evm_v3_v4_quote`).
 */
export function quoteEvmV3V4ExactTwin(amountIn, rawPool) {
  const amt = toStrictU128Val(amountIn, "amount_in");
  if (!rawPool || typeof rawPool !== "object") {
    throw new RangeError("EVM V3/V4 pool must be an object");
  }
  const s0 = toStrictU128Val(rawPool.sqrt_price_x96 ?? rawPool.sqrtPriceX96, "sqrt_price_x96");
  const liq0 = toStrictU128Val(rawPool.liquidity, "liquidity");
  const zeroForOne = rawPool.zero_for_one ?? rawPool.zeroForOne;
  if (typeof zeroForOne !== "boolean") throw new RangeError("zero_for_one must be a boolean");
  const feePpm = toStrictU128Val(rawPool.fee_ppm ?? rawPool.feePpm, "fee_ppm");
  const hookFeePpm = toStrictU128Val(rawPool.hook_fee_ppm ?? rawPool.hookFeePpm ?? 0n, "hook_fee_ppm");
  const limitRaw = rawPool.sqrt_price_limit_x96 ?? rawPool.sqrtPriceLimitX96;
  const limit = toStrictU128Val(limitRaw, "sqrt_price_limit_x96");
  const ticks = normalizeEvmTicks(rawPool.ticks ?? []);

  if (!sqrtX96InRange(s0)) throw new RangeError("sqrt_price_x96 out of range");
  if (!sqrtX96InRange(limit) || (zeroForOne ? limit >= s0 : limit <= s0)) {
    throw new RangeError("sqrt_price_limit_x96 must lie in range, beyond sqrt_price_x96 in the swap's direction");
  }
  const totalFeePpm = feePpm + hookFeePpm;
  if (totalFeePpm >= MC_FEE_PPM) {
    throw new RangeError("total fee (fee_ppm + hook_fee_ppm) must be below 1,000,000");
  }
  let prev = s0;
  for (let idx = 0; idx < ticks.length; idx += 1) {
    const v = ticks[idx][0];
    if (!sqrtX96InRange(v)) throw new RangeError("tick sqrt_price_x96 out of range");
    const ordered = zeroForOne ? (idx === 0 ? v <= prev : v < prev) : v > prev;
    if (!ordered) throw new RangeError("ticks must run strictly in the swap's direction from sqrt_price_x96");
    prev = v;
  }

  let s = s0;
  let liquidity = liq0;
  let remaining = amt;
  let used = 0n;
  let feeTotal = 0n;
  let hookFeeTotal = 0n;
  let outTotal = 0n;
  let i = 0;

  while (remaining > 0n && s !== limit) {
    const tick =
      i < ticks.length && (zeroForOne ? ticks[i][0] >= limit : ticks[i][0] <= limit)
        ? ticks[i]
        : null;
    const target = tick === null ? limit : tick[0];
    if (target !== s && liquidity === 0n) {
      if (tick === null) throw new RangeError("zero liquidity where input remains");
      s = target;
    } else if (target !== s) {
      const lessFee = (remaining * (MC_FEE_PPM - totalFeePpm)) / MC_FEE_PPM;
      const toTarget = zeroForOne
        ? delta0X96(target, s, liquidity, true)
        : delta1X96(s, target, liquidity, true);
      const reached = toTarget !== null && toTarget <= lessFee;
      const next = reached
        ? target
        : nextSqrtX96FromInput(s, liquidity, lessFee, zeroForOne);
      const loBound = s < target ? s : target;
      const hiBound = s > target ? s : target;
      if (next === null || next < loBound || next > hiBound) {
        throw new RangeError("internal: a proved invariant failed");
      }
      const stepIn = reached
        ? toTarget
        : zeroForOne
          ? delta0X96(next, s, liquidity, true)
          : delta1X96(s, next, liquidity, true);
      if (stepIn === null || stepIn > remaining) {
        throw new RangeError("internal: a proved invariant failed");
      }
      const stepOut = zeroForOne
        ? delta1X96(next, s, liquidity, false)
        : delta0X96(s, next, liquidity, false);
      if (stepOut === null) throw new RangeError("overflow: a value does not fit its integer type");
      const stepFee =
        next !== target
          ? remaining - stepIn
          : ceilDivPos(stepIn * totalFeePpm, MC_FEE_PPM - totalFeePpm);
      if (stepIn + stepFee > remaining) {
        throw new RangeError("internal: a proved invariant failed");
      }
      let stepHookFee = 0n;
      if (hookFeePpm > 0n && stepFee > 0n) {
        const hf = ceilDivPos(stepFee * hookFeePpm, totalFeePpm);
        stepHookFee = hf < stepFee ? hf : stepFee;
      }
      const spent = stepIn + stepFee;
      remaining -= spent;
      used += spent;
      feeTotal += stepFee;
      hookFeeTotal += stepHookFee;
      outTotal += stepOut;
      if (outTotal > MAX_UINT128) throw new RangeError("overflow: a value does not fit its integer type");
      s = next;
    }
    if (tick !== null && s === target) {
      const net = tick[1];
      liquidity = zeroForOne ? liquidity - net : liquidity + net;
      if (liquidity < 0n || liquidity > MAX_UINT128) {
        throw new RangeError("crossing a tick drives liquidity out of range");
      }
      i += 1;
    }
  }

  return {
    amount_in_used: used,
    fee: feeTotal,
    hook_fee: hookFeeTotal,
    amount_out: outTotal,
    sqrt_price_end_x96: s,
    liquidity_end: liquidity,
    ticks_crossed: BigInt(i),
    exhausted: remaining > 0n,
  };
}

// -----------------------------------------------------------------------------
// Auto-Loaded `rust/apex-napi/index.mjs` Fail-Closed Bridge Cache
// -----------------------------------------------------------------------------

let autoApexNapiBridge = null;
let autoApexNapiReason = "native addon not probed";

function verifyEvmAddonContract(mod, { requireNativeLoaded = false } = {}) {
  if (!mod || typeof mod !== "object") return { ok: false, reason: "addon must be an object", verifiedContract: false };
  if (requireNativeLoaded ? mod.nativeLoaded !== true : "nativeLoaded" in mod && mod.nativeLoaded !== true) {
    return { ok: false, reason: `native binary not loaded (${String(mod.loadReason ?? "unavailable")})`, verifiedContract: false };
  }
  const hasFn = typeof mod.mc_evm_v3_v4_quote === "function" || typeof mod.mcEvmV3V4Quote === "function";
  if (!hasFn) return { ok: false, reason: "missing mc_evm_v3_v4_quote export", verifiedContract: false };
  if (typeof mod.multichain_amm_contract === "function") {
    let actual = null;
    try {
      actual = String(mod.multichain_amm_contract());
    } catch {
      actual = null;
    }
    if (actual !== MULTICHAIN_AMM_CONTRACT) {
      return { ok: false, reason: "multichain_amm_contract mismatch (stale native binary)", verifiedContract: false };
    }
    return { ok: true, reason: "native addon contract verified", verifiedContract: true };
  }
  if (requireNativeLoaded) {
    return { ok: false, reason: "missing multichain_amm_contract export", verifiedContract: false };
  }
  return { ok: true, reason: "custom native addon injected", verifiedContract: false };
}

async function loadDefaultQuoteAddon() {
  try {
    const napiUrl = new URL(NATIVE_ADDON_SPECIFIERS[0], import.meta.url);
    if (fs.existsSync(fileURLToPath(napiUrl))) {
      const mod = await import(napiUrl.href);
      const check = verifyEvmAddonContract(mod, { requireNativeLoaded: true });
      if (check.ok) {
        autoApexNapiBridge = mod;
        autoApexNapiReason = check.reason;
      } else {
        autoApexNapiBridge = null;
        autoApexNapiReason = check.reason;
      }
    } else {
      autoApexNapiReason = "native addon not built (rust/apex-napi absent)";
    }
  } catch (err) {
    autoApexNapiBridge = null;
    autoApexNapiReason = errText(err, 120);
  }
}

if (!process.env.UNIV4_FLUID_LIVE_ARMED || process.env.UNIV4_FLUID_LIVE_ARMED === "0") await loadDefaultQuoteAddon();

/**
 * Optional Rust N-API `mc_evm_v3_v4_quote` hook matching `rust/apex-core/src/multichain_amm.rs`.
 * Auto-discovers `../rust/apex-napi/index.mjs` (honoring `APEX_NAPI_DISABLE=1` and `APEX_RUST_CORE=0`,
 * verifying `nativeLoaded === true` and `MULTICHAIN_AMM_CONTRACT` parity verbatim) and fails closed
 * cleanly to exact BigInt JS (`quoteEvmV3V4ExactTwin` for Q64.96 pools, `defaultUniV4FluidHopQuote`
 * for non-Q96 / fallback hops). Zero external npm dependencies.
 */
export function createEvmV3V4QuoteHook({
  nativeAddon = null,
  addonPath = null,
  env = process.env,
  requireVerifiedAddon = false,
} = {}) {
  enforceDisarmedMode(env);
  const disabledByEnv = env?.[NATIVE_DISABLE_SWITCH] === "1" || env?.[RUST_CORE_SWITCH] === "0";
  let loadedAddon = null;
  let loadError = null;
  let loadReason = "exact JS twin decides";
  let isContractVerifiedNative = false;
  const resolvedPath = addonPath || env?.UNIV4_FLUID_RUST_NAPI_PATH || null;

  if (nativeAddon) {
    const check = verifyEvmAddonContract(nativeAddon, { requireNativeLoaded: false });
    if (check.ok) {
      loadedAddon = nativeAddon;
      loadReason = check.reason;
      isContractVerifiedNative = check.verifiedContract;
    } else {
      loadError = check.reason;
      loadReason = check.reason;
    }
  } else if (disabledByEnv) {
    loadReason =
      env?.[NATIVE_DISABLE_SWITCH] === "1"
        ? `disabled (${NATIVE_DISABLE_SWITCH}=1): exact JS twin decides`
        : `switched off (${RUST_CORE_SWITCH}=0): exact JS twin decides`;
  } else if (resolvedPath) {
    try {
      const req = createRequire(import.meta.url);
      const loaded = req(path.resolve(String(resolvedPath)));
      const check = verifyEvmAddonContract(loaded, { requireNativeLoaded: requireVerifiedAddon });
      if (check.ok) {
        loadedAddon = loaded;
        loadReason = check.reason;
        isContractVerifiedNative = check.verifiedContract;
      } else {
        loadError = check.reason;
        loadReason = check.reason;
      }
    } catch (err) {
      loadError = errText(err, 160);
      loadReason = loadError;
      loadedAddon = null;
    }
  } else if (autoApexNapiBridge) {
    loadedAddon = autoApexNapiBridge;
    loadReason = autoApexNapiReason;
    isContractVerifiedNative = true;
  } else {
    loadReason = autoApexNapiReason;
  }

  const nativeFn =
    loadedAddon && typeof loadedAddon.mc_evm_v3_v4_quote === "function"
      ? loadedAddon.mc_evm_v3_v4_quote.bind(loadedAddon)
      : loadedAddon && typeof loadedAddon.mcEvmV3V4Quote === "function"
        ? loadedAddon.mcEvmV3V4Quote.bind(loadedAddon)
        : null;

  let nativeCalls = 0;
  let twinCalls = 0;
  let fallbacks = 0;

  function toBigIntStrict(v) {
    if (typeof v === "bigint" && v >= 0n) return v;
    if (typeof v === "string" && /^\d{1,78}$/.test(v)) return BigInt(v);
    if (typeof v === "number" && Number.isSafeInteger(v) && v >= 0) return BigInt(v);
    return null;
  }

  function parseNativeEvmQuote(out) {
    if (Array.isArray(out) && out.length >= 8) {
      const amountInUsed = toBigIntStrict(out[0]);
      const fee = toBigIntStrict(out[1]);
      const hookFee = toBigIntStrict(out[2]);
      const amountOut = toBigIntStrict(out[3]);
      const sqrtPriceEndX96 = toBigIntStrict(out[4]);
      const liquidityEnd = toBigIntStrict(out[5]);
      const ticksCrossed = toBigIntStrict(out[6]);
      if (
        amountInUsed !== null &&
        fee !== null &&
        hookFee !== null &&
        amountOut !== null &&
        sqrtPriceEndX96 !== null &&
        liquidityEnd !== null &&
        ticksCrossed !== null
      ) {
        return {
          amountInUsed,
          fee,
          hookFee,
          amountOut,
          sqrtPriceEndX96,
          liquidityEnd,
          ticksCrossed: Number(ticksCrossed),
          exhausted: Boolean(out[7]),
          engine: "rust_napi",
        };
      }
      return null;
    }
    if (out && typeof out === "object") {
      const amountInUsed = toBigIntStrict(out.amount_in_used ?? out.amountInUsed);
      const fee = toBigIntStrict(out.fee);
      const hookFee = toBigIntStrict(out.hook_fee ?? out.hookFee ?? 0n);
      const amountOut = toBigIntStrict(out.amount_out ?? out.amountOut);
      const sqrtPriceEndX96 = toBigIntStrict(out.sqrt_price_end_x96 ?? out.sqrtPriceEndX96);
      const liquidityEnd = toBigIntStrict(out.liquidity_end ?? out.liquidityEnd);
      const ticksCrossed = toBigIntStrict(out.ticks_crossed ?? out.ticksCrossed ?? 0n);
      if (
        amountInUsed !== null &&
        fee !== null &&
        hookFee !== null &&
        amountOut !== null &&
        sqrtPriceEndX96 !== null &&
        liquidityEnd !== null &&
        ticksCrossed !== null
      ) {
        return {
          amountInUsed,
          fee,
          hookFee,
          amountOut,
          sqrtPriceEndX96,
          liquidityEnd,
          ticksCrossed: Number(ticksCrossed),
          exhausted: Boolean(out.exhausted),
          engine: "rust_napi",
        };
      }
    }
    return null;
  }

  /**
   * Direct `mc_evm_v3_v4_quote(amountIn, pool)` wrapper executing on compiled Rust N-API when loaded,
   * otherwise on bit-exact JS BigInt twin `quoteEvmV3V4ExactTwin` (0 bit-level mismatches).
   */
  function quotePool(amountIn, rawPool) {
    const amt = toStrictU128Val(amountIn, "amount_in");
    const zeroForOne = Boolean(rawPool.zero_for_one ?? rawPool.zeroForOne);
    const sqrtP = toStrictU128Val(rawPool.sqrt_price_x96 ?? rawPool.sqrtPriceX96, "sqrt_price_x96");
    const liq = toStrictU128Val(rawPool.liquidity, "liquidity");
    const feePpm = toStrictU128Val(rawPool.fee_ppm ?? rawPool.feePpm, "fee_ppm");
    const hookFeePpm = toStrictU128Val(rawPool.hook_fee_ppm ?? rawPool.hookFeePpm ?? 0n, "hook_fee_ppm");
    const rawLimit = rawPool.sqrt_price_limit_x96 ?? rawPool.sqrtPriceLimitX96;
    const limit =
      rawLimit !== undefined && rawLimit !== null && BigInt(rawLimit) > 0n
        ? toStrictU128Val(rawLimit, "sqrt_price_limit_x96")
        : zeroForOne
          ? MC_MIN_SQRT_PRICE_X96
          : MC_MAX_SQRT_PRICE_X96;
    const ticks = normalizeEvmTicks(rawPool.ticks ?? []);
    const poolObj = {
      sqrt_price_x96: sqrtP,
      liquidity: liq,
      ticks,
      zero_for_one: zeroForOne,
      fee_ppm: feePpm,
      hook_fee_ppm: hookFeePpm,
      sqrt_price_limit_x96: limit,
    };

    if (nativeFn !== null) {
      const out = nativeFn(amt, poolObj);
      const parsed = parseNativeEvmQuote(out);
      if (parsed !== null) {
        nativeCalls += 1;
        return parsed;
      }
    }

    twinCalls += 1;
    const t = quoteEvmV3V4ExactTwin(amt, poolObj);
    return {
      amountInUsed: t.amount_in_used,
      fee: t.fee,
      hookFee: t.hook_fee,
      amountOut: t.amount_out,
      sqrtPriceEndX96: t.sqrt_price_end_x96,
      liquidityEnd: t.liquidity_end,
      ticksCrossed: Number(t.ticks_crossed),
      exhausted: t.exhausted,
      engine: "bigint_js_exact",
    };
  }

  function quoteHop(hop, amountInWad) {
    const amt = toStrictBigInt(amountInWad, "amountInWad", { min: 1n });
    const venue = String(hop?.venue || "univ4").toLowerCase();
    const isQ96Hop =
      (venue === "univ4" || venue === "univ3") &&
      hop?.sqrtPriceX96 !== undefined &&
      hop?.sqrtPriceX96 !== null &&
      amt <= MAX_UINT128;

    if (isQ96Hop) {
      try {
        const sqrtP = toStrictBigInt(hop.sqrtPriceX96, "hop.sqrtPriceX96", { min: 1n });
        const liq = toStrictBigInt(hop.liquidity ?? hop.poolLiquidityInWad ?? 0n, "hop.liquidity", { min: 0n });
        if (sqrtX96InRange(sqrtP) && liq > 0n && liq <= MAX_UINT128) {
          const feePpm = resolveUniV4FluidEffectiveFeePpm(hop);
          const hookFeePpm = toStrictBigInt(hop.hookFeePpm ?? 0n, "hop.hookFeePpm", { min: 0n });
          const zeroForOne = hop.zeroForOne !== false;
          const rawLimit = hop.sqrtPriceLimitX96 !== undefined && hop.sqrtPriceLimitX96 !== null ? BigInt(hop.sqrtPriceLimitX96) : 0n;
          const limit =
            rawLimit > 0n && sqrtX96InRange(rawLimit)
              ? rawLimit
              : zeroForOne
                ? MC_MIN_SQRT_PRICE_X96
                : MC_MAX_SQRT_PRICE_X96;
          const ticks = normalizeEvmTicks(Array.isArray(hop.ticks) ? hop.ticks : []);
          const poolObj = {
            sqrt_price_x96: sqrtP,
            liquidity: liq,
            ticks,
            zero_for_one: zeroForOne,
            fee_ppm: feePpm,
            hook_fee_ppm: hookFeePpm,
            sqrt_price_limit_x96: limit,
          };

          if (nativeFn !== null) {
            const out = isContractVerifiedNative
              ? nativeFn(amt, poolObj)
              : nativeFn(amt.toString(), {
                  ...poolObj,
                  sqrtPriceX96: sqrtP.toString(),
                  zeroForOne,
                  feePpm: Number(feePpm),
                  hookFeePpm: Number(hookFeePpm),
                  sqrtPriceLimitX96: limit.toString(),
                });
            const amountOut = Array.isArray(out)
              ? toBigIntStrict(out[3])
              : toBigIntStrict(out?.amountOut ?? out?.amount_out);
            const exhausted = Array.isArray(out) ? Boolean(out[7]) : Boolean(out?.exhausted);
            if (amountOut !== null && amountOut > 0n && !exhausted) {
              nativeCalls += 1;
              return amountOut;
            }
          } else {
            const t = quoteEvmV3V4ExactTwin(amt, poolObj);
            if (t.amount_out > 0n && !t.exhausted) {
              twinCalls += 1;
              fallbacks += 1;
              return t.amount_out;
            }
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
    nativeLoaded: nativeFn !== null,
    loadError,
    loadReason,
    contract: MULTICHAIN_AMM_CONTRACT,
    quotePool,
    quoteHop,
    stats: () => ({
      engine: nativeFn ? "rust_napi_with_bigint_fallback" : "bigint_js_exact",
      nativeAvailable: nativeFn !== null,
      nativeLoaded: nativeFn !== null,
      nativeCalls,
      twinCalls,
      fallbacks,
      loadError,
      loadReason,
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
  enforceDisarmedMode(env);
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
      onError({ endpoint: ep.redacted, error: errText(err, 160) });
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
      onHead({ endpoint: ep.redacted, number, timestampS, baseFeePerGas, hash });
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

// A USD profit floor must be a positive amount: "0" would let the signer send at 1 wei of net profit.
function usdFloorMicros(env, name, fallback) {
  const micros = parseDecimalToBigInt(env[name] || fallback, 6);
  if (micros <= 0n) throw new RangeError(`${name} must be a positive USD amount`);
  return micros;
}

function scanChainIdFromEnv(env) {
  const raw = env.UNIV4_FLUID_SCAN_CHAIN_ID;
  if (raw === undefined || raw === null || String(raw).trim() === "") return 1;
  const id = strictChainId(String(raw).trim());
  if (id === null) throw new RangeError("UNIV4_FLUID_SCAN_CHAIN_ID must be a positive decimal chain id");
  return id;
}

/**
 * W69: the live UniV4 cycle feed (univ4_hook_live_feed.mjs) replaces UNIV4_OPPORTUNITIES_JSON when
 * UNIV4_HOOK_LIVE_FEED_JSON is set. It reads over the scan list (UNIV4_FLUID_RPC_URLS): its chain must be the scan
 * chain and the list must hold at least `quorum` distinct providers, one client per provider. Both feeds at once refuse.
 */
function hookLiveFeedFromEnv(env, rpcUrls, scanChainId, fileRows) {
  const raw = parseJsonEnv(env.UNIV4_HOOK_LIVE_FEED_JSON, null, "UNIV4_HOOK_LIVE_FEED_JSON");
  if (raw === null) return null;
  const config = parseUniV4HookLiveFeedConfig(raw);
  if (!Array.isArray(fileRows)) throw new RangeError("UNIV4_OPPORTUNITIES_JSON must be unset or [] when UNIV4_HOOK_LIVE_FEED_JSON is set");
  if (fileRows.length) throw new RangeError("set UNIV4_HOOK_LIVE_FEED_JSON or UNIV4_OPPORTUNITIES_JSON, not both");
  if (config.chainId !== scanChainId) throw new RangeError("UNIV4_HOOK_LIVE_FEED_JSON chainId must equal UNIV4_FLUID_SCAN_CHAIN_ID");
  const byProvider = new Map();
  for (const url of rpcUrls) if (rpcProviderKey(url) && !byProvider.has(rpcProviderKey(url))) byProvider.set(rpcProviderKey(url), url);
  if (byProvider.size < config.quorum) {
    throw new RangeError(`UNIV4_HOOK_LIVE_FEED_JSON needs UNIV4_FLUID_RPC_URLS on at least ${config.quorum} distinct providers (${byProvider.size} found)`);
  }
  return { config, providerUrls: [...byProvider.values()] };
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
    // The chain the scan RPC list serves: every endpoint in it must itself report this chain id or it is dead.
    scanChainId: scanChainIdFromEnv(env),
    // One chain per discovery config and RPC failover group. See fluid_live_discovery.mjs for deployment defaults.
    discovery: parseJsonEnv(env.UNIV4_FLUID_DISCOVERY_JSON, null, "UNIV4_FLUID_DISCOVERY_JSON"),
    discoveryRpcUrls: parseUrlList(env.UNIV4_RPC_URLS || env.UNIV4_FLUID_RPC_URLS || env.UNIV4_FLUID_RPC_URL),
    wsUrls: parseUrlList(env.UNIV4_FLUID_WS_URLS).map((u) => validateWsUrl(u).url),
    stateViewAddress:
      env.UNIV4_STATE_VIEW_ADDRESS && ADDRESS_HEX_RE.test(String(env.UNIV4_STATE_VIEW_ADDRESS).trim())
        ? String(env.UNIV4_STATE_VIEW_ADDRESS).trim().toLowerCase()
        : null,
    rustNapiPath: env.UNIV4_FLUID_RUST_NAPI_PATH ? path.resolve(String(env.UNIV4_FLUID_RUST_NAPI_PATH).trim()) : null,
    // Map(chainId -> Set): hooks the owner reviewed on that chain, and extra V4 contracts (routers, forks) on it
    hookAllowlists: parseChainAddressLists(env, "UNIV4_FLUID_HOOK_ALLOWLIST"),
    v4Contracts: parseChainAddressLists(env, "UNIV4_FLUID_V4_CONTRACTS"),
    univ4Config: {
      minNetProfitUsdMicros: usdFloorMicros(env, "UNIV4_MIN_PROFIT_USD", "1.50"),
      maxTelemetryAgeMs: BigInt(Number(env.UNIV4_MAX_TELEMETRY_AGE_MS || 15_000)),
    },
    fluidArbConfig: {
      minNetProfitUsdMicros: usdFloorMicros(env, "FLUID_ARB_MIN_PROFIT_USD", "2.00"),
      maxTelemetryAgeMs: BigInt(Number(env.FLUID_MAX_TELEMETRY_AGE_MS || 15_000)),
    },
    fluidLiqConfig: {
      minNetProfitUsdMicros: usdFloorMicros(env, "FLUID_LIQ_MIN_PROFIT_USD", "5.00"),
      maxTelemetryAgeMs: BigInt(Number(env.FLUID_MAX_TELEMETRY_AGE_MS || 20_000)),
    },
    oevConfig: {
      maxBidShareBp: BigInt(Number(env.UNIV4_FLUID_OEV_MAX_BID_SHARE_BP || 8500)),
      minProfitUsdMicros: parseDecimalToBigInt(env.UNIV4_FLUID_OEV_MIN_PROFIT_USD || "1.50", 6),
      maxOracleAgeMs: BigInt(Number(env.UNIV4_FLUID_OEV_MAX_ORACLE_AGE_MS || 5000)),
    },
    univ4Opportunities: parseJsonEnv(env.UNIV4_OPPORTUNITIES_JSON, [], "UNIV4_OPPORTUNITIES_JSON"),
    hookLiveFeed: hookLiveFeedFromEnv(env, parseUrlList(env.UNIV4_FLUID_RPC_URLS || env.UNIV4_FLUID_RPC_URL), scanChainIdFromEnv(env),
      parseJsonEnv(env.UNIV4_OPPORTUNITIES_JSON, [], "UNIV4_OPPORTUNITIES_JSON")),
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
    } else if (tok === "--sample" || tok === "--offline-sample") {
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

/** A fee-on-transfer rate in bp (0..10000): bigint, safe-integer number or decimal string; null for anything else. */
function strictFeeOnTransferBp(raw) {
  let bp = null;
  if (typeof raw === "bigint") bp = raw;
  else if (typeof raw === "number" && Number.isSafeInteger(raw)) bp = BigInt(raw);
  else if (typeof raw === "string" && /^\d{1,6}$/.test(raw.trim())) bp = BigInt(raw.trim());
  return bp !== null && bp >= 0n && bp <= 10_000n ? bp : null;
}

/**
 * Build hook-safety / OEV / revm gate inputs strictly from a candidate's own data. `revm` is only set when the
 * candidate carries a real simulation record (`cand.simulation` with `simReverted`, `gasUsed`, `blockNumber` and
 * out amounts) AND the cycle observed a real chain head (`headBlockNum`, a positive safe integer read from the
 * scan RPC); `oev` only when the candidate carries every OEV number. Never fabricates defaults.
 *
 * W69 head fail-closed: the revm pre-gate judges a simulation's block against the chain head. With no observed head
 * there is nothing to judge it against, so the simulation is NOT handed to the gate (no invented block number, no
 * `sim.blockNumber` compared against itself) and `revmProblem` is "NO_CHAIN_HEAD": the gate refuses the candidate.
 */
export function buildHookOevGateInputs(cand, { evalNowMs, headBlockNum = null, hookAllowlist = null, feedRow = null } = {}) {
  let hasHook = false;
  let hookAddress = ZERO_ADDRESS;
  let dynamicHookFeeBp = 0n;
  let everyHookAllowed = true;
  let hookProblem = null;
  const v4Pools = []; // the pools this gate evaluated: the route must touch exactly these (assertRouteV4Pools)
  // A leg pays the hook fee of every V4 hop it crosses: the capped fees ADD UP across hops (two 40 bp hooks are 80 bp).
  let capPpmSum = 0n;
  let capFeeFailed = false;
  for (const hop of candidateV4Hops(feedRow ?? cand)) {
    // always read from the hop's own hook statement: a `hookFlags` object in the feed is the candidate describing
    // itself. A hop the hook rule refuses (silent, conflicting, malformed) counts as an invalid hooked hop.
    let flags;
    let pool = null;
    try {
      pool = hopV4Pool(hop);
      v4Pools.push(pool);
      flags = decodeUniV4HookAddressFlags(pool.hook);
    } catch (err) {
      hookProblem ??= err?.code ?? "HOOK_FIELD_INVALID";
      flags = { hasHook: true, hookAddress: "invalid" };
    }
    if (flags.hasHook) {
      hasHook = true;
      hookAddress = flags.hookAddress ?? hookAddress;
      if (!hookAllowlist?.has(flags.hookAddress)) everyHookAllowed = false;
    }
    // The cap judges the fee of the pool the hop is tied to: an unknown PoolKey fee, or a dynamic flag that states no
    // number, fails the cap (hopCapFeePpm); a hop the hook rule refused already failed above.
    try {
      capPpmSum += pool ? hopCapFeePpm(hop, pool) : hopHookFeePpm(hop) ?? 0n;
    } catch (err) {
      hookProblem ??= err?.code ?? "HOOK_FEE_INVALID_OR_POOL_PAUSED";
      capFeeFailed = true; // a malformed or 100% fee fails the 50 bp cap
    }
  }
  if (capFeeFailed) dynamicHookFeeBp = 10_000n;
  else {
    const bp = (capPpmSum + 99n) / 100n;
    dynamicHookFeeBp = bp > 10_000n ? 10_000n : bp;
  }
  // A fee-on-transfer token charges on every transfer of the leg. Read from the feed row (the scanner result drops
  // it) and the candidate: bigint, safe-integer number or decimal string, 0..10000 bp; anything else fails the cap.
  let feeOnTransferBp = 0n;
  for (const src of new Set([feedRow, cand])) {
    const raw = src?.feeOnTransferBp;
    if (raw === undefined || raw === null) continue;
    const bp = strictFeeOnTransferBp(raw);
    if (bp === null) hookProblem ??= "FEE_ON_TRANSFER_INVALID";
    const charged = bp ?? 10_000n;
    if (charged > feeOnTransferBp) feeOnTransferBp = charged;
  }
  const hook = {
    hasHook,
    hookAddress,
    // With an allow-list (the runner always passes one) only the owner's list verifies a hook; the feed's own
    // `hookVerified` flag is the candidate vouching for itself and is ignored.
    hookVerified: hookAllowlist ? hasHook && everyHookAllowed : cand?.hookVerified === true,
    dynamicHookFeeBp,
    feeOnTransferBp,
  };

  const isOev = Boolean(cand?.auctionId);
  const oevFields = ["grossEdgeUsdMicros", "gasCostUsdMicros", "bidUsdMicros", "oracleTimestampMs"];
  const oev =
    isOev && oevFields.every((k) => typeof cand?.[k] === "bigint")
      ? {
          auctionId: cand.auctionId,
          grossEdgeUsdMicros: cand.grossEdgeUsdMicros,
          swapSlippageUsdMicros: typeof cand.swapSlippageUsdMicros === "bigint" ? cand.swapSlippageUsdMicros : 0n,
          gasCostUsdMicros: cand.gasCostUsdMicros,
          proposedBidUsdMicros: cand.bidUsdMicros,
          competitorCount: typeof cand.competitorCount === "bigint" && cand.competitorCount >= 1n ? cand.competitorCount : 5n,
          oracleTimestampMs: cand.oracleTimestampMs,
          nowMs: BigInt(evalNowMs),
        }
      : null;

  const sim = cand?.simulation;
  const simOk =
    sim &&
    typeof sim === "object" &&
    typeof sim.simReverted === "boolean" &&
    typeof sim.gasUsed === "bigint" &&
    sim.gasUsed > 0n &&
    Number.isSafeInteger(Number(sim.blockNumber)) &&
    Number(sim.blockNumber) > 0 &&
    typeof sim.gasPriceWei === "bigint" &&
    typeof sim.grossProfitWei === "bigint" &&
    typeof sim.expectedOutAmount === "bigint" &&
    typeof sim.simulatedOutAmount === "bigint" &&
    typeof sim.minOutAmount === "bigint";
  const chainHead = observedChainHead(headBlockNum);
  const revmProblem = simOk && chainHead === null ? "NO_CHAIN_HEAD" : null;
  const revm = simOk && chainHead !== null
    ? {
        chain: String(cand.chain || "base").toLowerCase(),
        simEngine: sim.simEngine || "local_revm",
        simReverted: sim.simReverted,
        simulatedGasUsed: sim.gasUsed,
        gasSafetyCeiling: sim.gasSafetyCeiling ?? sim.gasUsed * 2n,
        gasPriceWei: sim.gasPriceWei,
        builderTipWei: sim.builderTipWei ?? 0n,
        grossProfitWei: sim.grossProfitWei,
        flashFeeWei: sim.flashFeeWei ?? 0n,
        safetyMarginWei: sim.safetyMarginWei ?? 0n,
        expectedOutAmount: sim.expectedOutAmount,
        simulatedOutAmount: sim.simulatedOutAmount,
        minOutAmount: sim.minOutAmount,
        simStateBlock: Number(sim.blockNumber),
        headBlock: chainHead,
        simTsMs: Number(sim.simTsMs ?? evalNowMs),
        nowMs: evalNowMs,
        feeOnTransferOrHookBp: hook.feeOnTransferBp + dynamicHookFeeBp,
      }
    : null;
  return { hook, oev, requireOev: isOev, revm, v4Pools, hookProblem, revmProblem };
}

/** The cycle's observed chain head as a positive safe integer, or null (missing, malformed or out of range). */
function observedChainHead(headBlockNum) {
  const n = typeof headBlockNum === "bigint" ? Number(headBlockNum) : headBlockNum;
  return typeof n === "number" && Number.isSafeInteger(n) && n > 0 ? n : null;
}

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

function liquidateCollateralOut(candidate, borrow) {
  const branches = candidate.cascadeBranches;
  if (!Array.isArray(branches) || branches.length <= 1) {
    return borrow * candidate.colAmt / candidate.debtAmt;
  }
  let rem = borrow;
  let col = 0n;
  for (const b of branches) {
    if (rem === 0n) break;
    if (b.absorbedDebtAmt <= 0n) continue;
    if (rem >= b.absorbedDebtAmt) {
      col += b.absorbedColAmt;
      rem -= b.absorbedDebtAmt;
    } else {
      col += (rem * b.absorbedColAmt) / b.absorbedDebtAmt;
      rem = 0n;
    }
  }
  return rem === 0n ? col : null;
}

function buildDiscoveredLegQuote(leg, quoteHook) {
  if (leg.venue === "fluid") return makeFluidSwapQuote(leg);
  const limit = leg.sqrtPriceLimitX96 ?? v4TickPriceLimit(leg);
  const ticks = leg.ticks ?? [];
  if (leg.zeroForOne ? limit >= leg.sqrtPriceX96 : limit <= leg.sqrtPriceX96) return () => null;
  const pool = { ...leg, ticks, sqrtPriceLimitX96: limit };
  if (quoteHook && quoteHook.engine === "rust_napi") {
    return (amount) => {
      try {
        const q = quoteHook.quotePool(amount, pool);
        return !q.exhausted && q.amountInUsed === amount ? q.amountOut : null;
      } catch {
        return null;
      }
    };
  }
  return makeUniV4MultiTickQuote(pool);
}

function quoteDiscoveredRoute(candidate, quoteHook) {
  const quoteLegs = candidate.legs.map((leg) => buildDiscoveredLegQuote(leg, quoteHook));
  if (candidate.splitExit) {
    const splitQuote = makeSplitExitQuote(quoteLegs);
    return (borrow) => {
      const first = candidate.vault ? liquidateCollateralOut(candidate, borrow) : borrow;
      if (first === null) return null;
      const detail = splitQuote.detail(first);
      if (detail === null) return null;
      const amounts = [first, detail.totalOut];
      amounts.splitDetail = detail;
      return amounts;
    };
  }
  return (borrow) => {
    const first = candidate.vault ? liquidateCollateralOut(candidate, borrow) : borrow;
    if (first === null) return null;
    const amounts = [first];
    for (const quote of quoteLegs) {
      const next = quote(amounts.at(-1));
      if (next === null) return null;
      amounts.push(next);
    }
    return amounts;
  };
}

function discoveredFlashCandidates(scan) {
  const liquidationRoutes = scan.liquidations.filter((q) => !q.usesShares).flatMap((q) => {
    const matching = scan.legs
      .filter((l) => l.tokenIn === q.collateralToken && l.tokenOut === q.debtToken)
      .sort((a, b) => {
        const lhs = b.rateNum * a.rateDen;
        const rhs = a.rateNum * b.rateDen;
        if (lhs !== rhs) return lhs > rhs ? 1 : -1;
        return a.id < b.id ? -1 : a.id > b.id ? 1 : 0;
      });
    const singles = matching
      .filter((l) => q.colAmt * l.rateNum > q.debtAmt * l.rateDen)
      .map((leg) => ({ ...q, opportunityId: `${q.opportunityId}:${leg.id}`, legs: [leg] }));
    if (matching.length >= 2 && singles.length > 0) {
      const splitLegs = matching.slice(0, 4);
      singles.push({
        ...q,
        opportunityId: `${q.opportunityId}:split:${splitLegs.map((l) => l.id).join("+")}`,
        legs: splitLegs,
        splitExit: true,
      });
    }
    return singles;
  });
  return [...liquidationRoutes, ...scan.spreads];
}

const compareSized = (a, b) => a.netProfitWei > b.netProfitWei ? -1 : a.netProfitWei < b.netProfitWei ? 1
  : a.opportunityId < b.opportunityId ? -1 : a.opportunityId > b.opportunityId ? 1 : 0;

// UNIV4_FLUID_DISCOVERY_JSON takes chainId, vaults, v4Pools (PoolKeys), fluidPools and flashSources.
// To size, supply gasUnits, l1DataFeeWei on L2, and tokenWei[token] = { numerator, denominator } in wei/raw-unit.
// l1DataFeeWei is a sizing estimate for dry-run ranking only: it never reaches a live plan (W68: armed execution is
// refused off the chains with no separate L1 data fee, see NO_L1_DATA_FEE_CHAIN_IDS).
// Native settlement is 1:1. Other prices are operator inputs, and the armed signer still probes actual profit.

/**
 * The L1 data fee discovery sizes with: exactly 0 on a chain with no separate L1 data fee (Ethereum and the other
 * NO_L1_DATA_FEE_CHAIN_IDS), whatever the config says, so a stray `l1DataFeeWei` can never shift sizing or ranking
 * there; on a rollup the operator's estimate (dry-run ranking only), or null (unsized) when none is given.
 */
export function discoveryL1DataFeeWei(chainId, config = {}) {
  if (NO_L1_DATA_FEE_CHAIN_IDS.has(chainId)) return 0n;
  return config?.l1DataFeeWei ?? null;
}

async function rankDiscoveredFlashPlans({ rpc, config, env, live, now }) {
  const scan = await discoverFluidOpportunities({ rpc, config, nowMs: now() });
  const terms = live?.discoveryTerms?.(scan, config) ?? {};
  const quoteHook = live?.discoveryQuoteHook ?? createEvmV3V4QuoteHook({ env });
  const topK = Number(toStrictBigInt(config.topK ?? 4, "topK", { min: 1n, max: 16n }));
  const failures = [...scan.failures];
  const ranked = [];
  function assertFresh() {
    if (BigInt(now()) - scan.timestampMs > scan.maxHeadAgeMs) throw new Error("DISCOVERY_STALE_HEAD");
  }
  for (const candidate of discoveredFlashCandidates(scan)) {
    assertFresh();
    const id = candidate.opportunityId;
    try {
      const price = candidate.debtToken === ZERO_ADDRESS
        ? { numerator: 1n, denominator: 1n } : config.tokenWei?.[candidate.debtToken];
      const l1DataFeeWei = discoveryL1DataFeeWei(scan.chainId, config);
      if (!price || config.gasUnits === undefined || l1DataFeeWei === null) continue;
      let sources = scan.sources.filter((s) => s.token === candidate.debtToken && s.capacity > 0n);
      if (live?.discoverySourceMatches) sources = sources.filter((s) => live.discoverySourceMatches(id, scan.chainId, s));
      if (sources.length === 0) continue;
      const quote = quoteDiscoveredRoute(candidate, quoteHook);
      const limit = sources.reduce((cap, source) => source.capacity > cap ? source.capacity : cap, 0n);
      const sized = sizeFlashloan({
        sources, quote: (amount) => quote(amount)?.at(-1) ?? null,
        maxBorrow: candidate.debtAmt && candidate.debtAmt < limit ? candidate.debtAmt : limit,
        lotSize: config.lotSize, gasUnits: config.gasUnits, l1DataFeeWei,
        baseFeePerGasWei: scan.baseFeePerGasWei, weiNumerator: price.numerator, weiDenominator: price.denominator,
        bidShareBps: config.bidShareBps, ...terms,
        // the armed session's floor for THIS candidate's engine: the share bid keeps net - bid >= that floor
        minNetProfitWei: terms.minNetProfitWeiFor?.(scan.chainId, candidate) ?? 0n,
      });
      if (sized) {
        const amounts = quote(sized.borrowAmount);
        let effectiveCandidate = candidate;
        let effectiveAmounts = amounts;
        let effectiveId = id;
        if (candidate.splitExit) {
          const detail = amounts?.splitDetail;
          if (!detail || !Array.isArray(detail.allocations) || !Array.isArray(detail.outputs)
            || detail.allocations.length !== candidate.legs.length
            || detail.outputs.length !== candidate.legs.length) {
            continue;
          }
          const activeIndices = [];
          for (let i = 0; i < candidate.legs.length; i++) {
            if (detail.allocations[i] > 0n && detail.outputs[i] > 0n) activeIndices.push(i);
          }
          if (activeIndices.length < 2) continue;
          const activeLegs = activeIndices.map((i) => candidate.legs[i]);
          const activeAllocs = activeIndices.map((i) => detail.allocations[i]);
          const activeOuts = activeIndices.map((i) => detail.outputs[i]);
          if (activeAllocs.reduce((acc, v) => acc + v, 0n) !== amounts[0]) continue;
          const splitTagIdx = id.indexOf(":split:");
          const baseId = splitTagIdx >= 0 ? id.slice(0, splitTagIdx) : id;
          effectiveId = `${baseId}:split:${activeLegs.map((l) => l.id).join("+")}`;
          if (effectiveId !== id && live?.discoverySourceMatches
            && !live.discoverySourceMatches(effectiveId, scan.chainId, sized.source)) {
            continue;
          }
          const activeTotalOut = activeOuts.reduce((acc, v) => acc + v, 0n);
          effectiveAmounts = [amounts[0], activeTotalOut];
          effectiveAmounts.splitDetail = {
            ...detail,
            totalOut: activeTotalOut,
            allocations: activeAllocs,
            outputs: activeOuts,
          };
          effectiveCandidate = { ...candidate, opportunityId: effectiveId, legs: activeLegs };
        }
        ranked.push({
          ...sized,
          opportunityId: effectiveId,
          candidate: effectiveCandidate,
          amounts: effectiveAmounts,
          ...(effectiveCandidate.splitExit && effectiveAmounts?.splitDetail ? {
            splitExit: true,
            splitAllocations: effectiveAmounts.splitDetail.allocations,
            splitOutputs: effectiveAmounts.splitDetail.outputs,
          } : {}),
          ...(effectiveCandidate.vault ? {
            cascadeBranchCount: effectiveCandidate.cascadeBranchCount ?? 1n,
            isMultiBranchCascade: Boolean(effectiveCandidate.isMultiBranchCascade),
          } : {}),
        });
      }
    } catch {
      failures.push(id);
    }
  }
  ranked.sort(compareSized);
  const top = [];
  const plans = [];
  for (let next = 0; next < ranked.length && top.length < topK;) {
    const wave = ranked.slice(next, next + topK - top.length);
    next += wave.length;
    const settled = await Promise.all(wave.map(async ({ candidate, amounts, ...sized }) => {
      try {
        const plan = live?.bindDiscoveryPlan?.({ scan, config, candidate, amounts, sized });
        if (!await scan.verifyFluidLegs(candidate, sized.borrowAmount, amounts)) throw new Error("PINNED_QUOTE_MISMATCH");
        return { plan, sized };
      } catch {
        return { failed: sized.opportunityId };
      }
    }));
    for (const { failed, plan, sized } of settled) {
      if (failed !== undefined) failures.push(failed);
      else {
        if (plan) plans.push(plan);
        top.push(sized);
      }
    }
  }
  if (top.length) await scan.verifyHead();
  assertFresh();
  return { plans, status: { enabled: true, chainId: scan.chainId, blockNumber: scan.blockNumber, blockHash: scan.blockHash,
    liquidationCount: scan.liquidations.length, spreadCount: scan.spreads.length, sourceCount: scan.sources.length,
    nativeKernel: quoteHook.engine, failures, top } };
}

// -----------------------------------------------------------------------------
// Single Scan Execution + Status / Event Persistence
// -----------------------------------------------------------------------------

// One failover client per runner config and URL list, kept across cycles: a client rebuilt every cycle forgets which
// endpoint is down and pays the dead primary's retries and timeouts again on every scan.
// The client outlives the cycle that built it, so it reads the current cycle's clock (never the first cycle's `now`
// closure, which would freeze its primary-retry timer). With `expectedChainId` an endpoint on another chain is dead.
const RPC_CLIENTS = new WeakMap();
function sharedFailoverRpc(cfg, urls, now, expectedChainId = null) {
  let byUrls = RPC_CLIENTS.get(cfg);
  if (!byUrls) RPC_CLIENTS.set(cfg, (byUrls = new Map()));
  const key = `${expectedChainId}|${urls.join(",")}`;
  let entry = byUrls.get(key);
  if (!entry) {
    entry = { now };
    entry.rpc = makeFailoverReadOnlyRpc(urls, { now: () => entry.now(), expectedChainId });
    byUrls.set(key, entry);
  }
  entry.now = now;
  return entry.rpc;
}

// One single-endpoint client per live-feed provider, kept across cycles (the feed needs each provider's own answer).
const LIVE_FEED_CLIENTS = new WeakMap();
function liveFeedClients(cfg) {
  let list = LIVE_FEED_CLIENTS.get(cfg);
  if (!list) LIVE_FEED_CLIENTS.set(cfg, (list = cfg.hookLiveFeed.providerUrls.map((u) => makeReadOnlyRpc(u, { retries: 0, timeoutMs: 4000 }))));
  return list;
}

export async function runScanOnce({
  env = process.env,
  config = null,
  rpc = null,
  inputs = null,
  liveFeedProviders = null,
  breaker = null,
  wsHead = null,
  now = () => Date.now(),
  live = null,
  soakMetrics = UNIV4_SOAK_METRICS,
} = {}) {
  const soakStartNs = process.hrtime.bigint();
  const cfg = config || loadRunnerConfig(env);
  enforceDisarmedMode(env);
  let liveExecution = null;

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

  // W68: a WS newHeads head is a WAKE-UP only (it sets triggerSource). The cycle head, and with it the block every
  // hydration read is pinned to, always comes from the bot's own HTTP RPC (getLatestBlockSummary), never from a bare
  // pushed block number that carried no verified hash / timestamp.
  let rpcHead = null;
  let rpcError = null;
  // Every client is bound to the chain it serves: the scan list to UNIV4_FLUID_SCAN_CHAIN_ID (default 1), so an
  // endpoint reporting another chain is dead and its head is never adopted.
  const activeRpc = cfg.useSample ? null : rpc || (cfg.rpcUrls.length ? sharedFailoverRpc(cfg, cfg.rpcUrls, now, cfg.scanChainId) : null);

  // Discovery reads its own pinned head, so it runs alongside the head fetch and the feed hydration below.
  const discoveryEnabled = Boolean(cfg.discovery && !cfg.useSample);
  const discoveryTask = breakerStatus.ok && discoveryEnabled ? (async () => {
    try {
      const discoveryRpc = rpc || (cfg.discoveryRpcUrls.length
        ? sharedFailoverRpc(cfg, cfg.discoveryRpcUrls, now, strictChainId(cfg.discovery.chainId ?? 1)) : null);
      if (!discoveryRpc) throw new Error("DISCOVERY_RPC_MISSING");
      return await rankDiscoveredFlashPlans({ rpc: discoveryRpc, config: cfg.discovery, env, live, now });
    } catch (err) {
      return { plans: [], status: { enabled: true, top: [], error: errText(err, 180) } };
    }
  })() : null;

  // W69: the live UniV4 cycle feed reads its own quorum-attested pinned block, alongside the head fetch.
  const hookLiveEnabled = Boolean(cfg.hookLiveFeed && !cfg.useSample && !inputs);
  let hookLiveFeed = { enabled: hookLiveEnabled };
  const hookLiveTask = breakerStatus.ok && hookLiveEnabled ? readUniV4HookLiveFeed({
    providers: liveFeedProviders ?? liveFeedClients(cfg), config: cfg.hookLiveFeed.config, nowMs: scanAtMs,
  }).then((r) => r, (err) => ({ error: err?.code ?? errText(err, 120) })) : null;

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
  let discovery = { enabled: discoveryEnabled, top: [] };
  let discoveryPlans = [];
  const rejectedCandidates = [];

  if (breakerStatus.ok) {
    const feed = inputs || (cfg.useSample ? buildSampleOpportunities(scanAtMs) : {
      univ4Opportunities: cfg.univ4Opportunities,
      fluidDexSpreads: cfg.fluidDexSpreads,
      fluidVaultLiquidations: cfg.fluidVaultLiquidations,
      oevAuctions: cfg.oevAuctions,
    });

    let univ4Inputs = feed.univ4Opportunities || [];
    const isBytes32V4Hop = (h) => String(h?.venue || "univ4").toLowerCase() === "univ4" && isValidBytes32(h?.onChainPoolId ?? h?.poolId);
    const hasBytes32Pool = univ4Inputs.some((opp) => (opp?.hops ?? []).some(isBytes32V4Hop));
    const shouldHydrate = Boolean(!cfg.useSample && activeRpc && cfg.stateViewAddress && hasBytes32Pool
      && (typeof activeRpc.multicall3 === "function" || typeof activeRpc.call === "function" || Array.isArray(activeRpc.providers)));
    if (activeRpc && !shouldHydrate) {
      try {
        rpcHead = verifyScanHeadFreshness(await activeRpc.getLatestBlockSummary(), { nowMs: scanAtMs, maxHeadAgeMs: cfg.univ4Config.maxTelemetryAgeMs });
      } catch (err) { rpcHead = null; rpcError = err?.code ?? errText(err, 180); }
    }
    if (shouldHydrate) {
      try {
        const sameChain = cfg.discovery && strictChainId(cfg.discovery.chainId ?? 1) === cfg.scanChainId;
        const hydrated = await hydrateUniV4OpportunitiesFromMulticall({
          rpc: activeRpc, stateViewAddress: cfg.stateViewAddress,
          poolManagerAddress: sameChain && cfg.discovery.poolManager ? cfg.discovery.poolManager : null,
          chainId: cfg.scanChainId, maxHeadAgeMs: cfg.univ4Config.maxTelemetryAgeMs,
          opportunities: univ4Inputs, nowMs: scanAtMs, env,
        });
        univ4Inputs = hydrated.opportunities;
        if (typeof hydrated.blockNumber === "bigint" && hydrated.blockNumber > 0n) {
          rpcHead = { blockNumber: hydrated.blockNumber, blockHash: hydrated.blockHash, timestampS: hydrated.timestampMs / 1000n,
            timestampMs: hydrated.timestampMs, baseFeePerGasWei: hydrated.baseFeePerGasWei ?? 0n };
        }
        multicallHydration = { enabled: true, ok: true, blockNumber: hydrated.blockNumber ?? null, blockHash: hydrated.blockHash ?? null,
          providersAgreed: hydrated.providersAgreed ?? 0, hydratedPools: hydrated.hydratedPools, failedPools: hydrated.failedPools,
          stateViewAddress: cfg.stateViewAddress };
      } catch (err) {
        const code = err?.code ?? "STATE_VIEW_READ_FAILED";
        rpcHead = null; rpcError = err?.code ?? errText(err, 180);
        const failedIds = new Set();
        univ4Inputs = univ4Inputs.map((opp) => !(opp?.hops ?? []).some(isBytes32V4Hop) ? opp : {
          ...opp, onChainHydrationError: code,
          hops: (opp?.hops ?? []).map((h) => {
            if (!isBytes32V4Hop(h)) return h;
            failedIds.add(String(h.onChainPoolId ?? h.poolId).toLowerCase());
            return { ...h, hydratedOnChain: false, onChainHydrationError: code, spotPriceWad: 0n, poolLiquidityInWad: 0n };
          }),
        });
        multicallHydration = { enabled: true, ok: false, error: code, hydratedPools: 0, failedPools: failedIds.size, stateViewAddress: cfg.stateViewAddress };
      }
    }

    // Live-feed rows are already read at one quorum-attested block: they are never re-hydrated at another one. A feed
    // that cannot be trusted contributes no row (fail closed) and says why in keeper_status.json.
    let hookLiveRows = [];
    if (hookLiveTask) {
      const res = await hookLiveTask;
      hookLiveRows = res.error ? [] : res.rows;
      hookLiveFeed = res.error ? { enabled: true, ok: false, error: res.error }
        : { enabled: true, ok: true, blockNumber: res.blockNumber, blockHash: res.blockHash, providersAgreed: res.providersAgreed,
          rows: res.rows.length, failedRows: res.rows.filter((r) => r.onChainHydrationError).length, timings: res.timings };
    }
    const hydrationFailedOpps = [];
    const scannableUniv4Inputs = [];
    for (const opp of [...univ4Inputs, ...hookLiveRows]) {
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

    // One malformed or paused row is skipped on its own with a reason code: it never throws out of the cycle and
    // takes the healthy rows of every engine with it. The per-row probe only runs after a scan has thrown.
    const survivors = (rows, scanRows, engine) => rows.filter((row) => {
      try {
        scanRows([row]);
        return true;
      } catch (err) {
        const rejected = {
          opportunityId: row?.opportunityId ?? row?.auctionId ?? null, engine, chain: row?.chain || "ethereum", executable: false,
          action: "SKIP", skipReason: `CANDIDATE_REJECTED: ${errText(err, 100)}`, rawNetProfitUsdMicros: 0n, rawNetProfitUsd: "0",
        };
        rejectedCandidates.push(rejected);
        if (engine === "univ4") hydrationFailedOpps.push(rejected);
        return false;
      }
    });
    const scanU = (rows) => scanUniV4Opportunities(rows, cfg.univ4Config, scanAtMs);
    const scanF = (dexSpreads, vaultLiquidations) => scanFluidOpportunities(
      { dexSpreads, vaultLiquidations }, { arbConfig: cfg.fluidArbConfig, liqConfig: cfg.fluidLiqConfig }, scanAtMs,
    );
    const scanO = (rows) => scanOevAuctions(rows, cfg.oevConfig, scanAtMs);
    let uRows = scannableUniv4Inputs;
    let sRows = feed.fluidDexSpreads || [];
    let lRows = feed.fluidVaultLiquidations || [];
    let oRows = feed.oevAuctions || [];
    const scanAll = () => [scanU(uRows), scanF(sRows, lRows), scanO(oRows)];
    let rawUniv4Summary;
    try {
      [rawUniv4Summary, fluidSummary, oevSummary] = scanAll();
    } catch {
      uRows = survivors(uRows, scanU, "univ4");
      sRows = survivors(sRows, (rows) => scanF(rows, []), "fluid_spread");
      lRows = survivors(lRows, (rows) => scanF([], rows), "fluid_liquidation");
      oRows = survivors(oRows, scanO, "oev");
      [rawUniv4Summary, fluidSummary, oevSummary] = scanAll();
    }
    // results[i] was computed from rows[i]: the gate reads each candidate's own feed row (hops, pool keys, route),
    // and the signer holds each plan to its own engine's USD floor.
    const feedRowOf = new Map();
    const engineFloorOf = new Map();
    for (const [results, rows, engineCfg] of [
      [rawUniv4Summary.results, uRows, cfg.univ4Config],
      [fluidSummary.spreadResults, sRows, cfg.fluidArbConfig],
      [fluidSummary.liquidationResults, lRows, cfg.fluidLiqConfig],
    ]) {
      results.forEach((res, i) => {
        feedRowOf.set(res, rows[i]);
        engineFloorOf.set(res, engineCfg.minNetProfitUsdMicros);
      });
    }
    univ4Summary = {
      ...rawUniv4Summary,
      scannedCount: rawUniv4Summary.scannedCount + hydrationFailedOpps.length,
      skippedCount: rawUniv4Summary.skippedCount + hydrationFailedOpps.length,
      results: [...rawUniv4Summary.results, ...hydrationFailedOpps],
    };

    const candidates = [
      ...univ4Summary.results.filter((r) => r.executable),
      ...fluidSummary.spreadResults.filter((r) => r.executable),
      ...fluidSummary.liquidationResults.filter((r) => r.executable),
      ...oevSummary.results.filter((r) => r.shouldBid),
    ];

    const evalNowMs = Math.max(1, Math.floor(scanAtMs));
    // W69: the revm pre-gate's head is the head this cycle read from the scan RPC, or nothing. With no head the gate
    // gets no simulation to judge (buildHookOevGateInputs) and every evaluation of the cycle carries NO_CHAIN_HEAD:
    // it never gets a placeholder block number.
    const rawHeadNumber = rpcHead?.blockNumber ?? rpcHead?.number;
    const headNumber = typeof rawHeadNumber === "bigint" && rawHeadNumber > 0n ? rawHeadNumber : null;
    const headBlockNum = headNumber !== null ? Number(headNumber) : null;

    for (const cand of candidates) {
      // Wave 58: the hook / OEV / revm gate only receives facts about THIS candidate (its decoded hook flags, its
      // dynamic hook fee, its own OEV numbers and a real simulation if one was run). No hardcoded `hasHook: false`,
      // no fabricated sim outputs or default OEV edges; missing evidence fails the gate closed.
      // The hook is verified against the allow-list of the candidate's own chain (its route's chainId, else the
      // row's numeric chainId); a candidate that names no chain has no allow-list. A gate that cannot be evaluated
      // fails this candidate closed and the cycle goes on.
      const opportunityId = cand?.opportunityId || cand?.auctionId || null;
      try {
        const feedRow = feedRowOf.get(cand) ?? cand;
        const gateChainId = strictChainId(feedRow?.execution?.chainId ?? feedRow?.chainId);
        const { v4Pools, hookProblem, revmProblem, ...gateInputs } = buildHookOevGateInputs(cand, {
          evalNowMs, headBlockNum, feedRow, hookAllowlist: cfg.hookAllowlists?.get(gateChainId) ?? new Set(),
        });
        const gateRes = evaluateUniv4FluidWithHookOevGate({ ...gateInputs, env: { UNIV4_FLUID_LIVE_ARMED: "0" } });
        nextgenHookOevEvaluations.push({
          opportunityId,
          accepted: gateRes.accepted,
          hookSafetyPassed: gateRes.hookSafetyPassed,
          oevEvPassed: gateRes.oevEvPassed,
          revmGateVerified: gateRes.revmGateVerified,
          simulationEvidence: gateInputs.revm ? "CANDIDATE_SIMULATION" : "NONE",
          reasons: [...new Set([
            ...(gateInputs.revm ? [] : [revmProblem ?? "NO_SIMULATION_EVIDENCE"]), ...(headBlockNum === null ? ["NO_CHAIN_HEAD"] : []),
            ...gateRes.reasons, ...(hookProblem ? [hookProblem] : []),
          ])],
          v4Pools,
        });
      } catch (err) {
        nextgenHookOevEvaluations.push({
          opportunityId, accepted: false, hookSafetyPassed: false, oevEvPassed: false, revmGateVerified: false,
          simulationEvidence: "NONE", reasons: [`GATE_INPUT_INVALID: ${errText(err, 80)}`], v4Pools: null,
        });
      }

      guardDecisions.push(
        await attemptExecutionGuard({
          opportunity: cand,
          env,
          breaker: safetyBreaker,
          submitFn: null,
        }),
      );
    }

    if (discoveryTask) ({ plans: discoveryPlans, status: discovery } = await discoveryTask);

    // Armed only: route-carrying UniV4 / Fluid candidates go to the live session (V3 executor, atomic minProfit).
    if (live) {
      try {
        const knownIds = new Set();
        const distinct = candidates.filter(({ opportunityId }) => {
          if (!opportunityId) return true;
          const id = String(opportunityId).toLowerCase();
          if (knownIds.has(id) || (cfg.discovery && /^fluid-(?:liq|spread):/u.test(id))) return false;
          knownIds.add(id);
          return true;
        });
        // each candidate is handed over with its own feed row and its own gate evaluation (first of an id wins)
        const feedById = new Map(distinct.filter((c) => c.opportunityId).map((c) => [c.opportunityId, feedRowOf.get(c)]));
        const gateById = new Map();
        candidates.forEach((c, i) => {
          if (distinct.includes(c) && c.opportunityId) gateById.set(c.opportunityId, nextgenHookOevEvaluations[i]);
        });
        liveExecution = await live.execute({
          candidates: distinct, feedById, gateById, discoveryPlans, floorUsdMicrosOf: (c) => engineFloorOf.get(c) ?? null,
        });
      } catch (err) {
        liveExecution = { error: errText(err, 200), planned: 0, broadcast: 0, results: [] };
      }
    }
  }

  soakMetrics.recordCycle({
    latencyMs: elapsedMs(soakStartNs),
    opportunities: univ4Summary.executableCount + fluidSummary.executableCount + oevSummary.biddableCount + discovery.top.length,
    profit: [univ4Summary.best?.rawNetProfitUsd, fluidSummary.best?.rawNetProfitUsd, oevSummary.best?.netAfterBidUsd]
      .filter((usd) => usd !== undefined && usd !== null).map((usd) => ({ usd })),
    rpcOk: rpcError ? false : rpcHead ? true : null,
    errors: rpcError ? ["RPC_HEAD_ERROR"] : [],
  });
  const statusPayload = {
    schema: SCHEMA,
    updatedUtc: new Date(scanAtMs).toISOString(),
    timestampMs: scanAtMs,
    // W69 status truth: the shared EVM mode fields (keepers_evm/evm_status_mode.mjs), the values keepers_evm writes.
    ...evmStatusModeFields(live, { disarmedBroadcastCapable: LIVE_BROADCAST_CAPABLE }),
    liveArmed: Boolean(live),
    rpcEndpoints: activeRpc ? activeRpc.redactedUrls || [activeRpc.redacted] : cfg.rpcUrls.map(redactUrl),
    triggerSource: wsHead ? "ws_newHeads" : "http_poll",
    rpcHead,
    rpcError,
    multicallHydration,
    hookLiveFeed,
    discovery,
    rejectedCandidates,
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
      // W69 status truth: the effective mode and this cycle's real broadcast count (the gate itself never sends)
      liveArmed: Boolean(live),
      liveBroadcastCapable: live ? true : LIVE_BROADCAST_CAPABLE,
      broadcastsAttempted: Number.isSafeInteger(liveExecution?.broadcast) ? liveExecution.broadcast : 0,
      hardMaxHookSlippageBp: HARD_MAX_HOOK_SLIPPAGE_BP.toString(),
      evaluatedCount: nextgenHookOevEvaluations.length,
      acceptedCount: nextgenHookOevEvaluations.filter((e) => e.accepted).length,
      rejectedCount: nextgenHookOevEvaluations.filter((e) => !e.accepted).length,
      evaluations: nextgenHookOevEvaluations,
    },
    dryRunGuardDecisionsCount: guardDecisions.length,
    broadcastsAttempted: liveExecution?.broadcast ?? 0,
    ...(live ? { liveExecution, ...live.statusFields() } : {}),
    soakMetrics: soakMetrics.snapshot(),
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
      broadcastsAttempted: liveExecution?.broadcast ?? 0,
      ...(liveExecution?.planSkips?.length ? { planSkipReasons: [...new Set(liveExecution.planSkips.map((p) => String(p.reason).split(":")[0]))] } : {}),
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
    rustQuoteHook ?? createEvmV3V4QuoteHook({ nativeAddon, env });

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

/**
 * Open the armed live session of univ4_fluid_bot (after resolveLiveArming passed). Routes are parsed before any key
 * is read; reverted live transactions charge this bot's safety breaker.
 */
function discoverySourceMatches(route, chainId, source) {
  const profitToken = source.token === ZERO_ADDRESS ? NATIVE : source.token;
  if (!route || strictChainId(route.chainId) !== chainId || String(route.profitToken).toLowerCase() !== profitToken) return false;
  if (source.kind === "UNIV4") return route.path === "UNIV4_UNLOCK" && String(route.poolManager).toLowerCase() === source.provider;
  const flash = route.flash;
  return route.path === "FLASH_STEPS" && flash?.amount === "FROM_PLAN" && String(flash.loanToken).toLowerCase() === source.token
    && (flash.kind === "FROM_SOURCE" || String(flash.kind).toUpperCase() === source.kind)
    && (flash.provider === "FROM_SOURCE" || String(flash.provider).toLowerCase() === source.provider);
}

// Owner route steps may bind the current borrow, a leg's amount, and its pinned V4 price limit.
// A raw Fluid liquidation step uses the existing V3 amountIn patch against liquidate's first argument.
export function bindDiscoveredFlashPlan({
  route, executor, chain, nativeUsdMicro, rollingBudgetWei, scan, config, candidate, amounts, sized, hookAllowlist = new Set(),
  v4Contracts = new Set(), windowBaseFeePerGasWei = scan.baseFeePerGasWei,
}) {
  const { source, borrowAmount, grossProfitWei, priorityFeePerGasWei } = sized;
  if (!discoverySourceMatches(route, scan.chainId, source)) throw new Error("DISCOVERY_SOURCE_ROUTE_MISMATCH");
  // W68 dynamic bid: the configured base-fee cap binds a discovery plan exactly as it binds a feed plan (the signer's
  // BASE_FEE_ABOVE_CAP): neither the scanned base fee nor its bound over the submission window may exceed it.
  if (scan.baseFeePerGasWei > chain.maxFeeWei || windowBaseFeePerGasWei > chain.maxFeeWei) {
    const seen = scan.baseFeePerGasWei > chain.maxFeeWei ? `${scan.baseFeePerGasWei}` : `window ${windowBaseFeePerGasWei}`;
    throw Object.assign(new Error(`BASE_FEE_ABOVE_CAP: ${seen} > ${chain.maxFeeWei}`), { code: "BASE_FEE_ABOVE_CAP" });
  }
  // No L1 data fee is modelled here: the shared signer will price it (PR #742), and until then execute() refuses
  // every plan on a chain that charges one. A bot-level copy would charge the fee twice.
  const gasUnits = toStrictBigInt(config.gasUnits, "gasUnits", { min: 21_000n, max: chain.maxGasLimit });
  const costCap = rollingBudgetWei < chain.maxTxCostWei ? rollingBudgetWei : chain.maxTxCostWei;
  const availablePerGas = costCap / gasUnits;
  // W68 dynamic bid: on a base-fee-only chain maxFeeWei caps the base part and the tip rides on top, so the per-gas
  // ceiling is base cap + priority ceiling; the reservation gasUnits x feeCapWei stays within the cost cap either way.
  // feeCapWei is never a base-fee cap (review fix): the plan carries its own base-fee cap baseFeeCapWei <= maxFeeWei,
  // and the session signs it base-fee-only with that cap and a priority ceiling of feeCapWei - baseFeeCapWei
  // (openUniv4FluidLive, per plan), so maxFeePerGas = base part + tip <= feeCapWei and the signer's floor-keeping,
  // cost-capped bid still applies. baseFeeCapWei is the signer's own inclusion headroom at the scanned base fee
  // (2x base fee, at least the window bound), within the configured cap, leaving at least the minimum tip.
  const perGasCap = chain.maxFeeCapsBaseOnly === true ? chain.maxFeeWei + chain.maxPriorityFeeWei : chain.maxFeeWei;
  const feeCapWei = availablePerGas < perGasCap ? availablePerGas : perGasCap;
  const minTipWei = chain.minPriorityFeeWei ?? 0n;
  const minOf = (...xs) => xs.reduce((a, b) => (b < a ? b : a));
  let baseFeeCapWei;
  if (chain.maxFeeCapsBaseOnly === true) {
    const twice = scan.baseFeePerGasWei * 2n;
    baseFeeCapWei = minOf(chain.maxFeeWei, twice > windowBaseFeePerGasWei ? twice : windowBaseFeePerGasWei, feeCapWei - minTipWei);
  } else {
    baseFeeCapWei = minOf(chain.maxFeeWei, feeCapWei);
  }
  if (feeCapWei < scan.baseFeePerGasWei + minTipWei || baseFeeCapWei < windowBaseFeePerGasWei || grossProfitWei <= 0n) {
    throw new Error("DISCOVERY_TX_BUDGET");
  }
  const reservedCostWei = gasUnits * feeCapWei;
  const params = new Map([["FROM_BORROW", borrowAmount], ["FROM_PROFIT", amounts.at(-1) - borrowAmount - (sized.flashFee ?? 0n)]]);
  const splitDetail = amounts?.splitDetail;
  if (candidate.splitExit) {
    if (!splitDetail || !Array.isArray(splitDetail.allocations) || !Array.isArray(splitDetail.outputs)
      || candidate.legs.length < 2
      || splitDetail.allocations.length !== candidate.legs.length
      || splitDetail.outputs.length !== candidate.legs.length) {
      throw new Error("DISCOVERY_SPLIT_DETAIL_INVALID");
    }
    let sumIn = 0n;
    let sumOut = 0n;
    for (let i = 0; i < candidate.legs.length; i++) {
      const alloc = splitDetail.allocations[i];
      const out = splitDetail.outputs[i];
      if (typeof alloc !== "bigint" || typeof out !== "bigint" || alloc <= 0n || out <= 0n) {
        throw new Error("DISCOVERY_SPLIT_ZERO_LEG");
      }
      sumIn += alloc;
      sumOut += out;
    }
    if (sumIn !== amounts[0] || sumOut !== amounts[1]) {
      throw new Error("DISCOVERY_SPLIT_CONSERVATION_MISMATCH");
    }
  }
  candidate.legs.forEach((leg, i) => {
    params.set(`FROM_LEG_${i}_IN`, candidate.splitExit ? splitDetail.allocations[i] : amounts[i]);
    params.set(`FROM_LEG_${i}_OUT`, candidate.splitExit ? splitDetail.outputs[i] : amounts[i + 1]);
    if (leg.venue === "univ4") {
      const limit = leg.sqrtPriceLimitX96 ?? v4TickPriceLimit(leg);
      if (limit <= V4_MIN_SQRT_PRICE_X96
        || (leg.sqrtPriceX96 !== undefined && (leg.zeroForOne ? limit >= leg.sqrtPriceX96 : limit <= leg.sqrtPriceX96))) {
        throw new Error("DISCOVERY_V4_PRICE_LIMIT_OUT_OF_BOUNDS");
      }
      params.set(`FROM_LEG_${i}_PRICE_LIMIT`, limit);
    }
  });
  let usesBorrow = false;
  let v4Borrow = false;
  const boundSplitIn = new Set();
  const boundSplitOut = new Set();
  const boundSplitLimit = new Set();
  const LEG_KEY_RE = /^FROM_LEG_(\d+)_(IN|OUT|PRICE_LIMIT)$/;
  const steps = route.steps.map((step) => {
    const bound = { ...step };
    let stepUsesBorrow = false;
    let stepLegIn = null;
    let stepHasAnyLegRef = false;
    const stepLegRefs = [];
    for (const field of ["amount", "amountIn", "amountSpecified", "amountOutMin", "sqrtPriceLimitX96"]) {
      const key = step[field];
      const legMatch = typeof key === "string" ? LEG_KEY_RE.exec(key) : null;
      if (candidate.splitExit && legMatch) {
        const legIdx = Number(legMatch[1]);
        const kind = legMatch[2];
        stepHasAnyLegRef = true;
        if (legIdx >= candidate.legs.length) throw new Error("DISCOVERY_SPLIT_ROUTE_INCOHERENT");
        if (kind === "IN") {
          if (!["amount", "amountIn", "amountSpecified"].includes(field) || stepLegIn !== null || boundSplitIn.has(legIdx)) {
            throw new Error("DISCOVERY_SPLIT_ROUTE_INCOHERENT");
          }
          stepLegIn = legIdx;
          boundSplitIn.add(legIdx);
        } else {
          stepLegRefs.push({ legIdx, kind, field });
        }
      }
      if (!params.has(key)) continue;
      if (key === "FROM_BORROW" && ["amount", "amountIn", "amountSpecified"].includes(field)) {
        usesBorrow = true;
        stepUsesBorrow = true;
      }
      const amount = params.get(key);
      bound[field] = field === "amountSpecified" ? -amount : amount;
    }
    if (candidate.splitExit) {
      if (stepUsesBorrow && stepHasAnyLegRef) throw new Error("DISCOVERY_SPLIT_ROUTE_INCOHERENT");
      for (const { legIdx, kind, field } of stepLegRefs) {
        if (stepLegIn !== legIdx) throw new Error("DISCOVERY_SPLIT_ROUTE_INCOHERENT");
        if (kind === "OUT" && field === "amountOutMin") boundSplitOut.add(legIdx);
        else if (kind === "PRICE_LIMIT" && field === "sqrtPriceLimitX96") boundSplitLimit.add(legIdx);
        else throw new Error("DISCOVERY_SPLIT_ROUTE_INCOHERENT");
      }
    }
    if (step.kind === "v4Take" && step.amount === "FROM_BORROW" && step.to === "$EXECUTOR"
      && String(step.currency).toLowerCase() === source.token && String(step.poolManager).toLowerCase() === source.provider) v4Borrow = true;
    if (!candidate.vault && step.kind === "v4Swap" && step.amountSpecified === "FROM_BORROW"
      && String(step.poolManager).toLowerCase() === source.provider
      && String(step.zeroForOne ? step.currency0 : step.currency1).toLowerCase() === source.token) v4Borrow = true;
    return bound;
  });
  if (!usesBorrow || (source.kind === "UNIV4" && !v4Borrow)) throw new Error("DISCOVERY_ROUTE_MUST_BIND_BORROW");
  if (candidate.splitExit) {
    for (let i = 0; i < candidate.legs.length; i++) {
      if (!boundSplitIn.has(i)) throw new Error("DISCOVERY_SPLIT_ROUTE_INCOHERENT");
      if (candidate.legs[i].venue === "fluid" && !boundSplitOut.has(i)) throw new Error("DISCOVERY_SPLIT_ROUTE_INCOHERENT");
      if (candidate.legs[i].venue === "univ4" && !boundSplitLimit.has(i)) throw new Error("DISCOVERY_SPLIT_ROUTE_INCOHERENT");
    }
  }
  const flash = source.kind === "UNIV4" ? undefined
    : { ...route.flash, kind: source.kind, provider: source.provider };
  // The bound steps are what the executor runs: their V4 pools must be exactly the candidate's own V4 legs
  // (discovery only quotes hookless PoolKeys), and every hook they reach must pass this chain's allow-list.
  assertRouteV4Pools({ ...route, steps }, {
    executor, hookAllowlist, v4Contracts,
    gatePools: candidate.legs.filter((leg) => leg.venue === "univ4").map((leg) => ({ id: leg.id, hook: ZERO_ADDRESS, fee: leg.fee })),
  });
  const { binding } = bindV3Route({ ...route, chainId: scan.chainId, flash, steps },
    { executor, nativeUsdMicro, overrides: { amount: borrowAmount } });
  assertBoundPlanCalls(binding);
  return {
    id: `univ4_fluid:${keccak256Hex(Buffer.from(candidate.opportunityId))}`, source: candidate.vault ? "fluid" : "univ4_fluid_spread",
    chainId: scan.chainId, kind: "V3", to: executor, data: binding.data, value: 0n, v3: binding,
    expectedProfitWei: grossProfitWei, priorityFeeHintWei: priorityFeePerGasWei, gasLimitCap: gasUnits,
    reservedCostWei, feeCapWei, baseFeeCapWei,
  };
}

export async function openUniv4FluidLive({ env, cfg, armedConfig, breaker, deps = {} }) {
  const routes = loadUniv4FluidRoutes(env);
  const nativeUsdMicro = nativeUsdMicroFromEnv(env, "UNIV4_FLUID", null);
  const nativeUsdByChain = new Map([...armedConfig.chains.keys()].map((cid) => [cid, nativeUsdMicroForChain(env, "UNIV4_FLUID", cid, null)]));
  const nativeUsdFor = (cid) => (nativeUsdByChain.has(cid) ? nativeUsdByChain.get(cid) : nativeUsdMicro);
  const hookAllowlists = cfg.hookAllowlists ?? parseChainAddressLists(env, "UNIV4_FLUID_HOOK_ALLOWLIST");
  const v4Contracts = cfg.v4Contracts ?? parseChainAddressLists(env, "UNIV4_FLUID_V4_CONTRACTS");
  // The bot's own USD floors, not the route's minProfit, bound what the signer may send. Each plan is held to ITS
  // engine's floor on the probed on-chain profit, net of gas and bid. The shared signer reads one minimum per chain
  // (`minNetProfitWei`, read when it judges a plan) and works one plan at a time, so the session's chain view
  // answers with the floor of the plan in hand: every plan's `encode` / `profitToWei` (both called by the signer
  // before it reads the minimum) name that plan's floor first. With no plan in hand it is the highest floor.
  const highestFloorMicros = [cfg.univ4Config, cfg.fluidArbConfig, cfg.fluidLiqConfig]
    .map((c) => c.minNetProfitUsdMicros).reduce((a, b) => (a > b ? a : b));
  for (const cid of armedConfig.chains.keys()) {
    if (usdMicroToWei(highestFloorMicros, nativeUsdFor(cid)) === null) {
      throw Object.assign(new Error(`the USD profit floors cannot be converted on chain ${cid}: set UNIV4_FLUID_NATIVE_USD_${cid} or UNIV4_FLUID_NATIVE_USD`), { code: "USD_FLOOR_UNCONVERTIBLE" });
    }
  }
  // W68 per-plan scope (review fix): the plan in hand carries its OWN floor and, for a discovery plan, its OWN
  // reservation (chain, feeCapWei, reservedCostWei). The session's chain view and the breaker bridge answer from that
  // scope only, so one plan's reservation never widens or narrows another plan's caps (another chain's, or a larger
  // plan on the same chain). The scope is entered when the signer takes the plan up (executeOne reads plan.id first)
  // and again by encode / profitToWei, which the signer calls before it reads any fee, cost or profit cap; it is
  // replaced by the next plan and cleared after every execute. With no plan in hand: the highest floor, no reservation.
  let planScope = null;
  // discovery reservations already signed and handed to an endpoint during this execute (id -> USD micros): the
  // rolling revert budget left for the next discovery plan is net of them
  const committedUsd = new Map();
  const activeFloorMicros = () => planScope?.floorMicros ?? highestFloorMicros;
  const reservationOn = (cid) => (planScope?.reservation?.chainId === cid ? planScope.reservation : null);
  const ceilUsdOf = (wei, price) => (wei * price + WAD - 1n) / WAD;
  const withOwnScope = (plan, { discovery = false } = {}) => {
    const floor = typeof plan.floorUsdMicros === "bigint" && plan.floorUsdMicros > 0n ? plan.floorUsdMicros : highestFloorMicros;
    const floorWei = usdMicroToWei(floor, nativeUsdFor(plan.chainId));
    const scope = Object.freeze({
      floorMicros: floor,
      reservation: discovery ? Object.freeze({
        chainId: plan.chainId, feeCapWei: plan.feeCapWei, baseFeeCapWei: plan.baseFeeCapWei, reservedCostWei: plan.reservedCostWei,
        idText: String(plan.id ?? "?").slice(0, 120),
      }) : null,
    });
    const enter = () => { planScope = scope; };
    const wrapped = { ...plan, v3: { ...plan.v3,
      encode: (minProfit) => {
        enter();
        return plan.v3.encode(minProfit);
      },
      profitToWei: (raw) => {
        enter();
        const wei = plan.v3.profitToWei(raw);
        if (typeof wei !== "bigint" || floorWei === null) return null;
        // backstop that needs no call order: guaranteed profit under this plan's own floor, before gas, is refused
        return wei < floorWei ? 0n : wei;
      } } };
    Object.defineProperty(wrapped, "id", { enumerable: true, configurable: true, get() { enter(); return plan.id; } });
    return wrapped;
  };
  function remainingRevertWei(chainId, state = breaker.check(), spentUsdMicros = 0n) {
    const price = nativeUsdFor(chainId);
    const remaining = state.maxRollingGasUsdMicros - state.rollingGasUsdMicros - spentUsdMicros;
    return state.ok && price > 0n && remaining > 0n ? remaining * WAD / price : 0n;
  }
  const committedExcept = (idText) => [...committedUsd].reduce((sum, [id, usd]) => (id === idText ? sum : sum + usd), 0n);
  const bridge = {
    check: () => {
      const state = breaker.check();
      const r = planScope?.reservation;
      // re-checked for every discovery plan (on entry and immediately before signing), net of the reservations this
      // execute already sent on any chain
      if (state.ok && r && r.reservedCostWei > remainingRevertWei(r.chainId, state, committedExcept(r.idText))) {
        return { ok: false, reason: "DISCOVERY_ROLLING_REVERT_BUDGET" };
      }
      return state;
    },
    recordRevert: ({ chainId, gasCostWei }) => {
      breaker.recordRevert({ gasUsdMicros: weiToUsdUnits(gasCostWei, nativeUsdFor(chainId) ?? 5_000_000_000n, 6), reason: "LIVE_TX_REVERTED" });
    },
    recordSuccess: () => breaker.recordSuccess(),
  };
  const haltFiles = deps.live?.haltFiles ?? [
    ...new Set([
      ...defaultHaltFiles({ stateDir: cfg.stateDir, ...(deps.live?.repoRoot ? { repoRoot: deps.live.repoRoot } : {}) }),
      ...(cfg.haltPath ? [path.resolve(cfg.haltPath)] : []),
    ]),
  ];
  // The shared signer reads these caps again at signing time, per plan, from the plan in hand (planScope). The fee
  // mode (base-fee-only or inclusive) is never changed. A discovery plan in hand narrows, on its own chain only:
  //   maxFeeWei         -> its baseFeeCapWei (<= the configured maxFeeWei): a base fee above it is refused
  //                        BASE_FEE_ABOVE_CAP exactly as for a feed plan, and the base part never exceeds it;
  //   maxPriorityFeeWei -> min(the ceiling, feeCapWei - baseFeeCapWei) on a base-fee-only chain: the tip rides on top
  //                        inside the priority ceiling and the reservation, maxFeePerGas <= feeCapWei, and with
  //                        gasLimit <= gasLimitCap the gas part of the worst case stays within reservedCostWei.
  // The per-transaction cost cap is NOT narrowed (the signer adds any rollup / L1 data fee on top of gas; round 3), and
  // the signer's base-fee-only bid still keeps the plan's own floor. A feed plan keeps the chain's own caps.
  const sessionChains = new Map([...armedConfig.chains].map(([id, chain]) => [id, {
    ...chain,
    get maxFeeWei() {
      const r = reservationOn(id);
      return r && r.baseFeeCapWei < chain.maxFeeWei ? r.baseFeeCapWei : chain.maxFeeWei;
    },
    get maxPriorityFeeWei() {
      const r = reservationOn(id);
      if (!r || chain.maxFeeCapsBaseOnly !== true) return chain.maxPriorityFeeWei;
      const room = r.feeCapWei - r.baseFeeCapWei;
      return room < chain.maxPriorityFeeWei ? room : chain.maxPriorityFeeWei;
    },
    get minNetProfitWei() {
      const floorWei = usdMicroToWei(activeFloorMicros(), nativeUsdFor(id));
      return floorWei > chain.minNetProfitWei ? floorWei : chain.minNetProfitWei;
    },
  }]));
  const session = await openEvmLiveSession({
    config: { ...armedConfig, chains: sessionChains },
    env,
    stateDir: cfg.stateDir,
    deps: {
      ...(deps.live ?? {}),
      haltFiles,
      now: deps.now,
      breaker: bridge,
      isNativeProfitToken: isWrappedNativeToken, // W69: realized profit nets the wrapped native coin against gas
      onEvent: (ev) => {
        // a discovery plan signed and handed to an endpoint (accepted or not, it may land) spends its reservation
        const r = planScope?.reservation;
        if (r && (ev?.type === "LIVE_TX_BROADCAST" || ev?.type === "LIVE_TX_SUBMIT_REJECTED")
          && ev.chainId === r.chainId && ev.opportunityId === r.idText) {
          committedUsd.set(r.idText, ceilUsdOf(r.reservedCostWei, nativeUsdFor(r.chainId)));
        }
        try {
          appendRotatedEvent(cfg.eventsPath, ev, { maxBytes: cfg.maxLogBytes, maxFiles: cfg.maxLogFiles });
        } catch {
          // the event log never blocks the signer
        }
      },
    },
  });
  const executorByChain = new Map([...armedConfig.chains.values()].filter((c) => c.executorV3).map((c) => [c.chainId, c.executorV3]));
  const quoteEnv = scanPlaneEnv(env, "UNIV4_FLUID_LIVE_ARMED");
  if (cfg.discovery && quoteEnv.APEX_NAPI_DISABLE !== "1" && quoteEnv.APEX_RUST_CORE !== "0" && !cfg.rustNapiPath) {
    await loadDefaultQuoteAddon();
  }
  const discoveryQuoteHook = cfg.discovery
    ? createEvmV3V4QuoteHook({ env: quoteEnv, addonPath: cfg.rustNapiPath, requireVerifiedAddon: true })
    : null;
  // the signer's bound on the base fee over the submission window (EIP-1559: at most +12.5% per block, rounded up)
  const windowBaseFeeOf = (chain, baseFee) => {
    const blocks = chain.submitMode === "relays" ? armedConfig.bundleBlocks : 1;
    let fee = baseFee;
    for (let i = 0; i < blocks; i++) fee = (fee * 1125n + 999n) / 1000n;
    return fee;
  };
  const discoveryFloorUsdMicros = (candidate) => (candidate?.vault ? cfg.fluidLiqConfig.minNetProfitUsdMicros : cfg.fluidArbConfig.minNetProfitUsdMicros);
  // the net a discovery plan must keep after its bid, in wei: its engine's USD floor (rounded UP, so the USD value of
  // what is kept never rounds under the floor) and never under the chain's minimum net profit
  const discoveryFloorWei = (chainId, candidate) => {
    const chain = armedConfig.chains.get(chainId);
    const price = nativeUsdFor(chainId);
    const usd = discoveryFloorUsdMicros(candidate);
    if (!chain || typeof price !== "bigint" || price <= 0n || typeof usd !== "bigint" || usd <= 0n) return null;
    const wei = (usd * WAD + price - 1n) / price;
    return wei > chain.minNetProfitWei ? wei : chain.minNetProfitWei;
  };
  let executeQueue = Promise.resolve();
  const executeStats = { started: 0, finished: 0, maxInFlight: 0, inFlight: 0 };
  async function executeOnce({ candidates, feedById, gateById, discoveryPlans = [], floorUsdMicrosOf }) {
    executeStats.started++;
    executeStats.inFlight++;
    if (executeStats.inFlight > executeStats.maxInFlight) executeStats.maxInFlight = executeStats.inFlight;
    try {
      const built = buildUniv4FluidLivePlans({
        candidates, feedById, routes, executorByChain, gateById, nativeUsdMicro: nativeUsdFor, hookAllowlists, v4Contracts, floorUsdMicrosOf,
      });
      // Last point this bot controls: whatever a route, a discovery config or the environment says, no plan is
      // forwarded on a chain that charges a separate L1 data fee (bots are scan-only on rollups), and no plan whose
      // bound calldata reaches a refused V4 router / PositionManager entry point (assertBoundPlanCalls).
      const refusedOf = (p) => {
        const chain = executionChainProblem(p.chainId);
        if (chain) return chain;
        try {
          assertBoundPlanCalls(p);
          return null;
        } catch (err) {
          return `${err?.code || "PLAN_CALL_UNDECODABLE"}: ${String(err?.message ?? "").slice(0, 120)}`;
        }
      };
      // a discovery plan is signed only under its own reservation: one that does not carry a whole one is refused
      const reservationProblem = (p) => {
        const ok = (v) => typeof v === "bigint" && v > 0n;
        return ok(p.feeCapWei) && ok(p.baseFeeCapWei) && ok(p.reservedCostWei) && ok(p.gasLimitCap)
          && p.baseFeeCapWei <= p.feeCapWei && p.gasLimitCap * p.feeCapWei <= p.reservedCostWei
          ? null : "DISCOVERY_RESERVATION_INVALID";
      };
      const refused = new Map([
        ...discoveryPlans.map((p) => [p, refusedOf(p) ?? reservationProblem(p)]),
        ...built.plans.map((p) => [p, refusedOf(p)]),
      ].filter(([, r]) => r));
      // Each discovery plan carries its own reservation; one that alone exceeds the rolling revert budget left is not
      // forwarded, and the bridge re-checks the rest per plan, net of what this execute already sent.
      const eligible = discoveryPlans.filter((p) => !refused.has(p));
      const affordable = eligible.filter((p) => p.reservedCostWei <= remainingRevertWei(p.chainId));
      committedUsd.clear();
      planScope = null;
      try {
        const res = await session.executePlans([
          ...affordable.map((p) => withOwnScope(p, { discovery: true })),
          ...built.plans.filter((p) => !refused.has(p)).map((p) => withOwnScope(p)),
        ]);
        return { ...res, planSkips: [...built.skipped,
          ...[...refused].map(([{ id }, reason]) => ({ id, reason })),
          ...eligible.filter((p) => !affordable.includes(p)).map(({ id }) => ({ id, reason: "DISCOVERY_ROLLING_REVERT_BUDGET" }))] };
      } finally {
        planScope = null;
        committedUsd.clear();
      }
    } finally {
      executeStats.inFlight--;
      executeStats.finished++;
    }
  }
  return {
    signerAddress: session.signerAddress,
    chains: session.chains,
    session,
    discoveryQuoteHook,
    discoveryTerms(scan, config) {
      const chain = armedConfig.chains.get(scan.chainId);
      if (!chain) return { rollingBudgetWei: 0n };
      const units = toStrictBigInt(config.gasUnits ?? 0n, "gasUnits", { min: 0n, max: chain.maxGasLimit });
      return { baseFeePerGasWei: windowBaseFeeOf(chain, scan.baseFeePerGasWei), maxPriorityCapWei: chain.maxPriorityFeeWei * units,
        maxTxCostWei: chain.maxTxCostWei, rollingBudgetWei: remainingRevertWei(scan.chainId),
        bidShareBps: BigInt(armedConfig.priorityBidBps ?? 0),
        minNetProfitWeiFor: (chainId, candidate) => discoveryFloorWei(chainId, candidate) ?? 0n };
    },
    discoverySourceMatches: (id, chainId, source) => discoverySourceMatches(routes.get(id), chainId, source),
    bindDiscoveryPlan(args) {
      const chainId = args.scan.chainId;
      const chain = armedConfig.chains.get(chainId);
      const nativePrice = nativeUsdFor(chainId);
      const floor = discoveryFloorUsdMicros(args.candidate);
      // W68 dynamic bid (review fix): the bid shrinks to keep net - bid >= the engine's floor (and the chain's minimum
      // net profit), the signer's own rule; only a net under that floor is refused.
      const requiredWei = chain ? discoveryFloorWei(chainId, args.candidate) : null;
      const netWei = args.sized.netProfitWei;
      if (!nativePrice || requiredWei === null || typeof netWei !== "bigint" || netWei <= 0n || netWei < requiredWei) {
        throw new Error("DISCOVERY_PROFIT_BELOW_FLOOR");
      }
      let bidWei = args.sized.priorityBidWei ?? 0n;
      if (bidWei > netWei - requiredWei) bidWei = netWei - requiredWei;
      if (bidWei < 0n) bidWei = 0n;
      const units = toStrictBigInt(args.config.gasUnits, "gasUnits", { min: 21_000n, max: chain.maxGasLimit });
      const perGas = args.sized.priorityFeePerGasWei ?? 0n;
      const sized = { ...args.sized, priorityBidWei: bidWei, priorityFeePerGasWei: perGas < bidWei / units ? perGas : bidWei / units };
      const plan = bindDiscoveredFlashPlan({ ...args, sized, route: routes.get(args.candidate.opportunityId),
        hookAllowlist: hookAllowlists.get(chainId), v4Contracts: v4Contracts.get(chainId),
        chain, executor: executorByChain.get(chainId), windowBaseFeePerGasWei: windowBaseFeeOf(chain, args.scan.baseFeePerGasWei),
        nativeUsdMicro: nativePrice, rollingBudgetWei: remainingRevertWei(chainId) });
      return { ...plan, floorUsdMicros: floor };
    },
    // One execute at a time per engine session: the plan in hand (planScope: its floor and its discovery reservation)
    // and the reservations already sent (committedUsd) are session state the signer reads mid-plan, so a second concurrent execute
    // would overwrite them. Calls queue behind each other; a failed call never blocks the next one.
    execute(args) {
      const run = executeQueue.then(() => executeOnce(args));
      executeQueue = run.catch(() => {});
      return run;
    },
    executeStats: () => ({ ...executeStats }),
    statusFields: () => session.statusFields(),
    close: () => session.close(),
  };
}

const distinctProviderHosts = (urls) => new Set((Array.isArray(urls) ? urls : []).map(rpcProviderKey).filter(Boolean));

export function armedUniv4FluidScanHostProblems(armedConfig, cfg) {
  const problems = [];
  if (cfg?.useSample) return problems;
  if (cfg?.discovery) {
    const cid = strictChainId(cfg.discovery?.chainId ?? 1) ?? 1;
    const hosts = distinctProviderHosts(cfg.discoveryRpcUrls);
    if (hosts.size < 2) {
      problems.push(`ARMED_CHAIN_NEEDS_TWO_SCAN_RPC_HOSTS: chain ${cid}: ${hosts.size} distinct discovery RPC host(s); set UNIV4_RPC_URLS or UNIV4_FLUID_RPC_URLS to at least two providers`);
    }
  }
  const chains = armedConfig?.chains instanceof Map ? armedConfig.chains : new Map();
  const scanCid = Number(cfg?.scanChainId ?? 1);
  if (chains.has(scanCid) && ((Array.isArray(cfg?.rpcUrls) && cfg.rpcUrls.length > 0) || Boolean(cfg?.stateViewAddress))) {
    const hosts = distinctProviderHosts(cfg.rpcUrls);
    if (hosts.size < 2) {
      problems.push(`ARMED_CHAIN_NEEDS_TWO_SCAN_RPC_HOSTS: chain ${scanCid}: ${hosts.size} distinct scan RPC host(s); set UNIV4_FLUID_RPC_URLS to at least two providers`);
    }
  }
  return problems;
}

export async function main(argv = process.argv.slice(2), env = process.env, deps = {}) {
  let cli;
  let cfg;
  let arming = { armed: false, config: null };
  try {
    // Hard fail-closed check BEFORE anything else: UNIV4_FLUID_LIVE_ARMED=1 needs the complete live preflight and is
    // never honoured with --sample (LIVE_ARMED_REFUSED, exit 2); every other non-"0" value is refused as before.
    cli = parseCliArgs(argv);
    arming = resolveLiveArming(env, univ4FluidLiveSpec(env), { sampleMode: cli.useSample || env.UNIV4_FLUID_USE_SAMPLE === "1" });
    if (!arming.armed) enforceDisarmedMode(env);
    if (arming.armed) {
      const hostProblems = armedChainRpcHostProblems(arming.config);
      if (hostProblems.length) throw new LiveSignerError("LIVE_ARMED_REFUSED", `armed preflight failed: ${hostProblems.join("; ")}`);
    }
    cfg = loadRunnerConfig(arming.armed ? scanPlaneEnv(env, "UNIV4_FLUID_LIVE_ARMED") : env, {
      pollMs: cli.pollMs,
      stateDir: cli.stateDir,
      useSample: cli.useSample,
    });
    if (arming.armed) {
      const scanProblems = armedUniv4FluidScanHostProblems(arming.config, cfg);
      if (scanProblems.length) throw new LiveSignerError("LIVE_ARMED_REFUSED", `armed preflight failed: ${scanProblems.join("; ")}`);
    }
  } catch (err) {
    const code = err instanceof LiveArmViolationError || (err instanceof LiveSignerError && err.code === "LIVE_ARMED_REFUSED") ? 2 : 1;
    process.stderr.write(`[univ4_fluid_runner] FATAL: ${errText(err, 240)}\n`);
    process.exitCode = code;
    return { ok: false, exitCode: code, error: errText(err, 240) };
  }
  const scanEnv = arming.armed ? scanPlaneEnv(env, "UNIV4_FLUID_LIVE_ARMED") : env;
  if (String(env.UNIV4_FLUID_HOOK_ALLOWLIST ?? "").trim()) {
    process.stderr.write("[univ4_fluid_runner] UNIV4_FLUID_HOOK_ALLOWLIST is ignored: hooks are allow-listed per chain (UNIV4_FLUID_HOOK_ALLOWLIST_<chainId>)\n");
  }

  const breaker = createSafetyBreaker({
    statePath: cfg.breakerStatePath,
    haltPath: cfg.haltPath,
    maxRollingGasUsd: cfg.maxRollingGasUsd,
    windowS: cfg.breakerWindowS,
    maxConsecutiveReverts: cfg.maxConsecutiveReverts,
    now: deps.now,
  });

  let live = null;
  if (arming.armed) {
    try {
      live = await openUniv4FluidLive({ env, cfg, armedConfig: arming.config, breaker, deps });
    } catch (err) {
      const msg = `LIVE_ARMED_REFUSED: live preflight failed (${err?.code || "ERROR"}: ${errText(err, 200)})`;
      process.stderr.write(`[univ4_fluid_runner] FATAL: ${msg}\n`);
      process.exitCode = 2;
      return { ok: false, exitCode: 2, error: msg };
    }
    process.stderr.write(`[univ4_fluid_runner] LIVE ARMED: signer ${maskAddress(live.signerAddress)} on chain(s) ${live.chains.join(",")}\n`);
  }

  if (cli.once) {
    try {
      const res = await runScanOnce({ env: scanEnv, config: cfg, breaker, rpc: deps.rpc ?? null, inputs: deps.inputs ?? null, now: deps.now, live });
      process.stdout.write(`${redactUrl(serializeJsonSafe(res.status, 0))}\n`);
      return { ok: true, exitCode: 0, status: res.status };
    } finally {
      live?.close();
    }
  }

  // W68 push-by-default: the newHeads stream on the scan chain wakes cycles (each cycle still reads its head from the
  // HTTP RPC); the poll timer (its own setInterval) runs a cycle only while the stream is missing / stale, or
  // discovery scans another chain. The fallback
  // poll stays 3,000 ms here: Ethereum's 12 s blocks and a pinned discovery cycle make 1 s polling ~3x the RPC for
  // ~1 s mean detection; UNIV4_FLUID_WS_URLS is the lever. See push_trigger.mjs.
  const discoveryChainId = cfg.discovery && !cfg.useSample ? Number(cfg.discovery.chainId ?? 1) : null;
  const push = createEvmPushSet({
    chains: cfg.useSample
      ? []
      : [
          { label: "scan", chain: Number(cfg.scanChainId), wsUrls: cfg.wsUrls, rpcUrls: cfg.rpcUrls, scanned: true },
          ...(discoveryChainId !== null && discoveryChainId !== Number(cfg.scanChainId)
            ? [{ label: "discovery", chain: discoveryChainId, wsUrls: [], scanned: true }]
            : []),
        ],
    pollMs: cfg.pollMs,
    now: deps.now ?? Date.now,
    ...(deps.pushMinWakeSpacingMs !== undefined ? { minWakeSpacingMs: deps.pushMinWakeSpacingMs } : {}),
  });
  UNIV4_SOAK_METRICS.attachPushTrigger(() => push.set.health());
  let pollDue = true; // the first cycle always runs
  // W68 round 5 (Gemini P1, starvation): the poll timer and the SIGINT / SIGTERM handlers are in place BEFORE the stream
  // opens, and main() waits only for the FIRST cycle (a one-shot latch), never for the coalesced loop to go idle (its
  // trigger() drains until idle, which a steady stream of wakes can postpone forever). `stopped` makes every run queued
  // after shutdown a no-op.
  let stopped = false;
  let firstCycleDone;
  const firstCycle = new Promise((resolve) => {
    firstCycleDone = resolve;
  });
  const loop = createCoalescedLoop(
    async () => {
      try {
        if (stopped) return;
        const woken = await push.set.takeWakes();
        if (stopped) return; // shut down during the wake spacing
        const polled = pollDue;
        pollDue = false;
        const wsHead = woken.scan ?? null;
        if (!polled && !wsHead) return; // a queued run whose wake an earlier cycle consumed
        await runScanOnce({
          env: scanEnv,
          config: cfg,
          breaker,
          rpc: deps.rpc ?? null,
          inputs: deps.inputs ?? null,
          wsHead,
          now: deps.now,
          live,
        });
      } finally {
        firstCycleDone();
      }
    },
    {
      onError: (err) => {
        process.stderr.write(`[univ4_fluid_runner] scan error: ${errText(err, 200)}\n`);
      },
    },
  );

  let wsTrigger = null;
  const timer = setInterval(() => {
    if (stopped || !push.set.onPollTick()) return;
    pollDue = true;
    void loop.trigger();
  }, cfg.pollMs);
  // W68 round 6 (Gemini P1, finding 2): drain BEFORE release. Synchronously stop (queued runs become no-ops), clear the
  // poll timer, close the stream and drop the signal handlers; then await the ONE in-flight cycle and only then close the
  // live session (signer lock). Bounded by SHUTDOWN_DRAIN_TIMEOUT_MS: on timeout the lock is NOT released here and a
  // direct run exits the process (see push_trigger.mjs SHUTDOWN_DRAIN_TIMEOUT_MS for the trade-off). Returns a promise
  // resolving { drained } once the session is closed (or the drain gave up).
  let stopping = null;
  const shutdown = () => {
    if (stopping) return stopping;
    stopped = true;
    clearInterval(timer);
    if (wsTrigger) wsTrigger.close();
    process.removeListener("SIGINT", shutdown);
    process.removeListener("SIGTERM", shutdown);
    stopping = (async () => {
      const { drained } = await drainInFlight(() => loop.idle(), { timeoutMs: deps.shutdownDrainTimeoutMs ?? SHUTDOWN_DRAIN_TIMEOUT_MS });
      if (!drained) {
        process.stderr.write("[univ4_fluid_runner] SHUTDOWN_DRAIN_TIMEOUT: the in-flight cycle did not finish; exiting with the signer lock held\n");
        process.exitCode = SHUTDOWN_DRAIN_TIMEOUT_EXIT_CODE;
        const exit = deps.exitOnDrainTimeout ?? (isDirectRun ? (c) => process.exit(c) : null);
        if (typeof exit === "function") exit(SHUTDOWN_DRAIN_TIMEOUT_EXIT_CODE);
        return { drained: false };
      }
      live?.close();
      process.exitCode = 0;
      return { drained: true };
    })();
    return stopping;
  };
  process.once("SIGINT", shutdown);
  process.once("SIGTERM", shutdown);

  // The stream opens only now, with every control already armed.
  if (!cfg.useSample && cfg.wsUrls.length > 0) {
    try {
      wsTrigger = createWsNewHeadsTrigger({
        urls: cfg.wsUrls,
        expectedChainId: Number(cfg.scanChainId),
        WebSocketImpl: deps.WebSocketImpl ?? globalThis.WebSocket,
        env: scanEnv,
        onHead: (h) => {
          if (stopped) return false;
          const ts = h.timestampS !== null && h.timestampS !== undefined ? h.timestampS * 1000n : null;
          const gate = push.gates.scan;
          if (gate && !gate.offer({ ...h, seq: h.number, timestampMs: ts, hash: h.hash ?? null })) return false; // exact repeat (fan-in): no extra wake
          push.set.notePush();
          void loop.trigger();
          return true;
        },
        onClose: ({ openSockets }) => {
          if (openSockets === 0) push.gates.scan?.markDown();
        },
        onError: ({ endpoint, error }) => {
          process.stderr.write(`[univ4_fluid_runner] ws newHeads warning (${endpoint}): ${error}\n`);
        },
      });
    } catch (err) {
      shutdown();
      throw err;
    }
  }

  void loop.trigger(); // the first cycle (polled); main() returns once THAT cycle is done, whatever the stream does
  await firstCycle;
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
