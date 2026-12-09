// W69 (lane-b): Aave v3 borrower discovery + 2-provider health scan on Ethereum / Base / Arbitrum.
// Offline mocks only (no network). Every Borrow log range and every health row rests on >= 2 distinct providers that
// agree at one pinned block; anything else yields no candidate. Candidates are a disarmed target list (status only).
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { after, describe, it } from "node:test";

import * as A from "../../aave_v3_borrower_scan.mjs";
import { aaveCloseFactor } from "../../flashloan_cascade_planner.mjs";
import { main } from "../../keeper_runner.mjs";
import { loadBorrowerIndex, borrowersForMarket } from "../../../evm_hidden_edges_bot/morpho_borrower_indexer.mjs";
import { FN_AGGREGATE3, MULTICALL3_ADDRESS, abiDecode, abiEncode, defineFn, makeFailoverRpc, toQuantity } from "../../../evm_hidden_edges_bot/rpc_and_safety.mjs";

const WAD = 10n ** 18n;
const MAX = (1n << 256n) - 1n;
const addr = (n) => `0x${BigInt(n).toString(16).padStart(40, "0")}`;
const word = (a) => `0x${"0".repeat(24)}${a.slice(2)}`;
const HOSTS = ["https://rpc.alpha.invalid/k", "https://rpc.beta.invalid/k", "https://rpc.gamma.invalid/k"];
const NOW_MS = 1_800_000_000_000;
const NOW_S = BigInt(NOW_MS / 1000);
const D1 = A.AAVE_V3_DEPLOYMENTS[1];
const S0 = D1.startBlock;
const HEAD = S0 + 999n;
const RESERVE_A = addr(0xaaa1);
const RESERVE_B = addr(0xbbb2);
const SAFE = addr(0x1001); // HF 1.5
const LIQ = addr(0x1002); // HF 0.9 (inside [0.95..1) is 50 %, at or below 0.95 is 100 %)
const EDGE = addr(0x1003); // HF exactly 1e18: NOT liquidatable
const REPAID = addr(0x1004); // no debt any more: pruned
const PHANTOM = addr(0xdead);
const ROW = (coll, debt, hf) => [coll, debt, 0n, 8_000n, 7_500n, hf];
const ACCOUNTS = () => new Map([
  [SAFE, ROW(30_000n * 10n ** 8n, 10_000n * 10n ** 8n, 1_500_000_000_000_000_000n)],
  [LIQ, ROW(12_000n * 10n ** 8n, 10_000n * 10n ** 8n, 900_000_000_000_000_000n)],
  [EDGE, ROW(12_500n * 10n ** 8n, 10_000n * 10n ** 8n, WAD)],
  [REPAID, ROW(5_000n * 10n ** 8n, 0n, MAX)],
]);
const EVENTS = () => [
  { who: SAFE, block: S0 + 10n, reserve: RESERVE_A },
  { who: LIQ, block: S0 + 500n, reserve: RESERVE_B },
  { who: EDGE, block: HEAD - 3n, reserve: RESERVE_A },
  { who: REPAID, block: S0 + 20n, reserve: RESERVE_B },
];
const MC3_VIEWS = new Map(["getChainId()", "getBlockNumber()", "getCurrentBlockTimestamp()", "getBasefee()"].map((sig) => [defineFn(sig, [], ["uint256"]).selector.toLowerCase(), sig]));
const SEND_METHODS = /send|sign|Bundle|PrivateTransaction/i;

const tmp = [];
const tmpDir = () => {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), "w69-aave-"));
  tmp.push(d);
  return d;
};
after(() => tmp.forEach((d) => fs.rmSync(d, { recursive: true, force: true })));

/**
 * One provider's node for `chainId`: its canonical Borrow logs and account rows, each rewritable (`lieLogs`,
 * `lieAccount`); `staleS` ages its head; `forkFrom` puts it on another branch from that block on; `holdLogs` makes
 * eth_getLogs wait until released. Records every method, and the peak number of eth_calls in flight.
 */
function node({ chainId = 1, head = HEAD, events = EVENTS(), accounts = ACCOUNTS(), pool = D1.pool } = {}) {
  const n = {
    head, events, accounts, lieLogs: null, lieAccount: null, staleS: 0n, forkFrom: null, holdLogs: null,
    methods: [], inFlight: 0, peak: 0, calls: 0, getLogs: 0, healthCalls: 0, healthInFlight: 0, healthPeak: 0,
    hashAt: (b) => `0x${b.toString(16).padStart(62, "0")}${n.forkFrom !== null && b >= n.forkFrom ? "fb" : "00"}`,
    tsOf: (b) => NOW_S - n.staleS - (n.head - b) * 12n,
    async call(method, params = []) {
      n.methods.push(method);
      if (method === "eth_chainId") return toQuantity(BigInt(chainId));
      if (method === "eth_blockNumber") return toQuantity(n.head);
      if (method === "eth_getBlockByNumber") return { number: toQuantity(n.head), hash: n.hashAt(n.head), timestamp: toQuantity(n.tsOf(n.head)), baseFeePerGas: "0x7" };
      if (method === "eth_call") {
        n.calls++;
        // a health batch carries getUserAccountData rows; a header-only batch is the index's pin confirmation
        const health = params[0].data.toLowerCase().includes(A.GET_USER_ACCOUNT_DATA_FN.selector.slice(2));
        if (health) {
          n.healthCalls++;
          n.healthPeak = Math.max(n.healthPeak, ++n.healthInFlight);
        }
        await new Promise((r) => setTimeout(r, 5));
        if (health) n.healthInFlight--;
        const tag = params[1];
        let at = null;
        for (let b = n.head; b >= n.head - 5n; b--) if (n.hashAt(b) === tag?.blockHash) at = b;
        if (at === null) throw new Error("header not found");
        const [calls] = abiDecode(FN_AGGREGATE3.inTypes, `0x${params[0].data.slice(10)}`);
        return abiEncode(FN_AGGREGATE3.outTypes, [calls.map(([target, , cd]) => {
          const view = String(target).toLowerCase() === MULTICALL3_ADDRESS ? MC3_VIEWS.get(cd.slice(0, 10).toLowerCase()) : null;
          if (view) return [true, abiEncode(["uint256"], [view === "getChainId()" ? BigInt(chainId) : view === "getBlockNumber()" ? at : view === "getBasefee()" ? 7n : n.tsOf(at)])];
          assert.equal(String(target).toLowerCase(), pool);
          assert.equal(cd.slice(0, 10), A.GET_USER_ACCOUNT_DATA_FN.selector);
          const who = `0x${cd.slice(34, 74)}`.toLowerCase();
          let row = n.accounts.get(who) ?? ROW(0n, 0n, MAX);
          if (n.lieAccount) row = n.lieAccount(who, row);
          return [true, abiEncode(["uint256", "uint256", "uint256", "uint256", "uint256", "uint256"], row)];
        })]);
      }
      if (method === "eth_getLogs") {
        n.getLogs++;
        const f = params[0];
        assert.deepEqual(f.topics, [A.AAVE_V3_BORROW_TOPIC0], "every reserve: topic0 only");
        const from = BigInt(f.fromBlock);
        const to = BigInt(f.toBlock);
        if (n.holdLogs) await n.holdLogs;
        const logs = n.events.filter((e) => e.block >= from && e.block <= to)
          .map((e) => ({ address: pool, topics: [A.AAVE_V3_BORROW_TOPIC0, word(e.reserve), word(e.who), word(addr(0))], blockNumber: toQuantity(e.block), data: "0x" }));
        return n.lieLogs ? n.lieLogs(logs) : logs;
      }
      throw new Error(`unexpected ${method}`);
    },
  };
  return n;
}
const rpcOver = (nodes, chainId = 1) => makeFailoverRpc(HOSTS.slice(0, nodes.length), { expectChainId: chainId, retries: 0, clientFactory: (u) => nodes[HOSTS.indexOf(u)] });
const factoryOf = (byChain) => (urls, chainId) => rpcOver(byChain[chainId], chainId);
const envFor = (chains, extra = {}) => ({
  KEEPER_AAVE_V3_DISCOVERY: "1", KEEPER_AAVE_V3_CHAINS: chains.join(","), KEEPER_AAVE_V3_INDEX_EVERY_S: "1",
  ...Object.fromEntries(chains.map((c) => [`KEEPER_AAVE_V3_RPC_URLS_${c}`, HOSTS.slice(0, 2).join(",")])), ...extra,
});
function sourceFor(byChain, extra = {}) {
  const dir = tmpDir();
  const chains = Object.keys(byChain).map(Number);
  const cfg = A.aaveV3DiscoveryConfig(envFor(chains, extra), { stateDir: dir, rpcFactory: factoryOf(byChain) });
  return { dir, cfg, src: A.createAaveV3DiscoverySource(cfg) };
}
const stored = (dir, chainId = 1) => borrowersForMarket(loadBorrowerIndex(path.join(dir, `aave_v3_borrowers_${chainId}.json`), { chainId, morpho: A.AAVE_V3_DEPLOYMENTS[chainId].pool }), A.ALL_RESERVES_MARKET);
/** Cycle 1 (empty index: kicks the log index), then wait for it; cycle 2 scans the indexed borrowers. */
async function twoCycles(src) {
  const first = await src({ nowMs: NOW_MS });
  await src.indexing();
  const second = await src({ nowMs: NOW_MS + 1_000 });
  await src.indexing();
  return { first: first.chains[0], second: second.chains[0] };
}

// =====================================================================================================================
describe("W69 Aave v3: verified constants", () => {
  it("Borrow topic0, getUserAccountData selector and Pools are the verified ones", () => {
    // topic0 matched live Borrow logs on Ethereum and Base (2026-12-09); Pools: aave-address-book + provider.getPool()
    assert.equal(A.AAVE_V3_BORROW_TOPIC0, "0xb3d084820fb1a9decffb176436bd02558d15fac9b0ddfed8c465bc7359d7dce0");
    assert.equal(A.GET_USER_ACCOUNT_DATA_FN.selector, "0xbf92857c");
    assert.deepEqual(Object.keys(A.AAVE_V3_DEPLOYMENTS).map(Number), [1, 8453, 42161]);
    assert.equal(A.AAVE_V3_DEPLOYMENTS[1].pool, "0x87870bca3f3fd6335c3f4ce8392d69350b4fa4e2");
    assert.equal(A.AAVE_V3_DEPLOYMENTS[8453].pool, "0xa238dd80c259a72e81d7e4664a9801593f98d1c5");
    assert.equal(A.AAVE_V3_DEPLOYMENTS[42161].pool, "0x794a61358d6845594f94dc1db02a252b5b4814ad");
    assert.deepEqual([1, 8453, 42161].map((c) => A.AAVE_V3_DEPLOYMENTS[c].startBlock), [16_291_127n, 2_357_134n, 7_742_429n]);
    assert.equal(A.LIVE_BROADCAST_CAPABLE, false);
    assert.throws(() => A.aaveV3Deployment(10), /CHAIN_UNSUPPORTED/);
  });
});

describe("W69 Aave v3: exact-integer classification", () => {
  it("HF == 1e18 is NOT liquidatable, 1e18 - 1 is; no debt is never liquidatable; malformed rows are unreadable", () => {
    const debt = 10_000n * 10n ** 8n;
    assert.equal(A.classifyAaveV3Account(ROW(debt * 2n, debt, WAD)).liquidatable, false);
    assert.equal(A.classifyAaveV3Account(ROW(debt * 2n, debt, WAD - 1n)).liquidatable, true);
    assert.equal(A.classifyAaveV3Account(ROW(0n, 0n, 0n)).liquidatable, false, "HF 0 with no debt is not a liquidation");
    assert.equal(A.classifyAaveV3Account(ROW(1n, 0n, MAX)).liquidatable, false);
    for (const bad of [null, [1n, 2n, 3n, 4n, 5n], [...ROW(1n, 1n, 1n), 0n], [1, 1n, 1n, 1n, 1n, 1n], ROW(1n, -1n, 1n), ROW(1n, 1n, Number.NaN)]) {
      assert.equal(A.classifyAaveV3Account(bad), null);
    }
  });

  it("close-factor boundary: HF 0.95e18 -> 100 %, 0.95e18 + 1 -> 50 %; under $2,000 of account debt or collateral -> 100 %", () => {
    const big = 2_000n * 10n ** 8n;
    const cf = (coll, debt, hf) => A.classifyAaveV3Account(ROW(coll, debt, hf)).closeFactorBpsMin;
    assert.equal(cf(big * 3n, big * 2n, 950_000_000_000_000_000n), 10_000n);
    assert.equal(cf(big * 3n, big * 2n, 950_000_000_000_000_001n), 5_000n);
    assert.equal(cf(big * 3n, big - 1n, 990_000_000_000_000_000n), 10_000n, "debt $1,999.99999999");
    assert.equal(cf(big - 1n, big * 2n, 990_000_000_000_000_000n), 10_000n, "collateral under $2,000");
    assert.equal(cf(big, big, 990_000_000_000_000_000n), 5_000n, "exactly $2,000 each: 50 %");
    // the same rule as the cascade planner's (one source of truth)
    assert.equal(aaveCloseFactor({ debt: { userDebt: big, price: 1n, unit: 1n }, collateral: { userBalance: big, price: 1n, unit: 1n }, hf: 950_000_000_000_000_001n }).closeFactorBps, 5_000n);
    assert.equal(A.classifyAaveV3Account(ROW(big, big, WAD)).closeFactorBpsMin, null, "not liquidatable: no close factor");
  });
});

describe("W69 Aave v3: discovery + health scan through the 2-provider quorum", () => {
  it("honest baseline: every reserve's Borrow logs indexed, zero-debt borrower pruned, one candidate (HF 0.9) at the pin", async () => {
    const nodes = [node(), node()];
    const { dir, src } = sourceFor({ 1: nodes });
    const { first, second } = await twoCycles(src);
    assert.equal(first.status, "OK", first.error);
    assert.equal(first.scanned, 0, "empty index: nothing to scan yet, the index run starts in the background");
    assert.deepEqual(stored(dir), [SAFE, LIQ, EDGE].sort(), "REPAID pruned (pinned totalDebtBase == 0 on both providers)");
    assert.equal(second.status, "OK", second.error);
    assert.equal(second.index.status, "OK");
    assert.equal(second.index.complete, true);
    assert.equal(second.block, HEAD);
    assert.equal(second.scanned, 3);
    assert.equal(second.unreadable, 0);
    assert.deepEqual(second.candidates.map((c) => c.borrower), [LIQ], "EDGE (HF == 1e18) and SAFE are not candidates");
    assert.equal(second.candidates[0].healthFactor, 900_000_000_000_000_000n);
    assert.equal(second.candidates[0].closeFactorBpsMin, 10_000n, "HF 0.9 <= 0.95: 100 %");
    for (const n of nodes) assert.equal(n.methods.some((m) => SEND_METHODS.test(m)), false);
  });

  it("latency: the health scan is one parallel multicall round per provider (every chunk in flight at once); the index is off the path", async () => {
    const many = Array.from({ length: 400 }, (_, i) => addr(0x5000 + i));
    const accounts = ACCOUNTS();
    many.forEach((a, i) => accounts.set(a, ROW(30_000n * 10n ** 8n, 10_000n * 10n ** 8n, i === 7 ? WAD - 1n : 2n * WAD)));
    const events = [...EVENTS(), ...many.map((a, i) => ({ who: a, block: S0 + BigInt(i), reserve: RESERVE_A }))];
    const nodes = [node({ events, accounts }), node({ events, accounts })];
    const { src } = sourceFor({ 1: nodes });
    await src({ nowMs: NOW_MS });
    await src.indexing();
    let release;
    const hold = new Promise((r) => (release = r)); // the next index run's logs never answer during this cycle
    for (const n of nodes) {
      n.healthCalls = 0;
      n.healthPeak = 0;
      n.methods = [];
      n.holdLogs = hold;
    }
    const before = performance.now();
    const c = (await src({ nowMs: NOW_MS + 2_000 })).chains[0];
    const took = performance.now() - before;
    assert.equal(c.status, "OK", c.error);
    assert.equal(c.scanned, 403);
    assert.deepEqual(c.candidates.map((x) => x.borrower), [LIQ, many[7]], "equal debt: address order");
    assert.equal(c.liquidatableCount, 2);
    const chunks = Math.ceil(403 / 146);
    for (const n of nodes) {
      assert.equal(n.methods.filter((m) => m === "eth_getBlockByNumber").length, 1, "one head read per provider");
      assert.equal(n.healthCalls, chunks, "one eth_call per chunk, no retries");
      assert.equal(n.healthPeak, chunks, "all chunks in flight together: one round");
    }
    assert.equal(c.timing.healthRounds, 1);
    assert.equal(c.indexRunning, false, "reported as of the cycle start");
    console.log(`[w69 aave latency] 403 borrowers, ${chunks} chunks/provider in 1 round: head ${c.timing.headMs.toFixed(1)} ms + health ${c.timing.healthMs.toFixed(1)} ms (cycle ${took.toFixed(1)} ms, mock 5 ms per call)`);
    release();
    await src.indexing();
  });

  for (const [what, lie] of [
    ["omits LIQ's Borrow log", (logs) => logs.filter((l) => l.topics[2] !== word(LIQ))],
    ["forges a Borrow log for PHANTOM", (logs) => [...logs, { ...logs[0], topics: [logs[0].topics[0], logs[0].topics[1], word(PHANTOM), logs[0].topics[3]] }]],
  ]) {
    it(`counterexample: one provider ${what} -> DISCOVERY_BEHIND, nothing indexed, the range is retried`, async () => {
      const liar = node();
      liar.lieLogs = lie;
      const { dir, src } = sourceFor({ 1: [node(), liar] });
      const { second } = await twoCycles(src);
      assert.equal(second.index.status, "DISCOVERY_BEHIND");
      assert.equal(second.index.lastIndexedBlock, null, "cursor did not move");
      assert.deepEqual(fs.existsSync(path.join(dir, "aave_v3_borrowers_1.json")) ? stored(dir) : [], []);
      assert.equal(second.scanned, 0);
      assert.deepEqual(second.candidates, []);
      liar.lieLogs = null; // the provider turns honest: the same range is read again and committed
      await (await src({ nowMs: NOW_MS + 2_000 }), src.indexing());
      assert.deepEqual(stored(dir), [SAFE, LIQ, EDGE].sort());
    });
  }

  for (const [what, lie] of [
    ["claims a healthy borrower is liquidatable", (who, row) => (who === SAFE ? ROW(row[0], row[1], WAD / 2n) : row)],
    ["hides the liquidatable borrower", (who, row) => (who === LIQ ? ROW(row[0], row[1], 2n * WAD) : row)],
  ]) {
    it(`counterexample: one provider ${what} -> SCAN_STATE_MISMATCH, no candidate`, async () => {
      const nodes = [node(), node()];
      const { src } = sourceFor({ 1: nodes });
      await src({ nowMs: NOW_MS });
      await src.indexing();
      nodes[1].lieAccount = lie;
      const c = (await src({ nowMs: NOW_MS + 500 })).chains[0];
      assert.equal(c.status, "SCAN_STATE_MISMATCH");
      assert.deepEqual(c.candidates, []);
    });
  }

  it("stale head: every provider's head older than the lag limit -> STALE_HEAD, no state read, no candidate", async () => {
    const nodes = [node(), node()];
    const { src } = sourceFor({ 1: nodes });
    await src({ nowMs: NOW_MS });
    await src.indexing();
    for (const n of nodes) {
      n.staleS = 31n;
      n.calls = 0;
    }
    const c = (await src({ nowMs: NOW_MS + 500 })).chains[0];
    assert.equal(c.status, "STALE_HEAD");
    assert.deepEqual(c.candidates, []);
    assert.deepEqual(nodes.map((n) => n.calls), [0, 0]);
  });

  it("one provider only answering (other down / lagging) -> no quorum, no candidate; a single configured provider is refused", async () => {
    const nodes = [node(), node()];
    const { src } = sourceFor({ 1: nodes });
    await src({ nowMs: NOW_MS });
    await src.indexing();
    nodes[1].staleS = 600n;
    const c = (await src({ nowMs: NOW_MS + 500 })).chains[0];
    assert.equal(c.status, "STALE_HEAD");
    assert.deepEqual(c.candidates, []);
    const one = { ...envFor([1]), KEEPER_AAVE_V3_RPC_URLS_1: HOSTS[0] };
    assert.throws(() => A.aaveV3DiscoveryConfig(one, { stateDir: tmpDir(), rpcFactory: (u, id) => makeFailoverRpc(u, { expectChainId: id }) }), /must name >= 2 distinct providers/);
    const sameHost = { ...envFor([1]), KEEPER_AAVE_V3_RPC_URLS_1: "https://eth-mainnet.g.alchemy.com/v2/k1,https://base-mainnet.g.alchemy.com/v2/k2" };
    assert.throws(() => A.aaveV3DiscoveryConfig(sameHost, { stateDir: tmpDir(), rpcFactory: (u, id) => makeFailoverRpc(u, { expectChainId: id }) }), /must name >= 2 distinct providers/);
  });

  it("reorg / unconfirmed pin: a provider on another branch at the pin -> refused (no candidate); an orphaned Borrow is dropped by the re-read", async () => {
    const nodes = [node(), node()];
    const { dir, src } = sourceFor({ 1: nodes });
    await src({ nowMs: NOW_MS });
    await src.indexing();
    assert.ok(stored(dir).includes(EDGE));
    nodes[1].forkFrom = HEAD; // same head number, another hash: the pin is not canonical on both
    const c = (await src({ nowMs: NOW_MS + 500 })).chains[0];
    assert.equal(c.status, "SCAN_BLOCK_NOT_CANONICAL");
    assert.deepEqual(c.candidates, []);
    // both providers move to the new branch, on which EDGE's Borrow (HEAD - 3) never happened
    for (const n of nodes) {
      n.forkFrom = HEAD - 4n;
      n.events = n.events.filter((e) => e.who !== EDGE);
    }
    await src({ nowMs: NOW_MS + 2_000 });
    await src.indexing();
    assert.equal(stored(dir).includes(EDGE), false, "orphaned borrower dropped by the reorg re-read window");
  });

  it("three chains in parallel: a lying Base provider stalls only Base; Ethereum and Arbitrum still report their candidates", async () => {
    const mk = (chainId) => node({ chainId, pool: A.AAVE_V3_DEPLOYMENTS[chainId].pool, head: A.AAVE_V3_DEPLOYMENTS[chainId].startBlock + 999n,
      events: EVENTS().map((e) => ({ ...e, block: e.block - S0 + A.AAVE_V3_DEPLOYMENTS[chainId].startBlock })) });
    const byChain = { 1: [mk(1), mk(1)], 8453: [mk(8453), mk(8453)], 42161: [mk(42161), mk(42161)] };
    const { src } = sourceFor(byChain);
    await src({ nowMs: NOW_MS });
    await src.indexing();
    byChain[8453][0].lieAccount = (who, row) => (who === LIQ ? ROW(row[0], row[1], 2n * WAD) : row);
    const out = await src({ nowMs: NOW_MS + 500 });
    assert.equal(out.liveBroadcastCapable, false);
    const by = Object.fromEntries(out.chains.map((c) => [c.chainId, c]));
    assert.deepEqual(by[1].candidates.map((c) => c.borrower), [LIQ]);
    assert.deepEqual(by[42161].candidates.map((c) => c.borrower), [LIQ]);
    assert.equal(by[8453].status, "SCAN_STATE_MISMATCH");
    assert.deepEqual(by[8453].candidates, []);
  });
});

describe("W69 Aave v3: config and the disarmed runner", () => {
  it("flag default 0 builds nothing; only \"0\"/\"1\"; unknown chain, early start block and bad ints are refused", () => {
    assert.equal(A.aaveV3DiscoveryConfig({}, { stateDir: tmpDir() }), null);
    assert.equal(A.aaveV3DiscoveryConfig({ KEEPER_AAVE_V3_DISCOVERY: "0" }, { stateDir: tmpDir() }), null);
    for (const bad of ["yes", "true", "2", " 1x"]) assert.throws(() => A.aaveV3DiscoveryConfig({ KEEPER_AAVE_V3_DISCOVERY: bad }, { stateDir: tmpDir() }), /KEEPER_AAVE_V3_DISCOVERY/);
    const f = factoryOf({ 1: [node(), node()], 10: [node(), node()] });
    assert.throws(() => A.aaveV3DiscoveryConfig(envFor([10]), { stateDir: tmpDir(), rpcFactory: f }), /no verified Aave v3 Pool for chain 10/);
    assert.throws(() => A.aaveV3DiscoveryConfig(envFor([1], { KEEPER_AAVE_V3_START_BLOCK_1: String(S0 - 1n) }), { stateDir: tmpDir(), rpcFactory: f }), /must be a block >= 16291127/);
    assert.equal(A.aaveV3DiscoveryConfig(envFor([1], { KEEPER_AAVE_V3_START_BLOCK_1: String(S0 + 5n) }), { stateDir: tmpDir(), rpcFactory: f }).chains[0].startBlock, S0 + 5n);
    assert.throws(() => A.aaveV3DiscoveryConfig(envFor([1], { KEEPER_AAVE_V3_MAX_HEAD_LAG_S: "0" }), { stateDir: tmpDir(), rpcFactory: f }), /KEEPER_AAVE_V3_MAX_HEAD_LAG_S/);
    assert.throws(() => A.aaveV3DiscoveryConfig(envFor([1, 1]), { stateDir: tmpDir(), rpcFactory: f }), /distinct chain ids/);
  });

  it("main --once with KEEPER_LIVE_ARMED=0: the liquidatable borrower reaches keeper_status.json as a disarmed target; nothing signs or sends", async () => {
    const nodes = [node(), node()];
    const dir = tmpDir();
    const env = { KEEPER_LIVE_ARMED: "0", KEEPER_ENABLE_PEGKEEPER: "0", KEEPER_ENABLE_SKY: "0", KEEPER_ENABLE_AVANTIS: "0", KEEPER_CASCADE_LIVE_PLANS: "1", ...envFor([1]) };
    const deps = { stdout: { write: () => true }, stderr: { write: () => true }, now: () => NOW_MS, aaveV3RpcFactory: factoryOf({ 1: nodes }) };
    assert.equal(await main(["--once", "--state-dir", dir], env, deps), 0); // cycle 1 + its index run
    let out = "";
    assert.equal(await main(["--once", "--state-dir", dir], env, { ...deps, stdout: { write: (s) => ((out += s), true) } }), 0);
    const status = JSON.parse(fs.readFileSync(path.join(dir, "keeper_status.json"), "utf8"));
    for (const doc of [status, JSON.parse(out)]) {
      assert.equal(doc.mode, "DRY_RUN_SIMULATION_ONLY");
      assert.equal(doc.liveBroadcastCapable, false);
      assert.equal("liveExecution" in doc, false);
      assert.equal(doc.broadcastedCount, 0);
      const c = doc.aaveV3Discovery.chains[0];
      assert.equal(c.status, "OK", c.error);
      assert.deepEqual(c.candidates.map((x) => x.borrower), [LIQ]);
      assert.equal(doc.cascadeOverdrive, undefined, "no cascade plan is built from a discovery candidate");
    }
    const methods = new Set(nodes.flatMap((n) => n.methods));
    assert.deepEqual([...methods].filter((m) => SEND_METHODS.test(m)), []);
    for (const m of methods) assert.ok(["eth_chainId", "eth_blockNumber", "eth_getBlockByNumber", "eth_call", "eth_getLogs"].includes(m), m);
  });

  it("main refuses (exit 2, before any cycle) a discovery chain without two distinct providers", async () => {
    const dir = tmpDir();
    let err = "";
    const env = { KEEPER_LIVE_ARMED: "0", KEEPER_ENABLE_PEGKEEPER: "0", KEEPER_ENABLE_SKY: "0", KEEPER_ENABLE_AVANTIS: "0", ...envFor([1]), KEEPER_AAVE_V3_RPC_URLS_1: HOSTS[0] };
    const code = await main(["--once", "--state-dir", dir], env, { stdout: { write: () => true }, stderr: { write: (s) => ((err += s), true) } });
    assert.equal(code, 2);
    assert.match(err, /KEEPER_AAVE_V3_RPC_URLS_1 must name >= 2 distinct providers/);
    assert.equal(fs.existsSync(path.join(dir, "keeper_status.json")), false);
  });
});
