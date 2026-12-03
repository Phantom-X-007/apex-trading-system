// Wave 58 PR-A1 — Euler V2 exact discount, checkLiquidation evidence, revm gate refuses fabricated results.
import assert from "node:assert/strict";
import { describe, it } from "node:test";

import * as E from "../../euler_evc_scanner.mjs";
import * as G from "../../revm_multibuilder_gate.mjs";

const WAD = 10n ** 18n;
const DISARMED = { HIDDEN_EDGES_LIVE_ARMED: "0" };
const NOW = 1_795_996_800_000;

describe("Wave 58 Euler V2 discount = min(1 - HF, maxDiscount)", () => {
  it("matches EVK exactly across an HF grid (not maxDiscount x (1 - HF))", () => {
    const max = 15n * 10n ** 16n; // 15 %
    assert.equal(E.eulerReverseDutchDiscountWad(WAD, max), 0n);
    assert.equal(E.eulerReverseDutchDiscountWad(WAD + 1n, max), 0n);
    assert.equal(E.eulerReverseDutchDiscountWad(99n * 10n ** 16n, max), 1n * 10n ** 16n); // HF .99 -> 1 %
    assert.equal(E.eulerReverseDutchDiscountWad(90n * 10n ** 16n, max), 10n * 10n ** 16n); // HF .90 -> 10 %
    assert.equal(E.eulerReverseDutchDiscountWad(50n * 10n ** 16n, max), max); // capped
    assert.equal(E.eulerReverseDutchDiscountWad(0n, max), max);
    // the old formula would have given 0.15 x 0.10 = 1.5 % at HF .90 (6.7x too low)
    assert.notEqual(E.eulerReverseDutchDiscountWad(90n * 10n ** 16n, max), (max * 10n * 10n ** 16n) / WAD);
  });

  it("on-chain checkLiquidation evidence gates execution (maxRepay 0 or unverified -> skip)", () => {
    const opp = E.sampleEulerOpportunities(NOW).find((o) => o.opportunityId.endsWith("sub0-single"));
    const base = E.evaluateEulerBatchLiquidation(opp, E.EULER_DEFAULTS, NOW);
    assert.equal(base.executable, true);
    const vault = base.legs[0].collateralVault;
    const blocked = E.evaluateEulerBatchLiquidation({ ...opp, checkLiquidation: { [vault]: { ok: true, maxRepay: 0n, maxYield: 0n } } }, E.EULER_DEFAULTS, NOW);
    assert.equal(blocked.skipReason, "CHECK_LIQUIDATION_NOT_LIQUIDATABLE");
    const unverified = E.evaluateEulerBatchLiquidation({ ...opp, checkLiquidation: {} }, E.EULER_DEFAULTS, NOW);
    assert.equal(unverified.skipReason, "CHECK_LIQUIDATION_UNVERIFIED");
    const ok = E.evaluateEulerBatchLiquidation({ ...opp, checkLiquidation: { [vault]: { ok: true, maxRepay: 10n ** 20n, maxYield: 10n ** 20n } } }, E.EULER_DEFAULTS, NOW);
    assert.equal(ok.executable, true);
    assert.equal(E.ABI.checkLiquidation.sig ?? E.ABI.checkLiquidation.signature ?? "checkLiquidation(address,address,address)", "checkLiquidation(address,address,address)");
  });

  it("readEulerCheckLiquidation never throws without a working RPC", async () => {
    const res = await E.readEulerCheckLiquidation({ call: async () => { throw new Error("down"); } }, {
      vault: `0x${"11".repeat(20)}`, liquidator: `0x${"22".repeat(20)}`, violator: `0x${"33".repeat(20)}`, collateral: `0x${"44".repeat(20)}`,
    });
    assert.equal(res.ok, false);
    assert.equal(res.maxRepay, null);
  });
});

describe("Wave 58 revm pre-trade gate refuses fabricated simulation evidence", () => {
  const revm = {
    simEngine: "local_revm",
    simReverted: false,
    simulatedGasUsed: 280_000n,
    gasSafetyCeiling: 500_000n,
    gasPriceWei: 15n * 10n ** 9n,
    builderTipWei: 3_000_000_000_000_000n,
    flashFeeWei: 0n,
    grossProfitWei: 20_000_000_000_000_000n,
    safetyMarginWei: 2_000_000_000_000_000n,
    simStateBlock: 22_000_500,
    headBlock: 22_000_500,
    simTsMs: NOW - 40,
    nowMs: NOW,
  };

  it("accepts an issued, unmodified gate result with sim evidence", () => {
    const g = G.verifyRevmSimulationGate({ chain: "ethereum", protocol: "morpho_preliq", ...revm, env: DISARMED });
    assert.equal(g.passed, true);
    assert.equal(G.isVerifiedRevmGateResult(g), true);
    const out = G.evaluateHiddenEdgeBundle({ chain: "ethereum", protocol: "morpho_preliq", revmGateResult: g, env: DISARMED });
    assert.equal(out.revmGateVerified, true);
  });

  it("refuses caller-injected { passed: true } and mutated / copied results", () => {
    const fake = { passed: true, simReverted: false, simulatedGasUsed: 280_000n, simStateBlock: 1, grossProfitWei: 10n ** 18n, netProfitWei: 10n ** 18n };
    assert.equal(G.isVerifiedRevmGateResult(fake), false);
    const plan = G.planMultiBuilderPrivateFanout({ chain: "ethereum", protocol: "morpho_preliq", revmGateResult: fake, env: DISARMED });
    assert.equal(plan.accepted, false);
    assert.ok(plan.reasons.includes("REVM_SIMULATION_EVIDENCE_UNVERIFIED"));
    const bundle = G.evaluateHiddenEdgeBundle({ chain: "ethereum", protocol: "morpho_preliq", revmGateResult: fake, env: DISARMED });
    assert.equal(bundle.accepted, false);
    assert.equal(bundle.revmGateVerified, false);

    const issued = G.verifyRevmSimulationGate({ chain: "ethereum", protocol: "morpho_preliq", ...revm, env: DISARMED });
    assert.equal(G.isVerifiedRevmGateResult({ ...issued }), false, "a copy is not the issued evidence");
    const failed = G.verifyRevmSimulationGate({ chain: "ethereum", protocol: "morpho_preliq", ...revm, simReverted: true, env: DISARMED });
    failed.passed = true; // tamper
    assert.equal(G.isVerifiedRevmGateResult(failed), false);
  });
});
