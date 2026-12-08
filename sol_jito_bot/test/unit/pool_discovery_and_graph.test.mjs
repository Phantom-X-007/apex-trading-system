import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import {
  LiveArmViolationError,
  READ_ONLY_SOL_RPC_METHODS,
  createSolanaReadOnlyRpcClient,
  mulDivUp,
} from "../../sol_rpc_safety.mjs";
import {
  KAMINO_ASSUMED_FLASH_FEE_BP,
  KAMINO_FLASH_LOANS_DISABLED_SF,
  KAMINO_FRACTION_ONE,
  KAMINO_MAIN_MARKET,
  SAMPLE_LENDING_OBLIGATIONS,
  computeKaminoFlashFee,
  evaluateLendingLiquidation,
  kaminoFlashFeeSfFromBp,
  kaminoFlashFeeSfToBpCeil,
} from "../../lending_liq_scanner.mjs";
import {
  AccountSnapshotCache,
  CATALOG_HOST_ALLOWLIST,
  SOLANA_SLOTS_PER_EPOCH,
  SPL_TOKEN_PROGRAM_ID,
  TOKEN_2022_PROGRAM_ID,
  USDC_MINT,
  WSOL_MINT,
  assertCatalogUrl,
  buildSanctumCatalog,
  checkSnapshotFreshness,
  computeTransferFee,
  createPoolDiscoveryFeeder,
  decimalToScaled,
  effectiveTransferFee,
  epochOfSlot,
  fetchJsonGet,
  humanPriceToRawRate,
  hydrateAccounts,
  normalizeMeteoraRow,
  normalizeOrcaRow,
  normalizeRaydiumRow,
  parseMintAccount,
  rowTouchesDrift,
  usdToMicros,
  verifyCatalogPools,
} from "../../pool_discovery_feeder.mjs";
import {
  PPM,
  ROUTE_STATUS,
  RouteGraph,
  RoutePriorityQueue,
  evaluateCycleSpot,
  normalizeGraphPool,
} from "../../route_graph.mjs";
import { SUPPORTED_LSTS, VERIFIED_CLMM_VENUES } from "../../lst_clmm_scanner.mjs";
import {
  loadRunnerConfig,
  parseCliArgs,
  runLiveCatalogStage,
  runScanOnce,
} from "../../sol_jito_runner.mjs";

const ENV0 = { SOL_JITO_LIVE_ARMED: "0" };
const ORCA_PROGRAM = VERIFIED_CLMM_VENUES.orca_whirlpool.programId;
const RAYDIUM_PROGRAM = VERIFIED_CLMM_VENUES.raydium_clmm.programId;
const METEORA_PROGRAM = VERIFIED_CLMM_VENUES.meteora_dlmm.programId;

function makeTempDir(prefix = "sol-w27-test-") {
  return fs.mkdtempSync(path.join(os.tmpdir(), prefix));
}

/** Deterministic valid base58 address (44 chars); maps the base58-forbidden chars 0 O I l consistently. */
const fakeAddr = (tag) =>
  (tag.replace(/[0OIl]/g, (c) => ({ 0: "9", O: "o", I: "i", l: "L" })[c]) + "1".repeat(44)).slice(0, 44);

function mulberry32(seed) {
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6d2b79f5) >>> 0;
    let t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

// =============================================================================
// 1. RoutePriorityQueue (indexed binary heap)
// =============================================================================

test("RoutePriorityQueue orders by BigInt key, breaks ties on id, and rejects bad input", () => {
  const q = new RoutePriorityQueue();
  q.push("b", 5n).push("a", 5n).push("c", 9n).push("d", -3n);
  assert.equal(q.size, 4);
  assert.deepEqual(q.peek(), { id: "c", key: 9n });
  assert.deepEqual(
    [q.pop(), q.pop(), q.pop(), q.pop()].map((e) => e.id),
    ["c", "a", "b", "d"],
    "equal keys pop in ascending id order",
  );
  assert.equal(q.pop(), null);
  assert.equal(q.peek(), null);

  assert.throws(() => q.push("x", 1), TypeError, "Number keys fail closed");
  assert.throws(() => q.push("x", NaN), TypeError);
  assert.throws(() => q.push("", 1n), TypeError);
  q.push("x", 1n);
  assert.throws(() => q.push("x", 2n), RangeError, "duplicate push is rejected");
  assert.equal(q.updateKey("missing", 1n), false);
  assert.equal(q.remove("missing"), false);
  assert.equal(q.remove("x"), true);
  assert.equal(q.size, 0);
  q.upsert("y", 1n).upsert("y", 7n);
  assert.equal(q.keyOf("y"), 7n);
  assert.equal(q.size, 1);
  q.validate();
});

test("RoutePriorityQueue matches a naive model under 6,000 random push/pop/updateKey/remove ops", () => {
  const rnd = mulberry32(0xc0ffee);
  const q = new RoutePriorityQueue();
  const model = new Map();
  const best = () => {
    let bestId = null;
    for (const [id, key] of model) {
      if (bestId === null) bestId = id;
      else {
        const bk = model.get(bestId);
        if (key > bk || (key === bk && id < bestId)) bestId = id;
      }
    }
    return bestId;
  };
  for (let i = 0; i < 6000; i++) {
    const r = rnd();
    const id = `r${Math.floor(rnd() * 400)}`;
    const key = BigInt(Math.floor(rnd() * 50)) - 10n; // many ties on purpose
    if (r < 0.35) {
      if (!model.has(id)) {
        q.push(id, key);
        model.set(id, key);
      }
    } else if (r < 0.6) {
      assert.equal(q.updateKey(id, key), model.has(id));
      if (model.has(id)) model.set(id, key);
    } else if (r < 0.8) {
      assert.equal(q.remove(id), model.delete(id));
    } else {
      const expectId = best();
      const popped = q.pop();
      if (expectId === null) assert.equal(popped, null);
      else {
        assert.equal(popped.id, expectId);
        assert.equal(popped.key, model.get(expectId));
        model.delete(expectId);
      }
    }
    assert.equal(q.size, model.size);
    if (i % 250 === 0) q.validate();
  }
  q.validate();
  const sorted = q.toSortedArray();
  assert.equal(sorted.length, model.size);
  for (let i = 1; i < sorted.length; i++) {
    assert.ok(
      sorted[i - 1].key > sorted[i].key ||
        (sorted[i - 1].key === sorted[i].key && sorted[i - 1].id < sorted[i].id),
    );
  }
});

test("RoutePriorityQueue ops are O(log N): bounded comparisons per op, no whole-queue re-sort", () => {
  const n = 4096;
  const rnd = mulberry32(42);
  const q = new RoutePriorityQueue();
  for (let i = 0; i < n; i++) q.push(`r${i}`, BigInt(Math.floor(rnd() * 1e9)));
  const bound = 2 * Math.ceil(Math.log2(n + 1)) + 4; // <= 2 comparisons per level + slack
  let worst = 0;
  let total = 0;
  const ops = 4000;
  for (let i = 0; i < ops; i++) {
    const id = `r${Math.floor(rnd() * n)}`;
    const before = q.comparisons;
    const r = rnd();
    if (r < 0.5) q.updateKey(id, BigInt(Math.floor(rnd() * 1e9)));
    else if (r < 0.75) {
      q.remove(id);
      q.upsert(id, BigInt(Math.floor(rnd() * 1e9)));
    } else if (q.size > 0) {
      const top = q.pop();
      q.push(top.id, BigInt(Math.floor(rnd() * 1e9)));
    }
    const used = q.comparisons - before;
    worst = Math.max(worst, used);
    total += used;
  }
  assert.ok(worst <= 2 * bound, `worst comparisons per compound op ${worst} must be <= ${2 * bound}`);
  // A whole-queue re-sort per update would cost ~n*log2(n) = 49k comparisons; we are ~3 orders below.
  assert.ok(total / ops < 4 * Math.log2(n), `mean comparisons ${total / ops} must be O(log N)`);
  q.validate();
});

// =============================================================================
// 2. Route graph: distinct-pool cycles, caps, Drift, exact fee pre-screen
// =============================================================================

const A = fakeAddr("MintA");
const B = fakeAddr("MintB");
const C = fakeAddr("MintC");
const D = fakeAddr("MintD");

function gp(poolId, mintA, mintB, { tvl = 1_000_000_000n, fee = 0n, num = 1n, den = 1n, venue = "orca_whirlpool" } = {}) {
  return {
    poolId,
    venue,
    mintA,
    mintB,
    tvlUsdMicros: tvl,
    feeRatePpm: fee,
    rateAtoB: num === null ? null : { num, den },
  };
}

test("Same-DEX distinct-pool 2-hop cycle is keyed by pool id, never reuses a pool, and pre-screens direction", () => {
  // Two Orca pools on the SAME pair (different fee tiers / prices). Venue name is identical.
  const pools = [
    gp("orcaCheap", A, B, { fee: 100n, num: 150n, den: 1n, tvl: 9n }),
    gp("orcaRich", A, B, { fee: 400n, num: 151n, den: 1n, tvl: 8n }),
  ];
  const g = new RouteGraph(pools, { baseMint: A });
  assert.deepEqual([...g.routes.keys()].sort(), ["orcaCheap/orcaRich", "orcaRich/orcaCheap"]);
  assert.ok(![...g.routes.keys()].some((id) => id === "orcaCheap/orcaCheap" || id === "orcaRich/orcaRich"));
  // A -> B at 151 (rich), B -> A at 1/150 (cheap): 151/150 * (1-4e-4)*(1-1e-4) > 1
  const good = g.routes.get("orcaRich/orcaCheap");
  const bad = g.routes.get("orcaCheap/orcaRich");
  assert.equal(good.status, ROUTE_STATUS.QUOTABLE);
  assert.equal(bad.status, ROUTE_STATUS.FEE_NEGATIVE);
  assert.deepEqual(g.queue.toSortedArray().map((e) => e.id), ["orcaRich/orcaCheap"]);
  assert.equal(g.stats.quotableRoutes, 1);
  assert.equal(g.stats.feeNegativeRoutes, 1);
});

test("Fee-adjusted pre-screen is exact BigInt: strict > 1, margins floats cannot see, unpriced fails closed", () => {
  const huge = 10n ** 30n;
  // Product exactly 1.0 -> NOT profitable.
  const flat = new RouteGraph([gp("p1", A, B, { num: 2n, den: 1n }), gp("p2", A, B, { num: 2n, den: 1n })], { baseMint: A });
  assert.equal(flat.routes.get("p1/p2").status, ROUTE_STATUS.FEE_NEGATIVE);
  assert.equal(flat.queue.size, 0);

  // Product = 1 + 1e-30: Number(…) == 1.0, BigInt is exact -> profitable.
  assert.equal(Number(huge + 1n) / Number(huge), 1);
  const sliver = new RouteGraph([gp("p1", A, B, { num: huge + 1n, den: huge }), gp("p2", A, B, { num: 1n, den: 1n })], { baseMint: A });
  const r = sliver.routes.get("p1/p2");
  assert.equal(r.status, ROUTE_STATUS.QUOTABLE);
  assert.equal(sliver.queue.size, 1);

  // One ppm of fee flips the sliver negative.
  const taxed = new RouteGraph([gp("p1", A, B, { num: huge + 1n, den: huge, fee: 1n }), gp("p2", A, B)], { baseMint: A });
  assert.equal(taxed.routes.get("p1/p2").status, ROUTE_STATUS.FEE_NEGATIVE);

  // Missing rate -> UNPRICED, never queued.
  const unpriced = new RouteGraph([gp("p1", A, B, { num: null }), gp("p2", A, B)], { baseMint: A });
  assert.equal(unpriced.routes.get("p1/p2").status, ROUTE_STATUS.UNPRICED);
  assert.equal(unpriced.queue.size, 0);
  assert.equal(unpriced.stats.unpricedRoutes, 2);

  // Direct exact evaluator agrees and reports a ppm-scaled score.
  const poolsById = new Map(
    [gp("p1", A, B, { num: 3n, den: 2n, fee: 1_000n }), gp("p2", A, B, { num: 1n, den: 1n })].map((p) => [p.poolId, normalizeGraphPool(p).pool]),
  );
  const ev = evaluateCycleSpot(
    [
      { poolId: "p1", from: A, to: B },
      { poolId: "p2", from: B, to: A },
    ],
    poolsById,
  );
  assert.equal(ev.priced, true);
  assert.equal(ev.profitable, true);
  assert.ok(ev.scoreScaled > 0n);
});

test("Token-2022 transfer fees enter the pre-screen on both legs of every hop", () => {
  const base = [gp("p1", A, B, { num: 1_003n, den: 1_000n }), gp("p2", A, B)];
  assert.equal(new RouteGraph(base, { baseMint: A }).routes.get("p1/p2").status, ROUTE_STATUS.QUOTABLE);
  // 100 bp (10_000 ppm) transfer fee on B is paid when B is received AND when B is re-sent -> ~2%.
  const taxed = new RouteGraph(base, { baseMint: A, mintTransferFeePpm: new Map([[B, 10_000n]]) });
  assert.equal(taxed.routes.get("p1/p2").status, ROUTE_STATUS.FEE_NEGATIVE);
  assert.throws(() => new RouteGraph(base, { baseMint: A, mintTransferFeePpm: { [B]: PPM } }), RangeError);
});

test("3-hop and 4-hop cycles, per-pair top-4 TVL cap and Drift exclusion", () => {
  const tri = new RouteGraph(
    [
      gp("ab", A, B, { num: 2n, den: 1n }),
      gp("bc", B, C, { num: 3n, den: 1n }),
      gp("ca", C, A, { num: 1n, den: 5n }), // A->B x2, B->C x3, C->A x(1/5)... = 1.2 -> profitable
    ],
    { baseMint: A },
  );
  assert.equal(tri.routes.get("ab/bc/ca").status, ROUTE_STATUS.QUOTABLE);
  assert.equal(tri.routes.get("ab/bc/ca").hopCount, 3);

  const quad = new RouteGraph(
    [gp("ab", A, B, { num: 2n }), gp("bc", B, C, { num: 2n }), gp("cd", C, D, { num: 2n }), gp("da", D, A, { num: 1n, den: 7n })],
    { baseMint: A },
  );
  assert.equal(quad.routes.get("ab/bc/cd/da").hopCount, 4);
  assert.equal(quad.routes.get("ab/bc/cd/da").status, ROUTE_STATUS.QUOTABLE);
  assert.throws(() => new RouteGraph([], { baseMint: A, maxHops: 5 }), RangeError);
  assert.throws(() => new RouteGraph([], { baseMint: A, minHops: 1 }), RangeError);

  // Per-pair cap is across ALL venues; deterministic tie-break on poolId.
  const many = [];
  for (let i = 1; i <= 6; i++) {
    many.push(gp(`pool${i}`, A, B, { tvl: BigInt(i) * 100n, venue: i % 2 ? "orca_whirlpool" : "raydium_clmm" }));
  }
  many.push(gp("tieA", A, B, { tvl: 600n }), gp("tieB", A, B, { tvl: 600n }));
  const capped = new RouteGraph(many, { baseMint: A });
  assert.equal(capped.poolsById.size, 4);
  assert.deepEqual([...capped.poolsById.keys()].sort(), ["pool6", "tieA", "tieB", "pool5"].sort());
  assert.equal(capped.stats.droppedByPairCap, 4);

  // Drift is hard-blocked in venue, program/mint id and pool id; nothing blocked enters a route.
  const blocked = new RouteGraph(
    [
      gp("d1", A, B, { venue: "drift_v2" }),
      gp("d2", A, "dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH"),
      gp("drift-amm-pool", A, B),
      gp("ok1", A, B),
      gp("ok2", A, B),
    ],
    { baseMint: A },
  );
  assert.equal(blocked.stats.blockedDriftPools, 3);
  assert.deepEqual([...blocked.poolsById.keys()].sort(), ["ok1", "ok2"]);
  assert.throws(() => new RouteGraph([], { baseMint: "drift_v2" }), RangeError);
  assert.equal(normalizeGraphPool({ ...gp("x", A, B), programId: "drift" }).reason, "BLOCKED_PROTOCOL_DRIFT");
  // Hard Line 5 covers Drift's staked SOL through the same central rule: by mint (either side), by pool name, as the base.
  assert.equal(normalizeGraphPool(gp("x", A, SUPPORTED_LSTS.dSOL.mint)).reason, "BLOCKED_PROTOCOL_DRIFT");
  assert.equal(normalizeGraphPool(gp("x", SUPPORTED_LSTS.dSOL.mint, B)).reason, "BLOCKED_PROTOCOL_DRIFT");
  assert.equal(normalizeGraphPool({ ...gp("x", A, B), name: "dSOL-SOL" }).reason, "BLOCKED_PROTOCOL_DRIFT");
  assert.equal(normalizeGraphPool(gp("x", A, SUPPORTED_LSTS.JitoSOL.mint)).ok, true, "JitoSOL pools still enter the graph");
  assert.throws(() => new RouteGraph([], { baseMint: SUPPORTED_LSTS.dSOL.mint }), RangeError);
  assert.equal(normalizeGraphPool(gp("x", A, A)).reason, "IDENTICAL_MINTS");
  assert.equal(normalizeGraphPool({ ...gp("x", A, B), feeRatePpm: PPM }).ok, false);
});

test("Route caps bound enumeration: per-first-mint, per-hop-count, per-mint degree and total expansions", () => {
  const mids = [fakeAddr("MidOne"), fakeAddr("MidTwo"), fakeAddr("MidThree"), fakeAddr("MidFour")];
  const dense = [];
  for (const m of mids) {
    dense.push(gp(`${m.slice(0, 6)}-x`, A, m, { tvl: 5n }), gp(`${m.slice(0, 6)}-y`, A, m, { tvl: 4n }));
  }
  const free = new RouteGraph(dense, { baseMint: A });
  assert.equal(free.stats.structuralRoutes, 8); // 2 directions x 4 mints

  const perMint = new RouteGraph(dense, { baseMint: A, maxRoutesPerFirstMint: 1 });
  assert.equal(perMint.stats.structuralRoutes, 4);
  assert.equal(perMint.stats.droppedByFirstMintCap, 4);

  const perHop = new RouteGraph(dense, { baseMint: A, maxRoutesPerHopCount: 3 });
  assert.equal(perHop.stats.structuralRoutes, 3);
  assert.equal(perHop.stats.droppedByHopCap, 5);

  const degree = new RouteGraph(dense, { baseMint: A, maxEdgesPerMint: 2 });
  assert.ok(degree.edges.get(A).length <= 2);

  const budget = new RouteGraph(dense, { baseMint: A, maxExpansions: 3 });
  assert.equal(budget.stats.truncated, true);
  assert.ok(budget.stats.expansions <= 3);
});

test("maxPlausibleScoreScaled quarantines too-good-to-be-true cycles so the best-first queue is not led by noise", () => {
  // p1/p2 = +5% spot edge, q1/q2 = +60% (a stale / thin-pool artifact), r1/r2 = +0.5%.
  const pools = [
    gp("p1", A, B, { num: 105n, den: 100n }), gp("p2", A, B),
    gp("q1", A, C, { num: 160n, den: 100n }), gp("q2", A, C),
    gp("r1", A, D, { num: 1_005n, den: 1_000n }), gp("r2", A, D),
  ];
  const open = new RouteGraph(pools, { baseMint: A });
  assert.deepEqual(open.queue.toSortedArray().map((e) => e.id), ["q1/q2", "p1/p2", "r1/r2"], "spec-pure default: noisiest first");
  assert.equal(open.stats.implausibleRoutes, 0);

  const capped = new RouteGraph(pools, { baseMint: A, maxPlausibleScoreScaled: 100_000_000_000n }); // 10%
  assert.deepEqual(capped.queue.toSortedArray().map((e) => e.id), ["p1/p2", "r1/r2"]);
  assert.equal(capped.routes.get("q1/q2").status, ROUTE_STATUS.IMPLAUSIBLE);
  assert.equal(capped.stats.implausibleRoutes, 1);
  assert.equal(capped.stats.quotableRoutes, 2);
  assert.equal(capped.summary().implausibleRoutes, 1);

  // Repricing a pool back into the plausible band re-queues it (and the counters stay exact).
  capped.updatePool("q1", { rateAtoB: { num: 108n, den: 100n } });
  assert.equal(capped.routes.get("q1/q2").status, ROUTE_STATUS.QUOTABLE);
  assert.equal(capped.stats.implausibleRoutes, 0);
  assert.equal(capped.stats.quotableRoutes, 3);
  assert.equal(capped.queue.size, 3);
  capped.updatePool("q1", { rateAtoB: { num: 200n, den: 100n } });
  assert.equal(capped.routes.get("q1/q2").status, ROUTE_STATUS.IMPLAUSIBLE);
  assert.equal(capped.queue.size, 2);
  assert.throws(() => new RouteGraph(pools, { baseMint: A, maxPlausibleScoreScaled: 0n }), RangeError);
});

test("RouteGraph is deterministic regardless of input order", () => {
  const rnd = mulberry32(7);
  const mints = [A, B, C, D];
  const pools = [];
  for (let i = 0; i < 24; i++) {
    const a = mints[i % 4];
    const b = mints[(i + 1 + (i % 3)) % 4];
    if (a === b) continue;
    pools.push(gp(`pool${i}`, a, b, { tvl: BigInt(10 + (i % 5)), num: BigInt(900 + ((i * 37) % 200)), den: 1000n, fee: BigInt(i % 4) * 100n }));
  }
  const shuffled = [...pools].sort(() => rnd() - 0.5);
  const g1 = new RouteGraph(pools, { baseMint: A });
  const g2 = new RouteGraph(shuffled, { baseMint: A });
  assert.deepEqual([...g1.routes.keys()].sort(), [...g2.routes.keys()].sort());
  assert.deepEqual(
    g1.queue.toSortedArray().map((e) => [e.id, e.key]),
    g2.queue.toSortedArray().map((e) => [e.id, e.key]),
  );
});

test("updatePool re-screens only affected routes via heap updateKey/push/remove", () => {
  const g = new RouteGraph(
    [
      gp("p1", A, B, { num: 2n }),
      gp("p2", A, B, { num: 2n }),
      gp("iso1", A, C, { num: 2n }),
      gp("iso2", A, C, { num: 2n }),
    ],
    { baseMint: A },
  );
  assert.equal(g.queue.size, 0);
  const res = g.updatePool("p2", { rateAtoB: { num: 1_900n, den: 1_000n } }); // B->A leg improves
  assert.deepEqual(res, { poolId: "p2", found: true, affected: 2 });
  assert.equal(g.routes.get("p1/p2").status, ROUTE_STATUS.QUOTABLE);
  assert.equal(g.routes.get("iso1/iso2").status, ROUTE_STATUS.FEE_NEGATIVE, "unrelated routes untouched");
  assert.equal(g.queue.size, 1);
  assert.equal(g.stats.quotableRoutes, 1);

  const cmpBefore = g.queue.comparisons;
  g.updatePool("p2", { rateAtoB: { num: 1_800n, den: 1_000n } }); // even better -> updateKey
  assert.ok(g.queue.comparisons - cmpBefore < 16);
  assert.equal(g.queue.keyOf("p1/p2") > 0n, true);

  g.updatePool("p2", { feeRatePpm: 600_000n }); // 60% fee -> removed
  assert.equal(g.queue.size, 0);
  assert.equal(g.stats.quotableRoutes, 0);
  assert.equal(g.updatePool("nope", {}).found, false);
  g.updatePool("p2", { rateAtoB: { num: 1_900n, den: 1_000n }, feeRatePpm: 0n });
  assert.equal(g.queue.size, 1);
  g.updatePool("p2", { rateAtoB: null }); // price feed lost -> fail closed, leaves the queue
  assert.equal(g.routes.get("p1/p2").status, ROUTE_STATUS.UNPRICED);
  assert.equal(g.queue.size, 0);
  assert.throws(() => g.updatePool("p2", { rateAtoB: { num: 0n, den: 1n } }), RangeError);

  const ordered = new RouteGraph([gp("a1", A, B, { num: 3n }), gp("a2", A, B, { num: 1n, den: 2n }), gp("b1", A, C, { num: 2n }), gp("b2", A, C, { num: 1n, den: 1n })], { baseMint: A });
  const best = ordered.popBest();
  assert.equal(best.id, "a1/a2");
  assert.equal(ordered.quotable().length, ordered.queue.size);
});

// =============================================================================
// 3. Pool discovery feeder
// =============================================================================

test("Exact decimal helpers reject NaN/Inf/negatives and never round money up", () => {
  assert.equal(usdToMicros("18717717.560055431687"), 18_717_717_560_055n);
  assert.equal(usdToMicros(1000), 1_000_000_000n);
  assert.equal(usdToMicros(999.9999999), 999_999_999n, "TVL is rounded DOWN");
  assert.equal(usdToMicros("1e3"), 1_000_000_000n);
  assert.equal(usdToMicros(1.5e-7), 0n);
  for (const bad of [NaN, Infinity, -1, "abc", "", null, undefined, "-5", "1e999", {}]) {
    assert.equal(usdToMicros(bad), null, `usdToMicros(${String(bad)}) must be null`);
  }
  assert.equal(decimalToScaled("0.0001", 6, "up"), 100n);
  assert.equal(decimalToScaled("0.00010001", 6, "up"), 101n, "fees round UP");
  assert.equal(decimalToScaled("0.00010001", 6, "down"), 100n);
  // 150.5 USDC per SOL with SOL(9) / USDC(6): raw USDC per lamport = 0.1505
  assert.deepEqual(humanPriceToRawRate("150.5", 9, 6), { num: 1505n, den: 10_000n });
  assert.deepEqual(humanPriceToRawRate(0.5, 6, 9), { num: 500n, den: 1n }, "scales up when B has more decimals");
  assert.equal(humanPriceToRawRate("0", 9, 6), null);
  assert.equal(humanPriceToRawRate(NaN, 9, 6), null);
});

test("Drift is detected in any short string leaf of a catalog row", () => {
  assert.equal(rowTouchesDrift({ a: { b: ["clean", "drift_v2"] } }), true);
  assert.equal(rowTouchesDrift({ programId: "dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH" }), true);
  assert.equal(rowTouchesDrift({ name: "SOL-USDC", mint: A, n: 5, ok: true }), false);
  assert.equal(rowTouchesDrift("Drift"), true);
});

const orcaRow = (over = {}) => ({
  address: fakeAddr("OrcaPool"),
  tokenMintA: WSOL_MINT,
  tokenMintB: USDC_MINT,
  feeRate: 400,
  tvlUsdc: "2500000.123456789",
  price: "150.5",
  poolType: "whirlpool",
  hasWarning: false,
  adaptiveFeeEnabled: false,
  updatedSlot: 475404772,
  tokenA: { decimals: 9, programId: SPL_TOKEN_PROGRAM_ID, symbol: "SOL" },
  tokenB: { decimals: 6, programId: SPL_TOKEN_PROGRAM_ID, symbol: "USDC" },
  ...over,
});
const raydiumRow = (over = {}) => ({
  type: "Concentrated",
  programId: RAYDIUM_PROGRAM,
  id: fakeAddr("RayPool"),
  mintA: { address: WSOL_MINT, decimals: 9, programId: SPL_TOKEN_PROGRAM_ID, symbol: "SOL" },
  mintB: { address: USDC_MINT, decimals: 6, programId: SPL_TOKEN_PROGRAM_ID, symbol: "USDC" },
  price: 151.2,
  feeRate: 0.0025,
  tvl: 5_000_000.5,
  ...over,
});
const meteoraRow = (over = {}) => ({
  address: fakeAddr("MetPool"),
  name: "SOL-USDC",
  token_x: { address: WSOL_MINT, decimals: 9, symbol: "SOL" },
  token_y: { address: USDC_MINT, decimals: 6, symbol: "USDC" },
  pool_config: { bin_step: 10, base_fee_pct: 0.1 },
  dynamic_fee_pct: 0.0123,
  tvl: 1_234_567.89,
  current_price: 150.9,
  is_blacklisted: false,
  ...over,
});

test("Catalog row normalisers extract exact BigInt tvl/fee, and fail closed on Drift/adaptive/mismatch rows", () => {
  const o = normalizeOrcaRow(orcaRow());
  assert.equal(o.ok, true);
  assert.equal(o.pool.venue, "orca_whirlpool");
  assert.equal(o.pool.feeRatePpm, 400n);
  assert.equal(o.pool.tvlUsdMicros, 2_500_000_123_456n);
  assert.equal(o.pool.expectedProgramId, ORCA_PROGRAM);

  const r = normalizeRaydiumRow(raydiumRow());
  assert.equal(r.pool.feeRatePpm, 2_500n);
  assert.equal(r.pool.tvlUsdMicros, 5_000_000_500_000n);
  assert.equal(r.pool.expectedProgramId, RAYDIUM_PROGRAM);

  const m = normalizeMeteoraRow(meteoraRow());
  assert.equal(m.pool.feeRatePpm, 1_000n + 123n, "base 0.1% + dynamic 0.0123% = 1123 ppm");
  assert.equal(m.pool.expectedProgramId, METEORA_PROGRAM);

  assert.equal(normalizeOrcaRow(orcaRow({ tokenA: { symbol: "drift_v2" } })).reason, "BLOCKED_PROTOCOL_DRIFT");
  assert.equal(normalizeOrcaRow(orcaRow({ adaptiveFeeEnabled: true })).reason, "DYNAMIC_FEE_UNSUPPORTED");
  assert.equal(normalizeOrcaRow(orcaRow({ hasWarning: true })).reason, "CATALOG_WARNING");
  assert.equal(normalizeOrcaRow(orcaRow({ tvlUsdc: "NaN" })).reason, "INVALID_CATALOG_ROW");
  assert.equal(normalizeOrcaRow(orcaRow({ feeRate: -1 })).reason, "INVALID_CATALOG_ROW");
  assert.equal(normalizeOrcaRow(orcaRow({ tokenMintB: WSOL_MINT })).reason, "INVALID_CATALOG_ROW");
  assert.equal(normalizeRaydiumRow(raydiumRow({ programId: ORCA_PROGRAM })).reason, "CATALOG_PROGRAM_MISMATCH");
  assert.equal(normalizeRaydiumRow(raydiumRow({ hasDynamicFee: true })).reason, "DYNAMIC_FEE_UNSUPPORTED");
  assert.equal(normalizeMeteoraRow(meteoraRow({ is_blacklisted: true })).reason, "CATALOG_WARNING");
  assert.equal(normalizeMeteoraRow(meteoraRow({ name: "drift-perp-hedge" })).reason, "BLOCKED_PROTOCOL_DRIFT");
});

function mintBuf({ decimals = 9, initialized = 1, extensions = null } = {}) {
  const base = Buffer.alloc(82);
  base.writeUInt32LE(1, 0);
  base.writeBigUInt64LE(1_000_000_000n, 36);
  base[44] = decimals;
  base[45] = initialized;
  if (!extensions) return base;
  const tlv = Buffer.concat(
    extensions.map(({ type, value }) => {
      const h = Buffer.alloc(4);
      h.writeUInt16LE(type, 0);
      h.writeUInt16LE(value.length, 2);
      return Buffer.concat([h, value]);
    }),
  );
  return Buffer.concat([base, Buffer.alloc(165 - 82), Buffer.from([1]), tlv]);
}

function transferFeeValue({ olderEpoch, olderBps, newerEpoch, newerBps, max = 1_000_000n }) {
  const v = Buffer.alloc(108);
  v.writeBigUInt64LE(BigInt(olderEpoch), 72);
  v.writeBigUInt64LE(max, 80);
  v.writeUInt16LE(olderBps, 88);
  v.writeBigUInt64LE(BigInt(newerEpoch), 90);
  v.writeBigUInt64LE(max, 98);
  v.writeUInt16LE(newerBps, 106);
  return v;
}

test("Mint decoding supports epoch-aware TransferFeeConfig and rejects hooks / unknown extensions", () => {
  const spl = parseMintAccount({ owner: SPL_TOKEN_PROGRAM_ID, data: mintBuf({ decimals: 6 }) }, { epoch: 800n });
  assert.equal(spl.ok, true);
  assert.equal(spl.mint.decimals, 6);
  assert.equal(spl.mint.tokenProgram, "spl-token");

  const fee = transferFeeValue({ olderEpoch: 700, olderBps: 25, newerEpoch: 810, newerBps: 100 });
  const t22 = { owner: TOKEN_2022_PROGRAM_ID, data: mintBuf({ extensions: [{ type: 18, value: Buffer.alloc(64) }, { type: 1, value: fee }] }) };
  const before = parseMintAccount(t22, { epoch: 809n });
  const after = parseMintAccount(t22, { epoch: 810n });
  assert.equal(before.ok, true);
  assert.equal(before.mint.transferFee.effective.bps, 25n, "older fee applies before newer.epoch");
  assert.equal(after.mint.transferFee.effective.bps, 100n, "newer fee applies from newer.epoch");
  assert.equal(after.mint.transferFee.effective.upperBoundBps, 100n);
  assert.deepEqual(before.mint.extensions, ["METADATA_POINTER", "TRANSFER_FEE_CONFIG"]);

  // spl-token-2022 fee math: ceil(amount*bps/1e4) capped at maximumFee.
  const eff = effectiveTransferFee(before.mint.transferFee.config, 809n);
  assert.equal(computeTransferFee(10_001n, eff), 26n);
  assert.equal(computeTransferFee(0n, eff), 0n);
  assert.equal(computeTransferFee(10n ** 12n, { ...eff, maximumFee: 500n }), 500n);

  const hook = { owner: TOKEN_2022_PROGRAM_ID, data: mintBuf({ extensions: [{ type: 14, value: Buffer.alloc(64) }] }) };
  assert.equal(parseMintAccount(hook, { epoch: 1n }).reason, "MINT_TOKEN2022_TRANSFER_HOOK");
  const perm = { owner: TOKEN_2022_PROGRAM_ID, data: mintBuf({ extensions: [{ type: 12, value: Buffer.alloc(32) }] }) };
  assert.equal(parseMintAccount(perm, { epoch: 1n }).reason, "MINT_TOKEN2022_UNSUPPORTED_EXTENSION");
  const unknown = { owner: TOKEN_2022_PROGRAM_ID, data: mintBuf({ extensions: [{ type: 999, value: Buffer.alloc(4) }] }) };
  const unk = parseMintAccount(unknown, { epoch: 1n });
  assert.equal(unk.reason, "MINT_TOKEN2022_UNSUPPORTED_EXTENSION");
  assert.match(unk.detail, /unknown\(999\)/);

  assert.equal(parseMintAccount({ owner: SPL_TOKEN_PROGRAM_ID, data: mintBuf({ initialized: 0 }) }, { epoch: 1n }).reason, "MINT_NOT_INITIALIZED");
  assert.equal(parseMintAccount({ owner: ORCA_PROGRAM, data: mintBuf() }, { epoch: 1n }).reason, "MINT_OWNER_UNSUPPORTED");
  assert.equal(parseMintAccount({ owner: SPL_TOKEN_PROGRAM_ID, data: Buffer.alloc(90) }, { epoch: 1n }).reason, "MINT_BAD_LAYOUT");
  assert.equal(parseMintAccount({ owner: SPL_TOKEN_PROGRAM_ID, data: null }, { epoch: 1n }).reason, "MINT_BAD_LAYOUT");
  const overrun = mintBuf({ extensions: [{ type: 18, value: Buffer.alloc(8) }] });
  overrun.writeUInt16LE(500, 166 + 2); // declared TLV length overruns the account
  assert.equal(parseMintAccount({ owner: TOKEN_2022_PROGRAM_ID, data: overrun }, { epoch: 1n }).reason, "MINT_BAD_LAYOUT");
  const badFee = { owner: TOKEN_2022_PROGRAM_ID, data: mintBuf({ extensions: [{ type: 1, value: transferFeeValue({ olderEpoch: 1, olderBps: 20_000, newerEpoch: 2, newerBps: 1 }) }] }) };
  assert.equal(parseMintAccount(badFee, { epoch: 1n }).reason, "MINT_BAD_LAYOUT", "bps > 10_000 is corrupt");
});

/** Mock read-only RPC over an address->account map; records every call. */
function makeRpc({ accounts, slot = 310_000_000n, headSlot = null, batchSizes = [], ownerOnlyCalls = [] }) {
  const rpc = {
    calls: 0,
    methods: [],
    slot,
    headSlot: headSlot ?? slot,
    async getMultipleAccounts(keys, opts) {
      rpc.calls += 1;
      rpc.methods.push("getMultipleAccounts");
      batchSizes.push(keys.length);
      if (opts?.dataSlice && opts.dataSlice.length === 0) ownerOnlyCalls.push(keys.length);
      return {
        context: { slot: Number(rpc.slot) },
        value: keys.map((k) => {
          const a = accounts.get(k);
          if (!a) return null;
          const data = opts?.dataSlice?.length === 0 ? Buffer.alloc(0) : a.data;
          return { data: [data.toString("base64"), "base64"], owner: a.owner, lamports: 1, executable: false };
        }),
      };
    },
    async getSlot() {
      rpc.methods.push("getSlot");
      return Number(rpc.headSlot);
    },
  };
  return rpc;
}

const splMint = (decimals) => ({ owner: SPL_TOKEN_PROGRAM_ID, data: mintBuf({ decimals }) });

test("hydrateAccounts batches getMultipleAccounts by 100 and fails closed on malformed responses", async () => {
  const addrs = Array.from({ length: 250 }, (_, i) => fakeAddr(`Acct${i}x`) + String(i));
  const accounts = new Map(addrs.slice(0, 3).map((a) => [a, splMint(9)]));
  const sizes = [];
  const rpc = makeRpc({ accounts, batchSizes: sizes });
  const res = await hydrateAccounts(rpc, [...addrs, addrs[0]]); // duplicate is de-duplicated
  assert.deepEqual(sizes, [100, 100, 50]);
  assert.equal(res.calls, 3);
  assert.ok(res.accounts.get(addrs[0]).data.length === 82);
  assert.equal(res.accounts.get(addrs[200]), null);
  assert.deepEqual([...new Set(rpc.methods)], ["getMultipleAccounts"]);

  const broken = { async getMultipleAccounts() { return { context: { slot: 5 }, value: [] }; } };
  await assert.rejects(() => hydrateAccounts(broken, ["a", "b"]), /malformed/);
  await assert.rejects(() => hydrateAccounts({}, ["a"]), TypeError);
});

test("hydrateAccounts tolerateErrors keeps successful batches; verifyCatalogPools rejects only the failed batch", async () => {
  const addrs = Array.from({ length: 150 }, (_, i) => fakeAddr(`Tol${i}x`) + String(i));
  const accounts = new Map(addrs.map((a) => [a, splMint(9)]));
  let n = 0;
  const flaky = {
    async getMultipleAccounts(keys, opts) {
      n += 1;
      if (n === 2) throw new Error("429 Too Many Requests https://rpc.example.invalid/?api-key=PLACEHOLDER_TOL_9");
      return makeRpc({ accounts }).getMultipleAccounts(keys, opts);
    },
  };
  const res = await hydrateAccounts(flaky, addrs, { tolerateErrors: true });
  assert.equal(res.accounts.size, 100, "first batch kept");
  assert.equal(res.errors.length, 1);
  assert.equal(res.errors[0].addresses.length, 50);
  assert.doesNotMatch(JSON.stringify(res.errors), /PLACEHOLDER_TOL_9/);
  n = 0;
  await assert.rejects(() => hydrateAccounts(flaky, addrs), /429/);

  // verifyCatalogPools: pool-account batch ok, mint batch fails -> pool rejected RPC_READ_ERROR, not guessed.
  const chain = standardChain();
  const base = makeRpc({ accounts: chain });
  const mintFails = {
    async getMultipleAccounts(keys, opts) {
      if (!(opts?.dataSlice && opts.dataSlice.length === 0)) throw new Error("boom");
      return base.getMultipleAccounts(keys, opts);
    },
  };
  const out = await verifyCatalogPools(mintFails, catalogOf(normalizeOrcaRow(orcaRow())), {
    headSlot: 310_000_000n,
    getHeadSlot: async () => 310_000_000n,
  });
  assert.equal(out.pools.length, 0);
  assert.equal(out.rejections.counts.RPC_READ_ERROR, 1);
  assert.equal(out.hydration.batchErrors, 1);

  // Counts are per UNIQUE account, not per pool reference.
  const shared = await verifyCatalogPools(
    makeRpc({ accounts: standardChain() }),
    catalogOf(normalizeOrcaRow(orcaRow()), normalizeRaydiumRow(raydiumRow()), normalizeMeteoraRow(meteoraRow())),
    { headSlot: 310_000_000n, getHeadSlot: async () => 310_000_000n },
  );
  assert.equal(shared.hydration.accountsRequested, 5, "3 pool accounts + WSOL + USDC");
});

function standardChain(extra = new Map()) {
  const accounts = new Map([
    [WSOL_MINT, splMint(9)],
    [USDC_MINT, splMint(6)],
    [fakeAddr("OrcaPool"), { owner: ORCA_PROGRAM, data: Buffer.alloc(8) }],
    [fakeAddr("RayPool"), { owner: RAYDIUM_PROGRAM, data: Buffer.alloc(8) }],
    [fakeAddr("MetPool"), { owner: METEORA_PROGRAM, data: Buffer.alloc(8) }],
  ]);
  for (const [k, v] of extra) accounts.set(k, v);
  return accounts;
}

const catalogOf = (...rows) => rows.map((r) => r.pool);

test("verifyCatalogPools checks pool ownership, mints, TVL, Drift and builds exact raw rates", async () => {
  const accounts = standardChain();
  const ownerOnly = [];
  const rpc = makeRpc({ accounts, ownerOnlyCalls: ownerOnly });
  const pools = catalogOf(
    normalizeOrcaRow(orcaRow()),
    normalizeRaydiumRow(raydiumRow()),
    normalizeMeteoraRow(meteoraRow()),
    normalizeOrcaRow(orcaRow({ address: fakeAddr("LowTvl"), tvlUsdc: "999.99" })),
    normalizeOrcaRow(orcaRow({ address: fakeAddr("WrongOwner") })),
    normalizeOrcaRow(orcaRow({ address: fakeAddr("NoAccount") })),
    normalizeOrcaRow(orcaRow({ address: fakeAddr("BadDecimals"), tokenA: { decimals: 8 } })),
  );
  accounts.set(fakeAddr("WrongOwner"), { owner: RAYDIUM_PROGRAM, data: Buffer.alloc(8) });
  accounts.set(fakeAddr("BadDecimals"), { owner: ORCA_PROGRAM, data: Buffer.alloc(8) });
  accounts.set(fakeAddr("LowTvl"), { owner: ORCA_PROGRAM, data: Buffer.alloc(8) });

  const res = await verifyCatalogPools(rpc, pools, { headSlot: 310_000_000n, getHeadSlot: async () => 310_000_001n });
  assert.deepEqual(res.pools.map((p) => p.poolId).sort(), [fakeAddr("MetPool"), fakeAddr("OrcaPool"), fakeAddr("RayPool")].sort());
  assert.equal(res.rejections.counts.TVL_BELOW_MIN, 1);
  assert.equal(res.rejections.counts.POOL_OWNER_MISMATCH, 1);
  assert.equal(res.rejections.counts.POOL_ACCOUNT_MISSING, 1);
  assert.equal(res.rejections.counts.MINT_DECIMALS_MISMATCH, 1);
  const orca = res.pools.find((p) => p.poolId === fakeAddr("OrcaPool"));
  assert.deepEqual(orca.rateAtoB, { num: 1505n, den: 10_000n }, "150.5 USDC/SOL -> 0.1505 raw USDC per lamport");
  assert.equal(orca.programId, ORCA_PROGRAM);
  assert.equal(orca.poolAccountVerified, true);
  assert.ok(ownerOnly.length >= 1, "pool-owner reads use a zero-length dataSlice");
  assert.ok(rpc.methods.every((m) => READ_ONLY_SOL_RPC_METHODS.has(m)));

  // Everything verified here flows straight into the graph (SOL/USDC across 3 venues).
  const graph = new RouteGraph(res.pools, { baseMint: WSOL_MINT });
  assert.equal(graph.stats.acceptedPools, 3);
  assert.ok(graph.stats.structuralRoutes >= 6);
  assert.ok(graph.stats.quotableRoutes >= 1, "Raydium 151.2 vs Orca 150.5 after fees is a coarse positive spread");
  for (const route of graph.quotable()) assert.ok(route.scoreScaled > 0n);
});

test("On-chain Drift ownership, Token-2022 hooks and missing mints are rejected fail-closed", async () => {
  const hookMint = fakeAddr("HookMint");
  const t22Mint = fakeAddr("FeeMint");
  const accounts = standardChain(
    new Map([
      [hookMint, { owner: TOKEN_2022_PROGRAM_ID, data: mintBuf({ extensions: [{ type: 14, value: Buffer.alloc(64) }] }) }],
      [fakeAddr("HookPool"), { owner: ORCA_PROGRAM, data: Buffer.alloc(8) }],
      [fakeAddr("PoolOwnedBad"), { owner: "dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH", data: Buffer.alloc(8) }],
      [fakeAddr("MissingMintPool"), { owner: ORCA_PROGRAM, data: Buffer.alloc(8) }],
      [t22Mint, { owner: TOKEN_2022_PROGRAM_ID, data: mintBuf({ extensions: [{ type: 1, value: transferFeeValue({ olderEpoch: 0, olderBps: 50, newerEpoch: 0, newerBps: 50 }) }] }) }],
      [fakeAddr("FeePool"), { owner: ORCA_PROGRAM, data: Buffer.alloc(8) }],
    ]),
  );
  const rpc = makeRpc({ accounts });
  const pools = catalogOf(
    normalizeOrcaRow(orcaRow({ address: fakeAddr("HookPool"), tokenMintA: hookMint, tokenA: { decimals: 9 } })),
    normalizeOrcaRow(orcaRow({ address: fakeAddr("PoolOwnedBad") })),
    normalizeOrcaRow(orcaRow({ address: fakeAddr("MissingMintPool"), tokenMintA: fakeAddr("GoneMint"), tokenA: { decimals: 9 } })),
    normalizeOrcaRow(orcaRow({ address: fakeAddr("FeePool"), tokenMintA: t22Mint, tokenA: { decimals: 9 } })),
  );
  const res = await verifyCatalogPools(rpc, pools, { headSlot: 310_000_000n, getHeadSlot: async () => 310_000_000n });
  assert.equal(res.rejections.counts.MINT_TOKEN2022_TRANSFER_HOOK, 1);
  assert.equal(res.rejections.counts.BLOCKED_PROTOCOL_DRIFT, 1);
  assert.equal(res.rejections.counts.MINT_ACCOUNT_MISSING, 1);
  assert.deepEqual(res.pools.map((p) => p.poolId), [fakeAddr("FeePool")]);
  assert.equal(res.mintTransferFeePpm.get(t22Mint), 5_000n, "50 bp = 5,000 ppm feeds the graph pre-screen");
  assert.equal(res.mintInfo.get(t22Mint).transferFeeBps, 50n);
});

test("Freshness is slot-lag based: no wall clock, static snapshots reused, epoch/lag/skew refetch or reject", async () => {
  const accounts = standardChain();
  const rpc = makeRpc({ accounts, slot: 310_000_000n });
  const cache = new AccountSnapshotCache();
  const pools = catalogOf(normalizeOrcaRow(orcaRow()));

  // The module must never read the wall clock while verifying (a 45 s TTL would).
  const realNow = Date.now;
  const clockReaders = [];
  Date.now = function spiedNow() {
    const stack = new Error().stack || "";
    if (stack.includes("pool_discovery_feeder.mjs")) clockReaders.push(stack.split("\n")[2] ?? "?");
    return realNow.call(Date);
  };
  let first;
  let second;
  let third;
  try {
    first = await verifyCatalogPools(rpc, pools, { headSlot: 310_000_000n, getHeadSlot: async () => 310_000_000n, cache });
    const callsAfterFirst = rpc.calls;
    // Head advances 50,000 slots (~5.5 h): static mints/owner are still fresh -> ZERO new RPC calls.
    second = await verifyCatalogPools(rpc, pools, { headSlot: 310_050_000n, cache });
    assert.equal(rpc.calls, callsAfterFirst, "quiet static accounts must not be re-read");
    assert.equal(second.hydration.cacheHits, 3);
    assert.equal(second.pools.length, 1);
    // One epoch + 1 slot later the snapshots are slot-stale -> re-read.
    rpc.slot = 310_000_000n + SOLANA_SLOTS_PER_EPOCH + 5n;
    third = await verifyCatalogPools(rpc, pools, {
      headSlot: 310_000_000n + SOLANA_SLOTS_PER_EPOCH + 5n,
      getHeadSlot: async () => 310_000_000n + SOLANA_SLOTS_PER_EPOCH + 5n,
      cache,
    });
    assert.ok(rpc.calls > callsAfterFirst);
    assert.equal(third.hydration.cacheHits, 0);
  } finally {
    Date.now = realNow;
  }
  assert.deepEqual(clockReaders, [], "the feeder must never read the wall clock");
  assert.equal(first.pools.length, 1);
  assert.equal(third.pools.length, 1);

  // Transfer-fee mints expire at an epoch rollover even when the slot lag is tiny.
  const feeMint = fakeAddr("EpochFee");
  const acc2 = standardChain(
    new Map([
      [feeMint, { owner: TOKEN_2022_PROGRAM_ID, data: mintBuf({ extensions: [{ type: 1, value: transferFeeValue({ olderEpoch: 0, olderBps: 10, newerEpoch: 9_999, newerBps: 10 }) }] }) }],
    ]),
  );
  const boundary = SOLANA_SLOTS_PER_EPOCH * 700n;
  const rpc2 = makeRpc({ accounts: acc2, slot: boundary - 2n });
  const cache2 = new AccountSnapshotCache();
  const feePool = catalogOf(normalizeOrcaRow(orcaRow({ tokenMintA: feeMint, tokenA: { decimals: 9 } })));
  await verifyCatalogPools(rpc2, feePool, { headSlot: boundary - 2n, getHeadSlot: async () => boundary - 2n, cache: cache2 });
  const entry = cache2.get(`mint:${feeMint}`);
  assert.equal(epochOfSlot(boundary - 2n), 699n);
  assert.equal(checkSnapshotFreshness(entry, boundary - 1n).ok, true);
  const rolled = checkSnapshotFreshness(entry, boundary + 1n);
  assert.equal(rolled.ok, false);
  assert.match(rolled.detail, /epoch boundary/);
  // A plain SPL mint does NOT expire on an epoch boundary.
  assert.equal(checkSnapshotFreshness(cache2.get(`mint:${USDC_MINT}`), boundary + 1n).ok, true);
  assert.equal(checkSnapshotFreshness(null, 1n).ok, false);

  // A read batch whose context slot lags the post-read head beyond DEFAULT_MAX_SLOT_LAG fails closed.
  const staleRpc = makeRpc({ accounts: standardChain(), slot: 310_000_000n });
  const staleRes = await verifyCatalogPools(staleRpc, pools, {
    headSlot: 310_000_100n,
    getHeadSlot: async () => 310_000_100n,
  });
  assert.equal(staleRes.pools.length, 0);
  assert.equal(staleRes.rejections.counts.STALE_SLOT, 1);

  // A context slot far AHEAD of the head is FUTURE_SLOT_SKEW, not silently accepted.
  const futureRpc = makeRpc({ accounts: standardChain(), slot: 310_000_500n });
  const futureRes = await verifyCatalogPools(futureRpc, pools, {
    headSlot: 310_000_000n,
    getHeadSlot: async () => 310_000_000n,
  });
  assert.equal(futureRes.rejections.counts.FUTURE_SLOT_SKEW, 1);
  assert.equal(futureRes.pools.length, 0);

  // Small read-after-head skew (head sampled just before the read) is tolerated.
  const okRpc = makeRpc({ accounts: standardChain(), slot: 310_000_003n });
  const okRes = await verifyCatalogPools(okRpc, pools, { headSlot: 310_000_000n, getHeadSlot: async () => 310_000_000n });
  assert.equal(okRes.pools.length, 1);
});

test("Catalog HTTP is GET-only, https, host-allowlisted, redirect-free, size-capped", async () => {
  for (const host of CATALOG_HOST_ALLOWLIST) assert.doesNotThrow(() => assertCatalogUrl(`https://${host}/x`));
  assert.throws(() => assertCatalogUrl("http://api.orca.so/v2"), RangeError);
  assert.throws(() => assertCatalogUrl("https://evil.example/v2"), RangeError);
  assert.throws(() => assertCatalogUrl("https://sanctum-s-api.fly.dev/v1/x"), RangeError, "unverified Sanctum mirror is not allowlisted");
  assert.throws(() => assertCatalogUrl("https://user:pw@api.orca.so/v2"), RangeError);
  assert.throws(() => assertCatalogUrl("not a url"), RangeError);

  let called = 0;
  const trap = async () => {
    called += 1;
    return { ok: true, async text() { return "{}"; }, headers: { get: () => null } };
  };
  await assert.rejects(() => fetchJsonGet(trap, "https://evil.example/x"), RangeError);
  assert.equal(called, 0, "blocked URL never reaches fetch()");

  let seen = null;
  const spy = async (url, init) => {
    seen = { url, init };
    return { ok: true, status: 200, headers: { get: () => null }, async text() { return '{"a":1}'; } };
  };
  assert.deepEqual(await fetchJsonGet(spy, "https://api.orca.so/v2/solana/pools?size=1"), { a: 1 });
  assert.equal(seen.init.method, "GET");
  assert.equal(seen.init.redirect, "error");
  assert.equal(seen.init.body, undefined);
  const big = async () => ({ ok: true, headers: { get: () => null }, async text() { return "x".repeat(50); } });
  await assert.rejects(() => fetchJsonGet(big, "https://api.orca.so/v2", { maxBytes: 10 }), /too large/);
  const notOk = async () => ({ ok: false, status: 503 });
  await assert.rejects(() => fetchJsonGet(notOk, "https://api.orca.so/v2"), /HTTP 503/);
});

test("Sanctum Infinity catalog covers JitoSOL/mSOL/bSOL/INF, refuses dSOL (Hard Line 5) and labels its TVL basis honestly", () => {
  const solValues = Object.fromEntries(Object.values(SUPPORTED_LSTS).map((l) => [l.mint, "1275866054"]));
  const tvls = Object.fromEntries(Object.values(SUPPORTED_LSTS).map((l) => [l.mint, "10416036201379766"]));
  // dSOL has a complete, valid row here: it is refused for what it is, not for a missing number.
  const built = buildSanctumCatalog(solValues, tvls, 150_000_000n);
  assert.equal(built.pools.length, 4);
  assert.deepEqual(built.rejected, [{ poolId: "sanctum_infinity:dSOL", reason: "BLOCKED_PROTOCOL_DRIFT" }]);
  const partial = buildSanctumCatalog(solValues, { ...tvls, [SUPPORTED_LSTS.bSOL.mint]: undefined }, 150_000_000n);
  assert.deepEqual(partial.rejected.map((r) => r.reason).sort(), ["BLOCKED_PROTOCOL_DRIFT", "INVALID_CATALOG_ROW"], "a missing number still rejects its own row");
  const jito = built.pools.find((p) => p.pool.poolId === "sanctum_infinity:JitoSOL").pool;
  assert.equal(jito.mintB, WSOL_MINT);
  assert.equal(jito.expectsPoolAccount, false);
  // The un-timestamped NAV is a HINT only: a live probe found it ~3% below DEX consensus for every LST.
  assert.equal(jito.presetRateAtoB, null, "stale-able NAV must never become a price");
  assert.equal(jito.allowUnpriced, true);
  assert.deepEqual(jito.navHintRateAtoB, { num: 1_275_866_054n, den: 1_000_000_000n });
  assert.match(jito.priceSource, /UNVERIFIED_NO_TIMESTAMP/);
  assert.equal(jito.tvlBasis, "LST_TOTAL_SUPPLY_SOL_VALUE_NOT_INFINITY_RESERVE");
  assert.equal(jito.feeSource, "ASSUMED_DEFAULT_5BP");
  assert.equal(jito.tvlUsdMicros, (10_416_036_201_379_766n * 150_000_000n) / 1_000_000_000n);
});

/** URL-routed fake HTTP + chain for end-to-end feeder runs. */
function makeWorld({ slot = 310_000_000n } = {}) {
  const lstMints = Object.values(SUPPORTED_LSTS).map((l) => l.mint);
  const accounts = standardChain(new Map(lstMints.map((m) => [m, splMint(9)])));
  // second Orca page row (cursor pagination, includes a duplicate of page-1's last row)
  const orcaPool2 = fakeAddr("OrcaPool2");
  accounts.set(orcaPool2, { owner: ORCA_PROGRAM, data: Buffer.alloc(8) });
  const rpc = makeRpc({ accounts, slot });
  const http = [];
  const fetchImpl = async (url, init) => {
    http.push({ url, method: init.method, redirect: init.redirect });
    const u = new URL(url);
    let payload;
    if (u.hostname === "api.orca.so") {
      payload = u.searchParams.get("next")
        ? { data: [orcaRow({ address: orcaPool2, price: "150.4" }), orcaRow()], meta: { cursor: { next: null } } }
        : { data: [orcaRow()], meta: { cursor: { next: "CURSOR2" } } };
    } else if (u.hostname === "api-v3.raydium.io") {
      payload = { id: "x", success: true, data: { count: 1, data: [raydiumRow(), raydiumRow({ id: fakeAddr("DriftRay"), mintA: { address: WSOL_MINT, symbol: "drift", decimals: 9 } })], hasNextPage: false } };
    } else if (u.hostname === "dlmm.datapi.meteora.ag") {
      payload = { total: 1, pages: 1, current_page: 1, page_size: 100, data: [meteoraRow()] };
    } else if (u.pathname.includes("sol-value")) {
      payload = { solValues: Object.fromEntries(lstMints.map((m) => [m, "1275866054"])), errs: {} };
    } else if (u.pathname.includes("tvl")) {
      payload = { tvls: Object.fromEntries(lstMints.map((m) => [m, "10416036201379766"])), errs: {} };
    } else {
      return { ok: false, status: 404 };
    }
    return { ok: true, status: 200, headers: { get: () => null }, async text() { return JSON.stringify(payload); } };
  };
  return { rpc, fetchImpl, http, accounts };
}

test("Feeder end-to-end: paginates 4 sources, dedupes, blocks Drift, refreshes catalog only on slot cadence", async () => {
  const w = makeWorld();
  assert.throws(
    () => createPoolDiscoveryFeeder({ rpc: w.rpc, fetchImpl: w.fetchImpl, env: { SOL_JITO_LIVE_ARMED: "1" } }),
    LiveArmViolationError,
  );
  assert.throws(() => createPoolDiscoveryFeeder({ rpc: {}, fetchImpl: w.fetchImpl, env: ENV0 }), TypeError);
  assert.throws(() => createPoolDiscoveryFeeder({ rpc: w.rpc, fetchImpl: w.fetchImpl, env: ENV0, sources: ["nope"] }), RangeError);

  const feeder = createPoolDiscoveryFeeder({ rpc: w.rpc, fetchImpl: w.fetchImpl, env: ENV0, catalogRefreshSlots: 1_500n });
  const res = await feeder.refresh({ headSlot: 310_000_000n, getHeadSlot: async () => 310_000_000n });
  assert.equal(res.ok, true);
  assert.equal(res.catalogRefetched, true);
  assert.equal(res.wallClockTtlUsed, false);
  assert.equal(res.readOnly, true);
  assert.equal(res.sources.orca_whirlpool.pages, 2);
  assert.equal(res.sources.orca_whirlpool.rows, 3, "boundary duplicate row is returned by the API");
  assert.equal(res.sources.sanctum_infinity.rows, 4, "JitoSOL, mSOL, bSOL, INF: Drift's dSOL is not a catalog row (Hard Line 5)");
  const byVenue = {};
  for (const p of res.pools) byVenue[p.venue] = (byVenue[p.venue] ?? 0) + 1;
  assert.deepEqual(byVenue, { orca_whirlpool: 2, raydium_clmm: 1, meteora_dlmm: 1, sanctum_infinity: 4 });
  assert.equal(res.rejections.counts.BLOCKED_PROTOCOL_DRIFT, 2, "Raydium Drift-tagged row and the Sanctum dSOL entry blocked");
  assert.ok(res.pools.every((p) => p.mintA !== SUPPORTED_LSTS.dSOL.mint && p.mintB !== SUPPORTED_LSTS.dSOL.mint), "no verified pool trades dSOL");
  assert.ok(w.http.every((h) => !h.url.includes(SUPPORTED_LSTS.dSOL.mint)), "the dSOL mint is not even sent to a catalog API");
  assert.ok(w.http.every((h) => h.method === "GET" && h.redirect === "error"));
  assert.ok(w.http.every((h) => CATALOG_HOST_ALLOWLIST.has(new URL(h.url).hostname)));
  assert.ok(w.http.every((h) => new URL(h.url).protocol === "https:"));
  assert.ok(w.rpc.methods.every((m) => READ_ONLY_SOL_RPC_METHODS.has(m)));

  // Sanctum entries are mint-verified LST/WSOL entries but stay UNPRICED (NAV is an unverified hint).
  const sanctum = res.pools.find((p) => p.poolId === "sanctum_infinity:mSOL");
  assert.equal(sanctum.rateAtoB, null);
  assert.equal(sanctum.priced, false);
  assert.deepEqual(sanctum.navHintRateAtoB, { num: 1_275_866_054n, den: 1_000_000_000n });
  assert.equal(sanctum.poolAccountVerified, false);
  assert.ok(res.pools.filter((p) => p.venue !== "sanctum_infinity").every((p) => p.priced && p.rateAtoB !== null));

  // Within the slot cadence: catalog NOT refetched and static accounts NOT re-read.
  const httpBefore = w.http.length;
  const rpcBefore = w.rpc.calls;
  const again = await feeder.refresh({ headSlot: 310_000_900n });
  assert.equal(again.catalogRefetched, false);
  assert.equal(w.http.length, httpBefore);
  assert.equal(w.rpc.calls, rpcBefore);
  assert.equal(again.pools.length, res.pools.length);
  // Cadence elapsed: catalog refetched.
  const later = await feeder.refresh({ headSlot: 310_001_600n, getHeadSlot: async () => 310_001_600n });
  assert.equal(later.catalogRefetched, true);
  assert.ok(w.http.length > httpBefore);
  assert.equal(feeder.lastResult(), later);
});

test("Feeder survives one failing source and reports total catalog failure without throwing", async () => {
  const w = makeWorld();
  const flaky = async (url, init) => {
    if (new URL(url).hostname === "api-v3.raydium.io") throw new Error(`connect ECONNREFUSED ${url}?api-key=PLACEHOLDER_SECRET_99`);
    return w.fetchImpl(url, init);
  };
  const feeder = createPoolDiscoveryFeeder({ rpc: w.rpc, fetchImpl: flaky, env: ENV0 });
  const res = await feeder.refresh({ headSlot: 310_000_000n, getHeadSlot: async () => 310_000_000n });
  assert.equal(res.ok, true);
  assert.match(res.sources.raydium_clmm.error, /ECONNREFUSED/);
  assert.doesNotMatch(JSON.stringify(res.sources), /PLACEHOLDER_SECRET_99/);
  assert.equal(res.sources.orca_whirlpool.error, null);

  const dead = createPoolDiscoveryFeeder({ rpc: w.rpc, fetchImpl: async () => ({ ok: false, status: 500 }), env: ENV0 });
  const none = await dead.refresh({ headSlot: 310_000_000n, getHeadSlot: async () => 310_000_000n });
  assert.equal(none.ok, false);
  assert.equal(none.pools.length, 0);
});

// =============================================================================
// 4. Kamino reserve flash-fee accounting (BigInt ceiling; 0 bp only for MarginFi V2)
// =============================================================================

test("computeKaminoFlashFee is an exact ceiling, never 0 bp unless the decoded reserve says so", () => {
  assert.equal(KAMINO_MAIN_MARKET, "7u3HeHxYDLhnCoErrtycNokbQYbWGzLs6JSDqGAv5PfF");
  const amount = 1_234_567_891n;

  // Undecoded: conservative assumed bp, always >= 1 raw unit.
  const assumed = computeKaminoFlashFee({ amount });
  assert.equal(assumed.ok, true);
  assert.equal(assumed.source, "ASSUMED_CONSERVATIVE_BP");
  assert.equal(assumed.totalFee, mulDivUp(amount, KAMINO_ASSUMED_FLASH_FEE_BP, 10_000n));
  assert.ok(assumed.totalFee > 0n);
  assert.equal(computeKaminoFlashFee({ amount: 1n }).totalFee, 1n, "klend minimum fee is 1 raw unit");
  assert.equal(computeKaminoFlashFee({ amount, assumedFeeBp: 0n }).ok, false, "assumed fee can never be 0 bp");
  assert.equal(computeKaminoFlashFee({ amount, assumedFeeBp: 501n }).ok, false);

  // Decoded reserve: fee = ceil(amount * sf / 2^60), exactly.
  const sf = kaminoFlashFeeSfFromBp(5n);
  assert.ok(sf * 10_000n >= 5n * KAMINO_FRACTION_ONE, "sf rounds UP so the rate is never below 5 bp");
  assert.equal(kaminoFlashFeeSfToBpCeil(0n), 0n);
  assert.equal(kaminoFlashFeeSfToBpCeil(KAMINO_FRACTION_ONE), 10_000n);
  const decoded = computeKaminoFlashFee({ amount, flashLoanFeeSf: sf });
  assert.equal(decoded.source, "DECODED_RESERVE");
  assert.equal(decoded.protocolFee, mulDivUp(amount, sf, KAMINO_FRACTION_ONE));
  assert.ok(decoded.protocolFee * KAMINO_FRACTION_ONE >= amount * sf, "ceiling never under-charges");
  assert.ok((decoded.protocolFee - 1n) * KAMINO_FRACTION_ONE < amount * sf, "and is the smallest such integer");
  assert.equal(decoded.referralFee, 0n);

  // Referral is additive on top of the protocol fee, rounded up, min 1.
  const withRef = computeKaminoFlashFee({ amount, flashLoanFeeSf: sf, referralFeeBps: 2_500n });
  assert.equal(withRef.referralFee, mulDivUp(withRef.protocolFee, 2_500n, 10_000n));
  assert.equal(withRef.totalFee, withRef.protocolFee + withRef.referralFee);
  assert.equal(withRef.effectiveFeeBpCeil, mulDivUp(withRef.totalFee, 10_000n, amount));
  assert.equal(computeKaminoFlashFee({ amount: 1n, flashLoanFeeSf: sf, referralFeeBps: 1n }).totalFee, 2n);

  // A decoded zero is verified fact; the u64::MAX sentinel and junk fail closed.
  const zero = computeKaminoFlashFee({ amount, flashLoanFeeSf: 0n, referralFeeBps: 5_000n });
  assert.equal(zero.ok, true);
  assert.equal(zero.totalFee, 0n);
  assert.equal(zero.source, "DECODED_RESERVE_ZERO");
  assert.equal(computeKaminoFlashFee({ amount, flashLoanFeeSf: KAMINO_FLASH_LOANS_DISABLED_SF }).reason, "KAMINO_FLASH_LOANS_DISABLED");
  for (const bad of [{ amount: 0n }, { amount: -5n }, { amount, flashLoanFeeSf: -1n }, { amount, referralFeeBps: 10_001n }, { amount: 1.5 }, { amount: NaN }]) {
    assert.equal(computeKaminoFlashFee(bad).ok, false);
  }
});

test("Lending liquidations: Kamino is never 0 bp, flash fee follows the FLASH provider, MarginFi stays 0 bp", () => {
  const jito = { solPriceUsdMicros: 150_000_000n, tipFloorP50Lamports: 15_000n, tipFloorP75Lamports: 60_000n, tipFloorP95Lamports: 250_000n, microLamportsPerCu: 25_000n };
  const [klend, marginfi] = SAMPLE_LENDING_OBLIGATIONS;
  const base = evaluateLendingLiquidation(klend, jito);
  assert.equal(base.executable, true);
  assert.equal(base.flashFeeSource, "ASSUMED_CONSERVATIVE_BP");
  assert.equal(base.flashFeeUsdMicros, mulDivUp(base.repayUsdMicros, 1n, 10_000n));

  // Explicit 0 bp for Kamino without decoded reserve evidence is rejected.
  const zero = evaluateLendingLiquidation({ ...klend, flashFeeBp: 0n }, jito);
  assert.equal(zero.executable, false);
  assert.equal(zero.reason, "KAMINO_ZERO_FLASH_FEE_UNVERIFIED");

  // Reject an uncapped decoded rate above the one-basis-point ceiling.
  const sf2 = kaminoFlashFeeSfFromBp(2n);
  const decoded = evaluateLendingLiquidation({ ...klend, kaminoReserve: { flashLoanFeeSf: sf2, referralFeeBps: 1_000n, lendingMarket: KAMINO_MAIN_MARKET } }, jito);
  assert.equal(decoded.executable, false);
  assert.equal(decoded.reason, "KAMINO_FLASH_FEE_EXCEEDS_1BP_CEILING");

  // A decoded zero is accepted as verified on-chain fact.
  const freeReserve = evaluateLendingLiquidation({ ...klend, kaminoReserve: { flashLoanFeeSf: 0n } }, jito);
  assert.equal(freeReserve.executable, true);
  assert.equal(freeReserve.flashFeeUsdMicros, 0n);
  assert.equal(freeReserve.flashFeeSource, "DECODED_RESERVE_ZERO");

  // Disabled / wrong market / malformed reserve all fail closed.
  assert.equal(evaluateLendingLiquidation({ ...klend, kaminoReserve: { flashLoanFeeSf: KAMINO_FLASH_LOANS_DISABLED_SF } }, jito).reason, "KAMINO_FLASH_LOANS_DISABLED");
  assert.equal(evaluateLendingLiquidation({ ...klend, kaminoReserve: { flashLoanFeeSf: sf2, lendingMarket: fakeAddr("OtherMkt") } }, jito).reason, "UNVERIFIED_KAMINO_MARKET");
  assert.equal(evaluateLendingLiquidation({ ...klend, kaminoReserve: {} }, jito).reason, "INVALID_OBLIGATION_INPUT");

  // MarginFi V2 native flash loans keep 0 bp.
  const mf = evaluateLendingLiquidation(marginfi, jito);
  assert.equal(mf.executable, true);
  assert.equal(mf.flashFeeUsdMicros, 0n);
  assert.equal(mf.kaminoFlash, null);

  // Regression: a MarginFi liquidation funded by a KAMINO flash loan must NOT inherit MarginFi's 0 bp.
  const crossed = evaluateLendingLiquidation({ ...marginfi, flashProvider: "klend", flashFeeBp: undefined }, jito);
  assert.equal(crossed.flashProvider, "klend");
  assert.ok(crossed.flashFeeUsdMicros > 0n);
  assert.equal(crossed.flashFeeUsdMicros, mulDivUp(crossed.repayUsdMicros, 1n, 10_000n));
});

// =============================================================================
// 5. Runner wiring: --live-catalog is opt-in, read-only and never touches --sample
// =============================================================================

test("CLI: --live-catalog is opt-in, absent from default parses, and incompatible with --sample", () => {
  assert.deepEqual(parseCliArgs(["--sample"]), { once: true, useSample: true, pollMs: null, stateDir: null });
  assert.deepEqual(parseCliArgs(["--once"]), { once: true, useSample: false, pollMs: null, stateDir: null });
  assert.deepEqual(parseCliArgs(["--once", "--live-catalog"]), { once: true, useSample: false, pollMs: null, stateDir: null, liveCatalog: true });
  assert.throws(() => parseCliArgs(["--live-catalog", "--sample"]), /cannot be combined/);
  assert.throws(() => parseCliArgs(["--sample", "--live-catalog"]), RangeError);
  assert.equal(loadRunnerConfig(ENV0, { useSample: true }).liveCatalog, false);
  assert.equal(loadRunnerConfig(ENV0, { liveCatalog: true }).liveCatalog, true);
});

/** JSON-RPC fetch that records every method and serves chain head + account reads from `world`. */
function makeJsonRpcFetch(world, methods) {
  return async (_url, init) => {
    const body = JSON.parse(init.body);
    methods.push(body.method);
    const slot = Number(world.rpc.slot);
    let result;
    switch (body.method) {
      case "getSlot":
        result = slot;
        break;
      case "getBlockHeight":
        result = 289_500_100;
        break;
      case "getLatestBlockhash":
        result = { context: { slot }, value: { blockhash: "MockHash111111111111111111111111111111111111", lastValidBlockHeight: 289_500_250 } };
        break;
      case "getRecentPrioritizationFees":
        result = [{ slot: slot - 2, prioritizationFee: 10_000 }, { slot: slot - 1, prioritizationFee: 20_000 }];
        break;
      case "getMultipleAccounts":
        result = await world.rpc.getMultipleAccounts(body.params[0], body.params[1]);
        break;
      default:
        throw new Error(`unexpected RPC method ${body.method}`);
    }
    return { ok: true, async json() { return { jsonrpc: "2.0", id: body.id, result }; } };
  };
}

test("runScanOnce --live-catalog stays disarmed + read-only, reports pools/graph, and leaves --sample untouched", async () => {
  const dir = makeTempDir();
  try {
    const world = makeWorld({ slot: 310_000_200n });
    const methods = [];
    const rpcClient = createSolanaReadOnlyRpcClient({
      rpcUrls: [
        "https://rpc.example.invalid/?api-key=PLACEHOLDER_KEY_LIVE",
        "https://rpc-b.example-b.invalid/?api-key=PLACEHOLDER_KEY_LIVE",
      ],
      fetchImpl: makeJsonRpcFetch(world, methods),
      env: ENV0,
    });
    const cfg = loadRunnerConfig(ENV0, { stateDir: dir, liveCatalog: true });
    const res = await runScanOnce({ env: ENV0, config: cfg, rpcClient, fetchImpl: world.fetchImpl });

    assert.equal(res.status.liveArmed, false);
    assert.equal(res.status.liveBroadcastCapable, false);
    assert.equal(res.status.broadcastsAttempted, 0);
    assert.equal(res.status.mode, "DISARMED_DRY_RUN_ONLY");
    const lc = res.status.liveCatalog;
    assert.equal(lc.enabled, true);
    assert.equal(lc.ok, true);
    assert.equal(lc.readOnly, true);
    assert.equal(lc.wallClockTtlUsed, false);
    assert.equal(lc.verifiedPoolCount, 8);
    assert.deepEqual(lc.verifiedPoolsByVenue, { orca_whirlpool: 2, raydium_clmm: 1, meteora_dlmm: 1, sanctum_infinity: 4 });
    assert.equal(lc.pricedPoolCount, 4, "Sanctum LST entries are verified but unpriced");
    assert.deepEqual(lc.unpricedPoolsByVenue, { sanctum_infinity: 4 });
    assert.ok(lc.graphs[WSOL_MINT].structuralRoutes > 0);
    assert.ok(lc.graphs[WSOL_MINT].quotableRoutes >= 1);
    assert.equal(lc.graphs[WSOL_MINT].acceptedPools, 4, "unpriced pools never enter route enumeration");
    assert.ok(lc.topCandidates.length >= 1);
    assert.ok(lc.topCandidates.every((c) => !c.routeId.includes("sanctum_infinity")));
    assert.match(lc.notice, /not executable/);
    assert.equal(lc.maxPlausibleScoreScaled, 100_000_000_000n);
    assert.doesNotMatch(JSON.stringify(res.status, (_k, v) => (typeof v === "bigint" ? v.toString() : v)), /PLACEHOLDER_KEY_LIVE/);

    // Only allowlisted read-only RPC methods, and never a broadcast method.
    assert.ok(methods.length > 0);
    for (const m of methods) assert.ok(READ_ONLY_SOL_RPC_METHODS.has(m), `RPC method ${m} must be read-only`);
    assert.ok(!methods.some((m) => /^send/i.test(m)));
    assert.ok(methods.includes("getMultipleAccounts"));

    // Persisted status contains the block; BigInt values serialised as strings.
    const written = JSON.parse(fs.readFileSync(cfg.statusPath, "utf8"));
    assert.equal(written.liveCatalog.verifiedPoolCount, 8);
    assert.equal(written.broadcastsAttempted, 0);
    const events = fs.readFileSync(cfg.eventsPath, "utf8").trim().split("\n").map((l) => JSON.parse(l));
    assert.equal(events.at(-1).liveCatalogVerifiedPools, 8);
    assert.equal(events.at(-1).broadcastsAttempted, 0);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }

  // --sample: byte-for-byte unchanged shape, no liveCatalog key, no network I/O at all.
  const sdir = makeTempDir();
  try {
    let netCalls = 0;
    const cfg = loadRunnerConfig(ENV0, { stateDir: sdir, useSample: true });
    const res = await runScanOnce({ env: ENV0, config: cfg, fetchImpl: async () => { netCalls += 1; throw new Error("no network in --sample"); } });
    assert.equal("liveCatalog" in res.status, false);
    assert.equal(netCalls, 0);
    assert.equal(res.status.engines.lendingLiquidations.executableCount, 3);
    assert.equal(res.status.engines.sanctumLstClmm.executableCount, 3);
    assert.equal(res.status.dryRunGuardDecisionsCount, 6);
    assert.equal(res.status.broadcastsAttempted, 0);
  } finally {
    fs.rmSync(sdir, { recursive: true, force: true });
  }
});

test("runScanOnce --live-catalog degrades safely: catalog outage and hydration errors are advisory and never trip the breaker", async () => {
  const dir = makeTempDir();
  try {
    const world = makeWorld({ slot: 310_000_200n });
    const rpcClient = createSolanaReadOnlyRpcClient({
      rpcUrls: ["https://rpc.example.invalid/", "https://rpc-b.example-b.invalid/"],
      fetchImpl: makeJsonRpcFetch(world, []),
      env: ENV0,
    });
    const cfg = loadRunnerConfig(ENV0, { stateDir: dir, liveCatalog: true });

    // All HTTP catalogs down: main scan still completes, breaker untouched, liveCatalog.ok === false.
    const down = await runScanOnce({ env: ENV0, config: cfg, rpcClient, fetchImpl: async () => ({ ok: false, status: 503 }) });
    assert.equal(down.status.liveCatalog.ok, false);
    assert.equal(down.status.liveCatalog.error, "ALL_CATALOG_SOURCES_FAILED");
    assert.equal(down.status.breaker.ok, true);
    assert.equal(down.status.broadcastsAttempted, 0);

    // getMultipleAccounts failing hard: reported in the status, never halts the lending / LST engines.
    const flakyWorld = makeWorld({ slot: 310_000_200n });
    const flakyFetch = async (url, init) => {
      const body = JSON.parse(init.body);
      if (body.method === "getMultipleAccounts") throw new Error(`boom ${url}`);
      return makeJsonRpcFetch(flakyWorld, [])(url, init);
    };
    const flakyRpc = createSolanaReadOnlyRpcClient({
      rpcUrls: ["https://rpc.example.invalid/?api-key=PLACEHOLDER_X", "https://rpc-b.example-b.invalid/?api-key=PLACEHOLDER_X"],
      fetchImpl: flakyFetch,
      env: ENV0,
      timeoutMs: 500,
    });
    const dir2 = makeTempDir();
    try {
      const cfg2 = loadRunnerConfig(ENV0, { stateDir: dir2, liveCatalog: true });
      const bad = await runScanOnce({ env: ENV0, config: cfg2, rpcClient: flakyRpc, fetchImpl: flakyWorld.fetchImpl });
      assert.equal(bad.status.liveCatalog.ok, false);
      assert.equal(bad.status.liveCatalog.error, "HYDRATION_FAILED");
      assert.ok(bad.status.liveCatalog.hydration.batchErrors >= 1);
      assert.ok(bad.status.liveCatalog.rejections.counts.RPC_READ_ERROR >= 1);
      const blob = JSON.stringify(bad.status, (_k, v) => (typeof v === "bigint" ? v.toString() : v));
      assert.match(blob, /getMultipleAccounts/);
      assert.doesNotMatch(blob, /PLACEHOLDER_X/);
      assert.equal(bad.status.breaker.ok, true, "advisory feed errors must not halt the main engines");
      assert.equal(bad.status.breaker.consecutiveFailures, 0);
      assert.equal(bad.status.engines.lendingLiquidations.scannedCount, 0, "main scan still ran (no inputs outside --sample)");
    } finally {
      fs.rmSync(dir2, { recursive: true, force: true });
    }

    // A thrown error inside the stage (post-read head sample fails) is advisory too: caught, reported,
    // and the breaker that guards the lending / LST engines is untouched.
    const throwWorld = makeWorld({ slot: 310_000_200n });
    let slotCalls = 0;
    const baseFetch = makeJsonRpcFetch(throwWorld, []);
    const slotFlaky = async (url, init) => {
      if (JSON.parse(init.body).method === "getSlot" && ++slotCalls >= 3) throw new Error(`getSlot down ${url}?api-key=PLACEHOLDER_SLOT_7`);
      return baseFetch(url, init);
    };
    const slotRpc = createSolanaReadOnlyRpcClient({
      rpcUrls: ["https://rpc.example.invalid/", "https://rpc-b.example-b.invalid/"],
      fetchImpl: slotFlaky,
      env: ENV0,
      timeoutMs: 500,
    });
    const dir3 = makeTempDir();
    try {
      const cfg3 = loadRunnerConfig(ENV0, { stateDir: dir3, liveCatalog: true });
      const thrown = await runScanOnce({ env: ENV0, config: cfg3, rpcClient: slotRpc, fetchImpl: throwWorld.fetchImpl });
      assert.equal(thrown.status.liveCatalog.ok, false);
      assert.match(thrown.status.liveCatalog.error, /getSlot/);
      assert.doesNotMatch(thrown.status.liveCatalog.error, /PLACEHOLDER_SLOT_7/);
      assert.equal(thrown.status.breaker.ok, true);
      assert.equal(thrown.status.breaker.consecutiveFailures, 0);
      assert.equal(thrown.status.broadcastsAttempted, 0);
    } finally {
      fs.rmSync(dir3, { recursive: true, force: true });
    }

    // HALT file: the catalog stage is skipped entirely (no HTTP, no RPC reads).
    fs.writeFileSync(cfg.haltPath, "stop\n", "utf8");
    let http = 0;
    const halted = await runScanOnce({ env: ENV0, config: cfg, rpcClient, fetchImpl: async () => { http += 1; return { ok: false, status: 500 }; } });
    assert.equal(halted.status.liveCatalog.skipped, "BREAKER_HALTED");
    assert.equal(http, 0);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("runLiveCatalogStage builds graphs for WSOL and USDC bases from verified pools", async () => {
  const world = makeWorld({ slot: 310_000_200n });
  const feeder = createPoolDiscoveryFeeder({ rpc: world.rpc, fetchImpl: world.fetchImpl, env: ENV0 });
  const stage = await runLiveCatalogStage({ feeder, rpc: world.rpc, headSlot: 310_000_200n });
  assert.deepEqual(Object.keys(stage.graphs).sort(), [USDC_MINT, WSOL_MINT].sort());
  assert.equal(stage.graphs[WSOL_MINT].baseMint, WSOL_MINT);
  assert.ok(stage.graphs[USDC_MINT].structuralRoutes > 0);
  assert.equal(stage.rejections.counts.BLOCKED_PROTOCOL_DRIFT, 2, "the Drift-tagged Raydium row and the Sanctum dSOL entry");
});
