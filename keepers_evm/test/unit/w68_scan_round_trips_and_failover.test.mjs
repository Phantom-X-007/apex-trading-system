/**
 * W68 keepers_evm engineering pass (Lane B) - regression tests for:
 *   1. The RPC layer's three rules (cross-vendor review of 713d3dc2, tests marked "design" / "review r2"):
 *        - routing memory is across cycles, verification is per scan (nothing an endpoint said is trusted later);
 *        - one scan = one endpoint = one block hash, no failover inside a scan;
 *        - no unbound use: a client without its chain reads nothing, and no client ever sends a transaction.
 *      Plus what the PR set out to do: a dead primary is not rediscovered (and its retries / timeouts paid) by every
 *      per-cycle client, and a recovered or fresher endpoint is taken up at the start of the next scan.
 *   2. Scanner round trips: the chain-id check and the head block leave together, and every candidate's eth_call +
 *      eth_estimateGas (plus the Avantis L1 data fee read) leave together, in bounded parallel.
 *   3. createKeeperBreaker: a HALT file that cannot be probed (any stat error but ENOENT) counts as present.
 *   4. The round-1 review of 239dd3a9 (tests marked "review"), kept closed.
 * Pure node:test, no network, no keys. Nothing here signs or sends: the fixtures throw on any method that is not a read.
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
  blockHashTag,
  createKeeperBreaker,
  encodeDynamicBytes,
  failoverHealthKey,
  makeEvmRpc,
  makeFailoverEvmRpc,
  mapLimit,
  openScan,
  padBool,
  padUint256,
  parseDecimalToBigInt,
  resetFailoverHealth,
  simulateCallAndGas,
} from "../../evm_rpc.mjs";
import { PEG_KEEPER_SELECTORS, scanPegKeepersV2 } from "../../pegkeeper_v2.mjs";
import { SKY_SELECTORS, discoverSkyAuctions, scanSkyBarkRedo } from "../../sky_bark_redo.mjs";
import { AVANTIS_SELECTORS, BASE_GAS_PRICE_ORACLE, scanAvantisBase } from "../../avantis_base_keeper.mjs";
import { loadRunnerConfig, runKeeperCycle } from "../../keeper_runner.mjs";
import { buildKeeperLivePlans } from "../../keeper_live_plans.mjs";
import { answerBatch, parentOf } from "./attested_multicall_fixture.mjs";

const NOW_S = 1_800_000_000;
const KEEPER = "0x9999999999999999999999999999999999999999";
const w = (n) => padUint256(BigInt(n));
const tick = () => new Promise((resolve) => setImmediate(resolve));
const POOLS = ["0x1111111111111111111111111111111111111111", "0x2222222222222222222222222222222222222222", "0x3333333333333333333333333333333333333333"]
  .map((address, i) => ({ id: `pk${i}`, address, lpTokenAddress: `0x${"abc"[i].repeat(40)}` }));

// ---------------------------------------------------------------------------------------------------------------
// 1. RPC layer: mock chain nodes
// ---------------------------------------------------------------------------------------------------------------
const PRIMARY = "https://primary.example.invalid/SECRET_A";
const BACKUP = "https://backup.example.invalid/SECRET_B";
const BASE_URL = "https://base.example.invalid/SECRET_C";
const HOSTS = { [PRIMARY]: "primary", [BACKUP]: "backup", [BASE_URL]: "base" };
const wire = (n) => `0x${BigInt(n).toString(16)}`;
/** A block hash that names its chain and fork, so a trace shows which block a read was pinned to. */
const hashOf = (label) => `0x${Buffer.from(label).toString("hex").padEnd(64, "0").slice(0, 64)}`;
const ETH_HEAD = hashOf("eth-101");
const jsonReply = (body, result) => ({ status: 200, text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, result }) });
const jsonError = (body, code, message, data) => ({ status: 200, text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, error: { code, message, ...(data ? { data } : {}) } }) });
const http503 = () => ({ status: 503, text: async () => "{}" });
const okWord = (v) => ({ success: true, returnData: `0x${w(v)}` });
const UNREADABLE = { success: false, returnData: "0x" };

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

/**
 * One mock chain node. It answers what a one-pool PegKeeper scan asks (50 crvUSD to defend by default) and, like a
 * real node, serves state ONLY at a block hash it has: a read pinned to another chain's or fork's block is "header
 * not found", and a read that is not pinned to a hash at all is rejected (so every test proves the pin). Any method
 * that is not a read throws: nothing in this file may send a transaction.
 */
function nodeReply(body, {
  chain = 1, number = 101, hash = ETH_HEAD, parentHash = parentOf(hash), timestamp = NOW_S, baseFee = 10n * GWEI, profit = 50n * WAD, simProfit = profit,
  gas = 200_000, lastChange = okWord(NOW_S - 5_000), actionDelay = okWord(900), call = null, feed = null,
} = {}) {
  switch (body.method) {
    case "eth_chainId": return jsonReply(body, wire(chain));
    case "eth_getBlockByNumber":
      return jsonReply(body, { number: wire(number), hash, parentHash, timestamp: wire(timestamp), ...(baseFee === null ? {} : { baseFeePerGas: wire(baseFee) }) });
    case "eth_call":
    case "eth_estimateGas": {
      const tag = body.params[1];
      if (!tag || typeof tag !== "object" || tag.requireCanonical !== true) return jsonError(body, -32602, "fixture: this read is not pinned to a block hash");
      if (tag.blockHash !== hash) return jsonError(body, -32000, "header not found");
      const custom = call?.(body);
      if (custom) return custom;
      if (body.method === "eth_estimateGas") return jsonReply(body, wire(gas));
      // a batch answers its attestation reads from THIS node's chain, block and parent (review r3)
      return jsonReply(body, body.params[0].to === MULTICALL3_ADDRESS.toLowerCase()
        ? answerBatch(body.params[0].data, { chain, number, parentHash }, (calls) => calls.map((c) => {
          if (feed && c.target === feed.address.toLowerCase()) {
            if (feed.fail) return UNREADABLE;
            const updatedAt = feed.updatedAt ?? timestamp - 1;
            return c.callData === "0x313ce567" ? okWord(8) : { success: true, returnData: `0x${[1, BigInt(feed.usd) * 10n ** 8n, updatedAt, updatedAt, 1].map(w).join("")}` };
          }
          if (c.callData === PEG_KEEPER_SELECTORS.lastChange) return lastChange;
          if (c.callData === PEG_KEEPER_SELECTORS.actionDelay) return actionDelay;
          if (c.callData === PEG_KEEPER_SELECTORS.debt) return okWord(10n ** 24n);
          return okWord(profit);
        }))
        : `0x${w(simProfit)}`);
    }
    case "eth_getCode":
      return body.params[1]?.blockHash === hash && body.params[1].requireCanonical === true ? jsonReply(body, "0x6000") : jsonError(body, -32000, "header not found");
    default: throw new Error(`fixture: ${body.method} must never be sent`);
  }
}

/** fetch mock: `handler(host, body, init)` answers; every request is logged as { host, method, at: pinned hash }. */
function network(handler) {
  const log = [];
  const fetchImpl = async (url, init) => {
    const body = JSON.parse(init.body);
    const host = HOSTS[url];
    assert.ok(host, "only the fixture URLs are ever fetched");
    log.push({ host, method: body.method, at: ["eth_call", "eth_estimateGas", "eth_getCode"].includes(body.method) ? (body.params[1]?.blockHash ?? body.params[1] ?? "unpinned") : null });
    return handler(host, body, init);
  };
  const hits = (host, method = null) => log.filter((r) => r.host === host && (method === null || r.method === method)).length;
  /** Requests to `host` other than the opening round trip of a scan (its chain-id check and the head read sent with it). */
  const reads = (host) => log.filter((r) => r.host === host && !["eth_chainId", "eth_getBlockByNumber"].includes(r.method));
  return { fetchImpl, log, hits, reads };
}
const refused = () => { throw new Error("ECONNREFUSED (fixture)"); };
const client = (net, opts = {}, urls = [PRIMARY, BACKUP]) => makeFailoverEvmRpc(urls, { fetchImpl: net.fetchImpl, health: new Map(), expectedChainId: 1, retries: 0, ...opts });
const scanOnePool = (rpc, extra = {}) => scanPegKeepersV2({ rpc, pools: [POOLS[0]], ethPriceUsdWad: 3_000n * WAD, keeperAddress: KEEPER, nowS: () => NOW_S, ...extra });
const firstOpp = (res) => res.opportunities[0];

/** Run `fn` with setTimeout patched to record (and skip) every positive sleep. */
async function withoutSleeps(fn) {
  const sleeps = [];
  const realSetTimeout = globalThis.setTimeout;
  globalThis.setTimeout = (cb, ms, ...rest) => {
    if (ms > 0) sleeps.push(ms);
    return realSetTimeout(cb, 0, ...rest);
  };
  try {
    await fn();
  } finally {
    globalThis.setTimeout = realSetTimeout;
  }
  return sleeps;
}

// ---------------------------------------------------------------------------------------------------------------
// 1a. Healthy setups still scan (a fix that refuses everything is a defect)
// ---------------------------------------------------------------------------------------------------------------
test("healthy: a single endpoint and a primary + fallback both find the ready pool in 3 round trips, all reads at the head's hash", async () => {
  for (const urls of [[PRIMARY], [PRIMARY, BACKUP]]) {
    const net = network((_host, body) => nodeReply(body));
    const health = new Map();
    const res = await scanOnePool(client(net, { health }, urls));
    assert.deepEqual([res.chainId, res.blockNumber, res.blockHash, res.ready], ["1", "101", ETH_HEAD, 1]);
    assert.equal(firstOpp(res).action, "SIMULATED_READY");
    // round trip 1: chain id + head; 2: state multicall; 3: eth_call + eth_estimateGas
    assert.deepEqual(net.log.filter((r) => r.host === "primary").map((r) => r.method), ["eth_chainId", "eth_getBlockByNumber", "eth_call", "eth_call", "eth_estimateGas"]);
    assert.deepEqual(net.reads("primary").map((r) => r.at), [ETH_HEAD, ETH_HEAD, ETH_HEAD]);
    // W68 r4: a cold start with two URLs compares heads: the fallback gets the opening round trip (in parallel with the
    // primary's, 2 requests) and nothing else
    assert.equal(net.hits("backup"), urls.length > 1 ? 2 : 0, "cold start: the fallback's chain id + head only");
    assert.deepEqual(net.reads("backup"), []);
    // a warm scan: the healthy primary alone, the fallback is not asked at all
    const before = net.log.length;
    assert.equal((await scanOnePool(client(net, { health }, urls))).ready, 1);
    assert.deepEqual(net.log.slice(before).map((r) => r.method), ["eth_chainId", "eth_getBlockByNumber", "eth_call", "eth_call", "eth_estimateGas"]);
    assert.equal(net.log.slice(before).filter((r) => r.host === "backup").length, 0, "warm: a healthy primary means the fallback is not asked at all");
  }
  // the runner's other direct read (the ETH/USD feed) is a scan step too: verified, pinned, two round trips
  const net = network((_host, body) => nodeReply(body, { call: () => jsonReply(body, `0x${w(8)}`) }));
  const rpc = client(net);
  const [a, b] = await Promise.all([rpc.eth_call({ to: KEEPER, data: "0x313ce567" }, "latest"), rpc.eth_call({ to: KEEPER, data: "0x313ce567" })]);
  assert.deepEqual([BigInt(a), BigInt(b)], [8n, 8n]);
  assert.deepEqual(net.log.filter((r) => r.host === "primary").map((r) => [r.method, r.at]), [["eth_chainId", null], ["eth_getBlockByNumber", null], ["eth_call", ETH_HEAD], ["eth_call", ETH_HEAD]]);
  assert.deepEqual(net.reads("backup"), [], "cold start: the fallback's head was compared, nothing was read on it");
});

// ---------------------------------------------------------------------------------------------------------------
// 1b. The assumption both earlier attempts shared is gone: nothing an endpoint said is trusted by a later scan,
//     and no scan is fed by more than one endpoint or block
// ---------------------------------------------------------------------------------------------------------------
test("design: a backend that changes chain behind the same URL between cycles is caught by the next scan's own check (review r2 P1-B)", async () => {
  // Single URL. Cycle 1: Ethereum. Then the provider puts a Base node behind the same URL.
  let chain = 1;
  const baseNode = { chain: 8453, number: 77, hash: hashOf("base-77") };
  const solo = network((_host, body) => nodeReply(body, chain === 1 ? {} : baseNode));
  const rpc = client(solo, {}, [PRIMARY]);
  assert.equal((await scanOnePool(rpc)).ready, 1);
  chain = 8453;
  const before = solo.log.length;
  await assert.rejects(() => scanOnePool(rpc), /^Error: CHAIN_ID_MISMATCH: expected 1, got 8453/, "same client, same URL: the chain is asked again");
  await assert.rejects(() => rpc.eth_blockNumber(), /CHAIN_ID_MISMATCH/, "a direct read is verified per step as well");
  await assert.rejects(() => rpc.verifyChainId(1), /CHAIN_ID_MISMATCH/);
  assert.deepEqual([...new Set(solo.log.slice(before).map((r) => r.method))].sort(), ["eth_chainId", "eth_getBlockByNumber"], "the Base node got opening round trips only");
  chain = 1;
  assert.equal((await scanOnePool(rpc)).ready, 1, "and it is not held against the URL once it is Ethereum again");

  // Reviewer's failover run: the fallback was verified on Ethereum, went down, and came back as a Base node.
  let primaryDown = false;
  let backupDown = false;
  let backupChain = 1;
  const net = network((host, body) => {
    if (host === "primary") return primaryDown ? http503() : nodeReply(body);
    if (backupDown) return http503();
    return nodeReply(body, backupChain === 1 ? {} : baseNode);
  });
  const fo = client(net);
  assert.equal(await fo.verifyChainId(1), 1n);
  primaryDown = true;
  assert.equal(await fo.eth_blockNumber(), 101n, "the fallback serves, after its own check");
  assert.equal(fo.activeIndex(), 1);
  backupDown = true;
  await assert.rejects(() => fo.eth_blockNumber(), /HTTP 503/);
  backupDown = false; primaryDown = false; backupChain = 8453;
  assert.equal(await fo.eth_blockNumber(), 101n, "block 101 from the recovered primary, never block 77 from the Base node");
  assert.deepEqual(net.reads("backup").filter((r) => r.at === baseNode.hash), [], "nothing was ever read at a Base block");
  await assert.rejects(() => fo.call("eth_sendRawTransaction", ["0x02"]), /RPC_METHOD_REFUSED/);
  assert.equal(net.log.some((r) => /send/i.test(r.method)), false, "no write left this client, to any endpoint");
});

test("design: a backend that changes chain mid-scan cannot feed the scan, and the scan never moves to another endpoint", async () => {
  // The primary is Ethereum for the opening round trip and the state read, then a Base node (other block hashes).
  let primaryRequests = 0;
  const net = network((host, body) => {
    if (host === "backup") return nodeReply(body);
    primaryRequests += 1;
    return primaryRequests <= 3 ? nodeReply(body) : nodeReply(body, { chain: 8453, number: 77, hash: hashOf("base-77") });
  });
  const health = new Map();
  const switches = [];
  const mk = () => client(net, { health, onSwitch: (sw) => switches.push(sw) });
  const res = await scanOnePool(mk());
  assert.equal(res.ready, 0);
  assert.deepEqual([firstOpp(res).action, firstOpp(res).skipReason], ["SKIP", "SIMULATION_FAILED: header not found"], "the Base node has no such block: fail closed");
  assert.deepEqual(net.reads("backup"), [], "no failover inside a scan: the healthy fallback (asked only for its head on the cold start) was not asked to finish it");
  assert.deepEqual(net.reads("primary").map((r) => r.at), [ETH_HEAD, ETH_HEAD, ETH_HEAD], "every read was pinned to the verified head");

  // the NEXT cycle asks every endpoint, finds the primary on another chain and runs wholly on the fallback
  const before = net.log.length;
  const next = await scanOnePool(mk());
  assert.equal(next.ready, 1);
  assert.deepEqual(net.log.slice(before).filter((r) => r.at !== null).map((r) => r.host), ["backup", "backup", "backup"]);
  assert.equal(switches.length, 1);
  assert.match(switches[0].reason, /^CHAIN_ID_MISMATCH: expected 1, got 8453/);

  // the same switch during the state read fails the whole scan (nothing to decide on)
  let sent = 0; // chain id and head from Ethereum, everything after from Base
  const early = network((_host, body) => (++sent <= 2 ? nodeReply(body) : nodeReply(body, { chain: 8453, hash: hashOf("base-77") })));
  await assert.rejects(() => scanOnePool(client(early, {}, [PRIMARY])), /header not found/);
});

test("design: two forks at the same height are never combined into one decision (review r2 P1-C)", async () => {
  // Height 101 on both. Fork A: base fee 10 gwei, update() costs 2,000,000 gas. Fork B: base fee 60 gwei, 200,000 gas.
  const forkA = { hash: hashOf("eth-101-fork-A"), baseFee: 10n * GWEI, gas: 2_000_000 };
  const forkB = { hash: hashOf("eth-101-fork-B"), baseFee: 60n * GWEI, gas: 200_000 };
  const caps = { maxBaseFeeWei: 50n * GWEI };
  const onlyA = await scanOnePool(client(network((_h, body) => nodeReply(body, forkA)), {}, [PRIMARY]), caps);
  const onlyB = await scanOnePool(client(network((_h, body) => nodeReply(body, forkB)), {}, [PRIMARY]), caps);
  assert.deepEqual([firstOpp(onlyA).skipReason, firstOpp(onlyB).skipReason], ["TX_GAS_ABOVE_CAP", "BASE_FEE_ABOVE_CAP"]);

  // Primary on fork A loses its connection for the simulations; the fallback is on fork B. On 713d3dc2 the scan took
  // A's header (10 gwei) and B's simulation (200,000 gas) and reported the pool ready.
  let simsFail = true;
  const net = network((host, body) => {
    if (host === "backup") return nodeReply(body, forkB);
    const isSim = body.method === "eth_estimateGas" || (body.method === "eth_call" && body.params[0].to !== MULTICALL3_ADDRESS.toLowerCase());
    return simsFail && isSim ? http503() : nodeReply(body, forkA);
  });
  const health = new Map();
  const mixed = await scanOnePool(client(net, { health }), caps);
  assert.equal(mixed.ready, 0);
  assert.match(firstOpp(mixed).skipReason, /^SIMULATION_FAILED: RPC HTTP 503/);
  assert.equal(mixed.blockHash, forkA.hash);
  assert.deepEqual(net.reads("backup"), [], "fork B (asked only for its head on the cold start) never saw a read of the scan that started on fork A");
  assert.deepEqual([...new Set(net.log.filter((r) => r.at !== null).map((r) => r.at))], [forkA.hash]);

  // next cycle: one endpoint again, whichever it is, and its own verdict
  simsFail = false;
  const before = net.log.length;
  const next = await scanOnePool(client(net, { health }), caps);
  assert.equal(firstOpp(next).skipReason, "BASE_FEE_ABOVE_CAP");
  assert.deepEqual([...new Set(net.log.slice(before).filter((r) => r.at !== null).map((r) => `${r.host}@${r.at}`))], [`backup@${forkB.hash}`], "wholly fork B");
});

test("design: a late reply or a late failure from another scan's endpoint changes neither this scan nor the routing (review r2 P2-A)", async () => {
  // Scan 1 runs on the fallback (primary down) and one of its reads hangs. The primary recovers and scan 2 runs on it.
  let primaryDown = true;
  let clock = 1_000_000;
  let hang = null;
  const net = network((host, body) => {
    if (host === "primary") return primaryDown ? refused() : nodeReply(body);
    const reply = nodeReply(body, { number: 90, hash: hashOf("eth-90") });
    return hang && body.method === "eth_estimateGas" ? hang.then((fail) => (fail ? http503() : reply)) : reply;
  });
  const health = new Map();
  const switches = [];
  const mk = () => client(net, { health, now: () => clock, onSwitch: (sw) => switches.push(sw.reason) });
  for (const lateFailure of [false, true]) {
    primaryDown = true;
    let release;
    hang = new Promise((resolve) => { release = resolve; });
    const scan1 = await openScan(mk(), { expectedChainId: 1, nowS: NOW_S });
    assert.equal(scan1.block.number, 90n, "scan 1: the fallback");
    const slow = scan1.eth_estimateGas({ to: POOLS[0].address, data: "0xa2e62045" });
    slow.catch(() => {});
    await tick();
    primaryDown = false;
    clock += 60_001; // the primary is due for its background check
    await mk().eth_blockNumber();
    await tick();
    const scan2 = await openScan(mk(), { expectedChainId: 1, nowS: NOW_S });
    assert.equal(scan2.block.number, 101n, "scan 2: the recovered primary");
    assert.equal(mk().activeIndex(), 0);
    const epoch = [...health.values()][0].epoch;

    release(lateFailure);
    hang = null;
    if (lateFailure) await assert.rejects(slow, /HTTP 503/);
    else assert.equal(await slow, 200_000n, "the late answer belongs to scan 1 (its own endpoint, its own block)");
    await tick();
    assert.equal(mk().activeIndex(), 0, "the primary stays the active endpoint");
    assert.equal([...health.values()][0].epoch, epoch, "no routing change");
    assert.equal(await scan2.eth_blockNumber(), 101n);
    const res = await scanOnePool(mk());
    assert.deepEqual([res.blockNumber, res.ready], ["101", 1], "the next scan runs on the primary, not on the lagging fallback");
    clock += 60_001;
  }
  assert.deepEqual(switches.filter((r) => r === "primary_recovered").length, 2);

  // the routing-change counter is exact however large it gets (it was a double: 2^53 + 1 === 2^53)
  const big = new Map([[failoverHealthKey(1, [PRIMARY, BACKUP]), { active: 1, epoch: 2 ** 53 }]]);
  const fo = client(network((host, body) => nodeReply(body)), { health: big, now: () => 0 });
  await fo.eth_blockNumber(); // starts the background check of the primary
  await tick();
  await fo.eth_blockNumber(); // compares and takes the primary
  assert.equal(fo.activeIndex(), 0);
  assert.equal([...big.values()][0].epoch, 2n ** 53n + 1n);
});

// ---------------------------------------------------------------------------------------------------------------
// 1c. No unbound use; no writes
// ---------------------------------------------------------------------------------------------------------------
test("review r2 P2-A: a client without its chain reads nothing, and no client sends a transaction, cold or bound", async () => {
  const net = network((host, body) => nodeReply(body, host === "primary" ? { chain: 8453, number: 77, hash: hashOf("base-77") } : {}));
  const WRITES = ["eth_sendRawTransaction", "eth_sendTransaction", "eth_sendBundle", "eth_sendPrivateTransaction", "personal_sendTransaction", "wallet_sendCalls", "mev_sendBundle", "eth_sign", "eth_gasPrice", "debug_setHead"];

  const unbound = makeFailoverEvmRpc([PRIMARY, BACKUP], { fetchImpl: net.fetchImpl, health: new Map(), retries: 0 });
  assert.equal(unbound.expectedChainId, null);
  for (const read of [() => unbound.eth_chainId(), () => unbound.eth_blockNumber(), () => unbound.eth_getBlockByNumber(), () => unbound.call("eth_blockNumber", []),
    () => unbound.eth_call({ to: KEEPER, data: "0x" }), () => unbound.eth_estimateGas({ to: KEEPER, data: "0x" }), () => unbound.multicall3([{ target: KEEPER, callData: "0x" }]), () => unbound.beginScan()]) {
    await assert.rejects(read, (err) => err.refused === "RPC_CHAIN_UNBOUND");
  }
  for (const method of WRITES) await assert.rejects(() => unbound.call(method, ["0x02"]), (err) => err.refused === "RPC_METHOD_REFUSED");
  assert.deepEqual(net.log, [], "the very first request of an unbound client is refused before anything is sent");

  // bound: writes are refused while the chain check has not even started, while it is pending, and after it passed
  const bound = client(net);
  const pendingCheck = bound.eth_blockNumber();
  for (const method of WRITES) await assert.rejects(() => bound.call(method, ["0x02"]), (err) => err.refused === "RPC_METHOD_REFUSED");
  assert.equal(await pendingCheck, 101n, "the Base primary is skipped; the Ethereum fallback answers");
  const scan = await bound.beginScan();
  for (const method of WRITES) await assert.rejects(() => scan.call(method, ["0x02"]), (err) => err.refused === "RPC_METHOD_REFUSED");
  assert.deepEqual([...new Set(net.log.map((r) => r.method))].sort(), ["eth_chainId", "eth_getBlockByNumber"], "only opening round trips were ever sent");
  assert.deepEqual(net.reads("primary"), [], "the wrong-chain primary got its chain check and the head read sent with it, nothing else");

  // a scan names its chain when the client has none; a client bound to one chain refuses a scan of another
  assert.equal((await scanOnePool(unbound)).ready, 1, "scanPegKeepersV2 expects chain 1 from its own configuration");
  await assert.rejects(() => scanAvantisBase({ rpc: bound, tradingContract: TRADING, ethPriceUsdWad: WAD }), (err) => err.refused === "CHAIN_ID_MISMATCH" && /bound to chain 1; chain 8453/.test(err.message));

  // a scan reads at its own block only, and never an unpinnable value
  await assert.rejects(() => scan.eth_call({ to: KEEPER, data: "0x" }, 100n), (err) => err.refused === "SCAN_PIN_VIOLATION");
  await assert.rejects(() => scan.eth_call({ to: KEEPER, data: "0x" }, blockHashTag(hashOf("another"))), (err) => err.refused === "SCAN_PIN_VIOLATION");
  await assert.rejects(() => scan.eth_getBlockByNumber("pending"), (err) => err.refused === "SCAN_PIN_VIOLATION");
  await assert.rejects(() => scan.eth_gasPrice(), (err) => err.refused === "UNPINNED_READ_REFUSED");
  const sent = net.log.length;
  assert.equal(await scan.call("eth_getCode", [KEEPER]), "0x6000", "a raw read is pinned too");
  assert.equal(await scan.eth_getCode(KEEPER), "0x6000");
  assert.deepEqual(net.log.slice(sent), [{ host: "backup", method: "eth_getCode", at: ETH_HEAD }, { host: "backup", method: "eth_getCode", at: ETH_HEAD }]);
});

test("review r2 P1-C: a head without baseFeePerGas is refused; eth_gasPrice (which cannot be pinned) is never read", async () => {
  const net = network((_host, body) => nodeReply(body, { baseFee: null }));
  await assert.rejects(() => scanOnePool(client(net)), /^Error: HEAD_BASE_FEE_MISSING/);
  await assert.rejects(() => scanSkyBarkRedo({ rpc: client(net), keeperAddress: KEEPER, ethPriceUsdWad: WAD }), /HEAD_BASE_FEE_MISSING/);
  await assert.rejects(() => scanAvantisBase({ rpc: client(net, { expectedChainId: null }), tradingContract: TRADING, ethPriceUsdWad: WAD, expectedChainId: 1 }), /HEAD_BASE_FEE_MISSING/);
  assert.equal(net.log.some((r) => r.method === "eth_gasPrice"), false);
  // a head without a hash cannot pin anything either
  const hashless = network((_host, body) => (body.method === "eth_getBlockByNumber" ? jsonReply(body, { number: "0x65", timestamp: wire(NOW_S), baseFeePerGas: "0x1" }) : nodeReply(body)));
  await assert.rejects(() => scanOnePool(client(hashless, {}, [PRIMARY])), /MALFORMED_BLOCK_RESPONSE: head block without a number, timestamp or hash/);
});

// ---------------------------------------------------------------------------------------------------------------
// 1d. Routing memory: a dead endpoint is not retried every cycle; a stale or failed one is replaced at the next scan
// ---------------------------------------------------------------------------------------------------------------
test("routing: a dead primary costs one failed round trip once, for a refusing and for a hanging endpoint", async () => {
  for (const mode of ["refused", "hangs"]) {
    const net = network((host, body, init) => {
      if (host === "backup") return nodeReply(body);
      if (mode === "refused") return refused();
      return new Promise((_, reject) => init.signal.addEventListener("abort", () => reject(init.signal.reason), { once: true }));
    });
    const health = new Map();
    const perCycle = [];
    const keepAlive = setInterval(() => {}, 1_000); // AbortSignal.timeout timers are unref'ed
    try {
      // keeper_runner builds a fresh client per cycle: three cycles, three clients, the full retry policy configured
      for (let cycle = 0; cycle < 3; cycle++) {
        const before = net.hits("primary");
        const res = await scanOnePool(client(net, { health, retries: 3, timeoutMs: 25 }));
        assert.equal(res.ready, 1);
        perCycle.push(net.hits("primary") - before);
      }
    } finally {
      clearInterval(keepAlive);
    }
    // cycle 1: the chain check and the head read leave together, so the dead primary gets those two requests at once
    assert.deepEqual(perCycle, [2, 0, 0], mode);
  }
  const net = network((host, body) => (host === "primary" ? refused() : nodeReply(body)));
  const health = new Map();
  const sleeps = await withoutSleeps(async () => {
    for (let cycle = 0; cycle < 3; cycle++) assert.equal(await client(net, { health, retries: 3 }).eth_blockNumber(), 101n);
  });
  assert.deepEqual(sleeps, [], "no retry backoff is slept on a dead endpoint while a healthy one answers");
  assert.equal(net.hits("primary"), 2);
});

test("routing: an endpoint ahead of the active one is re-checked off the hot path with one eth_chainId, and verified again by the scan that takes it", async () => {
  let primaryDead = true;
  const net = network((host, body) => (host === "primary" && primaryDead ? refused() : nodeReply(body)));
  const health = new Map();
  const switches = [];
  let clock = 1_000_000;
  const mk = () => client(net, { health, now: () => clock, primaryRetryMs: 60_000, onSwitch: (s) => switches.push(s) });

  assert.equal(await mk().eth_blockNumber(), 101n);
  assert.equal(net.hits("primary"), 2, "one opening round trip on the dead primary");

  // check due, primary still dead: the scan runs on the backup without waiting; only eth_chainId touches the primary
  clock += 60_000;
  const r2 = mk();
  assert.equal(await r2.eth_blockNumber(), 101n);
  await tick();
  assert.deepEqual([net.hits("primary"), net.hits("primary", "eth_chainId")], [3, 2], "one background eth_chainId");
  assert.equal(r2.activeIndex(), 1);

  // not due again yet: nothing is sent to it
  clock += 1_000;
  await mk().eth_blockNumber();
  await tick();
  assert.equal(net.hits("primary"), 3);

  // primary back: the check only marks it; the following scan asks both endpoints and verifies the primary itself
  primaryDead = false;
  clock += 60_000;
  const r3 = mk();
  await r3.eth_blockNumber();
  await tick();
  assert.equal(r3.activeIndex(), 1, "a background answer moves nothing by itself");
  const before = net.log.length;
  assert.equal(await mk().eth_blockNumber(), 101n);
  assert.deepEqual(net.log.slice(before).map((r) => `${r.host}:${r.method}`).sort(), ["backup:eth_chainId", "backup:eth_getBlockByNumber", "primary:eth_chainId", "primary:eth_getBlockByNumber"]);
  assert.equal(mk().activeIndex(), 0);
  assert.equal(switches.at(-1).reason, "primary_recovered");
  assert.ok(!JSON.stringify(switches).includes("SECRET"), "switch events stay redacted");
  const backupHits = net.hits("backup");
  assert.equal((await scanOnePool(mk())).ready, 1);
  assert.equal(net.hits("backup"), backupHits, "served by the recovered primary alone");
});

test("routing: when every endpoint fails its single attempt, the full retry policy still opens the scan; a revert never changes routing", async () => {
  const seen = { primary: 0, backup: 0 };
  const net = network((host, body) => {
    if (body.method === "eth_chainId" && ++seen[host] <= (host === "primary" ? 2 : 1)) return refused();
    return nodeReply(body);
  });
  const rpc = client(net, { retries: 3, retryBaseMs: 1 });
  assert.equal(await rpc.eth_blockNumber(), 101n);
  assert.deepEqual(net.log.filter((r) => r.method === "eth_chainId").map((r) => r.host), ["primary", "backup", "primary", "primary"], "pass 1: one each; pass 2: the primary with retries");
  assert.equal(rpc.activeIndex(), 0);

  // a JSON-RPC revert is an answer about the transaction, not about the endpoint
  const health = new Map();
  const reverting = network((_host, body) => nodeReply(body, { call: () => jsonError(body, 3, "execution reverted", "0x") }));
  const a = client(reverting, { health });
  await assert.rejects(() => a.eth_call({ to: KEEPER, data: "0xa2e62045" }), /reverted/);
  const state = [...health.values()][0];
  assert.deepEqual([state.active, state.compare, state.epoch], [0, false, 0n]);
  assert.deepEqual(reverting.reads("backup"), [], "the fallback got the cold start's head comparison only");

  // a single endpoint keeps its own retry policy for the opening round trip and for the scan's reads
  const seenOnce = new Set();
  const flaky = network((_host, body) => {
    const key = `${body.method}:${body.id}`;
    if (seenOnce.has(key)) return nodeReply(body);
    seenOnce.add(key);
    return refused();
  });
  const single = client(flaky, { retries: 1, retryBaseMs: 1 }, [BACKUP]);
  assert.equal((await scanOnePool(single)).ready, 1);
});

test("review r2 liveness: a stale serving endpoint makes the NEXT scan ask every endpoint; a recovered primary serves one second later", async () => {
  // The reviewer's run: primary down, the fallback's head is 120 s old. On 713d3dc2 the bot stayed on the stale
  // fallback for the whole 60 s probe interval; on base the recovered primary was used one second later.
  let primaryDown = true;
  let clock = NOW_S * 1000;
  const net = network((host, body) => {
    if (host === "primary") return primaryDown ? http503() : nodeReply(body);
    return nodeReply(body, { number: 90, hash: hashOf("eth-90"), timestamp: NOW_S - 120 });
  });
  const health = new Map();
  const switches = [];
  const cycle = () => scanOnePool(client(net, { health, now: () => clock, onSwitch: (sw) => switches.push(sw.reason) }), { nowS: () => Math.floor(clock / 1000) });
  const row = (res) => [res.blockNumber, res.ready, firstOpp(res).skipReason];

  assert.deepEqual(row(await cycle()), ["90", 0, "STALE_BLOCK_TELEMETRY"]);
  primaryDown = false;
  clock += 1_000;
  assert.deepEqual(row(await cycle()), ["101", 1, null], "one second later the recovered primary serves the scan");
  assert.match(switches[0], /HTTP 503/);
  assert.equal(switches[1], "primary_recovered");

  // primary dead for good and the fallback fresh: the dead primary is NOT asked again every cycle
  primaryDown = true;
  let backupAge = 0;
  const steady = network((host, body) => (host === "primary" ? refused() : nodeReply(body, { timestamp: Math.floor(clock / 1000) - backupAge })));
  const health2 = new Map();
  const cycle2 = () => scanOnePool(client(steady, { health: health2, now: () => clock }), { nowS: () => Math.floor(clock / 1000) });
  const asked = [];
  for (let i = 0; i < 4; i++) {
    const before = steady.hits("primary");
    assert.equal((await cycle2()).ready, 1);
    asked.push(steady.hits("primary") - before);
    clock += 1_000;
  }
  assert.deepEqual(asked, [2, 0, 0, 0]);
  // ...until the fallback goes stale: then the very next scan asks the primary again instead of waiting out the interval
  backupAge = 120;
  // (review r5: PegKeeper now skips on the scan's own verdict, where the monotonic anchor outranks the wall clock)
  assert.deepEqual(row(await cycle2()), ["101", 0, "STALE_HEAD"]);
  const before = steady.hits("primary");
  await cycle2();
  assert.equal(steady.hits("primary") - before, 2, "one opening round trip, in parallel with the fallback's");

  // prefer the freshest verified head: a primary that answers but is far behind does not take the scan back
  let lag = 500;
  const lagging = network((host, body) => nodeReply(body, host === "primary" ? { number: 1_000 - lag, hash: hashOf("eth-old") } : { number: 1_000 }));
  const h3 = new Map([[failoverHealthKey(1, [PRIMARY, BACKUP]), { active: 1, compare: true }]]);
  const viaBackup = await scanOnePool(client(lagging, { health: h3 }));
  assert.deepEqual([viaBackup.blockNumber, [...h3.values()][0].active], ["1000", 1]);
  lag = 1; // within one block the configured order decides
  [...h3.values()][0].compare = true;
  const viaPrimary = await scanOnePool(client(lagging, { health: h3 }));
  assert.deepEqual([viaPrimary.blockNumber, [...h3.values()][0].active], ["999", 0]);
});

test("review r2: a stale head makes EVERY scanner skip, not only PegKeeper", async () => {
  const stale = { number: 20_000_000n, hash: ETH_HEAD, timestamp: BigInt(NOW_S - 120), baseFeePerGas: 10n * GWEI };
  const future = { ...stale, timestamp: BigInt(NOW_S + 60) };
  for (const [head, reason] of [[stale, "STALE_BLOCK_TELEMETRY"], [future, "FUTURE_BLOCK_TIMESTAMP"]]) {
    const mk = () => waveRpc({ eth_getBlockByNumber: async () => head, multicall3: async (calls) => (calls[0].callData === PEG_KEEPER_SELECTORS.estimateCallerProfit ? pegMulticall(() => 50n * WAD)(calls) : calls.map(skyAnswer)), eth_call: async () => `0x${w(7)}` });
    const peg = await scanPeg(mk(), { pools: POOLS.slice(0, 1) });
    assert.deepEqual([peg.ready, firstOpp(peg).skipReason], [0, reason]);

    const skyRpc = mk();
    const sky = await scanSkyBarkRedo({
      rpc: skyRpc, dogAddress: DOG, vatAddress: VAT, keeperAddress: KEEPER, ethPriceUsdWad: 3_000n * WAD, nowS: () => NOW_S,
      vaults: [{ ilk: "ETH-A", urn: `0x${"a".repeat(40)}` }], auctions: [{ ilk: "ETH-A", clipper: CLIP, auctionId: 1 }],
    });
    assert.equal(sky.ready, 0);
    assert.deepEqual(sky.opportunities.map((o) => [o.keeper, o.action, o.skipReason]), [["sky_dog_bark", "SKIP", reason], ["sky_clipper_redo", "SKIP", reason]]);
    assert.deepEqual([...skyRpc.log.calls].sort(), ["eth_getBlockByNumber", "verifyChainId"], "nothing is read or simulated on a head that is not fresh");

    const baseRpc = waveRpc({ eth_getBlockByNumber: async () => ({ ...head, baseFeePerGas: 5_000_000n }), eth_call: async () => "0x" }, { chainId: 8453n });
    const avantis = await scanAvantis(baseRpc, [avantisTrade(1)]); // its oracle quote is 3 s old: fresh
    assert.deepEqual([avantis.ready, firstOpp(avantis).action, firstOpp(avantis).skipReason], [0, "SKIP", reason]);
    assert.equal(baseRpc.log.calls.includes("eth_estimateGas"), false);
  }
  // with no `nowS`, Sky uses the clock of the client the runner built (keeper_runner passes none to this scan)
  const net = network((_host, body) => nodeReply(body, { timestamp: NOW_S - 120 }));
  const viaClient = await scanSkyBarkRedo({
    rpc: client(net, { now: () => NOW_S * 1000 }), dogAddress: DOG, vatAddress: VAT, keeperAddress: KEEPER, ethPriceUsdWad: 3_000n * WAD,
    vaults: [{ ilk: "ETH-A", urn: `0x${"a".repeat(40)}` }],
  });
  assert.deepEqual([viaClient.ready, firstOpp(viaClient).skipReason, firstOpp(viaClient).blockAgeS], [0, "STALE_BLOCK_TELEMETRY", 120]);
});

test("review r2: an endpoint on another chain stays visible to the operator (rate-limited), and is never promoted", async () => {
  // Primary is a Base node for good; the fallback is Ethereum.
  let clock = 1_000_000;
  const net = network((host, body) => nodeReply(body, host === "primary" ? { chain: 8453, number: 77, hash: hashOf("base-77") } : {}));
  const health = new Map();
  const events = [];
  const cycle = async () => {
    const res = await scanOnePool(client(net, { health, now: () => clock, onSwitch: (ev) => events.push(ev) }));
    await tick();
    return res;
  };
  assert.equal((await cycle()).ready, 1);
  assert.equal(events.length, 1, "the switch away from the Base node is the first warning");
  assert.match(events[0].reason, /^CHAIN_ID_MISMATCH: expected 1, got 8453 from https:\/\/primary\.example\.invalid/);
  for (let i = 0; i < 5; i++) {
    clock += 1_000;
    assert.equal((await cycle()).ready, 1);
  }
  assert.equal(events.length, 1, "not repeated every cycle");
  for (let interval = 1; interval <= 2; interval++) {
    clock += 60_000;
    await cycle(); // starts the background check, which finds Base again
    clock += 1_000;
    await cycle(); // the next scan that opens reports it
    assert.equal(events.length, 1 + interval, "one warning per check interval");
    assert.deepEqual([events.at(-1).kind, events.at(-1).from, events.at(-1).to], ["endpoint_refused", "https://primary.example.invalid/***", "https://backup.example.invalid/***"]);
    assert.match(events.at(-1).reason, /^CHAIN_ID_MISMATCH: expected 1, got 8453/);
  }
  assert.equal([...health.values()][0].active, 1, "never promoted");
  assert.deepEqual(net.reads("primary"), [], "and never read from");
  assert.ok(!JSON.stringify(events).includes("SECRET"));

  // every endpoint on another chain: the scan fails with the chain verdict, without leaking the URLs
  const allWrong = network((_host, body) => nodeReply(body, { chain: 8453, hash: hashOf("base-77") }));
  await assert.rejects(() => scanOnePool(client(allWrong, { retries: 3, retryBaseMs: 1 })), (err) => /^CHAIN_ID_MISMATCH: expected 1, got 8453 from https:\/\/primary/.test(err.message) && !err.message.includes("SECRET"));
  assert.deepEqual(allWrong.reads("primary").concat(allWrong.reads("backup")), []);
  const allDead = network(() => http503());
  await assert.rejects(() => scanOnePool(client(allDead)), /HTTP 503 \(https:\/\/backup/);
});

// ---------------------------------------------------------------------------------------------------------------
// 1e. keeper_runner builds its clients bound to their chain (review r2 P1-A)
// ---------------------------------------------------------------------------------------------------------------
test("review r2 P1-A: the runner's ETH/USD read is bound to the configured chain; a wrong-chain quote reaches no decision", async () => {
  const FEED = "0x7777777777777777777777777777777777777777";
  const BASE_FEED = "0x8888888888888888888888888888888888888888";
  const SKY_CLIP = "0x5555555555555555555555555555555555555555";
  const baseNode = { chain: 8453, number: 77, hash: hashOf("base-77"), baseFee: 5_000_000n };
  const env = {
    KEEPER_ENABLE_SKY: "0", KEEPER_ETH_RPC_URLS: [PRIMARY, BACKUP].join(","), KEEPER_BASE_RPC_URLS: BASE_URL,
    KEEPER_BENEFICIARY_ADDRESS: KEEPER, KEEPER_ETH_USD_FEED: FEED, KEEPER_BASE_ETH_USD_FEED: BASE_FEED,
    KEEPER_PEGKEEPER_POOLS_JSON: JSON.stringify([POOLS[0]]),
    KEEPER_AVANTIS_TRADING_ADDRESS: TRADING,
    KEEPER_AVANTIS_TRADES_JSON: JSON.stringify([{ tradeId: "fixture", trader: KEEPER, pairIndex: "0", tradeIndex: "1", market: "ETH/USD", side: "long",
      collateralUsdWad: String(500n * WAD), notionalUsdWad: String(5_000n * WAD), openPriceUsdWad: String(3_000n * WAD),
      tpPriceUsdWad: String(3_350n * WAD), executionFeeUsdWad: String(12n * WAD / 10n) }]),
    KEEPER_AVANTIS_ORACLE_QUOTES_JSON: JSON.stringify({ "ETH/USD": { priceUsdWad: String(3_400n * WAD), publishTimeS: NOW_S - 3, priceUpdateData: ["0xabcd"] } }),
  };
  const takes = [{ clipper: SKY_CLIP, auctionId: 1n, amt: 1n, max: 1n, who: KEEPER, data: "0x", minProfitDaiWad: 3n * WAD }];

  /** One runner cycle on clients the runner builds itself (global fetch). The primary is a Base node quoting ETH at $1. */
  async function run(ethereumFallback) {
    const stateDir = fs.mkdtempSync(path.join(os.tmpdir(), "apex-w68-r2-runner-"));
    const net = network((host, body) => {
      const to = body.params?.[0]?.to;
      if (host === "base") {
        return nodeReply(body, { ...baseNode, feed: { address: BASE_FEED, fail: true }, call: () => (to === BASE_GAS_PRICE_ORACLE ? jsonReply(body, `0x${w(10n ** 15n)}`)
          : to === TRADING && body.method === "eth_call" ? jsonReply(body, "0x") : null) });
      }
      const wrongChain = host === "primary" || !ethereumFallback;
      return nodeReply(body, { ...(wrongChain ? baseNode : {}), feed: { address: FEED, usd: wrongChain ? 1 : 3_000 } });
    });
    const config = loadRunnerConfig(env, { stateDir });
    config.o1LatencyDir = null;
    const observed = [];
    const realFetch = globalThis.fetch;
    globalThis.fetch = net.fetchImpl;
    resetFailoverHealth();
    try {
      const status = await runKeeperCycle({
        config, now: () => NOW_S * 1000, breaker: { check: () => ({ ok: true, halted: false }) },
        live: { statusFields: () => ({}), async execute({ keepers, ethPriceUsdWad }) {
          const built = buildKeeperLivePlans({ keepers, ethPriceUsdWad, beneficiary: KEEPER, takes });
          observed.push({ ethPriceUsdWad, take: built.plans.find((p) => p.source === "sky_clipper_take")?.expectedProfitWei ?? null, noPlanReason: built.plans.length ? null : built.skipped[0]?.reason });
          return { planned: built.plans.length, broadcast: 0, results: [] };
        } },
      });
      const events = fs.readFileSync(config.eventsPath, "utf8").trim().split(/\r?\n/).map(JSON.parse).flatMap((r) => r.subEvents);
      return { status, observed, net, events };
    } finally {
      globalThis.fetch = realFetch;
      resetFailoverHealth();
      fs.rmSync(stateDir, { recursive: true, force: true });
    }
  }

  // Ethereum fallback present: the $1 quote of the Base primary is never read; every decision uses $3,000.
  const good = await run(true);
  assert.equal(good.status.ethUsdOracle.ethereum.priceUsdWad, String(3_000n * WAD));
  assert.deepEqual([good.status.keepers.curve_pegkeeper_v2.status, good.status.keepers.curve_pegkeeper_v2.ready], ["ok", 1]);
  // review r3: the Base feed is unreadable and Avantis does NOT borrow the Ethereum reading (another chain's block)
  assert.deepEqual([good.status.keepers.avantis_base.status, good.status.keepers.avantis_base.reason, good.status.keepers.avantis_base.ready], ["idle_fail_closed", "ETH_USD_ORACLE_READ_FAILED", 0]);
  assert.deepEqual(good.observed, [{ ethPriceUsdWad: 3_000n * WAD, take: WAD / 1_000n, noPlanReason: null }], "the Sky take is worth 0.001 ETH (3 DAI at $3,000), not 3 ETH");
  assert.deepEqual(good.net.reads("primary"), [], "the feed on the Base node was never called");
  assert.equal(good.events.filter((e) => e.event === "eth_rpc_failover" && /^CHAIN_ID_MISMATCH/.test(e.reason)).length, 1);

  // No Ethereum endpoint at all: no price, so every decision that needs one fails closed, armed boundary included.
  const none = await run(false);
  assert.deepEqual(none.status.ethUsdOracle.ethereum, { ok: false, reason: "ORACLE_READ_FAILED", source: "CHAINLINK_L1", priceUsdWad: null, ageS: null, blockNumber: null, blockHash: null });
  assert.deepEqual([none.status.keepers.curve_pegkeeper_v2.status, none.status.keepers.curve_pegkeeper_v2.reason], ["idle_fail_closed", "ETH_USD_ORACLE_READ_FAILED"]);
  assert.deepEqual([none.status.keepers.avantis_base.status, none.status.keepers.avantis_base.ready], ["idle_fail_closed", 0]);
  assert.equal(none.status.totalReady, 0);
  assert.deepEqual(none.observed, [{ ethPriceUsdWad: null, take: null, noPlanReason: "NO_LIVE_ETH_USD_PRICE" }], "the live boundary gets no price and builds no plan");
  assert.deepEqual(none.net.reads("primary").concat(none.net.reads("backup")), [], "no feed, pool or simulation was read on a wrong-chain endpoint");

  // an injected client built without its chain cannot read the feed either (the read is refused, not checked afterwards)
  const net = network((_host, body) => nodeReply(body, { feed: { address: FEED, usd: 3_000 } }));
  const stateDir = fs.mkdtempSync(path.join(os.tmpdir(), "apex-w68-r2-runner-"));
  try {
    const config = loadRunnerConfig(env, { stateDir });
    config.o1LatencyDir = null;
    const unbound = makeFailoverEvmRpc([PRIMARY, BACKUP], { fetchImpl: net.fetchImpl, health: new Map() });
    const status = await runKeeperCycle({ config, ethRpc: unbound, baseRpc: makeEvmRpc(BASE_URL, { fetchImpl: net.fetchImpl }), now: () => NOW_S * 1000, breaker: { check: () => ({ ok: true, halted: false }) } });
    assert.equal(status.ethUsdOracle.ethereum.reason, "ORACLE_READ_FAILED");
    assert.equal(status.totalReady, 0);
    assert.deepEqual(net.log, []);
  } finally {
    fs.rmSync(stateDir, { recursive: true, force: true });
  }
});

// ---------------------------------------------------------------------------------------------------------------
// 1f. Round-1 review (239dd3a9) kept closed on the new design
// ---------------------------------------------------------------------------------------------------------------
test("review P1-1: a scan never reports another chain's block; a blip on the primary's head read does not hand the scan to a Base fallback", async () => {
  // Primary: Ethereum, one HTTP 503 on its first head read. Backup: Base at block 77.
  let primaryHeadReads = 0;
  const blip = (host, body, backup) => {
    if (host === "backup") return nodeReply(body, backup);
    if (body.method === "eth_getBlockByNumber" && ++primaryHeadReads === 1) return http503();
    return nodeReply(body);
  };
  const wrong = network((host, body) => blip(host, body, { chain: 8453, number: 77, hash: hashOf("base-77") }));
  const rpc = client(wrong, { retries: 3, retryBaseMs: 1 });
  const res = await scanOnePool(rpc, { pools: [] });
  assert.deepEqual([res.chainId, res.blockNumber], ["1", "101"], "served by the Ethereum primary on its retry, not block 77 from Base");
  assert.equal(wrong.hits("backup", "eth_chainId"), 1, "the backup was asked for its own chain id");
  assert.equal(rpc.activeIndex(), 0, "an endpoint on another chain is never made the active one");

  // Same blip, backup on the right chain but at an older head: the whole scan then runs on the backup at ITS block.
  primaryHeadReads = 0;
  const lagging = network((host, body) => blip(host, body, { number: 90, hash: hashOf("eth-90") }));
  const res2 = await scanOnePool(client(lagging, { retries: 3, retryBaseMs: 1 }));
  assert.deepEqual([res2.blockNumber, res2.ready], ["90", 1]);
  assert.deepEqual([...new Set(lagging.log.filter((r) => r.at !== null).map((r) => `${r.host}@${r.at}`))], [`backup@${hashOf("eth-90")}`], "state and simulations all from the backup at block 90");
});

test("review P1-1: a recovered primary that reports another chain is never promoted, bound or scan-named chain alike", async () => {
  for (const bound of [true, false]) {
    let primaryDead = true;
    let clock = 1_000_000;
    const net = network((host, body) => {
      if (host === "backup") return nodeReply(body);
      return primaryDead ? refused() : nodeReply(body, { chain: 8453, number: 77, hash: hashOf("base-77") });
    });
    const rpc = client(net, { now: () => clock, expectedChainId: bound ? 1 : null });
    assert.equal((await scanOnePool(rpc)).blockNumber, "101");
    assert.equal(rpc.activeIndex(), 1);
    primaryDead = false; // the primary URL answers again, but it is a Base node
    clock += 60_001;
    for (let i = 0; i < 3; i++) {
      assert.equal((await scanOnePool(rpc)).blockNumber, "101", "still the Ethereum backup, not block 77");
      await tick();
    }
    assert.equal(rpc.activeIndex(), 1, "not promoted");
    assert.deepEqual(net.reads("primary"), [], "no read reached the Base node");
  }
});

test("review: a reply that carries another request's id is refused, never returned as this request's result", async () => {
  // a proxy that stamps every reply with id 1: only the very first request of the endpoint (its chain id) matches
  const stuck = network((_host, body) => jsonReply({ id: 1 }, body.method === "eth_chainId" ? "0x1" : { number: "0x65", hash: ETH_HEAD, timestamp: wire(NOW_S), baseFeePerGas: "0x1" }));
  await assert.rejects(() => client(stuck, {}, [PRIMARY]).eth_blockNumber(), (err) => err.transport === true && /response id mismatch/.test(err.message) && !err.message.includes("SECRET"));

  // a JSON-RPC error whose id the server could not echo (null) is still reported as that error
  const nullId = network(() => ({ status: 200, text: async () => JSON.stringify({ jsonrpc: "2.0", id: null, error: { code: -32600, message: "invalid request" } }) }));
  await assert.rejects(() => client(nullId, {}, [PRIMARY]).eth_blockNumber(), (err) => err.rpcError === true && err.code === -32600);

  // behind the failover client the endpoint with mixed-up replies is treated as failed and the next one serves the scan
  const mixed = network((host, body) => (host === "primary" ? jsonReply({ id: body.id + 1 }, "0x4d") : nodeReply(body)));
  const fo = client(mixed);
  assert.equal(await fo.eth_blockNumber(), 101n);
  assert.equal(fo.activeIndex(), 1);
});

// ---------------------------------------------------------------------------------------------------------------
// 2. Scanner round trips
// ---------------------------------------------------------------------------------------------------------------
/**
 * A scanner rpc whose every call takes one event-loop turn. `waves` counts sequential round trips: a call that starts
 * while nothing is in flight opens a new one; calls issued together share it. It is one endpoint with one head.
 */
const WAVE_HEAD = hashOf("wave-head");
const WAVE_PIN = blockHashTag(WAVE_HEAD);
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
    eth_getBlockByNumber: async () => ({ number: 20_000_000n, hash: WAVE_HEAD, timestamp: BigInt(NOW_S), baseFeePerGas: 10n * GWEI, gasLimit: 30_000_000n }),
    eth_gasPrice: async () => { throw new Error("fixture: eth_gasPrice must never be read (it cannot be pinned)"); },
    eth_estimateGas: async () => 200_000n,
    ...handlers,
  };
  const rpc = { log, redacted: "mock://rpc" };
  for (const [k, v] of Object.entries(base)) rpc[k] = wrap(k, v);
  return rpc;
}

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
const baseBlock = async () => ({ number: 30_000_000n, hash: WAVE_HEAD, timestamp: BigInt(NOW_S), baseFeePerGas: 5_000_000n, gasLimit: 60_000_000n }); // 0.005 gwei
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
test("review P2-1: PegKeeper reads state and simulates at the reported head block (its hash), not at whatever `latest` is by then", async () => {
  // The chain moves 100 -> 101 while the head read is in flight. At block 100 the pool had nothing to defend.
  let latest = 100n;
  const tags = [];
  const HEAD_101 = hashOf("eth-101");
  const stateAt = (tag) => {
    tags.push(tag);
    return tag?.blockHash === HEAD_101 && tag.requireCanonical === true ? 101n : latest - 1n;
  };
  const rpc = {
    verifyChainId: async () => 1n,
    eth_getBlockByNumber: async () => {
      await tick();
      latest = 101n;
      return { number: 101n, hash: HEAD_101, timestamp: BigInt(NOW_S), baseFeePerGas: 10n * GWEI };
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
  assert.deepEqual(tags, Array(3).fill({ blockHash: HEAD_101, requireCanonical: true }), "multicall, eth_call and eth_estimateGas all carry the head block's hash");
  assert.equal(res.ready, 1);
  assert.equal(res.opportunities[0].skipReason, null);
});

test("review P2-1: Sky and Avantis pin every multicall, simulation and fee read to the head block's hash", async () => {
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
  assert.deepEqual([...new Set(tags)], [WAVE_PIN], "all at the reported head block");
  assert.equal(res.blockHash, WAVE_HEAD);
  assert.deepEqual(sky.log.calls.slice(0, 2).sort(), ["eth_getBlockByNumber", "verifyChainId"], "nothing is read before the head is known");

  // Avantis simulated and read the L1 data fee at `latest` until the review of 713d3dc2: pinned to the head's hash now.
  const baseTags = [];
  const avantis = waveRpc({
    eth_getBlockByNumber: baseBlock,
    eth_call: async (tx, tag) => { baseTags.push(tag); return tx.to === BASE_GAS_PRICE_ORACLE ? `0x${w(10_000_000_000_000n)}` : "0x"; },
    eth_estimateGas: async (_tx, tag) => { baseTags.push(tag); return 200_000n; },
  }, { chainId: 8453n });
  const base = await scanAvantis(avantis, [avantisTrade(1)]);
  assert.equal(base.ready, 1);
  assert.deepEqual(avantis.log.calls.slice(0, 2).sort(), ["eth_getBlockByNumber", "verifyChainId"]);
  assert.deepEqual([baseTags.length, ...new Set(baseTags)], [3, WAVE_PIN], "L1 fee read, eth_call and eth_estimateGas");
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

test("review r2 P2-B: an unreadable PegKeeper action_delay with no configured fallback fails the pool closed, not \"no delay\"", async () => {
  // last_change was 10 s ago; the contract's action_delay is 900 s but the read fails. 713d3dc2: ready (delay taken as 0).
  for (const unreadable of [{ success: false, returnData: "0x" }, { success: true, returnData: "0x" }]) {
    const mk = (delay) => waveRpc({
      multicall3: async (calls) => calls.map((c) => (c.callData === PEG_KEEPER_SELECTORS.actionDelay ? delay
        : { success: true, returnData: `0x${w(c.callData === PEG_KEEPER_SELECTORS.estimateCallerProfit ? 50n * WAD : c.callData === PEG_KEEPER_SELECTORS.lastChange ? NOW_S - 10 : 10n ** 24n)}` })),
      eth_call: async () => `0x${w(50n * WAD)}`,
    });
    const rpc = mk(unreadable);
    const res = await scanPeg(rpc, { pools: POOLS.slice(0, 1) });
    assert.deepEqual([res.ready, res.opportunities[0].action, res.opportunities[0].skipReason], [0, "SKIP", "ACTION_DELAY_UNREADABLE"]);
    assert.equal(rpc.log.calls.includes("eth_call"), false, "the pool is not simulated");
    // an owner-configured delay is still used when the read fails, and a readable delay is used as read
    for (const [client, pools] of [[mk(unreadable), [{ ...POOLS[0], actionDelayS: 900 }]], [mk({ success: true, returnData: `0x${w(900)}` }), [POOLS[0]]]]) {
      const cooled = await scanPeg(client, { pools });
      assert.deepEqual([cooled.ready, cooled.opportunities[0].skipReason, cooled.opportunities[0].cooldownRemainingS], [0, "PEG_KEEPER_ACTION_DELAY_ACTIVE", "890"]);
    }
    // a contract that really has no delay (readable 0) is not blocked
    assert.equal((await scanPeg(mk({ success: true, returnData: `0x${w(0)}` }), { pools: POOLS.slice(0, 1) })).ready, 1);
  }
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
  const seen = [];
  await simulateCallAndGas({ blockTag: WAVE_PIN, eth_call: async (_tx, tag) => { seen.push(tag); return "0x"; }, eth_estimateGas: async (_tx, tag) => { seen.push(tag); return 1n; } }, {});
  assert.deepEqual(seen, [WAVE_PIN, WAVE_PIN], "on a scan both run at the scan's block");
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
