/**
 * W69 (Lane B) univ4_fluid_bot: the revm pre-gate never judges a simulation against an invented chain head.
 *
 * Before: with no scan-RPC head the runner handed the gate `headBlock = 25_000_100` (a placeholder), and
 * buildHookOevGateInputs fell back to `headBlock = sim.blockNumber` (a simulation judged against itself). So the gate
 *   - ACCEPTED a simulation pinned at block 25,000,100 with no chain head observed, and
 *   - REJECTED a real simulation at block 21,500,000 as STALE_SIMULATION_BLOCK.
 * After: no observed head -> the simulation is not handed to the gate and the evaluation is refused with NO_CHAIN_HEAD.
 * The live signer is untouched: it reads its own head and probes on-chain, so an armed cycle with the scan RPC down
 * plans, probes and relays exactly as it does with the scan RPC up.
 * Offline: every RPC and relay is an in-memory mock; nothing is signed with a real key or sent.
 */
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";

import * as S from "../../../keepers_evm/evm_live_signer.mjs";
import * as E from "../../../keepers_evm/executor_v3_encoder.mjs";
import { armedEnv, createMockEvm, tempDir, writeKeyFile } from "../../../keepers_evm/test/unit/live_harness.mjs";
import { univ4FluidLiveSpec } from "../../univ4_fluid_live_plans.mjs";
import {
  buildHookOevGateInputs, buildSampleOpportunities, evaluateUniv4FluidWithHookOevGate, loadRunnerConfig, openUniv4FluidLive, runScanOnce,
} from "../../univ4_fluid_runner.mjs";
import { ZERO_ADDRESS, createSafetyBreaker } from "../../rpc_safety.mjs";

const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const NOW = 1_800_000_000_000;
const DISARMED = { UNIV4_FLUID_LIVE_ARMED: "0" };
const EXECUTOR = A(0xe6e6);
const PM = A(0x4444);
const USDC = A(0x10);
const WETH = A(0x20);

/** A hookless candidate carrying a clean, profitable simulation at `blockNumber`: only the head can fail it. */
const simulated = (blockNumber) => ({
  opportunityId: "sim-1",
  chain: "ethereum",
  simulation: {
    simReverted: false, gasUsed: 240_000n, gasSafetyCeiling: 500_000n, blockNumber, gasPriceWei: 100_000_000n,
    grossProfitWei: 15_000_000_000_000_000n, safetyMarginWei: 1_000_000_000_000_000n,
    expectedOutAmount: 1_000_000_000n, simulatedOutAmount: 999_000_000n, minOutAmount: 992_000_000n, simTsMs: NOW - 30,
  },
});
const gate = (cand, headBlockNum) => {
  const { v4Pools, hookProblem, revmProblem, ...inputs } = buildHookOevGateInputs(cand, { evalNowMs: NOW, headBlockNum, hookAllowlist: new Set() });
  return { inputs, revmProblem, res: evaluateUniv4FluidWithHookOevGate({ ...inputs, env: DISARMED }) };
};

describe("revm pre-gate head: observed or refused (NO_CHAIN_HEAD)", () => {
  it("repro 1: a simulation pinned at 25,000,100 is NOT accepted when no chain head was observed", () => {
    const noHead = gate(simulated(25_000_100), null);
    assert.equal(noHead.inputs.revm, null, "no head -> no revm input (never sim.blockNumber judged against itself)");
    assert.equal(noHead.revmProblem, "NO_CHAIN_HEAD");
    assert.equal(noHead.res.accepted, false);
    assert.equal(noHead.res.revmGateVerified, false);
    assert.ok(noHead.res.reasons.includes("REVM_PREGATE_REQUIRED_OR_FAILED"), noHead.res.reasons.join());
    // the same simulation against a REAL head at that block passes: the refusal above is the missing head only
    const observed = gate(simulated(25_000_100), 25_000_100);
    assert.equal(observed.revmProblem, null);
    assert.equal(observed.inputs.revm.headBlock, 25_000_100);
    assert.equal(observed.res.accepted, true, observed.res.reasons.join());
  });

  it("repro 2: a real simulation at 21,500,000 is judged against the real head, never a 25,000,100 placeholder", () => {
    const live = gate(simulated(21_500_000), 21_500_000);
    assert.equal(live.inputs.revm.headBlock, 21_500_000);
    assert.equal(live.res.accepted, true, live.res.reasons.join());
    assert.ok(!live.res.reasons.includes("STALE_SIMULATION_BLOCK"));
    // with no head it is refused for the missing head, not mislabelled stale against an invented block
    const noHead = gate(simulated(21_500_000), null);
    assert.equal(noHead.revmProblem, "NO_CHAIN_HEAD");
    assert.equal(noHead.res.accepted, false);
    assert.ok(!noHead.res.reasons.includes("STALE_SIMULATION_BLOCK"), noHead.res.reasons.join());
    // a genuinely stale simulation (head moved on) is still refused as stale: nothing is weakened
    const stale = gate(simulated(21_500_000), 21_500_001);
    assert.equal(stale.res.accepted, false);
    assert.ok(stale.res.reasons.includes("STALE_SIMULATION_BLOCK"));
    const future = gate(simulated(21_500_001), 21_500_000);
    assert.ok(future.res.reasons.includes("FUTURE_SIMULATION_BLOCK"));
  });

  it("a head that is missing, malformed or out of range is no head", () => {
    for (const bad of [undefined, null, 0, -1, 0n, 1.5, Number.NaN, Number.POSITIVE_INFINITY, "21500000", 2 ** 53, 2n ** 64n]) {
      const g = gate(simulated(21_500_000), bad);
      assert.equal(g.inputs.revm, null, `head ${String(bad)}`);
      assert.equal(g.revmProblem, "NO_CHAIN_HEAD", `head ${String(bad)}`);
      assert.equal(g.res.accepted, false);
    }
    assert.equal(gate(simulated(21_500_000), 21_500_000n).inputs.revm.headBlock, 21_500_000, "a bigint head is accepted");
    // no simulation at all keeps its own reason: the head problem is only reported for a simulation it blocks
    const { revmProblem, revm } = buildHookOevGateInputs({ opportunityId: "x" }, { evalNowMs: NOW, headBlockNum: null, hookAllowlist: new Set() });
    assert.equal(revm, null);
    assert.equal(revmProblem, null);
  });
});

describe("armed cycle with the scan RPC down", () => {
  const mockExecutor = (actual) => ({ to, data }) => {
    if (to !== EXECUTOR) return null;
    const minProfit = E.abiDecode(["address", "bytes", "address", "uint256"], `0x${data.slice(10)}`)[3];
    return minProfit > actual ? { revert: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [actual, minProfit]) } : { result: "0x" };
  };
  const route = {
    chainId: 1, path: "UNIV4_UNLOCK", poolManager: PM, profitToken: USDC, profitTokenDecimals: 6, profitTokenPriceUsd: "1", minProfit: "1",
    steps: [
      { kind: "v4Swap", poolManager: PM, currency0: USDC, currency1: WETH, fee: 500, tickSpacing: 10, zeroForOne: true, amountSpecified: "-1000000000" },
      { kind: "v4Take", poolManager: PM, currency: USDC, to: "$EXECUTOR", amount: "6000000" },
    ],
  };
  const inputs = () => {
    const feed = buildSampleOpportunities(NOW);
    const o = feed.univ4Opportunities[0];
    const hops = o.hops.map(({ poolKeyFee, beforeSwapFeePpm, ...h }) => ({
      ...h, baseLpFeePpm: 500n, poolKey: { currency0: USDC, currency1: WETH, fee: 500, tickSpacing: 10, hooks: ZERO_ADDRESS },
    }));
    return { univ4Opportunities: [{ ...o, hops, execution: route }], fluidDexSpreads: [], fluidVaultLiquidations: [], oevAuctions: [] };
  };
  const scanRpcDown = { async getLatestBlockSummary() { throw new Error("connect ECONNREFUSED 127.0.0.1:8545"); } };
  const scanRpcUp = { async getLatestBlockSummary() { return { blockNumber: 21_500_000n, blockHash: `0x${"ab".repeat(32)}`, timestamp: BigInt(NOW / 1000) } } };

  async function armedCycle(scanRpc) {
    const dir = tempDir();
    const mock = createMockEvm({ chainId: 1, executor: EXECUTOR, onCall: mockExecutor(30_000_000n), baseFeeWei: 10_000_000n });
    try {
      const env = { ...armedEnv("UNIV4_FLUID", { keyFile: writeKeyFile(dir), executor: EXECUTOR, chainId: 1 }), UNIV4_FLUID_NATIVE_USD: "3000", UNIV4_FLUID_STATE_DIR: path.join(dir, "state") };
      const cfg = loadRunnerConfig({ ...env, UNIV4_FLUID_LIVE_ARMED: "0" });
      const breaker = createSafetyBreaker({ statePath: cfg.breakerStatePath, haltPath: cfg.haltPath });
      const live = await openUniv4FluidLive({ env, cfg, armedConfig: S.resolveLiveArming(env, univ4FluidLiveSpec(env)).config, breaker, deps: { live: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] } } });
      try {
        const out = await runScanOnce({ env: DISARMED, config: cfg, breaker, rpc: scanRpc, inputs: inputs(), now: () => NOW, live });
        return { status: out.status, relayed: mock.state.relayLog.length };
      } finally {
        live.close();
      }
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  }

  it("the gate refuses with NO_CHAIN_HEAD and the signer behaves exactly as with the scan RPC up", async () => {
    const down = await armedCycle(scanRpcDown);
    assert.equal(down.status.rpcHead, null);
    assert.match(down.status.rpcError, /ECONNREFUSED/);
    const evals = down.status.nextgenHookOevGate.evaluations;
    assert.ok(evals.length >= 1);
    for (const e of evals) {
      assert.equal(e.accepted, false);
      assert.equal(e.revmGateVerified, false);
      assert.ok(e.reasons.includes("NO_CHAIN_HEAD"), e.reasons.join());
    }
    assert.equal(down.status.nextgenHookOevGate.acceptedCount, 0);

    const up = await armedCycle(scanRpcUp);
    assert.equal(up.status.rpcHead.blockNumber, 21_500_000n);
    for (const e of up.status.nextgenHookOevGate.evaluations) assert.ok(!e.reasons.includes("NO_CHAIN_HEAD"), e.reasons.join());

    // the signer path (hook gate -> plan -> on-chain probe -> relay) is identical with and without the scan head
    const signerView = ({ status, relayed }) => ({
      planned: status.liveExecution.planned, broadcast: status.liveExecution.broadcast, relayed,
      hookSafety: status.nextgenHookOevGate.evaluations.map((e) => e.hookSafetyPassed),
      results: status.liveExecution.results.map((r) => ({ id: r.id, ok: r.ok, reason: r.reason ?? null })),
    });
    assert.deepEqual(signerView(down), signerView(up));
    assert.equal(down.status.liveExecution.broadcast, 1, JSON.stringify(down.status.liveExecution));
  });
});
