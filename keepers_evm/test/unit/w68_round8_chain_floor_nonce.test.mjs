/**
 * W68 round 8 (lane-b, PR #755 cross-vendor review at f6f99263) — shared EVM live signer.
 *   P1-1 (a) R7-1b  an endpoint silent at session open (or back from an outage routed to another chain) was used for
 *                   the head fallback with no eth_chainId check: an Ethereum plan was simulated, estimated and signed
 *                   against a Base endpoint's 28,000,000 head (4 bundles) and journalled maxBlockNumber 28,000,002.
 *                   Now every read endpoint must prove its chain id before its first use and again after it fails.
 *        (b) R7-1a  the head ratchet moved BEFORE simulation and never decayed: one bogus 28,000,000 head (simulation
 *                   reverted, nothing signed) refused every honest plan forever. (c) R7-3 on a load-balanced URL a
 *                   reverting plan ratcheted to backend A's block and the next plan on backend B, one behind, was
 *                   refused. The floor now moves only once a transaction is journalled and lapses after maxHeadAgeMs.
 *        (d) a relays record whose maxBlockNumber the head never passes expires after dropAfterMs when no endpoint
 *                   knows the transaction and no receipt exists anywhere (a bogus maxBlockNumber can't wedge sends).
 *   P1-2 (a) R7-2a  a head stamped 2 h in the future (on 2-hour-old state) was signed: now HEAD_AHEAD_OF_CLOCK past 30 s.
 *        (b) R7-2b  the harness stamped every head 1_800_000_000 (2027-01-15T08:00Z): from 08:00:30Z every test without
 *                   an injected clock would fail STALE_HEAD. The mock now stamps heads from its clock.
 *   P2-3  R7-5     the nonce reads were unpinned: a -32005 on rpc1 failed over to a 2-hour-stale rpc2 (nonce 4 signed,
 *                   5 next) -> UNKNOWN_OUTCOME charged, FOREIGN_NONCE. The committed nonce is now read pinned to the
 *                   simulation block starting at the head endpoint; any error answer there is final (nothing signed).
 *   R7-4  a head with no hash degraded the simulation pin to a block number, and eth_estimateGas (by number) failed
 *         over to a same-number fork: now a 32-byte head hash is required and an estimate answered by another endpoint
 *         is used only if that endpoint's block at that number has the accepted hash.
 * Healthy path: one eth_getBlockByNumber per plan and no eth_chainId after session open.
 * Offline: in-memory fetch and the live harness mock chain. No network, no real key, no real send.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";

import * as S from "../../evm_live_signer.mjs";
import { GWEI, RPC_URL, SEQUENCER_URL, armedEnv, createMockEvm, headHashOf, tempDir, word, wordAddr, writeKeyFile } from "./live_harness.mjs";

const A = (n) => `0x${BigInt(n).toString(16).padStart(40, "0")}`;
const T0 = 1_796_600_000_000; // 2026-12-07, the session clock
const TS0 = BigInt(T0 / 1_000);
const TARGET = A(0x9001);
const CALLS = { TESTBOT_ALLOWED_CALLS_JSON: JSON.stringify([{ to: TARGET, selector: S.POLICY_SELECTORS.pegKeeperUpdate, maxValueWei: "0" }]) };
const SPEC = { botId: "testbot", prefix: "TESTBOT", armedKey: "TESTBOT_LIVE_ARMED", defaultChainIds: [1], requiresV3: () => false };
const URL1 = "https://rpc1.live.invalid/v2/K1";
const URL2 = "https://rpc2.live.invalid/v2/K2";
const URL3 = "https://rpc3.live.invalid/v2/K3";
const H1 = "rpc1.live.invalid";
const H2 = "rpc2.live.invalid";
const H3 = "rpc3.live.invalid";
const DOWN = Symbol("down");

/** A head answer: { number, hash, baseFeePerGas, timestamp } (hash: false omits it). */
const headOf = (n, tsS, { hash = headHashOf(n), baseFee = 10n * GWEI } = {}) => ({
  result: { number: S.toQuantity(n), ...(hash ? { hash } : {}), baseFeePerGas: S.toQuantity(baseFee), timestamp: S.toQuantity(tsS) },
});

/**
 * hosts[host](body) -> DOWN (HTTP 503) | a JSON-RPC payload ({ result } / { error }) | null (the mock chain answers).
 * Every request to a modelled host is logged as { host, method, params }.
 */
function endpoints(mock, hosts) {
  const asked = [];
  const fetchImpl = async (url, init) => {
    const host = new URL(url).host;
    const h = hosts[host];
    if (!h) return mock.fetchImpl(url, init);
    const body = JSON.parse(init.body);
    asked.push({ host, method: body.method, params: body.params });
    const a = h(body);
    if (a === DOWN) return { ok: false, status: 503, text: async () => "upstream down" };
    if (a) return { ok: true, status: 200, text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, ...a }) };
    return mock.fetchImpl(RPC_URL, init);
  };
  const count = (host, method) => asked.filter((x) => x.host === host && x.method === method).length;
  return { fetchImpl, asked, count };
}

async function withSession({ mock, fetchImpl, urls, now, extra = {}, dir = null, breaker }, fn) {
  const own = dir === null;
  const d = dir ?? tempDir("apex-w68-r8-");
  try {
    const chainId = mock.state.chainId;
    const seq = chainId !== 1 ? { [`TESTBOT_SUBMIT_MODE_${chainId}`]: "sequencer", [`TESTBOT_SEQUENCER_URLS_${chainId}`]: SEQUENCER_URL } : {};
    const keyFile = fs.existsSync(path.join(d, "operator.key")) ? path.join(d, "operator.key") : writeKeyFile(d);
    const env = armedEnv("TESTBOT", { keyFile, chainId, extra: { ...CALLS, ...seq, ...(urls ? { [`TESTBOT_LIVE_RPC_URLS_${chainId}`]: urls.join(",") } : {}), ...extra } });
    const config = S.resolveLiveArming(env, { ...SPEC, defaultChainIds: [chainId] }).config;
    const session = await S.openEvmLiveSession({
      config, env, stateDir: path.join(d, "state"),
      deps: { fetchImpl, lockDir: path.join(d, "locks"), haltFiles: [], ...(now ? { now } : {}), ...(breaker ? { breaker } : {}) },
    });
    try {
      return await fn(session, config);
    } finally {
      session.close();
    }
  } finally {
    if (own) fs.rmSync(d, { recursive: true, force: true });
  }
}

const plan = (mock, over = {}) => ({
  id: "p", source: "test", chainId: mock.state.chainId, kind: "EOA", to: TARGET,
  data: `${S.POLICY_SELECTORS.pegKeeperUpdate}${wordAddr(mock.signer.address)}`, value: 0n, expectedProfitWei: 10n ** 16n, ...over,
});
const sentCount = (mock) => mock.state.sequencerLog.length + new Set(mock.bundleTxs()).size;
const okMock = (over = {}) => createMockEvm({ onCall: () => ({ result: `0x${word(1n)}` }), ...over });

// ---------------------------------------------------------------------------------------------------------------
// P1-1 (a): chain-id verification of every read endpoint
// ---------------------------------------------------------------------------------------------------------------
test("R7-1b: an endpoint silent at open that comes back on another chain never serves a head, a fallback or a simulation (before: BROADCAST against Base, 4 bundles)", async () => {
  let t = T0;
  const mock = okMock({ now: () => t });
  let phase = "open";
  const ep = endpoints(mock, {
    // honest Ethereum, but its last block is 31 s old (two missed slots): the head is refused and the others are asked
    [H1]: (b) => (b.method === "eth_getBlockByNumber" ? headOf(20_000_000n, BigInt(Math.floor(t / 1000)) - 31n) : null),
    // 503 at session open; afterwards routed to Base: chain id 8453, a fresh 28,000,000 head, empty code, 25k gas
    [H2]: (b) => {
      if (phase === "open") return DOWN;
      if (b.method === "eth_chainId") return { result: "0x2105" };
      if (b.method === "eth_getBlockByNumber") return headOf(28_000_000n, BigInt(Math.floor(t / 1000)), { baseFee: 5_000_000n });
      if (b.method === "eth_estimateGas") return { result: S.toQuantity(25_000n) };
      if (b.method === "eth_call") return { result: "0x" };
      return { result: "0x0" };
    },
  });
  await withSession({ mock, fetchImpl: ep.fetchImpl, urls: [URL1, URL2], now: () => t }, async (session) => {
    phase = "live";
    t += 31_000;
    const r = await session.executeOne(plan(mock));
    assert.equal(r.outcome, "STALE_HEAD", JSON.stringify(r));
    assert.match(r.reason, /^HEAD_TOO_OLD: block 20000000/);
    assert.equal(sentCount(mock), 0, "nothing bundled");
    assert.equal(session.journal(1).record(), null, "nothing journalled (no bogus maxBlockNumber on disk)");
    const asked2 = ep.asked.filter((x) => x.host === H2).map((x) => x.method);
    assert.ok(asked2.includes("eth_chainId"), "rpc2 had to prove its chain first");
    for (const m of ["eth_getBlockByNumber", "eth_call", "eth_estimateGas", "eth_getTransactionCount"]) {
      assert.equal(asked2.includes(m), false, `the Base endpoint was never asked ${m}`);
    }
  });
});

test("an endpoint silent at open but on the right chain is verified once on first use, then serves the fallback head; no eth_chainId after that", async () => {
  let t = T0;
  const mock = okMock({ now: () => t });
  let open = true;
  let stale1 = true;
  const ep = endpoints(mock, {
    [H1]: (b) => (b.method === "eth_getBlockByNumber" ? headOf(20_000_000n, BigInt(Math.floor(t / 1000)) - (stale1 ? 40n : 0n)) : null),
    [H2]: () => (open ? DOWN : null),
  });
  await withSession({ mock, fetchImpl: ep.fetchImpl, urls: [URL1, URL2], now: () => t }, async (session) => {
    open = false;
    const before = ep.count(H2, "eth_chainId");
    const r = await session.executeOne(plan(mock, { id: "a" }));
    assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
    assert.equal(ep.count(H2, "eth_chainId") - before, 1, "one lazy chain-id check");
    mock.mine(r.txHash);
    stale1 = false;
    t += 1_000;
    const c1 = ep.count(H1, "eth_chainId");
    const c2 = ep.count(H2, "eth_chainId");
    const r2 = await session.executeOne(plan(mock, { id: "b" }));
    assert.equal(r2.outcome, "BROADCAST", JSON.stringify(r2));
    assert.equal(ep.count(H1, "eth_chainId") + ep.count(H2, "eth_chainId"), c1 + c2, "verified endpoints are not checked again");
  });
});

test("createLiveReadRpc { chainId }: a verified endpoint that fails is checked again before its next use; another chain id is never read", async () => {
  let downB = false;
  let chainB = "0x1";
  const asked = [];
  const fetchImpl = async (url, init) => {
    const host = new URL(url).host;
    const body = JSON.parse(init.body);
    asked.push(`${host}:${body.method}`);
    if (host === "a.live.invalid") return { ok: false, status: 503, text: async () => "down" };
    if (downB) return { ok: false, status: 503, text: async () => "down" };
    const result = body.method === "eth_chainId" ? chainB : "0xb";
    return { ok: true, status: 200, text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, result }) };
  };
  const rpc = S.createLiveReadRpc(["https://a.live.invalid/x", "https://b.live.invalid/x"], { fetchImpl, chainId: 1 });
  assert.equal(await rpc.call("eth_blockNumber", []), "0xb");
  assert.deepEqual(asked.filter((x) => x.startsWith("b.")), ["b.live.invalid:eth_chainId", "b.live.invalid:eth_blockNumber"]);
  assert.equal(rpc.isVerified(1), true);
  asked.length = 0;
  assert.equal(await rpc.call("eth_blockNumber", [], { start: 1 }), "0xb");
  assert.deepEqual(asked, ["b.live.invalid:eth_blockNumber"], "verified: no second chain-id read");
  downB = true;
  await assert.rejects(rpc.call("eth_blockNumber", [], { start: 1 }));
  assert.equal(rpc.isVerified(1), false, "a transport failure drops the verification");
  downB = false;
  chainB = "0x2105";
  asked.length = 0;
  await assert.rejects(rpc.callAt(1, "eth_blockNumber", []), (e) => e.code === "WRONG_CHAIN");
  await assert.rejects(rpc.call("eth_blockNumber", [], { start: 1 }));
  assert.equal(asked.filter((x) => x === "b.live.invalid:eth_blockNumber").length, 0, "the misrouted endpoint is never read");
});

test("session open still refuses an endpoint that answers another chain id (WRONG_CHAIN) and a chain where none answers", async () => {
  const mock = okMock();
  const wrong = endpoints(mock, { [H2]: (b) => (b.method === "eth_chainId" ? { result: "0xa" } : null) });
  await assert.rejects(withSession({ mock, fetchImpl: wrong.fetchImpl, urls: [RPC_URL, URL2] }, async () => {}), /WRONG_CHAIN/);
  const none = endpoints(mock, { [H1]: () => DOWN, [H2]: () => DOWN });
  await assert.rejects(withSession({ mock, fetchImpl: none.fetchImpl, urls: [URL1, URL2] }, async () => {}), /RPC_UNAVAILABLE/);
});

// ---------------------------------------------------------------------------------------------------------------
// P1-1 (b)(c): the head floor moves only on a signed transaction and lapses
// ---------------------------------------------------------------------------------------------------------------
test("R7-1a: a bogus 28,000,000 head whose simulation reverted (nothing signed) no longer wedges the chain (before: HEAD_REGRESSED for 30 days)", async () => {
  let t = T0;
  const mock = okMock({ now: () => t });
  let rpc1Down = true;
  let poison = true;
  const honest = () => 20_000_000n + BigInt(Math.floor((t - T0) / 12_000));
  const ts = () => BigInt(Math.floor(t / 1000));
  const ep = endpoints(mock, {
    [H1]: (b) => (rpc1Down && b.method !== "eth_chainId" ? DOWN : b.method === "eth_getBlockByNumber" ? headOf(honest(), ts()) : null),
    [H2]: (b) => {
      if (b.method === "eth_getBlockByNumber") return headOf(poison ? 28_000_000n : honest(), ts());
      if (b.method === "eth_call" && poison) return { error: { code: 3, message: "execution reverted", data: "0x" } };
      return null;
    },
    [H3]: (b) => (b.method === "eth_getBlockByNumber" ? headOf(honest(), ts()) : null),
  });
  await withSession({ mock, fetchImpl: ep.fetchImpl, urls: [URL1, URL2, URL3], now: () => t, extra: { TESTBOT_SUBMIT_MODE_1: "sequencer", TESTBOT_SEQUENCER_URLS_1: SEQUENCER_URL } }, async (session) => {
    const p0 = await session.executeOne(plan(mock, { id: "during-blip" }));
    assert.equal(p0.outcome, "SIMULATION_FAILED", JSON.stringify(p0));
    rpc1Down = false;
    poison = false;
    t += 12_000;
    const r = await session.executeOne(plan(mock, { id: "after-12s" }));
    assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
    assert.equal(sentCount(mock), 1);
  });
});

test("R7-3: on a load-balanced URL a reverting plan at backend A's block does not refuse the next plan on backend B one block behind (before: HEAD_REGRESSED)", async () => {
  const mock = createMockEvm({ chainId: 42161, baseFeeWei: GWEI / 100n, now: () => T0, onCall: ({ data }) => (String(data).endsWith("0001") ? { revert: "0x" } : { result: `0x${word(1n)}` }) });
  let n = 0;
  const ep = endpoints(mock, {
    [H1]: (b) => (b.method === "eth_getBlockByNumber" ? headOf((n += 1) === 1 ? 300_000_100n : 300_000_099n, TS0, { baseFee: GWEI / 100n }) : null),
  });
  const extra = { TESTBOT_ALLOWED_CALLS_JSON: JSON.stringify([{ to: TARGET, selector: "0x12345678", maxValueWei: "0" }]) };
  await withSession({ mock, fetchImpl: ep.fetchImpl, urls: [URL1], now: () => T0, extra }, async (session) => {
    const p1 = { id: "reverts-at-100", source: "test", chainId: 42161, kind: "EOA", to: TARGET, data: `0x12345678${word(1n)}`, value: 0n, expectedProfitWei: 2n * 10n ** 16n, minBlockNumber: 300_000_098n };
    const p2 = { ...p1, id: "valid-at-99", data: `0x12345678${word(2n)}`, expectedProfitWei: 10n ** 16n };
    const out = await session.executePlans([p1, p2]);
    assert.deepEqual(out.results.map((r) => r.outcome), ["SIMULATION_FAILED", "BROADCAST"], JSON.stringify(out.results));
    assert.equal(mock.state.sequencerLog.length, 1);
  });
});

test("the floor a signed transaction sets binds for maxHeadAgeMs (HEAD_REGRESSED), then lapses; plan.minBlockNumber stays unconditional", async () => {
  let t = T0;
  const mock = okMock({ now: () => t });
  let head = 20_000_010n;
  const ep = endpoints(mock, { [H1]: (b) => (b.method === "eth_getBlockByNumber" ? headOf(head, BigInt(Math.floor(t / 1000))) : null) });
  await withSession({ mock, fetchImpl: ep.fetchImpl, urls: [URL1], now: () => t, extra: { TESTBOT_SUBMIT_MODE_1: "sequencer", TESTBOT_SEQUENCER_URLS_1: SEQUENCER_URL } }, async (session) => {
    const a = await session.executeOne(plan(mock, { id: "a" }));
    assert.equal(a.outcome, "BROADCAST", JSON.stringify(a));
    mock.mine(a.txHash);
    head = 20_000_009n;
    t += 5_000;
    const b = await session.executeOne(plan(mock, { id: "b" }));
    assert.equal(b.outcome, "STALE_HEAD", JSON.stringify(b));
    assert.match(b.reason, /^HEAD_REGRESSED: block 20000009 < 20000010/);
    t += 26_000; // 31 s after the signed transaction: the floor has lapsed
    const c = await session.executeOne(plan(mock, { id: "c" }));
    assert.equal(c.outcome, "BROADCAST", JSON.stringify(c));
    mock.mine(c.txHash);
    t += 60_000;
    const d = await session.executeOne(plan(mock, { id: "d", minBlockNumber: 20_000_050n }));
    assert.equal(d.outcome, "STALE_HEAD");
    assert.match(d.reason, /^HEAD_BEHIND_PLAN: block 20000009 < 20000050/);
  });
});

// ---------------------------------------------------------------------------------------------------------------
// P1-1 (d): a relays record the head never passes expires after dropAfterMs
// ---------------------------------------------------------------------------------------------------------------
test("a relays record with a maxBlockNumber the head never reaches expires after dropAfterMs (unknown + no receipt anywhere), also across a restart (before: PENDING for years)", async () => {
  let t = T0;
  const mock = okMock({ now: () => t });
  let bogus = true;
  const ep = endpoints(mock, {
    [H1]: (b) => (b.method === "eth_getBlockByNumber" ? headOf(bogus ? 28_000_000n : 20_000_005n, BigInt(Math.floor(t / 1000))) : null),
  });
  const dir = tempDir("apex-w68-r8-stuck-");
  try {
    let hash;
    await withSession({ mock, fetchImpl: ep.fetchImpl, urls: [URL1], now: () => t, dir }, async (session) => {
      const r = await session.executeOne(plan(mock, { id: "bogus-head" }));
      assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
      hash = r.txHash;
      assert.equal(session.journal(1).record().maxBlockNumber, "28000002");
      bogus = false;
      t += 60_000;
      assert.equal((await session.reconcile(1)).state, "PENDING", "inside dropAfterMs (120 s) the record waits");
      mock.state.known.set(hash.toLowerCase(), { hash: hash.toLowerCase() });
      t += 61_000;
      assert.equal((await session.reconcile(1)).state, "PENDING", "an endpoint still knows the transaction: it waits");
      mock.state.known.delete(hash.toLowerCase());
    });
    t += 3_600_000; // restart an hour later
    await withSession({ mock, fetchImpl: ep.fetchImpl, urls: [URL1], now: () => t, dir }, async (session) => {
      assert.equal(session.journal(1).record(), null, "the startup reconcile expired it");
      const r = await session.executeOne(plan(mock, { id: "after-restart" }));
      assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
    });
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

// ---------------------------------------------------------------------------------------------------------------
// P1-2: clock bounds
// ---------------------------------------------------------------------------------------------------------------
test("R7-2a: a head stamped more than 30 s ahead of the clock is refused HEAD_AHEAD_OF_CLOCK; the fresh endpoint is used instead (before: 2-hour-old state signed)", async () => {
  const mock = okMock({ now: () => T0 });
  const single = endpoints(mock, { [H2]: (b) => (b.method === "eth_getBlockByNumber" ? headOf(20_000_000n, TS0 + 7_200n) : null) });
  await withSession({ mock, fetchImpl: single.fetchImpl, urls: [URL2], now: () => T0 }, async (session) => {
    const r = await session.executeOne(plan(mock));
    assert.equal(r.outcome, "STALE_HEAD", JSON.stringify(r));
    assert.match(r.reason, /^HEAD_AHEAD_OF_CLOCK: block 20000000 is stamped 7200s ahead of the clock \(max 30s\)/);
    assert.equal(sentCount(mock), 0);
  });
  const two = endpoints(mock, {
    [H1]: (b) => (b.method === "eth_getBlockByNumber" ? headOf(20_003_600n, TS0) : null),
    [H2]: (b) => (b.method === "eth_getBlockByNumber" ? headOf(20_000_000n, TS0 + 7_200n) : null),
  });
  await withSession({ mock, fetchImpl: two.fetchImpl, urls: [URL2, URL1], now: () => T0 }, async (session) => {
    const r = await session.executeOne(plan(mock));
    assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
    const sim = two.asked.find((x) => x.method === "eth_call" && String(x.params?.[0]?.to).toLowerCase() === TARGET);
    assert.equal(sim.host, H1, "simulated on the fresh endpoint");
    assert.deepEqual(sim.params[1], { blockHash: headHashOf(20_003_600n) });
  });
  const skew = endpoints(mock, { [H2]: (b) => (b.method === "eth_getBlockByNumber" ? headOf(20_000_000n, TS0 + 29n) : null) });
  await withSession({ mock, fetchImpl: skew.fetchImpl, urls: [URL2], now: () => T0 }, async (session) => {
    assert.equal((await session.executeOne(plan(mock))).outcome, "BROADCAST", "29 s of clock skew is tolerated");
  });
});

test("R7-2b: with no injected clock the harness head follows the wall clock, so the suite cannot age into STALE_HEAD (Date.now = 2027-01-15T08:01Z)", async () => {
  const realNow = Date.now;
  Date.now = () => 1_800_000_060_000;
  try {
    const mock = okMock();
    await withSession({ mock, fetchImpl: mock.fetchImpl }, async (session) => {
      const r = await session.executeOne(plan(mock));
      assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
    });
  } finally {
    Date.now = realNow;
  }
});

// ---------------------------------------------------------------------------------------------------------------
// R7-4: head hash required; a failed-over estimate must be on the accepted block
// ---------------------------------------------------------------------------------------------------------------
test("R7-4: a head without a 32-byte hash is refused (HEAD_HASH_MISSING): no simulation pinned by number alone", async () => {
  const mock = okMock({ now: () => T0 });
  const ep = endpoints(mock, { [H1]: (b) => (b.method === "eth_getBlockByNumber" ? headOf(20_000_000n, TS0, { hash: false }) : null) });
  await withSession({ mock, fetchImpl: ep.fetchImpl, urls: [URL1], now: () => T0 }, async (session) => {
    const r = await session.executeOne(plan(mock));
    assert.equal(r.outcome, "STALE_HEAD", JSON.stringify(r));
    assert.match(r.reason, /^HEAD_HASH_MISSING/);
    assert.equal(ep.count(H1, "eth_call"), 0);
  });
});

test("R7-4: eth_estimateGas failed over to a same-number fork is refused ESTIMATE_BLOCK_MISMATCH (before: 30,000 gas from the fork signed); on the same block it is used", async () => {
  const N = 20_000_100n;
  const forkHash = `0x${"bb".repeat(32)}`;
  for (const [label, rpc2Hash, outcome] of [["fork", forkHash, "SIMULATION_FAILED"], ["same block", headHashOf(N), "BROADCAST"]]) {
    const mock = okMock({ now: () => T0 });
    const ep = endpoints(mock, {
      [H1]: (b) => {
        if (b.method === "eth_getBlockByNumber") return headOf(N, TS0);
        if (b.method === "eth_estimateGas") return DOWN;
        return null;
      },
      [H2]: (b) => {
        if (b.method === "eth_getBlockByNumber") return headOf(N, TS0, { hash: rpc2Hash });
        if (b.method === "eth_estimateGas") return { result: S.toQuantity(25_000n) };
        return null;
      },
    });
    await withSession({ mock, fetchImpl: ep.fetchImpl, urls: [URL1, URL2], now: () => T0 }, async (session) => {
      const r = await session.executeOne(plan(mock));
      assert.equal(r.outcome, outcome, `${label}: ${JSON.stringify(r)}`);
      if (outcome === "SIMULATION_FAILED") {
        assert.match(r.reason, /^ESTIMATE_BLOCK_MISMATCH/);
        assert.equal(sentCount(mock), 0);
      }
      const check = ep.asked.find((x) => x.host === H2 && x.method === "eth_getBlockByNumber");
      assert.deepEqual(check.params, [S.toQuantity(N), false], "the backup's block at that number was checked");
    });
  }
});

// ---------------------------------------------------------------------------------------------------------------
// P2-3: nonce pinned to the simulation block on the head endpoint
// ---------------------------------------------------------------------------------------------------------------
test("R7-5: a -32005 on the pinned nonce read is final: NONCE_UNAVAILABLE, the stale backup is never asked, nothing signed or charged (before: nonce 4 signed, UNKNOWN_OUTCOME charged)", async () => {
  const N = 20_003_600n;
  const mock = okMock({ now: () => T0, headNumber: N });
  mock.state.nonce = 5n;
  const charges = [];
  const breaker = { check: () => ({ ok: true }), recordRevert: (x) => charges.push(x), recordSuccess: () => {} };
  const ep = endpoints(mock, {
    [H1]: (b) => {
      if (b.method === "eth_getBlockByNumber") return headOf(N, TS0);
      if (b.method === "eth_getTransactionCount") return { error: { code: -32005, message: "rate limit exceeded" } };
      return null;
    },
    [H2]: (b) => {
      if (b.method === "eth_getBlockByNumber") return headOf(N - 600n, TS0 - 7_200n);
      if (b.method === "eth_getTransactionCount") return { result: "0x4" };
      return null;
    },
  });
  await withSession({ mock, fetchImpl: ep.fetchImpl, urls: [URL1, URL2], now: () => T0, breaker }, async (session) => {
    const r = await session.executeOne(plan(mock));
    assert.equal(r.outcome, "NONCE_UNAVAILABLE", JSON.stringify(r));
    assert.match(r.reason, /-32005 \(nothing was signed\)$/);
    assert.equal(sentCount(mock), 0);
    assert.equal(session.journal(1).record(), null);
    assert.deepEqual(charges, []);
    const pinned = ep.asked.find((x) => x.method === "eth_getTransactionCount" && typeof x.params[1] === "object");
    assert.deepEqual(pinned.params[1], { blockHash: headHashOf(N) }, "the committed nonce is read at the simulation block");
    assert.equal(pinned.host, H1);
    assert.equal(ep.asked.some((x) => x.host === H2 && x.method === "eth_getTransactionCount" && typeof x.params[1] === "object"), false, "the pinned read never failed over");
  });
});

test("a 'pending' nonce answered by a stale backup still refuses NONCE_RPC_DISAGREE (nothing signed)", async () => {
  const N = 20_003_600n;
  const mock = okMock({ now: () => T0, headNumber: N });
  mock.state.nonce = 5n;
  const ep = endpoints(mock, {
    [H1]: (b) => {
      if (b.method === "eth_getBlockByNumber") return headOf(N, TS0);
      if (b.method === "eth_getTransactionCount" && b.params[1] === "pending") return DOWN;
      return null;
    },
    [H2]: (b) => (b.method === "eth_getTransactionCount" ? { result: "0x4" } : null),
  });
  await withSession({ mock, fetchImpl: ep.fetchImpl, urls: [URL1, URL2], now: () => T0 }, async (session) => {
    const r = await session.executeOne(plan(mock));
    assert.equal(r.outcome, "BLOCKED_PENDING", JSON.stringify(r));
    assert.match(r.reason, /^NONCE_RPC_DISAGREE: pending 4 < latest 5/);
    assert.equal(sentCount(mock), 0);
  });
});

// ---------------------------------------------------------------------------------------------------------------
// Healthy path
// ---------------------------------------------------------------------------------------------------------------
test("healthy path: one head read per plan, no eth_chainId after open, the same five reads as before", async () => {
  let t = T0;
  const mock = okMock({ now: () => t });
  await withSession({ mock, fetchImpl: mock.fetchImpl, now: () => t, extra: { TESTBOT_SUBMIT_MODE_1: "sequencer", TESTBOT_SEQUENCER_URLS_1: SEQUENCER_URL } }, async (session) => {
    for (const id of ["a", "b", "c"]) {
      mock.state.readLog.length = 0;
      const r = await session.executeOne(plan(mock, { id }));
      assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
      assert.deepEqual(mock.state.readLog, ["eth_getBlockByNumber", "eth_call", "eth_estimateGas", "eth_getTransactionCount", "eth_getTransactionCount"]);
      mock.mine(r.txHash);
      await session.reconcile(1);
      t += 2_000;
    }
  });
});
