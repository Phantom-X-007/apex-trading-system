// W69 PR 3 (lane-b): Aave v3 liquidation execution plan. Offline mocks only. The sealed V3 executor's executeFlashSteps
// (FLASH_AAVE) is bound to Pool.liquidationCall + SwapRouter02; the swap is quoted by QuoterV2 and the exact calldata is
// simulated at the scan's pin on >= 2 providers that must agree. Disarmed: recorded in keeper_status.json, never sent.
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { after, describe, it } from "node:test";

import * as X from "../../aave_v3_liquidation_exec.mjs";
import * as I from "../../aave_v3_liquidation_inputs.mjs";
import * as S from "../../aave_v3_borrower_scan.mjs";
import * as E from "../../executor_v3_encoder.mjs";
import * as L from "../../evm_live_signer.mjs";
import { keeperLiveSpec } from "../../keeper_live_plans.mjs";
import { keeperCascadeSettings, loadRunnerConfig, main, runKeeperCycle } from "../../keeper_runner.mjs";
import { FN_AGGREGATE3, MULTICALL3_ADDRESS, RpcAnswerError, abiDecode, abiEncode, defineFn, makeFailoverRpc, openScanQuorum, toQuantity } from "../../../evm_hidden_edges_bot/rpc_and_safety.mjs";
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
const D1 = S.AAVE_V3_DEPLOYMENTS[1];
const P1 = I.AAVE_V3_PERIPHERY[1];
const V1 = X.UNIV3_VENUES[1];
const HEAD = D1.startBlock + 1_000n;
const HASH = `0x${"ab".repeat(32)}`;
const BASE_FEE = 7n;
const [WETH, USDC] = [P1.weth, addr(0xa0b8)];
const LIQ = addr(0x1002);
const EXEC = addr(0xe3e3);
const OPERATOR = addr(0x0a0a);
const HF = 970_000_000_000_000_000n;
const SEND_METHODS = /send|sign|Bundle|PrivateTransaction/i;
const SETTINGS = keeperCascadeSettings({});
const FLASH_STEPS_ARGS = ["uint8", "address", "address", "uint256", `${E.STEP_TUPLE}[]`, "address", "uint256"];

// ---- chain truth: one liquidatable account (USDC debt, WETH collateral), as in the sizing tests ----------------------
const cfgWord = ({ bonus, decimals }) => 8_000n | (8_250n << 16n) | (bonus << 32n) | (decimals << 48n) | (1n << 56n) | (1n << 63n) | (1_000n << 152n); // active, flash-loan enabled
function chain() {
  return {
    reserves: [
      { asset: WETH, id: 0n, aToken: addr(0xa0), vDebt: addr(0xd0), cfg: { bonus: 10_500n, decimals: 18n }, price: 3_000n * E8, virtual: 10n ** 24n },
      { asset: USDC, id: 1n, aToken: addr(0xa1), vDebt: addr(0xd1), cfg: { bonus: 10_450n, decimals: 6n }, price: E8, virtual: 10n ** 12n },
    ],
    user: { config: (1n << 1n) | (1n << 2n), coll: { [WETH]: 10n ** 19n }, debt: { [USDC]: 28_000n * E6 }, row: [30_000n * E8, 28_000n * E8, 0n, 8_250n, 8_000n, HF] },
    // QuoterV2: USDC per WETH by fee tier (null = no pool -> revert)
    rates: { 100: null, 500: 2_990n, 3_000: 2_970n, 10_000: null },
    operator: OPERATOR,
    simProfit: 400n * E6, // InsufficientProfit(actual) the executor probe reverts with
    gas: 900_000n,
    baseFee: BASE_FEE,
  };
}
const SEL = new Map([...Object.entries(I.FN), ...Object.entries(X.FN).map(([k, f]) => [`x_${k}`, f]), ["account", S.GET_USER_ACCOUNT_DATA_FN]].map(([k, fn]) => [fn.selector.toLowerCase(), [k, fn]]));
const MC3_VIEWS = new Map(["getChainId()", "getBlockNumber()", "getCurrentBlockTimestamp()", "getBasefee()"].map((sig) => [defineFn(sig, [], ["uint256"]).selector.toLowerCase(), sig]));
const REVERT = Symbol("revert");
function answer(st, target, name, args) {
  const res = (a) => st.reserves.find((r) => r.asset === a);
  const u = args[0] === LIQ ? st.user : null;
  switch (name) {
    case "revision": return [12n];
    case "getPool": return [D1.pool];
    case "getPriceOracle": return [P1.oracle];
    case "getPoolDataProvider": return [P1.dataProvider];
    case "reservesList": return [st.reserves.map((r) => r.asset)];
    case "premium": return [5n];
    case "baseUnit": return [E8];
    case "prices": return [args[0].map((a) => res(a).price)];
    case "reserveData": { const r = res(args[0]); return [cfgWord(r.cfg), 0n, 0n, 0n, 0n, 0n, 0n, r.id, r.aToken, addr(0), r.vDebt, addr(0), 0n, 0n, 0n]; }
    case "grace": return [0n];
    case "virtualBalance": return [res(args[0]).virtual];
    case "decimals": return [res(target).cfg.decimals];
    case "totalSupply": return [10n ** 30n];
    case "eModeConfig": return [0n, 0n, 0n];
    case "eModeBitmap": return [0n];
    case "userConfig": return [u?.config ?? 0n];
    case "userEMode": return [0n];
    case "account": return u?.row ?? [0n, 0n, 0n, 0n, 0n, MAXU];
    case "balanceOf": {
      const under = st.reserves.find((r) => r.asset === target && r.aToken === args[0]); // #832 round 4: the reserve's cash
      if (under) return [under.cash ?? under.virtual];
      const a = st.reserves.find((r) => r.aToken === target);
      const d = st.reserves.find((r) => r.vDebt === target);
      return [(a ? u?.coll[a.asset] : u?.debt[d.asset]) ?? 0n];
    }
    case "x_factory": return [V1.factory];
    case "x_operator": return [st.operator];
    case "x_quote": {
      const rate = st.rates[Number(args[3])];
      return rate == null ? REVERT : [(args[2] * rate * E6) / WAD, 0n, 1, 100_000n];
    }
    default: throw new Error(`unmocked ${name}`);
  }
}
/** One provider over the shared truth `st`; `over` replaces fields for this provider only (a lying / down provider). */
function node(st, over = {}) {
  const n = {
    methods: [], sims: 0, estimates: 0,
    async call(method, params = []) {
      n.methods.push(method);
      const s = { ...st, ...over };
      if (method === "eth_chainId") return "0x1";
      if (method === "eth_blockNumber") return toQuantity(HEAD);
      if (method === "eth_getBlockByNumber") return { number: toQuantity(HEAD), hash: HASH, timestamp: toQuantity(NOW_S), baseFeePerGas: toQuantity(s.baseFee) };
      if (method === "eth_getLogs") {
        return [{ address: D1.pool, topics: [S.AAVE_V3_BORROW_TOPIC0, word(USDC), word(LIQ), word(addr(0))], blockNumber: toQuantity(D1.startBlock + 10n), data: "0x" }]
          .filter((l) => BigInt(l.blockNumber) >= BigInt(params[0].fromBlock) && BigInt(l.blockNumber) <= BigInt(params[0].toBlock));
      }
      if (method === "eth_estimateGas") {
        n.estimates++;
        assert.equal(params[1], toQuantity(HEAD), "estimateGas is pinned to the scan block");
        if (s.down) throw Object.assign(new Error("down"), { transport: true });
        return toQuantity(s.gas);
      }
      assert.equal(method, "eth_call");
      if (params[1]?.blockHash !== HASH) throw new Error("header not found");
      if (params[0].to.toLowerCase() === EXEC) {
        n.sims++;
        assert.equal(params[0].from, OPERATOR, "simulated from the executor's operator");
        if (s.down) throw Object.assign(new Error("down"), { transport: true });
        if (s.simRevert) throw new RpcAnswerError("execution reverted", 3, s.simRevert);
        const [, , , , , , minProfit] = E.abiDecode(FLASH_STEPS_ARGS, `0x${params[0].data.slice(10)}`);
        if (minProfit > s.simProfit) throw new RpcAnswerError("execution reverted", 3, E.encodeV3Error("InsufficientProfit(uint256,uint256)", [s.simProfit, minProfit]));
        return "0x";
      }
      const [calls] = abiDecode(FN_AGGREGATE3.inTypes, `0x${params[0].data.slice(10)}`);
      return abiEncode(FN_AGGREGATE3.outTypes, [calls.map(([target, , cd]) => {
        const sel = cd.slice(0, 10).toLowerCase();
        const view = String(target).toLowerCase() === MULTICALL3_ADDRESS ? MC3_VIEWS.get(sel) : null;
        if (view) return [true, abiEncode(["uint256"], [view === "getChainId()" ? 1n : view === "getBlockNumber()" ? HEAD : view === "getBasefee()" ? s.baseFee : NOW_S])];
        const [name, fn] = SEL.get(sel);
        const v = answer(s, String(target).toLowerCase(), name, abiDecode(fn.inTypes, `0x${cd.slice(10)}`));
        return v === REVERT ? [false, "0x"] : [true, abiEncode(fn.outTypes, v)];
      })]);
    },
  };
  return n;
}
const rpcOver = (nodes) => makeFailoverRpc(HOSTS, { expectChainId: 1, retries: 0, clientFactory: (u) => nodes[HOSTS.indexOf(u)] });
const quorumOf = (nodes) => openScanQuorum(rpcOver(nodes), { chainId: 1, nowMs: NOW_MS, maxHeadLagS: 30, concurrency: 64 });

/** Size (PR 2) then execute (this PR) the one candidate on the same quorum. */
async function run(st, nodes, { executor = EXEC, settings = SETTINGS, chainId = 1 } = {}) {
  const q = await quorumOf(nodes);
  const cand = [{ borrower: LIQ, totalDebtBase: st.user.row[1], healthFactor: HF }];
  const sized = await I.createAaveV3Sizer()({ quorum: q, chainId: 1, deployment: D1, candidates: cand });
  const candidates = cand.map((c, i) => ({ ...c, sizing: sized.results[i] }));
  assert.equal(candidates[0].sizing.status, "SIZED", candidates[0].sizing.error);
  const out = await X.createAaveV3ExecPlanner({ executors: new Map([[chainId, executor]]), settings })({ quorum: q, chainId, deployment: D1, candidates });
  return { ...out, r: out.results[0], sizing: candidates[0].sizing };
}

// =====================================================================================================================
describe("W69 Aave v3 execution: executor capability guard (sealed ApexAtomicFlashExecutorV3.sol, read-only)", () => {
  const sol = fs.readFileSync(path.join(ROOT, "contracts", "ApexAtomicFlashExecutorV3.sol"), "utf8");
  it("the sealed source still has executeFlashSteps(FLASH_AAVE) -> flashLoanSimple -> executeOperation repaying amount + premium", () => {
    assert.match(sol, /uint8 public constant FLASH_AAVE = 2;/);
    assert.match(sol, /function executeFlashSteps\(\s*uint8 flashKind, address provider, address loanToken, uint256 amount, Step\[\] calldata steps, address profitToken, uint256 minProfit\s*\) external onlyExecutor/);
    assert.match(sol, /IAaveFlashV3\(provider\)\.flashLoanSimple\(address\(this\), loanToken, amount, data, 0\);/);
    assert.match(sol, /_forceApprove\(token, msg\.sender, amount \+ premium\);/);
    assert.equal(E.V3_SELECTORS.executeFlashSteps, L.functionSelector("executeFlashSteps(uint8,address,address,uint256,(address,address,address,uint8,uint256,uint256,bytes)[],address,uint256)"));
    // liquidationCall is not an approval-granting selector the executor refuses
    const liq = L.functionSelector(X.LIQUIDATION_CALL_SIG);
    assert.equal(liq, "0x00a718a9");
    assert.ok(!E.FORBIDDEN_SELECTORS.includes(liq));
  });
  it("the bound call: Pool flash loan of debtToCover, liquidationCall (fixed amount, collateral measured), SwapRouter02 at the live amount", () => {
    const b = X.buildAaveV3LiquidationCall({
      executor: EXEC, pool: D1.pool, router: V1.router, borrower: LIQ, debtAsset: USDC, collateralAsset: WETH, debtToCover: 14_000n * E6, flashAmount: 14_000n * E6, feeTier: 500n,
      debtUnitsPerEth: 3_000n * E6, minNetProfitWei: 10n ** 15n,
    });
    assert.equal(b.selector, E.V3_SELECTORS.executeFlashSteps);
    const [kind, provider, loan, amount, steps, profitToken, minProfit] = E.abiDecode(FLASH_STEPS_ARGS, `0x${b.data.slice(10)}`);
    assert.deepEqual([kind, provider, loan, amount, profitToken, minProfit], [2n, D1.pool, USDC, 14_000n * E6, USDC, 1n]);
    const [s0, s1] = steps;
    assert.deepEqual(s0.slice(0, 6), [D1.pool, USDC, WETH, 0n, 14_000n * E6, 0n]);
    assert.deepEqual(E.abiDecode(["address", "address", "address", "uint256", "bool"], `0x${s0[6].slice(10)}`), [WETH, USDC, LIQ, 14_000n * E6, false]);
    assert.deepEqual(s1.slice(0, 6), [V1.router, WETH, USDC, 0n, 0n, 132n]);
    assert.equal(s1[6].slice(0, 10), L.functionSelector(E.VENUE_SIGNATURES.uniV3ExactInputSingle02));
    assert.equal(E.abiDecode(["address", "address", "uint24", "address"], `0x${s1[6].slice(10)}`)[3], EXEC, "swap proceeds return to the executor");
    // the signer spends at most profit - (owner's minimum net - 1 wei)
    assert.equal(b.profitToWei(300n * E6), 10n ** 17n - (10n ** 15n - 1n));
    assert.equal(b.profitToWei(1n), 0n);
    assert.equal(E.decodeV3Revert(E.encodeV3Error("InsufficientProfit(uint256,uint256)", [5n, MAXU])).name, "InsufficientProfit");
    // same asset: no swap step, the liquidation step measures nothing
    const same = X.buildAaveV3LiquidationCall({ executor: EXEC, pool: D1.pool, router: V1.router, borrower: LIQ, debtAsset: WETH, collateralAsset: WETH, debtToCover: WAD, flashAmount: WAD, debtUnitsPerEth: WAD, minNetProfitWei: 1n });
    const st2 = E.abiDecode(FLASH_STEPS_ARGS, `0x${same.data.slice(10)}`)[4];
    assert.equal(st2.length, 1);
    assert.equal(st2[0][2], "0x0000000000000000000000000000000000000000");
  });
  it("round 3 (#832): the Pool flash loan is the ACTUAL repayment, liquidationCall keeps the larger request (Codex's WBTC case: 5,000 USDC asked, 1,090,909,091 pulled)", () => {
    const b = X.buildAaveV3LiquidationCall({
      executor: EXEC, pool: D1.pool, router: V1.router, borrower: LIQ, debtAsset: USDC, collateralAsset: WETH, debtToCover: 5_000n * E6, flashAmount: 1_090_909_091n, feeTier: 500n,
      debtUnitsPerEth: 3_000n * E6, minNetProfitWei: 10n ** 15n,
    });
    const [, , loan, amount, [s0]] = E.abiDecode(FLASH_STEPS_ARGS, `0x${b.data.slice(10)}`);
    assert.deepEqual([loan, amount], [USDC, 1_090_909_091n], "flashLoanSimple(debt, actual repayment)");
    assert.equal(s0[4], 5_000n * E6, "MODE_CALL approves the request (an allowance; the Pool pulls the actual amount)");
    assert.equal(E.abiDecode(["address", "address", "address", "uint256", "bool"], `0x${s0[6].slice(10)}`)[3], 5_000n * E6);
    const base = { executor: EXEC, pool: D1.pool, router: V1.router, borrower: LIQ, debtAsset: USDC, collateralAsset: WETH, debtToCover: 5_000n * E6, feeTier: 500n, debtUnitsPerEth: 3_000n * E6, minNetProfitWei: 1n };
    for (const flashAmount of [undefined, 0n, 5_000n * E6 + 1n]) assert.throws(() => X.buildAaveV3LiquidationCall({ ...base, flashAmount }), /FLASH_AMOUNT_INVALID/);
  });
  it("no executor configured -> EXECUTOR_NOT_CONFIGURED with the quote recorded, 0 simulations; unknown chain -> CHAIN_UNSUPPORTED", async () => {
    const st = chain();
    const nodes = [node(st), node(st)];
    const { r } = await run(st, nodes, { executor: null });
    assert.equal(r.status, "EXECUTOR_NOT_CONFIGURED");
    assert.equal(r.quote.feeTier, 500n);
    assert.equal(nodes[0].sims + nodes[1].sims + nodes[0].estimates + nodes[1].estimates, 0);
    assert.equal((await run(st, [node(st), node(st)], { chainId: 10 })).r.status, "CHAIN_UNSUPPORTED");
    assert.throws(() => X.aaveV3ExecutorsFromEnv({ KEEPER_EXECUTOR_V3_ADDRESS_1: "0x1234" }, [1]), /not a valid/);
    assert.equal(X.aaveV3ExecutorsFromEnv({ APEX_EXECUTOR_V3_ADDRESS_8453: EXEC }, [1, 8453]).get(8453), EXEC);
  });
});

describe("W69 Aave v3 execution: quote, 2-provider simulation, gas and bid", () => {
  it("honest baseline: best fee tier, simulated profit agreed on both providers, net = profit - gas x base fee, cascade bid", async () => {
    const st = chain();
    const nodes = [node(st), node(st)];
    const { r, timing, sizing } = await run(st, nodes);
    assert.equal(r.status, "SIMULATED_READY", r.error);
    assert.equal(timing.execRounds, 2);
    assert.equal(r.quote.feeTier, 500n, "the 500 tier out-quotes 3000");
    assert.equal(r.quote.amountIn, sizing.plan.collateralSeized);
    assert.equal(r.quote.amountOut, (sizing.plan.collateralSeized * 2_990n * E6) / WAD);
    assert.equal(r.quote.flashFee, (sizing.plan.borrowAmount * 5n + 9_999n) / 10_000n, "percentMulCeil (FlashLoanLogic.sol:178) on the actual repayment");
    assert.deepEqual([r.quote.flashAmount, r.quote.debtToCover], [sizing.plan.borrowAmount, sizing.plan.debtToCover]);
    assert.equal(r.simulatedProfit, 400n * E6);
    assert.equal(r.profitWei, (400n * E6 * WAD) / sizing.debtUnitsPerEth);
    assert.equal(r.gasEstimate, 900_000n);
    assert.equal(r.gasUnits, 1_080_000n);
    assert.equal(r.gasCostWei, 1_080_000n * BASE_FEE);
    assert.equal(r.netProfitWei, r.profitWei - r.gasCostWei);
    assert.equal(r.netAfterBidWei, r.netProfitWei - r.priorityBidWei);
    assert.ok(r.priorityBidWei > 0n && r.priorityBidWei <= (r.netProfitWei * SETTINGS.bidShareBps) / 10_000n);
    // both providers simulated and estimated; the signer plan is non-enumerable (never in the status file)
    assert.deepEqual(nodes.map((n) => [n.sims, n.estimates]), [[1, 1], [1, 1]]);
    assert.equal(Object.keys(r).includes("livePlan"), false);
    assert.equal(JSON.stringify(r, (_k, v) => (typeof v === "bigint" ? String(v) : v)).includes(r.livePlan.data.slice(2, 40)), false);
    const lp = r.livePlan;
    assert.deepEqual([lp.kind, lp.chainId, lp.to, lp.source, lp.pricedAtBlock, lp.pricedAtBlockHash, lp.pricedAtBaseFeeWei], ["V3", 1, EXEC, "aave_v3_liquidation", HEAD, HASH, BASE_FEE]);
    assert.equal(lp.expectedProfitWei, r.netProfitWei);
    assert.equal(lp.priorityFeeHintWei, r.maxPriorityFeePerGasWei);
    assert.equal(lp.id, `aave_v3_liquidation:1:${LIQ}:${USDC}:${WETH}`);
    assert.equal(X.aaveV3LivePlans({ chains: [{ candidates: [{ execution: r }, { execution: { status: "QUOTE_SHORTFALL" } }] }] }).length, 1);
  });
  it("quote shortfall: the best pool cannot repay the flash loan + minProfit -> QUOTE_SHORTFALL, nothing simulated", async () => {
    const st = { ...chain(), rates: { 100: null, 500: 2_000n, 3_000: 1_900n, 10_000: null } };
    const nodes = [node(st), node(st)];
    const { r } = await run(st, nodes);
    assert.equal(r.status, "QUOTE_SHORTFALL");
    assert.ok(r.quote.amountOut < r.quote.required);
    assert.equal(nodes[0].sims + nodes[1].sims, 0);
    const none = { ...chain(), rates: {} };
    assert.equal((await run(none, [node(none), node(none)])).r.status, "NO_SWAP_ROUTE");
  });
  it("providers disagree on the simulated profit -> SIM_PROVIDER_DISAGREEMENT; one provider down -> SIM_QUORUM_UNMET", async () => {
    const st = chain();
    assert.equal((await run(st, [node(st), node(st, { simProfit: 401n * E6 })])).r.status, "SIM_PROVIDER_DISAGREEMENT");
    assert.equal((await run(st, [node(st), node(st, { simRevert: E.encodeV3Error("StepFailed(uint256)", [1n]) })])).r.status, "SIM_PROVIDER_DISAGREEMENT");
    assert.equal((await run(st, [node(st), node(st, { down: true })])).r.status, "SIM_QUORUM_UNMET");
  });
  it("a revert on every provider -> SIM_REVERTED naming the executor error; a probe that succeeds -> SIM_UNEXPECTED_SUCCESS", async () => {
    const st = { ...chain(), simRevert: E.encodeV3Error("TargetNotAllowed(address)", [V1.router]) };
    const { r } = await run(st, [node(st), node(st)]);
    assert.equal(r.status, "SIM_REVERTED");
    assert.match(r.error, /TargetNotAllowed/);
    const ok = { ...chain(), simProfit: MAXU };
    assert.equal((await run(ok, [node(ok), node(ok)])).r.status, "SIM_UNEXPECTED_SUCCESS");
  });
  it("gas x base fee above the simulated profit -> GAS_EXCEEDS_PROFIT; under min net -> the bid rule refuses", async () => {
    const st = { ...chain(), simProfit: E6, baseFee: 100n * 10n ** 9n }; // $1 vs 1.08M gas at 100 gwei
    const { r } = await run(st, [node(st), node(st)]);
    assert.equal(r.status, "GAS_EXCEEDS_PROFIT");
    assert.ok(r.gasCostWei > r.profitWei);
    assert.equal(r.livePlan, undefined);
    const small = { ...chain(), simProfit: 2n * E6 }; // ~$2: positive net, below KEEPER_CASCADE_MIN_NET_PROFIT_ETH 0.001
    assert.equal((await run(small, [node(small), node(small)])).r.status, "BELOW_MIN_NET_PROFIT");
  });
  it("bid cap: the bid never exceeds the per-transaction cost cap less base gas; base gas above the cap refuses", async () => {
    const st = chain();
    const cap = 1_080_000n * (BASE_FEE + BASE_FEE / 8n) + 50_000_000n; // base gas (with headroom) + 0.05 gwei-ish room
    const { r } = await run(st, [node(st), node(st)], { settings: { ...SETTINGS, maxTxCostCapWei: cap } });
    assert.equal(r.status, "SIMULATED_READY", r.error);
    assert.ok(r.priorityBidWei <= 50_000_000n, String(r.priorityBidWei));
    assert.equal((await run(st, [node(st), node(st)], { settings: { ...SETTINGS, maxTxCostCapWei: 1_000n } })).r.status, "BASE_GAS_EXCEEDS_TX_COST_CAP");
  });
});

describe("W69 Aave v3 execution: signer handoff", () => {
  const tmp = [];
  after(() => tmp.forEach((d) => fs.rmSync(d, { recursive: true, force: true })));
  it("flags at 0: main --once records the fully simulated plan in keeper_status.json; no transport send, no calldata", async () => {
    const st = chain();
    const nodes = [node(st), node(st)];
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w69-aave-exec-"));
    tmp.push(dir);
    let liveFetches = 0;
    const env = {
      KEEPER_LIVE_ARMED: "0", KEEPER_ENABLE_PEGKEEPER: "0", KEEPER_ENABLE_SKY: "0", KEEPER_ENABLE_AVANTIS: "0", KEEPER_CASCADE_LIVE_PLANS: "1",
      KEEPER_AAVE_V3_DISCOVERY: "1", KEEPER_AAVE_V3_CHAINS: "1", KEEPER_AAVE_V3_INDEX_EVERY_S: "1", KEEPER_AAVE_V3_RPC_URLS_1: HOSTS.join(","),
      KEEPER_EXECUTOR_V3_ADDRESS_1: EXEC,
    };
    const deps = {
      stdout: { write: () => true }, stderr: { write: () => true }, now: () => NOW_MS, aaveV3RpcFactory: () => rpcOver(nodes),
      live: { fetchImpl: () => { liveFetches++; throw new Error("the signer transport must never be called"); } },
    };
    assert.equal(await main(["--once", "--state-dir", dir], env, deps), 0); // cycle 1 + its index run
    assert.equal(await main(["--once", "--state-dir", dir], env, deps), 0);
    const raw = fs.readFileSync(path.join(dir, "keeper_status.json"), "utf8");
    const doc = JSON.parse(raw);
    assert.equal(doc.broadcastedCount, 0);
    assert.equal("liveExecution" in doc, false);
    const c = doc.aaveV3Discovery.chains[0];
    assert.equal(c.status, "OK", c.error);
    const x = c.candidates.find((y) => y.borrower === LIQ).execution;
    assert.equal(x.status, "SIMULATED_READY", x.error);
    assert.equal(x.simulatedProfit, String(400n * E6));
    assert.equal(c.timing.execRounds, 2);
    assert.equal(raw.includes(E.V3_SELECTORS.executeFlashSteps.slice(2)), false, "no calldata in the status file");
    assert.equal(liveFetches, 0);
    const methods = new Set(nodes.flatMap((n) => n.methods));
    assert.deepEqual([...methods].filter((m) => SEND_METHODS.test(m)), []);
    for (const m of methods) assert.ok(["eth_chainId", "eth_blockNumber", "eth_getBlockByNumber", "eth_call", "eth_getLogs", "eth_estimateGas"].includes(m), m);
  });
  it("runner: a live session gets the simulated plan only with KEEPER_CASCADE_LIVE_PLANS=1; never another plan", async () => {
    const st = chain();
    const { r } = await run(st, [node(st), node(st)]);
    const refused = { status: "QUOTE_SHORTFALL" };
    const discovery = async () => ({ chains: [{ chainId: 1, candidates: [{ borrower: LIQ, execution: r }, { borrower: addr(0x1003), execution: refused }] }] });
    for (const [flag, want] of [["0", 0], ["1", 1]]) {
      const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w69-aave-fwd-"));
      tmp.push(dir);
      const config = loadRunnerConfig({ KEEPER_LIVE_ARMED: "0", KEEPER_STATE_DIR: dir, KEEPER_ENABLE_PEGKEEPER: "0", KEEPER_ENABLE_SKY: "0", KEEPER_ENABLE_AVANTIS: "0" });
      config.cascade = keeperCascadeSettings({ KEEPER_CASCADE_LIVE_PLANS: flag });
      const seen = [];
      const live = { execute: async (a) => (seen.push(a), { planned: 0, broadcast: 0, results: [] }), statusFields: () => ({}) };
      await runKeeperCycle({ config, live, aaveV3Discovery: discovery, now: () => NOW_MS });
      assert.equal(seen.length, 1);
      const plans = seen[0].cascadePlans ?? [];
      assert.equal(plans.length, want, `flag ${flag}`);
      if (want) assert.equal(plans[0], r.livePlan);
    }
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
          return mp > 400n * E6 ? { revert: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [400n * E6, mp]) } : { result: "0x" };
        },
      });
      const keyFile = writeKeyFile(dir);
      const env = armedEnv("KEEPER", { keyFile, executor: EXEC, extra: { KEEPER_ENABLE_PEGKEEPER: "0", KEEPER_ENABLE_SKY: "0" } });
      const open = async () => L.openEvmLiveSession({
        config: L.resolveLiveArming(env, { ...keeperLiveSpec({}), requiresV3: () => true }).config, env, stateDir: path.join(dir, "state"),
        deps: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), breaker: { check: () => ({ ok: true }), recordRevert: () => {}, recordSuccess: () => {} } },
      });
      // the signer's head is the plan's block: re-bind the plan to it (the session simulates at its own head)
      const signable = { ...plan, pricedAtBlock: undefined, pricedAtBlockHash: undefined, pricedAtBaseFeeWei: undefined };
      let s = await open();
      const first = (await s.executePlans([signable])).results[0];
      assert.equal(first.outcome, "BROADCAST", JSON.stringify(first));
      assert.equal(first.probe.actualProfit, String(400n * E6));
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
