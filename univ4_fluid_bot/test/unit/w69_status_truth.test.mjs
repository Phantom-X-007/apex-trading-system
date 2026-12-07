/**
 * W69 status truth (Lane B): univ4_fluid_bot's keeper_status.json writes the shared EVM mode fields with the values
 * keepers_evm writes (mode LIVE_ARMED_EOA_SIGNER / DRY_RUN_SIMULATION_ONLY, liveArmedFlag, liveBroadcastCapable).
 * Before this change it wrote its own mode values and its hook / OEV gate block said `liveArmed: false` and
 * `broadcastsAttempted: 0` even with an armed live session open. Offline: keepers_evm/test/unit/live_harness.mjs mocks.
 */
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";

import * as E from "../../../keepers_evm/executor_v3_encoder.mjs";
import { RPC_URL, RPC_URL_B, armedEnv as harnessArmedEnv, createMockEvm, tempDir, writeKeyFile } from "../../../keepers_evm/test/unit/live_harness.mjs";
import { buildSampleOpportunities, main } from "../../univ4_fluid_runner.mjs";

const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const NOW = 1_800_000_000_000;
const EXECUTOR = A(0xe6e6);
const PM = A(0x4444);
const USDC = A(0x10);
const WETH = A(0x20);
const armedEnv = (prefix, opts) => ({
  ...harnessArmedEnv(prefix, opts),
  UNIV4_FLUID_LIVE_RPC_URLS_1: `${RPC_URL},${RPC_URL_B}`,
  UNIV4_FLUID_HOOK_ALLOWLIST_1: A(0x80),
});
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
const feedWithRoutes = () => {
  const feed = buildSampleOpportunities(NOW);
  feed.univ4Opportunities[0].execution = univ4Route();
  feed.univ4Opportunities[0].hops = feed.univ4Opportunities[0].hops.map((h, i) => ({ ...h, poolKey: i === 0 ? HOOKED_POOL : STATIC_POOL }));
  return feed;
};
const mockExecutor = ({ actual = 9_000_000n } = {}) => ({ to, data }) => {
  if (to !== EXECUTOR) return null;
  const sel = data.slice(0, 10);
  if (sel !== E.V3_SELECTORS.executeUniV4Unlock) return { revert: E.encodeV3Error("Unauthorized()") };
  const minProfit = E.abiDecode(["address", "bytes", "address", "uint256"], `0x${data.slice(10)}`)[3];
  return minProfit > actual ? { revert: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [actual, minProfit]) } : { result: "0x" };
};
async function withExitCode(fn) {
  const prev = process.exitCode;
  try {
    return await fn();
  } finally {
    process.exitCode = prev;
  }
}

describe("W69 univ4_fluid status names the effective mode in the shared EVM vocabulary", () => {
  it("a disarmed sample run reports disarmed in the shared EVM mode fields", async () => {
    const dir = tempDir();
    try {
      const res = await withExitCode(() => main(["--once", "--sample", "--state-dir", dir], { UNIV4_FLUID_LIVE_ARMED: "0" }, { now: () => NOW }));
      assert.equal(res.exitCode, 0, res.error);
      const status = JSON.parse(fs.readFileSync(path.join(dir, "keeper_status.json"), "utf8"));
      assert.deepEqual([status.mode, status.liveArmedFlag, status.liveBroadcastCapable, status.liveArmed], ["DRY_RUN_SIMULATION_ONLY", false, false, false]);
      const gate = status.nextgenHookOevGate;
      assert.deepEqual([gate.liveArmed, gate.liveBroadcastCapable, gate.broadcastsAttempted], [false, false, 0]);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("an armed session (fake key, mock RPC) reports armed in every mode field, gate block included", async () => {
    const dir = tempDir();
    const mock = createMockEvm({ executor: EXECUTOR, onCall: mockExecutor({ actual: 60_000_000n }), now: () => NOW });
    try {
      const keyFile = writeKeyFile(dir);
      const env = { ...armedEnv("UNIV4_FLUID", { keyFile, executor: EXECUTOR }), UNIV4_FLUID_NATIVE_USD: "3000", UNIV4_FLUID_STATE_DIR: dir };
      const res = await withExitCode(() => main(["--once"], env, { inputs: feedWithRoutes(), now: () => NOW, live: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [path.join(dir, "GLOBAL_HALT")] } }));
      assert.equal(res.exitCode, 0, res.error);
      const status = JSON.parse(fs.readFileSync(path.join(dir, "keeper_status.json"), "utf8"));
      assert.deepEqual([status.mode, status.liveArmedFlag, status.liveBroadcastCapable, status.liveArmed], ["LIVE_ARMED_EOA_SIGNER", true, true, true]);
      const gate = status.nextgenHookOevGate;
      assert.deepEqual([gate.liveArmed, gate.liveBroadcastCapable], [true, true], "the gate block no longer says liveArmed:false while armed");
      assert.equal(gate.broadcastsAttempted, status.liveExecution.broadcast, "the real broadcast count, not a constant 0");
      assert.equal(status.liveExecution.broadcast, 1, "the send path is unchanged: the routed UniV4 candidate is still broadcast");
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});
