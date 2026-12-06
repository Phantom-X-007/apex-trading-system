#!/usr/bin/env node
/**
 * APEX Wave 41-C — Sui N=16 Parallel Owned Gas-Coin Pool Manager & Equivocation Guard (Pure Lane A).
 *
 * Mirrors Wave 37 Primitive 3 (`apex/nextgen_zero_cap_infra_kit.py`) as an executable, zero-dependency,
 * exact-BigInt Node.js hot-path module inside `sui_mev_bot/`:
 *   - Manages `N=16` isolated owned SUI gas-coin objects with strict lease/release mutex semantics
 *     (ZERO double-spend / ZERO ~24h epoch FastPath equivocation locks!).
 *   - Enforces the mandatory `>= 1.00 SUI` (`1_000_000_000n` MIST) minimum pool gas reserve floor guard!
 *   - Supports `40 PTBs/s` concurrent dry-run PTB scheduling at `400 ms` finality latency (`16 / 0.4s`).
 *   - Strictly disarmed (`SUI_MEV_LIVE_ARMED=0`), `LIVE_BROADCAST_CAPABLE = false`, zero private keys.
 */

import fs from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

import { exactUint } from "./ptb_builder.mjs";
import { normalizeSuiAddress, sameTypeTag } from "./sui_bcs_ptb.mjs";
import { MAX_OBJECTS_PER_QUERY, redactUrl } from "./sui_rpc.mjs";

export const SCHEMA = "apex.sui_mev_bot.gas_coin_pool_n16.v1";
export const LIVE_BROADCAST_CAPABLE = false;
export const ENV_LIVE_ARMED_KEY = "SUI_MEV_LIVE_ARMED";

export const MIST_PER_SUI = 1_000_000_000n;
export const SUI_DEFAULT_POOL_SIZE = 16;
export const SUI_MIN_POOL_GAS_RESERVE_MIST = 1_000_000_000n; // 1.00 SUI hard floor per pool
export const SUI_DEFAULT_COIN_BALANCE_MIST = 500_000_000n; // 0.50 SUI per coin (8.00 SUI total for N=16)
export const SUI_DEFAULT_MIN_COIN_BALANCE_MIST = 100_000_000n; // 0.10 SUI per coin floor
export const SUI_MAX_GAS_BUDGET_MIST = 50_000_000_000n; // 50 SUI protocol cap
export const SUI_DEFAULT_FINALITY_MS = 400; // ~400 ms Mysticeti finality -> 40.00 PTBs/s for N=16

const U64_MAX = (1n << 64n) - 1n;

// -----------------------------------------------------------------------------
// Fail-Closed Errors & Disarmed Guard
// -----------------------------------------------------------------------------

export class SuiGasPoolError extends Error {
  constructor(code, message) {
    super(`[${code}] ${redactUrl(message)}`);
    this.name = "SuiGasPoolError";
    this.code = code;
  }
}

export class SuiLiveArmViolationError extends SuiGasPoolError {
  constructor(message) {
    super("LIVE_ARM_FORBIDDEN", message);
    this.name = "SuiLiveArmViolationError";
  }
}

/** Fail-closed disarmed guard: SUI_MEV_LIVE_ARMED must be unset or exactly "0". */
export function assertSuiDisarmed(env = process.env) {
  if (env == null || typeof env !== "object") {
    throw new SuiLiveArmViolationError("Environment missing; cannot verify SUI_MEV_LIVE_ARMED=0");
  }
  const raw = env[ENV_LIVE_ARMED_KEY];
  if (raw === undefined || raw === "0") {
    return { armed: false, value: "0", liveBroadcastCapable: LIVE_BROADCAST_CAPABLE };
  }
  throw new SuiLiveArmViolationError(
    `${ENV_LIVE_ARMED_KEY} must be "0" in Pure Lane A dry-run mode (refused before any state mutation)`,
  );
}

function strictSafeInt(value, name, min = 0, max = Number.MAX_SAFE_INTEGER) {
  if (typeof value !== "number" || !Number.isSafeInteger(value)) {
    throw new SuiGasPoolError("INVALID_INT", `${name} must be a safe integer`);
  }
  if (value < min || value > max) {
    throw new SuiGasPoolError("INT_OUT_OF_RANGE", `${name}=${value} outside [${min}, ${max}]`);
  }
  return value;
}

function strictBool(value, name) {
  if (typeof value !== "boolean") {
    throw new SuiGasPoolError("INVALID_BOOL", `${name} must be boolean`);
  }
  return value;
}

function strictStr(value, name) {
  if (typeof value !== "string" || value.trim().length === 0) {
    throw new SuiGasPoolError("INVALID_STR", `${name} must be a non-empty string`);
  }
  return value.trim();
}

function strictMist(value, name, min = 0n, max = U64_MAX) {
  try {
    return exactUint(value, name, min, max);
  } catch (err) {
    throw new SuiGasPoolError("INVALID_MIST", err instanceof Error ? err.message : `Invalid ${name}`);
  }
}

/**
 * The pool's one id rule, applied wherever an id enters, is stored, compared, leased, refilled or released.
 * A Sui object id is accepted only as `0x` + 1..64 hex and becomes `0x` + 64 lower-case hex, so a case or short-form
 * alias is the same object. The other two spellings of a 32-byte id (`0X` prefix, bare 64 hex) are refused, exactly
 * as `normalizeSuiAddress` refuses them, and so is every other string that starts with `0x` / `0X` (65 hex, bare `0x`,
 * `0xzzzz`): it claims to be an id and is not one. A string that makes no such claim is an offline-fixture label,
 * compared verbatim, and exists only in a pool built with `offlineFixture: true`; with `strict` (every pool that holds
 * real coins, and every row read from chain) it is refused too.
 */
function canonicalCoinId(value, label = "coinId", strict = false) {
  const s = strictStr(value, label);
  if (/^0x[0-9a-fA-F]{1,64}$/.test(s)) return normalizeSuiAddress(s);
  if (strict || /^0x/i.test(s) || /^[0-9a-fA-F]{64}$/.test(s)) {
    throw new SuiGasPoolError("INVALID_OBJECT_ID", `${label} must spell an object id as 0x + 1..64 hex`);
  }
  return s;
}

/** Caller-supplied `{ objectId: version }` re-keyed by canonical id; two spellings of one object are refused. */
function canonicalVersionMap(raw, label, strict = false) {
  const out = new Map();
  if (raw === null || raw === undefined) return out;
  if (typeof raw !== "object" || Array.isArray(raw)) throw new SuiGasPoolError("INVALID_VERSION_MAP", `${label} must be an object`);
  for (const [key, version] of Object.entries(raw)) {
    const oid = canonicalCoinId(key, `${label} key`, strict);
    if (out.has(oid)) throw new SuiGasPoolError("DUPLICATE_OBJECT_ID", `${label} names ${oid} twice`);
    out.set(oid, version);
  }
  return out;
}

/** An object's `{ version, digest }` in an effects map (keys: lower-cased ids), matching short and full 0x forms alike. */
function effectsRef(mutated, id) {
  const direct = mutated.get(id.toLowerCase());
  if (direct || !/^0x[0-9a-fA-F]{1,64}$/.test(id)) return direct;
  const wanted = normalizeSuiAddress(id);
  for (const [key, ref] of mutated) if (/^0x[0-9a-f]{1,64}$/.test(key) && normalizeSuiAddress(key) === wanted) return ref;
  return undefined;
}

function extractCoinBalanceFromRow(row) {
  const raw = row?.balanceMist ??
    row?.balance ??
    row?.json?.balance?.value ??
    row?.json?.balance ??
    row?.content?.fields?.balance?.value ??
    row?.content?.fields?.balance;
  if (raw === undefined || raw === null) return undefined;
  return strictMist(typeof raw === "number" && Number.isSafeInteger(raw) ? BigInt(raw) : raw, "coin balance", 0n);
}

/** True when `raw` spells a real object id (strict rule) equal to `expected`; any other spelling is not a match. */
function sameStrictId(raw, expected) {
  try {
    return canonicalCoinId(raw, "row.owner", true) === expected;
  } catch {
    return false;
  }
}

function parseCoinObjectRow(rawRow, expectedId, { owner = null, coinType = "0x2::sui::SUI" } = {}) {
  if (!rawRow || typeof rawRow !== "object") return null;
  if (rawRow.error && !rawRow.data) return null;
  const row = rawRow.data && typeof rawRow.data === "object" ? rawRow.data : rawRow;
  const rawId = row.objectId ?? row.coinObjectId ?? row.coinId ?? row.address;
  if (typeof rawId !== "string" || !rawId.trim()) return null;
  const actualId = canonicalCoinId(rawId, "objectId", true); // a chain row: strict ids only
  if (actualId !== expectedId) {
    throw new SuiGasPoolError("COIN_OBJECT_ID_MISMATCH", `multiGetObjects returned ${actualId} for requested ${expectedId}`);
  }
  if (owner && row.owner !== undefined && row.owner !== null) {
    if (typeof row.owner !== "object") return null;
    const expectedOwner = canonicalCoinId(owner, "owner", true);
    const rowOwner = row.owner.kind === "AddressOwner"
      ? row.owner.address
      : typeof row.owner.AddressOwner === "string"
        ? row.owner.AddressOwner
        : null;
    if (!rowOwner || !sameStrictId(rowOwner, expectedOwner)) return null;
  }
  if (typeof row.type === "string" && row.type.trim().length > 0) {
    if (!sameTypeTag(row.type, `0x2::coin::Coin<${coinType}>`)) return null;
  }
  const version = strictMist(
    typeof row.version === "number" && Number.isSafeInteger(row.version) ? BigInt(row.version) : row.version,
    `coin ${actualId} version`,
    1n,
  );
  const digest = strictStr(row.digest, `coin ${actualId} digest`);
  const balanceMist = extractCoinBalanceFromRow(row);
  return balanceMist !== undefined
    ? { coinId: actualId, version, digest, balanceMist }
    : { coinId: actualId, version, digest };
}

function formatScaled2(scaledInt2) {
  const whole = scaledInt2 / 100n;
  const frac = (scaledInt2 % 100n).toString().padStart(2, "0");
  return `${whole}.${frac}`;
}

function parseOwnedObjects(rawObjects = [], strict = false) {
  if (!Array.isArray(rawObjects)) {
    throw new SuiGasPoolError("INVALID_OWNED_OBJECTS", "ownedObjects must be an array");
  }
  const out = new Map();
  for (let i = 0; i < rawObjects.length; i++) {
    const item = rawObjects[i];
    let oid;
    let ver;
    if (Array.isArray(item) && item.length === 2) {
      oid = canonicalCoinId(item[0], `ownedObjects[${i}][0]`, strict);
      ver = strictMist(typeof item[1] === "number" && Number.isSafeInteger(item[1]) ? BigInt(item[1]) : item[1], `ownedObjects[${i}][1]`, 1n);
    } else if (item && typeof item === "object") {
      oid = canonicalCoinId(item.objectId ?? item.object_id, `ownedObjects[${i}].objectId`, strict);
      const rawVer = item.version;
      ver = strictMist(typeof rawVer === "number" && Number.isSafeInteger(rawVer) ? BigInt(rawVer) : rawVer, `ownedObjects[${i}].version`, 1n);
    } else {
      throw new SuiGasPoolError("INVALID_OWNED_OBJECT", `ownedObjects[${i}] must be [objectId, version] or object`);
    }
    if (out.has(oid) && out.get(oid) !== ver) {
      throw new SuiGasPoolError("CONFLICTING_OWNED_OBJECT_VERSION", `duplicate owned object ${oid} with conflicting versions`);
    }
    out.set(oid, ver);
  }
  return out;
}

function parseSharedObjects(rawObjects = [], strict = false) {
  if (!Array.isArray(rawObjects)) {
    throw new SuiGasPoolError("INVALID_SHARED_OBJECTS", "sharedObjects must be an array");
  }
  const seen = new Map();
  for (let i = 0; i < rawObjects.length; i++) {
    const item = rawObjects[i];
    let oid;
    let ver;
    let mut;
    if (Array.isArray(item) && item.length === 3) {
      oid = canonicalCoinId(item[0], `sharedObjects[${i}][0]`, strict);
      ver = strictMist(typeof item[1] === "number" && Number.isSafeInteger(item[1]) ? BigInt(item[1]) : item[1], `sharedObjects[${i}][1]`, 1n);
      mut = strictBool(item[2], `sharedObjects[${i}][2]`);
    } else if (item && typeof item === "object") {
      oid = canonicalCoinId(item.objectId ?? item.object_id, `sharedObjects[${i}].objectId`, strict);
      const rawVer = item.version ?? 1n;
      ver = strictMist(typeof rawVer === "number" && Number.isSafeInteger(rawVer) ? BigInt(rawVer) : rawVer, `sharedObjects[${i}].version`, 1n);
      mut = strictBool(item.mutable ?? true, `sharedObjects[${i}].mutable`);
    } else {
      throw new SuiGasPoolError("INVALID_SHARED_OBJECT", `sharedObjects[${i}] must be [objectId, version, mutable] or object`);
    }
    if (seen.has(oid)) {
      const prev = seen.get(oid);
      seen.set(oid, { version: ver > prev.version ? ver : prev.version, mutable: prev.mutable || mut });
    } else {
      seen.set(oid, { version: ver, mutable: mut });
    }
  }
  return [...seen.entries()]
    .sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0))
    .map(([objectId, info]) => ({ objectId, version: info.version, mutable: info.mutable }));
}

/**
 * The one rule for a candidate's object lists, used by `reservePtb` and by every caller that must refuse a candidate
 * before it is scheduled, simulated, leased or signed. Absent (`undefined`) is an empty list; anything else that is
 * not a well-formed list (a non-list, a bad item, version 0, a non-boolean `mutable`, two versions of one owned
 * object, a refused id spelling) is refused with the reason the pool reports. Never throws on candidate data.
 */
function parseCandidateObjectSets(ownedObjects, sharedObjects, strict) {
  try {
    return {
      refused: null,
      detail: null,
      owned: parseOwnedObjects(ownedObjects === undefined ? [] : ownedObjects, strict),
      shared: parseSharedObjects(sharedObjects === undefined ? [] : sharedObjects, strict),
    };
  } catch (err) {
    if (!(err instanceof SuiGasPoolError)) throw err;
    return {
      refused: err.code === "INVALID_OBJECT_ID" ? "SUI_OBJECT_ID_SPELLING_REFUSED" : "SUI_CANDIDATE_OBJECTS_MALFORMED",
      detail: err.code,
      owned: new Map(),
      shared: [],
    };
  }
}

/**
 * Pre-schedule verdict on a candidate's `{ ownedObjects, sharedObjects }` under the pool's rule (`strict`: real object
 * ids only, as in every pool that holds real coins). `{ ok: true }` or `{ ok: false, reason, detail }`.
 */
export function checkCandidateObjectSets({ ownedObjects, sharedObjects } = {}, { strict = true } = {}) {
  const parsed = parseCandidateObjectSets(ownedObjects, sharedObjects, strict === true);
  return parsed.refused
    ? Object.freeze({ ok: false, reason: parsed.refused, detail: parsed.detail })
    : Object.freeze({ ok: true, reason: null, detail: null });
}

// -----------------------------------------------------------------------------
// Concurrent PTB Throughput Calculator (Exact Integer Math)
// -----------------------------------------------------------------------------

/**
 * Computes exact theoretical max concurrent PTB throughput (`PTBs/s`) for `poolSizeN`
 * disjoint gas coins at `finalityLatencyMs` checkpoint finality (default `N=16`, `400 ms` -> `40.00 PTBs/s`).
 */
export function computeConcurrentPtbThroughput({
  poolSizeN = SUI_DEFAULT_POOL_SIZE,
  finalityLatencyMs = SUI_DEFAULT_FINALITY_MS,
} = {}) {
  const n = strictSafeInt(poolSizeN, "poolSizeN", 1, 256);
  const finalityMs = strictSafeInt(finalityLatencyMs, "finalityLatencyMs", 1, 60_000);
  const singleScaled100 = 100_000n / BigInt(finalityMs);
  const pooledScaled100 = (BigInt(n) * 100_000n) / BigInt(finalityMs);
  const pooledFloor = (BigInt(n) * 1_000n) / BigInt(finalityMs);
  return {
    poolSizeN: n,
    finalityLatencyMs: finalityMs,
    concurrencyMultiplier: n,
    singleCoinMaxPtbsPerSec: formatScaled2(singleScaled100),
    pooledMaxPtbsPerSec: formatScaled2(pooledScaled100),
    pooledMaxPtbsPerSecFloor: Number(pooledFloor),
  };
}

// -----------------------------------------------------------------------------
// Sui N=16 Owned Gas-Coin Pool Manager
// -----------------------------------------------------------------------------

export class SuiGasCoinPoolN16 {
  constructor({
    coinCount = SUI_DEFAULT_POOL_SIZE,
    balancePerCoinMist = SUI_DEFAULT_COIN_BALANCE_MIST,
    minCoinBalanceMist = SUI_DEFAULT_MIN_COIN_BALANCE_MIST,
    minPoolReserveMist = SUI_MIN_POOL_GAS_RESERVE_MIST,
    finalityLatencyMs = SUI_DEFAULT_FINALITY_MS,
    coins = null,
    offlineFixture = false,
    sender = null,
    env = process.env,
  } = {}) {
    assertSuiDisarmed(env);

    this.minCoinBalanceMist = strictMist(minCoinBalanceMist, "minCoinBalanceMist", 1n, SUI_MAX_GAS_BUDGET_MIST);
    this.minPoolReserveMist = strictMist(minPoolReserveMist, "minPoolReserveMist", SUI_MIN_POOL_GAS_RESERVE_MIST);
    this.finalityLatencyMs = strictSafeInt(finalityLatencyMs, "finalityLatencyMs", 50, 10_000);

    // Wave 58: synthetic `sui_gas_coin_NN` ids exist ONLY in explicit offline fixture mode. A configured sender
    // must load real coin refs from chain (`SuiGasCoinPoolN16.fromChain`).
    if ((coins === null || coins === undefined) && (offlineFixture !== true || sender)) {
      throw new SuiGasPoolError(
        "LIVE_GAS_COINS_REQUIRED",
        sender
          ? "configured sender requires real on-chain gas coin refs (SuiGasCoinPoolN16.fromChain)"
          : "synthetic gas coins require offlineFixture: true",
      );
    }
    this.source = coins === null || coins === undefined ? "OFFLINE_FIXTURE" : "CONFIGURED_COINS";
    this.sender = sender ?? null;
    // Fixture labels live only in an explicit offline-fixture pool (never one with a sender, never one from chain,
    // never one holding a real coin: one real `0x` coin id makes the whole pool strict, `offlineFixture` or not).
    const holdsRealCoin = Array.isArray(coins) && coins.some((c) => {
      const id = c?.coinId ?? c?.coin_id;
      return typeof id === "string" && /^0x[0-9a-fA-F]{1,64}$/.test(id.trim());
    });
    this._strictIds = !(offlineFixture === true && !sender) || holdsRealCoin;

    this._coins = new Map();
    if (coins !== null && coins !== undefined) {
      if (!Array.isArray(coins) || coins.length === 0) {
        throw new SuiGasPoolError("EMPTY_COIN_POOL", "coins must be a non-empty array");
      }
      for (let i = 0; i < coins.length; i++) {
        const c = coins[i];
        if (!c || typeof c !== "object") throw new SuiGasPoolError("INVALID_COIN_SPEC", `coins[${i}] must be object`);
        // Keyed by canonical id: two spellings of one coin would be leased to two transactions at once (equivocation).
        const coinId = this._id(c.coinId ?? c.coin_id, `coins[${i}].coinId`);
        if (this._coins.has(coinId)) throw new SuiGasPoolError("DUPLICATE_COIN_ID", `duplicate coinId ${coinId}`);
        const balanceMist = strictMist(c.balanceMist ?? c.balance_mist, `coins[${i}].balanceMist`, 0n);
        if (c.version === undefined || c.version === null) {
          throw new SuiGasPoolError("INVALID_COIN_SPEC", `coins[${i}].version is required (never invented)`);
        }
        const rawVer = c.version;
        const version = strictMist(typeof rawVer === "number" && Number.isSafeInteger(rawVer) ? BigInt(rawVer) : typeof rawVer === "string" ? BigInt(rawVer) : rawVer, `coins[${i}].version`, 1n);
        const digest = typeof c.digest === "string" && c.digest ? c.digest : null;
        this._coins.set(coinId, { coinId, balanceMist, version, digest, leasedByPtb: null, needsResync: false });
      }
    } else {
      const count = strictSafeInt(coinCount, "coinCount", 1, 256);
      const bal = strictMist(balancePerCoinMist, "balancePerCoinMist", 0n);
      for (let i = 0; i < count; i++) {
        const coinId = `sui_gas_coin_${String(i).padStart(2, "0")}`;
        this._coins.set(coinId, { coinId, balanceMist: bal, version: 1n, digest: null, leasedByPtb: null, needsResync: false });
      }
    }

    this._coinOrder = Object.freeze([...this._coins.keys()].sort());
    this._rrCursor = 0;
    this._activeLeases = new Map();
    this._ownedLocks = new Map(); // objectId -> { ptbId, version }
    this._committedOwnedVersions = new Map();
    for (const [cid, state] of this._coins.entries()) {
      this._committedOwnedVersions.set(cid, state.version);
    }
    this._quarantinedObjects = new Set(); // owned objects whose version is unknown until resynced from chain
    this._submissionQuarantines = new Set();
    this._sharedMutableLocks = new Map(); // objectId -> Set<ptbId>
    this._sharedReadonlyLocks = new Map(); // objectId -> Set<ptbId>
    this._equivocationBlocksPrevented = 0;
    this._sharedContentionBlocksPrevented = 0;
    this._reserveFloorBlocksPrevented = 0;
    this._totalReservations = 0;
    this._totalGasSpentMist = 0n;
  }

  /**
   * Load up to `maxCoins` real SUI gas coin refs (`coinObjectId`, `version`, `digest`, `balance`) for `owner` via
   * `suix_getCoins` (GraphQL `coins` connection or private JSON-RPC). Fails closed on malformed refs or no coins.
   */
  static async loadCoinsFromChain(rpc, { owner, coinType = "0x2::sui::SUI", maxCoins = SUI_DEFAULT_POOL_SIZE, minBalanceMist = 0n, maxPages = 8 } = {}) {
    if (!owner || typeof owner !== "string") throw new SuiGasPoolError("OWNER_REQUIRED", "owner address is required");
    if (!rpc || typeof rpc.suix_getCoins !== "function") throw new SuiGasPoolError("RPC_COINS_UNSUPPORTED", "rpc.suix_getCoins is required");
    const limit = strictSafeInt(maxCoins, "maxCoins", 1, 256);
    const floor = strictMist(minBalanceMist, "minBalanceMist", 0n);
    const coins = [];
    const seen = new Set();
    let cursor = null;
    for (let page = 0; page < maxPages && coins.length < limit; page++) {
      const res = await rpc.suix_getCoins(owner, coinType, cursor, 50);
      const rows = Array.isArray(res?.data) ? res.data : null;
      if (!rows) throw new SuiGasPoolError("INVALID_COINS_PAGE", "suix_getCoins returned no data array");
      for (const row of rows) {
        const coinId = canonicalCoinId(row?.coinObjectId, "coinObjectId", true);
        // One coin listed twice (any spelling, any page) is a broken listing: refused, never merged.
        if (seen.has(coinId)) throw new SuiGasPoolError("DUPLICATE_COIN_ID", `suix_getCoins listed ${coinId} twice`);
        seen.add(coinId);
        const version = strictMist(typeof row?.version === "string" ? BigInt(row.version) : row?.version, `coin ${coinId} version`, 1n);
        const balanceMist = strictMist(typeof row?.balance === "string" ? BigInt(row.balance) : row?.balance, `coin ${coinId} balance`, 0n);
        const digest = strictStr(row?.digest, `coin ${coinId} digest`);
        if (balanceMist < floor) continue;
        coins.push({ coinId, version, digest, balanceMist });
        if (coins.length >= limit) break;
      }
      if (!res.hasNextPage || !res.nextCursor) break;
      cursor = res.nextCursor;
    }
    if (coins.length === 0) throw new SuiGasPoolError("NO_GAS_COINS_ON_CHAIN", "owner holds no eligible SUI gas coins");
    return coins;
  }

  /**
   * Dust-proof exact object-ID read for quarantined / resync-needed gas coins (PR #686 P2-1).
   * Queries exact object IDs via chunked `rpc.multiGetObjects` / `rpc.sui_multiGetObjects` so dust-coin griefing
   * on the operator address can NEVER push quarantined pool coins out of a 16-row `suix_getCoins` page.
   * Falls back to target-ID-filtered `suix_getCoins` pagination ONLY when neither object-read method exists.
   */
  static async loadCoinsByIds(
    rpc,
    coinIds,
    { owner = null, coinType = "0x2::sui::SUI", chunkSize = MAX_OBJECTS_PER_QUERY, maxFallbackPages = 64 } = {},
  ) {
    if (!Array.isArray(coinIds)) throw new SuiGasPoolError("INVALID_COIN_IDS", "coinIds must be an array");
    const uniqueIds = [...new Set(coinIds.map((id, i) => canonicalCoinId(id, `coinIds[${i}]`, true)))];
    if (uniqueIds.length === 0) return [];
    const step = strictSafeInt(chunkSize, "chunkSize", 1, MAX_OBJECTS_PER_QUERY);

    const hasNormalizedMultiGet = typeof rpc?.multiGetObjects === "function";
    const hasJsonRpcMultiGet = typeof rpc?.sui_multiGetObjects === "function";
    if (hasNormalizedMultiGet || hasJsonRpcMultiGet) {
      const coins = [];
      for (let i = 0; i < uniqueIds.length; i += step) {
        const chunk = uniqueIds.slice(i, i + step);
        const rows = hasNormalizedMultiGet
          ? await rpc.multiGetObjects(chunk)
          : await rpc.sui_multiGetObjects(chunk, { showOwner: true, showType: true, showContent: true });
        if (!Array.isArray(rows) || rows.length !== chunk.length) {
          throw new SuiGasPoolError("INVALID_OBJECTS_PAGE", "multiGetObjects returned mismatched page length");
        }
        for (let j = 0; j < chunk.length; j++) {
          const parsed = parseCoinObjectRow(rows[j], chunk[j], { owner, coinType });
          if (parsed) coins.push(parsed);
        }
      }
      return coins;
    }

    // Legacy mock RPC fallback (no multiGetObjects): scan suix_getCoins filtering strictly to requested coinIds.
    if (!owner || typeof owner !== "string") throw new SuiGasPoolError("OWNER_REQUIRED", "owner address is required");
    if (!rpc || typeof rpc.suix_getCoins !== "function") {
      throw new SuiGasPoolError("RPC_OBJECTS_UNSUPPORTED", "rpc.multiGetObjects or rpc.suix_getCoins is required");
    }
    const wanted = new Set(uniqueIds);
    const found = new Map();
    let cursor = null;
    for (let page = 0; page < maxFallbackPages && found.size < wanted.size; page++) {
      const res = await rpc.suix_getCoins(owner, coinType, cursor, 50);
      const rows = Array.isArray(res?.data) ? res.data : null;
      if (!rows) throw new SuiGasPoolError("INVALID_COINS_PAGE", "suix_getCoins returned no data array");
      for (const row of rows) {
        const coinId = canonicalCoinId(row?.coinObjectId, "coinObjectId", true);
        if (!wanted.has(coinId) || found.has(coinId)) continue;
        const version = strictMist(typeof row?.version === "string" ? BigInt(row.version) : row?.version, `coin ${coinId} version`, 1n);
        const balanceMist = strictMist(typeof row?.balance === "string" ? BigInt(row.balance) : row?.balance, `coin ${coinId} balance`, 0n);
        const digest = strictStr(row?.digest, `coin ${coinId} digest`);
        found.set(coinId, { coinId, version, digest, balanceMist });
      }
      if (!res.hasNextPage || !res.nextCursor) break;
      cursor = res.nextCursor;
    }
    return [...found.values()];
  }

  /** Build a pool from real on-chain gas coin refs for `owner` (never synthetic ids). */
  static async fromChain(rpc, { owner, coinType, maxCoins, ...opts } = {}) {
    const coins = await SuiGasCoinPoolN16.loadCoinsFromChain(rpc, {
      owner,
      coinType,
      maxCoins,
      minBalanceMist: opts.minCoinBalanceMist ?? SUI_DEFAULT_MIN_COIN_BALANCE_MIST,
    });
    const pool = new SuiGasCoinPoolN16({ ...opts, coins, sender: null, offlineFixture: false });
    pool.source = "CHAIN";
    pool.sender = owner;
    return pool;
  }

  /** The id rule of this pool: strict object ids, unless it is an explicit offline-fixture pool. */
  _id(value, label = "coinId") {
    return canonicalCoinId(value, label, this._strictIds);
  }

  /** `_coins` is keyed by canonical id, so one canonical lookup finds a coin under any accepted spelling. */
  _findCoin(rawId) {
    return this._coins.get(this._id(rawId)) ?? null;
  }

  /** Re-sync chain refs, excluding coins locked by the durable submission journal. */
  resyncCoins(coins = [], submissionQuarantines = this._submissionQuarantines) {
    if (!Array.isArray(coins)) throw new SuiGasPoolError("INVALID_COIN_SPEC", "coins must be an array");
    const lockedNorm = new Set();
    for (const id of submissionQuarantines) {
      lockedNorm.add(this._id(id));
      const coin = this._findCoin(id);
      if (coin) coin.needsResync = true;
    }
    this._submissionQuarantines = lockedNorm;
    let resynced = 0;
    for (const c of coins) {
      const rawId = strictStr(c?.coinId ?? c?.coinObjectId, "coinId");
      const normId = this._id(rawId);
      const coin = this._findCoin(rawId);
      if (!coin || coin.leasedByPtb !== null || lockedNorm.has(normId)) continue;
      const version = strictMist(typeof c.version === "string" ? BigInt(c.version) : c.version, `coin ${rawId} version`, 1n);
      if (version < coin.version) continue;
      coin.version = version;
      coin.digest = typeof c.digest === "string" && c.digest ? c.digest : null;
      const bal = c.balanceMist ?? c.balance;
      if (bal !== undefined) coin.balanceMist = strictMist(typeof bal === "string" ? BigInt(bal) : bal, `coin ${rawId} balance`, 0n);
      coin.needsResync = false;
      this._committedOwnedVersions.set(coin.coinId, coin.version);
      resynced++;
    }
    return { resynced, needsResync: this.needsResyncCount() };
  }

  /** Re-sync one owned object's version from chain (clears its quarantine). */
  resyncOwnedObject(objectId, version) {
    const oid = this._id(objectId, "objectId");
    const ver = strictMist(typeof version === "string" ? BigInt(version) : version, "version", 1n);
    this._committedOwnedVersions.set(oid, ver);
    this._quarantinedObjects.delete(oid);
    return { objectId: oid, version: ver };
  }

  needsResyncCoinIds() {
    const ids = [];
    for (const c of this._coins.values()) if (c.needsResync) ids.push(c.coinId);
    return ids;
  }

  needsResyncCount() {
    let n = 0;
    for (const c of this._coins.values()) if (c.needsResync) n++;
    return n;
  }

  /**
   * Release a lease whose outcome is UNKNOWN (expired ambiguous submission): the gas coin and owned objects are
   * quarantined (`needsResync`) until re-read from chain, so a possibly-landed tx can never be equivocated.
   */
  quarantinePtb({ ptbId, env = process.env } = {}) {
    assertSuiDisarmed(env);
    const pid = strictStr(ptbId, "ptbId");
    const lease = this._activeLeases.get(pid);
    if (!lease) return { quarantined: false, ptbId: pid, reason: "UNKNOWN_PTB_LEASE" };
    const coin = this._coins.get(lease.gasCoinId);
    this._activeLeases.delete(pid);
    coin.leasedByPtb = null;
    coin.needsResync = true;
    for (const [oid, ver] of lease.ownedObjects.entries()) {
      this._ownedLocks.delete(oid);
      this._quarantinedObjects.add(oid);
      const prev = this._committedOwnedVersions.get(oid) ?? 1n;
      if (ver > prev) this._committedOwnedVersions.set(oid, ver);
    }
    this._releaseSharedLocks(pid, lease);
    return { quarantined: true, ptbId: pid, gasCoinId: coin.coinId, needsResync: this.needsResyncCount() };
  }

  _releaseSharedLocks(pid, lease) {
    for (const oid of lease.sharedMutable) {
      const holders = this._sharedMutableLocks.get(oid);
      if (holders) {
        holders.delete(pid);
        if (holders.size === 0) this._sharedMutableLocks.delete(oid);
      }
    }
    for (const oid of lease.sharedReadonly) {
      const holders = this._sharedReadonlyLocks.get(oid);
      if (holders) {
        holders.delete(pid);
        if (holders.size === 0) this._sharedReadonlyLocks.delete(oid);
      }
    }
  }

  totalPoolBalanceMist() {
    let total = 0n;
    for (const c of this._coins.values()) total += c.balanceMist;
    return total;
  }

  activeReservedBudgetMist() {
    let total = 0n;
    for (const lease of this._activeLeases.values()) total += lease.requiredGasBudgetMist;
    return total;
  }

  availableCoinCount() {
    let count = 0;
    for (const c of this._coins.values()) {
      if (c.leasedByPtb === null && !c.needsResync && c.balanceMist >= this.minCoinBalanceMist) count++;
    }
    return count;
  }

  activeLeaseCount() {
    return this._activeLeases.size;
  }

  /** `reservePtb`'s verdict on a candidate's object lists, with no lease and no state change (pre-schedule check). */
  checkCandidateObjects({ ownedObjects, sharedObjects } = {}) {
    return checkCandidateObjectSets({ ownedObjects, sharedObjects }, { strict: this._strictIds });
  }

  _peekGasCoin(requiredBudgetMist) {
    const needed = requiredBudgetMist > this.minCoinBalanceMist ? requiredBudgetMist : this.minCoinBalanceMist;
    const n = this._coinOrder.length;
    for (let offset = 0; offset < n; offset++) {
      const idx = (this._rrCursor + offset) % n;
      const coin = this._coins.get(this._coinOrder[idx]);
      if (coin.leasedByPtb === null && !coin.needsResync && coin.balanceMist >= needed) {
        return { coin, nextCursor: (idx + 1) % n };
      }
    }
    return null;
  }

  /**
   * Read-only peek of one real chain gas coin ref (`{ objectId, version, digest }`) for Wave-2 GraphQL simulation.
   * Passing 1 real coin in `gasData.payment` makes `doGasSelection: true` a no-op on Sui mainnet (avoiding multi-coin
   * smashing and phantom `storageRebate`). Returns `null` for synthetic offline fixtures or coins without a digest.
   */
  peekSimulationGasCoin(requiredBudgetMist = this.minCoinBalanceMist) {
    if (this.source === "OFFLINE_FIXTURE") return null;
    const needed = strictMist(requiredBudgetMist, "requiredBudgetMist", 0n, SUI_MAX_GAS_BUDGET_MIST);
    let fallback = null;
    for (const cid of this._coinOrder) {
      const coin = this._coins.get(cid);
      if (!coin || coin.needsResync || typeof coin.digest !== "string" || !coin.digest) continue;
      if (!/^0x[0-9a-fA-F]{1,64}$/.test(coin.coinId)) continue;
      const ref = Object.freeze({ objectId: coin.coinId, version: coin.version.toString(), digest: coin.digest });
      if (coin.leasedByPtb === null && coin.balanceMist >= needed) return ref;
      if (!fallback && coin.balanceMist >= needed) fallback = ref;
    }
    return fallback;
  }

  /**
   * Atomically leases one disjoint owned gas coin and locks owned/shared object versions.
   * Fails closed with ZERO state mutation on equivocation, stale version, shared contention,
   * stale checkpoint, pool exhaustion, or `< 1.00 SUI` (`1_000_000_000n` MIST) gas reserve floor breach.
   */
  reservePtb({
    ptbId,
    requiredGasBudgetMist,
    ownedObjects = [],
    sharedObjects = [],
    nowMs = 1_795_996_800_000,
    checkpointTsMs = null,
    maxCheckpointAgeMs = 2_000,
    allowSharedMutableOverlap = false,
    env = process.env,
  } = {}) {
    assertSuiDisarmed(env);

    const pid = strictStr(ptbId, "ptbId");
    const budget = strictMist(requiredGasBudgetMist, "requiredGasBudgetMist", 1n, SUI_MAX_GAS_BUDGET_MIST);
    const clockMs = strictSafeInt(nowMs, "nowMs", 1);
    const maxAge = strictSafeInt(maxCheckpointAgeMs, "maxCheckpointAgeMs", 0, 60_000);
    const allowOverlap = strictBool(allowSharedMutableOverlap, "allowSharedMutableOverlap");
    // The object lists come from a candidate. A refused id spelling or any other malformed entry (version 0, a
    // non-list, two versions of one object) is a rejected reservation with zero state change, not a throw into the
    // caller, which may already hold leases for earlier candidates or be one lane of a wave.
    const objectSets = parseCandidateObjectSets(ownedObjects, sharedObjects, this._strictIds);
    const parsedOwned = objectSets.owned;
    const parsedShared = objectSets.shared;
    const objectsRefused = objectSets.refused;

    const reasons = [];
    if (objectsRefused) reasons.push(objectsRefused);
    const conflictingObjects = [];
    let equivocationConflict = false;
    let sharedContention = false;
    let reserveFloorBreached = false;

    if (this._activeLeases.has(pid)) {
      reasons.push("DUPLICATE_ACTIVE_PTB_ID");
    }

    if (checkpointTsMs !== null && checkpointTsMs !== undefined) {
      const cpTs = strictSafeInt(checkpointTsMs, "checkpointTsMs", 1);
      if (cpTs > clockMs) reasons.push("SUI_FUTURE_CHECKPOINT_TIMESTAMP");
      else if (clockMs - cpTs > maxAge) reasons.push("SUI_STALE_CHECKPOINT_STATE");
    }

    // Hard 1.00 SUI (1_000_000_000n MIST) minimum pool gas reserve floor guard
    const totalPool = this.totalPoolBalanceMist();
    const committedReserved = this.activeReservedBudgetMist();
    if (totalPool < this.minPoolReserveMist || totalPool - committedReserved - budget < this.minPoolReserveMist) {
      reserveFloorBreached = true;
      reasons.push("SUI_POOL_GAS_RESERVE_BELOW_1_SUI_FLOOR");
    }

    // Owned-object FastPath equivocation & stale version checks
    for (const [oid, ver] of [...parsedOwned.entries()].sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0))) {
      if (this._findCoin(oid)) {
        equivocationConflict = true;
        conflictingObjects.push(oid);
        reasons.push("SUI_GAS_COIN_MANUAL_OWNED_CONFLICT");
        continue;
      }
      if (this._ownedLocks.has(oid)) {
        equivocationConflict = true;
        conflictingObjects.push(oid);
        reasons.push("SUI_OWNED_OBJECT_EQUIVOCATION_CONFLICT");
        continue;
      }
      const committedVer = this._committedOwnedVersions.get(oid);
      if (committedVer !== undefined && ver < committedVer) {
        equivocationConflict = true;
        conflictingObjects.push(oid);
        reasons.push("SUI_OWNED_OBJECT_STALE_VERSION");
        continue;
      }
      if (this._quarantinedObjects.has(oid)) {
        equivocationConflict = true;
        conflictingObjects.push(oid);
        reasons.push("SUI_OWNED_OBJECT_QUARANTINED_NEEDS_RESYNC");
      }
    }

    // Shared-object mutable contention check
    for (const { objectId: oid, mutable: isMut } of parsedShared) {
      const activeMut = this._sharedMutableLocks.get(oid);
      const activeRo = this._sharedReadonlyLocks.get(oid);
      if (!allowOverlap) {
        if (isMut && ((activeMut && activeMut.size > 0) || (activeRo && activeRo.size > 0))) {
          sharedContention = true;
          conflictingObjects.push(oid);
          reasons.push("SUI_SHARED_OBJECT_MUTABLE_CONTENTION");
        } else if (!isMut && activeMut && activeMut.size > 0) {
          sharedContention = true;
          conflictingObjects.push(oid);
          reasons.push("SUI_SHARED_OBJECT_MUTABLE_CONTENTION");
        }
      }
    }

    // Preview available gas coin without mutating cursor or leases yet
    let selection = null;
    if (reasons.length === 0) {
      selection = this._peekGasCoin(budget);
      if (!selection) {
        reasons.push("SUI_GAS_COIN_POOL_EXHAUSTED_OR_UNDERFUNDED");
      }
    }

    if (reasons.length > 0) {
      if (equivocationConflict) this._equivocationBlocksPrevented++;
      if (sharedContention) this._sharedContentionBlocksPrevented++;
      if (reserveFloorBreached) this._reserveFloorBlocksPrevented++;
      const uniqueReasons = [...new Set(reasons)];
      return {
        schema: SCHEMA,
        reserved: false,
        failClosed: true,
        equivocationConflict,
        sharedContention,
        reserveFloorBreached,
        liveArmed: false,
        liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
        status: `REJECTED_${uniqueReasons[0]}`,
        reasons: uniqueReasons,
        ptbId: pid,
        leasedGasCoinId: null,
        leasedGasCoinVersion: null,
        leasedGasCoinBalanceMist: 0n,
        conflictingObjects: [...new Set(conflictingObjects)].sort(),
        activeLeases: this._activeLeases.size,
        availableGasCoins: this.availableCoinCount(),
        totalPoolBalanceMist: totalPool,
        minPoolReserveMist: this.minPoolReserveMist,
      };
    }

    // Commit atomic lease
    const { coin, nextCursor } = selection;
    this._rrCursor = nextCursor;
    coin.leasedByPtb = pid;

    for (const [oid, ver] of parsedOwned.entries()) {
      this._ownedLocks.set(oid, { ptbId: pid, version: ver });
    }
    const mutSet = new Set();
    const roSet = new Set();
    for (const { objectId: oid, mutable: isMut } of parsedShared) {
      if (isMut) {
        mutSet.add(oid);
        if (!this._sharedMutableLocks.has(oid)) this._sharedMutableLocks.set(oid, new Set());
        this._sharedMutableLocks.get(oid).add(pid);
      } else {
        roSet.add(oid);
        if (!this._sharedReadonlyLocks.has(oid)) this._sharedReadonlyLocks.set(oid, new Set());
        this._sharedReadonlyLocks.get(oid).add(pid);
      }
    }

    this._activeLeases.set(pid, {
      ptbId: pid,
      gasCoinId: coin.coinId,
      gasCoinVersion: coin.version,
      requiredGasBudgetMist: budget,
      ownedObjects: parsedOwned,
      sharedMutable: mutSet,
      sharedReadonly: roSet,
      reservedAtMs: clockMs,
    });
    this._totalReservations++;

    return {
      schema: SCHEMA,
      reserved: true,
      failClosed: false,
      equivocationConflict: false,
      sharedContention: false,
      reserveFloorBreached: false,
      liveArmed: false,
      liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
      status: "RESERVED_DISJOINT_PTB",
      reasons: [],
      ptbId: pid,
      leasedGasCoinId: coin.coinId,
      leasedGasCoinVersion: coin.version,
      leasedGasCoinDigest: coin.digest ?? null,
      leasedGasCoinBalanceMist: coin.balanceMist,
      requiredGasBudgetMist: budget,
      lockedOwnedCount: parsedOwned.size,
      lockedSharedMutableCount: mutSet.size,
      lockedSharedReadonlyCount: roSet.size,
      conflictingObjects: [],
      activeLeases: this._activeLeases.size,
      availableGasCoins: this.availableCoinCount(),
      totalPoolBalanceMist: totalPool,
      minPoolReserveMist: this.minPoolReserveMist,
    };
  }

  /**
   * Releases a PTB lease and deducts exact BigInt MIST gas spent. On settlement every new object version comes
   * strictly from the transaction `effects` (Wave 58: never `old + 1`): the gas coin takes its version/digest from
   * `effects.gasObject` (or the mutated list); a coin missing from effects is quarantined (`needsResync`) until
   * re-read from chain. Owned objects missing from effects are quarantined too (their old version becomes a floor).
   */
  releasePtb({
    ptbId,
    gasSpentMist = 0n,
    settled = true,
    bumpedOwnedVersions = null,
    effects = null,
    env = process.env,
  } = {}) {
    assertSuiDisarmed(env);

    const pid = strictStr(ptbId, "ptbId");
    const spent = strictMist(gasSpentMist, "gasSpentMist", 0n, SUI_MAX_GAS_BUDGET_MIST);
    const didSettle = strictBool(settled, "settled");
    const bumped = canonicalVersionMap(bumpedOwnedVersions, "bumpedOwnedVersions", this._strictIds); // before any state changes
    const lease = this._activeLeases.get(pid);
    if (!lease) {
      throw new SuiGasPoolError("UNKNOWN_PTB_LEASE", `ptbId ${pid} has no active lease`);
    }
    const coin = this._coins.get(lease.gasCoinId);
    if (spent > coin.balanceMist) {
      throw new SuiGasPoolError("GAS_SPENT_EXCEEDS_COIN_BALANCE", `gasSpentMist=${spent} > coin.balanceMist=${coin.balanceMist}`);
    }

    this._activeLeases.delete(pid);
    coin.leasedByPtb = null;

    if (didSettle) {
      const mutated = extractMutatedVersionsFromEffects(effects);
      coin.balanceMist -= spent;
      const coinRef = effectsRef(mutated, coin.coinId);
      if (coinRef && coinRef.version > lease.gasCoinVersion) {
        coin.version = coinRef.version;
        coin.digest = coinRef.digest;
        coin.needsResync = false;
        this._committedOwnedVersions.set(coin.coinId, coin.version);
      } else {
        // Version unknown (no effects / coin absent from effects): quarantine until re-read from chain.
        coin.needsResync = true;
      }
      this._totalGasSpentMist += spent;
      for (const [oid, ver] of lease.ownedObjects.entries()) {
        const prevCommitted = this._committedOwnedVersions.get(oid) ?? 1n;
        const ref = effectsRef(mutated, oid);
        let nextVer = null;
        if (ref) {
          nextVer = ref.version;
        } else if (bumped.has(oid)) {
          // Caller-provided versions must themselves come from the effects of the executed transaction.
          const rawB = bumped.get(oid);
          nextVer = strictMist(typeof rawB === "number" && Number.isSafeInteger(rawB) ? BigInt(rawB) : rawB, `bumpedOwnedVersions[${oid}]`, ver + 1n);
        }
        if (nextVer !== null && nextVer > ver) {
          this._committedOwnedVersions.set(oid, nextVer > prevCommitted ? nextVer : prevCommitted);
          this._quarantinedObjects.delete(oid);
        } else {
          // The object was consumed at `ver`; its successor version is unknown -> floor at ver + 1 and quarantine.
          const floor = ver + 1n;
          this._committedOwnedVersions.set(oid, floor > prevCommitted ? floor : prevCommitted);
          this._quarantinedObjects.add(oid);
        }
      }
    }

    for (const oid of lease.ownedObjects.keys()) this._ownedLocks.delete(oid);
    this._releaseSharedLocks(pid, lease);

    return {
      schema: SCHEMA,
      released: true,
      settled: didSettle,
      ptbId: pid,
      gasCoinId: coin.coinId,
      gasSpentMist: didSettle ? spent : 0n,
      newCoinBalanceMist: coin.balanceMist,
      newCoinVersion: coin.version,
      newCoinDigest: coin.digest ?? null,
      coinNeedsResync: coin.needsResync === true,
      activeLeases: this._activeLeases.size,
      availableGasCoins: this.availableCoinCount(),
      totalPoolBalanceMist: this.totalPoolBalanceMist(),
    };
  }

  refillCoin({ coinId, addedMist, effects = null, env = process.env } = {}) {
    assertSuiDisarmed(env);
    const cid = this._id(coinId, "coinId");
    const add = strictMist(addedMist, "addedMist", 1n);
    const coin = this._coins.get(cid);
    if (!coin) throw new SuiGasPoolError("UNKNOWN_GAS_COIN", `unknown gas coinId ${cid}`);
    if (coin.leasedByPtb !== null) throw new SuiGasPoolError("COIN_CURRENTLY_LEASED", `cannot refill leased coin ${cid}`);
    coin.balanceMist += add;
    const ref = effectsRef(extractMutatedVersionsFromEffects(effects), cid);
    if (ref && ref.version > coin.version) {
      coin.version = ref.version;
      coin.digest = ref.digest;
      coin.needsResync = false;
    } else {
      coin.needsResync = true; // refill tx version unknown: re-read from chain before reuse
    }
    this._committedOwnedVersions.set(cid, coin.version);
    return {
      coinId: cid,
      balanceMist: coin.balanceMist,
      version: coin.version,
      totalPoolBalanceMist: this.totalPoolBalanceMist(),
    };
  }

  /** Dry-run concurrent batch scheduler across N=16 isolated gas coins. */
  scheduleConcurrentBatch(ptbs, { nowMs = 1_795_996_800_000, checkpointTsMs = null, maxCheckpointAgeMs = 2_000, env = process.env } = {}) {
    assertSuiDisarmed(env);
    if (!Array.isArray(ptbs)) throw new SuiGasPoolError("INVALID_BATCH", "ptbs must be an array");
    const results = ptbs.map((spec) =>
      this.reservePtb({
        ...spec,
        nowMs: spec.nowMs ?? nowMs,
        checkpointTsMs: spec.checkpointTsMs ?? checkpointTsMs,
        maxCheckpointAgeMs: spec.maxCheckpointAgeMs ?? maxCheckpointAgeMs,
        env,
      }),
    );
    const reservedCount = results.filter((r) => r.reserved).length;
    const distinctCoins = new Set(results.filter((r) => r.reserved).map((r) => r.leasedGasCoinId));
    return {
      schema: SCHEMA,
      liveArmed: false,
      liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
      requestedCount: ptbs.length,
      reservedCount,
      rejectedCount: ptbs.length - reservedCount,
      distinctGasCoinsLeased: distinctCoins.size,
      zeroDoubleSpendVerified: distinctCoins.size === reservedCount,
      throughput: computeConcurrentPtbThroughput({ poolSizeN: this._coins.size, finalityLatencyMs: this.finalityLatencyMs }),
      results,
    };
  }

  poolStatus() {
    const totalCoins = this._coins.size;
    const totalMist = this.totalPoolBalanceMist();
    let lowest = null;
    for (const c of this._coins.values()) {
      if (lowest === null || c.balanceMist < lowest) lowest = c.balanceMist;
    }
    const throughput = computeConcurrentPtbThroughput({
      poolSizeN: totalCoins,
      finalityLatencyMs: this.finalityLatencyMs,
    });
    return {
      schema: SCHEMA,
      liveArmed: false,
      liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
      poolSizeN: totalCoins,
      source: this.source,
      syntheticFixture: this.source === "OFFLINE_FIXTURE",
      coinsNeedingResync: this.needsResyncCount(),
      quarantinedOwnedObjects: this._quarantinedObjects.size,
      availableGasCoins: this.availableCoinCount(),
      activeLeases: this._activeLeases.size,
      finalityLatencyMs: this.finalityLatencyMs,
      singleCoinMaxPtbsPerSec: throughput.singleCoinMaxPtbsPerSec,
      pooledMaxPtbsPerSec: throughput.pooledMaxPtbsPerSec,
      concurrencyMultiplier: totalCoins,
      minCoinBalanceFloorMist: this.minCoinBalanceMist,
      minPoolReserveMist: this.minPoolReserveMist,
      reserveFloorHealthy: totalMist >= this.minPoolReserveMist,
      lowestCoinBalanceMist: lowest ?? 0n,
      totalPoolBalanceMist: totalMist,
      totalGasSpentMist: this._totalGasSpentMist,
      totalReservations: this._totalReservations,
      equivocationBlocksPrevented: this._equivocationBlocksPrevented,
      sharedContentionBlocksPrevented: this._sharedContentionBlocksPrevented,
      reserveFloorBlocksPrevented: this._reserveFloorBlocksPrevented,
    };
  }
}

// -----------------------------------------------------------------------------
// Transaction-effects version extraction (Wave 58: never `old + 1`)
// -----------------------------------------------------------------------------

function effectsVersion(raw, label) {
  const v = typeof raw === "number" && Number.isSafeInteger(raw) ? BigInt(raw) : raw;
  return strictMist(typeof v === "string" ? v.trim() : v, label, 1n);
}

/**
 * Extract `objectId -> { version, digest }` for every object the transaction effects report as mutated/written.
 * Accepts the JSON-RPC effects shape (`gasObject.reference`, `mutated[].reference`), a normalized
 * `{ mutated: [{ objectId, version, digest }] }` list, and the GraphQL shape
 * (`objectChanges.nodes[{ address, outputState { version digest } }]`). Throws on malformed refs.
 */
export function extractMutatedVersionsFromEffects(effects) {
  const out = new Map();
  if (!effects || typeof effects !== "object") return out;
  const put = (ref, label) => {
    if (!ref || typeof ref !== "object") return;
    const oid = ref.objectId ?? ref.object_id ?? ref.address;
    if (typeof oid !== "string" || !oid) return;
    const version = effectsVersion(ref.version ?? ref.outputState?.version, `${label}.version`);
    const digest = ref.digest ?? ref.outputState?.digest ?? null;
    out.set(oid.toLowerCase(), { version, digest: typeof digest === "string" ? digest : null });
  };
  if (effects.gasObject) put(effects.gasObject.reference ?? effects.gasObject, "effects.gasObject");
  for (const key of ["mutated", "created", "unwrapped"]) {
    if (!Array.isArray(effects[key])) continue;
    effects[key].forEach((row, i) => put(row?.reference ?? row, `effects.${key}[${i}]`));
  }
  const nodes = effects.objectChanges?.nodes;
  if (Array.isArray(nodes)) {
    nodes.forEach((row, i) => {
      if (row?.outputState) put({ address: row.address, outputState: row.outputState }, `effects.objectChanges[${i}]`);
    });
  }
  return out;
}

// -----------------------------------------------------------------------------
// Deterministic Self-Check Suite (called by deploy/soak_all_bots.mjs)
// -----------------------------------------------------------------------------

export function runSelfCheck(env = { SUI_MEV_LIVE_ARMED: "0" }) {
  const checks = [];
  const add = (id, ok, detail) => checks.push({ id, ok: ok === true, detail });

  // 1. N=16 concurrent dry-run PTB scheduling (40.00 PTBs/s @ 400 ms, zero double-spend)
  const pool = new SuiGasCoinPoolN16({ offlineFixture: true, env });
  const batchSpecs = Array.from({ length: 16 }, (_, i) => ({
    ptbId: `ptb_concurrent_${String(i).padStart(2, "0")}`,
    requiredGasBudgetMist: 25_000_000n,
    ownedObjects: [[`sui_owned_vault_${i}`, 10n]],
    sharedObjects: [[`sui_shared_pool_${i}`, 100n, true]],
  }));
  const batch = pool.scheduleConcurrentBatch(batchSpecs, {
    nowMs: 1_795_996_800_000,
    checkpointTsMs: 1_795_996_799_850,
    env,
  });
  add(
    "n16_concurrent_40ptbs_zero_double_spend",
    batch.reservedCount === 16 && batch.distinctGasCoinsLeased === 16 && batch.zeroDoubleSpendVerified && batch.throughput.pooledMaxPtbsPerSec === "40.00",
    `reserved=${batch.reservedCount}/16 distinct=${batch.distinctGasCoinsLeased} rate=${batch.throughput.pooledMaxPtbsPerSec}/s`,
  );

  // 2. 17th concurrent PTB fails closed when all 16 gas coins are leased
  const seventeenth = pool.reservePtb({
    ptbId: "ptb_overflow_17",
    requiredGasBudgetMist: 25_000_000n,
    env,
  });
  add(
    "pool_exhaustion_fails_closed",
    !seventeenth.reserved && seventeenth.reasons.includes("SUI_GAS_COIN_POOL_EXHAUSTED_OR_UNDERFUNDED"),
    `status=${seventeenth.status}`,
  );

  // 3. Release one coin, then verify owned-object equivocation collision is blocked
  const rel0 = pool.releasePtb({ ptbId: "ptb_concurrent_00", gasSpentMist: 4_200_000n, settled: true, env });
  const equiv = pool.reservePtb({
    ptbId: "ptb_equivocation_probe",
    requiredGasBudgetMist: 25_000_000n,
    ownedObjects: [["sui_owned_vault_1", 10n]], // still locked by ptb_concurrent_01!
    env,
  });
  add(
    "owned_object_equivocation_blocked",
    rel0.released && !equiv.reserved && equiv.equivocationConflict && equiv.reasons.includes("SUI_OWNED_OBJECT_EQUIVOCATION_CONFLICT"),
    `status=${equiv.status}`,
  );

  // 4. Stale version reuse after release is blocked
  const staleVer = pool.reservePtb({
    ptbId: "ptb_stale_version_probe",
    requiredGasBudgetMist: 25_000_000n,
    ownedObjects: [["sui_owned_vault_0", 10n]], // committed version is now 11n!
    env,
  });
  add(
    "stale_owned_version_blocked",
    !staleVer.reserved && staleVer.equivocationConflict && staleVer.reasons.includes("SUI_OWNED_OBJECT_STALE_VERSION"),
    `status=${staleVer.status}`,
  );

  // 5. 1.00 SUI (1_000_000_000n MIST) minimum pool gas reserve floor guard
  const lowPool = new SuiGasCoinPoolN16({
    offlineFixture: true,
    coinCount: 4,
    balancePerCoinMist: 200_000_000n, // 0.80 SUI total < 1.00 SUI floor
    minCoinBalanceMist: 50_000_000n,
    env,
  });
  const lowRes = lowPool.reservePtb({ ptbId: "ptb_below_1sui_floor", requiredGasBudgetMist: 50_000_000n, env });
  add(
    "one_sui_pool_reserve_floor_enforced",
    !lowRes.reserved && lowRes.reserveFloorBreached && lowRes.reasons.includes("SUI_POOL_GAS_RESERVE_BELOW_1_SUI_FLOOR"),
    `totalMist=${lowRes.totalPoolBalanceMist} status=${lowRes.status}`,
  );

  // 5b. Wave 58: a configured sender never gets invented `sui_gas_coin_NN` ids; versions come only from effects
  let fakeIdsRefused = false;
  try {
    new SuiGasCoinPoolN16({ sender: "0xabc", offlineFixture: true, env });
  } catch (err) {
    fakeIdsRefused = err instanceof SuiGasPoolError && err.code === "LIVE_GAS_COINS_REQUIRED";
  }
  const fxPool = new SuiGasCoinPoolN16({ coins: [{ coinId: "0xc01", version: 41n, digest: "D41", balanceMist: 2_000_000_000n }], env });
  fxPool.reservePtb({ ptbId: "ptb_effects_probe", requiredGasBudgetMist: 25_000_000n, env });
  const fxRel = fxPool.releasePtb({
    ptbId: "ptb_effects_probe",
    gasSpentMist: 1_000_000n,
    settled: true,
    effects: { gasObject: { reference: { objectId: "0xc01", version: "57", digest: "D57" } } },
    env,
  });
  add(
    "live_coins_and_effects_versions",
    fakeIdsRefused && fxRel.newCoinVersion === 57n && fxRel.newCoinDigest === "D57" && !fxRel.coinNeedsResync,
    `fakeIdsRefused=${fakeIdsRefused} newVersion=${fxRel.newCoinVersion}`,
  );

  // 6. Disarmed guard enforced
  let armedRejected = false;
  try {
    new SuiGasCoinPoolN16({ env: { SUI_MEV_LIVE_ARMED: "1" } });
  } catch (err) {
    armedRejected = err instanceof SuiLiveArmViolationError;
  }
  add("disarmed_guard_enforced", armedRejected, armedRejected ? "refused SUI_MEV_LIVE_ARMED=1" : "did not refuse");

  const passed = checks.filter((c) => c.ok).length;
  const failed = checks.length - passed;
  const status = pool.poolStatus();
  return {
    schema: SCHEMA,
    ok: failed === 0,
    live_armed: false,
    live_broadcast_capable: LIVE_BROADCAST_CAPABLE,
    checks_total: checks.length,
    checks_passed: passed,
    checks_failed: failed,
    pool_size_n: status.poolSizeN,
    pooled_max_ptbs_per_sec: status.pooledMaxPtbsPerSec,
    min_pool_reserve_mist: status.minPoolReserveMist.toString(),
    checks,
  };
}

function isDirectRun() {
  try {
    return Boolean(process.argv[1]) && import.meta.url === pathToFileURL(fs.realpathSync(process.argv[1])).href;
  } catch {
    return false;
  }
}

if (isDirectRun()) {
  const args = new Set(process.argv.slice(2));
  if (args.has("--self-check")) {
    const res = runSelfCheck(process.env);
    process.stdout.write(`${JSON.stringify(res, (_k, v) => (typeof v === "bigint" ? v.toString() : v), 2)}\n`);
    process.exitCode = res.ok ? 0 : 1;
  } else {
    process.stderr.write(`usage: node ${path.basename(fileURLToPath(import.meta.url))} --self-check [--json]\n`);
    process.exitCode = 2;
  }
}
