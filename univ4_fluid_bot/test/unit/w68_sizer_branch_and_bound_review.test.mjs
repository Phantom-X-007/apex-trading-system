// W68 review round (PR #759): the flash sizer must find the optimum of any monotone quote, not only concave
// ones. Each case below failed on the geometric-seed + golden-section head (bdcfb547) and passes with the
// branch-and-bound search. Offline only: pure BigInt quotes and a mocked multicall, no network, no keys.
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { functionSelector } from "../../../keepers_evm/evm_live_signer.mjs";
import { getDy } from "../../../stablecoin_depeg_bot/stableswap_math.mjs";
import { aggregateFluidBranchCascade } from "../../fluid_live_discovery.mjs";
import { makeFluidSwapQuote, sizeFlashloan } from "../../flashloan_optimal_sizer.mjs";
import { loadRunnerConfig, runScanOnce } from "../../univ4_fluid_runner.mjs";
import { padAddress, padUint256, ZERO_ADDRESS } from "../../rpc_safety.mjs";
import { legacyGridSizeFlashloan } from "../fixtures/legacy_grid_sizer.mjs";

const E6 = 10n ** 6n;
const E12 = 10n ** 12n;
const E18 = 10n ** 18n;
const usd = (n) => n * E6;
const MAX_U128 = (1n << 128n) - 1n;
// Documented per-source worst case: 128 capacity probes + 129 seeds + 2 refines of 192 + 2,048 splits.
const QUOTE_BOUND = 2_689;

const counted = (quote) => {
  const fn = (x) => { fn.calls += 1; return quote(x); };
  fn.calls = 0;
  return fn;
};

/** Exact reference on a small lattice: max raw profit, smallest amount on ties, net after gas. */
function denseOptimum({ quote, maxBorrow, sources, gasUnits, baseFeePerGasWei, l1DataFeeWei }) {
  const cap = sources[0].capacity < maxBorrow ? sources[0].capacity : maxBorrow;
  let best = null;
  for (let x = 1n; x <= cap; x++) {
    const out = quote(x);
    if (out === null) continue;
    const profit = out - x;
    if (best === null || profit > best.profit) best = { x, profit };
  }
  const net = best === null ? null : best.profit - (gasUnits * baseFeePerGasWei + l1DataFeeWei);
  return best === null || net <= 0n ? null : { borrowAmount: best.x, netProfitWei: net };
}

// ---------------------------------------------------------------------------------------------- Fluid cascade
const cascadeBranches = [
  { branchId: 3n, topTick: 500n, minimaTick: 460n, debtAmt: usd(140_000n), colAmt: usd(142_100n) },
  { branchId: 2n, topTick: 410n, minimaTick: 370n, debtAmt: usd(80_000n), colAmt: usd(88_800n) },
  { branchId: 1n, topTick: 360n, minimaTick: 330n, debtAmt: usd(130_000n), colAmt: usd(130_650n) },
];
// The runner's liquidateCollateralOut (univ4_fluid_runner.mjs): debt absorbed branch by branch.
function cascadeCollateralOut(cascade, borrow) {
  let rem = borrow;
  let col = 0n;
  for (const b of cascade.cascadeBranches) {
    if (rem === 0n) break;
    if (b.absorbedDebtAmt <= 0n) continue;
    if (rem >= b.absorbedDebtAmt) { col += b.absorbedColAmt; rem -= b.absorbedDebtAmt; }
    else { col += (rem * b.absorbedColAmt) / b.absorbedDebtAmt; rem = 0n; }
  }
  return rem === 0n ? col : null;
}

test("Fluid 3-branch cascade into a Fluid T1 pool: global optimum at the bonus branch edge (head kept a 27% local peak)", () => {
  const cascade = aggregateFluidBranchCascade({ ceilingDebtAmt: usd(350_000n), ceilingColAmt: usd(361_550n),
    branches: cascadeBranches, liquidationPenaltyBps: 500n });
  const pool = makeFluidSwapQuote({
    curves: [
      { input: 2_600_000n * E12, output: 2_600_000n * E12, realOutput: 2_500_000n * E12 },
      { input: 2_600_000n * E12, output: 2_600_000n * E12, realOutput: 2_500_000n * E12 },
    ],
    feePpm: 100n, inputScale: E6, outputScale: E6,
  });
  const quote = (b) => { const c = cascadeCollateralOut(cascade, b); return c === null ? null : pool(c); };
  const cfg = {
    maxBorrow: cascade.debtAmt, gasUnits: 350_000n, baseFeePerGasWei: 10n ** 9n, l1DataFeeWei: 0n,
    weiNumerator: E12 / 3000n, weiDenominator: 1n,
    sources: [{ kind: "MORPHO", provider: "0x01", capacity: usd(2_000_000_000n) }],
  };
  const q = counted(quote);
  const fresh = sizeFlashloan({ ...cfg, quote: q });
  const legacy = legacyGridSizeFlashloan({ ...cfg, quote });
  // Head bdcfb547: $38,024.88 borrow, 93723506905926493 wei. Legacy grid: $219,946.29, 353300423313016243 wei.
  assert.ok(fresh.netProfitWei >= legacy.netProfitWei, `${fresh.netProfitWei} < legacy ${legacy.netProfitWei}`);
  assert.equal(fresh.borrowAmount, 219_999_999_991n);
  assert.equal(fresh.netProfitWei, 353_614_432_646_035_567n);
  // The bound closed: no lattice point within +-2,000 raw units beats it, and the dense $100 grid does not either.
  for (let x = fresh.borrowAmount - 2_000n; x <= fresh.borrowAmount + 2_000n; x++) {
    assert.ok(quote(x) - x <= quote(fresh.borrowAmount) - fresh.borrowAmount);
  }
  for (let x = usd(100n); x <= cascade.debtAmt; x += usd(100n)) {
    assert.ok(quote(x) - x <= quote(fresh.borrowAmount) - fresh.borrowAmount, `$100 grid point ${x}`);
  }
  assert.ok(q.calls <= QUOTE_BOUND, `${q.calls} quotes`);
});

test("runScanOnce: both cascade vaults are sized at the bonus branch edge (head dropped one and kept $378 of the other)", async () => {
  const addr = (n) => `0x${n.toString(16).padStart(40, "0")}`;
  const words = (...ws) => `0x${ws.map((w) => typeof w === "string" && w.length === 42 ? padAddress(w)
    : padUint256(BigInt.asUintN(256, BigInt(w)))).join("")}`;
  const [vault1, vaultResolver, dexResolver, fluidDex, manager, view, morpho] = [0x11, 0x12, 0x13, 0x14, 0x15, 0x16, 0x17].map(addr);
  const vault2 = addr(0x18);
  const [usdc, usdt] = [addr(0x20), addr(0x21)];
  const nowMs = 1_800_000_005_000;
  const asStrings = (bs) => bs.map((b) => Object.fromEntries(Object.entries(b).map(([k, v]) => [k, v.toString()])));
  const branches1 = asStrings([{ ...cascadeBranches[0], colAmt: usd(140_000n) }, cascadeBranches[1], cascadeBranches[2]]);
  const branches2 = asStrings(cascadeBranches);
  const casc1 = aggregateFluidBranchCascade({ ceilingDebtAmt: usd(350_000n), ceilingColAmt: usd(359_450n),
    branches: branches1, liquidationPenaltyBps: 500n });
  const casc2 = aggregateFluidBranchCascade({ ceilingDebtAmt: usd(350_000n), ceilingColAmt: usd(361_550n),
    branches: branches2, liquidationPenaltyBps: 500n });
  const liquidation = (c, req) => req === 0n || req >= c.debtAmt ? [c.debtAmt, c.colAmt] : [req, cascadeCollateralOut(c, req)];
  const R_ADJ = 3_500_000n * E12;
  const REAL_ADJ = 3_400_000n * E12;
  const fluidSim = makeFluidSwapQuote({
    curves: [{ input: R_ADJ, output: R_ADJ, realOutput: REAL_ADJ }, { input: R_ADJ, output: R_ADJ, realOutput: REAL_ADJ }],
    feePpm: 100n, inputScale: E6, outputScale: E6,
  });
  const reserves = words(fluidDex, usdc, usdt, 100n, 10n ** 27n, REAL_ADJ, REAL_ADJ, R_ADJ, R_ADJ, 0n, 0n,
    REAL_ADJ, REAL_ADJ, R_ADJ, R_ADJ, 0n, 0n);
  const sel = (sig) => functionSelector(sig);
  const rpc = {
    async call(method) {
      if (method === "eth_chainId") return "0x1";
      return { number: "0x100", hash: `0x${"ab".repeat(32)}`, timestamp: `0x${BigInt(nowMs / 1000).toString(16)}`,
        baseFeePerGas: "0x3b9aca00" };
    },
    async multicall3(batch) {
      return batch.map(({ target, callData }) => {
        const s = callData.slice(0, 10);
        const w = callData.slice(10).match(/.{64}/g) ?? [];
        if (target === vaultResolver && s === sel("getVaultLiquidation(address,uint256)")) {
          const v = `0x${w[0].slice(24)}`;
          const [d, c] = liquidation(v === vault1 ? casc1 : casc2, BigInt(`0x${w[1]}`));
          return { success: true, returnData: words(v, usdc, usdt, ZERO_ADDRESS, ZERO_ADDRESS, d, c, 0n, 0n, 0n) };
        }
        if (target === vaultResolver && s === sel("getVaultState(address)")) {
          return { success: true, returnData: words(10n, 500n, 3n, 3n, usd(500_000n), usd(600_000n), 0n, 330n, E12, 0n,
            usd(350_000n), 1n, 330n) };
        }
        if (target === vaultResolver && s === sel("getVaultVariables2Raw(address)")) return { success: true, returnData: words(500n << 72n) };
        if (target === view && s === sel("poolManager()")) return { success: true, returnData: words(manager) };
        if (target === dexResolver && s === sel("getPoolReservesAdjusted(address)")) return { success: true, returnData: reserves };
        if (target === dexResolver && s === sel("estimateSwapIn(address,bool,uint256,uint256)")) {
          const out = fluidSim(BigInt(`0x${w[2]}`));
          return out === null ? { success: false, returnData: "0x" } : { success: true, returnData: words(out) };
        }
        if ((target === usdc || target === usdt) && s === sel("decimals()")) return { success: true, returnData: words(6n) };
        if (target === usdc && s === sel("balanceOf(address)")) return { success: true, returnData: words(usd(2_000_000_000n)) };
        throw new Error(`unhandled ${target} ${s}`);
      });
    },
  };
  const stateDir = fs.mkdtempSync(path.join(os.tmpdir(), "w68-sizer-bnb-"));
  try {
    const discovery = {
      chainId: 1, vaultResolver, vaults: [vault1, vault2], poolManager: manager, stateView: view,
      dexReservesResolver: dexResolver, fluidPools: [fluidDex],
      flashSources: [{ kind: "MORPHO", provider: morpho, token: usdc }],
      vaultBranches: { [vault1]: branches1, [vault2]: branches2 },
      gasUnits: "350000", topK: 4,
      tokenWei: { [usdc]: { numerator: (E12 / 3000n).toString(), denominator: "1" } },
    };
    const env = { UNIV4_FLUID_LIVE_ARMED: "0", UNIV4_FLUID_DISCOVERY_JSON: JSON.stringify(discovery),
      UNIV4_RPC_URLS: "http://127.0.0.1:8545" };
    const res = await runScanOnce({ config: loadRunnerConfig(env, { stateDir }), env, rpc, now: () => nowMs, inputs: {} });
    const top = res.status.discovery.top;
    assert.deepEqual(res.status.discovery.failures, []);
    // The same sizing through the frozen 4,096-lot grid (gas 350k x 1 gwei, no L1 fee on chain 1).
    const legacyNet = (casc) => legacyGridSizeFlashloan({
      quote: (b) => { const c = cascadeCollateralOut(casc, b); return c === null ? null : fluidSim(c); },
      maxBorrow: casc.debtAmt, gasUnits: 350_000n, baseFeePerGasWei: 10n ** 9n, l1DataFeeWei: 0n,
      weiNumerator: E12 / 3000n, weiDenominator: 1n, sources: [{ kind: "MORPHO", provider: morpho, capacity: usd(2_000_000_000n) }],
    }).netProfitWei;
    for (const [vault, casc] of [[vault1, casc1], [vault2, casc2]]) {
      const row = top.find((r) => r.opportunityId.includes(vault));
      assert.ok(row, `vault ${vault} must be sized (head bdcfb547 dropped ${vault1})`);
      assert.ok(BigInt(row.netProfitWei) >= legacyNet(casc), `${vault}: ${row.netProfitWei} < legacy ${legacyNet(casc)}`);
      assert.ok(BigInt(row.borrowAmount) > usd(219_000n) && BigInt(row.borrowAmount) <= usd(220_000n));
    }
  } finally {
    fs.rmSync(stateDir, { recursive: true, force: true });
  }
});

// ------------------------------------------------------------------------------------------ Curve off-peg cycle
test("Curve StableSwap-NG off-peg cycle with its peak inside a 2x octave gap is sized (head returned null)", () => {
  const xp = [2_000_000n * E18, 8_000_000n * E18];
  const [amp, fee, offpeg] = [100_000n, 100_000_000n, 100_000_000_000n];
  const v2In = 10n ** 36n;
  // V2 return leg priced between the average Curve rate at the 2^81 / 2^82 seeds (2.42M / 4.84M) and its peak near
  // 4.5M, so the only profitable sizes sit inside that octave gap (review P1-1a).
  const v2Out = 1_009_798_040_374_237_068_391_070_668_660_172_820n;
  const quote = (dx) => {
    if (dx === 0n) return 0n;
    try {
      const dy = getDy(0, 1, dx, xp, amp, fee, offpeg);
      return (dy * v2Out) / (v2In + dy);
    } catch {
      return null;
    }
  };
  const cfg = {
    maxBorrow: 20_000_000n * E18, gasUnits: 350_000n, baseFeePerGasWei: 10n ** 9n, l1DataFeeWei: 0n,
    weiNumerator: 1n, weiDenominator: 3000n, sources: [{ kind: "BALANCER", capacity: 20_000_000n * E18 }],
  };
  const both = [1n << 81n, 1n << 82n].map((x) => quote(x) - x);
  assert.ok(both.every((p) => p <= 0n), "fixture: both bracketing seeds lose");
  const q = counted(quote);
  const fresh = sizeFlashloan({ ...cfg, quote: q });
  const legacy = legacyGridSizeFlashloan({ ...cfg, quote });
  assert.ok(legacy && fresh, "head bdcfb547 returned null here; the legacy grid nets 7833354622793763 wei");
  assert.ok(fresh.netProfitWei >= legacy.netProfitWei);
  assert.ok(fresh.borrowAmount > 1n << 81n && fresh.borrowAmount < 1n << 82n);
  assert.ok(q.calls <= QUOTE_BOUND, `${q.calls} quotes`);
});

// ------------------------------------------------------------------------------------------ small exact cases
const small = {
  maxBorrow: 100_000n, gasUnits: 10n, baseFeePerGasWei: 1n, l1DataFeeWei: 0n, weiNumerator: 1n, weiDenominator: 1n,
  sources: [{ kind: "MORPHO", capacity: 100_000n }],
};

test("dust zero-profit plateau on [1, 1024], peak at 1536: exact (head returned null, legacy 1525 / 491)", () => {
  const quote = (x) => x <= 1024n ? x : x <= 1536n ? 1024n + 2n * (x - 1024n) : 2048n;
  const fresh = sizeFlashloan({ ...small, quote });
  assert.equal(fresh.borrowAmount, 1536n);
  assert.equal(fresh.netProfitWei, 502n);
  assert.ok(fresh.netProfitWei > legacyGridSizeFlashloan({ ...small, quote }).netProfitWei);
});

test("flat profit plateau before a later peak: exact (head kept 2048 / 90, legacy 3500 / 640)", () => {
  const quote = (x) => x + (x <= 2048n ? x * 100n / 2048n : x <= 3000n ? 100n
    : x <= 3500n ? 100n + (x - 3000n) * 550n / 500n
      : x <= 4096n ? 650n - (x - 3500n) * 590n / 596n
        : x <= 8192n ? 60n - (x - 4096n) * 60n / 4096n : 0n);
  for (let x = 1n; x < 9_000n; x++) assert.ok(quote(x + 1n) >= quote(x), "fixture: quote is monotone");
  const fresh = sizeFlashloan({ ...small, quote });
  assert.equal(fresh.borrowAmount, 3500n);
  assert.equal(fresh.netProfitWei, 640n);
});

test("every seed loses, the only profit sits inside (1024, 2048): exact (head returned null)", () => {
  const quote = (x) => {
    const base = x - (x + 99n) / 100n; // a 1% loss everywhere
    if (x <= 1100n || x >= 1900n) return base;
    return base + (x - 1100n < 1900n - x ? x - 1100n : 1900n - x) / 10n;
  };
  for (let i = 1n; i <= 100_000n; i <<= 1n) assert.ok(quote(i) - i < 0n, "fixture: every seed loses");
  const fresh = sizeFlashloan({ ...small, quote });
  const dense = denseOptimum({ ...small, maxBorrow: 4_096n, quote });
  assert.deepEqual({ borrowAmount: fresh.borrowAmount, netProfitWei: fresh.netProfitWei }, dense);
  assert.equal(fresh.borrowAmount, 1500n);
  assert.equal(fresh.netProfitWei, 15n);
});

test("randomized monotone quotes on small lattices: exact dense optimum, never below the legacy grid", () => {
  let state = 0x9e3779b97f4a7c15n;
  const rand = (n) => { // xorshift64, deterministic
    state ^= (state << 13n) & 0xffffffffffffffffn;
    state ^= state >> 7n;
    state ^= (state << 17n) & 0xffffffffffffffffn;
    return state % n;
  };
  let sized = 0;
  for (let trial = 0; trial < 300; trial++) {
    const cap = 2n + rand(1_500n);
    // Monotone piecewise-linear quote: random non-negative slopes (0 to 3 per unit, in quarters) on random breaks.
    const breaks = [0n];
    while (breaks.at(-1) < cap + 1n) breaks.push(breaks.at(-1) + 1n + rand(cap / 3n + 1n));
    const slopes = breaks.map(() => rand(13n));
    const outs = [0n];
    for (let x = 1n; x <= cap; x++) {
      let seg = 0;
      while (breaks[seg + 1] <= x) seg++;
      outs.push(outs.at(-1) + slopes[seg]);
    }
    const quote = (x) => outs[Number(x)] / 4n;
    const cfg = { ...small, maxBorrow: cap, gasUnits: 1n + rand(20n), sources: [{ kind: "MORPHO", capacity: cap }] };
    const fresh = sizeFlashloan({ ...cfg, quote });
    const dense = denseOptimum({ ...cfg, quote });
    const legacy = legacyGridSizeFlashloan({ ...cfg, quote });
    assert.deepEqual(fresh && { borrowAmount: fresh.borrowAmount, netProfitWei: fresh.netProfitWei }, dense, `trial ${trial}`);
    assert.ok((fresh?.netProfitWei ?? 0n) >= (legacy?.netProfitWei ?? 0n), `trial ${trial}`);
    if (fresh) sized += 1;
  }
  assert.ok(sized > 50, `only ${sized} sized trials`);
});

test("quote count stays within the documented bound at capacity 2^128 - 1", () => {
  const shapes = [
    (x) => x + 1n, // profit 1 everywhere: never nets above gas, the search runs its whole budget
    (x) => (x > 1n << 100n ? null : x + x / 1_000n), // full-fill frontier at 2^100 forces the capacity search
    (x) => x + (x % 1_000n === 0n ? 5n : 0n), // a staircase no bound can close
  ];
  for (const shape of shapes) {
    const q = counted((x) => { const o = shape(x); return o !== null && o > MAX_U128 ? MAX_U128 : o; });
    const r = sizeFlashloan({ ...small, quote: q, maxBorrow: MAX_U128, gasUnits: 1n, sources: [{ kind: "MORPHO", capacity: MAX_U128 }] });
    assert.ok(q.calls <= QUOTE_BOUND, `${q.calls} quotes`);
    assert.ok(r === null || r.borrowAmount <= MAX_U128);
  }
});
