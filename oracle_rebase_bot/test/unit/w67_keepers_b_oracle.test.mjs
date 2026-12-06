// W67 (Lane B) — Nino 2026-12-05 audit: KEEPERS-B-1 (atomic rebase / Pendle plans on an atomic V3 route no longer
// need the "revm" record or the Pyth + Chainlink pair; the signer simulates the exact calldata) and KEEPERS-B-8 (L2
// cost lane on the revert breaker, strict mainnet latch kept).
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import * as E from "../../../keepers_evm/executor_v3_encoder.mjs";
import * as SIG from "../../../keepers_evm/evm_live_signer.mjs";
import { armedEnv, createMockEvm, tempDir, writeKeyFile } from "../../../keepers_evm/test/unit/live_harness.mjs";
import { buildOracleRebaseLivePlans, isAtomicOracleRebaseRoute, isBindableAtomicOracleRebaseRoute, loadOracleRebaseRoutes, oracleRebaseLiveSpec } from "../../oracle_rebase_live_plans.mjs";
import { pendleArbConfigFromEnv, scanPendleArb } from "../../pendle_arb_scanner.mjs";
import {
  breakerAlertHandler,
  buildConfig,
  evaluateOracleRebaseWithLatencyGate,
  isAtomicSignerSimulatedPlan,
  latencyGateInputsForPlan,
  openOracleRebaseLive,
  runCycle,
  signerBreakerBridge,
  signerSimulatedGate,
} from "../../oracle_rebase_runner.mjs";
import { USD_MICRO, createCircuitBreaker, revertLaneFor } from "../../rpc_safety.mjs";

const NOW = 1_800_000_000_000;
const DISARMED = { ORACLE_REBASE_LIVE_ARMED: "0" };
const tmp = () => fs.mkdtempSync(path.join(os.tmpdir(), "w67-oracle-"));
const rebasePlan = { kind: "LST_REBASE_ARB_PLAN", opportunityId: "rebase-1", chain: "ethereum", netProfitUsdMicro: 23_912_500n };

describe("KEEPERS-B-1: atomic rebase / Pendle plans are judged by the signer's own simulation", () => {
  it("a live atomic rebase plan the old evidence gate refused is accepted on an atomic route", () => {
    const g = latencyGateInputsForPlan(rebasePlan, { sample: false, evalNowMs: NOW });
    const { missingEvidence, evidenceSource: _e, ...args } = g;
    const old = evaluateOracleRebaseWithLatencyGate({ ...args, env: DISARMED });
    assert.equal(old.accepted && missingEvidence.length === 0, false, "the separate revm + Pyth/Chainlink gate never passes live");
    assert.deepEqual(signerSimulatedGate(rebasePlan, { atomicRoute: true }), { accepted: true, evidenceSource: "SIGNER_SIMULATION", reasons: [] });
  });

  it("plan kinds: rebase, Pendle parity and matured-PT redeem are atomic; oracle-lag and pull-to-par keep the full gate", () => {
    assert.equal(isAtomicSignerSimulatedPlan(rebasePlan), true);
    assert.equal(isAtomicSignerSimulatedPlan({ kind: "PENDLE_PARITY_ARB_PLAN" }), true);
    assert.equal(isAtomicSignerSimulatedPlan({ kind: "PENDLE_MATURITY_CONVERGENCE_PLAN", convergenceMode: "MATURED_PT_ATOMIC_REDEEM" }), true);
    assert.equal(isAtomicSignerSimulatedPlan({ kind: "PENDLE_MATURITY_CONVERGENCE_PLAN", convergenceMode: "NEAR_MATURITY_PULL_TO_PAR" }), false);
    assert.equal(isAtomicSignerSimulatedPlan({ kind: "ORACLE_LAG_PRESTAGE_PLAN" }), false);
    const reasons = (plan, atomicRoute) => signerSimulatedGate(plan, { atomicRoute }).reasons;
    assert.deepEqual(reasons({ kind: "ORACLE_LAG_PRESTAGE_PLAN", netProfitUsdMicro: 1n }, true), ["NOT_AN_ATOMIC_PLAN_KIND"]);
    assert.deepEqual(reasons(rebasePlan, false), ["NO_ATOMIC_V3_ROUTE"]);
    assert.deepEqual(reasons({ ...rebasePlan, netProfitUsdMicro: 0n }, true), ["NON_POSITIVE_NET_PROFIT"]);
    assert.deepEqual(reasons({ ...rebasePlan, netProfitUsdMicro: 5 }, true), ["NON_POSITIVE_NET_PROFIT"]);
    assert.equal(isAtomicOracleRebaseRoute({ path: "FLASH_STEPS" }), true);
    assert.equal(isAtomicOracleRebaseRoute({ path: "BATCH_STEPS" }), true);
    for (const r of [{ path: "UNIV4_UNLOCK" }, { path: "MORPHO_PRELIQ" }, null]) assert.equal(isAtomicOracleRebaseRoute(r), false);
  });

  it("runCycle: atomic rebase / Pendle plans on an atomic route reach the signer via SIGNER_SIMULATION; oracle-lag stays on the latency gate", async () => {
    const dir = tmp();
    try {
      const cfg = buildConfig(DISARMED, { stateDir: dir });
      const breaker = createCircuitBreaker({ stateDir: dir, ...cfg.breaker, now: () => NOW });
      let acceptedIds = null;
      const live = {
        isAtomicRoute: () => true,
        execute: async (a) => ((acceptedIds = new Set(a.accepted.map((e) => e.plan.opportunityId))), { planned: 0, broadcast: 0, results: [] }),
        statusFields: () => ({}),
      };
      const doc = await runCycle({ cfg, now: () => NOW, cycle: 1, sample: true, breaker, rpcFor: () => null, lastAlerts: new Map(), rateHistory: new Map(), say: () => {}, live });
      const evals = doc.nextgenPendlePythGate.evaluations;
      const sim = evals.filter((e) => e.evidenceSource === "SIGNER_SIMULATION");
      assert.ok(sim.length >= 4 && sim.every((e) => e.scanner !== "oracle_lag" && e.accepted));
      assert.ok(sim.some((e) => e.scanner === "rebase_arb") && sim.some((e) => e.scanner === "pendle_arb"));
      assert.ok(evals.filter((e) => e.scanner === "oracle_lag").every((e) => e.evidenceSource !== "SIGNER_SIMULATION"));
      // W70: an armed cycle with no L1-data-fee evidence hands every simulated plan, rollup ones included, to the signer,
      // which reads and charges the L1 data fee itself (one charge); nothing simulated is vetoed for a missing fee record
      const vetoed = new Map(doc.oracleEvidenceGate.evaluations.filter((e) => e.status === "VETOED").map((e) => [e.opportunityId, e.reason]));
      for (const e of sim) assert.equal(acceptedIds.has(e.opportunityId), !vetoed.has(e.opportunityId));
      assert.ok(sim.every((e) => acceptedIds.has(e.opportunityId)), JSON.stringify([...vetoed]));
      assert.ok(doc.oracleEvidenceGate.evaluations.some((e) => e.status === "PASSED" && e.chainId === 8453), "the Base plan reaches the signer");
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});

describe("KEEPERS-B-8: L2 cost lane on the oracle_rebase revert breaker", () => {
  it("Base sequencer reverts: three cheap ones never HALT, ten page a cooldown that auto-clears; mainnet relays keep the 3-revert latch", () => {
    const dir = tmp();
    const mainDir = tmp();
    let t = NOW;
    const alerts = [];
    try {
      assert.equal(revertLaneFor(8453, "sequencer"), "l2");
      assert.equal(revertLaneFor(1, "relays"), "strict");
      const armedConfig = { chains: new Map([[8453, { submitMode: "sequencer" }], [1, { submitMode: "relays" }]]) };
      const brk = createCircuitBreaker({ stateDir: dir, now: () => t, onAlert: (a) => alerts.push(a) });
      const bridge = signerBreakerBridge({ breaker: brk, armedConfig, nativeUsdFor: () => 2_000n * USD_MICRO });
      for (let i = 0; i < 3; i++) bridge.recordRevert({ chainId: 8453, gasCostWei: 10n ** 13n });
      assert.equal(brk.status().tripped, false);
      assert.equal(fs.existsSync(path.join(dir, "HALT")), false);
      let last;
      for (let i = 3; i < 10; i++) last = bridge.recordRevert({ chainId: 8453, gasCostWei: 10n ** 13n });
      assert.deepEqual([last.tripped, last.latched, last.reasons], [true, false, ["L2_CONSECUTIVE_REVERTS"]]);
      assert.equal(fs.existsSync(path.join(dir, "HALT")), false);
      assert.deepEqual(alerts.map((a) => [a.type, a.page]), [["L2_REVERT_COOLDOWN", true]]);
      t = last.clearsByMs + 1;
      assert.equal(bridge.check().ok, true);

      const main = createCircuitBreaker({ stateDir: mainDir, now: () => NOW });
      const mainBridge = signerBreakerBridge({ breaker: main, armedConfig, nativeUsdFor: () => 2_000n * USD_MICRO });
      for (let i = 0; i < 3; i++) mainBridge.recordRevert({ chainId: 1, gasCostWei: 10n ** 13n });
      assert.equal(fs.existsSync(path.join(mainDir, "HALT")), true, "mainnet relay reverts should never happen: strict latch kept");
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
      fs.rmSync(mainDir, { recursive: true, force: true });
    }
  });
});

// ---------------------------------------------------------------------------------------------------------------
// PR #692 review (Gemini cross-provider, CHANGES_REQUESTED): P1-2, P1-3, P1-4, P2-1, P2-2 on the oracle_rebase copy
// ---------------------------------------------------------------------------------------------------------------
const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const EXECUTOR = A(0xe7e7);
const WETH = E.WRAPPED_NATIVE_BY_CHAIN[1];
const flashRoute = (over = {}) => ({
  chainId: 1, path: "FLASH_STEPS", profitToken: WETH, minProfit: "1000000000000000", flashUsdMicroToRaw: "1000000000000",
  flash: { kind: "BALANCER", provider: A(0xba), loanToken: WETH, amount: "FROM_PLAN" },
  steps: [{ kind: "erc4626Redeem", vault: A(0x31), asset: WETH, receiver: "$EXECUTOR", owner: "$EXECUTOR" }],
  ...over,
});

describe("P1-3: the matured-PT atomic redeem binds a FLASH_STEPS FROM_PLAN route", () => {
  it("buildOracleRebaseLivePlans sizes pendle-arb-pt-matured-redeem-04 from its optimalNotionalUsdMicro", async () => {
    const scan = await scanPendleArb({ cfg: pendleArbConfigFromEnv({}), rpc: null, nowMs: NOW, sample: true });
    const matured = scan.plans.find((p) => p.opportunityId === "pendle-arb-pt-matured-redeem-04");
    assert.equal(matured.convergenceMode, "MATURED_PT_ATOMIC_REDEEM");
    assert.equal(typeof matured.optimalNotionalUsdMicro, "bigint");
    const routes = loadOracleRebaseRoutes({ ORACLE_REBASE_EXECUTION_ROUTES_JSON: JSON.stringify({ "pendle-arb-pt-matured-redeem-04": flashRoute() }) });
    // the gate entry: the plan object, on the chain its scan was verified to be (here chain 1, like the route)
    const onMainnet = { ...matured, chain: "ethereum", chainId: 1 };
    const { plans, skipped } = buildOracleRebaseLivePlans({
      accepted: [{ scanner: "pendle_arb", chainId: 1, plan: onMainnet, profitCap: null }], routes,
      executorByChain: new Map([[1, EXECUTOR]]), nativeUsdMicro: 3_000_000_000n,
    });
    // the fixture's own chain (Arbitrum) against a chain-1 route never binds
    const wrongChain = buildOracleRebaseLivePlans({ accepted: [{ scanner: "pendle_arb", chainId: 42161, plan: matured, profitCap: null }], routes, executorByChain: new Map([[1, EXECUTOR], [42161, EXECUTOR]]), nativeUsdMicro: 3_000_000_000n });
    assert.equal(wrongChain.plans.length, 0);
    assert.match(wrongChain.skipped[0].reason, /^ROUTE_CHAIN_MISMATCH/);
    assert.deepEqual(skipped, []);
    assert.equal(plans.length, 1);
    const args = E.abiDecode(["uint8", "address", "address", "uint256", `${E.STEP_TUPLE}[]`, "address", "uint256"], `0x${plans[0].data.slice(10)}`);
    assert.equal(args[3], matured.optimalNotionalUsdMicro * 1_000_000_000_000n, "flash amount = notional x route scale");
  });
  it("a pull-to-par plan is never sized from its notional", () => {
    const routes = loadOracleRebaseRoutes({ ORACLE_REBASE_EXECUTION_ROUTES_JSON: JSON.stringify({ ptp: flashRoute() }) });
    const plan = { opportunityId: "ptp", kind: "PENDLE_MATURITY_CONVERGENCE_PLAN", convergenceMode: "NEAR_MATURITY_PULL_TO_PAR", optimalNotionalUsdMicro: 5_000_000n };
    const { plans, skipped } = buildOracleRebaseLivePlans({ accepted: [{ scanner: "pendle_arb", chainId: 1, plan, profitCap: null }], routes, executorByChain: new Map([[1, EXECUTOR]]) });
    assert.equal(plans.length, 0);
    assert.match(skipped[0].reason, /^ROUTE_INVALID/);
  });
});

describe("P1-2 / P2-1 / P1-4 on the oracle_rebase breaker copy", () => {
  const armedConfig = { chains: new Map([[1, { submitMode: "relays" }], [8453, { submitMode: "sequencer" }]]) };
  it("2 mainnet reverts -> 1 Base fill -> 3rd mainnet revert trips and latches HALT", () => {
    const dir = tmp();
    try {
      const bridge = signerBreakerBridge({ breaker: createCircuitBreaker({ stateDir: dir, now: () => NOW }), armedConfig, nativeUsdFor: () => 2_000n * USD_MICRO });
      bridge.recordRevert({ chainId: 1, gasCostWei: 10n ** 13n });
      bridge.recordRevert({ chainId: 1, gasCostWei: 10n ** 13n });
      bridge.recordSuccess({ chainId: 8453 });
      const r = bridge.recordRevert({ chainId: 1, gasCostWei: 10n ** 13n });
      assert.deepEqual([r.tripped, r.latched, fs.existsSync(path.join(dir, "HALT"))], [true, true, true]);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
  it("missing submit mode is strict; strict $24 + L2 $2 over the $25 cap latches HALT; pager keeps BREAKER_L2_ALERT", () => {
    const dir = tmp();
    const pager = tmp();
    try {
      assert.equal(revertLaneFor(8453, undefined), "strict");
      const brk = createCircuitBreaker({ stateDir: dir, now: () => NOW });
      brk.recordRevert({ gasUsdMicro: 24n * USD_MICRO, lane: "strict" });
      assert.deepEqual([brk.recordRevert({ gasUsdMicro: 2n * USD_MICRO, lane: "l2" }).latched, fs.existsSync(path.join(dir, "HALT"))], [true, true]);
      const p = createCircuitBreaker({ stateDir: pager, now: () => NOW, onAlert: breakerAlertHandler({ stateDir: pager, now: () => NOW }) });
      p.recordRevert({ gasUsdMicro: 26n * USD_MICRO, lane: "l2" });
      const ev = JSON.parse(fs.readFileSync(path.join(pager, "events.jsonl"), "utf8").trim());
      assert.deepEqual([ev.type, ev.alertType, ev.page], ["BREAKER_L2_ALERT", "L2_REVERT_COOLDOWN", true]);
      assert.equal(fs.existsSync(path.join(pager, "HALT")), false);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
      fs.rmSync(pager, { recursive: true, force: true });
    }
  });
});

describe("P2-2: only routes that bind on an armed executor count as atomic", () => {
  it("isBindableAtomicOracleRebaseRoute: armed chain, FROM_PLAN scale and a valid encoding are required", () => {
    const executorByChain = new Map([[1, EXECUTOR]]);
    assert.equal(isBindableAtomicOracleRebaseRoute(flashRoute(), { executorByChain }), true);
    assert.equal(isBindableAtomicOracleRebaseRoute(flashRoute({ chainId: 8453 }), { executorByChain }), false);
    assert.equal(isBindableAtomicOracleRebaseRoute(flashRoute({ flashUsdMicroToRaw: "0" }), { executorByChain }), false);
    assert.equal(isBindableAtomicOracleRebaseRoute(flashRoute({ minProfit: "0" }), { executorByChain }), false);
    assert.equal(isBindableAtomicOracleRebaseRoute(flashRoute({ path: "UNIV4_UNLOCK" }), { executorByChain }), false);
    assert.equal(isBindableAtomicOracleRebaseRoute(flashRoute(), { executorByChain: new Map() }), false);
  });
});

describe("P2-2: openOracleRebaseLive reports only bindable routes as atomic", () => {
  it("an unbindable or other-chain route stays on the latency gate", async () => {
    const dir = tempDir();
    const mock = createMockEvm({ executor: EXECUTOR, onCall: () => null });
    try {
      const keyFile = writeKeyFile(dir);
      // W68: atomic also requires the KEEPERS-B-7 lint, so "good" is token-flat (WETH -> vault shares -> WETH);
      // the single-step fixture redeems shares it never bought (STEP_INPUT_LOAN_TOKEN_MISMATCH) and stays gated.
      const flat = flashRoute({ steps: [
        { kind: "uniV3ExactInputSingle", router: A(0x33), tokenIn: WETH, tokenOut: A(0x31), fee: 100, recipient: "$EXECUTOR" },
        { kind: "erc4626Redeem", vault: A(0x31), asset: WETH, receiver: "$EXECUTOR", owner: "$EXECUTOR" },
      ] });
      const routes = { good: flat, "no-scale": { ...flat, flashUsdMicroToRaw: undefined }, "other-chain": { ...flat, chainId: 8453 }, "non-flat": flashRoute() };
      const env = { ...armedEnv("ORACLE_REBASE", { keyFile, executor: EXECUTOR }), ORACLE_REBASE_EXECUTION_ROUTES_JSON: JSON.stringify(routes) };
      const stateDir = path.join(dir, "state");
      const cfg = buildConfig({ ...env, ORACLE_REBASE_LIVE_ARMED: "0" }, { stateDir });
      const live = await openOracleRebaseLive({
        env, cfg, armedConfig: SIG.resolveLiveArming(env, oracleRebaseLiveSpec(env)).config, breaker: createCircuitBreaker({ stateDir, now: () => NOW }),
        deps: { live: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] } }, now: () => NOW,
      });
      try {
        assert.deepEqual(["good", "no-scale", "other-chain", "non-flat", "missing"].map((id) => live.isAtomicRoute(id)), [true, false, false, false, false]);
      } finally {
        live.close();
      }
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});
