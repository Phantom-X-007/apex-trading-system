// Kit v3.0 keeper: disarmed by default (both flags arm), the https-only armed preflight, the FastBreaker (a property
// test against the sealed Breaker, zero disk reads in its steady state, fail-closed mirror), the pending-tx journal
// wired into the breaker, costing parity with the sealed chooseBest, the ROUND-TRIP BENCHMARK (the sealed v2.5 scan vs
// the v3 scan on the same simulated chain, counted in network waves), and an armed end-to-end send through the fast
// broadcast provider (one pre-send round trip, journal before broadcast, parallel broadcast, nonce from memory).
// Simulated chain and fake transports only: nothing leaves the process.
import { describe, test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { ethers } from "ethers";
import { executorArtifact } from "../helpers.mjs";
import { Breaker, loadConfig, createKeeper, virtualExecutorOverrides, v3ArbCall, WOOFI_REVERIFY_MS } from "../../keeper_engine.mjs";
import { TOKENS, IFACE, WOOFI, MORPHO_BLUE, MULTICALL3, makeRpc, hasMulticall3, loadArtifact } from "../../hyperevm_common.mjs";
import {
  loadV3Config, effectiveArmedEnv, v3ArmPreflight, BreakerMirror, FastBreaker, createFastKeeper, gasContextV3, assertSameBreakerPolicy,
  arbBreakerOptions, V3_MODE_DRY_VIRTUAL, V3_MODE_ARMED,
} from "../../v3/v3_fast_keeper.mjs";
import { createHeadTracker, headFromBlock, makeFastRpc, createFastBroadcastProvider, createTxJournal, createNonceCache, createSnapshotRefresher } from "../../v3/v3_fast_rpc.mjs";
import { Q96, swapExactIn, twoHopProfit } from "../../v3/v3_local_sizer.mjs";

const ART = loadArtifact() || executorArtifact();
const EXEC_IFACE = new ethers.Interface(ART.abi);
const MC3 = new ethers.Interface([
  "function aggregate3((address target,bool allowFailure,bytes callData)[] calls) payable returns ((bool success,bytes returnData)[] returnData)",
]);
const tmp = (tag) => fs.mkdtempSync(path.join(os.tmpdir(), `apex-v3k-${tag}-`));
const hex = (n) => ethers.toQuantity(n);
const lc = (a) => String(a).toLowerCase();
const W = lc(TOKENS.WHYPE.address);
const USDC = lc(TOKENS.USDC.address);
const USDT = lc(TOKENS.USDT0.address);
const quiet = () => {};
const fakeWatch = () => ({ close() {}, on() {} });
const manualTimers = { setTimeout: () => ({ unref() {} }), clearTimeout() {}, setInterval: () => ({ unref() {} }), clearInterval() {} };

// ---------------------------------------------------------------------------------------------------------------
// A simulated HyperEVM: V3 pools (exact in-range math), Multicall3, WOOFi probes, the executor's InsufficientProfit
// pricing, blocks, nonces, balances, broadcasts and receipts.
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

function makeChain({ gapBp = 60, woofiDiscountBp = 0 } = {}) {
  const pools = [
    mkPool("lo_WHYPE_USDC", "a1", W, USDC, 18, 6, 40, 2_000_000, 500),
    mkPool("hi_WHYPE_USDC", "a2", W, USDC, 18, 6, 40 * (1 + gapBp / 10_000), 2_000_000, 500),
    mkPool("w_WHYPE_USDT0", "a3", W, USDT, 18, 6, 40, 2_000_000, 500),
    mkPool("p_USDC_USDT0", "a4", USDC, USDT, 6, 6, 1, 1_000_000, 100),
  ];
  const byAddr = new Map(pools.map((p) => [lc(p.address), p]));
  const chain = {
    pools, byAddr, number: 52_000_000, baseFee: 100_000_000n, nonce: 7, balance: 10n ** 19n, sent: [], receipts: new Map(),
    onSend: null, methods: [],
    block() {
      return { number: hex(this.number), timestamp: hex(Math.floor(Date.now() / 1000)), baseFeePerGas: hex(this.baseFee), gasLimit: hex(2_000_000), hash: ethers.keccak256(ethers.toUtf8Bytes(`b${this.number}`)) };
    },
  };
  const woofiOut = (from, to, amt) => {
    // WOOFi sells WHYPE for USDC at 40 x (1 - discount): cheaper than the pools when discount > 0
    if (lc(from) === USDC && lc(to) === W) return (BigInt(amt) * 10n ** 12n * 10_000n) / (BigInt(Math.round(40 * (10_000 - woofiDiscountBp))));
    if (lc(from) === W && lc(to) === USDC) return (BigInt(amt) * 39n) / 10n ** 12n;
    return null;
  };
  const sub = (target, callData) => {
    const sel = callData.slice(0, 10);
    const p = byAddr.get(lc(target));
    if (p && sel === IFACE.pool.getFunction("slot0").selector) return [true, IFACE.pool.encodeFunctionResult("slot0", [p.sqrtPriceX96, 0, 0, 0, 0, 0, true])];
    if (p && sel === IFACE.pool.getFunction("liquidity").selector) return [true, IFACE.pool.encodeFunctionResult("liquidity", [p.liquidity])];
    if (lc(target) === lc(WOOFI.pool) && sel === IFACE.wooPool.getFunction("paused").selector) return [true, IFACE.wooPool.encodeFunctionResult("paused", [false])];
    if (lc(target) === lc(WOOFI.pool) && sel === IFACE.wooPool.getFunction("poolSize").selector) return [true, IFACE.wooPool.encodeFunctionResult("poolSize", [10n ** 30n])];
    if (lc(target) === lc(WOOFI.router) && sel === IFACE.wooRouter.getFunction("querySwap").selector) {
      const [from, to, amt] = IFACE.wooRouter.decodeFunctionData("querySwap", callData);
      const out = woofiOut(from, to, amt);
      return out == null ? [false, "0x"] : [true, IFACE.wooRouter.encodeFunctionResult("querySwap", [out])];
    }
    return [false, "0x"];
  };
  const revert = (name, args) => ({ error: { code: 3, message: "execution reverted", data: EXEC_IFACE.encodeErrorResult(name, args) } });
  const execOutcome = (data) => {
    let tx;
    try {
      tx = EXEC_IFACE.parseTransaction({ data });
    } catch {
      return revert("Unauthorized", []);
    }
    let profit = null;
    let minProfit = 0n;
    if (tx.name === "executeV3FlashArb") {
      const [poolAddr, , amountOut, , , plan] = tx.args;
      minProfit = plan.minProfit;
      profit = twoHopProfit(byAddr.get(lc(poolAddr)), byAddr.get(lc(plan.steps[0].target)), amountOut);
    } else if (tx.name === "executeMorphoFlashArb") {
      const [, , amount, plan] = tx.args;
      minProfit = plan.minProfit;
      let amt = amount;
      for (const s of plan.steps) {
        if (Number(s.kind) === 3) {
          const [from, to, amtIn] = IFACE.wooRouter.decodeFunctionData("swap", s.callData);
          amt = woofiOut(from, to, amtIn);
        } else {
          const p = byAddr.get(lc(s.target));
          const r = p ? swapExactIn({ ...p, zeroForOne: lc(s.tokenIn) === p.token0, amountIn: amt }) : { ok: false };
          amt = r.ok ? r.amountOut : null;
        }
        if (amt == null || amt <= 0n) break;
      }
      profit = amt == null || amt <= 0n ? null : amt - amount;
    } else return revert("Unauthorized", []);
    if (profit == null) return revert("SwapStepFailed", [0]);
    const shown = profit > 0n ? profit : 0n;
    if (shown < minProfit) return revert("InsufficientProfit", [shown, minProfit]);
    return { result: "0x" };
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
        return execOutcome(tx.data);
      }
      case "eth_estimateGas": {
        const r = execOutcome(params[0].data);
        return r.error ? r : { result: hex(350_000) };
      }
      case "eth_getTransactionCount": return { result: hex(chain.nonce) };
      case "eth_getBalance": return { result: hex(chain.balance) };
      case "eth_sendRawTransaction": {
        const raw = params[0];
        const h = ethers.keccak256(raw);
        chain.onSend?.(raw, h);
        if (!chain.sent.some((s) => s.hash === h)) {
          const t = ethers.Transaction.from(raw);
          chain.sent.push({ hash: h, raw, tx: t });
          chain.nonce += 1;
          chain.receipts.set(h, { transactionHash: h, blockNumber: hex(chain.number + 1), gasUsed: hex(300_000), status: "0x1", effectiveGasPrice: hex(t.maxFeePerGas), logs: [] });
        }
        return { result: h };
      }
      case "eth_getTransactionReceipt": return { result: chain.receipts.get(params[0]) ?? null };
      case "eth_getTransactionByHash": return { result: chain.sent.some((s) => s.hash === params[0]) ? { hash: params[0] } : null };
      default: return { error: { code: -32601, message: "method not found" } };
    }
  };
  return chain;
}

/**
 * A fetch whose POSTs are answered in WAVES: every POST issued before the event loop turns (setImmediate) is one
 * wave; a request that depends on an earlier answer lands in a later wave. waves = sequential network round trips.
 */
function waveTransport(chain) {
  const stats = { waves: 0, posts: 0, requests: 0, methods: [] };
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
  return { fetchImpl, stats, reset() { Object.assign(stats, { waves: 0, posts: 0, requests: 0, methods: [] }); } };
}

/** A recording fetch over the chain (no waves): one entry per POST. */
function recordingFetch(chain, name) {
  const posts = [];
  const fetchImpl = async (url, init) => {
    const body = JSON.parse(init.body);
    posts.push({ name, body });
    const reqs = Array.isArray(body) ? body : [body];
    const out = reqs.map((r) => ({ jsonrpc: "2.0", id: r.id, ...chain.handle(r.method, r.params) }));
    return { status: 200, ok: true, text: async () => JSON.stringify(Array.isArray(body) ? out : out[0]) };
  };
  return { fetchImpl, posts };
}

/** Put the simulated pools and a virtual (or given) executor into a keeper's state; silence the side stages. */
function prime(st, chain, { exec = null } = {}) {
  st.pools = chain.pools.map((p) => ({ ...p }));
  for (const p of st.pools) {
    st.decimals.set(p.token0, p.decimals0);
    st.decimals.set(p.token1, p.decimals1);
  }
  if (exec) st.exec = exec;
  else {
    const v = virtualExecutorOverrides(ART, [ethers.getAddress(MORPHO_BLUE), ...chain.pools.map((p) => p.address)]);
    st.exec = { ...v, virtual: true };
  }
  st.hyperlend = { ok: false, reason: "simulated chain: HyperLend off", checkedAt: Date.now() };
  st.woofi = { ok: false, disabled: true, reason: "simulated chain: WOOFi off", checkedAt: Date.now() };
  st.lastIndexAt = Date.now();
  st.tokenOracleAt = Date.now();
}

const benchEnv = (extra = {}) => ({ APEX_MORPHO_SCAN: "0", APEX_WOOFI_SCAN: "0", APEX_MAX_DAILY_GAS_HYPE: "5", ...extra });

// ---------------------------------------------------------------------------------------------------------------
describe("the sealed v2.5 kit stays sealed and self-contained", () => {
  test("lock 18/18 verifies, the kit root holds only sealed modules, and no sealed module imports v3", async () => {
    const { SEALED_FILES, verifyLaunchLock } = await import("../../verify_launch_lock.mjs");
    const r = verifyLaunchLock({});
    assert.equal(r.ok, true, r.errors.join("; "));
    assert.equal(r.checkedFiles, 18);
    const kit = path.resolve(path.dirname(new URL(import.meta.url).pathname.replace(/^\/([A-Za-z]:)/, "$1")), "..", "..");
    const rootModules = fs.readdirSync(kit).filter((x) => x.endsWith(".mjs"));
    assert.deepEqual(rootModules.filter((f) => !SEALED_FILES.includes(`mev_bot/${f}`)), [], "v3 lives in mev_bot/v3/, never at the sealed root");
    assert.deepEqual(fs.readdirSync(path.join(kit, "v3")).sort(), ["atom_oev_solver.mjs", "v3_fast_keeper.mjs", "v3_fast_rpc.mjs", "v3_felix_ws_keeper.mjs", "v3_local_sizer.mjs"]);
    for (const f of SEALED_FILES.filter((x) => x.endsWith(".mjs"))) {
      const src = fs.readFileSync(path.join(kit, "..", f), "utf-8");
      assert.doesNotMatch(src, /v3\/v3_|v3_fast_|v3_felix_|v3_local_sizer/, `${f} must not depend on v3`);
    }
  });
});

describe("disarmed by default (audit item 9)", () => {
  test("v3 arms only with BOTH flags; the v2.5 flag alone stays DRY_RUN", () => {
    assert.equal(loadV3Config({}).v3Armed, false);
    assert.equal(loadConfig(effectiveArmedEnv({})).liveArmed, false);
    assert.equal(loadConfig(effectiveArmedEnv({ APEX_MEV_LIVE_ARMED: "1" })).liveArmed, false);
    assert.equal(loadConfig(effectiveArmedEnv({ APEX_MEV_V3_LIVE_ARMED: "1" })).liveArmed, false);
    assert.equal(loadConfig(effectiveArmedEnv({ APEX_MEV_LIVE_ARMED: "1", APEX_MEV_V3_LIVE_ARMED: "1" })).liveArmed, true);
    assert.equal(loadConfig(effectiveArmedEnv({ APEX_MEV_LIVE_ARMED: "true", APEX_MEV_V3_LIVE_ARMED: "1" })).liveArmed, false, "only the exact string 1 arms");
    assert.match(v3ArmPreflight({ env: { APEX_MEV_LIVE_ARMED: "1" } }).notice, /stays DRY_RUN/);
  });

  test("v3 config defaults are sane and a bad value throws without echoing it", () => {
    const c = loadV3Config({});
    assert.deepEqual(c.verifyPoints, [1, 0.5]);
    assert.equal(c.maxHeadServeMs, 2_000);
    assert.throws(() => loadV3Config({ APEX_V3_VERIFY_POINTS: "2" }), /APEX_V3_VERIFY_POINTS/);
    assert.throws(() => loadV3Config({ APEX_V3_MIDS_MAX_AGE_MS: "SECRET-not-a-number" }), (e) => !/SECRET/.test(e.message));
  });

  test("the armed preflight refuses plaintext / userinfo URLs, a missing WS, executor or cold treasury (URLs redacted)", () => {
    const armed = { APEX_MEV_LIVE_ARMED: "1", APEX_MEV_V3_LIVE_ARMED: "1", APEX_EXECUTOR_ADDRESS: "0x1", APEX_TREASURY_ADDRESS: "0x2" };
    assert.equal(v3ArmPreflight({ env: {}, urls: ["http://plain.example"] }).ok, true, "disarmed: nothing to check");
    const good = v3ArmPreflight({ env: armed, urls: ["https://a.example/k", "http://127.0.0.1:8545"], wsUrl: "wss://ws.example/k" });
    assert.equal(good.ok, true);
    assert.equal(good.armed, true);
    const bad = v3ArmPreflight({ env: { ...armed, APEX_TREASURY_ADDRESS: "" }, urls: ["http://node.example.com/PATHKEY777", "https://u:p@x.example"], wsUrl: "ws://ws.example.com/WSKEY888" });
    assert.equal(bad.ok, false);
    const text = bad.problems.join(" | ");
    assert.match(text, /PLAINTEXT_NON_LOOPBACK/);
    assert.match(text, /USERINFO_NOT_ALLOWED/);
    assert.match(text, /cold treasury/);
    assert.doesNotMatch(text, /PATHKEY777|WSKEY888/);
    assert.match(v3ArmPreflight({ env: armed, urls: ["https://a.example"], wsUrl: "" }).problems.join(), /WS_URL is required/);
  });
});

// ---------------------------------------------------------------------------------------------------------------
describe("FastBreaker: the sealed Breaker with a mirrored steady state (audit item 4)", () => {
  function pair(tag, { maxAgeMs = 60_000 } = {}) {
    const dA = tmp(`${tag}-a`);
    const dB = tmp(`${tag}-b`);
    const clock = { t: Date.UTC(2026, 11, 1, 12, 0, 0) };
    const now = () => clock.t;
    const opts = (d) => ({
      maxConsecutiveReverts: 3, maxDailyGasWei: 10n ** 18n / 2n, haltFile: path.join(d, "HALT"), stateFile: path.join(d, "breaker_state.json"), now,
      maxRollingRevertGasUsd: 5, revertWindowS: 3600, revertCooldownS: 60,
    });
    const A = new Breaker(opts(dA));
    const B = new FastBreaker(opts(dB));
    const M = new BreakerMirror({ stateFile: B.stateFile, haltFiles: [B.haltFile], now, watchImpl: fakeWatch, timers: manualTimers, maxAgeMs });
    B.attachMirror(M);
    M.start();
    return { A, B, M, dA, dB, clock };
  }
  const view = (g) => ({ ok: g.ok, reason: g.reason ?? null });
  const core = (b) => ({ tripped: b.tripped, corrupt: b.corrupt, streak: b.consecutiveReverts, gas: b.dailyGasWei.toString(), cooldown: b.cooldownUntil, halt: b.haltWritten });

  test("property: 6 seeds x 70 random operations, the FastBreaker answers exactly like the sealed Breaker", async () => {
    for (let seed = 1; seed <= 6; seed++) {
      const { A, B, M, dA, dB, clock } = pair(`prop${seed}`);
      let s = seed * 9_973;
      const rnd = () => ((s = (s * 1_103_515_245 + 12_345) % 2_147_483_648) / 2_147_483_648);
      const external = (fn) => {
        fn(dA);
        fn(dB);
        M.notify(dB, null);                                          // the fs.watch event of the external change
      };
      for (let i = 0; i < 70; i++) {
        const op = Math.floor(rnd() * 11);
        const gas = BigInt(Math.floor(1e15 + rnd() * 6e16));
        switch (op) {
          case 0: A.record({ status: "EXECUTED_PROFIT_CAPTURED", gasWei: gas, hypeUsd: 40 }); B.record({ status: "EXECUTED_PROFIT_CAPTURED", gasWei: gas, hypeUsd: 40 }); break;
          case 1: case 2: A.record({ status: "TX_REVERTED_ONCHAIN", gasWei: gas, hypeUsd: 40 }); B.record({ status: "TX_REVERTED_ONCHAIN", gasWei: gas, hypeUsd: 40 }); break;
          case 3: A.record({ status: "BROADCAST_ERROR", hypeUsd: 40 }); B.record({ status: "BROADCAST_ERROR", hypeUsd: 40 }); break;
          case 4: if (rnd() < 0.3) { A.record({ status: "TX_TIMEOUT" }); B.record({ status: "TX_TIMEOUT" }); } break;
          case 5: external((d) => fs.writeFileSync(path.join(d, "HALT"), "owner stop\n")); break;
          case 6: external((d) => fs.rmSync(path.join(d, "HALT"), { force: true })); break;
          case 7: if (rnd() < 0.25) external((d) => fs.writeFileSync(path.join(d, "breaker_state.json"), "{truncated")); break;
          case 8: if (rnd() < 0.5) external((d) => fs.rmSync(path.join(d, "breaker_state.json"), { force: true })); break;
          case 9: clock.t += Math.floor(rnd() < 0.15 ? 86_400_000 : rnd() * 3_600_000); break;
          default: await M.revalidate();
        }
        const a = view(A.canBroadcast());
        const b = view(B.canBroadcast());
        assert.deepEqual(b, a, `seed ${seed} step ${i} op ${op}`);
        assert.deepEqual(core(B), core(A), `seed ${seed} step ${i} op ${op} (state)`);
        if (rnd() < 0.5) {
          await M.revalidate();
          assert.deepEqual(view(B.canBroadcast()), view(A.canBroadcast()), `seed ${seed} step ${i} after re-validation`);
        }
      }
      assert.ok(B.fastStats.fast > 0, `seed ${seed}: the mirrored fast path was exercised`);
      assert.ok(B.fastStats.slow > 0, `seed ${seed}: the sealed path was exercised`);
    }
  });

  test("steady state: the sealed check reads the disk every time, the FastBreaker reads nothing", async () => {
    const { A, B, M } = pair("io");
    A.canBroadcast();
    B.canBroadcast();                                                  // first run: writes breaker_state.json (sealed path)
    await M.revalidate();
    const counts = { read: 0, exists: 0 };
    const origRead = fs.readFileSync;
    const origExists = fs.existsSync;
    fs.readFileSync = (...a) => { counts.read += 1; return origRead(...a); };
    fs.existsSync = (...a) => { counts.exists += 1; return origExists(...a); };
    try {
      for (let i = 0; i < 2; i++) assert.equal(A.canBroadcast().ok, true);
      const sealed = { ...counts };
      counts.read = 0;
      counts.exists = 0;
      for (let i = 0; i < 2; i++) assert.equal(B.canBroadcast().ok, true);
      assert.ok(sealed.read >= 2 && sealed.exists >= 2, `the sealed pre-sign checks read the disk (${JSON.stringify(sealed)})`);
      assert.deepEqual(counts, { read: 0, exists: 0 }, "the mirrored pre-sign checks read nothing");
    } finally {
      fs.readFileSync = origRead;
      fs.existsSync = origExists;
    }
  });

  test("its own trip is mirrored at once (never a false resume); the owner's delete resumes through the sealed path", async () => {
    const { B, M } = pair("trip");
    B.trip("BREAKER: test trip");
    assert.equal(M.haltPresent(B.haltFile), true, "noted synchronously");
    assert.equal(B.canBroadcast().ok, false);
    assert.equal(B.canBroadcast().ok, false, "still halted: the HALT this breaker wrote is not mistaken for a delete");
    fs.rmSync(B.haltFile);
    M.notify(path.dirname(B.haltFile), "HALT");
    assert.equal(B.canBroadcast().ok, true, "the owner's delete is the resume, exactly as in v2.5");
    await M.revalidate();
    assert.equal(B.canBroadcast().ok, true);
  });

  test("a stale mirror, a dirty mirror or a broken watcher falls back to the synchronous sealed check", async () => {
    const { B, M, clock } = pair("stale", { maxAgeMs: 1_000 });
    assert.equal(B.canBroadcast().ok, true);
    await M.revalidate();
    fs.writeFileSync(B.haltFile, "missed event\n");                  // no notify: the event is (still) missing
    assert.equal(B.canBroadcast().ok, true, "the residual window: the mirror has not seen it yet");
    clock.t += 1_001;
    assert.match(B.canBroadcast().reason, /^HALT file: missed event/, "maxAge bounds the window: the sealed path reads it");
    fs.rmSync(B.haltFile);
    await M.revalidate();
    assert.equal(B.canBroadcast().ok, true);
    M.breakMirror("WATCH_ERROR");
    fs.writeFileSync(B.haltFile, "x\n");
    assert.equal(B.canBroadcast().ok, false, "a broken watcher: always the sealed path");
    assert.equal(M.usable(), false);
  });

  test("an event during a re-validation re-reads the files (the pre-event snapshot is never applied)", async () => {
    const d = tmp("race");
    const stateFile = path.join(d, "breaker_state.json");
    const haltFile = path.join(d, "HALT");
    let reads = 0;
    const fsp = { readFile: (...a) => { reads += 1; return fs.promises.readFile(...a); }, stat: (...a) => fs.promises.stat(...a) };
    const M = new BreakerMirror({ stateFile, haltFiles: [haltFile], watchImpl: fakeWatch, timers: manualTimers, fsp });
    M.start();
    assert.equal(M.haltPresent(haltFile), false);
    const p = M.revalidate();
    M.notify(d, "HALT");
    assert.equal(M.usable(), false, "dirty at once");
    fs.writeFileSync(haltFile, "owner stop\n");
    await p;
    assert.equal(reads, 2, "the event during the read forces a second read");
    assert.equal(M.haltPresent(haltFile), true);
    assert.equal(M.usable(), true);
    M.notify(d, "unrelated.txt");
    assert.equal(M.usable(), true, "events for other files are ignored");
  });

  test("the real fs.watch: an external HALT blocks within the event latency", async () => {
    const d = tmp("watch");
    const opts = { maxConsecutiveReverts: 3, maxDailyGasWei: 10n ** 18n, haltFile: path.join(d, "HALT"), stateFile: path.join(d, "breaker_state.json"), maxRollingRevertGasUsd: 5, revertWindowS: 3600, revertCooldownS: 60 };
    const B = new FastBreaker(opts);
    const M = new BreakerMirror({ stateFile: opts.stateFile, haltFiles: [opts.haltFile], debounceMs: 5, maxAgeMs: 60_000 });
    B.attachMirror(M);
    M.start();
    try {
      assert.equal(B.canBroadcast().ok, true);
      fs.writeFileSync(opts.haltFile, "owner stop via the real watcher\n");
      let blocked = false;
      for (let i = 0; i < 200 && !blocked; i++) {
        await new Promise((r) => setTimeout(r, 10));
        blocked = !B.canBroadcast().ok;
      }
      assert.equal(blocked, true);
    } finally {
      M.stop();
    }
  });

  test("the swap keeps the sealed policy (and the check refuses a looser one)", () => {
    const config = loadConfig({});
    const d = tmp("policy");
    const sealed = new Breaker(arbBreakerOptions(config, d));
    const fast = new FastBreaker(arbBreakerOptions(config, d));
    assert.equal(assertSameBreakerPolicy(sealed, fast), true);
    const loose = new FastBreaker({ ...arbBreakerOptions(config, d), maxRollingRevertGasUsd: 500 });
    assert.throws(() => assertSameBreakerPolicy(sealed, loose), /maxRollingRevertGasUsd/);
  });
});

// ---------------------------------------------------------------------------------------------------------------
describe("pending-tx journal wired into the breaker", () => {
  function setup(tag) {
    const d = tmp(tag);
    const journal = createTxJournal(path.join(d, "v3_pending_tx.json"));
    const B = new FastBreaker({ maxConsecutiveReverts: 3, maxDailyGasWei: 10n ** 18n, haltFile: path.join(d, "HALT"), stateFile: path.join(d, "breaker_state.json"), maxRollingRevertGasUsd: 5, revertWindowS: 3600, revertCooldownS: 60 });
    B.journal = journal;
    const h = ethers.keccak256(ethers.toUtf8Bytes(tag));
    return { d, journal, B, h, from: ethers.Wallet.createRandom().address };
  }

  test("a mined outcome is charged by hash (idempotent) and only then clears the record", () => {
    const { journal, B, h, from } = setup("mined");
    assert.equal(journal.write({ hash: h, nonce: 3, from, gasLimit: "400000", maxFeePerGas: "1000000000" }), true);
    assert.match(B.canBroadcast().reason, /PENDING_TX_IN_FLIGHT/);
    B.record({ status: "EXECUTED_PROFIT_CAPTURED", gasWei: 10n ** 14n, hypeUsd: 40 });
    assert.equal(B.chargedTx.includes(lc(h)), true);
    assert.equal(fs.existsSync(journal.file), false);
    assert.equal(B.canBroadcast().ok, true);
    const again = B.record({ status: "TX_REVERTED_ONCHAIN", gasWei: 10n ** 14n, txHash: h });
    assert.equal(again.duplicate, true, "a reconciliation of the same hash never charges twice");
  });

  test("TX_TIMEOUT keeps the record and refuses every send; BROADCAST_ERROR (lookup: not known) clears it", () => {
    const t = setup("timeout");
    t.journal.write({ hash: t.h, nonce: 3, from: t.from, gasLimit: "400000", maxFeePerGas: "1000000000" });
    t.B.record({ status: "TX_TIMEOUT" });
    assert.equal(fs.existsSync(t.journal.file), true);
    assert.match(t.B.canBroadcast().reason, /^PENDING_TX_UNRECONCILED: /);
    assert.ok(t.B.tripped, "the sealed timeout trip still applies");
    const e = setup("berr");
    e.journal.write({ hash: e.h, nonce: 1, from: e.from, gasLimit: "1", maxFeePerGas: "1" });
    e.B.record({ status: "BROADCAST_ERROR" });
    assert.equal(fs.existsSync(e.journal.file), false);
  });

  test("a charge that cannot be persisted keeps the record and halts", () => {
    const t = setup("unwritable");
    t.journal.write({ hash: t.h, nonce: 3, from: t.from, gasLimit: "400000", maxFeePerGas: "1000000000" });
    fs.mkdirSync(`${t.B.stateFile}.tmp`);                             // the atomic temp file cannot be written
    t.B.record({ status: "EXECUTED_PROFIT_CAPTURED", gasWei: 10n ** 14n, hypeUsd: 40 });
    assert.equal(fs.existsSync(t.journal.file), true);
    assert.match(String(t.B.tripped), /could not be recorded durably/);
    assert.equal(t.B.canBroadcast().ok, false);
  });

  test("the global v2.5 kill switch blocks v3 as an extra gate", () => {
    const d = tmp("global");
    const globalHalt = path.join(d, "v25", "HALT");
    fs.mkdirSync(path.dirname(globalHalt), { recursive: true });
    const B = new FastBreaker({ maxConsecutiveReverts: 3, maxDailyGasWei: 10n ** 18n, haltFile: path.join(d, "HALT"), stateFile: path.join(d, "breaker_state.json") });
    B.extraHaltFiles = [globalHalt];
    assert.equal(B.canBroadcast().ok, true);
    fs.writeFileSync(globalHalt, "stop everything\n");
    assert.match(B.canBroadcast().reason, /^GLOBAL_HALT_FILE_PRESENT/);
  });
});

// ---------------------------------------------------------------------------------------------------------------
describe("costing parity with the sealed chooseBest", () => {
  test("gas limit, bid, on-chain floor, net and every gate match row for row", async () => {
    const chain = makeChain();
    const config = loadConfig(benchEnv());
    let gas = 350_000n;
    let failEstimate = false;
    const rpc = {
      call: async (m, p) => {
        if (m === "eth_estimateGas") {
          if (failEstimate) throw new Error("execution reverted");
          return hex(gas);
        }
        return chain.handle(m, p).result;
      },
      batch: async (reqs) => reqs.map(([m, p]) => ({ ok: true, result: chain.handle(m, p).result })),
    };
    const fk = createFastKeeper({ rpc, config, artifact: ART, stateDir: tmp("cost"), extraHaltFiles: [], mirrorEnabled: false, log: quiet, poolsList: [] });
    prime(fk.state, chain);
    const gctx = await gasContextV3(rpc, config);
    const [lo, hi] = fk.state.pools;
    const call = { label: "$2500", ...v3ArbCall({ lo, hi }, 62_500_000_000_000_000_000n, 1n) };
    const fields = ["gasUnits", "gasLimit", "gasEstimated", "minProfit", "netUsd", "fits", "floorOk", "executable", "notExecutable", "priorityWei", "hypeUsd"];
    const pick = (r) => (r ? Object.fromEntries(fields.map((k) => [k, typeof r[k] === "bigint" ? r[k].toString() : r[k]])) : null);
    const cases = [
      { name: "executable", profit: 25_000_000n, px: { HYPE: 40 } },
      { name: "below min profit", profit: 300_000n, px: { HYPE: 40 } },
      { name: "estimate failed", profit: 25_000_000n, px: { HYPE: 40 }, failEstimate: true },
      { name: "gas above the small-block cap", profit: 25_000_000n, px: { HYPE: 40 }, gas: 2_600_000n },
      { name: "no HYPE price", profit: 25_000_000n, px: {} },
    ];
    for (const c of cases) {
      gas = c.gas ?? 350_000n;
      failEstimate = Boolean(c.failEstimate);
      const px = fk.keeper.pricer(c.px);
      const sim = { ok: true, profit: c.profit };
      const sealed = (await fk.keeper.chooseBest([{ ...call, sim }], gctx, px)).best;
      const mine = fk.costRow(call, sim, failEstimate ? { ok: false } : { ok: true, gas }, gctx, px);
      assert.deepEqual(pick(mine), pick(sealed), c.name);
      assert.deepEqual(mine.bid, sealed.bid, `${c.name}: bid`);
    }
  });
});

// ---------------------------------------------------------------------------------------------------------------
describe("ROUND-TRIP BENCHMARK: sealed v2.5 scan vs v3 scan on the same simulated chain (audit items 2, 3, 7)", () => {
  async function bench(env, chainOpts = {}) {
    const chain = makeChain(chainOpts);
    const wave = waveTransport(chain);
    const config = loadConfig(benchEnv(env));
    const mids = { HYPE: 40 };
    const realFetch = globalThis.fetch;
    globalThis.fetch = wave.fetchImpl;                               // the sealed makeRpc client uses the global fetch
    try {
      // v2.5: the sealed keeper and its own scanOnce
      const dS = tmp("bench-sealed");
      const rpcS = makeRpc("https://bench.example/KEY", { retries: 0 });
      const sealed = createKeeper({ rpc: rpcS, config, artifact: ART, mids: async () => mids, stateDir: dS, borrowerCachePath: path.join(dS, "b.json"), morphoCachePath: path.join(dS, "m.json"), log: quiet, poolsList: [] });
      prime(sealed.state, chain);
      await hasMulticall3(rpcS);
      wave.reset();
      const evS = await sealed.scanOnce();
      const sealedStats = { ...wave.stats };
      // v3: the same chain, the same client type, the header from newHeads
      const dV = tmp("bench-v3");
      const tracker = createHeadTracker();
      const fk = createFastKeeper({ rpc: makeRpc("https://bench.example/KEY", { retries: 0 }), headTracker: tracker, config, artifact: ART, mids: { value: () => mids }, stateDir: dV, extraHaltFiles: [], mirrorEnabled: false, log: quiet, poolsList: [] });
      prime(fk.state, chain);
      await hasMulticall3(fk.scanRpc);
      tracker.update(headFromBlock(chain.block()));
      wave.reset();
      const evV = await fk.scanOnce();
      const v3Stats = { ...wave.stats };
      return { evS, evV, sealedStats, v3Stats, chain };
    } finally {
      globalThis.fetch = realFetch;
    }
  }

  test("an executable 2-hop: v2.5 needs >= 5 sequential round trips, v3 needs 2, and v3 sizes at least as well", async (t) => {
    const { evS, evV, sealedStats, v3Stats, chain } = await bench({});
    t.diagnostic(`v2.5: ${sealedStats.waves} waves, ${sealedStats.posts} POSTs, ${sealedStats.requests} requests | v3: ${v3Stats.waves} waves, ${v3Stats.posts} POSTs, ${v3Stats.requests} requests`);
    assert.ok(sealedStats.waves >= 5, `v2.5 ${sealedStats.waves} waves`);
    assert.ok(v3Stats.waves <= 2, `v3 ${v3Stats.waves} waves`);
    assert.equal(evV.latency.headServed, true, "the gas context came from newHeads");
    assert.equal(evV.latency.sizing.roundTrips, 2);
    assert.equal(evV.latency.rpcRequests, 2, "one Multicall3 eth_call + one verification batch");
    assert.equal(evV.mode, V3_MODE_DRY_VIRTUAL);
    assert.equal(evS.arbOpportunity.executable, true);
    assert.equal(evV.arbOpportunity.executable, true);
    assert.ok(evV.arbOpportunity.netUsd >= evS.arbOpportunity.netUsd - 0.01, `v3 net $${evV.arbOpportunity.netUsd} vs v2.5 $${evS.arbOpportunity.netUsd}`);
    assert.equal(evV.executionResult.status, "DRY_RUN_NOT_ARMED");
    assert.equal(chain.sent.length, 0, "dry run: nothing was ever broadcast");
    assert.ok(!v3Stats.methods.includes("eth_getBlockByNumber"), "no eth_getBlockByNumber on the v3 scan path");
  });

  test("nothing executable (both stages searched): v2.5 needs >= 8 round trips, v3 still 2", async (t) => {
    const { evS, evV, sealedStats, v3Stats } = await bench({ APEX_MIN_PROFIT_USD: "100000" });
    t.diagnostic(`v2.5: ${sealedStats.waves} waves / ${sealedStats.requests} requests | v3: ${v3Stats.waves} waves / ${v3Stats.requests} requests`);
    assert.ok(sealedStats.waves >= 8, `v2.5 ${sealedStats.waves} waves`);
    assert.ok(v3Stats.waves <= 2, `v3 ${v3Stats.waves} waves`);
    assert.equal(evS.arbOpportunity.executable, false);
    assert.equal(evV.arbOpportunity.executable, false);
    assert.match(evV.arbOpportunity.notExecutable, /MIN_PROFIT/, "the sealed notExecutableReason: no bid can leave the minimum profit");
    assert.equal(evV.arbOpportunity.notExecutable, evS.arbOpportunity.notExecutable);
    assert.ok(evV.latency.sizing.local.some((r) => r.kind === "TRIANGLE_MORPHO_FLASH"), "3-hop routes ride in the same single verification batch");
  });

  test("a hung allMids never stalls a scan (no prices = nothing executable, fail closed)", async () => {
    const chain = makeChain();
    const wave = waveTransport(chain);
    const config = loadConfig(benchEnv());
    const mids = createSnapshotRefresher({ name: "allMids", load: () => new Promise(() => {}) });
    mids.refresh();
    const tracker = createHeadTracker();
    const fk = createFastKeeper({ rpc: makeFastRpc("https://bench.example", { fetchImpl: wave.fetchImpl }), headTracker: tracker, config, artifact: ART, mids, stateDir: tmp("hung"), extraHaltFiles: [], mirrorEnabled: false, log: quiet, poolsList: [] });
    prime(fk.state, chain);
    tracker.update(headFromBlock(chain.block()));
    const t0 = Date.now();
    const ev = await fk.scanOnce();
    assert.ok(Date.now() - t0 < 5_000);
    assert.equal(ev.usdPricesOk, false);
    assert.notEqual(ev.arbOpportunity?.executable, true);
  });

  test("WOOFi legs ride in the same batch while verified; an overdue hourly re-verification switches them off", async () => {
    const chain = makeChain({ gapBp: 0, woofiDiscountBp: 80 });
    const wave = waveTransport(chain);
    const config = loadConfig({ APEX_MORPHO_SCAN: "0", APEX_MAX_DAILY_GAS_HYPE: "5" });
    const tracker = createHeadTracker();
    const fk = createFastKeeper({ rpc: makeFastRpc("https://bench.example", { fetchImpl: wave.fetchImpl }), headTracker: tracker, config, artifact: ART, mids: { value: () => ({ HYPE: 40 }) }, stateDir: tmp("woofi"), extraHaltFiles: [], mirrorEnabled: false, log: quiet, poolsList: [] });
    prime(fk.state, chain);
    tracker.update(headFromBlock(chain.block()));
    fk.state.woofi = { ok: true, checkedAt: Date.now(), router: WOOFI.router, pool: WOOFI.pool };
    const fresh = await fk.scanOnce();
    assert.equal(fresh.woofi.live, true);
    assert.ok(fresh.woofi.routes >= 1);
    assert.ok(fresh.latency.sizing.local.some((r) => r.kind === "WOOFI_MORPHO_FLASH" && r.ok));
    assert.equal(fresh.arbOpportunity?.kind, "WOOFI_MORPHO_FLASH");
    fk.state.woofi = { ok: true, checkedAt: Date.now() - WOOFI_REVERIFY_MS - 1, router: WOOFI.router, pool: WOOFI.pool };
    const overdue = await fk.scanOnce();
    assert.equal(overdue.woofi.live, false);
    assert.match(overdue.woofi.reason, /WOOFI_REVERIFY_OVERDUE/);
    assert.ok(!overdue.latency.sizing.local.some((r) => r.kind === "WOOFI_MORPHO_FLASH"));
  });

  test("the hourly WOOFi re-verification runs in the background before it is due, never on the scan path", async () => {
    const config = loadConfig({});
    const fk = createFastKeeper({ rpc: { call: async () => null, batch: async () => [] }, config, artifact: ART, stateDir: tmp("prefetch"), extraHaltFiles: [], mirrorEnabled: false, log: quiet, poolsList: [] });
    let calls = 0;
    fk.keeper.checkWoofi = async () => { calls += 1; };
    fk.state.exec = { address: ethers.ZeroAddress, from: ethers.ZeroAddress, virtual: true };
    fk.state.woofi = { ok: true, checkedAt: Date.now() - 10 * 60_000 };
    assert.equal(await fk.prefetchWoofi(), false, "10 min old: not due");
    fk.state.woofi = { ok: true, checkedAt: Date.now() - (WOOFI_REVERIFY_MS - 4 * 60_000) };
    assert.equal(await fk.prefetchWoofi(), true, "inside the 5-minute prefetch window");
    fk.state.woofi = { ok: false, retry: true, checkedAt: Date.now() - 60_000 };
    assert.equal(await fk.prefetchWoofi(), true, "a failed check is retried after ~a minute");
    fk.state.woofi = { ok: false, mismatch: true, checkedAt: 0 };
    assert.equal(await fk.prefetchWoofi(), false, "an address-book mismatch is final");
    assert.equal(calls, 2);
  });
});

// ---------------------------------------------------------------------------------------------------------------
describe("ARMED end to end through the fast broadcast provider (audit items 5, 6, 9)", () => {
  function armedSetup(tag) {
    const chain = makeChain();
    const me = new ethers.Wallet(ethers.Wallet.createRandom().privateKey);   // a plain local Wallet (no provider)
    const EXEC = ethers.Wallet.createRandom().address;
    const TREASURY = ethers.Wallet.createRandom().address;
    const d = tmp(tag);
    const config = loadConfig(effectiveArmedEnv(benchEnv({
      APEX_MEV_LIVE_ARMED: "1", APEX_MEV_V3_LIVE_ARMED: "1", APEX_EXECUTOR_ADDRESS: EXEC, APEX_TREASURY_ADDRESS: TREASURY,
    })));
    const A = recordingFetch(chain, "A");
    const Bf = recordingFetch(chain, "B");
    const journal = createTxJournal(path.join(d, "v3_pending_tx.json"));
    const nonceCache = createNonceCache();
    const provider = createFastBroadcastProvider({
      endpoints: [makeFastRpc("https://a.example/KEY-A", { fetchImpl: A.fetchImpl }), makeFastRpc("https://b.example/KEY-B", { fetchImpl: Bf.fetchImpl })],
      journal, nonceCache, receiptPollMs: 1,
    });
    const scan = recordingFetch(chain, "scan");
    const tracker = createHeadTracker();
    const fk = createFastKeeper({
      rpc: makeFastRpc("https://scan.example/KEY-S", { fetchImpl: scan.fetchImpl }), headTracker: tracker, config, artifact: ART, signer: me, provider, journal,
      mids: { value: () => ({ HYPE: 40 }) }, stateDir: d, extraHaltFiles: [], watchImpl: fakeWatch, timers: manualTimers, log: quiet, poolsList: [],
    });
    prime(fk.state, chain, { exec: { address: EXEC, from: me.address, overrides: null, virtual: false } });
    fk.state.armed = true;
    journal.loadSync();
    fk.mirror.start();
    tracker.update(headFromBlock(chain.block()));
    return { chain, me, EXEC, TREASURY, config, A, B: Bf, scan, journal, nonceCache, provider, fk, tracker, d };
  }
  const presendPosts = (posts) => posts.filter((p) => Array.isArray(p.body) && p.body.some((b) => b.method === "eth_getBalance"));

  test("one pre-send round trip, journal on disk before ANY endpoint sees the tx, parallel broadcast, charged by hash", async () => {
    const s = armedSetup("armed1");
    const journalAtSend = [];
    s.chain.onSend = (raw, h) => {
      journalAtSend.push(fs.existsSync(s.journal.file) && JSON.parse(fs.readFileSync(s.journal.file, "utf-8")).hash === lc(h));
    };
    const ev = await s.fk.scanOnce();
    assert.equal(ev.mode, V3_MODE_ARMED);
    assert.equal(ev.executionResult.status, "EXECUTED_PROFIT_CAPTURED", JSON.stringify(ev.executionResult));
    const h = ev.executionResult.txHash;
    // the signed transaction
    assert.equal(s.chain.sent.length, 1);
    const tx = s.chain.sent[0].tx;
    assert.equal(tx.chainId, 999n);
    assert.equal(tx.nonce, 7);
    assert.equal(lc(tx.to), lc(s.EXEC));
    assert.equal(lc(tx.from), lc(s.me.address));
    assert.ok(tx.gasLimit <= 2_900_000n);
    assert.ok(["executeV3FlashArb", "executeMorphoFlashArb"].includes(EXEC_IFACE.parseTransaction({ data: tx.data }).name));
    // both endpoints received the identical bytes, and the durable record existed first every time
    const sends = (posts) => posts.flatMap((p) => (Array.isArray(p.body) ? p.body : [p.body])).filter((b) => b.method === "eth_sendRawTransaction");
    assert.equal(sends(s.A.posts).length, 1);
    assert.equal(sends(s.B.posts).length, 1);
    assert.equal(sends(s.A.posts)[0].params[0], sends(s.B.posts)[0].params[0]);
    assert.deepEqual(journalAtSend, [true, true]);
    // ONE pre-send POST: head, both counts (cold cache), balance and the re-simulation together
    const pre = presendPosts(s.A.posts);
    assert.equal(pre.length, 1);
    assert.deepEqual(pre[0].body.map((b) => b.method).sort(), ["eth_call", "eth_getBalance", "eth_getBlockByNumber", "eth_getTransactionCount", "eth_getTransactionCount"].sort());
    assert.equal(sends(s.scan.posts).length, 0, "the scan endpoint never broadcasts");
    // charged once by hash; the record removed after the charge; the nonce advanced in memory
    assert.equal(s.fk.breaker.chargedTx.includes(lc(h)), true);
    assert.ok(s.fk.breaker.dailyGasWei > 0n);
    assert.equal(fs.existsSync(s.journal.file), false);
    assert.equal(s.nonceCache.get(s.me.address), 8);
    assert.equal(s.fk.breaker.canBroadcast().ok, true);
  });

  test("the next send reads ONE nonce count (pending) and serves latest from memory", async () => {
    const s = armedSetup("armed2");
    await s.fk.scanOnce();
    s.A.posts.length = 0;
    s.chain.number += 1;
    s.tracker.update(headFromBlock(s.chain.block()));
    const ev = await s.fk.scanOnce();
    assert.equal(ev.executionResult.status, "EXECUTED_PROFIT_CAPTURED");
    const pre = presendPosts(s.A.posts);
    assert.equal(pre.length, 1);
    const counts = pre[0].body.filter((b) => b.method === "eth_getTransactionCount").map((b) => b.params[1]);
    assert.deepEqual(counts, ["pending"]);
    assert.equal(s.chain.sent[1].tx.nonce, 8);
    assert.ok(s.provider.stats().nonceHits >= 1);
  });

  test("an unreconciled journal record refuses every send until it reconciles on chain (receipt, charged once)", async () => {
    const s = armedSetup("armed3");
    // a crash left a record whose transaction was in fact mined
    const prior = await s.me.signTransaction({ type: 2, chainId: 999, nonce: 7, to: s.EXEC, gasLimit: 400_000n, maxFeePerGas: 10n ** 9n, maxPriorityFeePerGas: 1n, value: 0n, data: "0x" });
    const priorHash = ethers.keccak256(prior);
    s.chain.handle("eth_sendRawTransaction", [prior]);
    fs.writeFileSync(s.journal.file, JSON.stringify({ schema: "APEX_MEV_V3_PENDING_TX_V1", hash: lc(priorHash), nonce: 7, from: s.me.address, gasLimit: "400000", maxFeePerGas: String(10n ** 9n) }));
    s.journal.loadSync();
    const blocked = await s.fk.scanOnce();
    assert.equal(blocked.executionResult.status, "BREAKER_BLOCKED");
    assert.match(blocked.executionResult.reason, /^PENDING_TX_UNRECONCILED/);
    assert.equal(s.chain.sent.length, 1, "nothing new was sent");
    const r = await s.fk.reconcileJournal();
    assert.equal(r.ok, true);
    assert.equal(r.resolved, "RECEIPT");
    assert.equal(s.fk.breaker.chargedTx.includes(lc(priorHash)), true);
    assert.equal((await s.fk.reconcileJournal()).pending, false);
    const after = await s.fk.scanOnce();
    assert.equal(after.executionResult.status, "EXECUTED_PROFIT_CAPTURED");
    assert.equal(s.chain.sent[1].tx.nonce, 8);
  });

  test("init refuses to arm without a cold treasury, or with the operator as treasury", async () => {
    const s = armedSetup("armed4");
    const noTreasury = createFastKeeper({ rpc: { call: async () => null, batch: async () => [] }, config: { ...s.config, treasury: "" }, artifact: ART, signer: s.me, provider: s.provider, journal: s.journal, stateDir: tmp("nt"), extraHaltFiles: [], watchImpl: fakeWatch, timers: manualTimers, log: quiet, poolsList: [] });
    await assert.rejects(noTreasury.init(), /APEX_TREASURY_ADDRESS/);
    const hotTreasury = createFastKeeper({ rpc: { call: async () => null, batch: async () => [] }, config: { ...s.config, treasury: s.me.address }, artifact: ART, signer: s.me, provider: s.provider, journal: s.journal, stateDir: tmp("ht"), extraHaltFiles: [], watchImpl: fakeWatch, timers: manualTimers, log: quiet, poolsList: [] });
    await assert.rejects(hotTreasury.init(), /cold wallet/);
    const noProvider = createFastKeeper({ rpc: { call: async () => null, batch: async () => [] }, config: s.config, artifact: ART, signer: s.me, stateDir: tmp("np"), extraHaltFiles: [], watchImpl: fakeWatch, timers: manualTimers, log: quiet, poolsList: [] });
    await assert.rejects(noProvider.init(), /fast broadcast provider/);
    // an HD wallet (or any non-Wallet signer) would make the sealed path send through its own provider: refused
    const hd = ethers.Wallet.createRandom();
    const notWallet = createFastKeeper({ rpc: { call: async () => null, batch: async () => [] }, config: s.config, artifact: ART, signer: hd, provider: s.provider, journal: s.journal, stateDir: tmp("hd"), extraHaltFiles: [], watchImpl: fakeWatch, timers: manualTimers, log: quiet, poolsList: [] });
    await assert.rejects(notWallet.init(), /local ethers\.Wallet/);
  });

  test("armed preflight refuses when an armed v2.5 keeper is active or status is corrupt (P1-2 mutual exclusion)", async () => {
    const dir = tmp("coarm");
    const statusFile = path.join(dir, "keeper_status.json");
    const t0 = 1_700_000_000_000;
    const baseEnv = {
      APEX_MEV_LIVE_ARMED: "1",
      APEX_MEV_V3_LIVE_ARMED: "1",
      APEX_EXECUTOR_ADDRESS: "0x1111111111111111111111111111111111111111",
      APEX_TREASURY_ADDRESS: "0x2222222222222222222222222222222222222222",
    };
    const common = { env: baseEnv, urls: ["https://rpc.example.com"], wsUrl: "wss://ws.example.com", v25StatusFile: statusFile, now: () => t0 };
    assert.equal(v3ArmPreflight(common).ok, true, "missing v2.5 status allows armed v3");

    fs.writeFileSync(statusFile, JSON.stringify({ mode: "LIVE_ARMED_ATOMIC", asOfUtc: new Date(t0 - 15_000).toISOString() }));
    const active = v3ArmPreflight(common);
    assert.equal(active.ok, false);
    assert.match(active.problems.join(" "), /v2\.5 armed keeper appears active/);

    fs.writeFileSync(statusFile, "{corrupt json");
    const corrupt = v3ArmPreflight(common);
    assert.equal(corrupt.ok, false);
    assert.match(corrupt.problems.join(" "), /unreadable\/corrupt/);

    fs.writeFileSync(statusFile, JSON.stringify({ mode: "DRY_RUN_WS_KEEPER", asOfUtc: new Date(t0 - 5_000).toISOString() }));
    assert.equal(v3ArmPreflight(common).ok, true, "dry-run v2.5 does not block armed v3");

    fs.writeFileSync(statusFile, JSON.stringify({ mode: "LIVE_ARMED_ATOMIC", asOfUtc: new Date(t0 - 10 * 60_000).toISOString() }));
    assert.equal(v3ArmPreflight(common).ok, true, "stale (>5m) v2.5 status does not block armed v3");
  });
});
