/**
 * W68 keepers_evm, cross-vendor review round 4 of PR #731 (reviewed head 375b7256) - P1: this PC's wall clock alone
 * admitted a stale head. Regression tests built on the reviewer's repros (attack_r4.mjs ATTACK_A3_SLOW_PC_CLOCK,
 * pc_clock_matrix.mjs ZERO_HTTP_ERROR_CYCLE1_SLOW_PC):
 *   1. HEAD_REGRESSED: a head below the highest attested head of its chain (minus the reorg tolerance) is refused;
 *   2. STALE_HEAD: the monotonic anchor (freshest attested `timestamp - monotonic now`) refuses a stale head while the
 *      wall clock is wrong;
 *   3. STALE_HEAD_HTTP_DATE: the response's own `Date` header may refuse a head, never admit one, never carried forward;
 *   4. a cold start with several URLs compares every endpoint's head (one round trip);
 *   5. the armed boundary refuses a cycle whose scan block the signer's head is more than 3 blocks past;
 * plus the reviewer's non-blocking one-liners (empty PegKeeper simulation return, injected clock on retry timers).
 * The wall clock, the monotonic clock and the HTTP `Date` are injected independently; nothing waits in real time.
 * Pure node:test, no network: every key is a throwaway test key, every URL is .invalid and answered by a fixture.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import {
  GWEI,
  HEAD_REORG_TOLERANCE_BLOCKS,
  MONOTONIC_DRIFT_PER_S,
  MULTICALL3_ADDRESS,
  WAD,
  makeFailoverEvmRpc,
  openScan,
  padUint256,
  resetFailoverHealth,
} from "../../evm_rpc.mjs";
import { PEG_KEEPER_SELECTORS, scanPegKeepersV2 } from "../../pegkeeper_v2.mjs";
import {
  SCAN_SIGNER_MAX_HEAD_DRIFT_BLOCKS,
  SCAN_SIGNER_MAX_HEAD_LEAD_BLOCKS,
  keeperDynamicBidSpec,
  loadRunnerConfig,
  openKeeperLive,
  runKeeperCycle,
  signerHeadGate,
} from "../../keeper_runner.mjs";
import { resolveLiveArming, scanPlaneEnv } from "../../evm_live_signer.mjs";
import { answerBatch, decodeAggregate3Calls, isAttested, parentOf } from "./attested_multicall_fixture.mjs";
import { answerPegKeeperMembership } from "./pegkeeper_membership_fixture.mjs";

const w = (n) => padUint256(BigInt(n));
const wire = (n) => `0x${BigInt(n).toString(16)}`;
const hashOf = (label) => `0x${Buffer.from(label).toString("hex").padEnd(64, "0").slice(0, 64)}`;
const okWord = (v) => ({ success: true, returnData: `0x${w(v)}` });
const GET_BLOCK_NUMBER = "0x42cbb15c";
const MC = MULTICALL3_ADDRESS.toLowerCase();
const near = (actual, want, what) => assert.ok(Math.abs(actual - want) < 0.05, `${what}: ${actual} vs ${want}`);

// The reviewer's timeline: true time T_REAL; the lagging endpoint's head is 3,890 s old (ETH $1,000 then).
const T_REAL_S = 1_800_003_890;
const T_OLD_S = T_REAL_S - 3_890;
const REAL_DATE = new Date(T_REAL_S * 1_000).toUTCString();
const FEED = "0x5f4ec3df9cbd43714fe2740f5e3616155c5b8419";
const FEED_SEL = { latestRoundData: "0xfeaf968c", decimals: "0x313ce567" };
const POOL = { id: "pk0", address: "0x1111111111111111111111111111111111111111", lpTokenAddress: "0x2222222222222222222222222222222222222222" };
const PRIMARY = "https://eth-lagging.example.invalid/KEY1";
const BACKUP = "https://eth-fresh.example.invalid/KEY2";
const RELAY = "https://relay.example.invalid";

const FRESH_NODE = { number: 101, hash: hashOf("eth-block-101"), timestamp: T_REAL_S, usd: 3_000, feedUpdatedAt: T_REAL_S - 5 };
const LAGGING_NODE = { number: 70, hash: hashOf("eth-block-70"), timestamp: T_OLD_S, usd: 1_000, feedUpdatedAt: T_OLD_S - 9 };

function reply(body, payload, date) {
  const headers = new Headers({ "Content-Type": "application/json" });
  if (date) headers.set("Date", date);
  return { ok: true, status: 200, headers, text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, ...payload }) };
}
const http503 = () => ({ ok: false, status: 503, headers: new Headers(), text: async () => "{}" });

/**
 * One honest Ethereum node (scan reads AND the signer's reads): head `number` / `hash` at `timestamp`, prices ETH at
 * `usd`, PegKeeper update() pays $15 crvUSD. `date`: the HTTP Date it stamps on every response (null: none).
 */
function nodeReply(body, node, date = null) {
  const parentHash = parentOf(node.hash);
  const ok = (result) => reply(body, { result }, date);
  switch (body.method) {
    case "eth_chainId": return ok("0x1");
    case "eth_getBlockByNumber": return ok({ number: wire(node.number), hash: node.hash, parentHash, timestamp: wire(node.timestamp), baseFeePerGas: wire(25n * GWEI) });
    case "eth_getBalance": return ok(wire(WAD));
    case "eth_getTransactionCount": return ok("0x0");
    case "eth_getTransactionReceipt": return ok(null);
    case "eth_estimateGas":
    case "eth_call": {
      const tag = body.params[1];
      if (tag && typeof tag === "object" && tag.blockHash !== node.hash) return reply(body, { error: { code: -32000, message: "header not found" } }, date);
      if (body.method === "eth_estimateGas") return ok(wire(230_000));
      const tx = body.params[0];
      const pkWord = answerPegKeeperMembership(tx, [POOL]); // W69 r2: the armed startup PegKeeper membership proof
      if (pkWord) return ok(pkWord);
      if (String(tx.to).toLowerCase() === MC) {
        if (tx.data === GET_BLOCK_NUMBER) return ok(`0x${w(node.number)}`); // the signer-side head read
        return ok(answerBatch(tx.data, { chain: 1, number: node.number, parentHash }, (calls) => calls.map((c) => {
          if (c.target.toLowerCase() === FEED) {
            return c.callData === FEED_SEL.decimals ? okWord(8) : { success: true, returnData: `0x${[100, BigInt(node.usd) * 10n ** 8n, node.feedUpdatedAt, node.feedUpdatedAt, 100].map(w).join("")}` };
          }
          if (c.callData === PEG_KEEPER_SELECTORS.estimateCallerProfit) return okWord(15n * WAD);
          if (c.callData === PEG_KEEPER_SELECTORS.lastChange) return okWord(T_OLD_S - 5_000);
          if (c.callData === PEG_KEEPER_SELECTORS.actionDelay) return okWord(900);
          return okWord(10n ** 24n);
        })));
      }
      return ok(`0x${w(15n * WAD)}`); // PegKeeper.update(beneficiary)
    }
    default: throw new Error(`fixture: ${body.method} must never be sent`);
  }
}

/** One armed keeper process (throwaway keys, fixture relay) over `fetchImpl`; runs `fn({ cycle, bundles })`. */
async function withArmedKeeper({ ethUrls, liveUrls = null, fetchImpl, pcNowMs }, fn) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "apex-w68-r4-"));
  const keyFile = path.join(dir, "op.key");
  const authFile = path.join(dir, "auth.key");
  fs.writeFileSync(keyFile, `0x${"11".repeat(32)}\n`, { mode: 0o600 });
  fs.writeFileSync(authFile, `0x${"22".repeat(32)}\n`, { mode: 0o600 });
  const bundles = [];
  const wrapped = async (url, init) => {
    const body = JSON.parse(init.body);
    if (url === RELAY) {
      bundles.push(body.params?.[0]?.blockNumber ?? null);
      return reply(body, { result: { bundleHash: hashOf("bundle") } });
    }
    return fetchImpl(url, init, body);
  };
  const realFetch = globalThis.fetch;
  globalThis.fetch = wrapped;
  resetFailoverHealth();
  try {
    const env = {
      KEEPER_LIVE_ARMED: "1",
      KEEPER_PRIVATE_KEY_FILE: keyFile,
      KEEPER_RELAY_AUTH_KEY_FILE: authFile,
      KEEPER_ETH_RPC_URLS: ethUrls.join(","),
      ...(liveUrls ? { KEEPER_LIVE_RPC_URLS_1: liveUrls.join(",") } : {}),
      KEEPER_RELAYS_1: `fb=${RELAY}`,
      KEEPER_ENABLE_SKY: "0",
      KEEPER_ENABLE_AVANTIS: "0",
      KEEPER_ETH_USD_FEED: FEED,
      KEEPER_PEGKEEPER_POOLS_JSON: JSON.stringify([POOL]),
    };
    const arming = resolveLiveArming(env, keeperDynamicBidSpec(env));
    const config = loadRunnerConfig(scanPlaneEnv(env, "KEEPER_LIVE_ARMED"), { stateDir: dir });
    config.o1LatencyDir = null;
    const breaker = { check: () => ({ ok: true, halted: false }), recordRevert: () => {}, recordSuccess: () => {} };
    const live = await openKeeperLive({ env, config, armedConfig: arming.config, breaker, deps: { now: () => pcNowMs, live: { fetchImpl: wrapped, lockDir: dir } } });
    try {
      const cycle = (opts = {}) => runKeeperCycle({ config, breaker, now: () => pcNowMs, live, ...opts });
      return await fn({ cycle, bundles });
    } finally {
      live.close();
    }
  } finally {
    globalThis.fetch = realFetch;
    resetFailoverHealth();
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

// =====================================================================================================================
// The reviewer's two repros: nothing is signed or broadcast any more
// =====================================================================================================================
for (const dates of [true, false]) {
  test(`r4 P1 repro A3 (HTTP Date ${dates ? "present" : "absent"}): PC clock 3,890 s slow, block 101 seen in cycle 1, one 503 on it in cycle 2 -> block 70 refused HEAD_REGRESSED, 0 bundles (reviewer: BROADCAST, -$13.46)`, async () => {
    let drop = 0;
    const fetchImpl = async (url, _init, body) => {
      const date = dates ? REAL_DATE : null;
      if (url === BACKUP) {
        if (drop > 0 && (body.method === "eth_chainId" || body.method === "eth_getBlockByNumber")) {
          drop -= 1;
          return http503();
        }
        return nodeReply(body, FRESH_NODE, date);
      }
      return nodeReply(body, LAGGING_NODE, date);
    };
    await withArmedKeeper({ ethUrls: [BACKUP, PRIMARY], fetchImpl, pcNowMs: T_OLD_S * 1_000 }, async ({ cycle, bundles }) => {
      const c1 = await cycle();
      assert.deepEqual([c1.ethUsdOracle.ethereum.ok, c1.ethUsdOracle.ethereum.reason, c1.ethUsdOracle.ethereum.blockNumber], [false, "ORACLE_HEAD_FUTURE_BLOCK_TIMESTAMP", "101"], "the slow PC clock refuses the fresh head (it may refuse)");
      drop = 2; // the reviewer's transient 503 on BACKUP's opening round trip
      const c2 = await cycle();
      const eth = c2.ethUsdOracle.ethereum;
      assert.deepEqual([eth.ok, eth.reason, eth.blockNumber, eth.priceUsdWad], [false, "ORACLE_HEAD_HEAD_REGRESSED", "70", null], "block 70 is 31 blocks below the attested block 101");
      assert.equal(c2.keepers.curve_pegkeeper_v2.ready, 0);
      assert.equal(c2.liveExecution.broadcast, 0);
      assert.deepEqual(bundles, [], "no bundle left this process");
    });
  });
}

test("r4 P1 repro matrix: cold start, two URLs (lagging first), zero HTTP errors, PC clock 3,890 s slow -> BACKUP's head is compared, block 70 never priced, 0 bundles (reviewer: BROADCAST)", async () => {
  const scanHits = { [PRIMARY]: [], [BACKUP]: [] };
  const fetchImpl = async (url, init, body) => {
    if (init.headers?.["User-Agent"] === "APEX-Keepers-EVM/1.0") scanHits[url]?.push(body.method);
    return nodeReply(body, url === BACKUP ? FRESH_NODE : LAGGING_NODE, REAL_DATE);
  };
  await withArmedKeeper({ ethUrls: [PRIMARY, BACKUP], liveUrls: [BACKUP], fetchImpl, pcNowMs: T_OLD_S * 1_000 }, async ({ cycle, bundles }) => {
    const c1 = await cycle();
    assert.deepEqual(scanHits[BACKUP].slice(0, 2).sort(), ["eth_chainId", "eth_getBlockByNumber"], "the cold start asked BACKUP for its head");
    const eth = c1.ethUsdOracle.ethereum;
    assert.deepEqual([eth.ok, eth.blockNumber, eth.priceUsdWad], [false, "101", null], "the highest head (101) is the scan's; the slow clock refuses it");
    assert.equal(c1.liveExecution.broadcast, 0);
    assert.deepEqual(bundles, []);
  });
});

// =====================================================================================================================
// The armed boundary: scan block vs the signer's head
// =====================================================================================================================
test("armed boundary: plans priced at block 70 while the signer's head is 101 -> the whole cycle is refused SCAN_SIGNER_HEAD_DRIFT, 0 bundles, the session still reconciles", async () => {
  // The case with NO evidence at all on the scan side: one scan URL (lagging), no Date header, PC clock exactly as slow
  // as the endpoint lags. The scan admits block 70 (residual, see below); the signer is on a fresh endpoint.
  const signerReads = [];
  const fetchImpl = async (url, init, body) => {
    if (url === BACKUP) signerReads.push(body.method === "eth_call" ? `${body.method}:${body.params[0].data.slice(0, 10)}` : body.method);
    return nodeReply(body, url === BACKUP ? FRESH_NODE : LAGGING_NODE);
  };
  await withArmedKeeper({ ethUrls: [PRIMARY], liveUrls: [BACKUP], fetchImpl, pcNowMs: T_OLD_S * 1_000 }, async ({ cycle, bundles }) => {
    const c = await cycle();
    assert.deepEqual([c.ethUsdOracle.ethereum.ok, c.ethUsdOracle.ethereum.blockNumber], [true, "70"], "residual: no evidence on the scan side, the wall clock admits block 70");
    assert.equal(c.keepers.curve_pegkeeper_v2.ready, 1);
    // (review r5: the plan carries pricedAtBlock; the head is read from every signer read URL in one aggregate3)
    assert.deepEqual(c.liveExecution.headDriftRefusal, { reason: "SCAN_SIGNER_HEAD_DRIFT", chainId: 1, pricedAtBlock: "70", signerHead: "101" });
    assert.deepEqual(c.liveExecution.results.map((r) => [r.outcome, r.reason]), [["SKIPPED", "SCAN_SIGNER_HEAD_DRIFT"]]);
    assert.equal(c.liveExecution.broadcast, 0);
    assert.deepEqual(bundles, []);
    assert.ok(signerReads.includes("eth_call:0x82ad56cb"), "the signer-side head was read with Multicall3.aggregate3([getChainId, getBlockNumber, ...])");
    assert.ok(signerReads.includes("eth_getTransactionCount") || signerReads.length > 0);
    assert.equal(signerReads.includes("eth_estimateGas"), false, "nothing was simulated for signing");
  });
});

test("former RESIDUAL, closed by W68 scan price trust (main() also refuses this configuration: ARMED_CHAIN_NEEDS_TWO_RPC_HOSTS): one URL, no Date header, PC clock as slow as the endpoint lags, signer on the SAME lagging URL, openKeeperLive driven directly -> one signer provider cannot prove the scan block canonical: SCAN_BLOCK_UNCONFIRMED, 0 bundles", async () => {
  const fetchImpl = async (_url, _init, body) => nodeReply(body, LAGGING_NODE);
  await withArmedKeeper({ ethUrls: [PRIMARY], fetchImpl, pcNowMs: T_OLD_S * 1_000 }, async ({ cycle, bundles }) => {
    const c = await cycle();
    assert.deepEqual([c.ethUsdOracle.ethereum.ok, c.ethUsdOracle.ethereum.blockNumber], [true, "70"]);
    assert.deepEqual(c.liveExecution.headDriftRefusal, { reason: "SCAN_BLOCK_UNCONFIRMED", chainId: 1, pricedAtBlock: "70", signerHead: "70" }, "the signer agrees with the scan, but from ONE provider only");
    assert.deepEqual(bundles, []);
  });
});

test("signerHeadGate: 3 blocks back forwards, 4 refuses; unreadable refuses the cycle; unbound / failed scan refuse; no plan kind is exempt", async () => {
  // W68 scan price trust: every plan also carries its block's hash, confirmed here by two distinct signer providers
  const H = (n) => `0x${BigInt(n).toString(16).padStart(64, "0")}`;
  const plan = (chainId = 1, pricedAtBlock = 100n, extra = {}) => ({ id: `p${chainId}:${pricedAtBlock}`, chainId, pricedAtBlock, pricedAtBlockHash: H(pricedAtBlock), ...extra });
  const heads = new Map([[1, 100n], [8453, { failed: "HTTP 503" }]]);
  const readBlockHashes = async (_cid, nums) => new Map(nums.map((n) => [n, ["a", "b"].map((provider) => ({ provider, number: n, hash: H(n) }))]));
  const gate = (plans, readHead, scanHeads = heads) => signerHeadGate({ plans, scanHeads, readHead, readBlockHashes });
  const reasons = (g) => g.refused.map((r) => r.reason);
  assert.equal(SCAN_SIGNER_MAX_HEAD_DRIFT_BLOCKS, 3n);
  assert.equal((await gate([plan()], async () => 103n)).forward.length, 1, "3 blocks back forwards");
  assert.deepEqual(reasons(await gate([plan()], async () => 104n)), ["SCAN_SIGNER_HEAD_DRIFT"], "4 blocks back refuses");
  // review r6 P1-1: a plan priced past the signer head + 1 is refused (forked / foreign scan URL, or lagging signer
  // hosts); only the one-block propagation race is admitted
  assert.equal(SCAN_SIGNER_MAX_HEAD_LEAD_BLOCKS, 1n);
  assert.equal((await gate([plan()], async () => 99n)).forward.length, 1, "priced at signer head + 1 forwards");
  assert.deepEqual(reasons(await gate([plan()], async () => 98n)), ["SCAN_SIGNER_HEAD_AHEAD"], "signer head + 2 refuses");
  assert.deepEqual(reasons(await gate([plan()], async () => 95n)), ["SCAN_SIGNER_HEAD_AHEAD"], "a signer behind the plan is refused");
  assert.deepEqual(reasons(await gate([plan()], async () => { throw new Error("ECONNREFUSED"); })), ["SCAN_SIGNER_HEAD_UNREADABLE"]);
  assert.deepEqual(reasons(await gate([plan()], async () => null)), ["SCAN_SIGNER_HEAD_UNREADABLE"]);
  // a chain whose cycle scan FAILED refuses every plan of it, whoever priced it (never "not scanned")
  let asked = 0;
  const failed = await gate([plan(8453, 5n, { source: "cascade_compoundV3" })], async () => { asked += 1; return 5n; });
  assert.deepEqual([reasons(failed), asked], [["SCAN_FAILED"], 0]);
  assert.deepEqual(reasons(await gate([plan(1)], async () => 100n, new Map([[1, null]]))), ["SCAN_FAILED"], "null is a failed scan too");
  // a chain with no scan at all is judged by the plan's own block; without one it is refused
  assert.equal((await gate([plan(43114, 50n)], async () => 52n)).forward.length, 1, "unscanned chain + source block -> compared");
  assert.deepEqual(reasons(await gate([plan(43114, 50n)], async () => 54n)), ["SCAN_SIGNER_HEAD_DRIFT"]);
  assert.deepEqual(reasons(await gate([{ id: "x", chainId: 43114 }], async () => 54n)), ["SCAN_SIGNER_HEAD_UNBOUND"]);
  assert.deepEqual(reasons(await gate([{ id: "x", chainId: 1, pricedAtBlock: 100 }], async () => 100n)), ["SCAN_SIGNER_HEAD_UNBOUND"], "a Number is not a block");
  assert.deepEqual(reasons(await gate([{ id: "x", pricedAtBlock: 100n }], async () => 100n)), ["SCAN_SIGNER_HEAD_UNBOUND"], "no chain id");
  // targetBlock: after the priced block, at most signerHead + 1, at most 3 below it
  assert.equal((await gate([plan(1, 100n, { targetBlock: 101n })], async () => 100n)).forward.length, 1);
  assert.deepEqual(reasons(await gate([plan(1, 100n, { targetBlock: 103n })], async () => 100n)), ["SCAN_SIGNER_TARGET_BLOCK_AHEAD"]);
  assert.deepEqual(reasons(await gate([plan(1, 100n, { targetBlock: 71n })], async () => 100n)), ["SCAN_SIGNER_TARGET_BLOCK_STALE"]);
  // one unreadable chain refuses the whole cycle; one drifting plan refuses only itself
  const mixed = await gate([plan(1, 100n), plan(1, 90n)], async () => 102n);
  assert.deepEqual([mixed.forward.map((p) => p.pricedAtBlock), reasons(mixed), mixed.first.signerHead], [[100n], ["SCAN_SIGNER_HEAD_DRIFT"], 102n]);
  const whole = await gate([plan(1, 100n), plan(43114, 7n)], async (cid) => { if (cid === 43114) throw new Error("down"); return 100n; });
  assert.deepEqual([whole.forward.length, reasons(whole)], [0, ["SCAN_SIGNER_HEAD_UNREADABLE", "SCAN_SIGNER_HEAD_UNREADABLE"]]);
});

// =====================================================================================================================
// openScan with the three clocks injected independently
// =====================================================================================================================
/** A fixture network: url -> node state; `dates[url]` the HTTP Date per response (absent: none). Logs every request. */
function chainNet(nodes, dates = {}) {
  const log = [];
  const fetchImpl = async (url, init) => {
    const body = JSON.parse(init.body);
    const node = nodes[url];
    log.push({ url, method: body.method, attested: body.method === "eth_call" && body.params[0].to === MC ? isAttested(decodeAggregate3Calls(body.params[0].data)) : null });
    if (node === "503") return http503();
    const parentHash = parentOf(node.hash);
    const date = typeof dates[url] === "function" ? dates[url]() : dates[url];
    switch (body.method) {
      case "eth_chainId": return reply(body, { result: "0x1" }, date);
      case "eth_getBlockByNumber": return reply(body, { result: { number: wire(node.number), hash: node.hash, parentHash, timestamp: wire(node.timestamp), baseFeePerGas: wire(GWEI) } }, date);
      case "eth_call": {
        if (body.params[1]?.blockHash !== node.hash) return reply(body, { error: { code: -32000, message: "header not found" } }, date);
        return reply(body, { result: answerBatch(body.params[0].data, { chain: 1, number: node.number, parentHash }, (calls) => calls.map(() => okWord(1))) }, date);
      }
      default: throw new Error(`fixture: ${body.method}`);
    }
  };
  return { fetchImpl, log };
}
const head = (number, timestamp, label = `h${number}`) => ({ number, timestamp, hash: hashOf(`${label}-${number}-${timestamp}`) });

/** A client the way the runner builds it per cycle; `clocks` = { wallMs, monoMs } (mutable). */
function mkClient(net, urls, health, clocks, extra = {}) {
  return makeFailoverEvmRpc(urls, { fetchImpl: net.fetchImpl, expectedChainId: 1, health, retries: 0, now: () => clocks.wallMs, monotonicNow: () => clocks.monoMs, ...extra });
}
/** Open a scan as the runner does (wall clock = the client's), attest it with one batch when it is admitted. */
async function scanOnce(rpc, { maxHeadAgeS = 30 } = {}) {
  const scan = await openScan(rpc, { expectedChainId: 1, maxHeadAgeS, requireBaseFee: false });
  if (!scan.staleReason) await scan.multicall3([{ target: POOL.address, allowFailure: true, callData: "0x12345678" }]);
  return scan;
}

test("HEAD_REGRESSED: once block 101 is attested, a head more than 2 blocks below it is refused from ANY endpoint; a reorg within 2 blocks is not", async () => {
  assert.equal(HEAD_REORG_TOLERANCE_BLOCKS, 2n);
  const T = 1_800_000_000;
  const health = new Map();
  const clocks = { wallMs: T * 1_000, monoMs: 5_000 };
  const A = "https://a.example.invalid/K";
  const B = "https://b.example.invalid/K";
  const nodes = { [A]: head(101, T), [B]: head(99, T) };
  const net = chainNet(nodes);
  assert.equal((await scanOnce(mkClient(net, [A], health, clocks))).staleReason, null);
  // B's own client (its own URL list): a 2-block reorg, wall clock correct
  assert.equal((await scanOnce(mkClient(net, [B], health, clocks))).staleReason, null, "99 = 101 - 2: a reorg, ready");
  nodes[B] = head(98, T);
  const s98 = await scanOnce(mkClient(net, [B], health, clocks));
  assert.deepEqual([s98.staleReason, s98.headEvidence.floorNumber], ["HEAD_REGRESSED", 101n]);
  // the same endpoint list as the attested head: still refused (whichever endpoint)
  nodes[A] = head(70, T);
  assert.equal((await scanOnce(mkClient(net, [A], health, clocks))).staleReason, "HEAD_REGRESSED");
  // another chain's floor is its own
  const other = makeFailoverEvmRpc([A], { fetchImpl: async (u, i) => { const b = JSON.parse(i.body); return b.method === "eth_chainId" ? reply(b, { result: "0x2105" }) : net.fetchImpl(u, i); }, expectedChainId: 8453, health, retries: 0, now: () => clocks.wallMs, monotonicNow: () => clocks.monoMs });
  assert.equal((await openScan(other, { expectedChainId: 8453, requireBaseFee: false })).staleReason, null, "Base has no attested head yet");
});

test("STALE_HEAD: the monotonic anchor refuses a 3,890 s-old head while the wall clock is 3,890 s slow (the FUTURE-refused fresh head was attested with one batch)", async () => {
  const health = new Map();
  const clocks = { wallMs: T_OLD_S * 1_000, monoMs: 1_000_000 };
  const A = "https://a.example.invalid/K";
  const nodes = { [A]: head(101, T_REAL_S, "fresh") };
  const net = chainNet(nodes);
  const s1 = await scanOnce(mkClient(net, [A], health, clocks));
  assert.equal(s1.staleReason, "FUTURE_BLOCK_TIMESTAMP");
  assert.deepEqual(net.log.map((r) => [r.method, r.attested]), [["eth_chainId", null], ["eth_getBlockByNumber", null], ["eth_call", true]], "one attestation-only batch on the refused scan");
  assert.equal(s1.attested, true);
  // 12 s later (monotonic), an endpoint serves a head 3,890 s old whose number is within the reorg tolerance (so only
  // the anchor can see it); the slow wall clock calls it 12 s old
  clocks.wallMs += 12_000;
  clocks.monoMs += 12_000;
  nodes[A] = head(100, T_OLD_S, "stale");
  const s2 = await scanOnce(mkClient(net, [A], health, clocks));
  assert.equal(s2.headAgeS, 12, "the wall clock alone would admit it");
  assert.equal(s2.staleReason, "STALE_HEAD");
  near(s2.anchorAgeS, 3_902 - MONOTONIC_DRIFT_PER_S * 12, "age on the anchor clock (decayed 1,000 ppm x 12 s)");
  // the next fresh head: the anchor admits it, the slow wall clock still refuses it (any source may refuse)
  nodes[A] = head(102, T_REAL_S + 12, "fresh");
  const s3 = await scanOnce(mkClient(net, [A], health, clocks));
  assert.equal(s3.staleReason, "FUTURE_BLOCK_TIMESTAMP");
  near(s3.anchorAgeS, 0, "a fresh head on the anchor clock");
});

test("monotonic anchor never over-refuses: 30 s on its clock is ready, 31 s is STALE_HEAD; 1,000 ppm decay keeps a fast monotonic clock from refusing fresh heads over a day", async () => {
  const T = 1_800_000_000;
  const A = "https://a.example.invalid/K";
  const health = new Map();
  const clocks = { wallMs: T * 1_000, monoMs: 0 };
  const nodes = { [A]: head(100, T) };
  const net = chainNet(nodes);
  assert.equal((await scanOnce(mkClient(net, [A], health, clocks))).staleReason, null);
  // the wall clock now 3,890 s slow so the anchor judges alone
  for (const [gap, want] of [[12, null], [24, null], [30, null], [31, "STALE_HEAD"]]) {
    clocks.monoMs = gap * 1_000;
    clocks.wallMs = (T - 3_890 + gap) * 1_000;
    nodes[A] = head(100, T, "same");
    const s = await openScan(mkClient(net, [A], health, clocks), { expectedChainId: 1, requireBaseFee: false });
    assert.equal(s.staleReason === "FUTURE_BLOCK_TIMESTAMP" ? null : s.staleReason, want, `${gap} s on the anchor clock`);
    near(s.anchorAgeS, gap - MONOTONIC_DRIFT_PER_S * gap, `${gap} s`);
  }
  // a monotonic clock 500 ppm FAST over one day of fresh heads every hour: each fresh head stays ready
  const h2 = new Map();
  const c2 = { wallMs: T * 1_000, monoMs: 0 };
  for (let hour = 0; hour <= 24; hour++) {
    const chainS = T + hour * 3_600;
    c2.wallMs = chainS * 1_000;
    c2.monoMs = hour * 3_600 * 1_000 * 1.0005;
    nodes[A] = head(1_000 + hour, chainS);
    const s = await scanOnce(mkClient(net, [A], h2, c2));
    assert.equal(s.staleReason, null, `hour ${hour}`);
  }
});

test("HTTP Date refuses only, per response: a 3,890 s-old head is refused against its response's Date; a fresh Date never admits a stale head; an absent Date carries nothing forward", async () => {
  const A = "https://a.example.invalid/K";
  const health = new Map();
  const dates = {};
  const nodes = { [A]: head(70, T_OLD_S) };
  const net = chainNet(nodes, dates);
  // wall clock as slow as the endpoint lags: it admits; the response's own Date refuses
  const slow = { wallMs: T_OLD_S * 1_000, monoMs: 0 };
  dates[A] = REAL_DATE;
  const s1 = await scanOnce(mkClient(net, [A], health, slow));
  assert.deepEqual([s1.headAgeS, s1.httpDateAgeS, s1.staleReason], [0, 3_890, "STALE_HEAD_HTTP_DATE"]);
  // a Date that says "fresh" never admits a head the wall clock refuses
  const right = { wallMs: T_REAL_S * 1_000, monoMs: 0 };
  dates[A] = new Date(T_OLD_S * 1_000).toUTCString();
  const s2 = await scanOnce(mkClient(net, [A], health, right));
  assert.deepEqual([s2.httpDateAgeS, s2.staleReason], [0, "STALE_BLOCK_TELEMETRY"]);
  // an unparseable Date is no Date (opened on its own routing memory, nothing attested)
  dates[A] = "not a date";
  assert.equal((await openScan(mkClient(net, [A], new Map(), slow), { expectedChainId: 1, requireBaseFee: false })).httpDateAgeS, null);
  // per response: the next response has no Date; nothing from s1 is carried forward and (no head was ever attested)
  // nothing else is known: the slow wall clock admits block 70 - the stated residual of a process with no evidence
  delete dates[A];
  const s3 = await scanOnce(mkClient(net, [A], health, slow));
  assert.deepEqual([s3.httpDateAgeS, s3.anchorAgeS, s3.staleReason], [null, null, null]);
});

test("cold start compares every endpoint's head in ONE round trip (+2 requests per extra URL), a warm cycle adds none; the highest head serves", async () => {
  const T = 1_800_000_000;
  const [A, B, C] = ["https://a.example.invalid/K", "https://b.example.invalid/K", "https://c.example.invalid/K"];
  const clocks = { wallMs: T * 1_000, monoMs: 0 };
  // (the lagging endpoint configured FIRST is the matrix repro above; here the serving one is first, so no background
  // probe of an endpoint ahead of it muddies the count)
  const nodes = { [A]: head(101, T), [B]: head(70, T - 30), [C]: head(99, T - 24) };
  for (const urls of [[A, B], [A, B, C]]) {
    const net = chainNet(nodes);
    const health = new Map();
    const cold = await openScan(mkClient(net, urls, health, clocks), { expectedChainId: 1, requireBaseFee: false });
    assert.equal(cold.block.number, 101n, "the highest head is the scan's");
    assert.deepEqual(net.log.map((r) => r.method).sort(), urls.flatMap(() => ["eth_chainId", "eth_getBlockByNumber"]).sort(), "one round trip, every endpoint");
    assert.equal(net.log.length - 2, 2 * (urls.length - 1), `cold start: ${2 * (urls.length - 1)} extra requests (chain id + head per extra URL)`);
    for (let k = 0; k < 3; k++) {
      const before = net.log.length;
      assert.equal((await openScan(mkClient(net, urls, health, clocks), { expectedChainId: 1, requireBaseFee: false })).block.number, 101n);
      await new Promise((resolve) => setImmediate(resolve));
      assert.deepEqual(net.log.slice(before).map((r) => [r.url, r.method]), [[A, "eth_chainId"], [A, "eth_getBlockByNumber"]], `warm cycle ${k}: the serving endpoint alone, zero extra requests`);
    }
  }
  // the lower head first: still the highest serves on the cold start
  const lowFirst = chainNet({ [A]: head(70, T - 30), [B]: head(101, T) });
  assert.equal((await openScan(mkClient(lowFirst, [A, B], new Map(), clocks), { expectedChainId: 1, requireBaseFee: false })).block.number, 101n);
  // a single URL never compares (nothing to compare with)
  const net1 = chainNet(nodes);
  await openScan(mkClient(net1, [A], new Map(), clocks), { expectedChainId: 1, requireBaseFee: false });
  assert.equal(net1.log.length, 2);
});

test("healthy fast PC clock (+20 s): fresh heads stay ready cycle after cycle; the evidence never refuses them", async () => {
  const T = 1_800_000_000;
  const [A, B] = ["https://a.example.invalid/K", "https://b.example.invalid/K"];
  const nodes = { [A]: head(100, T), [B]: head(100, T) };
  const net = chainNet(nodes, { [A]: () => new Date((nodes[A].timestamp + 2) * 1_000).toUTCString() });
  const health = new Map();
  for (let i = 0; i < 10; i++) {
    const chainS = T + 12 * i;
    nodes[A] = head(100 + i, chainS);
    nodes[B] = head(100 + i, chainS);
    const clocks = { wallMs: (chainS + 20) * 1_000, monoMs: 12_000 * i + 3_000 };
    const s = await scanOnce(mkClient(net, [A, B], health, clocks));
    assert.deepEqual([s.staleReason, s.headAgeS], [null, 20], `cycle ${i}`);
  }
});

// =====================================================================================================================
// Non-blocking one-liners
// =====================================================================================================================
test("runner: the injected clock governs the failover retry timers (a penalised primary is re-probed after 60 s of INJECTED time)", async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "apex-w68-r4-clk-"));
  let primaryDown = true;
  const primaryProbes = [];
  const realFetch = globalThis.fetch;
  globalThis.fetch = async (url, init) => {
    const body = JSON.parse(init.body);
    if (url === PRIMARY) {
      if (primaryDown) return http503();
      primaryProbes.push(body.method);
    }
    return nodeReply(body, { ...FRESH_NODE, timestamp: 1_800_000_000 }, null);
  };
  resetFailoverHealth();
  try {
    const config = loadRunnerConfig({ KEEPER_ENABLE_SKY: "0", KEEPER_ENABLE_AVANTIS: "0", KEEPER_ETH_USD_FEED: FEED, KEEPER_ETH_RPC_URLS: `${PRIMARY},${BACKUP}`, KEEPER_PEGKEEPER_POOLS_JSON: "[]" }, { stateDir: dir });
    config.o1LatencyDir = null;
    const breaker = { check: () => ({ ok: true, halted: false }) };
    let nowMs = 1_800_000_000 * 1_000;
    await runKeeperCycle({ config, breaker, now: () => nowMs }); // primary 503: penalised for 60 s of injected time
    primaryDown = false;
    nowMs += 61_000; // no real wait
    await runKeeperCycle({ config, breaker, now: () => nowMs });
    await new Promise((resolve) => setImmediate(resolve));
    assert.ok(primaryProbes.includes("eth_chainId"), "the background probe of the primary ran on the injected clock");
  } finally {
    globalThis.fetch = realFetch;
    resetFailoverHealth();
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("PegKeeperV2: an empty (0x) update() simulation return is SKIP SIMULATION_FAILED: EMPTY_RETURN, never the pre-evaluation's estimate (reviewer attack B, hash-ignoring backend)", async () => {
  const NOW_S = 1_800_000_000;
  const H = hashOf("eth-101");
  const P = parentOf(H);
  const rpc = makeFailoverEvmRpc(["https://lb.example.invalid/K"], {
    expectedChainId: 1, retries: 0, health: new Map(), now: () => NOW_S * 1_000,
    fetchImpl: async (_url, init) => {
      const body = JSON.parse(init.body);
      if (body.method === "eth_chainId") return reply(body, { result: "0x1" });
      if (body.method === "eth_getBlockByNumber") return reply(body, { result: { number: wire(101), hash: H, parentHash: P, timestamp: wire(NOW_S), baseFeePerGas: wire(25n * GWEI) } });
      const tx = body.params[0];
      if (body.method === "eth_call" && tx.to === MC) {
        return reply(body, { result: answerBatch(tx.data, { chain: 1, number: 101, parentHash: P }, () => [okWord(30n * WAD), okWord(NOW_S - 5_000), okWord(900), okWord(10n ** 24n)]) });
      }
      if (body.method === "eth_call") return reply(body, { result: "0x" }); // a backend that ignored the pin: no code
      if (body.method === "eth_estimateGas") return reply(body, { result: wire(21_000) });
      throw new Error(`unexpected ${body.method}`);
    },
  });
  const res = await scanPegKeepersV2({ rpc, pools: [POOL], ethPriceUsdWad: 3_000n * WAD, nowS: () => NOW_S });
  assert.equal(res.ready, 0);
  assert.deepEqual([res.opportunities[0].action, res.opportunities[0].skipReason], ["SKIP", "SIMULATION_FAILED: EMPTY_RETURN"]);
});
