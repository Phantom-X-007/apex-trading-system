// W67 — durable incremental Morpho Blue borrower indexer, exact-BigInt flash-loan liquidation sizer, SPEED-8 native kernel.
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { after, describe, it } from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";

import * as S from "../../rpc_and_safety.mjs";
import * as I from "../../morpho_borrower_indexer.mjs";
import * as Z from "../../flashloan_optimal_sizer.mjs";
import * as K from "../../native_pga_kernel.mjs";
import * as W from "../../morpho_preliq_watcher.mjs";

const BOT_DIR = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
const WAD = 10n ** 18n;
const MORPHO = `0x${"bb".repeat(20)}`;
const MORPHO_MIXED = `0x${"BB".repeat(20)}`;
const MKT_A = `0x${"a1".repeat(32)}`;
const MKT_B = `0x${"b2".repeat(32)}`;
const addr = (i) => `0x${i.toString(16).padStart(40, "0")}`;
const word = (a) => `0x${"0".repeat(24)}${a.slice(2)}`;
const q = (n) => `0x${n.toString(16)}`;

const tmpDirs = [];
function tmpFile(name = "morpho_borrower_index.json") {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w67-idx-"));
  tmpDirs.push(dir);
  return path.join(dir, name);
}
after(async () => {
  for (const d of tmpDirs) fs.rmSync(d, { recursive: true, force: true });
  await K.loadNativePgaKernel({ env: { HIDDEN_EDGES_LIVE_ARMED: "0" }, force: true });
});

/** Answers Multicall3 aggregate3(position(...)) batches from a borrower -> shares map ("revert" fails that call). */
function multicallReply(data, positions) {
  const [calls] = S.abiDecode([{ array: { tuple: ["address", "bool", "bytes"] } }], `0x${data.slice(10)}`);
  const rows = calls.map(([, , cd]) => {
    const [, who] = S.abiDecode(["bytes32", "address"], `0x${cd.slice(10)}`);
    const p = positions.get(who);
    if (p === "throw") throw new S.RpcTransportError("position batch failed", { network: true });
    if (p === "revert") return [false, "0x"];
    return [true, S.abiEncode(["uint256", "uint128", "uint128"], [0n, p ?? 0n, 0n])];
  });
  return S.abiEncode([{ array: { tuple: ["bool", "bytes"] } }], [rows]);
}

/** In-memory chain: events [{ marketId, borrower, block }]; optional provider range limit and failure injection. */
function mockChain({ chainId = 1n, head, events = [], rangeLimit = null, failOn = null, positions = new Map(), limitCode = -32602 }) {
  const chain = {
    head,
    events,
    rangeLimit,
    failOn,
    calls: [],
    async call(method, params) {
      chain.calls.push({ method, params });
      if (method === "eth_chainId") return q(chainId);
      if (method === "eth_blockNumber") return q(chain.head);
      if (method === "eth_getLogs") {
        const f = params[0];
        const from = BigInt(f.fromBlock);
        const to = BigInt(f.toBlock);
        if (chain.rangeLimit !== null && to - from + 1n > chain.rangeLimit) {
          throw new S.RpcAnswerError(limitCode === -32005 ? "limit exceeded" : "block range is too wide", limitCode);
        }
        if (chain.failOn && chain.failOn(from, to)) throw new S.RpcTransportError("socket hang up", { network: true });
        return chain.events
          .filter((e) => e.marketId === f.topics[1] && e.block >= from && e.block <= to)
          .map((e) => ({ address: MORPHO_MIXED, topics: [f.topics[0], e.marketId, word(e.borrower), word(addr(999))], blockNumber: q(e.block), data: "0x" }));
      }
      if (method === "eth_call") return multicallReply(params[0].data, positions);
      throw new Error(`unexpected ${method}`);
    },
  };
  return chain;
}

const logRanges = (chain, marketId) =>
  chain.calls.filter((c) => c.method === "eth_getLogs" && c.params[0].topics[1] === marketId).map((c) => [BigInt(c.params[0].fromBlock), BigInt(c.params[0].toBlock)]);

const baseRun = (file, rpc, extra = {}) => ({ rpc, file, chainId: 1, morpho: MORPHO, ...extra });

// =================================================================================================================
describe("W67 Morpho Blue borrower indexer", () => {
  it("shares the watcher's Borrow event signature and exposes no broadcast path", () => {
    assert.equal(I.BORROW_EVENT_SIG, W.BORROW_EVENT_SIG);
    assert.equal(I.BORROW_TOPIC0, S.eventTopic(W.BORROW_EVENT_SIG));
    assert.equal(I.LIVE_BROADCAST_CAPABLE, false);
    assert.equal(I.MAX_CHUNK_BLOCKS, 10_000n);
    assert.equal(I.MIN_CHUNK_BLOCKS, 500n);
    assert.equal(I.DEFAULT_REORG_LOOKBACK_BLOCKS, 12n);
    const src = fs.readFileSync(path.join(BOT_DIR, "morpho_borrower_indexer.mjs"), "utf8");
    const imports = [...src.matchAll(/^import[^;]*?from\s+"([^"]+)"/gm)].map((m) => m[1]);
    assert.deepEqual(imports.filter((s) => !s.startsWith("node:")), ["./rpc_and_safety.mjs"]);
  });

  it("refuses every non-read-only method before the wrapped client sees it", async () => {
    const inner = mockChain({ head: 100n });
    const ro = I.readOnlyRpc(inner);
    for (const m of ["eth_sendRawTransaction", "eth_sendTransaction", "eth_sign", "personal_sign", "eth_signTypedData_v4"]) {
      assert.throws(() => ro.call(m, ["0x00"]), (e) => e.code === "RPC_METHOD_FORBIDDEN");
    }
    assert.equal(inner.calls.length, 0);
    assert.equal(await ro.call("eth_blockNumber", []), "0x64");
    assert.deepEqual(ro.calls, { eth_blockNumber: 1 });
  });

  it("backfills startBlock..head in <= 10 000-block chunks, saves after each, and resumes with the reorg lookback", async () => {
    const s = 18_000_000n;
    const head = s + 24_999n;
    const chain = mockChain({
      head,
      events: [
        { marketId: MKT_A, borrower: addr(1), block: s + 5n },
        { marketId: MKT_A, borrower: addr(2), block: s + 15_000n },
        { marketId: MKT_A, borrower: addr(1), block: s + 20_000n },
        { marketId: MKT_A, borrower: addr(3), block: s + 24_995n },
        { marketId: MKT_B, borrower: addr(4), block: s + 100n },
      ],
    });
    const file = tmpFile();
    const res = await I.runBorrowerIndexer(baseRun(file, chain, { markets: [{ marketId: MKT_A, startBlock: s }, { marketId: MKT_B, startBlock: s }] }));
    const a = res.markets[MKT_A];
    assert.equal(a.status, "OK");
    assert.equal(a.chunks, 3);
    assert.equal(a.complete, true);
    assert.equal(a.lastIndexedBlock, head);
    assert.equal(a.logs, 4);
    assert.equal(a.newBorrowers, 3);
    const ranges = logRanges(chain, MKT_A);
    assert.deepEqual(ranges, [[s, s + 9_999n], [s + 10_000n, s + 19_999n], [s + 20_000n, head]]);
    for (const [f, t] of ranges) assert.ok(t - f + 1n <= 10_000n);
    assert.equal(res.markets[MKT_B].borrowers, 1);
    assert.equal(res.readOnly, true);
    assert.equal(res.liveBroadcastCapable, false);
    for (const m of Object.keys(res.rpcCalls)) assert.ok(S.READ_ONLY_METHODS.has(m), m);

    const raw = JSON.parse(fs.readFileSync(file, "utf8"));
    assert.equal(raw.schema, "apex.morpho_borrower_index.v1");
    assert.equal(raw.chainId, 1);
    assert.equal(raw.morpho, MORPHO);
    assert.equal(raw.markets[MKT_A].lastIndexedBlock, head.toString());
    assert.deepEqual(raw.markets[MKT_A].borrowers.map((b) => b.address), [addr(1), addr(2), addr(3)]);
    assert.deepEqual(raw.markets[MKT_A].borrowers[0], { address: addr(1), firstSeenBlock: (s + 5n).toString(), lastSeenBlock: (s + 20_000n).toString(), borrowShares: null });
    const loaded = I.loadBorrowerIndex(file, { chainId: 1, morpho: MORPHO });
    assert.deepEqual(I.borrowersForMarket(loaded, MKT_A), [addr(1), addr(2), addr(3)]);
    assert.equal(I.serializeIndex(loaded), fs.readFileSync(file, "utf8"), "equal state serializes to equal bytes");
    assert.deepEqual(fs.readdirSync(path.dirname(file)), ["morpho_borrower_index.json"], "no temp file left behind");
    if (process.platform !== "win32") assert.equal(fs.statSync(file).mode & 0o777, 0o600);

    chain.head = head + 100n;
    chain.calls.length = 0;
    const res2 = await I.runBorrowerIndexer(baseRun(file, chain, { markets: [{ marketId: MKT_A, startBlock: s }] }));
    assert.deepEqual(logRanges(chain, MKT_A), [[head + 1n - 12n, head + 100n]]);
    assert.equal(res2.markets[MKT_A].orphansDropped, 0);
    assert.equal(res2.markets[MKT_A].newBorrowers, 0);
    assert.equal(res2.markets[MKT_A].lastIndexedBlock, head + 100n);
  });

  it("halves the chunk on range-limit answers down to 500 blocks and fails closed at that floor", async () => {
    const s = 1_000_000n;
    const chain = mockChain({ head: s + 7_499n, rangeLimit: 2_000n, events: [{ marketId: MKT_A, borrower: addr(7), block: s + 7_000n }] });
    const file = tmpFile();
    const res = await I.runBorrowerIndexer(baseRun(file, chain, { markets: [{ marketId: MKT_A, startBlock: s }] }));
    const a = res.markets[MKT_A];
    assert.equal(a.status, "OK");
    assert.equal(a.rangeHalvings, 2); // the requested 7 500-block span -> 3 750 -> 1 875
    assert.equal(a.chunkBlocks, 1_875n);
    assert.equal(a.complete, true);
    assert.equal(a.borrowers, 1);
    const spans = logRanges(chain, MKT_A).map(([f, t]) => t - f + 1n);
    assert.deepEqual(spans, [7_500n, 3_750n, 1_875n, 1_875n, 1_875n, 1_875n]);
    const ok = logRanges(chain, MKT_A).filter(([f, t]) => t - f + 1n <= 2_000n);
    assert.equal(ok.length, 4);
    assert.equal(ok[0][0], s);
    assert.equal(ok.at(-1)[1], s + 7_499n);

    const tight = mockChain({ head: s + 7_499n, rangeLimit: 100n });
    const file2 = tmpFile();
    const res2 = await I.runBorrowerIndexer(baseRun(file2, tight, { markets: [{ marketId: MKT_A, startBlock: s }] }));
    assert.equal(res2.markets[MKT_A].status, "RANGE_LIMIT_AT_FLOOR");
    assert.equal(res2.markets[MKT_A].chunkBlocks, 500n);
    assert.equal(res2.markets[MKT_A].lastIndexedBlock, null);
    assert.equal(fs.existsSync(file2), false, "nothing completed, nothing written");
  });

  it("review P1-1: halves the requested span, so a small poll under -32005 is one call and no span repeats", async () => {
    const H = 30_000_000n;
    const s = H - 2_000n;
    const chain = mockChain({ head: H, events: [{ marketId: MKT_A, borrower: addr(1), block: H - 100n }] });
    const file = tmpFile();
    await I.runBorrowerIndexer(baseRun(file, chain, { markets: [{ marketId: MKT_A, startBlock: s }] }));
    // steady-state poll: the 12-block re-read window answers -32005 (a rate limit can look exactly like this)
    const poll = mockChain({ head: H, rangeLimit: 0n, limitCode: -32005 });
    const res = await I.runBorrowerIndexer(baseRun(file, poll, { markets: [{ marketId: MKT_A, startBlock: s }] }));
    assert.equal(logRanges(poll, MKT_A).length, 1, "one eth_getLogs, never 6 identical retries");
    assert.deepEqual(logRanges(poll, MKT_A)[0], [H - 11n, H]);
    assert.equal(res.markets[MKT_A].rangeHalvings, 0);
    assert.equal(res.markets[MKT_A].status, "RANGE_LIMIT_AT_FLOOR");
    assert.equal(res.markets[MKT_A].lastIndexedBlock, H, "cursor unchanged");

    const s2 = 40_000_000n;
    const tight = mockChain({ head: s2 + 1_499n, rangeLimit: 400n, limitCode: -32005 });
    const r2 = await I.runBorrowerIndexer(baseRun(tmpFile(), tight, { markets: [{ marketId: MKT_A, startBlock: s2 }] }));
    assert.deepEqual(logRanges(tight, MKT_A).map(([f, t]) => t - f + 1n), [1_500n, 750n, 500n]);
    assert.equal(r2.markets[MKT_A].rangeHalvings, 2);
    assert.equal(r2.markets[MKT_A].status, "RANGE_LIMIT_AT_FLOOR");

    const roomy = mockChain({ head: s2 + 1_499n, rangeLimit: 800n, limitCode: -32005 });
    const r3 = await I.runBorrowerIndexer(baseRun(tmpFile(), roomy, { markets: [{ marketId: MKT_A, startBlock: s2 }] }));
    const ranges = logRanges(roomy, MKT_A);
    assert.deepEqual(ranges, [[s2, s2 + 1_499n], [s2, s2 + 749n], [s2 + 750n, s2 + 1_499n]]);
    assert.equal(new Set(ranges.map(([f, t]) => `${f}-${t}`)).size, ranges.length, "no identical span is ever re-sent");
    assert.equal(r3.markets[MKT_A].complete, true);
  });

  it("classifies range-limit answers apart from outages", () => {
    assert.equal(I.isRangeLimitError(new S.RpcAnswerError("project ID request rate exceeded", -32005)), true);
    assert.equal(I.isRangeLimitError(new S.RpcAnswerError("query returned more than 10000 results", -32005)), true);
    assert.equal(I.isRangeLimitError(new S.RpcAnswerError("Log response size exceeded. You can make eth_getLogs requests with up to a 2K block range", -32602)), true);
    assert.equal(I.isRangeLimitError(new S.RpcAnswerError("exceed maximum block range: 5000", -32000)), true);
    assert.equal(I.isRangeLimitError(new S.RpcAnswerError("execution reverted", 3)), false);
    assert.equal(I.isRangeLimitError(new S.RpcTransportError("socket hang up", { network: true })), false);
    assert.equal(I.isRangeLimitError(new S.RpcTransportError("RPC HTTP 413 from https://rpc.example", { network: false })), true);
    assert.equal(I.isRangeLimitError(new S.SafetyError("RPC_ALL_ENDPOINTS_FAILED", "1 endpoint(s) failed: RPC HTTP 413 from https://rpc.example")), true);
    assert.equal(I.isRangeLimitError(new S.SafetyError("RPC_ALL_ENDPOINTS_FAILED", "1 endpoint(s) failed: RPC HTTP 503")), false);
    assert.equal(I.isRangeLimitError(null), false);
  });

  it("re-reads the reorg window: an orphaned-only borrower is dropped, an older sighting is kept", async () => {
    const H = 20_000_000n;
    const s = H - 9_000n;
    const chain = mockChain({
      head: H,
      events: [
        { marketId: MKT_A, borrower: addr(0xa), block: H - 3n }, // only sighting, will be orphaned
        { marketId: MKT_A, borrower: addr(0xb), block: H - 500n },
        { marketId: MKT_A, borrower: addr(0xb), block: H - 2n }, // latest sighting, will be orphaned
        { marketId: MKT_A, borrower: addr(0xc), block: H - 5_000n },
      ],
    });
    const file = tmpFile();
    await I.runBorrowerIndexer(baseRun(file, chain, { markets: [{ marketId: MKT_A, startBlock: s }] }));
    chain.events = [
      { marketId: MKT_A, borrower: addr(0xb), block: H - 500n },
      { marketId: MKT_A, borrower: addr(0xc), block: H - 5_000n },
      { marketId: MKT_A, borrower: addr(0xd), block: H - 2n }, // the reorged-in block holds a different borrower
    ];
    chain.head = H + 10n;
    chain.calls.length = 0;
    const res = await I.runBorrowerIndexer(baseRun(file, chain, { markets: [{ marketId: MKT_A, startBlock: s }] }));
    const a = res.markets[MKT_A];
    assert.deepEqual(logRanges(chain, MKT_A), [[H - 11n, H + 10n]]);
    assert.equal(a.orphansDropped, 1);
    assert.equal(a.newBorrowers, 1);
    const idx = I.loadBorrowerIndex(file, { chainId: 1, morpho: MORPHO });
    const m = idx.markets.get(MKT_A);
    assert.deepEqual([...m.borrowers.keys()].sort(), [addr(0xb), addr(0xc), addr(0xd)]);
    assert.deepEqual(m.borrowers.get(addr(0xb)), { firstSeenBlock: H - 500n, lastSeenBlock: H - 500n, borrowShares: null });
    assert.deepEqual(m.borrowers.get(addr(0xd)), { firstSeenBlock: H - 2n, lastSeenBlock: H - 2n, borrowShares: null });
  });

  it("a transport failure keeps the last completed chunk durable and the next run resumes there", async () => {
    const s = 5_000_000n;
    let failing = true;
    const chain = mockChain({
      head: s + 24_999n,
      events: [{ marketId: MKT_A, borrower: addr(1), block: s + 1n }, { marketId: MKT_A, borrower: addr(2), block: s + 22_000n }],
      failOn: (from) => failing && from === s + 20_000n,
    });
    const file = tmpFile();
    const res = await I.runBorrowerIndexer(baseRun(file, chain, { markets: [{ marketId: MKT_A, startBlock: s }] }));
    assert.equal(res.markets[MKT_A].status, "RPC_ERROR");
    assert.equal(res.markets[MKT_A].chunks, 2);
    assert.equal(res.markets[MKT_A].lastIndexedBlock, s + 19_999n);
    assert.equal(I.loadBorrowerIndex(file, { chainId: 1, morpho: MORPHO }).markets.get(MKT_A).lastIndexedBlock, s + 19_999n);
    assert.deepEqual(fs.readdirSync(path.dirname(file)), ["morpho_borrower_index.json"]);

    failing = false;
    chain.calls.length = 0;
    const res2 = await I.runBorrowerIndexer(baseRun(file, chain, { markets: [{ marketId: MKT_A, startBlock: s }] }));
    assert.equal(logRanges(chain, MKT_A)[0][0], s + 19_999n + 1n - 12n);
    assert.equal(res2.markets[MKT_A].complete, true);
    assert.deepEqual(I.borrowersForMarket(res2.index, MKT_A), [addr(1), addr(2)]);
  });

  it("fails closed on malformed logs with nothing applied, and skips removed logs", async () => {
    const s = 100_000n;
    const good = { address: MORPHO, topics: [I.BORROW_TOPIC0, MKT_A, word(addr(1)), word(addr(2))], blockNumber: q(s + 1n), data: "0x" };
    const variants = [
      { ...good, topics: [I.BORROW_TOPIC0, MKT_A, `0x${"ff".repeat(12)}${addr(1).slice(2)}`, word(addr(2))] },
      { ...good, address: addr(0xdead) },
      { ...good, blockNumber: q(s + 50_000n) },
      { ...good, topics: [S.eventTopic("Repay(bytes32,address,address,uint256,uint256)"), MKT_A, word(addr(1)), word(addr(2))] },
      { ...good, topics: [I.BORROW_TOPIC0, MKT_B, word(addr(1)), word(addr(2))] },
      { ...good, blockNumber: "0x0001" },
    ];
    for (const bad of variants) {
      const file = tmpFile();
      const rpc = { call: async (m) => (m === "eth_chainId" ? "0x1" : m === "eth_blockNumber" ? q(s + 10n) : [good, bad]) };
      const res = await I.runBorrowerIndexer(baseRun(file, rpc, { markets: [{ marketId: MKT_A, startBlock: s }] }));
      assert.equal(res.markets[MKT_A].status, "RPC_MALFORMED");
      assert.equal(res.markets[MKT_A].lastIndexedBlock, null);
      assert.equal(res.markets[MKT_A].borrowers, 0);
      assert.equal(fs.existsSync(file), false);
    }
    const file = tmpFile();
    const rpc = { call: async (m) => (m === "eth_chainId" ? "0x1" : m === "eth_blockNumber" ? q(s + 10n) : [{ ...good, removed: true }]) };
    const res = await I.runBorrowerIndexer(baseRun(file, rpc, { markets: [{ marketId: MKT_A, startBlock: s }] }));
    assert.equal(res.markets[MKT_A].status, "OK");
    assert.equal(res.markets[MKT_A].borrowers, 0);
  });

  it("caps borrowers per market deterministically: most recent first, address ascending on ties", async () => {
    const s = 7_000_000n;
    const ev = (i, b) => ({ marketId: MKT_A, borrower: addr(i), block: s + b });
    const chain = mockChain({ head: s + 10n, events: [ev(1, 1n), ev(2, 2n), ev(4, 3n), ev(3, 3n), ev(5, 4n)] });
    const file = tmpFile();
    const res = await I.runBorrowerIndexer(baseRun(file, chain, { markets: [{ marketId: MKT_A, startBlock: s }], maxBorrowersPerMarket: 3 }));
    assert.equal(res.markets[MKT_A].evicted, 2);
    assert.deepEqual(I.borrowersForMarket(res.index, MKT_A), [addr(3), addr(4), addr(5)]);
  });

  it("prunes zero-borrow-share accounts at the head block and keeps unreadable ones", async () => {
    const s = 9_000_000n;
    const positions = new Map([[addr(1), 5n], [addr(2), 0n], [addr(3), "revert"]]);
    const chain = mockChain({
      head: s + 20n,
      positions,
      events: [1, 2, 3].map((i) => ({ marketId: MKT_A, borrower: addr(i), block: s + BigInt(i) })),
    });
    const file = tmpFile();
    const res = await I.runBorrowerIndexer(baseRun(file, chain, { markets: [{ marketId: MKT_A, startBlock: s }], pruneZeroBorrowShares: true }));
    const a = res.markets[MKT_A];
    assert.equal(a.pruned, 1);
    assert.equal(a.sharesUpdated, 1);
    assert.equal(a.pruneUnreadable, 1);
    assert.equal(a.pruneError, null);
    const calls = chain.calls.filter((c) => c.method === "eth_call");
    assert.equal(calls.length, 1);
    assert.equal(calls[0].params[1], q(s + 20n), "positions are read pinned to the head block");
    const raw = JSON.parse(fs.readFileSync(file, "utf8"));
    assert.deepEqual(raw.markets[MKT_A].borrowers.map((b) => [b.address, b.borrowShares]), [[addr(1), "5"], [addr(3), null]]);

    const down = mockChain({ head: s + 20n, events: chain.events });
    down.call = async (m, p) => (m === "eth_call" ? Promise.reject(new S.RpcTransportError("down", { network: true })) : mockChain({ head: s + 20n, events: chain.events }).call(m, p));
    const res2 = await I.runBorrowerIndexer(baseRun(tmpFile(), down, { markets: [{ marketId: MKT_A, startBlock: s }], pruneZeroBorrowShares: true }));
    assert.equal(res2.markets[MKT_A].pruned, 0);
    assert.match(res2.markets[MKT_A].pruneError, /down/);
    assert.equal(res2.markets[MKT_A].borrowers, 3);
  });

  it("review P1-2a: a failed later position batch applies nothing, in memory or on disk", async () => {
    const s = 9_500_000n;
    // batch size 1: batch 1 reads addr(1) = 0 shares (would be pruned), batch 2 (addr(2)) fails
    const positions = new Map([[addr(1), 0n], [addr(2), "throw"], [addr(9), 7n]]);
    const chain = mockChain({
      head: s + 20n,
      positions,
      events: [
        { marketId: MKT_A, borrower: addr(1), block: s + 1n },
        { marketId: MKT_A, borrower: addr(2), block: s + 2n },
        { marketId: MKT_B, borrower: addr(9), block: s + 3n },
      ],
    });
    const file = tmpFile();
    // market B is indexed after A, so its saves would carry any half-applied prune of A to disk
    const res = await I.runBorrowerIndexer(baseRun(file, chain, {
      markets: [{ marketId: MKT_A, startBlock: s }, { marketId: MKT_B, startBlock: s }], pruneZeroBorrowShares: true, positionBatchSize: 1,
    }));
    const a = res.markets[MKT_A];
    assert.match(a.pruneError, /position batch failed/);
    assert.equal(a.pruned, 0);
    assert.equal(a.sharesUpdated, 0);
    assert.equal(a.borrowers, 2);
    assert.deepEqual(I.borrowersForMarket(res.index, MKT_A), [addr(1), addr(2)]);
    const raw = JSON.parse(fs.readFileSync(file, "utf8"));
    assert.deepEqual(raw.markets[MKT_A].borrowers.map((b) => [b.address, b.borrowShares]), [[addr(1), null], [addr(2), null]]);
    assert.deepEqual(raw.markets[MKT_B].borrowers.map((b) => [b.address, b.borrowShares]), [[addr(9), "7"]]);
  });

  it("review P1-2b: share updates with nothing pruned are still saved", async () => {
    const s = 9_600_000n;
    const positions = new Map([[addr(1), 5n], [addr(2), 11n]]);
    const chain = mockChain({ head: s + 20n, positions, events: [1, 2].map((i) => ({ marketId: MKT_A, borrower: addr(i), block: s + BigInt(i) })) });
    const file = tmpFile();
    const res = await I.runBorrowerIndexer(baseRun(file, chain, { markets: [{ marketId: MKT_A, startBlock: s }], pruneZeroBorrowShares: true }));
    assert.equal(res.markets[MKT_A].pruned, 0);
    assert.equal(res.markets[MKT_A].sharesUpdated, 2);
    const raw = JSON.parse(fs.readFileSync(file, "utf8"));
    assert.deepEqual(raw.markets[MKT_A].borrowers.map((b) => [b.address, b.borrowShares]), [[addr(1), "5"], [addr(2), "11"]]);
    positions.set(addr(2), 12n);
    const again = await I.runBorrowerIndexer(baseRun(file, chain, { markets: [{ marketId: MKT_A, startBlock: s }], pruneZeroBorrowShares: true }));
    assert.equal(again.markets[MKT_A].sharesUpdated, 1);
    assert.equal(JSON.parse(fs.readFileSync(file, "utf8")).markets[MKT_A].borrowers[1].borrowShares, "12");
  });

  it("review P2-1: a changed startBlock whose first chunk fails keeps the persisted borrowers", async () => {
    const s = 6_000_000n;
    let failing = false;
    const chain = mockChain({
      head: s + 50n,
      failOn: () => failing,
      events: [
        { marketId: MKT_A, borrower: addr(1), block: s + 1n },
        { marketId: MKT_A, borrower: addr(2), block: s + 9n },
        { marketId: MKT_B, borrower: addr(7), block: s + 2n },
      ],
    });
    const file = tmpFile();
    await I.runBorrowerIndexer(baseRun(file, chain, { markets: [{ marketId: MKT_A, startBlock: s }] }));
    const before = fs.readFileSync(file, "utf8");

    failing = true;
    const failed = await I.runBorrowerIndexer(baseRun(file, chain, { markets: [{ marketId: MKT_A, startBlock: s + 5n }] }));
    assert.equal(failed.markets[MKT_A].status, "RPC_ERROR");
    assert.equal(failed.markets[MKT_A].startBlockChanged, true);
    assert.equal(failed.markets[MKT_A].chunks, 0);
    assert.equal(failed.markets[MKT_A].complete, false);
    assert.equal(failed.markets[MKT_A].borrowers, 2);
    assert.deepEqual(I.borrowersForMarket(failed.index, MKT_A), [addr(1), addr(2)]);
    assert.equal(fs.readFileSync(file, "utf8"), before, "the stored market is untouched");

    // a new start past the head, with another market saving the whole index afterwards
    failing = false;
    const ahead = await I.runBorrowerIndexer(baseRun(file, chain, { markets: [{ marketId: MKT_A, startBlock: s + 1_000n }, { marketId: MKT_B, startBlock: s }] }));
    assert.equal(ahead.markets[MKT_A].status, "HEAD_BEFORE_START");
    const raw = JSON.parse(fs.readFileSync(file, "utf8"));
    assert.equal(raw.markets[MKT_A].startBlock, s.toString());
    assert.deepEqual(raw.markets[MKT_A].borrowers.map((b) => b.address), [addr(1), addr(2)]);
    assert.deepEqual(raw.markets[MKT_B].borrowers.map((b) => b.address), [addr(7)]);

    // once a chunk completes, the rebuild replaces the stored market
    const moved = await I.runBorrowerIndexer(baseRun(file, chain, { markets: [{ marketId: MKT_A, startBlock: s + 5n }] }));
    assert.equal(moved.markets[MKT_A].status, "OK");
    assert.deepEqual(I.borrowersForMarket(moved.index, MKT_A), [addr(2)]);
    assert.equal(JSON.parse(fs.readFileSync(file, "utf8")).markets[MKT_A].startBlock, (s + 5n).toString());
  });

  it("refuses symlinked, corrupt and foreign index files and leaves them untouched", async () => {
    const s = 3_000_000n;
    const corrupt = tmpFile();
    fs.writeFileSync(corrupt, "{not json");
    await assert.rejects(
      I.runBorrowerIndexer(baseRun(corrupt, mockChain({ head: s + 5n }), { markets: [{ marketId: MKT_A, startBlock: s }] })),
      (e) => e.code === "INDEX_CORRUPT",
    );
    assert.equal(fs.readFileSync(corrupt, "utf8"), "{not json");

    const file = tmpFile();
    await I.runBorrowerIndexer(baseRun(file, mockChain({ head: s + 5n }), { markets: [{ marketId: MKT_A, startBlock: s }] }));
    assert.throws(() => I.loadBorrowerIndex(file, { chainId: 999, morpho: MORPHO }), (e) => e.code === "INDEX_CHAIN_MISMATCH");
    assert.throws(() => I.loadBorrowerIndex(file, { chainId: 1, morpho: addr(5) }), (e) => e.code === "INDEX_MORPHO_MISMATCH");
    const before = fs.readFileSync(file, "utf8");
    const tampered = JSON.parse(before);
    tampered.markets[MKT_A].borrowers = [{ address: addr(1), firstSeenBlock: "9", lastSeenBlock: "1", borrowShares: null }];
    fs.writeFileSync(file, JSON.stringify(tampered));
    assert.throws(() => I.loadBorrowerIndex(file, { chainId: 1, morpho: MORPHO }), (e) => e.code === "INDEX_CORRUPT");

    const target = tmpFile("real.json");
    fs.writeFileSync(target, before);
    const link = path.join(path.dirname(target), "link.json");
    let linked = false;
    try {
      fs.symlinkSync(target, link);
      linked = true;
    } catch {
      linked = false; // Windows without symlink privilege: covered on the Linux Fast Gate
    }
    if (linked) {
      assert.throws(() => I.loadBorrowerIndex(link, { chainId: 1, morpho: MORPHO }), (e) => e.code === "INDEX_SYMLINK_REFUSED");
      assert.throws(() => I.saveBorrowerIndex(link, I.emptyIndex({ chainId: 1, morpho: MORPHO })), (e) => e.code === "INDEX_SYMLINK_REFUSED");
      assert.equal(fs.readFileSync(target, "utf8"), before);
      assert.equal(fs.lstatSync(link).isSymbolicLink(), true);
    }
  });

  it("refuses a wrong-chain RPC, reports a lagging head, rebuilds on a new startBlock and validates its config", async () => {
    const s = 4_000_000n;
    const file = tmpFile();
    await assert.rejects(
      I.runBorrowerIndexer(baseRun(file, mockChain({ chainId: 2n, head: s + 5n }), { markets: [{ marketId: MKT_A, startBlock: s }] })),
      (e) => e.code === "RPC_WRONG_CHAIN",
    );
    assert.equal(fs.existsSync(file), false);

    const chain = mockChain({ head: s + 50n, events: [{ marketId: MKT_A, borrower: addr(1), block: s + 1n }, { marketId: MKT_A, borrower: addr(2), block: s + 9n }] });
    await I.runBorrowerIndexer(baseRun(file, chain, { markets: [{ marketId: MKT_A, startBlock: s }] }));
    const lag = await I.runBorrowerIndexer(baseRun(file, chain, { markets: [{ marketId: MKT_A, startBlock: s }], headBlock: s + 10n }));
    assert.equal(lag.markets[MKT_A].status, "HEAD_BEHIND_INDEX");
    assert.equal(lag.markets[MKT_A].lastIndexedBlock, s + 50n);

    const moved = await I.runBorrowerIndexer(baseRun(file, chain, { markets: [{ marketId: MKT_A, startBlock: s + 5n }] }));
    assert.equal(moved.markets[MKT_A].startBlockChanged, true);
    assert.deepEqual(I.borrowersForMarket(moved.index, MKT_A), [addr(2)]);

    const bad = [
      { reorgLookbackBlocks: 600n },
      { maxChunkBlocks: 10_001n },
      { minChunkBlocks: 0n },
      { markets: [] },
      { markets: [{ marketId: MKT_A, startBlock: -1n }] },
      { markets: [{ marketId: MKT_A, startBlock: s }, { marketId: MKT_A, startBlock: s }] },
      { markets: [{ marketId: "0x1234", startBlock: s }] },
    ];
    for (const extra of bad) {
      await assert.rejects(
        I.runBorrowerIndexer({ ...baseRun(tmpFile(), chain, { markets: [{ marketId: MKT_A, startBlock: s }] }), ...extra }),
        (e) => e.code === "INVALID_INPUT",
        JSON.stringify(extra, (_k, v) => (typeof v === "bigint" ? v.toString() : v)),
      );
    }
  });
});

// =================================================================================================================
const USDC_PRICE_NATIVE_WAD = WAD / 3_000n; // 1 USDC = 1/3000 ETH
const WETH_USDC_ORACLE = 3_000n * 10n ** 6n * 10n ** 36n / 10n ** 18n; // Morpho oracle: loan raw per collateral raw, 1e36-scaled

function preliqPlan(overrides = {}) {
  return {
    kind: "morpho_preliq",
    seize: { model: "oracle_lif", incentiveFactorWad: 1_050_000_000_000_000_000n, collateralPrice: WETH_USDC_ORACLE },
    amm: { model: "cpmm", reserveIn: 10n * WAD, reserveOut: 30_000n * 10n ** 6n, feeBps: 30n }, // thin: 10 WETH / 30k USDC
    flashSources: [{ name: "morpho_blue" }],
    maxRepayAssets: 20_000n * 10n ** 6n,
    collateralAssets: 100n * WAD,
    loanToken: { decimals: 6, priceNativeWad: USDC_PRICE_NATIVE_WAD },
    gasUnits: 600_000n,
    baseFeePerGasWei: 1_000_000_000n,
    bidShareBps: 5_000n,
    maxPriorityCapWei: 5n * 10n ** 16n,
    nativePriceUsdWad: 3_000n * WAD,
    ...overrides,
  };
}

let seed = 0x5eed_2026_1206n;
const rnd = (n) => {
  seed = (seed * 6_364_136_223_846_793_005n + 1_442_695_040_888_963_407n) & ((1n << 64n) - 1n);
  return (seed >> 11n) % n;
};

describe("W67 exact-BigInt flash-loan liquidation sizer", () => {
  it("thin pool: a partial repay nets more than the naive 100 % repay, with exact accounting", () => {
    const r = Z.planFlashloanLiquidation(preliqPlan());
    assert.equal(r.executable, true, r.reason);
    assert.equal(r.flashSource, "morpho_blue");
    assert.equal(r.flashFeeBps, 0n);
    assert.equal(r.bounds.maxSeizableRepayAssets, 20_000n * 10n ** 6n);
    assert.ok(r.optimalRepayAssets < r.bounds.maxSeizableRepayAssets);
    assert.equal(r.naive.repayAssets, 20_000n * 10n ** 6n);
    assert.ok(r.netProfitWei > r.naive.netProfitWei, "optimal must beat the naive full repay on a thin pool");
    assert.equal(r.improvementWei, r.netProfitWei - r.naive.netProfitWei);
    // exact recomputation of every step
    const rep = r.optimalRepayAssets;
    const seized = ((rep * 1_050_000_000_000_000_000n) / WAD) * 10n ** 36n / WETH_USDC_ORACLE;
    const out = (seized * 9_970n * 30_000n * 10n ** 6n) / (10n * WAD * 10_000n + seized * 9_970n);
    assert.equal(r.seizedCollateralAssets, seized);
    assert.equal(r.swapOutAssets, out);
    assert.equal(r.flashFeeAssets, 0n);
    assert.equal(r.grossProfitAssets, out - rep);
    assert.equal(r.grossProfitWei, ((out - rep) * USDC_PRICE_NATIVE_WAD) / 10n ** 6n);
    assert.equal(r.baseGasCostWei, 600_000n * 1_000_000_000n);
    assert.equal(r.netProfitWei, r.grossProfitWei - r.baseGasCostWei);
    // the continuous optimum and the exact rational ternary argmax agree to one unit
    const d = r.search.ternaryArgmaxRepay - r.search.continuousOptimumRepay;
    assert.ok(d >= -1n && d <= 1n, `ternary ${r.search.ternaryArgmaxRepay} vs continuous ${r.search.continuousOptimumRepay}`);
    assert.equal(r.search.method, "rational_ternary");
    assert.ok(r.search.iterations < 200);
    assert.equal(r.liveBroadcastCapable, false);
  });

  it("matches brute force: exact rational argmax, executable net within the rounding-dust bound, never below naive", () => {
    for (let i = 0; i < 40; i++) {
      const rin = 200n + rnd(20_000n);
      const rout = 200n + rnd(60_000n);
      const fee = rnd(100n);
      const inc = WAD + rnd(WAD / 5n);
      const price = 10n ** 36n + rnd(4n * 10n ** 36n);
      const maxRepay = 50n + rnd(2_500n);
      const ff = i % 3 === 0 ? 9n : 0n;
      const r = Z.planFlashloanLiquidation({
        kind: "morpho_blue",
        seize: { model: "oracle_lif", incentiveFactorWad: inc, collateralPrice: price },
        amm: { model: "cpmm", reserveIn: rin, reserveOut: rout, feeBps: fee },
        flashSources: [{ name: "custom_flash", feeBps: ff }],
        maxRepayAssets: maxRepay,
        collateralAssets: 10n ** 30n,
        loanToken: { decimals: 0, priceNativeWad: WAD },
        gasUnits: 100_000n,
        baseFeePerGasWei: 0n,
        maxPriorityCapWei: 10n ** 30n,
      });
      const g = 10_000n - fee;
      const kNum = inc * 10n ** 36n;
      const kDen = WAD * price;
      let bestGross = null;
      let ratBest = null;
      let ratArg = null;
      for (let x = 1n; x <= maxRepay; x++) {
        const sz = ((x * inc) / WAD) * 10n ** 36n / price;
        const o = sz === 0n ? 0n : (sz * g * rout) / (rin * 10_000n + sz * g);
        const gross = o - x - (x * ff + 9_999n) / 10_000n;
        if (bestGross === null || gross > bestGross) bestGross = gross;
        const d1 = 10_000n * rin * kDen + g * x * kNum;
        const rat = { num: g * x * kNum * rout * 10_000n - x * (10_000n + ff) * d1, den: 10_000n * d1 };
        if (ratBest === null || rat.num * ratBest.den > ratBest.num * rat.den) {
          ratBest = rat;
          ratArg = x;
        }
      }
      assert.equal(r.search.ternaryArgmaxRepay, ratArg, `fixture ${i}: rational argmax`);
      const dust = ((10n ** 36n / price + 1n) * g * rout) / (10_000n * rin) + 3n;
      const gap = bestGross * WAD - r.netProfitWei;
      assert.ok(gap >= 0n && gap <= dust * WAD, `fixture ${i}: gap ${gap / WAD} > dust ${dust}`);
      assert.ok(r.netProfitWei >= r.naive.netProfitWei, `fixture ${i}: below naive`);
    }
  });

  it("deep pool: the close-factor cap binds and the optimum is the full repay", () => {
    const r = Z.planFlashloanLiquidation(preliqPlan({ amm: { model: "cpmm", reserveIn: 50_000n * WAD, reserveOut: 150_000_000n * 10n ** 6n, feeBps: 5n } }));
    assert.equal(r.executable, true);
    assert.equal(r.optimalRepayAssets, 20_000n * 10n ** 6n);
    assert.equal(r.improvementWei, 0n);
  });

  it("caps repay by collateral and flash liquidity, and picks the best source", () => {
    const r = Z.planFlashloanLiquidation(preliqPlan({ collateralAssets: WAD, amm: { model: "cpmm", reserveIn: 50_000n * WAD, reserveOut: 150_000_000n * 10n ** 6n, feeBps: 5n } }));
    const seize = (x) => ((x * 1_050_000_000_000_000_000n) / WAD) * 10n ** 36n / WETH_USDC_ORACLE;
    const cap = r.bounds.collateralCapRepayAssets;
    assert.ok(seize(cap) <= WAD && seize(cap + 1n) > WAD);
    assert.equal(r.bounds.maxSeizableRepayAssets, cap);
    assert.equal(r.naive.repayAssets, cap);
    assert.ok(r.netProfitWei >= r.naive.netProfitWei);
    // a deep pool is flat to rounding near the cap: an equal net at a smaller repay wins the tie
    assert.ok(r.optimalRepayAssets <= cap && cap - r.optimalRepayAssets <= Z.PROBE_WINDOW);

    const deep = { model: "cpmm", reserveIn: 50_000n * WAD, reserveOut: 150_000_000n * 10n ** 6n, feeBps: 5n };
    const paid = Z.planFlashloanLiquidation(preliqPlan({ amm: deep, flashSources: [{ name: "aave_v3", feeBps: 5n }, { name: "balancer_v2" }] }));
    assert.equal(paid.flashSource, "balancer_v2");
    const shallow = Z.planFlashloanLiquidation(preliqPlan({ amm: deep, flashSources: [{ name: "morpho_blue", maxAssets: 100n * 10n ** 6n }, { name: "uniswap_v4" }] }));
    assert.equal(shallow.flashSource, "uniswap_v4");
    const only = Z.planFlashloanLiquidation(preliqPlan({ amm: deep, flashSources: [{ name: "morpho_blue", maxAssets: 100n * 10n ** 6n }] }));
    assert.equal(only.optimalRepayAssets, 100n * 10n ** 6n);
    assert.equal(only.bounds.flashLiquidityAssets, 100n * 10n ** 6n);
    assert.throws(() => Z.planFlashloanLiquidation(preliqPlan({ flashSources: [{ name: "aave_v3" }] })), (e) => e.code === "INVALID_INPUT");
    const none = Z.planFlashloanLiquidation(preliqPlan({ minRepayAssets: 200n * 10n ** 6n, flashSources: [{ name: "morpho_blue", maxAssets: 100n * 10n ** 6n }] }));
    assert.equal(none.executable, false);
    assert.equal(none.reason, "NO_FEASIBLE_REPAY");
  });

  it("bids a profit share under an absolute per-transaction cap (no per-gas gwei cap)", () => {
    const big = Z.profitSharePriorityFee({ netProfitWei: WAD, bidShareBps: 5_000n, maxPriorityCapWei: 5n * 10n ** 16n, gasUnits: 600_000n });
    assert.equal(big.priorityFeeWei, 5n * 10n ** 16n);
    assert.equal(big.capped, true);
    assert.equal(big.maxPriorityFeePerGasWei, (5n * 10n ** 16n) / 600_000n);
    assert.ok(big.maxPriorityFeePerGasWei > 2_000_000_000n, "a 2 gwei per-gas cap would lose this auction");
    assert.equal(big.tipPaidWei, big.maxPriorityFeePerGasWei * 600_000n);
    assert.equal(big.netAfterTipWei, WAD - big.tipPaidWei);
    const small = Z.profitSharePriorityFee({ netProfitWei: 10n ** 16n, bidShareBps: 5_000n, maxPriorityCapWei: 5n * 10n ** 16n, gasUnits: 600_000n });
    assert.equal(small.priorityFeeWei, 5n * 10n ** 15n);
    assert.equal(small.capped, false);
    const loss = Z.profitSharePriorityFee({ netProfitWei: -5n, bidShareBps: 5_000n, maxPriorityCapWei: WAD, gasUnits: 21_000n });
    assert.equal(loss.priorityFeeWei, 0n);
    assert.equal(loss.netAfterTipWei, -5n);
    for (let i = 0; i < 300; i++) {
      const n = rnd(10n ** 20n);
      const share = rnd(10_001n);
      const cap = rnd(10n ** 19n);
      const gas = 21_000n + rnd(1_000_000n);
      const a = Z.profitSharePriorityFee({ netProfitWei: n, bidShareBps: share, maxPriorityCapWei: cap, gasUnits: gas });
      const b = Z.profitSharePriorityFee({ netProfitWei: n + 1n, bidShareBps: share, maxPriorityCapWei: cap, gasUnits: gas });
      assert.ok(n + 1n - b.priorityFeeWei >= n - a.priorityFeeWei, "net minus the bid is non-decreasing in net");
      assert.ok(a.tipPaidWei <= a.priorityFeeWei && a.priorityFeeWei - a.tipPaidWei < gas);
    }
    const r = Z.planFlashloanLiquidation(preliqPlan());
    assert.ok(r.netAfterTipWei > 0n);
    assert.equal(r.priorityFeeWei, Z.profitSharePriorityFee({ netProfitWei: r.netProfitWei, bidShareBps: 5_000n, maxPriorityCapWei: 5n * 10n ** 16n, gasUnits: 600_000n }).priorityFeeWei);
    assert.equal(r.netAfterTipWei, r.netProfitWei - r.tipPaidWei);
    assert.equal(r.netAfterTipUsdMicro, (r.netAfterTipWei * 3_000n * WAD) / 10n ** 30n);
  });

  it("fails closed when unprofitable or below the minimum net profit (no bid)", () => {
    const loss = Z.planFlashloanLiquidation(preliqPlan({ baseFeePerGasWei: 10n ** 15n }));
    assert.equal(loss.executable, false);
    assert.equal(loss.reason, "NOT_PROFITABLE");
    assert.equal(loss.priorityFeeWei, 0n);
    assert.equal(loss.tipPaidWei, 0n);
    const low = Z.planFlashloanLiquidation(preliqPlan({ minNetProfitWei: 10n ** 20n }));
    assert.equal(low.executable, false);
    assert.equal(low.reason, "BELOW_MIN_NET_PROFIT");
    assert.equal(low.priorityFeeWei, 0n);
  });

  it("multi-hop quote route: searches integer quotes, refuses non-monotone or failing quotes", () => {
    const cp = (x, rin, rout, f) => (x === 0n ? 0n : (x * (10_000n - f) * rout) / (rin * 10_000n + x * (10_000n - f)));
    const twoHop = (x) => cp(cp(x, 10n * WAD, 30n * 10n ** 7n, 30n), 30n * 10n ** 7n, 30_000n * 10n ** 6n, 5n); // WETH -> WBTC -> USDC
    const r = Z.planFlashloanLiquidation(preliqPlan({ amm: { model: "quote", quote: twoHop } }));
    assert.equal(r.search.method, "integer_ternary");
    assert.equal(r.executable, true, r.reason);
    assert.ok(r.optimalRepayAssets < r.bounds.maxSeizableRepayAssets);
    assert.ok(r.netProfitWei > r.naive.netProfitWei);
    assert.ok(r.search.quoteCalls > 0 && r.search.quoteCalls <= Z.MAX_QUOTE_CALLS);

    const T = 3n * WAD;
    const cliff = Z.planFlashloanLiquidation(preliqPlan({ amm: { model: "quote", quote: (x) => (x < T ? twoHop(x) : 1n) } }));
    assert.equal(cliff.executable, false);
    assert.equal(cliff.reason, "QUOTE_NOT_MONOTONE");
    const boom = Z.planFlashloanLiquidation(preliqPlan({ amm: { model: "quote", quote: () => { throw new Error("router down"); } } }));
    assert.equal(boom.reason, "QUOTE_FAILED");
    const flt = Z.planFlashloanLiquidation(preliqPlan({ amm: { model: "quote", quote: () => 1.5 } }));
    assert.equal(flt.reason, "QUOTE_FAILED");
  });

  it("Euler V2 linear-yield model and the Morpho Blue liquidation incentive factor", () => {
    const e = Z.planFlashloanLiquidation({
      ...preliqPlan(),
      kind: "euler_v2",
      seize: { model: "linear_yield", maxRepay: 5_000n * 10n ** 6n, maxYield: 1_750_000_000_000_000_000n },
      maxRepayAssets: 5_000n * 10n ** 6n,
    });
    assert.equal(e.executable, true, e.reason);
    assert.equal(e.seizedCollateralAssets, (e.optimalRepayAssets * 1_750_000_000_000_000_000n) / (5_000n * 10n ** 6n));
    assert.equal(Z.morphoBlueLiquidationIncentiveFactorWad(860_000_000_000_000_000n), 10n ** 36n / 958_000_000_000_000_000n);
    assert.equal(Z.morphoBlueLiquidationIncentiveFactorWad(945_000_000_000_000_000n), 10n ** 36n / 983_500_000_000_000_000n);
    assert.equal(Z.morphoBlueLiquidationIncentiveFactorWad(385_000_000_000_000_000n), 1_150_000_000_000_000_000n);
    assert.equal(Z.isqrt(0n), 0n);
    assert.equal(Z.isqrt(10n ** 36n), 10n ** 18n);
    assert.equal(Z.isqrt(10n ** 36n - 1n), 10n ** 18n - 1n);
  });

  it("review P1-3: no collateral or nothing seized never plans a liquidation, even on a quote that pays for 0", () => {
    const asked = [];
    const freeLunch = (x) => {
      asked.push(x);
      return 5_000_000n + x; // a broken route that quotes a positive amount for selling nothing
    };
    const none = Z.planFlashloanLiquidation(preliqPlan({ collateralAssets: 0n, amm: { model: "quote", quote: freeLunch } }));
    assert.equal(none.executable, false);
    assert.equal(none.bounds.collateralCapRepayAssets, 0n);
    assert.equal(none.reason, "NO_FEASIBLE_REPAY");
    // collateral exists, but every feasible repay seizes 0 (1 wei of WETH debt buys < 1 raw unit of USDC collateral)
    const tiny = Z.planFlashloanLiquidation({
      ...preliqPlan(),
      kind: "morpho_blue",
      seize: { model: "oracle_lif", incentiveFactorWad: 1_050_000_000_000_000_000n, collateralPrice: 10n ** 42n },
      amm: { model: "quote", quote: freeLunch },
      maxRepayAssets: 1_000n,
      collateralAssets: 10n ** 12n,
      loanToken: { decimals: 18, priceNativeWad: WAD },
    });
    assert.equal(tiny.seizedCollateralAssets, 0n);
    assert.equal(tiny.swapOutAssets, 0n);
    assert.equal(tiny.executable, false);
    assert.equal(tiny.reason, "ZERO_SEIZE");
    assert.equal(tiny.priorityFeeWei, 0n);
    assert.ok(!asked.includes(0n), "the route is never quoted for 0");
  });

  it("review P2-2: an Euler V2 plan never repays more than checkLiquidation's maxRepay", () => {
    const deep = { model: "cpmm", reserveIn: 50_000n * WAD, reserveOut: 150_000_000n * 10n ** 6n, feeBps: 5n };
    const e = Z.planFlashloanLiquidation({
      ...preliqPlan({ amm: deep }),
      kind: "euler_v2",
      seize: { model: "linear_yield", maxRepay: 5_000n * 10n ** 6n, maxYield: 1_750_000_000_000_000_000n },
      maxRepayAssets: 10_000n * 10n ** 6n, // the caller's bound is looser than the protocol's
    });
    assert.equal(e.executable, true, e.reason);
    assert.equal(e.bounds.protocolMaxRepayAssets, 5_000n * 10n ** 6n);
    assert.equal(e.bounds.effectiveMaxRepayAssets, 5_000n * 10n ** 6n);
    assert.equal(e.bounds.maxSeizableRepayAssets, 5_000n * 10n ** 6n);
    assert.equal(e.naive.repayAssets, 5_000n * 10n ** 6n);
    assert.ok(e.optimalRepayAssets <= 5_000n * 10n ** 6n);
    assert.ok(e.seizedCollateralAssets <= 1_750_000_000_000_000_000n);
    const m = Z.planFlashloanLiquidation(preliqPlan());
    assert.equal(m.bounds.protocolMaxRepayAssets, null);
    assert.equal(m.bounds.effectiveMaxRepayAssets, m.bounds.maxRepayAssets);
  });

  it("review P2-3: an extreme naive loss bids 0 instead of throwing", () => {
    const r = Z.planFlashloanLiquidation(preliqPlan({
      maxRepayAssets: 10n ** 59n,
      collateralAssets: 10n ** 60n,
      loanToken: { decimals: 6, priceNativeWad: WAD },
    }));
    assert.ok(r.naive.netProfitWei < -S.MAX_SANE, "the naive full repay loses more than any validator range");
    assert.equal(r.naive.netAfterTipWei, r.naive.netProfitWei);
    assert.equal(r.executable, true, r.reason);
    assert.ok(r.netProfitWei > 0n);
    assert.ok(r.improvementWei > 0n);
    assert.ok(r.search.iterations <= Z.MAX_TERNARY_ITERATIONS);
  });

  it("refuses floats and mismatched models; equal inputs give equal outputs", () => {
    assert.throws(() => Z.planFlashloanLiquidation(preliqPlan({ maxRepayAssets: 1_000 })), (e) => e.code === "INVALID_INPUT");
    assert.throws(() => Z.planFlashloanLiquidation(preliqPlan({ amm: { model: "cpmm", reserveIn: 10n * WAD, reserveOut: 30_000n, feeBps: 30 } })), (e) => e.code === "INVALID_INPUT");
    assert.throws(() => Z.planFlashloanLiquidation(preliqPlan({ kind: "euler_v2" })), (e) => e.code === "INVALID_INPUT");
    assert.throws(() => Z.planFlashloanLiquidation(preliqPlan({ kind: "aave" })), (e) => e.code === "INVALID_INPUT");
    assert.throws(() => Z.planFlashloanLiquidation(preliqPlan({ amm: { model: "cpmm", reserveIn: 10n * WAD, reserveOut: 30_000n, feeBps: 10_000n } })), (e) => e.code === "INVALID_INPUT");
    assert.throws(() => Z.planFlashloanLiquidation(preliqPlan({ seize: { model: "oracle_lif", incentiveFactorWad: WAD - 1n, collateralPrice: WETH_USDC_ORACLE } })), (e) => e.code === "INVALID_INPUT");
    assert.deepEqual(Z.planFlashloanLiquidation(preliqPlan()), Z.planFlashloanLiquidation(preliqPlan()));
    assert.equal(Z.LIVE_BROADCAST_CAPABLE, false);
    const src = fs.readFileSync(path.join(BOT_DIR, "flashloan_optimal_sizer.mjs"), "utf8");
    assert.doesNotMatch(src, /Math\.|parseFloat|toFixed/, "no float math in the sizer");
  });
});

// =================================================================================================================
const mockGood = () => ({ nativeLoaded: true, fleet_kernels_contract: () => K.FLEET_KERNELS_CONTRACT, mc_pga_nash_tip_wei: (...a) => K.mcPgaNashTipWeiTwin(...a) });
const ARMED = { HIDDEN_EDGES_LIVE_ARMED: "1" };
const E18 = 10n ** 18n;

describe("W67 SPEED-8: armed bots keep the verified native PGA kernel", () => {
  it("an armed bot loads and uses the verified native kernel", async () => {
    const s = await K.loadNativePgaKernel({ env: ARMED, importFn: async () => mockGood(), force: true });
    assert.equal(s.nativeLoaded, true);
    assert.equal(s.activeEngine, "rust_napi");
    assert.equal(s.armed, true);
    assert.equal(s.armedNativeAllowed, true);
    assert.equal(s.reason, null);
    assert.equal(s.startupParityVerified, true);
    assert.equal(s.startupCheck.ran, true);
    assert.equal(s.startupCheck.passed, true);
    assert.equal(s.startupCheck.vectors, K.PARITY_VECTORS.length);
    assert.equal(typeof s.startupCheck.durationNs, "bigint");
    assert.equal(s.liveBroadcastCapable, false);
    const out = K.solveHiddenEdgePgaTipWei(E18, E18 / 100n, 3n, 10_000n, 9_000n);
    assert.equal(out.engine, "rust_napi");
    assert.equal(K.nativePgaKernelStatus().stats.lastEngine, "rust_napi");
    assert.equal(K.nativePgaKernelStatus().stats.nativeCalls, 1);
  });

  it("armed falls back to the exact JS twin only when the addon is missing or fails the vector check", async () => {
    const absent = await K.loadNativePgaKernel({ env: ARMED, specifiers: ["../rust/apex-napi/__does_not_exist__.mjs"], force: true });
    assert.equal(absent.reason, "NAPI_ABSENT");
    assert.equal(absent.activeEngine, "js_twin");
    assert.equal(absent.armed, true);
    const bad = await K.loadNativePgaKernel({
      env: ARMED,
      importFn: async () => ({ ...mockGood(), mc_pga_nash_tip_wei: (...a) => ({ ...K.mcPgaNashTipWeiTwin(...a), tip_wei: 9n }) }),
      force: true,
    });
    assert.equal(bad.reason, "NAPI_PARITY_MISMATCH");
    assert.equal(bad.activeEngine, "js_twin");
    assert.equal(bad.startupCheck.ran, true);
    assert.equal(bad.startupCheck.passed, false);
    const stale = await K.loadNativePgaKernel({ env: ARMED, importFn: async () => ({ ...mockGood(), fleet_kernels_contract: () => "fleet_kernels/0" }), force: true });
    assert.equal(stale.reason, "NAPI_PARITY_MISMATCH");
    assert.equal(stale.activeEngine, "js_twin");
    assert.equal(K.solveHiddenEdgePgaTipWei(E18, E18 / 100n, 3n, 10_000n, 9_000n).engine, "js_twin");
    const off = await K.loadNativePgaKernel({ env: { ...ARMED, APEX_NAPI_DISABLE: "1" }, importFn: async () => mockGood(), force: true });
    assert.equal(off.reason, "NAPI_DISABLED");
    assert.equal(off.activeEngine, "js_twin");
  });

  it("refuses a malformed armed flag", async () => {
    for (const v of ["yes", "2", "true", " 1"]) {
      await assert.rejects(K.loadNativePgaKernel({ env: { HIDDEN_EDGES_LIVE_ARMED: v }, importFn: async () => mockGood(), force: true }), /FLAG_MALFORMED/);
    }
  });

  it("demotes to the twin for good after 3 native errors or one run-time parity mismatch", async () => {
    let live = false;
    const flaky = () => ({
      ...mockGood(),
      mc_pga_nash_tip_wei: (...a) => {
        if (live) throw new Error("native crash");
        return K.mcPgaNashTipWeiTwin(...a);
      },
    });
    await K.loadNativePgaKernel({ env: ARMED, importFn: async () => flaky(), force: true });
    assert.equal(K.nativePgaKernelStatus().activeEngine, "rust_napi");
    live = true;
    for (let i = 0; i < 3; i++) assert.equal(K.solveHiddenEdgePgaTipWei(E18, E18 / 100n, 3n, 10_000n, 9_000n).engine, "js_twin");
    let st = K.nativePgaKernelStatus();
    assert.equal(st.demoted, true);
    assert.equal(st.reason, "NAPI_RUNTIME_DEMOTED");
    assert.equal(st.activeEngine, "js_twin");
    assert.equal(st.stats.nativeErrors, 3);
    K.solveHiddenEdgePgaTipWei(E18, E18 / 100n, 3n, 10_000n, 9_000n);
    assert.equal(K.nativePgaKernelStatus().stats.nativeErrors, 3, "a demoted native is never called again");

    let drift = false;
    const drifting = () => ({
      ...mockGood(),
      mc_pga_nash_tip_wei: (...a) => ({ ...K.mcPgaNashTipWeiTwin(...a), ...(drift ? { tip_wei: 1n } : {}) }),
    });
    await K.loadNativePgaKernel({ env: ARMED, importFn: async () => drifting(), crossCheck: true, force: true });
    drift = true;
    const out = K.solveHiddenEdgePgaTipWei(E18, E18 / 100n, 3n, 10_000n, 9_000n);
    assert.equal(out.engine, "js_twin");
    assert.equal(out.parityMismatch, true);
    assert.deepEqual({ ...out, engine: undefined, parityMismatch: undefined }, { ...K.mcPgaNashTipWeiTwin(E18, E18 / 100n, 3n, 10_000n, 9_000n), engine: undefined, parityMismatch: undefined });
    st = K.nativePgaKernelStatus();
    assert.equal(st.demoted, true);
    assert.equal(st.activeEngine, "js_twin");
  });

  it("the import-time auto-load runs for an armed process too (no armed-mode block)", () => {
    const href = pathToFileURL(path.join(BOT_DIR, "native_pga_kernel.mjs")).href;
    const script = `const m = await import(${JSON.stringify(href)}); const s = m.nativePgaKernelStatus(); console.log(JSON.stringify({ loaded: s.loaded, armed: s.armed, reason: s.reason, activeEngine: s.activeEngine }));`;
    const run = (armed) =>
      spawnSync(process.execPath, ["--input-type=module", "-e", script], {
        env: { PATH: process.env.PATH ?? "", SYSTEMROOT: process.env.SYSTEMROOT ?? "", HIDDEN_EDGES_LIVE_ARMED: armed, APEX_NAPI_DISABLE: "1" },
        encoding: "utf8",
        timeout: 30_000,
      });
    const armed = run("1");
    assert.equal(armed.status, 0, armed.stderr);
    assert.deepEqual(JSON.parse(armed.stdout.trim()), { loaded: true, armed: true, reason: "NAPI_DISABLED", activeEngine: "js_twin" });
    const malformed = run("yes");
    assert.equal(malformed.status, 0, malformed.stderr);
    assert.deepEqual(JSON.parse(malformed.stdout.trim()), { loaded: false, armed: false, reason: "NAPI_NATIVE_UNLOADED", activeEngine: "js_twin" });
  });
});
