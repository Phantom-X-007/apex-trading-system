// W69 follow-up to #823 (lane-b): the durable Morpho borrower index reads every log range through the same
// 2-provider quorum as Borrow-log discovery. A range is committed (and the cursor moves) only when >= 2 distinct
// providers answer the same Borrow sightings; one that omits, forges or marks removed a Borrow log, or does not answer,
// leaves the range unindexed and retried. Dry runs (no quorum) still read the one failover client.
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { after, describe, it } from "node:test";

import * as I from "../../morpho_borrower_indexer.mjs";
import * as W from "../../morpho_preliq_watcher.mjs";
import { FN_AGGREGATE3, abiDecode, abiEncode, makeFailoverRpc, openScanQuorum, toQuantity } from "../../rpc_and_safety.mjs";
import { FIXTURE_MARKET, FIXTURE_PRELIQ, armedScanFixture } from "./armed_morpho_fixture.mjs";

const A = (n) => `0x${BigInt(n).toString(16).padStart(40, "0")}`;
const word = (a) => `0x${"0".repeat(24)}${a.slice(2)}`;
const show = (v) => JSON.stringify(v, (_k, x) => (typeof x === "bigint" ? String(x) : x));
const upper = (h) => `0x${String(h).slice(2).toUpperCase()}`;
const MORPHO = A(0xb10);
const MKT = `0x${"ab".repeat(32)}`;
const HOSTS = ["https://rpc.alpha.invalid/k", "https://rpc.beta.invalid/k", "https://rpc.gamma.invalid/k"];
const S0 = 1_000_000n;
const HEAD = S0 + 999n;
const OLD = A(0x1001);
const VICTIM = A(0x1002); // borrows at S0 + 500: inside the second 500-block chunk
const TIP = A(0x1003);
const PHANTOM = A(0xdead);
const EVENTS = [{ who: OLD, block: S0 + 10n }, { who: VICTIM, block: S0 + 500n }, { who: TIP, block: HEAD - 3n }];
const borrowLog = (who, block, address = MORPHO) => ({ address, topics: [I.BORROW_TOPIC0, MKT, word(who), word(A(0x999))], blockNumber: toQuantity(block), data: "0x" });

const tmpDirs = [];
const tmpFile = () => {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), "w69-idxq-"));
  tmpDirs.push(d);
  return path.join(d, "index.json");
};
after(() => {
  for (const d of tmpDirs) fs.rmSync(d, { recursive: true, force: true });
});

/** One provider's node: the canonical Borrow logs, optionally rewritten by `lie`; `down` = every call is a transport failure. */
function node({ lie = null, head = HEAD, zeroShares = false } = {}) {
  const n = {
    lie, down: false, getLogs: 0,
    async call(method, params = []) {
      if (n.down) throw Object.assign(new Error("connect ECONNREFUSED"), { transport: true });
      if (method === "eth_chainId") return "0x1";
      if (method === "eth_blockNumber") return toQuantity(head);
      if (method === "eth_getBlockByNumber") return { number: toQuantity(head), hash: `0x${head.toString(16).padStart(64, "0")}`, timestamp: toQuantity(1_800_000_000n - (HEAD - head) * 12n), baseFeePerGas: "0x1" };
      if (method === "eth_getLogs") {
        n.getLogs++;
        const from = BigInt(params[0].fromBlock);
        const to = BigInt(params[0].toBlock);
        const logs = EVENTS.filter((e) => e.block >= from && e.block <= to).map((e) => borrowLog(e.who, e.block));
        return n.lie ? n.lie(logs, from, to) : logs;
      }
      if (method === "eth_call" && zeroShares) { // a single provider claiming every borrower repaid (position = 0 shares)
        const [calls] = abiDecode(FN_AGGREGATE3.inTypes, `0x${params[0].data.slice(10)}`);
        return abiEncode(FN_AGGREGATE3.outTypes, [calls.map(() => [true, abiEncode(["uint256", "uint128", "uint128"], [0n, 0n, 0n])])]);
      }
      throw new Error(`unexpected ${method}`);
    },
  };
  return n;
}
const rpcOver = (nodes) => makeFailoverRpc(HOSTS.slice(0, nodes.length), { expectChainId: 1, retries: 0, clientFactory: (u) => nodes[HOSTS.indexOf(u)] });
const run = (file, rpc, extra = {}) => I.runBorrowerIndexer({
  rpc, file, chainId: 1, morpho: MORPHO, markets: [{ marketId: MKT, startBlock: S0 }], headBlock: HEAD, maxChunkBlocks: 500n, minChunkBlocks: 500n,
  quorum: { providers: rpc.providers }, ...extra,
});
const stored = (file) => (fs.existsSync(file) ? I.borrowersForMarket(I.loadBorrowerIndex(file, { chainId: 1, morpho: MORPHO }), MKT) : []);

const LIES = {
  omits: (logs) => logs.filter((l) => l.topics[2] !== word(VICTIM)),
  forges: (logs, from, to) => (S0 + 600n >= from && S0 + 600n <= to ? [...logs, borrowLog(PHANTOM, S0 + 600n)] : logs),
  "marks removed": (logs) => logs.map((l) => (l.topics[2] === word(VICTIM) ? { ...l, removed: true } : l)),
};

// =====================================================================================================================
describe("W69 durable Morpho index: every log range needs >= 2 agreeing providers", () => {
  it("honest baseline (one provider upper-case with leading-zero quantities, one with a removed and a foreign log): indexed in one parallel round per range", async () => {
    const shouty = node({ lie: (logs) => logs.map((l) => ({ ...l, address: upper(l.address), topics: l.topics.map(upper), blockNumber: `0x000${BigInt(l.blockNumber).toString(16)}` })) });
    const noisy = node({ lie: (logs, from) => [...logs, { ...borrowLog(PHANTOM, from), removed: true }, borrowLog(PHANTOM, from, A(0xbad))] });
    const file = tmpFile();
    const res = await run(file, rpcOver([shouty, noisy]));
    const m = res.markets[MKT];
    assert.equal(m.status, "OK", m.error);
    assert.equal(m.lastIndexedBlock, HEAD);
    assert.equal(m.complete, true);
    assert.deepEqual(stored(file), [OLD, VICTIM, TIP]);
    assert.equal(m.chunks, 2);
    assert.deepEqual([shouty.getLogs, noisy.getLogs], [2, 2], "each range: one eth_getLogs per provider, no extra round trip");
  });

  for (const [what, lie] of Object.entries(LIES)) {
    for (const width of [2, 3]) {
      it(`${width} providers, one ${what} a Borrow log (each position): the range stays unindexed, nothing forged is stored, and the borrower lands once they agree`, async () => {
        for (let liar = 0; liar < width; liar++) {
          const nodes = Array.from({ length: width }, (_, i) => node({ lie: i === liar ? lie : null }));
          const rpc = rpcOver(nodes);
          const file = tmpFile();
          const r1 = (await run(file, rpc)).markets[MKT];
          assert.equal(r1.status, "DISCOVERY_BEHIND", `liar ${liar}: ${r1.status} ${r1.error}`);
          assert.equal(r1.lastIndexedBlock, S0 + 499n, "the agreed first range is kept; the cursor stops before the disputed one");
          assert.equal(r1.complete, false);
          assert.deepEqual(stored(file), [OLD]);
          // retried: the liar now agrees (2 providers) or is down, leaving 2 honest answers (3 providers)
          if (width === 2) nodes[liar].lie = null;
          else nodes[liar].down = true;
          const r2 = (await run(file, rpc)).markets[MKT];
          assert.equal(r2.status, "OK", r2.error);
          assert.equal(r2.lastIndexedBlock, HEAD);
          assert.deepEqual(stored(file), [OLD, VICTIM, TIP], `liar ${liar}: the omitted borrower is indexed and no phantom ever is`);
        }
      });
    }
  }

  it("a provider down at the start is no answer: nothing is indexed until it is back (2 providers); with 3, the other two suffice", async () => {
    const nodes = [node(), node()];
    nodes[1].down = true;
    const rpc = rpcOver(nodes);
    const file = tmpFile();
    const r1 = (await run(file, rpc)).markets[MKT];
    assert.equal(r1.status, "DISCOVERY_BEHIND");
    assert.equal(r1.lastIndexedBlock, null);
    assert.equal(fs.existsSync(file), false, "no range committed, nothing written");
    nodes[1].down = false;
    const r2 = (await run(file, rpc)).markets[MKT];
    assert.equal(r2.status, "OK", r2.error);
    assert.deepEqual(stored(file), [OLD, VICTIM, TIP]);
    const three = [node(), node(), node()];
    three[0].down = true;
    const file3 = tmpFile();
    assert.equal((await run(file3, rpcOver(three))).markets[MKT].status, "OK");
    assert.deepEqual(stored(file3), [OLD, VICTIM, TIP]);
  });

  it("two entries of one provider (same rpcProviderKey) are one answer, never a quorum", async () => {
    const rpc = rpcOver([node()]);
    const file = tmpFile();
    const r = (await run(file, rpc, { quorum: { providers: [rpc.providers[0], { ...rpc.providers[0] }] } })).markets[MKT];
    assert.equal(r.status, "DISCOVERY_BEHIND");
    assert.equal(r.lastIndexedBlock, null);
  });

  it("armed prune reads the quorum's pinned batch: one provider answering zero shares drops nobody", async () => {
    const nodes = [node({ zeroShares: true }), node({ zeroShares: true })];
    const rpc = rpcOver(nodes);
    const file = tmpFile();
    await run(file, rpc);
    let asked = 0;
    const callMany = async (items) => {
      asked += items.length;
      return items.map(() => ({ ok: true, value: [0n, 7n, 0n] })); // what >= 2 providers agreed at the pinned block
    };
    const r = (await run(file, rpc, { pruneZeroBorrowShares: true, quorum: { providers: rpc.providers, callMany } })).markets[MKT];
    assert.equal(asked, 3);
    assert.equal(r.pruned, 0);
    assert.equal(r.sharesUpdated, 3);
    assert.deepEqual(stored(file), [OLD, VICTIM, TIP]);
  });

  it("dry run (no quorum) is unchanged: one failover client, the second provider is never asked", async () => {
    const nodes = [node(), node({ lie: LIES.omits })];
    const file = tmpFile();
    const res = await run(file, rpcOver(nodes), { quorum: null });
    assert.equal(res.markets[MKT].status, "OK");
    assert.deepEqual([nodes[0].getLogs, nodes[1].getLogs], [2, 0]);
    assert.deepEqual(stored(file), [OLD, VICTIM, TIP]);
  });
});

// =====================================================================================================================
describe("W69 watcher wiring: the armed scan's quorum reaches the index", () => {
  it("openScanQuorum names the providers at or past the pin (a lagging one is never asked for index logs)", async () => {
    const nodes = [node(), node(), node({ head: HEAD - 1n })];
    const q = await openScanQuorum(rpcOver(nodes), { chainId: 1, nowMs: 1_800_000_000_000, maxHeadLagS: 60 });
    assert.equal(q.head.number, HEAD);
    assert.deepEqual(q.scanProviders.map((p) => p.provider), ["rpc.alpha.invalid", "rpc.beta.invalid"]);
  });

  it("advanceMorphoBorrowerIndex with a scan quorum: a provider that omits a Borrow log degrades the index, never commits it", async () => {
    const file = tmpFile();
    const cfg = W.morphoConfigFromEnv({
      MORPHO_RPC_URLS: "https://x.test", MORPHO_BLUE: MORPHO, MORPHO_TARGETS_FILE: "targets.json", MORPHO_NATIVE_PRICE_USD: "3000",
      HIDDEN_EDGES_MORPHO_INDEX_PATH: file, HIDDEN_EDGES_MORPHO_INDEX_START_BLOCK: String(S0),
    });
    const nodes = [node({ lie: LIES.omits }), node()];
    const rpc = rpcOver(nodes);
    const scanQuorum = { scanProviders: rpc.providers, callMany: null };
    const a = await W.advanceMorphoBorrowerIndex({ cfg, rpc, headNumber: HEAD, marketIds: [MKT], scanQuorum });
    assert.equal(a.report.markets[MKT].status, "DISCOVERY_BEHIND");
    assert.equal(a.report.status, "DEGRADED");
    assert.deepEqual(a.byMarket.get(MKT), []);
    nodes[0].lie = null;
    const b = await W.advanceMorphoBorrowerIndex({ cfg, rpc, headNumber: HEAD, marketIds: [MKT], scanQuorum });
    assert.equal(b.report.status, "OK");
    assert.deepEqual(b.byMarket.get(MKT), [OLD, VICTIM, TIP]);
  });

  it("an armed scanMorpho (quorum) indexes only what both scan providers agree on", async () => {
    const dir = path.dirname(tmpFile());
    const fx = armedScanFixture(dir);
    const head = 24_000_000n;
    const file = path.join(dir, "idx.json");
    const cfg = W.morphoConfigFromEnv({ ...fx.env, MORPHO_DISCOVERY_BLOCKS: "0", HIDDEN_EDGES_MORPHO_INDEX_PATH: file, HIDDEN_EDGES_MORPHO_INDEX_START_BLOCK: String(head - 100n) });
    const base = fx.rpcFor("morpho", cfg);
    const lies = [null, null];
    const honest = (to) => [{ ...borrowLog(VICTIM, head - 50n), topics: [I.BORROW_TOPIC0, FIXTURE_MARKET, word(VICTIM), word(A(0x999))] }].filter((l) => BigInt(l.blockNumber) <= to);
    const rpc = {
      call: (m, p) => base.call(m, p),
      providers: base.providers.map((p, i) => ({
        provider: p.provider,
        call: (m, params) => (m === "eth_getLogs" ? (lies[i] ?? ((x) => x))(honest(BigInt(params[0].toBlock))) : p.call(m, params)),
      })),
    };
    const scan = () => W.scanMorpho({
      cfg, rpc, nowMs: 1_800_000_000_000, quorum: true, cycle: 1, morphoState: W.createMorphoScanState(),
      readFile: () => ({ chainId: 1, morphoBlue: MORPHO, targets: [{ marketId: FIXTURE_MARKET, borrower: A(0x1), preLiquidation: FIXTURE_PRELIQ, loanPriceUsd: "1" }] }),
    });
    lies[0] = () => [];
    const r1 = (await scan()).summary.morphoIndex;
    assert.equal(r1.markets[FIXTURE_MARKET].status, "DISCOVERY_BEHIND", show(r1));
    lies[0] = null;
    const r2 = (await scan()).summary.morphoIndex;
    assert.equal(r2.markets[FIXTURE_MARKET].status, "OK", show(r2));
    assert.equal(r2.markets[FIXTURE_MARKET].borrowers, 1);
  });
});
