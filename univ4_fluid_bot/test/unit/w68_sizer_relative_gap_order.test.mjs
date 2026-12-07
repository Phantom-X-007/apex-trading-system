// W68 review round 4 (PR #760): the branch-and-bound gap queue is ordered by the relative bound
// bound^2 / amountAt(l), not the raw bound. With the raw order, once a small top branch cleared gas the
// STALL_SPLITS stall splits all went to the widest top octaves (their raw bound grows with absolute width on a
// deep, barely-losing tail) and the mid-scale octave holding the real pocket got none. The first four cases
// lost 75-99% of the legacy 4,096-lot grid's net at 0ce79488 and must now reach at least the legacy grid; the
// split-exit case is a guard (it did not regress at 0ce79488). Offline only: pure BigInt quotes and a mocked
// multicall, no network, no keys.
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { asQuorumRpc } from "./_quorum_rpc_fixture.mjs";
import { functionSelector } from "../../../keepers_evm/evm_live_signer.mjs";
import { getDy } from "../../../stablecoin_depeg_bot/stableswap_math.mjs";
import { aggregateFluidBranchCascade } from "../../fluid_live_discovery.mjs";
import {
  makeFluidSwapQuote,
  makeSplitExitQuote,
  makeUniV4MultiTickQuote,
  sizeFlashloan,
  tickToSqrtPriceX96,
} from "../../flashloan_optimal_sizer.mjs";
import { loadRunnerConfig, runScanOnce } from "../../univ4_fluid_runner.mjs";
import { padAddress, padUint256, ZERO_ADDRESS } from "../../rpc_safety.mjs";
import { legacyGridSizeFlashloan } from "../fixtures/legacy_grid_sizer.mjs";

const E6 = 10n ** 6n;
const E12 = 10n ** 12n;
const E18 = 10n ** 18n;
const usd = (n) => n * E6;
// Documented per-source worst case: 128 capacity probes + 129 seeds + 2 refines of 192 + 2,048 splits.
const QUOTE_BOUND = 2_689;
const GAS = { gasUnits: 350_000n, baseFeePerGasWei: 10n ** 9n, l1DataFeeWei: 0n };
const USDC_WEI = { weiNumerator: E12 / 3000n, weiDenominator: 1n }; // 1 USDC = 1/3000 ETH

const counted = (quote) => {
  const fn = (x) => { fn.calls += 1; return quote(x); };
  fn.calls = 0;
  return fn;
};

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

/**
 * A ~$20M five-branch Fluid cascade: a small +3% top branch, a slightly losing branch, a narrow +6% bonus branch,
 * a -2% branch, then a $19M near-par tail. The optimum is the bonus branch's edge (mid-scale); the near-par tail
 * keeps the top octaves' raw bound open.
 */
function cascadeOf(spec) {
  const branches = spec.map(([debt, bps], k) => ({
    branchId: BigInt(spec.length - k), topTick: 1000n - 50n * BigInt(k), minimaTick: 970n - 50n * BigInt(k),
    debtAmt: usd(debt), colAmt: (usd(debt) * bps) / 10_000n,
  }));
  return {
    branches,
    cascade: aggregateFluidBranchCascade({
      ceilingDebtAmt: branches.reduce((a, b) => a + b.debtAmt, 0n),
      ceilingColAmt: branches.reduce((a, b) => a + b.colAmt, 0n),
      branches, liquidationPenaltyBps: 500n,
    }),
  };
}
const deepFluid = (reserve) => makeFluidSwapQuote({
  curves: [
    { input: reserve, output: reserve, realOutput: (reserve * 96n) / 100n },
    { input: reserve, output: reserve, realOutput: (reserve * 96n) / 100n },
  ],
  feePpm: 100n, inputScale: E6, outputScale: E6,
});
const cascadeQuote = (cascade, pool) => (b) => {
  const c = cascadeCollateralOut(cascade, b);
  return c === null ? null : pool(c);
};
// Two sweep cases kept as fixed fixtures (round 4 sweep cases 0 and 4).
// CASCADE_A's tail is +0.05% at spot so the whole ceiling passes the runner's spot-rate filter; price impact
// still makes every size past the bonus branch lose.
const CASCADE_A = [[13_595n, 10_300n], [397_988n, 9_980n], [35_343n, 10_600n], [329_528n, 9_800n], [19_000_000n, 10_005n]];
const RESERVE_A = 6_143_603_073n * E12;
const CASCADE_B = [[13_331n, 10_300n], [165_997n, 9_980n], [25_793n, 10_600n], [429_572n, 9_800n], [19_000_000n, 9_999n]];
const RESERVE_B = 5_366_158_563n * E12;

test("runScanOnce: a 5-branch ~$20M Fluid cascade is sized at the bonus branch edge (0ce79488 kept the $405 top branch)", async () => {
  const { branches, cascade } = cascadeOf(CASCADE_A);
  const addr = (n) => `0x${n.toString(16).padStart(40, "0")}`;
  const words = (...ws) => `0x${ws.map((w) => typeof w === "string" && w.length === 42 ? padAddress(w)
    : padUint256(BigInt.asUintN(256, BigInt(w)))).join("")}`;
  const [vault, vaultResolver, dexResolver, fluidDex, manager, view, morpho] = [0x31, 0x32, 0x33, 0x34, 0x35, 0x36, 0x37].map(addr);
  const [usdc, usdt] = [addr(0x40), addr(0x41)];
  const nowMs = 1_800_000_005_000;
  const R_ADJ = RESERVE_A;
  const REAL_ADJ = (R_ADJ * 96n) / 100n;
  const fluidSim = deepFluid(R_ADJ);
  const reserves = words(fluidDex, usdc, usdt, 100n, 10n ** 27n, REAL_ADJ, REAL_ADJ, R_ADJ, R_ADJ, 0n, 0n,
    REAL_ADJ, REAL_ADJ, R_ADJ, R_ADJ, 0n, 0n);
  const sel = (sig) => functionSelector(sig);
  const rpc = asQuorumRpc({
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
          const req = BigInt(`0x${w[1]}`);
          const [d, c] = req === 0n || req >= cascade.debtAmt ? [cascade.debtAmt, cascade.colAmt]
            : [req, cascadeCollateralOut(cascade, req)];
          return { success: true, returnData: words(vault, usdc, usdt, ZERO_ADDRESS, ZERO_ADDRESS, d, c, 0n, 0n, 0n) };
        }
        if (target === vaultResolver && s === sel("getVaultState(address)")) {
          return { success: true, returnData: words(10n, 1000n, 5n, 5n, usd(25_000_000n), usd(26_000_000n), 0n, 770n, E12, 0n,
            cascade.debtAmt, 1n, 770n) };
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
  });
  const stateDir = fs.mkdtempSync(path.join(os.tmpdir(), "w68-sizer-rel-"));
  try {
    const asStrings = (bs) => bs.map((b) => Object.fromEntries(Object.entries(b).map(([k, v]) => [k, v.toString()])));
    const discovery = {
      chainId: 1, vaultResolver, vaults: [vault], poolManager: manager, stateView: view,
      dexReservesResolver: dexResolver, fluidPools: [fluidDex],
      flashSources: [{ kind: "MORPHO", provider: morpho, token: usdc }],
      vaultBranches: { [vault]: asStrings(branches) },
      gasUnits: "350000", topK: 4,
      tokenWei: { [usdc]: { numerator: USDC_WEI.weiNumerator.toString(), denominator: "1" } },
    };
    const env = { UNIV4_FLUID_LIVE_ARMED: "0", UNIV4_FLUID_DISCOVERY_JSON: JSON.stringify(discovery),
      UNIV4_RPC_URLS: "http://127.0.0.1:8545" };
    const res = await runScanOnce({ config: loadRunnerConfig(env, { stateDir }), env, rpc, now: () => nowMs, inputs: {} });
    assert.deepEqual(res.status.discovery.failures, []);
    const row = res.status.discovery.top.find((r) => r.opportunityId.includes(vault));
    assert.ok(row, "the cascade vault must be sized");
    const legacy = legacyGridSizeFlashloan({ ...GAS, ...USDC_WEI, quote: cascadeQuote(cascade, fluidSim), maxBorrow: cascade.debtAmt,
      sources: [{ kind: "MORPHO", provider: morpho, capacity: usd(2_000_000_000n) }] });
    // 0ce79488: $405.38 at the top branch ($13,595). Legacy grid: $1,627.80. Round 4: $1,670.16 at $446,926.
    assert.ok(BigInt(row.netProfitWei) >= legacy.netProfitWei, `${row.netProfitWei} < legacy ${legacy.netProfitWei}`);
    assert.ok(BigInt(row.borrowAmount) > usd(446_000n) && BigInt(row.borrowAmount) <= usd(446_926n), `${row.borrowAmount}`);
  } finally {
    fs.rmSync(stateDir, { recursive: true, force: true });
  }
});

test("25-case cascade sweep (pocket under a near-par $19M tail): never below the legacy grid, within the quote bound", (t) => {
  let state = 0x1234567n; // the round-4 sweep generator, deterministic
  const rand = (n) => {
    state = (state * 6364136223846793005n + 1442695040888963407n) & ((1n << 64n) - 1n);
    return (state >> 16n) % n;
  };
  const rows = [];
  let sized = 0;
  for (let k = 0; k < 25; k++) {
    const spec = [[5_000n + rand(15_000n), 10_300n], [100_000n + rand(300_000n), 9_980n], [20_000n + rand(40_000n), 10_600n],
      [300_000n + rand(700_000n), 9_800n], [19_000_000n, 9_999n]];
    const { cascade } = cascadeOf(spec);
    const quote = cascadeQuote(cascade, deepFluid((4_000_000_000n + rand(4_000_000_000n)) * E12));
    const cfg = { ...GAS, ...USDC_WEI, maxBorrow: cascade.debtAmt,
      sources: [{ kind: "MORPHO", provider: "0x01", capacity: usd(2_000_000_000n) }] };
    const q = counted(quote);
    const fresh = sizeFlashloan({ ...cfg, quote: q });
    const legacy = legacyGridSizeFlashloan({ ...cfg, quote });
    assert.ok((fresh?.netProfitWei ?? 0n) >= (legacy?.netProfitWei ?? 0n), `case ${k}: ${fresh?.netProfitWei} < legacy ${legacy?.netProfitWei}`);
    assert.ok(q.calls <= QUOTE_BOUND, `case ${k}: ${q.calls} quotes`);
    if (fresh) sized += 1;
    rows.push(q.calls);
  }
  assert.equal(sized, 25);
  t.diagnostic(`quotes per case: max ${Math.max(...rows)}, total ${rows.reduce((a, b) => a + b, 0)}`);
});

test("a deeper zero-fee lender never lowers the result: MORPHO $50M + BALANCER $300k >= BALANCER alone (0ce79488: $1,589.81 -> $397.49)", () => {
  const { cascade } = cascadeOf(CASCADE_B);
  const quote = cascadeQuote(cascade, deepFluid(RESERVE_B));
  const cfg = { ...GAS, ...USDC_WEI, maxBorrow: cascade.debtAmt };
  const balancer = { kind: "BALANCER", provider: "0x02", capacity: usd(300_000n) };
  const alone = sizeFlashloan({ ...cfg, quote, sources: [balancer] });
  const both = sizeFlashloan({ ...cfg, quote, sources: [{ kind: "MORPHO", provider: "0x01", capacity: usd(50_000_000n) }, balancer] });
  assert.ok(alone && both);
  assert.ok(both.netProfitWei >= alone.netProfitWei, `${both.netProfitWei} < BALANCER alone ${alone.netProfitWei}`);
  const legacy = legacyGridSizeFlashloan({ ...cfg, quote, sources: [{ kind: "MORPHO", provider: "0x01", capacity: usd(50_000_000n) }, balancer] });
  assert.ok(both.netProfitWei >= legacy.netProfitWei);
});

test("$2B capacity: a +4% tier pocket at $4.6M-$5.5M beats the $50k smooth peak (0ce79488 kept the $248 smooth peak)", () => {
  const cp = (x, rin, rout) => (x * rout) / (rin + x);
  const SMOOTH = usd(100_000n);
  const [lo, hi] = [usd(4_600_000n), usd(5_500_000n)];
  // A 1%-premium pool for the first $100k (peak near $50k), the rest sold on a deep venue at -0.1%, +4% on the
  // [$4.6M, $5.5M] tier, and -3% past it.
  const quote = (x) => {
    const a = x < SMOOTH ? x : SMOOTH;
    const over = x > hi ? x - hi : 0n;
    const tier = x <= lo ? 0n : (x < hi ? x : hi) - lo;
    return cp(a, usd(10_000_000n), usd(10_100_000n)) + ((x - a - over) * 999n) / 1000n + (over * 97n) / 100n + (tier * 4n) / 100n;
  };
  for (let x = usd(4_000_000n); x <= usd(6_000_000n); x += usd(1_000n)) assert.ok(quote(x + usd(1_000n)) >= quote(x), "fixture: monotone");
  const cfg = { ...GAS, ...USDC_WEI, maxBorrow: usd(2_000_000_000n), sources: [{ kind: "MORPHO", provider: "0x01", capacity: usd(2_000_000_000n) }] };
  const q = counted(quote);
  const fresh = sizeFlashloan({ ...cfg, quote: q });
  const legacy = legacyGridSizeFlashloan({ ...cfg, quote });
  // 0ce79488: $247.71 at $49,874. Legacy grid: $25,571.61. Round 4: $30,598.95 at the tier's end.
  assert.ok(fresh.netProfitWei >= legacy.netProfitWei, `${fresh.netProfitWei} < legacy ${legacy.netProfitWei}`);
  assert.ok(fresh.borrowAmount > usd(5_499_999n) && fresh.borrowAmount <= hi, `${fresh.borrowAmount}`);
  // No $1 step around the pocket beats it by eps (EPS_BPS = 1: 0.01% of the raw profit).
  const best = quote(fresh.borrowAmount) - fresh.borrowAmount;
  for (let x = usd(5_490_000n); x <= usd(5_510_000n); x += E6) assert.ok(quote(x) - x < best + best / 10_000n, `${x}`);
  assert.ok(q.calls <= 400, `${q.calls} quotes`);
});

test("split exit (UniV4 2 ticks -> Curve NG + deep V2 water-fill), $200M capacity: at or above the legacy grid", () => {
  const LA = 10_000_000n * E18;
  const LB = 1_000_000_000n * E18;
  const LC = 1_000_000_000_000n * E18;
  const v4 = makeUniV4MultiTickQuote({
    sqrtPriceX96: tickToSqrtPriceX96(100n), liquidity: LA, feePpm: 500n, zeroForOne: true,
    ticks: [{ tick: 60n, liquidityNet: LA - LB }, { tick: 0n, liquidityNet: LB - LC }],
    sqrtPriceLimitX96: tickToSqrtPriceX96(-600n) + 1n,
  });
  const xp = [50_000_000n * E18, 50_000_000n * E18];
  const curve = (dx) => {
    if (dx === 0n) return 0n;
    try { return getDy(1, 0, dx, xp, 2000n, 1_000_000n, 20_000_000_000n); } catch { return null; }
  };
  const V2R = 500_000_000n * E18;
  const v2 = (dx) => (dx * 9970n * V2R) / (V2R * 10_000n + dx * 9970n);
  const exit = makeSplitExitQuote([curve, v2]);
  const quote = (x) => { const y = v4(x); return y === null ? null : exit(y); };
  const cap = 200_000_000n * E18;
  const cfg = { ...GAS, maxBorrow: cap, weiNumerator: 1n, weiDenominator: 3000n, sources: [{ kind: "BALANCER", provider: "0x02", capacity: cap }] };
  const q = counted(quote);
  const fresh = sizeFlashloan({ ...cfg, quote: q });
  const legacy = legacyGridSizeFlashloan({ ...cfg, quote });
  assert.ok(fresh.netProfitWei >= legacy.netProfitWei, `${fresh.netProfitWei} < legacy ${legacy.netProfitWei}`);
  assert.ok(q.calls <= 400, `${q.calls} quotes`);
});
