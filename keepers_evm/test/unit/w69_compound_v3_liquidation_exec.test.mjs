// W69 PR 2 (lane-b): Compound v3 absorb + buyCollateral execution plan. Offline mocks only. The sealed V3 executor's
// executeFlashSteps (FLASH_MORPHO) is bound to Comet.absorb + Comet.buyCollateral + SwapRouter02; the storefront is read
// and modelled exactly, the swap is quoted by QuoterV2, and the exact calldata is simulated at the scan's pin on >= 2
// providers that must agree. Disarmed: recorded in keeper_status.json, never sent.
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { after, describe, it } from "node:test";

import * as X from "../../compound_v3_liquidation_exec.mjs";
import * as C from "../../compound_v3_borrower_scan.mjs";
import * as E from "../../executor_v3_encoder.mjs";
import * as L from "../../evm_live_signer.mjs";
import { UNIV3_VENUES, FN as UFN } from "../../aave_v3_liquidation_exec.mjs";
import * as J from "../../aave_v3_handoff_journal.mjs";
import { cometQuoteCollateral } from "../../flashloan_cascade_planner.mjs";
import { keeperLiveSpec } from "../../keeper_live_plans.mjs";
import { keeperCascadeSettings, loadRunnerConfig, main, runKeeperCycle } from "../../keeper_runner.mjs";
import { FN_AGGREGATE3, MULTICALL3_ADDRESS, RpcAnswerError, abiDecode, abiEncode, defineFn, keccak256, makeFailoverRpc, openScanQuorum, toQuantity } from "../../../evm_hidden_edges_bot/rpc_and_safety.mjs";
import { armedEnv, createMockEvm, tempDir, writeKeyFile } from "./live_harness.mjs";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(HERE, "..", "..", "..");
const E6 = 10n ** 6n;
const E8 = 10n ** 8n;
const WAD = 10n ** 18n;
const MAXU = (1n << 256n) - 1n;
const addr = (n) => `0x${BigInt(n).toString(16).padStart(40, "0")}`;
const word = (a) => `0x${"0".repeat(24)}${a.slice(2)}`;
const HOSTS = ["https://rpc.alpha.invalid/k", "https://rpc.beta.invalid/k"];
const NOW_MS = 1_800_000_000_000;
const NOW_S = BigInt(NOW_MS / 1000);
const HEAD = 21_900_000n;
const HASH = `0x${"ab".repeat(32)}`;
const BASE_FEE = 7n;
const MK = C.COMPOUND_V3_DEPLOYMENTS[1].markets.usdc;
const [COMET, USDC] = [MK.comet, MK.baseToken];
const WETH = X.WRAPPED_NATIVE[1];
const WBTC = addr(0xb7b7);
const [BFEED, WFEED, BTCFEED] = [addr(0xf0), addr(0xf1), addr(0xf2)];
const MORPHO = X.MORPHO_BLUE[1];
const V1 = UNIV3_VENUES[1];
const LIQ = addr(0x1002);
const EXEC = addr(0xe3e3);
const OPERATOR = addr(0x0a0a);
const SEND_METHODS = /send|sign|Bundle|PrivateTransaction/i;
const SETTINGS = keeperCascadeSettings({});
const FLASH_STEPS_ARGS = ["uint8", "address", "address", "uint256", `${E.STEP_TUPLE}[]`, "address", "uint256"];
const LF_WETH = 930_000_000_000_000_000n;
const LF_WBTC = 900_000_000_000_000_000n;
const BUY_SEL = defineFn(X.BUY_COLLATERAL_SIG, ["address", "uint256", "uint256", "address"], []).selector.toLowerCase();

// ---- chain truth: the USDC Comet (6-decimal base), one liquidatable account holding 5 WETH ----------------------------
function chain() {
  return {
    sfpf: 600_000_000_000_000_000n, target: 20_000_000n * E6, reserves: 11_000_000n * E6, baseScale: E6,
    prices: { [BFEED]: E8, [WFEED]: 3_000n * E8, [BTCFEED]: 60_000n * E8 },
    collateralReserves: { [WETH]: 0n, [WBTC]: 0n },
    morphoBalance: 50_000_000n * E6,
    account: { debt: 10_000n * E6, coll: { [WETH]: 5n * WAD } },
    // QuoterV2: USDC out per 1e18 of WETH by fee tier (null = no pool -> revert); WBTC has no pool
    rates: { 100: null, 500: 2_990n * E6, 3_000: 2_970n * E6, 10_000: null },
    operator: OPERATOR, simProfit: 500n * E6, gas: 700_000n, baseFee: BASE_FEE, quoteSkew: 0n,
  };
}
const ASSETS = [
  { offset: 0n, asset: WETH, priceFeed: WFEED, scale: WAD, liquidationFactor: LF_WETH },
  { offset: 1n, asset: WBTC, priceFeed: BTCFEED, scale: E8, liquidationFactor: LF_WBTC },
];
const MODEL = (s) => ({ storeFrontPriceFactor: s.sfpf, basePrice: s.prices[BFEED], baseScale: s.baseScale });
const assetModel = (s, a) => ({ asset: a.asset, price: s.prices[a.priceFeed], scale: a.scale, liquidationFactor: a.liquidationFactor });
const SEL = new Map([...Object.entries(X.FN), ...Object.entries(C.FN), ...Object.entries(UFN).map(([k, f]) => [`u_${k}`, f])].map(([k, fn]) => [fn.selector.toLowerCase(), [k, fn]]));
const MC3_VIEWS = new Map(["getChainId()", "getBlockNumber()", "getCurrentBlockTimestamp()", "getBasefee()"].map((sig) => [defineFn(sig, [], ["uint256"]).selector.toLowerCase(), sig]));
const REVERT = Symbol("revert");
function answer(s, target, name, args) {
  if (target !== COMET && target !== V1.quoter && target !== V1.router && target !== EXEC && target !== USDC) {
    // the other Comets of chain 1 (scan only): verified base token, one asset, nobody borrowing
    const mk = Object.values(C.COMPOUND_V3_DEPLOYMENTS[1].markets).find((m) => m.comet === target);
    assert.ok(mk, `unmocked target ${target}`);
    if (name === "baseToken") return [mk.baseToken];
    if (name === "baseTokenPriceFeed") return [BFEED];
    if (name === "numAssets") return [1n];
    if (name === "getAssetInfo") return args[0] === 0n ? [0n, WETH, WFEED, WAD, 0n, 0n, LF_WETH, 0n] : REVERT;
    if (name === "isLiquidatable") return [false];
    if (name === "borrowBalanceOf") return [0n];
    if (name === "baseScale") return [E6];
    if (name === "totalsBasic") return [10n ** 15n, 10n ** 15n, 0n, 0n, 0n, 0n, NOW_S, 0n];
    throw new Error(`unmocked ${name} on another Comet`);
  }
  const acct = args[0] === LIQ ? s.account : null;
  switch (name) {
    case "baseToken": return [USDC];
    case "baseTokenPriceFeed": return [BFEED];
    case "numAssets": return [BigInt(ASSETS.length)];
    case "getAssetInfo": {
      const a = ASSETS[Number(args[0])];
      return a ? [a.offset, a.asset, a.priceFeed, a.scale, 0n, 0n, a.liquidationFactor, 0n] : REVERT;
    }
    case "isLiquidatable": return [acct !== null];
    case "borrowBalanceOf": return [acct?.debt ?? 0n];
    // the scan's R9 cross-check (getAssetInfo's liquidateCollateralFactor is 0 here, so a debtor is liquidatable)
    case "totalsBasic": return [10n ** 15n, 10n ** 15n, 0n, 0n, 0n, 0n, NOW_S, 0n];
    case "userBasic": return acct ? [-acct.debt, 0n, 0n, ASSETS.reduce((m, a, i) => ((acct.coll[a.asset] ?? 0n) > 0n ? m | (1n << BigInt(i)) : m), 0n), 0n] : [0n, 0n, 0n, 0n, 0n];
    case "userCollateral": return [acct?.coll[args[1]] ?? 0n, 0n];
    case "storeFrontPriceFactor": return [s.sfpf];
    case "targetReserves": return [s.target];
    case "getReserves": return [s.reserves];
    case "baseScale": return [s.baseScale];
    case "getPrice": return [s.prices[args[0]]];
    case "getCollateralReserves": return [s.collateralReserves[args[0]]];
    case "quoteCollateral": {
      try {
        return [cometQuoteCollateral(MODEL(s), assetModel(s, ASSETS.find((a) => a.asset === args[0])), args[1]) + s.quoteSkew + (args[1] !== X.QUOTE_PROBE_BASE ? s.quoteSkewAtAmount ?? 0n : 0n)];
      } catch {
        return REVERT; // Comet divides by a zero discounted price
      }
    }
    case "balanceOf": return [args[0] === MORPHO ? s.morphoBalance : 0n];
    case "u_factory": return [V1.factory];
    case "u_operator": return [s.operator];
    case "u_quote": {
      const rate = args[0] === WETH ? s.rates[Number(args[3])] : args[0] === WBTC ? s.btcRates?.[Number(args[3])] : null;
      return rate == null ? REVERT : [(args[2] * rate) / (args[0] === WETH ? WAD : E8), 0n, 1n, 100_000n];
    }
    default: throw new Error(`unmocked ${name}`);
  }
}
/** One provider over the shared truth `st`; `over` replaces fields for this provider only (a lying / down provider). */
function node(st, over = {}) {
  const n = {
    methods: [], sims: 0, estimates: 0, quotes: 0, simData: [],
    async call(method, params = []) {
      n.methods.push(method);
      const s = { ...st, ...over };
      if (method === "eth_chainId") return "0x1";
      if (method === "eth_blockNumber") return toQuantity(HEAD);
      if (method === "eth_getBlockByNumber") return { number: toQuantity(HEAD), hash: HASH, timestamp: toQuantity(NOW_S), baseFeePerGas: toQuantity(s.baseFee) };
      if (method === "eth_getLogs") {
        const f = params[0];
        return f.address !== COMET ? [] : [{ address: COMET, topics: [C.COMET_TOPICS.Withdraw, word(LIQ), word(addr(0x77))], blockNumber: toQuantity(HEAD - 10n), data: "0x" }]
          .filter((l) => BigInt(l.blockNumber) >= BigInt(f.fromBlock) && BigInt(l.blockNumber) <= BigInt(f.toBlock));
      }
      if (method === "eth_estimateGas") {
        n.estimates++;
        assert.deepEqual(params[1], { blockHash: HASH, requireCanonical: true }, "estimateGas is pinned to the scan block's hash (#833 R1)");
        if (s.down) throw Object.assign(new Error("down"), { transport: true, network: true });
        return toQuantity(s.gas);
      }
      assert.equal(method, "eth_call");
      if (params[1]?.blockHash !== HASH) throw new Error("header not found");
      if (params[0].to.toLowerCase() === EXEC) {
        n.sims++;
        n.simData.push(params[0].data);
        assert.equal(params[0].from, OPERATOR, "simulated from the executor's operator");
        if (s.down) throw Object.assign(new Error("down"), { transport: true, network: true });
        if (s.simRevert) throw new RpcAnswerError("execution reverted", 3, s.simRevert);
        const decoded = E.abiDecode(FLASH_STEPS_ARGS, `0x${params[0].data.slice(10)}`);
        const minProfit = decoded[6];
        // R5: Comet's buyCollateral pulls exactly baseAmount (doTransferIn); a smaller approval fails that step
        const buyAt = decoded[4].findIndex((st) => String(st[6]).slice(0, 10) === BUY_SEL);
        if (buyAt >= 0) {
          const baseAmount = E.abiDecode(["address", "uint256", "uint256", "address"], `0x${String(decoded[4][buyAt][6]).slice(10)}`)[2];
          const pulls = s.pullsLess ? baseAmount - 1n : baseAmount;
          if (decoded[4][buyAt][4] < pulls) throw new RpcAnswerError("execution reverted", 3, E.encodeV3Error("StepFailed(uint256)", [BigInt(buyAt)]));
        }
        if (minProfit > s.simProfit) throw new RpcAnswerError("execution reverted", 3, E.encodeV3Error("InsufficientProfit(uint256,uint256)", [s.simProfit, minProfit]));
        return "0x";
      }
      const [calls] = abiDecode(FN_AGGREGATE3.inTypes, `0x${params[0].data.slice(10)}`);
      return abiEncode(FN_AGGREGATE3.outTypes, [calls.map(([target, , cd]) => {
        const sel = cd.slice(0, 10).toLowerCase();
        const view = String(target).toLowerCase() === MULTICALL3_ADDRESS ? MC3_VIEWS.get(sel) : null;
        if (view) return [true, abiEncode(["uint256"], [view === "getChainId()" ? 1n : view === "getBlockNumber()" ? HEAD : view === "getBasefee()" ? s.baseFee : NOW_S])];
        const [name, fn] = SEL.get(sel) ?? [];
        assert.ok(fn, `unexpected selector ${sel}`);
        if (name === "u_quote") n.quotes++;
        const v = answer(s, String(target).toLowerCase(), name, abiDecode(fn.inTypes, `0x${cd.slice(10)}`));
        return v === REVERT ? [false, "0x"] : [true, abiEncode(fn.outTypes, v)];
      })]);
    },
  };
  return n;
}
const rpcOver = (nodes) => makeFailoverRpc(HOSTS, { expectChainId: 1, retries: 0, clientFactory: (u) => nodes[HOSTS.indexOf(u)] });
const quorumOf = (nodes) => openScanQuorum(rpcOver(nodes), { chainId: 1, nowMs: NOW_MS, maxHeadLagS: 30, concurrency: 64 });
/** A scan candidate exactly as compound_v3_borrower_scan.mjs hands it over (asset infos non-enumerable). */
const candidate = (st, assets = ASSETS) => Object.defineProperties({
  market: "usdc", comet: COMET, baseToken: USDC, borrower: LIQ, borrowBalance: st.account.debt,
  collateralReadable: true, collateral: Object.entries(st.account.coll).map(([asset, balance]) => ({ asset, balance })),
}, { assets: { value: assets }, baseFeed: { value: BFEED } });
async function run(st, nodes, { executor = EXEC, settings = SETTINGS, chainId = 1, cands = [candidate(st)] } = {}) {
  const q = await quorumOf(nodes);
  const out = await X.createCompoundV3ExecPlanner({ executors: new Map([[chainId, executor]]), settings })({ quorum: q, chainId, candidates: cands });
  return { ...out, r: out.results[0] };
}
const tmp = [];
after(() => tmp.forEach((d) => fs.rmSync(d, { recursive: true, force: true })));
const mkTmp = (p) => {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), p));
  tmp.push(d);
  return d;
};

// =====================================================================================================================
describe("W69 Compound v3 execution: executor capability guard (sealed ApexAtomicFlashExecutorV3.sol, read-only)", () => {
  const sol = fs.readFileSync(path.join(ROOT, "contracts", "ApexAtomicFlashExecutorV3.sol"), "utf8");
  it("the sealed source still has executeFlashSteps(FLASH_MORPHO) -> flashLoan -> onMorphoFlashLoan approving the exact amount back", () => {
    assert.match(sol, /uint8 public constant FLASH_MORPHO = 0;/);
    assert.match(sol, /IMorphoFlashV3\(provider\)\.flashLoan\(loanToken, amount, data\);/);
    assert.match(sol, /function onMorphoFlashLoan\(uint256 assets, bytes calldata data\) external \{[\s\S]*?_forceApprove\(token, msg\.sender, amount\);/);
    assert.match(sol, /if \(erc20In\) _forceApprove\(s\.tokenIn, s\.target, use\);/, "MODE_CALL approves exactly the step amount");
    assert.match(sol, /if \(erc20In && s\.mode == MODE_CALL\) _approve\(s\.tokenIn, s\.target, 0\);/, "and resets it to 0");
  });
  it("absorb and buyCollateral are not approval-granting selectors (sealed list and the encoder's)", () => {
    const [absorb, buy] = [L.functionSelector(X.ABSORB_SIG), L.functionSelector(X.BUY_COLLATERAL_SIG)];
    assert.deepEqual([absorb, buy], ["0xc3cecfd2", "0xe4e6e779"]);
    for (const sel of [absorb, buy]) {
      assert.ok(!E.FORBIDDEN_SELECTORS.includes(sel));
      assert.equal(sol.includes(sel), false, `${sel} on the sealed forbidden list`);
    }
    const forbidden = [...sol.matchAll(/sel == (0x[0-9a-f]{8})/g)].map((m) => m[1]);
    assert.equal(forbidden.length, 10);
    assert.deepEqual([...forbidden].sort(), [...E.FORBIDDEN_SELECTORS].sort(), "the encoder mirrors the sealed list");
  });
  it("the bound call: Morpho flash of baseAmount, absorb(executor, accounts), buyCollateral (fixed base, collateral measured), swap at the live amount", () => {
    const b = X.buildCompoundV3AbsorbBuyCall({
      executor: EXEC, morpho: MORPHO, comet: COMET, router: V1.router, baseToken: USDC, asset: WETH, accounts: [LIQ], baseAmount: 14_000n * E6,
      minAmount: 4n * WAD, feeTier: 500n, baseUnitsPerEth: 3_000n * E6, minNetProfitWei: 10n ** 15n,
    });
    assert.equal(b.selector, E.V3_SELECTORS.executeFlashSteps);
    const [kind, provider, loan, amount, steps, profitToken, minProfit] = E.abiDecode(FLASH_STEPS_ARGS, `0x${b.data.slice(10)}`);
    assert.deepEqual([kind, provider, loan, amount, profitToken, minProfit], [0n, MORPHO, USDC, 14_000n * E6, USDC, 1n]);
    const [s0, s1, s2] = steps;
    const ZERO = "0x0000000000000000000000000000000000000000";
    assert.deepEqual(s0.slice(0, 6), [COMET, ZERO, ZERO, 0n, 0n, 0n], "absorb moves no token");
    assert.deepEqual(E.abiDecode(["address", "address[]"], `0x${s0[6].slice(10)}`), [EXEC, [LIQ]]);
    assert.deepEqual(s1.slice(0, 6), [COMET, USDC, WETH, 0n, 14_000n * E6, 0n]);
    assert.deepEqual(E.abiDecode(["address", "uint256", "uint256", "address"], `0x${s1[6].slice(10)}`), [WETH, 4n * WAD, 14_000n * E6, EXEC]);
    assert.deepEqual(s2.slice(0, 6), [V1.router, WETH, USDC, 0n, 0n, 132n]);
    assert.equal(E.abiDecode(["address", "address", "uint24", "address"], `0x${s2[6].slice(10)}`)[3], EXEC, "swap proceeds return to the executor");
    assert.equal(b.profitToWei(300n * E6), 10n ** 17n - (10n ** 15n - 1n));
    // nothing to absorb (standing storefront inventory only): no absorb step
    const noAbsorb = X.buildCompoundV3AbsorbBuyCall({ executor: EXEC, morpho: MORPHO, comet: COMET, router: V1.router, baseToken: USDC, asset: WETH, accounts: [], baseAmount: E6, minAmount: 1n, feeTier: 500n, baseUnitsPerEth: 3_000n * E6, minNetProfitWei: 1n });
    assert.equal(E.abiDecode(FLASH_STEPS_ARGS, `0x${noAbsorb.data.slice(10)}`)[4].length, 2);
  });
});

describe("W69 Compound v3 execution: exact storefront model (comet @ f766f515 CometWithExtendedAssetList.sol)", () => {
  it("quoteCollateral (:1149-1161): discount = storeFront x (1 - liquidationFactor); floor at each mulFactor and division", () => {
    const s = chain();
    const a = assetModel(s, ASSETS[0]);
    // discount 0.6 x 0.07 = 0.042 -> WETH at 3000 x 0.958 = 2874 USDC: 14,370 USDC buys exactly 5 WETH
    assert.equal(cometQuoteCollateral(MODEL(s), a, 14_370n * E6), 5n * WAD);
    const disc = (s.sfpf * (WAD - LF_WETH)) / WAD;
    const apd = (3_000n * E8 * (WAD - disc)) / WAD;
    for (const b of [1n, 999_999n, 14_370n * E6 + 7n]) assert.equal(cometQuoteCollateral(MODEL(s), a, b), (E8 * b * WAD) / apd / E6);
  });
  it("reserves after absorb (:1056-1112) fall by max(debt, deltaBalance); maxBuyBase is the largest base the Comet can fill", () => {
    const s = chain();
    const assets = new Map(ASSETS.map((x) => [x.asset, assetModel(s, x)]));
    // 5 WETH x 3000 x 0.93 = 13,950 USDC credited > 10,000 debt: reserves fall by 13,950
    const got = X.reservesAfterAbsorb({ reserves: s.reserves, basePrice: E8, baseScale: E6, assets }, [{ debt: 10_000n * E6, collateral: [{ asset: WETH, balance: 5n * WAD }] }]);
    assert.equal(got, s.reserves - 13_950n * E6);
    const under = X.reservesAfterAbsorb({ reserves: s.reserves, basePrice: E8, baseScale: E6, assets }, [{ debt: 20_000n * E6, collateral: [{ asset: WETH, balance: 5n * WAD }] }]);
    assert.equal(under, s.reserves - 20_000n * E6, "underwater: the protocol eats the whole debt");
    const a = assetModel(s, ASSETS[0]);
    const b = X.maxBuyBase(MODEL(s), a, 5n * WAD, 10n ** 12n);
    assert.ok(cometQuoteCollateral(MODEL(s), a, b) <= 5n * WAD && cometQuoteCollateral(MODEL(s), a, b + 1n) > 5n * WAD);
    assert.equal(X.maxBuyBase(MODEL(s), a, 5n * WAD, 1_000n * E6), 1_000n * E6, "flash capacity caps the buy");
    assert.equal(X.maxBuyBase(MODEL(s), a, 0n, E6), 0n);
  });
});

describe("W69 Compound v3 execution: storefront, quote, 2-provider simulation, gas and bid", () => {
  it("honest baseline: absorb + buy all 5 WETH at the storefront discount, best tier, agreed profit, net, cascade bid", async () => {
    const st = chain();
    const nodes = [node(st), node(st)];
    const { r, timing } = await run(st, nodes);
    assert.equal(r.status, "SIMULATED_READY", r.error);
    assert.equal(timing.execRounds, 3);
    assert.equal(r.storefront.reservesAfter, st.reserves - 13_950n * E6);
    assert.deepEqual(r.storefront.absorbed, [LIQ]);
    assert.equal(r.quote.asset, WETH);
    assert.equal(r.quote.feeTier, 500n, "the 500 tier out-quotes 3000");
    assert.equal(r.quote.baseAmount, X.maxBuyBase(MODEL(st), assetModel(st, ASSETS[0]), 5n * WAD, st.morphoBalance));
    assert.equal(r.quote.collateralOut, cometQuoteCollateral(MODEL(st), assetModel(st, ASSETS[0]), r.quote.baseAmount));
    assert.ok(5n * WAD - r.quote.collateralOut < 10n ** 12n, "buys (almost) all the absorbed WETH");
    assert.equal(r.quote.amountOut, (r.quote.collateralOut * 2_990n * E6) / WAD);
    assert.equal(r.simulatedProfit, 500n * E6);
    assert.equal(r.profitWei, (500n * E6 * WAD) / (3_000n * E6), "priced at the Comet's own WETH / USDC prices");
    assert.equal(r.gasUnits, 840_000n);
    assert.equal(r.netProfitWei, r.profitWei - 840_000n * BASE_FEE);
    assert.ok(r.priorityBidWei > 0n && r.netAfterBidWei === r.netProfitWei - r.priorityBidWei);
    assert.deepEqual(nodes.map((n) => [n.sims, n.estimates]), [[2, 1], [2, 1]], "R5: the main probe + the under-approved pull probe, one estimate");
    // the simulated calldata is the plan's (minProfit = MAX probe)
    const sim = E.abiDecode(FLASH_STEPS_ARGS, `0x${nodes[0].simData[0].slice(10)}`);
    assert.deepEqual([sim[0], sim[1], sim[2], sim[3], sim[6]], [0n, MORPHO, USDC, r.quote.baseAmount, MAXU]);
    assert.equal(Object.keys(r).includes("livePlan"), false);
    const lp = r.livePlan;
    assert.deepEqual([lp.kind, lp.chainId, lp.to, lp.source, lp.pricedAtBlock, lp.pricedAtBlockHash], ["V3", 1, EXEC, "compound_v3_absorb_buy", HEAD, HASH]);
    // R6: the id binds chain, Comet, base token, asset, the pin hash and the calldata keccak (the journal re-derives it)
    assert.equal(lp.id, J.compoundV3PlanId({ chainId: 1, comet: COMET, baseToken: USDC, asset: WETH, pinHash: HASH, calldataKeccak: r.calldataKeccak }));
    assert.equal(r.planId, lp.id);
    assert.deepEqual([lp.comet, lp.baseToken, lp.asset, lp.absorbed], [COMET, USDC, WETH, [LIQ]]);
    assert.equal(lp.expectedProfitWei, r.netProfitWei);
    assert.equal(X.compoundV3LivePlans({ chains: [{ candidates: [{ execution: r }, { execution: { status: "QUOTE_SHORTFALL" } }] }] }).length, 1);
  });

  it("reserves at or above targetReserves after the absorb -> NOT_FOR_SALE: buyCollateral is never quoted or simulated", async () => {
    for (const reserves of [20_000_000n * E6 + 13_950n * E6, 25_000_000n * E6]) {
      const st = { ...chain(), reserves };
      const nodes = [node(st), node(st)];
      const { r, timing } = await run(st, nodes);
      assert.equal(r.status, "NOT_FOR_SALE");
      assert.ok(r.storefront.reservesAfter >= st.target);
      assert.equal(timing.execRounds, 1);
      assert.deepEqual(nodes.map((n) => [n.quotes, n.sims, n.estimates]), [[0, 0, 0], [0, 0, 0]]);
    }
    const edge = { ...chain(), reserves: 20_000_000n * E6 + 13_950n * E6 - 1n }; // one unit under target after absorb
    assert.equal((await run(edge, [node(edge), node(edge)])).r.status, "SIMULATED_READY");
  });

  it("quote shortfall: the best pool returns less than the flash repayment + 1 -> QUOTE_SHORTFALL, nothing simulated; no pool -> NO_SWAP_ROUTE", async () => {
    const st = { ...chain(), rates: { 100: null, 500: 2_800n * E6, 3_000: 2_700n * E6, 10_000: null } }; // under the 2,874 storefront price
    const nodes = [node(st), node(st)];
    const { r } = await run(st, nodes);
    assert.equal(r.status, "QUOTE_SHORTFALL");
    assert.ok(r.quote.amountOut < r.quote.required);
    assert.equal(nodes[0].sims + nodes[1].sims, 0);
    const none = { ...chain(), rates: {} };
    assert.equal((await run(none, [node(none), node(none)])).r.status, "NO_SWAP_ROUTE");
  });

  it("revert on every provider -> SIM_REVERTED naming the executor error; disagreement -> SIM_PROVIDER_DISAGREEMENT; one down -> SIM_QUORUM_UNMET", async () => {
    const st = { ...chain(), simRevert: E.encodeV3Error("StepFailed(uint256)", [1n]) }; // e.g. NotForSale inside buyCollateral
    const { r } = await run(st, [node(st), node(st)]);
    assert.equal(r.status, "SIM_REVERTED");
    assert.equal(r.detail.revertSelector, E.encodeV3Error("StepFailed(uint256)", [1n]).slice(0, 10), "R4: the executor error as its selector, never text");
    assert.equal("error" in r, false);
    assert.equal(r.quote.asset, WETH, "the quote is recorded with the refusal");
    const ok = chain();
    assert.equal((await run(ok, [node(ok), node(ok, { simProfit: 501n * E6 })])).r.status, "SIM_PROVIDER_DISAGREEMENT");
    assert.equal((await run(ok, [node(ok), node(ok, { down: true })])).r.status, "SIM_QUORUM_UNMET");
  });

  it("storefront disagreement, a model mismatch or an unpriced native token is refused before any simulation", async () => {
    const st = chain();
    const lie = [node(st), node(st, { reserves: st.reserves - 1n })];
    const a = await run(st, lie);
    assert.equal(a.r.status, "QUOTE_STATE_MISMATCH");
    assert.equal(lie[0].sims + lie[1].sims, 0);
    const skew = { ...chain(), quoteSkew: 1n }; // quoteCollateral on chain is not the exact model
    assert.equal((await run(skew, [node(skew), node(skew)])).r.status, "MODEL_MISMATCH");
    // a Comet that prices no WETH (and whose base is not WETH): profit cannot be converted to wei, nothing simulated
    const noNative = { ...chain(), account: { debt: 10_000n * E6, coll: { [WBTC]: E8 } }, btcRates: { 500: 59_000n * E6 } };
    const nn = [node(noNative), node(noNative)];
    const rn = (await run(noNative, nn, { cands: [candidate(noNative, ASSETS.slice(1))] })).r;
    assert.equal(rn.status, "NO_NATIVE_PRICE");
    assert.deepEqual(nn.map((n) => [n.quotes, n.sims]), [[0, 0], [0, 0]], "refused before any quote");
  });

  it("live finding: an asset whose quoteCollateral reverts (depegged, discounted price floors to 0) is skipped, not the Comet", async () => {
    const st = { ...chain(), prices: { ...chain().prices, [BTCFEED]: 1n } }; // WBTC at 1e-8: quoteCollateral divides by 0
    const nodes = [node(st), node(st)];
    const { r } = await run(st, nodes);
    assert.equal(r.status, "SIMULATED_READY", r.error);
    assert.equal(r.quote.asset, WETH);
    // but an ABSORBED asset with no price cannot be modelled: refused
    const noPrice = { ...chain(), prices: { ...chain().prices, [WFEED]: 0n } };
    assert.equal((await run(noPrice, [node(noPrice), node(noPrice)])).r.status, "STOREFRONT_UNREADABLE");
  });

  it("live finding: legs worth less than the minimum net profit are never quoted; each leg is its own quote batch", async () => {
    const st = { ...chain(), collateralReserves: { [WETH]: 0n, [WBTC]: 1_000n } }; // 1e-5 WBTC of dust inventory
    const nodes = [node(st), node(st)];
    const { r } = await run(st, nodes);
    assert.equal(r.status, "SIMULATED_READY", r.error);
    assert.equal(nodes[0].quotes, 3 * 4, "3 WETH sizes x 4 tiers; the WBTC dust leg is never quoted");
    const quoteBatches = (n) => n.methods.filter((m) => m === "eth_call").length;
    assert.ok(quoteBatches(nodes[0]) >= 1 + 1 + 3, "storefront + shared + one batch per leg (+ simulation)");
    const dust = { ...chain(), account: { debt: 10_000n * E6, coll: { [WETH]: 10n ** 12n } } }; // 0.000001 WETH absorbed
    assert.equal((await run(dust, [node(dust), node(dust)])).r.status, "NO_COLLATERAL_FOR_SALE");
  });

  it("no executor -> EXECUTOR_NOT_CONFIGURED (quote recorded, 0 simulations); no flash capacity; capacity caps the buy; gas above profit", async () => {
    const st = chain();
    const nodes = [node(st), node(st)];
    const { r } = await run(st, nodes, { executor: null });
    assert.equal(r.status, "EXECUTOR_NOT_CONFIGURED");
    assert.equal(r.quote.feeTier, 500n);
    assert.equal(nodes[0].sims + nodes[1].sims + nodes[0].estimates + nodes[1].estimates, 0);
    const dry = { ...chain(), morphoBalance: 0n };
    assert.equal((await run(dry, [node(dry), node(dry)])).r.status, "NO_FLASH_CAPACITY");
    const thin = { ...chain(), morphoBalance: 1_000n * E6 };
    assert.equal((await run(thin, [node(thin), node(thin)])).r.quote.baseAmount, 1_000n * E6);
    const pricey = { ...chain(), simProfit: E6, baseFee: 100n * 10n ** 9n };
    assert.equal((await run(pricey, [node(pricey), node(pricey)])).r.status, "GAS_EXCEEDS_PROFIT");
    assert.equal((await run(st, [node(st), node(st)], { chainId: 10 })).r.status, "CHAIN_UNSUPPORTED");
  });
});

describe("W69 Compound v3 execution: signer handoff", () => {
  const envOf = (extra = {}) => ({
    KEEPER_LIVE_ARMED: "0", KEEPER_ENABLE_PEGKEEPER: "0", KEEPER_ENABLE_SKY: "0", KEEPER_ENABLE_AVANTIS: "0", KEEPER_CASCADE_LIVE_PLANS: "1",
    KEEPER_COMPOUND_V3_DISCOVERY: "1", KEEPER_COMPOUND_V3_CHAINS: "1", KEEPER_COMPOUND_V3_RPC_URLS_1: HOSTS.join(","),
    KEEPER_COMPOUND_V3_START_BLOCK_1: String(HEAD - 999n), KEEPER_EXECUTOR_V3_ADDRESS_1: EXEC, ...extra,
  });
  it("flags at 0: main --once records the fully simulated plan in keeper_status.json; no transport send, no calldata", async () => {
    const st = chain();
    const nodes = [node(st), node(st)];
    const dir = mkTmp("w69-comet-exec-");
    let liveFetches = 0;
    const deps = {
      stdout: { write: () => true }, stderr: { write: () => true }, now: () => NOW_MS, compoundV3RpcFactory: () => rpcOver(nodes),
      live: { fetchImpl: () => { liveFetches++; throw new Error("the signer transport must never be called"); } },
    };
    assert.equal(await main(["--once", "--state-dir", dir], envOf(), deps), 0); // cycle 1 + its index run
    assert.equal(await main(["--once", "--state-dir", dir], envOf(), deps), 0);
    const raw = fs.readFileSync(path.join(dir, "keeper_status.json"), "utf8");
    const doc = JSON.parse(raw);
    assert.equal(doc.broadcastedCount, 0);
    assert.equal("liveExecution" in doc, false);
    const c = doc.compoundV3Discovery.chains[0];
    assert.equal(c.status, "OK", c.error);
    const x = c.candidates.find((y) => y.borrower === LIQ).execution;
    assert.equal(x.status, "SIMULATED_READY", x.error);
    assert.equal(x.simulatedProfit, String(500n * E6));
    assert.equal(c.timing.execRounds, 3);
    assert.equal(raw.includes(E.V3_SELECTORS.executeFlashSteps.slice(2)), false, "no calldata in the status file");
    assert.equal(liveFetches, 0);
    const methods = new Set(nodes.flatMap((n) => n.methods));
    assert.deepEqual([...methods].filter((m) => SEND_METHODS.test(m)), []);
    for (const m of methods) assert.ok(["eth_chainId", "eth_blockNumber", "eth_getBlockByNumber", "eth_call", "eth_getLogs", "eth_estimateGas"].includes(m), m);
  });

  it("runner: a live session gets the simulated plan only with KEEPER_CASCADE_LIVE_PLANS=1; never another plan", async () => {
    const st = chain();
    const { r } = await run(st, [node(st), node(st)]);
    const discovery = async () => ({ chains: [{ chainId: 1, candidates: [{ borrower: LIQ, execution: r }, { borrower: addr(0x1003), execution: { status: "IN_COMET_PLAN" } }] }] });
    // R6 / R7: never inside the existing call; with the flag, the plan follows in its OWN call through the journal
    for (const [flag, want] of [["0", 0], ["1", 1]]) {
      const dir = mkTmp("w69-comet-fwd-");
      const config = loadRunnerConfig({ KEEPER_LIVE_ARMED: "0", KEEPER_STATE_DIR: dir, KEEPER_ENABLE_PEGKEEPER: "0", KEEPER_ENABLE_SKY: "0", KEEPER_ENABLE_AVANTIS: "0" });
      config.cascade = keeperCascadeSettings({ KEEPER_CASCADE_LIVE_PLANS: flag });
      const seen = [];
      const live = { execute: async (a) => (seen.push(a), { planned: 0, broadcast: 0, results: [] }), statusFields: () => ({}) };
      await runKeeperCycle({ config, live, compoundV3Discovery: discovery, now: () => NOW_MS });
      assert.equal(seen.length, 1 + want);
      assert.equal(seen[0].cascadePlans, undefined, "the existing call never carries a Compound plan");
      const plans = seen[1]?.cascadePlans ?? [];
      assert.equal(plans.length, want, `flag ${flag}`);
      if (want) assert.equal(plans[0], r.livePlan);
    }
    // no live session (KEEPER_LIVE_ARMED=0): nothing is handed anywhere, whatever the forwarding flag
    const config = loadRunnerConfig({ KEEPER_LIVE_ARMED: "0", KEEPER_STATE_DIR: mkTmp("w69-comet-nolive-"), KEEPER_ENABLE_PEGKEEPER: "0", KEEPER_ENABLE_SKY: "0", KEEPER_ENABLE_AVANTIS: "0" });
    config.cascade = keeperCascadeSettings({ KEEPER_CASCADE_LIVE_PLANS: "1" });
    const out = await runKeeperCycle({ config, live: null, compoundV3Discovery: discovery, now: () => NOW_MS });
    assert.equal(out.broadcastedCount, 0);
    assert.equal("liveExecution" in out, false);
  });

  it("armed signer: the plan is re-simulated and journaled before send; a restart looks it up and never resends (idempotent id)", async () => {
    const st = chain();
    const { r } = await run(st, [node(st), node(st)]);
    const plan = r.livePlan;
    const again = (await run(st, [node(st), node(st)])).r.livePlan;
    assert.deepEqual([again.id, again.data], [plan.id, plan.data], "same pin -> same id and calldata");
    const dir = tempDir();
    try {
      const mock = createMockEvm({
        executor: EXEC,
        onCall: ({ to, data }) => {
          if (to !== EXEC) return null;
          const mp = E.abiDecode(FLASH_STEPS_ARGS, `0x${data.slice(10)}`)[6];
          return mp > 500n * E6 ? { revert: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [500n * E6, mp]) } : { result: "0x" };
        },
      });
      const keyFile = writeKeyFile(dir);
      const env = armedEnv("KEEPER", { keyFile, executor: EXEC, extra: { KEEPER_ENABLE_PEGKEEPER: "0", KEEPER_ENABLE_SKY: "0" } });
      const open = async () => L.openEvmLiveSession({
        config: L.resolveLiveArming(env, { ...keeperLiveSpec({}), requiresV3: () => true }).config, env, stateDir: path.join(dir, "state"),
        deps: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), breaker: { check: () => ({ ok: true }), recordRevert: () => {}, recordSuccess: () => {} } },
      });
      const signable = { ...plan, pricedAtBlock: undefined, pricedAtBlockHash: undefined, pricedAtBaseFeeWei: undefined };
      let s = await open();
      const first = (await s.executePlans([signable])).results[0];
      assert.equal(first.outcome, "BROADCAST", JSON.stringify(first));
      assert.equal(first.probe.actualProfit, String(500n * E6));
      const sent = L.parseSignedEip1559(mock.bundleTxs()[0]);
      assert.equal(sent.tx.data.slice(0, 10), E.V3_SELECTORS.executeFlashSteps);
      s.close();
      const before = mock.state.relayLog.length;
      s = await open(); // restart: the journal record is found first, nothing is resent
      assert.equal(s.journal(1).record().hash, first.txHash);
      assert.equal((await s.executePlans([signable])).results[0].outcome, "BLOCKED_PENDING");
      assert.equal(mock.state.relayLog.length, before);
      s.close();
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});

// =====================================================================================================================
// Restack + pre-review hardening (the #833 plan-builder rules R1-R6, EXEC_PLAN_RULES)
describe("W69 Compound v3 execution hardening: R1-R6 (restack onto #833 / #842)", () => {
  const HOSTS3 = [...HOSTS, "https://rpc.gamma.invalid/k"];
  const quorum3 = (nodes) => openScanQuorum(makeFailoverRpc(HOSTS3, { expectChainId: 1, retries: 0, clientFactory: (u) => nodes[HOSTS3.indexOf(u)] }), { chainId: 1, nowMs: NOW_MS, maxHeadLagS: 30, concurrency: 64 });
  const plan = async (q, st, { settings = SETTINGS } = {}) => (await X.createCompoundV3ExecPlanner({ executors: new Map([[1, EXEC]]), settings })({ quorum: q, chainId: 1, candidates: [candidate(st)] })).results[0];
  /** `n` answers every Multicall3 batch that `pick(calls)` selects with a well-formed JSON-RPC error (HTTP 500). */
  const errorOn = (n, pick) => {
    const call = n.call.bind(n);
    n.call = async (method, params) => {
      if (method === "eth_call" && params[0].to.toLowerCase() === MULTICALL3_ADDRESS) {
        const [calls] = abiDecode(FN_AGGREGATE3.inTypes, `0x${params[0].data.slice(10)}`);
        if (pick(calls)) throw new RpcAnswerError("execution reverted: provider guard", -32000, undefined, { rpcError: { code: -32000, message: "execution reverted: provider guard" }, httpStatus: 500 });
      }
      return call(method, params);
    };
    return n;
  };
  const QUOTE_SEL = UFN.quote.selector.toLowerCase();

  it("R1: a provider whose pin confirmation fails after its simulation replies is not counted -> SIM_QUORUM_UNMET", async () => {
    const st = chain();
    const liar = node(st);
    const call = liar.call.bind(liar);
    liar.call = async (method, params) => {
      if (method === "eth_call" && params[0].to.toLowerCase() === MULTICALL3_ADDRESS && abiDecode(FN_AGGREGATE3.inTypes, `0x${params[0].data.slice(10)}`)[0].length === MC3_VIEWS.size) throw new Error("header not found");
      return call(method, params);
    };
    const r = await plan(await quorumOf([node(st), liar]), st);
    assert.equal(r.status, "SIM_QUORUM_UNMET");
  });

  it("R2: one provider's JSON-RPC error answer on a quote-leg batch refuses that Comet (QUOTE_STATE_MISMATCH), never outvoted by two agreeing providers", async () => {
    const st = chain();
    const nodes = [node(st), node(st), errorOn(node(st), (calls) => calls.some(([, , cd]) => cd.slice(0, 10).toLowerCase() === QUOTE_SEL))];
    const r = await plan(await quorum3(nodes), st);
    assert.equal(r.status, "QUOTE_STATE_MISMATCH");
    assert.equal(nodes.reduce((a, n) => a + n.sims, 0), 0, "nothing simulated");
    // the same on the wiring / storefront round
    const w = [node(st), node(st), errorOn(node(st), (calls) => calls.some(([t]) => String(t).toLowerCase() === V1.router))];
    assert.equal((await plan(await quorum3(w), st)).status, "WIRING_STATE_MISMATCH");
  });

  it("R3: gas units round UP (ceil(estimate x 1.2)); base units per ETH round up so proceeds round down; minimum net must be > 0", async () => {
    const st = { ...chain(), gas: 700_001n };
    const r = await plan(await quorumOf([node(st), node(st)]), st);
    assert.equal(r.status, "SIMULATED_READY");
    assert.equal(r.gasUnits, 840_002n, "ceil(840,001.2)");
    assert.equal(r.gasCostWei, 840_002n * BASE_FEE);
    const odd = { ...chain(), prices: { ...chain().prices, [WFEED]: 3_000n * E8 + 1n } };
    const r2 = await plan(await quorumOf([node(odd), node(odd)]), odd);
    assert.equal(r2.profitWei, (500n * E6 * WAD) / (3_000n * E6 + 1n), "ceil(3000.00000001 x 1e6) base units per ETH");
    assert.throws(() => X.createCompoundV3ExecPlanner({ settings: { ...SETTINGS, minNetProfitWei: 0n } }), (e) => e.code === "INVALID_INPUT");
  });

  it("R4: one builder; the status holds closed codes, whitelisted numbers and the calldata keccak + byte length only — never calldata or provider text", async () => {
    const st = chain();
    const r = await plan(await quorumOf([node(st), node(st)]), st);
    assert.equal(r.calldataKeccak, keccak256(Buffer.from(r.livePlan.data.slice(2), "hex")).toLowerCase());
    assert.equal(r.calldataBytes, (r.livePlan.data.length - 2) / 2);
    const text = JSON.stringify(r, (_k, v) => (typeof v === "bigint" ? String(v) : v));
    assert.equal(text.includes(r.livePlan.data.slice(10, 74)), false, "no calldata");
    const allowed = new Set(["status", "executor", "quote", "storefront", "calldataKeccak", "calldataBytes", "flashLender", "simulatedProfit", "profitWei", "gasEstimate", "gasEstimates", "gasUnits", "gasCostWei", "netProfitWei", "priorityBidWei", "maxPriorityFeePerGasWei", "netAfterBidWei", "planId", "detail", "planOf"]);
    for (const k of Object.keys(r)) assert.ok(allowed.has(k), k);
    // a revert whose reason is provider / contract text: the record carries its selector, never the text
    const loud = { ...chain(), simRevert: E.encodeV3Error("Error(string)", ["secret-provider-text"]) };
    const bad = await plan(await quorumOf([node(loud), node(loud)]), loud);
    assert.equal(bad.status, "SIM_REVERTED");
    assert.equal(JSON.stringify(bad, (_k, v) => (typeof v === "bigint" ? String(v) : v)).includes("secret-provider-text"), false);
    assert.equal(X.compoundExecStatusRecord({ status: "MADE_UP", error: "x", data: "0xdead" }).status, "EXEC_ERROR");
    assert.deepEqual(Object.keys(X.compoundExecStatusRecord({ status: "MADE_UP", error: "x", data: "0xdead" })), ["status"]);
  });

  it("R5: minAmount is quoteCollateral(asset, baseAmount) read at the pin (= the model, else MODEL_MISMATCH); flash = approval = baseAmount; the pull is measured (SIM_PULL_MISMATCH)", async () => {
    const st = chain();
    const nodes = [node(st), node(st)];
    const r = await plan(await quorumOf(nodes), st);
    const d = E.abiDecode(FLASH_STEPS_ARGS, `0x${r.livePlan.data.slice(10)}`);
    const buy = d[4].find((x) => String(x[6]).slice(0, 10) === BUY_SEL);
    const [, minAmount, baseAmount] = E.abiDecode(["address", "uint256", "uint256", "address"], `0x${String(buy[6]).slice(10)}`);
    assert.deepEqual([d[3], buy[4], baseAmount], [r.quote.baseAmount, r.quote.baseAmount, r.quote.baseAmount], "flash amount = approval = what Comet pulls");
    assert.equal(minAmount, r.quote.collateralOut);
    assert.equal(minAmount, cometQuoteCollateral(MODEL(st), assetModel(st, ASSETS[0]), baseAmount));
    // Comet's own quote at this baseAmount differs from the model (the 1e30 probe still matches) -> refused
    const skew = { ...chain(), quoteSkewAtAmount: 1n };
    assert.equal((await plan(await quorumOf([node(skew), node(skew)]), skew)).status, "MODEL_MISMATCH");
    // a Comet that pulls less than baseAmount: the under-approved probe does not fail at the buy step -> refused
    const less = { ...chain(), pullsLess: true };
    const rl = await plan(await quorumOf([node(less), node(less)]), less);
    assert.equal(rl.status, "SIM_PULL_MISMATCH");
  });

  it("R6: a plan id is handed to live.execute at most once across cycles and restarts (the same durable journal as Aave), in its own call", async () => {
    const st = chain();
    const r = await plan(await quorumOf([node(st), node(st)]), st);
    const dir = mkTmp("w69-comet-once-");
    const cfg = () => {
      const config = loadRunnerConfig({ KEEPER_LIVE_ARMED: "0", KEEPER_STATE_DIR: dir, KEEPER_ENABLE_PEGKEEPER: "0", KEEPER_ENABLE_SKY: "0", KEEPER_ENABLE_AVANTIS: "0" });
      config.cascade = keeperCascadeSettings({ KEEPER_CASCADE_LIVE_PLANS: "1" });
      return config;
    };
    const discovery = async () => ({ chains: [{ chainId: 1, candidates: [{ borrower: LIQ, execution: r }] }] });
    const handed = [];
    const live = { execute: async (a) => { handed.push(...(a.cascadePlans ?? []).map((p) => p.id)); return { planned: 0, broadcast: 0, results: [] }; }, statusFields: () => ({}) };
    for (let cycle = 0; cycle < 3; cycle++) await runKeeperCycle({ config: cfg(), live, compoundV3Discovery: discovery, now: () => NOW_MS }); // each cycle opens the journal afresh (a restart)
    assert.deepEqual(handed, [r.livePlan.id], "handed over exactly once");
    const doc = JSON.parse(fs.readFileSync(cfg().statusPath, "utf8"));
    assert.deepEqual(doc.compoundV3Handoff.results.map((x) => [x.source, x.reason]), [["compound_v3_absorb_buy", "AAVE_PLAN_ALREADY_FORWARDED"]]);
    const journal = fs.readFileSync(path.join(dir, J.AAVE_HANDOFF_JOURNAL_FILE), "utf8");
    assert.equal(journal.trim().split("\n").length, 1);
    assert.equal(JSON.parse(journal).id, r.livePlan.id);
    // a plan whose id does not bind its own fields is refused (AAVE_PLAN_ID_UNBOUND), never handed over
    const forged = { ...r.livePlan, asset: WBTC };
    assert.deepEqual(J.openAaveV3HandoffJournal({ dir: mkTmp("w69-comet-forge-") }).admit([forged]).refused.map((x) => x.reason), ["AAVE_PLAN_ID_UNBOUND"]);
  });
});
