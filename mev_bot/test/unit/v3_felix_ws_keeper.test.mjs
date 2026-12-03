// Kit v3.0 Felix CDP keeper on WS newHeads (audit item 8): disarmed by default (both flags arm), the https-only armed
// preflight, the sealed Felix keeper wrapped with the header gas context (0 round trips vs 1 in v2.5), the mirrored
// Felix breaker on the sealed policy, background mids that never stall a scan, the raw-RPC send() surface the sealed
// Felix maybeSend uses, and the newHeads -> coalesced scan trigger. Fake transports only.
import { describe, test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { ethers } from "ethers";
import { Breaker } from "../../keeper_engine.mjs";
import { createCoalescedRunner } from "../../hyperevm_common.mjs";
import { createFelixKeeper, loadFelixConfig } from "../../felix_cdp_keeper.mjs";
import {
  effectiveFelixArmedEnv, felixV3ArmPreflight, felixBreakerOptions, createFelixWsKeeper, FELIX_V3_MODE_DRY,
} from "../../v3/v3_felix_ws_keeper.mjs";
import { FastBreaker, assertSameBreakerPolicy, loadV3Config, SIGNER_LOCK_DIR, GLOBAL_HALT_FILE, signerLockPath } from "../../v3/v3_fast_keeper.mjs";
import {
  createHeadTracker, headFromBlock, makeCountingRpc, makeFastRpc, createFastBroadcastProvider, createNonceCache, createSnapshotRefresher,
  subscribeNewHeads,
} from "../../v3/v3_fast_rpc.mjs";

const tmp = (tag) => fs.mkdtempSync(path.join(os.tmpdir(), `apex-v3f-${tag}-`));
const hex = (n) => ethers.toQuantity(n);
const quiet = () => {};
const fakeWatch = () => ({ close() {}, on() {} });
const manualTimers = { setTimeout: () => ({ unref() {} }), clearTimeout() {}, setInterval: () => ({ unref() {} }), clearInterval() {} };
const block = (n = 52_000_000) => ({ number: hex(n), timestamp: hex(Math.floor(Date.now() / 1000)), baseFeePerGas: hex(100_000_000n), gasLimit: hex(2_000_000), hash: ethers.keccak256(ethers.toUtf8Bytes(`f${n}`)) });

function countingBase() {
  const methods = [];
  return {
    methods,
    rpc: {
      call: async (m) => {
        methods.push(m);
        if (m === "eth_getBlockByNumber") return block();
        if (m === "eth_gasPrice") return hex(100_000_000n);
        return null;
      },
      batch: async (reqs) => reqs.map(([m]) => {
        methods.push(m);
        return { ok: true, result: null };
      }),
    },
  };
}

describe("Felix v3: disarmed by default", () => {
  test("both APEX_FELIX_LIVE_ARMED=1 and APEX_MEV_V3_LIVE_ARMED=1 arm it; either alone stays a dry run", () => {
    assert.equal(loadFelixConfig(effectiveFelixArmedEnv({})).liveArmed, false);
    assert.equal(loadFelixConfig(effectiveFelixArmedEnv({ APEX_FELIX_LIVE_ARMED: "1" })).liveArmed, false);
    assert.equal(loadFelixConfig(effectiveFelixArmedEnv({ APEX_MEV_V3_LIVE_ARMED: "1" })).liveArmed, false);
    assert.equal(loadFelixConfig(effectiveFelixArmedEnv({ APEX_FELIX_LIVE_ARMED: "1", APEX_MEV_V3_LIVE_ARMED: "1" })).liveArmed, true);
    assert.match(felixV3ArmPreflight({ env: { APEX_FELIX_LIVE_ARMED: "1" } }).notice, /stays DRY_RUN/);
  });

  test("armed preflight: https:// / loopback RPC and wss:// / loopback WS only (redacted)", () => {
    const env = { APEX_FELIX_LIVE_ARMED: "1", APEX_MEV_V3_LIVE_ARMED: "1" };
    assert.equal(felixV3ArmPreflight({ env, urls: ["https://a.example/k"], wsUrl: "wss://w.example/k" }).ok, true);
    const bad = felixV3ArmPreflight({ env, urls: ["http://plain.example.com/RPCKEY55"], wsUrl: "ws://w.example.com/WSKEY66" });
    assert.equal(bad.ok, false);
    assert.equal(bad.problems.length, 2);
    assert.doesNotMatch(bad.problems.join(" "), /RPCKEY55|WSKEY66/);
    assert.equal(felixV3ArmPreflight({ env, urls: ["https://a.example"], wsUrl: "" }).ok, false);
  });
});

describe("Felix v3: the sealed keeper with header reuse and a mirrored breaker", () => {
  test("the breaker is swapped for a FastBreaker on exactly the sealed Felix policy and files", () => {
    const d = tmp("policy");
    const config = loadFelixConfig({});
    const fk = createFelixWsKeeper({ rpc: countingBase().rpc, config, stateDir: d, extraHaltFiles: [], watchImpl: fakeWatch, timers: manualTimers, log: quiet });
    assert.ok(fk.breaker instanceof FastBreaker);
    assert.equal(fk.state.breaker, fk.breaker);
    assert.equal(fk.breaker.stateFile, path.join(d, "felix_breaker_state.json"));
    assert.equal(assertSameBreakerPolicy(new Breaker(felixBreakerOptions(config, d)), fk.breaker), true);
    const sealed = createFelixKeeper({ rpc: countingBase().rpc, config, stateDir: tmp("policy-sealed"), log: quiet });
    for (const k of ["max", "maxDailyGasWei", "maxRollingRevertGasUsd", "revertWindowMs", "cooldownMs"]) assert.equal(fk.breaker[k], sealed.state.breaker[k], k);
  });

  test("a scan's gas context comes from newHeads: 0 requests (the sealed v2.5 Felix scan makes 1)", async () => {
    const config = loadFelixConfig({});
    const sealedBase = countingBase();
    const counted = makeCountingRpc(sealedBase.rpc);
    const sealed = createFelixKeeper({ rpc: counted, config, stateDir: tmp("v25"), mids: async () => ({ HYPE: 40 }), log: quiet });
    await sealed.init();
    sealedBase.methods.length = 0;
    await sealed.scanOnce();
    assert.deepEqual(sealedBase.methods, ["eth_getBlockByNumber"], "v2.5: one round trip for the head");

    const base = countingBase();
    const tracker = createHeadTracker();
    const fk = createFelixWsKeeper({
      rpc: base.rpc, headTracker: tracker, config, stateDir: tmp("v3"), mids: { value: () => ({ HYPE: 40 }) }, extraHaltFiles: [],
      watchImpl: fakeWatch, timers: manualTimers, log: quiet,
    });
    const info = await fk.init();
    assert.equal(info.mode, FELIX_V3_MODE_DRY);
    base.methods.length = 0;
    tracker.update(headFromBlock(block()));
    const ev = await fk.scanOnce();
    assert.deepEqual(base.methods, [], "v3: zero requests");
    assert.equal(ev.latency.headServed, true);
    assert.equal(ev.latency.rpcRequests, 0);
    assert.equal(ev.mode, FELIX_V3_MODE_DRY);
    assert.equal(ev.kitVersion, "3.0");
    assert.equal(ev.blockNumber, 52_000_000);
    // a stale header falls back to the network (never a stale gas context)
    const base2 = countingBase();
    let t = Date.now();
    const stale = createHeadTracker({ now: () => t });
    const fk2 = createFelixWsKeeper({ rpc: base2.rpc, headTracker: stale, config, stateDir: tmp("v3-stale"), mids: { value: () => ({ HYPE: 40 }) }, extraHaltFiles: [], watchImpl: fakeWatch, timers: manualTimers, log: quiet });
    await fk2.init();
    stale.update(headFromBlock(block()));
    t += 60_000;
    base2.methods.length = 0;
    const ev2 = await fk2.scanOnce();
    assert.deepEqual(base2.methods, ["eth_getBlockByNumber"]);
    assert.equal(ev2.latency.headServed, false);
  });

  test("a hung allMids never stalls the Felix scan (no HYPE price: nothing can be sent)", async () => {
    const base = countingBase();
    const tracker = createHeadTracker();
    const mids = createSnapshotRefresher({ name: "allMids", load: () => new Promise(() => {}) });
    mids.refresh();
    const fk = createFelixWsKeeper({ rpc: base.rpc, headTracker: tracker, config: loadFelixConfig({}), stateDir: tmp("hung"), mids, extraHaltFiles: [], watchImpl: fakeWatch, timers: manualTimers, log: quiet });
    await fk.init();
    tracker.update(headFromBlock(block()));
    const t0 = Date.now();
    const ev = await fk.scanOnce();
    assert.ok(Date.now() - t0 < 5_000);
    assert.equal(ev.usdPricesOk, false);
    assert.equal(ev.liveBroadcast, false);
  });
});

describe("Felix v3: the raw-RPC send() surface of the fast provider", () => {
  test("hex nonces, one pre-send POST, a parallel broadcast that returns the hash, and the receipt advances the nonce", async () => {
    const me = new ethers.Wallet(ethers.Wallet.createRandom().privateKey);
    const chain = { nonce: 4, sent: [], receipts: new Map() };
    const mk = (name, posts) => makeFastRpc(`https://${name}.example/KEY`, {
      fetchImpl: async (u, init) => {
        const body = JSON.parse(init.body);
        posts.push(body);
        const one = (r) => {
          let result = null;
          if (r.method === "eth_getTransactionCount") result = hex(chain.nonce);
          else if (r.method === "eth_getBalance") result = hex(10n ** 19n);
          else if (r.method === "eth_getBlockByNumber") result = block();
          else if (r.method === "eth_sendRawTransaction") {
            const h = ethers.keccak256(r.params[0]);
            if (!chain.sent.includes(h)) {
              chain.sent.push(h);
              chain.nonce += 1;
              chain.receipts.set(h, { transactionHash: h, blockNumber: hex(9), gasUsed: hex(250_000), status: "0x1", effectiveGasPrice: hex(1n), logs: [] });
            }
            result = h;
          } else if (r.method === "eth_getTransactionReceipt") result = chain.receipts.get(r.params[0]) ?? null;
          return { jsonrpc: "2.0", id: r.id, result };
        };
        return { status: 200, text: async () => JSON.stringify(Array.isArray(body) ? body.map(one) : one(body)) };
      },
    });
    const postsA = [];
    const postsB = [];
    const nonceCache = createNonceCache();
    const prov = createFastBroadcastProvider({ endpoints: [mk("a", postsA), mk("b", postsB)], nonceCache });
    // the sealed Felix maybeSend pre-send (through bcast = provider.send), call for call
    const [blk, pending, latest, bal] = await Promise.all([
      prov.send("eth_getBlockByNumber", ["latest", false]),
      prov.send("eth_getTransactionCount", [me.address, "pending"]),
      prov.send("eth_getTransactionCount", [me.address, "latest"]),
      prov.send("eth_getBalance", [me.address, "latest"]),
    ]);
    assert.equal(postsA.length, 1, "one round trip");
    assert.equal(typeof pending, "string");
    assert.match(latest, /^0x[0-9a-f]+$/, "hex quantities, as Felix's reconcilePending requires");
    assert.equal(Number(BigInt(latest)), 4);
    assert.ok(blk.number && BigInt(bal) > 0n);
    const signed = await me.signTransaction({ type: 2, chainId: 999, nonce: 4, to: ethers.Wallet.createRandom().address, gasLimit: 300_000n, maxFeePerGas: 10n ** 9n, maxPriorityFeePerGas: 1n, value: 0n, data: "0x" });
    const h = await prov.send("eth_sendRawTransaction", [signed]);
    assert.equal(h, ethers.keccak256(signed));
    assert.equal(postsB.flat().filter((b) => b.method === "eth_sendRawTransaction").length, 1, "the second endpoint got it too");
    const rc = await prov.send("eth_getTransactionReceipt", [h]);
    assert.equal(rc.status, "0x1", "the raw receipt is returned unchanged (isValidMinedReceipt reads it)");
    assert.equal(nonceCache.get(me.address), 5);
    postsA.length = 0;
    await Promise.all([prov.send("eth_getTransactionCount", [me.address, "pending"]), prov.send("eth_getTransactionCount", [me.address, "latest"])]);
    assert.deepEqual(postsA.flat().filter((b) => b.method === "eth_getTransactionCount").map((b) => b.params[1]), ["pending"]);
  });
});

describe("newHeads -> coalesced scan trigger", () => {
  test("each new head triggers a scan; heads during a scan coalesce into exactly one rescan", async () => {
    class FakeWS {
      static last = null;
      constructor() { this.handlers = {}; this.sent = []; FakeWS.last = this; }
      addEventListener(ev, fn) { (this.handlers[ev] ||= []).push(fn); }
      send(s) { this.sent.push(JSON.parse(s)); }
      close() {}
      emit(ev, p) { for (const fn of this.handlers[ev] || []) fn(p); }
    }
    const tracker = createHeadTracker();
    let scans = 0;
    let release = null;
    const runner = createCoalescedRunner(async () => {
      scans += 1;
      await new Promise((r) => { release = r; });
    });
    const sub = subscribeNewHeads({ url: "wss://ws.example/k", WebSocketImpl: FakeWS, timers: manualTimers, onHead: (h) => { if (tracker.update(h)) runner.trigger(); } });
    const ws = FakeWS.last;
    ws.emit("open");
    ws.emit("message", { data: JSON.stringify({ jsonrpc: "2.0", id: ws.sent[0].id, result: "0xsub" }) });
    const head = (n) => ws.emit("message", { data: JSON.stringify({ jsonrpc: "2.0", method: "eth_subscription", params: { subscription: "0xsub", result: block(n) } }) });
    head(100);
    assert.equal(scans, 1);
    head(101);
    head(102);
    head(102);                                                        // a duplicate never triggers
    assert.equal(scans, 1, "the scan is still running");
    assert.equal(runner.stats().coalesced, 1);
    release();
    await new Promise((r) => setImmediate(r));
    assert.equal(scans, 2, "exactly one rescan for the burst");
    release();
    await new Promise((r) => setImmediate(r));
    assert.equal(scans, 2);
    assert.equal(tracker.latest().number, 102);
    sub.close();
  });
});

describe("Felix v3 config passthrough", () => {
  test("loadV3Config feeds the receipt poll and mirror settings", () => {
    const v3 = loadV3Config({ APEX_V3_RECEIPT_POLL_MS: "150", APEX_V3_MIRROR_MAX_AGE_MS: "500" });
    const fk = createFelixWsKeeper({ rpc: countingBase().rpc, config: loadFelixConfig({}), v3, stateDir: tmp("cfg"), extraHaltFiles: [], watchImpl: fakeWatch, timers: manualTimers, log: quiet });
    assert.equal(fk.mirror.maxAgeMs, 500);
  });
});

describe("Felix v3 W58 hardening", () => {
  test("fleet GLOBAL_HALT by default; armed, an armed v2.5 Felix keeper that (re)starts refuses the very next send", () => {
    const dry = createFelixWsKeeper({ rpc: countingBase().rpc, config: loadFelixConfig({}), stateDir: tmp("halts"), watchImpl: fakeWatch, timers: manualTimers, log: quiet, mirrorEnabled: false });
    assert.ok(dry.breaker.extraHaltFiles.includes(path.join(SIGNER_LOCK_DIR, "GLOBAL_HALT")));
    assert.ok(dry.breaker.extraHaltFiles.includes(GLOBAL_HALT_FILE));
    assert.equal(dry.breaker.v25Conflict, null, "a dry run does not gate on v2.5");
    const statusFile = path.join(tmp("v25f"), "felix_keeper_status.json");
    const armedCfg = loadFelixConfig(effectiveFelixArmedEnv({ APEX_FELIX_LIVE_ARMED: "1", APEX_MEV_V3_LIVE_ARMED: "1" }));
    const fk = createFelixWsKeeper({ rpc: countingBase().rpc, config: armedCfg, stateDir: tmp("armedf"), extraHaltFiles: [], v25StatusFile: statusFile, watchImpl: fakeWatch, timers: manualTimers, log: quiet, mirrorEnabled: false });
    assert.equal(fk.breaker.canBroadcast().ok, true);
    fs.writeFileSync(statusFile, JSON.stringify({ mode: "LIVE_ARMED_FELIX_DIRECT_EOA", asOfUtc: new Date().toISOString() }));
    assert.match(fk.breaker.canBroadcast().reason, /^V25_ARMED_CONFLICT: v2\.5 armed keeper appears active/);
  });

  test("armed init refuses while another live signer holds the key's lock", async () => {
    const me = new ethers.Wallet(ethers.Wallet.createRandom().privateKey);
    const d = tmp("flock");
    const armedCfg = loadFelixConfig(effectiveFelixArmedEnv({ APEX_FELIX_LIVE_ARMED: "1", APEX_MEV_V3_LIVE_ARMED: "1" }));
    fs.writeFileSync(signerLockPath(999, me.address, d), JSON.stringify({ pid: process.ppid }));
    const closed = [];
    const watchImpl = (dir) => ({ close() { closed.push(dir); }, on() {} });
    const fk = createFelixWsKeeper({ rpc: countingBase().rpc, config: armedCfg, signer: me, stateDir: d, extraHaltFiles: [], v25StatusFile: null, watchImpl, timers: manualTimers, log: quiet });
    await assert.rejects(fk.init(), /SIGNER_LOCK_HELD/);
    assert.ok(closed.length >= 1, "the failed init stopped the BreakerMirror (no leaked FSWatcher)");
    assert.equal(fk.mirror.started, false);
  });

  test("the keeper's live HYPE balance rides in every scan event and felix_v3_keeper_status.json (no extra request on the scan path)", async () => {
    const base = countingBase();
    const rpc = { ...base.rpc, call: async (m, p) => (m === "eth_getBalance" ? hex(7n * 10n ** 17n) : base.rpc.call(m, p)) };
    const tracker = createHeadTracker();
    const d = tmp("fgas");
    const op = ethers.Wallet.createRandom().address;
    const fk = createFelixWsKeeper({ rpc, headTracker: tracker, config: loadFelixConfig({}), stateDir: d, mids: { value: () => ({ HYPE: 40 }) }, extraHaltFiles: [], watchImpl: fakeWatch, timers: manualTimers, log: quiet, operatorAddress: op });
    await fk.init();
    tracker.update(headFromBlock(block()));
    base.methods.length = 0;
    const ev = await fk.scanOnce();
    assert.deepEqual(base.methods, [], "the balance is refreshed off the scan path");
    assert.equal(ev.operatorBalanceWei, "700000000000000000");
    assert.equal(ev.gasAsset, "HYPE");
    const st = JSON.parse(fs.readFileSync(path.join(d, "felix_v3_keeper_status.json"), "utf-8"));
    assert.equal(st.gas_balance_base_units, "700000000000000000");
    assert.equal(st.gasFloorWei, "500000000000000000");
    assert.equal(st.operatorAddress, op.toLowerCase());
    assert.equal(typeof st.gasObservedAtMs, "number");
  });
});
