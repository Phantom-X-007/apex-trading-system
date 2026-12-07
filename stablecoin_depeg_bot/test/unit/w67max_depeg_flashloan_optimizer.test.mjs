/**
 * W67-MAX (Lane B) — Unit & stress tests for `stablecoin_depeg_bot/depeg_flashloan_optimizer.mjs`:
 *   - Global multi-lender flashloan optimization (BALANCER, MORPHO, UNIV4, SKY_FLASH, AAVE_V3)
 *   - Multi-venue split-swap valuation (Curve StableSwap-NG exact twin + UniV3/V4 CLMM + Sky/Maker PSM)
 *     including randomized stress proof of `splitOutput >= bestSingleVenueOutput`
 *   - KEEPERS-B-11 exact L2 L1-data-fee accounting on Base / Arbitrum / Optimism
 *   - Dynamic profit-share priority bid guaranteeing `netProfitWei - priorityBidWei >= minNetProfitWei > 0n`
 */
import { describe, it } from "node:test";
import assert from "node:assert/strict";

import {
  BPS,
  DEPEG_FLASHLOAN_LENDER_FEES_BPS,
  DISARMED_BY_DEFAULT,
  DepegOptimizerError,
  GWEI,
  KNOWN_L1_CHAIN_IDS,
  LIVE_BROADCAST_CAPABLE,
  OP_STACK_MIN_CALLDATA_GAS,
  USD_MICRO,
  WAD,
  computeDepegGasAccounting,
  computeDynamicPriorityBidWei,
  computeFlashloanFee,
  estimateOpStackL1DataFeeWei,
  isKnownL1Chain,
  isL2RollupChain,
  makeRoundTripSplitQuote,
  quoteSplitSwap,
  sizeDepegFlashloan,
} from "../../depeg_flashloan_optimizer.mjs";

const USDC_1 = 1_000_000n;
const ETH_3000 = 3_000n * USD_MICRO;

function makePrng(seed) {
  let s = BigInt(seed) & ((1n << 64n) - 1n);
  return () => {
    s = (s * 6364136223846793005n + 1442695040888963407n) & ((1n << 64n) - 1n);
    return (s >> 16n) & 0xffffffffn;
  };
}

describe("W67-MAX depeg_flashloan_optimizer: safety invariants & strict BigInt validation", () => {
  it("ships strictly disarmed with zero broadcast capability and refuses JS floats/numbers", () => {
    assert.equal(LIVE_BROADCAST_CAPABLE, false);
    assert.equal(DISARMED_BY_DEFAULT, true);
    assert.deepEqual(DEPEG_FLASHLOAN_LENDER_FEES_BPS, {
      BALANCER: 0n,
      MORPHO: 0n,
      UNIV4: 0n,
      SKY_FLASH: 0n,
      AAVE_V3: 5n,
      EULER: 0n,
    });

    assert.throws(
      () => computeDynamicPriorityBidWei({
        netProfitWei: 1000, // float/number refused
        baseGasWei: 100n,
        gasUnits: 200_000n,
      }),
      (err) => err instanceof DepegOptimizerError && err.code === "INVALID_BIGINT",
    );

    assert.throws(
      () => sizeDepegFlashloan({
        lenders: [{ id: "UNKNOWN_LENDER", capacity: 1_000_000n }],
        quote: (x) => x,
        maxBorrow: 1_000_000n,
        gasUnits: 200_000n,
        baseFeePerGasWei: 10n * GWEI,
        tokenDecimals: 6,
        nativeUsdMicro: ETH_3000,
      }),
      (err) => err instanceof DepegOptimizerError && err.code === "UNKNOWN_LENDER",
    );

    assert.throws(
      () => sizeDepegFlashloan({
        lenders: [
          { id: "BALANCER", capacity: 1_000_000n },
          { id: "BALANCER", capacity: 2_000_000n },
        ],
        quote: (x) => x,
        maxBorrow: 1_000_000n,
        gasUnits: 200_000n,
        baseFeePerGasWei: 10n * GWEI,
        tokenDecimals: 6,
        nativeUsdMicro: ETH_3000,
      }),
      (err) => err instanceof DepegOptimizerError && err.code === "DUPLICATE_LENDER",
    );
  });
});

describe("W67-MAX global multi-lender flashloan optimizer", () => {
  it("deep 5-bps AAVE_V3 beats shallow 0-bps BALANCER/MORPHO/UNIV4/SKY_FLASH when net profit is strictly higher", () => {
    // 80 bps edge damped smoothly over $20M depth -> optimal borrow is ~$900k (well above shallow 0-bps caps)
    const quote = (amount) => {
      const depth = 20_000_000n * USDC_1;
      const gross = (amount * 10_080n) / BPS;
      return (gross * depth) / (depth + amount / 12n);
    };

    const res = sizeDepegFlashloan({
      lenders: [
        { id: "BALANCER", capacity: 50_000n * USDC_1 },
        { id: "MORPHO", capacity: 40_000n * USDC_1 },
        { id: "UNIV4", capacity: 30_000n * USDC_1 },
        { id: "SKY_FLASH", capacity: 60_000n * USDC_1 },
        { id: "AAVE_V3", capacity: 2_000_000n * USDC_1 },
      ],
      quote,
      minBorrow: 1_000n * USDC_1,
      maxBorrow: 2_000_000n * USDC_1,
      chainId: 1,
      gasUnits: 300_000n,
      baseFeePerGasWei: 15n * GWEI,
      tokenDecimals: 6,
      nativeUsdMicro: ETH_3000,
      bidShareBps: 4_000n,
      minNetProfitWei: 1_000_000_000_000_000n,
    });

    assert.ok(res !== null);
    assert.equal(res.lenderId, "AAVE_V3");
    assert.equal(res.flashFeeBps, 5n);
    assert.ok(res.borrowAmount > 500_000n * USDC_1, `expected deep borrow > $500k, got ${res.borrowAmount}`);
    assert.equal(res.flashFee, computeFlashloanFee(res.borrowAmount, "AAVE_V3", 5n));
    assert.equal(res.evaluatedLenders.length, 5);

    const skyEntry = res.evaluatedLenders.find((e) => e.lenderId === "SKY_FLASH");
    const balEntry = res.evaluatedLenders.find((e) => e.lenderId === "BALANCER");
    assert.equal(skyEntry.status, "QUALIFIED");
    assert.equal(balEntry.status, "QUALIFIED");
    assert.ok(res.netProfitWei > skyEntry.netProfitWei * 5n, "deep Aave net profit dominates shallow 0-bps lenders");
    assert.ok(res.netProfitAfterBidWei >= 1_000_000_000_000_000n);
  });

  it("exact net-profit ties break strictly by lowest fee (0 bps beats 5 bps), then caller source order", () => {
    // Constant +200 USDC profit at capacity for AAVE (after 5bp fee) vs SKY_FLASH (0bp) -> tie on netProfitWei
    // Pick exact crafted quote where x = 100_000 USDC gives +200 USDC (0bp) and x = 100_000 USDC at AAVE gives +150;
    // craft a step quote where AAVE at x=200_000 pays 100 USDC fee and gets +300 gross = +200 net (EXACT tie with 0bp at x=100_000!)
    const cap0 = 100_000n * USDC_1;
    const capAave = 200_000n * USDC_1;
    const quoteTie = (x) => {
      if (x <= cap0) return x + (200n * USDC_1 * x) / cap0; // max +200 USDC at x=cap0
      // At x = 200_000 USDC: Aave 5bp fee = 100 USDC, so gross +300 USDC => net +200 USDC (exact tie!)
      const extra = x - cap0;
      return x + 200n * USDC_1 + (100n * USDC_1 * extra) / (capAave - cap0);
    };

    // Put AAVE_V3 FIRST in array to prove lowest-fee tiebreak overrides array order!
    const tieFee = sizeDepegFlashloan({
      lenders: [
        { id: "AAVE_V3", capacity: capAave },
        { id: "SKY_FLASH", capacity: cap0 },
      ],
      quote: quoteTie,
      minBorrow: 10_000n * USDC_1,
      maxBorrow: capAave,
      lotSize: 10_000n * USDC_1,
      chainId: 1,
      gasUnits: 200_000n,
      baseFeePerGasWei: 10n * GWEI,
      tokenDecimals: 6,
      nativeUsdMicro: ETH_3000,
      minNetProfitWei: 1n,
    });
    assert.ok(tieFee !== null);
    assert.equal(tieFee.lenderId, "SKY_FLASH", "0-bps lender wins exact net-profit tie over 5-bps AAVE_V3");
    assert.equal(tieFee.flashFeeBps, 0n);

    // Equal feeBps (0 bps) & equal capacity -> source order wins!
    const tieOrder1 = sizeDepegFlashloan({
      lenders: [
        { id: "MORPHO", capacity: cap0 },
        { id: "BALANCER", capacity: cap0 },
      ],
      quote: (x) => x + (x * 50n) / BPS,
      minBorrow: 10_000n * USDC_1,
      maxBorrow: cap0,
      lotSize: 10_000n * USDC_1,
      chainId: 1,
      gasUnits: 200_000n,
      baseFeePerGasWei: 10n * GWEI,
      tokenDecimals: 6,
      nativeUsdMicro: ETH_3000,
      minNetProfitWei: 1n,
    });
    assert.equal(tieOrder1.lenderId, "MORPHO");

    const tieOrder2 = sizeDepegFlashloan({
      lenders: [
        { id: "BALANCER", capacity: cap0 },
        { id: "MORPHO", capacity: cap0 },
      ],
      quote: (x) => x + (x * 50n) / BPS,
      minBorrow: 10_000n * USDC_1,
      maxBorrow: cap0,
      lotSize: 10_000n * USDC_1,
      chainId: 1,
      gasUnits: 200_000n,
      baseFeePerGasWei: 10n * GWEI,
      tokenDecimals: 6,
      nativeUsdMicro: ETH_3000,
      minNetProfitWei: 1n,
    });
    assert.equal(tieOrder2.lenderId, "BALANCER");
  });

  it("matches exhaustive brute-force optimum on a discrete lattice to the exact wei", () => {
    const quote = (x) => {
      // Non-trivial concave curve with rounding steps
      const depth = 300_000n * USDC_1;
      return ((x * 10_120n) / BPS) * depth / (depth + x / 2n);
    };
    const lotSize = 5_000n * USDC_1;
    const minBorrow = 5_000n * USDC_1;
    const maxBorrow = 400_000n * USDC_1;
    const gasUnits = 250_000n;
    const baseFeePerGasWei = 12n * GWEI;
    const fixedGas = gasUnits * baseFeePerGasWei;

    const res = sizeDepegFlashloan({
      lenders: [{ id: "MORPHO", capacity: maxBorrow }],
      quote,
      minBorrow,
      maxBorrow,
      lotSize,
      chainId: 1,
      gasUnits,
      baseFeePerGasWei,
      tokenDecimals: 6,
      nativeUsdMicro: ETH_3000,
      minNetProfitWei: 1n,
    });

    let bruteBestNet = -1n;
    let bruteBestX = 0n;
    for (let x = minBorrow; x <= maxBorrow; x += lotSize) {
      const grossTokens = quote(x) - x;
      const grossWei = (grossTokens * USD_MICRO * WAD) / (USDC_1 * ETH_3000);
      const netWei = grossWei - fixedGas;
      if (netWei > bruteBestNet) {
        bruteBestNet = netWei;
        bruteBestX = x;
      }
    }
    assert.equal(res.netProfitWei, bruteBestNet);
    assert.equal(res.borrowAmount, bruteBestX);
  });

  it("P2-5: geometric probes find small exact optimum (2.5e7) inside huge maxBorrow (1e30) to unit granularity", () => {
    const peak = 25_000_000n;
    // Strictly concave quadratic peaking uniquely at x = 25_000_000n (f(peak-1) < f(peak) > f(peak+1))
    const quote = (x) => (x >= 2n * peak ? x : x + x * (2n * peak - x));
    const res = sizeDepegFlashloan({
      lenders: [{ id: "MORPHO", capacity: 10n ** 30n }],
      quote,
      minBorrow: 1n,
      maxBorrow: 10n ** 30n,
      chainId: 1,
      gasUnits: 100_000n,
      baseFeePerGasWei: 1n * GWEI,
      weiNumerator: 1n,
      weiDenominator: 1n,
      maxTxCostWei: 10n ** 24n,
      minNetProfitWei: 1n,
    });
    assert.ok(res !== null, "must find small peak inside 1e30 borrow domain");
    assert.equal(res.borrowAmount, peak, `expected exact peak ${peak}, got ${res.borrowAmount}`);
  });
});

describe("W67-MAX multi-venue split-swap valuation (Curve StableSwap-NG + UniV3/V4 + Sky PSM)", () => {
  const makeWhaleVenues = () => [
    {
      id: "curve-usdc-usds-ng",
      kind: "CURVE_STABLESWAP_NG",
      pool: {
        // Imbalanced Curve StableSwap-NG pool: 1M USDC vs 1.8M USDS (USDS trading at discount!)
        balances: [1_000_000n * USDC_1, 1_800_000n * WAD],
        precision_multipliers: [10n ** 12n, 1n],
        coin_in: 0,
        coin_out: 1,
        a_precise: 10_000n, // A = 100
        fee_ppm: 100n, // 1 bp
        offpeg_fee_multiplier_ppm: 2_000_000n, // 2x off-peg dynamic fee
      },
      maxInput: 1_200_000n * USDC_1,
    },
    {
      id: "univ4-usdc-usds-1bp",
      kind: "UNIV4",
      decimals0: 6,
      decimals1: 18,
      zeroForOne: true,
      price0In1Wad: 1_004_000_000_000_000_000n, // 1 USDC buys 1.004 USDS at spot
      activeLiquidityWad: 4_000_000n * WAD,
      feePips: 100n, // 1 bp
      maxInput: 1_200_000n * USDC_1,
    },
    {
      id: "sky-litepsm-0bp",
      kind: "SKY_PSM",
      decimalsIn: 6,
      decimalsOut: 18,
      feeBps: 0n,
      capacityIn: 300_000n * USDC_1, // 1:1 par capped at $300k
    },
  ];

  it("Curve StableSwap-NG + UniV4 + Sky PSM split strictly beats every single venue on large whale depegs", () => {
    const venues = makeWhaleVenues();
    const whaleIn = 900_000n * USDC_1;
    const split = quoteSplitSwap({ amountIn: whaleIn, venues, maxChunks: 128n });

    assert.ok(split !== null);
    assert.equal(split.totalIn, whaleIn);
    assert.equal(split.legs.reduce((acc, l) => acc + l.amountIn, 0n), whaleIn);
    assert.equal(split.legs.reduce((acc, l) => acc + l.amountOut, 0n), split.totalOut);
    assert.ok(split.usedVenueCount >= 2, `expected multi-venue split, used=${split.usedVenueCount}`);
    assert.ok(split.totalOut > split.bestSingleOut, "split must strictly beat best single venue on whale depeg");
    assert.equal(split.splitGain, split.totalOut - split.bestSingleOut);
    assert.ok(split.splitGain > 0n);

    // Also prove Curve + PSM only (2-venue split) strictly beats Curve alone AND fills above PSM cap!
    const curveAndPsm = [venues[0], venues[2]];
    const split2 = quoteSplitSwap({ amountIn: 900_000n * USDC_1, venues: curveAndPsm, maxChunks: 128n });
    assert.ok(split2 !== null);
    assert.equal(split2.usedVenueCount, 2);
    const psmLeg = split2.legs.find((l) => l.venueId === "sky-litepsm-0bp");
    assert.ok(psmLeg.amountIn <= 300_000n * USDC_1, "PSM cap strictly respected");
    assert.ok(split2.totalOut > split2.bestSingleOut, "Curve + PSM split strictly beats Curve alone on 900k whale");
  });

  it("fills whale trade exceeding every single venue's individual capacity when combined capacity suffices", () => {
    const venues = [
      {
        id: "sky-psm-cap",
        kind: "PSM",
        decimalsIn: 6,
        decimalsOut: 6,
        feeBps: 0n,
        capacityOut: 250_000n * USDC_1,
      },
      {
        id: "curve-ng-cap",
        kind: "CURVE_STABLESWAP_NG",
        pool: {
          balances: [500_000n * USDC_1, 500_000n * USDC_1],
          precision_multipliers: [10n ** 12n, 10n ** 12n],
          coin_in: 0,
          coin_out: 1,
          a_precise: 50_000n,
          fee_ppm: 100n,
        },
        maxInput: 350_000n * USDC_1,
      },
    ];

    const split = quoteSplitSwap({ amountIn: 500_000n * USDC_1, venues, maxChunks: 64n });
    assert.ok(split !== null);
    assert.equal(split.bestSingleVenueId, null, "no single venue can fill 500k alone");
    assert.equal(split.usedVenueCount, 2);
    assert.equal(split.legs[0].amountIn, 250_000n * USDC_1, "cap-aware allocator hits exact 250k PSM cap");
    assert.equal(split.legs[1].amountIn, 250_000n * USDC_1);
    assert.equal(quoteSplitSwap({ amountIn: 650_000n * USDC_1, venues }), null, "fails closed above combined cap");

    // Also validate raw Q64.96 UniV3 (sqrtPriceX96 + liquidity) & UniV2 XYK venue adapters
    const Q96 = 1n << 96n;
    const rawSplit = quoteSplitSwap({
      amountIn: 200_000n * USDC_1,
      venues: [
        {
          id: "univ3-q96",
          kind: "UNIV3",
          sqrtPriceX96: Q96, // 1:1 raw parity (6-dec / 6-dec)
          liquidity: 5_000_000n * USDC_1,
          zeroForOne: true,
          feePips: 100n,
        },
        {
          id: "univ2-xyk",
          kind: "UNIV2",
          reserveIn: 3_000_000n * USDC_1,
          reserveOut: 3_030_000n * USDC_1,
          feeBps: 5n,
        },
      ],
      maxChunks: 64n,
    });
    assert.ok(rawSplit !== null && rawSplit.totalOut >= rawSplit.bestSingleOut && rawSplit.usedVenueCount === 2);
  });

  it("round-trip multi-venue split arb plugged into sizeDepegFlashloan outperforms single-venue Curve alone", () => {
    const entryMulti = [
      {
        id: "curve-usdc-to-usds",
        kind: "CURVE_STABLESWAP_NG",
        pool: {
          // Heavily imbalanced Curve pool (USDS discounted!)
          balances: [800_000n * USDC_1, 1_500_000n * WAD],
          precision_multipliers: [10n ** 12n, 1n],
          coin_in: 0,
          coin_out: 1,
          a_precise: 10_000n,
          fee_ppm: 100n,
          offpeg_fee_multiplier_ppm: 2_000_000n,
        },
        maxInput: 900_000n * USDC_1,
      },
      {
        id: "univ3-usdc-to-usds",
        kind: "UNIV3",
        decimals0: 6,
        decimals1: 18,
        zeroForOne: true,
        price0In1Wad: 1_008_000_000_000_000_000n, // +80 bp discounted USDS
        activeLiquidityWad: 2_000_000n * WAD,
        feePips: 100n,
        maxInput: 900_000n * USDC_1,
      },
    ];
    const exitPsm = [
      {
        id: "sky-litepsm-redeem",
        kind: "SKY_PSM",
        decimalsIn: 18,
        decimalsOut: 6,
        feeBps: 0n,
        capacityOut: 1_500_000n * USDC_1,
      },
    ];

    const common = {
      lenders: [
        { id: "BALANCER", capacity: 1_200_000n * USDC_1 },
        { id: "AAVE_V3", capacity: 5_000_000n * USDC_1 },
      ],
      minBorrow: 5_000n * USDC_1,
      maxBorrow: 1_200_000n * USDC_1,
      lots: 64n,
      chainId: 1,
      gasUnits: 360_000n,
      baseFeePerGasWei: 15n * GWEI,
      tokenDecimals: 6,
      nativeUsdMicro: ETH_3000,
      minNetProfitWei: 1n,
    };

    const singleCurve = sizeDepegFlashloan({ ...common, entryVenues: [entryMulti[0]], exitVenues: exitPsm });
    const splitMulti = sizeDepegFlashloan({ ...common, entryVenues: entryMulti, exitVenues: exitPsm });

    assert.ok(singleCurve !== null && splitMulti !== null);
    assert.ok(splitMulti.netProfitWei > singleCurve.netProfitWei, "multi-venue split arb strictly beats single Curve pool");
    assert.ok(splitMulti.splitRoute !== null);
    assert.equal(splitMulti.splitRoute.entry.usedVenueCount, 2);
  });

  it("stress invariant: splitOutput >= bestSingleVenueOutput across 200 randomized Curve + CLMM + PSM trials", () => {
    const rand = makePrng(20261206n);
    let strictWins = 0;

    for (let trial = 0; trial < 200; trial++) {
      const bal0 = (200_000n + (rand() % 1_500_000n)) * USDC_1;
      const bal1 = (200_000n + (rand() % 1_500_000n)) * USDC_1;
      const amp = (50n + (rand() % 2_000n)) * 100n;
      const curveFeePpm = 50n + (rand() % 500n);
      const clmmPrice = WAD - 80n * 10n ** 14n + (rand() % 160n) * 10n ** 14n; // [0.992, 1.008]
      const clmmLiq = (300_000n + (rand() % 3_000_000n)) * WAD;
      const psmCap = (20_000n + (rand() % 400_000n)) * USDC_1;
      const psmFeeBps = rand() % 15n;

      const venues = [
        {
          id: "curve",
          kind: "CURVE_STABLESWAP_NG",
          pool: {
            balances: [bal0, bal1],
            precision_multipliers: [10n ** 12n, 10n ** 12n],
            coin_in: 0,
            coin_out: 1,
            a_precise: amp,
            fee_ppm: curveFeePpm,
          },
          maxInput: (bal0 * 60n) / 100n,
        },
        {
          id: "clmm",
          kind: "UNIV3",
          decimals0: 6,
          decimals1: 6,
          zeroForOne: true,
          price0In1Wad: clmmPrice,
          activeLiquidityWad: clmmLiq,
          feePips: 100n,
        },
        {
          id: "psm",
          kind: "SKY_PSM",
          decimalsIn: 6,
          decimalsOut: 6,
          feeBps: psmFeeBps,
          capacityIn: psmCap,
        },
      ];

      const amountIn = (5_000n + (rand() % 700_000n)) * USDC_1;
      const split = quoteSplitSwap({ amountIn, venues, maxChunks: 32n });
      if (split === null) continue;

      assert.equal(split.legs.reduce((a, l) => a + l.amountIn, 0n), amountIn);
      assert.equal(split.legs.reduce((a, l) => a + l.amountOut, 0n), split.totalOut);
      assert.ok(
        split.totalOut >= split.bestSingleOut,
        `trial ${trial}: split ${split.totalOut} < bestSingle ${split.bestSingleOut}`,
      );
      if (split.bestSingleVenueId !== null && split.totalOut > split.bestSingleOut) {
        strictWins++;
      }
    }
    assert.ok(strictWins > 50, `expected frequent strict multi-venue split wins, got ${strictWins}`);
  });
});

describe("W67-MAX KEEPERS-B-11 L2 L1-data-fee accounting & dynamic profit-share priority bid", () => {
  it("P1-1 & P2-7: fails closed on any non-L1 rollup (including L2 testnets & explicit l1DataFeeWei=0n), enforces OP-Stack 100-byte floor, and rejects arbs unprofitable after L1 data fee", () => {
    // Known L1 allowlist allows omitted or 0n l1DataFeeWei
    for (const l1Cid of [1, 11155111, 17000, 560048, 999]) {
      assert.equal(KNOWN_L1_CHAIN_IDS.has(l1Cid), true);
      assert.equal(isKnownL1Chain(l1Cid), true);
      assert.equal(isL2RollupChain(l1Cid), false);
      const l1Gas = computeDepegGasAccounting({ chainId: l1Cid, gasUnits: 200_000n, baseFeePerGasWei: 10n * GWEI });
      assert.equal(l1Gas.l1DataFeeWei, 0n);
    }

    // EVERY chain outside KNOWN_L1_CHAIN_IDS fails closed when l1DataFeeWei is omitted OR explicitly 0n
    const nonL1Chains = [8453, 84532, 10, 11155420, 42161, 421614, 42170, 324, 5000, 34443, 7777777, 57073];
    for (const cid of nonL1Chains) {
      assert.equal(isL2RollupChain(cid), true);
      assert.throws(
        () => computeDepegGasAccounting({ chainId: cid, gasUnits: 300_000n, baseFeePerGasWei: 50_000_000n }),
        (err) => err instanceof DepegOptimizerError && err.code === "L2_L1_DATA_FEE_REQUIRED",
        `chainId=${cid} must refuse omitted l1DataFeeWei`,
      );
      assert.throws(
        () => computeDepegGasAccounting({ chainId: cid, gasUnits: 300_000n, baseFeePerGasWei: 50_000_000n, l1DataFeeWei: 0n }),
        (err) => err instanceof DepegOptimizerError && err.code === "L2_L1_DATA_FEE_REQUIRED",
        `chainId=${cid} must refuse explicit l1DataFeeWei=0n`,
      );
    }

    // Explicit opt-out requireL1FeeOnL2: false permits 0n on testnets/dry-runs
    const optOut = computeDepegGasAccounting({
      chainId: 84532,
      gasUnits: 300_000n,
      baseFeePerGasWei: 50_000_000n,
      l1DataFeeWei: 0n,
      requireL1FeeOnL2: false,
    });
    assert.equal(optOut.l1DataFeeWei, 0n);

    // Arb makes $3.00 gross (0.001 ETH at $3,000 ETH).
    // Base L2 execution gas = 300k * 0.05 gwei = 0.000015 ETH ($0.045) -> looks hugely profitable!
    // But L1 blob/calldata posting spike = 0.0012 ETH ($3.60) -> actually UNPROFITABLE after L1 data fee!
    const grossArbQuote = (x) => x + 3n * USDC_1; // constant $3 gross gain
    const baseArgs = {
      lenders: [{ id: "MORPHO", capacity: 100_000n * USDC_1 }],
      quote: grossArbQuote,
      minBorrow: 50_000n * USDC_1,
      maxBorrow: 100_000n * USDC_1,
      lotSize: 50_000n * USDC_1,
      chainId: 8453, // Base
      gasUnits: 300_000n,
      baseFeePerGasWei: 50_000_000n, // 0.05 gwei -> 15_000_000_000_000 wei
      tokenDecimals: 6,
      nativeUsdMicro: ETH_3000,
      minNetProfitWei: 100_000_000_000_000n, // 0.0001 ETH
    };

    const lowL1 = sizeDepegFlashloan({ ...baseArgs, l1DataFeeWei: 50_000_000_000_000n }); // 0.00005 ETH L1 fee
    assert.ok(lowL1 !== null, "profitable when L1 data fee is low");
    assert.equal(lowL1.isL2Rollup, true);
    assert.equal(lowL1.l1DataFeeWei, 50_000_000_000_000n);
    assert.equal(lowL1.fixedGasCostWei, lowL1.baseGasWei + lowL1.l1DataFeeWei);
    assert.equal(lowL1.totalTxCostWei, lowL1.baseGasWei + lowL1.l1DataFeeWei + lowL1.priorityBidWei);

    const highL1 = sizeDepegFlashloan({ ...baseArgs, l1DataFeeWei: 1_200_000_000_000_000n }); // 0.0012 ETH L1 fee
    assert.equal(highL1, null, "rejected when L1 data fee makes L2 arb unprofitable");

    // P2-7: OP-Stack Ecotone/Fjord L1 data fee estimator enforces 100-byte (1,600 gas) minimum floor on tiny calldata
    const tinyOpL1 = estimateOpStackL1DataFeeWei({
      zeroBytes: 0n,
      nonZeroBytes: 4n, // only 64 gas raw, MUST be floored to 1,600 gas (100 bytes * 16)
      txOverheadGas: 0n,
      l1BaseFeeWei: 10n * GWEI,
      blobBaseFeeWei: 0n,
      baseFeeScalar: 1_000_000n,
      blobBaseFeeScalar: 0n,
    });
    const expectedFloor = (OP_STACK_MIN_CALLDATA_GAS * 16n * 1_000_000n * 10n * GWEI) / 16_000_000n;
    assert.equal(tinyOpL1, expectedFloor, "tiny non-empty OP-Stack calldata uses 100-byte Fjord minimum floor");

    // P2-7: Zero scalars / zero base fees producing l1DataFeeWei === 0n on non-empty calldata are refused fail-closed!
    assert.throws(
      () => estimateOpStackL1DataFeeWei({
        zeroBytes: 10n,
        nonZeroBytes: 100n,
        l1BaseFeeWei: 20n * GWEI,
        blobBaseFeeWei: 2n * GWEI,
        baseFeeScalar: 0n,
        blobBaseFeeScalar: 0n,
      }),
      (err) => err instanceof DepegOptimizerError && err.code === "L2_L1_DATA_FEE_ZERO",
    );
    assert.throws(
      () => estimateOpStackL1DataFeeWei({
        zeroBytes: 10n,
        nonZeroBytes: 100n,
        l1BaseFeeWei: 0n,
        blobBaseFeeWei: 0n,
        baseFeeScalar: 1_368n,
        blobBaseFeeScalar: 810_949n,
      }),
      (err) => err instanceof DepegOptimizerError && err.code === "L2_L1_DATA_FEE_ZERO",
    );
  });

  it("dynamic profit-share priority bid obeys all 4 cap branches and ALWAYS guarantees netProfitWei - priorityBidWei >= minNetProfitWei > 0", () => {
    const gasUnits = 250_000n;
    const baseGasWei = 2_500_000_000_000_000n; // 0.0025 ETH
    const l1DataFeeWei = 500_000_000_000_000n; // 0.0005 ETH (fixed = 0.003 ETH)

    // 1. Profit-share branch binds: floor(0.02 ETH * 5000 / 10000) = 0.01 ETH
    const b1 = computeDynamicPriorityBidWei({
      netProfitWei: 20_000_000_000_000_000n,
      baseGasWei,
      l1DataFeeWei,
      gasUnits,
      maxPriorityCapWei: 40_000_000_000_000_000n,
      maxTxCostWei: 50_000_000_000_000_000n,
      bidShareBps: 5_000n,
      minNetProfitWei: 1_000_000_000_000_000n,
    });
    assert.equal(b1.feasible, true);
    assert.equal(b1.priorityBidWei, 10_000_000_000_000_000n);
    assert.equal(b1.netProfitAfterBidWei, 10_000_000_000_000_000n);
    assert.equal(b1.totalTxCostWei, baseGasWei + l1DataFeeWei + b1.priorityBidWei);

    // 2. maxPriorityCapWei branch binds
    const b2 = computeDynamicPriorityBidWei({
      netProfitWei: 20_000_000_000_000_000n,
      baseGasWei,
      l1DataFeeWei,
      gasUnits,
      maxPriorityCapWei: 4_000_000_000_000_000n,
      maxTxCostWei: 50_000_000_000_000_000n,
      bidShareBps: 5_000n,
      minNetProfitWei: 1_000_000_000_000_000n,
    });
    assert.equal(b2.priorityBidWei, 4_000_000_000_000_000n);

    // 3. maxTxCostWei - baseGasWei - l1DataFeeWei branch binds (0.005 - 0.0025 - 0.0005 = 0.002 ETH)
    const b3 = computeDynamicPriorityBidWei({
      netProfitWei: 20_000_000_000_000_000n,
      baseGasWei,
      l1DataFeeWei,
      gasUnits,
      maxPriorityCapWei: 40_000_000_000_000_000n,
      maxTxCostWei: 5_000_000_000_000_000n,
      bidShareBps: 5_000n,
      minNetProfitWei: 1_000_000_000_000_000n,
    });
    assert.equal(b3.priorityBidWei, 2_000_000_000_000_000n);
    assert.equal(b3.totalTxCostWei, 5_000_000_000_000_000n);

    // 4. Net-profit floor branch clamps priority bid so netProfitWei - priorityBidWei === minNetProfitWei
    const b4 = computeDynamicPriorityBidWei({
      netProfitWei: 1_200_000_000_000_000n,
      baseGasWei,
      l1DataFeeWei,
      gasUnits,
      maxPriorityCapWei: 40_000_000_000_000_000n,
      maxTxCostWei: 50_000_000_000_000_000n,
      bidShareBps: 5_000n, // 50% would be 0.0006 ETH, leaving only 0.0006 < 0.001 ETH floor!
      minNetProfitWei: 1_000_000_000_000_000n,
    });
    assert.equal(b4.feasible, true);
    assert.equal(b4.priorityBidWei, 200_000_000_000_000n);
    assert.equal(b4.netProfitAfterBidWei, 1_000_000_000_000_000n);

    // 5. Rejects when netProfitWei < minNetProfitWei or fixedGasCostWei > maxTxCostWei
    const rejNet = computeDynamicPriorityBidWei({
      netProfitWei: 900_000_000_000_000n,
      baseGasWei,
      l1DataFeeWei,
      gasUnits,
      minNetProfitWei: 1_000_000_000_000_000n,
    });
    assert.equal(rejNet.feasible, false);
    assert.equal(rejNet.reason, "NET_PROFIT_BELOW_MIN");

    const rejCap = computeDynamicPriorityBidWei({
      netProfitWei: 20_000_000_000_000_000n,
      baseGasWei,
      l1DataFeeWei,
      gasUnits,
      maxTxCostWei: 2_900_000_000_000_000n, // < 0.003 ETH fixed gas!
      minNetProfitWei: 1n,
    });
    assert.equal(rejCap.feasible, false);
    assert.equal(rejCap.reason, "FIXED_GAS_EXCEEDS_MAX_TX_COST");
  });
});
