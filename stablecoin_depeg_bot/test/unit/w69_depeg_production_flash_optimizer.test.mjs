/**
 * W69 (Lane B): the multi-lender flash optimizer runs in production. main(["--once"]) reads each executable lender's
 * liquidity on chain (mocked Multicall3), sizes against the scanner's live round trip, re-binds the route's flash leg to
 * the winning lender and broadcasts once; SKY_FLASH is refused; the CLMM leg is an exact multi-tick quote. Offline only:
 * every read is a mock JSON-RPC answer, the signed transaction goes to a mock sequencer.
 */
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";

import * as E from "../../../keepers_evm/executor_v3_encoder.mjs";
import { SEQUENCER_URL, armedEnv, createMockEvm as createMockEvmAt, tempDir, writeKeyFile } from "../../../keepers_evm/test/unit/live_harness.mjs";
import { twoSignerHosts } from "./two_provider_fixture.mjs";
import { tickToSqrtPriceX96 } from "../../../univ4_fluid_bot/flashloan_optimal_sizer.mjs";
import {
  SKY_FLASH_REFUSAL, createDepegProductionSizing, depegRouteLenderForms, readDepegLenderLiquidity, rebindDepegRouteFlash,
} from "../../depeg_lender_liquidity.mjs";
import { buildDepegLivePlans, depegRouteTokenAddresses } from "../../depeg_live_plans.mjs";
import { main, reconcileDepegSizingWithRoutes } from "../../depeg_runner.mjs";
import { evaluateCurveClmmArb, getPlanSizingModel, makeClmmLegQuoteWad } from "../../psm_depeg_scanner.mjs";
import {
  FN_BALANCE_OF, FN_DECIMALS, FN_FEE, FN_LIQUIDITY, FN_PSM_TIN, FN_PSM_TOUT, FN_SLOT0, MULTICALL3_ADDRESS, abiDecode, abiEncode,
  isqrt, makeFailoverRpc, selector,
} from "../../rpc_safety.mjs";
import { ampFromA } from "../../stableswap_math.mjs";

const WAD = 10n ** 18n;
const Q96 = 1n << 96n;
const NOW = 1_800_000_000_000;
// W68 round 8 (R7-2b): the mock chain stamps its head from this file's fixed clock, not the wall clock
const createMockEvm = (o = {}) => createMockEvmAt({ now: () => NOW, ...o });
const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const EXECUTOR = A(0xe8e8);
const ROUTER = A(0x33);
const VAULT = A(0x31);
const PSM = A(0xb5);
const POOL = A(0xc7);
const USDC = A(0xdc);
const POCKET = A(0xc0);
const AAVE_POOL = A(0xaa);
const AAVE_ATOKEN = A(0xab);
const MORPHO = A(0x30);
const BALANCER = A(0xba);
const SKY = A(0x5c);
const USDC_1 = 1_000_000n;
const json = (v) => JSON.stringify(v, (_, x) => (typeof x === "bigint" ? String(x) : x));

const arbPool = () => ({
  opportunityId: "arbitrum-usds-usdc", routeKind: "PSM_DEX_ARB", chainName: "arbitrum", chainId: 42161, pair: "USDS/USDC",
  protocolStable: "USDS", reserveGem: "USDC", onChain: true,
  psm: { address: PSM, gemAddress: USDC, pocketAddress: POCKET, gemDecimals: 6, mintCapRemainingUsdMicro: "0" },
  dex: { kind: "clmm_1bp", poolAddress: POOL, stableIsToken0: false },
});

const route = (over = {}) => ({
  chainId: 42161, path: "FLASH_STEPS", profitToken: USDC, profitTokenDecimals: 6, profitTokenPriceUsd: "1", minProfit: "1", flashUsdMicroToRaw: "1",
  flash: { kind: "AAVE", provider: AAVE_POOL, aToken: AAVE_ATOKEN, loanToken: USDC, amount: "FROM_PLAN" },
  flashLenders: { MORPHO: { provider: MORPHO }, BALANCER: { provider: BALANCER }, SKY_FLASH: { provider: SKY } },
  steps: [
    { kind: "uniV3ExactInputSingle", router: ROUTER, tokenIn: USDC, tokenOut: VAULT, fee: 100, recipient: "$EXECUTOR" },
    { kind: "erc4626Redeem", vault: VAULT, asset: USDC, receiver: "$EXECUTOR", owner: "$EXECUTOR" },
  ],
  ...over,
});

const FLASH_ARGS = ["uint8", "address", "address", "uint256", `${E.STEP_TUPLE}[]`, "address", "uint256"];

/** Multicall3 answers: USDS at 0.9962 USDC on a CLMM (single band: no tickSpacing), PSM pocket 1.5M, lender balances. */
function onChainCalls({ actual, balances, aavePremium = 5n }) {
  const sqrtP = isqrt(((1n << 192n) * 10n ** 12n * 10_000n) / 9_962n);
  return ({ to, data }) => {
    if (to === EXECUTOR.toLowerCase()) {
      const minProfit = E.abiDecode(FLASH_ARGS, `0x${data.slice(10)}`)[6];
      return minProfit > actual ? { revert: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [actual, minProfit]) } : { result: "0x" };
    }
    if (to !== MULTICALL3_ADDRESS) return null;
    const [calls] = abiDecode([{ array: { tuple: ["address", "bool", "bytes"] } }], `0x${data.slice(10)}`);
    const out = calls.map(([target, , cd]) => {
      const sel = cd.slice(0, 10).toLowerCase();
      const t = target.toLowerCase();
      if (sel === FN_PSM_TIN.selector || sel === FN_PSM_TOUT.selector) return [true, abiEncode(["uint256"], [0n])];
      if (sel === FN_BALANCE_OF.selector) {
        const holder = `0x${cd.slice(34, 74)}`.toLowerCase();
        if (holder === POCKET) return [true, abiEncode(["uint256"], [1_500_000n * USDC_1])];
        return Object.hasOwn(balances, holder) ? [true, abiEncode(["uint256"], [balances[holder]])] : [false, "0x"];
      }
      if (sel === selector("FLASHLOAN_PREMIUM_TOTAL()") && t === AAVE_POOL) return [true, abiEncode(["uint128"], [aavePremium])];
      if (sel === FN_SLOT0.selector) return [true, abiEncode(["uint160", "int24", "uint16", "uint16", "uint16", "uint8", "bool"], [sqrtP, 0n, 0n, 0n, 0n, 0n, true])];
      if (sel === FN_LIQUIDITY.selector) return [true, abiEncode(["uint128"], [120_000_000n * 10n ** 12n])];
      if (sel === FN_FEE.selector) return [true, abiEncode(["uint24"], [500n])];
      if (sel === FN_DECIMALS.selector) return [true, abiEncode(["uint8"], [t === USDC ? 6n : 18n])];
      if (sel === selector("token0()")) return [true, abiEncode(["address"], [USDC])];
      if (sel === selector("token1()")) return [true, abiEncode(["address"], [VAULT])];
      return [false, "0x"];
    });
    return { result: abiEncode([{ array: { tuple: ["bool", "bytes"] } }], [out]) };
  };
}

async function runMainOnce({ rt = route(), balances }) {
  const dir = tempDir();
  try {
    const mock = createMockEvm({ chainId: 42161, executor: EXECUTOR, baseFeeWei: 10_000_000n, estimateGas: 1_200_000n, onCall: onChainCalls({ actual: 25_000_000n, balances }) });
    const blockTags = [];
    const scanFetch = async (url, init) => {
      const body = JSON.parse(init.body);
      if (body.method === "eth_call") blockTags.push(body.params[1]);
      // W69: two scan providers (the armed preflight refuses one); both are the same mock chain
      return mock.fetchImpl(url.replace(/arb-scan2?\.live\.invalid/, "rpc.live.invalid"), init);
    };
    const poolsFile = path.join(dir, "pools.json");
    fs.writeFileSync(poolsFile, JSON.stringify([arbPool()]));
    const env = armedEnv("STABLE_DEPEG", {
      keyFile: writeKeyFile(dir), chainId: 42161, executor: EXECUTOR,
      extra: {
        ...twoSignerHosts(42161),
        STABLE_DEPEG_ARBITRUM_RPC_URLS: "https://arb-scan.live.invalid/v2/key,https://arb-scan2.live.invalid/v2/key",
        STABLE_DEPEG_SUBMIT_MODE_42161: "sequencer",
        STABLE_DEPEG_SEQUENCER_URLS_42161: SEQUENCER_URL,
        STABLE_DEPEG_NATIVE_USD: "3000",
        STABLE_DEPEG_POOLS_FILE: poolsFile,
        STABLE_DEPEG_STATE_DIR: path.join(dir, "state"),
        STABLE_DEPEG_TOKEN_ALLOWLIST_JSON: JSON.stringify({ 42161: [...depegRouteTokenAddresses(rt, { executor: EXECUTOR })] }),
        STABLE_DEPEG_EXECUTION_ROUTES_JSON: JSON.stringify({ "arbitrum-usds-usdc": rt }),
      },
    });
    let out = "";
    const code = await main(["--once"], {
      env, loadDotenv: false, now: () => NOW, fetchImpl: scanFetch, stdout: { write: (s) => { out += s; } },
      live: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] },
    });
    const status = JSON.parse(fs.readFileSync(path.join(dir, "state", "keeper_status.json"), "utf8"));
    return { code, out, status, mock, blockTags };
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

const signedFlash = (mock) => E.abiDecode(FLASH_ARGS, `0x${mock.state.sequencerLog[0].tx.data.slice(10)}`);

describe("W69 production flash sizing in main(['--once']) (armed Arbitrum, mocked lender liquidity)", () => {
  it("reads lender liquidity at the scan block, picks the 0 bp lender over the route's Aave leg, re-binds it and broadcasts once", async () => {
    const balances = { [AAVE_ATOKEN]: 50_000_000n * USDC_1, [MORPHO]: 40_000_000n * USDC_1, [BALANCER]: 100n * USDC_1 };
    const { code, out, status, mock, blockTags } = await runMainOnce({ balances });
    assert.equal(code, 0, out);
    const ev = status.flashloanSizing.evaluations.find((e) => e.opportunityId === "arbitrum-usds-usdc");
    assert.equal(ev.status, "SIZED", json(status.flashloanSizing));
    assert.equal(ev.lenderId, "MORPHO");
    const by = Object.fromEntries(ev.evaluatedLenders.map((l) => [l.lenderId, l]));
    assert.equal(by.BALANCER.status, "INSUFFICIENT_CAPACITY", "a lender with too little liquidity is skipped");
    assert.equal(by.AAVE_V3.status, "QUALIFIED");
    assert.equal(by.AAVE_V3.feeBps, "5", "the Aave premium is read on chain");
    assert.ok(BigInt(by.MORPHO.netProfitWei) > BigInt(by.AAVE_V3.netProfitWei), "0 bp beats the 5 bp premium at the optimum");
    assert.ok(ev.lenderLiquidity.skipped.some((s) => s.lenderId === "SKY_FLASH" && s.reason === SKY_FLASH_REFUSAL));
    assert.ok(!ev.lenderLiquidity.offered.some((l) => l.id === "SKY_FLASH"));
    // W69: pool and lender reads are pinned to the scan head's HASH (EIP-1898, canonical required), never "latest"
    assert.ok(blockTags.length > 0 && blockTags.every((t) => /^0x[0-9a-f]{64}$/.test(t?.blockHash ?? "") && t.requireCanonical === true), json(blockTags));
    // re-bound, not vetoed: one transaction, a Morpho flash of exactly the sized amount
    assert.equal(status.liveExecution.broadcast, 1, json(status.liveExecution));
    assert.deepEqual(status.liveExecution.lenderRebinds.map((r) => r.lenderId), ["MORPHO"]);
    assert.equal(mock.state.sequencerLog.length, 1);
    const [kind, provider, loanToken, amount] = signedFlash(mock);
    assert.equal(Number(kind), E.FLASH_KIND.MORPHO);
    assert.equal(provider.toLowerCase(), MORPHO);
    assert.equal(loanToken.toLowerCase(), USDC);
    assert.equal(amount, BigInt(ev.borrowAmount));
  });

  it("a large-enough 0 bp lender is skipped when it holds too little; the route's own Aave leg is kept (no rebind)", async () => {
    const balances = { [AAVE_ATOKEN]: 50_000_000n * USDC_1, [MORPHO]: 1_000n * USDC_1, [BALANCER]: 0n };
    const { code, status, mock } = await runMainOnce({ balances });
    assert.equal(code, 0);
    const ev = status.flashloanSizing.evaluations[0];
    assert.equal(ev.lenderId, "AAVE_V3", json(ev));
    assert.ok(ev.lenderLiquidity.skipped.some((s) => s.lenderId === "BALANCER" && s.reason === "LENDER_NO_LIQUIDITY"));
    assert.equal(status.liveExecution.lenderRebinds.length, 0);
    assert.equal(status.liveExecution.broadcast, 1, json(status.liveExecution));
    assert.equal(Number(signedFlash(mock)[0]), E.FLASH_KIND.AAVE);
  });

  it("no executable lender with liquidity vetoes the plan before the signer (fail closed)", async () => {
    const { status, mock } = await runMainOnce({ balances: {} });
    const ev = status.flashloanSizing.evaluations[0];
    assert.equal(ev.status, "VETOED");
    assert.equal(ev.reason, "NO_EXECUTABLE_LENDER_LIQUIDITY");
    assert.equal(mock.state.sequencerLog.length, 0);
  });

  it("the existing single-Morpho route (no alternates) is sized on Morpho's live balance and still broadcasts once", async () => {
    const rt = route({ flash: { kind: "MORPHO", provider: MORPHO, loanToken: USDC, amount: "FROM_PLAN" }, flashLenders: undefined });
    const { code, status, mock } = await runMainOnce({ rt, balances: { [MORPHO]: 40_000_000n * USDC_1 } });
    assert.equal(code, 0);
    assert.equal(status.flashloanSizing.evaluations[0].lenderId, "MORPHO");
    assert.equal(status.liveExecution.broadcast, 1);
    assert.equal(mock.state.sequencerLog.length, 1);
  });
});

describe("W69 lender forms and re-binding", () => {
  it("re-binds to a declared form, refuses SKY_FLASH, mismatches only without a form", () => {
    const r = route();
    assert.equal(rebindDepegRouteFlash(r, "AAVE_V3").route, r, "same lender: unchanged");
    const m = rebindDepegRouteFlash(r, "MORPHO");
    assert.equal(m.rebound, true);
    assert.deepEqual(m.route.flash, { ...r.flash, kind: "MORPHO", provider: MORPHO });
    assert.deepEqual(m.route.steps, r.steps);
    assert.match(rebindDepegRouteFlash(r, "SKY_FLASH").reason, /^SIZING_LENDER_NOT_EXECUTABLE: SKY_FLASH is Sky DssFlash \(ERC-3156\)/);
    assert.match(rebindDepegRouteFlash(r, "EULER").reason, /^SIZING_LENDER_MISMATCH: sized EULER/);
    assert.match(rebindDepegRouteFlash(r, "NOPE").reason, /^SIZING_LENDER_NOT_EXECUTABLE/);
    const forms = depegRouteLenderForms(route({ flashLenders: { MORPHO: { provider: "0xbad" }, __proto__: { provider: MORPHO }, EULER: { provider: A(0xe1) } } }));
    assert.deepEqual([...forms.forms.keys()].sort(), ["AAVE_V3", "EULER"]);
    assert.ok(forms.refused.some((x) => x.lenderId === "MORPHO" && x.reason === "LENDER_PROVIDER_INVALID"));
  });

  it("reconcile returns the cycle's re-bound route; a UNIV4 lender binds as executeUniV4Unlock take -> steps -> sync -> settle", () => {
    const plans = [{ opportunityId: "x", chainId: 42161, optimalFlashUsdMicro: 1n }];
    const r = route({ flashLenders: { UNIV4: { provider: A(0x44) } } });
    const hints = new Map([["x", { chainId: 42161, lenderId: "UNIV4", borrowAmount: 250_000n * USDC_1 }]]);
    const rec = reconcileDepegSizingWithRoutes(plans, new Set(["x"]), hints, new Map([["x", r]]));
    assert.equal(rec.acceptedIds.has("x"), true, json(rec.skipped));
    assert.equal(rec.routes.get("x").flash.kind, "UNIV4");
    const allow = new Map([[42161, depegRouteTokenAddresses(r, { executor: EXECUTOR })]]);
    const built = buildDepegLivePlans({
      plans: [{ ...plans[0], optimalFlashUsdMicro: 250_000n * USDC_1 }], acceptedIds: rec.acceptedIds, routes: rec.routes,
      executorByChain: new Map([[42161, EXECUTOR]]), nativeUsdMicro: 3_000n * USDC_1, tokenAllowlist: allow,
    });
    assert.equal(built.plans.length, 1, json(built.skipped));
    const { binding } = built.plans[0].v3;
    assert.equal(built.plans[0].data.slice(0, 10), E.V3_SELECTORS.executeUniV4Unlock, json(binding));
    const [pm, unlockData] = E.abiDecode(["address", "bytes", "address", "uint256"], `0x${built.plans[0].data.slice(10)}`);
    assert.equal(pm.toLowerCase(), A(0x44));
    const [steps] = E.abiDecode([`${E.STEP_TUPLE}[]`], unlockData);
    assert.equal(steps.length, 5);
    assert.equal(steps[0][2].toLowerCase(), USDC, "take: the loan token is the first live amount");
    assert.equal(steps[4][3], 1n, "settle pays (MODE_PAY)");
    assert.equal(steps[4][4], 250_000n * USDC_1, "settle repays exactly the borrow");
    // SKY_FLASH sized: vetoed with the refusal, never re-bound
    const sky = reconcileDepegSizingWithRoutes(plans, new Set(["x"]), new Map([["x", { ...hints.get("x"), lenderId: "SKY_FLASH" }]]), new Map([["x", r]]));
    assert.match(sky.skipped[0].reason, /ERC-3156/);
  });

  it("lender reads: EVK asset mismatch, unconfigured aToken, unreadable and zero liquidity are skipped", async () => {
    const forms = new Map([
      ["EULER", { provider: A(0xe1) }], ["AAVE_V3", { provider: AAVE_POOL, aToken: null }], ["MORPHO", { provider: MORPHO }], ["BALANCER", { provider: BALANCER }],
    ]);
    const rpc = { chainId: 1, call: async (method, params) => {
      assert.equal(method, "eth_call");
      assert.equal(params[1], "0x10");
      const [calls] = abiDecode([{ array: { tuple: ["address", "bool", "bytes"] } }], `0x${params[0].data.slice(10)}`);
      const out = calls.map(([target, , cd]) => {
        const sel = cd.slice(0, 10);
        if (sel === selector("cash()")) return [true, abiEncode(["uint256"], [9n])];
        if (sel === selector("asset()")) return [true, abiEncode(["address"], [A(0x99)])];
        if (sel === FN_BALANCE_OF.selector && `0x${cd.slice(34, 74)}` === MORPHO) return [true, abiEncode(["uint256"], [0n])];
        return [false, "0x"];
      });
      return abiEncode([{ array: { tuple: ["bool", "bytes"] } }], [out]);
    } };
    const res = await readDepegLenderLiquidity(rpc, { forms, loanToken: USDC, chainId: 1, blockTag: "0x10" });
    assert.deepEqual(res.lenders, []);
    assert.deepEqual(Object.fromEntries(res.skipped.map((s) => [s.lenderId, s.reason])), {
      EULER: "LENDER_LIQUIDITY_UNREADABLE", AAVE_V3: "AAVE_ATOKEN_UNCONFIGURED", MORPHO: "LENDER_NO_LIQUIDITY", BALANCER: "LENDER_LIQUIDITY_UNREADABLE",
    });
  });

  it("a plan without a sizing model is vetoed SIZING_MODEL_UNAVAILABLE and route-less plans stay unsized (the chain-mismatch veto on a real plan: w69_depeg_review_round3)", async () => {
    const plan = { opportunityId: "arbitrum-usds-usdc", chainName: "arbitrum", chainId: 42161 };
    const src = createDepegProductionSizing({
      routes: new Map([["arbitrum-usds-usdc", route()]]),
      rpcByChain: new Map([["arbitrum", makeFailoverRpc(["https://x.invalid"], { expectChainId: 8453, fetchImpl: async () => { throw new Error("no network"); } })]]),
      nativeUsdFor: () => 3_000n * USDC_1,
    });
    const noModel = await src({ plans: [plan, { opportunityId: "no-route", chainName: "arbitrum", chainId: 42161 }] });
    assert.equal(noModel.byOpportunity["arbitrum-usds-usdc"].vetoReason, "SIZING_MODEL_UNAVAILABLE");
    assert.equal(Object.hasOwn(noModel.byOpportunity, "no-route"), false);
  });
});

// ---------------------------------------------------------------------------------------------------------------
// Multi-tick CLMM leg
// ---------------------------------------------------------------------------------------------------------------

/** Independent exact reference for a zeroForOne, fee-free swap across one initialized tick (Q64.96 formulas). */
function referenceZeroForOne(amountIn, { s0, liquidity, crossTick, netAtCross }) {
  const s1 = tickToSqrtPriceX96(crossTick);
  const toCross = (liquidity * Q96 * (s0 - s1) + s0 * s1 - 1n) / (s0 * s1); // ceil
  if (amountIn <= toCross) {
    const next = (liquidity * Q96 * s0 + (liquidity * Q96 + amountIn * s0) - 1n) / (liquidity * Q96 + amountIn * s0);
    return (liquidity * (s0 - next)) / Q96;
  }
  const out1 = (liquidity * (s0 - s1)) / Q96;
  const l2 = liquidity - netAtCross;
  const rest = amountIn - toCross;
  const next = (l2 * Q96 * s1 + (l2 * Q96 + rest * s1) - 1n) / (l2 * Q96 + rest * s1);
  return out1 + (l2 * (s1 - next)) / Q96;
}

describe("W69 multi-tick CLMM leg", () => {
  const L = 2_000_000_000_000_000n; // raw liquidity of a 6/6-decimal pool (~$1M between ticks 10 and 20)
  const multiTick = (over = {}) => ({
    sqrtPriceX96: tickToSqrtPriceX96(20n), liquidity: L, tick: 20n, spacing: 1n, lowTick: -44n, highTick: 84n,
    ticks: [{ tick: 10n, liquidityGross: L, liquidityNet: L - L / 20n }], ...over,
  });

  it("matches an exact two-interval reference within 2 raw units, below and across the tick", () => {
    const leg = makeClmmLegQuoteWad({ multiTick: multiTick(), price0In1Wad: WAD, activeLiquidityWad: L * 10n ** 12n, feePips: 0n, zeroForOne: true, decimalsIn: 6, decimalsOut: 6 });
    for (const raw of [100_000n * USDC_1, 900_000n * USDC_1, 1_100_000n * USDC_1, 1_200_000n * USDC_1]) {
      const got = leg(raw * 10n ** 12n) / 10n ** 12n;
      const ref = referenceZeroForOne(raw, { s0: tickToSqrtPriceX96(20n), liquidity: L, crossTick: 10n, netAtCross: L - L / 20n });
      assert.ok(got - ref <= 2n && ref - got <= 2n, `${raw}: got ${got} ref ${ref}`);
    }
    // past the verified window (tick -44): fail closed
    assert.equal(leg(1_000_000_000n * USDC_1 * 10n ** 12n), null);
  });

  it("changes the optimum vs the single-band model on a fixture whose arb crosses the tick", () => {
    const sqrtP = tickToSqrtPriceX96(20n);
    const opp = (clmmExtra) => ({
      opportunityId: "eth-mt", routeKind: "CURVE_CLMM_ARB", chainName: "ethereum", chainId: 1, pair: "USDC/USDT", tokenA: "USDC", tokenB: "USDT",
      timestampMs: NOW - 1000, minFlashUsdMicro: 10_000n * USDC_1, maxFlashUsdMicro: 5_000_000n * USDC_1, gasCostUsdMicro: 5n * USDC_1,
      curve: { xp: [50_000_000n * WAD, 50_000_000n * WAD], amp: ampFromA(1500n), fee1e10: 1_000_000n, offpegFeeMultiplier: 0n },
      clmm: { sqrtPriceX96: sqrtP, decimalsA: 6, decimalsB: 6, activeLiquidityWad: L * 10n ** 12n, feePips: 100n, ...clmmExtra },
    });
    const single = evaluateCurveClmmArb(opp({}), {}, NOW);
    const multi = evaluateCurveClmmArb(opp({ multiTick: multiTick() }), {}, NOW);
    assert.equal(single.status, "ACTIONABLE");
    assert.equal(multi.status, "ACTIONABLE", json(multi));
    assert.equal(multi.plan.direction, "CLMM_TO_CURVE");
    assert.equal(single.plan.clmmQuoteModel, "SINGLE_BAND");
    assert.equal(multi.plan.clmmQuoteModel, "MULTI_TICK");
    assert.notEqual(multi.plan.optimalFlashUsdMicro, single.plan.optimalFlashUsdMicro);
    assert.ok(multi.plan.optimalFlashUsdMicro < single.plan.optimalFlashUsdMicro, "liquidity thins past tick 10: a smaller optimum");
    assert.ok(multi.plan.netProfitUsdMicro < single.plan.netProfitUsdMicro, "the single band overstated the edge");
    // the sizing model handed to the runner is the same exact round trip
    const model = getPlanSizingModel(multi.plan);
    assert.equal(model.maxSearchWad, 5_000_000n * WAD);
    assert.ok(model.roundTripWad(multi.plan.optimalFlashUsdMicro * 10n ** 12n) > multi.plan.optimalFlashUsdMicro * 10n ** 12n);
    assert.equal(JSON.stringify(multi.plan, (_, v) => (typeof v === "bigint" ? String(v) : v)).includes("roundTrip"), false);
  });
});
