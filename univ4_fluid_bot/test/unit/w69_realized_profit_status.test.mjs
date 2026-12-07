/**
 * W69 (Lane B): the univ4_fluid_bot status carries REALIZED profit (the V3 executor's ProfitSwept log of a landed
 * transaction, with the gas it paid) beside the SIMULATED soak totals, never in place of them. Offline: every RPC /
 * relay is the in-memory mock in keepers_evm/test/unit/live_harness.mjs.
 */
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";

import * as S from "../../../keepers_evm/evm_live_signer.mjs";
import * as E from "../../../keepers_evm/executor_v3_encoder.mjs";
import { GWEI, armedEnv as harnessArmedEnv, createMockEvm, tempDir, writeKeyFile } from "../../../keepers_evm/test/unit/live_harness.mjs";
import { mineSwept } from "../../../keepers_evm/test/unit/realized_profit_fixture.mjs";
import { univ4FluidLiveSpec } from "../../univ4_fluid_live_plans.mjs";
import { buildSampleOpportunities, loadRunnerConfig, openUniv4FluidLive, runScanOnce } from "../../univ4_fluid_runner.mjs";
import { createSafetyBreaker } from "../../rpc_safety.mjs";

const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const NOW = 1_800_000_000_000;
const EXECUTOR = A(0xe6e6);
const PM = A(0x4444);
const USDC = A(0x10);
const WETH = A(0x20);
const ACTUAL = 60_000_000n; // $60 USDC: what the probe simulates
const SWEPT = 57_100_000n; // what the landed transaction really swept
const GAS = 210_000n * 12n * GWEI; // the mock's receipt: gasUsed x effectiveGasPrice
// univ4Route() swaps through the hook A(0x80): the owner allow-lists it on chain 1
const armedEnv = (prefix, opts) => ({ ...harnessArmedEnv(prefix, opts), UNIV4_FLUID_HOOK_ALLOWLIST_1: A(0x80) });
const HOOKED_POOL = { currency0: USDC, currency1: WETH, fee: 8_388_608, tickSpacing: 60, hooks: A(0x80) };
const STATIC_POOL = { currency0: USDC, currency1: WETH, fee: 500, tickSpacing: 10, hooks: `0x${"0".repeat(40)}` };
const univ4Route = () => ({
  chainId: 1, path: "UNIV4_UNLOCK", poolManager: PM, profitToken: USDC, profitTokenDecimals: 6, profitTokenPriceUsd: "1", minProfit: "1000000",
  steps: [
    { kind: "v4Swap", poolManager: PM, currency0: USDC, currency1: WETH, fee: 8_388_608, tickSpacing: 60, hooks: A(0x80), zeroForOne: true, amountSpecified: "-1000000000" },
    { kind: "v4Swap", poolManager: PM, currency0: USDC, currency1: WETH, fee: 500, tickSpacing: 10, zeroForOne: false, amountSpecified: "-333333333333333333" },
    { kind: "v4Take", poolManager: PM, currency: USDC, to: "$EXECUTOR", amount: "6000000" },
  ],
});
const feedWithRoute = () => {
  const feed = buildSampleOpportunities(NOW);
  feed.univ4Opportunities[0].execution = univ4Route();
  feed.univ4Opportunities[0].hops = feed.univ4Opportunities[0].hops.map((h, i) => ({ ...h, poolKey: i === 0 ? HOOKED_POOL : STATIC_POOL }));
  return feed;
};
const mockExecutor = (actual) => ({ to, data }) => {
  if (to !== EXECUTOR) return null;
  if (data.slice(0, 10) !== E.V3_SELECTORS.executeUniV4Unlock) return { revert: E.encodeV3Error("Unauthorized()") };
  const minProfit = E.abiDecode(["address", "bytes", "address", "uint256"], `0x${data.slice(10)}`)[3];
  return minProfit > actual ? { revert: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [actual, minProfit]) } : { result: "0x" };
};

/** Both blocks, side by side: the simulated soak totals (unchanged shape) and the realized block of chain 1. */
function bothBlocks(doc) {
  assert.equal(doc.soakMetrics.schema, "apex.soak_metrics.v1");
  assert.match(doc.soakMetrics.simulatedNetProfitUsdTotal, /^-?\d+\.\d{6}$/, "the simulated total is still reported");
  assert.match(doc.soakMetrics.simulatedNetProfitUsdMicroTotal, /^-?\d+$/);
  assert.equal(doc.realizedProfit.schema, "apex.realized_profit.v1");
  assert.equal(doc.liveSigner.armed, true);
  return doc.realizedProfit.chains["1"];
}

describe("univ4_fluid_bot realized profit", () => {
  it("a landed UniV4 unlock sweep shows in USDC base units with its gas in wei, beside the simulated soak totals", async () => {
    const dir = tempDir();
    const mock = createMockEvm({ executor: EXECUTOR, onCall: mockExecutor(ACTUAL) });
    try {
      const keyFile = writeKeyFile(dir);
      const env = { ...armedEnv("UNIV4_FLUID", { keyFile, executor: EXECUTOR }), UNIV4_FLUID_NATIVE_USD: "3000" };
      const cfg = loadRunnerConfig({ ...env, UNIV4_FLUID_LIVE_ARMED: "0", UNIV4_FLUID_STATE_DIR: dir });
      const breaker = createSafetyBreaker({ statePath: cfg.breakerStatePath, haltPath: cfg.haltPath });
      const live = await openUniv4FluidLive({ env, cfg, armedConfig: S.resolveLiveArming(env, univ4FluidLiveSpec(env)).config, breaker, deps: { live: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] } } });
      try {
        const scan = () => runScanOnce({ env: { UNIV4_FLUID_LIVE_ARMED: "0" }, config: cfg, breaker, inputs: feedWithRoute(), now: () => NOW, live });
        const first = (await scan()).status;
        assert.equal(first.liveExecution.broadcast, 1, JSON.stringify(first.liveExecution));
        assert.equal(bothBlocks(first).sweptTxs, 0, "a broadcast realizes nothing");
        const hash = S.parseSignedEip1559(mock.bundleTxs()[0]).hash;
        mineSwept(mock, hash, { token: USDC, profit: SWEPT, path: "UNIV4_UNLOCK" });
        const realized = bothBlocks((await scan()).status);
        assert.deepEqual([realized.sweptTxs, realized.sweptByToken, realized.gasPaidWei], [1, { [USDC]: SWEPT.toString() }, GAS.toString()]);
        assert.deepEqual([realized.nativeSweptWei, realized.netNativeWei], ["0", (-GAS).toString()], "USDC stays in its own units");
        assert.equal(realized.lastHash, hash);
      } finally {
        live.close();
      }
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});
