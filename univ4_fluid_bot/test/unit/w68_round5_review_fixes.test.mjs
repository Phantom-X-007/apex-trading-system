/**
 * W68 (Lane B) univ4_fluid_bot dynamic bid, review round 5 (cross-vendor REQUEST_CHANGES on PR #756, 1 x P1, 2 x P2).
 *   P1  a discovery plan never widens the configured base-fee cap: a scanned / window / signing-time base fee above
 *       UNIV4_FLUID_MAX_FEE_GWEI_<id> is refused BASE_FEE_ABOVE_CAP exactly as a feed plan is.
 *   P2a the discovery reservation is bound PER PLAN (the plan in hand), never one session-wide value: every discovery
 *       plan is signed under its own feeCapWei / gasLimitCap, and the rolling revert budget is re-checked before each
 *       one, net of the reservations this execute already sent.
 *   P2b the discovery bid shrinks to keep net - bid >= the engine's floor (the signer's rule), and a feed plan in a
 *       cycle that also carries a discovery reservation keeps the chain's caps and its shrinking, cost-capped bid.
 * Offline: in-memory chain, relays and sequencer from live_harness.mjs, throwaway test keys; nothing real is sent.
 */
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";

import * as S from "../../../keepers_evm/evm_live_signer.mjs";
import * as E from "../../../keepers_evm/executor_v3_encoder.mjs";
import * as H from "../../../keepers_evm/test/unit/live_harness.mjs";
import { computeProfitShareBidWei, sizeFlashloan } from "../../flashloan_optimal_sizer.mjs";
import * as P from "../../univ4_fluid_live_plans.mjs";
import * as R from "../../univ4_fluid_runner.mjs";
import * as RS from "../../rpc_safety.mjs";

const { GWEI, SEQUENCER_URL, armedEnv, createMockEvm, tempDir, writeKeyFile } = H;
const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const ETH = 10n ** 18n;
const WAD = ETH;
const EXECUTOR = A(0xe6e6);
const PM = A(0x4444);
const USDC = A(0x10);
const WETH = A(0x20);
const HYPER_BASE_FEE = 4_170_000_000n;
const MORPHO = { kind: "MORPHO", provider: A(0xb0), token: USDC };

const minProfitOf = (data) => {
  const sel = data.slice(0, 10);
  if (sel === E.V3_SELECTORS.executeUniV4Unlock) return E.abiDecode(["address", "bytes", "address", "uint256"], `0x${data.slice(10)}`)[3];
  if (sel === E.V3_SELECTORS.executeFlashSteps) return E.abiDecode(["uint8", "address", "address", "uint256", `${E.STEP_TUPLE}[]`, "address", "uint256"], `0x${data.slice(10)}`)[6];
  return null;
};
const probeExecutor = (actual) => ({ to, data }) => {
  if (to !== EXECUTOR) return null;
  const minProfit = minProfitOf(data);
  if (minProfit === null) return { revert: E.encodeV3Error("Unauthorized()") };
  return minProfit > actual ? { revert: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [actual, minProfit]) } : { result: "0x" };
};

const discoveryRoute = (chainId, oppId) => ({
  [oppId]: {
    chainId, path: "FLASH_STEPS", profitToken: USDC, minProfit: "1", profitTokenDecimals: 6, profitTokenPriceUsd: "1",
    flash: { amount: "FROM_PLAN", kind: "FROM_SOURCE", provider: "FROM_SOURCE", loanToken: USDC },
    steps: [{ kind: "fluidSwapIn", dex: A(0xf1), swap0to1: true, tokenIn: USDC, tokenOut: WETH, amountIn: "FROM_BORROW", amountOutMin: "FROM_LEG_0_OUT", to: "$EXECUTOR" }],
  },
});
const unlockFeedRoute = (chainId) => ({
  chainId, path: "UNIV4_UNLOCK", poolManager: PM, profitToken: USDC, profitTokenDecimals: 6, profitTokenPriceUsd: "1", minProfit: "1",
  steps: [
    { kind: "v4Swap", poolManager: PM, currency0: USDC, currency1: WETH, fee: 500, tickSpacing: 10, hooks: RS.ZERO_ADDRESS, zeroForOne: true, amountSpecified: "-1000000000" },
    { kind: "v4Take", poolManager: PM, currency: USDC, to: "$EXECUTOR", amount: "6000000" },
  ],
});
const feedArgs = (chainId, id = `u${chainId}`, extra = {}) => {
  const pk = P.v4PoolKey({ currency0: USDC, currency1: WETH, fee: 500, tickSpacing: 10, hooks: RS.ZERO_ADDRESS });
  return {
    candidates: [{ opportunityId: id, venue: "univ4", ...extra }],
    feedById: new Map([[id, { execution: unlockFeedRoute(chainId) }]]),
    gateById: new Map([[id, { hookSafetyPassed: true, v4Pools: [{ id: pk.id, hook: RS.ZERO_ADDRESS, fee: 500n }] }]]),
    floorUsdMicrosOf: () => 1_500_000n,
  };
};
const NO_FEED = { candidates: [], feedById: new Map(), gateById: new Map() };

/** One armed univ4 session over the in-memory chain(s); `fetchImpl` defaults to the single mock. */
async function withLive({ chainId = 1, env: extraEnv = {}, routes = {}, mock, fetchImpl, revertUsdMicros = 0n }, fn) {
  const dir = tempDir("apex-w68-univ4-r5-");
  try {
    const extra = chainId === 1 ? {} : { [`UNIV4_FLUID_SUBMIT_MODE_${chainId}`]: "sequencer", [`UNIV4_FLUID_SEQUENCER_URLS_${chainId}`]: SEQUENCER_URL };
    const env = {
      ...armedEnv("UNIV4_FLUID", { keyFile: writeKeyFile(dir), chainId, executor: EXECUTOR, extra: { ...extra, ...extraEnv } }),
      UNIV4_FLUID_STATE_DIR: path.join(dir, "state"),
      UNIV4_FLUID_EXECUTION_ROUTES_JSON: JSON.stringify(routes),
    };
    const cfg = R.loadRunnerConfig({ ...env, UNIV4_FLUID_LIVE_ARMED: "0" });
    const breaker = RS.createSafetyBreaker({ statePath: cfg.breakerStatePath, haltPath: cfg.haltPath });
    if (revertUsdMicros > 0n) breaker.recordRevert({ gasUsdMicros: revertUsdMicros, reason: "PRIOR_REVERT" });
    const armedConfig = S.resolveLiveArming(env, P.univ4FluidLiveSpec(env)).config;
    const live = await R.openUniv4FluidLive({
      env, cfg, armedConfig, breaker,
      deps: { live: { fetchImpl: fetchImpl ?? mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] } },
    });
    try {
      await fn({ live, armedConfig, cfg });
    } finally {
      live.close();
    }
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

const bindArgs = (chainId, oppId, { baseFee, gasUnits = "200000", grossProfitWei, netProfitWei, priorityBidWei = 0n, vault, amounts = [10_000_000n, 60_000_000n] }) => ({
  scan: { chainId, baseFeePerGasWei: baseFee }, config: { gasUnits },
  candidate: { opportunityId: oppId, legs: [{ venue: "fluid" }], ...(vault ? { vault } : {}) }, amounts,
  sized: { source: MORPHO, borrowAmount: 10_000_000n, grossProfitWei, netProfitWei, priorityBidWei, priorityFeePerGasWei: priorityBidWei / BigInt(gasUnits) },
});

describe("P1: a discovery plan never widens the configured base-fee cap", () => {
  it("HyperEVM defaults (20 gwei cap): a 30 gwei scan is refused BASE_FEE_ABOVE_CAP at bind, the same reason as the feed plan", async () => {
    const oppId = "fluid-spread:999:leg1:leg2";
    const mock = createMockEvm({ chainId: 999, executor: EXECUTOR, onCall: probeExecutor(50_000_000n), baseFeeWei: 30n * GWEI, estimateGas: 150_000n });
    await withLive({ chainId: 999, env: { UNIV4_FLUID_NATIVE_USD_999: "35" }, routes: discoveryRoute(999, oppId), mock }, async ({ live, armedConfig }) => {
      assert.equal(armedConfig.chains.get(999).maxFeeWei, 20n * GWEI);
      const feed = await live.execute({ ...feedArgs(999), discoveryPlans: [] });
      assert.equal(feed.results[0].outcome, "GAS_CAP");
      assert.match(feed.results[0].reason, /^BASE_FEE_ABOVE_CAP: /);
      assert.throws(() => live.bindDiscoveryPlan(bindArgs(999, oppId, { baseFee: 30n * GWEI, grossProfitWei: ETH, netProfitWei: (9n * ETH) / 10n })),
        (err) => err.code === "BASE_FEE_ABOVE_CAP" && /^BASE_FEE_ABOVE_CAP: 30000000000 > 20000000000$/.test(err.message));
      assert.equal(mock.state.sequencerLog.length, 0);
    });
  });

  it("HyperEVM: scanned at 10 gwei, head at 30 gwei when signing -> GAS_CAP BASE_FEE_ABOVE_CAP, nothing sent (was BROADCAST at 50 gwei)", async () => {
    const oppId = "fluid-spread:999:leg1:leg2";
    const mock = createMockEvm({ chainId: 999, executor: EXECUTOR, onCall: probeExecutor(50_000_000n), baseFeeWei: 30n * GWEI, estimateGas: 150_000n });
    await withLive({ chainId: 999, env: { UNIV4_FLUID_NATIVE_USD_999: "35" }, routes: discoveryRoute(999, oppId), mock }, async ({ live }) => {
      const plan = live.bindDiscoveryPlan(bindArgs(999, oppId, { baseFee: 10n * GWEI, grossProfitWei: ETH, netProfitWei: (9n * ETH) / 10n }));
      // the plan's own base-fee cap is within the configured 20 gwei; its per-gas cap (base part + tip) is the reservation's
      assert.ok(plan.baseFeeCapWei <= 20n * GWEI && plan.baseFeeCapWei <= plan.feeCapWei, `${plan.baseFeeCapWei}`);
      const res = await live.execute({ ...NO_FEED, discoveryPlans: [plan] });
      assert.equal(res.results[0].outcome, "GAS_CAP", JSON.stringify(res.results[0]));
      assert.match(res.results[0].reason, /^BASE_FEE_ABOVE_CAP: 30000000000 > /);
      assert.equal(res.broadcast, 0);
      assert.equal(mock.state.sequencerLog.length, 0);
    });
  });

  it("chain 1 with UNIV4_FLUID_MAX_FEE_GWEI_1=4: a 5.5 gwei scan and a 3.5 gwei scan whose 2-block window (4.43 gwei) tops the cap are both refused", async () => {
    const oppId = "fluid-spread:1:leg1:leg2";
    const mock = createMockEvm({ chainId: 1, executor: EXECUTOR, onCall: probeExecutor(300_000_000n), baseFeeWei: 5_500_000_000n, estimateGas: 150_000n });
    await withLive({ env: { UNIV4_FLUID_MAX_FEE_GWEI_1: "4", UNIV4_FLUID_NATIVE_USD: "3000" }, routes: discoveryRoute(1, oppId), mock }, async ({ live }) => {
      const feed = await live.execute({ ...feedArgs(1), discoveryPlans: [] });
      assert.match(feed.results[0].reason, /^BASE_FEE_ABOVE_CAP: 5500000000 > 4000000000$/);
      const sized = { grossProfitWei: ETH / 10n, netProfitWei: (9n * ETH) / 100n, amounts: [10_000_000n, 300_000_000n] };
      assert.throws(() => live.bindDiscoveryPlan(bindArgs(1, oppId, { baseFee: 5_500_000_000n, ...sized })), /^Error: BASE_FEE_ABOVE_CAP: 5500000000 > 4000000000$/);
      assert.throws(() => live.bindDiscoveryPlan(bindArgs(1, oppId, { baseFee: 3_500_000_000n, ...sized })), /^Error: BASE_FEE_ABOVE_CAP: window 4429687500 > 4000000000$/);
      assert.equal(mock.state.relayLog.length, 0);
    });
  });

  it("at the measured 4.17 gwei a HyperEVM discovery plan signs with base part <= 20 gwei and maxFeePerGas <= its own feeCapWei", async () => {
    const oppId = "fluid-spread:999:leg1:leg2";
    const mock = createMockEvm({ chainId: 999, executor: EXECUTOR, onCall: probeExecutor(300_000_000n), baseFeeWei: HYPER_BASE_FEE, estimateGas: 150_000n });
    await withLive({ chainId: 999, env: { UNIV4_FLUID_NATIVE_USD_999: "35" }, routes: discoveryRoute(999, oppId), mock }, async ({ live }) => {
      const plan = live.bindDiscoveryPlan(bindArgs(999, oppId, { baseFee: HYPER_BASE_FEE, grossProfitWei: ETH, netProfitWei: (9n * ETH) / 10n, amounts: [10_000_000n, 300_000_000n] }));
      const res = await live.execute({ ...NO_FEED, discoveryPlans: [plan] });
      const r = res.results[0];
      assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
      const maxFee = BigInt(r.maxFeePerGas);
      assert.ok(maxFee - BigInt(r.maxPriorityFeePerGas) <= 20n * GWEI);
      assert.ok(maxFee <= plan.feeCapWei && BigInt(r.gasLimit) <= plan.gasLimitCap);
      assert.ok(BigInt(r.gasLimit) * maxFee <= plan.reservedCostWei);
    });
  });
});

describe("P2a: the discovery reservation is bound per plan, never one session-wide value", () => {
  it("two chains, $0.15 of revert budget left: chain 999 signs under its own cap and reservation, chain 1 is then refused the budget", async () => {
    const dir1 = "fluid-spread:1:leg1:leg2";
    const dir999 = "fluid-spread:999:leg1:leg2";
    const mock1 = createMockEvm({ chainId: 1, executor: EXECUTOR, onCall: probeExecutor(300_000_000n), baseFeeWei: 100_000_000n, estimateGas: 150_000n });
    const mock999 = createMockEvm({ chainId: 999, executor: EXECUTOR, onCall: probeExecutor(300_000_000n), baseFeeWei: HYPER_BASE_FEE, estimateGas: 150_000n });
    const fetchImpl = (url, init) => {
      if (String(url).includes("rpc999")) return mock999.fetchImpl(H.RPC_URL, init);
      if (String(url) === SEQUENCER_URL) return mock999.fetchImpl(url, init);
      return mock1.fetchImpl(url, init);
    };
    const env = {
      UNIV4_FLUID_LIVE_CHAIN_IDS: "1,999", UNIV4_FLUID_LIVE_RPC_URLS_999: "https://rpc999.live.invalid",
      UNIV4_FLUID_EXECUTOR_V3_ADDRESS_999: EXECUTOR, UNIV4_FLUID_SUBMIT_MODE_999: "sequencer", UNIV4_FLUID_SEQUENCER_URLS_999: SEQUENCER_URL,
      UNIV4_FLUID_NATIVE_USD_1: "3000", UNIV4_FLUID_NATIVE_USD_999: "35",
    };
    await withLive({ env, routes: { ...discoveryRoute(1, dir1), ...discoveryRoute(999, dir999) }, fetchImpl, revertUsdMicros: 4_850_000n }, async ({ live }) => {
      const plan1 = live.bindDiscoveryPlan(bindArgs(1, dir1, { baseFee: 100_000_000n, grossProfitWei: ETH / 100n, netProfitWei: ETH / 120n, amounts: [10_000_000n, 300_000_000n] }));
      const plan999 = live.bindDiscoveryPlan(bindArgs(999, dir999, { baseFee: HYPER_BASE_FEE, grossProfitWei: ETH, netProfitWei: (9n * ETH) / 10n, amounts: [10_000_000n, 300_000_000n] }));
      const remainingUsd = 150_000n;
      // each reservation alone fits what is left of the budget
      assert.ok(plan999.reservedCostWei * 35_000_000n / WAD <= remainingUsd);
      assert.ok(plan1.reservedCostWei * 3_000_000_000n / WAD <= remainingUsd);
      const exec = await live.execute({ ...NO_FEED, discoveryPlans: [plan1, plan999] });
      const r999 = exec.results.find((r) => r.chainId === 999);
      const r1 = exec.results.find((r) => r.chainId === 1);
      assert.equal(r999.outcome, "BROADCAST", JSON.stringify(exec.results));
      assert.ok(BigInt(r999.maxFeePerGas) <= plan999.feeCapWei, `${r999.maxFeePerGas} > ${plan999.feeCapWei}`);
      const worst999 = BigInt(r999.gasLimit) * BigInt(r999.maxFeePerGas);
      assert.ok(worst999 <= plan999.reservedCostWei && worst999 * 35_000_000n / WAD <= remainingUsd);
      // the 999 reservation is spent: the chain-1 plan is refused before anything is signed
      assert.equal(r1.outcome, "BREAKER", JSON.stringify(r1));
      assert.equal(r1.reason, "DISCOVERY_ROLLING_REVERT_BUDGET");
      assert.equal(mock1.state.relayLog.length, 0);
    });
  });

  it("one chain, 50k- and 200k-gas plans: the 200k plan signs under ITS OWN fee cap, worst case within the $5 budget (was $18)", async () => {
    const oppA = "fluid-spread:1:lega:legb";
    const oppB = "fluid-spread:1:legc:legd";
    const mock = createMockEvm({ chainId: 1, executor: EXECUTOR, onCall: probeExecutor(300_000_000n), baseFeeWei: GWEI, estimateGas: 150_000n });
    await withLive({ env: { UNIV4_FLUID_NATIVE_USD: "3000" }, routes: { ...discoveryRoute(1, oppA), ...discoveryRoute(1, oppB) }, mock }, async ({ live }) => {
      const p50k = live.bindDiscoveryPlan(bindArgs(1, oppA, { baseFee: GWEI, gasUnits: "50000", grossProfitWei: ETH / 100n, netProfitWei: ETH / 120n, amounts: [10_000_000n, 40_000_000n] }));
      const p200k = live.bindDiscoveryPlan(bindArgs(1, oppB, { baseFee: GWEI, grossProfitWei: ETH / 10n, netProfitWei: (9n * ETH) / 100n, amounts: [10_000_000n, 300_000_000n] }));
      assert.ok(p50k.feeCapWei > p200k.feeCapWei);
      const exec = await live.execute({ ...NO_FEED, discoveryPlans: [p50k, p200k] });
      const r = exec.results.find((x) => x.outcome === "BROADCAST");
      assert.equal(r.id, p200k.id);
      assert.ok(BigInt(r.maxFeePerGas) <= p200k.feeCapWei, `${r.maxFeePerGas} > ${p200k.feeCapWei}`);
      const worstUsd = BigInt(r.gasLimit) * BigInt(r.maxFeePerGas) * 3_000_000_000n / WAD;
      assert.ok(worstUsd <= 5_000_000n, `${worstUsd}`);
    });
  });

  it("a discovery plan that does not carry a whole reservation is refused, never signed under the chain's caps", async () => {
    const oppId = "fluid-spread:1:leg1:leg2";
    const mock = createMockEvm({ chainId: 1, executor: EXECUTOR, onCall: probeExecutor(300_000_000n), baseFeeWei: GWEI, estimateGas: 150_000n });
    await withLive({ env: { UNIV4_FLUID_NATIVE_USD: "3000" }, routes: discoveryRoute(1, oppId), mock }, async ({ live }) => {
      const plan = live.bindDiscoveryPlan(bindArgs(1, oppId, { baseFee: GWEI, grossProfitWei: ETH / 10n, netProfitWei: (9n * ETH) / 100n, amounts: [10_000_000n, 300_000_000n] }));
      for (const broken of [{ ...plan, baseFeeCapWei: undefined }, { ...plan, feeCapWei: plan.baseFeeCapWei - 1n }, { ...plan, reservedCostWei: plan.reservedCostWei - 1n }]) {
        const res = await live.execute({ ...NO_FEED, discoveryPlans: [broken] });
        assert.equal(res.planned, 0);
        assert.deepEqual(res.planSkips.map((s) => s.reason), ["DISCOVERY_RESERVATION_INVALID"]);
      }
      assert.equal(mock.state.relayLog.length, 0);
    });
  });
});

describe("P2b: the discovery bid keeps the floor; feed plans in a reserved cycle keep their own caps", () => {
  it("a $9.50 Fluid liquidation ($5 floor) sized with the 500 gwei ceiling broadcasts and keeps net - bid >= $5", async () => {
    const vault = "0x0c8c77b7ff4c2af7f6cebbe67350a490e3dd6cb3";
    const oppId = `fluid-liq:1:${vault}:${A(0xf100)}`;
    const routes = { [oppId]: {
      chainId: 1, path: "FLASH_STEPS", profitToken: USDC, minProfit: "1", profitTokenDecimals: 6, profitTokenPriceUsd: "1",
      flash: { amount: "FROM_PLAN", kind: "FROM_SOURCE", provider: "FROM_SOURCE", loanToken: USDC },
      steps: [{ kind: "fluidSwapIn", dex: A(0xf100), swap0to1: false, tokenIn: WETH, tokenOut: USDC, amountIn: "FROM_BORROW", amountOutMin: "FROM_LEG_0_OUT", to: "$EXECUTOR" }],
    } };
    const mock = createMockEvm({ chainId: 1, executor: EXECUTOR, onCall: probeExecutor(9_500_000n), baseFeeWei: GWEI, estimateGas: 150_000n });
    await withLive({ env: { UNIV4_FLUID_NATIVE_USD: "3000" }, routes, mock }, async ({ live }) => {
      const scan = { chainId: 1, baseFeePerGasWei: GWEI };
      const terms = live.discoveryTerms(scan, { gasUnits: "200000" });
      assert.equal(terms.maxPriorityCapWei, 500n * GWEI * 200_000n);
      const floorWei = (5_000_000n * WAD + 3_000_000_000n - 1n) / 3_000_000_000n;
      assert.equal(terms.minNetProfitWeiFor(1, { vault }), floorWei);
      const grossWei = (9_500_000n * ETH) / 3_000_000_000n;
      const netWei = grossWei - 200_000n * terms.baseFeePerGasWei;
      // the sizer's old 50% share bid, uncapped by the floor: net - bid falls under $5
      const shareBid = computeProfitShareBidWei(netWei, terms.maxPriorityCapWei, terms.bidShareBps);
      assert.ok(netWei - shareBid < floorWei);
      // with the floor, the sizer's bid keeps it
      const keptBid = computeProfitShareBidWei(netWei, terms.maxPriorityCapWei, terms.bidShareBps, floorWei);
      assert.equal(keptBid, netWei - floorWei);
      // bind clamps a caller's floor-breaking bid the same way instead of refusing the plan
      const plan = live.bindDiscoveryPlan(bindArgs(1, oppId, { baseFee: GWEI, grossProfitWei: grossWei, netProfitWei: netWei, priorityBidWei: shareBid, vault,
        amounts: [1_000_000_000n, 1_009_500_000n] }));
      assert.equal(plan.priorityFeeHintWei, keptBid / 200_000n);
      const res = await live.execute({ ...NO_FEED, discoveryPlans: [plan] });
      const r = res.results[0];
      assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
      assert.ok(BigInt(r.maxFeePerGas) <= plan.feeCapWei);
      // the signer's own gate: probed profit - (window base fee + tip) x gasLimit >= the $5 floor
      const windowBase = (((GWEI * 1125n + 999n) / 1000n) * 1125n + 999n) / 1000n;
      const kept = BigInt(r.probe.effectiveProfitWei) - BigInt(r.gasLimit) * (windowBase + BigInt(r.maxPriorityFeePerGas));
      assert.ok(kept >= E.usdMicroToWei(5_000_000n, 3_000_000_000n), `${kept}`);
    });
  });

  it("a net under the floor itself is still refused DISCOVERY_PROFIT_BELOW_FLOOR", async () => {
    const oppId = "fluid-spread:1:leg1:leg2";
    const mock = createMockEvm({ chainId: 1, executor: EXECUTOR, onCall: probeExecutor(3_000_000n), baseFeeWei: GWEI });
    await withLive({ env: { UNIV4_FLUID_NATIVE_USD: "3000" }, routes: discoveryRoute(1, oppId), mock }, async ({ live }) => {
      // the arb floor is $2.00: $1.99 of net is refused whatever the bid
      const netWei = (1_990_000n * ETH) / 3_000_000_000n;
      assert.throws(() => live.bindDiscoveryPlan(bindArgs(1, oppId, { baseFee: GWEI, grossProfitWei: netWei * 2n, netProfitWei: netWei })), /DISCOVERY_PROFIT_BELOW_FLOOR/);
    });
  });

  it("HyperEVM: a $500 feed arb in the same execute as a discovery plan broadcasts with a shrunk, cost-capped tip (was TX_COST_ABOVE_CAP)", async () => {
    const oppId = "fluid-spread:999:leg1:leg2";
    const mock = createMockEvm({ chainId: 999, executor: EXECUTOR, onCall: probeExecutor(500_000_000n), baseFeeWei: HYPER_BASE_FEE, estimateGas: 250_000n });
    await withLive({ chainId: 999, env: { UNIV4_FLUID_NATIVE_USD_999: "35" }, routes: discoveryRoute(999, oppId), mock }, async ({ live }) => {
      const plan = live.bindDiscoveryPlan(bindArgs(999, oppId, { baseFee: HYPER_BASE_FEE, grossProfitWei: ETH / 2n, netProfitWei: ETH / 3n, amounts: [10_000_000n, 30_000_000n] }));
      const res = await live.execute({ ...feedArgs(999, "u999", { grossProfitUsdMicros: 500_000_000n }), discoveryPlans: [plan] });
      const feed = res.results.find((r) => r.id === "univ4_fluid:u999");
      assert.equal(feed.outcome, "BROADCAST", JSON.stringify(res.results));
      const worst = BigInt(feed.gasLimit) * BigInt(feed.maxFeePerGas);
      assert.ok(worst <= ETH / 100n, `${worst}`);
      // the tip shrank to what the 0.01 HYPE cost cap leaves over the base part, far under the 500 gwei ceiling
      assert.ok(BigInt(feed.maxPriorityFeePerGas) < 500n * GWEI);
      assert.equal(BigInt(feed.maxFeePerGas), (ETH / 100n) / BigInt(feed.gasLimit));
    });
  });

  it("sizeFlashloan keeps net - bid >= minNetProfitWei; without it the share bid is unchanged", () => {
    const args = {
      sources: [{ kind: "MORPHO", provider: A(0xb0), token: USDC, capacity: 1_000n }], quote: (amount) => amount + 100n,
      maxBorrow: 1_000n, gasUnits: 100_000n, baseFeePerGasWei: 1n, l1DataFeeWei: 0n, weiNumerator: 10n ** 12n, weiDenominator: 1n,
      maxPriorityCapWei: 10n ** 30n, bidShareBps: 5_000n,
    };
    const open = sizeFlashloan(args);
    assert.equal(open.priorityBidWei, open.netProfitWei / 2n);
    const floor = (open.netProfitWei * 3n) / 4n;
    const kept = sizeFlashloan({ ...args, minNetProfitWei: floor });
    assert.equal(kept.netProfitWei - kept.priorityBidWei, floor);
    assert.equal(kept.priorityFeePerGasWei, kept.priorityBidWei / 100_000n);
    assert.equal(computeProfitShareBidWei(10n, 100n, 5_000n, 10n), 0n);
    assert.equal(computeProfitShareBidWei(101n, 30n, 5_000n), 30n);
  });
});

describe("follow-ups", () => {
  it("gasAsset names each fee-cap row's native asset", () => {
    const spec = P.univ4FluidLiveSpec({});
    assert.equal(spec.gasAsset(999), "HYPE");
    assert.equal(spec.gasAsset(43114), "AVAX");
    assert.equal(spec.gasAsset(1), "ETH");
    // the defaults are unchanged: base-fee caps and the priority ceiling only, no cost cap or floor rows
    assert.deepEqual(Object.keys(spec.capDefaults(999)).sort(), ["maxFeeGwei", "maxPriorityGwei"]);
  });
});
