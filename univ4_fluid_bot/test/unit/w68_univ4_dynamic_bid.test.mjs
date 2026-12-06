/**
 * W68 (Lane B) univ4_fluid_bot dynamic bid: the bot signs with the same competitive bid spec keepers_evm ships
 * (keeperDynamicBidSpec): base-fee-only fee caps, keepers' 500 gwei Ethereum priority ceiling, the bid as
 * UNIV4_FLUID_PRIORITY_BID_BPS of the simulated net, and HyperEVM (999) / Avalanche (43114) fee-cap rows that admit the
 * measured base fee. UNIV4_FLUID_MAX_TX_COST_ETH_<id>, the minimum net profit, the rolling revert budget and the
 * breaker are unchanged and still bound every spend; the signer's computePriorityBid stays authoritative.
 * "Before" is the spec as shipped until now: inclusive caps, the signer's default rows and env.example's 5 gwei tip.
 * Offline: in-memory chain, relays and sequencer from live_harness.mjs, throwaway test keys; nothing is sent.
 */
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";

import * as S from "../../../keepers_evm/evm_live_signer.mjs";
import * as E from "../../../keepers_evm/executor_v3_encoder.mjs";
import { GWEI, SEQUENCER_URL, armedEnv, createMockEvm, tempDir, writeKeyFile } from "../../../keepers_evm/test/unit/live_harness.mjs";
import * as P from "../../univ4_fluid_live_plans.mjs";
import * as R from "../../univ4_fluid_runner.mjs";
import * as RS from "../../rpc_safety.mjs";

const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const ETH = 10n ** 18n;
const EXECUTOR = A(0xe6e6);
const PM = A(0x4444);
const USDC = A(0x10);
const WETH = A(0x20);
const MAX_TX_COST_1 = (5n * ETH) / 100n; // 0.05 ETH, unchanged
const MAX_TX_COST_999 = ETH / 100n; // 0.01 HYPE (the signer's off-Ethereum default), unchanged
const CEILING = 500n * GWEI;
const BID_BPS = 5_000n; // the signer's default UNIV4_FLUID_PRIORITY_BID_BPS (env.example ships the same 5000)
const OLD_ETH_TIP_CAP = 5n * GWEI;
const HYPER_BASE_FEE = 4_170_000_000n; // the measured HyperEVM base fee, 4.17 gwei
const ETH_USD = 3_000_000_000n;
const HYPE_USD = 35_000_000n;

/** The spec as shipped before this change: no base-only flag, no rows (signer defaults), env.example's 5 gwei tip. */
const legacySpec = (env) => {
  const { maxFeeCapsBaseOnly, capDefaults, ...rest } = P.univ4FluidLiveSpec(env);
  return rest;
};
const LEGACY_ENV_1 = { UNIV4_FLUID_MAX_PRIORITY_GWEI_1: "5" };

const unlockRoute = (chainId) => ({
  chainId, path: "UNIV4_UNLOCK", poolManager: PM, profitToken: USDC, profitTokenDecimals: 6, profitTokenPriceUsd: "1", minProfit: "1",
  steps: [
    { kind: "v4Swap", poolManager: PM, currency0: USDC, currency1: WETH, fee: 500, tickSpacing: 10, zeroForOne: true, amountSpecified: "-1000000000" },
    { kind: "v4Swap", poolManager: PM, currency0: USDC, currency1: WETH, fee: 3000, tickSpacing: 60, zeroForOne: false, amountSpecified: "-333333333333333333" },
    { kind: "v4Take", poolManager: PM, currency: USDC, to: "$EXECUTOR", amount: "1" },
  ],
});

const minProfitOf = (data) => {
  const sel = data.slice(0, 10);
  if (sel === E.V3_SELECTORS.executeUniV4Unlock) return E.abiDecode(["address", "bytes", "address", "uint256"], `0x${data.slice(10)}`)[3];
  if (sel === E.V3_SELECTORS.executeFlashSteps) return E.abiDecode(["uint8", "address", "address", "uint256", `${E.STEP_TUPLE}[]`, "address", "uint256"], `0x${data.slice(10)}`)[6];
  return null;
};
/** The executor probes `actual` USDC (6 decimals) of profit: the MAX_UINT probe reverts InsufficientProfit(actual, ...). */
const probeExecutor = (actual) => ({ to, data }) => {
  if (to !== EXECUTOR) return null;
  const minProfit = minProfitOf(data);
  if (minProfit === null) return { revert: E.encodeV3Error("Unauthorized()") };
  return minProfit > actual ? { revert: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [actual, minProfit]) } : { result: "0x" };
};

const chainEnv = (chainId, extra = {}) => ({
  ...(chainId === 1 ? {} : { [`UNIV4_FLUID_SUBMIT_MODE_${chainId}`]: "sequencer", [`UNIV4_FLUID_SEQUENCER_URLS_${chainId}`]: SEQUENCER_URL }),
  ...extra,
});

/** Sign one V3 plan worth `profitUsdMicros` (probed) through the shared signer under `spec`; returns the signer's result. */
async function signOnce({ chainId = 1, spec = P.univ4FluidLiveSpec, extra = {}, profitUsdMicros, baseFeeWei = 10n * GWEI, nativeUsdMicro = ETH_USD }) {
  const dir = tempDir("apex-w68-univ4-bid-");
  const mock = createMockEvm({ chainId, executor: EXECUTOR, baseFeeWei, onCall: probeExecutor(profitUsdMicros) });
  try {
    const env = armedEnv("UNIV4_FLUID", { keyFile: writeKeyFile(dir), chainId, executor: EXECUTOR, extra: chainEnv(chainId, extra) });
    const arming = S.resolveLiveArming(env, spec(env));
    assert.equal(arming.armed, true);
    const session = await S.openEvmLiveSession({
      config: arming.config, env, stateDir: path.join(dir, "state"),
      deps: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] },
    });
    try {
      const { binding } = E.bindV3Route(unlockRoute(chainId), { executor: EXECUTOR, nativeUsdMicro });
      const plan = { id: `univ4_fluid:bid-${profitUsdMicros}`, source: "univ4", chainId, kind: "V3", to: EXECUTOR, data: binding.data, value: 0n, v3: binding };
      const r = (await session.executePlans([plan])).results[0];
      return { r, chain: arming.config.chains.get(chainId), sent: mock.state.relayLog.length + mock.state.sequencerLog.length };
    } finally {
      session.close();
    }
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}
const gwei = (wei) => `${(Number(wei) / 1e9).toFixed(2)} gwei`;

// ---------------------------------------------------------------------------------------------------------------
describe("W68 univ4 dynamic bid: configuration", () => {
  it("chain 1: base-fee-only caps, keepers' 500 gwei ceiling, the cost cap and base-fee cap unchanged; explicit tips still win", () => {
    const env = armedEnv("UNIV4_FLUID", { keyFile: "/k", executor: EXECUTOR });
    const loaded = S.loadEvmLiveConfig(env, P.univ4FluidLiveSpec(env));
    assert.deepEqual(loaded.problems, []);
    const c = loaded.config.chains.get(1);
    assert.deepEqual([c.maxFeeCapsBaseOnly, c.maxPriorityFeeWei, c.maxFeeWei, c.maxTxCostWei], [true, CEILING, 60n * GWEI, MAX_TX_COST_1]);
    assert.equal(CEILING, BigInt(S.KEEPER_DYNAMIC_PRIORITY_CEILING_GWEI[1]) * GWEI, "the same ceiling keepers_evm ships");
    assert.equal(loaded.config.priorityBidBps, Number(BID_BPS), "the bid share is the bot's own UNIV4_FLUID_PRIORITY_BID_BPS");
    const pinned = { ...env, ...LEGACY_ENV_1 };
    assert.equal(S.loadEvmLiveConfig(pinned, P.univ4FluidLiveSpec(pinned)).config.chains.get(1).maxPriorityFeeWei, OLD_ETH_TIP_CAP, "an explicit per-chain tip is honoured");
    assert.equal(S.loadEvmLiveConfig({ ...env, UNIV4_FLUID_PRIORITY_BID_BPS: "9600" }, P.univ4FluidLiveSpec(env)).ok, false, "the share stays bounded at 95%");
    // the shared defaults of the other bots are untouched
    assert.deepEqual(S.defaultChainCaps(1), { maxFeeGwei: "60", maxPriorityGwei: "5", minPriorityGwei: "0.01", maxGasLimit: 2_500_000, maxTxCostEth: "0.05" });
  });

  it("chains 999 and 43114: rows that admit the measured base fee, with the cost cap and gas limit left at the signer defaults", () => {
    for (const [cid, baseCapGwei] of [[999, 20n], [43114, 25n]]) {
      const env = armedEnv("UNIV4_FLUID", { keyFile: "/k", chainId: cid, executor: EXECUTOR, extra: chainEnv(cid) });
      const loaded = S.loadEvmLiveConfig(env, P.univ4FluidLiveSpec(env));
      assert.deepEqual(loaded.problems, [], String(cid));
      const c = loaded.config.chains.get(cid);
      assert.deepEqual([c.maxFeeCapsBaseOnly, c.maxFeeWei, c.maxPriorityFeeWei, c.maxTxCostWei, c.maxGasLimit], [true, baseCapGwei * GWEI, CEILING, MAX_TX_COST_999, 8_000_000n], String(cid));
      const before = S.loadEvmLiveConfig(env, legacySpec(env)).config.chains.get(cid);
      assert.equal(before.maxFeeWei, 2n * GWEI, `${cid} used the 2 gwei signer default`);
      assert.equal(before.maxTxCostWei, c.maxTxCostWei, `${cid}: the per-transaction cost cap is not raised`);
      const over = { ...env, [`UNIV4_FLUID_MAX_FEE_GWEI_${cid}`]: "3" };
      assert.equal(S.loadEvmLiveConfig(over, P.univ4FluidLiveSpec(over)).config.chains.get(cid).maxFeeWei, 3n * GWEI, `${cid}: the owner override wins`);
    }
    assert.ok(HYPER_BASE_FEE * 1_125n / 1_000n < 20n * GWEI, "the one-block window over 4.17 gwei fits the 20 gwei row");
    assert.deepEqual(Object.keys(P.UNIV4_FLUID_FEE_CAP_ROWS).map(Number).filter((id) => !P.NO_L1_DATA_FEE_CHAIN_IDS.has(id)), [], "rows only on executable chains");
  });
});

// ---------------------------------------------------------------------------------------------------------------
describe("W68 univ4 dynamic bid: signed bids, before and after (chain 1, 10 gwei base fee, 300,000 gas)", () => {
  it("a large profit bids above the old 5 gwei cap within share x profit, the ceiling and 0.05 ETH; a small profit stays small", async (t) => {
    const rows = [];
    for (const usd of [20n, 100n, 1_000n, 100_000n]) {
      const profitUsdMicros = usd * 1_000_000n;
      const before = (await signOnce({ spec: legacySpec, extra: LEGACY_ENV_1, profitUsdMicros })).r;
      const { r: after, sent } = await signOnce({ profitUsdMicros });
      assert.equal(before.outcome, "BROADCAST", JSON.stringify(before));
      assert.equal(after.outcome, "BROADCAST", JSON.stringify(after));
      assert.ok(sent > 0);
      const gasLimit = BigInt(after.gasLimit);
      const tip = BigInt(after.maxPriorityFeePerGas);
      const profitWei = BigInt(after.probe.effectiveProfitWei);
      assert.ok(gasLimit * tip <= (profitWei * BID_BPS) / 10_000n, `$${usd}: bid total <= share x profit`);
      assert.ok(tip <= CEILING, `$${usd}: tip within the priority ceiling`);
      assert.ok(gasLimit * BigInt(after.maxFeePerGas) <= MAX_TX_COST_1, `$${usd}: worst case within 0.05 ETH`);
      assert.ok(gasLimit * BigInt(before.maxFeePerGas) <= MAX_TX_COST_1);
      assert.ok(BigInt(before.maxPriorityFeePerGas) <= OLD_ETH_TIP_CAP);
      rows.push({ usd, before: BigInt(before.maxPriorityFeePerGas), after: tip, worstWei: gasLimit * BigInt(after.maxFeePerGas) });
      t.diagnostic(`$${usd} probed: tip before ${gwei(before.maxPriorityFeePerGas)}, after ${gwei(tip)}; worst case ${Number(gasLimit * BigInt(after.maxFeePerGas)) / 1e18} ETH`);
    }
    const [small, medium, large, huge] = rows;
    assert.equal(small.after, small.before, "a small profit's bid is unchanged");
    assert.ok(small.after < OLD_ETH_TIP_CAP, "and stays below the old cap");
    assert.ok(medium.after > OLD_ETH_TIP_CAP && large.after > medium.after, "larger profits bid more, above the old 5 gwei cap");
    assert.equal(large.before, OLD_ETH_TIP_CAP, "before: every contested-size plan was pinned at 5 gwei");
    assert.equal(huge.after, large.after, "past the cost cap the bid stops growing");
    assert.ok(huge.worstWei <= MAX_TX_COST_1 && huge.worstWei > (MAX_TX_COST_1 * 99n) / 100n, "the 0.05 ETH cost cap is what binds");
  });

  it("an explicit UNIV4_FLUID_MAX_PRIORITY_GWEI_1=5 still caps the signed tip", async () => {
    const { r } = await signOnce({ extra: LEGACY_ENV_1, profitUsdMicros: 1_000_000_000n });
    assert.equal(r.outcome, "BROADCAST");
    assert.equal(BigInt(r.maxPriorityFeePerGas), OLD_ETH_TIP_CAP);
  });
});

// ---------------------------------------------------------------------------------------------------------------
describe("W68 univ4 dynamic bid: HyperEVM (999) at the measured 4.17 gwei base fee", () => {
  it("before: refused BASE_FEE_ABOVE_CAP; after: signed to the sequencer, the tip bounded by the unchanged 0.01 HYPE cost cap", async (t) => {
    const before = await signOnce({ chainId: 999, spec: legacySpec, profitUsdMicros: 50_000_000n, baseFeeWei: HYPER_BASE_FEE, nativeUsdMicro: HYPE_USD });
    assert.equal(before.r.outcome, "GAS_CAP");
    assert.match(before.r.reason, /^BASE_FEE_ABOVE_CAP/);
    assert.equal(before.sent, 0);
    for (const usd of [5n, 50n, 5_000n]) {
      const { r, sent } = await signOnce({ chainId: 999, profitUsdMicros: usd * 1_000_000n, baseFeeWei: HYPER_BASE_FEE, nativeUsdMicro: HYPE_USD });
      assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
      assert.equal(r.mode, "sequencer");
      assert.equal(sent, 1);
      const gasLimit = BigInt(r.gasLimit);
      const tip = BigInt(r.maxPriorityFeePerGas);
      assert.ok(gasLimit * BigInt(r.maxFeePerGas) <= MAX_TX_COST_999, `$${usd}: worst case within 0.01 HYPE`);
      assert.ok(gasLimit * tip <= (BigInt(r.probe.effectiveProfitWei) * BID_BPS) / 10_000n, `$${usd}: bid total <= share x profit`);
      assert.equal(BigInt(r.maxFeePerGas) - tip, 2n * HYPER_BASE_FEE, "base part: 2x base-fee headroom, under the 20 gwei row");
      t.diagnostic(`999 $${usd} probed: tip ${gwei(tip)}, worst case ${Number(gasLimit * BigInt(r.maxFeePerGas)) / 1e18} HYPE`);
    }
  });
});

// ---------------------------------------------------------------------------------------------------------------
describe("W68 univ4 dynamic bid: the discovery revert-budget reservation still bounds the worst case", () => {
  it("a rich discovery plan bids above 5 gwei, yet gasLimit x maxFeePerGas <= gasUnits x feeCapWei <= the rolling budget", async () => {
    const dir = tempDir("apex-w68-univ4-bid-");
    const mock = createMockEvm({ chainId: 1, executor: EXECUTOR, onCall: probeExecutor(300_000_000n), baseFeeWei: GWEI, estimateGas: 150_000n });
    const oppId = "fluid-spread:1:leg1:leg2";
    const route = {
      chainId: 1, path: "FLASH_STEPS", profitToken: USDC, minProfit: "1", profitTokenDecimals: 6, profitTokenPriceUsd: "1",
      flash: { amount: "FROM_PLAN", kind: "FROM_SOURCE", provider: "FROM_SOURCE", loanToken: USDC },
      steps: [{ kind: "fluidSwapIn", dex: A(0xf1), swap0to1: true, tokenIn: USDC, tokenOut: WETH, amountIn: "FROM_BORROW", amountOutMin: "FROM_LEG_0_OUT", to: "$EXECUTOR" }],
    };
    try {
      // a 4 gwei base-fee cap: the per-gas ceiling of a base-fee-only chain is base cap + priority ceiling, so only the
      // reservation (the $5 rolling budget over 200,000 gas, 8.33 gwei) narrows the discovery fee cap
      const env = {
        ...armedEnv("UNIV4_FLUID", { keyFile: writeKeyFile(dir), executor: EXECUTOR }), UNIV4_FLUID_MAX_FEE_GWEI_1: "4",
        UNIV4_FLUID_NATIVE_USD: "3000", UNIV4_FLUID_STATE_DIR: path.join(dir, "state"), UNIV4_FLUID_EXECUTION_ROUTES_JSON: JSON.stringify({ [oppId]: route }),
      };
      const cfg = R.loadRunnerConfig({ ...env, UNIV4_FLUID_LIVE_ARMED: "0" });
      const breaker = RS.createSafetyBreaker({ statePath: cfg.breakerStatePath, haltPath: cfg.haltPath });
      const live = await R.openUniv4FluidLive({
        env, cfg, armedConfig: S.resolveLiveArming(env, P.univ4FluidLiveSpec(env)).config, breaker,
        deps: { live: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] } },
      });
      try {
        const plan = live.bindDiscoveryPlan({
          scan: { chainId: 1, baseFeePerGasWei: GWEI }, config: { gasUnits: "200000" },
          candidate: { opportunityId: oppId, legs: [{ venue: "fluid" }] }, amounts: [10_000_000n, 40_000_000n],
          sized: { source: { kind: "MORPHO", provider: A(0xb0), token: USDC }, borrowAmount: 10_000_000n, grossProfitWei: ETH / 10n,
            netProfitWei: (9n * ETH) / 100n, priorityBidWei: 0n, priorityFeePerGasWei: 0n },
        });
        const rollingBudgetWei = (5n * ETH) / 3_000n; // UNIV4_FLUID_MAX_ROLLING_GAS_USD 5.00 at $3,000
        assert.equal(plan.reservedCostWei, 200_000n * plan.feeCapWei);
        assert.ok(plan.reservedCostWei <= rollingBudgetWei, "the reservation fits the rolling revert budget");
        assert.ok(plan.feeCapWei > 4n * GWEI, "the per-gas cap is no longer pinned to the base-fee cap");
        const exec = await live.execute({ candidates: [], feedById: new Map(), gateById: new Map(), discoveryPlans: [plan] });
        assert.equal(exec.broadcast, 1, JSON.stringify(exec.results));
        const r = exec.results[0];
        assert.ok(BigInt(r.gasLimit) <= 200_000n && BigInt(r.maxFeePerGas) <= plan.feeCapWei, JSON.stringify(r));
        assert.ok(BigInt(r.gasLimit) * BigInt(r.maxFeePerGas) <= plan.reservedCostWei, "worst case within the reservation");
        assert.ok(BigInt(r.maxPriorityFeePerGas) > OLD_ETH_TIP_CAP, "the discovery bid clears the old 5 gwei cap");
      } finally {
        live.close();
      }
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});
