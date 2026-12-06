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

// -----------------------------------------------------------------------------
// PR #702 review round 1: regression + seeded round-trip fuzz for all 10 findings
// -----------------------------------------------------------------------------

/** Deterministic 64-bit LCG returning BigInts in [0, n). */
function rng(seed) {
  let s = BigInt(seed);
  return (n) => {
    s = (s * 6364136223846793005n + 1442695040888963407n) & ((1n << 64n) - 1n);
    return (s >> 11n) % n;
  };
}

function aaveParams(input) {
  return {
    debt: { unit: 10n ** input.debt.decimals, price: input.debt.priceBase, userDebt: input.debt.userDebt },
    collateral: {
      unit: 10n ** input.collateral.decimals,
      price: input.collateral.priceBase,
      userBalance: input.collateral.userBalance,
      bonus: input.collateral.liquidationBonusBps,
      protocolFeeBps: input.collateral.protocolFeeBps ?? 0n,
    },
    hf: input.healthFactorE18,
  };
}

describe("review P0-1: Aave debtToCover round-trips on-chain (no MUST_NOT_LEAVE_DUST)", () => {
  it("fuzz: replaying plan.debtToCover reproduces the outcome; capped plans emit the requested amount", () => {
    const r = rng(702_001);
    let profitableCases = 0;
    let cappedCases = 0;
    let oldBugCases = 0;
    for (let n = 0; n < 160; n += 1) {
      const userDebt = (1_000n + r(200_000n)) * E6;
      const collPrice = (2_000n + r(2_000n)) * E8;
      const debtValueE8 = (userDebt * E8) / E6;
      const collValueE8 = (debtValueE8 * (90n + r(40n))) / 100n;
      const input = whaleInput({
        debt: { decimals: 6n, priceBase: E8, userDebt },
        collateral: {
          decimals: 18n,
          priceBase: collPrice,
          userBalance: (collValueE8 * WAD) / collPrice + r(WAD),
          liquidationBonusBps: 10_300n + r(800n),
          protocolFeeBps: r(2_000n),
        },
        healthFactorE18: 500_000_000_000_000_000n + r(499_000_000_000_000_000n),
        lenders: [{ id: "MORPHO", capacity: 10n ** 15n }],
        pools: [{ kind: "V2", id: "deep", reserveIn: 100_000n * WAD, reserveOut: (100_000n * collPrice * E6) / E8, feeBps: 5n }],
        gasUnits: 500_000n,
        gasPriceWei: GWEI / 100n,
        minNetProfitDebt: 1n,
        grid: 8n,
        splitChunks: 4n,
      });
      const res = sizeEvmFlashloanLiquidation(input);
      if (!res.profitable) continue;
      profitableCases += 1;
      const p = aaveParams(input);
      const replay = aaveLiquidationOutcome(p, res.maxLiquidatableDebt, res.plan.debtToCover);
      assert.equal(replay.dustRevert, false, `case ${n}`);
      assert.equal(replay.debtToCover, res.plan.borrowAmount, `case ${n}`);
      assert.equal(replay.collateralToLiquidator, res.plan.collateralSeized, `case ${n}`);
      assert.ok(res.plan.borrowAmount <= res.plan.debtToCover);
      if (res.plan.debtToCover > res.plan.borrowAmount) {
        cappedCases += 1;
        if (aaveLiquidationOutcome(p, res.maxLiquidatableDebt, res.plan.borrowAmount).dustRevert) oldBugCases += 1;
      }
    }
    assert.ok(profitableCases >= 40, `profitableCases=${profitableCases}`);
    assert.ok(cappedCases >= 1, `cappedCases=${cappedCases}`);
    assert.ok(oldBugCases >= 1, `the old emission (borrowAmount) would revert in ${oldBugCases} cases`);
  });
});

describe("review P0-2: Sky takeAmt reproduces the planned take on Clipper", () => {
  it("default auction (tab % price != 0) round-trips exactly", () => {
    const input = skyInput();
    const res = planSkyDutchAuctionSnipe(input);
    const tk = clipperTake(input.auction, res.plan.takeAmt, res.plan.priceRay);
    assert.deepEqual(tk, { slice: res.plan.optimalLot, owe: res.plan.oweRad, oweWad: res.plan.repayWad });
  });

  it("fuzz: clipperTake(auction, takeAmt, priceRay) matches optimalLot / oweRad / repayWad", () => {
    const r = rng(702_002);
    let ready = 0;
    for (let n = 0; n < 40; n += 1) {
      const lot = (1n + r(20n)) * WAD + r(WAD);
      const tab = (1_000n + r(60_000n)) * WAD * RAY + r(RAY * WAD);
      const input = skyInput({
        auction: {
          id: BigInt(n),
          top: (3_000n + r(1_000n)) * RAY + r(RAY),
          tic: NOW,
          lot,
          tab,
          chost: r(3n) === 0n ? 0n : (r(10_000n) * WAD + r(WAD)) * RAY,
          tail: 7_200n,
          cusp: (4n * RAY) / 10n,
        },
        calc: r(2n) === 0n ? { kind: "LinearDecrease", tau: 3_600n + r(3_600n) } : { kind: "StairstepExponentialDecrease", cut: (99n * RAY) / 100n, step: 60n + r(60n) },
        lenders: [{ id: "MORPHO", capacity: 10n ** 9n * WAD }],
        gasCostWad: WAD,
        minNetProfitWad: WAD,
        grid: 8n,
        splitChunks: 4n,
      });
      const res = planSkyDutchAuctionSnipe(input);
      if (!res.ready) continue;
      ready += 1;
      const tk = clipperTake(input.auction, res.plan.takeAmt, res.plan.priceRay);
      assert.deepEqual(tk, { slice: res.plan.optimalLot, owe: res.plan.oweRad, oweWad: res.plan.repayWad }, `case ${n}`);
      assert.ok(res.plan.takeAmt <= input.auction.lot);
    }
    assert.ok(ready >= 10, `ready=${ready}`);
  });
});

function twoAssetComet(reservesAfterTarget) {
  const input = cometInput();
  input.comet.assets.push({
    asset: "WBTC",
    price: 60_000n * E8,
    scale: E8,
    liquidationFactor: 900_000_000_000_000_000n,
    collateralReserves: 0n,
    pools: [{ kind: "V2", id: "wbtc-usdc", reserveIn: 2_000n * E8, reserveOut: 120_000_000n * E6, feeBps: 30n }],
  });
  input.borrowers = [{ account: "0xA1", isLiquidatable: true, debtBase: 60_000n * E6, collateral: { WETH: 10n * WAD, WBTC: E8 / 2n } }];
  // reservesAfter = reserves - max(debt, deltaBalance) = reserves - 60,000 USDC.
  input.comet.reserves = input.comet.targetReserves + reservesAfterTarget + 60_000n * E6;
  return input;
}

describe("review P0-3: Comet multi-asset buys track reserves between legs", () => {
  it("drops the second buyCollateral once the first pushes reserves to target", () => {
    const input = twoAssetComet(-500n * E6);
    const r = planCompoundV3AtomicAbsorbBuy(input);
    assert.equal(r.profitable, true, r.reason);
    assert.equal(r.plan.legs.length, 1);
    assert.deepEqual(r.plan.droppedLegs.map((d) => d.reason), ["NOT_FOR_SALE"]);
    assert.equal(r.plan.steps.filter((s) => s.op === "BUY_COLLATERAL").length, 1);
    assert.equal(r.plan.legs[0].reservesBefore, input.comet.targetReserves - 500n * E6);
    assert.ok(r.plan.reservesAfterBuys >= input.comet.targetReserves);
    // The kept leg is the more profitable stand-alone leg (WBTC: 5% discount vs 3.5%).
    assert.equal(r.plan.legs[0].asset, "WBTC");
  });

  it("buys both legs when reserves stay below target, each check sees the running reserves", () => {
    const input = twoAssetComet(-10_000_000n * E6);
    const r = planCompoundV3AtomicAbsorbBuy(input);
    assert.equal(r.plan.legs.length, 2);
    let running = r.reservesAfter;
    for (const leg of r.plan.legs) {
      assert.equal(leg.reservesBefore, running);
      assert.ok(leg.reservesBefore < input.comet.targetReserves);
      running += leg.baseAmount;
    }
    assert.equal(r.plan.reservesAfterBuys, running);
  });

  it("fuzz: no leg ever starts at or above target reserves", () => {
    const g = rng(702_003);
    for (let n = 0; n < 25; n += 1) {
      const input = twoAssetComet(-(g(40_000n) * E6));
      const res = planCompoundV3AtomicAbsorbBuy({ ...input, grid: 8n, splitChunks: 4n });
      if (!res.profitable) continue;
      let running = res.reservesAfter;
      for (const leg of res.plan.legs) {
        assert.equal(leg.reservesBefore, running);
        assert.ok(running < input.comet.targetReserves, `case ${n}`);
        running += leg.baseAmount;
      }
    }
  });
});

describe("review P1-4: armed load without force never reuses a disarmed cache", () => {
  after(async () => {
    clearKeeperArmedDemotionLatch();
    await loadNativeKeeperKernels({ env: { KEEPER_LIVE_ARMED: "0" }, force: true });
  });

  it("disarmed -> armed (no force) applies armed mode, cross-check and the latch", async () => {
    clearKeeperArmedDemotionLatch();
    await loadNativeKeeperKernels({ env: { KEEPER_LIVE_ARMED: "0" }, importFn: async () => goodAddon(), force: true });
    assert.equal(nativeKeeperKernelsStatus().armedMode, false);

    const armed = await loadNativeKeeperKernels({
      env: { KEEPER_LIVE_ARMED: "1" },
      armedNativeLoad: true,
      crossCheckEvery: 1,
      importFn: async () =>
        goodAddon({ mc_pga_nash_tip_wei: (...a) => (a[0] === 9_999n ? { ...mcPgaNashTipWeiTwin(...a), tip_wei: 0n } : mcPgaNashTipWeiTwin(...a)) }),
    });
    assert.equal(armed.armedMode, true);
    assert.equal(armed.crossCheck, true);
    assert.equal(armed.activeEngine, "native_rust_napi");

    // Same armed call again without force is a cache hit (no reload churn).
    const cached = await loadNativeKeeperKernels({ env: { KEEPER_LIVE_ARMED: "1" }, armedNativeLoad: true, importFn: async () => goodAddon() });
    assert.equal(cached.activeEngine, "native_rust_napi");

    solveKeeperPgaNashTipWei(9_999n, 0n, 1n, 10_000n, 9_000n);
    assert.equal(nativeKeeperKernelsStatus().demotionReason, "NAPI_RUNTIME_MISMATCH");

    // Armed -> disarmed (no force) reloads into disarmed mode ...
    const dis = await loadNativeKeeperKernels({ env: { KEEPER_LIVE_ARMED: "0" }, importFn: async () => goodAddon() });
    assert.equal(dis.armedMode, false);
    // ... and the next armed load (no force) still honours the latch.
    const again = await loadNativeKeeperKernels({ env: { KEEPER_LIVE_ARMED: "1" }, armedNativeLoad: true, importFn: async () => goodAddon() });
    assert.equal(again.armedMode, true);
    assert.equal(again.reason, "NAPI_DEMOTED_LATCHED");
    assert.equal(again.activeEngine, "js_twin");
  });
});

describe("review P1-5: Sky search is bounded by each lender's capacity", () => {
  it("a small-capacity lender still finds a profitable take before the auction resets", () => {
    const cap = 500n * WAD;
    const input = skyInput({ lenders: [{ id: "MORPHO", capacity: cap }], gasCostWad: WAD / 10n, minNetProfitWad: WAD });
    const res = planSkyDutchAuctionSnipe(input);
    assert.equal(res.ready, true, res.reason);
    assert.ok(res.plan.repayWad <= cap);
    assert.ok(res.plan.optimalLot > 0n && res.plan.optimalLot < (10n * WAD) / 32n, "below the old lot/32 grid step");
    const tk = clipperTake(input.auction, res.plan.takeAmt, res.plan.priceRay);
    assert.equal(tk.oweWad, res.plan.repayWad);
    // Large capacity is never later than small capacity.
    const big = planSkyDutchAuctionSnipe(skyInput({ gasCostWad: WAD / 10n, minNetProfitWad: WAD }));
    assert.ok(big.waitBlocks <= res.waitBlocks);
  });
});

describe("review P1-6: split swap is never worse than the best single pool", () => {
  it("fuzz over V2 / V3 pools and tiny amounts", () => {
    const r = rng(702_006);
    let singleChosen = 0;
    for (let n = 0; n < 300; n += 1) {
      const pools = [];
      const count = 1n + r(4n);
      for (let k = 0n; k < count; k += 1n) {
        if (r(2n) === 0n) {
          pools.push({ kind: "V2", reserveIn: 1n + r(10n ** (1n + r(20n))), reserveOut: 1n + r(10n ** (1n + r(20n))), feeBps: r(500n) });
        } else {
          const zeroForOne = r(2n) === 0n;
          pools.push({ kind: "V3", liquidity: 1n + r(10n ** (1n + r(24n))), sqrtPriceX96: Q96 / 4n + r(Q96 * 4n), zeroForOne, feePips: r(30_000n) });
        }
      }
      const amountIn = r(10n ** (1n + r(22n)));
      const split = quoteSplitSwapValidated(pools, amountIn, { chunks: 1n + r(64n) });
      const bestSingle = pools.reduce((m, p) => {
        const o = poolAmountOut({ sqrtPriceLimitX96: null, ...p }, amountIn);
        return o > m ? o : m;
      }, 0n);
      assert.ok(split.amountOut >= bestSingle, `case ${n}: split ${split.amountOut} < single ${bestSingle}`);
      const allocated = split.allocations.reduce((s, a) => s + a.amountIn, 0n);
      if (amountIn > 0n) assert.equal(allocated, amountIn, `case ${n}`);
      if (split.allocations.length === 1 && pools.length > 1) singleChosen += 1;
    }
    assert.ok(singleChosen > 0);
  });
});

describe("review P1-7: deep 0 bps lender dominates a shallow 5 bps lender on tiny optima", () => {
  it("finds an optimum far below xmax / 8192", () => {
    const res = sizeEvmFlashloanLiquidation(
      whaleInput({
        debt: { decimals: 6n, priceBase: E8, userDebt: 100_000_000n * E6 },
        collateral: { decimals: 18n, priceBase: 3_000n * E8, userBalance: 40_000n * WAD, liquidationBonusBps: 10_500n },
        healthFactorE18: 900_000_000_000_000_000n,
        lenders: [
          { id: "AAVE_V3", capacity: 2_000n * E6 },
          { id: "MORPHO", capacity: 10n ** 9n * E6 },
        ],
        pools: [{ kind: "V2", id: "shallow", reserveIn: 10n * WAD, reserveOut: 30_000n * E6, feeBps: 30n }],
        gasUnits: 100_000n,
        gasPriceWei: GWEI / 1_000n,
        minNetProfitDebt: 1n,
      }),
    );
    assert.equal(res.profitable, true, res.reason);
    assert.equal(res.plan.lender, "MORPHO");
    const shallow = res.candidates.find((c) => c.lender === "AAVE_V3");
    assert.ok(res.plan.netProfitDebt >= shallow.netProfitDebt);
    assert.ok(res.plan.borrowAmount < res.maxLiquidatableDebt / 8_192n);
  });

  it("fuzz: a 0 bps lender with >= capacity never nets less than a 5 bps lender", () => {
    const r = rng(702_007);
    for (let n = 0; n < 40; n += 1) {
      const cap = (1n + r(5_000_000n)) * E6;
      const res = sizeEvmFlashloanLiquidation(
        whaleInput({
          healthFactorE18: 800_000_000_000_000_000n + r(190_000_000_000_000_000n),
          lenders: [
            { id: "AAVE_V3", capacity: cap },
            { id: "BALANCER", capacity: cap + r(10n ** 13n) },
          ],
          pools: [{ kind: "V2", id: "p", reserveIn: (1n + r(5_000n)) * WAD, reserveOut: (1n + r(15_000_000n)) * E6, feeBps: 30n }],
          minNetProfitDebt: 1n,
          grid: 8n,
          splitChunks: 4n,
        }),
      );
      const a = res.candidates.find((c) => c.lender === "AAVE_V3");
      const b = res.candidates.find((c) => c.lender === "BALANCER");
      if (a.feasible) assert.ok(b.feasible && b.netProfitDebt >= a.netProfitDebt, `case ${n}`);
    }
  });
});

describe("review P2-8: profit must also clear minNetProfitWei", () => {
  it("token-unit profit that truncates to 0 wei is not profitable (Aave, Comet, Sky)", () => {
    const huge = 10n ** 50n;
    const a = sizeEvmFlashloanLiquidation(whaleInput({ debtUnitsPerEth: huge, gasPriceWei: 0n }));
    assert.equal(a.profitable, false);
    assert.equal(a.reason, "BELOW_MIN_NET_PROFIT");
    assert.ok(a.candidates.find((c) => c.lender === "AAVE_V3").netProfitDebt > 0n);

    const c = planCompoundV3AtomicAbsorbBuy(cometInput({ baseUnitsPerEth: huge, gasPriceWei: 0n }));
    assert.equal(c.profitable, false);
    assert.equal(c.reason, "BELOW_MIN_NET_PROFIT");

    const s = planSkyDutchAuctionSnipe(skyInput({ daiUnitsPerEth: huge }));
    assert.equal(s.ready, false);
    assert.equal(s.reason, "NEVER_PROFITABLE_BEFORE_REDO");

    const ok = sizeEvmFlashloanLiquidation(whaleInput());
    assert.ok(ok.plan.netProfitWei >= 1n);
  });
});

describe("review P2-9: cusp == 0 with tau <= tail", () => {
  it("treats a zero price as terminal and still finds t*", () => {
    const input = skyInput();
    input.auction.cusp = 0n;
    const res = planSkyDutchAuctionSnipe(input);
    assert.equal(res.ready, true, res.reason);
    assert.ok(res.lastBlockBeforeRedo - 20_000_000n < 3_600n / 12n);
    assert.ok(clipperPrice({ kind: "LinearDecrease", tau: 3_600n }, input.auction.top, (res.lastBlockBeforeRedo - 20_000_000n) * 12n) > 0n);
  });
});

describe("review P2-10: nits", () => {
  it("rejects duplicate Comet assets and borrowers", () => {
    const dupAsset = cometInput();
    dupAsset.comet.assets.push({ ...dupAsset.comet.assets[0] });
    assert.throws(() => planCompoundV3AtomicAbsorbBuy(dupAsset), /DUPLICATE_COMET_ASSET/);
    const dupBorrower = cometInput();
    dupBorrower.borrowers.push({ ...dupBorrower.borrowers[0], account: "0xa1" });
    assert.throws(() => planCompoundV3AtomicAbsorbBuy(dupBorrower), /DUPLICATE_BORROWER/);
  });

  it("an empty BATCH_STEPS batch reports 0 gas", () => {
    const r = packCascadeBatch({ candidates: [{ id: "x", netProfitWei: -5n, gasUnits: 10n }], maxBatchGas: 1_000_000n, maxBatchCount: 4n, mode: "BATCH_STEPS" });
    assert.equal(r.count, 0);
    assert.equal(r.totalGasUnits, 0n);
  });

  it("poolAmountOut treats a missing V3 price limit as no limit", () => {
    const pool = { kind: "V3", liquidity: 10n ** 24n, sqrtPriceX96: Q96, zeroForOne: true, feePips: 500n };
    assert.equal(poolAmountOut(pool, 10n ** 18n), poolAmountOut({ ...pool, sqrtPriceLimitX96: null }, 10n ** 18n));
    assert.ok(poolAmountOut(pool, 10n ** 18n) > 0n);
  });
});
