// Wave 67-Max (Pure Lane B) — Sui zero-contract hot-potato flashloan optimizer,
// cross-DEX CLMM + DeepBook V3 split-execution solver, congestion-aware gas bidding,
// N=16 parallel lane scheduler, and PR #686 P2-1/P2-2 safety regressions.
// 100% offline, disarmed by default (SUI_MEV_LIVE_ARMED=0), zero network calls, zero key reads.

import assert from 'node:assert/strict';
import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';

import {
  LIVE_BROADCAST_CAPABLE,
  Q64_ONE,
  Q96_ONE,
  SUI_FLASHLOAN_LENDERS,
  computeCongestionAwareGasBid,
  computeFlashloanFee,
  normalizeFlashloanLender,
  optimizeSplitExecution,
  optimizeSuiFlashloan,
  quoteMultiHopCycle,
  quoteSuiClmmSwap,
  scheduleParallelGasCoinLanes,
} from '../../sui_flashloan_optimizer.mjs';
import { SUI_MIN_POOL_GAS_RESERVE_MIST, SuiGasCoinPoolN16 } from '../../gas_coin_pool_n16.mjs';
import { decodeTransactionData, decodeTransactionKind, toBase58, u64 } from '../../sui_bcs_ptb.mjs';
import { createSuiEd25519Keypair, suiTransactionDigest } from '../../sui_ed25519_signer.mjs';
import {
  buildFrozenPtbExecutionRequest,
  createLiveSuiSigner,
  createPtbSubmissionSeam,
  createSuiGasTelemetry,
} from '../../ptb_signer_seam.mjs';
import { buildDeepBookLstArbPtb, encodePtb } from '../../ptb_builder.mjs';
import {
  BREAKER_STATE_FILE,
  COIN_QUARANTINES_FILE,
  MAX_ACCOUNTED_QUARANTINES,
  competitiveGasPrice,
  createSuiBreaker,
  createSuiKeeper,
  loadSuiConfig,
  resetBreakerTripState,
} from '../../sui_keeper.mjs';

const INITIAL_MS = 1_800_000_000_000;
const SUI = '0x2::sui::SUI';
const LST = '0x123::lst::LST';
const USDC = '0x124::usdc::USDC';
const KEY = createSuiEd25519Keypair(Buffer.alloc(32, 42));
const TREASURY = '0x' + 'ab'.repeat(32);
const BUDGET = 500_000n;
const GAS_USED = { computationCost: '100000', storageCost: '20000', storageRebate: '10000' };

function makeTempDir(t, prefix = 'w67max-sui-') {
  const dir = mkdtempSync(join(tmpdir(), prefix));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  return dir;
}

/** Deterministic xorshift64* PRNG in pure BigInt for reproducible stress tests. */
function makePrng(seed = 0x5eed_cafe_1234_5678n) {
  let s = seed & ((1n << 64n) - 1n);
  return () => {
    s ^= s >> 12n;
    s ^= (s << 25n) & ((1n << 64n) - 1n);
    s ^= s >> 27n;
    return (s * 2685821657736338717n) & ((1n << 64n) - 1n);
  };
}

/** Helper: scale Q64.64 sqrt price by integer ratio sqrt(num/den) via exact BigInt isqrt. */
function scaledSqrtX64(num, den) {
  // sqrt(num / den) * 2^64 = isqrt(num * 2^128 / den)
  const target = (BigInt(num) << 128n) / BigInt(den);
  let x = 1n << (BigInt(target.toString(2).length + 1) >> 1n);
  while (true) {
    const y = (x + target / x) >> 1n;
    if (y >= x) return x;
    x = y;
  }
}

// =============================================================================
// 1. Global Multi-Lender Hot-Potato Flashloan Selection (Exact BigInt > 2^53)
// =============================================================================

test('deep paid lender (Bucket/NAVI/Scallop) beats shallow 0-bps lender when net profit is strictly higher', () => {
  assert.equal(LIVE_BROADCAST_CAPABLE, false);
  assert.deepEqual(
    Object.keys(SUI_FLASHLOAN_LENDERS),
    ['DEEPBOOK_V3', 'CETUS_FLASH_SWAP', 'BUCKET', 'SCALLOP', 'NAVI'],
  );

  // Two-hop arb: buy underpriced LST on Cetus CLMM (Q64.64, deep liquidity, 2% discount)
  // and redeem 1:1.02 SUI on LST instant-redeem pool.
  // DeepBook V3 (0 bps) only has 5 SUI liquidity; Cetus flash swap (distinct pool, 1 bps) has 8 SUI;
  // Bucket (5 bps) has 400 SUI; NAVI (6 bps) has 600 SUI; Scallop (9 bps) has 1,000 SUI.
  const SUI_UNIT = 1_000_000_000n;
  const legBuy = {
    kind: 'cpmm',
    venue: 'cetus',
    poolId: '0x' + '11'.repeat(32),
    reserveIn: 2_000n * SUI_UNIT,
    reserveOut: 2_080n * SUI_UNIT, // +4% spot edge
    feeBps: 5n,
  };
  const legSell = {
    kind: 'linear',
    venue: 'haedal',
    poolId: '0x' + '22'.repeat(32),
    rateNum: 100n,
    rateDen: 100n,
    feeBps: 0n,
  };

  const lenders = [
    { source: 'DEEPBOOK_V3', liquidity: 5n * SUI_UNIT, feeBps: 0n },
    { source: 'CETUS_FLASH_SWAP', poolId: '0x' + '99'.repeat(32), liquidity: 8n * SUI_UNIT, feeBps: 1n },
    { source: 'BUCKET', liquidity: 400n * SUI_UNIT, feeBps: 5n },
    { source: 'NAVI', liquidity: 600n * SUI_UNIT, feeBps: 6n },
    { source: 'SCALLOP', liquidity: 1_000n * SUI_UNIT, feeBps: 9n },
  ];

  const res = optimizeSuiFlashloan({
    lenders,
    legs: [legBuy, legSell],
    gasCostMist: 2_000_000n,
    minNetProfitMist: 1n,
  });

  assert.equal(res.ok, true);
  assert.equal(res.lendersEvaluated, 5, 'must evaluate ALL 5 lenders, never stopping at first 0-bps lender');
  // Unconstrained peak is around ~38 SUI -> Bucket (5 bps, 400 SUI) beats capped 5/8 SUI lenders AND beats higher-fee NAVI/Scallop!
  assert.equal(res.best.source, 'BUCKET');
  const dbEval = res.evaluatedLenders.find((l) => l.source === 'DEEPBOOK_V3');
  const cetusEval = res.evaluatedLenders.find((l) => l.source === 'CETUS_FLASH_SWAP');
  const naviEval = res.evaluatedLenders.find((l) => l.source === 'NAVI');
  assert.ok(res.best.netProfitMist > dbEval.netProfitMist, 'Bucket net profit strictly exceeds shallow 0-bps DeepBook');
  assert.ok(res.best.netProfitMist > cetusEval.netProfitMist, 'Bucket net profit strictly exceeds shallow 1-bps Cetus');
  assert.ok(res.best.netProfitMist > naviEval.netProfitMist, 'Bucket (5 bps) beats NAVI (6 bps) at unconstrained optimum');
  assert.equal(dbEval.borrowAmount, 5n * SUI_UNIT, 'shallow DeepBook optimizes right up to its liquidity cap');

  // Now shrink Bucket to 10 SUI and NAVI to 15 SUI while Scallop (9 bps) is deep (500 SUI): Scallop must win!
  const resScallop = optimizeSuiFlashloan({
    lenders: [
      { source: 'DEEPBOOK_V3', liquidity: 5n * SUI_UNIT, feeBps: 0n },
      { source: 'BUCKET', liquidity: 10n * SUI_UNIT, feeBps: 5n },
      { source: 'NAVI', liquidity: 15n * SUI_UNIT, feeBps: 6n },
      { source: 'SCALLOP', liquidity: 500n * SUI_UNIT, feeBps: 9n },
    ],
    legs: [legBuy, legSell],
    gasCostMist: 2_000_000n,
  });
  assert.equal(resScallop.ok, true);
  assert.equal(resScallop.best.source, 'SCALLOP');
  assert.ok(resScallop.best.borrowAmount > 15n * SUI_UNIT);
  assert.equal(resScallop.best.flashFee, computeFlashloanFee(resScallop.best.borrowAmount, { feeBps: 9n }));
});

test('equal net profit prefers 0-bps DeepBook V3 over Cetus Flash Swap over Bucket/Scallop/NAVI; exact BigInt > 2^53', () => {
  // Large values strictly above Number.MAX_SAFE_INTEGER (9_007_199_254_740_991)
  const BIG_LIQ = 100_000_000_000_000_000_003n; // > 2^56, odd trailing digit preserved!
  const BIG_CAP = 50_000_000_000_000_000_001n;

  // 1. Exact tie between 0-bps DeepBook V3 and 0-bps Bucket (shuffled input order) alongside paid Cetus/NAVI:
  //    Fee-ascending then canonical source order MUST select DEEPBOOK_V3 first.
  const fixedCycle = (borrow) => {
    const cap = borrow > BIG_CAP ? BIG_CAP : borrow;
    return cap + (cap / 100n); // 1% exact profit up to BIG_CAP
  };
  const tieRes = optimizeSuiFlashloan({
    lenders: [
      { source: 'BUCKET', liquidity: BIG_LIQ, feeBps: 0n },
      { source: 'CETUS_FLASH_SWAP', poolId: '0x' + '99'.repeat(32), liquidity: BIG_LIQ, feeBps: 1n },
      { source: 'DEEPBOOK_V3', liquidity: BIG_LIQ, feeBps: 0n },
      { source: 'NAVI', liquidity: BIG_LIQ, feeBps: 5n },
    ],
    evaluateCycle: fixedCycle,
    maxBorrow: BIG_CAP,
    gasCostMist: 1_000_000n,
  });
  assert.equal(tieRes.ok, true);
  assert.equal(tieRes.best.source, 'DEEPBOOK_V3');
  assert.equal(tieRes.best.borrowAmount, BIG_CAP, 'exact BigInt above 2^53 preserved without rounding');
  assert.equal(tieRes.best.flashFee, 0n);

  // At identical positive fee (5 bps), Cetus Flash Swap beats Bucket by canonical source order:
  const tieSameFee = optimizeSuiFlashloan({
    lenders: [
      { source: 'BUCKET', liquidity: BIG_LIQ, feeBps: 5n },
      { source: 'CETUS_FLASH_SWAP', poolId: '0x' + '99'.repeat(32), liquidity: BIG_LIQ, feeBps: 5n },
    ],
    evaluateCycle: fixedCycle,
    maxBorrow: BIG_CAP,
    gasCostMist: 1_000_000n,
  });
  assert.equal(tieSameFee.best.source, 'CETUS_FLASH_SWAP');

  // 2. Exact equal net profit between 0-bps lender and paid lender (paid lender has lower gasOverhead so net ties):
  //    Fee-ascending tie-breaker MUST prefer 0-bps DEEPBOOK_V3 over paid BUCKET!
  const exactFeeTie = optimizeSuiFlashloan({
    lenders: [
      { source: 'BUCKET', liquidity: 100_000n, feeBps: 5n, gasOverheadMist: 0n },
      { source: 'DEEPBOOK_V3', liquidity: 100_000n, feeBps: 0n, gasOverheadMist: 50n },
    ],
    evaluateCycle: (b) => b + b / 10n, // at b=100_000: gross=10_000; Bucket fee=50 -> net=9_950; DB fee=0, gas=50 -> net=9_950!
    minBorrow: 100_000n,
    maxBorrow: 100_000n,
    gasCostMist: 0n,
  });
  assert.equal(exactFeeTie.ok, true);
  assert.equal(exactFeeTie.evaluatedLenders[0].netProfitMist, exactFeeTie.evaluatedLenders[1].netProfitMist);
  assert.equal(exactFeeTie.best.source, 'DEEPBOOK_V3', 'exact net profit tie breaks by fee ascending (0 bps beats 5 bps)');
});

// =============================================================================
// 2. Multi-Hop (2-hop & 3-hop) + Tick-Crossing CLMM + Cross-DEX Split Execution
// =============================================================================

test('tick-crossing CLMM (Q64.64 & Q64.96) + 3-hop cycle + cross-DEX CLMM/DeepBook V3 split strictly beats single pool', () => {
  // 2a. Verify single-tick CLMM Q64.64 matches exact constant-product identity (x*y = L^2).
  const L = 10_000_000_000_000n;
  const dx = 100_000_000_000n;
  const clmmUnit = quoteSuiClmmSwap(dx, {
    venue: 'cetus',
    aToB: true,
    sqrtPriceX64: Q64_ONE,
    liquidity: L,
    feePpm: 0n,
    ticks: [],
  });
  const expectedOut = (L * dx) / (L + dx);
  assert.ok(clmmUnit.amountOut <= expectedOut && expectedOut - clmmUnit.amountOut <= 1n, 'Q64.64 CLMM matches exact x*y=L^2');

  // 2b. Verify multi-tick CLMM crosses ticks and handles zero-liquidity gap cleanly.
  const tick1Sqrt = scaledSqrtX64(98n, 100n);
  const tick2Sqrt = scaledSqrtX64(95n, 100n);
  const multiTick = quoteSuiClmmSwap(500_000_000_000n, {
    venue: 'turbos',
    aToB: true,
    sqrtPriceX64: Q64_ONE,
    liquidity: 1_000_000_000_000n,
    feePpm: 500n,
    ticks: [
      { sqrtPriceX64: tick1Sqrt, liquidityNet: 1_000_000_000_000n }, // crossing left subtracts L -> enters 0-liquidity gap!
      { sqrtPriceX64: tick2Sqrt, liquidityNet: -5_000_000_000_000n }, // crossing left adds 5e12 liquidity!
    ],
  });
  assert.equal(multiTick.ok, true);
  assert.equal(multiTick.ticksCrossed, 2);
  assert.equal(multiTick.liquidityEnd, 5_000_000_000_000n);
  assert.ok(multiTick.amountOut > 0n);

  // Also verify Q64.96 support.
  const q96Quote = quoteSuiClmmSwap(1_000_000_000n, {
    venue: 'bluefin',
    aToB: false,
    sqrtPriceX96: Q96_ONE,
    liquidity: 100_000_000_000_000n,
    feePpm: 300n,
  });
  assert.equal(q96Quote.ok, true);
  assert.ok(q96Quote.amountOut > 999_000_000n);

  // 2c. Cross-DEX split across Cetus CLMM + Turbos CLMM + Bluefin CLMM + DeepBook V3 CLOB on a large arb leg:
  const totalIn = 80_000_000_000n; // 80 SUI
  const cetusPool = {
    kind: 'clmm',
    venue: 'cetus',
    poolId: '0x' + '01'.repeat(32),
    aToB: true,
    sqrtPriceX64: scaledSqrtX64(104n, 100n), // 1.04 price
    liquidity: 600_000_000_000n,
    feePpm: 500n,
    ticks: [{ sqrtPriceX64: scaledSqrtX64(100n, 100n), liquidityNet: 300_000_000_000n }],
  };
  const turbosPool = {
    kind: 'clmm',
    venue: 'turbos',
    poolId: '0x' + '02'.repeat(32),
    aToB: true,
    sqrtPriceX64: scaledSqrtX64(103n, 100n), // 1.03 price
    liquidity: 550_000_000_000n,
    feePpm: 500n,
    ticks: [],
  };
  const bluefinPool = {
    kind: 'clmm',
    venue: 'bluefin',
    poolId: '0x' + '03'.repeat(32),
    aToB: true,
    sqrtPriceX64: scaledSqrtX64(102n, 100n), // 1.02 price
    liquidity: 700_000_000_000n,
    feePpm: 300n,
    ticks: [],
  };
  const deepbookPool = {
    kind: 'clob',
    venue: 'deepbook_v3',
    poolId: '0x' + '04'.repeat(32),
    sellBase: true,
    takerFeePpm: 500n,
    lotSize: 1_000_000_000n, // 1 SUI lot
    minSize: 5_000_000_000n, // 5 SUI min
    levels: [
      [(105n * Q64_ONE) / 100n, 20_000_000_000n], // 20 SUI @ 1.05
      [(102n * Q64_ONE) / 100n, 25_000_000_000n], // 25 SUI @ 1.02
      [(96n * Q64_ONE) / 100n, 50_000_000_000n],  // 50 SUI @ 0.96
    ],
  };

  const split = optimizeSplitExecution([cetusPool, turbosPool, bluefinPool, deepbookPool], totalIn, { requireFullFill: true });
  assert.equal(split.ok, true);
  assert.equal(split.splitUsed, true, 'must split large order across multiple Sui venues');
  assert.ok(split.allocations.length >= 3, 'should allocate across at least 3 venues');
  assert.ok(split.amountOut > split.bestSinglePoolOut, 'cross-DEX split strictly outperforms every single pool');
  assert.equal(split.splitGainOverSingle, split.amountOut - split.bestSinglePoolOut);
  assert.ok(split.splitGainOverSingle > 500_000_000n, 'meaningful split improvement (> 0.5 SUI)');
  assert.equal(split.allocations.reduce((s, a) => s + a.amountIn, 0n), totalIn, 'exact input conservation');

  // 2d. Full 3-hop cycle (Leg 0: Split Cetus+DeepBook SUI->USDC, Leg 1: Turbos USDC->LST, Leg 2: LST->SUI redeem):
  const leg1 = {
    kind: 'clmm',
    venue: 'turbos',
    poolId: '0x' + '05'.repeat(32),
    aToB: false,
    sqrtPriceX64: scaledSqrtX64(100n, 100n),
    liquidity: 4_000_000_000_000n,
    feePpm: 500n,
  };
  const leg2 = {
    kind: 'linear',
    venue: 'volo',
    poolId: '0x' + '06'.repeat(32),
    rateNum: 101n,
    rateDen: 100n,
    feePpm: 0n,
  };

  const splitCycle = quoteMultiHopCycle([[cetusPool, turbosPool, bluefinPool, deepbookPool], leg1, leg2], totalIn, { allowSplit: true });
  const singleCycle = quoteMultiHopCycle([[cetusPool, turbosPool, bluefinPool, deepbookPool], leg1, leg2], totalIn, { allowSplit: false });
  assert.equal(splitCycle.ok, true);
  assert.equal(splitCycle.hopCount, 3);
  assert.equal(splitCycle.splitLegsUsed, 1);
  assert.ok(splitCycle.amountOut > singleCycle.amountOut, '3-hop cycle with split leg strictly beats best single-pool path');

  const fullOpt = optimizeSuiFlashloan({
    lenders: [
      { source: 'DEEPBOOK_V3', liquidity: 20_000_000_000n, feeBps: 0n },
      { source: 'BUCKET', liquidity: 200_000_000_000n, feeBps: 2n },
    ],
    legs: [[cetusPool, turbosPool, bluefinPool, deepbookPool], leg1, leg2],
    gasCostMist: 2_000_000n,
  });
  assert.equal(fullOpt.ok, true);
  assert.equal(fullOpt.best.splitExecutionUsed, true);
  assert.ok(fullOpt.best.netProfitMist > 0n);
});

test('randomized stress test: split-execution output is ALWAYS >= best single pool across 60 seeded CLMM + DeepBook V3 scenarios', () => {
  const nextRand = makePrng(0x2026_1206_5010_0001n);
  let strictWins = 0;

  for (let trial = 0; trial < 60; trial += 1) {
    const scale = trial % 5 === 0 ? 100_000_000_000_000n : 1_000_000_000n; // includes > 2^53 BigInt regimes!
    const totalIn = (10n + (nextRand() % 200n)) * scale;
    const clmmCount = 2 + Number(nextRand() % 2n); // 2 or 3 CLMM pools
    const pools = [];

    for (let p = 0; p < clmmCount; p += 1) {
      const priceNum = 95n + (nextRand() % 18n); // 0.95 .. 1.12
      const liq = (150n + (nextRand() % 900n)) * scale;
      const feePpm = (nextRand() % 30n) * 100n; // 0 .. 2900 ppm
      const t1Price = priceNum > 10n ? priceNum - 4n : priceNum - 1n;
      pools.push({
        kind: 'clmm',
        venue: ['cetus', 'turbos', 'bluefin'][p % 3],
        poolId: `0x${String(trial * 10 + p + 1).padStart(64, '0')}`,
        aToB: true,
        sqrtPriceX64: scaledSqrtX64(priceNum, 100n),
        liquidity: liq,
        feePpm,
        ticks: [{ sqrtPriceX64: scaledSqrtX64(t1Price, 100n), liquidityNet: liq / 3n }],
      });
    }

    // Add a DeepBook V3 CLOB with realistic lotSize & minSize on every trial
    const lot = scale;
    const minSz = (2n + (nextRand() % 5n)) * lot;
    const topPrice = 98n + (nextRand() % 16n);
    pools.push({
      kind: 'clob',
      venue: 'deepbook_v3',
      poolId: `0x${String(trial * 10 + 9).padStart(64, '0')}`,
      sellBase: true,
      takerFeePpm: (nextRand() % 15n) * 100n,
      lotSize: lot,
      minSize: minSz,
      levels: [
        [(topPrice * Q64_ONE) / 100n, (10n + (nextRand() % 35n)) * lot],
        [((topPrice - 3n) * Q64_ONE) / 100n, (20n + (nextRand() % 50n)) * lot],
        [((topPrice - 8n) * Q64_ONE) / 100n, (60n + (nextRand() % 120n)) * lot],
      ],
    });

    const res = optimizeSplitExecution(pools, totalIn, { requireFullFill: false });
    assert.equal(res.ok, true, `trial ${trial} must succeed`);
    assert.ok(res.amountOut >= res.bestSinglePoolOut, `trial ${trial}: splitOut (${res.amountOut}) < bestSingle (${res.bestSinglePoolOut})`);
    assert.ok(res.splitGainOverSingle >= 0n, `trial ${trial}: negative splitGainOverSingle`);
    if (res.amountOut > res.bestSinglePoolOut) strictWins += 1;
  }

  assert.ok(strictWins >= 35, `expected split execution to strictly outperform single pool in most stress trials (got ${strictWins}/60)`);
});

// =============================================================================
// 3. Shared-Object Congestion-Aware Gas Bidding
// =============================================================================

test('shared-object congestion-aware gas bidding raises bid to clear congestionFloorMist while strictly preserving profit, budget & maxMultiple caps', () => {
  // Base case: ref=100, comp=100_000, storage=20_000, grossEdge=6_000_000, budget=500_000, minNet=100_000
  // Share at 100 bps (1%) gives price 158, but congestionFloorMist=250 is affordable -> bids exactly 250!
  const cleared = computeCongestionAwareGasBid({
    referenceGasPrice: 100n,
    computationCost: 100_000n,
    storageCost: 20_000n,
    grossEdgeMist: 6_000_000n,
    directNetMist: 5_890_000n,
    maxGasBudgetMist: 500_000n,
    minNetProfitMist: 100_000n,
    gasBidBps: 100n,
    gasPriceMaxMultiple: 10n,
    congestionFloorMist: 250n,
  });
  assert.equal(cleared.gasPrice, 250n);
  assert.equal(cleared.clearsCongestionFloor, true);
  assert.equal(cleared.affordable, true);
  assert.equal(cleared.projectedGrossGasMist, 270_000n);
  assert.ok(cleared.projectedGrossGasMist <= 500_000n);
  assert.ok(cleared.projectedNetProfitMist >= 100_000n);
  assert.ok(cleared.gasPrice <= 1_000n);

  // Cap 1: congestionFloorMist=600 exceeds maxGasBudgetMist (max affordable price is 480) -> clamped at 480, affordable=false!
  const budgetCapped = computeCongestionAwareGasBid({
    referenceGasPrice: 100n,
    computationCost: 100_000n,
    storageCost: 20_000n,
    grossEdgeMist: 6_000_000n,
    maxGasBudgetMist: 500_000n,
    minNetProfitMist: 100_000n,
    gasBidBps: 100n,
    gasPriceMaxMultiple: 10n,
    congestionFloorMist: 600n,
  });
  assert.equal(budgetCapped.gasPrice, 480n);
  assert.equal(budgetCapped.projectedGrossGasMist, 500_000n);
  assert.equal(budgetCapped.clearsCongestionFloor, false);
  assert.equal(budgetCapped.affordable, false);
  assert.equal(budgetCapped.reason, 'CONGESTION_FLOOR_EXCEEDS_PROFIT_OR_CAP');

  // Cap 2: congestionFloorMist=400 exceeds profit floor (grossEdge=350_000, minNet=100_000 -> max gross gas = 250_000 -> max comp = 230_000 -> max price = 230)!
  const profitCapped = computeCongestionAwareGasBid({
    referenceGasPrice: 100n,
    computationCost: 100_000n,
    storageCost: 20_000n,
    grossEdgeMist: 350_000n,
    maxGasBudgetMist: 500_000n,
    minNetProfitMist: 100_000n,
    gasBidBps: 2000n,
    gasPriceMaxMultiple: 10n,
    congestionFloorMist: 400n,
  });
  assert.equal(profitCapped.gasPrice, 230n);
  assert.equal(profitCapped.projectedNetProfitMist, 100_000n);
  assert.ok(profitCapped.projectedNetProfitMist >= 100_000n && profitCapped.projectedNetProfitMist > 0n);
  assert.equal(profitCapped.clearsCongestionFloor, false);
  assert.equal(profitCapped.affordable, false);

  // Cap 3: congestionFloorMist=400 exceeds ref * maxMultiple (100 * 3 = 300) -> clamped at 300!
  const multCapped = computeCongestionAwareGasBid({
    referenceGasPrice: 100n,
    computationCost: 100_000n,
    storageCost: 20_000n,
    grossEdgeMist: 6_000_000n,
    maxGasBudgetMist: 500_000n,
    minNetProfitMist: 100_000n,
    gasBidBps: 2000n,
    gasPriceMaxMultiple: 3n,
    congestionFloorMist: 400n,
  });
  assert.equal(multCapped.gasPrice, 300n);
  assert.equal(multCapped.clearsCongestionFloor, false);
  assert.equal(multCapped.affordable, false);

  // Keeper competitiveGasPrice integration matches exactly:
  const keeperPrice = competitiveGasPrice(
    '100',
    { grossEdgeMist: 6_000_000n, grossGasMist: 120_000n, computationCost: 100_000n, quote: { directNetMist: 5_890_000n } },
    { maxGasBudgetMist: 500_000n, minNetProfitMist: 100_000n, gasBidBps: 100n, gasPriceMaxMultiple: 10n, congestionFloorMist: 250n },
  );
  assert.equal(keeperPrice, 250n);
});

// =============================================================================
// 4. Parallel N-16 Gas-Coin Lane Scheduler (Disjoint Mutable Shared Objects)
// =============================================================================

test('parallel N-16 gas-coin scheduler packs disjoint shared-object opps onto distinct coins and serializes overlapping pool IDs', () => {
  const gasCoins = Array.from({ length: 16 }, (_, i) => ({
    coinId: '0x' + (0x10 + i).toString(16).repeat(32),
    version: 500n + BigInt(i),
    digest: toBase58(Buffer.alloc(32, i + 1)),
    balanceMist: 500_000_000n, // 0.50 SUI each -> 8.00 SUI total
  }));
  // Mark coin 0 as quarantined so scheduler MUST never assign it!
  const quarantinedCoinId = gasCoins[0].coinId;

  const CLOCK = '0x6'; // read-only shared object: safe to overlap across parallel PTBs!
  const POOL_A = '0x' + 'aa'.repeat(32);
  const POOL_B = '0x' + 'bb'.repeat(32);
  const POOL_C = '0x' + 'cc'.repeat(32);
  const POOL_D = '0x' + 'dd'.repeat(32);
  const POOL_E = '0x' + 'ee'.repeat(32);

  const opportunities = [
    // Opp 1: highest profit on POOL_A + CLOCK(ro)
    { id: 'arb_a_high', netProfitMist: 9_000_000n, gasBudgetMist: 50_000_000n, sharedObjects: [[POOL_A, 1n, true], [CLOCK, 1n, false]] },
    // Opp 2: conflicts with Opp 1 on POOL_A (lower profit -> must serialize to wave 1!)
    { id: 'arb_a_low', netProfitMist: 7_500_000n, gasBudgetMist: 50_000_000n, sharedObjects: [[POOL_A, 1n, true], [CLOCK, 1n, false]] },
    // Opp 3: disjoint on POOL_B + CLOCK(ro) -> must pack in parallel in wave 0!
    { id: 'arb_b', netProfitMist: 6_000_000n, gasBudgetMist: 50_000_000n, sharedObjects: [[POOL_B, 1n, true], [CLOCK, 1n, false]] },
    // Opp 4: disjoint on POOL_C + POOL_D -> must pack in parallel in wave 0!
    { id: 'liq_cd', netProfitMist: 5_000_000n, gasBudgetMist: 50_000_000n, sharedObjects: [[POOL_C, 1n, true], [POOL_D, 1n, true]] },
    // Opp 5: overlaps Opp 4 on POOL_D (even as readonly!) -> must serialize to wave 1!
    { id: 'arb_d_ro', netProfitMist: 4_500_000n, gasBudgetMist: 50_000_000n, sharedObjects: [[POOL_D, 1n, false], [POOL_E, 1n, true]] },
    // Opp 6: disjoint on POOL_E -> since Opp 5 was deferred, Opp 6 DOES NOT conflict with wave 0 and packs into wave 0!
    { id: 'arb_e', netProfitMist: 3_000_000n, gasBudgetMist: 50_000_000n, sharedObjects: [[POOL_E, 1n, true]] },
  ];

  const plan = scheduleParallelGasCoinLanes({
    opportunities,
    gasCoins,
    quarantinedCoinIds: [quarantinedCoinId],
  });

  assert.equal(plan.disjointMutableSharedVerified, true);
  assert.equal(plan.scheduledCount, 4, '4 disjoint opps pack into wave 0');
  assert.deepEqual(
    plan.scheduled.map((s) => s.id),
    ['arb_a_high', 'arb_b', 'liq_cd', 'arb_e'],
  );
  assert.equal(plan.distinctGasCoinsUsed, 4);
  assert.ok(plan.scheduled.every((s) => s.gasCoinId !== quarantinedCoinId), 'quarantined coin is never assigned');
  assert.equal(plan.totalScheduledNetProfitMist, 9_000_000n + 6_000_000n + 5_000_000n + 3_000_000n);

  // Overlapping opps deferred cleanly with exact conflicting shared object IDs and serialized into wave 1:
  assert.equal(plan.deferredCount, 2);
  const defA = plan.deferred.find((d) => d.id === 'arb_a_low');
  const defD = plan.deferred.find((d) => d.id === 'arb_d_ro');
  assert.equal(defA.reason, 'SHARED_OBJECT_MUTABLE_CONTENTION');
  assert.deepEqual(defA.conflictingObjects, [POOL_A]);
  assert.equal(defD.reason, 'SHARED_OBJECT_MUTABLE_CONTENTION');
  assert.deepEqual(defD.conflictingObjects, [POOL_D]);

  assert.equal(plan.waves.length, 2, 'overlapping opps serialize into wave 1');
  assert.deepEqual(plan.waves[1].scheduled.map((s) => s.id), ['arb_a_low', 'arb_d_ro']);
});

// =============================================================================
// 5. PR #686 P2-1 & P2-2 Safety Fixes (Dust-Proof Resync, Separate Quarantine
//    Ledger, resetBreakerTripState(), Legacy Migration, Gross-Gas Final Guard)
// =============================================================================

function keeperSafetyFixture(t, { coinCount = 2, dustCount = 0, config: overrides = {}, minProfitUnits = '600000' } = {}) {
  const stateDir = makeTempDir(t);
  const env = {
    SUI_MEV_LIVE_ARMED: '1',
    SUI_MEV_OPERATOR: KEY.address,
    SUI_MEV_TREASURY: TREASURY,
    SUI_MEV_STATE_DIR: stateDir,
    SUI_MEV_MAX_GAS_BUDGET_MIST: BUDGET.toString(),
    ...overrides,
  };
  const config = loadSuiConfig(env);
  const chain = {
    epoch: '9',
    time: INITIAL_MS,
    profit: 6_000_000n,
    candidate: true,
    timeout: false,
    lookupDown: false,
    lookupResult: null,
    exactGasUsed: null,
  };
  const now = () => chain.time;

  // Dust coins placed strictly AHEAD of the real pool coins (reproducing P2-1 dust-griefing attack!)
  const dustCoins = Array.from({ length: dustCount }, (_, i) => ({
    coinObjectId: '0x' + (0x10 + i).toString(16).padStart(2, '0').repeat(32),
    digest: toBase58(Buffer.alloc(32, 0x80 + i)),
    version: '10',
    balance: '1', // 1 MIST dust!
  }));
  const poolCoins = Array.from({ length: coinCount }, (_, i) => ({
    coinObjectId: '0x' + (0xc0 + i).toString(16).repeat(32),
    digest: toBase58(Buffer.alloc(32, i + 1)),
    version: '700',
    balance: '3000000000',
  }));
  const allCoins = [...dustCoins, ...poolCoins];
  const byId = new Map(allCoins.map((c) => [c.coinObjectId, c]));

  const submitted = [];
  const multiGetCalls = [];
  const getCoinsCalls = [];

  const rpc = {
    sui_getChainIdentifier: async () => '35834a8a',
    getLatestCheckpointHeader: async () => ({ sequenceNumber: '12', timestampMs: now(), epoch: chain.epoch, referenceGasPrice: '100' }),
    suix_getBalance: async () => ({ coinType: SUI, totalBalance: '6000000000' }),
    sui_getReferenceGasPrice: async () => '100',
    suix_getCoins: async (_owner, _coinType, cursor = null, limit = 50) => {
      getCoinsCalls.push({ cursor, limit });
      const start = cursor ? Number(cursor) : 0;
      const slice = allCoins.slice(start, start + limit);
      const next = start + limit < allCoins.length ? String(start + limit) : null;
      return { data: slice, hasNextPage: next !== null, nextCursor: next };
    },
    multiGetObjects: async (ids) => {
      multiGetCalls.push([...ids]);
      return ids.map((id) => {
        const c = byId.get(id);
        if (!c) return null;
        return {
          objectId: c.coinObjectId,
          version: c.version,
          digest: c.digest,
          owner: { kind: 'AddressOwner', address: KEY.address },
          type: `0x2::coin::Coin<${SUI}>`,
          json: { balance: c.balance },
        };
      });
    },
    simulateTransaction: async (_sender, bytes) => simulation(decodeTransactionKind(Buffer.from(bytes, 'base64'))),
    simulateTransactionData: async (bytes) => {
      const tx = decodeTransactionData(bytes);
      const gas = chain.exactGasUsed ?? { ...GAS_USED, computationCost: (BigInt(tx.gasData.price) * 1_000n).toString() };
      // What a real dry run reports: the operator pays net gas, the treasury receives the profit.
      const netGas = BigInt(gas.computationCost) + BigInt(gas.storageCost) - BigInt(gas.storageRebate);
      const balanceChanges = [
        { owner: { AddressOwner: KEY.address }, coinType: SUI, amount: (-netGas).toString() },
        { owner: { AddressOwner: TREASURY }, coinType: SUI, amount: chain.profit.toString() },
      ];
      return { ...simulation(tx.kind, gas), executed: effects(bytes, gas), balanceChanges };
    },
    executeTransaction: async (bytes) => {
      submitted.push(bytes);
      if (chain.timeout) throw new Error('execute timed out');
      return effects(bytes, GAS_USED);
    },
    getTransactionEffects: async () => {
      if (chain.lookupDown) throw new Error('indexer unavailable');
      return chain.lookupResult ?? null;
    },
  };

  const shared = (objectId) => ({ kind: 'shared', objectId, initialSharedVersion: '1', mutable: true });
  const plan = {
    treasury: TREASURY,
    minProfitUnits,
    protocol: 'haedal',
    dex: 'cetus',
    direction: 'discount',
    flash: { packageId: '0xa1', pool: shared('0xb1'), baseType: SUI, quoteType: USDC, side: 'base', amount: '1000000000' },
    swap: { inputType: SUI, outputType: LST, calls: [{ target: '0xa2::pool::swap', args: ['$coin', shared('0xb2')] }] },
    conversion: { inputType: LST, outputType: SUI, calls: [{ target: '0xa3::stake::redeem', args: ['$coin', shared('0xb3')] }] },
  };

  function simulation(kind, gas = GAS_USED) {
    const results = kind.commands.map((command) => ({
      returnValues: command.target?.endsWith('::coin::value') ? [[Array.from(u64(chain.profit)), 'u64']] : [],
    }));
    return { effects: { status: { status: 'success' }, gasUsed: gas }, results };
  }
  function effects(bytes, gas = GAS_USED) {
    return { digest: suiTransactionDigest(Buffer.from(bytes, 'base64')), status: 'success', gasUsed: gas, effects: null };
  }

  async function tick(transport = rpc) {
    const gasTelemetry = createSuiGasTelemetry({ now });
    const signer = createLiveSuiSigner({
      config,
      rpc: transport,
      keypair: KEY,
      gasTelemetry,
      env,
      now,
      allowedPackages: ['0xa1', '0xa2', '0xa3'],
      signerLockDir: join(stateDir, 'signer'),
      haltFiles: [join(stateDir, 'HALT')],
    });
    try {
      return await createSuiKeeper({
        config,
        rpc: transport,
        signer,
        gasTelemetry,
        now,
        haltFiles: [join(stateDir, 'HALT')],
        candidates: async () => (chain.candidate ? [{ kind: 'lst', plan, checkpoint: '12', oracleMs: now() }] : []),
      }).tick();
    } finally {
      signer.close();
    }
  }

  return { stateDir, chain, dustCoins, poolCoins, submitted, multiGetCalls, getCoinsCalls, rpc, tick, now };
}

test('P2-1 dust-griefing repro: 16 dust coins ahead of 2 pool coins never hide quarantined coin; version advance charges once and epoch > expirationEpoch releases cleanly', async (t) => {
  const fx = keeperSafetyFixture(t, { coinCount: 2, dustCount: 16 });

  // 1. Ambiguous submission on pool coin 0 -> grace expires -> coin 0 quarantined in epoch 9.
  fx.chain.timeout = true;
  assert.equal((await fx.tick()).reason, 'SUBMISSION_RECONCILIATION_REQUIRED');
  const firstCoinId = decodeTransactionData(fx.submitted[0]).gasData.payment[0].objectId;
  const quarantinedPoolCoin = fx.poolCoins.find((c) => c.coinObjectId === firstCoinId);
  assert.ok(quarantinedPoolCoin, 'pool coin 0 was used despite 16 dust coins ahead of it');

  fx.chain.time += 130_000;
  fx.chain.candidate = false;
  await fx.tick(); // clears expired pending lock and persists quarantine to coin_quarantines.json

  const qLedger = JSON.parse(readFileSync(join(fx.stateDir, COIN_QUARANTINES_FILE), 'utf8'));
  assert.equal(qLedger.quarantined.length, 1);
  assert.equal(qLedger.quarantined[0].coinId, firstCoinId);
  assert.equal(qLedger.quarantined[0].expirationEpoch, '9');

  // 2. Even if suix_getCoins were truncated to ONLY the 16 dust coins (exact P2-1 griefing attack!),
  //    resyncQuarantinedCoins queries quarantined coins directly via multiGetObjects by exact object ID!
  const griefedRpc = {
    ...fx.rpc,
    suix_getCoins: async () => ({ data: fx.dustCoins, hasNextPage: false, nextCursor: null }),
  };

  // Advance quarantined coin version (700 -> 701) while digest lookup is down: MUST charge BUDGET once!
  quarantinedPoolCoin.version = '701';
  fx.chain.lookupDown = true;
  await fx.tick(griefedRpc);
  assert.ok(fx.multiGetCalls.some((ids) => ids.includes(firstCoinId)), 'quarantined coin read directly by object ID via multiGetObjects');
  assert.equal(createSuiBreaker({ stateDir: fx.stateDir }).status(fx.now()).spentMist, BUDGET, 'version advance charged once despite 16 dust coins');

  // Second tick in same epoch 9: still charged only ONCE, and coin stays quarantined!
  await fx.tick(griefedRpc);
  assert.equal(createSuiBreaker({ stateDir: fx.stateDir }).status(fx.now()).spentMist, BUDGET, 'never double-charged');
  assert.equal(JSON.parse(readFileSync(join(fx.stateDir, COIN_QUARANTINES_FILE), 'utf8')).quarantined.length, 1);

  // 3. Epoch advances to 10 (> expirationEpoch 9): quarantined coin is released cleanly and reused!
  fx.chain.epoch = '10';
  fx.chain.timeout = false;
  fx.chain.lookupDown = false;
  fx.chain.candidate = true;
  const releasedReport = await fx.tick();
  assert.equal(releasedReport.reason, 'SUBMISSION_CONFIRMED');
  assert.equal(JSON.parse(readFileSync(join(fx.stateDir, COIN_QUARANTINES_FILE), 'utf8')).quarantined.length, 0, 'released cleanly at epoch > expirationEpoch');
});

test('P2-1 SuiGasCoinPoolN16.loadCoinsByIds chunks >50 IDs, supports raw sui_multiGetObjects, and fails closed on owner/type/id mismatch', async () => {
  const owner = KEY.address;
  const ids = Array.from({ length: 55 }, (_, i) => '0x' + (i + 1).toString(16).padStart(64, '0'));
  const chunksSeen = [];
  const rawRpc = {
    sui_multiGetObjects: async (chunk) => {
      chunksSeen.push(chunk.length);
      return chunk.map((id, j) => ({
        data: {
          objectId: id,
          version: String(100 + j),
          digest: toBase58(Buffer.alloc(32, (j % 250) + 1)),
          owner: { AddressOwner: owner },
          type: `0x2::coin::Coin<${SUI}>`,
          content: { fields: { balance: '250000000' } },
        },
      }));
    },
  };
  const loaded = await SuiGasCoinPoolN16.loadCoinsByIds(rawRpc, ids, { owner });
  assert.deepEqual(chunksSeen, [50, 5], 'chunks exact object-ID reads by MAX_OBJECTS_PER_QUERY (50)');
  assert.equal(loaded.length, 55);
  assert.equal(loaded[0].balanceMist, 250_000_000n);

  // Wrong owner and wrong coin type are filtered out; mismatched objectId fails closed!
  const mixedRpc = {
    multiGetObjects: async () => [
      { objectId: ids[0], version: '2', digest: toBase58(Buffer.alloc(32, 1)), owner: { kind: 'AddressOwner', address: TREASURY }, type: `0x2::coin::Coin<${SUI}>`, json: { balance: '10' } },
      { objectId: ids[1], version: '2', digest: toBase58(Buffer.alloc(32, 2)), owner: { kind: 'AddressOwner', address: owner }, type: `0x2::coin::Coin<${USDC}>`, json: { balance: '10' } },
      null,
    ],
  };
  assert.deepEqual(await SuiGasCoinPoolN16.loadCoinsByIds(mixedRpc, ids.slice(0, 3), { owner }), []);

  const spoofRpc = {
    multiGetObjects: async () => [
      { objectId: ids[9], version: '2', digest: toBase58(Buffer.alloc(32, 1)), owner: { kind: 'AddressOwner', address: owner }, type: `0x2::coin::Coin<${SUI}>`, json: { balance: '10' } },
    ],
  };
  await assert.rejects(() => SuiGasCoinPoolN16.loadCoinsByIds(spoofRpc, [ids[0]], { owner }), /COIN_OBJECT_ID_MISMATCH/);
});

test('P2-2 deleting breaker_state.json OR calling resetBreakerTripState() preserves active epoch coin quarantines in coin_quarantines.json (zero double-lease!)', async (t) => {
  // Scenario A: 1 coin quarantined -> operator deletes breaker_state.json -> coin MUST STILL be refused in same epoch!
  const fxA = keeperSafetyFixture(t, { coinCount: 1 });
  fxA.chain.timeout = true;
  assert.equal((await fxA.tick()).reason, 'SUBMISSION_RECONCILIATION_REQUIRED');
  fxA.chain.time += 130_000;
  assert.equal((await fxA.tick()).reason, 'GAS_POOL_REJECTED');
  assert.equal(existsSync(join(fxA.stateDir, COIN_QUARANTINES_FILE)), true);
  assert.equal(existsSync(join(fxA.stateDir, BREAKER_STATE_FILE)), true);

  // Operator deletes breaker_state.json (common recovery habit):
  rmSync(join(fxA.stateDir, BREAKER_STATE_FILE));
  fxA.chain.timeout = false;
  assert.equal((await fxA.tick()).reason, 'GAS_POOL_REJECTED', 'deleting breaker_state.json MUST NOT allow double-leasing a quarantined coin in the same epoch!');
  assert.equal(fxA.submitted.length, 1, 'zero duplicate broadcast on quarantined coin');

  // Scenario B: 3 consecutive unresolved submissions latch HALT -> resetBreakerTripState() clears HALT/trip
  //             WITHOUT touching active epoch quarantines; 4th clean coin can execute while 3 quarantined coins stay locked!
  const fxB = keeperSafetyFixture(t, { coinCount: 4 });
  fxB.chain.timeout = true;
  fxB.chain.lookupDown = true;
  assert.equal((await fxB.tick()).reason, 'SUBMISSION_RECONCILIATION_REQUIRED');
  for (let i = 0; i < 3; i += 1) {
    fxB.chain.time += 130_000;
    await fxB.tick();
  }
  assert.equal(existsSync(join(fxB.stateDir, 'HALT')), true);
  assert.equal(fxB.submitted.length, 3);
  const quarantinedBefore = new Set(fxB.submitted.map((b) => decodeTransactionData(b).gasData.payment[0].objectId));
  assert.equal(quarantinedBefore.size, 3);

  const reset = resetBreakerTripState({ stateDir: fxB.stateDir });
  assert.equal(reset.reset, true);
  assert.equal(reset.haltCleared, true);
  assert.equal(reset.activeQuarantines, 3, 'all 3 epoch coin quarantines remain untouched in coin_quarantines.json');
  assert.equal(existsSync(join(fxB.stateDir, 'HALT')), false);
  const breakerAfter = createSuiBreaker({ stateDir: fxB.stateDir }).status(fxB.now());
  assert.equal(breakerAfter.blocked, false);
  assert.equal(breakerAfter.quarantined.length, 3);

  // Next tick in same epoch 9: MUST lease ONLY the 4th (unquarantined) coin, NEVER any of the 3 quarantined coins!
  fxB.chain.timeout = false;
  fxB.chain.lookupDown = false;
  assert.equal((await fxB.tick()).reason, 'SUBMISSION_CONFIRMED');
  const fourthCoinId = decodeTransactionData(fxB.submitted[3]).gasData.payment[0].objectId;
  assert.equal(quarantinedBefore.has(fourthCoinId), false, 'never double-leased any of the 3 quarantined coins');

  // Scenario C: Legacy migration from old breaker_state.json carrying `quarantined` into coin_quarantines.json!
  const legacyDir = makeTempDir(t, 'w67max-legacy-');
  const legacyCoin = '0x' + 'ef'.repeat(32);
  writeFileSync(join(legacyDir, BREAKER_STATE_FILE), JSON.stringify({
    version: 1,
    tripped: true,
    unresolved: 3,
    haltReason: 'three consecutive unresolved submissions',
    reverts: [],
    quarantined: [{
      coinId: legacyCoin,
      version: '700',
      expirationEpoch: '9',
      budgetMist: BUDGET.toString(),
      txDigest: toBase58(Buffer.alloc(32, 7)),
      fingerprint: 'a'.repeat(64),
      accounted: false,
    }],
  }) + '\n');
  writeFileSync(join(legacyDir, 'HALT'), 'HALT: three consecutive unresolved submissions\n');
  assert.equal(existsSync(join(legacyDir, COIN_QUARANTINES_FILE)), false);

  // Calling resetBreakerTripState() directly on a legacy stateDir migrates quarantines FIRST before resetting breaker_state.json!
  const migratedReset = resetBreakerTripState({ stateDir: legacyDir });
  assert.equal(migratedReset.activeQuarantines, 1);
  assert.deepEqual(migratedReset.quarantinedCoinIds, [legacyCoin]);
  assert.equal(existsSync(join(legacyDir, COIN_QUARANTINES_FILE)), true);
  const migratedBreakerFile = JSON.parse(readFileSync(join(legacyDir, BREAKER_STATE_FILE), 'utf8'));
  assert.equal(migratedBreakerFile.tripped, false);
  assert.equal(migratedBreakerFile.unresolved, 0);
  assert.equal(migratedBreakerFile.quarantined, undefined);
  const migratedQFile = JSON.parse(readFileSync(join(legacyDir, COIN_QUARANTINES_FILE), 'utf8'));
  assert.equal(migratedQFile.quarantined.length, 1);
  assert.equal(migratedQFile.quarantined[0].coinId, legacyCoin);
});

test('P2-2 final off-chain guard enforces minNetProfitMist against gross charged gas (not net gas after storageRebate)', async (t) => {
  const stateDir = makeTempDir(t, 'w67max-grossguard-');
  const config = loadSuiConfig({
    SUI_MEV_LIVE_ARMED: '1',
    SUI_MEV_OPERATOR: KEY.address,
    SUI_MEV_TREASURY: TREASURY,
    SUI_MEV_STATE_DIR: stateDir,
    SUI_MEV_MAX_GAS_BUDGET_MIST: '500000',
    SUI_MEV_MIN_NET_PROFIT_MIST: '200000',
  });
  const pool = new SuiGasCoinPoolN16({
    coins: [{ coinId: '0x' + 'c0'.repeat(32), version: 700n, digest: toBase58(Buffer.alloc(32, 1)), balanceMist: 3_000_000_000n }],
    env: { SUI_MEV_LIVE_ARMED: '0' },
  });
  const breaker = createSuiBreaker({ stateDir });
  let signedCount = 0;

  // Prepare reports gross gas = 450_000 (comp 350_000 + storage 100_000), rebate = 300_000 -> net gas = 150_000.
  // Simulated profit = 550_000:
  //   gross - netGas   = 550_000 - 150_000 = 400_000 >= 200_000 (would have PASSED under old net-gas bug!)
  //   gross - grossGas = 550_000 - 450_000 = 100_000 <  200_000 (MUST FAIL CLOSED under gross-gas guard!)
  const customSigner = {
    verifyTreasury: async () => true,
    prepare: async (req) => ({
      ok: true,
      fingerprint: req.fingerprint,
      txDigest: toBase58(Buffer.alloc(32, 9)),
      txBytesB64: req.bytes,
      simulatedGasMist: '150000',
      simulatedGrossGasMist: '450000',
      simulatedProfitUnits: '550000',
      simulatedAtMs: INITIAL_MS,
      route: 'graphql_execute',
    }),
    signAndExecute: async () => {
      signedCount += 1;
      return { status: 'success' };
    },
  };

  const seam = createPtbSubmissionSeam({
    config,
    gasPool: () => pool,
    breaker,
    pendingPath: join(stateDir, 'submission_pending'),
    signer: customSigner,
    now: () => INITIAL_MS,
    gate: () => null,
    snapshotFresh: () => true,
    getFreshHead: async (h) => h,
    writeExclusive: () => {},
    unlink: () => {},
    valueInMist: (u) => u,
  });

  const report = { rejected: 0, submitted: 0 };
  const reason = await seam.submit({
    row: { seq: 12n, oracleMs: INITIAL_MS, ptb: { assetType: SUI, minProfitUnits: 700_000n, profitResult: 7 } },
    bytes: Buffer.from('00', 'hex').toString('base64'),
    gasPrice: 100n,
    head: { seq: 12n, timestamp: INITIAL_MS, epoch: '9' },
    headFetchedAtMs: INITIAL_MS,
    report,
    ptbId: 'gross_guard_probe',
  });
  assert.equal(reason, 'LIVE_SIMULATION_NET_PROFIT_BELOW_FLOOR');
  assert.equal(signedCount, 0, 'never broadcasts when gross - grossGas < minNetProfitMist');
  assert.equal(pool.activeLeaseCount(), 0, 'lease released unsettled on rejection');
});

test('armed keeper congestion floor integration & live signer simulatedGrossGasMist + legacy first-load migration', async (t) => {
  // 1. Affordable congestion floor raises signed gasData.price above low gasBidBps share:
  const fxClear = keeperSafetyFixture(t, {
    coinCount: 1,
    config: { SUI_MEV_GAS_BID_BPS: '100', SUI_MEV_GAS_PRICE_MAX_MULTIPLE: '10', SUI_MEV_CONGESTION_FLOOR_MIST: '250' },
  });
  const clearReport = await fxClear.tick();
  assert.equal(clearReport.reason, 'SUBMISSION_CONFIRMED');
  assert.equal(decodeTransactionData(fxClear.submitted[0]).gasData.price, '250');

  // 2. Unaffordable congestion floor (> maxGasBudgetMist) rejects cleanly with CONGESTION_FLOOR_UNMET & 0 broadcasts:
  const fxBlocked = keeperSafetyFixture(t, {
    coinCount: 1,
    config: { SUI_MEV_GAS_BID_BPS: '100', SUI_MEV_GAS_PRICE_MAX_MULTIPLE: '10', SUI_MEV_CONGESTION_FLOOR_MIST: '900' },
  });
  const blockedReport = await fxBlocked.tick();
  assert.equal(blockedReport.reason, 'CONGESTION_FLOOR_UNMET');
  assert.equal(fxBlocked.submitted.length, 0);

  // 3. First-load legacy migration via createSuiBreaker().quarantines() moves quarantines out of breaker_state.json:
  const legacyDir = makeTempDir(t, 'w67max-firstload-');
  const legacyCoin = '0x' + 'de'.repeat(32);
  writeFileSync(join(legacyDir, BREAKER_STATE_FILE), JSON.stringify({
    version: 1,
    tripped: false,
    unresolved: 1,
    reverts: [],
    quarantined: [{
      coinId: legacyCoin,
      version: '700',
      expirationEpoch: '9',
      budgetMist: BUDGET.toString(),
      txDigest: toBase58(Buffer.alloc(32, 3)),
      fingerprint: 'b'.repeat(64),
      accounted: false,
    }],
  }) + '\n');
  const breaker = createSuiBreaker({ stateDir: legacyDir });
  const active = breaker.quarantines(INITIAL_MS);
  assert.equal(active.length, 1);
  assert.equal(active[0].coinId, legacyCoin);
  assert.equal(existsSync(join(legacyDir, COIN_QUARANTINES_FILE)), true);
  assert.equal(JSON.parse(readFileSync(join(legacyDir, BREAKER_STATE_FILE), 'utf8')).quarantined, undefined);
  assert.equal(JSON.parse(readFileSync(join(legacyDir, COIN_QUARANTINES_FILE), 'utf8')).quarantined.length, 1);

  // 4. Real createLiveSuiSigner.prepare() exposes simulatedGrossGasMist = computationCost + storageCost (before rebate):
  const fxPrep = keeperSafetyFixture(t, { coinCount: 1 });
  fxPrep.chain.exactGasUsed = { computationCost: '100000', storageCost: '20000', storageRebate: '90000' };
  const gasTelemetry = createSuiGasTelemetry({ now: fxPrep.now });
  gasTelemetry.record(6_000_000_000n, fxPrep.now());
  const signer = createLiveSuiSigner({
    config: loadSuiConfig({
      SUI_MEV_LIVE_ARMED: '1',
      SUI_MEV_OPERATOR: KEY.address,
      SUI_MEV_TREASURY: TREASURY,
      SUI_MEV_STATE_DIR: fxPrep.stateDir,
      SUI_MEV_MAX_GAS_BUDGET_MIST: BUDGET.toString(),
    }),
    rpc: fxPrep.rpc,
    keypair: KEY,
    gasTelemetry,
    env: { SUI_MEV_LIVE_ARMED: '1' },
    now: fxPrep.now,
    allowedPackages: ['0xa1', '0xa2', '0xa3'],
    signerLockDir: join(fxPrep.stateDir, 'prep-lock'),
    haltFiles: [join(fxPrep.stateDir, 'HALT')],
  });
  try {
    const shared = (objectId) => ({ kind: 'shared', objectId, initialSharedVersion: '1', mutable: true });
    const ptb = buildDeepBookLstArbPtb({
      treasury: TREASURY,
      minProfitUnits: '600000',
      protocol: 'haedal',
      dex: 'cetus',
      direction: 'discount',
      flash: { packageId: '0xa1', pool: shared('0xb1'), baseType: SUI, quoteType: USDC, side: 'base', amount: '1000000000' },
      swap: { inputType: SUI, outputType: LST, calls: [{ target: '0xa2::pool::swap', args: ['$coin', shared('0xb2')] }] },
      conversion: { inputType: LST, outputType: SUI, calls: [{ target: '0xa3::stake::redeem', args: ['$coin', shared('0xb3')] }] },
    });
    const req = buildFrozenPtbExecutionRequest({
      chainIdentifier: '35834a8a',
      sender: KEY.address,
      treasury: TREASURY,
      bytes: encodePtb(ptb),
      gasPrice: '100',
      gasBudgetMist: BUDGET,
      expiresAtMs: fxPrep.now() + 5_000,
      checkpointSeq: 12n,
      gasCoinLease: {
        ptbId: 'prep_probe',
        leasedGasCoinId: fxPrep.poolCoins[0].coinObjectId,
        leasedGasCoinVersion: 700n,
        leasedGasCoinDigest: fxPrep.poolCoins[0].digest,
        leasedGasCoinBalanceMist: 3_000_000_000n,
      },
      epoch: '9',
      profitResult: ptb.profitResult,
      minProfitUnits: ptb.minProfitUnits,
    });
    const prepared = await signer.prepare(req);
    assert.equal(prepared.ok, true, prepared.reason);
    assert.equal(prepared.simulatedGasMist, '30000', 'net gas reflects rebate');
    assert.equal(prepared.simulatedGrossGasMist, '120000', 'gross gas excludes storageRebate');
  } finally {
    signer.close();
  }
});

// =============================================================================
// 6. PR #706 Adversarial Review Regression Suite (P2-A, P2-B, P3 #3-#5)
// =============================================================================

test('P2-A: scheduleParallelGasCoinLanes refuses minPoolReserveMist < 1.00 SUI on both explicit option and gasPool paths', () => {
  const smallCoins = [
    { coinId: '0x' + 'a1'.repeat(32), version: 1n, balanceMist: 200_000_000n },
    { coinId: '0x' + 'a2'.repeat(32), version: 1n, balanceMist: 200_000_000n }, // 0.40 SUI total < 1.00 SUI!
  ];
  const opp = [{ id: 'opp_underfloor', netProfitMist: 5_000_000n, gasBudgetMist: 50_000_000n, sharedObjects: [['0x' + '11'.repeat(32), 1n, true]] }];

  // 1. Explicit minPoolReserveMist: 0n or below 1.00 SUI MUST be refused fail-closed!
  assert.throws(
    () => scheduleParallelGasCoinLanes({ opportunities: opp, gasCoins: smallCoins, minPoolReserveMist: 0n }),
    /OUT_OF_RANGE|minPoolReserveMist/,
  );
  assert.throws(
    () => scheduleParallelGasCoinLanes({
      opportunities: opp,
      gasCoins: smallCoins,
      minPoolReserveMist: SUI_MIN_POOL_GAS_RESERVE_MIST - 1n,
    }),
    /OUT_OF_RANGE|minPoolReserveMist/,
  );

  // 2. Tampered / mocked gasPool.minPoolReserveMist < 1.00 SUI MUST also be refused fail-closed!
  const tamperedPool = {
    minCoinBalanceMist: 100_000_000n,
    minPoolReserveMist: 0n,
    _coins: new Map(smallCoins.map((c) => [c.coinId, { ...c, digest: null, leasedByPtb: null, needsResync: false }])),
  };
  assert.throws(
    () => scheduleParallelGasCoinLanes({ opportunities: opp, gasPool: tamperedPool }),
    /OUT_OF_RANGE|minPoolReserveMist/,
  );

  // 3. With default 1.00 SUI floor, 0.40 SUI pool schedules 0 opps with SUI_POOL_GAS_RESERVE_BELOW_1_SUI_FLOOR:
  const blocked = scheduleParallelGasCoinLanes({ opportunities: opp, gasCoins: smallCoins });
  assert.equal(blocked.scheduledCount, 0);
  assert.equal(blocked.deferred[0].reason, 'SUI_POOL_GAS_RESERVE_BELOW_1_SUI_FLOOR');
});

test('P2-B: CETUS_FLASH_SWAP requires explicit positive fee and excludes/isolates any route reusing its own poolId', () => {
  const SUI_UNIT = 1_000_000_000n;
  const CETUS_POOL_ID = '0x' + '00'.repeat(31) + '11';

  // 1. Omitted fee or 0-bps fee for CETUS_FLASH_SWAP MUST be refused fail-closed (never defaults to 0 bps)!
  assert.equal(SUI_FLASHLOAN_LENDERS.CETUS_FLASH_SWAP.defaultFeeBps, null);
  assert.throws(
    () => normalizeFlashloanLender({ source: 'CETUS_FLASH_SWAP', liquidity: 500n * SUI_UNIT, poolId: CETUS_POOL_ID }),
    /CETUS_FLASH_SWAP_FEE_REQUIRED/,
  );
  assert.throws(
    () => normalizeFlashloanLender({ source: 'CETUS_FLASH_SWAP', liquidity: 500n * SUI_UNIT, poolId: CETUS_POOL_ID, feeBps: 0n }),
    /CETUS_FLASH_SWAP_FEE_REQUIRED/,
  );
  assert.throws(
    () => normalizeFlashloanLender({ source: 'CETUS_FLASH_SWAP', liquidity: 500n * SUI_UNIT, poolId: CETUS_POOL_ID, feePpm: 0n }),
    /CETUS_FLASH_SWAP_FEE_REQUIRED/,
  );

  // 2. Single-pool leg reusing the Cetus flash-swap poolId (canonical match '0x11' === '0x00...11'):
  //    CETUS_FLASH_SWAP MUST be rejected with FLASH_SWAP_POOL_REUSED_IN_ROUTE so BUCKET wins cleanly!
  const cetusLegPool = {
    kind: 'cpmm',
    venue: 'cetus',
    poolId: CETUS_POOL_ID,
    reserveIn: 2_000n * SUI_UNIT,
    reserveOut: 2_100n * SUI_UNIT, // +5% edge
    feeBps: 5n,
  };
  const redeemLeg = {
    kind: 'linear',
    venue: 'haedal',
    poolId: '0x' + '22'.repeat(32),
    rateNum: 100n,
    rateDen: 100n,
    feeBps: 0n,
  };
  const reuseRes = optimizeSuiFlashloan({
    lenders: [
      { source: 'CETUS_FLASH_SWAP', poolId: '0x11', liquidity: 500n * SUI_UNIT, feeBps: 1n },
      { source: 'BUCKET', liquidity: 500n * SUI_UNIT, feeBps: 5n },
    ],
    legs: [cetusLegPool, redeemLeg],
    gasCostMist: 1_000_000n,
  });
  assert.equal(reuseRes.ok, true);
  assert.equal(reuseRes.best.source, 'BUCKET', 'paid lender wins when Cetus flash-swap would reuse its own borrowed pool');
  const cetusRejected = reuseRes.rejectedLenders.find((r) => r.source === 'CETUS_FLASH_SWAP');
  assert.equal(cetusRejected?.reason, 'FLASH_SWAP_POOL_REUSED_IN_ROUTE');

  // 3. CETUS_FLASH_SWAP with missing poolId on a route containing a Cetus pool fails closed:
  const missingPoolIdRes = optimizeSuiFlashloan({
    lenders: [
      { source: 'CETUS_FLASH_SWAP', liquidity: 500n * SUI_UNIT, feeBps: 1n },
      { source: 'BUCKET', liquidity: 500n * SUI_UNIT, feeBps: 5n },
    ],
    legs: [cetusLegPool, redeemLeg],
    gasCostMist: 1_000_000n,
  });
  assert.equal(missingPoolIdRes.best.source, 'BUCKET');
  assert.equal(
    missingPoolIdRes.rejectedLenders.find((r) => r.source === 'CETUS_FLASH_SWAP')?.reason,
    'CETUS_FLASH_SWAP_POOL_ID_REQUIRED',
  );

  // 4. Split leg [cetusLegPool (superior price), turbosLegPool (worse price)]:
  //    CETUS_FLASH_SWAP borrowing from cetusLegPool MUST exclude cetusLegPool and NOT share Bucket's cached cycle!
  const turbosLegPool = {
    kind: 'cpmm',
    venue: 'turbos',
    poolId: '0x' + '33'.repeat(32),
    reserveIn: 1_000n * SUI_UNIT,
    reserveOut: 1_020n * SUI_UNIT, // only +2% edge (much worse than cetusLegPool's +5%)
    feeBps: 5n,
  };
  const splitIsolRes = optimizeSuiFlashloan({
    lenders: [
      { source: 'BUCKET', liquidity: 300n * SUI_UNIT, feeBps: 5n },
      { source: 'CETUS_FLASH_SWAP', poolId: '0x11', liquidity: 300n * SUI_UNIT, feeBps: 1n },
    ],
    legs: [[cetusLegPool, turbosLegPool], redeemLeg],
    gasCostMist: 1_000_000n,
  });
  assert.equal(splitIsolRes.ok, true);
  const bucketSplit = splitIsolRes.evaluatedLenders.find((l) => l.source === 'BUCKET');
  const cetusSplit = splitIsolRes.evaluatedLenders.find((l) => l.source === 'CETUS_FLASH_SWAP');
  assert.ok(bucketSplit && cetusSplit);
  assert.equal(splitIsolRes.best.source, 'BUCKET', 'Bucket using full [Cetus+Turbos] split beats Cetus excluded from its own pool');
  assert.ok(bucketSplit.netProfitMist > cetusSplit.netProfitMist, 'Cetus did NOT share cached output from route containing its own pool');
  // Verify cetusSplit's leg 0 allocations NEVER reference CETUS_POOL_ID:
  const cetusLeg0Ids = cetusSplit.cycle.hopQuotes[0].allocations.map((a) => a.poolId);
  assert.equal(cetusLeg0Ids.includes(CETUS_POOL_ID), false, 'borrowed Cetus pool is strictly excluded from Cetus flash-swap leg');
});

test('P3 #3: one at-limit CLMM pool in a multi-pool leg is skipped cleanly instead of sinking the route', () => {
  const atLimitPool = {
    kind: 'clmm',
    venue: 'cetus',
    poolId: '0x' + 'aa'.repeat(32),
    aToB: true,
    sqrtPriceX64: Q64_ONE,
    sqrtPriceLimitX64: Q64_ONE, // already at limit -> CLMM_INVALID_LIMIT!
    liquidity: 1_000_000_000_000n,
    feePpm: 500n,
  };
  const healthyPool = {
    kind: 'clmm',
    venue: 'turbos',
    poolId: '0x' + 'bb'.repeat(32),
    aToB: true,
    sqrtPriceX64: scaledSqrtX64(103n, 100n),
    liquidity: 2_000_000_000_000n,
    feePpm: 500n,
  };

  // Leg with [atLimitPool, healthyPool] MUST succeed using healthyPool (index 1) and report atLimitPool in skippedPools:
  const split = optimizeSplitExecution([atLimitPool, healthyPool], 10_000_000_000n, { requireFullFill: true });
  assert.equal(split.ok, true);
  assert.equal(split.splitUsed, false);
  assert.equal(split.allocations.length, 1);
  assert.equal(split.allocations[0].poolIndex, 1, 'preserves original caller poolIndex');
  assert.equal(split.allocations[0].venue, 'turbos');
  assert.equal(split.skippedPools.length, 1);
  assert.equal(split.skippedPools[0].poolIndex, 0);
  assert.equal(split.skippedPools[0].reason, 'CLMM_INVALID_LIMIT');

  // Same in quoteMultiHopCycle with both allowSplit: true and allowSplit: false:
  const redeem = { kind: 'linear', venue: 'haedal', rateNum: 100n, rateDen: 100n, feePpm: 0n };
  assert.equal(quoteMultiHopCycle([[atLimitPool, healthyPool], redeem], 10_000_000_000n, { allowSplit: true }).ok, true);
  assert.equal(quoteMultiHopCycle([[atLimitPool, healthyPool], redeem], 10_000_000_000n, { allowSplit: false }).ok, true);

  // If ALL pools in the leg are at-limit/unusable, return { ok: false, exhausted: true } cleanly without crashing:
  const allBad = optimizeSplitExecution([atLimitPool], 10_000_000_000n);
  assert.equal(allBad.ok, false);
  assert.equal(allBad.exhausted, true);
  assert.equal(allBad.skippedPools.length, 1);
});

test('P3 #4: scheduleParallelGasCoinLanes computes the 1.00 SUI reserve floor over spendable coins only (excluding quarantined coins)', () => {
  const QUARANTINED_ID = '0x' + 'f1'.repeat(32);
  const SPENDABLE_ID = '0x' + 'f2'.repeat(32);
  const opp = [{ id: 'opp_spendable_floor', netProfitMist: 5_000_000n, gasBudgetMist: 50_000_000n, sharedObjects: [['0x' + '11'.repeat(32), 1n, true]] }];

  // Quarantined coin holds 5.00 SUI, spendable coin holds 0.80 SUI (< 1.00 SUI floor):
  // Total pool balance is 5.80 SUI, but spendable balance is ONLY 0.80 SUI -> MUST refuse!
  const blocked = scheduleParallelGasCoinLanes({
    opportunities: opp,
    gasCoins: [
      { coinId: QUARANTINED_ID, version: 1n, balanceMist: 5_000_000_000n },
      { coinId: SPENDABLE_ID, version: 1n, balanceMist: 800_000_000n },
    ],
    quarantinedCoinIds: [QUARANTINED_ID],
  });
  assert.equal(blocked.scheduledCount, 0, 'quarantined 5 SUI coin MUST NOT satisfy the 1.00 SUI spendable reserve floor');
  assert.equal(blocked.spendablePoolBalanceMist, 800_000_000n);
  assert.equal(blocked.totalPoolBalanceMist, 5_800_000_000n);
  assert.equal(blocked.deferred[0].reason, 'SUI_POOL_GAS_RESERVE_BELOW_1_SUI_FLOOR');

  // Once spendable coins reach 1.20 SUI (leaving 1.15 SUI >= 1.00 SUI after 0.05 SUI budget), scheduling succeeds!
  const ok = scheduleParallelGasCoinLanes({
    opportunities: opp,
    gasCoins: [
      { coinId: QUARANTINED_ID, version: 1n, balanceMist: 5_000_000_000n, needsResync: true },
      { coinId: SPENDABLE_ID, version: 1n, balanceMist: 1_200_000_000n },
    ],
  });
  assert.equal(ok.scheduledCount, 1);
  assert.equal(ok.scheduled[0].gasCoinId, SPENDABLE_ID);
  assert.equal(ok.spendablePoolBalanceMist, 1_200_000_000n);
});

test('P3 #5: state.accountedQuarantines is bounded to MAX_ACCOUNTED_QUARANTINES while always preserving active quarantine keys', (t) => {
  const dir = makeTempDir(t, 'w67max-bounded-aq-');
  const activeCoin = '0x' + 'ee'.repeat(32);
  const activeDigest = toBase58(Buffer.alloc(32, 0x2a));
  const activeFingerprint = 'f'.repeat(64);
  const activeKey = JSON.stringify([activeCoin, activeDigest, activeFingerprint]);

  // Seed breaker_state.json with 2,500 historical accountedQuarantines PLUS the active key at position 0 (oldest!):
  const oversized = [activeKey];
  for (let i = 0; i < MAX_ACCOUNTED_QUARANTINES + 500; i += 1) {
    oversized.push(JSON.stringify([`0x${String(i).padStart(64, '0')}`, null, `fp_${i}`]));
  }
  writeFileSync(join(dir, BREAKER_STATE_FILE), JSON.stringify({
    version: 1,
    tripped: false,
    unresolved: 0,
    reverts: [],
    accountedQuarantines: oversized,
  }) + '\n');
  writeFileSync(join(dir, COIN_QUARANTINES_FILE), JSON.stringify({
    version: 1,
    quarantined: [{
      coinId: activeCoin,
      version: '700',
      expirationEpoch: '9',
      budgetMist: BUDGET.toString(),
      txDigest: activeDigest,
      fingerprint: activeFingerprint,
      accounted: false,
    }],
  }) + '\n');

  const breaker = createSuiBreaker({ stateDir: dir });
  const st = breaker.status(INITIAL_MS);
  assert.equal(st.blocked, false);

  const persisted = JSON.parse(readFileSync(join(dir, BREAKER_STATE_FILE), 'utf8'));
  assert.equal(persisted.accountedQuarantines.length, MAX_ACCOUNTED_QUARANTINES, 'trimmed to exact MAX_ACCOUNTED_QUARANTINES cap');
  assert.equal(persisted.accountedQuarantines.includes(activeKey), true, 'active quarantine key is NEVER evicted even if oldest');

  // Crash-replay idempotency still holds: observing the active coin does NOT double-charge revert gas!
  const obs = breaker.observeQuarantinedCoin(
    { coinId: activeCoin, txDigest: activeDigest },
    { advanced: true, expired: false, confirmedSuccess: false },
    INITIAL_MS,
  );
  assert.equal(obs.spentMist, 0n, 'active key preserved in bounded accountedQuarantines prevented duplicate revert charge');
});
