/**
 * W69 (Lane B): the evm_hidden_edges_bot status carries REALIZED profit (the V3 executor's ProfitSwept log of a landed
 * transaction, with the gas it paid) beside the SIMULATED soak totals, never in place of them. Offline: every RPC /
 * relay is the in-memory mock in keepers_evm/test/unit/live_harness.mjs.
 */
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";

import * as S from "../../../keepers_evm/evm_live_signer.mjs";
import * as E from "../../../keepers_evm/executor_v3_encoder.mjs";
import { GWEI, armedEnv, createMockEvm as createMockEvmAt, tempDir, writeKeyFile } from "../../../keepers_evm/test/unit/live_harness.mjs";
import { mineSwept } from "../../../keepers_evm/test/unit/realized_profit_fixture.mjs";
import { armedScanFixture, withSampleOracle } from "./armed_morpho_fixture.mjs";
import { hiddenEdgesLiveSpec } from "../../hidden_edges_live_plans.mjs";
import { buildConfig, openHiddenEdgesLive, runCycle } from "../../hidden_edges_runner.mjs";
import { createCircuitBreaker } from "../../rpc_and_safety.mjs";

const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const NOW = 1_800_000_000_000;
const createMockEvm = (o = {}) => createMockEvmAt({ now: () => NOW, ...o });
const EXECUTOR = A(0xe5e5);
const LOAN = A(0x10);
const MARKET = `0x${"ab".repeat(32)}`;
const SAMPLE_HEAD = 24_000_000n;
const ACTUAL = 50_000_000n; // what the probe simulates (a 6-decimal loan token)
const SWEPT = 48_700_000n; // what the landed transaction really swept
const GAS = 210_000n * 12n * GWEI; // the mock's receipt: gasUsed x effectiveGasPrice
const morphoRoute = () => ({
  chainId: 1, loanToken: LOAN, profitTokenDecimals: 6, profitTokenPriceUsd: "1", minProfit: "1000",
  unwind: [{ kind: "uniV3ExactInputSingle", router: A(0x20), tokenIn: A(0x30), tokenOut: LOAN, fee: 500, recipient: "$EXECUTOR" }],
});
const v3Executor = (actual) => ({ to, data }) => {
  if (to !== EXECUTOR) return null;
  if (data.slice(0, 10) !== E.V3_SELECTORS.executeMorphoPreLiq) return { revert: E.encodeV3Error("Unauthorized()") };
  const minProfit = E.abiDecode(["address", "bytes", `${E.STEP_TUPLE}[]`, "address", "uint256"], `0x${data.slice(10)}`)[4];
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

describe("evm_hidden_edges_bot realized profit", () => {
  it("a landed Morpho PreLiq sweep shows in loan-token base units with its gas in wei, beside the simulated soak totals", async () => {
    const dir = tempDir();
    const mock = createMockEvm({ executor: EXECUTOR, headNumber: SAMPLE_HEAD, onCall: withSampleOracle(v3Executor(ACTUAL)) });
    try {
      const stateDir = path.join(dir, "state", "evm_hidden_edges_bot");
      const keyFile = writeKeyFile(dir);
      const scanFix = armedScanFixture(dir, { headNumber: SAMPLE_HEAD, nowMs: NOW });
      const env = { ...armedEnv("HIDDEN_EDGES", { keyFile, executor: EXECUTOR }), ...scanFix.env, HIDDEN_EDGES_MORPHO_ROUTES_JSON: JSON.stringify({ [MARKET]: morphoRoute() }), HIDDEN_EDGES_NATIVE_USD: "3000" };
      const cfg = buildConfig({ ...env, HIDDEN_EDGES_LIVE_ARMED: "0" }, { stateDir });
      const breaker = createCircuitBreaker({ stateDir: cfg.stateDir, ...cfg.breaker, now: () => NOW });
      const live = await openHiddenEdgesLive({ env, cfg, armedConfig: S.resolveLiveArming(env, hiddenEdgesLiveSpec(env)).config, breaker, deps: { live: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [path.join(dir, "GLOBAL_HALT")] } }, now: () => NOW });
      try {
        const cycle = (n) => runCycle({ cfg, now: () => NOW, cycle: n, sample: false, breaker, rpcFor: scanFix.rpcFor, lastAlerts: new Map(), say: () => {}, live });
        const first = await cycle(1);
        assert.equal(first.liveExecution.broadcast, 1, JSON.stringify(first.liveExecution));
        assert.equal(bothBlocks(first).sweptTxs, 0, "a broadcast realizes nothing");
        const hash = S.parseSignedEip1559(mock.bundleTxs()[0]).hash;
        mineSwept(mock, hash, { token: LOAN, profit: SWEPT, path: "MORPHO_PRELIQ" });
        const realized = bothBlocks(await cycle(2));
        assert.deepEqual([realized.sweptTxs, realized.sweptByToken, realized.gasPaidWei], [1, { [LOAN]: SWEPT.toString() }, GAS.toString()]);
        assert.deepEqual([realized.nativeSweptWei, realized.netNativeWei], ["0", (-GAS).toString()], "the loan token stays in its own units");
        assert.equal(realized.lastHash, hash);
      } finally {
        live.close();
      }
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});
