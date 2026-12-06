/**
 * W68 keepers_evm engineering pass (Lane B) - regression tests for:
 *   1. makeFailoverEvmRpc: a dead primary is not rediscovered (and its retries / timeouts paid) by every per-cycle client;
 *      the next endpoint is the retry, health is remembered across clients, the primary is re-probed off the hot path.
 *   2. Scanner round trips: the chain-id check and the head block leave together, and every candidate's eth_call +
 *      eth_estimateGas (plus the Avantis L1 data fee read) leave together, in bounded parallel.
 *      No check is dropped: a wrong chain still fails the scan with CHAIN_ID_MISMATCH and returns nothing.
 *   3. createKeeperBreaker: a HALT file that cannot be probed (any stat error but ENOENT) counts as present.
 *   4. Cross-vendor review of 239dd3a9 (tests marked "review"): an endpoint serves a chain-bound client only after
 *      its own eth_chainId matched; the recovery probe never promotes another chain; an answer to a request issued
 *      before a routing change cannot undo it; PegKeeper / Sky state and simulations are pinned to the scan's head
 *      block; CHAIN_ID_MISMATCH outranks configuration errors; an unreadable last_change fails the pool closed; a
 *      reply with another request's id is refused.
 * Pure node:test, no network, no keys.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import {
  GWEI,
  MULTICALL3_ADDRESS,
  WAD,
  allInOrder,
  createKeeperBreaker,
  encodeDynamicBytes,
  makeEvmRpc,
  makeFailoverEvmRpc,
  mapLimit,
  padBool,
  padUint256,
  parseDecimalToBigInt,
  simulateCallAndGas,
} from "../../evm_rpc.mjs";
import { PEG_KEEPER_SELECTORS, scanPegKeepersV2 } from "../../pegkeeper_v2.mjs";
import { SKY_SELECTORS, scanSkyBarkRedo } from "../../sky_bark_redo.mjs";
import { AVANTIS_SELECTORS, BASE_GAS_PRICE_ORACLE, scanAvantisBase } from "../../avantis_base_keeper.mjs";

const NOW_S = 1_800_000_000;
const KEEPER = "0x9999999999999999999999999999999999999999";
const w = (n) => padUint256(BigInt(n));
const tick = () => new Promise((resolve) => setImmediate(resolve));

// ---------------------------------------------------------------------------------------------------------------
// 1. Failover
// ---------------------------------------------------------------------------------------------------------------
const DEAD = "https://primary.example.invalid/SECRET_A";
const GOOD = "https://backup.example.invalid/SECRET_B";

/** fetch mock: `dead()` decides per request whether the primary throws; every request is logged as [host, method]. */
function failoverFetch({ dead = () => true, backupDead = () => false } = {}) {
  const log = [];
  const fetchImpl = async (url, init) => {
    const body = JSON.parse(init.body);
    const host = url === DEAD ? "primary" : "backup";
    log.push([host, body.method]);
    if (host === "primary" ? dead(body, log) : backupDead(body, log)) throw new Error(`ECONNREFUSED ${url}`);
    return { status: 200, text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, result: body.method === "eth_chainId" ? "0x1" : "0x64" }) };
  };
  return { fetchImpl, log, hits: (host, method = null) => log.filter(([h, m]) => h === host && (method === null || m === method)).length };
}

test("failover: a dead primary costs one attempt once, not four attempts and three backoff sleeps every cycle", async () => {
  const net = failoverFetch();
  const health = new Map();
  const sleeps = [];
  const realSetTimeout = globalThis.setTimeout;
  globalThis.setTimeout = (fn, ms, ...rest) => {
    if (ms > 0) sleeps.push(ms);
    return realSetTimeout(fn, 0, ...rest);
  };
  try {
    // keeper_runner builds a fresh failover client per cycle (main passes ethRpc: null): three cycles, three clients
    const perCycle = [];
    for (let cycle = 0; cycle < 3; cycle++) {
      const before = net.hits("primary");
      const rpc = makeFailoverEvmRpc([DEAD, GOOD], { fetchImpl: net.fetchImpl, health });
      assert.equal(await rpc.eth_blockNumber(), 100n);
      assert.equal(await rpc.eth_chainId(), 1n);
      assert.equal(rpc.activeIndex(), 1);
      perCycle.push(net.hits("primary") - before);
    }
    assert.deepEqual(perCycle, [1, 0, 0], "one attempt on the dead primary in cycle 1, none afterwards");
    assert.deepEqual(sleeps, [], "no retry backoff is slept on a dead endpoint while a healthy one answers");
  } finally {
    globalThis.setTimeout = realSetTimeout;
  }
});

test("failover: a demoted primary is re-probed off the hot path with eth_chainId, never with a live read", async () => {
  let primaryDead = true;
  const net = failoverFetch({ dead: () => primaryDead });
  const health = new Map();
  const switches = [];
  let clock = 1_000_000;
  const mk = () => makeFailoverEvmRpc([DEAD, GOOD], { fetchImpl: net.fetchImpl, health, now: () => clock, primaryRetryMs: 60_000, onSwitch: (s) => switches.push(s) });

  assert.equal(await mk().eth_blockNumber(), 100n);
  assert.equal(net.hits("primary", "eth_blockNumber"), 1);

  // probe due, primary still dead: the live read goes straight to the backup; only eth_chainId touches the primary
  clock += 60_000;
  const r2 = mk();
  assert.equal(await r2.eth_blockNumber(), 100n);
  await tick();
  assert.equal(net.hits("primary", "eth_blockNumber"), 1, "no live read was routed to the demoted primary");
  assert.equal(net.hits("primary", "eth_chainId"), 1, "one background probe");
  assert.equal(r2.activeIndex(), 1);

  // not due again yet: no further probe
  clock += 1_000;
  await mk().eth_blockNumber();
  await tick();
  assert.equal(net.hits("primary", "eth_chainId"), 1);

  // primary back: the next due probe promotes it for the following call
  primaryDead = false;
  clock += 60_000;
  const r3 = mk();
  await r3.eth_blockNumber();
  await tick();
  assert.equal(net.hits("primary", "eth_chainId"), 2);
  assert.equal(r3.activeIndex(), 0);
  assert.equal(switches.at(-1).reason, "primary_recovered");
  assert.ok(!JSON.stringify(switches).includes("SECRET"), "switch events stay redacted");
  const before = net.hits("backup");
  assert.equal(await mk().eth_blockNumber(), 100n);
  assert.equal(net.hits("backup"), before, "served by the recovered primary");
});

test("failover: when every endpoint fails its single attempt, the full retry policy still gets the answer", async () => {
  const seen = { primary: 0, backup: 0 };
  const net = failoverFetch({ dead: () => ++seen.primary <= 2, backupDead: () => ++seen.backup <= 1 });
  const rpc = makeFailoverEvmRpc([DEAD, GOOD], { fetchImpl: net.fetchImpl, health: new Map(), retryBaseMs: 1 });
  assert.equal(await rpc.eth_blockNumber(), 100n);
  assert.deepEqual(net.log.map(([h]) => h), ["primary", "backup", "primary", "primary"], "pass 1: one each; pass 2: primary with retries");
  assert.equal(rpc.activeIndex(), 0);
});

test("failover: a JSON-RPC error never demotes an endpoint, and a single endpoint keeps its own retries", async () => {
  const health = new Map();
  const revert = async (_url, init) => ({ status: 200, text: async () => JSON.stringify({ jsonrpc: "2.0", id: JSON.parse(init.body).id, error: { code: 3, message: "execution reverted", data: "0x" } }) });
  const a = makeFailoverEvmRpc([DEAD, GOOD], { fetchImpl: revert, health });
  await assert.rejects(() => a.eth_call({ to: KEEPER, data: "0xa2e62045" }), /reverted/);
  assert.equal(makeFailoverEvmRpc([DEAD, GOOD], { fetchImpl: revert, health }).activeIndex(), 0, "the primary is still the active endpoint");

  let attempts = 0;
  const single = makeFailoverEvmRpc([GOOD], {
    health: new Map(), retries: 1, retryBaseMs: 1,
    fetchImpl: async (_url, init) => {
      attempts += 1;
      if (attempts === 1) throw new Error("ECONNRESET");
      return { status: 200, text: async () => JSON.stringify({ jsonrpc: "2.0", id: JSON.parse(init.body).id, result: "0x64" }) };
    },
  });
  assert.equal(await single.eth_blockNumber(), 100n);
  assert.equal(attempts, 2);
});

// ----- review of 239dd3a9: chain binding, probe, routing epoch, response ids -----
const wire = (n) => `0x${BigInt(n).toString(16)}`;
const jsonReply = (body, result) => ({ status: 200, text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, result }) });

/** ABI-encode a Multicall3.aggregate3 return value from [{ success, returnData }]. */
function aggregate3Return(results) {
  const tuples = results.map(({ success, returnData }) => padBool(success) + w(64) + encodeDynamicBytes(returnData));
  let offset = BigInt(tuples.length) * 32n;
  const heads = tuples.map((tuple) => {
    const head = w(offset);
    offset += BigInt(tuple.length / 2);
    return head;
  });
  return `0x${w(32)}${w(results.length)}${heads.join("")}${tuples.join("")}`;
}

/** One mock chain node: answers every JSON-RPC request a one-pool PegKeeper scan makes (50 crvUSD to defend). */
function nodeReply(body, { chain = 1, number = 101, timestamp = NOW_S } = {}) {
  switch (body.method) {
    case "eth_chainId": return jsonReply(body, wire(chain));
    case "eth_blockNumber": return jsonReply(body, wire(number));
    case "eth_getBlockByNumber": return jsonReply(body, { number: wire(number), timestamp: wire(timestamp), baseFeePerGas: wire(10n * GWEI) });
    case "eth_estimateGas": return jsonReply(body, wire(200_000));
    case "eth_call":
      return jsonReply(body, body.params[0].to === MULTICALL3_ADDRESS.toLowerCase()
        ? aggregate3Return([50n * WAD, NOW_S - 5_000, 900, 10n ** 24n].map((v) => ({ success: true, returnData: `0x${w(v)}` })))
        : `0x${w(50n * WAD)}`);
    default: return jsonReply(body, `0x${"ab".repeat(32)}`);
  }
}

/** fetch mock over the two URLs: `handler(host, body)` answers; every request is logged with its block tag. */
function twoNodes(handler) {
  const log = [];
  const fetchImpl = async (url, init) => {
    const body = JSON.parse(init.body);
    const host = url === DEAD ? "primary" : "backup";
    log.push({ host, method: body.method, tag: ["eth_call", "eth_estimateGas"].includes(body.method) ? body.params[1] : null });
    return handler(host, body);
  };
  const hits = (host, method = null) => log.filter((r) => r.host === host && (method === null || r.method === method)).length;
  return { fetchImpl, log, hits };
}
const scanOnePool = (rpc, extra = {}) => scanPegKeepersV2({ rpc, pools: [POOLS[0]], ethPriceUsdWad: 3_000n * WAD, keeperAddress: KEEPER, nowS: () => NOW_S, ...extra });

test("review P1-1: a read that fails over is accepted only from an endpoint that itself reported the expected chain", async () => {
  // Primary: Ethereum, one HTTP 503 on its first block read. Backup: Base at block 77. The chain check passes on the
  // primary while the block read fails over: the Base block must never be returned as "chain 1".
  let primaryBlockReads = 0;
  const blip = (host, body, backup) => {
    if (host === "backup") return nodeReply(body, backup);
    if (body.method === "eth_getBlockByNumber" && ++primaryBlockReads === 1) return { status: 503, text: async () => "{}" };
    return nodeReply(body);
  };
  const wrong = twoNodes((host, body) => blip(host, body, { chain: 8453, number: 77 }));
  const rpc = makeFailoverEvmRpc([DEAD, GOOD], { fetchImpl: wrong.fetchImpl, health: new Map(), retryBaseMs: 1 });
  const res = await scanOnePool(rpc, { pools: [] });
  assert.equal(res.chainId, "1");
  assert.equal(res.blockNumber, "101", "served by the Ethereum primary on its retry, not block 77 from Base");
  assert.equal(wrong.hits("backup", "eth_chainId"), 1, "the backup was asked for its own chain id before its block could count");
  assert.equal(rpc.activeIndex(), 0, "an endpoint on another chain is never made the active one");

  // Same blip, backup on the right chain but at an older head: it serves the head only after its own chain check, and
  // the whole scan then reads that block (90), never a mix of two heads.
  primaryBlockReads = 0;
  const lagging = twoNodes((host, body) => blip(host, body, { number: 90 }));
  const rpc2 = makeFailoverEvmRpc([DEAD, GOOD], { fetchImpl: lagging.fetchImpl, health: new Map(), retryBaseMs: 1 });
  const res2 = await scanOnePool(rpc2);
  assert.equal(res2.blockNumber, "90");
  assert.equal(res2.ready, 1);
  const order = lagging.log.filter((r) => r.host === "backup").map((r) => r.method);
  assert.ok(order.includes("eth_chainId"), "the backup proved its chain");
  assert.deepEqual([...new Set(lagging.log.filter((r) => r.tag !== null).map((r) => r.tag))], ["0x5a"], "state and simulations all at block 90");

  // No endpoint on the expected chain can answer (primary dead, backup is Base): the scan errors, with the chain
  // verdict rather than the transport error, and without leaking the URLs.
  const dead = twoNodes((host, body) => {
    if (host === "primary") throw new Error(`ECONNREFUSED ${DEAD}`);
    return nodeReply(body, { chain: 8453, number: 77 });
  });
  const rpc3 = makeFailoverEvmRpc([DEAD, GOOD], { fetchImpl: dead.fetchImpl, health: new Map(), retries: 0 });
  await assert.rejects(() => scanOnePool(rpc3), (err) => /^CHAIN_ID_MISMATCH: expected 1, got 8453/.test(err.message) && !err.message.includes("SECRET"));
  await assert.rejects(() => rpc3.eth_blockNumber(), /CHAIN_ID_MISMATCH/, "later reads of this client stay bound to chain 1");
  assert.equal(dead.hits("backup", "eth_blockNumber"), 0, "a known wrong-chain endpoint is not even asked");
});

test("review P1-1: the recovery probe never promotes a primary that reports another chain", async () => {
  for (const bound of [false, true]) {
    let primaryDead = true;
    let clock = 1_000_000;
    const net = twoNodes((host, body) => {
      if (host === "backup") return nodeReply(body);
      if (primaryDead) throw new Error("ECONNREFUSED");
      return nodeReply(body, { chain: 8453, number: 77 });
    });
    const client = makeFailoverEvmRpc([DEAD, GOOD], { fetchImpl: net.fetchImpl, health: new Map(), now: () => clock, retries: 0 });
    if (bound) assert.equal(await client.verifyChainId(1), 1n);
    assert.equal(await client.eth_blockNumber(), 101n);
    assert.equal(client.activeIndex(), 1);

    primaryDead = false; // the primary URL answers again, but it is a Base node
    clock += 60_001;
    const probesBefore = net.hits("primary", "eth_chainId");
    assert.equal(await client.eth_blockNumber(), 101n);
    await tick();
    assert.equal(net.hits("primary", "eth_chainId"), probesBefore + 1, "the probe ran");
    assert.equal(client.activeIndex(), 1, `not promoted (${bound ? "expected chain known" : "compared with the serving endpoint"})`);
    assert.equal(await client.eth_blockNumber(), 101n, "still the Ethereum backup, not block 77");
    assert.equal(await client.verifyChainId(1), 1n);
    assert.equal(net.log.filter((r) => r.host === "primary" && r.method !== "eth_chainId").length, bound ? 0 : 1, "no live read reached the Base node");
  }
});

test("review P1-1: a client that already answered from another chain's endpoint does not verify, and that endpoint is demoted", async () => {
  // Primary is a Base node, backup is Ethereum. keeper_runner reads the ETH/USD feed before any scan names the chain.
  const net = twoNodes((host, body) => nodeReply(body, host === "primary" ? { chain: 8453, number: 77 } : {}));
  const health = new Map();
  const switches = [];
  const mk = () => makeFailoverEvmRpc([DEAD, GOOD], { fetchImpl: net.fetchImpl, health, onSwitch: (sw) => switches.push(sw.reason) });
  const cycle1 = mk();
  assert.equal(await cycle1.eth_blockNumber(), 77n, "a read made before the chain is known is served by the active endpoint");
  await assert.rejects(() => scanOnePool(cycle1), /CHAIN_ID_MISMATCH: expected 1, got 8453/, "the scan of that cycle is refused");
  await assert.rejects(() => cycle1.verifyChainId(1), /CHAIN_ID_MISMATCH/, "and stays refused for that client");
  assert.equal(cycle1.activeIndex(), 1, "the Base endpoint is no longer the active one");
  assert.match(switches[0], /^CHAIN_ID_MISMATCH/);

  const cycle2 = mk();
  assert.equal(await cycle2.eth_blockNumber(), 101n);
  const res = await scanOnePool(cycle2);
  assert.deepEqual([res.blockNumber, res.ready], ["101", 1], "the next cycle runs entirely on the Ethereum backup");
});

test("review P1-2: an answer to a read issued before the primary was promoted cannot demote it again", async () => {
  let primaryDead = true;
  let clock = 1_000_000;
  let gate = null;
  const net = twoNodes((host, body) => {
    if (host === "primary") {
      if (primaryDead) throw new Error("ECONNREFUSED");
      return nodeReply(body);
    }
    const reply = nodeReply(body, { number: 90, timestamp: NOW_S - 120 }); // the backup lags two minutes
    return gate && body.method === "eth_getBlockByNumber" ? gate.then(() => reply) : reply;
  });
  const health = new Map();
  const switches = [];
  const mk = () => makeFailoverEvmRpc([DEAD, GOOD], { fetchImpl: net.fetchImpl, health, now: () => clock, onSwitch: (sw) => switches.push(sw.reason) });
  assert.equal(await mk().eth_blockNumber(), 90n);
  primaryDead = false;

  for (let interval = 0; interval < 3; interval++) {
    clock += 60_001;
    let open;
    gate = new Promise((resolve) => { open = resolve; });
    const client = mk();
    const pending = client.eth_getBlockByNumber(); // issued while the backup is active; starts the probe (interval 0)
    await tick();
    assert.equal(client.activeIndex(), 0, "the probe promoted the recovered primary");
    open();
    gate = null;
    assert.equal((await pending).number, interval === 0 ? 90n : 101n);
    assert.equal(client.activeIndex(), 0, "the older backup answer did not select the backup again");
  }
  assert.equal(switches.length, 2, "one demotion, one recovery, nothing after");
  assert.equal(switches[1], "primary_recovered");

  // the next cycle's scan runs on the recovered primary (the lagging backup would be STALE_BLOCK_TELEMETRY, ready 0)
  const res = await scanOnePool(mk());
  assert.equal(res.blockNumber, "101");
  assert.equal(res.ready, 1);
});

test("review: a chain-bound client never sends a write to an endpoint that has not reported the expected chain", async () => {
  const net = twoNodes((host, body) => nodeReply(body, host === "primary" ? { chain: 8453 } : {}));
  const switches = [];
  const rpc = makeFailoverEvmRpc([DEAD, GOOD], { fetchImpl: net.fetchImpl, health: new Map(), expectedChainId: 1, onSwitch: (sw) => switches.push(sw) });
  await rpc.call("eth_sendRawTransaction", ["0x02"]);
  assert.equal(net.hits("primary", "eth_sendRawTransaction"), 0, "never sent to the Base endpoint, not even speculatively");
  assert.deepEqual(net.log.filter((r) => r.host === "backup").map((r) => r.method), ["eth_chainId", "eth_sendRawTransaction"], "chain check first, then the write");
  assert.equal(rpc.activeIndex(), 1);
  assert.match(switches[0].reason, /^CHAIN_ID_MISMATCH: expected 1, got 8453/);
  assert.ok(!JSON.stringify(switches).includes("SECRET"));
});

test("review: three cold per-cycle PegKeeper scans over a dead primary touch it in the first round trip only", async () => {
  const net = twoNodes((host, body) => {
    if (host === "primary") throw new Error("ECONNREFUSED");
    return nodeReply(body);
  });
  const health = new Map();
  const sleeps = [];
  const realSetTimeout = globalThis.setTimeout;
  globalThis.setTimeout = (fn, ms, ...rest) => {
    if (ms > 0) sleeps.push(ms);
    return realSetTimeout(fn, 0, ...rest);
  };
  try {
    const perCycle = [];
    for (let cycle = 0; cycle < 3; cycle++) {
      const before = net.hits("primary");
      const res = await scanOnePool(makeFailoverEvmRpc([DEAD, GOOD], { fetchImpl: net.fetchImpl, health }));
      assert.equal(res.ready, 1);
      perCycle.push(net.hits("primary") - before);
    }
    // cycle 1: the chain check and the head block leave together, so the dead primary gets those two requests at once
    assert.deepEqual(perCycle, [2, 0, 0]);
    assert.deepEqual(sleeps, [], "no retry backoff while a healthy endpoint answers");
  } finally {
    globalThis.setTimeout = realSetTimeout;
  }
});

test("review: a reply that carries another request's id is refused, never returned as this request's result", async () => {
  // a proxy that stamps every reply with id 1
  const stuck = async (_url, init) => {
    const body = JSON.parse(init.body);
    return { status: 200, text: async () => JSON.stringify({ jsonrpc: "2.0", id: 1, result: body.method === "eth_chainId" ? "0x1" : "0x64" }) };
  };
  const rpc = makeEvmRpc(GOOD, { fetchImpl: stuck });
  assert.equal(await rpc.eth_chainId(), 1n, "request 1 gets reply 1");
  await assert.rejects(() => rpc.eth_blockNumber(), (err) => err.transport === true && /response id mismatch/.test(err.message) && !err.message.includes("SECRET"));

  // a JSON-RPC error whose id the server could not echo (null) is still reported as that error
  const nullId = async () => ({ status: 200, text: async () => JSON.stringify({ jsonrpc: "2.0", id: null, error: { code: -32600, message: "invalid request" } }) });
  await assert.rejects(() => makeEvmRpc(GOOD, { fetchImpl: nullId }).eth_blockNumber(), (err) => err.rpcError === true && err.code === -32600);

  // behind the failover client the endpoint with mixed-up replies is treated as failed and the next one answers
  const mixed = twoNodes((host, body) => (host === "primary" ? jsonReply({ id: body.id + 1 }, "0x4d") : nodeReply(body)));
  const fo = makeFailoverEvmRpc([DEAD, GOOD], { fetchImpl: mixed.fetchImpl, health: new Map(), retries: 0 });
  assert.equal(await fo.eth_blockNumber(), 101n);
  assert.equal(fo.activeIndex(), 1);
});

// ---------------------------------------------------------------------------------------------------------------
// 2. Scanner round trips
// ---------------------------------------------------------------------------------------------------------------
/**
 * A scanner rpc whose every call takes one event-loop turn. `waves` counts sequential round trips: a call that starts
 * while nothing is in flight opens a new one; calls issued together share it.
 */
function waveRpc(handlers, { chainId = 1n } = {}) {
  const log = { waves: 0, inflight: 0, calls: [] };
  const wrap = (name, fn) => async (...args) => {
    log.calls.push(name);
    if (log.inflight === 0) log.waves += 1;
    log.inflight += 1;
    try {
      await tick();
      return await fn(...args);
    } finally {
      log.inflight -= 1;
    }
  };
  const base = {
    verifyChainId: async (expected) => {
      if (BigInt(expected) !== chainId) throw new Error(`CHAIN_ID_MISMATCH: expected ${expected}, got ${chainId}`);
      return chainId;
    },
    eth_getBlockByNumber: async () => ({ number: 20_000_000n, timestamp: BigInt(NOW_S), baseFeePerGas: 10n * GWEI, gasLimit: 30_000_000n }),
    eth_gasPrice: async () => 10n * GWEI,
    eth_estimateGas: async () => 200_000n,
    ...handlers,
  };
  const rpc = { log, redacted: "mock://rpc" };
  for (const [k, v] of Object.entries(base)) rpc[k] = wrap(k, v);
  return rpc;
}

const POOLS = ["0x1111111111111111111111111111111111111111", "0x2222222222222222222222222222222222222222", "0x3333333333333333333333333333333333333333"]
  .map((address, i) => ({ id: `pk${i}`, address }));
const pegMulticall = (profitOf) => async (calls) => calls.map((c) => ({
  success: true,
  returnData: `0x${w(c.callData === PEG_KEEPER_SELECTORS.estimateCallerProfit ? profitOf(c.target) : c.callData === PEG_KEEPER_SELECTORS.lastChange ? NOW_S - 5_000 : c.callData === PEG_KEEPER_SELECTORS.actionDelay ? 900 : 10n ** 24n)}`,
}));
const scanPeg = (rpc, extra = {}) => scanPegKeepersV2({ rpc, pools: POOLS, ethPriceUsdWad: 3_000n * WAD, keeperAddress: KEEPER, nowS: () => NOW_S, ...extra });

test("PegKeeper scan: chain check + head block share a round trip, then the state multicall at that block (2, was 3)", async () => {
  const rpc = waveRpc({ multicall3: pegMulticall(() => 0n), eth_call: async () => `0x${w(0)}` });
  const res = await scanPeg(rpc);
  assert.equal(res.scanned, 3);
  assert.equal(res.ready, 0);
  assert.deepEqual([...rpc.log.calls].sort(), ["eth_getBlockByNumber", "multicall3", "verifyChainId"]);
  assert.equal(rpc.log.waves, 2);
});

test("PegKeeper scan: every ready pool simulates in the same round trip, results keep pool order (3, was 3 + 2 per pool)", async () => {
  const profit = { [POOLS[0].address]: 50n * WAD, [POOLS[1].address]: 0n, [POOLS[2].address]: 70n * WAD };
  const rpc = waveRpc({ multicall3: pegMulticall((t) => profit[t]), eth_call: async (tx) => `0x${w(profit[tx.to])}` });
  const res = await scanPeg(rpc);
  assert.deepEqual(res.opportunities.map((o) => [o.poolId, o.action]), [["pk0", "SIMULATED_READY"], ["pk1", "SKIP"], ["pk2", "SIMULATED_READY"]]);
  assert.equal(res.opportunities[2].simReturnedProfitRaw, (70n * WAD).toString());
  assert.equal(rpc.log.calls.filter((c) => c === "eth_call").length, 2);
  assert.equal(rpc.log.calls.filter((c) => c === "eth_estimateGas").length, 2);
  assert.equal(rpc.log.waves, 3);
});

test("PegKeeper scan: a wrong chain still fails with CHAIN_ID_MISMATCH and returns nothing, whatever raced it", async () => {
  // the multicall on the wrong chain answers garbage first; the chain verdict must still be the error reported
  const rpc = waveRpc({ multicall3: async () => { throw new Error("MULTICALL3_LENGTH_MISMATCH: wrong chain garbage"); }, eth_call: async () => "0x" }, { chainId: 8453n });
  await assert.rejects(() => scanPeg(rpc), /CHAIN_ID_MISMATCH/);
  assert.equal(rpc.log.calls.includes("eth_call"), false, "no candidate was simulated");
});

test("PegKeeper scan: a failed simulation reports the eth_call revert, not whichever error arrived first", async () => {
  const revert = Object.assign(new Error("execution reverted"), { data: `0x08c379a0${w(32)}${w(4)}${Buffer.from("peg!").toString("hex").padEnd(64, "0")}` });
  const rpc = waveRpc({
    multicall3: pegMulticall(() => 50n * WAD),
    eth_estimateGas: async () => { throw new Error("gas estimation failed first"); },
    eth_call: async () => { await tick(); throw revert; },
  });
  const res = await scanPeg(rpc, { pools: POOLS.slice(0, 1) });
  assert.equal(res.ready, 0);
  assert.equal(res.opportunities[0].skipReason, "SIMULATION_FAILED: Error(peg!)");
});

const DOG = "0xd0d0d0d0d0d0d0d0d0d0d0d0d0d0d0d0d0d0d0d0";
const VAT = "0x7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a";
const CLIP = "0xc1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1";
const ok = (hex) => ({ success: true, returnData: `0x${hex}` });
function skyAnswer(c) {
  const sel = c.callData.slice(0, 10);
  if (c.target === DOG && sel === SKY_SELECTORS.dogHole) return ok(w(10n ** 53n));
  if (c.target === DOG && sel === SKY_SELECTORS.dogDirt) return ok(w(0));
  if (c.target === DOG && sel === SKY_SELECTORS.dogIlks) return ok(w(BigInt(CLIP)) + w(113n * 10n ** 16n) + w(10n ** 52n) + w(0));
  if (c.target === VAT && sel === SKY_SELECTORS.vatIlks) return ok(w(0) + w(10n ** 27n) + w(1_000n * 10n ** 27n) + w(0) + w(10n ** 48n));
  if (c.target === VAT && sel === SKY_SELECTORS.vatUrns) return ok(w(10n * WAD) + w(20_000n * WAD)); // 10 ETH x $1,000 < $20,000 debt
  if (sel === SKY_SELECTORS.clipperTip) return ok(w(300n * 10n ** 45n));
  if (sel === SKY_SELECTORS.clipperChip) return ok(w(10n ** 15n));
  if (sel === SKY_SELECTORS.clipperTail) return ok(w(8_400));
  if (sel === SKY_SELECTORS.clipperCusp) return ok(w(4n * 10n ** 26n));
  if (sel === SKY_SELECTORS.clipperChost) return ok(w(0));
  if (sel === SKY_SELECTORS.clipperIlk) return ok(Buffer.from("ETH-A").toString("hex").padEnd(64, "0"));
  if (sel === SKY_SELECTORS.clipperSales) return ok(w(0) + w(50_000n * 10n ** 45n) + w(10n * WAD) + w(BigInt(DOG)) + w(NOW_S - 9_000) + w(3_000n * 10n ** 27n));
  if (sel === SKY_SELECTORS.clipperStatus) return ok(w(1) + w(2_900n * 10n ** 27n) + w(10n * WAD) + w(50_000n * 10n ** 45n));
  return { success: false, returnData: "0x" };
}

test("Sky scan: 3 barks + 3 redos in 6 round trips (was 17), opportunities stay in vault-then-auction order", async () => {
  const rpc = waveRpc({ multicall3: async (calls) => calls.map(skyAnswer), eth_call: async () => `0x${w(7)}` });
  const vaults = ["a", "b", "c"].map((d) => ({ ilk: "ETH-A", urn: `0x${d.repeat(40)}` }));
  const auctions = [1, 2, 3].map((auctionId) => ({ ilk: "ETH-A", clipper: CLIP, auctionId }));
  const res = await scanSkyBarkRedo({ rpc, dogAddress: DOG, vatAddress: VAT, keeperAddress: KEEPER, vaults, auctions, ethPriceUsdWad: 3_000n * WAD });
  assert.equal(res.ready, 6);
  assert.deepEqual(res.opportunities.map((o) => o.urn ?? o.auctionId), [...vaults.map((v) => v.urn), "1", "2", "3"]);
  assert.ok(res.opportunities.every((o) => o.action === "SIMULATED_READY" && o.simulated === true));
  assert.equal(res.opportunities[0].simAuctionId, "7");
  assert.equal(res.blockNumber, "20000000");
  // [chain + block] [vault multicall] [clipper tip/chip] [3 bark sims] [auction multicall] [3 redo sims]
  assert.equal(rpc.log.waves, 6);
  assert.equal(rpc.log.calls.filter((c) => c === "eth_call").length, 6);
});

test("Sky scan: a wrong chain fails closed with CHAIN_ID_MISMATCH before any candidate is evaluated", async () => {
  const rpc = waveRpc({ multicall3: async (calls) => calls.map(skyAnswer), eth_call: async () => "0x" }, { chainId: 8453n });
  await assert.rejects(
    () => scanSkyBarkRedo({ rpc, dogAddress: DOG, vatAddress: VAT, keeperAddress: KEEPER, vaults: [{ ilk: "ETH-A", urn: `0x${"a".repeat(40)}` }], ethPriceUsdWad: 3_000n * WAD }),
    /CHAIN_ID_MISMATCH/,
  );
  assert.equal(rpc.log.calls.includes("eth_call"), false);
  // nothing to scan: the chain check still runs before the (empty) result is returned
  await assert.rejects(() => scanSkyBarkRedo({ rpc, keeperAddress: KEEPER, ethPriceUsdWad: 3_000n * WAD }), /CHAIN_ID_MISMATCH/);
});

const TRADING = "0x8888888888888888888888888888888888888881";
const avantisTrade = (tradeIndex) => ({
  tradeId: `tp-${tradeIndex}`, trader: "0x8888888888888888888888888888888888888882", pairIndex: 0n, tradeIndex: BigInt(tradeIndex), market: "ETH/USD", side: "long",
  collateralUsdWad: parseDecimalToBigInt("500", 18), notionalUsdWad: parseDecimalToBigInt("5000", 18), openPriceUsdWad: parseDecimalToBigInt("3000", 18),
  tpPriceUsdWad: parseDecimalToBigInt("3350", 18), executionFeeUsdWad: parseDecimalToBigInt("1.20", 18),
});
const baseBlock = async () => ({ number: 30_000_000n, timestamp: BigInt(NOW_S), baseFeePerGas: 5_000_000n, gasLimit: 60_000_000n }); // 0.005 gwei
const scanAvantis = (rpc, trades) => scanAvantisBase({
  rpc, tradingContract: TRADING, keeperAddress: KEEPER, ethPriceUsdWad: 3_000n * WAD, nowS: () => NOW_S, trades,
  oracleQuotes: { "ETH/USD": { priceUsdWad: parseDecimalToBigInt("3400", 18), publishTimeS: NOW_S - 3, priceUpdateData: ["0xabcd"] } },
});

test("Avantis scan: L1 data fee read + eth_call + eth_estimateGas of every trade share one round trip (was 2 + 3 per trade)", async () => {
  const rpc = waveRpc({ eth_getBlockByNumber: baseBlock, eth_call: async (tx) => (tx.to === BASE_GAS_PRICE_ORACLE ? `0x${w(10_000_000_000_000n)}` : "0x") }, { chainId: 8453n });
  const res = await scanAvantis(rpc, [avantisTrade(1), avantisTrade(2)]);
  assert.deepEqual(res.opportunities.map((o) => [o.tradeId, o.action]), [["tp-1", "SIMULATED_READY"], ["tp-2", "SIMULATED_READY"]]);
  assert.equal(res.opportunities[0].l1DataFeeWei, "10000000000000", "the L1 data fee is still charged in the net check");
  assert.ok(res.opportunities[0].tx.data.startsWith(AVANTIS_SELECTORS.executeLimitOrder));
  assert.equal(rpc.log.waves, 2);
});

test("Avantis scan: an unreadable L1 fee oracle still fails the trade closed (and the raced simulation is never unhandled)", async () => {
  const rpc = waveRpc({
    eth_getBlockByNumber: baseBlock,
    eth_call: async (tx) => { throw new Error(tx.to === BASE_GAS_PRICE_ORACLE ? "oracle down" : "execution reverted"); },
    eth_estimateGas: async () => { throw new Error("execution reverted"); },
  }, { chainId: 8453n });
  const res = await scanAvantis(rpc, [avantisTrade(1)]);
  await tick();
  assert.equal(res.ready, 0);
  assert.match(res.opportunities[0].skipReason, /^L1_FEE_ORACLE_FAILED: oracle down/);
});

// ----- review of 239dd3a9: block pinning, error precedence, last_change -----
test("review P2-1: PegKeeper reads state and simulates at the reported head block, not at whatever `latest` is by then", async () => {
  // The chain moves 100 -> 101 while the head read is in flight. At block 100 the pool had nothing to defend.
  let latest = 100n;
  const tags = [];
  const stateAt = (tag) => {
    tags.push(tag);
    return tag === undefined || tag === "latest" ? latest : BigInt(tag);
  };
  const rpc = {
    verifyChainId: async () => 1n,
    eth_getBlockByNumber: async () => {
      await tick();
      latest = 101n;
      return { number: 101n, timestamp: BigInt(NOW_S), baseFeePerGas: 10n * GWEI };
    },
    multicall3: async (calls, opts = {}) => pegMulticall(() => (stateAt(opts.blockTag) === 101n ? 50n * WAD : 0n))(calls),
    eth_call: async (_tx, tag) => `0x${w(stateAt(tag) === 101n ? 50n * WAD : 0n)}`,
    eth_estimateGas: async (_tx, tag) => {
      stateAt(tag);
      return 200_000n;
    },
  };
  const res = await scanPeg(rpc, { pools: POOLS.slice(0, 1) });
  assert.equal(res.blockNumber, "101");
  assert.deepEqual(tags, [101n, 101n, 101n], "multicall, eth_call and eth_estimateGas all carry the head block's number");
  assert.equal(res.ready, 1);
  assert.equal(res.opportunities[0].skipReason, null);
});

test("review P2-1: Sky pins every multicall and simulation to the head block; Avantis reads its head before any simulation", async () => {
  const tags = [];
  const sky = waveRpc({
    multicall3: async (calls, opts = {}) => { tags.push(opts.blockTag); return calls.map(skyAnswer); },
    eth_call: async (_tx, tag) => { tags.push(tag); return `0x${w(7)}`; },
    eth_estimateGas: async (_tx, tag) => { tags.push(tag); return 200_000n; },
  });
  const vaults = ["a", "b", "c"].map((d) => ({ ilk: "ETH-A", urn: `0x${d.repeat(40)}` }));
  const auctions = [1, 2, 3].map((auctionId) => ({ ilk: "ETH-A", clipper: CLIP, auctionId }));
  const res = await scanSkyBarkRedo({ rpc: sky, dogAddress: DOG, vatAddress: VAT, keeperAddress: KEEPER, vaults, auctions, ethPriceUsdWad: 3_000n * WAD });
  assert.equal(res.ready, 6);
  assert.equal(tags.length, 3 + 12, "3 multicalls + 6 x (eth_call + eth_estimateGas)");
  assert.deepEqual([...new Set(tags)], [20_000_000n], "all at the reported head block");
  assert.deepEqual(sky.log.calls.slice(0, 2).sort(), ["eth_getBlockByNumber", "verifyChainId"], "nothing is read before the head is known");

  // Avantis never issued state reads together with its head read (same order as before the PR): pinned here.
  const avantis = waveRpc({ eth_getBlockByNumber: baseBlock, eth_call: async (tx) => (tx.to === BASE_GAS_PRICE_ORACLE ? `0x${w(10_000_000_000_000n)}` : "0x") }, { chainId: 8453n });
  await scanAvantis(avantis, [avantisTrade(1)]);
  assert.deepEqual(avantis.log.calls.slice(0, 2).sort(), ["eth_getBlockByNumber", "verifyChainId"]);
});

test("review P2-2: CHAIN_ID_MISMATCH outranks a malformed block and a malformed configuration, in either arrival order", async () => {
  const wrongChain = (chainSlow) => ({
    verifyChainId: async () => {
      if (chainSlow) await tick();
      throw new Error("CHAIN_ID_MISMATCH: expected 1, got 8453");
    },
    eth_getBlockByNumber: async () => {
      if (!chainSlow) await tick();
      throw new Error("MALFORMED_BLOCK_RESPONSE");
    },
    multicall3: async () => { throw new Error("MULTICALL3_LENGTH_MISMATCH"); },
  });
  const sky = (rpc, extra) => scanSkyBarkRedo({ rpc, ethPriceUsdWad: WAD, keeperAddress: KEEPER, ...extra });
  const scans = {
    "peg": (rpc) => scanPeg(rpc),
    "peg, invalid pool address": (rpc) => scanPeg(rpc, { pools: [{ address: "bad" }] }),
    "peg, invalid profit selector": (rpc) => scanPeg(rpc, { pools: [{ address: POOLS[0].address, estimateCallerProfitSelector: "nope" }] }),
    "sky": (rpc) => sky(rpc, {}),
    "sky, vaults without a Dog address": (rpc) => sky(rpc, { vaults: [{}] }),
    "sky, invalid auction clipper": (rpc) => sky(rpc, { auctions: [{ clipper: "bad", auctionId: 1 }] }),
    "avantis": (rpc) => scanAvantisBase({ rpc, ethPriceUsdWad: WAD, keeperAddress: KEEPER, tradingContract: TRADING }),
  };
  for (const [name, run] of Object.entries(scans)) {
    for (const chainSlow of [false, true]) {
      await assert.rejects(() => run(wrongChain(chainSlow)), /CHAIN_ID_MISMATCH/, `${name}, chain verdict ${chainSlow ? "last" : "first"}`);
    }
  }
  // on the right chain the configuration error is still reported
  const right = () => waveRpc({ multicall3: async (calls) => calls.map(skyAnswer), eth_call: async () => "0x" });
  await assert.rejects(() => scanPeg(right(), { pools: [{ address: "bad" }] }), /pools\[0\]\.address/);
  await assert.rejects(() => sky(right(), { vaults: [{}] }), /dogAddress/);
});

test("review: an unreadable PegKeeper last_change fails the pool closed instead of reading as \"no cooldown\"", async () => {
  for (const unreadable of [{ success: false, returnData: "0x" }, { success: true, returnData: "0x" }]) {
    const rpc = waveRpc({
      multicall3: async (calls) => (await pegMulticall(() => 50n * WAD)(calls)).map((r, i) => (calls[i].callData === PEG_KEEPER_SELECTORS.lastChange ? unreadable : r)),
      eth_call: async () => `0x${w(50n * WAD)}`,
    });
    const res = await scanPeg(rpc, { pools: POOLS.slice(0, 1) });
    assert.equal(res.ready, 0);
    assert.deepEqual([res.opportunities[0].action, res.opportunities[0].skipReason], ["SKIP", "LAST_CHANGE_UNREADABLE"]);
    assert.equal(rpc.log.calls.includes("eth_call"), false, "the pool is not simulated");
  }
});

test("mapLimit / allInOrder / simulateCallAndGas: bounded, ordered, first error in list order wins", async () => {
  let inflight = 0;
  let peak = 0;
  const out = await mapLimit([5, 4, 3, 2, 1, 0], 2, async (v, i) => {
    inflight += 1;
    peak = Math.max(peak, inflight);
    for (let k = 0; k < v; k++) await tick();
    inflight -= 1;
    return `${i}:${v}`;
  });
  assert.deepEqual(out, ["0:5", "1:4", "2:3", "3:2", "4:1", "5:0"]);
  assert.equal(peak, 2);
  assert.deepEqual(await mapLimit([], 8, async () => 1), []);
  await assert.rejects(() => mapLimit([1, 2, 3], 3, async (v) => { if (v === 2) throw new Error("boom"); return v; }), /boom/);

  const late = (ms, err) => new Promise((_, reject) => setTimeout(() => reject(new Error(err)), ms));
  await assert.rejects(() => allInOrder([late(5, "first in list"), Promise.reject(new Error("first in time"))]), /first in list/);
  assert.deepEqual(await allInOrder([null, Promise.resolve(2), 3]), [null, 2, 3]);

  const rpc = { eth_call: async () => { await tick(); throw new Error("call revert"); }, eth_estimateGas: async () => { throw new Error("estimate revert"); } };
  await assert.rejects(() => simulateCallAndGas(rpc, {}), /call revert/);
  assert.deepEqual(await simulateCallAndGas({ eth_call: async () => "0x01", eth_estimateGas: async () => 21_000n }, {}), { ret: "0x01", gas: 21_000n });
});

// ---------------------------------------------------------------------------------------------------------------
// 3. Breaker HALT probe
// ---------------------------------------------------------------------------------------------------------------
test("breaker: a HALT file that cannot be probed counts as present, and a tripped breaker is not reset by the error", () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "apex-w68-breaker-"));
  const haltPath = path.join(dir, "HALT");
  const realStat = fs.statSync;
  try {
    const b = createKeeperBreaker({ statePath: path.join(dir, "breaker_state.json"), haltPath, maxConsecutiveReverts: 1 });
    assert.equal(b.check().ok, true);
    assert.equal(b.recordRevert({ gasUsdWad: 1n, reason: "LIVE_TX_REVERTED" }).ok, false);
    assert.equal(fs.existsSync(haltPath), true);

    // the volume / directory holding HALT becomes unreadable (EACCES): the old existsSync probe read that as "removed"
    fs.statSync = (p, ...rest) => {
      if (path.resolve(String(p)) === path.resolve(haltPath)) throw Object.assign(new Error("EACCES: permission denied"), { code: "EACCES" });
      return realStat(p, ...rest);
    };
    const blind = b.check();
    assert.equal(blind.ok, false);
    assert.equal(blind.reason, "HALT_PROBE_ERROR:EACCES");
    assert.equal(blind.halted, true);
    assert.match(blind.tripped, /MAX_CONSECUTIVE_REVERTS_EXCEEDED/, "the trip survives the probe error");
    fs.statSync = realStat;

    // readable again and the owner removes HALT: the designed resume still works
    fs.rmSync(haltPath);
    assert.equal(b.check().ok, true);

    // a fresh breaker with an unprobeable HALT path is halted too (never "no file, carry on")
    fs.statSync = (p, ...rest) => {
      if (path.resolve(String(p)) === path.resolve(haltPath)) throw Object.assign(new Error("EIO"), { code: "EIO" });
      return realStat(p, ...rest);
    };
    assert.equal(createKeeperBreaker({ haltPath }).check().reason, "HALT_PROBE_ERROR:EIO");
  } finally {
    fs.statSync = realStat;
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("breaker: a HALT file inside a directory the process may not search is honoured (POSIX, real permissions)", { skip: process.platform === "win32" || process.getuid?.() === 0 }, () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "apex-w68-breaker-posix-"));
  const locked = path.join(dir, "locked");
  fs.mkdirSync(locked);
  const haltPath = path.join(locked, "HALT");
  fs.writeFileSync(haltPath, "owner halt\n");
  try {
    fs.chmodSync(locked, 0o000);
    const st = createKeeperBreaker({ haltPath }).check();
    assert.equal(st.ok, false);
    assert.equal(st.reason, "HALT_PROBE_ERROR:EACCES");
  } finally {
    fs.chmodSync(locked, 0o700);
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
