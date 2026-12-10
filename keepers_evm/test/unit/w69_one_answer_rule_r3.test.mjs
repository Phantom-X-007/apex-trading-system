// #847 round 3 (Codex REQUEST_CHANGES at e4c747b5), lane-b. Offline only. The ONE answer rule, verbatim:
//   "A well-formed JSON-RPC response for the request id — a result or an error object with integer code and string
//    message — is an ANSWER at any HTTP status, and all answers must agree. NO ANSWER is the closed list the shared
//    transport classifies as such (network failure, timeout, non-JSON-RPC bodies, RATE_LIMIT / ARCHIVE / LOG_RANGE
//    shapes, a refused pin hash, a failed pin confirmation). A no-answer provider is simply absent; at least two distinct
//    providers must still give agreeing answers."
// Rounds 1-2 assumed each call site opts into the rule; round 3 removes the option. Here:
//   A. model / property test: classifyLogReadOutcome (ONE function: per-endpoint outcomes + pin confirmation -> a
//      provider's log-read outcome) and quorumBorrowLogs, against an independent reference, over random combinations;
//   B. the Aave v3 scan through the production transport (aaveV3Rpc = makeFailoverRpc + makeRpc over a fixture fetch):
//      finding 1 (pinned state: a third provider's HTTP 503 JSON-RPC error), finding 2 (the historical anchor vote),
//      finding 3 (a range limit never vetoes two confirmed, agreeing log lists), each with its controls.
// (Compound v3: keepers_evm/test/unit/w69_compound_v3_borrower_scan.test.mjs "#847 r3"; Morpho Blue and the Morpho
// pre-liquidation watcher: evm_hidden_edges_bot/test/unit/w69_one_answer_rule_r3.test.mjs.)
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { after, before, describe, it } from "node:test";

import * as A from "../../aave_v3_borrower_scan.mjs";
import { borrowersForMarket, loadBorrowerIndex, quorumBorrowLogs } from "../../../evm_hidden_edges_bot/morpho_borrower_indexer.mjs";
import * as S from "../../../evm_hidden_edges_bot/rpc_and_safety.mjs";

const { FN_AGGREGATE3, MULTICALL3_ADDRESS, RpcAnswerError, RpcMalformedReplyError, RpcNoAnswerError, SafetyError, abiDecode, abiEncode, classifyLogReadOutcome, defineFn, makeFailoverRpc, makeRpc, toQuantity } = S;

// =====================================================================================================================
// A. classifyLogReadOutcome + quorumBorrowLogs vs an independent reference
// =====================================================================================================================
/** Real transport outcomes, produced once by the real makeRpc / makeFailoverRpc (never hand-built look-alikes). */
const REAL = {};
const jsonReply = (status, body) => new Response(typeof body === "string" ? body : JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
before(async () => {
  const settle = (p) => p.then(() => null, (e) => e);
  const range35 = async (_u, init) => jsonReply(400, { jsonrpc: "2.0", id: JSON.parse(init.body).id, error: { code: 35, message: "ranges over 100 blocks are not supported on free plan" } });
  // the endpoint refuses even its minimum page: LOG_RANGE_REFUSED, and the failover wrapper around it
  REAL.LOG_RANGE_REFUSED = await settle(makeRpc("https://rpc.r35.invalid/k", { fetchImpl: range35, retries: 0 }).call("eth_getLogs", [{ fromBlock: "0x0", toBlock: "0x13" }]));
  REAL.WRAPPED_LOG_RANGE_REFUSED = await settle(makeFailoverRpc(["https://rpc.r35.invalid/k"], { fetchImpl: range35, retries: 0 }).call("eth_getLogs", [{ fromBlock: "0x0", toBlock: "0x13" }]));
  const big = async (_u, init) => jsonReply(200, { jsonrpc: "2.0", id: JSON.parse(init.body).id, result: [{ data: `0x${"00".repeat(4096)}` }] });
  REAL.TOO_LARGE = await settle(makeRpc("https://rpc.big.invalid/k", { fetchImpl: big, retries: 0, maxResponseBytes: 1024 }).call("eth_getLogs", [{ fromBlock: "0x0", toBlock: "0x13" }]));
  const empty = async (_u, init) => jsonReply(200, { jsonrpc: "2.0", id: JSON.parse(init.body).id, result: [] });
  REAL.PAGES_EXCEEDED = await settle(makeRpc("https://rpc.pages.invalid/k#maxLogRange=10", { fetchImpl: empty, retries: 0 }).call("eth_getLogs", [{ fromBlock: "0x0", toBlock: toQuantity(5_000n) }]));
  const status = (s, error) => async (_u, init) => jsonReply(s, { jsonrpc: "2.0", id: JSON.parse(init.body).id, error });
  REAL.ANSWER503 = await settle(makeRpc("https://rpc.e503.invalid/k", { fetchImpl: status(503, { code: -32010, message: "fixture provider diagnostic" }), retries: 0 }).call("eth_getLogs", [{ fromBlock: "0x0", toBlock: "0x13" }]));
  REAL.ANSWER200 = await settle(makeRpc("https://rpc.e200.invalid/k", { fetchImpl: status(200, { code: -32010, message: "fixture provider diagnostic" }), retries: 0 }).call("eth_getLogs", [{ fromBlock: "0x0", toBlock: "0x13" }]));
  REAL.HTTP503 = await settle(makeRpc("https://rpc.h503.invalid/k", { fetchImpl: async () => new Response("<html>bad gateway</html>", { status: 503 }), retries: 0 }).call("eth_getLogs", [{ fromBlock: "0x0", toBlock: "0x13" }]));
  REAL.ARCHIVE = await settle(makeRpc("https://rpc.arc.invalid/k", { fetchImpl: status(403, { code: -32602, message: "Archive requests require a personal token" }), retries: 0 }).call("eth_getLogs", [{ fromBlock: "0x0", toBlock: "0x13" }]));
  REAL.NETWORK = await settle(makeRpc("https://rpc.net.invalid/k", { fetchImpl: async () => { throw new TypeError("fetch failed"); }, retries: 0 }).call("eth_getLogs", [{ fromBlock: "0x0", toBlock: "0x13" }]));
  for (const [k, v] of Object.entries(REAL)) assert.ok(v instanceof Error, `${k}: the fixture produced a failure`);
});

// the reference's closed lists, written from the rule text (not from the code under test)
const NO_ANSWER_LABELS = new Set(["LOG_RANGE_REFUSED", "ARCHIVE", "NETWORK", "HTTP503", "TIMEOUT", "RATE_LIMITED", "PIN_REFUSED"]);
const RANGE_LABELS = new Set(["TOO_LARGE", "PAGES_EXCEEDED", "RANGE_ANSWER"]);
const ANSWER_LABELS = new Set(["ANSWER503", "ANSWER200", "MALFORMED_REPLY", "RPC_MALFORMED", "UNTYPED"]);
const LABELS = [...NO_ANSWER_LABELS, ...RANGE_LABELS, ...ANSWER_LABELS];
function errorOf(label) {
  if (REAL[label]) return REAL[label];
  if (label === "TIMEOUT") return new RpcNoAnswerError("RPC request failed: timeout", "TIMEOUT");
  if (label === "RATE_LIMITED") return new RpcNoAnswerError("RPC HTTP 429 (RPC_RATE_LIMITED)", "RATE_LIMITED", { code: "RPC_RATE_LIMITED", httpStatus: 429, final: true });
  if (label === "PIN_REFUSED") return new RpcAnswerError("header not found", -32000, undefined, { rpcError: { code: -32000, message: "header not found" }, httpStatus: 200 });
  if (label === "RANGE_ANSWER") return new RpcAnswerError("query returned more than 10000 results", -32005, undefined, { rpcError: { code: -32005, message: "query returned more than 10000 results" }, httpStatus: 200 });
  if (label === "MALFORMED_REPLY") return new RpcMalformedReplyError("RPC response id mismatch");
  if (label === "RPC_MALFORMED") return new SafetyError("RPC_MALFORMED", "eth_getLogs page is not an array");
  if (label === "UNTYPED") return new Error("boom");
  throw new Error(`no fixture for ${label}`);
}
/** One provider's outcome: { ok, result } or an error thrown directly / wrapped by the failover client around its endpoints. */
function outcomeOf(p) {
  if (p.ok) return { ok: true, result: p.result };
  const errs = p.endpoints.map(errorOf);
  const error = p.wrapped ? Object.assign(new SafetyError("RPC_ALL_ENDPOINTS_FAILED", `${errs.length} endpoint(s) failed`), { causes: errs }) : errs[0];
  return { ok: false, error };
}
/** Independent reference of one provider's log-read outcome. */
function refProvider(p) {
  if (p.pin === false) return "NO_ANSWER";
  if (p.ok) return "LOGS";
  if (p.endpoints.some((l) => ANSWER_LABELS.has(l))) return "ERROR_ANSWER";
  if (p.endpoints.some((l) => RANGE_LABELS.has(l))) return "RANGE_LIMIT";
  return "NO_ANSWER";
}
/** Independent reference of the quorum over 2-3 providers (identity parse; distinct provider names). */
function refQuorum(ps) {
  const kinds = ps.map(refProvider);
  const top = ps.findIndex((p, i) => kinds[i] === "ERROR_ANSWER" && !p.wrapped && p.endpoints[0] === "RPC_MALFORMED");
  if (top >= 0) return "RPC_MALFORMED";
  if (kinds.includes("ERROR_ANSWER")) return "DISCOVERY_BEHIND";
  const lists = ps.filter((_, i) => kinds[i] === "LOGS").map((p) => p.result.join(","));
  if (lists.length >= 2) return lists.every((l) => l === lists[0]) ? `LOGS:${lists[0]}` : "DISCOVERY_BEHIND";
  const r = ps.findIndex((_, i) => kinds[i] === "RANGE_LIMIT");
  if (r >= 0) return `RANGE:${ps[r].rangeCode}`;
  return "DISCOVERY_BEHIND";
}
function rng(seed) {
  let x = seed >>> 0 || 1;
  const next = () => ((x ^= x << 13), (x ^= x >>> 17), (x ^= x << 5), (x >>> 0) / 2 ** 32);
  return { next, int: (lo, hi) => lo + Math.floor(next() * (hi - lo + 1)), pick: (xs) => xs[Math.floor(next() * xs.length)] };
}
function randomProvider(r) {
  const pin = r.next() < 0.2 ? false : r.next() < 0.5 ? true : undefined;
  if (r.next() < 0.4) return { ok: true, result: [r.next() < 0.85 ? "a" : "b"], pin };
  const n = r.int(1, 3);
  const endpoints = Array.from({ length: n }, () => r.pick(LABELS));
  const wrapped = n > 1 || r.next() < 0.5;
  return { ok: false, endpoints: wrapped ? endpoints : [endpoints[0]], wrapped, pin };
}

describe("#847 r3 finding 3: ONE function decides a provider's log-read outcome (per-endpoint outcomes + pin confirmation)", () => {
  it("the real transport outcomes: LOG_RANGE_REFUSED (and its failover wrapper) is a closed-list NO_ANSWER, never an ANSWER or a range to halve", () => {
    const e = REAL.LOG_RANGE_REFUSED;
    assert.equal(e.code, "LOG_RANGE_REFUSED", "the code callers and status files already know");
    assert.ok(e instanceof RpcNoAnswerError && e.noAnswer === "LOG_RANGE_LIMIT", "typed: the classifier reads the type, never the text");
    assert.equal(S.isLogRangeLimitError(e), false, "the endpoint refused even its minimum page: halving cannot help");
    const w = REAL.WRAPPED_LOG_RANGE_REFUSED;
    assert.equal(w.code, "RPC_ALL_ENDPOINTS_FAILED");
    assert.deepEqual(S.classifyProviderOutcome({ ok: false, error: w }), { kind: "NO_ANSWER", reason: "ALL_ENDPOINTS" }, "Codex 3a: was ANSWER at e4c747b5");
    assert.equal(classifyLogReadOutcome({ ok: false, error: w }).kind, "NO_ANSWER");
    assert.equal(classifyLogReadOutcome({ ok: false, error: REAL.TOO_LARGE }).kind, "RANGE_LIMIT");
    assert.deepEqual(classifyLogReadOutcome({ ok: false, error: REAL.TOO_LARGE, pinConfirmed: false }), { kind: "NO_ANSWER", reason: "PIN_UNCONFIRMED" }, "Codex 3b: the pin first, whatever else it returned");
    assert.equal(classifyLogReadOutcome({ ok: false, error: REAL.ANSWER503 }).kind, "ERROR_ANSWER", "a well-formed error at HTTP 503 is an answer");
    assert.equal(classifyLogReadOutcome({ ok: true, result: [], pinConfirmed: false }).kind, "NO_ANSWER", "logs from an unconfirmed provider are absent");
  });

  it("property: 4,000 random providers (results, 1-3 endpoints of every outcome kind, wrapped or not, pin confirmed / failed / not asked) match the reference", () => {
    const r = rng(0x847_3a);
    const tally = new Map();
    for (let n = 0; n < 4_000; n++) {
      const p = randomProvider(r);
      const want = refProvider(p);
      const got = classifyLogReadOutcome({ ...outcomeOf(p), ...(p.pin === undefined ? {} : { pinConfirmed: p.pin }) });
      assert.equal(got.kind, want, JSON.stringify({ n, p }));
      if (want === "LOGS") assert.deepEqual(got.value, p.result);
      tally.set(want, (tally.get(want) ?? 0) + 1);
    }
    for (const k of ["LOGS", "ERROR_ANSWER", "RANGE_LIMIT", "NO_ANSWER"]) assert.ok((tally.get(k) ?? 0) >= 200, JSON.stringify([...tally]));
  });

  it("property: 3,000 random 2-3 provider quorums through quorumBorrowLogs match the reference (a range limit or a no-answer never vetoes two agreeing lists)", async () => {
    const r = rng(0x847_3b);
    const tally = new Map();
    for (let n = 0; n < 3_000; n++) {
      const ps = Array.from({ length: r.int(2, 3) }, () => randomProvider(r));
      const providers = ps.map((p, i) => {
        const o = outcomeOf(p);
        p.rangeCode = o.ok ? null : (o.error.code === "RPC_ALL_ENDPOINTS_FAILED" ? o.error.causes : [o.error]).find((e) => S.isLogRangeLimitError(e))?.code ?? null;
        if (p.rangeCode === null && !o.ok) p.rangeCode = "?";
        // (#847 r3 pre-review: quorumBorrowLogs has no witness-less mode; "not asked" (pin undefined) is a confirmation that holds)
        const witness = { pinned: async () => { if (p.pin === false) throw new Error("pin refused"); }, reconfirm: async () => true };
        return { provider: `p${i}.invalid`, call: async () => { if (o.ok) return o.result; throw o.error; }, ...witness };
      });
      const want = refQuorum(ps);
      let got;
      try {
        const agreed = await quorumBorrowLogs(providers, {}, (raw) => new Map([[1n, new Set(raw)]])); // (canonical sightings)
        got = `LOGS:${[...agreed.get(1n)].join(",")}`;
      } catch (e) {
        got = e.code === "DISCOVERY_BEHIND" || e.code === "RPC_MALFORMED" ? e.code : `RANGE:${e.code}`;
      }
      // (a RANGE verdict's code is that of the first range-limited endpoint; the reference names it the same way)
      if (want.startsWith("RANGE:")) assert.ok(got.startsWith("RANGE:"), JSON.stringify({ n, ps, got, want }));
      else assert.equal(got, want, JSON.stringify({ n, ps }));
      const k = want.split(":")[0];
      tally.set(k, (tally.get(k) ?? 0) + 1);
    }
    for (const k of ["LOGS", "DISCOVERY_BEHIND", "RANGE"]) assert.ok((tally.get(k) ?? 0) >= 100, JSON.stringify([...tally]));
  });
});

// =====================================================================================================================
// B. The Aave v3 scan through the production transport
// =====================================================================================================================
const WAD = 10n ** 18n;
const addr = (n) => `0x${BigInt(n).toString(16).padStart(40, "0")}`;
const word = (a) => `0x${"0".repeat(24)}${a.slice(2)}`;
const NOW_MS = 1_800_000_000_000;
const NOW_S = BigInt(NOW_MS / 1000);
const CHAIN = 8453;
const D = A.AAVE_V3_DEPLOYMENTS[CHAIN];
const START = D.startBlock + 1_000_000n;
const HEAD = START + 9_999n; // one 10,000-block index chunk
const BORROWERS = Array.from({ length: 12 }, (_, i) => ({ who: addr(0x2000 + i), block: START + BigInt(i) * 800n + 7n }));
const ALL = BORROWERS.map((b) => b.who).sort();
const HEALTHY = [30_000n * 10n ** 8n, 10_000n * 10n ** 8n, 0n, 8_000n, 7_500n, 2n * WAD];
const MC3_VIEWS = new Map(["getChainId()", "getBlockNumber()", "getCurrentBlockTimestamp()", "getBasefee()"].map((sig) => [defineFn(sig, [], ["uint256"]).selector.toLowerCase(), sig]));
const URLS = ["https://rpc.alpha.invalid/k", "https://rpc.beta.invalid/k", "https://rpc.gamma.invalid/k"];
const DIAG = { code: -32010, message: "fixture provider diagnostic" };
const hashAt = (b) => `0x${b.toString(16).padStart(64, "0")}`;
const tsOf = (b) => NOW_S - (HEAD - b) * 2n; // absolute: a block keeps its timestamp when the head moves

const tmp = [];
after(() => tmp.forEach((d) => fs.rmSync(d, { recursive: true, force: true })));
const tmpDir = () => {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), "w69-r3-aave-"));
  tmp.push(d);
  return d;
};

/**
 * One provider behind HTTP. `p.head` moves; `p.mode` (all optional) makes it misbehave:
 *   down        every request fails at the network (no reply);
 *   state503    a pinned STATE batch (more than the 4 Multicall3 header views) -> HTTP 503 + a well-formed error
 *               { code: -32010, message: "fixture provider diagnostic" } (Codex finding 1);
 *   pinRefused  every pinned eth_call -> HTTP 200 -32000 "header not found" (a genuine pin-hash refusal);
 *   refuseConfirm  only its header-only pinned batches (pin confirmations) -> "header not found";
 *   anchor503   a historical eth_getBlockByNumber (a number, not "latest") -> HTTP 503 + the same error (finding 2);
 *   anchorHash  a historical eth_getBlockByNumber names another hash (finding 2);
 *   range35     every eth_getLogs -> HTTP 400 code 35 "ranges over 100 blocks are not supported on free plan" (3a);
 *   tooLarge    every eth_getLogs -> a reply over the 2 MiB cap (3b).
 */
function provider(url) {
  const p = { url, head: HEAD, mode: {}, logs: 0, confirmations: 0 };
  const ok = (id, result) => ({ status: 200, body: { jsonrpc: "2.0", id, result } });
  const err = (status, id, error) => ({ status, body: { jsonrpc: "2.0", id, error } });
  p.handle = (req) => {
    const { id, method, params } = req;
    const m = p.mode;
    if (method === "eth_chainId") return ok(id, toQuantity(BigInt(CHAIN)));
    if (method === "eth_getBlockByNumber") {
      const latest = params[0] === "latest";
      if (!latest && m.anchor503) return err(503, id, DIAG);
      const b = latest ? p.head : BigInt(params[0]);
      if (b > p.head) return ok(id, null);
      return ok(id, { number: toQuantity(b), hash: !latest && m.anchorHash ? `0x${"ee".repeat(32)}` : hashAt(b), timestamp: toQuantity(tsOf(b)), baseFeePerGas: "0x7" });
    }
    if (method === "eth_getLogs") {
      p.logs++;
      if (m.range35) return err(400, id, { code: 35, message: "ranges over 100 blocks are not supported on free plan" });
      if (m.tooLarge) return { status: 200, raw: `{"jsonrpc":"2.0","id":${id},"result":[{"data":"0x${"00".repeat(A.AAVE_V3_MAX_RPC_RESPONSE_BYTES)}"}]}` };
      const [from, to] = [BigInt(params[0].fromBlock), BigInt(params[0].toBlock)];
      return ok(id, BORROWERS.filter((e) => e.block >= from && e.block <= to)
        .map((e) => ({ address: D.pool, topics: [A.AAVE_V3_BORROW_TOPIC0, word(addr(0xaaa1)), word(e.who), word(addr(0))], blockNumber: toQuantity(e.block), data: "0x" })));
    }
    if (method === "eth_call") {
      const at = BigInt(params[1]?.blockHash ?? "0x0");
      const [calls] = abiDecode(FN_AGGREGATE3.inTypes, `0x${params[0].data.slice(10)}`);
      const headerOnly = calls.length === MC3_VIEWS.size;
      if (headerOnly) p.confirmations++;
      if (m.pinRefused || (headerOnly && m.refuseConfirm) || at > p.head || at < p.head - 5n) return err(200, id, { code: -32000, message: "header not found" });
      if (!headerOnly && m.state503) return err(503, id, DIAG);
      return ok(id, abiEncode(FN_AGGREGATE3.outTypes, [calls.map(([target, , cd]) => {
        const view = String(target).toLowerCase() === MULTICALL3_ADDRESS ? MC3_VIEWS.get(cd.slice(0, 10).toLowerCase()) : null;
        if (view) return [true, abiEncode(["uint256"], [view === "getChainId()" ? BigInt(CHAIN) : view === "getBlockNumber()" ? at : view === "getBasefee()" ? 7n : tsOf(at)])];
        return [true, abiEncode(["uint256", "uint256", "uint256", "uint256", "uint256", "uint256"], HEALTHY)];
      })]));
    }
    return err(200, id, { code: -32601, message: `unexpected ${method}` });
  };
  return p;
}
/** fetch over the providers by host; a `down` provider fails at the network. */
function fetchOver(ps) {
  return async (url, init) => {
    const p = ps.find((x) => new URL(x.url).host === new URL(url).host);
    if (p.mode.down) throw new TypeError("fetch failed");
    const r = p.handle(JSON.parse(init.body));
    return new Response(r.raw ?? JSON.stringify(r.body), { status: r.status, headers: { "content-type": "application/json" } });
  };
}
/** The Aave discovery source over three providers on the production transport (aaveV3Rpc: 2 MiB cap, real makeRpc). */
function aaveSource(ps) {
  const rpc = A.aaveV3Rpc(ps.map((p) => p.url), CHAIN, { fetchImpl: fetchOver(ps), retries: 0 });
  const dir = tmpDir();
  const env = { KEEPER_AAVE_V3_DISCOVERY: "1", KEEPER_AAVE_V3_CHAINS: String(CHAIN), KEEPER_AAVE_V3_RPC_URLS_8453: "x", KEEPER_AAVE_V3_START_BLOCK_8453: String(START), KEEPER_AAVE_V3_INDEX_EVERY_S: "1" };
  const src = A.createAaveV3DiscoverySource(A.aaveV3DiscoveryConfig(env, { stateDir: dir, rpcFactory: () => rpc }));
  const file = path.join(dir, `aave_v3_borrowers_${CHAIN}.json`);
  const stored = () => (fs.existsSync(file) ? borrowersForMarket(loadBorrowerIndex(file, { chainId: CHAIN, morpho: D.pool }), A.ALL_RESERVES_MARKET) : []);
  const cycle = async (nowMs) => {
    const c = (await src({ nowMs })).chains[0];
    await src.indexing();
    return c;
  };
  return { src, cycle, stored };
}
const three = () => URLS.map(provider);

describe("#847 r3 finding 1: Aave v3 pinned state — a third provider's HTTP 503 JSON-RPC error answer refuses (the shared reader has no lenient mode)", () => {
  async function indexedThen(setMode) {
    const ps = three();
    const { cycle, stored } = aaveSource(ps);
    await cycle(NOW_MS); // index everything (all honest)
    assert.deepEqual(stored(), ALL);
    setMode(ps[2].mode);
    return cycle(NOW_MS + 1_000);
  }
  it("Codex fixture: two matching pinned batches + a third HTTP 503 {code:-32010} -> SCAN_STATE_MISMATCH, no candidates (was OK at e4c747b5)", async () => {
    const c = await indexedThen((m) => { m.state503 = true; });
    assert.equal(c.status, "SCAN_STATE_MISMATCH", c.error);
    assert.deepEqual(c.candidates, []);
  });
  it("control: the third provider down at the network -> absent, the two agreeing providers scan (OK)", async () => {
    const c = await indexedThen((m) => { m.down = true; });
    assert.equal(c.status, "OK", c.error);
    assert.equal(c.scanned, BORROWERS.length);
  });
  it("control: the third provider genuinely refuses the pin hash -> absent, the two agreeing providers scan (OK)", async () => {
    const c = await indexedThen((m) => { m.pinRefused = true; });
    assert.equal(c.status, "OK", c.error);
    assert.equal(c.scanned, BORROWERS.length);
  });
});

describe("#847 r3 finding 2: Aave v3 historical anchor vote is the shared anchorsOnPinnedChain (Compound's)", () => {
  /** Index at HEAD (anchor = HEAD), then every provider's head moves one block: the anchor vote is due on cycle 2. */
  async function anchoredThen(setMode) {
    const ps = three();
    const { cycle } = aaveSource(ps);
    const first = await cycle(NOW_MS);
    assert.equal(first.index, null, "cycle 1 only starts the index");
    for (const p of ps) p.head = HEAD + 1n;
    setMode(ps[2].mode);
    return cycle(NOW_MS + 1_000);
  }
  it("a confirmed third provider answers the anchor read with an HTTP 503 JSON-RPC error -> CURSOR_ANSWER_MISMATCH, no candidates (was OK at e4c747b5)", async () => {
    const c = await anchoredThen((m) => { m.anchor503 = true; });
    assert.equal(c.status, "CURSOR_ANSWER_MISMATCH", c.error);
    assert.deepEqual(c.candidates, []);
  });
  it("a third provider names another anchor hash but fails every pin confirmation -> absent: OK (was REORG_BELOW_CURSOR at e4c747b5)", async () => {
    const c = await anchoredThen((m) => { m.anchorHash = true; m.refuseConfirm = true; });
    assert.equal(c.status, "OK", c.error);
    assert.equal(c.scanned, BORROWERS.length);
  });
  it("a CONFIRMED third provider names another anchor hash -> REORG_BELOW_CURSOR (a confirmed answer that disagrees)", async () => {
    const c = await anchoredThen((m) => { m.anchorHash = true; });
    assert.equal(c.status, "REORG_BELOW_CURSOR", c.error);
    assert.deepEqual(c.candidates, []);
  });
  it("control: the third provider down at the network -> absent: OK", async () => {
    const c = await anchoredThen((m) => { m.down = true; });
    assert.equal(c.status, "OK", c.error);
  });
  it("the Aave scan keeps no anchor vote of its own (the lenient cursorOnChain is gone)", () => {
    assert.equal("cursorOnChain" in A, false);
  });
});

describe("#847 r3 finding 3: Aave v3 log quorum — a range limit never vetoes two confirmed, agreeing log lists (production transport)", () => {
  async function indexWith(setMode) {
    const ps = three();
    setMode(ps[2].mode);
    const { cycle, stored } = aaveSource(ps);
    await cycle(NOW_MS);
    const c = await cycle(NOW_MS + 1_000);
    return { c, stored: stored(), ps };
  }
  it("3a: the third provider always answers HTTP 400 code 35 (every endpoint a closed-list no-answer) -> the window advances on the two agreeing providers (was DISCOVERY_BEHIND)", async () => {
    const { c, stored, ps } = await indexWith((m) => { m.range35 = true; });
    assert.equal(c.index.status, "OK", c.index.error);
    assert.equal(c.index.lastIndexedBlock, HEAD, "the cursor moved to the pin");
    assert.deepEqual(stored, ALL);
    assert.ok(ps[2].logs > 0, "the third provider was asked");
  });
  it("3b: the third provider exceeds the response cap AND fails its pin confirmation -> absent; the window advances (was RANGE_LIMIT_AT_FLOOR)", async () => {
    const { c, stored } = await indexWith((m) => { m.tooLarge = true; m.refuseConfirm = true; });
    assert.equal(c.index.status, "OK", c.index.error);
    assert.equal(c.index.lastIndexedBlock, HEAD);
    assert.deepEqual(stored, ALL);
  });
  it("a confirmed third provider over the response cap with two agreeing providers -> absent; the window advances", async () => {
    const { c, stored } = await indexWith((m) => { m.tooLarge = true; });
    assert.equal(c.index.status, "OK", c.index.error);
    assert.deepEqual(stored, ALL);
  });
  it("control: the third provider down at the network -> the window advances", async () => {
    const { c, stored } = await indexWith((m) => { m.down = true; });
    assert.equal(c.index.status, "OK", c.index.error);
    assert.deepEqual(stored, ALL);
  });
  it("range reduction still applies when the providers left cannot form the quorum: two providers, one over the cap -> halved to the floor, cursor held", async () => {
    const ps = URLS.slice(0, 2).map(provider);
    ps[1].mode.tooLarge = true;
    const { cycle, stored } = aaveSource(ps);
    await cycle(NOW_MS);
    const c = await cycle(NOW_MS + 1_000);
    assert.equal(c.index.status, "RANGE_LIMIT_AT_FLOOR", c.index.error);
    assert.equal(c.index.lastIndexedBlock ?? null, null);
    assert.deepEqual(stored(), []);
    assert.ok(ps[1].logs >= 2, "the span was halved and asked again");
  });
  it("a confirmed third provider's HTTP 503 JSON-RPC error on the log read still holds the window (an answer never outvoted)", async () => {
    const ps = three();
    const handle = ps[2].handle;
    ps[2].handle = (req) => (req.method === "eth_getLogs" ? { status: 503, body: { jsonrpc: "2.0", id: req.id, error: DIAG } } : handle(req));
    const { cycle, stored } = aaveSource(ps);
    await cycle(NOW_MS);
    const c = await cycle(NOW_MS + 1_000);
    assert.equal(c.index.status, "DISCOVERY_BEHIND");
    assert.deepEqual(stored(), []);
  });
});
