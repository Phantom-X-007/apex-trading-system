import assert from "node:assert/strict";
import test from "node:test";
import { Interface, keccak256, toBeHex } from "ethers";
import { FELIX_IFACE } from "../../felix_cdp_keeper.mjs";
import { MULTICALL3 } from "../../morpho_scanner.mjs";
import { hyperLendCloseFactorBps, morphoIncentiveWad, optimizeFlashloan, priorityBid, rankFlashloans } from "../../v3/v3_flashloan_optimizer.mjs";
import { LIVE_ORDER_CAPABLE, buildOraclePushPlan } from "../../v3/v3_oracle_push_liquidator.mjs";

const WAD = 10n ** 18n;
const address = (id) => "0x" + id.toString(16).padStart(40, "0");
const [executor, operator, oracle, pool, debtToken, collateralToken, lender, router] = Array.from({ length: 8 }, (_, i) => address(i + 1));
const reserves = { reserveIn: 1_000n, reserveOut: 1_200n, feeBps: 30n };
const sources = [{ kind: "hyperlend", provider: pool, liquidity: 600n }, { kind: "morpho", provider: lender, liquidity: 600n }];
const market = {
  protocol: "hyperlend", debt: 1_200n, collateral: 1_300n, hfWad: 96n * WAD / 100n, dustDebt: 100n,
  collateralPerDebtNumerator: 1n, collateralPerDebtDenominator: 1n, liquidationBonusBps: 10_500n, protocolFeeBps: 0n,
};

test("HyperLend closes half at 0.95 exactly, and all below the threshold or dust", () => {
  assert.equal(hyperLendCloseFactorBps(95n * WAD / 100n, 100n, 100n), 5_000n);
  assert.equal(hyperLendCloseFactorBps(95n * WAD / 100n - 1n, 100n, 100n), 10_000n);
  assert.equal(hyperLendCloseFactorBps(WAD - 1n, 99n, 100n), 10_000n);
  assert.equal(hyperLendCloseFactorBps(WAD, 99n, 100n), 0n);
});

test("Morpho liquidation incentive uses protocol rounding and the 1.15 cap", () => {
  assert.equal(morphoIncentiveWad(WAD / 10n), 115n * WAD / 100n);
  assert.equal(morphoIncentiveWad(86n * WAD / 100n), WAD * WAD / (958n * WAD / 1_000n));
});

test("sizer finds the exact discrete maximum across fallbacks and rounded AMM steps", () => {
  for (const liquidity of [25n, 600n]) {
    const providers = [sources[0], { ...sources[1], liquidity }];
    const result = optimizeFlashloan({ market, amm: reserves, providers, minDebt: 1n, baseGasCost: 2n });
    let best = 0n;
    for (let debt = 1n; debt <= 600n; debt++) {
      const amountIn = ((debt * 10_500n + 5_000n) / 10_000n) * 9_970n;
      const out = amountIn * 1_200n / (10_000_000n + amountIn);
      const fee = debt <= liquidity ? 0n : (debt * 5n + 5_000n) / 10_000n;
      const profit = out - debt - fee - 2n;
      if (profit > best) best = profit;
    }
    assert.equal(result.netProfit, best);
    assert.equal(result.flashloanSource, result.optimalDebtToCover <= liquidity ? "morpho" : "hyperlend");
  }
});

test("rounding on an 18-decimal debt asset can be certified inside the search budget", () => {
  const quote = optimizeFlashloan({
    market: { ...market, collateral: 900_000n * WAD, debt: 1_000_000n * WAD, protocolFeeBps: 1_000n },
    amm: { reserveIn: 1_000_000n * WAD, reserveOut: 1_200_000n * WAD, feeBps: 30n },
    providers: [{ ...sources[1], liquidity: 1_000_000n * WAD }], baseGasCost: WAD,
  });
  assert.ok(quote.netProfit > 0n);
  assert.ok(quote.optimalDebtToCover < 500_000n * WAD);
});

test("Morpho compares executable share amounts and ranks across profit units", () => {
  const totalBorrowAssets = 34_900_000n;
  const totalBorrowShares = 50n;
  const borrowShares = 40n;
  const lltv = WAD / 2n;
  const oraclePrice = 10n ** 32n;
  const position = { protocol: "morpho", hfWad: WAD - 1n, collateral: 20_000_000n, totalBorrowAssets, totalBorrowShares, borrowShares, oraclePrice, lltv };
  const amm = { reserveIn: 1_000_000n, reserveOut: 16_000n, feeBps: 0n };
  const opportunity = { market: position, amm, providers: sources, minDebt: 1n, baseGasCost: 0n, profitUnit: 1n, profitUnitWei: 1n };
  // A borrow share is usually sub-asset. Here it is deliberately larger to exercise skipped repayment units.
  let best = 0n;
  for (let shares = 1n; shares <= borrowShares; shares++) {
    const numerator = shares * (position.totalBorrowAssets + 1n);
    const den = totalBorrowShares + 1_000_000n;
    const repaid = (numerator + den - 1n) / den;
    if (repaid > sources[1].liquidity) continue;
    const seize = (numerator / den * morphoIncentiveWad(lltv) / WAD) * 10n ** 36n / oraclePrice;
    const profit = seize * amm.reserveOut / (amm.reserveIn + seize) - repaid;
    if (profit > best) best = profit;
  }
  const quote = optimizeFlashloan(opportunity);
  assert.equal(quote.netProfit, best);
  const ranked = rankFlashloans([opportunity, { ...opportunity, profitUnitWei: 2n }]);
  assert.deepEqual(ranked.map(({ index, netProfitWei }) => [index, netProfitWei]), [[1, 2n * best], [0, best]]);
});

test("priority uses the simulated profit and respects the USD and 500 gwei caps", () => {
  const params = { gasLimit: 100_000n, baseFeeWei: 3n * 10n ** 9n, nativeUsdWad: 30n * WAD, minNetProfitWei: 1n };
  assert.equal(priorityBid({ ...params, profitBeforeTipWei: WAD / 100n, env: {} }).priorityBidWei, 30n * 10n ** 9n);
  assert.equal(priorityBid({ ...params, profitBeforeTipWei: WAD * 20n, env: {} }).maxFeePerGasWei, 500n * 10n ** 9n);
  assert.equal(priorityBid({ ...params, profitBeforeTipWei: WAD * 20n, env: { APEX_MAX_PRIORITY_SPEND_USD: "0.003" } }).priorityBidWei, 10n ** 9n);
});

const EXEC = new Interface([
  "function executeFlashSteps(uint8,address,address,uint256,(address target,address tokenIn,address tokenOut,uint8 mode,uint256 amountIn,uint256 patchOffset,bytes callData)[],address,uint256)",
  "function executeBatchSteps((address target,address tokenIn,address tokenOut,uint8 mode,uint256 amountIn,uint256 patchOffset,bytes callData)[],address,uint256)",
  "error InsufficientProfit(uint256 actualProfit,uint256 minProfit)",
]);
const blockHash = "0x" + "ab".repeat(32);
const nowMs = 10_000;
const collateral = { feed: "COLL", amount: 1_300n, unit: 1n, liquidationThresholdWad: 9n * WAD / 10n };
const debt = { feed: "DEBT", amount: 1_200n, unit: 1n };
const snapshot = {
  borrower: address(9), protocol: "hyperlend", currentHfWad: WAD, collateralPositions: [collateral], debtPositions: [debt],
  currentPricesWad: { COLL: 2n * WAD, DEBT: WAD }, market, debtReserve: debt, collateralReserve: collateral,
  liquidationTarget: pool, debtToken, collateralToken, amm: reserves, providers: sources,
  profitUnit: 1n, profitUnitWei: 10n ** 16n, nativeUsdWad: 30n * WAD,
};

function fixture(options = {}) {
  const calls = [];
  const code = "0x6001";
  let heads = 0;
  const config = {
    env: {}, executor, operator, executorCodeHash: keccak256(code), oracleTarget: oracle,
    maxOracleAgeMs: 500, now: () => nowMs, gasLimit: 100_000n, minNetProfitWei: 1_000n, minProfitWei: 2_000n,
    readSnapshot: async () => ({ ...snapshot, ...options.snapshot }),
    readSignedUpdate: async () => ({
      source: "redstone", target: oracle, calldata: "0x11223344",
      prices: { COLL: { priceWad: WAD, publishedAtMs: options.publishedAtMs ?? nowMs - 100 } },
    }),
    buildUnwind: () => [{
      target: router, tokenIn: collateralToken, tokenOut: debtToken, mode: 0, amountIn: 0n, patchOffset: 4n,
      callData: "0x55667788" + "00".repeat(32),
    }],
    rpc: { async call(method, params) {
      calls.push({ method, params });
      if (method === "eth_chainId") return options.chainId ?? "0x3e7";
      if (method === "eth_getBlockByNumber") {
        const hash = ++heads > 1 && options.changedHead ? "0x" + "cd".repeat(32) : blockHash;
        return { hash, baseFeePerGas: "0x3b9aca00" };
      }
      if (method === "eth_getCode") return code;
      assert.equal(method, "eth_call");
      const [tx, block] = params;
      assert.equal(block, "latest");
      if (tx.to === MULTICALL3) {
        const [[oracleStep, feedStep]] = FELIX_IFACE.multicall3.decodeFunctionData("aggregate3", tx.data);
        assert.equal(oracleStep.target, oracle);
        assert.equal(feedStep.target, options.snapshot.priceFeed);
        const data = FELIX_IFACE.priceFeed.encodeFunctionResult("fetchPrice", [WAD, options.feedFailed ?? false]);
        return FELIX_IFACE.multicall3.encodeFunctionResult("aggregate3", [[[true, "0x"], [true, data]]]);
      }
      if (tx.to === address(0x807)) {
        const whype = options.snapshot.branch === "WHYPE";
        assert.equal(tx.data, toBeHex(whype ? 159 : 0, 32));
        return toBeHex(options.coreMismatch ? 1n : whype ? 10_000n : 10n, 32);
      }
      assert.equal(tx.to, executor);
      assert.equal(tx.from, operator);
      const { args, name } = EXEC.parseTransaction(tx);
      const [steps, , minProfit] = name === "executeFlashSteps" ? args.slice(4) : args;
      assert.equal(steps[0].callData, "0x11223344");
      assert.equal(steps[1].target, pool);
      assert.equal(steps[2].target, router);
      if (minProfit === (1n << 256n) - 1n) {
        throw Object.assign(new Error("execution reverted"), {
          data: EXEC.encodeErrorResult("InsufficientProfit", [options.profit ?? 12n, minProfit]),
        });
      }
      return options.finalResult ?? "0x";
    } },
  };
  return { config, calls };
}

test("one V3 executor call applies the signed update before the flash liquidation with a positive floor", async () => {
  const { config, calls } = fixture();
  const plan = await buildOraclePushPlan(config);
  assert.equal(LIVE_ORDER_CAPABLE, false);
  assert.equal(plan.armed, false);
  assert.equal(plan.oracleCalldata, "0x11223344");
  assert.equal(plan.flashloanSource, "morpho");
  assert.ok(plan.expectedNetProfitWei > config.minNetProfitWei);
  assert.ok(plan.minProfitWei >= config.minProfitWei);
  const actualCalls = calls.filter(({ method }) => method === "eth_call");
  assert.equal(actualCalls.length, 2);
  assert.equal(actualCalls[1].params[0].data, plan.executorCalldata);
  const args = EXEC.decodeFunctionData("executeFlashSteps", plan.executorCalldata);
  assert.equal(args[3], plan.optimalDebtToCover);
  assert.equal(args[4][1].callData, plan.liquidationCalldata);
  assert.ok(args[6] > 0n);
});

test("wrong chain, stale/future payload, no crossing, absent floor, and failed simulation produce no plan", async () => {
  for (const options of [
    { chainId: "0x3e6" }, { publishedAtMs: nowMs - 501 }, { publishedAtMs: nowMs + 1 },
    { snapshot: { currentHfWad: WAD - 1n } }, { profit: 0n }, { finalResult: "0x01" }, { changedHead: true },
  ]) {
    const { config } = fixture(options);
    assert.equal(await buildOraclePushPlan(config), null);
  }
  const { config, calls } = fixture();
  delete config.minProfitWei;
  assert.equal(await buildOraclePushPlan(config), null);
  assert.equal(calls.length, 0);
});

test("Felix WHYPE and feUBTC accept simulated prices corroborated by HyperCore", async () => {
  for (const branch of ["WHYPE", "feUBTC"]) {
    const felix = {
      protocol: "felix", branch, priceFeed: address(16), coreOracleBandBp: 100n, troveId: 42n,
      market: { mcrWad: 12n * WAD / 10n, rewardCollateral: 50n },
    };
    const plan = await buildOraclePushPlan(fixture({ snapshot: felix }).config);
    assert.equal(plan.flashloanSource, null);
    assert.equal(plan.optimalDebtToCover, debt.amount);
    const [steps] = EXEC.decodeFunctionData("executeBatchSteps", plan.executorCalldata);
    const [troves] = FELIX_IFACE.troveManager.decodeFunctionData("batchLiquidateTroves", steps[1].callData);
    assert.deepEqual(Array.from(troves), [42n]);
    for (const failure of [{ feedFailed: true }, { coreMismatch: true }]) {
      assert.equal(await buildOraclePushPlan(fixture({ snapshot: felix, ...failure }).config), null);
    }
  }
});
