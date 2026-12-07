// W68 review round 3 (PR #759): the flash sizer is eps-optimal and cheap on the hot path. Quote counts are
// asserted instead of wall time so CI stays deterministic. Offline only: pure BigInt quotes, no RPC, no keys.
import assert from "node:assert/strict";
import test from "node:test";
import {
  computeProfitShareBidWei,
  EPS_BPS,
  makeFluidSwapQuote,
  SEARCH_BUDGET,
  sizeFlashloan,
  STALL_SPLITS,
} from "../../flashloan_optimal_sizer.mjs";

const E6 = 10n ** 6n;
const E12 = 10n ** 12n;
const usd = (n) => n * E6;
const SMOOTH_QUOTES_PER_SOURCE = 400;

const counted = (quote) => {
  const fn = (x) => { fn.calls += 1; return quote(x); };
  fn.calls = 0;
  return fn;
};

// The owner's latency bench: a Fluid T1 smooth arb (3% premium leg), $2B flash capacity.
const fluid = makeFluidSwapQuote({
  curves: [
    { input: 2_600_000n * E12, output: 2_600_000n * E12, realOutput: 2_500_000n * E12 },
    { input: 2_600_000n * E12, output: 2_600_000n * E12, realOutput: 2_500_000n * E12 },
  ],
  feePpm: 100n, inputScale: E6, outputScale: E6,
});
const smooth = (b) => { const o = fluid(b); return o === null ? null : (o * 1003n) / 1000n; };
const bench = {
  gasUnits: 350_000n, baseFeePerGasWei: 10n ** 9n, l1DataFeeWei: 0n, weiNumerator: E12 / 3000n, weiDenominator: 1n,
  maxBorrow: usd(2_000_000_000n),
};
const cp = (x, rin, rout, fbps) => (x * (10_000n - fbps) * rout) / (rin * 10_000n + x * (10_000n - fbps));
const cpmm = (amt) => cp(cp(amt, 40_000_000n * E6, 13_000n * E12 * E6, 5n), 13_000n * E12 * E6, 41_000_000n * E6, 5n);

test("the search constants are pinned (the Rust port's w67max_kernels contract pins the same values)", () => {
  assert.equal(EPS_BPS, 1n);
  assert.equal(SEARCH_BUDGET, 2048);
  assert.equal(STALL_SPLITS, 128);
});

test("smooth single-peak curves stay within 400 quotes per source and keep the round-2 optimum", (t) => {
  const rows = [];
  const cases = [
    // Round 2 (e3c7b9af): 2,193 quotes for the same 7534527950 / 3288669996361330 wei.
    ["Fluid T1 arb, Morpho $2B", smooth, [{ kind: "MORPHO", provider: "0x01", capacity: usd(2_000_000_000n) }], 3_288_669_996_361_330n],
    ["Fluid T1 arb, Aave 5 bp $2B", smooth, [{ kind: "AAVE", provider: "0x03", capacity: usd(2_000_000_000n) }], null],
    ["CPMM audit cycle, Morpho $2B", cpmm, [{ kind: "MORPHO", provider: "0x01", capacity: usd(2_000_000_000n) }], null],
    ["Fluid T1 arb, Morpho 2^128 - 1", smooth, [{ kind: "MORPHO", provider: "0x01", capacity: (1n << 128n) - 1n }], 3_288_669_996_361_330n],
  ];
  for (const [name, quote, sources, net] of cases) {
    const q = counted(quote);
    const r = sizeFlashloan({ ...bench, maxBorrow: sources[0].capacity, quote: q, sources });
    assert.ok(r, name);
    assert.ok(q.calls <= SMOOTH_QUOTES_PER_SOURCE, `${name}: ${q.calls} quotes`);
    if (net !== null) assert.equal(r.netProfitWei, net, name);
    // A monotone-only bound cannot close a smooth peak, so the result says how far it is from certified.
    assert.ok(r.optimalityGapRaw > 0n, name);
    rows.push(`${name}: ${q.calls} quotes, borrow ${r.borrowAmount}, gap ${r.optimalityGapRaw} raw`);
  }
  t.diagnostic(rows.join(" | "));
});

test("three lenders share probes: dominated lenders cost no quotes, the others stay within 400 each", () => {
  const morpho = { kind: "MORPHO", provider: "0x01", capacity: usd(2_000_000_000n) };
  const one = counted(smooth);
  const single = sizeFlashloan({ ...bench, quote: one, sources: [morpho] });
  // Balancer (0 bp, smaller cap) and Aave (5 bp, smaller cap) can never net strictly more than Morpho.
  const three = counted(smooth);
  const shared = sizeFlashloan({ ...bench, quote: three, sources: [
    morpho, { kind: "BALANCER", provider: "0x02", capacity: usd(50_000_000n) },
    { kind: "AAVE", provider: "0x03", capacity: usd(500_000_000n) },
  ] });
  assert.deepEqual(shared, single);
  assert.equal(three.calls, one.calls);
  // Here every lender is searched (each deeper than the last): the result is the best per-lender plan.
  const sources = [
    { kind: "MORPHO", provider: "0x01", capacity: usd(5_000n) },
    { kind: "BALANCER", provider: "0x02", capacity: usd(6_000n) },
    { kind: "AAVE", provider: "0x03", capacity: usd(2_000_000_000n) },
  ];
  const all = counted(smooth);
  const best = sizeFlashloan({ ...bench, quote: all, sources });
  assert.ok(all.calls <= SMOOTH_QUOTES_PER_SOURCE * sources.length, `${all.calls} quotes`);
  const each = sources.map((s) => sizeFlashloan({ ...bench, quote: smooth, sources: [s] }));
  const top = each.reduce((a, b) => (b && (!a || b.netProfitWei > a.netProfitWei) ? b : a), null);
  assert.equal(best.source.kind, top.source.kind);
  assert.equal(best.borrowAmount, top.borrowAmount);
  assert.equal(best.netProfitWei, top.netProfitWei);
});

test("a closable bound certifies eps-optimality: optimalityGapRaw below eps, no lattice point beats it by eps", () => {
  // Steep ramp to a flat top at 100,000 (profit 1e8 raw, eps = 1e4 raw): the plateau closes at gap width < eps.
  const quote = (x) => x + 1000n * (x < 100_000n ? x : 100_000n);
  const cfg = {
    maxBorrow: 200_000n, gasUnits: 1000n, baseFeePerGasWei: 1n, l1DataFeeWei: 0n, weiNumerator: 1n, weiDenominator: 1n,
    sources: [{ kind: "MORPHO", capacity: 200_000n }],
  };
  const q = counted(quote);
  const r = sizeFlashloan({ ...cfg, quote: q });
  const best = quote(r.borrowAmount) - r.borrowAmount;
  const eps = best * EPS_BPS / 10_000n;
  assert.equal(r.borrowAmount, 100_000n);
  assert.equal(best, 100_000_000n);
  assert.ok(r.optimalityGapRaw > 0n && r.optimalityGapRaw < eps, `gap ${r.optimalityGapRaw} vs eps ${eps}`);
  for (let x = 1n; x <= 200_000n; x++) assert.ok(quote(x) - x < best + eps);
  assert.ok(q.calls <= 100, `${q.calls} quotes`);
});

test("invariants: within min(capacity, maxBorrow), never a failed-quote size, net > 0, share bid unchanged", () => {
  let state = 0x2545f4914f6cdd1dn;
  const rand = (n) => {
    state ^= (state << 13n) & 0xffffffffffffffffn;
    state ^= state >> 7n;
    state ^= (state << 17n) & 0xffffffffffffffffn;
    return state % n;
  };
  let sized = 0;
  for (let trial = 0; trial < 200; trial++) {
    const capacity = 1n + rand(1n << 40n);
    const maxBorrow = 1n + rand(1n << 40n);
    const peak = 1n + rand(1n << 36n);
    const hole = 2n + rand(9n);
    // A concave bump with failed quotes sprinkled through it (a route that cannot fill some sizes).
    const quote = (x) => {
      if (x % hole === 1n) return null;
      return x + (x < peak ? x / 200n : peak / 200n - (x - peak) / 100n > 0n ? peak / 200n - (x - peak) / 100n : 0n);
    };
    const cfg = {
      quote, maxBorrow, gasUnits: 10n, baseFeePerGasWei: 1n, l1DataFeeWei: 0n, weiNumerator: 1n, weiDenominator: 1n,
      maxPriorityCapWei: 1n + rand(1_000_000n), bidShareBps: rand(10_001n), minNetProfitWei: rand(50n),
      sources: [{ kind: "MORPHO", capacity }, { kind: "AAVE", capacity: capacity * 2n }],
    };
    const r = sizeFlashloan(cfg);
    if (r === null) continue;
    const cap = r.source.capacity < maxBorrow ? r.source.capacity : maxBorrow;
    assert.ok(r.borrowAmount >= 1n && r.borrowAmount <= cap, `trial ${trial}`);
    assert.notEqual(quote(r.borrowAmount), null, `trial ${trial}`);
    assert.ok(r.netProfitWei > 0n, `trial ${trial}`);
    assert.equal(r.priorityBidWei,
      computeProfitShareBidWei(r.netProfitWei, cfg.maxPriorityCapWei, cfg.bidShareBps, cfg.minNetProfitWei), `trial ${trial}`);
    assert.ok(r.optimalityGapRaw >= 0n);
    sized += 1;
  }
  assert.ok(sized > 100, `only ${sized} sized trials`);
});
