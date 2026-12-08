/**
 * W69 status truth (Lane B): evm_hidden_edges_bot's keeper_status.json carries no invented numbers and names the true
 * effective mode. Before this change the cycle fed its revm multi-builder gate a made-up simulation ($3000 ETH, 12 gwei,
 * head block 22_000_500 + cycle, simReverted false) and wrote the verdict as `accepted: true`, and the status said
 * `liveArmed: false` and carried no `mode` even with an armed live session open. Offline: every RPC / relay is the
 * in-memory mock in keepers_evm/test/unit/live_harness.mjs.
 */
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";

import * as S from "../../../keepers_evm/evm_live_signer.mjs";
import * as E from "../../../keepers_evm/executor_v3_encoder.mjs";
import { armedEnv, createMockEvm as createMockEvmAt, tempDir, writeKeyFile } from "../../../keepers_evm/test/unit/live_harness.mjs";
import { armedScanFixture, withSampleOracle } from "./armed_morpho_fixture.mjs";
import { hiddenEdgesLiveSpec } from "../../hidden_edges_live_plans.mjs";
import * as R from "../../hidden_edges_runner.mjs";
import { createCircuitBreaker } from "../../rpc_and_safety.mjs";

const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const NOW = 1_800_000_000_000;
const createMockEvm = (o = {}) => createMockEvmAt({ now: () => NOW, ...o });
const EXECUTOR = A(0xe5e5);
const EVC = A(0xec0);
const MARKET = `0x${"ab".repeat(32)}`;
const SAMPLE_HEAD = 24_000_000n;
const morphoRoute = () => ({
  chainId: 1, loanToken: A(0x10), profitTokenDecimals: 6, profitTokenPriceUsd: "1", minProfit: "1000",
  unwind: [{ kind: "uniV3ExactInputSingle", router: A(0x20), tokenIn: A(0x30), tokenOut: A(0x10), fee: 500, recipient: "$EXECUTOR" }],
});
const v3Executor = ({ actual = 50_000_000n } = {}) => ({ to, data }) => {
  if (to !== EXECUTOR) return null;
  if (data.slice(0, 10) !== E.V3_SELECTORS.executeMorphoPreLiq) return { revert: E.encodeV3Error("Unauthorized()") };
  const minProfit = E.abiDecode(["address", "bytes", `${E.STEP_TUPLE}[]`, "address", "uint256"], `0x${data.slice(10)}`)[4];
  return minProfit > actual ? { revert: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [actual, minProfit]) } : { result: "0x" };
};

// The made-up gate inputs the cycle used before W69 (hidden_edges_runner.mjs, c1a88c23 L735-770).
const INVENTED = Object.freeze({
  headBlocks: new Set(["22000501", "22000502", "22000503"]), // 22_000_500 + cycle
  gasPriceWei: "12000000000", // 12 gwei
  baseGasPriceWei: "50000000", // the Base 0.05 gwei default
  defaultNetUsdMicro: "25000000", // the $25 net used when a plan had none
});

function* walk(v, at = "$") {
  if (v && typeof v === "object") {
    for (const [k, x] of Object.entries(v)) yield* walk(x, `${at}.${k}`);
  } else {
    yield [at, v];
  }
}

function assertNoInventedGateNumbers(doc) {
  const gate = doc.nextgenRevmMultiBuilder;
  assert.ok(gate, "the gate telemetry block is still written");
  for (const [at, v] of walk(gate)) {
    const s = String(v);
    assert.ok(!INVENTED.headBlocks.has(s), `${at} carries the invented head block ${s}`);
    assert.notEqual(s, INVENTED.gasPriceWei, `${at} carries the invented 12 gwei`);
    assert.notEqual(s, INVENTED.baseGasPriceWei, `${at} carries the invented Base gas price`);
    assert.notEqual(s, INVENTED.defaultNetUsdMicro, `${at} carries the invented $25 net`);
  }
  for (const e of gate.evaluations) {
    // no revm simulation runs in the scan cycle: a verdict would be a verdict on invented inputs
    assert.notEqual(e.accepted, true, `${e.opportunityId} reported accepted without any simulation`);
    assert.equal(e.simulation, "unavailable");
    assert.equal(e.nativeUsdMicro, null, "no native price is observed in the scan cycle");
    assert.equal(e.nativeUsdSource, "unavailable");
  }
  assert.equal(gate.acceptedCount, 0);
}

describe("W69 hidden_edges gate telemetry carries only values the cycle observed", () => {
  it("the pure helper reports the scan's real head block, the PGA advisory gas, and null/unavailable for anything unobserved", () => {
    assert.equal(typeof R.hiddenEdgesRevmGateTelemetry, "function", "hiddenEdgesRevmGateTelemetry is exported");
    const scans = [
      { scanner: "morpho", summary: { block: 21_000_123n }, plans: [{ opportunityId: "m1", expectedNetUsdMicro: 30_000_000n }] },
      { scanner: "euler", summary: {}, plans: [{ opportunityId: "e1" }] },
      { scanner: "firepit", summary: { block: 9n }, plans: [] },
    ];
    const t = R.hiddenEdgesRevmGateTelemetry({
      scans,
      chainIdOf: (name) => (name === "euler" ? 8453 : 1),
      feeWeiForChain: (cid) => (cid === 1 ? 7_000_000_000n : null),
      live: null,
      liveExecution: null,
    });
    assert.equal(t.evaluations.length, 2);
    const [m, e] = t.evaluations;
    assert.deepEqual(
      [m.scanner, m.opportunityId, m.chainId, m.headBlock, m.gasPriceWei, m.gasPriceSource, m.expectedNetUsdMicro, m.accepted, m.simulation],
      ["morpho", "m1", 1, 21_000_123n, 7_000_000_000n, "pga_advisory", 30_000_000n, null, "unavailable"],
    );
    assert.deepEqual(
      [e.scanner, e.chainId, e.headBlock, e.gasPriceWei, e.gasPriceSource, e.expectedNetUsdMicro, e.accepted],
      ["euler", 8453, null, null, "unavailable", null, null],
      "no scan head, no advisory and no plan net: each is null, never a default number",
    );
    assert.deepEqual([t.planCount, t.evaluatedCount, t.acceptedCount, t.rejectedCount, t.unavailableCount], [2, 0, 0, 0, 2]);
    assert.deepEqual([t.liveArmed, t.liveBroadcastCapable, t.broadcastsAttempted], [false, false, 0]);
  });

  it("a disarmed sample cycle writes no invented gate number and reports disarmed in the shared EVM mode fields", async () => {
    const dir = tempDir();
    try {
      const stateDir = path.join(dir, "state");
      const cfg = R.buildConfig({ HIDDEN_EDGES_STATE_DIR: stateDir }, { stateDir });
      const breaker = createCircuitBreaker({ stateDir, ...cfg.breaker, now: () => NOW });
      const said = [];
      const doc = await R.runCycle({ cfg, now: () => NOW, cycle: 1, sample: true, breaker, rpcFor: () => null, lastAlerts: new Map(), say: (l) => said.push(l) });
      const written = JSON.parse(fs.readFileSync(path.join(stateDir, "keeper_status.json"), "utf8"));
      assert.ok(written.nextgenRevmMultiBuilder.evaluations.length >= 1, "the sample scanners produced plans");
      assertNoInventedGateNumbers(written);
      for (const ev of written.nextgenRevmMultiBuilder.evaluations) {
        assert.equal(ev.headBlock, null, "sample scans read no chain head");
        assert.equal(ev.gasPriceWei, null, "no PGA advisory was supplied");
      }
      assert.deepEqual([written.mode, written.liveArmedFlag, written.liveBroadcastCapable], ["DRY_RUN_SIMULATION_ONLY", false, false]);
      assert.deepEqual([written.armed, written.dryRun, written.nextgenRevmMultiBuilder.liveArmed], [false, true, false]);
      assert.equal(doc.mode, "DRY_RUN_SIMULATION_ONLY");
      assert.ok(said.some((l) => /dry-run only, nothing broadcast/.test(l)));
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("an armed session (fake key, mock RPC) reports armed in every mode field, and still no invented gate number", async () => {
    const dir = tempDir();
    const mock = createMockEvm({ executor: EXECUTOR, headNumber: SAMPLE_HEAD, onCall: withSampleOracle(v3Executor({ actual: 50_000_000n })) });
    try {
      const stateDir = path.join(dir, "state", "evm_hidden_edges_bot");
      const keyFile = writeKeyFile(dir);
      const scanFix = armedScanFixture(dir, { headNumber: SAMPLE_HEAD, nowMs: NOW });
      const env = { ...armedEnv("HIDDEN_EDGES", { keyFile, executor: EXECUTOR }), ...scanFix.env, HIDDEN_EDGES_MORPHO_ROUTES_JSON: JSON.stringify({ [MARKET]: morphoRoute() }), HIDDEN_EDGES_NATIVE_USD: "3000" };
      const arming = S.resolveLiveArming(env, hiddenEdgesLiveSpec(env));
      assert.equal(arming.armed, true);
      const cfg = R.buildConfig({ ...env, HIDDEN_EDGES_LIVE_ARMED: "0" }, { stateDir });
      const breaker = createCircuitBreaker({ stateDir: cfg.stateDir, ...cfg.breaker, now: () => NOW });
      const live = await R.openHiddenEdgesLive({ env, cfg, armedConfig: arming.config, breaker, deps: { live: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [path.join(dir, "GLOBAL_HALT")] } }, now: () => NOW });
      const said = [];
      let doc;
      try {
        doc = await R.runCycle({ cfg, now: () => NOW, cycle: 1, sample: false, breaker, rpcFor: scanFix.rpcFor, lastAlerts: new Map(), say: (l) => said.push(l), live });
      } finally {
        live.close();
      }
      const written = JSON.parse(fs.readFileSync(path.join(stateDir, "keeper_status.json"), "utf8"));
      assert.deepEqual([written.mode, written.liveArmedFlag, written.liveBroadcastCapable], ["LIVE_ARMED_EOA_SIGNER", true, true]);
      assert.deepEqual([written.armed, written.dryRun], [true, false]);
      assert.equal(written.nextgenRevmMultiBuilder.liveArmed, true, "the gate block no longer says liveArmed:false while armed");
      assert.equal(written.nextgenRevmMultiBuilder.liveBroadcastCapable, true);
      assert.equal(written.nextgenRevmMultiBuilder.broadcastsAttempted, doc.liveExecution.broadcast, "the real broadcast count, not a constant 0");
      assert.equal(doc.liveExecution.broadcast, 1, "the send path is unchanged: the READY Morpho plan is still broadcast");
      assertNoInventedGateNumbers(written);
      assert.ok(!said.some((l) => /dry-run only/.test(l)), "no alert line calls an armed cycle dry-run");
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});
