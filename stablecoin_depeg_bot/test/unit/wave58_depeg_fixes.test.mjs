// Wave 58 PR-A1 — PSM tin/tout fail-closed, LitePSM HALTED sentinel, explicit gate safety flags, atomic hurdle.
import test from "node:test";
import assert from "node:assert/strict";

import {
  LITE_PSM_HALTED,
  buildSampleScenarios,
  evaluatePsmDexArb,
  psmFeeWadToBps,
} from "../../psm_depeg_scanner.mjs";
import { evaluateRedemptionParArbGate } from "../../redemption_par_arb_gate.mjs";
import { atomicPsmGateInputs } from "../../depeg_runner.mjs";

const WAD = 10n ** 18n;
const NOW = 1_795_996_800_000;
const DISARMED = { STABLE_DEPEG_LIVE_ARMED: "0" };

test("PSM tin/tout: unreadable fails closed (never 0 bp), HALTED sentinel detected, >100% refused", () => {
  assert.throws(() => psmFeeWadToBps({ ok: false }, "tin"), /RPC_PSM_FEE_READ_FAILED/);
  assert.throws(() => psmFeeWadToBps(undefined, "tout"), /RPC_PSM_FEE_READ_FAILED/);
  assert.equal(LITE_PSM_HALTED, 2n ** 256n - 1n);
  const halted = psmFeeWadToBps({ ok: true, value: [LITE_PSM_HALTED] }, "tout");
  assert.equal(halted.halted, true);
  assert.equal(psmFeeWadToBps({ ok: true, value: [0n] }, "tin").bps, 0n);
  assert.equal(psmFeeWadToBps({ ok: true, value: [WAD / 1_000n] }, "tin").bps, 10n); // 0.1 %
  assert.equal(psmFeeWadToBps({ ok: true, value: [1n] }, "tin").bps, 1n, "rounded up, conservative");
  assert.throws(() => psmFeeWadToBps({ ok: true, value: [WAD + 1n] }, "tin"), /PSM_FEE_OUT_OF_RANGE/);
});

test("HALTED redeem/mint direction is skipped by the PSM evaluator", () => {
  const psmOpps = buildSampleScenarios(NOW).filter((o) => o.routeKind === "PSM_DEX_ARB");
  assert.ok(psmOpps.length > 0);
  let exercised = 0;
  for (const opp of psmOpps) {
    const base = evaluatePsmDexArb(opp, {}, NOW);
    if (base.status === "BLOCKED") continue;
    const dir = base.diagnostics?.direction;
    if (!dir) continue;
    const halted = evaluatePsmDexArb(
      { ...opp, psm: { ...opp.psm, redeemHalted: dir === "REDEEM_VIA_PSM", mintHalted: dir === "MINT_VIA_PSM" } },
      {},
      NOW,
    );
    assert.equal(halted.actionable, false);
    assert.equal(halted.skipReason, dir === "REDEEM_VIA_PSM" ? "PSM_REDEEM_HALTED" : "PSM_MINT_HALTED");
    exercised++;
  }
  assert.ok(exercised > 0, "at least one PSM sample exercised the HALTED path");
});

test("redemption gate requires explicit verified safety flags (no default-safe values)", () => {
  const base = {
    asset: "DAI",
    redemptionRail: "SKY_PSM",
    parDiscountBps: 200n,
    gasBps: 1n,
    swapFeeBps: 1n,
    redemptionFeeBps: 0n,
    timeValueBps: 0n,
    counterpartyHaircutBps: 0n,
    env: DISARMED,
  };
  const bare = evaluateRedemptionParArbGate(base);
  assert.equal(bare.accepted, false);
  assert.ok(bare.reasons.includes("SAFETY_FLAGS_UNVERIFIED"));
  const verified = evaluateRedemptionParArbGate({
    ...base,
    isBacked: true,
    isAlgorithmic: false,
    railActive: true,
    redemptionPaused: false,
    railFrozen: false,
    redemptionContractVerified: true,
    backingRatioBps: 10_000n,
    redemptionCapacityUsdMicro: 10n ** 12n,
  });
  assert.equal(verified.accepted, true);
  const oneMissing = evaluateRedemptionParArbGate({
    ...base,
    isBacked: true,
    isAlgorithmic: false,
    railActive: true,
    redemptionPaused: false,
    railFrozen: false,
    backingRatioBps: 10_000n,
    redemptionCapacityUsdMicro: 10n ** 12n,
  });
  assert.equal(oneMissing.accepted, false);
  assert.deepEqual(oneMissing.unverifiedSafetyFlags, ["redemptionContractVerified"]);
});

test("atomic PSM gate hurdle is aligned with the scanner plan (no time value / haircut double count)", () => {
  const plan = {
    routeKind: "PSM_DEX_ARB",
    depegBp: 40n,
    psmFeeBps: 0n,
    optimalFlashUsdMicro: 1_000_000n * 1_000_000n, // $1M
    grossProfitUsdMicro: 3_000n * 1_000_000n, // $3,000 -> 30 bp realized gross margin
    gasCostUsdMicro: 50n * 1_000_000n, // $50 -> 1 bp (ceil)
    psmCapUsdMicro: 5_000_000n * 1_000_000n,
  };
  const g = atomicPsmGateInputs(plan, { asset: "USDS", rail: "SKY_PSM", backed: true }, { minNetMarginBps: 0n });
  assert.equal(g.timeValueBps, 0n);
  assert.equal(g.counterpartyHaircutBps, 0n);
  assert.equal(g.settlementDays, 0);
  assert.equal(g.gasBps, 1n);
  assert.equal(g.swapFeeBps, 10n); // 40 discount - 0 psm fee - 30 realized gross margin
  assert.equal(g.redemptionContractVerified, null, "identity not verified by the scan -> refused downstream");
  const gated = evaluateRedemptionParArbGate({ ...g, env: DISARMED });
  assert.equal(gated.netEdgeBps, 29n); // = realized gross margin 30 bp - gas 1 bp
  assert.ok(gated.reasons.includes("SAFETY_FLAGS_UNVERIFIED"));
});
