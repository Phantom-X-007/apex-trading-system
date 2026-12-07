/**
 * W68 (Lane B) univ4_fluid_bot deep pass. Each test failed on feat/agent-desk 96513dae and passes with the fix:
 *   1. the hook-safety gate never saw a candidate's hooks (the scanner result drops `hops`), so a hooked pool reached the signer
 *   2. a route's own PoolManager.swap hook was never checked (v4Swap template, raw step, discovery route)
 *   3. (superseded by the fix round: see w68_review_fix_round.test.mjs, L2_L1_DATA_FEE_UNACCOUNTED)
 *   4. the bot's USD profit floors bounded the scanner model only, never the probed on-chain profit
 *   5. a dynamic-fee pool was priced and gated with the feed's fee instead of the live slot0 fee
 *   6. the failover RPC client was rebuilt every cycle, so a dead primary was retried on every scan
 *   7. multicall chunks, token decimals vs tick reads, and pinned-quote checks ran one round trip at a time
 * Offline: every RPC and relay is an in-memory mock; nothing is signed with a real key or sent.
 */
import { describe, it } from "node:test";
import { asQuorumRpc } from "./_quorum_rpc_fixture.mjs";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";

import * as S from "../../../keepers_evm/evm_live_signer.mjs";
import * as E from "../../../keepers_evm/executor_v3_encoder.mjs";
import { armedEnv, createMockEvm, tempDir, writeKeyFile } from "../../../keepers_evm/test/unit/live_harness.mjs";
import { discoverFluidOpportunities } from "../../fluid_live_discovery.mjs";
import { assertRouteV4Pools, buildUniv4FluidLivePlans, parseHookAllowlist, univ4FluidLiveSpec, v4PoolKey } from "../../univ4_fluid_live_plans.mjs";
import {
  bindDiscoveredFlashPlan, buildHookOevGateInputs, buildSampleOpportunities, hydrateUniV4OpportunitiesFromMulticall, loadRunnerConfig,
  openUniv4FluidLive, runScanOnce,
} from "../../univ4_fluid_runner.mjs";
import { MULTICALL3_ADDRESS, ZERO_ADDRESS, createSafetyBreaker, makeReadOnlyRpc, padAddress, padInt256, padUint256 } from "../../rpc_safety.mjs";

const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const NOW = 1_800_000_000_000;
const EXECUTOR = A(0xe6e6);
const PM = A(0x4444);
const USDC = A(0x10);
const WETH = A(0x20);
// beforeSwap | afterSwap | beforeSwapReturnsDelta | afterSwapReturnsDelta: a hook that can rewrite the swap delta
const DELTA_HOOK = `0x${"66".repeat(18)}00cc`;
const DISARMED = { UNIV4_FLUID_LIVE_ARMED: "0" };

const v4Route = (extra = {}, hooks = undefined) => ({
  chainId: 1, path: "UNIV4_UNLOCK", poolManager: PM, profitToken: USDC, profitTokenDecimals: 6, profitTokenPriceUsd: "1", minProfit: "1",
  steps: [
    { kind: "v4Swap", poolManager: PM, currency0: USDC, currency1: WETH, fee: 500, tickSpacing: 10, zeroForOne: true, amountSpecified: "-1000000000", ...(hooks ? { hooks } : {}) },
    { kind: "v4Take", poolManager: PM, currency: USDC, to: "$EXECUTOR", amount: "6000000" },
  ],
  ...extra,
});
const onlyUniv4 = (mutate = (o) => o) => {
  const feed = buildSampleOpportunities(NOW);
  return { univ4Opportunities: [mutate(feed.univ4Opportunities[0])], fluidDexSpreads: [], fluidVaultLiquidations: [], oevAuctions: [] };
};
// v4Route() swaps one pool: a candidate's V4 hops name that pool, so the gates and the route see the same thing
const routePool = (hooks = ZERO_ADDRESS) => ({ currency0: USDC, currency1: WETH, fee: 500, tickSpacing: 10, hooks });
const gatePool = (hooks = ZERO_ADDRESS) => {
  const key = v4PoolKey(routePool(hooks));
  return { id: key.id, hook: key.hooks, fee: key.fee };
};
const onPool = (o, hooks = ZERO_ADDRESS) => ({
  ...o, hops: o.hops.map(({ poolKeyFee, beforeSwapFeePpm, ...h }) => ({ ...h, baseLpFeePpm: 500n, poolKey: routePool(hooks) })),
});
const planOnlyLive = (hookAllowlists = new Map()) => ({
  statusFields: () => ({}),
  async execute({ candidates, feedById, gateById }) {
    const built = buildUniv4FluidLivePlans({ candidates, feedById, gateById, routes: new Map(), executorByChain: new Map([[1, EXECUTOR]]), nativeUsdMicro: 3_000_000_000n, hookAllowlists });
    return { planned: built.plans.length, broadcast: 0, results: [], planIds: built.plans.map((p) => p.id), planSkips: built.skipped };
  },
});

describe("hook safety on the live path", () => {
  it("a hooked opportunity fails the gate and never becomes a plan; the feed cannot vouch for its own hook", async () => {
    const dir = tempDir();
    try {
      const cfg = loadRunnerConfig({ ...DISARMED, UNIV4_FLUID_STATE_DIR: dir });
      for (const selfVouch of [false, true]) {
        // the second pass also claims `hookVerified` and hands in its own "no hook" flags
        const hop = (h) => ({ ...h, hookAddress: DELTA_HOOK, ...(selfVouch ? { hookFlags: { hasHook: false } } : {}) });
        const inputs = onlyUniv4((o) => ({ ...o, hookVerified: selfVouch, execution: v4Route(), hops: o.hops.map(hop) }));
        const out = await runScanOnce({ env: DISARMED, config: cfg, inputs, now: () => NOW, live: planOnlyLive() });
        const gate = out.status.nextgenHookOevGate.evaluations[0];
        assert.equal(gate.hookSafetyPassed, false, "the gate must see the opportunity's hooks");
        assert.ok(gate.reasons.includes("UNVERIFIED_UNIV4_HOOK_REFUSED"));
        assert.deepEqual(out.status.liveExecution.planIds, []);
        assert.deepEqual(out.status.liveExecution.planSkips.map((s) => s.reason), ["HOOK_SAFETY_FAILED"]);
      }
      // the owner's allow-list for that chain (any case, padded) is what verifies a hook
      const listed = loadRunnerConfig({ ...DISARMED, UNIV4_FLUID_STATE_DIR: dir, UNIV4_FLUID_HOOK_ALLOWLIST_1: ` ${DELTA_HOOK.toUpperCase().replace("0X", "0x")} ` });
      const inputs = onlyUniv4((o) => ({ ...onPool(o, DELTA_HOOK), execution: v4Route({}, DELTA_HOOK) }));
      const ok = await runScanOnce({ env: DISARMED, config: listed, inputs, now: () => NOW, live: planOnlyLive(listed.hookAllowlists) });
      assert.equal(ok.status.nextgenHookOevGate.evaluations[0].hookSafetyPassed, true);
      assert.equal(ok.status.liveExecution.planIds.length, 1);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("the route's own swap hook is refused unless allow-listed: v4Swap template, raw swap step, discovery route", () => {
    // the gates evaluated the pool the route swaps (hook `gateHook`); only the allow-list differs between the cases
    const build = (route, allowed, gateHook = ZERO_ADDRESS) => buildUniv4FluidLivePlans({
      candidates: [{ opportunityId: "u1", rawNetProfitUsdMicros: 6_000_000n }], feedById: new Map([["u1", { execution: route }]]),
      gateById: new Map([["u1", { hookSafetyPassed: true, v4Pools: [gatePool(gateHook)] }]]), routes: new Map(), executorByChain: new Map([[1, EXECUTOR]]),
      nativeUsdMicro: 3_000_000_000n, hookAllowlists: new Map(allowed ? [[1, allowed]] : []),
    });
    assert.match(build(v4Route({}, DELTA_HOOK), null, DELTA_HOOK).skipped[0].reason, /^HOOK_NOT_ALLOWLISTED/);
    assert.match(build(v4Route({}, DELTA_HOOK.toUpperCase().replace("0X", "0x")), null, DELTA_HOOK).skipped[0].reason, /^HOOK_NOT_ALLOWLISTED/);
    assert.equal(build(v4Route({}, DELTA_HOOK), parseHookAllowlist(DELTA_HOOK), DELTA_HOOK).plans.length, 1);
    assert.equal(build(v4Route()).plans.length, 1, "a hookless route needs no allow-list");
    assert.equal(build(v4Route({}, ZERO_ADDRESS)).plans.length, 1);

    const swapData = (hooks) => E.encodeFunctionCall(E.VENUE_SIGNATURES.v4Swap, [[USDC, WETH, 500n, 10n, hooks], [true, -1_000_000_000n, E.V4_MIN_SQRT_PRICE_LIMIT], "0x"]);
    const rawRoute = (hooks) => ({ steps: [{ kind: "raw", target: PM, tokenIn: ZERO_ADDRESS, tokenOut: ZERO_ADDRESS, callData: swapData(hooks) }] });
    const check = (hooks, hookAllowlist) => assertRouteV4Pools(rawRoute(hooks), { executor: EXECUTOR, hookAllowlist, gatePools: [gatePool(hooks)] });
    assert.throws(() => check(DELTA_HOOK), /UNIV4_FLUID_HOOK_ALLOWLIST/);
    assert.doesNotThrow(() => check(ZERO_ADDRESS));
    assert.doesNotThrow(() => check(DELTA_HOOK, new Set([DELTA_HOOK])));
    assert.throws(() => parseHookAllowlist("0x1234"), /invalid address/);
    assert.throws(() => parseHookAllowlist(ZERO_ADDRESS), /invalid address/);

    const lender = A(0xb0);
    const fluidDex = A(0xf1);
    const args = {
      executor: EXECUTOR, scan: { chainId: 1, baseFeePerGasWei: 2n }, config: { gasUnits: "50000" },
      chain: { maxGasLimit: 100_000n, maxFeeWei: 5n, maxTxCostWei: 500_000n }, nativeUsdMicro: 3_000_000_000n, rollingBudgetWei: 300_000n,
      candidate: { opportunityId: "fluid-spread:fixture", legs: [{ venue: "fluid" }] }, amounts: [78n, 100n],
      sized: { source: { kind: "MORPHO", provider: lender, token: USDC }, borrowAmount: 78n, grossProfitWei: 500_000n, priorityFeePerGasWei: 3n },
      route: {
        chainId: 1, path: "FLASH_STEPS", profitToken: USDC, minProfit: "1", profitTokenDecimals: 6, profitTokenPriceUsd: "1",
        flash: { amount: "FROM_PLAN", kind: "FROM_SOURCE", provider: "FROM_SOURCE", loanToken: USDC },
        steps: [
          { kind: "fluidSwapIn", dex: fluidDex, swap0to1: true, tokenIn: USDC, tokenOut: WETH, amountIn: "FROM_BORROW", amountOutMin: "FROM_LEG_0_OUT", to: "$EXECUTOR" },
          { kind: "v4Swap", poolManager: PM, currency0: USDC, currency1: WETH, fee: 500, tickSpacing: 10, zeroForOne: false, amountSpecified: "-5", hooks: DELTA_HOOK },
        ],
      },
    };
    assert.throws(() => bindDiscoveredFlashPlan(args), /UNIV4_FLUID_HOOK_ALLOWLIST/);
    // discovery quotes hookless PoolKeys only: even an allow-listed hooked swap is not one of the candidate's legs
    assert.throws(() => bindDiscoveredFlashPlan({ ...args, hookAllowlist: new Set([DELTA_HOOK]) }), { code: "ROUTE_POOL_MISMATCH" });
    const hookless = { ...args.route, steps: [args.route.steps[0], { ...args.route.steps[1], hooks: ZERO_ADDRESS }] };
    assert.throws(() => bindDiscoveredFlashPlan({ ...args, route: hookless }), { code: "ROUTE_POOL_MISMATCH" }, "a V4 swap the candidate has no leg for");
    const withLeg = { ...args.candidate, legs: [{ venue: "fluid" }, { venue: "univ4", id: gatePool().id, fee: 500n, zeroForOne: false, sqrtPriceLimitX96: E.V4_MAX_SQRT_PRICE_LIMIT }] };
    assert.equal(bindDiscoveredFlashPlan({ ...args, route: hookless, candidate: withLeg, amounts: [78n, 100n, 101n] }).kind, "V3");
  });

  it("a hydrated dynamic-fee pool is priced and gated with the live slot0 fee, never a lower feed fee", async () => {
    const poolId = `0x${"aa".repeat(32)}`;
    const hydrate = async (liveFeePpm, declaredPpm) => {
      const rpc = asQuorumRpc({ multicall3: async () => [
        { success: true, returnData: `0x${padUint256(1n << 96n)}${padUint256(0n)}${padUint256(0n)}${padUint256(liveFeePpm)}` },
        { success: true, returnData: `0x${padUint256(10n ** 24n)}` },
      ] }, { timestampS: BigInt(NOW / 1000), answerPoolManager: true });
      const opp = { opportunityId: "dyn", hops: [{ hopId: "v4", poolId, venue: "univ4", poolKey: { fee: 0x800000n }, hookAddress: DELTA_HOOK, beforeSwapFeePpm: declaredPpm }] };
      const res = await hydrateUniV4OpportunitiesFromMulticall({ rpc, stateViewAddress: A(0x3333), opportunities: [opp], nowMs: NOW, env: DISARMED });
      return res.opportunities[0];
    };
    const spiked = await hydrate(30_000n, 500n);
    assert.equal(spiked.hops[0].beforeSwapFeePpm, 30_000n, "live 3% fee replaces the feed's 0.05%");
    const gate = buildHookOevGateInputs(spiked, { evalNowMs: NOW, hookAllowlist: new Set([DELTA_HOOK]) });
    assert.equal(gate.hook.dynamicHookFeeBp, 300n, "the 50 bp ceiling is judged on the live fee");
    assert.equal((await hydrate(400n, 900n)).hops[0].beforeSwapFeePpm, 900n, "a higher declared (override) fee is kept");
  });
});

describe("costs and floors at the signer seam", () => {
  const mockExecutor = (actual) => ({ to, data }) => {
    if (to !== EXECUTOR) return null;
    const minProfit = E.abiDecode(["address", "bytes", "address", "uint256"], `0x${data.slice(10)}`)[3];
    return minProfit > actual ? { revert: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [actual, minProfit]) } : { result: "0x" };
  };
  /** One armed cycle on `chainId` with a single routed UniV4 candidate whose on-chain probe returns `probedUsdc`. */
  async function armedCycle({ chainId = 1, probedUsdc, route, env: extraEnv = {} }) {
    const dir = tempDir();
    const mock = createMockEvm({ chainId, executor: EXECUTOR, onCall: mockExecutor(probedUsdc), baseFeeWei: 10_000_000n });
    try {
      const env = { ...armedEnv("UNIV4_FLUID", { keyFile: writeKeyFile(dir), executor: EXECUTOR, chainId }), UNIV4_FLUID_NATIVE_USD: "3000", UNIV4_FLUID_STATE_DIR: path.join(dir, "state"), ...extraEnv };
      const cfg = loadRunnerConfig({ ...env, UNIV4_FLUID_LIVE_ARMED: "0" });
      const breaker = createSafetyBreaker({ statePath: cfg.breakerStatePath, haltPath: cfg.haltPath });
      const live = await openUniv4FluidLive({ env, cfg, armedConfig: S.resolveLiveArming(env, univ4FluidLiveSpec(env)).config, breaker, deps: { live: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] } } });
      try {
        const out = await runScanOnce({ env: DISARMED, config: cfg, breaker, inputs: onlyUniv4((o) => ({ ...onPool(o), execution: route })), now: () => NOW, live });
        return { exec: out.status.liveExecution, relayed: mock.state.relayLog.length };
      } finally {
        live.close();
      }
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  }

  it("the configured USD floor binds the probed on-chain profit, whatever minProfit the route carries", async () => {
    // route.minProfit is 1 raw unit; the probe returns $1.00, so the guaranteed $0.90 nets under the $1.50 floor
    const thin = await armedCycle({ probedUsdc: 1_000_000n, route: v4Route() });
    assert.equal(thin.exec.broadcast, 0, JSON.stringify(thin.exec));
    assert.match(thin.exec.results[0].reason, /^NET_BELOW_MIN/);
    assert.equal(thin.relayed, 0);
    // the floor is the operator's number: lowering all three lets the same plan through
    const lowered = await armedCycle({ probedUsdc: 1_000_000n, route: v4Route(), env: { UNIV4_MIN_PROFIT_USD: "0.10", FLUID_ARB_MIN_PROFIT_USD: "0.10", FLUID_LIQ_MIN_PROFIT_USD: "0.10" } });
    assert.equal(lowered.exec.broadcast, 1, JSON.stringify(lowered.exec));
    const healthy = await armedCycle({ probedUsdc: 30_000_000n, route: v4Route() });
    assert.equal(healthy.exec.broadcast, 1);
  });
});

describe("latency: fewer sequential round trips, same answers", () => {
  const sel = S.functionSelector;
  const words = (...w) => `0x${w.map((x) => (typeof x === "bigint" ? padInt256(x) : padAddress(x))).join("")}`;

  it("the failover client survives across cycles, so a dead primary is retried once, not on every scan", async () => {
    const dir = tempDir();
    const realFetch = globalThis.fetch;
    let deadHits = 0;
    globalThis.fetch = async (url, init) => {
      if (String(url).includes("dead.invalid")) {
        deadHits += 1;
        throw new Error("connect ECONNREFUSED");
      }
      const { id, method } = JSON.parse(init.body);
      // W68 round 3: the scan client is bound to its chain (default 1), so the healthy endpoint reports chain 1
      const result = method === "eth_chainId" ? "0x1" : { number: "0x10", timestamp: "0x6b49d200", baseFeePerGas: "0x1", gasLimit: "0x1" };
      return { status: 200, text: async () => JSON.stringify({ jsonrpc: "2.0", id, result }) };
    };
    try {
      const cfg = loadRunnerConfig({ ...DISARMED, UNIV4_FLUID_STATE_DIR: dir, UNIV4_FLUID_RPC_URLS: "https://dead.invalid,https://good.invalid" });
      const first = await runScanOnce({ env: DISARMED, config: cfg, inputs: onlyUniv4(), now: () => NOW });
      assert.equal(first.status.rpcError, null);
      assert.ok(deadHits > 0);
      const afterFirst = deadHits;
      const second = await runScanOnce({ env: DISARMED, config: cfg, inputs: onlyUniv4(), now: () => NOW });
      assert.equal(second.status.rpcHead.blockNumber, 16n);
      assert.equal(deadHits, afterFirst, "the second cycle goes straight to the healthy endpoint");
    } finally {
      globalThis.fetch = realFetch;
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("multicall3 sends its chunks concurrently and returns rows in call order", async () => {
    let inflight = 0;
    let peak = 0;
    const fetchImpl = async (_url, init) => {
      inflight += 1;
      peak = Math.max(peak, inflight);
      await new Promise((resolve) => setImmediate(resolve));
      inflight -= 1;
      const req = JSON.parse(init.body);
      const [calls] = E.abiDecode(["(address,bool,bytes)[]"], `0x${req.params[0].data.slice(10)}`);
      const result = E.abiEncode(["(bool,bytes)[]"], [calls.map(([, , callData]) => [true, `0x${callData.slice(10)}`])]);
      return { status: 200, text: async () => JSON.stringify({ jsonrpc: "2.0", id: req.id, result }) };
    };
    const rpc = makeReadOnlyRpc("https://rpc.invalid", { fetchImpl });
    const calls = Array.from({ length: 30 }, (_, i) => ({ target: MULTICALL3_ADDRESS, allowFailure: true, callData: `0x12345678${padUint256(BigInt(i))}` }));
    const rows = await rpc.multicall3(calls, { chunkSize: 12 });
    assert.deepEqual(rows.map((r) => BigInt(r.returnData)), calls.map((_, i) => BigInt(i)));
    assert.equal(peak, 3, "30 calls in chunks of 12 share one round trip");
    peak = 0;
    await rpc.multicall3(calls, { chunkSize: 12, concurrency: 1 });
    assert.equal(peak, 1, "concurrency 1 keeps the old strictly sequential behaviour");
  });

  it("discovery reads token decimals alongside the V4 tick bitmap, and pinned-quote checks run as one wave", async () => {
    const [resolver, view, manager, dexResolver, lender, vault, token0, token1, fluidDex] = Array.from({ length: 9 }, (_, i) => A(i + 1));
    const blockHash = `0x${"ab".repeat(32)}`;
    const q96 = 1n << 96n;
    let inflight = 0;
    const overlaps = new Set();
    const kindOf = (batch) => {
      const s = batch[0].callData.slice(0, 10);
      return s === sel("decimals()") ? "decimals" : s === sel("getTickBitmap(bytes32,int16)") ? "bitmap"
        : s === sel("estimateSwapIn(address,bool,uint256,uint256)") || (s === sel("getVaultLiquidation(address,uint256)") && batch.length <= 2) ? "verify" : "other";
    };
    const live = new Map();
    const makeProvider = (track) => ({
      async call(method) {
        if (method === "eth_chainId") return "0x1";
        return { number: "0x10", hash: blockHash, timestamp: `0x${(1_800_000_000n).toString(16)}`, baseFeePerGas: "0x1" };
      },
      async multicall3(batch) {
        const kind = kindOf(batch);
        if (track) {
          live.set(kind, (live.get(kind) ?? 0) + 1);
          inflight += 1;
          for (const [other, n] of live) if (n > 0 && (other !== kind || n > 1)) overlaps.add([kind, other].sort().join("+"));
        }
        await new Promise((resolve) => setImmediate(resolve));
        if (track) {
          inflight -= 1;
          live.set(kind, live.get(kind) - 1);
        }
        return batch.map(({ target, callData }) => {
          const s = callData.slice(0, 10);
          let data;
          if (s === sel("getVaultLiquidation(address,uint256)")) {
            const debt = BigInt(`0x${callData.slice(-64)}`) || 10_000n;
            data = words(vault, token0, token1, ZERO_ADDRESS, ZERO_ADDRESS, debt, debt * 2n, 0n, 0n, 0n);
          } else if (s === sel("getVaultState(address)")) data = words(2n, -15n, 3n, 3n, 10_000n, 50_000n, 0n, -40n, 0n, 0n, 0n, 0n, 0n);
          else if (s === sel("getVaultVariables2Raw(address)")) data = words(500n << 72n);
          else if (s === sel("getSlot0(bytes32)")) data = words(q96 + q96 / 1000n, 19n, 0n, 3000n);
          else if (s === sel("poolManager()")) data = words(manager);
          else if (s === sel("getLiquidity(bytes32)")) data = words(10n ** 15n);
          else if (s === sel("getTickBitmap(bytes32,int16)")) data = words(0n);
          else if (s === sel("getPoolReservesAdjusted(address)")) data = words(fluidDex, token0, token1, 1000n, 10n ** 27n, 10n ** 15n, 10n ** 15n, 10n ** 15n, 12n * 10n ** 14n, ...Array(22).fill(0n));
          else if (s === sel("estimateSwapIn(address,bool,uint256,uint256)")) data = words(BigInt(`0x${callData.slice(-128, -64)}`) * 2n);
          else if (s === sel("decimals()")) data = words(12n);
          else if (s === sel("balanceOf(address)")) data = words(500_000n);
          assert.ok(data, `unhandled ${target} ${s}`);
          return { success: true, returnData: data };
        });
      },
    });
    const rpc = asQuorumRpc((idx) => makeProvider(idx === 0));
    const discovery = {
      chainId: 1, vaultResolver: resolver, vaults: [vault], poolManager: manager, stateView: view,
      v4Pools: [{ currency0: token0, currency1: token1, fee: 3000, tickSpacing: 60, hooks: ZERO_ADDRESS }],
      dexReservesResolver: dexResolver, fluidPools: [fluidDex], flashSources: [{ kind: "MORPHO", provider: lender, token: token0 }],
      gasUnits: "21000", tokenWei: { [token0]: { numerator: "1000000000000", denominator: "1" } },
    };
    const nowMs = 1_800_000_001_000;
    const scan = await discoverFluidOpportunities({ rpc, config: discovery, nowMs });
    assert.equal(scan.liquidations.length, 1);
    assert.ok(scan.spreads.length > 0 && scan.failures.length === 0);
    assert.ok(overlaps.has("bitmap+decimals"), "decimals and tick bitmap share a round trip");
    assert.equal(inflight, 0);

    const dir = tempDir();
    try {
      const cfg = loadRunnerConfig({ ...DISARMED, UNIV4_FLUID_DISCOVERY_JSON: JSON.stringify(discovery), UNIV4_RPC_URLS: "http://127.0.0.1:8545" }, { stateDir: dir });
      const res = await runScanOnce({ config: cfg, env: DISARMED, rpc, now: () => nowMs, inputs: { fluidVaultLiquidations: [] } });
      assert.ok(res.status.discovery.top.length >= 2, JSON.stringify(res.status.discovery.failures));
      assert.ok(overlaps.has("verify+verify"), "the ranked rows are verified against the pinned block concurrently");
      const ids = res.status.discovery.top.map((r) => r.opportunityId);
      assert.deepEqual(ids, [...ids].sort((a, b) => {
        const [x, y] = [a, b].map((id) => res.status.discovery.top.find((r) => r.opportunityId === id));
        return x.netProfitWei > y.netProfitWei ? -1 : x.netProfitWei < y.netProfitWei ? 1 : a < b ? -1 : 1;
      }), "ranking order is unchanged: net profit first, then id");
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});
