/**
 * APEX MEV kit v3.0 — ultra-low-latency HyperEVM (chain 999) keeper. ADDITIVE: it wraps the sealed v2.5 engine
 * (keeper_engine.mjs createKeeper, its Breaker, gates and send path) without editing any of the 18 sealed files, so
 * `node mev_bot/verify_launch_lock.mjs --require-artifact` stays 18/18 and the v2.5 soak runs unchanged beside it.
 *
 * Ships DISARMED. It signs only when APEX_MEV_V3_LIVE_ARMED=1 AND APEX_MEV_LIVE_ARMED=1 (either alone: DRY_RUN), the
 * launch lock is intact, every RPC URL is https:// (or loopback http://) and the WS URL wss:// (or loopback ws://),
 * APEX_TREASURY_ADDRESS is set (the executor's treasury() must equal it and it may not be the operator), and every
 * sealed startup gate passes (bytecode == sealed artifact, key == on-chain operator, executor unpaused, small blocks).
 *
 * What changes against v2.5 (the 2026-12-01 latency audit; see v3_fast_rpc.mjs and v3_local_sizer.mjs):
 *   - the scan's gas context comes from the WS newHeads header (0 round trips; network fallback when it is stale)
 *   - allMids, the kHYPE oracle and the hourly WOOFi re-verification run on background timers; a scan never waits
 *     on them (a stale price snapshot reads as no price; WOOFi legs switch off if the re-verification is overdue)
 *   - arbitrage sizing is local (exact BigInt V3 / Algebra / WOOFi math, optional N-API) and verified with ONE batched
 *     round trip carrying every executor simulation and gas estimate of the 2-hop, WOOFi AND 3-hop routes together:
 *     a scan is 2 round trips (the per-block Multicall3 read + the verification batch) instead of 6-21
 *   - the breaker is the sealed Breaker with its HALT file and breaker_state.json mirrored in memory (fs.watch +
 *     debounced async re-validation): in its steady state a pre-sign check reads nothing from disk; any change event,
 *     a stale mirror, a broken watcher or any non-steady state (tripped, corrupt, cooldown, unwritable) runs the exact
 *     sealed synchronous check instead. Persistence on every state transition is the sealed synchronous atomic write
 *   - armed sends go through createFastBroadcastProvider: ONE micro-batched pre-send round trip, the nonce from memory,
 *     a durable pending-tx journal (v3_pending_tx.json) written before the broadcast, a parallel broadcast to every
 *     verified endpoint, and reconciliation of an unresolved record on chain (receipt or nonce) before any other send
 *
 * State (separate from the v2.5 soak): state/paper/mev_bot_v3/ (breaker_state.json, HALT, v3_pending_tx.json,
 * v3_events.jsonl, v3_keeper_status.json + keeper_status.json with the live HYPE gas balance). mev_bot/HALT and the fleet's
 * GLOBAL_HALT stop v3; armed, an active armed v2.5 refuses every send and a signer lock admits one signer per key.
 *
 * Usage:
 *   node mev_bot/v3/v3_fast_keeper.mjs --once
 *   node mev_bot/v3/v3_fast_keeper.mjs                # WS newHeads (APEX_HYPEREVM_WS_URL), heartbeat poll fallback
 *   node mev_bot/v3/v3_fast_keeper.mjs --liq-only     # HyperLend liquidations only (APEX_V3_LIQ_ONLY=1)
 *
 * W68 sub-second HyperLend lane (all opt-in): APEX_V3_LIQ_FAST_LANE=1 sends a liquidation netting >= APEX_V3_LIQ_BYPASS_FLOOR_USD
 * (default $25) without waiting on the arbitrage stage (it claims the scan's one slot; the arb is SKIP_OUTRANKED);
 * APEX_V3_MAX_SEND_ELAPSED_MS (50-5000, default 0 = off) refuses any send once the newHeads header is older than that
 * (HyperEVM burns the priority fee of a reverted tx); APEX_V3_PREWARM_HF (default 1.08, 0 = off) pre-plans borrowers
 * with 1.0 <= HF <= it off the scan path. Liquidation calls of all borrowers verify in ONE micro-batched round trip.
 */

import { AsyncLocalStorage } from "node:async_hooks";
import fs from "node:fs";
import path from "node:path";
import { performance } from "node:perf_hooks";
import { fileURLToPath } from "node:url";
import { ethers } from "ethers";
import { assertLaunchLockIntact } from "../verify_launch_lock.mjs";
import {
  CHAIN_ID, ROOT, KIT_DIR, TOKENS, POOLS, IFACE, HYPERLEND, ethCall, decodeResult, makeRpc, makeFailoverRpc, rpcUrlsFromEnv, loadArtifact, fetchHlMids, redactUrl, errText, sanitizeLogText,
  createCoalescedRunner, sleep,
} from "../hyperevm_common.mjs";
import {
  Breaker, parseBreakerState, createKeeper, loadConfig, makeIndexRpc, feePlan, smallBlockLimit, findSpreads, findCycles, findWoofiArbs,
  poolDepthUsd, v3ArbCall, woofiArbCall, poolStep, algebraDecayView, priorityBid, minProfitFloor, usdToRaw, usdToRawCeil, rawToUsd,
  tokenMeta, tokenUsd, CYCLE_HUBS, WOOFI_REVERIFY_MS, ALGEBRA_REGIMES, candidateBidShare, dailyGasCapWei,
} from "../keeper_engine.mjs";
import {
  V3_KIT_VERSION, armedUrlProblem, makeFastProvider, makeFastRpc, makeHeaderRpc, makeCountingRpc, makeMicroBatchRpc, createHeadTracker,
  createSnapshotRefresher, createFastBroadcastProvider, createNonceCache, createTxJournal, subscribeNewHeads, receiptAny,
} from "./v3_fast_rpc.mjs";
import { createLocalSizer, loadNapiSizer, verificationSizes, mapBounded, aaveFullCloseCover, debtUpperFromCover } from "./v3_local_sizer.mjs";
import { LIVE_ORDER_CAPABLE as ORACLE_PUSH_LIVE_ORDER_CAPABLE, buildOraclePushPlan } from "./v3_oracle_push_liquidator.mjs";
import { LIVE_ORDER_CAPABLE as SPLIT_LIVE_ORDER_CAPABLE, splitSwap } from "./v3_split_swap_router.mjs";
import {
  LIVE_ORDER_CAPABLE as CASCADE_LIVE_ORDER_CAPABLE, createCascadeScheduler, packCascade, planOracleTick, precomputeCascade,
} from "./v3_cascade_scheduler.mjs";

export const V3_STATE_DIR = path.join(ROOT, "state", "paper", "mev_bot_v3");
export const GLOBAL_HALT_FILE = path.join(ROOT, "state", "paper", "mev_bot", "HALT");   // the v2.5 kill switch stops v3 too
export const DEFAULT_EXTRA_HALT_FILES = Object.freeze([GLOBAL_HALT_FILE, path.join(ROOT, "state", "paper", "GLOBAL_HALT")]);  // + fleet /halt all
export const SIGNER_LOCK_DIR = path.join(ROOT, "state", "paper");
export const DEFAULT_GAS_FLOOR_WEI = 500_000_000_000_000_000n;                          // 0.5 HYPE, the fleet supervisor's floor
export const V25_STATUS_FILE = path.join(ROOT, "state", "paper", "mev_bot", "keeper_status.json");
export const V25_FELIX_STATUS_FILE = path.join(ROOT, "state", "paper", "mev_bot", "felix_keeper_status.json");
export const V25_ACTIVE_WINDOW_MS = 5 * 60_000;
export const V3_MODE_ARMED = "LIVE_ARMED_ATOMIC_V3";
export const V3_MODE_DRY_VIRTUAL = "DRY_RUN_VIRTUAL_EXECUTOR_V3";
export const V3_MODE_DRY = "DRY_RUN_WS_KEEPER_V3";
const MAX = ethers.MaxUint256;
const HEX_QTY = /^0x[0-9a-fA-F]{1,64}$/;
const lc = (a) => String(a ?? "").toLowerCase();
// the same conversions keeper_engine uses (not exported there)
export const gweiToWei = (g) => ethers.parseUnits(Number(g).toFixed(9), "gwei");
export const hypeToWei = (h) => ethers.parseEther(Number(h).toFixed(18));

// ---------------------------------------------------------------------------------------------------------------
// Config
// ---------------------------------------------------------------------------------------------------------------
/** v3-only settings (the sealed loadConfig keeps every v2.5 setting). A bad value throws without echoing it. */
export function loadV3Config(env = process.env) {
  const num = (k, d, { min = -Infinity, max = Infinity } = {}) => {
    const raw = env[k];
    const v = raw === undefined || raw === "" ? d : Number(raw);
    if (!Number.isFinite(v) || v < min || v > max) throw new Error(`config ${k} is not a number in [${min}, ${max}]`);
    return v;
  };
  const points = String(env.APEX_V3_VERIFY_POINTS || "1,0.5").split(",").map((x) => Number(x.trim())).filter((x) => Number.isFinite(x) && x > 0 && x <= 1);
  if (!points.length || points.length > 4) throw new Error("config APEX_V3_VERIFY_POINTS must list 1-4 fractions in (0, 1]");
  const floorRaw = String(env.APEX_V3_GAS_FLOOR_WEI ?? "").trim();
  if (floorRaw && !/^\d{1,30}$/.test(floorRaw)) throw new Error("config APEX_V3_GAS_FLOOR_WEI must be an integer wei amount");
  // strict 0/1 switches (unset = off); any other value refuses without echoing it
  const flag = (k) => {
    const raw = env[k];
    if (raw === undefined || raw === "" || raw === "0") return false;
    if (raw === "1") return true;
    throw new Error(`config ${k} must be 0 or 1`);
  };
  // 0 = off; otherwise a number in [lo, hi]
  const offOr = (k, d, lo, hi) => {
    const v = num(k, d, { min: 0, max: hi });
    if (v !== 0 && v < lo) throw new Error(`config ${k} must be 0 (off) or a number in [${lo}, ${hi}]`);
    return v;
  };
  return {
    v3Armed: env.APEX_MEV_V3_LIVE_ARMED === "1",
    maxHeadServeMs: num("APEX_V3_MAX_HEAD_SERVE_MS", 2_000, { min: 200, max: 10_000 }),
    midsRefreshMs: num("APEX_V3_MIDS_REFRESH_MS", 3_000, { min: 500, max: 60_000 }),
    midsMaxAgeMs: num("APEX_V3_MIDS_MAX_AGE_MS", 20_000, { min: 2_000, max: 120_000 }),
    oracleRefreshMs: num("APEX_V3_ORACLE_REFRESH_MS", 5_000, { min: 1_000, max: 60_000 }),
    woofiPrefetchMs: num("APEX_V3_WOOFI_PREFETCH_MS", 300_000, { min: 10_000, max: 1_800_000 }),
    verifyPoints: [...new Set(points)].sort((a, b) => b - a),
    verifyBatchMax: num("APEX_V3_VERIFY_BATCH_MAX", 40, { min: 1, max: 200 }),
    presendBatchMax: num("APEX_V3_PRESEND_BATCH_MAX", 16, { min: 1, max: 64 }),
    broadcastTimeoutMs: num("APEX_V3_BROADCAST_TIMEOUT_MS", 2_500, { min: 300, max: 30_000 }),
    receiptPollMs: num("APEX_V3_RECEIPT_POLL_MS", 200, { min: 50, max: 5_000 }),
    mirrorDebounceMs: num("APEX_V3_MIRROR_DEBOUNCE_MS", 10, { min: 0, max: 1_000 }),
    mirrorMaxAgeMs: num("APEX_V3_MIRROR_MAX_AGE_MS", 1_000, { min: 100, max: 60_000 }),
    reconcileEveryMs: num("APEX_V3_RECONCILE_MS", 2_000, { min: 250, max: 60_000 }),
    heartbeatMs: num("APEX_V3_HEARTBEAT_MS", 3_000, { min: 250, max: 60_000 }),
    wsSilentTimeoutMs: num("APEX_V3_WS_SILENT_TIMEOUT_MS", 15_000, { min: 0, max: 300_000 }),
    planConcurrency: num("APEX_V3_PLAN_CONCURRENCY", 4, { min: 1, max: 16 }),
    gasRefreshMs: num("APEX_V3_GAS_REFRESH_MS", 5_000, { min: 1_000, max: 300_000 }),
    gasMaxAgeMs: num("APEX_V3_GAS_MAX_AGE_MS", 30_000, { min: 2_000, max: 600_000 }),
    gasFloorWei: floorRaw ? BigInt(floorRaw) : DEFAULT_GAS_FLOOR_WEI,
    // unset keeps the sealed APEX_MIN_PROFIT_USD (default 0.08); an explicit value is an owner risk-limit decision
    minProfitUsd: env.APEX_V3_MIN_PROFIT_USD ? num("APEX_V3_MIN_PROFIT_USD", 0.5, { min: 0.01, max: 1_000_000 }) : null,
    extraTokens: parseExtraList(env.APEX_V3_EXTRA_TOKENS, "APEX_V3_EXTRA_TOKENS", (t, i, all) => !extraTokenProblem(t, TOKENS, all.slice(0, i))),
    extraPools: parseExtraList(env.APEX_V3_EXTRA_POOLS, "APEX_V3_EXTRA_POOLS", (p) =>
      /^[A-Za-z0-9_]{1,48}$/.test(p.label) && /^[a-z0-9_]{1,24}$/.test(p.dex) && isChecksumHexAddr(p.address)),
    // W68 HyperLend sub-second fast lane (every switch off by default: the cross-stage ranking is unchanged)
    liqOnly: flag("APEX_V3_LIQ_ONLY"),                      // a dedicated liquidation sniper: no arbitrage stage at all
    liqOnlyMorpho: flag("APEX_V3_LIQ_ONLY_MORPHO"),         // liq-only keeps the Morpho stage only when this is 1 too
    liqFastLane: flag("APEX_V3_LIQ_FAST_LANE"),             // a liquidation >= liqBypassFloorUsd sends without waiting on the arb
    liqBypassFloorUsd: num("APEX_V3_LIQ_BYPASS_FLOOR_USD", 25, { min: 0.01, max: 1_000_000 }),
    maxSendElapsedMs: offOr("APEX_V3_MAX_SEND_ELAPSED_MS", 0, 50, 5_000),   // 0: telemetry only
    prewarmHf: offOr("APEX_V3_PREWARM_HF", 1.08, 1, 2),                     // 0: no pre-warmed liquidation templates
    prewarmMax: num("APEX_V3_PREWARM_MAX", PREWARM_MAX_ENTRIES, { min: 1, max: PREWARM_MAX_ENTRIES }),
  };
}

/** The pre-warmed liquidation template cache: at most 64 borrowers, each template valid for at most PREWARM_MAX_AGE_MS. */
export const PREWARM_MAX_ENTRIES = 64;
export const PREWARM_MAX_AGE_MS = 60_000;
const PREWARM_DEBT_TOLERANCE = 0.005;                    // a debt change above 0.5% (borrow / repay) invalidates the template
const PREWARM_LT_TOLERANCE = 0.001;                      // a weighted liquidation-threshold change (collateral mix) invalidates it
const WAD = 10n ** 18n;
const CLOSE_FACTOR_HF = 95n * 10n ** 16n;                // the sealed planLiquidation's 100% close-factor tier (HF < 0.95)
const SLOT_WAIT_MAX_MS = 10_000;                         // a sealed send in flight without a claim is waited on at most this long
// the sealed gate refusals a deadline barrier (+Infinity floor) produces mid-send; reported as the deadline refusal
const DEADLINE_MASKED = new Set(["SKIP_BELOW_MIN_PROFIT", "SKIP_RESIM_PROFIT_VANISHED"]);
// keeper_engine's AAVE interfaces (not exported): cold-start metadata and the oracle re-price of a pre-warmed template
const AAVE_V3 = {
  provider: new ethers.Interface(["function getPoolDataProvider() view returns (address)", "function getPriceOracle() view returns (address)"]),
  pool: new ethers.Interface(["function getReservesList() view returns (address[])"]),
  oracle: new ethers.Interface(["function getAssetPrice(address) view returns (uint256)"]),
  erc20: new ethers.Interface(["function decimals() view returns (uint8)"]),
};

/**
 * The position fingerprint of a HyperLend health row: debt in base units and 1/LT (collateralBase / (HF x debtBase)),
 * which is constant while the collateral MIX is (a price move changes HF and collateral value, not 1/LT). null when the
 * row cannot be fingerprinted (missing fields, zero debt): such a borrower is never served from the cache.
 */
export function positionFingerprint(row) {
  try {
    const debt = BigInt(row?.debtBase);
    const col = BigInt(row?.collateralBase);
    const hf = BigInt(row?.healthFactor);
    if (debt <= 0n || col <= 0n || hf <= 0n) return null;
    const ltInv = Number((col * WAD * 1_000_000n) / (hf * debt)) / 1e6;
    if (!Number.isFinite(ltInv) || ltInv <= 0) return null;
    return { debt, ltInv, closeTier: hf < CLOSE_FACTOR_HF ? "FULL" : "HALF" };
  } catch {
    return null;
  }
}

/** True only when a cached fingerprint still describes the position (same close-factor tier, debt and collateral mix). */
export function fingerprintMatches(cached, cur) {
  if (!cached || !cur || cached.closeTier !== cur.closeTier) return false;
  const dd = Number(cur.debt > cached.debt ? cur.debt - cached.debt : cached.debt - cur.debt) / Number(cached.debt);
  return dd <= PREWARM_DEBT_TOLERANCE && Math.abs(cur.ltInv - cached.ltInv) / cached.ltInv <= PREWARM_LT_TOLERANCE;
}

/** A JSON array of owner-verified entries (no address is built in); one bad entry refuses the whole list. */
function parseExtraList(raw, key, valid) {
  if (!String(raw ?? "").trim()) return [];
  let list = null;
  try { list = JSON.parse(raw); } catch { /* refused below */ }
  if (!Array.isArray(list) || list.length > 32 || !list.every((x, i) => x && typeof x === "object" && !Array.isArray(x) && valid(x, i, list))) throw new Error(`config ${key} must be a JSON array of valid entries`);
  return list;
}

/** Owner-verified extra tokens (beHYPE, wstHYPE, USDe, feUSD, ...) join this process's token table, never replacing a sealed
 * entry; without hlCoin or usdPeg 1 a token has no price (3-hop intermediate only). Extra pools still pass inspectPool. */
export function registerExtraTokens(list, tokens = TOKENS) {
  const added = [];
  for (const t of list || []) {
    const had = tokens[t?.sym];
    if (had?.v3Extra && had.address === t.address && had.decimals === t.decimals) continue;   // the same entry, registered before
    const why = extraTokenProblem(t, tokens);
    if (why) throw new Error(`extra token ${String(t?.sym).slice(0, 16)} refused: ${why}`);
    tokens[t.sym] = { address: t.address, decimals: t.decimals, hlCoin: t.hlCoin ?? null, ...(t.usdPeg === 1 ? { usdPeg: 1 } : {}), v3Extra: true };
    added.push(t.sym);
  }
  return added;
}

/** A strict EIP-55 checksummed, non-zero 0x address (no all-lowercase, no ICAP). */
export function isChecksumHexAddr(a) {
  try {
    return typeof a === "string" && /^0x[0-9a-fA-F]{40}$/.test(a) && a !== ethers.ZeroAddress && ethers.getAddress(a) === a;
  } catch {
    return false;
  }
}

/** Why an extra token entry is refused (null: accepted): shape, decimals 1-18, and no symbol (any case) or address clash. */
export function extraTokenProblem(t, tokens = TOKENS, earlier = []) {
  if (!/^[A-Za-z][A-Za-z0-9]{0,15}$/.test(String(t?.sym ?? ""))) return "BAD_SYMBOL";
  if (!isChecksumHexAddr(t.address)) return "ADDRESS_NOT_EIP55_NONZERO";
  if (!Number.isSafeInteger(t.decimals) || t.decimals < 1 || t.decimals > 18) return "DECIMALS_NOT_1_TO_18";
  if (!(t.usdPeg == null || t.usdPeg === 1) || !(t.hlCoin == null || /^[A-Z0-9]{1,12}$/.test(t.hlCoin))) return "BAD_PRICE_SOURCE";
  const taken = [...Object.entries(tokens).map(([sym, x]) => ({ sym, address: x.address })), ...earlier];
  if (taken.some((x) => lc(x.sym) === lc(t.sym))) return "SYMBOL_COLLISION";
  if (taken.some((x) => lc(x.address) === lc(t.address))) return "ADDRESS_COLLISION";
  return null;
}

/** ERC20.decimals() of every extra token, read on chain in one batch: throws unless each equals its configured decimals. */
export async function verifyExtraTokenDecimals(rpc, list) {
  if (!list?.length) return [];
  let res;
  try {
    res = await rpc.batch(list.map((t) => ethCall(t.address, IFACE.erc20, "decimals")));
  } catch (err) {
    throw new Error(`extra token decimals() unreadable (${errText(err, 80)}): refusing to start`);
  }
  list.forEach((t, i) => {
    const d = decodeResult(IFACE.erc20, "decimals", res?.[i])?.[0];
    if (d == null || Number(d) !== t.decimals) throw new Error(`extra token ${t.sym}: on-chain decimals() ${d == null ? "unreadable" : Number(d)} != configured ${t.decimals}: refusing to start`);
  });
  return list.map((t) => t.sym);
}

/**
 * The environment the sealed loadConfig sees: APEX_MEV_LIVE_ARMED stays "1" only when APEX_MEV_V3_LIVE_ARMED is "1"
 * too (v3 never arms on the v2.5 flag alone). Nothing else changes.
 */
export function effectiveArmedEnv(env = process.env) {
  const armed = env.APEX_MEV_LIVE_ARMED === "1" && env.APEX_MEV_V3_LIVE_ARMED === "1";
  return { ...env, APEX_MEV_LIVE_ARMED: armed ? "1" : "0" };
}

/**
 * Fail-closed mutual exclusion between armed v2.5 and armed v3 keepers sharing mev_bot/.env & one operator key.
 * Running both armed doubles daily-gas / revert budgets and races nonces. Returns null when safe, or a refusal string.
 */
export function v25ArmedConflict({ statusFile = V25_STATUS_FILE, armedMode = "LIVE_ARMED_ATOMIC", maxAgeMs = V25_ACTIVE_WINDOW_MS, now = () => Date.now() } = {}) {
  if (!statusFile) return null;
  let doc;
  let st;
  try {
    st = fs.statSync(statusFile);
    doc = JSON.parse(fs.readFileSync(statusFile, "utf8"));
  } catch (err) {
    if (err?.code === "ENOENT") return null;          // no v2.5 status at all; any other error fails closed
    return `v2.5 status file unreadable/corrupt (${path.basename(statusFile)}, ${err?.code || "invalid JSON"}): stop v2.5 and inspect state/paper/mev_bot before arming v3`;
  }
  if (!doc || typeof doc !== "object" || Array.isArray(doc) || typeof doc.mode !== "string" || !doc.mode) {
    return `v2.5 status file unreadable/corrupt (${path.basename(statusFile)}, no mode): stop v2.5 and inspect state/paper/mev_bot before arming v3`;
  }
  const mode = doc.mode;
  if (mode !== armedMode && !mode.startsWith("LIVE_ARMED")) return null;
  const ts = Date.parse(String(doc?.asOfUtc || ""));
  const refMs = Number.isFinite(ts) ? ts : st.mtimeMs;
  const ageMs = now() - refMs;
  if (!Number.isFinite(ageMs) || ageMs <= maxAgeMs) {
    return `v2.5 armed keeper appears active (${mode}, age ${Number.isFinite(ageMs) ? Math.max(0, Math.round(ageMs / 1000)) : "?"}s): stop v2.5 before arming v3 to prevent nonce races and doubled gas/revert budgets`;
  }
  return null;
}

/**
 * The armed preflight the CLI runs before anything is read with a key: both flags, https:// / loopback RPC URLs,
 * wss:// / loopback WS URL, an executor, a cold treasury, and mutual exclusion against an active armed v2.5 keeper.
 */
export function v3ArmPreflight({ env = process.env, urls = [], wsUrl = "", v25StatusFile = V25_STATUS_FILE, now = () => Date.now() } = {}) {
  const v3Armed = env.APEX_MEV_V3_LIVE_ARMED === "1";
  const legacy = env.APEX_MEV_LIVE_ARMED === "1";
  const armed = v3Armed && legacy;
  const problems = [];
  if (armed) {
    if (!urls.length) problems.push("no RPC endpoint configured");
    for (const u of urls) {
      const p = armedUrlProblem(u);
      if (p) problems.push(`RPC ${redactUrl(u)}: ${p}`);
    }
    if (!String(wsUrl || "").trim()) problems.push("APEX_HYPEREVM_WS_URL is required armed (the newHeads trigger)");
    else {
      const p = armedUrlProblem(wsUrl, { ws: true });
      if (p) problems.push(`WS ${redactUrl(wsUrl)}: ${p}`);
    }
    if (!String(env.APEX_EXECUTOR_ADDRESS || "").trim()) problems.push("APEX_EXECUTOR_ADDRESS is required armed");
    if (!String(env.APEX_TREASURY_ADDRESS || "").trim()) problems.push("APEX_TREASURY_ADDRESS is required armed (cold treasury verification)");
    const conflict = v25ArmedConflict({ statusFile: v25StatusFile, armedMode: "LIVE_ARMED_ATOMIC", now });
    if (conflict) problems.push(conflict);
  }
  const notice = legacy && !v3Armed ? "APEX_MEV_LIVE_ARMED=1 without APEX_MEV_V3_LIVE_ARMED=1: v3 stays DRY_RUN (both flags arm v3)" : null;
  return { armed, v3Armed, legacy, ok: problems.length === 0, problems, notice };
}

// One signer per (chain, key), operator gas telemetry, stuck-nonce replacement
export const signerLockPath = (chainId, address, dir = SIGNER_LOCK_DIR) => path.join(dir, `.signer_lock_${chainId}_${lc(address)}.lock`);
const pidAlive = (pid) => { try { return process.kill(pid, 0); } catch (err) { return err?.code === "EPERM"; } };   // EPERM: alive
const readLock = (file) => { try { const p = JSON.parse(fs.readFileSync(file, "utf-8"))?.pid; return Number.isSafeInteger(p) && p > 0 ? p : null; } catch { return null; } };

/** The exclusive lock of (chainId, address), hard-linked into place (atomic). A live or unreadable holder refuses; a dead
 * holder's lock is moved aside atomically and discarded only if it is still that holder's (else it is put back). */
export function acquireSignerLock({ chainId = CHAIN_ID, address, dir = SIGNER_LOCK_DIR, pid = process.pid, isAlive = pidAlive, now = () => Date.now() }) {
  const file = signerLockPath(chainId, address, dir);
  const release = () => readLock(file) === pid && fs.rmSync(file, { force: true });
  const refuse = (reason) => ({ ok: false, file, reason });
  try {
    fs.mkdirSync(dir, { recursive: true });
    for (let attempt = 0; attempt < 2; attempt++) {
      const tmp = `${file}.${pid}.tmp`;
      let code = null;
      try {
        fs.writeFileSync(tmp, JSON.stringify({ pid, chainId, address: lc(address), acquiredAtUtc: new Date(now()).toISOString() }));
        fs.linkSync(tmp, file);
      } catch (e) {
        code = e?.code || "ERROR";
      } finally {
        fs.rmSync(tmp, { force: true });
      }
      const holder = code === "EEXIST" ? readLock(file) : null;
      if (!code || holder === pid) return { ok: true, file, release };
      if (code !== "EEXIST") return refuse(`SIGNER_LOCK_UNAVAILABLE (${code})`);
      if (holder == null) return refuse("SIGNER_LOCK_CORRUPT: delete it once no keeper signs with this key");
      if (isAlive(holder)) return refuse(`SIGNER_LOCK_HELD: pid ${holder} already signs for this key on chain ${chainId}`);
      if (!reapStaleLock(file, holder, pid, isAlive)) return refuse("SIGNER_LOCK_RACE: another keeper is reclaiming this lock");
    }
  } catch (err) {
    return refuse(`SIGNER_LOCK_UNAVAILABLE (${err?.code || "ERROR"})`);
  }
  return refuse("SIGNER_LOCK_RACE: another keeper is taking this lock");
}

/** Remove a dead holder's lock under the exclusive reaper lock `<lock>.reap` (wx), only while it is still that holder's. */
function reapStaleLock(file, holder, pid, isAlive) {
  const reap = `${file}.reap`;
  const take = () => {
    try {
      fs.writeFileSync(reap, JSON.stringify({ pid }), { flag: "wx" });
      return true;
    } catch (e) {
      if (e?.code !== "EEXIST") throw e;
      return false;
    }
  };
  if (!take()) {
    const rp = readLock(reap);
    if (rp == null || (rp !== pid && isAlive(rp))) return false;   // a live (or still-writing) reaper: back off
    fs.rmSync(reap, { force: true });                               // a dead reaper's leftover
    if (!take()) return false;
  }
  try {
    if (readLock(file) === holder) fs.rmSync(file, { force: true });  // never a lock a live contender took meanwhile
    return true;
  } finally {
    fs.rmSync(reap, { force: true });
  }
}

/** The operator's HYPE balance (read off the scan path) for the fleet supervisor's gas-floor watchdog; its key
 * gas_balance_base_units is set only while fresh (stale = no reading: the supervisor fails closed when armed). */
export function createGasTelemetry({ rpc, address = null, floorWei = DEFAULT_GAS_FLOOR_WEI, maxAgeMs = 30_000, now = () => Date.now() }) {
  const s = { address: address ? lc(address) : null, balance: null, at: null, error: null };
  let inflight = null;                                    // single flight: a slow read never lands after a fresher one
  const read = async () => {
    if (!s.address || !rpc) return false;
    const v = await Promise.resolve().then(() => rpc.call("eth_getBalance", [s.address, "latest"])).catch((err) => ({ err }));   // never rejects
    if (typeof v === "string" && HEX_QTY.test(v)) return Boolean(Object.assign(s, { balance: BigInt(v), at: now(), error: null }));
    s.error = v?.err ? errText(v.err?.message || v.err, 80) : "BALANCE_MALFORMED";
    return false;
  };
  return {
    setAddress: (a) => (s.address = a ? lc(a) : null),
    refresh() {
      if (!inflight) inflight = read().finally(() => (inflight = null));
      return inflight;
    },
    fields() {
      const fresh = s.balance != null && now() - s.at <= maxAgeMs;
      // the supervisor's balance keys exist ONLY while fresh: absent = MISSING (fail closed armed, not a false breach)
      const bal = fresh ? s.balance.toString() : undefined;
      return { gasAsset: "HYPE", operatorAddress: s.address, operatorBalanceWei: bal, gas_balance_base_units: bal, lastOperatorBalanceWei: s.balance?.toString() ?? null,
        gasObservedAtMs: s.at, gasFloorWei: floorWei.toString(), gasFresh: fresh, gasFloorBreached: fresh ? s.balance < floorWei : null, gasError: s.error };
    },
  };
}

/** An UNSIGNED 0-value self-transfer replacing a stuck nonce (fees bumped >= bumpBps). Nothing signs or sends it here;
 * sendAllowed is false unless both arm flags are "1". */
export function buildCancelNonceTx({ from, nonce, baseFeeWei, stuckMaxFeeWei = 0n, stuckPriorityWei = 0n, minPriorityWei = 1n, bumpBps = 1_250, chainId = CHAIN_ID, env = process.env }) {
  const fail = (what) => {
    throw new Error(`buildCancelNonceTx: ${what}`);
  };
  if (!isChecksumHexAddr(from)) fail("from must be a checksummed non-zero 0x address");
  if (!Number.isSafeInteger(nonce) || nonce < 0) fail("nonce must be a non-negative integer");
  if (!Number.isSafeInteger(chainId) || chainId <= 0) fail("chainId must be a positive integer");
  if (!Number.isSafeInteger(bumpBps) || bumpBps < 1_250 || bumpBps > 100_000) fail("bumpBps must be an integer in [1250, 100000]");
  const wei = (x, min, name) => ((typeof x === "bigint" || Number.isSafeInteger(x)) && BigInt(x) >= min ? BigInt(x) : fail(`${name} must be an integer >= ${min}`));
  const [base, stuckMax, stuckPrio, minPrio] = [wei(baseFeeWei, 0n, "baseFeeWei"), wei(stuckMaxFeeWei, 0n, "stuckMaxFeeWei"), wei(stuckPriorityWei, 0n, "stuckPriorityWei"), wei(minPriorityWei, 1n, "minPriorityWei")];
  const bump = (x) => (x * (10_000n + BigInt(bumpBps)) + 9_999n) / 10_000n;
  const max = (x, y) => (x > y ? x : y);
  const priority = max(bump(stuckPrio), minPrio);
  return {
    tx: { type: 2, chainId: BigInt(chainId), to: from, value: 0n, data: "0x", nonce, gasLimit: 21_000n, maxPriorityFeePerGas: priority, maxFeePerGas: max(base * 2n + priority, bump(stuckMax)) },
    sendAllowed: env.APEX_MEV_V3_LIVE_ARMED === "1" && env.APEX_MEV_LIVE_ARMED === "1",
  };
}

// ---------------------------------------------------------------------------------------------------------------
// Breaker mirror (HALT files + breaker_state.json in memory)
// ---------------------------------------------------------------------------------------------------------------
function diskErrorSync(file) {
  let raw;
  try {
    raw = fs.readFileSync(file, "utf-8");
  } catch (err) {
    return err?.code === "ENOENT" ? "ENOENT" : `is unreadable (${err?.code || "error"})`;
  }
  let parsed;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return "is not valid JSON";
  }
  return parseBreakerState(parsed).error || null;
}

async function diskErrorAsync(fsp, file) {
  let raw;
  try {
    raw = await fsp.readFile(file, "utf-8");
  } catch (err) {
    return err?.code === "ENOENT" ? "ENOENT" : `is unreadable (${err?.code || "error"})`;
  }
  let parsed;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return "is not valid JSON";
  }
  return parseBreakerState(parsed).error || null;
}

async function haltAsync(fsp, file) {
  try {
    await fsp.stat(file);
    return { present: true };
  } catch (err) {
    return { present: err?.code !== "ENOENT" };          // anything but "absent" counts as present (fail closed)
  }
}

/**
 * The breaker's files, mirrored in memory: diskError() is what Breaker._diskStateError() would read now (null, "ENOENT"
 * or the reason) and haltPresent(file) whether a HALT file exists. usable() is true only when the mirror was validated
 * within maxAgeMs AND no change event arrived since: an fs.watch event marks it dirty at once (the caller then uses the
 * sealed synchronous check) and a debounced async re-validation cleans it. A watcher error disables it for good.
 * Unknown means present / invalid (fail closed). The breaker's own HALT writes are noted synchronously.
 */
export class BreakerMirror {
  constructor({ stateFile, haltFiles = [], debounceMs = 10, maxAgeMs = 1_000, now = () => Date.now(), fsp = fs.promises, watchImpl = fs.watch, timers = { setTimeout, clearTimeout, setInterval, clearInterval } } = {}) {
    this.stateFile = stateFile;
    this.haltFiles = [...new Set((haltFiles || []).filter(Boolean))];
    this.debounceMs = debounceMs;
    this.maxAgeMs = maxAgeMs;
    this.now = now;
    this.fsp = fsp;
    this.watchImpl = watchImpl;
    this.timers = timers;
    this.disk = { error: "NOT_VALIDATED" };
    this.halts = new Map(this.haltFiles.map((f) => [f, { present: true }]));
    this.dirty = true;
    this.validatedAt = 0;
    this.generation = 0;
    this.broken = null;
    this.watchers = [];
    this.timer = null;
    this.debounce = null;
    this.revalidating = null;
    this.again = false;
    this.started = false;
    this.stats = { events: 0, revalidations: 0, syncValidations: 0 };
    const dirs = new Map();
    const add = (file, names) => {
      if (!file) return;
      const d = path.dirname(file);
      if (!dirs.has(d)) dirs.set(d, new Set());
      for (const n of names) dirs.get(d).add(n);
    };
    add(stateFile, stateFile ? [path.basename(stateFile), `${path.basename(stateFile)}.tmp`] : []);
    for (const f of this.haltFiles) add(f, [path.basename(f)]);
    this.dirs = dirs;
  }

  start() {
    if (this.started) return this;
    this.started = true;
    this.validateSync();
    for (const dir of this.dirs.keys()) {
      try {
        fs.mkdirSync(dir, { recursive: true });
        const w = this.watchImpl(dir, { persistent: false }, (_ev, name) => this.notify(dir, name));
        if (typeof w?.on === "function") w.on("error", () => this.breakMirror("WATCH_ERROR"));
        this.watchers.push(w);
      } catch {
        this.breakMirror("WATCH_UNAVAILABLE");
      }
    }
    this.timer = this.timers.setInterval(() => {
      this.revalidate();
    }, Math.max(50, Math.floor(this.maxAgeMs / 2)));
    this.timer?.unref?.();
    return this;
  }

  stop() {
    for (const w of this.watchers) {
      try {
        w.close();
      } catch {
        // closing anyway
      }
    }
    this.watchers = [];
    if (this.timer) this.timers.clearInterval(this.timer);
    if (this.debounce) this.timers.clearTimeout(this.debounce);
    this.timer = null;
    this.debounce = null;
    this.started = false;
  }

  breakMirror(reason) {
    this.broken = reason;
    this.dirty = true;
  }

  /** A change event for `name` in `dir` (null name: unknown, treated as relevant). */
  notify(dir, name) {
    if (name != null) {
      const names = this.dirs.get(dir);
      if (names && !names.has(String(name))) return;
    }
    this.generation += 1;
    this.dirty = true;
    this.stats.events += 1;
    if (this.debounce) return;
    this.debounce = this.timers.setTimeout(() => {
      this.debounce = null;
      this.revalidate();
    }, this.debounceMs);
    this.debounce?.unref?.();
  }

  validateSync() {
    this.disk = { error: this.stateFile ? diskErrorSync(this.stateFile) : null };
    for (const f of this.haltFiles) this.halts.set(f, { present: fs.existsSync(f) });
    this.dirty = false;
    this.validatedAt = this.now();
    this.stats.syncValidations += 1;
  }

  revalidate() {
    if (this.revalidating) {
      this.again = true;
      return this.revalidating;
    }
    this.revalidating = (async () => {
      try {
        for (let i = 0; i < 5; i++) {
          this.again = false;
          const gen = this.generation;
          let disk;
          let halts;
          try {
            disk = this.stateFile ? await diskErrorAsync(this.fsp, this.stateFile) : null;
            halts = await Promise.all(this.haltFiles.map((f) => haltAsync(this.fsp, f)));
          } catch {
            return false;
          }
          if (gen === this.generation && !this.again) {
            this.disk = { error: disk };
            this.haltFiles.forEach((f, j) => this.halts.set(f, halts[j]));
            this.dirty = false;
            this.validatedAt = this.now();
            this.stats.revalidations += 1;
            return true;
          }
        }
        return false;                                  // the files keep changing: stay dirty (the sealed path runs)
      } finally {
        this.revalidating = null;
      }
    })();
    return this.revalidating;
  }

  usable() {
    return !this.broken && !this.dirty && this.validatedAt > 0 && this.now() - this.validatedAt <= this.maxAgeMs;
  }

  diskError() {
    return this.disk.error;
  }

  haltPresent(file) {
    return this.halts.get(file)?.present !== false;
  }

  noteOwnHalt(file) {
    if (this.halts.has(file)) this.halts.set(file, { present: true });
  }

  snapshot() {
    return {
      usable: this.usable(), dirty: this.dirty, broken: this.broken, validatedAgoMs: this.validatedAt ? this.now() - this.validatedAt : null,
      watchers: this.watchers.length, ...this.stats,
    };
  }
}

/**
 * The sealed Breaker with a mirrored steady-state check. canBroadcast():
 *   - extra gates first (stricter only): any extra HALT file (the v2.5 kill switch) and the pending-tx journal
 *   - steady state (not tripped, not corrupt, no cooldown, no unwritable state) with a usable mirror that shows a valid
 *     breaker_state.json and no HALT: the sealed checks that remain (UTC rollover, rolling revert gas, daily budget)
 *     on memory only, no disk read
 *   - everything else: the sealed synchronous Breaker.canBroadcast(), unchanged
 * record() attaches the in-flight transaction's hash to a mined charge (idempotent with reconciliation) and clears the
 * journal record only once that charge is on disk; TX_TIMEOUT / AMBIGUOUS_SEND keep it for reconciliation.
 */
export class FastBreaker extends Breaker {
  constructor(opts) {
    super(opts);
    this.mirror = null;
    this.extraHaltFiles = [];
    this.journal = null;
    this.v25Conflict = null;                            // armed: re-checked before EVERY send (a restarted v2.5 never dual-signs)
    this.fastStats = { fast: 0, slow: 0, extraBlocked: 0 };
  }

  attachMirror(mirror) {
    this.mirror = mirror || null;
    return this;
  }

  _writeHalt(reason) {
    const ok = super._writeHalt(reason);
    if (ok && this.mirror) this.mirror.noteOwnHalt(this.haltFile);
    return ok;
  }

  _steady() {
    return !this.tripped && !this.corrupt && !this.persistError && !this.cooldownUntil;
  }

  _extraGate() {
    const m = this.mirror;
    const usable = Boolean(m && m.usable());
    for (const f of this.extraHaltFiles || []) {
      const present = usable && m.halts.has(f) ? m.haltPresent(f) : fs.existsSync(f);
      if (present) return { ok: false, reason: `GLOBAL_HALT_FILE_PRESENT: ${path.basename(path.dirname(f))}/${path.basename(f)} (delete it to resume)` };
    }
    const j = this.journal?.blockReason?.();
    if (j) return { ok: false, reason: j };
    const v25 = this.v25Conflict?.();
    if (v25) return { ok: false, reason: `V25_ARMED_CONFLICT: ${v25}` };
    return null;
  }

  canBroadcast() {
    const extra = this._extraGate();
    if (extra) {
      this.fastStats.extraBlocked += 1;
      return extra;
    }
    const m = this.mirror;
    if (!m || !m.usable() || !this._steady() || (this.stateFile && m.diskError() !== null) || (this.haltFile && m.haltPresent(this.haltFile))) {
      this.fastStats.slow += 1;
      return super.canBroadcast();
    }
    this._rollDay();
    if (!this._steady()) {
      this.fastStats.slow += 1;
      return super.canBroadcast();
    }
    this.fastStats.fast += 1;
    const rolling = this._rollingBreached();
    if (rolling != null) return { ok: false, reason: `ROLLING_REVERT_GAS_BUDGET: $${Number.isFinite(rolling) ? rolling.toFixed(4) : "unbounded"} of revert gas in the last ${this.revertWindowMs / 1000} s` };
    if (this.maxDailyGasWei <= 0n) return { ok: false, reason: "DAILY_GAS_BUDGET_ZERO (APEX_MAX_DAILY_GAS_HYPE=0)" };
    if (this.dailyGasWei >= this.maxDailyGasWei) return { ok: false, reason: "DAILY_GAS_BUDGET_SPENT" };
    return { ok: true };
  }

  record(args) {
    const j = this.journal;
    const cur = j?.inFlight?.() ?? null;
    const status = args?.status;
    const mined = status === "EXECUTED_PROFIT_CAPTURED" || status === "TX_REVERTED_ONCHAIN";
    // kit v2.6: the sealed send path charges its own transaction by hash (MEVBOT-1); that hash is still this flight
    const own = Boolean(cur) && (args?.txHash == null || lc(args.txHash) === lc(cur.hash));
    const r = super.record(own && mined ? { ...args, txHash: cur.hash } : args);
    if (own) {
      if (mined) {
        if (r.ok) j.settle(cur.hash);
        else {
          j.endFlight(cur.hash);
          this.trip(`BREAKER: the gas of ${cur.hash} could not be recorded durably (breaker_state.json); its pending record is kept`);
        }
      } else if (status === "BROADCAST_ERROR") {
        j.settle(cur.hash);                            // every endpoint answered "not known": a plain failed send
      } else {
        j.endFlight(cur.hash);                         // TX_TIMEOUT / AMBIGUOUS_SEND: kept until reconciled on chain
      }
    }
    return r;
  }

  snapshot() {
    return { ...super.snapshot(), mirror: this.mirror ? this.mirror.snapshot() : null, fastChecks: { ...this.fastStats } };
  }
}

/** The arbitrage keeper's breaker options, exactly as keeper_engine.createKeeper builds them. */
export function arbBreakerOptions(config, stateDir, now = () => Date.now()) {
  return {
    maxConsecutiveReverts: config.maxConsecutiveReverts,
    maxDailyGasWei: hypeToWei(config.maxDailyGasHype),
    haltFile: path.join(stateDir, "HALT"),
    stateFile: path.join(stateDir, "breaker_state.json"),
    now,
    maxRollingRevertGasUsd: config.maxRollingRevertGasUsd ?? 5,
    revertWindowS: config.revertWindowS ?? 3600,
    revertCooldownS: config.revertCooldownS ?? 60,
  };
}

/** Throws unless two breakers enforce the same policy on the same files (the swap must never loosen anything). */
export function assertSameBreakerPolicy(a, b) {
  const keys = ["max", "maxDailyGasWei", "haltFile", "stateFile", "maxRollingRevertGasUsd", "revertWindowMs", "cooldownMs"];
  for (const k of keys) {
    if (a[k] !== b[k]) throw new Error(`v3 breaker policy differs from the sealed one on ${k}: refusing to run`);
  }
  return true;
}

// ---------------------------------------------------------------------------------------------------------------
// Gas context and costing (the sealed formulas, fed by the newHeads header)
// ---------------------------------------------------------------------------------------------------------------
/** keeper_engine's gasContext, over any rpc (the header rpc serves the block from newHeads; 0 round trips). */
export async function gasContextV3(rpc, config, now = () => Date.now()) {
  const blk = await rpc.call("eth_getBlockByNumber", ["latest", false]);
  const baseFeeWei = blk?.baseFeePerGas ? BigInt(blk.baseFeePerGas) : BigInt(await rpc.call("eth_gasPrice", []));
  const blockGasLimit = smallBlockLimit(blk?.gasLimit ? BigInt(blk.gasLimit) : 0n);
  const headTimestamp = blk?.timestamp ? Number(BigInt(blk.timestamp)) : null;
  return {
    blockNumber: blk?.number ? Number(BigInt(blk.number)) : 0,
    timestamp: headTimestamp ?? Math.floor(now() / 1000),
    headTimestamp,
    baseFeeWei,
    blockGasLimit,
    fees: feePlan({ baseFeeWei, priorityWei: gweiToWei(config.priorityGwei), maxGasWei: gweiToWei(config.maxGasGwei) }),
    source: blk?.source === "newHeads" ? "newHeads" : "rpc",
  };
}

/** keeper_engine's withMinProfit (the minProfit field of a call's plan). */
export function withMinProfit(c, minProfit) {
  if (c.fn === "executeAaveLiquidation") return [{ ...c.args[0], minProfit }];
  const a = [...c.args];
  a[a.length - 1] = { ...a[a.length - 1], minProfit };
  return a;
}

function receiptGasPrice(rc, fallback) {
  for (const v of [rc?.effectiveGasPrice, rc?.gasPrice]) if (typeof v === "string" && HEX_QTY.test(v)) return BigInt(v);
  return BigInt(fallback ?? 0);
}

const jsonSafe = (v, space) => JSON.stringify(v, (k, x) => (typeof x === "bigint" ? x.toString() : x), space);

/** The config the sealed engine reads, with per-stage AsyncLocalStorage scopes (never leaking into a concurrent stage):
 * scan.floorUsd only RAISES minProfitUsd (a liquidation must beat the best verified arb net) at every GATE read, never at
 * the sealed planBid's read (it reads maxPrioritySpendUsd, then minProfitUsd, synchronously: that pair gets the base, so
 * the floor can never cut a bid); planOff stops the sealed HyperLend stage after its health read.
 * minProfitUsd (APEX_V3_MIN_PROFIT_USD) replaces the base floor.
 * W68: the scan has ONE send slot. A gate read is +Infinity (nothing passes it, no bid is touched) while another stage
 * holds the slot (scan.claimedBy) or has broadcast (scan.broadcastBy), and once the scan is past its small-block send
 * deadline (scan.pastDeadline()). A stage whose send is already in flight without an explicit claim (the sealed Morpho
 * stage) claims the slot at its first gate read (scan.implicitClaim). bypassFloor (the fast lane, the arb's own send)
 * ignores scan.floorUsd: the base floor gates it. */
export function scopedConfig(base, scope, minProfitUsd = null) {
  const barred = (s) => {
    const sc = s?.scan;
    if (!sc) return false;
    if (sc.claimedBy == null && !sc.broadcastBy && s.stage && typeof sc.implicitClaim === "function") sc.implicitClaim(s.stage);
    if (sc.broadcastBy && sc.broadcastBy !== s.stage) return true;
    if (sc.claimedBy != null && sc.claimedBy !== s.stage) return true;
    return typeof sc.pastDeadline === "function" && sc.pastDeadline() === true;
  };
  return new Proxy(base, {
    get(t, k, r) {
      const s = scope.getStore();
      const bidRead = s?.lastKey === "maxPrioritySpendUsd";
      if (s) s.lastKey = k;
      if (k === "minProfitUsd") {
        if (!bidRead && barred(s)) return Infinity;
        return Math.max(minProfitUsd ?? t.minProfitUsd, bidRead || s?.bypassFloor ? -Infinity : s?.scan?.floorUsd ?? -Infinity);
      }
      if (k === "liqMaxBorrowers" && s?.planOff) return 0;
      return Reflect.get(t, k, r);
    },
  });
}

/** Full-close variants of a sealed HyperLend plan for a target aaveFullCloseCover() accepts (debt bounded from above). */
export function fullCloseCalls(calls, target) {
  const out = [];
  const seen = new Set();
  for (const c of calls || []) {
    const m = /^(100|50)\.0%@(.+)$/.exec(String(c?.label || ""));
    const a = c?.args?.[0];
    if (!m || c.fn !== "executeAaveLiquidation" || !a) continue;
    const key = `${m[2]}|${lc(a.debtAsset)}|${lc(a.collateralAsset)}`;
    if (seen.has(key) || !seen.add(key)) continue;
    const debtRaw = debtUpperFromCover(a.debtToCover, m[1] === "100" ? 1_000_000n : 500_000n);
    const cover = aaveFullCloseCover({ debtRaw, hfWad: target?.healthFactor, debtUsd: Number(target?.debtBase ?? NaN) / 1e8 });
    if (cover != null) out.push({ ...c, label: `FULL@${m[2]}`, args: [{ ...a, debtToCover: cover }] });
  }
  return out;
}

// ---------------------------------------------------------------------------------------------------------------
// The keeper
// ---------------------------------------------------------------------------------------------------------------
/**
 * Wrap the sealed engine: createKeeper over the header rpc, its Breaker swapped for a FastBreaker on the same files
 * and policy, and a v3 scan (scanOnce) whose arbitrage stage sizes locally and verifies in one batch; the HyperLend
 * and Morpho stages are the sealed ones (with the header gas context). Every send is the sealed maybeExecute.
 */
/**
 * Opt-in PLANNING hooks for the oracle-push liquidator, the split-swap router and the cascade scheduler. Off unless
 * APEX_V3_OVERDRIVE_PLANNING=1; even then every hook only returns plans (no key, no signature, no broadcast), and
 * `armed` is false while any of the three modules has LIVE_ORDER_CAPABLE = false. The keeper's own send path is untouched.
 */
export const V3_OVERDRIVE_LIVE_ORDER_CAPABLE = ORACLE_PUSH_LIVE_ORDER_CAPABLE && SPLIT_LIVE_ORDER_CAPABLE && CASCADE_LIVE_ORDER_CAPABLE;
export function createOverdrivePlanning({ env = process.env, scheduler = null, schedulerOptions = {} } = {}) {
  const enabled = env.APEX_V3_OVERDRIVE_PLANNING === "1";
  const off = async () => null;
  if (!enabled) {
    return {
      enabled: false, armed: false, scheduler: null,
      planOraclePush: off, routeSplit: () => null, planOracleTick: () => null, precomputeCascade: () => [], packCascade: () => null,
    };
  }
  const queue = scheduler ?? createCascadeScheduler(schedulerOptions);
  return {
    enabled: true,
    armed: false,
    scheduler: queue,
    // the oracle-push plan's own `armed` stays false while LIVE_ORDER_CAPABLE is false; the env flag passed is neutral
    planOraclePush: (options) => buildOraclePushPlan({ ...options, env: { ...env, ...options?.env, APEX_V3_ORACLE_PUSH_ARMED: "0" } }),
    routeSplit: (request) => splitSwap(request),
    planOracleTick: (update, options) => planOracleTick(queue, update, options),
    precomputeCascade,
    packCascade,
  };
}

export function createFastKeeper({
  rpc, headTracker = createHeadTracker(), config: baseConfig, v3 = loadV3Config({}), artifact, signer = null, provider = null, mids = null,
  stateDir = V3_STATE_DIR, now = () => Date.now(), log = console.log, sizer = createLocalSizer(), extraHaltFiles = DEFAULT_EXTRA_HALT_FILES,
  journal = null, indexRpc = null, poolsList, extraOverrides = null, morphoMarkets, borrowerCachePath, morphoCachePath,
  watchImpl = fs.watch, timers = { setInterval, clearInterval, setTimeout, clearTimeout }, mirrorEnabled = true,
  v25StatusFile = V25_STATUS_FILE, signerLockDir = null, operatorAddress = null, tokenTable = TOKENS, overdriveEnv = {},
}) {
  const scope = new AsyncLocalStorage();
  const config = scopedConfig(baseConfig, scope, v3.minProfitUsd);
  const say = (m) => {
    try {
      log(sanitizeLogText(String(m), { hex64: false }));
    } catch {
      // logging only
    }
  };
  const counted = makeCountingRpc(rpc);                 // network requests only (a header-served block is not one)
  const scanRpc = makeHeaderRpc(counted, headTracker);
  const midsNow = () => {
    try {
      return (typeof mids?.value === "function" ? mids.value() : null) || {};
    } catch {
      return {};
    }
  };
  const keeper = createKeeper({
    rpc: scanRpc, indexRpc, config, artifact, signer, provider, mids: async () => midsNow(), stateDir, now, log: say,
    poolsList, extraOverrides, morphoMarkets,
    borrowerCachePath: borrowerCachePath ?? path.join(stateDir, "borrowers_cache.json"),
    morphoCachePath: morphoCachePath ?? path.join(stateDir, "morpho_positions_cache.json"),
  });
  const st = keeper.state;
  const sealedChooseBest = keeper.chooseBest;           // replaced (tests, tooling): the per-borrower sealed path is kept
  const prewarm = { cache: new Map(), busy: null, passes: 0, planned: 0, evicted: 0, hits: 0, misses: 0, lastError: null };
  const iface = new ethers.Interface(artifact.abi);
  const breaker = new FastBreaker(arbBreakerOptions(config, stateDir, now));
  assertSameBreakerPolicy(st.breaker, breaker);
  breaker.extraHaltFiles = [...extraHaltFiles];
  breaker.journal = journal;
  if (config.liveArmed && v25StatusFile) breaker.v25Conflict = () => v25ArmedConflict({ statusFile: v25StatusFile, armedMode: "LIVE_ARMED_ATOMIC", now });
  const gas = createGasTelemetry({ rpc, address: operatorAddress, floorWei: v3.gasFloorWei, maxAgeMs: v3.gasMaxAgeMs, now });
  const mirror = mirrorEnabled
    ? new BreakerMirror({ stateFile: breaker.stateFile, haltFiles: [breaker.haltFile, ...extraHaltFiles], debounceMs: v3.mirrorDebounceMs, maxAgeMs: v3.mirrorMaxAgeMs, now, watchImpl, timers })
    : null;
  breaker.attachMirror(mirror);
  st.breaker = breaker;
  const eventsLog = path.join(stateDir, "v3_events.jsonl");
  const statusPaths = [path.join(stateDir, "v3_keeper_status.json"), path.join(stateDir, "keeper_status.json")];   // the 2nd: fleet supervisor
  const v3state = { scans: 0, lastScan: null, pending: null, woofiBusy: false, reconcileBusy: false, bg: [], started: false, lock: null };

  // ---- costing: keeper_engine chooseBest's row, per verified size ----------------------------------------------
  /** keeper_engine's gasCapWithBase (not exported): the day's gas cap with the base fees spent so far plus this one. */
  function gasCapWithBase(hypeUsd, nextBaseWei = 0n) {
    st.breaker.left();                                   // roll the UTC day before reading the counters
    const spentBaseWei = st.breaker.dailyGasWei - st.breaker.dailyPriorityWei;
    return dailyGasCapWei(config, hypeUsd, (spentBaseWei > 0n ? spentBaseWei : 0n) + nextBaseWei);
  }

  /** keeper_engine's planBid, field for field: the liquidation bid share, the APEX_MAX_GAS_GWEI headroom, the base-aware cap. */
  function planBid(c, profitUsd, gasLimit, baseAllowanceWei, baseFeeWei, hype) {
    if (!hype) return { ok: false, reason: "NO_HYPE_PRICE" };
    const baseWei = gasLimit * baseAllowanceWei;
    const left = st.breaker.left(usdToRaw(config.maxDailyPrioritySpendUsd, 18, hype.usd), gasCapWithBase(hype.usd, baseWei));
    const gasLeftForBid = left.gasWei - baseWei;
    const capWei = gweiToWei(config.maxGasGwei) - baseFeeWei;
    const priorityCapWei = gweiToWei(config.maxPriorityGwei);
    return priorityBid({
      netProfitWei: usdToRaw(profitUsd, 18, hype.usd) - baseWei,
      gasLimit,
      bidShare: candidateBidShare(config, c.fn, profitUsd),
      floorWei: gweiToWei(config.priorityGwei),
      maxPerGasWei: capWei < priorityCapWei ? capWei : priorityCapWei,
      maxSpendWei: usdToRaw(config.maxPrioritySpendUsd, 18, hype.usd),
      budgetWei: left.priorityWei < gasLeftForBid ? left.priorityWei : gasLeftForBid,
      minProfitWei: usdToRawCeil(config.minProfitUsd, 18, hype.usd),
    });
  }

  /** One candidate's row exactly as keeper_engine chooseBest builds it (null: no profit or no price). */
  function costRow(c, sim, est, gctx, px) {
    if (!sim?.ok || !(sim.profit > 0n)) return null;
    const usd = px(c.profitToken);
    if (!usd) return null;
    const profitRaw = sim.profit;
    const profitUsd = rawToUsd(profitRaw, usd.decimals, usd.usd);
    const hype = px(TOKENS.WHYPE.address);
    const baseAllowanceWei = gctx.fees.ok ? gctx.fees.baseAllowanceWei : gctx.baseFeeWei;
    const floorWei = gweiToWei(config.priorityGwei);
    const cap = (smallBlockLimit(gctx.blockGasLimit) * 9n) / 10n;
    const gasUnits = est?.ok ? est.gas : 900_000n;
    const gasLimit = (gasUnits * 12n) / 10n;
    const bid = planBid(c, profitUsd, gasLimit, baseAllowanceWei, gctx.baseFeeWei, hype);
    const priorityWei = bid.ok ? bid.perGasWei : floorWei;
    const uncappedFee = baseAllowanceWei + priorityWei;
    const capFeeWei = gweiToWei(config.maxGasGwei);
    const gasCostWei = gasLimit * (uncappedFee < capFeeWei ? uncappedFee : capFeeWei);
    const gasCostUsd = hype ? (Number(gasCostWei) / 1e18) * hype.usd : null;
    const gasCostRaw = gasCostUsd != null ? usdToRawCeil(gasCostUsd, usd.decimals, usd.usd) : profitRaw;
    const minProfit = minProfitFloor({ simulatedProfitRaw: profitRaw, gasCostRaw, slack: config.profitSlack });
    const row = {
      ...c, sim, profitRaw, profitUsd, usd, gasUnits, gasLimit, gasEstimated: Boolean(est?.ok), gasCostWei, gasCostUsd, gasCostRaw, minProfit, bid, priorityWei,
      hypeUsd: hype?.usd ?? null,
      prioritySpendUsd: hype && bid.ok ? (Number(bid.spendWei) / 1e18) * hype.usd : null,
      netUsd: gasCostUsd != null ? profitUsd - gasCostUsd : null,
      fits: gasLimit <= BigInt(config.maxTxGas) && gasLimit <= cap,
      floorOk: minProfit <= profitRaw,
      pricedAtBlock: gctx.blockNumber > 0 ? gctx.blockNumber : null,
    };
    row.notExecutable = keeper.notExecutableReason(row);
    row.executable = row.notExecutable === null;
    return row;
  }

  function bidView(row) {
    const b = row?.bid;
    if (!b) return null;
    return {
      ok: b.ok, reason: b.ok ? null : b.reason, limitedBy: b.limitedBy ?? null,
      priorityGwei: b.perGasWei != null ? +(Number(b.perGasWei) / 1e9).toFixed(4) : null,
      spendUsd: row.prioritySpendUsd == null ? null : +row.prioritySpendUsd.toFixed(4), share: b.shareBp != null ? b.shareBp / 10_000 : candidateBidShare(config, row.fn, row.profitUsd),
    };
  }

  function countOpportunity(row) {
    st.totals.simulatedOpportunities += 1;
    if (row?.executable && row.netUsd > 0) st.totals.wouldCaptureUsd += row.netUsd;
  }

  const notExecutedView = (row) => (st.armed ? { status: "SKIP_NOT_EXECUTABLE", reason: row?.notExecutable || "NO_CANDIDATE" } : { status: "DRY_RUN_NOT_ARMED" });

  /** eth_estimateGas of a call as keeper_engine estimates it (minProfit 1: the gas of the path, not of the floor). */
  async function estimateVia(via, c) {
    const params = [{ from: st.exec.from, to: st.exec.address, data: iface.encodeFunctionData(c.fn, withMinProfit(c, 1n)) }];
    if (st.exec.overrides) params.push("latest", st.exec.overrides);
    try {
      return { ok: true, gas: BigInt(await via.call("eth_estimateGas", params)) };
    } catch (err) {
      return { ok: false, reason: errText(err?.message || err, 120) };
    }
  }

  // ---- the v3 arbitrage stage ----------------------------------------------------------------------------------
  /**
   * Round trip 1: the per-block Multicall3 read (prices, liquidity, WOOFi probes). Then, locally: the top 3 spreads,
   * the top 2 WOOFi round trips and the top 4 3-hop cycles (as v2.5 picks them), each sized by the local sizer.
   * Round trip 2: one batch with the executor simulation AND the gas estimate of every verification size of every
   * route. The best EXECUTABLE row across all routes is sent through the sealed maybeExecute.
   */
  async function scanArbV3(gctx, px, { defer = false } = {}) {
    const p0 = performance.now();
    const read = await keeper.readPoolPrices(px, gctx?.blockNumber ?? null);
    const p1 = performance.now();
    const { sqrtBy, liqBy } = read;
    const depthBy = new Map();
    for (const p of st.pools) {
      const a = lc(p.address);
      const d = poolDepthUsd(p, sqrtBy.get(a), liqBy.get(a), px);
      if (Number.isFinite(d) && d > 0) depthBy.set(a, d);
    }
    const sym = (a) => tokenMeta(a)?.sym || String(a).slice(0, 8);
    const { candidates, all } = findSpreads(st.pools, sqrtBy, config.minEdgeBp);
    st.algebraFeesView = algebraDecayView(st.algebraFees, all, config.minEdgeBp);
    const pairLabel = (r) => `${tokenMeta(r.lo.token0)?.sym || "?"}/${tokenMeta(r.lo.token1)?.sym || "?"}`;
    const pairSpreads = all.map((r) => ({ pair: pairLabel(r), buy: r.lo.label, sell: r.hi.label, spreadBp: r.spreadBp, feeBp: r.feeBp, executableNow: r.executableNow }));
    // fail closed: a WOOFi whose hourly re-verification is overdue is off, even if this block's probe answered
    const woofiFresh = Boolean(st.woofi?.ok) && now() - (st.woofi?.checkedAt || 0) < WOOFI_REVERIFY_MS;
    const woofi = {
      live: Boolean(read.woofi.live && woofiFresh),
      reason: read.woofi.live && !woofiFresh ? "WOOFI_REVERIFY_OVERDUE (off until the background re-check passes)" : read.woofi.reason ?? null,
      quotes: read.woofi.quotes.length, routes: 0,
    };
    const snap = (p) => {
      const a = lc(p.address);
      return { sqrtPriceX96: sqrtBy.get(a) ?? 0n, liquidity: liqBy.get(a) ?? 0n, feePpm: p.feePpm, token0: p.token0, token1: p.token1 };
    };
    const minUsd = config.arbMinUsd ?? 25;
    const maxUsdAll = config.arbMaxUsd ?? 250_000;
    const bounds = (u, capRaw = null) => {
      const lo = usdToRaw(minUsd, u.decimals, u.usd);
      let hi = usdToRaw(maxUsdAll, u.decimals, u.usd);
      if (capRaw != null && hi > capRaw) hi = capRaw;
      return lo > 0n && hi >= lo ? { lo, hi } : null;
    };
    const routes = [];
    for (const cand of candidates.slice(0, 3)) {
      const u = px(cand.lo.token0);
      const b = u ? bounds(u) : null;
      if (!b) continue;
      routes.push({
        kind: "V3_FLASH_ARB", what: pairLabel(cand), pair: pairLabel(cand), buy: cand.lo.label, sell: cand.hi.label, midEdgeBp: +(cand.spreadBp - cand.feeBp).toFixed(2),
        u, b, local: sizer.sizeTwoHop(snap(cand.lo), snap(cand.hi), b.lo, b.hi), build: (raw) => v3ArbCall(cand, raw, 1n),
      });
    }
    if (config.morpho && woofi.live) {
      const rows = findWoofiArbs(st.pools, sqrtBy, read.woofi.quotes, config.minEdgeBp).slice(0, 2);
      woofi.routes = rows.length;
      for (const row of rows) {
        const u = px(row.from);
        const q = read.woofi.quotes.find((x) => x.from === row.from && x.to === row.to);
        const b = u && q ? bounds(u, row.capInRaw) : null;
        if (!b) continue;
        routes.push({
          kind: "WOOFI_MORPHO_FLASH", what: `${sym(row.from)}>${sym(row.to)}`, pair: `${sym(row.from)}>${sym(row.to)}`, buy: "woofi", sell: row.exit.label, midEdgeBp: row.edgeBp,
          u, b, local: sizer.sizeWoofi({ ...q, capInRaw: row.capInRaw }, snap(row.exit), b.lo, b.hi),
          build: (raw) => woofiArbCall({ from: row.from, to: row.to, exitPool: row.exit, amountIn: raw > row.capInRaw ? row.capInRaw : raw, executor: st.exec.address, morpho: config.morpho }),
        });
      }
    }
    if (config.morpho) {
      for (const cyc of findCycles(st.pools, sqrtBy, CYCLE_HUBS, config.minEdgeBp, { depthByAddr: depthBy }).slice(0, 4)) {
        const u = px(cyc.root);
        const b = u ? bounds(u) : null;
        if (!b) continue;
        const steps = cyc.legs.map((l) => poolStep(l.pool, l.from, l.to));
        const route = cyc.legs.map((l) => l.pool.label).join(">");
        routes.push({
          kind: "TRIANGLE_MORPHO_FLASH", what: route, route, root: sym(cyc.root), midEdgeBp: cyc.edgeBp,
          u, b, local: sizer.sizeCycle(cyc.legs.map((l) => ({ pool: snap(l.pool), from: l.from })), b.lo, b.hi),
          build: (raw) => ({ fn: "executeMorphoFlashArb", args: [config.morpho, cyc.root, raw, { minProfit: 1n, steps }], profitToken: cyc.root }),
        });
      }
    }
    const usdLabel = (x) => `$${x >= 100 ? Math.round(x) : x.toFixed(2)}`;
    const calls = [];
    for (const r of routes) {
      if (!r.local.ok) continue;
      for (const raw of verificationSizes(r.local.x, r.b.lo, r.b.hi, v3.verifyPoints)) {
        const c = r.build(raw);
        if (!c) continue;
        const usd = rawToUsd(raw, r.u.decimals, r.u.usd);
        calls.push({ ...c, label: usdLabel(usd), sizeUsd: usd, route: r });
      }
    }
    let sims = [];
    let ests = [];
    if (calls.length) {
      const mb = makeMicroBatchRpc(scanRpc, { maxBatch: v3.verifyBatchMax });
      [sims, ests] = await Promise.all([
        Promise.all(calls.map((c) => keeper.simulate(c.fn, withMinProfit(c, MAX), mb))),
        Promise.all(calls.map((c) => estimateVia(mb, c))),
      ]);
    }
    const p2 = performance.now();
    const rows = [];
    const tried = [];
    calls.forEach((c, i) => {
      const s = sims[i];
      tried.push({ what: c.route.what, size: c.label, ok: Boolean(s?.ok), profit: s?.ok ? s.profit.toString() : null, reason: s?.ok ? null : s?.reason ?? null, gas: ests[i]?.ok ? ests[i].gas.toString() : null });
      const row = costRow(c, s, ests[i], gctx, px);
      if (row) rows.push(row);
    });
    const sizing = {
      sizer: sizer.source, routes: routes.length, simulated: calls.length, roundTrips: calls.length ? 2 : 1,
      readMs: +(p1 - p0).toFixed(3), verifyMs: +(p2 - p1).toFixed(3),
      local: routes.map((r) => ({ kind: r.kind, what: r.what, ok: r.local.ok, evals: r.local.evals, x: r.local.x == null ? null : r.local.x.toString(), profit: r.local.profit == null ? null : r.local.profit.toString() })),
    };
    const view = (row) => {
      const r = row.route;
      const base = r.kind === "TRIANGLE_MORPHO_FLASH"
        ? { kind: r.kind, route: r.route, root: r.root, midEdgeBp: r.midEdgeBp }
        : { kind: r.kind, pair: r.pair, buy: r.buy, sell: r.sell, midEdgeBp: r.midEdgeBp };
      return {
        ...base, size: row.label, profitUsd: +row.profitUsd.toFixed(4), gasCostUsd: row.gasCostUsd == null ? null : +row.gasCostUsd.toFixed(5),
        netUsd: row.netUsd == null ? null : +row.netUsd.toFixed(4), gas: row.gasUnits.toString(), gasEstimated: row.gasEstimated, fits: row.fits,
        floorOk: row.floorOk, bid: bidView(row), executable: row.executable, notExecutable: row.notExecutable, tried: tried.slice(0, 12),
        localProfitRaw: r.local.profit == null ? null : r.local.profit.toString(),
      };
    };
    const byNet = (a, b) => (b.netUsd ?? -Infinity) - (a.netUsd ?? -Infinity) || b.profitUsd - a.profitUsd;
    const best = rows.filter((r) => r.executable).sort(byNet)[0] || null;
    if (best) {
      countOpportunity(best);
      if (defer) return { pairSpreads, woofi, sizing, opportunity: view(best), execution: null, deferredRow: best };   // scanOnce ranks, then sends
      return { pairSpreads, woofi, sizing, opportunity: view(best), execution: await keeper.maybeExecute(best, gctx) };
    }
    const priced = [...rows].sort(byNet)[0] || null;
    if (!priced) return { pairSpreads, woofi, sizing, opportunity: null, execution: null, tried: tried.slice(0, 12) };
    countOpportunity(priced);
    return { pairSpreads, woofi, sizing, opportunity: view(priced), execution: notExecutedView(priced) };
  }

  // ---- W68: the pre-warmed liquidation templates and the small-block send deadline ------------------------------
  /** The pool-set / reserve-set / flash-lender epoch a template was planned under (any change: every template misses). */
  const poolEpoch = () => `${(st.pools || []).map((p) => lc(p.address)).join(",")}|${(st.reserves || []).map(lc).join(",")}|${lc(config.morpho)}|${lc(st.exec?.address)}`;

  /** True when the pricer would value this token from state.oraclePx (refreshed only by planLiquidation): such a token
   * needs a fresh HyperLend oracle read before a pre-warmed template is costed. */
  const needsOraclePrice = (asset, m) => !tokenUsd(lc(asset), m, null, config.tokens) && !tokenMeta(lc(asset), config.tokens)?.oracle;

  /**
   * A pre-warmed template for this target, or null (no entry, stale, position / epoch / close tier changed, or an
   * oraclePx-priced debt token with no HyperLend oracle known: fail closed, the sealed planner runs). The calls' cover is
   * scaled to the debt accrued since the template (x current/cached debt, +0.2%; Aave caps it at the debt owed), so a
   * full close built from it never leaves Aave v3.3 dust. oracleAssets: the tokens to re-price in the verify batch.
   */
  function prewarmLookup(t, epoch, m) {
    if (!(v3.prewarmHf > 0)) return null;
    const key = lc(t?.user);
    const e = prewarm.cache.get(key);
    if (!e) return null;
    const cur = positionFingerprint(t);
    const fresh = now() - e.at <= PREWARM_MAX_AGE_MS;
    const oracleAssets = [...new Set(e.calls.map((c) => lc(c.profitToken)).filter((a) => needsOraclePrice(a, m)))];
    if (!fresh || e.epoch !== epoch || !fingerprintMatches(e.fp, cur) || (oracleAssets.length && !st.oracle)) {
      prewarm.cache.delete(key);                         // fail closed: the template is gone, the sealed planner runs
      return null;
    }
    const grown = cur.debt > e.fp.debt ? cur.debt : e.fp.debt;
    const scale = (x) => (BigInt(x) * grown * 1_002n + e.fp.debt * 1_000n - 1n) / (e.fp.debt * 1_000n);   // ceil
    const calls = e.calls.map((c) => (c.fn === "executeAaveLiquidation" && c.args?.[0]?.debtToCover != null
      ? { ...c, args: [{ ...c.args[0], debtToCover: scale(c.args[0].debtToCover) }] }
      : c));
    return { calls, oracleAssets };
  }

  /** keeper_engine's ensureAaveMeta (not exported), read through the scan rpc: data provider, oracle, reserves, decimals. */
  async function ensureAaveMetaV3() {
    if (st.reserves?.length && st.dataProvider && st.oracle) return true;
    const [dp, or, rl] = await scanRpc.batch([
      ethCall(HYPERLEND.addressesProvider, AAVE_V3.provider, "getPoolDataProvider"),
      ethCall(HYPERLEND.addressesProvider, AAVE_V3.provider, "getPriceOracle"),
      ethCall(HYPERLEND.pool, AAVE_V3.pool, "getReservesList"),
    ]);
    const dataProvider = decodeResult(AAVE_V3.provider, "getPoolDataProvider", dp)?.[0] || null;
    const oracle = decodeResult(AAVE_V3.provider, "getPriceOracle", or)?.[0] || null;
    const reserves = [...(decodeResult(AAVE_V3.pool, "getReservesList", rl)?.[0] || [])];
    if (!dataProvider || !oracle || reserves.length === 0) return false;
    const decs = await scanRpc.batch(reserves.map((r) => ethCall(r, AAVE_V3.erc20, "decimals")));
    reserves.forEach((r, i) => {
      const d = decodeResult(AAVE_V3.erc20, "decimals", decs[i])?.[0];
      if (d != null) st.decimals.set(lc(r), Number(d));
    });
    st.dataProvider = dataProvider;
    st.oracle = oracle;
    st.reserves = reserves;
    return true;
  }

  /**
   * Off the critical path (after a scan that broadcast no liquidation; single flight): plan the sealed HyperLend calls of
   * every borrower with 1.0 <= HF <= APEX_V3_PREWARM_HF (lowest HF first, at most APEX_V3_PREWARM_MAX) so the block it
   * crosses HF < 1 skips planLiquidation and goes straight to the one verification batch. Nothing here signs or sends.
   * On a cold start (HyperLend verified, Aave metadata not read yet) it reads the metadata first.
   */
  function prewarmLiquidations() {
    if (!(v3.prewarmHf > 0) || prewarm.busy) return prewarm.busy || Promise.resolve(null);
    prewarm.busy = (async () => {
      const hiWad = BigInt(Math.round(v3.prewarmHf * 1e6)) * 10n ** 12n;
      const rows = [...st.borrowerHealth.values()].filter((r) => r && typeof r.healthFactor === "bigint");
      const near = rows.filter((r) => r.healthFactor >= WAD && r.healthFactor <= hiWad).sort((a, b) => (a.healthFactor < b.healthFactor ? -1 : 1)).slice(0, v3.prewarmMax);
      const keep = new Map(rows.filter((r) => r.healthFactor <= hiWad).map((r) => [lc(r.user), r]));
      for (const [k, e] of prewarm.cache) {                // evict: healthy again, unknown, stale or a changed position
        const r = keep.get(k);
        if (!r || now() - e.at > PREWARM_MAX_AGE_MS || !fingerprintMatches(e.fp, positionFingerprint(r))) {
          prewarm.cache.delete(k);
          prewarm.evicted += 1;
        }
      }
      const todo = near.filter((r) => !prewarm.cache.has(lc(r.user)) && positionFingerprint(r));
      if (todo.length && st.hyperlend?.ok === true && !(st.reserves?.length && st.dataProvider && st.oracle)) {
        const ok = await ensureAaveMetaV3().catch((err) => {
          prewarm.lastError = `AAVE_METADATA: ${errText(err, 100)}`;
          return false;
        });
        if (!ok) prewarm.lastError ??= "AAVE_METADATA_UNAVAILABLE";
      }
      const epoch = poolEpoch();                          // after the metadata read: templates carry the reserve set they used
      await mapBounded(todo, v3.planConcurrency, async (r) => {
        try {
          const plan = await keeper.planLiquidation(r);
          const fp = positionFingerprint(r);
          if (!plan?.calls?.length || !fp) {
            if (plan?.reason) prewarm.lastError = String(plan.reason).slice(0, 120);
            return;
          }
          prewarm.cache.set(lc(r.user), { calls: plan.calls, fp, epoch, at: now(), hf: r.healthFactor,
            assets: [...new Set(plan.calls.flatMap((c) => [lc(c.args?.[0]?.debtAsset), lc(c.args?.[0]?.collateralAsset)]))] });
          prewarm.planned += 1;
        } catch (err) {
          prewarm.lastError = errText(err, 120);
        }
      });
      if (prewarm.cache.size > v3.prewarmMax) {           // bounded: the highest HF (furthest from liquidation) goes first
        const order = [...prewarm.cache.entries()].sort((a, b) => (a[1].hf < b[1].hf ? -1 : a[1].hf > b[1].hf ? 1 : a[1].at - b[1].at));
        for (const [k] of order.slice(v3.prewarmMax)) {
          prewarm.cache.delete(k);
          prewarm.evicted += 1;
        }
      }
      prewarm.passes += 1;
      return { size: prewarm.cache.size, planned: todo.length };
    })().finally(() => {
      prewarm.busy = null;
    });
    return prewarm.busy;
  }

  // ---- W68: the scan's ONE send slot and the small-block send deadline ----------------------------------------------
  /**
   * The per-scan send slot. Every stage that sends claims it first (liq / arb explicitly through sendExclusive, the sealed
   * Morpho stage implicitly at its first gate read while its send is in flight); a stage that does not broadcast releases
   * it (claimedBy back to null) and a waiting stage may then send; a broadcast is sticky (broadcastBy): every later stage
   * is SKIP_OUTRANKED. pastDeadline() fails CLOSED on a header age that is negative (a clock stepped back) or not finite.
   */
  function newScanSlot({ headServed, headAgeAtGctx, pHead }) {
    const ageOk = Number.isFinite(headAgeAtGctx) && headAgeAtGctx >= 0;
    const scan = {
      floorUsd: null, claimedBy: null, broadcastBy: null, headServed, headAgeAtGctxMs: ageOk ? headAgeAtGctx : null, headAgeInvalid: Boolean(headServed && !ageOk),
      sendHeadElapsedMs: null, deadlineSkipped: 0, headReceivedAtMs: ageOk ? now() - headAgeAtGctx : null, held: null, releaseHeld: null,
    };
    scan.headElapsed = () => (headAgeAtGctx == null ? null : Number(headAgeAtGctx) + (performance.now() - pHead));
    scan.pastDeadline = () => {
      if (!(v3.maxSendElapsedMs > 0) || !scan.headServed) return false;
      const e = scan.headElapsed();
      return scan.headAgeInvalid || !(Number.isFinite(e) && e >= 0) || e > v3.maxSendElapsedMs;
    };
    scan.implicitClaim = (stage) => {
      if (st.txInFlight && scan.claimedBy == null && !scan.broadcastBy) claimSlot(scan, stage);
    };
    return scan;
  }

  function claimSlot(scan, stage) {
    scan.claimedBy = stage;
    scan.held = new Promise((resolve) => {
      scan.releaseHeld = resolve;
    });
  }

  function releaseSlot(scan, stage, execution) {
    if (!scan || scan.claimedBy !== stage) return;
    if (execution?.txHash) scan.broadcastBy = stage;    // sticky: nobody else sends in this scan
    else scan.claimedBy = null;
    const done = scan.releaseHeld;
    scan.held = null;
    scan.releaseHeld = null;
    done?.();
  }

  /** Wait for the slot (another stage's claim, or a sealed send in flight before it claimed); false once anyone broadcast. */
  async function acquireSlot(scan, stage) {
    const t0 = performance.now();
    for (;;) {
      if (scan.broadcastBy) return false;
      if (scan.claimedBy == null && !st.txInFlight) {
        claimSlot(scan, stage);                          // synchronous with the check: no other stage can interleave
        return true;
      }
      if (scan.held) await scan.held;
      else {
        if (performance.now() - t0 > SLOT_WAIT_MAX_MS) return false;
        await sleep(1);
      }
    }
  }

  /** The small-block deadline refusal for a send now (null: allowed). Nothing is signed, sent or charged when it refuses. */
  function deadlineRefusal(scan) {
    if (!scan || typeof scan.headElapsed !== "function") return null;
    const e = scan.headElapsed();
    scan.sendHeadElapsedMs = Number.isFinite(e) ? +e.toFixed(3) : null;
    if (!scan.pastDeadline()) return null;
    scan.deadlineSkipped = (scan.deadlineSkipped || 0) + 1;
    return { status: "SKIP_BLOCK_DEADLINE_EXCEEDED", elapsedMs: Number.isFinite(e) ? Math.round(e) : null, maxSendElapsedMs: v3.maxSendElapsedMs, ...(scan.headAgeInvalid || !(e >= 0) ? { reason: "HEAD_AGE_INVALID" } : {}) };
  }

  /** A refusal the barred gates produced because the deadline passed mid-send is reported as the deadline refusal it is. */
  function normalizeExecution(scan, ex) {
    if (!scan || !ex || ex.txHash || !DEADLINE_MASKED.has(ex.status) || !scan.pastDeadline()) return ex;
    const e = scan.headElapsed();
    scan.deadlineSkipped = (scan.deadlineSkipped || 0) + 1;
    return { status: "SKIP_BLOCK_DEADLINE_EXCEEDED", elapsedMs: Number.isFinite(e) ? Math.round(e) : null, maxSendElapsedMs: v3.maxSendElapsedMs, sealedStatus: ex.status };
  }

  /** The Morpho stage's end: its implicit claim released (sticky if it broadcast), its execution normalized. */
  function normalizeDeadline(scan, r, stage) {
    const out = r?.execution ? { ...r, execution: normalizeExecution(scan, r.execution) } : r;
    releaseSlot(scan, stage, out?.execution);
    return out;
  }

  /** The one send path of every v3 stage: slot, deadline, the sealed maybeExecute in the stage's scope, release. */
  async function sendExclusive(scan, stage, row, gctxArg, { bypassFloor = false } = {}) {
    if (!scan) return keeper.maybeExecute(row, gctxArg);
    if (!(await acquireSlot(scan, stage))) return scan.broadcastBy ? { status: "SKIP_OUTRANKED", by: scan.broadcastBy } : { status: "SKIP_TX_IN_FLIGHT" };
    let execution = null;
    try {
      execution = deadlineRefusal(scan) ?? normalizeExecution(scan, await scope.run({ scan, stage, bypassFloor }, () => keeper.maybeExecute(row, gctxArg)));
      return execution;
    } finally {
      releaseSlot(scan, stage, execution);
    }
  }

  /** Plan (or take pre-warmed) every target's calls, then verify ALL of them (simulation + gas estimate, plus a fresh
   * HyperLend oracle price of every oraclePx-priced debt token a pre-warmed template uses) in ONE micro-batch. */
  async function planLiqBatched(targets, gctx, px, lat, m) {
    const epoch = poolEpoch();
    const plans = await mapBounded(targets, v3.planConcurrency, async (t) => {
      try {
        const warm = prewarmLookup(t, epoch, m);
        if (warm) {
          lat.prewarmHits += 1;
          return { t, calls: [...warm.calls, ...fullCloseCalls(warm.calls, t)], prewarmed: true, oracleAssets: warm.oracleAssets };
        }
        if (v3.prewarmHf > 0) lat.prewarmMisses += 1;
        const plan = await keeper.planLiquidation(t);
        const calls = [...plan.calls, ...fullCloseCalls(plan.calls, t)];
        return calls.length ? { t, calls } : { t, status: plan.reason };
      } catch (err) {
        return { t, status: errText(err, 120) };
      }
    });
    const flat = [];
    plans.forEach((p, pi) => (p.calls || []).forEach((c) => flat.push({ c, pi })));
    const oracleAssets = [...new Set(plans.flatMap((p) => p.oracleAssets || []))];
    let sims = [];
    let ests = [];
    const unpriced = new Set();
    if (flat.length) {
      const mb = makeMicroBatchRpc(scanRpc, { maxBatch: v3.verifyBatchMax });
      const oracle = st.oracle;
      // every request below is queued in this same tick: one flush, the same POST(s)
      const reads = oracleAssets.map((a) => mb.call("eth_call", [{ to: oracle, data: AAVE_V3.oracle.encodeFunctionData("getAssetPrice", [a]) }, "latest"])
        .then((hexv) => ({ a, p: AAVE_V3.oracle.decodeFunctionResult("getAssetPrice", hexv)[0] }), () => ({ a, p: null }))
        .catch(() => ({ a, p: null })));
      let prices;
      [sims, ests, prices] = await Promise.all([
        Promise.all(flat.map(({ c }) => keeper.simulate(c.fn, withMinProfit(c, MAX), mb))),
        Promise.all(flat.map(({ c }) => estimateVia(mb, c))),
        Promise.all(reads),
      ]);
      for (const { a, p } of prices) {
        const dec = st.decimals.get(a);
        if (p != null && BigInt(p) > 0n && dec != null) st.oraclePx.set(a, { usd: Number(p) / 1e8, decimals: dec, sym: "oracle" });
        else unpriced.add(a);                            // never costed at a stale price: that template prices nothing
      }
      const s = mb.stats();
      lat.liqBatchCalls = s.requests;
      lat.liqBatchPosts = s.posts;
      lat.liqOracleReads = oracleAssets.length;
    }
    const byNet = (a, b) => (b.netUsd ?? -Infinity) - (a.netUsd ?? -Infinity) || b.profitUsd - a.profitUsd;
    const per = plans.map(() => ({ rows: [], tried: [] }));
    flat.forEach(({ c, pi }, i) => {
      const s = sims[i];
      per[pi].tried.push({ label: c.label, ok: Boolean(s?.ok), profit: s?.ok ? s.profit.toString() : null, reason: s?.ok ? null : s?.reason ?? null });
      if (plans[pi].prewarmed && unpriced.has(lc(c.profitToken))) return;
      const row = costRow(c, s, ests[i], gctx, px);
      if (row) per[pi].rows.push(row);
    });
    return plans.map((p, pi) => {
      if (!p.calls) return p;
      const rows = per[pi].rows;
      const bestExecutable = rows.filter((r) => r.executable).sort(byNet)[0] || null;
      const bestPriced = [...rows].sort(byNet)[0] || null;
      return { t: p.t, prewarmed: Boolean(p.prewarmed), best: bestExecutable || bestPriced, bestExecutable, bestPriced, tried: per[pi].tried };
    });
  }

  /** The v3 HyperLend stage: sealed health read (planOff), then every liquidatable borrower planned in parallel (bounded) with its full-close
   * variants (pre-warmed templates skip planning) and verified in ONE micro-batched round trip; the best NET executable row of all of them
   * is sent once this scan's arbitrage floor is known, or AT ONCE on the fast lane (APEX_V3_LIQ_FAST_LANE=1, net >= the bypass floor and
   * not below an arb net already known). Every send goes through the scan's one slot. */
  async function scanLiqV3(gctx, px, scan) {
    const l0 = performance.now();
    const m = scan?.mids ?? midsNow();
    const out = await scope.run({ planOff: true }, () => keeper.scanLiquidations(gctx, px));   // planning runs at the base floor
    const lat = { liqReadMs: +(performance.now() - l0).toFixed(3), liqPlanMs: null, liqBatched: false, liqBatchCalls: 0, liqBatchPosts: 0, liqOracleReads: 0, liqFastLaneFired: false, prewarmHits: 0, prewarmMisses: 0 };
    const targets = (out.liquidatable || []).slice(0, config.liqMaxBorrowers).map((l) => st.borrowerHealth.get(l.borrower)).filter(Boolean);
    if (!targets.length) return { ...out, latency: lat };
    const l1 = performance.now();
    let plans;
    if (keeper.chooseBest === sealedChooseBest) {
      lat.liqBatched = true;
      plans = await planLiqBatched(targets, gctx, px, lat, m);
    } else {
      const epoch = poolEpoch();
      plans = await mapBounded(targets, v3.planConcurrency, (t) => Promise.resolve().then(() => {
        // an injected chooseBest prices with whatever oraclePx holds: a template that needs a fresh oracle price is not used
        const found = prewarmLookup(t, epoch, m);
        const warm = found && !found.oracleAssets.length ? found : null;
        if (warm) lat.prewarmHits += 1;
        else if (v3.prewarmHf > 0) lat.prewarmMisses += 1;
        return warm ? { calls: warm.calls, reason: null } : keeper.planLiquidation(t);
      }).then(async (plan) => {
        const calls = [...plan.calls, ...fullCloseCalls(plan.calls, t)];
        return calls.length ? { t, ...(await keeper.chooseBest(calls, gctx, px)) } : { t, status: plan.reason };
      }).catch((err) => ({ t, status: errText(err, 120) })));
    }
    lat.liqPlanMs = +(performance.now() - l1).toFixed(3);
    prewarm.hits += lat.prewarmHits;
    prewarm.misses += lat.prewarmMisses;
    const considered = plans.slice(0, 8).map((p) => ({ borrower: p.t.user, status: p.status ?? (p.bestExecutable ? "EXECUTABLE" : p.bestPriced ? "NOT_EXECUTABLE" : "UNPROFITABLE"), ...(p.prewarmed ? { prewarmed: true } : {}) }));
    const view = (p, row) => ({ kind: "AAVE_LIQUIDATION", borrower: p.t.user, choice: row.label, fullClose: String(row.label).startsWith("FULL@"), profitUsd: +row.profitUsd.toFixed(4),
      netUsd: row.netUsd == null ? null : +row.netUsd.toFixed(4), gas: row.gasUnits.toString(), fits: row.fits, bid: bidView(row), executable: row.executable, notExecutable: row.notExecutable, considered });
    const top = (k) => plans.filter((p) => p[k]).sort((a, b) => (b[k].netUsd ?? -Infinity) - (a[k].netUsd ?? -Infinity))[0] || null;
    const win = top("bestExecutable");
    if (win) {
      const row = win.bestExecutable;
      countOpportunity(row);
      // the fast lane: at or above the bypass floor and not below an arb net that is already known (then the arb wins)
      const fast = Boolean(v3.liqFastLane && scan && row.netUsd != null && row.netUsd >= v3.liqBypassFloorUsd && !(scan.floorUsd != null && row.netUsd < scan.floorUsd));
      if (fast) lat.liqFastLaneFired = true;
      else await scan?.arbSettled;                       // the cross-stage floor is set before the slot is claimed
      // the fast lane sends at the base floor (an arb net arriving mid-send never kills it); otherwise the arb floor gates it
      const execution = await sendExclusive(scan, "liq", row, null, { bypassFloor: fast });
      return { ...out, latency: lat, opportunity: view(win, row), execution };
    }
    const priced = top("bestPriced");
    if (!priced) return { ...out, latency: lat, opportunity: { kind: "AAVE_LIQUIDATION", status: "NONE_PROFITABLE", considered } };
    countOpportunity(priced.bestPriced);
    return { ...out, latency: lat, opportunity: { ...view(priced, priced.bestPriced), status: "NONE_EXECUTABLE" }, execution: notExecutedView(priced.bestPriced) };
  }

  // ---- one scan ------------------------------------------------------------------------------------------------
  async function scanOnce() {
    const t0 = now();
    const p0 = performance.now();
    st.scans += 1;
    v3state.scans += 1;
    const before = counted.count();
    const servedBefore = headTracker.stats().served;
    const m = midsNow();
    const gctx = await gasContextV3(scanRpc, config, now);
    const headServed = headTracker.stats().served > servedBefore;
    // the age of the newHeads header this scan prices on, and the perf clock at that instant: elapsed = age + perf delta
    const headAgeAtGctx = headServed ? headTracker.ageMs() : null;
    const pHead = performance.now();
    const px = keeper.pricer(m);
    keeper.kickBorrowerIndex(gctx.blockNumber);          // background: never delays a scan
    const emptyLiq = { activeBorrowers: 0, liquidatable: [], closest: null, opportunity: null, execution: null };
    const stage = async (name, fn, fallback) => {
      try {
        return await fn();
      } catch (err) {
        return { ...fallback, error: errText(err, 160), stageError: name };
      }
    };
    // Cross-stage priority: the arb stage only PRICES; its best verified net is the floor the HyperLend / Morpho stages
    // must beat to send, and the arb is sent only if neither did (the slot is never first-come-first-served).
    // W68: ONE send slot per scan (claimed by liq / morpho / arb, released unless that stage broadcast); the fast lane
    // claims it without waiting on the arb; past the send deadline every stage refuses.
    const scan = newScanSlot({ headServed, headAgeAtGctx, pHead });
    scan.mids = m;
    const emptyArb = { pairSpreads: [], opportunity: null, execution: null };
    scan.arbSettled = v3.liqOnly
      ? Promise.resolve({ ...emptyArb, skipped: "LIQ_ONLY" })
      : stage("arb", () => scanArbV3(gctx, px, { defer: true }), emptyArb).then((a) => {
        if (a.deferredRow?.netUsd != null) scan.floorUsd = a.deferredRow.netUsd;
        return a;
      });
    const scoped = (fn) => scope.run({ scan, stage: "morpho" }, fn);
    const liqDue = v3.liqOnly || st.scans % config.liqEveryN === 0;
    const morphoOn = Boolean(keeper.morpho) && (!v3.liqOnly || v3.liqOnlyMorpho);
    const [arb, liq, mo] = await Promise.all([
      scan.arbSettled,
      liqDue ? stage("liq", () => scanLiqV3(gctx, px, scan), emptyLiq) : emptyLiq,
      morphoOn && st.scans % config.morphoEveryN === 0
        // the sealed Morpho stage sends through its own maybeExecute: it claims the slot at its first gate read (implicitClaim)
        ? scoped(() => stage("morpho", () => keeper.scanMorpho(gctx, px), { enabled: true, opportunity: null, execution: null }))
          .then((r) => normalizeDeadline(scan, r, "morpho"), (err) => normalizeDeadline(scan, { enabled: true, opportunity: null, execution: null, error: errText(err, 160), stageError: "morpho" }, "morpho"))
        : { enabled: false, opportunity: null, execution: null },
    ]);
    if (arb.deferredRow) {
      // the arb's own send runs at the base floor (bypassFloor), after every other stage settled; a broadcast outranks it
      arb.execution = await sendExclusive(scan, "arb", arb.deferredRow, gctx, { bypassFloor: true });
      delete arb.deferredRow;
    }
    const execution = [arb.execution, liq.execution, mo.execution].find((x) => x?.txHash) || arb.execution || liq.execution || mo.execution;
    const scanMs = +(performance.now() - p0).toFixed(3);
    const endElapsed = scan.headElapsed();                // refreshed at the end: a slow pre-send never reads as in-block
    const headElapsedMs = endElapsed == null ? null : Number.isFinite(endElapsed) ? +endElapsed.toFixed(3) : null;
    const gate = st.breaker.canBroadcast();
    const event = {
      asOfUtc: new Date(now()).toISOString(),
      mode: st.armed ? V3_MODE_ARMED : st.exec?.virtual ? V3_MODE_DRY_VIRTUAL : V3_MODE_DRY,
      kitVersion: V3_KIT_VERSION,
      liveBroadcast: Boolean(execution?.txHash),
      broadcastAttempted: Boolean(execution?.txHash),
      executionResult: execution || null,
      breaker: gate.ok ? "OK" : gate.reason,
      chainId: CHAIN_ID,
      blockNumber: gctx.blockNumber,
      gasGwei: +(Number(gctx.baseFeeWei) / 1e9).toFixed(6),
      latencyMs: now() - t0,
      latency: {
        scanMs, headSource: gctx.source, headServed, headAgeMs: headTracker.ageMs(),
        rpcRequests: counted.count() - before, midsAgeMs: typeof mids?.get === "function" ? mids.get().ageMs : null, sizing: arb.sizing ?? null,
        liqOnly: v3.liqOnly, liqReadMs: liq.latency?.liqReadMs ?? null, liqPlanMs: liq.latency?.liqPlanMs ?? null, liqBatched: liq.latency?.liqBatched ?? false,
        liqBatchCalls: liq.latency?.liqBatchCalls ?? 0, liqBatchPosts: liq.latency?.liqBatchPosts ?? 0, liqOracleReads: liq.latency?.liqOracleReads ?? 0, liqFastLaneFired: liq.latency?.liqFastLaneFired ?? false,
        headReceivedAtMs: scan.headReceivedAtMs, headElapsedMs, sendHeadElapsedMs: scan.sendHeadElapsedMs, maxSendElapsedMs: v3.maxSendElapsedMs,
        withinSubSecondBlock: scanMs < 1_000 && !scan.headAgeInvalid && (headElapsedMs == null || headElapsedMs < 1_000), deadlineSkipped: scan.deadlineSkipped > 0,
        prewarmHits: liq.latency?.prewarmHits ?? 0, prewarmMisses: liq.latency?.prewarmMisses ?? 0, prewarmCacheSize: prewarm.cache.size,
      },
      liquidationPrewarm: v3.prewarmHf > 0 ? {
        hf: v3.prewarmHf, max: v3.prewarmMax, cacheSize: prewarm.cache.size, passes: prewarm.passes, planned: prewarm.planned, evicted: prewarm.evicted,
        hits: prewarm.hits, misses: prewarm.misses, lastError: prewarm.lastError,
      } : null,
      pairSpreads: arb.pairSpreads,
      arbOpportunity: arb.opportunity,
      activeBorrowers: liq.activeBorrowers,
      liquidatableNow: liq.liquidatable.length,
      closestBorrower: liq.closest,
      liquidationOpportunity: liq.opportunity,
      liquidationTier: liq.tier ?? null,
      liquidationStatus: liq.status ?? null,
      stageErrors: [arb, liq, mo].filter((x) => x?.stageError).map((x) => ({ stage: x.stageError, error: x.error })),
      breakerDetail: st.breaker.snapshot(),
      usdPricesOk: Boolean(m.HYPE),
      morphoScan: mo.enabled ? {
        positions: mo.positions, known: mo.known, atRisk: mo.atRisk, liquidatableNow: mo.liquidatableNow, unrouted: mo.liquidatableUnrouted,
        index: mo.index, triggers: mo.triggers, latencyMs: mo.latencyMs, error: mo.error || null,
      } : null,
      morphoLiquidatableNow: mo.liquidatableNow ?? 0,
      morphoOpportunity: mo.opportunity ?? null,
      woofi: arb.woofi ?? null,
      algebraFees: st.algebraFeesView,
      algebraDecaying: (st.algebraFeesView || []).filter((r) => r.regime === ALGEBRA_REGIMES.DECAYING).map((r) => r.pool),
      pendingTx: journal?.blockReason?.() ?? null,
      transport: typeof provider?.stats === "function" ? provider.stats() : null,
      priority: { arbFloorUsd: scan.floorUsd, claimedBy: scan.claimedBy, broadcastBy: scan.broadcastBy },
      stageExecutions: { arb: arb.execution ?? null, liq: liq.execution ?? null, morpho: mo.execution ?? null },
      warnings: st.warnings,
    };
    v3state.lastScan = { at: event.asOfUtc, block: event.blockNumber, latency: event.latency };
    appendEvent(event);
    writeStatus(event);
    // off the critical path: the event is written and every send of this scan is settled; never awaited by the scan
    if (v3.prewarmHf > 0 && !liq.execution?.txHash && !v3state.stopped) {
      // starts after this scan returns; never after stopBackground() (--once exits without stray reads)
      v3state.prewarm = new Promise((resolve) => setImmediate(resolve)).then(() => (v3state.stopped ? null : prewarmLiquidations())).catch(() => null);
    }
    return event;
  }

  function appendEvent(ev) {
    try {
      fs.mkdirSync(stateDir, { recursive: true });
      try {
        if (fs.statSync(eventsLog).size > config.logMaxBytes) fs.renameSync(eventsLog, `${eventsLog}.1`);
      } catch {
        // no log yet
      }
      fs.appendFileSync(eventsLog, `${redactUrl(sanitizeLogText(jsonSafe(ev), { hex64: false }))}\n`, "utf-8");
    } catch (err) {
      say(`[keeper v3] event log write failed: ${errText(err, 120)}`);
    }
  }

  function writeStatus(ev) {
    const status = {
      asOfUtc: ev.asOfUtc, mode: ev.mode, kitVersion: V3_KIT_VERSION, executor: st.exec?.address, virtualExecutor: Boolean(st.exec?.virtual), armed: st.armed,
      breaker: ev.breaker, breakerDetail: st.breaker.snapshot(), lastBlock: ev.blockNumber, latency: ev.latency, scans: v3state.scans,
      pools: st.pools.length, rejectedPools: st.rejectedPools, totals: st.totals, lastTx: st.lastTx, pendingTx: ev.pendingTx, woofi: { check: st.woofi, lastProbe: st.woofiLast },
      transport: ev.transport, sizer: sizer.source, head: headTracker.stats(), mids: typeof mids?.stats === "function" ? mids.stats() : null,
      policy: {
        verifyPoints: v3.verifyPoints, maxHeadServeMs: v3.maxHeadServeMs, midsMaxAgeMs: v3.midsMaxAgeMs, mirrorMaxAgeMs: v3.mirrorMaxAgeMs,
        arbMinUsd: config.arbMinUsd, arbMaxUsd: config.arbMaxUsd, minProfitUsd: config.minProfitUsd, maxDailyGasHype: config.maxDailyGasHype,
        liqOnly: v3.liqOnly, liqFastLane: v3.liqFastLane, liqBypassFloorUsd: v3.liqBypassFloorUsd, maxSendElapsedMs: v3.maxSendElapsedMs,
        prewarmHf: v3.prewarmHf, prewarmMax: v3.prewarmMax,
      },
      ...gas.fields(),
    };
    const text = `${redactUrl(sanitizeLogText(jsonSafe(status, 2), { hex64: false }))}\n`;
    for (const file of statusPaths) {
      try {
        fs.mkdirSync(stateDir, { recursive: true });
        fs.writeFileSync(`${file}.tmp`, text, "utf-8");
        fs.renameSync(`${file}.tmp`, file);
      } catch {
        // status is advisory
      }
    }
  }

  // ---- the pending-tx journal: reconciliation on chain ---------------------------------------------------------
  /**
   * Resolve a journal record left by a timed-out / ambiguous send or a crash: a VALID mined receipt for its hash is
   * charged to the breaker by hash (idempotent: a charge already on disk is never doubled) and the record removed; a
   * mined nonce strictly above its nonce charges its worst case and removes it; otherwise it stays and every send
   * stays refused. A record whose send is still in flight is left to the send path.
   */
  async function reconcileJournal() {
    if (!journal || !provider) return { ok: true, pending: false };
    if (journal.corrupt()) return { ok: false, pending: true, reason: journal.blockReason() };
    const rec = journal.record();
    if (!rec) return { ok: true, pending: false };
    if (journal.inFlight()?.hash === lc(rec.hash)) return { ok: false, pending: true, reason: "PENDING_TX_IN_FLIGHT" };
    const clients = provider.clients || [];
    if (!clients.length) return { ok: false, pending: true, reason: "PENDING_TX_UNRECONCILED: no endpoint" };
    let rc = null;
    let latest = null;
    try {
      rc = await receiptAny(clients, rec.hash);
      if (!rc) {
        const n = await clients[0].call("eth_getTransactionCount", [rec.from, "latest"]);
        if (typeof n !== "string" || !HEX_QTY.test(n)) return { ok: false, pending: true, reason: "PENDING_TX_UNRECONCILED: NONCE_MALFORMED" };
        latest = Number(BigInt(n));
      }
    } catch (err) {
      return { ok: false, pending: true, reason: `PENDING_TX_UNRECONCILED: lookup failed (${err?.transport ? "RPC_TRANSPORT_ERROR" : "RPC_ERROR"})` };
    }
    provider.nonceCache?.invalidate?.(rec.from, "RECONCILE");
    let charge = null;
    if (rc) {
      charge = { status: rc.status === "0x1" ? "RECONCILED_SUCCESS" : "TX_REVERTED_ONCHAIN", gasWei: BigInt(rc.gasUsed) * receiptGasPrice(rc, rec.maxFeePerGas), resolved: "RECEIPT" };
    } else if (latest > rec.nonce) {
      charge = { status: "RECONCILED_NONCE_ADVANCED", gasWei: BigInt(rec.gasLimit ?? 0) * BigInt(rec.maxFeePerGas ?? 0), resolved: "NONCE_ADVANCED" };
    }
    if (!charge) return { ok: false, pending: true, hash: lc(rec.hash), nonce: rec.nonce, reason: `PENDING_TX_UNRECONCILED: nonce ${rec.nonce} not mined (latest ${latest}); every send stays refused` };
    const r = st.breaker.record({ status: charge.status, gasWei: charge.gasWei, txHash: rec.hash });
    if (!r.ok) {
      st.breaker.trip(`BREAKER: the gas of ${lc(rec.hash)} could not be recorded durably (breaker_state.json); its pending record is kept`);
      return { ok: false, pending: true, reason: "PENDING_TX_UNRECONCILED: CHARGE_NOT_PERSISTED" };
    }
    if (!journal.settle(rec.hash)) return { ok: false, pending: true, reason: "PENDING_TX_UNRECONCILED: the record could not be removed (charged once)" };
    return { ok: true, pending: false, resolved: charge.resolved, hash: lc(rec.hash), duplicate: r.duplicate, gasWei: charge.gasWei.toString() };
  }

  // ---- background work (never on the scan path) ------------------------------------------------------------------
  async function prefetchWoofi() {
    const w = st.woofi;
    if (v3state.woofiBusy || !config.woofiScan || w?.mismatch || w?.disabled || !st.exec) return false;
    const age = now() - (w?.checkedAt || 0);
    const due = w?.ok ? age >= WOOFI_REVERIFY_MS - v3.woofiPrefetchMs : age >= 55_000;
    if (!due) return false;
    v3state.woofiBusy = true;
    try {
      await keeper.checkWoofi();
    } catch {
      // checkWoofi fails closed by itself
    } finally {
      v3state.woofiBusy = false;
    }
    return true;
  }

  async function reconcileIfNeeded() {
    if (v3state.reconcileBusy || !journal?.record?.()) return null;
    v3state.reconcileBusy = true;
    try {
      v3state.pending = await reconcileJournal();
      return v3state.pending;
    } finally {
      v3state.reconcileBusy = false;
    }
  }

  function every(ms, fn) {
    const t = timers.setInterval(() => {
      Promise.resolve().then(fn).catch(() => {});
    }, ms);
    t?.unref?.();
    v3state.bg.push(t);
  }

  function startBackground() {
    if (v3state.started) return;
    v3state.started = true;
    v3state.stopped = false;
    if (typeof mids?.start === "function") mids.start();
    every(v3.oracleRefreshMs, () => keeper.refreshTokenOracles(midsNow()));
    every(15_000, prefetchWoofi);
    every(v3.gasRefreshMs, () => gas.refresh());
    if (journal && provider) every(v3.reconcileEveryMs, reconcileIfNeeded);
  }

  function stopBackground() {
    v3state.stopped = true;
    for (const t of v3state.bg) timers.clearInterval(t);
    v3state.bg = [];
    v3state.started = false;
    if (typeof mids?.stop === "function") mids.stop();
    mirror?.stop();
    releaseLock();
  }

  function releaseLock() {
    v3state.lock?.release();
    v3state.lock = null;
  }

  async function init() {
    mirror?.start();
    try {
      return await initGated();
    } catch (err) {
      mirror?.stop();                                    // a failed init never leaks FSWatcher handles or the signer lock
      releaseLock();
      throw err;
    }
  }

  async function initGated() {
    if (journal) journal.loadSync();
    if (config.liveArmed) {
      if (!config.treasury) throw new Error("ARMED v3 requires APEX_TREASURY_ADDRESS (cold treasury verification)");
      if (!signer) throw new Error("ARMED v3 requires the operator key");
      // the sealed send path signs locally ONLY for an ethers.Wallet; any other signer would send through its own
      // provider, around the pending-tx journal and the parallel broadcast: refused
      if (!(signer instanceof ethers.Wallet)) throw new Error("ARMED v3 requires a local ethers.Wallet signer (signed locally, broadcast through the fast provider)");
      const me = lc(await signer.getAddress());
      if (lc(config.treasury) === me) throw new Error("APEX_TREASURY_ADDRESS is the operator hot key: the treasury must be a separate cold wallet");
      if (config.executor && lc(config.treasury) === lc(config.executor)) throw new Error("APEX_TREASURY_ADDRESS is the executor itself");
      if (!provider || typeof provider.broadcastTransaction !== "function" || !journal) throw new Error("ARMED v3 requires the fast broadcast provider and the pending-tx journal");
      const lock = acquireSignerLock({ address: me, dir: signerLockDir ?? (stateDir === V3_STATE_DIR ? SIGNER_LOCK_DIR : stateDir), now });
      if (!lock.ok) throw new Error(`ARMED v3 refused: ${lock.reason}`);
      v3state.lock = lock;
      gas.setAddress(me);
    }
    if (v3.extraTokens?.length) {                        // decimals verified on chain BEFORE any extra token is priced
      await verifyExtraTokenDecimals(rpc, v3.extraTokens);
      registerExtraTokens(v3.extraTokens, tokenTable);
    }
    const info = await keeper.init();                    // the sealed startup gates
    await gas.refresh();
    if (journal) v3state.pending = await reconcileJournal();
    return {
      ...info, kitVersion: V3_KIT_VERSION, sizer: sizer.source, mirror: mirror ? "fs.watch" : "off", stateDir, pending: v3state.pending,
      transport: provider ? { endpoints: provider.endpoints } : null,
    };
  }

  return {
    init, scanOnce, scanArbV3, costRow, reconcileJournal, prefetchWoofi, startBackground, stopBackground,
    keeper, state: st, breaker, mirror, journal, headTracker, scanRpc, counted, v3state, gas, scanLiqV3, config,
    prewarmLiquidations, liqPrewarm: prewarm, v3,
    overdrive: createOverdrivePlanning({ env: overdriveEnv }),     // planning hooks only; off unless the caller opts in
  };
}

// ---------------------------------------------------------------------------------------------------------------
// CLI
// ---------------------------------------------------------------------------------------------------------------
async function verifiedEndpoints(urls, say) {
  const ok = [];
  for (const u of urls) {
    try {
      const id = Number(BigInt(await makeRpc(u, { retries: 1, timeoutMs: 6000 }).call("eth_chainId", [])));
      if (id === CHAIN_ID) ok.push(u);
      else say(`[keeper v3] RPC ${redactUrl(u)} is chain ${id}, not ${CHAIN_ID}: not used`);
    } catch (err) {
      say(`[keeper v3] RPC ${redactUrl(u)} did not answer eth_chainId (${errText(err, 80)}): not used`);
    }
  }
  return ok;
}

function operatorKey(env) {
  const raw = (env.APEX_OPERATOR_KEY || env.APEX_SEARCHER_KEY || env.APEX_DEPLOYER_KEY || "").trim();
  const k = raw.startsWith("0x") ? raw : `0x${raw}`;
  return /^0x[0-9a-fA-F]{64}$/.test(k) ? k : null;
}

/** Copy a v2.5 index cache into the v3 state dir once (read-only for v2.5; v3 never writes v2.5's files). */
function seedCache(from, to) {
  try {
    if (!fs.existsSync(to) && fs.existsSync(from)) {
      fs.mkdirSync(path.dirname(to), { recursive: true });
      fs.copyFileSync(from, to);
    }
  } catch {
    // the index rebuilds itself
  }
}

async function main() {
  const say = (msg) => console.log(sanitizeLogText(String(msg), { hex64: false }));
  const warn = (msg) => console.error(sanitizeLogText(String(msg), { hex64: false }));
  process.on("unhandledRejection", (err) => {
    warn(`[FATAL unhandled rejection] ${errText(err, 200)}`);
    process.exit(1);
  });
  try {
    const envFile = path.join(KIT_DIR, ".env");                  // mev_bot/.env, the same file the v2.5 keepers read
    if (fs.existsSync(envFile)) (await import("dotenv")).config({ path: envFile, quiet: true });
  } catch {
    // the dry run works without dotenv
  }
  const env = process.env;
  const args = process.argv.slice(2);
  const runOnce = args.includes("--once");
  const pollIdx = args.indexOf("--poll-ms");
  const pollMs = pollIdx >= 0 ? Math.max(250, parseInt(args[pollIdx + 1] || "1000", 10) || 1000) : 1000;

  // --liq-only: a dedicated HyperLend liquidation sniper (no arbitrage stage; Morpho only with APEX_V3_LIQ_ONLY_MORPHO=1)
  const v3 = loadV3Config(args.includes("--liq-only") ? { ...env, APEX_V3_LIQ_ONLY: "1" } : env);
  if (v3.liqOnly) say(`[keeper v3] LIQ-ONLY: arbitrage stage off${v3.liqOnlyMorpho ? "" : ", Morpho stage off"}; fast lane ${v3.liqFastLane ? `on (>= $${v3.liqBypassFloorUsd})` : "off"}`);
  if (v3.extraTokens.length || v3.extraPools.length) say(`[keeper v3] ${v3.extraTokens.length} extra token(s) (decimals verified on chain at init), ${v3.extraPools.length} extra pool(s)`);
  const RPC_URLS = rpcUrlsFromEnv(env);
  const WS_URL = String(env.APEX_HYPEREVM_WS_URL || "").trim();
  const pre = v3ArmPreflight({ env, urls: RPC_URLS, wsUrl: WS_URL });
  if (pre.notice) say(`[keeper v3] ${pre.notice}`);
  if (!pre.ok) throw new Error(`armed preflight refused: ${pre.problems.join("; ")}`);
  const config = loadConfig(effectiveArmedEnv(env));
  const artifact = loadArtifact();
  if (!artifact) throw new Error("missing mev_bot/artifacts/ApexAtomicFlashExecutor.json (npm run compile)");
  if (config.liveArmed) assertLaunchLockIntact({ requireArtifact: true });

  const urls = await verifiedEndpoints(RPC_URLS, say);
  if (!urls.length) throw new Error(`no RPC endpoint answered chain ${CHAIN_ID} (${RPC_URLS.map(redactUrl).join(", ")})`);
  const rpc = urls.length > 1
    ? makeFailoverRpc(urls, { retries: 1, timeoutMs: 4000, onSwitch: (s) => say(`[keeper v3] RPC failover ${s.from} -> ${s.to}`) })
    : makeRpc(urls[0]);
  const napi = await loadNapiSizer();
  const sizer = createLocalSizer({ impl: napi.impl });
  say(`[keeper v3] sizer: ${sizer.source}${napi.ok ? "" : ` (${napi.reason}: exact JS BigInt)`}`);
  const headTracker = createHeadTracker({ maxServeMs: v3.maxHeadServeMs });
  const mids = createSnapshotRefresher({ name: "allMids", load: () => fetchHlMids(), intervalMs: v3.midsRefreshMs, maxAgeMs: v3.midsMaxAgeMs });
  await mids.refresh();

  let signer = null;
  let provider = null;
  let journal = null;
  fs.mkdirSync(V3_STATE_DIR, { recursive: true });
  if (config.liveArmed) {
    const key = operatorKey(env);
    if (!key) throw new Error("ARMED v3 requires APEX_OPERATOR_KEY (the executor's operator hot key)");
    signer = new ethers.Wallet(key, makeFastProvider(urls[0], { armed: true }));
    journal = createTxJournal(path.join(V3_STATE_DIR, "v3_pending_tx.json"));
    provider = createFastBroadcastProvider({
      endpoints: urls.map((u) => makeFastRpc(u, { timeoutMs: v3.broadcastTimeoutMs })), nonceCache: createNonceCache(), journal,
      receiptPollMs: v3.receiptPollMs, maxBatch: v3.presendBatchMax,
    });
    say(`[keeper v3] ARMED: pre-send reads via ${redactUrl(urls[0])} (one micro-batched round trip); broadcast fans out to ${urls.length} endpoint(s)`);
  }
  seedCache(path.join(ROOT, "state", "paper", "hyperlend_keeper", "borrowers_cache.json"), path.join(V3_STATE_DIR, "borrowers_cache.json"));
  seedCache(path.join(ROOT, "state", "paper", "morpho_keeper", "positions_cache.json"), path.join(V3_STATE_DIR, "morpho_positions_cache.json"));
  const INDEX_RPC_URL = String(env.APEX_HYPEREVM_INDEX_RPC_URL || "").trim();
  const indexRpc = await makeIndexRpc(INDEX_RPC_URL, { verify: (u) => verifiedEndpoints(u, say) });
  const poolsList = v3.extraPools.length ? [...POOLS, ...v3.extraPools] : undefined;
  const fk = createFastKeeper({ rpc, headTracker, config, v3, artifact, signer, provider, mids, sizer, journal, indexRpc, poolsList, log: say });
  process.once("exit", () => fk.stopBackground());       // releases the signer lock
  for (const sig of ["SIGINT", "SIGTERM"]) process.once(sig, () => process.exit(0));
  const info = await fk.init();
  say(`[keeper v3] ${config.liveArmed ? V3_MODE_ARMED : info.virtual ? V3_MODE_DRY_VIRTUAL : V3_MODE_DRY} executor=${info.executor} pools=${info.pools} breaker=${info.mirror}`);
  if (info.pending?.pending) say(`[keeper v3] ${info.pending.reason}`);
  const report = (ev) => say(
    `[#${ev.blockNumber} ${ev.gasGwei} gwei ${ev.latency.scanMs}ms head=${ev.latency.headSource} rpc=${ev.latency.rpcRequests} ${ev.mode}] ` +
      `arb=${ev.arbOpportunity ? `${ev.arbOpportunity.kind} net=$${ev.arbOpportunity.netUsd ?? "?"}${ev.arbOpportunity.executable ? "" : " (not executable)"}` : "-"} ` +
      `sized=${ev.latency.sizing ? `${ev.latency.sizing.routes}r/${ev.latency.sizing.simulated}sim/${ev.latency.sizing.roundTrips}rtt` : "-"} ` +
      `liq=${ev.liquidatableNow} morpho=${ev.morphoLiquidatableNow}` +
      (ev.executionResult ? ` exec=${ev.executionResult.status}` : "") +
      (ev.breaker !== "OK" ? ` BREAKER=${ev.breaker}` : ""),
  );
  if (runOnce) {
    report(await fk.scanOnce());
    fk.stopBackground();
    return;
  }
  fk.startBackground();
  const runner = createCoalescedRunner(async () => report(await fk.scanOnce()), { onError: (err) => warn(`[keeper v3 scan err] ${errText(err, 160)}`) });
  if (WS_URL) {
    const sub = subscribeNewHeads({
      url: WS_URL,
      silentTimeoutMs: v3.wsSilentTimeoutMs,
      onHead: (h) => {
        if (headTracker.update(h)) runner.trigger();
      },
      onStatus: (s) => say(`[keeper v3] ws ${s.event}${s.inMs != null ? ` (${s.inMs} ms)` : ""} ${s.url}`),
    });
    if (!sub.ok) say(`[keeper v3] ${sub.reason}: HTTP heartbeat polling only`);
  } else {
    say(`[keeper v3] no APEX_HYPEREVM_WS_URL: HTTP poll every ${pollMs} ms`);
  }
  const beat = WS_URL ? v3.heartbeatMs : pollMs;
  for (;;) {
    await sleep(beat);
    const age = headTracker.ageMs();
    if (!WS_URL || age == null || age > Math.max(5_000, beat * 2)) await runner.trigger();
  }
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  main().catch((err) => {
    console.error(sanitizeLogText(`[FATAL] ${errText(err, 300)}`, { hex64: false }));
    process.exit(1);
  });
}
