import assert from "node:assert/strict";
import test, { describe } from "node:test";
import { Interface, keccak256 } from "ethers";
import { liquidationIncentiveFactor, toAssetsUp, wMulDown, wTaylorCompounded } from "../../../morpho_scanner.mjs";
import {
  CLOSE_FACTOR_HF_THRESHOLD, MIN_BASE_MAX_CLOSE, MIN_LEFTOVER_BASE, aaveDustAllowed, aaveMaxLiquidatableDebt, flashFee, optimizeFlashloan,
  repayBuffer,
} from "../../v3_flashloan_optimizer.mjs";
import { LIVE_ORDER_CAPABLE as PUSH_CAPABLE, buildOraclePushPlan, flashPrincipal } from "../../v3_oracle_push_liquidator.mjs";
import { LIVE_ORDER_CAPABLE as SPLIT_CAPABLE, legAmounts, quotePool, quoteV3, splitSwap } from "../../v3_split_swap_router.mjs";
import {
  LIVE_ORDER_CAPABLE as CASCADE_CAPABLE, HOT_HF_WAD, WARM_HF_WAD, byDensity, classifyTier, createCascadeScheduler, healthFactorWad,
  packCascade, planOracleTick,
} from "../../v3_cascade_scheduler.mjs";
import { swapExactIn, Q96 } from "../../v3_local_sizer.mjs";
import { V3_OVERDRIVE_LIVE_ORDER_CAPABLE, createOverdrivePlanning } from "../../v3_fast_keeper.mjs";

const WAD = 10n ** 18n;
const BPS = 10_000n;
const address = (id) => "0x" + id.toString(16).padStart(40, "0");
const [executor, operator, oracle, liquidator, debtToken, collateralToken, lender, router] = Array.from({ length: 8 }, (_, i) => address(i + 1));

function rng(seed) {
  let x = BigInt(seed) | 1n;
  const mask = (1n << 64n) - 1n;
  return (bound) => {
    x ^= (x << 13n) & mask;
    x ^= x >> 7n;
    x ^= (x << 17n) & mask;
    return x % bound;
  };
}

// --------------------------------------------------------------------------------------------- 1a. Morpho buffer
const SHARE = 10n ** 6n;
const morphoMarket = (over = {}) => {
  const totalBorrowAssets = 1_200_000_000_000n;            // 1.2M USDT0 (6 decimals), one borrower owns the market
  return {
    protocol: "morpho", oracle: address(30), irm: address(31), lltv: 86n * WAD / 100n,
    totalBorrowAssets, totalBorrowShares: totalBorrowAssets * SHARE, borrowShares: totalBorrowAssets * SHARE, ...over,
  };
};
const RATE_10_APR = WAD / 10n / 31_536_000n;              // 10% APR per second

function accrued(market, rate, dt) {
  const interest = wMulDown(market.totalBorrowAssets, wTaylorCompounded(rate, dt));
  return { ...market, totalBorrowAssets: market.totalBorrowAssets + interest };
}

describe("PR #693 P2: Morpho repay-by-shares accrued-interest buffer", () => {
  const market = { ...morphoMarket(), collateral: 1_300_000_000_000n, oraclePrice: 10n ** 36n, hfWad: 93n * WAD / 100n };
  const amm = { reserveIn: 10n ** 15n, reserveOut: 10n ** 15n, feeBps: 30n };
  const providers = [{ kind: "morpho", provider: lender, liquidity: 10n ** 14n }];

  test("default 2 bps / 2 wei buffer covers one block of accrued interest that would revert the unbuffered plan", () => {
    const quote = optimizeFlashloan({ market, amm, providers, baseGasCost: 1n });
    assert.ok(quote.netProfit > 0n);
    assert.equal(quote.repayBuffer, (quote.optimalDebtToCover * 2n + BPS - 1n) / BPS);
    assert.equal(quote.flashAmount, quote.optimalDebtToCover + quote.repayBuffer);
    // Inclusion one (and two) HyperEVM blocks later: Morpho accrues first, then pulls toAssetsUp(repaidShares).
    for (const dt of [1n, 2n, 12n]) {
      const next = accrued(market, RATE_10_APR, dt);
      const pulled = toAssetsUp(quote.repaidShares, next.totalBorrowAssets, next.totalBorrowShares);
      assert.ok(pulled > quote.optimalDebtToCover, "the unbuffered approval/principal would revert");
      assert.ok(pulled <= quote.flashAmount, `buffer covers dt=${dt}`);
    }
  });

  test("exact Morpho accrual mode re-quotes the same shares after _accrueInterest (floored at minWei)", () => {
    const repayBufferCfg = { borrowRatePerSecWad: RATE_10_APR, elapsedSec: 2n };
    const quote = optimizeFlashloan({ market, amm, providers, baseGasCost: 1n, repayBuffer: repayBufferCfg });
    const next = accrued(market, RATE_10_APR, 2n);
    const pulled = toAssetsUp(quote.repaidShares, next.totalBorrowAssets, next.totalBorrowShares);
    assert.equal(quote.repayBuffer, pulled - quote.optimalDebtToCover > 2n ? pulled - quote.optimalDebtToCover : 2n);
    assert.equal(quote.flashAmount, pulled > quote.optimalDebtToCover + 2n ? pulled : quote.optimalDebtToCover + 2n);
    assert.equal(repayBuffer(1n), 2n, "min 2 wei");
    assert.equal(repayBuffer(10n ** 12n, { bps: 0n, minWei: 0n }), 0n);
    assert.equal(repayBuffer(1n, { bps: 10_001n }), null);
  });

  test("buffer never lets the principal exceed the lender's liquidity, and the fee is charged on the buffered principal", () => {
    const tight = optimizeFlashloan({ market, amm, providers: [{ kind: "hyperlend", provider: lender, liquidity: 10n ** 14n }], baseGasCost: 1n });
    assert.equal(tight.flashFee, flashFee(tight.flashAmount, { flashKind: 2, feeBps: 5n }));
    const capped = optimizeFlashloan({ market, amm, providers: [{ kind: "morpho", provider: lender, liquidity: 600_000_000_000n }], baseGasCost: 1n });
    assert.ok(capped.flashAmount <= 600_000_000_000n);
  });

  test("the oracle-push plan flashes and approves repaid + buffer (excess repaid to the lender, profit swept by _settle)", async () => {
    const plan = await buildOraclePushPlan(pushFixture({ snapshot: morphoSnapshot() }).config);
    assert.equal(plan.armed, false);
    assert.ok(plan.repayBuffer > 0n);
    assert.equal(plan.flashAmount, plan.optimalDebtToCover + plan.repayBuffer);
    const args = EXEC.decodeFunctionData("executeFlashSteps", plan.executorCalldata);
    assert.equal(args[3], plan.flashAmount, "flash principal");
    assert.equal(args[4][1].amountIn, plan.flashAmount, "liquidation approval");
    const [, , seizedAssets, repaidShares] = MORPHO.decodeFunctionData("liquidate", args[4][1].callData);
    assert.equal(seizedAssets, 0n, "repay by shares");
    const next = accrued(morphoMarket(), RATE_10_APR, 1n);
    const pulled = toAssetsUp(repaidShares, next.totalBorrowAssets, next.totalBorrowShares);
    assert.ok(pulled > plan.optimalDebtToCover && pulled <= plan.flashAmount, "one block of interest fits inside the buffer");
    assert.equal(flashPrincipal({ optimalDebtToCover: 5n }), 5n);
  });
});

// --------------------------------------------------------------------------------------------- 1b. Aave V3.2 dust
const usd = (n) => n * 10n ** 8n;
function aaveMarket({ debt, collateral, hfWad, bonus = 10_500n, fee = 0n, totalDebtBase }) {
  // 1 raw unit = 1 token = $1 for both sides: brute force stays exhaustive.
  return {
    protocol: "hyperlend", debt, collateral, hfWad, dustDebt: 0n, collateralPerDebtNumerator: 1n, collateralPerDebtDenominator: 1n,
    liquidationBonusBps: bonus, protocolFeeBps: fee, debtPriceBase: usd(1n), debtUnit: 1n, collateralPriceBase: usd(1n), collateralUnit: 1n,
    ...(totalDebtBase ? { totalDebtBase } : {}),
  };
}
const deep = { reserveIn: 10n ** 12n, reserveOut: 10n ** 12n, feeBps: 0n };
const zeroFee = [{ kind: "morpho", provider: lender, liquidity: 10n ** 12n }];

/** Aave V3.3 LiquidationLogic emulator: null when the call reverts (MustNotLeaveDustBehind), else repaid/seized. */
function aaveExecute(market, request) {
  const { maxDebt } = aaveMaxLiquidatableDebt(market);
  let repaid = request < maxDebt ? request : maxDebt;
  let seized = (repaid * market.liquidationBonusBps + BPS / 2n) / BPS;
  if (seized > market.collateral) {
    seized = market.collateral;
    repaid = (market.collateral * BPS + market.liquidationBonusBps / 2n) / market.liquidationBonusBps;
  }
  return aaveDustAllowed({ ...market, debtToCover: repaid, seized }) ? { repaid, seized } : null;
}

function bruteAave(market, liquidity = 10n ** 12n) {
  let best = 0n;
  let at = null;
  for (let request = 1n; request <= market.debt; request++) {
    const r = aaveExecute(market, request);
    if (!r || r.repaid > liquidity) continue;
    const out = r.seized * deep.reserveOut / (deep.reserveIn + r.seized);
    const profit = out - r.repaid - 1n;
    if (profit > best) [best, at] = [profit, r];
  }
  return { best, at };
}

describe("PR #693 P2: exact Aave V3.2 / HyperLend dust-aware close factor", () => {
  test("close factor: 100% under HF 0.95, under $2,000 debt or collateral; 50% otherwise (V3.3 total-debt cap)", () => {
    const base = { debtPriceBase: usd(1n), debtUnit: 1n, collateralPriceBase: usd(1n), collateralUnit: 1n };
    assert.deepEqual(aaveMaxLiquidatableDebt({ ...base, hfWad: CLOSE_FACTOR_HF_THRESHOLD - 1n, debt: 5_000n, collateral: 9_000n }), { maxDebt: 5_000n, full: true });
    assert.deepEqual(aaveMaxLiquidatableDebt({ ...base, hfWad: CLOSE_FACTOR_HF_THRESHOLD, debt: 5_000n, collateral: 9_000n }), { maxDebt: 2_500n, full: false });
    assert.deepEqual(aaveMaxLiquidatableDebt({ ...base, hfWad: 97n * WAD / 100n, debt: 1_999n, collateral: 9_000n }), { maxDebt: 1_999n, full: true });
    assert.deepEqual(aaveMaxLiquidatableDebt({ ...base, hfWad: 97n * WAD / 100n, debt: 5_000n, collateral: 1_999n }), { maxDebt: 5_000n, full: true });
    assert.deepEqual(aaveMaxLiquidatableDebt({ ...base, hfWad: 97n * WAD / 100n, debt: 5_000n, collateral: 9_000n, totalDebtBase: usd(20_000n) }), { maxDebt: 5_000n, full: true });
    assert.deepEqual(aaveMaxLiquidatableDebt({ ...base, hfWad: 97n * WAD / 100n, debt: 5_000n, collateral: 9_000n, totalDebtBase: usd(6_000n) }), { maxDebt: 3_000n, full: false });
    assert.deepEqual(aaveMaxLiquidatableDebt({ ...base, hfWad: WAD, debt: 5_000n, collateral: 9_000n }), { maxDebt: 0n, full: false });
    assert.equal(MIN_BASE_MAX_CLOSE, usd(2_000n));
    assert.equal(MIN_LEFTOVER_BASE, usd(1_000n));
  });

  test("a 50% partial that would leave < $1,000 of collateral is capped to the dust-safe maximum (never reverts)", () => {
    const market = aaveMarket({ debt: 2_020n, collateral: 2_050n, hfWad: 964n * WAD / 1_000n });
    const quote = optimizeFlashloan({ market, amm: deep, providers: zeroFee, baseGasCost: 1n });
    const r = aaveExecute(market, quote.debtToRequest ?? quote.optimalDebtToCover);
    assert.ok(r, "the chosen request passes MustNotLeaveDustBehind");
    assert.equal(quote.optimalDebtToCover, 1_000n);
    const brute = bruteAave(market);
    assert.equal(quote.netProfit, brute.best);
    // The pre-fix model (no base prices) picks the full 50% (1,010) and leaves $989.5 of collateral: reverts on chain.
    const legacy = optimizeFlashloan({ market: { ...market, debtPriceBase: undefined }, amm: deep, providers: zeroFee, baseGasCost: 1n });
    assert.equal(legacy.optimalDebtToCover, 1_010n);
    assert.equal(aaveExecute(market, legacy.optimalDebtToCover), null);
  });

  test("HF < 0.95 and sub-$2,000 positions are closed 100% (requested with the interest buffer)", () => {
    for (const market of [
      aaveMarket({ debt: 5_000n, collateral: 6_000n, hfWad: 936n * WAD / 1_000n }),
      aaveMarket({ debt: 1_500n, collateral: 1_900n, hfWad: 97n * WAD / 100n }),
    ]) {
      const quote = optimizeFlashloan({ market, amm: deep, providers: zeroFee, baseGasCost: 1n });
      assert.equal(quote.fullClose, true);
      assert.equal(quote.optimalDebtToCover, market.debt);
      assert.equal(quote.debtToRequest, quote.flashAmount);
      assert.ok(quote.flashAmount > market.debt);
      assert.equal(quote.netProfit, bruteAave(market).best);
      const half = optimizeFlashloan({ market: { ...market, debtPriceBase: undefined, hfWad: 96n * WAD / 100n, dustDebt: 0n }, amm: deep, providers: zeroFee, baseGasCost: 1n });
      assert.ok(quote.netProfit > half.netProfit, "100% captures more than the 50% close");
    }
  });

  test("exhaustive: the optimizer equals the reverting-aware brute force across HF / size / bonus grids", () => {
    for (const debt of [1_500n, 2_020n, 2_600n, 4_100n]) {
      for (const ratio of [1_010n, 1_040n, 1_200n, 1_600n]) {
        for (const hf of [930n, 950n, 990n]) {
          for (const fee of [0n, 1_000n]) {
            const market = aaveMarket({ debt, collateral: debt * ratio / 1_000n, hfWad: hf * WAD / 1_000n, fee });
            const quote = optimizeFlashloan({ market, amm: deep, providers: zeroFee, baseGasCost: 1n });
            const brute = bruteAave(market);
            if (fee === 0n) assert.equal(quote?.netProfit ?? 0n, brute.best, `debt=${debt} ratio=${ratio} hf=${hf}`);
            if (quote) assert.ok(aaveExecute(market, quote.debtToRequest ?? quote.optimalDebtToCover), "never a reverting request");
          }
        }
      }
    }
  });
});

// --------------------------------------------------------------------------------------------- 1c. lender comparison
describe("PR #693 P2: global net-profit lender comparison and exact tie-break", () => {
  const market = { protocol: "hyperlend", debt: 1_200n, collateral: 1_300n, hfWad: 96n * WAD / 100n, dustDebt: 100n,
    collateralPerDebtNumerator: 1n, collateralPerDebtDenominator: 1n, liquidationBonusBps: 10_500n, protocolFeeBps: 0n };
  const amm = { reserveIn: 1_000_000n, reserveOut: 1_200_000n, feeBps: 30n };

  test("an equal-bps Aave half-up fee beats Balancer's ceil fee: every provider is searched over the whole range", () => {
    const big = 10n ** 9n;
    const providers = [{ kind: "balancer", provider: lender, liquidity: big, feeBps: 1n }, { kind: "hyperlend", provider: liquidator, liquidity: big, feeBps: 1n }];
    const quote = optimizeFlashloan({ market, amm, providers, baseGasCost: 0n });
    let best = 0n;
    for (let debt = 1n; debt <= 600n; debt++) {
      const seized = (debt * 10_500n + 5_000n) / 10_000n;
      const out = seized * 9_970n * amm.reserveOut / (amm.reserveIn * BPS + seized * 9_970n);
      for (const p of providers) {
        const fee = flashFee(debt, { flashKind: p.kind === "balancer" ? 1 : 2, feeBps: 1n });
        if (out - debt - fee > best) best = out - debt - fee;
      }
    }
    assert.equal(quote.netProfit, best);
    assert.equal(quote.flashloanSource, "hyperlend");
    assert.equal(quote.flashFee, 0n);
  });

  test("exact wei ties go to the lowest fee, then provider order; Felix (Morpho singleton) liquidity is eligible", () => {
    const providers = [
      { kind: "hyperlend", provider: liquidator, liquidity: 10n ** 9n },
      { kind: "felix", provider: lender, liquidity: 10n ** 9n },
      { kind: "balancer", provider: router, liquidity: 10n ** 9n },
    ];
    const quote = optimizeFlashloan({ market, amm, providers, baseGasCost: 0n });
    assert.equal(quote.flashloanSource, "felix", "0 bps, earlier in the provider order than balancer");
    assert.equal(quote.flashKind, 0);
    const swapped = optimizeFlashloan({ market, amm, providers: [providers[2], providers[1], providers[0]], baseGasCost: 0n });
    assert.equal(swapped.flashloanSource, "balancer");
    assert.equal(swapped.netProfit, quote.netProfit);
    const onlyLarge = optimizeFlashloan({ market, amm, providers: [{ ...providers[1], liquidity: 10n }, providers[0]], baseGasCost: 0n });
    assert.equal(onlyLarge.flashloanSource, "hyperlend", "a small free lender cannot cover the optimum");
  });
});

// --------------------------------------------------------------------------------------------- 2. split router
const v2 = (id, reserveIn, reserveOut, feeBps = 30n) => ({ id, kind: "v2", reserveIn, reserveOut, feeBps });
function v3pool(id, liquidity, feePpm = 3_000, steps = [99n, 95n, 90n, 80n]) {
  return {
    id, kind: "v3", sqrtPriceX96: Q96, feePpm, zeroForOne: true,
    ranges: steps.map((pct, i) => ({ liquidity: liquidity * BigInt(steps.length - i) / BigInt(steps.length), sqrtTargetX96: Q96 * pct / 100n })),
  };
}
const sum = (xs) => xs.reduce((a, b) => a + b, 0n);
const singleBest = (pools, x) => pools.reduce((best, p) => {
  const q = quotePool(p, x);
  return q !== null && q > best ? q : best;
}, 0n);

describe("v3_split_swap_router: exact-BigInt multi-pool split and 2-hop bridges", () => {
  test("whale liquidation: a 3-pool split strictly beats the best single pool (bps gain quantified)", () => {
    const R = 10n ** 24n;                                    // 1M WHYPE per pool (18 decimals): far above 2^53
    const pools = [v2("hyperswap", R, 40n * R), v2("kittenswap", R, 40n * R), v2("laminar", R, 40n * R, 25n)];
    const seized = R / 2n;
    const route = splitSwap({ amountIn: seized, pools });
    const single = singleBest(pools, seized);
    assert.ok(route.amountOut > single);
    assert.equal(route.bestSingle.amountOut, single);
    assert.ok(route.gainBps >= 2_500n, `gain ${route.gainBps} bps`);
    assert.equal(sum(route.legs.map((l) => l.amountIn)), seized);
    assert.equal(sum(legAmounts(route).map((l) => l.amountIn)), seized);
    assert.equal(route.legs.length, 3);
    assert.equal(route.amountOut, sum(route.legs.map((l) => quotePool(pools.find((p) => p.id === l.poolId), l.amountIn))));
  });

  test("V3 multi-tick quote equals SwapMath in range, crosses ticks monotonically and fails closed past the last tick", () => {
    const pool = v3pool("v3", 10n ** 24n);
    const small = 10n ** 18n;
    assert.equal(quoteV3(pool, small), swapExactIn({ sqrtPriceX96: Q96, liquidity: pool.ranges[0].liquidity, feePpm: 3_000, zeroForOne: true, amountIn: small }).amountOut);
    let prev = 0n;
    for (let x = 10n ** 21n; x <= 10n ** 23n; x += 10n ** 21n) {
      const out = quoteV3(pool, x);
      assert.ok(out !== null && out >= prev && out <= x);
      prev = out;
    }
    assert.equal(quoteV3(pool, 10n ** 30n), null);
    assert.equal(splitSwap({ amountIn: 10n ** 30n, pools: [pool] }), null);
  });

  test("bridge collateral -> WHYPE -> debt is compared with the direct split and used when it pays", () => {
    const R = 10n ** 24n;
    const direct = [v2("kHYPE/USDT0", R / 100n, 40n * R / 100n)];
    const bridges = [{ id: "via-WHYPE", via: "WHYPE", hops: [[v2("kHYPE/WHYPE", R, R, 5n)], [v2("WHYPE/USDT0", R, 40n * R), v3pool("WHYPE/USDT0-v3", 40n * R, 500, [99n, 98n])]] }];
    const seized = R / 50n;
    const route = splitSwap({ amountIn: seized, pools: direct, bridges });
    assert.ok(route.amountOut > route.directOnlyOut);
    assert.ok(route.amountOut >= route.bestSingle.amountOut);
    const bridgeLeg = route.legs.find((l) => l.kind === "bridge");
    assert.equal(bridgeLeg.via, "WHYPE");
    assert.equal(sum(bridgeLeg.hops[0].map((h) => h.amountIn)), bridgeLeg.amountIn);
    assert.equal(sum(bridgeLeg.hops[1].map((h) => h.amountIn)), sum(bridgeLeg.hops[0].map((h) => h.amountOut)));
    assert.equal(sum(route.legs.map((l) => l.amountIn)), seized);
  });

  test("fail closed: zero reserves, empty pools, duplicate pools, bad amounts", () => {
    assert.equal(splitSwap({ amountIn: 10n, pools: [v2("a", 0n, 10n)] }), null);
    assert.equal(splitSwap({ amountIn: 10n, pools: [{ ...v3pool("b", 0n) }] }), null);
    assert.equal(splitSwap({ amountIn: 10n, pools: [v2("a", 10n, 10n), v2("a", 10n, 10n)] }), null);
    assert.equal(splitSwap({ amountIn: 0n, pools: [v2("a", 10n, 10n)] }), null);
    assert.equal(splitSwap({ amountIn: 10n, pools: [] }), null);
    assert.equal(splitSwap({ amountIn: 10n, pools: [v2("a", 10n, 10n)], bridges: [{ id: "x", hops: [[v2("a", 1n, 1n)], [v2("c", 1n, 1n)]] }] }), null);
  });

  test("invariant over 240 randomized cases: split >= best single pool, legs sum exactly, deterministic", () => {
    const rand = rng(0x5eed);
    for (let c = 0; c < 240; c++) {
      const n = 1 + Number(rand(4n));
      const scale = 10n ** (6n + rand(20n));                 // 1e6 .. 1e25 raw units
      const pools = Array.from({ length: n }, (_, i) => rand(3n) === 0n
        ? v3pool(`p${i}`, scale * (1n + rand(1_000n)), [100, 500, 3_000, 10_000][Number(rand(4n))])
        : v2(`p${i}`, scale * (1n + rand(1_000n)), scale * (1n + rand(1_000n)), rand(100n)));
      const amountIn = 1n + rand(scale * 200n);
      const route = splitSwap({ amountIn, pools, chunks: 32 });
      const single = singleBest(pools, amountIn);
      if (!route) {
        assert.equal(single, 0n, `case ${c}: a route exists whenever a single pool can absorb the input`);
        continue;
      }
      assert.ok(route.amountOut >= single, `case ${c}`);
      assert.equal(sum(route.legs.map((l) => l.amountIn)), amountIn, `case ${c}`);
      assert.ok(route.legs.every((l) => l.amountIn > 0n));
      assert.deepEqual(splitSwap({ amountIn, pools, chunks: 32 }), route);
    }
  });
});

// --------------------------------------------------------------------------------------------- 3. cascade scheduler
const borrower = (id, collateralAmount, debtAmount, extra = {}) => ({
  id, protocol: "hyperlend",
  collateral: [{ feedId: "HYPE", amount: collateralAmount, unit: 1n, thresholdWad: 80n * WAD / 100n }],
  debt: [{ feedId: "USD", amount: debtAmount, unit: 1n }], ...extra,
});
const prices = { HYPE: { priceWad: 40n * WAD, publishTime: 1_000 }, USD: { priceWad: WAD, publishTime: 1_000 } };

describe("v3_cascade_scheduler: tiers, predictive oracle ticks, knapsack cascade", () => {
  test("Hot / Warm / Cold tiers are checked every 1 / 5 / 30 blocks, hot first and lowest HF first", () => {
    const s = createCascadeScheduler({ prices });
    // HF = 40 x 0.8 x c / d
    assert.equal(s.upsert(borrower("hot", 101n, 3_200n)).tier, "hot");        // 1.01
    assert.equal(s.upsert(borrower("warm", 110n, 3_200n)).tier, "warm");      // 1.10
    assert.equal(s.upsert(borrower("cold", 150n, 3_200n)).tier, "cold");      // 1.50
    assert.equal(classifyTier(HOT_HF_WAD - 1n), "hot");
    assert.equal(classifyTier(HOT_HF_WAD), "warm");
    assert.equal(classifyTier(WARM_HF_WAD), "cold");
    assert.deepEqual(s.due(100), ["hot", "warm", "cold"]);
    assert.deepEqual(s.due(101), ["hot"]);
    assert.deepEqual(s.due(104), ["hot"]);
    assert.deepEqual(s.due(105), ["hot", "warm"]);
    assert.deepEqual(s.due(109, { peek: true }), ["hot"]);
    assert.deepEqual(s.due(110, { peek: true }), ["hot", "warm"]);
    assert.deepEqual(s.due(130), ["hot", "warm", "cold"]);
    assert.deepEqual(s.tiers(), { hot: 1, warm: 1, cold: 1 });
  });

  test("an off-chain oracle delta triggers hot borrowers now, re-tiers, and flags HF < 1 crossings; bad ticks are rejected", () => {
    const s = createCascadeScheduler({ prices, maxOracleAgeSec: 30 });
    for (const b of [borrower("hot", 101n, 3_200n), borrower("warm", 110n, 3_200n), borrower("cold", 150n, 3_200n),
      { ...borrower("other", 1n, 1n), collateral: [{ feedId: "BTC", amount: 1n, unit: 1n, thresholdWad: WAD }], debt: [{ feedId: "USD", amount: 1n, unit: 1n }] }]) s.upsert(b);
    const tick = s.onOracleUpdate({ feedId: "HYPE", newPrice: 38n * WAD, publishTime: 1_010 }, { nowSec: 1_012 });
    assert.equal(tick.accepted, true);
    assert.equal(tick.deltaBps, 500n);
    assert.deepEqual(tick.crossings.map((c) => c.id), ["hot"]);
    assert.ok(tick.crossings[0].hfWadAfter < WAD && tick.crossings[0].hfWadBefore > WAD);
    assert.deepEqual(tick.triggered, ["hot"]);
    assert.deepEqual(tick.retiered, []);
    const drop = s.onOracleUpdate({ feedId: "HYPE", newPrice: 30n * WAD, publishTime: 1_011 }, { nowSec: 1_012 });
    assert.deepEqual(drop.crossings.map((c) => c.id), ["hot", "warm"]);
    assert.deepEqual(drop.retiered, [{ id: "warm", from: "warm", to: "hot" }, { id: "cold", from: "cold", to: "warm" }]);
    assert.deepEqual(drop.triggered, ["hot", "warm"]);
    for (const [update, reason] of [
      [{ feedId: "HYPE", newPrice: 30n * WAD, publishTime: 1_011 }, "NOT_NEWER"],
      [{ feedId: "HYPE", newPrice: 30n * WAD, publishTime: 1_100 }, "FUTURE"],
      [{ feedId: "HYPE", newPrice: 30n * WAD, publishTime: 900 }, "STALE"],
      [{ feedId: "HYPE", newPrice: 0n, publishTime: 1_012 }, "INVALID"],
    ]) assert.equal(s.onOracleUpdate(update, { nowSec: 1_012 }).reason, reason);
    assert.equal(s.price("HYPE").priceWad, 30n * WAD);
    assert.equal(healthFactorWad(borrower("x", 1n, 0n), s.prices()), null);
  });

  test("knapsack: the exact best packing beats greedy density under the gas cap", () => {
    const cands = [
      { id: "A", netProfitWei: 60n, gasUnits: 51n },
      { id: "B", netProfitWei: 50n, gasUnits: 50n },
      { id: "C", netProfitWei: 50n, gasUnits: 50n },
      { id: "D", netProfitWei: -5n, gasUnits: 1n },
    ];
    assert.deepEqual([...cands].slice(0, 3).sort(byDensity).map((c) => c.id), ["A", "B", "C"]);
    const plan = packCascade(cands, { maxBatchGas: 100n, blockGasLimit: 30_000_000n });
    assert.deepEqual(plan.positions, ["B", "C"]);
    assert.equal(plan.marginWei, 100n);
    assert.equal(plan.armed, false);
    assert.equal(plan.exact, true);
    assert.deepEqual(packCascade(cands, { maxBatchGas: 100n, blockGasLimit: 30_000_000n, maxBatchCount: 1 }).positions, ["A"]);
    assert.deepEqual(packCascade(cands, { maxBatchGas: 10_000n, blockGasLimit: 101n }).positions, ["A", "B"], "A+B = 101 gas fits exactly: 110 beats B+C");
    assert.deepEqual(packCascade(cands, { maxBatchGas: 10_000n, blockGasLimit: 100n }).positions, ["B", "C"], "block gas limit caps");
    assert.equal(packCascade(cands, { maxBatchGas: 100n, blockGasLimit: 30_000_000n, minProfitWei: 100n }), null, "combined margin must beat minProfit");
    const priced = packCascade([{ id: "X", netProfitWei: 1_000n, gasUnits: 100n }, { id: "Y", netProfitWei: 500n, gasUnits: 100n }, ...cands],
      { maxBatchGas: 300n, blockGasLimit: 30_000_000n, overheadGas: 50n, baseFeeWei: 1n, priorityFeeWei: 1n });
    assert.deepEqual(priced.positions, ["X", "Y"], "A, B, C are not profitable after their priority bid");
    assert.equal(priced.priorityCostWei, 250n);
    assert.equal(priced.marginWei, 1_500n - 250n - 50n);
    assert.equal(packCascade(cands, { maxBatchGas: 300n, blockGasLimit: 30_000_000n, overheadGas: 50n, baseFeeWei: 1n, priorityFeeWei: 1n }), null);
  });

  test("knapsack matches an exhaustive search over 60 random candidate sets", () => {
    const rand = rng(77);
    for (let c = 0; c < 60; c++) {
      const n = 3 + Number(rand(8n));
      const cands = Array.from({ length: n }, (_, i) => ({ id: `c${i}`, netProfitWei: rand(1_000n) - 100n, gasUnits: 1n + rand(400n) }));
      const opts = { maxBatchCount: 1 + Number(rand(4n)), maxBatchGas: 200n + rand(800n), blockGasLimit: 900n, priorityFeeWei: rand(2n) };
      let best = 0n;
      for (let mask = 1; mask < 1 << n; mask++) {
        const pick = cands.filter((_, i) => mask & (1 << i));
        if (pick.length > opts.maxBatchCount || pick.some((p) => p.netProfitWei - p.gasUnits * opts.priorityFeeWei <= 0n)) continue;
        const gas = sum(pick.map((p) => p.gasUnits));
        const cap = opts.maxBatchGas < opts.blockGasLimit ? opts.maxBatchGas : opts.blockGasLimit;
        if (gas > cap) continue;
        const margin = sum(pick.map((p) => p.netProfitWei)) - gas * opts.priorityFeeWei;
        if (margin > best) best = margin;
      }
      const plan = packCascade(cands, opts);
      assert.equal(plan?.marginWei ?? 0n, best, `case ${c}`);
    }
  });

  test("predictive tick: crossing borrowers are sized, split-routed, ranked by density and packed atomically", () => {
    const R = 10n ** 9n;
    const opportunity = (collateral, debt, gasUnits) => ({
      market: { protocol: "hyperlend", debt, collateral, hfWad: 90n * WAD / 100n, dustDebt: 0n, collateralPerDebtNumerator: 1n,
        collateralPerDebtDenominator: 1n, liquidationBonusBps: 10_500n, protocolFeeBps: 0n },
      amm: { reserveIn: R, reserveOut: R, feeBps: 30n }, providers: zeroFee, baseGasCost: 0n, gasUnits, profitUnit: 1n, profitUnitWei: 10n ** 9n,
      routing: { pools: [v2("main", R, R), v2("alt", R, R)] },
    });
    const s = createCascadeScheduler({ prices });
    s.upsert(borrower("big", 101n, 3_200n, { opportunity: opportunity(20_000_000n, 18_000_000n, 900_000n) }));
    s.upsert(borrower("small", 102n, 3_200n, { opportunity: opportunity(2_000_000n, 1_800_000n, 400_000n) }));
    s.upsert(borrower("safe", 200n, 3_200n, { opportunity: opportunity(2_000_000n, 1_800_000n, 400_000n) }));
    const out = planOracleTick(s, { feedId: "HYPE", newPrice: 38n * WAD, publishTime: 1_001 }, {
      nowSec: 1_002, pack: { maxBatchCount: 4, maxBatchGas: 1_000_000n, blockGasLimit: 2_000_000n },
    });
    assert.deepEqual(out.crossings.map((c) => c.id).sort(), ["big", "small"]);
    assert.equal(out.ranked.length, 2);
    for (let i = 1; i < out.ranked.length; i++) assert.ok(byDensity(out.ranked[i - 1], out.ranked[i]) <= 0);
    const big = out.ranked.find((r) => r.id === "big");
    assert.ok(big.route && big.route.amountOut > big.quote.swapOut, "the split router adds profit on the whale");
    assert.deepEqual(out.batch.positions, ["big"], "both do not fit 1M gas; the higher-margin one wins");
    assert.equal(out.batch.armed, false);
  });
});

// --------------------------------------------------------------------------------------------- 4/5. wiring, disarmed
describe("disarmed planning hooks", () => {
  test("every new module and the keeper hooks are LIVE_ORDER_CAPABLE = false; hooks are off unless opted in", async () => {
    assert.equal(PUSH_CAPABLE, false);
    assert.equal(SPLIT_CAPABLE, false);
    assert.equal(CASCADE_CAPABLE, false);
    assert.equal(V3_OVERDRIVE_LIVE_ORDER_CAPABLE, false);
    const off = createOverdrivePlanning({ env: {} });
    assert.equal(off.enabled, false);
    assert.equal(off.armed, false);
    assert.equal(await off.planOraclePush({}), null);
    assert.equal(off.routeSplit({ amountIn: 1n, pools: [v2("a", 10n, 10n)] }), null);
    const on = createOverdrivePlanning({ env: { APEX_V3_OVERDRIVE_PLANNING: "1", APEX_V3_ORACLE_PUSH_ARMED: "1" } });
    assert.equal(on.enabled, true);
    assert.equal(on.armed, false);
    assert.ok(on.routeSplit({ amountIn: 10n ** 20n, pools: [v2("a", 10n ** 24n, 10n ** 24n), v2("b", 10n ** 24n, 10n ** 24n)] }).amountOut > 0n);
    const plan = await on.planOraclePush(pushFixture({ snapshot: morphoSnapshot() }).config);
    assert.equal(plan.armed, false, "an env arm flag cannot arm a LIVE_ORDER_CAPABLE = false module");
    const direct = await buildOraclePushPlan({ ...pushFixture({ snapshot: morphoSnapshot() }).config, env: { APEX_V3_ORACLE_PUSH_ARMED: "1" } });
    assert.equal(direct.armed, false);
  });
});

// --------------------------------------------------------------------------------------------- fixture (no network)
const STEP = "(address target,address tokenIn,address tokenOut,uint8 mode,uint256 amountIn,uint256 patchOffset,bytes callData)[]";
const EXEC = new Interface([
  `function executeFlashSteps(uint8,address,address,uint256,${STEP},address,uint256)`,
  `function executeBatchSteps(${STEP},address,uint256)`,
  "error InsufficientProfit(uint256 actualProfit,uint256 minProfit)",
]);
const MORPHO = new Interface(["function liquidate((address,address,address,address,uint256),address,uint256,uint256,bytes)"]);
const blockHash = "0x" + "ab".repeat(32);
const nowMs = 10_000;

function morphoSnapshot() {
  const collateral = { feed: "COLL", amount: 1_300_000_000_000n, unit: 1n };
  const debt = { feed: "DEBT", amount: 1_200_000_000_000n, unit: 1n };
  return {
    borrower: address(9), protocol: "morpho", currentHfWad: WAD, collateralPositions: [collateral], debtPositions: [debt],
    currentPricesWad: { COLL: 2n * WAD, DEBT: WAD }, market: morphoMarket(), debtReserve: debt, collateralReserve: collateral,
    liquidationTarget: liquidator, debtToken, collateralToken, amm: { reserveIn: 10n ** 15n, reserveOut: 10n ** 15n, feeBps: 30n },
    providers: [{ kind: "morpho", provider: lender, liquidity: 10n ** 14n }], profitUnit: 1n, profitUnitWei: 10n ** 16n, nativeUsdWad: 30n * WAD,
  };
}

function pushFixture({ snapshot }) {
  const code = "0x6001";
  return { config: {
    env: {}, executor, operator, executorCodeHash: keccak256(code), oracleTarget: oracle,
    maxOracleAgeMs: 500, now: () => nowMs, gasLimit: 100_000n, minNetProfitWei: 1_000n, minProfitWei: 2_000n,
    readSnapshot: async () => snapshot,
    readSignedUpdate: async () => ({ source: "pyth", target: oracle, calldata: "0x11223344", prices: { COLL: { priceWad: WAD, publishedAtMs: nowMs - 100 } } }),
    buildUnwind: () => [{ target: router, tokenIn: collateralToken, tokenOut: debtToken, mode: 0, amountIn: 0n, patchOffset: 4n, callData: "0x55667788" + "00".repeat(32) }],
    rpc: { async call(method, params) {
      if (method === "eth_chainId") return "0x3e7";
      if (method === "eth_getBlockByNumber") return { hash: blockHash, baseFeePerGas: "0x3b9aca00" };
      if (method === "eth_getCode") return code;
      const [tx] = params;
      assert.equal(tx.to, executor);
      const { args, name } = EXEC.parseTransaction(tx);
      const [steps, , minProfit] = name === "executeFlashSteps" ? args.slice(4) : args;
      assert.equal(steps[1].target, liquidator);
      if (minProfit === (1n << 256n) - 1n) {
        throw Object.assign(new Error("execution reverted"), { data: EXEC.encodeErrorResult("InsufficientProfit", [10n ** 6n, minProfit]) });
      }
      return "0x";
    } },
  } };
}

test("Morpho LIF used by the fixture matches the protocol (sanity)", () => {
  assert.equal(liquidationIncentiveFactor(86n * WAD / 100n) > WAD, true);
});
