/**
 * Wave 58 PR-B8 (Lane B): oracle_rebase_bot armed wiring — gate-accepted rebase / Pendle / oracle-lag plans through
 * ApexAtomicFlashExecutorV3.executeFlashSteps / executeBatchSteps. Offline: every RPC / relay is the in-memory mock in
 * keepers_evm/test/unit/live_harness.mjs.
 */
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";

import * as S from "../../../keepers_evm/evm_live_signer.mjs";
import * as E from "../../../keepers_evm/executor_v3_encoder.mjs";
import { armedEnv, createMockEvm as createMockEvmAt, tempDir, relayAuthAddress, writeKeyFile } from "../../../keepers_evm/test/unit/live_harness.mjs";
import { buildOracleRebaseLivePlans, loadOracleRebaseRoutes, oracleRebaseLiveSpec } from "../../oracle_rebase_live_plans.mjs";
import { buildConfig, main, openOracleRebaseLive, runCycle } from "../../oracle_rebase_runner.mjs";
import { createCircuitBreaker } from "../../rpc_safety.mjs";

const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const NOW = 1_800_000_000_000;
// W68 round 8 (R7-2b): the mock chain stamps its head from this file's fixed clock, not the wall clock
const createMockEvm = (o = {}) => createMockEvmAt({ now: () => NOW, ...o });
const EXECUTOR = A(0xe7e7);
const WSTETH = A(0x31);
const WETH = E.WRAPPED_NATIVE_BY_CHAIN[1]; // canonical WETH: 1:1 with ETH wei even without ORACLE_REBASE_NATIVE_USD
const capture = () => {
  let text = "";
  return { stdout: { write: (s) => { text += s; } }, text: () => text };
};
const rebaseRoute = () => ({
  chainId: 1, path: "FLASH_STEPS", profitToken: WETH, minProfit: "1000000000000000", flashUsdMicroToRaw: "1000000000000",
  flash: { kind: "BALANCER", provider: A(0xba), loanToken: WETH, amount: "FROM_PLAN" },
  steps: [
    { kind: "uniV3ExactInputSingle", router: A(0x33), tokenIn: WETH, tokenOut: WSTETH, fee: 100, recipient: "$EXECUTOR" },
    { kind: "erc4626Redeem", vault: WSTETH, asset: WETH, receiver: "$EXECUTOR", owner: "$EXECUTOR" },
  ],
});
const mockExecutor = (actual) => ({ to, data }) => {
  if (to !== EXECUTOR) return null;
  if (data.slice(0, 10) !== E.V3_SELECTORS.executeFlashSteps) return { revert: E.encodeV3Error("Unauthorized()") };
  const minProfit = E.abiDecode(["uint8", "address", "address", "uint256", `${E.STEP_TUPLE}[]`, "address", "uint256"], `0x${data.slice(10)}`)[6];
  return minProfit > actual ? { revert: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [actual, minProfit]) } : { result: "0x" };
};

describe("oracle_rebase_bot armed refusals", () => {
  it("ORACLE_REBASE_LIVE_ARMED=1 without a key or with --offline-sample exits 2 (LIVE_ARMED_REFUSED); malformed values still refused", async () => {
    const dir = tempDir();
    try {
      const stateDir = path.join(dir, "state");
      const c1 = capture();
      assert.equal(await main(["--once"], { env: { ORACLE_REBASE_LIVE_ARMED: "1", ORACLE_REBASE_STATE_DIR: stateDir }, loadDotenv: false, stdout: c1.stdout }), 2);
      assert.match(c1.text(), /LIVE_ARMED_REFUSED: armed preflight failed/);
      const keyFile = writeKeyFile(dir);
      const c2 = capture();
      assert.equal(await main(["--once", "--offline-sample"], { env: { ...armedEnv("ORACLE_REBASE", { keyFile, executor: EXECUTOR }), ORACLE_REBASE_STATE_DIR: stateDir }, loadDotenv: false, stdout: c2.stdout }), 2);
      assert.match(c2.text(), /LIVE_ARMED_REFUSED: ORACLE_REBASE_LIVE_ARMED=1 never runs on offline sample fixtures/);
      const c3 = capture();
      assert.equal(await main(["--once"], { env: { ORACLE_REBASE_LIVE_ARMED: "true", ORACLE_REBASE_STATE_DIR: stateDir }, loadDotenv: false, stdout: c3.stdout }), 2);
      assert.match(c3.text(), /LIVE_ARMED_REFUSED/);
      assert.equal(fs.existsSync(stateDir), false);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});

describe("oracle_rebase live plans", () => {
  it("binds gate-accepted entries with an owner route (FROM_PLAN flash size x scale); skips unrouted / wrong-path; binds nothing it was not handed", () => {
    const routes = loadOracleRebaseRoutes({ ORACLE_REBASE_EXECUTION_ROUTES_JSON: JSON.stringify({ r1: rebaseRoute(), r2: rebaseRoute(), r3: { ...rebaseRoute(), path: "UNIV4_UNLOCK" } }) });
    // r2 has a route but is NOT among the gate's accepted entries: only entries are ever bound
    const entry = (plan) => ({ scanner: "rebase_arb", chainId: 1, plan, profitCap: null });
    const accepted = [
      entry({ opportunityId: "r1", optimalFlashLoanUsdMicro: 250_000_000n, netProfitUsdMicro: 15_000_000n }),
      entry({ opportunityId: "r3", optimalFlashLoanUsdMicro: 1n }),
      entry({ opportunityId: "r4" }),
    ];
    const { plans, skipped } = buildOracleRebaseLivePlans({ accepted, routes, executorByChain: new Map([[1, EXECUTOR]]), nativeUsdMicro: 3_000_000_000n });
    assert.deepEqual(plans.map((p) => p.id), ["rebase_arb:r1"]);
    assert.deepEqual(skipped.map((s) => s.reason.split(":")[0]), ["ROUTE_INVALID", "NO_EXECUTION_ROUTE"]);
    assert.deepEqual(buildOracleRebaseLivePlans({ scans: [{ scanner: "rebase_arb", plans: accepted.map((e) => e.plan) }], acceptedIds: new Set(["r1"]), routes, executorByChain: new Map([[1, EXECUTOR]]) }),
      { plans: [], skipped: [] }, "the old id-set call shape binds nothing");
    const args = E.abiDecode(["uint8", "address", "address", "uint256", `${E.STEP_TUPLE}[]`, "address", "uint256"], `0x${plans[0].data.slice(10)}`);
    assert.equal(args[0], 1n, "FLASH_BALANCER = 1");
    assert.equal(args[3], 250_000_000n * 1_000_000_000_000n, "flash amount = scanner size x route scale");
    assert.equal(args[4][1][5], 4n, "ERC-4626 redeem live shares at byte 4");
    assert.equal(plans[0].expectedProfitWei, 5n * 10n ** 15n);
  });
});

describe("runCycle armed end to end", () => {
  it("accepted sample plan with a route -> probe -> signed bundle; status armed with gas telemetry; unrouted plans never signed", async () => {
    const dir = tempDir();
    const mock = createMockEvm({ executor: EXECUTOR, onCall: mockExecutor(20_000_000_000_000_000n) }); // 0.02 WETH -> 0.018 ETH minProfit > ~0.0053 ETH gas
    try {
      const stateDir = path.join(dir, "state", "oracle_rebase_bot");
      const keyFile = writeKeyFile(dir);
      const env = { ...armedEnv("ORACLE_REBASE", { keyFile, executor: EXECUTOR }), ORACLE_REBASE_EXECUTION_ROUTES_JSON: JSON.stringify({ "rebase-eth-wsteth-daily-01": rebaseRoute() }) };
      const arming = S.resolveLiveArming(env, oracleRebaseLiveSpec(env));
      const cfg = buildConfig({ ...env, ORACLE_REBASE_LIVE_ARMED: "0" }, { stateDir });
      const breaker = createCircuitBreaker({ stateDir, ...cfg.breaker, now: () => NOW });
      const live = await openOracleRebaseLive({ env, cfg, armedConfig: arming.config, breaker, deps: { live: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] } }, now: () => NOW });
      const doc = await runCycle({ cfg, now: () => NOW, cycle: 1, sample: true, breaker, rpcFor: () => null, lastAlerts: new Map(), rateHistory: new Map(), say: () => {}, live });
      live.close();
      assert.equal(doc.armed, true);
      assert.equal(doc.broadcastCapable, true);
      assert.equal(doc.gas_balance_base_units, "3000000000000000000");
      // W62 B16 (B6): --sample fixtures never reach the O3 on-chain evidence log.
      assert.equal(doc.o3OnchainLog, undefined);
      assert.equal(fs.existsSync(path.join(stateDir, "o3_onchain_oracle_age.jsonl")), false);
      assert.equal(doc.liveExecution.broadcast, 1, JSON.stringify(doc.liveExecution));
      // only gate-accepted entries reach the binder now; the accepted ones without a route are reported here
      assert.ok(doc.liveExecution.planSkips.length >= 2 && doc.liveExecution.planSkips.every((s) => s.reason === "NO_EXECUTION_ROUTE"));
      const sent = S.parseSignedEip1559(mock.bundleTxs()[0]);
      assert.equal(sent.from, mock.signer.address);
      assert.equal(sent.tx.data.slice(0, 10), E.V3_SELECTORS.executeFlashSteps);
      assert.equal(E.abiDecode(["uint8", "address", "address", "uint256", `${E.STEP_TUPLE}[]`, "address", "uint256"], `0x${sent.tx.data.slice(10)}`)[6], 18_000_000_000_000_000n);
      assert.ok(mock.state.relayLog.every((e) => e.signedBy === relayAuthAddress() && e.signedBy !== mock.signer.address));
      assert.equal(JSON.parse(fs.readFileSync(path.join(stateDir, "keeper_status.json"), "utf8")).liveSigner.armed, true);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
  it("negative net-after-gas WETH probe (0.004 -> 0.0036 ETH < gas) and unpriced non-native profitToken refuse before signing", async () => {
    const dir = tempDir();
    try {
      const keyFile = writeKeyFile(dir);
      // (a) 0.004 WETH actual -> 0.0036 ETH minProfit < ~0.0038 ETH base gas -> UNPROFITABLE
      const mockNeg = createMockEvm({ executor: EXECUTOR, onCall: mockExecutor(4_000_000_000_000_000n) });
      const envNeg = { ...armedEnv("ORACLE_REBASE", { keyFile, executor: EXECUTOR }), ORACLE_REBASE_EXECUTION_ROUTES_JSON: JSON.stringify({ "rebase-eth-wsteth-daily-01": rebaseRoute() }) };
      const cfgNeg = buildConfig({ ...envNeg, ORACLE_REBASE_LIVE_ARMED: "0" }, { stateDir: path.join(dir, "sNeg") });
      const brkNeg = createCircuitBreaker({ stateDir: cfgNeg.stateDir, ...cfgNeg.breaker, now: () => NOW });
      const liveNeg = await openOracleRebaseLive({ env: envNeg, cfg: cfgNeg, armedConfig: S.resolveLiveArming(envNeg, oracleRebaseLiveSpec(envNeg)).config, breaker: brkNeg, deps: { live: { fetchImpl: mockNeg.fetchImpl, lockDir: path.join(dir, "lNeg"), haltFiles: [] } }, now: () => NOW });
      const docNeg = await runCycle({ cfg: cfgNeg, now: () => NOW, cycle: 1, sample: true, breaker: brkNeg, rpcFor: () => null, lastAlerts: new Map(), rateHistory: new Map(), say: () => {}, live: liveNeg });
      liveNeg.close();
      assert.equal(docNeg.liveExecution.broadcast, 0);
      assert.equal(docNeg.liveExecution.results[0].outcome, "UNPROFITABLE");
      assert.match(docNeg.liveExecution.results[0].reason, /^NET_BELOW_MIN/);
      assert.equal(mockNeg.state.relayLog.length, 0);

      // (b) non-native profitToken without ORACLE_REBASE_NATIVE_USD -> PROFIT_WEI_UNKNOWN. W68: the route must stay flat
      // (loanToken = first tokenIn = final tokenOut = profitToken) or the mandatory KEEPERS-B-7 lint refuses it first.
      const mockUnp = createMockEvm({ executor: EXECUTOR, onCall: mockExecutor(50_000_000n) });
      const rr = rebaseRoute();
      const nonNative = {
        ...rr, profitToken: A(0x39), profitTokenDecimals: 6, profitTokenPriceUsd: "1", minProfit: "1000000",
        flash: { ...rr.flash, loanToken: A(0x39) }, steps: [{ ...rr.steps[0], tokenIn: A(0x39) }, { ...rr.steps[1], asset: A(0x39) }],
      };
      const envUnp = { ...armedEnv("ORACLE_REBASE", { keyFile, executor: EXECUTOR }), ORACLE_REBASE_EXECUTION_ROUTES_JSON: JSON.stringify({ "rebase-eth-wsteth-daily-01": nonNative }) };
      const cfgUnp = buildConfig({ ...envUnp, ORACLE_REBASE_LIVE_ARMED: "0" }, { stateDir: path.join(dir, "sUnp") });
      const brkUnp = createCircuitBreaker({ stateDir: cfgUnp.stateDir, ...cfgUnp.breaker, now: () => NOW });
      const liveUnp = await openOracleRebaseLive({ env: envUnp, cfg: cfgUnp, armedConfig: S.resolveLiveArming(envUnp, oracleRebaseLiveSpec(envUnp)).config, breaker: brkUnp, deps: { live: { fetchImpl: mockUnp.fetchImpl, lockDir: path.join(dir, "lUnp"), haltFiles: [] } }, now: () => NOW });
      const docUnp = await runCycle({ cfg: cfgUnp, now: () => NOW, cycle: 1, sample: true, breaker: brkUnp, rpcFor: () => null, lastAlerts: new Map(), rateHistory: new Map(), say: () => {}, live: liveUnp });
      liveUnp.close();
      assert.equal(docUnp.liveExecution.broadcast, 0);
      assert.match(docUnp.liveExecution.results[0].reason, /^PROFIT_WEI_UNKNOWN/);
      assert.equal(mockUnp.state.relayLog.length, 0);

      // (c) W68 KEEPERS-B-7: a non-flat route (profitToken != loanToken) is refused by the lint before binding/signing
      const mockMix = createMockEvm({ executor: EXECUTOR, onCall: mockExecutor(50_000_000n) });
      const envMix = { ...armedEnv("ORACLE_REBASE", { keyFile, executor: EXECUTOR }), ORACLE_REBASE_EXECUTION_ROUTES_JSON: JSON.stringify({ "rebase-eth-wsteth-daily-01": { ...rr, profitToken: A(0x39) } }) };
      const cfgMix = buildConfig({ ...envMix, ORACLE_REBASE_LIVE_ARMED: "0" }, { stateDir: path.join(dir, "sMix") });
      const brkMix = createCircuitBreaker({ stateDir: cfgMix.stateDir, ...cfgMix.breaker, now: () => NOW });
      const liveMix = await openOracleRebaseLive({ env: envMix, cfg: cfgMix, armedConfig: S.resolveLiveArming(envMix, oracleRebaseLiveSpec(envMix)).config, breaker: brkMix, deps: { live: { fetchImpl: mockMix.fetchImpl, lockDir: path.join(dir, "lMix"), haltFiles: [] } }, now: () => NOW });
      const docMix = await runCycle({ cfg: cfgMix, now: () => NOW, cycle: 1, sample: true, breaker: brkMix, rpcFor: () => null, lastAlerts: new Map(), rateHistory: new Map(), say: () => {}, live: liveMix });
      liveMix.close();
      assert.equal(docMix.liveExecution.broadcast, 0);
      assert.equal(docMix.liveExecution.results.length, 0);
      assert.ok(docMix.liveExecution.planSkips.some((sk) => /^ROUTE_LINT_REFUSED: .*SETTLEMENT_LOAN_TOKEN_MISMATCH/.test(sk.reason)));
      assert.equal(mockMix.state.relayLog.length, 0);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});
