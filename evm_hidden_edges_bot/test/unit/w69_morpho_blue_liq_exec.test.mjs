// W69 (lane-b): Morpho Blue standard-liquidation EXECUTION PLAN. Disarmed: 0-fee Morpho flash -> Morpho.liquidate ->
// Uniswap V3 swap -> repay, quoted (QuoterV2) and simulated on >= 2 providers at the scan pin. Offline mocks only.
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { after, describe, it } from "node:test";

import * as X from "../../morpho_blue_liq_exec.mjs";
import * as R from "../../hidden_edges_runner.mjs";
import * as S from "../../morpho_blue_liq_scanner.mjs";
import { RpcAnswerError, abiDecode, abiEncode, createCircuitBreaker, toQuantity } from "../../rpc_and_safety.mjs";
import { V3_SIGNATURES, abiDecode as encDecode, encodeV3Error } from "../../../keepers_evm/executor_v3_encoder.mjs";
import {
  A, BU, BW, CID, COLA, COLB, E18, E24, HEAD, HOSTS, IRM, LLTV, MKTS, MORPHO, NOW_MS, SCALE, SENDS, SEL, WETH, cand, cfgFor, cleanupTmp, node as baseNode, rpcOver, tmpDir, twoCycles,
} from "./morpho_blue_multi_market_fixture.mjs";

after(cleanupTmp);
const SOL = fs.readFileSync(path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../../../contracts/ApexAtomicFlashExecutorV3.sol"), "utf8");
const MAXU = (1n << 256n) - 1n;
const V = X.UNIV3_VENUES[CID];
const EXEC = A(0xe0e0);
const OP = A(0x0b0b);
const QUOTE = (tokenIn, amountIn) => (tokenIn === COLA ? (amountIn * 999n) / 1000n : tokenIn === COLB ? (amountIn * 1_000n * 10n ** 6n * 999n) / (E18 * 1000n) : 0n);
const PROFIT = { [COLA]: 42_000_000_000_000_000n, [COLB]: 85_000_000n }; // what the mock executor "measures" per candidate

/** A provider that also answers the Uniswap venue, the executor's operator(), its simulation and eth_estimateGas. */
function node({ quote = (t, a, f) => (f === 500n ? QUOTE(t, a) : null), sim = (col) => PROFIT[col], gas = 800_000n, baseFee = 1n, simDown = false } = {}) {
  return baseNode({
    baseFee,
    row: (t, sel, args) => {
      if ((t === V.router || t === V.quoter) && sel === SEL(X.FN.factory)) return [true, abiEncode(["address"], [V.factory])];
      if (t === EXEC && sel === SEL(X.FN.operator)) return [true, abiEncode(["address"], [OP])];
      if (t === V.quoter && sel === SEL(X.FN.quote)) {
        const [tin, , amt, fee] = abiDecode(X.FN.quote.inTypes, args);
        const out = quote(String(tin).toLowerCase(), amt, fee);
        return out === null ? [false, "0x"] : [true, abiEncode(X.FN.quote.outTypes, [out, 0n, 1n, 90_000n])];
      }
      return null;
    },
    raw: (method, params, n) => {
      if (method === "eth_estimateGas") return toQuantity(gas);
      if (method !== "eth_call" || String(params[0].to).toLowerCase() !== EXEC) return undefined;
      n.simCalls++;
      if (simDown) throw Object.assign(new Error("connect ECONNREFUSED"), { transport: true, network: true }); // r4: a network failure (classifyProviderOutcome allow-list)
      const r = sim(String(params[0].data).toLowerCase().includes(COLA.slice(2)) ? COLA : COLB);
      throw new RpcAnswerError("execution reverted", 3, typeof r === "bigint" ? encodeV3Error("InsufficientProfit(uint256,uint256)", [r, MAXU]) : encodeV3Error(`${r}(address)`, [A(0x77)]));
    },
  });
}
const exCfg = (executor = EXEC) => cfgFor({ blueLiqExec: { executor, maxExec: 8 } });

describe("W69 Morpho Blue exec: the sealed V3 executor supports every step this plan uses", () => {
  it("sealed source: FLASH_MORPHO = 0 through executeFlashSteps, Morpho pulls exactly the flash amount, generic MODE_CALL steps; liquidate is not forbidden", () => {
    assert.match(SOL, /uint8 public constant FLASH_MORPHO = 0;/);
    assert.match(SOL, /function executeFlashSteps\(\s*uint8 flashKind, address provider, address loanToken, uint256 amount, Step\[\] calldata steps, address profitToken, uint256 minProfit/);
    assert.match(SOL, /IMorphoFlashV3\(provider\)\.flashLoan\(loanToken, amount, data\);/);
    assert.match(SOL, /function onMorphoFlashLoan\(uint256 assets, bytes calldata data\)[\s\S]{0,400}_forceApprove\(token, msg\.sender, amount\);/);
    assert.match(SOL, /else if \(erc20In\) _forceApprove\(s\.tokenIn, s\.target, use\);/);
    assert.equal(V3_SIGNATURES.executeFlashSteps, "executeFlashSteps(uint8,address,address,uint256,(address,address,address,uint8,uint256,uint256,bytes)[],address,uint256)");
    const forbidden = [...SOL.slice(SOL.indexOf("function _isForbiddenSelector")).slice(0, 1400).matchAll(/sel == (0x[0-9a-f]{8})/g)].map((m) => m[1]);
    assert.equal(forbidden.length, 10);
    assert.ok(!forbidden.includes("0xd8eabcb8"));
  });
  it("calldata: Morpho 0-fee flash of the loan token -> liquidate(params, borrower, exact sizing, empty data) -> SwapRouter02 (patch 132, pays the executor)", () => {
    const { binding } = X.buildMorphoBlueLiquidationCall({
      executor: EXEC, morpho: MORPHO, router: V.router, params: { loanToken: WETH, collateralToken: COLA, oracle: A(0x42), irm: IRM, lltv: LLTV },
      borrower: BW, liquidateArgs: { seizedAssets: 0n, repaidShares: 7n }, flashAmount: 1_000n, feeTier: 500n,
    });
    const [kind, provider, loan, amount, steps, profitToken, minProfit] = encDecode(["uint8", "address", "address", "uint256", "(address,address,address,uint8,uint256,uint256,bytes)[]", "address", "uint256"], `0x${binding.data.slice(10)}`);
    const lc = (v) => (typeof v === "string" ? v.toLowerCase() : v);
    assert.deepEqual([kind, provider, loan, amount, profitToken, minProfit].map(lc), [0n, MORPHO, WETH, 1_000n, WETH, 1n]);
    assert.equal(steps.length, 2);
    const [t0, in0, out0, mode0, amt0, patch0, cd0] = steps[0];
    assert.deepEqual([t0, in0, out0, mode0, amt0, patch0].map(lc), [MORPHO, WETH, COLA, 0n, 1_000n, 0n]);
    assert.equal(cd0.slice(0, 10), "0xd8eabcb8");
    const [mp, who, seized, shares, cbData] = encDecode(["(address,address,address,address,uint256)", "address", "uint256", "uint256", "bytes"], `0x${cd0.slice(10)}`);
    assert.deepEqual([mp.map(lc), lc(who), seized, shares, cbData], [[WETH, COLA, A(0x42), IRM, LLTV], BW, 0n, 7n, "0x"]);
    const [t1, in1, out1, , , patch1, cd1] = steps[1];
    assert.deepEqual([t1, in1, out1, patch1].map(lc), [V.router, COLA, WETH, 132n]);
    assert.ok(cd1.toLowerCase().includes(EXEC.slice(2)), "the swap pays the executor");
  });
  it("refuses an unsupported chain, an unset executor (quote recorded, 0 simulations) and a bad executor env", async () => {
    const cands = [{ marketId: MKTS[1].id, borrower: BW, loanToken: WETH, collateralToken: COLA, plan: { status: "SIZED", seizedAssets: 1n, repaidAssets: 1n, liquidateArgs: { seizedAssets: 0n, repaidShares: 1n } } }];
    await X.planMorphoBlueExecutions({ q: { callMany: async () => [] }, chainId: 42161, morpho: MORPHO, candidates: cands, sizing: {}, toWeiFor: () => () => null });
    assert.equal(cands[0].execution.status, "CHAIN_UNSUPPORTED");
    const nodes = [node(), node()];
    const { second } = await twoCycles(nodes, exCfg(null));
    const c = cand(second, BW);
    assert.equal(c.execution.status, "EXECUTOR_NOT_CONFIGURED");
    assert.equal(c.execution.plan.quote.feeTier, 500n);
    assert.equal(nodes[0].simCalls + nodes[1].simCalls, 0);
    assert.throws(() => X.morphoBlueExecutorFromEnv({ HIDDEN_EDGES_EXECUTOR_V3_ADDRESS_8453: "0x1234" }, 8453), /not a valid non-zero address/);
    assert.equal(X.morphoBlueExecutorFromEnv({ APEX_EXECUTOR_V3_ADDRESS_8453: EXEC }, 8453), EXEC);
  });
});

describe("W69 Morpho Blue exec: quote -> 2-provider simulation -> price", () => {
  it("SIMULATED_READY: flash = repaid + 10 bp + 1, the agreed simulated profit, gas +20 %, the sizer's bid rule, livePlan non-enumerable", async () => {
    const { second } = await twoCycles([node(), node(), node()], exCfg());
    const c = cand(second, BW);
    const e = c.execution;
    assert.equal(e.status, "SIMULATED_READY", JSON.stringify(e.error ?? ""));
    assert.equal(e.plan.flash.amount, X.flashAmountFor(c.plan.repaidAssets));
    assert.equal(X.flashAmountFor(10_000n), 10_011n);
    assert.deepEqual(e.plan.liquidateArgs, c.plan.liquidateArgs);
    assert.equal(e.plan.quote.amountIn, c.plan.seizedAssets);
    assert.equal(e.simulatedProfit, PROFIT[COLA]);
    assert.equal(e.profitWei, PROFIT[COLA]); // WETH loan: 1:1 wei
    assert.equal(e.gasUnits, 960_000n);
    assert.equal(e.netProfitWei, PROFIT[COLA] - 960_000n);
    assert.equal(e.netAfterBidWei, e.netProfitWei - e.priorityBidWei);
    assert.ok(e.priorityBidWei > 0n);
    assert.equal(Object.keys(e).includes("livePlan"), false);
    assert.deepEqual([e.livePlan.to, e.livePlan.expectedProfitWei, e.livePlan.pricedAtBlock, e.livePlan.source], [EXEC, PROFIT[COLA], HEAD, "morpho_blue_liq"]);
    // a USDC loan converts through the pinned oracles: 85 USDC at 3,000 USDC / WETH
    assert.equal(cand(second, BU).execution.profitWei, (85_000_000n * SCALE) / (3_000n * E24));
  });
  it("QUOTE_SHORTFALL and NO_SWAP_ROUTE simulate nothing", async () => {
    const short = [node({ quote: (t, a) => QUOTE(t, a) / 2n }), node({ quote: (t, a) => QUOTE(t, a) / 2n })];
    assert.equal(cand((await twoCycles(short, exCfg())).second, BW).execution.status, "QUOTE_SHORTFALL");
    const none = [node({ quote: () => null }), node({ quote: () => null })];
    assert.equal(cand((await twoCycles(none, exCfg())).second, BW).execution.status, "NO_SWAP_ROUTE");
    assert.equal([...short, ...none].reduce((a, n) => a + n.simCalls, 0), 0);
  });
  it("provider disagreement on the simulation refuses; one provider down is SIM_QUORUM_UNMET, never agreement", async () => {
    const r1 = await twoCycles([node(), node({ sim: (col) => PROFIT[col] + 1n })], exCfg());
    assert.equal(cand(r1.second, BW).execution.status, "SIM_PROVIDER_DISAGREEMENT");
    const r2 = await twoCycles([node(), node({ sim: () => "TargetNotAllowed" })], exCfg());
    assert.equal(cand(r2.second, BW).execution.status, "SIM_PROVIDER_DISAGREEMENT");
    const r3 = await twoCycles([node(), node({ simDown: true })], exCfg());
    assert.equal(cand(r3.second, BW).execution.status, "SIM_QUORUM_UNMET");
  });
  it("an agreed revert is SIM_REVERTED naming the executor error; no livePlan", async () => {
    const { second } = await twoCycles([node({ sim: () => "TargetNotAllowed" }), node({ sim: () => "TargetNotAllowed" })], exCfg());
    const e = cand(second, BW).execution;
    assert.equal(e.status, "SIM_REVERTED");
    assert.match(e.error, /TargetNotAllowed/);
    assert.equal(e.livePlan, undefined);
  });
  it("gas x base fee above the simulated profit is GAS_EXCEEDS_PROFIT (no livePlan)", async () => {
    const fee = 10n ** 12n; // 960k gas x 1e12 = 0.96 ETH > 0.042 WETH
    const { second } = await twoCycles([node({ baseFee: fee }), node({ baseFee: fee })], exCfg());
    const e = cand(second, BW).execution;
    assert.equal(e.status, "GAS_EXCEEDS_PROFIT");
    assert.equal(e.gasCostWei, 960_000n * fee);
    assert.equal(e.livePlan, undefined);
  });
  it("an unpriced loan token has no wei value (PROFIT_UNPRICED, never a guess)", () => {
    const st = S.createMorphoBlueLiqState();
    assert.equal(S.toWeiOf(st, CID, COLA)(5n), null);
    assert.equal(S.toWeiOf(st, CID, WETH)(5n), 5n);
  });
});

describe("W69 Morpho Blue exec in the runner: flags at 0 => no sends; armed forwarding is executor-bound", () => {
  const envFor = (stateDir) => ({
    HIDDEN_EDGES_STATE_DIR: stateDir, HIDDEN_EDGES_LIVE_ARMED: "0", FIREPIT_ENABLED: "0", EULER_ENABLED: "0", MORPHO_CHAIN_ID: String(CID), MORPHO_BLOCK_TIME_MS: "2000",
    MORPHO_RPC_URLS: HOSTS.join(","), HIDDEN_EDGES_MORPHO_INDEX_PATH: path.join(stateDir, "morpho_index.json"), HIDDEN_EDGES_EXECUTOR_V3_ADDRESS_8453: EXEC,
  });
  it("disarmed: the plan lands in keeper_status.json with a calldata hash only (no calldata, no livePlan), nothing reaches a send / sign method", async () => {
    SENDS.length = 0;
    const stateDir = tmpDir();
    const cfg = R.buildConfig(envFor(stateDir), { stateDir });
    assert.equal(cfg.morpho.blueLiqExec.executor, EXEC);
    const breaker = createCircuitBreaker({ stateDir, ...cfg.breaker, now: () => NOW_MS });
    const rpc = rpcOver([node(), node(), node()]);
    // r3: the continuous loop never waits for the Blue-liq scan; a one-shot run (--once) waits, bounded: that path here
    const ctx = { cfg, now: () => NOW_MS, sample: false, breaker, rpcFor: () => rpc, lastAlerts: new Map(), say: () => {}, morphoState: {}, blueLiqWaitMs: 5000 };
    await R.runCycle({ ...ctx, cycle: 1 });
    const doc = await R.runCycle({ ...ctx, cycle: 2 });
    assert.equal(doc.armed, false);
    const onDisk = JSON.parse(fs.readFileSync(path.join(stateDir, "keeper_status.json"), "utf8"));
    const e = onDisk.scanners.morpho_blue_liq.candidates[0].execution;
    assert.equal(e.status, "SIMULATED_READY");
    assert.equal(e.plan.flash.kind, "FLASH_MORPHO");
    assert.equal(e.plan.steps[0].selector, "0xd8eabcb8");
    // #842 r2 (Codex follow-up at 1f4b01e3): never the calldata itself, only its keccak256 and size
    assert.equal(e.plan.calldata, undefined);
    assert.match(e.plan.calldataKeccak, /^0x[0-9a-f]{64}$/);
    assert.equal(e.livePlan, undefined);
    assert.equal(doc.liveExecution ?? null, null);
    assert.deepEqual(SENDS, []);
  });
  it("armed: live.execute gets the scan; only plans bound to the armed chain's executor are forwarded", async () => {
    const stateDir = tmpDir();
    const cfg = R.buildConfig(envFor(stateDir), { stateDir });
    const breaker = createCircuitBreaker({ stateDir, ...cfg.breaker, now: () => NOW_MS });
    const rpc = rpcOver([node(), node()]);
    const seen = [];
    const live = { chains: [], execute: async (x) => (seen.push(x), { planned: 0, broadcast: 0, results: [] }), statusFields: () => ({}) };
    const ctx = { cfg, now: () => NOW_MS, sample: false, breaker, rpcFor: () => rpc, lastAlerts: new Map(), say: () => {}, morphoState: {}, live, blueLiqWaitMs: 5000 };
    await R.runCycle({ ...ctx, cycle: 1 });
    await R.runCycle({ ...ctx, cycle: 2 });
    // r2: the main call never carries (or waits for) the Blue-liq scan; its plans follow in a Blue-liq-only call
    assert.ok(seen.filter((x) => !x.blueLiqOnly).every((x) => x.blueLiq === null));
    assert.equal(seen.filter((x) => !x.blueLiqOnly).length, 2);
    const blueCalls = seen.filter((x) => x.blueLiqOnly);
    assert.equal(blueCalls.length, 1);
    assert.equal(seen.indexOf(blueCalls[0]), 2); // cycle 2: main call first, then the Blue-liq call
    const scan = blueCalls[0].blueLiq;
    assert.equal(scan.scanner, "morpho_blue_liq");
    assert.deepEqual(X.morphoBlueLiqLivePlans(scan, new Map([[CID, EXEC]])).plans.map((p) => p.source), ["morpho_blue_liq", "morpho_blue_liq"]);
    assert.match(X.morphoBlueLiqLivePlans(scan, new Map([[CID, A(0xbad)]])).skipped[0].reason, /^EXECUTOR_MISMATCH/);
    assert.match(X.morphoBlueLiqLivePlans(scan, new Map()).skipped[0].reason, /^EXECUTOR_NOT_ARMED/);
  });
  // r2 P1 (Codex at c107c764): a hung Blue-liq scan never delays the main live.execute; r3 P1 (Codex at 58b46eea): nor
  // the cycle itself (main's scheduler awaits runCycle). Its plans go to the signer from the first cycle that sees the
  // result settled (here the next one, as a late result), never by waiting.
  it("armed stub: cycle 2 returns while its Blue-liq read is held (main call made, no Blue call); cycle 3 forwards the settled result", async () => {
    const stateDir = tmpDir();
    const cfg = R.buildConfig(envFor(stateDir), { stateDir });
    const breaker = createCircuitBreaker({ stateDir, ...cfg.breaker, now: () => NOW_MS });
    const rpc = rpcOver([node(), node()]);
    let release;
    let hold = false;
    const held = new Promise((r) => { release = r; });
    const blue = { ...rpc, providers: rpc.providers.map((p) => ({ ...p, async call(method, params) {
      if (hold && method === "eth_getBlockByNumber") await held;
      return p.call(method, params);
    } })) };
    const seen = [];
    const live = { chains: [], execute: async (x) => (seen.push(x), { planned: 0, broadcast: 0, results: [] }), statusFields: () => ({}) };
    const ctx = { cfg, now: () => NOW_MS, sample: false, breaker, rpcFor: (name) => (name === "morpho_blue_liq" ? blue : rpc), lastAlerts: new Map(), say: () => {}, morphoState: {}, live };
    await R.runCycle({ ...ctx, cycle: 1, blueLiqWaitMs: 5000 }); // market found; its borrowers are indexed next cycle
    hold = true;
    const safety = setTimeout(() => release(), 3000);
    const t = performance.now();
    const second = await R.runCycle({ ...ctx, cycle: 2 });
    const tookMs = performance.now() - t;
    const mainCallsWhileHeld = seen.filter((x) => !x.blueLiqOnly).length;
    const blueCallsWhileHeld = seen.filter((x) => x.blueLiqOnly).length;
    release();
    clearTimeout(safety);
    assert.ok(tookMs < 1000, `cycle 2 waited ${Math.round(tookMs)} ms on the held Blue-liq scan`);
    assert.equal(mainCallsWhileHeld, 2, "cycle 2's main live.execute must not wait for the held Blue-liq scan");
    assert.equal(blueCallsWhileHeld, 0);
    assert.equal(second.scanners.morpho_blue_liq.status, "PENDING");
    await new Promise((r) => setTimeout(r, 100)); // cycle 2's scan settles after its document was written
    const third = await R.runCycle({ ...ctx, cycle: 3 });
    const blueCalls = seen.filter((x) => x.blueLiqOnly);
    assert.equal(blueCalls.length, 1);
    assert.ok(blueCalls[0].blueLiq.candidates.length > 0);
    assert.ok(third.scanners.morpho_blue_liq.candidates.length > 0);
  });
  // #834 r5 restacked: the Blue FIFO is acked only after keeper_status.json is on disk, so a failed status write
  // re-reports a result next cycle. Reporting is retried; execution never is: its plans reach the signer exactly once.
  it("r5: cycle 2 executes its own plans, then its status rename fails (EBUSY); cycle 3 re-reports scan 2 (late) on disk but makes no second Blue call", async () => {
    const stateDir = tmpDir();
    const cfg = R.buildConfig(envFor(stateDir), { stateDir });
    const breaker = createCircuitBreaker({ stateDir, ...cfg.breaker, now: () => NOW_MS });
    const rpc = rpcOver([node(), node()]);
    let release;
    let hold = false;
    const held = new Promise((r) => { release = r; });
    const blue = { ...rpc, providers: rpc.providers.map((p) => ({ ...p, async call(method, params) {
      if (hold && method === "eth_getBlockByNumber") await held;
      return p.call(method, params);
    } })) };
    const seen = [];
    const live = { chains: [], execute: async (x) => (seen.push(x), { planned: 0, broadcast: 0, results: [] }), statusFields: () => ({}) };
    const ctx = { cfg, now: () => NOW_MS, sample: false, breaker, rpcFor: (name) => (name === "morpho_blue_liq" ? blue : rpc), lastAlerts: new Map(), say: () => {}, morphoState: {}, live };
    await R.runCycle({ ...ctx, cycle: 1, blueLiqWaitMs: 5000 }); // market found; its borrowers are indexed next cycle
    const real = fs.renameSync;
    let failNext = true;
    fs.renameSync = function renameSync(from, to) {
      if (failNext && String(to).endsWith("keeper_status.json")) {
        failNext = false;
        throw Object.assign(new Error("EBUSY: resource busy or locked, rename (injected)"), { code: "EBUSY" });
      }
      return real.call(fs, from, to);
    };
    let third;
    const safety = setTimeout(() => release(), 3000);
    try {
      await assert.rejects(R.runCycle({ ...ctx, cycle: 2, blueLiqWaitMs: 5000 }), /EBUSY/);
      const afterTwo = seen.filter((x) => x.blueLiqOnly);
      assert.equal(afterTwo.length, 1, "cycle 2's own plans went to the signer before its status write failed");
      assert.ok(afterTwo[0].blueLiq.candidates.some((c) => c?.execution?.livePlan));
      hold = true; // cycle 3's own scan stays in flight: the only settled result is scan 2's
      third = await R.runCycle({ ...ctx, cycle: 3 });
    } finally {
      fs.renameSync = real;
      release();
      clearTimeout(safety);
    }
    assert.equal(seen.filter((x) => x.blueLiqOnly).length, 1, "scan 2's plans are not executed a second time");
    const onDisk = JSON.parse(fs.readFileSync(path.join(stateDir, "keeper_status.json"), "utf8"));
    assert.equal(onDisk.cycle, 3);
    const b = onDisk.scanners.morpho_blue_liq;
    assert.equal(b.late, true, "scan 2 still reaches disk, late");
    assert.equal(b.scanCycle, 2);
    assert.ok(b.candidates.length > 0);
    assert.equal(third.scanners.morpho_blue_liq.scanCycle, 2);
  });
});
