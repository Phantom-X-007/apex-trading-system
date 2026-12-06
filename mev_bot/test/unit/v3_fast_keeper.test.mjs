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
import { Breaker, loadConfig, createKeeper, virtualExecutorOverrides, v3ArbCall, WOOFI_REVERIFY_MS, priorityBid, usdToRaw, usdToRawCeil } from "../../keeper_engine.mjs";
import { TOKENS, IFACE, WOOFI, MORPHO_BLUE, MULTICALL3, makeRpc, hasMulticall3, loadArtifact } from "../../hyperevm_common.mjs";
import { AsyncLocalStorage } from "node:async_hooks";
import {
  loadV3Config, effectiveArmedEnv, v3ArmPreflight, BreakerMirror, FastBreaker, createFastKeeper, gasContextV3, assertSameBreakerPolicy,
  arbBreakerOptions, V3_MODE_DRY_VIRTUAL, V3_MODE_ARMED, DEFAULT_EXTRA_HALT_FILES, GLOBAL_HALT_FILE, SIGNER_LOCK_DIR, DEFAULT_GAS_FLOOR_WEI,
  acquireSignerLock, signerLockPath, createGasTelemetry, buildCancelNonceTx, scopedConfig, fullCloseCalls, registerExtraTokens,
  v25ArmedConflict, isChecksumHexAddr, extraTokenProblem, verifyExtraTokenDecimals,
} from "../../v3/v3_fast_keeper.mjs";
import { evaluateGasFloor } from "../../../deploy/fleet_supervisor.mjs";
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
  test("lock 28/28 verifies (v3 sealed too, Wave 67 D3), the kit holds only sealed modules, and no v2.5 module imports v3", async () => {
    const { SEALED_FILES, verifyLaunchLock } = await import("../../verify_launch_lock.mjs");
    const r = verifyLaunchLock({});
    assert.equal(r.ok, true, r.errors.join("; "));
    assert.equal(r.checkedFiles, 28);
    const kit = path.resolve(path.dirname(new URL(import.meta.url).pathname.replace(/^\/([A-Za-z]:)/, "$1")), "..", "..");
    const rootModules = fs.readdirSync(kit).filter((x) => x.endsWith(".mjs"));
    assert.deepEqual(rootModules.filter((f) => !SEALED_FILES.includes(`mev_bot/${f}`)), [], "v3 lives in mev_bot/v3/, never at the sealed root");
    assert.deepEqual(fs.readdirSync(path.join(kit, "v3")).sort(), ["atom_oev_solver.mjs", "deploy_v3_and_atom.mjs", "v3_fast_keeper.mjs", "v3_fast_rpc.mjs", "v3_felix_ws_keeper.mjs", "v3_local_sizer.mjs", "verify_v3_seal.mjs"]);
    for (const f of SEALED_FILES.filter((x) => x.endsWith(".mjs") && !x.startsWith("mev_bot/v3/"))) {   // the v2.5 modules
      const src = fs.readFileSync(path.join(kit, "..", f), "utf-8");
      // an import (static or dynamic) of a v3 module; the verifier names the v3 files as sealed data, which is not a dependency
      assert.doesNotMatch(src, /(?:\bfrom\s*|\bimport\s*\(?\s*)["'`][^"'`]*(?:v3\/|v3_fast_|v3_felix_|v3_local_sizer|atom_oev_solver)/, `${f} must not depend on v3`);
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
      v25StatusFile: path.join(d, "no_v25_keeper_status.json"),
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

// ---------------------------------------------------------------------------------------------------------------
// Wave 58 PR-B1: v3 hardening (unsealed v3 files only; the launch lock stays 18/18)
// ---------------------------------------------------------------------------------------------------------------
describe("W58 [P0] fleet GLOBAL_HALT and per-send v2.5 mutual exclusion", () => {
  test("state/paper/GLOBAL_HALT is a default extra HALT of v3 (beside the v2.5 kill switch) and blocks a send", () => {
    assert.ok(DEFAULT_EXTRA_HALT_FILES.includes(GLOBAL_HALT_FILE));
    assert.ok(DEFAULT_EXTRA_HALT_FILES.includes(path.join(SIGNER_LOCK_DIR, "GLOBAL_HALT")), "the fleet supervisor / Telegram /halt all file");
    const d = tmp("fleet-halt");
    const B = new FastBreaker({ maxConsecutiveReverts: 3, maxDailyGasWei: 10n ** 18n, haltFile: path.join(d, "HALT"), stateFile: path.join(d, "breaker_state.json") });
    B.extraHaltFiles = [path.join(d, "GLOBAL_HALT")];
    assert.equal(B.canBroadcast().ok, true);
    fs.writeFileSync(path.join(d, "GLOBAL_HALT"), "halt all\n");
    assert.match(B.canBroadcast().reason, /^GLOBAL_HALT_FILE_PRESENT: .*GLOBAL_HALT/);
  });

  test("armed: an armed v2.5 that (re)starts AFTER v3 armed refuses the very next send; disarmed v3 never reads it", () => {
    const d = tmp("v25-per-send");
    const statusFile = path.join(d, "keeper_status.json");
    let t = 1_700_000_000_000;
    const armedCfg = loadConfig(effectiveArmedEnv(benchEnv({ APEX_MEV_LIVE_ARMED: "1", APEX_MEV_V3_LIVE_ARMED: "1", APEX_EXECUTOR_ADDRESS: ethers.Wallet.createRandom().address })));
    const mk = (config, tag) => createFastKeeper({ rpc: { call: async () => null, batch: async () => [] }, config, artifact: ART, stateDir: tmp(tag), extraHaltFiles: [], mirrorEnabled: false, log: quiet, poolsList: [], v25StatusFile: statusFile, now: () => t });
    const armed = mk(armedCfg, "a");
    const dry = mk(loadConfig(benchEnv()), "d");
    assert.equal(armed.breaker.canBroadcast().ok, true, "no v2.5 status: allowed");
    fs.writeFileSync(statusFile, JSON.stringify({ mode: "LIVE_ARMED_ATOMIC", asOfUtc: new Date(t - 2_000).toISOString() }));   // PM2 restarted v2.5
    const r = armed.breaker.canBroadcast();
    assert.equal(r.ok, false);
    assert.match(r.reason, /^V25_ARMED_CONFLICT: v2\.5 armed keeper appears active/);
    assert.equal(dry.breaker.v25Conflict, null, "the dry run does not gate on v2.5");
    fs.writeFileSync(statusFile, "{corrupt");
    assert.match(armed.breaker.canBroadcast().reason, /unreadable\/corrupt/, "unreadable v2.5 status: fail closed");
    fs.writeFileSync(statusFile, JSON.stringify({ mode: "LIVE_ARMED_ATOMIC", asOfUtc: new Date(t).toISOString() }));
    t += 6 * 60_000;                                                                     // v2.5 stopped > 5 min ago
    assert.equal(armed.breaker.canBroadcast().ok, true);
  });
});

describe("W58 [P0] one signer per (chain, key): the exclusive OS lock", () => {
  const A = "0x00000000000000000000000000000000000000aA";
  test("atomic acquire, live holder refused, re-entrant for its own pid, released only by its owner", () => {
    const dir = tmp("lock");
    const a = acquireSignerLock({ address: A, dir, pid: 111, isAlive: () => true });
    assert.equal(a.ok, true);
    assert.equal(a.file, signerLockPath(999, A, dir));
    assert.match(path.basename(a.file), /^\.signer_lock_999_0x0{38}aa\.lock$/);
    assert.equal(JSON.parse(fs.readFileSync(a.file, "utf-8")).pid, 111);
    const b = acquireSignerLock({ address: A.toLowerCase(), dir, pid: 222, isAlive: () => true });
    assert.equal(b.ok, false);
    assert.match(b.reason, /^SIGNER_LOCK_HELD: pid 111/);
    assert.equal(acquireSignerLock({ address: A, dir, pid: 111, isAlive: () => true }).ok, true, "re-entrant");
    assert.equal(acquireSignerLock({ chainId: 1, address: A, dir, pid: 222, isAlive: () => true }).ok, true, "another chain is another lock");
    b.release?.();
    assert.equal(fs.existsSync(a.file), true, "a non-owner cannot release it");
    a.release();
    assert.equal(fs.existsSync(a.file), false);
    assert.deepEqual(fs.readdirSync(dir).filter((f) => f.includes(".tmp") || f.includes(".stale")), [], "no temp or stale files left");
  });

  test("a dead holder's lock is taken over; a corrupt lock fails closed; the real pid check sees this process alive", () => {
    const dir = tmp("lock-stale");
    acquireSignerLock({ address: A, dir, pid: 333, isAlive: () => true });
    const c = acquireSignerLock({ address: A, dir, pid: 444, isAlive: (p) => p !== 333 });
    assert.equal(c.ok, true);
    assert.equal(JSON.parse(fs.readFileSync(c.file, "utf-8")).pid, 444);
    fs.writeFileSync(c.file, "not json");
    const d = acquireSignerLock({ address: A, dir, pid: 555, isAlive: () => false });
    assert.equal(d.ok, false);
    assert.match(d.reason, /^SIGNER_LOCK_CORRUPT/);
    fs.rmSync(c.file);
    const mine = acquireSignerLock({ address: A, dir, pid: process.pid });
    assert.equal(mine.ok, true);
    const other = acquireSignerLock({ address: A, dir, pid: process.pid + 1 });
    assert.equal(other.ok, false, "this test process is alive: refused");
    mine.release();
  });

  test("armed init takes the lock before the sealed gates, refuses while another live signer holds it, and frees it on failure", async () => {
    const me = new ethers.Wallet(ethers.Wallet.createRandom().privateKey);
    const config = loadConfig(effectiveArmedEnv(benchEnv({
      APEX_MEV_LIVE_ARMED: "1", APEX_MEV_V3_LIVE_ARMED: "1", APEX_EXECUTOR_ADDRESS: ethers.Wallet.createRandom().address, APEX_TREASURY_ADDRESS: ethers.Wallet.createRandom().address,
    })));
    const d = tmp("lock-init");
    const mk = () => createFastKeeper({
      rpc: { call: async () => { throw new Error("sealed gate: rpc down"); }, batch: async () => [] }, config, artifact: ART, signer: me, provider: { broadcastTransaction() {} },
      journal: createTxJournal(path.join(d, "v3_pending_tx.json")), stateDir: d, extraHaltFiles: [], watchImpl: fakeWatch, timers: manualTimers, log: quiet, poolsList: [],
      v25StatusFile: null,
    });
    const lockFile = signerLockPath(999, me.address, d);
    fs.writeFileSync(lockFile, JSON.stringify({ pid: process.ppid }));                // a live sibling keeper (the test runner's parent)
    await assert.rejects(mk().init(), /SIGNER_LOCK_HELD/);
    fs.rmSync(lockFile);
    const fk = mk();
    await assert.rejects(fk.init());                                                      // the sealed gates fail on the dead rpc
    assert.equal(fs.existsSync(lockFile), false, "the lock is released when init fails");
  });
});

describe("W58 [P0] operator gas telemetry for the fleet supervisor's gas-floor watchdog", () => {
  test("exact wei, fresh timestamp, floor; the supervisor reads it exactly; stale or malformed is no reading (fail closed armed)", async () => {
    const A = ethers.Wallet.createRandom().address;
    let t = 5_000;
    let reply = hex(6n * 10n ** 17n);
    const g = createGasTelemetry({ rpc: { call: async (m, p) => (m === "eth_getBalance" && p[1] === "latest" ? reply : null) }, address: A, now: () => t });
    // the supervisor sees exactly what keeper_status.json carries (JSON round trip: undefined keys are absent), on our clock
    const sup = (f) => evaluateGasFloor({ gasAsset: "HYPE" }, JSON.parse(JSON.stringify(f)), { liveArmed: true, now: t });
    assert.equal(Object.hasOwn(JSON.parse(JSON.stringify(g.fields())), "operatorBalanceWei"), false, "no reading yet: no balance key at all");
    assert.equal(sup(g.fields()).status, "MISSING_TELEMETRY_FAIL_CLOSED");
    assert.equal(await g.refresh(), true);
    let f = g.fields();
    assert.equal(f.gasAsset, "HYPE");
    assert.equal(f.operatorBalanceWei, "600000000000000000");
    assert.equal(f.gasObservedAtMs, 5_000);
    assert.equal(f.gasFloorWei, DEFAULT_GAS_FLOOR_WEI.toString());
    assert.equal(f.gasFloorBreached, false);
    assert.equal(sup(f).status, "OK");
    assert.equal(sup(f).observed_base_units, "600000000000000000", "exact BigInt, no float rounding");
    reply = hex(4n * 10n ** 17n + 1n);
    await g.refresh();
    f = g.fields();
    assert.equal(f.gasFloorBreached, true);
    assert.equal(sup(f).status, "GAS_FLOOR_BREACHED");
    t += 31_000;
    f = g.fields();
    assert.equal(f.lastOperatorBalanceWei, "400000000000000001", "the last reading stays visible");
    assert.equal(f.operatorBalanceWei, undefined, "but a stale reading is not served to the supervisor (stricter than its own 180 s)");
    assert.equal(f.gas_balance_base_units, undefined);
    assert.equal(sup(f).status, "MISSING_TELEMETRY_FAIL_CLOSED");
    reply = "0xnot-hex";
    assert.equal(await g.refresh(), false);
    assert.equal(g.fields().gasError, "BALANCE_MALFORMED");
    const thrower = createGasTelemetry({ rpc: { call: () => { throw new Error("sync boom"); } }, address: A });
    assert.equal(await thrower.refresh(), false, "never rejects (it runs on a timer)");
    assert.equal(await createGasTelemetry({ rpc: null }).refresh(), false);
  });

  test("refresh() is single-flight: concurrent calls share one eth_getBalance; a slow read never lands after a fresher one", async () => {
    const pending = [];
    const rpc = { call: () => new Promise((resolve) => pending.push(resolve)) };
    let t = 1;
    const g = createGasTelemetry({ rpc, address: ethers.Wallet.createRandom().address, now: () => t });
    const p1 = g.refresh();
    const p2 = g.refresh();
    assert.equal(p1, p2, "the same in-flight read");
    await new Promise((r) => setImmediate(r));
    assert.equal(pending.length, 1);
    pending[0](hex(9n * 10n ** 17n));
    assert.deepEqual(await Promise.all([p1, p2]), [true, true]);
    t = 2;
    const p3 = g.refresh();
    assert.notEqual(p3, p1, "a new read once the first settled");
    await new Promise((r) => setImmediate(r));
    assert.equal(pending.length, 2);
    pending[1](hex(8n * 10n ** 17n));
    await p3;
    assert.equal(g.fields().operatorBalanceWei, "800000000000000000");
    assert.equal(g.fields().gasObservedAtMs, 2);
  });

  test("every scan writes keeper_status.json (the supervisor's file) with the gas fields", async () => {
    const chain = makeChain();
    const wave = waveTransport(chain);
    const tracker = createHeadTracker();
    const d = tmp("status-gas");
    const op = ethers.Wallet.createRandom().address;
    const fk = createFastKeeper({ rpc: makeFastRpc("https://bench.example", { fetchImpl: wave.fetchImpl }), headTracker: tracker, config: loadConfig(benchEnv()), artifact: ART, mids: { value: () => ({ HYPE: 40 }) }, stateDir: d, extraHaltFiles: [], mirrorEnabled: false, log: quiet, poolsList: [], operatorAddress: op });
    prime(fk.state, chain);
    tracker.update(headFromBlock(chain.block()));
    assert.equal(await fk.gas.refresh(), true);
    await fk.scanOnce();
    for (const name of ["keeper_status.json", "v3_keeper_status.json"]) {
      const st = JSON.parse(fs.readFileSync(path.join(d, name), "utf-8"));
      assert.equal(st.gasAsset, "HYPE");
      assert.equal(st.operatorBalanceWei, BigInt(chain.balance).toString());
      assert.equal(st.gas_balance_base_units, BigInt(chain.balance).toString());
      assert.equal(typeof st.gasObservedAtMs, "number");
      assert.equal(st.gasFloorWei, "500000000000000000");
      const verdict = evaluateGasFloor({ gasAsset: "HYPE" }, st, { liveArmed: true });   // the live supervisor, real clock
      assert.equal(verdict.observed_base_units, BigInt(chain.balance).toString());
      assert.ok(["OK", "GAS_FLOOR_BREACHED"].includes(verdict.status), verdict.status);
    }
  });
});

describe("W58 [P1] cross-stage priority, parallel liquidation planning, Aave v3.3+ full close", () => {
  test("scopedConfig: the floor only rises, only inside its scope; planOff only stops the scoped stage", async () => {
    const scope = new AsyncLocalStorage();
    const base = { minProfitUsd: 0.5, liqMaxBorrowers: 5, other: 7 };
    const c = scopedConfig(base, scope);
    const scan = { floorUsd: null };
    assert.equal(c.minProfitUsd, 0.5);
    await scope.run({ scan }, async () => {
      assert.equal(c.minProfitUsd, 0.5);
      scan.floorUsd = 12;
      await new Promise((r) => setImmediate(r));
      assert.equal(c.minProfitUsd, 12, "raised across an await");
      scan.floorUsd = 0.1;
      assert.equal(c.minProfitUsd, 0.5, "never lowered below the base");
      assert.equal(c.liqMaxBorrowers, 5);
      await scope.run({ scan, planOff: true }, async () => assert.equal(c.liqMaxBorrowers, 0));
    });
    assert.equal(c.minProfitUsd, 0.5, "nothing leaks outside the scope");
    assert.equal(c.other, 7);
    assert.equal(scopedConfig(base, scope, 2).minProfitUsd, 2, "APEX_V3_MIN_PROFIT_USD replaces the base");
  });

  test("fullCloseCalls: one FULL variant per source/route/pair from the sealed 100% / 50% cover, only for eligible targets", () => {
    const debt = 1_234_567_891n;
    const mkCall = (pct, src, cover) => ({ label: `${pct}@${src}`, fn: "executeAaveLiquidation", args: [{ debtAsset: USDC, collateralAsset: W, borrower: "0xb", debtToCover: cover, minProfit: 1n }], profitToken: USDC });
    const calls = [
      mkCall("100.0%", "hyperlend/r0", (debt * 1_000_000n * 999n) / 1_000_000_000n),
      mkCall("50.0%", "hyperlend/r0", (debt * 500_000n * 999n) / 1_000_000_000n),
      mkCall("50.0%", "morpho/r1", (debt * 500_000n * 999n) / 1_000_000_000n),
      mkCall("20.0%", "hyperlend/r2", 1n),
    ];
    const deep = fullCloseCalls(calls, { healthFactor: 9n * 10n ** 17n, debtBase: 50_000n * 10n ** 8n });
    assert.deepEqual(deep.map((c) => c.label), ["FULL@hyperlend/r0", "FULL@morpho/r1"]);
    for (const c of deep) {
      assert.ok(c.args[0].debtToCover > (debt * 1001n) / 1000n, "covers the whole debt plus accrual margin");
      assert.ok(c.args[0].debtToCover <= (debt * 1001n) / 1000n + 5n);
      assert.equal(c.args[0].borrower, "0xb");
    }
    assert.equal(fullCloseCalls(calls, { healthFactor: 97n * 10n ** 16n, debtBase: 1_500n * 10n ** 8n }).length, 2, "small position (< $2,000)");
    assert.equal(fullCloseCalls(calls, { healthFactor: 97n * 10n ** 16n, debtBase: 50_000n * 10n ** 8n }).length, 0, "large and HF >= 0.95: 50% stands");
    assert.equal(fullCloseCalls([{ label: "100.0%@x", fn: "executeV3FlashArb", args: [{}] }], { healthFactor: 0n, debtBase: 1n }).length, 0);
  });

  function priorityRig(liqNet) {
    const chain = makeChain();
    const wave = waveTransport(chain);
    const tracker = createHeadTracker();
    const fk = createFastKeeper({ rpc: makeFastRpc("https://bench.example", { fetchImpl: wave.fetchImpl }), headTracker: tracker, config: loadConfig(benchEnv()), artifact: ART, mids: { value: () => ({ HYPE: 40 }) }, stateDir: tmp("prio"), extraHaltFiles: [], mirrorEnabled: false, log: quiet, poolsList: [] });
    prime(fk.state, chain);
    tracker.update(headFromBlock(chain.block()));
    const borrowers = [1, 2, 3, 4, 5, 6].map(() => ethers.Wallet.createRandom().address);
    for (const b of borrowers) fk.state.borrowerHealth.set(b, { user: b, healthFactor: 9n * 10n ** 17n, debtBase: 1_500n * 10n ** 8n });
    const rig = { fk, sends: [], planned: [], inFlight: 0, peak: 0, planFloors: [] };
    fk.keeper.scanLiquidations = async () => ({ activeBorrowers: 6, liquidatable: borrowers.map((b) => ({ borrower: b, hf: 0.9, debtUsd: 1500 })), closest: null, opportunity: null, execution: null });
    fk.keeper.planLiquidation = async (t) => {
      rig.inFlight += 1;
      rig.peak = Math.max(rig.peak, rig.inFlight);
      await new Promise((r) => setTimeout(r, 5));
      rig.inFlight -= 1;
      return { calls: [{ label: "100.0%@hyperlend/r0", fn: "executeAaveLiquidation", args: [{ debtAsset: USDC, collateralAsset: W, borrower: t.user, debtToCover: 1_498_500_000n, minProfit: 1n }], profitToken: USDC }], reason: null };
    };
    fk.keeper.chooseBest = async (calls) => {
      rig.planFloors.push(fk.config.minProfitUsd);                // what the sealed planBid / notExecutableReason would read
      rig.planned.push(...calls.map((c) => c.label));
      const i = borrowers.indexOf(calls[0].args[0].borrower);
      const row = { ...calls.at(-1), profitUsd: liqNet + i + 1, netUsd: liqNet + i, gasUnits: 500_000n, executable: true, notExecutable: null, bid: null };
      return { best: row, bestExecutable: row, bestPriced: row, tried: [] };
    };
    fk.keeper.maybeExecute = async (row) => {
      const floor = fk.config.minProfitUsd;                    // what the sealed maybeExecute would read right now
      rig.sends.push({ kind: row.fn === "executeAaveLiquidation" ? "liq" : "arb", floor, net: row.netUsd, label: row.label });
      if (row.netUsd < floor) return { status: "SKIP_BELOW_MIN_PROFIT", netUsd: row.netUsd };
      return { status: "EXECUTED_PROFIT_CAPTURED", txHash: `0x${"ab".repeat(32)}` };
    };
    return rig;
  }

  test("a $1,000 liquidation beats a small arb: ranked BEFORE the slot, the arb is outranked; 5 borrowers planned 4 at a time with full-close variants", async () => {
    const rig = priorityRig(1_000);
    const ev = await rig.fk.scanOnce();
    const arbNet = ev.priority.arbFloorUsd;
    assert.ok(arbNet > 0.5 && arbNet < 1_000, `a verified executable arb exists ($${arbNet})`);
    assert.equal(ev.arbOpportunity.executable, true);
    assert.equal(rig.sends.length, 1, "exactly one send: the liquidation (the arb never claimed the slot)");
    assert.equal(rig.sends[0].kind, "liq");
    assert.equal(rig.sends[0].floor, arbNet, "the liquidation was checked against the arb's verified net");
    assert.equal(rig.sends[0].net, 1_004, "the best NET of the APEX_LIQ_MAX_BORROWERS=5 planned (the 6th is beyond the sealed cap), not the first");
    assert.equal(rig.sends[0].label, "FULL@hyperlend/r0", "HF 0.9: the full-close variant is the planned best");
    assert.equal(ev.executionResult.status, "EXECUTED_PROFIT_CAPTURED");
    assert.equal(ev.liquidationOpportunity.fullClose, true);
    assert.equal(rig.peak, 4, "bounded parallel planning (APEX_V3_PLAN_CONCURRENCY=4)");
    assert.equal(rig.planned.filter((l) => l.startsWith("FULL@")).length, 5);
    const baseFloor = loadConfig(benchEnv()).minProfitUsd;     // the sealed APEX_MIN_PROFIT_USD default
    assert.ok(baseFloor < arbNet);
    assert.deepEqual([...new Set(rig.planFloors)], [baseFloor], "planning (bids, executability) runs at the base floor, never the arb floor");
  });

  test("a liquidation below the arb's net does not send; the arb is sent afterwards at the base floor", async () => {
    const rig = priorityRig(0);                                 // liquidation nets $0..$4
    const ev = await rig.fk.scanOnce();
    const arbNet = ev.priority.arbFloorUsd;
    assert.ok(arbNet > 4,`precondition: the arb nets more than every liquidation ($${arbNet})`);
    assert.deepEqual(rig.sends.map((x) => x.kind), ["liq", "arb"]);
    assert.equal(rig.sends[0].floor, arbNet);
    const baseFloor = loadConfig(benchEnv()).minProfitUsd;     // the sealed APEX_MIN_PROFIT_USD default
    assert.ok(baseFloor < arbNet);
    assert.equal(rig.sends[1].floor, baseFloor, "the raised floor never leaks into the arb's own send");
    assert.equal(ev.executionResult.status, "EXECUTED_PROFIT_CAPTURED");
  });
});

describe("W58 [P2] stuck-nonce replacement and owner-verified extra tokens / pools", () => {
  test("buildCancelNonceTx: unsigned 0-value self-transfer, both fees bumped >= 12.5%, never send-allowed by default", async () => {
    const w = new ethers.Wallet(ethers.Wallet.createRandom().privateKey);
    const { tx, sendAllowed } = buildCancelNonceTx({ from: w.address, nonce: 7, baseFeeWei: 100n, stuckMaxFeeWei: 10_000n, stuckPriorityWei: 1_000n, env: {} });
    assert.equal(sendAllowed, false);
    assert.equal(tx.to, w.address);
    assert.equal(tx.value, 0n);
    assert.equal(tx.nonce, 7);
    assert.equal(tx.gasLimit, 21_000n);
    assert.equal(tx.maxPriorityFeePerGas, 1_125n);
    assert.equal(tx.maxFeePerGas, 11_250n);
    assert.equal(buildCancelNonceTx({ from: w.address, nonce: 0, baseFeeWei: 1_000_000n, env: {} }).tx.maxFeePerGas, 2_000_001n, "2x base + priority when nothing is known");
    assert.equal(buildCancelNonceTx({ from: w.address, nonce: 0, baseFeeWei: 1n, env: { APEX_MEV_LIVE_ARMED: "1" } }).sendAllowed, false);
    assert.equal(buildCancelNonceTx({ from: w.address, nonce: 0, baseFeeWei: 1n, env: { APEX_MEV_LIVE_ARMED: "1", APEX_MEV_V3_LIVE_ARMED: "1" } }).sendAllowed, true);
    const parsed = ethers.Transaction.from(await w.signTransaction(tx));
    assert.equal(parsed.chainId, 999n);
    assert.equal(lc(parsed.from), lc(w.address));
    assert.throws(() => buildCancelNonceTx({ from: "0x1", nonce: 1, baseFeeWei: 1n }), /address/);
    assert.throws(() => buildCancelNonceTx({ from: w.address, nonce: -1, baseFeeWei: 1n }), /nonce/);
    const ok = { from: w.address, nonce: 1, baseFeeWei: 1n, env: {} };
    const bad = {
      zeroFrom: [{ from: ethers.ZeroAddress }, /from/], icapFrom: [{ from: ethers.getIcapAddress(w.address) }, /from/], lowercaseFrom: [{ from: w.address.toLowerCase() }, /from/],
      chain0: [{ chainId: 0 }, /chainId/], chainNeg: [{ chainId: -999 }, /chainId/], chainFloat: [{ chainId: 999.5 }, /chainId/], chainString: [{ chainId: "999" }, /chainId/],
      bumpLow: [{ bumpBps: 1_249 }, /bumpBps/], bumpTiny: [{ bumpBps: 10 }, /bumpBps/], bumpHigh: [{ bumpBps: 100_001 }, /bumpBps/], bumpFloat: [{ bumpBps: 1_250.5 }, /bumpBps/],
      baseNeg: [{ baseFeeWei: -1n }, /baseFeeWei/], baseFloat: [{ baseFeeWei: 1.5 }, /baseFeeWei/], stuckMaxNeg: [{ stuckMaxFeeWei: -5n }, /stuckMaxFeeWei/],
      stuckPrioNeg: [{ stuckPriorityWei: -1 }, /stuckPriorityWei/], minPrio0: [{ minPriorityWei: 0n }, /minPriorityWei/], baseString: [{ baseFeeWei: "100" }, /baseFeeWei/],
    };
    for (const [why, [o, re]] of Object.entries(bad)) assert.throws(() => buildCancelNonceTx({ ...ok, ...o }), re, why);
    assert.equal(buildCancelNonceTx({ ...ok, bumpBps: 100_000, stuckPriorityWei: 10n }).tx.maxPriorityFeePerGas, 110n, "the 10x upper bump bound is accepted");
  });

  test("extra tokens / pools come only from strict validated env JSON (EIP-55, non-zero, decimals 1-18, no clash) and default to none", () => {
    assert.deepEqual(loadV3Config({}).extraTokens, []);
    assert.deepEqual(loadV3Config({}).extraPools, []);
    assert.equal(loadV3Config({}).minProfitUsd, null, "the sealed APEX_MIN_PROFIT_USD stays the default");
    assert.equal(loadV3Config({}).wsSilentTimeoutMs, 15_000);
    const a1 = ethers.Wallet.createRandom().address;
    const a2 = ethers.Wallet.createRandom().address;
    const c = loadV3Config({
      APEX_V3_EXTRA_TOKENS: JSON.stringify([{ sym: "feUSD", address: a1, decimals: 18, usdPeg: 1 }, { sym: "wstHYPE", address: a2, decimals: 18 }]),
      APEX_V3_EXTRA_POOLS: JSON.stringify([{ label: "prjx_wstHYPE_WHYPE", dex: "projectx", address: a2 }]),
      APEX_V3_MIN_PROFIT_USD: "0.25",
    });
    assert.equal(c.extraTokens.length, 2);
    assert.equal(c.extraPools[0].dex, "projectx");
    assert.equal(c.minProfitUsd, 0.25);
    const flipOneLetter = (a) => {
      const i = [...a].findIndex((ch, j) => j > 1 && /[a-fA-F]/.test(ch));
      return a.slice(0, i) + (a[i] === a[i].toUpperCase() ? a[i].toLowerCase() : a[i].toUpperCase()) + a.slice(i + 1);
    };
    assert.equal(isChecksumHexAddr(flipOneLetter(a1)), false);
    const tok = (o) => JSON.stringify([{ sym: "NEW", address: a1, decimals: 18, ...o }]);
    const refused = {
      icap: tok({ address: ethers.getIcapAddress(a1) }),
      lowercase: tok({ address: a1.toLowerCase() }),
      badChecksum: tok({ address: flipOneLetter(a1) }),
      zero: tok({ address: ethers.ZeroAddress }),
      sealedSymbolAnyCase: tok({ sym: "whype" }),
      sealedAddress: tok({ address: TOKENS.WHYPE.address }),
      decimals0: tok({ decimals: 0 }),
      decimals19: tok({ decimals: 19 }),
      decimalsFloat: tok({ decimals: 6.5 }),
      decimalsString: tok({ decimals: "18" }),
      peg: tok({ usdPeg: 0.9 }),
      dupSymbolInList: JSON.stringify([{ sym: "dup", address: a1, decimals: 18 }, { sym: "DUP", address: a2, decimals: 18 }]),
      dupAddressInList: JSON.stringify([{ sym: "one", address: a1, decimals: 18 }, { sym: "two", address: a1, decimals: 18 }]),
      array: JSON.stringify([[a1]]),
      notJson: "{not json",
    };
    for (const [why, raw] of Object.entries(refused)) assert.throws(() => loadV3Config({ APEX_V3_EXTRA_TOKENS: raw }), /APEX_V3_EXTRA_TOKENS/, why);
    assert.equal(isChecksumHexAddr(a1), true);
    assert.equal(extraTokenProblem({ sym: "whype", address: a1, decimals: 18 }), "SYMBOL_COLLISION");
    assert.equal(extraTokenProblem({ sym: "X", address: TOKENS.USDC.address.toLowerCase(), decimals: 6 }), "ADDRESS_NOT_EIP55_NONZERO");
    assert.equal(extraTokenProblem({ sym: "X", address: TOKENS.USDC.address, decimals: 6 }), "ADDRESS_COLLISION");
    assert.throws(() => loadV3Config({ APEX_V3_EXTRA_POOLS: JSON.stringify([{ label: "x", dex: "projectx", address: a1.toLowerCase() }]) }), /APEX_V3_EXTRA_POOLS/);
    assert.throws(() => loadV3Config({ APEX_V3_EXTRA_POOLS: '[{"label":"x y","dex":"projectx","address":"' + a1 + '"}]' }), /APEX_V3_EXTRA_POOLS/);
    assert.throws(() => loadV3Config({ APEX_V3_MIN_PROFIT_USD: "0.001" }), /APEX_V3_MIN_PROFIT_USD/);
    assert.throws(() => loadV3Config({ APEX_V3_GAS_FLOOR_WEI: "0.5" }), /APEX_V3_GAS_FLOOR_WEI/);
    // registration re-validates against the live table: a clash throws (fail closed), the same entry twice is a no-op
    const tokens = { WHYPE: { address: TOKENS.WHYPE.address, decimals: 18, hlCoin: "HYPE" } };
    assert.deepEqual(registerExtraTokens(c.extraTokens, tokens), ["feUSD", "wstHYPE"]);
    assert.deepEqual(registerExtraTokens(c.extraTokens, tokens), [], "idempotent");
    assert.equal(tokens.feUSD.usdPeg, 1);
    assert.equal(tokens.wstHYPE.usdPeg, undefined, "no peg, no mid: an unpriced 3-hop intermediate");
    assert.throws(() => registerExtraTokens([{ sym: "Whype", address: ethers.Wallet.createRandom().address, decimals: 18 }], tokens), /SYMBOL_COLLISION/);
    assert.throws(() => registerExtraTokens([{ sym: "OTHER", address: a1, decimals: 18 }], tokens), /ADDRESS_COLLISION/);
    assert.throws(() => registerExtraTokens([{ sym: "feUSD", address: a1, decimals: 6 }], tokens), /SYMBOL_COLLISION/, "a changed entry is a clash, not a no-op");
    assert.equal(tokens.WHYPE.decimals, 18, "a sealed token is never replaced");
  });

  test("init verifies ERC20.decimals() on chain for every extra token BEFORE registering it: a mismatch refuses to start", async () => {
    const a1 = ethers.Wallet.createRandom().address;
    const a2 = ethers.Wallet.createRandom().address;
    const v3 = loadV3Config({ APEX_V3_EXTRA_TOKENS: JSON.stringify([{ sym: "feUSD", address: a1, decimals: 18, usdPeg: 1 }, { sym: "beHYPE", address: a2, decimals: 18 }]) });
    const onChain = new Map([[a1, 18], [a2, 6]]);                     // beHYPE misconfigured: 6 on chain, 18 in env
    const calls = [];
    const rpc = {
      call: async () => { throw new Error("sealed gates: offline"); },
      batch: async (reqs) => reqs.map(([m, [tx]]) => {
        calls.push(m);
        const to = ethers.getAddress(tx.to);
        return onChain.has(to) ? { ok: true, result: IFACE.erc20.encodeFunctionResult("decimals", [onChain.get(to)]) } : { ok: false, error: "no code" };
      }),
    };
    const tokenTable = {};
    const mk = () => createFastKeeper({ rpc, config: loadConfig(benchEnv()), v3, artifact: ART, stateDir: tmp("dec"), extraHaltFiles: [], mirrorEnabled: false, log: quiet, poolsList: [], tokenTable });
    await assert.rejects(mk().init(), /beHYPE: on-chain decimals\(\) 6 != configured 18: refusing to start/);
    assert.deepEqual(Object.keys(tokenTable), [], "nothing registered when any token mismatches");
    assert.deepEqual(calls, ["eth_call", "eth_call"], "one batch of decimals() reads");
    onChain.delete(a2);
    await assert.rejects(mk().init(), /beHYPE: on-chain decimals\(\) unreadable/);
    await assert.rejects(verifyExtraTokenDecimals({ batch: async () => { throw new Error("down"); } }, v3.extraTokens), /unreadable/);
    onChain.set(a2, 18);
    await mk().init().catch((e) => assert.doesNotMatch(e.message, /decimals/, "decimals match: init proceeds to the sealed gates"));
    assert.deepEqual(Object.keys(tokenTable).sort(), ["beHYPE", "feUSD"]);
  });
});

describe("W58 review: signer-lock reaper, v2.5 fail-closed, no leaked watchers", () => {
  const A = "0x00000000000000000000000000000000000000aA";
  test("a live reaper holds off a second reclaimer; a dead reaper's leftover is reclaimed; no temp files remain", () => {
    const dir = tmp("reap");
    const file = signerLockPath(999, A, dir);
    fs.writeFileSync(file, JSON.stringify({ pid: 333 }));             // a dead holder
    fs.writeFileSync(`${file}.reap`, JSON.stringify({ pid: 777 }));   // a live contender is reclaiming it right now
    const r = acquireSignerLock({ address: A, dir, pid: 444, isAlive: (p) => p === 777 });
    assert.equal(r.ok, false);
    assert.match(r.reason, /^SIGNER_LOCK_RACE/);
    assert.equal(JSON.parse(fs.readFileSync(file, "utf-8")).pid, 333, "the stale lock is left to the live reaper");
    const ok = acquireSignerLock({ address: A, dir, pid: 444, isAlive: () => false });   // the reaper died too
    assert.equal(ok.ok, true);
    assert.equal(JSON.parse(fs.readFileSync(file, "utf-8")).pid, 444);
    assert.deepEqual(fs.readdirSync(dir).filter((f) => f !== path.basename(file)), [], "no .reap / .tmp / .stale left behind");
  });

  test("a lock a live contender took between the liveness check and the reap is never deleted", () => {
    const dir = tmp("reap-race");
    const file = signerLockPath(999, A, dir);
    fs.writeFileSync(file, JSON.stringify({ pid: 333 }));
    const isAlive = (p) => {
      if (p === 333) {
        fs.writeFileSync(file, JSON.stringify({ pid: 888 }));         // meanwhile: 333's lock reaped and re-taken by live 888
        return false;
      }
      return p === 888;
    };
    const r = acquireSignerLock({ address: A, dir, pid: 444, isAlive });
    assert.equal(r.ok, false);
    assert.match(r.reason, /^SIGNER_LOCK_HELD: pid 888/);
    assert.equal(JSON.parse(fs.readFileSync(file, "utf-8")).pid, 888, "the live contender's lock survives");
    assert.equal(fs.existsSync(`${file}.reap`), false);
  });

  test("no fs error ever escapes acquireSignerLock (a file where the lock dir should be)", () => {
    const parent = tmp("reap-err");
    const notDir = path.join(parent, "file");
    fs.writeFileSync(notDir, "x");
    const r = acquireSignerLock({ address: A, dir: notDir, pid: 1, isAlive: () => true });
    assert.equal(r.ok, false);
    assert.match(r.reason, /^SIGNER_LOCK_UNAVAILABLE/);
  });

  test("v25ArmedConflict fails closed on {}, [], null, a string, an empty mode and any non-ENOENT read error", () => {
    const d = tmp("v25-strict");
    const f = path.join(d, "keeper_status.json");
    assert.equal(v25ArmedConflict({ statusFile: f }), null, "ENOENT: no v2.5 status, nothing to exclude");
    for (const body of ["{}", "[]", "null", '"LIVE_ARMED_ATOMIC"', '{"mode":""}', '{"mode":7}', "{corrupt"]) {
      fs.writeFileSync(f, body);
      assert.match(String(v25ArmedConflict({ statusFile: f })), /unreadable\/corrupt/, body);
    }
    fs.writeFileSync(f, JSON.stringify({ mode: "DRY_RUN_WS_KEEPER", asOfUtc: new Date().toISOString() }));
    assert.equal(v25ArmedConflict({ statusFile: f }), null, "a dry-run v2.5 does not conflict");
    const asDir = path.join(d, "dir_status.json");
    fs.mkdirSync(asDir);
    assert.match(String(v25ArmedConflict({ statusFile: asDir })), /unreadable\/corrupt .*EISDIR/, "EISDIR (like EACCES / EIO) fails closed");
  });

  test("a failed init stops the BreakerMirror (no leaked FSWatcher; the lock release is covered by the armed lock test)", async () => {
    const closed = [];
    const watchImpl = (dir) => ({ close() { closed.push(dir); }, on() {} });
    const d = tmp("leak");
    const config = loadConfig(effectiveArmedEnv(benchEnv({ APEX_MEV_LIVE_ARMED: "1", APEX_MEV_V3_LIVE_ARMED: "1", APEX_EXECUTOR_ADDRESS: ethers.Wallet.createRandom().address })));
    const fk = createFastKeeper({ rpc: { call: async () => { throw new Error("down"); }, batch: async () => [] }, config, artifact: ART, stateDir: d, extraHaltFiles: [], watchImpl, timers: manualTimers, log: quiet, poolsList: [], v25StatusFile: null });
    await assert.rejects(fk.init(), /APEX_TREASURY_ADDRESS/);
    assert.ok(closed.length >= 1, "every watcher closed");
    assert.equal(fk.mirror.started, false);
    assert.equal(fk.mirror.watchers.length, 0);
  });
});

describe("W58 review: the arb floor never cuts a liquidation's bid", () => {
  // the sealed planBid, field by field in its own read order (maxPrioritySpendUsd, then minProfitUsd)
  const planBidLike = (cfg, profitUsd, gasLimit = 1_000_000n, hypeUsd = 40) => priorityBid({
    netProfitWei: usdToRaw(profitUsd, 18, hypeUsd), gasLimit, bidShare: cfg.priorityBidShare, floorWei: 1n,
    maxPerGasWei: BigInt(cfg.maxPriorityGwei) * 10n ** 9n, maxSpendWei: usdToRaw(cfg.maxPrioritySpendUsd, 18, hypeUsd), budgetWei: null,
    minProfitWei: usdToRawCeil(cfg.minProfitUsd, 18, hypeUsd),
  });
  const netAfter = (bid, hypeUsd = 40) => Number(bid.netAfterWei) / 1e18 * hypeUsd;

  test("an inferior $10.50 gross liquidation keeps its full bid and loses to a $10.01-net arb; a superior one keeps its bid and wins", async () => {
    const scope = new AsyncLocalStorage();
    const cfg = scopedConfig(loadConfig({}), scope);
    const scan = { floorUsd: 10.01 };                                 // the arb: $14.30 gross, $10.01 net, verified
    const outside = { inferior: planBidLike(cfg, 10.5), superior: planBidLike(cfg, 30) };
    await scope.run({ scan }, async () => {
      for (const [k, gross] of [["inferior", 10.5], ["superior", 30]]) {
        const bid = planBidLike(cfg, gross);
        assert.equal(bid.ok, true, k);
        assert.equal(bid.perGasWei, outside[k].perGasWei, `${k}: the bid is the one planned without any arb floor`);
        assert.equal(bid.limitedBy, "share", `${k}: never limitedBy minProfit because of the arb`);
      }
      const gate = cfg.minProfitUsd;                                   // a gate read (notExecutableReason / sendCost / maybeExecute)
      assert.equal(gate, 10.01);
      assert.ok(netAfter(planBidLike(cfg, 10.5)) < gate, "the inferior liquidation is NOT executable against the arb");
      assert.ok(netAfter(planBidLike(cfg, 30)) >= gate, "the superior liquidation wins with its full bid");
    });
    // what the fix prevents: a planBid that saw the arb floor slashes the bid to squeeze over it
    const slashed = priorityBid({ ...{ netProfitWei: usdToRaw(10.5, 18, 40), gasLimit: 1_000_000n, bidShare: 0.3, floorWei: 1n, maxPerGasWei: 10n ** 15n, maxSpendWei: usdToRaw(250, 18, 40) }, minProfitWei: usdToRawCeil(10.01, 18, 40) });
    assert.equal(slashed.limitedBy, "minProfit");
    assert.ok(slashed.perGasWei < outside.inferior.perGasWei / 5n, "the arb floor would have cut the bid by > 80%");
  });
});
