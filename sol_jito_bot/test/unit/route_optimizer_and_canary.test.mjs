import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import test from "node:test";
import { Worker } from "node:worker_threads";

import {
  BEAM_MAX_HOPS,
  BoundedDecodeCache,
  DECODE_CACHE_MAX_ENTRIES,
  DECODE_CACHE_MAX_ESTIMATED_BYTES,
  DeterministicFailureCache,
  EXACT_HOP_QUOTE_CACHE_MAX_ENTRIES,
  ExactHopQuoteCache,
  KAMINO_FRACTION_ONE_SF,
  RouteDependencyIndex,
  RoutePriorityQueue,
  SOLANA_MAINNET_GENESIS_HASH,
  U64_MAX,
  WrongSolanaClusterError,
  canonicalDependencyContentDigest,
  compareRoutePriority,
  evaluateKaminoReserveFlash,
  exactHopQuoteKey,
  hasRelevantDependencyUpdate,
  isCompactHopQuoteKey,
  isKaminoReserveFlashEnabled,
  searchLiquidityAwareRoute,
  shouldSkipDeterministicFailure,
  stripSensitiveWorkerEnv,
  verifySolanaMainnetGenesis,
} from "../../route_optimizer_cache.mjs";
import {
  BENCHMARK_GATE_SCHEMA,
  JUPITER_QUOTE_URL,
  JUPITER_ROUTE_DISCRIMINATORS,
  JUPITER_V6_PROGRAM_ID,
  JupiterGuardError,
  MAX_PEAK_RSS_BYTES,
  ONE_USDC_ATOMIC,
  USDC_MINT,
  WSOL_MINT,
  checkJupiterV6SwapInstruction,
  computeLatestEventLatencies,
  computeOneUsdcCanaryCap,
  createJupiterExternalQuoter,
  evaluateThirtyMinBenchmarkGate,
  nearestRankPercentile,
  queueDepthSlope,
  runLocalVsExternalQuoteParity,
  summarizeLatencyObservations,
  validateJupiterV6SwapInstruction,
} from "../../quote_parity_and_canary.mjs";
import {
  BlockedProtocolError,
  DRIFT_PROGRAM_ID,
  LiveArmViolationError,
  createSolanaReadOnlyRpcClient,
} from "../../sol_rpc_safety.mjs";

const SRC_CACHE = fs.readFileSync(new URL("../../route_optimizer_cache.mjs", import.meta.url), "utf8");
const SRC_CANARY = fs.readFileSync(new URL("../../quote_parity_and_canary.mjs", import.meta.url), "utf8");

const DISARMED = Object.freeze({ SOL_JITO_LIVE_ARMED: "0" });

// -----------------------------------------------------------------------------
// Fixtures
// -----------------------------------------------------------------------------

const hash = (ch) => ch.repeat(64);
const dep = (address, ch = "a", extra = {}) => ({
  address,
  dataSha256: hash(ch),
  owner: "OwnerProgram11111111111111111111111111111",
  slot: 100,
  updatedAt: 1,
  ...extra,
});
const hopDesc = (over = {}) => ({
  hopId: "PoolAAAA",
  direction: "AtoB",
  amountIn: 1_000_000n,
  dependencies: [dep("PoolAAAA", "a"), dep("TickArray1", "b")],
  freshnessState: "fresh",
  ...over,
});

function mulberry32(seed) {
  let s = seed >>> 0;
  return () => {
    s = (s + 0x6d2b79f5) >>> 0;
    let t = s;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

// =============================================================================
// 1. BoundedDecodeCache
// =============================================================================

test("decode cache: defaults are 4096 entries / 96 MiB and weight = max(4096, bytes*12)", () => {
  const cache = new BoundedDecodeCache();
  const stats = cache.stats();
  assert.equal(stats.maxEntries, 4096);
  assert.equal(stats.maxEntries, DECODE_CACHE_MAX_ENTRIES);
  assert.equal(stats.maxEstimatedBytes, 96 * 1024 * 1024);
  assert.equal(stats.maxEstimatedBytes, DECODE_CACHE_MAX_ESTIMATED_BYTES);

  cache.decode(Buffer.alloc(10), "k", () => 1);
  assert.equal(cache.stats().estimatedBytes, 4096, "tiny buffers floor at 4096");
  cache.decode(Buffer.alloc(1000), "k", () => 1);
  assert.equal(cache.stats().estimatedBytes, 4096 + 12_000);
  assert.equal(BoundedDecodeCache.weightOf(Buffer.alloc(1_000_000)), 12_000_000);
});

test("decode cache: hits/misses are keyed on buffer identity + decoder key", () => {
  const cache = new BoundedDecodeCache();
  const buf = Buffer.from("account-bytes");
  let decodes = 0;
  const decoder = () => ({ n: ++decodes });

  const first = cache.decode(buf, "whirlpool", decoder);
  const second = cache.decode(buf, "whirlpool", decoder);
  assert.equal(first, second, "same buffer + key returns the cached object");
  assert.equal(decodes, 1);

  cache.decode(buf, "clmm", decoder); // new key on the same buffer = a miss
  cache.decode(Buffer.from("account-bytes"), "whirlpool", decoder); // equal bytes, different object = miss
  assert.equal(decodes, 3);

  const stats = cache.stats();
  assert.equal(stats.hits, 1);
  assert.equal(stats.misses, 3);
  assert.equal(stats.hitRate, 0.25);
});

test("decode cache: LRU eviction by entry count with recency refresh", () => {
  const cache = new BoundedDecodeCache({ maxEntries: 3, maxEstimatedBytes: 10 ** 9 });
  const [a, b, c, d] = [1, 2, 3, 4].map((n) => Buffer.from([n]));
  cache.decode(a, "k", () => "A");
  cache.decode(b, "k", () => "B");
  cache.decode(c, "k", () => "C");
  cache.decode(a, "k", () => "A2"); // refresh A => B is now the oldest
  cache.decode(d, "k", () => "D");

  assert.equal(cache.has(b, "k"), false, "oldest (B) evicted");
  assert.equal(cache.has(a, "k"), true, "recently used (A) survives");
  assert.equal(cache.has(c, "k"), true);
  assert.equal(cache.has(d, "k"), true);
  const stats = cache.stats();
  assert.equal(stats.entries, 3);
  assert.equal(stats.evictions, 1);
});

test("decode cache: bounded by estimated bytes independently of entry count", () => {
  // Each 4 KiB buffer weighs 49,152 bytes; a 100,000-byte budget fits only two.
  const cache = new BoundedDecodeCache({ maxEntries: 1000, maxEstimatedBytes: 100_000 });
  const bufs = Array.from({ length: 5 }, () => Buffer.alloc(4096));
  for (const buf of bufs) cache.decode(buf, "k", () => "x");
  const stats = cache.stats();
  assert.equal(stats.entries, 2);
  assert.equal(stats.estimatedBytes, 2 * 49_152);
  assert.ok(stats.estimatedBytes <= 100_000);
  assert.equal(stats.evictions, 3);
  assert.equal(cache.has(bufs[0], "k"), false);
  assert.equal(cache.has(bufs[4], "k"), true);
});

test("decode cache: a single over-budget buffer is returned but never retained", () => {
  const cache = new BoundedDecodeCache({ maxEntries: 10, maxEstimatedBytes: 10_000 });
  const huge = Buffer.alloc(4096); // weight 49,152 > 10,000
  assert.equal(cache.decode(huge, "k", () => 42), 42);
  assert.equal(cache.stats().entries, 0);
  assert.equal(cache.stats().estimatedBytes, 0);
});

test("decode cache: a throwing decoder caches nothing; re-entrant decoders are safe", () => {
  const cache = new BoundedDecodeCache();
  const buf = Buffer.from([9]);
  assert.throws(() => cache.decode(buf, "k", () => { throw new Error("bad layout"); }), /bad layout/);
  assert.equal(cache.has(buf, "k"), false);

  const inner = Buffer.from([1, 2]);
  const outerValue = cache.decode(buf, "outer", () => cache.decode(inner, "inner", () => 7) + 1);
  assert.equal(outerValue, 8);
  assert.equal(cache.has(inner, "inner"), true);
  assert.equal(cache.has(buf, "outer"), true);

  assert.throws(() => cache.decode("not-a-buffer", "k", () => 1), TypeError);
  assert.throws(() => cache.decode(buf, "", () => 1), TypeError);
  assert.throws(() => cache.decode(buf, "k", null), TypeError);
  assert.throws(() => new BoundedDecodeCache({ maxEntries: 0 }), RangeError);
});

// =============================================================================
// 2. ExactHopQuoteCache
// =============================================================================

test("exact hop quote key: compact 43-char base64url SHA-256, order-insensitive over dependencies", () => {
  const key = exactHopQuoteKey(hopDesc());
  assert.equal(key.length, 43);
  assert.match(key, /^[A-Za-z0-9_-]{43}$/);
  assert.equal(isCompactHopQuoteKey(key), true);
  assert.equal(isCompactHopQuoteKey(`${key}=`), false);

  const reordered = exactHopQuoteKey(hopDesc({ dependencies: [dep("TickArray1", "b"), dep("PoolAAAA", "a")] }));
  assert.equal(reordered, key, "dependency order must not matter");
  assert.equal(exactHopQuoteKey(hopDesc({ amountIn: "1000000" })), key, "bigint and string amounts agree");
  assert.equal(exactHopQuoteKey(hopDesc({ amountIn: 1_000_000 })), key, "safe-integer number agrees");

  const distinct = new Set([
    key,
    exactHopQuoteKey(hopDesc({ hopId: "PoolBBBB" })),
    exactHopQuoteKey(hopDesc({ direction: "BtoA" })),
    exactHopQuoteKey(hopDesc({ amountIn: 1_000_001n })),
    exactHopQuoteKey(hopDesc({ freshnessState: "stale" })),
    exactHopQuoteKey(hopDesc({ dependencies: [dep("PoolAAAA", "a"), dep("TickArray1", "c")] })),
  ]);
  assert.equal(distinct.size, 6, "every key component participates in the digest");
});

test("exact hop quote cache: slot-only refreshes PRESERVE hits", () => {
  const cache = new ExactHopQuoteCache();
  cache.set(hopDesc(), 123n);

  const refreshed = hopDesc({
    dependencies: [
      dep("PoolAAAA", "a", { slot: 99_999, updatedAt: 987_654 }), // same bytes, newer slot
      dep("TickArray1", "b", { slot: 99_998, updatedAt: 987_655 }),
    ],
  });
  const hit = cache.get(refreshed);
  assert.equal(hit.hit, true);
  assert.equal(hit.value, 123n);
  assert.equal(cache.stats().hits, 1);
  assert.equal(cache.stats().misses, 0);
});

test("exact hop quote cache: content changes and freshness-boundary changes invalidate immediately", () => {
  const cache = new ExactHopQuoteCache();
  cache.set(hopDesc(), 123n);

  const changedContent = hopDesc({ dependencies: [dep("PoolAAAA", "a"), dep("TickArray1", "f")] });
  assert.equal(cache.get(changedContent).hit, false, "tick-array bytes changed");

  const changedOwner = hopDesc({ dependencies: [dep("PoolAAAA", "a", { owner: "OtherOwner" }), dep("TickArray1", "b")] });
  assert.equal(cache.get(changedOwner).hit, false, "owner changed");

  const nowMissing = hopDesc({ dependencies: [dep("PoolAAAA", "a"), { address: "TickArray1", missing: true }] });
  assert.equal(cache.get(nowMissing).hit, false, "account vanished");

  assert.equal(cache.get(hopDesc({ freshnessState: "stale" })).hit, false, "freshness boundary crossed");
  assert.equal(cache.get(hopDesc({ amountIn: 1_000_001n })).hit, false, "different exact amount");
  assert.equal(cache.get(hopDesc({ direction: "BtoA" })).hit, false, "other direction");
  assert.equal(cache.get(hopDesc()).hit, true, "the original version is still servable");
});

test("exact hop quote cache: a superseded content version is purged on re-quote", () => {
  const cache = new ExactHopQuoteCache();
  const v1 = hopDesc();
  const v2 = hopDesc({ dependencies: [dep("PoolAAAA", "d"), dep("TickArray1", "b")] });
  cache.set(v1, 1n);
  cache.set(hopDesc({ amountIn: 2_000_000n }), 5n); // unrelated lane
  assert.equal(cache.size, 2);

  cache.set(v2, 2n);
  assert.equal(cache.size, 2, "v1 lane entry replaced, other lane untouched");
  assert.equal(cache.stats().supersededPurged, 1);
  assert.equal(cache.get(v1).hit, false, "dead version cannot be served");
  assert.equal(cache.get(v2).value, 2n);

  // Re-setting the identical key (slot-only refresh) is NOT a supersede.
  cache.set(v2, 3n);
  assert.equal(cache.stats().supersededPurged, 1);
});

test("exact hop quote cache: default capacity is 50,000 and LRU eviction is exact", () => {
  assert.equal(new ExactHopQuoteCache().stats().maxEntries, 50_000);
  assert.equal(EXACT_HOP_QUOTE_CACHE_MAX_ENTRIES, 50_000);

  const cache = new ExactHopQuoteCache({ maxEntries: 3 });
  const d = (n) => hopDesc({ amountIn: BigInt(n) });
  cache.set(d(1), "a");
  cache.set(d(2), "b");
  cache.set(d(3), "c");
  assert.equal(cache.get(d(1)).hit, true); // refresh 1 => 2 is oldest
  cache.set(d(4), "d");
  assert.equal(cache.get(d(2)).hit, false, "LRU victim evicted");
  assert.equal(cache.get(d(1)).hit, true);
  assert.equal(cache.get(d(3)).hit, true);
  assert.equal(cache.get(d(4)).hit, true);
  assert.equal(cache.size, 3);
  assert.equal(cache.stats().evictions, 1);
});

test("exact hop quote cache: getOrCompute computes once, stores null, rejects async/undefined", () => {
  const cache = new ExactHopQuoteCache();
  let calls = 0;
  const compute = () => { calls += 1; return 77n; };
  assert.deepEqual(
    (({ hit, value }) => ({ hit, value }))(cache.getOrCompute(hopDesc(), compute)),
    { hit: false, value: 77n },
  );
  assert.equal(cache.getOrCompute(hopDesc(), compute).hit, true);
  assert.equal(calls, 1);

  cache.set(hopDesc({ amountIn: 5n }), null);
  const nullHit = cache.get(hopDesc({ amountIn: 5n }));
  assert.equal(nullHit.hit, true, "a stored null ('no quote') is still a hit");
  assert.equal(nullHit.value, null);

  assert.throws(() => cache.getOrCompute(hopDesc({ amountIn: 6n }), async () => 1n), TypeError);
  assert.throws(() => cache.getOrCompute(hopDesc({ amountIn: 7n }), () => { throw new Error("boom"); }), /boom/);
  assert.equal(cache.get(hopDesc({ amountIn: 7n })).hit, false, "throwing compute cached nothing");
  assert.throws(() => cache.set(hopDesc({ amountIn: 8n }), undefined), TypeError);
});

test("exact hop quote cache: malformed descriptors fail closed", () => {
  const cache = new ExactHopQuoteCache();
  assert.throws(() => cache.get(hopDesc({ amountIn: 0n })), RangeError);
  assert.throws(() => cache.get(hopDesc({ amountIn: -5n })), RangeError);
  assert.throws(() => cache.get(hopDesc({ amountIn: 1.5 })), RangeError);
  assert.throws(() => cache.get(hopDesc({ hopId: "" })), TypeError);
  assert.throws(() => cache.get(hopDesc({ freshnessState: "" })), TypeError);
  assert.throws(() => cache.get(hopDesc({ dependencies: [{ address: "X", dataSha256: "nothex" }] })), TypeError);
  assert.throws(() => cache.get(hopDesc({ dependencies: "nope" })), TypeError);
  assert.throws(
    () => cache.get(hopDesc({ dependencies: [dep("X", "a"), dep("X", "b")] })),
    /conflicting duplicate dependency/,
  );
  // Identical duplicates are harmless and deduplicated.
  assert.equal(
    cache.keyFor(hopDesc({ dependencies: [dep("X", "a"), dep("X", "a")] })),
    cache.keyFor(hopDesc({ dependencies: [dep("X", "a")] })),
  );
});

// =============================================================================
// 3. DeterministicFailureCache
// =============================================================================

test("deterministic failure: skip ONLY while the exact dependency content digest is unchanged", () => {
  const cache = new DeterministicFailureCache();
  const v1 = canonicalDependencyContentDigest([dep("Pool", "a"), dep("Tick", "b")]);
  assert.equal(cache.record("route-1", v1, { reason: "TICK_RANGE_NOT_COVERED" }), true);

  assert.equal(cache.shouldSkip("route-1", v1), true, "same content: skip the re-quote");

  const slotOnly = canonicalDependencyContentDigest([
    dep("Pool", "a", { slot: 5 }),
    dep("Tick", "b", { slot: 6, updatedAt: 999 }),
  ]);
  assert.equal(slotOnly, v1, "slot-only refresh keeps the content digest");
  assert.equal(cache.shouldSkip("route-1", slotOnly), true);

  const v2 = canonicalDependencyContentDigest([dep("Pool", "a"), dep("Tick", "c")]);
  assert.notEqual(v2, v1);
  assert.equal(cache.shouldSkip("route-1", v2), false, "content changed: must re-quote");
  assert.equal(cache.size, 0, "stale verdict is dropped");
  assert.equal(cache.shouldSkip("route-1", v1), false, "and does not resurrect");

  assert.equal(cache.shouldSkip("never-seen", v1), false);
  const stats = cache.stats();
  assert.equal(stats.skips, 2);
  assert.equal(stats.versionChanges, 1);
});

test("deterministic failure: shouldSkipDeterministicFailure truth table and non-deterministic refusal", () => {
  assert.equal(shouldSkipDeterministicFailure("v1", "v1"), true);
  assert.equal(shouldSkipDeterministicFailure("v1", "v2"), false);
  assert.equal(shouldSkipDeterministicFailure(undefined, "v1"), false);
  assert.equal(shouldSkipDeterministicFailure("v1", undefined), false);
  assert.equal(shouldSkipDeterministicFailure("", ""), false);
  assert.equal(shouldSkipDeterministicFailure(null, null), false);

  const cache = new DeterministicFailureCache();
  for (const reason of ["STALE_POOL_SNAPSHOT", "rpc timeout", "hydration pending", "HTTP 429 rate limit"]) {
    assert.equal(cache.record("r", "v1", { reason }), false, `${reason} is not content-deterministic`);
    assert.equal(cache.shouldSkip("r", "v1"), false);
  }
  assert.equal(cache.stats().refusedNonDeterministic, 4);
});

test("deterministic failure: bounded and a later non-deterministic result clears an old verdict", () => {
  const cache = new DeterministicFailureCache({ maxEntries: 2 });
  cache.record("a", "v", { reason: "UNSUPPORTED_EXTENSION" });
  cache.record("b", "v", { reason: "UNSUPPORTED_EXTENSION" });
  cache.record("c", "v", { reason: "UNSUPPORTED_EXTENSION" });
  assert.equal(cache.size, 2);
  assert.equal(cache.shouldSkip("a", "v"), false, "oldest evicted");
  assert.equal(cache.stats().evictions, 1);

  cache.record("b", "v", { reason: "UNSUPPORTED_EXTENSION" });
  cache.record("b", "v", { reason: "stale snapshot" });
  assert.equal(cache.shouldSkip("b", "v"), false);
});

// =============================================================================
// 4. Selective account-level invalidation
// =============================================================================

test("hasRelevantDependencyUpdate: only routes depending on the updated account are affected", () => {
  const deps = ["PoolA", "TickA", "MintA"];
  assert.equal(hasRelevantDependencyUpdate(deps, new Set(["TickA"])), true);
  assert.equal(hasRelevantDependencyUpdate(deps, ["Other1", "Other2"]), false, "unrelated update");
  assert.equal(hasRelevantDependencyUpdate(deps, []), false);
  assert.equal(hasRelevantDependencyUpdate(deps, new Set()), false);
  assert.equal(hasRelevantDependencyUpdate(deps, null), false);
  assert.equal(hasRelevantDependencyUpdate([], ["PoolA"]), false);
  assert.equal(hasRelevantDependencyUpdate([{ address: "PoolA" }], (function* () { yield "PoolA"; })()), true);
  assert.equal(hasRelevantDependencyUpdate(deps, ["poola"]), false, "addresses are case-sensitive");
  assert.equal(hasRelevantDependencyUpdate(["P", "o"], "PoolA"), false, "a bare string is one address, not characters");
  assert.equal(hasRelevantDependencyUpdate(deps, "TickA"), true);
});

test("RouteDependencyIndex: unrelated updates never touch unaffected routes", () => {
  const index = new RouteDependencyIndex();
  index.register("r1", ["PoolA", "TickA"]);
  index.register("r2", ["PoolB", "TickA"]);
  index.register("r3", [{ address: "PoolC" }]);
  assert.equal(index.size, 3);

  assert.deepEqual([...index.routesAffectedBy(["TickA"])].sort(), ["r1", "r2"]);
  assert.deepEqual([...index.routesAffectedBy(["PoolC"])], ["r3"]);
  assert.equal(index.routesAffectedBy(["Unrelated1", "Unrelated2"]).size, 0, "unrelated accounts affect nothing");
  assert.equal(index.routesAffectedBy(null).size, 0);
  assert.deepEqual([...index.routesAffectedBy("PoolC")], ["r3"], "a bare string is one address");
  assert.equal(index.routesAffectedBy("P").size, 0, "not split into characters");

  index.register("r1", ["PoolZ"]); // re-register replaces old dependencies
  assert.deepEqual([...index.routesAffectedBy(["TickA"])], ["r2"]);
  assert.deepEqual([...index.routesAffectedBy(["PoolZ"])], ["r1"]);

  assert.equal(index.unregister("r2"), true);
  assert.equal(index.unregister("r2"), false);
  assert.equal(index.routesAffectedBy(["TickA"]).size, 0);
  assert.throws(() => index.register("r4", [42]), TypeError);
});

// =============================================================================
// 5. compareRoutePriority + RoutePriorityQueue
// =============================================================================

test("compareRoutePriority: hydration first, then executable, least-recently-served, liquidity, effective spot, FIFO", () => {
  const base = { hydration: 1, executable: true, lastServed: 10, liquidity: 100, spot: 1.0, receivedAt: 5 };
  const order = (patchA, patchB) => compareRoutePriority({ ...base, ...patchA }, { ...base, ...patchB });

  assert.ok(order({ hydration: 1 }, { hydration: 0.5 }) < 0, "fully hydrated leads");
  assert.ok(order({ hydration: 0.5, executable: true, lastServed: 99 }, { hydration: 0.4 }) < 0, "hydration beats everything below");
  assert.ok(order({ executable: true }, { executable: false }) < 0);
  assert.ok(order({ lastServed: 1 }, { lastServed: 9 }) < 0, "least recently served wins");
  assert.ok(order({ lastServed: 1, liquidity: 1 }, { lastServed: 9, liquidity: 10 ** 9 }) < 0, "fairness beats liquidity");
  assert.ok(order({ liquidity: 500 }, { liquidity: 100 }) < 0);
  assert.ok(order({ spot: 1.2 }, { spot: 1.1 }) < 0);
  assert.ok(order({ spot: 1.0, effectiveSpot: 1.3 }, { spot: 1.2 }) < 0, "effectiveSpot overrides raw spot");
  assert.ok(order({ receivedAt: 1 }, { receivedAt: 9 }) < 0, "FIFO tie-break");
  assert.ok(order({ receivedAt: undefined, time: { receivedAt: 1 } }, { receivedAt: 9 }) < 0, "nested time.receivedAt");
  assert.equal(order({}, {}), 0);
  assert.ok(order({ liquidity: 7n }, { liquidity: 5n }) < 0, "bigint liquidity compares exactly");
});

test("compareRoutePriority: NaN / missing fields can never poison the ordering", () => {
  const rnd = mulberry32(42);
  const wild = [undefined, null, Number.NaN, Infinity, -Infinity, 0, 1, 2.5, 7n];
  const items = Array.from({ length: 200 }, (_, i) => ({
    route: { id: `r${i}` },
    hydration: wild[Math.floor(rnd() * wild.length)],
    executable: rnd() > 0.5,
    lastServed: wild[Math.floor(rnd() * wild.length)],
    liquidity: wild[Math.floor(rnd() * wild.length)],
    spot: wild[Math.floor(rnd() * wild.length)],
    effectiveSpot: wild[Math.floor(rnd() * wild.length)],
    receivedAt: i,
  }));
  for (let n = 0; n < 4000; n++) {
    const a = items[Math.floor(rnd() * items.length)];
    const b = items[Math.floor(rnd() * items.length)];
    const ab = compareRoutePriority(a, b);
    const ba = compareRoutePriority(b, a);
    assert.ok(Number.isFinite(ab) && Number.isFinite(ba), "comparator must always return a finite number");
    assert.equal(Math.sign(ab) + Math.sign(ba), 0, "antisymmetric");
  }
  assert.doesNotThrow(() => [...items].sort(compareRoutePriority));
});

test("RoutePriorityQueue: serves routes in fairness rotation (no monopoly by a hot route)", () => {
  const queue = new RoutePriorityQueue();
  const make = (id, lastServed, receivedAt) => ({ route: { id }, hydration: 1, executable: true, lastServed, liquidity: id === "hot" ? 10 ** 9 : 1, spot: 1, receivedAt });
  queue.set(make("hot", 0, 1));
  queue.set(make("cold-1", 0, 2));
  queue.set(make("cold-2", 0, 3));

  const served = [];
  let tick = 1;
  for (let i = 0; i < 6; i++) {
    const next = queue.pop();
    served.push(next.route.id);
    queue.set({ ...next, lastServed: tick++, receivedAt: 100 + i }); // re-queued after being served
  }
  assert.deepEqual(served, ["hot", "cold-1", "cold-2", "hot", "cold-1", "cold-2"]);
});

test("RoutePriorityQueue: matches a sorted model under random set/delete/pop, one entry per route", () => {
  const rnd = mulberry32(2026);
  const queue = new RoutePriorityQueue();
  const model = new Map();
  let stamp = 0;
  const randomItem = (id) => ({
    route: { id },
    hydration: Math.floor(rnd() * 3),
    executable: rnd() > 0.5,
    lastServed: Math.floor(rnd() * 20),
    liquidity: Math.floor(rnd() * 50),
    spot: Math.floor(rnd() * 10) / 10,
    receivedAt: ++stamp, // unique => total order, no ties
  });
  for (let op = 0; op < 4000; op++) {
    const roll = rnd();
    const id = `route-${Math.floor(rnd() * 60)}`;
    if (roll < 0.55) {
      const item = randomItem(id);
      assert.equal(queue.set(item), true);
      model.set(id, item);
    } else if (roll < 0.7) {
      assert.equal(queue.delete(id), model.delete(id));
    } else {
      const popped = queue.pop();
      if (model.size === 0) {
        assert.equal(popped, undefined);
      } else {
        const expected = [...model.values()].sort(compareRoutePriority)[0];
        assert.equal(popped.route.id, expected.route.id);
        model.delete(expected.route.id);
      }
    }
    assert.equal(queue.size, model.size, "exactly one heap entry per route");
    assert.equal(queue.has(id), model.has(id));
  }
});

test("RoutePriorityQueue: bounded, fail-closed when full, but existing routes can still be re-prioritised", () => {
  const queue = new RoutePriorityQueue({ maxSize: 2 });
  assert.equal(queue.set({ route: { id: "a" }, hydration: 1 }), true);
  assert.equal(queue.set({ route: { id: "b" }, hydration: 1 }), true);
  assert.equal(queue.set({ route: { id: "c" }, hydration: 1 }), false);
  assert.equal(queue.rejectedFull, 1);
  assert.equal(queue.set({ route: { id: "a" }, hydration: 5 }), true, "update of an existing route is allowed");
  assert.equal(queue.peek().route.id, "a");
  assert.equal(queue.size, 2);
  queue.clear();
  assert.equal(queue.size, 0);
  assert.throws(() => queue.set({ hydration: 1 }), TypeError);
});

// =============================================================================
// 6. searchLiquidityAwareRoute (bounded beam search)
// =============================================================================

const SOL = "So11111111111111111111111111111111111111112";
const hop = (id, from, to, liquidity = 1_000n, venue = "Orca") => ({ pool: { id, venue, liquidity }, from, to });

/** quote = amount * num / den, exact BigInt, from a rate table. */
function rateQuote(rates, calls = []) {
  return (h, amount) => {
    calls.push(h.pool.id);
    const rate = rates[h.pool.id];
    if (!rate) return null;
    return (amount * rate[0]) / rate[1];
  };
}
const haircut = (x, slip = 2n) => (x * (10_000n - slip)) / 10_000n;

test("beam search: discovers a profitable pool combination omitted from the fixed route index", () => {
  const A = hop("poolA", SOL, "USDC");
  const B = hop("poolB", SOL, "USDC");
  const C = hop("poolC", "USDC", SOL);
  const D = hop("poolD", "USDC", SOL);
  const rates = { poolA: [1000n, 1n], poolB: [1010n, 1n], poolC: [1n, 1005n], poolD: [1n, 1000n] };
  const input = 1_000_000_000n;

  // The fixed index only knows A -> C, which loses money.
  const fixed = searchLiquidityAwareRoute([[A], [C]], input, rateQuote(rates));
  assert.ok(fixed.expectedOut < input, "fixed-index route is unprofitable");

  // Live pool options per hop reveal B -> D (+1%) that no fixed index contained.
  const stats = {};
  const live = searchLiquidityAwareRoute([[A, B], [C, D]], input, rateQuote(rates), { stats });
  assert.deepEqual(live.hops.map((h) => h.pool.id), ["poolB", "poolD"]);
  const leg1 = haircut(input * 1010n);
  const leg2 = haircut(leg1 / 1000n);
  assert.equal(live.expectedOut, leg2, "exact BigInt result with per-hop haircut");
  assert.ok(live.expectedOut > input, "discovered route is profitable after slippage");
  assert.deepEqual(live.hopOutputs, [leg1, leg2]);
  assert.equal(typeof live.expectedOut, "bigint");
  assert.equal(live.slippageBps, 2n);
  assert.equal(live.beamWidth, 4);
  assert.equal(stats.quotesRequested, 2 + 2 * 2);
});

test("beam search: NEVER reuses a pool id inside one route", () => {
  const X = hop("poolX", SOL, "USDC");
  const Y = hop("poolY", SOL, "USDC");
  const Xback = hop("poolX", "USDC", SOL); // same pool offered again on the way back
  const Z = hop("poolZ", "USDC", SOL);
  // poolX is wildly lucrative both ways; reusing it would look like a free lunch.
  const rates = { poolX: [5000n, 1n], poolY: [1000n, 1n], poolZ: [1n, 1000n] };
  const calls = [];
  const stats = {};
  const out = searchLiquidityAwareRoute([[X, Y], [Xback, Z]], 1_000_000n, rateQuote(rates, calls), { stats });
  const ids = out.hops.map((h) => h.pool.id);
  assert.equal(new Set(ids).size, ids.length, "all pool ids distinct");
  assert.notDeepEqual(ids, ["poolX", "poolX"]);
  assert.ok(stats.duplicatePoolRejected >= 1);

  // If the ONLY way back is the pool already used, there is no route at all.
  assert.equal(searchLiquidityAwareRoute([[X], [Xback]], 1_000_000n, rateQuote(rates)), null);
});

test("beam search: Drift is rejected fail-closed and never even quoted", () => {
  const good = hop("poolGood", SOL, "USDC");
  const back = hop("poolBack", "USDC", SOL);
  const driftByVenue = hop("poolDriftA", SOL, "USDC", 10n ** 18n, "Drift");
  const driftById = hop(DRIFT_PROGRAM_ID, SOL, "USDC", 10n ** 18n);
  const driftByLabel = { ...hop("poolDriftC", SOL, "USDC", 10n ** 18n), pool: { id: "poolDriftC", venue: "Orca", label: "drift_v2", liquidity: 1n } };
  const driftBack = hop("poolDriftBack", "USDC", SOL, 10n ** 18n, "drift-perp");
  const rates = {
    poolGood: [1000n, 1n], poolBack: [1n, 999n],
    poolDriftA: [9000n, 1n], [DRIFT_PROGRAM_ID]: [9000n, 1n], poolDriftC: [9000n, 1n], poolDriftBack: [1n, 100n],
  };

  const calls = [];
  const stats = {};
  const out = searchLiquidityAwareRoute(
    [[driftByVenue, driftById, driftByLabel, good], [driftBack, back]],
    1_000_000n,
    rateQuote(rates, calls),
    { stats },
  );
  assert.deepEqual(out.hops.map((h) => h.pool.id), ["poolGood", "poolBack"]);
  assert.equal(stats.driftRejected, 4);
  for (const id of ["poolDriftA", DRIFT_PROGRAM_ID, "poolDriftC", "poolDriftBack"]) {
    assert.equal(calls.includes(id), false, `${id} must never reach the quoter`);
  }

  // A hop whose options are ALL Drift kills the route (fail closed) instead of falling through.
  assert.equal(searchLiquidityAwareRoute([[driftByVenue], [back]], 1_000_000n, rateQuote(rates)), null);

  // Strict mode throws instead of filtering.
  assert.throws(
    () => searchLiquidityAwareRoute([[driftByVenue, good], [back]], 1_000_000n, rateQuote(rates), { throwOnBlocked: true }),
    BlockedProtocolError,
  );
});

test("beam search: bounded beamWidth (1..16, default 4) limits the work done", () => {
  const first = Array.from({ length: 10 }, (_, i) => hop(`h0_${i}`, SOL, "USDC"));
  const second = Array.from({ length: 10 }, (_, i) => hop(`h1_${i}`, "USDC", SOL));
  const rates = {};
  for (let i = 0; i < 10; i++) {
    rates[`h0_${i}`] = [1000n + BigInt(i), 1n];
    rates[`h1_${i}`] = [1n, 1000n - BigInt(i)];
  }
  const run = (beamWidth) => {
    const stats = {};
    const out = searchLiquidityAwareRoute([first, second], 10n ** 9n, rateQuote(rates), { beamWidth, stats });
    return { out, quotes: stats.quotesRequested };
  };

  assert.equal(run(1).quotes, 10 + 1 * 10);
  assert.equal(run(4).quotes, 10 + 4 * 10);
  assert.equal(run(undefined).quotes, 10 + 4 * 10, "default is 4");
  assert.equal(run(0).out.beamWidth, 1, "clamped up to 1");
  assert.equal(run(-3).out.beamWidth, 1);
  assert.equal(run(Number.NaN).out.beamWidth, 4, "NaN falls back to the default");
  const wide = run(99);
  assert.equal(wide.out.beamWidth, 16, "clamped down to 16");
  assert.equal(wide.quotes, 10 + 10 * 10, "never more than the survivors x options");
  assert.deepEqual(wide.out.hops.map((h) => h.pool.id), ["h0_9", "h1_9"]);
});

test("beam search: a wider beam beats the greedy trap that beamWidth=1 falls into", () => {
  const p1 = hop("p1", SOL, "X");
  const p2 = hop("p2", SOL, "Y");
  const q1 = hop("q1", "X", SOL);
  const q2 = hop("q2", "Y", SOL);
  const rates = { p1: [1100n, 1n], p2: [1000n, 1n], q1: [1n, 1200n], q2: [1n, 990n] };
  const input = 1_000_000_000n;

  const greedy = searchLiquidityAwareRoute([[p1, p2], [q1, q2]], input, rateQuote(rates), { beamWidth: 1 });
  assert.deepEqual(greedy.hops.map((h) => h.pool.id), ["p1", "q1"]);
  assert.ok(greedy.expectedOut < input);

  const wide = searchLiquidityAwareRoute([[p1, p2], [q1, q2]], input, rateQuote(rates), { beamWidth: 2 });
  assert.deepEqual(wide.hops.map((h) => h.pool.id), ["p2", "q2"]);
  assert.ok(wide.expectedOut > input);
});

test("beam search: exact BigInt slippage haircut floors per hop; range is validated", () => {
  const a = hop("a", SOL, "USDC");
  const b = hop("b", "USDC", SOL);
  const constant = (value) => () => value;
  const run = (slippageBps) => searchLiquidityAwareRoute([[a], [b]], 1000n, constant(999n), { slippageBps });

  assert.deepEqual(run().hopOutputs, [998n, 998n], "999 * 9998 / 10000 floors to 998 (default 2 bps)");
  assert.deepEqual(run(0n).hopOutputs, [999n, 999n]);
  assert.deepEqual(run(0).hopOutputs, [999n, 999n]);
  assert.deepEqual(run("100").hopOutputs, [989n, 989n], "999 * 9900 / 10000 = 989.01 -> 989");
  assert.equal(run(10_000n), null, "a 100% haircut leaves nothing");
  for (const bad of [-1, 10_001, 2.5, "abc", Number.NaN, 1n << 70n]) {
    assert.throws(() => run(bad), (err) => err instanceof RangeError || err instanceof TypeError, `slippage ${String(bad)}`);
  }
});

test("beam search: liquidity breaks output ties, then pool id makes the result deterministic", () => {
  const thin = hop("thin", SOL, "USDC", 10n);
  const deep = hop("deep", SOL, "USDC", 10_000n);
  const back = hop("back", "USDC", SOL, 5_000n);
  const flat = () => 1_000_000n; // identical output from every pool
  const pick = (opts) => searchLiquidityAwareRoute([opts, [back]], 1_000_000n, flat, { beamWidth: 1 }).hops[0].pool.id;

  assert.equal(pick([thin, deep]), "deep");
  assert.equal(pick([deep, thin]), "deep", "input order must not matter");
  const twinA = hop("aaa", SOL, "USDC", 500n);
  const twinB = hop("bbb", SOL, "USDC", 500n);
  assert.equal(pick([twinB, twinA]), "aaa");
  assert.equal(pick([twinA, twinB]), "aaa");

  const out = searchLiquidityAwareRoute([[thin, deep], [back]], 1_000_000n, flat);
  assert.equal(out.bottleneckLiquidity, 5_000n, "min liquidity along the chosen route");
});

test("beam search: mint continuity and cycle closure are enforced", () => {
  const a = hop("a", SOL, "USDC");
  const wrongStart = hop("wrongStart", "BONK", SOL);
  const closes = hop("closes", "USDC", SOL);
  const open = hop("open", "USDC", "JUP");
  const rates = { a: [1000n, 1n], wrongStart: [10n ** 6n, 1n], closes: [1n, 999n], open: [10n ** 6n, 1n] };

  const stats = {};
  const out = searchLiquidityAwareRoute([[a], [wrongStart, open, closes]], 10n ** 6n, rateQuote(rates), { stats });
  assert.deepEqual(out.hops.map((h) => h.pool.id), ["a", "closes"]);
  assert.equal(stats.mintDiscontinuityRejected, 1, "BONK->SOL cannot follow SOL->USDC");
  assert.equal(stats.cycleNotClosedRejected, 1, "USDC->JUP does not return to SOL");

  assert.equal(searchLiquidityAwareRoute([[a], [open]], 10n ** 6n, rateQuote(rates)), null);
  const unclosed = searchLiquidityAwareRoute([[a], [open]], 10n ** 6n, rateQuote(rates), { requireClosedCycle: false });
  assert.deepEqual(unclosed.hops.map((h) => h.pool.id), ["a", "open"]);
});

test("beam search: bad quotes are skipped, async quoters and malformed shapes fail closed", () => {
  const good = hop("good", SOL, "USDC");
  const nullQ = hop("nullQ", SOL, "USDC");
  const zeroQ = hop("zeroQ", SOL, "USDC");
  const negQ = hop("negQ", SOL, "USDC");
  const numQ = hop("numQ", SOL, "USDC");
  const throwQ = hop("throwQ", SOL, "USDC");
  const noId = { pool: { venue: "Orca" }, from: SOL, to: "USDC" };
  const back = hop("back", "USDC", SOL);
  const explicit = (h, amount) => {
    switch (h.pool.id) {
      case "good": return amount * 1000n;
      case "nullQ": return null;
      case "zeroQ": return 0n;
      case "negQ": return -5n;
      case "numQ": return 1000;
      case "throwQ": throw new Error("missing tick data");
      default: return amount / 999n;
    }
  };
  const stats = {};
  const out = searchLiquidityAwareRoute([[nullQ, zeroQ, negQ, numQ, throwQ, noId, good], [back]], 1_000_000n, explicit, { stats });
  assert.deepEqual(out.hops.map((h) => h.pool.id), ["good", "back"]);
  assert.equal(stats.noQuoteRejected, 1);
  assert.equal(stats.nonPositiveOutputRejected, 2);
  assert.equal(stats.invalidQuoteRejected, 1);
  assert.equal(stats.quoteThrewRejected, 1);
  assert.equal(stats.missingPoolIdRejected, 1);

  assert.throws(() => searchLiquidityAwareRoute([[good], [back]], 1_000_000n, async () => 5n), TypeError);
  assert.throws(
    () => searchLiquidityAwareRoute([[good], [back]], 1_000_000n, () => { throw new BlockedProtocolError("drift", "quoter"); }),
    BlockedProtocolError,
    "safety errors are never swallowed",
  );
});

test("beam search: input validation, empty hops, hop cap and determinism under shuffling", () => {
  const a = hop("a", SOL, "USDC");
  const b = hop("b", "USDC", SOL);
  const rates = { a: [1000n, 1n], b: [1n, 999n] };
  assert.equal(searchLiquidityAwareRoute([], 1000n, rateQuote(rates)), null);
  assert.equal(searchLiquidityAwareRoute([[a], []], 1000n, rateQuote(rates)), null);
  assert.equal(searchLiquidityAwareRoute([[a], [b]], 0n, rateQuote(rates)), null);
  assert.equal(searchLiquidityAwareRoute([[a], [b]], -5n, rateQuote(rates)), null);
  assert.throws(() => searchLiquidityAwareRoute([[a], [b]], 1.5, rateQuote(rates)), RangeError);
  assert.throws(() => searchLiquidityAwareRoute("nope", 1n, rateQuote(rates)), TypeError);
  assert.throws(() => searchLiquidityAwareRoute([[a]], 1n, null), TypeError);
  assert.throws(() => searchLiquidityAwareRoute([a, b], 1n, rateQuote(rates)), TypeError);
  const tooLong = Array.from({ length: BEAM_MAX_HOPS + 1 }, () => [a]);
  assert.throws(() => searchLiquidityAwareRoute(tooLong, 1n, rateQuote(rates)), RangeError);

  const many = Array.from({ length: 6 }, (_, i) => hop(`m${i}`, SOL, "USDC", BigInt(i)));
  const manyBack = Array.from({ length: 6 }, (_, i) => hop(`n${i}`, "USDC", SOL, BigInt(i)));
  const manyRates = {};
  for (let i = 0; i < 6; i++) { manyRates[`m${i}`] = [1000n, 1n]; manyRates[`n${i}`] = [1n, 1000n]; }
  const rnd = mulberry32(7);
  const shuffled = (arr) => [...arr].sort(() => rnd() - 0.5);
  const baseline = searchLiquidityAwareRoute([many, manyBack], 10n ** 9n, rateQuote(manyRates));
  for (let i = 0; i < 20; i++) {
    const again = searchLiquidityAwareRoute([shuffled(many), shuffled(manyBack)], 10n ** 9n, rateQuote(manyRates));
    assert.deepEqual(again.hops.map((h) => h.pool.id), baseline.hops.map((h) => h.pool.id));
    assert.equal(again.expectedOut, baseline.expectedOut);
  }
});

// =============================================================================
// 7. Operational hardening utilities
// =============================================================================

function workerEnvKeys(env) {
  return new Promise((resolve, reject) => {
    const worker = new Worker(
      "require('node:worker_threads').parentPort.postMessage(Object.keys(process.env));",
      { eval: true, env },
    );
    worker.once("message", (keys) => { void worker.terminate(); resolve(keys); });
    worker.once("error", reject);
  });
}

test("stripSensitiveWorkerEnv: removes PRIVATE|SECRET|AUTH|API_KEY|RPC_URL|WALLET|JITO_AUTH|NODE_OPTIONS", async () => {
  const env = {
    PATH: "/usr/bin",
    HOME: "/home/apex",
    NODE_ENV: "production",
    SOL_JITO_LIVE_ARMED: "0",
    ARBITRAGE_PRIVATE_KEY: "pk",
    SOLANA_PRIVATE_KEY: "pk",
    CLIENT_SECRET: "s",
    SOL_JITO_AUTH_UUID: "uuid",
    JITO_AUTH_KEY: "k",
    X_JITO_AUTH: "k",
    HELIUS_API_KEY: "k",
    JUPITER_API_KEY: "k",
    ARBITRAGE_RPC_URL: "https://rpc.example/?api-key=k",
    SOLANA_RPC_URL: "https://rpc.example",
    WALLET_KEYPAIR: "[1,2]",
    ARBITRAGE_BENCH_WALLET: "pub",
    NODE_OPTIONS: "--require ./evil.js",
    solana_private_key: "lowercase variant",
    // Defence-in-depth extras
    GITHUB_TOKEN: "t",
    DB_PASSWORD: "p",
    SEED_PHRASE: "words",
    UNDEFINED_VALUE: undefined,
  };
  const frozen = Object.freeze({ ...env });
  const stripped = stripSensitiveWorkerEnv(frozen);

  assert.deepEqual(Object.keys(stripped).sort(), ["HOME", "NODE_ENV", "PATH", "SOL_JITO_LIVE_ARMED"].sort());
  assert.notEqual(stripped, frozen, "returns a fresh object");
  assert.equal(Object.keys(frozen).length, Object.keys(env).length, "input untouched");

  const custom = stripSensitiveWorkerEnv({ KEEP_ME: "1", INTERNAL_THING: "2" }, { extraPatterns: [/INTERNAL/] });
  assert.deepEqual(custom, { KEEP_ME: "1" });
  assert.throws(() => stripSensitiveWorkerEnv(null), TypeError);
  assert.throws(() => stripSensitiveWorkerEnv({}, { extraPatterns: ["INTERNAL"] }), TypeError);

  // End to end: a real worker thread sees none of the stripped keys.
  const seen = await workerEnvKeys(stripped);
  for (const key of ["ARBITRAGE_PRIVATE_KEY", "HELIUS_API_KEY", "ARBITRAGE_RPC_URL", "WALLET_KEYPAIR", "NODE_OPTIONS", "SOL_JITO_AUTH_UUID"]) {
    assert.equal(seen.includes(key), false, `${key} leaked into the worker`);
  }
  assert.ok(seen.includes("SOL_JITO_LIVE_ARMED"));
});

test("verifySolanaMainnetGenesis: accepts only the mainnet-beta genesis hash", async () => {
  assert.equal(SOLANA_MAINNET_GENESIS_HASH, "5eykt4UsFv8P8NJdTREpY1vzqKqZKvdpKuc147dw2N9d");

  const ok = await verifySolanaMainnetGenesis({ getGenesisHash: async () => SOLANA_MAINNET_GENESIS_HASH });
  assert.deepEqual(ok, { ok: true, cluster: "mainnet-beta", genesisHash: SOLANA_MAINNET_GENESIS_HASH });
  // sync reply and kit-style `.send()` request objects are both fine
  await verifySolanaMainnetGenesis({ getGenesisHash: () => SOLANA_MAINNET_GENESIS_HASH });
  await verifySolanaMainnetGenesis({ getGenesisHash: () => ({ send: async () => SOLANA_MAINNET_GENESIS_HASH }) });

  const rejects = async (client, code) => {
    await assert.rejects(verifySolanaMainnetGenesis(client), (err) => {
      assert.ok(err instanceof WrongSolanaClusterError);
      assert.equal(err.code, `WRONG_SOLANA_CLUSTER_${code}`);
      return true;
    });
  };
  await rejects({ getGenesisHash: async () => "EtWTRABZaYq6iMfeYKouRu166VU2xqa1wcaWoxPkrZBG" }, "GENESIS_MISMATCH"); // devnet
  await rejects({ getGenesisHash: async () => "4uhcVJyU9pJkvQyS88uRDiswHXSCkY3zQawwpjk2NsNY" }, "GENESIS_MISMATCH"); // testnet
  await rejects({ getGenesisHash: async () => `${SOLANA_MAINNET_GENESIS_HASH} ` }, "GENESIS_MISMATCH");
  await rejects({ getGenesisHash: async () => SOLANA_MAINNET_GENESIS_HASH.toLowerCase() }, "GENESIS_MISMATCH");
  await rejects({ getGenesisHash: async () => null }, "MALFORMED_REPLY");
  await rejects({ getGenesisHash: async () => "" }, "MALFORMED_REPLY");
  await rejects({ getGenesisHash: async () => 5 }, "MALFORMED_REPLY");
  await rejects({}, "CLIENT_UNSUPPORTED");
  await rejects(null, "CLIENT_UNSUPPORTED");
  await rejects({ getGenesisHash: async () => { throw new Error("boom"); } }, "RPC_ERROR");

  // RPC failure text can never leak the endpoint or its API key.
  try {
    await verifySolanaMainnetGenesis({
      getGenesisHash: async () => { throw new Error("fetch failed for https://mainnet.example.org/rpc?api-key=SUPERSECRET123"); },
    });
    assert.fail("should have thrown");
  } catch (err) {
    assert.ok(!String(err.message).includes("SUPERSECRET123"));
    assert.ok(!String(err.message).includes("api-key"));
  }
});

test("verifySolanaMainnetGenesis: the strict read-only APEX RPC client has no getGenesisHash, so it fails closed without any I/O", async () => {
  let fetches = 0;
  const client = createSolanaReadOnlyRpcClient({
    rpcUrls: "https://rpc.example.invalid",
    env: DISARMED,
    fetchImpl: async () => { fetches += 1; throw new Error("must not be called"); },
  });
  await assert.rejects(verifySolanaMainnetGenesis(client), /CLIENT_UNSUPPORTED/);
  assert.equal(fetches, 0);
});

test("isKaminoReserveFlashEnabled: u64::MAX disabled reserve, non-Active status and thin liquidity fail closed", () => {
  const reserve = (over = {}) => ({
    status: "Active",
    flashLoanFeeSf: 3_000_000_000_000_000n, // ~0.26% as a 2^60-scaled fraction
    availableLiquidity: 5_000_000_000n,
    liquidityMint: SOL,
    ...over,
  });
  assert.equal(U64_MAX, 18446744073709551615n);

  assert.equal(isKaminoReserveFlashEnabled(reserve()), true);
  assert.equal(isKaminoReserveFlashEnabled(reserve({ flashLoanFeeSf: 0n })), true, "a zero-fee reserve is valid");
  assert.equal(isKaminoReserveFlashEnabled(reserve({ status: 0 })), true, "SDK enum Active = 0");
  assert.equal(isKaminoReserveFlashEnabled(reserve({ status: " active " })), true);

  // The disabled-reserve sentinel in every representation an SDK might hand us.
  assert.equal(isKaminoReserveFlashEnabled(reserve({ flashLoanFeeSf: 18446744073709551615n })), false);
  assert.equal(isKaminoReserveFlashEnabled(reserve({ flashLoanFeeSf: "18446744073709551615" })), false);
  assert.equal(isKaminoReserveFlashEnabled(reserve({ flashLoanFeeSf: { toString: () => "18446744073709551615" } })), false);
  assert.equal(evaluateKaminoReserveFlash(reserve({ flashLoanFeeSf: U64_MAX })).reason, "FLASH_LOAN_DISABLED_U64_MAX");
  // A float cannot represent u64::MAX exactly; refuse rather than guess.
  assert.equal(evaluateKaminoReserveFlash(reserve({ flashLoanFeeSf: 18446744073709551615 })).reason, "FLASH_FEE_INVALID");

  for (const status of ["Obsolete", "Hidden", 1, 2, undefined, null, "", {}]) {
    assert.equal(evaluateKaminoReserveFlash(reserve({ status })).reason, "RESERVE_NOT_ACTIVE", `status ${JSON.stringify(status)}`);
  }

  assert.equal(evaluateKaminoReserveFlash(reserve({ availableLiquidity: 0n })).reason, "INSUFFICIENT_LIQUIDITY");
  assert.equal(
    evaluateKaminoReserveFlash(reserve({ availableLiquidity: 999n }), { requiredLiquidity: 1_000n }).reason,
    "INSUFFICIENT_LIQUIDITY",
  );
  assert.equal(isKaminoReserveFlashEnabled(reserve({ availableLiquidity: 1_000n }), { requiredLiquidity: 1_000n }), true);
  assert.equal(evaluateKaminoReserveFlash(reserve({ availableLiquidity: "abc" })).reason, "LIQUIDITY_INVALID");

  assert.equal(evaluateKaminoReserveFlash(reserve({ flashLoanFeeSf: undefined })).reason, "FLASH_FEE_MISSING");
  assert.equal(evaluateKaminoReserveFlash(reserve({ flashLoanFeeSf: -1n })).reason, "FLASH_FEE_INVALID");
  assert.equal(evaluateKaminoReserveFlash(reserve({ flashLoanFeeSf: {} })).reason, "FLASH_FEE_INVALID");
  assert.equal(
    evaluateKaminoReserveFlash(reserve({ flashLoanFeeSf: KAMINO_FRACTION_ONE_SF + 1n })).reason,
    "FLASH_FEE_OUT_OF_RANGE",
    "a >100% fee is never legitimate",
  );
  assert.equal(isKaminoReserveFlashEnabled(reserve({ flashLoanFeeSf: KAMINO_FRACTION_ONE_SF })), true);

  assert.equal(
    evaluateKaminoReserveFlash(reserve({ liquidityMint: "OtherMint" }), { expectedLiquidityMint: SOL }).reason,
    "LIQUIDITY_MINT_MISMATCH",
  );
  assert.equal(isKaminoReserveFlashEnabled(reserve(), { expectedLiquidityMint: SOL }), true);
  assert.equal(evaluateKaminoReserveFlash(reserve({ protocol: "drift_v2" })).reason, "BLOCKED_PROTOCOL_DRIFT");
  assert.equal(evaluateKaminoReserveFlash(reserve({ programId: DRIFT_PROGRAM_ID })).reason, "BLOCKED_PROTOCOL_DRIFT");
  assert.equal(evaluateKaminoReserveFlash(null).reason, "RESERVE_MISSING");
  assert.equal(isKaminoReserveFlashEnabled(undefined), false);
  assert.equal(isKaminoReserveFlashEnabled("reserve"), false);
});

// =============================================================================
// 8. Jupiter v6 swap-instruction guard
// =============================================================================

const sha8 = (name) => crypto.createHash("sha256").update(name).digest().subarray(0, 8);
const USER = "UserWa11etPubkey111111111111111111111111111";
const AMM = "8sLbNZoA1cfnvMJLPfp98ZLAnFSYCFApfJKMbiXNLwxj";

function routeData({ disc = "route", planLen = 1, inAmount = 1_000n, outAmount = 2_000n, slippage = 50, feeBps = 0, stepBytes = null } = {}) {
  const len = Buffer.alloc(4);
  len.writeUInt32LE(planLen);
  const tail = Buffer.alloc(19);
  tail.writeBigUInt64LE(inAmount, 0);
  tail.writeBigUInt64LE(outAmount, 8);
  tail.writeUInt16LE(slippage, 16);
  tail.writeUInt8(feeBps, 18);
  return Buffer.concat([sha8(`global:${disc}`), len, Buffer.alloc(stepBytes ?? 4 * planLen, 7), tail]); // each step: Swap::Raydium (tag 7) | percent | in | out
}
const swapIx = (over = {}) => ({
  programId: JUPITER_V6_PROGRAM_ID,
  accounts: [
    { pubkey: USER, isSigner: true, isWritable: true },
    { pubkey: AMM, isSigner: false, isWritable: true },
  ],
  data: routeData().toString("base64"),
  ...over,
});
const jupQuote = (over = {}) => ({
  inAmount: "1000",
  outAmount: "2000",
  routePlan: [{ swapInfo: { ammKey: AMM, label: "Whirlpool" } }],
  ...over,
});
const guardReason = (fn) => {
  try {
    fn();
  } catch (err) {
    return err instanceof JupiterGuardError ? err.reason : `NOT_GUARD:${err?.name}`;
  }
  return "ACCEPTED";
};

test("jupiter guard: the four Anchor discriminators equal sha256('global:<name>')[0..8]", () => {
  assert.equal(JUPITER_V6_PROGRAM_ID, "JUP6LkbZbjS1jKKwapdHNy74zcZ3tLUZoi5QNyVTaV4");
  assert.deepEqual(Object.keys(JUPITER_ROUTE_DISCRIMINATORS).sort(), [
    "route", "route_v2", "route_with_token_ledger", "shared_accounts_route",
  ]);
  for (const name of Object.keys(JUPITER_ROUTE_DISCRIMINATORS)) {
    assert.equal(JUPITER_ROUTE_DISCRIMINATORS[name].length, 8);
    assert.ok(JUPITER_ROUTE_DISCRIMINATORS[name].equals(sha8(`global:${name}`)), name);
  }
  assert.ok(Object.isFrozen(JUPITER_ROUTE_DISCRIMINATORS));
  assert.equal(new Set(Object.values(JUPITER_ROUTE_DISCRIMINATORS).map((b) => b.toString("hex"))).size, 4);
});

test("jupiter guard: `route` is byte-verified; the other three discriminators are accepted on discriminator alone", () => {
  const route = validateJupiterV6SwapInstruction(swapIx(), jupQuote(), 50n);
  assert.equal(route.ok, true);
  assert.equal(route.discriminatorName, "route");
  assert.equal(route.payloadGuard, "BYTE_EXACT");
  assert.equal(route.selectedPool, AMM);

  for (const disc of ["shared_accounts_route", "route_v2", "route_with_token_ledger"]) {
    // Arbitrary body: only the discriminator is asserted for these entrypoints.
    const data = Buffer.concat([sha8(`global:${disc}`), Buffer.alloc(40, 3)]).toString("base64");
    const res = validateJupiterV6SwapInstruction(swapIx({ data }), jupQuote(), 50);
    assert.equal(res.discriminatorName, disc);
    assert.equal(res.payloadGuard, "DISCRIMINATOR_ONLY");
  }

  // Raw bytes and a numeric / string slippage are accepted too.
  assert.equal(validateJupiterV6SwapInstruction(swapIx({ data: routeData() }), jupQuote(), "50").ok, true);
});

test("jupiter guard: tampered payload bytes are rejected for `route`", () => {
  const run = (dataOpts, quoteOver = {}, slippage = 50n) =>
    guardReason(() => validateJupiterV6SwapInstruction(swapIx({ data: routeData(dataOpts).toString("base64") }), jupQuote(quoteOver), slippage));

  assert.equal(run({}), "ACCEPTED");
  assert.equal(run({ outAmount: 1_999n }), "OUT_AMOUNT_MISMATCH", "tampered outAmount (down)");
  assert.equal(run({ outAmount: 2_001n }), "OUT_AMOUNT_MISMATCH", "tampered outAmount (up)");
  assert.equal(run({ inAmount: 999n }), "IN_AMOUNT_MISMATCH");
  assert.equal(run({ slippage: 51 }), "SLIPPAGE_MISMATCH", "instruction slippage differs from the expected 50");
  assert.equal(run({}, {}, 49n), "SLIPPAGE_MISMATCH", "caller expects different slippage");
  assert.equal(run({ feeBps: 1 }), "PLATFORM_FEE_NONZERO", "tampered platformFeeBps");
  assert.equal(run({ feeBps: 255 }), "PLATFORM_FEE_NONZERO");
  assert.equal(run({ planLen: 2 }), "ROUTE_PLAN_LENGTH_MISMATCH");
  assert.equal(run({}, { inAmount: "1e3" }), "QUOTE_AMOUNT_INVALID");
  assert.equal(run({}, { outAmount: "-2000" }), "QUOTE_AMOUNT_INVALID");
  assert.equal(run({}, { outAmount: undefined }), "QUOTE_AMOUNT_INVALID");
  assert.equal(run({}, {}, 10_001n), "SLIPPAGE_INVALID");
  assert.equal(run({}, {}, -1), "SLIPPAGE_INVALID");
  assert.equal(run({}, { platformFee: { amount: "1", feeBps: 20 } }), "PLATFORM_FEE_NONZERO", "quote advertises a fee");
  assert.equal(run({}, { platformFee: null }), "ACCEPTED");

  // u64 extremes round-trip exactly (no float precision loss).
  const big = 18_446_744_073_709_551_000n;
  assert.equal(
    guardReason(() => validateJupiterV6SwapInstruction(
      swapIx({ data: routeData({ inAmount: big, outAmount: big - 1n }).toString("base64") }),
      jupQuote({ inAmount: big.toString(), outAmount: (big - 1n).toString() }),
      50n,
    )),
    "ACCEPTED",
  );
});

test("jupiter guard: wrong program, unknown discriminator, malformed data and missing pool are rejected", () => {
  const ok = (ix = swapIx(), q = jupQuote(), s = 50n) => guardReason(() => validateJupiterV6SwapInstruction(ix, q, s));

  assert.equal(ok(swapIx({ programId: "JUP4Fb2cqiRUcaTHdrPC8h2gNsA2ETXiPDD33WcGuJB" })), "UNEXPECTED_PROGRAM", "Jupiter v4 is not v6");
  assert.equal(ok(swapIx({ programId: "11111111111111111111111111111111" })), "UNEXPECTED_PROGRAM");
  assert.equal(ok(swapIx({ programId: undefined })), "UNEXPECTED_PROGRAM");

  const wrongDisc = Buffer.concat([sha8("global:definitely_not_a_route"), routeData().subarray(8)]).toString("base64");
  assert.equal(ok(swapIx({ data: wrongDisc })), "UNKNOWN_DISCRIMINATOR");
  const flipped = routeData();
  flipped[0] ^= 0xff;
  assert.equal(ok(swapIx({ data: flipped.toString("base64") })), "UNKNOWN_DISCRIMINATOR", "a single flipped discriminator bit");

  assert.equal(ok(swapIx({ data: sha8("global:route").toString("base64") })), "PAYLOAD_TOO_SHORT", "discriminator only");
  assert.equal(ok(swapIx({ data: Buffer.concat([sha8("global:route"), Buffer.alloc(10)]).toString("base64") })), "PAYLOAD_TOO_SHORT");
  assert.equal(ok(swapIx({ data: "!!!not base64!!!" })), "DATA_MALFORMED");
  assert.equal(ok(swapIx({ data: "" })), "DATA_MALFORMED");
  assert.equal(ok(swapIx({ data: 12345 })), "DATA_MALFORMED");
  assert.equal(ok(swapIx({ data: `${routeData().toString("base64")}A` })), "DATA_MALFORMED", "length not a multiple of 4");
  assert.equal(ok(swapIx({ data: "A".repeat(5000) })), "DATA_MALFORMED", "oversized data");

  assert.equal(
    ok(swapIx({ accounts: [{ pubkey: USER }, { pubkey: "SomeOtherPool1111111111111111111111111111111" }] })),
    "SELECTED_POOL_MISSING",
    "selected ammKey not among the instruction accounts",
  );
  assert.equal(ok(swapIx(), jupQuote({ routePlan: [{ swapInfo: {} }] })), "SELECTED_POOL_MISSING");
  assert.equal(ok(swapIx(), jupQuote({ routePlan: [] })), "QUOTE_MALFORMED");
  assert.equal(ok(swapIx({ accounts: [] })), "INSTRUCTION_MALFORMED");
  assert.equal(ok(swapIx({ accounts: [{ pubkey: "" }] })), "INSTRUCTION_MALFORMED");
  assert.equal(ok(null), "INSTRUCTION_MALFORMED");
  assert.equal(ok(swapIx(), null), "QUOTE_MALFORMED");

  const twoLegs = jupQuote({ routePlan: [{ swapInfo: { ammKey: AMM } }, { swapInfo: { ammKey: "SecondPool11111111111111111111111111111111" } }] });
  assert.equal(ok(swapIx(), twoLegs), "MULTI_LEG_ROUTE", "single-leg is the default posture");
  assert.equal(
    guardReason(() => validateJupiterV6SwapInstruction(swapIx({ data: routeData({ planLen: 2 }).toString("base64") }), twoLegs, 50n, { requireSingleLeg: false })),
    "ACCEPTED",
  );
  assert.equal(
    guardReason(() => validateJupiterV6SwapInstruction(swapIx({ data: routeData({ planLen: 2 }).toString("base64") }), twoLegs, 50n, { requireSingleLeg: false, requireAllLegs: true })),
    "LEG_POOL_MISSING",
  );
});

test("jupiter guard: Drift is excluded fail-closed everywhere it can appear", () => {
  const drift = (ix, q) => {
    try {
      validateJupiterV6SwapInstruction(ix, q, 50n);
    } catch (err) {
      return err instanceof BlockedProtocolError ? "BLOCKED" : `OTHER:${err?.name}:${err?.reason ?? err?.message}`;
    }
    return "ACCEPTED";
  };
  assert.equal(drift(swapIx({ programId: DRIFT_PROGRAM_ID }), jupQuote()), "BLOCKED", "Drift as the swap program");
  assert.equal(
    drift(swapIx({ accounts: [{ pubkey: USER }, { pubkey: AMM }, { pubkey: DRIFT_PROGRAM_ID }] }), jupQuote()),
    "BLOCKED",
    "Drift program among accounts",
  );
  assert.equal(
    drift(swapIx({ accounts: [{ pubkey: USER }, { pubkey: DRIFT_PROGRAM_ID }] }), jupQuote({ routePlan: [{ swapInfo: { ammKey: DRIFT_PROGRAM_ID } }] })),
    "BLOCKED",
    "Drift as the selected pool",
  );
  assert.equal(drift(swapIx(), jupQuote({ routePlan: [{ swapInfo: { ammKey: AMM, label: "Drift" } }] })), "BLOCKED", "Drift label");
  assert.equal(drift(swapIx(), jupQuote({ routePlan: [{ swapInfo: { ammKey: AMM, label: "drift_v2" } }] })), "BLOCKED");
  assert.equal(
    drift(swapIx(), jupQuote({ routePlan: [{ swapInfo: { ammKey: AMM } }, { swapInfo: { ammKey: "X1", label: "Drift Perps" } }] })),
    "BLOCKED",
    "Drift on a non-first leg",
  );

  const wrapped = checkJupiterV6SwapInstruction(swapIx({ programId: DRIFT_PROGRAM_ID }), jupQuote(), 50n);
  assert.equal(wrapped.ok, false);
  assert.equal(wrapped.reason, "BLOCKED_PROTOCOL_DRIFT");
  assert.equal(wrapped.code, "BLOCKED_PROTOCOL_DRIFT");
});

test("jupiter guard: the non-throwing wrapper never fails open", () => {
  assert.equal(checkJupiterV6SwapInstruction(swapIx(), jupQuote(), 50n).ok, true);
  const bad = checkJupiterV6SwapInstruction(swapIx({ data: routeData({ outAmount: 1n }).toString("base64") }), jupQuote(), 50n);
  assert.equal(bad.ok, false);
  assert.equal(bad.code, "JUP_GUARD_OUT_AMOUNT_MISMATCH");
  assert.equal(checkJupiterV6SwapInstruction(undefined, undefined, 1).ok, false);
  assert.equal(checkJupiterV6SwapInstruction({ get programId() { throw new Error("getter boom"); }, accounts: [{ pubkey: "A" }] }, jupQuote(), 50n).ok, false);
});

// =============================================================================
// 9. $1 canary cap (read-only)
// =============================================================================

function fakeFetch(body, { status = 200, raw = false } = {}) {
  const calls = [];
  const fn = async (url, init) => {
    calls.push({ url: String(url), init });
    return new Response(raw ? body : JSON.stringify(body), { status });
  };
  fn.calls = calls;
  return fn;
}
const usdcQuote = (over = {}) => ({
  inputMint: USDC_MINT,
  outputMint: WSOL_MINT,
  inAmount: "1000000",
  outAmount: "7100000",
  otherAmountThreshold: "7093000",
  swapMode: "ExactIn",
  routePlan: [{ swapInfo: { ammKey: AMM, label: "Whirlpool" } }],
  ...over,
});

test("canary cap: derives an exact-lamport $1 cap from the worst-case (threshold) output, read-only", async () => {
  const f = fakeFetch(usdcQuote());
  const secret = "KEY-abcdef123456";
  const cap = await computeOneUsdcCanaryCap({ fetchImpl: f, apiKey: secret, env: DISARMED });

  assert.equal(cap.capLamports, 7_093_000n, "cap is the conservative otherAmountThreshold, not outAmount");
  assert.equal(typeof cap.capLamports, "bigint");
  assert.equal(cap.quotedOutLamports, 7_100_000n);
  assert.equal(cap.capSol, "0.007093");
  assert.equal(cap.readOnly, true);
  assert.equal(cap.signed, false);
  assert.equal(cap.broadcastsAttempted, 0);
  assert.equal(cap.inAmountUsdcAtomic, ONE_USDC_ATOMIC);
  assert.ok(!JSON.stringify(cap, (_k, v) => (typeof v === "bigint" ? v.toString() : v)).includes(secret), "api key never echoed");

  assert.equal(f.calls.length, 1);
  const { url, init } = f.calls[0];
  assert.ok(url.startsWith(`${JUPITER_QUOTE_URL}?`));
  const q = new URL(url).searchParams;
  assert.equal(q.get("inputMint"), USDC_MINT);
  assert.equal(q.get("outputMint"), WSOL_MINT);
  assert.equal(q.get("amount"), "1000000");
  assert.equal(q.get("swapMode"), "ExactIn");
  assert.equal(init.method, "GET");
  assert.equal(init.redirect, "error", "redirects must never be followed");
  assert.equal(init.body, undefined, "no request body");
  assert.equal(init.headers["x-api-key"], secret);
  assert.ok(init.signal instanceof AbortSignal);

  const anon = fakeFetch(usdcQuote());
  await computeOneUsdcCanaryCap({ fetchImpl: anon, env: DISARMED });
  assert.equal("x-api-key" in anon.calls[0].init.headers, false, "no key header when no key");
});

test("canary cap: strict mint, amount and safe-integer validation (fail closed)", async () => {
  const run = (over, opts = {}) => computeOneUsdcCanaryCap({ fetchImpl: fakeFetch(usdcQuote(over)), env: DISARMED, ...opts });
  await run({});
  await assert.rejects(run({ inputMint: WSOL_MINT }), /mint mismatch/);
  await assert.rejects(run({ outputMint: USDC_MINT }), /mint mismatch/);
  await assert.rejects(run({ inAmount: "999999" }), /not exactly 1 USDC/);
  await assert.rejects(run({ inAmount: "1000000.0" }), /atomic integer string/);
  await assert.rejects(run({ inAmount: undefined }), /missing/);
  await assert.rejects(run({ swapMode: "ExactOut" }), /ExactIn/);
  await assert.rejects(run({ otherAmountThreshold: "0" }), /positive safe integer/);
  await assert.rejects(run({ otherAmountThreshold: "-5" }), /atomic integer string/);
  await assert.rejects(run({ otherAmountThreshold: "1e6" }), /atomic integer string/);
  await assert.rejects(run({ otherAmountThreshold: "007" }), /atomic integer string/);
  await assert.rejects(run({ otherAmountThreshold: undefined }), /missing/);
  await assert.rejects(run({ otherAmountThreshold: "7100001" }), /exceeds quoted output/);
  await assert.rejects(run({ outAmount: "x" }), /atomic integer string/);

  // > Number.MAX_SAFE_INTEGER (9007199254740991) is rejected even if the ceiling were lifted.
  await assert.rejects(
    run({ outAmount: "9007199254740993", otherAmountThreshold: "9007199254740993" }, { maxCapLamports: 10n ** 30n }),
    /positive safe integer/,
  );
  // $1 should never buy more than a whole SOL by default.
  await assert.rejects(run({ outAmount: "2000000000", otherAmountThreshold: "1999000000" }), /implausibly large/);
  assert.equal(
    (await run({ outAmount: "2000000000", otherAmountThreshold: "1999000000" }, { maxCapLamports: 5_000_000_000n })).capLamports,
    1_999_000_000n,
  );
  await assert.rejects(run({ routePlan: [{ swapInfo: { ammKey: AMM, label: "Drift" } }] }), BlockedProtocolError);
  await assert.rejects(run({}, { slippageBps: 10_001n }), RangeError);
});

test("canary cap: transport failures are scrubbed, bad bodies rejected, disarmed guard runs before any I/O", async () => {
  const secret = "SECRETKEY999";
  await assert.rejects(
    computeOneUsdcCanaryCap({ fetchImpl: fakeFetch({ error: "rate limited" }, { status: 429 }), apiKey: secret, env: DISARMED }),
    (err) => err.message === "jupiter_http_429" && !err.message.includes(secret),
  );
  await assert.rejects(
    computeOneUsdcCanaryCap({
      fetchImpl: async () => { throw new TypeError(`redirect mode is set to error: https://evil.example/swap?api-key=${secret}`); },
      apiKey: secret,
      env: DISARMED,
    }),
    (err) => {
      assert.ok(!err.message.includes(secret), "secret must not leak through a redirect error");
      assert.ok(!err.message.includes("evil.example/swap"), "full URL must not leak");
      return true;
    },
  );
  await assert.rejects(computeOneUsdcCanaryCap({ fetchImpl: fakeFetch("<html>", { raw: true }), env: DISARMED }), /not_json/);
  await assert.rejects(
    computeOneUsdcCanaryCap({ fetchImpl: fakeFetch("x".repeat(1_000_001), { raw: true }), env: DISARMED }),
    /too_large/,
  );
  await assert.rejects(computeOneUsdcCanaryCap({ fetchImpl: fakeFetch(null), env: DISARMED }), /malformed/);

  for (const badKey of ["has space", "line\nbreak", "tab\tkey", "x".repeat(300), 12345]) {
    const f = fakeFetch(usdcQuote());
    await assert.rejects(computeOneUsdcCanaryCap({ fetchImpl: f, apiKey: badKey, env: DISARMED }), TypeError, "header injection guard");
    assert.equal(f.calls.length, 0);
  }

  // Armed environment => LiveArmViolationError BEFORE any network call.
  const f = fakeFetch(usdcQuote());
  await assert.rejects(computeOneUsdcCanaryCap({ fetchImpl: f, env: { SOL_JITO_LIVE_ARMED: "1" } }), LiveArmViolationError);
  assert.equal(f.calls.length, 0);
  await assert.rejects(computeOneUsdcCanaryCap({ fetchImpl: null, env: DISARMED }), TypeError);
});

// =============================================================================
// 10. Local-vs-external quote parity
// =============================================================================

const POOLS = [
  { id: "PoolExact1111111111111111111111111111111111", venue: "Orca", from: SOL, to: "USDC", amountIn: 5_000_000n },
  { id: "PoolMismatch11111111111111111111111111111111", venue: "Raydium", from: SOL, to: "USDC", amountIn: 5_000_000n },
  { id: "PoolNoLocal1111111111111111111111111111111111", venue: "Meteora", from: SOL, to: "USDC", amountIn: 5_000_000n },
];
const extQuote = (poolId, outAmount, over = {}) => ({
  inputMint: SOL,
  outputMint: "USDC",
  inAmount: "5000000",
  outAmount: String(outAmount),
  routePlan: [{ swapInfo: { ammKey: poolId, label: "Whirlpool" } }],
  ...over,
});

test("quote parity: reports exact matches, lamport diffs and explicit fail reasons without leaking secrets", async () => {
  const seen = [];
  const localQuoter = async (req) => {
    seen.push({ side: "local", req });
    if (req.poolId.startsWith("PoolNoLocal")) return null;
    return req.poolId.startsWith("PoolExact") ? 1_000_000n : 1_000_005n;
  };
  const externalQuoter = async (req) => {
    seen.push({ side: "external", req });
    if (req.poolId.startsWith("PoolExact")) return extQuote(req.poolId, 1_000_000);
    return extQuote(req.poolId, 1_000_000); // local is 5 lamports higher => mismatch
  };
  const report = await runLocalVsExternalQuoteParity({ pools: POOLS, localQuoter, externalQuoter, env: DISARMED });

  assert.equal(report.tested, 3);
  assert.equal(report.exactMatch, 1);
  assert.equal(report.mismatches, 1);
  assert.equal(report.unverified, 1);
  assert.equal(report.parityOk, false);
  assert.equal(report.maxAbsDiffLamports, 5n);
  assert.deepEqual(report.byStatus, { EXACT_MATCH: 1, OUTPUT_MISMATCH: 1, LOCAL_QUOTE_MISSING: 1 });
  assert.equal(report.readOnly, true);
  assert.equal(report.broadcastsAttempted, 0);

  const [exact, mismatch, missing] = report.results;
  assert.equal(exact.status, "EXACT_MATCH");
  assert.equal(exact.diffLamports, 0n);
  assert.equal(mismatch.status, "OUTPUT_MISMATCH");
  assert.equal(mismatch.diffLamports, 5n, "signed local - external difference");
  assert.equal(mismatch.localOut, 1_000_005n);
  assert.equal(mismatch.externalOut, 1_000_000n);
  assert.equal(missing.status, "LOCAL_QUOTE_MISSING");

  // The external quote request is a direct, zero-slippage, single-pool query; the missing-local pool
  // is never sent to the external service.
  const externals = seen.filter((s) => s.side === "external");
  assert.equal(externals.length, 2);
  for (const { req } of externals) {
    assert.equal(req.onlyDirectRoutes, true);
    assert.equal(req.slippageBps, 0);
    assert.equal(typeof req.amountIn, "bigint");
    assert.ok(Object.isFrozen(req));
  }
  assert.ok(!JSON.stringify(report, (_k, v) => (typeof v === "bigint" ? v.toString() : v)).match(/https?:\/\//));
});

test("quote parity: parityOk only when everything compared matches exactly", async () => {
  const run = (pools, ext) =>
    runLocalVsExternalQuoteParity({
      pools,
      localQuoter: async () => 777n,
      externalQuoter: async (req) => ext(req),
      env: DISARMED,
    });
  const ok = await run(POOLS.slice(0, 2), (req) => extQuote(req.poolId, 777));
  assert.equal(ok.parityOk, true);
  assert.equal(ok.exactMatch, 2);
  assert.equal(ok.mismatches, 0);
  assert.equal(ok.maxAbsDiffLamports, 0n);

  const none = await run([], () => null);
  assert.equal(none.parityOk, false, "no evidence is not parity");
  assert.equal(none.tested, 0);

  const negative = await run(POOLS.slice(0, 1), (req) => extQuote(req.poolId, 800));
  assert.equal(negative.results[0].diffLamports, -23n, "local below external is a negative diff");
  assert.equal(negative.maxAbsDiffLamports, 23n);
});

test("quote parity: only an exact single-pool external quote counts; failures are redacted", async () => {
  const pool = POOLS[0];
  const run = (ext) =>
    runLocalVsExternalQuoteParity({ pools: [pool], localQuoter: async () => 100n, externalQuoter: ext, env: DISARMED });

  assert.equal((await run(async () => null)).results[0].status, "NO_EXACT_POOL_QUOTE");
  assert.equal((await run(async () => extQuote("SomeOtherPool", 100))).results[0].status, "NO_EXACT_POOL_QUOTE", "different pool");
  assert.equal(
    (await run(async () => extQuote(pool.id, 100, { routePlan: [{ swapInfo: { ammKey: pool.id } }, { swapInfo: { ammKey: "Second" } }] }))).results[0].status,
    "NO_EXACT_POOL_QUOTE",
    "multi-leg is not a single-pool quote",
  );
  assert.equal((await run(async () => extQuote(pool.id, 100, { inputMint: "WrongMint" }))).results[0].status, "EXTERNAL_QUOTE_FAILED");
  assert.equal((await run(async () => extQuote(pool.id, 100, { inAmount: "4999999" }))).results[0].status, "EXTERNAL_QUOTE_FAILED");
  assert.equal((await run(async () => extQuote(pool.id, "12.5"))).results[0].status, "EXTERNAL_QUOTE_FAILED");
  assert.equal((await run(async () => extQuote(pool.id, 100, { outAmount: undefined }))).results[0].status, "EXTERNAL_QUOTE_FAILED");
  assert.equal(
    (await run(async () => extQuote(pool.id, 100, { routePlan: [{ swapInfo: { ammKey: pool.id, label: "Drift" } }] }))).results[0].status,
    "BLOCKED_PROTOCOL_DRIFT",
  );

  const secret = "TOPSECRETKEY42";
  const leaked = await run(async () => { throw new Error(`GET https://api.example.com/quote?api-key=${secret} failed`); });
  assert.equal(leaked.results[0].status, "EXTERNAL_QUOTE_FAILED");
  const text = JSON.stringify(leaked, (_k, v) => (typeof v === "bigint" ? v.toString() : v));
  assert.ok(!text.includes(secret));
  assert.ok(!text.includes("api.example.com/quote"));
});

test("quote parity: Drift pools never reach either quoter; invalid pools and arrays fail closed", async () => {
  const calls = [];
  const localQuoter = async (req) => { calls.push(["local", req.poolId]); return 1n; };
  const externalQuoter = async (req) => { calls.push(["external", req.poolId]); return extQuote(req.poolId, 1); };
  const report = await runLocalVsExternalQuoteParity({
    pools: [
      { id: DRIFT_PROGRAM_ID, venue: "Orca", from: SOL, to: "USDC", amountIn: 1n },
      { id: "PoolOkay11111111111111111111111111111111111", venue: "drift_v2", from: SOL, to: "USDC", amountIn: 1n },
      { id: "PoolBadAmount111111111111111111111111111111", venue: "Orca", from: SOL, to: "USDC", amountIn: 0n },
      { id: "", venue: "Orca", from: SOL, to: "USDC", amountIn: 1n },
      null,
    ],
    localQuoter,
    externalQuoter,
    env: DISARMED,
  });
  assert.deepEqual(calls, [], "no quoter was ever invoked");
  assert.deepEqual(report.byStatus, { BLOCKED_PROTOCOL_DRIFT: 2, INVALID_POOL_INPUT: 3 });
  assert.equal(report.parityOk, false);

  const thrown = await runLocalVsExternalQuoteParity({
    pools: [POOLS[0]],
    localQuoter: async () => { throw new BlockedProtocolError("drift", "local"); },
    externalQuoter,
    env: DISARMED,
  });
  assert.equal(thrown.results[0].status, "BLOCKED_PROTOCOL_DRIFT");

  await assert.rejects(runLocalVsExternalQuoteParity({ pools: "x", localQuoter, externalQuoter, env: DISARMED }), TypeError);
  await assert.rejects(runLocalVsExternalQuoteParity({ pools: [], localQuoter: null, externalQuoter, env: DISARMED }), TypeError);
  await assert.rejects(runLocalVsExternalQuoteParity({ pools: [], localQuoter, externalQuoter: null, env: DISARMED }), TypeError);
  await assert.rejects(runLocalVsExternalQuoteParity({ pools: [], localQuoter, externalQuoter, env: { SOL_JITO_LIVE_ARMED: "1" } }), LiveArmViolationError);
});

test("quote parity: maxPools truncates and is clamped to 1..100", async () => {
  const many = Array.from({ length: 150 }, (_, i) => ({ id: `Pool${i}`, venue: "Orca", from: SOL, to: "USDC", amountIn: 1n }));
  const run = (maxPools) =>
    runLocalVsExternalQuoteParity({
      pools: many,
      maxPools,
      localQuoter: async () => 5n,
      externalQuoter: async (req) => extQuote(req.poolId, 5, { inAmount: "1" }),
      env: DISARMED,
    });
  const def = await run(undefined);
  assert.equal(def.tested, 100);
  assert.equal(def.truncated, true);
  assert.equal(def.poolsSupplied, 150);
  assert.equal((await run(0)).tested, 1);
  assert.equal((await run(7)).tested, 7);
  assert.equal((await run(10_000)).tested, 100);
});

test("jupiter external quoter: direct single-pool zero-slippage GET with redirect:error and rate limiting", async () => {
  const f = fakeFetch(extQuote("PoolX", 5));
  let clock = 1_000_000;
  const sleeps = [];
  const quoter = createJupiterExternalQuoter({
    fetchImpl: f,
    apiKey: "KEY123",
    env: DISARMED,
    requestIntervalMs: 1_000,
    nowFn: () => clock,
    sleepImpl: async (ms) => { sleeps.push(ms); clock += ms; },
  });
  const req = { poolId: "PoolX", venue: "Orca", inputMint: SOL, outputMint: "USDC", amountIn: 5_000_000n, onlyDirectRoutes: true, slippageBps: 0 };
  await quoter(req);
  await quoter({ ...req, venue: "Raydium" });
  await quoter({ ...req, venue: "UnknownDex" });

  assert.deepEqual(sleeps, [1000, 1000], "second and third calls wait out the interval");
  const params = f.calls.map((c) => new URL(c.url).searchParams);
  assert.equal(params[0].get("onlyDirectRoutes"), "true");
  assert.equal(params[0].get("slippageBps"), "0");
  assert.equal(params[0].get("amount"), "5000000");
  assert.equal(params[0].get("dexes"), "Whirlpool");
  assert.equal(params[1].get("dexes"), "Raydium CLMM");
  assert.equal(params[2].get("dexes"), null, "unknown venue sends no dex filter");
  for (const call of f.calls) {
    assert.equal(call.init.redirect, "error");
    assert.equal(call.init.method, "GET");
    assert.equal(call.init.headers["x-api-key"], "KEY123");
  }
  assert.throws(() => createJupiterExternalQuoter({ fetchImpl: f, env: { SOL_JITO_LIVE_ARMED: "yes" } }), LiveArmViolationError);
  assert.throws(() => createJupiterExternalQuoter({ fetchImpl: null, env: DISARMED }), TypeError);
});

// =============================================================================
// 11. Monotonic latest-event latency separation
// =============================================================================

const obs = (over = {}) => ({
  latestLocalEventMonoMs: 1_000,
  calcStartMonoMs: 1_250,
  calcEndMonoMs: 1_258,
  decisionMonoMs: 1_300,
  poolSnapshotInsertedMonoMs: 900,
  ...over,
});

test("latency: components are separated on the monotonic latest-event clock", () => {
  const r = computeLatestEventLatencies(obs());
  assert.equal(r.ok, true);
  assert.equal(r.decisionLatencyMs, 300, "latest local event -> decision");
  assert.equal(r.queueWaitMs, 250, "latest local event -> calc start");
  assert.equal(r.calcMs, 8, "calc duration only");
  assert.equal(r.latestPoolSnapshotAgeMs, 400, "decision - snapshot insertion (local age, not chain age)");
  assert.equal(r.uncalibrated, null);
  assert.equal(r.queueWaitMs + r.calcMs <= r.decisionLatencyMs, true);

  // An earlier "first pending event" cannot inflate latency: only the latest local event counts.
  const first = computeLatestEventLatencies(obs({ firstPendingEventMonoMs: 0 }));
  assert.equal(first.decisionLatencyMs, 300);
});

test("latency: provider createdAt is an isolated, uncalibrated estimate that may be negative", () => {
  const r = computeLatestEventLatencies(obs({ providerCreatedAtWallMs: 1_700_000_000_500, localReceiptWallMs: 1_700_000_000_440 }));
  assert.equal(r.uncalibrated.calibrated, false);
  assert.equal(r.uncalibrated.usedForGate, false);
  assert.equal(r.uncalibrated.providerDeliveryEstimateMs, -60, "clock skew shows up as a negative estimate");
  assert.equal(r.decisionLatencyMs, 300, "provider estimate does not touch decision latency");
});

test("latency: wall-clock stamps, reordering and missing fields are rejected, never silently used", () => {
  const reason = (o) => computeLatestEventLatencies(o).reason;
  assert.equal(reason(obs({ decisionMonoMs: Date.now() })), "WALL_CLOCK_IN_MONOTONIC_FIELD", "epoch ms in a monotonic field");
  assert.equal(reason(obs({ latestLocalEventMonoMs: 2_000 })), "NON_MONOTONIC_ORDER");
  assert.equal(reason(obs({ calcEndMonoMs: 1_200 })), "NON_MONOTONIC_ORDER");
  assert.equal(reason(obs({ poolSnapshotInsertedMonoMs: 5_000 })), "NON_MONOTONIC_ORDER");
  assert.equal(reason(obs({ calcStartMonoMs: undefined })), "MISSING_calcStartMonoMs");
  assert.equal(reason(obs({ decisionMonoMs: Number.NaN })), "MISSING_decisionMonoMs");
  assert.equal(reason(obs({ latestLocalEventMonoMs: -1 })), "MISSING_latestLocalEventMonoMs");
  assert.equal(reason(null), "OBSERVATION_MISSING");
});

test("latency: nearest-rank percentiles and distribution summary", () => {
  const hundred = Array.from({ length: 100 }, (_, i) => i + 1);
  assert.equal(nearestRankPercentile(hundred, 50), 50);
  assert.equal(nearestRankPercentile(hundred, 95), 95);
  assert.equal(nearestRankPercentile(hundred, 100), 100);
  assert.equal(nearestRankPercentile([7], 95), 7);
  assert.equal(nearestRankPercentile([], 50), null);

  const observations = [
    ...Array.from({ length: 20 }, (_, i) => obs({ decisionMonoMs: 1_300 + i, providerCreatedAtWallMs: 10, localReceiptWallMs: 5 })),
    obs({ decisionMonoMs: 1 }), // non-monotonic
    obs({ decisionMonoMs: Date.now() }), // wall clock
  ];
  const summary = summarizeLatencyObservations(observations);
  assert.equal(summary.observed, 22);
  assert.equal(summary.valid, 20);
  assert.equal(summary.invalid, 2);
  assert.deepEqual(summary.invalidReasons, { NON_MONOTONIC_ORDER: 1, WALL_CLOCK_IN_MONOTONIC_FIELD: 1 });
  assert.equal(summary.decisionLatencyMs.count, 20);
  assert.equal(summary.decisionLatencyMs.min, 300);
  assert.equal(summary.decisionLatencyMs.max, 319);
  assert.equal(summary.decisionLatencyMs.p50, 309);
  assert.equal(summary.queueWaitMs.p95, 250);
  assert.equal(summary.calcMs.p50, 8);
  assert.equal(summary.latestPoolSnapshotAgeMs.min, 400);
  assert.equal(summary.uncalibratedProviderDelivery.calibrated, false);
  assert.equal(summary.uncalibratedProviderDelivery.usedForGate, false);
  assert.equal(summary.uncalibratedProviderDelivery.negativeSamples, 20);
  assert.equal(summarizeLatencyObservations(undefined).decisionLatencyMs, null);
});

// =============================================================================
// 12. 30-minute shadow benchmark Go / No-Go gate
// =============================================================================

const flat = (depth, n = 6) => Array.from({ length: n }, (_, i) => ({ tMonoMs: i * 10_000, depth }));
const goodMetrics = (over = {}) => ({
  queueDepthSamples: flat(120),
  quoteParity: { exactMatch: 25, mismatches: 0 },
  staleResultDiscardActive: true,
  peakRssBytes: 420_000_000,
  broadcastsAttempted: 0,
  ...over,
});
const failedIds = (metrics, opts) => evaluateThirtyMinBenchmarkGate(metrics, opts).failedChecks;

test("gate: all five conditions satisfied => GO (read-only authorisation only)", () => {
  const verdict = evaluateThirtyMinBenchmarkGate(goodMetrics());
  assert.equal(verdict.decision, "GO");
  assert.equal(verdict.go, true);
  assert.deepEqual(verdict.failedChecks, []);
  assert.deepEqual(verdict.checks.map((c) => c.id), [
    "QUEUE_DEPTH_SLOPE_NON_POSITIVE",
    "QUOTE_PARITY_ZERO_MISMATCHES",
    "STALE_RESULT_DISCARD_ACTIVE",
    "PEAK_RSS_BELOW_LIMIT",
    "NO_BROADCAST_NO_SIGNING",
  ]);
  assert.ok(verdict.checks.every((c) => c.pass && c.reason === "OK"));
  assert.equal(verdict.schema, BENCHMARK_GATE_SCHEMA);
  assert.equal(verdict.readOnly, true);
  assert.equal(verdict.liveBroadcastCapable, false);
  assert.equal(verdict.latency, null);
  assert.equal(verdict.latencyInstrumentation, "NOT_PROVIDED");
  JSON.stringify(verdict); // fully serialisable (no BigInt)
});

test("gate: queue-depth slope must be <= 0 (exact integer arithmetic)", () => {
  assert.deepEqual(failedIds(goodMetrics({ queueDepthSamples: flat(4_700) })), [], "flat standing queue has slope exactly 0");
  const draining = Array.from({ length: 6 }, (_, i) => ({ tMonoMs: i * 10_000, depth: 600 - i * 100 }));
  assert.deepEqual(failedIds(goodMetrics({ queueDepthSamples: draining })), []);
  const symmetric = [10, 11, 10].map((depth, i) => ({ tMonoMs: i * 1000, depth }));
  assert.deepEqual(failedIds(goodMetrics({ queueDepthSamples: symmetric })), [], "zero net slope passes");

  const growing = Array.from({ length: 6 }, (_, i) => ({ tMonoMs: i * 10_000, depth: 100 + i * 50 }));
  const verdict = evaluateThirtyMinBenchmarkGate(goodMetrics({ queueDepthSamples: growing }));
  assert.deepEqual(verdict.failedChecks, ["QUEUE_DEPTH_SLOPE_NON_POSITIVE"]);
  assert.equal(verdict.decision, "NO_GO");
  assert.equal(verdict.checks[0].reason, "QUEUE_DEPTH_GROWING");
  assert.ok(verdict.checks[0].observed.slopePerMinute > 0);
  assert.equal(verdict.checks[0].observed.maxDepth, 350);

  // One-sample-at-a-time creep still fails, regardless of how small.
  const creep = [...flat(100, 99).map((s, i) => ({ ...s, tMonoMs: i * 1000 })), { tMonoMs: 99_000, depth: 101 }];
  assert.deepEqual(failedIds(goodMetrics({ queueDepthSamples: creep })), ["QUEUE_DEPTH_SLOPE_NON_POSITIVE"]);

  // Missing / malformed evidence is a failure, never a pass.
  for (const samples of [undefined, null, [], flat(0, 2), "x", [{ tMonoMs: 1, depth: -1 }, { tMonoMs: 2, depth: 1 }, { tMonoMs: 3, depth: 1 }],
    [{ tMonoMs: 1, depth: 1.5 }, { tMonoMs: 2, depth: 1 }, { tMonoMs: 3, depth: 1 }],
    [{ tMonoMs: 5, depth: 1 }, { tMonoMs: 5, depth: 1 }, { tMonoMs: 5, depth: 1 }]]) {
    assert.deepEqual(failedIds(goodMetrics({ queueDepthSamples: samples })), ["QUEUE_DEPTH_SLOPE_NON_POSITIVE"], JSON.stringify(samples));
  }
  assert.equal(queueDepthSlope(flat(10), { minSamples: 3 }).slopePerMinute, 0);
  assert.deepEqual(failedIds(goodMetrics({ queueDepthSamples: flat(1, 2) }), { minQueueSamples: 2 }), []);
});

test("gate: quote parity needs zero mismatches AND real evidence", () => {
  assert.deepEqual(failedIds(goodMetrics({ quoteParity: { exactMatch: 30, mismatches: 1 } })), ["QUOTE_PARITY_ZERO_MISMATCHES"]);
  assert.deepEqual(failedIds(goodMetrics({ quoteParity: { exactMatch: 0, mismatches: 0 } })), ["QUOTE_PARITY_ZERO_MISMATCHES"], "no samples is not parity");
  assert.deepEqual(failedIds(goodMetrics({ quoteParity: undefined })), ["QUOTE_PARITY_ZERO_MISMATCHES"]);
  assert.deepEqual(failedIds(goodMetrics({ quoteParity: { exactMatch: 5 } })), ["QUOTE_PARITY_ZERO_MISMATCHES"]);
  assert.deepEqual(failedIds(goodMetrics({ quoteParity: { exactMatch: 5, mismatches: "0" } })), ["QUOTE_PARITY_ZERO_MISMATCHES"], "strict type");
  assert.deepEqual(failedIds(goodMetrics({ quoteParity: { exactMatch: 5, mismatches: -1 } })), ["QUOTE_PARITY_ZERO_MISMATCHES"]);
  const reasons = evaluateThirtyMinBenchmarkGate(goodMetrics({ quoteParity: { exactMatch: 3, mismatches: 2 } })).checks[1].reason;
  assert.equal(reasons, "QUOTE_PARITY_MISMATCH");
});

test("gate: stale-result discard must be strictly `true`", () => {
  for (const value of [false, undefined, null, "true", 1, "yes", {}]) {
    assert.deepEqual(failedIds(goodMetrics({ staleResultDiscardActive: value })), ["STALE_RESULT_DISCARD_ACTIVE"], String(value));
  }
});

test("gate: peak RSS must be strictly below 500 MB", () => {
  assert.equal(MAX_PEAK_RSS_BYTES, 500_000_000);
  assert.deepEqual(failedIds(goodMetrics({ peakRssBytes: 499_999_999 })), []);
  assert.deepEqual(failedIds(goodMetrics({ peakRssBytes: 500_000_000 })), ["PEAK_RSS_BELOW_LIMIT"], "'< 500 MB' is strict");
  assert.deepEqual(failedIds(goodMetrics({ peakRssBytes: 7_180_000_000 })), ["PEAK_RSS_BELOW_LIMIT"]);
  for (const value of [undefined, null, Number.NaN, Infinity, -1, "400000000", 5n]) {
    assert.deepEqual(failedIds(goodMetrics({ peakRssBytes: value })), ["PEAK_RSS_BELOW_LIMIT"], String(value));
  }
  assert.deepEqual(failedIds(goodMetrics({ peakRssBytes: 900_000_000 }), { maxPeakRssBytes: 1_000_000_000 }), []);
});

test("gate: any broadcast / signing / unknown count is an immediate No-Go", () => {
  assert.deepEqual(failedIds(goodMetrics({ broadcastsAttempted: 0n })), []);
  for (const value of [1, 2, -1, undefined, null, "0", false, Number.NaN]) {
    assert.deepEqual(failedIds(goodMetrics({ broadcastsAttempted: value })), ["NO_BROADCAST_NO_SIGNING"], String(value));
  }
  assert.deepEqual(failedIds(goodMetrics({ transactionsSigned: 0 })), []);
  assert.deepEqual(failedIds(goodMetrics({ transactionsSigned: 1 })), ["NO_BROADCAST_NO_SIGNING"]);
  assert.equal(evaluateThirtyMinBenchmarkGate(goodMetrics({ transactionsSigned: 3 })).checks[4].reason, "TRANSACTIONS_SIGNED");
});

test("gate: reports every failing check together and fails closed on garbage input", () => {
  const verdict = evaluateThirtyMinBenchmarkGate({
    queueDepthSamples: [{ tMonoMs: 0, depth: 1 }, { tMonoMs: 1000, depth: 9 }, { tMonoMs: 2000, depth: 99 }],
    quoteParity: { exactMatch: 1, mismatches: 4 },
    staleResultDiscardActive: false,
    peakRssBytes: 8_000_000_000,
    broadcastsAttempted: 1,
  });
  assert.equal(verdict.decision, "NO_GO");
  assert.equal(verdict.failedChecks.length, 5);

  for (const garbage of [undefined, null, 42, "metrics", [], () => 1, {}]) {
    const v = evaluateThirtyMinBenchmarkGate(garbage);
    assert.equal(v.go, false, String(garbage));
    assert.equal(v.failedChecks.length, 5);
  }
});

test("gate: provider createdAt / latency observations are reported but can never move the decision", () => {
  const noisy = Array.from({ length: 10 }, (_, i) =>
    obs({ decisionMonoMs: 1_300 + i, providerCreatedAtWallMs: 1_700_000_000_000 + 10_000, localReceiptWallMs: 1_700_000_000_000 }),
  );
  const withLatency = evaluateThirtyMinBenchmarkGate(goodMetrics({ latencyObservations: noisy }));
  const without = evaluateThirtyMinBenchmarkGate(goodMetrics());
  assert.equal(withLatency.decision, without.decision);
  assert.equal(withLatency.latencyInstrumentation, "MONOTONIC_LATEST_LOCAL_EVENT");
  assert.equal(withLatency.latency.valid, 10);
  assert.equal(withLatency.latency.uncalibratedProviderDelivery.negativeSamples, 10);
  assert.equal(withLatency.latency.uncalibratedProviderDelivery.usedForGate, false);

  // Garbage latency evidence cannot turn a failing gate into a passing one either.
  const stillNoGo = evaluateThirtyMinBenchmarkGate(goodMetrics({ broadcastsAttempted: 1, latencyObservations: noisy }));
  assert.equal(stillNoGo.go, false);
});

test("gate: end-to-end with a real parity report", async () => {
  const report = await runLocalVsExternalQuoteParity({
    pools: POOLS.slice(0, 2),
    localQuoter: async () => 321n,
    externalQuoter: async (req) => extQuote(req.poolId, 321),
    env: DISARMED,
  });
  assert.equal(evaluateThirtyMinBenchmarkGate(goodMetrics({ quoteParity: report })).go, true);

  const bad = await runLocalVsExternalQuoteParity({
    pools: POOLS.slice(0, 2),
    localQuoter: async () => 321n,
    externalQuoter: async (req) => extQuote(req.poolId, 320),
    env: DISARMED,
  });
  assert.equal(evaluateThirtyMinBenchmarkGate(goodMetrics({ quoteParity: bad })).failedChecks[0], "QUOTE_PARITY_ZERO_MISMATCHES");
});

// =============================================================================
// 13. Static hygiene: read-only, keyless, disarmed
// =============================================================================

test("hygiene: both modules are dependency-free, keyless and cannot sign or broadcast", () => {
  for (const [name, src] of [["route_optimizer_cache", SRC_CACHE], ["quote_parity_and_canary", SRC_CANARY]]) {
    const imports = [...src.matchAll(/^\s*(?:import|export)\s[^;]*?from\s+"([^"]+)"/gms)].map((m) => m[1]);
    for (const spec of imports) {
      assert.ok(spec.startsWith("node:") || spec === "./sol_rpc_safety.mjs", `${name}: unexpected import ${spec}`);
    }
    assert.ok(!/child_process|node:fs|node:net|node:http|node:dgram|require\(/.test(src), `${name}: forbidden capability`);
    assert.ok(!/\bsendTransaction\b|\bsendBundle\b|\bsignTransaction\b|\bsendRawTransaction\b|\bKeypair\b|\bsecretKey\b/.test(src), `${name}: signing/broadcast surface`);
    assert.ok(!/SOL_JITO_LIVE_ARMED\s*[:=]\s*["']?1/.test(src), `${name}: must never arm`);
  }
  // Exactly one network call site, and it can never follow a redirect.
  assert.equal([...SRC_CANARY.matchAll(/\bfetchImpl\(/g)].length, 1);
  assert.match(SRC_CANARY, /redirect:\s*"error"/);
  assert.ok(!/method:\s*"(?:POST|PUT|PATCH|DELETE)"/i.test(SRC_CANARY), "GET only");
  assert.equal([...SRC_CANARY.matchAll(/enforceDisarmedMode\(/g)].length >= 4, true, "disarm guard on every network entrypoint");
});
