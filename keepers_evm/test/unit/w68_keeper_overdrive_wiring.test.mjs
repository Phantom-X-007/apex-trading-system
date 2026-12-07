/**
 * W68 (Lane B): keeper_runner wiring of the PR #702 flashloan cascade planner (size -> pack -> priority bid -> signer
 * hint), SPEED-8 armed native kernel opt-in, and the executor_v3_encoder own-property dispatch hardening.
 * Offline only: pure functions, mocked live session and mocked native addon; no network, no keys.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { after, describe, it } from "node:test";

import { GWEI, WAD } from "../../flashloan_cascade_planner.mjs";
import * as S from "../../evm_live_signer.mjs";
import * as E from "../../executor_v3_encoder.mjs";
import { createKeeperBreaker } from "../../evm_rpc.mjs";
import { RPC_URL, RPC_URL_B, armedEnv, createMockEvm, headHashOf, tempDir, writeKeyFile } from "./live_harness.mjs";
import {
  CASCADE_OVERDRIVE_SCHEMA,
  LIVE_BROADCAST_CAPABLE,
  activateKeeperArmedNativeKernels,
  keeperCascadeSettings,
  keeperDynamicBidSpec,
  openKeeperLive,
  loadRunnerConfig,
  planKeeperCascadeOverdrive,
  runKeeperCycle,
} from "../../keeper_runner.mjs";
import {
  FLEET_KERNELS_CONTRACT,
  clearKeeperArmedDemotionLatch,
  loadNativeKeeperKernels,
  mcErc4626PendleQuoteTwin,
  mcPgaNashTipWeiTwin,
  nativeKeeperKernelsStatus,
} from "../../native_fleet_kernels.mjs";
import {
  FLASH_KIND,
  STEP_BUILDERS,
  V3_PATHS,
  bindV3Call,
  bindV3Route,
  buildStepsFromTemplate,
  isWrappedNativeToken,
  ownDispatch,
} from "../../executor_v3_encoder.mjs";

const E6 = 1_000_000n;
const E8 = 100_000_000n;
const RAY = 10n ** 27n;
const USDC_PER_ETH = 3_000n * E6;
const EXEC = "0x1111111111111111111111111111111111111111";
const TARGET = "0x2222222222222222222222222222222222222222";

const deepWethUsdc = { kind: "V2", id: "uni-v2-deep", reserveIn: 20_000n * WAD, reserveOut: 60_000_000n * E6, feeBps: 30n };

function aaveInput(overrides = {}) {
  return {
    debt: { decimals: 6n, priceBase: E8, userDebt: 2_000_000n * E6 },
    collateral: { decimals: 18n, priceBase: 3_000n * E8, userBalance: 700n * WAD, liquidationBonusBps: 10_500n, protocolFeeBps: 1_000n },
    healthFactorE18: 980_000_000_000_000_000n,
    lenders: [{ id: "AAVE_V3", capacity: 10_000_000n * E6 }, { id: "BALANCER", capacity: 50_000n * E6 }],
    pools: [deepWethUsdc],
    debtUnitsPerEth: USDC_PER_ETH,
    gasUnits: 1_200_000n,
    gasPriceWei: 20n * GWEI,
    minNetProfitDebt: 100n * E6,
    grid: 8n,
    splitChunks: 8n,
    ...overrides,
  };
}

function cometInput(overrides = {}) {
  return {
    comet: {
      address: "0xc3d688B66703497DAA19211EEdff47f25384cdc3",
      basePrice: E8,
      baseScale: E6,
      storeFrontPriceFactor: WAD / 2n,
      reserves: 5_000_000n * E6,
      targetReserves: 20_000_000n * E6,
      assets: [
        { asset: "WETH", price: 3_000n * E8, scale: WAD, liquidationFactor: 930_000_000_000_000_000n, collateralReserves: 0n, pools: [deepWethUsdc] },
      ],
    },
    borrowers: [{ account: "0xA1", isLiquidatable: true, debtBase: 28_000n * E6, collateral: { WETH: 10n * WAD } }],
    lenders: [{ id: "BALANCER", capacity: 1_000_000n * E6 }],
    absorber: "0xKEEPER",
    executor: "0xEXEC",
    baseUnitsPerEth: USDC_PER_ETH,
    gasPriceWei: 10n * GWEI,
    minNetProfitBase: 50n * E6,
    ...overrides,
  };
}

const NOW = 1_800_000_000n;
const wethDai = { kind: "V2", id: "weth-dai", reserveIn: 50_000n * WAD, reserveOut: 150_000_000n * WAD, feeBps: 30n };
function skyInput(overrides = {}) {
  return {
    auction: { id: 7n, top: 3_300n * RAY, tic: NOW, lot: 10n * WAD, tab: 25_000n * WAD * RAY, chost: 5_000n * WAD * RAY, tail: 7_200n, cusp: (4n * RAY) / 10n },
    calc: { kind: "LinearDecrease", tau: 3_600n },
    pools: [wethDai],
    lenders: [{ id: "MORPHO", capacity: 1_000_000n * WAD }],
    nowTs: NOW + 1_200n,
    currentBlock: 20_000_100n,
    blockTimeSecs: 12n,
    gasCostWad: 20n * WAD,
    minNetProfitWad: 100n * WAD,
    daiUnitsPerEth: 3_000n * WAD,
    ...overrides,
  };
}

const eoaPlan = (extra = {}) => ({ chainId: 1, kind: "EOA", to: TARGET, data: "0xdeadbeef00", value: 0n, ...extra });
const settings = (extra = {}) => ({ ...keeperCascadeSettings({}), ...extra });

describe("W68 planKeeperCascadeOverdrive", () => {
  it("sizes all three sources, packs by profit per gas and turns the bid into the signer's per-gas hint", () => {
    const out = planKeeperCascadeOverdrive({
      candidates: {
        aaveV3: [{ id: "whale", input: aaveInput(), livePlan: eoaPlan() }],
        compoundV3: [{ id: "comet-usdc", input: cometInput(), livePlan: eoaPlan({ expectedProfitWei: 1n }) }],
        skyClipper: [{ id: "eth-a-7", input: skyInput(), gasUnits: 600_000n, clipper: TARGET }],
      },
      baseFeeWei: 10n * GWEI,
      settings: settings({ maxBatchCount: 4n }),
    });
    assert.equal(out.schema, CASCADE_OVERDRIVE_SCHEMA);
    assert.equal(out.liveBroadcastCapable, false);
    assert.equal(out.considered, 3);
    assert.equal(out.rejected.length, 0, JSON.stringify(out.rejected, (_, v) => (typeof v === "bigint" ? String(v) : v)));
    assert.equal(out.entries.length, 3);
    // strictly highest profit-per-gas first
    for (let k = 1; k < out.entries.length; k += 1) {
      const a = out.entries[k - 1];
      const b = out.entries[k];
      assert.ok(a.netProfitWei * b.gasUnits >= b.netProfitWei * a.gasUnits);
    }
    assert.deepEqual(out.entries.map((e) => e.relativeNonce), [0n, 1n, 2n]);
    assert.ok(out.entries.every((e) => e.shouldSend), "no shared revert budget supplied: each entry is capped on its own");
    for (const e of out.entries) {
      assert.ok(e.priorityFeeHintWei > 0n);
      assert.ok(e.worstCaseTxCostWei <= 50_000_000_000_000_000n);
      assert.ok(e.netAfterBidWei >= settings().minNetProfitWei);
    }
    // the sky candidate has no livePlan: planning evidence only, never forwarded
    const sky = out.entries.find((e) => e.source === "skyClipper");
    assert.equal(sky.vetoReason, "NO_LIVE_PLAN");
    assert.ok(!out.signerPlans.some((p) => p.source === "cascade_skyClipper"));
    // forwarded plans carry the hint and never overstate profit
    const comet = out.signerPlans.find((p) => p.source === "cascade_compoundV3");
    assert.equal(comet.expectedProfitWei, 1n, "a lower prebuilt figure wins");
    const aave = out.signerPlans.find((p) => p.source === "cascade_aaveV3");
    const aaveEntry = out.entries.find((e) => e.source === "aaveV3");
    assert.equal(aave.expectedProfitWei, aaveEntry.netProfitWei);
    assert.equal(aave.priorityFeeHintWei, aaveEntry.priorityFeeHintWei);
    assert.equal(aave.id, "cascade:aaveV3:whale");
  });

  it("conflicting candidates never share a batch (same comet)", () => {
    const out = planKeeperCascadeOverdrive({
      candidates: { compoundV3: [{ id: "a", input: cometInput() }, { id: "b", input: cometInput({ minNetProfitBase: 60n * E6 }) }] },
      baseFeeWei: 10n * GWEI,
      settings: settings(),
    });
    assert.equal(out.entries.length, 1);
    assert.deepEqual(out.batch.skipped.map((s) => s.reason), ["CONFLICT_KEY"]);
  });

  it("fails closed: malformed, unprofitable, not-ready-now and refused bids are rejected or vetoed", () => {
    const out = planKeeperCascadeOverdrive({
      candidates: {
        aaveV3: [
          { id: "float", input: aaveInput({ gasUnits: 1_200_000 }) },
          { id: "floor", input: aaveInput({ minNetProfitDebt: 10n ** 30n }) },
          { id: "float", input: aaveInput() },
          { input: aaveInput() },
        ],
        skyClipper: [
          { id: "early", input: skyInput({ nowTs: NOW, currentBlock: 20_000_000n }), gasUnits: 600_000n },
          { id: "nogas", input: skyInput() },
        ],
      },
      baseFeeWei: 10n * GWEI,
      settings: settings(),
    });
    const reasons = Object.fromEntries(out.rejected.filter((r) => r.id).map((r) => [r.id, r.reason]));
    assert.deepEqual(out.rejected.filter((r) => r.id === "aaveV3:float").map((r) => r.reason), ["PLANNER_INVALID_BIGINT", "DUPLICATE_CANDIDATE"]);
    assert.equal(reasons["aaveV3:floor"], "BELOW_MIN_NET_PROFIT");
    assert.equal(reasons["skyClipper:early"], "NOT_READY_NOW");
    assert.equal(reasons["skyClipper:nogas"], "GAS_UNITS_REQUIRED");
    assert.ok(out.rejected.some((r) => r.id === null && r.reason === "BAD_CANDIDATE_ID"));
    assert.equal(out.entries.length, 0);
    assert.equal(out.signerPlans.length, 0);

    // base fee so high the 0.05 ETH cap refuses the bid: entry vetoed, nothing forwarded
    const hot = planKeeperCascadeOverdrive({
      candidates: { aaveV3: [{ id: "whale", input: aaveInput(), livePlan: eoaPlan() }] },
      baseFeeWei: 200n * GWEI,
      settings: settings(),
    });
    assert.equal(hot.entries[0].shouldSend, false);
    assert.equal(hot.entries[0].vetoReason, "BASE_GAS_EXCEEDS_TX_COST_CAP");
    assert.equal(hot.signerPlans.length, 0);

    // exhausted revert budget vetoes
    const broke = planKeeperCascadeOverdrive({
      candidates: { aaveV3: [{ id: "whale", input: aaveInput(), livePlan: eoaPlan() }] },
      baseFeeWei: 10n * GWEI,
      revertBudgetRemainingWei: 10n ** 12n,
      settings: settings(),
    });
    assert.equal(broke.entries[0].vetoReason, "REVERT_BUDGET_EXHAUSTED");
  });

  it("refuses bad live plans, unknown sources and non-BigInt base fees", () => {
    const bad = planKeeperCascadeOverdrive({
      candidates: { aaveV3: [{ id: "x", input: aaveInput(), livePlan: { chainId: 1, kind: "EOA", to: "0x0000000000000000000000000000000000000000", data: "0xdeadbeef" } }] },
      baseFeeWei: 10n * GWEI,
      settings: settings(),
    });
    assert.equal(bad.entries[0].vetoReason, "LIVE_PLAN_BAD_TARGET");
    assert.equal(bad.signerPlans.length, 0);
    assert.throws(() => planKeeperCascadeOverdrive({ candidates: { uniswapX: [] }, baseFeeWei: 1n }), /unknown cascade source/);
    // inherited (prototype) sources are ignored: only own keys are read
    const inherited = planKeeperCascadeOverdrive({
      candidates: Object.create({ aaveV3: [{ id: "x", input: aaveInput(), livePlan: eoaPlan() }] }),
      baseFeeWei: 10n * GWEI,
      settings: settings(),
    });
    assert.equal(inherited.considered, 0);
    assert.equal(inherited.signerPlans.length, 0);
    assert.throws(() => planKeeperCascadeOverdrive({ candidates: {}, baseFeeWei: 10 }), /baseFeeWei/);
  });

  it("settings parse strictly and keep the 0.05 ETH cap", () => {
    const s = keeperCascadeSettings({});
    assert.equal(s.bidShareBps, 5_000n);
    assert.equal(s.maxTxCostCapWei, 50_000_000_000_000_000n);
    assert.equal(s.liveForwarding, false, "cascade plans never reach the signer by default");
    assert.equal(keeperCascadeSettings({ KEEPER_CASCADE_LIVE_PLANS: "1" }).liveForwarding, true);
    assert.throws(() => keeperCascadeSettings({ KEEPER_CASCADE_LIVE_PLANS: "yes" }), /KEEPER_CASCADE_LIVE_PLANS/);
    assert.throws(() => keeperCascadeSettings({ KEEPER_CASCADE_MAX_TX_COST_ETH: "0.06" }), /0\.05/);
    assert.throws(() => keeperCascadeSettings({ KEEPER_CASCADE_BID_SHARE_BPS: "9600" }), /BID_SHARE/);
    assert.throws(() => keeperCascadeSettings({ KEEPER_CASCADE_MAX_BATCH_COUNT: "1.5" }), /MAX_BATCH_COUNT/);
  });
});

describe("W68 runKeeperCycle cascade wiring", () => {
  const mkConfig = (dir) =>
    loadRunnerConfig({
      KEEPER_LIVE_ARMED: "0",
      KEEPER_STATE_DIR: dir,
      KEEPER_ENABLE_PEGKEEPER: "0",
      KEEPER_ENABLE_SKY: "0",
      KEEPER_ENABLE_AVANTIS: "0",
    });
  const cascadeSrc = { candidates: { aaveV3: [{ id: "whale", input: aaveInput(), livePlan: eoaPlan() }] }, baseFeeWei: 10n * GWEI };

  it("absent cascade: status doc unchanged and live.execute gets no cascadePlans", async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w68-keeper-"));
    try {
      let seen = null;
      const live = { execute: async (a) => ((seen = a), { planned: 0, broadcast: 0, results: [] }), statusFields: () => ({}) };
      const out = await runKeeperCycle({ config: mkConfig(dir), live, now: () => 1_000 });
      assert.equal("cascadeOverdrive" in out, false);
      assert.equal("cascadePlans" in seen, false);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("dry-run: plans and reports the cascade but forwards nothing without KEEPER_CASCADE_LIVE_PLANS=1", async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w68-keeper-"));
    try {
      const config = mkConfig(dir);
      config.cascade = keeperCascadeSettings({});
      let seen = null;
      const live = { execute: async (a) => ((seen = a), { planned: 0, broadcast: 0, results: [] }), statusFields: () => ({}) };
      const out = await runKeeperCycle({ config, live, cascade: async () => cascadeSrc, now: () => 1_000 });
      assert.equal(out.cascadeOverdrive.entries.length, 1);
      assert.equal(out.cascadeOverdrive.liveForwarding, false);
      assert.deepEqual(out.cascadeOverdrive.signerPlanIds, ["cascade:aaveV3:whale"]);
      assert.equal("signerPlans" in out.cascadeOverdrive, false, "no calldata in the status file");
      assert.equal("cascadePlans" in seen, false);
      assert.equal(LIVE_BROADCAST_CAPABLE, false);
      const disk = JSON.parse(fs.readFileSync(config.statusPath, "utf8"));
      assert.equal(disk.cascadeOverdrive.schema, CASCADE_OVERDRIVE_SCHEMA);
      assert.equal(disk.cascadeOverdrive.entries[0].priorityFeeHintWei, String(out.cascadeOverdrive.entries[0].priorityFeeHintWei));
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("opted in: the packed, bid plan reaches the live session with priorityFeeHintWei", async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w68-keeper-"));
    try {
      const config = mkConfig(dir);
      config.cascade = keeperCascadeSettings({ KEEPER_CASCADE_LIVE_PLANS: "1" });
      let seen = null;
      const live = { execute: async (a) => ((seen = a), { planned: 1, broadcast: 0, results: [] }), statusFields: () => ({}) };
      const out = await runKeeperCycle({ config, live, cascade: cascadeSrc, now: () => 1_000 });
      assert.equal(seen.cascadePlans.length, 1);
      const p = seen.cascadePlans[0];
      assert.equal(String(p.priorityFeeHintWei), String(out.cascadeOverdrive.entries[0].priorityFeeHintWei));
      assert.equal(typeof p.priorityFeeHintWei, "bigint", "the signer receives an exact BigInt hint");
      assert.ok(p.priorityFeeHintWei > 2n * GWEI, "profit-share bid beats the flat 2 gwei ceiling");
      assert.equal(p.to, TARGET);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("a throwing cascade source is reported, never breaks the cycle", async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w68-keeper-"));
    try {
      const out = await runKeeperCycle({
        config: mkConfig(dir),
        cascade: async () => {
          throw new Error("source down");
        },
        now: () => 1_000,
      });
      assert.match(out.cascadeOverdrive.error, /source down/);
      assert.deepEqual(out.cascadeOverdrive.signerPlanIds, []);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});

describe("W68 SPEED-8 armed native opt-in", () => {
  after(async () => {
    clearKeeperArmedDemotionLatch();
    await loadNativeKeeperKernels({ env: { KEEPER_LIVE_ARMED: "0" }, force: true });
  });
  const goodAddon = () => ({
    nativeLoaded: true,
    fleet_kernels_contract: () => FLEET_KERNELS_CONTRACT,
    mc_erc4626_pendle_quote: (i) => mcErc4626PendleQuoteTwin(i),
    mc_pga_nash_tip_wei: (...a) => mcPgaNashTipWeiTwin(...a),
  });

  it("does nothing unless armed AND KEEPER_ARMED_NATIVE_KERNELS=1", async () => {
    assert.equal(await activateKeeperArmedNativeKernels({ env: { KEEPER_LIVE_ARMED: "0", KEEPER_ARMED_NATIVE_KERNELS: "1" }, armed: false }), null);
    assert.equal(await activateKeeperArmedNativeKernels({ env: { KEEPER_LIVE_ARMED: "1" }, armed: true }), null);
    await assert.rejects(
      () => activateKeeperArmedNativeKernels({ env: { KEEPER_LIVE_ARMED: "1", KEEPER_ARMED_NATIVE_KERNELS: "true" }, armed: true }),
      /KEEPER_ARMED_NATIVE_KERNELS/,
    );
  });

  it("armed + opted in: golden-verified native with sampled cross-check; a stale contract stays on the JS twins", async () => {
    clearKeeperArmedDemotionLatch();
    const s = await activateKeeperArmedNativeKernels({
      env: { KEEPER_LIVE_ARMED: "1", KEEPER_ARMED_NATIVE_KERNELS: "1" },
      armed: true,
      importFn: async () => goodAddon(),
    });
    assert.equal(s.activeEngine, "native_rust_napi");
    assert.equal(s.armedMode, true);
    assert.equal(s.goldenVerified, true);
    assert.equal(s.crossCheck, true);
    const stale = await activateKeeperArmedNativeKernels({
      env: { KEEPER_LIVE_ARMED: "1", KEEPER_ARMED_NATIVE_KERNELS: "1" },
      armed: true,
      importFn: async () => ({ ...goodAddon(), fleet_kernels_contract: () => "fleet_kernels/0" }),
    });
    assert.equal(stale.activeEngine, "js_twin");
    assert.equal(nativeKeeperKernelsStatus().activeEngine, "js_twin");
  });
});

describe("W68 executor_v3_encoder own-property dispatch (PR #709 review)", () => {
  const PROTO_KEYS = ["constructor", "__proto__", "toString", "valueOf", "hasOwnProperty", "isPrototypeOf", "toLocaleString"];

  it("inherited Object.prototype keys never resolve to a step builder", () => {
    for (const kind of PROTO_KEYS) {
      assert.equal(ownDispatch(STEP_BUILDERS, kind), undefined, kind);
      assert.throws(
        () => buildStepsFromTemplate([{ kind, target: TARGET }], { executor: EXEC }),
        (err) => err.code === "V3_INVALID" && /UNKNOWN_STEP_KIND/.test(err.message),
        kind,
      );
    }
    // non-string kinds are refused too (no String() coercion into a prototype key)
    assert.throws(() => buildStepsFromTemplate([{ kind: { toString: () => "constructor" } }]), /UNKNOWN_STEP_KIND/);
    assert.throws(() => buildStepsFromTemplate([{ kind: ["constructor"] }]), /UNKNOWN_STEP_KIND/);
  });

  it("inherited keys never resolve to a V3 path, flash kind or wrapped-native entry", () => {
    for (const k of PROTO_KEYS) {
      assert.equal(ownDispatch(V3_PATHS, k), undefined);
      assert.throws(() => bindV3Call(k, { minProfit: 1n }), (err) => err.code === "V3_INVALID");
    }
    for (const k of ["CONSTRUCTOR", "__PROTO__", "TOSTRING", "VALUEOF"]) assert.equal(ownDispatch(FLASH_KIND, k), undefined);
    assert.throws(
      () =>
        bindV3Route(
          {
            chainId: 1, path: "FLASH_STEPS", profitToken: TARGET, minProfit: 1n,
            steps: [{ kind: "v4Sync", poolManager: TARGET, currency: TARGET }],
            flash: { kind: "constructor", provider: TARGET, loanToken: TARGET, amount: 1n },
          },
          { executor: EXEC },
        ),
      /flash\.kind/,
    );
    assert.equal(isWrappedNativeToken("constructor", TARGET), false);
    assert.equal(ownDispatch(STEP_BUILDERS, "v4Sync"), STEP_BUILDERS.v4Sync, "own keys still resolve");
  });
});

describe("W68 shared revert budget across a cascade batch", () => {
  it("each accepted entry spends its worst case from a supplied budget", () => {
    const out = planKeeperCascadeOverdrive({
      candidates: {
        aaveV3: [{ id: "whale", input: aaveInput(), livePlan: eoaPlan() }],
        compoundV3: [{ id: "comet-usdc", input: cometInput(), livePlan: eoaPlan() }],
      },
      baseFeeWei: 10n * GWEI,
      revertBudgetRemainingWei: 60_000_000_000_000_000n,
      settings: settings(),
    });
    assert.equal(out.entries[0].shouldSend, true);
    const spent = out.entries[0].worstCaseTxCostWei;
    const second = out.entries[1];
    if (second.shouldSend) assert.ok(spent + second.worstCaseTxCostWei <= 60_000_000_000_000_000n);
    else assert.equal(second.vetoReason, "REVERT_BUDGET_EXHAUSTED");
    assert.equal(out.signerPlans.length, out.entries.filter((e) => e.shouldSend).length);
  });
});

// ---------------------------------------------------------------------------------------------------------------
// PR #715 review round 1 (P0-3, P1-1, P1-3, P2-1, P2-2, P2-4)
// ---------------------------------------------------------------------------------------------------------------

const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const EXECUTOR = A(0xe9e9);
const WETH = E.WRAPPED_NATIVE_BY_CHAIN[1];
const v3Route = () => ({
  chainId: 1, path: "FLASH_STEPS", profitToken: WETH, minProfit: "1000000000000000",
  flash: { kind: "BALANCER", provider: A(0xba), loanToken: WETH, amount: "1000000000000000000" },
  steps: [
    { kind: "uniV3ExactInputSingle", router: A(0x33), tokenIn: WETH, tokenOut: A(0x31), fee: 100, recipient: "$EXECUTOR" },
    { kind: "erc4626Redeem", vault: A(0x31), asset: WETH, receiver: "$EXECUTOR", owner: "$EXECUTOR" },
  ],
});
const boundV3Plan = () => {
  const { chainId, binding } = E.bindV3Route(v3Route(), { executor: EXECUTOR });
  return { chainId, kind: "V3", to: EXECUTOR, data: binding.data, value: 0n, v3: binding };
};
const flashExecutor = (actual) => ({ to, data }) => {
  if (to !== EXECUTOR) return null;
  if (data.slice(0, 10) !== E.V3_SELECTORS.executeFlashSteps) return { revert: E.encodeV3Error("Unauthorized()") };
  const minProfit = E.abiDecode(["uint8", "address", "address", "uint256", `${E.STEP_TUPLE}[]`, "address", "uint256"], `0x${data.slice(10)}`)[6];
  return minProfit > actual ? { revert: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [actual, minProfit]) } : { result: "0x" };
};
const jsonBig = (x) => JSON.stringify(x, (_, v) => (typeof v === "bigint" ? String(v) : v));

describe("P0-3: V3 cascade plans use the signer's { to, data, v3: { encode, floor, profitToWei } } contract", () => {
  it("a real bound V3 cascade plan is forwarded and broadcasts through openKeeperLive; a { binding: {} } stub is refused", async () => {
    const out = planKeeperCascadeOverdrive({
      candidates: {
        aaveV3: [
          { id: "real", input: aaveInput(), livePlan: boundV3Plan() },
          { id: "stub", input: aaveInput({ minNetProfitDebt: 101n * E6 }), conflictKey: "stub", livePlan: { chainId: 1, kind: "V3", binding: {} } },
          { id: "stub2", input: aaveInput({ minNetProfitDebt: 102n * E6 }), conflictKey: "stub2", livePlan: { ...boundV3Plan(), v3: { encode: () => "0x", floor: 0n, profitToWei: () => 1n } } },
        ],
      },
      baseFeeWei: 10n * GWEI,
      pricedAtBlock: 20_000_000n, // review r5: the snapshot block (the mock signer's head), carried by every signer plan
      pricedAtBlockHash: headHashOf(20_000_000n), // W68 scan price trust: and its hash
      settings: settings(),
    });
    const why = Object.fromEntries(out.entries.map((e) => [e.id, e.vetoReason]));
    assert.equal(why["aaveV3:real"], null);
    assert.equal(why["aaveV3:stub"], "LIVE_PLAN_BAD_TARGET");
    assert.equal(why["aaveV3:stub2"], "LIVE_PLAN_V3_BAD_FLOOR");
    assert.deepEqual(out.signerPlans.map((p) => p.id), ["cascade:aaveV3:real"]);

    const dir = tempDir();
    const mock = createMockEvm({ executor: EXECUTOR, onCall: flashExecutor(WAD) });
    try {
      const env = armedEnv("KEEPER", { keyFile: writeKeyFile(dir), executor: EXECUTOR, extra: { KEEPER_STATE_DIR: path.join(dir, "state"), KEEPER_LIVE_RPC_URLS_1: `${RPC_URL},${RPC_URL_B}` } });
      const config = loadRunnerConfig({ ...env, KEEPER_LIVE_ARMED: "0" });
      const breaker = createKeeperBreaker({ statePath: config.breakerStatePath, haltPath: config.haltPath });
      const live = await openKeeperLive({ env, config, armedConfig: S.resolveLiveArming(env, keeperDynamicBidSpec(env)).config, breaker, deps: { live: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] } } });
      try {
        // the stub, had it been forwarded, is refused by the signer before any signature
        const stub = await live.execute({ scanHeads: new Map([[1, mock.state.headNumber]]), keepers: {}, ethPriceUsdWad: 3_000n * WAD, cascadePlans: [{ id: "x", source: "cascade_aaveV3", chainId: 1, kind: "V3", binding: {}, expectedProfitWei: WAD, pricedAtBlock: mock.state.headNumber, pricedAtBlockHash: headHashOf(mock.state.headNumber) }], ethPriceAt: { number: mock.state.headNumber, hash: headHashOf(mock.state.headNumber) } });
        assert.equal(stub.broadcast, 0);
        assert.equal(stub.results[0].outcome, "PLAN_INVALID");
        assert.equal(mock.state.relayLog.length, 0);
        const res = await live.execute({ scanHeads: new Map([[1, mock.state.headNumber]]), keepers: {}, ethPriceUsdWad: 3_000n * WAD, ethPriceAt: { number: mock.state.headNumber, hash: headHashOf(mock.state.headNumber) }, cascadePlans: out.signerPlans });
        assert.equal(res.broadcast, 1, jsonBig(res.results));
        const sent = S.parseSignedEip1559(mock.bundleTxs()[0]);
        assert.equal(sent.tx.data.slice(0, 10), E.V3_SELECTORS.executeFlashSteps);
      } finally {
        live.close();
      }
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});

describe("P1-1: a cascade source can never enable signer forwarding", () => {
  const mkConfig = (dir) =>
    loadRunnerConfig({ KEEPER_LIVE_ARMED: "0", KEEPER_STATE_DIR: dir, KEEPER_ENABLE_PEGKEEPER: "0", KEEPER_ENABLE_SKY: "0", KEEPER_ENABLE_AVANTIS: "0" });
  for (const [label, cascadeCfg] of [["KEEPER_CASCADE_LIVE_PLANS=0", keeperCascadeSettings({})], ["no runner cascade settings", undefined]]) {
    it(`${label}: src.settings { liveForwarding: true } is ignored`, async () => {
      const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w68-keeper-"));
      try {
        const config = mkConfig(dir);
        if (cascadeCfg) config.cascade = cascadeCfg;
        let seen = null;
        const live = { execute: async (a) => ((seen = a), { planned: 0, broadcast: 0, results: [] }), statusFields: () => ({}) };
        const out = await runKeeperCycle({
          config, live, now: () => 1_000,
          cascade: { candidates: { aaveV3: [{ id: "whale", input: aaveInput(), livePlan: eoaPlan() }] }, baseFeeWei: 10n * GWEI, settings: { ...keeperCascadeSettings({}), liveForwarding: true } },
        });
        assert.equal(out.cascadeOverdrive.liveForwarding, false);
        assert.equal("cascadePlans" in seen, false);
      } finally {
        fs.rmSync(dir, { recursive: true, force: true });
      }
    });
  }
});

describe("P1-3: armed without KEEPER_ARMED_NATIVE_KERNELS=1 resets to the exact JS twins", () => {
  after(async () => {
    clearKeeperArmedDemotionLatch();
    await loadNativeKeeperKernels({ env: { KEEPER_LIVE_ARMED: "0" }, force: true });
  });
  it("a native engine loaded earlier is dropped when armed and not opted in", async () => {
    clearKeeperArmedDemotionLatch();
    await loadNativeKeeperKernels({
      env: { KEEPER_LIVE_ARMED: "0" },
      importFn: async () => ({
        nativeLoaded: true,
        fleet_kernels_contract: () => FLEET_KERNELS_CONTRACT,
        mc_erc4626_pendle_quote: (i) => mcErc4626PendleQuoteTwin(i),
        mc_pga_nash_tip_wei: (...a) => mcPgaNashTipWeiTwin(...a),
      }),
      force: true,
    });
    assert.equal(nativeKeeperKernelsStatus().activeEngine, "native_rust_napi");
    for (const flag of [undefined, "0", ""]) {
      const env = { KEEPER_LIVE_ARMED: "1", ...(flag === undefined ? {} : { KEEPER_ARMED_NATIVE_KERNELS: flag }) };
      assert.equal(await activateKeeperArmedNativeKernels({ env, armed: true }), null);
      const st = nativeKeeperKernelsStatus();
      assert.equal(st.activeEngine, "js_twin");
      assert.equal(st.armedMode, false);
    }
    // disarmed: untouched (the dry-run plane keeps its own choice)
    assert.equal(await activateKeeperArmedNativeKernels({ env: { KEEPER_LIVE_ARMED: "0" }, armed: false }), null);
  });
});

describe("P2-1 / P2-2: candidate isolation, batch mode, budget order and borrower conflicts", () => {
  it("an oversized candidate is rejected alone; the rest still pack", () => {
    const out = planKeeperCascadeOverdrive({
      candidates: {
        aaveV3: [{ id: "ok", input: aaveInput() }, { id: "huge", input: aaveInput({ gasUnits: 31_000_000n }) }],
        skyClipper: [{ id: "huge-sky", input: skyInput(), gasUnits: 31_000_000n }],
      },
      baseFeeWei: 10n * GWEI,
      settings: settings(),
    });
    const why = Object.fromEntries(out.rejected.map((r) => [r.id, r.reason]));
    assert.equal(why["skyClipper:huge-sky"], "GAS_UNITS_OUT_OF_RANGE");
    assert.equal(why["aaveV3:huge"], "PLANNER_BIGINT_ABOVE_MAX");
    assert.deepEqual(out.entries.map((e) => e.id), ["aaveV3:ok"]);
  });

  it("BATCH_STEPS mode is honoured (step indexes, overhead), invalid modes refuse", () => {
    const out = planKeeperCascadeOverdrive({
      candidates: { aaveV3: [{ id: "ok", input: aaveInput() }], compoundV3: [{ id: "c", input: cometInput() }] },
      baseFeeWei: 10n * GWEI,
      settings: settings({ batchMode: "BATCH_STEPS" }),
    });
    assert.equal(out.batch.mode, "BATCH_STEPS");
    assert.deepEqual(out.entries.map((e) => e.stepIndex), [0, 1]);
    assert.ok(out.entries.every((e) => !("relativeNonce" in e)));
    assert.equal(keeperCascadeSettings({ KEEPER_CASCADE_BATCH_MODE: "BATCH_STEPS" }).batchMode, "BATCH_STEPS");
    assert.throws(() => keeperCascadeSettings({ KEEPER_CASCADE_BATCH_MODE: "PARALLEL" }), /KEEPER_CASCADE_BATCH_MODE/);
    assert.throws(() => planKeeperCascadeOverdrive({ candidates: {}, baseFeeWei: 1n, settings: settings({ batchMode: "X" }) }), /batchMode/);
  });

  it("planning-only entries never drain the revert budget ahead of a live plan", () => {
    const out = planKeeperCascadeOverdrive({
      candidates: {
        aaveV3: [{ id: "plan-only", input: aaveInput() }], // ranks first (best profit per gas), no livePlan
        compoundV3: [{ id: "live", input: cometInput(), livePlan: eoaPlan() }],
      },
      baseFeeWei: 10n * GWEI,
      revertBudgetRemainingWei: 51_000_000_000_000_000n,
      settings: settings(),
    });
    assert.equal(out.entries[0].id, "aaveV3:plan-only");
    assert.equal(out.entries[0].vetoReason, "NO_LIVE_PLAN");
    const live = out.entries.find((e) => e.id === "compoundV3:live");
    assert.equal(live.shouldSend, true, jsonBig(live));
    assert.deepEqual(out.signerPlans.map((p) => p.id), ["cascade:compoundV3:live"]);
  });

  it("two Aave liquidations of the same borrower never share a batch", () => {
    const out = planKeeperCascadeOverdrive({
      candidates: { aaveV3: [{ id: "a", input: { ...aaveInput(), borrower: "0xAbC0000000000000000000000000000000000001" } }, { id: "b", input: { ...aaveInput({ minNetProfitDebt: 101n * E6 }), borrower: "0xabc0000000000000000000000000000000000001" } }] },
      baseFeeWei: 10n * GWEI,
      settings: settings(),
    });
    assert.equal(out.entries.length, 1);
    assert.deepEqual(out.batch.skipped.map((x) => x.reason), ["CONFLICT_KEY"]);
  });
});

describe("P2-4: encoder flash kind and chain id inputs are strict", () => {
  const route = (kind) => ({ ...v3Route(), flash: { ...v3Route().flash, kind } });
  it("flash.kind refuses arrays, booleans, objects and unknown ids", () => {
    for (const bad of [["MORPHO"], true, { toString: () => "MORPHO" }, 7, 1.5, "9", null]) {
      assert.throws(() => E.bindV3Route(route(bad), { executor: EXECUTOR }), /flash\.kind/, jsonBig(bad));
    }
    for (const good of ["MORPHO", "balancer", 2, "3"]) assert.ok(E.bindV3Route(route(good), { executor: EXECUTOR }).binding);
  });
  it("isWrappedNativeToken accepts only safe-integer or canonical decimal chain ids", () => {
    assert.equal(isWrappedNativeToken(1, WETH), true);
    assert.equal(isWrappedNativeToken("1", WETH), true);
    for (const bad of [true, [1], "0x1", " 1", "01", 1.0000001, {}, null]) assert.equal(isWrappedNativeToken(bad, WETH), false, jsonBig(bad));
  });
});
