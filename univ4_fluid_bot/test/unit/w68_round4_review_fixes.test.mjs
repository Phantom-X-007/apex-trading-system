/**
 * W68 fix round 4 (Lane B) on PR #733: the cross-vendor review of head bba08c70 returned REQUEST_CHANGES with three P2
 * and one follow-up. Each `describe` below is one finding; every refusal case fails on bba08c70 and passes with the
 * fix, and the over-refusal case (P2-2) is a healthy route that bba08c70 refused.
 *   P2-1 assertRouteV4Pools indexed the gate pools by id, so two hops on one PoolId overwrote each other's claim
 *   P2-2 a Fluid spread against a hookless static 1% V4 pool was refused: the pool's own LP fee was held to the cap
 *   P2-3 the hook fee cap missed fee sources: feeOnTransferBp on the feed row, afterSwap fees, a bps fee folded by the
 *        uint24 override mask, and hook fees taken as the max of the hops instead of their sum
 *   F-4  executeSigned(bytes,bytes[],uint256,bytes) and Multicall3 aggregate* were not refused
 * Offline: every RPC and relay is an in-memory mock; nothing is signed with a real key or sent.
 */
import { describe, it } from "node:test";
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
const MC3 = A(0xca11);
const USDC = A(0x10);
const WETH = A(0x20);
// beforeSwap | afterSwap | beforeSwapReturnsDelta | afterSwapReturnsDelta: a hook that can set a dynamic fee
const DELTA_HOOK = `0x${"66".repeat(18)}00cc`;
const DELTA_HOOK_2 = `0x${"55".repeat(18)}00cc`;
const DYNAMIC = 0x800000;
const DISARMED = { UNIV4_FLUID_LIVE_ARMED: "0" };
const ALLOW = { UNIV4_FLUID_HOOK_ALLOWLIST_1: `${DELTA_HOOK},${DELTA_HOOK_2}` };

const pk = (hooks = ZERO, extra = {}) => ({ currency0: USDC, currency1: WETH, fee: 500, tickSpacing: 10, hooks, ...extra });
const dynKey = pk(DELTA_HOOK, { fee: DYNAMIC, tickSpacing: 60 });
const dynKey2 = pk(DELTA_HOOK_2, { fee: DYNAMIC, tickSpacing: 60 });
const dynId = P.v4PoolKey(dynKey).id;
const sample = () => R.buildSampleOpportunities(NOW);
const feedOf = ({ univ4 = [], spreads = [] }) => ({ univ4Opportunities: univ4, fluidDexSpreads: spreads, fluidVaultLiquidations: [], oevAuctions: [] });
const flashRoute = (steps) => ({
  chainId: 1, path: "FLASH_STEPS", profitToken: USDC, profitTokenDecimals: 6, profitTokenPriceUsd: "1", minProfit: "1",
  flash: { kind: "MORPHO", provider: A(0xb0), loanToken: USDC, amount: "1000000000" }, steps,
});
const unlockRoute = (steps) => ({
  chainId: 1, path: "UNIV4_UNLOCK", poolManager: PM, profitToken: USDC, profitTokenDecimals: 6, profitTokenPriceUsd: "1", minProfit: "1", steps,
});
const swap = (key, zeroForOne = true) => ({ kind: "v4Swap", poolManager: PM, ...key, zeroForOne, amountSpecified: zeroForOne ? "-1000000000" : "-300000000000000" });
const take = { kind: "v4Take", poolManager: PM, currency: USDC, to: "$EXECUTOR", amount: "12000000" };
const hop = (id, extra) => ({
  hopId: id, venue: "univ4", tokenIn: id === "h0" ? "USDC" : "WETH", tokenOut: id === "h0" ? "WETH" : "USDC",
  spotPriceWad: id === "h0" ? (RS.WAD * 1000n) / 3_000_000n : 3_150n * RS.WAD,
  poolLiquidityInWad: id === "h0" ? 5_000_000n * RS.WAD : 5_000n * RS.WAD, ...extra,
});
// a two-hop V4 arb: hop 0 on `k0`, hop 1 on `k1`; `h0` / `h1` add or override hop fields
const twoHopOpp = (opportunityId, { k0 = dynKey, k1 = pk(), h0 = {}, h1 = {}, row = {} } = {}) => ({
  ...sample().univ4Opportunities[0], opportunityId, chain: "ethereum", chainId: 1,
  hops: [
    hop("h0", { poolId: P.v4PoolKey(k0).id, poolKey: k0, ...h0 }),
    hop("h1", { poolId: P.v4PoolKey(k1).id, poolKey: k1, baseLpFeePpm: 500n, ...h1 }),
  ],
  execution: unlockRoute([swap(k0), swap(k1, false), take]),
  ...row,
});
// a Fluid spread whose neighbour is the V4 pool `key`; the route swaps on Fluid, then on the neighbour
const spreadRow = (neighbor, key) => ({
  ...sample().fluidDexSpreads[0], chain: "ethereum", chainId: 1, fluidPriceWad: 3_000n * RS.WAD, neighborPriceWad: 3_150n * RS.WAD, neighborVenue: "univ4",
  neighborPoolKey: key, ...neighbor,
  execution: unlockRoute([
    { kind: "fluidSwapIn", dex: A(0xf1), swap0to1: true, tokenIn: USDC, tokenOut: WETH, amountIn: "1000000000", to: "$EXECUTOR" },
    swap(key), take,
  ]),
});

const minProfitOf = (data) => {
  const sel = data.slice(0, 10);
  if (sel === E.V3_SELECTORS.executeUniV4Unlock) return E.abiDecode(["address", "bytes", "address", "uint256"], `0x${data.slice(10)}`)[3];
  if (sel === E.V3_SELECTORS.executeFlashSteps) return E.abiDecode(["uint8", "address", "address", "uint256", `${E.STEP_TUPLE}[]`, "address", "uint256"], `0x${data.slice(10)}`)[6];
  return null;
};
const mockExecutor = (actual) => ({ to, data }) => {
  if (to !== EXECUTOR) return null;
  const minProfit = minProfitOf(data);
  if (minProfit === null) return { revert: E.encodeV3Error("Unauthorized()") };
  return minProfit > actual ? { revert: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [actual, minProfit]) } : { result: "0x" };
};

/** One armed scan cycle against the in-memory chain: what the gate said, what the signer was asked, what was relayed. */
async function armedCycle({ env: extraEnv = {} } = {}, inputs) {
  const dir = tempDir();
  const mock = createMockEvm({ chainId: 1, executor: EXECUTOR, onCall: mockExecutor(30_000_000n), baseFeeWei: 1_000_000n, estimateGas: 150_000n });
  try {
    const env = {
      ...armedEnv("UNIV4_FLUID", { keyFile: writeKeyFile(dir), executor: EXECUTOR, chainId: 1 }),
      UNIV4_FLUID_NATIVE_USD: "3000", UNIV4_FLUID_STATE_DIR: path.join(dir, "state"), ...extraEnv,
    };
    const cfg = R.loadRunnerConfig({ ...env, UNIV4_FLUID_LIVE_ARMED: "0" });
    const breaker = RS.createSafetyBreaker({ statePath: cfg.breakerStatePath, haltPath: cfg.haltPath });
    const live = await R.openUniv4FluidLive({
      env, cfg, armedConfig: S.resolveLiveArming(env, P.univ4FluidLiveSpec(env)).config, breaker,
      deps: { live: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] } },
    });
    try {
      const out = await R.runScanOnce({ env: DISARMED, config: cfg, breaker, inputs, now: () => NOW, live });
      const exec = out.status.liveExecution;
      return {
        exec, gate: out.status.nextgenHookOevGate.evaluations, relayed: mock.state.relayLog.length,
        attempted: live.session.statusFields().liveSigner.stats.attempted,
        skips: (exec.planSkips ?? []).map((s) => s.reason.split(":")[0]),
      };
    } finally {
      live.close();
    }
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}
const healthy = (res) => [res.gate[0]?.hookSafetyPassed, res.exec.planned, res.attempted, res.exec.broadcast];

// ---------------------------------------------------------------------------------------------------------------
describe("P2-1: every gate entry must match the routed key of its PoolId; duplicates cannot overwrite each other", () => {
  const route = unlockRoute([swap(dynKey), take]);
  const real = { id: dynId, hook: DELTA_HOOK, fee: BigInt(DYNAMIC) };
  const check = (gatePools) => P.assertRouteV4Pools(route, { executor: EXECUTOR, hookAllowlist: new Set([DELTA_HOOK]), gatePools });

  it("a false claim on the same id is refused whichever order the hops come in", () => {
    for (const lie of [{ ...real, hook: ZERO, fee: 0n }, { ...real, fee: 0n }, { ...real, hook: ZERO }]) {
      assert.throws(() => check([lie, real]), { code: "ROUTE_POOL_MISMATCH" }, JSON.stringify({ ...lie, fee: `${lie.fee}` }));
      assert.throws(() => check([real, lie]), { code: "ROUTE_POOL_MISMATCH" });
    }
  });

  it("the same pool crossed twice with matching claims is accepted; extra or missing ids are refused", () => {
    assert.doesNotThrow(() => check([real]));
    assert.doesNotThrow(() => check([real, real]));
    assert.throws(() => check([real, { id: P.v4PoolKey(pk()).id, hook: ZERO, fee: 500n }]), { code: "ROUTE_POOL_MISMATCH" });
    assert.throws(() => check([]), { code: "ROUTE_POOL_MISMATCH" });
  });

  it("reviewer A1_1b: hop 0 claims a hookless 200 bp static pool on the dynamic pool's id; nothing reaches the signer", async () => {
    const opp = twoHopOpp("dup-poolid-overwrite", {
      h0: { poolId: dynId, poolKey: undefined, poolKeyFee: 0n, baseLpFeePpm: 20_000n, hookAddress: ZERO },
      k1: dynKey, h1: { poolId: dynId, poolKeyFee: BigInt(DYNAMIC), beforeSwapFeePpm: 100n, baseLpFeePpm: undefined },
    });
    opp.execution = unlockRoute([swap(dynKey), take]);
    const res = await armedCycle({ env: ALLOW }, feedOf({ univ4: [opp] }));
    assert.deepEqual([res.exec.broadcast, res.relayed, res.attempted, res.skips], [0, 0, 0, ["ROUTE_POOL_MISMATCH"]]);
  });
});

// ---------------------------------------------------------------------------------------------------------------
describe("P2-2: a hookless static pool's own LP fee is its price, not a hook fee", () => {
  const staticKey = (fee, hooks = ZERO) => pk(hooks, { fee, tickSpacing: fee >= 10_000 ? 200 : fee >= 3_000 ? 60 : 10 });

  it("hopCapFeePpm: static hookless n >= fee is 0; hooked static holds n - fee; dynamic holds n; n < fee is refused", () => {
    const pool = (fee, hook = ZERO) => ({ id: "x", hook, fee: BigInt(fee) });
    assert.equal(P.hopCapFeePpm({ neighborFeePpm: 10_000n, spreadNeighbor: true }, pool(10_000)), 0n);
    assert.equal(P.hopCapFeePpm({ neighborFeePpm: 12_000n }, pool(10_000)), 0n, "a hookless pool priced high is only conservative");
    assert.equal(P.hopCapFeePpm({ neighborFeePpm: 16_000n }, pool(10_000, DELTA_HOOK)), 6_000n);
    assert.equal(P.hopCapFeePpm({ neighborFeePpm: 20_000n }, pool(DYNAMIC, DELTA_HOOK)), 20_000n);
    assert.throws(() => P.hopCapFeePpm({ neighborFeePpm: 500n }, pool(10_000)), { code: "NEIGHBOR_FEE_BELOW_POOL_FEE" });
    // a spread row that states no neighborFeePpm is priced by the scanner at 500 ppm: below a 1% pool's own fee
    assert.throws(() => P.hopCapFeePpm({ spreadNeighbor: true }, pool(10_000)), { code: "NEIGHBOR_FEE_BELOW_POOL_FEE" });
    for (const bad of [-1n, 1_000_000n, "0x10", 1.5, true]) {
      assert.throws(() => P.hopCapFeePpm({ neighborFeePpm: bad }, pool(500)), { code: "HOOK_FEE_INVALID_OR_POOL_PAUSED" }, String(bad));
    }
  });

  it("reviewer D spreadStatic100bpHooklessNeighbor: plans, signs and broadcasts once", async () => {
    const res = await armedCycle({}, feedOf({ spreads: [spreadRow({ neighborFeePpm: 10_000n }, staticKey(10_000))] }));
    assert.deepEqual(healthy(res), [true, 1, 1, 1], JSON.stringify([res.gate[0]?.reasons, res.skips]));
  });

  it("the scanner may not under-price the pool's own LP fee: 5 bp priced on a 1% pool is refused", async () => {
    const res = await armedCycle({}, feedOf({ spreads: [spreadRow({ neighborFeePpm: 500n }, staticKey(10_000))] }));
    assert.equal(res.gate[0].hookSafetyPassed, false);
    assert.ok(res.gate[0].reasons.includes("NEIGHBOR_FEE_BELOW_POOL_FEE"), res.gate[0].reasons.join());
    assert.deepEqual([res.exec.broadcast, res.relayed, res.attempted], [0, 0, 0]);
  });
});

// ---------------------------------------------------------------------------------------------------------------
describe("P2-3: the hook fee cap reads every fee source and adds them up", () => {
  it("a: feeOnTransferBp on the feed row (bigint, number or decimal string) reaches the gate; anything else fails it", () => {
    const row = { fluidPoolId: "f", neighborVenue: "univ4", neighborPoolKey: pk(), neighborFeePpm: 500n };
    const fot = (v) => R.buildHookOevGateInputs({}, { evalNowMs: NOW, hookAllowlist: new Set(), feedRow: { ...row, feeOnTransferBp: v } });
    for (const v of [200n, 200, "200"]) assert.equal(fot(v).hook.feeOnTransferBp, 200n, String(v));
    for (const bad of ["0xc8", 1.5, -1, 10_001n, true, "2e2"]) {
      const g = fot(bad);
      assert.deepEqual([g.hook.feeOnTransferBp, g.hookProblem], [10_000n, "FEE_ON_TRANSFER_INVALID"], String(bad));
    }
    assert.equal(fot(undefined).hook.feeOnTransferBp, 0n);
  });

  it("a: reviewer A1_2 feeOnTransferBp 200 bp on the row: nothing reaches the signer", async () => {
    for (const v of [200n, "200"]) {
      const res = await armedCycle({ env: ALLOW }, feedOf({ univ4: [twoHopOpp(`fot-${v}`, { h0: { poolKeyFee: BigInt(DYNAMIC), beforeSwapFeePpm: 100n }, row: { feeOnTransferBp: v } })] }));
      assert.equal(res.gate[0].hookSafetyPassed, false);
      assert.deepEqual([res.exec.broadcast, res.relayed, res.attempted], [0, 0, 0]);
    }
  });

  it("b: afterSwap fees are part of the hook fee (ppm and bps)", () => {
    assert.equal(P.hopHookFeePpm({ beforeSwapFeePpm: 100n, afterSwapFeePpm: 20_000n }), 20_100n);
    assert.equal(P.hopHookFeePpm({ afterSwapFeeBps: 200n }), 20_000n);
    assert.equal(P.hopCapFeePpm({ afterSwapFeePpm: 300n }, { hook: DELTA_HOOK, fee: 500n }), 300n, "a hooked static pool's afterSwap fee");
    assert.throws(() => P.hopHookFeePpm({ beforeSwapFeePpm: 600_000n, afterSwapFeePpm: 400_000n }), { code: "HOOK_FEE_INVALID_OR_POOL_PAUSED" });
  });

  it("b: reviewer A1_2 1 bp beforeSwap + 200 bp afterSwap: nothing reaches the signer", async () => {
    const res = await armedCycle({ env: ALLOW }, feedOf({ univ4: [twoHopOpp("afterswap", { h0: { poolKeyFee: BigInt(DYNAMIC), beforeSwapFeePpm: 100n, afterSwapFeePpm: 20_000n } })] }));
    assert.equal(res.gate[0].hookSafetyPassed, false);
    assert.deepEqual([res.exec.broadcast, res.relayed, res.attempted], [0, 0, 0]);
  });

  it("c: a bps fee is range checked and never masked; the override mask applies to raw uint24 ppm only", () => {
    for (const bps of [41_944n, 10_000n, -1n]) {
      assert.throws(() => P.hopHookFeePpm({ beforeSwapFeeBps: bps }), { code: "HOOK_FEE_INVALID_OR_POOL_PAUSED" }, String(bps));
    }
    assert.equal(P.hopHookFeePpm({ beforeSwapFeeBps: 9_999n }), 999_900n);
    assert.equal(P.hopHookFeePpm({ beforeSwapFeePpm: 0x400000n | 900n }), 900n, "a chain value with the override flag");
    for (const bad of [0x1000000n, 0x800000n, "0x10", 1.5]) {
      assert.throws(() => P.hopHookFeePpm({ beforeSwapFeePpm: bad }), { code: "HOOK_FEE_INVALID_OR_POOL_PAUSED" }, String(bad));
    }
  });

  it("c: reviewer A1_3 a spread neighbour stating 41,944 bps: nothing reaches the signer", async () => {
    const res = await armedCycle({ env: ALLOW }, feedOf({ spreads: [spreadRow({ neighborFeePpm: undefined, beforeSwapFeeBps: 41_944n }, dynKey)] }));
    assert.equal(res.gate[0].hookSafetyPassed, false);
    assert.ok(res.gate[0].reasons.includes("HOOK_FEE_INVALID_OR_POOL_PAUSED"), res.gate[0].reasons.join());
    assert.deepEqual([res.exec.broadcast, res.relayed, res.attempted], [0, 0, 0]);
  });

  it("d: hook fees add up across the V4 hops of a leg (40 bp + 40 bp = 80 bp)", () => {
    const opp = twoHopOpp("sum", { k1: dynKey2, h0: { poolKeyFee: BigInt(DYNAMIC), beforeSwapFeePpm: 4_000n }, h1: { poolKeyFee: BigInt(DYNAMIC), beforeSwapFeePpm: 4_000n } });
    const g = R.buildHookOevGateInputs(opp, { evalNowMs: NOW, hookAllowlist: new Set([DELTA_HOOK, DELTA_HOOK_2]) });
    assert.equal(g.hook.dynamicHookFeeBp, 80n);
  });

  it("d: reviewer A1_4 two 40 bp hooks fail the 50 bp cap; two 20 bp hooks (40 bp) still plan and broadcast once", async () => {
    const at = (ppm) => twoHopOpp(`sum-${ppm}`, { k1: dynKey2, h0: { poolKeyFee: BigInt(DYNAMIC), beforeSwapFeePpm: ppm }, h1: { poolKeyFee: BigInt(DYNAMIC), beforeSwapFeePpm: ppm, baseLpFeePpm: undefined } });
    const over = await armedCycle({ env: ALLOW }, feedOf({ univ4: [at(4_000n)] }));
    assert.equal(over.gate[0].hookSafetyPassed, false);
    assert.ok(over.gate[0].reasons.includes("UNIV4_HOOK_SLIPPAGE_EXCEEDS_50BP_CAP"), over.gate[0].reasons.join());
    assert.deepEqual([over.exec.broadcast, over.relayed, over.attempted], [0, 0, 0]);
    const under = await armedCycle({ env: ALLOW }, feedOf({ univ4: [at(2_000n)] }));
    assert.deepEqual(healthy(under), [true, 1, 1, 1], JSON.stringify([under.gate[0]?.reasons, under.skips]));
  });
});

// ---------------------------------------------------------------------------------------------------------------
describe("F-4: executeSigned(bytes,bytes[],uint256,bytes) and Multicall3 aggregate* are refused", () => {
  const inner = E.encodeFunctionCall("execute(bytes,bytes[],uint256)", ["0x10", ["0x"], 1_900_000_000n]);
  const calls = {
    executeSignedUintBytes: E.encodeFunctionCall("executeSigned(bytes,bytes[],uint256,bytes)", ["0x10", [inner], 1_900_000_000n, "0x1234"]),
    aggregate3: E.encodeFunctionCall("aggregate3((address,bool,bytes)[])", [[[A(0x66a9), false, inner]]]),
    aggregate3Value: E.encodeFunctionCall("aggregate3Value((address,bool,uint256,bytes)[])", [[[A(0x66a9), false, 0n, inner]]]),
    aggregate: E.encodeFunctionCall("aggregate((address,bytes)[])", [[[A(0x66a9), inner]]]),
    tryAggregate: E.encodeFunctionCall("tryAggregate(bool,(address,bytes)[])", [false, [[A(0x66a9), inner]]]),
  };
  const rawRoute = (callData) => flashRoute([{ kind: "raw", target: MC3, tokenIn: USDC, tokenOut: USDC, callData }]);

  it("the selectors are refused, the author's 0x57be37b3 included", () => {
    const refusedSet = P.V4_ROUTER_ENTRY_FUNCTIONS.map(S.functionSelector);
    for (const sel of ["0x419003c3", "0x57be37b3", "0x82ad56cb"]) assert.ok(refusedSet.includes(sel), sel);
  });

  for (const [name, callData] of Object.entries(calls)) {
    it(`${name}: refused at the route lint and on the bound plan`, () => {
      assert.throws(() => P.assertRouteV4Pools(rawRoute(callData), { executor: EXECUTOR, gatePools: [] }), { code: "V4_CALL_UNDECODABLE" });
      const { binding } = E.bindV3Route(rawRoute(callData), { executor: EXECUTOR, nativeUsdMicro: 3_000_000_000n });
      assert.throws(() => P.assertBoundPlanCalls(binding), { code: "V4_CALL_REFUSED" });
    });
  }
});
