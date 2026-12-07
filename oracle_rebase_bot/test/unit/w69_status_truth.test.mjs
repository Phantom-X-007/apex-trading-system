/**
 * W69 status truth (Lane B): oracle_rebase_bot's keeper_status.json names the true effective mode in the shared EVM mode
 * fields (mode / liveArmedFlag / liveBroadcastCapable, as keepers_evm writes them). Before this change the status had no
 * `mode`, the Pendle/Pyth gate block said `liveArmed: false` and `broadcastsAttempted: 0`, and every alert line said
 * "dry-run only" even with an armed live session open. Offline: keepers_evm/test/unit/live_harness.mjs mocks.
 */
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";

import * as S from "../../../keepers_evm/evm_live_signer.mjs";
import * as E from "../../../keepers_evm/executor_v3_encoder.mjs";
import { armedEnv, createMockEvm as createMockEvmAt, tempDir, writeKeyFile } from "../../../keepers_evm/test/unit/live_harness.mjs";
import { oracleRebaseLiveSpec } from "../../oracle_rebase_live_plans.mjs";
import { buildConfig, openOracleRebaseLive, runCycle } from "../../oracle_rebase_runner.mjs";
import { createCircuitBreaker } from "../../rpc_safety.mjs";

const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const NOW = 1_800_000_000_000;
const createMockEvm = (o = {}) => createMockEvmAt({ now: () => NOW, ...o });
const EXECUTOR = A(0xe7e7);
const WSTETH = A(0x31);
const WETH = E.WRAPPED_NATIVE_BY_CHAIN[1];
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
  if (data.slice(0, 10) !== E.V3_SELECTORS.executeFlashSteps) return { revert: E.encodeV3Error("Unauthorized()") };
  const minProfit = E.abiDecode(["uint8", "address", "address", "uint256", `${E.STEP_TUPLE}[]`, "address", "uint256"], `0x${data.slice(10)}`)[6];
  return minProfit > actual ? { revert: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [actual, minProfit]) } : { result: "0x" };
};

describe("W69 oracle_rebase status names the effective mode", () => {
  it("a disarmed sample cycle reports disarmed in the shared EVM mode fields", async () => {
    const dir = tempDir();
    try {
      const stateDir = path.join(dir, "state");
      const cfg = buildConfig({ ORACLE_REBASE_LIVE_ARMED: "0" }, { stateDir });
      const breaker = createCircuitBreaker({ stateDir, ...cfg.breaker, now: () => NOW });
      const said = [];
      await runCycle({ cfg, now: () => NOW, cycle: 1, sample: true, breaker, rpcFor: () => null, lastAlerts: new Map(), rateHistory: new Map(), say: (l) => said.push(l) });
      const written = JSON.parse(fs.readFileSync(path.join(stateDir, "keeper_status.json"), "utf8"));
      assert.deepEqual([written.mode, written.liveArmedFlag, written.liveBroadcastCapable], ["DRY_RUN_SIMULATION_ONLY", false, false]);
      assert.deepEqual([written.armed, written.dryRun, written.broadcastCapable], [false, true, false]);
      assert.deepEqual([written.nextgenPendlePythGate.liveArmed, written.nextgenPendlePythGate.liveBroadcastCapable, written.nextgenPendlePythGate.broadcastsAttempted], [false, false, 0]);
      assert.ok(said.some((l) => /dry-run only/.test(l)), "a disarmed alert line still says dry-run");
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("an armed session (fake key, mock RPC) reports armed in every mode field and never calls itself dry-run", async () => {
    const dir = tempDir();
    const mock = createMockEvm({ executor: EXECUTOR, onCall: mockExecutor(20_000_000_000_000_000n) });
    try {
      const stateDir = path.join(dir, "state", "oracle_rebase_bot");
      const keyFile = writeKeyFile(dir);
      const env = { ...armedEnv("ORACLE_REBASE", { keyFile, executor: EXECUTOR }), ORACLE_REBASE_EXECUTION_ROUTES_JSON: JSON.stringify({ "rebase-eth-wsteth-daily-01": rebaseRoute() }) };
      const arming = S.resolveLiveArming(env, oracleRebaseLiveSpec(env));
      assert.equal(arming.armed, true);
      const cfg = buildConfig({ ...env, ORACLE_REBASE_LIVE_ARMED: "0" }, { stateDir });
      const breaker = createCircuitBreaker({ stateDir, ...cfg.breaker, now: () => NOW });
      const live = await openOracleRebaseLive({ env, cfg, armedConfig: arming.config, breaker, deps: { live: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] } }, now: () => NOW });
      const said = [];
      let doc;
      try {
        doc = await runCycle({ cfg, now: () => NOW, cycle: 1, sample: true, breaker, rpcFor: () => null, lastAlerts: new Map(), rateHistory: new Map(), say: (l) => said.push(l), live });
      } finally {
        live.close();
      }
      const written = JSON.parse(fs.readFileSync(path.join(stateDir, "keeper_status.json"), "utf8"));
      assert.deepEqual([written.mode, written.liveArmedFlag, written.liveBroadcastCapable], ["LIVE_ARMED_EOA_SIGNER", true, true]);
      assert.deepEqual([written.armed, written.dryRun], [true, false]);
      const gate = written.nextgenPendlePythGate;
      assert.deepEqual([gate.liveArmed, gate.liveBroadcastCapable], [true, true], "the gate block no longer says liveArmed:false while armed");
      assert.equal(gate.broadcastsAttempted, doc.liveExecution.broadcast, "the real broadcast count, not a constant 0");
      assert.equal(doc.liveExecution.broadcast, 1, "the send path is unchanged: the routed plan is still broadcast");
      assert.ok(said.some((l) => /^ALERT /.test(l)), "the sample plans raised alerts");
      assert.ok(!said.some((l) => /dry-run only/.test(l)), "no alert line calls an armed cycle dry-run");
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});
