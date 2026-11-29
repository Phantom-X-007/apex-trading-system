/**
 * APEX Wave 27 PR 1 — Distinct-Pool Same-DEX 2-4 Hop Cycle Graph, Fee-Adjusted Pre-Screen
 * and Indexed Priority Heap.
 *
 * Pure Lane A module: no I/O, no clock, no RPC, no external dependencies (Node 22 built-ins only).
 * It never signs or sends anything; it only orders candidate cycles for the read-only scanners.
 *
 * Design (protocol-behaviour reference only; no third-party source copied):
 *   - Routes are keyed by POOL ID, never by venue name. Two Orca pools on the same token pair
 *     (different fee tiers) form a legitimate same-DEX 2-hop cycle: base -> X (pool A) -> base (pool B).
 *   - A pool is used at most once per route; intermediate mints never repeat and never equal the base.
 *   - Per-pair top-N (default 4) pools by TVL across ALL venues, plus per-mint degree, per-hop-count,
 *     per-first-mint and total-expansion caps so a dense pair can never explode the search.
 *   - Drift (`isBlockedProtocol`) is excluded fail-closed at pool normalisation.
 *   - Fee-adjusted pre-screen in exact BigInt cross-multiplication (no float, no rounding):
 *         spot_prod * PROD(1 - fee_rate) * PROD(1 - transfer_fee) > 1.0
 *     Fee-negative cycles are kept out of the quoting queue; unpriced cycles fail closed (never quoted).
 *   - `RoutePriorityQueue` is an indexed binary max-heap with O(log N) push / pop / updateKey / remove.
 */

import { isBlockedProtocol, toStrictBigInt } from "./sol_rpc_safety.mjs";

export const PPM = 1_000_000n;
/** Fixed-point scale for the reporting/ordering score (1e12 = 100% expected spot return). */
export const SCORE_SCALE = 1_000_000_000_000n;

export const ROUTE_STATUS = Object.freeze({
  QUOTABLE: "QUOTABLE",
  FEE_NEGATIVE: "FEE_NEGATIVE",
  UNPRICED: "UNPRICED",
  /** Fee-positive but above `maxPlausibleScoreScaled`: too good to be true -> bad data until proven. */
  IMPLAUSIBLE: "IMPLAUSIBLE",
});

export const DEFAULT_GRAPH_LIMITS = Object.freeze({
  minHops: 2,
  maxHops: 4,
  perPairTopN: 4,
  maxEdgesPerMint: 64,
  maxRoutesPerHopCount: 20_000,
  maxRoutesPerFirstMint: 64,
  maxExpansions: 1_000_000,
});

const MAX_ID_LEN = 128;

// -----------------------------------------------------------------------------
// Indexed binary max-heap (priority = BigInt score, deterministic tie-break on id)
// -----------------------------------------------------------------------------

/**
 * Indexed binary max-heap. Highest `key` pops first; equal keys pop in ascending `id` order so the
 * output order is fully deterministic. `push`, `pop`, `updateKey` and `remove` are O(log N) with no
 * whole-queue re-sort. `comparisons` counts key comparisons (used by the complexity test).
 */
export class RoutePriorityQueue {
  #heap = [];
  #index = new Map();
  comparisons = 0;

  get size() {
    return this.#heap.length;
  }

  has(id) {
    return this.#index.has(id);
  }

  keyOf(id) {
    const pos = this.#index.get(id);
    return pos === undefined ? undefined : this.#heap[pos].key;
  }

  peek() {
    const top = this.#heap[0];
    return top ? { id: top.id, key: top.key } : null;
  }

  #checkId(id) {
    if (typeof id !== "string" || id.length === 0) {
      throw new TypeError("RoutePriorityQueue id must be a non-empty string");
    }
  }

  #checkKey(key) {
    if (typeof key !== "bigint") {
      throw new TypeError("RoutePriorityQueue key must be a BigInt (fail-closed on Number/NaN)");
    }
  }

  /** True when entry `a` must sit above entry `b`. */
  #above(a, b) {
    this.comparisons += 1;
    if (a.key !== b.key) return a.key > b.key;
    return a.id < b.id;
  }

  #place(entry, pos) {
    this.#heap[pos] = entry;
    this.#index.set(entry.id, pos);
  }

  #siftUp(pos) {
    const entry = this.#heap[pos];
    let i = pos;
    while (i > 0) {
      const parentPos = (i - 1) >> 1;
      const parent = this.#heap[parentPos];
      if (!this.#above(entry, parent)) break;
      this.#place(parent, i);
      i = parentPos;
    }
    this.#place(entry, i);
    return i;
  }

  #siftDown(pos) {
    const entry = this.#heap[pos];
    const n = this.#heap.length;
    let i = pos;
    for (;;) {
      const left = 2 * i + 1;
      if (left >= n) break;
      const right = left + 1;
      let child = left;
      if (right < n && this.#above(this.#heap[right], this.#heap[left])) child = right;
      if (!this.#above(this.#heap[child], entry)) break;
      this.#place(this.#heap[child], i);
      i = child;
    }
    this.#place(entry, i);
    return i;
  }

  /** Inserts a NEW id. Throws on a duplicate id (use `upsert` / `updateKey` to change a key). */
  push(id, key) {
    this.#checkId(id);
    this.#checkKey(key);
    if (this.#index.has(id)) {
      throw new RangeError(`RoutePriorityQueue duplicate id: ${String(id).slice(0, 64)}`);
    }
    const pos = this.#heap.length;
    this.#heap.push({ id, key });
    this.#index.set(id, pos);
    this.#siftUp(pos);
    return this;
  }

  /** Removes and returns the highest-priority `{id, key}`, or null when empty. */
  pop() {
    const n = this.#heap.length;
    if (n === 0) return null;
    const top = this.#heap[0];
    const last = this.#heap.pop();
    this.#index.delete(top.id);
    if (n > 1) {
      this.#place(last, 0);
      this.#siftDown(0);
    }
    return { id: top.id, key: top.key };
  }

  /** Changes the key of an existing id. Returns false (no-op) when the id is absent. */
  updateKey(id, key) {
    this.#checkId(id);
    this.#checkKey(key);
    const pos = this.#index.get(id);
    if (pos === undefined) return false;
    const entry = this.#heap[pos];
    if (entry.key === key) return true;
    entry.key = key;
    const moved = this.#siftUp(pos);
    if (moved === pos) this.#siftDown(pos);
    return true;
  }

  /** Insert-or-update convenience. */
  upsert(id, key) {
    if (!this.updateKey(id, key)) this.push(id, key);
    return this;
  }

  /** Removes an id. Returns true when it was present. */
  remove(id) {
    this.#checkId(id);
    const pos = this.#index.get(id);
    if (pos === undefined) return false;
    const last = this.#heap.pop();
    this.#index.delete(id);
    if (pos < this.#heap.length) {
      this.#place(last, pos);
      const moved = this.#siftUp(pos);
      if (moved === pos) this.#siftDown(pos);
    }
    return true;
  }

  clear() {
    this.#heap = [];
    this.#index = new Map();
  }

  /** Non-destructive sorted copy (O(N log N); diagnostics and tests only). */
  toSortedArray() {
    return this.#heap
      .map((e) => ({ id: e.id, key: e.key }))
      .sort((a, b) => (a.key !== b.key ? (a.key > b.key ? -1 : 1) : a.id < b.id ? -1 : 1));
  }

  /** Throws if the heap-order invariant or the id->position index is inconsistent. */
  validate() {
    const n = this.#heap.length;
    if (this.#index.size !== n) throw new Error("index size mismatch");
    for (let i = 0; i < n; i++) {
      const e = this.#heap[i];
      if (this.#index.get(e.id) !== i) throw new Error(`index mismatch at ${i}`);
      if (i > 0) {
        const p = this.#heap[(i - 1) >> 1];
        const parentAbove = p.key > e.key || (p.key === e.key && p.id < e.id);
        if (!parentAbove) throw new Error(`heap order violated at ${i}`);
      }
    }
    return true;
  }
}

// -----------------------------------------------------------------------------
// Pool normalisation
// -----------------------------------------------------------------------------

function boundedId(value) {
  if (typeof value !== "string") return null;
  const s = value.trim();
  if (!s || s.length > MAX_ID_LEN) return null;
  return s;
}

function normalizeRate(rate) {
  if (rate == null) return { ok: true, rate: null };
  try {
    const num = toStrictBigInt(rate.num, "rateAtoB.num", { min: 1n });
    const den = toStrictBigInt(rate.den, "rateAtoB.den", { min: 1n });
    return { ok: true, rate: Object.freeze({ num, den }) };
  } catch {
    return { ok: false };
  }
}

/**
 * Validates one pool descriptor. Fails closed (never throws):
 *   { poolId, venue, mintA, mintB, tvlUsdMicros, feeRatePpm, rateAtoB?: {num, den}, programId?, name? }
 * `rateAtoB` = raw units of B received per raw unit of A BEFORE the pool fee (exact rational).
 */
export function normalizeGraphPool(raw) {
  if (!raw || typeof raw !== "object") return { ok: false, reason: "INVALID_POOL" };
  const poolId = boundedId(raw.poolId);
  const venue = boundedId(raw.venue);
  const mintA = boundedId(raw.mintA);
  const mintB = boundedId(raw.mintB);
  for (const v of [raw.venue, raw.poolId, raw.mintA, raw.mintB, raw.programId, raw.name]) {
    if (isBlockedProtocol(v)) return { ok: false, reason: "BLOCKED_PROTOCOL_DRIFT", poolId };
  }
  if (!poolId || !venue || !mintA || !mintB) return { ok: false, reason: "INVALID_POOL", poolId };
  if (mintA === mintB) return { ok: false, reason: "IDENTICAL_MINTS", poolId };
  let tvlUsdMicros;
  let feeRatePpm;
  try {
    tvlUsdMicros = toStrictBigInt(raw.tvlUsdMicros, "tvlUsdMicros", { min: 0n });
    feeRatePpm = toStrictBigInt(raw.feeRatePpm, "feeRatePpm", { min: 0n, max: PPM - 1n });
  } catch {
    return { ok: false, reason: "INVALID_POOL_NUMERICS", poolId };
  }
  const rate = normalizeRate(raw.rateAtoB);
  if (!rate.ok) return { ok: false, reason: "INVALID_POOL_RATE", poolId };
  return {
    ok: true,
    pool: {
      poolId,
      venue,
      mintA,
      mintB,
      tvlUsdMicros,
      feeRatePpm,
      rateAtoB: rate.rate,
    },
  };
}

function pairKey(a, b) {
  return a < b ? `${a}/${b}` : `${b}/${a}`;
}

function byTvlThenId(a, b) {
  if (a.tvlUsdMicros !== b.tvlUsdMicros) return a.tvlUsdMicros > b.tvlUsdMicros ? -1 : 1;
  return a.poolId < b.poolId ? -1 : a.poolId > b.poolId ? 1 : 0;
}

function normalizeTransferFees(input) {
  const out = new Map();
  if (!input) return out;
  const entries = input instanceof Map ? [...input] : Object.entries(input);
  for (const [mint, ppm] of entries) {
    const v = toStrictBigInt(ppm, `transferFeePpm[${String(mint).slice(0, 16)}]`, {
      min: 0n,
      max: PPM - 1n,
    });
    if (v > 0n) out.set(String(mint), v);
  }
  return out;
}

// -----------------------------------------------------------------------------
// Exact fee-adjusted spot pre-screen
// -----------------------------------------------------------------------------

/**
 * Exact BigInt evaluation of one cycle's fee-adjusted spot product.
 * Hop factor = rate * (1 - poolFee) * (1 - transferFee(from)) * (1 - transferFee(to)).
 * Returns `{ priced:false }` if any hop lacks a rate (fail closed), else
 * `{ priced:true, profitable, numerator, denominator, scoreScaled }` where
 * `profitable === (numerator > denominator)` exactly and
 * `scoreScaled = floor(numerator * 1e12 / denominator) - 1e12` (reporting / ordering only).
 */
export function evaluateCycleSpot(hops, poolsById, mintTransferFeePpm = new Map(), slackPpm = 0n) {
  let numerator = 1n;
  let denominator = 1n;
  for (const hop of hops) {
    const pool = poolsById.get(hop.poolId);
    if (!pool || !pool.rateAtoB) return { priced: false };
    const forward = hop.from === pool.mintA;
    const rateNum = forward ? pool.rateAtoB.num : pool.rateAtoB.den;
    const rateDen = forward ? pool.rateAtoB.den : pool.rateAtoB.num;
    const tfFrom = mintTransferFeePpm.get(hop.from) ?? 0n;
    const tfTo = mintTransferFeePpm.get(hop.to) ?? 0n;
    numerator *= rateNum * (PPM - pool.feeRatePpm) * (PPM - tfFrom) * (PPM - tfTo);
    denominator *= rateDen * PPM * PPM * PPM;
  }
  // slackPpm > 0 relaxes the screen for stale catalog prices: profitable iff N * (1e6 + slack) > D * 1e6.
  const profitable = numerator * (PPM + slackPpm) > denominator * PPM;
  const scoreScaled = (numerator * SCORE_SCALE) / denominator - SCORE_SCALE;
  return { priced: true, profitable, numerator, denominator, scoreScaled };
}

// -----------------------------------------------------------------------------
// Route graph
// -----------------------------------------------------------------------------

export class RouteGraph {
  /**
   * @param {object[]} pools raw pool descriptors (see `normalizeGraphPool`)
   * @param {object} options
   *   baseMint (required), minHops, maxHops, perPairTopN, maxEdgesPerMint, maxRoutesPerHopCount,
   *   maxRoutesPerFirstMint, maxExpansions, mintTransferFeePpm (Map|object), prescreenSlackPpm,
   *   maxPlausibleScoreScaled (BigInt|null; default null = spec-pure strict >1.0 screen). When set,
   *   fee-positive cycles whose spot edge exceeds it are IMPLAUSIBLE and never queued: a best-first queue
   *   ordered by raw spot edge would otherwise put the noisiest (stale / thin-pool) cycles first.
   */
  constructor(pools, options = {}) {
    const baseMint = boundedId(options.baseMint);
    if (!baseMint) throw new TypeError("RouteGraph requires a baseMint");
    if (isBlockedProtocol(baseMint)) throw new RangeError("RouteGraph baseMint is blocked (Drift)");
    this.baseMint = baseMint;
    const limits = { ...DEFAULT_GRAPH_LIMITS };
    for (const key of Object.keys(DEFAULT_GRAPH_LIMITS)) {
      if (options[key] !== undefined) limits[key] = Number(options[key]);
    }
    for (const [key, value] of Object.entries(limits)) {
      if (!Number.isSafeInteger(value) || value < 1) {
        throw new RangeError(`RouteGraph limit ${key} must be a positive safe integer`);
      }
    }
    if (limits.minHops < 2) throw new RangeError("RouteGraph minHops must be >= 2");
    if (limits.maxHops > 4) throw new RangeError("RouteGraph maxHops must be <= 4");
    if (limits.maxHops < limits.minHops) throw new RangeError("RouteGraph maxHops < minHops");
    this.limits = Object.freeze(limits);
    this.mintTransferFeePpm = normalizeTransferFees(options.mintTransferFeePpm);
    this.prescreenSlackPpm = toStrictBigInt(options.prescreenSlackPpm ?? 0n, "prescreenSlackPpm", {
      min: 0n,
      max: PPM,
    });

    this.maxPlausibleScoreScaled =
      options.maxPlausibleScoreScaled == null
        ? null
        : toStrictBigInt(options.maxPlausibleScoreScaled, "maxPlausibleScoreScaled", { min: 1n });

    this.poolsById = new Map();
    this.rejectedPools = [];
    this.stats = {
      inputPools: 0,
      acceptedPools: 0,
      blockedDriftPools: 0,
      invalidPools: 0,
      duplicatePools: 0,
      droppedByPairCap: 0,
      routePools: 0,
      structuralRoutes: 0,
      quotableRoutes: 0,
      feeNegativeRoutes: 0,
      unpricedRoutes: 0,
      implausibleRoutes: 0,
      droppedByHopCap: 0,
      droppedByFirstMintCap: 0,
      expansions: 0,
      truncated: false,
    };

    /** @type {Map<string, object>} */
    this.routes = new Map();
    /** @type {Map<string, Set<string>>} */
    this.byPool = new Map();
    this.queue = new RoutePriorityQueue();

    this.#build(Array.isArray(pools) ? pools : []);
  }

  #build(rawPools) {
    this.stats.inputPools = rawPools.length;
    const accepted = [];
    const seenIds = new Set();
    for (const raw of rawPools) {
      const res = normalizeGraphPool(raw);
      if (!res.ok) {
        if (res.reason === "BLOCKED_PROTOCOL_DRIFT") this.stats.blockedDriftPools += 1;
        else this.stats.invalidPools += 1;
        this.rejectedPools.push({ poolId: res.poolId ?? null, reason: res.reason });
        continue;
      }
      if (seenIds.has(res.pool.poolId)) {
        this.stats.duplicatePools += 1;
        this.rejectedPools.push({ poolId: res.pool.poolId, reason: "DUPLICATE_POOL_ID" });
        continue;
      }
      seenIds.add(res.pool.poolId);
      accepted.push(res.pool);
    }
    this.stats.acceptedPools = accepted.length;

    // Per-pair (across ALL venues) top-N by TVL; deterministic tie-break on poolId.
    const pairs = new Map();
    for (const pool of accepted) {
      const key = pairKey(pool.mintA, pool.mintB);
      const list = pairs.get(key) ?? [];
      list.push(pool);
      pairs.set(key, list);
    }
    const routePools = [];
    for (const key of [...pairs.keys()].sort()) {
      const list = pairs.get(key).sort(byTvlThenId);
      routePools.push(...list.slice(0, this.limits.perPairTopN));
      this.stats.droppedByPairCap += Math.max(0, list.length - this.limits.perPairTopN);
    }
    for (const pool of routePools) this.poolsById.set(pool.poolId, pool);
    this.stats.routePools = routePools.length;

    // Directed edges, TVL-ordered, degree-capped per mint.
    const edges = new Map();
    for (const pool of routePools.slice().sort(byTvlThenId)) {
      for (const [from, to] of [
        [pool.mintA, pool.mintB],
        [pool.mintB, pool.mintA],
      ]) {
        const list = edges.get(from) ?? [];
        if (list.length < this.limits.maxEdgesPerMint) {
          list.push(Object.freeze({ poolId: pool.poolId, venue: pool.venue, from, to }));
          edges.set(from, list);
        }
      }
    }
    this.edges = edges;

    const routeCountByHops = new Map();
    const routeCountByFirstMint = new Map();
    const { minHops, maxHops } = this.limits;
    const walk = (mint, hops, usedPools, seenMints) => {
      for (const edge of edges.get(mint) ?? []) {
        if (this.stats.expansions >= this.limits.maxExpansions) {
          this.stats.truncated = true;
          return;
        }
        this.stats.expansions += 1;
        if (usedPools.has(edge.poolId)) continue;
        const path = [...hops, edge];
        if (edge.to === this.baseMint) {
          if (path.length >= minHops) this.#emit(path, routeCountByHops, routeCountByFirstMint);
        } else if (path.length < maxHops && !seenMints.has(edge.to)) {
          usedPools.add(edge.poolId);
          seenMints.add(edge.to);
          walk(edge.to, path, usedPools, seenMints);
          seenMints.delete(edge.to);
          usedPools.delete(edge.poolId);
        }
      }
    };
    walk(this.baseMint, [], new Set(), new Set([this.baseMint]));
  }

  #emit(path, routeCountByHops, routeCountByFirstMint) {
    const hopCount = path.length;
    const hopCount0 = routeCountByHops.get(hopCount) ?? 0;
    if (hopCount0 >= this.limits.maxRoutesPerHopCount) {
      this.stats.droppedByHopCap += 1;
      return;
    }
    const firstMintKey = `${hopCount}/${path[0].to}`;
    const firstMintCount = routeCountByFirstMint.get(firstMintKey) ?? 0;
    if (firstMintCount >= this.limits.maxRoutesPerFirstMint) {
      this.stats.droppedByFirstMintCap += 1;
      return;
    }
    const id = path.map((h) => h.poolId).join("/");
    const route = {
      id,
      hopCount,
      baseMint: this.baseMint,
      poolIds: path.map((h) => h.poolId),
      hops: path,
      status: ROUTE_STATUS.UNPRICED,
      scoreScaled: null,
      counted: false,
    };
    routeCountByHops.set(hopCount, hopCount0 + 1);
    routeCountByFirstMint.set(firstMintKey, firstMintCount + 1);
    this.routes.set(id, route);
    this.stats.structuralRoutes += 1;
    for (const hop of path) {
      const set = this.byPool.get(hop.poolId) ?? new Set();
      set.add(id);
      this.byPool.set(hop.poolId, set);
    }
    this.#screen(route);
  }

  /** Re-runs the exact pre-screen for one route and keeps the quoting queue consistent. */
  #screen(route) {
    const prev = route.status;
    const ev = evaluateCycleSpot(
      route.hops,
      this.poolsById,
      this.mintTransferFeePpm,
      this.prescreenSlackPpm,
    );
    let next;
    if (!ev.priced) {
      next = ROUTE_STATUS.UNPRICED;
      route.scoreScaled = null;
    } else if (ev.profitable) {
      route.scoreScaled = ev.scoreScaled;
      next =
        this.maxPlausibleScoreScaled !== null && ev.scoreScaled > this.maxPlausibleScoreScaled
          ? ROUTE_STATUS.IMPLAUSIBLE
          : ROUTE_STATUS.QUOTABLE;
    } else {
      next = ROUTE_STATUS.FEE_NEGATIVE;
      route.scoreScaled = ev.scoreScaled;
    }
    route.status = next;

    if (next === ROUTE_STATUS.QUOTABLE) this.queue.upsert(route.id, route.scoreScaled);
    else this.queue.remove(route.id);

    // Counters (recomputed incrementally so repricing keeps them exact).
    const bump = (status, d) => {
      if (status === ROUTE_STATUS.QUOTABLE) this.stats.quotableRoutes += d;
      else if (status === ROUTE_STATUS.FEE_NEGATIVE) this.stats.feeNegativeRoutes += d;
      else if (status === ROUTE_STATUS.UNPRICED) this.stats.unpricedRoutes += d;
      else if (status === ROUTE_STATUS.IMPLAUSIBLE) this.stats.implausibleRoutes += d;
    };
    if (prev !== next || !route.counted) {
      if (route.counted) bump(prev, -1);
      bump(next, 1);
      route.counted = true;
    }
    return next;
  }

  /**
   * Applies a price / fee update to one pool and re-screens ONLY the routes through it, using
   * O(log N) heap `updateKey` / `push` / `remove` (no whole-queue re-sort).
   * `patch`: `{ rateAtoB?: {num, den} | null, feeRatePpm?: bigint }`.
   */
  updatePool(poolId, patch = {}) {
    const pool = this.poolsById.get(poolId);
    if (!pool) return { poolId, found: false, affected: 0 };
    const next = { ...pool };
    if ("rateAtoB" in patch) {
      const r = normalizeRate(patch.rateAtoB);
      if (!r.ok) throw new RangeError("updatePool: invalid rateAtoB");
      next.rateAtoB = r.rate;
    }
    if (patch.feeRatePpm !== undefined) {
      next.feeRatePpm = toStrictBigInt(patch.feeRatePpm, "feeRatePpm", { min: 0n, max: PPM - 1n });
    }
    this.poolsById.set(poolId, next);
    let affected = 0;
    for (const routeId of this.byPool.get(poolId) ?? []) {
      const route = this.routes.get(routeId);
      if (!route) continue;
      this.#screen(route);
      affected += 1;
    }
    return { poolId, found: true, affected };
  }

  /** Quotable routes best-first (non-destructive; O(Q log Q)). */
  quotable(limit = Infinity) {
    return this.queue
      .toSortedArray()
      .slice(0, limit)
      .map(({ id }) => this.routes.get(id));
  }

  /** Pops the best quotable route out of the queue (consumer takes ownership of quoting it). */
  popBest() {
    const top = this.queue.pop();
    return top ? this.routes.get(top.id) : null;
  }

  summary() {
    const byHopCount = {};
    for (const route of this.routes.values()) {
      const slot = (byHopCount[route.hopCount] ??= { structural: 0, quotable: 0 });
      slot.structural += 1;
      if (route.status === ROUTE_STATUS.QUOTABLE) slot.quotable += 1;
    }
    return {
      baseMint: this.baseMint,
      ...this.stats,
      queueSize: this.queue.size,
      byHopCount,
    };
  }
}

/** Convenience wrapper. */
export function buildRouteGraph(pools, options = {}) {
  return new RouteGraph(pools, options);
}
