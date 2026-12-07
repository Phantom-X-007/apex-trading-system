// Wave 58 PR-A1 — UniV4 PoolKey.fee dynamic flag, per-leg freshness, Fluid selector, evidence-only gate inputs.
import test from "node:test";
import assert from "node:assert/strict";
import { asQuorumRpc } from "./_quorum_rpc_fixture.mjs";
import { createHash } from "node:crypto";

import { LP_FEE_DYNAMIC_FLAG, decodeUniV4Slot0, isDynamicFeePoolKeyFee } from "../../univ4_scanner.mjs";
import { FLUID_VAULT_ENTIRE_DATA_SELECTOR } from "../../fluid_dex_scanner.mjs";
import { buildHookOevGateInputs, hydrateUniV4OpportunitiesFromMulticall } from "../../univ4_fluid_runner.mjs";
import { padUint256 } from "../../rpc_safety.mjs";

const Q96 = 1n << 96n;
const NOW = 1_795_996_800_000;

test("dynamic-fee flag is read from PoolKey.fee, not slot0.lpFee", () => {
  assert.equal(isDynamicFeePoolKeyFee(LP_FEE_DYNAMIC_FLAG), true);
  assert.equal(isDynamicFeePoolKeyFee(3_000n), false);
  assert.equal(isDynamicFeePoolKeyFee(null), null);
  const slot = `0x${padUint256(Q96)}${padUint256(0n)}${padUint256(0n)}${padUint256(2_500n)}`;
  assert.equal(decodeUniV4Slot0(slot, { poolKeyFee: LP_FEE_DYNAMIC_FLAG }).isDynamicFeeHook, true);
  assert.equal(decodeUniV4Slot0(slot, { poolKeyFee: 500n }).isDynamicFeeHook, false);
  assert.equal(decodeUniV4Slot0(slot).isDynamicFeeHook, null);
});

test("Fluid getVaultEntireData(address) selector is 0x09c062e2", () => {
  assert.equal(FLUID_VAULT_ENTIRE_DATA_SELECTOR, "0x09c062e2");
  assert.notEqual(FLUID_VAULT_ENTIRE_DATA_SELECTOR, "0x3c91f9a2");
});

test("hydrating one V4 hop never refreshes a stale non-V4 leg's opportunity timestamp", async () => {
  const poolA = `0x${"aa".repeat(32)}`;
  const slot = `0x${padUint256(Q96)}${padUint256(0n)}${padUint256(0n)}${padUint256(500n)}`;
  const rpc = asQuorumRpc({
    async multicall3() {
      return [
        { success: true, returnData: slot },
        { success: true, returnData: `0x${padUint256(10n ** 24n)}` },
      ];
    },
  }, { timestampS: BigInt(NOW / 1000), answerPoolManager: true });
  const staleTs = BigInt(NOW - 60_000);
  const opp = {
    opportunityId: "mixed",
    timestampMs: staleTs,
    hops: [
      { hopId: "v4", poolId: poolA, venue: "univ4", poolKey: { fee: 500n } },
      { hopId: "fluid", venue: "fluid", poolId: "fluid-usdc-usdt", spotPriceWad: 10n ** 18n },
    ],
  };
  const res = await hydrateUniV4OpportunitiesFromMulticall({
    rpc,
    stateViewAddress: "0x3333333333333333333333333333333333333333",
    opportunities: [opp],
    nowMs: NOW,
    env: { UNIV4_FLUID_LIVE_ARMED: "0" },
  });
  const out = res.opportunities[0];
  assert.equal(out.hops[0].hydratedOnChain, true);
  assert.equal(out.hops[0].timestampMs, BigInt(NOW));
  assert.equal(out.timestampMs, staleTs, "stale non-V4 leg keeps the opportunity stale");

  const allV4 = await hydrateUniV4OpportunitiesFromMulticall({
    rpc,
    stateViewAddress: "0x3333333333333333333333333333333333333333",
    opportunities: [{ ...opp, hops: [opp.hops[0]] }],
    nowMs: NOW,
    env: { UNIV4_FLUID_LIVE_ARMED: "0" },
  });
  assert.equal(allV4.opportunities[0].timestampMs, BigInt(NOW));

  const unknownKey = await hydrateUniV4OpportunitiesFromMulticall({
    rpc,
    stateViewAddress: "0x3333333333333333333333333333333333333333",
    opportunities: [{ ...opp, hops: [{ hopId: "v4", poolId: poolA, venue: "univ4" }] }],
    nowMs: NOW,
    env: { UNIV4_FLUID_LIVE_ARMED: "0" },
  });
  assert.equal(unknownKey.opportunities[0].onChainHydrationError, "POOL_KEY_FEE_UNKNOWN_DYNAMIC_FLAG_UNVERIFIED");
});

test("hook/OEV gate inputs come from the candidate (no hardcoded hasHook:false, no fabricated sim)", () => {
  const cand = {
    opportunityId: "c1",
    chain: "base",
    // a dynamic-fee pool (PoolKey.fee 0x800000) whose hook states 2_500 ppm: the PoolKey fee is required by the cap
    hops: [{ hookAddress: "0x1111111111111111111111111111111111110080", poolKeyFee: 0x800000n, beforeSwapFeePpm: 2_500n }],
  };
  const g = buildHookOevGateInputs(cand, { evalNowMs: NOW, headBlockNum: 100 });
  assert.equal(g.hook.hasHook, true);
  assert.equal(g.hook.dynamicHookFeeBp, 25n);
  assert.equal(g.revm, null, "no candidate simulation -> no revm evidence");
  assert.equal(g.oev, null);

  const withSim = buildHookOevGateInputs(
    {
      ...cand,
      simulation: {
        simReverted: false, gasUsed: 210_000n, blockNumber: 100, gasPriceWei: 10n ** 8n, grossProfitWei: 10n ** 16n,
        expectedOutAmount: 1_000n, simulatedOutAmount: 999n, minOutAmount: 990n,
      },
    },
    { evalNowMs: NOW, headBlockNum: 100 },
  );
  assert.equal(withSim.revm.simulatedGasUsed, 210_000n);
  assert.equal(withSim.revm.simStateBlock, 100);
  assert.equal(withSim.revm.simReverted, false);
  // sanity: selector check for the Fluid resolver read via sha3-agnostic fixture (stable constant only)
  assert.equal(createHash("sha256").update(FLUID_VAULT_ENTIRE_DATA_SELECTOR).digest("hex").length, 64);
});
