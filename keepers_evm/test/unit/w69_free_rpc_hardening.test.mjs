// W69 free-provider hardening (lane-b, stacked on #830). Offline only: every provider below is a fixture fetch that
// replays the error shapes measured on 2026-12-09 against free public endpoints:
// - Tenderly Base: HTTP 200 -32602 "invalid params" above 1,001 blocks;
// - drpc: HTTP 400 code 35 "ranges over 100 blocks are not supported on free plan";
// - publicnode: HTTP 403 -32602 "Archive requests require a personal token";
// - mevblocker and Tenderly: HTTP 429, with and without Retry-After.
// The real makeRpc / makeFailoverRpc transport sits on top. Each case must end with 2 providers agreeing over the whole
// range, never with one provider's word.
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { after, describe, it } from "node:test";

import * as A from "../../aave_v3_borrower_scan.mjs";
import { borrowersForMarket, loadBorrowerIndex, isRangeLimitError, quorumBorrowLogs } from "../../../evm_hidden_edges_bot/morpho_borrower_indexer.mjs";
import * as S from "../../../evm_hidden_edges_bot/rpc_and_safety.mjs";

const { FN_AGGREGATE3, MULTICALL3_ADDRESS, abiDecode, abiEncode, defineFn, makeFailoverRpc, makeRpc, openScanQuorum, toQuantity } = S;
const WAD = 10n ** 18n;
const addr = (n) => `0x${BigInt(n).toString(16).padStart(40, "0")}`;
const word = (a) => `0x${"0".repeat(24)}${a.slice(2)}`;
const NOW_MS = 1_800_000_000_000;
const NOW_S = BigInt(NOW_MS / 1000);
const CHAIN = 8453;
const D = A.AAVE_V3_DEPLOYMENTS[CHAIN];
const START = D.startBlock + 1_000_000n;
const HEAD = START + 9_999n; // exactly one 10,000-block index chunk
const BORROWERS = Array.from({ length: 40 }, (_, i) => ({ who: addr(0x2000 + i), block: START + BigInt(i) * 250n + 7n }));
const HEALTHY = [30_000n * 10n ** 8n, 10_000n * 10n ** 8n, 0n, 8_000n, 7_500n, 2n * WAD];
const MC3_VIEWS = new Map(["getChainId()", "getBlockNumber()", "getCurrentBlockTimestamp()", "getBasefee()"].map((sig) => [defineFn(sig, [], ["uint256"]).selector.toLowerCase(), sig]));
const URL_OF = {
  tenderly: "https://base.gateway.tenderly.co", publicnode: "https://base-rpc.publicnode.com", drpc: "https://base.drpc.org",
  alpha: "https://rpc.alpha.invalid/k", beta: "https://rpc.beta.invalid/k",
};

const tmp = [];
after(() => tmp.forEach((d) => fs.rmSync(d, { recursive: true, force: true })));
const tmpDir = () => {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), "w69-free-rpc-"));
  tmp.push(d);
  return d;
};

/**
 * One provider behind HTTP. `cap` is its widest eth_getLogs span. Above it, the measured `capReply` comes back:
 * "tenderly" (HTTP 200 -32602), "drpc" (HTTP 400 code 35) or "blast" (HTTP 400 -32600). `archiveAll` answers every
 * eth_getLogs with publicnode's HTTP 403 archive refusal. `on429(req, n)` returns null or { retryAfter }, giving a 429
 * on the n-th request of that method. `dropFrom` makes this provider omit the Borrow logs at or after that block.
 */
function provider(name, { cap = null, capReply = "tenderly", archiveAll = false, archiveMessage = "Archive requests require a personal token", on429 = null, dropFrom = null, chainId = CHAIN, headAt = HEAD, url = URL_OF[name] } = {}) {
  const p = { name, url, requests: [], logSpans: [], perMethod: {}, inFlight: 0, peakCalls: 0, sentUrls: [] };
  const hashAt = (b) => `0x${b.toString(16).padStart(64, "0")}`;
  const tsOf = (b) => NOW_S - (HEAD - b) * 2n;
  const err = (status, id, code, message) => ({ status, body: { jsonrpc: "2.0", id, error: { code, message } } });
  p.handle = async (req) => {
    const { id, method, params } = req;
    p.requests.push(method);
    const n = (p.perMethod[method] = (p.perMethod[method] ?? 0) + 1);
    const limited = on429?.(req, n);
    if (limited) return { status: 429, body: { jsonrpc: "2.0", id, error: { code: -32011, message: "request limit reached" } }, headers: limited.retryAfter === undefined ? {} : { "retry-after": String(limited.retryAfter) } };
    const ok = (result) => ({ status: 200, body: { jsonrpc: "2.0", id, result } });
    if (method === "eth_chainId") return ok(toQuantity(BigInt(chainId)));
    if (method === "eth_getBlockByNumber") {
      const b = params[0] === "latest" ? headAt : BigInt(params[0]);
      return ok(b > HEAD ? null : { number: toQuantity(b), hash: hashAt(b), timestamp: toQuantity(tsOf(b)), baseFeePerGas: "0x7" });
    }
    if (method === "eth_getLogs") {
      const f = params[0];
      const from = BigInt(f.fromBlock);
      const to = BigInt(f.toBlock);
      p.logSpans.push(Number(to - from + 1n));
      if (archiveAll) return err(403, id, -32602, archiveMessage);
      if (cap !== null && to - from + 1n > BigInt(cap)) {
        if (capReply === "tenderly") return err(200, id, -32602, "invalid params");
        if (capReply === "drpc") return err(400, id, 35, `ranges over ${cap} blocks are not supported on free plan`);
        return err(400, id, -32600, `eth_getLogs is limited to up to a ${cap} block range`);
      }
      const logs = BORROWERS.filter((e) => e.block >= from && e.block <= to && (dropFrom === null || e.block < dropFrom))
        .map((e) => ({ address: D.pool, topics: [A.AAVE_V3_BORROW_TOPIC0, word(addr(0xaaa1)), word(e.who), word(addr(0))], blockNumber: toQuantity(e.block), data: "0x" }));
      return ok(logs);
    }
    if (method === "eth_call") {
      p.peakCalls = Math.max(p.peakCalls, ++p.inFlight);
      await new Promise((r) => setTimeout(r, 3));
      p.inFlight--;
      const at = BigInt(params[1]?.blockHash ?? "0x0");
      if (at < HEAD - 5n || at > HEAD) return err(200, id, -32000, "header not found");
      const [calls] = abiDecode(FN_AGGREGATE3.inTypes, `0x${params[0].data.slice(10)}`);
      return ok(abiEncode(FN_AGGREGATE3.outTypes, [calls.map(([target, , cd]) => {
        const view = String(target).toLowerCase() === MULTICALL3_ADDRESS ? MC3_VIEWS.get(cd.slice(0, 10).toLowerCase()) : null;
        if (view) return [true, abiEncode(["uint256"], [view === "getChainId()" ? BigInt(chainId) : view === "getBlockNumber()" ? at : view === "getBasefee()" ? 7n : tsOf(at)])];
        return [true, abiEncode(["uint256", "uint256", "uint256", "uint256", "uint256", "uint256"], HEALTHY)];
      })]));
    }
    return err(200, id, -32601, `unexpected ${method}`);
  };
  return p;
}
/** fetch over the fixture providers, matched by host. Records the exact URL each request was sent to. */
function fetchOver(providers) {
  return async (url, init) => {
    const p = providers.find((x) => new URL(x.url).host === new URL(url).host);
    p.sentUrls.push(url);
    const r = await p.handle(JSON.parse(init.body));
    return new Response(JSON.stringify(r.body), { status: r.status, headers: { "content-type": "application/json", ...(r.headers ?? {}) } });
  };
}
function harness(providers, { urls = providers.map((p) => p.url) } = {}) {
  const waits = [];
  const opts = { fetchImpl: fetchOver(providers), retries: 0, sleepImpl: async (ms) => void waits.push(ms), random: () => 0.5 };
  return { waits, opts, rpc: A.aaveV3Rpc(urls, CHAIN, opts) };
}
/** The Aave discovery source over `providers`, from START; two cycles (index, then scan). */
async function aaveTwoCycles(providers, { urls } = {}) {
  const { waits, rpc } = harness(providers, { urls });
  const dir = tmpDir();
  const env = { KEEPER_AAVE_V3_DISCOVERY: "1", KEEPER_AAVE_V3_CHAINS: String(CHAIN), KEEPER_AAVE_V3_RPC_URLS_8453: "x", KEEPER_AAVE_V3_START_BLOCK_8453: String(START), KEEPER_AAVE_V3_INDEX_EVERY_S: "1" };
  const src = A.createAaveV3DiscoverySource(A.aaveV3DiscoveryConfig(env, { stateDir: dir, rpcFactory: () => rpc }));
  await src({ nowMs: NOW_MS });
  await src.indexing();
  const second = (await src({ nowMs: NOW_MS + 1_000 })).chains[0];
  await src.indexing();
  const file = path.join(dir, `aave_v3_borrowers_${CHAIN}.json`);
  const stored = fs.existsSync(file) ? borrowersForMarket(loadBorrowerIndex(file, { chainId: CHAIN, morpho: D.pool }), A.ALL_RESERVES_MARKET) : [];
  return { second, stored, waits };
}
const ALL = BORROWERS.map((b) => b.who).sort();

describe("W69 free RPC: per-provider eth_getLogs paging inside the client", () => {
  it("measured defaults by host; a #maxLogRange fragment overrides per URL and is never sent", async () => {
    assert.equal(S.maxLogRangeFor("https://base.gateway.tenderly.co"), 1_000);
    assert.equal(S.maxLogRangeFor("https://base.drpc.org"), 100);
    assert.equal(S.maxLogRangeFor("https://arbitrum.drpc.org"), 100);
    assert.equal(S.maxLogRangeFor("https://base-mainnet.public.blastapi.io"), 10);
    assert.equal(S.maxLogRangeFor("https://ethereum-rpc.publicnode.com"), 3_000);
    assert.equal(S.maxLogRangeFor("https://base-rpc.publicnode.com"), null, "measured >= 50,000: not paged");
    assert.equal(S.maxLogRangeFor("https://arb1.arbitrum.io/rpc"), null);
    assert.equal(S.maxLogRangeFor("https://rpc.alpha.invalid/k#maxLogRange=250"), 250);
    assert.equal(S.maxLogRangeFor("https://base.gateway.tenderly.co#maxLogRange=500"), 500, "the fragment wins over the default");
    for (const bad of ["#maxLogRange=9", "#maxLogRange=abc", "#maxLogRange="]) assert.throws(() => makeRpc(`https://rpc.alpha.invalid/k${bad}`), /RPC_URL_INVALID/);
    const alpha = provider("alpha", { cap: 250, capReply: "drpc" });
    const rpc = makeRpc(`${URL_OF.alpha}#maxLogRange=250`, { fetchImpl: fetchOver([alpha]), retries: 0 });
    const logs = await rpc.call("eth_getLogs", [{ address: D.pool, topics: [A.AAVE_V3_BORROW_TOPIC0], fromBlock: toQuantity(START), toBlock: toQuantity(START + 999n) }]);
    assert.equal(logs.length, 4);
    assert.deepEqual(alpha.logSpans, [250, 250, 250, 250], "4 sequential pages, none above the cap");
    assert.ok(alpha.sentUrls.every((u) => u === URL_OF.alpha), "the fragment is configuration, never on the wire");
    assert.match(rpc.redacted, /^https:\/\/rpc\.alpha\.invalid\/\*\*\*$/);
  });

  it("Tenderly -32602 at 1,001 blocks (Base: Tenderly + publicnode): pages of 1,000, both agree, index complete, borrowers scanned", async () => {
    const t = provider("tenderly", { cap: 1_001, capReply: "tenderly" });
    const pn = provider("publicnode");
    const { second, stored } = await aaveTwoCycles([t, pn]);
    assert.equal(second.index.status, "OK", second.index.error);
    assert.equal(second.index.complete, true);
    assert.deepEqual(stored, ALL, "every Borrow log of the 10,000-block chunk, agreed by both providers");
    assert.equal(second.status, "OK", second.error);
    assert.equal(second.scanned, 40);
    assert.ok(t.logSpans.every((s) => s <= 1_000), `Tenderly was asked ${t.logSpans}`);
    assert.deepEqual(t.logSpans.slice(0, 10), new Array(10).fill(1_000), "10 pages, no refused request (then the reorg re-read)");
    assert.equal(pn.logSpans[0], 10_000, "publicnode is not paged");
  });

  it("an unlisted provider that answers Tenderly's -32602 learns its page by halving (only for eth_getLogs), then keeps it", async () => {
    const a = provider("alpha", { cap: 1_001, capReply: "tenderly" });
    const rpc = makeRpc(URL_OF.alpha, { fetchImpl: fetchOver([a]), retries: 0 });
    const filter = (from, to) => [{ address: D.pool, topics: [A.AAVE_V3_BORROW_TOPIC0], fromBlock: toQuantity(from), toBlock: toQuantity(to) }];
    assert.equal((await rpc.call("eth_getLogs", filter(START, HEAD))).length, 40);
    assert.deepEqual(a.logSpans.slice(0, 5), [10_000, 5_000, 2_500, 1_250, 625], "halved until answered");
    a.logSpans = [];
    assert.equal((await rpc.call("eth_getLogs", filter(START, START + 1_249n))).length, 5);
    assert.deepEqual(a.logSpans, [625, 625], "the learned page is kept: no refused request");
    // the same -32602 from eth_call is the call's own answer: thrown as is, never paged or retried
    const b = provider("beta");
    b.handle = async (req) => (b.requests.push(req.method), { status: 200, body: { jsonrpc: "2.0", id: req.id, error: { code: -32602, message: "invalid params" } } });
    const one = makeRpc(URL_OF.beta, { fetchImpl: fetchOver([b]), retries: 0 });
    await assert.rejects(one.call("eth_call", [{ to: D.pool, data: "0x" }, toQuantity(HEAD)]), (e) => e instanceof S.RpcAnswerError && e.code === -32602);
    assert.equal(b.requests.length, 1);
  });

  it("drpc HTTP 400 above 100 blocks: the JSON body is read and classified; drpc is paged (100) and agrees with Tenderly (1,000)", async () => {
    const t = provider("tenderly", { cap: 1_001 });
    const dr = provider("drpc", { cap: 100, capReply: "drpc" });
    const { second, stored } = await aaveTwoCycles([t, dr]);
    assert.equal(second.index.status, "OK", second.index.error);
    assert.deepEqual(stored, ALL);
    assert.deepEqual(dr.logSpans.slice(0, 100), new Array(100).fill(100), "100 sequential pages of 100 blocks");
    assert.ok(dr.logSpans.every((s) => s <= 100), "never asked above its cap (the reorg re-read included)");
    // the classified reply itself (the shape an unpaged client meets)
    const raw = makeRpc(URL_OF.alpha, { fetchImpl: fetchOver([provider("alpha", { cap: 100, capReply: "drpc" })]), retries: 0, maxLogRange: null });
    const e = await raw.call("eth_getLogs", [{ fromBlock: "0x0", toBlock: "0x63" }]).then(() => null, (x) => x);
    assert.equal(e, null, "100 blocks: answered");
    const refused = await makeRpc(URL_OF.alpha, { fetchImpl: async (u, i) => new Response(JSON.stringify({ jsonrpc: "2.0", id: JSON.parse(i.body).id, error: { code: 35, message: "ranges over 100 blocks are not supported on free plan" } }), { status: 400 }), retries: 3 })
      .call("eth_blockNumber", []).then(() => null, (x) => x);
    assert.equal(refused.httpStatus, 400);
    assert.deepEqual(refused.rpcError, { code: 35, message: "ranges over 100 blocks are not supported on free plan" });
    assert.equal(isRangeLimitError(refused), true);
    assert.equal(isRangeLimitError(new S.RpcTransportError("RPC HTTP 400 from https://rpc.example", { network: false })), false, "a bare 400 is still no answer");
  });

  it("publicnode HTTP 403 archive refusal: ARCHIVE_UNAVAILABLE, asked once, no answer (never a range limit); arb1 + Tenderly still agree", async () => {
    const pn = provider("publicnode", { archiveAll: true });
    const rpc = makeRpc(URL_OF.publicnode, { fetchImpl: fetchOver([pn]), retries: 2 });
    const e = await rpc.call("eth_getLogs", [{ fromBlock: toQuantity(START), toBlock: toQuantity(START + 99n) }]).then(() => null, (x) => x);
    assert.equal(e.code, "ARCHIVE_UNAVAILABLE");
    assert.match(e.message, /HTTP 403 from https:\/\/base-rpc\.publicnode\.com \(ARCHIVE_UNAVAILABLE/);
    assert.equal(isRangeLimitError(e), false);
    assert.equal(pn.logSpans.length, 1, "a definite refusal is never re-sent");
    // three providers, the third refuses every eth_getLogs: the other two agree and the index completes
    const { second, stored } = await aaveTwoCycles([provider("alpha"), provider("beta"), provider("publicnode", { archiveAll: true })]);
    assert.equal(second.index.status, "OK", second.index.error);
    assert.deepEqual(stored, ALL);
  });

  it("agreement is still enforced across pages: one provider omits the logs of its last pages -> DISCOVERY_BEHIND, nothing indexed", async () => {
    const t = provider("tenderly", { cap: 1_001, dropFrom: START + 8_000n });
    const { second, stored } = await aaveTwoCycles([t, provider("publicnode")]);
    assert.equal(second.index.status, "DISCOVERY_BEHIND");
    assert.match(second.index.error, /disagree/);
    assert.equal(second.index.lastIndexedBlock, null);
    assert.deepEqual(stored, []);
  });

  it("floor + paging never stalls: a provider capped at 50 blocks (unlisted, below the 500-block floor) is paged; index OK", async () => {
    const a = provider("alpha", { cap: 50, capReply: "drpc" });
    const { second, stored } = await aaveTwoCycles([a, provider("beta")]);
    assert.equal(second.index.status, "OK", second.index.error);
    assert.notEqual(second.index.status, "RANGE_LIMIT_AT_FLOOR");
    assert.deepEqual(stored, ALL);
    assert.ok(Math.max(...a.logSpans.slice(-10)) <= 50);
  });

  it("memory is bounded: at most MAX_LOG_PAGES pages per call (else a range limit the indexer halves), and all pages within one reply cap", async () => {
    assert.equal(S.MAX_LOG_PAGES, 128);
    // blastapi's 10 blocks: 10,000 blocks would be 1,000 pages -> RPC_LOG_PAGES_EXCEEDED before any request; the index
    // halves to 1,250 blocks (125 pages) and completes
    const bl = provider("alpha", { cap: 10, capReply: "blast" });
    const { second, stored } = await aaveTwoCycles([bl, provider("beta")], { urls: [`${URL_OF.alpha}#maxLogRange=10`, URL_OF.beta] });
    assert.equal(second.index.status, "OK", second.index.error);
    assert.deepEqual(stored.length, 40);
    assert.ok(bl.logSpans.every((s) => s <= 10));
    // the pages of one call together over the byte cap: RPC_RESPONSE_TOO_LARGE (a range limit), never an unbounded join
    const rpc = makeRpc(`${URL_OF.alpha}#maxLogRange=250`, { fetchImpl: fetchOver([provider("alpha")]), retries: 0, maxResponseBytes: 1_500 });
    const e = await rpc.call("eth_getLogs", [{ fromBlock: toQuantity(START), toBlock: toQuantity(HEAD) }]).then(() => null, (x) => x);
    assert.equal(e.code, "RPC_RESPONSE_TOO_LARGE");
    assert.equal(isRangeLimitError(e), true);
    assert.equal(isRangeLimitError(new S.RpcAnswerError("block range extends beyond current head block", -32000)), false, "a lagging provider is no answer");
  });
});

describe("W69 free RPC: HTTP 429 backoff on pinned reads; health-round concurrency", () => {
  const pinnedCall = (rpc) => rpc.call("eth_call", [{ to: MULTICALL3_ADDRESS, data: "0x" }, { blockHash: `0x${HEAD.toString(16).padStart(64, "0")}`, requireCanonical: true }]);
  const answering = () => async (url, init) => new Response(JSON.stringify({ jsonrpc: "2.0", id: JSON.parse(init.body).id, result: "0x" }), { status: 200 });
  const limitedThen = (n, headers = {}) => {
    let k = 0;
    const ok = answering();
    return async (u, init) => (++k <= n ? new Response("{}", { status: 429, headers }) : ok(u, init));
  };
  const client = (fetchImpl, waits, extra = {}) => makeRpc("https://rpc.mevblocker.io", { fetchImpl, retries: 1, sleepImpl: async (ms) => void waits.push(ms), random: () => 0.5, ...extra });

  it("no Retry-After: exponential waits with jitter, then the answer", async () => {
    const waits = [];
    assert.equal(await pinnedCall(client(limitedThen(6), waits)), "0x");
    assert.deepEqual(waits, [375, 750, 1_500, 3_000, 6_000, 8_000], "500 ms doubling, equal jitter at random() = 0.5, capped at 8 s");
  });

  it("Retry-After is respected (never sooner); one longer than the budget's wait cap gives up at once", async () => {
    const waits = [];
    assert.equal(await pinnedCall(client(limitedThen(1, { "retry-after": "1" }), waits)), "0x");
    assert.deepEqual(waits, [1_000]);
    const w2 = [];
    const e = await pinnedCall(client(limitedThen(1, { "retry-after": "30" }), w2)).then(() => null, (x) => x);
    assert.equal(e.code, "RPC_RATE_LIMITED");
    assert.deepEqual(w2, [], "Retry-After 30 s: no early retry");
  });

  it("after the budget: RPC_RATE_LIMITED naming the provider; an unpinned read keeps the old single quick retry", async () => {
    const waits = [];
    const e = await pinnedCall(client(limitedThen(99), waits)).then(() => null, (x) => x);
    assert.equal(e.code, "RPC_RATE_LIMITED");
    assert.match(e.message, /HTTP 429 from https:\/\/rpc\.mevblocker\.io \(RPC_RATE_LIMITED after 6 backoff retries\)/);
    assert.equal(waits.length, 6, "bounded: 6 waits, under 20 s in all");
    assert.ok(waits.reduce((x, y) => x + y, 0) <= 20_000);
    const w2 = [];
    const latest = client(limitedThen(99), w2).call("eth_getBlockByNumber", ["latest", false]);
    await assert.rejects(latest, /HTTP 429/);
    assert.deepEqual(w2, [150], "unpinned: retries=1 after retryDelayMs, no backoff");
  });

  it("health round: a provider that 429s twice per batch still agrees; a persistent 429 is SCAN_QUORUM_UNMET (no answer), never a mismatch; <= 3 batches in flight", async () => {
    const items = Array.from({ length: 146 * 8 }, (_, i) => ({ target: D.pool, fn: A.GET_USER_ACCOUNT_DATA_FN, args: [addr(0x9000 + i)] }));
    const seen = new Map(); // each batch (its own calldata) is refused twice, whatever the interleaving
    const twice = provider("alpha", {
      on429: (req) => {
        if (req.method !== "eth_call") return null;
        const k = req.params[0].data;
        seen.set(k, (seen.get(k) ?? 0) + 1);
        return seen.get(k) <= 2 ? {} : null;
      },
    });
    const beta = provider("beta");
    const { rpc, waits } = harness([twice, beta]);
    const q = await openScanQuorum(rpc, { chainId: CHAIN, nowMs: NOW_MS, maxHeadLagS: 30 });
    const rows = await q.callMany(items);
    assert.equal(rows.length, items.length);
    assert.ok(rows.every((r) => r.ok));
    assert.ok(waits.length >= 16, `backoff waits ${waits.length}`);
    assert.ok(waits.every((w) => w <= 8_000));
    assert.equal(S.SCAN_QUORUM_CONCURRENCY, 3);
    assert.ok(beta.peakCalls <= 3 && beta.peakCalls >= 2, `peak in flight ${beta.peakCalls}`);
    const always = provider("alpha", { on429: (req) => (req.method === "eth_call" ? {} : null) });
    const h2 = harness([always, provider("beta")]);
    const q2 = await openScanQuorum(h2.rpc, { chainId: CHAIN, nowMs: NOW_MS, maxHeadLagS: 30 });
    const e = await q2.callMany(items).then(() => null, (x) => x);
    assert.equal(e.code, "SCAN_QUORUM_UNMET");
    assert.match(e.message, /1 distinct provider\(s\) answered/);
    assert.match(e.message, /rpc\.alpha\.invalid/);
  });
});

describe("W69 free RPC: HTTP 429 backoff on the unpinned scan head read, bounded by the head-lag gate", () => {
  const headRead = (req) => req.method === "eth_getBlockByNumber" && req.params[0] === "latest";
  /** Fixture providers on a virtual PC clock: each backoff wait advances it (after a real tick, so a provider that
   * answered at once has been checked before the clock moves). */
  function clocked(providers) {
    let t = 0;
    const waits = [];
    const opts = { fetchImpl: fetchOver(providers), retries: 0, random: () => 0.5, sleepImpl: async (ms) => {
      waits.push(ms);
      await new Promise((r) => setTimeout(r, 20));
      t += ms;
    } };
    return { waits, rpc: A.aaveV3Rpc(providers.map((p) => p.url), CHAIN, opts), clock: () => t };
  }
  const items = [{ target: D.pool, fn: A.GET_USER_ACCOUNT_DATA_FN, args: [addr(0x9001)] }];

  it("a head read answered with 429 twice, then the head: the quorum opens (exponential waits), and pinned reads agree", async () => {
    const alpha = provider("alpha", { on429: (req, n) => (headRead(req) && n <= 2 ? {} : null) });
    const { rpc, waits, clock } = clocked([alpha, provider("beta")]);
    const q = await openScanQuorum(rpc, { chainId: CHAIN, nowMs: NOW_MS, maxHeadLagS: 30, clock });
    assert.equal(q.head.number, HEAD);
    assert.equal(q.providers, 2, "both providers count");
    assert.deepEqual(waits, [375, 750], "500 ms doubling, equal jitter at random() = 0.5");
    const rows = await q.callMany(items);
    assert.ok(rows.length === 1 && rows[0].ok);
  });

  it("a head read still 429 past its budget: RPC_RATE_LIMITED no-answer (SCAN_QUORUM_UNMET), never a disagreement; the budget is min(10 s, gate / 3)", async () => {
    const forever = () => provider("alpha", { on429: (req) => (headRead(req) ? {} : null) });
    const run = async (alpha, maxHeadLagS) => {
      const h = clocked([alpha, provider("beta")]);
      const e = await openScanQuorum(h.rpc, { chainId: CHAIN, nowMs: NOW_MS, maxHeadLagS, clock: h.clock }).then(() => null, (x) => x);
      return { e, waits: h.waits };
    };
    const a = await run(forever(), 30);
    assert.equal(a.e.code, "SCAN_QUORUM_UNMET");
    assert.match(a.e.message, /scan head: 1 distinct provider\(s\) answered, 2 required; 1 RPC_RATE_LIMITED \(no answer\)/);
    assert.match(a.e.message, /HTTP 429 from https:\/\/rpc\.alpha\.invalid/);
    assert.doesNotMatch(a.e.message, /MISMATCH|NOT_CANONICAL|disagree/);
    assert.deepEqual(a.waits, [375, 750, 1_500, 3_000], "the next wait (6 s) would pass the 10 s budget: given up");
    assert.ok(a.waits.reduce((x, y) => x + y, 0) <= S.SCAN_HEAD_BACKOFF_MAX_MS);
    const tight = await run(forever(), 9); // budget 3 s
    assert.equal(tight.e.code, "SCAN_QUORUM_UNMET");
    assert.deepEqual(tight.waits, [375, 750, 1_500]);
    const late = await run(provider("alpha", { on429: (req) => (headRead(req) ? { retryAfter: 11 } : null) }), 30);
    assert.equal(late.e.code, "SCAN_QUORUM_UNMET");
    assert.match(late.e.message, /1 RPC_RATE_LIMITED \(no answer\)/);
    assert.deepEqual(late.waits, [], "Retry-After 11 s is past the budget: no early retry, no wait");
  });

  it("backoff never hands the scan a head older than the gate: a delayed head is aged at arrival, and the pin again when the quorum opens", async () => {
    // beta's head waits Retry-After 6 s; it is 26 s old when asked, 32 s when it arrives: STALE_HEAD (gate 30 s)
    const slow = (retryAfter) => provider("beta", { on429: (req, n) => (headRead(req) && n === 1 ? { retryAfter } : null) });
    const h1 = clocked([provider("alpha"), slow(6)]);
    const e1 = await openScanQuorum(h1.rpc, { chainId: CHAIN, nowMs: NOW_MS + 26_000, maxHeadLagS: 30, clock: h1.clock }).then(() => null, (x) => x);
    assert.equal(e1?.code, "STALE_HEAD");
    assert.match(e1.message, /head is 32s behind the PC clock/);
    assert.deepEqual(h1.waits, [6_000]);
    // alpha's head (12 blocks back, 28 s old when asked) is the pin; beta's fresh head arrives 8 s later, so the pin is
    // 36 s old when the quorum would open: refused
    const lagging = () => provider("alpha", { headAt: HEAD - 12n });
    const h2 = clocked([lagging(), slow(8)]);
    const e2 = await openScanQuorum(h2.rpc, { chainId: CHAIN, nowMs: NOW_MS + 4_000, maxHeadLagS: 30, clock: h2.clock }).then(() => null, (x) => x);
    assert.equal(e2?.code, "SCAN_PIN_STALE");
    assert.match(e2.message, new RegExp(`pinned block ${HEAD - 12n} is 36s behind the PC clock when the scan quorum opens`));
    // control: the same heads without the 429 open (the pin is 28 s old), so the refusal above is the backoff's age
    const h3 = clocked([lagging(), provider("beta")]);
    const q3 = await openScanQuorum(h3.rpc, { chainId: CHAIN, nowMs: NOW_MS + 4_000, maxHeadLagS: 30, clock: h3.clock });
    assert.equal(q3.head.number, HEAD - 12n);
    assert.equal(q3.freshHead.number, HEAD);
  });
});

describe("W69 free RPC round 2 (Codex REQUEST_CHANGES at fe623c36)", () => {
  const LONG_ARCHIVE = "Archive requests require a personal token for this block range";
  const logsFilter = (from, to) => [{ address: D.pool, topics: [A.AAVE_V3_BORROW_TOPIC0], fromBlock: toQuantity(from), toBlock: toQuantity(to) }];

  it("1. the archive refusal that names a 'block range' is ARCHIVE_UNAVAILABLE, never a range limit: a real disagreement of the other two is still reported", async () => {
    const pn = provider("publicnode", { archiveAll: true, archiveMessage: LONG_ARCHIVE });
    const e = await makeRpc(URL_OF.publicnode, { fetchImpl: fetchOver([pn]), retries: 2 }).call("eth_getLogs", logsFilter(START, HEAD)).then(() => null, (x) => x);
    assert.equal(e.code, "ARCHIVE_UNAVAILABLE");
    assert.equal(isRangeLimitError(e), false, "the archive tag is read before the message's 'block range'");
    assert.deepEqual(pn.logSpans, [10_000], "asked once: never halved, never re-sent");
    assert.equal(isRangeLimitError(new S.RpcAnswerError(LONG_ARCHIVE, -32602)), false, "the same words in an HTTP 200 answer: no answer either");
    const { second, stored } = await aaveTwoCycles([provider("alpha"), provider("beta", { dropFrom: START + 8_000n }), provider("publicnode", { archiveAll: true, archiveMessage: LONG_ARCHIVE })]);
    assert.equal(second.index.status, "DISCOVERY_BEHIND", second.index.error);
    assert.match(second.index.error, /disagree/);
    assert.deepEqual(stored, []);
  });

  it("2. the cumulative page cap counts UTF-8 bytes as streamed, not JavaScript string length", async () => {
    const body = (id) => JSON.stringify({ jsonrpc: "2.0", id, result: [{ data: "\u20ac".repeat(100) }] }); // 100 chars, 300 bytes
    const sizes = [];
    const fetchImpl = async (u, init) => {
      const text = body(JSON.parse(init.body).id);
      sizes.push([text.length, Buffer.byteLength(text, "utf8")]);
      return new Response(text, { status: 200 }); // a streamed body
    };
    const rpc = makeRpc(`${URL_OF.alpha}#maxLogRange=10`, { fetchImpl, retries: 0, maxResponseBytes: 512 });
    const e = await rpc.call("eth_getLogs", logsFilter(START, START + 19n)).then(() => null, (x) => x);
    assert.equal(sizes.length, 2, "two 10-block pages");
    assert.ok(sizes.every(([, b]) => b <= 512), "each page fits the cap alone");
    assert.ok(sizes[0][0] + sizes[1][0] <= 512 && sizes[0][1] + sizes[1][1] > 512, `chars ${sizes.map((x) => x[0])} vs bytes ${sizes.map((x) => x[1])}`);
    assert.equal(e?.code, "RPC_RESPONSE_TOO_LARGE");
  });

  it("3. a range refusal at the minimum page falls back to the provider's next URL (and other providers), as before paging", async () => {
    const primary = provider("alpha", { cap: 5, capReply: "drpc", url: "https://a.oneprovider.io/k" });
    const secondary = provider("alpha", { url: "https://b.oneprovider.io/k" });
    const beta = provider("beta");
    const rpc = makeFailoverRpc([primary.url, secondary.url, beta.url], { expectChainId: CHAIN, fetchImpl: fetchOver([primary, secondary, beta]), retries: 0 });
    assert.equal(rpc.providers.length, 2, "a and b share one provider group");
    const from = START;
    const to = START + 499n;
    const parse = (logs) => {
      const m = new Map();
      for (const l of logs) (m.get(BigInt(l.blockNumber)) ?? m.set(BigInt(l.blockNumber), new Set()).get(BigInt(l.blockNumber))).add(l.topics[2].toLowerCase());
      return m;
    };
    // (#847 r3 pre-review: every log quorum reader carries its pin witnesses; this fixture has no pin, so they hold)
    const got = await quorumBorrowLogs(rpc.providers.map((p) => ({ ...p, pinned: async () => true, reconfirm: async () => true })), logsFilter(from, to)[0], parse);
    assert.equal([...got.values()].reduce((n, s) => n + s.size, 0), 2, "the 2 Borrow logs of [START, START+499], agreed by 2 providers");
    assert.equal(primary.logSpans.at(-1), 10, "the primary refused even 10 blocks");
    assert.deepEqual(secondary.logSpans, [500], "the same-provider fallback served the whole range");
    // the merged client (every URL) falls back the same way
    primary.logSpans = [];
    secondary.logSpans = [];
    assert.equal((await rpc.call("eth_getLogs", logsFilter(from, to))).length, 2);
    assert.deepEqual(secondary.logSpans, [500]);
  });

  it("4. the head-read budget charges wall-clock time (slow 429 replies too), so no retry starts past it", async () => {
    let t = 0;
    const alpha = provider("alpha", { on429: (req, n) => (req.method === "eth_getBlockByNumber" && req.params[0] === "latest" && n <= 2 ? {} : null) });
    const beta = provider("beta");
    const inner = fetchOver([alpha, beta]);
    const fetchImpl = async (u, init) => {
      const r = await inner(u, init);
      if (r.status === 429) t += 6_000; // each 429 takes 6 s to arrive
      return r;
    };
    const waits = [];
    const clock = () => t;
    const sleepImpl = async (ms) => {
      waits.push(ms);
      t += ms;
    };
    const rpc = A.aaveV3Rpc([alpha.url, beta.url], CHAIN, { fetchImpl, retries: 0, random: () => 0.5, sleepImpl, clientFactory: (u, o) => makeRpc(u, { ...o, now: clock }) });
    const e = await openScanQuorum(rpc, { chainId: CHAIN, nowMs: NOW_MS, maxHeadLagS: 30, clock }).then(() => null, (x) => x);
    assert.equal(e?.code, "SCAN_QUORUM_UNMET", "6 s + 375 ms + 6 s is past the 10 s budget: no third head read");
    assert.match(e.message, /1 RPC_RATE_LIMITED \(no answer\)/);
    assert.deepEqual(waits, [375]);
    assert.equal(alpha.perMethod.eth_getBlockByNumber, 2);
    // control: the same 429s answered at once open the quorum after the same backoff
    t = 0;
    const a2 = provider("alpha", { on429: (req, n) => (req.method === "eth_getBlockByNumber" && req.params[0] === "latest" && n <= 2 ? {} : null) });
    const b2 = provider("beta");
    const w2 = [];
    const rpc2 = A.aaveV3Rpc([a2.url, b2.url], CHAIN, { fetchImpl: fetchOver([a2, b2]), retries: 0, random: () => 0.5, sleepImpl: async (ms) => void (w2.push(ms), (t += ms)), clientFactory: (u, o) => makeRpc(u, { ...o, now: clock }) });
    const q = await openScanQuorum(rpc2, { chainId: CHAIN, nowMs: NOW_MS, maxHeadLagS: 30, clock });
    assert.equal(q.providers, 2);
    assert.deepEqual(w2, [375, 750]);
  });

  it("5. Retry-After: any non-negative integer seconds or an HTTP-date; a wait past the cap or budget is RPC_RATE_LIMITED at once", async () => {
    const T0 = Date.UTC(2026, 11, 10, 12, 0, 0);
    const run = async (retryAfter, extra = {}) => {
      let k = 0;
      const waits = [];
      const fetchImpl = async (u, init) => (++k === 1
        ? new Response("{}", { status: 429, headers: { "retry-after": retryAfter } })
        : new Response(JSON.stringify({ jsonrpc: "2.0", id: JSON.parse(init.body).id, result: "0x1" }), { status: 200 }));
      const rpc = makeRpc("https://rpc.mevblocker.io", { fetchImpl, retries: 1, random: () => 0.5, now: () => T0, sleepImpl: async (ms) => void waits.push(ms), ...extra });
      const r = await rpc.call("eth_getBalance", [addr(1), toQuantity(HEAD)], extra.budget ? { rateLimitBudget: extra.budget } : undefined).then((v) => ({ v }), (e) => ({ e }));
      return { ...r, waits, requests: k };
    };
    for (const big of ["10000000", "99999999999", "9".repeat(400)]) {
      const r = await run(big);
      assert.equal(r.e?.code, "RPC_RATE_LIMITED", `Retry-After ${big.slice(0, 12)}`);
      assert.equal(r.requests, 1, "one request, no early retry");
      assert.deepEqual(r.waits, []);
    }
    const date = (ms) => new Date(T0 + ms).toUTCString();
    const soon = await run(date(2_000));
    assert.equal(soon.v, "0x1");
    assert.deepEqual(soon.waits, [2_000], "an HTTP-date 2 s ahead is waited for");
    const far = await run(date(60_000));
    assert.equal(far.e?.code, "RPC_RATE_LIMITED");
    assert.deepEqual(far.waits, []);
    const ok = await run("2");
    assert.deepEqual(ok.waits, [2_000]);
    const over = await run("5", { budget: { ms: 3_000 } });
    assert.equal(over.e?.code, "RPC_RATE_LIMITED", "5 s asked, 3 s of budget left: give up at once");
    assert.deepEqual(over.waits, []);
  });
});

describe("W69 free RPC round 3 (Codex REQUEST_CHANGES at 155cca1d): one deadline per provider per read", () => {
  const isHead = (req) => req.method === "eth_getBlockByNumber" && req.params[0] === "latest";
  const PIN = toQuantity(HEAD);
  const isPin = (req) => req.method === "eth_getBalance" && req.params[1] === PIN;
  const ONE = (n) => `https://u${n}.oneprovider.io/k`; // one registrable domain: one provider, n URLs
  /**
   * One provider ("alpha", `urls` URLs) and an independent peer ("beta") on a virtual clock. `reply(req, url, k)` gives
   * null (answer) or { ms, retryAfter } for the k-th matching request: a 429 that takes `ms` to arrive. Every request's
   * start time is recorded.
   */
  function rig(urls, reply, match) {
    let t = 0;
    const clock = () => t;
    const alphas = Array.from({ length: urls }, (_, n) => provider("alpha", { url: ONE(n + 1) }));
    const beta = provider("beta");
    const starts = [];
    let k = 0;
    const inner = fetchOver([...alphas, beta]);
    const fetchImpl = async (u, init) => {
      const req = JSON.parse(init.body);
      starts.push({ host: new URL(u).host, method: req.method, t, head: isHead(req) });
      if (new URL(u).host.endsWith("oneprovider.io") && match(req)) {
        const r = reply(req, u, ++k);
        if (r) {
          t += r.ms;
          return new Response("{}", { status: 429, headers: r.retryAfter === undefined ? {} : { "retry-after": String(r.retryAfter) } });
        }
      }
      if (req.method === "eth_getBalance") return new Response(JSON.stringify({ jsonrpc: "2.0", id: req.id, result: "0x0" }), { status: 200 });
      return inner(u, init);
    };
    const waits = [];
    const sleepImpl = async (ms) => void (waits.push(ms), (t += ms));
    const rpc = A.aaveV3Rpc([...alphas.map((p) => p.url), beta.url], CHAIN, { fetchImpl, retries: 0, random: () => 0.5, sleepImpl, clientFactory: (u, o) => makeRpc(u, { ...o, now: clock }) });
    return { rpc, clock, starts, waits, alphas, beta };
  }

  it("Codex fixture: the fallback URL never starts a head read at 12.375 s on a 10 s budget; control at 4.375 s opens", async () => {
    const run = async (ms) => {
      const r = rig(2, (req, u, k) => (u.startsWith(ONE(1)) && k <= 2 ? { ms, retryAfter: k === 2 ? 7 : undefined } : null), isHead);
      const out = await openScanQuorum(r.rpc, { chainId: CHAIN, nowMs: NOW_MS, maxHeadLagS: 30, clock: r.clock }).then((q) => ({ q }), (e) => ({ e }));
      return { ...out, ...r };
    };
    const slow = await run(6_000);
    assert.equal(slow.e?.code, "SCAN_QUORUM_UNMET", "6 s + 375 ms + 6 s: the provider's 10 s deadline is spent on its primary");
    assert.match(slow.e.message, /scan head: 1 distinct provider\(s\) answered, 2 required; 1 RPC_RATE_LIMITED \(no answer\)/);
    assert.doesNotMatch(slow.e.message, /MISMATCH|NOT_CANONICAL|disagree/);
    assert.deepEqual(slow.waits, [375]);
    assert.deepEqual(slow.alphas[1].requests, [], "zero requests to the secondary: no chain-id check, no head read");
    const control = await run(2_000);
    assert.equal(control.q?.providers, 2, "2 s + 375 ms + 2 s: the secondary is asked inside the deadline");
    const second = control.starts.filter((s) => s.host === "u2.oneprovider.io" && s.method === "eth_getBlockByNumber");
    assert.deepEqual(second.map((s) => s.t), [4_375]);
  });

  it("pinned reads: one 20 s deadline per provider across its URLs (a fallback URL never restarts the backoff)", async () => {
    const pinned = (p) => p.call("eth_getBalance", [addr(1), PIN]);
    // the primary's 429s take 11 s each: 11 s + 375 ms + 11 s = 22.375 s, past the provider's 20 s deadline (before
    // round 3 the secondary then started a fresh 6-retry backoff at 22.375 s)
    const r = rig(2, (req, u) => (u.startsWith(ONE(1)) ? { ms: 11_000 } : null), isPin);
    const e = await pinned(r.rpc.providers[0]).then(() => null, (x) => x);
    assert.equal(e?.code, "RPC_ALL_ENDPOINTS_FAILED");
    assert.deepEqual(r.waits, [375]);
    assert.equal(e.rateLimited, true, "named: every URL of the provider gave RPC_RATE_LIMITED (no answer)");
    const firstPin = r.starts.find((s) => s.method === "eth_getBalance").t;
    assert.ok(r.starts.filter((s) => s.method === "eth_getBalance").every((s) => s.t <= firstPin + S.PINNED_READ_BACKOFF_MAX_MS));
    assert.deepEqual(r.starts.filter((x) => x.host === "u2.oneprovider.io"), [], "the secondary is not asked once the provider's deadline is spent");
    // control: the same 429s answered at once leave the secondary its share of the same deadline
    const r2 = rig(2, (req, u) => (u.startsWith(ONE(1)) ? { ms: 0 } : null), isPin);
    assert.equal(await pinned(r2.rpc.providers[0]), "0x0");
    assert.deepEqual(r2.starts.filter((x) => x.host === "u2.oneprovider.io" && x.method === "eth_getBalance").length, 1);
    // a bare client (one URL) keeps the documented "under 20 s per read" bound on a slow 429 too
    const r3 = rig(1, () => ({ ms: 3_000 }), isPin);
    const e3 = await pinned(r3.rpc.providers[0]).then(() => null, (x) => x);
    assert.equal(e3?.rateLimited, true);
    const t3 = r3.starts.filter((s) => s.method === "eth_getBalance").map((s) => s.t);
    assert.ok(t3.at(-1) - t3[0] <= S.PINNED_READ_BACKOFF_MAX_MS, `pinned starts ${t3}`);
  });

  it("property: random durations, 429s, Retry-After and 1-3 URLs per provider: no attempt starts after the provider's deadline; the outcome is an answer or a named no-answer, never a disagreement", async () => {
    let seed = 0x876c0de;
    const rnd = () => {
      seed = (seed + 0x6d2b79f5) | 0;
      let x = Math.imul(seed ^ (seed >>> 15), 1 | seed);
      x = (x + Math.imul(x ^ (x >>> 7), 61 | x)) ^ x;
      return ((x ^ (x >>> 14)) >>> 0) / 4294967296;
    };
    const pick = (xs) => xs[Math.floor(rnd() * xs.length)];
    const RETRY_AFTER = [undefined, undefined, 0, 1, 3, 7, 9, 11, 10_000_000];
    const plan = () => {
      const p429 = pick([0, 0.4, 0.8, 1]);
      return () => (rnd() < p429 ? { ms: Math.floor(rnd() * 6_000), retryAfter: pick(RETRY_AFTER) } : null);
    };
    let opened = 0;
    let unmet = 0;
    for (let trial = 0; trial < 150; trial++) {
      // head reads: the 10 s budget of the default 30 s gate
      const urls = 1 + Math.floor(rnd() * 3);
      const r = rig(urls, plan(), isHead);
      const out = await openScanQuorum(r.rpc, { chainId: CHAIN, nowMs: NOW_MS, maxHeadLagS: 30, clock: r.clock }).then((q) => ({ q }), (e) => ({ e }));
      const alphaStarts = r.starts.filter((s) => s.host.endsWith("oneprovider.io"));
      const t0 = alphaStarts.find((s) => s.method === "eth_getBlockByNumber").t;
      const late = alphaStarts.filter((s) => s.t >= t0 && s.t > t0 + S.SCAN_HEAD_BACKOFF_MAX_MS && (s.head || s.method === "eth_chainId"));
      assert.deepEqual(late, [], `trial ${trial} (${urls} URL(s)): a request started after the deadline ${t0 + S.SCAN_HEAD_BACKOFF_MAX_MS}`);
      if (out.q) {
        assert.equal(out.q.providers, 2, `trial ${trial}`);
        opened++;
      } else {
        assert.equal(out.e.code, "SCAN_QUORUM_UNMET", `trial ${trial}: ${out.e.code} ${out.e.message}`);
        assert.match(out.e.message, /1 RPC_RATE_LIMITED \(no answer\)/, `trial ${trial}`);
        assert.doesNotMatch(out.e.message, /MISMATCH|NOT_CANONICAL|disagree/);
        unmet++;
      }
      // pinned reads: the 20 s deadline per provider
      const p = rig(urls, plan(), isPin);
      const got = await p.rpc.providers[0].call("eth_getBalance", [addr(1), PIN]).then((v) => ({ v }), (e) => ({ e }));
      const pins = p.starts.filter((s) => s.method === "eth_getBalance");
      assert.ok(pins.every((s) => s.t <= pins[0].t + S.PINNED_READ_BACKOFF_MAX_MS), `trial ${trial} pinned: ${pins.map((s) => s.t)}`);
      assert.ok(p.starts.every((s) => s.t <= pins[0].t + S.PINNED_READ_BACKOFF_MAX_MS), `trial ${trial} pinned: no chain-id check past the deadline either`);
      if (got.e) {
        assert.equal(got.e.code, "RPC_ALL_ENDPOINTS_FAILED", `trial ${trial} pinned: ${got.e.message}`);
        assert.equal(got.e.rateLimited, true, `trial ${trial} pinned: named no-answer`);
      } else assert.equal(got.v, "0x0");
    }
    assert.ok(opened > 10 && unmet > 10, `both outcomes exercised: opened ${opened}, unmet ${unmet}`);
  });
});

describe("W69 free RPC round 4 (Codex REQUEST_CHANGES at 8df632b1): every request through one per-provider deadline gate", () => {
  const isHead = (req) => req.method === "eth_getBlockByNumber" && req.params[0] === "latest";
  const PIN = toQuantity(HEAD);
  const urlOf = (i, j, frag = "") => `https://u${j + 1}.p${i}prov.io/k${frag}`; // provider i (its own domain), URL j
  /**
   * `provs[i]` URLs for provider i, each its own registrable domain, on one virtual clock. `reply(req, i, j, t)` gives
   * null (answer) or { ms, status = 429, retryAfter }: a failure that takes `ms` to arrive. Every request that reaches
   * fetch is recorded (`starts`), and so is every request start the client's gate reports (`gated`).
   */
  function rig({ provs, retries = 0, reply, frag = () => "" }) {
    let t = 0;
    const clock = () => t;
    const fixtures = provs.flatMap((n, i) => Array.from({ length: n }, (_, j) => Object.assign(provider("alpha", { url: urlOf(i, j, frag(i, j)) }), { pi: i, uj: j })));
    const inner = fetchOver(fixtures);
    const starts = [];
    const gated = [];
    const waits = [];
    const fetchImpl = async (u, init) => {
      const req = JSON.parse(init.body);
      const f = fixtures.find((x) => new URL(x.url).host === new URL(u).host);
      starts.push({ p: f.pi, u: f.uj, method: req.method, head: isHead(req), t });
      const r = reply(req, f.pi, f.uj, t);
      if (r) {
        t += r.ms;
        const body = JSON.stringify({ jsonrpc: "2.0", id: req.id, error: { code: -32011, message: "request limit reached" } });
        return new Response(body, { status: r.status ?? 429, headers: r.retryAfter === undefined ? {} : { "retry-after": String(r.retryAfter) } });
      }
      if (req.method === "eth_getBalance") return new Response(JSON.stringify({ jsonrpc: "2.0", id: req.id, result: "0x0" }), { status: 200 });
      return inner(u, init);
    };
    const sleepImpl = async (ms) => void (waits.push(ms), (t += ms));
    const opts = { fetchImpl, retries, random: () => 0.5, sleepImpl, onRequestStart: (s) => gated.push(s), clientFactory: (u, o) => makeRpc(u, { ...o, now: clock }) };
    return { rpc: A.aaveV3Rpc(fixtures.map((f) => f.url), CHAIN, opts), clock, starts, gated, waits };
  }
  const settle = (p) => p.then((v) => ({ v }), (e) => ({ e }));

  it("Codex fixture (a): a fallback URL's chain-id retry never starts past the provider's deadline (head 10 s, pinned 20 s); controls answer", async () => {
    // provider 0: URL 1 answers its read with two slow 429s (the second asks Retry-After 1 s, past the deadline), so URL 2
    // becomes eligible just inside the deadline; its first chain-id check takes `chainMs` and answers HTTP 503
    const run = async ({ slowMs, chainMs, pinned }) => {
      const r = rig({
        provs: [2, 1], retries: 1, reply: (req, i, j) => {
          if (i !== 0) return null;
          if (j === 0 && (pinned ? req.method === "eth_getBalance" : isHead(req))) return { ms: slowMs, retryAfter: r.starts.filter((s) => s.p === 0 && s.u === 0 && s.method === req.method).length === 2 ? 1 : undefined };
          if (j === 1 && req.method === "eth_chainId" && r.starts.filter((s) => s.p === 0 && s.u === 1 && s.method === "eth_chainId").length === 1) return { ms: chainMs, status: 503 };
          return null;
        },
      });
      const out = pinned ? await settle(r.rpc.providers[0].call("eth_getBalance", [addr(1), PIN])) : await settle(openScanQuorum(r.rpc, { chainId: CHAIN, nowMs: NOW_MS, maxHeadLagS: 30, clock: r.clock }));
      return { ...out, r, deadline: pinned ? S.PINNED_READ_BACKOFF_MAX_MS : S.SCAN_HEAD_BACKOFF_MAX_MS };
    };
    for (const pinned of [false, true]) {
      // head: 4.5 s + 375 ms + 4.5 s = 9.375 s; pinned: 9.375 s + 375 ms + 9.375 s = 19.125 s. The 503 arrives 1 s later
      const slow = await run({ slowMs: pinned ? 9_375 : 4_500, chainMs: 1_000, pinned });
      const p0 = slow.r.starts.filter((s) => s.p === 0);
      const secondary = p0.filter((s) => s.u === 1).map((s) => `${s.method}@${s.t}`);
      assert.deepEqual(secondary, [`eth_chainId@${pinned ? 19_125 : 9_375}`], `${pinned ? "pinned" : "head"}: one chain-id check inside the deadline, no retry past it (${secondary})`);
      assert.ok(p0.every((s) => s.t <= slow.deadline), `${pinned ? "pinned" : "head"}: provider 0 starts ${p0.map((s) => s.t)}`);
      if (pinned) {
        assert.equal(slow.e?.code, "RPC_ALL_ENDPOINTS_FAILED");
        assert.equal(slow.e.rateLimited, true, "named: RPC_RATE_LIMITED on every URL of the provider (no answer)");
      } else {
        assert.equal(slow.e?.code, "SCAN_QUORUM_UNMET");
        assert.match(slow.e.message, /1 RPC_RATE_LIMITED \(no answer\)/);
        assert.doesNotMatch(slow.e.message, /MISMATCH|NOT_CANONICAL|disagree/);
      }
      // control: the 503 arrives at once, the chain-id retry and the read fit inside the deadline: answered
      const ok = await run({ slowMs: pinned ? 9_375 : 4_500, chainMs: 100, pinned });
      assert.ok(ok.v !== undefined, `${pinned ? "pinned" : "head"} control: ${ok.e?.code} ${ok.e?.message}`);
      assert.deepEqual(ok.r.starts.filter((s) => s.p === 0 && s.u === 1).map((s) => s.method), ["eth_chainId", "eth_chainId", pinned ? "eth_getBalance" : "eth_getBlockByNumber"]);
    }
  });

  it("Codex fixture (b): an explicit budget on the merged client is applied per provider; an independent provider is still asked", async () => {
    // provider 0: two 6 s 429s and a 375 ms wait spend ITS 10 s budget at 12.375 s; provider 1 then gets its own 10 s
    const r = rig({ provs: [1, 1], reply: (req, i) => (i === 0 && isHead(req) ? { ms: 6_000 } : null) });
    const out = await settle(S.getHead(r.rpc, { rateLimitBudget: { ms: 10_000 } }));
    assert.equal(out.e, undefined, `${out.e?.code} ${out.e?.message}`);
    assert.equal(out.v.number, HEAD);
    assert.deepEqual(r.waits, [375]);
    assert.deepEqual(r.starts.filter((s) => s.p === 1).map((s) => `${s.method}@${s.t}`), ["eth_chainId@12375", "eth_getBlockByNumber@12375"], "provider 1 asked after provider 0 spent its own budget");
    // the caller's budget object is a spec, never consumed: the same object gives the next read a full budget again
    const budget = { ms: 10_000 };
    const r2 = rig({ provs: [1, 1], reply: (req, i) => (i === 0 && isHead(req) ? { ms: 6_000 } : null) });
    await S.getHead(r2.rpc, { rateLimitBudget: budget });
    assert.deepEqual(Object.keys(budget), ["ms"], "the caller's budget is never written to");
  });

  it("structure: makeRpc calls fetch in exactly one place, right after requestGate; a scope of another provider is refused before any I/O", async () => {
    const src = fs.readFileSync(new URL("../../../evm_hidden_edges_bot/rpc_and_safety.mjs", import.meta.url), "utf8");
    const body = src.slice(src.indexOf("export function makeRpc("), src.indexOf("const HEX_ANY_RE"));
    assert.equal(body.match(/fetchImpl\(/g)?.length, 1, "one fetch call site in makeRpc");
    assert.match(body, /function send\(scope, body, why\) \{\n\s+requestGate\(scope, [^\n]+\n\s+return fetchImpl\(target, \{/);
    assert.equal(body.match(/\bsend\(/g).length, 2, "send is defined once and called once (by post)");
    let fetched = 0;
    const rpc = makeRpc("https://u1.p0prov.io/k", { fetchImpl: async () => void fetched++ });
    const e = await settle(rpc.call("eth_getBalance", [addr(1), PIN], { deadlineScope: S.deadlineScope(1_000, "p1prov.io") }));
    assert.equal(e.e?.code, "RPC_SCOPE_PROVIDER_MISMATCH");
    assert.equal(fetched, 0);
    assert.equal(rpc.provider, "p0prov.io");
  });

  it("property: 2-3 providers, 1-3 URLs each, random durations, 429s, 503s and Retry-After, with and without an explicit budget: no request starts after its provider's deadline, an independent provider is always asked unless its own budget is spent, outcomes are answers or named no-answers", async () => {
    let seed = 0x876d4;
    const rnd = () => {
      seed = (seed + 0x6d2b79f5) | 0;
      let x = Math.imul(seed ^ (seed >>> 15), 1 | seed);
      x = (x + Math.imul(x ^ (x >>> 7), 61 | x)) ^ x;
      return ((x ^ (x >>> 14)) >>> 0) / 4294967296;
    };
    const pick = (xs) => xs[Math.floor(rnd() * xs.length)];
    const RETRY_AFTER = [undefined, undefined, 0, 1, 3, 7, 9, 11, 10_000_000];
    const MODES = ["quorum", "head+budget", "head", "pinned", "pinned+budget", "logs+budget"];
    const seen = { answered: 0, noAnswer: 0, laterProviderAfterSpent: 0, gatedRefusals: 0 };
    const perMode = Object.fromEntries(MODES.map((m) => [m, 0]));
    for (let trial = 0; trial < 360; trial++) {
      const mode = MODES[trial % MODES.length];
      perMode[mode]++;
      const provs = Array.from({ length: 2 + (rnd() < 0.5 ? 1 : 0) }, () => 1 + Math.floor(rnd() * 3));
      const p429 = provs.map(() => pick([0, 0.4, 0.8, 1]));
      const p503 = provs.map(() => pick([0, 0, 0.3]));
      const budget = pick([3_000, 10_000, 20_000]);
      const touches = (req) => (mode === "quorum" ? req.method === "eth_chainId" || isHead(req) : true);
      const r = rig({
        provs, retries: pick([0, 1, 2]), frag: () => (mode === "logs+budget" ? "#maxLogRange=100" : ""),
        reply: (req, i) => {
          if (!touches(req)) return null;
          const u = rnd();
          if (u < p429[i]) return { ms: Math.floor(rnd() * 6_000), retryAfter: pick(RETRY_AFTER) };
          if (u < p429[i] + p503[i] * (1 - p429[i])) return { ms: Math.floor(rnd() * 3_000), status: 503 };
          return null;
        },
      });
      const read = {
        quorum: () => openScanQuorum(r.rpc, { chainId: CHAIN, nowMs: NOW_MS, maxHeadLagS: 30, clock: r.clock }),
        "head+budget": () => S.getHead(r.rpc, { rateLimitBudget: { ms: budget } }),
        head: () => S.getHead(r.rpc),
        pinned: () => r.rpc.call("eth_getBalance", [addr(1), PIN]),
        "pinned+budget": () => r.rpc.call("eth_getBalance", [addr(1), PIN], { rateLimitBudget: { ms: budget } }),
        "logs+budget": () => r.rpc.call("eth_getLogs", [{ address: D.pool, topics: [A.AAVE_V3_BORROW_TOPIC0], fromBlock: toQuantity(START), toBlock: toQuantity(START + 299n) }], { rateLimitBudget: { ms: budget } }),
      }[mode];
      const out = await settle(read());
      const tag = `trial ${trial} ${mode} provs ${provs} budget ${budget}`;
      const key = (i) => `p${i}prov.io`;
      // 1. every request that reached fetch started in the gate, in order, at the same time
      assert.equal(r.gated.length, r.starts.length, `${tag}: gate records vs fetches`);
      r.starts.forEach((s, k) => {
        assert.equal(r.gated[k].provider, key(s.p), `${tag}: request ${k} provider`);
        assert.equal(r.gated[k].method, s.method, `${tag}: request ${k} method`);
        assert.equal(r.gated[k].t, s.t, `${tag}: request ${k} start time`);
      });
      // 2. no request of any kind starts after its scope's deadline; a scope is one provider's, its deadline fixed by
      // its first request at the expected budget
      const msOf = { quorum: [S.SCAN_HEAD_BACKOFF_MAX_MS, S.PINNED_READ_BACKOFF_MAX_MS], "head+budget": [budget], head: [null], pinned: [S.PINNED_READ_BACKOFF_MAX_MS], "pinned+budget": [budget], "logs+budget": [budget] }[mode];
      const scopes = new Map();
      for (const g of r.gated) {
        assert.ok(g.deadlineAt === null || g.t <= g.deadlineAt, `${tag}: ${g.method} to ${g.url} started at ${g.t}, after its deadline ${g.deadlineAt}`);
        const s = scopes.get(g.scope) ?? scopes.set(g.scope, { provider: g.provider, first: g.t, deadlineAt: g.deadlineAt }).get(g.scope);
        assert.equal(g.provider, s.provider, `${tag}: scope ${g.scope} shared across providers`);
        assert.equal(g.deadlineAt, s.deadlineAt, `${tag}: scope ${g.scope} deadline moved`);
      }
      for (const s of scopes.values()) assert.ok(msOf.includes(s.deadlineAt === null ? null : s.deadlineAt - s.first), `${tag}: scope budget ${s.deadlineAt - s.first} not in ${msOf}`);
      // 3. the same at the fetch level (one read per trial outside the quorum): per provider, first start + budget
      if (mode !== "quorum" && msOf[0] !== null) {
        provs.forEach((_, i) => {
          const ts = r.starts.filter((s) => s.p === i).map((s) => s.t);
          assert.ok(ts.every((t) => t <= ts[0] + msOf[0]), `${tag}: provider ${i} starts ${ts} past ${ts[0]} + ${msOf[0]}`);
        });
      }
      // 4. an independent provider is always asked unless its own budget is spent: in the quorum every provider is
      // asked; on the merged client a read that found no answer asked every provider (each gave its own no-answer)
      const asked = provs.map((_, i) => r.starts.some((s) => s.p === i));
      if (mode === "quorum" || out.e) assert.ok(asked.every(Boolean), `${tag}: providers asked ${asked} (${out.e?.code ?? "answered"})`);
      for (let i = 1; i < provs.length; i++) {
        const first0 = r.starts.find((s) => s.p === 0)?.t;
        const firstI = r.starts.find((s) => s.p === i)?.t;
        if (msOf[0] !== null && mode !== "quorum" && first0 !== undefined && firstI !== undefined && firstI > first0 + msOf[0]) seen.laterProviderAfterSpent++;
      }
      // 5. outcomes: an answer, or a named no-answer; never a disagreement
      if (out.e) {
        seen.noAnswer++;
        assert.doesNotMatch(`${out.e.code} ${out.e.message}`, /MISMATCH|NOT_CANONICAL|disagree|WRONG_CHAIN|UNATTESTED|SCOPE/, tag);
        assert.equal(out.e.code, mode === "quorum" ? "SCAN_QUORUM_UNMET" : "RPC_ALL_ENDPOINTS_FAILED", `${tag}: ${out.e.code} ${out.e.message}`);
        if (mode !== "quorum" && msOf[0] !== null && p503.every((x) => x === 0)) assert.equal(out.e.rateLimited, true, `${tag}: only 429s: RPC_RATE_LIMITED on every URL`);
        if (/budget-exhausted|backoff deadline is spent/.test(out.e.message)) seen.gatedRefusals++;
      } else {
        seen.answered++;
        if (mode === "quorum") assert.ok(out.v.providers >= 2, tag);
        else if (mode.startsWith("head")) assert.equal(out.v.number, HEAD, tag);
        else if (mode.startsWith("pinned")) assert.equal(out.v, "0x0", tag);
        else assert.equal(out.v.length, BORROWERS.filter((b) => b.block <= START + 299n).length, `${tag}: every page joined`);
      }
    }
    assert.ok(seen.answered > 40 && seen.noAnswer > 40, `both outcomes: ${JSON.stringify(seen)}`);
    assert.ok(seen.laterProviderAfterSpent > 5, `an independent provider asked after another spent its budget: ${JSON.stringify(seen)}`);
    assert.ok(seen.gatedRefusals > 5, `the gate refused requests: ${JSON.stringify(seen)}`);
  });
});
