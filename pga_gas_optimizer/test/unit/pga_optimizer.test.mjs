// Wave 18-C PGA gas optimizer: unit + end-to-end + mutation-checked guard tests.
// Fake fetch / fake clocks / temp dirs only: nothing leaves the process, no key exists anywhere in this file.
import { after, describe, test } from "node:test";
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import * as CAL from "../../pga_calibrator.mjs";
import * as MON from "../../rpc_race_monitor.mjs";
import * as RUN from "../../pga_runner.mjs";

const PKG = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
const GW = 1_000_000_000n;
const NOW = 1_795_737_600_000;
const PCT = [10, 25, 50, 75, 90];
const hx = (n) => `0x${BigInt(n).toString(16)}`;
const TMP_DIRS = [];
const tmp = (tag) => {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), `apex-pga-${tag}-`));
  TMP_DIRS.push(d);
  return d;
};
after(() => {
  for (const d of TMP_DIRS) fs.rmSync(d, { recursive: true, force: true });
});

// ---------------------------------------------------------------------------------------------------- fixtures

function mkFH({ blocks = 10, base = GW, tips = () => [100n, 200n, 300n, 400n, 500n], ratio = 0.5 } = {}) {
  return {
    oldestBlock: hx(1000),
    baseFeePerGas: Array.from({ length: blocks + 1 }, (_, i) => hx(typeof base === "function" ? base(i) : base)),
    gasUsedRatio: Array.from({ length: blocks }, () => ratio),
    reward: Array.from({ length: blocks }, (_, i) => tips(i, blocks).map(hx)),
  };
}
function calIn(over = {}) {
  return {
    chainId: 43114, grossProfitWei: 6n * 10n ** 17n, estGas: 100_000n, baseFeeWei: 0n, feeHistory: mkFH(), feeHistoryPercentiles: PCT,
    competitorCount: 2, revertGasFractionBp: 0n, nativePriceUsdMicros: 25_000_000n, maxGasGwei: "1000000", maxBidShareBp: 10_000n,
    observedMs: NOW - 100, nowMs: NOW, model: "symmetric", ...over,
  };
}
function fakeFetch(handler) {
  const calls = [];
  const f = async (url, init) => {
    const req = JSON.parse(init.body);
    calls.push({ url, req });
    const r = await handler(req, url, init);
    return r.raw ?? { ok: true, status: 200, text: async () => JSON.stringify({ jsonrpc: "2.0", id: req.id, ...r }) };
  };
  f.calls = calls;
  return f;
}
const fixedClock = (rttUs) => ({ nowUs: () => 1_000_000, startTimer: (m) => m, elapsedUs: () => rttUs });
const SECRET_URL = "https://rpc.example.invalid/v2/TOPSECRETKEY123456?apikey=QUERYSECRET987654";
const chainHandler = (chainId, head = 5000n) => (req) => {
  if (req.method === "eth_chainId") return { result: hx(chainId) };
  if (req.method === "eth_getBlockByNumber") return { result: { number: hx(head), timestamp: hx(1_700_000_000), baseFeePerGas: hx(GW) } };
  if (req.method === "eth_feeHistory") return { result: mkFH({ blocks: Number(BigInt(req.params[0])) }) };
  return { error: { code: -32601, message: "method not found" } };
};
const mkClient = (id, fetchImpl, rttUs = 1000, url = `https://rpc-${id}.example.invalid/KEY${id}SECRETXYZ`) =>
  MON.createRpcClient({ url, id, fetchImpl, clock: fixedClock(rttUs), env: {} });

// Mutation harness: copy the three modules to a temp dir with ONE exact-text edit and import the copy.
async function loadMutant(file, find, replace) {
  const dir = tmp("mut");
  for (const f of ["pga_calibrator.mjs", "rpc_race_monitor.mjs", "pga_runner.mjs"]) {
    let src = fs.readFileSync(path.join(PKG, f), "utf8");
    if (f === file) {
      assert.equal(src.split(find).length - 1, 1, `mutation anchor must occur exactly once in ${f}: ${find}`);
      src = src.replace(find, replace);
    }
    fs.writeFileSync(path.join(dir, f), src);
  }
  const imp = (f) => import(`${pathToFileURL(path.join(dir, f)).href}?m=${Math.random().toString(36).slice(2)}`);
  return { CAL: await imp("pga_calibrator.mjs"), MON: await imp("rpc_race_monitor.mjs"), RUN: await imp("pga_runner.mjs") };
}

// ---------------------------------------------------------------------------------------------------- 1. read-only allowlist

describe("read-only RPC allowlist", () => {
  test("the allowlist is exactly the six read-only methods and cannot be extended", () => {
    assert.deepEqual([...MON.READ_ONLY_METHODS], ["eth_chainId", "eth_blockNumber", "eth_getBlockByNumber", "eth_gasPrice", "eth_maxPriorityFeePerGas", "eth_feeHistory"]);
    assert.ok(Object.isFrozen(MON.READ_ONLY_METHODS));
    assert.throws(() => MON.READ_ONLY_METHODS.push("eth_sendRawTransaction"), TypeError);
    for (const m of MON.READ_ONLY_METHODS) assert.equal(MON.assertReadOnlyMethod(m), m);
  });

  test("every non-allowlisted method throws BEFORE any network I/O", async () => {
    const f = fakeFetch(() => ({ result: "0x1" }));
    const c = mkClient("a", f);
    const bad = ["eth_sendRawTransaction", "eth_sendTransaction", "eth_call", "eth_sign", "eth_signTransaction", "personal_unlockAccount", "debug_traceTransaction",
      "wallet_addEthereumChain", "eth_getBalance", "ETH_CHAINID", "eth_chainId ", "eth_chainId\n", "__proto__", "", "eth_feeHistory,eth_sendRawTransaction"];
    for (const m of bad) await assert.rejects(() => c.call(m, []), MON.RpcMethodForbiddenError, `method ${JSON.stringify(m)} must be refused`);
    for (const m of [undefined, null, 42, {}, ["eth_chainId"], Symbol.iterator]) await assert.rejects(() => c.call(m, []), MON.RpcMethodForbiddenError);
    assert.equal(f.calls.length, 0, "fetch must never be reached for a forbidden method");
  });

  test("an allowed call sends exactly one well-formed JSON-RPC 2.0 request and returns the result with an RTT", async () => {
    const f = fakeFetch(() => ({ result: "0x3e7" }));
    const c = mkClient("a", f, 4321);
    const { result, rttUs } = await c.call("eth_chainId");
    assert.equal(result, "0x3e7");
    assert.equal(rttUs, 4321);
    assert.equal(f.calls.length, 1);
    assert.deepEqual(f.calls[0].req, { jsonrpc: "2.0", id: 1, method: "eth_chainId", params: [] });
    await assert.rejects(() => c.call("eth_chainId", "not-an-array"), MON.RpcError);
  });
});

// ---------------------------------------------------------------------------------------------------- 2. redaction

describe("redactUrl", () => {
  test("keeps only scheme://host for every URL shape that can carry a key", () => {
    assert.equal(MON.redactUrl("https://eth-mainnet.g.alchemy.com/v2/SECRETKEY123"), "https://eth-mainnet.g.alchemy.com/***");
    assert.equal(MON.redactUrl("https://x.quiknode.pro/abcdef0123456789/"), "https://x.quiknode.pro/***");
    assert.equal(MON.redactUrl("https://host.example.invalid/?apikey=QSECRET"), "https://host.example.invalid/***");
    assert.equal(MON.redactUrl("https://user:pa55w0rd@host.example.invalid:8545/path"), "https://host.example.invalid:8545/***");
    assert.equal(MON.redactUrl("wss://h.example.invalid/ws/TOKEN#frag"), "wss://h.example.invalid/***");
    assert.equal(MON.redactUrl("plain https://rpc.hyperliquid.xyz/evm failed"), "plain https://rpc.hyperliquid.xyz/*** failed");
    assert.equal(MON.redactUrl("https://bare.example.invalid"), "https://bare.example.invalid");
  });
  test("redacts URLs inside Error objects and never throws", () => {
    assert.ok(!MON.redactUrl(new Error(`connect failed ${SECRET_URL}`)).includes("TOPSECRETKEY123456"));
    assert.ok(!MON.redactUrl({ message: `x ${SECRET_URL}` }).includes("QUERYSECRET987654"));
    assert.equal(MON.redactUrl(null), "");
    assert.equal(MON.redactUrl(undefined), "");
    assert.equal(MON.redactUrl({ toString() { throw new Error("boom"); } }), "[unprintable]");
    assert.equal(MON.redactUrl(12345), "12345");
  });
  test("transport, HTTP and JSON-RPC errors never carry the key (scheme-less fragments included)", async () => {
    const throwing = mkClient("a", async () => { throw new Error(`connect ECONNREFUSED ${SECRET_URL}`); }, 1, SECRET_URL);
    const e1 = await throwing.call("eth_chainId").catch((e) => e);
    assert.ok(e1 instanceof MON.RpcError);
    for (const s of ["TOPSECRETKEY123456", "QUERYSECRET987654"]) assert.ok(!e1.message.includes(s), e1.message);
    const bare = mkClient("b", async () => { throw new Error("socket hang up while requesting /v2/TOPSECRETKEY123456"); }, 1, SECRET_URL);
    const e2 = await bare.call("eth_chainId").catch((e) => e);
    assert.ok(!e2.message.includes("TOPSECRETKEY123456"), "second-layer scrub must mask a bare path token");
    const http = mkClient("c", fakeFetch(() => ({ raw: { ok: false, status: 500, text: async () => `upstream ${SECRET_URL}` } })), 1, SECRET_URL);
    const e3 = await http.call("eth_chainId").catch((e) => e);
    assert.ok(e3.message.includes("HTTP 500") && !e3.message.includes("QUERYSECRET987654"));
    const rpcErr = mkClient("d", fakeFetch(() => ({ error: { code: -32000, message: `bad ${SECRET_URL}` } })), 1, SECRET_URL);
    const e4 = await rpcErr.call("eth_chainId").catch((e) => e);
    assert.ok(e4.kind === "rpc" && !e4.message.includes("TOPSECRETKEY123456"));
    assert.equal(throwing.redacted, "https://rpc.example.invalid/***");
    assert.ok(!JSON.stringify(throwing).includes("TOPSECRETKEY123456"));
  });
  test("non-http(s) and malformed URLs are rejected at construction", () => {
    for (const url of ["file:///etc/passwd", "ftp://h.example.invalid/x", "javascript:alert(1)", "not a url", ""]) {
      assert.throws(() => MON.createRpcClient({ url, id: "x", fetchImpl: async () => ({}), env: {} }), MON.RpcError, url);
    }
    assert.throws(() => MON.createRpcClient({ url: 42, id: "x", fetchImpl: async () => ({}), env: {} }), MON.RpcError);
  });
});

// ---------------------------------------------------------------------------------------------------- 3. protocol hardening

describe("JSON-RPC protocol hardening", () => {
  test("id mismatch, non-JSON, missing result, wrong version, oversized body and timeouts fail closed", async () => {
    const mk = (fn) => mkClient("p", fakeFetch(fn));
    await assert.rejects(() => mk(() => ({ raw: { ok: true, status: 200, text: async () => JSON.stringify({ jsonrpc: "2.0", id: 99, result: "0x1" }) } })).call("eth_chainId"), /malformed JSON-RPC envelope/);
    await assert.rejects(() => mk(() => ({ raw: { ok: true, status: 200, text: async () => "<html>" } })).call("eth_chainId"), /not JSON/);
    await assert.rejects(() => mk(() => ({ raw: { ok: true, status: 200, text: async () => JSON.stringify({ jsonrpc: "2.0", id: 1 }) } })).call("eth_chainId"), /neither result nor error/);
    await assert.rejects(() => mk(() => ({ raw: { ok: true, status: 200, text: async () => JSON.stringify({ jsonrpc: "1.0", id: 1, result: "0x1" }) } })).call("eth_chainId"), /malformed/);
    await assert.rejects(() => mk(() => ({ raw: { ok: true, status: 200, text: async () => "x".repeat(4 * 1024 * 1024 + 1) } })).call("eth_chainId"), /too large/);
    const hang = MON.createRpcClient({
      url: "https://slow.example.invalid/KEYSLOW123", id: "s", timeoutMs: 25, clock: fixedClock(1), env: {},
      fetchImpl: (_u, init) => new Promise((_res, rej) => init.signal.addEventListener("abort", () => rej(Object.assign(new Error("aborted"), { name: "AbortError" })))),
    });
    const e = await hang.call("eth_chainId").catch((x) => x);
    assert.equal(e.kind, "timeout");
  });
});

// ---------------------------------------------------------------------------------------------------- 4. race monitor

describe("multi-RPC head-latency race", () => {
  const eps = ["A", "B", "C"].map((id) => ({ id, redacted: `https://rpc-${id}.example.invalid/***` }));
  const ok = (id, n, rttUs, arrivalUs) => ({ id, ok: true, blockNumber: BigInt(n), rttUs, arrivalUs });
  const okc = (id, n, rttUs, round) => ok(id, n, rttUs, round * 1_000_000 + rttUs); // arrival = round start + RTT, as in the real poller

  test("EWMA RTT is exact integer math", () => {
    const m = new MON.RaceMonitor({ endpoints: eps, ewmaAlphaBp: 2_000 });
    m.recordRound([ok("A", 100, 100_000, 1)]);
    assert.equal(m.snapshot().find((r) => r.id === "A").ewmaRttUs, 100_000);
    m.recordRound([ok("A", 101, 200_000, 2)]);
    assert.equal(m.snapshot().find((r) => r.id === "A").ewmaRttUs, 120_000); // (2000*200000 + 8000*100000) / 10000
    assert.throws(() => new MON.RaceMonitor({ endpoints: eps, ewmaAlphaBp: 0 }), MON.RpcError);
    assert.throws(() => new MON.RaceMonitor({ endpoints: [] }), MON.RpcError);
  });

  test("head-first-seen win rate counts only blocks reported by >= 2 endpoints", () => {
    const m = new MON.RaceMonitor({ endpoints: eps });
    m.recordRound([ok("A", 100, 5, 1005), ok("B", 100, 9, 1009), ok("C", 98, 7, 1007)]);
    m.recordRound([ok("A", 101, 5, 2005), ok("B", 101, 3, 2003), ok("C", 99, 1, 2001)]);
    m.recordRound([ok("A", 102, 4, 3004), ok("B", 102, 9, 3009), ok("C", 100, 2, 3002)]);
    const s = Object.fromEntries(m.snapshot().map((r) => [r.id, r]));
    // contested: 100 (A,B,C -> A@1005 wins), 101 (A,B -> B wins), 102 (A,B -> A wins); 98, 99 uncontested
    assert.equal(s.A.contestedBlocks, 3);
    assert.equal(s.A.headWins, 2);
    assert.equal(s.A.headWinRateBps, 6666);
    assert.equal(s.B.headWinRateBps, 3333);
    assert.equal(s.C.headWinRateBps, 0);
  });

  test("lag and stale-round counters track an endpoint stuck behind the head", () => {
    const m = new MON.RaceMonitor({ endpoints: eps, staleLagBlocks: 2 });
    m.recordRound([ok("A", 100, 5, 1), ok("B", 100, 5, 2), ok("C", 98, 5, 3)]);
    m.recordRound([ok("A", 101, 5, 4), ok("B", 101, 5, 5), ok("C", 99, 5, 6)]);
    m.recordRound([ok("A", 102, 5, 7), ok("B", 101, 5, 8), ok("C", 102, 5, 9)]);
    const s = Object.fromEntries(m.snapshot().map((r) => [r.id, r]));
    assert.equal(s.C.staleCount, 2);
    assert.equal(s.C.lagBlocks, 0);
    assert.equal(s.B.lagBlocks, 1);
    assert.equal(s.B.staleCount, 0);
    assert.equal(s.A.lagBlocks, 0);
  });

  test("ranking: current+fast first, lagging below slower-but-current, failing quarantined, recovery restores, no-data last", () => {
    const m = new MON.RaceMonitor({ endpoints: [...eps, { id: "D", redacted: "https://rpc-D.example.invalid/***" }], maxConsecutiveFailures: 3 });
    m.recordRound([okc("A", 100, 10_000, 1), okc("B", 100, 40_000, 1), okc("C", 98, 5_000, 1), { id: "D", ok: false, error: "x" }]);
    assert.deepEqual(m.snapshot().map((r) => r.id), ["A", "B", "C", "D"], "C is fastest but 2 blocks behind, so it ranks below slower-but-current B; D never answered");
    for (let r = 2; r <= 3; r++) m.recordRound([{ id: "A", ok: false, error: "x" }, okc("B", 99 + r, 40_000, r), okc("C", 99 + r, 5_000, r), { id: "D", ok: false, error: "x" }]);
    m.recordRound([{ id: "A", ok: false, error: "x" }, okc("B", 104, 40_000, 4), okc("C", 104, 5_000, 4), { id: "D", ok: false, error: "x" }]);
    const snap = m.snapshot();
    const a = snap.find((r) => r.id === "A");
    assert.equal(a.consecutiveFailures, 3);
    assert.equal(a.healthy, false);
    assert.deepEqual(snap.map((r) => r.id).slice(0, 2), ["C", "B"], "quarantined A and dead D sink below the healthy pair");
    assert.ok(snap.findIndex((r) => r.id === "A") > snap.findIndex((r) => r.id === "B"));
    m.recordRound([okc("A", 105, 10_000, 5), okc("B", 105, 40_000, 5), okc("C", 105, 5_000, 5), { id: "D", ok: false, error: "x" }]);
    const rec = m.snapshot();
    assert.equal(rec.find((r) => r.id === "A").consecutiveFailures, 0);
    assert.equal(rec.find((r) => r.id === "A").healthy, true);
    assert.deepEqual(rec.map((r) => r.id), ["C", "A", "B", "D"], "recovered A re-enters between the fast and the slow endpoint");
    assert.equal(rec[0].rank, 1);
  });

  test("snapshots carry only redacted endpoint labels", () => {
    const c = mkClient("A", fakeFetch(chainHandler(999)), 1, SECRET_URL);
    const m = new MON.RaceMonitor({ endpoints: [{ id: c.id, redacted: c.redacted }] });
    assert.ok(!JSON.stringify(m.snapshot()).includes("TOPSECRETKEY123456"));
    assert.equal(m.snapshot()[0].redacted, "https://rpc.example.invalid/***");
  });

  test("pollRound races block + feeHistory on every endpoint using only allowlisted methods", async () => {
    const fa = fakeFetch(chainHandler(999, 5000n));
    const fb = fakeFetch(chainHandler(999, 5000n));
    const fc = fakeFetch(() => { throw new Error(`down ${SECRET_URL}`); });
    const clients = [mkClient("a", fa, 8_000), mkClient("b", fb, 30_000), mkClient("c", fc, 1, SECRET_URL)];
    const monitor = new MON.RaceMonitor({ endpoints: clients.map((c) => ({ id: c.id, redacted: c.redacted })) });
    const round = await MON.pollRound({ clients, monitor, percentiles: PCT, feeHistoryBlocks: 12, haltFiles: [], clock: { nowUs: () => 1_000_000 } });
    assert.equal(round.blocks.size, 2);
    assert.equal(round.feeHistories.size, 2);
    assert.ok(round.errors.has("c"));
    assert.ok(!round.errors.get("c").includes("TOPSECRETKEY123456"));
    for (const f of [fa, fb]) assert.deepEqual(f.calls.map((x) => x.req.method).sort(), ["eth_feeHistory", "eth_getBlockByNumber"]);
    assert.deepEqual(fa.calls.find((x) => x.req.method === "eth_feeHistory").req.params, ["0xc", "latest", PCT]);
    assert.equal(monitor.snapshot()[0].id, "a");
    assert.equal(monitor.snapshot().find((r) => r.id === "c").consecutiveFailures, 1);
  });

  test("a HALT file stops pollRound before any request; an unreadable HALT path fails closed", async () => {
    const dir = tmp("halt");
    const halt = path.join(dir, "HALT");
    fs.writeFileSync(halt, "stop");
    const f = fakeFetch(chainHandler(999));
    const c = mkClient("a", f);
    const monitor = new MON.RaceMonitor({ endpoints: [{ id: "a", redacted: c.redacted }] });
    await assert.rejects(() => MON.pollRound({ clients: [c], monitor, percentiles: PCT, haltFiles: [path.join(dir, "NOPE"), halt] }), MON.HaltError);
    assert.equal(f.calls.length, 0);
    assert.equal(MON.haltFilePresent([path.join(dir, "NOPE")]), null);
    assert.equal(MON.haltFilePresent([halt]), halt);
    const eacces = { statSync() { throw Object.assign(new Error("denied"), { code: "EACCES" }); } };
    assert.equal(MON.haltFilePresent(["/x/HALT"], eacces), "/x/HALT", "cannot inspect => assume halted");
  });

  test("verifyChainIds drops a wrong-chain endpoint and a dead one", async () => {
    const good = mkClient("g", fakeFetch(chainHandler(999)));
    const wrong = mkClient("w", fakeFetch(chainHandler(1)));
    const dead = mkClient("d", fakeFetch(() => { throw new Error("nope"); }));
    const { good: ok2, rejected } = await MON.verifyChainIds([good, wrong, dead], 999);
    assert.deepEqual(ok2.map((c) => c.id), ["g"]);
    assert.deepEqual(rejected.map((r) => r.id).sort(), ["d", "w"]);
    assert.equal(rejected.find((r) => r.id === "w").reason, "WRONG_CHAIN_ID");
  });
});

// ---------------------------------------------------------------------------------------------------- 5. disarmed switch

describe("PGA_LIVE_ARMED stays 0", () => {
  test("only unset or exactly 0 passes; everything else is refused", () => {
    assert.equal(MON.assertDisarmed({}), true);
    assert.equal(MON.assertDisarmed({ PGA_LIVE_ARMED: "0" }), true);
    for (const v of ["1", "true", "", "yes", "00", " 0", "0 ", "armed"]) assert.throws(() => MON.assertDisarmed({ PGA_LIVE_ARMED: v }), MON.ArmedRefusedError, JSON.stringify(v));
    assert.throws(() => MON.createRpcClient({ url: "https://x.example.invalid/", id: "x", fetchImpl: async () => ({}), env: { PGA_LIVE_ARMED: "1" } }), MON.ArmedRefusedError);
  });
  test("none of the modules is live-capable and none can reach a send path", () => {
    assert.equal(CAL.PGA_LIVE_CAPABLE, false);
    assert.equal(MON.PGA_LIVE_CAPABLE, false);
    assert.equal(RUN.PGA_LIVE_CAPABLE, false);
    for (const f of ["pga_calibrator.mjs", "rpc_race_monitor.mjs", "pga_runner.mjs"]) {
      const src = fs.readFileSync(path.join(PKG, f), "utf8");
      for (const needle of ["eth_sendRawTransaction", "eth_sendTransaction", "signTransaction", "Wallet", "privateKey", "child_process", "require("]) assert.ok(!src.includes(needle), `${f} must not contain ${needle}`);
      for (const m of src.matchAll(/(?:from|import)\s*\(?\s*["']([^"']+)["']/g)) assert.ok(m[1].startsWith("node:") || m[1].startsWith("./"), `${f} imports ${m[1]}`);
    }
    assert.ok(!fs.existsSync(path.join(PKG, "node_modules")));
    assert.ok(!("dependencies" in JSON.parse(fs.readFileSync(path.join(PKG, "package.json"), "utf8"))));
  });
});

// ---------------------------------------------------------------------------------------------------- 6. feeHistory parsing (fail closed)

describe("eth_feeHistory parsing", () => {
  const parse = (raw, p = PCT) => CAL.parseFeeHistory(raw, { percentiles: p });
  const clone = (fn) => { const x = JSON.parse(JSON.stringify(mkFH())); fn(x); return x; };

  test("a well-formed answer parses to exact BigInts and summarizes exactly", () => {
    const fh = parse(mkFH({ blocks: 5, base: (i) => GW + BigInt(i), tips: (i) => [BigInt(i + 1), 20n, 30n, 40n, 50n] }));
    assert.equal(fh.blockCount, 5);
    assert.equal(typeof fh.baseFeePerGas[0], "bigint");
    const s = CAL.summarizeFeeHistory(fh);
    assert.equal(s.nextBaseFeeWei, GW + 5n);
    assert.equal(s.latestBaseFeeWei, GW + 4n);
    assert.equal(s.medianTipsWei[0], 3n);
    assert.deepEqual(s.latestTipsWei, [5n, 20n, 30n, 40n, 50n]);
    assert.equal(s.avgGasUsedBps, 5000n);
    assert.equal(CAL.medianBig([10n, 20n, 30n, 40n]), 25n);
    assert.equal(CAL.parseFeeHistory(clone((x) => { x.reward[0][0] = "0xFF"; x.reward[0][1] = "0xFF"; }), { percentiles: PCT }).reward[0][0], 255n);
  });

  test("every corrupt shape throws PgaInputError", () => {
    const corrupt = {
      "null": null, "array": [], "string": "0x1", "missing reward": clone((x) => delete x.reward), "missing baseFee": clone((x) => delete x.baseFeePerGas),
      "missing oldestBlock": clone((x) => delete x.oldestBlock), "baseFee length n": clone((x) => x.baseFeePerGas.pop()), "baseFee length n+2": clone((x) => x.baseFeePerGas.push("0x1")),
      "reward rows n-1": clone((x) => x.reward.pop()), "reward row width": clone((x) => x.reward[3].pop()), "no 0x": clone((x) => { x.reward[0][0] = "ff"; }),
      "leading zero": clone((x) => { x.reward[0][0] = "0x01"; }), "upper 0X": clone((x) => { x.reward[0][0] = "0X1"; }), "empty hex": clone((x) => { x.reward[0][0] = "0x"; }),
      "negative": clone((x) => { x.baseFeePerGas[2] = "-0x1"; }), "overflow 129 bit": clone((x) => { x.baseFeePerGas[0] = `0x1${"0".repeat(32)}`; }),
      "number quantity": clone((x) => { x.reward[0][0] = 100; }), "ratio NaN": clone((x) => { x.gasUsedRatio[0] = NaN; }), "ratio >1": clone((x) => { x.gasUsedRatio[0] = 1.5; }),
      "ratio negative": clone((x) => { x.gasUsedRatio[0] = -0.1; }), "ratio string": clone((x) => { x.gasUsedRatio[0] = "0.5"; }),
      "non-monotone reward": clone((x) => { x.reward[2] = ["0x1f4", "0xc8", "0x12c", "0x190", "0x1f4"]; }), "zero blocks": { oldestBlock: "0x1", baseFeePerGas: ["0x1"], gasUsedRatio: [], reward: [] },
    };
    for (const [name, raw] of Object.entries(corrupt)) assert.throws(() => parse(raw), CAL.PgaInputError, name);
    assert.equal(`0x${"f".repeat(32)}` && parse(clone((x) => { x.baseFeePerGas[0] = `0x${"f".repeat(32)}`; })).baseFeePerGas[0], CAL.UINT128_MAX);
  });

  test("invalid percentile lists are refused", () => {
    for (const p of [[], [50, 10], [0], [100], [10, 10], "10", [1.5], [1, 2, 3, 4, 5, 6, 7, 8, 9, 10], null]) assert.throws(() => parse(mkFH(), p), CAL.PgaInputError, JSON.stringify(p));
  });
});

// ---------------------------------------------------------------------------------------------------- 7. strict scalar parsing

describe("strict exact-integer input", () => {
  test("toBig rejects floats, NaN, bool, negatives, junk strings and overflow", () => {
    for (const v of [-1n, -1, 1.5, NaN, Infinity, true, null, undefined, "1e3", " 1", "-5", "0x", "01", "1_000", "abc", 1e21, {}, [], CAL.UINT128_MAX + 1n]) {
      assert.throws(() => CAL.toBig(v, "x"), CAL.PgaInputError, String(v));
    }
    assert.equal(CAL.toBig("0xff", "x"), 255n);
    assert.equal(CAL.toBig("340282366920938463463374607431768211455", "x"), CAL.UINT128_MAX);
    assert.equal(CAL.toBig(7, "x", { min: 7n, max: 7n }), 7n);
  });
  test("gweiToWei is exact to 9 decimals and refuses float gwei", () => {
    assert.equal(CAL.gweiToWei("0.000000001", "g"), 1n);
    assert.equal(CAL.gweiToWei("12.5", "g"), 12_500_000_000n);
    assert.equal(CAL.gweiToWei(3, "g"), 3n * GW);
    for (const v of ["0.0000000001", "-1", "1e3", "", "abc", 1.5, -1, null]) assert.throws(() => CAL.gweiToWei(v, "g"), CAL.PgaInputError, String(v));
  });
  test("calibrate refuses missing, stale, future, credential-like, negative and overflowing inputs", () => {
    for (const k of ["chainId", "grossProfitWei", "estGas", "baseFeeWei", "feeHistory", "feeHistoryPercentiles", "competitorCount", "revertGasFractionBp", "nativePriceUsdMicros", "maxGasGwei", "observedMs", "nowMs"]) {
      const i = calIn();
      delete i[k];
      assert.throws(() => CAL.calibrate(i), CAL.PgaInputError, `missing ${k}`);
    }
    const bad = [{ grossProfitWei: -1n }, { grossProfitWei: 1.5 }, { grossProfitWei: 10 ** 21 }, { estGas: 0n }, { estGas: 1_000_000_001n }, { competitorCount: 65 }, { competitorCount: -1 }, { competitorCount: 1.5 },
      { revertGasFractionBp: 10_001n }, { nativePriceUsdMicros: 0n }, { maxGasGwei: "0" }, { maxGasGwei: "abc" }, { maxGasGwei: -1 }, { model: "bogus" }, { recentReverts: ["x"] },
      { baseFeeWei: -5n }, { maxBidShareBp: 0n }, { maxBidShareBp: 10_001n }, { observedMs: NOW - 5_001 }, { observedMs: NOW + 1 }, { privateKey: "0xabc" }, { apiToken: "t" }, { chainId: 0 }];
    for (const o of bad) assert.throws(() => CAL.calibrate(calIn(o)), CAL.PgaInputError, JSON.stringify(o, (_k, v) => (typeof v === "bigint" ? `${v}n` : v)));
    assert.doesNotThrow(() => CAL.calibrate(calIn({ observedMs: NOW - 5_000 })), "age exactly maxAgeMs is still fresh");
    assert.throws(() => CAL.calibrate(calIn({ feeHistory: { ...mkFH(), reward: [] } })), CAL.PgaInputError);
  });
});

// ---------------------------------------------------------------------------------------------------- 8. Nash tip optimization

describe("exact BigInt Nash tip optimization", () => {
  const V = 6n * 10n ** 17n;
  test("Bayes-Nash shares match the Python spec (k = n + 1 bidders)", () => {
    assert.deepEqual([0, 1, 2, 5, 10].map((n) => CAL.bayesNashShareBp(n)), [0n, 5000n, 6666n, 8333n, 9090n]);
  });

  test("1, 2, 5 and 10 competitors land on the analytic optimum n/(n+1) of the surplus", () => {
    const expected = { 1: 3_000_000_000_000n, 2: 4_000_000_000_000n, 5: 5_000_000_000_000n };
    const tips = [];
    for (const n of [1, 2, 5, 10]) {
      const r = CAL.calibrate(calIn({ competitorCount: n }));
      assert.equal(r.decision, "BID", `n=${n}`);
      assert.equal(typeof r.maxPriorityFeePerGasWei, "bigint");
      const nash = (V * BigInt(n)) / (BigInt(n + 1) * 100_000n);
      assert.equal(r.bayesNashTipWei, nash);
      if (expected[n]) assert.equal(r.maxPriorityFeePerGasWei, expected[n], `n=${n} exact optimum`);
      else assert.ok(r.maxPriorityFeePerGasWei === nash || r.maxPriorityFeePerGasWei === nash + 1n, "n=10 optimum is floor or ceil of the analytic share");
      // no neighbouring wei does better
      for (const d of [-3n, -1n, 1n, 3n]) {
        const o = CAL.evaluateAtTip(calIn({ competitorCount: n }), r.maxPriorityFeePerGasWei + d);
        assert.ok(r.best.evNumerator * o.evDenominator >= o.evNumerator * r.best.evDenominator, `n=${n} d=${d}`);
      }
      assert.ok(r.maxFeePerGasWei >= r.effectiveGasPriceWei);
      tips.push(r);
    }
    assert.ok(tips[0].maxPriorityFeePerGasWei < tips[1].maxPriorityFeePerGasWei && tips[1].maxPriorityFeePerGasWei < tips[2].maxPriorityFeePerGasWei && tips[2].maxPriorityFeePerGasWei < tips[3].maxPriorityFeePerGasWei);
    assert.ok(tips[0].best.pWinPpm > tips[1].best.pWinPpm && tips[1].best.pWinPpm > tips[2].best.pWinPpm && tips[2].best.pWinPpm > tips[3].best.pWinPpm);
  });

  test("exact hand-computed value and win probability (n=1 and n=2)", () => {
    const r1 = CAL.calibrate(calIn({ competitorCount: 1 }));
    assert.equal(r1.best.pWinPpm, 500_000n);
    assert.equal(r1.best.winNetWei, 300_000_000_000_000_000n);
    assert.equal(r1.best.expectedValueWei, 150_000_000_000_000_000n); // 0.5 * 3e17
    assert.equal(r1.best.expectedValueUsdMicros, 3_750_000n); // 0.15 native * $25
    const r2 = CAL.calibrate(calIn({ competitorCount: 2 }));
    assert.equal(r2.best.pWinPpm, 444_444n); // (2/3)^2
    assert.equal(r2.best.expectedValueWei, 88_888_888_888_888_888n); // 4/9 * 2e17, floored
  });

  test("zero competitors: no auction, so the cheapest tip wins; minTip is honoured", () => {
    const r = CAL.calibrate(calIn({ competitorCount: 0 }));
    assert.equal(r.decision, "BID");
    assert.equal(r.maxPriorityFeePerGasWei, 0n);
    assert.equal(r.bayesNashShareBp, 0n);
    assert.equal(CAL.calibrate(calIn({ competitorCount: 0, minTipWei: 7n })).maxPriorityFeePerGasWei, 7n);
  });

  test("revert-adjusted Nash tip grows with the revert burn (Python s_adj = s_bn (1 + R/V))", () => {
    const r0 = CAL.calibrate(calIn({ competitorCount: 3, baseFeeWei: GW, revertGasFractionBp: 0n }));
    const r1 = CAL.calibrate(calIn({ competitorCount: 3, baseFeeWei: GW, revertGasFractionBp: 5_000n }));
    assert.ok(r1.revertAdjustedBayesNashTipWei > r0.revertAdjustedBayesNashTipWei);
    assert.equal(r0.revertAdjustedBayesNashTipWei, r0.bayesNashTipWei);
  });

  test("brute force over EVERY wei: the optimizer returns the exact global argmax (tiny and mid ranges, three models)", () => {
    for (const [range, estGas] of [[1_000n, 1_000n], [12_000n, 1_000n]]) {
      for (const [model, n, rev] of [["symmetric", 3, 0n], ["conservative", 2, 3_000n], ["empirical", 4, 1_500n]]) {
        const inp = calIn({ model, competitorCount: n, revertGasFractionBp: rev, estGas, grossProfitWei: range * estGas, baseFeeWei: 7n, maxGasGwei: "1", feeHistory: mkFH({ tips: () => [100n, 200n, 300n, 400n, 500n].map((t) => (range === 1_000n ? t : t * 12n)) }) });
        const r = CAL.calibrate(inp);
        let best = null;
        for (let t = 0n; t <= range - 7n / estGas; t++) {
          if (t * estGas > range * estGas - 7n * estGas) break;
          const e = CAL.evaluateAtTip(inp, t);
          if (best === null || e.evNumerator * best.evDenominator > best.evNumerator * e.evDenominator) best = e;
        }
        assert.ok(r.best.evNumerator * best.evDenominator === best.evNumerator * r.best.evDenominator, `${model} range=${range}: EV must equal the exhaustive maximum`);
        assert.equal(r.best.tipWei, best.tipWei, `${model} range=${range}: lowest tip achieving it`);
      }
    }
  });

  test("empirical CDF interpolation is exact; conservative is the pointwise minimum of empirical and symmetric", () => {
    const e = (tip, over = {}) => CAL.evaluateAtTip(calIn({ model: "empirical", competitorCount: 1, estGas: 1n, grossProfitWei: 1_000_000_000n, ...over }), tip).pWinPpm;
    assert.equal(e(0n), 0n);
    assert.equal(e(150n), 175_000n); // between (100, 10%) and (200, 25%)
    assert.equal(e(300n), 500_000n);
    assert.equal(e(500n), 900_000n);
    assert.equal(e(750n), 950_000n); // tail knot at 2x the p90 tip = 1000
    assert.equal(e(1000n), 1_000_000n);
    const c = (V2, tip) => ({
      cons: CAL.evaluateAtTip(calIn({ model: "conservative", competitorCount: 1, estGas: 1n, grossProfitWei: V2 }), tip).pWinPpm,
      emp: CAL.evaluateAtTip(calIn({ model: "empirical", competitorCount: 1, estGas: 1n, grossProfitWei: V2 }), tip).pWinPpm,
      sym: CAL.evaluateAtTip(calIn({ model: "symmetric", competitorCount: 1, estGas: 1n, grossProfitWei: V2 }), tip).pWinPpm,
    });
    const a = c(4_000n, 150n);
    assert.equal(a.sym, 37_500n);
    assert.equal(a.cons, a.sym);
    assert.ok(a.sym < a.emp);
    const b = c(400n, 300n);
    assert.equal(b.cons, b.emp);
    assert.ok(b.emp < b.sym);
  });

  test("latency eats inclusion probability exactly (Python f_lat = 1 - lat / block_time, rounded against us)", () => {
    const r = CAL.calibrate(calIn({ competitorCount: 1, decisionLatencyMs: 100, blockTimeMs: 1_000 }));
    assert.equal(r.inputs.inclusionBps, 9_000n);
    assert.equal(r.best.pWinPpm, 450_000n);
    assert.equal(CAL.calibrate(calIn({ decisionLatencyMs: 1, blockTimeMs: 3 })).inputs.inclusionBps, 6_666n);
  });

  test("results stay exact at 10^30 wei (no Number precision loss anywhere)", () => {
    const g = 10n ** 30n + 12_345n;
    const r = CAL.calibrate(calIn({ grossProfitWei: g, maxBidShareBp: 1_000n, competitorCount: 5, estGas: 450_000n, maxGasGwei: "999999999999999" }));
    const Vn = g;
    assert.equal(r.decision, "BID");
    assert.ok(r.maxPriorityFeePerGasWei * 450_000n * 10_000n <= Vn * 1_000n);
    assert.ok((r.maxPriorityFeePerGasWei + 1n) * 450_000n * 10_000n > Vn * 1_000n, "the share cap is exactly binding");
    assert.equal(r.caps.bindingCap, "SHARE_CAP");
    assert.equal(CAL.floorDiv(-7n, 2n), -4n);
    assert.equal(CAL.ceilDiv(7n, 2n), 4n);
  });

  test("JSON-safe serialisation is lossless and raw BigInt JSON is refused by the runtime", () => {
    const r = CAL.calibrate(calIn({ competitorCount: 2 }));
    assert.throws(() => JSON.stringify(r), TypeError);
    const j = JSON.parse(JSON.stringify(CAL.toJsonSafe(r)));
    assert.equal(j.maxPriorityFeePerGasWei, "4000000000000");
    assert.equal(j.schema, CAL.SCHEMA);
    assert.ok(!/e\+|\.\d/.test(JSON.stringify(CAL.toJsonSafe({ a: 1n, b: [2n] }))));
  });
});

// ---------------------------------------------------------------------------------------------------- 9. caps and rejections

describe("hard caps and rejections", () => {
  test("the maxBidShare cap binds exactly", () => {
    const r = CAL.calibrate(calIn({ competitorCount: 5, maxBidShareBp: 1_000n }));
    assert.equal(r.caps.bindingCap, "SHARE_CAP");
    assert.equal(r.maxPriorityFeePerGasWei, (6n * 10n ** 17n * 1_000n) / (10_000n * 100_000n));
    assert.ok(r.best.tipCostWei * 10_000n <= r.inputs.surplusBeforeTipWei * 1_000n);
  });
  test("the maxGasGwei cap binds on the effective gas price and maxFeePerGas never exceeds it", () => {
    const r = CAL.calibrate(calIn({ competitorCount: 5, baseFeeWei: GW, maxGasGwei: "1000" }));
    assert.equal(r.caps.bindingCap, "GAS_CAP");
    assert.equal(r.maxPriorityFeePerGasWei, 1_000n * GW - GW);
    assert.equal(r.effectiveGasPriceWei, 1_000n * GW);
    assert.equal(r.maxFeePerGasWei, 1_000n * GW);
    assert.ok(r.maxFeePerGasWei <= r.caps.maxGasWei);
  });
  test("maxFeePerGas = base * (1 + headroom) + tip when the cap does not bind", () => {
    const r = CAL.calibrate(calIn({ competitorCount: 1, baseFeeWei: 8n * GW, maxBidShareBp: 10_000n }));
    assert.equal(r.maxFeePerGasWei, 8n * GW + (8n * GW * 2_500n) / 10_000n + r.maxPriorityFeePerGasWei);
    assert.equal(CAL.calibrate(calIn({ competitorCount: 1, baseFeeWei: 8n * GW, baseFeeHeadroomBp: 0n })).maxFeePerGasWei, 8n * GW + CAL.calibrate(calIn({ competitorCount: 1, baseFeeWei: 8n * GW })).maxPriorityFeePerGasWei);
  });
  test("the profit floor keeps the win branch above minNetProfitUsdMicros", () => {
    const r = CAL.calibrate(calIn({ competitorCount: 10, minNetProfitUsdMicros: 5_000_000n }));
    assert.equal(r.caps.bindingCap, "PROFIT_FLOOR");
    assert.ok(r.best.winNetWei >= 200_000_000_000_000_000n, "$5 at $25/token = 0.2 native");
    assert.equal(CAL.calibrate(calIn({ minNetProfitUsdMicros: 100_000_000n })).decision, "REJECT_NEGATIVE_EV");
    assert.deepEqual(CAL.calibrate(calIn({ minNetProfitUsdMicros: 100_000_000n })).reasons, ["BELOW_MIN_NET_PROFIT"]);
  });
  test("HyperEVM 2.5M small-block ceiling: 2,500,001 gas is rejected, 2,500,000 is not, the cap cannot be raised", () => {
    const hl = (o) => CAL.calibrate(calIn({ chainId: 999, grossProfitWei: 10n ** 20n, ...o }));
    const over = hl({ estGas: 2_500_001n });
    assert.equal(over.decision, "REJECT_GAS_CAP");
    assert.deepEqual(over.reasons, ["GAS_LIMIT_EXCEEDS_SMALL_BLOCK_CAP"]);
    assert.equal(over.caps.smallBlockCapGas, 2_500_000n);
    assert.equal(over.maxPriorityFeePerGasWei, null);
    assert.equal(hl({ estGas: 2_500_000n }).decision, "BID");
    assert.equal(hl({ estGas: 3_000_000n, smallBlockCapGas: 9_000_000n }).decision, "REJECT_GAS_CAP");
    assert.equal(hl({ estGas: 1_000_001n, smallBlockCapGas: 1_000_000n }).decision, "REJECT_GAS_CAP");
    assert.equal(CAL.calibrate(calIn({ chainId: 43114, grossProfitWei: 10n ** 20n, estGas: 3_000_000n })).decision, "BID", "other chains have no 2.5M ceiling");
  });
  test("a gas cap below base fee + minTip is REJECT_GAS_CAP", () => {
    const a = CAL.calibrate(calIn({ baseFeeWei: 2n * GW, maxGasGwei: "1" }));
    assert.equal(a.decision, "REJECT_GAS_CAP");
    assert.deepEqual(a.reasons, ["GAS_PRICE_CAP_BELOW_BASE_FEE_PLUS_MIN_TIP"]);
    assert.equal(CAL.calibrate(calIn({ baseFeeWei: GW, maxGasGwei: "1", minTipWei: 1n })).decision, "REJECT_GAS_CAP");
  });
  test("REJECT_NEGATIVE_EV: no surplus, stale latency, revert-dominated auctions", () => {
    const n1 = CAL.calibrate(calIn({ grossProfitWei: 5n * 10n ** 16n, baseFeeWei: 10n ** 12n }));
    assert.equal(n1.decision, "REJECT_NEGATIVE_EV");
    assert.deepEqual(n1.reasons, ["NO_SURPLUS_BEFORE_TIP"]);
    assert.equal(CAL.calibrate(calIn({ grossProfitWei: 10n ** 17n, baseFeeWei: 10n ** 12n })).decision, "REJECT_NEGATIVE_EV", "surplus exactly zero");
    assert.equal(CAL.calibrate(calIn({ grossProfitWei: 0n })).decision, "REJECT_NEGATIVE_EV");
    const stale = CAL.calibrate(calIn({ decisionLatencyMs: 1_000, blockTimeMs: 1_000 }));
    assert.equal(stale.decision, "REJECT_NEGATIVE_EV");
    assert.deepEqual(stale.reasons, ["STALE_LATENCY_MISS"]);
    const heavy = CAL.calibrate(calIn({ competitorCount: 10, revertGasFractionBp: 10_000n, baseFeeWei: GW }));
    assert.equal(heavy.decision, "REJECT_NEGATIVE_EV");
    assert.deepEqual(heavy.reasons, ["NON_POSITIVE_EXPECTED_VALUE"]);
    assert.equal(CAL.calibrate(calIn({ competitorCount: 10, revertGasFractionBp: 10_000n })).decision, "REJECT_NEGATIVE_EV", "EV exactly zero is still not a BID");
    assert.ok(heavy.best.expectedValueWei <= 0n && heavy.best.expectedValueUsdMicros <= 0n, "the best achievable EV is non-positive (bidding the whole surplus nets exactly 0)");
    assert.equal(heavy.maxPriorityFeePerGasWei, null);
    assert.equal(heavy.bid, false);
  });
});

// ---------------------------------------------------------------------------------------------------- 10. gas-war spiral

describe("gas-war spiral backoff", () => {
  const topTips = (series) => ({ feeHistory: mkFH({ blocks: series.length, tips: (i) => [100n, 200n, 300n, 400n, series[i]] }) });
  const calm = Array.from({ length: 10 }, () => GW);

  test("a surge above the profitable threshold backs off", () => {
    const r = CAL.calibrate(calIn({ ...topTips([...calm.slice(0, 9), 3n * GW]), maxGasGwei: "2" }));
    assert.equal(r.decision, "BACKOFF_GAS_WAR");
    assert.deepEqual(r.reasons, ["TIP_SURGE_ABOVE_EV_THRESHOLD"]);
    assert.equal(r.gasWar.detected, true);
    assert.equal(r.gasWar.cooldownBlocks, 5);
    assert.equal(r.bid, false);
    assert.equal(r.maxPriorityFeePerGasWei, null);
  });
  test("a strictly rising run above the threshold backs off even without a 1.5x jump", () => {
    const r = CAL.calibrate(calIn({ ...topTips([GW, GW, GW, GW, GW, GW, 1_100_000_000n, 1_200_000_000n, 1_300_000_000n, 1_400_000_000n]), maxGasGwei: "1" }));
    assert.equal(r.decision, "BACKOFF_GAS_WAR");
    assert.deepEqual(r.reasons, ["TIP_ESCALATION_ABOVE_EV_THRESHOLD"]);
  });
  test("high but steady fees, or a surge that stays under the threshold, are NOT a war", () => {
    assert.notEqual(CAL.calibrate(calIn({ ...topTips(Array.from({ length: 10 }, () => 5n * GW)), maxGasGwei: "2" })).decision, "BACKOFF_GAS_WAR");
    const under = CAL.calibrate(calIn({ ...topTips([...calm.slice(0, 9), 3n * GW]), maxGasGwei: "1000" }));
    assert.equal(under.decision, "BID");
    assert.equal(under.gasWar.detected, false);
  });
  test("consecutive reverts and a high revert rate back off; small samples and old reverts do not", () => {
    const rv = (recentReverts, war) => CAL.calibrate(calIn({ recentReverts, ...(war ? { war } : {}) }));
    assert.deepEqual(rv([false, false, true, true, true]).reasons, ["CONSECUTIVE_REVERTS"]);
    assert.deepEqual(rv([true, false, true, false, true, true, false, true]).reasons, ["HIGH_REVERT_RATE"]);
    assert.equal(rv([true, false, true]).decision, "BID", "3 outcomes: below the sample floor, streak 1");
    assert.equal(rv([true, true, true, false, false, false, false]).decision, "BID", "the streak is trailing (a later win clears it) and 3/7 reverts is under the rate");
    assert.deepEqual(rv([true, true, true, false]).reasons, ["HIGH_REVERT_RATE"], "3 of 4 reverted: the rate trips even though the streak is cleared");
    assert.equal(rv([false, true, true]).decision, "BID");
    assert.equal(rv([false, true, true], { revertStreak: 2 }).decision, "BACKOFF_GAS_WAR", "thresholds are tunable");
    assert.throws(() => rv([], { bogus: 1 }), CAL.PgaInputError);
    const d = CAL.detectGasWar({ topTips: [1n], tipThresholdWei: 0n, recentReverts: [true, true, true] });
    assert.equal(d.revertStreak, 3);
    assert.equal(d.revertRateBps, 10_000n);
  });
  test("war detection runs before EV: a profitable-looking bid is still withheld during a war", () => {
    const r = CAL.calibrate(calIn({ ...topTips([...calm.slice(0, 9), 3n * GW]), maxGasGwei: "2", competitorCount: 0 }));
    assert.equal(r.decision, "BACKOFF_GAS_WAR");
  });
});

// ---------------------------------------------------------------------------------------------------- 11. runner

describe("runner: args, env, atomic IO", () => {
  test("parseArgs", () => {
    assert.equal(RUN.parseArgs([]).mode, "once");
    assert.equal(RUN.parseArgs(["--sample"]).mode, "sample");
    assert.deepEqual([RUN.parseArgs(["--poll-ms", "1000"]).mode, RUN.parseArgs(["--poll-ms", "1000"]).pollMs], ["poll", 1000]);
    assert.equal(RUN.parseArgs(["--help"]).help, true);
    for (const a of [["--once", "--sample"], ["--poll-ms", "10"], ["--poll-ms"], ["--poll-ms", "1.5"], ["--bogus"], ["--out-dir"], ["--poll-ms", "5000", "--once"]]) assert.throws(() => RUN.parseArgs(a), RUN.UsageError, a.join(" "));
  });
  test("env files accept PGA_* keys only and never echo a refused value", () => {
    assert.deepEqual(RUN.parseEnvText("# c\nPGA_LIVE_ARMED=0\n\nPGA_TIERS_USD=\"1,5\"\nPGA_X='y'\r\n"), { PGA_LIVE_ARMED: "0", PGA_TIERS_USD: "1,5", PGA_X: "y" });
    const err = (() => { try { RUN.parseEnvText("APEX_DEPLOYER_KEY=0xDEADBEEFSECRET"); } catch (e) { return e; } })();
    assert.ok(err instanceof RUN.ConfigError);
    assert.ok(!err.message.includes("DEADBEEFSECRET"));
    assert.throws(() => RUN.parseEnvText("NOEQUALS"), RUN.ConfigError);
  });
  test("loadConfig defaults and validation", () => {
    const c = RUN.loadConfig({});
    assert.deepEqual(c.chains.map((x) => x.chainId), [...RUN.DEFAULT_CHAINS]);
    // Wave 58: Ethereum L1, Base and Arbitrum are supported live RPC chains alongside the pure-PGA five
    assert.deepEqual([...RUN.DEFAULT_CHAINS], [999, 43114, 196, 14, 9745, 1, 8453, 42161]);
    assert.deepEqual(c.tiersUsdMicros, [1_000_000n, 5_000_000n, 25_000_000n, 100_000_000n, 500_000_000n]);
    assert.deepEqual(c.percentiles, PCT);
    assert.equal(RUN.loadConfig({ PGA_NATIVE_USD_MICROS_999: "25000000" }).chains[0].nativePriceUsdMicros, 25_000_000n);
    assert.equal(RUN.loadConfig({ PGA_CHAINS: "1,8453,42161" }).chains.length, 3);
    for (const env of [{ PGA_CHAINS: "2" }, { PGA_CHAINS: "999,999" }, { PGA_TIERS_USD: "1.0000001" }, { PGA_TIERS_USD: "x" }, { PGA_COMPETITORS_999: "65" }, { PGA_MAX_GAS_GWEI_999: "abc" }, { PGA_NATIVE_USD_MICROS_999: "abc" }, { PGA_POLL_MS: "5" }]) {
      assert.throws(() => RUN.loadConfig(env), RUN.ConfigError, JSON.stringify(env));
    }
  });
  test("writeAtomic replaces the file, leaves no temp file, and a failed rename keeps the old content", () => {
    const dir = tmp("atomic");
    const f = path.join(dir, "fee_advisory.json");
    RUN.writeAtomic(f, "one");
    RUN.writeAtomic(f, "two");
    assert.equal(fs.readFileSync(f, "utf8"), "two");
    assert.deepEqual(fs.readdirSync(dir), ["fee_advisory.json"]);
    const failing = { ...fs, renameSync() { throw Object.assign(new Error("disk"), { code: "EIO" }); } };
    assert.throws(() => RUN.writeAtomic(f, "three", failing), /disk/);
    assert.equal(fs.readFileSync(f, "utf8"), "two");
    assert.deepEqual(fs.readdirSync(dir), ["fee_advisory.json"], "the temp file is cleaned up");
  });
  test("events.jsonl rotates and keeps at most `keep` rotated files", () => {
    const dir = tmp("events");
    const f = path.join(dir, "events.jsonl");
    for (let i = 0; i < 12; i++) RUN.appendEvent(f, { type: "TICK", i, pad: "x".repeat(60) }, { maxBytes: 300, keep: 2 });
    const names = fs.readdirSync(dir).sort();
    assert.deepEqual(names, ["events.jsonl", "events.jsonl.1", "events.jsonl.2"]);
    const all = names.flatMap((n) => fs.readFileSync(path.join(dir, n), "utf8").trim().split("\n").map((l) => JSON.parse(l).i));
    assert.equal(Math.max(...all), 11);
    assert.ok(fs.statSync(f).size <= 300);
    assert.ok(all.length < 12, "the oldest events were dropped");
    RUN.appendEvent(f, { error: `boom ${SECRET_URL}` });
    assert.ok(!fs.readFileSync(f, "utf8").includes("TOPSECRETKEY123456"), "even a raw URL in an event is redacted on the way out");
  });
  test("advisory seal: verifies, and any tampering breaks it", () => {
    const adv = RUN.buildAdvisory({ mode: "live", nowMs: NOW, ttlMs: 5000, chains: [{ chainId: 999, status: "NO_ADVICE", error: "X" }] });
    assert.equal(RUN.verifyAdvisory(adv), true);
    assert.equal(RUN.verifyAdvisory({ ...adv, armed: true }), false);
    assert.equal(RUN.verifyAdvisory({ ...adv, sha256: "00".repeat(32) }), false);
    assert.equal(RUN.verifyAdvisory({ ...adv, sha256: "zz" }), false);
    assert.equal(RUN.verifyAdvisory(null), false);
    assert.equal(adv.armed, false);
    assert.equal(adv.liveOrderCapable, false);
    assert.equal(adv.validUntilMs, NOW + 5000);
    assert.deepEqual(adv.readOnlyMethods, [...MON.READ_ONLY_METHODS]);
  });
});

describe("runner: --sample end to end", () => {
  const run = async (dir, env = {}) => {
    const out = [];
    const err = [];
    const code = await RUN.main(["--sample", "--out-dir", dir], { PGA_HALT_FILES: path.join(dir, "NO_HALT"), ...env }, { stdout: (s) => out.push(s), stderr: (s) => err.push(s) });
    return { code, out, err };
  };
  test("exits 0, seals a verifiable deterministic advisory covering all eight chains and all four decision kinds", async () => {
    const d1 = tmp("s1");
    const d2 = tmp("s2");
    const a = await run(d1);
    assert.equal(a.code, 0, a.err.join("\n"));
    assert.match(a.out[0], /8\/8 chains advised/);
    const adv = JSON.parse(fs.readFileSync(path.join(d1, "fee_advisory.sample.json"), "utf8"));
    assert.equal(RUN.verifyAdvisory(adv), true);
    assert.equal(adv.mode, "sample");
    assert.equal(adv.halted, false);
    assert.deepEqual(Object.keys(adv.chains).sort(), ["1", "14", "196", "42161", "43114", "8453", "9745", "999"]);
    const kinds = new Set(Object.values(adv.chains).flatMap((c) => c.tiers.map((t) => t.decision)));
    assert.deepEqual([...kinds].sort(), ["BACKOFF_GAS_WAR", "BID", "REJECT_GAS_CAP", "REJECT_NEGATIVE_EV"]);
    const hl = adv.chains["999"];
    assert.equal(hl.rpcRanking[0].id, "999-0", "the 12ms endpoint wins the race");
    assert.equal(hl.rpcRanking.at(-1).id, "999-2", "the endpoint two blocks behind ranks last");
    assert.ok(hl.rpcRanking.at(-1).staleCount >= 1);
    for (const t of hl.tiers.filter((x) => x.decision === "BID")) {
      assert.ok(BigInt(t.maxFeePerGasWei) >= BigInt(t.maxPriorityFeePerGasWei));
      assert.match(t.maxPriorityFeePerGasWei, /^[0-9]+$/, "wei fields are decimal strings");
    }
    for (const f of fs.readdirSync(d1)) assert.ok(!f.endsWith(".tmp"));
    assert.ok(!fs.readFileSync(path.join(d1, "fee_advisory.sample.json"), "utf8").includes("redact-me"), "fixture URL tokens never reach the advisory");
    assert.ok(!fs.readFileSync(path.join(d1, "events.sample.jsonl"), "utf8").includes("redact-me"));
    const b = await run(d2);
    assert.equal(b.code, 0);
    assert.equal(fs.readFileSync(path.join(d2, "fee_advisory.sample.json"), "utf8"), fs.readFileSync(path.join(d1, "fee_advisory.sample.json"), "utf8"), "sample output is byte-for-byte deterministic");
    assert.equal(fs.existsSync(path.join(d1, "fee_advisory.json")), false, "a sample never writes the live advisory file");
  });
  test("the CLI process itself exits 0 for --sample, 0 for --help, 2 for bad args and for an armed switch", () => {
    const d = tmp("cli");
    const node = process.execPath;
    const script = path.join(PKG, "pga_runner.mjs");
    const base = { ...process.env, PGA_HALT_FILES: path.join(d, "NO_HALT") };
    delete base.PGA_LIVE_ARMED;
    const r = spawnSync(node, [script, "--sample", "--out-dir", d], { env: base, encoding: "utf8" });
    assert.equal(r.status, 0, r.stderr);
    assert.match(r.stdout, /8\/8 chains advised/);
    assert.equal(spawnSync(node, [script, "--help"], { env: base, encoding: "utf8" }).status, 0);
    assert.equal(spawnSync(node, [script, "--nope"], { env: base, encoding: "utf8" }).status, 2);
    const armed = spawnSync(node, [script, "--sample", "--out-dir", path.join(d, "armed")], { env: { ...base, PGA_LIVE_ARMED: "1" }, encoding: "utf8" });
    assert.equal(armed.status, 2);
    assert.match(armed.stderr, /PGA_LIVE_ARMED must be 0/);
    assert.equal(fs.existsSync(path.join(d, "armed")), false, "refused before anything was written");
  });
});

describe("runner: live path with fake RPCs", () => {
  const URL_A = "https://rpc-a.example.invalid/v2/ALCHEMYSECRET111";
  const URL_B = "https://rpc-b.example.invalid/KEY_SECRET_222";
  const baseEnv = (dir, over = {}) => ({
    PGA_LIVE_ARMED: "0", PGA_CHAINS: "999", PGA_RPC_URLS_999: `${URL_A},${URL_B}`, PGA_NATIVE_USD_MICROS_999: "25000000", PGA_COMPETITORS_999: "2",
    PGA_REVERT_GAS_FRACTION_BP_999: "1000", PGA_MAX_GAS_GWEI_999: "5000", PGA_TIERS_USD: "1,25,500", PGA_HALT_FILES: path.join(dir, "NO_HALT"), ...over,
  });
  const goodFH = (req) => mkFH({ blocks: Number(BigInt(req.params[0])), tips: () => [10_000_000n, 20_000_000n, 50_000_000n, 100_000_000n, 200_000_000n], base: GW / 10n });
  const router = (spec) => fakeFetch((req, url) => {
    const s = spec[url];
    if (!s) return { error: { code: -1, message: `unknown ${url}` } };
    if (req.method === "eth_chainId") return { result: hx(s.chainId ?? 999) };
    if (req.method === "eth_getBlockByNumber") return { result: { number: hx(s.head ?? 7000n), timestamp: hx(1_700_000_000), baseFeePerGas: hx(GW / 10n) } };
    if (req.method === "eth_feeHistory") return { result: s.fh ? s.fh(req) : goodFH(req) };
    return { error: { code: -32601, message: "no" } };
  });
  const clockFor = (url) => fixedClock(url === URL_A ? 5_000 : 9_000); // A is always the faster endpoint
  const runLive = async (dir, env, f, extra = {}) => {
    const out = [];
    const err = [];
    const code = await RUN.main(["--once", "--out-dir", dir], env, { fetch: f, now: () => NOW, clockFor, stdout: (s) => out.push(s), stderr: (s) => err.push(s), ...extra });
    return { code, out, err, adv: fs.existsSync(path.join(dir, "fee_advisory.json")) ? JSON.parse(fs.readFileSync(path.join(dir, "fee_advisory.json"), "utf8")) : null };
  };
  const everythingWritten = (dir) => fs.readdirSync(dir).map((f) => fs.readFileSync(path.join(dir, f), "utf8")).join("\n");

  test("advises from the best RPC, never leaks URL keys, and only sends allowlisted methods", async () => {
    const dir = tmp("live1");
    const f = router({ [URL_A]: {}, [URL_B]: {} });
    const r = await runLive(dir, baseEnv(dir), f);
    assert.equal(r.code, 0, r.err.join("\n"));
    assert.equal(r.adv.mode, "live");
    assert.equal(RUN.verifyAdvisory(r.adv), true);
    const c = r.adv.chains["999"];
    assert.equal(c.status, "OK");
    assert.deepEqual(c.tiers.map((t) => t.decision).slice(0, 2).length, 2);
    assert.ok(c.tiers.some((t) => t.decision === "BID"));
    const used = new Set(f.calls.map((x) => x.req.method));
    for (const m of used) assert.ok(MON.READ_ONLY_METHODS.includes(m), m);
    assert.ok(used.has("eth_chainId") && used.has("eth_getBlockByNumber") && used.has("eth_feeHistory"));
    const all = everythingWritten(dir);
    for (const s of ["ALCHEMYSECRET111", "KEY_SECRET_222"]) assert.ok(!all.includes(s), `${s} must not reach any output file`);
    assert.ok(!r.out.join().includes("ALCHEMYSECRET111"));
  });
  test("a corrupt feeHistory on the best endpoint falls through to the next; all corrupt => NO_ADVICE and exit 1", async () => {
    const dir = tmp("live2");
    const corrupt = (req) => { const x = goodFH(req); x.reward[2] = ["0x1"]; return x; };
    const r = await runLive(dir, baseEnv(dir), router({ [URL_A]: { fh: corrupt }, [URL_B]: {} }));
    assert.equal(r.code, 0);
    const c = r.adv.chains["999"];
    assert.equal(c.status, "OK");
    assert.equal(c.bestRpc.id, "999-1");
    assert.deepEqual(c.skippedEndpoints, [{ id: "999-0", reason: "FEE_HISTORY_CORRUPT" }]);
    const dir2 = tmp("live2b");
    const r2 = await runLive(dir2, baseEnv(dir2), router({ [URL_A]: { fh: corrupt }, [URL_B]: { fh: corrupt } }));
    assert.equal(r2.code, 1);
    assert.equal(r2.adv.chains["999"].status, "NO_ADVICE");
    assert.equal(r2.adv.chains["999"].error, "NO_VALID_FEE_HISTORY");
    assert.equal(r2.adv.chains["999"].tiers, undefined, "no fee is ever guessed");
  });
  test("a wrong-chain endpoint is excluded; a lagging endpoint's data is skipped", async () => {
    const dir = tmp("live3");
    const r = await runLive(dir, baseEnv(dir), router({ [URL_A]: { chainId: 1 }, [URL_B]: {} }));
    const c = r.adv.chains["999"];
    assert.deepEqual(c.rejectedEndpoints.map((x) => x.reason), ["WRONG_CHAIN_ID"]);
    assert.equal(c.bestRpc.id, "999-1");
    assert.equal(c.rpcRanking.length, 1);
    const dirB = tmp("live3b");
    const lagFH = router({ [URL_A]: { head: 7000n, fh: () => { throw new Error("feeHistory unavailable"); } }, [URL_B]: { head: 6990n } });
    const lag = await runLive(dirB, baseEnv(dirB), lagFH);
    assert.deepEqual(lag.adv.chains["999"].skippedEndpoints, [{ id: "999-0", reason: "NO_ANSWER_THIS_ROUND" }, { id: "999-1", reason: "LAGGING_HEAD" }]);
    assert.equal(lag.adv.chains["999"].status, "NO_ADVICE", "data from an endpoint 10 blocks behind is never used");
  });
  test("missing native price or unusable endpoints fail closed to NO_ADVICE", async () => {
    const dir = tmp("live4");
    const env = baseEnv(dir);
    delete env.PGA_NATIVE_USD_MICROS_999;
    const r = await runLive(dir, env, router({ [URL_A]: {}, [URL_B]: {} }));
    assert.equal(r.adv.chains["999"].error, "NATIVE_PRICE_MISSING");
    assert.equal(r.code, 1);
    const dir2 = tmp("live4b");
    const r2 = await runLive(dir2, baseEnv(dir2, { PGA_RPC_URLS_999: "" }), router({}));
    assert.equal(r2.adv.chains["999"].error, "NO_RPC_ENDPOINTS");
    const dir3 = tmp("live4c");
    const r3 = await runLive(dir3, baseEnv(dir3), fakeFetch(() => { throw new Error(`down ${URL_A}`); }));
    assert.equal(r3.adv.chains["999"].error, "NO_RPC_ENDPOINTS");
    assert.ok(!everythingWritten(dir3).includes("ALCHEMYSECRET111"));
  });
  test("keeper revert feedback drives BACKOFF_GAS_WAR; a corrupt outcomes file fails closed", async () => {
    const dir = tmp("live5");
    fs.writeFileSync(path.join(dir, "outcomes.json"), JSON.stringify({ chains: { 999: { recentReverts: [false, true, true, true] } } }));
    const r = await runLive(dir, baseEnv(dir), router({ [URL_A]: {}, [URL_B]: {} }));
    assert.deepEqual([...new Set(r.adv.chains["999"].tiers.map((t) => t.decision))], ["BACKOFF_GAS_WAR"]);
    assert.equal(r.adv.chains["999"].gasWarAnyTier, true);
    fs.writeFileSync(path.join(dir, "outcomes.json"), "{not json");
    const r2 = await runLive(dir, baseEnv(dir), router({ [URL_A]: {}, [URL_B]: {} }));
    assert.equal(r2.adv.chains["999"].error, "OUTCOMES_CORRUPT");
    fs.writeFileSync(path.join(dir, "outcomes.json"), JSON.stringify({ chains: { 999: { recentReverts: ["yes"] } } }));
    assert.equal(RUN.loadOutcomes(path.join(dir, "outcomes.json")).ok, false);
  });
  test("a HALT file stops all RPC, publishes a halted advisory and exits 3", async () => {
    const dir = tmp("live6");
    const halt = path.join(dir, "HALT");
    fs.writeFileSync(halt, "stop");
    const f = router({ [URL_A]: {}, [URL_B]: {} });
    const r = await runLive(dir, baseEnv(dir, { PGA_HALT_FILES: halt }), f);
    assert.equal(r.code, 3);
    assert.equal(f.calls.length, 0, "zero requests while halted");
    assert.equal(r.adv.halted, true);
    assert.equal(r.adv.haltFile, "HALT");
    assert.deepEqual(r.adv.chains, {});
    assert.equal(RUN.verifyAdvisory(r.adv), true);
  });
  test("PGA_LIVE_ARMED=1 (env or env file) is refused before any request or file", async () => {
    const dir = tmp("live7");
    const f = router({ [URL_A]: {}, [URL_B]: {} });
    const r = await runLive(dir, baseEnv(dir, { PGA_LIVE_ARMED: "1" }), f);
    assert.equal(r.code, 2);
    assert.equal(f.calls.length, 0);
    assert.deepEqual(fs.readdirSync(dir), []);
    const envFile = path.join(dir, "bad.env");
    fs.writeFileSync(envFile, "PGA_LIVE_ARMED=1\n");
    const out = [];
    const code = await RUN.main(["--once", "--out-dir", path.join(dir, "o"), "--env-file", envFile], { PGA_HALT_FILES: path.join(dir, "NO_HALT") }, { fetch: f, stdout: (s) => out.push(s), stderr: (s) => out.push(s) });
    assert.equal(code, 2);
    assert.equal(f.calls.length, 0);
    assert.equal(fs.existsSync(path.join(dir, "o")), false);
  });
  test("--poll-ms repeats the cycle and appends one TICK event per cycle", async () => {
    const dir = tmp("live8");
    const f = router({ [URL_A]: {}, [URL_B]: {} });
    const code = await RUN.main(["--poll-ms", "250", "--out-dir", dir], baseEnv(dir), { fetch: f, now: () => NOW, stdout: () => {}, stderr: () => {}, maxCycles: 2 });
    assert.equal(code, 0);
    const ticks = fs.readFileSync(path.join(dir, "events.jsonl"), "utf8").trim().split("\n").map((l) => JSON.parse(l)).filter((e) => e.type === "TICK");
    assert.equal(ticks.length, 2);
    assert.equal(RUN.verifyAdvisory(JSON.parse(fs.readFileSync(path.join(dir, "fee_advisory.json"), "utf8"))), true);
  });
});

// ---------------------------------------------------------------------------------------------------- 12. mutation-checked guards
// Each guard is switched off in a patched COPY of the module; the same scenario must then behave unsafely.
// If a guard is ever deleted or weakened these tests prove the suite above would notice.

describe("mutation-checked guards (each guard is load-bearing)", () => {
  test("M1 read-only allowlist", async () => {
    const m = await loadMutant("rpc_race_monitor.mjs", "!ALLOWED.has(method)", "false");
    const f = fakeFetch(() => ({ result: "0x1" }));
    const c = m.MON.createRpcClient({ url: "https://x.example.invalid/KEY123456", id: "x", fetchImpl: f, clock: fixedClock(1), env: {} });
    await c.call("eth_sendRawTransaction", ["0xdeadbeef"]);
    assert.equal(f.calls.length, 1, "mutant: a send method reaches the network");
    const g = fakeFetch(() => ({ result: "0x1" }));
    await assert.rejects(() => mkClient("x", g).call("eth_sendRawTransaction", ["0xdeadbeef"]), MON.RpcMethodForbiddenError);
    assert.equal(g.calls.length, 0, "original: never reaches the network");
  });
  test("M2 redactUrl", async () => {
    const m = await loadMutant("rpc_race_monitor.mjs", "return s.replace(URL_TOKEN, redactUrlToken);", "return s;");
    assert.ok(m.MON.redactUrl(SECRET_URL).includes("TOPSECRETKEY123456"), "mutant leaks");
    assert.ok(!MON.redactUrl(SECRET_URL).includes("TOPSECRETKEY123456"));
  });
  test("M3 second-layer scheme-less scrub", async () => {
    const m = await loadMutant("rpc_race_monitor.mjs", 'for (const s of uniq) out = out.split(s).join("***");', "");
    const mk = (mod) => mod.createRpcClient({ url: SECRET_URL, id: "x", fetchImpl: async () => { throw new Error("hang up on /v2/TOPSECRETKEY123456"); }, clock: fixedClock(1), env: {} });
    assert.ok((await mk(m.MON).call("eth_chainId").catch((e) => e)).message.includes("TOPSECRETKEY123456"), "mutant leaks a bare token");
    assert.ok(!(await mk(MON).call("eth_chainId").catch((e) => e)).message.includes("TOPSECRETKEY123456"));
  });
  test("M4 PGA_LIVE_ARMED=0 enforcement", async () => {
    const m = await loadMutant("rpc_race_monitor.mjs", 'if (v === undefined || v === "0") return true;', "return true;");
    assert.equal(m.MON.assertDisarmed({ PGA_LIVE_ARMED: "1" }), true, "mutant accepts armed");
    assert.throws(() => MON.assertDisarmed({ PGA_LIVE_ARMED: "1" }), MON.ArmedRefusedError);
  });
  test("M5 HALT file check", async () => {
    const dir = tmp("m5");
    const halt = path.join(dir, "HALT");
    fs.writeFileSync(halt, "x");
    const m = await loadMutant("rpc_race_monitor.mjs", "if (hit !== null) throw new HaltError(", "if (false) throw new HaltError(");
    const f = fakeFetch(chainHandler(999));
    const c = m.MON.createRpcClient({ url: "https://x.example.invalid/K123456789", id: "a", fetchImpl: f, clock: fixedClock(1), env: {} });
    const mon = new m.MON.RaceMonitor({ endpoints: [{ id: "a", redacted: c.redacted }] });
    await m.MON.pollRound({ clients: [c], monitor: mon, percentiles: PCT, haltFiles: [halt], clock: { nowUs: () => 1 } });
    assert.ok(f.calls.length > 0, "mutant keeps polling while HALTed");
  });
  test("M6 HyperEVM 2.5M small-block ceiling", async () => {
    const m = await loadMutant("pga_calibrator.mjs", "export const HYPEREVM_MAX_TX_GAS = 2_500_000n;", "export const HYPEREVM_MAX_TX_GAS = 900_000_000n;");
    const i = calIn({ chainId: 999, grossProfitWei: 10n ** 20n, estGas: 2_600_000n });
    assert.notEqual(m.CAL.calibrate(i).decision, "REJECT_GAS_CAP", "mutant lets an oversized HyperEVM tx through");
    assert.equal(CAL.calibrate(i).decision, "REJECT_GAS_CAP");
  });
  test("M7 maxGasGwei cap", async () => {
    const m = await loadMutant("pga_calibrator.mjs", "minBig(shareCapTipWei, gasCapTipWei, profitCapTipWei)", "minBig(shareCapTipWei, profitCapTipWei)");
    const i = calIn({ competitorCount: 5, baseFeeWei: GW, maxGasGwei: "1000" });
    assert.ok(m.CAL.calibrate(i).effectiveGasPriceWei > 1_000n * GW, "mutant blows through the gas cap");
    assert.ok(CAL.calibrate(i).effectiveGasPriceWei <= 1_000n * GW);
  });
  test("M8 maxBidShare cap", async () => {
    const m = await loadMutant("pga_calibrator.mjs", "minBig(shareCapTipWei, gasCapTipWei, profitCapTipWei)", "minBig(gasCapTipWei, profitCapTipWei)");
    const i = calIn({ competitorCount: 5, maxBidShareBp: 1_000n });
    const r = m.CAL.calibrate(i);
    assert.ok(r.best.tipCostWei * 10_000n > r.inputs.surplusBeforeTipWei * 1_000n, "mutant exceeds the share cap");
    const ok = CAL.calibrate(i);
    assert.ok(ok.best.tipCostWei * 10_000n <= ok.inputs.surplusBeforeTipWei * 1_000n);
  });
  test("M9 negative-EV gate", async () => {
    const m = await loadMutant("pga_calibrator.mjs", "if (best.evNum <= 0n || best.pNum <= 0n) {", "if (false) {");
    const i = calIn({ competitorCount: 10, revertGasFractionBp: 10_000n });
    assert.equal(m.CAL.calibrate(i).decision, "BID", "mutant bids into negative EV");
    assert.equal(CAL.calibrate(i).decision, "REJECT_NEGATIVE_EV");
  });
  test("M10 revert-burn term in EV", async () => {
    const m = await loadMutant("pga_calibrator.mjs", "- (pDen - pNum) * revertNum,", "- 0n * revertNum,");
    const i = calIn({ competitorCount: 10, revertGasFractionBp: 10_000n });
    assert.notEqual(m.CAL.calibrate(i).decision, "REJECT_NEGATIVE_EV", "mutant ignores revert gas");
    assert.equal(CAL.calibrate(i).decision, "REJECT_NEGATIVE_EV");
  });
  test("M11 gas-war backoff", async () => {
    const m = await loadMutant("pga_calibrator.mjs", "if (war.detected) return base(", "if (false) return base(");
    const i = calIn({ feeHistory: mkFH({ blocks: 10, tips: (k) => [100n, 200n, 300n, 400n, k < 9 ? GW : 3n * GW] }), maxGasGwei: "2" });
    assert.notEqual(m.CAL.calibrate(i).decision, "BACKOFF_GAS_WAR", "mutant chases the war");
    assert.equal(CAL.calibrate(i).decision, "BACKOFF_GAS_WAR");
  });
  test("M12 stale telemetry guard", async () => {
    const m = await loadMutant("pga_calibrator.mjs", "if (nowMs - observedMs > maxAgeMs)", "if (false)");
    const i = calIn({ observedMs: NOW - 60_000 });
    assert.doesNotThrow(() => m.CAL.calibrate(i), "mutant accepts a minute-old feeHistory");
    assert.throws(() => CAL.calibrate(i), CAL.PgaInputError);
  });
  test("M13 feeHistory monotonicity check", async () => {
    const m = await loadMutant("pga_calibrator.mjs", "if (vals[j] < vals[j - 1]) throw", "if (false) throw");
    const raw = mkFH();
    raw.reward[2] = ["0x1f4", "0xc8", "0x12c", "0x190", "0x1f4"];
    assert.doesNotThrow(() => m.CAL.parseFeeHistory(raw, { percentiles: PCT }), "mutant accepts a corrupt reward row");
    assert.throws(() => CAL.parseFeeHistory(raw, { percentiles: PCT }), CAL.PgaInputError);
  });
  test("M14 forbidden credential keys", async () => {
    const m = await loadMutant("pga_calibrator.mjs", "if (FORBIDDEN_KEY_RE.test(k))", "if (false)");
    assert.doesNotThrow(() => m.CAL.calibrate(calIn({ privateKey: "0xabc" })), "mutant swallows a credential-like key");
    assert.throws(() => CAL.calibrate(calIn({ privateKey: "0xabc" })), CAL.PgaInputError);
  });
  test("M15 PGA_-only env file keys", async () => {
    const m = await loadMutant("pga_runner.mjs", "!/^PGA_[A-Z0-9_]+$/.test(key)", "false");
    assert.equal(m.RUN.parseEnvText("APEX_DEPLOYER_KEY=0xabc").APEX_DEPLOYER_KEY, "0xabc", "mutant loads a stray secret into the env");
    assert.throws(() => RUN.parseEnvText("APEX_DEPLOYER_KEY=0xabc"), RUN.ConfigError);
  });
  test("M16 advisory seal", async () => {
    const m = await loadMutant("pga_runner.mjs", "return got.length === want.length && crypto.timingSafeEqual(got, want);", "return true;");
    const adv = RUN.buildAdvisory({ mode: "live", nowMs: NOW, ttlMs: 5000, chains: [] });
    assert.equal(m.RUN.verifyAdvisory({ ...adv, armed: true }), true, "mutant accepts a tampered advisory");
    assert.equal(RUN.verifyAdvisory({ ...adv, armed: true }), false);
  });
});

describe("PR #8: WS newHeads racing + fleetFastRead / readFeeAdvisory contract", () => {
  function makeMockWsFactory() {
    const instances = [];
    class FakeWs {
      constructor(url) {
        this.url = url;
        this.sent = [];
        this.closed = false;
        this.listeners = new Map();
        instances.push(this);
        queueMicrotask(() => {
          if (!this.closed) this.emit("open", {});
        });
      }
      addEventListener(type, fn) {
        if (!this.listeners.has(type)) this.listeners.set(type, []);
        this.listeners.get(type).push(fn);
      }
      send(data) {
        this.sent.push(JSON.parse(data));
      }
      emit(type, ev) {
        for (const fn of this.listeners.get(type) ?? []) fn(ev);
      }
      pushHead(blockNumber, timestampS = 1_795_737_600n, baseFeeWei = 100_000_000n) {
        this.emit("message", {
          data: JSON.stringify({
            jsonrpc: "2.0",
            method: "eth_subscription",
            params: {
              subscription: "0xsub1",
              result: {
                number: `0x${blockNumber.toString(16)}`,
                timestamp: `0x${timestampS.toString(16)}`,
                baseFeePerGas: `0x${baseFeeWei.toString(16)}`,
              },
            },
          }),
        });
      }
      close() {
        this.closed = true;
      }
    }
    return { FakeWs, instances };
  }

  test("validateWsRpcUrl accepts wss:// and loopback ws://, rejects remote ws:// and embedded creds", () => {
    assert.equal(MON.validateWsRpcUrl("wss://rpc-a.example.invalid/v2/SECRET_WS_KEY").redacted, "wss://rpc-a.example.invalid/***");
    assert.equal(MON.validateWsRpcUrl("ws://127.0.0.1:8546").isLoopback, true);
    assert.throws(() => MON.validateWsRpcUrl("ws://remote.example.invalid/ws"), MON.RpcError);
    assert.throws(() => MON.validateWsRpcUrl("wss://user:pass@rpc.example.invalid/ws"), MON.RpcError);
    assert.throws(() => MON.validateWsRpcUrl("https://rpc.example.invalid"), MON.RpcError);
  });

  test("createWsNewHeadsRacer races WS newHeads, tracks winner, redacts keys, and enforces PGA_LIVE_ARMED=0", async () => {
    assert.throws(
      () => MON.createWsNewHeadsRacer({ endpoints: ["wss://a.example.invalid/KEY1"], WebSocketImpl: makeMockWsFactory().FakeWs, env: { PGA_LIVE_ARMED: "1" } }),
      MON.ArmedRefusedError,
    );

    const { FakeWs, instances } = makeMockWsFactory();
    const monitor = new MON.RaceMonitor({ endpoints: [{ id: "ws-a", redacted: "wss://a.example.invalid/***" }, { id: "ws-b", redacted: "wss://b.example.invalid/***" }] });
    let nowUs = 1_000_000;
    const heads = [];
    const racer = MON.createWsNewHeadsRacer({
      endpoints: [
        { id: "ws-a", url: "wss://a.example.invalid/v2/SECRET_TOKEN_ALPHA" },
        { id: "ws-b", url: "wss://b.example.invalid/v2/SECRET_TOKEN_BETA" },
      ],
      monitor,
      clock: { nowUs: () => (nowUs += 500) },
      WebSocketImpl: FakeWs,
      env: { PGA_LIVE_ARMED: "0" },
      onHead: (h) => heads.push(h),
    });
    await new Promise((r) => setTimeout(r, 10));
    assert.equal(instances.length, 2);
    assert.deepEqual(instances[0].sent[0], { jsonrpc: "2.0", id: 1, method: "eth_subscribe", params: ["newHeads"] });
    assert.deepEqual(instances[1].sent[0], { jsonrpc: "2.0", id: 1, method: "eth_subscribe", params: ["newHeads"] });

    // ws-a sees block 9001 first, ws-b sees block 9001 second
    instances[0].pushHead(9001n);
    instances[1].pushHead(9001n);
    // ws-a sees block 9002 first, ws-b sees block 9002 second
    instances[0].pushHead(9002n);
    instances[1].pushHead(9002n);

    const st = racer.stats();
    assert.equal(st.highestBlock, "9002");
    assert.equal(st.totalHeadsReceived, 4);
    assert.equal(st.newHeadEvents, 2);
    assert.equal(st.wsRanking[0].id, "ws-a");
    assert.equal(st.wsRanking[0].wsHeadWins, 2);
    assert.equal(st.wsRanking[0].wsHeadWinRateBps, 10_000);
    assert.ok(!JSON.stringify(st).includes("SECRET_TOKEN_ALPHA"));
    assert.ok(!JSON.stringify(st).includes("SECRET_TOKEN_BETA"));
    racer.close();
    assert.equal(instances[0].closed, true);
    assert.equal(instances[1].closed, true);
  });

  test("pga_runner WS newHeads wakes poll loop early and publishes schema-stamped fleetFastRead verified by readFeeAdvisory", async () => {
    const dir = tmp("ws-pga");
    const URL_A = "https://rpc-a.example.invalid/v2/HTTP_SECRET_111";
    const WS_A = "wss://ws-a.example.invalid/v2/WS_SECRET_222";
    const { FakeWs, instances } = makeMockWsFactory();
    const fetchMock = fakeFetch((req) => {
      if (req.method === "eth_chainId") return { result: hx(999) };
      if (req.method === "eth_getBlockByNumber") return { result: { number: hx(7005n), timestamp: hx(1_700_000_000), baseFeePerGas: hx(GW / 10n) } };
      if (req.method === "eth_feeHistory") return { result: mkFH({ blocks: Number(BigInt(req.params[0])), tips: () => [10_000_000n, 20_000_000n, 50_000_000n, 100_000_000n, 200_000_000n], base: GW / 10n }) };
      return { error: { code: -32601, message: "no" } };
    });

    const t0 = Date.now();
    const runP = RUN.main(
      ["--poll-ms", "15000", "--out-dir", dir],
      {
        PGA_LIVE_ARMED: "0",
        PGA_CHAINS: "999",
        PGA_RPC_URLS_999: URL_A,
        PGA_WS_URLS_999: WS_A,
        PGA_NATIVE_USD_MICROS_999: "25000000",
        PGA_COMPETITORS_999: "2",
        PGA_REVERT_GAS_FRACTION_BP_999: "1000",
        PGA_MAX_GAS_GWEI_999: "5000",
        PGA_TIERS_USD: "1,25,500",
        PGA_HALT_FILES: path.join(dir, "NO_HALT"),
      },
      { fetch: fetchMock, now: () => NOW, clockFor: () => fixedClock(5_000), WebSocketImpl: FakeWs, maxCycles: 2, stdout: () => {}, stderr: () => {} },
    );

    // Wait briefly for cycle 1 + WS connect, then push a newHead to wake cycle 2 well before 15,000 ms!
    await new Promise((r) => setTimeout(r, 35));
    assert.equal(instances.length, 1);
    instances[0].pushHead(7006n);
    const code = await runP;
    const elapsed = Date.now() - t0;
    assert.equal(code, 0);
    assert.ok(elapsed < 4_000, `WS newHeads should wake poll loop early (elapsed=${elapsed}ms)`);
    assert.equal(instances[0].closed, true, "WS socket closed on shutdown");

    const filePath = path.join(dir, "fee_advisory.json");
    const rawText = fs.readFileSync(filePath, "utf8");
    assert.ok(!rawText.includes("WS_SECRET_222"));
    assert.ok(!rawText.includes("HTTP_SECRET_111"));
    const adv = JSON.parse(rawText);
    assert.equal(RUN.verifyAdvisory(adv), true);
    assert.equal(adv.fleetFastRead.contractVersion, RUN.FLEET_ADVISORY_CONTRACT_VERSION);
    assert.equal(adv.fleetFastRead.chains["999"].wsRaceActive, true);
    assert.equal(adv.fleetFastRead.chains["999"].wsHighestBlock, "7006");

    // Fast consumer helper readFeeAdvisory parses exact BigInts and fails closed on expiry/tamper/halt
    const good = RUN.readFeeAdvisory({ filePath, chainId: 999, nowMs: NOW + 1_000 });
    assert.equal(good.ok, true);
    assert.equal(good.decision, "BID");
    assert.equal(typeof good.maxPriorityFeePerGasWei, "bigint");
    assert.equal(typeof good.maxFeePerGasWei, "bigint");
    assert.equal(good.wsRaceActive, true);

    // Expired TTL fails closed
    const expired = RUN.readFeeAdvisory({ filePath, chainId: 999, nowMs: adv.validUntilMs + 1 });
    assert.equal(expired.ok, false);
    assert.equal(expired.reason, "ADVISORY_EXPIRED");

    // Tampered file fails SHA-256 seal check fail-closed
    const tampered = path.join(dir, "tampered.json");
    fs.writeFileSync(tampered, JSON.stringify({ ...adv, ttlMs: 999_999 }));
    const badSeal = RUN.readFeeAdvisory({ filePath: tampered, chainId: 999, nowMs: NOW + 1_000 });
    assert.equal(badSeal.ok, false);
    assert.equal(badSeal.reason, "ADVISORY_SHA256_MISMATCH");

    // Missing file fails closed
    const missing = RUN.readFeeAdvisory({ filePath: path.join(dir, "does-not-exist.json"), chainId: 999, nowMs: NOW });
    assert.equal(missing.ok, false);
    assert.equal(missing.reason, "ADVISORY_NOT_FOUND");
  });
});

describe("Wave 49 S2-A: pga_gas_optimizer native_pga_kernel (mc_pga_nash_tip_wei)", () => {
  test("auto-loads fail-closed, honors APEX_NAPI_DISABLE=1, verifies Tullock-Nash exact formula & startup parity", async () => {
    const E18 = 10n ** 18n;
    const I128_MAX = (1n << 127n) - 1n;

    // 1. APEX_NAPI_DISABLE=1 -> NAPI_DISABLED & bit-exact JS twin
    const dis = await RUN.loadNativePgaKernel({ env: { PGA_LIVE_ARMED: "0", APEX_NAPI_DISABLE: "1" }, force: true });
    assert.equal(dis.nativeLoaded, false);
    assert.equal(dis.reason, "NAPI_DISABLED");

    const k4 = RUN.solvePgaTullockNashTipWei(E18, E18 / 100n, 3n, 10_000n, 9_000n, { env: { PGA_LIVE_ARMED: "0" } });
    assert.equal(k4.engine, "js_twin");
    assert.equal(k4.runnerWired, true);
    assert.equal(k4.liveBroadcastCapable, false);
    assert.equal(k4.tip_wei, 185_625_000_000_000_000n);
    assert.equal(k4.should_bid, true);
    assert.equal(k4.capped, false);

    // Zero rivals -> zero tip, 100% win prob, positive EV
    const solo = RUN.solvePgaTullockNashTipWei(1_000_000n, 100_000n, 0n, 5_000n, 5_000n, { env: { PGA_LIVE_ARMED: "0" } });
    assert.equal(solo.tip_wei, 0n);
    assert.equal(solo.win_prob_bps, 10_000n);
    assert.equal(solo.should_bid, true);

    // Share cap binding
    const capped = RUN.solvePgaTullockNashTipWei(1_000_000_000n, 0n, 1n, 10_000n, 100n, { env: { PGA_LIVE_ARMED: "0" } });
    assert.equal(capped.capped, true);
    assert.equal(capped.tip_wei, 10_000_000n);

    // Negative EV fails closed
    const neg = RUN.solvePgaTullockNashTipWei(100n, 1_001n, 5n, 5_000n, 9_000n, { env: { PGA_LIVE_ARMED: "0" } });
    assert.equal(neg.should_bid, false);
    assert.equal(neg.tip_wei, 0n);
    assert.equal(neg.net_ev_wei, -451n);

    // Large boundary (i128::MAX, 10,000 rivals)
    const huge = RUN.solvePgaTullockNashTipWei(I128_MAX, 0n, 10_000n, 10_000n, 10_000n, { env: { PGA_LIVE_ARMED: "0" } });
    assert.equal(huge.should_bid, true);

    // 2. Fallback reason codes
    const pre = await RUN.loadNativePgaKernel({ env: { PGA_LIVE_ARMED: "0" }, importFn: async () => ({ nativeLoaded: true }), force: true });
    assert.equal(pre.reason, "NAPI_API_MISSING");

    const unl = await RUN.loadNativePgaKernel({
      env: { PGA_LIVE_ARMED: "0" },
      importFn: async () => ({ nativeLoaded: false, fleet_kernels_contract: () => null, mc_pga_nash_tip_wei: () => {} }),
      force: true,
    });
    assert.equal(unl.reason, "NAPI_NATIVE_UNLOADED");

    const bad = await RUN.loadNativePgaKernel({
      env: { PGA_LIVE_ARMED: "0" },
      importFn: async () => ({
        nativeLoaded: true,
        fleet_kernels_contract: () => RUN.FLEET_KERNELS_CONTRACT,
        mc_pga_nash_tip_wei: (...args) => ({ ...RUN.mcPgaNashTipWeiTwin(...args), nash_tip_wei: 0n }),
      }),
      force: true,
    });
    assert.equal(bad.nativeLoaded, false);
    assert.equal(bad.reason, "NAPI_PARITY_MISMATCH");

    // 3. Verified mock PR-#438 native addon -> nativeLoaded=true, 0 mismatches
    const good = await RUN.loadNativePgaKernel({
      env: { PGA_LIVE_ARMED: "0" },
      importFn: async () => ({
        nativeLoaded: true,
        fleet_kernels_contract: () => RUN.FLEET_KERNELS_CONTRACT,
        mc_pga_nash_tip_wei: (...args) => RUN.mcPgaNashTipWeiTwin(...args),
      }),
      crossCheck: true,
      force: true,
    });
    assert.equal(good.nativeLoaded, true);
    assert.equal(good.startupParityVerified, true);
    const nat = RUN.solvePgaTullockNashTipWei(E18, E18 / 100n, 3n, 10_000n, 9_000n, { env: { PGA_LIVE_ARMED: "0" } });
    assert.equal(nat.engine, "rust_napi");
    assert.equal(nat.tip_wei, k4.tip_wei);
    assert.equal(RUN.nativePgaKernelStatus().stats.parityMismatches, 0);

    // 4. Float, out-of-range, and armed refusals
    assert.throws(() => RUN.solvePgaTullockNashTipWei(1e18, 0n, 1n, 10_000n, 5_000n, { env: { PGA_LIVE_ARMED: "0" } }), TypeError);
    assert.throws(() => RUN.solvePgaTullockNashTipWei(E18, 0n, 1n, 10_001n, 5_000n, { env: { PGA_LIVE_ARMED: "0" } }), RangeError);
    await assert.rejects(() => RUN.loadNativePgaKernel({ env: { PGA_LIVE_ARMED: "1" }, force: true }), MON.ArmedRefusedError);

    // Restore default loader state
    await RUN.loadNativePgaKernel({ env: { PGA_LIVE_ARMED: "0" }, force: true });
  });
});
