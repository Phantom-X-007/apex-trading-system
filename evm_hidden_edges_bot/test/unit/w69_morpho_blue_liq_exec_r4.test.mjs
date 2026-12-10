// W69 (lane-b) #842 round 4 (Codex REQUEST_CHANGES at 60e898a5). Offline mocks only; nothing signs or sends.
//   Rounds 2-3 shared one assumption: "a provider's JSON-RPC error is NO answer unless a recogniser lists it as an
//   answer" (revertAnswerOf: hex revert data, or "revert" in the message). Codex's three errors (code 3 "execution
//   failed" with no data, -32000 "gas required exceeds allowance") matched no recogniser, so they were dropped and two
//   plans reached the signer stub. Round 4 inverts the default in ONE function (classifyProviderOutcome): NO_ANSWER is a
//   closed allow-list of transport outcomes; every JSON-RPC result or error object is an ANSWER.
//   A  Codex's three cases: planner status AND the armed runner gate (zero plans forwarded, nothing sent)
//   B  table: real client error shapes (geth / erigon / nethermind / reth / besu / Tenderly / publicnode / drpc /
//      base.org), as thrown by the real makeRpc parser and makeFailoverRpc, and as bare objects
//   C  fuzz: random JSON-RPC error objects are ANSWERs unless an independent reference calls them a pin-hash refusal
//   D  property: simulateOnQuorum is ready iff >= 2 ANSWERs per read and every ANSWER is an agreeing result
//   E  the quote step (q.callMany strictAnswers) runs every rejected batch through the same function
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { after, describe, it } from "node:test";

import * as X from "../../morpho_blue_liq_exec.mjs";
import * as R from "../../hidden_edges_runner.mjs";
import {
  RpcAnswerError, RpcTransportError, SafetyError, abiDecode, abiEncode, classifyProviderOutcome, createCircuitBreaker, makeFailoverRpc, makeRpc, toQuantity,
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
const netDown = () => new RpcTransportError("RPC request to https://x.invalid failed: connect ECONNREFUSED", { network: true });

/** A provider on the pin's hash; `gas` / `sim` replace its eth_estimateGas / executor eth_call reply; `quoteBatch` its quote multicall. */
function node({ gas = 800_000n, sim = null, quoteBatch = null } = {}) {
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
    raw: (method, params, n) => {
      const col = String(params[0]?.data ?? "").toLowerCase().includes(COLA.slice(2)) ? COLA : COLB;
      if (quoteBatch && method === "eth_call" && String(params[0]?.data ?? "").toLowerCase().includes(SEL(X.FN.quote).slice(2))) return quoteBatch();
      if (method === "eth_estimateGas") {
        if (!pinnedAt(params[1])) throw new RpcAnswerError("header not found", -32000);
        return typeof gas === "function" ? gas() : toQuantity(gas);
      }
      if (method !== "eth_call" || String(params[0].to).toLowerCase() !== EXEC) return undefined;
      n.simCalls++;
      if (!pinnedAt(params[1])) throw new RpcAnswerError("header not found", -32000);
      if (sim) return sim();
      throw new RpcAnswerError("execution reverted", 3, insufficient(PROFIT[col]));
    },
  });
}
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
  return { forwarded, statuses: onDisk.scanners.morpho_blue_liq.candidates.map((c) => c.execution?.status), errors: onDisk.scanners.morpho_blue_liq.candidates.map((c) => c.execution?.error) };
};

const CODEX = [
  { what: "eth_estimateGas code 3 'execution failed', no data", third: () => node({ gas: () => { throw new RpcAnswerError("execution failed", 3); } }), status: "GAS_ESTIMATE_MISMATCH", code: "3" },
  { what: "eth_estimateGas -32000 'gas required exceeds allowance (700000)', no data", third: () => node({ gas: () => { throw new RpcAnswerError("gas required exceeds allowance (700000)", -32000); } }), status: "GAS_ESTIMATE_MISMATCH", code: "-32000" },
  { what: "eth_call code 3 'execution failed', no data", third: () => node({ sim: () => { throw new RpcAnswerError("execution failed", 3); } }), status: "SIM_PROVIDER_DISAGREEMENT", code: "3" },
];

describe("#842 r4 A: Codex's three confirmed JSON-RPC errors refuse the plan", () => {
  for (const c of CODEX) {
    it(`planner: ${c.what} -> ${c.status} (code recorded), no signer plan`, async () => {
      const e = await execOf([node(), node(), c.third()]);
      assert.equal(e.status, c.status, String(e.error ?? ""));
      assert.match(String(e.error), new RegExp(`code ${c.code}\\b`), "the provider's JSON-RPC code is recorded");
      assert.equal(e.livePlan, undefined);
    });
    it(`armed runner gate (stub session): ${c.what} -> zero plans forwarded, nothing sent`, async () => {
      const r = await runArmed([node(), node(), c.third()]);
      assert.equal(r.forwarded.length, 0, JSON.stringify(r.statuses));
      assert.equal(r.statuses.filter((s) => s === "SIMULATED_READY").length, 0);
      assert.ok(r.statuses.includes(c.status), JSON.stringify(r.statuses));
      assert.deepEqual(SENDS, []);
    });
  }
  it("control: the same three providers without the error forward plans (the fixture can reach the signer)", async () => {
    const r = await runArmed([node(), node(), node()]);
    assert.ok(r.forwarded.length >= 1);
    assert.deepEqual(SENDS, []);
  });
  it("control: a third provider with NO answer (network failure, HTTP 503, 429 past backoff, pin refusal) is left out", async () => {
    const http503 = () => Object.assign(new RpcTransportError("RPC HTTP 503 from https://x.invalid", { network: true }), { httpStatus: 503 });
    const limited = () => Object.assign(new RpcTransportError("RPC HTTP 429 (RPC_RATE_LIMITED after 6 backoff retries)", { network: true }), { code: "RPC_RATE_LIMITED", httpStatus: 429, final: true });
    for (const thrower of [netDown, http503, limited, () => new RpcAnswerError("header not found", -32000), () => new RpcAnswerError("unknown block", -32000)]) {
      const e = await execOf([node(), node(), node({ gas: () => { throw thrower(); }, sim: () => { throw thrower(); } })]);
      assert.equal(e.status, "SIMULATED_READY", `${thrower().message}: ${String(e.error ?? "")}`);
    }
  });
});

// ---------------------------------------------------------------------------------------------------------------------
// B: real client error shapes. `err` is the JSON-RPC error object; `http` the HTTP status it came with (default 200).
const strErr = (s) => `0x08c379a0${abiEncode(["string"], [s]).slice(2)}`; // Error(string)
const PANIC_1 = `0x4e487b71${"0".repeat(63)}1`;
const ANSWER_SHAPES = [
  ["geth: code 3 execution reverted + Error(string)", { code: 3, message: "execution reverted: Ownable: caller is not the owner", data: strErr("Ownable: caller is not the owner") }],
  ["geth: code 3 revert reason that spells a pin refusal", { code: 3, message: "execution reverted: header not found", data: strErr("header not found") }],
  ["geth (old): -32000 execution reverted, no data", { code: -32000, message: "execution reverted" }],
  ["geth: -32000 gas required exceeds allowance (Codex)", { code: -32000, message: "gas required exceeds allowance (700000)" }],
  ["geth: -32000 out of gas", { code: -32000, message: "out of gas" }],
  ["geth: -32000 invalid opcode", { code: -32000, message: "invalid opcode: INVALID" }],
  ["geth: -32000 insufficient funds", { code: -32000, message: "insufficient funds for gas * price + value: address 0x0b0b have 0 want 1" }],
  ["geth: -32000 intrinsic gas too low", { code: -32000, message: "intrinsic gas too low: have 0, want 21000" }],
  ["geth: -32000 max fee below base fee", { code: -32000, message: "max fee per gas less than block base fee" }],
  ["geth: -32602 invalid argument", { code: -32602, message: "invalid argument 1: hex string has odd length" }],
  ["geth: -32601 method not available", { code: -32601, message: "the method eth_estimateGas does not exist/is not available" }],
  ["erigon: code 3 execution failed, no data (Codex)", { code: 3, message: "execution failed" }],
  ["erigon: -32000 execution reverted + Panic(1)", { code: -32000, message: "execution reverted", data: PANIC_1 }],
  ["nethermind: -32015 VM execution error, data 'revert'", { code: -32015, message: "VM execution error.", data: "revert" }],
  ["nethermind: -32015 VM execution error, data 'Reverted 0x…'", { code: -32015, message: "VM execution error.", data: `Reverted ${strErr("x")}` }],
  ["nethermind: -32015 out of gas", { code: -32015, message: "VM execution error.", data: "OutOfGas" }],
  ["reth: code 3 execution reverted, data 0x", { code: 3, message: "execution reverted", data: "0x" }],
  ["reth: -32000 out of gas: gas required exceeds", { code: -32000, message: "out of gas: gas required exceeds: 700000" }],
  ["reth: -32603 EVM error", { code: -32603, message: "EVM error InvalidFEOpcode" }],
  ["besu: -32000 Execution reverted + data", { code: -32000, message: "Execution reverted", data: strErr("no") }],
  ["Tenderly: -32602 invalid params", { code: -32602, message: "invalid params" }],
  ["Tenderly: -32603 internal error", { code: -32603, message: "internal error" }],
  ["publicnode: -32603 internal server error", { code: -32603, message: "internal server error" }],
  ["publicnode: HTTP 403 -32602 archive refusal (JSON body)", { code: -32602, message: "Archive requests require a personal token" }, 403],
  ["drpc: HTTP 400 code 35 free plan (JSON body)", { code: 35, message: "ranges over 100 blocks are not supported on free plan" }, 400],
  ["drpc: HTTP 400 code 35 chain not available (JSON body)", { code: 35, message: "chain is not available on free plan" }, 400],
  ["base.org: -32011 request limit in an HTTP 200", { code: -32011, message: "request limit reached" }],
  ["llamarpc / 1rpc: -32001 usage limit", { code: -32001, message: "usage limit exceeded" }],
  ["generic: -32005 rate limit (JSON-RPC body)", { code: -32005, message: "rate limit exceeded" }],
  ["generic: -32002 resource unavailable", { code: -32002, message: "resource unavailable" }],
  ["pin wording WITH data is an answer", { code: -32000, message: "header not found", data: "0x" }],
  ["unknown numeric code", { code: 12345, message: "something odd" }],
  ["string code", { code: "SERVER_ERROR", message: "unknown block" }],
  ["no code", { message: "oops" }],
  ["no message", { code: 3 }],
  ["empty error object", {}],
];
const PIN_REFUSAL_SHAPES = [
  ["geth / reth: -32000 header not found", { code: -32000, message: "header not found" }],
  ["erigon / nethermind: -32000 unknown block", { code: -32000, message: "unknown block" }],
  ["-32001 block not found", { code: -32001, message: "block not found" }],
  ["geth EIP-1898: hash not currently canonical", { code: -32000, message: `hash ${HASH_A} is not currently canonical` }],
  ["arb1 / geth pruned: missing trie node", { code: -32000, message: "missing trie node 5f3e (path ) <nil>" }],
  ["HTTP 400 JSON body: unknown block", { code: -32000, message: "unknown block" }, 400],
];
/** A makeRpc client whose fetch replies with `reply(id)` (a Response) or throws. */
const clientWith = (reply) => makeRpc("https://rpc.example.invalid/k", {
  retries: 0, rateLimitRetries: 0, sleepImpl: async () => {}, fetchImpl: async (_u, init) => reply(JSON.parse(init.body).id),
});
const jsonReply = (err, status = 200) => (id) => new Response(JSON.stringify({ jsonrpc: "2.0", id, error: err }), { status, headers: { "content-type": "application/json" } });
const PINNED = ["eth_call", [{ to: EXEC, data: "0x" }, { blockHash: HASH_A, requireCanonical: true }]];
/** The outcome of one pinned read through the real parser: direct makeRpc, and makeFailoverRpc's provider (as the quorum uses it). */
async function outcomesThrough(reply) {
  const direct = await clientWith(reply).call(...PINNED).then((result) => ({ ok: true, result }), (error) => ({ ok: false, error }));
  const fo = makeFailoverRpc(["https://rpc.example.invalid/k"], { clientFactory: () => clientWith(reply) });
  const viaFailover = await fo.providers[0].call(...PINNED).then((result) => ({ ok: true, result }), (error) => ({ ok: false, error }));
  return [direct, viaFailover];
}
const NO_ANSWER_REPLIES = [
  ["HTTP 502 HTML", () => new Response("<html>bad gateway</html>", { status: 502 })],
  ["HTTP 503 empty", () => new Response("", { status: 503 })],
  ["HTTP 504", () => new Response("gateway timeout", { status: 504 })],
  ["HTTP 520 (Cloudflare)", () => new Response("<html>", { status: 520 })],
  ["HTTP 525 HTML (llamarpc)", () => new Response("<html>SSL handshake failed</html>", { status: 525 })],
  ["HTTP 429 past the backoff budget (base.org -32011 body unread)", () => new Response(JSON.stringify({ jsonrpc: "2.0", id: 1, error: { code: -32011, message: "request limit reached" } }), { status: 429 })],
  ["HTTP 404 without a JSON-RPC body", () => new Response("not found", { status: 404 })],
  ["HTTP 400 without a JSON-RPC body", () => new Response("<html>bad request</html>", { status: 400 })],
  ["HTTP 200 non-JSON body", () => new Response("<html>captcha</html>", { status: 200 })],
  ["fetch failed (DNS / refused)", () => { throw new TypeError("fetch failed"); }],
  ["fetch timeout (AbortSignal.timeout)", () => { throw new DOMException("The operation was aborted due to timeout", "TimeoutError"); }],
];

describe("#842 r4 B: classifyProviderOutcome over real client shapes (makeRpc parser + makeFailoverRpc provider)", () => {
  it(`${ANSWER_SHAPES.length} JSON-RPC error shapes (geth / erigon / nethermind / reth / besu / Tenderly / publicnode / drpc / base.org / unknown) are ANSWERs, code recorded`, async () => {
    for (const [what, err, http] of ANSWER_SHAPES) {
      for (const o of await outcomesThrough(jsonReply(err, http))) {
        const c = classifyProviderOutcome(o);
        assert.equal(c.kind, "ANSWER", `${what}: ${o.error?.code} ${o.error?.message} -> ${c.reason}`);
        assert.ok(c.error, `${what}: an error-as-answer is never a result`);
        if (typeof err.code === "number" && http === undefined) assert.equal(c.error.code, err.code, `${what}: code recorded`);
      }
    }
  });
  it("malformed envelopes (missing result, id mismatch, null) are ANSWERs", async () => {
    const bodies = [(id) => ({ jsonrpc: "2.0", id }), () => ({ jsonrpc: "2.0", id: 999_999, result: "0x" }), () => null];
    for (const b of bodies) {
      for (const o of await outcomesThrough((id) => new Response(JSON.stringify(b(id)), { status: 200 }))) assert.equal(classifyProviderOutcome(o).kind, "ANSWER", JSON.stringify(b(1)));
    }
    // r5 (brief item 2): an array is a batch reply. Without an entry for our id it holds no response for this request
    // (BATCH_NO_ENTRY, no answer); an entry with an error is an ANSWER (w69_morpho_blue_liq_exec_r5 covers both)
    const [direct, viaFailover] = await outcomesThrough(() => new Response("[]", { status: 200 }));
    assert.equal(classifyProviderOutcome(direct).reason, "BATCH_NO_ENTRY");
    assert.equal(classifyProviderOutcome(viaFailover).reason, "ALL_ENDPOINTS");
  });
  it(`${NO_ANSWER_REPLIES.length} transport outcomes (5xx, 429 past backoff, HTTP without a JSON-RPC body, network, timeout) are NO_ANSWER`, async () => {
    for (const [what, reply] of NO_ANSWER_REPLIES) {
      for (const o of await outcomesThrough(reply)) {
        const c = classifyProviderOutcome(o);
        assert.equal(c.kind, "NO_ANSWER", `${what}: ${o.error?.code ?? ""} ${o.error?.message} -> ANSWER`);
      }
    }
  });
  it(`${PIN_REFUSAL_SHAPES.length} pin-hash refusals (the scan quorum's NOT_CANONICAL_RE wording, no data) are NO_ANSWER (PIN_REFUSED)`, async () => {
    for (const [what, err, http] of PIN_REFUSAL_SHAPES) {
      const [direct, viaFailover] = await outcomesThrough(jsonReply(err, http));
      assert.equal(classifyProviderOutcome(direct).reason, "PIN_REFUSED", what);
      // (an HTTP 4xx refusal is a transport error to the failover client: RPC_ALL_ENDPOINTS_FAILED, every cause a no-answer)
      assert.ok(["PIN_REFUSED", "ALL_ENDPOINTS"].includes(classifyProviderOutcome(viaFailover).reason), what);
    }
  });
  it("any result of any shape is an ANSWER; a failed pin confirmation makes anything NO_ANSWER", () => {
    for (const result of ["0x", "0xzz", 42, null, {}, [], undefined, "0x" + "f".repeat(64)]) {
      assert.deepEqual(classifyProviderOutcome({ ok: true, result }), { kind: "ANSWER", value: result });
      assert.deepEqual(classifyProviderOutcome({ ok: true, result, pinConfirmed: false }), { kind: "NO_ANSWER", reason: "PIN_UNCONFIRMED" });
    }
    assert.equal(classifyProviderOutcome({ ok: false, error: new RpcAnswerError("execution failed", 3), pinConfirmed: false }).kind, "NO_ANSWER");
  });
  it("outside the allow-list everything is an ANSWER: bare Error, SafetyError, strings, null, an all-endpoints failure without causes", () => {
    const answers = [
      new Error("ECONNRESET"), Object.assign(new Error("x"), { transport: true }), new SafetyError("RPC_MALFORMED", "eth_call result is not hex data"),
      new SafetyError("RPC_WRONG_CHAIN", "answers chain 1"), "boom", null, undefined, 0, new SafetyError("RPC_ALL_ENDPOINTS_FAILED", "1 endpoint(s) failed"),
      Object.assign(new SafetyError("RPC_ALL_ENDPOINTS_FAILED", "x"), { causes: [netDown(), new SafetyError("RPC_WRONG_CHAIN", "w")] }),
      Object.assign(new SafetyError("RPC_ALL_ENDPOINTS_FAILED", "x"), { causes: [Object.assign(new RpcTransportError("RPC HTTP 400", { network: false }), { httpStatus: 400, rpcError: { code: 35, message: "free plan" }, final: true })] }),
    ];
    for (const error of answers) assert.equal(classifyProviderOutcome({ ok: false, error }).kind, "ANSWER", String(error?.message ?? error));
    assert.equal(classifyProviderOutcome({ ok: false, error: Object.assign(new SafetyError("RPC_ALL_ENDPOINTS_FAILED", "x"), { causes: [netDown(), new RpcAnswerError("header not found", -32000)] }) }).kind, "NO_ANSWER");
  });
});

// ---------------------------------------------------------------------------------------------------------------------
// C: fuzz. Independent reference: a JSON-RPC error object is NO_ANSWER iff it is a pin-hash refusal.
const rng = (seed) => {
  let x = seed;
  return (n) => {
    x ^= (x << 13n) & 0xffffffffffffffffn; x ^= x >> 7n; x ^= (x << 17n) & 0xffffffffffffffffn;
    return Number(x % BigInt(n));
  };
};
const REF_PIN_WORDS = /not currently canonical|unknown block|header not found|block not found|missing trie node/i;
const refIsPinRefusal = (o) => typeof o.code === "number" && o.code !== 3 && [o.data, o.error?.data].every((d) => d === undefined || d === null)
  && !/revert/i.test(String(o.message ?? "")) && REF_PIN_WORDS.test(String(o.message ?? ""));

describe("#842 r4 C: fuzz — random JSON-RPC error objects are ANSWERs unless they are a pin-hash refusal", () => {
  it("20,000 random error objects (RpcAnswerError and plain), codes / messages / data / nesting", () => {
    const r = rng(0x9e3779b97f4a7c15n);
    const pick = (a) => a[r(a.length)];
    const WORDS = ["execution", "reverted", "revert", "failed", "header not found", "unknown block", "block not found", "is not currently canonical", "missing trie node",
      "out of gas", "gas required exceeds allowance", "timeout", "rate limit", "internal error", "invalid opcode", "VM execution error.", "", "0x08c379a0", "HEADER NOT FOUND", "Reverted"];
    const CODES = [3, -32000, -32001, -32002, -32005, -32015, -32016, -32602, -32603, 35, -32011, 0, 1, 12345, -1, "3", "SERVER_ERROR", undefined, null, 3.5];
    const DATA = [undefined, undefined, undefined, null, "0x", PANIC_1, strErr("header not found"), "revert", "Reverted 0x", "OutOfGas", 0, { data: "0x12" }, { originalError: { data: "0x" } }, { message: "x" }];
    let no = 0;
    let yes = 0;
    for (let i = 0; i < 20_000; i++) {
      const message = Array.from({ length: 1 + r(3) }, () => pick(WORDS)).join(r(2) ? " " : ": ");
      const code = pick(CODES);
      const data = pick(DATA);
      const plain = r(3) === 0;
      const obj = plain ? { code, message, ...(data === undefined ? {} : { data }), ...(r(6) === 0 ? { error: { data: pick(DATA) } } : {}) } : new RpcAnswerError(message, code, data);
      const c = classifyProviderOutcome({ ok: false, error: obj });
      const expectNo = refIsPinRefusal(obj);
      assert.equal(c.kind, expectNo ? "NO_ANSWER" : "ANSWER", `case ${i}: ${JSON.stringify({ code, message, data, plain })} -> ${c.kind} ${c.reason ?? ""}`);
      if (expectNo) {
        no++;
        assert.equal(c.reason, "PIN_REFUSED");
      } else {
        yes++;
      }
    }
    assert.ok(no > 300 && yes > 15_000, `coverage: ${no} pin refusals, ${yes} answers`);
  });
  it("5,000 random transport-shaped objects: NO_ANSWER only on the allow-listed tag combinations", () => {
    const r = rng(0x2545f4914f6cdd1dn);
    const pick = (a) => a[r(a.length)];
    let no = 0;
    for (let i = 0; i < 5_000; i++) {
      const e = new Error(pick(["RPC HTTP 503", "RPC request failed", "RPC malformed response", "RPC response id mismatch", "x"]));
      const transport = pick([true, true, false, undefined, "true", 1]);
      const network = pick([true, false, undefined, "yes"]);
      const httpStatus = pick([undefined, 429, 502, 503, 400, 404, "503", 503.5]);
      const code = pick([undefined, undefined, "RPC_RATE_LIMITED", "ARCHIVE_UNAVAILABLE", -32000, 3]);
      const rpcError = pick([undefined, undefined, null, { code: 35, message: "free plan" }, { code: -32000, message: "header not found" }, { code: 3, message: "execution failed" }]);
      Object.assign(e, { transport, network, httpStatus, code, rpcError });
      // the closed list, written out independently
      let expectNo;
      if (transport === true && rpcError == null) {
        expectNo = code === "RPC_RATE_LIMITED" || Number.isInteger(httpStatus) || (network === true && code === undefined);
      } else if (transport === true && rpcError) {
        // the JSON-RPC body decides; the wrapper must carry no data, no code 3 and no revert wording of its own
        expectNo = refIsPinRefusal(rpcError) && e.code !== 3 && !/revert/i.test(e.message) && e.data == null;
      } else {
        expectNo = refIsPinRefusal(e);
      }
      const c = classifyProviderOutcome({ ok: false, error: e });
      assert.equal(c.kind, expectNo ? "NO_ANSWER" : "ANSWER", `case ${i}: ${JSON.stringify({ msg: e.message, transport, network, httpStatus, code, rpcError })} -> ${c.kind} ${c.reason ?? ""}`);
      if (expectNo) no++;
    }
    assert.ok(no > 500 && no < 4_500, `coverage: ${no} no-answers`);
  });
});

// ---------------------------------------------------------------------------------------------------------------------
// D: property. simulateOnQuorum is ready iff >= 2 ANSWERs per read and every ANSWER is an agreeing result.
describe("#842 r4 D: property — a plan is ready iff >= 2 ANSWERs and all ANSWERs are agreeing results", () => {
  const P = 7_000_000n;
  const answerErr = (i) => {
    const [, e] = ANSWER_SHAPES[i % ANSWER_SHAPES.length];
    return new RpcAnswerError(e.message ?? "", e.code, e.data);
  };
  const NO_ANS = [
    netDown,
    () => Object.assign(new RpcTransportError("RPC HTTP 503", { network: true }), { httpStatus: 503 }),
    () => Object.assign(new RpcTransportError("RPC HTTP 429 (RPC_RATE_LIMITED)", { network: true }), { code: "RPC_RATE_LIMITED", httpStatus: 429, final: true }),
    () => new DOMException("aborted", "TimeoutError"),
    () => new RpcAnswerError("header not found", -32000),
    () => new RpcAnswerError("unknown block", -32000),
    () => Object.assign(new SafetyError("RPC_ALL_ENDPOINTS_FAILED", "1 endpoint(s) failed"), { causes: [netDown()] }),
  ];
  const binding = { encode: () => "0x12345678" };

  it("6,000 random 2-4 provider sets over the B tables (answers, no-answers, unconfirmed pins)", async () => {
    const r = rng(0x5851f42d4c957f2dn);
    const pick = (a) => a[r(a.length)];
    let ready = 0;
    const codes = new Map();
    for (let i = 0; i < 6_000; i++) {
      const n = 2 + r(3);
      const provs = Array.from({ length: n }, () => ({
        sim: pick(["GOOD", "GOOD", "GOOD", "GOOD", "GOOD_UPPER", "GOOD_ALT_CODE", "OTHER", "SUCCESS", "MALFORMED", "ANSWER_ERR", "NO_ANS", "NO_ANS"]),
        gas: pick(["EQUAL", "EQUAL", "EQUAL", "IN_BAND", "OUT_OF_BAND", "ZERO", "OVER_CAP", "MALFORMED", "ANSWER_ERR", "NO_ANS", "NO_ANS"]),
        g: 1_000_000n + BigInt(r(20_001)),
        errIdx: r(1000),
        noIdx: r(1000),
        confirmed: r(5) !== 0,
      }));
      const ps = provs.map((s) => ({
        async call(method) {
          if (method === "eth_call") {
            switch (s.sim) {
              case "GOOD": throw new RpcAnswerError("execution reverted", 3, insufficient(P));
              case "GOOD_UPPER": throw new RpcAnswerError("execution reverted", 3, insufficient(P).toUpperCase().replace(/^0X/, "0x"));
              case "GOOD_ALT_CODE": throw new RpcAnswerError("execution reverted", -32000, insufficient(P)); // erigon / besu shape, same bytes
              case "OTHER": throw new RpcAnswerError("execution reverted", 3, insufficient(P + 1n));
              case "SUCCESS": return "0x";
              case "MALFORMED": return 42;
              case "ANSWER_ERR": throw answerErr(s.errIdx);
              default: throw NO_ANS[s.noIdx % NO_ANS.length]();
            }
          }
          switch (s.gas) {
            case "EQUAL": return toQuantity(1_000_000n);
            case "IN_BAND": return toQuantity(s.g);
            case "OUT_OF_BAND": return toQuantity(1_020_001n + s.g);
            case "ZERO": return "0x0";
            case "OVER_CAP": return toQuantity(X.MAX_GAS_ESTIMATE + 1n);
            case "MALFORMED": return "0xzz";
            case "ANSWER_ERR": throw answerErr(s.errIdx + 7);
            default: throw NO_ANS[(s.noIdx + 3) % NO_ANS.length]();
          }
        },
      }));
      const q = { head: { hash: HASH_A }, scanProviders: ps, confirmPin: (p) => (provs[ps.indexOf(p)].confirmed ? Promise.resolve(true) : Promise.reject(new Error("pin lost"))) };

      // reference
      const simAns = provs.filter((s) => s.confirmed && s.sim !== "NO_ANS");
      const gasAns = provs.filter((s) => s.confirmed && s.gas !== "NO_ANS");
      const group = (s) => (["GOOD", "GOOD_UPPER", "GOOD_ALT_CODE"].includes(s.sim) ? "P" : s.sim === "OTHER" ? "P1" : null);
      const simOk = simAns.length >= 2 && simAns.every((s) => group(s) !== null && group(s) === group(simAns[0]));
      const gv = (s) => ({ EQUAL: 1_000_000n, IN_BAND: s.g, OUT_OF_BAND: 1_020_001n + s.g, ZERO: 0n, OVER_CAP: X.MAX_GAS_ESTIMATE + 1n })[s.gas];
      const nums = gasAns.every((s) => gv(s) !== undefined) ? gasAns.map(gv) : null;
      const lo = nums?.length ? nums.reduce((a, b) => (b < a ? b : a)) : null;
      const hi = nums?.length ? nums.reduce((a, b) => (b > a ? b : a)) : null;
      const gasOk = gasAns.length >= 2 && nums !== null && lo > 0n && hi * 10_000n <= lo * 10_200n && hi <= X.MAX_GAS_ESTIMATE;
      const expectReady = simOk && gasOk;

      let got = null;
      let err = null;
      try {
        got = await X.simulateOnQuorum(q, { executor: EXEC, operator: OP, binding });
      } catch (e) {
        err = e;
      }
      const label = `case ${i}: ${JSON.stringify(provs, (_, v) => (typeof v === "bigint" ? String(v) : v))}`;
      assert.equal(got !== null, expectReady, `${label} -> ${err?.code ?? "READY"} ${err?.message ?? ""}`);
      if (expectReady) {
        ready++;
        assert.equal(got.actual, group(simAns[0]) === "P" ? P : P + 1n);
        assert.equal(got.gasEstimate, hi);
        assert.equal(got.gasEstimates, gasAns.length, "every ANSWER was counted");
      } else {
        assert.ok(err?.code, `${label}: refusal carries a code`);
        codes.set(err.code, (codes.get(err.code) ?? 0) + 1);
      }
    }
    assert.ok(ready > 100, `coverage: ${ready} ready`);
    for (const c of ["SIM_QUORUM_UNMET", "SIM_PROVIDER_DISAGREEMENT", "SIM_UNEXPECTED_SUCCESS", "GAS_ESTIMATE_UNAVAILABLE", "GAS_ESTIMATE_MISMATCH", "GAS_ESTIMATE_OUT_OF_RANGE"]) {
      assert.ok((codes.get(c) ?? 0) > 0, `coverage: no case refused ${c} (${JSON.stringify([...codes])})`);
    }
  });
});

// ---------------------------------------------------------------------------------------------------------------------
// E: the quote step. q.callMany({ strictAnswers }) runs every rejected batch through classifyProviderOutcome.
describe("#842 r4 E: the quote step uses the same function (q.callMany strictAnswers)", () => {
  it("a third provider answering the quote batch with ANY JSON-RPC error refuses QUOTE_STATE_MISMATCH (code recorded); no plan", async () => {
    for (const [code, message] of [[3, "execution failed"], [-32000, "out of gas"], [-32603, "internal error"], [-32005, "rate limit exceeded"], [12345, "odd"]]) {
      const e = await execOf([node(), node(), node({ quoteBatch: () => { throw new RpcAnswerError(message, code); } })]);
      assert.equal(e.status, "QUOTE_STATE_MISMATCH", `${code} ${message}: ${e.status} ${String(e.error ?? "")}`);
      assert.match(String(e.error), new RegExp(`code ${code}\\b`));
      assert.equal(e.livePlan, undefined);
    }
  });
  it("a malformed quote batch reply is an answer too (RPC_MALFORMED, a quorum refusal)", async () => {
    const e = await execOf([node(), node(), node({ quoteBatch: () => "0xzz" })]);
    assert.notEqual(e.status, "SIMULATED_READY");
    assert.equal(e.livePlan, undefined);
  });
  it("a third provider with NO answer on the quote batch (network, HTTP 503, 429 past backoff) is left out: the plan is ready", async () => {
    const http503 = () => Object.assign(new RpcTransportError("RPC HTTP 503", { network: true }), { httpStatus: 503 });
    for (const t of [netDown, http503]) {
      const e = await execOf([node(), node(), node({ quoteBatch: () => { throw t(); } })]);
      assert.equal(e.status, "SIMULATED_READY", `${t().message}: ${String(e.error ?? "")}`);
    }
  });
});
