/**
 * W69 status truth (Lane B): stablecoin_depeg_bot's keeper_status.json names the true effective mode in the shared EVM
 * mode fields (mode / liveArmedFlag / liveBroadcastCapable, as keepers_evm writes them). Before this change the status
 * had no `mode`, the redemption-gate block said `liveArmed: false` and `broadcastsAttempted: 0`, and every alert line
 * said "dry-run only" even with an armed live session open. Offline: keepers_evm/test/unit/live_harness.mjs mocks.
 */
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";

import * as S from "../../../keepers_evm/evm_live_signer.mjs";
import * as E from "../../../keepers_evm/executor_v3_encoder.mjs";
import { armedEnv, createMockEvm as createMockEvmAt, tempDir, writeKeyFile } from "../../../keepers_evm/test/unit/live_harness.mjs";
import { scanBlockAt, stampScanBlock, twoSignerHosts } from "./two_provider_fixture.mjs";
import { depegLiveSpec } from "../../depeg_live_plans.mjs";
import { buildConfig, openDepegLive, runCycle } from "../../depeg_runner.mjs";
import { createCircuitBreaker } from "../../rpc_safety.mjs";

const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const NOW = 1_800_000_000_000;
const createMockEvm = (o = {}) => createMockEvmAt({ now: () => NOW, ...o });
const EXECUTOR = A(0xe8e8);
const USDC = A(0x41);
const USDS = A(0x42);
const PSM = A(0x43);
const TOKEN_ALLOWLIST_JSON = JSON.stringify({ 1: [USDC, USDS] });
const psmRoute = () => ({
  chainId: 1, path: "BATCH_STEPS", profitToken: USDC, profitTokenDecimals: 6, profitTokenPriceUsd: "1", minProfit: "250000",
  steps: [
    { kind: "psmSellGem", psm: PSM, gem: USDC, outToken: USDS, usr: "$EXECUTOR", amountIn: "100000000000" },
    { kind: "curveExchange", pool: A(0x44), i: 1, j: 0, tokenIn: USDS, tokenOut: USDC },
  ],
});
const mockExecutor = (actual) => ({ to, data }) => {
  if (to !== EXECUTOR) return null;
  if (data.slice(0, 10) !== E.V3_SELECTORS.executeBatchSteps) return { revert: E.encodeV3Error("Unauthorized()") };
  const minProfit = E.abiDecode([`${E.STEP_TUPLE}[]`, "address", "uint256"], `0x${data.slice(10)}`)[2];
  return minProfit > actual ? { revert: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [actual, minProfit]) } : { result: "0x" };
};
const statusOf = (dir) => JSON.parse(fs.readFileSync(path.join(dir, "keeper_status.sample.json"), "utf8"));

describe("W69 stablecoin_depeg status names the effective mode", () => {
  it("a disarmed sample cycle reports disarmed in the shared EVM mode fields", async () => {
    const dir = tempDir();
    try {
      const cfg = buildConfig({ STABLE_DEPEG_LIVE_ARMED: "0" }, { stateDir: dir });
      const breaker = createCircuitBreaker({ stateDir: dir, ...cfg.breaker, now: () => NOW });
      const said = [];
      await runCycle({ cfg, now: () => NOW, cycle: 1, sample: true, breaker, say: (l) => said.push(l) });
      const written = statusOf(dir);
      assert.deepEqual([written.mode, written.liveArmedFlag, written.liveBroadcastCapable], ["DRY_RUN_SIMULATION_ONLY", false, false]);
      assert.deepEqual([written.liveArmed, written.dryRunOnly, written.broadcastCapable], [false, true, false]);
      const gate = written.nextgenRedemptionParArb;
      assert.deepEqual([gate.liveArmed, gate.liveBroadcastCapable, gate.broadcastsAttempted], [false, false, 0]);
      assert.ok(said.some((l) => /dry-run only/.test(l)), "a disarmed alert line still says dry-run");
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("an armed session (fake key, mock RPC) reports armed in every mode field and never calls itself dry-run", async () => {
    const dir = tempDir();
    const mock = createMockEvm({ executor: EXECUTOR, onCall: mockExecutor(30_000_000n) });
    try {
      const keyFile = writeKeyFile(dir);
      const env = { ...armedEnv("STABLE_DEPEG", { keyFile, executor: EXECUTOR }), ...twoSignerHosts(1), STABLE_DEPEG_NATIVE_USD: "3000", STABLE_DEPEG_TOKEN_ALLOWLIST_JSON: TOKEN_ALLOWLIST_JSON, STABLE_DEPEG_EXECUTION_ROUTES_JSON: JSON.stringify({ "eth-usds-usdc-sky-litepsm": psmRoute() }) };
      const arming = S.resolveLiveArming(env, depegLiveSpec(env));
      assert.equal(arming.armed, true);
      const cfg = buildConfig({ ...env, STABLE_DEPEG_LIVE_ARMED: "0" }, { stateDir: dir });
      const breaker = createCircuitBreaker({ stateDir: dir, ...cfg.breaker, now: () => NOW });
      const live = await openDepegLive({ env, cfg, armedConfig: arming.config, breaker, deps: { live: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] } }, now: () => NOW });
      const said = [];
      let doc;
      try {
        doc = await runCycle({ cfg, now: () => NOW, cycle: 1, sample: true, breaker, say: (l) => said.push(l), live: stampScanBlock(live, mock) });
      } finally {
        live.close();
      }
      const written = statusOf(dir);
      assert.deepEqual([written.mode, written.liveArmedFlag, written.liveBroadcastCapable], ["LIVE_ARMED_EOA_SIGNER", true, true]);
      assert.deepEqual([written.liveArmed, written.dryRunOnly], [true, false]);
      const gate = written.nextgenRedemptionParArb;
      assert.deepEqual([gate.liveArmed, gate.liveBroadcastCapable], [true, true], "the gate block no longer says liveArmed:false while armed");
      assert.equal(gate.broadcastsAttempted, doc.liveExecution.broadcast, "the real broadcast count, not a constant 0");
      assert.equal(doc.liveExecution.broadcast, 1, "the send path is unchanged: the routed atomic plan is still broadcast");
      assert.ok(said.some((l) => /^ALERT /.test(l)), "the sample plans raised alerts");
      assert.ok(!said.some((l) => /dry-run only/.test(l)), "no alert line calls an armed cycle dry-run");
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});
