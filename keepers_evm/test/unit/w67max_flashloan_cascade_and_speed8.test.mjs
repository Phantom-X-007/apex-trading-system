/**
 * W67-MAX (Lane B): keepers_evm/flashloan_cascade_planner.mjs + SPEED-8 armed native loading in
 * keepers_evm/native_fleet_kernels.mjs. Offline: pure functions and mocked native addons only, no network, no keys.
 */
import assert from "node:assert/strict";
import { after, describe, it } from "node:test";

import {
  AAVE_MIN_LEFTOVER_BASE,
  CascadePlannerError,
  DEFAULT_MAX_TX_COST_CAP_WEI,
  GWEI,
  LIVE_BROADCAST_CAPABLE,
  Q96,
  RAY,
  WAD,
  aaveCloseFactor,
  aaveLiquidationOutcome,
  clipperPrice,
  clipperTake,
  computeKeeperPriorityBid,
  packCascadeBatch,
  planCompoundV3AtomicAbsorbBuy,
  planSkyDutchAuctionSnipe,
  poolAmountOut,
  quoteSplitSwapValidated,
  rpow,
  sizeEvmFlashloanLiquidation,
} from "../../flashloan_cascade_planner.mjs";
import {
  ARMED_DEFAULT_CROSS_CHECK_EVERY,
  FLEET_KERNELS_CONTRACT,
  KEEPER_GOLDEN_VECTORS,
  NATIVE_ERROR_DEMOTE_LIMIT,
  clearKeeperArmedDemotionLatch,
  loadNativeKeeperKernels,
  mcErc4626PendleQuoteTwin,
  mcPgaNashTipWeiTwin,
  nativeKeeperKernelsStatus,
  parseKeeperArmedFlag,
  quoteKeeperVaultErc4626,
  solveKeeperPgaNashTipWei,
} from "../../native_fleet_kernels.mjs";

const E6 = 1_000_000n;
const E8 = 100_000_000n;
const USDC_PER_ETH = 3_000n * E6;

// Deep WETH -> USDC pool at $3,000 (30 bps).
const deepWethUsdc = { kind: "V2", id: "uni-v2-deep", reserveIn: 20_000n * WAD, reserveOut: 60_000_000n * E6, feeBps: 30n };

function whaleInput(overrides = {}) {
  return {
    debt: { decimals: 6n, priceBase: E8, userDebt: 2_000_000n * E6 },
    collateral: { decimals: 18n, priceBase: 3_000n * E8, userBalance: 700n * WAD, liquidationBonusBps: 10_500n, protocolFeeBps: 1_000n },
    healthFactorE18: 980_000_000_000_000_000n,
    lenders: [
      { id: "BALANCER", capacity: 50_000n * E6 },
      { id: "MORPHO", capacity: 20_000n * E6 },
      { id: "AAVE_V3", capacity: 10_000_000n * E6 },
      { id: "SPARK", capacity: 10_000_000n * E6 },
    ],
    pools: [deepWethUsdc],
    debtUnitsPerEth: USDC_PER_ETH,
    gasUnits: 1_200_000n,
    gasPriceWei: 20n * GWEI,
    minNetProfitDebt: 100n * E6,
    ...overrides,
  };
}

describe("sizeEvmFlashloanLiquidation", () => {
  it("deep 5 bps Aave beats a shallow 0 bps Balancer on net profit", () => {
    const r = sizeEvmFlashloanLiquidation(whaleInput());
    assert.equal(r.profitable, true);
    assert.equal(r.closeFactorBps, 5_000n);
    assert.equal(r.maxLiquidatableDebt, 1_000_000n * E6);
    assert.equal(r.plan.lender, "AAVE_V3");
    assert.equal(r.plan.feeBps, 5n);
    const bal = r.candidates.find((c) => c.lender === "BALANCER");
    assert.ok(bal.feasible && bal.borrowAmount <= 50_000n * E6);
    assert.ok(r.plan.netProfitDebt > bal.netProfitDebt, "deep lender nets more");
    // SPARK has the same fee and capacity: the tie goes to the earlier configured lender.
    const spark = r.candidates.find((c) => c.lender === "SPARK");
    assert.equal(spark.netProfitDebt, r.plan.netProfitDebt);
    // Exact accounting identity.
    assert.equal(r.plan.netProfitDebt, r.plan.swapOut - r.plan.borrowAmount - r.plan.flashFee - r.plan.gasCostDebt);
    assert.equal(r.plan.flashFee, (r.plan.borrowAmount * 5n + 9_999n) / 10_000n);
    assert.ok(r.plan.minSwapOut <= r.plan.swapOut);
    assert.equal(r.plan.netProfitWei, (r.plan.netProfitDebt * WAD) / USDC_PER_ETH);
    assert.equal(r.liveBroadcastCapable, false);
    assert.equal(LIVE_BROADCAST_CAPABLE, false);
  });

  it("ties on net profit break to the lower fee, then configured order", () => {
    const r = sizeEvmFlashloanLiquidation(
      whaleInput({
        lenders: [
          { id: "SPARK", capacity: 10_000_000n * E6, feeBps: 0n },
          { id: "MORPHO", capacity: 10_000_000n * E6 },
          { id: "BALANCER", capacity: 10_000_000n * E6 },
        ],
      }),
    );
    assert.equal(r.plan.lender, "SPARK", "equal fee (0) and equal net: earliest configured wins");
    const r2 = sizeEvmFlashloanLiquidation(
      whaleInput({ lenders: [{ id: "AAVE_V3", capacity: 10_000_000n * E6 }, { id: "MORPHO", capacity: 10_000_000n * E6 }] }),
    );
    assert.equal(r2.plan.lender, "MORPHO");
  });

  it("multi-pool split beats a single pool on a whale-size seizure", () => {
    const shallow = { kind: "V2", id: "a", reserveIn: 500n * WAD, reserveOut: 1_500_000n * E6, feeBps: 30n };
    const shallow2 = { ...shallow, id: "b" };
    const single = quoteSplitSwapValidated([shallow], 200n * WAD);
    const split = quoteSplitSwapValidated([shallow, shallow2], 200n * WAD);
    assert.ok(split.amountOut > single.amountOut);
    assert.equal(split.allocations.length, 2);
    assert.equal(split.allocations[0].amountIn + split.allocations[1].amountIn, 200n * WAD);
  });

  it("V3 single-range math is exact and clamps at the price limit", () => {
    // sqrtP = 1 * Q96 (price 1:1), L = 1e24.
    const pool = { kind: "V3", liquidity: 10n ** 24n, sqrtPriceX96: Q96, zeroForOne: true, feePips: 500n };
    const out = poolAmountOut(pool, 10n ** 18n);
    assert.ok(out > 0n && out < 10n ** 18n);
    const limited = { ...pool, sqrtPriceLimitX96: Q96 - Q96 / 1_000_000n };
    assert.ok(poolAmountOut(limited, 10n ** 22n) <= poolAmountOut(limited, 10n ** 21n) + 1n);
    const reverse = { ...pool, zeroForOne: false };
    assert.ok(poolAmountOut(reverse, 10n ** 18n) > 0n);
    assert.throws(() => quoteSplitSwapValidated([{ ...pool, sqrtPriceLimitX96: Q96 + 1n }], 1n), CascadePlannerError);
  });

  it("Aave 3.3 close factor: 100% at HF <= 0.95 or reserve value below $2,000", () => {
    const deep = sizeEvmFlashloanLiquidation(whaleInput({ healthFactorE18: 900_000_000_000_000_000n }));
    assert.equal(deep.closeFactorBps, 10_000n);
    assert.equal(deep.maxLiquidatableDebt, 2_000_000n * E6);
    const small = aaveCloseFactor({
      debt: { unit: E6, price: E8, userDebt: 1_900n * E6 },
      collateral: { unit: WAD, price: 3_000n * E8, userBalance: WAD },
      hf: 990_000_000_000_000_000n,
    });
    assert.equal(small.closeFactorBps, 10_000n);
  });

  it("Aave 3.3 dust rule: never sizes into a MUST_NOT_LEAVE_DUST revert", () => {
    const p = {
      debt: { unit: E6, price: E8, userDebt: 2_500n * E6 },
      collateral: { unit: WAD, price: 3_000n * E8, userBalance: (7n * WAD) / 10n, bonus: 10_500n, protocolFeeBps: 0n },
      hf: 990_000_000_000_000_000n,
    };
    const cf = aaveCloseFactor(p);
    assert.equal(cf.closeFactorBps, 5_000n);
    assert.equal(aaveLiquidationOutcome(p, cf.maxLiquidatableDebt, cf.maxLiquidatableDebt).dustRevert, true);

    const r = sizeEvmFlashloanLiquidation(
      whaleInput({
        debt: { decimals: 6n, priceBase: E8, userDebt: 2_500n * E6 },
        collateral: { decimals: 18n, priceBase: 3_000n * E8, userBalance: (7n * WAD) / 10n, liquidationBonusBps: 10_500n },
        healthFactorE18: 990_000_000_000_000_000n,
        gasUnits: 300_000n,
        gasPriceWei: GWEI / 10n,
        minNetProfitDebt: 1n,
      }),
    );
    assert.equal(r.profitable, true);
    assert.ok(r.plan.debtToCover < 1_250n * E6, "cut below the 50% close amount");
    const out = aaveLiquidationOutcome(p, cf.maxLiquidatableDebt, r.plan.debtToCover);
    assert.equal(out.dustRevert, false);
    const leftColl = (((7n * WAD) / 10n - out.collateralToLiquidator) * 3_000n * E8) / WAD;
    assert.ok(leftColl >= AAVE_MIN_LEFTOVER_BASE);
  });

  it("refuses floats, unknown lenders and healthy positions", () => {
    assert.throws(() => sizeEvmFlashloanLiquidation(whaleInput({ gasUnits: 1_200_000 })), /INVALID_BIGINT/);
    assert.throws(() => sizeEvmFlashloanLiquidation(whaleInput({ lenders: [{ id: "DYDX", capacity: 1n }] })), /UNKNOWN_LENDER/);
    assert.throws(() => sizeEvmFlashloanLiquidation(whaleInput({ healthFactorE18: WAD })), /NOT_LIQUIDATABLE/);
  });

  it("reports BELOW_MIN_NET_PROFIT instead of a plan when nothing clears the floor", () => {
    const r = sizeEvmFlashloanLiquidation(whaleInput({ minNetProfitDebt: 10n ** 30n }));
    assert.equal(r.profitable, false);
    assert.equal(r.reason, "BELOW_MIN_NET_PROFIT");
    assert.equal(r.plan, null);
  });
});

function cometInput(overrides = {}) {
  return {
    comet: {
      address: "0xc3d688B66703497DAA19211EEdff47f25384cdc3",
      basePrice: E8,
      baseScale: E6,
      storeFrontPriceFactor: WAD / 2n,
      reserves: 5_000_000n * E6,
      targetReserves: 20_000_000n * E6,
      assets: [
        {
          asset: "WETH",
          price: 3_000n * E8,
          scale: WAD,
          liquidationFactor: 930_000_000_000_000_000n,
          collateralReserves: 0n,
          pools: [deepWethUsdc],
        },
      ],
    },
    borrowers: [
      { account: "0xA1", isLiquidatable: true, debtBase: 28_000n * E6, collateral: { WETH: 10n * WAD } },
      { account: "0xB2", isLiquidatable: false, debtBase: 1n * E6, collateral: { WETH: WAD } },
    ],
    lenders: [
      { id: "AAVE_V3", capacity: 10_000_000n * E6 },
      { id: "BALANCER", capacity: 1_000_000n * E6 },
    ],
    absorber: "0xKEEPER",
    executor: "0xEXEC",
    baseUnitsPerEth: USDC_PER_ETH,
    gasPriceWei: 10n * GWEI,
    minNetProfitBase: 50n * E6,
    ...overrides,
  };
}

describe("planCompoundV3AtomicAbsorbBuy", () => {
  it("plans absorb -> flash -> buyCollateral -> swap -> repay -> sweep in one tx", () => {
    const r = planCompoundV3AtomicAbsorbBuy(cometInput());
    assert.equal(r.profitable, true, r.reason);
    assert.deepEqual(
      r.plan.steps.map((s) => s.op),
      ["ABSORB", "FLASH_BORROW", "BUY_COLLATERAL", "SWAP", "REPAY_FLASH", "SWEEP"],
    );
    assert.deepEqual(r.plan.accounts, ["0xA1"]);
    assert.deepEqual(r.skipped, [{ account: "0xB2", reason: "NOT_LIQUIDATABLE" }]);
    assert.equal(r.plan.lender, "BALANCER", "0 bps lender with enough capacity wins");
    const buy = r.plan.steps[2];
    assert.equal(buy.recipient, "0xEXEC");
    assert.ok(buy.minAmount <= 10n * WAD, "never buys more than the absorbed collateral");
    // Discounted price $2,895 -> quote for the chosen base amount.
    assert.equal(buy.minAmount, (E8 * buy.baseAmount * WAD) / (2_895n * E8) / E6);
    assert.ok(r.plan.netProfitBase >= 50n * E6);
    assert.equal(r.plan.netProfitBase, r.plan.swapOut - r.plan.borrowAmount - r.plan.flashFee - r.plan.gasCostBase);
    assert.equal(r.plan.steps[4].amount, r.plan.borrowAmount + r.plan.flashFee);
    assert.ok(r.plan.netProfitWei > 0n);
  });

  it("refuses when reserves are at or above target (buyCollateral NotForSale)", () => {
    const input = cometInput();
    input.comet.reserves = 30_000_000n * E6;
    const r = planCompoundV3AtomicAbsorbBuy(input);
    assert.equal(r.profitable, false);
    assert.equal(r.reason, "NOT_FOR_SALE");
  });

  it("refuses when no account is liquidatable", () => {
    const r = planCompoundV3AtomicAbsorbBuy(cometInput({ borrowers: [{ account: "0xB2", isLiquidatable: false, debtBase: 1n, collateral: {} }] }));
    assert.equal(r.reason, "NO_LIQUIDATABLE_ACCOUNTS");
  });
});

const NOW = 1_800_000_000n;
// Deep WETH -> DAI pool at 3,000.
const wethDai = { kind: "V2", id: "weth-dai", reserveIn: 50_000n * WAD, reserveOut: 150_000_000n * WAD, feeBps: 30n };

function skyInput(overrides = {}) {
  return {
    auction: {
      id: 7n,
      top: 3_300n * RAY,
      tic: NOW,
      lot: 10n * WAD,
      tab: 25_000n * WAD * RAY,
      chost: 5_000n * WAD * RAY,
      tail: 7_200n,
      cusp: (4n * RAY) / 10n,
    },
    calc: { kind: "LinearDecrease", tau: 3_600n },
    pools: [wethDai],
    lenders: [{ id: "MORPHO", capacity: 1_000_000n * WAD }, { id: "SPARK", capacity: 1_000_000n * WAD }],
    nowTs: NOW,
    currentBlock: 20_000_000n,
    blockTimeSecs: 12n,
    gasCostWad: 20n * WAD,
    minNetProfitWad: 100n * WAD,
    daiUnitsPerEth: 3_000n * WAD,
    ...overrides,
  };
}

describe("planSkyDutchAuctionSnipe", () => {
  it("finds the earliest profitable block t* and never fires early", () => {
    const r = planSkyDutchAuctionSnipe(skyInput());
    assert.equal(r.ready, true);
    assert.equal(r.readyNow, false);
    assert.ok(r.waitBlocks > 0n);
    assert.equal(r.targetBlock, 20_000_000n + r.waitBlocks);
    assert.equal(r.waitSeconds, r.waitBlocks * 12n);
    assert.ok(r.plan.expectedNetProfitWad >= 100n * WAD);
    assert.equal(r.plan.lender, "MORPHO");
    assert.equal(r.plan.expectedNetProfitWei, (r.plan.expectedNetProfitWad * WAD) / (3_000n * WAD));
    // Rough analytic check: price must fall below ~2,976.7 DAI -> about 352 s.
    assert.ok(r.waitSeconds >= 336n && r.waitSeconds <= 372n, `waitSeconds=${r.waitSeconds}`);

    // One block earlier is not profitable enough.
    const earlier = planSkyDutchAuctionSnipe(skyInput({ nowTs: NOW + r.waitSeconds - 12n, currentBlock: 20_000_000n + r.waitBlocks - 1n }));
    assert.equal(earlier.readyNow, false);
    // At t* it is ready now.
    const atT = planSkyDutchAuctionSnipe(skyInput({ nowTs: NOW + r.waitSeconds, currentBlock: r.targetBlock }));
    assert.equal(atT.readyNow, true);
    assert.equal(atT.waitSeconds, 0n);
  });

  it("StairstepExponentialDecrease uses exact rpow", () => {
    const cut = (99n * RAY) / 100n;
    assert.equal(rpow(cut, 0n, RAY), RAY);
    assert.equal(rpow(cut, 2n, RAY), (9801n * RAY) / 10_000n);
    assert.equal(clipperPrice({ kind: "StairstepExponentialDecrease", cut, step: 90n }, 1_000n * RAY, 179n), 990n * RAY);
    const r = planSkyDutchAuctionSnipe(skyInput({ calc: { kind: "StairstepExponentialDecrease", cut, step: 90n } }));
    assert.equal(r.ready, true);
    assert.equal(r.waitSeconds % 90n < 12n, true, "fires in the first block of a profitable step");
  });

  it("mirrors Clipper take: tab cap and chost partial-purchase rule", () => {
    const auction = { lot: 10n * WAD, tab: 25_000n * WAD * RAY, chost: 5_000n * WAD * RAY };
    const capped = clipperTake(auction, 10n * WAD, 3_000n * RAY);
    assert.equal(capped.owe, auction.tab);
    assert.equal(capped.slice, auction.tab / (3_000n * RAY));
    const partial = clipperTake(auction, 7n * WAD, 3_000n * RAY); // owe 21,000 leaves 4,000 < chost
    assert.equal(partial.owe, 20_000n * WAD * RAY);
    assert.equal(clipperTake({ ...auction, tab: 4_000n * WAD * RAY }, WAD, 3_000n * RAY), null);
  });

  it("reports NEEDS_REDO and NEVER_PROFITABLE_BEFORE_REDO", () => {
    assert.equal(planSkyDutchAuctionSnipe(skyInput({ nowTs: NOW + 7_201n })).reason, "NEEDS_REDO");
    const r = planSkyDutchAuctionSnipe(skyInput({ minNetProfitWad: 10n ** 40n }));
    assert.equal(r.reason, "NEVER_PROFITABLE_BEFORE_REDO");
  });
});

describe("packCascadeBatch", () => {
  const cands = [
    { id: "a", netProfitWei: 9n * 10n ** 16n, gasUnits: 1_000_000n },
    { id: "b", netProfitWei: 5n * 10n ** 16n, gasUnits: 200_000n },
    { id: "c", netProfitWei: 4n * 10n ** 16n, gasUnits: 200_000n, conflictKey: "b" },
    { id: "d", netProfitWei: 3n * 10n ** 16n, gasUnits: 300_000n },
    { id: "e", netProfitWei: -1n, gasUnits: 100_000n },
  ];
  it("ranks by profit per gas, respects gas, count and conflicts, assigns nonces", () => {
    const r = packCascadeBatch({ candidates: cands, maxBatchGas: 1_200_000n, maxBatchCount: 3n, baseNonce: 41n });
    assert.deepEqual(r.entries.map((e) => e.id), ["b", "d"]);
    assert.deepEqual(r.entries.map((e) => e.nonce), [41n, 42n]);
    assert.equal(r.totalGasUnits, 500_000n);
    const reasons = Object.fromEntries(r.skipped.map((s) => [s.id, s.reason]));
    assert.equal(reasons.c, "CONFLICT_KEY");
    assert.equal(reasons.a, "BATCH_GAS_FULL");
    assert.equal(reasons.e, "NON_POSITIVE_PROFIT");
  });
  it("BATCH_STEPS mode charges overhead and indexes steps", () => {
    const r = packCascadeBatch({ candidates: cands, maxBatchGas: 2_000_000n, maxBatchCount: 2n, mode: "BATCH_STEPS" });
    assert.deepEqual(r.entries.map((e) => e.stepIndex), [0, 1]);
    assert.equal(r.totalGasUnits, 30_000n + 200_000n + 300_000n);
  });
});

describe("computeKeeperPriorityBid", () => {
  it("bids a profit share well above 2 gwei while holding the 0.05 ETH cap and the profit floor", () => {
    const r = computeKeeperPriorityBid({
      netProfitWei: 5n * 10n ** 17n,
      gasUnits: 500_000n,
      baseFeeWei: 30n * GWEI,
      bidShareBps: 5_000n,
      minNetProfitWei: 10n ** 16n,
    });
    assert.equal(r.shouldSend, true);
    assert.ok(r.maxPriorityFeePerGasWei > 2n * GWEI);
    assert.ok(r.worstCaseTxCostWei <= DEFAULT_MAX_TX_COST_CAP_WEI);
    assert.equal(r.priorityBidWei, DEFAULT_MAX_TX_COST_CAP_WEI - r.baseGasCostWei - ((DEFAULT_MAX_TX_COST_CAP_WEI - r.baseGasCostWei) % 500_000n));
    assert.ok(r.netAfterBidWei >= 10n ** 16n);
  });
  it("the profit floor binds the bid on thin edges", () => {
    const r = computeKeeperPriorityBid({
      netProfitWei: 2n * 10n ** 15n,
      gasUnits: 200_000n,
      baseFeeWei: 5n * GWEI,
      bidShareBps: 9_000n,
      minNetProfitWei: 15n * 10n ** 14n,
    });
    assert.equal(r.shouldSend, true);
    assert.ok(r.netAfterBidWei >= 15n * 10n ** 14n);
    assert.ok(r.priorityBidWei <= 5n * 10n ** 14n);
  });
  it("refuses below floor, over cap and with an exhausted revert budget", () => {
    const base = { gasUnits: 500_000n, baseFeeWei: 30n * GWEI, bidShareBps: 5_000n, minNetProfitWei: 10n ** 16n };
    assert.equal(computeKeeperPriorityBid({ ...base, netProfitWei: 10n ** 15n }).reason, "BELOW_MIN_NET_PROFIT");
    assert.equal(computeKeeperPriorityBid({ ...base, netProfitWei: WAD, baseFeeWei: 200n * GWEI }).reason, "BASE_GAS_EXCEEDS_TX_COST_CAP");
    assert.equal(computeKeeperPriorityBid({ ...base, netProfitWei: WAD, revertBudgetRemainingWei: 10n ** 15n }).reason, "REVERT_BUDGET_EXHAUSTED");
    assert.throws(() => computeKeeperPriorityBid({ ...base, netProfitWei: WAD, maxTxCostCapWei: WAD }), /BIGINT_ABOVE_MAX/);
  });
});

// -----------------------------------------------------------------------------
// SPEED-8
// -----------------------------------------------------------------------------

const goodAddon = (overrides = {}) => ({
  nativeLoaded: true,
  fleet_kernels_contract: () => FLEET_KERNELS_CONTRACT,
  mc_erc4626_pendle_quote: (i) => mcErc4626PendleQuoteTwin(i),
  mc_pga_nash_tip_wei: (...a) => mcPgaNashTipWeiTwin(...a),
  ...overrides,
});
const E18 = WAD;

describe("SPEED-8 armed native loading", () => {
  after(async () => {
    clearKeeperArmedDemotionLatch();
    await loadNativeKeeperKernels({ env: { KEEPER_LIVE_ARMED: "0" }, force: true });
  });

  it("armed flag parsing is strict", () => {
    assert.equal(parseKeeperArmedFlag({}), false);
    assert.equal(parseKeeperArmedFlag({ KEEPER_LIVE_ARMED: "0" }), false);
    assert.equal(parseKeeperArmedFlag({ KEEPER_LIVE_ARMED: "1" }), true);
    for (const bad of ["yes", "true", " 1", "2", "01"]) {
      assert.throws(() => parseKeeperArmedFlag({ KEEPER_LIVE_ARMED: bad }), /ARMED_FLAG_MALFORMED/);
    }
  });

  it("armed without the opt-in still refuses; malformed armed flags are refused", async () => {
    await assert.rejects(() => loadNativeKeeperKernels({ env: { KEEPER_LIVE_ARMED: "1" }, force: true }), /LIVE_ARMED_REFUSED/);
    await assert.rejects(
      () => loadNativeKeeperKernels({ env: { KEEPER_LIVE_ARMED: "on" }, armedNativeLoad: true, force: true }),
      /ARMED_FLAG_MALFORMED/,
    );
  });

  it("armed native loads only after contract + parity + golden vectors pass", async () => {
    clearKeeperArmedDemotionLatch();
    const s = await loadNativeKeeperKernels({
      env: { KEEPER_LIVE_ARMED: "1" },
      armedNativeLoad: true,
      importFn: async () => goodAddon(),
      force: true,
    });
    assert.equal(s.activeEngine, "native_rust_napi");
    assert.equal(s.armedMode, true);
    assert.equal(s.goldenVerified, true);
    assert.equal(s.crossCheck, true);
    assert.equal(s.crossCheckEvery, ARMED_DEFAULT_CROSS_CHECK_EVERY);
    assert.equal(s.liveBroadcastCapable, false);
    const q = solveKeeperPgaNashTipWei(E18, E18 / 100n, 3n, 10_000n, 9_000n);
    assert.equal(q.engine, "rust_napi");
    assert.equal(q.tip_wei, KEEPER_GOLDEN_VECTORS.pga[0].expect.tip_wei);

    // A native that only diverges on a golden-only vector fails startup.
    const golden4 = KEEPER_GOLDEN_VECTORS.pga[3].args[0];
    const bad = await loadNativeKeeperKernels({
      env: { KEEPER_LIVE_ARMED: "1" },
      armedNativeLoad: true,
      importFn: async () =>
        goodAddon({ mc_pga_nash_tip_wei: (...a) => (a[0] === golden4 ? { ...mcPgaNashTipWeiTwin(...a), tip_wei: 1n } : mcPgaNashTipWeiTwin(...a)) }),
      force: true,
    });
    assert.equal(bad.activeEngine, "js_twin");
    assert.equal(bad.reason, "NAPI_PARITY_MISMATCH");

    const stale = await loadNativeKeeperKernels({
      env: { KEEPER_LIVE_ARMED: "1" },
      armedNativeLoad: true,
      importFn: async () => goodAddon({ fleet_kernels_contract: () => "fleet_kernels/0" }),
      force: true,
    });
    assert.equal(stale.activeEngine, "js_twin");
  });

  it("a runtime mismatch demotes permanently while armed (latched across forced reloads)", async () => {
    clearKeeperArmedDemotionLatch();
    await loadNativeKeeperKernels({
      env: { KEEPER_LIVE_ARMED: "1" },
      armedNativeLoad: true,
      crossCheckEvery: 1,
      importFn: async () =>
        goodAddon({ mc_pga_nash_tip_wei: (...a) => (a[0] === 4_242n ? { ...mcPgaNashTipWeiTwin(...a), tip_wei: 0n } : mcPgaNashTipWeiTwin(...a)) }),
      force: true,
    });
    assert.equal(nativeKeeperKernelsStatus().activeEngine, "native_rust_napi");
    const r = solveKeeperPgaNashTipWei(4_242n, 0n, 1n, 10_000n, 9_000n);
    assert.equal(r.engine, "js_twin");
    assert.equal(r.parityMismatch, true);
    assert.equal(r.tip_wei, mcPgaNashTipWeiTwin(4_242n, 0n, 1n, 10_000n, 9_000n).tip_wei);
    const s = nativeKeeperKernelsStatus();
    assert.equal(s.activeEngine, "js_twin");
    assert.equal(s.demoted, true);
    assert.equal(s.demotionReason, "NAPI_RUNTIME_MISMATCH");
    assert.equal(solveKeeperPgaNashTipWei(E18, 0n, 1n, 10_000n, 9_000n).engine, "js_twin");

    const again = await loadNativeKeeperKernels({
      env: { KEEPER_LIVE_ARMED: "1" },
      armedNativeLoad: true,
      importFn: async () => goodAddon(),
      force: true,
    });
    assert.equal(again.activeEngine, "js_twin");
    assert.equal(again.reason, "NAPI_DEMOTED_LATCHED");
  });

  it(`${NATIVE_ERROR_DEMOTE_LIMIT} native errors demote to the JS twin; unshared native refusals demote too`, async () => {
    clearKeeperArmedDemotionLatch();
    await loadNativeKeeperKernels({
      env: { KEEPER_LIVE_ARMED: "0" },
      importFn: async () =>
        goodAddon({
          mc_erc4626_pendle_quote: (i) => {
            if (i.total_assets === 13n) throw new Error("ffi crash");
            return mcErc4626PendleQuoteTwin(i);
          },
        }),
      force: true,
    });
    const vin = { total_assets: 13n, total_supply: 13n, assets_in: 1n, shares_in: 1n };
    for (let k = 0; k < NATIVE_ERROR_DEMOTE_LIMIT; k += 1) {
      assert.equal(nativeKeeperKernelsStatus().activeEngine, "native_rust_napi");
      assert.equal(quoteKeeperVaultErc4626(vin).engine, "js_twin");
    }
    assert.equal(nativeKeeperKernelsStatus().activeEngine, "js_twin");
    assert.equal(nativeKeeperKernelsStatus().demotionReason, "NAPI_NATIVE_ERRORS");

    await loadNativeKeeperKernels({
      env: { KEEPER_LIVE_ARMED: "0" },
      importFn: async () =>
        goodAddon({
          mc_pga_nash_tip_wei: (...a) => {
            if (a[0] === 77n) throw new RangeError("bogus native refusal");
            return mcPgaNashTipWeiTwin(...a);
          },
        }),
      force: true,
    });
    const r = solveKeeperPgaNashTipWei(77n, 0n, 1n, 10_000n, 9_000n);
    assert.equal(r.engine, "js_twin");
    assert.equal(nativeKeeperKernelsStatus().demotionReason, "NAPI_RUNTIME_MISMATCH");
    // Shared refusals still throw (twin refuses too).
    assert.throws(() => solveKeeperPgaNashTipWei(E18, 0n, 1n, 10_001n, 5_000n), RangeError);
  });
});
