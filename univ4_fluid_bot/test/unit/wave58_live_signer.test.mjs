/**
 * Wave 58 PR-B8 (Lane B): univ4_fluid_bot armed wiring — UniV4 flash accounting through
 * ApexAtomicFlashExecutorV3.executeUniV4Unlock and Fluid legs through executeFlashSteps. Offline: every RPC / relay is
 * the in-memory mock in keepers_evm/test/unit/live_harness.mjs.
 */
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";

import * as S from "../../../keepers_evm/evm_live_signer.mjs";
import * as E from "../../../keepers_evm/executor_v3_encoder.mjs";
import { RPC_URL, RPC_URL_B, armedEnv as harnessArmedEnv, createMockEvm, tempDir, relayAuthAddress, writeKeyFile } from "../../../keepers_evm/test/unit/live_harness.mjs";
import { buildUniv4FluidLivePlans, univ4FluidLiveSpec, v4PoolKey } from "../../univ4_fluid_live_plans.mjs";
import { buildSampleOpportunities, loadRunnerConfig, main, openUniv4FluidLive, runScanOnce } from "../../univ4_fluid_runner.mjs";
import { createSafetyBreaker } from "../../rpc_safety.mjs";

const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const NOW = 1_800_000_000_000;
const EXECUTOR = A(0xe6e6);
const PM = A(0x4444);
const USDC = A(0x10);
const WETH = A(0x20);
// univ4Route() swaps through the hook A(0x80): the owner allow-lists it on chain 1 (an unlisted hook never reaches the signer)
const armedEnv = (prefix, opts) => ({
  ...harnessArmedEnv(prefix, opts),
  UNIV4_FLUID_LIVE_RPC_URLS_1: `${RPC_URL},${RPC_URL_B}`,
  UNIV4_FLUID_HOOK_ALLOWLIST_1: A(0x80),
});
// the two pools univ4Route() swaps: every V4 hop of a candidate names its pool, and the route must touch exactly those
const HOOKED_POOL = { currency0: USDC, currency1: WETH, fee: 8_388_608, tickSpacing: 60, hooks: A(0x80) };
const STATIC_POOL = { currency0: USDC, currency1: WETH, fee: 500, tickSpacing: 10, hooks: `0x${"0".repeat(40)}` };
const gatePools = [HOOKED_POOL, STATIC_POOL].map((k) => v4PoolKey(k)).map(({ id, hooks, fee }) => ({ id, hook: hooks, fee }));

const univ4Route = () => ({
  chainId: 1, path: "UNIV4_UNLOCK", poolManager: PM, profitToken: USDC, profitTokenDecimals: 6, profitTokenPriceUsd: "1", minProfit: "1000000",
  steps: [
    { kind: "v4Swap", poolManager: PM, currency0: USDC, currency1: WETH, fee: 8_388_608, tickSpacing: 60, hooks: A(0x80), zeroForOne: true, amountSpecified: "-1000000000" },
    { kind: "v4Swap", poolManager: PM, currency0: USDC, currency1: WETH, fee: 500, tickSpacing: 10, zeroForOne: false, amountSpecified: "-333333333333333333" },
    { kind: "v4Take", poolManager: PM, currency: USDC, to: "$EXECUTOR", amount: "6000000" },
  ],
});
const fluidRoute = () => ({
  chainId: 1, path: "FLASH_STEPS", profitToken: USDC, profitTokenDecimals: 6, profitTokenPriceUsd: "1", minProfit: "500000",
  flash: { kind: "MORPHO", provider: A(0xb0), loanToken: USDC, amount: "100000000000" },
  steps: [
    { kind: "fluidSwapIn", dex: A(0xf1), swap0to1: false, tokenIn: USDC, tokenOut: WETH, to: "$EXECUTOR" },
    { kind: "uniV3ExactInputSingle", router: A(0x33), tokenIn: WETH, tokenOut: USDC, fee: 500, recipient: "$EXECUTOR" },
  ],
});
const feedWithRoutes = () => {
  const feed = buildSampleOpportunities(NOW);
  feed.univ4Opportunities[0].execution = univ4Route();
  feed.univ4Opportunities[0].hops = feed.univ4Opportunities[0].hops.map((h, i) => ({ ...h, poolKey: i === 0 ? HOOKED_POOL : STATIC_POOL }));
  feed.fluidDexSpreads[0].execution = fluidRoute();
  feed.fluidDexSpreads[0].neighborVenue = "univ3"; // fluidRoute() sells on a V3 router: the candidate touches no V4 pool
  return feed;
};
const mockExecutor = ({ actual = 9_000_000n } = {}) => ({ to, data }) => {
  if (to !== EXECUTOR) return null;
  const sel = data.slice(0, 10);
  let minProfit;
  if (sel === E.V3_SELECTORS.executeUniV4Unlock) minProfit = E.abiDecode(["address", "bytes", "address", "uint256"], `0x${data.slice(10)}`)[3];
  else if (sel === E.V3_SELECTORS.executeFlashSteps) minProfit = E.abiDecode(["uint8", "address", "address", "uint256", `${E.STEP_TUPLE}[]`, "address", "uint256"], `0x${data.slice(10)}`)[6];
  else return { revert: E.encodeV3Error("Unauthorized()") };
  return minProfit > actual ? { revert: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [actual, minProfit]) } : { result: "0x" };
};

async function withExitCode(fn) {
  const prev = process.exitCode;
  try {
    return await fn();
  } finally {
    process.exitCode = prev;
  }
}

describe("univ4_fluid_bot armed refusals", () => {
  it("UNIV4_FLUID_LIVE_ARMED=1 without a key, or with --sample, returns exit 2 (LIVE_ARMED_REFUSED) before any I/O", async () => {
    const dir = tempDir();
    try {
      const r1 = await withExitCode(() => main(["--once", "--state-dir", dir], { UNIV4_FLUID_LIVE_ARMED: "1" }, {}));
      assert.equal(r1.exitCode, 2);
      assert.match(r1.error, /LIVE_ARMED_REFUSED: armed preflight failed: no operator key/);
      const keyFile = writeKeyFile(dir);
      const env = armedEnv("UNIV4_FLUID", { keyFile, executor: EXECUTOR });
      const r2 = await withExitCode(() => main(["--once", "--sample", "--state-dir", dir], env, {}));
      assert.equal(r2.exitCode, 2);
      assert.match(r2.error, /never runs on offline sample/);
      assert.equal(fs.existsSync(path.join(dir, "keeper_status.json")), false);
      const r3 = await withExitCode(() => main(["--once", "--state-dir", dir], { UNIV4_FLUID_LIVE_ARMED: "yes" }, {}));
      assert.equal(r3.exitCode, 2, "malformed values are still refused by enforceDisarmedMode");
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
  it("every univ4 / fluid path needs the V3 executor", () => {
    const env = { UNIV4_FLUID_LIVE_ARMED: "1", UNIV4_FLUID_PRIVATE_KEY_FILE: "/k", UNIV4_FLUID_LIVE_RPC_URLS_1: "https://rpc.example.invalid", UNIV4_FLUID_RELAYS_1: "fb=https://relay.example.invalid" };
    assert.ok(S.loadEvmLiveConfig(env, univ4FluidLiveSpec(env)).problems.some((p) => /APEX_EXECUTOR_V3_ADDRESS_1/.test(p)));
  });
});

describe("univ4 / fluid live plans", () => {
  it("binds route-carrying candidates to executeUniV4Unlock / executeFlashSteps; skips unsafe hooks, unrouted and OEV candidates", () => {
    const feedById = new Map([["u1", { execution: univ4Route() }], ["f1", { execution: fluidRoute() }], ["bad", { execution: { ...univ4Route(), path: "MORPHO_PRELIQ" } }]]);
    const pass = (v4Pools = []) => ({ hookSafetyPassed: true, v4Pools });
    const gateById = new Map([["u1", pass(gatePools)], ["f1", pass()], ["u2", { hookSafetyPassed: false }], ["nope", pass()], ["bad", pass(gatePools)]]);
    const { plans, skipped } = buildUniv4FluidLivePlans({
      candidates: [
        { opportunityId: "u1", rawNetProfitUsdMicros: 6_000_000n }, { opportunityId: "f1", rawNetProfitUsdMicros: 3_000_000n },
        { opportunityId: "u2" }, { opportunityId: "nope" }, { auctionId: "oev-1" }, { opportunityId: "bad" },
      ],
      feedById, gateById, routes: new Map(), executorByChain: new Map([[1, EXECUTOR]]), nativeUsdMicro: 3_000_000_000n,
      hookAllowlists: new Map([[1, new Set([A(0x80)])]]),
    });
    assert.deepEqual(plans.map((p) => [p.id, p.data.slice(0, 10)]), [["univ4_fluid:u1", E.V3_SELECTORS.executeUniV4Unlock], ["univ4_fluid:f1", E.V3_SELECTORS.executeFlashSteps]]);
    assert.deepEqual(skipped.map((s) => s.reason.split(":")[0]), ["HOOK_SAFETY_FAILED", "NO_EXECUTION_ROUTE", "ROUTE_INVALID"]);
    assert.equal(plans[0].expectedProfitWei, 2n * 10n ** 15n);
    const [pm, unlockData, pt, mp] = E.abiDecode(["address", "bytes", "address", "uint256"], `0x${plans[0].data.slice(10)}`);
    assert.equal(pm, PM);
    assert.equal(pt, USDC);
    assert.equal(mp, 1_000_000n);
    const steps = E.abiDecode([`${E.STEP_TUPLE}[]`], unlockData)[0];
    assert.equal(steps.length, 3);
    assert.equal(steps[0][6].slice(0, 10), S.functionSelector(E.VENUE_SIGNATURES.v4Swap));
    assert.equal(steps[2][2], USDC, "take measures the profit currency");
    const flash = E.abiDecode(["uint8", "address", "address", "uint256", `${E.STEP_TUPLE}[]`, "address", "uint256"], `0x${plans[1].data.slice(10)}`);
    assert.equal(flash[0], 0n, "FLASH_MORPHO = 0");
    assert.equal(flash[4][0][5], 36n, "Fluid swapIn live amountIn at byte 36");
  });
});

describe("runScanOnce / main armed end to end", () => {
  it("executable UniV4 candidate -> profit probe -> signed private bundle via the V3 executor; status carries gas telemetry", async () => {
    const dir = tempDir();
    const mock = createMockEvm({ executor: EXECUTOR, onCall: mockExecutor({ actual: 60_000_000n }), now: () => NOW }); // W68 round 8: the head is stamped on main()'s fixed clock
    try {
      const keyFile = writeKeyFile(dir);
      const env = { ...armedEnv("UNIV4_FLUID", { keyFile, executor: EXECUTOR }), UNIV4_FLUID_NATIVE_USD: "3000", UNIV4_FLUID_STATE_DIR: dir };
      const res = await withExitCode(() => main(["--once"], env, { inputs: feedWithRoutes(), now: () => NOW, live: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [path.join(dir, "GLOBAL_HALT")] } }));
      assert.equal(res.exitCode, 0, res.error);
      const status = JSON.parse(fs.readFileSync(path.join(dir, "keeper_status.json"), "utf8"));
      assert.equal(status.mode, "LIVE_ARMED_EOA_SIGNER"); // W69: the shared EVM mode values (keepers_evm/evm_status_mode.mjs)
      assert.equal(status.liveArmed, true);
      assert.equal(status.gas_balance_base_units, "3000000000000000000");
      assert.equal(typeof status.gasObservedAtMs, "number");
      assert.equal(status.liveExecution.broadcast, 1, JSON.stringify(status.liveExecution));
      assert.deepEqual(status.liveExecution.results.map((r) => r.outcome), ["BROADCAST", "DEFERRED"], "one transaction in flight per chain");
      const sent = S.parseSignedEip1559(mock.bundleTxs()[0]);
      assert.equal(sent.from, mock.signer.address);
      assert.equal(sent.tx.data.slice(0, 10), E.V3_SELECTORS.executeUniV4Unlock);
      assert.equal(E.abiDecode(["address", "bytes", "address", "uint256"], `0x${sent.tx.data.slice(10)}`)[3], 54_000_000n);
      assert.ok(mock.state.relayLog.length > 0 && mock.state.relayLog.every((e) => e.signedBy === relayAuthAddress() && e.signedBy !== mock.signer.address));
      const text = fs.readFileSync(path.join(dir, "keeper_status.json"), "utf8");
      assert.ok(!text.includes("SECRET_TOKEN_SHOULD_NEVER_LEAK"));
      assert.equal(fs.existsSync(S.signerLockPath(1, mock.signer.address, path.join(dir, "locks"))), false, "lock released after --once");
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
  it("a probe that reverts for another reason (TargetNotAllowed) is never signed", async () => {
    const dir = tempDir();
    const mock = createMockEvm({ executor: EXECUTOR, onCall: ({ to }) => (to === EXECUTOR ? { revert: E.encodeV3Error("TargetNotAllowed(address)", [PM]) } : null) });
    try {
      const keyFile = writeKeyFile(dir);
      const env = { ...armedEnv("UNIV4_FLUID", { keyFile, executor: EXECUTOR }), UNIV4_FLUID_NATIVE_USD: "3000" };
      const cfg = loadRunnerConfig({ ...env, UNIV4_FLUID_LIVE_ARMED: "0", UNIV4_FLUID_STATE_DIR: dir });
      const breaker = createSafetyBreaker({ statePath: cfg.breakerStatePath, haltPath: cfg.haltPath });
      const live = await openUniv4FluidLive({ env, cfg, armedConfig: S.resolveLiveArming(env, univ4FluidLiveSpec(env)).config, breaker, deps: { live: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] } } });
      const out = await runScanOnce({ env: { UNIV4_FLUID_LIVE_ARMED: "0" }, config: cfg, breaker, inputs: feedWithRoutes(), now: () => NOW, live });
      live.close();
      assert.deepEqual(out.status.liveExecution.results.map((r) => [r.outcome, r.reason]).slice(0, 2), [["SIMULATION_FAILED", `TargetNotAllowed(${PM})`], ["SIMULATION_FAILED", `TargetNotAllowed(${PM})`]]);
      assert.equal(mock.state.relayLog.length, 0);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
  it("unset UNIV4_FLUID_NATIVE_USD refuses the armed start, and negative net-after-gas live probe refuses before signing", async () => {
    const dir = tempDir();
    try {
      const keyFile = writeKeyFile(dir);
      // (a) unset UNIV4_FLUID_NATIVE_USD: the USD floors cannot be converted, so the live session never opens
      const mockA = createMockEvm({ executor: EXECUTOR, onCall: mockExecutor({ actual: 60_000_000n }) });
      const envA = { ...armedEnv("UNIV4_FLUID", { keyFile, executor: EXECUTOR }), UNIV4_FLUID_STATE_DIR: path.join(dir, "sA") };
      const cfgA = loadRunnerConfig({ ...envA, UNIV4_FLUID_LIVE_ARMED: "0" });
      const brkA = createSafetyBreaker({ statePath: cfgA.breakerStatePath, haltPath: cfgA.haltPath });
      await assert.rejects(
        openUniv4FluidLive({ env: envA, cfg: cfgA, armedConfig: S.resolveLiveArming(envA, univ4FluidLiveSpec(envA)).config, breaker: brkA, deps: { live: { fetchImpl: mockA.fetchImpl, lockDir: path.join(dir, "lA"), haltFiles: [] } } }),
        { code: "USD_FLOOR_UNCONVERTIBLE" },
      );
      assert.equal(mockA.state.relayLog.length, 0);

      // (b) live probe drops to $9 USDC ($8.10 minProfit = 0.0027 ETH < ~0.0038 ETH base gas) -> UNPROFITABLE
      const mockB = createMockEvm({ executor: EXECUTOR, onCall: mockExecutor({ actual: 9_000_000n }) });
      const envB = { ...armedEnv("UNIV4_FLUID", { keyFile, executor: EXECUTOR }), UNIV4_FLUID_NATIVE_USD: "3000", UNIV4_FLUID_STATE_DIR: path.join(dir, "sB") };
      const cfgB = loadRunnerConfig({ ...envB, UNIV4_FLUID_LIVE_ARMED: "0" });
      const brkB = createSafetyBreaker({ statePath: cfgB.breakerStatePath, haltPath: cfgB.haltPath });
      const liveB = await openUniv4FluidLive({ env: envB, cfg: cfgB, armedConfig: S.resolveLiveArming(envB, univ4FluidLiveSpec(envB)).config, breaker: brkB, deps: { live: { fetchImpl: mockB.fetchImpl, lockDir: path.join(dir, "lB"), haltFiles: [] } } });
      const outB = await runScanOnce({ env: { UNIV4_FLUID_LIVE_ARMED: "0" }, config: cfgB, breaker: brkB, inputs: feedWithRoutes(), now: () => NOW, live: liveB });
      liveB.close();
      assert.equal(outB.status.liveExecution.broadcast, 0);
      assert.equal(outB.status.liveExecution.results[0].outcome, "UNPROFITABLE");
      assert.match(outB.status.liveExecution.results[0].reason, /^NET_BELOW_MIN/);
      assert.equal(mockB.state.relayLog.length, 0);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
  it("custom UNIV4_FLUID_HALT_FILE outside stateDir blocks signing/broadcast at h1/h2 via fail-closed statSync", async () => {
    const dir = tempDir();
    const customHalt = path.join(dir, "external_ops", "CUSTOM_U4_HALT");
    const mock = createMockEvm({ executor: EXECUTOR, onCall: mockExecutor({ actual: 60_000_000n }) });
    try {
      const keyFile = writeKeyFile(dir);
      const env = { ...armedEnv("UNIV4_FLUID", { keyFile, executor: EXECUTOR }), UNIV4_FLUID_NATIVE_USD: "3000", UNIV4_FLUID_STATE_DIR: path.join(dir, "state"), UNIV4_FLUID_HALT_FILE: customHalt };
      const cfg = loadRunnerConfig({ ...env, UNIV4_FLUID_LIVE_ARMED: "0" });
      const breaker = createSafetyBreaker({ statePath: cfg.breakerStatePath, haltPath: cfg.haltPath });
      let statCalls = 0;
      let mode = "present_at_h2";
      const fsImpl = {
        ...fs,
        statSync: (f, ...rest) => {
          if (path.resolve(f) === path.resolve(customHalt)) {
            if (mode === "eacces") {
              const e = new Error("denied");
              e.code = "EACCES";
              throw e;
            }
            statCalls += 1;
            if (statCalls >= 3) return { isFile: () => true };
            const e = new Error("ENOENT");
            e.code = "ENOENT";
            throw e;
          }
          return fs.statSync(f, ...rest);
        },
      };
      // Exercise openUniv4FluidLive's real haltFiles assembly (do NOT override deps.live.haltFiles)
      const live = await openUniv4FluidLive({ env, cfg, armedConfig: S.resolveLiveArming(env, univ4FluidLiveSpec(env)).config, breaker, deps: { live: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), repoRoot: dir, fsImpl } } });
      try {
        const { binding } = E.bindV3Route(univ4Route(), { executor: EXECUTOR, nativeUsdMicro: 3_000_000_000n });
        const plan = { id: "u4-halt", chainId: 1, kind: "V3", to: EXECUTOR, data: binding.data, value: 0n, v3: binding, expectedProfitWei: null };
        const rH2 = await live.session.executeOne(plan);
        assert.equal(rH2.outcome, "HALTED");
        assert.match(rH2.reason, /HALT_FILE_PRESENT:external_ops\/CUSTOM_U4_HALT/);
        assert.ok(rH2.txHash, "halted at h2 after sign, before broadcast");
        assert.equal(mock.state.relayLog.length, 0);
        assert.equal(live.session.journal(1).record(), null);

        mode = "eacces";
        const rEacces = await live.session.executeOne(plan);
        assert.equal(rEacces.outcome, "HALTED");
        assert.match(rEacces.reason, /HALT_PROBE_ERROR:EACCES/);
        assert.equal(mock.state.relayLog.length, 0);
      } finally {
        live.close();
      }
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});
