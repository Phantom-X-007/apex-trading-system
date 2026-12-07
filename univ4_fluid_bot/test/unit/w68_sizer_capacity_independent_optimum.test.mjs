// W68: the flash sizer finds the true optimum independent of the flash source's capacity.
// Offline only: pure BigInt quotes (the bot's own UniV4 multi-tick and Fluid DEX T1 quoters), no RPC, no keys.
import assert from "node:assert/strict";
import test from "node:test";
import {
  makeFluidSwapQuote,
  makeUniV4MultiTickQuote,
  sizeFlashloan,
  tickToSqrtPriceX96,
} from "../../flashloan_optimal_sizer.mjs";
import { legacyGridSizeFlashloan } from "../fixtures/legacy_grid_sizer.mjs";

const E6 = 10n ** 6n;
const E12 = 10n ** 12n;
const E18 = 10n ** 18n;
const usd = (n) => n * E6; // USDC, 6 decimals: the borrowed and repaid token

// Leg 1: UniV4 USDC (token0) -> USDT (token1) at tick 60, so USDT is ~0.6% cheap there.
const v4Pool = { sqrtPriceX96: tickToSqrtPriceX96(60n), liquidity: 89n * E12, feePpm: 100n, zeroForOne: true };
// Leg 2: deep Fluid DEX T1 USDT -> USDC (two curves, 12-decimal adjusted reserves).
const fluidLeg = makeFluidSwapQuote({
  curves: [
    { input: 6_000_000_000n * E12, output: 6_000_000_000n * E12, realOutput: 5_000_000_000n * E12 },
    { input: 4_000_000_000n * E12, output: 4_000_000_000n * E12, realOutput: 3_000_000_000n * E12 },
  ],
  feePpm: 100n, inputScale: E6, outputScale: E6,
});
const chain = (first, second) => (x) => {
  const mid = first(x);
  return mid === null ? null : second(mid);
};
const cycleQuote = chain(makeUniV4MultiTickQuote(v4Pool), fluidLeg);

const common = {
  maxBorrow: 10n ** 30n, gasUnits: 400_000n, baseFeePerGasWei: 10n ** 9n, l1DataFeeWei: 0n,
  weiNumerator: E12 / 3000n, weiDenominator: 1n, // 1 USDC unit = 1e12/3000 wei (ETH at $3,000)
};
const morpho = (capacity) => [{ kind: "MORPHO", provider: "0x01", capacity }];
const rawProfit = (quote, x, feeBps = 0n) => {
  const out = quote(x);
  // Aave's 5 bp fee rounds half up; the 0 bp sources repay exactly the borrow.
  return out === null ? null : out - x - (feeBps === 0n ? 0n : (x * feeBps + 5_000n) / 10_000n);
};

/** Independent reference: nested dense scans of [1, hi] (1,001 points per level) down to one token unit. */
function referenceOptimum(quote, hi, feeBps = 0n) {
  let lo = 1n;
  let top = hi;
  let best = { x: 0n, p: null };
  for (;;) {
    const step = (top - lo) / 1000n > 1n ? (top - lo) / 1000n : 1n;
    for (let x = lo; x <= top; x += step) {
      const p = rawProfit(quote, x, feeBps);
      if (p !== null && (best.p === null || p > best.p)) best = { x, p };
    }
    if (step === 1n) return best;
    lo = best.x > 2n * step ? best.x - 2n * step : 1n;
    top = best.x + 2n * step < hi ? best.x + 2n * step : hi;
  }
}

const OPT = referenceOptimum(cycleQuote, usd(1_000_000n));

test("fixture sanity: the V4 -> Fluid cycle has an interior optimum near $255k", () => {
  assert.ok(OPT.x > usd(200_000n) && OPT.x < usd(300_000n), `optimum ${OPT.x}`);
  assert.ok(OPT.p > usd(700n));
});

test("a $2B source now returns the optimum (old grid: $488k lot, most of the profit lost)", () => {
  const cap = usd(2_000_000_000n);
  const legacy = legacyGridSizeFlashloan({ ...common, quote: cycleQuote, sources: morpho(cap) });
  const fresh = sizeFlashloan({ ...common, quote: cycleQuote, sources: morpho(cap) });
  assert.ok(fresh, "new search must size the opportunity");
  assert.ok(rawProfit(cycleQuote, fresh.borrowAmount) >= OPT.p - 4n);
  assert.ok(legacy.borrowAmount >= usd(488_000n), "the old 4,096-lot grid starts at $488k");
  assert.ok(fresh.netProfitWei > legacy.netProfitWei * 5n);
});

test("the audit's CPMM curve: old grid returns nothing at $2B, new search finds the ~$238k optimum", () => {
  const cp = (x, rin, rout, fbps) => (x * (10_000n - fbps) * rout) / (rin * 10_000n + x * (10_000n - fbps));
  const A = { rin: 40_000_000n * E6, rout: 13_000n * E18 };
  const B = { rin: 13_000n * E18, rout: 41_000_000n * E6 };
  const quote = (amt) => cp(cp(amt, A.rin, A.rout, 5n), B.rin, B.rout, 5n);
  const cap = usd(2_000_000_000n);
  assert.equal(legacyGridSizeFlashloan({ ...common, quote, sources: morpho(cap) }), null);
  const fresh = sizeFlashloan({ ...common, quote, sources: morpho(cap) });
  const ref = referenceOptimum(quote, usd(1_000_000n));
  assert.ok(ref.x > usd(230_000n) && ref.x < usd(245_000n), `audit optimum ${ref.x}`);
  assert.ok(rawProfit(quote, fresh.borrowAmount) >= ref.p - 4n);
});

test("optimum found within tolerance for capacities from 10x to 10,000x the optimum, never above capacity", (t) => {
  const rows = [];
  for (const mult of [10n, 100n, 1_000n, 10_000n]) {
    const cap = OPT.x * mult;
    let quotes = 0;
    const quote = (x) => { quotes += 1; return cycleQuote(x); };
    const fresh = sizeFlashloan({ ...common, quote, sources: morpho(cap) });
    const legacy = legacyGridSizeFlashloan({ ...common, quote: cycleQuote, sources: morpho(cap) });
    assert.ok(fresh.borrowAmount <= cap);
    // Profit within 4 raw units ($0.000004) of the dense reference; size within 0.1% of it.
    assert.ok(rawProfit(cycleQuote, fresh.borrowAmount) >= OPT.p - 4n, `${mult}x profit`);
    const gap = fresh.borrowAmount > OPT.x ? fresh.borrowAmount - OPT.x : OPT.x - fresh.borrowAmount;
    assert.ok(gap * 1000n <= OPT.x, `${mult}x size ${fresh.borrowAmount} vs ${OPT.x}`);
    // A smooth peak never closes the monotone bound; round 3 stops it STALL_SPLITS splits after the
    // golden-section refine (round 2 spent the whole 2,048-split budget here).
    assert.ok(quotes <= 400, `${mult}x used ${quotes} quotes`);
    assert.ok(fresh.netProfitWei >= (legacy?.netProfitWei ?? 0n));
    rows.push(`${mult}x cap: new ${fresh.borrowAmount} (${quotes} quotes) old ${legacy?.borrowAmount ?? "null"}`);
  }
  t.diagnostic(rows.join(" | "));
});

test("a V4 curve whose quote fails past its verified ticks returns the best quotable size", () => {
  // Two verified initialized ticks, then the price limit at tick 52: the route can only fill ~$36k,
  // far below the ~$253k optimum, and every larger size quotes null.
  const covered = makeUniV4MultiTickQuote({
    ...v4Pool,
    ticks: [{ tick: 58n, liquidityNet: -10n * E12 }, { tick: 55n, liquidityNet: -5n * E12 }],
    sqrtPriceLimitX96: tickToSqrtPriceX96(52n) + 1n,
  });
  const quote = chain(covered, fluidLeg);
  let lo = 1n;
  let hi = usd(2_000_000_000n);
  while (lo + 1n < hi) {
    const mid = (lo + hi) / 2n;
    if (quote(mid) === null) hi = mid; else lo = mid;
  }
  const frontier = lo;
  assert.ok(frontier < usd(60_000n) && quote(frontier + 1n) === null);
  for (const cap of [usd(100_000_000n), usd(1_000_000_000n), usd(2_000_000_000n)]) {
    const fresh = sizeFlashloan({ ...common, quote, sources: morpho(cap) });
    assert.ok(fresh, "a quote failure past the ticks must cap the search, not drop the opportunity");
    // Rounding makes the last raw units a plateau: the smallest amount with the frontier's profit wins the tie.
    assert.ok(fresh.borrowAmount <= frontier && fresh.borrowAmount >= frontier - 1_000n, `${fresh.borrowAmount}`);
    assert.ok(rawProfit(quote, fresh.borrowAmount) >= rawProfit(quote, frontier));
  }
});

test("a capacity below the optimum returns the capacity; an explicit lotSize stays on its lattice", () => {
  const small = sizeFlashloan({ ...common, quote: cycleQuote, sources: morpho(usd(100_000n)) });
  assert.ok(small.borrowAmount <= usd(100_000n) && small.borrowAmount >= usd(100_000n) - 16n);
  const lot = usd(1_000n);
  // 2,000,000 lots: the old grid refused this (> 4,096 lots); the new search sizes it.
  assert.throws(() => legacyGridSizeFlashloan({ ...common, quote: cycleQuote, lotSize: lot, sources: morpho(usd(2_000_000_000n)) }),
    /maximum number of borrow lots/);
  const lotted = sizeFlashloan({ ...common, quote: cycleQuote, lotSize: lot, sources: morpho(usd(2_000_000_000n)) });
  assert.equal(lotted.borrowAmount % lot, 0n);
  assert.equal(lotted.lotSize, lot);
  assert.ok(lotted.borrowAmount + lot > OPT.x - lot && lotted.borrowAmount < OPT.x + 2n * lot);
});

test("per-source fees and best-net source selection are unchanged (0 bp Morpho/Balancer/V4, 5 bp Aave)", () => {
  const sources = [
    { kind: "AAVE", provider: "0x03", capacity: usd(2_000_000_000n) },
    { kind: "BALANCER", provider: "0x02", capacity: usd(120_000n) },
    { kind: "UNIV4", provider: "0x04", capacity: usd(50_000n) },
  ];
  const fresh = sizeFlashloan({ ...common, quote: cycleQuote, sources });
  const aaveOnly = sizeFlashloan({ ...common, quote: cycleQuote, sources: [sources[0]] });
  // The deep 5 bp Aave source at its own optimum nets more than the capped 0 bp sources.
  assert.equal(fresh.source.kind, "AAVE");
  // Same plan; only the certified gap differs (the other sources' probes tighten it).
  const { optimalityGapRaw: gapAll, ...plan } = fresh;
  const { optimalityGapRaw: gapAave, ...aavePlan } = aaveOnly;
  assert.deepEqual(plan, aavePlan);
  assert.ok(gapAll <= gapAave);
  assert.equal(fresh.flashFee, (fresh.borrowAmount * 5n + 5_000n) / 10_000n);
  const aaveRef = referenceOptimum(cycleQuote, usd(1_000_000n), 5n);
  assert.ok(rawProfit(cycleQuote, fresh.borrowAmount, 5n) >= aaveRef.p - 4n);
  // Return shape is unchanged.
  const legacy = legacyGridSizeFlashloan({ ...common, quote: cycleQuote, sources });
  assert.deepEqual(Object.keys(fresh).sort(), [...Object.keys(legacy), "optimalityGapRaw"].sort());
});

test("never worse than the old 4,096-lot grid on the existing fixtures and the capacity sweep", () => {
  const fixtures = [];
  // w67 exhaustive fixture (rounded swap, Aave fee, both gas costs, cost caps).
  const q800 = (n) => n * 2200n / (1000n + n);
  fixtures.push({
    quote: q800, maxBorrow: 800n, gasUnits: 3n, baseFeePerGasWei: 1n, l1DataFeeWei: 2n,
    weiNumerator: 1n, weiDenominator: 1n, maxPriorityCapWei: 100n, maxTxCostWei: 30n, rollingBudgetWei: 22n,
    bidShareBps: 5000n, sources: [{ kind: "AAVE", capacity: 800n, feeBps: 5n }, { kind: "BALANCER", capacity: 1n, feeBps: 0n }],
  });
  // w67 P1 fixture: deep 5 bp lender vs shallow 0 bp lender.
  const qp1 = (x) => x + (x / 100n) - (x * x) / (2000n * E18);
  const p1 = {
    quote: qp1, maxBorrow: 1000n * E18, gasUnits: 300_000n, baseFeePerGasWei: 1_000_000_000n, l1DataFeeWei: 0n,
    weiNumerator: 1n, weiDenominator: 1n, maxPriorityCapWei: E18, maxTxCostWei: E18, rollingBudgetWei: E18, bidShareBps: 5000n,
  };
  fixtures.push({ ...p1, sources: [{ kind: "UNIV4", capacity: E18, feeBps: 0n }] });
  fixtures.push({ ...p1, sources: [{ kind: "UNIV4", capacity: E18, feeBps: 0n }, { kind: "AAVE", capacity: 1000n * E18, feeBps: 5n }] });
  // w67max multi-tick fixture: 5% liquidation bonus through the single-tick and 4-tick V4 pools, 500e18 V4 source.
  const s0 = tickToSqrtPriceX96(20n);
  const v4Base = { sqrtPriceX96: s0, liquidity: 20n * E18, feePpm: 500n, zeroForOne: true };
  const singleV4 = makeUniV4MultiTickQuote({ ...v4Base, tick: 20n, spacing: 60n });
  const multiV4 = makeUniV4MultiTickQuote({
    ...v4Base,
    ticks: [
      { tick: 0n, liquidityNet: -40n * E18 }, { tick: -60n, liquidityNet: -60n * E18 },
      { tick: -120n, liquidityNet: -40n * E18 }, { tick: -180n, liquidityNet: 40n * E18 },
    ],
    sqrtPriceLimitX96: tickToSqrtPriceX96(-240n) + 1n,
  });
  const bonus = (q, pct) => (x) => q((x * pct) / 100n);
  const w67max = {
    maxBorrow: 500n * E18, gasUnits: 250_000n, baseFeePerGasWei: 1_000_000_000n, l1DataFeeWei: 0n,
    weiNumerator: 1n, weiDenominator: 1n, bidShareBps: 5000n,
  };
  for (const q of [singleV4, multiV4]) {
    fixtures.push({ ...w67max, quote: bonus(q, 105n), sources: [{ kind: "UNIV4", capacity: 500n * E18, feeBps: 0n }] });
  }
  // w67max split-exit fixture's Fluid T1 pool with its 6% bonus, 100e18 Morpho source.
  const fluidSmall = makeFluidSwapQuote({
    curves: [
      { input: 60n * E12, output: 60n * E12, realOutput: 45n * E12 },
      { input: 40n * E12, output: 40n * E12, realOutput: 35n * E12 },
    ],
    feePpm: 500n, inputScale: E18, outputScale: E18,
  });
  fixtures.push({ ...w67max, maxBorrow: 100n * E18, quote: bonus(fluidSmall, 106n),
    sources: [{ kind: "MORPHO", capacity: 100n * E18, feeBps: 0n }] });
  // The V4 -> Fluid cycle across the capacity sweep.
  for (const cap of [usd(100_000n), usd(1_000_000n), usd(100_000_000n), usd(1_000_000_000n), usd(2_000_000_000n)]) {
    fixtures.push({ ...common, quote: cycleQuote, sources: morpho(cap) });
  }
  for (const [i, cfg] of fixtures.entries()) {
    const legacy = legacyGridSizeFlashloan(cfg);
    const fresh = sizeFlashloan(cfg);
    if (legacy === null) continue;
    assert.ok(fresh, `fixture ${i}: new search lost an opportunity the old grid sized`);
    assert.ok(fresh.netProfitWei >= legacy.netProfitWei, `fixture ${i}: ${fresh.netProfitWei} < ${legacy.netProfitWei}`);
  }
});
