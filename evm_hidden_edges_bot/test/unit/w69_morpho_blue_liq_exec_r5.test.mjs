// W69 (lane-b) #842 round 5 (Codex REQUEST_CHANGES at ac61aecf). Offline mocks only; nothing signs or sends.
//   Round 4's classifier was right only if the transport handed it the whole truth. makeRpc's parser read a JSON-RPC
//   error body only on 4xx (not 429), kept only its code and message, and turned 5xx / 429 into bare transport errors:
//   an execution error that came with HTTP 500 / 502 / 429, or a 400 whose nested data marks an execution error, was
//   classified NO_ANSWER and two plans reached the signer stub. Round 5 fixes the transport: one reply path reads the
//   body on EVERY status; a JSON-RPC response for our id is the provider's answer (RpcAnswerError: the whole error object
//   + httpStatus), unless it is on the closed list NO_ANSWER_RPC_SHAPES; everything else is a typed RpcNoAnswerError.
//   A  Codex's four HTTP fixtures (real parser, failover, planner, armed runner gate): zero plans forwarded; controls
//   B  table: HTTP status x body shape x method, through makeRpc and makeFailoverRpc: outcome type, and the error's
//      code / message / data reach classifyProviderOutcome unchanged
//   C  the closed list itself (rate limit / archive / log range): exactly the listed shapes, nothing with execution data
//   D  property: random statuses, error objects and envelopes; an independent reference decides ANSWER / NO_ANSWER
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { after, describe, it } from "node:test";

import * as X from "../../morpho_blue_liq_exec.mjs";
import * as R from "../../hidden_edges_runner.mjs";
import {
  NO_ANSWER_RPC_SHAPES, RATE_LIMIT_RPC_SHAPES, RpcAnswerError, RpcMalformedReplyError, RpcNoAnswerError, SafetyError, abiDecode, abiEncode,
  classifyProviderOutcome, createCircuitBreaker, jsonRpcResponseFor, makeFailoverRpc, makeRpc, noAnswerRpcShape, toQuantity,
} from "../../rpc_and_safety.mjs";
import { encodeV3Error } from "../../../keepers_evm/executor_v3_encoder.mjs";
import {
  A, BW, CID, COLA, COLB, E18, HEAD, HOSTS, NOW_MS, SENDS, SEL, cand, cfgFor, cleanupTmp, node as baseNode, rpcOver, tmpDir, twoCycles,
} from "./morpho_blue_multi_market_fixture.mjs";

after(cleanupTmp);
const MAXU = (1n << 256n) - 1n;
const V = X.UNIV3_VENUES[CID];
const EXEC = A(0xe0e0);
const OP = A(0x0b0b);
const HASH_A = `0x${HEAD.toString(16).padStart(62, "0")}00`;
const QUOTE = (tokenIn, amountIn) => (tokenIn === COLA ? (amountIn * 999n) / 1000n : tokenIn === COLB ? (amountIn * 1_000n * 10n ** 6n * 999n) / (E18 * 1000n) : 0n);
const PROFIT = { [COLA]: 42_000_000_000_000_000n, [COLB]: 85_000_000n };
const pinnedAt = (tag) => tag && typeof tag === "object" && String(tag.blockHash).toLowerCase() === HASH_A && tag.requireCanonical === true;
const insufficient = (actual) => encodeV3Error("InsufficientProfit(uint256,uint256)", [actual, MAXU]);

/** The r4 provider (quoter, executor revert, gas), served as plain objects; wrapped below in a real makeRpc over HTTP. */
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
      throw new RpcAnswerError("execution reverted", 3, insufficient(PROFIT[col]));
    },
  });
}
const isSim = (req) => req.method === "eth_call" && String(req.params[0]?.to).toLowerCase() === EXEC && pinnedAt(req.params[1]);
const isQuote = (req) => req.method === "eth_call" && pinnedAt(req.params[1]) && String(req.params[0]?.data ?? "").toLowerCase().includes(SEL(X.FN.quote).slice(2));
const isGas = (req) => req.method === "eth_estimateGas" && pinnedAt(req.params[1]);
const KIND = { sim: isSim, quote: isQuote, gas: isGas };
const http = (body, status, headers = {}) => new Response(typeof body === "string" ? body : JSON.stringify(body), { status, headers: { "content-type": "application/json", ...headers } });
/**
 * A provider behind HTTP: the real makeRpc client (parser, 429 backoff on a virtual clock), whose fetch serves the plain
 * node as JSON-RPC 2.0 (an RpcAnswerError becomes an HTTP 200 error body). `override(req)` may return another Response.
 */
function httpNode(url, override = null) {
  const inner = plainNode();
  const log = [];
  const fetchImpl = async (_u, init) => {
    const req = JSON.parse(init.body);
    log.push(req.method);
    const o = override?.(req);
    if (o) return o;
    try {
      return http({ jsonrpc: "2.0", id: req.id, result: await inner.call(req.method, req.params) }, 200);
    } catch (e) {
      if (e instanceof RpcAnswerError) return http({ jsonrpc: "2.0", id: req.id, error: { code: e.code, message: e.message, ...(e.data === undefined ? {} : { data: e.data }) } }, 200);
      throw e;
    }
  };
  let t = 0;
  return Object.assign(makeRpc(url, { fetchImpl, retries: 0, sleepImpl: async (ms) => void (t += ms), now: () => t, random: () => 0.5 }), { log });
}
/** Three HTTP providers; the third answers requests of `kind` with `reply(id)`. */
const trio = (kind, reply) => [httpNode(HOSTS[0]), httpNode(HOSTS[1]), httpNode(HOSTS[2], (req) => (KIND[kind](req) ? reply(req.id) : null))];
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
  return { forwarded, statuses: onDisk.scanners.morpho_blue_liq.candidates.map((c) => c.execution?.status) };
};
const errBody = (error) => (id) => http({ jsonrpc: "2.0", id, error }, 200);
const errAt = (status, error, headers) => (id) => http({ jsonrpc: "2.0", id, error }, status, headers);

// ---------------------------------------------------------------------------------------------------------------------
// A: Codex's four fixtures. Each failed at ac61aecf (SIMULATED_READY, 2 plans to the executePlans spy).
const CODEX_R4 = [
  { what: "simulation: HTTP 500, code 3 'execution failed'", kind: "sim", reply: errAt(500, { code: 3, message: "execution failed" }), status: "SIM_PROVIDER_DISAGREEMENT", code: "3" },
  { what: "quote batch: HTTP 502, -32000 'out of gas'", kind: "quote", reply: errAt(502, { code: -32000, message: "out of gas" }), status: "QUOTE_STATE_MISMATCH", code: "-32000" },
  { what: "estimate: HTTP 429, code 3 'execution failed' (never backed off: it is an answer)", kind: "gas", reply: errAt(429, { code: 3, message: "execution failed" }), status: "GAS_ESTIMATE_MISMATCH", code: "3" },
  {
    what: "estimate: HTTP 400, -32000 'header not found' with data.originalError.data 0xdeadbeef", kind: "gas",
    reply: errAt(400, { code: -32000, message: "header not found", data: { originalError: { code: 3, message: "execution reverted", data: "0xdeadbeef" } } }), status: "GAS_ESTIMATE_MISMATCH", code: "-32000",
  },
];

describe("#842 r5 A: Codex's four HTTP fixtures refuse the plan (real parser, failover, planner, armed runner gate)", () => {
  for (const c of CODEX_R4) {
    it(`planner: ${c.what} -> ${c.status} (code recorded), no signer plan`, async () => {
      const e = await execOf(trio(c.kind, c.reply));
      assert.equal(e.status, c.status, String(e.error ?? ""));
      assert.match(String(e.error), new RegExp(`code ${c.code}\\b`), "the provider's JSON-RPC code is recorded");
      assert.equal(e.livePlan, undefined);
    });
    it(`armed runner gate (stub session): ${c.what} -> zero plans forwarded, nothing sent`, async () => {
      const r = await runArmed(trio(c.kind, c.reply));
      assert.equal(r.forwarded.length, 0, JSON.stringify(r.statuses));
      assert.equal(r.statuses.filter((s) => s === "SIMULATED_READY").length, 0);
      assert.ok(r.statuses.includes(c.status), JSON.stringify(r.statuses));
      assert.deepEqual(SENDS, []);
    });
  }
  it("the HTTP 429 execution error is read once (an answer is never re-sent or backed off)", async () => {
    const nodes = trio("gas", CODEX_R4[2].reply);
    await execOf(nodes);
    const [first, third] = [nodes[0], nodes[2]].map((n) => n.log.filter((m) => m === "eth_estimateGas").length);
    assert.ok(first > 0 && third <= first, `estimates: first provider ${first}, third ${third} (a backoff would re-send each 429 up to 6 times)`);
  });
  it("control: the same three HTTP providers without the error forward plans (the fixture reaches the signer)", async () => {
    const r = await runArmed([httpNode(HOSTS[0]), httpNode(HOSTS[1]), httpNode(HOSTS[2])]);
    assert.ok(r.forwarded.length >= 1, JSON.stringify(r.statuses));
    assert.deepEqual(SENDS, []);
  });
  it("control: a third provider with NO answer over HTTP (bodyless 503, HTML 502, 429 -32011 past backoff, 5xx -32011, genuine pin refusal on the gas read) is left out: plans are ready", async () => {
    const NO = [
      ["sim", () => new Response("", { status: 503 })],
      ["sim", () => new Response("<html>bad gateway</html>", { status: 502 })],
      ["gas", errAt(429, { code: -32011, message: "request limit reached" })],
      ["sim", errAt(503, { code: -32011, message: "request limit reached" })],
      ["gas", errAt(400, { code: -32000, message: "header not found" })],
      ["gas", errBody({ code: -32000, message: "unknown block" })],
      ["quote", () => new Response("", { status: 504 })],
      ["sim", () => new Response("[]", { status: 200 })],
    ];
    for (const [kind, reply] of NO) {
      const e = await execOf(trio(kind, reply));
      assert.equal(e.status, "SIMULATED_READY", `${kind} ${reply(1).status}: ${String(e.error ?? "")}`);
    }
  });
});

// ---------------------------------------------------------------------------------------------------------------------
// B: the table. Every combination goes through makeRpc's real parser (direct) and makeFailoverRpc's provider.
const STATUSES = [200, 400, 403, 404, 429, 500, 502, 503];
const TX = { to: EXEC, data: "0x12345678" };
const PIN = { blockHash: HASH_A, requireCanonical: true };
const METHODS = [
  ["eth_call (pinned)", "eth_call", [TX, PIN], true],
  ["eth_estimateGas (pinned)", "eth_estimateGas", [TX, PIN], true],
  ["eth_call (latest)", "eth_call", [TX, "latest"], false],
  ["eth_getLogs (one block)", "eth_getLogs", [{ address: EXEC, fromBlock: "0x10", toBlock: "0x10" }], true],
];
const E = {
  exec3: { code: 3, message: "execution failed" },
  oog: { code: -32000, message: "out of gas" },
  nested: { code: -32000, message: "header not found", data: { originalError: { code: 3, message: "execution reverted", data: "0xdeadbeef" } } },
  vm: { code: -32015, message: "VM execution error.", data: `Reverted 0x08c379a0${"0".repeat(8)}` },
  internalObj: { code: -32603, message: "internal error", data: { trace: [1, 2, { deep: "x" }] } },
  revertHex: { code: 3, message: "execution reverted: no", data: "0x08c379a0" + "00".repeat(4) },
  pin: { code: -32000, message: "header not found" },
  limit: { code: -32011, message: "request limit reached" },
  archive: { code: -32602, message: "Archive requests require a personal token" },
};
/** Body shapes: (id) => body text; `env` names the envelope; `err` the JSON-RPC error inside (when it is for our id). */
const BODIES = [
  ...Object.entries(E).map(([k, err]) => ({ name: `error ${k}`, env: "ours", err, body: (id) => ({ jsonrpc: "2.0", id, error: err }) })),
  { name: "error exec3, id null", env: "ours", err: E.exec3, body: () => ({ jsonrpc: "2.0", id: null, error: E.exec3 }) },
  { name: "batch entry for our id with error nested", env: "ours", err: E.nested, body: (id) => [{ jsonrpc: "2.0", id: id + 7, result: "0x" }, { jsonrpc: "2.0", id, error: E.nested }] },
  { name: "result", env: "result", body: (id) => ({ jsonrpc: "2.0", id, result: "0x01" }) },
  { name: "empty body", env: "none", body: () => "" },
  { name: "HTML", env: "none", body: () => "<html>oops</html>" },
  { name: "{} (no JSON-RPC response)", env: "notRpc", body: () => ({}) },
  { name: "error exec3 for ANOTHER id", env: "otherId", body: () => ({ jsonrpc: "2.0", id: 999_999, error: E.exec3 }) },
  { name: "batch without our entry", env: "batchMiss", body: (id) => [{ jsonrpc: "2.0", id: id + 7, error: E.exec3 }] },
  { name: "empty batch []", env: "batchMiss", body: () => [] },
];
const ok2xx = (s) => s >= 200 && s <= 299;
const statusNoAnswer = (status, backoff) => (status === 429 && backoff ? "RATE_LIMITED" : `HTTP_${status}`);
/** The independent expectation for one cell. */
function expectFor(status, b, method, pinned) {
  const backoff = pinned; // pinned reads and paged eth_getLogs back off a 429; an unpinned read without a budget does not
  if (b.env === "result") return { result: "0x01" };
  if (b.env === "none") return ok2xx(status) ? { no: "NETWORK" } : { no: statusNoAnswer(status, backoff) };
  if (b.env === "notRpc" || b.env === "otherId") return ok2xx(status) ? { malformed: true } : { no: statusNoAnswer(status, backoff) };
  if (b.env === "batchMiss") return ok2xx(status) ? { no: "BATCH_NO_ENTRY" } : { no: statusNoAnswer(status, backoff) };
  const err = b.err;
  if (err === E.limit && (status === 429 || status >= 500)) return { no: statusNoAnswer(status, backoff) };
  if (err === E.archive && method === "eth_getLogs" && status >= 400 && status < 500 && status !== 429) return { no: "ARCHIVE_UNAVAILABLE" };
  return err === E.pin ? { pin: err } : { answer: err };
}
const client = (reply, counter) => makeRpc("https://rpc.table.invalid/k", {
  retries: 1, rateLimitRetries: 2, sleepImpl: async () => {}, now: () => 0, random: () => 0.5, maxLogRange: null,
  fetchImpl: async (_u, init) => (counter.n++, reply(JSON.parse(init.body).id)),
});
const settle = (p) => p.then((result) => ({ ok: true, result }), (error) => ({ ok: false, error }));

describe("#842 r5 B: HTTP status x body shape x method — the outcome type, and the error reaches the classifier whole", () => {
  it(`${STATUSES.length} statuses x ${BODIES.length} bodies x ${METHODS.length} methods`, async () => {
    let cells = 0;
    for (const status of STATUSES) {
      for (const b of BODIES) {
        const reply = (id) => new Response(typeof b.body(id) === "string" ? b.body(id) : JSON.stringify(b.body(id)), { status });
        for (const [mname, method, params, pinned] of METHODS) {
          const tag = `HTTP ${status} / ${b.name} / ${mname}`;
          const want = expectFor(status, b, method, pinned);
          const counter = { n: 0 };
          const direct = await settle(client(reply, counter).call(method, params));
          const c = classifyProviderOutcome(direct);
          if (want.result !== undefined) {
            assert.deepEqual(direct, { ok: true, result: want.result }, tag);
          } else if (want.answer || want.pin) {
            const err = want.answer ?? want.pin;
            const e = direct.error;
            assert.ok(e instanceof RpcAnswerError, `${tag}: ${e?.name} ${e?.message}`);
            assert.deepEqual(e.rpcError, err, `${tag}: the whole error object`);
            assert.equal(e.code, err.code, `${tag}: code`);
            assert.equal(e.message, err.message, `${tag}: message`);
            assert.deepEqual(e.data, err.data, `${tag}: data`);
            assert.equal(e.httpStatus, status, `${tag}: status kept as metadata`);
            assert.equal(counter.n, 1, `${tag}: an answer is read once, never re-sent`);
            if (want.pin) assert.deepEqual(c, { kind: "NO_ANSWER", reason: "PIN_REFUSED" }, tag);
            else {
              assert.equal(c.kind, "ANSWER", `${tag}: ${c.reason}`);
              assert.equal(c.error.code, err.code, `${tag}: classifier code`);
              assert.equal(c.error.message, err.message, `${tag}: classifier message`);
              const hex = [err.data, err.data?.data, err.data?.originalError?.data].find((d) => typeof d === "string") ?? null;
              assert.equal(c.error.data, hex, `${tag}: classifier data`);
            }
          } else if (want.malformed) {
            assert.ok(direct.error instanceof RpcMalformedReplyError, `${tag}: ${direct.error?.name}`);
            assert.equal(c.kind, "ANSWER", tag);
          } else if (want.no) {
            assert.ok(direct.error instanceof RpcNoAnswerError, `${tag}: ${direct.error?.name} ${direct.error?.message}`);
            assert.deepEqual(c, { kind: "NO_ANSWER", reason: want.no }, tag);
          } else {
            assert.ok(direct.error instanceof SafetyError && direct.error.code === want.safety, `${tag}: ${direct.error?.code}`);
          }
          // the same reply through makeFailoverRpc's provider (as the quorum uses it)
          if (!want.safety) {
            const fo = makeFailoverRpc(["https://rpc.table.invalid/k"], { clientFactory: () => client(reply, { n: 0 }) });
            const via = classifyProviderOutcome(await settle(fo.providers[0].call(method, params)));
            if (want.result !== undefined) assert.deepEqual(via, { kind: "ANSWER", value: want.result }, tag);
            else if (want.answer) assert.equal(via.kind === "ANSWER" && via.error.code, want.answer.code, `${tag} (failover): ${via.kind} ${via.reason}`);
            else if (want.pin) assert.ok(via.kind === "NO_ANSWER" && ["PIN_REFUSED", "ALL_ENDPOINTS"].includes(via.reason), `${tag} (failover)`);
            else if (want.malformed) assert.equal(via.kind, "ANSWER", `${tag} (failover)`);
            else assert.deepEqual(via, { kind: "NO_ANSWER", reason: "ALL_ENDPOINTS" }, `${tag} (failover)`);
          }
          cells++;
        }
      }
    }
    assert.equal(cells, STATUSES.length * BODIES.length * METHODS.length);
  });
});

// ---------------------------------------------------------------------------------------------------------------------
// C: the closed list.
describe("#842 r5 C: NO_ANSWER_RPC_SHAPES is closed — only the listed provider refusals, never with execution data", () => {
  it("the list names exactly RATE_LIMIT / ARCHIVE / LOG_RANGE, and three rate-limit shapes", () => {
    assert.deepEqual([...NO_ANSWER_RPC_SHAPES], ["RATE_LIMIT", "ARCHIVE", "LOG_RANGE"]);
    assert.deepEqual(RATE_LIMIT_RPC_SHAPES.map((s) => s.code), [-32011, -32005, 429]);
    assert.ok(Object.isFrozen(RATE_LIMIT_RPC_SHAPES) && RATE_LIMIT_RPC_SHAPES.every(Object.isFrozen));
  });
  const LISTED = [
    [429, "eth_call", { code: -32011, message: "request limit reached" }, "RATE_LIMIT"],
    [503, "eth_estimateGas", { code: -32011, message: "request limit reached" }, "RATE_LIMIT"],
    [429, "eth_call", { code: -32005, message: "daily request count exceeded, request rate limited" }, "RATE_LIMIT"],
    [429, "eth_call", { code: 429, message: "Your app has exceeded its compute units per second capacity" }, "RATE_LIMIT"],
    [403, "eth_getLogs", { code: -32602, message: "Archive requests require a personal token" }, "ARCHIVE"],
    [400, "eth_getLogs", { code: 35, message: "ranges over 100 blocks are not supported on free plan" }, "LOG_RANGE"],
    [400, "eth_getLogs", { code: -32600, message: "eth_getLogs is limited to up to a 10 block range" }, "LOG_RANGE"],
  ];
  it(`${LISTED.length} measured / standardised refusals are on the list`, () => {
    for (const [status, method, er, shape] of LISTED) assert.equal(noAnswerRpcShape(status, method, er), shape, `${status} ${method} ${er.message}`);
  });
  it("the same refusals are answers off their statuses / methods, or with code 3, execution wording or data anywhere", () => {
    for (const [status, method, er] of LISTED) {
      assert.equal(noAnswerRpcShape(200, method, er), null, `${er.message}: HTTP 200 is an answer`);
      assert.equal(noAnswerRpcShape(status, method, { ...er, data: "0x" }), null, `${er.message}: + data 0x`);
      assert.equal(noAnswerRpcShape(status, method, { ...er, data: { originalError: { data: "0xdeadbeef" } } }), null, `${er.message}: + nested data`);
      assert.equal(noAnswerRpcShape(status, method, { ...er, code: 3 }), null, `${er.message}: code 3`);
      assert.equal(noAnswerRpcShape(status, method, { ...er, message: `${er.message}: execution reverted` }), null, `${er.message}: + revert wording`);
      assert.equal(noAnswerRpcShape(status, method, { ...er, data: { code: 3, message: "x" } }), null, `${er.message}: + nested code 3`);
    }
    // archive / log range wording on a vote read is the provider's answer; a rate-limit body on a 4xx too
    assert.equal(noAnswerRpcShape(403, "eth_call", LISTED[4][2]), null);
    assert.equal(noAnswerRpcShape(400, "eth_estimateGas", LISTED[5][2]), null);
    assert.equal(noAnswerRpcShape(400, "eth_call", LISTED[0][2]), null);
    assert.equal(noAnswerRpcShape(429, "eth_getLogs", LISTED[4][2]), null);
    // rate-limit codes need the wording and the wording needs the code
    assert.equal(noAnswerRpcShape(429, "eth_call", { code: -32011, message: "execution failed" }), null);
    assert.equal(noAnswerRpcShape(429, "eth_call", { code: -32000, message: "request limit reached" }), null);
    assert.equal(noAnswerRpcShape(429, "eth_call", { code: "-32011", message: "request limit reached" }), null);
  });
  it("jsonRpcResponseFor: our id, id null / absent for an error, batch hit / miss, nothing else", () => {
    assert.deepEqual(jsonRpcResponseFor({ id: 4, result: "0x" }, 4), { obj: { id: 4, result: "0x" } });
    assert.deepEqual(jsonRpcResponseFor({ id: null, error: { code: 3 } }, 4), { obj: { id: null, error: { code: 3 } } });
    assert.deepEqual(jsonRpcResponseFor({ error: { code: 3 } }, 4), { obj: { error: { code: 3 } } });
    assert.equal(jsonRpcResponseFor({ id: null, result: "0x" }, 4), null);
    assert.equal(jsonRpcResponseFor({ id: 5, error: { code: 3 } }, 4), null);
    assert.equal(jsonRpcResponseFor({}, 4), null);
    assert.equal(jsonRpcResponseFor(null, 4), null);
    assert.equal(jsonRpcResponseFor("x", 4), null);
    assert.deepEqual(jsonRpcResponseFor([{ id: 5, result: "0x" }, { id: 4, error: { code: 3 } }], 4), { obj: { id: 4, error: { code: 3 } } });
    assert.deepEqual(jsonRpcResponseFor([{ id: 5, result: "0x" }], 4), { missing: true });
    assert.deepEqual(jsonRpcResponseFor([], 4), { missing: true });
  });
  it("#876 shapes keep working: 429 -32011 backs off then RATE_LIMITED; 403 archive and 400 drpc range on eth_getLogs are final no-answers", async () => {
    const counter = { n: 0 };
    const limited = await settle(client(errAt(429, E.limit), counter).call("eth_call", [TX, PIN]));
    assert.equal(limited.error.code, "RPC_RATE_LIMITED");
    assert.deepEqual(limited.error.rpcError, E.limit, "the refusal is kept whole");
    assert.equal(counter.n, 3, "1 + rateLimitRetries 2");
    const c2 = { n: 0 };
    const archive = await settle(makeRpc("https://base-rpc.publicnode.com", { retries: 2, fetchImpl: async (_u, i) => (c2.n++, errAt(403, E.archive)(JSON.parse(i.body).id)) })
      .call("eth_getLogs", [{ fromBlock: "0x10", toBlock: "0x20" }]));
    assert.equal(archive.error.code, "ARCHIVE_UNAVAILABLE");
    assert.equal(c2.n, 1, "never re-sent");
    const c3 = { n: 0 };
    const range = await settle(makeRpc("https://rpc.drpc.invalid/k", { retries: 2, maxLogRange: null, fetchImpl: async (_u, i) => (c3.n++, errAt(400, { code: 35, message: "ranges over 100 blocks are not supported on free plan" })(JSON.parse(i.body).id)) })
      .call("eth_getLogs", [{ fromBlock: "0x0", toBlock: "0x13" }]));
    assert.equal(range.error.code, "LOG_RANGE_REFUSED", "halved down to the floor, then refused (the failover client asks the next URL)");
    assert.deepEqual(range.error.message.includes("refuses eth_getLogs"), true);
  });
});

// ---------------------------------------------------------------------------------------------------------------------
// D: property. An independent reference over random statuses, error objects and envelopes.
const rng = (seed) => {
  let x = seed;
  return (n) => {
    x ^= (x << 13n) & 0xffffffffffffffffn; x ^= x >> 7n; x ^= (x << 17n) & 0xffffffffffffffffn;
    return Number(x % BigInt(n));
  };
};
const REF_PIN = /not currently canonical|unknown block|header not found|block not found|missing trie node/i;
const REF_EXEC = /revert|execution|invalid opcode|out of gas|gas required|insufficient funds|nonce/i;
const refClean = (o) => typeof o.code === "number" && o.code !== 3
  && [o, o.data, o.data?.originalError, o.error].every((x) => !x || typeof x !== "object" || (x.code !== 3 && !REF_EXEC.test(String(x.message ?? ""))))
  && [o.data, o.data?.data, o.data?.originalError?.data, o.error?.data].every((d) => d === undefined || d === null);
const refRate = (o) => (o.code === -32011 && /request limit reached/i.test(o.message ?? "")) || (o.code === -32005 && /rate.?limit|limit exceeded|request count exceeded|too many requests/i.test(o.message ?? ""))
  || (o.code === 429 && /too many requests|rate.?limit|capacity/i.test(o.message ?? ""));
const refPinRefusal = (o) => typeof o.code === "number" && o.code !== 3 && !/revert/i.test(String(o.message ?? "")) && REF_PIN.test(String(o.message ?? ""))
  && [o, o.data, o.data?.originalError, o.error].every((x) => !x || typeof x !== "object" || x.code !== 3 || x === o)
  && [o.data, o.data?.data, o.data?.originalError?.data, o.error?.data].every((d) => d === undefined || d === null);

describe("#842 r5 D: property — over HTTP, an error for our id is an ANSWER on every status unless it is on the closed list or a pin refusal", () => {
  it("3,000 random (status, error object, envelope) replies to a pinned eth_call", async () => {
    const r = rng(0x842_5_d00dn);
    const pick = (a) => a[r(a.length)];
    const STAT = [200, 201, 400, 401, 403, 404, 413, 418, 429, 500, 501, 502, 503, 504, 520, 525];
    const WORDS = ["execution failed", "execution reverted", "header not found", "unknown block", "request limit reached", "rate limit exceeded", "too many requests",
      "out of gas", "internal error", "VM execution error.", "capacity", "Archive requests require a personal token", "", "oops"];
    const CODES = [3, -32000, -32005, -32011, -32015, -32602, -32603, 429, 35, 0, "3", undefined];
    const DATA = [undefined, undefined, undefined, null, "0x", "0xdeadbeef", { originalError: { data: "0x12" } }, { code: 3, message: "x" }, "revert", { trace: [1] }];
    const ENV = ["ours", "ours", "ours", "idNull", "batch", "otherId", "none"];
    const seen = { ANSWER: 0, NO_ANSWER: 0 };
    for (let i = 0; i < 3_000; i++) {
      const status = pick(STAT);
      const message = pick(WORDS);
      const code = pick(CODES);
      const data = pick(DATA);
      const err = { ...(code === undefined ? {} : { code }), message, ...(data === undefined ? {} : { data }) };
      const env = pick(ENV);
      const bodyOf = (id) => ({
        ours: { jsonrpc: "2.0", id, error: err }, idNull: { jsonrpc: "2.0", id: null, error: err }, batch: [{ jsonrpc: "2.0", id, error: err }],
        otherId: { jsonrpc: "2.0", id: id + 1, error: err }, none: "<html>",
      })[env];
      const reply = (id) => new Response(typeof bodyOf(id) === "string" ? bodyOf(id) : JSON.stringify(bodyOf(id)), { status });
      const out = await settle(client(reply, { n: 0 }).call("eth_call", [TX, PIN]));
      const c = classifyProviderOutcome(out);
      // the reference, written out independently of the implementation
      const twoxx = status >= 200 && status <= 299;
      let expectNo;
      if (env === "none") expectNo = true;
      else if (env === "otherId") expectNo = !twoxx; // (2xx: an id mismatch is a malformed reply, an answer)
      else if (!twoxx && !Number.isInteger(err.code)) expectNo = true; // r6: off 2xx, an error needs an integer code (and a string message)
      else if (!twoxx && refClean(err) && refRate(err) && (status === 429 || status >= 500)) expectNo = true;
      else expectNo = refPinRefusal(err);
      const tag = `case ${i}: HTTP ${status} ${env} ${JSON.stringify(err)} -> ${c.kind} ${c.reason ?? ""}`;
      assert.equal(c.kind, expectNo ? "NO_ANSWER" : "ANSWER", tag);
      if (!expectNo && env !== "otherId") {
        assert.ok(out.error instanceof RpcAnswerError, tag);
        assert.deepEqual(out.error.rpcError, err, `${tag}: whole`);
        assert.equal(out.error.httpStatus, status, tag);
      }
      seen[c.kind]++;
    }
    assert.ok(seen.ANSWER > 1_500 && seen.NO_ANSWER > 300, JSON.stringify(seen));
  });
});
