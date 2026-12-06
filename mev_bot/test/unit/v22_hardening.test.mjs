// Kit v2.2 hardening: URL redaction, Multicall3 batched reads, RPC failover, coalesced head scans, the rolling
// revert-gas breaker (cheap reverts never self-halt; budget, corrupt state, timeout, HYPE floor and big blocks halt),
// the early-return fix (2-hop -> 3-hop, HyperLend and Morpho cascades keep scanning until an EXECUTABLE winner), the
// pre-sign re-simulation and staleness gates, the startup checks, tiered HyperLend reads and the background index.
// Fake RPCs and providers only: nothing leaves the process.
import { describe, test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { ethers } from "ethers";
import { hre, executorArtifact, mockArtifacts, deployMock } from "../helpers.mjs";
import {
  Breaker, loadConfig, createKeeper, feePlan, parseBreakerState,
} from "../../keeper_engine.mjs";
import {
  redactUrl, errText, readManyMulticall, hasMulticall3, MULTICALL3, makeFailoverRpc, makeRpc, rpcUrlsFromEnv, createCoalescedRunner,
  mapConcurrent, rpcFromEip1193, ethCall, IFACE, TOKENS, HYPERLEND, PUBLIC_RPC,
} from "../../hyperevm_common.mjs";

const KIT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
const E18 = 10n ** 18n;
const gwei = (n) => ethers.parseUnits(String(n), "gwei");
const W = TOKENS.WHYPE.address;
const B = TOKENS.UBTC.address;
const U = TOKENS.USDT0.address;
const lc = (a) => String(a).toLowerCase();
const tmp = (tag) => fs.mkdtempSync(path.join(os.tmpdir(), `apex-v22-${tag}-`));
const rand = () => ethers.Wallet.createRandom().address;
const MC3 = new ethers.Interface([
  "function aggregate3((address target,bool allowFailure,bytes callData)[] calls) payable returns ((bool success,bytes returnData)[] returnData)",
]);
const ERC20 = new ethers.Interface(["function balanceOf(address) view returns (uint256)", "function decimals() view returns (uint8)"]);
const AAVE_POOL = new ethers.Interface([
  "function getUserAccountData(address user) view returns (uint256 totalCollateralBase,uint256 totalDebtBase,uint256 availableBorrowsBase,uint256 currentLiquidationThreshold,uint256 ltv,uint256 healthFactor)",
]);
const AAVE_DATA = new ethers.Interface([
  "function getUserReserveData(address asset,address user) view returns (uint256 currentATokenBalance,uint256 currentStableDebt,uint256 currentVariableDebt,uint256 principalStableDebt,uint256 scaledVariableDebt,uint256 stableBorrowRate,uint256 liquidityRate,uint40 stableRateLastUpdated,bool usageAsCollateralEnabled)",
]);
const AAVE_ORACLE = new ethers.Interface(["function getAssetPrice(address) view returns (uint256)"]);
const PROVIDER_IFACE = new ethers.Interface(["function getPool() view returns (address)"]);

// ---------------------------------------------------------------------------------------------------------------
// redaction
// ---------------------------------------------------------------------------------------------------------------
describe("redactUrl", () => {
  test("strips Chainstack / QuickNode / Alchemy path keys, userinfo and query keys, keeping scheme://host", () => {
    const cases = [
      ["https://hyperliquid-mainnet.core.chainstack.com/0123456789abcdef0123456789abcdef/evm", "https://hyperliquid-mainnet.core.chainstack.com/***"],
      ["wss://ws-nd-123-456-789.p2pify.com/deadbeefcafebabe0123", "wss://ws-nd-123-456-789.p2pify.com/***"],
      ["https://polished-dawn-1234.hype-mainnet.quiknode.pro/0a1b2c3d4e5f60718293a4b5c6d7e8f9/evm", "https://polished-dawn-1234.hype-mainnet.quiknode.pro/***"],
      ["https://hyperliquid-mainnet.g.alchemy.com/v2/AbCdEf_secret-KEY", "https://hyperliquid-mainnet.g.alchemy.com/***"],
      ["https://user:s3cr3t@node.example.com:8545/", "https://node.example.com:8545/***"],
      ["https://u:p%40ss%2Fw0rd@node.example.com/rpc", "https://node.example.com/***"],     // an encoded password
      ["https://u:p@ss/w0rd@node.example.com/rpc", "https://***/***"],                      // malformed: never a partial host
      ["https://rpc.example.com/?apikey=TOPSECRET&x=1", "https://rpc.example.com/***"],
      ["https://rpc.example.com#frag-secret", "https://rpc.example.com/***"],
      ["https://rpc.hyperliquid.xyz", "https://rpc.hyperliquid.xyz"],
    ];
    for (const [raw, want] of cases) assert.equal(redactUrl(raw), want, raw);
    const line = `primary=${cases[0][0]} fallback="${cases[2][0]}" ws=(${cases[1][0]})`;
    const out = redactUrl(line);
    for (const secret of ["0123456789abcdef0123456789abcdef", "0a1b2c3d4e5f60718293a4b5c6d7e8f9", "deadbeefcafebabe0123"]) assert.ok(!out.includes(secret), out);
    assert.equal(redactUrl("no url here: reverted 0x08c379a0"), "no url here: reverted 0x08c379a0");
    assert.equal(redactUrl(null), "");
    assert.equal(redactUrl(undefined), "");
  });

  test("review fix 4: an @ in the path, query or fragment is never parsed as the host (no secret after it can leak)", () => {
    const cases = [
      ["https://rpc.example.com/v2/acct@SECRET123", "https://rpc.example.com/***"],
      ["https://rpc.example.com/?key=a@SECRET123", "https://rpc.example.com/***"],
      ["https://rpc.example.com?x=1@SECRET123", "https://rpc.example.com/***"],
      ["https://rpc.example.com#frag@SECRET123", "https://rpc.example.com/***"],
      ["wss://ws.example.com/path@SECRET123?k=@SECRET123", "wss://ws.example.com/***"],
      ["wss://user:pw@ws.example.com/path@SECRET123", "wss://***/***"],           // userinfo + path @: ambiguous, no host shown
      ["https://u:SECRET123/rest@host.example/x", "https://***/***"],
      ["(https://rpc.hyperliquid.xyz).", "(https://rpc.hyperliquid.xyz)."],
      ["https://[::1]:8545/SECRET123", "https://[::1]:8545/***"],
    ];
    for (const [raw, want] of cases) {
      const got = redactUrl(raw);
      assert.equal(got, want, raw);
      assert.ok(!got.includes("SECRET123"), raw);
    }
  });

  test("review fix 2/4: an HTML 5xx fails fast as a network error, and its body is redacted BEFORE it is truncated", async () => {
    let hits = 0;
    const secretUrl = "https://upstream.example/SECRETKEY0123456789abcdef/evm";
    const server = http.createServer((req, res) => {
      hits += 1;
      req.resume();
      res.writeHead(502, { "Content-Type": "text/html" });
      res.end(`<html>${"x".repeat(100)} bad gateway from ${secretUrl}</html>`);   // the URL straddles character 120
    });
    await new Promise((r) => server.listen(0, "127.0.0.1", r));
    try {
      const rpc = makeRpc(`http://127.0.0.1:${server.address().port}/`, { retries: 0, timeoutMs: 3000 });
      const res = await rpc.batch([["eth_blockNumber", []], ["eth_chainId", []], ["eth_gasPrice", []]]);
      assert.equal(hits, 1, "one POST for the whole batch: no sequential retry per request against a dead node");
      assert.ok(res.every((r) => !r.ok && r.error.transport), "every result is a transport failure, so a failover moves on");
      await assert.rejects(rpc.call("eth_blockNumber"), (e) => e.transport === true && e.network === true && !e.message.includes("SECRETKEY") && !e.message.includes("SECRE"));
    } finally {
      server.close();
    }
  });

  test("masks the URL inside ethers v6 errors (message and shortMessage), before truncating", () => {
    const url = "https://hyperliquid-mainnet.core.chainstack.com/9f8e7d6c5b4a39281706f5e4d3c2b1a0/evm";
    const err = ethers.makeError("server response 401 Unauthorized", "SERVER_ERROR", { request: null, response: null, info: { requestUrl: url, responseBody: "nope" } });
    assert.ok(err.message.includes("9f8e7d6c5b4a39281706f5e4d3c2b1a0"), "ethers embeds the request URL in err.message");
    const r = redactUrl(err);
    assert.ok(!r.includes("9f8e7d6c5b4a39281706f5e4d3c2b1a0"));
    const plain = new Error(`fetch failed for ${url}`);
    assert.equal(redactUrl(plain), "fetch failed for https://hyperliquid-mainnet.core.chainstack.com/***");
    const short = Object.assign(new Error(`long ${url}`), { shortMessage: `could not coalesce error (${url})` });
    assert.ok(!redactUrl(short).includes("9f8e7d6c"));
    // truncation after redaction: a cut never leaves part of a key behind
    const t = errText(`x ${url}`, 40);
    assert.ok(!t.includes("9f8e"), t);
    assert.equal(redactUrl({ toString() { throw new Error("boom"); } }), "[unprintable]");
  });
});

// ---------------------------------------------------------------------------------------------------------------
// Multicall3 batched reads
// ---------------------------------------------------------------------------------------------------------------
function mcFakeRpc({ hasCode = true, failAggregate = false, answer }) {
  const stats = { aggregate: 0, batch: 0, batchReqs: 0, getCode: 0 };
  const rpc = {
    async call(method, params) {
      if (method === "eth_getCode") {
        stats.getCode += 1;
        return hasCode && lc(params[0]) === lc(MULTICALL3) ? "0x6080604052" : "0x";
      }
      if (method === "eth_call" && lc(params[0].to) === lc(MULTICALL3)) {
        stats.aggregate += 1;
        if (failAggregate) throw new Error("aggregate3 out of gas");
        const [calls] = MC3.decodeFunctionData("aggregate3", params[0].data);
        const rows = calls.map((c) => {
          const a = answer(c.target, c.callData);
          return a == null ? [false, "0x"] : [true, a];
        });
        return MC3.encodeFunctionResult("aggregate3", [rows]);
      }
      throw new Error(`unexpected ${method}`);
    },
    async batch(reqs) {
      stats.batch += 1;
      stats.batchReqs += reqs.length;
      return reqs.map(([m, p]) => {
        if (m !== "eth_call") return { ok: true, result: "0xbatch" };
        const a = answer(p[0].to, p[0].data);
        return a == null ? { ok: false, error: { message: "revert" } } : { ok: true, result: a };
      });
    },
  };
  return { rpc, stats };
}

describe("readManyMulticall", () => {
  const holders = Array.from({ length: 450 }, (_, i) => ethers.getAddress(ethers.toBeHex(i + 1, 20)));
  const token = rand();
  const answer = (to, data) => {
    if (lc(to) !== lc(token) || !String(data).startsWith(ERC20.getFunction("balanceOf").selector)) return null;
    const [who] = ERC20.decodeFunctionData("balanceOf", data);
    const n = BigInt(who);
    return n % 50n === 0n ? null : ERC20.encodeFunctionResult("balanceOf", [n * 1000n]);   // every 50th read fails
  };
  const reqs = holders.map((h) => ethCall(token, ERC20, "balanceOf", [h]));

  test("450 reads go out as 3 aggregate3 eth_calls (chunks of 200), aligned, each read failing on its own", async () => {
    const { rpc, stats } = mcFakeRpc({ answer });
    const res = await readManyMulticall(rpc, reqs, { chunkSize: 200 });
    assert.equal(stats.aggregate, 3);
    assert.equal(stats.batch, 0, "no JSON-RPC batch needed");
    assert.equal(res.length, 450);
    res.forEach((r, i) => {
      const n = BigInt(i + 1);
      if (n % 50n === 0n) assert.equal(r.ok, false);
      else assert.equal(ERC20.decodeFunctionResult("balanceOf", r.result)[0], n * 1000n);
    });
    await readManyMulticall(rpc, reqs.slice(0, 5));
    assert.equal(stats.getCode, 1, "the Multicall3 probe is cached per rpc");
  });

  test("no Multicall3 (a mock chain), or a failing aggregate3, falls back to plain batches with the same results", async () => {
    const bare = mcFakeRpc({ hasCode: false, answer });
    const viaBatch = await readManyMulticall(bare.rpc, reqs);
    assert.equal(bare.stats.aggregate, 0);
    assert.equal(bare.stats.batch, Math.ceil(450 / 40));
    const broken = mcFakeRpc({ failAggregate: true, answer });
    const viaFallback = await readManyMulticall(broken.rpc, reqs);
    assert.equal(broken.stats.aggregate, 3);
    assert.equal(broken.stats.batchReqs, 450);
    const good = await readManyMulticall(mcFakeRpc({ answer }).rpc, reqs);
    assert.deepEqual(viaBatch.map((r) => r.ok), good.map((r) => r.ok));
    assert.deepEqual(viaFallback.map((r) => r.result ?? null), viaBatch.map((r) => r.result ?? null));
    // non eth_call requests and calls with state overrides are never aggregated
    const mixed = mcFakeRpc({ answer });
    const out = await readManyMulticall(mixed.rpc, [["eth_getBalance", [token, "latest"]], reqs[0], reqs[1], ["eth_call", [{ to: token, data: "0x" }, "latest", { [token]: { code: "0x00" } }]]]);
    assert.equal(out[0].result, "0xbatch");
    assert.equal(mixed.stats.aggregate, 1);
    assert.equal(out.length, 4);
    assert.equal((await readManyMulticall(mixed.rpc, [])).length, 0);
  });

  test("against a real aggregate3 on an in-process EVM, results equal direct reads", async () => {
    const H = hre();
    const provider = new ethers.BrowserProvider(H.network.provider, undefined, { cacheTimeout: -1 });
    const signer = await provider.getSigner(0);
    const tok = await deployMock(signer, "MockERC20", ["T", "T", 18]);
    const who = [rand(), rand(), rand()];
    for (const [i, a] of who.entries()) await (await tok.mint(a, BigInt(i + 1) * E18)).wait();
    const rpc = rpcFromEip1193(H.network.provider);
    assert.equal(await hasMulticall3(rpc), false, "a bare hardhat chain has no Multicall3");
    await H.network.provider.request({ method: "hardhat_setCode", params: [MULTICALL3, mockArtifacts().MockMulticall3.deployedBytecode] });
    const rpc2 = rpcFromEip1193(H.network.provider);
    const res = await readManyMulticall(rpc2, who.map((a) => ethCall(tok.target, ERC20, "balanceOf", [a])));
    assert.equal(await hasMulticall3(rpc2), true);
    assert.deepEqual(res.map((r) => ERC20.decodeFunctionResult("balanceOf", r.result)[0]), [E18, 2n * E18, 3n * E18]);
  });
});

// ---------------------------------------------------------------------------------------------------------------
// RPC failover, coalesced scans, bounded concurrency
// ---------------------------------------------------------------------------------------------------------------
describe("RPC failover and scheduling", () => {
  const transport = (m) => Object.assign(new Error(m), { transport: true, network: true });

  test("a transport failure moves to the next endpoint; a JSON-RPC answer (a revert) is never retried elsewhere", async () => {
    const calls = [];
    const down = new Set(["https://a.example/KEY_A"]);
    const factory = (url) => ({
      redacted: redactUrl(url),
      async call(m) {
        calls.push(url);
        if (down.has(url)) throw transport("ECONNREFUSED");
        if (m === "eth_call") throw Object.assign(new Error("execution reverted"), { code: 3, data: "0x1234abcd" });
        return `${url}:${m}`;
      },
      async batch(reqs) {
        calls.push(url);
        return down.has(url) ? reqs.map(() => ({ ok: false, error: { message: "down", transport: true } })) : reqs.map(() => ({ ok: true, result: url }));
      },
    });
    let t = 0;
    const switches = [];
    const rpc = makeFailoverRpc(["https://a.example/KEY_A", "https://b.example/KEY_B", "https://a.example/KEY_A"], {
      clientFactory: factory, now: () => t, primaryRetryMs: 60_000, onSwitch: (s) => switches.push(s),
    });
    assert.equal(rpc.urls.length, 2, "duplicates removed");
    assert.equal(await rpc.call("eth_blockNumber"), "https://b.example/KEY_B:eth_blockNumber");
    assert.equal(rpc.activeIndex(), 1);
    assert.ok(!JSON.stringify(switches).includes("KEY_"), "switch notices are redacted");
    await assert.rejects(rpc.call("eth_call"), (e) => e.code === 3 && e.data === "0x1234abcd");
    const before = calls.length;
    await rpc.call("eth_blockNumber");
    assert.equal(calls.length - before, 1, "stays on the working endpoint");
    assert.deepEqual((await rpc.batch([["eth_call", []]])).map((r) => r.result), ["https://b.example/KEY_B"]);
    down.clear();
    t = 61_000;
    assert.equal(await rpc.call("eth_chainId"), "https://a.example/KEY_A:eth_chainId", "the primary is retried first after primaryRetryMs");
    assert.equal(rpc.activeIndex(), 0);
    down.add("https://a.example/KEY_A");
    down.add("https://b.example/KEY_B");
    await assert.rejects(rpc.call("eth_chainId"), (e) => e.transport === true);
    const all = await rpc.batch([["eth_chainId", []]]);
    assert.equal(all[0].ok, false);
  });

  test("review fix 2: a primary that stays down is probed at most once per window, even under concurrent requests", async () => {
    const hits = { a: 0, b: 0 };
    const factory = (url) => ({
      redacted: redactUrl(url),
      async call() {
        const k = url.includes("a.example") ? "a" : "b";
        hits[k] += 1;
        if (k === "a") throw transport("ECONNREFUSED");
        return "ok";
      },
      async batch(reqs) {
        const k = url.includes("a.example") ? "a" : "b";
        hits[k] += 1;
        return reqs.map(() => (k === "a" ? { ok: false, error: { message: "down", transport: true } } : { ok: true, result: "ok" }));
      },
    });
    let t = 1_000_000;
    const rpc = makeFailoverRpc(["https://a.example/K", "https://b.example/K"], { clientFactory: factory, now: () => t, primaryRetryMs: 60_000 });
    await rpc.call("eth_blockNumber");
    assert.equal(rpc.activeIndex(), 1);
    assert.deepEqual(hits, { a: 1, b: 1 });
    for (let i = 0; i < 5; i++) await rpc.call("eth_blockNumber");
    assert.equal(hits.a, 1, "no probe inside the window");
    t += 61_000;
    await Promise.all(Array.from({ length: 10 }, () => rpc.call("eth_blockNumber")));
    await rpc.batch([["eth_chainId", []]]);
    assert.equal(hits.a, 2, "exactly one probe for 10 concurrent calls and a batch past the window");
    t += 30_000;
    for (let i = 0; i < 5; i++) await rpc.call("eth_blockNumber");
    assert.equal(hits.a, 2, "the primary is still down and still not hammered");
    t += 31_000;
    await rpc.call("eth_blockNumber");
    assert.equal(hits.a, 3, "the next window probes once more");
    assert.equal(rpc.activeIndex(), 1);
  });

  test("endpoint lists: APEX_HYPEREVM_RPC_URLS (comma-separated) wins, then APEX_HYPEREVM_RPC_URL, then the public node", () => {
    assert.deepEqual(rpcUrlsFromEnv({ APEX_HYPEREVM_RPC_URLS: " https://a/x , https://b/y,https://a/x,", APEX_HYPEREVM_RPC_URL: "https://c" }), ["https://a/x", "https://b/y"]);
    assert.deepEqual(rpcUrlsFromEnv({ APEX_HYPEREVM_RPC_URL: "https://c" }), ["https://c"]);
    assert.deepEqual(rpcUrlsFromEnv({}), [PUBLIC_RPC]);
  });

  test("new heads during a scan coalesce into exactly one rescan; none is dropped and errors do not stop the loop", async () => {
    let release;
    let runs = 0;
    const errors = [];
    const runner = createCoalescedRunner(async () => {
      runs += 1;
      if (runs === 1) await new Promise((r) => { release = r; });
      if (runs === 2) throw new Error("scan failed at https://node.example/SECRET");
    }, { onError: (e) => errors.push(redactUrl(e)) });
    const first = runner.trigger();
    for (let i = 0; i < 5; i++) runner.trigger();          // 5 heads while scanning
    assert.equal(runner.isRunning(), true);
    release();
    await first;
    assert.equal(runs, 2, "one scan + one coalesced rescan");
    assert.deepEqual(errors, ["scan failed at https://node.example/***"]);
    assert.equal(runner.isRunning(), false);
    await runner.trigger();
    assert.equal(runs, 3, "a head after the queue drained starts a new scan");
    assert.equal(runner.stats().coalesced, 1);
  });

  test("mapConcurrent keeps input order and never exceeds its limit", async () => {
    let inFlight = 0;
    let peak = 0;
    const out = await mapConcurrent([5, 1, 4, 2, 3, 0, 6], 3, async (x) => {
      inFlight += 1;
      peak = Math.max(peak, inFlight);
      await new Promise((r) => setTimeout(r, x));
      inFlight -= 1;
      return x * 2;
    });
    assert.deepEqual(out, [10, 2, 8, 4, 6, 0, 12]);
    assert.equal(peak, 3);
  });
});

// ---------------------------------------------------------------------------------------------------------------
// the v2.2 breaker
// ---------------------------------------------------------------------------------------------------------------
describe("rolling revert-gas breaker", () => {
  const cheapRevertWei = 40_000n * gwei(1);                                 // 0.00004 HYPE = $0.002 at $50
  const mk = (dir, t, extra = {}) => new Breaker({
    maxConsecutiveReverts: 3, maxDailyGasWei: E18, haltFile: path.join(dir, "HALT"), stateFile: path.join(dir, "breaker_state.json"),
    now: () => t.v, maxRollingRevertGasUsd: 5, revertWindowS: 3600, revertCooldownS: 60, ...extra,
  });

  test("five cheap competitive reverts never self-halt: three in a row pause for the cooldown, then sending resumes", () => {
    const dir = tmp("cheap");
    const t = { v: Date.parse("2026-11-30T01:00:00Z") };
    const b = mk(dir, t);
    for (let i = 0; i < 3; i++) b.record({ status: "TX_REVERTED_ONCHAIN", gasWei: cheapRevertWei, hypeUsd: 50 });
    const paused = b.canBroadcast();
    assert.equal(paused.ok, false);
    assert.match(paused.reason, /REVERT_COOLDOWN/);
    assert.equal(fs.existsSync(path.join(dir, "HALT")), false, "a cooldown is not a HALT");
    const restarted = mk(dir, t);
    assert.match(restarted.canBroadcast().reason, /REVERT_COOLDOWN/, "the cooldown survives a restart");
    t.v += 61_000;
    assert.equal(b.canBroadcast().ok, true, "sending resumes by itself after the cooldown");
    assert.equal(b.consecutiveReverts, 0);
    b.record({ status: "TX_REVERTED_ONCHAIN", gasWei: cheapRevertWei, hypeUsd: 50 });
    b.record({ status: "TX_REVERTED_ONCHAIN", gasWei: cheapRevertWei, hypeUsd: 50 });
    assert.equal(b.canBroadcast().ok, true, "five reverts in all: still sending");
    assert.equal(fs.existsSync(path.join(dir, "HALT")), false);
    assert.ok(Math.abs(b.rollingRevertUsd() - 0.01) < 1e-9, `${b.rollingRevertUsd()}`);
    b.record({ status: "EXECUTED_PROFIT_CAPTURED", gasWei: cheapRevertWei });
    assert.equal(b.consecutiveReverts, 0);
  });

  test("the rolling budget halts (HALT file) when revert gas in the window reaches it; old reverts roll out", () => {
    const dir = tmp("budget");
    const t = { v: Date.parse("2026-11-30T02:00:00Z") };
    const b = mk(dir, t, { revertCooldownS: 0, maxConsecutiveReverts: 100 });
    const twoDollars = (2n * E18) / 50n;                                     // $2 of HYPE at $50
    b.record({ status: "TX_REVERTED_ONCHAIN", gasWei: twoDollars, hypeUsd: 50 });
    t.v += 3_000_000;                                                        // 50 min later
    b.record({ status: "TX_REVERTED_ONCHAIN", gasWei: twoDollars, hypeUsd: 50 });
    assert.equal(b.canBroadcast().ok, true, "$4 < $5");
    t.v += 700_000;                                                          // the first one leaves the 1 h window
    assert.ok(Math.abs(b.rollingRevertUsd() - 2) < 1e-9);
    b.record({ status: "TX_REVERTED_ONCHAIN", gasWei: twoDollars, hypeUsd: 50 });
    assert.equal(b.canBroadcast().ok, true, "$4 inside the window");
    b.record({ status: "TX_REVERTED_ONCHAIN", gasWei: twoDollars, hypeUsd: 50 });
    const halted = b.canBroadcast();
    assert.equal(halted.ok, false);
    assert.match(fs.readFileSync(path.join(dir, "HALT"), "utf-8"), /APEX_MAX_ROLLING_REVERT_GAS_USD/);
    assert.equal(mk(dir, t).canBroadcast().ok, false, "the HALT survives a restart");
    fs.rmSync(path.join(dir, "HALT"));
    assert.equal(b.canBroadcast().ok, true, "the owner deleting HALT resumes");
    assert.equal(b.rollingRevertUsd(), 0, "and clears the window it reviewed");
    // a revert with no HYPE price at all is unbounded: fail closed
    const nb = new Breaker({ maxConsecutiveReverts: 9, maxDailyGasWei: E18, haltFile: null, maxRollingRevertGasUsd: 5, revertCooldownS: 60, now: () => t.v });
    nb.record({ status: "TX_REVERTED_ONCHAIN", gasWei: 1n });
    assert.equal(nb.canBroadcast().ok, false);
  });

  test("a corrupt or invalid breaker state fails closed: no silent reset of the day's spend, the file is never overwritten", () => {
    for (const bad of ["{not json", "[]", JSON.stringify({ day: "2026-11-30", dailyGasWei: "abc" }), JSON.stringify({ day: "2026-11-30", dailyGasWei: "1", revertWindow: [{ t: "x" }] }), ""]) {
      const dir = tmp("corrupt");
      const state = path.join(dir, "breaker_state.json");
      fs.writeFileSync(state, bad);
      const t = { v: Date.parse("2026-11-30T03:00:00Z") };
      const b = mk(dir, t);
      const g = b.canBroadcast();
      assert.equal(g.ok, false, bad);
      assert.match(g.reason, /BREAKER_STATE_CORRUPT/);
      assert.ok(fs.existsSync(path.join(dir, "HALT")), "a HALT is written");
      b.record({ status: "EXECUTED_PROFIT_CAPTURED", gasWei: 5n });
      assert.equal(fs.readFileSync(state, "utf-8"), bad, "the corrupt file is kept as evidence");
      fs.rmSync(path.join(dir, "HALT"));
      assert.equal(b.canBroadcast().ok, false, "deleting HALT alone does not resume a corrupt state");
      fs.rmSync(state);
      assert.equal(b.canBroadcast().ok, true, "fixed (removed) and HALT deleted: the owner resumed");
    }
    assert.match(parseBreakerState({ day: "2026-11-30", dailyGasWei: "-5" }).error, /dailyGasWei/);
    assert.equal(parseBreakerState({ day: "2026-11-30", dailyGasWei: "12" }).dailyGasWei, 12n, "a v2.1 file loads as is");
  });

  test("review fix 1: a trip whose HALT file cannot be written stays in force (never mistaken for the owner deleting it)", () => {
    const dir = tmp("nohalt");
    const blocker = path.join(dir, "blocker");
    fs.writeFileSync(blocker, "a FILE where the HALT directory should be: every HALT write fails");
    const halt = path.join(blocker, "HALT");
    const state = path.join(dir, "breaker_state.json");
    const t = { v: Date.parse("2026-11-30T04:00:00Z") };
    const mkb = () => new Breaker({ maxConsecutiveReverts: 3, maxDailyGasWei: E18, haltFile: halt, stateFile: state, now: () => t.v, maxRollingRevertGasUsd: 5, revertCooldownS: 60 });
    const b = mkb();
    b.record({ status: "TX_TIMEOUT" });
    assert.equal(fs.existsSync(halt), false);
    assert.equal(b.haltWritten, false);
    for (let i = 0; i < 5; i++) {
      t.v += 1_000;
      const g = b.canBroadcast();
      assert.equal(g.ok, false, `check ${i}`);
      assert.match(g.reason, /not mined in time/);
    }
    assert.ok(b.tripped, "the trip was not wiped");
    assert.equal(mkb().canBroadcast().ok, false, "a restart keeps the trip whose HALT never reached the disk");
    fs.rmSync(blocker);                                                    // the disk recovers
    assert.equal(b.canBroadcast().ok, false, "the HALT is written now; still halted");
    assert.ok(fs.existsSync(halt));
    assert.equal(b.canBroadcast().ok, false, "the HALT file blocks until the owner deletes it");
    fs.rmSync(halt);
    assert.equal(b.canBroadcast().ok, true, "only an owner-deleted HALT this breaker wrote resumes");
  });

  test("review fix 1: an unwritable breaker_state.json fails closed until a save succeeds again", () => {
    const dir = tmp("nostate");
    const state = path.join(dir, "breaker_state.json");
    fs.mkdirSync(`${state}.tmp`);                                          // a directory where the temp file goes: every save fails
    const t = { v: Date.parse("2026-11-30T04:30:00Z") };
    const b = new Breaker({ maxConsecutiveReverts: 3, maxDailyGasWei: E18, haltFile: path.join(dir, "HALT"), stateFile: state, now: () => t.v, maxRollingRevertGasUsd: 5, revertCooldownS: 60 });
    b.record({ status: "EXECUTED_PROFIT_CAPTURED", gasWei: 123n });
    assert.match(b.persistError, /BREAKER_STATE_UNWRITABLE/);
    for (let i = 0; i < 3; i++) {
      const g = b.canBroadcast();
      assert.equal(g.ok, false);
      assert.match(g.reason, /BREAKER_STATE_UNWRITABLE/);
    }
    fs.rmdirSync(`${state}.tmp`);
    assert.equal(b.canBroadcast().ok, true, "the next successful save lifts the block");
    assert.equal(b.persistError, null);
    assert.equal(JSON.parse(fs.readFileSync(state, "utf-8")).dailyGasWei, "123", "and the spend was persisted");
  });

  test("review fix 1: an owner-deleted HALT still resumes across a restart; a persisted trip with no HALT on disk does not", () => {
    const dir = tmp("resume");
    const halt = path.join(dir, "HALT");
    const state = path.join(dir, "breaker_state.json");
    const t = { v: Date.parse("2026-11-30T05:00:00Z") };
    const mkb = () => new Breaker({ maxConsecutiveReverts: 3, maxDailyGasWei: E18, haltFile: halt, stateFile: state, now: () => t.v });
    mkb().record({ status: "AMBIGUOUS_SEND" });
    assert.ok(fs.existsSync(halt));
    fs.rmSync(halt);                                                       // deleted while the keeper is stopped
    assert.equal(mkb().canBroadcast().ok, true, "the owner's resume works whether or not the keeper is running");
    fs.writeFileSync(state, JSON.stringify({ schema: "APEX_MEV_BREAKER_V2", day: "2026-11-30", dailyGasWei: "0", tripped: "BREAKER: earlier trip", haltWritten: false }));
    const b = mkb();
    assert.equal(b.canBroadcast().ok, false, "a trip whose HALT never reached the disk is not a resume");
    assert.ok(fs.existsSync(halt), "the missing HALT is written");
    fs.rmSync(halt);
    assert.equal(b.canBroadcast().ok, true);
  });

  test("cleanup: an out-of-range cooldownUntil in a tampered state file is corrupt (fails closed), never a RangeError", () => {
    const dir = tmp("range");
    const state = path.join(dir, "breaker_state.json");
    fs.writeFileSync(state, JSON.stringify({ day: "2026-11-30", dailyGasWei: "0", cooldownUntil: 9e15 }));
    let b;
    assert.doesNotThrow(() => { b = new Breaker({ maxConsecutiveReverts: 3, maxDailyGasWei: E18, haltFile: path.join(dir, "HALT"), stateFile: state }); });
    const g = b.canBroadcast();
    assert.equal(g.ok, false);
    assert.match(g.reason, /BREAKER_STATE_CORRUPT.*cooldownUntil/);
    assert.doesNotThrow(() => JSON.stringify(b.snapshot()));
    assert.match(parseBreakerState({ day: "2026-11-30", dailyGasWei: "0", revertWindow: [{ t: 9e15, usd: 1 }] }).error, /revertWindow/);
    assert.equal(parseBreakerState({ day: "2026-11-30", dailyGasWei: "0", cooldownUntil: 8.64e15 }).cooldownUntil, 8.64e15);
  });

  test("timeouts and ambiguous sends stay hard instant halts; the daily gas budget still blocks until UTC midnight", () => {
    const dir = tmp("hard");
    const t = { v: Date.parse("2026-11-30T23:59:00Z") };
    const b = mk(dir, t);
    b.record({ status: "TX_TIMEOUT" });
    assert.match(b.canBroadcast().reason, /not mined in time/);
    fs.rmSync(path.join(dir, "HALT"));
    b.record({ status: "AMBIGUOUS_SEND" });
    assert.match(b.canBroadcast().reason, /send result unknown/);
    fs.rmSync(path.join(dir, "HALT"));
    b.record({ status: "EXECUTED_PROFIT_CAPTURED", gasWei: E18 });
    assert.equal(b.canBroadcast().reason, "DAILY_GAS_BUDGET_SPENT");
    t.v += 120_000;
    assert.equal(b.canBroadcast().ok, true, "a new UTC day");
  });

  test("the keeper's defaults: $75 per 3600 s, a 60 s pause after 3 reverts in a row, a 0.50 HYPE floor, still disarmed", () => {
    const c = loadConfig({});
    assert.equal(c.liveArmed, false);
    assert.equal(c.maxRollingRevertGasUsd, 75);
    assert.equal(c.revertWindowS, 3600);
    assert.equal(c.revertCooldownS, 60);
    assert.equal(c.maxConsecutiveReverts, 3);
    assert.equal(c.minOperatorHype, 0.50);
    assert.equal(c.maxBlockAgeS, 8);
    assert.equal(c.liqAtRiskHf, 1.15);
    assert.throws(() => loadConfig({ APEX_MAX_ROLLING_REVERT_GAS_USD: "-1" }), /APEX_MAX_ROLLING_REVERT_GAS_USD/);
    assert.throws(() => loadConfig({ APEX_TREASURY_ADDRESS: "0x12" }), /not an address/);
    const k = createKeeper({ rpc: { call: async () => { throw new Error("offline"); }, batch: async () => [] }, config: c, artifact: executorArtifact(), mids: async () => ({}), stateDir: tmp("def"), borrowerCachePath: path.join(tmp("def2"), "b.json") });
    assert.equal(k.state.breaker.maxRollingRevertGasUsd, 75);
    assert.equal(k.state.breaker.cooldownMs, 60_000);
  });
});

// ---------------------------------------------------------------------------------------------------------------
// fake chain for the keeper scans
// ---------------------------------------------------------------------------------------------------------------
const art = executorArtifact();
const XI = new ethers.Interface(art.abi);
const sq = (price, d0, d1) => BigInt(Math.round(Math.sqrt(price / 10 ** (d0 - d1)) * 2 ** 48)) * 2n ** 48n;
const slot0 = (s) => IFACE.pool.encodeFunctionResult("slot0", [s, 0, 0, 0, 0, 0, true]);
const insufficient = (profit) => Object.assign(new Error("execution reverted"), { data: XI.encodeErrorResult("InsufficientProfit", [profit, MAX_U]) });
const MAX_U = ethers.MaxUint256;

/** rpc.call / rpc.batch over handlers: eth_call by target, simulate() by executor function name. */
function chainRpc({ exec, sims, views = () => null, block = () => ({ number: 100 }), stats = {} }) {
  const viewOf = (to, data) => views(lc(to), data);
  return {
    async call(method, params) {
      stats[method] = (stats[method] || 0) + 1;
      if (method === "eth_getCode") return "0x";
      if (method === "eth_estimateGas") return ethers.toQuantity(400_000n);
      if (method === "eth_getBlockByNumber") {
        const b = block();
        return { number: ethers.toQuantity(b.number), timestamp: ethers.toQuantity(b.timestamp ?? Math.floor(Date.now() / 1000)), baseFeePerGas: ethers.toQuantity(b.baseFeeWei ?? gwei(0.1)), gasLimit: "0x2dc6c0" };
      }
      if (method === "eth_call" && exec && lc(params[0].to) === lc(exec)) {
        const tx = XI.parseTransaction({ data: params[0].data });
        stats.sims = (stats.sims || 0) + 1;
        throw insufficient(sims(tx.name, tx.args));
      }
      if (method === "eth_call") {
        const v = viewOf(params[0].to, params[0].data);
        if (v == null) throw Object.assign(new Error("execution reverted"), { code: 3, data: "0x" });
        return v;
      }
      throw new Error(`unexpected ${method}`);
    },
    async batch(reqs) {
      return reqs.map(([m, p]) => {
        if (m !== "eth_call") return { ok: false, error: { message: "unsupported" } };
        stats.reads = (stats.reads || 0) + 1;
        const v = viewOf(p[0].to, p[0].data);
        return v == null ? { ok: false, error: { message: "revert" } } : { ok: true, result: v };
      });
    },
  };
}

function scanKeeper({ env = {}, rpc, now = () => Date.now(), signer = null, provider = null }) {
  const dir = tmp("k");
  const config = loadConfig({ APEX_MAX_DAILY_GAS_HYPE: "10", APEX_MAX_DAILY_PRIORITY_SPEND_USD: "10000", APEX_MORPHO_SCAN: "0", ...env });
  const k = createKeeper({ rpc, config, artifact: art, signer, provider, mids: async () => ({ HYPE: 60, BTC: 60_000 }), stateDir: dir, borrowerCachePath: path.join(dir, "b.json"), now, poolsList: [] });
  k.state.exec = { address: EXEC, from: rand(), overrides: null, virtual: true };
  return { k, dir, config };
}
const EXEC = rand();
const px = (k) => k.pricer({ HYPE: 60, BTC: 60_000 });
const gctx = (n = 100) => ({ blockNumber: n, baseFeeWei: gwei(0.1), blockGasLimit: 3_000_000n, fees: feePlan({ baseFeeWei: gwei(0.1), priorityWei: gwei(0.01), maxGasWei: gwei(2) }) });

describe("early-return fix: every stage keeps scanning until an EXECUTABLE winner", () => {
  // token order follows address order: WHYPE (0x55..) < UBTC (0x9f..) < USDT0 (0xb8..)
  const mkPool = (label, t0, t1, d0, d1, fee) => ({ label, address: lc(rand()), token0: lc(t0), token1: lc(t1), decimals0: d0, decimals1: d1, feePpm: fee, isAlgebra: false });
  const pWB1 = mkPool("wb1", W, B, 18, 8, 3000);
  const pWB2 = mkPool("wb2", W, B, 18, 8, 3000);
  const pWU = mkPool("wu", W, U, 18, 6, 500);
  const pBU = mkPool("bu", B, U, 8, 6, 500);
  const prices = new Map([[pWB1.address, sq(0.001, 18, 8)], [pWB2.address, sq(0.00102, 18, 8)], [pWU.address, sq(61.5, 18, 6)], [pBU.address, sq(60_000, 8, 6)]]);
  const views = (to) => (prices.has(to) ? slot0(prices.get(to)) : null);

  test("an unprofitable 2-hop spread no longer ends the scan: the profitable 3-hop triangle behind it is found", async () => {
    const stats = {};
    const rpc = chainRpc({
      exec: EXEC, views, stats,
      sims: (fn, args) => (fn === "executeV3FlashArb" ? 1n : args[2] / 100n),   // 2-hop: 1 sat; triangle: 1 % of the WHYPE notional
    });
    const { k } = scanKeeper({ rpc });
    k.state.pools = [pWB1, pWB2, pWU, pBU];
    const r = await k.scanArb(gctx(), px(k));
    assert.equal(r.pairSpreads.length, 1);
    assert.equal(r.opportunity.kind, "TRIANGLE_MORPHO_FLASH", JSON.stringify(r.opportunity).slice(0, 300));
    assert.equal(r.opportunity.executable, true);
    assert.ok(r.opportunity.netUsd > 50);
    const two = r.opportunity.considered.find((c) => c.kind === "V3_FLASH_ARB");
    assert.equal(two.executable, false, "the 2-hop row was priced, found not executable, and the scan went on");
    assert.equal(r.execution.status, "DRY_RUN_NOT_ARMED");
    assert.equal(stats.eth_estimateGas <= 3 * 3, true, "only the top 3 priced candidates of each search are gas-estimated");
  });

  test("with nothing executable the best-priced row is reported and nothing is sent, even armed", async () => {
    const rpc = chainRpc({ exec: EXEC, views, sims: () => 1n });
    const provider = { getTransactionCount: async () => { throw new Error("must not be reached"); } };
    const { k } = scanKeeper({ rpc, signer: new ethers.Wallet(ethers.Wallet.createRandom().privateKey), provider });
    k.state.pools = [pWB1, pWB2, pWU, pBU];
    k.state.armed = true;
    const r = await k.scanArb(gctx(), px(k));
    assert.equal(r.opportunity.executable, false);
    assert.equal(r.execution.status, "SKIP_NOT_EXECUTABLE");
    assert.match(r.execution.reason, /NO_BID|BELOW_MIN_PROFIT|MIN_PROFIT_EXCEEDS_SIM/, "the gate that refused it is reported");
  });

  test("chooseBest separates bestExecutable from bestPriced and prices candidates concurrently", async () => {
    let inFlight = 0;
    let peak = 0;
    const rpc = {
      batch: async () => [],
      call: async (method, params) => {
        if (method === "eth_estimateGas") {
          const tx = XI.parseTransaction({ data: params[0].data });
          return ethers.toQuantity(tx.args[2] >= 100n * E18 ? 5_000_000n : 400_000n);   // the biggest size does not fit a block
        }
        inFlight += 1;
        peak = Math.max(peak, inFlight);
        await new Promise((r) => setTimeout(r, 15));
        inFlight -= 1;
        const tx = XI.parseTransaction({ data: params[0].data });
        throw insufficient(tx.args[2] / 50n);
      },
    };
    const { k } = scanKeeper({ rpc });
    const call = (amt) => ({ label: `a${amt}`, fn: "executeMorphoFlashArb", args: [rand(), W, amt * E18, { minProfit: 1n, steps: [] }], profitToken: W });
    const res = await k.chooseBest([call(1n), call(10n), call(50n), call(100n)], gctx(), px(k));
    assert.ok(peak >= 4, `the four simulations ran concurrently (peak ${peak})`);
    assert.equal(res.bestPriced.label, "a100", "the most profitable is the best priced...");
    assert.equal(res.bestPriced.executable, false);
    assert.equal(res.bestPriced.notExecutable, "GAS_TOO_HIGH");
    assert.equal(res.bestExecutable.label, "a50", "...but the best EXECUTABLE one is what gets sent");
    assert.equal(res.best, res.bestExecutable);
  });

  test("HyperLend cascade: an unprofitable largest borrower does not stop the next liquidatable one", async () => {
    const A = lc(rand());
    const Bw = lc(rand());
    const DP = lc(rand());
    const OR = lc(rand());
    const views = (to, data) => {
      if (to === lc(HYPERLEND.pool)) {
        const [u] = AAVE_POOL.decodeFunctionData("getUserAccountData", data);
        const big = lc(u) === A;
        return AAVE_POOL.encodeFunctionResult("getUserAccountData", [big ? 1_200_000_000_000n : 600_000_000_000n, big ? 1_000_000_000_000n : 500_000_000_000n, 0n, 8000n, 7500n, big ? 95n * 10n ** 16n : 97n * 10n ** 16n]);
      }
      if (to === DP) {
        const [asset] = AAVE_DATA.decodeFunctionData("getUserReserveData", data);
        const isW = lc(asset) === lc(W);
        return AAVE_DATA.encodeFunctionResult("getUserReserveData", [isW ? 200n * E18 : 0n, 0n, isW ? 0n : 5_000n * 10n ** 6n, 0n, 0n, 0n, 0n, 0n, isW]);
      }
      if (to === OR) {
        const [asset] = AAVE_ORACLE.decodeFunctionData("getAssetPrice", data);
        return AAVE_ORACLE.encodeFunctionResult("getAssetPrice", [lc(asset) === lc(W) ? 60n * 10n ** 8n : 10n ** 8n]);
      }
      return null;
    };
    const rpc = chainRpc({ exec: EXEC, views, sims: (fn, args) => (lc(args[0].borrower) === A ? 1n : 50n * 10n ** 6n) });
    const { k } = scanKeeper({ rpc, env: { APEX_MORPHO_ADDRESS: "none" } });
    k.state.pools = [pWU];
    k.state.hyperlend = { ok: true };
    k.state.borrowers = [A, Bw];
    k.state.reserves = [W, U];
    k.state.dataProvider = DP;
    k.state.oracle = OR;
    k.state.decimals.set(lc(W), 18);
    k.state.decimals.set(lc(U), 6);
    const r = await k.scanLiquidations(gctx(), px(k));
    assert.equal(r.liquidatable.length, 2);
    assert.equal(r.liquidatable[0].borrower, A, "the largest debt is tried first");
    assert.equal(r.opportunity.borrower, Bw, JSON.stringify(r.opportunity).slice(0, 400));
    assert.equal(r.opportunity.executable, true);
    assert.equal(r.opportunity.considered[0].borrower, A);
    assert.equal(r.opportunity.considered[0].status, "NOT_EXECUTABLE");
    assert.equal(r.execution.status, "DRY_RUN_NOT_ARMED");
  });

  test("Morpho cascade: an unprofitable target does not stop the next liquidatable one", async () => {
    const rpc = chainRpc({ exec: EXEC, sims: () => 0n });
    const { k } = scanKeeper({ rpc, env: { APEX_MORPHO_SCAN: "1" } });
    k.state.morphoInit = { markets: 1 };
    const market = { label: "m", id: "0x01", oracle: "market", lif: 105n * 10n ** 16n, dec: { col: 18, loan: 6 } };
    const users = [rand(), rand()];
    const mp = { loanToken: U, collateralToken: W, oracle: rand(), irm: rand(), lltv: 86n * 10n ** 16n };
    k.morpho.refresh = async () => ({ positions: 2, known: 2, atRisk: 2, liquidatableNow: 2, targets: users.map((u, i) => ({ market, pos: { user: u }, hf: 0.98 + i * 0.01, debtUsd: 10_000 - i })) });
    k.morpho.plan = async (target) => {
      const profit = target.pos.user === users[0] ? 1n : 80n * 10n ** 6n;
      return {
        calls: [{
          label: "100%/r0", fn: "executeMorphoLiquidation", args: [rand(), mp, target.pos.user, E18, 0n, { minProfit: 1n, steps: [] }], profitToken: U,
          sim: { ok: true, profit }, route: "r", seizedAssets: E18, repaidAssets: 10n ** 6n, fraction: 1,
        }],
        sizing: [],
      };
    };
    const r = await k.scanMorpho(gctx(), px(k));
    assert.equal(r.opportunity.borrower, users[1], JSON.stringify(r.opportunity).slice(0, 300));
    assert.equal(r.opportunity.executable, true);
    assert.equal(r.opportunity.considered[0].status, "NOT_EXECUTABLE");
    assert.equal(r.execution.status, "DRY_RUN_NOT_ARMED");
  });
});

// ---------------------------------------------------------------------------------------------------------------
// the send path
// ---------------------------------------------------------------------------------------------------------------
describe("pre-sign guards", () => {
  const arbCall = (amount) => ({ label: `amt${amount}`, fn: "executeMorphoFlashArb", args: [rand(), W, amount, { minProfit: 1n, steps: [] }], profitToken: W });
  const plan = (extra = {}) => ({
    ...arbCall(E18), gasEstimated: true, fits: true, floorOk: true, netUsd: 40, profitUsd: 70, hypeUsd: 50, minProfit: 10n ** 16n,
    profitRaw: E18, gasLimit: 500_000n, bid: { ok: true, perGasWei: gwei(1) }, pricedAtBlock: 16, ...extra,
  });

  function armed({ profit = E18, head = () => ({ number: 16 }), balance = 10n * E18, receipt = { status: 1, gasUsed: 300_000n, gasPrice: gwei(1.1), logs: [] }, nonce = [7, 7], env = {}, now, providerExtra = {} } = {}) {
    const sent = [];
    const provider = {
      getTransactionCount: async (_, tag) => (tag === "pending" ? nonce[0] : nonce[1]),
      getBalance: async () => (typeof balance === "function" ? balance() : balance),
      broadcastTransaction: async (raw) => { sent.push(ethers.Transaction.from(raw)); },
      getTransaction: async () => ({}),
      waitForTransaction: async () => (typeof receipt === "function" ? receipt() : receipt),
      ...providerExtra,
    };
    const signer = new ethers.Wallet(ethers.Wallet.createRandom().privateKey);
    const scanStats = {};
    const rpc = chainRpc({ exec: EXEC, block: head, sims: () => (typeof profit === "function" ? profit() : profit), stats: scanStats });
    const { k, dir } = scanKeeper({ rpc, signer, provider, env: { APEX_MAX_DAILY_GAS_HYPE: "5", ...env }, now });
    k.state.exec = { address: EXEC, from: signer.address, overrides: null, virtual: false };
    k.state.armed = true;
    return { k, dir, sent, scanStats };
  }

  test("the winner is re-simulated at latest immediately before signing; a vanished profit aborts cleanly", async () => {
    const ok = armed();
    assert.equal((await ok.k.maybeExecute(plan(), gctx(16))).status, "EXECUTED_PROFIT_CAPTURED");
    assert.equal(ok.sent.length, 1);
    const gone = armed({ profit: 10n ** 15n });                              // below the 1e16 on-chain floor now
    const r = await gone.k.maybeExecute(plan(), gctx(16));
    assert.equal(r.status, "SKIP_RESIM_PROFIT_VANISHED");
    assert.equal(gone.sent.length, 0, "nothing signed or sent");
    assert.equal(gone.k.state.breaker.consecutiveReverts, 0, "an abort is not a revert");
    assert.equal(gone.k.state.txInFlight, false);
  });

  test("a cap-pinned liquidation clamps the bid on a 1 wei rise and refuses headroom below the floor", async () => {
    const cap = gwei(500);
    const pricedBase = gwei(400);
    const liquidation = plan({
      fn: "executeAaveLiquidation",
      args: [{ flashKind: 2, flashLender: EXEC, aavePool: EXEC, collateralAsset: TOKENS.WHYPE.address,
        debtAsset: TOKENS.WHYPE.address, borrower: EXEC, debtToCover: 1n, minProfit: 1n, swapBackSteps: [] }],
      bid: { ok: true, perGasWei: cap - pricedBase },
    });
    const ticked = armed({ head: () => ({ number: 16, baseFeeWei: pricedBase + 1n }) });
    const priced = { ...gctx(16), baseFeeWei: pricedBase };
    assert.equal((await ticked.k.maybeExecute(liquidation, priced)).status, "EXECUTED_PROFIT_CAPTURED");
    assert.equal(ticked.sent[0].maxFeePerGas, cap);
    assert.equal(ticked.sent[0].maxPriorityFeePerGas, cap - pricedBase - 1n);
    const noRoom = armed({ head: () => ({ number: 16, baseFeeWei: cap - gwei(0.01) + 1n }) });
    const refused = await noRoom.k.maybeExecute(liquidation, priced);
    assert.equal(refused.status, "SKIP_GAS_CAP");
    assert.match(refused.reason, /less than the priority floor/);
    assert.equal(noRoom.sent.length, 0);
  });

  test("a glitched allMids HYPE price never throws outside a stage and never expands the daily gas cap", async () => {
    for (const HYPE of [1e-300, 0.001, 0, Number.NaN]) {
      const dir = tmp("glitch");
      const config = loadConfig({ APEX_MORPHO_SCAN: "0" });
      const k = createKeeper({ rpc: chainRpc({ views: () => null }), config, artifact: art, mids: async () => ({ HYPE, BTC: 60_000 }), stateDir: dir, borrowerCachePath: path.join(dir, "b.json"), poolsList: [] });
      k.state.exec = { address: EXEC, from: rand(), overrides: null, virtual: true };
      await k.scanOnce();                                          // 1e-300 used to throw RangeError here, outside stage()
      assert.equal(k.state.breaker.maxDailyGasWei, ethers.parseEther("12.5"), `HYPE=${HYPE}: the plain APEX_MAX_DAILY_GAS_HYPE cap`);
    }
  });

  test("a stale head (timestamp older than APEX_MAX_BLOCK_AGE_S) or a head past APEX_MAX_BLOCK_LAG drops the send", async () => {
    const stale = armed({ head: () => ({ number: 16, timestamp: Math.floor(Date.now() / 1000) - 30 }) });
    assert.equal((await stale.k.maybeExecute(plan(), gctx(16))).status, "SKIP_STALE_BLOCK");
    const moved = armed({ head: () => ({ number: 19 }) });
    const r = await moved.k.maybeExecute(plan(), gctx(16));
    assert.equal(r.status, "SKIP_BLOCK_MOVED");
    assert.equal(r.head, 19);
    assert.equal(stale.sent.length + moved.sent.length, 0);
    const lagOk = armed({ head: () => ({ number: 18 }) });
    assert.equal((await lagOk.k.maybeExecute(plan(), gctx(16))).status, "EXECUTED_PROFIT_CAPTURED", "within the 2-block lag");
  });

  test("the operator HYPE floor is a hard halt; a send that would cross it is skipped", async () => {
    const low = armed({ balance: (10n * E18) / 100n });                      // 0.1 HYPE < 0.50
    const r = await low.k.maybeExecute(plan(), gctx(16));
    assert.equal(r.status, "HALT_OPERATOR_HYPE_FLOOR");
    assert.ok(fs.existsSync(path.join(low.dir, "HALT")));
    assert.equal(low.k.state.breaker.canBroadcast().ok, false);
    assert.equal(low.sent.length, 0);
    const edge = armed({ balance: E18 / 2n + 10n ** 12n });         // floor + 0.000001 HYPE < floor + worst case
    assert.equal((await edge.k.maybeExecute(plan(), gctx(16))).status, "SKIP_OPERATOR_HYPE_LOW");
    assert.equal(edge.k.state.breaker.canBroadcast().ok, true, "skipped, not halted");
  });

  test("a HALT created while the pre-send reads are in flight still stops the send", async () => {
    const h = armed({ balance: () => { fs.writeFileSync(path.join(h.dir, "HALT"), "owner stop"); return 10n * E18; } });
    const r = await h.k.maybeExecute(plan(), gctx(16));
    assert.equal(r.status, "BREAKER_BLOCKED");
    assert.match(r.reason, /owner stop/);
    assert.equal(h.sent.length, 0);
  });

  test("review fix 5: a head BEHIND the pricing block (a lagging or different node) is dropped as SKIP_BLOCK_MOVED", async () => {
    const behind = armed({ head: () => ({ number: 15 }) });
    const r = await behind.k.maybeExecute(plan(), gctx(16));
    assert.equal(r.status, "SKIP_BLOCK_MOVED");
    assert.equal(r.head, 15);
    assert.equal(behind.sent.length, 0);
  });

  test("review fix 5: the pre-sign head and re-simulation come from the broadcasting endpoint, not the scan RPC", async () => {
    const provStats = {};
    const provRpc = chainRpc({ exec: EXEC, block: () => ({ number: 16 }), sims: () => 10n ** 15n, stats: provStats });   // profit gone HERE
    const via = armed({ profit: E18, providerExtra: { send: (m, p) => provRpc.call(m, p) } });                              // the scan RPC still shows it
    const r = await via.k.maybeExecute(plan(), gctx(16));
    assert.equal(r.status, "SKIP_RESIM_PROFIT_VANISHED", "the broadcast endpoint's state decides");
    assert.equal(provStats.eth_getBlockByNumber, 1);
    assert.equal(provStats.sims, 1);
    assert.equal(via.scanStats.eth_getBlockByNumber, undefined, "the scan RPC was not asked for the pre-sign head");
    assert.equal(via.scanStats.sims, undefined, "nor for the pre-sign re-simulation");
    assert.equal(via.sent.length, 0);
  });

  test("review fix 6: a failed broadcast whose lookup ALSO fails is an AMBIGUOUS_SEND hard halt; a lookup that answers 'unknown' is a plain failed send", async () => {
    const amb = armed({
      providerExtra: {
        broadcastTransaction: async () => { throw new Error("socket hang up"); },
        getTransaction: async () => { throw new Error("lookup timed out https://n.example/KEY9"); },
      },
    });
    const r = await amb.k.maybeExecute(plan(), gctx(16));
    assert.equal(r.status, "AMBIGUOUS_SEND");
    assert.ok(r.txHash);
    assert.ok(!r.reason.includes("KEY9"), "redacted");
    assert.ok(fs.existsSync(path.join(amb.dir, "HALT")), "hard halt");
    assert.match(amb.k.state.breaker.canBroadcast().reason, /HALT file/);
    const unknown = armed({
      providerExtra: {
        broadcastTransaction: async () => { throw new Error("nonce too low"); },
        getTransaction: async () => null,
      },
    });
    assert.equal((await unknown.k.maybeExecute(plan(), gctx(16))).status, "BROADCAST_ERROR");
    assert.equal(fs.existsSync(path.join(unknown.dir, "HALT")), false, "not a halt: counted in the revert streak");
    assert.equal(unknown.k.state.breaker.consecutiveReverts, 1);
  });

  test("a pending nonce still trips the breaker", async () => {
    const p = armed({ nonce: [8, 7] });
    assert.equal((await p.k.maybeExecute(plan(), gctx(16))).status, "SKIP_PENDING_NONCE");
    assert.match(p.k.state.breaker.canBroadcast().reason, /pending transaction/);
  });

  test("concurrent stages can never both send: the in-flight slot is claimed before the first await", async () => {
    const two = armed();
    const [a, b] = await Promise.all([two.k.maybeExecute(plan(), null), two.k.maybeExecute(plan(), null)]);
    assert.deepEqual([a.status, b.status].sort(), ["EXECUTED_PROFIT_CAPTURED", "SKIP_TX_IN_FLIGHT"]);
    assert.equal(two.sent.length, 1);
  });

  test("five cheap on-chain reverts through the real send path pause, never halt; a costly revert storm halts", async () => {
    const t = { v: Date.parse("2026-11-30T05:00:00Z") };
    let receipt = { status: 0, gasUsed: 40_000n, gasPrice: gwei(1.1), logs: [] };   // ~$0.0022 each at $50
    const s = armed({ now: () => t.v, head: () => ({ number: 16, timestamp: Math.floor(t.v / 1000) }), receipt: () => receipt });
    const statuses = [];
    for (let i = 0; i < 5; i++) {
      if (i === 3) t.v += 61_000;                                            // the 60 s pause after 3 in a row
      statuses.push((await s.k.maybeExecute(plan(), gctx(16))).status);
    }
    assert.deepEqual(statuses, Array(5).fill("TX_REVERTED_ONCHAIN"));
    assert.equal(fs.existsSync(path.join(s.dir, "HALT")), false, "no self-halt");
    t.v += 61_000;
    assert.equal(s.k.state.breaker.canBroadcast().ok, true);
    s.k.state.breaker.record({ status: "TX_REVERTED_ONCHAIN", gasWei: ethers.parseEther("1.4"), hypeUsd: 50 }); // $70 burned
    assert.ok(!fs.existsSync(path.join(s.dir, "HALT")), "one loss below the $75 rolling cap stays recoverable");
    t.v += 61_000;
    receipt = { status: 0, gasUsed: 480_000n, gasPrice: gwei(250), logs: [] };   // $6 crosses the $75 rolling cap
    assert.equal((await s.k.maybeExecute(plan({ bid: { ok: true, perGasWei: gwei(1) } }), gctx(16))).status, "TX_REVERTED_ONCHAIN");
    assert.ok(fs.existsSync(path.join(s.dir, "HALT")), "the rolling revert-gas budget halts");
    assert.equal((await s.k.maybeExecute(plan(), gctx(16))).status, "BREAKER_BLOCKED");
  });
});

// ---------------------------------------------------------------------------------------------------------------
// startup checks
// ---------------------------------------------------------------------------------------------------------------
describe("startup checks", () => {
  const operator = new ethers.Wallet(ethers.Wallet.createRandom().privateKey);
  const treasury = rand();
  const X = rand();
  function initKeeper({ bigBlocks = false, onchainTreasury = treasury, env = {}, pool = HYPERLEND.pool } = {}) {
    const rpc = {
      async call(method, params) {
        if (method === "eth_getCode") return art.deployedBytecode;
        if (method === "eth_usingBigBlocks") {
          if (bigBlocks instanceof Error) throw bigBlocks;
          return bigBlocks;
        }
        if (method === "eth_call") {
          const fn = XI.parseTransaction({ data: params[0].data }).name;
          const v = { operator: operator.address, paused: false, treasury: onchainTreasury }[fn];
          return XI.encodeFunctionResult(fn, [v]);
        }
        throw new Error(`unexpected ${method}`);
      },
      async batch(reqs) {
        return reqs.map(([, p]) => (lc(p[0].to) === lc(HYPERLEND.addressesProvider) && pool ? { ok: true, result: PROVIDER_IFACE.encodeFunctionResult("getPool", [pool]) } : { ok: false, error: {} }));
      },
    };
    // Wave 67 D4: arming needs an explicit cap; this fixture's value is a test number, not a recommendation
    const config = loadConfig({ APEX_EXECUTOR_ADDRESS: X, APEX_MEV_LIVE_ARMED: "1", APEX_MORPHO_ADDRESS: "none", APEX_TREASURY_ADDRESS: treasury, APEX_MAX_GAS_GWEI: "7", ...env });
    const dir = tmp("init");
    return createKeeper({ rpc, config, artifact: art, signer: operator, mids: async () => ({}), stateDir: dir, borrowerCachePath: path.join(dir, "b.json"), poolsList: [] });
  }

  test("armed: the operator must not be on big blocks (eth_usingBigBlocks); unsupported or unknown answers fail closed", async () => {
    const ok = await initKeeper().init();
    assert.equal(ok.armed, true);
    assert.deepEqual(ok.bigBlocks, { checked: true, usingBigBlocks: false });
    assert.equal(ok.hyperlend.ok, true);
    assert.equal(ok.treasuryChecked, true);
    await assert.rejects(initKeeper({ bigBlocks: true }).init(), (e) => /BIG blocks/.test(e.message) && /APEX_DEPLOY_ARMED=1 node mev_bot\/hl_big_blocks\.mjs --off --broadcast/.test(e.message));
    await assert.rejects(initKeeper({ bigBlocks: Object.assign(new Error("Method not found"), { code: -32601 }) }).init(), /refusing to arm/);
    await assert.rejects(initKeeper({ bigBlocks: Object.assign(new Error("ECONNRESET https://n.example/KEY123"), { transport: true }) }).init(), (e) => /refusing to arm/.test(e.message) && !e.message.includes("KEY123"));
    await assert.rejects(initKeeper({ bigBlocks: "0x1" }).init(), /refusing to arm/);
  });

  test("Wave 67 D4 (R-073): an UNSET APEX_MAX_GAS_GWEI refuses to arm (no silent 500); set, the cap that runs is reported", async () => {
    await assert.rejects(initKeeper({ env: { APEX_MAX_GAS_GWEI: "" } }).init(), (e) => /refusing to arm: GAS_CAP_UNSET/.test(e.message));
    assert.throws(() => initKeeper({ env: { APEX_MAX_GAS_GWEI: "   " } }), /APEX_MAX_GAS_GWEI/, "whitespace is not a cap (fails at config)");
    const dry = await initKeeper({ env: { APEX_MAX_GAS_GWEI: "", APEX_MEV_LIVE_ARMED: "0" } }).init();
    assert.equal(dry.armed, false, "a dry run still starts");
    assert.deepEqual([dry.gasCap.gwei, dry.gasCap.set], [500, false]);
    assert.match(dry.gasCap.line, /UNSET: dry-run pricing at 500 gwei; arming is refused/);
    const ok = await initKeeper({ env: { APEX_MAX_GAS_GWEI: "3.5" } }).init();
    assert.equal(ok.armed, true);
    assert.deepEqual([ok.gasCap.gwei, ok.gasCap.set, ok.gasCap.line], [3.5, true, "gas cap APEX_MAX_GAS_GWEI=3.5 gwei (set by the owner)"]);
  });

  test("the executor's treasury must equal APEX_TREASURY_ADDRESS (armed or not); HyperLend's pool must match its provider", async () => {
    await assert.rejects(initKeeper({ onchainTreasury: rand() }).init(), /treasury/);
    await assert.rejects(initKeeper({ onchainTreasury: rand(), env: { APEX_MEV_LIVE_ARMED: "0" } }).init(), /treasury/);
    const noTreasuryConfigured = await initKeeper({ onchainTreasury: rand(), env: { APEX_TREASURY_ADDRESS: "" } }).init();
    assert.equal(noTreasuryConfigured.treasuryChecked, false);
    await assert.rejects(initKeeper({ pool: rand() }).init(), /POOL_MISMATCH/);
    const unreadable = await initKeeper({ pool: null }).init();
    assert.equal(unreadable.hyperlend.ok, false, "unreadable: HyperLend liquidations stay off, the rest runs");
  });
});

// ---------------------------------------------------------------------------------------------------------------
// tiered HyperLend reads and the background index
// ---------------------------------------------------------------------------------------------------------------
describe("tiered HyperLend reads and the background borrower index", () => {
  test("at-risk borrowers (HF < 1.15) are read every scan, the rest only on the periodic full read", async () => {
    const hf = new Map();
    const reads = [];
    const views = (to, data) => {
      if (to !== lc(HYPERLEND.pool)) return null;
      const [u] = AAVE_POOL.decodeFunctionData("getUserAccountData", data);
      reads.push(lc(u));
      return AAVE_POOL.encodeFunctionResult("getUserAccountData", [10n ** 12n, 10n ** 11n, 0n, 8000n, 7500n, hf.get(lc(u))]);
    };
    let t = 1_000_000;
    const { k } = scanKeeper({ rpc: chainRpc({ views }), now: () => t });
    k.state.hyperlend = { ok: true };
    const [safe, risky, far, late] = [lc(rand()), lc(rand()), lc(rand()), lc(rand())];
    hf.set(safe, 15n * 10n ** 17n).set(risky, 110n * 10n ** 16n).set(far, 2n * E18).set(late, 2n * E18);
    k.state.borrowers = [safe, risky, far];
    const r1 = await k.scanLiquidations(gctx(), px(k));
    assert.equal(r1.tier.full, true);
    assert.equal(reads.length, 3);
    reads.length = 0;
    t += 1_000;
    const r2 = await k.scanLiquidations(gctx(), px(k));
    assert.equal(r2.tier.full, false);
    assert.deepEqual(reads, [risky], "only the at-risk borrower is re-read");
    assert.equal(r2.activeBorrowers, 3, "the others keep their last reading");
    reads.length = 0;
    k.state.borrowers.push(late);
    t += 1_000;
    await k.scanLiquidations(gctx(), px(k));
    assert.deepEqual(reads.sort(), [risky, late].sort(), "a new borrower is read at once");
    reads.length = 0;
    t += 61_000;
    assert.equal((await k.scanLiquidations(gctx(), px(k))).tier.full, true);
    assert.equal(reads.length, 4);
  });

  test("the Borrow-log index runs in the background: a scan never waits for it, and its result merges into the live list", async () => {
    let release;
    const gate = new Promise((r) => { release = r; });
    const borrower = lc(rand());
    const pruned = lc(rand());
    const rpc = {
      batch: async () => [],
      call: async (method) => {
        if (method === "eth_getLogs") {
          await gate;
          return [{ topics: ["0x", "0x", ethers.zeroPadValue(borrower, 32)] }];
        }
        if (method === "eth_getCode") return "0x";
        throw new Error(`unexpected ${method}`);
      },
    };
    const { k } = scanKeeper({ rpc, env: { APEX_LOG_CHUNK_BLOCKS: "1000" } });
    k.state.hyperlend = { ok: true };
    k.state.borrowers = [pruned];
    k.state.lastBlockIndexed = 999;
    assert.equal(k.kickBorrowerIndex(1000), true);
    assert.equal(k.kickBorrowerIndex(1000), false, "one index at a time");
    const scan = await Promise.race([k.scanLiquidations(gctx(), px(k)).then(() => "scanned"), new Promise((r) => setTimeout(() => r("blocked"), 500))]);
    assert.equal(scan, "scanned", "the scan finished while the index was still waiting on eth_getLogs");
    k.state.borrowers = [];                                                  // pruned by a scan meanwhile
    release();
    await k.state.borrowerIndexing;
    assert.deepEqual(k.state.borrowers, [borrower], "new borrowers merge in; a pruned one is not resurrected by a stale copy");
    assert.equal(k.state.lastBorrowerIndex.indexed, true);
  });
});

// ---------------------------------------------------------------------------------------------------------------
// telemetry redaction, shipped defaults and the VPS script
// ---------------------------------------------------------------------------------------------------------------
describe("telemetry and shipped files", () => {
  test("ws_events.jsonl and keeper_status.json never carry an RPC key, even from a scanner error string", async () => {
    const secretUrl = "https://user:hunter2@hyperliquid-mainnet.core.chainstack.com/SECRETKEY0123456789/evm?apikey=QSECRET";
    const rpc = chainRpc({ views: () => null });
    const { k, dir } = scanKeeper({ rpc, env: { APEX_MORPHO_SCAN: "1" } });
    k.state.morphoInit = { markets: 1 };
    k.morpho.refresh = async () => ({ positions: 0, known: 0, atRisk: 0, liquidatableNow: 0, targets: [], index: { error: `eth_getLogs failed at ${secretUrl}` } });
    k.morpho.status = () => ({ lastError: `connect ECONNREFUSED ${secretUrl}` });
    const ev = await k.scanOnce();
    assert.ok(ev.morphoScan.index.error.includes("SECRETKEY"), "the in-memory event is the raw scanner output...");
    const events = fs.readFileSync(path.join(dir, "ws_events.jsonl"), "utf-8");
    const status = fs.readFileSync(path.join(dir, "keeper_status.json"), "utf-8");
    for (const text of [events, status]) {
      for (const s of ["SECRETKEY", "QSECRET", "hunter2"]) assert.ok(!text.includes(s), `${s} leaked`);
      assert.ok(text.includes("https://hyperliquid-mainnet.core.chainstack.com/***"));
    }
    JSON.parse(events.trim().split("\n").pop());
    JSON.parse(status);
    assert.equal(JSON.parse(status).kitVersion, 2.2);
  });

  test("env.example ships disarmed and documents every v2.2 setting", () => {
    const env = fs.readFileSync(path.join(KIT, "env.example"), "utf-8");
    assert.match(env, /^APEX_DEPLOY_ARMED=0$/m);
    assert.match(env, /^APEX_MEV_LIVE_ARMED=0$/m);
    for (const k of ["APEX_HYPEREVM_RPC_URLS", "APEX_MAX_ROLLING_REVERT_GAS_USD", "APEX_REVERT_WINDOW_S", "APEX_REVERT_COOLDOWN_S", "APEX_MIN_OPERATOR_HYPE",
      "APEX_MAX_BLOCK_AGE_S", "APEX_MAX_BLOCK_LAG", "APEX_LIQ_AT_RISK_HF", "APEX_LIQ_FULL_EVERY_MS", "APEX_SIM_CONCURRENCY", "APEX_MULTICALL_CHUNK"]) {
      assert.match(env, new RegExp(`^${k}=`, "m"), `${k} is documented`);
    }
    const parsed = Object.fromEntries(env.split(/\r?\n/).filter((l) => /^[A-Z0-9_]+=/.test(l)).map((l) => [l.slice(0, l.indexOf("=")), l.slice(l.indexOf("=") + 1)]));
    const c = loadConfig(parsed);
    assert.equal(c.liveArmed, false, "the template itself loads, disarmed");
    assert.equal(c.maxRollingRevertGasUsd, 75);
  });

  test("setup_tokyo_vps.sh is hardened: strict mode, umask, no root run, no curl|bash, pinned Node hash, 600 .env, firewall, sshd", () => {
    const sh = fs.readFileSync(path.join(KIT, "setup_tokyo_vps.sh"), "utf-8");
    for (const must of [/^set -euo pipefail$/m, /^umask 077$/m, /install -m 600/, /ufw default deny incoming/, /ufw allow in on tailscale0 to any port 22 proto tcp/,
      /PasswordAuthentication no/, /PermitRootLogin no/, /unattended-upgrades/, /chmod 700 "\$HOME\/\.pm2"/, /sha256sum -c/, /sshd -t/,
      /cdeb8670a0c81f51b4dc4ac61919f9b1ad917b304bf8221eb939570663d240f8/, /2babb9eb5264860d540849f4b064a6fbdebcdc323657d9d382ce23d313fd5e09/]) {
      assert.match(sh, must, String(must));
    }
    assert.doesNotMatch(sh, /curl[^\n|]*\|\s*(sudo\s+(-E\s+)?)?(ba)?sh\b/, "no piping a download into a shell");
    assert.doesNotMatch(sh, /deb\.nodesource\.com/);
    assert.match(sh, /EUID/, "refuses to run the app setup as root");
  });

  test("review fix 3: VPS script survives sudo env_reset, cloud forced-command keys and ufw ordering; LF only", () => {
    const sh = fs.readFileSync(path.join(KIT, "setup_tokyo_vps.sh"), "utf-8");
    assert.ok(!sh.includes("\r"), "LF line endings only");
    assert.match(sh, /sudo --preserve-env=SSH_CONNECTION bash/, "tells the operator to keep SSH_CONNECTION through sudo");
    assert.match(sh, /--console\) CONSOLE_ASSERTED=1/, "an explicit --console for the out-of-band console");
    assert.match(sh, /\/dev\/tty\[0-9\]\*\|\/dev\/ttyS\*\|\/dev\/hvc\*\) return 0/, "only a real console tty counts as local");
    assert.match(sh, /who -m/, "a pseudo-terminal is placed by its login peer");
    assert.doesNotMatch(sh, /\[ -z "\$client" \] && return 0/, "an empty SSH_CONNECTION is never taken for the console");
    assert.match(sh, /grep -v 'command="'/, "forced-command authorized_keys lines are dropped");
    assert.match(sh, /SUDO_USER/, "the invoking admin's keys are preferred over root's");
    const allow = sh.indexOf("ufw allow in on tailscale0 to any port 22 proto tcp");
    const del = sh.indexOf("ufw delete allow OpenSSH");
    assert.ok(allow > 0 && del > allow, "the tailnet SSH rule is added before any public SSH rule is deleted");
    assert.match(sh, /prefix -g\)\/bin\/pm2/, "pm2 is linked from the Node.js actually installed");
    assert.doesNotMatch(sh, /ln -sf \/opt\/node\/current\/bin\/pm2/);
  });
});
