import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { asQuorumRpc } from "./_quorum_rpc_fixture.mjs";
import { functionSelector, keccak256Hex } from "../../../keepers_evm/evm_live_signer.mjs";
import { discoverFluidOpportunities, STATE_VIEW_GET_TICK_BITMAP_SELECTOR } from "../../fluid_live_discovery.mjs";
import { computeProfitShareBidWei, sizeFlashloan } from "../../flashloan_optimal_sizer.mjs";
import { bindDiscoveredFlashPlan, loadRunnerConfig, parseCliArgs, runScanOnce } from "../../univ4_fluid_runner.mjs";
import { padAddress, padInt256, padUint256, ZERO_ADDRESS } from "../../rpc_safety.mjs";

const address = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const [vault, brokenVault, token0, token1, manager, view, resolver, fluidDex, dexResolver, lender] =
  Array.from({ length: 10 }, (_, index) => address(index + 1));
const q96 = 1n << 96n;
const blockHash = `0x${"ab".repeat(32)}`;
const asWords = (...words) => `0x${words.map((w) => typeof w === "bigint" ? padInt256(w) : padAddress(w)).join("")}`;
const pool = { currency0: token0, currency1: token1, fee: 3000, tickSpacing: 60, hooks: ZERO_ADDRESS };
const poolId = keccak256Hex(Buffer.from(padAddress(token0) + padAddress(token1) + padUint256(3000n)
  + padInt256(60n) + padAddress(ZERO_ADDRESS), "hex"));
const nowMs = 1_800_000_001_000;

function fixture({ timestampS = 1_800_000_000n, chainId = 1, changedHash = null, badLiquidationSize = false } = {}) {
  const calls = [];
  const rpc = {
    async call(method, [tag] = []) {
      calls.push(method);
      if (method === "eth_chainId") return `0x${chainId.toString(16)}`;
      assert.equal(method, "eth_getBlockByNumber");
      return { number: "0x10", hash: tag === "latest" ? blockHash : changedHash ?? blockHash,
        timestamp: `0x${timestampS.toString(16)}`, baseFeePerGas: "0x1" };
    },
    async multicall3(batch, { blockTag }) {
      assert.deepEqual(blockTag, { blockHash, requireCanonical: true });
      calls.push("eth_call");
      return batch.map(({ target, callData, allowFailure }) => {
        assert.equal(allowFailure, true);
        const selector = callData.slice(0, 10);
        const [arg] = callData.slice(10).match(/.{64}/g) ?? [];
        if (arg === padAddress(brokenVault)) return { success: false };
        let data;
        if (target === resolver && selector === functionSelector("getVaultLiquidation(address,uint256)")) {
          const size = BigInt(`0x${callData.slice(-64)}`);
          const debt = size && badLiquidationSize ? 0n : size || 10_000n;
          data = asWords(vault, token0, token1, ZERO_ADDRESS, ZERO_ADDRESS, debt, debt * 2n, 0n, 0n, 0n);
        }
        if (target === resolver && selector === functionSelector("getVaultState(address)")) {
          data = asWords(2n, -15n, 3n, 3n, 10_000n, 50_000n, 0n, -40n, 0n, 0n, 0n, 0n, 0n);
        }
        if (target === resolver && selector === functionSelector("getVaultVariables2Raw(address)")) data = asWords(500n << 72n);
        if (target === view && selector === functionSelector("getSlot0(bytes32)")) {
          assert.equal(`0x${arg}`, poolId);
          data = asWords(q96 + q96 / 1000n, 19n, 0n, 3000n);
        }
        if (target === view && selector === functionSelector("poolManager()")) data = asWords(manager);
        if (target === view && selector === functionSelector("getLiquidity(bytes32)")) data = asWords(10n ** 15n);
        if (target === view && selector === STATE_VIEW_GET_TICK_BITMAP_SELECTOR) return { success: false };
        if (target === dexResolver && selector === functionSelector("getPoolReservesAdjusted(address)")) {
          data = asWords(fluidDex, token0, token1, 1000n, 10n ** 27n, 10n ** 15n, 10n ** 15n, 10n ** 15n, 12n * 10n ** 14n,
            ...Array(22).fill(0n));
        }
        if (target === dexResolver && selector === functionSelector("estimateSwapIn(address,bool,uint256,uint256)")) {
          const size = BigInt(`0x${callData.slice(-128, -64)}`);
          data = asWords(size * 2n);
        }
        if ([token0, token1].includes(target) && selector === functionSelector("decimals()")) data = asWords(12n);
        if (target === token0 && selector === functionSelector("balanceOf(address)")) data = asWords(500_000n);
        assert.ok(data, `unhandled ${target} ${selector}`);
        return { success: true, returnData: data };
      });
    },
  };
  return { rpc: asQuorumRpc(rpc), calls };
}

const discovery = {
  chainId: 1, vaultResolver: resolver, vaults: [brokenVault, vault, vault],
  poolManager: manager, stateView: view, v4Pools: [pool],
  dexReservesResolver: dexResolver, fluidPools: [fluidDex],
  flashSources: [{ kind: "MORPHO", provider: lender, token: token0 }],
  gasUnits: "21000", tokenWei: { [token0]: { numerator: "1000000000000", denominator: "1" } },
};

test("discovers branch data and a cross-venue spread at one canonical block despite a failed vault", async () => {
  const { rpc, calls } = fixture();
  const result = await discoverFluidOpportunities({ rpc, config: discovery, nowMs });
  assert.equal(result.failures.length, 1);
  assert.equal(result.liquidations.length, 1);
  assert.deepEqual(
    Object.fromEntries(["vault", "debtAmt", "colAmt", "liquidationPenaltyBps", "tick", "branch"].map((k) => [k, result.liquidations[0][k]])),
    { vault, debtAmt: 10_000n, colAmt: 20_000n, liquidationPenaltyBps: 500n, tick: -15n, branch: 3n },
  );
  assert.ok(result.spreads.some((r) => r.legs.some((l) => l.venue === "univ4") && r.legs.some((l) => l.venue === "fluid")));
  assert.deepEqual(new Set(calls), new Set(["eth_chainId", "eth_getBlockByNumber", "eth_call"]));
});

test("refuses stale or wrong-chain heads before probing and rejects an over-limit config", async () => {
  const stale = fixture({ timestampS: 1n });
  await assert.rejects(discoverFluidOpportunities({ rpc: stale.rpc, config: discovery, nowMs }), /STALE_HEAD/);
  assert.ok(!stale.calls.includes("eth_call"));
  const wrong = fixture({ chainId: 8453 });
  await assert.rejects(discoverFluidOpportunities({ rpc: wrong.rpc, config: discovery, nowMs }), /CHAIN_MISMATCH/);
  assert.ok(!wrong.calls.includes("eth_call"));
  await assert.rejects(discoverFluidOpportunities({
    rpc: wrong.rpc, config: { ...discovery, vaults: Array(65).fill(vault) }, nowMs,
  }), /vaults/);
});

test("integer sizing matches exhaustive search with rounded swaps, loan fees and both gas costs", () => {
  const quote = (n) => n * 2200n / (1000n + n);
  const cfg = {
    quote, maxBorrow: 800n, gasUnits: 3n, baseFeePerGasWei: 1n, l1DataFeeWei: 2n,
    weiNumerator: 1n, weiDenominator: 1n, maxPriorityCapWei: 100n,
    maxTxCostWei: 30n, rollingBudgetWei: 22n, bidShareBps: 5000n,
    sources: [{ kind: "AAVE", capacity: 800n, feeBps: 5n }, { kind: "BALANCER", capacity: 1n, feeBps: 0n }],
  };
  let best = { borrow: 0n, profit: 0n };
  for (let n = 1n; n <= 800n; n++) {
    const profit = quote(n) - n - ((n * 5n + 5_000n) / 10_000n) - 5n;
    if (profit > best.profit) best = { borrow: n, profit };
  }
  const result = sizeFlashloan(cfg);
  assert.equal(result.source.kind, "AAVE");
  assert.equal(result.borrowAmount, best.borrow);
  assert.equal(result.netProfitWei, best.profit);
  assert.equal(result.priorityBidWei, 17n);
  assert.equal(computeProfitShareBidWei(101n, 30n, 5000n), 30n);
  assert.equal(sizeFlashloan({ ...cfg, sources: [...cfg.sources, { kind: "MORPHO", capacity: 800n, feeBps: 0n }] }).source.kind, "MORPHO");
  assert.throws(() => sizeFlashloan({ ...cfg, maxBorrow: 0.2 }), /maxBorrow/);
});

test("runner discovers and ranks automatically with a legacy operator feed and keeps sample mode offline", async () => {
  const stateDir = fs.mkdtempSync(path.join(os.tmpdir(), "univ4-discovery-"));
  try {
    const env = { UNIV4_FLUID_DISCOVERY_JSON: JSON.stringify(discovery), UNIV4_RPC_URLS: "http://127.0.0.1:8545" };
    const config = loadRunnerConfig(env, { stateDir });
    const { rpc, calls } = fixture();
    const res = await runScanOnce({ config, env, rpc, now: () => nowMs, inputs: { fluidVaultLiquidations: [] } });
    assert.equal(res.status.liveArmed, false);
    assert.equal(res.status.discovery.liquidationCount, 1);
    assert.ok(res.status.discovery.top.some((r) => r.netProfitWei > 0n));
    assert.equal(res.status.broadcastsAttempted, 0);
    const broken = await runScanOnce({ config, env, rpc: fixture({ badLiquidationSize: true }).rpc, now: () => nowMs });
    assert.ok(broken.status.discovery.failures.some((id) => id.startsWith("fluid-liq:")));
    assert.ok(broken.status.discovery.top.some((r) => r.opportunityId.startsWith("fluid-spread:")));
    const reorged = await runScanOnce({ config, env, rpc: fixture({ changedHash: `0x${"12".repeat(32)}` }).rpc, now: () => nowMs });
    assert.match(reorged.status.discovery.error, /DISCOVERY_HEAD_REORGED/);
    assert.deepEqual(reorged.status.discovery.top, []);
    const before = calls.length;
    assert.equal(parseCliArgs(["--offline-sample"]).useSample, true);
    await runScanOnce({ config: { ...config, useSample: true }, env, rpc, now: () => nowMs });
    assert.equal(calls.length, before);
  } finally {
    fs.rmSync(stateDir, { force: true, recursive: true });
  }
});

test("live plan uses the sized borrow, fee hint and owner-approved V3 lender within the worst-case budget", () => {
  const executor = address(50);
  const route = {
    chainId: 1, path: "FLASH_STEPS", profitToken: token0, minProfit: "1",
    profitTokenDecimals: 12, profitTokenPriceUsd: "1",
    flash: { amount: "FROM_PLAN", kind: "FROM_SOURCE", provider: "FROM_SOURCE", loanToken: token0 },
    steps: [{ kind: "fluidSwapIn", dex: fluidDex, swap0to1: true, tokenIn: token0, tokenOut: token1,
      amountIn: "FROM_BORROW", amountOutMin: "FROM_LEG_0_OUT", to: "$EXECUTOR" }],
  };
  const args = {
    route, executor, scan: { chainId: 1, baseFeePerGasWei: 2n }, config: { gasUnits: "50000" },
    chain: { maxGasLimit: 100000n, maxFeeWei: 5n, maxTxCostWei: 500000n }, nativeUsdMicro: 3_000_000_000n,
    rollingBudgetWei: 300000n,
    candidate: { opportunityId: "fluid-spread:fixture", legs: [{ venue: "fluid" }] }, amounts: [78n, 100n],
    sized: { source: { kind: "MORPHO", provider: lender, token: token0 }, borrowAmount: 78n, grossProfitWei: 500000n, priorityFeePerGasWei: 3n },
  };
  const plan = bindDiscoveredFlashPlan(args);
  const calldata = plan.data.slice(10);
  assert.equal(calldata.slice(64, 128), padAddress(lender));
  assert.equal(calldata.slice(192, 256), padUint256(78n));
  assert.ok(calldata.includes(padUint256(100n)));
  assert.equal(plan.priorityFeeHintWei, 3n);
  assert.equal(plan.gasLimitCap, 50_000n);
  assert.equal(bindDiscoveredFlashPlan({ ...args, rollingBudgetWei: 249999n }).feeCapWei, 4n);
  assert.throws(() => bindDiscoveredFlashPlan({ ...args, rollingBudgetWei: 99999n }), /DISCOVERY_TX_BUDGET/);
  assert.throws(() => bindDiscoveredFlashPlan({ ...args, route: { ...route, flash: { ...route.flash, provider: manager } } }),
    /DISCOVERY_SOURCE_ROUTE_MISMATCH/);
});

test("sizer evaluates every lender and picks highest net profit when a deep paid lender beats a small 0-bps lender (P1)", () => {
  const E18 = 10n ** 18n;
  const quote = (x) => x + (x / 100n) - (x * x) / (2000n * E18);
  const baseCfg = {
    quote, maxBorrow: 1000n * E18, gasUnits: 300_000n, baseFeePerGasWei: 1_000_000_000n, l1DataFeeWei: 0n,
    weiNumerator: 1n, weiDenominator: 1n, maxPriorityCapWei: 10n ** 18n,
    maxTxCostWei: 10n ** 18n, rollingBudgetWei: 10n ** 18n, bidShareBps: 5000n,
  };
  const shallowFree = { kind: "UNIV4", provider: manager, token: token0, capacity: 1n * E18, feeBps: 0n };
  const deepPaid = { kind: "AAVE", provider: lender, token: token0, capacity: 1000n * E18, feeBps: 5n };
  const freeOnly = sizeFlashloan({ ...baseCfg, sources: [shallowFree] });
  const both = sizeFlashloan({ ...baseCfg, sources: [shallowFree, deepPaid] });
  assert.equal(freeOnly.source.kind, "UNIV4");
  assert.equal(both.source.kind, "AAVE", "deep 5-bps lender with ~4.9x higher net profit must beat small 0-bps lender");
  assert.ok(both.netProfitWei > freeOnly.netProfitWei * 4n, `expected >4x net profit, got ${both.netProfitWei} vs ${freeOnly.netProfitWei}`);
  // Equal net profit still breaks ties in favor of the cheaper/preferred source order (UNIV4 -> MORPHO -> BALANCER -> AAVE).
  const tied = sizeFlashloan({
    ...baseCfg,
    maxBorrow: 1n * E18,
    sources: [
      { kind: "BALANCER", provider: lender, token: token0, capacity: 1n * E18, feeBps: 0n },
      { kind: "UNIV4", provider: manager, token: token0, capacity: 1n * E18, feeBps: 0n },
    ],
  });
  assert.equal(tied.source.kind, "UNIV4");
});
