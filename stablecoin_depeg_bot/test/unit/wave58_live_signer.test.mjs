/**
 * Wave 58 PR-B8 (Lane B): stablecoin_depeg_bot armed wiring — redemption-gate-accepted Sky LitePSM / Curve / CLMM par
 * arbitrage through ApexAtomicFlashExecutorV3.executeBatchSteps / executeFlashSteps. Offline: every RPC / relay is the
 * in-memory mock in keepers_evm/test/unit/live_harness.mjs.
 */
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";

import * as S from "../../../keepers_evm/evm_live_signer.mjs";
import * as E from "../../../keepers_evm/executor_v3_encoder.mjs";
import { armedEnv, createMockEvm as createMockEvmAt, tempDir, relayAuthAddress, writeKeyFile } from "../../../keepers_evm/test/unit/live_harness.mjs";
import { scanBlockAt, stampScanBlock, twoSignerHosts } from "./two_provider_fixture.mjs";
import { buildDepegLivePlans, depegLiveSpec } from "../../depeg_live_plans.mjs";
import { buildConfig, main, openDepegLive, runCycle } from "../../depeg_runner.mjs";
import { createCircuitBreaker } from "../../rpc_safety.mjs";

const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const NOW = 1_800_000_000_000;
// W68 round 8 (R7-2b): the mock chain stamps its head from this file's fixed clock, not the wall clock
const createMockEvm = (o = {}) => createMockEvmAt({ now: () => NOW, ...o });
const EXECUTOR = A(0xe8e8);
const USDC = A(0x41);
const USDS = A(0x42);
const PSM = A(0x43);
// W69 review round 2: an armed start and every bound route need a token allowlist naming the route's tokens
const TOKEN_ALLOWLIST_JSON = JSON.stringify({ 1: [USDC, USDS] });
const capture = () => {
  const lines = [];
  return { stdout: { write: (s) => lines.push(s) }, text: () => lines.join("") };
};
const psmRoute = () => ({
  chainId: 1, path: "BATCH_STEPS", profitToken: USDC, profitTokenDecimals: 6, profitTokenPriceUsd: "1", minProfit: "250000",
  steps: [
    { kind: "psmSellGem", psm: PSM, gem: USDC, outToken: USDS, usr: "$EXECUTOR", amountIn: "100000000000" },
    { kind: "curveExchange", pool: A(0x44), i: 1, j: 0, tokenIn: USDS, tokenOut: USDC },
  ],
});
const mockExecutor = (actual) => ({ to, data }) => {
  if (to !== EXECUTOR) return null;
  if (data.slice(0, 10) !== E.V3_SELECTORS.executeBatchSteps) return { revert: E.encodeV3Error("Unauthorized()") };
  const minProfit = E.abiDecode([`${E.STEP_TUPLE}[]`, "address", "uint256"], `0x${data.slice(10)}`)[2];
  return minProfit > actual ? { revert: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [actual, minProfit]) } : { result: "0x" };
};

describe("stablecoin_depeg_bot armed refusals", () => {
  it("STABLE_DEPEG_LIVE_ARMED=1 without a key or with --sample exits 2 (LIVE_ARMED_REFUSED) before any network or disk I/O", async () => {
    const dir = tempDir();
    try {
      const c1 = capture();
      assert.equal(await main(["--once", "--state-dir", dir], { env: { STABLE_DEPEG_LIVE_ARMED: "1" }, loadDotenv: false, stdout: c1.stdout }), 2);
      assert.ok(c1.text().includes("LIVE_ARMED_REFUSED: armed preflight failed"));
      const keyFile = writeKeyFile(dir);
      const c2 = capture();
      assert.equal(await main(["--sample", "--state-dir", dir], { env: armedEnv("STABLE_DEPEG", { keyFile, executor: EXECUTOR }), loadDotenv: false, stdout: c2.stdout }), 2);
      assert.ok(c2.text().includes("never runs on offline sample fixtures"));
      assert.equal(fs.existsSync(path.join(dir, "keeper_status.json")), false);
      assert.equal(fs.existsSync(path.join(dir, "keeper_status.sample.json")), false);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
  it("non-Ethereum chains report their own gas asset to the supervisor", () => {
    const spec = depegLiveSpec({});
    assert.equal(spec.gasAsset(999), "HYPE");
    assert.equal(spec.gasAsset(1), "ETH");
  });
});

describe("depeg live plans", () => {
  it("only redemption-gate-accepted plans with an owner route reach the signer", () => {
    const routes = new Map([["d1", psmRoute()], ["d2", psmRoute()], ["d3", { ...psmRoute(), path: "MORPHO_PRELIQ" }]]);
    const { plans, skipped } = buildDepegLivePlans({
      plans: [{ opportunityId: "d1", routeKind: "PSM_DEX_ARB", netProfitUsdMicro: 3_000_000n }, { opportunityId: "d2" }, { opportunityId: "d3" }, { opportunityId: "d4" }],
      acceptedIds: new Set(["d1", "d3", "d4"]), routes, executorByChain: new Map([[1, EXECUTOR]]), nativeUsdMicro: 3_000_000_000n, tokenAllowlist: new Map([[1, new Set([USDC, USDS])]]),
    });
    assert.deepEqual(plans.map((p) => [p.id, p.source, p.data.slice(0, 10)]), [["stable_depeg:d1", "PSM_DEX_ARB", E.V3_SELECTORS.executeBatchSteps]]);
    assert.deepEqual(skipped.map((s) => s.reason.split(":")[0]), ["REDEMPTION_GATE_NOT_ACCEPTED", "ROUTE_INVALID", "NO_EXECUTION_ROUTE"]);
    const [steps, pt, mp] = E.abiDecode([`${E.STEP_TUPLE}[]`, "address", "uint256"], `0x${plans[0].data.slice(10)}`);
    assert.equal(steps[0][0], PSM);
    assert.equal(steps[0][4], 100_000_000_000n, "the first PSM leg spends a fixed amount (batch starts with no live amount)");
    assert.equal(steps[0][5], 36n);
    assert.equal(pt, USDC);
    assert.equal(mp, 250_000n);
  });
});

describe("runCycle armed end to end", () => {
  it("R-118: the routed atomic plan passes the atomic-route gate and is probed, signed and bundled from runCycle itself; unrouted plans keep the solvency gate", async () => {
    const dir = tempDir();
    const mock = createMockEvm({ executor: EXECUTOR, onCall: mockExecutor(30_000_000n) }); // $30 USDC -> $27 minProfit = 0.009 ETH > ~0.0053 ETH gas
    try {
      const keyFile = writeKeyFile(dir);
      const env = { ...armedEnv("STABLE_DEPEG", { keyFile, executor: EXECUTOR }), ...twoSignerHosts(1), STABLE_DEPEG_NATIVE_USD: "3000", STABLE_DEPEG_TOKEN_ALLOWLIST_JSON: TOKEN_ALLOWLIST_JSON, STABLE_DEPEG_EXECUTION_ROUTES_JSON: JSON.stringify({ "eth-usds-usdc-sky-litepsm": psmRoute() }) };
      const arming = S.resolveLiveArming(env, depegLiveSpec(env));
      const cfg = buildConfig({ ...env, STABLE_DEPEG_LIVE_ARMED: "0" }, { stateDir: dir });
      const breaker = createCircuitBreaker({ stateDir: dir, ...cfg.breaker, now: () => NOW });
      const live = await openDepegLive({ env, cfg, armedConfig: arming.config, breaker, deps: { live: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] } }, now: () => NOW });
      try {
        const doc = await runCycle({ cfg, now: () => NOW, cycle: 1, sample: true, breaker, say: () => {}, live: stampScanBlock(live, mock) });
        assert.equal(doc.liveArmed, true);
        assert.equal(doc.dryRunOnly, false);
        assert.equal(doc.gas_balance_base_units, "3000000000000000000");
        const evals = doc.nextgenRedemptionParArb.evaluations;
        const own = evals.find((e) => e.opportunityId === "eth-usds-usdc-sky-litepsm");
        assert.equal(own.gate, "ATOMIC_V3_ROUTE");
        assert.equal(own.accepted, true, JSON.stringify(own.reasons));
        const others = evals.filter((e) => e.opportunityId !== "eth-usds-usdc-sky-litepsm");
        assert.ok(others.length > 0 && others.every((e) => e.gate !== "ATOMIC_V3_ROUTE" && e.accepted === false), "unrouted plans keep the solvency gate");
        assert.ok(evals.every((e) => !(e.accepted && e.hardKnifeCatchBlocked)));
        assert.equal(doc.liveExecution.broadcast, 1, JSON.stringify(doc.liveExecution));
        assert.ok(doc.liveExecution.planSkips.every((s) => s.reason === "NO_EXECUTION_ROUTE"));
        const sent = S.parseSignedEip1559(mock.bundleTxs()[0]);
        assert.equal(sent.from, mock.signer.address);
        assert.equal(E.abiDecode([`${E.STEP_TUPLE}[]`, "address", "uint256"], `0x${sent.tx.data.slice(10)}`)[2], 27_000_000n);
        assert.ok(mock.state.relayLog.every((e) => e.signedBy === relayAuthAddress() && e.signedBy !== mock.signer.address));
      } finally {
        live.close();
      }
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
  it("unset STABLE_DEPEG_NATIVE_USD refuses the armed start, an unpriced profit token refuses PROFIT_WEI_UNKNOWN, and negative net-after-gas probe ($2 USDC) refuses before signing", async () => {
    const dir = tempDir();
    try {
      const keyFile = writeKeyFile(dir);
      const samplePlan = { opportunityId: "eth-usds-usdc-sky-litepsm", routeKind: "PSM_DEX_ARB", grossProfitUsdMicro: 50_000_000n, netProfitUsdMicro: 38_000_000n };

      // (a) unset STABLE_DEPEG_NATIVE_USD: the USD net-profit floor cannot be converted -> the armed start is refused
      //     (review P1-2); with it set, a profit token that has no USD price -> PROFIT_WEI_UNKNOWN
      const mockUnp = createMockEvm({ executor: EXECUTOR, onCall: mockExecutor(30_000_000n) });
      const envNoUsd = { ...armedEnv("STABLE_DEPEG", { keyFile, executor: EXECUTOR }), ...twoSignerHosts(1), STABLE_DEPEG_TOKEN_ALLOWLIST_JSON: TOKEN_ALLOWLIST_JSON, STABLE_DEPEG_EXECUTION_ROUTES_JSON: JSON.stringify({ "eth-usds-usdc-sky-litepsm": psmRoute() }) };
      const cfgUnp = buildConfig({ ...envNoUsd, STABLE_DEPEG_LIVE_ARMED: "0" }, { stateDir: path.join(dir, "sUnp") });
      await assert.rejects(
        openDepegLive({ env: envNoUsd, cfg: cfgUnp, armedConfig: S.resolveLiveArming(envNoUsd, depegLiveSpec(envNoUsd)).config, breaker: createCircuitBreaker({ stateDir: cfgUnp.stateDir, ...cfgUnp.breaker, now: () => NOW }), deps: { live: { fetchImpl: mockUnp.fetchImpl, lockDir: path.join(dir, "lNoUsd"), haltFiles: [] } }, now: () => NOW }),
        { code: "BAD_CONFIG" },
      );
      const envUnp = { ...envNoUsd, STABLE_DEPEG_NATIVE_USD: "3000", STABLE_DEPEG_EXECUTION_ROUTES_JSON: JSON.stringify({ "eth-usds-usdc-sky-litepsm": { ...psmRoute(), profitTokenPriceUsd: undefined } }) };
      const liveUnp = await openDepegLive({ env: envUnp, cfg: cfgUnp, armedConfig: S.resolveLiveArming(envUnp, depegLiveSpec(envUnp)).config, breaker: createCircuitBreaker({ stateDir: cfgUnp.stateDir, ...cfgUnp.breaker, now: () => NOW }), deps: { live: { fetchImpl: mockUnp.fetchImpl, lockDir: path.join(dir, "lUnp"), haltFiles: [] } }, now: () => NOW });
      const outUnp = await liveUnp.execute({ plans: [{ ...samplePlan, ...scanBlockAt(mockUnp) }], acceptedIds: new Set(["eth-usds-usdc-sky-litepsm"]) });
      liveUnp.close();
      assert.equal(outUnp.broadcast, 0);
      assert.match(outUnp.results[0].reason, /^PROFIT_WEI_UNKNOWN/);
      assert.equal(mockUnp.state.relayLog.length, 0);

      // (b) $2 USDC live probe ($1.80 minProfit = 0.0006 ETH < ~0.0038 ETH base gas) -> UNPROFITABLE
      const mockNeg = createMockEvm({ executor: EXECUTOR, onCall: mockExecutor(2_000_000n) });
      const envNeg = { ...envNoUsd, STABLE_DEPEG_NATIVE_USD: "3000" };
      const cfgNeg = buildConfig({ ...envNeg, STABLE_DEPEG_LIVE_ARMED: "0" }, { stateDir: path.join(dir, "sNeg") });
      const liveNeg = await openDepegLive({ env: envNeg, cfg: cfgNeg, armedConfig: S.resolveLiveArming(envNeg, depegLiveSpec(envNeg)).config, breaker: createCircuitBreaker({ stateDir: cfgNeg.stateDir, ...cfgNeg.breaker, now: () => NOW }), deps: { live: { fetchImpl: mockNeg.fetchImpl, lockDir: path.join(dir, "lNeg"), haltFiles: [] } }, now: () => NOW });
      const outNeg = await liveNeg.execute({ plans: [{ ...samplePlan, ...scanBlockAt(mockNeg) }], acceptedIds: new Set(["eth-usds-usdc-sky-litepsm"]) });
      liveNeg.close();
      assert.equal(outNeg.broadcast, 0);
      assert.equal(outNeg.results[0].outcome, "UNPROFITABLE");
      assert.match(outNeg.results[0].reason, /^NET_BELOW_MIN/);
      assert.equal(mockNeg.state.relayLog.length, 0);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});
