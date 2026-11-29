/**
 * APEX Wave 27 — PR 8: Multi-Chain Route Cache, Selective Invalidation, Priority Fairness,
 * Fee-Adjusted Cycle Pre-Screen & Bounded Liquidity-Aware Beam Search Engine (Pure Lane A).
 *
 * Cross-chain zero-dependency Node 22 ESM core reusable across Sui, Uniswap V4 / Fluid,
 * HyperCore / HyperEVM, and Curve StableSwap-NG / PSM fleets.
 *
 * Security & Correctness Invariants:
 *   - ZERO external runtime dependencies (Node 22 `node:crypto` built-in ONLY).
 *   - ZERO network I/O, ZERO disk writes, ZERO signing, ZERO transaction broadcasting
 *     (`LIVE_BROADCAST_CAPABLE === false`).
 *   - Exact `BigInt` money, fee, slippage, and cycle-multiplier math (no float rounding on amounts).
 *   - Fail-closed validation on malformed hashes, duplicate conflicting dependencies, non-monotonic
 *     clocks, duplicate pool IDs, and invalid bounds.
 *
 * Clean-room design note: all algorithms (bounded decode LRU, content-keyed exact hop-quote LRU,
 * deterministic-failure skip, selective dependency invalidation, fairness-rotating indexed heap,
 * fee-adjusted cycle pre-screen, bounded beam search, worker env secret stripping, monotonic
 * latest-event latency separation) are written clean-room for APEX multi-chain bots.
 */

import crypto from "node:crypto";

// -----------------------------------------------------------------------------
// Constants
// -----------------------------------------------------------------------------

export const LIVE_BROADCAST_CAPABLE = false;
export const BPS = 10_000n;
export const FEE_PPM = 1_000_000n;
export const FEE_1E10 = 10_000_000_000n;
export const WAD = 10n ** 18n;

export const DECODE_CACHE_MAX_ENTRIES = 4_096;
export const DECODE_CACHE_MAX_ESTIMATED_BYTES = 96 * 1024 * 1024; // 96 MiB
export const DECODE_CACHE_MIN_WEIGHT = 4_096;
export const DECODE_CACHE_WEIGHT_MULTIPLIER = 12;

export const EXACT_HOP_QUOTE_CACHE_MAX_ENTRIES = 50_000;
export const DETERMINISTIC_FAILURE_CACHE_MAX_ENTRIES = 50_000;
export const ROUTE_PRIORITY_QUEUE_MAX_SIZE = 100_000;

export const BEAM_WIDTH_MIN = 1;
export const BEAM_WIDTH_MAX = 16;
export const BEAM_WIDTH_DEFAULT = 4;
export const BEAM_DEFAULT_SLIPPAGE_BPS = 2n;
export const BEAM_MAX_HOPS = 8;

export const CYCLE_PRESCREEN_MIN_HOPS = 2;
export const CYCLE_PRESCREEN_MAX_HOPS = 4;

const HEX64_RE = /^(?:0x)?[0-9a-f]{64}$/i;
const SUI_BASE58_DIGEST_RE = /^[1-9A-HJ-NP-Za-km-z]{32,44}$/;
const DIGEST_B64URL_RE = /^[A-Za-z0-9_-]{43}$/;
const INT_STRING_RE = /^-?\d{1,78}$/;

// -----------------------------------------------------------------------------
// Strict validation & hashing helpers
// -----------------------------------------------------------------------------

function assertPositiveSafeInteger(value, label) {
  if (!Number.isSafeInteger(value) || value < 1) {
    throw new RangeError(`${label} must be a positive safe integer`);
  }
  return value;
}

function assertNonEmptyString(value, label, max = 256) {
  if (typeof value !== "string" || value.length === 0 || value.length > max) {
    throw new TypeError(`${label} must be a non-empty string (<= ${max} chars)`);
  }
  return value;
}

/**
 * Strict integer conversion to `BigInt`. Rejects booleans, floats, NaN/Inf, hex strings,
 * scientific notation, and out-of-range values fail-closed.
 */
export function toStrictBigInt(value, label = "value", { min = null, max = null } = {}) {
  let out;
  if (typeof value === "bigint") {
    out = value;
  } else if (typeof value === "number") {
    if (!Number.isSafeInteger(value)) {
      throw new RangeError(`${label} must be a safe integer`);
    }
    out = BigInt(value);
  } else if (typeof value === "string" && INT_STRING_RE.test(value.trim())) {
    out = BigInt(value.trim());
  } else {
    throw new TypeError(`${label} must be a BigInt, safe integer, or base-10 integer string`);
  }
  if (min !== null && out < min) {
    throw new RangeError(`${label} (${out}) must be >= ${min}`);
  }
  if (max !== null && out > max) {
    throw new RangeError(`${label} (${out}) must be <= ${max}`);
  }
  return out;
}

function sha256Hex(text) {
  return crypto.createHash("sha256").update(text).digest("hex");
}

function sha256Base64Url(text) {
  return crypto.createHash("sha256").update(text).digest("base64url");
}

function isThenable(value) {
  return (
    value !== null &&
    (typeof value === "object" || typeof value === "function") &&
    typeof value.then === "function"
  );
}

function rate(hits, misses) {
  const total = hits + misses;
  return total === 0 ? 0 : hits / total;
}

function cmpAsc(x, y) {
  return x < y ? -1 : x > y ? 1 : 0;
}

function cmpDesc(x, y) {
  return x > y ? -1 : x < y ? 1 : 0;
}

// -----------------------------------------------------------------------------
// 1. BoundedDecodeCache (4096 entries / 96 MiB dual-bounded LRU)
// -----------------------------------------------------------------------------

/**
 * Bounded LRU cache for deterministic state/account/ABI buffer decodes.
 *
 * Keyed on immutable `Uint8Array` / `Buffer` object identity + decoder key string so
 * repeated reads of the same pool state buffer pay decode cost only once. Evicts oldest
 * entries whenever entry count exceeds `maxEntries` (default 4096) OR estimated memory
 * weight exceeds `maxEstimatedBytes` (default 96 MiB), using conservative weight
 * `max(4096, byteLength * 12)`.
 */
export class BoundedDecodeCache {
  #entries = new Map();
  #estimatedBytes = 0;
  #hits = 0;
  #misses = 0;
  #evictions = 0;
  #oversizedSkips = 0;
  #maxEntries;
  #maxEstimatedBytes;

  constructor({
    maxEntries = DECODE_CACHE_MAX_ENTRIES,
    maxEstimatedBytes = DECODE_CACHE_MAX_ESTIMATED_BYTES,
  } = {}) {
    this.#maxEntries = assertPositiveSafeInteger(maxEntries, "maxEntries");
    this.#maxEstimatedBytes = assertPositiveSafeInteger(maxEstimatedBytes, "maxEstimatedBytes");
  }

  static weightOf(data) {
    if (!(data instanceof Uint8Array)) {
      throw new TypeError("decode cache buffer must be a Buffer / Uint8Array");
    }
    return Math.max(
      DECODE_CACHE_MIN_WEIGHT,
      data.byteLength * DECODE_CACHE_WEIGHT_MULTIPLIER,
    );
  }

  /** Returns the cached decode for `(data, key)` or computes once via `decoder()` and caches it. */
  decode(data, key, decoder) {
    if (!(data instanceof Uint8Array)) {
      throw new TypeError("decode cache key must be a Buffer / Uint8Array");
    }
    assertNonEmptyString(key, "decoder key", 128);
    if (typeof decoder !== "function") {
      throw new TypeError("decoder must be a function");
    }

    let entry = this.#entries.get(data);
    if (entry && entry.values.has(key)) {
      this.#hits += 1;
      this.#touch(data, entry);
      return entry.values.get(key);
    }

    this.#misses += 1;
    const value = decoder();
    if (isThenable(value)) {
      throw new TypeError("BoundedDecodeCache.decode requires a synchronous decoder()");
    }

    entry = this.#entries.get(data);
    if (entry) {
      this.#touch(data, entry);
      entry.values.set(key, value);
      return value;
    }

    const weight = BoundedDecodeCache.weightOf(data);
    if (weight > this.#maxEstimatedBytes) {
      // Single buffer exceeds entire byte budget: skip storing so warm cache entries are not thrashed.
      this.#oversizedSkips += 1;
      return value;
    }

    entry = { values: new Map([[key, value]]), weight };
    this.#entries.set(data, entry);
    this.#estimatedBytes += weight;
    this.#evict();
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
      hitRate: rate(this.#hits, this.#misses),
      maxEntries: this.#maxEntries,
      maxEstimatedBytes: this.#maxEstimatedBytes,
    };
  }

  #touch(data, entry) {
    this.#entries.delete(data);
    this.#entries.set(data, entry);
  }

  #evict() {
    while (
      this.#entries.size > this.#maxEntries ||
      this.#estimatedBytes > this.#maxEstimatedBytes
    ) {
      const oldest = this.#entries.entries().next().value;
      if (!oldest) break;
      this.#entries.delete(oldest[0]);
      this.#estimatedBytes -= oldest[1].weight;
      this.#evictions += 1;
    }
  }
}

// -----------------------------------------------------------------------------
// 2. Dependency Content Versions & ExactHopQuoteCache (50k LRU, 43-char digest)
// -----------------------------------------------------------------------------

function extractDependencyId(dep) {
  if (typeof dep === "string") return dep;
  if (!dep || typeof dep !== "object") return null;
  for (const candidate of [dep.address, dep.objectId, dep.poolId, dep.id]) {
    if (typeof candidate === "string" && candidate.length > 0) return candidate;
  }
  return null;
}

function normalizeContentDigest(dep, id) {
  if (dep.dataSha256 !== undefined) {
    if (typeof dep.dataSha256 !== "string" || !HEX64_RE.test(dep.dataSha256)) {
      throw new TypeError(`dependency ${id.slice(0, 16)} dataSha256 must be a 64-hex string`);
    }
    return dep.dataSha256.replace(/^0x/i, "").toLowerCase();
  }
  const raw = dep.digest ?? dep.objectDigest ?? dep.contentHash ?? dep.stateHash;
  if (typeof raw !== "string" || raw.length === 0) {
    throw new TypeError(
      `dependency ${id.slice(0, 16)} requires dataSha256, digest, objectDigest, contentHash, or stateHash`,
    );
  }
  if (HEX64_RE.test(raw)) {
    return raw.replace(/^0x/i, "").toLowerCase();
  }
  if (SUI_BASE58_DIGEST_RE.test(raw) || DIGEST_B64URL_RE.test(raw)) {
    return raw;
  }
  throw new TypeError(
    `dependency ${id.slice(0, 16)} has invalid content digest format (expected 64-hex, Sui Base58, or 43-char base64url)`,
  );
}

function normalizeDependency(dep) {
  if (!dep || typeof dep !== "object") {
    throw new TypeError("dependency must be an object with identifier and content digest");
  }
  const id = assertNonEmptyString(extractDependencyId(dep), "dependency id", 160);
  const missing = dep.missing === true || (dep.missingAt !== undefined && dep.missingAt !== null);
  const contentHash = missing ? null : normalizeContentDigest(dep, id);
  const rawOwner = dep.owner ?? dep.programId ?? dep.protocol ?? null;
  const owner = typeof rawOwner === "string" && rawOwner.length > 0 ? rawOwner : null;
  // Slot / blockNumber / checkpoint / updatedAt / timestampMs are DELIBERATELY excluded:
  // block/slot/checkpoint-only refreshes of identical content preserve exact cache hits.
  return [id, owner, contentHash, missing];
}

/** Sorted, deduplicated, block/slot/checkpoint-free canonical representation of dependencies. */
export function canonicalDependencyVersion(dependencies) {
  if (!Array.isArray(dependencies)) {
    throw new TypeError("dependencies must be an array");
  }
  const byId = new Map();
  for (const dep of dependencies) {
    const row = normalizeDependency(dep);
    const prior = byId.get(row[0]);
    if (prior) {
      if (JSON.stringify(prior) !== JSON.stringify(row)) {
        throw new RangeError(`conflicting duplicate dependency ${row[0].slice(0, 16)}`);
      }
      continue;
    }
    byId.set(row[0], row);
  }
  return [...byId.values()].sort((a, b) => cmpAsc(a[0], b[0]));
}

/**
 * Stable 64-hex SHA-256 digest of dependency CONTENT (id, owner, content digest, missing flag).
 * Ignores slot/block/checkpoint/wall-clock fields so metadata-only refreshes keep the same digest.
 */
export function canonicalDependencyContentDigest(dependencies) {
  return sha256Hex(JSON.stringify(["apex.mc_dep_content.v1", canonicalDependencyVersion(dependencies)]));
}

function deriveHopQuoteIdentity({ hopId, direction, amountIn, dependencies, freshnessState }) {
  assertNonEmptyString(hopId, "hopId", 256);
  assertNonEmptyString(direction, "direction", 64);
  assertNonEmptyString(freshnessState, "freshnessState", 64);
  const amount = toStrictBigInt(amountIn, "amountIn", { min: 1n });
  const deps = canonicalDependencyVersion(dependencies);
  const amountText = amount.toString();
  const key = sha256Base64Url(
    JSON.stringify(["apex.mc_exact_hop_quote.v1", hopId, direction, amountText, deps, freshnessState]),
  );
  const lane = JSON.stringify([hopId, direction, amountText]);
  return { key, lane };
}

/** Compact 43-char base64url SHA-256 cache key for one exact hop quote. */
export function exactHopQuoteKey(descriptor) {
  return deriveHopQuoteIdentity(descriptor).key;
}

export function isCompactHopQuoteKey(key) {
  return typeof key === "string" && DIGEST_B64URL_RE.test(key);
}

/**
 * 50,000-entry dependency-versioned LRU cache for exact protocol hop quotes.
 *
 * Key = 43-char base64url SHA-256 digest of `(hopId, direction, amountIn, sortedDepHashes, freshnessState)`:
 *   - Slot / block / checkpoint-only refreshes with identical dependency content PRESERVE hits.
 *   - Any dependency content hash, owner, missing-state, or freshness-state change produces a new
 *     digest key (immediate invalidation) and purges the superseded entry for that lane.
 *
 * Contract: use one `ExactHopQuoteCache` per consistent view of chain state (e.g. per worker).
 */
export class ExactHopQuoteCache {
  #lru = new Map(); // key -> { value, lane }
  #latestKeyByLane = new Map(); // lane -> key
  #maxEntries;
  #hits = 0;
  #misses = 0;
  #evictions = 0;
  #supersededPurged = 0;

  constructor({ maxEntries = EXACT_HOP_QUOTE_CACHE_MAX_ENTRIES } = {}) {
    this.#maxEntries = assertPositiveSafeInteger(maxEntries, "maxEntries");
  }

  get size() {
    return this.#lru.size;
  }

  keyFor(descriptor) {
    return deriveHopQuoteIdentity(descriptor).key;
  }

  /** @returns {{ hit: boolean, value: unknown, key: string }} */
  get(descriptor) {
    const { key } = deriveHopQuoteIdentity(descriptor);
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
    if (value === undefined) {
      throw new TypeError("ExactHopQuoteCache cannot store `undefined` (use null for no quote)");
    }
    const { key, lane } = deriveHopQuoteIdentity(descriptor);
    const previousKey = this.#latestKeyByLane.get(lane);
    if (previousKey !== undefined && previousKey !== key && this.#lru.delete(previousKey)) {
      this.#supersededPurged += 1;
    }
    this.#latestKeyByLane.set(lane, key);
    this.#lru.delete(key);
    this.#lru.set(key, { value, lane });
    while (this.#lru.size > this.#maxEntries) {
      const oldest = this.#lru.entries().next().value;
      if (!oldest) break;
      this.#lru.delete(oldest[0]);
      if (this.#latestKeyByLane.get(oldest[1].lane) === oldest[0]) {
        this.#latestKeyByLane.delete(oldest[1].lane);
      }
      this.#evictions += 1;
    }
    return key;
  }

  /** Synchronous get-or-compute. A throwing `compute()` caches nothing. */
  getOrCompute(descriptor, compute) {
    if (typeof compute !== "function") throw new TypeError("compute must be a function");
    const cached = this.get(descriptor);
    if (cached.hit) return cached;
    const value = compute();
    if (isThenable(value)) {
      throw new TypeError("ExactHopQuoteCache.getOrCompute requires a synchronous compute()");
    }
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
      hitRate: rate(this.#hits, this.#misses),
    };
  }
}

// -----------------------------------------------------------------------------
// 3. DeterministicFailureCache + shouldSkipDeterministicFailure
// -----------------------------------------------------------------------------

/** Skip a cached deterministic failure ONLY when the dependency content version is unchanged. */
export function shouldSkipDeterministicFailure(cachedVersion, currentVersion) {
  return (
    typeof cachedVersion === "string" &&
    cachedVersion.length > 0 &&
    typeof currentVersion === "string" &&
    cachedVersion === currentVersion
  );
}

/** Transient / transport / freshness errors must NEVER be cached as deterministic failures. */
export const NON_DETERMINISTIC_FAILURE_RE =
  /(stale|fresh|time[_ -]?out|timed[_ -]?out|rpc|network|hydrat|rate[_ -]?limit|http|abort|unavailable|retry|congest)/i;

export class DeterministicFailureCache {
  #entries = new Map(); // routeId -> contentVersion
  #maxEntries;
  #skips = 0;
  #requotes = 0;
  #versionChanges = 0;
  #refusedNonDeterministic = 0;
  #evictions = 0;

  constructor({ maxEntries = DETERMINISTIC_FAILURE_CACHE_MAX_ENTRIES } = {}) {
    this.#maxEntries = assertPositiveSafeInteger(maxEntries, "maxEntries");
  }

  get size() {
    return this.#entries.size;
  }

  /** @returns {boolean} true if recorded as deterministic; false if refused as transient. */
  record(routeId, contentVersion, { reason = "" } = {}) {
    assertNonEmptyString(routeId, "routeId", 256);
    assertNonEmptyString(contentVersion, "contentVersion", 256);
    if (NON_DETERMINISTIC_FAILURE_RE.test(String(reason))) {
      this.#refusedNonDeterministic += 1;
      this.#entries.delete(routeId);
      return false;
    }
    this.#entries.delete(routeId);
    this.#entries.set(routeId, contentVersion);
    while (this.#entries.size > this.#maxEntries) {
      const oldest = this.#entries.keys().next().value;
      this.#entries.delete(oldest);
      this.#evictions += 1;
    }
    return true;
  }

  /** Returns true ONLY while the route's dependency content version matches the recorded failure. */
  shouldSkip(routeId, currentContentVersion) {
    const cached = this.#entries.get(routeId);
    if (cached === undefined) {
      this.#requotes += 1;
      return false;
    }
    if (shouldSkipDeterministicFailure(cached, currentContentVersion)) {
      this.#skips += 1;
      return true;
    }
    this.#entries.delete(routeId);
    this.#versionChanges += 1;
    this.#requotes += 1;
    return false;
  }

  forget(routeId) {
    return this.#entries.delete(routeId);
  }

  clear() {
    this.#entries.clear();
  }

  stats() {
    return {
      entries: this.#entries.size,
      maxEntries: this.#maxEntries,
      skips: this.#skips,
      requotes: this.#requotes,
      versionChanges: this.#versionChanges,
      refusedNonDeterministic: this.#refusedNonDeterministic,
      evictions: this.#evictions,
    };
  }
}

// -----------------------------------------------------------------------------
// 4. Selective Dependency Invalidation (RouteDependencyIndex + hasRelevantDependencyUpdate)
// -----------------------------------------------------------------------------

function toDependencyIdList(input) {
  if (input == null) return [];
  if (typeof input === "string") return input.length > 0 ? [input] : [];
  if (typeof input === "object" && typeof input[Symbol.iterator] === "function") {
    const out = [];
    for (const item of input) {
      const id = extractDependencyId(item);
      if (id !== null && id.length > 0) out.push(id);
    }
    return out;
  }
  const id = extractDependencyId(input);
  return id ? [id] : [];
}

/**
 * Returns true ONLY if at least one updated dependency ID (address / PoolId / objectId / tickBitmap)
 * intersects the route's dependency set. A bare string is always ONE ID, never iterated by char.
 */
export function hasRelevantDependencyUpdate(dependencies, updates) {
  if (updates == null || dependencies == null) return false;
  const changed = new Set(toDependencyIdList(updates));
  if (changed.size === 0) return false;
  const routeDeps = toDependencyIdList(dependencies);
  for (const depId of routeDeps) {
    if (changed.has(depId)) return true;
  }
  return false;
}

/**
 * Reverse dependency index (`dependencyId -> Set<routeId>`) enabling O(affected routes)
 * selective invalidation on pool, tick-bitmap, or Sui object updates.
 */
export class RouteDependencyIndex {
  #depsByRoute = new Map(); // routeId -> Set<depId>
  #routesByDep = new Map(); // depId -> Set<routeId>

  get size() {
    return this.#depsByRoute.size;
  }

  get dependencyCount() {
    return this.#routesByDep.size;
  }

  register(routeId, dependencies) {
    assertNonEmptyString(routeId, "routeId", 256);
    this.unregister(routeId);
    const depIds = new Set();
    const rawList =
      typeof dependencies === "string"
        ? [dependencies]
        : dependencies != null && typeof dependencies[Symbol.iterator] === "function"
          ? dependencies
          : [];
    for (const dep of rawList) {
      const id = extractDependencyId(dep);
      if (id === null || id.length === 0) {
        throw new TypeError("route dependency must be a non-empty id string or { address | objectId | poolId | id }");
      }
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

  /** @returns {Set<string>} routeIds affected by at least one updated dependency ID. */
  routesAffectedBy(updatedDependencies) {
    const affected = new Set();
    if (updatedDependencies == null) return affected;
    for (const id of toDependencyIdList(updatedDependencies)) {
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

// -----------------------------------------------------------------------------
// 5. RoutePriorityQueue (O(log N) Indexed Binary Heap) + compareRoutePriority
// -----------------------------------------------------------------------------

function rankNumber(value, fallback) {
  if (typeof value === "bigint") return value;
  if (typeof value === "number" && Number.isFinite(value)) return value;
  return fallback;
}

function priorityItemId(item) {
  const id = item?.route?.id ?? item?.id;
  return assertNonEmptyString(id, "route id", 256);
}

/**
 * Total, NaN-safe route priority comparator (negative => `a` is served first):
 *   1. `hydration` descending (fully hydrated routes first)
 *   2. `executable` descending (executable routes first)
 *   3. `lastServed` ascending (fairness rotation — least recently served first)
 *   4. `liquidity` descending (deeper bottleneck liquidity first)
 *   5. `effectiveSpot` (fallback `spot`) descending (stronger effective spot ratio first)
 *   6. `receivedAt` (fallback `time?.receivedAt`) ascending (FIFO tie-break)
 *   7. `id` ascending (deterministic tie-break)
 */
export function compareRoutePriority(a, b) {
  const spotOf = (r) => rankNumber(r?.effectiveSpot, rankNumber(r?.spot, Number.NEGATIVE_INFINITY));
  const timeOf = (r) => rankNumber(r?.receivedAt ?? r?.time?.receivedAt, 0);
  const idOf = (r) => String(r?.route?.id ?? r?.id ?? "");
  return (
    cmpDesc(rankNumber(a?.hydration, 0), rankNumber(b?.hydration, 0)) ||
    cmpDesc(a?.executable ? 1 : 0, b?.executable ? 1 : 0) ||
    cmpAsc(rankNumber(a?.lastServed, 0), rankNumber(b?.lastServed, 0)) ||
    cmpDesc(rankNumber(a?.liquidity, 0), rankNumber(b?.liquidity, 0)) ||
    cmpDesc(spotOf(a), spotOf(b)) ||
    cmpAsc(timeOf(a), timeOf(b)) ||
    cmpAsc(idOf(a), idOf(b))
  );
}

/**
 * Bounded O(log N) indexed binary heap with unique route-ID ownership and in-place repair.
 */
export class RoutePriorityQueue {
  #heap = [];
  #positions = new Map(); // id -> index
  #compare;
  #maxSize;
  #rejectedFull = 0;

  constructor({ compare = compareRoutePriority, maxSize = ROUTE_PRIORITY_QUEUE_MAX_SIZE } = {}) {
    if (typeof compare !== "function") throw new TypeError("compare must be a function");
    this.#compare = compare;
    this.#maxSize = assertPositiveSafeInteger(maxSize, "maxSize");
  }

  get size() {
    return this.#heap.length;
  }

  get rejectedFull() {
    return this.#rejectedFull;
  }

  has(id) {
    return this.#positions.has(id);
  }

  get(id) {
    const idx = this.#positions.get(id);
    return idx === undefined ? undefined : this.#heap[idx];
  }

  peek() {
    return this.#heap[0];
  }

  /** Insert or update priority in-place in O(log N). Fails closed (returns false) when full. */
  set(item) {
    const id = priorityItemId(item);
    const existing = this.#positions.get(id);
    if (existing === undefined) {
      if (this.#heap.length >= this.#maxSize) {
        this.#rejectedFull += 1;
        return false;
      }
      const index = this.#heap.length;
      this.#heap.push(item);
      this.#positions.set(id, index);
      this.#bubbleUp(index);
      return true;
    }
    this.#heap[existing] = item;
    this.#repair(existing);
    return true;
  }

  delete(id) {
    const index = this.#positions.get(id);
    if (index === undefined) return false;
    this.#removeAt(index);
    return true;
  }

  pop() {
    if (this.#heap.length === 0) return undefined;
    const first = this.#heap[0];
    this.#removeAt(0);
    return first;
  }

  clear() {
    this.#heap.length = 0;
    this.#positions.clear();
  }

  #repair(index) {
    if (index > 0 && this.#compare(this.#heap[index], this.#heap[(index - 1) >> 1]) < 0) {
      this.#bubbleUp(index);
    } else {
      this.#bubbleDown(index);
    }
  }

  #bubbleUp(start) {
    let index = start;
    while (index > 0) {
      const parent = (index - 1) >> 1;
      if (this.#compare(this.#heap[index], this.#heap[parent]) >= 0) break;
      this.#swap(index, parent);
      index = parent;
    }
  }

  #bubbleDown(start) {
    let index = start;
    for (;;) {
      const left = index * 2 + 1;
      const right = left + 1;
      let best = index;
      if (left < this.#heap.length && this.#compare(this.#heap[left], this.#heap[best]) < 0) best = left;
      if (right < this.#heap.length && this.#compare(this.#heap[right], this.#heap[best]) < 0) best = right;
      if (best === index) return;
      this.#swap(index, best);
      index = best;
    }
  }

  #swap(i, j) {
    const a = this.#heap[i];
    const b = this.#heap[j];
    this.#heap[i] = b;
    this.#heap[j] = a;
    this.#positions.set(priorityItemId(b), i);
    this.#positions.set(priorityItemId(a), j);
  }

  #removeAt(index) {
    const removed = this.#heap[index];
    const last = this.#heap.pop();
    this.#positions.delete(priorityItemId(removed));
    if (index < this.#heap.length) {
      this.#heap[index] = last;
      this.#positions.set(priorityItemId(last), index);
      this.#repair(index);
    }
  }
}

// -----------------------------------------------------------------------------
// 6. Fee-Adjusted 2-4 Hop Cycle Pre-Screen (Exact BigInt Rational Arithmetic)
// -----------------------------------------------------------------------------

function extractHopSpotFraction(hop, index) {
  if (hop.spotNumerator !== undefined || hop.spotDenominator !== undefined) {
    const num = toStrictBigInt(hop.spotNumerator, `hop[${index}].spotNumerator`, { min: 1n });
    const den = toStrictBigInt(hop.spotDenominator, `hop[${index}].spotDenominator`, { min: 1n });
    return { num, den };
  }
  const rawWad = hop.spotPriceWad ?? hop.priceWad;
  const num = toStrictBigInt(rawWad, `hop[${index}].spotPriceWad`, { min: 1n });
  return { num, den: WAD };
}

function extractHopFeeFraction(hop, index) {
  if (hop.feeNumerator !== undefined || hop.feeDenominator !== undefined) {
    const den = toStrictBigInt(hop.feeDenominator, `hop[${index}].feeDenominator`, { min: 1n });
    const num = toStrictBigInt(hop.feeNumerator, `hop[${index}].feeNumerator`, { min: 0n, max: den - 1n });
    return { num, den };
  }
  if (hop.fee1e10 !== undefined && hop.fee1e10 !== null) {
    const num = toStrictBigInt(hop.fee1e10, `hop[${index}].fee1e10`, { min: 0n, max: FEE_1E10 - 1n });
    return { num, den: FEE_1E10 };
  }
  if (hop.feePpm !== undefined && hop.feePpm !== null) {
    const num = toStrictBigInt(hop.feePpm, `hop[${index}].feePpm`, { min: 0n, max: FEE_PPM - 1n });
    return { num, den: FEE_PPM };
  }
  if (hop.feeBps !== undefined && hop.feeBps !== null) {
    const num = toStrictBigInt(hop.feeBps, `hop[${index}].feeBps`, { min: 0n, max: BPS - 1n });
    return { num, den: BPS };
  }
  return { num: 0n, den: BPS };
}

function hopTokenIn(hop) {
  return hop?.tokenIn ?? hop?.from;
}

function hopTokenOut(hop) {
  return hop?.tokenOut ?? hop?.to;
}

function hopPoolId(hop) {
  const id = hop?.pool?.id ?? hop?.poolId ?? hop?.id;
  return typeof id === "string" && id.length > 0 ? id : null;
}

/**
 * Exact BigInt scaled fee-adjusted cycle pre-screen:
 *   evaluates `spot_prod * Π(1 - fee_i) * (1 - flashFee) > 1.0 + minEdge`
 * without floating-point or premature intermediate truncation across 2..4 hop cycles.
 *
 * Fails closed on invalid hop count, duplicate pools, token discontinuity, unclosed cycles,
 * non-positive spot prices, or invalid fees.
 */
export function feeAdjustedCyclePrescreen(
  hops,
  {
    minHops = CYCLE_PRESCREEN_MIN_HOPS,
    maxHops = CYCLE_PRESCREEN_MAX_HOPS,
    flashFeeBps = 0n,
    flashFeePpm = null,
    minNetEdgeBps = 0n,
    minEdgeWad = 0n,
    requireDistinctPools = true,
    requireClosedCycle = true,
  } = {},
) {
  const fail = (reason, extra = {}) => ({
    passed: false,
    hopCount: Array.isArray(hops) ? hops.length : 0,
    grossSpotProductWad: 0n,
    netCycleProductWad: 0n,
    grossEdgeBps: 0n,
    netEdgeBps: 0n,
    reason,
    ...extra,
  });

  if (!Array.isArray(hops)) return fail("INVALID_HOPS_ARRAY");
  const lo = assertPositiveSafeInteger(minHops, "minHops");
  const hi = assertPositiveSafeInteger(maxHops, "maxHops");
  if (lo > hi) return fail("INVALID_HOP_BOUNDS");
  if (hops.length < lo || hops.length > hi) return fail("HOP_COUNT_OUT_OF_RANGE");

  let minEdgeThresholdWad;
  let flashNum = 0n;
  let flashDen = BPS;
  try {
    const edgeBps = toStrictBigInt(minNetEdgeBps, "minNetEdgeBps", { min: 0n, max: BPS });
    const edgeWad = toStrictBigInt(minEdgeWad, "minEdgeWad", { min: 0n });
    minEdgeThresholdWad = WAD + edgeWad + (edgeBps * WAD) / BPS;
    if (flashFeePpm !== null && flashFeePpm !== undefined) {
      flashNum = toStrictBigInt(flashFeePpm, "flashFeePpm", { min: 0n, max: FEE_PPM - 1n });
      flashDen = FEE_PPM;
    } else {
      flashNum = toStrictBigInt(flashFeeBps, "flashFeeBps", { min: 0n, max: BPS - 1n });
      flashDen = BPS;
    }
  } catch {
    return fail("INVALID_PRESCREEN_CONFIG");
  }

  let grossNum = 1n;
  let grossDen = 1n;
  let netNum = 1n;
  let netDen = 1n;
  const seenPools = new Set();

  for (let i = 0; i < hops.length; i += 1) {
    const hop = hops[i];
    if (!hop || typeof hop !== "object") return fail("INVALID_HOP_OBJECT");

    if (requireDistinctPools) {
      const pid = hopPoolId(hop);
      if (pid !== null) {
        if (seenPools.has(pid)) return fail("DUPLICATE_POOL_ID");
        seenPools.add(pid);
      }
    }

    if (i > 0) {
      const prevOut = hopTokenOut(hops[i - 1]);
      const curIn = hopTokenIn(hop);
      if (prevOut !== undefined && curIn !== undefined && prevOut !== curIn) {
        return fail("TOKEN_DISCONTINUITY");
      }
    }

    let spot;
    let fee;
    try {
      spot = extractHopSpotFraction(hop, i);
      fee = extractHopFeeFraction(hop, i);
    } catch {
      return fail("INVALID_HOP_PRICE_OR_FEE");
    }

    grossNum *= spot.num;
    grossDen *= spot.den;
    netNum *= spot.num * (fee.den - fee.num);
    netDen *= spot.den * fee.den;
  }

  if (requireClosedCycle) {
    const firstIn = hopTokenIn(hops[0]);
    const lastOut = hopTokenOut(hops[hops.length - 1]);
    if (firstIn !== undefined && lastOut !== undefined && firstIn !== lastOut) {
      return fail("CYCLE_NOT_CLOSED");
    }
  }

  if (flashNum > 0n) {
    netNum *= flashDen - flashNum;
    netDen *= flashDen;
  }

  const grossSpotProductWad = (grossNum * WAD) / grossDen;
  const netCycleProductWad = (netNum * WAD) / netDen;
  const grossEdgeBps =
    grossNum >= grossDen
      ? ((grossNum - grossDen) * BPS) / grossDen
      : -(((grossDen - grossNum) * BPS) / grossDen);
  const netEdgeBps =
    netNum >= netDen
      ? ((netNum - netDen) * BPS) / netDen
      : -(((netDen - netNum) * BPS) / netDen);

  // Exact cross-multiplied inequality: netNum / netDen > minEdgeThresholdWad / WAD
  const passed = netNum * WAD > netDen * minEdgeThresholdWad;
  return {
    passed,
    hopCount: hops.length,
    grossSpotProductWad,
    netCycleProductWad,
    grossEdgeBps,
    netEdgeBps,
    reason: passed ? "OK" : "BELOW_FEE_ADJUSTED_THRESHOLD",
  };
}

// -----------------------------------------------------------------------------
// 7. Bounded Liquidity-Aware Beam Search (searchLiquidityAwareRoute)
// -----------------------------------------------------------------------------

function liquidityOf(hop) {
  const raw =
    hop?.pool?.liquidity ??
    hop?.liquidity ??
    hop?.liquidityMist ??
    hop?.poolLiquidityInWad ??
    hop?.depthUsdMicros;
  try {
    if (typeof raw === "bigint") return raw >= 0n ? raw : 0n;
    if (typeof raw === "number") {
      return Number.isFinite(raw) && raw >= 0 ? BigInt(Math.floor(raw)) : 0n;
    }
    if (typeof raw === "string" && /^\d{1,78}$/.test(raw.trim())) return BigInt(raw.trim());
  } catch {
    // Unknown liquidity ranks lowest.
  }
  return 0n;
}

function minLiquidity(current, next) {
  return current === null || next < current ? next : current;
}

function compareLiquidityDesc(a, b) {
  if (a === b) return 0;
  if (a === null) return -1;
  if (b === null) return 1;
  return a > b ? -1 : 1;
}

function normalizeBeamWidth(raw) {
  const n = typeof raw === "number" && Number.isFinite(raw) ? Math.floor(raw) : BEAM_WIDTH_DEFAULT;
  return Math.max(BEAM_WIDTH_MIN, Math.min(BEAM_WIDTH_MAX, n));
}

function normalizeSlippageBps(raw) {
  if (raw === undefined || raw === null) return BEAM_DEFAULT_SLIPPAGE_BPS;
  return toStrictBigInt(raw, "slippageBps", { min: 0n, max: BPS });
}

export function newBeamSearchStats() {
  return {
    quotesRequested: 0,
    filteredHopRejected: 0,
    missingPoolIdRejected: 0,
    duplicatePoolRejected: 0,
    tokenDiscontinuityRejected: 0,
    cycleNotClosedRejected: 0,
    quoteThrewRejected: 0,
    noQuoteRejected: 0,
    invalidQuoteRejected: 0,
    nonPositiveOutputRejected: 0,
    beamLevels: 0,
  };
}

/**
 * Bounded liquidity-aware beam search across multi-hop candidate pools (`beamWidth` 1..16).
 *
 * Invariants:
 *   - Retains at most `beamWidth` (1..16, default 4) partial paths per level — never Cartesian blowup.
 *   - Strict distinct-pool-ID enforcement: a pool ID is NEVER reused inside the same route.
 *   - Optional `filterHop(hop)` screens protocol/solvency/safety invariants fail-closed before quoting.
 *   - Per-hop exact `BigInt` floor slippage haircut: `out * (10_000 - slippageBps) / 10_000`
 *     applied BEFORE feeding the next hop.
 *   - Deterministic ranking: higher exact output -> deeper bottleneck liquidity -> pool path signature.
 */
export function searchLiquidityAwareRoute(optionsByHop, input, quote, options = {}) {
  if (!Array.isArray(optionsByHop)) {
    throw new TypeError("optionsByHop must be an array of hop-option arrays");
  }
  if (typeof quote !== "function") {
    throw new TypeError("quote must be a function");
  }

  const beamWidth = normalizeBeamWidth(options.beamWidth);
  const slippageBps = normalizeSlippageBps(options.slippageBps);
  const haircutNumerator = BPS - slippageBps;
  const requireClosedCycle = options.requireClosedCycle !== false;
  const filterHop = typeof options.filterHop === "function" ? options.filterHop : null;
  const stats = options.stats && typeof options.stats === "object" ? options.stats : newBeamSearchStats();
  for (const [k, v] of Object.entries(newBeamSearchStats())) {
    if (typeof stats[k] !== "number") stats[k] = v;
  }

  const amountIn = toStrictBigInt(input, "input");
  if (amountIn <= 0n) return null;
  const hopCount = optionsByHop.length;
  if (hopCount === 0) return null;
  if (hopCount > BEAM_MAX_HOPS) {
    throw new RangeError(`beam search supports at most ${BEAM_MAX_HOPS} hops, got ${hopCount}`);
  }

  const screened = [];
  for (let level = 0; level < hopCount; level += 1) {
    const hopOptions = optionsByHop[level];
    if (!Array.isArray(hopOptions)) {
      throw new TypeError("each optionsByHop entry must be an array of hop options");
    }
    const kept = [];
    for (const hop of hopOptions) {
      if (!hop || typeof hop !== "object") {
        stats.missingPoolIdRejected += 1;
        continue;
      }
      if (filterHop) {
        const verdict = filterHop(hop, level);
        const allowed = typeof verdict === "boolean" ? verdict : verdict?.ok === true;
        if (!allowed) {
          stats.filteredHopRejected += 1;
          continue;
        }
      }
      const id = hopPoolId(hop);
      if (id === null) {
        stats.missingPoolIdRejected += 1;
        continue;
      }
      kept.push({ hop, id, liquidity: liquidityOf(hop) });
    }
    if (kept.length === 0) return null;
    screened.push(kept);
  }

  let beam = [
    {
      hops: [],
      ids: new Set(),
      poolIds: [],
      amount: amountIn,
      liquidity: null,
      outputs: [],
      lastTo: undefined,
    },
  ];

  for (let level = 0; level < hopCount; level += 1) {
    const next = [];
    for (const partial of beam) {
      for (const option of screened[level]) {
        if (partial.ids.has(option.id)) {
          stats.duplicatePoolRejected += 1;
          continue;
        }
        const from = hopTokenIn(option.hop);
        const to = hopTokenOut(option.hop);
        if (partial.lastTo !== undefined && from !== undefined && from !== partial.lastTo) {
          stats.tokenDiscontinuityRejected += 1;
          continue;
        }
        if (requireClosedCycle && level === hopCount - 1) {
          const start = hopTokenIn(partial.hops[0]);
          if (start !== undefined && to !== undefined && to !== start) {
            stats.cycleNotClosedRejected += 1;
            continue;
          }
        }

        stats.quotesRequested += 1;
        let output;
        try {
          output = quote(option.hop, partial.amount, level);
        } catch {
          stats.quoteThrewRejected += 1;
          continue;
        }
        if (isThenable(output)) {
          throw new TypeError("searchLiquidityAwareRoute requires a synchronous quote()");
        }
        if (output === null) {
          stats.noQuoteRejected += 1;
          continue;
        }
        if (typeof output !== "bigint") {
          stats.invalidQuoteRejected += 1;
          continue;
        }
        if (output <= 0n) {
          stats.nonPositiveOutputRejected += 1;
          continue;
        }

        const haircut = (output * haircutNumerator) / BPS;
        if (haircut <= 0n) {
          stats.nonPositiveOutputRejected += 1;
          continue;
        }

        const nextPoolIds = [...partial.poolIds, option.id];
        next.push({
          hops: [...partial.hops, option.hop],
          ids: new Set(partial.ids).add(option.id),
          poolIds: nextPoolIds,
          amount: haircut,
          liquidity: minLiquidity(partial.liquidity, option.liquidity),
          outputs: [...partial.outputs, haircut],
          lastTo: to,
          signature: nextPoolIds.join(">"),
        });
      }
    }

    if (next.length === 0) return null;
    next.sort((a, b) => {
      if (a.amount !== b.amount) return a.amount > b.amount ? -1 : 1;
      const byLiquidity = compareLiquidityDesc(a.liquidity, b.liquidity);
      if (byLiquidity !== 0) return byLiquidity;
      return cmpAsc(a.signature, b.signature);
    });
    beam = next.slice(0, beamWidth);
    stats.beamLevels += 1;
  }

  const winner = beam[0];
  if (!winner) return null;
  return {
    hops: winner.hops,
    poolIds: winner.poolIds,
    expectedOut: winner.amount,
    hopOutputs: winner.outputs,
    bottleneckLiquidity: winner.liquidity,
    slippageBps,
    beamWidth,
  };
}

// -----------------------------------------------------------------------------
// 8. Worker Env Secret Stripping (stripSensitiveWorkerEnv)
// -----------------------------------------------------------------------------

/** Mandatory sensitive env key pattern stripped before passing env to workers / children. */
export const SENSITIVE_WORKER_ENV_RE =
  /(PRIVATE|SECRET|AUTH|API_KEY|RPC_URL|WALLET|JITO_AUTH|NODE_OPTIONS)/i;

/** Defense-in-depth credential patterns stripped alongside the core pattern. */
export const EXTRA_SENSITIVE_WORKER_ENV_RE =
  /(TOKEN|PASSWORD|PASSPHRASE|MNEMONIC|SEED_PHRASE|KEYPAIR|CREDENTIAL)/i;

/**
 * Returns a fresh env object stripped of credentials, private RPC endpoints, and `NODE_OPTIONS`.
 * Never mutates `env`; drops non-string values; neutralizes stateful `g`/`y` regex flags.
 */
export function stripSensitiveWorkerEnv(env = process.env, { extraPatterns = [] } = {}) {
  if (env == null || typeof env !== "object") {
    throw new TypeError("env must be an object");
  }
  const extras = Array.isArray(extraPatterns) ? extraPatterns : [];
  const safeExtras = extras.map((pattern) => {
    if (!(pattern instanceof RegExp)) {
      throw new TypeError("extraPatterns must contain RegExp instances");
    }
    return new RegExp(pattern.source, pattern.flags.replace(/[gy]/g, ""));
  });

  const out = {};
  for (const [key, value] of Object.entries(env)) {
    if (typeof value !== "string") continue;
    if (SENSITIVE_WORKER_ENV_RE.test(key) || EXTRA_SENSITIVE_WORKER_ENV_RE.test(key)) continue;
    if (safeExtras.some((re) => re.test(key))) continue;
    out[key] = value;
  }
  return out;
}

// -----------------------------------------------------------------------------
// 9. Monotonic Latest-Event Latency Separation (`process.hrtime.bigint()`)
// -----------------------------------------------------------------------------

export function readMonotonicNs() {
  return process.hrtime.bigint();
}

/**
 * Computes exact monotonic nanosecond latency breakdown using `process.hrtime.bigint()` stamps
 * while strictly isolating uncalibrated wall-clock provider timestamps so remote clock skew
 * can never corrupt local queue/compute/decision latency measurements.
 */
export function computeMonotonicLatencyBreakdown(obs) {
  if (!obs || typeof obs !== "object") {
    return { ok: false, reason: "OBSERVATION_MISSING" };
  }
  const fields = [
    "latestLocalEventNs",
    "calcStartNs",
    "calcEndNs",
    "decisionNs",
    "snapshotInsertedNs",
  ];
  for (const field of fields) {
    if (typeof obs[field] !== "bigint" || obs[field] < 0n) {
      return { ok: false, reason: `INVALID_${field}` };
    }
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

  const uncalibratedProviderDelivery = hasWall
    ? {
        calibrated: false,
        usedForGate: false,
        providerDeliveryEstimateMs: obs.localReceiptWallMs - obs.providerCreatedAtWallMs,
      }
    : null;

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
    uncalibratedProviderDelivery,
  };
}
