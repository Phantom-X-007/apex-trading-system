/**
 * W68 fix round 3 (Lane B) on PR #733: the cross-vendor review of head 1f6656bf returned REQUEST_CHANGES with one P1
 * and three P2. Each `describe` below is one finding; every case fails on 1f6656bf and passes with the fix.
 *   P1   the 50 bp hook fee cap could be bypassed: a Fluid spread's V4 neighbour lost its fee fields, and a hop tied to
 *        its pool by a bytes32 id with no known fee was accepted by the route binding (fee === null)
 *   P2-a concurrent live.execute calls leaked one engine's USD floor into another's plan
 *   P2-b PositionManager.multicall(bytes[]), initializePool(PoolKey,uint160) and a 4-argument executeSigned were not
 *        refused at the route lint or on the bound plan
 *   P2-c a discovery `l1DataFeeWei` shifted sizing on chain 1; the scan RPC client was not bound to a chain id
 *   also the discovery reservation no longer narrows the signer's per-transaction cost cap to gasUnits x feeCapWei
 * Positive cases keep healthy routes alive: a refusal of everything would be a defect.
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
import * as P from "../../univ4_fluid_live_plans.mjs";
import * as R from "../../univ4_fluid_runner.mjs";
import * as RS from "../../rpc_safety.mjs";

const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const NOW = 1_800_000_000_000;
const ZERO = RS.ZERO_ADDRESS;
const EXECUTOR = A(0xe6e6);
const PM = A(0x4444);
const POSM = A(0x9054);
const USDC = A(0x10);
const WETH = A(0x20);
// beforeSwap | afterSwap | beforeSwapReturnsDelta | afterSwapReturnsDelta: a hook that can set a dynamic fee
const DELTA_HOOK = `0x${"66".repeat(18)}00cc`;
const UNLISTED_HOOK = `0x${"77".repeat(18)}00cc`;
const DYNAMIC = 0x800000;
const DISARMED = { UNIV4_FLUID_LIVE_ARMED: "0" };

const pk = (hooks = ZERO, extra = {}) => ({ currency0: USDC, currency1: WETH, fee: 500, tickSpacing: 10, hooks, ...extra });
const dynKey = pk(DELTA_HOOK, { fee: DYNAMIC, tickSpacing: 60 });
const sample = () => R.buildSampleOpportunities(NOW);
const feedOf = ({ univ4 = [], spreads = [], liqs = [] }) => ({ univ4Opportunities: univ4, fluidDexSpreads: spreads, fluidVaultLiquidations: liqs, oevAuctions: [] });
const flashRoute = (steps, extra = {}) => ({
  chainId: 1, path: "FLASH_STEPS", profitToken: USDC, profitTokenDecimals: 6, profitTokenPriceUsd: "1", minProfit: "1",
  flash: { kind: "MORPHO", provider: A(0xb0), loanToken: USDC, amount: "1000000000" }, steps, ...extra,
});
const fluidRoute = (extra = {}) => flashRoute([{ kind: "fluidSwapIn", dex: A(0xf1), swap0to1: true, tokenIn: USDC, tokenOut: WETH, to: "$EXECUTOR" }], extra);
const v4Route = (extra = {}, key = pk()) => ({
  chainId: 1, path: "UNIV4_UNLOCK", poolManager: PM, profitToken: USDC, profitTokenDecimals: 6, profitTokenPriceUsd: "1", minProfit: "1",
  steps: [
    { kind: "v4Swap", poolManager: PM, ...key, zeroForOne: true, amountSpecified: "-1000000000" },
    { kind: "v4Take", poolManager: PM, currency: USDC, to: "$EXECUTOR", amount: "6000000" },
  ],
  ...extra,
});
// the sample UniV4 opportunity with every hop on one stated pool
const univ4Opp = (key = pk(), extra = {}) => {
  const o = sample().univ4Opportunities[0];
  return { ...o, hops: o.hops.map(({ poolKeyFee, beforeSwapFeePpm, ...h }) => ({ ...h, baseLpFeePpm: 500n, poolKey: key })), ...extra };
};
// a Fluid spread whose neighbour is a V4 pool; the route swaps on Fluid, then on the neighbour
const spreadRow = (neighbor, key) => ({
  ...sample().fluidDexSpreads[0], chain: "ethereum", chainId: 1,
  fluidPriceWad: 3_000n * RS.WAD, neighborPriceWad: 3_120n * RS.WAD, neighborVenue: "univ4", ...neighbor,
  execution: {
    chainId: 1, path: "UNIV4_UNLOCK", poolManager: PM, profitToken: USDC, profitTokenDecimals: 6, profitTokenPriceUsd: "1", minProfit: "1",
    steps: [
      { kind: "fluidSwapIn", dex: A(0xf1), swap0to1: true, tokenIn: USDC, tokenOut: WETH, amountIn: "1000000000", to: "$EXECUTOR" },
      { kind: "v4Swap", poolManager: PM, ...key, zeroForOne: true, amountSpecified: "-1000000000" },
      { kind: "v4Take", poolManager: PM, currency: USDC, to: "$EXECUTOR", amount: "12000000" },
    ],
  },
});

const minProfitOf = (data) => {
  const sel = data.slice(0, 10);
  if (sel === E.V3_SELECTORS.executeUniV4Unlock) return E.abiDecode(["address", "bytes", "address", "uint256"], `0x${data.slice(10)}`)[3];
  if (sel === E.V3_SELECTORS.executeFlashSteps) return E.abiDecode(["uint8", "address", "address", "uint256", `${E.STEP_TUPLE}[]`, "address", "uint256"], `0x${data.slice(10)}`)[6];
  return null;
};
// the executor probe: reverts InsufficientProfit above `actual(sel)`, else succeeds
const mockExecutor = (actual) => ({ to, data }) => {
  if (to !== EXECUTOR) return null;
  const minProfit = minProfitOf(data);
  if (minProfit === null) return { revert: E.encodeV3Error("Unauthorized()") };
  const got = typeof actual === "function" ? actual(data.slice(0, 10)) : actual;
  return minProfit > got ? { revert: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [got, minProfit]) } : { result: "0x" };
};

/** Open an armed session against the in-memory chain and run `fn`. `wrapFetch` may observe or delay the signer's RPC. */
async function withArmed({ chainId = 1, probed = 30_000_000n, env: extraEnv = {}, baseFeeWei = 1_000_000n, wrapFetch = (f) => f }, fn) {
  const dir = tempDir();
  const mock = createMockEvm({ chainId, executor: EXECUTOR, onCall: mockExecutor(probed), baseFeeWei, estimateGas: 150_000n });
  try {
    const env = {
      ...armedEnv("UNIV4_FLUID", { keyFile: writeKeyFile(dir), executor: EXECUTOR, chainId }),
      UNIV4_FLUID_NATIVE_USD: "3000", UNIV4_FLUID_STATE_DIR: path.join(dir, "state"), ...extraEnv,
    };
    const cfg = R.loadRunnerConfig({ ...env, UNIV4_FLUID_LIVE_ARMED: "0" });
    const breaker = RS.createSafetyBreaker({ statePath: cfg.breakerStatePath, haltPath: cfg.haltPath });
    const live = await R.openUniv4FluidLive({
      env, cfg, armedConfig: S.resolveLiveArming(env, P.univ4FluidLiveSpec(env)).config, breaker,
      deps: { live: { fetchImpl: wrapFetch(mock.fetchImpl), lockDir: path.join(dir, "locks"), haltFiles: [] } },
    });
    try {
      return await fn({ live, cfg, breaker, mock, env });
    } finally {
      live.close();
    }
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

/** One armed scan cycle; what the gate said, what the signer was asked, what reached the relays. */
const armedCycle = (opts, inputs) => withArmed(opts, async ({ live, cfg, breaker, mock }) => {
  const out = await R.runScanOnce({ env: DISARMED, config: cfg, breaker, inputs, now: () => NOW, live });
  const exec = out.status.liveExecution;
  return {
    exec, gate: out.status.nextgenHookOevGate.evaluations, relayed: mock.state.relayLog.length,
    attempted: live.session.statusFields().liveSigner.stats.attempted,
    skips: (exec.planSkips ?? []).map((s) => s.reason.split(":")[0]),
  };
});

// ---------------------------------------------------------------------------------------------------------------
describe("P1: every V4 hop is held to a known fee; the 50 bp cap cannot be bypassed", () => {
  it("a Fluid spread's V4 neighbour keeps its fee fields (neighborFeePpm, beforeSwapFee*, key fee)", () => {
    const hops = P.candidateV4Hops({ fluidPoolId: "f", neighborVenue: "univ4", neighborPoolKey: { ...dynKey, beforeSwapFeePpm: 20_000n },
      neighborFeePpm: 20_000n, beforeSwapFeePpm: 7n, neighborBeforeSwapFeeBps: 3n });
    assert.equal(hops.length, 1);
    assert.deepEqual([hops[0].neighborFeePpm, hops[0].beforeSwapFeePpm, hops[0].neighborBeforeSwapFeeBps], [20_000n, 7n, 3n]);
    assert.equal(P.hopHookFeePpm(hops[0]), 20_000n, "the highest fee stated anywhere, the PoolKey's included");
    assert.equal(P.hopCapFeePpm(hops[0], P.hopV4Pool(hops[0])), 20_000n);
  });

  it("reviewer case 1A: a spread on an allow-listed dynamic hook at 200 bp fails the gate; nothing reaches the signer", async () => {
    const row = spreadRow({ neighborFeePpm: 20_000n, beforeSwapFeePpm: 20_000n, neighborPoolKey: { ...dynKey, beforeSwapFeePpm: 20_000n } }, dynKey);
    const res = await armedCycle({ env: { UNIV4_FLUID_HOOK_ALLOWLIST_1: DELTA_HOOK } }, feedOf({ spreads: [row] }));
    assert.equal(res.gate[0].hookSafetyPassed, false);
    assert.ok(res.gate[0].reasons.includes("UNIV4_HOOK_SLIPPAGE_EXCEEDS_50BP_CAP"), res.gate[0].reasons.join());
    assert.deepEqual([res.exec.broadcast, res.relayed, res.attempted, res.skips], [0, 0, 0, ["HOOK_SAFETY_FAILED"]]);
    // the fee stated only as neighborFeePpm (the number the scanner priced) is enough to refuse it
    const onlyPriced = spreadRow({ neighborFeePpm: 20_000n, neighborPoolKey: dynKey }, dynKey);
    const res2 = await armedCycle({ env: { UNIV4_FLUID_HOOK_ALLOWLIST_1: DELTA_HOOK } }, feedOf({ spreads: [onlyPriced] }));
    assert.deepEqual([res2.gate[0].hookSafetyPassed, res2.exec.broadcast, res2.attempted], [false, 0, 0]);
  });

  it("a dynamic-fee neighbour that states no fee number is refused (DYNAMIC_FEE_UNRESOLVED)", () => {
    const row = { fluidPoolId: "f", neighborVenue: "univ4", neighborPoolKey: dynKey };
    const gate = R.buildHookOevGateInputs(row, { evalNowMs: NOW, hookAllowlist: new Set([DELTA_HOOK]) });
    assert.deepEqual([gate.hookProblem, gate.hook.dynamicHookFeeBp], ["DYNAMIC_FEE_UNRESOLVED", 10_000n]);
    assert.throws(() => P.hopCapFeePpm({}, { fee: BigInt(DYNAMIC) }), { code: "DYNAMIC_FEE_UNRESOLVED" });
    assert.throws(() => P.hopCapFeePpm({ neighborFeePpm: 1_000_000n }, { fee: 500n }), { code: "HOOK_FEE_INVALID_OR_POOL_PAUSED" });
  });

  it("reviewer case 1B: hops tied only by a bytes32 pool id, with no known fee, fail the gate; nothing reaches the signer", async () => {
    const base = sample().univ4Opportunities[0];
    const opp = {
      ...base, chain: "ethereum", chainId: 1,
      hops: [
        { hopId: "h0", poolId: P.v4PoolKey(dynKey).id, venue: "univ4", tokenIn: "USDC", tokenOut: "WETH", spotPriceWad: (RS.WAD * 1000n) / 3_000_000n,
          poolLiquidityInWad: 5_000_000n * RS.WAD, baseLpFeePpm: 20_000n, hookAddress: DELTA_HOOK },
        { hopId: "h1", poolId: P.v4PoolKey(pk()).id, venue: "univ4", tokenIn: "WETH", tokenOut: "USDC", spotPriceWad: 3_120n * RS.WAD,
          poolLiquidityInWad: 5_000n * RS.WAD, baseLpFeePpm: 500n, hookAddress: ZERO },
      ],
      execution: v4Route({ steps: [
        { kind: "v4Swap", poolManager: PM, ...dynKey, zeroForOne: true, amountSpecified: "-1000000000" },
        { kind: "v4Swap", poolManager: PM, ...pk(), zeroForOne: false, amountSpecified: "-300000000000000" },
        { kind: "v4Take", poolManager: PM, currency: USDC, to: "$EXECUTOR", amount: "12000000" },
      ] }),
    };
    const res = await armedCycle({ env: { UNIV4_FLUID_HOOK_ALLOWLIST_1: DELTA_HOOK } }, feedOf({ univ4: [opp] }));
    assert.equal(res.gate[0].hookSafetyPassed, false);
    assert.ok(res.gate[0].reasons.includes("V4_POOL_FEE_UNKNOWN"), res.gate[0].reasons.join());
    assert.deepEqual([res.exec.broadcast, res.relayed, res.attempted, res.skips], [0, 0, 0, ["HOOK_SAFETY_FAILED"]]);

    // a bytes32 hop that claims a static fee for the dynamic pool's id is caught by the PoolId binding
    const lie = { ...opp, hops: [{ ...opp.hops[0], poolKeyFee: 500n }, { ...opp.hops[1], poolKeyFee: 500n }] };
    const lied = await armedCycle({ env: { UNIV4_FLUID_HOOK_ALLOWLIST_1: DELTA_HOOK } }, feedOf({ univ4: [lie] }));
    assert.deepEqual([lied.exec.broadcast, lied.attempted, lied.skips], [0, 0, ["ROUTE_POOL_MISMATCH"]]);

    // the same ids with the true dynamic flag and a 200 bp hook fee: refused by the cap
    const over = { ...opp, hops: [{ ...opp.hops[0], poolKeyFee: BigInt(DYNAMIC), beforeSwapFeePpm: 20_000n }, { ...opp.hops[1], poolKeyFee: 500n }] };
    const capped = await armedCycle({ env: { UNIV4_FLUID_HOOK_ALLOWLIST_1: DELTA_HOOK } }, feedOf({ univ4: [over] }));
    assert.deepEqual([capped.gate[0].hookSafetyPassed, capped.exec.broadcast, capped.attempted], [false, 0, 0]);

    // and with a 3 bp hook fee (under the cap) the true-fee route is healthy: planned and signed once
    const ok = { ...opp, hops: [{ ...opp.hops[0], poolKeyFee: BigInt(DYNAMIC), beforeSwapFeePpm: 300n }, { ...opp.hops[1], poolKeyFee: 500n }] };
    const healthy = await armedCycle({ env: { UNIV4_FLUID_HOOK_ALLOWLIST_1: DELTA_HOOK } }, feedOf({ univ4: [ok] }));
    assert.deepEqual([healthy.gate[0].hookSafetyPassed, healthy.attempted, healthy.exec.broadcast], [true, 1, 1], JSON.stringify(healthy.skips));
  });

  it("healthy: a static-fee route at or under the cap produces its plan and reaches the signer exactly once", async () => {
    const univ4 = await armedCycle({}, feedOf({ univ4: [univ4Opp(pk(), { execution: v4Route() })] }));
    assert.deepEqual([univ4.gate[0].hookSafetyPassed, univ4.exec.planned, univ4.attempted, univ4.exec.broadcast, univ4.skips], [true, 1, 1, 1, []]);
    assert.ok(univ4.relayed > 0);
    // a Fluid spread with a static 5 bp hookless V4 neighbour
    const spread = await armedCycle({}, feedOf({ spreads: [spreadRow({ neighborFeePpm: 500n, neighborPoolKey: pk() }, pk())] }));
    assert.deepEqual([spread.gate[0].hookSafetyPassed, spread.attempted, spread.exec.broadcast], [true, 1, 1], JSON.stringify(spread.skips));
  });
});

// ---------------------------------------------------------------------------------------------------------------
describe("P2-a: live.execute is serialised per engine session, so one plan's floor never applies to another's", () => {
  it("two concurrent executes run one after the other; the $5 liquidation floor holds against the $1.50 arb", async () => {
    const order = [];
    let arbSeen = false;
    // While the liquidation's eth_estimateGas is in flight, yield the event loop (a bounded number of turns, no clock):
    // without serialisation the arb execute runs in that gap, names its $1.50 floor, and the liquidation reads it.
    const wrapFetch = (inner) => async (url, init) => {
      const req = JSON.parse(init.body);
      const sel = String(req.params?.[0]?.data ?? "").slice(0, 10);
      const tag = sel === E.V3_SELECTORS.executeFlashSteps ? "liq" : sel === E.V3_SELECTORS.executeUniV4Unlock ? "arb" : null;
      if (tag && (req.method === "eth_call" || req.method === "eth_estimateGas")) order.push(`${tag}:${req.method}`);
      if (tag === "arb") arbSeen = true;
      if (tag === "liq" && req.method === "eth_estimateGas") {
        for (let turns = 0; turns < 2_000 && !arbSeen; turns++) await new Promise((r) => setImmediate(r));
      }
      return inner(url, init);
    };
    // liquidation probes $6.50 (guaranteed $5.85 > the $5 gross backstop, below its $5 floor after gas at a 3 gwei base
    // fee: W68 dynamic bid shrinks the bid to keep the floor, so gas must bite; a leaked $1.50 floor would sign it); the arb $1
    const probed = (sel) => (sel === E.V3_SELECTORS.executeFlashSteps ? 6_500_000n : 1_000_000n);
    await withArmed({ probed, wrapFetch, baseFeeWei: 3_000_000_000n }, async ({ live, mock }) => {
      const pLiq = live.execute({
        candidates: [{ opportunityId: "liq", venue: "fluid" }], feedById: new Map([["liq", { execution: fluidRoute() }]]),
        gateById: new Map([["liq", { hookSafetyPassed: true, v4Pools: [] }]]), floorUsdMicrosOf: () => 5_000_000n,
      });
      const pArb = live.execute({
        candidates: [{ opportunityId: "arb", venue: "univ4" }], feedById: new Map([["arb", { execution: v4Route() }]]),
        gateById: new Map([["arb", { hookSafetyPassed: true, v4Pools: [{ id: P.v4PoolKey(pk()).id, hook: ZERO, fee: 500n }] }]]),
        floorUsdMicrosOf: () => 1_500_000n,
      });
      const [liq, arb] = await Promise.all([pLiq, pArb]);
      assert.equal(liq.results[0].outcome, "UNPROFITABLE", JSON.stringify(liq.results[0]));
      assert.match(liq.results[0].reason, /^NET_BELOW_MIN/);
      assert.equal(arb.results[0].outcome, "UNPROFITABLE");
      assert.deepEqual([liq.broadcast, arb.broadcast, mock.state.relayLog.length], [0, 0, 0]);
      const firstArb = order.findIndex((o) => o.startsWith("arb"));
      assert.ok(firstArb > 0 && order.slice(firstArb).every((o) => o.startsWith("arb")), `interleaved: ${order.join(" ")}`);
      assert.deepEqual(live.executeStats(), { started: 2, finished: 2, maxInFlight: 1, inFlight: 0 });
    });
  });

  it("a failing execute does not block the next one in the queue", async () => {
    await withArmed({}, async ({ live }) => {
      const bad = live.execute({ candidates: null, feedById: new Map(), gateById: new Map() });
      const good = live.execute({ candidates: [], feedById: new Map(), gateById: new Map() });
      await assert.rejects(bad);
      assert.equal((await good).planned, 0);
      assert.deepEqual(live.executeStats(), { started: 2, finished: 2, maxInFlight: 1, inFlight: 0 });
    });
  });
});

// ---------------------------------------------------------------------------------------------------------------
describe("P2-b: multicall(bytes[]), initializePool and the 4-argument executeSigned are refused", () => {
  const KEY = "(address,address,uint24,int24,address)";
  const innerModLiq = E.encodeFunctionCall("modifyLiquidities(bytes,uint256)", [`0x${UNLISTED_HOOK.slice(2).padStart(64, "0")}`, 1_900_000_000n]);
  const calls = {
    multicall: E.encodeFunctionCall("multicall(bytes[])", [[innerModLiq]]),
    initializePool: E.encodeFunctionCall(`initializePool(${KEY},uint160)`, [[USDC, WETH, 500n, 10n, UNLISTED_HOOK], 1n << 96n]),
    executeSigned4: E.encodeFunctionCall("executeSigned(bytes,bytes[],bytes,uint256)", ["0x10", [innerModLiq], "0x1234", 1_900_000_000n]),
  };
  const rawRoute = (callData) => flashRoute([{ kind: "raw", target: POSM, tokenIn: USDC, tokenOut: USDC, callData }]);

  it("the selectors are the ones the reviewer named", () => {
    assert.equal(S.functionSelector("multicall(bytes[])"), "0xac9650d8");
    assert.equal(S.functionSelector(`initializePool(${KEY},uint160)`), "0xf7020405");
    for (const [name, data] of Object.entries(calls)) assert.ok(P.V4_ROUTER_ENTRY_FUNCTIONS.map(S.functionSelector).includes(data.slice(0, 10)), name);
  });

  for (const [name, callData] of Object.entries(calls)) {
    it(`${name}: refused at the route lint, to any target`, () => {
      assert.throws(() => P.routeV4PoolKeys(rawRoute(callData), { executor: EXECUTOR }), { code: "V4_CALL_UNDECODABLE" });
      assert.throws(() => P.assertRouteV4Pools(rawRoute(callData), { executor: EXECUTOR, gatePools: [] }), { code: "V4_CALL_UNDECODABLE" });
    });

    it(`${name}: refused on the bound plan (binder), even when the lint is skipped; the signer is never asked`, async () => {
      const { binding } = E.bindV3Route(rawRoute(callData), { executor: EXECUTOR, nativeUsdMicro: 3_000_000_000n });
      assert.throws(() => P.assertBoundPlanCalls(binding), { code: "V4_CALL_REFUSED" });
      await withArmed({}, async ({ live, mock }) => {
        const plan = { id: `univ4_fluid:${name}`, source: "fluid", chainId: 1, kind: "V3", to: EXECUTOR, data: binding.data, value: 0n, v3: binding,
          expectedProfitWei: 10n ** 16n, gasLimitCap: 300_000n, reservedCostWei: 1n, feeCapWei: 10n ** 10n };
        const exec = await live.execute({ candidates: [], feedById: new Map(), gateById: new Map(), discoveryPlans: [plan] });
        assert.deepEqual([exec.planned, exec.broadcast, mock.state.relayLog.length], [0, 0, 0]);
        assert.match(exec.planSkips[0].reason, /^V4_CALL_REFUSED/);
        assert.equal(live.session.statusFields().liveSigner.stats.attempted, 0);
      });
    });

    it(`${name}: a feed liquidation routed through it never broadcasts (armed cycle)`, async () => {
      const liq = { ...sample().fluidVaultLiquidations[0], execution: rawRoute(callData) };
      const res = await armedCycle({}, feedOf({ liqs: [liq] }));
      assert.deepEqual([res.exec.broadcast, res.relayed, res.attempted, res.skips], [0, 0, 0, ["V4_CALL_UNDECODABLE"]]);
    });
  }

  it("a healthy plan's bound calldata passes the binder check (all three V3 entry points decode)", () => {
    const flash = E.bindV3Route(fluidRoute(), { executor: EXECUTOR, nativeUsdMicro: 3_000_000_000n }).binding;
    const unlock = E.bindV3Route(v4Route(), { executor: EXECUTOR, nativeUsdMicro: 3_000_000_000n }).binding;
    const batch = E.bindV3Route(flashRoute([{ kind: "fluidSwapIn", dex: A(0xf1), swap0to1: true, tokenIn: USDC, tokenOut: WETH, amountIn: "1000000", to: "$EXECUTOR" }],
      { path: "BATCH_STEPS", flash: undefined }), { executor: EXECUTOR, nativeUsdMicro: 3_000_000_000n }).binding;
    assert.deepEqual([flash, unlock, batch].map(P.assertBoundPlanCalls), [1, 2, 1]);
    assert.throws(() => P.assertBoundPlanCalls({ data: "0x12345678" }), { code: "PLAN_CALL_UNDECODABLE" });
  });
});

// ---------------------------------------------------------------------------------------------------------------
describe("P2-c: chain 1 sizes with exactly zero L1 data fee; every scan RPC client is bound to its chain", () => {
  it("discoveryL1DataFeeWei is 0 on every no-L1-fee chain whatever the config says; the operator estimate elsewhere", () => {
    for (const chainId of [1, 999, 43114, 11155111]) {
      for (const cfg of [{}, { l1DataFeeWei: "0" }, { l1DataFeeWei: "5000000000000000" }, { l1DataFeeWei: 7n }]) {
        assert.equal(R.discoveryL1DataFeeWei(chainId, cfg), 0n, `${chainId} ${JSON.stringify(cfg, (_k, v) => (typeof v === "bigint" ? `${v}` : v))}`);
      }
    }
    assert.equal(R.discoveryL1DataFeeWei(8453, { l1DataFeeWei: "123" }), "123");
    assert.equal(R.discoveryL1DataFeeWei(8453, {}), null);
  });

  it("reviewer case: a stray l1DataFeeWei in the chain-1 discovery config no longer changes ranking or the signed plan", async () => {
    const vault = "0x0c8c77b7ff4c2af7f6cebbe67350a490e3dd6cb3";
    const fluidPool = A(0xf100);
    const oppId = `fluid-liq:1:${vault}:${fluidPool}`;
    const route = {
      chainId: 1, path: "FLASH_STEPS", profitToken: USDC, minProfit: "1", profitTokenDecimals: 6, profitTokenPriceUsd: "1",
      flash: { amount: "FROM_PLAN", kind: "FROM_SOURCE", provider: "FROM_SOURCE", loanToken: USDC },
      steps: [{ kind: "fluidSwapIn", dex: fluidPool, swap0to1: false, tokenIn: WETH, tokenOut: USDC, amountIn: "FROM_BORROW", amountOutMin: "FROM_LEG_0_OUT", to: "$EXECUTOR" }],
    };
    const sel = S.functionSelector;
    const discoveryRpc = () => asQuorumRpc({
      call: async (method) => {
        if (method === "eth_chainId") return "0x1";
        if (method === "eth_getBlockByNumber") return { number: "0x100", hash: `0x${"aa".repeat(32)}`, timestamp: `0x${Math.floor(NOW / 1000).toString(16)}`, baseFeePerGas: "0x989680", gasLimit: "0x1c9c380" };
        throw new Error(`unexpected ${method}`);
      },
      getLatestBlockSummary: async () => ({ blockNumber: 256n, timestampS: BigInt(Math.floor(NOW / 1000)), timestampMs: BigInt(NOW), baseFeePerGasWei: 10_000_000n, gasLimit: 30_000_000n }),
      multicall3: async (calls) => calls.map((c) => {
        const s = c.callData.slice(0, 10);
        const ok = (returnData) => ({ success: true, returnData });
        if (s === sel("getVaultLiquidation(address,uint256)")) {
          // Like the resolver: a partial request liquidates exactly that debt for its pro-rata collateral (0 = all).
          const req = BigInt(`0x${c.callData.slice(74, 138)}`);
          const debt = req === 0n || req > 1_000_000_000n ? 1_000_000_000n : req;
          return ok(E.abiEncode(["address", "address", "address", "address", "address", "uint256", "uint256"],
            [vault, USDC, WETH, ZERO, ZERO, debt, 340_000_000_000_000_000n * debt / 1_000_000_000n]));
        }
        if (s === sel("getVaultState(address)")) return ok(E.abiEncode(Array(13).fill("uint256"), [10n, 100n, 1n, 1n, 1_000_000_000n, 1_000_000_000n, 1n, 90n, 1n, 1n, 1n, 0n, 0n]));
        if (s === sel("getVaultVariables2Raw(address)")) return ok(`0x${RS.padUint256(300n << 72n)}`);
        if (s === sel("getPoolReservesAdjusted(address)")) {
          return ok(E.abiEncode(["address", "address", "address", ...Array(13).fill("uint256")],
            [fluidPool, USDC, WETH, 100n, 3000n * 10n ** 27n, 3_000_000n * 10n ** 12n, 1_000n * 10n ** 12n, 3_000_000n * 10n ** 12n, 1_000n * 10n ** 12n, 0n, 0n, 0n, 0n, 0n, 0n, 0n]));
        }
        if (s === sel("balanceOf(address)")) return ok(`0x${RS.padUint256(10_000_000n * 10n ** 6n)}`);
        if (s === sel("decimals()")) return ok(`0x${RS.padUint256(c.target.toLowerCase() === USDC ? 6n : 18n)}`);
        if (s === sel("estimateSwapIn(address,bool,uint256,uint256)")) return ok(`0x${RS.padUint256(1_025_000_000n)}`);
        return { success: false, returnData: "0x" };
      }),
    });
    const run = (l1DataFeeWei) => {
      const discovery = {
        chainId: 1, vaults: [vault], fluidPools: [fluidPool], flashSources: [{ kind: "MORPHO", provider: A(0xb000), token: USDC }],
        gasUnits: "200000", tokenWei: { [USDC]: { numerator: "1000000000000", denominator: "3000" } },
        ...(l1DataFeeWei !== undefined ? { l1DataFeeWei } : {}),
      };
      const env = { UNIV4_FLUID_DISCOVERY_JSON: JSON.stringify(discovery), UNIV4_FLUID_EXECUTION_ROUTES_JSON: JSON.stringify({ [oppId]: route }) };
      return withArmed({ probed: 19_000_000n, baseFeeWei: 10_000_000n, env }, async ({ live, cfg, breaker }) => {
        const res = await R.runScanOnce({ env: DISARMED, config: cfg, breaker, rpc: discoveryRpc(), inputs: { univ4Opportunities: [] }, now: () => NOW, live });
        const top = res.status.discovery.top[0] ?? null;
        return { netProfitWei: top?.netProfitWei ?? null, priorityFeePerGasWei: top?.priorityFeePerGasWei ?? null,
          broadcast: res.status.liveExecution.broadcast, maxPriorityFeePerGas: res.status.liveExecution.results[0]?.maxPriorityFeePerGas ?? null };
      });
    };
    const clean = await run(undefined);
    assert.equal(clean.broadcast, 1, "the healthy chain-1 discovery plan is signed");
    assert.ok(clean.netProfitWei > 0n);
    for (const stray of ["4000000000000000", "5000000000000000", "5500000000000000"]) assert.deepEqual(await run(stray), clean, stray);
  });

  it("reviewer case: the scan failover list never adopts a head from an endpoint on another chain", async () => {
    const realFetch = globalThis.fetch;
    const answer = (chainHex, number) => async (_url, init) => {
      const { id, method } = JSON.parse(init.body);
      const result = method === "eth_chainId" ? chainHex : { number, timestamp: "0x6b49d200", baseFeePerGas: "0x1", gasLimit: "0x1" };
      return { status: 200, text: async () => JSON.stringify({ jsonrpc: "2.0", id, result }) };
    };
    let ethDown = true;
    globalThis.fetch = async (url, init) => {
      if (String(url).includes("eth-mainnet")) {
        if (ethDown) throw new Error("ETIMEDOUT");
        return answer("0x1", "0x100")(url, init);
      }
      return answer("0xa4b1", "0x11e1a300")(url, init); // an Arbitrum endpoint in the same list
    };
    const scan = async (extraEnv = {}) => {
      const dir = tempDir();
      try {
        const cfg = R.loadRunnerConfig({ ...DISARMED, UNIV4_FLUID_STATE_DIR: dir, UNIV4_FLUID_RPC_URLS: "https://eth-mainnet.example.invalid,https://arb-mainnet.example.invalid", ...extraEnv });
        return (await R.runScanOnce({ env: DISARMED, config: cfg, inputs: { univ4Opportunities: [] }, now: () => NOW })).status;
      } finally {
        fs.rmSync(dir, { recursive: true, force: true });
      }
    };
    try {
      const down = await scan();
      assert.equal(down.rpcHead, null, "the Arbitrum head (block 300,000,000) is never adopted for chain 1");
      assert.match(String(down.rpcError), /not on chain 1/);
      ethDown = false;
      assert.equal((await scan()).rpcHead.blockNumber, 256n, "a chain-1 endpoint is used");
      assert.equal((await scan({ UNIV4_FLUID_SCAN_CHAIN_ID: "42161" })).rpcHead.blockNumber, 300_000_000n, "bound to 42161 when told so");
    } finally {
      globalThis.fetch = realFetch;
    }
    for (const bad of ["0x1", "1.5", "-1", "abc"]) {
      assert.throws(() => R.loadRunnerConfig({ ...DISARMED, UNIV4_FLUID_SCAN_CHAIN_ID: bad }), /UNIV4_FLUID_SCAN_CHAIN_ID/, bad);
    }
    assert.equal(R.loadRunnerConfig({ ...DISARMED }).scanChainId, 1);
  });
});

// ---------------------------------------------------------------------------------------------------------------
describe("signer session cap: the discovery reservation no longer narrows the per-transaction cost cap", () => {
  it("a chain-1 discovery plan whose signer-charged data fee does not fit gasUnits x feeCapWei is still signed", async () => {
    const oppId = "fluid-spread:1:leg1:leg2";
    const route = {
      chainId: 1, path: "FLASH_STEPS", profitToken: USDC, minProfit: "1", profitTokenDecimals: 6, profitTokenPriceUsd: "1",
      flash: { amount: "FROM_PLAN", kind: "FROM_SOURCE", provider: "FROM_SOURCE", loanToken: USDC },
      steps: [{ kind: "fluidSwapIn", dex: A(0xf1), swap0to1: true, tokenIn: USDC, tokenOut: WETH, amountIn: "FROM_BORROW", amountOutMin: "FROM_LEG_0_OUT", to: "$EXECUTOR" }],
    };
    await withArmed({ probed: 30_000_000n, baseFeeWei: 10_000_000n, env: { UNIV4_FLUID_EXECUTION_ROUTES_JSON: JSON.stringify({ [oppId]: route }) } }, async ({ live, mock }) => {
      const plan = live.bindDiscoveryPlan({
        scan: { chainId: 1, baseFeePerGasWei: 10_000_000n }, config: { gasUnits: "200000" },
        candidate: { opportunityId: oppId, legs: [{ venue: "fluid" }] }, amounts: [10_000_000n, 40_000_000n],
        sized: { source: { kind: "MORPHO", provider: A(0xb0), token: USDC }, borrowAmount: 10_000_000n, grossProfitWei: 10n ** 16n,
          netProfitWei: 9n * 10n ** 15n, priorityBidWei: 4n * 10n ** 15n, priorityFeePerGasWei: 10_000_000n },
      });
      assert.equal(plan.reservedCostWei, 200_000n * plan.feeCapWei);
      // the shared signer adds a data fee on top of gas (plan.l1DataFeeWei is the signer's own "charge at least" input);
      // 2e15 wei is above the whole gas reservation, far below the chain's 0.05 ETH per-transaction cap
      const l1DataFeeWei = 2_000_000_000_000_000n;
      assert.ok(l1DataFeeWei > plan.reservedCostWei);
      const exec = await live.execute({ candidates: [], feedById: new Map(), gateById: new Map(), discoveryPlans: [{ ...plan, l1DataFeeWei }] });
      assert.equal(exec.broadcast, 1, JSON.stringify(exec.results));
      assert.ok(mock.state.relayLog.length > 0);
      // the gas part stays inside the reservation: gasLimit <= gasUnits and maxFeePerGas <= feeCapWei
      const r = exec.results[0];
      assert.ok(BigInt(r.gasLimit) <= 200_000n && BigInt(r.maxFeePerGas) <= plan.feeCapWei, JSON.stringify(r));
      assert.ok(BigInt(r.gasLimit) * BigInt(r.maxFeePerGas) <= plan.reservedCostWei);
    });
  });
});
