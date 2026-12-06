// W68 HyperLend sub-second single-block liquidation fast lane (v3_fast_keeper.mjs): the zero-wait fast lane (one slot
// per scan, the arb SKIP_OUTRANKED), the bypass-floor threshold, --liq-only, every liquidatable borrower verified in ONE
// micro-batched JSON-RPC POST under the 90% small-block gas cap, the small-block send deadline (fail closed: nothing
// signed, sent or charged), the pre-warmed near-underwater template cache, and strict config validation.
// Simulated chain and fake transports only: nothing leaves the process; every keeper here is DISARMED (sends are mocked).
import { describe, test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { performance } from "node:perf_hooks";
import { ethers } from "ethers";
import { executorArtifact } from "../helpers.mjs";
import { loadConfig, virtualExecutorOverrides } from "../../keeper_engine.mjs";
import { TOKENS, IFACE, MORPHO_BLUE, MULTICALL3, loadArtifact } from "../../hyperevm_common.mjs";
import {
  loadV3Config, effectiveArmedEnv, createFastKeeper, gasContextV3, positionFingerprint, fingerprintMatches, PREWARM_MAX_ENTRIES,
} from "../../v3/v3_fast_keeper.mjs";
import { createHeadTracker, headFromBlock, makeFastRpc } from "../../v3/v3_fast_rpc.mjs";
import { Q96, twoHopProfit } from "../../v3/v3_local_sizer.mjs";

const ART = loadArtifact() || executorArtifact();
const EXEC_IFACE = new ethers.Interface(ART.abi);
const MC3 = new ethers.Interface([
  "function aggregate3((address target,bool allowFailure,bytes callData)[] calls) payable returns ((bool success,bytes returnData)[] returnData)",
]);
const tmp = (tag) => fs.mkdtempSync(path.join(os.tmpdir(), `apex-w68-${tag}-`));
const hex = (n) => ethers.toQuantity(n);
const lc = (a) => String(a).toLowerCase();
const W = lc(TOKENS.WHYPE.address);
const USDC = lc(TOKENS.USDC.address);
const USDT = lc(TOKENS.USDT0.address);
const quiet = () => {};
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const WAD = 10n ** 18n;
const hfWad = (x) => BigInt(Math.round(x * 1e6)) * 10n ** 12n;
const benchEnv = (extra = {}) => ({ APEX_MORPHO_SCAN: "0", APEX_WOOFI_SCAN: "0", APEX_MAX_DAILY_GAS_HYPE: "5", ...extra });

// ---------------------------------------------------------------------------------------------------------------
// A simulated HyperEVM (the v3_fast_keeper suite's chain) plus executeAaveLiquidation pricing per borrower.
// ---------------------------------------------------------------------------------------------------------------
function mkPool(label, byte, t0, t1, d0, d1, priceHuman, depthUsd, feePpm) {
  const priceRaw = (priceHuman * 10 ** d1) / 10 ** d0;
  const sqrtPriceX96 = BigInt(Math.floor(Math.sqrt(priceRaw) * 2 ** 96));
  const liquidity = (BigInt(Math.floor(depthUsd * 10 ** d1)) * Q96) / sqrtPriceX96;
  return {
    label, address: ethers.getAddress(`0x${byte.repeat(20)}`), dex: "projectx", token0: t0, token1: t1, decimals0: d0, decimals1: d1, feePpm,
    isAlgebra: false, callback: "uniswapV3SwapCallback", ok: true, reasons: [], sqrtPriceX96, liquidity,
  };
}

function makeChain({ gapBp = 60 } = {}) {
  const pools = [
    mkPool("lo_WHYPE_USDC", "a1", W, USDC, 18, 6, 40, 2_000_000, 500),
    mkPool("hi_WHYPE_USDC", "a2", W, USDC, 18, 6, 40 * (1 + gapBp / 10_000), 2_000_000, 500),
    mkPool("w_WHYPE_USDT0", "a3", W, USDT, 18, 6, 40, 2_000_000, 500),
    mkPool("p_USDC_USDT0", "a4", USDC, USDT, 6, 6, 1, 1_000_000, 100),
  ];
  const byAddr = new Map(pools.map((p) => [lc(p.address), p]));
  const chain = {
    pools, byAddr, number: 52_000_000, baseFee: 100_000_000n, methods: [],
    liqProfitBps: 500n,                   // an Aave liquidation nets 5% of debtToCover
    liqGas: new Map(),                    // borrower -> eth_estimateGas answer (default 350k)
    block() {
      return { number: hex(this.number), timestamp: hex(Math.floor(Date.now() / 1000)), baseFeePerGas: hex(this.baseFee), gasLimit: hex(2_000_000), hash: ethers.keccak256(ethers.toUtf8Bytes(`b${this.number}`)) };
    },
  };
  const sub = (target, callData) => {
    const sel = callData.slice(0, 10);
    const p = byAddr.get(lc(target));
    if (p && sel === IFACE.pool.getFunction("slot0").selector) return [true, IFACE.pool.encodeFunctionResult("slot0", [p.sqrtPriceX96, 0, 0, 0, 0, 0, true])];
    if (p && sel === IFACE.pool.getFunction("liquidity").selector) return [true, IFACE.pool.encodeFunctionResult("liquidity", [p.liquidity])];
    return [false, "0x"];
  };
  const revert = (name, args) => ({ error: { code: 3, message: "execution reverted", data: EXEC_IFACE.encodeErrorResult(name, args) } });
  const execOutcome = (data) => {
    let tx;
    try {
      tx = EXEC_IFACE.parseTransaction({ data });
    } catch {
      return { r: revert("Unauthorized", []) };
    }
    let profit = null;
    let minProfit = 0n;
    let who = null;
    if (tx.name === "executeV3FlashArb") {
      const [poolAddr, , amountOut, , , plan] = tx.args;
      minProfit = plan.minProfit;
      profit = twoHopProfit(byAddr.get(lc(poolAddr)), byAddr.get(lc(plan.steps[0].target)), amountOut);
    } else if (tx.name === "executeAaveLiquidation") {
      const plan = tx.args[0];
      minProfit = plan.minProfit;
      who = lc(plan.borrower);
      profit = (BigInt(plan.debtToCover) * chain.liqProfitBps) / 10_000n;
    } else return { r: revert("Unauthorized", []) };
    if (profit == null) return { r: revert("SwapStepFailed", [0]) };
    const shown = profit > 0n ? profit : 0n;
    if (shown < minProfit) return { r: revert("InsufficientProfit", [shown, minProfit]), who };
    return { r: { result: "0x" }, who };
  };
  chain.handle = (method, params) => {
    chain.methods.push(method);
    switch (method) {
      case "eth_chainId": return { result: "0x3e7" };
      case "eth_getBlockByNumber": return { result: chain.block() };
      case "eth_gasPrice": return { result: hex(chain.baseFee) };
      case "eth_getCode": return { result: lc(params[0]) === lc(MULTICALL3) ? "0x6080604052" : "0x" };
      case "eth_call": {
        const tx = params[0];
        if (lc(tx.to) === lc(MULTICALL3)) {
          const [calls] = MC3.decodeFunctionData("aggregate3", tx.data);
          return { result: MC3.encodeFunctionResult("aggregate3", [calls.map(([t, , d]) => sub(t, d))]) };
        }
        return execOutcome(tx.data).r;
      }
      case "eth_estimateGas": {
        const o = execOutcome(params[0].data);
        return o.r.error ? o.r : { result: hex(chain.liqGas.get(o.who) ?? 350_000) };
      }
      default: return { error: { code: -32601, message: "method not found" } };
    }
  };
  return chain;
}

/** POSTs answered in waves (every POST issued before the event loop turns is one wave); counts POSTs and requests. */
function waveTransport(chain) {
  const stats = { waves: 0, posts: 0, requests: 0, methods: [], sizes: [] };
  let pending = [];
  let scheduled = false;
  const flush = () => {
    scheduled = false;
    const q = pending;
    pending = [];
    if (q.length) stats.waves += 1;
    for (const r of q) r();
  };
  const fetchImpl = async (url, init) => {
    stats.posts += 1;
    const body = JSON.parse(init.body);
    const reqs = Array.isArray(body) ? body : [body];
    stats.requests += reqs.length;
    stats.sizes.push(reqs.length);
    for (const r of reqs) stats.methods.push(r.method);
    await new Promise((resolve) => {
      pending.push(resolve);
      if (!scheduled) {
        scheduled = true;
        setImmediate(flush);
      }
    });
    const out = reqs.map((r) => ({ jsonrpc: "2.0", id: r.id, ...chain.handle(r.method, r.params) }));
    return { status: 200, ok: true, text: async () => JSON.stringify(Array.isArray(body) ? out : out[0]) };
  };
  return { fetchImpl, stats, reset() { Object.assign(stats, { waves: 0, posts: 0, requests: 0, methods: [], sizes: [] }); } };
}

function prime(st, chain) {
  st.pools = chain.pools.map((p) => ({ ...p }));
  for (const p of st.pools) {
    st.decimals.set(p.token0, p.decimals0);
    st.decimals.set(p.token1, p.decimals1);
  }
  const v = virtualExecutorOverrides(ART, [ethers.getAddress(MORPHO_BLUE), ...chain.pools.map((p) => p.address)]);
  st.exec = { ...v, virtual: true };
  st.hyperlend = { ok: false, reason: "simulated chain: HyperLend off", checkedAt: Date.now() };
  st.woofi = { ok: false, disabled: true, reason: "simulated chain: WOOFi off", checkedAt: Date.now() };
  st.lastIndexAt = Date.now();
  st.tokenOracleAt = Date.now();
}

/** A HyperLend health row: collateralBase follows from HF, debt and the weighted liquidation threshold. */
function healthRow(user, hf, debtUsd = 1_500, lt = 0.8) {
  const debtBase = BigInt(Math.round(debtUsd * 1e8));
  const healthFactor = hfWad(hf);
  const collateralBase = BigInt(Math.round((hf * debtUsd * 1e8) / lt));
  return { user, healthFactor, debtBase, collateralBase };
}

/** The sealed planLiquidation's call shape (50% close factor above HF 0.95), two routes. */
const planCalls = (user, debtUsd = 1_500) => ["r0", "r1"].map((r) => ({
  label: `50.0%@hyperlend/${r}`, fn: "executeAaveLiquidation", profitToken: USDC,
  args: [{ flashKind: 1, flashLender: ethers.getAddress(`0x${"cc".repeat(20)}`), aavePool: ethers.getAddress(`0x${"dd".repeat(20)}`), collateralAsset: W, debtAsset: USDC,
    borrower: user, debtToCover: (BigInt(Math.round(debtUsd * 1e6)) * 500_000n * 999n) / 1_000_000_000n, minProfit: 1n, swapBackSteps: [] }],
}));

/**
 * A disarmed fast keeper over the simulated chain. Sends are recorded by a mocked maybeExecute (the floor it would read,
 * and WHEN it was called). opts.liqNet mocks chooseBest (the sealed per-borrower path); without it the real micro-batched
 * verification runs against the chain.
 */
function rig({ env = {}, gapBp = 60, liqNet = null, borrowers = 1, hf = 0.9, arbDelayMs = 0, tracker = createHeadTracker() } = {}) {
  const chain = makeChain({ gapBp });
  const wave = waveTransport(chain);
  const v3 = loadV3Config(env);
  const fk = createFastKeeper({
    rpc: makeFastRpc("https://bench.example", { fetchImpl: wave.fetchImpl }), headTracker: tracker, config: loadConfig(benchEnv()), v3, artifact: ART,
    mids: { value: () => ({ HYPE: 40 }) }, stateDir: tmp("rig"), extraHaltFiles: [], mirrorEnabled: false, log: quiet, poolsList: [],
  });
  prime(fk.state, chain);
  tracker.update(headFromBlock(chain.block()));
  const users = Array.from({ length: borrowers }, () => ethers.Wallet.createRandom().address);
  for (const u of users) fk.state.borrowerHealth.set(u, healthRow(u, hf));
  const r = { fk, chain, wave, users, sends: [], plans: 0, arbReads: 0, t0: null };
  // the sealed health read, mocked: every tracked borrower under HF 1 is liquidatable this scan
  fk.keeper.scanLiquidations = async () => {
    const liq = [...fk.state.borrowerHealth.values()].filter((h) => h.healthFactor < WAD);
    return { activeBorrowers: fk.state.borrowerHealth.size, liquidatable: liq.map((h) => ({ borrower: h.user, hf: Number(h.healthFactor) / 1e18, debtUsd: Number(h.debtBase) / 1e8 })), closest: null, opportunity: null, execution: null };
  };
  fk.keeper.planLiquidation = async (t) => {
    r.plans += 1;
    return { calls: planCalls(t.user, Number(t.debtBase) / 1e8), reason: null };
  };
  if (liqNet != null) {
    fk.keeper.chooseBest = async (calls) => {
      const row = { ...calls.at(-1), profitUsd: liqNet + 1, netUsd: liqNet, gasUnits: 500_000n, executable: true, notExecutable: null, bid: null, fits: true };
      return { best: row, bestExecutable: row, bestPriced: row, tried: [] };
    };
  }
  const readPoolPrices = fk.keeper.readPoolPrices;
  fk.keeper.readPoolPrices = async (...a) => {
    r.arbReads += 1;
    if (arbDelayMs) await sleep(arbDelayMs);
    return readPoolPrices(...a);
  };
  fk.keeper.maybeExecute = async (row) => {
    const floor = fk.config.minProfitUsd;
    const kind = row.fn === "executeAaveLiquidation" ? "liq" : "arb";
    r.sends.push({ kind, floor, net: row.netUsd, label: row.label, borrower: row.args?.[0]?.borrower ?? null, fits: row.fits, atMs: performance.now() - r.t0 });
    if (!(row.netUsd >= floor)) return { status: "SKIP_BELOW_MIN_PROFIT", netUsd: row.netUsd };
    return { status: "EXECUTED_PROFIT_CAPTURED", txHash: `0x${(kind === "liq" ? "ab" : "cd").repeat(32)}` };
  };
  r.scan = async () => {
    r.t0 = performance.now();
    return fk.scanOnce();
  };
  return r;
}

// ---------------------------------------------------------------------------------------------------------------
describe("W68 zero-wait HyperLend fast lane", () => {
  test("a $100 liquidation on the fast lane sends at once (< 100 ms) while the arb is still reading (300 ms); the arb is SKIP_OUTRANKED; one send", async () => {
    const r = rig({ env: { APEX_V3_LIQ_FAST_LANE: "1" }, liqNet: 100, arbDelayMs: 300 });
    const ev = await r.scan();
    assert.equal(r.sends.length, 1, "strictly one send per scan");
    assert.equal(r.sends[0].kind, "liq");
    assert.ok(r.sends[0].atMs < 100, `the liquidation did not wait on the arb (${r.sends[0].atMs.toFixed(1)} ms)`);
    assert.ok(ev.latency.scanMs >= 300, "the arb stage really took 300 ms");
    assert.equal(r.arbReads, 1);
    assert.equal(ev.arbOpportunity?.executable, true, "a verified executable arb existed and still lost the slot");
    assert.deepEqual(ev.stageExecutions.arb, { status: "SKIP_OUTRANKED", by: "liq" });
    assert.equal(ev.executionResult.status, "EXECUTED_PROFIT_CAPTURED");
    assert.equal(ev.executionResult.txHash, `0x${"ab".repeat(32)}`);
    assert.equal(ev.priority.claimedBy, "liq");
    assert.equal(ev.latency.liqFastLaneFired, true);
    assert.equal(r.sends[0].floor, loadConfig(benchEnv()).minProfitUsd, "the fast lane sends at the base floor (the arb floor was never awaited)");
    // the journaled event line carries the same single send
    const lines = fs.readFileSync(path.join(r.fk.state.stateDir ?? path.dirname(r.fk.breaker.stateFile), "v3_events.jsonl"), "utf-8").trim().split("\n");
    const logged = JSON.parse(lines.at(-1));
    assert.equal(logged.stageExecutions.arb.status, "SKIP_OUTRANKED");
    assert.equal(logged.liveBroadcast, true);
  });

  test("a $10 liquidation below APEX_V3_LIQ_BYPASS_FLOOR_USD=25 still waits for the arb and loses to it cleanly", async () => {
    const r = rig({ env: { APEX_V3_LIQ_FAST_LANE: "1", APEX_V3_LIQ_BYPASS_FLOOR_USD: "25" }, gapBp: 100, liqNet: 10, arbDelayMs: 300 });
    const ev = await r.scan();
    const arbNet = ev.priority.arbFloorUsd;
    assert.ok(arbNet > 10 && arbNet < 25, `precondition: the arb nets more than the liquidation and less than the bypass ($${arbNet})`);
    assert.deepEqual(r.sends.map((s) => s.kind), ["liq", "arb"]);
    assert.ok(r.sends[0].atMs >= 300, "the liquidation waited for the arb's verified net");
    assert.equal(r.sends[0].floor, arbNet, "checked against the arb's verified net");
    assert.equal(ev.stageExecutions.liq.status, "SKIP_BELOW_MIN_PROFIT");
    assert.equal(ev.stageExecutions.arb.status, "EXECUTED_PROFIT_CAPTURED");
    assert.equal(ev.latency.liqFastLaneFired, false);
    assert.equal(ev.priority.claimedBy, null);
  });

  test("fast lane OFF (the default): a $100 liquidation keeps the W58 cross-stage ranking and waits for the arb", async () => {
    const r = rig({ liqNet: 100, arbDelayMs: 120 });
    const ev = await r.scan();
    assert.equal(r.sends.length, 1);
    assert.ok(r.sends[0].atMs >= 120, "waited on the arb floor");
    assert.equal(r.sends[0].floor, ev.priority.arbFloorUsd);
    assert.deepEqual(ev.stageExecutions.arb, { status: "SKIP_OUTRANKED", by: "liq" });
    assert.equal(ev.latency.liqFastLaneFired, false);
  });

  test("a claimed slot bars every other stage's gate read (+Infinity) but never the claimant's, nor any bid read", async () => {
    const r = rig({ env: { APEX_V3_LIQ_FAST_LANE: "1" }, liqNet: 100 });
    const { AsyncLocalStorage } = await import("node:async_hooks");
    const { scopedConfig } = await import("../../v3/v3_fast_keeper.mjs");
    const scope = new AsyncLocalStorage();
    const cfg = scopedConfig({ minProfitUsd: 0.5, maxPrioritySpendUsd: 9 }, scope);
    const scan = { floorUsd: 3, claimedBy: "liq" };
    await scope.run({ scan }, async () => {
      assert.equal(cfg.minProfitUsd, Infinity, "Morpho / any unclaimed stage: barred");
      void cfg.maxPrioritySpendUsd;
      assert.equal(cfg.minProfitUsd, 0.5, "a bid read is never barred (bids are never cut)");
    });
    await scope.run({ scan, stage: "liq" }, async () => assert.equal(cfg.minProfitUsd, 3, "the claimant keeps its floor"));
    await scope.run({ scan: { floorUsd: null, claimedBy: null, pastDeadline: () => true }, stage: "liq" }, async () => assert.equal(cfg.minProfitUsd, Infinity, "past the deadline: barred"));
    assert.ok(r.fk);
  });
});

describe("W68 --liq-only (APEX_V3_LIQ_ONLY=1)", () => {
  test("the arbitrage stage never runs: 0 pool reads, 0 arb simulations, 0 RPC waves; the liquidation fires", async () => {
    const r = rig({ env: { APEX_V3_LIQ_ONLY: "1" }, liqNet: 3 });
    const ev = await r.scan();
    assert.equal(r.arbReads, 0, "readPoolPrices never called");
    assert.equal(r.wave.stats.posts, 0, "no RPC at all: the head came from newHeads, the liquidation plan was mocked");
    assert.equal(r.chain.methods.filter((m) => m === "eth_call").length, 0);
    assert.deepEqual(ev.pairSpreads, []);
    assert.equal(ev.arbOpportunity, null);
    assert.equal(ev.latency.sizing, null);
    assert.equal(ev.latency.liqOnly, true);
    assert.deepEqual(r.sends.map((s) => s.kind), ["liq"]);
    assert.equal(ev.executionResult.status, "EXECUTED_PROFIT_CAPTURED");
    // liq-only runs the HyperLend stage on EVERY head (APEX_LIQ_EVERY_N does not thin a dedicated sniper)
    const r2 = rig({ env: { APEX_V3_LIQ_ONLY: "1" }, liqNet: 3 });
    for (let i = 0; i < 3; i++) await r2.scan();
    assert.equal(r2.sends.length, 3);
  });

  test("liq-only with the real micro-batched verify: the whole scan is ONE network wave", async () => {
    const r = rig({ env: { APEX_V3_LIQ_ONLY: "1" }, borrowers: 2, hf: 0.97 });
    const ev = await r.scan();
    assert.equal(r.wave.stats.waves, 1, JSON.stringify(r.wave.stats.methods));
    assert.equal(r.arbReads, 0);
    assert.equal(ev.latency.liqBatched, true);
    assert.equal(r.sends.length, 1);
  });
});

describe("W68 micro-batched multi-borrower planning", () => {
  test("5 liquidatable borrowers x 4 call variants (2 routes + 2 full-close) verify in ONE JSON-RPC POST; the 90% small-block cap holds", async () => {
    const r = rig({ env: { APEX_V3_LIQ_ONLY: "1" }, borrowers: 5, hf: 0.97 });
    // the deepest borrower would win, but its liquidation needs 1.55M gas: x1.2 = 1.86M > 90% of the 2M small block
    const deep = r.users[0];
    r.fk.state.borrowerHealth.set(deep, healthRow(deep, 0.97, 1_900));
    r.chain.liqGas.set(lc(deep), 1_550_000);
    const ev = await r.scan();
    assert.equal(r.wave.stats.posts, 1, `one POST (got ${r.wave.stats.posts}: ${r.wave.stats.sizes})`);
    assert.equal(r.wave.stats.requests, 40, "5 borrowers x 4 calls x (eth_call + eth_estimateGas)");
    assert.equal(r.chain.methods.filter((m) => m === "eth_call").length, 20);
    assert.equal(r.chain.methods.filter((m) => m === "eth_estimateGas").length, 20);
    assert.equal(ev.latency.liqBatched, true);
    assert.equal(ev.latency.liqBatchCalls, 40);
    assert.equal(ev.latency.liqBatchPosts, 1);
    assert.equal(r.plans, 5);
    assert.equal(r.sends.length, 1);
    assert.notEqual(lc(r.sends[0].borrower), lc(deep), "the oversized (spill-to-big-block) liquidation is never sent");
    assert.equal(r.sends[0].fits, true);
    assert.match(r.sends[0].label, /^FULL@hyperlend\/r[01]$/, "small position (< $2,000): the full-close variant is the best net");
    const deepStatus = ev.liquidationOpportunity.considered.find((c) => lc(c.borrower) === lc(deep));
    assert.equal(deepStatus.status, "NOT_EXECUTABLE");
    // the cap itself, row by row: 1.4M est (1.68M limit) fits, 1.55M (1.86M limit) does not
    const gctx = await gasContextV3(r.fk.scanRpc, r.fk.config);
    assert.equal(gctx.blockGasLimit, 2_000_000n);
    const px = r.fk.keeper.pricer({ HYPE: 40 });
    const call = planCalls(r.users[1])[0];
    const sim = { ok: true, profit: 40_000_000n };
    assert.equal(r.fk.costRow(call, sim, { ok: true, gas: 1_400_000n }, gctx, px).fits, true);
    const over = r.fk.costRow(call, sim, { ok: true, gas: 1_550_000n }, gctx, px);
    assert.equal(over.fits, false);
    assert.equal(over.executable, false);
    assert.equal(over.notExecutable, "GAS_TOO_HIGH");
  });

  test("a test-injected chooseBest keeps the sealed per-borrower path (no micro-batch)", async () => {
    const r = rig({ env: { APEX_V3_LIQ_ONLY: "1" }, borrowers: 3, liqNet: 5 });
    const ev = await r.scan();
    assert.equal(ev.latency.liqBatched, false);
    assert.equal(ev.latency.liqBatchCalls, 0);
    assert.equal(r.wave.stats.posts, 0);
  });
});

describe("W68 sub-second small-block send deadline (HyperEVM burns the priority fee of a reverted tx)", () => {
  const headAged = (ageMs) => {
    let t = 5_000_000;
    const tracker = createHeadTracker({ now: () => t });
    return { tracker, age: () => { t += ageMs; } };
  };

  test("a newHeads header 850 ms old > APEX_V3_MAX_SEND_ELAPSED_MS=750: fail closed, 0 sends, 0 gas charged", async () => {
    for (const fast of ["1", "0"]) {
      const h = headAged(850);
      const r = rig({ env: { APEX_V3_LIQ_FAST_LANE: fast, APEX_V3_MAX_SEND_ELAPSED_MS: "750" }, liqNet: 100, tracker: h.tracker });
      h.age();
      const ev = await r.scan();
      assert.equal(ev.latency.headServed, true);
      assert.equal(r.sends.length, 0, `fast=${fast}: maybeExecute never called (nothing signed or sent)`);
      assert.equal(ev.stageExecutions.liq.status, "SKIP_BLOCK_DEADLINE_EXCEEDED");
      assert.equal(ev.stageExecutions.liq.maxSendElapsedMs, 750);
      assert.ok(ev.stageExecutions.liq.elapsedMs >= 850);
      // the arb is outranked by the liquidation's claim (fast lane) or refused by the same deadline itself
      assert.equal(ev.stageExecutions.arb.status, fast === "1" ? "SKIP_OUTRANKED" : "SKIP_BLOCK_DEADLINE_EXCEEDED");
      assert.equal(ev.liveBroadcast, false);
      assert.equal(ev.latency.deadlineSkipped, true);
      assert.ok(ev.latency.headElapsedMs >= 850);
      assert.equal(r.fk.breaker.dailyGasWei, 0n, "0 gas burned");
    }
  });

  test("a header 200 ms old <= 750: broadcasts normally, withinSubSecondBlock true", async () => {
    const h = headAged(200);
    const r = rig({ env: { APEX_V3_LIQ_FAST_LANE: "1", APEX_V3_MAX_SEND_ELAPSED_MS: "750" }, liqNet: 100, tracker: h.tracker });
    h.age();
    const ev = await r.scan();
    assert.equal(r.sends.length, 1);
    assert.equal(ev.executionResult.status, "EXECUTED_PROFIT_CAPTURED");
    assert.equal(ev.latency.deadlineSkipped, false);
    assert.ok(ev.latency.headElapsedMs >= 200 && ev.latency.headElapsedMs < 750, String(ev.latency.headElapsedMs));
    assert.equal(ev.latency.withinSubSecondBlock, true);
    assert.equal(typeof ev.latency.headReceivedAtMs, "number");
  });

  test("the default (0) is telemetry only: an 850 ms old header still sends", async () => {
    const h = headAged(850);
    const r = rig({ env: { APEX_V3_LIQ_FAST_LANE: "1" }, liqNet: 100, tracker: h.tracker });
    h.age();
    const ev = await r.scan();
    assert.equal(r.sends.length, 1);
    assert.equal(ev.latency.maxSendElapsedMs, 0);
    assert.ok(ev.latency.headElapsedMs >= 850);
  });

  test("a header from the RPC fallback (not newHeads) is never refused on age it does not know", async () => {
    const r = rig({ env: { APEX_V3_LIQ_FAST_LANE: "1", APEX_V3_MAX_SEND_ELAPSED_MS: "50" }, liqNet: 100, tracker: createHeadTracker({ maxServeMs: 200 }) });
    await sleep(250);                                                  // stale: gasContext falls back to the network
    const ev = await r.scan();
    assert.equal(ev.latency.headServed, false);
    assert.equal(ev.latency.headElapsedMs, null);
    assert.equal(r.sends.length, 1);
  });
});

describe("W68 pre-warmed near-underwater borrower templates", () => {
  test("HF 1.03 pre-warms off the scan path; at HF 0.98 the cache hits (0 planLiquidation); a debt or collateral-mix change misses fail closed", async () => {
    const r = rig({ env: { APEX_V3_LIQ_ONLY: "1" }, borrowers: 1, hf: 1.03 });
    const [u] = r.users;
    let ev = await r.scan();                                           // nothing liquidatable: the pre-warm pass is kicked, not awaited
    assert.equal(r.sends.length, 0);
    assert.equal(r.plans, 0, "the scan itself planned nothing");
    await r.fk.v3state.prewarm;
    assert.equal(r.plans, 1, "pre-warmed in the background");
    assert.equal(r.fk.liqPrewarm.cache.size, 1);
    // the next block: the collateral price fell, HF 0.98 (debt and collateral mix unchanged)
    r.fk.state.borrowerHealth.set(u, healthRow(u, 0.98));
    r.wave.reset();
    ev = await r.scan();
    assert.equal(r.plans, 1, "cache hit: planLiquidation was not called again");
    assert.equal(ev.latency.prewarmHits, 1);
    assert.equal(ev.latency.prewarmMisses, 0);
    assert.equal(r.wave.stats.posts, 1, "straight into the one verification POST");
    assert.equal(r.sends.length, 1);
    assert.equal(lc(r.sends[0].borrower), lc(u));
    assert.equal(ev.liquidationOpportunity.considered[0].prewarmed, true);
    // the borrower borrowed 10% more: the template no longer matches
    r.fk.state.borrowerHealth.set(u, healthRow(u, 0.98, 1_650));
    ev = await r.scan();
    assert.equal(ev.latency.prewarmHits, 0);
    assert.equal(ev.latency.prewarmMisses, 1);
    assert.equal(r.plans, 2, "the sealed planner ran");
    assert.equal(r.fk.liqPrewarm.cache.has(lc(u)), false, "the stale template was dropped");
    // re-warm at HF 1.03, then the collateral MIX changes (weighted LT 0.80 -> 0.75): miss
    r.fk.state.borrowerHealth.set(u, healthRow(u, 1.03));
    await r.scan();
    await r.fk.v3state.prewarm;
    assert.equal(r.plans, 3);
    r.fk.state.borrowerHealth.set(u, healthRow(u, 0.98, 1_500, 0.75));
    ev = await r.scan();
    assert.equal(ev.latency.prewarmMisses, 1);
    assert.equal(r.plans, 4);
    // re-warm, then the pool / reserve set changes (a new epoch): miss
    r.fk.state.borrowerHealth.set(u, healthRow(u, 1.03));
    await r.scan();
    await r.fk.v3state.prewarm;
    r.fk.state.reserves = [USDC, W];
    r.fk.state.borrowerHealth.set(u, healthRow(u, 0.98));
    ev = await r.scan();
    assert.equal(ev.latency.prewarmMisses, 1);
    // the close-factor tier: a template planned at HF >= 0.95 (50%) never serves HF < 0.95 (100%)
    const a = positionFingerprint(healthRow(u, 1.03));
    assert.equal(fingerprintMatches(a, positionFingerprint(healthRow(u, 0.98))), true);
    assert.equal(fingerprintMatches(a, positionFingerprint(healthRow(u, 0.94))), false);
    assert.equal(positionFingerprint({ user: u, healthFactor: WAD, debtBase: 0n, collateralBase: 1n }), null, "no debt: never fingerprinted");
    assert.equal(positionFingerprint({ user: u, healthFactor: WAD, debtBase: 5n }), null, "no collateral field: never cached");
  });

  test("bounded at 64 entries, lowest HF kept; healthy borrowers are evicted; APEX_V3_PREWARM_HF=0 disables it", async () => {
    const r = rig({ borrowers: 0 });
    const hfs = Array.from({ length: 100 }, (_, i) => 1.0 + (i * 0.0008));   // 1.0000 .. 1.0792, all <= 1.08
    const users = hfs.map(() => ethers.Wallet.createRandom().address);
    users.forEach((u, i) => r.fk.state.borrowerHealth.set(u, healthRow(u, hfs[i])));
    const far = ethers.Wallet.createRandom().address;
    r.fk.state.borrowerHealth.set(far, healthRow(far, 1.5));
    await r.fk.prewarmLiquidations();
    assert.equal(PREWARM_MAX_ENTRIES, 64);
    assert.equal(r.fk.liqPrewarm.cache.size, 64);
    assert.equal(r.plans, 64, "only the 64 closest to liquidation were planned");
    for (const u of users.slice(0, 64)) assert.ok(r.fk.liqPrewarm.cache.has(lc(u)));
    assert.equal(r.fk.liqPrewarm.cache.has(lc(far)), false, "HF 1.5 > 1.08: never pre-warmed");
    // the closest borrower recovers to HF 1.2: evicted on the next pass; nothing re-planned that still matches
    r.fk.state.borrowerHealth.set(users[0], healthRow(users[0], 1.2));
    await r.fk.prewarmLiquidations();
    assert.equal(r.fk.liqPrewarm.cache.has(lc(users[0])), false);
    assert.equal(r.fk.liqPrewarm.cache.size, 64, "the 65th closest moved in");
    assert.equal(r.plans, 65);
    const off = rig({ env: { APEX_V3_PREWARM_HF: "0" }, borrowers: 3, hf: 1.02 });
    await off.scan();
    assert.equal(await off.fk.prewarmLiquidations(), null);
    assert.equal(off.plans, 0);
    assert.equal(off.fk.liqPrewarm.cache.size, 0);
    const ev = await off.scan();
    assert.equal(ev.liquidationPrewarm, null);
  });

  test("a pre-warm pass never overlaps itself (single flight) and never runs after a scan that sent a liquidation", async () => {
    const r = rig({ borrowers: 2, hf: 1.02 });
    const p1 = r.fk.prewarmLiquidations();
    const p2 = r.fk.prewarmLiquidations();
    assert.equal(p1, p2);
    await p1;
    assert.equal(r.plans, 2);
    const s = rig({ env: { APEX_V3_LIQ_ONLY: "1" }, borrowers: 1, liqNet: 5 });
    const near = ethers.Wallet.createRandom().address;
    s.fk.state.borrowerHealth.set(near, healthRow(near, 1.02));
    s.fk.v3state.prewarm = null;
    await s.scan();
    assert.equal(s.sends.length, 1);
    assert.equal(s.fk.v3state.prewarm, null, "a liquidation was broadcast: no pre-warm pass this scan");
  });
});

describe("W68 config validation and invariants", () => {
  test("defaults: every new switch off, bypass $25, deadline 0 (telemetry), pre-warm HF 1.08 / 64; disarmed unchanged", () => {
    const c = loadV3Config({});
    assert.equal(c.liqOnly, false);
    assert.equal(c.liqOnlyMorpho, false);
    assert.equal(c.liqFastLane, false);
    assert.equal(c.liqBypassFloorUsd, 25);
    assert.equal(c.maxSendElapsedMs, 0);
    assert.equal(c.prewarmHf, 1.08);
    assert.equal(c.prewarmMax, 64);
    assert.equal(c.v3Armed, false);
    assert.equal(loadConfig(effectiveArmedEnv({})).liveArmed, false);
    assert.equal(loadConfig(effectiveArmedEnv({ APEX_V3_LIQ_FAST_LANE: "1", APEX_V3_LIQ_ONLY: "1" })).liveArmed, false, "no new switch arms anything");
    const on = loadV3Config({ APEX_V3_LIQ_ONLY: "1", APEX_V3_LIQ_FAST_LANE: "1", APEX_V3_LIQ_BYPASS_FLOOR_USD: "40", APEX_V3_MAX_SEND_ELAPSED_MS: "750", APEX_V3_PREWARM_HF: "1.2", APEX_V3_PREWARM_MAX: "16" });
    assert.deepEqual([on.liqOnly, on.liqFastLane, on.liqBypassFloorUsd, on.maxSendElapsedMs, on.prewarmHf, on.prewarmMax], [true, true, 40, 750, 1.2, 16]);
    assert.equal(loadV3Config({ APEX_V3_PREWARM_HF: "0" }).prewarmHf, 0);
    assert.equal(loadV3Config({ APEX_V3_MAX_SEND_ELAPSED_MS: "0" }).maxSendElapsedMs, 0);
    assert.equal(loadV3Config({ APEX_V3_LIQ_FAST_LANE: "0" }).liqFastLane, false);
  });

  test("an invalid value throws, names the key and never echoes the value", () => {
    const SECRET = "SECRET-0xdeadbeef";
    const bad = {
      APEX_V3_LIQ_ONLY: [SECRET, "true", "yes", "2"],
      APEX_V3_LIQ_FAST_LANE: [SECRET, "true", "on"],
      APEX_V3_LIQ_ONLY_MORPHO: [SECRET, "TRUE"],
      APEX_V3_LIQ_BYPASS_FLOOR_USD: [SECRET, "0", "0.001", "-5", "1000001", "Infinity", "NaN"],
      APEX_V3_MAX_SEND_ELAPSED_MS: [SECRET, "10", "49", "5001", "-1", "Infinity"],
      APEX_V3_PREWARM_HF: [SECRET, "0.5", "0.99", "2.01", "-1", "NaN"],
      APEX_V3_PREWARM_MAX: [SECRET, "0", "65", "1000"],
    };
    for (const [k, vals] of Object.entries(bad)) {
      for (const v of vals) {
        assert.throws(() => loadV3Config({ [k]: v }), (e) => e.message.includes(k) && !e.message.includes(SECRET) && !e.message.includes("deadbeef"), `${k}=${v}`);
      }
    }
  });

  test("the sealed v2.5 lock verifies 18/18 and the v3 seal verifier passes on this tree", async () => {
    const { verifyLaunchLock } = await import("../../verify_launch_lock.mjs");
    const r = verifyLaunchLock({});
    assert.equal(r.ok, true, r.errors.join("; "));
    assert.equal(r.checkedFiles, 18);
    const { verifyV3Seal, loadV2Verifier } = await import("../../v3/verify_v3_seal.mjs");
    const s = verifyV3Seal({ v2Verify: await loadV2Verifier() });
    assert.equal(s.ok, true, s.errors.join("; "));
  });
});
