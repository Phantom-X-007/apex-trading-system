// Wave 58 PR-A1 — live scans never receive the $3,200 Pyth / $3,200.5 Chainlink / fabricated Pendle & sim fixtures.
import test from "node:test";
import assert from "node:assert/strict";

import { evaluateOracleRebaseWithLatencyGate, latencyGateInputsForPlan } from "../../oracle_rebase_runner.mjs";

const NOW = 1_795_996_800_000;
const DISARMED = { ORACLE_REBASE_LIVE_ARMED: "0" };

test("live (non-sample) plans get no fixture oracle/Pendle/sim values and fail the gate closed", () => {
  const plan = { opportunityId: "lag-1", chain: "ethereum", marketSymbol: "PT-sUSDe" };
  for (const isPendle of [false, true]) {
    const g = latencyGateInputsForPlan(plan, { sample: false, evalNowMs: NOW, isPendle });
    assert.equal(g.oracle, null);
    assert.equal(g.revm, null);
    assert.equal(g.pendle, null);
    assert.equal(g.evidenceSource, "NONE");
    assert.ok(g.missingEvidence.includes("ORACLE_EVIDENCE_MISSING"));
    assert.ok(g.missingEvidence.includes("NO_SIMULATION_EVIDENCE"));
    if (isPendle) assert.ok(g.missingEvidence.includes("PENDLE_EVIDENCE_MISSING"));
    const { missingEvidence, evidenceSource, ...args } = g;
    const res = evaluateOracleRebaseWithLatencyGate({ ...args, env: DISARMED });
    assert.equal(res.accepted, false);
    assert.ok(res.reasons.includes("ORACLE_FRESHNESS_GATE_REQUIRED"));
    assert.ok(!JSON.stringify(g, (_k, v) => (typeof v === "bigint" ? v.toString() : v)).includes("320000000000"));
  }
});

test("sample mode keeps the deterministic fixtures, explicitly labelled", () => {
  const g = latencyGateInputsForPlan({ opportunityId: "s" }, { sample: true, evalNowMs: NOW, isPendle: true });
  assert.equal(g.evidenceSource, "SAMPLE_FIXTURE");
  assert.equal(g.oracle.pyth.price, 320_000_000_000n);
});

test("live plans with real evidence pass it through unchanged", () => {
  const plan = {
    opportunityId: "lag-2",
    chain: "ethereum",
    oracleEvidence: {
      nowS: BigInt(Math.floor(NOW / 1_000)), // the block time the evidence was verified at (ages never use the PC clock)
      pyth: { price: 345_100_000_000n, conf: 100_000_000n, expo: -8, publishTimeMs: NOW - 300 },
      chainlink: { answer: 345_000_000_000n, decimals: 8, roundId: 5n, answeredInRound: 5n, updatedAtMs: NOW - 4_000 },
    },
    simulation: { simReverted: false, gasUsed: 250_000n, blockNumber: 22_100_000, gasPriceWei: 10n ** 9n, grossProfitWei: 10n ** 16n },
  };
  const g = latencyGateInputsForPlan(plan, { sample: false, evalNowMs: NOW });
  assert.equal(g.evidenceSource, "PLAN_EVIDENCE");
  assert.equal(g.oracle.pyth.price, 345_100_000_000n);
  assert.equal(g.revm.simStateBlock, 22_100_000);
  assert.deepEqual(g.missingEvidence, []);
  assert.equal(g.oracle.nowMs, Math.floor(NOW / 1_000) * 1_000, "the gate's clock is the evidence block time");
  const { nowS: _dropped, ...noBlockTime } = plan.oracleEvidence;
  const bare = latencyGateInputsForPlan({ ...plan, oracleEvidence: noBlockTime }, { sample: false, evalNowMs: NOW });
  assert.ok(bare.missingEvidence.includes("ORACLE_EVIDENCE_MISSING"), "evidence with no block time is no evidence");
});
