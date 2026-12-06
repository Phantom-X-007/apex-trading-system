// W67 (Lane B) — Nino 2026-12-05 audit: KEEPERS-B-1 (atomic rebase / Pendle plans on an atomic V3 route no longer
// need the "revm" record or the Pyth + Chainlink pair; the signer simulates the exact calldata) and KEEPERS-B-8 (L2
// cost lane on the revert breaker, strict mainnet latch kept).
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import { isAtomicOracleRebaseRoute } from "../../oracle_rebase_live_plans.mjs";
import {
  buildConfig,
  evaluateOracleRebaseWithLatencyGate,
  isAtomicSignerSimulatedPlan,
  latencyGateInputsForPlan,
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
        execute: async (a) => ((acceptedIds = a.acceptedIds), { planned: 0, broadcast: 0, results: [] }),
        statusFields: () => ({}),
      };
      const doc = await runCycle({ cfg, now: () => NOW, cycle: 1, sample: true, breaker, rpcFor: () => null, lastAlerts: new Map(), rateHistory: new Map(), say: () => {}, live });
      const evals = doc.nextgenPendlePythGate.evaluations;
      const sim = evals.filter((e) => e.evidenceSource === "SIGNER_SIMULATION");
      assert.ok(sim.length >= 4 && sim.every((e) => e.scanner !== "oracle_lag" && e.accepted));
      assert.ok(sim.some((e) => e.scanner === "rebase_arb") && sim.some((e) => e.scanner === "pendle_arb"));
      assert.ok(evals.filter((e) => e.scanner === "oracle_lag").every((e) => e.evidenceSource !== "SIGNER_SIMULATION"));
      for (const e of sim) assert.equal(acceptedIds.has(e.opportunityId), true);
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
