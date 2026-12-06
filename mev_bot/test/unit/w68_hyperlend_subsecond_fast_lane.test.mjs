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
import { TOKENS, IFACE, MORPHO_BLUE, MULTICALL3, HYPERLEND, loadArtifact } from "../../hyperevm_common.mjs";
import {
  loadV3Config, effectiveArmedEnv, createFastKeeper, gasContextV3, positionFingerprint, fingerprintMatches, PREWARM_MAX_ENTRIES, gweiToWei,
} from "../../v3/v3_fast_keeper.mjs";
import { createHeadTracker, headFromBlock, makeFastRpc, createFastBroadcastProvider, createTxJournal, createNonceCache } from "../../v3/v3_fast_rpc.mjs";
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
const fakeWatch = () => ({ close() {}, on() {} });
const manualTimers = { setTimeout: () => ({ unref() {} }), clearTimeout() {}, setInterval: () => ({ unref() {} }), clearInterval() {} };
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const WAD = 10n ** 18n;
const hfWad = (x) => BigInt(Math.round(x * 1e6)) * 10n ** 12n;
const AAVE_DP = ethers.getAddress(`0x${"d1".repeat(20)}`);
const AAVE_ORACLE = ethers.getAddress(`0x${"0e".repeat(20)}`);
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
    liqProfitByDebt: new Map(),           // debt asset -> fixed simulated profit (raw), overriding liqProfitBps
    // HyperLend (Aave v3) metadata and positions for the unmocked planLiquidation / cold-start pre-warm
    aave: { reserves: [USDC, W], decimals: new Map([[USDC, 6], [W, 18]]), prices: new Map([[USDC, 100_000_000n], [W, 4_000_000_000n]]), positions: new Map(), oracleReads: 0 },
    nonce: 7, balance: 10n ** 19n, sent: [], receipts: new Map(),
    block() {
      return { number: hex(this.number), timestamp: hex(Math.floor(Date.now() / 1000)), baseFeePerGas: hex(this.baseFee), gasLimit: hex(2_000_000), hash: ethers.keccak256(ethers.toUtf8Bytes(`b${this.number}`)) };
    },
  };
  const AAVE_IFACE = new ethers.Interface([
    "function getPoolDataProvider() view returns (address)", "function getPriceOracle() view returns (address)", "function getReservesList() view returns (address[])",
    "function getUserReserveData(address asset,address user) view returns (uint256 currentATokenBalance,uint256 currentStableDebt,uint256 currentVariableDebt,uint256 principalStableDebt,uint256 scaledVariableDebt,uint256 stableBorrowRate,uint256 liquidityRate,uint40 stableRateLastUpdated,bool usageAsCollateralEnabled)",
    "function getAssetPrice(address) view returns (uint256)", "function decimals() view returns (uint8)", "function balanceOf(address) view returns (uint256)",
  ]);
  const aave = (target, callData) => {
    let f;
    try {
      f = AAVE_IFACE.parseTransaction({ data: callData });
    } catch {
      return null;
    }
    if (!f) return null;                  // ethers v6: an unknown selector parses to null
    const t = lc(target);
    const enc = (vals) => [true, AAVE_IFACE.encodeFunctionResult(f.name, vals)];
    if (f.name === "getPoolDataProvider" && t === lc(HYPERLEND.addressesProvider)) return enc([AAVE_DP]);
    if (f.name === "getPriceOracle" && t === lc(HYPERLEND.addressesProvider)) return enc([AAVE_ORACLE]);
    if (f.name === "getReservesList" && t === lc(HYPERLEND.pool)) return enc([chain.aave.reserves.map((a) => ethers.getAddress(a))]);
    if (f.name === "decimals" && chain.aave.decimals.has(t)) return enc([chain.aave.decimals.get(t)]);
    if (f.name === "balanceOf") return enc([0n]);
    if (f.name === "getAssetPrice" && t === lc(AAVE_ORACLE)) {
      chain.aave.oracleReads += 1;
      const p = chain.aave.prices.get(lc(f.args[0]));
      return p == null ? [false, "0x"] : enc([p]);
    }
    if (f.name === "getUserReserveData" && t === lc(AAVE_DP)) {
      const pos = chain.aave.positions.get(`${lc(f.args[1])}|${lc(f.args[0])}`) || { col: 0n, debt: 0n };
      return enc([pos.col, 0n, pos.debt, 0n, pos.debt, 0n, 0n, 0, pos.col > 0n]);
    }
    return null;
  };
  const sub = (target, callData) => {
    const sel = callData.slice(0, 10);
    const a = aave(target, callData);
    if (a) return a;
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
      profit = chain.liqProfitByDebt.get(lc(plan.debtAsset)) ?? (BigInt(plan.debtToCover) * chain.liqProfitBps) / 10_000n;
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
        const a = aave(tx.to, tx.data);
        if (a) return a[0] ? { result: a[1] } : { error: { code: 3, message: "execution reverted", data: "0x" } };
        return execOutcome(tx.data).r;
      }
      case "eth_estimateGas": {
        const o = execOutcome(params[0].data);
        return o.r.error ? o.r : { result: hex(chain.liqGas.get(o.who) ?? 350_000) };
      }
      case "eth_getTransactionCount": return { result: hex(chain.nonce) };
      case "eth_getBalance": return { result: hex(chain.balance) };
      case "eth_sendRawTransaction": {
        const raw = params[0];
        const h = ethers.keccak256(raw);
        if (!chain.sent.some((x) => x.hash === h)) {
          const t = ethers.Transaction.from(raw);
          chain.sent.push({ hash: h, raw, tx: t });
          chain.nonce += 1;
          chain.receipts.set(h, { transactionHash: h, blockNumber: hex(chain.number + 1), gasUsed: hex(300_000), status: "0x1", effectiveGasPrice: hex(t.maxFeePerGas), logs: [] });
        }
        return { result: h };
      }
      case "eth_getTransactionReceipt": return { result: chain.receipts.get(params[0]) ?? null };
      case "eth_getTransactionByHash": return { result: chain.sent.some((x) => x.hash === params[0]) ? { hash: params[0] } : null };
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
function rig({ env = {}, gapBp = 60, liqNet = null, borrowers = 1, hf = 0.9, arbDelayMs = 0, planDelayMs = 0, sendMs = {}, force = {}, tracker = createHeadTracker() } = {}) {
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
  const r = { fk, chain, wave, users, sends: [], plans: 0, arbReads: 0, t0: null, sealedPlan: fk.keeper.planLiquidation };
  // the sealed health read, mocked: every tracked borrower under HF 1 is liquidatable this scan
  fk.keeper.scanLiquidations = async () => {
    const liq = [...fk.state.borrowerHealth.values()].filter((h) => h.healthFactor < WAD);
    return { activeBorrowers: fk.state.borrowerHealth.size, liquidatable: liq.map((h) => ({ borrower: h.user, hf: Number(h.healthFactor) / 1e18, debtUsd: Number(h.debtBase) / 1e8 })), closest: null, opportunity: null, execution: null };
  };
  fk.keeper.planLiquidation = async (t) => {
    r.plans += 1;
    if (planDelayMs) await sleep(planDelayMs);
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
  // the sealed maybeExecute's order: the one in-flight slot (synchronous), then its gates (minProfitUsd) after the fresh
  // gas-context / pre-send await, then sign + broadcast. Nothing signs here: a "broadcast" is a recorded txHash.
  fk.keeper.maybeExecute = async (row) => {
    const kind = row.fn === "executeAaveLiquidation" ? "liq" : "arb";
    if (fk.state.txInFlight) return { status: "SKIP_TX_IN_FLIGHT" };
    fk.state.txInFlight = true;
    try {
      await sleep(sendMs[kind] ?? 0);
      const floor = fk.config.minProfitUsd;
      r.sends.push({ kind, floor, net: row.netUsd, label: row.label, borrower: row.args?.[0]?.borrower ?? null, fits: row.fits, cover: row.args?.[0]?.debtToCover ?? null, atMs: performance.now() - r.t0 });
      if (force[kind]) return { status: force[kind] };
      if (!(row.netUsd >= floor)) return { status: "SKIP_BELOW_MIN_PROFIT", netUsd: row.netUsd };
      return { status: "EXECUTED_PROFIT_CAPTURED", txHash: `0x${(kind === "liq" ? "ab" : "cd").repeat(32)}` };
    } finally {
      fk.state.txInFlight = false;
    }
  };
  r.scan = async () => {
    r.t0 = performance.now();
    return fk.scanOnce();
  };
  return r;
}

/** Turn the sealed Morpho stage on with a mock that sends exactly like the sealed internal maybeExecute does (its own
 * in-flight slot, an await, then its minProfitUsd gate read inside the stage scope): it never calls keeper.maybeExecute. */
function withMorpho(r, { net = 50, delayMs = 5, fail = null } = {}) {
  const { fk } = r;
  r.morphoSends = [];
  fk.keeper.morpho = { mocked: true };
  fk.keeper.scanMorpho = async () => {
    const out = { enabled: true, positions: 1, liquidatableNow: 1, opportunity: { kind: "MORPHO_LIQUIDATION", netUsd: net }, execution: null };
    if (fk.state.txInFlight) return { ...out, execution: { status: "SKIP_TX_IN_FLIGHT" } };
    fk.state.txInFlight = true;
    try {
      await sleep(delayMs);
      const floor = fk.config.minProfitUsd;
      r.morphoSends.push({ floor, atMs: performance.now() - r.t0 });
      if (fail) return { ...out, execution: { status: fail } };
      if (!(net >= floor)) return { ...out, execution: { status: "SKIP_BELOW_MIN_PROFIT", netUsd: net } };
      return { ...out, execution: { status: "EXECUTED_PROFIT_CAPTURED", txHash: `0x${"ef".repeat(32)}` } };
    } finally {
      fk.state.txInFlight = false;
    }
  };
  return r;
}

const broadcastsOf = (ev) => Object.values(ev.stageExecutions).filter((x) => x?.txHash).length;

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
    assert.equal(ev.priority.broadcastBy, "arb");
    assert.equal(broadcastsOf(ev), 1);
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
      assert.equal(ev.stageExecutions.arb.status, "SKIP_BLOCK_DEADLINE_EXCEEDED", "the released slot passes to the arb, which the same deadline refuses");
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

// ---------------------------------------------------------------------------------------------------------------
// Cross-vendor review of PR #726 (0fedaf33): regressions for every reproduced finding.
// ---------------------------------------------------------------------------------------------------------------
describe("W68 review P0-1: ONE send per scan across liq, Morpho and arb (claim, release, sticky broadcast)", () => {
  test("Morpho (sealed internal send) + liquidation: strictly one broadcast, the later stages are SKIP_OUTRANKED", async () => {
    const r = withMorpho(rig({ liqNet: 100 }), { net: 50, delayMs: 5 });
    const ev = await r.scan();
    assert.equal(broadcastsOf(ev), 1, JSON.stringify(ev.stageExecutions));
    assert.equal(ev.stageExecutions.morpho.txHash, `0x${"ef".repeat(32)}`);
    assert.deepEqual(ev.stageExecutions.liq, { status: "SKIP_OUTRANKED", by: "morpho" });
    assert.deepEqual(ev.stageExecutions.arb, { status: "SKIP_OUTRANKED", by: "morpho" });
    assert.equal(r.sends.length, 0, "the liquidation never reached maybeExecute");
    assert.equal(ev.priority.broadcastBy, "morpho");
  });

  test("arb (known) > fast-lane liquidation >= bypass floor: no fast lane, the arb sends (never a 0-send mutual kill)", async () => {
    const r = rig({ env: { APEX_V3_LIQ_FAST_LANE: "1", APEX_V3_LIQ_BYPASS_FLOOR_USD: "5" }, gapBp: 100, liqNet: 8, planDelayMs: 150 });
    const ev = await r.scan();
    const arbNet = ev.priority.arbFloorUsd;
    assert.ok(arbNet > 8, `precondition: the arb nets more ($${arbNet}) and settled before the liquidation was planned`);
    assert.equal(ev.latency.liqFastLaneFired, false);
    assert.deepEqual(r.sends.map((x) => x.kind), ["liq", "arb"]);
    assert.equal(ev.stageExecutions.liq.status, "SKIP_BELOW_MIN_PROFIT");
    assert.equal(ev.stageExecutions.arb.status, "EXECUTED_PROFIT_CAPTURED");
    assert.equal(broadcastsOf(ev), 1);
  });

  test("a fast-lane liquidation fired before the arb settled sends at the base floor even if the arb net lands mid-send", async () => {
    const r = rig({ env: { APEX_V3_LIQ_FAST_LANE: "1", APEX_V3_LIQ_BYPASS_FLOOR_USD: "5" }, gapBp: 100, liqNet: 8, arbDelayMs: 40, sendMs: { liq: 150 } });
    const ev = await r.scan();
    assert.ok(ev.priority.arbFloorUsd > 8, "the higher arb net arrived while the liquidation was in its pre-send");
    assert.equal(ev.latency.liqFastLaneFired, true);
    assert.equal(r.sends[0].floor, loadConfig(benchEnv()).minProfitUsd, "bypassFloor: the late arb floor never kills the claimed send");
    assert.equal(ev.stageExecutions.liq.status, "EXECUTED_PROFIT_CAPTURED");
    assert.deepEqual(ev.stageExecutions.arb, { status: "SKIP_OUTRANKED", by: "liq" });
    assert.equal(broadcastsOf(ev), 1);
  });

  test("Morpho in flight + fast-lane liquidation + arb: strictly one winner (Morpho fails: the liquidation; Morpho sends: Morpho)", async () => {
    const a = withMorpho(rig({ env: { APEX_V3_LIQ_FAST_LANE: "1" }, liqNet: 100 }), { delayMs: 80, fail: "SKIP_RESIM_FAILED" });
    const ev = await a.scan();
    assert.equal(ev.stageExecutions.morpho.status, "SKIP_RESIM_FAILED");
    assert.equal(ev.stageExecutions.liq.status, "EXECUTED_PROFIT_CAPTURED", "waited for Morpho's slot, then sent");
    assert.ok(a.sends[0].atMs >= 80);
    assert.deepEqual(ev.stageExecutions.arb, { status: "SKIP_OUTRANKED", by: "liq" });
    assert.equal(broadcastsOf(ev), 1);
    const b = withMorpho(rig({ env: { APEX_V3_LIQ_FAST_LANE: "1" }, liqNet: 100 }), { delayMs: 80 });
    const ev2 = await b.scan();
    assert.equal(ev2.stageExecutions.morpho.status, "EXECUTED_PROFIT_CAPTURED");
    assert.deepEqual(ev2.stageExecutions.liq, { status: "SKIP_OUTRANKED", by: "morpho" });
    assert.deepEqual(ev2.stageExecutions.arb, { status: "SKIP_OUTRANKED", by: "morpho" });
    assert.equal(broadcastsOf(ev2), 1);
    assert.equal(b.sends.length, 0);
  });

  test("a claimed liquidation that does not broadcast (SKIP_RESIM_FAILED) releases the slot: the arb still sends", async () => {
    const r = rig({ env: { APEX_V3_LIQ_FAST_LANE: "1" }, liqNet: 100, force: { liq: "SKIP_RESIM_FAILED" } });
    const ev = await r.scan();
    assert.equal(ev.stageExecutions.liq.status, "SKIP_RESIM_FAILED");
    assert.equal(ev.stageExecutions.arb.status, "EXECUTED_PROFIT_CAPTURED");
    assert.equal(ev.priority.broadcastBy, "arb");
    assert.equal(broadcastsOf(ev), 1);
  });
});

describe("W68 review P0-2: costRow / planBid parity with the sealed chooseBest on liquidations", () => {
  test("executeAaveLiquidation < $50 and >= $50 (0.70 share), a base fee near APEX_MAX_GAS_GWEI, a bid capped by it: row for row", async () => {
    for (const env of [{}, { APEX_MAX_GAS_GWEI: "1" }]) {
      const chain = makeChain();
      if (env.APEX_MAX_GAS_GWEI) chain.baseFee = 900_000_000n;               // 0.9 gwei of a 1 gwei cap
      const config = loadConfig(benchEnv(env));
      let gas = 350_000n;
      const rpc = {
        call: async (m, p) => (m === "eth_estimateGas" ? hex(gas) : chain.handle(m, p).result),
        batch: async (reqs) => reqs.map(([m, p]) => ({ ok: true, result: chain.handle(m, p).result })),
      };
      const fk = createFastKeeper({ rpc, config, artifact: ART, stateDir: tmp("parity"), extraHaltFiles: [], mirrorEnabled: false, log: quiet, poolsList: [] });
      prime(fk.state, chain);
      const gctx = await gasContextV3(rpc, config);
      const px = fk.keeper.pricer({ HYPE: 40 });
      const call = planCalls(ethers.Wallet.createRandom().address)[0];
      const fields = ["gasUnits", "gasLimit", "gasEstimated", "gasCostWei", "minProfit", "netUsd", "fits", "floorOk", "executable", "notExecutable", "priorityWei", "hypeUsd", "prioritySpendUsd"];
      const pick = (x) => (x ? Object.fromEntries(fields.map((k) => [k, typeof x[k] === "bigint" ? x[k].toString() : x[k]])) : null);
      for (const [name, profit] of [["$20 gross", 20_000_000n], ["$200 gross", 200_000_000n], ["$5,000 gross", 5_000_000_000n]]) {
        const sim = { ok: true, profit };
        const sealed = (await fk.keeper.chooseBest([{ ...call, sim }], gctx, px)).best;
        const mine = fk.costRow(call, sim, { ok: true, gas }, gctx, px);
        const tag = `${env.APEX_MAX_GAS_GWEI ? "1 gwei cap, 0.9 gwei base" : "default cap"}: ${name}`;
        assert.deepEqual(pick(mine), pick(sealed), tag);
        assert.deepEqual(mine.bid, sealed.bid, `${tag}: bid`);
        if (mine.bid.ok) assert.equal(mine.bid.shareBp, profit >= 50_000_000n ? 7_000 : 3_000, `${tag}: the liquidation share applies at >= $50`);
      }
      if (env.APEX_MAX_GAS_GWEI) {
        const big = fk.costRow(call, { ok: true, profit: 5_000_000_000n }, { ok: true, gas }, gctx, px);
        assert.ok(big.bid.perGasWei <= gweiToWei(1) - chain.baseFee, "the bid never exceeds the APEX_MAX_GAS_GWEI headroom");
        assert.ok(big.gasCostWei <= big.gasLimit * gweiToWei(1), "the fee is clamped to APEX_MAX_GAS_GWEI");
      }
    }
  });
});

describe("W68 review P0-3: a pre-warm hit never prices with a stale HyperLend oracle price", () => {
  test("ALT debt crashes $40 -> $4: its oracle price is read IN the verify POST; armed, unmocked maybeExecute bids < the real $8 profit", async () => {
    const chain = makeChain();
    const ALT = ethers.Wallet.createRandom().address;
    const alt = lc(ALT);
    chain.aave.decimals.set(alt, 18);
    chain.aave.prices.set(alt, 4n * 10n ** 8n);                              // the oracle NOW: $4
    chain.liqProfitByDebt.set(alt, 2n * 10n ** 18n);                         // the liquidation really nets 2 ALT = $8
    const me = new ethers.Wallet(ethers.Wallet.createRandom().privateKey);
    const EXEC = ethers.Wallet.createRandom().address;
    const d = tmp("oracle");
    const config = loadConfig(effectiveArmedEnv(benchEnv({ APEX_MEV_LIVE_ARMED: "1", APEX_MEV_V3_LIVE_ARMED: "1", APEX_EXECUTOR_ADDRESS: EXEC, APEX_TREASURY_ADDRESS: ethers.Wallet.createRandom().address })));
    const A = waveTransport(chain);
    const journal = createTxJournal(path.join(d, "v3_pending_tx.json"));
    const provider = createFastBroadcastProvider({ endpoints: [makeFastRpc("https://a.example", { fetchImpl: A.fetchImpl })], journal, nonceCache: createNonceCache(), receiptPollMs: 1 });
    const wave = waveTransport(chain);
    const tracker = createHeadTracker();
    const fk = createFastKeeper({
      rpc: makeFastRpc("https://scan.example", { fetchImpl: wave.fetchImpl }), headTracker: tracker, config, v3: loadV3Config({ APEX_V3_LIQ_ONLY: "1" }), artifact: ART, signer: me, provider, journal,
      mids: { value: () => ({ HYPE: 40 }) }, stateDir: d, extraHaltFiles: [], watchImpl: fakeWatch, timers: manualTimers, log: quiet, poolsList: [], v25StatusFile: path.join(d, "no_v25.json"),
    });
    prime(fk.state, chain);
    fk.state.exec = { address: EXEC, from: me.address, overrides: null, virtual: false };
    fk.state.armed = true;
    fk.state.decimals.set(alt, 18);
    fk.state.oracle = AAVE_ORACLE;
    fk.state.dataProvider = AAVE_DP;
    fk.state.reserves = [USDC, alt];
    journal.loadSync();
    fk.mirror.start();
    tracker.update(headFromBlock(chain.block()));
    const u = ethers.Wallet.createRandom().address;
    const altCall = (cover) => ({ label: "50.0%@hyperlend/r0", fn: "executeAaveLiquidation", profitToken: alt,
      args: [{ flashKind: 2, flashLender: HYPERLEND.pool, aavePool: HYPERLEND.pool, collateralAsset: W, debtAsset: alt, borrower: u, debtToCover: cover, minProfit: 1n, swapBackSteps: [] }] });
    let plans = 0;
    fk.keeper.planLiquidation = async () => {                                // the sealed planner: refreshes oraclePx at plan time ($40)
      plans += 1;
      fk.state.oraclePx.set(alt, { usd: 40, decimals: 18, sym: "oracle" });
      return { calls: [altCall(499_500_000_000_000_000n)], reason: null };
    };
    fk.keeper.scanLiquidations = async () => {
      const liq = [...fk.state.borrowerHealth.values()].filter((h) => h.healthFactor < WAD);
      return { activeBorrowers: 1, liquidatable: liq.map((h) => ({ borrower: h.user, hf: Number(h.healthFactor) / 1e18, debtUsd: Number(h.debtBase) / 1e8 })), closest: null, opportunity: null, execution: null };
    };
    fk.state.borrowerHealth.set(u, healthRow(u, 1.03, 10_040));            // $10,000 USDC + 1 ALT @ $40
    await fk.prewarmLiquidations();
    assert.equal(fk.liqPrewarm.cache.size, 1);
    // the crash: ALT $40 -> $4 (debt $10,004, within the 0.5% debt band), HF 0.98; oraclePx still says $40
    fk.state.borrowerHealth.set(u, healthRow(u, 0.98, 10_004));
    assert.equal(fk.state.oraclePx.get(alt).usd, 40);
    wave.reset();
    chain.aave.oracleReads = 0;
    const ev = await fk.scanOnce();
    assert.equal(plans, 1, "a pre-warm hit");
    assert.equal(ev.latency.prewarmHits, 1);
    assert.equal(wave.stats.posts, 1, "the oracle read rode in the one verification POST (0 extra round trips)");
    assert.equal(chain.aave.oracleReads, 1);
    assert.equal(ev.latency.liqOracleReads, 1);
    assert.equal(fk.state.oraclePx.get(alt).usd, 4, "re-priced before costing");
    assert.ok(Math.abs(ev.liquidationOpportunity.profitUsd - 8) < 1e-6, `costed at the fresh price ($${ev.liquidationOpportunity.profitUsd})`);
    assert.equal(ev.executionResult.status, "EXECUTED_PROFIT_CAPTURED", JSON.stringify(ev.executionResult));
    assert.equal(chain.sent.length, 1);
    const tx = chain.sent[0].tx;
    const prioritySpendUsd = (Number(tx.gasLimit * tx.maxPriorityFeePerGas) / 1e18) * 40;
    assert.ok(prioritySpendUsd < 8, `the signed bid ($${prioritySpendUsd.toFixed(4)}) stays below the real $8 profit`);
    // the counterfactual the fix removes: the same row at the stale $40 bids far more than the $8 the trade makes
    fk.state.oraclePx.set(alt, { usd: 40, decimals: 18, sym: "oracle" });
    const gctx = await gasContextV3(fk.scanRpc, fk.config);
    const stale = fk.costRow(altCall(499_500_000_000_000_000n), { ok: true, profit: 2n * 10n ** 18n }, { ok: true, gas: 350_000n }, gctx, fk.keeper.pricer({ HYPE: 40 }));
    assert.ok(stale.prioritySpendUsd > 8, `stale pricing would have bid $${stale.prioritySpendUsd}`);
    fk.mirror.stop();
  });

  test("the oracle read fails, or no HyperLend oracle is known: the template prices nothing (fail closed)", async () => {
    const r = rig({ env: { APEX_V3_LIQ_ONLY: "1" }, borrowers: 0 });
    const ALT = lc(ethers.Wallet.createRandom().address);
    r.fk.state.decimals.set(ALT, 18);
    r.chain.aave.prices.delete(ALT);                                         // the oracle read reverts
    r.fk.state.oracle = AAVE_ORACLE;
    const u = ethers.Wallet.createRandom().address;
    r.fk.keeper.planLiquidation = async (t) => {
      r.plans += 1;
      r.fk.state.oraclePx.set(ALT, { usd: 40, decimals: 18, sym: "oracle" });
      return { calls: planCalls(t.user).map((c) => ({ ...c, profitToken: ALT, args: [{ ...c.args[0], debtAsset: ALT }] })), reason: null };
    };
    r.fk.state.borrowerHealth.set(u, healthRow(u, 1.03));
    await r.fk.prewarmLiquidations();
    r.fk.state.borrowerHealth.set(u, healthRow(u, 0.98));
    const ev = await r.scan();
    assert.equal(ev.latency.prewarmHits, 1);
    assert.equal(r.sends.length, 0, "no row was costed at the stale $40");
    assert.equal(ev.liquidationOpportunity.status, "NONE_PROFITABLE");
    // no oracle known at all: the template is not used, the sealed planner runs
    r.fk.state.borrowerHealth.set(u, healthRow(u, 1.03));
    await r.fk.prewarmLiquidations();
    r.fk.state.oracle = null;
    r.fk.state.borrowerHealth.set(u, healthRow(u, 0.98));
    const before = r.plans;
    const ev2 = await r.scan();
    assert.equal(ev2.latency.prewarmHits, 0);
    assert.equal(r.plans, before + 1);
  });
});

describe("W68 review P1: cold-start metadata, accrued-debt full close, fail-closed clock", () => {
  test("cold start: the pre-warm pass reads HyperLend metadata itself and fills the cache with the UNMOCKED sealed planner", async () => {
    const r = rig({ borrowers: 0 });
    r.fk.keeper.planLiquidation = r.sealedPlan;
    r.fk.state.hyperlend = { ok: true, checkedAt: Date.now() };
    assert.equal(r.fk.state.dataProvider ?? null, null, "precondition: no Aave metadata yet (no liquidation ever happened)");
    const u = ethers.Wallet.createRandom().address;
    r.chain.aave.positions.set(`${lc(u)}|${USDC}`, { col: 0n, debt: 1_500_000_000n });
    r.chain.aave.positions.set(`${lc(u)}|${W}`, { col: ethers.parseEther(String((1.03 * 1500) / 0.8 / 40)), debt: 0n });
    r.fk.state.borrowerHealth.set(u, healthRow(u, 1.03));
    await r.fk.prewarmLiquidations();
    assert.equal(lc(r.fk.state.oracle), lc(AAVE_ORACLE));
    assert.equal(lc(r.fk.state.dataProvider), lc(AAVE_DP));
    assert.deepEqual(r.fk.state.reserves.map(lc), [USDC, W]);
    assert.equal(r.fk.liqPrewarm.lastError, null, String(r.fk.liqPrewarm.lastError));
    assert.ok(r.fk.liqPrewarm.cache.size >= 1, "cached before the first liquidation");
    const e = r.fk.liqPrewarm.cache.get(lc(u));
    assert.ok(e.calls.length > 0 && e.calls.every((c) => c.fn === "executeAaveLiquidation" && lc(c.args[0].debtAsset) === USDC));
    // a planner refusal is recorded, never silent
    const v = ethers.Wallet.createRandom().address;
    r.fk.state.borrowerHealth.set(v, healthRow(v, 1.02));
    await r.fk.prewarmLiquidations();
    assert.match(String(r.fk.liqPrewarm.lastError), /NO_DEBT_OR_COLLATERAL/);
  });

  test("debt accrued $1,500 -> $1,506 (+0.4%) after the pre-warm: the full close still covers the live debt (no Aave v3.3 dust)", async () => {
    const r = rig({ env: { APEX_V3_LIQ_ONLY: "1" }, borrowers: 1, hf: 1.03 });
    const [u] = r.users;
    await r.scan();
    await r.fk.v3state.prewarm;
    assert.equal(r.fk.liqPrewarm.cache.size, 1);
    r.fk.state.borrowerHealth.set(u, healthRow(u, 0.98, 1_506));
    const ev = await r.scan();
    assert.equal(ev.latency.prewarmHits, 1);
    assert.equal(r.sends.length, 1);
    assert.match(r.sends[0].label, /^FULL@/);
    assert.ok(r.sends[0].cover >= 1_506_000_000n, `full cover ${r.sends[0].cover} >= the live debt 1506000000`);
  });

  test("a header age that is negative (clock stepped back 1 s) or NaN fails CLOSED: 0 sends, deadlineSkipped", async () => {
    let t = 5_000_000;
    const back = createHeadTracker({ now: () => t });
    const r = rig({ env: { APEX_V3_LIQ_FAST_LANE: "1", APEX_V3_MAX_SEND_ELAPSED_MS: "750" }, liqNet: 100, tracker: back });
    t -= 1_000;
    assert.equal(back.ageMs(), -1_000);
    const ev = await r.scan();
    assert.equal(ev.latency.headServed, true);
    assert.equal(r.sends.length, 0);
    assert.equal(broadcastsOf(ev), 0);
    assert.equal(ev.latency.deadlineSkipped, true);
    assert.equal(ev.stageExecutions.liq.status, "SKIP_BLOCK_DEADLINE_EXCEEDED");
    assert.equal(ev.stageExecutions.liq.reason, "HEAD_AGE_INVALID");
    assert.equal(ev.latency.withinSubSecondBlock, false);
    const real = createHeadTracker();
    const nan = { ...real, ageMs: () => NaN };
    const r2 = rig({ env: { APEX_V3_LIQ_FAST_LANE: "1", APEX_V3_MAX_SEND_ELAPSED_MS: "750" }, liqNet: 100, tracker: nan });
    const ev2 = await r2.scan();
    assert.equal(ev2.latency.headServed, true);
    assert.equal(r2.sends.length, 0);
    assert.equal(ev2.latency.deadlineSkipped, true);
    assert.equal(ev2.stageExecutions.arb.status, "SKIP_BLOCK_DEADLINE_EXCEEDED");
    assert.equal(ev2.latency.headElapsedMs, null);
  });
});

describe("W68 review P2: deadline telemetry and shutdown", () => {
  test("a deadline that passes DURING the pre-send is reported as SKIP_BLOCK_DEADLINE_EXCEEDED, and withinSubSecondBlock is false", async () => {
    let t = 5_000_000;
    const tracker = createHeadTracker({ now: () => t });
    const r = rig({ env: { APEX_V3_LIQ_FAST_LANE: "1", APEX_V3_MAX_SEND_ELAPSED_MS: "950" }, liqNet: 100, sendMs: { liq: 200 }, tracker });
    t += 900;                                                                // 900 ms old: inside the deadline at the slot
    const ev = await r.scan();
    assert.equal(r.sends.length, 1, "the send started inside the deadline");
    assert.equal(r.sends[0].floor, Infinity, "its gates were barred once the deadline passed mid-send");
    assert.equal(ev.stageExecutions.liq.status, "SKIP_BLOCK_DEADLINE_EXCEEDED");
    assert.equal(ev.stageExecutions.liq.sealedStatus, "SKIP_BELOW_MIN_PROFIT");
    assert.equal(broadcastsOf(ev), 0);
    assert.equal(ev.latency.deadlineSkipped, true);
    // 900 ms head age + a 200 ms setTimeout send; libuv timers may fire a hair early against performance.now() (CI saw 1099.949),
    // so the bound is 1_090: still far past the 950 ms deadline and the 900 ms age the scan started with.
    assert.ok(ev.latency.headElapsedMs >= 1_090, `refreshed at the end of the scan (${ev.latency.headElapsedMs})`);
    assert.equal(ev.latency.withinSubSecondBlock, false);
  });

  test("stopBackground() before the deferred pre-warm fires: no pass, no RPC after shutdown (--once)", async () => {
    const r = rig({ borrowers: 2, hf: 1.02 });
    await r.scan();
    r.fk.stopBackground();
    assert.equal(await r.fk.v3state.prewarm, null);
    assert.equal(r.plans, 0);
    assert.equal(r.fk.liqPrewarm.cache.size, 0);
  });
});
