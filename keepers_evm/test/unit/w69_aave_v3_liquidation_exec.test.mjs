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
import * as J from "../../aave_v3_handoff_journal.mjs";
import * as I from "../../aave_v3_liquidation_inputs.mjs";
import * as S from "../../aave_v3_borrower_scan.mjs";
import * as E from "../../executor_v3_encoder.mjs";
import * as L from "../../evm_live_signer.mjs";
import { keeperLiveSpec } from "../../keeper_live_plans.mjs";
import { handOverAaveV3Plans, keeperCascadeSettings, loadRunnerConfig, main, runKeeperCycle } from "../../keeper_runner.mjs";
import { FN_AGGREGATE3, MULTICALL3_ADDRESS, RpcAnswerError, RpcMalformedReplyError, RpcNoAnswerError, RpcTransportError, SafetyError, classifyHttpReply, classifyProviderOutcome, makeRpc, abiDecode, abiEncode, defineFn, keccak256, makeFailoverRpc, openScanQuorum, toQuantity } from "../../../evm_hidden_edges_bot/rpc_and_safety.mjs";
import { armedEnv, createMockEvm, tempDir, writeKeyFile } from "./live_harness.mjs";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(HERE, "..", "..", "..");
const E6 = 10n ** 6n;
const E8 = 10n ** 8n;
const WAD = 10n ** 18n;
const MAXU = (1n << 256n) - 1n;
const addr = (n) => `0x${BigInt(n).toString(16).padStart(40, "0")}`;
const word = (a) => `0x${"0".repeat(24)}${a.slice(2)}`;
const HOSTS = ["https://rpc.alpha.invalid/k", "https://rpc.beta.invalid/k", "https://rpc.gamma.invalid/k"];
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
    // the executor probe reverts InsufficientProfit(actual): actual = swap out - what the Pool pulls - premium (R5)
    sized: null, // the sized plan (set by run() between sizing and planning: the seized collateral the swap sells)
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
      const out = quoteOut(st, args[2], Number(args[3]));
      return out == null ? REVERT : [out, 0n, 1, 100_000n];
    }
    default: throw new Error(`unmocked ${name}`);
  }
}
const premiumOf = (a) => (a * 5n + 9_999n) / 10_000n; // percentMulCeil at the fixture's 5 bp
/** QuoterV2's answer: the fee tier's rate, or (profitTarget) exactly sized pull + premium + profitTarget at tier 500. */
function quoteOut(st, amountIn, fee) {
  if (st.profitTarget != null) return fee === 500 && st.sized ? st.sized.borrowAmount + premiumOf(st.sized.borrowAmount) + st.profitTarget : null;
  const rate = st.rates[fee];
  return rate == null ? null : (amountIn * rate * E6) / WAD;
}
/** The executor run at the pin: the Pool pulls the flash amount (+ pullDelta), more than step 0 approved reverts. */
function executorProfit(s, data) {
  const [, , , amount, steps] = E.abiDecode(FLASH_STEPS_ARGS, `0x${data.slice(10)}`);
  const pulled = amount + (s.pullDelta ?? 0n);
  if (pulled > steps[0][4]) throw new RpcAnswerError("execution reverted", 3, E.encodeV3Error("StepFailed(uint256)", [0n]));
  const seized = s.sized.collateralSeized;
  const out = steps.length > 1 ? quoteOut(s, seized, Number(E.abiDecode(["address", "address", "uint24"], `0x${steps[1][6].slice(10)}`)[2])) : seized;
  return out - pulled - premiumOf(amount) + (s.simSkew ?? 0n);
}
/** One provider over the shared truth `st`; `over` replaces fields for this provider only (a lying / down provider). */
function node(st, over = {}) {
  const n = {
    methods: [], sims: 0, estimates: 0, estimateTags: [], served: false,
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
        n.estimateTags.push(params[1]);
        // R1: only the pin's hash is served (a block number is refused like a node that pruned it)
        if (params[1]?.blockHash !== HASH || params[1]?.requireCanonical !== true) throw new RpcAnswerError("header not found", -32000);
        if (s.down) throw new RpcNoAnswerError("RPC request failed: connect ECONNREFUSED", "NETWORK"); // #842 r6: the transport's typed no-answer
        if (s.gasEcho) return s.gasEcho(params[0].data); // round 2 R4: a provider echoing the input (throws or returns)
        if (s.gasReply) return s.gasReply();
        return toQuantity(s.gas);
      }
      assert.equal(method, "eth_call");
      if (params[1]?.blockHash !== HASH) throw new Error("header not found");
      if (params[0].to.toLowerCase() === EXEC) {
        n.sims++;
        n.served = true;
        assert.equal(params[0].from, OPERATOR, "simulated from the executor's operator");
        if (s.down) throw new RpcNoAnswerError("RPC request failed: connect ECONNREFUSED", "NETWORK"); // #842 r6: the transport's typed no-answer
        if (s.simEcho) return s.simEcho(params[0].data); // round 2 R4: a provider echoing the input (throws or returns)
        if (s.simReply) return s.simReply();
        if (s.simRevert) throw new RpcAnswerError("execution reverted", 3, s.simRevert);
        const minProfit = E.abiDecode(FLASH_STEPS_ARGS, `0x${params[0].data.slice(10)}`)[6];
        const profit = executorProfit(s, params[0].data);
        if (!s.simSucceed && minProfit > profit) throw new RpcAnswerError("execution reverted", 3, E.encodeV3Error("InsufficientProfit(uint256,uint256)", [profit, minProfit]));
        return "0x";
      }
      // R1: a provider that loses the pin after answering fails its confirmPin (the pinned header batch)
      if (s.loseBlockAfterSim && n.served) throw new RpcAnswerError("header not found", -32000);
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
const rpcOver = (nodes) => makeFailoverRpc(HOSTS.slice(0, nodes.length), { expectChainId: 1, retries: 0, clientFactory: (u) => nodes[HOSTS.indexOf(u)] });
const quorumOf = (nodes, rpc = rpcOver(nodes)) => openScanQuorum(rpc, { chainId: 1, nowMs: NOW_MS, maxHeadLagS: 30, concurrency: 64 });

/** Size (PR 2) then execute (this PR) the one candidate on the same quorum. */
async function run(st, nodes, { executor = EXEC, settings = SETTINGS, chainId = 1, rpc } = {}) {
  const q = await quorumOf(nodes, rpc);
  const cand = [{ borrower: LIQ, totalDebtBase: st.user.row[1], healthFactor: HF }];
  const sized = await I.createAaveV3Sizer()({ quorum: q, chainId: 1, deployment: D1, candidates: cand });
  const candidates = cand.map((c, i) => ({ ...c, sizing: sized.results[i] }));
  assert.equal(candidates[0].sizing.status, "SIZED", candidates[0].sizing.error);
  st.sized = candidates[0].sizing.plan; // the chain truth the executor mock seizes (deterministic: same pin, same sizing)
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
    assert.equal(s0[4], 1_090_909_091n, "R5: MODE_CALL approves exactly the sized pull (the Pool pulls the actual amount)");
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
    assert.equal(r.simulatedProfit, r.quote.amountOut - sizing.plan.borrowAmount - r.quote.flashFee, "R5: quote - sized pull - premium");
    assert.equal(r.profitWei, (r.simulatedProfit * WAD) / sizing.debtUnitsPerEth);
    assert.equal(r.gasEstimate, 900_000n);
    assert.equal(r.gasUnits, 1_080_000n);
    assert.equal(r.gasCostWei, 1_080_000n * BASE_FEE);
    assert.equal(r.netProfitWei, r.profitWei - r.gasCostWei);
    assert.equal(r.netAfterBidWei, r.netProfitWei - r.priorityBidWei);
    assert.ok(r.priorityBidWei > 0n && r.priorityBidWei <= (r.netProfitWei * SETTINGS.bidShareBps) / 10_000n);
    // both providers simulated and estimated; the signer plan is non-enumerable (never in the status file)
    assert.deepEqual(nodes.map((n) => [n.sims, n.estimates]), [[2, 1], [2, 1]], "the probe + the R5 pull probe, one estimate");
    assert.equal(Object.keys(r).includes("livePlan"), false);
    assert.equal(JSON.stringify(r, (_k, v) => (typeof v === "bigint" ? String(v) : v)).includes(r.livePlan.data.slice(2, 40)), false);
    const lp = r.livePlan;
    assert.deepEqual([lp.kind, lp.chainId, lp.to, lp.source, lp.pricedAtBlock, lp.pricedAtBlockHash, lp.pricedAtBaseFeeWei], ["V3", 1, EXEC, "aave_v3_liquidation", HEAD, HASH, BASE_FEE]);
    assert.equal(lp.expectedProfitWei, r.netProfitWei);
    assert.equal(lp.priorityFeeHintWei, r.maxPriorityFeePerGasWei);
    // round 2 (R6): the id binds chain, borrower, both assets, the pin's hash and the calldata keccak
    assert.equal(lp.id, J.aaveV3PlanId({ chainId: 1, borrower: LIQ, debtAsset: USDC, collateralAsset: WETH, pinHash: HASH, calldataKeccak: X.calldataDigest(lp.data).calldataKeccak }));
    assert.match(lp.id, /^aave_v3_liquidation:1:0x[0-9a-f]{64}$/);
    assert.equal(r.planId, lp.id);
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
    assert.equal((await run(st, [node(st), node(st, { simSkew: 1n })])).r.status, "SIM_PROVIDER_DISAGREEMENT");
    assert.equal((await run(st, [node(st), node(st, { simRevert: E.encodeV3Error("StepFailed(uint256)", [1n]) })])).r.status, "SIM_PROVIDER_DISAGREEMENT");
    assert.equal((await run(st, [node(st), node(st, { down: true })])).r.status, "SIM_QUORUM_UNMET");
  });
  it("a revert on every provider -> SIM_REVERTED naming the executor error; a probe that succeeds -> SIM_UNEXPECTED_SUCCESS", async () => {
    const st = { ...chain(), simRevert: E.encodeV3Error("TargetNotAllowed(address)", [V1.router]) };
    const { r } = await run(st, [node(st), node(st)]);
    assert.equal(r.status, "SIM_REVERTED");
    assert.equal(r.detail.revertSelector, E.encodeV3Error("TargetNotAllowed(address)", [V1.router]).slice(0, 10).toLowerCase(), "R4: the 4-byte selector, never the text");
    assert.equal("error" in r, false);
    const ok = { ...chain(), simSucceed: true };
    assert.equal((await run(ok, [node(ok), node(ok)])).r.status, "SIM_UNEXPECTED_SUCCESS");
  });
  it("gas x base fee above the simulated profit -> GAS_EXCEEDS_PROFIT; under min net -> the bid rule refuses", async () => {
    const st = { ...chain(), profitTarget: E6, baseFee: 100n * 10n ** 9n }; // $1 vs 1.08M gas at 100 gwei
    const { r } = await run(st, [node(st), node(st)]);
    assert.equal(r.status, "GAS_EXCEEDS_PROFIT");
    assert.ok(r.gasCostWei > r.profitWei);
    assert.equal(r.livePlan, undefined);
    const small = { ...chain(), profitTarget: 2n * E6 }; // ~$2: positive net, below KEEPER_CASCADE_MIN_NET_PROFIT_ETH 0.001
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
    const ref = (await run(st, [node(st), node(st)])).r; // the same pin's plan (and st.sized, the executor mock's truth)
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
    assert.equal(x.simulatedProfit, String(ref.simulatedProfit));
    // R4: the status file has the calldata's keccak256 and length, never the bytes
    assert.deepEqual([x.calldataKeccak, x.calldataBytes], [X.calldataDigest(ref.livePlan.data).calldataKeccak, (ref.livePlan.data.length - 2) / 2]);
    assert.equal(raw.includes(ref.livePlan.data.slice(2, 202)), false);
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
      // round 2 (Codex F5): the existing call never carries an Aave plan; flag 1 adds ONE Aave-only call after it
      assert.equal(seen.length, 1 + want);
      assert.equal(seen[0].cascadePlans, undefined);
      if (want) {
        assert.deepEqual(seen[1].cascadePlans, [r.livePlan]);
        assert.equal(seen[1].cascadePlans[0], r.livePlan);
        assert.deepEqual(seen[1].keepers, {}, "no keeper plan rides the Aave call");
      }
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

// =====================================================================================================================
// Pre-review hardening: the EXEC_PLAN_RULES (R1-R6) the #842 / #845 / #850 reviews required, one test per rule
// (each fails on a77bdffe: run this file against that module to see it).
const READY = "SIMULATED_READY";
const noPlan = (r) => assert.equal(X.aaveV3LivePlans({ chains: [{ candidates: [{ execution: r }] }] }).length, 0, `${r.status}: no plan forwarded`);
const LIQ_ARGS = ["address", "address", "address", "uint256", "bool"];
const aliasRpc = (tags, st) => ({ providers: tags.map((t) => { const n = node(st); return { provider: t, call: (m, p) => n.call(m, p) }; }) });

describe("W69 Aave v3 execution: pre-review hardening (EXEC_PLAN_RULES R1-R6)", () => {
  it("R1 PIN: eth_call AND eth_estimateGas at the pin's hash (requireCanonical) on every provider; the base fee is the pinned header's", async () => {
    const st = chain();
    const nodes = [node(st), node(st)];
    const { r } = await run(st, nodes);
    assert.equal(r.status, READY, r.error);
    for (const n of nodes) assert.deepEqual(n.estimateTags, [{ blockHash: HASH, requireCanonical: true }]);
    assert.equal(r.livePlan.pricedAtBaseFeeWei, BASE_FEE);
    assert.equal(r.gasCostWei, r.gasUnits * BASE_FEE);
  });
  it("R1 PIN: a reply counts only if confirmPin succeeds AFTER it — a provider that loses the pin after answering never votes", async () => {
    const st = chain();
    const two = await run(st, [node(st), node(st, { loseBlockAfterSim: true })]);
    assert.equal(two.r.status, "SIM_QUORUM_UNMET", two.r.error);
    noPlan(two.r);
    // three providers: the third answers a different profit and an absurd estimate, then fails its pin confirmation
    const three = await run(st, [node(st), node(st), node(st, { loseBlockAfterSim: true, simSkew: 5n, gasReply: () => toQuantity(30_000_001n) })]);
    assert.equal(three.r.status, READY, three.r.error);
    assert.equal(three.r.gasEstimates, 2);
  });
  it("R2 classifier: NO_ANSWER is a closed transport allow-list; every JSON-RPC error object of any code is an answer", () => {
    const c = (error, pinConfirmed = true) => X.classifyPinnedReply({ ok: false, error }, { pinConfirmed });
    const no = (x) => (x.answer ? "ANSWER" : x.why);
    assert.deepEqual(X.classifyPinnedReply({ ok: true, value: "0x01" }, { pinConfirmed: true }), { answer: true, kind: "RESULT", value: "0x01" });
    assert.equal(no(X.classifyPinnedReply({ ok: true, value: "0x01" }, { pinConfirmed: false })), "PIN_UNCONFIRMED");
    // round 2 (Codex F1): the reasons are the shared classifyProviderOutcome's (#842), read from the transport's types
    const ans = new RpcAnswerError("internal error", -32603, undefined, { rpcError: { code: -32603, message: "internal error" }, httpStatus: 503 });
    const table = [
      [new RpcNoAnswerError("RPC request to x failed: timeout", "TIMEOUT"), "TIMEOUT"],
      [new RpcNoAnswerError("RPC request to x failed: reset", "NETWORK"), "NETWORK"],
      [new RpcTransportError("RPC request to x failed: reset", { network: true }), "NETWORK"],
      [new RpcNoAnswerError("RPC HTTP 503 from x", "HTTP_503", { httpStatus: 503 }), "HTTP_503"],
      [new RpcNoAnswerError("RPC HTTP 400 from x", "HTTP_400", { network: false, httpStatus: 400 }), "HTTP_400"],
      [new RpcNoAnswerError("RPC HTTP 429 from x (RPC_RATE_LIMITED after 4 backoff retries)", "RATE_LIMITED", { code: "RPC_RATE_LIMITED", httpStatus: 429 }), "RATE_LIMITED"],
      [Object.assign(new SafetyError("RPC_ALL_ENDPOINTS_FAILED", "2 endpoint(s) failed"), { causes: [new RpcNoAnswerError("a", "NETWORK"), new RpcNoAnswerError("b", "HTTP_502", { httpStatus: 502 })] }), "ALL_ENDPOINTS"],
      // failover never hides an endpoint's answer: one cause with a JSON-RPC answer makes the whole outcome that answer
      [Object.assign(new SafetyError("RPC_ALL_ENDPOINTS_FAILED", "2 endpoint(s) failed"), { causes: [new RpcNoAnswerError("a", "NETWORK"), ans] }), "ANSWER"],
      [new SafetyError("RPC_ALL_ENDPOINTS_FAILED", "1 endpoint(s) failed"), "ANSWER"], // (no causes: nothing proves silence)
      [new RpcAnswerError("header not found", -32000), "PIN_REFUSED"],
      [new RpcAnswerError("requested block 0xab.. is not currently canonical", -32000), "PIN_REFUSED"],
      [new RpcAnswerError("missing trie node 1234", -32000), "PIN_REFUSED"],
      [new RpcMalformedReplyError("RPC response id mismatch from x"), "ANSWER"],
      [ans, "ANSWER"],
      [new RpcAnswerError("execution reverted", 3, "0x08c379a0"), "ANSWER"],
      [new RpcAnswerError("execution failed", 3), "ANSWER"],
      [new RpcAnswerError("header not found", 3), "ANSWER"],
      [new RpcAnswerError("gas required exceeds allowance (700000)", -32000), "ANSWER"],
      [new RpcAnswerError("internal error", -32603), "ANSWER"],
      [new RpcAnswerError("rate limited", -32005), "ANSWER"],
      [new RpcAnswerError("whatever", 12345), "ANSWER"],
      [new SafetyError("RPC_RESPONSE_TOO_LARGE", "cap"), "ANSWER"],
      [new Error("boom"), "ANSWER"],
    ];
    for (const [e, want] of table) assert.equal(no(c(e)), want, `${e.message} (${e.code})`);
    // ONE opinion: the planner's verdict is exactly the shared classifier's, row for row
    for (const [e] of table) {
      const shared = classifyProviderOutcome({ ok: false, error: e, pinConfirmed: true });
      assert.equal(no(c(e)), shared.kind === "ANSWER" ? "ANSWER" : shared.reason, e.message);
    }
    assert.equal(c(Object.assign(new SafetyError("RPC_ALL_ENDPOINTS_FAILED", "x"), { causes: [new RpcNoAnswerError("a", "NETWORK"), ans] })).code, -32603, "the cause's own answer");
    for (const [e] of table) assert.equal(no(c(e, false)), "PIN_UNCONFIRMED");
    assert.equal(c(new RpcAnswerError("execution reverted", 3, "0xAbCd")).data, "0xabcd");
  });
  it("R2 ALL: a confirmed JSON-RPC error on a third provider refuses (Codex #842 r3), a malformed reply refuses; transport and hash refusal stay excluded", async () => {
    const st = chain();
    const third = async (over) => (await run(st, [node(st), node(st), node(st, over)])).r;
    const cases = [
      [{ gasReply: () => { throw new RpcAnswerError("execution failed", 3); } }, "GAS_ESTIMATE_MISMATCH"],
      [{ gasReply: () => { throw new RpcAnswerError("gas required exceeds allowance (700000)", -32000); } }, "GAS_ESTIMATE_MISMATCH"],
      [{ gasReply: () => "0xzz" }, "GAS_ESTIMATE_MISMATCH"],
      [{ simReply: () => { throw new RpcAnswerError("execution failed", 3); } }, "SIM_PROVIDER_DISAGREEMENT"],
      [{ simReply: () => { throw new RpcAnswerError("internal error", -32603); } }, "SIM_PROVIDER_DISAGREEMENT"],
      [{ simReply: () => "not hex" }, "SIM_PROVIDER_DISAGREEMENT"],
    ];
    for (const [over, want] of cases) {
      const r = await third(over);
      assert.equal(r.status, want, `${Object.keys(over)[0]}: ${r.error}`);
      noPlan(r);
    }
    for (const over of [{ down: true }, { simReply: () => { throw new RpcAnswerError("header not found", -32000); }, gasReply: () => { throw new RpcAnswerError("unknown block", -32000); } }]) {
      const r = await third(over);
      assert.equal(r.status, READY, r.error);
      assert.equal(r.gasEstimates, 2);
    }
  });
  it("R2 GAS: within 2 % is costed at the HIGHEST; past 2 % GAS_ESTIMATE_MISMATCH (never a dropped outlier); agreeing but out of range GAS_ESTIMATE_OUT_OF_RANGE", async () => {
    const st = chain();
    const at = (g) => node(st, { gasReply: () => toQuantity(g) });
    const ok = (await run(st, [at(900_000n), at(918_000n)])).r; // exactly 2 % (inclusive)
    assert.equal(ok.status, READY, ok.error);
    assert.deepEqual([ok.gasEstimate, ok.gasUnits], [918_000n, 1_101_600n]);
    assert.equal((await run(st, [at(900_000n), at(918_001n)])).r.status, "GAS_ESTIMATE_MISMATCH");
    for (const far of [25_000_001n, 30_000_001n]) assert.equal((await run(st, [at(800_000n), at(800_000n), at(far)])).r.status, "GAS_ESTIMATE_MISMATCH", String(far));
    assert.equal((await run(st, [at(25_000_001n), at(25_000_001n)])).r.status, "GAS_ESTIMATE_OUT_OF_RANGE");
    assert.equal((await run(st, [at(0n), at(0n)])).r.status, "GAS_ESTIMATE_OUT_OF_RANGE");
  });
  it("R2 DISTINCT: aliases of one provider (case / whitespace, two subdomains of one registrable domain, a blank tag) count once -> SIM_QUORUM_UNMET", async () => {
    const st = chain();
    for (const tags of [["rpc.alpha.invalid", " RPC.ALPHA.INVALID "], ["eth-mainnet.g.alchemy.com", "eth-us-east.g.alchemy.com"], ["rpc.alpha.invalid", "   "]]) {
      const { r } = await run(st, null, { rpc: aliasRpc(tags, st) });
      assert.equal(r.status, "SIM_QUORUM_UNMET", `${tags.join(" | ")}: ${r.error}`);
      noPlan(r);
    }
    assert.equal((await run(st, null, { rpc: aliasRpc(["rpc.alpha.invalid", "rpc.beta.invalid"], st) })).r.status, READY);
    assert.deepEqual(["https://A.alchemy.com/x", "alchemy.com", " Alchemy.COM ", "rpc.alpha.invalid", "", null].map((t) => X.providerIdentity({ provider: t })), ["alchemy.com", "alchemy.com", "alchemy.com", "rpc.alpha.invalid", null, null]);
  });
  it("R3 ROUNDING: gas units round UP, the zero-net boundary refuses, net after bid must clear a minimum that must be > 0", async () => {
    const st = { ...chain(), gas: 900_001n };
    const { r } = await run(st, [node(st), node(st)]);
    assert.equal(r.status, READY, r.error);
    assert.equal(r.gasUnits, 1_080_002n, "ceil(900,001 x 1.2) = ceil(1,080,001.2)");
    assert.equal(r.gasCostWei, 1_080_002n * BASE_FEE);
    const s1 = { ...SETTINGS, minNetProfitWei: 1n, bidShareBps: 5_000n };
    // Codex #842 r1 case: 800,001 gas at 1 wei, proceeds 960,002 -> net 0 (a floor would have charged 960,001)
    assert.equal(X.planEconomics({ profitWei: 960_002n, gasEstimate: 800_001n, baseFeeWei: 1n, settings: s1 }).status, "GAS_EXCEEDS_PROFIT");
    const edge = X.planEconomics({ profitWei: 960_003n, gasEstimate: 800_001n, baseFeeWei: 1n, settings: s1 });
    assert.deepEqual([edge.status, edge.netAfterBidWei], [READY, 1n]);
    const s10 = { ...s1, minNetProfitWei: 10n };
    assert.equal(X.planEconomics({ profitWei: 960_002n + 10n, gasEstimate: 800_001n, baseFeeWei: 1n, settings: s10 }).status, READY);
    assert.equal(X.planEconomics({ profitWei: 960_002n + 9n, gasEstimate: 800_001n, baseFeeWei: 1n, settings: s10 }).status, "BELOW_MIN_NET_PROFIT");
    for (const bad of [0n, -1n, 1, undefined]) assert.throws(() => X.createAaveV3ExecPlanner({ settings: { ...SETTINGS, minNetProfitWei: bad } }), /minNetProfitWei must be a bigint > 0/);
  });
  it("R4 STATUS: ready and refused records hold calldataKeccak + calldataBytes, never the bytes; the armed runner hands the signer exactly the hashed bytes", async () => {
    const st = chain();
    const { r } = await run(st, [node(st), node(st)]);
    const json = (o) => JSON.stringify(o, (_k, v) => (typeof v === "bigint" ? String(v) : v));
    assert.equal(r.calldataKeccak, keccak256(Buffer.from(r.livePlan.data.slice(2), "hex")));
    assert.equal(r.calldataBytes, (r.livePlan.data.length - 2) / 2);
    assert.equal(json(r).includes(r.livePlan.data.slice(10, 200)), false);
    const refused = (await run(st, [node(st), node(st, { simSkew: 1n })])).r;
    assert.deepEqual([refused.status, refused.calldataKeccak], ["SIM_PROVIDER_DISAGREEMENT", r.calldataKeccak]);
    assert.equal(json(refused).includes(r.livePlan.data.slice(10, 200)), false);
    // armed runner (KEEPER_CASCADE_LIVE_PLANS=1): the on-disk status has the digest of the bytes the session receives
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w69-aave-r4-"));
    try {
      const config = loadRunnerConfig({ KEEPER_LIVE_ARMED: "0", KEEPER_STATE_DIR: dir, KEEPER_ENABLE_PEGKEEPER: "0", KEEPER_ENABLE_SKY: "0", KEEPER_ENABLE_AVANTIS: "0" });
      config.cascade = keeperCascadeSettings({ KEEPER_CASCADE_LIVE_PLANS: "1" });
      const seen = [];
      const live = { execute: async (a) => (seen.push(...(a.cascadePlans ?? [])), { planned: 0, broadcast: 0, results: [] }), statusFields: () => ({}) };
      await runKeeperCycle({ config, live, aaveV3Discovery: async () => ({ chains: [{ chainId: 1, candidates: [{ borrower: LIQ, execution: r }] }] }), now: () => NOW_MS });
      assert.equal(seen.length, 1);
      const raw = fs.readFileSync(config.statusPath, "utf8");
      const x = JSON.parse(raw).aaveV3Discovery.chains[0].candidates[0].execution;
      assert.deepEqual([x.calldataKeccak, x.calldataBytes], [keccak256(Buffer.from(seen[0].data.slice(2), "hex")), (seen[0].data.length - 2) / 2]);
      assert.equal(raw.includes(seen[0].data.slice(10, 200)), false, "armed: still no calldata in the status file");
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
  it("R5 AMOUNTS: flash loan = step 0 approval = the sized pull, request = the liquidationCall argument; a Pool that pulls (or seizes) another amount refuses", async () => {
    const st = chain();
    const { r, sizing } = await run(st, [node(st), node(st)]);
    assert.equal(r.status, READY, r.error);
    const [, , , amount, [s0]] = E.abiDecode(FLASH_STEPS_ARGS, `0x${r.livePlan.data.slice(10)}`);
    assert.deepEqual([amount, s0[4]], [sizing.plan.borrowAmount, sizing.plan.borrowAmount]);
    assert.equal(E.abiDecode(LIQ_ARGS, `0x${s0[6].slice(10)}`)[3], sizing.plan.debtToCover);
    const less = (await run({ ...st }, [node(st, { pullDelta: -1n }), node(st, { pullDelta: -1n })])).r;
    assert.equal(less.status, "SIM_PULL_MISMATCH", less.error);
    noPlan(less);
    // the pull probe went out on every provider in the same round: the same call with step 0 approving the pull - 1
    const nodes = [node(st), node(st)];
    const approvals = [];
    for (const n of nodes) {
      const call = n.call;
      n.call = (m, p) => {
        if (m === "eth_call" && p[0]?.to?.toLowerCase() === EXEC) approvals.push(E.abiDecode(FLASH_STEPS_ARGS, `0x${p[0].data.slice(10)}`)[4][0][4]);
        return call(m, p);
      };
    }
    assert.equal((await run(st, nodes)).r.status, READY);
    assert.deepEqual(approvals.sort(), [sizing.plan.borrowAmount - 1n, sizing.plan.borrowAmount - 1n, sizing.plan.borrowAmount, sizing.plan.borrowAmount].sort());
    // one provider whose pull probe does not fail at step 0 (a Pool pulling less there) disagrees with the other
    const odd = (await run(st, [node(st), node(st, { pullDelta: -1n })])).r;
    assert.equal(odd.status, "SIM_PROVIDER_DISAGREEMENT", odd.error);
    const more = (await run(st, [node(st, { pullDelta: 1n }), node(st, { pullDelta: 1n })])).r;
    assert.deepEqual([more.status, more.detail?.revertSelector], ["SIM_REVERTED", E.encodeV3Error("StepFailed(uint256)", [0n]).slice(0, 10).toLowerCase()]);
    noPlan(more);
  });
  it("R6 ONCE: the armed signer gets a plan at most once — the next cycle and a restart are BLOCKED_PENDING by the journal; flags off hand it nothing", async () => {
    const st = chain();
    const { r } = await run(st, [node(st), node(st)]);
    // flags off: neither KEEPER_CASCADE_LIVE_PLANS=0 nor a disarmed runner ever hands the session the plan
    for (const flag of ["0", undefined]) {
      const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w69-aave-r6-"));
      try {
        const config = loadRunnerConfig({ KEEPER_LIVE_ARMED: "0", KEEPER_STATE_DIR: dir, KEEPER_ENABLE_PEGKEEPER: "0", KEEPER_ENABLE_SKY: "0", KEEPER_ENABLE_AVANTIS: "0" });
        config.cascade = keeperCascadeSettings(flag === undefined ? {} : { KEEPER_CASCADE_LIVE_PLANS: flag });
        const seen = [];
        const live = { execute: async (a) => (seen.push(...(a.cascadePlans ?? [])), { planned: 0, broadcast: 0, results: [] }), statusFields: () => ({}) };
        await runKeeperCycle({ config, live, aaveV3Discovery: async () => ({ chains: [{ chainId: 1, candidates: [{ borrower: LIQ, execution: r }] }] }), now: () => NOW_MS });
        assert.equal(seen.length, 0);
      } finally {
        fs.rmSync(dir, { recursive: true, force: true });
      }
    }
    const dir = tempDir();
    try {
      const mock = createMockEvm({
        executor: EXEC,
        onCall: ({ to, data }) => {
          if (to !== EXEC) return null;
          const mp = E.abiDecode(FLASH_STEPS_ARGS, `0x${data.slice(10)}`)[6];
          return mp > r.simulatedProfit ? { revert: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [r.simulatedProfit, mp]) } : { result: "0x" };
        },
      });
      const keyFile = writeKeyFile(dir);
      const env = armedEnv("KEEPER", { keyFile, executor: EXEC, extra: { KEEPER_ENABLE_PEGKEEPER: "0", KEEPER_ENABLE_SKY: "0" } });
      const open = async () => L.openEvmLiveSession({
        config: L.resolveLiveArming(env, { ...keeperLiveSpec({}), requiresV3: () => true }).config, env, stateDir: path.join(dir, "state"),
        deps: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), breaker: { check: () => ({ ok: true }), recordRevert: () => {}, recordSuccess: () => {} } },
      });
      const signable = { ...r.livePlan, pricedAtBlock: undefined, pricedAtBlockHash: undefined, pricedAtBaseFeeWei: undefined };
      let s = await open();
      assert.equal((await s.executePlans([signable])).results[0].outcome, "BROADCAST");
      const sent = mock.state.relayLog.length;
      assert.equal((await s.executePlans([signable])).results[0].outcome, "BLOCKED_PENDING", "next cycle, same plan");
      s.close();
      s = await open();
      assert.equal((await s.executePlans([signable])).results[0].outcome, "BLOCKED_PENDING", "after a restart");
      assert.equal(mock.state.relayLog.length, sent);
      assert.equal(new Set(mock.bundleTxs().map((t) => L.parseSignedEip1559(t).hash)).size, 1, "one signed transaction, ever");
      s.close();
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});

// =====================================================================================================================
// #833 round 2 (Codex REQUEST_CHANGES at bd52d1e3): F3 (R4 status), F4 (R6 durable handoff), F5 (scan off the existing path)
const ser = (o) => JSON.stringify(o, (_k, v) => (typeof v === "bigint" ? String(v) : v));
function prng(seed) {
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6d2b79f5) >>> 0;
    let t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}
function cycleConfig(dir, flag = "1") {
  const config = loadRunnerConfig({ KEEPER_LIVE_ARMED: "0", KEEPER_STATE_DIR: dir, KEEPER_ENABLE_PEGKEEPER: "0", KEEPER_ENABLE_SKY: "0", KEEPER_ENABLE_AVANTIS: "0" });
  config.cascade = keeperCascadeSettings({ KEEPER_CASCADE_LIVE_PLANS: flag });
  return config;
}
const discoveryOf = (...execs) => async () => ({ chains: [{ chainId: 1, candidates: execs.map((x) => ({ borrower: LIQ, execution: x })) }] });
const readStatus = (config) => JSON.parse(fs.readFileSync(config.statusPath, "utf8"));
const recordingLive = (calls) => ({ execute: async (a) => (calls.push(a), { planned: 0, broadcast: 0, results: [] }), statusFields: () => ({}) });
/** The `len`-char window of `hex` with the most distinct characters (a high-entropy slice, never padding). */
function richWindow(hex, len) {
  let best = 0;
  let score = -1;
  for (let i = 0; i + len <= hex.length; i += 2) {
    const n = new Set(hex.slice(i, i + len)).size;
    if (n > score) [best, score] = [i, n];
  }
  return hex.slice(best, best + len);
}
/** A synthetic SIMULATED_READY signer plan, bound exactly as the planner binds one (R6). */
function synthPlan(pin, salt = 0, { chainId = 1 } = {}) {
  const data = `0x${E.V3_SELECTORS.executeFlashSteps.slice(2)}${BigInt(salt).toString(16).padStart(64, "0")}${pin.toString(16).padStart(64, "0")}`;
  const calldataKeccak = keccak256(Buffer.from(data.slice(2), "hex")).toLowerCase();
  const pricedAtBlockHash = `0x${(pin * 1_000n + BigInt(salt)).toString(16).padStart(64, "0")}`;
  const id = J.aaveV3PlanId({ chainId, borrower: LIQ, debtAsset: USDC, collateralAsset: WETH, pinHash: pricedAtBlockHash, calldataKeccak });
  return Object.freeze({ id, source: "aave_v3_liquidation", chainId, kind: "V3", borrower: LIQ, debtAsset: USDC.toLowerCase(), collateralAsset: WETH.toLowerCase(), calldataKeccak, to: EXEC, data, value: 0n, pricedAtBlock: pin, pricedAtBlockHash });
}
const readyRecord = (p) => X.execStatusRecord({ status: "SIMULATED_READY", livePlan: p });
async function until(cond, label) {
  for (let i = 0; i < 500 && !cond(); i++) await new Promise((res) => setImmediate(res));
  assert.ok(cond(), label);
}

describe("W69 Aave v3 execution: round 2 (Codex F3 / F4 / F5 at bd52d1e3)", () => {
  const tmp = [];
  after(() => tmp.forEach((d) => fs.rmSync(d, { recursive: true, force: true })));
  const mk = (tag) => {
    const d = fs.mkdtempSync(path.join(os.tmpdir(), `w69-aave-r2-${tag}-`));
    tmp.push(d);
    return d;
  };

  it("F3 (Codex's case): every provider answers -32000 with a message echoing 26 bytes of the input -> SIM_REVERTED; keeper_status.json holds no echoed byte", async () => {
    const st = chain();
    let echoed = null;
    const echo = (data) => {
      echoed = richWindow(data.slice(10).toLowerCase(), 52); // 26 bytes of the executor input
      throw new RpcAnswerError(`execution reverted: bad input ${echoed}`, -32000);
    };
    const { r } = await run(st, [node(st, { simEcho: echo }), node(st, { simEcho: echo }), node(st, { simEcho: echo })]);
    assert.equal(r.status, "SIM_REVERTED");
    assert.deepEqual(r.detail, { rpcErrorCode: -32000 }, "the JSON-RPC code as an integer, never the message");
    assert.equal("error" in r, false);
    const dir = mk("f3");
    const config = cycleConfig(dir, "0");
    await runKeeperCycle({ config, aaveV3Discovery: discoveryOf(r), now: () => NOW_MS });
    const raw = fs.readFileSync(config.statusPath, "utf8").toLowerCase();
    assert.equal(raw.includes(echoed), false, "the echoed calldata bytes are not in the status file");
    assert.equal(raw.includes(echoed.slice(0, 20)), false);
    const x = JSON.parse(raw).aavev3discovery.chains[0].candidates[0].execution;
    assert.equal(x.status, "sim_reverted");
    assert.equal(x.calldatakeccak, r.calldataKeccak);
  });

  it("F3 property: provider errors / replies embedding the calldata (whole or fragments, upper / lower, with or without 0x) never add a calldata substring longer than a 4-byte selector to the status", async () => {
    const rnd = prng(0x833);
    const st0 = chain();
    const ref = (await run(st0, [node(st0), node(st0)])).r;
    const cd = ref.livePlan.data.slice(2).toLowerCase();
    const W = 9; // one hex digit longer than the 4-byte selector (8) R4 admits
    const windows = [...new Set(Array.from({ length: cd.length - W + 1 }, (_, i) => cd.slice(i, i + W)).filter((w) => new Set(w).size >= 3))];
    const kinds = ["simMsg", "simData", "simOne", "gasMsg", "gasResult", "gasErrData", "pullMsg"];
    const noiseHex = (n) => Array.from({ length: n }, () => "0123456789abcdef"[Math.floor(rnd() * 16)]).join("");
    const seenStatus = new Set();
    for (let k = 0; k < 42; k++) {
      const kind = kinds[k % kinds.length];
      const whole = rnd() < 0.25;
      const fragLen = 2 * (10 + Math.floor(rnd() * 200));
      const upper = rnd() < 0.5;
      const prefix = rnd() < 0.5;
      const pieces = 1 + Math.floor(rnd() * 3);
      const offs = Array.from({ length: pieces }, () => Math.floor(rnd() * Math.max(1, cd.length - fragLen)));
      const noise = noiseHex(cd.length + 64);
      // the same shape applied to the real input (echo) or to noise of the same length (baseline)
      const shape = (hex) => offs.map((o) => {
        let f = whole ? hex : hex.slice(o, o + fragLen);
        if (upper) f = f.toUpperCase();
        return prefix ? `0x${f}` : f;
      });
      const outcome = async (useNoise) => {
        const src = (data) => (useNoise ? noise.slice(0, data.length - 2) : data.slice(2).toLowerCase());
        const errMsg = (data, what) => new RpcAnswerError(`${what}: ${shape(src(data)).join(" ")}`, -32000);
        const errData = (data) => new RpcAnswerError("execution reverted", 3, `0x${shape(src(data))[0].replace(/^0x/i, "").slice(0, 400)}`);
        const st = chain();
        const over = {
          simMsg: [{ simEcho: (d) => { throw errMsg(d, "execution reverted"); } }, "all"],
          simData: [{ simEcho: (d) => { throw errData(d); } }, "all"],
          simOne: [{ simEcho: (d) => { throw errMsg(d, "execution reverted"); } }, "one"],
          gasMsg: [{ gasEcho: (d) => { throw errMsg(d, "gas required exceeds allowance"); } }, "one"],
          gasResult: [{ gasEcho: (d) => shape(src(d))[0] }, "one"],
          gasErrData: [{ gasEcho: (d) => { throw new RpcAnswerError("invalid params", -32602, shape(src(d)).join("")); } }, "one"],
          pullMsg: [{ simEcho: null }, "pull"],
        }[kind];
        let nodes;
        if (over[1] === "all") nodes = [node(st, over[0]), node(st, over[0]), node(st, over[0])];
        else if (over[1] === "one") nodes = [node(st), node(st), node(st, over[0])];
        else {
          // the R5 pull probe (step 0 approving pull - 1) answered with an echo on every provider
          const pull = { simEcho: (d) => {
            const approve = E.abiDecode(FLASH_STEPS_ARGS, `0x${d.slice(10)}`)[4][0][4];
            if (approve === st.sized.borrowAmount - 1n) throw errMsg(d, "execution reverted");
            return node(st).call("eth_call", [{ from: OPERATOR, to: EXEC, data: d }, { blockHash: HASH, requireCanonical: true }]);
          } };
          nodes = [node(st, pull), node(st, pull)];
        }
        return (await run(st, nodes)).r;
      };
      const echoed = await outcome(false);
      const baseline = await outcome(true);
      const ej = ser(echoed).toLowerCase();
      const bj = ser(baseline).toLowerCase();
      assert.equal("error" in echoed, false, kind);
      assert.ok(X.EXEC_STATUS_CODES.has(echoed.status), `${kind}: ${echoed.status}`);
      assert.notEqual(echoed.status, "SIMULATED_READY", kind);
      seenStatus.add(`${kind}:${echoed.status}`);
      const leaked = windows.filter((w) => ej.includes(w) && !bj.includes(w));
      assert.deepEqual(leaked, [], `${kind} (whole ${whole}, upper ${upper}, 0x ${prefix}): calldata substrings in the status`);
      if (echoed.detail?.revertSelector) assert.match(echoed.detail.revertSelector, /^0x[0-9a-f]{8}$/);
    }
    // every kind refused (SIM_REVERTED / SIM_PROVIDER_DISAGREEMENT / GAS_ESTIMATE_MISMATCH / SIM_PULL_MISMATCH)
    assert.ok(seenStatus.size >= kinds.length, [...seenStatus].join(" "));
  });

  it("F3 builder: execStatusRecord keeps only closed-form fields (unknown status -> EXEC_ERROR, strings in detail / error / unknown keys dropped)", () => {
    const evil = `0x${"ab".repeat(40)}`;
    const out = X.execStatusRecord({
      status: `SIM_REVERTED ${evil}`, error: evil, message: evil, executor: evil, calldataKeccak: evil, quote: { venue: evil, amountIn: 5n, amountOut: evil },
      detail: { rpcErrorCode: evil, revertSelector: evil, answers: -1, distinctProviders: 2, gasLow: 1n, extra: evil }, simulatedProfit: evil, gasEstimates: 3,
    });
    assert.deepEqual(out, { status: "EXEC_ERROR", quote: { venue: null, amountIn: 5n }, gasEstimates: 3, detail: { distinctProviders: 2, gasLow: 1n } });
    assert.equal(ser(out).includes("abab"), false);
    // a livePlan only survives (non-enumerable) on SIMULATED_READY
    const p = synthPlan(HEAD);
    assert.equal(X.execStatusRecord({ status: "QUOTE_SHORTFALL", livePlan: p }).livePlan, undefined);
    const ok = readyRecord(p);
    assert.equal(ok.livePlan, p);
    assert.equal(Object.keys(ok).includes("livePlan"), false);
    assert.equal(ok.planId, p.id);
  });

  it("F4 (Codex's sequence): BROADCAST -> BLOCKED_PENDING -> receipt + head advance + reopen: the runner never hands the plan over again; the relay sees one signed transaction", async () => {
    const st = chain();
    const { r } = await run(st, [node(st), node(st)]);
    const dir = tempDir();
    try {
      const mock = createMockEvm({
        executor: EXEC,
        onCall: ({ to, data }) => {
          if (to !== EXEC) return null;
          const mp = E.abiDecode(FLASH_STEPS_ARGS, `0x${data.slice(10)}`)[6];
          return mp > r.simulatedProfit ? { revert: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [r.simulatedProfit, mp]) } : { result: "0x" };
        },
      });
      const keyFile = writeKeyFile(dir);
      const env = armedEnv("KEEPER", { keyFile, executor: EXEC, extra: { KEEPER_ENABLE_PEGKEEPER: "0", KEEPER_ENABLE_SKY: "0" } });
      const open = async () => L.openEvmLiveSession({
        config: L.resolveLiveArming(env, { ...keeperLiveSpec({}), requiresV3: () => true }).config, env, stateDir: path.join(dir, "state"),
        deps: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), breaker: { check: () => ({ ok: true }), recordRevert: () => {}, recordSuccess: () => {} } },
      });
      // the mock chain is not at the scan's pin: the session gets the plan without its scan binding (the boundary under test is the runner's)
      const strip = (p) => ({ ...p, pricedAtBlock: undefined, pricedAtBlockHash: undefined, pricedAtBaseFeeWei: undefined });
      let s = await open();
      const handed = [];
      const live = { execute: async (a) => { handed.push(...(a.cascadePlans ?? []).map((p) => p.id)); return s.executePlans((a.cascadePlans ?? []).map(strip)); }, statusFields: () => ({}) };
      const cycle = async () => {
        const config = cycleConfig(path.join(dir, "keeper")); // a freshly built config every cycle, the same state dir
        await runKeeperCycle({ config, live, aaveV3Discovery: discoveryOf(r), now: () => NOW_MS });
        return readStatus(config).aaveV3Handoff;
      };
      const h1 = await cycle();
      const txHash = mock.bundleTxs().length ? L.parseSignedEip1559(mock.bundleTxs()[0]).hash : null;
      assert.match(String(txHash), /^0x[0-9a-f]{64}$/, "cycle 1 broadcast");
      assert.equal((await s.executePlans([strip(r.livePlan)])).results[0].outcome, "BLOCKED_PENDING", "the signer's own guard while pending");
      const h2 = await cycle();
      mock.mine(txHash);
      mock.state.headNumber += 1n;
      s.close();
      s = await open();
      const h3 = await cycle(); // after receipt + head advance + reopen
      assert.deepEqual(handed, [r.livePlan.id], "handed over exactly once across the three cycles");
      assert.equal(new Set(mock.bundleTxs().map((t) => L.parseSignedEip1559(t).hash)).size, 1, "one signed transaction, ever");
      assert.deepEqual([h1?.handedOver, h1?.results[0].outcome, h1?.results[0].txHash], [1, "BROADCAST", txHash.toLowerCase()]);
      assert.deepEqual([h2?.handedOver, h2?.results[0].reason], [0, "AAVE_PLAN_ALREADY_FORWARDED"]);
      assert.deepEqual([h3?.handedOver, h3?.results[0].reason], [0, "AAVE_PLAN_ALREADY_FORWARDED"]);
      // control: the reopened signer alone WOULD send it again (its record settled) — the handoff journal is what holds R6
      assert.equal((await s.executePlans([strip(r.livePlan)])).results[0].outcome, "BROADCAST");
      s.close();
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("F4 crash between record and handoff: the plan stays recorded and is never handed over (at-most-once); a throwing handoff too", async () => {
    const p = synthPlan(HEAD, 1);
    const dir = mk("crash");
    const config = cycleConfig(dir);
    // RECORD (fsync'd) and then the process dies before live.execute
    assert.deepEqual(J.openAaveV3HandoffJournal({ dir: config.stateDir }).admit([p]).forward, [p]);
    const calls = [];
    await runKeeperCycle({ config, live: recordingLive(calls), aaveV3Discovery: discoveryOf(readyRecord(p)), now: () => NOW_MS });
    assert.deepEqual(calls.flatMap((c) => c.cascadePlans ?? []).map((x) => x.id), [], "the recorded plan is never handed over");
    assert.equal(calls.length, 1, "only the existing call");
    const h = readStatus(config).aaveV3Handoff;
    assert.deepEqual([h.offered, h.handedOver, h.results[0].reason], [1, 0, "AAVE_PLAN_ALREADY_FORWARDED"]);
    // a handoff that throws mid-call: recorded first, so the next cycle (a restart) refuses it too
    const q = synthPlan(HEAD, 2);
    let n = 0;
    const flaky = { execute: async (a) => { if (a.cascadePlans) { n++; throw new Error("crash inside the signer call"); } return { planned: 0, broadcast: 0, results: [] }; }, statusFields: () => ({}) };
    await runKeeperCycle({ config: cycleConfig(dir), live: flaky, aaveV3Discovery: discoveryOf(readyRecord(q)), now: () => NOW_MS });
    assert.equal(readStatus(config).aaveV3Handoff.error, "AAVE_LIVE_EXECUTION_ERROR");
    await runKeeperCycle({ config: cycleConfig(dir), live: flaky, aaveV3Discovery: discoveryOf(readyRecord(q)), now: () => NOW_MS });
    assert.equal(n, 1);
    assert.equal(readStatus(config).aaveV3Handoff.results[0].reason, "AAVE_PLAN_ALREADY_FORWARDED");
  });

  it("F4 fail closed: a corrupt, torn, foreign or unreadable journal and a failed append forward nothing; an unbound id is refused", async () => {
    const p = synthPlan(HEAD, 3);
    const good = `${JSON.stringify({ k: "fwd", id: synthPlan(HEAD, 9).id, chainId: 1, pin: String(HEAD), pinHash: synthPlan(HEAD, 9).pricedAtBlockHash, calldataKeccak: synthPlan(HEAD, 9).calldataKeccak })}\n`;
    const cases = [
      ["garbage", "not json\n", "AAVE_HANDOFF_JOURNAL_CORRUPT"],
      ["torn", good.slice(0, -1), "AAVE_HANDOFF_JOURNAL_CORRUPT"],
      ["extra-field", good.replace('{"k"', '{"x":1,"k"'), "AAVE_HANDOFF_JOURNAL_CORRUPT"],
      ["late-floor", `${good}${JSON.stringify({ k: "floor", schema: J.AAVE_HANDOFF_JOURNAL_SCHEMA, floors: {} })}\n`, "AAVE_HANDOFF_JOURNAL_CORRUPT"],
      ["directory", null, "AAVE_HANDOFF_JOURNAL_UNREADABLE"],
    ];
    for (const [tag, body, code] of cases) {
      const dir = mk(tag);
      const config = cycleConfig(dir);
      const file = path.join(config.stateDir, J.AAVE_HANDOFF_JOURNAL_FILE);
      fs.mkdirSync(config.stateDir, { recursive: true });
      if (body === null) fs.mkdirSync(file);
      else fs.writeFileSync(file, body);
      const calls = [];
      await runKeeperCycle({ config, live: recordingLive(calls), aaveV3Discovery: discoveryOf(readyRecord(p)), now: () => NOW_MS });
      assert.deepEqual(calls.flatMap((c) => c.cascadePlans ?? []).map((x) => x.id), [], `${tag}: nothing handed over`);
      assert.equal(calls.length, 1, `${tag}: only the existing call`);
      const h = readStatus(config).aaveV3Handoff;
      assert.deepEqual([h.handedOver, h.results[0].reason], [0, code], tag);
      if (body !== null) assert.equal(fs.readFileSync(file, "utf8"), body, `${tag}: the journal is left for the operator`);
    }
    // a failed durable append: nothing handed over
    const dir = mk("append");
    const broken = J.openAaveV3HandoffJournal({ dir, fsImpl: { ...fs, fsyncSync: () => { throw new Error("EIO"); } } });
    const calls = [];
    const h = await handOverAaveV3Plans({ live: recordingLive(calls), plans: [p], args: {}, journal: broken });
    assert.deepEqual([calls.length, h.handedOver, h.results[0].reason], [0, 0, "AAVE_HANDOFF_JOURNAL_WRITE_FAILED"]);
    // a plan whose id does not bind its own calldata / pin
    const j = J.openAaveV3HandoffJournal({ dir: mk("unbound") });
    for (const bad of [{ ...p, data: `${p.data.slice(0, -2)}ff` }, { ...p, pricedAtBlockHash: `0x${"cd".repeat(32)}` }, { ...p, borrower: addr(0xbad) }, { ...p, pricedAtBlock: undefined }]) {
      assert.deepEqual(j.admit([bad]).refused.map((x) => x.reason), ["AAVE_PLAN_ID_UNBOUND"]);
    }
  });

  it("F4 bound: records far behind the newest pin are pruned, the chain's floor rises, and a pruned plan id is refused below the floor", () => {
    const dir = mk("bound");
    const j = J.openAaveV3HandoffJournal({ dir, retainBlocks: 5n, maxEntriesPerChain: 4 });
    const old = synthPlan(100n);
    assert.equal(j.admit([old]).forward.length, 1);
    assert.equal(j.admit([synthPlan(105n)]).forward.length, 1);
    assert.equal(j.admit([synthPlan(111n)]).forward.length, 1); // 111 - 100 > 2 x 5: compaction, floor 106
    const file = path.join(dir, J.AAVE_HANDOFF_JOURNAL_FILE);
    const lines = fs.readFileSync(file, "utf8").trim().split("\n").map((l) => JSON.parse(l));
    assert.deepEqual(lines[0], { k: "floor", schema: J.AAVE_HANDOFF_JOURNAL_SCHEMA, floors: { 1: "106" } });
    assert.deepEqual(lines.slice(1).map((l) => l.pin), ["111"]);
    assert.deepEqual(j.admit([old]).refused.map((x) => x.reason), ["AAVE_PLAN_PIN_BELOW_JOURNAL_FLOOR"], "pruned, still never again");
    assert.deepEqual(j.admit([synthPlan(105n)]).refused.map((x) => x.reason), ["AAVE_PLAN_PIN_BELOW_JOURNAL_FLOOR"]);
    // the entry cap: past 4 records on a chain only the newest half stay and the floor rises to the oldest kept pin
    for (let i = 0; i < 5; i++) assert.equal(j.admit([synthPlan(112n + BigInt(i))]).forward.length, 1);
    const after = J.openAaveV3HandoffJournal({ dir, retainBlocks: 5n, maxEntriesPerChain: 4 });
    assert.deepEqual(after.admit([synthPlan(111n)]).refused.map((x) => x.reason), ["AAVE_PLAN_PIN_BELOW_JOURNAL_FLOOR"]);
    assert.ok(fs.readFileSync(file, "utf8").trim().split("\n").length <= 1 + 4 + 1);
    // another chain keeps its own records and floor
    assert.equal(after.admit([synthPlan(100n, 0, { chainId: 8453 })]).forward.length, 1);
  });

  it("round 3 (Codex): a record field of the wrong JSON type is a corrupt journal: nothing handed over, status written, no throw", async () => {
    const seed = synthPlan(HEAD, 9);
    const rec = { k: "fwd", id: seed.id, chainId: 1, pin: String(HEAD), pinHash: seed.pricedAtBlockHash, calldataKeccak: seed.calldataKeccak };
    const floor = { k: "floor", schema: J.AAVE_HANDOFF_JOURNAL_SCHEMA, floors: { 1: "5" } };
    const wrong = (v) => [[v], { 0: v }, Number.isNaN(Number(v)) ? 7 : Number(v), null, true, [[v]]];
    const bodies = [];
    for (const field of ["id", "pin", "pinHash", "calldataKeccak"]) for (const w of wrong(rec[field])) bodies.push([`fwd.${field}=${JSON.stringify(w).slice(0, 24)}`, `${JSON.stringify({ ...rec, [field]: w })}\n`]);
    for (const w of ["1", [1], 1.5, null, 0, -1]) bodies.push([`fwd.chainId=${JSON.stringify(w)}`, `${JSON.stringify({ ...rec, chainId: w })}\n`]);
    for (const w of [["5"], 5, null, { v: "5" }]) bodies.push([`floor.floors[1]=${JSON.stringify(w)}`, `${JSON.stringify({ ...floor, floors: { 1: w } })}\n`]);
    for (const w of [null, [], "x", 3]) bodies.push([`floor.floors=${JSON.stringify(w)}`, `${JSON.stringify({ ...floor, floors: w })}\n`]);
    for (const w of [[J.AAVE_HANDOFF_JOURNAL_SCHEMA], null]) bodies.push([`floor.schema=${JSON.stringify(w).slice(0, 12)}`, `${JSON.stringify({ ...floor, schema: w })}\n`]);
    for (const w of ["null\n", "[]\n", "7\n", '"fwd"\n', `${JSON.stringify([rec])}\n`]) bodies.push([`line=${w.trim().slice(0, 12)}`, w]);
    const p = synthPlan(HEAD, 3); // another, valid plan: it must not be admitted past a corrupt file
    for (const [tag, body] of bodies) {
      const dir = mk("types");
      fs.writeFileSync(path.join(dir, J.AAVE_HANDOFF_JOURNAL_FILE), body);
      let out;
      assert.doesNotThrow(() => { out = J.openAaveV3HandoffJournal({ dir }).admit([p, seed]); }, tag);
      assert.deepEqual([out.forward.length, ...out.refused.map((x) => x.reason)], [0, "AAVE_HANDOFF_JOURNAL_CORRUPT", "AAVE_HANDOFF_JOURNAL_CORRUPT"], tag);
      assert.equal(fs.readFileSync(path.join(dir, J.AAVE_HANDOFF_JOURNAL_FILE), "utf8"), body, `${tag}: nothing appended`);
    }
    // Codex's two fixtures through the runner: the existing call runs, no Aave handoff, the cycle completes and writes status
    for (const field of ["calldataKeccak", "id"]) {
      const dir = mk(`types-run-${field}`);
      const config = cycleConfig(dir);
      fs.mkdirSync(config.stateDir, { recursive: true });
      fs.writeFileSync(path.join(config.stateDir, J.AAVE_HANDOFF_JOURNAL_FILE), `${JSON.stringify({ ...rec, [field]: [rec[field]] })}\n`);
      const calls = [];
      await runKeeperCycle({ config, live: recordingLive(calls), aaveV3Discovery: discoveryOf(readyRecord(p)), now: () => NOW_MS });
      assert.deepEqual([calls.length, calls.flatMap((c) => c.cascadePlans ?? []).length], [1, 0], field);
      const h = readStatus(config).aaveV3Handoff;
      assert.deepEqual([h.handedOver, h.results[0].reason], [0, "AAVE_HANDOFF_JOURNAL_CORRUPT"], field);
    }
    // a plan whose fields are not strings is unbound (nothing is converted to text), not a throw
    const j = J.openAaveV3HandoffJournal({ dir: mk("types-plan") });
    for (const bad of [{ ...p, pricedAtBlockHash: [p.pricedAtBlockHash] }, { ...p, borrower: [p.borrower] }, { ...p, calldataKeccak: [p.calldataKeccak] }, { ...p, id: [p.id] }]) {
      assert.deepEqual(j.admit([bad]).refused.map((x) => x.reason), ["AAVE_PLAN_ID_UNBOUND"]);
    }
  });

  it("round 3 (Codex): the per-chain cap holds when records share the cut height, and every recorded plan id stays refused", () => {
    const countOf = (file, chainId = 1) => fs.readFileSync(file, "utf8").trim().split("\n").map((l) => JSON.parse(l)).filter((r) => r.k === "fwd" && r.chainId === chainId).length;
    // Codex's fixture 1: 10,001 distinct ids at one pin height under the production cap, in one admission
    const dir = mk("cap-prod");
    const file = path.join(dir, J.AAVE_HANDOFF_JOURNAL_FILE);
    const many = Array.from({ length: J.AAVE_HANDOFF_MAX_ENTRIES_PER_CHAIN + 1 }, (_, i) => synthPlan(500n, i));
    const first = J.openAaveV3HandoffJournal({ dir }).admit(many);
    assert.deepEqual([first.forward.length, first.compactionFailed], [many.length, false]);
    assert.ok(countOf(file) <= J.AAVE_HANDOFF_MAX_ENTRIES_PER_CHAIN, `kept ${countOf(file)}`);
    const again = J.openAaveV3HandoffJournal({ dir }).admit(many);
    assert.equal(again.forward.length, 0, "none of the 10,001 is ever handed over again");
    assert.ok(again.refused.every((x) => ["AAVE_PLAN_ALREADY_FORWARDED", "AAVE_PLAN_PIN_BELOW_JOURNAL_FLOOR"].includes(x.reason)));
    // Codex's fixture 2: four, then one, at one height with a cap of four
    const dir2 = mk("cap-4");
    const file2 = path.join(dir2, J.AAVE_HANDOFF_JOURNAL_FILE);
    const open2 = () => J.openAaveV3HandoffJournal({ dir: dir2, retainBlocks: 50n, maxEntriesPerChain: 4 });
    const five = Array.from({ length: 5 }, (_, i) => synthPlan(700n, i));
    assert.equal(open2().admit(five.slice(0, 4)).forward.length, 4);
    assert.equal(open2().admit(five.slice(4)).forward.length, 1);
    assert.ok(countOf(file2) <= 4, `kept ${countOf(file2)}`);
    assert.equal(open2().admit(five).forward.length, 0);
    // model: random admissions (shared heights, two chains, restarts) with a tiny cap. After every call the file holds at most
    // `cap` records per chain, and no plan id is ever returned in `forward` twice.
    for (const seed of [11, 12, 13, 14]) {
      const rnd = prng(0x833 + seed);
      const d = mk(`cap-model${seed}`);
      const f = path.join(d, J.AAVE_HANDOFF_JOURNAL_FILE);
      const cap = 3 + (seed % 3);
      const open = () => J.openAaveV3HandoffJournal({ dir: d, retainBlocks: 4n, maxEntriesPerChain: cap });
      let j = open();
      let pin = 100n;
      const pool = [];
      const forwarded = new Set();
      for (let step = 0; step < 300; step++) {
        if (rnd() < 0.2) pin += BigInt(Math.floor(rnd() * 3));
        if (rnd() < 0.1) j = open();
        const chainId = rnd() < 0.7 ? 1 : 8453;
        const offer = Array.from({ length: 1 + Math.floor(rnd() * (cap + 3)) }, () => (rnd() < 0.7 || !pool.length ? synthPlan(pin, step * 100 + Math.floor(rnd() * 90), { chainId }) : pool[Math.floor(rnd() * pool.length)]));
        const uniq = [...new Map(offer.map((x) => [x.id, x])).values()];
        pool.push(...uniq);
        const out = j.admit(uniq);
        assert.equal(out.compactionFailed, false);
        for (const x of out.forward) {
          assert.ok(!forwarded.has(x.id), `seed ${seed} step ${step}: ${x.id} forwarded twice`);
          forwarded.add(x.id);
        }
        for (const c of [1, 8453]) assert.ok(countOf(f, c) <= cap, `seed ${seed} step ${step}: chain ${c} holds ${countOf(f, c)} > cap ${cap}`);
      }
      assert.ok(forwarded.size > 50, `seed ${seed}: the model forwarded ${forwarded.size}`);
      assert.equal(open().admit([...new Map(pool.filter((x) => forwarded.has(x.id)).map((x) => [x.id, x])).values()]).forward.length, 0, `seed ${seed}: after a restart`);
    }
  });

  it("F4 model: random interleavings of cycles, restarts, receipts and crashes hand every plan id over at most once", async () => {
    for (const seed of [1, 2, 3]) {
      const rnd = prng(0x4b1d + seed);
      const dir = mk(`model${seed}`);
      const bounds = { retainBlocks: 6n, maxEntriesPerChain: 6 };
      let journal = J.openAaveV3HandoffJournal({ dir: path.join(dir, "state"), ...bounds });
      const handed = [];
      const sent = [];
      let pending = null; // the fake signer: one unreconciled transaction per chain blocks the next (BLOCKED_PENDING)
      const live = {
        execute: async (a) => {
          const results = [];
          for (const p of a.cascadePlans ?? []) {
            handed.push(p.id);
            if (pending) results.push({ id: p.id, chainId: 1, kind: "V3", outcome: "BLOCKED_PENDING", reason: "PENDING" });
            else {
              pending = p.id;
              sent.push(p.id);
              results.push({ id: p.id, chainId: 1, kind: "V3", outcome: "BROADCAST", txHash: `0x${"1".repeat(64)}` });
            }
          }
          return { planned: results.length, broadcast: results.filter((x) => x.outcome === "BROADCAST").length, results };
        },
        statusFields: () => ({}),
      };
      let pin = 1_000n;
      const pool = [synthPlan(pin)];
      for (let step = 0; step < 70; step++) {
        const x = rnd();
        if (x < 0.15) journal = J.openAaveV3HandoffJournal({ dir: path.join(dir, "state"), ...bounds }); // restart
        else if (x < 0.25) pending = null; // receipt: the fake signer's record settles
        else if (x < 0.35) {
          pin += BigInt(1 + Math.floor(rnd() * 4)); // a new pin: new plan ids
          pool.push(synthPlan(pin, step));
        } else if (x < 0.42) journal.admit([pool[Math.floor(rnd() * pool.length)]]); // crash right after RECORD
        else {
          const offer = [...new Set(Array.from({ length: 1 + Math.floor(rnd() * 3) }, () => pool[Math.floor(rnd() * pool.length)]))];
          await runKeeperCycle({ config: cycleConfig(path.join(dir, "state")), live, aaveV3Journal: journal, aaveV3Discovery: discoveryOf(...offer.map(readyRecord)), now: () => NOW_MS });
        }
      }
      assert.equal(new Set(handed).size, handed.length, `seed ${seed}: a plan id was handed over twice (${handed.length} handoffs)`);
      assert.equal(new Set(sent).size, sent.length, `seed ${seed}: a plan id was sent twice`);
      assert.ok(handed.length > 0, `seed ${seed}: the model forwarded something`);
      // after everything (and a final restart), none of the handed plans is ever handed over again
      const final = J.openAaveV3HandoffJournal({ dir: path.join(dir, "state"), ...bounds }).admit(pool.filter((p) => handed.includes(p.id)));
      assert.equal(final.forward.length, 0, `seed ${seed}`);
    }
  });

  it("F5: a held Aave scan never delays the existing live.execute call (forwarding on and off); its plans follow in their own call", async () => {
    const p = synthPlan(HEAD, 7);
    for (const flag of ["0", "1"]) {
      for (const withPlan of [false, true]) {
        const config = cycleConfig(mk(`f5-${flag}`), flag);
        let release;
        const held = new Promise((res) => (release = res));
        const calls = [];
        const done = runKeeperCycle({ config, live: recordingLive(calls), aaveV3Discovery: () => held, now: () => NOW_MS });
        await until(() => calls.length >= 1, `flag ${flag}: the existing call happens before the Aave scan resolves`);
        assert.equal(calls.length, 1);
        assert.equal(calls[0].cascadePlans, undefined);
        release({ chains: [{ chainId: 1, candidates: withPlan ? [{ borrower: LIQ, execution: readyRecord(p) }] : [] }] });
        await done;
        assert.equal(calls.length, flag === "1" && withPlan ? 2 : 1, `flag ${flag}, plan ${withPlan}`);
        if (calls.length === 2) assert.deepEqual(calls[1].cascadePlans.map((x) => x.id), [p.id]);
      }
    }
    // a rejected scan: the existing call happens, nothing else, the cycle completes
    const config = cycleConfig(mk("f5-rej"), "1");
    const calls = [];
    await runKeeperCycle({ config, live: recordingLive(calls), aaveV3Discovery: () => Promise.reject(new Error("scan exploded")), now: () => NOW_MS });
    assert.equal(calls.length, 1);
    const doc = readStatus(config);
    assert.equal("aaveV3Handoff" in doc, false);
    assert.ok(doc.aaveV3Discovery.error);
    // a hung scan: the existing call still happens (released afterwards so the test ends)
    const hungCfg = cycleConfig(mk("f5-hung"), "1");
    let free;
    const hung = new Promise((res) => (free = res));
    const hc = [];
    const hd = runKeeperCycle({ config: hungCfg, live: recordingLive(hc), aaveV3Discovery: () => hung, now: () => NOW_MS });
    await until(() => hc.length >= 1, "hung scan: the existing call");
    for (let i = 0; i < 50; i++) await new Promise((res) => setImmediate(res));
    assert.equal(hc.length, 1);
    free({ chains: [] });
    await hd;
  });
});

// #833 round 2 Phase B (Codex F1 / F2 at bd52d1e3): the planner consumes #842's shared transport classification
/**
 * A provider behind the REAL transport (makeRpc -> classifyHttpReply, #842 r6) over a stub fetch: node(st, over) answers
 * each request as a well-formed HTTP 200 JSON-RPC reply, unless craft(method, params, id) returns { status, body }.
 */
function httpNode(st, over = {}, craft = () => null) {
  const n = node(st, over);
  const reply = (status, obj) => new Response(JSON.stringify(obj), { status, headers: { "content-type": "application/json" } });
  const fetchImpl = async (_url, init) => {
    const req = JSON.parse(init.body);
    const c = craft(req.method, req.params, req.id);
    if (c) return new Response(c.body, { status: c.status, headers: { "content-type": c.type ?? "application/json" } });
    try {
      return reply(200, { jsonrpc: "2.0", id: req.id, result: await n.call(req.method, req.params) });
    } catch (e) {
      if (!(e instanceof RpcAnswerError)) throw e;
      return reply(200, { jsonrpc: "2.0", id: req.id, error: { code: e.code, message: e.message, ...(e.data !== undefined ? { data: e.data } : {}) } });
    }
  };
  const rpc = makeRpc(HOSTS[2], { fetchImpl, retries: 0, rateLimitRetries: 0 });
  return Object.assign(rpc, { node: n });
}
const rpcErr = (id, code = -32603, message = "internal error") => JSON.stringify({ jsonrpc: "2.0", id, error: { code, message } });
/** The aggregate3 rows of a Multicall3 eth_call ([target, selector] lower-case), else null. */
function mc3Rows(method, params) {
  if (method !== "eth_call" || String(params?.[0]?.to).toLowerCase() !== MULTICALL3_ADDRESS.toLowerCase()) return null;
  const [calls] = abiDecode(FN_AGGREGATE3.inTypes, `0x${params[0].data.slice(10)}`);
  return calls.map(([t, , cd]) => [String(t).toLowerCase(), cd.slice(0, 10).toLowerCase()]);
}

describe("W69 Aave v3 execution: round 2 Phase B (Codex F1 / F2: one classification, the shared transport's)", () => {
  it("F1: a matching-id -32603 on the gas estimate is an ANSWER at HTTP 200, 400, 429 and 503 (the third provider confirms the pin) -> GAS_ESTIMATE_MISMATCH", async () => {
    for (const status of [200, 400, 429, 503]) {
      const st = chain();
      const third = httpNode(st, {}, (m, _p, id) => (m === "eth_estimateGas" ? { status, body: rpcErr(id) } : null));
      const { r } = await run(st, [node(st), node(st), third]);
      assert.equal(r.status, "GAS_ESTIMATE_MISMATCH", `HTTP ${status}`);
      assert.deepEqual(r.detail, { answers: 3, nonQuantity: 1, rpcErrorCode: -32603 }, `HTTP ${status}`);
      noPlan(r);
    }
  });
  it("F1: the same answer from a provider that then FAILS its pin confirmation is absent -> SIMULATED_READY on the other two", async () => {
    const st = chain();
    const third = httpNode(st, { loseBlockAfterSim: true }, (m, _p, id) => (m === "eth_estimateGas" ? { status: 400, body: rpcErr(id) } : null));
    const { r } = await run(st, [node(st), node(st), third]);
    assert.deepEqual([r.status, r.gasEstimates], [READY, 2]);
  });
  it("F1: no-answer bodies follow the transport exactly — plain text at 400 / 503 and non-JSON at 200 are absent; another id, `{}` or no result at 200 are MALFORMED answers (fail closed)", async () => {
    const id0 = 7;
    // the shared transport's documented classification, asserted explicitly (classifyHttpReply, #842 r6 rule (c))
    const t = (status, body) => {
      const v = classifyHttpReply({ status, bodyBytes: body, expectedId: id0 });
      return v.kind === "NO_ANSWER" ? `NO_ANSWER:${v.reason}` : v.kind;
    };
    assert.equal(t(400, "Bad Request"), "NO_ANSWER:HTTP_400");
    assert.equal(t(503, "<html>upstream down</html>"), "NO_ANSWER:HTTP_503");
    assert.equal(t(200, "<html>oops</html>"), "NO_ANSWER:NETWORK");
    assert.equal(t(200, JSON.stringify({ jsonrpc: "2.0", id: id0 + 999, result: "0xdbba0" })), "MALFORMED");
    assert.equal(t(200, "{}"), "MALFORMED");
    assert.equal(t(200, JSON.stringify({ jsonrpc: "2.0", id: id0 })), "MALFORMED");
    assert.equal(t(400, rpcErr(id0)), "RPC_ERROR");
    assert.equal(t(429, rpcErr(id0, -32005, "rate limit exceeded")), "NO_ANSWER:HTTP_429", "a closed-list refusal off 2xx");
    // the planner: absent -> the other two decide; MALFORMED -> an answer that refuses (through the failover layer's
    // RPC_ALL_ENDPOINTS_FAILED, whose cause is read, never hidden)
    const cases = [
      [{ status: 400, body: "Bad Request", type: "text/plain" }, READY],
      [{ status: 503, body: "<html>upstream down</html>", type: "text/html" }, READY],
      [{ status: 200, body: "<html>oops</html>", type: "text/html" }, READY],
      [(id) => ({ status: 200, body: JSON.stringify({ jsonrpc: "2.0", id: id + 999, result: "0xdbba0" }) }), "GAS_ESTIMATE_MISMATCH"],
      [{ status: 200, body: "{}" }, "GAS_ESTIMATE_MISMATCH"],
      [(id) => ({ status: 200, body: JSON.stringify({ jsonrpc: "2.0", id }) }), "GAS_ESTIMATE_MISMATCH"],
      [(id) => ({ status: 429, body: rpcErr(id, -32005, "rate limit exceeded") }), READY],
    ];
    for (const [c, want] of cases) {
      const st = chain();
      const third = httpNode(st, {}, (m, _p, id) => (m === "eth_estimateGas" ? (typeof c === "function" ? c(id) : c) : null));
      const { r } = await run(st, [node(st), node(st), third]);
      const label = typeof c === "function" ? String(c(1).body).slice(0, 60) : `${c.status} ${c.body}`;
      assert.equal(r.status, want, label);
      if (want === READY) assert.equal(r.gasEstimates, 2, label);
    }
  });
  it("F1: the simulation too — a matching-id error answer at HTTP 400 / 503 on the third provider's probe -> SIM_PROVIDER_DISAGREEMENT; plain-text 503 is absent", async () => {
    for (const [status, body, want] of [[400, null, "SIM_PROVIDER_DISAGREEMENT"], [503, null, "SIM_PROVIDER_DISAGREEMENT"], [503, "<html>down</html>", READY]]) {
      const st = chain();
      const third = httpNode(st, {}, (m, p, id) => (m === "eth_call" && String(p?.[0]?.to).toLowerCase() === EXEC ? { status, body: body ?? rpcErr(id) } : null));
      const { r } = await run(st, [node(st), node(st), third]);
      assert.equal(r.status, want, `HTTP ${status}`);
    }
  });
  it("F2: a matching-id JSON-RPC error at HTTP 200 on ONLY the QuoterV2 batch or ONLY the factory / operator wiring batch is an answer -> refused, never SIMULATED_READY", async () => {
    const quoteSel = X.FN.quote.selector.toLowerCase();
    const factorySel = X.FN.factory.selector.toLowerCase();
    const only = (pick) => (m, p, id) => {
      const rows = mc3Rows(m, p);
      return rows && rows.some(pick) ? { status: 200, body: rpcErr(id) } : null;
    };
    const cases = [
      ["quote batch", only(([t, s]) => t === V1.quoter && s === quoteSel), "QUOTE_STATE_MISMATCH"],
      ["wiring batch", only(([t, s]) => t === V1.router && s === factorySel), "WIRING_STATE_MISMATCH"],
    ];
    for (const [label, craft, want] of cases) {
      const st = chain();
      const third = httpNode(st, {}, craft);
      const { r } = await run(st, [node(st), node(st), third]);
      assert.equal(r.status, want, label);
      noPlan(r);
      assert.equal(X.EXEC_STATUS_CODES.has(want), true);
    }
    // controls: the same batches with a closed-list no-answer (rate limit at 429) are absent -> the other two decide
    for (const pick of [([t, s]) => t === V1.quoter && s === quoteSel, ([t, s]) => t === V1.router && s === factorySel]) {
      const st = chain();
      const third = httpNode(st, {}, (m, p, id) => (mc3Rows(m, p)?.some(pick) ? { status: 429, body: rpcErr(id, -32005, "rate limit exceeded") } : null));
      assert.equal((await run(st, [node(st), node(st), third])).r.status, READY);
    }
  });
});
