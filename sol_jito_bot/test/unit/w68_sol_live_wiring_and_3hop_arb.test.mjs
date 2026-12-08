// W68 (Lane B): sol_jito_bot live wiring — PR #705 live snapshot refresh into the runner (keyless, 3-method read-only RPC,
// fail-closed SNAPSHOT_SLOT_SKEW / SNAPSHOT_STALE / BLOCKED_PROTOCOL_DRIFT), the snapshot-backed SOLJITO-8 klendFlashFeeReader
// (closes PR #707 P2-1), PR #707's calibrateFlashArbTipLamports dynamic tip in the producer, and 3-hop triangular KLend flash
// cycles. Hermetic: no network (fake fetch / injected fetchers), temp dirs only.
import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import { LiveArmViolationError } from "../../sol_rpc_safety.mjs";
import { deriveScannerEnv } from "../../jito_bundle_broadcaster.mjs";
import { KAMINO_U64_MAX, computeKaminoFlashFee, kaminoFlashFeeSfFromBp } from "../../lending_liq_scanner.mjs";
import { ARB_DIRECTIONS, scanLstClmmOpportunities } from "../../lst_clmm_scanner.mjs";
import * as P from "../../live_opportunity_producer.mjs";
import * as W from "../../live_pool_snapshot_writer.mjs";
import { DEFAULT_FLASH_MAX_TIP_LAMPORTS, calibrateFlashArbTipLamports, flashArbRequiredOut } from "../../sol_live_executor.mjs";
import {
  createLiveSnapshotRefreshSource,
  createRunnerOpportunityProducer,
  createSnapshotKlendFlashFeeReader,
  dynamicTipScanConfig,
  liveSnapshotNamesDrift,
  loadRunnerConfig,
  main as solMain,
} from "../../sol_jito_runner.mjs";

const ENV0 = Object.freeze({ SOL_JITO_LIVE_ARMED: "0" });
const Q64 = 1n << 64n;
const SOL = 1_000_000_000n;
const HEAD = 310_000_102n;
const KAMINO_MAIN = "7u3HeHxYDLhnCoErrtycNokbQYbWGzLs6JSDqGAv5PfF";
const MIN_SQRT = 4_295_048_016n;
const NAV_JITO = 1_162_000_000n; // SOL per JitoSOL (1e9 scale)
const NAV_MSOL = 1_250_000_000n; // SOL per mSOL
const SOL_USD = 150n;
const DSOL_MINT = "Dso1bDeDjCQxTrWHqUUi63oBvV7Mdm6WaobLbQ7gnPQ";
const ADDR = Object.freeze({
  orcaJito: "WhirpooLJitoSoLAAA111111111111111111111111",
  rayMsol: "RaydiumMSoLDDD11111111111111111111111111111",
  cross: "XJitoMSoLWhaLeEEE111111111111111111111111",
  reserve: "KLendWSoLReserveFFF11111111111111111111111",
});
const JITO = Object.freeze({ minProfitLamports: 50_000n, microLamportsPerCu: 25_000n, lstSlippageBufferBp: 8n });

function tmp(t) {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), "w68-sol-"));
  t.after(() => fs.rmSync(d, { recursive: true, force: true }));
  return d;
}

function isqrt(n) {
  if (n < 2n) return n;
  let x = n;
  let y = (x + 1n) / 2n;
  while (y < x) {
    x = y;
    y = (x + n / x) / 2n;
  }
  return x;
}

/** Single-range CLMM view, exact-in token A -> token B at `priceBPerA1e9` (B per A, 1e9 scale), liquidity L, fee in ppm. */
const clmmView = (priceBPerA1e9, liquidity, feePpm = 400n) => ({
  sqrtPriceX64: isqrt((Q64 * Q64 * priceBPerA1e9) / SOL).toString(),
  liquidity: liquidity.toString(),
  ticks: [],
  aToB: true,
  feePpm: feePpm.toString(),
  sqrtPriceLimitX64: (MIN_SQRT + 1n).toString(),
});

const L = 1_000_000_000_000_000n;
const sanctum = (nav) => ({
  venue: "sanctum_infinity",
  navSolPerLst: nav.toString(),
  unstakeFeeBp: "4",
  mintFeeBp: "4",
  reserveSolLamports: (50_000n * SOL).toString(),
  slot: (HEAD - 2n).toString(),
});

/**
 * Whale dislocation: JitoSOL and mSOL both trade at their Sanctum fair value against WSOL (so every 2-hop DEX <-> Sanctum and
 * DEX <-> DEX round trip loses fees), but a whale dumped mSOL into the JitoSOL/mSOL pool: it pays `dislocationBp` more mSOL
 * per JitoSOL than fair (NAV_JITO / NAV_MSOL). Only WSOL -> JitoSOL -> mSOL -> WSOL captures it.
 */
function whaleDoc({ dislocationBp = 150n, crossPools = undefined, liquidity = 100_000n * SOL, flashBp = 1n, asOfMs = 1, extra = {} } = {}) {
  const fairMsolPerJito = (NAV_JITO * SOL) / NAV_MSOL;
  const doc = {
    schema: P.POOL_SNAPSHOT_SCHEMA,
    asOfMs,
    slot: (HEAD - 1n).toString(),
    kaminoWsolReserve: {
      address: ADDR.reserve,
      lendingMarket: KAMINO_MAIN,
      availableLiquidityLamports: liquidity.toString(),
      flashLoanFeeSf: kaminoFlashFeeSfFromBp(flashBp).toString(),
      referralFeeBps: "0",
      slot: (HEAD - 1n).toString(),
    },
    lsts: [
      {
        lstSymbol: "JitoSOL",
        sanctum: sanctum(NAV_JITO),
        pools: [
          {
            dexVenue: "orca_whirlpool",
            kind: "clmm",
            address: ADDR.orcaJito,
            slot: (HEAD - 1n).toString(),
            buy: clmmView((SOL * SOL) / NAV_JITO, 40n * L),
            sell: clmmView(NAV_JITO, 40n * L),
          },
        ],
      },
      {
        lstSymbol: "mSOL",
        sanctum: sanctum(NAV_MSOL),
        pools: [
          {
            dexVenue: "raydium_clmm",
            kind: "clmm",
            address: ADDR.rayMsol,
            slot: (HEAD - 1n).toString(),
            buy: clmmView((SOL * SOL) / NAV_MSOL, 40n * L),
            sell: clmmView(NAV_MSOL, 40n * L),
          },
        ],
      },
    ],
    ...extra,
  };
  doc.crossPools =
    crossPools === undefined
      ? [
          {
            address: ADDR.cross,
            dexVenue: "orca_whirlpool",
            kind: "clmm",
            tokenA: "JitoSOL",
            tokenB: "mSOL",
            slot: (HEAD - 1n).toString(),
            aToB: clmmView((fairMsolPerJito * (10_000n + dislocationBp)) / 10_000n, L),
          },
        ]
      : crossPools;
  if (doc.crossPools === null) delete doc.crossPools;
  return doc;
}

const bigConfig = (env = {}) =>
  P.loadProducerConfig({
    SOL_JITO_PRODUCER_MAX_BORROW_LAMPORTS: (20_000n * SOL).toString(),
    SOL_JITO_PRODUCER_BORROW_STEP_LAMPORTS: (SOL / 10n).toString(),
    ...env,
  });

// =============================================================================
// 1. 3-hop triangular KLend flash arb
// =============================================================================

test("3-hop: a $2k-$15k whale dislocation that every 2-hop route misses is captured exactly by WSOL -> JitoSOL -> mSOL -> WSOL", () => {
  const doc = whaleDoc();
  const config = bigConfig();
  const res = P.produceFromSnapshot({ doc, headSlot: HEAD, config, jitoConfig: JITO });
  assert.equal(res.ok, true);

  // Every 2-hop route (DEX <-> Sanctum both directions, both LSTs) is evaluated and refused: zero profitable 2-hop candidates.
  assert.equal(res.evaluatedPairs, 4);
  assert.equal(res.producedCount, 0);
  assert.deepEqual(res.lstOpportunities, []);
  assert.equal(res.rejections.counts.NET_BELOW_MIN_PROFIT, 4);

  // Triangles: (inf mint | orca buy) -> cross -> (inf unstake | ray sell), minus the Sanctum -> Sanctum self-loop.
  assert.equal(res.evaluatedTriangularCycles, 3);
  assert.equal(res.triangularProducedCount, 3);
  const best = res.triangularOpportunities[0];
  assert.equal(best.kind, P.TRIANGULAR_KIND);
  assert.equal(best.executable, false, "3-hop is shadow until a 3-hop route builder exists");
  assert.equal(best.executionStatus, P.TRIANGULAR_EXECUTION_STATUS);
  assert.deepEqual(best.tokens, ["WSOL", "JitoSOL", "mSOL", "WSOL"]);
  assert.ok(best.opportunityId.length <= P.MAX_OPPORTUNITY_ID_CHARS);
  assert.equal(best.flashProvider, "klend");

  const ex = best.producer.exact;
  // Distinct pool accounts per hop (zero same-pool self-loop).
  assert.equal(new Set(best.route.map((h) => h.pool)).size, 3);
  assert.ok(best.route.some((h) => h.pool === ADDR.cross));
  // Exact chain: each hop sells the previous hop's worst-case minimum, slippage floored at EVERY hop (incl. the final WSOL).
  let amountIn = ex.borrowLamports;
  for (const hop of best.route) {
    assert.equal(hop.amountIn, amountIn);
    assert.equal(hop.minAmountOut, (hop.amountOut * (10_000n - JITO.lstSlippageBufferBp)) / 10_000n);
    amountIn = hop.minAmountOut;
  }
  assert.equal(ex.solOutLamports, best.route[2].minAmountOut);
  // Exact KLend 2^60 flash fee and the borrow bound.
  const fee = computeKaminoFlashFee({ amount: ex.borrowLamports, flashLoanFeeSf: kaminoFlashFeeSfFromBp(1n), referralFeeBps: 0n });
  assert.equal(ex.flashFeeLamports, fee.totalFee);
  assert.ok(ex.flashFeeLamports > 0n);
  assert.equal(ex.surplusLamports, ex.solOutLamports - ex.borrowLamports - ex.flashFeeLamports);
  assert.equal(ex.netProfitLamports, ex.surplusLamports - ex.baseFeeLamports - ex.priorityFeeLamports - ex.tipLamports);
  assert.ok(ex.netProfitLamports >= JITO.minProfitLamports);
  assert.ok(ex.borrowLamports >= config.minBorrowLamports && ex.borrowLamports <= config.maxBorrowLamports);
  assert.equal(ex.tipModel, P.TIP_MODEL_FLAT, "no tip telemetry -> the flat share tip");
  // $2k-$15k at $150 / SOL.
  const usd = (ex.netProfitLamports * SOL_USD) / SOL;
  assert.ok(usd >= 2_000n && usd <= 15_000n, `net $${usd}`);

  // Optimality: the search beats (or ties) every point of a coarse 50 SOL grid over the whole feasible range.
  const cycle = P.enumerateTriangularCycles(
    P.buildTriangularEdges(P.normalizePoolSnapshot(doc), P.normalizeCrossPools(doc.crossPools).pools),
    HEAD - 1n,
  ).find((c) => c.id === best.opportunityId);
  for (let b = SOL; b <= config.maxBorrowLamports; b += 50n * SOL) {
    const trip = P.triangularCycleOut({ hops: cycle.hops, slippageBp: 8n, borrowLamports: b });
    if (!trip) continue;
    const v = trip.solOut - b - computeKaminoFlashFee({ amount: b, flashLoanFeeSf: kaminoFlashFeeSfFromBp(1n), referralFeeBps: 0n }).totalFee;
    assert.ok(v <= ex.surplusLamports, `grid borrow ${b} beats the search (${v} > ${ex.surplusLamports})`);
  }
  // Deterministic: same snapshot + head + config => identical output.
  const again = P.produceFromSnapshot({ doc, headSlot: HEAD, config, jitoConfig: JITO });
  assert.deepEqual(again.triangularOpportunities, res.triangularOpportunities);
});

test("3-hop: KLend available liquidity bounds the borrow; below the minimum borrow refuses", () => {
  const capped = P.produceFromSnapshot({ doc: whaleDoc({ liquidity: 500n * SOL }), headSlot: HEAD, config: bigConfig(), jitoConfig: JITO });
  assert.ok(capped.triangularProducedCount >= 1);
  for (const o of capped.triangularOpportunities) assert.ok(o.borrowSolLamports <= 500n * SOL);
  const dry = P.produceFromSnapshot({ doc: whaleDoc({ liquidity: SOL / 2n }), headSlot: HEAD, config: bigConfig(), jitoConfig: JITO });
  assert.equal(dry.triangularProducedCount, 0);
  assert.ok(dry.rejections.counts.KLEND_LIQUIDITY_BELOW_MIN_BORROW >= 3);
  // A fee above the 1 bp ceiling refuses every cycle.
  const pricey = P.produceFromSnapshot({ doc: whaleDoc({ flashBp: 5n }), headSlot: HEAD, config: bigConfig(), jitoConfig: JITO });
  assert.equal(pricey.triangularProducedCount, 0);
});

test("3-hop: no dislocation -> no cycle clears fees + slippage; strictly positive net after the tip is required", () => {
  const flat = P.produceFromSnapshot({ doc: whaleDoc({ dislocationBp: 0n }), headSlot: HEAD, config: bigConfig(), jitoConfig: JITO });
  assert.equal(flat.triangularProducedCount, 0);
  assert.equal(flat.evaluatedTriangularCycles, 3);
  assert.equal(flat.rejections.counts.NET_BELOW_MIN_PROFIT, 4 + 3);
});

test("3-hop: distinct pools per hop — a cross pool that reuses a leg's pool account never forms a self-loop", () => {
  const reuse = whaleDoc({
    crossPools: [
      { address: ADDR.orcaJito, dexVenue: "orca_whirlpool", kind: "clmm", tokenA: "JitoSOL", tokenB: "mSOL", slot: (HEAD - 1n).toString(), aToB: clmmView(950_000_000n, L) },
    ],
  });
  const snap = P.normalizePoolSnapshot(reuse);
  const cycles = P.enumerateTriangularCycles(P.buildTriangularEdges(snap, P.normalizeCrossPools(reuse.crossPools).pools), snap.slot);
  assert.ok(cycles.length >= 1);
  for (const c of cycles) assert.equal(new Set(c.hops.map((h) => h.poolKey)).size, 3, c.id);
  assert.ok(!cycles.some((c) => c.hops[0].poolKey === ADDR.orcaJito), "orca leg + the same orca account as cross hop is excluded");
  // The evaluator refuses a hand-built self-loop as well (defense in depth).
  const [c0] = cycles;
  const loop = { ...c0, hops: [c0.hops[0], c0.hops[1], { ...c0.hops[2], poolKey: c0.hops[1].poolKey }] };
  assert.equal(P.evaluateTriangularCycle({ cycle: loop, reserve: snap.reserve, snapshotSlot: snap.slot, headSlot: HEAD, config: bigConfig(), jitoConfig: JITO }).reason, "SAME_POOL_SELF_LOOP");
  // Duplicate cross pool accounts and malformed entries are refused per entry.
  const dup = P.normalizeCrossPools([
    { address: ADDR.cross, dexVenue: "orca_whirlpool", kind: "clmm", tokenA: "JitoSOL", tokenB: "mSOL", slot: "5", aToB: clmmView(SOL, L) },
    { address: ADDR.cross, dexVenue: "orca_whirlpool", kind: "clmm", tokenA: "JitoSOL", tokenB: "USDC", slot: "5", aToB: clmmView(SOL, L) },
    { address: "bad", dexVenue: "orca_whirlpool", kind: "clmm", tokenA: "JitoSOL", tokenB: "USDC", slot: "5" },
    { address: ADDR.rayMsol, dexVenue: "phoenix", kind: "clob", tokenA: "JitoSOL", tokenB: "USDC", slot: "5" },
    { address: ADDR.reserve, dexVenue: "orca_whirlpool", kind: "clmm", tokenA: "mSOL", tokenB: "mSOL", slot: "5" },
  ]);
  assert.equal(dup.pools.length, 1);
  assert.deepEqual(dup.rejections.map((r) => r.reason), ["DUPLICATE_POOL", "INVALID_POOL_ADDRESS", "UNPRODUCIBLE_VENUE", "UNSUPPORTED_CROSS_TOKEN"]);
});

test("3-hop: Drift / dSOL is refused everywhere in the triangle graph (Hard Line 5)", () => {
  const cross = (extra) => ({ address: ADDR.cross, dexVenue: "orca_whirlpool", kind: "clmm", tokenA: "JitoSOL", tokenB: "mSOL", slot: "5", aToB: clmmView(SOL, L), ...extra });
  for (const bad of [
    { tokenB: "dSOL" },
    { tokenA: DSOL_MINT },
    { dexVenue: "drift" },
    { programId: "dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH" },
    { address: DSOL_MINT },
  ]) {
    const r = P.normalizeCrossPools([cross(bad)]);
    assert.equal(r.pools.length, 0, JSON.stringify(bad));
    assert.equal(r.rejections[0].reason, "BLOCKED_PROTOCOL_DRIFT", JSON.stringify(bad));
  }
  assert.ok(!Object.hasOwn(P.TRIANGULAR_TOKEN_MINTS, "dSOL"));
  assert.ok(!Object.values(P.TRIANGULAR_TOKEN_MINTS).includes(DSOL_MINT));
  // A dSOL LST entry contributes no Sanctum / DEX edge to any triangle.
  const doc = whaleDoc();
  doc.lsts.push({ lstSymbol: "dSOL", sanctum: sanctum(1_100_000_000n), pools: [] });
  const snap = P.normalizePoolSnapshot(doc);
  const edges = P.buildTriangularEdges(snap, P.normalizeCrossPools(doc.crossPools).pools);
  assert.ok(!edges.some((e) => e.from === "dSOL" || e.to === "dSOL"));
  const res = P.produceFromSnapshot({ doc: whaleDoc({ crossPools: [cross({ tokenB: "dSOL" })] }), headSlot: HEAD, config: bigConfig(), jitoConfig: JITO });
  assert.equal(res.triangularProducedCount, 0);
  assert.equal(res.rejections.counts.BLOCKED_PROTOCOL_DRIFT, 1);
});

test("3-hop: stale hops are skipped; backwards compatible — no crossPools (or SOL_JITO_PRODUCER_TRIANGULAR=0) changes nothing", () => {
  const stale = whaleDoc();
  stale.crossPools[0].slot = (HEAD - 500n).toString();
  const r = P.produceFromSnapshot({ doc: stale, headSlot: HEAD, config: bigConfig(), jitoConfig: JITO });
  assert.equal(r.evaluatedTriangularCycles, 0);
  assert.ok(Object.keys(r.rejections.counts).some((k) => /SLOT|STALE/.test(k)));

  const legacy = whaleDoc({ dislocationBp: 0n, crossPools: null });
  assert.equal("crossPools" in legacy, false);
  const a = P.produceFromSnapshot({ doc: legacy, headSlot: HEAD, config: bigConfig(), jitoConfig: JITO });
  const b = P.produceFromSnapshot({ doc: whaleDoc({ dislocationBp: 0n }), headSlot: HEAD, config: bigConfig({ SOL_JITO_PRODUCER_TRIANGULAR: "0" }), jitoConfig: JITO });
  assert.equal(a.evaluatedTriangularCycles, 0);
  assert.equal(b.evaluatedTriangularCycles, 0);
  assert.deepEqual(a.lstOpportunities, b.lstOpportunities);
  assert.deepEqual(a.rejections, b.rejections);
  assert.throws(() => P.loadProducerConfig({ SOL_JITO_PRODUCER_TRIANGULAR: "yes" }), RangeError);
  assert.throws(() => P.loadProducerConfig({ SOL_JITO_PRODUCER_MAX_TRIANGULAR_CYCLES: "0" }), RangeError);
  // The cycle cap is enforced and reported.
  const capped = P.produceFromSnapshot({ doc: whaleDoc(), headSlot: HEAD, config: bigConfig({ SOL_JITO_PRODUCER_MAX_TRIANGULAR_CYCLES: "1" }), jitoConfig: JITO });
  assert.equal(capped.evaluatedTriangularCycles, 1);
  assert.equal(capped.rejections.counts.TRIANGULAR_CYCLE_CAP, 1);
});

// =============================================================================
// 2. Dynamic multi-tier Jito tip (PR #707 calibrateFlashArbTipLamports) in the producer
// =============================================================================

/** 2-hop DISCOUNT fixture (JitoSOL bought on Orca below Sanctum NAV), sized by `dexPx`. */
function discountDoc(dexPx) {
  const doc = whaleDoc({ crossPools: null });
  doc.lsts = [{ ...doc.lsts[0], pools: [{ ...doc.lsts[0].pools[0], buy: clmmView((SOL * SOL) / dexPx, 10_000_000_000_000n), sell: undefined }] }];
  return doc;
}
const FLOORS = Object.freeze({ jitoTipFloorP50Lamports: 15_000n, jitoTipFloorP75Lamports: 60_000n, jitoTipFloorP95Lamports: 250_000n });

test("dynamic tip: thin arbs keep their net share, fat arbs outbid P75 / P95, invariants and SOL_JITO_MAX_TIP_LAMPORTS always hold", () => {
  const config = P.loadProducerConfig({});
  const checked = new Set();
  const tiers = new Set();
  for (const [dexPx, label] of [[1_159_800_000n, "thin"], [1_159_600_000n, "medium"], [1_140_000_000n, "fat"]]) {
    for (const maxTipLamports of [null, 2_000_000n]) {
      const jitoConfig = { ...JITO, ...FLOORS, maxTipLamports };
      const dyn = P.produceFromSnapshot({ doc: discountDoc(dexPx), headSlot: HEAD, config, jitoConfig, tipCalibrator: calibrateFlashArbTipLamports });
      assert.equal(dyn.tipModel, P.TIP_MODEL_DYNAMIC);
      assert.equal(dyn.producedCount, 1, `${label} / cap ${maxTipLamports}`);
      checked.add(`${label}/${maxTipLamports}`);
      const ex = dyn.lstOpportunities[0].producer.exact;
      tiers.add(ex.tipTier);
      const preTip = ex.surplusLamports - ex.baseFeeLamports - ex.priorityFeeLamports;
      assert.equal(ex.tipModel, P.TIP_MODEL_DYNAMIC);
      assert.ok(ex.tipLamports >= 1_000n, label);
      assert.ok(preTip - ex.tipLamports >= JITO.minProfitLamports, label);
      assert.equal(ex.netProfitLamports, preTip - ex.tipLamports);
      if (maxTipLamports !== null) assert.ok(ex.tipLamports <= maxTipLamports, label);
      // The producer's tip is exactly PR #707's calibrated bid for the same inputs.
      const ref = calibrateFlashArbTipLamports({
        grossProfitBeforeTipLamports: preTip,
        minNetProfitLamports: JITO.minProfitLamports,
        tipFloorP50Lamports: FLOORS.jitoTipFloorP50Lamports,
        tipFloorP75Lamports: FLOORS.jitoTipFloorP75Lamports,
        tipFloorP95Lamports: FLOORS.jitoTipFloorP95Lamports,
        targetShareBps: 5_000n,
        ...(maxTipLamports !== null ? { maxTipLamports } : {}),
      });
      assert.equal(ex.tipLamports, ref.tipLamports, label);
      assert.equal(ex.tipTier, ref.tier, label);
      // PR #748 P1-3: the tier floor may lift a thin bid past the 50% target, never past maxTipShareBps (75%) of the surplus.
      if (label === "thin") assert.ok(ref.effectiveShareBps <= 7_500n, "thin arbs retain >= a quarter of their surplus");
      if (label === "fat" && maxTipLamports === null) assert.ok(ex.tipLamports >= 250_000n, "a fat arb outbids the P95 rival floor");
    }
  }
  assert.equal(checked.size, 6);
  assert.ok(tiers.size >= 3, `several auction tiers exercised: ${[...tiers].join(",")}`);
});

test("dynamic tip: backwards compatible without percentiles; malformed percentiles refuse; SOL_JITO_PRODUCER_DYNAMIC_TIP wiring", async () => {
  const config = P.loadProducerConfig({});
  const doc = discountDoc(1_157_800_000n);
  const flat = P.produceFromSnapshot({ doc, headSlot: HEAD, config, jitoConfig: JITO });
  const flatWithCal = P.produceFromSnapshot({ doc, headSlot: HEAD, config, jitoConfig: JITO, tipCalibrator: calibrateFlashArbTipLamports });
  assert.equal(flat.tipModel, P.TIP_MODEL_FLAT);
  assert.deepEqual(flatWithCal.lstOpportunities, flat.lstOpportunities, "no percentiles -> byte-identical flat output");
  assert.equal("tipModel" in flat.lstOpportunities[0].producer.exact, false);
  // Percentiles without a calibrator: flat, never a guessed bid.
  const noCal = P.produceFromSnapshot({ doc, headSlot: HEAD, config, jitoConfig: { ...JITO, ...FLOORS } });
  assert.deepEqual(noCal.lstOpportunities, flat.lstOpportunities);
  // Non-monotone or partial percentiles refuse the candidate (fail closed), never fall back silently.
  for (const bad of [{ ...FLOORS, jitoTipFloorP50Lamports: 70_000n }, { jitoTipFloorP50Lamports: 1n }]) {
    const r = P.produceFromSnapshot({ doc, headSlot: HEAD, config, jitoConfig: { ...JITO, ...bad }, tipCalibrator: calibrateFlashArbTipLamports });
    assert.equal(r.producedCount, 0);
    assert.ok(r.rejections.counts.INVALID_PRODUCER_CONFIG >= 1);
  }
  // A calibrator that breaks the invariant is caught by the producer's own re-check.
  const greedy = () => ({ ok: true, tipLamports: 10n ** 15n, tier: "GREEDY" });
  const r = P.produceFromSnapshot({ doc, headSlot: HEAD, config, jitoConfig: { ...JITO, ...FLOORS }, tipCalibrator: greedy });
  assert.equal(r.producedCount, 0);
  assert.match(r.rejections.samples.find((s) => s.reason === "NET_BELOW_MIN_PROFIT").detail, /TIP_BREACHES_MIN_NET_PROFIT/);

  // SOL_JITO_PRODUCER_DYNAMIC_TIP=1: the runner's tipFloorP* become the auction telemetry; the runner wires the calibrator.
  assert.throws(() => P.createLiveOpportunityProducer({ source: P.createStaticPoolSnapshotSource(doc), config: P.loadProducerConfig({ SOL_JITO_PRODUCER_DYNAMIC_TIP: "1" }), env: ENV0 }), RangeError);
  assert.throws(() => P.loadProducerConfig({ SOL_JITO_PRODUCER_DYNAMIC_TIP: "2" }), RangeError);
  const producer = createRunnerOpportunityProducer({ env: { ...ENV0, SOL_JITO_PRODUCER_DYNAMIC_TIP: "1" }, source: P.createStaticPoolSnapshotSource(doc) });
  const out = await producer.produce({ headSlot: HEAD, jitoConfig: { ...JITO, tipFloorP50Lamports: 15_000n, tipFloorP75Lamports: 60_000n, tipFloorP95Lamports: 250_000n } });
  assert.equal(out.tipModel, P.TIP_MODEL_DYNAMIC);
  assert.equal(out.lstOpportunities[0].producer.exact.tipModel, P.TIP_MODEL_DYNAMIC);
  assert.equal(producer.statusSummary().tipModel, P.TIP_MODEL_DYNAMIC);
  const plain = createRunnerOpportunityProducer({ env: ENV0, source: P.createStaticPoolSnapshotSource(doc) });
  const outPlain = await plain.produce({ headSlot: HEAD, jitoConfig: { ...JITO, tipFloorP50Lamports: 15_000n, tipFloorP75Lamports: 60_000n, tipFloorP95Lamports: 250_000n } });
  assert.equal(outPlain.tipModel, P.TIP_MODEL_FLAT, "default (unset) keeps the pre-W68 flat tip");
});

// =============================================================================
// 3. Live snapshot refresh source (PR #705 writer wired into the runner)
// =============================================================================

const pk = (seed) => W.base58Encode(crypto.createHash("sha256").update(`w68:${seed}`).digest());
const writerConfig = () => ({
  kaminoWsolReserve: { address: pk("reserve") },
  lsts: [{ lstSymbol: "JitoSOL", stakePool: { address: pk("stake") }, pools: [{ dexVenue: "orca_whirlpool", address: pk("orca") }] }],
});

/** Fake JSON-RPC over the snapshot allowlist: phase A / B slots and the head slot are scriptable. */
function fakeSnapshotFetch({ phaseA = 1_000, phaseB = 1_000, head = 1_001 } = {}) {
  const methods = [];
  const urls = [];
  const gmaByUrl = new Map();
  return {
    methods,
    urls,
    async fetch(url, init) {
      const body = JSON.parse(init.body);
      methods.push(body.method);
      const u = String(url);
      urls.push(u);
      let result;
      if (body.method === "getMultipleAccounts") {
        const gma = (gmaByUrl.get(u) ?? 0) + 1;
        gmaByUrl.set(u, gma);
        result = { context: { slot: gma === 1 ? phaseA : phaseB }, value: body.params[0].map(() => null) };
      } else if (body.method === "getSlot") result = head;
      else throw new Error(`unexpected RPC ${body.method}`);
      return { ok: true, status: 200, json: async () => ({ jsonrpc: "2.0", id: body.id, result }) };
    },
  };
}

test("live snapshot: the real PR #705 fetch path uses only the 3-method allowlist and fails closed on SNAPSHOT_SLOT_SKEW / SNAPSHOT_STALE", async () => {
  const snapUrls = ["https://snapshot.fake-solana.test/", "https://snapshot-b.fake-solana-b.test/"];
  const env = { ...ENV0, SOL_JITO_SNAPSHOT_RPC_URLS: snapUrls.join(",") };
  const run = async (script) => {
    const net = fakeSnapshotFetch(script);
    const src = createLiveSnapshotRefreshSource({ env, writerConfig: writerConfig(), fetchImpl: net.fetch, maxAgeMs: 2_000 });
    const r = await src.readSnapshot({ nowMs: 10_000 });
    return { r, net, src };
  };
  const skew = await run({ phaseA: 1_000, phaseB: 990, head: 1_001 });
  assert.equal(skew.r.ok, false);
  assert.equal(skew.r.reason, "SNAPSHOT_SLOT_SKEW");
  const stale = await run({ phaseA: 1_000, phaseB: 1_000, head: 1_500 });
  assert.equal(stale.r.reason, "SNAPSHOT_STALE");
  const missing = await run({});
  assert.equal(missing.r.reason, "ACCOUNT_MISSING", "no clock sysvar -> refused, never a partial document");
  for (const { net } of [skew, stale, missing]) {
    assert.ok(net.methods.length > 0);
    assert.ok(net.methods.every((m) => W.SNAPSHOT_READ_ONLY_RPC_METHODS.has(m)), net.methods.join(","));
    assert.ok(net.urls.every((u) => snapUrls.includes(u)));
  }
  const summary = missing.src.statusSummary();
  assert.deepEqual(summary.reasonCounts, { ACCOUNT_MISSING: 1 });
  assert.ok(!JSON.stringify(summary).includes("fake-solana"), "no RPC URL in telemetry");
  assert.deepEqual([...missing.src.readOnlyRpcMethods].sort(), ["getEpochInfo", "getMultipleAccounts", "getSlot"]);
});

test("live snapshot: keyless only; Drift / dSOL refused in the writer config and in a fetched document; stale / future documents refused", async () => {
  const armedEnv = { SOL_JITO_LIVE_ARMED: "1", APEX_SOL_PRIVATE_KEY: "k", SOL_JITO_AUTH_UUID: "u" };
  assert.throws(() => createLiveSnapshotRefreshSource({ env: armedEnv, writerConfig: writerConfig(), snapshotFetcher: async () => ({}) }), LiveArmViolationError);
  assert.throws(() => createLiveSnapshotRefreshSource({ env: { ...ENV0, SOL_JITO_AUTH_UUID: "u" }, writerConfig: writerConfig(), snapshotFetcher: async () => ({}) }), LiveArmViolationError);
  assert.throws(() => createLiveSnapshotRefreshSource({ env: { SOL_JITO_LIVE_ARMED: "1" }, writerConfig: writerConfig(), snapshotFetcher: async () => ({}) }), LiveArmViolationError);
  const scanner = deriveScannerEnv(armedEnv);
  assert.ok(createLiveSnapshotRefreshSource({ env: scanner, writerConfig: writerConfig(), snapshotFetcher: async () => ({}) }));
  const dsolCfg = writerConfig();
  dsolCfg.lsts[0].lstSymbol = "dSOL";
  assert.throws(() => createLiveSnapshotRefreshSource({ env: ENV0, writerConfig: dsolCfg, snapshotFetcher: async () => ({}) }), { code: "BLOCKED_PROTOCOL_DRIFT" });

  const now = 50_000;
  const docs = {
    drift: { ...whaleDoc({ asOfMs: now }), lsts: [{ ...whaleDoc().lsts[0], lstMint: DSOL_MINT }] },
    driftCross: whaleDoc({ asOfMs: now, crossPools: [{ address: ADDR.cross, dexVenue: "orca_whirlpool", kind: "clmm", tokenA: "JitoSOL", tokenB: "dSOL", slot: "5" }] }),
    stale: whaleDoc({ asOfMs: now - 5_000 }),
    future: whaleDoc({ asOfMs: now + 5_000 }),
    skew: { ...whaleDoc({ asOfMs: now }), slotSpread: "7" },
    ok: whaleDoc({ asOfMs: now }),
  };
  assert.equal(liveSnapshotNamesDrift(docs.drift), true);
  assert.equal(liveSnapshotNamesDrift(docs.ok), false);
  const expect = { drift: "BLOCKED_PROTOCOL_DRIFT", driftCross: "BLOCKED_PROTOCOL_DRIFT", stale: "SNAPSHOT_STALE", future: "SNAPSHOT_FUTURE_DATED", skew: "SNAPSHOT_SLOT_SKEW" };
  for (const [name, reason] of Object.entries(expect)) {
    const src = createLiveSnapshotRefreshSource({ env: ENV0, writerConfig: writerConfig(), snapshotFetcher: async () => docs[name], maxAgeMs: 2_000 });
    assert.equal((await src.readSnapshot({ nowMs: now })).reason, reason, name);
  }
  // A typed refusal from the fetcher keeps its stable code; an untyped error maps to LIVE_SNAPSHOT_FETCH_FAILED.
  const typed = createLiveSnapshotRefreshSource({ env: ENV0, writerConfig: writerConfig(), snapshotFetcher: async () => { throw new W.SnapshotRefusal("SNAPSHOT_SLOT_SKEW", "x"); } });
  assert.equal((await typed.readSnapshot({ nowMs: now })).reason, "SNAPSHOT_SLOT_SKEW");
  const untyped = createLiveSnapshotRefreshSource({ env: ENV0, writerConfig: writerConfig(), snapshotFetcher: async () => { throw new Error("socket https://secret.rpc/?api-key=abc"); } });
  const u = await untyped.readSnapshot({ nowMs: now });
  assert.equal(u.reason, "LIVE_SNAPSHOT_FETCH_FAILED");
  assert.ok(!u.detail.includes("abc"), "RPC URL credentials are redacted");
});

test("live snapshot: producer prices the fresh document in memory and the snapshot file is written atomically (LF, 0 CR)", async (t) => {
  const dir = tmp(t);
  const file = path.join(dir, "pool_snapshot.json");
  const cfgFile = path.join(dir, "writer_config.json");
  fs.writeFileSync(cfgFile, JSON.stringify(writerConfig()));
  const env = {
    ...ENV0,
    SOL_JITO_LIVE_SNAPSHOT_CONFIG_FILE: cfgFile,
    SOL_JITO_POOL_SNAPSHOT_FILE: file,
    SOL_JITO_PRODUCER_MAX_BORROW_LAMPORTS: (20_000n * SOL).toString(),
    SOL_JITO_PRODUCER_BORROW_STEP_LAMPORTS: (SOL / 10n).toString(),
  };
  const fetched = [];
  const producer = createRunnerOpportunityProducer({
    env,
    snapshotFetcher: async ({ nowMs, config }) => {
      fetched.push(config.reserve.address);
      return whaleDoc({ asOfMs: nowMs });
    },
  });
  assert.equal(producer.sourceKind, "live_rpc");
  const res = await producer.produce({ headSlot: HEAD, nowMs: 77_000, jitoConfig: JITO });
  assert.equal(res.ok, true);
  assert.equal(res.triangularProducedCount, 3);
  assert.deepEqual(fetched, [pk("reserve")], "the fetcher gets the validated writer config");
  const written = fs.readFileSync(file);
  assert.equal(written.includes(0x0d), false, "LF only");
  assert.equal(JSON.parse(written.toString("utf8")).asOfMs, 77_000);
  assert.equal(producer.latestSnapshot().asOfMs, 77_000);
  const summary = producer.statusSummary();
  assert.equal(summary.snapshotSource.ok, 1);
  assert.equal(summary.snapshotSource.writes, 1);
  assert.equal(summary.triangularProducedCount, 3);
  assert.ok(!JSON.stringify(summary).includes(dir), "no host path in telemetry");
  // The file source reads back exactly what was written (same producer result).
  const fileProducer = createRunnerOpportunityProducer({ env: { ...env, SOL_JITO_LIVE_SNAPSHOT_CONFIG_FILE: "" } });
  assert.equal(fileProducer.sourceKind, "file");
  const viaFile = await fileProducer.produce({ headSlot: HEAD, nowMs: 77_500, jitoConfig: JITO });
  assert.deepEqual(viaFile.triangularOpportunities, res.triangularOpportunities);
  // A failed refresh clears the latest document (the fee reader then fails closed) and never throws.
  const failing = createRunnerOpportunityProducer({ env: { ...env, SOL_JITO_POOL_SNAPSHOT_FILE: "" }, snapshotFetcher: async () => { throw new W.SnapshotRefusal("SNAPSHOT_STALE"); } });
  const f = await failing.produce({ headSlot: HEAD, nowMs: 1, jitoConfig: JITO });
  assert.equal(f.ok, false);
  assert.equal(f.reason, "SNAPSHOT_STALE");
  assert.equal(failing.latestSnapshot(), null);
  assert.equal(failing.statusSummary().snapshotSource.reasonCounts.SNAPSHOT_STALE, 1);
  // A Drift writer config refuses the producer outright (fail closed at startup).
  const driftCfg = path.join(dir, "drift.json");
  fs.writeFileSync(driftCfg, JSON.stringify({ ...writerConfig(), lsts: [{ ...writerConfig().lsts[0], lstSymbol: "dSOL" }] }));
  assert.throws(() => createRunnerOpportunityProducer({ env: { ...env, SOL_JITO_LIVE_SNAPSHOT_CONFIG_FILE: driftCfg } }), { code: "BLOCKED_PROTOCOL_DRIFT" });
});

// =============================================================================
// 4. Snapshot-backed SOLJITO-8 klendFlashFeeReader (closes PR #707 P2-1)
// =============================================================================

test("klendFlashFeeReader: answers from the fresh snapshot and fails closed on missing / stale / mismatched telemetry", async () => {
  let now = 100_000;
  // 0.9 bp on chain (floor of 2^60 * 0.9 / 10,000): its whole-bp ceiling is 1, within the configured 1 bp.
  const sfSubBp = ((1n << 60n) * 9n) / 100_000n;
  let doc = whaleDoc({ asOfMs: now });
  doc.kaminoWsolReserve.flashLoanFeeSf = sfSubBp.toString();
  const reader = createSnapshotKlendFlashFeeReader({ latestSnapshot: () => doc, maxAgeMs: 2_000, nowFn: () => now });
  const fee = await reader({ reserve: ADDR.reserve });
  assert.equal(fee.flashLoanFeeSf, sfSubBp);
  assert.equal(fee.source, "live_pool_snapshot");
  // SOLJITO-8 is now genuinely enforced: the executor's floor refuses a fee above the configured bps / a disabled reserve.
  const floor = (sf, flashFeeBps = "1") =>
    flashArbRequiredOut({ borrowLamports: 100n * SOL, flashFeeBps, onchainFlashLoanFeeSf: sf, tipLamports: 10_000n, computeUnitLimit: 400_000n, microLamportsPerCu: 0n, minProfitLamports: 50_000n });
  assert.equal(floor(fee.flashLoanFeeSf).ok, true);
  doc = whaleDoc({ asOfMs: now, flashBp: 3n });
  assert.equal(floor((await reader({ reserve: ADDR.reserve })).flashLoanFeeSf).reason, "KLEND_FLASH_FEE_EXCEEDS_CONFIG");
  doc = whaleDoc({ asOfMs: now });
  doc.kaminoWsolReserve.flashLoanFeeSf = KAMINO_U64_MAX.toString();
  assert.equal(floor((await reader({ reserve: ADDR.reserve })).flashLoanFeeSf).reason, "KLEND_FLASH_LOAN_DISABLED");

  const code = async (fn) => {
    try {
      await fn();
      return "OK";
    } catch (err) {
      assert.equal(err.name, "LiveExecutionRefusal");
      return err.code;
    }
  };
  doc = whaleDoc({ asOfMs: now });
  assert.equal(await code(() => reader({ reserve: "SomeOtherReserve1111111111111111111111111" })), "KLEND_FEE_TELEMETRY_MISSING");
  assert.equal(await code(() => reader({})), "KLEND_FEE_TELEMETRY_MISSING", "an unidentified reserve is never matched");
  delete doc.kaminoWsolReserve.flashLoanFeeSf;
  assert.equal(await code(() => reader({ reserve: ADDR.reserve })), "KLEND_FEE_TELEMETRY_MISSING");
  doc = whaleDoc({ asOfMs: now });
  doc.kaminoWsolReserve.lendingMarket = "NotKaminoMain1111111111111111111111111111";
  assert.equal(await code(() => reader({ reserve: ADDR.reserve })), "KLEND_FEE_TELEMETRY_MISSING");
  doc = whaleDoc({ asOfMs: now });
  now += 2_001;
  assert.equal(await code(() => reader({ reserve: ADDR.reserve })), "SNAPSHOT_STALE");
  doc = null;
  assert.equal(await code(() => reader({ reserve: ADDR.reserve })), "KLEND_FEE_TELEMETRY_MISSING");
  assert.throws(() => createSnapshotKlendFlashFeeReader({ latestSnapshot: null, maxAgeMs: 2_000 }), TypeError);
});

// =============================================================================
// 5. Runner end to end (armed --once, fake runtime): live refresh -> producer -> runtime with the fee reader wired
// =============================================================================

function fakeLive() {
  const calls = [];
  return {
    calls,
    released: 0,
    async runCycle({ candidates = [] }) {
      calls.push(candidates.map((c) => c.opportunityId ?? c.obligationId));
      return { candidates: candidates.length, submitted: 0, results: [], reconciled: { checked: 0 } };
    },
    statusFields() {
      return { mode: "LIVE_ARMED_ATOMIC", liveArmed: true, liveBroadcastCapable: true, broadcastsAttempted: 0, live: { fake: true } };
    },
    release() {
      this.released += 1;
    },
    start() {
      return this;
    },
  };
}

function fakeHeadFetch() {
  const methods = [];
  const results = {
    getSlot: Number(HEAD),
    getBlockHeight: 289_500_044,
    getLatestBlockhash: { context: { slot: Number(HEAD) }, value: { blockhash: "FakeBlockhash1111111111111111111111111111111", lastValidBlockHeight: 289_500_194 } },
    getRecentPrioritizationFees: [{ slot: Number(HEAD) - 1, prioritizationFee: 25_000 }],
  };
  return {
    methods,
    async fetch(_url, init) {
      const body = JSON.parse(init.body);
      methods.push(body.method);
      if (!(body.method in results)) throw new Error(`unexpected RPC ${body.method}`);
      return { ok: true, status: 200, headers: { get: () => null }, json: async () => ({ jsonrpc: "2.0", id: body.id, result: results[body.method] }) };
    },
  };
}

test("runner armed --once: keyless live refresh feeds the producer, the runtime gets the snapshot-backed klendFlashFeeReader", async (t) => {
  const dir = tmp(t);
  const cfgFile = path.join(dir, "writer_config.json");
  const snapFile = path.join(dir, "pool_snapshot.json");
  fs.writeFileSync(cfgFile, JSON.stringify(writerConfig()));
  const env = {
    SOL_JITO_LIVE_ARMED: "1",
    APEX_SOL_PRIVATE_KEY: "never-read-by-the-stub-runtime",
    SOL_JITO_AUTH_UUID: "never-seen-by-the-snapshot",
    SOL_RPC_PRIMARY_URL: "https://rpc.fake-solana.test/",
    SOL_RPC_FALLBACK_URL: "https://rpc-backup.fake-solana-b.test/",
    SOL_JITO_LIVE_SNAPSHOT_CONFIG_FILE: cfgFile,
    SOL_JITO_POOL_SNAPSHOT_FILE: snapFile,
  };
  let runtimeArgs = null;
  const fetcherCalls = [];
  const live = fakeLive();
  const res = await solMain(["--once", "--state-dir", dir], env, {
    createRuntime: async (args) => {
      runtimeArgs = args;
      return live;
    },
    snapshotFetcher: async (args) => {
      fetcherCalls.push(Object.keys(args).sort());
      return whaleDoc({ asOfMs: args.nowMs });
    },
    loadKernels: async () => ({}),
    fetchImpl: fakeHeadFetch().fetch,
    stdout: () => {},
    stderr: () => {},
  });
  assert.equal(res.ok, true);
  assert.deepEqual(fetcherCalls, [["config", "nowMs"]], "the fetcher only ever sees the writer config and a clock");
  assert.equal(typeof runtimeArgs.klendFlashFeeReader, "function", "SOLJITO-8 reader wired (no longer null)");
  const fee = await runtimeArgs.klendFlashFeeReader({ reserve: ADDR.reserve });
  assert.equal(fee.flashLoanFeeSf, kaminoFlashFeeSfFromBp(1n));
  await assert.rejects(runtimeArgs.klendFlashFeeReader({ reserve: pk("other") }), { code: "KLEND_FEE_TELEMETRY_MISSING" });
  const lp = res.status.liveProducer;
  assert.equal(lp.sourceKind, "live_rpc");
  assert.equal(lp.snapshotSource.ok, 1);
  assert.equal(lp.triangularThisCycle, 3, "shadow 3-hop candidates reported (default 50 SOL borrow cap)");
  assert.deepEqual(live.calls, [[]], "3-hop shadow candidates never reach the live runtime; no 2-hop edge this cycle");
  assert.ok(fs.existsSync(snapFile), "snapshot written atomically for other readers");
  assert.equal(live.released, 1);
  assert.ok(!JSON.stringify(res.status, (_k, v) => (typeof v === "bigint" ? v.toString() : v)).includes("never-"), "no key material in status");

  // SOL_JITO_KLEND_FEE_FROM_SNAPSHOT=0 opts out; an invalid value refuses before the runtime is built.
  let args2 = null;
  await solMain(["--once", "--state-dir", dir], { ...env, SOL_JITO_KLEND_FEE_FROM_SNAPSHOT: "0" }, {
    createRuntime: async (a) => {
      args2 = a;
      return fakeLive();
    },
    snapshotFetcher: async ({ nowMs }) => whaleDoc({ asOfMs: nowMs }),
    loadKernels: async () => ({}),
    fetchImpl: fakeHeadFetch().fetch,
    stdout: () => {},
    stderr: () => {},
  });
  assert.equal(args2.klendFlashFeeReader, null);
  let built = 0;
  const bad = await solMain(["--once", "--state-dir", dir], { ...env, SOL_JITO_KLEND_FEE_FROM_SNAPSHOT: "maybe" }, {
    createRuntime: async () => {
      built += 1;
      return fakeLive();
    },
    snapshotFetcher: async ({ nowMs }) => whaleDoc({ asOfMs: nowMs }),
    stderr: () => {},
  });
  assert.equal(bad.exitCode, 2);
  assert.equal(built, 0);

  // Without any snapshot source the runtime keeps the pre-W68 null reader (behaviour unchanged).
  let args3 = null;
  await solMain(["--once", "--state-dir", dir], {
    SOL_JITO_LIVE_ARMED: "1",
    APEX_SOL_PRIVATE_KEY: "x",
    SOL_RPC_PRIMARY_URL: "https://rpc.fake-solana.test/",
    SOL_RPC_FALLBACK_URL: "https://rpc-backup.fake-solana-b.test/",
  }, {
    createRuntime: async (a) => {
      args3 = a;
      return fakeLive();
    },
    loadKernels: async () => ({}),
    fetchImpl: fakeHeadFetch().fetch,
    stdout: () => {},
    stderr: () => {},
  });
  assert.equal(args3.klendFlashFeeReader, null);
  process.exitCode = 0;
});

// =============================================================================
// 6. Review fixes (Gemini adversarial review of 9c9aa9a3): P1-1 .. P1-3, P2-1 .. P2-3
// =============================================================================

const REVIEW_SRC = (docs) => {
  let i = 0;
  return { kind: "scripted", async readSnapshot() { const d = docs[Math.min(i, docs.length - 1)]; i += 1; return d; } };
};

test("P1-1: a slot-stale / future / malformed snapshot is never exposed to the fee reader; the reader checks schema and slots", async () => {
  const good = whaleDoc({ asOfMs: 1_000 });
  const stale = whaleDoc({ asOfMs: 1_000 });
  stale.slot = (HEAD - 500n).toString();
  const future = whaleDoc({ asOfMs: 1_000 });
  future.kaminoWsolReserve.slot = (HEAD + 5n).toString();
  const malformed = { ...whaleDoc({ asOfMs: 1_000 }), schema: "something.else" };
  const producer = P.createLiveOpportunityProducer({
    source: REVIEW_SRC([good, stale, good, future, good, malformed].map((doc) => ({ ok: true, reason: "OK", doc }))),
    config: bigConfig(),
    env: ENV0,
  });
  const seen = [];
  for (let k = 0; k < 6; k += 1) {
    const r = await producer.produce({ headSlot: HEAD, nowMs: 1_000, jitoConfig: JITO });
    seen.push([r.ok ? "OK" : r.reason, producer.latestSnapshot() === null ? null : "doc", producer.latestHeadSlot()]);
  }
  assert.deepEqual(seen, [
    ["OK", "doc", HEAD],
    ["STALE_SLOT", null, null],
    ["OK", "doc", HEAD],
    ["FUTURE_SLOT_SKEW", null, null],
    ["OK", "doc", HEAD],
    ["POOL_SNAPSHOT_INVALID", null, null],
  ]);

  // The reader re-checks schema, both slots and (with a head) their lag, independently of the producer.
  let doc = whaleDoc({ asOfMs: 5_000 });
  let head = HEAD;
  const reader = createSnapshotKlendFlashFeeReader({ latestSnapshot: () => doc, latestHeadSlot: () => head, maxSlotLag: 10n, maxAgeMs: 2_000, nowFn: () => 5_000 });
  assert.ok((await reader({ reserve: ADDR.reserve })).flashLoanFeeSf > 0n);
  const code = (p) => p.then(() => "OK", (e) => e.code);
  doc = { ...whaleDoc({ asOfMs: 5_000 }), schema: "apex.other.v1" };
  assert.equal(await code(reader({ reserve: ADDR.reserve })), "KLEND_FEE_TELEMETRY_MISSING");
  for (const [field, value] of [["slot", "0"], ["slot", "-5"], ["slot", "abc"]]) {
    doc = whaleDoc({ asOfMs: 5_000 });
    doc[field] = value;
    assert.equal(await code(reader({ reserve: ADDR.reserve })), "KLEND_FEE_TELEMETRY_MISSING", `${field}=${value}`);
  }
  doc = whaleDoc({ asOfMs: 5_000 });
  delete doc.kaminoWsolReserve.slot;
  assert.equal(await code(reader({ reserve: ADDR.reserve })), "KLEND_FEE_TELEMETRY_MISSING");
  doc = whaleDoc({ asOfMs: 5_000 });
  doc.kaminoWsolReserve.slot = (HEAD - 50n).toString();
  assert.equal(await code(reader({ reserve: ADDR.reserve })), "SNAPSHOT_STALE", "reserve slot lag beyond maxSlotLag");
  doc = whaleDoc({ asOfMs: 5_000 });
  head = HEAD - 20n;
  assert.equal(await code(reader({ reserve: ADDR.reserve })), "SNAPSHOT_STALE", "snapshot slot ahead of the head");
});

test("P1-2: a +1 slot tick during the live fetch still produces; a snapshot ahead of its own head or far ahead of the scan is refused", async () => {
  const tick = whaleDoc({ asOfMs: 9_000 });
  tick.slot = (HEAD + 1n).toString();
  tick.headSlot = (HEAD + 1n).toString();
  const mk = (doc) =>
    createRunnerOpportunityProducer({
      env: { ...ENV0, SOL_JITO_PRODUCER_MAX_BORROW_LAMPORTS: (20_000n * SOL).toString(), SOL_JITO_PRODUCER_BORROW_STEP_LAMPORTS: (SOL / 10n).toString() },
      writerConfig: writerConfig(),
      snapshotFetcher: async () => doc,
    });
  const ok = await mk(tick).produce({ headSlot: HEAD, nowMs: 9_000, jitoConfig: JITO });
  assert.equal(ok.ok, true, ok.reason);
  assert.equal(ok.headSlot, HEAD + 1n, "priced against the snapshot's verified head");
  assert.equal(ok.triangularProducedCount, 3);
  // The race the fix closes: the same document without its head is a FUTURE_SLOT_SKEW against the pre-fetch head.
  const raced = { ...tick };
  delete raced.headSlot;
  assert.equal((await mk(raced).produce({ headSlot: HEAD, nowMs: 9_000, jitoConfig: JITO })).reason, "FUTURE_SLOT_SKEW");
  // Strict: snapshot slot above its own head is refused by the source.
  const ahead = { ...tick, slot: (HEAD + 3n).toString(), headSlot: (HEAD + 2n).toString() };
  const r1 = await mk(ahead).produce({ headSlot: HEAD, nowMs: 9_000, jitoConfig: JITO });
  assert.equal(r1.reason, "SNAPSHOT_SLOT_SKEW");
  // A snapshot head more than maxSlotLag past the scan head is never trusted.
  const lying = { ...tick, headSlot: (HEAD + 50n).toString() };
  const r2 = await mk(lying).produce({ headSlot: HEAD, nowMs: 9_000, jitoConfig: { ...JITO, maxSlotLag: 10n } });
  assert.equal(r2.reason, "FUTURE_SLOT_SKEW");
});

/** Armed --once harness: fake runtime that records every runCycle jitoConfig and candidate. */
function recordingLive() {
  const live = fakeLive();
  live.configs = [];
  live.cands = [];
  const run = live.runCycle;
  live.runCycle = async (args) => {
    live.configs.push(args.jitoConfig);
    live.cands.push(...(args.candidates ?? []));
    return run.call(live, args);
  };
  return live;
}

async function armedOnce(t, { env = {}, doc, nowFn = undefined }) {
  const dir = tmp(t);
  const cfgFile = path.join(dir, "writer_config.json");
  fs.writeFileSync(cfgFile, JSON.stringify(writerConfig()));
  const live = recordingLive();
  const fetched = [];
  const res = await solMain(["--once", "--state-dir", dir], {
    SOL_JITO_LIVE_ARMED: "1",
    APEX_SOL_PRIVATE_KEY: "never-read",
    SOL_RPC_PRIMARY_URL: "https://rpc.fake-solana.test/",
    SOL_RPC_FALLBACK_URL: "https://rpc-backup.fake-solana-b.test/",
    SOL_JITO_LIVE_SNAPSHOT_CONFIG_FILE: cfgFile,
    ...env,
  }, {
    createRuntime: async () => live,
    snapshotFetcher: async ({ nowMs }) => {
      fetched.push(nowMs);
      return { ...doc, asOfMs: nowMs };
    },
    loadKernels: async () => ({}),
    fetchImpl: fakeHeadFetch().fetch,
    ...(nowFn ? { nowFn } : {}),
    stdout: () => {},
    stderr: () => {},
  });
  process.exitCode = 0;
  return { res, live, fetched };
}

/** 2-hop DISCOUNT doc with a live-writer head one slot past the scan head (the P1-2 race). */
function tickDiscountDoc(dexPx, { liquidity = 10_000_000_000_000n } = {}) {
  const doc = discountDoc(dexPx);
  doc.lsts[0].pools[0].buy = clmmView((SOL * SOL) / dexPx, liquidity);
  doc.slot = (HEAD + 1n).toString();
  doc.headSlot = (HEAD + 1n).toString();
  return doc;
}

test("P1-2 end to end: the +1 tick candidate reaches the live runtime; P2-3: deps.nowFn drives the scan clock", async (t) => {
  const fixed = Date.now();
  const { res, live, fetched } = await armedOnce(t, { doc: tickDiscountDoc(1_157_800_000n), nowFn: () => fixed });
  assert.equal(res.ok, true);
  assert.equal(res.status.liveProducer.ok, true, res.status.liveProducer.reason);
  assert.equal(res.status.liveProducer.headSlot, String(HEAD + 1n));
  assert.equal(live.cands.length, 1, "the producer's candidate passed the scanner at the reconciled head");
  assert.deepEqual(fetched, [fixed], "scanArgs carries deps.nowFn");
  assert.equal(live.configs[0].currentSlot, HEAD + 1n);
});

test("P1-3: SOL_JITO_PRODUCER_DYNAMIC_TIP=1 -> thin arb accepted, executor re-bids (recalibrateTip), fat arb tip capped at 5 SOL", async (t) => {
  // Thin: the legacy P75 urgency floor refuses it; under the dynamic auction it reaches the runtime with recalibrateTip.
  const thinLegacy = await armedOnce(t, { doc: tickDiscountDoc(1_159_800_000n) });
  assert.equal(thinLegacy.live.cands.length, 0, "legacy scanner bid refuses the thin arb");
  assert.ok(thinLegacy.live.configs.every((c) => c.recalibrateTip !== true), "default path unchanged");
  const thin = await armedOnce(t, { doc: tickDiscountDoc(1_159_800_000n), env: { SOL_JITO_PRODUCER_DYNAMIC_TIP: "1" } });
  assert.equal(thin.live.cands.length, 1, "dynamic: the thin arb is executable");
  const cfg0 = thin.live.configs[0];
  assert.equal(cfg0.recalibrateTip, true);
  assert.deepEqual([cfg0.tipFloorP50Lamports, cfg0.tipFloorP75Lamports, cfg0.tipFloorP95Lamports], [15_000n, 60_000n, 250_000n], "live percentiles reach the executor");
  // The executor's re-bid for that candidate (same function, same inputs) keeps net >= minProfit.
  const cand = thin.live.cands[0];
  const bid = calibrateFlashArbTipLamports({
    grossProfitBeforeTipLamports: cand.grossProfitLamports - 5_000n - (400_000n * cfg0.microLamportsPerCu + 999_999n) / 1_000_000n,
    minNetProfitLamports: cfg0.minProfitLamports,
    tipFloorP50Lamports: cfg0.tipFloorP50Lamports,
    tipFloorP75Lamports: cfg0.tipFloorP75Lamports,
    tipFloorP95Lamports: cfg0.tipFloorP95Lamports,
    targetShareBps: cfg0.targetTipShareBp,
  });
  assert.equal(bid.ok, true, bid.reason);

  // Fat: the scanner's own share bid is capped at 5 SOL (or SOL_JITO_MAX_TIP_LAMPORTS when lower) under the dynamic auction.
  const config = P.loadProducerConfig({ SOL_JITO_PRODUCER_MAX_BORROW_LAMPORTS: (2_000n * SOL).toString(), SOL_JITO_PRODUCER_BORROW_STEP_LAMPORTS: SOL.toString() });
  const fatDoc = discountDoc(1_100_000_000n);
  fatDoc.lsts[0].pools[0].buy = clmmView((SOL * SOL) / 1_100_000_000n, 400_000_000_000_000n);
  const produced = P.produceFromSnapshot({ doc: fatDoc, headSlot: HEAD, config, jitoConfig: JITO });
  assert.equal(produced.producedCount, 1);
  // W68 #766: with execution-time re-sizing on (the default) a producer candidate above the 50 SOL cap is refused at scan;
  // this tip-cap check runs the fat (> 50 SOL) arb with re-sizing off, where only the operator's cap would bound it.
  assert.ok(produced.lstOpportunities[0].borrowSolLamports > 50n * SOL, "the fat arb borrows above the re-size cap");
  const capped = scanLstClmmOpportunities(produced.lstOpportunities, { ...loadRunnerConfig(ENV0).jitoConfig, currentSlot: HEAD });
  assert.equal(capped.best, null);
  assert.equal(capped.results[0].reason, "BORROW_EXCEEDS_CAP");
  const runnerJito = { ...loadRunnerConfig(ENV0).jitoConfig, currentSlot: HEAD, resizeBorrow: false };
  const legacy = scanLstClmmOpportunities(produced.lstOpportunities, runnerJito).best;
  const dyn = scanLstClmmOpportunities(produced.lstOpportunities, dynamicTipScanConfig(runnerJito)).best;
  assert.ok(legacy.jito.optimalTipLamports > DEFAULT_FLASH_MAX_TIP_LAMPORTS, `legacy over-tips: ${legacy.jito.optimalTipLamports}`);
  assert.equal(dyn.jito.optimalTipLamports, DEFAULT_FLASH_MAX_TIP_LAMPORTS);
  assert.ok(dyn.netProfitLamports > legacy.netProfitLamports);
  const lower = scanLstClmmOpportunities(produced.lstOpportunities, dynamicTipScanConfig({ ...runnerJito, maxTipLamports: 2_000_000_000n })).best;
  assert.equal(lower.jito.optimalTipLamports, 2_000_000_000n, "a lower SOL_JITO_MAX_TIP_LAMPORTS still wins");
  const executorBid = calibrateFlashArbTipLamports({ grossProfitBeforeTipLamports: dyn.grossProfitLamports, minNetProfitLamports: 50_000n });
  assert.equal(executorBid.tipLamports, DEFAULT_FLASH_MAX_TIP_LAMPORTS, "the executor re-bid is capped at 5 SOL too");
});

test("P2-1: an unsafe snapshot write target fails the cycle closed; a symlinked writer config is refused", async (t) => {
  const unsafe = createLiveSnapshotRefreshSource({
    env: ENV0,
    writerConfig: writerConfig(),
    snapshotFetcher: async ({ nowMs }) => whaleDoc({ asOfMs: nowMs }),
    writeFile: "ignored-by-the-fake-writer.json",
    writeAtomic: () => {
      throw new W.SnapshotRefusal("SNAPSHOT_PATH_UNSAFE");
    },
  });
  const r = await unsafe.readSnapshot({ nowMs: 4_000 });
  assert.equal(r.ok, false);
  assert.equal(r.reason, "SNAPSHOT_PATH_UNSAFE");
  assert.equal(unsafe.statusSummary().writeErrors, 1);
  // Any other write error is telemetry only: the validated document still prices in memory.
  const flaky = createLiveSnapshotRefreshSource({
    env: ENV0,
    writerConfig: writerConfig(),
    snapshotFetcher: async ({ nowMs }) => whaleDoc({ asOfMs: nowMs }),
    writeFile: "x.json",
    writeAtomic: () => {
      throw Object.assign(new Error("disk full"), { code: "ENOSPC" });
    },
  });
  assert.equal((await flaky.readSnapshot({ nowMs: 4_000 })).ok, true);

  // Real atomic writer against a symlinked target (skipped where the OS refuses unprivileged symlinks).
  const dir = tmp(t);
  const real = path.join(dir, "real.json");
  const link = path.join(dir, "link.json");
  fs.writeFileSync(real, "{}");
  let linked = true;
  try {
    fs.symlinkSync(real, link, "file");
  } catch {
    linked = false;
  }
  if (linked) {
    const viaLink = createLiveSnapshotRefreshSource({ env: ENV0, writerConfig: writerConfig(), snapshotFetcher: async ({ nowMs }) => whaleDoc({ asOfMs: nowMs }), writeFile: link });
    assert.equal((await viaLink.readSnapshot({ nowMs: 4_000 })).reason, "SNAPSHOT_PATH_UNSAFE");
    fs.writeFileSync(real, JSON.stringify(writerConfig()));
    assert.throws(() => createRunnerOpportunityProducer({ env: { ...ENV0, SOL_JITO_LIVE_SNAPSHOT_CONFIG_FILE: link } }), /symlinks refused/);
  }
  // Same refusal through an injected fs (always runs).
  const fakeFs = {
    lstatSync: () => ({ isSymbolicLink: () => true, isFile: () => false, size: 10 }),
    readFileSync: () => {
      throw new Error("must not be read");
    },
  };
  assert.throws(() => createRunnerOpportunityProducer({ env: { ...ENV0, SOL_JITO_LIVE_SNAPSHOT_CONFIG_FILE: "cfg.json" }, fsImpl: fakeFs }), /symlinks refused/);
  const dirFs = { ...fakeFs, lstatSync: () => ({ isSymbolicLink: () => false, isFile: () => false, size: 10 }) };
  assert.throws(() => createRunnerOpportunityProducer({ env: { ...ENV0, SOL_JITO_LIVE_SNAPSHOT_CONFIG_FILE: "cfg.json" }, fsImpl: dirFs }), RangeError);
});

test("P2-2: a 3-hop cycle above Solana's 1,400,000 CU transaction limit is refused (CU_LIMIT_EXCEEDED)", () => {
  const doc = whaleDoc();
  doc.crossPools[0].computeUnits = "1000000";
  const r = P.produceFromSnapshot({ doc, headSlot: HEAD, config: bigConfig(), jitoConfig: JITO });
  assert.equal(r.triangularProducedCount, 0);
  assert.equal(r.rejections.counts.CU_LIMIT_EXCEEDED, 3);
  const fits = whaleDoc();
  fits.crossPools[0].computeUnits = "500000";
  const ok = P.produceFromSnapshot({ doc: fits, headSlot: HEAD, config: bigConfig(), jitoConfig: JITO });
  assert.ok(ok.triangularProducedCount >= 1);
  for (const o of ok.triangularOpportunities) assert.ok(o.computeUnits <= P.SOL_MAX_TX_COMPUTE_UNITS);
});

test("P2-3: partial explicit tip percentiles are never overwritten; dSOL refused in 2-hop snapshots; equal ids dedupe deterministically", async () => {
  const doc = discountDoc(1_157_800_000n);
  const producer = createRunnerOpportunityProducer({ env: { ...ENV0, SOL_JITO_PRODUCER_DYNAMIC_TIP: "1" }, source: P.createStaticPoolSnapshotSource(doc) });
  const runnerJito = { ...JITO, tipFloorP50Lamports: 15_000n, tipFloorP75Lamports: 60_000n, tipFloorP95Lamports: 250_000n };
  const partial = await producer.produce({ headSlot: HEAD, jitoConfig: { ...runnerJito, jitoTipFloorP75Lamports: 70_000n } });
  assert.equal(partial.producedCount, 0);
  assert.ok(partial.rejections.counts.INVALID_PRODUCER_CONFIG >= 1, "partial P75 refused, not silently replaced");
  const full = await producer.produce({ headSlot: HEAD, jitoConfig: runnerJito });
  assert.equal(full.producedCount, 1);

  // dSOL in a file / static 2-hop snapshot, by symbol or by mint.
  for (const lst of [{ lstSymbol: "dSOL" }, { lstSymbol: "JitoSOL", lstMint: DSOL_MINT }]) {
    const d = discountDoc(1_157_800_000n);
    d.lsts[0] = { ...d.lsts[0], ...lst };
    const r = P.produceFromSnapshot({ doc: d, headSlot: HEAD, config: P.loadProducerConfig({}), jitoConfig: JITO });
    assert.equal(r.producedCount, 0, JSON.stringify(lst));
    assert.equal(r.rejections.counts.BLOCKED_PROTOCOL_DRIFT, 1, JSON.stringify(lst));
  }

  // Two cross pools whose ids collide (same 8-char tag, identical views): one survives, the duplicate is counted.
  const dup = whaleDoc();
  dup.crossPools.push({ ...dup.crossPools[0], address: `${ADDR.cross.slice(0, 8)}ZZZZ${ADDR.cross.slice(12)}` });
  const r = P.produceFromSnapshot({ doc: dup, headSlot: HEAD, config: bigConfig(), jitoConfig: JITO });
  const ids = r.triangularOpportunities.map((o) => o.opportunityId);
  assert.equal(new Set(ids).size, ids.length);
  assert.ok(r.rejections.counts.DUPLICATE_OPPORTUNITY_ID >= 1);
  const again = P.produceFromSnapshot({ doc: dup, headSlot: HEAD, config: bigConfig(), jitoConfig: JITO });
  assert.deepEqual(again.triangularOpportunities, r.triangularOpportunities);
});
