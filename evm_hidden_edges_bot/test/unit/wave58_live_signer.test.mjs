/**
 * Wave 58 PR-B8 (Lane B): evm_hidden_edges_bot armed wiring — Morpho PreLiquidation through
 * ApexAtomicFlashExecutorV3.executeMorphoPreLiq and Euler V2 liquidation through a direct-EOA EVC.batch. Offline:
 * every RPC / relay is the in-memory mock in keepers_evm/test/unit/live_harness.mjs.
 */
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";

import * as S from "../../../keepers_evm/evm_live_signer.mjs";
import * as E from "../../../keepers_evm/executor_v3_encoder.mjs";
import { GWEI, armedEnv, createMockEvm as createMockEvmAt, tempDir, word, relayAuthAddress, writeKeyFile } from "../../../keepers_evm/test/unit/live_harness.mjs";
import { armedScanFixture, withSampleOracle } from "./armed_morpho_fixture.mjs";
import {
  buildEulerEvcPlans, buildEulerUnwindItems, buildMorphoPreLiqPlans, decodePreLiquidateCalldata, evcSubAccount, hiddenEdgesLiveSpec, loadHiddenEdgesRoutes,
} from "../../hidden_edges_live_plans.mjs";
import { buildConfig, main, openHiddenEdgesLive, runCycle } from "../../hidden_edges_runner.mjs";
import { createCircuitBreaker } from "../../rpc_and_safety.mjs";

const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const NOW = 1_800_000_000_000;
// W68 round 8 (R7-2b): the mock chain stamps its head from this file's fixed clock, not the wall clock
const createMockEvm = (o = {}) => createMockEvmAt({ now: () => NOW, ...o });
const EXECUTOR = A(0xe5e5);
const EVC = A(0xec0);
const MARKET = `0x${"ab".repeat(32)}`;
const capture = () => {
  let text = "";
  return { stdout: { write: (s) => { text += s; } }, text: () => text };
};
const preLiqCalldata = (borrower, seized) => E.encodeFunctionCall("preLiquidate(address,uint256,uint256,bytes)", [borrower, seized, 0n, "0x"]);
const morphoRoute = () => ({
  chainId: 1, loanToken: A(0x10), profitTokenDecimals: 6, profitTokenPriceUsd: "1", minProfit: "1000",
  unwind: [{ kind: "uniV3ExactInputSingle", router: A(0x20), tokenIn: A(0x30), tokenOut: A(0x10), fee: 500, recipient: "$EXECUTOR" }],
});
const v3Executor = ({ actual = 50_000_000n } = {}) => ({ to, data }) => {
  if (to !== EXECUTOR) return null;
  const sel = data.slice(0, 10);
  if (sel !== E.V3_SELECTORS.executeMorphoPreLiq) return { revert: E.encodeV3Error("Unauthorized()") };
  const minProfit = E.abiDecode(["address", "bytes", `${E.STEP_TUPLE}[]`, "address", "uint256"], `0x${data.slice(10)}`)[4];
  return minProfit > actual ? { revert: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [actual, minProfit]) } : { result: "0x" };
};

describe("evm_hidden_edges_bot armed refusals (before any I/O)", () => {
  it("HIDDEN_EDGES_LIVE_ARMED=1 without a key, or with --offline-sample, exits 2 with LIVE_ARMED_REFUSED and touches nothing", async () => {
    const dir = tempDir();
    try {
      let fetched = 0;
      const fetchImpl = async () => { fetched += 1; throw new Error("no I/O expected"); };
      const stateDir = path.join(dir, "state");
      const c1 = capture();
      assert.equal(await main(["--once"], { env: { HIDDEN_EDGES_LIVE_ARMED: "1", HIDDEN_EDGES_STATE_DIR: stateDir }, stdout: c1.stdout, loadDotenv: false, fetchImpl }), 2);
      assert.match(c1.text(), /refused: LIVE_ARMED_REFUSED: armed preflight failed: no operator key/);
      const keyFile = writeKeyFile(dir);
      const c2 = capture();
      const env = { ...armedEnv("HIDDEN_EDGES", { keyFile, executor: EXECUTOR }), HIDDEN_EDGES_STATE_DIR: stateDir };
      assert.equal(await main(["--once", "--offline-sample"], { env, stdout: c2.stdout, loadDotenv: false, fetchImpl }), 2);
      assert.match(c2.text(), /never runs on offline sample fixtures/);
      assert.equal(fetched, 0);
      assert.equal(fs.existsSync(stateDir), false);
      const c3 = capture();
      assert.equal(await main(["--once"], { env: { ...env, HIDDEN_EDGES_MORPHO_ROUTES_JSON: "{not json" }, stdout: c3.stdout, loadDotenv: false, fetchImpl }), 2);
      assert.match(c3.text(), /LIVE_ARMED_REFUSED: live preflight failed \(ROUTES_INVALID/);
      assert.equal(fetched, 0, "a malformed route table refuses before the key is read or any RPC is called");
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
  it("Morpho routes make the V3 executor mandatory for that chain", () => {
    const env = { HIDDEN_EDGES_LIVE_ARMED: "1", HIDDEN_EDGES_PRIVATE_KEY_FILE: "/k", HIDDEN_EDGES_LIVE_RPC_URLS_1: "https://rpc.example.invalid", HIDDEN_EDGES_RELAYS_1: "fb=https://relay.example.invalid", HIDDEN_EDGES_MORPHO_ROUTES_JSON: "{}" };
    const r = S.loadEvmLiveConfig(env, hiddenEdgesLiveSpec(env));
    assert.ok(r.problems.some((p) => /APEX_EXECUTOR_V3_ADDRESS_1/.test(p)), r.problems.join("; "));
  });
});

describe("Morpho PreLiquidation -> ApexAtomicFlashExecutorV3.executeMorphoPreLiq", () => {
  it("binds READY plans with an owner unwind route to the exact V3 calldata; skips WATCH, unrouted and mismatched plans", () => {
    const routes = new Map([[MARKET, morphoRoute()]]);
    const ready = { kind: "MORPHO_PRELIQ_ALERT", level: "READY", wouldExecute: true, opportunityId: "m1", marketId: MARKET, borrower: A(0x1), target: A(0xcc), calldata: preLiqCalldata(A(0x1), 777n), expectedNetUsdMicro: 30_000_000n, loanToken: A(0x10), loanDecimals: 6 };
    const watch = { ...ready, opportunityId: "m2", level: "WATCH", wouldExecute: false, calldata: null };
    const unrouted = { ...ready, opportunityId: "m3", marketId: `0x${"cd".repeat(32)}` };
    const lying = { ...ready, opportunityId: "m4", calldata: preLiqCalldata(A(0x9), 777n) };
    const { plans, skipped } = buildMorphoPreLiqPlans({ morphoPlans: [ready, watch, unrouted, lying], routes, executorByChain: new Map([[1, EXECUTOR]]), nativeUsdMicro: 3_000_000_000n, chainId: 1 });
    assert.equal(plans.length, 1);
    assert.deepEqual(skipped.map((s) => s.reason.split(":")[0]), ["NO_UNWIND_ROUTE", "PLAN_INVALID"]);
    const p = plans[0];
    assert.equal(p.kind, "V3");
    assert.equal(p.to, EXECUTOR);
    assert.equal(p.expectedProfitWei, 10n ** 16n, "$30 at $3000 per ETH");
    const expected = E.encodeExecuteMorphoPreLiq({
      preLiquidation: A(0xcc), borrower: A(0x1), seizedAssets: 777n, repaidShares: 0n, loanToken: A(0x10), minProfit: 1000n,
      unwindSteps: [E.STEP_BUILDERS.uniV3ExactInputSingle({ router: A(0x20), tokenIn: A(0x30), tokenOut: A(0x10), fee: 500, recipient: EXECUTOR })],
    });
    assert.equal(p.data, expected);
    assert.equal(p.v3.encode(2000n).slice(0, 10), E.V3_SELECTORS.executeMorphoPreLiq);
    assert.deepEqual(decodePreLiquidateCalldata(ready.calldata), { borrower: A(0x1), seizedAssets: 777n, repaidShares: 0n });
  });
});

describe("Euler V2 -> direct-EOA EVC.batch (EVC never allowlisted on V3)", () => {
  const signer = S.createSigner(`0x${"5a".repeat(32)}`);
  const liquidator = evcSubAccount(signer.address, 255);
  const eulerPlan = (extra = {}) => ({
    kind: "EULER_EVC_BATCH_PLAN", wouldExecute: true, opportunityId: "e1", vault: A(0xee), violator: A(0x77), liquidatorSubAccount: liquidator,
    expectedNetUsdMicro: 60_000_000n, steps: [{ op: "Vault.liquidate", collateral: A(0xa1) }, { op: "Vault.liquidate", collateral: A(0xa2) }], ...extra,
  });
  const route = { chainId: 1, minYieldBps: 9_950, collaterals: [A(0xa1), A(0xa2)], profitToken: "0x0000000000000000000000000000000000000010", profitTokenDecimals: 6, profitTokenPriceUsd: "1", items: [
    { kind: "raw", targetContract: A(0x5a5), onBehalfOfAccount: "$LIQUIDATOR", value: "0", data: "0x12345678" },
    { kind: "verifyDebtMax", verifier: A(0x5f), vault: "$LIABILITY_VAULT", account: "$LIQUIDATOR", amountMax: "0", deadlineSecs: 60 },
  ] };
  const ethCall = async (_cid, { data }) => {
    const [, , collateral] = E.abiDecode(["address", "address", "address"], `0x${data.slice(10)}`);
    return `0x${word(collateral === A(0xa1) ? 1_000n : 2_000n)}${word(10_000n)}`;
  };
  it("builds enableController + enableCollateral + liquidate(maxRepay, maxYield x 99.5%) + unwind ending in verifyDebtMax", async () => {
    const { plans, skipped } = await buildEulerEvcPlans({ scanBlock: 20_000_000n, eulerPlans: [eulerPlan()], routes: new Map([[A(0xee), route]]), evc: EVC, chainId: 1, signerAddress: signer.address, liquidatorSubAccountId: 255, ethCall, nowMs: NOW, nativeUsdMicro: 3_000_000_000n });
    assert.deepEqual(skipped, []);
    const p = plans[0];
    assert.equal(p.kind, "EOA");
    assert.equal(p.to, EVC);
    assert.equal(p.data.slice(0, 10), E.EOA_SELECTORS.evcBatch);
    assert.equal(p.expectedProfitWei, 2n * 10n ** 16n);
    const [items] = E.abiDecode(["(address,address,uint256,bytes)[]"], `0x${p.data.slice(10)}`);
    assert.equal(items.length, 7);
    assert.deepEqual(items.slice(0, 3).map((i) => [i[0], i[1], i[3].slice(0, 10)]), [
      [EVC, S.ZERO_ADDRESS, E.EOA_SELECTORS.evcEnableController], [EVC, S.ZERO_ADDRESS, E.EOA_SELECTORS.evcEnableCollateral], [EVC, S.ZERO_ADDRESS, E.EOA_SELECTORS.evcEnableCollateral],
    ]);
    assert.equal(items[3][0], A(0xee));
    assert.equal(items[3][1], liquidator, "liquidate runs on behalf of the signer's own sub-account");
    assert.deepEqual(E.abiDecode(["address", "address", "uint256", "uint256"], `0x${items[3][3].slice(10)}`), [A(0x77), A(0xa1), 1_000n, 9_950n]);
    assert.deepEqual(E.abiDecode(["address", "address", "uint256", "uint256"], `0x${items[4][3].slice(10)}`)[2], 2_000n);
    assert.equal(items[5][1], liquidator);
    assert.equal(items[6][1], liquidator, "verifyDebtMax MUST use liquidator onBehalfOfAccount (never ZERO_ADDRESS -> EVC_NotAuthorized)");
    assert.equal(items[6][3].slice(0, 10), E.EOA_SELECTORS.swapVerifierVerifyDebtMax);
    assert.deepEqual(E.abiDecode(["address", "address", "uint256", "uint256"], `0x${items[6][3].slice(10)}`).slice(0, 3), [A(0xee), liquidator, 0n]);
  });
  it("fails closed: no route, no verifyDebtMax, foreign liquidator owner, no native price, nothing to liquidate, ZERO_ADDRESS on external target", async () => {
    const base = { routes: new Map([[A(0xee), route]]), evc: EVC, chainId: 1, signerAddress: signer.address, liquidatorSubAccountId: 255, ethCall, nowMs: NOW, nativeUsdMicro: 3_000_000_000n };
    const reasons = async (over, plan = eulerPlan()) => (await buildEulerEvcPlans({ scanBlock: 20_000_000n, ...base, ...over, eulerPlans: [plan] })).skipped.map((s) => s.reason.split(":")[0]);
    assert.deepEqual(await reasons({ routes: new Map() }), ["NO_UNWIND_ROUTE"]);
    assert.deepEqual(await reasons({ routes: new Map([[A(0xee), { ...route, collaterals: [A(0xa1)] }]]) }), ["COLLATERAL_NOT_LISTED"]);
    assert.deepEqual(await reasons({ routes: new Map([[A(0xee), { ...route, items: route.items.slice(0, 1) }]]) }), ["ROUTES_INVALID"]);
    assert.deepEqual(await reasons({}, eulerPlan({ liquidatorSubAccount: A(0x1234) })), ["LIQUIDATOR_OWNER_NOT_SIGNER"]);
    assert.deepEqual(await reasons({ nativeUsdMicro: null }), ["NO_NATIVE_PRICE"]);
    assert.deepEqual(await reasons({ ethCall: async () => `0x${word(0n)}${word(0n)}` }), ["NOT_LIQUIDATABLE"]);
    const ctx = { evc: EVC, liquidator, owner: signer.address.toLowerCase(), liabilityVault: A(0xee), collaterals: [], nowMs: NOW };
    // raw item omitting onBehalfOfAccount safely defaults to ctx.liquidator (never ZERO_ADDRESS)
    const defaulted = buildEulerUnwindItems([
      { kind: "raw", targetContract: A(0x5a5), value: "0", data: "0x12345678" },
      { kind: "verifyDebtMax", verifier: A(0x5f), vault: "$LIABILITY_VAULT", account: "$LIQUIDATOR", amountMax: "0" },
    ], ctx);
    assert.equal(defaulted[0].onBehalfOfAccount, liquidator);
    assert.equal(defaulted[1].onBehalfOfAccount, liquidator);
    assert.throws(() => buildEulerUnwindItems([{ kind: "raw", targetContract: EVC, data: "0x" }], ctx), /may not call the EVC itself/);
    assert.throws(() => buildEulerUnwindItems([{ kind: "raw", targetContract: A(0x5a5), onBehalfOfAccount: "$ZERO", data: "0x12345678" }], ctx), /never ZERO_ADDRESS/);
    assert.throws(() => buildEulerUnwindItems([{ kind: "raw", targetContract: A(0x5a5), onBehalfOfAccount: S.ZERO_ADDRESS, data: "0x12345678" }], ctx), /never ZERO_ADDRESS/);
    assert.throws(() => buildEulerUnwindItems([{ kind: "verifyDebtMax", verifier: EVC, vault: "$LIABILITY_VAULT", account: "$LIQUIDATOR" }], ctx), /verifier may not be the EVC itself/);
    assert.throws(() => buildEulerUnwindItems([{ kind: "verifyDebtMax", verifier: A(0x5f), onBehalfOfAccount: S.ZERO_ADDRESS, vault: "$LIABILITY_VAULT", account: "$LIQUIDATOR" }], ctx), /never ZERO_ADDRESS/);
    assert.throws(() => buildEulerUnwindItems([{ kind: "verifyDebtMax", verifier: A(1), vault: "$LIABILITY_VAULT", account: "$LIQUIDATOR", amountMax: "5" }], ctx), /amountMax must be 0/);
    // W67 GPT review: never build what the live signer refuses (every item on behalf of the liquidator, bound to the
    // route's liability vault, repay only the liquidator's own debt, and END with the zero-debt check)
    const verify = { kind: "verifyDebtMax", verifier: A(0x5f), vault: "$LIABILITY_VAULT", account: "$LIQUIDATOR" };
    const unwind = (...items) => () => buildEulerUnwindItems([...items, verify], ctx);
    assert.throws(unwind({ kind: "raw", targetContract: A(0x5a5), onBehalfOfAccount: "$OWNER", data: "0x12345678" }), /must be the liquidator sub-account/);
    assert.throws(() => buildEulerUnwindItems([{ ...verify, onBehalfOfAccount: "$OWNER" }], ctx), /must be the liquidator sub-account/);
    assert.throws(() => buildEulerUnwindItems([verify, { kind: "disableController" }], ctx), /must END with verifyDebtMax/);
    assert.throws(unwind({ kind: "disableController", vault: A(0x99) }), /this route's liability vault/);
    assert.throws(unwind({ kind: "repayWithShares", vault: A(0x99), amount: "1" }), /this route's liability vault/);
    assert.throws(unwind({ kind: "repayWithShares", amount: "1", receiver: "$OWNER" }), /liquidator's own debt/);
    assert.equal(unwind({ kind: "repayWithShares", amount: "1", vault: "$LIABILITY_VAULT", receiver: "$LIQUIDATOR" }, { kind: "disableController" })().length, 3);
  });
});

// the sample Morpho plans are forecast from head block 24,000,000; the signer never simulates them below it (W68 round 7)
const SAMPLE_HEAD = 24_000_000n;
describe("runCycle armed end to end (sample scanners -> live session -> private relays)", () => {
  it("READY Morpho PreLiq is probed, signed with minProfit under the probed profit and bundled; status carries gas telemetry", async () => {
    const dir = tempDir();
    const mock = createMockEvm({ executor: EXECUTOR, headNumber: SAMPLE_HEAD, onCall: withSampleOracle(v3Executor({ actual: 50_000_000n })) });
    try {
      const stateDir = path.join(dir, "state", "evm_hidden_edges_bot");
      const keyFile = writeKeyFile(dir);
      const scanFix = armedScanFixture(dir, { headNumber: SAMPLE_HEAD, nowMs: NOW });
      const env = { ...armedEnv("HIDDEN_EDGES", { keyFile, executor: EXECUTOR }), ...scanFix.env, HIDDEN_EDGES_MORPHO_ROUTES_JSON: JSON.stringify({ [MARKET]: morphoRoute() }), HIDDEN_EDGES_NATIVE_USD: "3000" };
      const arming = S.resolveLiveArming(env, hiddenEdgesLiveSpec(env));
      assert.equal(arming.armed, true);
      const cfg = buildConfig({ ...env, HIDDEN_EDGES_LIVE_ARMED: "0" }, { stateDir });
      const breaker = createCircuitBreaker({ stateDir: cfg.stateDir, ...cfg.breaker, now: () => NOW });
      const live = await openHiddenEdgesLive({ env, cfg, armedConfig: arming.config, breaker, deps: { live: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [path.join(dir, "GLOBAL_HALT")] } }, now: () => NOW });
      const said = [];
      const doc = await runCycle({ cfg, now: () => NOW, cycle: 1, sample: false, breaker, rpcFor: scanFix.rpcFor, lastAlerts: new Map(), say: (l) => said.push(l), live });
      live.close();
      assert.equal(doc.armed, true);
      assert.equal(doc.dryRun, false);
      assert.equal(doc.gas_balance_base_units, "3000000000000000000");
      assert.equal(typeof doc.gasObservedAtMs, "number");
      assert.equal(doc.liveExecution.broadcast, 1, JSON.stringify(doc.liveExecution));
      const sent = S.parseSignedEip1559(mock.bundleTxs()[0]);
      assert.equal(sent.from, mock.signer.address);
      assert.equal(sent.tx.to, EXECUTOR);
      const args = E.abiDecode(["address", "bytes", `${E.STEP_TUPLE}[]`, "address", "uint256"], `0x${sent.tx.data.slice(10)}`);
      assert.equal(args[0], "0xcccccccccccccccccccccccccccccccccccccccc");
      assert.equal(args[4], 45_000_000n, "minProfit = probed 50000000 - 10% tolerance");
      assert.ok(mock.state.relayLog.every((e) => e.signedBy === relayAuthAddress() && e.signedBy !== mock.signer.address));
      const euler = doc.liveExecution.planSkips.filter((s) => s.id.startsWith("euler_evc:"));
      assert.ok(euler.length >= 1 && euler.every((s) => /LIQUIDATOR_OWNER_NOT_SIGNER/.test(s.reason)), "sample Euler plans belong to another owner: never signed");
      const written = JSON.parse(fs.readFileSync(path.join(stateDir, "keeper_status.json"), "utf8"));
      assert.equal(written.gas_balance_base_units, "3000000000000000000");
      assert.ok(said.some((l) => /live_broadcast=1/.test(l)));
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
  it("with HIDDEN_EDGES_NATIVE_USD unset the armed start is refused (the USD floor has no price), and a negative net-after-gas live probe is refused", async () => {
    const dir = tempDir();
    try {
      const keyFile = writeKeyFile(dir);
      // (a) unset HIDDEN_EDGES_NATIVE_USD: before W68 round 5 the session opened and the USDC plan was refused
      // PROFIT_WEI_UNKNOWN; the per-chain USD floor (MORPHO_MIN_NET_PROFIT_USD) cannot be converted without a price, so
      // the armed start itself is now refused, before any plan or send
      const scanFix = armedScanFixture(dir, { headNumber: SAMPLE_HEAD, nowMs: NOW });
      const mockA = createMockEvm({ executor: EXECUTOR, onCall: withSampleOracle(v3Executor({ actual: 50_000_000n })) });
      const envA = { ...armedEnv("HIDDEN_EDGES", { keyFile, executor: EXECUTOR }), ...scanFix.env, HIDDEN_EDGES_MORPHO_ROUTES_JSON: JSON.stringify({ [MARKET]: morphoRoute() }) };
      const cfgA = buildConfig({ ...envA, HIDDEN_EDGES_LIVE_ARMED: "0" }, { stateDir: path.join(dir, "sA") });
      await assert.rejects(
        openHiddenEdgesLive({ env: envA, cfg: cfgA, armedConfig: S.resolveLiveArming(envA, hiddenEdgesLiveSpec(envA)).config, breaker: createCircuitBreaker({ stateDir: cfgA.stateDir, ...cfgA.breaker, now: () => NOW }), deps: { live: { fetchImpl: mockA.fetchImpl, lockDir: path.join(dir, "lA"), haltFiles: [] } }, now: () => NOW }),
        (err) => err.code === "CONFIG_INVALID" && /USD profit floor cannot be converted/.test(err.message),
      );
      assert.equal(mockA.state.relayLog.length, 0);

      // (b) live probe $0.05 (50000 raw USDC) is negative net-after-gas even with HIDDEN_EDGES_NATIVE_USD=3000
      const mockB = createMockEvm({ executor: EXECUTOR, headNumber: SAMPLE_HEAD, onCall: withSampleOracle(v3Executor({ actual: 50_000n })) });
      const envB = { ...envA, HIDDEN_EDGES_NATIVE_USD: "3000" };
      const cfgB = buildConfig({ ...envB, HIDDEN_EDGES_LIVE_ARMED: "0" }, { stateDir: path.join(dir, "sB") });
      const liveB = await openHiddenEdgesLive({ env: envB, cfg: cfgB, armedConfig: S.resolveLiveArming(envB, hiddenEdgesLiveSpec(envB)).config, breaker: createCircuitBreaker({ stateDir: cfgB.stateDir, ...cfgB.breaker, now: () => NOW }), deps: { live: { fetchImpl: mockB.fetchImpl, lockDir: path.join(dir, "lB"), haltFiles: [] } }, now: () => NOW });
      const docB = await runCycle({ cfg: cfgB, now: () => NOW, cycle: 1, sample: false, breaker: createCircuitBreaker({ stateDir: cfgB.stateDir, ...cfgB.breaker, now: () => NOW }), rpcFor: scanFix.rpcFor, lastAlerts: new Map(), say: () => {}, live: liveB });
      liveB.close();
      assert.equal(docB.liveExecution.broadcast, 0);
      assert.equal(docB.liveExecution.results[0].outcome, "UNPROFITABLE");
      assert.match(docB.liveExecution.results[0].reason, /^NET_BELOW_MIN/);
      assert.equal(mockB.state.relayLog.length, 0);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
  it("routes are parsed strictly", () => {
    assert.throws(() => loadHiddenEdgesRoutes({ HIDDEN_EDGES_EULER_ROUTES_JSON: "[1]" }), /ROUTES_INVALID/);
    assert.equal(loadHiddenEdgesRoutes({}).morpho.size, 0);
    void GWEI;
  });
});
