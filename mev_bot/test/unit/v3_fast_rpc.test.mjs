// Kit v3.0 transport: FAST_PROVIDER_OPTIONS (batchMaxCount 1), the armed https-only URL policy, newHeads header reuse
// (0-RTT gas context), background snapshots that never block, the latency-first JSON-RPC client and zero-stall
// micro-batching, the parallel multi-RPC broadcast (Promise.any) with redaction, lookups that fail closed, the
// in-memory nonce cache with a single pre-send round trip, the durable pending-tx journal, and the WS subscription.
// Fake transports only: nothing leaves the process.
import { describe, test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { ethers } from "ethers";
import {
  FAST_PROVIDER_OPTIONS, V3_KIT_VERSION, armedUrlProblem, isArmedSafeUrl, assertArmedUrls, makeFastProvider, makeFastRpc, makeMicroBatchRpc,
  headFromBlock, parseNewHead, createHeadTracker, makeHeaderRpc, makeCountingRpc, createSnapshotRefresher, broadcastRawTx, broadcastErrorCode,
  lookupTxAny, createNonceCache, createTxJournal, createFastBroadcastProvider, subscribeNewHeads, toEthersReceipt, V3_PENDING_SCHEMA,
} from "../../v3/v3_fast_rpc.mjs";

const KIT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
const tmp = (tag) => fs.mkdtempSync(path.join(os.tmpdir(), `apex-v3rpc-${tag}-`));
const hex = (n) => ethers.toQuantity(n);
const lc = (a) => String(a).toLowerCase();
const fakeHash = (seed) => ethers.keccak256(ethers.toUtf8Bytes(String(seed)));

/** A fetch that answers JSON-RPC bodies with handler(req, url) (undefined = leave the item out) and records every POST. */
function fakeFetch(handler, { delayMs = 0, status = 200 } = {}) {
  const posts = [];
  const fetchImpl = async (url, init) => {
    const body = JSON.parse(init.body);
    posts.push({ url, body });
    if (delayMs) await new Promise((r) => setTimeout(r, delayMs));
    const one = (r) => {
      const a = handler(r, url);
      return a === undefined ? undefined : { jsonrpc: "2.0", id: r.id, ...a };
    };
    const answer = Array.isArray(body) ? body.map(one).filter((x) => x !== undefined) : one(body);
    return { status, ok: status < 400, text: async () => JSON.stringify(answer) };
  };
  return { fetchImpl, posts };
}

async function signedTx({ nonce = 5, chainId = 999 } = {}) {
  const w = ethers.Wallet.createRandom();
  const signed = await w.signTransaction({
    type: 2, chainId, nonce, to: ethers.Wallet.createRandom().address, gasLimit: 21_000n, maxFeePerGas: 2_000_000_000n,
    maxPriorityFeePerGas: 1_000_000_000n, value: 0n, data: "0x",
  });
  return { w, signed, hash: ethers.Transaction.from(signed).hash };
}

// ---------------------------------------------------------------------------------------------------------------
describe("ethers provider options (audit item 1: the 20 ms batch stall)", () => {
  test("FAST_PROVIDER_OPTIONS is frozen with staticNetwork, no cache and batchMaxCount 1", () => {
    assert.equal(Object.isFrozen(FAST_PROVIDER_OPTIONS), true);
    assert.deepEqual({ ...FAST_PROVIDER_OPTIONS }, { staticNetwork: true, cacheTimeout: -1, batchMaxCount: 1 });
    assert.equal(V3_KIT_VERSION, "3.0");
  });

  test("makeFastProvider builds a JsonRpcProvider that really carries the options (and refuses plaintext when armed)", () => {
    const p = makeFastProvider("https://rpc.example.invalid/evm");
    try {
      assert.equal(p._getOption("batchMaxCount"), 1);
      assert.equal(p._getOption("cacheTimeout"), -1);
      assert.ok(p._getOption("staticNetwork"));
    } finally {
      p.destroy();
    }
    assert.throws(() => makeFastProvider("http://10.1.2.3:8545", { armed: true }), /PLAINTEXT_NON_LOOPBACK/);
    const local = makeFastProvider("http://127.0.0.1:8545", { armed: true });
    local.destroy();
  });

  test("the sealed v2.5 ws keeper provider still lacks batchMaxCount (the finding v3 fixes without touching it)", () => {
    const src = fs.readFileSync(path.join(KIT, "hyperevm_ws_keeper.mjs"), "utf-8");
    assert.match(src, /new ethers\.JsonRpcProvider\(urls\[0\], CHAIN_ID, \{ staticNetwork: true, cacheTimeout: -1 \}\)/);
    assert.doesNotMatch(src, /batchMaxCount/);
  });
});

describe("armed endpoint policy (audit item 6: https-only)", () => {
  test("https:// anywhere, http:// only to loopback, never userinfo; websockets the same with wss:// / ws://", () => {
    const rows = [
      ["https://rpc.hyperliquid.xyz/evm", {}, null],
      ["https://node.example.com:8545/abc", {}, null],
      ["http://127.0.0.1:8545", {}, null],
      ["http://localhost:3001/evm", {}, null],
      ["http://[::1]:8545", {}, null],
      ["http://10.0.0.5:8545", {}, "PLAINTEXT_NON_LOOPBACK"],
      ["http://rpc.example.com", {}, "PLAINTEXT_NON_LOOPBACK"],
      ["https://user:pass@rpc.example.com", {}, "USERINFO_NOT_ALLOWED"],
      ["wss://rpc.example.com", {}, "SCHEME_NOT_ALLOWED"],
      ["ftp://rpc.example.com", {}, "SCHEME_NOT_ALLOWED"],
      ["not a url", {}, "NOT_A_URL"],
      ["", {}, "NOT_A_URL"],
      ["wss://ws.example.com/key123", { ws: true }, null],
      ["ws://127.0.0.1:8546", { ws: true }, null],
      ["ws://ws.example.com", { ws: true }, "PLAINTEXT_NON_LOOPBACK"],
      ["https://ws.example.com", { ws: true }, "SCHEME_NOT_ALLOWED"],
    ];
    for (const [u, o, want] of rows) assert.equal(armedUrlProblem(u, o), want, `${u} ${JSON.stringify(o)}`);
    assert.equal(isArmedSafeUrl("https://a.example"), true);
    assert.equal(isArmedSafeUrl("http://a.example"), false);
  });

  test("assertArmedUrls throws with the URL redacted (a path key is never echoed)", () => {
    assert.deepEqual(assertArmedUrls(["https://a.example/k", " https://b.example "]), ["https://a.example/k", "https://b.example"]);
    assert.throws(() => assertArmedUrls([]), /no endpoint/);
    try {
      assertArmedUrls(["https://ok.example", "http://evil.example.com/SUPERSECRETKEY123"]);
      assert.fail("should throw");
    } catch (err) {
      assert.match(err.message, /PLAINTEXT_NON_LOOPBACK/);
      assert.doesNotMatch(err.message, /SUPERSECRETKEY123/);
    }
  });
});

// ---------------------------------------------------------------------------------------------------------------
describe("newHeads header reuse (audit item 2: RTT #1)", () => {
  const block = { number: hex(52_000_123), timestamp: hex(1_764_547_200), baseFeePerGas: hex(100_000_000n), gasLimit: hex(2_000_000), hash: fakeHash("b1") };

  test("headFromBlock reads number / timestamp / baseFee / gasLimit strictly", () => {
    const h = headFromBlock(block);
    assert.deepEqual(h, { number: 52_000_123, timestamp: 1_764_547_200, baseFeePerGas: 100_000_000n, gasLimit: 2_000_000n, hash: lc(block.hash) });
    assert.equal(headFromBlock({ ...block, number: "0x0" }), null);
    assert.equal(headFromBlock({ ...block, number: 123 }), null);
    assert.equal(headFromBlock({ ...block, timestamp: "12" }), null);
    assert.equal(headFromBlock({ ...block, baseFeePerGas: "0xZZ" }), null, "a malformed field rejects the whole header");
    assert.equal(headFromBlock({ ...block, gasLimit: "-1" }), null);
    assert.deepEqual(headFromBlock({ number: block.number, timestamp: block.timestamp }).baseFeePerGas, null);
    assert.equal(headFromBlock(null), null);
    assert.equal(headFromBlock([]), null);
  });

  test("parseNewHead takes eth_subscription frames (string, Buffer, object) and filters by subscription id", () => {
    const frame = { jsonrpc: "2.0", method: "eth_subscription", params: { subscription: "0xabc", result: block } };
    assert.equal(parseNewHead(JSON.stringify(frame)).number, 52_000_123);
    assert.equal(parseNewHead(Buffer.from(JSON.stringify(frame))).number, 52_000_123);
    assert.equal(parseNewHead(frame, { subscriptionId: "0xabc" }).number, 52_000_123);
    assert.equal(parseNewHead(frame, { subscriptionId: "0xdef" }), null);
    assert.equal(parseNewHead("{not json"), null);
    assert.equal(parseNewHead({ jsonrpc: "2.0", id: 1, result: "0xabc" }), null);
  });

  test("the tracker never moves backwards, counts tip reorgs, and serves a block only while fresh and complete", () => {
    let t = 1_000_000;
    const tr = createHeadTracker({ now: () => t, maxServeMs: 2_000 });
    assert.equal(tr.blockLike(), null);
    assert.equal(tr.update(headFromBlock(block)), true);
    assert.equal(tr.update(headFromBlock(block)), false, "the same header twice is ignored");
    assert.equal(tr.update(headFromBlock({ ...block, number: hex(52_000_122) })), false, "older heads are ignored");
    assert.equal(tr.update(headFromBlock({ ...block, hash: fakeHash("b1-reorg") })), true, "same height, other hash: a tip reorg");
    assert.equal(tr.stats().reorgs, 1);
    const b = tr.blockLike();
    assert.equal(b.number, block.number);
    assert.equal(b.baseFeePerGas, block.baseFeePerGas);
    assert.equal(b.source, "newHeads");
    t += 2_001;
    assert.equal(tr.blockLike(), null, "stale: the network answers instead");
    tr.update(headFromBlock({ number: hex(52_000_200), timestamp: block.timestamp }));
    assert.equal(tr.blockLike(), null, "a header without baseFee / gasLimit is never served");
  });

  test("makeHeaderRpc answers eth_getBlockByNumber(latest) from the header with ZERO network requests", async () => {
    let t = 5_000;
    const tr = createHeadTracker({ now: () => t, maxServeMs: 2_000 });
    const net = [];
    const base = { call: async (m, p) => { net.push(m); return m === "eth_getBlockByNumber" ? { ...block, number: hex(1) } : "0x1"; }, batch: async (r) => r.map(() => ({ ok: true, result: "0x" })), url: "https://n.example/k", redacted: "https://n.example/***" };
    const rpc = makeCountingRpc(makeHeaderRpc(base, tr));
    tr.update(headFromBlock(block));
    const b = await rpc.call("eth_getBlockByNumber", ["latest", false]);
    assert.equal(b.number, block.number);
    assert.deepEqual(net, [], "served from newHeads");
    assert.equal(tr.stats().served, 1);
    await rpc.call("eth_getBlockByNumber", ["0x10", false]);
    await rpc.call("eth_chainId", []);
    assert.deepEqual(net, ["eth_getBlockByNumber", "eth_chainId"], "anything else goes to the network unchanged");
    t += 10_000;
    const stale = await rpc.call("eth_getBlockByNumber", ["latest", false]);
    assert.equal(stale.number, hex(1), "a stale header falls back to the network");
    assert.equal(tr.stats().fallbacks, 1);
    assert.equal(rpc.redacted, "https://n.example/***");
    assert.equal(rpc.count(), 4);
  });
});

// ---------------------------------------------------------------------------------------------------------------
describe("background snapshots (audit item 3: allMids / WOOFi off the hot path)", () => {
  test("reads never await the network; refresh is single-flight; the swap is atomic", async () => {
    let t = 0;
    let release;
    let loads = 0;
    const s = createSnapshotRefresher({
      name: "mids", now: () => t, maxAgeMs: 1_000,
      load: () => {
        loads += 1;
        return new Promise((r) => { release = r; });
      },
    });
    assert.equal(s.value(), null, "nothing yet: no prices (fail closed)");
    const p1 = s.refresh();
    const p2 = s.refresh();
    assert.equal(p1, p2, "single flight");
    assert.equal(loads, 1);
    assert.equal(s.value(), null, "a slow load never blocks a reader");
    release({ HYPE: 41.5 });
    await p1;
    assert.deepEqual(s.value(), { HYPE: 41.5 });
    assert.equal(Object.isFrozen(s.value()), true);
    t += 1_001;
    assert.equal(s.value(), null, "a stale snapshot reads as none");
    assert.equal(s.get().fresh, false);
  });

  test("a failed refresh keeps the last snapshot only until it ages out", async () => {
    let t = 0;
    let fail = false;
    const s = createSnapshotRefresher({ now: () => t, maxAgeMs: 500, load: async () => { if (fail) throw new Error("allMids HTTP 502 https://api.example/SECRET"); return { HYPE: 40 }; } });
    await s.refresh();
    fail = true;
    t = 100;
    await s.refresh();
    assert.deepEqual(s.value(), { HYPE: 40 });
    assert.equal(s.stats().errors, 1);
    assert.doesNotMatch(s.stats().lastError, /SECRET/);
    t = 600;
    assert.equal(s.value(), null);
  });

  test("start() refreshes in the background on an unref'd timer", async () => {
    const timers = { calls: [], setInterval: (fn, ms) => { timers.calls.push({ fn, ms }); return { unref() {} }; }, clearInterval: () => { timers.cleared = true; } };
    let n = 0;
    const s = createSnapshotRefresher({ load: async () => ({ n: ++n }), intervalMs: 3_000, timers });
    s.start();
    s.start();
    assert.equal(timers.calls.length, 1);
    assert.equal(timers.calls[0].ms, 3_000);
    await s.refresh();
    timers.calls[0].fn();
    await s.refresh();
    assert.ok(s.value().n >= 2);
    s.stop();
    assert.equal(timers.cleared, true);
  });
});

// ---------------------------------------------------------------------------------------------------------------
describe("makeFastRpc and zero-stall micro-batching", () => {
  test("a batch is one POST; a missing item fails closed; errors keep code and revert data", async () => {
    const f = fakeFetch((r) => {
      if (r.method === "eth_chainId") return { result: "0x3e7" };
      if (r.method === "eth_call") return { error: { code: 3, message: "execution reverted", data: "0xdeadbeef00" } };
      return undefined;
    });
    const rpc = makeFastRpc("https://rpc.example/k", { fetchImpl: f.fetchImpl });
    const res = await rpc.batch([["eth_chainId", []], ["eth_call", [{}]], ["eth_blockNumber", []]]);
    assert.equal(f.posts.length, 1);
    assert.deepEqual(res[0], { ok: true, result: "0x3e7" });
    assert.equal(res[1].ok, false);
    assert.equal(res[1].error.code, 3);
    assert.equal(res[1].error.data, "0xdeadbeef00");
    assert.equal(res[2].ok, false);
    assert.equal(res[2].error.missing, true);
    await assert.rejects(rpc.call("eth_call", [{}]), (e) => e.code === 3 && e.data === "0xdeadbeef00");
  });

  test("chunks of maxBatch go out in parallel; an endpoint that refuses batches gets single calls", async () => {
    const f = fakeFetch((r) => ({ result: hex(r.id) }));
    const rpc = makeFastRpc("https://rpc.example", { fetchImpl: f.fetchImpl, maxBatch: 2 });
    const res = await rpc.batch([["a", []], ["b", []], ["c", []], ["d", []], ["e", []]]);
    assert.equal(f.posts.length, 3);
    assert.equal(res.every((r) => r.ok), true);
    const refuse = { posts: 0 };
    const rpc2 = makeFastRpc("https://rpc2.example", {
      fetchImpl: async (u, init) => {
        refuse.posts += 1;
        const b = JSON.parse(init.body);
        const out = Array.isArray(b) ? { jsonrpc: "2.0", id: null, error: { code: -32600, message: "batch not supported" } } : { jsonrpc: "2.0", id: b.id, result: "0x1" };
        return { status: 200, text: async () => JSON.stringify(out) };
      },
    });
    const r2 = await rpc2.batch([["x", []], ["y", []]]);
    assert.deepEqual(r2.map((r) => r.ok), [true, true]);
    assert.equal(refuse.posts, 3, "one refused batch, then two single calls");
  });

  test("transport failures are flagged and redacted (an API key in the URL never reaches the message)", async () => {
    const rpc = makeFastRpc("https://node.example.com/SECRETPATHKEY99", { fetchImpl: async () => { throw new Error("connect ECONNREFUSED https://node.example.com/SECRETPATHKEY99"); } });
    await assert.rejects(rpc.call("eth_chainId", []), (e) => e.transport === true && e.network === true && !/SECRETPATHKEY99/.test(e.message));
    const res = await rpc.batch([["a", []], ["b", []]]);
    assert.equal(res.every((r) => !r.ok && r.error.transport), true);
    const limited = makeFastRpc("https://n.example", { fetchImpl: async () => ({ status: 429, text: async () => "Too Many Requests" }) });
    await assert.rejects(limited.call("x", []), (e) => e.rateLimited === true && e.transport === true);
  });

  test("micro-batch: every call of one tick leaves in ONE base.batch(); reverts reject with their data", async () => {
    const seen = [];
    const base = { batch: async (reqs) => { seen.push(reqs.map((r) => r[0])); return reqs.map(([m]) => (m === "eth_call" ? { ok: false, error: { code: 3, message: "execution reverted", data: "0x12345678ab" } } : { ok: true, result: "0x7" })); }, url: "u", redacted: "u" };
    const mb = makeMicroBatchRpc(base);
    const out = await Promise.allSettled([mb.call("eth_blockNumber"), mb.call("eth_getBalance", ["0x1"]), mb.call("eth_call", [{}]), mb.call("eth_chainId")]);
    assert.deepEqual(seen, [["eth_blockNumber", "eth_getBalance", "eth_call", "eth_chainId"]]);
    assert.equal(out[2].status, "rejected");
    assert.equal(out[2].reason.data, "0x12345678ab");
    assert.equal(out[2].reason.code, 3);
    assert.equal(out[0].value, "0x7");
    // an async helper's microtask hop still lands in the same flush (setImmediate, not a microtask)
    const helper = async () => {
      await Promise.resolve();
      await Promise.resolve();
      return mb.call("late");
    };
    seen.length = 0;
    await Promise.all([mb.call("first"), helper()]);
    assert.deepEqual(seen, [["first", "late"]]);
    // sequential awaits are separate flushes (each one a round trip)
    seen.length = 0;
    await mb.call("a");
    await mb.call("b");
    assert.deepEqual(seen, [["a"], ["b"]]);
    assert.ok(mb.stats().flushes >= 4);
  });

  test("micro-batch chunks by maxBatch and propagates a thrown batch to every call", async () => {
    const seen = [];
    const mb = makeMicroBatchRpc({ batch: async (r) => { seen.push(r.length); return r.map(() => ({ ok: true, result: 1 })); } }, { maxBatch: 3 });
    await Promise.all(Array.from({ length: 7 }, (_, i) => mb.call(`m${i}`)));
    assert.deepEqual(seen, [3, 3, 1]);
    const bad = makeMicroBatchRpc({ batch: async () => { throw Object.assign(new Error("down"), { transport: true }); } });
    const r = await Promise.allSettled([bad.call("a"), bad.call("b")]);
    assert.equal(r.every((x) => x.status === "rejected" && x.reason.transport), true);
  });
});

// ---------------------------------------------------------------------------------------------------------------
describe("parallel multi-RPC broadcast (audit item 6)", () => {
  const client = (name, behaviour) => ({ url: `https://${name}.example/KEY-${name}`, redacted: `https://${name}.example/***`, seen: [], async call(m, p) { this.seen.push({ m, p }); return behaviour(m, p); } });

  test("every endpoint receives the transaction at once; the first acceptance wins (Promise.any)", async () => {
    const { signed, hash } = await signedTx();
    assert.equal(ethers.keccak256(signed), hash, "the hash of a signed raw transaction is its keccak");
    const slow = client("slow", () => new Promise((r) => setTimeout(() => r(hash), 80)));
    const fast = client("fast", async () => hash);
    const bad = client("bad", async () => { throw Object.assign(new Error("nonce too low"), { code: -32000 }); });
    const t0 = Date.now();
    const r = await broadcastRawTx([slow, fast, bad], signed);
    assert.equal(r.ok, true);
    assert.equal(r.acceptedBy, "https://fast.example/***");
    assert.ok(Date.now() - t0 < 70, "did not wait for the slow endpoint");
    for (const c of [slow, fast, bad]) assert.deepEqual(c.seen.map((s) => s.m), ["eth_sendRawTransaction"]);
    for (const c of [slow, fast, bad]) assert.equal(c.seen[0].p[0], signed, "the identical signed bytes");
    const all = await r.all;
    assert.deepEqual(all.map((x) => [x.ok, x.code ?? null]), [[true, null], [true, null], [false, "NONCE_TOO_LOW"]]);
    assert.doesNotMatch(JSON.stringify(all), /KEY-/);
  });

  test("'already known' counts as accepted; another hash never does; all rejected -> ok false with codes only", async () => {
    const { signed, hash } = await signedTx();
    const known = client("k", async () => { throw new Error("already known"); });
    assert.equal((await broadcastRawTx([known], signed)).alreadyKnown, true);
    const liar = client("l", async () => fakeHash("other"));
    const down = client("d", async () => { throw Object.assign(new Error("fetch failed https://d.example/KEY-d"), { transport: true, network: true }); });
    const r = await broadcastRawTx([liar, down], signed, { expectedHash: hash });
    assert.equal(r.ok, false);
    assert.deepEqual(r.errors, ["0:HASH_MISMATCH", "1:RPC_TRANSPORT_ERROR"]);
    assert.doesNotMatch(JSON.stringify(r.errors), /KEY-d/);
    assert.equal(broadcastErrorCode(new Error("replacement transaction underpriced")), "UNDERPRICED");
    assert.equal(broadcastErrorCode(new Error("insufficient funds for gas * price + value")), "INSUFFICIENT_FUNDS");
    assert.equal(broadcastErrorCode(new Error("something odd https://x.example/KEY")), "RPC_REJECTED");
  });

  test("lookups: found anywhere -> the tx; every endpoint 'not known' -> null; any silent endpoint -> ambiguous", async () => {
    const h = fakeHash("tx1");
    const has = client("a", async () => ({ hash: h, nonce: "0x1" }));
    const none = client("b", async () => null);
    const fail = client("c", async () => { throw Object.assign(new Error("timeout"), { transport: true }); });
    assert.equal((await lookupTxAny([none, has], h)).hash, h);
    assert.equal(await lookupTxAny([none, none], h), null);
    await assert.rejects(lookupTxAny([none, fail], h), (e) => e.code === "TX_LOOKUP_AMBIGUOUS");
    await assert.rejects(lookupTxAny([client("w", async () => ({ hash: fakeHash("other") }))], h), (e) => e.code === "TX_LOOKUP_AMBIGUOUS", "an answer for another hash is not a clean 'not known'");
  });
});

// ---------------------------------------------------------------------------------------------------------------
describe("nonce cache + single pre-send round trip (audit item 5)", () => {
  const ME = ethers.Wallet.createRandom().address;
  /** A primary endpoint with programmable nonces. */
  function endpoint(state) {
    const f = fakeFetch((r) => {
      switch (r.method) {
        case "eth_getBlockByNumber": return { result: { number: hex(100), timestamp: hex(1_700_000_000), baseFeePerGas: hex(1n), gasLimit: hex(2_000_000) } };
        case "eth_getTransactionCount": return { result: hex(r.params[1] === "pending" ? state.pending : state.latest) };
        case "eth_getBalance": return { result: hex(10n ** 19n) };
        case "eth_call": return { error: { code: 3, message: "execution reverted", data: "0xaabbccdd01" } };
        case "eth_sendRawTransaction": state.sent.push(r.params[0]); return state.reject ? { error: { code: -32000, message: "nonce too low" } } : { result: ethers.keccak256(r.params[0]) };
        case "eth_getTransactionReceipt": return { result: state.receipt?.(r.params[0]) ?? null };
        case "eth_getTransactionByHash": return { result: state.known ? { hash: r.params[0] } : null };
        default: return { result: null };
      }
    });
    return { ...f, rpc: makeFastRpc("https://primary.example/KEY", { fetchImpl: f.fetchImpl }) };
  }
  // the sealed keeper_engine maybeExecute pre-send, call for call
  const presend = (prov) => Promise.allSettled([
    prov.send("eth_getBlockByNumber", ["latest", false]),
    prov.getTransactionCount(ME, "pending"),
    prov.getTransactionCount(ME, "latest"),
    prov.getBalance(ME),
    prov.send("eth_call", [{ to: ME, data: "0x" }, "latest"]),
  ]);

  test("warm cache: ONE POST carrying head, pending count, balance and re-simulation; 'latest' from memory", async () => {
    const s = { pending: 7, latest: 7, sent: [] };
    const ep = endpoint(s);
    const nonceCache = createNonceCache();
    nonceCache.set(ME, 7);
    const prov = createFastBroadcastProvider({ endpoints: [ep.rpc], nonceCache });
    const r = await presend(prov);
    assert.equal(ep.posts.length, 1, "a single round trip");
    const methods = ep.posts[0].body.map((b) => `${b.method}${b.method === "eth_getTransactionCount" ? `:${b.params[1]}` : ""}`);
    assert.deepEqual(methods.sort(), ["eth_call", "eth_getBalance", "eth_getBlockByNumber", "eth_getTransactionCount:pending"].sort());
    assert.equal(r[1].value, 7);
    assert.equal(r[2].value, 7);
    assert.equal(r[3].value, 10n ** 19n);
    assert.equal(r[4].status, "rejected");
    assert.equal(r[4].reason.data, "0xaabbccdd01", "the re-simulation's revert data reaches the sealed decoder");
    assert.equal(prov.stats().nonceHits, 1);
  });

  test("cold cache: pending and latest in the SAME POST; a pending mismatch re-reads latest (the sealed trip still sees it)", async () => {
    const s = { pending: 9, latest: 8, sent: [] };
    const ep = endpoint(s);
    const prov = createFastBroadcastProvider({ endpoints: [ep.rpc] });
    const r = await presend(prov);
    assert.equal(ep.posts.length, 1);
    assert.equal(ep.posts[0].body.filter((b) => b.method === "eth_getTransactionCount").length, 2);
    assert.equal(r[1].value, 9);
    assert.equal(r[2].value, 8, "pending != latest: the sealed maybeExecute trips the breaker as in v2.5");
    // cached 8 now, but an external transaction moved the chain: one extra round trip, the true values are returned
    s.pending = 10;
    s.latest = 10;
    ep.posts.length = 0;
    const r2 = await presend(prov);
    assert.equal(r2[1].value, 10);
    assert.equal(r2[2].value, 10);
    assert.equal(ep.posts.length, 2, "mismatch: one more round trip for latest");
    assert.equal(prov.stats().nonceMismatches, 1);
  });

  test("a valid mined receipt advances the cache to nonce + 1; a timeout or rejection invalidates it", async () => {
    const { w, signed, hash } = await signedTx({ nonce: 11 });
    const s = { pending: 11, latest: 11, sent: [] };
    s.receipt = (h) => (lc(h) === lc(hash) ? { transactionHash: hash, blockNumber: hex(101), gasUsed: hex(21_000), status: "0x1", effectiveGasPrice: hex(1_500_000_000n), logs: [] } : null);
    const ep = endpoint(s);
    const nonceCache = createNonceCache();
    const prov = createFastBroadcastProvider({ endpoints: [ep.rpc], nonceCache, receiptPollMs: 1 });
    await prov.broadcastTransaction(signed);
    const rc = await prov.waitForTransaction(hash, 1, 1_000);
    assert.equal(rc.status, 1);
    assert.equal(rc.gasUsed, 21_000n);
    assert.equal(rc.gasPrice, 1_500_000_000n);
    assert.equal(nonceCache.get(w.address), 12);
    // timeout
    const t2 = await signedTx({ nonce: 3 });
    let t = 0;
    const s2 = { pending: 3, latest: 3, sent: [] };
    const ep2 = endpoint(s2);
    const nc2 = createNonceCache();
    nc2.set(t2.w.address, 3);
    const prov2 = createFastBroadcastProvider({ endpoints: [ep2.rpc], nonceCache: nc2, now: () => t, sleepFn: async () => { t += 600; } });
    await prov2.broadcastTransaction(t2.signed);
    assert.equal(await prov2.waitForTransaction(t2.hash, 1, 1_000), null);
    assert.equal(nc2.get(t2.w.address), null, "TX_TIMEOUT invalidates");
    // all endpoints reject
    const t3 = await signedTx({ nonce: 4 });
    const s3 = { pending: 4, latest: 4, sent: [], reject: true };
    const ep3 = endpoint(s3);
    const nc3 = createNonceCache();
    nc3.set(t3.w.address, 4);
    const prov3 = createFastBroadcastProvider({ endpoints: [ep3.rpc], nonceCache: nc3 });
    await assert.rejects(prov3.broadcastTransaction(t3.signed), /BROADCAST_REJECTED_ALL: 0:NONCE_TOO_LOW/);
    assert.equal(nc3.get(t3.w.address), null);
  });

  test("a wrong-chain transaction is refused before any endpoint sees it", async () => {
    const t1 = await signedTx({ chainId: 1 });
    const s = { pending: 0, latest: 0, sent: [] };
    const ep = endpoint(s);
    const prov = createFastBroadcastProvider({ endpoints: [ep.rpc] });
    await assert.rejects(prov.broadcastTransaction(t1.signed), /chain id 1 is not 999/);
    assert.equal(s.sent.length, 0);
    assert.equal(await prov.getTransaction(t1.hash), null, "refused locally: 'not known' without asking");
  });

  test("toEthersReceipt keeps status / gas / logs and drops a malformed gas price (the sealed path charges the worst case)", () => {
    const rc = toEthersReceipt({ transactionHash: fakeHash("x"), blockNumber: "0x10", status: "0x0", gasUsed: "0x5208", effectiveGasPrice: "garbage", logs: [{ address: "0x1", topics: ["0x2"], data: "0x" }] });
    assert.equal(rc.status, 0);
    assert.equal(rc.gasUsed, 21_000n);
    assert.equal("gasPrice" in rc, false);
    assert.equal(rc.logs.length, 1);
  });
});

// ---------------------------------------------------------------------------------------------------------------
describe("pending-tx journal (durable before broadcast)", () => {
  test("write reads back; blockReason blocks; corrupt fails closed; settle removes only the matching record", () => {
    const dir = tmp("journal");
    const file = path.join(dir, "v3_pending_tx.json");
    const j = createTxJournal(file);
    assert.deepEqual(j.loadSync(), { none: true });
    assert.equal(j.blockReason(), null);
    const h = fakeHash("j1");
    const from = ethers.Wallet.createRandom().address;
    assert.equal(j.write({ hash: h, nonce: 4, from, gasLimit: "420000", maxFeePerGas: "3000000000" }), true);
    assert.equal(JSON.parse(fs.readFileSync(file, "utf-8")).schema, V3_PENDING_SCHEMA);
    assert.match(j.blockReason(), /^PENDING_TX_IN_FLIGHT: /);
    j.endFlight(h);
    assert.match(j.blockReason(), /^PENDING_TX_UNRECONCILED: /);
    assert.equal(j.settle(fakeHash("other")), true);
    assert.ok(fs.existsSync(file), "another hash never removes the record");
    assert.equal(j.settle(h), true);
    assert.equal(fs.existsSync(file), false);
    assert.equal(j.blockReason(), null);
    fs.writeFileSync(file, "{not json");
    const j2 = createTxJournal(file);
    j2.loadSync();
    assert.match(j2.blockReason(), /^PENDING_TX_RECORD_CORRUPT: .*not valid JSON/);
    fs.writeFileSync(file, JSON.stringify({ schema: V3_PENDING_SCHEMA, hash: "0x12", nonce: 1, from }));
    j2.loadSync();
    assert.match(j2.blockReason(), /an invalid record/);
  });

  test("the record is on disk BEFORE any endpoint receives the transaction, and blocks the next send", async () => {
    const dir = tmp("journal2");
    const file = path.join(dir, "v3_pending_tx.json");
    const journal = createTxJournal(file);
    const onDiskAtSend = [];
    const mk = (name) => makeFastRpc(`https://${name}.example/k`, {
      fetchImpl: async (u, init) => {
        const b = JSON.parse(init.body);
        const one = (r) => {
          if (r.method === "eth_sendRawTransaction") {
            onDiskAtSend.push(fs.existsSync(file) && JSON.parse(fs.readFileSync(file, "utf-8")).hash === lc(ethers.keccak256(r.params[0])));
            return { jsonrpc: "2.0", id: r.id, result: ethers.keccak256(r.params[0]) };
          }
          return { jsonrpc: "2.0", id: r.id, result: null };
        };
        return { status: 200, text: async () => JSON.stringify(Array.isArray(b) ? b.map(one) : one(b)) };
      },
    });
    const prov = createFastBroadcastProvider({ endpoints: [mk("a"), mk("b")], journal });
    const t1 = await signedTx({ nonce: 1 });
    await prov.broadcastTransaction(t1.signed);
    assert.deepEqual(onDiskAtSend, [true, true]);
    const t2 = await signedTx({ nonce: 2 });
    await assert.rejects(prov.broadcastTransaction(t2.signed), /BROADCAST_REFUSED: PENDING_TX_IN_FLIGHT/);
    assert.equal(onDiskAtSend.length, 2, "the refused transaction reached no endpoint");
    assert.equal(await prov.getTransaction(t2.hash), null);
  });

  test("an unwritable journal means nothing is sent", async () => {
    const dir = tmp("journal3");
    const asDir = path.join(dir, "v3_pending_tx.json");
    fs.mkdirSync(asDir);                                              // a directory where the file must go: rename fails
    const sent = [];
    const ep = makeFastRpc("https://a.example", { fetchImpl: async (u, init) => { sent.push(init.body); return { status: 200, text: async () => "{}" }; } });
    const prov = createFastBroadcastProvider({ endpoints: [ep], journal: createTxJournal(asDir) });
    const t1 = await signedTx();
    await assert.rejects(prov.broadcastTransaction(t1.signed), /PENDING_RECORD_UNWRITABLE/);
    assert.equal(sent.length, 0);
  });
});

// ---------------------------------------------------------------------------------------------------------------
describe("WS newHeads subscription", () => {
  class FakeWS {
    static all = [];
    constructor(url) {
      this.url = url;
      this.sent = [];
      this.handlers = {};
      FakeWS.all.push(this);
    }
    addEventListener(ev, fn) { (this.handlers[ev] ||= []).push(fn); }
    send(s) { this.sent.push(JSON.parse(s)); }
    close() { this.emit("close", {}); }
    emit(ev, payload) { for (const fn of this.handlers[ev] || []) fn(payload); }
  }
  const frame = (sub, n) => JSON.stringify({ jsonrpc: "2.0", method: "eth_subscription", params: { subscription: sub, result: { number: hex(n), timestamp: hex(1_700_000_000 + n), baseFeePerGas: hex(1n), gasLimit: hex(2_000_000) } } });

  test("subscribes on open, delivers only its own subscription's heads, reconnects with backoff, redacts the URL", () => {
    FakeWS.all = [];
    const heads = [];
    const status = [];
    const scheduled = [];
    const timers = { setTimeout: (fn, ms) => { scheduled.push({ fn, ms }); return { unref() {} }; }, clearTimeout: () => {} };
    const sub = subscribeNewHeads({ url: "wss://ws.example.com/WSKEY123", WebSocketImpl: FakeWS, onHead: (h) => heads.push(h.number), onStatus: (s) => status.push(s), timers, minBackoffMs: 100, silentTimeoutMs: 0 });
    assert.equal(sub.ok, true);
    const ws = FakeWS.all[0];
    ws.emit("open");
    assert.deepEqual(ws.sent[0].method, "eth_subscribe");
    assert.deepEqual(ws.sent[0].params, ["newHeads"]);
    ws.emit("message", { data: frame("0xs1", 5) });
    assert.deepEqual(heads, [], "no head before the subscription id is known");
    ws.emit("message", { data: JSON.stringify({ jsonrpc: "2.0", id: ws.sent[0].id, result: "0xs1" }) });
    ws.emit("message", { data: frame("0xs1", 6) });
    ws.emit("message", { data: frame("0xOTHER", 7) });
    ws.emit("message", { data: "garbage" });
    assert.deepEqual(heads, [6]);
    ws.close();
    assert.equal(scheduled.length, 1);
    assert.equal(scheduled[0].ms, 100);
    scheduled[0].fn();
    assert.equal(FakeWS.all.length, 2, "reconnected");
    FakeWS.all[1].close();
    assert.equal(scheduled[1].ms, 200, "exponential backoff");
    assert.ok(status.length > 0);
    assert.doesNotMatch(JSON.stringify(status), /WSKEY123/);
    sub.close();
    assert.equal(subscribeNewHeads({ url: "wss://x", WebSocketImpl: null, onHead() {} }).ok, false);
  });
  test("an open but SILENT socket is dropped and replaced after silentTimeoutMs; heads keep it alive; its late close never double-reconnects", () => {
    FakeWS.all = [];
    const heads = [];
    const status = [];
    const timers = { pending: [], setTimeout(fn, ms) { const t = { fn, ms, cleared: false, unref() {} }; this.pending.push(t); return t; }, clearTimeout(t) { if (t) t.cleared = true; } };
    const live = () => timers.pending.filter((t) => !t.cleared && t.ms === 15_000);
    const sub = subscribeNewHeads({ url: "wss://ws.example.com/K", WebSocketImpl: FakeWS, onHead: (h) => heads.push(h.number), onStatus: (s) => status.push(s.event), timers, minBackoffMs: 100 });
    const ws = FakeWS.all[0];
    assert.equal(live().length, 1, "the watchdog is armed from the moment the socket is created (default 15 s)");
    ws.emit("open");
    ws.emit("message", { data: JSON.stringify({ jsonrpc: "2.0", id: ws.sent[0].id, result: "0xs1" }) });
    const first = live()[0];
    ws.emit("message", { data: frame("0xs1", 9) });
    assert.deepEqual(heads, [9]);
    assert.equal(first.cleared, true, "a head re-arms the watchdog");
    assert.equal(live().length, 1);
    const fire = (t) => { t.cleared = true; t.fn(); };              // a fired timer is spent
    fire(live()[0]);                                                  // 15 s without a head on an OPEN socket
    assert.ok(status.includes("silent_timeout"));
    const reconnects = timers.pending.filter((t) => t.ms === 100);
    assert.equal(reconnects.length, 1, "exactly one reconnect scheduled (the stale socket's close event is ignored)");
    fire(reconnects[0]);
    assert.equal(FakeWS.all.length, 2, "a fresh socket replaced the silent one");
    assert.equal(timers.pending.filter((t) => t.ms === 100 || t.ms === 200).length, 1, "no second reconnect from the stale socket");
    sub.close();
    assert.equal(live().length, 0, "close() clears the watchdog");
  });

  test("a replaced (stale) socket's late open / messages never subscribe, reset backoff, set the id or deliver a head", () => {
    FakeWS.all = [];
    const heads = [];
    const status = [];
    const timers = { pending: [], setTimeout(fn, ms) { const t = { fn, ms, cleared: false, unref() {} }; this.pending.push(t); return t; }, clearTimeout(t) { if (t) t.cleared = true; } };
    const fire = (t) => { t.cleared = true; t.fn(); };
    const sub = subscribeNewHeads({ url: "wss://ws.example.com/K", WebSocketImpl: FakeWS, onHead: (h) => heads.push(h.number), onStatus: (s) => status.push(s.event), timers, minBackoffMs: 100 });
    const ws0 = FakeWS.all[0];
    fire(timers.pending.find((t) => t.ms === 15_000 && !t.cleared));   // silent before it even opened: replaced
    fire(timers.pending.find((t) => t.ms === 100 && !t.cleared));
    const ws1 = FakeWS.all[1];
    const opensBefore = status.filter((e) => e === "open").length;
    ws0.emit("open");                                                   // the stale socket finally opens
    assert.equal(ws0.sent.length, 0, "no eth_subscribe on the stale socket");
    assert.equal(status.filter((e) => e === "open").length, opensBefore);
    ws0.emit("message", { data: JSON.stringify({ jsonrpc: "2.0", id: 1, result: "0xstale" }) });
    ws0.emit("message", { data: frame("0xstale", 50) });
    assert.equal(sub.subscriptionId(), null, "the stale socket never sets the live subscription id");
    assert.deepEqual(heads, []);
    ws1.emit("open");
    ws1.emit("message", { data: JSON.stringify({ jsonrpc: "2.0", id: ws1.sent[0].id, result: "0xlive" }) });
    ws1.emit("message", { data: frame("0xlive", 51) });
    assert.deepEqual(heads, [51]);
    ws1.close();                                                        // the live socket closes: its watchdog is cleared
    assert.equal(timers.pending.filter((t) => t.ms === 15_000 && !t.cleared).length, 0);
    sub.close();
  });
});
