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
import { FN_AGGREGATE3, MULTICALL3_ADDRESS, abiDecode, abiEncode, defineFn, makeFailoverRpc, openScanQuorum, toQuantity } from "../../rpc_and_safety.mjs";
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

const NOW_MS = 1_800_000_000_000;
const tsOf = (n) => 1_800_000_000n - (HEAD - n) * 12n;
// Multicall3 header views (openScanQuorum leads every pinned batch with them), by selector
const MC3_VIEWS = new Map(["getChainId()", "getBlockNumber()", "getCurrentBlockTimestamp()", "getBasefee()"].map((sig) => [defineFn(sig, [], ["uint256"]).selector.toLowerCase(), sig]));

/**
 * One provider's node: the canonical Borrow logs, optionally rewritten by `lie`; `down` = every call is a transport
 * failure. Its chain's block hashes are the canonical ones below `forkFrom` and its own branch's from there on; a
 * pinned eth_call (EIP-1898 blockHash) of a hash not on its chain answers "header not found", as a node does.
 * r3: `forkFrom` can change mid-run (the node switches branch); `onLogs(from, to)` is awaited before its logs answer;
 * `seq` records its eth_getLogs ("L<from>") and eth_call ("C") answers in the order they complete.
 */
function node({ lie = null, head = HEAD, zeroShares = false, forkFrom = null, onLogs = null } = {}) {
  const hashAt = (b) => `0x${b.toString(16).padStart(62, "0")}${n.forkFrom !== null && b >= n.forkFrom ? "fb" : "00"}`;
  const n = {
    lie, down: false, getLogs: 0, ethCalls: 0, forkFrom, onLogs, seq: [],
    async call(method, params = []) {
      if (n.down) throw Object.assign(new Error("connect ECONNREFUSED"), { transport: true, network: true }); // (#847 r2: typed no-answer)
      if (method === "eth_chainId") return "0x1";
      if (method === "eth_blockNumber") return toQuantity(head);
      if (method === "eth_getBlockByNumber") return { number: toQuantity(head), hash: hashAt(head), timestamp: toQuantity(tsOf(head)), baseFeePerGas: "0x1" };
      if (method === "eth_call") {
        n.ethCalls++;
        n.seq.push("C");
        const tag = params[1];
        let at = head;
        if (tag && typeof tag === "object") {
          at = null;
          for (let b = head; b >= head - 5n; b--) if (hashAt(b) === tag.blockHash) at = b;
          if (at === null) throw new Error("header not found");
        }
        const [calls] = abiDecode(FN_AGGREGATE3.inTypes, `0x${params[0].data.slice(10)}`);
        return abiEncode(FN_AGGREGATE3.outTypes, [calls.map(([target, , cd]) => {
          const view = String(target).toLowerCase() === MULTICALL3_ADDRESS ? MC3_VIEWS.get(cd.slice(0, 10).toLowerCase()) : null;
          if (view) return [true, abiEncode(["uint256"], [view === "getChainId()" ? 1n : view === "getBlockNumber()" ? at : view === "getBasefee()" ? 1n : tsOf(at)])];
          // a position: zeroShares = this provider claims every borrower repaid
          return [true, abiEncode(["uint256", "uint128", "uint128"], [0n, zeroShares ? 0n : 7n, 0n])];
        })]);
      }
      if (method === "eth_getLogs") {
        n.getLogs++;
        const from = BigInt(params[0].fromBlock);
        const to = BigInt(params[0].toBlock);
        const logs = EVENTS.filter((e) => e.block >= from && e.block <= to).map((e) => borrowLog(e.who, e.block));
        n.seq.push(`L${from - S0}`);
        await n.onLogs?.(from, to);
        return n.lie ? n.lie(logs, from, to) : logs;
      }
      throw new Error(`unexpected ${method}`);
    },
  };
  return n;
}
const rpcOver = (nodes) => makeFailoverRpc(HOSTS.slice(0, nodes.length), { expectChainId: 1, retries: 0, clientFactory: (u) => nodes[HOSTS.indexOf(u)] });
/** What advanceMorphoBorrowerIndex hands the index: the armed scan's openScanQuorum (r2: pinned batch reader, pin witness, pin). */
const quorumOf = (q) => ({ providers: q.scanProviders, callMany: q.callMany, confirmPin: q.confirmPin, head: q.head.number });
const scanQuorum = (rpc) => openScanQuorum(rpc, { chainId: 1, nowMs: NOW_MS, maxHeadLagS: 60 });
const run = async (file, rpc, extra = {}) => I.runBorrowerIndexer({
  rpc, file, chainId: 1, morpho: MORPHO, markets: [{ marketId: MKT, startBlock: S0 }], headBlock: HEAD, maxChunkBlocks: 500n, minChunkBlocks: 500n,
  ...("quorum" in extra ? {} : { quorum: quorumOf(await scanQuorum(rpc)) }), ...extra,
});
const stored = (file) => (fs.existsSync(file) ? I.borrowersForMarket(I.loadBorrowerIndex(file, { chainId: 1, morpho: MORPHO }), MKT) : []);

/** r3: every eth_getLogs answer of a node is followed by a pin confirmation before its next eth_getLogs (and at the end). */
function assertBracketed(seq) {
  seq.forEach((x, i) => {
    if (x === "C") return;
    const next = seq.slice(i + 1).find((y) => y === "C" || y.startsWith("L"));
    assert.equal(next, "C", `${seq.join(" ")}: the read at ${i} is not followed by a confirmation`);
  });
}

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
    // r2: one pin confirmation per provider per run in the first range's round; r3: plus one after each range's logs
    assert.deepEqual([shouty.ethCalls, noisy.ethCalls], [3, 3], "r3: 1 pre-read + 1 post-read confirmation per range");
    for (const n of [shouty, noisy]) assert.deepEqual(n.seq.filter((x) => x !== "C").length, 2);
    for (const n of [shouty, noisy]) assertBracketed(n.seq);
  });

  it("r2 honest baseline: providers one block apart with the same hash at the pin still index", async () => {
    for (const order of [0, 1]) {
      const nodes = [node({ head: HEAD + 1n }), node()];
      if (order) nodes.reverse();
      const file = tmpFile();
      const m = (await run(file, rpcOver(nodes))).markets[MKT];
      assert.equal(m.status, "OK", m.error);
      assert.equal(m.lastIndexedBlock, HEAD);
      assert.deepEqual(stored(file), [OLD, VICTIM, TIP]);
      assert.deepEqual(nodes.map((n) => [n.getLogs, n.ethCalls]), [[2, 3], [2, 3]]);
    }
  });

  it("r2 (finding 1): a provider a block ahead on another branch at the pin is no witness: the cursor never passes a pin only one provider confirms", async () => {
    for (const order of [0, 1]) {
      const nodes = [node({ head: HEAD + 1n, forkFrom: HEAD }), node()]; // both report the same Borrow logs
      if (order) nodes.reverse();
      const rpc = rpcOver(nodes);
      const q = await scanQuorum(rpc);
      assert.equal(q.head.number, HEAD);
      assert.equal(q.scanProviders.length, 2, "openScanQuorum admits both (heads differ in number, not at one number)");
      const file = tmpFile();
      const m = (await run(file, rpc, { quorum: quorumOf(q) })).markets[MKT];
      assert.equal(m.status, "DISCOVERY_BEHIND", `order ${order}: ${m.status} ${m.error}`);
      assert.match(m.error, /SCAN_PIN_UNCONFIRMED/);
      assert.equal(m.lastIndexedBlock, null);
      assert.equal(fs.existsSync(file), false, "no range committed, nothing written");
    }
    // with a third provider on the pinned branch, the two witnesses suffice and the forked one is left out
    const three = [node({ head: HEAD + 1n, forkFrom: HEAD, lie: LIES.forges }), node(), node()];
    const file3 = tmpFile();
    const m3 = (await run(file3, rpcOver(three))).markets[MKT];
    assert.equal(m3.status, "OK", m3.error);
    assert.deepEqual(stored(file3), [OLD, VICTIM, TIP]);
  });

  it("r3 (Codex mid-run reorg): both confirm the pin in the first range, one switches branch before the second: DISCOVERY_BEHIND, cursor stays at the first range", async () => {
    for (const who of [0, 1]) {
      const nodes = [node(), node()];
      // the switch lands when that provider is asked for the second range: its Borrow logs still match the other's
      nodes[who].onLogs = (from) => {
        if (from === S0 + 500n) nodes[who].forkFrom = S0 + 900n;
      };
      const file = tmpFile();
      const m = (await run(file, rpcOver(nodes))).markets[MKT];
      assert.equal(m.status, "DISCOVERY_BEHIND", `switcher ${who}: ${m.status} ${m.error}`);
      assert.match(m.error, /SCAN_PIN_UNCONFIRMED.*after its logs/);
      assert.equal(m.lastIndexedBlock, S0 + 499n);
      assert.equal(m.complete, false);
      assert.equal(I.loadBorrowerIndex(file, { chainId: 1, morpho: MORPHO }).markets.get(MKT).lastIndexedBlock, S0 + 499n, "persisted cursor");
      assert.deepEqual(stored(file), [OLD]);
    }
  });

  it("r3: a reorg on one provider between its log read and its confirmation is no answer (2 providers: nothing indexed; 3: the other two suffice)", async () => {
    for (const width of [2, 3]) {
      for (let who = 0; who < width; who++) {
        // 2 providers: the switcher's logs still match (only the bracket can catch it); 3: its logs name a phantom
        const nodes = Array.from({ length: width }, (_, i) => node({ lie: i === who && width === 3 ? LIES.forges : null }));
        nodes[who].onLogs = async (from) => {
          if (from !== S0) return;
          await new Promise((r) => setTimeout(r, 5)); // its pre-read confirmation (same round) has landed by now
          assert.equal(nodes[who].ethCalls, 1, "the pre-read confirmation answered before the switch");
          nodes[who].forkFrom = HEAD - 2n;
        };
        const file = tmpFile();
        const m = (await run(file, rpcOver(nodes))).markets[MKT];
        if (width === 2) {
          assert.equal(m.status, "DISCOVERY_BEHIND", `width 2, switcher ${who}: ${m.status} ${m.error}`);
          assert.match(m.error, /SCAN_PIN_UNCONFIRMED/);
          assert.equal(m.lastIndexedBlock, null);
          assert.equal(fs.existsSync(file), false, "no range committed, nothing written");
        } else {
          assert.equal(m.status, "OK", `width 3, switcher ${who}: ${m.error}`);
          assert.equal(m.lastIndexedBlock, HEAD);
          assert.deepEqual(stored(file), [OLD, VICTIM, TIP], "the switcher's phantom is never stored");
          nodes.forEach((n, i) => i === who || assert.equal(n.ethCalls, 3, `provider ${i}: pre-read + one post-read confirmation per range`));
        }
      }
    }
  });

  it("r2: openScanQuorum.confirmPin is one pinned header batch: a provider without the pin's hash refuses SCAN_BLOCK_NOT_CANONICAL", async () => {
    const nodes = [node({ head: HEAD + 1n, forkFrom: HEAD }), node()];
    const q = await scanQuorum(rpcOver(nodes));
    const [forked, honest] = q.scanProviders;
    await assert.rejects(q.confirmPin(forked), (e) => e.code === "SCAN_BLOCK_NOT_CANONICAL");
    assert.equal(await q.confirmPin(honest), true);
    assert.deepEqual(nodes.map((n) => n.ethCalls), [1, 1]);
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
    const rpc = rpcOver(nodes);
    const q = quorumOf(await scanQuorum(rpc));
    nodes[1].down = true; // (down after the scan opened: its logs and its pin confirmation fail)
    const file = tmpFile();
    const r1 = (await run(file, rpc, { quorum: q })).markets[MKT];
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
    const quorum = { providers: [rpc.providers[0], { ...rpc.providers[0] }], callMany: async () => [], confirmPin: async () => true, head: HEAD };
    const r = (await run(file, rpc, { quorum })).markets[MKT];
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
    const r = (await run(file, rpc, { pruneZeroBorrowShares: true, quorum: { ...quorumOf(await scanQuorum(rpc)), callMany } })).markets[MKT];
    assert.equal(asked, 3);
    assert.equal(r.pruned, 0);
    assert.equal(r.sharesUpdated, 3);
    assert.deepEqual(stored(file), [OLD, VICTIM, TIP]);
    // the real pinned batch: one provider's zero against another's 7 shares is a mismatch, so nothing is pruned
    const mixed = [node({ zeroShares: true }), node()];
    const file2 = tmpFile();
    const r2 = (await run(file2, rpcOver(mixed), { pruneZeroBorrowShares: true })).markets[MKT];
    assert.equal(r2.pruned, 0);
    assert.match(r2.pruneError, /SCAN_STATE_MISMATCH/);
    assert.deepEqual(stored(file2), [OLD, VICTIM, TIP]);
  });

  it("r2 (finding 2): a quorum without its pinned batch reader (or pin witness, or pin) is refused before any read: never a one-provider prune", async () => {
    const nodes = [node({ zeroShares: true }), node({ zeroShares: true })];
    const rpc = rpcOver(nodes);
    const file = tmpFile();
    await run(file, rpc);
    assert.deepEqual(stored(file), [OLD, VICTIM, TIP]);
    const full = quorumOf(await scanQuorum(rpc));
    const before = nodes.map((n) => n.getLogs + n.ethCalls);
    for (const quorum of [{ ...full, callMany: undefined }, { ...full, confirmPin: undefined }, { ...full, head: undefined }]) {
      await assert.rejects(run(file, rpc, { pruneZeroBorrowShares: true, quorum }), (e) => e.code === "INVALID_INPUT");
    }
    await assert.rejects(run(file, rpc, { quorum: full, headBlock: HEAD + 1n }), (e) => e.code === "INVALID_INPUT" && /past the quorum's pin/.test(e.message));
    assert.deepEqual(nodes.map((n) => n.getLogs + n.ethCalls), before, "nothing was read");
    assert.deepEqual(stored(file), [OLD, VICTIM, TIP], "both borrowers kept");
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
    const q = await scanQuorum(rpcOver(nodes));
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
    const q = await scanQuorum(rpc);
    const a = await W.advanceMorphoBorrowerIndex({ cfg, rpc, headNumber: HEAD, marketIds: [MKT], scanQuorum: q });
    assert.equal(a.report.markets[MKT].status, "DISCOVERY_BEHIND");
    assert.equal(a.report.status, "DEGRADED");
    assert.deepEqual(a.byMarket.get(MKT), []);
    nodes[0].lie = null;
    const b = await W.advanceMorphoBorrowerIndex({ cfg, rpc, headNumber: HEAD, marketIds: [MKT], scanQuorum: q });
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
