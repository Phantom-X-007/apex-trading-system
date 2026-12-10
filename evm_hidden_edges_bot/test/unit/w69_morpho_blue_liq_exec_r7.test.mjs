// #842 r7 (Codex REQUEST_CHANGES at b4f57056): a well-formed JSON-RPC error whose diagnostics hold objects that String()
// cannot convert (JSON members named "toString" / "valueOf" that are not functions) made the non-2xx refusal check throw a
// TypeError inside the classifier; the transport then reported NETWORK and a valid provider answer was lost. The same reply
// at HTTP 200 was an answer. Offline: requests go through Node's real HTTP client to a server on 127.0.0.1.
// Run: node --test evm_hidden_edges_bot/test/unit/w69_morpho_blue_liq_exec_r7.test.mjs
import assert from "node:assert/strict";
import http from "node:http";
import { after, before, describe, it } from "node:test";

import { RpcAnswerError, classifyHttpReply, classifyProviderOutcome, makeRpc, providerText } from "../../rpc_and_safety.mjs";

const J = (x) => JSON.stringify(x);
const STATUSES = [200, 400, 429, 500, 502, 503];
/** A JSON value String() throws on: both conversion members are present and neither is a function. */
const HOSTILE = { toString: null, valueOf: 1 };
const reply = (id, error) => J({ jsonrpc: "2.0", id, error });

// well-formed errors (integer code, string message) with hostile diagnostics in every place the refusal check looks at
const WELL_FORMED = [
  ["Codex r6: object-valued nested diagnostic data", { code: -32603, message: "provider unavailable", data: { message: HOSTILE, detail: { toString: 5 } } }],
  ["data is the hostile object itself", { code: -32603, message: "internal error", data: HOSTILE }],
  ["data.originalError.message", { code: -32000, message: "header not found", data: { originalError: { code: -1, message: HOSTILE } } }],
  ["data.data and a hostile sibling", { code: -32000, message: "x", data: { data: "0xdeadbeef", message: HOSTILE } }],
  ["error.error.message, no data (wording is read on strings only)", { code: -32603, message: "internal error", error: { message: HOSTILE } }],
  ["a hostile extra member next to code and message", { code: -32011, message: "request limit reached", toString: null, valueOf: null }],
];

describe("#842 r7 A: classifyHttpReply never throws on a provider's JSON, at any status", () => {
  it("providerText: strings as they are, null / undefined empty, unconvertible objects empty, no throw", () => {
    assert.deepEqual([providerText("a"), providerText(null), providerText(undefined), providerText(7), providerText(false), providerText(HOSTILE), providerText({})],
      ["a", "", "", "7", "false", "", "[object Object]"]);
    assert.throws(() => String(HOSTILE), TypeError, "the fixture really is unconvertible");
  });
  it("hostile diagnostics in a well-formed error: the same verdict at every status, the error kept whole", () => {
    for (const [name, error] of WELL_FORMED) {
      const at200 = classifyHttpReply({ status: 200, bodyBytes: reply(1, error), expectedId: 1, method: "eth_estimateGas" });
      assert.equal(at200.kind, "RPC_ERROR", name);
      for (const status of STATUSES) {
        const v = classifyHttpReply({ status, bodyBytes: reply(1, error), expectedId: 1, method: "eth_estimateGas" });
        if (error.data !== undefined) {
          // an error that carries data is never a closed-list refusal: an answer at every status
          assert.equal(v.kind, "RPC_ERROR", `${name} @ ${status}`);
          assert.deepEqual(v.error, error, `${name} @ ${status}: whole error`);
        } else {
          assert.ok(["RPC_ERROR", "NO_ANSWER"].includes(v.kind), `${name} @ ${status}: ${v.kind}`);
          if (v.kind === "NO_ANSWER") assert.equal(v.shape, "RATE_LIMIT", `${name} @ ${status}: only the closed list makes a well-formed error a no-answer`);
        }
      }
    }
  });
  it("2,000 random error objects built from hostile members: no throw; data present -> RPC_ERROR everywhere", () => {
    let seed = 0x842;
    const rnd = (n) => { seed = (Math.imul(seed, 1103515245) + 12345) >>> 0; return seed % n; };
    const KEYS = ["toString", "valueOf", "message", "data", "code", "error", "originalError", "constructor", "length"];
    const value = (depth) => {
      const pick = rnd(depth > 2 ? 6 : 9);
      if (pick === 0) return null;
      if (pick === 1) return rnd(7) - 3;
      if (pick === 2) return ["", "execution reverted", "rate limit", "header not found", "0xdeadbeef"][rnd(5)];
      if (pick === 3) return rnd(2) === 0;
      if (pick === 4) return HOSTILE;
      if (pick === 5) return [];
      if (pick === 6) return [value(depth + 1), value(depth + 1)];
      const o = {};
      for (let i = rnd(4); i >= 0; i -= 1) o[KEYS[rnd(KEYS.length)]] = value(depth + 1);
      return o;
    };
    for (let i = 0; i < 2_000; i += 1) {
      const error = { ...value(0), code: [-32603, -32000, -32005, -32011, 3, 429][rnd(6)], message: ["internal error", "request limit reached", "too many requests", "x"][rnd(4)] };
      if (rnd(3) === 0) delete error.data;
      const sent = JSON.parse(J(error));              // what actually crosses the wire
      for (const status of STATUSES) {
        let v;
        assert.doesNotThrow(() => { v = classifyHttpReply({ status, bodyBytes: J({ jsonrpc: "2.0", id: 9, error: sent }), expectedId: 9, method: "eth_call" }); }, `case ${i} @ ${status}: ${J(sent)}`);
        if (sent.data !== undefined && sent.data !== null) {
          assert.equal(v.kind, "RPC_ERROR", `case ${i} @ ${status}`);
          assert.deepEqual(v.error, sent, `case ${i} @ ${status}`);
        }
        if (status === 200) assert.equal(v.kind, "RPC_ERROR", `case ${i}: every well-formed error is an answer at 200`);
      }
    }
  });
});

describe("#842 r7 B: through makeRpc over Node's real HTTP client (loopback)", () => {
  let server;
  let port;
  let handler = null;
  before(async () => {
    server = http.createServer((req, res) => {
      const chunks = [];
      req.on("data", (c) => chunks.push(c));
      req.on("end", () => {
        const out = handler(JSON.parse(Buffer.concat(chunks).toString("utf8")));
        res.statusCode = out.status;
        res.setHeader("content-type", "application/json");
        res.end(out.body);
      });
    });
    await new Promise((r) => server.listen(0, "127.0.0.1", r));
    port = server.address().port;
  });
  after(async () => {
    server.closeAllConnections?.();
    await new Promise((r) => server.close(r));
  });
  const settle = (p) => p.then((result) => ({ ok: true, result }), (error) => ({ ok: false, error }));
  const ask = async (status, body) => {
    let n = 0;
    handler = (req) => { n += 1; return { status, body: body(req.id) }; };
    const rpc = makeRpc("https://rpc.r7.invalid/k", { retries: 0, fetchImpl: (_u, init) => fetch(`http://127.0.0.1:${port}/`, init) });
    const out = await settle(rpc.call("eth_estimateGas", [{ to: `0x${"e0".repeat(20)}`, data: "0x12345678" }, "latest"]));
    return { out, n };
  };

  it("Codex's reply (code -32603, string message, object-valued nested data) is the provider's answer at HTTP 500 as at HTTP 200", async () => {
    for (const [name, error] of WELL_FORMED.filter(([, e]) => e.data !== undefined)) {
      for (const status of STATUSES) {
        const { out, n } = await ask(status, (id) => reply(id, error));
        const tag = `${name} @ HTTP ${status}`;
        assert.ok(out.error instanceof RpcAnswerError, `${tag}: ${out.error?.name} ${out.error?.noAnswer ?? ""} ${out.error?.message}`);
        assert.deepEqual(out.error.rpcError, error, `${tag}: the whole error, nested data included`);
        assert.equal(out.error.httpStatus, status, tag);
        assert.equal(classifyProviderOutcome(out).kind, "ANSWER", tag);
        assert.equal(n, 1, `${tag}: an answer is read once`);
      }
    }
  });
  it("a lax HTTP 200 error whose message is an unconvertible object is still an answer, not a thrown TypeError", async () => {
    const { out } = await ask(200, (id) => J({ jsonrpc: "2.0", id, error: { code: -32000, message: HOSTILE } }));
    assert.ok(out.error instanceof RpcAnswerError, `${out.error?.name} ${out.error?.message}`);
    assert.equal(classifyProviderOutcome(out).kind, "ANSWER");
  });
});
