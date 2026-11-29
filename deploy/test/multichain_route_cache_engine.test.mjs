import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";
import { Worker } from "node:worker_threads";

import {
  BEAM_DEFAULT_SLIPPAGE_BPS,
  BEAM_MAX_HOPS,
  BEAM_WIDTH_MAX,
  BEAM_WIDTH_MIN,
  BPS,
  BoundedDecodeCache,
  DECODE_CACHE_MAX_ENTRIES,
  DECODE_CACHE_MAX_ESTIMATED_BYTES,
  DeterministicFailureCache,
  EXACT_HOP_QUOTE_CACHE_MAX_ENTRIES,
  ExactHopQuoteCache,
  FEE_1E10,
  FEE_PPM,
  LIVE_BROADCAST_CAPABLE,
  RouteDependencyIndex,
  RoutePriorityQueue,
  WAD,
  canonicalDependencyContentDigest,
  canonicalDependencyVersion,
  compareRoutePriority,
  computeMonotonicLatencyBreakdown,
  exactHopQuoteKey,
  feeAdjustedCyclePrescreen,
  hasRelevantDependencyUpdate,
  isCompactHopQuoteKey,
  newBeamSearchStats,
  readMonotonicNs,
  searchLiquidityAwareRoute,
  shouldSkipDeterministicFailure,
  stripSensitiveWorkerEnv,
} from "../multichain_route_cache_engine.mjs";

import { scanMultiHopSuiBeamRoutes } from "../../sui_mev_bot/sui_keeper.mjs";
import { scanMultiHopUniV4FluidCycles } from "../../univ4_fluid_bot/univ4_fluid_runner.mjs";
import { LP_FEE_DYNAMIC_FLAG } from "../../univ4_fluid_bot/univ4_scanner.mjs";
import { LiveArmViolationError } from "../../univ4_fluid_bot/rpc_safety.mjs";
import { createHyperCoreQuoteAccelerator } from "../../hypercore_evm_arb/hypercore_arb_runner.mjs";
import { SafetyError as HyperCoreSafetyError } from "../../hypercore_evm_arb/rpc_safety.mjs";
import { searchMultiHopStableDepegRoutes } from "../../stablecoin_depeg_bot/depeg_runner.mjs";
import { SafetyError as StableSafetyError } from "../../stablecoin_depeg_bot/rpc_safety.mjs";
import { ampFromA } from "../../stablecoin_depeg_bot/stableswap_math.mjs";

const CORE_SRC = fs.readFileSync(new URL("../multichain_route_cache_engine.mjs", import.meta.url), "utf8");

// Deterministic non-secret test hash fixtures (never 0x-prefixed hex64 literals)
const hexHash = (ch) => ch.repeat(64);
// Valid Base58 alphabet excludes 0, O, I, l
const suiDigest = (prefix) => {
  const clean = prefix.replace(/[0OIl]/g, "9");
  return `${clean}${"1".repeat(44 - clean.length)}`;
};

// =============================================================================
// 1. BoundedDecodeCache (4096 entries / 96 MiB dual-bounded LRU)
// =============================================================================

test("BoundedDecodeCache: defaults are 4096 entries / 96 MiB and weight = max(4096, bytes*12)", () => {
  const cache = new BoundedDecodeCache();
  const s = cache.stats();
  assert.equal(s.maxEntries, 4096);
  assert.equal(s.maxEntries, DECODE_CACHE_MAX_ENTRIES);
  assert.equal(s.maxEstimatedBytes, 96 * 1024 * 1024);
  assert.equal(s.maxEstimatedBytes, DECODE_CACHE_MAX_ESTIMATED_BYTES);

  cache.decode(Buffer.alloc(32), "pool", () => ({ ok: 1 }));
  assert.equal(cache.stats().estimatedBytes, 4096);
  cache.decode(Buffer.alloc(1_000), "pool", () => ({ ok: 2 }));
  assert.equal(cache.stats().estimatedBytes, 4096 + 12_000);
  assert.equal(BoundedDecodeCache.weightOf(Buffer.alloc(1024)), 12_288);
});

test("BoundedDecodeCache: buffer identity + decoder key, LRU eviction & byte-cap enforcement", () => {
  const cache = new BoundedDecodeCache({ maxEntries: 3, maxEstimatedBytes: 20_000 });
  const b1 = Buffer.alloc(400, 1); // weight 4800
  const b2 = Buffer.alloc(400, 2); // weight 4800
  const b3 = Buffer.alloc(400, 3); // weight 4800
  const b4 = Buffer.alloc(400, 4); // weight 4800

  let calls = 0;
  const v1 = cache.decode(b1, "curve", () => ({ id: ++calls }));
  assert.equal(cache.decode(b1, "curve", () => ({ id: ++calls })), v1);
  assert.equal(calls, 1);

  // Different decoder key on same buffer misses without double-counting buffer byte weight
  cache.decode(b1, "slot0", () => ({ id: ++calls }));
  assert.equal(calls, 2);
  assert.equal(cache.stats().estimatedBytes, 4_800);

  cache.decode(b2, "curve", () => ({ id: ++calls }));
  cache.decode(b3, "curve", () => ({ id: ++calls }));
  // Touch b1 so b2 becomes LRU
  cache.decode(b1, "curve", () => ({ id: ++calls }));
  // Insert b4 -> evicts b2 (entry cap = 3)
  cache.decode(b4, "curve", () => ({ id: ++calls }));
  assert.equal(cache.has(b2, "curve"), false);
  assert.equal(cache.has(b1, "curve"), true);
  assert.equal(cache.has(b3, "curve"), true);
  assert.equal(cache.has(b4, "curve"), true);
  assert.equal(cache.stats().evictions, 1);

  // Oversized buffer > maxEstimatedBytes skips storing without thrashing warm cache
  const huge = Buffer.alloc(3_000, 9); // weight 36_000 > 20_000
  const hugeDecoded = cache.decode(huge, "curve", () => ({ huge: true }));
  assert.deepEqual(hugeDecoded, { huge: true });
  assert.equal(cache.has(huge, "curve"), false);
  assert.equal(cache.has(b1, "curve"), true);
  assert.equal(cache.stats().oversizedSkips, 1);
  assert.ok(cache.stats().estimatedBytes <= 20_000);

  // Rejects non-Uint8Array and async decoder fail-closed
  assert.throws(() => cache.decode("not-bytes", "k", () => 1), TypeError);
  assert.throws(() => cache.decode(b1, "async-k", async () => 1), TypeError);
});

// =============================================================================
// 2. ExactHopQuoteCache (50k LRU, 43-char digest, block/slot-only hit retention)
// =============================================================================

test("ExactHopQuoteCache: 43-char digest, block/slot-only hit preservation >50%, content & freshness invalidation", () => {
  const cache = new ExactHopQuoteCache();
  assert.equal(cache.stats().maxEntries, 50_000);
  assert.equal(cache.stats().maxEntries, EXACT_HOP_QUOTE_CACHE_MAX_ENTRIES);

  const depA = { address: "pool-a", dataSha256: hexHash("a"), owner: "univ4", blockNumber: 100n, slot: 100 };
  const depB = { objectId: "0xsui-obj-b", objectDigest: suiDigest("SuiDigestAlpha"), owner: "cetus", checkpoint: 500n };

  const k1 = exactHopQuoteKey({
    hopId: "pool-a",
    direction: "USDC->WETH",
    amountIn: 10_000n,
    dependencies: [depA, depB],
    freshnessState: "fresh",
  });
  const k1Reordered = exactHopQuoteKey({
    hopId: "pool-a",
    direction: "USDC->WETH",
    amountIn: 10_000n,
    dependencies: [
      { ...depB, checkpoint: 999n },
      { ...depA, blockNumber: 999n, slot: 999, updatedAt: 9_999_999 },
    ],
    freshnessState: "fresh",
  });

  assert.equal(k1.length, 43);
  assert.equal(isCompactHopQuoteKey(k1), true);
  assert.equal(k1, k1Reordered, "reordering and block/slot/checkpoint-only refreshes must preserve exact key");

  // Warm 10 hops then run 3 block-only refresh rounds -> prove >50% hit rate (75%+)
  const hops = Array.from({ length: 10 }, (_, idx) => ({
    hopId: `hop-${idx}`,
    direction: "A->B",
    amountIn: 1_000_000n,
    dependencies: [{ address: `pool-${idx}`, dataSha256: hexHash(idx.toString(16)), blockNumber: 1n }],
    freshnessState: "fresh",
  }));
  let computeCount = 0;
  for (let block = 1n; block <= 4n; block += 1n) {
    for (const h of hops) {
      const desc = {
        ...h,
        dependencies: [{ ...h.dependencies[0], blockNumber: block, slot: Number(block) }],
      };
      cache.getOrCompute(desc, () => {
        computeCount += 1;
        return 999_000n + block;
      });
    }
  }
  assert.equal(computeCount, 10, "3 block-only refreshes must compute 0 extra quotes");
  assert.equal(cache.stats().hits, 30);
  assert.equal(cache.stats().misses, 10);
  assert.ok(cache.stats().hitRate >= 0.75, `expected >=75% hit rate, got ${cache.stats().hitRate}`);

  // Content hash change invalidates immediately and purges superseded lane entry
  const mutatedDesc = {
    ...hops[0],
    dependencies: [{ address: "pool-0", dataSha256: hexHash("f"), blockNumber: 5n }],
  };
  const beforeEntries = cache.size;
  const rMut = cache.getOrCompute(mutatedDesc, () => 888_888n);
  assert.equal(rMut.hit, false);
  assert.equal(rMut.value, 888_888n);
  assert.equal(cache.size, beforeEntries, "superseded entry for same lane must be purged immediately");
  assert.equal(cache.stats().supersededPurged, 1);

  // Freshness boundary crossing invalidates immediately
  const staleDesc = { ...mutatedDesc, freshnessState: "stale" };
  assert.equal(cache.get(staleDesc).hit, false);

  // Conflicting duplicate dependency fails closed
  assert.throws(
    () =>
      canonicalDependencyVersion([
        { address: "dup", dataSha256: hexHash("a") },
        { address: "dup", dataSha256: hexHash("b") },
      ]),
    RangeError,
  );
  // Rejects undefined and async compute
  assert.throws(() => cache.set(mutatedDesc, undefined), TypeError);
  assert.throws(() => cache.getOrCompute({ ...mutatedDesc, amountIn: 2n }, async () => 1n), TypeError);
});

// =============================================================================
// 3. DeterministicFailureCache + shouldSkipDeterministicFailure
// =============================================================================

test("DeterministicFailureCache: skips unchanged content, drops on content change, refuses transient errors", () => {
  assert.equal(shouldSkipDeterministicFailure("v1", "v1"), true);
  assert.equal(shouldSkipDeterministicFailure("v1", "v2"), false);
  assert.equal(shouldSkipDeterministicFailure("", ""), false);

  const fc = new DeterministicFailureCache({ maxEntries: 2 });
  const v1 = canonicalDependencyContentDigest([{ address: "p1", dataSha256: hexHash("1") }]);
  const v2 = canonicalDependencyContentDigest([{ address: "p1", dataSha256: hexHash("2") }]);

  assert.equal(fc.record("route-1", v1, { reason: "TICK_RANGE_UNCOVERED" }), true);
  assert.equal(fc.shouldSkip("route-1", v1), true);
  assert.equal(fc.shouldSkip("route-1", v2), false, "content mutation must void failure cache");
  assert.equal(fc.size, 0);
  assert.equal(fc.stats().versionChanges, 1);

  // Transient errors are NEVER cached
  for (const transient of ["STALE_TELEMETRY", "RPC_TIMEOUT", "rate_limit_429", "network_abort", "HYDRATION_PENDING"]) {
    assert.equal(fc.record("route-transient", v1, { reason: transient }), false);
  }
  assert.equal(fc.shouldSkip("route-transient", v1), false);
  assert.equal(fc.stats().refusedNonDeterministic, 5);

  // Bounded eviction
  fc.record("rA", v1, { reason: "NO_LIQUIDITY" });
  fc.record("rB", v1, { reason: "NO_LIQUIDITY" });
  fc.record("rC", v1, { reason: "NO_LIQUIDITY" });
  assert.equal(fc.size, 2);
  assert.equal(fc.stats().evictions, 1);
  assert.equal(fc.shouldSkip("rA", v1), false);
});

// =============================================================================
// 4. RouteDependencyIndex + hasRelevantDependencyUpdate
// =============================================================================

test("RouteDependencyIndex & hasRelevantDependencyUpdate: bare strings never split by char; selective O(affected)", () => {
  const deps = ["PoolAlpha", "TickBitmap0x12"];
  assert.equal(hasRelevantDependencyUpdate(deps, "P"), false, "bare string 'P' must NOT match 'PoolAlpha'");
  assert.equal(hasRelevantDependencyUpdate(deps, "PoolAlpha"), true);
  assert.equal(hasRelevantDependencyUpdate(deps, "UnrelatedPool"), false);
  assert.equal(hasRelevantDependencyUpdate([{ poolId: "PoolAlpha" }], new Set(["PoolAlpha"])), true);

  const idx = new RouteDependencyIndex();
  idx.register("r1", ["pool-A", "bitmap-1"]);
  idx.register("r2", ["pool-B", "bitmap-2"]);
  idx.register("r3", [{ objectId: "pool-A" }, { address: "pool-C" }]);

  assert.deepEqual([...idx.routesAffectedBy("pool-A")].sort(), ["r1", "r3"]);
  assert.deepEqual([...idx.routesAffectedBy("p")], [], "single char string must not match prefix");
  assert.deepEqual([...idx.routesAffectedBy(["bitmap-2"])], ["r2"]);
  assert.deepEqual([...idx.routesAffectedBy("pool-Z")], []);

  idx.unregister("r1");
  assert.deepEqual([...idx.routesAffectedBy("pool-A")], ["r3"]);
  assert.deepEqual([...idx.routesAffectedBy("bitmap-1")], []);
});

// =============================================================================
// 5. RoutePriorityQueue + compareRoutePriority
// =============================================================================

test("RoutePriorityQueue & compareRoutePriority: hydration, fairness rotation, liquidity, spot & O(log N) repair", () => {
  const q = new RoutePriorityQueue({ maxSize: 4 });
  q.set({ id: "r-unhydrated", hydration: 0, executable: true, lastServed: 0, liquidity: 10_000n, effectiveSpot: 1.05 });
  q.set({ id: "r-nonexec", hydration: 1, executable: false, lastServed: 0, liquidity: 10_000n, effectiveSpot: 1.05 });
  q.set({ id: "r-deep", hydration: 1, executable: true, lastServed: 1, liquidity: 5_000n, effectiveSpot: 1.01 });
  q.set({ id: "r-shallow", hydration: 1, executable: true, lastServed: 1, liquidity: 1_000n, effectiveSpot: 1.09 });

  // Bounded capacity rejects 5th unique item fail-closed
  assert.equal(q.set({ id: "r-overflow", hydration: 1, executable: true, lastServed: 0 }), false);
  assert.equal(q.rejectedFull, 1);

  // r-deep beats r-shallow (same hydration/executable/lastServed, deeper liquidity)
  assert.equal(q.peek().id, "r-deep");

  // Fairness rotation: after serving r-deep (lastServed -> 2), r-shallow moves ahead in O(log N)!
  q.set({ id: "r-deep", hydration: 1, executable: true, lastServed: 2, liquidity: 5_000n, effectiveSpot: 1.01 });
  assert.equal(q.size, 4, "in-place update must not duplicate entry");
  assert.equal(q.pop().id, "r-shallow");
  assert.equal(q.pop().id, "r-deep");
  assert.equal(q.pop().id, "r-nonexec");
  assert.equal(q.pop().id, "r-unhydrated");
  assert.equal(q.pop(), undefined);

  // NaN safety in comparator
  assert.ok(
    compareRoutePriority(
      { id: "a", hydration: 1, executable: true, lastServed: 0, liquidity: 100n, effectiveSpot: 1.02 },
      { id: "b", hydration: 1, executable: true, lastServed: 0, liquidity: 100n, effectiveSpot: Number.NaN },
    ) < 0,
  );
});

// =============================================================================
// 6. feeAdjustedCyclePrescreen (exact BigInt 2-4 hop prescreen)
// =============================================================================

test("feeAdjustedCyclePrescreen: exact BigInt spot_prod * Π(1-fee) > 1.0 across 2-4 hops", () => {
  // 2-hop profitable: 1.005 * 1.000 * (1 - 0.0005) * (1 - 0.0005) > 1.0 (~+40 bps)
  const pass2 = feeAdjustedCyclePrescreen([
    { poolId: "p1", tokenIn: "USDC", tokenOut: "WETH", spotPriceWad: (WAD * 1005n) / 1000n, feeBps: 5n },
    { poolId: "p2", tokenIn: "WETH", tokenOut: "USDC", spotPriceWad: WAD, feeBps: 5n },
  ]);
  assert.equal(pass2.passed, true);
  assert.ok(pass2.netCycleProductWad > WAD);
  assert.ok(pass2.netEdgeBps >= 39n);

  // 3-hop profitable with mixed fee units (ppm, bps, Curve 1e10)
  const pass3 = feeAdjustedCyclePrescreen([
    { poolId: "p1", tokenIn: "A", tokenOut: "B", spotNumerator: 101n, spotDenominator: 100n, feePpm: 500n },
    { poolId: "p2", tokenIn: "B", tokenOut: "C", spotNumerator: 1005n, spotDenominator: 1000n, feeBps: 5n },
    { poolId: "p3", tokenIn: "C", tokenOut: "A", spotPriceWad: WAD, fee1e10: 1_000_000n },
  ]);
  assert.equal(pass3.passed, true);
  assert.equal(pass3.hopCount, 3);

  // 4-hop unprofitable once fees are applied (gross +10 bps, fees = 20 bps -> fails)
  const fail4 = feeAdjustedCyclePrescreen([
    { poolId: "p1", tokenIn: "A", tokenOut: "B", spotPriceWad: (WAD * 1001n) / 1000n, feeBps: 5n },
    { poolId: "p2", tokenIn: "B", tokenOut: "C", spotPriceWad: WAD, feeBps: 5n },
    { poolId: "p3", tokenIn: "C", tokenOut: "D", spotPriceWad: WAD, feeBps: 5n },
    { poolId: "p4", tokenIn: "D", tokenOut: "A", spotPriceWad: WAD, feeBps: 5n },
  ]);
  assert.equal(fail4.passed, false);
  assert.equal(fail4.reason, "BELOW_FEE_ADJUSTED_THRESHOLD");
  assert.ok(fail4.netEdgeBps < 0n);

  // Rejects duplicate pool IDs, unclosed cycles, and hop count > 4
  assert.equal(
    feeAdjustedCyclePrescreen([
      { poolId: "dup", tokenIn: "A", tokenOut: "B", spotPriceWad: 2n * WAD },
      { poolId: "dup", tokenIn: "B", tokenOut: "A", spotPriceWad: 2n * WAD },
    ]).reason,
    "DUPLICATE_POOL_ID",
  );
  assert.equal(
    feeAdjustedCyclePrescreen([
      { poolId: "p1", tokenIn: "A", tokenOut: "B", spotPriceWad: 2n * WAD },
      { poolId: "p2", tokenIn: "B", tokenOut: "C", spotPriceWad: 2n * WAD },
    ]).reason,
    "CYCLE_NOT_CLOSED",
  );
  assert.equal(feeAdjustedCyclePrescreen([{ poolId: "p1", spotPriceWad: 2n * WAD }]).reason, "HOP_COUNT_OUT_OF_RANGE");
});

// =============================================================================
// 7. searchLiquidityAwareRoute (bounded beam 1..16, hidden routes, distinct pools)
// =============================================================================

test("searchLiquidityAwareRoute: discovers hidden route, enforces distinct pools, exact floor haircut & liquidity tiebreak", () => {
  // Hidden route test:
  // Leg 0: pool-greedy outputs 1050 (highest leg-0!), but shares poolId with the ONLY good leg-2 pool ("pool-shared")!
  // Leg 0: pool-hidden outputs 1020 (runner-up on leg 0), allowing leg 2 to use "pool-shared" for a massive 1250 finish!
  const optionsByHop = [
    [
      { poolId: "pool-shared", tokenIn: "USDC", tokenOut: "WETH", liquidity: 500n, mult: 1050n },
      { poolId: "pool-hidden", tokenIn: "USDC", tokenOut: "WETH", liquidity: 2_000n, mult: 1020n },
    ],
    [
      { poolId: "pool-mid", tokenIn: "WETH", tokenOut: "WBTC", liquidity: 3_000n, mult: 1000n },
    ],
    [
      { poolId: "pool-shared", tokenIn: "WBTC", tokenOut: "USDC", liquidity: 4_000n, mult: 1250n },
      { poolId: "pool-weak", tokenIn: "WBTC", tokenOut: "USDC", liquidity: 1_000n, mult: 980n },
    ],
  ];
  const quoter = (hop, amt) => (amt * hop.mult) / 1000n;

  // Greedy beamWidth = 1 keeps ONLY "pool-shared" at leg 0, so leg 2 CANNOT reuse "pool-shared" and gets stuck with pool-weak!
  const greedyStats = newBeamSearchStats();
  const greedy = searchLiquidityAwareRoute(optionsByHop, 100_000n, quoter, {
    beamWidth: 1,
    slippageBps: 2n,
    stats: greedyStats,
  });
  assert.ok(greedy);
  assert.deepEqual(greedy.poolIds, ["pool-shared", "pool-mid", "pool-weak"]);
  assert.ok(greedyStats.duplicatePoolRejected >= 1, "reusing pool-shared must be blocked");

  // Bounded beamWidth = 4 retains "pool-hidden" and unlocks the hidden 3-hop winner!
  const beam = searchLiquidityAwareRoute(optionsByHop, 100_000n, quoter, {
    beamWidth: 4,
    slippageBps: 2n,
  });
  assert.ok(beam);
  assert.deepEqual(beam.poolIds, ["pool-hidden", "pool-mid", "pool-shared"]);
  assert.equal(new Set(beam.poolIds).size, 3, "strictly distinct pool IDs");
  assert.ok(beam.expectedOut > greedy.expectedOut, "beam width 4 discovers superior hidden route");

  // Exact floor slippage haircut proof across every hop:
  // hop0: floor(100_000 * 1020 / 1000) = 102_000 -> floor(102_000 * 9998 / 10000) = 101_979
  // hop1: floor(101_979 * 1000 / 1000) = 101_979 -> floor(101_979 * 9998 / 10000) = 101_958
  // hop2: floor(101_958 * 1250 / 1000) = 127_447 -> floor(127_447 * 9998 / 10000) = 127_421
  assert.deepEqual(beam.hopOutputs, [101_979n, 101_958n, 127_421n]);
  assert.equal(beam.expectedOut, 127_421n);

  // Liquidity tiebreak when outputs are identical
  const tie = searchLiquidityAwareRoute(
    [
      [
        { poolId: "thin", tokenIn: "A", tokenOut: "B", liquidity: 100n },
        { poolId: "deep", tokenIn: "A", tokenOut: "B", liquidity: 9_000n },
      ],
      [{ poolId: "exit", tokenIn: "B", tokenOut: "A", liquidity: 5_000n }],
    ],
    10_000n,
    (_hop, amt) => amt,
    { beamWidth: 4, slippageBps: 0n },
  );
  assert.deepEqual(tie.poolIds, ["deep", "exit"]);
  assert.equal(tie.bottleneckLiquidity, 5_000n);

  // Beam width clamping 1..16
  assert.equal(
    searchLiquidityAwareRoute(optionsByHop, 100_000n, quoter, { beamWidth: 999 }).beamWidth,
    BEAM_WIDTH_MAX,
  );
  assert.equal(
    searchLiquidityAwareRoute(optionsByHop, 100_000n, quoter, { beamWidth: 0 }).beamWidth,
    BEAM_WIDTH_MIN,
  );
  assert.equal(BEAM_DEFAULT_SLIPPAGE_BPS, 2n);
  assert.equal(BEAM_MAX_HOPS, 8);
});

// =============================================================================
// 8. stripSensitiveWorkerEnv
// =============================================================================

test("stripSensitiveWorkerEnv: strips all secrets/RPC URLs/NODE_OPTIONS and safely isolates Worker threads", async () => {
  const sampleEnv = {
    NODE_ENV: "production",
    APEX_BOT: "sui_keeper",
    SUI_MEV_LIVE_ARMED: "0",
    SUI_PRIVATE_KEY: "DUMMY_KEY",
    API_SECRET_VALUE: "PLACEHOLDER_SECRET",
    JITO_AUTH_HEADER: "PLACEHOLDER_AUTH",
    ALCHEMY_API_KEY: "PLACEHOLDER_API",
    PRIMARY_RPC_URL: "https://rpc.example.invalid/PLACEHOLDER",
    TREASURY_WALLET_SEED: "PLACEHOLDER_WALLET",
    NODE_OPTIONS: "--inspect=0.0.0.0:9229",
    TELEGRAM_BOT_TOKEN: "PLACEHOLDER_TOKEN",
    DB_PASSWORD: "PLACEHOLDER_PASS",
    CUSTOM_SIGNER_HEX: "PLACEHOLDER_CUSTOM",
    NON_STRING: 12345,
  };
  const snapshotBefore = { ...sampleEnv };
  const cleaned = stripSensitiveWorkerEnv(sampleEnv, { extraPatterns: [/SIGNER/gi] });

  // Original input is never mutated
  assert.deepEqual(sampleEnv, snapshotBefore);

  assert.deepEqual(cleaned, {
    NODE_ENV: "production",
    APEX_BOT: "sui_keeper",
    SUI_MEV_LIVE_ARMED: "0",
  });

  // Verify real Node Worker receives ONLY stripped keys
  const workerKeys = await new Promise((resolve, reject) => {
    const w = new Worker(
      `import { parentPort } from "node:worker_threads"; parentPort.postMessage(Object.keys(process.env).sort());`,
      { eval: true, env: cleaned },
    );
    w.once("message", resolve);
    w.once("error", reject);
  });
  assert.equal(workerKeys.includes("SUI_PRIVATE_KEY"), false);
  assert.equal(workerKeys.includes("NODE_OPTIONS"), false);
  assert.equal(workerKeys.includes("PRIMARY_RPC_URL"), false);
  assert.equal(workerKeys.includes("APEX_BOT"), true);
});

// =============================================================================
// 9. E2E Integration 1: sui_mev_bot — scanMultiHopSuiBeamRoutes
// =============================================================================

test("E2E sui_mev_bot: native object-digest ExactHopQuoteCache (>50% hits on checkpoint refresh), beam discovery & disarm guard", () => {
  const quoteCache = new ExactHopQuoteCache();
  const failureCache = new DeterministicFailureCache();
  const depIndex = new RouteDependencyIndex();
  const nowMs = 1_764_500_000_000;

  let digestDeepBook = suiDigest("DeepBookObjDigestV1");
  const digestCetus = suiDigest("CetusPoolObjDigestV1");
  const digestTurbos = suiDigest("TurbosPoolObjDigestV1");
  const digestSpringLst = suiDigest("SpringSuiLstDigestV1");

  const buildRoutes = (checkpoint) => [
    {
      id: "sui-3hop-sui-afsui-usdc-sui",
      checkpoint,
      timestampMs: nowMs,
      inputMist: 100_000_000_000n, // 100 SUI
      gasCostMist: 2_500_000n,
      optionsByHop: [
        // Leg 0: SUI -> afSUI (Cetus shallow/high-spot trap vs SpringSui LST deep hidden winner!)
        [
          {
            poolId: "0xcetus_sui_afsui",
            venue: "cetus",
            tokenIn: "0x2::sui::SUI",
            tokenOut: "0xaf::afsui::AFSUI",
            spotPriceWad: (WAD * 1010n) / 1000n,
            feeBps: 5n,
            liquidityMist: 250_000_000_000n, // shallow -> heavy slippage at 100 SUI!
            objectDigest: digestCetus,
          },
          {
            poolId: "0xspring_sui_lst",
            venue: "spring_sui",
            tokenIn: "0x2::sui::SUI",
            tokenOut: "0xaf::afsui::AFSUI",
            spotPriceWad: (WAD * 1008n) / 1000n,
            feeBps: 1n,
            liquidityMist: 50_000_000_000_000n, // 50,000 SUI deep -> crushes Cetus at 100 SUI!
            objectDigest: digestSpringLst,
          },
        ],
        // Leg 1: afSUI -> USDC on Turbos
        [
          {
            poolId: "0xturbos_afsui_usdc",
            venue: "turbos",
            tokenIn: "0xaf::afsui::AFSUI",
            tokenOut: "0xusdc::usdc::USDC",
            spotPriceWad: (WAD * 1006n) / 1000n,
            feeBps: 5n,
            liquidityMist: 40_000_000_000_000n,
            objectDigest: digestTurbos,
          },
        ],
        // Leg 2: USDC -> SUI on DeepBook V3 (plus duplicate pool trap reusing leg-1 Turbos poolId!)
        [
          {
            poolId: "0xturbos_afsui_usdc",
            venue: "turbos",
            tokenIn: "0xusdc::usdc::USDC",
            tokenOut: "0x2::sui::SUI",
            spotPriceWad: (WAD * 1500n) / 1000n, // fake 50% edge reusing leg-1 poolId -> MUST BE BLOCKED
            feeBps: 0n,
            liquidityMist: 50_000_000_000_000n,
            objectDigest: digestTurbos,
          },
          {
            poolId: "0xdeepbook_v3_usdc_sui",
            venue: "deepbook_v3",
            tokenIn: "0xusdc::usdc::USDC",
            tokenOut: "0x2::sui::SUI",
            spotPriceWad: (WAD * 1003n) / 1000n,
            feeBps: 2n,
            liquidityMist: 60_000_000_000_000n,
            objectDigest: digestDeepBook,
          },
        ],
      ],
    },
    {
      id: "sui-2hop-losing-prescreened",
      checkpoint,
      timestampMs: nowMs,
      inputMist: 50_000_000_000n,
      optionsByHop: [
        [
          {
            poolId: "0xcetus_lose_1",
            venue: "cetus",
            tokenIn: "0x2::sui::SUI",
            tokenOut: "0xusdc::usdc::USDC",
            spotPriceWad: WAD,
            feeBps: 25n,
            liquidityMist: 10_000_000_000_000n,
            objectDigest: suiDigest("LoseObjDigestOne"),
          },
        ],
        [
          {
            poolId: "0xturbos_lose_2",
            venue: "turbos",
            tokenIn: "0xusdc::usdc::USDC",
            tokenOut: "0x2::sui::SUI",
            spotPriceWad: WAD,
            feeBps: 25n,
            liquidityMist: 10_000_000_000_000n,
            objectDigest: suiDigest("LoseObjDigestTwo"),
          },
        ],
      ],
    },
  ];

  // Round 1 (checkpoint 1000): cold cache, discovers hidden deep LST -> Turbos -> DeepBook V3 3-hop winner
  const r1 = scanMultiHopSuiBeamRoutes({
    routes: buildRoutes(1000n),
    quoteCache,
    failureCache,
    depIndex,
    checkpoint: 1000n,
    nowMs,
    beamWidth: 4,
    slippageBps: 2n,
    env: { SUI_MEV_LIVE_ARMED: "0" },
  });
  assert.equal(r1.dryRunOnly, true);
  assert.equal(r1.liveArmed, false);
  assert.equal(r1.broadcastsAttempted, 0);
  assert.equal(r1.prescreenedOut, 1, "losing 2-hop cycle pruned before beam quoting");
  assert.equal(r1.profitableCount, 1);
  assert.deepEqual(r1.best.poolIds, ["0xspring_sui_lst", "0xturbos_afsui_usdc", "0xdeepbook_v3_usdc_sui"]);
  assert.equal(new Set(r1.best.poolIds).size, 3, "strict distinct pool IDs enforced on Sui");
  assert.ok(r1.beamStats.duplicatePoolRejected >= 2, "duplicate leg-1 pool reuse must be blocked");
  assert.ok(r1.best.netProfitMist > 0n);

  // Rounds 2-4 (checkpoints 1001..1003): checkpoint-only refreshes, SAME native Sui object digests!
  for (const cp of [1001n, 1002n, 1003n]) {
    const rNext = scanMultiHopSuiBeamRoutes({
      routes: buildRoutes(cp),
      quoteCache,
      failureCache,
      depIndex,
      checkpoint: cp,
      nowMs,
      beamWidth: 4,
      slippageBps: 2n,
      env: { SUI_MEV_LIVE_ARMED: "0" },
    });
    assert.equal(rNext.skippedDeterministicFailures, 1, "losing route skipped via DeterministicFailureCache");
    assert.equal(rNext.best.quoteMisses, 0, "checkpoint-only refresh must preserve 100% hop quote hits");
    assert.ok(rNext.best.quoteHits > 0);
  }
  assert.ok(quoteCache.stats().hitRate > 0.70, `expected >70% hit rate, got ${quoteCache.stats().hitRate}`);

  // Round 5: mutate ONLY DeepBook V3 native object digest -> immediate invalidation on that hop only!
  digestDeepBook = suiDigest("DeepBookObjDigestV2");
  const r5 = scanMultiHopSuiBeamRoutes({
    routes: buildRoutes(1004n),
    quoteCache,
    failureCache,
    depIndex,
    checkpoint: 1004n,
    nowMs,
    beamWidth: 4,
    slippageBps: 2n,
    env: { SUI_MEV_LIVE_ARMED: "0" },
  });
  assert.ok(r5.best.quoteMisses >= 1, "mutated Sui object digest must invalidate DeepBook hop");
  assert.ok(r5.best.quoteHits >= 2, "unchanged Cetus/LST/Turbos hops stay warm in cache");
  assert.ok(quoteCache.stats().supersededPurged >= 1);

  // Disarmed invariant: SUI_MEV_LIVE_ARMED=1 MUST fail closed
  assert.throws(
    () => scanMultiHopSuiBeamRoutes({ routes: buildRoutes(1004n), nowMs, env: { SUI_MEV_LIVE_ARMED: "1" } }),
    /SUI_MEV_LIVE_ARMED/,
  );
});

// =============================================================================
// 10. E2E Integration 2: univ4_fluid_bot — scanMultiHopUniV4FluidCycles
// =============================================================================

test("E2E univ4_fluid_bot: selective PoolId/tick-bitmap invalidation, >50% cache hits, Fluid Smart-Collateral & zero-delta invariant", () => {
  const quoteCache = new ExactHopQuoteCache();
  const failureCache = new DeterministicFailureCache();
  const depIndex = new RouteDependencyIndex();
  const nowMs = 1_764_500_000_000;

  let v4TickBitmapHash = hexHash("1");
  const v4PoolHashA = hexHash("2");
  const fluidPoolHashB = hexHash("3");
  const v4PoolHashC = hexHash("4");
  const unrelatedHash = hexHash("5");

  const makeRoutes = () => [
    {
      id: "v4-fluid-3hop-usdc-weth-wsteth-usdc",
      settlementToken: "USDC",
      inputWad: 10_000n * WAD,
      gasCostWad: 2n * WAD,
      timestampMs: nowMs,
      optionsByHop: [
        // Leg 0: UniV4 singleton dynamic-fee hook pool with tick-bitmap dependency
        [
          {
            poolId: "v4-pool-usdc-weth",
            venue: "univ4",
            tokenIn: "USDC",
            tokenOut: "WETH",
            spotPriceWad: (WAD * 1_000n) / 3_000_000n, // 1/3000 WETH per USDC
            poolLiquidityInWad: 5_000_000n * WAD,
            poolKeyFee: LP_FEE_DYNAMIC_FLAG,
            beforeSwapFeePpm: 200n,
            stateHash: v4PoolHashA,
            tickBitmapId: "v4-bitmap-usdc-weth-word-42",
            tickBitmapHash: v4TickBitmapHash,
          },
        ],
        // Leg 1: Fluid Smart-Collateral + Smart-Debt DEX with smart fee rebate vs higher-fee V3 neighbor
        [
          {
            poolId: "v3-weth-wsteth-30bp",
            venue: "univ3",
            tokenIn: "WETH",
            tokenOut: "wstETH",
            spotPriceWad: (WAD * 900n) / 1000n,
            feePpm: 3_000n,
            poolLiquidityInWad: 1_000n * WAD,
            stateHash: hexHash("9"),
          },
          {
            poolId: "fluid-smart-weth-wsteth",
            venue: "fluid",
            tokenIn: "WETH",
            tokenOut: "wstETH",
            spotPriceWad: (WAD * 902n) / 1000n,
            fluidFeePpm: 500n,
            smartRebatePpm: 300n, // 2bp net Fluid Smart-Collateral fee!
            smartColReserveInWad: 6_000n * WAD,
            smartDebtReserveInWad: 4_000n * WAD,
            stateHash: fluidPoolHashB,
          },
        ],
        // Leg 2: UniV4 singleton exit wstETH -> USDC
        [
          {
            poolId: "v4-pool-wsteth-usdc",
            venue: "univ4",
            tokenIn: "wstETH",
            tokenOut: "USDC",
            spotPriceWad: 3_360n * WAD, // ~+100bp cycle edge
            baseLpFeePpm: 300n,
            poolLiquidityInWad: 8_000n * WAD,
            stateHash: v4PoolHashC,
          },
        ],
      ],
    },
    {
      id: "v4-unrelated-dai-usdc",
      settlementToken: "USDC",
      inputWad: 5_000n * WAD,
      gasCostWad: 1n * WAD,
      timestampMs: nowMs,
      optionsByHop: [
        [
          {
            poolId: "v4-pool-usdc-dai",
            venue: "univ4",
            tokenIn: "USDC",
            tokenOut: "DAI",
            spotPriceWad: (WAD * 1005n) / 1000n,
            baseLpFeePpm: 100n,
            poolLiquidityInWad: 10_000_000n * WAD,
            stateHash: unrelatedHash,
          },
        ],
        [
          {
            poolId: "fluid-pool-dai-usdc",
            venue: "fluid",
            tokenIn: "DAI",
            tokenOut: "USDC",
            spotPriceWad: WAD,
            fluidFeePpm: 100n,
            smartRebatePpm: 50n,
            smartColReserveInWad: 5_000_000n * WAD,
            smartDebtReserveInWad: 5_000_000n * WAD,
            stateHash: hexHash("6"),
          },
        ],
      ],
    },
  ];

  // Initial scan on block 20_000_000
  const s1 = scanMultiHopUniV4FluidCycles({
    routes: makeRoutes(),
    quoteCache,
    failureCache,
    depIndex,
    blockNumber: 20_000_000n,
    nowMs,
    env: { UNIV4_FLUID_LIVE_ARMED: "0" },
  });
  assert.equal(s1.dryRunOnly, true);
  assert.equal(s1.liveArmed, false);
  assert.equal(s1.liveBroadcastCapable, false);
  assert.equal(s1.executableCount, 2);
  const hybrid = s1.executableRoutes.find((r) => r.routeId === "v4-fluid-3hop-usdc-weth-wsteth-usdc");
  assert.ok(hybrid);
  assert.deepEqual(hybrid.poolIds, ["v4-pool-usdc-weth", "fluid-smart-weth-wsteth", "v4-pool-wsteth-usdc"]);
  assert.equal(hybrid.deltaCheck.invariantPassed, true, "PoolManager unlock zero-delta invariant must pass");
  assert.equal(hybrid.flashAccountingFeeBps, 0n);

  // Block-only refreshes (blocks 20_000_001..20_000_003) -> 100% cache hit preservation (>50% overall)
  for (const blk of [20_000_001n, 20_000_002n, 20_000_003n]) {
    const sBlk = scanMultiHopUniV4FluidCycles({
      routes: makeRoutes(),
      quoteCache,
      failureCache,
      depIndex,
      blockNumber: blk,
      nowMs,
      env: { UNIV4_FLUID_LIVE_ARMED: "0" },
    });
    assert.equal(sBlk.results.every((r) => r.quoteMisses === 0), true);
  }
  assert.ok(quoteCache.stats().hitRate > 0.70, `expected >70% hit rate, got ${quoteCache.stats().hitRate}`);

  // Selective tick-bitmap invalidation: mutate ONLY v4-bitmap-usdc-weth-word-42!
  v4TickBitmapHash = hexHash("e");
  const sSelective = scanMultiHopUniV4FluidCycles({
    routes: makeRoutes(),
    updatedDependencies: "v4-bitmap-usdc-weth-word-42",
    quoteCache,
    failureCache,
    depIndex,
    blockNumber: 20_000_004n,
    nowMs,
    env: { UNIV4_FLUID_LIVE_ARMED: "0" },
  });
  assert.equal(sSelective.scannedRoutes, 1, "only the 1 route touching mutated tick-bitmap is rescanned");
  assert.equal(sSelective.unaffectedSkipped, 1, "unrelated DAI/USDC route skipped completely");
  assert.deepEqual(sSelective.affectedRouteIds, ["v4-fluid-3hop-usdc-weth-wsteth-usdc"]);
  assert.equal(sSelective.results[0].quoteMisses, 1, "only leg-0 V4 hop with changed tick-bitmap missed cache");
  assert.ok(sSelective.results[0].quoteHits >= 2, "Fluid & exit V4 hops remained cached!");

  // Disarmed invariant: UNIV4_FLUID_LIVE_ARMED=1 MUST throw LiveArmViolationError
  assert.throws(
    () => scanMultiHopUniV4FluidCycles({ routes: makeRoutes(), nowMs, env: { UNIV4_FLUID_LIVE_ARMED: "1" } }),
    LiveArmViolationError,
  );
});

// =============================================================================
// 11. E2E Integration 3: hypercore_evm_arb — createHyperCoreQuoteAccelerator
// =============================================================================

test("E2E hypercore_evm_arb: block-versioned ExactHopQuoteCache, selective pool invalidation & hrtime.bigint() monotonic latency separation", () => {
  // Deterministic monotonic nanosecond clock simulating process.hrtime.bigint()
  let monoNs = 5_000_000_000n;
  const stepClock = () => {
    monoNs += 250_000n; // +0.25 ms per stamp
    return monoNs;
  };

  const accel = createHyperCoreQuoteAccelerator({
    env: { HYPERCORE_ARB_LIVE_ARMED: "0" },
    clockNs: stepClock,
  });

  accel.registerRoute("route-whype", ["prjx_WHYPE_USDC_5bp", "hyperswap_WHYPE_USDC_5bp"]);
  accel.registerRoute("route-ubtc", ["prjx_UBTC_USDC_5bp", "woofi_UBTC_USDC_pmm"]);

  const hPrjxWhype = hexHash("a");
  const hHyperWhypeV1 = hexHash("b");
  const hHyperWhypeV2 = hexHash("c");
  const hPrjxUbtc = hexHash("d");
  const hWoofiUbtc = hexHash("e");

  // Block 100: initial snapshot
  const b100 = accel.ingestBlockUpdate({
    blockNumber: 100n,
    poolUpdates: [
      { poolId: "prjx_WHYPE_USDC_5bp", dataSha256: hPrjxWhype, dex: "PRJX" },
      { poolId: "hyperswap_WHYPE_USDC_5bp", dataSha256: hHyperWhypeV1, dex: "HyperSwap" },
      { poolId: "prjx_UBTC_USDC_5bp", dataSha256: hPrjxUbtc, dex: "PRJX" },
      { poolId: "woofi_UBTC_USDC_pmm", dataSha256: hWoofiUbtc, dex: "WOOFi" },
    ],
  });
  assert.equal(b100.contentChangedPools.length, 4);
  assert.equal(b100.blockOnlyRefreshes, 0);

  let quoteExecs = 0;
  const runAllQuotes = (skewedProviderWallMs = null, localWallMs = null) => [
    accel.quoteHop({
      hopId: "prjx_WHYPE_USDC_5bp",
      direction: "USDC->WHYPE",
      amountIn: 10_000_000_000n,
      compute: () => {
        quoteExecs += 1;
        return 392_100_000_000_000_000_000n;
      },
      providerCreatedAtWallMs: skewedProviderWallMs,
      localReceiptWallMs: localWallMs,
    }),
    accel.quoteHop({
      hopId: "hyperswap_WHYPE_USDC_5bp",
      direction: "WHYPE->USDC",
      amountIn: 392_100_000_000_000_000_000n,
      compute: () => {
        quoteExecs += 1;
        return 10_052_000_000n;
      },
    }),
    accel.quoteHop({
      hopId: "prjx_UBTC_USDC_5bp",
      direction: "USDC->UBTC",
      amountIn: 10_000_000_000n,
      compute: () => {
        quoteExecs += 1;
        return 10_531_000n;
      },
    }),
    accel.quoteHop({
      hopId: "woofi_UBTC_USDC_pmm",
      direction: "UBTC->USDC",
      amountIn: 10_531_000n,
      compute: () => {
        quoteExecs += 1;
        return 10_026_000_000n;
      },
    }),
  ];

  // Cold pass at block 100
  const first = runAllQuotes(1_764_500_005_000, 1_764_500_000_000); // +5s skewed provider wall clock!
  assert.equal(quoteExecs, 4);
  assert.equal(first[0].latency.ok, true);
  assert.equal(first[0].latency.clock, "MONOTONIC_HRTIME_BIGINT");
  assert.ok(first[0].latency.decisionLatencyNs >= 0n, "monotonic local latency never goes negative");
  assert.equal(first[0].latency.uncalibratedProviderDelivery.calibrated, false);
  assert.equal(first[0].latency.uncalibratedProviderDelivery.usedForGate, false);
  assert.equal(first[0].latency.uncalibratedProviderDelivery.providerDeliveryEstimateMs, -5_000);

  // Blocks 101..103: block-only refreshes with identical pool state hashes -> 100% cache hit retention!
  for (const blk of [101n, 102n, 103n]) {
    const upd = accel.ingestBlockUpdate({
      blockNumber: blk,
      poolUpdates: [
        { poolId: "prjx_WHYPE_USDC_5bp", dataSha256: hPrjxWhype },
        { poolId: "hyperswap_WHYPE_USDC_5bp", dataSha256: hHyperWhypeV1 },
        { poolId: "prjx_UBTC_USDC_5bp", dataSha256: hPrjxUbtc },
        { poolId: "woofi_UBTC_USDC_pmm", dataSha256: hWoofiUbtc },
      ],
    });
    assert.equal(upd.blockOnlyRefreshes, 4);
    assert.deepEqual(upd.affectedRoutes, []);
    const res = runAllQuotes();
    assert.equal(res.every((r) => r.hit), true);
  }
  assert.equal(quoteExecs, 4, "zero recomputes across 3 block-only refreshes");
  assert.ok(accel.stats().quoteCache.hitRate >= 0.75, "hit rate strictly > 50%");

  // Block 104: selective pool mutation on ONLY hyperswap_WHYPE_USDC_5bp
  const b104 = accel.ingestBlockUpdate({
    blockNumber: 104n,
    poolUpdates: [
      { poolId: "prjx_WHYPE_USDC_5bp", dataSha256: hPrjxWhype },
      { poolId: "hyperswap_WHYPE_USDC_5bp", dataSha256: hHyperWhypeV2 },
      { poolId: "prjx_UBTC_USDC_5bp", dataSha256: hPrjxUbtc },
      { poolId: "woofi_UBTC_USDC_pmm", dataSha256: hWoofiUbtc },
    ],
  });
  assert.deepEqual(b104.contentChangedPools, ["hyperswap_WHYPE_USDC_5bp"]);
  assert.equal(b104.blockOnlyRefreshes, 3);
  assert.deepEqual(b104.affectedRoutes, ["route-whype"]);
  assert.equal(b104.unaffectedRoutesCount, 1);

  const afterMut = runAllQuotes();
  assert.equal(afterMut[0].hit, true, "PRJX WHYPE unaffected -> cache hit");
  assert.equal(afterMut[1].hit, false, "HyperSwap WHYPE content changed -> invalidated");
  assert.equal(afterMut[2].hit, true, "PRJX UBTC unaffected -> cache hit");
  assert.equal(afterMut[3].hit, true, "WOOFi UBTC unaffected -> cache hit");
  assert.equal(quoteExecs, 5);

  // Real process.hrtime.bigint() monotonic accelerator works end-to-end
  const realAccel = createHyperCoreQuoteAccelerator({ env: { HYPERCORE_ARB_LIVE_ARMED: "0" } });
  const tBefore = readMonotonicNs();
  realAccel.ingestBlockUpdate({
    blockNumber: 52_400_124n,
    poolUpdates: [{ poolId: "prjx_WHYPE_USDC_5bp", dataSha256: hPrjxWhype }],
  });
  const realQ = realAccel.quoteHop({
    hopId: "prjx_WHYPE_USDC_5bp",
    direction: "USDC->WHYPE",
    amountIn: 1_000_000n,
    compute: () => 40_000n,
  });
  assert.equal(realQ.latency.ok, true);
  assert.ok(readMonotonicNs() >= tBefore);

  // Non-monotonic explicit stamp fails closed
  const badMono = computeMonotonicLatencyBreakdown({
    latestLocalEventNs: 200n,
    calcStartNs: 100n,
    calcEndNs: 150n,
    decisionNs: 160n,
    snapshotInsertedNs: 90n,
  });
  assert.equal(badMono.ok, false);
  assert.equal(badMono.reason, "NON_MONOTONIC_ORDER");

  // Disarmed invariant: HYPERCORE_ARB_LIVE_ARMED=1 MUST throw SafetyError
  assert.throws(
    () => createHyperCoreQuoteAccelerator({ env: { HYPERCORE_ARB_LIVE_ARMED: "1" } }),
    (err) => err instanceof HyperCoreSafetyError && err.code === "LIVE_ARMED_REFUSED",
  );
});

// =============================================================================
// 12. E2E Integration 4: stablecoin_depeg_bot — searchMultiHopStableDepegRoutes
// =============================================================================

test("E2E stablecoin_depeg_bot: Curve StableSwap-NG BoundedDecodeCache + solvent-redemption-only PSM beam routing & disarm guard", () => {
  const decodeCache = new BoundedDecodeCache();
  const quoteCache = new ExactHopQuoteCache();

  // Skewed Curve pool 1 (USDC -> USDS at slight discount: excess USDS in pool => buying USDS with USDC gets >1:1!)
  const curvePool1Bytes = Buffer.from(
    JSON.stringify({
      xp: [(2_000_000n * WAD).toString(), (8_000_000n * WAD).toString()],
      amp: ampFromA(200n).toString(),
      fee1e10: "1000000", // 1 bp
      offpegFeeMultiplier: "20000000000",
    }),
    "utf8",
  );

  // Skewed Curve pool 2 (USDS -> DAI intermediate hop on a distinct Curve StableSwap-NG pool)
  const curvePool2Bytes = Buffer.from(
    JSON.stringify({
      xp: [(3_000_000n * WAD).toString(), (7_000_000n * WAD).toString()],
      amp: ampFromA(200n).toString(),
      fee1e10: "1000000",
      offpegFeeMultiplier: "20000000000",
    }),
    "utf8",
  );

  // Broken-peg Curve pool (>10% depeg -> MUST BE BLOCKED fail-closed!)
  const brokenPegBytes = Buffer.from(
    JSON.stringify({
      xp: [(100_000n * WAD).toString(), (9_900_000n * WAD).toString()],
      amp: ampFromA(2n).toString(),
      fee1e10: "1000000",
      offpegFeeMultiplier: "0",
    }),
    "utf8",
  );

  let curve1DecodeCount = 0;
  const decodeCurve1 = (buf) => {
    curve1DecodeCount += 1;
    return JSON.parse(Buffer.from(buf).toString("utf8"));
  };

  // 3-hop cycle: USDC -> USDS (Curve NG) -> DAI (Curve NG) -> USDC (Solvent Sky LitePSM Redemption!)
  // Competing traps:
  //   - broken-peg Curve pool (>1000bp depeg) -> BLOCKED
  //   - insolvent PSM (`solvent: false`) with 0bp fee -> BLOCKED
  //   - undercollateralized PSM (`backingRatioBps: 9400n`) -> BLOCKED
  //   - frozen PSM (`frozen: true`) -> BLOCKED
  //   - duplicate pool ID trap reusing curve-usdc-usds on leg 2 -> REJECTED
  const optionsByHop = [
    [
      {
        poolId: "curve-broken-peg-trap",
        kind: "curve_stableswap_ng",
        tokenIn: "USDC",
        tokenOut: "USDS",
        idxIn: 0,
        idxOut: 1,
        rawStateBytes: brokenPegBytes,
        oraclePriceWad: (WAD * 82n) / 100n, // $0.82 -> 1800 bp depeg > 1000 bp circuit breaker!
      },
      {
        poolId: "curve-usdc-usds",
        kind: "curve_stableswap_ng",
        tokenIn: "USDC",
        tokenOut: "USDS",
        idxIn: 0,
        idxOut: 1,
        rawStateBytes: curvePool1Bytes,
        decodeState: decodeCurve1,
        dataSha256: hexHash("1"),
      },
    ],
    [
      {
        poolId: "curve-usds-dai",
        kind: "curve_stableswap_ng",
        tokenIn: "USDS",
        tokenOut: "DAI",
        idxIn: 0,
        idxOut: 1,
        rawStateBytes: curvePool2Bytes,
        dataSha256: hexHash("2"),
      },
    ],
    [
      {
        poolId: "psm-insolvent-trap",
        kind: "psm",
        tokenIn: "DAI",
        tokenOut: "USDC",
        psmDirection: "REDEEM_GEM",
        toutBps: 0n,
        reserveAvailableWad: 50_000_000n * WAD,
        solvent: false, // INSOLVENT -> MUST BLOCK
      },
      {
        poolId: "psm-undercollateralized-trap",
        kind: "psm",
        tokenIn: "DAI",
        tokenOut: "USDC",
        psmDirection: "REDEEM_GEM",
        toutBps: 0n,
        reserveAvailableWad: 50_000_000n * WAD,
        backingRatioBps: 9_400n, // 94% < 100% -> MUST BLOCK
      },
      {
        poolId: "psm-frozen-trap",
        kind: "psm",
        tokenIn: "DAI",
        tokenOut: "USDC",
        psmDirection: "REDEEM_GEM",
        toutBps: 0n,
        reserveAvailableWad: 50_000_000n * WAD,
        frozen: true, // FROZEN -> MUST BLOCK
      },
      {
        poolId: "curve-usdc-usds", // duplicate poolId from leg 0 -> MUST REJECT
        kind: "psm",
        tokenIn: "DAI",
        tokenOut: "USDC",
        psmDirection: "REDEEM_GEM",
        toutBps: 0n,
        reserveAvailableWad: 50_000_000n * WAD,
        solvent: true,
        backingRatioBps: 10_000n,
      },
      {
        poolId: "sky-litepsm-dai-usdc",
        kind: "psm",
        tokenIn: "DAI",
        tokenOut: "USDC",
        psmDirection: "REDEEM_GEM",
        toutBps: 1n, // 1bp redemption fee
        reserveAvailableWad: 10_000_000n * WAD,
        redeemCapRemainingWad: 5_000_000n * WAD,
        solvent: true,
        backingRatioBps: 10_000n,
        dataSha256: hexHash("3"),
      },
    ],
  ];

  // Run 3 evaluations reusing the exact same Curve pool Uint8Array buffers -> prove BoundedDecodeCache hit reuse!
  let lastRes;
  for (let i = 0; i < 3; i += 1) {
    lastRes = searchMultiHopStableDepegRoutes({
      optionsByHop,
      inputWad: 100_000n * WAD,
      decodeCache,
      quoteCache,
      beamWidth: 4,
      slippageBps: 1n,
      gasCostWad: 5n * WAD,
      minNetProfitWad: 10n * WAD,
      requireSolventPsmLeg: true,
      env: { STABLE_DEPEG_LIVE_ARMED: "0" },
    });
  }

  assert.equal(lastRes.dryRunOnly, true);
  assert.equal(lastRes.liveArmed, false);
  assert.equal(lastRes.broadcastCapable, false);
  assert.equal(lastRes.solventRedemptionEnforced, true);
  assert.equal(lastRes.profitable, true);
  assert.deepEqual(lastRes.poolIds, ["curve-usdc-usds", "curve-usds-dai", "sky-litepsm-dai-usdc"]);
  assert.equal(new Set(lastRes.poolIds).size, 3);
  assert.ok(lastRes.netProfitWad > 0n);

  // Verify ALL 4 unsafe legs were hard-blocked fail-closed
  const blockedByReason = new Set(lastRes.blockedLegs.map((b) => b.reason));
  assert.equal(blockedByReason.has("BROKEN_PEG_BLOCKED"), true);
  assert.equal(blockedByReason.has("INSOLVENT_LEG_BLOCKED"), true);
  assert.equal(blockedByReason.has("UNDERCOLLATERALIZED_BACKING_BLOCKED"), true);
  assert.equal(blockedByReason.has("FROZEN_OR_SEIZED_LEG_BLOCKED"), true);
  assert.ok(lastRes.beamStats.duplicatePoolRejected >= 1);

  // Verify BoundedDecodeCache decoded Curve pool 1 buffer ONLY ONCE across 3 multi-hop scans!
  assert.equal(curve1DecodeCount, 1);
  assert.ok(decodeCache.stats().hitRate > 0.70, `expected >70% decode cache hit rate, got ${decodeCache.stats().hitRate}`);

  // When ONLY insolvent PSM legs exist, route MUST return null (fail-closed solvent-redemption-only!)
  const insolventOnly = searchMultiHopStableDepegRoutes({
    optionsByHop: [
      optionsByHop[0].slice(1),
      optionsByHop[1],
      [optionsByHop[2][0], optionsByHop[2][1]],
    ],
    inputWad: 100_000n * WAD,
    decodeCache,
    requireSolventPsmLeg: true,
    env: { STABLE_DEPEG_LIVE_ARMED: "0" },
  });
  assert.equal(insolventOnly.route, null);
  assert.equal(insolventOnly.profitable, false);

  // Reserve-cap violation fails closed when input exceeds solvent PSM reserve cap
  const overCap = searchMultiHopStableDepegRoutes({
    optionsByHop: [
      optionsByHop[0].slice(1),
      optionsByHop[1],
      [{ ...optionsByHop[2][4], redeemCapRemainingWad: 50_000n * WAD }],
    ],
    inputWad: 100_000n * WAD,
    decodeCache,
    requireSolventPsmLeg: true,
    env: { STABLE_DEPEG_LIVE_ARMED: "0" },
  });
  assert.equal(overCap.route, null);

  // Disarmed invariant: STABLE_DEPEG_LIVE_ARMED=1 MUST throw SafetyError
  assert.throws(
    () =>
      searchMultiHopStableDepegRoutes({
        optionsByHop,
        inputWad: 100_000n * WAD,
        env: { STABLE_DEPEG_LIVE_ARMED: "1" },
      }),
    (err) => err instanceof StableSafetyError && err.code === "LIVE_ARMED_REFUSED",
  );
});

// =============================================================================
// 13. Additional Adversarial Tests: Randomized Heap Oracle, 4-Hop Sui & HyperCore searchRoute
// =============================================================================

test("RoutePriorityQueue: randomized insert/update/delete/pop matches exact sorted ground truth", () => {
  let seed = 0x1337c0de;
  const rand = () => {
    seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0;
    return seed / 4294967296;
  };
  const q = new RoutePriorityQueue({ maxSize: 200 });
  const oracle = new Map();

  for (let step = 0; step < 250; step += 1) {
    const op = rand();
    const id = `r-${Math.floor(rand() * 40)}`;
    if (op < 0.65) {
      const item = {
        id,
        hydration: rand() < 0.8 ? 1 : 0,
        executable: rand() < 0.75,
        lastServed: Math.floor(rand() * 10),
        liquidity: BigInt(Math.floor(rand() * 100_000)),
        effectiveSpot: 0.99 + rand() * 0.05,
        receivedAt: step,
      };
      q.set(item);
      oracle.set(id, item);
    } else if (op < 0.8) {
      assert.equal(q.delete(id), oracle.delete(id));
    } else if (oracle.size > 0) {
      const expected = [...oracle.values()].sort(compareRoutePriority)[0];
      const got = q.pop();
      assert.equal(got.id, expected.id);
      oracle.delete(expected.id);
    }
    assert.equal(q.size, oracle.size);
  }

  const remaining = [...oracle.values()].sort(compareRoutePriority);
  for (const exp of remaining) {
    assert.equal(q.pop().id, exp.id);
  }
  assert.equal(q.size, 0);
});

test("E2E sui_mev_bot: 4-hop distinct-pool cycle across DeepBook V3, Cetus, Turbos & Haedal LST via shorthand API", () => {
  const res = scanMultiHopSuiBeamRoutes({
    routeId: "sui-4hop-shorthand",
    inputMist: 50_000_000_000n,
    gasCostMist: 3_000_000n,
    optionsByHop: [
      [{ poolId: "0xdb_leg0", venue: "deepbook_v3", tokenIn: "SUI", tokenOut: "USDC", spotPriceWad: (WAD * 1005n) / 1000n, feeBps: 2n, liquidityMist: 50_000_000_000_000n, objectDigest: suiDigest("DbLegZeroDigest") }],
      [{ poolId: "0xcetus_leg1", venue: "cetus", tokenIn: "USDC", tokenOut: "haSUI", spotPriceWad: (WAD * 1004n) / 1000n, feeBps: 3n, liquidityMist: 50_000_000_000_000n, objectDigest: suiDigest("CetusLegOneDigest") }],
      [{ poolId: "0xturbos_leg2", venue: "turbos", tokenIn: "haSUI", tokenOut: "afSUI", spotPriceWad: (WAD * 1004n) / 1000n, feeBps: 3n, liquidityMist: 50_000_000_000_000n, objectDigest: suiDigest("TurbosLegTwoDigest") }],
      [{ poolId: "0xhaedal_leg3", venue: "haedal", tokenIn: "afSUI", tokenOut: "SUI", spotPriceWad: (WAD * 1003n) / 1000n, feeBps: 1n, liquidityMist: 50_000_000_000_000n, objectDigest: suiDigest("HaedaLegThreeDigest") }],
    ],
    beamWidth: 4,
    slippageBps: 2n,
    env: { SUI_MEV_LIVE_ARMED: "0" },
  });
  assert.equal(res.profitableCount, 1);
  assert.equal(res.best.poolIds.length, 4);
  assert.equal(new Set(res.best.poolIds).size, 4);
  assert.deepEqual(res.best.venues, ["deepbook_v3", "cetus", "turbos", "haedal"]);
  assert.ok(res.best.netProfitMist > 0n);
});

test("E2E hypercore_evm_arb: searchRoute beam integration with failure cache skip & content-change recovery", () => {
  const accel = createHyperCoreQuoteAccelerator({ env: { HYPERCORE_ARB_LIVE_ARMED: "0" } });
  const hA = hexHash("1");
  const hBV1 = hexHash("2");
  const hBV2 = hexHash("3");

  accel.ingestBlockUpdate({
    blockNumber: 200n,
    poolUpdates: [
      { poolId: "prjx_WHYPE_USDC_5bp", dataSha256: hA },
      { poolId: "hyperswap_WHYPE_USDC_5bp", dataSha256: hBV1 },
    ],
  });

  // Failing route (0 output) is deterministically cached while content hashes are unchanged
  const losingLegs = [
    [{ poolId: "prjx_WHYPE_USDC_5bp", tokenIn: "USDC", tokenOut: "WHYPE", liquidity: 10_000n }],
    [{ poolId: "hyperswap_WHYPE_USDC_5bp", tokenIn: "WHYPE", tokenOut: "USDC", liquidity: 10_000n }],
  ];
  let calls = 0;
  const firstFail = accel.searchRoute({
    routeId: "hc-beam-1",
    optionsByHop: losingLegs,
    inputAmount: 10_000n,
    quoteHopFn: (hop, amt) => {
      calls += 1;
      // Leg 0 succeeds (cached under hA); Leg 1 fails deterministically (cached under hBV1)
      return hop.poolId === "prjx_WHYPE_USDC_5bp" ? (amt * 101n) / 100n : null;
    },
    slippageBps: 1n,
  });
  assert.equal(firstFail.route, null);
  assert.equal(firstFail.skippedByFailureCache, false);
  assert.equal(calls, 2);

  const secondSkip = accel.searchRoute({
    routeId: "hc-beam-1",
    optionsByHop: losingLegs,
    inputAmount: 10_000n,
    quoteHopFn: () => {
      calls += 1;
      return 20_000n;
    },
    slippageBps: 1n,
  });
  assert.equal(secondSkip.skippedByFailureCache, true);
  assert.equal(calls, 2, "deterministic failure cache prevents redundant re-quoting on unchanged block state");

  // Mutate ONLY pool B content hash -> voids failure cache, preserves Leg 0 hit, invalidates Leg 1 & recovers!
  accel.ingestBlockUpdate({
    blockNumber: 201n,
    poolUpdates: [{ poolId: "hyperswap_WHYPE_USDC_5bp", dataSha256: hBV2 }],
  });
  const recovered = accel.searchRoute({
    routeId: "hc-beam-1",
    optionsByHop: losingLegs,
    inputAmount: 10_000n,
    quoteHopFn: (_hop, amt) => (amt * 101n) / 100n,
    slippageBps: 1n,
  });
  assert.equal(recovered.skippedByFailureCache, false);
  assert.equal(recovered.quoteHits, 1, "unchanged Leg 0 (hA) stays hot in ExactHopQuoteCache");
  assert.equal(recovered.quoteMisses, 1, "mutated Leg 1 (hBV2) invalidates and recomputes");
  assert.ok(recovered.route);
  assert.ok(recovered.route.expectedOut > 10_000n);
  assert.equal(recovered.latency.ok, true);
  assert.equal(recovered.latency.clock, "MONOTONIC_HRTIME_BIGINT");
});

// =============================================================================
// 14. Static Hygiene & Pure Lane A Zero-Dependency Check
// =============================================================================

test("hygiene: deploy/multichain_route_cache_engine.mjs has zero external deps, zero I/O, zero signing/broadcast", () => {
  assert.equal(LIVE_BROADCAST_CAPABLE, false);
  assert.equal(BPS, 10_000n);
  assert.equal(FEE_PPM, 1_000_000n);
  assert.equal(FEE_1E10, 10_000_000_000n);

  const imports = [...CORE_SRC.matchAll(/^\s*(?:import|export)\s[^;]*?from\s+"([^"]+)"/gms)].map((m) => m[1]);
  assert.deepEqual(imports, ["node:crypto"]);
  assert.ok(!/child_process|node:fs|node:net|node:http|node:dgram|require\(/.test(CORE_SRC));
  assert.ok(!/\bsendTransaction\b|\bsendRawTransaction\b|\bsignTransaction\b|\bKeypair\b|\bsecretKey\b/.test(CORE_SRC));
});
