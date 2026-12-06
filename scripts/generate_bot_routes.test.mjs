/**
 * Offline tests for scripts/generate_bot_routes.mjs (Lane A). Candidates come from the bots' OWN offline sample
 * scanners where they have one (depeg, rebase, Morpho, Euler), serialized exactly as the runners write ALERT events,
 * so a scanner schema change shows up here. Every ready route is re-checked against the bot's own loader / builder
 * from the pasted text. Addresses below are test fixtures, not real contracts. No network, no env reads, no writes
 * outside a temp folder.
 *
 *   node --test scripts/generate_bot_routes.test.mjs
 */

import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { describe, it } from "node:test";

import { canonicalJson, generateForBot, isForbiddenPath, parseCandidatesText, reviewFiles, runCli } from "./generate_bot_routes.mjs";
import { buildSampleScenarios, evaluateOpportunity } from "../stablecoin_depeg_bot/psm_depeg_scanner.mjs";
import { buildDepegLivePlans, isBindableAtomicDepegRoute, loadDepegRoutes, loadDepegTokenAllowlist } from "../stablecoin_depeg_bot/depeg_live_plans.mjs";
import { scanRebaseArb } from "../oracle_rebase_bot/rebase_arb_scanner.mjs";
import { buildOracleRebaseLivePlans, loadOracleRebaseRoutes } from "../oracle_rebase_bot/oracle_rebase_live_plans.mjs";
import { lintOracleRebaseV3Route } from "../oracle_rebase_bot/oracle_lag_evidence.mjs";
import { morphoConfigFromEnv, scanMorpho } from "../evm_hidden_edges_bot/morpho_preliq_watcher.mjs";
import { eulerConfigFromEnv, scanEuler } from "../evm_hidden_edges_bot/euler_evc_scanner.mjs";
import { buildEulerUnwindItems, buildMorphoPreLiqPlans, evcSubAccount, loadHiddenEdgesRoutes } from "../evm_hidden_edges_bot/hidden_edges_live_plans.mjs";
import { buildUniv4FluidLivePlans, loadUniv4FluidRoutes } from "../univ4_fluid_bot/univ4_fluid_live_plans.mjs";

const NOW = 1_800_000_000_000;
const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const EXECUTOR = A(0xe5e5);
const ser = (v) => JSON.parse(JSON.stringify(v, (_k, x) => (typeof x === "bigint" ? x.toString() : x)));
const alertLine = (scanner, plan) => JSON.stringify({ ts: NOW, type: "ALERT", cycle: 1, scanner, plan: ser(plan) });
const revive = (p) => Object.fromEntries(Object.entries(p).map(([k, v]) => [k, typeof v === "string" && /(UsdMicro|Bp|Bps)$/.test(k) && /^-?\d+$/.test(v) ? BigInt(v) : v]));
const byKey = (res) => Object.fromEntries(res.drafts.map((d) => [d.key, d]));

// Test-only tokens and contracts.
const T = {
  USDC: A(0x1001), USDT: A(0x1002), CRVUSD: A(0x1003), USDE: A(0x1004), USDS: A(0x1005), WETH: "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2",
  MORPHO: A(0x3001), BALANCER: A(0x3002), ROUTER: A(0x4001), PM: A(0x4002), VERIFIER: A(0x4003),
  MLOAN: A(0x10), // the offline Morpho sample market's on-chain loan token (6 decimals)
  CURVE_USDC_USDT: A(0x5001), CLMM_USDC_USDT: A(0x5002), SUSDS: A(0x5101), SUSDS_POOL: A(0x5102), SWAPPER: A(0x5201),
};

const ownerBook = (over = {}) => ({
  chains: {
    1: {
      tokens: {
        USDC: { address: T.USDC, decimals: 6, priceUsd: "1" }, USDT: { address: T.USDT, decimals: 6, priceUsd: "1" },
        crvUSD: { address: T.CRVUSD, decimals: 18, priceUsd: "1" }, USDe: { address: T.USDE, decimals: 18, priceUsd: "1" },
        WETH: { address: T.WETH, decimals: 18, priceUsd: "3000" }, MLOAN: { address: T.MLOAN, decimals: 6, priceUsd: "1" },
      },
      flashProviders: { MORPHO: T.MORPHO, BALANCER: T.BALANCER },
      defaultFlashKind: "MORPHO",
      uniV3Router: T.ROUTER,
      univ4PoolManager: T.PM,
      minProfit: { [T.USDC]: "1000000", [T.CRVUSD]: "1000000000000000000", [T.MLOAN]: "1000000" },
    },
    8453: {
      tokens: { USDS: { address: T.USDS, decimals: 18, priceUsd: "1" } },
      flashProviders: { MORPHO: T.MORPHO },
      uniV3Router: T.ROUTER,
      minProfit: { [T.USDS]: "1000000000000000000" },
    },
    143: { eulerSwapVerifier: T.VERIFIER },
  },
  depegTokenAllowlist: { 1: [T.USDC, T.USDT, T.CRVUSD, T.USDE] },
  morphoMarkets: { ["0x" + "ab".repeat(32)]: { loanToken: T.MLOAN, collateralToken: T.WETH, unwindFee: "500" } },
  eulerChainId: 143,
  ...over,
});

// ---------------------------------------------------------------------------------------------------------------
// Candidates from the bots' own offline sample scanners
// ---------------------------------------------------------------------------------------------------------------
function depegAlerts() {
  const plans = buildSampleScenarios(NOW).map((s) => evaluateOpportunity(s, {}, NOW)).filter((r) => r.plan).map((r) => r.plan);
  return { plans, jsonl: plans.map((p) => alertLine("psm_depeg", p)).join("\n") };
}
const DEPEG_POOLS = [
  // The curve <-> CLMM sample (scan assumed the UniV4 singleton flash: owner defaultFlashKind MORPHO applies).
  { opportunityId: "eth-usdc-usdt-curve-univ4-1bp", routeKind: "CURVE_CLMM_ARB", chainId: 1, tokenA: "USDC", tokenB: "USDT",
    curve: { poolAddress: T.CURVE_USDC_USDT, idxA: 0, idxB: 1, decimals: [6, 6] }, clmm: { poolAddress: T.CLMM_USDC_USDT, feePips: 100 } },
  // crvUSD/USDe: the pools entry has no curve.poolAddress -> needs_owner (missing contract).
  { opportunityId: "eth-crvusd-usde-curve-ng", routeKind: "CURVE_CLMM_ARB", chainId: 1, tokenA: "crvUSD", tokenB: "USDe",
    curve: { idxA: 0, idxB: 1, decimals: [18, 18] }, clmm: { feePips: 100 } },
];

async function rebasePlans() {
  const scan = await scanRebaseArb({ cfg: { enabled: true }, sample: true, nowMs: NOW });
  return scan.plans;
}
const REBASE_VAULTS = [
  { opportunityId: "rebase-base-susds-drip-02", vaultAddress: T.SUSDS, poolAddress: T.SUSDS_POOL, rateMethod: "convertToAssets", poolKind: "v3_slot0", dexSwapFeeBps: 1, flashLoanSource: "MORPHO" },
  // khype row without vaultAddress -> needs_owner (missing contract)
  { opportunityId: "rebase-hyperevm-khype-03", poolAddress: A(0x5301), rateMethod: "convertToAssets", poolKind: "v3_slot0", dexSwapFeeBps: 5, flashLoanSource: "MORPHO" },
];

async function hiddenEdgesPlans() {
  const morpho = await scanMorpho({ cfg: morphoConfigFromEnv({}), sample: true, nowMs: NOW });
  const euler = await scanEuler({ cfg: eulerConfigFromEnv({}), sample: true, nowMs: NOW });
  return { morpho: morpho.plans, euler: euler.plans };
}

// ---------------------------------------------------------------------------------------------------------------
// stablecoin_depeg_bot
// ---------------------------------------------------------------------------------------------------------------
describe("stablecoin_depeg_bot", () => {
  it("valid scanner plan -> ready route the bot's own loader, token rule and builder accept from the pasted text", () => {
    const { plans, jsonl } = depegAlerts();
    const res = generateForBot({ bot: "stablecoin_depeg_bot", candidates: parseCandidatesText(jsonl), botConfig: DEPEG_POOLS, ownerBook: ownerBook() });
    const d = byKey(res)["eth-usdc-usdt-curve-univ4-1bp"];
    assert.equal(d.status, "ready", JSON.stringify(d.needsOwner) + d.reason);
    assert.equal(d.sources["flash.kind"].startsWith("owner-book chains.1.defaultFlashKind"), true);
    assert.equal(d.route.flashUsdMicroToRaw, "1");
    const text = reviewFiles(res).find((f) => f.name === "stablecoin_depeg_bot.STABLE_DEPEG_EXECUTION_ROUTES_JSON.json").text;
    const routes = loadDepegRoutes({ STABLE_DEPEG_EXECUTION_ROUTES_JSON: text });
    const route = routes.get("eth-usdc-usdt-curve-univ4-1bp");
    const tokenAllowlist = loadDepegTokenAllowlist({ STABLE_DEPEG_TOKEN_ALLOWLIST_JSON: JSON.stringify(ownerBook().depegTokenAllowlist) });
    const executorByChain = new Map([[1, EXECUTOR]]);
    assert.equal(isBindableAtomicDepegRoute(route, { executorByChain, tokenAllowlist }), true);
    const plan = plans.find((p) => p.opportunityId === "eth-usdc-usdt-curve-univ4-1bp");
    const built = buildDepegLivePlans({ plans: [plan], acceptedIds: new Set([plan.opportunityId]), routes, executorByChain, tokenAllowlist });
    assert.equal(built.plans.length, 1, JSON.stringify(built.skipped));
    // amounts are strings, addresses lower-case, no floats anywhere in the paste text
    assert.doesNotMatch(text, /\d\.\d/);
    const addrs = text.match(/0x[0-9a-fA-F]{40}/g);
    assert.ok(addrs.length > 0 && addrs.every((a) => a === a.toLowerCase()));
    assert.equal(route.minProfit, "1000000");
  });

  it("missing pool contract -> needs_owner and not in the paste file; REDEEM_VIA_PSM fixed buyGem amounts -> needs_owner", () => {
    const { jsonl } = depegAlerts();
    const res = generateForBot({ bot: "stablecoin_depeg_bot", candidates: parseCandidatesText(jsonl), botConfig: DEPEG_POOLS, ownerBook: ownerBook() });
    const k = byKey(res);
    assert.equal(k["eth-crvusd-usde-curve-ng"].status, "needs_owner");
    assert.ok(k["eth-crvusd-usde-curve-ng"].needsOwner.some((n) => n.field === "steps[].pool"));
    assert.equal(k["eth-usds-usdc-sky-litepsm"].status, "needs_owner");
    assert.ok(k["eth-usds-usdc-sky-litepsm"].needsOwner.some((n) => /gemAmt/.test(n.field)));
    const paste = res.paste.STABLE_DEPEG_EXECUTION_ROUTES_JSON;
    assert.deepEqual(Object.keys(paste), ["eth-usdc-usdt-curve-univ4-1bp"]);
  });

  it("a route the bot's token rule rejects is reported with the bot's reason and not written", () => {
    const { jsonl } = depegAlerts();
    const book = ownerBook({ depegTokenAllowlist: { 1: [T.USDC] } }); // USDT missing from the owner's allowlist
    const res = generateForBot({ bot: "stablecoin_depeg_bot", candidates: parseCandidatesText(jsonl), botConfig: DEPEG_POOLS, ownerBook: book });
    const d = byKey(res)["eth-usdc-usdt-curve-univ4-1bp"];
    assert.equal(d.status, "rejected");
    assert.match(d.reason, /^TOKEN_NOT_ALLOWLISTED: /);
    assert.equal(Object.keys(res.paste.STABLE_DEPEG_EXECUTION_ROUTES_JSON).length, 0);
    assert.equal(reviewFiles(res).some((f) => f.name.endsWith("_ROUTES_JSON.json")), false);
  });
});

// ---------------------------------------------------------------------------------------------------------------
// oracle_rebase_bot
// ---------------------------------------------------------------------------------------------------------------
describe("oracle_rebase_bot", () => {
  it("valid rebase plan -> ready route that passes the KEEPERS-B-7 lint and buildOracleRebaseLivePlans", async () => {
    const plans = await rebasePlans();
    const jsonl = plans.map((p) => alertLine("rebase_arb", p)).join("\n");
    const res = generateForBot({ bot: "oracle_rebase_bot", candidates: parseCandidatesText(jsonl), botConfig: REBASE_VAULTS, ownerBook: ownerBook() });
    const d = byKey(res)["rebase-base-susds-drip-02"];
    assert.equal(d.status, "ready", JSON.stringify(d.needsOwner) + d.reason);
    assert.equal(d.route.flashUsdMicroToRaw, "1000000000000");
    const text = canonicalJson(res.paste.ORACLE_REBASE_EXECUTION_ROUTES_JSON);
    const routes = loadOracleRebaseRoutes({ ORACLE_REBASE_EXECUTION_ROUTES_JSON: text });
    assert.equal(lintOracleRebaseV3Route(routes.get("rebase-base-susds-drip-02"), { executor: EXECUTOR }).ok, true);
    const plan = plans.find((p) => p.opportunityId === "rebase-base-susds-drip-02");
    const built = buildOracleRebaseLivePlans({ accepted: [{ scanner: "rebase_arb", chainId: 8453, plan }], routes, executorByChain: new Map([[8453, EXECUTOR]]) });
    assert.equal(built.plans.length, 1, JSON.stringify(built.skipped));
  });

  it("missing vault contract -> needs_owner; Pendle plans -> needs_owner (no template)", async () => {
    const plans = await rebasePlans();
    const pendle = { kind: "PENDLE_PARITY_ARB_PLAN", scanner: "pendle_arb", opportunityId: "pendle-eth-1", chain: "ethereum", chainId: 1 };
    const res = generateForBot({ bot: "oracle_rebase_bot", candidates: [...plans.map(ser), pendle], botConfig: REBASE_VAULTS, ownerBook: ownerBook() });
    const k = byKey(res);
    assert.equal(k["rebase-hyperevm-khype-03"].status, "needs_owner");
    assert.ok(k["rebase-hyperevm-khype-03"].needsOwner.some((n) => n.field === "steps[].vault"));
    assert.equal(k["pendle-eth-1"].status, "needs_owner");
    assert.equal(Object.hasOwn(res.paste.ORACLE_REBASE_EXECUTION_ROUTES_JSON, "rebase-hyperevm-khype-03"), false);
  });

  it("a candidate the bot's route loader rejects (opportunityId not a valid route key) is reported with the reason", async () => {
    const plan = { ...ser((await rebasePlans()).find((p) => p.opportunityId === "rebase-base-susds-drip-02")), opportunityId: "rebase base/bad key" };
    const res = generateForBot({ bot: "oracle_rebase_bot", candidates: [plan], botConfig: [{ ...REBASE_VAULTS[0], opportunityId: "rebase base/bad key" }], ownerBook: ownerBook() });
    const d = res.drafts[0];
    assert.equal(d.status, "rejected");
    assert.match(d.reason, /^ROUTES_INVALID: .*invalid route key/);
  });
});

// ---------------------------------------------------------------------------------------------------------------
// evm_hidden_edges_bot (Morpho + Euler)
// ---------------------------------------------------------------------------------------------------------------
describe("evm_hidden_edges_bot", () => {
  const unwind = [{ kind: "raw", targetContract: T.SWAPPER, data: "0x12345678" }, { kind: "disableController" }];

  it("READY Morpho plan -> ready route that buildMorphoPreLiqPlans binds; Euler with owner unwind -> ready", async () => {
    const { morpho, euler } = await hiddenEdgesPlans();
    const jsonl = [...morpho.map((p) => alertLine("morpho", p)), ...euler.map((p) => alertLine("euler", p))].join("\n");
    const vault = euler[0].vault;
    const res = generateForBot({ bot: "evm_hidden_edges_bot", candidates: parseCandidatesText(jsonl), ownerBook: ownerBook({ eulerUnwinds: { [vault]: unwind } }) });
    const k = byKey(res);
    const mkt = "0x" + "ab".repeat(32);
    assert.equal(k[mkt].status, "ready", JSON.stringify(k[mkt].needsOwner) + k[mkt].reason);
    assert.equal(k[vault].status, "ready", JSON.stringify(k[vault].needsOwner) + k[vault].reason);
    // both sample plans on this liability vault merge into one route listing every collateral leg
    const legs = [...new Set(euler.flatMap((p) => p.steps.filter((s) => s.op === "Vault.liquidate").map((s) => s.collateral.toLowerCase())))].sort();
    assert.deepEqual(k[vault].route.collaterals, legs);
    assert.ok(legs.length >= 2);
    assert.deepEqual(res.skipped.map((s) => s.reason.split(" ")[0]).sort(), ["MORPHO_NOT_READY", "MORPHO_NOT_READY"]);
    const files = reviewFiles(res);
    const mText = files.find((f) => f.name.endsWith("HIDDEN_EDGES_MORPHO_ROUTES_JSON.json")).text;
    const eText = files.find((f) => f.name.endsWith("HIDDEN_EDGES_EULER_ROUTES_JSON.json")).text;
    const routes = loadHiddenEdgesRoutes({ HIDDEN_EDGES_MORPHO_ROUTES_JSON: mText, HIDDEN_EDGES_EULER_ROUTES_JSON: eText });
    const ready = morpho.find((p) => p.level === "READY");
    const built = buildMorphoPreLiqPlans({ morphoPlans: [ready], routes: routes.morpho, executorByChain: new Map([[1, EXECUTOR]]), chainId: 1 });
    assert.equal(built.plans.length, 1, JSON.stringify(built.skipped));
    const r = routes.euler.get(vault);
    const owner = A(0xa11);
    const items = buildEulerUnwindItems(r.items, { liquidator: evcSubAccount(owner, 255), owner, liabilityVault: vault, evc: A(0xe7c), collaterals: r.collaterals, nowMs: NOW });
    assert.equal(items.length, 3);
  });

  it("missing Morpho market params / Euler verifier -> needs_owner, nothing written", async () => {
    const { morpho, euler } = await hiddenEdgesPlans();
    const book = ownerBook({ morphoMarkets: {}, eulerUnwinds: { [euler[0].vault]: unwind } });
    delete book.chains[143].eulerSwapVerifier;
    const res = generateForBot({ bot: "evm_hidden_edges_bot", candidates: [...morpho, ...euler].map(ser), ownerBook: book });
    for (const d of res.drafts) assert.equal(d.status, "needs_owner", d.key);
    assert.ok(byKey(res)[euler[0].vault].needsOwner.some((n) => n.field === "items[last].verifier"));
    assert.equal(reviewFiles(res).some((f) => f.name.endsWith("_ROUTES_JSON.json")), false);
  });

  it("an owner-book loanToken that is not the market's on-chain loan token -> needs_owner, nothing written", async () => {
    const { morpho } = await hiddenEdgesPlans();
    const mkt = "0x" + "ab".repeat(32);
    const book = ownerBook({ morphoMarkets: { [mkt]: { loanToken: T.USDC, collateralToken: T.WETH, unwindFee: "500" } } });
    const res = generateForBot({ bot: "evm_hidden_edges_bot", candidates: morpho.map(ser), ownerBook: book });
    const d = byKey(res)[mkt];
    assert.equal(d.status, "needs_owner");
    assert.ok(d.needsOwner.some((n) => n.field === "loanToken" && n.why.includes(T.MLOAN)), JSON.stringify(d.needsOwner));
    assert.equal(reviewFiles(res).some((f) => f.name.endsWith("HIDDEN_EDGES_MORPHO_ROUTES_JSON.json")), false);
  });

  it("routes the bot's builders reject are reported with their reasons", async () => {
    const { morpho, euler } = await hiddenEdgesPlans();
    const ready = ser(morpho.find((p) => p.level === "READY"));
    const lying = { ...ready, opportunityId: "lying", borrower: A(0xbad) }; // calldata borrower differs from the plan
    const badUnwind = [{ kind: "raw", targetContract: T.SWAPPER, data: "0x12345678", onBehalfOfAccount: A(0xbeef) }];
    const res = generateForBot({ bot: "evm_hidden_edges_bot", candidates: [lying, ser(euler[0])], ownerBook: ownerBook({ eulerUnwinds: { [euler[0].vault]: badUnwind } }) });
    const k = byKey(res);
    assert.equal(k["0x" + "ab".repeat(32)].status, "rejected");
    assert.match(k["0x" + "ab".repeat(32)].reason, /^PLAN_INVALID: .*calldata borrower differs from the plan/);
    assert.equal(k[euler[0].vault].status, "rejected");
    assert.match(k[euler[0].vault].reason, /^ROUTES_INVALID: .*liquidator sub-account/);
  });
});

// ---------------------------------------------------------------------------------------------------------------
// univ4_fluid_bot
// ---------------------------------------------------------------------------------------------------------------
describe("univ4_fluid_bot", () => {
  const execution = (over = {}) => ({
    chainId: 1, path: "FLASH_STEPS", profitToken: T.USDC, minProfit: "1", profitTokenDecimals: 6, profitTokenPriceUsd: "1",
    flash: { kind: "MORPHO", provider: T.MORPHO, loanToken: T.USDC, amount: "1000000000" },
    steps: [
      { kind: "fluidSwapIn", dex: A(0xf1), swap0to1: true, tokenIn: T.USDC, tokenOut: T.WETH, to: "$EXECUTOR" },
      { kind: "uniV3ExactInputSingle", router: T.ROUTER, tokenIn: T.WETH, tokenOut: T.USDC, fee: "500", recipient: "$EXECUTOR" },
    ],
    ...over,
  });
  const feed = (exec) => ({
    univ4Opportunities: [{ opportunityId: "univ4-symbols-only", chain: "ethereum", settlementToken: "USDC", hops: [{ hopId: "h1", poolId: "v4-eth-usdc-weth", venue: "univ4", tokenIn: "USDC", tokenOut: "WETH" }] }],
    fluidDexSpreads: [{ opportunityId: "fluid-with-execution", chain: "ethereum", fluidPoolId: "fluid-eth-weth-usdc", token0: "WETH", token1: "USDC", execution: exec }],
    oevAuctions: [{ auctionId: "oev-1" }],
  });

  it("a candidate carrying an execution block -> validated by buildUniv4FluidLivePlans and ready", () => {
    const res = generateForBot({ bot: "univ4_fluid_bot", candidates: parseCandidatesText(JSON.stringify(feed(execution()))), ownerBook: ownerBook() });
    const k = byKey(res);
    assert.equal(k["fluid-with-execution"].status, "ready", k["fluid-with-execution"].reason);
    const text = canonicalJson(res.paste.UNIV4_FLUID_EXECUTION_ROUTES_JSON);
    const routes = loadUniv4FluidRoutes({ UNIV4_FLUID_EXECUTION_ROUTES_JSON: text });
    // since PR #733 the builder needs the runtime hook gate; this route has no V4 pools, so a passing gate lists none
    const gateById = new Map([["fluid-with-execution", { hookSafetyPassed: true, v4Pools: [] }]]);
    const built = buildUniv4FluidLivePlans({ candidates: [{ opportunityId: "fluid-with-execution" }], routes, executorByChain: new Map([[1, EXECUTOR]]), gateById });
    assert.equal(built.plans.length, 1, JSON.stringify(built.skipped));
    // and without a gate verdict the bot itself still refuses it (the generator never replaces the runtime gate)
    const ungated = buildUniv4FluidLivePlans({ candidates: [{ opportunityId: "fluid-with-execution" }], routes, executorByChain: new Map([[1, EXECUTOR]]) });
    assert.equal(ungated.skipped[0]?.reason, "HOOK_GATE_MISSING");
  });

  it("symbol-only feed rows -> needs_owner skeleton (steps, profit floor) and never written", () => {
    const res = generateForBot({ bot: "univ4_fluid_bot", candidates: parseCandidatesText(JSON.stringify(feed(execution()))), ownerBook: ownerBook() });
    const d = byKey(res)["univ4-symbols-only"];
    assert.equal(d.status, "needs_owner");
    assert.equal(d.route.poolManager, T.PM);
    assert.equal(d.route.profitToken, T.USDC);
    assert.ok(d.needsOwner.some((n) => n.field === "steps"));
    const noPm = ownerBook();
    delete noPm.chains[1].univ4PoolManager;
    const d2 = byKey(generateForBot({ bot: "univ4_fluid_bot", candidates: parseCandidatesText(JSON.stringify(feed(execution()))), ownerBook: noPm }))["univ4-symbols-only"];
    assert.ok(d2.needsOwner.some((n) => n.field === "poolManager"));
    assert.equal(Object.hasOwn(res.paste.UNIV4_FLUID_EXECUTION_ROUTES_JSON, "univ4-symbols-only"), false);
  });

  it("an execution block the bot rejects (minProfit 0) is reported with the bot's reason", () => {
    const res = generateForBot({ bot: "univ4_fluid_bot", candidates: parseCandidatesText(JSON.stringify(feed(execution({ minProfit: "0" })))), ownerBook: ownerBook() });
    const d = byKey(res)["fluid-with-execution"];
    assert.equal(d.status, "rejected");
    assert.match(d.reason, /^V3_ZERO_MIN_PROFIT: /);
  });
});

// ---------------------------------------------------------------------------------------------------------------
// CLI: review folder, overwrite rule, determinism, forbidden paths
// ---------------------------------------------------------------------------------------------------------------
describe("CLI", () => {
  const tmp = () => fs.mkdtempSync(path.join(os.tmpdir(), "apex-route-gen-"));

  it("writes review + paste files, refuses to overwrite without --force, and is byte-for-byte deterministic", () => {
    const dir = tmp();
    try {
      const { jsonl } = depegAlerts();
      fs.writeFileSync(path.join(dir, "events.jsonl"), `${jsonl}\n${JSON.stringify({ ts: NOW, type: "HALTED", reason: "x" })}\n`);
      fs.writeFileSync(path.join(dir, "pools.json"), JSON.stringify(DEPEG_POOLS));
      fs.writeFileSync(path.join(dir, "book.json"), JSON.stringify(ownerBook()));
      const argv = ["--bot", "stablecoin_depeg_bot", "--candidates", "events.jsonl", "--bot-config", "pools.json", "--owner-book", "book.json", "--out", "review"];
      const logs = [];
      const first = runCli(argv, { cwd: dir, log: (s) => logs.push(s) });
      const names = first.written.map((p) => path.basename(p)).sort();
      assert.deepEqual(names, ["stablecoin_depeg_bot.STABLE_DEPEG_EXECUTION_ROUTES_JSON.json", "stablecoin_depeg_bot.review.json", "stablecoin_depeg_bot.review.md"]);
      assert.ok(logs.some((l) => /ready 1, needs_owner \d+, rejected 0/.test(l)), logs.join("\n"));
      const snapshot = Object.fromEntries(first.written.map((p) => [path.basename(p), fs.readFileSync(p, "utf8")]));
      assert.throws(() => runCli(argv, { cwd: dir, log: () => {} }), (e) => e.code === "WOULD_OVERWRITE");
      const second = runCli([...argv, "--force"], { cwd: dir, log: () => {} });
      for (const p of second.written) assert.equal(fs.readFileSync(p, "utf8"), snapshot[path.basename(p)], path.basename(p));
      assert.equal(fs.readdirSync(path.join(dir, "review")).some((n) => n.startsWith(".env")), false);
      const md = snapshot["stablecoin_depeg_bot.review.md"];
      assert.match(md, /\| eth-crvusd-usde-curve-ng \|.*\| needs_owner \|/);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("never opens env, key or state/mainnet files and validates its arguments", () => {
    const dir = tmp();
    try {
      fs.writeFileSync(path.join(dir, ".env.local"), "X=1\n");
      assert.throws(() => runCli(["--bot", "stablecoin_depeg_bot", "--candidates", ".env.local", "--out", "o"], { cwd: dir, log: () => {} }), (e) => e.code === "FORBIDDEN_PATH");
      assert.throws(() => runCli(["--bot", "stablecoin_depeg_bot", "--owner-book", "operator.key", "--out", "o"], { cwd: dir, log: () => {} }), (e) => e.code === "FORBIDDEN_PATH");
      assert.equal(isForbiddenPath(path.join(dir, "state", "mainnet", "plans.json")), true);
      assert.equal(isForbiddenPath(path.join(dir, "state", "paper", "stablecoin_depeg_bot", "events.jsonl")), false);
      assert.throws(() => runCli(["--all", "--candidates", "x.json"], { cwd: dir, log: () => {} }), (e) => e.code === "BAD_ARGS");
      assert.throws(() => runCli(["--bot", "nope"], { cwd: dir, log: () => {} }), (e) => e.code === "BAD_ARGS");
      assert.throws(() => runCli([], { cwd: dir, log: () => {} }), (e) => e.code === "BAD_ARGS");
      assert.equal(fs.existsSync(path.join(dir, "o")), false);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("--all with an empty state root writes one review per bot and no paste files", () => {
    const dir = tmp();
    try {
      const res = runCli(["--all", "--state-root", "paper", "--out", "review"], { cwd: dir, log: () => {} });
      assert.equal(res.written.length, 8); // review.md + review.json for each of the 4 bots
      assert.equal(res.written.some((p) => p.endsWith("_ROUTES_JSON.json")), false);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("canonical JSON refuses floats and sorts keys", () => {
    assert.throws(() => canonicalJson({ minProfit: 1.5 }), (e) => e.code === "FLOAT_REFUSED");
    assert.equal(canonicalJson({ b: 1, a: [{ d: 2n, c: "x" }] }), '{"a":[{"c":"x","d":"2"}],"b":1}');
    assert.equal(typeof revive({ optimalFlashUsdMicro: "5" }).optimalFlashUsdMicro, "bigint");
  });
});
