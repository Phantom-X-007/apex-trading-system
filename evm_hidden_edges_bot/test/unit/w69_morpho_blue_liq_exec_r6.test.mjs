// W69 (lane-b) #842 round 6 (Codex REQUEST_CHANGES at aeef8f09). Offline: mocks and a 127.0.0.1 HTTP server only;
// nothing signs or sends.
//   Rounds 4 and 5 shared one assumption: "the non-2xx path can be a second, lighter code path next to the 2xx path".
//   Round 4 dropped valid JSON-RPC errors on non-2xx; round 5 accepted them but skipped the 2xx path's envelope checks
//   and its byte accounting. Round 6 removes the second path: ONE pure classifier (classifyHttpReply) for every status;
//   makeRpc's transport only reads bytes and maps the verdict.
//   A  the two paths diverged at aeef8f09: the same bytes at HTTP 200 and HTTP 500 were classified by different rules
//   B  pure matrix: status {200, 400, 429, 500, 502, 503} x 13 body classes vs an independent reference in this file
//   C  the same matrix through makeRpc over Node's real HTTP client against a loopback server
//   D  Codex's three loopback fixtures: malformed non-2xx error envelopes no longer veto two agreeing providers
//      (plus the round-4 replay: valid errors at any status still refuse the plan)
//   E  the byte cap at every status: the Aave v3 borrower indexer client (2 MiB budget, two pages, 2,400,098 bytes)
//      and the one-page 100-byte case refuse HTTP 500 exactly as HTTP 200
import assert from "node:assert/strict";
import fs from "node:fs";
import http from "node:http";
import path from "node:path";
import { after, before, describe, it } from "node:test";

import * as X from "../../morpho_blue_liq_exec.mjs";
import * as R from "../../hidden_edges_runner.mjs";
import * as S from "../../rpc_and_safety.mjs";
import * as AAVE from "../../../keepers_evm/aave_v3_borrower_scan.mjs";
import { encodeV3Error } from "../../../keepers_evm/executor_v3_encoder.mjs";
import {
  A, BW, CID, COLA, COLB, E18, HEAD, HOSTS, NOW_MS, SENDS, SEL, cand, cfgFor, cleanupTmp, node as baseNode, rpcOver, tmpDir, twoCycles,
} from "./morpho_blue_multi_market_fixture.mjs";

const { RpcAnswerError, RpcMalformedReplyError, RpcNoAnswerError, SafetyError, abiDecode, abiEncode, classifyProviderOutcome, createCircuitBreaker, makeRpc, toQuantity } = S;

// ---------------------------------------------------------------------------------------------------------------------
// The loopback server: every request a test client makes goes through Node's real fetch (undici) to 127.0.0.1, and the
// server answers with whatever the test's handler returns: { status, body, chunked }.
let server;
let port;
const handlers = new Map();
let nextKey = 1;
before(async () => {
  server = http.createServer((req, res) => {
    const chunks = [];
    req.on("data", (c) => chunks.push(c));
    req.on("end", async () => {
      const key = req.url.slice(1);
      const h = handlers.get(key);
      const out = h ? await h(JSON.parse(Buffer.concat(chunks).toString("utf8"))) : { status: 404, body: "" };
      res.statusCode = out.status;
      res.setHeader("content-type", "application/json");
      if (out.chunked && out.body.length > 1) {
        // no content-length: the transport finds the size by streaming
        const mid = Math.floor(out.body.length / 2);
        res.write(out.body.slice(0, mid));
        res.end(out.body.slice(mid));
      } else {
        res.setHeader("content-length", Buffer.byteLength(out.body, "utf8"));
        res.end(out.body);
      }
    });
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  port = server.address().port;
});
after(async () => {
  cleanupTmp();
  server.closeAllConnections?.();
  await new Promise((r) => server.close(r));
});
/** A fetch for makeRpc that sends the request through Node's real HTTP client to the loopback handler `h`. */
function loopbackFetch(h) {
  const key = String(nextKey++);
  handlers.set(key, h);
  return (_u, init) => fetch(`http://127.0.0.1:${port}/${key}`, init);
}
const J = (x) => JSON.stringify(x);

// ---------------------------------------------------------------------------------------------------------------------
// The body classes of the matrix. `cls`: which reference rule applies (written out below, independent of the code).
const NESTED = { code: -32000, message: "header not found", data: { originalError: { code: 3, message: "execution reverted", data: "0xdeadbeef" }, list: [1, { deep: null }] } };
const MAX = 600;
const BIG = `0x${"ab".repeat(1_000)}`; // a valid result reply of ~2 KB: over MAX
const BODY_CLASSES = [
  { name: "valid result", body: (id) => J({ jsonrpc: "2.0", id, result: "0x01" }), cls: "WELL_RESULT", result: "0x01" },
  { name: "valid error with nested data", body: (id) => J({ jsonrpc: "2.0", id, error: NESTED }), cls: "WELL_ERROR", error: NESTED },
  { name: "error: {}", body: (id) => J({ jsonrpc: "2.0", id, error: {} }), cls: "LAX_ERROR", error: {} },
  { name: "error: string", body: (id) => J({ jsonrpc: "2.0", id, error: "upstream timeout" }), cls: "LAX_ERROR", error: "upstream timeout" },
  { name: "error code as string", body: (id) => J({ jsonrpc: "2.0", id, error: { code: "-32603", message: "provider unavailable" } }), cls: "LAX_ERROR", error: { code: "-32603", message: "provider unavailable" } },
  { name: "wrong id", body: (id) => J({ jsonrpc: "2.0", id: id + 1, result: "0x01" }), cls: "LAX_MALFORMED" },
  { name: "missing jsonrpc", body: (id) => J({ id, result: "0x01" }), cls: "LAX_RESULT", result: "0x01" },
  { name: "both result and error", body: (id) => J({ jsonrpc: "2.0", id, result: "0x01", error: { code: 3, message: "execution reverted" } }), cls: "LAX_ERROR", error: { code: 3, message: "execution reverted" } },
  { name: "neither result nor error", body: (id) => J({ jsonrpc: "2.0", id }), cls: "LAX_MALFORMED" },
  { name: "HTML", body: () => "<html>502 bad gateway</html>", cls: "NOT_JSON" },
  { name: "broken JSON", body: (id) => `{"jsonrpc":"2.0","id":${id},"result":`, cls: "NOT_JSON" },
  { name: "empty", body: () => "", cls: "NOT_JSON" },
  { name: "over the byte limit", body: (id) => J({ jsonrpc: "2.0", id, result: BIG }), cls: "OVER" },
];
const STATUSES = [200, 400, 429, 500, 502, 503];
/**
 * The reference. The byte limit comes first at every status. A well-formed JSON-RPC 2.0 response for our id (exactly
 * one of result / error; an error object with an integer code and a string message) is an answer at every status.
 * Anything else: on a non-2xx status no answer; on 2xx the pre-r6 meaning (a lax error / result is an answer, an id
 * mismatch or a reply without result is a malformed answer, a non-JSON body is no answer).
 */
function reference(status, c) {
  const twoxx = status >= 200 && status < 300;
  if (c.cls === "OVER") return { kind: "TOO_LARGE" };
  if (c.cls === "WELL_RESULT") return { kind: "RESULT", result: c.result };
  if (c.cls === "WELL_ERROR") return { kind: "RPC_ERROR", error: c.error };
  if (!twoxx) return { kind: "NO_ANSWER", reason: `HTTP_${status}` };
  if (c.cls === "LAX_ERROR") return { kind: "RPC_ERROR", error: c.error };
  if (c.cls === "LAX_RESULT") return { kind: "RESULT", result: c.result };
  if (c.cls === "LAX_MALFORMED") return { kind: "MALFORMED" };
  return { kind: "NO_ANSWER", reason: "NETWORK" };
}

// ---------------------------------------------------------------------------------------------------------------------
describe("#842 r6 A: the two paths diverged at aeef8f09 — the same bytes must mean the same thing at HTTP 200 and 500", () => {
  it("a result reply's byte count and cap, and a malformed error's verdict, do not depend on the status", async () => {
    const bodyOf = (id) => J({ jsonrpc: "2.0", id, result: `0x${"cd".repeat(200)}` });
    const counted = {};
    for (const status of [200, 500]) {
      const rpc = makeRpc("https://rpc.diverge.invalid/k", { retries: 0, maxResponseBytes: 300, fetchImpl: loopbackFetch((req) => ({ status, body: bodyOf(req.id) })) });
      counted[status] = await rpc.call("eth_call", [{ to: A(1), data: "0x" }, "latest"]).then(() => "ACCEPTED", (e) => e.code ?? e.name);
    }
    assert.deepEqual(counted, { 200: "RPC_RESPONSE_TOO_LARGE", 500: "RPC_RESPONSE_TOO_LARGE" }, "one byte cap at every status");
    const verdict = {};
    for (const status of [200, 500]) {
      const rpc = makeRpc("https://rpc.diverge.invalid/k", { retries: 0, fetchImpl: loopbackFetch((req) => ({ status, body: J({ jsonrpc: "2.0", id: req.id, error: { code: "-32603", message: "x" } }) })) });
      verdict[status] = classifyProviderOutcome(await rpc.call("eth_call", [{ to: A(1), data: "0x" }, "latest"]).then((result) => ({ ok: true, result }), (error) => ({ ok: false, error }))).kind;
    }
    // 2xx keeps its pre-r6 meaning (rule c: a parseable 2xx error envelope stays an answer, fail-closed); off 2xx a
    // malformed envelope is no answer: one classifier, whose ONLY status rule is what a non-well-formed body means
    assert.deepEqual(verdict, { 200: "ANSWER", 500: "NO_ANSWER" });
  });
});

// ---------------------------------------------------------------------------------------------------------------------
describe("#842 r6 B: classifyHttpReply — pure matrix, status x body class, against the reference", () => {
  it(`${STATUSES.length} statuses x ${BODY_CLASSES.length} body classes; bytes returned for every accepted reply; nested data untouched`, () => {
    assert.equal(typeof S.classifyHttpReply, "function", "classifyHttpReply is exported");
    let cells = 0;
    for (const status of STATUSES) {
      for (const c of BODY_CLASSES) {
        const id = 41;
        const text = c.body(id);
        const want = reference(status, c);
        const tag = `HTTP ${status} / ${c.name}`;
        for (const bodyBytes of [text, new TextEncoder().encode(text)]) {
          const v = S.classifyHttpReply({ status, bodyBytes, expectedId: id, maxBytes: MAX, method: "eth_call" });
          assert.equal(v.kind, want.kind, `${tag}: ${JSON.stringify(v).slice(0, 200)}`);
          if (want.kind === "NO_ANSWER") assert.equal(v.reason, want.reason, tag);
          if (want.kind === "TOO_LARGE") assert.equal(v.bytes, Buffer.byteLength(text, "utf8"), `${tag}: the size is reported`);
          if (["RESULT", "RPC_ERROR", "MALFORMED"].includes(want.kind)) assert.equal(v.bytes, Buffer.byteLength(text, "utf8"), `${tag}: actual bytes, every status`);
          if (want.kind === "RESULT") assert.deepEqual(v.result, want.result, tag);
          if (want.kind === "RPC_ERROR") assert.deepEqual(v.error, want.error, `${tag}: the error object, whole`);
          // the cap is the one decision taken before parsing: without it, the over-limit reply is a well-formed result
          if (c.cls === "OVER") assert.equal(S.classifyHttpReply({ status, bodyBytes, expectedId: id, maxBytes: null }).kind, "RESULT", tag);
        }
        cells++;
      }
    }
    assert.equal(cells, 78);
    // never throws, whatever it is handed
    for (const bodyBytes of [null, undefined, "", "null", "[]", "1", '"x"', "{", new Uint8Array([0xff, 0xfe])]) {
      for (const status of [null, 0, 200, 302, 404, 429, 599, 600]) {
        const v = S.classifyHttpReply({ status, bodyBytes, expectedId: 1, maxBytes: 10 });
        assert.ok(["RESULT", "RPC_ERROR", "NO_ANSWER", "TOO_LARGE", "MALFORMED"].includes(v.kind), `${status} ${String(bodyBytes)}`);
        if (v.kind === "MALFORMED") assert.ok(status >= 200 && status <= 299, "MALFORMED only on 2xx");
      }
    }
  });
  it("well-formed: integer code (not 3.5, not '3', not NaN), string message, id ours or null for an error, result only for our id", () => {
    const C = (body, status = 500, id = 7) => S.classifyHttpReply({ status, bodyBytes: J(body), expectedId: id }).kind;
    assert.equal(C({ jsonrpc: "2.0", id: 7, error: { code: -32603, message: "" } }), "RPC_ERROR");
    assert.equal(C({ jsonrpc: "2.0", id: null, error: { code: 3, message: "execution reverted" } }), "RPC_ERROR");
    assert.equal(C({ jsonrpc: "2.0", id: null, result: "0x" }), "NO_ANSWER");
    assert.equal(C({ jsonrpc: "2.0", error: { code: 3, message: "execution reverted" } }), "NO_ANSWER", "no id member");
    assert.equal(C({ jsonrpc: "2.0", id: 7, error: { code: 3.5, message: "x" } }), "NO_ANSWER");
    assert.equal(C({ jsonrpc: "2.0", id: 7, error: { code: 3, message: 5 } }), "NO_ANSWER");
    assert.equal(C({ jsonrpc: "2.0", id: 7, error: { code: 3 } }), "NO_ANSWER");
    assert.equal(C({ jsonrpc: "2.0", id: 7, error: [3, "x"] }), "NO_ANSWER");
    assert.equal(C({ jsonrpc: "1.0", id: 7, result: "0x" }), "NO_ANSWER");
    assert.equal(C({ jsonrpc: "2.0", id: "7", result: "0x" }), "NO_ANSWER");
    assert.equal(C({ jsonrpc: "2.0", id: 7, result: null }), "RESULT", "a null result is a result");
    assert.equal(C([{ jsonrpc: "2.0", id: 6, result: "0x" }, { jsonrpc: "2.0", id: 7, error: NESTED }]), "RPC_ERROR", "our batch entry");
    assert.equal(C([{ jsonrpc: "2.0", id: 7, error: {} }]), "NO_ANSWER", "our batch entry, malformed");
    assert.equal(C([{ jsonrpc: "2.0", id: 7, error: {} }], 200), "RPC_ERROR", "2xx: pre-r6 meaning");
    assert.equal(C([{ jsonrpc: "2.0", id: 6, result: "0x" }], 200), "NO_ANSWER", "2xx batch without our entry");
    assert.equal(S.classifyHttpReply({ status: 200, bodyBytes: "[]", expectedId: 7 }).reason, "BATCH_NO_ENTRY");
    // the closed list (RATE_LIMIT / ARCHIVE / LOG_RANGE) is applied to a well-formed error only, and only off 2xx
    const lim = S.classifyHttpReply({ status: 429, bodyBytes: J({ jsonrpc: "2.0", id: 7, error: { code: -32011, message: "request limit reached" } }), expectedId: 7, method: "eth_call" });
    assert.deepEqual(lim, { kind: "NO_ANSWER", reason: "HTTP_429", shape: "RATE_LIMIT", error: { code: -32011, message: "request limit reached" } });
    assert.equal(S.classifyHttpReply({ status: 200, bodyBytes: J({ jsonrpc: "2.0", id: 7, error: { code: -32011, message: "request limit reached" } }), expectedId: 7, method: "eth_call" }).kind, "RPC_ERROR");
    // byteCount (a declared content-length, or the bytes streamed before the transport stopped) decides the cap
    assert.deepEqual(S.classifyHttpReply({ status: 500, bodyBytes: "", byteCount: 5_000, expectedId: 7, maxBytes: 4_096 }), { kind: "TOO_LARGE", bytes: 5_000 });
  });
});

// ---------------------------------------------------------------------------------------------------------------------
const TX = { to: A(0xe0e0), data: "0x12345678" };
const settle = (p) => p.then((result) => ({ ok: true, result }), (error) => ({ ok: false, error }));
describe("#842 r6 C: the matrix through makeRpc over Node's real HTTP client (loopback)", () => {
  it(`${STATUSES.length} x ${BODY_CLASSES.length} x {content-length, chunked}: outcome type, httpStatus, the whole error, request count`, async () => {
    let cells = 0;
    for (const status of STATUSES) {
      for (const c of BODY_CLASSES) {
        for (const chunked of [false, true]) {
          const want = reference(status, c);
          const tag = `HTTP ${status} / ${c.name}${chunked ? " / chunked" : ""}`;
          const counter = { n: 0 };
          // an unpinned read without a budget: a 429 no-answer is not backed off, so every no-answer keeps its HTTP_<status>
          const rpc = makeRpc("https://rpc.matrix.invalid/k", { retries: 0, maxResponseBytes: MAX, fetchImpl: loopbackFetch((req) => (counter.n++, { status, body: c.body(req.id), chunked })) });
          const out = await settle(rpc.call("eth_call", [TX, "latest"]));
          const k = classifyProviderOutcome(out).kind;
          if (want.kind === "RESULT") assert.deepEqual(out, { ok: true, result: want.result }, tag);
          else if (want.kind === "RPC_ERROR") {
            assert.ok(out.error instanceof RpcAnswerError, `${tag}: ${out.error?.name} ${out.error?.message}`);
            assert.deepEqual(out.error.rpcError, want.error, `${tag}: whole error`);
            assert.equal(out.error.httpStatus, status, tag);
            assert.equal(k, "ANSWER", tag);
          } else if (want.kind === "MALFORMED") {
            assert.ok(out.error instanceof RpcMalformedReplyError, `${tag}: ${out.error?.name}`);
            assert.equal(k, "ANSWER", tag);
          } else if (want.kind === "TOO_LARGE") {
            assert.ok(out.error instanceof SafetyError && out.error.code === "RPC_RESPONSE_TOO_LARGE", `${tag}: ${out.error?.code} ${out.error?.message}`);
          } else {
            assert.ok(out.error instanceof RpcNoAnswerError, `${tag}: ${out.error?.name} ${out.error?.message}`);
            assert.equal(out.error.noAnswer, want.reason, tag);
            assert.deepEqual(classifyProviderOutcome(out), { kind: "NO_ANSWER", reason: want.reason }, tag);
          }
          assert.equal(counter.n, 1, `${tag}: one request (retries 0)`);
          cells++;
        }
      }
    }
    assert.equal(cells, 156);
  });
  it("a pinned read backs off a malformed 429 (no answer) and gives up RATE_LIMITED; a well-formed 429 error is read once", async () => {
    const PIN = [TX, { blockHash: `0x${"11".repeat(32)}`, requireCanonical: true }];
    const run = async (error) => {
      const counter = { n: 0 };
      const rpc = makeRpc("https://rpc.backoff.invalid/k", { retries: 0, rateLimitRetries: 2, sleepImpl: async () => {}, now: () => 0, random: () => 0.5, fetchImpl: loopbackFetch((req) => (counter.n++, { status: 429, body: J({ jsonrpc: "2.0", id: req.id, error }) })) });
      return { out: await settle(rpc.call("eth_estimateGas", PIN)), n: counter.n };
    };
    const malformed = await run("upstream timeout");
    assert.equal(malformed.out.error.code, "RPC_RATE_LIMITED");
    assert.equal(malformed.n, 3, "1 + rateLimitRetries");
    const valid = await run({ code: 3, message: "execution failed" });
    assert.ok(valid.out.error instanceof RpcAnswerError);
    assert.equal(valid.n, 1);
  });
});

// ---------------------------------------------------------------------------------------------------------------------
// D: the Morpho Blue plan through three providers on loopback (round-5 fixture, served over real HTTP).
const MAXU = (1n << 256n) - 1n;
const V = X.UNIV3_VENUES[CID];
const EXEC = A(0xe0e0);
const OP = A(0x0b0b);
const HASH_A = `0x${HEAD.toString(16).padStart(62, "0")}00`;
const QUOTE = (tokenIn, amountIn) => (tokenIn === COLA ? (amountIn * 999n) / 1000n : tokenIn === COLB ? (amountIn * 1_000n * 10n ** 6n * 999n) / (E18 * 1000n) : 0n);
const PROFIT = { [COLA]: 42_000_000_000_000_000n, [COLB]: 85_000_000n };
const pinnedAt = (tag) => tag && typeof tag === "object" && String(tag.blockHash).toLowerCase() === HASH_A && tag.requireCanonical === true;
function plainNode() {
  return baseNode({
    row: (t, sel, args) => {
      if ((t === V.router || t === V.quoter) && sel === SEL(X.FN.factory)) return [true, abiEncode(["address"], [V.factory])];
      if (t === EXEC && sel === SEL(X.FN.operator)) return [true, abiEncode(["address"], [OP])];
      if (t === V.quoter && sel === SEL(X.FN.quote)) {
        const [tin, , amt, fee] = abiDecode(X.FN.quote.inTypes, args);
        return fee === 500n ? [true, abiEncode(X.FN.quote.outTypes, [QUOTE(String(tin).toLowerCase(), amt), 0n, 1n, 90_000n])] : [false, "0x"];
      }
      return null;
    },
    raw: (method, params) => {
      const col = String(params[0]?.data ?? "").toLowerCase().includes(COLA.slice(2)) ? COLA : COLB;
      if (method === "eth_estimateGas") {
        if (!pinnedAt(params[1])) throw new RpcAnswerError("header not found", -32000);
        return toQuantity(800_000n);
      }
      if (method !== "eth_call" || String(params[0].to).toLowerCase() !== EXEC) return undefined;
      if (!pinnedAt(params[1])) throw new RpcAnswerError("header not found", -32000);
      throw new RpcAnswerError("execution reverted", 3, encodeV3Error("InsufficientProfit(uint256,uint256)", [PROFIT[col], MAXU]));
    },
  });
}
const isSim = (req) => req.method === "eth_call" && String(req.params[0]?.to).toLowerCase() === EXEC && pinnedAt(req.params[1]);
const isQuote = (req) => req.method === "eth_call" && pinnedAt(req.params[1]) && String(req.params[0]?.data ?? "").toLowerCase().includes(SEL(X.FN.quote).slice(2));
const isGas = (req) => req.method === "eth_estimateGas" && pinnedAt(req.params[1]);
const KIND = { sim: isSim, quote: isQuote, gas: isGas };
/** One provider: the real makeRpc client whose every request crosses Node's HTTP client to the loopback server. */
function loopNode(url, override = null) {
  const inner = plainNode();
  const fetchImpl = loopbackFetch(async (req) => {
    const o = override?.(req);
    if (o) return o;
    try {
      return { status: 200, body: J({ jsonrpc: "2.0", id: req.id, result: await inner.call(req.method, req.params) }) };
    } catch (e) {
      if (e instanceof RpcAnswerError) return { status: 200, body: J({ jsonrpc: "2.0", id: req.id, error: { code: e.code, message: e.message, ...(e.data === undefined ? {} : { data: e.data }) } }) };
      throw e;
    }
  });
  let t = 0;
  return makeRpc(url, { fetchImpl, retries: 0, sleepImpl: async (ms) => void (t += ms), now: () => t, random: () => 0.5 });
}
const trio = (kind, reply) => [loopNode(HOSTS[0]), loopNode(HOSTS[1]), loopNode(HOSTS[2], (req) => (KIND[kind](req) ? reply(req.id) : null))];
const exCfg = () => cfgFor({ blueLiqExec: { executor: EXEC, maxExec: 8 } });
const execOf = async (nodes) => cand((await twoCycles(nodes, exCfg())).second, BW).execution;
const runArmed = async (nodes) => {
  SENDS.length = 0;
  const stateDir = tmpDir();
  const env = {
    HIDDEN_EDGES_STATE_DIR: stateDir, HIDDEN_EDGES_LIVE_ARMED: "0", FIREPIT_ENABLED: "0", EULER_ENABLED: "0", MORPHO_CHAIN_ID: String(CID), MORPHO_BLOCK_TIME_MS: "2000",
    MORPHO_RPC_URLS: HOSTS.join(","), HIDDEN_EDGES_MORPHO_INDEX_PATH: path.join(stateDir, "morpho_index.json"), HIDDEN_EDGES_EXECUTOR_V3_ADDRESS_8453: EXEC,
  };
  const cfg = R.buildConfig(env, { stateDir });
  const breaker = createCircuitBreaker({ stateDir, ...cfg.breaker, now: () => NOW_MS });
  const rpc = rpcOver(nodes);
  const seen = [];
  const live = { chains: [], execute: async (x) => (seen.push(x), { planned: 0, broadcast: 0, results: [] }), statusFields: () => ({}) };
  const ctx = { cfg, now: () => NOW_MS, sample: false, breaker, rpcFor: () => rpc, lastAlerts: new Map(), say: () => {}, morphoState: {}, blueLiqWaitMs: 5000, live };
  await R.runCycle({ ...ctx, cycle: 1 });
  await R.runCycle({ ...ctx, cycle: 2 });
  const forwarded = seen.filter((x) => x.blueLiqOnly).flatMap((x) => X.morphoBlueLiqLivePlans(x.blueLiq, new Map([[CID, EXEC]])).plans);
  const onDisk = JSON.parse(fs.readFileSync(path.join(stateDir, "keeper_status.json"), "utf8"));
  return { forwarded, statuses: onDisk.scanners.morpho_blue_liq.candidates.map((x) => x.execution?.status) };
};
const at = (status, body) => (id) => ({ status, body: typeof body === "function" ? body(id) : body });
const errEnv = (status, error) => at(status, (id) => J({ jsonrpc: "2.0", id, error }));

const CODEX_R5 = [
  ["HTTP 400 error: {}", errEnv(400, {})],
  ["HTTP 429 error: \"upstream timeout\"", errEnv(429, "upstream timeout")],
  ["HTTP 500 error: { code: \"-32603\", message: \"provider unavailable\" }", errEnv(500, { code: "-32603", message: "provider unavailable" })],
];
describe("#842 r6 D: Codex's three loopback fixtures — a malformed non-2xx error on the gas estimate never vetoes two agreeing providers", () => {
  let control;
  before(async () => {
    control = {};
    for (const [name, reply] of [["bodyless 429", at(429, "")], ["bodyless 500", at(500, "")]]) control[name] = await runArmed(trio("gas", reply));
  });
  it("control: a bodyless 429 and a bodyless 500 forward the two agreeing providers' plans", () => {
    for (const [name, r] of Object.entries(control)) {
      assert.equal(r.forwarded.length, 2, `${name}: ${JSON.stringify(r.statuses)}`);
      assert.deepEqual(r.statuses, ["SIMULATED_READY", "SIMULATED_READY"], name);
    }
    assert.deepEqual(SENDS, []);
  });
  for (const [name, reply] of CODEX_R5) {
    it(`${name}: both candidates SIMULATED_READY and the same plans forwarded as the bodyless control (aeef8f09: GAS_ESTIMATE_MISMATCH, 0 plans)`, async () => {
      const e = await execOf(trio("gas", reply));
      assert.equal(e.status, "SIMULATED_READY", String(e.error ?? ""));
      const r = await runArmed(trio("gas", reply));
      assert.deepEqual(r.statuses, ["SIMULATED_READY", "SIMULATED_READY"], name);
      assert.equal(r.forwarded.length, control["bodyless 500"].forwarded.length, name);
      assert.deepEqual(SENDS, []);
    });
  }
  // the round-4 replay (Codex's round-5 table) over the same loopback: a well-formed error at any status is an answer
  const R4 = [
    ["sim", errEnv(500, { code: 3, message: "execution failed" }), "SIM_PROVIDER_DISAGREEMENT"],
    ["quote", errEnv(502, { code: -32000, message: "out of gas" }), "QUOTE_STATE_MISMATCH"],
    ["gas", errEnv(429, { code: 3, message: "execution failed" }), "GAS_ESTIMATE_MISMATCH"],
    ["gas", errEnv(400, { code: -32000, message: "header not found", data: { originalError: { code: 3, message: "execution reverted", data: "0xdeadbeef" } } }), "GAS_ESTIMATE_MISMATCH"],
    ["gas", errEnv(200, { code: -32000, message: "header not found", data: { originalError: { code: 3, message: "execution reverted", data: "0xdeadbeef" } } }), "GAS_ESTIMATE_MISMATCH"],
    ["sim", errEnv(400, { code: 3, message: "execution failed" }), "SIM_PROVIDER_DISAGREEMENT"],
  ];
  for (const [kind, reply, status] of R4) {
    it(`round-4 replay: ${kind} HTTP ${reply(1).status} ${reply(1).body.slice(0, 80)} -> ${status}, no plan`, async () => {
      const e = await execOf(trio(kind, reply));
      assert.equal(e.status, status, String(e.error ?? ""));
      assert.equal(e.livePlan, undefined);
    });
  }
  it("regression: HTML 503, broken JSON at 500 and 200, {} at 500 on the gas read leave both plans ready", async () => {
    for (const reply of [at(503, "<html>down</html>"), at(500, "{\"jsonrpc\":"), at(200, "{\"jsonrpc\":"), at(500, "{}")]) {
      const e = await execOf(trio("gas", reply));
      assert.equal(e.status, "SIMULATED_READY", `${reply(1).status} ${reply(1).body}: ${String(e.error ?? "")}`);
    }
  });
});

// ---------------------------------------------------------------------------------------------------------------------
// E: the byte cap. Two eth_getLogs pages of 1,200,049 bytes each (2,400,098 bytes; each under the 2,097,152-byte
// per-reply cap, together over it), and one 101+-byte reply against a 100-byte cap.
const AAVE_CHAIN = 8453;
const PAGE_BYTES = 1_200_049;
/** A result page of exactly PAGE_BYTES bytes for request `id`. */
function pageBody(id) {
  const head = J({ jsonrpc: "2.0", id, result: [{ address: A(0xaa), topics: [], data: "0x" }] });
  const pad = PAGE_BYTES - Buffer.byteLength(head, "utf8");
  const body = J({ jsonrpc: "2.0", id, result: [{ address: A(0xaa), topics: [], data: `0x${"0".repeat(pad)}` }] });
  assert.equal(Buffer.byteLength(body, "utf8"), PAGE_BYTES);
  return body;
}
describe("#842 r6 E: the per-reply cap and the cumulative page cap apply at every status", () => {
  for (const status of [200, 500]) {
    it(`Aave v3 borrower indexer client (2 MiB budget), two pages over 20 blocks, ${2 * PAGE_BYTES} bytes at HTTP ${status} -> RPC_RESPONSE_TOO_LARGE`, async () => {
      assert.equal(AAVE.AAVE_V3_MAX_RPC_RESPONSE_BYTES, 2_097_152);
      const pages = [];
      const fetchImpl = loopbackFetch((req) => {
        if (req.method === "eth_chainId") return { status: 200, body: J({ jsonrpc: "2.0", id: req.id, result: toQuantity(BigInt(AAVE_CHAIN)) }) };
        pages.push([req.params[0].fromBlock, req.params[0].toBlock]);
        return { status, body: pageBody(req.id) };
      });
      const rpc = AAVE.aaveV3Rpc(["https://rpc.aave-cap.invalid/k#maxLogRange=10"], AAVE_CHAIN, { fetchImpl, retries: 0 });
      const out = await settle(rpc.call("eth_getLogs", [{ address: A(0xaa), fromBlock: "0x100", toBlock: "0x113" }]));
      assert.equal(out.ok, false, `HTTP ${status}: two pages (${pages.length} sent) were accepted`);
      assert.equal(out.error.code, "RPC_RESPONSE_TOO_LARGE", `${out.error?.code} ${out.error?.message}`);
      assert.deepEqual(pages, [["0x100", "0x109"], ["0x10a", "0x113"]]);
    });
  }
  for (const status of [200, 500, 429, 400]) {
    it(`one page, 100-byte cap, a ${J({ jsonrpc: "2.0", id: 1, result: `0x${"ab".repeat(60)}` }).length}-byte result at HTTP ${status} -> RPC_RESPONSE_TOO_LARGE (never accepted, never re-sent)`, async () => {
      const counter = { n: 0 };
      const rpc = makeRpc("https://rpc.cap100.invalid/k", {
        retries: 2, maxResponseBytes: 100, fetchImpl: loopbackFetch((req) => (counter.n++, { status, body: J({ jsonrpc: "2.0", id: req.id, result: `0x${"ab".repeat(60)}` }) })),
      });
      const out = await settle(rpc.call("eth_call", [TX, "latest"]));
      assert.equal(out.error?.code, "RPC_RESPONSE_TOO_LARGE", `HTTP ${status}: ${out.ok ? "accepted" : out.error?.message}`);
      assert.equal(counter.n, 1);
      // the same reply under the cap is accepted at every status
      const fits = makeRpc("https://rpc.cap100.invalid/k", { retries: 0, maxResponseBytes: 100, fetchImpl: loopbackFetch((req) => ({ status, body: J({ jsonrpc: "2.0", id: req.id, result: "0x01" }) })) });
      assert.equal(await fits.call("eth_call", [TX, "latest"]), "0x01");
    });
  }
  it("the cumulative page cap counts non-2xx result pages: two 60-byte pages at HTTP 500 under a 100-byte cap are refused", async () => {
    const rpc = makeRpc("https://rpc.cum.invalid/k#maxLogRange=10", { retries: 0, maxResponseBytes: 100, fetchImpl: loopbackFetch((req) => ({ status: 500, body: J({ jsonrpc: "2.0", id: req.id, result: [] }) + " ".repeat(30) })) });
    const out = await settle(rpc.call("eth_getLogs", [{ fromBlock: "0x0", toBlock: "0x13" }]));
    assert.equal(out.error?.code, "RPC_RESPONSE_TOO_LARGE", out.ok ? "accepted" : out.error?.message);
  });
});
