/**
 * W68 fix round (Lane B) on PR #733: the cross-vendor review of head 85a994a1 reproduced one P0, four P1 and two P2.
 * Each `it` below is one of the reviewer's cases turned into a test; it fails on 85a994a1 and passes with the fix.
 *   P0-1  unlisted V4 hooks reached the signer (nested poolKey, "" masking, raw router / donate steps)
 *   P1-4  one hook allow-list for every chain; the gates' pool was not bound to the route's pool
 *   P1-3  USD floors failed open ("0", unset native price, lowest of three)
 *   P1-1/2 bot-level L1 data fee: replaced by a refusal to forward any plan on a chain that charges one
 *   P2-1  one paused / malformed pool threw out of the whole scan cycle
 *   P2-2  hydration read `latest` on HTTP polling; the kept failover client stuck to a wrong-chain backup
 * Positive tests keep the healthy paths alive: a refusal of everything would be a defect.
 * Offline: every RPC and relay is an in-memory mock; nothing is signed with a real key or sent.
 */
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";

import * as S from "../../../keepers_evm/evm_live_signer.mjs";
import * as E from "../../../keepers_evm/executor_v3_encoder.mjs";
import { RPC_URL, RPC_URL_B, armedEnv, createMockEvm, tempDir, writeKeyFile } from "../../../keepers_evm/test/unit/live_harness.mjs";
import { MC3 } from "../../../tests/node/live_input_attack_sim.mjs";
import { FLUID_VAULT_REGISTRY } from "../../fluid_live_discovery.mjs";
import * as P from "../../univ4_fluid_live_plans.mjs";
import * as R from "../../univ4_fluid_runner.mjs";
import * as RS from "../../rpc_safety.mjs";
import { asQuorumRpc } from "./_quorum_rpc_fixture.mjs";

const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const NOW = 1_800_000_000_000;
const ZERO = RS.ZERO_ADDRESS;
const EXECUTOR = A(0xe6e6);
const PM = A(0x4444);
const USDC = A(0x10);
const WETH = A(0x20);
// beforeSwap | afterSwap | beforeSwapReturnsDelta | afterSwapReturnsDelta: a hook that can rewrite the swap delta
const DELTA_HOOK = `0x${"66".repeat(18)}00cc`;
const OTHER_HOOK = `0x${"77".repeat(18)}00c0`;
const DISARMED = { UNIV4_FLUID_LIVE_ARMED: "0" };

const poolKey = (hooks = ZERO, extra = {}) => ({ currency0: USDC, currency1: WETH, fee: 500, tickSpacing: 10, hooks, ...extra });
const gatePool = (key) => {
  const k = P.v4PoolKey(key);
  return { id: k.id, hook: k.hooks, fee: k.fee };
};
const v4Route = (extra = {}, key = poolKey()) => ({
  chainId: 1, path: "UNIV4_UNLOCK", poolManager: PM, profitToken: USDC, profitTokenDecimals: 6, profitTokenPriceUsd: "1", minProfit: "1",
  steps: [
    { kind: "v4Swap", poolManager: PM, ...key, zeroForOne: true, amountSpecified: "-1000000000" },
    { kind: "v4Take", poolManager: PM, currency: USDC, to: "$EXECUTOR", amount: "6000000" },
  ],
  ...extra,
});
const fluidFlashRoute = (extra = {}) => ({
  chainId: 1, path: "FLASH_STEPS", profitToken: USDC, profitTokenDecimals: 6, profitTokenPriceUsd: "1", minProfit: "1",
  flash: { kind: "MORPHO", provider: A(0xb0), loanToken: USDC, amount: "1000000000" },
  steps: [{ kind: "fluidSwapIn", dex: A(0xf1), swap0to1: true, tokenIn: USDC, tokenOut: WETH, to: "$EXECUTOR" }],
  ...extra,
});
const sample = () => R.buildSampleOpportunities(NOW);
// the sample UniV4 opportunity with every hop on one stated pool (static 5 bp unless `key` says otherwise)
const univ4Opp = (key = poolKey(), extra = {}) => {
  const o = sample().univ4Opportunities[0];
  return { ...o, hops: o.hops.map(({ poolKeyFee, beforeSwapFeePpm, ...h }) => ({ ...h, baseLpFeePpm: 500n, poolKey: key })), ...extra };
};
// W68 dynamic bid: the bid never eats into a plan's floor, so a "gross above, net below the floor" case needs gas that
// costs more than the margin: 3 gwei x 180,000 gas over the bundle window is about $2.30 at $3,000.
const BITING_BASE_FEE = 3_000_000_000n;
const feedOf = ({ univ4 = [], spreads = [], liqs = [] }) => ({ univ4Opportunities: univ4, fluidDexSpreads: spreads, fluidVaultLiquidations: liqs, oevAuctions: [] });

const mockExecutor = (actual) => ({ to, data }) => {
  if (to !== EXECUTOR) return null;
  const sel = data.slice(0, 10);
  let minProfit;
  if (sel === E.V3_SELECTORS.executeUniV4Unlock) minProfit = E.abiDecode(["address", "bytes", "address", "uint256"], `0x${data.slice(10)}`)[3];
  else if (sel === E.V3_SELECTORS.executeFlashSteps) minProfit = E.abiDecode(["uint8", "address", "address", "uint256", `${E.STEP_TUPLE}[]`, "address", "uint256"], `0x${data.slice(10)}`)[6];
  else return { revert: E.encodeV3Error("Unauthorized()") };
  return minProfit > actual ? { revert: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [actual, minProfit]) } : { result: "0x" };
};

/** Open an armed session on `chainId` against the in-memory chain and run `fn({ live, cfg, breaker, mock, env })`. */
async function withArmed({ chainId = 1, probed = 30_000_000n, env: extraEnv = {}, baseFeeWei = 1_000_000n }, fn) {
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
      deps: { live: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] } },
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

/** One armed scan cycle over `inputs`; returns what the signer was asked to do and what left for the relays. */
const armedCycle = (opts, inputs) => withArmed(opts, async ({ live, cfg, breaker, mock }) => {
  const out = await R.runScanOnce({ env: DISARMED, config: cfg, breaker, inputs, now: () => NOW, live });
  const exec = out.status.liveExecution;
  return { exec, gate: out.status.nextgenHookOevGate.evaluations, relayed: mock.state.relayLog.length, skips: (exec.planSkips ?? []).map((s) => s.reason.split(":")[0]) };
});

// ---------------------------------------------------------------------------------------------------------------
describe("P0-1: an unlisted V4 hook never reaches the signer", () => {
  const routerCall = E.encodeFunctionCall("execute(bytes,bytes[],uint256)", ["0x10", [`0x${DELTA_HOOK.slice(2).padStart(64, "0")}`], 1_900_000_000n]);
  const routerRoute = fluidFlashRoute({ steps: [{ kind: "raw", target: A(0x9999), tokenIn: USDC, tokenOut: USDC, callData: routerCall }] });

  it("reviewer bypass 1: the hook named only in hop.poolKey.hooks fails the gate; nothing is broadcast", async () => {
    const opp = { ...sample().univ4Opportunities[0], execution: routerRoute };
    opp.hops = opp.hops.map((h) => ({ ...h, poolKey: poolKey(DELTA_HOOK) }));
    const res = await armedCycle({}, feedOf({ univ4: [opp] }));
    assert.equal(res.gate[0].hookSafetyPassed, false);
    assert.ok(res.gate[0].reasons.includes("UNVERIFIED_UNIV4_HOOK_REFUSED"));
    assert.deepEqual([res.exec.broadcast, res.relayed, res.skips], [0, 0, ["HOOK_SAFETY_FAILED"]]);
  });

  it("reviewer bypass 2: an empty hookAddress no longer masks hop.hooks", async () => {
    const opp = { ...sample().univ4Opportunities[0], execution: routerRoute };
    opp.hops = opp.hops.map((h) => ({ ...h, hookAddress: "", hooks: DELTA_HOOK }));
    const res = await armedCycle({}, feedOf({ univ4: [opp] }));
    assert.equal(res.gate[0].hookSafetyPassed, false);
    assert.deepEqual([res.exec.broadcast, res.relayed, res.skips], [0, 0, ["HOOK_SAFETY_FAILED"]]);
  });

  it("reviewer bypass 3: a raw PoolManager.donate on an unlisted pool key is decoded and refused at the route layer", async () => {
    const donate = E.encodeFunctionCall("donate((address,address,uint24,int24,address),uint256,uint256,bytes)", [[USDC, WETH, 500n, 10n, DELTA_HOOK], 1n, 1n, "0x"]);
    const route = v4Route({ steps: [
      { kind: "raw", target: PM, tokenIn: ZERO, tokenOut: ZERO, callData: donate },
      { kind: "v4Take", poolManager: PM, currency: USDC, to: "$EXECUTOR", amount: "6000000" },
    ] });
    // the gates saw a hookless pool, so only the route layer stands between this calldata and the signer
    const res = await armedCycle({}, feedOf({ univ4: [univ4Opp(poolKey(), { execution: route })] }));
    assert.equal(res.gate[0].hookSafetyPassed, true);
    assert.deepEqual([res.exec.broadcast, res.relayed, res.skips], [0, 0, ["HOOK_NOT_ALLOWLISTED"]]);
  });

  it("a candidate that touches V4 without stating its hook is refused: silent hops, and a Fluid spread with a V4 neighbour", async () => {
    const silent = { ...sample().univ4Opportunities[0], execution: v4Route() }; // the sample hops say nothing about hooks
    const spread = { ...sample().fluidDexSpreads[0], execution: fluidFlashRoute() }; // neighborVenue "univ4", no pool data
    const res = await armedCycle({}, feedOf({ univ4: [silent], spreads: [spread] }));
    for (const g of res.gate) {
      assert.equal(g.hookSafetyPassed, false, g.opportunityId);
      assert.ok(g.reasons.includes("HOOK_UNPROVEN"), JSON.stringify(g.reasons));
    }
    assert.deepEqual([res.exec.broadcast, res.relayed, res.skips], [0, 0, ["HOOK_SAFETY_FAILED", "HOOK_SAFETY_FAILED"]]);
    // a candidate the gates never evaluated is refused too, and so is a gate record without pools
    const build = (gateById) => P.buildUniv4FluidLivePlans({
      candidates: [{ opportunityId: "u1" }], feedById: new Map([["u1", { execution: v4Route() }]]), gateById,
      routes: new Map(), executorByChain: new Map([[1, EXECUTOR]]), nativeUsdMicro: 3_000_000_000n,
    });
    assert.equal(build(new Map()).skipped[0].reason, "HOOK_GATE_MISSING");
    assert.match(build(new Map([["u1", { hookSafetyPassed: true }]])).skipped[0].reason, /^V4_POOL_UNBOUND/);
    assert.equal(build(new Map([["u1", { hookSafetyPassed: true, v4Pools: [gatePool(poolKey())] }]])).plans.length, 1);
  });

  it("matrix: every hook location x every value form gives exactly the outcome the rule states", () => {
    const LISTED = DELTA_HOOK;
    const forms = {
      absent: undefined, null: null, empty: "", zero: ZERO, listed: LISTED, listedUpper: `0x${LISTED.slice(2).toUpperCase()}`,
      unlisted: OTHER_HOOK, short: "0x1234", padded: ` ${LISTED} `, number: 0, object: {},
    };
    const meaning = { absent: null, null: null, empty: null, zero: ZERO, listed: LISTED, listedUpper: LISTED, unlisted: OTHER_HOOK };
    const locations = [
      (hop, v) => ({ ...hop, hookAddress: v }), (hop, v) => ({ ...hop, hooks: v }),
      (hop, v) => ({ ...hop, poolKey: { ...hop.poolKey, hooks: v } }), (hop, v) => ({ ...hop, poolKey: { ...hop.poolKey, hookAddress: v } }),
    ];
    const expectCode = (names) => {
      if (names.some((n) => !(n in meaning))) return "HOOK_FIELD_INVALID";
      const stated = new Set(names.map((n) => meaning[n]).filter((v) => v !== null));
      return stated.size === 0 ? "HOOK_UNPROVEN" : stated.size > 1 ? "HOOK_FIELD_CONFLICT" : [...stated][0];
    };
    let cases = 0;
    const check = (hop, names) => {
      cases += 1;
      const want = expectCode(names);
      const label = `${names.join(" + ")} -> ${want}`;
      let got;
      try {
        got = P.hopHookAddress(hop);
      } catch (err) {
        got = err.code;
      }
      assert.equal(got, want, label);
      // the gate passes only a proven hookless hop or a hop whose single stated hook is on the allow-list
      const inputs = R.buildHookOevGateInputs({ opportunityId: "m", hops: [hop] }, { evalNowMs: NOW, hookAllowlist: new Set([LISTED]) });
      const passed = R.evaluateUniv4FluidWithHookOevGate({ hook: inputs.hook, revm: null, env: DISARMED }).hookSafetyPassed;
      assert.equal(passed, want === ZERO || want === LISTED, label);
    };
    // every hop carries a known static PoolKey fee (W68 round 3: an unknown fee fails the cap on its own); the matrix
    // judges the hook rule alone
    const base = { hopId: "h", venue: "univ4", poolKeyFee: 500n };
    for (const [i, a] of locations.entries()) {
      for (const [na, va] of Object.entries(forms)) {
        check(a(base, va), [na]);
        for (const b of locations.slice(i + 1)) for (const [nb, vb] of Object.entries(forms)) check(b(a(base, va), vb), [na, nb]);
      }
    }
    assert.equal(cases, 4 * 11 + 6 * 11 * 11);
  });

  it("route layer: every PoolManager function that takes a PoolKey is decoded; undecodable V4 calls are refused; other targets are untouched", () => {
    // selectors pinned as literals: keccak256 of the signatures in v4-core IPoolManager / IProtocolFees (commit bea7f6d1)
    assert.deepEqual(P.POOL_MANAGER_KEY_FUNCTIONS.map((sig) => [sig.split("(")[0], S.functionSelector(sig)]), [
      ["initialize", "0x6276cbbe"], ["modifyLiquidity", "0x5a6bcfda"], ["swap", "0xf3cd914c"], ["donate", "0x234266d7"],
      ["updateDynamicLPFee", "0x52759651"], ["setProtocolFee", "0x7e87ce7d"],
    ]);
    const KEY = "(address,address,uint24,int24,address)";
    const key = (hooks) => [USDC, WETH, 500n, 10n, hooks];
    const callsWith = (hooks) => [
      E.encodeFunctionCall(`initialize(${KEY},uint160)`, [key(hooks), 1n << 96n]),
      E.encodeFunctionCall(`modifyLiquidity(${KEY},(int24,int24,int256,bytes32),bytes)`, [key(hooks), [-10n, 10n, 1n, `0x${"00".repeat(32)}`], "0x"]),
      E.encodeFunctionCall(`swap(${KEY},(bool,int256,uint160),bytes)`, [key(hooks), [true, -1n, E.V4_MIN_SQRT_PRICE_LIMIT], "0x"]),
      E.encodeFunctionCall(`donate(${KEY},uint256,uint256,bytes)`, [key(hooks), 1n, 1n, "0x"]),
      E.encodeFunctionCall(`updateDynamicLPFee(${KEY},uint24)`, [key(hooks), 100n]),
      E.encodeFunctionCall(`setProtocolFee(${KEY},uint24)`, [key(hooks), 0n]),
    ];
    const raw = (target, callData) => ({ kind: "raw", target, tokenIn: ZERO, tokenOut: ZERO, callData });
    const judge = (steps, { gate = [gatePool(poolKey())], allow, poolManager = PM, v4Contracts } = {}) => {
      try {
        P.assertRouteV4Pools({ poolManager, steps }, { executor: EXECUTOR, hookAllowlist: allow, gatePools: gate, v4Contracts });
        return "OK";
      } catch (err) {
        return err.code;
      }
    };
    for (const [i, callData] of callsWith(DELTA_HOOK).entries()) {
      // sent to the PoolManager, and sent anywhere else: the selector alone makes it a V4 pool call
      for (const target of [PM, A(0x7777)]) {
        assert.equal(judge([raw(target, callData)], { gate: [gatePool(poolKey(DELTA_HOOK))] }), "HOOK_NOT_ALLOWLISTED", `${P.POOL_MANAGER_KEY_FUNCTIONS[i]} -> ${target}`);
        assert.equal(judge([raw(target, callData)], { gate: [gatePool(poolKey(DELTA_HOOK))], allow: new Set([DELTA_HOOK]) }), "OK");
      }
      assert.equal(judge([raw(PM, callsWith(ZERO)[i])]), "OK", "a hookless pool the gates evaluated");
      assert.equal(judge([raw(PM, `${callData.slice(0, 10 + 64 * 4)}`)]), "V4_CALL_UNDECODABLE", "truncated PoolKey");
    }
    // the executor patches a live amount into the calldata at patchOffset: a hookless key whose hooks word (byte 132)
    // would be overwritten at run time with amountIn = the unlisted hook is not a hookless call
    const patched = (patchOffset) => ({ ...raw(PM, callsWith(ZERO)[2]), tokenIn: USDC, amountIn: BigInt(DELTA_HOOK).toString(), patchOffset });
    for (const offset of [4, 36, 68, 100, 132, 163]) assert.equal(judge([patched(offset)]), "V4_CALL_UNDECODABLE", `patchOffset ${offset}`);
    assert.equal(judge([patched(196)]), "OK", "patching amountSpecified, past the PoolKey, is an ordinary live amount");
    // the PoolManager's accounting calls carry no pool; anything else sent to it is refused
    const keyless = [E.encodeFunctionCall("sync(address)", [USDC]), E.encodeFunctionCall("take(address,address,uint256)", [USDC, EXECUTOR, 1n]), E.encodeFunctionCall("settle()", [])];
    assert.equal(judge(keyless.map((c) => raw(PM, c)), { gate: [] }), "OK");
    assert.equal(judge([raw(PM, E.encodeFunctionCall("transfer(address,uint256,uint256)", [EXECUTOR, 1n, 1n]))], { gate: [] }), "V4_CALL_UNDECODABLE");
    assert.equal(judge([raw(PM, E.encodeFunctionCall("unlock(bytes)", ["0x"]))], { gate: [] }), "V4_CALL_UNDECODABLE");
    // Uniswap's router entry points, whatever address they are sent to
    assert.deepEqual(["execute(bytes,bytes[],uint256)", "execute(bytes,bytes[])", "modifyLiquidities(bytes,uint256)", "unlock(bytes)"].map(S.functionSelector),
      ["0x3593564c", "0x24856bc3", "0xdd46508f", "0x48c89491"]);
    assert.equal(judge([raw(A(0x9999), routerCall)], { gate: [] }), "V4_CALL_UNDECODABLE");
    assert.equal(judge([raw(A(0x9999), E.encodeFunctionCall("modifyLiquidities(bytes,uint256)", ["0x", 1n]))], { gate: [] }), "V4_CALL_UNDECODABLE");
    // an owner-declared V4 contract (third-party router, fork) with a selector of its own
    const custom = raw(A(0x8888), E.encodeFunctionCall("zap(uint256)", [1n]));
    assert.equal(judge([custom], { gate: [], v4Contracts: new Set([A(0x8888)]) }), "V4_CALL_UNDECODABLE");
    assert.equal(judge([custom], { gate: [] }), "OK", "a raw step to a non-V4 target is unaffected");
    assert.equal(judge([{ kind: "fluidSwapIn", dex: A(0xf1), swap0to1: true, tokenIn: USDC, tokenOut: WETH, to: EXECUTOR }], { gate: [], poolManager: undefined }), "OK");
    // the pools must match both ways: a V4 hop the route never swaps, and a swap the gates never saw
    assert.equal(judge(keyless.map((c) => raw(PM, c))), "ROUTE_POOL_MISMATCH");
    assert.equal(judge([raw(PM, callsWith(ZERO)[2])], { gate: [] }), "ROUTE_POOL_MISMATCH");
  });

  it("positive: a hook on that chain's allow-list is accepted, and the healthy hookless paths still reach the signer", async () => {
    const listed = await armedCycle({ env: { UNIV4_FLUID_HOOK_ALLOWLIST_1: DELTA_HOOK } },
      feedOf({ univ4: [univ4Opp(poolKey(DELTA_HOOK), { execution: v4Route({}, poolKey(DELTA_HOOK)) })] }));
    assert.equal(listed.gate[0].hookSafetyPassed, true);
    assert.equal(listed.exec.broadcast, 1, JSON.stringify(listed.exec));
    const arb = await armedCycle({}, feedOf({ univ4: [univ4Opp(poolKey(), { execution: v4Route() })] }));
    assert.equal(arb.exec.broadcast, 1, "hookless Ethereum V4 arbitrage");
    assert.ok(arb.relayed > 0);
    const spread = await armedCycle({}, feedOf({ spreads: [{ ...sample().fluidDexSpreads[0], neighborVenue: "univ3", execution: fluidFlashRoute() }] }));
    assert.equal(spread.exec.broadcast, 1, "Fluid arbitrage against a non-V4 neighbour");
    // a Fluid spread whose neighbour IS a V4 pool states that pool; the route swaps it inside the unlock
    const neighbour = { ...sample().fluidDexSpreads[0], neighborPoolKey: poolKey(), execution: v4Route({ steps: [
      { kind: "fluidSwapIn", dex: A(0xf1), swap0to1: true, tokenIn: USDC, tokenOut: WETH, amountIn: "1000000000", to: "$EXECUTOR" },
      ...v4Route().steps,
    ] }) };
    const viaV4 = await armedCycle({}, feedOf({ spreads: [neighbour] }));
    assert.equal(viaV4.exec.broadcast, 1, JSON.stringify(viaV4.exec));
    const liq = await armedCycle({}, feedOf({ liqs: [{ ...sample().fluidVaultLiquidations[0], execution: fluidFlashRoute() }] }));
    assert.equal(liq.exec.broadcast, 1, "Fluid liquidation");
  });
});

// ---------------------------------------------------------------------------------------------------------------
describe("P1-4: the allow-list is per chain, and the gates' pools are the route's pools", () => {
  it("a hook reviewed on one chain is not honoured on another; the old chain-agnostic variable is ignored", async () => {
    const hooked = (chainId) => feedOf({ univ4: [univ4Opp(poolKey(DELTA_HOOK), { execution: v4Route({ chainId }, poolKey(DELTA_HOOK)) })] });
    // Avalanche is a chain this bot may execute on, so only the allow-list decides here
    const otherChain = await armedCycle({ chainId: 43114, env: { UNIV4_FLUID_HOOK_ALLOWLIST_1: DELTA_HOOK } }, hooked(43114));
    assert.equal(otherChain.gate[0].hookSafetyPassed, false);
    assert.deepEqual([otherChain.exec.broadcast, otherChain.relayed], [0, 0]);
    const sameChain = await armedCycle({ chainId: 43114, env: { UNIV4_FLUID_HOOK_ALLOWLIST_43114: DELTA_HOOK } }, hooked(43114));
    assert.equal(sameChain.exec.broadcast, 1, JSON.stringify(sameChain.exec));
    const legacy = await armedCycle({ env: { UNIV4_FLUID_HOOK_ALLOWLIST: DELTA_HOOK } }, hooked(1));
    assert.deepEqual([legacy.gate[0].hookSafetyPassed, legacy.exec.broadcast, legacy.relayed], [false, 0, 0]);
    // a gate that passed on chain 1's list does not carry the route to another chain's executor
    const built = P.buildUniv4FluidLivePlans({
      candidates: [{ opportunityId: "u1" }], feedById: new Map([["u1", { execution: v4Route({ chainId: 43114 }, poolKey(DELTA_HOOK)) }]]),
      gateById: new Map([["u1", { hookSafetyPassed: true, v4Pools: [gatePool(poolKey(DELTA_HOOK))] }]]), routes: new Map(),
      executorByChain: new Map([[1, EXECUTOR], [43114, EXECUTOR]]), nativeUsdMicro: 3_000_000_000n, hookAllowlists: new Map([[1, new Set([DELTA_HOOK])]]),
    });
    assert.match(built.skipped[0].reason, /^HOOK_NOT_ALLOWLISTED/);
    assert.throws(() => P.parseChainAddressLists({ UNIV4_FLUID_HOOK_ALLOWLIST_0x1: DELTA_HOOK }), /invalid chain id/);
    assert.throws(() => P.parseChainAddressLists({ UNIV4_FLUID_HOOK_ALLOWLIST_1: ZERO }), /invalid address/);
  });

  it("reviewer case: gates saw a static 5 bp pool, the calldata swaps a dynamic-fee hooked pool -> refused", async () => {
    const dynamic = poolKey(DELTA_HOOK, { fee: 0x800000, tickSpacing: 60 });
    const res = await armedCycle({ env: { UNIV4_FLUID_HOOK_ALLOWLIST_1: DELTA_HOOK } },
      feedOf({ univ4: [univ4Opp(poolKey(), { execution: v4Route({}, dynamic) })] }));
    assert.equal(res.gate[0].hookSafetyPassed, true, "the gates only ever saw the hookless pool");
    assert.deepEqual([res.exec.broadcast, res.relayed, res.skips], [0, 0, ["ROUTE_POOL_MISMATCH"]]);
    // same currencies and hook, another fee tier: a different PoolId
    const tier = await armedCycle({}, feedOf({ univ4: [univ4Opp(poolKey(), { execution: v4Route({}, poolKey(ZERO, { fee: 3000, tickSpacing: 60 })) })] }));
    assert.deepEqual([tier.exec.broadcast, tier.skips], [0, ["ROUTE_POOL_MISMATCH"]]);
    // a hop tied to its pool only by a bytes32 id: the fee it declares must be the fee of the key that hashes to it
    const id = P.v4PoolKey(poolKey()).id;
    assert.throws(() => P.assertRouteV4Pools(v4Route(), { executor: EXECUTOR, gatePools: [{ id, hook: ZERO, fee: 3000n }] }), { code: "ROUTE_POOL_MISMATCH" });
    assert.throws(() => P.assertRouteV4Pools(v4Route(), { executor: EXECUTOR, gatePools: [{ id, hook: DELTA_HOOK, fee: 500n }] }), { code: "ROUTE_POOL_MISMATCH" });
    // W68 round 3 (P1): a gated pool with no known fee is no longer waved through; the exact fee binds it
    assert.throws(() => P.assertRouteV4Pools(v4Route(), { executor: EXECUTOR, gatePools: [{ id, hook: ZERO, fee: null }] }), { code: "V4_POOL_FEE_UNKNOWN" });
    assert.doesNotThrow(() => P.assertRouteV4Pools(v4Route(), { executor: EXECUTOR, gatePools: [{ id, hook: ZERO, fee: 500n }] }));
  });

  it("hydration: the declared PoolKey fee must agree with the pool id and with slot0 on a static pool", async () => {
    const slot0 = (lpFee) => asQuorumRpc({ multicall3: async () => [
      { success: true, returnData: `0x${RS.padUint256(1n << 96n)}${RS.padUint256(0n)}${RS.padUint256(0n)}${RS.padUint256(lpFee)}` },
      { success: true, returnData: `0x${RS.padUint256(10n ** 24n)}` },
    ] }, { timestampS: BigInt(NOW / 1000), answerPoolManager: true });
    const id = P.v4PoolKey(poolKey()).id;
    const hydrate = async (hop, lpFee) => (await R.hydrateUniV4OpportunitiesFromMulticall({
      rpc: slot0(lpFee), stateViewAddress: A(0x3333), opportunities: [{ opportunityId: "o", hops: [{ hopId: "h", venue: "univ4", ...hop }] }], nowMs: NOW, env: DISARMED,
    })).opportunities[0];
    assert.equal((await hydrate({ poolId: id, poolKey: poolKey() }, 500n)).onChainHydrationError, undefined, "consistent key, id and slot0");
    assert.equal((await hydrate({ poolId: id, poolKey: poolKey() }, 3000n)).onChainHydrationError, "POOL_KEY_FEE_SLOT0_MISMATCH");
    assert.equal((await hydrate({ poolId: id, poolKey: { fee: 100n }, hookAddress: ZERO }, 500n)).onChainHydrationError, "POOL_KEY_FEE_SLOT0_MISMATCH");
    assert.equal((await hydrate({ poolId: id, poolKey: poolKey(ZERO, { fee: 3000 }) }, 3000n)).onChainHydrationError, "POOL_KEY_ID_MISMATCH");
    assert.equal((await hydrate({ poolId: id, poolKey: { fee: 500n }, poolKeyFee: 3000n, hookAddress: ZERO }, 500n)).onChainHydrationError, "POOL_KEY_FEE_CONFLICT");
    assert.equal((await hydrate({ poolId: id, poolKey: { fee: 0x800001n }, hookAddress: DELTA_HOOK, beforeSwapFeePpm: 100n }, 100n)).onChainHydrationError, "POOL_KEY_FEE_INVALID");
  });
});

// ---------------------------------------------------------------------------------------------------------------
describe("P1-3: the USD floors fail closed", () => {
  it("a non-positive floor is refused at configuration, for each of the three engines", () => {
    for (const name of ["UNIV4_MIN_PROFIT_USD", "FLUID_ARB_MIN_PROFIT_USD", "FLUID_LIQ_MIN_PROFIT_USD"]) {
      for (const bad of ["0", "0.00", "0.000000"]) {
        assert.throws(() => R.loadRunnerConfig({ ...DISARMED, [name]: bad }), new RegExp(`${name} must be a positive USD amount`), `${name}=${bad}`);
      }
      for (const bad of ["-1", "0.0000001", "abc"]) assert.throws(() => R.loadRunnerConfig({ ...DISARMED, [name]: bad }), `${name}=${bad}`);
    }
    const cfg = R.loadRunnerConfig({ ...DISARMED, UNIV4_MIN_PROFIT_USD: "0.25", FLUID_ARB_MIN_PROFIT_USD: "0.000001" });
    assert.deepEqual([cfg.univ4Config, cfg.fluidArbConfig, cfg.fluidLiqConfig].map((c) => c.minNetProfitUsdMicros), [250_000n, 1n, 5_000_000n]);
  });

  it("an armed start whose USD floors cannot be converted is refused (UNIV4_FLUID_NATIVE_USD ships blank)", async () => {
    await assert.rejects(withArmed({ env: { UNIV4_FLUID_NATIVE_USD: "" } }, async () => "opened"), { code: "USD_FLOOR_UNCONVERTIBLE" });
    assert.equal(await withArmed({ env: { UNIV4_FLUID_NATIVE_USD: "", UNIV4_FLUID_NATIVE_USD_1: "3000" } }, async () => "opened"), "opened");
    // through the CLI entry point: exit 2 before any scan, nothing sent
    const dir = tempDir();
    const mock = createMockEvm({ executor: EXECUTOR, onCall: mockExecutor(30_000_000n) });
    const prev = process.exitCode;
    try {
      const env = {
        ...armedEnv("UNIV4_FLUID", { keyFile: writeKeyFile(dir), executor: EXECUTOR }),
        UNIV4_FLUID_LIVE_RPC_URLS_1: `${RPC_URL},${RPC_URL_B}`,
        UNIV4_FLUID_STATE_DIR: dir,
      };
      const res = await R.main(["--once"], env, { inputs: feedOf({ univ4: [univ4Opp(poolKey(), { execution: v4Route() })] }), now: () => NOW,
        live: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] } });
      assert.equal(res.exitCode, 2);
      assert.match(res.error, /LIVE_ARMED_REFUSED: live preflight failed \(USD_FLOOR_UNCONVERTIBLE/);
      assert.equal(mock.state.relayLog.length, 0);
    } finally {
      process.exitCode = prev;
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("each plan is held to its own engine's floor on the probed profit: $1.80 net signs an arbitrage ($1.50) and refuses a liquidation ($5)", async () => {
    const liq = () => ({ ...sample().fluidVaultLiquidations[0], execution: fluidFlashRoute() });
    const arb = () => univ4Opp(poolKey(), { execution: v4Route() });
    // $4.00 probed -> $3.60 guaranteed -> about $1.80 after the priority bid
    const liqThin = await armedCycle({ probed: 4_000_000n }, feedOf({ liqs: [liq()] }));
    assert.deepEqual([liqThin.exec.broadcast, liqThin.relayed, liqThin.exec.results[0].outcome], [0, 0, "UNPROFITABLE"]);
    const arbThin = await armedCycle({ probed: 4_000_000n }, feedOf({ univ4: [arb()] }));
    assert.equal(arbThin.exec.broadcast, 1, JSON.stringify(arbThin.exec));
    // $6.50 probed -> $5.85 guaranteed (above the $5 floor before costs) -> below it after gas at a 3 gwei base fee
    // (W68 dynamic bid: the bid shrinks to keep the floor, so gas must bite): the signer's own net check, answering
    // with the liquidation's floor, refuses it; $12 is a healthy liquidation
    const liqNet = await armedCycle({ probed: 6_500_000n, baseFeeWei: BITING_BASE_FEE }, feedOf({ liqs: [liq()] }));
    assert.deepEqual([liqNet.exec.broadcast, liqNet.relayed], [0, 0]);
    assert.match(liqNet.exec.results[0].reason, /^NET_BELOW_MIN: [1-9]\d+$/);
    const liqOk = await armedCycle({ probed: 12_000_000n }, feedOf({ liqs: [liq()] }));
    assert.equal(liqOk.exec.broadcast, 1, JSON.stringify(liqOk.exec));
  });

  it("one cycle, both engines: a plan's floor never leaks to the next plan, in either order", async () => {
    const ranked = (route, wei) => ({ ...route, expectedProfitWei: wei });
    const liq = (wei) => ({ ...sample().fluidVaultLiquidations[0], execution: ranked(fluidFlashRoute(), wei) });
    const arb = (wei, extra = {}) => univ4Opp(poolKey(), { execution: ranked(v4Route(extra), wei) });
    // liquidation first (higher rank): refused under $5; the arbitrage after it is signed under its own $1.50
    const liqFirst = await armedCycle({ probed: 6_500_000n, baseFeeWei: BITING_BASE_FEE }, feedOf({ univ4: [arb("3000000000000000")], liqs: [liq("3000000000000001")] }));
    assert.deepEqual(liqFirst.exec.results.map((r) => [r.source, r.outcome]), [["fluid", "UNPROFITABLE"], ["univ4", "BROADCAST"]]);
    // arbitrage first, stopped by its own route floor after it named its $1.50: the liquidation is still held to $5
    const arbFirst = await armedCycle({ probed: 6_500_000n, baseFeeWei: BITING_BASE_FEE }, feedOf({ univ4: [arb("3000000000000001", { minProfit: "20000000" })], liqs: [liq("3000000000000000")] }));
    assert.deepEqual(arbFirst.exec.results.map((r) => [r.source, r.outcome]), [["univ4", "UNPROFITABLE"], ["fluid", "UNPROFITABLE"]]);
    assert.match(arbFirst.exec.results[1].reason, /^NET_BELOW_MIN/);
    assert.deepEqual([arbFirst.exec.broadcast, arbFirst.relayed], [0, 0]);
  });
});

// ---------------------------------------------------------------------------------------------------------------
describe("P1-1 / P1-2: no plan is forwarded on a chain with a separate L1 data fee", () => {
  it("chain ids are strict safe integers and only the listed chains may execute", () => {
    assert.deepEqual([...P.NO_L1_DATA_FEE_CHAIN_IDS].sort((a, b) => a - b), [1, 999, 43114, 11155111]);
    for (const ok of [1, 999, 43114, 11155111]) assert.equal(P.executionChainProblem(ok), null);
    for (const rollup of [10, 130, 8453, 42161, 59144, 534352, 5000]) assert.equal(P.executionChainProblem(rollup), "L2_L1_DATA_FEE_UNACCOUNTED");
    for (const bad of [true, [1], "1", "0x1", 1.5, 0, -1, null, undefined, 2 ** 60, 1n]) assert.equal(P.executionChainProblem(bad), "CHAIN_ID_INVALID", String(bad));
    assert.deepEqual([1, "1", "8453"].map(P.strictChainId), [1, 1, 8453]);
    for (const bad of [true, [1], "0x1", " 1", "01", 1.5, 0, null, 1n]) assert.equal(P.strictChainId(bad), null, String(bad));
  });

  it("armed on Base, Arbitrum or an unknown chain: a static route never reaches the signer, whatever it declares", async () => {
    for (const chainId of [8453, 42161, 5000]) {
      for (const extra of [{}, { l1DataFeeWei: "0" }, { l1DataFeeWei: "800000000000000" }]) {
        const res = await armedCycle({ chainId, probed: 30_000_000n }, feedOf({ univ4: [univ4Opp(poolKey(), { execution: v4Route({ chainId, ...extra }) })] }));
        assert.deepEqual([res.exec.planned, res.exec.broadcast, res.relayed, res.skips], [0, 0, 0, ["L2_L1_DATA_FEE_UNACCOUNTED"]], `${chainId} ${JSON.stringify(extra)}`);
      }
    }
    // a route that lies about its chain in a form Number() would accept is refused, not coerced
    for (const chainId of [true, [1], "0x1"]) {
      const res = await armedCycle({}, feedOf({ univ4: [univ4Opp(poolKey(), { execution: v4Route({ chainId }) })] }));
      assert.deepEqual([res.exec.broadcast, res.relayed, res.skips], [0, 0, ["CHAIN_ID_INVALID"]], String(chainId));
    }
  });

  it("armed on Base: a discovery plan is dropped at the last point the bot controls, with the reason in the skip list", async () => {
    const oppId = "fluid-spread:8453:leg1:leg2";
    const route = {
      chainId: 8453, path: "FLASH_STEPS", profitToken: USDC, minProfit: "1", profitTokenDecimals: 6, profitTokenPriceUsd: "1", l1DataFeeWei: "0",
      flash: { amount: "FROM_PLAN", kind: "FROM_SOURCE", provider: "FROM_SOURCE", loanToken: USDC },
      steps: [{ kind: "fluidSwapIn", dex: A(0xf1), swap0to1: true, tokenIn: USDC, tokenOut: WETH, amountIn: "FROM_BORROW", amountOutMin: "FROM_LEG_0_OUT", to: "$EXECUTOR" }],
    };
    const bindArgs = (chainId) => ({
      scan: { chainId, baseFeePerGasWei: 10_000_000n }, config: { gasUnits: "200000", l1DataFeeWei: "0" },
      candidate: { opportunityId: oppId, legs: [{ venue: "fluid" }] }, amounts: [10_000_000n, 40_000_000n],
      sized: { source: { kind: "MORPHO", provider: A(0xb0), token: USDC }, borrowAmount: 10_000_000n, grossProfitWei: 10n ** 16n,
        netProfitWei: 9n * 10n ** 15n, priorityBidWei: 4n * 10n ** 15n, priorityFeePerGasWei: 10_000_000n },
    });
    const routesEnv = (chainId) => ({ UNIV4_FLUID_EXECUTION_ROUTES_JSON: JSON.stringify({ [oppId]: { ...route, chainId } }) });
    await withArmed({ chainId: 8453, probed: 4_000_000n, baseFeeWei: 10_000_000n, env: routesEnv(8453) }, async ({ live, mock }) => {
      const plan = live.bindDiscoveryPlan(bindArgs(8453));
      assert.equal("l1Fee" in plan, false, "the plan carries no bot-level data fee");
      const exec = await live.execute({ candidates: [], feedById: new Map(), gateById: new Map(), discoveryPlans: [plan] });
      assert.deepEqual([exec.planned, exec.broadcast, mock.state.relayLog.length], [0, 0, 0]);
      assert.deepEqual(exec.planSkips, [{ id: plan.id, reason: "L2_L1_DATA_FEE_UNACCOUNTED" }]);
      assert.equal(live.session.statusFields().liveSigner.stats.attempted, 0, "the signer was never asked");
      // a plan object claiming a chain in any other form is refused the same way
      const forged = await live.execute({ candidates: [], feedById: new Map(), gateById: new Map(), discoveryPlans: [{ ...plan, chainId: "1" }, { ...plan, chainId: true }] });
      assert.deepEqual([forged.planned, forged.planSkips.map((s) => s.reason)], [0, ["CHAIN_ID_INVALID", "CHAIN_ID_INVALID"]]);
    });
    // the same discovery plan on Ethereum is forwarded and signed
    await withArmed({ probed: 30_000_000n, baseFeeWei: 10_000_000n, env: routesEnv(1) }, async ({ live, mock }) => {
      const exec = await live.execute({ candidates: [], feedById: new Map(), gateById: new Map(), discoveryPlans: [live.bindDiscoveryPlan(bindArgs(1))] });
      assert.equal(exec.broadcast, 1, JSON.stringify(exec));
      assert.ok(mock.state.relayLog.length > 0);
    });
  });

  it("disarmed scanning on a rollup is unchanged: candidates are still found, gated and reported", async () => {
    const dir = tempDir();
    try {
      const cfg = R.loadRunnerConfig({ ...DISARMED, UNIV4_FLUID_STATE_DIR: dir });
      const out = await R.runScanOnce({ env: DISARMED, config: cfg, now: () => NOW,
        inputs: feedOf({ univ4: [univ4Opp(poolKey(), { chain: "base", execution: v4Route({ chainId: 8453 }) })] }) });
      assert.equal(out.univ4Summary.executableCount, 1);
      assert.equal(out.status.nextgenHookOevGate.evaluations[0].hookSafetyPassed, true);
      assert.deepEqual([out.status.mode, out.status.broadcastsAttempted], ["DRY_RUN_SIMULATION_ONLY", 0]); // W69: the shared EVM mode values
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});

// ---------------------------------------------------------------------------------------------------------------
describe("P2-1: one poisoned candidate never throws out of the scan cycle", () => {
  const head = async () => ({ blockNumber: 100n, timestampS: 1_800_000_000n, timestampMs: BigInt(NOW), baseFeePerGasWei: 10n, gasLimit: 30_000_000n });
  const stateRpc = (lpFee) => asQuorumRpc({ getLatestBlockSummary: head, multicall3: async () => [
    { success: true, returnData: `0x${RS.padUint256(1n << 96n)}${RS.padUint256(0n)}${RS.padUint256(0n)}${RS.padUint256(lpFee)}` },
    { success: true, returnData: `0x${RS.padUint256(10n ** 24n)}` },
  ] }, { blockNumber: 100n, timestampS: 1_800_000_000n, baseFeeWei: 10n, answerPoolManager: true });
  const dynHop = (fee) => (h) => ({ ...h, onChainPoolId: `0x${"dd".repeat(32)}`, poolKey: { fee: 0x800000n }, poolKeyFee: undefined, hookAddress: DELTA_HOOK, beforeSwapFeePpm: fee });
  const scan = async ({ poisoned, rpc = null, extra = {} }) => {
    const dir = tempDir();
    try {
      const cfg = R.loadRunnerConfig({ ...DISARMED, UNIV4_FLUID_STATE_DIR: dir, UNIV4_STATE_VIEW_ADDRESS: A(0x3333) });
      return await R.runScanOnce({ env: DISARMED, config: cfg, rpc, now: () => NOW, inputs: feedOf({ univ4: [sample().univ4Opportunities[0], poisoned], ...extra }) });
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  };
  const healthyPlanned = (out) => out.univ4Summary.results.find((r) => r.opportunityId === "sample-univ4-v4hook-3hop").executable;
  const rowOf = (out, id) => out.univ4Summary.results.find((r) => r.opportunityId === id);

  it("reviewer case: a pool paused at a 100% LP fee skips that candidate; the healthy one is still planned", async () => {
    const o = sample().univ4Opportunities[0];
    const out = await scan({ rpc: stateRpc(1_000_000n), poisoned: { ...o, opportunityId: "dyn-100pct", hops: [dynHop(500n)(o.hops[0]), o.hops[1]] } });
    assert.equal(healthyPlanned(out), true);
    assert.deepEqual([rowOf(out, "dyn-100pct").executable, rowOf(out, "dyn-100pct").skipReason], [false, "POOL_PAUSED_LP_FEE_100PCT"]);
  });

  it("reviewer case: a feed fee carrying the override flag (0x400000) is read masked at every stage", async () => {
    const o = sample().univ4Opportunities[0];
    const out = await scan({ rpc: stateRpc(400n), poisoned: { ...o, opportunityId: "dyn-override", hops: [dynHop(0x400000n | 900n)(o.hops[0]), o.hops[1]] } });
    assert.equal(healthyPlanned(out), true);
    assert.equal(rowOf(out, "dyn-override").executable, true, "900 ppm after the override flag is stripped");
    // LPFeeLibrary constants: DYNAMIC 0x800000, OVERRIDE 0x400000, REMOVE_OVERRIDE_MASK 0xBFFFFF, MAX_LP_FEE 1_000_000
    assert.equal(R.hopHookFeePpm({ beforeSwapFeePpm: 0x400000n | 900n }), 900n);
    assert.equal(R.hopHookFeePpm({ beforeSwapFeeBps: 30n }), 3000n);
    assert.equal(R.hopHookFeePpm({}), null);
    for (const bad of [1_000_000n, 0x400000n | 1_000_000n, 0x800000n | 900n, 0xc00000n | 900n, -1n, 1n << 24n]) {
      assert.throws(() => R.hopHookFeePpm({ beforeSwapFeePpm: bad }), { code: "HOOK_FEE_INVALID_OR_POOL_PAUSED" }, String(bad));
    }
    const gate = R.buildHookOevGateInputs({ hops: [{ hookAddress: DELTA_HOOK, beforeSwapFeePpm: 1_000_000n }] }, { evalNowMs: NOW, hookAllowlist: new Set([DELTA_HOOK]) });
    assert.deepEqual([gate.hookProblem, gate.hook.dynamicHookFeeBp], ["HOOK_FEE_INVALID_OR_POOL_PAUSED", 10_000n]);
  });

  it("malformed rows of any engine are rejected one by one with a reason; every healthy row is still planned", async () => {
    const o = sample().univ4Opportunities[0];
    const paused = { ...o, opportunityId: "feed-100pct", hops: [{ ...o.hops[0], beforeSwapFeePpm: 1_000_000n }, o.hops[1]] }; // not hydrated: the scanner throws
    const badSpread = { ...sample().fluidDexSpreads[0], opportunityId: "bad-spread", neighborVenue: "sushi" };
    const out = await scan({ poisoned: paused, extra: { spreads: [badSpread, sample().fluidDexSpreads[0]], liqs: sample().fluidVaultLiquidations } });
    assert.equal(healthyPlanned(out), true);
    assert.match(rowOf(out, "feed-100pct").skipReason, /^CANDIDATE_REJECTED: effective LP fee ppm/);
    assert.deepEqual(out.status.rejectedCandidates.map((r) => [r.opportunityId, r.engine]), [["feed-100pct", "univ4"], ["bad-spread", "fluid_spread"]]);
    assert.deepEqual([out.fluidSummary.spreadScannedCount, out.fluidSummary.executableCount], [1, 2], "the healthy spread and liquidation");
    // hops that cannot even be read (a hook that is not an address, a fee that is not a number) fail their own row
    const junk = { ...o, opportunityId: "junk", hops: [{ ...dynHop("abc")(o.hops[0]), hookAddress: 7 }, o.hops[1]] };
    const hydrated = await scan({ rpc: stateRpc(400n), poisoned: junk });
    assert.equal(healthyPlanned(hydrated), true);
    assert.match(rowOf(hydrated, "junk").skipReason, /^HOP_MALFORMED_/);
  });
});

// ---------------------------------------------------------------------------------------------------------------
describe("P2-2: one block per hydration, and a failover client that cannot settle on a wrong chain", () => {
  const twoHop = (hop0Pool, hop1Pool) => ({
    ...sample().univ4Opportunities[0], opportunityId: "target", settlementToken: "USDC",
    hops: [
      { hopId: "h0", poolId: hop0Pool, venue: "univ4", tokenIn: "USDC", tokenOut: "WETH", token0Decimals: 18, token1Decimals: 18, zeroForOne: true, poolKey: { fee: 500n }, hookAddress: ZERO },
      { hopId: "h1", poolId: hop1Pool, venue: "univ4", tokenIn: "WETH", tokenOut: "USDC", token0Decimals: 18, token1Decimals: 18, zeroForOne: true, poolKey: { fee: 500n }, hookAddress: ZERO },
    ],
  });
  // a chain that moves between two reads: block HASH_64 prices at 1.0, anything read at "latest" after it at 4.0
  const HASH_64 = `0x${"64".repeat(32)}`;
  const PIN_64 = { blockHash: HASH_64, requireCanonical: true };
  const movingChain = ({ headFails = false } = {}) => {
    const tags = [];
    const callsByHost = new Map();
    const fetchImpl = async (url, init) => {
      const req = JSON.parse(init.body);
      const reply = (result) => ({ status: 200, text: async () => JSON.stringify({ jsonrpc: "2.0", id: req.id, result }) });
      if (req.method === "eth_chainId") return reply("0x1");
      if (req.method === "eth_getBlockByNumber") {
        if (headFails) return { status: 200, text: async () => JSON.stringify({ jsonrpc: "2.0", id: req.id, error: { code: -32000, message: "head unavailable" } }) };
        return reply({ number: "0x64", hash: HASH_64, timestamp: "0x6b49d200", baseFeePerGas: "0x1", gasLimit: "0x1c9c380" });
      }
      const host = new URL(url).hostname;
      const nth = callsByHost.get(host) ?? 0;
      callsByHost.set(host, nth + 1);
      if (host === "rpc-a.good.invalid") tags.push(req.params[1]);
      await new Promise((r) => setImmediate(r));
      const [calls] = E.abiDecode(["(address,bool,bytes)[]"], `0x${req.params[0].data.slice(10)}`);
      const pinned = req.params[1]?.blockHash === HASH_64 && req.params[1]?.requireCanonical === true;
      const sqrtP = pinned || nth === 0 ? 1n << 96n : 2n << 96n;
      const hdr = {
        [MC3.getChainId]: `0x${RS.padUint256(1n)}`,
        [MC3.getBlockNumber]: `0x${RS.padUint256(0x64n)}`,
        [MC3.getCurrentBlockTimestamp]: `0x${RS.padUint256(0x6b49d200n)}`,
        [MC3.getBasefee]: `0x${RS.padUint256(1n)}`,
      };
      return reply(E.abiEncode(["(bool,bytes)[]"], [calls.map(([, , cd]) => {
        const lower = cd.toLowerCase();
        if (hdr[lower]) return [true, hdr[lower]];
        if (lower === "0xdc4c90d3") return [true, `0x${RS.padAddress(FLUID_VAULT_REGISTRY[1].manager)}`];
        if (lower.startsWith("0xc815641c")) return [true, `0x${RS.padUint256(sqrtP)}${RS.padUint256(0n)}${RS.padUint256(0n)}${RS.padUint256(500n)}`];
        return [true, `0x${RS.padUint256(10n ** 24n)}`];
      })]));
    };
    return {
      tags,
      rpc: RS.makeFailoverReadOnlyRpc(["https://rpc-a.good.invalid", "https://rpc-b.good.invalid"], { fetchImpl, retries: 0 }),
    };
  };
  const ids = Array.from({ length: 101 }, (_, i) => `0x${(i + 1).toString(16).padStart(64, "0")}`);
  const mixedFeed = () => feedOf({ univ4: [
    ...ids.slice(0, 100).map((pid, i) => ({ ...twoHop(pid, pid), opportunityId: `filler-${i}` })),
    twoHop(ids[0], ids[100]), // its two pools land in different multicall chunks
  ] });
  const run = async (chain) => {
    const dir = tempDir();
    try {
      const cfg = R.loadRunnerConfig({ ...DISARMED, UNIV4_FLUID_STATE_DIR: dir, UNIV4_STATE_VIEW_ADDRESS: A(0x3333) });
      return await R.runScanOnce({ env: DISARMED, config: cfg, rpc: chain.rpc, inputs: mixedFeed(), now: () => NOW });
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  };

  it("reviewer case: on HTTP polling every hydration chunk is pinned to the head block; no mixed-block phantom arbitrage", async () => {
    const chain = movingChain();
    const out = await run(chain);
    assert.equal(out.status.rpcHead.blockNumber, 100n);
    assert.deepEqual(chain.tags, [PIN_64, PIN_64], "both chunks read the canonical pinned blockHash, never `latest`");
    const target = out.univ4Summary.results.find((r) => r.opportunityId === "target");
    assert.equal(target.cyclicSpotMultiplierWad, 10n ** 18n, "both hops priced at one block: no 4x phantom spread");
    assert.equal(target.executable, false);
  });

  it("W68 round 2: a WS newHeads head is a wake-up only; a forked / bare WS block number never pins the hydration", async () => {
    // Before: runScanOnce adopted wsHead.number (0x99, a fork the RPC never saw) as the pin, so the two chunks read a
    // block the HTTP RPC serves differently and the mixed prices made a phantom spread. Now the head is the RPC's.
    const chain = movingChain();
    const dir = tempDir();
    try {
      const cfg = R.loadRunnerConfig({ ...DISARMED, UNIV4_FLUID_STATE_DIR: dir, UNIV4_STATE_VIEW_ADDRESS: A(0x3333) });
      const forkedWsHead = { number: 0x99n, timestampS: BigInt(Math.floor(NOW / 1000)), baseFeePerGas: 1n, hash: null };
      const out = await R.runScanOnce({ env: DISARMED, config: cfg, rpc: chain.rpc, inputs: mixedFeed(), now: () => NOW, wsHead: forkedWsHead });
      assert.equal(out.status.triggerSource, "ws_newHeads");
      assert.equal(out.status.rpcHead.blockNumber, 100n, "the cycle head comes from the HTTP RPC");
      assert.deepEqual(chain.tags, [PIN_64, PIN_64], "hydration pinned to the RPC head hash, never the WS number");
      assert.equal(out.univ4Summary.executableCount, 0);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("with no head to pin to, hydration refuses closed with HYDRATION_QUORUM_UNMET instead of reading unpinned latest", async () => {
    const chain = movingChain({ headFails: true });
    const out = await run(chain);
    assert.equal(out.status.rpcError, "HYDRATION_QUORUM_UNMET");
    assert.deepEqual(chain.tags, [], "no unpinned eth_call is sent when head quorum fails");
    assert.deepEqual([out.status.multicallHydration.hydratedPools, out.univ4Summary.executableCount], [0, 0]);
    assert.equal(out.univ4Summary.results.find((r) => r.opportunityId === "target").skipReason, "HYDRATION_QUORUM_UNMET");
  });

  it("failover client: a wrong-chain backup is dead, the clock is live, the primary is re-adopted, a dead primary is not retried every call", async () => {
    let clock = 1_000_000;
    let primaryUp = false;
    const hits = { primary: 0, backup: 0, good: 0 };
    const clientFactory = (url) => {
      const name = url.includes("primary") ? "primary" : url.includes("good") ? "good" : "backup";
      return { redacted: name, batch: async () => [], call: async (method) => {
        hits[name] += 1;
        if (name === "primary" && !primaryUp) throw Object.assign(new Error("ETIMEDOUT"), { transport: true });
        if (method === "eth_chainId") return name === "backup" ? "0x2105" : "0x1";
        return name;
      } };
    };
    const switches = [];
    const make = (urls) => RS.makeFailoverReadOnlyRpc(urls, { clientFactory, expectedChainId: 1, now: () => clock, primaryRetryMs: 60_000, onSwitch: (s) => switches.push(`${s.from}>${s.to}`) });
    // primary down, only backup is on another chain: the call fails; the client never settles on the backup
    const rpc = make(["https://primary.invalid", "https://backup.invalid"]);
    await assert.rejects(rpc.call("eth_blockNumber"), /not on chain 1/);
    assert.equal(rpc.activeIndex(), 0);
    const backupHits = hits.backup;
    primaryUp = true;
    assert.equal(await rpc.call("eth_blockNumber"), "primary", "the recovered primary answers the very next call");
    assert.equal(hits.backup, backupHits, "the wrong-chain backup is not asked again");
    assert.deepEqual(switches, []);
    // with a healthy right-chain backup: settle on it once verified, keep it while the primary is down (the PR's win)
    primaryUp = false;
    const rpc2 = make(["https://primary.invalid", "https://backup.invalid", "https://good.invalid"]);
    assert.equal(await rpc2.call("eth_blockNumber"), "good");
    assert.equal(rpc2.activeIndex(), 2);
    const before = hits.primary;
    clock += 3_000;
    assert.equal(await rpc2.call("eth_blockNumber"), "good");
    assert.equal(hits.primary, before, "a dead primary is not retried on every call");
    // ...and re-adopt the primary once the live clock passes the retry interval and it is healthy on the right chain
    primaryUp = true;
    clock += 60_000;
    assert.equal(await rpc2.call("eth_blockNumber"), "primary");
    assert.equal(rpc2.activeIndex(), 0);
    assert.deepEqual(switches, ["primary>good", "good>primary"]);
  });

  it("reviewer case end to end: a transient primary timeout does not become a permanent switch to a wrong-chain backup", async () => {
    const dir = tempDir();
    const realFetch = globalThis.fetch;
    let primaryFail = true;
    let primaryCalls = 0;
    globalThis.fetch = async (url, init) => {
      const req = JSON.parse(init.body);
      const u = String(url);
      const primary = u.includes("primary");
      const wrong = u.includes("secondary-wrongchain");
      if (primary) primaryCalls += 1;
      if (primary && primaryFail) throw new Error("transient ETIMEDOUT");
      if (req.method === "eth_call") {
        const [calls] = E.abiDecode(["(address,bool,bytes)[]"], `0x${req.params[0].data.slice(10)}`);
        const hdr = {
          [MC3.getChainId]: `0x${RS.padUint256(1n)}`,
          [MC3.getBlockNumber]: `0x${RS.padUint256(0x10n)}`,
          [MC3.getCurrentBlockTimestamp]: `0x${RS.padUint256(0x6b49d200n)}`,
          [MC3.getBasefee]: `0x${RS.padUint256(1n)}`,
        };
        const result = E.abiEncode(["(bool,bytes)[]"], [calls.map(([, , cd]) => {
          const lower = cd.toLowerCase();
          return hdr[lower] ? [true, hdr[lower]] : [false, "0x"];
        })]);
        return { status: 200, text: async () => JSON.stringify({ jsonrpc: "2.0", id: req.id, result }) };
      }
      const result = req.method === "eth_chainId" ? (wrong ? "0x2105" : "0x1")
        : { number: "0x10", hash: `0x${(wrong ? "cd" : "ab").repeat(32)}`, timestamp: "0x6b49d200", baseFeePerGas: "0x1", gasLimit: "0x1" };
      return { status: 200, text: async () => JSON.stringify({ jsonrpc: "2.0", id: req.id, result }) };
    };
    try {
      const cfg = R.loadRunnerConfig({
        ...DISARMED, UNIV4_FLUID_STATE_DIR: dir,
        UNIV4_RPC_URLS: "https://primary.invalid,https://secondary-wrongchain.invalid,https://backup-good.invalid",
        UNIV4_FLUID_DISCOVERY_JSON: JSON.stringify({ chainId: 1, vaults: [A(1)] }),
      });
      const cycle = async (at) => (await R.runScanOnce({ env: DISARMED, config: cfg, inputs: feedOf({}), now: () => at })).status.discovery.error;
      assert.match(await cycle(NOW), /DISCOVERY_CHAIN_MISMATCH/, "the wrong-chain backup is refused, never adopted for quorum");
      primaryFail = false;
      const seen = primaryCalls;
      assert.doesNotMatch(String(await cycle(NOW + 3_000)), /DISCOVERY_CHAIN_MISMATCH|not on chain 1/, "the next cycle is back on the primary");
      assert.ok(primaryCalls > seen);
      assert.doesNotMatch(String(await cycle(NOW + 120_000)), /DISCOVERY_CHAIN_MISMATCH|not on chain 1/);
    } finally {
      globalThis.fetch = realFetch;
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});
