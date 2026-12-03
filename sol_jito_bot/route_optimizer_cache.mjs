/**
 * APEX Wave 27 PR-6 — Solana Route-Optimizer Cache Layer, Bounded Liquidity-Aware Beam
 * Search & Operational Hardening Utilities.
 *
 * Pure Lane A, offline / shadow-only engineering module:
 *   - ZERO external runtime dependencies (Node 22 ESM built-ins + `./sol_rpc_safety.mjs` ONLY).
 *   - Exact `BigInt` money math. No floats ever touch an amount, quote, fee or threshold
 *     (liquidity / priority numbers used purely for ranking are compared as BigInt or finite numbers).
 *   - Drift (protocol / program id) is hard-blocked fail-closed in every search and reserve guard.
 *   - No network I/O, no signing, no broadcast: `LIVE_BROADCAST_CAPABLE` stays `false`.
 *
 * Clean-room design note: the algorithmic ideas (bounded decode cache, exact per-hop quote
 * reuse keyed on dependency *content*, selective account-level invalidation, bounded beam
 * search over live pool options, worker env stripping, genesis / reserve guards) are
 * re-derived from public behaviour descriptions. No source text was copied from any reference
 * repository, GPL-licensed or otherwise.
 *
 * Components:
 *   1. BoundedDecodeCache            — LRU bounded by BOTH entry count and estimated bytes.
 *   2. ExactHopQuoteCache            — 50,000-entry LRU keyed on a 43-char base64url SHA-256 digest;
 *                                      slot-only refreshes keep hits, content/freshness changes miss.
 *   3. DeterministicFailureCache     — skips re-quoting ONLY while the dependency content digest is unchanged.
 *   4. hasRelevantDependencyUpdate / RouteDependencyIndex — selective account-level invalidation.
 *   5. compareRoutePriority / RoutePriorityQueue — hydration-first, fairness-rotating indexed heap.
 *   6. searchLiquidityAwareRoute     — bounded beam search with exact per-hop slippage haircut.
 *   7. stripSensitiveWorkerEnv, verifySolanaMainnetGenesis, isKaminoReserveFlashEnabled.
 */

import crypto from "node:crypto";

import {
  BPS,
  BlockedProtocolError,
  ReadOnlyRpcError,
  errText,
  isBlockedProtocol,
  redactUrl,
  toStrictBigInt,
} from "./sol_rpc_safety.mjs";

// -----------------------------------------------------------------------------
// Constants
// -----------------------------------------------------------------------------

export const DECODE_CACHE_MAX_ENTRIES = 4_096;
export const DECODE_CACHE_MAX_ESTIMATED_BYTES = 96 * 1024 * 1024;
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

export const SOLANA_MAINNET_GENESIS_HASH = "5eykt4UsFv8P8NJdTREpY1vzqKqZKvdpKuc147dw2N9d";
export const U64_MAX = 18_446_744_073_709_551_615n;
/** Kamino expresses fees as 2^60-scaled fractions ("Sf"); a flash fee above 100% is never valid. */
export const KAMINO_FRACTION_ONE_SF = 1n << 60n;

const SHA256_HEX_RE = /^[0-9a-f]{64}$/;
const DIGEST_B64URL_RE = /^[A-Za-z0-9_-]{43}$/;

// -----------------------------------------------------------------------------
// Small internal helpers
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

function sha256Hex(text) {
  return crypto.createHash("sha256").update(text).digest("hex");
}

function sha256Base64Url(text) {
  return crypto.createHash("sha256").update(text).digest("base64url");
}

function isThenable(value) {
  return value !== null && (typeof value === "object" || typeof value === "function") &&
    typeof value.then === "function";
}

function rate(hits, misses) {
  const total = hits + misses;
  return total === 0 ? 0 : hits / total;
}

// -----------------------------------------------------------------------------
// 1. BoundedDecodeCache
// -----------------------------------------------------------------------------

/**
 * Bounded LRU cache for expensive account decodes.
 *
 * A decode is a deterministic function of its (immutable) account buffer, so eviction can only
 * cost CPU: the next access re-decodes the same bytes. Entries are keyed on buffer IDENTITY
 * (callers must never mutate a buffer after handing it to the cache) plus a decoder key.
 *
 * Retention is bounded by BOTH `maxEntries` AND `maxEstimatedBytes`, where each buffer's weight is
 * `max(4096, byteLength * 12)` — a conservative estimate of decoded-object retention, not heap
 * telemetry.
 */
export class BoundedDecodeCache {
  #entries = new Map();
  #estimatedBytes = 0;
  #hits = 0;
  #misses = 0;
  #evictions = 0;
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
    return Math.max(
      DECODE_CACHE_MIN_WEIGHT,
      data.byteLength * DECODE_CACHE_WEIGHT_MULTIPLIER,
    );
  }

  /** Returns the cached decode for (data, key) or runs `decoder()` once and caches the result. */
  decode(data, key, decoder) {
    if (!(data instanceof Uint8Array)) {
      throw new TypeError("decode cache key must be a Buffer / Uint8Array account buffer");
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

    // The decoder may itself use this cache; re-read to see the current state of this buffer.
    entry = this.#entries.get(data);
    if (entry) {
      this.#touch(data, entry);
    } else {
      entry = { values: new Map(), weight: BoundedDecodeCache.weightOf(data) };
      this.#entries.set(data, entry);
      this.#estimatedBytes += entry.weight;
    }
    entry.values.set(key, value);
    this.#evict();
    return value;
  }

  has(data, key) {
    return this.#entries.get(data)?.values.has(key) === true;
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
// 2. Dependency content versions + ExactHopQuoteCache
// -----------------------------------------------------------------------------

function normalizeDependency(dep) {
  if (!dep || typeof dep !== "object") {
    throw new TypeError("dependency must be an object { address, dataSha256, owner?, missing? }");
  }
  const address = assertNonEmptyString(dep.address, "dependency.address", 128);
  const missing =
    dep.missing === true || (dep.missingAt !== undefined && dep.missingAt !== null);
  let dataSha256 = null;
  if (!missing) {
    if (typeof dep.dataSha256 !== "string" || !SHA256_HEX_RE.test(dep.dataSha256.toLowerCase())) {
      throw new TypeError(`dependency ${address.slice(0, 12)} needs a 64-hex dataSha256`);
    }
    dataSha256 = dep.dataSha256.toLowerCase();
  }
  const owner = typeof dep.owner === "string" && dep.owner.length > 0 ? dep.owner : null;
  // `slot` / `updatedAt` are deliberately NOT part of a dependency's content version:
  // a slot-only refresh of identical bytes must not change any key or digest.
  return [address, owner, dataSha256, missing];
}

/** Sorted, deduplicated, slot-free canonical form of a dependency set. */
export function canonicalDependencyVersion(dependencies) {
  if (!Array.isArray(dependencies)) {
    throw new TypeError("dependencies must be an array");
  }
  const byAddress = new Map();
  for (const dep of dependencies) {
    const row = normalizeDependency(dep);
    const prior = byAddress.get(row[0]);
    if (prior) {
      if (JSON.stringify(prior) !== JSON.stringify(row)) {
        throw new RangeError(`conflicting duplicate dependency ${row[0].slice(0, 12)}`);
      }
      continue;
    }
    byAddress.set(row[0], row);
  }
  return [...byAddress.values()].sort((a, b) => (a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : 0));
}

/**
 * Stable digest of the exact dependency CONTENT (address, owner, data hash, missing flag).
 * Ignores slot and wall-clock fields, so slot-only refreshes keep the same digest.
 */
export function canonicalDependencyContentDigest(dependencies) {
  return sha256Hex(JSON.stringify(["apex.dep_content.v1", canonicalDependencyVersion(dependencies)]));
}

function deriveHopQuoteIdentity({ hopId, direction, amountIn, dependencies, freshnessState, poolState = null }) {
  assertNonEmptyString(hopId, "hopId", 256);
  assertNonEmptyString(direction, "direction", 32);
  assertNonEmptyString(freshnessState, "freshnessState", 64);
  direction = direction.trim().toLowerCase();
  assertNonEmptyString(direction, "normalized direction", 32);
  const amount = toStrictBigInt(amountIn, "amountIn", { min: 1n });
  const deps = canonicalDependencyVersion(dependencies);
  const amountText = amount.toString();
  const key = sha256Base64Url(
    JSON.stringify(["apex.exact_hop_quote.v2", hopId, direction, amountText, deps, freshnessState, poolState]),
  );
  const lane = JSON.stringify([hopId, direction, amountText]);
  return { key, lane, cacheable: deps.length > 0 && deps.every((row) => !row[3]) };
}

/** Compact 43-char base64url SHA-256 cache key for one exact hop quote. */
export function exactHopQuoteKey(descriptor) {
  return deriveHopQuoteIdentity(descriptor).key;
}

/**
 * Bounded LRU of exact protocol hop quotes.
 *
 * Key = SHA-256 over (hopId, direction, exact amountIn, canonical dependency content hashes,
 * freshnessState). Consequences:
 *   - slot-only refreshes (same `dataSha256`) PRESERVE hits;
 *   - any content / owner / missing-state change, or a freshness-boundary crossing, changes
 *     the key, so a stale quote can never be served;
 *   - when a lane (hopId, direction, amountIn) is re-quoted under a NEW key, its superseded
 *     entry is purged immediately so dead versions never occupy capacity.
 *
 * Use ONE instance per consistent view of the world (e.g. per worker): two views that disagree
 * on content or freshness for the same lane would purge each other's entries (still correct,
 * just a lower hit rate).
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
    const { key, cacheable } = deriveHopQuoteIdentity(descriptor);
    const entry = cacheable ? this.#lru.get(key) : undefined;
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
      throw new TypeError("ExactHopQuoteCache cannot store `undefined` (use null for 'no quote')");
    }
    const { key, lane, cacheable } = deriveHopQuoteIdentity(descriptor);
    if (!cacheable) return key;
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

  /** Synchronous get-or-compute. A throwing `compute` caches nothing. */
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

export function isCompactHopQuoteKey(key) {
  return typeof key === "string" && DIGEST_B64URL_RE.test(key);
}

// -----------------------------------------------------------------------------
// 3. DeterministicFailureCache
// -----------------------------------------------------------------------------

/** Skip only a cached deterministic failure for the exact same dependency content version. */
export function shouldSkipDeterministicFailure(cachedVersion, currentVersion) {
  return (
    typeof cachedVersion === "string" &&
    cachedVersion.length > 0 &&
    typeof currentVersion === "string" &&
    cachedVersion === currentVersion
  );
}

/**
 * Failure reasons that depend on freshness, transport or hydration progress are NOT a pure
 * function of dependency content, so they must never be cached as "deterministic".
 */
export const NON_DETERMINISTIC_FAILURE_RE =
  /(stale|fresh|time[_ -]?out|timed[_ -]?out|rpc|network|hydrat|rate[_ -]?limit|http|abort|unavailable|retry)/i;

/**
 * Remembers routes whose quote failed for a content-deterministic reason (e.g. unsupported
 * extension, uncovered tick range) together with the dependency content digest at failure time.
 * The route is skipped ONLY while that exact digest is unchanged; any content change drops the
 * entry and forces a fresh quote.
 */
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

  /** @returns {boolean} true when the failure was recorded as deterministic. */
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

  /** True only when the cached failure was recorded at this exact dependency content version. */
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
    // Content moved on: the old verdict is void.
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
// 4. Selective account-level invalidation
// -----------------------------------------------------------------------------

function dependencyAddress(dep) {
  if (typeof dep === "string") return dep;
  if (dep && typeof dep === "object" && typeof dep.address === "string") return dep.address;
  return null;
}

/**
 * An incoming account update is relevant to a route ONLY if the route depends on that account.
 * Unrelated updates must never supersede or re-queue an unaffected route.
 */
export function hasRelevantDependencyUpdate(dependencies, updates) {
  if (updates == null) return false;
  // A bare string is ONE address, never an iterable of characters.
  const changed =
    updates instanceof Set ? updates : new Set(typeof updates === "string" ? [updates] : updates);
  if (changed.size === 0) return false;
  for (const dep of dependencies ?? []) {
    const address = dependencyAddress(dep);
    if (address !== null && changed.has(address)) return true;
  }
  return false;
}

/**
 * Reverse index (account address -> routes that depend on it) so an account update touches
 * O(affected routes) instead of scanning every route.
 */
export class RouteDependencyIndex {
  #deps = new Map(); // routeId -> Set(address)
  #byAddress = new Map(); // address -> Set(routeId)

  get size() {
    return this.#deps.size;
  }

  register(routeId, dependencies) {
    assertNonEmptyString(routeId, "routeId", 256);
    this.unregister(routeId);
    const addresses = new Set();
    for (const dep of dependencies ?? []) {
      const address = dependencyAddress(dep);
      if (address === null || address.length === 0) {
        throw new TypeError("route dependency must be an address string or { address }");
      }
      addresses.add(address);
    }
    this.#deps.set(routeId, addresses);
    for (const address of addresses) {
      let routes = this.#byAddress.get(address);
      if (!routes) {
        routes = new Set();
        this.#byAddress.set(address, routes);
      }
      routes.add(routeId);
    }
  }

  unregister(routeId) {
    const addresses = this.#deps.get(routeId);
    if (!addresses) return false;
    for (const address of addresses) {
      const routes = this.#byAddress.get(address);
      if (!routes) continue;
      routes.delete(routeId);
      if (routes.size === 0) this.#byAddress.delete(address);
    }
    this.#deps.delete(routeId);
    return true;
  }

  /** @returns {Set<string>} ids of routes that depend on at least one updated account. */
  routesAffectedBy(updatedAddresses) {
    const affected = new Set();
    if (updatedAddresses == null) return affected;
    const addresses = typeof updatedAddresses === "string" ? [updatedAddresses] : updatedAddresses;
    for (const address of addresses) {
      const routes = this.#byAddress.get(address);
      if (!routes) continue;
      for (const routeId of routes) affected.add(routeId);
    }
    return affected;
  }
}

// -----------------------------------------------------------------------------
// 5. Route priority: comparator + indexed heap
// -----------------------------------------------------------------------------

function rankNumber(value, fallback) {
  if (typeof value === "bigint") return value;
  if (typeof value === "number" && Number.isFinite(value)) return value;
  return fallback;
}

function cmpAsc(x, y) {
  return x < y ? -1 : x > y ? 1 : 0;
}

function cmpDesc(x, y) {
  return x > y ? -1 : x < y ? 1 : 0;
}

/**
 * Total, NaN-safe ordering (negative => `a` is served first):
 *   1. fully hydrated routes first (`hydration` desc);
 *   2. executable routes first;
 *   3. least-recently-served first (`lastServed` asc) — fairness rotation, so one repeatedly
 *      updated route cannot monopolise workers;
 *   4. deeper bottleneck `liquidity` first;
 *   5. higher effective spot ratio first (`effectiveSpot`, falling back to `spot`);
 *   6. oldest `receivedAt` first (stable FIFO tie-break).
 * Missing / non-finite values rank last on their axis instead of poisoning the comparison.
 */
export function compareRoutePriority(a, b) {
  const spotOf = (r) => rankNumber(r.effectiveSpot, rankNumber(r.spot, Number.NEGATIVE_INFINITY));
  const timeOf = (r) => rankNumber(r.receivedAt ?? r.time?.receivedAt, 0);
  return (
    cmpDesc(rankNumber(a.hydration, 0), rankNumber(b.hydration, 0)) ||
    cmpDesc(a.executable ? 1 : 0, b.executable ? 1 : 0) ||
    cmpAsc(rankNumber(a.lastServed, 0), rankNumber(b.lastServed, 0)) ||
    cmpDesc(rankNumber(a.liquidity, 0), rankNumber(b.liquidity, 0)) ||
    cmpDesc(spotOf(a), spotOf(b)) ||
    cmpAsc(timeOf(a), timeOf(b))
  );
}

function priorityItemId(item) {
  const id = item?.route?.id ?? item?.id;
  return assertNonEmptyString(id, "route id", 256);
}

/**
 * Bounded indexed binary heap: every route owns exactly ONE mutable priority entry, so a
 * re-prioritisation is an in-place repair (O(log n)) instead of a duplicate enqueue.
 */
export class RoutePriorityQueue {
  #heap = [];
  #positions = new Map();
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

  peek() {
    return this.#heap[0];
  }

  /** Insert or re-prioritise. Returns false (fail-closed, counted) if the queue is full. */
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
// 6. searchLiquidityAwareRoute — bounded dynamic beam search
// -----------------------------------------------------------------------------

function hopPoolId(hop) {
  const id = hop?.pool?.id ?? hop?.poolId;
  return typeof id === "string" && id.length > 0 ? id : null;
}

function hopBlockedField(hop) {
  const candidates = [
    hop?.pool?.id,
    hop?.poolId,
    hop?.pool?.venue,
    hop?.venue,
    hop?.pool?.label,
    hop?.label,
    hop?.pool?.protocol,
    hop?.protocol,
    hop?.pool?.programId,
    hop?.programId,
    hop?.pool?.dex,
    hop?.dex,
  ];
  return candidates.find((value) => isBlockedProtocol(value));
}

function liquidityOf(hop) {
  const raw = hop?.pool?.liquidity ?? hop?.liquidity;
  try {
    if (typeof raw === "bigint") return raw >= 0n ? raw : 0n;
    if (typeof raw === "number") {
      return Number.isFinite(raw) && raw >= 0 ? BigInt(Math.floor(raw)) : 0n;
    }
    if (typeof raw === "string" && /^\d{1,78}$/.test(raw.trim())) return BigInt(raw.trim());
  } catch {
    // fall through to "unknown liquidity ranks last"
  }
  return 0n;
}

function minLiquidity(current, next) {
  return current === null || next < current ? next : current;
}

function compareLiquidityDesc(a, b) {
  // `null` = unbounded (no hop yet); never actually compared at the final beam, but be total.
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
  const slip = toStrictBigInt(raw, "slippageBps", { min: 0n, max: BPS });
  return slip;
}

export function newBeamSearchStats() {
  return {
    quotesRequested: 0,
    driftRejected: 0,
    missingPoolIdRejected: 0,
    duplicatePoolRejected: 0,
    mintDiscontinuityRejected: 0,
    cycleNotClosedRejected: 0,
    quoteThrewRejected: 0,
    noQuoteRejected: 0,
    invalidQuoteRejected: 0,
    nonPositiveOutputRejected: 0,
    beamLevels: 0,
  };
}

/**
 * Bounded beam search over the live pool options available at each leg of a mint cycle.
 *
 * `optionsByHop[i]` lists the candidate hops (pools) for leg `i`; a hop looks like
 * `{ pool: { id, venue?, liquidity? }, from?, to? }`. `quote(hop, amountIn)` must return an exact
 * `BigInt` output or `null`. Every leg's output is haircut by `slippageBps` using exact integer
 * math (`out * (10_000 - slippageBps) / 10_000`, floor) BEFORE it feeds the next leg, so the
 * returned `expectedOut` is a conservative minimum.
 *
 * Invariants:
 *   - only `beamWidth` (1..16, default 4) partial routes survive each level — never the
 *     Cartesian product;
 *   - a pool id is NEVER reused inside one route;
 *   - Drift (any id / venue / label / program field) is rejected fail-closed;
 *   - consecutive hops must chain on mints when mints are supplied, and (by default) the cycle
 *     must close on its starting mint;
 *   - ranking: larger exact output first, then deeper bottleneck liquidity, then pool id (so the
 *     result is deterministic).
 *
 * @returns {null | { hops: object[], expectedOut: bigint, hopOutputs: bigint[],
 *   bottleneckLiquidity: bigint | null, slippageBps: bigint, beamWidth: number }}
 */
export function searchLiquidityAwareRoute(optionsByHop, input, quote, options = {}) {
  if (!Array.isArray(optionsByHop)) {
    throw new TypeError("optionsByHop must be an array of hop-option arrays");
  }
  if (typeof quote !== "function") throw new TypeError("quote must be a function");
  const beamWidth = normalizeBeamWidth(options.beamWidth);
  const slippageBps = normalizeSlippageBps(options.slippageBps);
  const haircutNumerator = BPS - slippageBps;
  const requireClosedCycle = options.requireClosedCycle !== false;
  const throwOnBlocked = options.throwOnBlocked === true;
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

  // Screen every option once: Drift and unidentifiable pools never enter the search.
  const screened = [];
  for (const hopOptions of optionsByHop) {
    if (!Array.isArray(hopOptions)) {
      throw new TypeError("each optionsByHop entry must be an array of hop options");
    }
    const kept = [];
    for (const hop of hopOptions) {
      const blocked = hopBlockedField(hop);
      if (blocked !== undefined) {
        stats.driftRejected += 1;
        if (throwOnBlocked) throw new BlockedProtocolError(blocked, "beam.search.hop");
        continue;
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
    { hops: [], ids: new Set(), amount: amountIn, liquidity: null, outputs: [], lastTo: undefined },
  ];

  for (let level = 0; level < hopCount; level += 1) {
    const next = [];
    for (const partial of beam) {
      for (const option of screened[level]) {
        if (partial.ids.has(option.id)) {
          stats.duplicatePoolRejected += 1;
          continue;
        }
        const from = option.hop.from;
        const to = option.hop.to;
        if (partial.lastTo !== undefined && from !== undefined && from !== partial.lastTo) {
          stats.mintDiscontinuityRejected += 1;
          continue;
        }
        if (requireClosedCycle && level === hopCount - 1) {
          const start = partial.hops[0]?.from;
          if (start !== undefined && to !== undefined && to !== start) {
            stats.cycleNotClosedRejected += 1;
            continue;
          }
        }

        stats.quotesRequested += 1;
        let output;
        try {
          output = quote(option.hop, partial.amount);
        } catch (err) {
          if (err instanceof BlockedProtocolError || err instanceof ReadOnlyRpcError) throw err;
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
        next.push({
          hops: [...partial.hops, option.hop],
          ids: new Set(partial.ids).add(option.id),
          amount: haircut,
          liquidity: minLiquidity(partial.liquidity, option.liquidity),
          outputs: [...partial.outputs, haircut],
          lastTo: to,
          signature: `${[...partial.ids].join(">")}>${option.id}`,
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
    expectedOut: winner.amount,
    hopOutputs: winner.outputs,
    bottleneckLiquidity: winner.liquidity,
    slippageBps,
    beamWidth,
  };
}

// -----------------------------------------------------------------------------
// 7. Operational hardening utilities
// -----------------------------------------------------------------------------

/** Env keys that must never reach a worker / child process (case-insensitive substring match). */
export const SENSITIVE_WORKER_ENV_RE =
  /(PRIVATE|SECRET|AUTH|API_KEY|RPC_URL|WALLET|JITO_AUTH|NODE_OPTIONS)/i;

/** Extra defence-in-depth patterns: credentials by another name. */
export const EXTRA_SENSITIVE_WORKER_ENV_RE =
  /(TOKEN|PASSWORD|PASSPHRASE|MNEMONIC|SEED_PHRASE|KEYPAIR|CREDENTIAL)/i;

/**
 * Returns a fresh env object with every credential / endpoint / node-option key removed, safe to
 * hand to `new Worker(..., { env })` or to a spawned child process. Never mutates its input; entries
 * whose value is not a string are dropped.
 */
export function stripSensitiveWorkerEnv(env = process.env, { extraPatterns = [] } = {}) {
  if (env == null || typeof env !== "object") {
    throw new TypeError("env must be an object");
  }
  const extras = Array.isArray(extraPatterns) ? extraPatterns : [];
  for (const pattern of extras) {
    if (!(pattern instanceof RegExp)) throw new TypeError("extraPatterns must be RegExp values");
  }
  const out = {};
  for (const [key, value] of Object.entries(env)) {
    if (typeof value !== "string") continue;
    if (SENSITIVE_WORKER_ENV_RE.test(key) || EXTRA_SENSITIVE_WORKER_ENV_RE.test(key)) continue;
    if (extras.some((pattern) => new RegExp(pattern.source, pattern.flags.replace(/[gy]/g, "")).test(key))) {
      continue;
    }
    out[key] = value;
  }
  return out;
}

export class WrongSolanaClusterError extends Error {
  constructor(code, detail = "") {
    super(`Solana cluster guard failed (${code})${detail ? `: ${redactUrl(detail).slice(0, 120)}` : ""}`);
    this.name = "WrongSolanaClusterError";
    this.code = `WRONG_SOLANA_CLUSTER_${code}`;
  }
}

/**
 * Asserts the RPC endpoint is Solana MAINNET by comparing `getGenesisHash()` to the known
 * mainnet-beta genesis hash. Fails closed (throws) on mismatch, malformed reply or any RPC error.
 *
 * Accepts a client exposing `getGenesisHash()` returning a string / Promise<string> (web3.js
 * style) or a request object with `.send()` (kit style). Note: the APEX read-only RPC client
 * allow-lists only 7 methods and does not include `getGenesisHash`; pass a thin adapter in that case.
 */
export async function verifySolanaMainnetGenesis(rpcClient) {
  if (!rpcClient || typeof rpcClient.getGenesisHash !== "function") {
    throw new WrongSolanaClusterError("CLIENT_UNSUPPORTED", "rpc client has no getGenesisHash()");
  }
  let genesis;
  try {
    const pending = rpcClient.getGenesisHash();
    genesis = typeof pending?.send === "function" ? await pending.send() : await pending;
  } catch (err) {
    throw new WrongSolanaClusterError("RPC_ERROR", errText(err, 120));
  }
  if (typeof genesis !== "string" || genesis.length === 0) {
    throw new WrongSolanaClusterError("MALFORMED_REPLY", "genesis hash is not a string");
  }
  if (genesis !== SOLANA_MAINNET_GENESIS_HASH) {
    throw new WrongSolanaClusterError("GENESIS_MISMATCH", `got ${genesis.slice(0, 12)}...`);
  }
  return { ok: true, cluster: "mainnet-beta", genesisHash: genesis };
}

function reserveFeeSf(raw) {
  if (raw === undefined || raw === null) return null;
  if (typeof raw === "bigint" || typeof raw === "string" || typeof raw === "number") {
    return toStrictBigInt(raw, "flashLoanFeeSf", { min: 0n });
  }
  if (typeof raw === "object" && typeof raw.toString === "function") {
    return toStrictBigInt(raw.toString(), "flashLoanFeeSf", { min: 0n });
  }
  return null;
}

function reserveStatusActive(status) {
  if (status === 0 || status === 0n) return true; // SDK enum: Active = 0
  return typeof status === "string" && status.trim().toLowerCase() === "active";
}

/**
 * Evaluates a Kamino reserve for flash-loan eligibility, fail-closed.
 *
 * Disabled / unusable when ANY of:
 *   - `flashLoanFeeSf === u64::MAX` (Kamino's "flash loans disabled" sentinel), missing, invalid
 *     or above 100% (2^60 scaled);
 *   - status is not Active;
 *   - `availableLiquidity < requiredLiquidity` (default requirement: strictly positive);
 *   - the liquidity mint differs from an expected mint, or the reserve touches Drift.
 *
 * @param {{ status, flashLoanFeeSf, availableLiquidity, liquidityMint?, protocol? }} reserve
 */
export function evaluateKaminoReserveFlash(
  reserve,
  { requiredLiquidity = 1n, expectedLiquidityMint = null } = {},
) {
  const deny = (reason, extra = {}) => ({ enabled: false, reason, ...extra });
  if (!reserve || typeof reserve !== "object") return deny("RESERVE_MISSING");

  for (const field of [reserve.protocol, reserve.venue, reserve.programId, reserve.market]) {
    if (isBlockedProtocol(field)) return deny("BLOCKED_PROTOCOL_DRIFT");
  }

  let fee;
  try {
    fee = reserveFeeSf(reserve.flashLoanFeeSf);
  } catch {
    return deny("FLASH_FEE_INVALID");
  }
  if (fee === null) return deny("FLASH_FEE_MISSING");
  if (fee === U64_MAX) return deny("FLASH_LOAN_DISABLED_U64_MAX", { flashLoanFeeSf: fee });
  if (fee > U64_MAX || fee > KAMINO_FRACTION_ONE_SF) {
    return deny("FLASH_FEE_OUT_OF_RANGE", { flashLoanFeeSf: fee });
  }

  if (!reserveStatusActive(reserve.status)) return deny("RESERVE_NOT_ACTIVE");

  if (expectedLiquidityMint !== null && reserve.liquidityMint !== expectedLiquidityMint) {
    return deny("LIQUIDITY_MINT_MISMATCH");
  }

  let available;
  let required;
  try {
    available = toStrictBigInt(reserve.availableLiquidity, "availableLiquidity", { min: 0n });
    required = toStrictBigInt(requiredLiquidity, "requiredLiquidity", { min: 1n });
  } catch {
    return deny("LIQUIDITY_INVALID");
  }
  if (available < required) {
    return deny("INSUFFICIENT_LIQUIDITY", { availableLiquidity: available, requiredLiquidity: required });
  }
  return {
    enabled: true,
    reason: "OK",
    flashLoanFeeSf: fee,
    availableLiquidity: available,
    requiredLiquidity: required,
  };
}

export function isKaminoReserveFlashEnabled(reserve, options) {
  return evaluateKaminoReserveFlash(reserve, options).enabled === true;
}
