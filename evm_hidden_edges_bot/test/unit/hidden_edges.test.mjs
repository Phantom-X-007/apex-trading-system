/**
 * Offline unit suite for the APEX EVM Hidden Edges Bot (Wave 17-G). No network, no npm packages, no real keys.
 *   node --test evm_hidden_edges_bot/test/unit/hidden_edges.test.mjs
 */
import { describe, it, after } from "node:test";
import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import * as S from "../../rpc_and_safety.mjs";
import * as F from "../../firepit_basket_scanner.mjs";
import * as M from "../../morpho_preliq_watcher.mjs";
import * as E from "../../euler_evc_scanner.mjs";
import * as R from "../../hidden_edges_runner.mjs";

const BOT_DIR = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
const NOW = 1_795_737_600_000; // 2026-11-27T00:00:00Z
const NOW_S = BigInt(NOW / 1000);
const WAD = S.WAD;
const usd = (n) => BigInt(n) * 1_000_000n;
const addr = (n) => `0x${BigInt(n).toString(16).padStart(40, "0")}`;
const SECRET = "SUPERSECRETKEY123";
const SECRET_URL = `https://rpc.example.test/v2/${SECRET}`;

const tmpDirs = [];
function tmp() {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), "hedges-"));
  tmpDirs.push(d);
  return d;
}
after(() => {
  for (const d of tmpDirs) fs.rmSync(d, { recursive: true, force: true });
});
const capture = () => {
  const lines = [];
  return { lines, stdout: { write: (s) => lines.push(String(s)) }, text: () => lines.join("") };
};
const walk = (dir) => fs.readdirSync(dir, { withFileTypes: true }).flatMap((e) => (e.isDirectory() ? walk(path.join(dir, e.name)) : [path.join(dir, e.name)]));
const readAll = (dir) => walk(dir).map((f) => fs.readFileSync(f, "utf8")).join("\n");

/** Deterministic LCG so property tests are reproducible. */
function lcg(seed) {
  let x = BigInt(seed);
  return (n) => {
    x = (x * 6364136223846793005n + 1442695040888963407n) & ((1n << 64n) - 1n);
    return Number((x >> 33n) % BigInt(n));
  };
}

/** A mock chain behind the read-only RPC interface. Handlers answer by (target, function). */
function mockChain({ headNumber = 24_000_000n, headTs = NOW_S, gasPriceWei = 10n ** 9n, logs = [], chainId = "0x1" } = {}) {
  const methods = [];
  const table = new Map();
  const direct = (target, data) => {
    const h = table.get(`${target.toLowerCase()}:${data.slice(0, 10)}`);
    if (!h) throw new Error("no handler");
    return S.abiEncode(h.fn.outTypes, h.impl(S.abiDecode(h.fn.inTypes, `0x${data.slice(10)}`)));
  };
  const api = {
    methods,
    on(target, fn, impl) {
      table.set(`${target.toLowerCase()}:${fn.selector}`, { fn, impl });
      return api;
    },
    async call(method, params = []) {
      methods.push(method);
      S.assertReadOnlyMethod(method);
      if (method === "eth_chainId") return chainId;
      if (method === "eth_getBlockByNumber") return { number: S.toQuantity(headNumber), timestamp: S.toQuantity(headTs), baseFeePerGas: "0x1" };
      if (method === "eth_gasPrice") return S.toQuantity(gasPriceWei);
      if (method === "eth_getLogs") return logs;
      if (method === "eth_call") {
        const [{ to, data }] = params;
        if (to.toLowerCase() === S.MULTICALL3_ADDRESS) {
          const [calls] = S.abiDecode([{ array: { tuple: ["address", "bool", "bytes"] } }], `0x${data.slice(10)}`);
          const rows = calls.map(([target, , callData]) => {
            try {
              return [true, direct(target, callData)];
            } catch {
              return [false, "0x"];
            }
          });
          return S.abiEncode([{ array: { tuple: ["bool", "bytes"] } }], [rows]);
        }
        return direct(to, data);
      }
      throw new Error(`unhandled ${method}`);
    },
  };
  return api;
}
const httpResponse = (obj) => ({ ok: true, status: 200, text: async () => JSON.stringify(obj) });
/** fetch that serves a mockChain over JSON-RPC and records every method that reached the wire. */
function chainFetch(chain, wire = []) {
  return async (_url, init) => {
    const body = JSON.parse(init.body);
    wire.push(body.method);
    return httpResponse({ jsonrpc: "2.0", id: body.id, result: await chain.call(body.method, body.params) });
  };
}

// =================================================================================================================
describe("redactUrl: every log line and error is scrubbed", () => {
  it("keeps only scheme://host for path keys, userinfo, query and fragment", () => {
    assert.equal(S.redactUrl(`failed ${SECRET_URL} now`), "failed https://rpc.example.test/*** now");
    assert.equal(S.redactUrl("https://user:pw@rpc.example.test/x"), "https://rpc.example.test/***");
    assert.equal(S.redactUrl("wss://node.example.test:8546/ws?apikey=abc#frag"), "wss://node.example.test:8546/***");
    assert.equal(S.redactUrl("see https://rpc.example.test."), "see https://rpc.example.test.");
  });
  it("accepts Errors and non-strings and never throws", () => {
    assert.equal(S.redactUrl(new Error(`boom ${SECRET_URL}`)), "boom https://rpc.example.test/***");
    assert.equal(S.redactUrl(null), "");
    assert.equal(S.redactUrl(undefined), "");
    assert.equal(S.redactUrl(12345), "12345");
    assert.equal(S.redactUrl({ get message() { throw new Error("x"); } }), "[unprintable]");
  });
  it("redacts before truncating so a cut URL cannot keep part of its key", () => {
    const t = S.errText(`${SECRET_URL}/more`, 30);
    assert.ok(!t.includes("SECRET"));
    assert.ok(!S.errText(new Error(`x ${SECRET_URL}`)).includes(SECRET));
  });
  it("safeJson serializes BigInt and redacts embedded URLs", () => {
    const j = S.safeJson({ n: 12345678901234567890n, e: `bad ${SECRET_URL}` });
    assert.ok(j.includes('"n":"12345678901234567890"'));
    assert.ok(!j.includes(SECRET));
  });
  it("SafetyError and RPC errors redact their message at construction", () => {
    assert.ok(!new S.SafetyError("X", `at ${SECRET_URL}`).message.includes(SECRET));
    assert.ok(!new S.RpcTransportError(`at ${SECRET_URL}`).message.includes(SECRET));
    assert.ok(!new S.RpcAnswerError(`at ${SECRET_URL}`, -1).message.includes(SECRET));
  });
});

describe("keccak256, ABI and strict validators", () => {
  it("matches the canonical Keccak-256 vectors and well-known selectors", () => {
    assert.equal(S.keccak256(""), "0xc5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a470");
    assert.equal(S.keccak256("abc"), "0x4e03657aea45a94fc7d47ba826c8d667c0d1e6e33a64a036ec44f58fa12d6c45");
    assert.equal(S.selector("balanceOf(address)"), "0x70a08231");
    assert.equal(S.selector("transfer(address,uint256)"), "0xa9059cbb");
    assert.equal(S.selector("decimals()"), "0x313ce567");
    assert.equal(S.selector("aggregate3((address,bool,bytes)[])"), "0x82ad56cb");
    assert.notEqual(S.keccak256("abc"), "0x3a985da74fe225b2045c172d6bd390bd855f086e3e9d525b46bfe24511431532"); // sha3-256, not Keccak
  });
  it("round-trips static, dynamic, array and tuple values", () => {
    const types = ["uint256", "int256", "address", "bool", "bytes32", "bytes", "address[]", { array: { tuple: ["address", "bool", "bytes"] } }];
    const values = [123456789012345678901234567890n, -42n, addr(0xabc), true, `0x${"11".repeat(32)}`, "0xdeadbeef", [addr(1), addr(2)], [[addr(3), false, "0x"], [addr(4), true, "0x0102"]]];
    const out = S.abiDecode(types, S.abiEncode(types, values));
    assert.deepEqual(out, values);
  });
  it("rejects out-of-range encodes and malformed decodes (fail closed)", () => {
    assert.throws(() => S.abiEncode(["uint8"], [256n]), /ABI_ENCODE_ERROR/);
    assert.throws(() => S.abiEncode(["uint256"], [-1n]), /ABI_ENCODE_ERROR/);
    assert.throws(() => S.abiEncode(["address"], ["0x1234"]), /INVALID_INPUT/);
    assert.throws(() => S.abiDecode(["uint256"], "0x1234"), /ABI_DECODE_ERROR/);
    assert.throws(() => S.abiDecode(["address"], `0x${"ff".repeat(32)}`), /dirty high bits/);
    assert.throws(() => S.abiDecode(["bool"], `0x${"00".repeat(31)}02`), /bool out of range/);
    assert.throws(() => S.abiDecode(["bytes"], `0x${"00".repeat(31)}20${"ff".repeat(32)}`), /ABI_DECODE_ERROR/); // length beyond data
    assert.throws(() => S.abiDecode(["uint256"], "not hex"), /ABI_DECODE_ERROR/);
  });
  it("parses decimals strictly (no exponent, sign, excess precision) and formats back", () => {
    assert.equal(S.parseDecimalToScaled("x", "12.5", 6), 12_500_000n);
    assert.equal(S.parseDecimalToScaled("x", "0", 6), 0n);
    for (const bad of ["1e3", "-1", "1.1234567", "", "abc", "1,5", " ", "NaN", "Infinity"]) assert.throws(() => S.parseDecimalToScaled("x", bad, 6), /INVALID_INPUT/, bad);
    assert.equal(S.formatScaled(12_500_000n, 6), "12.5");
    assert.equal(S.formatScaled(-5n, 2), "-0.05");
  });
  it("validators reject negative, non-BigInt, overflow and malformed inputs", () => {
    assert.throws(() => S.reqBig("x", -1n), /INVALID_INPUT/);
    assert.throws(() => S.reqBig("x", 5), /must be a BigInt/);
    assert.throws(() => S.reqBig("x", NaN), /must be a BigInt/);
    assert.throws(() => S.reqBig("x", 10n ** 61n), /INVALID_INPUT/);
    assert.throws(() => S.reqBps("x", 10_000n), /INVALID_INPUT/);
    assert.throws(() => S.reqAddress("a", "0xabc"), /INVALID_INPUT/);
    assert.throws(() => S.reqBytes32("b", "0x12"), /INVALID_INPUT/);
    assert.equal(S.reqAddress("a", `0x${"AB".repeat(20)}`), `0x${"ab".repeat(20)}`);
    assert.equal(S.mulDivCeil(10n, 1n, 3n), 4n);
    assert.equal(S.mulDivFloor(10n, 1n, 3n), 3n);
    assert.throws(() => S.mulDivCeil(1n, 1n, 0n), /INVALID_INPUT/);
  });
  it("strict RPC quantities: no empty, no non-hex, no > 256 bits (W69 r2: leading zeros are the same number)", () => {
    assert.equal(S.quantityToBig("0x0"), 0n);
    assert.equal(S.quantityToBig("0x10"), 16n);
    assert.equal(S.quantityToBig("0x01"), 1n);
    for (const bad of ["0x", "10", "0xzz", `0x${"0".repeat(65)}`, null, 5]) assert.throws(() => S.quantityToBig(bad), /RPC_MALFORMED/, String(bad));
  });
});

describe("read-only JSON-RPC client, failover and Multicall3", () => {
  it("refuses every non-allowlisted method BEFORE touching the network", async () => {
    let fetched = 0;
    const rpc = S.makeRpc(SECRET_URL, { fetchImpl: async () => { fetched++; return httpResponse({}); }, retries: 0 });
    for (const m of ["eth_sendRawTransaction", "eth_sendTransaction", "eth_sign", "personal_sign", "debug_traceCall", "anything"]) {
      await assert.rejects(() => rpc.call(m, []), /RPC_METHOD_FORBIDDEN/, m);
    }
    assert.equal(fetched, 0);
    assert.ok([...S.READ_ONLY_METHODS].every((m) => !/send|sign|raw/i.test(m)));
    assert.equal(S.BROADCAST_CAPABLE, false);
  });
  it("answers allowlisted calls, validates ids and results, and never leaks the URL key", async () => {
    const ok = S.makeRpc(SECRET_URL, { fetchImpl: async (_u, init) => httpResponse({ jsonrpc: "2.0", id: JSON.parse(init.body).id, result: "0x1" }), retries: 0 });
    assert.equal(await ok.call("eth_chainId"), "0x1");
    const badId = S.makeRpc(SECRET_URL, { fetchImpl: async () => httpResponse({ jsonrpc: "2.0", id: 999, result: "0x1" }), retries: 0 });
    await assert.rejects(() => badId.call("eth_chainId"), /id mismatch/);
    const noResult = S.makeRpc(SECRET_URL, { fetchImpl: async (_u, i) => httpResponse({ jsonrpc: "2.0", id: JSON.parse(i.body).id }), retries: 0 });
    await assert.rejects(() => noResult.call("eth_chainId"), /missing result/);
    const html = S.makeRpc(SECRET_URL, { fetchImpl: async () => ({ ok: true, status: 200, text: async () => "<html>" }), retries: 0 });
    await assert.rejects(() => html.call("eth_chainId"), /non-JSON/);
    const leaky = S.makeRpc(SECRET_URL, { fetchImpl: async () => { throw new Error(`connect ECONNREFUSED ${SECRET_URL}`); }, retries: 0 });
    await assert.rejects(() => leaky.call("eth_chainId"), (e) => e.transport === true && !e.message.includes(SECRET));
    const http500 = S.makeRpc(SECRET_URL, { fetchImpl: async () => ({ ok: false, status: 503, text: async () => "" }), retries: 0 });
    await assert.rejects(() => http500.call("eth_chainId"), (e) => e.network === true && !e.message.includes(SECRET));
  });
  it("treats a JSON-RPC error as an answer (RpcAnswerError), not an outage", async () => {
    const rpc = S.makeRpc(SECRET_URL, { fetchImpl: async (_u, i) => httpResponse({ jsonrpc: "2.0", id: JSON.parse(i.body).id, error: { code: 3, message: "execution reverted" } }), retries: 0 });
    await assert.rejects(() => rpc.call("eth_call", [{}, "latest"]), (e) => e instanceof S.RpcAnswerError && e.code === 3);
  });
  it("fails over on transport errors only, retries the primary later, and bans a wrong chain", async () => {
    const calls = [];
    let primaryDown = true;
    const factory = (url) => ({
      redacted: S.redactUrl(url),
      call: async (m) => {
        calls.push(url);
        if (url.includes("primary") && primaryDown) throw new S.RpcTransportError("down");
        if (url.includes("wrongchain") && m === "eth_chainId") return "0x89";
        return m === "eth_chainId" ? "0x1" : "0xabc";
      },
    });
    let t = 1_000;
    const switches = [];
    const rpc = S.makeFailoverRpc([`https://primary.test/${SECRET}`, "https://backup.test/k"], { clientFactory: factory, now: () => t, primaryRetryMs: 60_000, onSwitch: (a, b) => switches.push([a, b]) });
    assert.equal(await rpc.call("eth_blockNumber"), "0xabc");
    assert.deepEqual(switches, [["https://primary.test/***", "https://backup.test/***"]]);
    assert.equal(rpc.activeEndpoint, "https://backup.test/***");
    primaryDown = false;
    t += 61_000; // the primary is probed again after primaryRetryMs
    await rpc.call("eth_blockNumber");
    assert.equal(rpc.activeEndpoint, "https://primary.test/***");

    const answerFactory = (url) => ({ redacted: url, call: async () => { if (url.includes("a.test")) throw new S.RpcAnswerError("revert", 3); return "0x1"; } });
    const rpc2 = S.makeFailoverRpc(["https://a.test", "https://b.test"], { clientFactory: answerFactory });
    await assert.rejects(() => rpc2.call("eth_call", []), S.RpcAnswerError); // never retried elsewhere

    const rpc3 = S.makeFailoverRpc(["https://wrongchain.test", "https://good.test"], { clientFactory: factory, expectChainId: 1 });
    assert.equal(await rpc3.call("eth_blockNumber"), "0xabc");
    assert.equal(rpc3.activeEndpoint, "https://good.test");

    const allDown = S.makeFailoverRpc(["https://x.test"], { clientFactory: () => ({ redacted: "x", call: async () => { throw new S.RpcTransportError("down"); } }) });
    await assert.rejects(() => allDown.call("eth_blockNumber"), /RPC_ALL_ENDPOINTS_FAILED/);
    assert.throws(() => S.makeFailoverRpc([]), /RPC_NO_ENDPOINTS/);
    assert.throws(() => S.makeRpc("ftp://x"), /RPC_URL_INVALID/);
  });
  it("Multicall3 aggregate3 chunks, preserves order, decodes strictly and fails closed on a length mismatch", async () => {
    const tok = addr(0x77);
    const chain = mockChain();
    chain.on(tok, F.ABI.balanceOf, ([who]) => [BigInt(who) * 3n]);
    const items = Array.from({ length: 400 }, (_, i) => ({ target: tok, fn: F.ABI.balanceOf, args: [addr(i + 1)] }));
    const res = await S.callMany(chain, items, { chunkSize: 150 });
    assert.equal(res.length, 400);
    assert.equal(res[0].value[0], 3n);
    assert.equal(res[399].value[0], 1200n);
    assert.equal(chain.methods.filter((m) => m === "eth_call").length, 3);
    const unknown = await S.callMany(chain, [{ target: addr(0x99), fn: F.ABI.decimals, args: [] }]);
    assert.deepEqual(unknown[0], { ok: false, error: "CALL_REVERTED", value: null });
    const short = { call: async () => S.abiEncode([{ array: { tuple: ["bool", "bytes"] } }], [[]]) };
    await assert.rejects(() => S.multicall3(short, [{ target: tok, callData: "0x" }]), /MULTICALL_LENGTH_MISMATCH/);
  });
});

describe("HALT kill switch, circuit breaker, atomic persistence", () => {
  it("HALT file halts; absence does not; an unreadable HALT fails closed", () => {
    const dir = tmp();
    assert.equal(S.checkHalt(dir).halted, false);
    assert.equal(S.checkHalt(path.join(dir, "nope")).halted, false);
    S.writeHalt(dir, `manual stop ${SECRET_URL}`);
    const h = S.checkHalt(dir);
    assert.equal(h.halted, true);
    assert.ok(!h.reason.includes(SECRET));
    const dir2 = tmp();
    fs.mkdirSync(path.join(dir2, "HALT")); // exists but cannot be read as a file
    assert.deepEqual(S.checkHalt(dir2), { halted: true, reason: "HALT_CHECK_ERROR" });
  });
  it("trips on rolling revert gas, writes HALT, and prunes entries outside the window", () => {
    const dir = tmp();
    let t = 1_000_000;
    const b = S.createCircuitBreaker({ stateDir: dir, maxRollingRevertGasUsdMicro: usd(10), windowS: 100, maxConsecutiveReverts: 99, now: () => t });
    assert.equal(b.status().tripped, false);
    assert.equal(b.recordRevert({ gasUsdMicro: usd(6) }).tripped, false);
    t += 10_000;
    const ev = b.recordRevert({ gasUsdMicro: usd(5) });
    assert.equal(ev.tripped, true);
    assert.deepEqual(ev.reasons, ["ROLLING_REVERT_GAS_EXCEEDED"]);
    assert.equal(ev.rollingRevertGasUsdMicro, usd(11));
    assert.equal(S.checkHalt(dir).halted, true);
    t += 200_000; // both reverts age out of the 100 s window
    assert.equal(b.status().tripped, false);
    assert.equal(b.status().revertsInWindow, 0);
  });
  it("trips on consecutive reverts and a success resets the streak", () => {
    const dir = tmp();
    const b = S.createCircuitBreaker({ stateDir: dir, maxRollingRevertGasUsdMicro: usd(1000), windowS: 3600, maxConsecutiveReverts: 3, now: () => 5_000 });
    b.recordRevert({ gasUsdMicro: 1n });
    b.recordRevert({ gasUsdMicro: 1n });
    assert.equal(b.recordSuccess().consecutiveReverts, 0);
    b.recordRevert({ gasUsdMicro: 1n });
    b.recordRevert({ gasUsdMicro: 1n });
    const ev = b.recordRevert({ gasUsdMicro: 1n });
    assert.deepEqual(ev.reasons, ["CONSECUTIVE_REVERTS"]);
    assert.equal(S.checkHalt(dir).halted, true);
  });
  it("persists across instances and exactly-at-limit gas is allowed (strictly greater trips)", () => {
    const dir = tmp();
    const mk = () => S.createCircuitBreaker({ stateDir: dir, maxRollingRevertGasUsdMicro: usd(10), windowS: 3600, maxConsecutiveReverts: 99, now: () => 7_000 });
    mk().recordRevert({ gasUsdMicro: usd(10) });
    assert.equal(mk().status().tripped, false);
    assert.equal(mk().status().rollingRevertGasUsdMicro, usd(10));
    assert.equal(mk().recordRevert({ gasUsdMicro: 1n }).tripped, true);
  });
  it("corrupt or tampered breaker state counts as TRIPPED and halts (fail closed)", () => {
    for (const garbage of ["{not json", JSON.stringify({ schema: "other", reverts: [], consecutive: 0 }), JSON.stringify({ schema: S.SCHEMA_VERSION, reverts: [{ ts: -1, gasUsdMicro: "5" }], consecutive: 0 }), JSON.stringify({ schema: S.SCHEMA_VERSION, reverts: [{ ts: 1, gasUsdMicro: "-5" }], consecutive: 0 })]) {
      const dir = tmp();
      fs.writeFileSync(path.join(dir, "breaker_state.json"), garbage);
      const b = S.createCircuitBreaker({ stateDir: dir, now: () => 1 });
      const st = b.status();
      assert.equal(st.tripped, true, garbage);
      assert.ok(st.reasons[0].startsWith("BREAKER_STATE"));
      assert.equal(b.recordRevert({ gasUsdMicro: 1n }).tripped, true);
      assert.equal(S.checkHalt(dir).halted, true);
    }
    assert.throws(() => S.createCircuitBreaker({ stateDir: tmp(), maxConsecutiveReverts: 0 }), /INVALID_INPUT/);
  });
  it("atomicWriteFileSync replaces content without leaving temp files", () => {
    const dir = tmp();
    const f = path.join(dir, "s.json");
    S.atomicWriteFileSync(f, "one");
    S.atomicWriteFileSync(f, "two");
    assert.equal(fs.readFileSync(f, "utf8"), "two");
    assert.deepEqual(fs.readdirSync(dir), ["s.json"]);
  });
  it("appendEvent rotates events.jsonl by size and keeps a bounded number of files", () => {
    const dir = tmp();
    const f = path.join(dir, "events.jsonl");
    for (let i = 0; i < 40; i++) S.appendEvent(f, { i, pad: "x".repeat(40) }, { maxBytes: 400, keep: 3 });
    const names = fs.readdirSync(dir).sort();
    assert.deepEqual(names, ["events.jsonl", "events.jsonl.1", "events.jsonl.2", "events.jsonl.3"]);
    assert.ok(fs.statSync(f).size <= 400);
    assert.ok(fs.readFileSync(f, "utf8").trim().split("\n").every((l) => JSON.parse(l).i >= 0));
  });
  it("loadEnvFile parses KEY=VALUE, never overrides, and ignores junk", () => {
    const dir = tmp();
    const f = path.join(dir, ".env");
    fs.writeFileSync(f, '# c\nA=1\nB="two words"\nbad line\nlower=x\nC=\nA=2\n');
    const env = { C: "keep" };
    assert.equal(S.loadEnvFile(f, env), true);
    assert.deepEqual(env, { C: "keep", A: "1", B: "two words" });
    assert.equal(S.loadEnvFile(path.join(dir, "missing"), env), false);
  });
});

// =================================================================================================================
describe("Firepit TokenJar long-tail basket optimizer", () => {
  const tok = (id, spot, over = {}) => ({ tokenId: addr(id), symbol: `T${id}`, spotValueUsdMicro: usd(spot), dexUnwindSlippageBps: 0n, dexSwapFeeBps: 0n, marginalSwapGasUsdMicro: usd(2), feeOnTransfer: false, illiquid: false, blocked: false, ...over });
  const opp = (balances, over = {}) => ({ opportunityId: "t:firepit", chain: "ethereum", tokenJarId: "jar", thresholdUniWad: 4000n * WAD, uniPriceUsdWad: 10n * WAD, uniBuySlippageBps: 0n, baseReleaseGasUsdMicro: usd(100), flashLoanFeeBps: 0n, timestampMs: NOW, balances, ...over });
  const cfg = { minNetProfitUsdMicro: usd(25), maxTokensPerRelease: 64, maxTelemetryAgeMs: 30_000 };

  it("matches a hand-computed exact worked example", () => {
    // fixed = 4000 UNI x $10 = $40,000 + $100 gas. Tokens: $30,000, $20,000, $5,000, $1 (dust). No fees or slippage.
    const r = F.optimizeFirepitRelease(opp([tok(1, 30_000), tok(2, 20_000), tok(3, 5_000), tok(4, 1)]), cfg, NOW);
    assert.equal(r.uniBurnSpotUsdMicro, usd(40_000));
    assert.equal(r.fixedReleaseCostUsdMicro, usd(40_100));
    assert.equal(r.excludedDustCount, 1);
    assert.deepEqual(r.selectedTokenIds, [addr(1), addr(2), addr(3)]);
    assert.equal(r.selectedGrossSpotUsdMicro, usd(55_000));
    assert.equal(r.selectedMarginalGasUsdMicro, usd(6));
    assert.equal(r.selectedNetContributionUsdMicro, usd(54_994));
    assert.equal(r.longTailBasketNetUsdMicro, usd(14_894)); // 54,994 - 40,100
    assert.equal(r.action, "EXECUTE");
    assert.equal(r.skipReason, null);
    assert.equal(r.zeroBpFlashFinancing, true);
  });
  it("excludes fee-on-transfer, illiquid, blocked and dust tokens unconditionally", () => {
    const r = F.optimizeFirepitRelease(opp([tok(1, 50_000), tok(2, 90_000, { feeOnTransfer: true }), tok(3, 90_000, { illiquid: true }), tok(4, 90_000, { blocked: true }), tok(5, 90_000, { feeOnTransfer: true, illiquid: true }), tok(6, 1)]), cfg, NOW);
    assert.deepEqual(r.selectedTokenIds, [addr(1)]);
    assert.equal(r.excludedFeeOnTransferCount, 2);
    assert.equal(r.excludedIlliquidCount, 2);
    assert.equal(r.excludedBlockedCount, 1);
    assert.equal(r.excludedDustCount, 1);
    const why = Object.fromEntries(r.tokenEvaluations.map((t) => [t.tokenId, t.exclusionReason]));
    assert.equal(why[addr(2)], "EXCLUDED_FEE_ON_TRANSFER");
    assert.equal(why[addr(3)], "EXCLUDED_ILLIQUID");
    assert.equal(why[addr(4)], "EXCLUDED_BLOCKED");
    assert.equal(why[addr(5)], "EXCLUDED_FEE_ON_TRANSFER_AND_ILLIQUID");
    assert.equal(why[addr(6)], "EXCLUDED_DUST_BELOW_MARGINAL_GAS");
  });
  it("proves the long-tail basket reaches breakeven 5-15% earlier than a naive top-4 bot (sample jar)", () => {
    const r = F.optimizeFirepitRelease(F.sampleFirepitOpportunity(NOW), F.FIREPIT_DEFAULTS, NOW);
    assert.equal(r.selectedTokenCount, 24);
    assert.equal(r.naiveTop4TokenIds.length, 4);
    assert.ok(r.breakevenEarlierBps >= 500n && r.breakevenEarlierBps <= 1500n, `earlier ${r.breakevenEarlierPct}%`);
    assert.equal(r.breakevenEarlierPct, "10.64");
    assert.ok(r.longTailAlphaUsdMicro > 0n);
    assert.equal(r.longTailAlphaUsdMicro, r.longTailBasketNetUsdMicro - r.naiveTop4NetUsdMicro);
    // the same ratio from first principles: 1 - top4 contribution / full-basket contribution
    assert.equal(r.breakevenEarlierBps, ((r.selectedNetContributionUsdMicro - r.naiveTop4ContributionUsdMicro) * 10_000n) / r.selectedNetContributionUsdMicro);
  });
  it("beats a top-4 bot outright when only the long tail clears the UNI burn", () => {
    // top-4 = 4 x $9,500 = $38,000 < $40,100 fixed (naive bot cannot fire); 30 tail tokens x $300 push the basket over.
    const bal = [1, 2, 3, 4].map((i) => tok(i, 9_500));
    for (let i = 0; i < 30; i++) bal.push(tok(100 + i, 300));
    const r = F.optimizeFirepitRelease(opp(bal), cfg, NOW);
    assert.ok(r.naiveTop4NetUsdMicro < 0n);
    assert.ok(r.longTailBasketNetUsdMicro > 0n);
    assert.equal(r.beatsNaiveTop4EarlyBreakeven, true);
    assert.equal(r.action, "EXECUTE");
  });
  it("conserves PnL exactly: gross - cost = net = contribution - fixed, and the simulator reconciles", () => {
    const r = F.optimizeFirepitRelease(F.sampleFirepitOpportunity(NOW), F.FIREPIT_DEFAULTS, NOW);
    assert.equal(r.grossProfitUsdMicro - r.totalCostUsdMicro, r.rawNetProfitUsdMicro);
    assert.equal(r.selectedNetContributionUsdMicro - r.fixedReleaseCostUsdMicro, r.rawNetProfitUsdMicro);
    assert.equal(r.totalCostUsdMicro, r.fixedReleaseCostUsdMicro + r.selectedUnwindCostUsdMicro + r.selectedMarginalGasUsdMicro);
    const plan = F.planFirepitRelease(r);
    assert.equal(plan.simulation.consistent, true);
    assert.equal(plan.simulation.simulatedNetUsdMicro, r.rawNetProfitUsdMicro);
    assert.equal(plan.dryRun, true);
    assert.equal(plan.broadcast, false);
    assert.equal(plan.wouldExecute, true);
  });
  it("rounds costs UP so the optimizer never overstates profit", () => {
    const r = F.optimizeFirepitRelease(opp([tok(1, 50_000, { dexSwapFeeBps: 1n })]), cfg, NOW);
    assert.equal(r.tokenEvaluations[0].dexSwapFeeUsdMicro, usd(5)); // 50,000 x 1 bp exactly
    const odd = F.optimizeFirepitRelease(opp([{ ...tok(1, 0), spotValueUsdMicro: 12_345_678n, dexSwapFeeBps: 7n }], { thresholdUniWad: WAD }), { ...cfg, minNetProfitUsdMicro: 1n }, NOW);
    assert.equal(odd.tokenEvaluations[0].dexSwapFeeUsdMicro, S.mulDivCeil(12_345_678n, 7n, 10_000n));
  });
  it("honors the max-tokens-per-release cap with the exact top-k optimum (brute-force property check)", () => {
    const rnd = lcg(42);
    for (let trial = 0; trial < 120; trial++) {
      const n = 3 + rnd(5);
      const bal = Array.from({ length: n }, (_, i) => tok(i + 1, 3 + rnd(900), { dexSwapFeeBps: BigInt(rnd(20)), dexUnwindSlippageBps: BigInt(rnd(30)), marginalSwapGasUsdMicro: BigInt(rnd(4_000_000)) }));
      const cap = 1 + rnd(n);
      const r = F.optimizeFirepitRelease(opp(bal, { thresholdUniWad: 1n * WAD, uniPriceUsdWad: 1n * WAD }), { ...cfg, maxTokensPerRelease: cap, minNetProfitUsdMicro: 1n }, NOW);
      const safe = r.tokenEvaluations.filter((t) => t.exclusionReason === null || t.exclusionReason === "EXCLUDED_MAX_TOKENS_PER_RELEASE_CAP");
      let best = 0n;
      for (let mask = 0; mask < 1 << safe.length; mask++) {
        let bits = 0;
        let sum = 0n;
        safe.forEach((t, i) => {
          if (mask & (1 << i)) {
            bits++;
            sum += t.netMarginalContributionUsdMicro;
          }
        });
        if (bits <= cap && sum > best) best = sum;
      }
      assert.equal(r.selectedNetContributionUsdMicro, best, `trial ${trial}`);
      assert.ok(r.selectedTokenCount <= cap);
      assert.equal(r.excludedCapCount, safe.length - r.selectedTokenCount);
    }
  });
  it("fails closed: stale, future, empty, sub-breakeven and sub-hurdle all SKIP", () => {
    const base = opp([tok(1, 50_000)]);
    assert.equal(F.optimizeFirepitRelease(base, cfg, NOW + 31_000).skipReason, "STALE_TELEMETRY");
    assert.equal(F.optimizeFirepitRelease(base, cfg, NOW - 1).skipReason, "FUTURE_TELEMETRY");
    assert.equal(F.optimizeFirepitRelease(opp([tok(1, 1, { illiquid: true })]), cfg, NOW).skipReason, "NO_SAFE_PROFITABLE_TOKENS_IN_JAR");
    assert.equal(F.optimizeFirepitRelease(opp([tok(1, 30_000)]), cfg, NOW).skipReason, "BASKET_BELOW_UNI_BURN_BREAKEVEN");
    assert.equal(F.optimizeFirepitRelease(opp([tok(1, 40_110)]), cfg, NOW).skipReason, "BELOW_MIN_NET_PROFIT_HURDLE"); // net $8 < $25
    const skipped = F.optimizeFirepitRelease(base, cfg, NOW + 31_000);
    assert.equal(skipped.action, "SKIP");
    assert.equal(skipped.executableNetProfitUsdMicro, 0n);
    assert.equal(F.planFirepitRelease(skipped).wouldExecute, false);
  });
  it("rejects malformed inputs instead of guessing", () => {
    assert.throws(() => F.optimizeFirepitRelease(opp([]), cfg, NOW), /INVALID_INPUT/);
    assert.throws(() => F.optimizeFirepitRelease(opp([tok(1, 5), tok(1, 6)]), cfg, NOW), /duplicate/);
    assert.throws(() => F.optimizeFirepitRelease(opp([{ ...tok(1, 5), spotValueUsdMicro: -1n }]), cfg, NOW), /INVALID_INPUT/);
    assert.throws(() => F.optimizeFirepitRelease(opp([{ ...tok(1, 5), spotValueUsdMicro: 5 }]), cfg, NOW), /BigInt/);
    assert.throws(() => F.optimizeFirepitRelease(opp([{ ...tok(1, 5), spotValueUsdMicro: NaN }]), cfg, NOW), /BigInt/);
    assert.throws(() => F.optimizeFirepitRelease(opp([tok(1, 5, { dexSwapFeeBps: 6000n, dexUnwindSlippageBps: 4000n })]), cfg, NOW), /10000/);
    assert.throws(() => F.optimizeFirepitRelease(opp([tok(1, 5)], { thresholdUniWad: 0n }), cfg, NOW), /INVALID_INPUT/);
    assert.throws(() => F.optimizeFirepitRelease(opp([tok(1, 5)], { timestampMs: -1 }), cfg, NOW), /INVALID_INPUT/);
    assert.throws(() => F.optimizeFirepitRelease(opp([tok(1, 5, { feeOnTransfer: "yes" })]), cfg, NOW), /boolean/);
  });
  it("collects a real-looking jar through Multicall3: fee-on-transfer flag, decimals mismatch, stale head and quotes", async () => {
    const jar = addr(0x1a1);
    const weth = addr(0xe1);
    const usdc = addr(0xe2);
    const tax = addr(0xe3);
    const lying = addr(0xe4);
    const mk = (headTs) => {
      const c = mockChain({ headTs });
      c.on(weth, F.ABI.balanceOf, () => [20n * WAD]).on(weth, F.ABI.decimals, () => [18n]);
      c.on(usdc, F.ABI.balanceOf, () => [25_000n * 1_000_000n]).on(usdc, F.ABI.decimals, () => [6n]);
      c.on(tax, F.ABI.balanceOf, () => [5_000n * WAD]).on(tax, F.ABI.decimals, () => [18n]);
      c.on(lying, F.ABI.balanceOf, () => [9_000n * WAD]).on(lying, F.ABI.decimals, () => [9n]); // chain says 9, list says 18
      return c;
    };
    const q = (price) => ({ priceUsd: price, unwindSlippageBps: "10", swapFeeBps: "5", marginalGasUsd: "3" });
    const files = {
      tl: [{ address: weth, symbol: "WETH", decimals: 18 }, { address: usdc, symbol: "USDC", decimals: 6 }, { address: tax, symbol: "TAX", decimals: 18, feeOnTransfer: true }, { address: lying, symbol: "LIE", decimals: 18 }],
      q: { generatedAtMs: NOW - 5_000, uniPriceUsd: "7.5", uniBuySlippageBps: "25", baseReleaseGasUsd: "40", tokens: { [weth]: q("2000"), [usdc]: q("1"), [tax]: q("1"), [lying]: q("1") } },
    };
    const readFile = (_n, f) => files[f];
    const cfg2 = F.firepitConfigFromEnv({ FIREPIT_RPC_URLS: "https://x.test", FIREPIT_TOKEN_JAR: jar, FIREPIT_TOKEN_LIST_FILE: "tl", FIREPIT_QUOTES_FILE: "q" });
    const chain = mk(NOW_S);
    const out = await F.scanFirepit({ cfg: cfg2, rpc: chain, nowMs: NOW, readFile });
    assert.equal(out.status, "OK");
    const r = out.results[0];
    assert.deepEqual([...r.selectedTokenIds].sort(), [usdc, weth].sort());
    assert.equal(r.excludedFeeOnTransferCount, 1);
    assert.equal(r.excludedBlockedCount, 1); // decimals mismatch is blocked
    assert.equal(r.selectedGrossSpotUsdMicro, usd(40_000) + usd(25_000));
    assert.equal(out.plans.length, 1);
    assert.ok(chain.methods.every((m) => S.READ_ONLY_METHODS.has(m)));

    const stale = await F.scanFirepit({ cfg: cfg2, rpc: mk(NOW_S - 1000n), nowMs: NOW, readFile });
    assert.equal(stale.status, "ERROR");
    assert.equal(stale.error, "STALE_HEAD");
    const oldQuotes = await F.scanFirepit({ cfg: cfg2, rpc: chain, nowMs: NOW, readFile: (_n, f) => (f === "q" ? { ...files.q, generatedAtMs: NOW - 999_000 } : files[f]) });
    assert.equal(oldQuotes.error, "STALE_QUOTES");
    const noQuote = await F.scanFirepit({ cfg: cfg2, rpc: chain, nowMs: NOW, readFile: (_n, f) => (f === "q" ? { ...files.q, tokens: { [weth]: q("2000") } } : files[f]) });
    assert.equal(noQuote.status, "OK");
    assert.ok(noQuote.results[0].excludedIlliquidCount >= 2); // a token without a quote is illiquid, never priced at a guess
  });
  it("reads UNCONFIGURED (not a crash) when nothing is set, and DISABLED when switched off", async () => {
    const un = await F.scanFirepit({ cfg: F.firepitConfigFromEnv({}), nowMs: NOW });
    assert.equal(un.status, "UNCONFIGURED");
    assert.equal((await F.scanFirepit({ cfg: F.firepitConfigFromEnv({ FIREPIT_ENABLED: "0" }), nowMs: NOW })).status, "DISABLED");
    assert.throws(() => F.firepitConfigFromEnv({ FIREPIT_ENABLED: "yes" }), /FLAG_MALFORMED/);
  });
});

// =================================================================================================================
describe("Morpho PreLiquidation + AdaptiveCurveIRM exact-block predictor", () => {
  const RAY = S.RAY;
  const near = (a, b, tol) => (a > b ? a - b : b - a) <= tol;

  it("fixed-point exp/ln are accurate to ~1e-24 and invert each other", () => {
    assert.ok(near(M.expRay(RAY), 2_718_281_828_459_045_235_360_287_471n, 10n ** 4n)); // e
    assert.ok(near(M.lnRay(2n * RAY), 693_147_180_559_945_309_417_232_121n, 10n ** 4n)); // ln 2
    assert.ok(near(M.lnRay(3n * RAY), 1_098_612_288_668_109_691_395_245_236n, 10n ** 4n)); // ln 3
    assert.ok(near(M.expRay(-2n * RAY), 135_335_283_236_612_691_893_999_494n, 10n ** 4n));
    assert.equal(M.expRay(0n), RAY);
    assert.equal(M.lnRay(RAY), 0n);
    for (const x of [RAY / 3n, 5n * RAY, 123n * RAY / 7n, RAY + 1n]) assert.ok(near(M.expRay(M.lnRay(x)), x, x / 10n ** 21n + 1n));
    assert.throws(() => M.lnRay(0n), /MATH_RANGE/);
    assert.throws(() => M.expRay(101n * RAY), /MATH_RANGE/);
  });
  it("closed-form inversion lands on the exact second in every IRM regime", () => {
    const regimes = [
      { name: "accelerating u=95%", u: 950n * 10n ** 15n, apr: 40n * 10n ** 15n },
      { name: "neutral u=90% (k=0)", u: 900n * 10n ** 15n, apr: 40n * 10n ** 15n },
      { name: "decelerating u=50%", u: 500n * 10n ** 15n, apr: 80n * 10n ** 15n },
      { name: "saturating at max u=100%", u: WAD, apr: 1_500n * 10n ** 15n },
      { name: "already at max rate", u: 990n * 10n ** 15n, apr: 2n * WAD },
      { name: "floor u=0%", u: 0n, apr: 3n * 10n ** 15n },
      { name: "below-min rate clamps to 0.1%", u: 700n * 10n ** 15n, apr: 10n ** 12n },
    ];
    for (const { name, u, apr } of regimes) {
      for (const [from, to] of [[800n * 10n ** 15n, 860n * 10n ** 15n], [859n * 10n ** 15n, 860n * 10n ** 15n], [860n * 10n ** 15n, 915n * 10n ** 15n]]) {
        const p = M.predictAdaptiveIrmBreachSeconds({ currentLtvWad: from, targetLtvWad: to, utilizationWad: u, rateAtTargetAprWad: apr });
        assert.ok(p.seconds > 0n, name);
        const at = (s) => M.accrueLtvWad({ ltvWad: from, seconds: s, utilizationWad: u, rateAtTargetAprWad: apr });
        assert.ok(at(p.seconds + 1n) >= to - 2n, `${name}: LTV(T+1) reaches the target`);
        assert.ok(at(p.seconds - 2n) < to, `${name}: LTV(T-2) is still below the target`);
      }
    }
  });
  it("IRM acceleration pulls the breach forward vs a constant-APR model; deceleration pushes it back", () => {
    const acc = M.predictAdaptiveIrmBreachSeconds({ currentLtvWad: 800n * 10n ** 15n, targetLtvWad: 860n * 10n ** 15n, utilizationWad: 950n * 10n ** 15n, rateAtTargetAprWad: 40n * 10n ** 15n });
    assert.ok(acc.irmAccelerating);
    assert.ok(acc.pullForwardSeconds > 0n);
    assert.equal(acc.staticSeconds - acc.seconds, acc.pullForwardSeconds);
    const dec = M.predictAdaptiveIrmBreachSeconds({ currentLtvWad: 800n * 10n ** 15n, targetLtvWad: 860n * 10n ** 15n, utilizationWad: 500n * 10n ** 15n, rateAtTargetAprWad: 80n * 10n ** 15n });
    assert.ok(dec.pullForwardSeconds < 0n);
    const neutral = M.predictAdaptiveIrmBreachSeconds({ currentLtvWad: 800n * 10n ** 15n, targetLtvWad: 860n * 10n ** 15n, utilizationWad: 900n * 10n ** 15n, rateAtTargetAprWad: 40n * 10n ** 15n });
    assert.equal(neutral.pullForwardSeconds, 0n);
    const now = M.predictAdaptiveIrmBreachSeconds({ currentLtvWad: 870n * 10n ** 15n, targetLtvWad: 860n * 10n ** 15n, utilizationWad: 950n * 10n ** 15n, rateAtTargetAprWad: 40n * 10n ** 15n });
    assert.equal(now.seconds, 0n);
    assert.throws(() => M.predictAdaptiveIrmBreachSeconds({ currentLtvWad: 0n, targetLtvWad: WAD / 2n, utilizationWad: WAD, rateAtTargetAprWad: 1n }), /INVALID_INPUT/);
    assert.throws(() => M.predictAdaptiveIrmBreachSeconds({ currentLtvWad: WAD / 2n, targetLtvWad: WAD / 2n + 1n, utilizationWad: WAD + 1n, rateAtTargetAprWad: 1n }), /INVALID_INPUT/);
  });
  it("maps a breach timestamp to the exact first block at or after it", () => {
    const a = { headTimestampS: 1_000n, headBlock: 100n, blockTimeMs: 12_000n };
    assert.equal(M.blockAtOrAfter({ ...a, absoluteTsS: 1_000n }), 100n);
    assert.equal(M.blockAtOrAfter({ ...a, absoluteTsS: 900n }), 100n);
    assert.equal(M.blockAtOrAfter({ ...a, absoluteTsS: 1_012n }), 101n);
    assert.equal(M.blockAtOrAfter({ ...a, absoluteTsS: 1_013n }), 102n);
    assert.equal(M.blockAtOrAfter({ ...a, absoluteTsS: 1_025n }), 103n);
  });

  const pos = (i = 0) => M.sampleMorphoPositions(NOW)[i];
  it("READY: inside the exclusive window it fires before standard liquidation, with the hand-computed ramp economics", () => {
    const r = M.evaluatePreLiquidation(pos(0), M.MORPHO_DEFAULTS, NOW);
    assert.equal(r.zone, M.ZONE_PRELIQ);
    assert.equal(r.action, "EXECUTE");
    assert.equal(r.level, "READY");
    assert.equal(r.firesBeforeStandardHfBreach, true);
    assert.equal(r.standardLiquidatable, false);
    assert.ok(r.healthFactorWad > WAD);
    // ltv .88, window .86..915 -> ramp 4/11; lcf = 5.4/11, lif = 1.002 + .152/11; hand calc: repay $432,000, net ~ $6,167.20
    assert.ok(near(r.economics.repayUsdMicro, usd(432_000), 1_000n));
    assert.ok(near(r.economics.netProfitUsdMicro, 6_167_200_000n, 10_000n), String(r.economics.netProfitUsdMicro));
    assert.equal(r.economics.grossProfitUsdMicro - r.economics.totalCostUsdMicro, r.economics.netProfitUsdMicro);
    assert.equal(r.onPreLiquidateZeroFlash, true);
    assert.ok(r.forecast.blocksBeforeStandardLiq > 0n); // the head start over standard liquidators, in blocks
  });
  it("WATCH: a position just under preLltv gets the exact block its window opens", () => {
    const r = M.evaluatePreLiquidation(pos(1), M.MORPHO_DEFAULTS, NOW);
    assert.equal(r.zone, M.ZONE_SAFE);
    assert.equal(r.action, "WATCH");
    assert.equal(r.level, "WATCH");
    const f = r.forecast;
    assert.ok(f.preLltvBreachBlock > f.headBlock);
    assert.ok(f.irmPullForwardSeconds > 0n); // u=95% accelerates the breach
    // the predicted block is the first one whose timestamp reaches the predicted second
    assert.equal(f.preLltvBreachBlock, M.blockAtOrAfter({ absoluteTsS: NOW_S + f.preLltvBreachSeconds, headTimestampS: NOW_S, headBlock: f.headBlock, blockTimeMs: 12_000n }));
    assert.ok(f.hardLltvBreachBlock > f.preLltvBreachBlock);
    assert.equal(f.exclusiveWindowBlocks, f.hardLltvBreachBlock - f.profitOpenBlock);
    const far = M.evaluatePreLiquidation(pos(1), { ...M.MORPHO_DEFAULTS, alertHorizonBlocks: 100 }, NOW);
    assert.equal(far.action, "SKIP");
    assert.equal(far.level, null);
  });
  it("SKIPs the hard-LLTV zone, non-opted-in borrowers, safe far-away borrowers and bad economics", () => {
    const hard = M.evaluatePreLiquidation(pos(2), M.MORPHO_DEFAULTS, NOW);
    assert.equal(hard.zone, M.ZONE_HARD);
    assert.equal(hard.skipReason, "HARD_LLTV_BREACHED_STANDARD_LIQ_ZONE");
    assert.equal(hard.standardLiquidatable, true);
    // Wave 58: tagged for the standard Morpho Blue liquidation path instead of being silently dropped
    assert.equal(hard.action, M.ACTION_STANDARD_LIQUIDATION);
    assert.equal(hard.level, "STANDARD_LIQ");
    assert.equal(hard.routeTo, "MORPHO_BLUE_STANDARD_LIQUIDATE");
    assert.equal(M.planPreLiquidation(hard).wouldExecute, false);
    assert.equal(M.planPreLiquidation(hard).routeTo, "MORPHO_BLUE_STANDARD_LIQUIDATE");
    assert.equal(hard.executable, false);
    assert.equal(M.evaluatePreLiquidation(pos(3), M.MORPHO_DEFAULTS, NOW).skipReason, "BORROWER_NOT_OPTED_IN_PRELIQ");
    assert.equal(M.evaluatePreLiquidation(pos(3), M.MORPHO_DEFAULTS, NOW).executable, false);
    const safe = M.evaluatePreLiquidation({ ...pos(1), borrowedAssets: pos(1).collateralQuotedAssets / 2n }, M.MORPHO_DEFAULTS, NOW);
    assert.equal(safe.skipReason, "BELOW_PRE_LLTV_NOT_YET_PRELIQUIDATABLE");
    assert.equal(safe.action, "SKIP");
    const costly = M.evaluatePreLiquidation({ ...pos(0), gasCostUsdMicro: usd(1_000_000) }, M.MORPHO_DEFAULTS, NOW);
    assert.equal(costly.skipReason, "PRELIQ_BONUS_BELOW_COSTS");
    // net = 6,175.2 - gas (the $8 gas is already inside the $6,167.2): gas $6,172 leaves ~$3.2, positive but under the $5 hurdle
    const small = M.evaluatePreLiquidation({ ...pos(0), gasCostUsdMicro: usd(6_172) }, M.MORPHO_DEFAULTS, NOW);
    assert.equal(small.skipReason, "BELOW_MIN_NET_PROFIT_HURDLE");
    assert.ok(small.economics.netProfitUsdMicro > 0n && small.economics.netProfitUsdMicro < usd(5));
  });
  it("profit is monotone in LTV and bisection finds the first LTV that clears the hurdle", () => {
    const p = M.normalizeMorphoPosition({ ...pos(0), gasCostUsdMicro: usd(300) });
    const min = usd(5);
    const ltv = M.findProfitableLtv(p, min);
    assert.ok(ltv > p.preLltvWad && ltv < p.lltvWad);
    assert.ok(M.preLiqEconomicsAtLtv(p, ltv).netProfitUsdMicro >= min);
    assert.ok(M.preLiqEconomicsAtLtv(p, ltv - 1n).netProfitUsdMicro < min);
    let prev = -(10n ** 30n);
    for (let k = 0n; k <= 50n; k++) {
      const x = p.preLltvWad + ((p.lltvWad - p.preLltvWad - 1n) * k) / 50n;
      const net = M.preLiqEconomicsAtLtv(p, x).netProfitUsdMicro;
      assert.ok(net >= prev, "monotone");
      prev = net;
    }
    assert.equal(M.findProfitableLtv(M.normalizeMorphoPosition({ ...pos(0), gasCostUsdMicro: usd(10_000_000) }), min), null);
  });
  it("seizes at most the collateral (cap) and keeps repay <= seized / preLIF", () => {
    const p = M.normalizeMorphoPosition({ ...pos(0), borrowedAssets: pos(0).collateralQuotedAssets * 912n / 1000n });
    const e = M.preLiqEconomicsAtLtv(p, 912n * 10n ** 15n);
    assert.ok(e.seizedLoanAssets <= p.collateralQuotedAssets);
    assert.ok(e.repayAssets * e.lifWad <= e.seizedLoanAssets * WAD + e.lifWad);
  });
  it("emits ready-to-execute preLiquidate calldata with the exact seized collateral", () => {
    const r = M.evaluatePreLiquidation(pos(0), M.MORPHO_DEFAULTS, NOW);
    const plan = M.planPreLiquidation(r);
    assert.equal(plan.dryRun, true);
    assert.equal(plan.broadcast, false);
    assert.equal(plan.wouldExecute, true);
    assert.equal(plan.level, "READY");
    assert.equal(plan.calldata.slice(0, 10), S.selector("preLiquidate(address,uint256,uint256,bytes)"));
    const [borrower, seized, repaidShares, data] = S.abiDecode(["address", "uint256", "uint256", "bytes"], `0x${plan.calldata.slice(10)}`);
    assert.equal(borrower, pos(0).borrower);
    assert.equal(seized, r.seizedCollateralRaw);
    assert.equal(repaidShares, 0n);
    assert.equal(data, "0x");
    const watch = M.planPreLiquidation(M.evaluatePreLiquidation(pos(1), M.MORPHO_DEFAULTS, NOW));
    assert.equal(watch.level, "WATCH");
    assert.equal(watch.calldata, null);
    assert.equal(watch.wouldExecute, false);
  });
  it("accrues lazily from lastUpdate: stale market state moves the zone and the forecast", () => {
    const aged = M.evaluatePreLiquidation({ ...pos(1), lastUpdateS: NOW_S - 200_000n }, M.MORPHO_DEFAULTS, NOW);
    assert.ok(aged.ltvNowWad > aged.ltvRefWad);
    assert.equal(aged.zone, M.ZONE_PRELIQ); // 200,000 s of accrual at ~10% APR crosses preLltv
  });
  it("fails closed: stale/future telemetry, invalid ramps and malformed numbers", () => {
    assert.equal(M.evaluatePreLiquidation(pos(0), M.MORPHO_DEFAULTS, NOW + 16_000).skipReason, "STALE_TELEMETRY");
    assert.equal(M.evaluatePreLiquidation(pos(0), M.MORPHO_DEFAULTS, NOW - 1).skipReason, "FUTURE_TELEMETRY");
    assert.equal(M.evaluatePreLiquidation(pos(0), M.MORPHO_DEFAULTS, NOW + 16_000).executable, false);
    assert.throws(() => M.evaluatePreLiquidation({ ...pos(0), preLltvWad: pos(0).lltvWad }, M.MORPHO_DEFAULTS, NOW), /strictly below/);
    assert.throws(() => M.evaluatePreLiquidation({ ...pos(0), preLif2Wad: 2n * WAD }, M.MORPHO_DEFAULTS, NOW), /1\/preLltv/);
    assert.throws(() => M.evaluatePreLiquidation({ ...pos(0), preLcf1Wad: WAD, preLcf2Wad: WAD / 2n }, M.MORPHO_DEFAULTS, NOW), /preLCF1/);
    assert.throws(() => M.evaluatePreLiquidation({ ...pos(0), lastUpdateS: NOW_S + 5n }, M.MORPHO_DEFAULTS, NOW), /after the head/);
    assert.throws(() => M.evaluatePreLiquidation({ ...pos(0), borrowedAssets: -1n }, M.MORPHO_DEFAULTS, NOW), /INVALID_INPUT/);
    assert.throws(() => M.evaluatePreLiquidation({ ...pos(0), utilizationWad: WAD + 1n }, M.MORPHO_DEFAULTS, NOW), /INVALID_INPUT/);
    assert.throws(() => M.evaluatePreLiquidation({ ...pos(0), marketId: "0x12" }, M.MORPHO_DEFAULTS, NOW), /INVALID_INPUT/);
    assert.throws(() => M.evaluatePreLiquidation({ ...pos(0), rateAtTargetPerSecWad: 0n }, M.MORPHO_DEFAULTS, NOW), /INVALID_INPUT/);
  });
  it("reads Morpho Blue state through Multicall3, opt-in flag included, and plans the READY borrower", async () => {
    const morpho = addr(0xb10);
    const id = `0x${"ab".repeat(32)}`;
    const [loan, coll, oracle, irm, pre, borrower, other] = [0x11, 0x12, 0x13, 0x14, 0x15, 0x16, 0x17].map(addr);
    const tba = 9_500_000n * 1_000_000n; // total borrow assets (USDC raw), util 95%
    const chain = mockChain();
    chain.on(morpho, M.ABI.market, () => [10_000_000n * 1_000_000n, 10_000_000n * 10n ** 12n, tba, tba * 1_000_000n, NOW_S, 0n]);
    chain.on(morpho, M.ABI.idToMarketParams, () => [loan, coll, oracle, irm, 915n * 10n ** 15n]);
    chain.on(morpho, M.ABI.position, ([, who]) => [0n, who === borrower ? 880_000n * 10n ** 12n : 1n, 500n * WAD]);
    chain.on(morpho, M.ABI.isAuthorized, ([who]) => [who === borrower]); // `other` never opted in
    chain.on(pre, M.ABI.preLiquidationParams, () => [860n * 10n ** 15n, 200n * 10n ** 15n, WAD, 1_002n * 10n ** 15n, 1_040n * 10n ** 15n, oracle]);
    chain.on(irm, M.ABI.rateAtTarget, () => [(40n * 10n ** 15n) / M.SECONDS_PER_YEAR]);
    chain.on(oracle, M.ABI.oraclePrice, () => [2_000n * 10n ** 6n * 10n ** 36n / WAD]);
    chain.on(loan, M.ABI.decimals, () => [6n]);
    const cfg = M.morphoConfigFromEnv({ MORPHO_RPC_URLS: "https://x.test", MORPHO_BLUE: morpho, MORPHO_TARGETS_FILE: "t", MORPHO_NATIVE_PRICE_USD: "3000" });
    const targets = { targets: [{ marketId: id, borrower, preLiquidation: pre, loanPriceUsd: "1" }, { marketId: id, borrower: other, preLiquidation: pre, loanPriceUsd: "1" }] };
    const out = await M.scanMorpho({ cfg, rpc: chain, nowMs: NOW, readFile: () => targets });
    assert.equal(out.status, "OK");
    assert.equal(out.results.length, 2);
    const ready = out.results.find((r) => r.borrower === borrower);
    assert.equal(ready.action, "EXECUTE");
    assert.equal(ready.optedIn, true);
    assert.ok(near(ready.economics.repayUsdMicro, usd(432_000), 10_000n));
    assert.equal(out.results.find((r) => r.borrower === other).skipReason, "BORROWER_NOT_OPTED_IN_PRELIQ");
    assert.equal(out.plans.length, 1);
    assert.ok(out.plans[0].calldata.startsWith(S.selector("preLiquidate(address,uint256,uint256,bytes)")));
    assert.ok(chain.methods.every((m) => S.READ_ONLY_METHODS.has(m)));
    const staleHead = await M.scanMorpho({ cfg, rpc: mockChain({ headTs: NOW_S - 600n }), nowMs: NOW, readFile: () => targets });
    assert.equal(staleHead.error, "STALE_HEAD");
    const noPrice = await M.scanMorpho({ cfg: M.morphoConfigFromEnv({ MORPHO_RPC_URLS: "https://x.test", MORPHO_BLUE: morpho, MORPHO_TARGETS_FILE: "t" }), rpc: chain, nowMs: NOW, readFile: () => targets });
    assert.equal(noPrice.status, "UNCONFIGURED");
    assert.deepEqual(noPrice.summary.missing, ["nativePriceUsd"]);
  });
  it("discovers borrowers from bounded Borrow logs and rejects malformed logs and oversized windows", async () => {
    const t = (a) => `0x${"0".repeat(24)}${a.slice(2)}`;
    const logs = [{ topics: [S.eventTopic(M.BORROW_EVENT_SIG), `0x${"ab".repeat(32)}`, t(addr(0xaa)), t(addr(0xbb))] }, { topics: [S.eventTopic(M.BORROW_EVENT_SIG), `0x${"ab".repeat(32)}`, t(addr(0xaa)), t(addr(0xcc))] }];
    const found = await M.discoverBorrowers({ rpc: mockChain({ logs }), morpho: addr(1), marketId: `0x${"ab".repeat(32)}`, fromBlock: 100n, toBlock: 200n });
    assert.deepEqual(found, [addr(0xaa)]);
    await assert.rejects(() => M.discoverBorrowers({ rpc: mockChain({ logs: [{ topics: ["0x1"] }] }), morpho: addr(1), marketId: `0x${"ab".repeat(32)}`, fromBlock: 1n, toBlock: 2n }), /RPC_MALFORMED/);
    await assert.rejects(() => M.discoverBorrowers({ rpc: mockChain(), morpho: addr(1), marketId: `0x${"ab".repeat(32)}`, fromBlock: 0n, toBlock: 20_000n }), /INVALID_INPUT/);
  });
});

// =================================================================================================================
describe("Euler V2 EVC batch multi-sub-account liquidation scanner", () => {
  const owner = `0x${"12ab".repeat(10)}`;
  const opps = () => E.sampleEulerOpportunities(NOW);
  const byTag = (tag) => opps().find((o) => o.opportunityId.endsWith(tag));
  const ev = (o, cfg = E.EULER_DEFAULTS, now = NOW) => E.evaluateEulerBatchLiquidation(o, cfg, now);

  it("derives all 256 virtual sub-accounts as owner XOR id, sharing one 19-byte prefix", () => {
    const subs = E.enumerateSubAccounts(owner);
    assert.equal(subs.length, 256);
    assert.equal(subs[0].address, owner);
    assert.equal(new Set(subs.map((s) => s.address)).size, 256);
    assert.equal(new Set(subs.map((s) => E.evcAddressPrefix(s.address))).size, 1);
    assert.equal(E.deriveEvcSubAccount(owner, 255), `0x${"12ab".repeat(9)}12${(0xab ^ 0xff).toString(16)}`);
    assert.equal(E.deriveEvcSubAccount(E.deriveEvcSubAccount(owner, 7), 7), owner); // XOR is its own inverse
    assert.throws(() => E.deriveEvcSubAccount(owner, 256), /INVALID_INPUT/);
    assert.throws(() => E.deriveEvcSubAccount(owner, -1), /INVALID_INPUT/);
    assert.throws(() => E.deriveEvcSubAccount("0x12", 1), /INVALID_INPUT/);
  });
  it("computes the reverse-Dutch discount and seize payout exactly (hand-computed worked example)", () => {
    // liability $100k, collateral $108k at 85 % -> HF .918; Euler V2: discount = min(1 - HF, 15 %) = 8.2 %
    // (Wave 58 fix: the old maxDiscount x (1 - HF) gave 1.23 %, 6.7x too low)
    const r = ev(byTag("sub0-single"));
    assert.equal(r.healthFactorWad, 918n * 10n ** 15n);
    assert.equal(r.reverseDutchDiscountWad, 82n * 10n ** 15n);
    assert.equal(r.reverseDutchDiscountBps, 820n);
    const d = WAD - r.reverseDutchDiscountWad;
    // $100k / 0.918 = $108,932 > $108k collateral -> seize capped at the whole $108k, repay = $108k x 0.918
    const seized = usd(108_000);
    assert.equal(r.seizedCollateralUsdMicro, seized);
    assert.equal(r.repayUsdMicro, S.mulDivCeil(seized, d, WAD));
    assert.equal(r.repayUsdMicro, usd(99_144));
    assert.equal(r.grossProfitUsdMicro, r.seizedCollateralUsdMicro - r.repayUsdMicro);
    assert.equal(r.dexSwapCostUsdMicro, S.mulDivCeil(seized, 15n, 10_000n));
    assert.equal(r.gasCostUsdMicro, usd(9)); // $6 batch + $3 unwind leg
    assert.equal(r.rawNetProfitUsdMicro, r.grossProfitUsdMicro - r.dexSwapCostUsdMicro - r.gasCostUsdMicro);
    assert.equal(r.action, "EXECUTE");
    assert.equal(r.isNonZeroSubAccount, false);
    assert.equal(r.evcBatchZeroBpDeferredLiquidity, true);
  });
  it("multi-collateral: fills the cheapest unwind first and sees non-zero sub-accounts", () => {
    const r = ev(byTag("sub7-multi")); // $50k liability, A $30k @80% (10 bps), B $28k @75% (30 bps): HF .9, discount min(10 %, 15 %)
    assert.equal(r.healthFactorWad, 900n * 10n ** 15n);
    assert.equal(r.reverseDutchDiscountBps, 1_000n);
    assert.equal(r.reverseDutchDiscountWad, E.eulerReverseDutchDiscountWad(r.healthFactorWad, r.maxDiscountWad));
    assert.equal(r.isNonZeroSubAccount, true);
    assert.equal(r.subAccountId, 7);
    assert.equal(r.violator, E.deriveEvcSubAccount(owner, 7));
    assert.equal(r.legCount, 2);
    assert.equal(r.legs[0].collateralVault, addr(0xb1)); // cheaper to unwind, consumed fully first
    assert.equal(r.legs[0].seizedUsdMicro, usd(30_000));
    assert.ok(r.legs[1].seizedUsdMicro < usd(28_000));
    const sum = (f) => r.legs.reduce((s, l) => s + f(l), 0n);
    assert.ok(sum((l) => l.repayUsdMicro) <= usd(50_000));
    assert.ok(usd(50_000) - sum((l) => l.repayUsdMicro) <= 2n);
    assert.equal(sum((l) => l.seizedUsdMicro), r.seizedCollateralUsdMicro);
    assert.equal(r.gasCostUsdMicro, usd(6) + usd(3) * 2n);
    assert.equal(r.action, "EXECUTE");
  });
  it("drops a collateral leg that does not pay for itself and never touches it", () => {
    const o = { ...byTag("sub7-multi") };
    o.collaterals = [...o.collaterals, { vault: addr(0xb3), rawValueUsdMicro: usd(500), liquidationLtvWad: 700n * 10n ** 15n, dexSwapFeeBps: 100n, dexSlippageBps: 100n, unwindGasUsdMicro: usd(3) }];
    const r = ev(o);
    assert.ok(r.droppedLegCount >= 0);
    assert.ok(r.legs.every((l) => l.netUsdMicro > 0n));
    assert.ok(!r.legs.some((l) => l.collateralVault === addr(0xb3)));
  });
  it("enforces the liquidation cool-off on the chain clock, cleared exactly at the boundary", () => {
    const base = byTag("sub0-single");
    const at = (elapsed) => ev({ ...base, lastStatusCheckS: base.evalClockS - elapsed });
    assert.equal(at(59n).skipReason, "LIQUIDATION_COOL_OFF_ACTIVE");
    assert.equal(at(59n).coolOffRemainingS, 1n);
    assert.equal(at(60n).skipReason, null);
    assert.equal(at(60n).coolOffCleared, true);
    assert.equal(ev(byTag("cooloff")).skipReason, "LIQUIDATION_COOL_OFF_ACTIVE");
    assert.equal(ev({ ...base, lastStatusCheckS: base.evalClockS + 5n }).skipReason, "FUTURE_STATUS_CHECK_TIMESTAMP");
  });
  it("skips healthy, dust, zero-collateral and stale accounts (fail closed)", () => {
    assert.equal(ev(byTag("healthy")).skipReason, "ACCOUNT_HEALTHY_HF_GE_1");
    assert.equal(ev(byTag("healthy")).discountWad ?? 0n, 0n);
    assert.equal(ev(byTag("dust")).skipReason, "REVERSE_DUTCH_DISCOUNT_BELOW_COSTS");
    assert.equal(ev({ ...byTag("dust"), collaterals: [] }).skipReason, "ZERO_COLLATERAL_BAD_DEBT");
    assert.equal(ev(byTag("sub0-single"), E.EULER_DEFAULTS, NOW + 16_000).skipReason, "STALE_TELEMETRY");
    assert.equal(ev(byTag("sub0-single"), E.EULER_DEFAULTS, NOW - 1).skipReason, "FUTURE_TELEMETRY");
    assert.equal(ev(byTag("sub0-single"), { minNetProfitUsdMicro: usd(10_000) }).skipReason, "BELOW_MIN_NET_PROFIT_HURDLE");
  });
  it("post-check: the liquidator sub-account must end with strictly positive liquidity or the batch is refused", () => {
    const ok = ev(byTag("sub0-single"));
    assert.equal(ok.postCheck.pass, true);
    assert.ok(ok.postCheck.accountLiquidityUsdMicro > 0n);
    assert.equal(ok.postCheck.accountLiquidityUsdMicro, ok.seizedCollateralUsdMicro - ok.dexSwapCostUsdMicro - ok.repayUsdMicro - ok.evcBatchFlashFeeUsdMicro);
    const underwater = ev({ ...byTag("sub0-single"), evcBatchFlashFeeBps: 1_000n });
    assert.equal(underwater.postCheck.pass, false);
    assert.equal(underwater.skipReason, "POST_CHECK_FAILED_LIQUIDATOR_UNDERWATER");
    assert.ok(underwater.postCheck.residualLiabilityUsdMicro > 0n);
    assert.equal(underwater.executable, false);
    assert.equal(E.simulateEulerBatch(underwater).wouldExecute, false);
  });
  it("builds the dry-run EVC.batch: enableController first, disableController last, never broadcast", () => {
    const plan = E.simulateEulerBatch(ev(byTag("sub7-multi")));
    const ops = plan.steps.map((s) => s.op);
    assert.equal(ops[0], "EVC.enableController");
    assert.equal(ops[ops.length - 1], "Vault.disableController");
    assert.equal(ops.filter((o) => o === "Vault.liquidate").length, 2);
    assert.equal(ops.filter((o) => o === "EVC.enableCollateral").length, 2);
    assert.ok(ops.indexOf("Vault.repay") > ops.lastIndexOf("swap_collateral_to_liability_asset"));
    assert.equal(plan.liquidatorSubAccount, E.deriveEvcSubAccount(`0x${"99".repeat(20)}`, 255));
    assert.equal(plan.dryRun, true);
    assert.equal(plan.broadcast, false);
    assert.equal(plan.wouldExecute, true);
    assert.equal(E.simulateEulerBatch(ev({ ...byTag("sub7-multi"), liquidatorOwner: null })).wouldExecute, false); // no liquidator configured
  });
  it("keeps exact accounting invariants over random accounts (property check)", () => {
    const rnd = lcg(7);
    let executable = 0;
    for (let trial = 0; trial < 150; trial++) {
      const n = 1 + rnd(4);
      const collaterals = Array.from({ length: n }, (_, i) => ({ vault: addr(0x500 + i), rawValueUsdMicro: usd(1_000 + rnd(200_000)), liquidationLtvWad: BigInt(5_000 + rnd(4_500)) * 10n ** 14n, dexSwapFeeBps: BigInt(rnd(40)), dexSlippageBps: BigInt(rnd(60)), unwindGasUsdMicro: usd(rnd(8)) }));
      const o = { ...byTag("sub0-single"), collaterals, liabilityUsdMicro: usd(20_000 + rnd(250_000)), maxDiscountWad: BigInt(20 + rnd(250)) * 10n ** 15n / 10n, subAccountId: rnd(256) };
      const r = ev(o);
      const sum = (f) => r.legs.reduce((s, l) => s + f(l), 0n);
      assert.equal(r.grossProfitUsdMicro, sum((l) => l.seizedUsdMicro) - sum((l) => l.repayUsdMicro));
      assert.equal(r.rawNetProfitUsdMicro, r.grossProfitUsdMicro - r.totalCostUsdMicro);
      assert.ok(sum((l) => l.repayUsdMicro) <= (o.liabilityUsdMicro * o.closeFactorWad) / WAD);
      assert.ok(r.reverseDutchDiscountWad <= o.maxDiscountWad);
      for (const l of r.legs) {
        assert.ok(l.seizedUsdMicro <= o.collaterals[l.collateralIndex].rawValueUsdMicro);
        assert.ok(l.netUsdMicro > 0n);
      }
      if (r.executable) {
        executable++;
        assert.ok(r.rawNetProfitUsdMicro >= E.EULER_DEFAULTS.minNetProfitUsdMicro);
        assert.equal(r.postCheck.pass, true);
        assert.ok(r.healthFactorWad < WAD);
      }
    }
    assert.ok(executable > 10, `property run exercised ${executable} executable accounts`);
  });
  it("rejects malformed opportunities", () => {
    assert.throws(() => ev({ ...byTag("sub0-single"), subAccountId: 300 }), /INVALID_INPUT/);
    assert.throws(() => ev({ ...byTag("sub0-single"), violator: addr(5) }), /owner XOR/);
    assert.throws(() => ev({ ...byTag("sub0-single"), liabilityUsdMicro: 0n }), /INVALID_INPUT/);
    assert.throws(() => ev({ ...byTag("sub0-single"), maxDiscountWad: WAD }), /INVALID_INPUT/);
    assert.throws(() => ev({ ...byTag("sub0-single"), collaterals: [{ ...byTag("sub0-single").collaterals[0], rawValueUsdMicro: -1n }] }), /INVALID_INPUT/);
    assert.throws(() => ev({ ...byTag("sub7-multi"), collaterals: [byTag("sub7-multi").collaterals[0], byTag("sub7-multi").collaterals[0]] }), /duplicate/);
  });
  it("scans 256 sub-accounts per owner through the EVC and finds a non-zero sub-account", async () => {
    const [evc, vault, colA, colB] = [0xe0c, 0x7a17, 0xca, 0xcb].map(addr);
    const liquidatable = E.deriveEvcSubAccount(owner, 7);
    const chain = mockChain();
    chain.on(evc, E.ABI.getControllers, ([acct]) => [acct === liquidatable ? [vault] : []]);
    chain.on(evc, E.ABI.lastStatusCheck, () => [NOW_S - 600n]);
    chain.on(vault, E.ABI.accountLiquidityFull, () => [[colA, colB], [24_000n * WAD, 21_000n * WAD], 50_000n * WAD]);
    chain.on(vault, E.ABI.ltvLiquidation, ([c]) => [c === colA ? 8_000n : 7_500n]);
    chain.on(vault, E.ABI.maxLiquidationDiscount, () => [1_500n]);
    chain.on(vault, E.ABI.coolOffTime, () => [60n]);
    const cfg = E.eulerConfigFromEnv({ EULER_RPC_URLS: "https://x.test", EULER_EVC: evc, EULER_VAULTS: vault, EULER_OWNERS: owner, EULER_LIQUIDATOR_OWNER: addr(0x99) });
    const out = await E.scanEuler({ cfg, rpc: chain, nowMs: NOW });
    assert.equal(out.status, "OK");
    assert.equal(out.summary.accountsScanned, 256);
    assert.equal(out.summary.indebted, 1);
    assert.equal(out.results.length, 1);
    const r = out.results[0];
    assert.equal(r.subAccountId, 7); // invisible to a naive sub_id = 0 scanner
    assert.equal(r.violator, liquidatable);
    assert.equal(r.healthFactorWad, 900n * 10n ** 15n);
    assert.equal(r.action, "EXECUTE");
    assert.equal(out.plans.length, 1);
    assert.equal(chain.methods.filter((m) => m === "eth_call").length, 2 + 1 + 1); // 256 controllers (2 chunks) + liquidity + ltvs
    assert.ok(chain.methods.every((m) => S.READ_ONLY_METHODS.has(m)));
    const stale = await E.scanEuler({ cfg, rpc: mockChain({ headTs: NOW_S - 900n }), nowMs: NOW });
    assert.equal(stale.error, "STALE_HEAD");
    const un = await E.scanEuler({ cfg: E.eulerConfigFromEnv({}), nowMs: NOW });
    assert.equal(un.status, "UNCONFIGURED");
    assert.deepEqual(un.summary.missing, ["rpcUrls", "evc", "vaults", "owners"]);
  });
});

// =================================================================================================================
describe("runner: disarmed by default, dry-run only, fail-closed, no leaks", () => {
  const baseEnv = (dir, extra = {}) => ({ HIDDEN_EDGES_STATE_DIR: dir, ...extra });
  const run = (argv, env, deps = {}) => {
    const cap = capture();
    return R.main(argv, { env, now: () => NOW, stdout: cap.stdout, loadDotenv: false, ...deps }).then((code) => ({ code, cap }));
  };

  it("HIDDEN_EDGES_LIVE_ARMED=1 (or any malformed value) is refused before any I/O", async () => {
    for (const bad of ["1", "true", "yes", "2", "ON"]) {
      let fetched = 0;
      const dir = path.join(tmp(), "state");
      const { code, cap } = await run(["--once", "--offline-sample"], baseEnv(dir, { HIDDEN_EDGES_LIVE_ARMED: bad }), { fetchImpl: async () => { fetched++; return httpResponse({}); } });
      assert.equal(code, 2, bad);
      assert.equal(fetched, 0);
      assert.equal(fs.existsSync(dir), false, "no state written when refused");
      assert.match(cap.text(), /refused/);
    }
  });
  it("ships disarmed: env.example says HIDDEN_EDGES_LIVE_ARMED=0 and carries no secrets", () => {
    const text = fs.readFileSync(path.join(BOT_DIR, "env.example"), "utf8");
    assert.match(text, /^HIDDEN_EDGES_LIVE_ARMED=0$/m);
    assert.doesNotMatch(text, /^HIDDEN_EDGES_LIVE_ARMED=1/m);
    assert.doesNotMatch(text, /0x[0-9a-fA-F]{64}/); // no private-key-shaped value
    assert.doesNotMatch(text, /https?:\/\/[^\s]*[A-Za-z0-9]{20,}/); // no URL carrying a key
    assert.ok(!/(PRIVATE_KEY|SECRET|MNEMONIC|SEED)\s*=\s*\S/.test(text));
    const env = {};
    S.loadEnvFile(path.join(BOT_DIR, "env.example"), env);
    assert.equal(S.parseArmedFlag(env.HIDDEN_EDGES_LIVE_ARMED), false);
    const cfg = R.buildConfig(env, { stateDir: null });
    assert.equal(cfg.firepit.rpcUrls.length + cfg.morpho.rpcUrls.length + cfg.euler.rpcUrls.length, 0);
    assert.equal(S.parseArmedFlag(undefined), false);
    assert.equal(S.parseArmedFlag(""), false);
  });
  it("offline sample cycle (ARMED=0): zero network, status says armed:false / dryRun:true, alerts logged, nothing broadcast", async () => {
    const dir = path.join(tmp(), "state");
    let fetched = 0;
    const { code, cap } = await run(["--once", "--offline-sample"], baseEnv(dir, { HIDDEN_EDGES_LIVE_ARMED: "0" }), { fetchImpl: async () => { fetched++; return httpResponse({}); } });
    assert.equal(code, 0);
    assert.equal(fetched, 0);
    const status = JSON.parse(fs.readFileSync(path.join(dir, "keeper_status.json"), "utf8"));
    assert.equal(status.armed, false);
    assert.equal(status.dryRun, true);
    assert.equal(status.broadcastCapable, false);
    assert.equal(status.halted, false);
    assert.deepEqual(Object.keys(status.scanners).sort(), ["euler", "firepit", "morpho"]);
    assert.ok(Object.values(status.scanners).every((s) => s.status === "OK"));
    // 5 dry-run alerts + 1 Wave 58 STANDARD_LIQ routing alert for the hard-LLTV Morpho borrower (no longer dropped)
    assert.equal(status.alerts, 6);
    const events = fs.readFileSync(path.join(dir, "events.jsonl"), "utf8").trim().split("\n").map((l) => JSON.parse(l));
    assert.equal(events.filter((e) => e.type === "ALERT").length, 6);
    assert.equal(events.filter((e) => e.type === "ALERT" && e.plan.routeTo === "MORPHO_BLUE_STANDARD_LIQUIDATE").length, 1);
    assert.ok(events.filter((e) => e.type === "ALERT").every((e) => e.plan.dryRun === true && e.plan.broadcast === false));
    assert.match(cap.text(), /DRY RUN ONLY, armed=0, broadcast_capable=false/);
    assert.match(cap.text(), /nothing broadcast/);
    assert.ok(!fs.existsSync(path.join(dir, "HALT")));
  });
  it("de-duplicates alerts across cycles and re-alerts only after the cool-down", async () => {
    const dir = path.join(tmp(), "state");
    const cfg = R.buildConfig({}, { stateDir: dir });
    const breaker = S.createCircuitBreaker({ stateDir: dir, now: () => NOW });
    const lastAlerts = new Map();
    const say = () => {};
    const go = (cycle) => R.runCycle({ cfg, now: () => NOW, cycle, sample: true, breaker, rpcFor: () => null, lastAlerts, say });
    assert.equal((await go(1)).alerts, 6);
    assert.equal((await go(2)).alerts, 0);
    assert.equal((await go(31)).alerts, 6);
  });
  it("HALT file stops the loop: no scanner runs and --once exits 3", async () => {
    const dir = path.join(tmp(), "state");
    S.writeHalt(dir, "owner pressed stop");
    const { code, cap } = await run(["--once", "--offline-sample"], baseEnv(dir));
    assert.equal(code, 3);
    const status = JSON.parse(fs.readFileSync(path.join(dir, "keeper_status.json"), "utf8"));
    assert.equal(status.halted, true);
    assert.match(status.haltReason, /HALT: owner pressed stop/);
    assert.deepEqual(status.scanners, {});
    assert.match(cap.text(), /HALTED/);
    assert.ok(fs.readFileSync(path.join(dir, "events.jsonl"), "utf8").includes('"type":"HALTED"'));
  });
  it("a tripped circuit breaker (or corrupt breaker state) stops the loop too", async () => {
    const dir = path.join(tmp(), "state");
    fs.mkdirSync(dir, { recursive: true });
    fs.writeFileSync(path.join(dir, "breaker_state.json"), "{corrupt");
    const { code } = await run(["--once", "--offline-sample"], baseEnv(dir));
    assert.equal(code, 3);
    assert.equal(JSON.parse(fs.readFileSync(path.join(dir, "keeper_status.json"), "utf8")).halted, true);
    const dir2 = path.join(tmp(), "state");
    const b = S.createCircuitBreaker({ stateDir: dir2, maxRollingRevertGasUsdMicro: 1n, now: () => NOW });
    b.recordRevert({ gasUsdMicro: 5n });
    fs.rmSync(S.haltFile(dir2)); // even with HALT removed, the live rolling window still trips (runner limit from env: 1 micro-USD)
    assert.equal((await run(["--once", "--offline-sample"], baseEnv(dir2, { HIDDEN_EDGES_MAX_REVERT_GAS_USD: "0.000001" }))).code, 3);
    assert.equal((await run(["--once", "--offline-sample"], baseEnv(dir2))).code, 0); // default $25 limit: 5 micro-USD of reverts is fine
  });
  it("live-mode cycle sends ONLY read-only methods over the wire and never leaks the RPC key", async () => {
    const dir = path.join(tmp(), "state");
    const files = tmp();
    const jar = addr(0x1a1);
    const weth = addr(0xe1);
    fs.writeFileSync(path.join(files, "tl.json"), JSON.stringify([{ address: weth, symbol: "WETH", decimals: 18 }]));
    fs.writeFileSync(path.join(files, "q.json"), JSON.stringify({ generatedAtMs: NOW - 1000, uniPriceUsd: "7.5", uniBuySlippageBps: "25", baseReleaseGasUsd: "40", tokens: { [weth]: { priceUsd: "5000", unwindSlippageBps: "10", swapFeeBps: "5", marginalGasUsd: "3" } } }));
    const chain = mockChain();
    chain.on(weth, F.ABI.balanceOf, () => [20n * WAD]).on(weth, F.ABI.decimals, () => [18n]);
    const wire = [];
    const env = baseEnv(dir, { FIREPIT_RPC_URLS: SECRET_URL, FIREPIT_TOKEN_JAR: jar, FIREPIT_TOKEN_LIST_FILE: path.join(files, "tl.json"), FIREPIT_QUOTES_FILE: path.join(files, "q.json"), HIDDEN_EDGES_LIVE_ARMED: "0" });
    const { code, cap } = await run(["--once"], env, { fetchImpl: chainFetch(chain, wire) });
    assert.equal(code, 0);
    assert.ok(wire.length > 0);
    assert.ok(wire.every((m) => S.READ_ONLY_METHODS.has(m)), wire.join(","));
    assert.ok(!wire.some((m) => /send|sign|raw/i.test(m)));
    const status = JSON.parse(fs.readFileSync(path.join(dir, "keeper_status.json"), "utf8"));
    assert.equal(status.scanners.firepit.status, "OK");
    assert.equal(status.scanners.firepit.plans, 1);
    assert.equal(status.scanners.morpho.status, "UNCONFIGURED");
    assert.equal(status.scanners.euler.status, "UNCONFIGURED");
    assert.ok(!cap.text().includes(SECRET));
    assert.ok(!readAll(dir).includes(SECRET));
  });
  it("RPC outages and leaky errors surface as SCANNER ERROR with the key redacted everywhere", async () => {
    const dir = path.join(tmp(), "state");
    const files = tmp();
    fs.writeFileSync(path.join(files, "tl.json"), JSON.stringify([{ address: addr(0xe1), symbol: "WETH", decimals: 18 }]));
    fs.writeFileSync(path.join(files, "q.json"), JSON.stringify({ generatedAtMs: NOW - 1000, uniPriceUsd: "7.5", uniBuySlippageBps: "25", baseReleaseGasUsd: "40", tokens: {} }));
    const env = baseEnv(dir, { FIREPIT_RPC_URLS: SECRET_URL, FIREPIT_TOKEN_JAR: addr(0x1a1), FIREPIT_TOKEN_LIST_FILE: path.join(files, "tl.json"), FIREPIT_QUOTES_FILE: path.join(files, "q.json") });
    const { code, cap } = await run(["--once"], env, { fetchImpl: async () => { throw new Error(`getaddrinfo ENOTFOUND ${SECRET_URL}`); } });
    assert.equal(code, 0);
    const status = JSON.parse(fs.readFileSync(path.join(dir, "keeper_status.json"), "utf8"));
    assert.equal(status.scanners.firepit.status, "ERROR");
    assert.equal(status.scanners.firepit.error, "RPC_ALL_ENDPOINTS_FAILED");
    assert.ok(!cap.text().includes(SECRET));
    assert.ok(!readAll(dir).includes(SECRET));
  });
  it("coalesces triggers: a burst during a slow run costs exactly one more run", async () => {
    let runs = 0;
    let release;
    const gate = new Promise((r) => { release = r; });
    const runner = R.createCoalescedRunner(async () => {
      runs++;
      if (runs === 1) await gate;
    });
    const first = runner.trigger();
    runner.trigger();
    runner.trigger();
    runner.trigger();
    assert.equal(runner.busy, true);
    release();
    await first;
    assert.equal(runs, 2);
    assert.equal(runner.busy, false);
    const errors = [];
    const bad = R.createCoalescedRunner(async () => { throw new Error("x"); }, { onError: (e) => errors.push(e.message) });
    await bad.trigger();
    assert.deepEqual(errors, ["x"]);
  });
  it("validates CLI usage", () => {
    assert.deepEqual(R.parseArgs(["--once", "--poll-ms", "3000"]), { once: true, pollMs: 3000, offlineSample: false, stateDir: null, help: false });
    assert.throws(() => R.parseArgs(["--poll-ms", "10"]), /INVALID_INPUT/);
    assert.throws(() => R.parseArgs(["--poll-ms", "abc"]), /USAGE/);
    assert.throws(() => R.parseArgs(["--poll-ms"]), /USAGE/);
    assert.throws(() => R.parseArgs(["--broadcast"]), /USAGE/);
  });
  it("prints help and exits 0, and returns 2 on a usage error", async () => {
    const h = await run(["--help"], baseEnv(path.join(tmp(), "s")));
    assert.equal(h.code, 0);
    assert.match(h.cap.text(), /DRY RUN ONLY/);
    assert.equal((await run(["--nonsense"], baseEnv(path.join(tmp(), "s")))).code, 2);
  });
});

describe("supply chain and lane hygiene", () => {
  const sources = ["rpc_and_safety.mjs", "firepit_basket_scanner.mjs", "morpho_preliq_watcher.mjs", "euler_evc_scanner.mjs", "hidden_edges_runner.mjs", "hidden_edges_live_plans.mjs"];
  it("uses only Node built-ins and relative imports: zero npm packages, signing only via the shared Lane B keepers_evm signer, no child processes", () => {
    // Wave 58 PR-B8: the only parent-directory imports are the shared Lane B modules (signer + V3/EOA encoder; W61 B10 soak metrics;
    // W68 push-trigger gate, which loads no socket module; W69 status mode fields).
    const allowed = new Set(["node:fs", "node:path", "node:crypto", "node:buffer", "node:url", "../keepers_evm/evm_live_signer.mjs", "../keepers_evm/executor_v3_encoder.mjs", "../keepers_evm/soak_metrics.mjs", "../keepers_evm/push_trigger.mjs", "../keepers_evm/evm_status_mode.mjs", "../keepers_evm/keeper_runner.mjs", "../keepers_evm/evm_rpc.mjs"]);
    for (const f of sources) {
      const text = fs.readFileSync(path.join(BOT_DIR, f), "utf8");
      const specs = [...text.matchAll(/(?:^|\n)\s*(?:import|export)\b[^;'"]*?from\s+["']([^"']+)["']/g)].map((m) => m[1]);
      assert.ok(specs.length > 0 || f === "rpc_and_safety.mjs", f);
      for (const s of specs) assert.ok(s.startsWith("./") || allowed.has(s), `${f} imports ${s}`);
      assert.doesNotMatch(text, /\brequire\s*\(/, f);
      assert.doesNotMatch(text, /import\s*\(/, f);
      assert.doesNotMatch(text, /child_process|node:net|node:http|ethers|web3|secp256k1|signTransaction|sendRawTransaction\s*\(/, f);
    }
    const pkg = JSON.parse(fs.readFileSync(path.join(BOT_DIR, "package.json"), "utf8"));
    assert.equal(pkg.name, "apex-evm-hidden-edges-bot");
    assert.equal(pkg.version, "1.0.0");
    assert.equal(pkg.private, true);
    assert.equal(pkg.type, "module");
    assert.equal(pkg.dependencies, undefined);
    assert.equal(pkg.devDependencies, undefined);
    assert.deepEqual(Object.keys(pkg.scripts).sort(), ["test", "watch:hidden", "watch:hidden:once"]);
    assert.equal(pkg.scripts["watch:hidden"], "node hidden_edges_runner.mjs --poll-ms 3000");
    assert.equal(pkg.scripts["watch:hidden:once"], "node hidden_edges_runner.mjs --once");
    assert.ok(!fs.existsSync(path.join(BOT_DIR, "node_modules")));
  });
  it("holds the shipped constants: disarmed, not broadcast capable, state under state/paper", () => {
    assert.equal(S.BROADCAST_CAPABLE, false);
    assert.ok(S.DEFAULT_STATE_DIR.replaceAll("\\", "/").endsWith("state/paper/evm_hidden_edges_bot"));
    assert.equal(S.parseArmedFlag("0"), false);
    assert.throws(() => S.assertDryRunOnly({ HIDDEN_EDGES_LIVE_ARMED: "1" }), /LIVE_ARMED_REFUSED/);
    assert.doesNotThrow(() => S.assertDryRunOnly({}));
    assert.throws(() => S.parseArmedFlag("maybe"), /FLAG_MALFORMED/);
  });
});

// =================================================================================================================
describe("PR #8: WS newHeads trigger, PGA fee advisory consumer & cached chain/gas/static-metadata context", () => {
  function sealAdvisory(body) {
    const sortKeys = (x) =>
      Array.isArray(x)
        ? x.map(sortKeys)
        : x && typeof x === "object"
          ? Object.fromEntries(Object.keys(x).sort().map((k) => [k, sortKeys(x[k])]))
          : x;
    const sha256 = crypto.createHash("sha256").update(JSON.stringify(sortKeys(body))).digest("hex");
    return { ...body, sha256 };
  }

  it("coalesces chain/head/gas reads and caches static metadata across Firepit, Morpho & Euler ticks", async () => {
    const jar = addr(0x1a1);
    const firepitAddr = addr(0x1a2);
    const weth = addr(0xe1);
    const morpho = addr(0xb10);
    const id = `0x${"ab".repeat(32)}`;
    const [loan, coll, oracle, irm, pre, borrower] = [0x11, 0x12, 0x13, 0x14, 0x15, 0x16].map(addr);
    const [evc, vault, colA] = [0xe0c, 0x7a17, 0xca].map(addr);
    const owner = `0x${"12ab".repeat(10)}`;
    const liquidatable = E.deriveEvcSubAccount(owner, 7);

    const staticCounts = {
      firepitDecimals: 0,
      firepitThreshold: 0,
      morphoParams: 0,
      morphoPreLiq: 0,
      morphoLoanDecimals: 0,
      eulerMaxDisc: 0,
      eulerCoolOff: 0,
      eulerLtv: 0,
    };

    const tba = 9_500_000n * 1_000_000n;
    const chain = mockChain({ headTs: NOW_S });
    chain.on(weth, F.ABI.balanceOf, () => [20n * WAD]);
    chain.on(weth, F.ABI.decimals, () => { staticCounts.firepitDecimals++; return [18n]; });
    chain.on(firepitAddr, F.ABI.threshold, () => { staticCounts.firepitThreshold++; return [4000n * WAD]; });

    chain.on(morpho, M.ABI.market, () => [10_000_000n * 1_000_000n, 10_000_000n * 10n ** 12n, tba, tba * 1_000_000n, NOW_S, 0n]);
    chain.on(morpho, M.ABI.idToMarketParams, () => { staticCounts.morphoParams++; return [loan, coll, oracle, irm, 915n * 10n ** 15n]; });
    chain.on(morpho, M.ABI.position, () => [0n, 880_000n * 10n ** 12n, 500n * WAD]);
    chain.on(morpho, M.ABI.isAuthorized, () => [true]);
    chain.on(pre, M.ABI.preLiquidationParams, () => { staticCounts.morphoPreLiq++; return [860n * 10n ** 15n, 200n * 10n ** 15n, WAD, 1_002n * 10n ** 15n, 1_040n * 10n ** 15n, oracle]; });
    chain.on(irm, M.ABI.rateAtTarget, () => [(40n * 10n ** 15n) / M.SECONDS_PER_YEAR]);
    chain.on(oracle, M.ABI.oraclePrice, () => [(2_000n * 10n ** 6n * 10n ** 36n) / WAD]);
    chain.on(loan, M.ABI.decimals, () => { staticCounts.morphoLoanDecimals++; return [6n]; });

    chain.on(evc, E.ABI.getControllers, ([acct]) => [acct === liquidatable ? [vault] : []]);
    chain.on(evc, E.ABI.lastStatusCheck, () => [NOW_S - 600n]);
    chain.on(vault, E.ABI.accountLiquidityFull, () => [[colA], [90_000n * WAD], 100_000n * WAD]);
    chain.on(vault, E.ABI.maxLiquidationDiscount, () => { staticCounts.eulerMaxDisc++; return [1_500n]; });
    chain.on(vault, E.ABI.coolOffTime, () => { staticCounts.eulerCoolOff++; return [60n]; });
    chain.on(vault, E.ABI.ltvLiquidation, () => { staticCounts.eulerLtv++; return [8_500n]; });

    const dir = path.join(tmp(), "state");
    const files = tmp();
    fs.writeFileSync(path.join(files, "tl.json"), JSON.stringify([{ address: weth, symbol: "WETH", decimals: 18 }]));
    fs.writeFileSync(path.join(files, "q.json"), JSON.stringify({ generatedAtMs: NOW - 1000, uniPriceUsd: "7.5", uniBuySlippageBps: "25", baseReleaseGasUsd: "40", tokens: { [weth]: { priceUsd: "5000", unwindSlippageBps: "10", swapFeeBps: "5", marginalGasUsd: "3" } } }));
    fs.writeFileSync(path.join(files, "targets.json"), JSON.stringify({ targets: [{ marketId: id, borrower, preLiquidation: pre, loanPriceUsd: "1" }] }));

    const cfg = R.buildConfig(
      {
        HIDDEN_EDGES_STATE_DIR: dir,
        HIDDEN_EDGES_RPC_URLS: "https://rpc.example.invalid/key",
        FIREPIT_TOKEN_JAR: jar,
        FIREPIT_CONTRACT: firepitAddr,
        FIREPIT_TOKEN_LIST_FILE: path.join(files, "tl.json"),
        FIREPIT_QUOTES_FILE: path.join(files, "q.json"),
        MORPHO_BLUE: morpho,
        MORPHO_TARGETS_FILE: path.join(files, "targets.json"),
        MORPHO_NATIVE_PRICE_USD: "3000",
        EULER_EVC: evc,
        EULER_VAULTS: vault,
        EULER_OWNERS: owner,
        EULER_LIQUIDATOR_OWNER: addr(0x99),
      },
      { stateDir: dir },
    );

    const contextCache = R.createHiddenEdgesContextCache({ staticMetaTtlMs: 300_000 });
    const breaker = S.createCircuitBreaker({ stateDir: dir, now: () => NOW });
    const lastAlerts = new Map();
    const say = () => {};

    // Tick 1: populates head + gas + static metadata caches; 3 concurrent scanners share ONE eth_getBlockByNumber!
    const d1 = await R.runCycle({ cfg, now: () => NOW, cycle: 1, sample: false, breaker, rpcFor: () => chain, lastAlerts, say, contextCache });
    assert.equal(d1.scanners.firepit.status, "OK");
    assert.equal(d1.scanners.morpho.status, "OK");
    assert.equal(d1.scanners.euler.status, "OK");
    const headsAfterTick1 = chain.methods.filter((m) => m === "eth_getBlockByNumber").length;
    assert.equal(headsAfterTick1, 1, "Firepit/Morpho/Euler must coalesce eth_getBlockByNumber on same chain");
    assert.deepEqual(staticCounts, {
      firepitDecimals: 1,
      firepitThreshold: 1,
      morphoParams: 1,
      morphoPreLiq: 1,
      morphoLoanDecimals: 1,
      eulerMaxDisc: 1,
      eulerCoolOff: 1,
      eulerLtv: 1,
    });

    // Simulate new block invalidation (head/gas reset, static metadata stays warm!) and run Tick 2
    contextCache.invalidateBlockState(1);
    const d2 = await R.runCycle({ cfg, now: () => NOW + 12_000, cycle: 2, sample: false, breaker, rpcFor: () => chain, lastAlerts, say, contextCache });
    assert.equal(d2.scanners.firepit.status, "OK");
    assert.equal(d2.scanners.morpho.status, "OK");
    assert.equal(d2.scanners.euler.status, "OK");
    assert.equal(d2.scanners.firepit.summary.thresholdSource, "cache");
    assert.ok(d2.contextCache.staticMetaHits >= 7, "Tick 2 must serve static metadata from cache");
    assert.deepEqual(staticCounts, {
      firepitDecimals: 1,
      firepitThreshold: 1,
      morphoParams: 1,
      morphoPreLiq: 1,
      morphoLoanDecimals: 1,
      eulerMaxDisc: 1,
      eulerCoolOff: 1,
      eulerLtv: 1,
    });
  });

  it("consumes SHA-256 sealed pga_gas_optimizer fee_advisory.json (skipping eth_gasPrice) and fails closed on tamper/expiry", async () => {
    const dir = path.join(tmp(), "state");
    const files = tmp();
    const advPath = path.join(files, "fee_advisory.json");
    const validAdv = sealAdvisory({
      schema: R.PGA_ADVISORY_SCHEMA,
      mode: "live",
      armed: false,
      liveOrderCapable: false,
      halted: false,
      generatedAtMs: NOW - 1_000,
      validUntilMs: NOW + 15_000,
      fleetFastRead: {
        contractVersion: 1,
        chains: {
          "1": {
            status: "OK",
            blockNumber: "24000001",
            nextBaseFeeWei: "10000000000",
            recommendedPriorityFeeWei: "1500000000",
            recommendedMaxFeePerGasWei: "21500000000",
            gasWar: false,
            decision: "BID",
          },
        },
      },
    });
    fs.writeFileSync(advPath, JSON.stringify(validAdv));

    const ok = R.readPgaFeeAdvisory({ filePath: advPath, chainId: 1, nowMs: NOW });
    assert.equal(ok.ok, true);
    assert.equal(ok.maxFeePerGasWei, 21_500_000_000n);

    assert.equal(R.readPgaFeeAdvisory({ filePath: advPath, chainId: 1, nowMs: NOW + 30_000 }).reason, "ADVISORY_EXPIRED");
    const badPath = path.join(files, "tampered.json");
    fs.writeFileSync(badPath, JSON.stringify({ ...validAdv, generatedAtMs: NOW }));
    assert.equal(R.readPgaFeeAdvisory({ filePath: badPath, chainId: 1, nowMs: NOW }).reason, "ADVISORY_SHA256_MISMATCH");

    // Live Morpho scan uses PGA fee directly without issuing eth_gasPrice over RPC
    const morpho = addr(0xb10);
    const id = `0x${"ab".repeat(32)}`;
    const [loan, coll, oracle, irm, pre, borrower] = [0x11, 0x12, 0x13, 0x14, 0x15, 0x16].map(addr);
    const tba = 9_500_000n * 1_000_000n;
    const chain = mockChain({ headTs: NOW_S });
    chain.on(morpho, M.ABI.market, () => [10_000_000n * 1_000_000n, 10_000_000n * 10n ** 12n, tba, tba * 1_000_000n, NOW_S, 0n]);
    chain.on(morpho, M.ABI.idToMarketParams, () => [loan, coll, oracle, irm, 915n * 10n ** 15n]);
    chain.on(morpho, M.ABI.position, () => [0n, 880_000n * 10n ** 12n, 500n * WAD]);
    chain.on(morpho, M.ABI.isAuthorized, () => [true]);
    chain.on(pre, M.ABI.preLiquidationParams, () => [860n * 10n ** 15n, 200n * 10n ** 15n, WAD, 1_002n * 10n ** 15n, 1_040n * 10n ** 15n, oracle]);
    chain.on(irm, M.ABI.rateAtTarget, () => [(40n * 10n ** 15n) / M.SECONDS_PER_YEAR]);
    chain.on(oracle, M.ABI.oraclePrice, () => [(2_000n * 10n ** 6n * 10n ** 36n) / WAD]);
    chain.on(loan, M.ABI.decimals, () => [6n]);
    fs.writeFileSync(path.join(files, "targets.json"), JSON.stringify({ targets: [{ marketId: id, borrower, preLiquidation: pre, loanPriceUsd: "1" }] }));

    const cap = capture();
    const code = await R.main(["--once", "--state-dir", dir], {
      env: {
        HIDDEN_EDGES_LIVE_ARMED: "0",
        HIDDEN_EDGES_PGA_ADVISORY_FILE: advPath,
        FIREPIT_ENABLED: "0",
        EULER_ENABLED: "0",
        MORPHO_RPC_URLS: "https://rpc.example.invalid/key",
        MORPHO_BLUE: morpho,
        MORPHO_TARGETS_FILE: path.join(files, "targets.json"),
        MORPHO_NATIVE_PRICE_USD: "3000",
      },
      now: () => NOW,
      stdout: cap.stdout,
      loadDotenv: false,
      rpcFactory: () => chain,
    });
    assert.equal(code, 0);
    assert.equal(chain.methods.filter((m) => m === "eth_gasPrice").length, 0, "PGA advisory must serve gas price without RPC eth_gasPrice");
    const status = JSON.parse(fs.readFileSync(path.join(dir, "keeper_status.json"), "utf8"));
    assert.equal(status.pgaAdvisory["1"].ok, true);
    assert.equal(status.pgaAdvisory["1"].applied, true);
  });

  it("wakes continuous runner immediately on WS newHeads (wake-up only: the cycle head is re-read from the HTTP RPC) and enforces URL/disarmed safety", async () => {
    assert.throws(() => R.validateWsUrl("ws://public.example.invalid/ws"), /wss:\/\//);
    assert.throws(() => R.validateWsUrl("wss://user:pass@rpc.example.invalid/ws"), /credentials/);
    assert.equal(R.validateWsUrl("ws://127.0.0.1:8546").loopback, true);
    assert.throws(
      () => R.createWsNewHeadsTrigger({ urls: ["wss://rpc.example.invalid/ws"], env: { HIDDEN_EDGES_LIVE_ARMED: "1" } }),
      /LIVE_ARMED_REFUSED/,
    );

    const sockets = [];
    class MockWs {
      constructor(url) {
        this.url = url;
        this.sent = [];
        this.closed = false;
        this.listeners = new Map();
        sockets.push(this);
        queueMicrotask(() => this.emit("open", {}));
      }
      addEventListener(type, fn) {
        if (!this.listeners.has(type)) this.listeners.set(type, []);
        this.listeners.get(type).push(fn);
      }
      send(payload) { this.sent.push(payload); const m = JSON.parse(payload); if (m.method === "eth_chainId") queueMicrotask(() => this.emit("message", { data: JSON.stringify({ jsonrpc: "2.0", id: m.id, result: "0x1" }) })); }
      close() { this.closed = true; }
      emit(type, ev) {
        for (const fn of this.listeners.get(type) ?? []) fn(ev);
      }
    }

    const dir = path.join(tmp(), "state");
    const files = tmp();
    const jar = addr(0x1a1);
    const weth = addr(0xe1);
    fs.writeFileSync(path.join(files, "tl.json"), JSON.stringify([{ address: weth, symbol: "WETH", decimals: 18 }]));
    fs.writeFileSync(path.join(files, "q.json"), JSON.stringify({ generatedAtMs: NOW - 1000, uniPriceUsd: "7.5", uniBuySlippageBps: "25", baseReleaseGasUsd: "40", tokens: { [weth]: { priceUsd: "5000", unwindSlippageBps: "10", swapFeeBps: "5", marginalGasUsd: "3" } } }));
    const chain = mockChain({ headTs: NOW_S });
    chain.on(weth, F.ABI.balanceOf, () => [20n * WAD]).on(weth, F.ABI.decimals, () => [18n]);

    const t0 = Date.now();
    const cap = capture();
    const runPromise = R.main(["--poll-ms", "60000", "--state-dir", dir], {
      env: {
        HIDDEN_EDGES_LIVE_ARMED: "0",
        HIDDEN_EDGES_WS_URLS: "wss://eth-ws.example.invalid/v2/secret",
        FIREPIT_RPC_URLS: "https://rpc.example.invalid/key",
        FIREPIT_TOKEN_JAR: jar,
        FIREPIT_TOKEN_LIST_FILE: path.join(files, "tl.json"),
        FIREPIT_QUOTES_FILE: path.join(files, "q.json"),
        MORPHO_ENABLED: "0",
        EULER_ENABLED: "0",
      },
      now: () => NOW,
      stdout: cap.stdout,
      loadDotenv: false,
      rpcFactory: () => chain,
      WebSocketImpl: MockWs,
      maxCycles: 2,
    });

    await new Promise((r) => setTimeout(r, 40));
    assert.equal(sockets.length, 1);
    assert.equal(JSON.parse(sockets[0].sent[0]).method, "eth_chainId", "W68 round 3: the socket proves its chain first");
    assert.deepEqual(JSON.parse(sockets[0].sent[1]).params, ["newHeads"]);

    sockets[0].emit("message", {
      data: JSON.stringify({
        jsonrpc: "2.0",
        method: "eth_subscription",
        params: {
          subscription: "0x1",
          result: { number: S.toQuantity(24_000_005n), timestamp: S.toQuantity(NOW_S), baseFeePerGas: "0x2540be400" },
        },
      }),
    });

    const code = await runPromise;
    const elapsedMs = Date.now() - t0;
    assert.equal(code, 0);
    assert.ok(elapsedMs < 5_000, `WS newHeads must wake runner well before 60s poll fallback (took ${elapsedMs}ms)`);
    assert.equal(sockets[0].closed, true);
    const status = JSON.parse(fs.readFileSync(path.join(dir, "keeper_status.json"), "utf8"));
    assert.equal(status.triggerSource, "ws_newHeads");
    // W68 round 2: the WS head (24000005) only woke the runner; the cycle's head is the HTTP RPC's (24000000).
    assert.equal(status.scanners.firepit.summary.block, "24000000");
    assert.equal(chain.methods.filter((m) => m === "eth_getBlockByNumber").length, 2, "every cycle reads its head from the HTTP RPC (one RTT), never from the WS head");
  });

  it("W68 round 2: a fresh WS head never masks a 1-hour-stale HTTP RPC head (STALE_HEAD still fires on the WS-woken cycle)", async () => {
    const sockets = [];
    class MockWs {
      constructor(url) {
        this.url = url;
        this.sent = [];
        this.closed = false;
        this.listeners = new Map();
        sockets.push(this);
        queueMicrotask(() => this.emit("open", {}));
      }
      addEventListener(type, fn) {
        if (!this.listeners.has(type)) this.listeners.set(type, []);
        this.listeners.get(type).push(fn);
      }
      send(payload) { this.sent.push(payload); const m = JSON.parse(payload); if (m.method === "eth_chainId") queueMicrotask(() => this.emit("message", { data: JSON.stringify({ jsonrpc: "2.0", id: m.id, result: "0x1" }) })); }
      close() { this.closed = true; }
      emit(type, ev) {
        for (const fn of this.listeners.get(type) ?? []) fn(ev);
      }
    }
    const dir = path.join(tmp(), "state");
    const files = tmp();
    const jar = addr(0x1a1);
    const weth = addr(0xe1);
    fs.writeFileSync(path.join(files, "tl.json"), JSON.stringify([{ address: weth, symbol: "WETH", decimals: 18 }]));
    fs.writeFileSync(path.join(files, "q.json"), JSON.stringify({ generatedAtMs: NOW - 1000, uniPriceUsd: "7.5", uniBuySlippageBps: "25", baseReleaseGasUsd: "40", tokens: { [weth]: { priceUsd: "5000", unwindSlippageBps: "10", swapFeeBps: "5", marginalGasUsd: "3" } } }));
    const chain = mockChain({ headTs: NOW_S - 3_600n }); // the HTTP RPC is stuck one hour behind
    chain.on(weth, F.ABI.balanceOf, () => [20n * WAD]).on(weth, F.ABI.decimals, () => [18n]);
    const runPromise = R.main(["--poll-ms", "60000", "--state-dir", dir], {
      env: {
        HIDDEN_EDGES_LIVE_ARMED: "0",
        HIDDEN_EDGES_WS_URLS: "wss://eth-ws.example.invalid/v2/secret",
        FIREPIT_RPC_URLS: "https://rpc.example.invalid/key",
        FIREPIT_TOKEN_JAR: jar,
        FIREPIT_TOKEN_LIST_FILE: path.join(files, "tl.json"),
        FIREPIT_QUOTES_FILE: path.join(files, "q.json"),
        MORPHO_ENABLED: "0",
        EULER_ENABLED: "0",
      },
      now: () => NOW,
      stdout: capture().stdout,
      loadDotenv: false,
      rpcFactory: () => chain,
      WebSocketImpl: MockWs,
      maxCycles: 2,
    });
    await new Promise((r) => setTimeout(r, 40));
    sockets[0].emit("message", {
      data: JSON.stringify({
        jsonrpc: "2.0",
        method: "eth_subscription",
        params: { subscription: "0x1", result: { number: S.toQuantity(24_000_005n), timestamp: S.toQuantity(NOW_S), baseFeePerGas: "0x2540be400" } },
      }),
    });
    assert.equal(await runPromise, 0);
    const status = JSON.parse(fs.readFileSync(path.join(dir, "keeper_status.json"), "utf8"));
    assert.equal(status.triggerSource, "ws_newHeads");
    assert.equal(status.scanners.firepit.error, "STALE_HEAD", "the WS head must not stand in for the stale RPC head");
  });
});

describe("Wave 49 S2-A: evm_hidden_edges_bot native_pga_kernel (mc_pga_nash_tip_wei)", () => {
  it("auto-loads fail-closed, honors APEX_NAPI_DISABLE=1, verifies startup parity, and enforces EV gate for Firepit/Morpho/Euler", async () => {
    const E18 = 10n ** 18n;
    const dis = await R.loadNativePgaKernel({ env: { HIDDEN_EDGES_LIVE_ARMED: "0", APEX_NAPI_DISABLE: "1" }, force: true });
    assert.equal(dis.nativeLoaded, false);
    assert.equal(dis.reason, "NAPI_DISABLED");

    const jsGate = R.evaluateHiddenEdgePgaGate({
      protocol: "euler_evc",
      grossEvWei: E18,
      baseGasCostWei: E18 / 100n,
      competitorCount: 3n,
      inclusionProbBps: 10_000n,
      maxTipShareBps: 9_000n,
      env: { HIDDEN_EDGES_LIVE_ARMED: "0" },
    });
    assert.equal(jsGate.accepted, true);
    assert.equal(jsGate.quote.engine, "js_twin");
    assert.equal(jsGate.recommendedTipWei, 185_625_000_000_000_000n);
    assert.equal(jsGate.liveBroadcastCapable, false);

    // Negative EV refuses bid
    const negGate = R.evaluateHiddenEdgePgaGate({
      protocol: "firepit",
      grossEvWei: 100n,
      baseGasCostWei: 1_001n,
      competitorCount: 5n,
      inclusionProbBps: 5_000n,
      maxTipShareBps: 9_000n,
      env: { HIDDEN_EDGES_LIVE_ARMED: "0" },
    });
    assert.equal(negGate.accepted, false);
    assert.equal(negGate.failClosed, true);
    assert.equal(negGate.recommendedTipWei, 0n);

    // Pre-PR-#438 missing export -> NAPI_API_MISSING
    const pre = await R.loadNativePgaKernel({
      env: { HIDDEN_EDGES_LIVE_ARMED: "0" },
      importFn: async () => ({ nativeLoaded: true }),
      force: true,
    });
    assert.equal(pre.reason, "NAPI_API_MISSING");

    // Unloaded post-PR-#438 -> NAPI_NATIVE_UNLOADED
    const unl = await R.loadNativePgaKernel({
      env: { HIDDEN_EDGES_LIVE_ARMED: "0" },
      importFn: async () => ({ nativeLoaded: false, fleet_kernels_contract: () => null, mc_pga_nash_tip_wei: () => {} }),
      force: true,
    });
    assert.equal(unl.reason, "NAPI_NATIVE_UNLOADED");

    // Buggy native failing parity -> NAPI_PARITY_MISMATCH
    const bad = await R.loadNativePgaKernel({
      env: { HIDDEN_EDGES_LIVE_ARMED: "0" },
      importFn: async () => ({
        nativeLoaded: true,
        fleet_kernels_contract: () => R.FLEET_KERNELS_CONTRACT,
        mc_pga_nash_tip_wei: (...args) => ({ ...R.mcPgaNashTipWeiTwin(...args), tip_wei: 7n }),
      }),
      force: true,
    });
    assert.equal(bad.nativeLoaded, false);
    assert.equal(bad.reason, "NAPI_PARITY_MISMATCH");

    // Valid mock PR-#438 native addon -> nativeLoaded=true, 0 mismatches
    const good = await R.loadNativePgaKernel({
      env: { HIDDEN_EDGES_LIVE_ARMED: "0" },
      importFn: async () => ({
        nativeLoaded: true,
        fleet_kernels_contract: () => R.FLEET_KERNELS_CONTRACT,
        mc_pga_nash_tip_wei: (...args) => R.mcPgaNashTipWeiTwin(...args),
      }),
      crossCheck: true,
      force: true,
    });
    assert.equal(good.nativeLoaded, true);
    assert.equal(good.startupParityVerified, true);
    const natGate = R.evaluateHiddenEdgePgaGate({
      protocol: "morpho_preliq",
      grossEvWei: E18,
      baseGasCostWei: E18 / 100n,
      competitorCount: 3n,
      inclusionProbBps: 10_000n,
      maxTipShareBps: 9_000n,
      env: { HIDDEN_EDGES_LIVE_ARMED: "0" },
    });
    assert.equal(natGate.quote.engine, "rust_napi");
    assert.equal(natGate.recommendedTipWei, jsGate.recommendedTipWei);
    assert.equal(R.nativePgaKernelStatus().stats.parityMismatches, 0);

    // Float refusal & malformed armed flag refusal (W67 SPEED-8: an armed "1" now keeps the verified native kernel,
    // covered in w67_morpho_indexer_and_flashloan_sizer.test.mjs)
    assert.throws(() => R.solveHiddenEdgePgaTipWei(1.5, 0n, 1n, 10_000n, 5_000n), TypeError);
    await assert.rejects(() => R.loadNativePgaKernel({ env: { HIDDEN_EDGES_LIVE_ARMED: "yes" }, force: true }), /FLAG_MALFORMED/);

    // Restore default loader state
    await R.loadNativePgaKernel({ env: { HIDDEN_EDGES_LIVE_ARMED: "0" }, force: true });
  });
});
