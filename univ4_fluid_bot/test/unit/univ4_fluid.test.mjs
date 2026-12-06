/**
 * APEX Wave 18-A — Comprehensive Unit Test Suite for `univ4_fluid_bot/` (Pure Lane A).
 *
 * Uses ONLY Node 22 built-ins (`node:test`, `node:assert/strict`, `node:fs`, `node:os`,
 * `node:path`, `node:child_process`). Zero external dependencies, zero real network calls.
 */

import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { describe, test } from "node:test";
import { fileURLToPath } from "node:url";

import {
  GWEI,
  LIVE_BROADCAST_CAPABLE,
  LiveArmViolationError,
  MULTICALL3_ADDRESS,
  MULTICALL3_AGGREGATE3_SELECTOR,
  ReadOnlyRpcError,
  WAD,
  assertReadOnlyRpcMethod,
  atomicWriteJson,
  computeEip1559GasCost,
  createSafetyBreaker,
  decodeAggregate3,
  decodeRevertReason,
  encodeAggregate3,
  enforceDisarmedMode,
  errText,
  isqrt,
  makeFailoverReadOnlyRpc,
  makeReadOnlyRpc,
  padAddress,
  padUint256,
  parseDecimalToBigInt,
  redactUrl,
} from "../../rpc_safety.mjs";

import {
  LP_FEE_DYNAMIC_FLAG,
  LP_FEE_OVERRIDE_FLAG,
  decodeUniV4Slot0,
  detectDynamicFeeHookRegime,
  evaluateUniV4Cycle,
  fetchUniV4PoolStatesViaMulticall,
  scanUniV4Opportunities,
  verifyTwoCurrencyZeroDelta,
  verifyUnlockDeltaInvariant,
} from "../../univ4_scanner.mjs";

import {
  FLUID_VAULT_SMART_BOTH,
  FLUID_VAULT_SMART_COL,
  FLUID_VAULT_STANDARD,
  evaluateFluidDexSpread,
  evaluateFluidVaultLiquidation,
  fetchFluidPoolReservesViaMulticall,
  scanFluidOpportunities,
} from "../../fluid_dex_scanner.mjs";

import {
  HARD_MAX_BID_SHARE_BP,
  calibrateOevBid,
  evaluateEmpiricalWinProbabilityBps,
  evaluateNativeBudgetMismatch,
  scanOevAuctions,
} from "../../oev_bid_engine.mjs";

import {
  MC_MAX_SQRT_PRICE_X96,
  MC_MIN_SQRT_PRICE_X96,
  MULTICHAIN_AMM_CONTRACT,
  SCHEMA as RUNNER_SCHEMA,
  UNIV4_HOOK_PERMISSION_BITS,
  appendRotatedEvent,
  attemptExecutionGuard,
  buildSampleOpportunities,
  createCoalescedLoop,
  createEvmV3V4QuoteHook,
  createWsNewHeadsTrigger,
  decodeUniV4HookAddressFlags,
  hydrateUniV4OpportunitiesFromMulticall,
  main as runMain,
  quoteEvmV3V4ExactTwin,
  runScanOnce,
  scanMultiHopUniV4FluidCycles,
  validateWsUrl,
} from "../../univ4_fluid_runner.mjs";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const RUNNER_PATH = path.resolve(__dirname, "..", "..", "univ4_fluid_runner.mjs");
const SAMPLE_NOW_MS = 1_795_737_600_000n;

function makeTempDir() {
  return fs.mkdtempSync(path.join(os.tmpdir(), "apex-univ4-fluid-test-"));
}

function encodeAggregate3Return(entries) {
  const encodedTuples = entries.map(({ success, returnData }) => {
    const raw = returnData.slice(2).toLowerCase();
    const byteLen = raw.length / 2;
    const padded = raw.padEnd(Math.ceil(raw.length / 64) * 64, "0");
    return `${padUint256(success ? 1n : 0n)}${padUint256(64n)}${padUint256(BigInt(byteLen))}${padded}`;
  });
  const heads = [];
  let cursor = BigInt(encodedTuples.length) * 32n;
  for (const t of encodedTuples) {
    heads.push(padUint256(cursor));
    cursor += BigInt(t.length / 2);
  }
  return `0x${padUint256(32n)}${padUint256(BigInt(encodedTuples.length))}${heads.join("")}${encodedTuples.join("")}`;
}

// =============================================================================
// 1. Uniswap V4 Zero-Delta Flash-Accounting Invariant & Dynamic-Fee Hook Arb
// =============================================================================

describe("Uniswap V4 Singleton Flash-Accounting & Dynamic-Fee Hook Scanner", () => {
  test("verifyUnlockDeltaInvariant passes on balanced take -> swap -> settle cycles", () => {
    const pureV4Ops = [
      { type: "swap", tokenIn: "USDC", tokenOut: "WETH", amountIn: 10_000n * WAD, amountOut: 3n * WAD },
      { type: "swap", tokenIn: "WETH", tokenOut: "USDC", amountIn: 3n * WAD, amountOut: 10_045n * WAD },
      { type: "take", token: "USDC", amount: 45n * WAD },
    ];
    const check = verifyUnlockDeltaInvariant(pureV4Ops);
    assert.equal(check.invariantPassed, true);
    assert.equal(check.nonzeroDeltaCount, 0);
    assert.equal(check.deltas.USDC, 0n);
    assert.equal(check.deltas.WETH, 0n);
    assert.equal(check.reason, null);

    const twoCheck = verifyTwoCurrencyZeroDelta({ delta0: check.deltas.USDC, delta1: check.deltas.WETH });
    assert.equal(twoCheck.invariantPassed, true);
  });

  test("verifyUnlockDeltaInvariant fails closed on any non-zero delta0/delta1 or unsettled intermediate", () => {
    const unsettledDebt = [
      { type: "swap", tokenIn: "USDC", tokenOut: "WETH", amountIn: 10_000n * WAD, amountOut: 3n * WAD },
      { type: "swap", tokenIn: "WETH", tokenOut: "USDC", amountIn: 3n * WAD, amountOut: 9_950n * WAD },
    ];
    const failDebt = verifyUnlockDeltaInvariant(unsettledDebt);
    assert.equal(failDebt.invariantPassed, false);
    assert.equal(failDebt.nonzeroDeltaCount, 1);
    assert.equal(failDebt.deltas.USDC, -50n * WAD);
    assert.equal(failDebt.reason, "UNSETTLED_CURRENCY_DELTA");

    const strandedIntermediate = [
      { type: "swap", tokenIn: "USDC", tokenOut: "WETH", amountIn: 10_000n * WAD, amountOut: 3n * WAD },
      { type: "swap", tokenIn: "WETH", tokenOut: "USDC", amountIn: 2n * WAD, amountOut: 10_000n * WAD },
    ];
    const failInterm = verifyUnlockDeltaInvariant(strandedIntermediate);
    assert.equal(failInterm.invariantPassed, false);
    assert.equal(failInterm.deltas.WETH, 1n * WAD);

    assert.equal(verifyTwoCurrencyZeroDelta({ delta0: 0n, delta1: 1n }).invariantPassed, false);
    assert.equal(verifyTwoCurrencyZeroDelta({ delta0: -1n, delta1: 0n }).invariantPassed, false);
    assert.equal(verifyTwoCurrencyZeroDelta({ delta0: 0, delta1: 0n }).invariantPassed, false);
    assert.equal(verifyUnlockDeltaInvariant([]).invariantPassed, false);
  });

  test("detectDynamicFeeHookRegime detects 0x800000 flag, masks 0x400000 override, and models half-life decay", () => {
    const dynElevated = detectDynamicFeeHookRegime({
      poolKeyFee: LP_FEE_DYNAMIC_FLAG,
      beforeSwapFeePpm: LP_FEE_OVERRIDE_FLAG | 1200n,
      afterSwapFeePpm: 100n,
      neighborStaticFeePpm: 500n,
      volatilitySpikeAgeBlocks: 0n,
      decayHalfLifeBlocks: 10n,
      peakFeePpm: 1200n,
      floorFeePpm: 200n,
    });
    assert.equal(dynElevated.isDynamicFeeHook, true);
    assert.equal(dynElevated.overrideFlagUsed, true);
    assert.equal(dynElevated.effectiveLpFeePpm, 1200n);
    assert.equal(dynElevated.totalEffectiveFeePpm, 1300n);
    assert.equal(dynElevated.expectedDecayedFeePpm, 1200n);
    assert.equal(dynElevated.hookFeeLagPpm, -800n);
    assert.equal(dynElevated.regime, "DYNAMIC_SPIKE_ELEVATED");

    // Half-life decay after 10 blocks: floor 200 + (1200 - 200)/2 = 700 ppm
    const dynHalf = detectDynamicFeeHookRegime({
      poolKeyFee: LP_FEE_DYNAMIC_FLAG,
      beforeSwapFeePpm: 700n,
      neighborStaticFeePpm: 500n,
      volatilitySpikeAgeBlocks: 10n,
      decayHalfLifeBlocks: 10n,
      peakFeePpm: 1200n,
      floorFeePpm: 200n,
    });
    assert.equal(dynHalf.expectedDecayedFeePpm, 700n);
    assert.equal(dynHalf.decayProgressBps, 5000n);
    assert.equal(dynHalf.regime, "DYNAMIC_DECAYING");

    // Undercut lag when hook fee drops below static neighbor
    const dynUndercut = detectDynamicFeeHookRegime({
      poolKeyFee: LP_FEE_DYNAMIC_FLAG,
      beforeSwapFeePpm: 250n,
      neighborStaticFeePpm: 500n,
      volatilitySpikeAgeBlocks: 30n,
      decayHalfLifeBlocks: 10n,
      peakFeePpm: 1200n,
      floorFeePpm: 200n,
    });
    assert.equal(dynUndercut.hookFeeLagPpm, 250n);
    assert.equal(dynUndercut.regime, "DYNAMIC_UNDERCUT_LAG");

    // Static pool rejects non-zero beforeSwapFeePpm
    assert.throws(
      () => detectDynamicFeeHookRegime({ poolKeyFee: 500n, beforeSwapFeePpm: 300n }),
      RangeError,
    );
    // Dynamic pool without beforeSwapFeePpm fails closed
    assert.throws(
      () => detectDynamicFeeHookRegime({ poolKeyFee: LP_FEE_DYNAMIC_FLAG }),
      RangeError,
    );
  });

  test("evaluateUniV4Cycle prices pure V4 3-hop, proves V4 gas savings & exclusivity edge, and handles hybrid V4<->Fluid", () => {
    const pureV4 = evaluateUniV4Cycle(
      {
        opportunityId: "v4-3hop-eth",
        chain: "ethereum",
        settlementToken: "USDC",
        settlementTokenPriceUsdMicros: 1_000_000n,
        maxFlashAmountWad: 100_000n * WAD,
        baseFeePerGasWei: 15n * GWEI,
        priorityFeePerGasWei: 1n * GWEI,
        nativePriceUsdMicros: 3_000_000_000n,
        timestampMs: SAMPLE_NOW_MS,
        hops: [
          {
            hopId: "h1",
            poolId: "p1",
            venue: "univ4",
            tokenIn: "USDC",
            tokenOut: "WETH",
            spotPriceWad: (WAD * 1000n) / 3_000_000n,
            poolLiquidityInWad: 3_000_000n * WAD,
            poolKeyFee: LP_FEE_DYNAMIC_FLAG,
            beforeSwapFeePpm: 200n,
            neighborStaticFeePpm: 500n,
          },
          {
            hopId: "h2",
            poolId: "p2",
            venue: "univ4",
            tokenIn: "WETH",
            tokenOut: "WBTC",
            spotPriceWad: 5n * (WAD / 100n), // 0.05 WBTC/WETH
            poolLiquidityInWad: 1_000n * WAD,
            baseLpFeePpm: 300n,
          },
          {
            hopId: "h3",
            poolId: "p3",
            venue: "univ4",
            tokenIn: "WBTC",
            tokenOut: "USDC",
            spotPriceWad: 60_550n * WAD, // +91 bps cyclic edge
            poolLiquidityInWad: 60n * WAD,
            baseLpFeePpm: 300n,
          },
        ],
      },
      { minNetProfitUsdMicros: 1_500_000n },
      SAMPLE_NOW_MS + 1000n,
    );

    assert.equal(pureV4.executable, true);
    assert.equal(pureV4.isPureV4Cycle, true);
    assert.equal(pureV4.flashAccountingFeeBps, 0n);
    assert.equal(pureV4.flashDeltaInvariantPassed, true);
    assert.equal(pureV4.nonzeroDeltaCount, 0);
    assert.equal(pureV4.postUnlockDeltas.USDC, 0n);
    assert.equal(pureV4.postUnlockDeltas.WETH, 0n);
    assert.equal(pureV4.postUnlockDeltas.WBTC, 0n);
    assert.ok(pureV4.v4GasUnits < pureV4.v3EquivalentGasUnits);
    assert.ok(pureV4.gasSavingsBps > 4500n); // > 45% gas savings vs V3
    assert.equal(pureV4.grossProfitUsdMicros - pureV4.totalCostUsdMicros, pureV4.rawNetProfitUsdMicros);

    // Hybrid V4 -> Fluid neighbor cycle settles principal back to PoolManager with exact 0n deltas
    const hybrid = evaluateUniV4Cycle(
      {
        opportunityId: "v4-fluid-hybrid",
        chain: "arbitrum",
        settlementToken: "USDC",
        settlementTokenPriceUsdMicros: 1_000_000n,
        maxFlashAmountWad: 50_000n * WAD,
        baseFeePerGasWei: GWEI / 10n,
        priorityFeePerGasWei: 0n,
        nativePriceUsdMicros: 3_000_000_000n,
        timestampMs: SAMPLE_NOW_MS,
        hops: [
          {
            hopId: "v4-leg",
            poolId: "v4-usdc-weth",
            venue: "univ4",
            tokenIn: "USDC",
            tokenOut: "WETH",
            spotPriceWad: (WAD * 1000n) / 3_000_000n,
            poolLiquidityInWad: 4_000_000n * WAD,
            baseLpFeePpm: 300n,
          },
          {
            hopId: "fluid-leg",
            poolId: "fluid-weth-usdc",
            venue: "fluid",
            tokenIn: "WETH",
            tokenOut: "USDC",
            spotPriceWad: 3_025n * WAD,
            poolLiquidityInWad: 1_500n * WAD,
            baseLpFeePpm: 200n,
          },
        ],
      },
      {},
      SAMPLE_NOW_MS + 500n,
    );
    assert.equal(hybrid.executable, true);
    assert.equal(hybrid.isPureV4Cycle, false);
    assert.equal(hybrid.flashDeltaInvariantPassed, true);
    assert.equal(hybrid.postUnlockDeltas.USDC, 0n);
    assert.equal(hybrid.postUnlockDeltas.WETH, 0n);
  });

  test("evaluateUniV4Cycle fails closed on stale telemetry, injected non-zero delta, or non-contiguous hops", () => {
    const baseOpp = buildSampleOpportunities(Number(SAMPLE_NOW_MS)).univ4Opportunities[0];

    const stale = evaluateUniV4Cycle(baseOpp, { maxTelemetryAgeMs: 5_000n }, SAMPLE_NOW_MS + 10_000n);
    assert.equal(stale.executable, false);
    assert.equal(stale.skipReason, "STALE_TELEMETRY");

    const future = evaluateUniV4Cycle(baseOpp, {}, SAMPLE_NOW_MS - 1n);
    assert.equal(future.executable, false);
    assert.equal(future.skipReason, "FUTURE_TELEMETRY");

    const badDelta = evaluateUniV4Cycle(
      { ...baseOpp, overridePostUnlockDeltas: { delta0: 0n, delta1: 123n } },
      {},
      SAMPLE_NOW_MS,
    );
    assert.equal(badDelta.executable, false);
    assert.equal(badDelta.flashDeltaInvariantPassed, false);
    assert.equal(badDelta.skipReason, "NONZERO_FLASH_ACCOUNTING_DELTA");

    // Unprofitable fixed-input hybrid cycle leaves negative unsettled PoolManager delta -> fail-closed
    const unprofitableHybrid = evaluateUniV4Cycle(
      {
        ...baseOpp,
        fixedInputAmountWad: 10_000n * WAD,
        hops: [
          { ...baseOpp.hops[0], venue: "fluid" },
          { ...baseOpp.hops[1], venue: "univ4", spotPriceWad: 2_900n * WAD },
        ],
      },
      {},
      SAMPLE_NOW_MS,
    );
    assert.equal(unprofitableHybrid.executable, false);
    assert.equal(unprofitableHybrid.flashDeltaInvariantPassed, false);

    // Non-contiguous hops throw RangeError
    assert.throws(
      () =>
        evaluateUniV4Cycle({
          ...baseOpp,
          hops: [baseOpp.hops[0], { ...baseOpp.hops[1], tokenIn: "DAI" }],
        }),
      RangeError,
    );

    const batch = scanUniV4Opportunities([baseOpp], {}, SAMPLE_NOW_MS);
    assert.equal(batch.executableCount, 1);
    assert.equal(batch.best.opportunityId, baseOpp.opportunityId);
  });
});

// =============================================================================
// 2. Fluid DEX Smart-Collateral / Smart-Debt & Vault Liquidation Scanner
// =============================================================================

describe("Fluid DEX Smart-Collateral/Debt & Vault Tick Liquidation Scanner", () => {
  test("evaluateFluidDexSpread computes smart reserves, fee rebate, and cross-venue dry-run plan", () => {
    const sampleSpread = buildSampleOpportunities(Number(SAMPLE_NOW_MS)).fluidDexSpreads[0];
    const res = evaluateFluidDexSpread(sampleSpread, {}, SAMPLE_NOW_MS + 1000n);

    assert.equal(res.executable, true);
    assert.equal(res.zeroCollateralRequired, true);
    assert.equal(res.dryRunOnly, true);
    assert.equal(res.effectiveFluidReserve0UsdMicros, 5_000_000_000_000n);
    assert.equal(res.effectiveFluidFeePpm, 200n); // 500 - 300 rebate
    assert.equal(res.direction, "BUY_FLUID_SELL_UNIV4");
    assert.equal(res.spreadBps, 50n);
    assert.equal(res.grossProfitUsdMicros - res.totalCostUsdMicros, res.rawNetProfitUsdMicros);
    assert.ok(res.rawNetProfitUsdMicros > 2_000_000n);

    // Standard pool claiming smart rebate fails closed
    assert.throws(
      () => evaluateFluidDexSpread({ ...sampleSpread, poolType: FLUID_VAULT_STANDARD, smartRebatePpm: 100n }),
      RangeError,
    );
    // Rebate exceeding swap fee fails closed
    assert.throws(
      () => evaluateFluidDexSpread({ ...sampleSpread, fluidFeePpm: 200n, smartRebatePpm: 300n }),
      RangeError,
    );
  });

  test("evaluateFluidVaultLiquidation enforces bad-debt cap, shallow-DEX cap, batch gas efficiency & PnL conservation", () => {
    const res = evaluateFluidVaultLiquidation(
      {
        opportunityId: "fluid-liq-baddebt",
        chain: "arbitrum",
        vaultId: "vault-eth-usdc",
        vaultType: FLUID_VAULT_SMART_COL,
        collateralSymbol: "WETH",
        debtSymbol: "USDC",
        liquidationThresholdBps: 8500n,
        liquidationPenaltyBps: 400n, // 4% penalty
        branchTicks: [
          // Deeply underwater tick with bad debt (debt $60k, collateral $52k -> max absorbable = 52k / 1.04 = $50k)
          {
            tickId: 210,
            branchId: 1,
            positionCount: 12,
            tickDebtUsdMicros: 60_000_000_000n,
            tickCollateralUsdMicros: 52_000_000_000n,
            tickRatioLtvBps: 11538n,
          },
          // Underwater healthy-collateral tick ($40k debt, $45k col -> full $40k absorbable)
          {
            tickId: 205,
            branchId: 1,
            positionCount: 8,
            tickDebtUsdMicros: 40_000_000_000n,
            tickCollateralUsdMicros: 45_000_000_000n,
            tickRatioLtvBps: 8888n,
          },
          // Safe tick below LT (must NOT be liquidated!)
          {
            tickId: 190,
            branchId: 1,
            positionCount: 25,
            tickDebtUsdMicros: 100_000_000_000n,
            tickCollateralUsdMicros: 150_000_000_000n,
            tickRatioLtvBps: 6666n,
          },
        ],
        dexUnwindLiquidityUsdMicros: 10_000_000_000_000n, // $10M
        maxFlashLoanUsdMicros: 500_000_000_000n,
        dexSwapFeeBps: 5n,
        smartLiquidityFeeRebateBps: 2n,
        flashLoanFeeBps: 0n,
        baseFeePerGasWei: GWEI / 5n,
        priorityFeePerGasWei: 0n,
        nativePriceUsdMicros: 3_000_000_000n,
        timestampMs: SAMPLE_NOW_MS,
      },
      {},
      SAMPLE_NOW_MS + 1000n,
    );

    assert.equal(res.executable, true);
    assert.equal(res.zeroCollateralRequired, true);
    assert.equal(res.totalBranchTicks, 3);
    assert.equal(res.underwaterTicksCount, 2);
    assert.equal(res.underwaterPositionsCount, 20n);
    assert.equal(res.badDebtCappedUsdMicros, 10_000_000_000n); // exact $10k bad debt capped!
    assert.equal(res.maxBranchAbsorbableUsdMicros, 90_000_000_000n); // $50k + $40k
    assert.equal(res.effectiveDexFeeBps, 3n);
    assert.ok(res.batchGasUnits < res.singleUserLoopGasUnits);
    assert.ok(res.gasEfficiencyMultipleBps > 100_000n); // > 10x gas efficiency vs per-user loop!
    assert.equal(
      res.grossLiquidationBonusUsdMicros - res.totalCostUsdMicros,
      res.rawNetProfitUsdMicros,
    );

    // No underwater ticks -> SKIP fail-closed
    const safeOnly = evaluateFluidVaultLiquidation(
      {
        opportunityId: "fluid-safe",
        chain: "arbitrum",
        vaultId: "vault-safe",
        vaultType: FLUID_VAULT_STANDARD,
        collateralSymbol: "WETH",
        debtSymbol: "USDC",
        liquidationThresholdBps: 8500n,
        liquidationPenaltyBps: 300n,
        branchTicks: [
          {
            tickId: 100,
            branchId: 0,
            positionCount: 5,
            tickDebtUsdMicros: 10_000_000_000n,
            tickCollateralUsdMicros: 20_000_000_000n,
            tickRatioLtvBps: 5000n,
          },
        ],
        dexUnwindLiquidityUsdMicros: 5_000_000_000_000n,
        maxFlashLoanUsdMicros: 100_000_000_000n,
        baseFeePerGasWei: GWEI,
        nativePriceUsdMicros: 3_000_000_000n,
        timestampMs: SAMPLE_NOW_MS,
      },
      {},
      SAMPLE_NOW_MS,
    );
    assert.equal(safeOnly.executable, false);
    assert.equal(safeOnly.skipReason, "NO_UNDERWATER_TICKS");

    const sample = buildSampleOpportunities(Number(SAMPLE_NOW_MS));
    const unified = scanFluidOpportunities(
      { dexSpreads: sample.fluidDexSpreads, vaultLiquidations: sample.fluidVaultLiquidations },
      {},
      SAMPLE_NOW_MS,
    );
    assert.equal(unified.scannedCount, 2);
    assert.equal(unified.executableCount, 2);
  });
});

// =============================================================================
// 3. RedStone Atom / OEV-Share Nash Bid Engine
// =============================================================================

describe("RedStone Atom / OEV-Share Nash Bid Calibrator", () => {
  test("computes exact (N-1)/N Nash shading, caps at maxBidShareBp, and preserves minProfitUsd after wei quantization", () => {
    // N=4 -> Nash 75% = 7500 bp (below 8500 bp cap)
    const n4 = calibrateOevBid(
      {
        auctionId: "atom-n4",
        protocol: "morpho_blue",
        grossEdgeUsdMicros: 500_000_000n, // $500
        swapSlippageUsdMicros: 10_000_000n, // $10
        gasCostUsdMicros: 10_000_000n, // $10 -> preBidSurplus = $480
        nativePriceUsdMicros: 25_000_000n, // $25 HYPE
        competitorCount: 4n,
        oracleTimestampMs: SAMPLE_NOW_MS - 1000n,
      },
      { maxBidShareBp: 8500n, minProfitUsdMicros: 2_000_000n, maxOracleAgeMs: 5_000n },
      SAMPLE_NOW_MS,
    );
    assert.equal(n4.shouldBid, true);
    assert.equal(n4.action, "BID_DRY_RUN");
    assert.equal(n4.nashRawShareBp, 7500n);
    assert.equal(n4.appliedBidShareBp, 7500n);
    assert.equal(n4.bidUsdMicros, 360_000_000n); // 75% of $480 = $360
    assert.equal(n4.bidWei, (360_000_000n * WAD) / 25_000_000n); // exact 14.4 HYPE in wei
    assert.equal(n4.netAfterBidUsdMicros, 120_000_000n); // $120 >= $2 floor
    assert.equal(n4.bindingCap, "nash_equilibrium");

    // N=20 -> Nash 95% = 9500 bp -> strictly capped to maxBidShareBp = 8200 bp!
    const n20 = calibrateOevBid(
      {
        auctionId: "atom-n20",
        protocol: "hyperlend_v3_6",
        grossEdgeUsdMicros: 500_000_000n,
        swapSlippageUsdMicros: 0n,
        gasCostUsdMicros: 0n,
        nativePriceUsdMicros: 25_000_000n,
        competitorCount: 20n,
        oracleTimestampMs: SAMPLE_NOW_MS,
      },
      { maxBidShareBp: 8200n, minProfitUsdMicros: 2_000_000n },
      SAMPLE_NOW_MS,
    );
    assert.equal(n20.shouldBid, true);
    assert.equal(n20.nashRawShareBp, 9500n);
    assert.ok(n20.appliedBidShareBp <= 8200n);
    assert.ok(n20.grossBidShareBp <= 8200n);
    assert.equal(n20.bindingCap, "max_bid_share_bp");

    // N=1 sole bidder -> 0% Nash shading, keeps full surplus
    const n1 = calibrateOevBid(
      {
        auctionId: "atom-n1",
        protocol: "morpho_blue",
        grossEdgeUsdMicros: 20_000_000n,
        gasCostUsdMicros: 2_000_000n,
        nativePriceUsdMicros: 25_000_000n,
        competitorCount: 1n,
        oracleTimestampMs: SAMPLE_NOW_MS,
      },
      { maxBidShareBp: 8500n, minProfitUsdMicros: 1_500_000n },
      SAMPLE_NOW_MS,
    );
    assert.equal(n1.shouldBid, true);
    assert.equal(n1.bidWei, 0n);
    assert.equal(n1.netAfterBidUsdMicros, 18_000_000n);

    // Small surplus where Nash 80% would leave < minProfitUsd -> bid reduced to strictly preserve minProfitUsd!
    const profitCapped = calibrateOevBid(
      {
        auctionId: "atom-floor-cap",
        protocol: "morpho_blue",
        grossEdgeUsdMicros: 10_000_000n, // $10
        gasCostUsdMicros: 2_000_000n, // $2 -> surplus = $8
        nativePriceUsdMicros: 25_000_000n,
        competitorCount: 5n, // Nash 80% = $6.40 -> would leave $1.60 < $3.00 floor
        oracleTimestampMs: SAMPLE_NOW_MS,
      },
      { maxBidShareBp: 8500n, minProfitUsdMicros: 3_000_000n },
      SAMPLE_NOW_MS,
    );
    assert.equal(profitCapped.shouldBid, true);
    assert.equal(profitCapped.bindingCap, "min_profit_floor");
    assert.ok(profitCapped.netAfterBidUsdMicros >= 3_000_000n);
    assert.ok(profitCapped.realizedBidUsdMicros <= 5_000_000n);

    // Config maxBidShareBp > HARD_MAX_BID_SHARE_BP (9000n) throws RangeError
    assert.throws(
      () =>
        calibrateOevBid(
          {
            auctionId: "bad-cap",
            grossEdgeUsdMicros: 100_000_000n,
            gasCostUsdMicros: 1_000_000n,
            nativePriceUsdMicros: 25_000_000n,
            competitorCount: 3n,
            oracleTimestampMs: SAMPLE_NOW_MS,
          },
          { maxBidShareBp: HARD_MAX_BID_SHARE_BP + 1n },
          SAMPLE_NOW_MS,
        ),
      RangeError,
    );
  });

  test("fails closed on grossEdge <= gasCost, N < 1, stale/future/missing oracle, and negative EV", () => {
    const base = {
      auctionId: "atom-fail",
      protocol: "morpho_blue",
      grossEdgeUsdMicros: 100_000_000n,
      gasCostUsdMicros: 2_000_000n,
      nativePriceUsdMicros: 25_000_000n,
      competitorCount: 4n,
      oracleTimestampMs: SAMPLE_NOW_MS,
    };

    const edgeEqGas = calibrateOevBid({ ...base, grossEdgeUsdMicros: 2_000_000n }, {}, SAMPLE_NOW_MS);
    assert.equal(edgeEqGas.shouldBid, false);
    assert.equal(edgeEqGas.bidWei, 0n);
    assert.equal(edgeEqGas.skipReason, "GROSS_EDGE_LEQ_GAS_COST");

    const edgeLtGas = calibrateOevBid({ ...base, grossEdgeUsdMicros: 1_000_000n }, {}, SAMPLE_NOW_MS);
    assert.equal(edgeLtGas.shouldBid, false);
    assert.equal(edgeLtGas.skipReason, "GROSS_EDGE_LEQ_GAS_COST");

    const zeroCompetitors = calibrateOevBid({ ...base, competitorCount: 0n }, {}, SAMPLE_NOW_MS);
    assert.equal(zeroCompetitors.shouldBid, false);
    assert.equal(zeroCompetitors.bidWei, 0n);
    assert.equal(zeroCompetitors.skipReason, "INVALID_COMPETITOR_COUNT");

    const negCompetitors = calibrateOevBid({ ...base, competitorCount: -3n }, {}, SAMPLE_NOW_MS);
    assert.equal(negCompetitors.shouldBid, false);
    assert.equal(negCompetitors.skipReason, "INVALID_COMPETITOR_COUNT");

    const staleOracle = calibrateOevBid(
      { ...base, oracleTimestampMs: SAMPLE_NOW_MS - 6_000n },
      { maxOracleAgeMs: 5_000n },
      SAMPLE_NOW_MS,
    );
    assert.equal(staleOracle.shouldBid, false);
    assert.equal(staleOracle.skipReason, "STALE_ORACLE_TIMESTAMP");

    const futureOracle = calibrateOevBid(
      { ...base, oracleTimestampMs: SAMPLE_NOW_MS + 100n },
      {},
      SAMPLE_NOW_MS,
    );
    assert.equal(futureOracle.shouldBid, false);
    assert.equal(futureOracle.skipReason, "FUTURE_ORACLE_TIMESTAMP");

    const missingOracle = calibrateOevBid({ ...base, oracleTimestampMs: null }, {}, SAMPLE_NOW_MS);
    assert.equal(missingOracle.shouldBid, false);
    assert.equal(missingOracle.skipReason, "MISSING_ORACLE_TIMESTAMP");

    // High revert gas makes expected value negative -> fail-closed SKIP
    const negEv = calibrateOevBid(
      { ...base, grossEdgeUsdMicros: 10_000_000n, revertGasUsdMicros: 20_000_000n, competitorCount: 5n },
      {},
      SAMPLE_NOW_MS,
    );
    assert.equal(negEv.shouldBid, false);
    assert.equal(negEv.bidWei, 0n);
    assert.equal(negEv.skipReason, "NEGATIVE_EXPECTED_VALUE");

    // Empirical CDF & HYPE daily gas budget choke checks
    assert.equal(evaluateEmpiricalWinProbabilityBps(3000n), 0n); // 30% PGA wins 0% of Atom auctions
    assert.equal(evaluateEmpiricalWinProbabilityBps(7800n), 5000n); // median 78% -> 50% win prob
    assert.equal(evaluateEmpiricalWinProbabilityBps(9500n), 10_000n);

    const choke = evaluateNativeBudgetMismatch({
      maxDailyGasNativeWad: WAD / 2n, // 0.5 HYPE
      nativePriceUsdMicros: 25_000_000n, // $25 -> $12.50/day
      maxDailyPrioritySpendUsdMicros: 250_000_000n, // $250 target -> CHOKED
    });
    assert.equal(choke.mismatchDetected, true);
    assert.equal(choke.severity, "CHOKED");
    assert.equal(choke.shortfallUsdMicros, 237_500_000n);

    const scan = scanOevAuctions([base, edgeEqGas], {}, SAMPLE_NOW_MS);
    assert.equal(scan.biddableCount, 1);
    assert.equal(scan.skippedCount, 1);
  });
});

// =============================================================================
// 4. Read-Only RPC Allowlist, Multicall3 Pure-BigInt ABI & Failover
// =============================================================================

describe("Read-Only RPC Allowlist, Pure-BigInt Multicall3 & Failover", () => {
  test("blocks every state-mutating / broadcast / signing RPC method BEFORE calling fetch()", async () => {
    let fetchCalls = 0;
    const rpc = makeReadOnlyRpc("https://eth-mainnet.example.invalid/v2/SUPER_SECRET_KEY", {
      fetchImpl: async () => {
        fetchCalls += 1;
        return { status: 200, text: async () => JSON.stringify({ jsonrpc: "2.0", id: 1, result: "0x1" }) };
      },
      sleepImpl: async () => {},
    });

    const forbidden = [
      "eth_sendRawTransaction",
      "eth_sendTransaction",
      "eth_sign",
      "personal_sign",
      "eth_signTypedData_v4",
      "mev_sendBundle",
      "eth_sendBundle",
      "eth_sendPrivateTransaction",
      "debug_traceTransaction",
      "",
    ];

    for (const method of forbidden) {
      assert.throws(() => assertReadOnlyRpcMethod(method), ReadOnlyRpcError);
      await assert.rejects(() => rpc.call(method, []), ReadOnlyRpcError);
    }

    // Batch containing a single forbidden method must also fail BEFORE any network call!
    await assert.rejects(
      () =>
        rpc.batch([
          ["eth_blockNumber", []],
          ["eth_sendRawTransaction", ["0xdeadbeef"]],
        ]),
      ReadOnlyRpcError,
    );
    assert.equal(fetchCalls, 0);

    // Allowed read-only method succeeds
    const bn = await rpc.call("eth_blockNumber", []);
    assert.equal(bn, "0x1");
    assert.equal(fetchCalls, 1);
  });

  test("Multicall3 pure-BigInt encodeAggregate3 / decodeAggregate3 round-trip and corrupt payload rejection", async () => {
    const targetA = "0x1111111111111111111111111111111111111111";
    const targetB = "0x2222222222222222222222222222222222222222";
    const encoded = encodeAggregate3([
      { target: targetA, allowFailure: true, callData: "0x0902f1ac" },
      { target: targetB, allowFailure: false, callData: "0xc815641c" },
    ]);
    assert.ok(encoded.startsWith(MULTICALL3_AGGREGATE3_SELECTOR));

    const retPayload = encodeAggregate3Return([
      { success: true, returnData: `0x${padUint256(1_000n)}${padUint256(2_000n)}` },
      { success: false, returnData: "0x" },
    ]);
    const decoded = decodeAggregate3(retPayload);
    assert.equal(decoded.length, 2);
    assert.equal(decoded[0].success, true);
    assert.equal(decoded[1].success, false);

    // Corrupt / truncated / invalid-bool payloads fail closed
    assert.throws(() => decodeAggregate3("0x1234"), RangeError);
    assert.throws(
      () =>
        decodeAggregate3(
          `0x${padUint256(32n)}${padUint256(1n)}${padUint256(32n)}${padUint256(2n)}${padUint256(64n)}${padUint256(0n)}`,
        ),
      RangeError,
    );

    // End-to-end Multicall3 probe for UniV4 StateView & Fluid Reserves
    const poolId = `0x${"ab".repeat(32)}`;
    // Wave 58: slot0.lpFee is the hook-written CURRENT fee (3000 pips), never the flag; the flag lives in PoolKey.fee
    const mockSlot0 = `0x${padUint256(79228162514264337593543950336n)}${padUint256(0n)}${padUint256(0n)}${padUint256(3_000n)}`;
    const mockLiq = `0x${padUint256(5_000_000n)}`;
    const mockRes = `0x${padUint256(10_000n)}${padUint256(20_000n)}`;

    const rpc = makeReadOnlyRpc("https://rpc.example.invalid/v2/SECRET_TOKEN_XYZ", {
      fetchImpl: async (_url, opts) => {
        const body = JSON.parse(opts.body);
        assert.equal(body.method, "eth_call");
        assert.equal(body.params[0].to, MULTICALL3_ADDRESS.toLowerCase());
        const isV4 = body.params[0].data.includes("c815641c");
        const result = isV4
          ? encodeAggregate3Return([
              { success: true, returnData: mockSlot0 },
              { success: true, returnData: mockLiq },
            ])
          : encodeAggregate3Return([{ success: true, returnData: mockRes }]);
        return { status: 200, text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, result }) };
      },
    });

    const v4States = await fetchUniV4PoolStatesViaMulticall(rpc, targetA, [poolId], { poolKeyFees: new Map([[poolId, LP_FEE_DYNAMIC_FLAG]]) });
    assert.equal(v4States.length, 1);
    assert.equal(v4States[0].ok, true);
    assert.equal(v4States[0].slot0.isDynamicFeeHook, true);
    assert.equal(v4States[0].slot0.lpFee, 3_000n);
    const unknownKey = await fetchUniV4PoolStatesViaMulticall(rpc, targetA, [poolId]);
    assert.equal(unknownKey[0].slot0.isDynamicFeeHook, null, "unknown PoolKey.fee -> dynamic flag unverified");
    assert.equal(v4States[0].liquidity, 5_000_000n);

    const fluidRes = await fetchFluidPoolReservesViaMulticall(rpc, [targetB]);
    assert.equal(fluidRes[0].ok, true);
    assert.equal(fluidRes[0].reserve0, 10_000n);
    assert.equal(fluidRes[0].reserve1, 20_000n);

    // decodeUniV4Slot0 rejects zero sqrtPriceX96
    assert.equal(decodeUniV4Slot0(`0x${padUint256(0n)}${padUint256(0n)}${padUint256(0n)}${padUint256(500n)}`), null);
  });

  test("failover switches on transport error, never fails over on deterministic RPC error", async () => {
    const switches = [];
    const rpc = makeFailoverReadOnlyRpc(
      [
        "https://primary.example.invalid/v2/KEY_PRIMARY_12345",
        "https://backup.example.invalid/v2/KEY_BACKUP_67890",
      ],
      {
        retries: 0,
        backoffMs: 1,
        sleepImpl: async () => {},
        onSwitch: (ev) => switches.push(ev),
        fetchImpl: async (url) => {
          if (url.includes("primary")) {
            throw new Error("network down at https://primary.example.invalid/v2/KEY_PRIMARY_12345");
          }
          return { status: 200, text: async () => JSON.stringify({ jsonrpc: "2.0", id: 1, result: "0x2a" }) };
        },
      },
    );

    const bn = await rpc.call("eth_blockNumber", []);
    assert.equal(bn, "0x2a");
    assert.equal(rpc.activeIndex(), 1);
    assert.equal(switches.length, 1);
    assert.equal(switches[0].from, "https://primary.example.invalid/***");
    assert.equal(switches[0].to, "https://backup.example.invalid/***");
    assert.ok(!switches[0].reason.includes("KEY_PRIMARY_12345"));

    // Revert / JSON-RPC error propagates directly without switching
    const rpcRevert = makeFailoverReadOnlyRpc(["https://a.example.invalid", "https://b.example.invalid"], {
      retries: 0,
      fetchImpl: async (url) => {
        if (url.includes("b.example")) throw new Error("should not fail over to b");
        return {
          status: 200,
          text: async () => JSON.stringify({ jsonrpc: "2.0", id: 1, error: { code: 3, message: "execution reverted" } }),
        };
      },
    });
    await assert.rejects(() => rpcRevert.call("eth_call", [{ to: padAddress("0x0000000000000000000000000000000000000001") }]), /execution reverted/);
    assert.equal(rpcRevert.activeIndex(), 0);
  });
});

// =============================================================================
// 5. HALT Kill-Switch, Persisted Rolling Revert-Gas Breaker & redactUrl()
// =============================================================================

describe("HALT Kill-Switch, Rolling Revert-Gas Breaker & URL Redaction", () => {
  test("redactUrl() and errText() scrub private RPC paths, userinfo, query keys, and Bearer tokens", () => {
    const cases = [
      ["https://eth-mainnet.g.alchemy.com/v2/secret_alchemy_token_999", "https://eth-mainnet.g.alchemy.com/***"],
      ["https://foo.quiknode.pro/abc1234567890def/", "https://foo.quiknode.pro/***"],
      ["wss://user:superpass@rpc.example.com/ws/key?api-key=MYSECRET", "wss://rpc.example.com/***"],
      ["https://user:p@ss/word@evil.example.com/path", "https://***/***"],
      ["Authorization: Bearer super_secret_bearer_token_12345", "Authorization: Bearer ***"],
      ["failed api_key=abc123secret at https://rpc.example.com", "failed api_key=*** at https://rpc.example.com"],
    ];
    for (const [raw, expected] of cases) {
      assert.equal(redactUrl(raw), expected);
    }
    const err = new Error("HTTP 502 from https://node.example.com/v2/SUPER_SECRET_TOKEN_9876543210");
    const clipped = errText(err, 45);
    assert.ok(!clipped.includes("SUPER_SECRET"));
    assert.ok(clipped.includes("https://node.example.com/***"));
    assert.equal(decodeRevertReason("0x4e487b71" + padUint256(0x11n)), "Panic(0x11)");
  });

  test("HALT file, rolling revert-gas persistence, consecutive reverts, and corrupt state fail closed", () => {
    const tmp = makeTempDir();
    try {
      const statePath = path.join(tmp, "breaker_state.json");
      const haltPath = path.join(tmp, "HALT");
      let clock = 1_795_737_600_000;

      const breaker = createSafetyBreaker({
        statePath,
        haltPath,
        maxRollingGasUsd: "5.00",
        windowS: 3600,
        maxConsecutiveReverts: 3,
        now: () => clock,
      });
      assert.equal(breaker.check().ok, true);

      // Manual HALT file immediately fails closed
      fs.writeFileSync(haltPath, "manual stop\n", "utf8");
      assert.equal(breaker.check().ok, false);
      assert.equal(breaker.check().reason, "HALT_FILE_PRESENT");
      fs.unlinkSync(haltPath);
      assert.equal(breaker.check().ok, true);

      // Rolling revert gas >= $5.00 trips breaker, writes HALT, and persists across restart!
      breaker.recordRevert({ gasUsdMicros: 3_000_000n, reason: "revert-1" });
      assert.equal(breaker.check().ok, true);
      const tripped = breaker.recordRevert({ gasUsdMicros: 2_500_000n, reason: "revert-2" });
      assert.equal(tripped.ok, false);
      assert.equal(fs.existsSync(haltPath), true);
      assert.ok(tripped.reason.includes("ROLLING_REVERT_GAS_EXCEEDED"));

      // Restart from persisted state remains halted
      const reloaded = createSafetyBreaker({ statePath, haltPath, maxRollingGasUsd: "5.00", now: () => clock });
      assert.equal(reloaded.check().ok, false);

      // Owner deletes HALT -> clean resume
      fs.unlinkSync(haltPath);
      assert.equal(reloaded.check().ok, true);
      assert.equal(reloaded.check().consecutiveReverts, 0);

      // Corrupt breaker_state.json fails closed, writes HALT, and NEVER overwrites forensic evidence!
      const corruptBytes = "{corrupt-json-evidence";
      fs.writeFileSync(statePath, corruptBytes, "utf8");
      const corruptBreaker = createSafetyBreaker({ statePath, haltPath, now: () => clock });
      assert.equal(corruptBreaker.check().ok, false);
      assert.ok(corruptBreaker.check().reason.includes("BREAKER_STATE_CORRUPT"));
      assert.equal(fs.existsSync(haltPath), true);
      assert.equal(fs.readFileSync(statePath, "utf8"), corruptBytes);
    } finally {
      fs.rmSync(tmp, { recursive: true, force: true });
    }
  });
});

// =============================================================================
// 6. UNIV4_FLUID_LIVE_ARMED=0 Enforcement & Runner End-to-End Dry-Run
// =============================================================================

describe("UNIV4_FLUID_LIVE_ARMED=0 Enforcement & Coalesced Runner", () => {
  test("enforceDisarmedMode strictly enforces UNIV4_FLUID_LIVE_ARMED=0 and blocks any other value", () => {
    assert.equal(LIVE_BROADCAST_CAPABLE, false);
    assert.equal(enforceDisarmedMode({ UNIV4_FLUID_LIVE_ARMED: "0" }).armed, false);
    assert.equal(enforceDisarmedMode({}).armed, false);
    assert.throws(() => enforceDisarmedMode({}, { requireExplicitZero: true }), LiveArmViolationError);

    for (const bad of ["1", "true", "TRUE", "yes", "", "0 ", " 0", "00"]) {
      assert.throws(() => enforceDisarmedMode({ UNIV4_FLUID_LIVE_ARMED: bad }), LiveArmViolationError);
    }
  });

  test("CLI exits non-zero when UNIV4_FLUID_LIVE_ARMED !== '0' and runs cleanly in disarmed --once --sample mode", () => {
    const tmp = makeTempDir();
    try {
      const armedRes = spawnSync(process.execPath, [RUNNER_PATH, "--once", "--sample", "--state-dir", tmp], {
        env: { ...process.env, UNIV4_FLUID_LIVE_ARMED: "1" },
        encoding: "utf8",
      });
      assert.notEqual(armedRes.status, 0);
      assert.equal(armedRes.status, 2);
      assert.equal(fs.existsSync(path.join(tmp, "keeper_status.json")), false);

      const disarmedRes = spawnSync(process.execPath, [RUNNER_PATH, "--once", "--sample", "--state-dir", tmp], {
        env: { ...process.env, UNIV4_FLUID_LIVE_ARMED: "0" },
        encoding: "utf8",
      });
      assert.equal(disarmedRes.status, 0, disarmedRes.stderr);

      const statusPath = path.join(tmp, "keeper_status.json");
      const eventsPath = path.join(tmp, "events.jsonl");
      assert.equal(fs.existsSync(statusPath), true);
      assert.equal(fs.existsSync(eventsPath), true);

      const status = JSON.parse(fs.readFileSync(statusPath, "utf8"));
      assert.equal(status.schema, RUNNER_SCHEMA);
      assert.equal(status.liveArmed, false);
      assert.equal(status.liveBroadcastCapable, false);
      assert.equal(status.broadcastsAttempted, 0);
      assert.equal(status.engines.univ4.executableCount, 1);
      assert.equal(status.engines.fluid.executableCount, 2);
      assert.equal(status.engines.redstoneOev.biddableCount, 1);
    } finally {
      fs.rmSync(tmp, { recursive: true, force: true });
    }
  });

  test("attemptExecutionGuard never invokes submitFn, coalesced loop merges bursts, and event log rotates safely", async () => {
    const tmp = makeTempDir();
    try {
      let submitted = 0;
      const guardRes = await attemptExecutionGuard({
        opportunity: { opportunityId: "op-1" },
        env: { UNIV4_FLUID_LIVE_ARMED: "0" },
        submitFn: () => {
          submitted += 1;
        },
      });
      assert.equal(guardRes.executed, false);
      assert.equal(guardRes.dryRunOnly, true);
      assert.equal(submitted, 0);

      // Coalesced loop executes burst triggers in at most 2 runs
      let runs = 0;
      const loop = createCoalescedLoop(async () => {
        runs += 1;
        await new Promise((r) => setTimeout(r, 15));
      });
      const p1 = loop.trigger();
      loop.trigger();
      loop.trigger();
      await p1;
      assert.equal(runs, 2);
      assert.equal(loop.stats().coalesced, 1);

      // Event rotation redacts secrets and rotates at maxBytes
      const eventsPath = path.join(tmp, "events.jsonl");
      appendRotatedEvent(
        eventsPath,
        { msg: "probe https://eth.alchemy.com/v2/SECRET_ABC123456" },
        { maxBytes: 40, maxFiles: 2 },
      );
      appendRotatedEvent(
        eventsPath,
        { msg: "second https://eth.alchemy.com/v2/SECRET_DEF789012" },
        { maxBytes: 40, maxFiles: 2 },
      );
      assert.equal(fs.existsSync(`${eventsPath}.1`), true);
      const rotated = fs.readFileSync(`${eventsPath}.1`, "utf8");
      const current = fs.readFileSync(eventsPath, "utf8");
      assert.ok(!rotated.includes("SECRET_ABC123456"));
      assert.ok(!current.includes("SECRET_DEF789012"));

      // Exact BigInt primitives & EIP-1559 sanity
      assert.equal(isqrt(0n), 0n);
      assert.equal(isqrt(100n), 10n);
      assert.equal(isqrt(101n), 10n);
      assert.equal(parseDecimalToBigInt("12.345", 6), 12_345_000n);
      assert.throws(() => parseDecimalToBigInt(NaN, 6), RangeError);
      assert.throws(() => parseDecimalToBigInt(true, 6), TypeError);
      const badFee = computeEip1559GasCost({
        gasUnits: 100_000n,
        baseFeePerGasWei: 20n * GWEI,
        maxFeePerGasWei: 10n * GWEI,
        nativePriceUsdMicros: 3_000_000_000n,
      });
      assert.equal(badFee.ok, false);
      assert.equal(badFee.reason, "MAX_FEE_BELOW_BASE_FEE");

      // runScanOnce respects HALT file fail-closed
      const haltPath = path.join(tmp, "HALT");
      fs.writeFileSync(haltPath, "owner halt\n", "utf8");
      const haltedRun = await runScanOnce({
        env: { UNIV4_FLUID_LIVE_ARMED: "0", UNIV4_FLUID_STATE_DIR: tmp, UNIV4_FLUID_USE_SAMPLE: "1" },
      });
      assert.equal(haltedRun.status.breaker.ok, false);
      assert.equal(haltedRun.status.engines.univ4.scannedCount, 0);
      assert.equal(haltedRun.status.engines.fluid.scannedCount, 0);
      assert.equal(haltedRun.status.engines.redstoneOev.scannedCount, 0);

      // atomicWriteJson redacts URLs inside JSON output
      const redJsonPath = path.join(tmp, "redacted.json");
      atomicWriteJson(redJsonPath, { rpc: "https://foo.quiknode.pro/MY_PRIVATE_TOKEN_999/" });
      const written = fs.readFileSync(redJsonPath, "utf8");
      assert.ok(!written.includes("MY_PRIVATE_TOKEN_999"));
    } finally {
      fs.rmSync(tmp, { recursive: true, force: true });
    }
  });
});

// =============================================================================
// 7. PR #8: Live Multicall3 Pool-Slot/Hook-Flags Hydration, Rust N-API Hook & WS newHeads Trigger
// =============================================================================

describe("PR #8: UniV4 Multicall3 hydration, Hooks.sol flags, Rust N-API quote hook & WS newHeads", () => {
  test("decodes Uniswap V4 Hooks.sol 14-bit address permission flags and classifies risk tiers", () => {
    const none = decodeUniV4HookAddressFlags("0x0000000000000000000000000000000000000000");
    assert.equal(none.hasHook, false);
    assert.equal(none.riskTier, "NONE");
    assert.equal(none.canTakeCustomDelta, false);

    // beforeSwap (0x0080) | afterSwap (0x0040) = 0x00c0
    const swapHook = decodeUniV4HookAddressFlags("0x11111111111111111111111111111111111100c0");
    assert.equal(swapHook.hasHook, true);
    assert.equal(swapHook.beforeSwap, true);
    assert.equal(swapHook.afterSwap, true);
    assert.equal(swapHook.canTakeCustomDelta, false);
    assert.equal(swapHook.riskTier, "MEDIUM_SWAP_HOOK");

    // beforeSwap (0x0080) | beforeSwapReturnsDelta (0x0008) = 0x0088
    const customDeltaHook = decodeUniV4HookAddressFlags("0x2222222222222222222222222222222222220088");
    assert.equal(customDeltaHook.hasHook, true);
    assert.equal(customDeltaHook.beforeSwapReturnsDelta, true);
    assert.equal(customDeltaHook.canTakeCustomDelta, true);
    assert.equal(customDeltaHook.riskTier, "HIGH_CUSTOM_DELTA");
    assert.equal(customDeltaHook.mask, UNIV4_HOOK_PERMISSION_BITS.beforeSwap | UNIV4_HOOK_PERMISSION_BITS.beforeSwapReturnsDelta);

    assert.throws(() => decodeUniV4HookAddressFlags("0x1234"), RangeError);
  });

  test("hydrates live UniV4 pool slot0 + liquidity + hook flags via Multicall3 while keeping sample mode deterministic", async () => {
    const stateView = "0x3333333333333333333333333333333333333333";
    const poolA = `0x${"aa".repeat(32)}`;
    const poolB = `0x${"bb".repeat(32)}`;
    const Q96 = 1n << 96n;
    // Pool A: sqrtPriceX96 = 1 * 2^96 -> price = 1.0 WAD, dynamic fee flag set
    const mockSlotA = `0x${padUint256(Q96)}${padUint256(0n)}${padUint256(0n)}${padUint256(3_000n)}`;
    const mockLiqA = `0x${padUint256(5_000_000n * WAD)}`;
    // Pool B: reverted StateView call -> must fail closed (spotPriceWad=0n, poolLiquidityInWad=0n)
    const rpc = makeReadOnlyRpc("https://base.example.invalid/v2/SECRET_KEY_123", {
      fetchImpl: async (_url, opts) => {
        const body = JSON.parse(opts.body);
        if (body.method === "eth_getBlockByNumber") {
          return {
            status: 200,
            text: async () =>
              JSON.stringify({
                jsonrpc: "2.0",
                id: body.id,
                result: { number: "0x17d7840", timestamp: "0x69279680", baseFeePerGas: "0x2faf080" },
              }),
          };
        }
        const result = encodeAggregate3Return([
          { success: true, returnData: mockSlotA },
          { success: true, returnData: mockLiqA },
          { success: false, returnData: "0x" },
          { success: false, returnData: "0x" },
        ]);
        return { status: 200, text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, result }) };
      },
    });

    const opp = {
      opportunityId: "live-v4-multicall-test",
      chain: "base",
      settlementToken: "USDC",
      settlementTokenPriceUsdMicros: 1_000_000n,
      maxFlashAmountWad: 10_000n * WAD,
      baseFeePerGasWei: GWEI / 20n,
      priorityFeePerGasWei: GWEI / 100n,
      nativePriceUsdMicros: 3_000_000_000n,
      timestampMs: SAMPLE_NOW_MS,
      hops: [
        {
          hopId: "h1",
          poolId: poolA,
          venue: "univ4",
          tokenIn: "USDC",
          tokenOut: "USDT",
          hookAddress: "0x1111111111111111111111111111111111110080",
          poolKey: { fee: LP_FEE_DYNAMIC_FLAG }, // dynamic-fee flag lives in PoolKey.fee
          beforeSwapFeePpm: 300n,
          spotPriceWad: 1n,
          poolLiquidityInWad: 1n,
        },
        {
          hopId: "h2",
          poolId: poolB,
          poolKey: { fee: 500n },
          venue: "univ4",
          tokenIn: "USDT",
          tokenOut: "USDC",
          spotPriceWad: WAD,
          poolLiquidityInWad: 1_000_000n * WAD,
        },
      ],
    };

    const res = await hydrateUniV4OpportunitiesFromMulticall({
      rpc,
      stateViewAddress: stateView,
      opportunities: [opp],
      nowMs: Number(SAMPLE_NOW_MS),
      env: { UNIV4_FLUID_LIVE_ARMED: "0" },
    });
    assert.equal(res.hydratedPools, 1);
    assert.equal(res.failedPools, 1);
    const [h1, h2] = res.opportunities[0].hops;
    assert.equal(h1.hydratedOnChain, true);
    assert.equal(h1.spotPriceWad, WAD);
    assert.equal(h1.isDynamicFeeHook, true);
    assert.equal(h1.hookFlags.beforeSwap, true);
    assert.equal(h1.hookFlags.riskTier, "MEDIUM_SWAP_HOOK");
    assert.equal(h2.hydratedOnChain, false);
    assert.equal(h2.onChainHydrationError, "STATE_VIEW_READ_FAILED");
    assert.equal(h2.spotPriceWad, 0n);

    // Wired into runScanOnce: populates multicallHydration telemetry cleanly
    const tmp = makeTempDir();
    try {
      const scan = await runScanOnce({
        env: { UNIV4_FLUID_LIVE_ARMED: "0", UNIV4_FLUID_STATE_DIR: tmp, UNIV4_STATE_VIEW_ADDRESS: stateView },
        rpc,
        inputs: { univ4Opportunities: [opp], fluidDexSpreads: [], fluidVaultLiquidations: [], oevAuctions: [] },
        now: () => Number(SAMPLE_NOW_MS),
      });
      assert.equal(scan.status.multicallHydration.enabled, true);
      assert.equal(scan.status.multicallHydration.hydratedPools, 1);
      assert.equal(scan.status.multicallHydration.failedPools, 1);
      assert.equal(scan.status.engines.univ4.executableCount, 0, "unreadable pool B must fail closed");
    } finally {
      fs.rmSync(tmp, { recursive: true, force: true });
    }
  });

  test("wires optional Rust N-API mc_evm_v3_v4_quote hook with automatic fail-closed BigInt JS fallback", () => {
    let nativeCalls = 0;
    const mockAddon = {
      mc_evm_v3_v4_quote(amountInStr, pool) {
        nativeCalls += 1;
        if (pool.feePpm === 9999) throw new Error("simulated native panic");
        const amt = BigInt(amountInStr);
        // 8-tuple matching rust/apex-core/src/multichain_amm.rs:
        // (amount_in_used, fee, hook_fee, amount_out, sqrt_price_end_x96, liquidity_end, ticks_crossed, exhausted)
        const out = (amt * 101n) / 100n;
        return [amt.toString(), "0", "0", out.toString(), pool.sqrtPriceX96, pool.liquidity, 0, false];
      },
    };

    const hook = createEvmV3V4QuoteHook({ nativeAddon: mockAddon, env: { UNIV4_FLUID_LIVE_ARMED: "0" } });
    assert.equal(hook.nativeAvailable, true);

    const route = {
      id: "r-rust-v4",
      inputWad: 1_000n * WAD,
      gasCostWad: 0n,
      timestampMs: Number(SAMPLE_NOW_MS),
      optionsByHop: [
        [
          {
            poolId: "pool-v4-rust-1",
            venue: "univ4",
            tokenIn: "USDC",
            tokenOut: "WETH",
            spotPriceWad: (WAD * 101n) / 100n,
            sqrtPriceX96: 1n << 96n,
            liquidity: 10_000_000n * WAD,
            poolLiquidityInWad: 10_000_000n * WAD,
            feePpm: 500n,
            stateHash: "11".repeat(32),
          },
        ],
        [
          {
            poolId: "pool-v4-fallback-2",
            venue: "univ4",
            tokenIn: "WETH",
            tokenOut: "USDC",
            spotPriceWad: (WAD * 102n) / 100n,
            sqrtPriceX96: 1n << 96n,
            liquidity: 10_000_000n * WAD,
            poolLiquidityInWad: 10_000_000n * WAD,
            feePpm: 9999n, // triggers mock native throw -> automatic JS BigInt fallback!
            stateHash: "22".repeat(32),
          },
        ],
      ],
    };

    const scan = scanMultiHopUniV4FluidCycles({
      routes: [route],
      rustQuoteHook: hook,
      nowMs: Number(SAMPLE_NOW_MS),
      env: { UNIV4_FLUID_LIVE_ARMED: "0" },
    });
    assert.equal(scan.executableCount, 1);
    assert.ok(nativeCalls >= 2);
    assert.ok(scan.rustQuoteStats.nativeCalls >= 1);
    assert.ok(scan.rustQuoteStats.fallbacks >= 1, "throwing native hook must fall back fail-closed to BigInt JS");
  });

  test("auto-loads rust/apex-napi mc_evm_v3_v4_quote with 0 bit-level mismatches vs exact JS twin and honors disable switches", () => {
    const Q96 = 1n << 96n;
    const pools = [
      {
        label: "multi_tick_zero_for_one_hook_fee",
        amountIn: 10n ** 20n,
        pool: {
          sqrt_price_x96: Q96 * 2n,
          liquidity: 10n ** 21n,
          ticks: [
            [(Q96 * 195n) / 100n, 3n * 10n ** 20n],
            [(Q96 * 190n) / 100n, -(10n ** 20n)],
          ],
          zero_for_one: true,
          fee_ppm: 3_000n,
          hook_fee_ppm: 500n,
          sqrt_price_limit_x96: MC_MIN_SQRT_PRICE_X96,
        },
      },
      {
        label: "one_for_zero_u128",
        amountIn: 5n * 10n ** 19n,
        pool: {
          sqrt_price_x96: Q96,
          liquidity: 5n * 10n ** 21n,
          ticks: [[(Q96 * 105n) / 100n, 10n ** 21n]],
          zero_for_one: false,
          fee_ppm: 500n,
          hook_fee_ppm: 0n,
          sqrt_price_limit_x96: MC_MAX_SQRT_PRICE_X96,
        },
      },
      {
        label: "zero_liquidity_gap_cross",
        amountIn: 10n ** 18n,
        pool: {
          sqrt_price_x96: Q96 * 2n,
          liquidity: 0n,
          ticks: [[(Q96 * 18n) / 10n, -(5n * 10n ** 20n)]],
          zero_for_one: true,
          fee_ppm: 3_000n,
          hook_fee_ppm: 0n,
          sqrt_price_limit_x96: MC_MIN_SQRT_PRICE_X96,
        },
      },
    ];

    const autoHook = createEvmV3V4QuoteHook({
      env: { UNIV4_FLUID_LIVE_ARMED: "0", APEX_NAPI_DISABLE: process.env.APEX_NAPI_DISABLE, APEX_RUST_CORE: process.env.APEX_RUST_CORE },
    });
    const disabledHook = createEvmV3V4QuoteHook({ env: { UNIV4_FLUID_LIVE_ARMED: "0", APEX_NAPI_DISABLE: "1" } });
    const rustCoreOffHook = createEvmV3V4QuoteHook({ env: { UNIV4_FLUID_LIVE_ARMED: "0", APEX_RUST_CORE: "0" } });
    assert.equal(disabledHook.nativeLoaded, false);
    assert.equal(rustCoreOffHook.nativeLoaded, false);

    // Contract mismatch and nativeLoaded:false refuse fail-closed
    const staleHook = createEvmV3V4QuoteHook({
      nativeAddon: {
        nativeLoaded: true,
        multichain_amm_contract: () => "multichain_amm/999;STALE",
        mc_evm_v3_v4_quote: () => ({}),
      },
      env: { UNIV4_FLUID_LIVE_ARMED: "0" },
    });
    assert.equal(staleHook.nativeLoaded, false);
    const unloadedHook = createEvmV3V4QuoteHook({
      nativeAddon: {
        nativeLoaded: false,
        multichain_amm_contract: () => MULTICHAIN_AMM_CONTRACT,
        mc_evm_v3_v4_quote: () => ({}),
      },
      env: { UNIV4_FLUID_LIVE_ARMED: "0" },
    });
    assert.equal(unloadedHook.nativeLoaded, false);

    for (const { label, amountIn, pool } of pools) {
      const qAuto = autoHook.quotePool(amountIn, pool);
      const qDis = disabledHook.quotePool(amountIn, pool);
      const qTwin = quoteEvmV3V4ExactTwin(amountIn, pool);
      if (autoHook.nativeLoaded) {
        assert.equal(qAuto.engine, "rust_napi", `${label} must run on compiled rust_napi`);
      } else {
        assert.equal(qAuto.engine, "bigint_js_exact");
      }
      assert.equal(qDis.engine, "bigint_js_exact");
      assert.equal(qAuto.amountInUsed, qTwin.amount_in_used, `${label}: amountInUsed`);
      assert.equal(qAuto.fee, qTwin.fee, `${label}: fee`);
      assert.equal(qAuto.hookFee, qTwin.hook_fee, `${label}: hookFee`);
      assert.equal(qAuto.amountOut, qTwin.amount_out, `${label}: amountOut`);
      assert.equal(qAuto.sqrtPriceEndX96, qTwin.sqrt_price_end_x96, `${label}: sqrtPriceEndX96`);
      assert.equal(qAuto.liquidityEnd, qTwin.liquidity_end, `${label}: liquidityEnd`);
      assert.equal(qAuto.ticksCrossed, Number(qTwin.ticks_crossed), `${label}: ticksCrossed`);
      assert.equal(qAuto.exhausted, qTwin.exhausted, `${label}: exhausted`);
      assert.equal(qDis.amountOut, qAuto.amountOut, `${label}: disabled parity`);
    }

    // End-to-end multi-hop cycle scan produces bit-identical output across native vs disabled
    const q96Route = {
      id: "r-q96-parity",
      inputWad: 10n ** 19n,
      gasCostWad: 0n,
      timestampMs: Number(SAMPLE_NOW_MS),
      optionsByHop: [
        [
          {
            poolId: "pool-q96-leg1",
            venue: "univ4",
            tokenIn: "USDC",
            tokenOut: "WETH",
            spotPriceWad: 4n * WAD,
            sqrtPriceX96: Q96 * 2n,
            liquidity: 10n ** 22n,
            poolLiquidityInWad: 10n ** 22n,
            zeroForOne: true,
            feePpm: 500n,
            hookFeePpm: 100n,
            stateHash: "aa".repeat(32),
          },
        ],
        [
          {
            poolId: "pool-q96-leg2",
            venue: "univ4",
            tokenIn: "WETH",
            tokenOut: "USDC",
            spotPriceWad: WAD / 2n,
            sqrtPriceX96: (Q96 * 19n) / 10n,
            liquidity: 10n ** 22n,
            poolLiquidityInWad: 10n ** 22n,
            zeroForOne: false,
            feePpm: 500n,
            hookFeePpm: 0n,
            stateHash: "bb".repeat(32),
          },
        ],
      ],
    };
    const scanAuto = scanMultiHopUniV4FluidCycles({
      routes: [q96Route],
      nowMs: Number(SAMPLE_NOW_MS),
      env: { UNIV4_FLUID_LIVE_ARMED: "0", APEX_NAPI_DISABLE: process.env.APEX_NAPI_DISABLE, APEX_RUST_CORE: process.env.APEX_RUST_CORE },
    });
    const scanDis = scanMultiHopUniV4FluidCycles({
      routes: [q96Route],
      nowMs: Number(SAMPLE_NOW_MS),
      env: { UNIV4_FLUID_LIVE_ARMED: "0", APEX_NAPI_DISABLE: "1" },
    });
    assert.equal(scanAuto.executableCount, scanDis.executableCount);
    assert.equal(scanAuto.results[0].expectedOutWad, scanDis.results[0].expectedOutWad);
    assert.equal(scanAuto.results[0].netProfitWad, scanDis.results[0].netProfitWad);
    if (autoHook.nativeLoaded) {
      assert.ok(scanAuto.rustQuoteStats.nativeCalls >= 2);
    }
  });

  test("validates WS URLs, enforces disarmed guard, and triggers continuous runner on WS newHeads", async () => {
    assert.throws(() => validateWsUrl("ws://public.example.invalid/ws"), RangeError);
    assert.throws(() => validateWsUrl("wss://user:pass@rpc.example.invalid/ws"), RangeError);
    assert.equal(validateWsUrl("ws://127.0.0.1:8546").loopback, true);
    assert.throws(
      () => createWsNewHeadsTrigger({ urls: ["wss://rpc.example.invalid/ws"], env: { UNIV4_FLUID_LIVE_ARMED: "1" } }),
      LiveArmViolationError,
    );

    const sockets = [];
    class MockWs {
      constructor(url) {
        this.url = url;
        this.sent = [];
        this.closed = false;
        this.listeners = new Map();
        sockets.push(this);
        queueMicrotask(() => this.emit("open", {}));
      }
      addEventListener(type, fn) {
        if (!this.listeners.has(type)) this.listeners.set(type, []);
        this.listeners.get(type).push(fn);
      }
      send(payload) { this.sent.push(payload); const m = JSON.parse(payload); if (m.method === "eth_chainId") queueMicrotask(() => this.emit("message", { data: JSON.stringify({ jsonrpc: "2.0", id: m.id, result: "0x1" }) })); }
      close() { this.closed = true; }
      emit(type, ev) {
        for (const fn of this.listeners.get(type) ?? []) fn(ev);
      }
    }

    const tmp = makeTempDir();
    try {
      const handle = await runMain(
        ["--poll-ms", "60000", "--state-dir", tmp],
        { UNIV4_FLUID_LIVE_ARMED: "0", UNIV4_FLUID_WS_URLS: "wss://base-ws.example.invalid/v2/secret" },
        {
          WebSocketImpl: MockWs,
          inputs: buildSampleOpportunities(Number(SAMPLE_NOW_MS)),
          now: () => Number(SAMPLE_NOW_MS),
        },
      );
      try {
        assert.equal(handle.ok, true);
        assert.equal(handle.wsTrigger.active, true);
        await new Promise((r) => setTimeout(r, 25));
        assert.equal(sockets.length, 1);
        assert.equal(JSON.parse(sockets[0].sent[0]).method, "eth_chainId", "W68 round 3: the socket proves its chain first");
        assert.deepEqual(JSON.parse(sockets[0].sent[1]).params, ["newHeads"]);

        // W68 round 4: a head older than the 15 s head bound still only WAKES a scan (the scan reads its own head over
        // HTTP and never pins to the WS head); it just never proves the stream healthy.
        const runsStale = handle.loop.stats().runs;
        sockets[0].emit("message", {
          data: JSON.stringify({
            jsonrpc: "2.0",
            method: "eth_subscription",
            params: { subscription: "0x1", result: { number: "0x17d7844", timestamp: "0x69279680", baseFeePerGas: "0x2faf080" } },
          }),
        });
        await new Promise((r) => setTimeout(r, 40));
        assert.ok(handle.loop.stats().runs > runsStale, "a stale WS head is still a wake-up");
        await new Promise((r) => setTimeout(r, 120)); // past the 100 ms min wake spacing

        const runsBefore = handle.loop.stats().runs;
        sockets[0].emit("message", {
          data: JSON.stringify({
            jsonrpc: "2.0",
            method: "eth_subscription",
            params: {
              subscription: "0x1",
              result: { number: "0x17d7845", timestamp: "0x6b08c7ff", baseFeePerGas: "0x2faf080" },
            },
          }),
        });
        await new Promise((r) => setTimeout(r, 40));
        assert.ok(handle.loop.stats().runs > runsBefore, "WS newHeads must trigger scan loop immediately");
        const status = JSON.parse(fs.readFileSync(path.join(tmp, "keeper_status.json"), "utf8"));
        assert.equal(status.triggerSource, "ws_newHeads");
        // W68 round 2: the WS head only woke the scan; it is never adopted (or reported) as the cycle head. No HTTP RPC is
        // configured here, so the cycle has no head at all.
        assert.equal(status.rpcHead, null);
      } finally {
        handle.stop();
      }
      assert.equal(sockets[0].closed, true);
    } finally {
      fs.rmSync(tmp, { recursive: true, force: true });
    }
  });
});
