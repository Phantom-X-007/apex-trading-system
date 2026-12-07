/**
 * W69 (Lane B): the oracle_rebase_bot status carries REALIZED profit (the V3 executor's ProfitSwept log of a landed
 * transaction, net of the gas it paid) beside the SIMULATED soak totals, never in place of them. Offline: every RPC /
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
import { oracleRebaseLiveSpec } from "../../oracle_rebase_live_plans.mjs";
import { buildConfig, openOracleRebaseLive, runCycle } from "../../oracle_rebase_runner.mjs";
import { createCircuitBreaker } from "../../rpc_safety.mjs";

const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const NOW = 1_800_000_000_000;
const createMockEvm = (o = {}) => createMockEvmAt({ now: () => NOW, ...o });
const EXECUTOR = A(0xe7e7);
const WSTETH = A(0x31);
const WETH = E.WRAPPED_NATIVE_BY_CHAIN[1];
const ACTUAL = 20_000_000_000_000_000n; // 0.02 WETH: what the probe simulates
const SWEPT = 19_400_000_000_000_000n; // what the landed transaction really swept (the pool moved a little)
const GAS = 210_000n * 12n * GWEI; // the mock's receipt: gasUsed x effectiveGasPrice
const rebaseRoute = () => ({
  chainId: 1, path: "FLASH_STEPS", profitToken: WETH, minProfit: "1000000000000000", flashUsdMicroToRaw: "1000000000000",
  flash: { kind: "BALANCER", provider: A(0xba), loanToken: WETH, amount: "FROM_PLAN" },
  steps: [
    { kind: "uniV3ExactInputSingle", router: A(0x33), tokenIn: WETH, tokenOut: WSTETH, fee: 100, recipient: "$EXECUTOR" },
    { kind: "erc4626Redeem", vault: WSTETH, asset: WETH, receiver: "$EXECUTOR", owner: "$EXECUTOR" },
  ],
});
const mockExecutor = (actual) => ({ to, data }) => {
  if (to !== EXECUTOR) return null;
  const minProfit = E.abiDecode(["uint8", "address", "address", "uint256", `${E.STEP_TUPLE}[]`, "address", "uint256"], `0x${data.slice(10)}`)[6];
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

describe("oracle_rebase_bot realized profit", () => {
  it("a landed WETH sweep shows as realized, net of gas, beside the simulated soak totals; a restart keeps it", async () => {
    const dir = tempDir();
    const mock = createMockEvm({ executor: EXECUTOR, onCall: mockExecutor(ACTUAL) });
    try {
      const stateDir = path.join(dir, "state", "oracle_rebase_bot");
      const keyFile = writeKeyFile(dir);
      const env = { ...armedEnv("ORACLE_REBASE", { keyFile, executor: EXECUTOR }), ORACLE_REBASE_EXECUTION_ROUTES_JSON: JSON.stringify({ "rebase-eth-wsteth-daily-01": rebaseRoute() }) };
      const cfg = buildConfig({ ...env, ORACLE_REBASE_LIVE_ARMED: "0" }, { stateDir });
      const breaker = createCircuitBreaker({ stateDir, ...cfg.breaker, now: () => NOW });
      const openLive = () => openOracleRebaseLive({ env, cfg, armedConfig: S.resolveLiveArming(env, oracleRebaseLiveSpec(env)).config, breaker, deps: { live: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] } }, now: () => NOW });
      const cycle = (live, n) => runCycle({ cfg, now: () => NOW, cycle: n, sample: true, breaker, rpcFor: () => null, lastAlerts: new Map(), rateHistory: new Map(), say: () => {}, live });
      let live = await openLive();
      const first = await cycle(live, 1);
      assert.equal(first.liveExecution.broadcast, 1, JSON.stringify(first.liveExecution));
      assert.equal(bothBlocks(first).sweptTxs, 0, "a broadcast realizes nothing");
      const hash = S.parseSignedEip1559(mock.bundleTxs()[0]).hash;
      mineSwept(mock, hash, { token: WETH, profit: SWEPT, path: "FLASH_STEPS" });
      const second = await cycle(live, 2);
      live.close();
      const realized = bothBlocks(second);
      assert.deepEqual([realized.sweptTxs, realized.sweptByToken, realized.gasPaidWei], [1, { [WETH]: SWEPT.toString() }, GAS.toString()]);
      assert.equal(realized.netNativeWei, (SWEPT - GAS).toString(), "WETH is 1:1 with wei: swept minus the gas actually paid");
      assert.equal(realized.lastHash, hash);
      assert.deepEqual(bothBlocks(JSON.parse(fs.readFileSync(path.join(stateDir, "keeper_status.json"), "utf8"))), realized, "the status file carries both blocks");
      // a restart reads the ledger back: nothing lost, nothing counted twice
      live = await openLive();
      const again = live.statusFields().realizedProfit.chains["1"];
      live.close();
      assert.deepEqual([again.sweptTxs, again.netNativeWei], [1, (SWEPT - GAS).toString()]);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});
