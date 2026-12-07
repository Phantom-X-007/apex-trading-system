import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { asQuorumRpc } from "./_quorum_rpc_fixture.mjs";
import { abiEncode } from "../../../keepers_evm/executor_v3_encoder.mjs";
import { functionSelector, keccak256Hex } from "../../../keepers_evm/evm_live_signer.mjs";
import { v4PoolKey } from "../../univ4_fluid_live_plans.mjs";
import {
  aggregateFluidBranchCascade,
  decodeAaveV3ReserveConfig,
  decodeFluidLiquidation,
  decodeFluidPoolReserves,
  decodeFluidVaultLiquidationPenaltyBps,
  decodeFluidVaultState,
  decodeUniV4TickBitmapWord,
  decodeUniV4TickInfo,
  discoverFluidOpportunities,
  rankFluidLiquidations,
  STATE_VIEW_GET_TICK_BITMAP_SELECTOR,
  STATE_VIEW_GET_TICK_INFO_SELECTOR,
} from "../../fluid_live_discovery.mjs";
import {
  makeFluidSwapQuote,
  makeSplitExitQuote,
  makeUniV4MultiTickQuote,
  quoteSplitExit,
  quoteUniV4MultiTick,
  sizeFlashloan,
  tickToSqrtPriceX96,
  V4_MIN_SQRT_PRICE_LIMIT,
  V4_MIN_SQRT_PRICE_X96,
  v4TickPriceLimit,
} from "../../flashloan_optimal_sizer.mjs";
import {
  bindDiscoveredFlashPlan,
  loadRunnerConfig,
  quoteEvmV3V4ExactTwin,
  runScanOnce,
} from "../../univ4_fluid_runner.mjs";
import {
  LIVE_BROADCAST_CAPABLE,
  padAddress,
  padInt256,
  padUint256,
  READ_ONLY_RPC_METHODS,
  ZERO_ADDRESS,
} from "../../rpc_safety.mjs";

const addr = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const [
  vaultA, vaultB, tokenDebt, tokenCol, manager, view, vaultResolver,
  fluidDex, dexResolver, morphoLender, aavePool, aaveAToken, oracleAddr,
] = Array.from({ length: 13 }, (_, i) => addr(i + 0x100));

const BLOCK_HASH = `0x${"cd".repeat(32)}`;
const NOW_MS = 1_800_000_002_000;
const NOW_S = 1_800_000_000n;
const asWords = (...words) => `0x${words.map((w) => typeof w === "bigint" ? padInt256(w) : padAddress(w)).join("")}`;

function computePoolId(poolKey) {
  return keccak256Hex(Buffer.from(
    padAddress(poolKey.currency0)
      + padAddress(poolKey.currency1)
      + padUint256(BigInt(poolKey.fee))
      + padInt256(BigInt(poolKey.tickSpacing))
      + padAddress(poolKey.hooks ?? ZERO_ADDRESS),
    "hex",
  ));
}

function packBitmapWords(ticks, spacing) {
  const sp = BigInt(spacing);
  const byWord = new Map();
  for (const rawTick of ticks) {
    const t = BigInt(rawTick);
    const compressed = t / sp - (t % sp < 0n ? 1n : 0n);
    const wordPos = compressed >> 8n;
    const bitPos = ((compressed % 256n) + 256n) % 256n;
    byWord.set(wordPos, (byWord.get(wordPos) ?? 0n) | (1n << bitPos));
  }
  return byWord;
}

function packFluidVariables2({
  supplyRateMagnifier = 10_000n,
  borrowRateMagnifier = 10_000n,
  collateralFactor = 800n,
  liquidationThreshold = 850n,
  liquidationMaxLimit = 900n,
  withdrawGap = 50n,
  liquidationPenalty = 350n,
  borrowFee = 10n,
  oracle = oracleAddr,
  flags = 5n,
} = {}) {
  return (supplyRateMagnifier & 0xffffn)
    | ((borrowRateMagnifier & 0xffffn) << 16n)
    | ((collateralFactor & 0x3ffn) << 32n)
    | ((liquidationThreshold & 0x3ffn) << 42n)
    | ((liquidationMaxLimit & 0x3ffn) << 52n)
    | ((withdrawGap & 0x3ffn) << 62n)
    | ((liquidationPenalty & 0x3ffn) << 72n)
    | ((borrowFee & 0x3ffn) << 82n)
    | (BigInt(oracle) << 92n)
    | ((flags & 0xfn) << 252n);
}

function packAaveV3Config({
  ltvBps = 7700n,
  liquidationThresholdBps = 8000n,
  liquidationBonusBps = 10_500n,
  decimals = 6n,
  isActive = true,
  isFrozen = false,
  borrowingEnabled = true,
  stableRateBorrowingEnabled = false,
  isPaused = false,
  isolationModeBorrowingEnabled = false,
  siloedBorrowing = false,
  flashLoanEnabled = true,
  reserveFactorBps = 1000n,
  borrowCap = 50_000_000n,
  supplyCap = 100_000_000n,
  eModeCategory = 1n,
} = {}) {
  let v = (ltvBps & 0xffffn)
    | ((liquidationThresholdBps & 0xffffn) << 16n)
    | ((liquidationBonusBps & 0xffffn) << 32n)
    | ((decimals & 0xffn) << 48n)
    | ((reserveFactorBps & 0xffffn) << 64n)
    | ((borrowCap & ((1n << 36n) - 1n)) << 80n)
    | ((supplyCap & ((1n << 36n) - 1n)) << 116n)
    | ((eModeCategory & 0xffn) << 168n);
  if (isActive) v |= 1n << 56n;
  if (isFrozen) v |= 1n << 57n;
  if (borrowingEnabled) v |= 1n << 58n;
  if (stableRateBorrowingEnabled) v |= 1n << 59n;
  if (isPaused) v |= 1n << 60n;
  if (isolationModeBorrowingEnabled) v |= 1n << 61n;
  if (siloedBorrowing) v |= 1n << 62n;
  if (flashLoanEnabled) v |= 1n << 63n;
  return v;
}

// -----------------------------------------------------------------------------
// 1. Exact-BigInt Multi-Tick UniV4 Crossing & Rust Parity
// -----------------------------------------------------------------------------

test("makeUniV4MultiTickQuote matches single-tick inside interval and matches Rust twin across 4 crossed ticks", () => {
  const spacing = 60n;
  const curTick = 20n;
  const s0 = tickToSqrtPriceX96(curTick);
  const L0 = 10n ** 18n;
  const feePpm = 500n;

  // Direction A: zeroForOne = true (price falling through ticks 0, -60, -120, -180)
  const downTicks = [
    { tick: 0n, liquidityNet: -3n * 10n ** 17n },    // crossing down adds +0.3e18 (L -> 1.3e18)
    { tick: -60n, liquidityNet: -5n * 10n ** 17n },  // crossing down adds +0.5e18 (L -> 1.8e18)
    { tick: -120n, liquidityNet: 4n * 10n ** 17n },  // crossing down removes -0.4e18 (L -> 1.4e18)
    { tick: -180n, liquidityNet: -6n * 10n ** 17n }, // crossing down adds +0.6e18 (L -> 2.0e18)
  ];
  const downLimit = tickToSqrtPriceX96(-240n) + 1n;
  const singleDown = makeUniV4MultiTickQuote({
    sqrtPriceX96: s0, liquidity: L0, feePpm, zeroForOne: true, tick: curTick, spacing,
  });
  const multiDown = makeUniV4MultiTickQuote({
    sqrtPriceX96: s0, liquidity: L0, feePpm, zeroForOne: true, ticks: downTicks, sqrtPriceLimitX96: downLimit,
  });

  // Inside current tick interval (0..60): bit-for-bit identical to single-tick & Rust twin
  for (const amt of [0n, 1n, 10_000n, 10n ** 14n, 5n * 10n ** 14n]) {
    const outSingle = singleDown(amt);
    const outMulti = multiDown(amt);
    assert.notEqual(outSingle, null);
    assert.equal(outMulti, outSingle, `inside-tick mismatch at amt=${amt}`);
    const rustTwin = quoteEvmV3V4ExactTwin(amt, {
      sqrt_price_x96: s0, liquidity: L0, fee_ppm: feePpm, zero_for_one: true,
      sqrt_price_limit_x96: downLimit,
      ticks: downTicks.map((t) => [tickToSqrtPriceX96(t.tick), t.liquidityNet]),
    });
    assert.equal(outMulti, rustTwin.amount_out);
  }

  // Large whale swap crossing 4 initialized ticks: single-tick returns null, multi-tick succeeds & matches Rust twin!
  const whaleIn = 14n * 10n ** 15n;
  assert.equal(singleDown(whaleIn), null, "single-tick must fail closed beyond tick 0");
  const multiDetail = multiDown.detail(whaleIn);
  assert.ok(multiDetail !== null, "multi-tick must fill whale swap across 4 ticks");
  assert.ok(multiDetail.ticksCrossed >= 3, `expected >= 3 ticks crossed, got ${multiDetail.ticksCrossed}`);
  const rustWhale = quoteEvmV3V4ExactTwin(whaleIn, {
    sqrt_price_x96: s0, liquidity: L0, fee_ppm: feePpm, zero_for_one: true,
    sqrt_price_limit_x96: downLimit,
    ticks: downTicks.map((t) => [tickToSqrtPriceX96(t.tick), t.liquidityNet]),
  });
  assert.equal(multiDetail.amountOut, rustWhale.amount_out);
  assert.equal(multiDetail.fee, rustWhale.fee);
  assert.equal(multiDetail.sqrtPriceEndX96, rustWhale.sqrt_price_end_x96);
  assert.equal(multiDetail.liquidityEnd, rustWhale.liquidity_end);
  assert.equal(BigInt(multiDetail.ticksCrossed), rustWhale.ticks_crossed);

  // Direction B: zeroForOne = false (price rising through ticks 60, 120, 180, 240)
  const upTicks = [
    { tick: 60n, liquidityNet: 4n * 10n ** 17n },
    { tick: 120n, liquidityNet: 6n * 10n ** 17n },
    { tick: 180n, liquidityNet: -3n * 10n ** 17n },
    { tick: 240n, liquidityNet: 5n * 10n ** 17n },
  ];
  const upLimit = tickToSqrtPriceX96(300n) - 1n;
  const singleUp = makeUniV4MultiTickQuote({
    sqrtPriceX96: s0, liquidity: L0, feePpm, zeroForOne: false, tick: curTick, spacing,
  });
  const multiUp = makeUniV4MultiTickQuote({
    sqrtPriceX96: s0, liquidity: L0, feePpm, zeroForOne: false, ticks: upTicks, sqrtPriceLimitX96: upLimit,
  });
  assert.equal(multiUp(5n * 10n ** 14n), singleUp(5n * 10n ** 14n));
  assert.equal(singleUp(whaleIn), null);
  const upDetail = multiUp.detail(whaleIn);
  assert.ok(upDetail !== null && upDetail.ticksCrossed >= 3);
  const rustUp = quoteEvmV3V4ExactTwin(whaleIn, {
    sqrt_price_x96: s0, liquidity: L0, fee_ppm: feePpm, zero_for_one: false,
    sqrt_price_limit_x96: upLimit,
    ticks: upTicks.map((t) => [tickToSqrtPriceX96(t.tick), t.liquidityNet]),
  });
  assert.equal(upDetail.amountOut, rustUp.amount_out);
  assert.equal(upDetail.liquidityEnd, rustUp.liquidity_end);

  // Zero-liquidity gap crossing + fail-closed when tick drives liquidity negative
  const gapRes = quoteUniV4MultiTick(10n ** 14n, {
    sqrtPriceX96: s0, liquidity: 0n, feePpm: 500n, zeroForOne: true,
    ticks: [{ tick: 0n, liquidityNet: -L0 }],
    sqrtPriceLimitX96: tickToSqrtPriceX96(-60n) + 1n,
  });
  assert.equal(gapRes.ticksCrossed, 1);
  assert.ok(gapRes.amountOut > 0n);

  const negLiqQuote = makeUniV4MultiTickQuote({
    sqrtPriceX96: s0, liquidity: 10n ** 15n, feePpm: 500n, zeroForOne: true,
    ticks: [{ tick: 0n, liquidityNet: 2n * 10n ** 15n }],
    sqrtPriceLimitX96: tickToSqrtPriceX96(-60n) + 1n,
  });
  assert.equal(negLiqQuote(10n ** 15n), null, "negative post-crossing liquidity must fail closed");
});

test("multi-tick UniV4 crossing unlocks 3-10x larger flashloan size and >3x net profit on whale Fluid liquidation", () => {
  const spacing = 60n;
  const curTick = 20n;
  const s0 = tickToSqrtPriceX96(curTick);
  const L0 = 20n * 10n ** 18n; // moderate liquidity inside current tick (profitable single-tick baseline)
  const feePpm = 500n;
  // Whale liquidation seizes collateral at 5% bonus (colAmt = 1.05 * debtAmt)
  const bonusQuote = (swapQuote) => (borrow) => swapQuote((borrow * 105n) / 100n);

  const singleV4 = makeUniV4MultiTickQuote({
    sqrtPriceX96: s0, liquidity: L0, feePpm, zeroForOne: true, tick: curTick, spacing,
  });
  const multiV4 = makeUniV4MultiTickQuote({
    sqrtPriceX96: s0, liquidity: L0, feePpm, zeroForOne: true,
    ticks: [
      { tick: 0n, liquidityNet: -40n * 10n ** 18n },    // deep LP band below tick 0 (L -> 60e18)
      { tick: -60n, liquidityNet: -60n * 10n ** 18n },  // deeper LP band (L -> 120e18)
      { tick: -120n, liquidityNet: -40n * 10n ** 18n }, // L -> 160e18
      { tick: -180n, liquidityNet: 40n * 10n ** 18n },  // L -> 120e18
    ],
    sqrtPriceLimitX96: tickToSqrtPriceX96(-240n) + 1n,
  });

  const baseSizerCfg = {
    sources: [{ kind: "UNIV4", provider: manager, token: tokenDebt, capacity: 500n * 10n ** 18n, feeBps: 0n }],
    maxBorrow: 500n * 10n ** 18n,
    gasUnits: 250_000n,
    baseFeePerGasWei: 1_000_000_000n,
    l1DataFeeWei: 0n,
    weiNumerator: 1n,
    weiDenominator: 1n,
    bidShareBps: 5000n,
  };

  const singleSized = sizeFlashloan({ ...baseSizerCfg, quote: bonusQuote(singleV4) });
  const multiSized = sizeFlashloan({ ...baseSizerCfg, quote: bonusQuote(multiV4) });
  assert.ok(singleSized && multiSized);
  assert.ok(
    multiSized.borrowAmount >= singleSized.borrowAmount * 5n,
    `expected >=5x borrow size, got multi=${multiSized.borrowAmount} vs single=${singleSized.borrowAmount}`,
  );
  assert.ok(
    multiSized.netProfitWei >= singleSized.netProfitWei * 5n,
    `expected >=5x net profit, got multi=${multiSized.netProfitWei} vs single=${singleSized.netProfitWei}`,
  );
});

// -----------------------------------------------------------------------------
// 2. Cross-DEX Split-Liquidation Exit (Fluid DEX T1 + UniV4 Simultaneous Split)
// -----------------------------------------------------------------------------

test("makeSplitExitQuote splits whale Fluid liquidation across Fluid DEX T1 + UniV4 and strictly beats single venue", () => {
  const E12 = 10n ** 12n;
  const E18 = 10n ** 18n;
  // Fluid DEX T1 pool with 100 units reserve (suffers steep slippage on 40-unit whale dump)
  const fluidQuote = makeFluidSwapQuote({
    curves: [
      { input: 60n * E12, output: 60n * E12, realOutput: 45n * E12 },
      { input: 40n * E12, output: 40n * E12, realOutput: 35n * E12 },
    ],
    feePpm: 500n,
    inputScale: E18,
    outputScale: E18,
  });
  // UniV4 multi-tick pool centered near 1.0 with multi-tick liquidity across 6 ticks
  const s0 = tickToSqrtPriceX96(10n);
  const univ4Quote = makeUniV4MultiTickQuote({
    sqrtPriceX96: s0,
    liquidity: 400n * E18,
    feePpm: 500n,
    zeroForOne: true,
    ticks: [
      { tick: 0n, liquidityNet: -200n * E18 },
      { tick: -60n, liquidityNet: -200n * E18 },
      { tick: -120n, liquidityNet: -200n * E18 },
      { tick: -180n, liquidityNet: -100n * E18 },
      { tick: -240n, liquidityNet: -100n * E18 },
      { tick: -300n, liquidityNet: -100n * E18 },
    ],
    sqrtPriceLimitX96: tickToSqrtPriceX96(-600n) + 1n,
  });

  const splitQuote = makeSplitExitQuote([fluidQuote, univ4Quote]);
  const whaleCol = 15n * E18;
  const outFluid = fluidQuote(whaleCol);
  const outV4 = univ4Quote(whaleCol);
  const detail = splitQuote.detail(whaleCol);
  assert.ok(outFluid !== null && outV4 !== null && detail !== null);
  const bestSingle = outFluid > outV4 ? outFluid : outV4;
  assert.ok(detail.totalOut > bestSingle, `split (${detail.totalOut}) must beat best single (${bestSingle})`);
  assert.ok(detail.allocations[0] > 0n && detail.allocations[1] > 0n, "both venues must receive positive share");
  assert.equal(detail.allocations[0] + detail.allocations[1], whaleCol);
  assert.equal(detail.outputs[0] + detail.outputs[1], detail.totalOut);

  // Also test sizeFlashloan profit uplift with split exit vs either single venue!
  const bonus = (q) => (borrow) => q((borrow * 106n) / 100n);
  const sizerBase = {
    sources: [{ kind: "MORPHO", provider: morphoLender, token: tokenDebt, capacity: 100n * E18, feeBps: 0n }],
    maxBorrow: 100n * E18,
    gasUnits: 250_000n,
    baseFeePerGasWei: 1_000_000_000n,
    l1DataFeeWei: 0n,
    weiNumerator: 1n,
    weiDenominator: 1n,
    bidShareBps: 5000n,
  };
  const sizedFluid = sizeFlashloan({ ...sizerBase, quote: bonus(fluidQuote) });
  const sizedV4 = sizeFlashloan({ ...sizerBase, quote: bonus(univ4Quote) });
  const sizedSplit = sizeFlashloan({ ...sizerBase, quote: bonus(splitQuote) });
  const bestSingleNet = sizedFluid.netProfitWei > sizedV4.netProfitWei ? sizedFluid.netProfitWei : sizedV4.netProfitWei;
  assert.ok(
    sizedSplit.netProfitWei > bestSingleNet,
    `split netProfit (${sizedSplit.netProfitWei}) must strictly beat single venue (${bestSingleNet})`,
  );

  // Exceeding each single venue's max capacity individually, while sum of capacities fills cleanly!
  const cappedA = (x) => (x <= 1000n ? (x * 1000n) / (1000n + x / 2n) : null);
  const cappedB = (x) => (x <= 1000n ? (x * 1000n) / (1000n + x / 2n) : null);
  const splitCap = makeSplitExitQuote([cappedA, cappedB]);
  assert.equal(cappedA(1600n), null);
  assert.equal(cappedB(1600n), null);
  const capDet = splitCap.detail(1600n);
  assert.ok(capDet !== null);
  assert.equal(capDet.allocations[0] + capDet.allocations[1], 1600n);
  assert.equal(splitCap(2001n), null, "exceeding combined capacity must return null");
});

test("makeSplitExitQuote invariant: split output >= best single venue across 120 randomized 2-venue and 3-venue cases", () => {
  // Deterministic xorshift64* PRNG
  let seed = 0x9e3779b97f4a7c15n;
  const nextRand = () => {
    seed ^= seed >> 12n;
    seed ^= (seed << 25n) & ((1n << 64n) - 1n);
    seed ^= seed >> 27n;
    return (seed * 0x2545f4914f6cdd1dn) & ((1n << 64n) - 1n);
  };
  const randRange = (lo, hi) => lo + (nextRand() % (hi - lo + 1n));

  let strictlyImprovedCount = 0;
  for (let trial = 0; trial < 120; trial++) {
    const venueCount = trial < 80 ? 2 : 3;
    const venues = [];
    for (let v = 0; v < venueCount; v++) {
      if (v % 2 === 0) {
        // Fluid-style constant product curve with randomized depth, rate, fee, and cap
        const resIn = randRange(10_000n, 500_000n);
        const resOut = randRange(10_000n, 500_000n);
        const feePpm = randRange(100n, 3_000n);
        const cap = randRange(resIn / 3n, resIn * 2n);
        venues.push((x) => {
          if (x > cap) return null;
          if (x === 0n) return 0n;
          const afterFee = (x * (1_000_000n - feePpm)) / 1_000_000n;
          return (afterFee * resOut) / (resIn + afterFee);
        });
      } else {
        // UniV4 multi-tick pool with randomized liquidity & positive/negative tick deltas (including non-concave jumps!)
        const curTick = randRange(-60n, 60n);
        const s0 = tickToSqrtPriceX96(curTick);
        const L0 = randRange(50_000n, 800_000n);
        const add1 = randRange(10_000n, 1_500_000n); // non-concave liquidity jump!
        const add2 = randRange(10_000n, 1_000_000n);
        const baseTick = curTick - ((curTick % 60n + 60n) % 60n);
        const ticks = [
          { tick: baseTick, liquidityNet: -add1 },
          { tick: baseTick - 60n, liquidityNet: -add2 },
          { tick: baseTick - 120n, liquidityNet: add1 / 2n },
        ];
        const limit = tickToSqrtPriceX96(baseTick - 240n) + 1n;
        venues.push(makeUniV4MultiTickQuote({
          sqrtPriceX96: s0,
          liquidity: L0,
          feePpm: randRange(100n, 3_000n),
          zeroForOne: true,
          ticks,
          sqrtPriceLimitX96: limit,
        }));
      }
    }

    const input = randRange(100n, 150_000n);
    const singleOuts = venues.map((fn) => fn(input));
    let bestSingle = null;
    for (const out of singleOuts) {
      if (out !== null && (bestSingle === null || out > bestSingle)) bestSingle = out;
    }

    const det = quoteSplitExit(input, venues);
    if (bestSingle !== null) {
      assert.ok(det !== null, `trial ${trial}: split returned null when single venue succeeded (${bestSingle})`);
      assert.ok(det.totalOut >= bestSingle, `trial ${trial}: split ${det.totalOut} < bestSingle ${bestSingle}`);
      if (det.totalOut > bestSingle) strictlyImprovedCount++;
    }
    if (det !== null) {
      const allocSum = det.allocations.reduce((a, b) => a + b, 0n);
      const outSum = det.outputs.reduce((a, b) => a + b, 0n);
      assert.equal(allocSum, input, `trial ${trial}: allocation conservation failed`);
      assert.equal(outSum, det.totalOut, `trial ${trial}: output conservation failed`);
    }
  }
  assert.ok(strictlyImprovedCount >= 40, `expected split to strictly outperform in >=40/120 trials, got ${strictlyImprovedCount}`);
});

// -----------------------------------------------------------------------------
// 3. Fluid Multi-Branch Cascade Valuation & Ranking
// -----------------------------------------------------------------------------

test("aggregateFluidBranchCascade & rankFluidLiquidations capture multi-branch drawdowns within getVaultLiquidation ceiling", () => {
  // Unordered consecutive underwater branches during sharp ETH drawdown (branches 5 -> 4 -> 3)
  const cascade = aggregateFluidBranchCascade({
    ceilingDebtAmt: 420_000n,
    ceilingColAmt: 441_000n,
    liquidationPenaltyBps: 500n,
    branches: [
      { branchId: 3n, topTick: -80n, minimaTick: -120n, debtAmt: 200_000n, colAmt: 210_000n },
      { branchId: 5n, topTick: -10n, minimaTick: -40n, debtAmt: 150_000n, colAmt: 157_500n },
      { branchId: 4n, topTick: -40n, minimaTick: -80n, debtAmt: 180_000n, colAmt: 189_000n },
    ],
  });

  assert.equal(cascade.debtAmt, 420_000n, "must capture full getVaultLiquidation ceiling");
  assert.equal(cascade.colAmt, 441_000n, "collateral strictly within ceiling");
  assert.equal(cascade.cascadeBranchCount, 3n);
  assert.equal(cascade.isMultiBranchCascade, true);
  assert.equal(cascade.cascadeTickSpan, 110n);
  assert.deepEqual(
    cascade.cascadeBranches.map((b) => [b.branchId, b.absorbedDebtAmt]),
    [[5n, 150_000n], [4n, 180_000n], [3n, 90_000n]],
  );

  // Never fabricates debt above available branch sum even when ceiling is higher
  const underCeiling = aggregateFluidBranchCascade({
    ceilingDebtAmt: 900_000n,
    ceilingColAmt: 945_000n,
    branches: [
      { branchId: 2n, topTick: -10n, minimaTick: -30n, debtAmt: 100_000n },
      { branchId: 1n, topTick: -30n, minimaTick: -50n, debtAmt: 150_000n },
    ],
  });
  assert.equal(underCeiling.debtAmt, 250_000n);
  assert.ok(underCeiling.colAmt <= 945_000n);

  // Deterministic ranking puts deeper/higher-bonus cascade ahead of smaller single-branch vault
  const ranked = rankFluidLiquidations([
    { vault: vaultA, debtToken: tokenDebt, debtAmt: 50_000n, liquidationPenaltyBps: 300n, cascadeBranchCount: 1n, cascadeTickSpan: 10n },
    { vault: vaultB, debtToken: tokenDebt, debtAmt: 420_000n, liquidationPenaltyBps: 500n, cascadeBranchCount: 3n, cascadeTickSpan: 110n },
  ]);
  assert.equal(ranked[0].vault, vaultB);
  assert.equal(ranked[1].vault, vaultA);
});

// -----------------------------------------------------------------------------
// 4. Mainnet-Layout ABI Decode Fixtures (closes #695 Claude-2 P2 test gap)
// -----------------------------------------------------------------------------

test("mainnet-layout ABI decode fixtures verify exact word offsets and bitfields for Fluid, UniV4 StateView, and Aave V3", () => {
  // 4A. Fluid VaultResolver.getVaultLiquidation(address,uint256) — 10-word VaultLiquidation struct
  const nativeToken = "0xEeeeeEeeeEeEeeEeEeEeeEEEeeeeEeeeeeeeEEeE";
  const liqEncoded = abiEncode(
    ["address", "address", "address", "address", "address", "uint256", "uint256", "uint256", "uint256", "uint256"],
    [vaultA, tokenDebt, nativeToken, ZERO_ADDRESS, ZERO_ADDRESS, 250_000_000n, 105_000_000_000_000_000n, 1n, 999n, 777n],
  );
  const decLiq = decodeFluidLiquidation(liqEncoded, vaultA);
  assert.deepEqual(decLiq, {
    debtToken: tokenDebt,
    collateralToken: ZERO_ADDRESS, // Fluid native 0xeeee... normalizes to ZERO_ADDRESS
    usesShares: false,
    debtAmt: 250_000_000n,
    colAmt: 105_000_000_000_000_000n,
  });
  // Smart-collateral / smart-debt flag at words 3 and 4
  const smartColLiq = abiEncode(
    ["address", "address", "address", "address", "address", "uint256", "uint256", "uint256", "uint256", "uint256"],
    [vaultA, tokenDebt, tokenCol, ZERO_ADDRESS, fluidDex, 100n, 200n, 0n, 0n, 0n],
  );
  assert.equal(decodeFluidLiquidation(smartColLiq, vaultA).usesShares, true);
  assert.throws(() => decodeFluidLiquidation(liqEncoded, vaultB), /VAULT_MISMATCH/);

  // 4B. Fluid DexReservesResolver.getPoolReservesAdjusted(address) — 31-word PoolWithReserves struct
  // Verifies words 0..4 header, words 5..8 CollateralReserves, words 9..10 token0Debt/token1Debt (skipped),
  // words 11..14 DebtReserves, words 15..26 DexLimits!
  const reservesEncoded = abiEncode(
    [
      "address", "address", "address", "uint256", "uint256",
      "uint256", "uint256", "uint256", "uint256", // words 5..8: CollateralReserves
      "uint256", "uint256",                       // words 9..10: token0Debt, token1Debt (NON-ZERO sentinel!)
      "uint256", "uint256", "uint256", "uint256", // words 11..14: DebtReserves
      "uint256", "uint256", "uint256",            // words 15..17: withdrawableToken0
      "uint256", "uint256", "uint256",            // words 18..20: withdrawableToken1
      "uint256", "uint256", "uint256",            // words 21..23: borrowableToken0
      "uint256", "uint256", "uint256",            // words 24..26: borrowableToken1
      "uint256", "uint256", "uint256", "uint256", // words 27..30: tail
    ],
    [
      fluidDex, tokenDebt, tokenCol, 500n, 3_000n * 10n ** 27n,
      111n * 10n ** 12n, 222n * 10n ** 12n, 333n * 10n ** 12n, 444n * 10n ** 12n,
      999_999_999n, 888_888_888n,
      555n * 10n ** 12n, 666n * 10n ** 12n, 777n * 10n ** 12n, 888n * 10n ** 12n,
      10n ** 15n, 2n * 10n ** 15n, 600n,
      10n ** 15n, 2n * 10n ** 15n, 600n,
      10n ** 15n, 2n * 10n ** 15n, 600n,
      10n ** 15n, 2n * 10n ** 15n, 600n,
      0n, 0n, 0n, 0n,
    ],
  );
  const decPool = decodeFluidPoolReserves(reservesEncoded, fluidDex, dexResolver);
  assert.equal(decPool.id, fluidDex);
  assert.equal(decPool.feePpm, 500n);
  assert.equal(decPool.centerPrice, 3_000n * 10n ** 27n);
  assert.equal(decPool.curves.length, 2);
  assert.deepEqual(decPool.curves[0], {
    real0: 111n * 10n ** 12n, real1: 222n * 10n ** 12n,
    reserve0: 333n * 10n ** 12n, reserve1: 444n * 10n ** 12n,
  });
  assert.deepEqual(decPool.curves[1], {
    real0: 555n * 10n ** 12n, real1: 666n * 10n ** 12n,
    reserve0: 777n * 10n ** 12n, reserve1: 888n * 10n ** 12n,
  });

  // 4C. Fluid getVaultVariables2Raw(address) — bitfield >>72 & 1023 isolated from all surrounding fields
  const packedVars2 = packFluidVariables2({
    supplyRateMagnifier: 10_000n,
    borrowRateMagnifier: 10_250n,
    collateralFactor: 820n,
    liquidationThreshold: 870n,
    liquidationMaxLimit: 920n,
    withdrawGap: 50n,
    liquidationPenalty: 425n, // bits 72..81
    borrowFee: 15n,
    oracle: oracleAddr,
    flags: 0xfn,
  });
  assert.equal(decodeFluidVaultLiquidationPenaltyBps(abiEncode(["uint256"], [packedVars2])), 425n);
  const maxPenaltyVars2 = packFluidVariables2({ liquidationPenalty: 1023n });
  assert.equal(decodeFluidVaultLiquidationPenaltyBps(abiEncode(["uint256"], [maxPenaltyVars2])), 1023n);

  // 4D. Fluid getVaultState(address) — 13-word VaultState + BranchState with negative ticks
  const vaultStateEncoded = abiEncode(
    ["uint256", "int256", "uint256", "uint256", "uint256", "uint256", "uint256", "int256", "uint256", "uint256", "uint256", "uint256", "int256"],
    [42n, -12n, 5n, 5n, 900_000n, 1_500_000n, 0n, -48n, 10n ** 18n, 123n, 250_000n, 4n, -96n],
  );
  const decState = decodeFluidVaultState(vaultStateEncoded);
  assert.equal(decState.topTick, -12n);
  assert.equal(decState.branch, 5n);
  assert.equal(decState.totalBranch, 5n);
  assert.equal(decState.totalBorrow, 900_000n);
  assert.equal(decState.branchMinTick, -48n);
  assert.equal(decState.branchDebtLiquidity, 250_000n);
  assert.equal(decState.baseBranchId, 4n);
  assert.equal(decState.baseBranchMinima, -96n);

  // 4E. Uniswap V4 StateView.getTickBitmap(bytes32,int16) & getTickInfo(bytes32,int24)
  assert.equal(STATE_VIEW_GET_TICK_BITMAP_SELECTOR, functionSelector("getTickBitmap(bytes32,int16)"));
  assert.equal(STATE_VIEW_GET_TICK_INFO_SELECTOR, functionSelector("getTickInfo(bytes32,int24)"));
  // Word -1 (compressed -256..-1): bits 0 (-256 -> -15360), 254 (-2 -> -120), 255 (-1 -> -60)
  const negWordMask = (1n << 0n) | (1n << 254n) | (1n << 255n);
  assert.deepEqual(
    decodeUniV4TickBitmapWord(-1n, abiEncode(["uint256"], [negWordMask]), 60n),
    [-15_360n, -120n, -60n],
  );
  // Word 0 (compressed 0..255): bits 0 (0), 1 (60), 255 (15300)
  const posWordMask = (1n << 0n) | (1n << 1n) | (1n << 255n);
  assert.deepEqual(
    decodeUniV4TickBitmapWord(0n, abiEncode(["uint256"], [posWordMask]), 60n),
    [0n, 60n, 15_300n],
  );
  // getTickInfo: (uint128 liquidityGross, int128 liquidityNet, uint256 feeGrowthOutside0X128, uint256 feeGrowthOutside1X128)
  const tickInfoEncoded = abiEncode(
    ["uint128", "int128", "uint256", "uint256"],
    [5n * 10n ** 18n, -3n * 10n ** 18n, 123456789n << 128n, 987654321n << 128n],
  );
  const decTick = decodeUniV4TickInfo(tickInfoEncoded);
  assert.equal(decTick.liquidityGross, 5n * 10n ** 18n);
  assert.equal(decTick.liquidityNet, -3n * 10n ** 18n);
  assert.equal(decTick.feeGrowthOutside0X128, 123456789n << 128n);
  assert.equal(decTick.feeGrowthOutside1X128, 987654321n << 128n);
  // Fail-closed: |liquidityNet| > liquidityGross or uint128 overflow
  const badNet = abiEncode(["uint128", "int128", "uint256", "uint256"], [100n, -101n, 0n, 0n]);
  assert.throws(() => decodeUniV4TickInfo(badNet), /NET_EXCEEDS_GROSS/);
  const overflowGross = abiEncode(["uint256", "int256", "uint256", "uint256"], [1n << 128n, 0n, 0n, 0n]);
  assert.throws(() => decodeUniV4TickInfo(overflowGross), /OVERFLOW/);

  // 4F. Aave V3 ReserveConfigurationMap (bits 56=active, 60=paused, 63=flashLoanEnabled)
  const aaveGoodWord = packAaveV3Config({ isActive: true, isPaused: false, flashLoanEnabled: true });
  const decAave = decodeAaveV3ReserveConfig(abiEncode(["uint256"], [aaveGoodWord]));
  assert.equal(decAave.isActive, true);
  assert.equal(decAave.isPaused, false);
  assert.equal(decAave.flashLoanEnabled, true);
  assert.equal(decAave.ltvBps, 7700n);
  assert.equal(decAave.liquidationThresholdBps, 8000n);
  assert.equal(decAave.decimals, 6n);
  assert.equal(decodeAaveV3ReserveConfig(packAaveV3Config({ isActive: false })).isActive, false);
  assert.equal(decodeAaveV3ReserveConfig(packAaveV3Config({ isPaused: true })).isPaused, true);
  assert.equal(decodeAaveV3ReserveConfig(packAaveV3Config({ flashLoanEnabled: false })).flashLoanEnabled, false);
});

// -----------------------------------------------------------------------------
// 5. End-to-End Discovery, Multi-Tick Bitmap Bounds, Aave Flags, Split-Exit & Runner Safety
// -----------------------------------------------------------------------------

function makeFullMainnetFixture({
  tickBitmapAvailable = true,
  failTickAt = null,
  aaveFlags = { isActive: true, isPaused: false, flashLoanEnabled: true },
  aaveATokenOverride = aaveAToken,
  changedHash = null,
  timestampS = NOW_S,
  denseTicks = false,
} = {}) {
  const poolKey = { currency0: tokenDebt, currency1: tokenCol, fee: 500, tickSpacing: 60, hooks: ZERO_ADDRESS };
  const poolId = computePoolId(poolKey);
  const curTick = 20n;
  const s0 = tickToSqrtPriceX96(curTick);

  // Ticks for zeroForOne=false (tokenCol -> tokenDebt, price rising: 60, 120, 180, 240)
  // and zeroForOne=true (tokenDebt -> tokenCol, price falling: 0, -60, -120, -180)
  const tickNetMap = new Map([
    [0n, -20n * 10n ** 18n],
    [-60n, -30n * 10n ** 18n],
    [-120n, -30n * 10n ** 18n],
    [-180n, -20n * 10n ** 18n],
    [60n, 25n * 10n ** 18n],
    [120n, 35n * 10n ** 18n],
    [180n, 35n * 10n ** 18n],
    [240n, 25n * 10n ** 18n],
  ]);
  if (denseTicks) {
    for (let k = 1; k <= 30; k++) {
      const upT = BigInt(k) * 60n;
      const dnT = -BigInt(k) * 60n;
      if (!tickNetMap.has(upT)) tickNetMap.set(upT, 10n ** 18n);
      if (!tickNetMap.has(dnT)) tickNetMap.set(dnT, -(10n ** 18n));
    }
  }
  const bitmapWords = packBitmapWords([...tickNetMap.keys()], 60n);

  const methodsSeen = [];
  let tickInfoQueries = 0;
  let bitmapQueries = 0;
  let extraVaultProbeCalls = 0;

  // On Fluid mainnet, getVaultLiquidation(vault, 0) already returns the protocol maximum liquidatable ceiling.
  // vaultA spans 2 adjacent underwater branches (ceiling 35e18 at 1.07x); vaultB is single-branch (3e18 at 1.04x).
  const vaultACeiling = 35n * 10n ** 18n;
  const vaultBCeiling = 3n * 10n ** 18n;

  // Fluid DEX T1 pool has moderate 12-decimal reserves so whale liquidation benefits strongly from splitting with UniV4!
  const E12 = 10n ** 12n;
  const fluidReservesPayload = abiEncode(
    [
      "address", "address", "address", "uint256", "uint256",
      "uint256", "uint256", "uint256", "uint256",
      "uint256", "uint256",
      "uint256", "uint256", "uint256", "uint256",
      ...Array(16).fill("uint256"),
    ],
    [
      fluidDex, tokenDebt, tokenCol, 500n, 10n ** 27n,
      30n * E12, 30n * E12, 35n * E12, 35n * E12,
      12n * E12, 12n * E12,
      20n * E12, 20n * E12, 25n * E12, 25n * E12,
      ...Array(16).fill(10n ** 15n),
    ],
  );
  const fluidSwapSim = makeFluidSwapQuote({
    curves: [
      { input: 35n * E12, output: 35n * E12, realOutput: 30n * E12 },
      { input: 25n * E12, output: 25n * E12, realOutput: 20n * E12 },
    ],
    feePpm: 500n,
    inputScale: 10n ** 18n,
    outputScale: 10n ** 18n,
  });

  const aaveConfigWord = packAaveV3Config(aaveFlags);
  const aaveReservePayload = abiEncode(
    [
      "uint256", "uint128", "uint128", "uint128", "uint128", "uint128",
      "uint40", "uint16", "address", "address", "address", "address",
      "uint128", "uint128", "uint128",
    ],
    [
      aaveConfigWord, 10n ** 27n, 0n, 10n ** 27n, 0n, 0n,
      NOW_S, 1n, aaveATokenOverride, addr(0x901), addr(0x902), addr(0x903),
      0n, 0n, 0n,
    ],
  );

  const makeRawRpc = (countStats) => ({
    async call(method, [tag] = []) {
      assert.ok(READ_ONLY_RPC_METHODS.has(method), `non-read-only RPC method: ${method}`);
      if (countStats) methodsSeen.push(method);
      if (method === "eth_chainId") return "0x1";
      assert.equal(method, "eth_getBlockByNumber");
      return {
        number: "0x100",
        hash: tag === "latest" ? BLOCK_HASH : (changedHash ?? BLOCK_HASH),
        timestamp: `0x${timestampS.toString(16)}`,
        baseFeePerGas: "0x3b9aca00", // 1 gwei
      };
    },
    async multicall3(batch, { blockTag }) {
      assert.deepEqual(blockTag, { blockHash: BLOCK_HASH, requireCanonical: true });
      if (countStats) methodsSeen.push("eth_call");
      return batch.map(({ target, callData, allowFailure }) => {
        assert.equal(allowFailure, true);
        const sel = callData.slice(0, 10);
        const words = callData.slice(10).match(/.{64}/g) ?? [];
        if (target === vaultResolver && sel === functionSelector("getVaultLiquidation(address,uint256)")) {
          const v = `0x${words[0].slice(24)}`;
          const reqAmt = BigInt(`0x${words[1]}`);
          if (countStats && reqAmt > 0n) extraVaultProbeCalls++;
          if (v === vaultA) {
            const debt = reqAmt === 0n ? vaultACeiling : (reqAmt > vaultACeiling ? vaultACeiling : reqAmt);
            const col = (debt * 107n) / 100n;
            return {
              success: true,
              returnData: abiEncode(
                ["address", "address", "address", "address", "address", "uint256", "uint256", "uint256", "uint256", "uint256"],
                [vaultA, tokenDebt, tokenCol, ZERO_ADDRESS, ZERO_ADDRESS, debt, col, 0n, 0n, 0n],
              ),
            };
          }
          if (v === vaultB) {
            const debt = reqAmt === 0n ? vaultBCeiling : (reqAmt > vaultBCeiling ? vaultBCeiling : reqAmt);
            const col = (debt * 104n) / 100n;
            return {
              success: true,
              returnData: abiEncode(
                ["address", "address", "address", "address", "address", "uint256", "uint256", "uint256", "uint256", "uint256"],
                [vaultB, tokenDebt, tokenCol, ZERO_ADDRESS, ZERO_ADDRESS, debt, col, 0n, 0n, 0n],
              ),
            };
          }
        }
        if (target === vaultResolver && sel === functionSelector("getVaultState(address)")) {
          const v = `0x${words[0].slice(24)}`;
          if (v === vaultA) {
            // Multi-branch cascade: branch 5 -> baseBranchId 4, totalBorrow 60e18
            return {
              success: true,
              returnData: abiEncode(
                ["uint256", "int256", "uint256", "uint256", "uint256", "uint256", "uint256", "int256", "uint256", "uint256", "uint256", "uint256", "int256"],
                [18n, -10n, 5n, 5n, 60n * 10n ** 18n, 100n * 10n ** 18n, 0n, -40n, 10n ** 18n, 0n, 10n * 10n ** 18n, 4n, -95n],
              ),
            };
          }
          return {
            success: true,
            returnData: abiEncode(
              ["uint256", "int256", "uint256", "uint256", "uint256", "uint256", "uint256", "int256", "uint256", "uint256", "uint256", "uint256", "int256"],
              [3n, -5n, 1n, 1n, vaultBCeiling, 10n * 10n ** 18n, 0n, -15n, 10n ** 18n, 0n, vaultBCeiling, 0n, 0n],
            ),
          };
        }
        if (target === vaultResolver && sel === functionSelector("getVaultVariables2Raw(address)")) {
          const v = `0x${words[0].slice(24)}`;
          const pen = v === vaultA ? 700n : 400n;
          return { success: true, returnData: abiEncode(["uint256"], [packFluidVariables2({ liquidationPenalty: pen })]) };
        }
        if (target === view && sel === functionSelector("poolManager()")) {
          return { success: true, returnData: asWords(manager) };
        }
        if (target === view && sel === functionSelector("getSlot0(bytes32)")) {
          assert.equal(`0x${words[0]}`, poolId);
          return { success: true, returnData: asWords(s0, curTick, 0n, 500n) };
        }
        if (target === view && sel === functionSelector("getLiquidity(bytes32)")) {
          return { success: true, returnData: asWords(4n * 10n ** 18n) };
        }
        if (target === view && sel === STATE_VIEW_GET_TICK_BITMAP_SELECTOR) {
          if (countStats) bitmapQueries++;
          if (!tickBitmapAvailable) return { success: false, returnData: "0x" };
          const wordPos = BigInt.asIntN(256, BigInt(`0x${words[1]}`));
          return { success: true, returnData: abiEncode(["uint256"], [bitmapWords.get(wordPos) ?? 0n]) };
        }
        if (target === view && sel === STATE_VIEW_GET_TICK_INFO_SELECTOR) {
          if (countStats) tickInfoQueries++;
          const t = BigInt.asIntN(256, BigInt(`0x${words[1]}`));
          if (failTickAt !== null && t === failTickAt) return { success: false, returnData: "0x" };
          const net = tickNetMap.get(t) ?? 0n;
          const gross = net < 0n ? -net + 10n ** 18n : net + 10n ** 18n;
          return { success: true, returnData: abiEncode(["uint128", "int128", "uint256", "uint256"], [gross, net, 1n << 128n, 2n << 128n]) };
        }
        if (target === dexResolver && sel === functionSelector("getPoolReservesAdjusted(address)")) {
          return { success: true, returnData: fluidReservesPayload };
        }
        if (target === dexResolver && sel === functionSelector("estimateSwapIn(address,bool,uint256,uint256)")) {
          const amtIn = BigInt(`0x${words[2]}`);
          const out = fluidSwapSim(amtIn);
          if (out === null) return { success: false, returnData: "0x" };
          return { success: true, returnData: abiEncode(["uint256"], [out]) };
        }
        if ([tokenDebt, tokenCol].includes(target) && sel === functionSelector("decimals()")) {
          return { success: true, returnData: abiEncode(["uint256"], [18n]) };
        }
        if (target === tokenDebt && sel === functionSelector("balanceOf(address)")) {
          return { success: true, returnData: abiEncode(["uint256"], [200n * 10n ** 18n]) };
        }
        if (target === aavePool && sel === functionSelector("FLASHLOAN_PREMIUM_TOTAL()")) {
          return { success: true, returnData: abiEncode(["uint256"], [5n]) };
        }
        if (target === aavePool && sel === functionSelector("getConfiguration(address)")) {
          return { success: true, returnData: abiEncode(["uint256"], [aaveConfigWord]) };
        }
        if (target === aavePool && sel === functionSelector("getReserveData(address)")) {
          return { success: true, returnData: aaveReservePayload };
        }
        throw new Error(`unhandled mock call ${target} ${sel}`);
      });
    },
  });
  const rpc = asQuorumRpc((idx) => makeRawRpc(idx === 0));

  const config = {
    chainId: 1,
    vaultResolver,
    vaults: [vaultB, vaultA],
    poolManager: manager,
    stateView: view,
    v4Pools: [poolKey],
    dexReservesResolver: dexResolver,
    fluidPools: [fluidDex],
    flashSources: [
      { kind: "MORPHO", provider: morphoLender, token: tokenDebt },
      { kind: "AAVE", provider: aavePool, token: tokenDebt, balanceHolder: aaveAToken },
    ],
    gasUnits: "250000",
    topK: 10,
    tokenWei: { [tokenDebt]: { numerator: "1", denominator: "1" } },
  };
  return { rpc, config, poolId, stats: () => ({ methodsSeen, tickInfoQueries, bitmapQueries, extraVaultProbeCalls }) };
}

test("discoverFluidOpportunities performs bounded tick-bitmap reads, Fluid cascade aggregation, and Aave bit-flag checks", async () => {
  // Dense bitmap with 60+ initialized ticks: strictly capped at <= 9 bitmap words and <= 16 getTickInfo calls!
  const dense = makeFullMainnetFixture({ denseTicks: true });
  const scan = await discoverFluidOpportunities({ rpc: dense.rpc, config: dense.config, nowMs: NOW_MS });
  assert.ok(dense.stats().bitmapQueries <= 9, `bitmap queries must be <= 9, got ${dense.stats().bitmapQueries}`);
  assert.ok(dense.stats().tickInfoQueries <= 16, `tick info queries must be <= 16, got ${dense.stats().tickInfoQueries}`);
  assert.equal(dense.stats().extraVaultProbeCalls, 0, "P2-3: zero redundant extra getVaultLiquidation(vault, amount>0) probes by default");

  // Fluid cascade: vaultA reports full 35e18 ceiling across 2 branches and ranks #1 ahead of vaultB (3e18)!
  assert.equal(scan.liquidations.length, 2);
  assert.equal(scan.liquidations[0].vault, vaultA);
  assert.equal(scan.liquidations[0].debtAmt, 35n * 10n ** 18n);
  assert.equal(scan.liquidations[0].isMultiBranchCascade, true);
  assert.equal(scan.liquidations[0].cascadeBranchCount, 2n);
  assert.equal(scan.liquidations[0].cascadeTickSpan, 85n);
  assert.equal(scan.liquidations[0].branchSummarySource, "vault_state_ceiling");
  assert.equal(scan.liquidations[0].liquidationPenaltyBps, 700n);
  assert.equal(scan.liquidations[1].vault, vaultB);
  assert.equal(scan.liquidations[1].debtAmt, 3n * 10n ** 18n);

  // Both MORPHO and AAVE flash sources accepted when Aave flags (56=1, 60=0, 63=1) & word 8 aToken match
  assert.equal(scan.sources.length, 2);
  assert.ok(scan.sources.some((s) => s.kind === "AAVE" && s.feeBps === 5n));

  // Verify V4 multi-tick legs populated with verified ticks & widened price limits
  const v4UpLeg = scan.legs.find((l) => l.venue === "univ4" && !l.zeroForOne);
  assert.ok(v4UpLeg.multiTickEnabled && v4UpLeg.ticks.length > 0);
  assert.ok(v4UpLeg.sqrtPriceLimitX96 > v4TickPriceLimit(v4UpLeg));

  // Graceful fallback when StateView.getTickBitmap is unavailable
  const noBitmap = makeFullMainnetFixture({ tickBitmapAvailable: false });
  const fallbackScan = await discoverFluidOpportunities({ rpc: noBitmap.rpc, config: noBitmap.config, nowMs: NOW_MS });
  const fbLeg = fallbackScan.legs.find((l) => l.venue === "univ4" && !l.zeroForOne);
  assert.equal(fbLeg.multiTickEnabled, false);
  assert.deepEqual(fbLeg.ticks, []);
  assert.equal(fbLeg.sqrtPriceLimitX96, v4TickPriceLimit(fbLeg));

  // Partial getTickInfo failure at tick 120 stops strictly BEFORE tick 120 (never skips failed tick!)
  const partialFail = makeFullMainnetFixture({ failTickAt: 120n });
  const partialScan = await discoverFluidOpportunities({ rpc: partialFail.rpc, config: partialFail.config, nowMs: NOW_MS });
  const pfLeg = partialScan.legs.find((l) => l.venue === "univ4" && !l.zeroForOne);
  assert.deepEqual(pfLeg.ticks.map((t) => t.tick), [60n]);
  assert.equal(pfLeg.sqrtPriceLimitX96, tickToSqrtPriceX96(120n) - 1n);

  // Aave V3 flag rejections: bit 56 (inactive), bit 60 (paused), bit 63 (flashloan disabled), wrong aToken at word 8
  for (const [label, opts] of [
    ["inactive (bit 56 = 0)", { aaveFlags: { isActive: false, isPaused: false, flashLoanEnabled: true } }],
    ["paused (bit 60 = 1)", { aaveFlags: { isActive: true, isPaused: true, flashLoanEnabled: true } }],
    ["flashloan disabled (bit 63 = 0)", { aaveFlags: { isActive: true, isPaused: false, flashLoanEnabled: false } }],
    ["wrong aToken word 8", { aaveATokenOverride: addr(0xdead) }],
  ]) {
    const fx = makeFullMainnetFixture(opts);
    const res = await discoverFluidOpportunities({ rpc: fx.rpc, config: fx.config, nowMs: NOW_MS });
    assert.ok(!res.sources.some((s) => s.kind === "AAVE"), `Aave source must fail closed on ${label}`);
    assert.ok(res.failures.some((id) => id.startsWith("AAVE:")), `Aave failure must be recorded on ${label}`);
  }
});

test("runner end-to-end captures multi-tick + split-exit profit, preserves disarmed default, and fails closed on reorg/stale head", async () => {
  const stateDir = fs.mkdtempSync(path.join(os.tmpdir(), "univ4-w67max-"));
  try {
    const fx = makeFullMainnetFixture();
    const env = {
      UNIV4_FLUID_LIVE_ARMED: "0",
      UNIV4_FLUID_DISCOVERY_JSON: JSON.stringify(fx.config),
      UNIV4_RPC_URLS: "http://127.0.0.1:8545",
    };
    const cfg = loadRunnerConfig(env, { stateDir });
    const res = await runScanOnce({ config: cfg, env, rpc: fx.rpc, now: () => NOW_MS, inputs: {} });

    assert.equal(LIVE_BROADCAST_CAPABLE, false);
    assert.equal(res.status.liveArmed, false);
    assert.equal(res.status.broadcastsAttempted, 0);
    assert.equal(res.status.discovery.liquidationCount, 2);

    // Split-exit liquidation must rank #1, beat both single-venue exits, and carry exact split allocations!
    const top = res.status.discovery.top;
    assert.ok(top.length >= 2);
    const best = top[0];
    assert.equal(best.splitExit, true, `expected split-exit #1, got ${best.opportunityId}`);
    assert.equal(best.isMultiBranchCascade, true);
    assert.equal(best.cascadeBranchCount, 2n);
    assert.ok(best.splitAllocations.every((x) => x > 0n), "both Fluid DEX and UniV4 multi-tick legs must be used");

    // Compare against single-tick-only (tickBitmapWords: 0) on the same vault: multi-tick + split beats single-tick!
    const fxSingleTick = makeFullMainnetFixture({ tickBitmapAvailable: false });
    const envSingle = {
      UNIV4_FLUID_LIVE_ARMED: "0",
      UNIV4_FLUID_DISCOVERY_JSON: JSON.stringify({ ...fxSingleTick.config, tickBitmapWords: 0 }),
      UNIV4_RPC_URLS: "http://127.0.0.1:8545",
    };
    const resSingle = await runScanOnce({
      config: loadRunnerConfig(envSingle, { stateDir }),
      env: envSingle,
      rpc: fxSingleTick.rpc,
      now: () => NOW_MS,
      inputs: {},
    });
    const bestSingleV4 = resSingle.status.discovery.top.find(
      (r) => r.opportunityId === `fluid-liq:1:${vaultA}:${fxSingleTick.poolId}`,
    );
    const bestMultiV4 = top.find((r) => r.opportunityId === `fluid-liq:1:${vaultA}:${fx.poolId}`);
    assert.ok(bestSingleV4 && bestMultiV4);
    assert.ok(
      bestMultiV4.netProfitWei > bestSingleV4.netProfitWei * 3n,
      `multi-tick V4 netProfit (${bestMultiV4.netProfitWei}) must be >3x single-tick (${bestSingleV4.netProfitWei})`,
    );
    assert.ok(
      best.netProfitWei > bestMultiV4.netProfitWei,
      `cross-DEX split (${best.netProfitWei}) must strictly beat multi-tick UniV4 alone (${bestMultiV4.netProfitWei})`,
    );

    // Verify all RPC calls were strictly read-only
    assert.deepEqual(new Set(fx.stats().methodsSeen), new Set(["eth_chainId", "eth_getBlockByNumber", "eth_call"]));

    // Reorg fails closed (zero top candidates)
    const reorgFx = makeFullMainnetFixture({ changedHash: `0x${"ef".repeat(32)}` });
    const reorgRes = await runScanOnce({ config: cfg, env, rpc: reorgFx.rpc, now: () => NOW_MS, inputs: {} });
    assert.match(reorgRes.status.discovery.error, /DISCOVERY_HEAD_REORGED/);
    assert.deepEqual(reorgRes.status.discovery.top, []);

    // Stale head fails closed before eth_call
    const staleFx = makeFullMainnetFixture({ timestampS: 1n });
    const staleRes = await runScanOnce({ config: cfg, env, rpc: staleFx.rpc, now: () => NOW_MS, inputs: {} });
    assert.match(staleRes.status.discovery.error, /DISCOVERY_STALE_HEAD/);
    assert.ok(!staleFx.stats().methodsSeen.includes("eth_call"));

    // Split-exit bindDiscoveredFlashPlan binds per-leg split inputs/outputs + multi-tick price limit (P1-1, P2-2)
    const executor = addr(0x500);
    const multiLimit = tickToSqrtPriceX96(300n) - 1n;
    const splitAmounts = [1000n, 1060n];
    splitAmounts.splitDetail = { allocations: [600n, 400n], outputs: [635n, 425n] };
    const liquidateCallData = `${functionSelector("liquidate(uint256,uint256,address,bool)")}${abiEncode(
      ["uint256", "uint256", "address", "bool"],
      [1n, 1n, executor, true],
    ).slice(2)}`;
    const splitRoute = {
      chainId: 1, path: "FLASH_STEPS", profitToken: tokenDebt, minProfit: "1",
      profitTokenDecimals: 18, profitTokenPriceUsd: "1",
      flash: { amount: "FROM_PLAN", kind: "FROM_SOURCE", provider: "FROM_SOURCE", loanToken: tokenDebt },
      steps: [
        {
          kind: "raw", target: vaultA, tokenIn: tokenDebt, tokenOut: tokenCol,
          mode: 0, amountIn: "FROM_BORROW", patchOffset: 4, callData: liquidateCallData,
        },
        {
          kind: "fluidSwapIn", dex: fluidDex, swap0to1: false, tokenIn: tokenCol, tokenOut: tokenDebt,
          amountIn: "FROM_LEG_0_IN", amountOutMin: "FROM_LEG_0_OUT", to: "$EXECUTOR",
        },
        {
          kind: "v4Swap", poolManager: manager, currency0: tokenDebt, currency1: tokenCol,
          fee: 500, tickSpacing: 60, hooks: ZERO_ADDRESS, zeroForOne: false,
          amountSpecified: "FROM_LEG_1_IN", sqrtPriceLimitX96: "FROM_LEG_1_PRICE_LIMIT",
        },
      ],
    };
    const plan = bindDiscoveredFlashPlan({
      route: splitRoute, executor, scan: { chainId: 1, baseFeePerGasWei: 1n }, config: { gasUnits: "100000" },
      chain: { maxGasLimit: 500_000n, maxFeeWei: 10n, maxTxCostWei: 1_000_000n }, nativeUsdMicro: 3_000_000_000n,
      rollingBudgetWei: 1_000_000n,
      candidate: {
        opportunityId: "fluid-liq:split:fixture",
        vault: vaultA,
        splitExit: true,
        legs: [
          { venue: "fluid" },
          {
            venue: "univ4", tick: 20, spacing: 60n, zeroForOne: false, sqrtPriceX96: tickToSqrtPriceX96(20n), sqrtPriceLimitX96: multiLimit,
            // a discovery leg carries its pool's id and fee: the bound route must swap exactly that pool
            fee: 500n, id: v4PoolKey({ currency0: tokenDebt, currency1: tokenCol, fee: 500, tickSpacing: 60, hooks: ZERO_ADDRESS }).id,
          },
        ],
      },
      amounts: splitAmounts,
      sized: { source: { kind: "MORPHO", provider: morphoLender, token: tokenDebt }, borrowAmount: 1000n, grossProfitWei: 500_000n, priorityFeePerGasWei: 2n },
    });
    assert.ok(plan.data.includes(padUint256(600n)), "bound plan must embed split leg 0 input");
    assert.ok(plan.data.includes(padUint256(635n)), "bound plan must embed split leg 0 output");
    assert.ok(plan.data.includes(padUint256(multiLimit)), "bound plan must embed widened multi-tick sqrtPriceLimitX96");
  } finally {
    fs.rmSync(stateDir, { force: true, recursive: true });
  }
});

// -----------------------------------------------------------------------------
// 6. Adversarial Review Regression Tests (P1-1, P1-2, P2-1, P2-2, P2-3, P2-5)
// -----------------------------------------------------------------------------

test("P1-1 & P2-2: 3-leg split strips 0n-allocation leg in ranking, refuses zero legs and incoherent routes in bind", async () => {
  const stateDir = fs.mkdtempSync(path.join(os.tmpdir(), "univ4-p1-1-"));
  try {
    // End-to-end 3-leg split where 3rd pool (high-fee 10% V4 pool) receives 0n allocation and must be stripped!
    const badPoolKey = { currency0: tokenDebt, currency1: tokenCol, fee: 100_000, tickSpacing: 60, hooks: ZERO_ADDRESS };
    const badPoolId = computePoolId(badPoolKey);
    const fx = makeFullMainnetFixture();
    const baseRpc = fx.rpc;
    const rpc3 = asQuorumRpc({
      call: (...args) => baseRpc.call(...args),
      async multicall3(batch, opts) {
        const res = [];
        for (const item of batch) {
          const sel = item.callData.slice(0, 10);
          const words = item.callData.slice(10).match(/.{64}/g) ?? [];
          if (item.target === view && `0x${words[0]}` === badPoolId) {
            if (sel === functionSelector("getSlot0(bytes32)")) {
              res.push({ success: true, returnData: asWords(tickToSqrtPriceX96(20n), 20n, 0n, 100_000n) });
              continue;
            }
            if (sel === functionSelector("getLiquidity(bytes32)")) {
              res.push({ success: true, returnData: asWords(10n ** 15n) });
              continue;
            }
            if (sel === STATE_VIEW_GET_TICK_BITMAP_SELECTOR) {
              res.push({ success: true, returnData: abiEncode(["uint256"], [0n]) });
              continue;
            }
          }
          const [single] = await baseRpc.multicall3([item], opts);
          res.push(single);
        }
        return res;
      },
    });
    const cfg3 = { ...fx.config, v4Pools: [...fx.config.v4Pools, badPoolKey] };
    const env = {
      UNIV4_FLUID_LIVE_ARMED: "0",
      UNIV4_FLUID_DISCOVERY_JSON: JSON.stringify(cfg3),
      UNIV4_RPC_URLS: "http://127.0.0.1:8545",
    };
    const res = await runScanOnce({
      config: loadRunnerConfig(env, { stateDir }),
      env,
      rpc: rpc3,
      now: () => NOW_MS,
      inputs: {},
    });
    const splitTop = res.status.discovery.top.find((r) => r.splitExit === true && r.opportunityId.startsWith(`fluid-liq:1:${vaultA}:split:`));
    assert.ok(splitTop, "expected active split candidate for vaultA");
    assert.equal(splitTop.splitAllocations.length, 2, "0-allocation 3rd leg must be stripped from split candidate");
    assert.ok(splitTop.splitAllocations.every((x) => x > 0n), "every retained split allocation must be strictly > 0n");
    assert.ok(splitTop.splitOutputs.every((x) => x > 0n), "every retained split output must be strictly > 0n");
    assert.ok(!splitTop.opportunityId.includes(badPoolId), "stripped 0-allocation leg must not appear in split opportunityId");

    // bindDiscoveredFlashPlan fail-closed guards (P1-1 zero leg, P2-2 incoherent routes)
    const executor = addr(0x500);
    const multiLimit = tickToSqrtPriceX96(300n) - 1n;
    const liquidateCallData = `${functionSelector("liquidate(uint256,uint256,address,bool)")}${abiEncode(
      ["uint256", "uint256", "address", "bool"],
      [1n, 1n, executor, true],
    ).slice(2)}`;
    const baseBindArgs = {
      executor,
      scan: { chainId: 1, baseFeePerGasWei: 1n },
      config: { gasUnits: "100000" },
      chain: { maxGasLimit: 500_000n, maxFeeWei: 10n, maxTxCostWei: 1_000_000n },
      nativeUsdMicro: 3_000_000_000n,
      rollingBudgetWei: 1_000_000n,
      sized: { source: { kind: "MORPHO", provider: morphoLender, token: tokenDebt }, borrowAmount: 1000n, grossProfitWei: 500_000n, priorityFeePerGasWei: 2n },
    };
    const validSplitRoute = {
      chainId: 1, path: "FLASH_STEPS", profitToken: tokenDebt, minProfit: "1",
      profitTokenDecimals: 18, profitTokenPriceUsd: "1",
      flash: { amount: "FROM_PLAN", kind: "FROM_SOURCE", provider: "FROM_SOURCE", loanToken: tokenDebt },
      steps: [
        { kind: "raw", target: vaultA, tokenIn: tokenDebt, tokenOut: tokenCol, mode: 0, amountIn: "FROM_BORROW", patchOffset: 4, callData: liquidateCallData },
        { kind: "fluidSwapIn", dex: fluidDex, swap0to1: false, tokenIn: tokenCol, tokenOut: tokenDebt, amountIn: "FROM_LEG_0_IN", amountOutMin: "FROM_LEG_0_OUT", to: "$EXECUTOR" },
        { kind: "v4Swap", poolManager: manager, currency0: tokenDebt, currency1: tokenCol, fee: 500, tickSpacing: 60, hooks: ZERO_ADDRESS, zeroForOne: false, amountSpecified: "FROM_LEG_1_IN", sqrtPriceLimitX96: "FROM_LEG_1_PRICE_LIMIT" },
      ],
    };

    // P1-1: 3-leg split with a 0n allocation refused fail-closed in bindDiscoveredFlashPlan
    const zeroAllocAmounts = [1000n, 1060n];
    zeroAllocAmounts.splitDetail = { allocations: [600n, 400n, 0n], outputs: [635n, 425n, 0n] };
    assert.throws(() => bindDiscoveredFlashPlan({
      ...baseBindArgs,
      route: validSplitRoute,
      candidate: {
        opportunityId: "fluid-liq:split:zero",
        vault: vaultA,
        splitExit: true,
        legs: [
          { venue: "fluid" },
          { venue: "univ4", tick: 20, spacing: 60n, zeroForOne: false, sqrtPriceX96: tickToSqrtPriceX96(20n), sqrtPriceLimitX96: multiLimit },
          { venue: "fluid" },
        ],
      },
      amounts: zeroAllocAmounts,
    }), /DISCOVERY_SPLIT_ZERO_LEG/);

    // P2-2: Incoherent operator route binding FROM_BORROW on fluidSwapIn leg 0 alongside FROM_LEG_0_OUT refused!
    const goodAmounts = [1000n, 1060n];
    goodAmounts.splitDetail = { allocations: [600n, 400n], outputs: [635n, 425n] };
    const goodCandidate = {
      opportunityId: "fluid-liq:split:coherence",
      vault: vaultA,
      splitExit: true,
      legs: [
        { venue: "fluid" },
        { venue: "univ4", tick: 20, spacing: 60n, zeroForOne: false, sqrtPriceX96: tickToSqrtPriceX96(20n), sqrtPriceLimitX96: multiLimit },
      ],
    };
    const incoherentBorrowOnSplitLeg = {
      ...validSplitRoute,
      steps: [
        { kind: "fluidSwapIn", dex: fluidDex, swap0to1: false, tokenIn: tokenCol, tokenOut: tokenDebt, amountIn: "FROM_BORROW", amountOutMin: "FROM_LEG_0_OUT", to: "$EXECUTOR" },
        { kind: "v4Swap", poolManager: manager, currency0: tokenDebt, currency1: tokenCol, fee: 500, tickSpacing: 60, hooks: ZERO_ADDRESS, zeroForOne: false, amountSpecified: "FROM_LEG_1_IN", sqrtPriceLimitX96: "FROM_LEG_1_PRICE_LIMIT" },
      ],
    };
    assert.throws(() => bindDiscoveredFlashPlan({
      ...baseBindArgs, route: incoherentBorrowOnSplitLeg, candidate: goodCandidate, amounts: goodAmounts,
    }), /DISCOVERY_SPLIT_ROUTE_INCOHERENT/);

    // P2-2: Fluid split leg missing amountOutMin: "FROM_LEG_0_OUT" refused!
    const missingFluidSlippage = {
      ...validSplitRoute,
      steps: [
        validSplitRoute.steps[0],
        { kind: "fluidSwapIn", dex: fluidDex, swap0to1: false, tokenIn: tokenCol, tokenOut: tokenDebt, amountIn: "FROM_LEG_0_IN", amountOutMin: "1", to: "$EXECUTOR" },
        validSplitRoute.steps[2],
      ],
    };
    assert.throws(() => bindDiscoveredFlashPlan({
      ...baseBindArgs, route: missingFluidSlippage, candidate: goodCandidate, amounts: goodAmounts,
    }), /DISCOVERY_SPLIT_ROUTE_INCOHERENT/);

    // P2-2: 3-leg route template bound to a 2-leg stripped split refused!
    const staleThreeLegTemplate = {
      ...validSplitRoute,
      steps: [
        ...validSplitRoute.steps,
        { kind: "fluidSwapIn", dex: fluidDex, swap0to1: false, tokenIn: tokenCol, tokenOut: tokenDebt, amountIn: "FROM_LEG_2_IN", amountOutMin: "FROM_LEG_2_OUT", to: "$EXECUTOR" },
      ],
    };
    assert.throws(() => bindDiscoveredFlashPlan({
      ...baseBindArgs, route: staleThreeLegTemplate, candidate: goodCandidate, amounts: goodAmounts,
    }), /DISCOVERY_SPLIT_ROUTE_INCOHERENT/);
  } finally {
    fs.rmSync(stateDir, { force: true, recursive: true });
  }
});

test("P1-2: zeroForOne price limit near MIN_TICK stays strictly > V4_MIN_SQRT_PRICE_X96 (V4_MIN_SQRT_PRICE_X96 + 1n)", async () => {
  const spacing = 200;
  const lowTick = -800_000n;
  const lowSqrtP = tickToSqrtPriceX96(lowTick);
  const lowPoolKey = { currency0: tokenDebt, currency1: tokenCol, fee: 3000, tickSpacing: spacing, hooks: ZERO_ADDRESS };
  const lowPoolId = computePoolId(lowPoolKey);

  const rpc = asQuorumRpc({
    async call(method) {
      if (method === "eth_chainId") return "0x1";
      return { number: "0x100", hash: BLOCK_HASH, timestamp: `0x${NOW_S.toString(16)}`, baseFeePerGas: "0x3b9aca00" };
    },
    async multicall3(batch) {
      return batch.map(({ target, callData }) => {
        const sel = callData.slice(0, 10);
        if (target === view && sel === functionSelector("poolManager()")) return { success: true, returnData: asWords(manager) };
        if (target === view && sel === functionSelector("getSlot0(bytes32)")) return { success: true, returnData: asWords(lowSqrtP, lowTick, 0n, 3000n) };
        if (target === view && sel === functionSelector("getLiquidity(bytes32)")) return { success: true, returnData: asWords(10n ** 18n) };
        if (target === view && sel === STATE_VIEW_GET_TICK_BITMAP_SELECTOR) return { success: true, returnData: abiEncode(["uint256"], [0n]) };
        throw new Error(`unexpected call ${target} ${sel}`);
      });
    },
  });

  const scan = await discoverFluidOpportunities({
    rpc,
    nowMs: NOW_MS,
    config: { chainId: 1, vaults: [], poolManager: manager, stateView: view, v4Pools: [lowPoolKey], fluidPools: [], flashSources: [] },
  });
  const downLeg = scan.legs.find((l) => l.id === lowPoolId && l.zeroForOne);
  assert.ok(downLeg, "expected zeroForOne leg for low-tick pool");
  assert.equal(downLeg.sqrtPriceLimitX96, V4_MIN_SQRT_PRICE_LIMIT);
  assert.equal(downLeg.sqrtPriceLimitX96, V4_MIN_SQRT_PRICE_X96 + 1n);
  assert.ok(downLeg.sqrtPriceLimitX96 > V4_MIN_SQRT_PRICE_X96 && downLeg.sqrtPriceLimitX96 < downLeg.sqrtPriceX96);
  assert.equal(downLeg.multiTickEnabled, true);

  // Verify default makeUniV4MultiTickQuote limit is also strictly > V4_MIN_SQRT_PRICE_X96
  const q = makeUniV4MultiTickQuote({
    sqrtPriceX96: lowSqrtP, liquidity: 10n ** 18n, feePpm: 3000n, zeroForOne: true,
    ticks: [{ tick: -800_200n, liquidityNet: -(10n ** 17n) }],
  });
  assert.equal(q.sqrtPriceLimitX96, V4_MIN_SQRT_PRICE_X96 + 1n);

  // Verify bindDiscoveredFlashPlan refuses tampered limit === V4_MIN_SQRT_PRICE_X96
  const executor = addr(0x500);
  assert.throws(() => bindDiscoveredFlashPlan({
    route: {
      chainId: 1, path: "FLASH_STEPS", profitToken: tokenDebt, minProfit: "1",
      profitTokenDecimals: 18, profitTokenPriceUsd: "1",
      flash: { amount: "FROM_PLAN", kind: "FROM_SOURCE", provider: "FROM_SOURCE", loanToken: tokenDebt },
      steps: [{ kind: "v4Swap", poolManager: manager, currency0: tokenDebt, currency1: tokenCol, fee: 3000, tickSpacing: 200, hooks: ZERO_ADDRESS, zeroForOne: true, amountSpecified: "FROM_BORROW", sqrtPriceLimitX96: "FROM_LEG_0_PRICE_LIMIT" }],
    },
    executor,
    scan: { chainId: 1, baseFeePerGasWei: 1n },
    config: { gasUnits: "100000" },
    chain: { maxGasLimit: 500_000n, maxFeeWei: 10n, maxTxCostWei: 1_000_000n },
    nativeUsdMicro: 3_000_000_000n,
    rollingBudgetWei: 1_000_000n,
    candidate: {
      opportunityId: "fluid-spread:p1-2",
      legs: [{ venue: "univ4", zeroForOne: true, sqrtPriceX96: lowSqrtP, sqrtPriceLimitX96: V4_MIN_SQRT_PRICE_X96 }],
    },
    amounts: [100n, 120n],
    sized: { source: { kind: "MORPHO", provider: morphoLender, token: tokenDebt }, borrowAmount: 100n, grossProfitWei: 500_000n, priorityFeePerGasWei: 2n },
  }), /DISCOVERY_V4_PRICE_LIMIT_OUT_OF_BOUNDS/);
});

test("P2-1: dead / zero-output venues get zero capacity and 0n allocation in quoteSplitExit & makeSplitExitQuote", () => {
  const liveA = (x) => (x <= 400n ? (x * 1000n) / (500n + x) : null);
  const liveB = (x) => (x <= 400n ? (x * 1000n) / (500n + x) : null);
  const dead = () => 0n;

  // 2-venue [liveA, dead]: within liveA cap -> 100% to liveA, 0n to dead
  const det2 = quoteSplitExit(300n, [liveA, dead]);
  assert.ok(det2 !== null);
  assert.deepEqual(det2.allocations, [300n, 0n]);
  assert.equal(det2.outputs[1], 0n);

  // 2-venue [liveA, dead]: above liveA cap -> returns null (never dumps overflow into dead venue!)
  assert.equal(quoteSplitExit(500n, [liveA, dead]), null);

  // 3-venue [liveA, liveB, dead]: water-filling splits across liveA + liveB only, dead gets 0n!
  const det3 = quoteSplitExit(600n, [liveA, liveB, dead]);
  assert.ok(det3 !== null);
  assert.equal(det3.allocations[2], 0n);
  assert.equal(det3.outputs[2], 0n);
  assert.equal(det3.allocations[0] + det3.allocations[1], 600n);
  assert.ok(det3.allocations[0] > 0n && det3.allocations[1] > 0n);

  // 3-venue [liveA, liveB, dead]: above liveA + liveB combined cap -> returns null (never wastes into dead!)
  assert.equal(quoteSplitExit(900n, [liveA, liveB, dead]), null);

  // All-dead venues -> returns null for positive input
  assert.equal(quoteSplitExit(100n, [dead, dead]), null);

  // makeSplitExitQuote + sizeFlashloan with a dead venue never throws and ignores dead venue
  const splitFn = makeSplitExitQuote([liveA, liveB, dead]);
  assert.equal(splitFn(900n), null);
  assert.ok(splitFn(600n) > 0n);
  const sized = sizeFlashloan({
    sources: [{ kind: "MORPHO", provider: morphoLender, token: tokenDebt, capacity: 1000n, feeBps: 0n }],
    quote: splitFn,
    maxBorrow: 1000n,
    gasUnits: 2n,
    baseFeePerGasWei: 1n,
    l1DataFeeWei: 0n,
    weiNumerator: 1n,
    weiDenominator: 1n,
  });
  assert.ok(sized !== null && sized.borrowAmount <= 800n);
  assert.equal(splitFn.detail(sized.borrowAmount).allocations[2], 0n);
});

test("P2-5: exact tick-boundary sqrtP === sqrt(T) at tick = T - 1 swapping up (zeroForOne: false) quotes cleanly", async () => {
  const spacing = 60n;
  const boundaryTick = 60n;
  const sqrtAtBoundary = tickToSqrtPriceX96(boundaryTick);
  const poolKey = { currency0: tokenDebt, currency1: tokenCol, fee: 500, tickSpacing: Number(spacing), hooks: ZERO_ADDRESS };
  const pid = computePoolId(poolKey);
  const L0 = 5n * 10n ** 18n;
  const LAdd60 = 10n * 10n ** 18n;
  const LAdd120 = 15n * 10n ** 18n;

  function makeBoundaryRpc({ init60 = true, failInfo60 = false } = {}) {
    const initialized = init60 ? [60n, 120n] : [120n];
    const bitmaps = packBitmapWords(initialized, spacing);
    return asQuorumRpc({
      async call(method) {
        if (method === "eth_chainId") return "0x1";
        return { number: "0x100", hash: BLOCK_HASH, timestamp: `0x${NOW_S.toString(16)}`, baseFeePerGas: "0x3b9aca00" };
      },
      async multicall3(batch) {
        return batch.map(({ target, callData }) => {
          const sel = callData.slice(0, 10);
          const words = callData.slice(10).match(/.{64}/g) ?? [];
          if (target === view && sel === functionSelector("poolManager()")) return { success: true, returnData: asWords(manager) };
          if (target === view && sel === functionSelector("getSlot0(bytes32)")) {
            // slot0.tick = T - 1 = 59 while sqrtPriceX96 === sqrt(60)
            return { success: true, returnData: asWords(sqrtAtBoundary, boundaryTick - 1n, 0n, 500n) };
          }
          if (target === view && sel === functionSelector("getLiquidity(bytes32)")) return { success: true, returnData: asWords(L0) };
          if (target === view && sel === STATE_VIEW_GET_TICK_BITMAP_SELECTOR) {
            const wp = BigInt.asIntN(256, BigInt(`0x${words[1]}`));
            return { success: true, returnData: abiEncode(["uint256"], [bitmaps.get(wp) ?? 0n]) };
          }
          if (target === view && sel === STATE_VIEW_GET_TICK_INFO_SELECTOR) {
            const t = BigInt.asIntN(256, BigInt(`0x${words[1]}`));
            if (t === 60n && failInfo60) return { success: false, returnData: "0x" };
            const net = t === 60n ? LAdd60 : LAdd120;
            return { success: true, returnData: abiEncode(["uint128", "int128", "uint256", "uint256"], [net + 10n ** 18n, net, 0n, 0n]) };
          }
          throw new Error(`unexpected call ${target} ${sel}`);
        });
      },
    });
  }

  const baseCfg = { chainId: 1, vaults: [], poolManager: manager, stateView: view, v4Pools: [poolKey], fluidPools: [], flashSources: [] };

  // Case A: tick 60 initialized & readable -> crosses tick 60 cleanly (liquidity -> L0 + LAdd60), limit > sqrtP, quotes exact!
  const scanA = await discoverFluidOpportunities({ rpc: makeBoundaryRpc({ init60: true }), config: baseCfg, nowMs: NOW_MS });
  const upA = scanA.legs.find((l) => l.id === pid && !l.zeroForOne);
  assert.equal(upA.multiTickEnabled, true);
  assert.ok(upA.sqrtPriceLimitX96 > sqrtAtBoundary, "safeLimit must lie strictly above sqrt(T)");
  assert.equal(upA.liquidity, L0 + LAdd60);
  assert.deepEqual(upA.ticks.map((t) => t.tick), [120n]);
  const quoteA = makeUniV4MultiTickQuote(upA);
  const outA = quoteA(10n ** 17n);
  assert.ok(outA !== null && outA > 0n);
  // Bit-exact match with Rust twin at post-crossing liquidity L0 + LAdd60
  const rustA = quoteEvmV3V4ExactTwin(10n ** 17n, {
    sqrt_price_x96: sqrtAtBoundary, liquidity: L0 + LAdd60, fee_ppm: 500n, zero_for_one: false,
    sqrt_price_limit_x96: upA.sqrtPriceLimitX96, ticks: [[tickToSqrtPriceX96(120n), LAdd120]],
  });
  assert.equal(outA, rustA.amount_out);

  // Case B: tick 60 NOT initialized -> keeps L0, advances limit past sqrt(60)
  const scanB = await discoverFluidOpportunities({ rpc: makeBoundaryRpc({ init60: false }), config: baseCfg, nowMs: NOW_MS });
  const upB = scanB.legs.find((l) => l.id === pid && !l.zeroForOne);
  assert.equal(upB.multiTickEnabled, true);
  assert.ok(upB.sqrtPriceLimitX96 > sqrtAtBoundary);
  assert.equal(upB.liquidity, L0);
  assert.ok(makeUniV4MultiTickQuote(upB)(10n ** 16n) > 0n);

  // Case C: tick 60 initialized but getTickInfo(60) fails -> fails closed without crossing unknown tick!
  const scanC = await discoverFluidOpportunities({ rpc: makeBoundaryRpc({ init60: true, failInfo60: true }), config: baseCfg, nowMs: NOW_MS });
  const upC = scanC.legs.find((l) => l.id === pid && !l.zeroForOne);
  assert.equal(upC.multiTickEnabled, false);
  assert.equal(makeUniV4MultiTickQuote(upC)(10n ** 16n), null);
});
