/**
 * W68 round 7 (lane-b, PR #755 cross-vendor review at 200be3a3) — shared EVM live signer, head freshness.
 *   P1-1  executeOne pinned its simulation to whatever head the shared read client's `active` endpoint reported: no
 *         timestamp check, no non-regression, no floor at the plan's scan block. `active` never went back to the
 *         primary, so one transient blip (a 503 during telemetry, an unpinned read's provider error) left every later
 *         plan simulating a lagging or hours-stale backup's head (repros 5A-5C: 4 bundles / a Base sequencer send on
 *         2-hour-old state). Fixed:
 *           (a) the head must carry a timestamp no older than maxHeadAgeMs (default 30 s) and a number at least the
 *               highest head this chain accepted before and the plan's minBlockNumber; before refusing (STALE_HEAD)
 *               every other endpoint is asked once, and a head that passes is used (its endpoint answers first);
 *           (b) `active` returns to the primary after primaryRetryMs (30 s);
 *           (c) the head read fails over on transport failures only;
 *           (d) session.ethCall takes { blockTag, pinned: true } (hidden_edges pins checkLiquidation with it).
 *   P1-2  readOpStackFee read the OP Stack fee oracle at "latest", unpinned: a -32005 on rpc1 failed over to a
 *         20-block-lagging rpc2 that priced the L1 fee at $0.03 instead of $15 (repro 5D: a -$12 trade sent). It is now
 *         pinned to the simulation block: a lagging endpoint can only say "unknown block"; any other error answer is
 *         final -> L1_FEE_UNAVAILABLE, nothing signed. Arbitrum's data fee is inside the pinned eth_estimateGas.
 * Healthy path: no added call (one eth_getBlockByNumber per plan, as before).
 * Offline: in-memory fetch and the live harness mock chain. No network, no real key, no real send.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";

import * as S from "../../evm_live_signer.mjs";
import { GWEI, OP_GAS_PRICE_ORACLE, RPC_URL, SEQUENCER_URL, armedEnv, createMockEvm, tempDir, word, wordAddr, writeKeyFile } from "./live_harness.mjs";

const A = (n) => `0x${BigInt(n).toString(16).padStart(40, "0")}`;
const hashOf = (n) => `0x${BigInt(n).toString(16).padStart(64, "0")}`;
const PRIMARY = "rpc.live.invalid";
const BACKUP = "lag.live.invalid";
const BACKUP_URL = `https://${BACKUP}/v2/KEY_B`;
const TARGET = A(0x9001);
const CALLS = { TESTBOT_ALLOWED_CALLS_JSON: JSON.stringify([{ to: TARGET, selector: S.POLICY_SELECTORS.pegKeeperUpdate, maxValueWei: "0" }]) };
const HEAD_TS = 1_800_000_000n; // the harness head timestamp (seconds)
const T0 = Number(HEAD_TS) * 1_000 + 2_000; // PC clock 2 s after the head
const SEL_L1 = S.functionSelector("getL1FeeUpperBound(uint256)");
const REVERT = { error: { code: 3, message: "execution reverted", data: "0x" } };

// ---------------------------------------------------------------------------------------------------------------
// createLiveReadRpc: primary retry, transport-only head reads, one-endpoint reads
// ---------------------------------------------------------------------------------------------------------------
const URL_A = "https://rpc-a.live.invalid/v2/KEY_A";
const URL_B = "https://rpc-b.live.invalid/v2/KEY_B";
const hostOf = (u) => new URL(u).host;

/** answers[host] = a queue of JSON-RPC bodies (without id) or { http } for a transport failure; the last one repeats. */
function fakeFetch(answers) {
  const asked = [];
  const fetchImpl = async (url, init) => {
    const body = JSON.parse(init.body);
    const host = hostOf(url);
    asked.push(host);
    const q = answers[host];
    const a = q.length > 1 ? q.shift() : q[0];
    if (a.http) return { ok: false, status: a.http, text: async () => "upstream down" };
    return { ok: true, status: 200, text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, ...a }) };
  };
  return { fetchImpl, asked };
}

test("(b) `active` returns to the primary once primaryRetryMs has passed (before: one blip pinned every later read to the backup)", async () => {
  let t = 1_000_000;
  const { fetchImpl, asked } = fakeFetch({ [hostOf(URL_A)]: [{ http: 503 }, { result: "0xa" }], [hostOf(URL_B)]: [{ result: "0xb" }] });
  const rpc = S.createLiveReadRpc([URL_A, URL_B], { fetchImpl, now: () => t });
  assert.equal(await rpc.call("eth_blockNumber", []), "0xb", "a transport blip fails over");
  assert.equal(rpc.activeIndex, 1);
  t += 29_999;
  asked.length = 0;
  assert.equal(await rpc.call("eth_blockNumber", []), "0xb");
  assert.deepEqual(asked, [hostOf(URL_B)], "inside primaryRetryMs the backup is still asked first");
  t += 1;
  asked.length = 0;
  assert.equal(await rpc.call("eth_blockNumber", []), "0xa");
  assert.deepEqual(asked, [hostOf(URL_A)], "after 30 s the primary is asked first again");
  assert.equal(rpc.activeIndex, 0);
});

test("(c) transportOnly: an error answer (rate limit, internal error) is thrown as is, never fails over and never moves `active`", async () => {
  for (const error of [{ code: -32005, message: "rate limit exceeded" }, { code: -32603, message: "internal error" }]) {
    const { fetchImpl, asked } = fakeFetch({ [hostOf(URL_A)]: [{ error }, { result: "0x1" }], [hostOf(URL_B)]: [{ result: "0x2" }] });
    const rpc = S.createLiveReadRpc([URL_A, URL_B], { fetchImpl });
    await assert.rejects(rpc.callWithIndex("eth_getBlockByNumber", ["latest", false], { transportOnly: true }), (err) => err.code === "RPC_ERROR" && err.rpcCode === error.code);
    assert.deepEqual(asked, [hostOf(URL_A)], "the backup is never asked");
    assert.equal(rpc.activeIndex, 0);
  }
  const down = fakeFetch({ [hostOf(URL_A)]: [{ http: 503 }], [hostOf(URL_B)]: [{ result: "0x2" }] });
  const rpc = S.createLiveReadRpc([URL_A, URL_B], { fetchImpl: down.fetchImpl });
  assert.deepEqual(await rpc.callWithIndex("eth_getBlockByNumber", ["latest", false], { transportOnly: true }), { result: "0x2", idx: 1 }, "a transport failure still fails over");
});

test("callAt asks exactly one endpoint once and leaves `active` alone; `start` names the endpoint asked first", async () => {
  const { fetchImpl, asked } = fakeFetch({ [hostOf(URL_A)]: [{ result: "0xa" }], [hostOf(URL_B)]: [{ error: { code: -32005, message: "rate limit" } }] });
  const rpc = S.createLiveReadRpc([URL_A, URL_B], { fetchImpl });
  await assert.rejects(rpc.callAt(1, "eth_blockNumber", []), (err) => err.rpcCode === -32005);
  assert.deepEqual(asked, [hostOf(URL_B)]);
  assert.equal(rpc.activeIndex, 0);
  await assert.rejects(rpc.callAt(0, "eth_sendRawTransaction", ["0x"]), (err) => err.code === "METHOD_NOT_ALLOWED");
  asked.length = 0;
  await assert.rejects(rpc.call("eth_call", [{}, "0x1"], { pinned: true, start: 1 }), (err) => err.pinnedFinal === true);
  assert.deepEqual(asked, [hostOf(URL_B)], "a pinned call started at the backup; its final answer is not failed over");
});

// ---------------------------------------------------------------------------------------------------------------
// executeOne over modelled endpoints
// ---------------------------------------------------------------------------------------------------------------
/**
 * ep[host] = { head, ts = HEAD_TS, state = head, down(body), answer(body, n) }: `head` / `ts` are what its
 * eth_getBlockByNumber("latest") reports (ts null: no timestamp field), `state` the newest block it can serve. A call
 * pinned above `state` gets "unknown block" (hash) / "header not found" (number). answer(body, n) may replace the
 * mock's answer to an eth_call at block n ("latest" = its own head). Every eth_call / eth_estimateGas is logged.
 */
function modelledChain(mock, ep) {
  const log = [];
  const fetchImpl = async (url, init) => {
    const host = new URL(url).host;
    const e = ep[host];
    if (!e) return mock.fetchImpl(url, init);
    const body = JSON.parse(init.body);
    const reply = (payload) => ({ ok: true, status: 200, text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, ...payload }) });
    if (e.down?.(body)) return { ok: false, status: 503, text: async () => "upstream down" };
    const p = body.params ?? [];
    if (body.method === "eth_getBlockByNumber" && p[0] === "latest") {
      log.push({ host, method: body.method });
      const ts = e.ts === undefined ? HEAD_TS : e.ts;
      return reply({ result: { number: S.toQuantity(e.head), hash: hashOf(e.head), baseFeePerGas: S.toQuantity(mock.state.baseFeeWei), ...(ts === null ? {} : { timestamp: S.toQuantity(ts) }) } });
    }
    if (body.method === "eth_call" || body.method === "eth_estimateGas") {
      const tag = p[1] ?? "latest";
      log.push({ host, method: body.method, to: String(p[0]?.to ?? "").toLowerCase(), tag });
      const n = tag === "latest" ? e.head : typeof tag === "object" ? BigInt(tag.blockHash) : BigInt(tag);
      if (n > (e.state ?? e.head)) return reply({ error: { code: -32000, message: typeof tag === "object" ? "unknown block" : "header not found" } });
      const a = e.answer?.(body, n);
      if (a) return reply(a);
    }
    return mock.fetchImpl(RPC_URL, init);
  };
  return { fetchImpl, log };
}

async function withSession(mock, fetchImpl, fn, { now = () => T0, extra = {}, twoUrls = true } = {}) {
  const dir = tempDir("apex-w68-r7-");
  try {
    const chainId = mock.state.chainId;
    const sequencer = chainId !== 1 ? { [`TESTBOT_SUBMIT_MODE_${chainId}`]: "sequencer", [`TESTBOT_SEQUENCER_URLS_${chainId}`]: SEQUENCER_URL } : {};
    const urls = twoUrls ? { [`TESTBOT_LIVE_RPC_URLS_${chainId}`]: `${RPC_URL},${BACKUP_URL}` } : {};
    const env = armedEnv("TESTBOT", { keyFile: writeKeyFile(dir), chainId, extra: { ...CALLS, ...sequencer, ...urls, ...extra } });
    const spec = { botId: "testbot", prefix: "TESTBOT", armedKey: "TESTBOT_LIVE_ARMED", defaultChainIds: [1], requiresV3: () => false };
    const config = S.resolveLiveArming(env, spec).config;
    const session = await S.openEvmLiveSession({ config, env, stateDir: path.join(dir, "state"), deps: { fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [], now } });
    try {
      return await fn(session, config);
    } finally {
      session.close();
    }
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

const plan = (mock, over = {}) => ({
  id: "p", source: "test", chainId: mock.state.chainId, kind: "EOA", to: TARGET,
  data: `${S.POLICY_SELECTORS.pegKeeperUpdate}${wordAddr(mock.signer.address)}`, value: 0n, expectedProfitWei: 10n ** 16n, ...over,
});
/** Transactions that left the process: sequencer sends plus distinct bundled transactions (each relay x target block is one log entry). */
const sentCount = (mock) => mock.state.sequencerLog.length + new Set(mock.bundleTxs()).size;
const okCall = () => createMockEvm({ onCall: () => ({ result: `0x${word(1n)}` }) });
const toTarget = (body) => body.method === "eth_call" && String(body.params?.[0]?.to).toLowerCase() === TARGET;

test("(a) a head older than maxHeadAgeMs is refused STALE_HEAD (single endpoint, nothing signed); the env knob raises the bound up to 90 s", async () => {
  const mock = okCall();
  const N = mock.state.headNumber;
  const chain = modelledChain(mock, { [PRIMARY]: { head: N, ts: HEAD_TS - 60n } });
  await withSession(mock, chain.fetchImpl, async (session) => {
    const r = await session.executeOne(plan(mock));
    assert.equal(r.outcome, "STALE_HEAD", JSON.stringify(r));
    assert.match(r.reason, /^HEAD_TOO_OLD: block 20000000 is 62s old \(max 30s\)/);
    assert.equal(sentCount(mock), 0);
    assert.equal(session.journal(1).record(), null);
  }, { twoUrls: false });
  await withSession(mock, chain.fetchImpl, async (session, config) => {
    assert.equal(config.maxHeadAgeMs, 90_000);
    assert.equal((await session.executeOne(plan(mock))).outcome, "BROADCAST");
  }, { twoUrls: false, extra: { TESTBOT_MAX_HEAD_AGE_MS: "90000" } });
});

test("(a) a head without a timestamp is refused (HEAD_TIMESTAMP_MISSING), nothing signed", async () => {
  const mock = okCall();
  const chain = modelledChain(mock, { [PRIMARY]: { head: mock.state.headNumber, ts: null } });
  await withSession(mock, chain.fetchImpl, async (session) => {
    const r = await session.executeOne(plan(mock));
    assert.equal(r.outcome, "STALE_HEAD");
    assert.match(r.reason, /^HEAD_TIMESTAMP_MISSING/);
    assert.equal(sentCount(mock), 0);
  }, { twoUrls: false });
});

test("(a) non-regression: after a plan signed at block N, a head N - 1 is refused HEAD_REGRESSED (nothing signed)", async () => {
  const mock = okCall();
  const N = mock.state.headNumber;
  const ep = { [PRIMARY]: { head: N } };
  const chain = modelledChain(mock, ep);
  await withSession(mock, chain.fetchImpl, async (session) => {
    const r1 = await session.executeOne(plan(mock, { id: "first" }));
    assert.equal(r1.outcome, "BROADCAST");
    mock.mine(r1.txHash);
    await session.reconcile(1);
    ep[PRIMARY].head = N - 1n;
    const sent = sentCount(mock);
    const r2 = await session.executeOne(plan(mock, { id: "second" }));
    assert.equal(r2.outcome, "STALE_HEAD");
    assert.equal(r2.reason, `HEAD_REGRESSED: block ${N - 1n} < ${N} (nothing was signed)`);
    assert.equal(sentCount(mock), sent);
    ep[PRIMARY].head = N;
    assert.equal((await session.executeOne(plan(mock, { id: "third" }))).outcome, "BROADCAST", "the same head again is fine");
  }, { twoUrls: false });
});

test("(a) plan.minBlockNumber: a head below the plan's scan block is refused HEAD_BEHIND_PLAN; an invalid value is PLAN_INVALID", async () => {
  const mock = okCall();
  const N = mock.state.headNumber;
  const chain = modelledChain(mock, { [PRIMARY]: { head: N } });
  await withSession(mock, chain.fetchImpl, async (session) => {
    const r = await session.executeOne(plan(mock, { minBlockNumber: N + 1n }));
    assert.equal(r.outcome, "STALE_HEAD");
    assert.equal(r.reason, `HEAD_BEHIND_PLAN: block ${N} < ${N + 1n} (nothing was signed)`);
    for (const bad of [0n, -1n, 5, "20000000"]) assert.equal((await session.executeOne(plan(mock, { minBlockNumber: bad }))).outcome, "PLAN_INVALID");
    assert.equal(sentCount(mock), 0);
    assert.equal((await session.executeOne(plan(mock, { minBlockNumber: N }))).outcome, "BROADCAST", "a head at the scan block is fine");
  }, { twoUrls: false });
});

test("(a) a stale `active` endpoint is not the end: the other endpoint's passing head is used and every pinned call asks it first", async () => {
  const mock = okCall();
  const N = mock.state.headNumber;
  // primary 1 block behind the plan's scan block (5A shape); the backup is caught up
  const chain = modelledChain(mock, { [PRIMARY]: { head: N - 1n, ts: HEAD_TS - 2n }, [BACKUP]: { head: N } });
  await withSession(mock, chain.fetchImpl, async (session) => {
    const r = await session.executeOne(plan(mock, { minBlockNumber: N }));
    assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
    assert.equal(sentCount(mock), 1);
    const gating = chain.log.filter((l) => l.method !== "eth_getBlockByNumber");
    assert.ok(gating.length >= 2 && gating.every((l) => l.host === BACKUP), "the simulation and the estimate went to the endpoint whose head was accepted");
    assert.deepEqual(gating.map((l) => l.tag), [{ blockHash: hashOf(N) }, S.toQuantity(N)]);
  });
});

test("5B/5C at the signer: one 503 on rpc1 during telemetry + rpc2 2 h stale: nothing is sent, at +1 s (head check) or +10 min (primary retry)", async () => {
  const BASE = 8453;
  const N_LIVE = 20_003_600n;
  for (const advanceMs of [1_000, 600_000]) {
    const mock = createMockEvm({ chainId: BASE, baseFeeWei: GWEI / 100n, headNumber: N_LIVE, onCall: () => ({ result: `0x${word(1n)}` }) });
    let blip = false;
    let t = T0;
    const chain = modelledChain(mock, {
      // rpc1: up at N_LIVE (a fresh head at the moment the plan runs) where the trade now reverts
      [PRIMARY]: { head: N_LIVE, ts: HEAD_TS + BigInt(advanceMs / 1_000), down: () => blip, answer: (b) => (toTarget(b) ? REVERT : null) },
      // rpc2: 3,600 blocks / 2 h behind, where the trade still simulated OK
      [BACKUP]: { head: N_LIVE - 3_600n, ts: HEAD_TS + BigInt(advanceMs / 1_000) - 7_200n },
    });
    await withSession(mock, chain.fetchImpl, async (session) => {
      blip = true;
      await session.refreshTelemetry();
      blip = false;
      t += advanceMs;
      chain.log.length = 0;
      const r = await session.executeOne(plan(mock, { expectedProfitWei: 10n ** 15n }));
      assert.equal(r.outcome, "SIMULATION_FAILED", `+${advanceMs} ms: ${JSON.stringify(r)}`);
      assert.equal(mock.state.sequencerLog.length, 0, "nothing sent to the Base sequencer");
      assert.equal(chain.log.filter((l) => l.host === BACKUP && l.method !== "eth_getBlockByNumber").length, 0, "the stale backup simulated nothing");
      if (advanceMs >= 30_000) assert.deepEqual(chain.log[0], { host: PRIMARY, method: "eth_getBlockByNumber" }, "after 30 s the head is read from the primary first");
    }, { now: () => t });
  }
});

test("healthy control (two endpoints, both current): one head read, one broadcast", async () => {
  const mock = okCall();
  const N = mock.state.headNumber;
  const chain = modelledChain(mock, { [PRIMARY]: { head: N }, [BACKUP]: { head: N } });
  await withSession(mock, chain.fetchImpl, async (session) => {
    const r = await session.executeOne(plan(mock));
    assert.equal(r.outcome, "BROADCAST");
    assert.equal(sentCount(mock), 1);
    assert.deepEqual(chain.log.filter((l) => l.method === "eth_getBlockByNumber"), [{ host: PRIMARY, method: "eth_getBlockByNumber" }], "no added call on the healthy path");
  });
});

// ---------------------------------------------------------------------------------------------------------------
// P1-2: the OP Stack fee read is pinned
// ---------------------------------------------------------------------------------------------------------------
const L1_SPIKE = 5_000_000_000_000_000n; // 0.005 ETH: the real L1 fee at the head
const L1_STALE = 10_000_000_000_000n; // 0.00001 ETH: what a 20-block-lagging endpoint still says at its "latest"
const oracle = (fee) => (b) => {
  if (b.method !== "eth_call" || String(b.params?.[0]?.to).toLowerCase() !== OP_GAS_PRICE_ORACLE) return null;
  return { result: `0x${word(String(b.params[0].data).startsWith(SEL_L1) ? fee : 0n)}` };
};
const baseMock = () => createMockEvm({ chainId: 8453, baseFeeWei: GWEI / 100n, onCall: () => ({ result: `0x${word(1n)}` }) });
const oracleLog = (chain) => chain.log.filter((l) => l.to === OP_GAS_PRICE_ORACLE);

test("5D: rpc1 rate-limits the fee oracle, rpc2 lags 20 blocks with a stale cheap fee: L1_FEE_UNAVAILABLE, nothing signed (before: BROADCAST at a $0.03 fee)", async () => {
  const mock = baseMock();
  const N = mock.state.headNumber;
  const chain = modelledChain(mock, {
    [PRIMARY]: { head: N, answer: (b) => (oracle(0n)(b) ? { error: { code: -32005, message: "rate limit exceeded" } } : null) },
    [BACKUP]: { head: N - 20n, answer: oracle(L1_STALE) },
  });
  await withSession(mock, chain.fetchImpl, async (session) => {
    const r = await session.executeOne(plan(mock, { expectedProfitWei: 10n ** 15n }));
    assert.equal(r.outcome, "L1_FEE_UNAVAILABLE", JSON.stringify(r));
    assert.match(r.reason, /^L1_FEE_READ_FAILED: RPC_ERROR \(nothing was signed\)/);
    assert.equal(mock.state.sequencerLog.length, 0);
    assert.equal(session.journal(8453).record(), null);
    assert.ok(oracleLog(chain).every((l) => l.host === PRIMARY && JSON.stringify(l.tag) === JSON.stringify({ blockHash: hashOf(N) })), "both oracle reads pinned to the head block; the lagging endpoint never asked");
  });
});

test("5D variants: rpc1's oracle read transport-down + rpc2 lagging -> L1_FEE_UNAVAILABLE; + rpc2 caught up -> the fee at the SAME block is used and the plan is sent", async () => {
  const downOracle = (b) => b.method === "eth_call" && String(b.params?.[0]?.to).toLowerCase() === OP_GAS_PRICE_ORACLE;
  {
    const mock = baseMock();
    const N = mock.state.headNumber;
    const chain = modelledChain(mock, { [PRIMARY]: { head: N, down: downOracle, answer: oracle(L1_SPIKE) }, [BACKUP]: { head: N - 20n, answer: oracle(L1_STALE) } });
    await withSession(mock, chain.fetchImpl, async (session) => {
      const r = await session.executeOne(plan(mock, { expectedProfitWei: 10n ** 16n }));
      assert.equal(r.outcome, "L1_FEE_UNAVAILABLE");
      assert.equal(mock.state.sequencerLog.length, 0);
      assert.ok(oracleLog(chain).filter((l) => l.host === BACKUP).every((l) => JSON.stringify(l.tag) === JSON.stringify({ blockHash: hashOf(N) })), "the backup was asked for block N, never its own stale latest");
    });
  }
  {
    const mock = baseMock();
    const N = mock.state.headNumber;
    const chain = modelledChain(mock, { [PRIMARY]: { head: N, down: downOracle }, [BACKUP]: { head: N, answer: oracle(L1_SPIKE) } });
    await withSession(mock, chain.fetchImpl, async (session) => {
      const r = await session.executeOne(plan(mock, { expectedProfitWei: 10n ** 16n }));
      assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
      assert.equal(BigInt(r.l1FeeWei), (L1_SPIKE * 1_125n + 999n) / 1_000n, "the head block's L1 fee, carried one block");
    });
  }
});

test("P1-2: a fee spike the oracle reports at the head is what the gate sees (the plan's $3 profit cannot pay a $15 L1 fee)", async () => {
  const mock = baseMock();
  const N = mock.state.headNumber;
  const chain = modelledChain(mock, { [PRIMARY]: { head: N, answer: oracle(L1_SPIKE) }, [BACKUP]: { head: N - 20n, answer: oracle(L1_STALE) } });
  await withSession(mock, chain.fetchImpl, async (session) => {
    const r = await session.executeOne(plan(mock, { expectedProfitWei: 10n ** 15n }));
    assert.equal(r.outcome, "UNPROFITABLE", JSON.stringify(r));
    assert.equal(mock.state.sequencerLog.length, 0);
  });
});

test("Arbitrum (IN_GAS): no oracle read; the data fee rides in eth_estimateGas, pinned to the accepted head's number", async () => {
  const mock = createMockEvm({ chainId: 42161, baseFeeWei: GWEI / 100n, onCall: () => ({ result: `0x${word(1n)}` }) });
  const N = mock.state.headNumber;
  const chain = modelledChain(mock, { [PRIMARY]: { head: N }, [BACKUP]: { head: N - 20n } });
  await withSession(mock, chain.fetchImpl, async (session) => {
    const r = await session.executeOne(plan(mock));
    assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
    assert.equal(oracleLog(chain).length, 0);
    assert.deepEqual(chain.log.filter((l) => l.method === "eth_estimateGas").map((l) => [l.host, l.tag]), [[PRIMARY, S.toQuantity(N)]]);
  });
});

test("healthy OP path: one head read, both oracle reads pinned to the head block, nothing added", async () => {
  const mock = baseMock();
  const N = mock.state.headNumber;
  const chain = modelledChain(mock, { [PRIMARY]: { head: N, answer: oracle(1_000n) } });
  await withSession(mock, chain.fetchImpl, async (session) => {
    const r = await session.executeOne(plan(mock));
    assert.equal(r.outcome, "BROADCAST");
    assert.equal(chain.log.filter((l) => l.method === "eth_getBlockByNumber").length, 1);
    assert.deepEqual(oracleLog(chain).map((l) => l.tag), [{ blockHash: hashOf(N) }, { blockHash: hashOf(N) }]);
    assert.deepEqual(chain.log.filter((l) => l.to === TARGET).map((l) => [l.method, l.tag]), [["eth_call", { blockHash: hashOf(N) }], ["eth_estimateGas", S.toQuantity(N)]]);
  }, { twoUrls: false });
});

// ---------------------------------------------------------------------------------------------------------------
// (d) session.ethCall { blockTag, pinned }
// ---------------------------------------------------------------------------------------------------------------
test("(d) session.ethCall pinned: reads at that block; any error answer is final, the backup is never asked and `active` never moves", async () => {
  const mock = okCall();
  const N = mock.state.headNumber;
  const VAULT = A(0xee);
  const chain = modelledChain(mock, {
    [PRIMARY]: { head: N, answer: (b) => (String(b.params?.[0]?.to).toLowerCase() === VAULT ? { error: { code: -32603, message: "Internal JSON-RPC error.", data: "execution reverted: E_LiquidationCoolOff" } } : null) },
    [BACKUP]: { head: N - 1n, ts: HEAD_TS - 12n },
  });
  await withSession(mock, chain.fetchImpl, async (session) => {
    await assert.rejects(session.ethCall(1, { to: VAULT, data: "0x12345678" }, { blockTag: N, pinned: true }), (err) => err.pinnedFinal === true);
    assert.deepEqual(chain.log.filter((l) => l.to === VAULT).map((l) => [l.host, l.tag]), [[PRIMARY, S.toQuantity(N)]]);
    await assert.rejects(session.ethCall(1, { to: VAULT }, { blockTag: "0x1" }), (err) => err.code === "PLAN_INVALID", "a block tag needs pinned: true");
    await assert.rejects(session.ethCall(1, { to: VAULT }, { blockTag: "latest", pinned: true }), (err) => err.code === "PLAN_INVALID", "pinned needs a block number");
    chain.log.length = 0;
    const r = await session.executeOne(plan(mock, { minBlockNumber: N }));
    assert.equal(r.outcome, "BROADCAST");
    assert.equal(chain.log[0].host, PRIMARY, "the head is still read from the primary");
  });
});
