/**
 * W68 round 9 (lane-b, PR #755 cross-vendor review at aa7209ee) — shared EVM live signer. Ported from the reviewer's
 * adversarial script (verify_round8_adversarial.mjs); each case failed on aa7209ee.
 *   P1-1 (a) R8-1a/1b  a relays record whose target window was still ahead (head <= maxBlockNumber + 1) expired after
 *                      dropAfterMs because no read node knew the private bundle: the same nonce was signed again, the
 *                      first bundle then mined -> false NONCE_CONSUMED_BY_OTHER, UNKNOWN_OUTCOME charged, FOREIGN_NONCE
 *                      wedge. Expiry is now decided by blocks (the highest verified head of every endpoint); the clock
 *                      only lets a record whose signed head no endpoint has reached (a bogus head) expire.
 *        (c) R8-1c     DROPPED_UNKNOWN / stuck expiry trusted the failover client's one eth_getTransactionByHash: every
 *                      endpoint is asked now, and any one that knows the transaction keeps it pending.
 *        (d) R8-1d     a late-landing SUCCESS healed through the nonce mark skipped realizedProfitOf: a net loss was
 *                      never charged. The mark keeps the probe; the heal measures it like settleMined.
 *        (e) R8-1e     a second signature at the same nonce (SUBMIT_REJECTED, or SIGNED_NOT_SENT under HALT) replaced
 *                      the mark's hash, so the first one landing later wedged FOREIGN_NONCE. The mark keeps every
 *                      same-nonce candidate (<= 8); reconcile and the heal look at all of them (SUPERSEDED_BY_OWN).
 *   P1-2 (a) R8-2b     the per-endpoint receipt / probe clients had no chain-id check: a Base endpoint's 0 balance was
 *                      read and a winning trade charged SUCCESS_NET_LOSS. They are now views over the verified client.
 *        (b) R8-2a     an endpoint's chain-id proof never expired: after a clean reroute to Base the head fallback
 *                      simulated and signed against Base (4 bundles). The proof now expires after 30 s and is re-taken
 *                      in parallel with the request (background refresh from 15 s): no added sequential round trip.
 * Offline: in-memory fetch and the live harness mock chain. No network, no real key, no real send.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";

import * as S from "../../evm_live_signer.mjs";
import { GWEI, RPC_URL, SEQUENCER_URL, armedEnv, createMockEvm, headHashOf, tempDir, word, wordAddr, writeKeyFile } from "./live_harness.mjs";

const A = (n) => `0x${BigInt(n).toString(16).padStart(40, "0")}`;
const T0 = 1_796_600_000_000;
const TARGET = A(0x9001);
const USDC = A(0x10);
const CALLS = { TESTBOT_ALLOWED_CALLS_JSON: JSON.stringify([{ to: TARGET, selector: S.POLICY_SELECTORS.pegKeeperUpdate, maxValueWei: "0" }]) };
const SPEC = { botId: "testbot", prefix: "TESTBOT", armedKey: "TESTBOT_LIVE_ARMED", defaultChainIds: [1], requiresV3: () => false };
const URL1 = "https://rpc1.live.invalid/v2/K1";
const URL2 = "https://rpc2.live.invalid/v2/K2";
const H1 = "rpc1.live.invalid";
const H2 = "rpc2.live.invalid";
const DOWN = Symbol("down");
const ts = (t) => BigInt(Math.floor(t / 1000));
const headOf = (n, tsS) => ({ result: { number: S.toQuantity(n), hash: headHashOf(n), baseFeePerGas: S.toQuantity(10n * GWEI), timestamp: S.toQuantity(tsS) } });

/** hosts[host](body) -> DOWN | a JSON-RPC payload | null (the mock chain answers). Every request is logged. */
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

/** A breaker that records every call and trips like the real one would on any charge only when asked to. */
function spyBreaker() {
  const log = [];
  return {
    log,
    charges: () => log.filter((e) => e.kind === "revert"),
    check: () => ({ ok: true, reason: null }),
    recordRevert: (x) => log.push({ kind: "revert", ...x }),
    recordSuccess: (x) => log.push({ kind: "success", ...x }),
  };
}

async function withSession({ mock, fetchImpl, urls, now, extra = {}, dir = null, breaker, haltFiles = [], fsImpl }, fn) {
  const own = dir === null;
  const d = dir ?? tempDir("apex-w68-r9-");
  try {
    const chainId = mock.state.chainId;
    const seq = chainId !== 1 ? { [`TESTBOT_SUBMIT_MODE_${chainId}`]: "sequencer", [`TESTBOT_SEQUENCER_URLS_${chainId}`]: SEQUENCER_URL } : {};
    const keyFile = fs.existsSync(path.join(d, "operator.key")) ? path.join(d, "operator.key") : writeKeyFile(d);
    const env = armedEnv("TESTBOT", { keyFile, chainId, extra: { ...CALLS, ...seq, ...(urls ? { [`TESTBOT_LIVE_RPC_URLS_${chainId}`]: urls.join(",") } : {}), ...extra } });
    const config = S.resolveLiveArming(env, { ...SPEC, defaultChainIds: [chainId] }).config;
    const session = await S.openEvmLiveSession({
      config, env, stateDir: path.join(d, "state"),
      deps: { fetchImpl, lockDir: path.join(d, "locks"), haltFiles, now, ...(breaker ? { breaker } : {}), ...(fsImpl ? { fsImpl } : {}) },
    });
    try {
      return await fn(session, { dir: d, config });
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
const signedTxs = (mock) => new Set([...mock.bundleTxs(), ...mock.state.sequencerLog.map((e) => e.hash)]);
const markOf = (dir, mock) => JSON.parse(fs.readFileSync(S.nonceMarkPath(path.join(dir, "state"), mock.state.chainId, mock.signer.address), "utf8"));

// ---------------------------------------------------------------------------------------------------------------
// P1-1 (a): a live bundle window never expires on the clock
// ---------------------------------------------------------------------------------------------------------------
for (const c of [
  { name: "R8-1b (BUNDLE_BLOCKS=1, DROP_AFTER_MS=15 s, one 12 s slot later)", blocks: "1", drop: "15000", dt: 16_000, head: 20_000_001n },
  { name: "R8-1a (BUNDLE_BLOCKS=12, default DROP_AFTER_MS=120 s, ten slots later)", blocks: "12", drop: null, dt: 121_000, head: 20_000_010n },
]) {
  test(`${c.name}: a private bundle whose target blocks are still ahead stays PENDING; no second signature at its nonce; it mines and settles clean (before: double-send, UNKNOWN_OUTCOME, FOREIGN_NONCE)`, async () => {
    let t = T0;
    const mock = createMockEvm({ headNumber: 20_000_000n, now: () => t, onCall: () => ({ result: `0x${word(1n)}` }) });
    const breaker = spyBreaker();
    const extra = { TESTBOT_BUNDLE_BLOCKS: c.blocks, ...(c.drop ? { TESTBOT_DROP_AFTER_MS: c.drop } : {}) };
    await withSession({ mock, fetchImpl: mock.fetchImpl, now: () => t, extra, breaker }, async (session) => {
      const r1 = await session.executeOne(plan(mock, { id: "p1", expectedProfitWei: 10n ** 17n }));
      assert.equal(r1.outcome, "BROADCAST", JSON.stringify(r1));
      t += c.dt;
      mock.state.headNumber = c.head;
      const r2 = await session.executePlans([plan(mock, { id: "p2", expectedProfitWei: 10n ** 17n, data: `${S.POLICY_SELECTORS.pegKeeperUpdate}${wordAddr(A(2))}` })]);
      assert.equal(r2.results[0].outcome, "BLOCKED_PENDING", JSON.stringify(r2.results[0]));
      assert.equal(session.statusFields().liveSigner.chains["1"].lastReconcile.state, "PENDING");
      assert.equal(signedTxs(mock).size, 1, "one signed transaction at nonce 0");
      // a halted chain (head frozen inside the window) an hour later: still pending, still one signature
      t += 3_600_000;
      assert.equal((await session.reconcile(1)).state, "PENDING");
      mock.mine(r1.txHash);
      assert.equal((await session.reconcile(1)).state, "MINED_SUCCESS");
      const r3 = await session.executeOne(plan(mock, { id: "p3", expectedProfitWei: 10n ** 17n, data: `${S.POLICY_SELECTORS.pegKeeperUpdate}${wordAddr(A(3))}` }));
      assert.equal(r3.outcome, "BROADCAST", JSON.stringify(r3));
      assert.equal(r3.nonce, 1);
      assert.deepEqual(breaker.charges(), [], "nothing charged");
    });
  });
}

test("expiry is by blocks: a frozen primary inside the window does not hold a record another verified endpoint shows is past maxBlockNumber + 1 (not before dropAfterMs)", async () => {
  let t = T0;
  const mock = createMockEvm({ headNumber: 20_000_000n, now: () => t, onCall: () => ({ result: `0x${word(1n)}` }) });
  let h2 = 20_000_000n;
  const ep = endpoints(mock, {
    [H1]: (b) => (b.method === "eth_getBlockByNumber" && b.params[0] === "latest" ? headOf(20_000_000n, ts(t)) : null),
    [H2]: (b) => (b.method === "eth_getBlockByNumber" && b.params[0] === "latest" ? headOf(h2, ts(t)) : null),
  });
  await withSession({ mock, fetchImpl: ep.fetchImpl, urls: [URL1, URL2], now: () => t }, async (session) => {
    const r1 = await session.executeOne(plan(mock, { id: "p1" }));
    assert.equal(r1.outcome, "BROADCAST", JSON.stringify(r1));
    assert.equal(session.journal(1).record().maxBlockNumber, "20000002");
    h2 = 20_000_004n;
    t += 60_000;
    assert.equal((await session.reconcile(1)).state, "PENDING", "inside dropAfterMs nothing else is read");
    t += 61_000;
    const out = await session.reconcile(1);
    assert.equal(out.state, "EXPIRED_UNMINED", JSON.stringify(out));
    assert.equal(out.stuckHead, undefined, "a block expiry, not the bogus-head path");
  });
});

// ---------------------------------------------------------------------------------------------------------------
// P1-1 (c): every endpoint is asked before a record is settled as dropped / expired
// ---------------------------------------------------------------------------------------------------------------
test("R8-1c: sequencer DROPPED_UNKNOWN: rpc1 evicted the transaction but rpc2 still has it -> PENDING_KNOWN, no second signature; it mines clean (before: nonce 0 signed twice, UNKNOWN_OUTCOME, FOREIGN_NONCE)", async () => {
  let t = T0;
  const mock = createMockEvm({ chainId: 8453, baseFeeWei: GWEI / 100n, estimateGas: 100_000n, headNumber: 25_000_000n, now: () => t, onCall: () => ({ result: `0x${word(1n)}` }) });
  const breaker = spyBreaker();
  let tx1 = null;
  const ep = endpoints(mock, {
    [H1]: (b) => (b.method === "eth_getTransactionByHash" ? { result: null } : null),
    [H2]: (b) => (b.method === "eth_getTransactionByHash" && tx1 && String(b.params[0]).toLowerCase() === tx1 ? { result: { hash: tx1, nonce: "0x0", blockNumber: null } } : null),
  });
  await withSession({ mock, fetchImpl: ep.fetchImpl, urls: [URL1, URL2], now: () => t, breaker }, async (session) => {
    const r1 = await session.executeOne(plan(mock, { id: "p1" }));
    assert.equal(r1.outcome, "BROADCAST", JSON.stringify(r1));
    tx1 = r1.txHash.toLowerCase();
    t += 121_000;
    mock.state.headNumber += 60n;
    const r2 = await session.executePlans([plan(mock, { id: "p2", data: `${S.POLICY_SELECTORS.pegKeeperUpdate}${wordAddr(A(2))}` })]);
    assert.equal(r2.results[0].outcome, "BLOCKED_PENDING", JSON.stringify(r2.results[0]));
    assert.equal(session.statusFields().liveSigner.chains["8453"].lastReconcile.state, "PENDING_KNOWN");
    assert.equal(mock.state.sequencerLog.length, 1);
    mock.mine(r1.txHash);
    assert.equal((await session.reconcile(8453)).state, "MINED_SUCCESS");
    const r3 = await session.executeOne(plan(mock, { id: "p3", data: `${S.POLICY_SELECTORS.pegKeeperUpdate}${wordAddr(A(3))}` }));
    assert.equal(r3.outcome, "BROADCAST", JSON.stringify(r3));
    assert.deepEqual(breaker.charges(), []);
  });
});

test("R8-1c (relays): a bogus-head record is not expired while any endpoint still knows the transaction; it expires once none does", async () => {
  let t = T0;
  const mock = createMockEvm({ headNumber: 20_000_005n, now: () => t, onCall: () => ({ result: `0x${word(1n)}` }) });
  let bogus = true;
  let rpc2Knows = true;
  let tx1 = null;
  const ep = endpoints(mock, {
    [H1]: (b) => {
      if (b.method === "eth_getBlockByNumber" && b.params[0] === "latest") return headOf(bogus ? 28_000_000n : 20_000_005n, ts(t));
      if (b.method === "eth_getTransactionByHash") return { result: null };
      return null;
    },
    [H2]: (b) => {
      if (b.method === "eth_getBlockByNumber" && b.params[0] === "latest") return bogus ? DOWN : headOf(20_000_005n, ts(t));
      if (b.method === "eth_getTransactionByHash") return { result: rpc2Knows && tx1 ? { hash: tx1 } : null };
      return null;
    },
  });
  await withSession({ mock, fetchImpl: ep.fetchImpl, urls: [URL1, URL2], now: () => t }, async (session) => {
    const r1 = await session.executeOne(plan(mock, { id: "bogus-head" }));
    assert.equal(r1.outcome, "BROADCAST", JSON.stringify(r1));
    tx1 = r1.txHash.toLowerCase();
    assert.equal(session.journal(1).record().maxBlockNumber, "28000002");
    bogus = false;
    t += 121_000;
    assert.equal((await session.reconcile(1)).state, "PENDING", "rpc2 still knows it");
    rpc2Knows = false;
    const out = await session.reconcile(1);
    assert.equal(out.state, "EXPIRED_UNMINED", JSON.stringify(out));
    assert.equal(out.stuckHead, true);
  });
});

// ---------------------------------------------------------------------------------------------------------------
// P1-1 (d)(e): every same-nonce candidate is remembered and accounted
// ---------------------------------------------------------------------------------------------------------------
test("R8-1e: a SUBMIT_REJECTED re-sign at the same nonce keeps the earlier hash; when the earlier one lands the next plan heals (before: BLOCKED_FOREIGN_NONCE)", async () => {
  let t = T0;
  const mock = createMockEvm({ headNumber: 20_000_000n, now: () => t, onCall: () => ({ result: `0x${word(1n)}` }) });
  const breaker = spyBreaker();
  let relaysDown = false;
  const fetchImpl = async (url, init) => {
    const body = JSON.parse(init.body);
    if (relaysDown && S.SUBMIT_METHODS.has(body.method)) return { ok: false, status: 503, text: async () => "relay down" };
    return mock.fetchImpl(url, init);
  };
  await withSession({ mock, fetchImpl, now: () => t, breaker }, async (session, { dir }) => {
    const r1 = await session.executeOne(plan(mock, { id: "p1" }));
    assert.equal(r1.outcome, "BROADCAST");
    mock.state.headNumber = 20_000_005n;
    t += 36_000;
    assert.equal((await session.reconcile(1)).state, "EXPIRED_UNMINED");
    relaysDown = true;
    const r2 = await session.executeOne(plan(mock, { id: "p2", data: `${S.POLICY_SELECTORS.pegKeeperUpdate}${wordAddr(A(2))}` }));
    assert.equal(r2.outcome, "SUBMIT_REJECTED");
    assert.equal(r2.nonce, 0);
    relaysDown = false;
    mock.state.headNumber = 20_000_009n;
    t += 36_000;
    assert.equal((await session.reconcile(1)).state, "EXPIRED_UNMINED");
    const m = markOf(dir, mock);
    mock.mine(r1.txHash);
    t += 12_000;
    const r3 = await session.executeOne(plan(mock, { id: "p3", data: `${S.POLICY_SELECTORS.pegKeeperUpdate}${wordAddr(A(3))}` }));
    assert.equal(r3.outcome, "BROADCAST", JSON.stringify(r3));
    assert.equal(r3.nonce, 1);
    assert.deepEqual(breaker.charges(), []);
    assert.equal(m.lastHash, r2.txHash.toLowerCase());
    assert.deepEqual(m.prior?.map((p) => p.hash), [r1.txHash.toLowerCase()], "the earlier same-nonce hash was kept");
  });
});

test("R8-1e (HALT): a SIGNED_NOT_SENT re-sign under HALT keeps the earlier hash; its late landing heals (before: BLOCKED_FOREIGN_NONCE)", async () => {
  let t = T0;
  const mock = createMockEvm({ headNumber: 20_000_000n, now: () => t, onCall: () => ({ result: `0x${word(1n)}` }) });
  const dir = tempDir("apex-w68-r9-halt-");
  const haltFile = path.join(dir, "HALT");
  let haltAt = null;
  let probes = 0;
  const fsImpl = {
    ...fs,
    statSync: (p, ...rest) => {
      if (p === haltFile) {
        probes += 1;
        if (haltAt !== null && probes >= haltAt) return { isFile: () => true };
        throw Object.assign(new Error("ENOENT"), { code: "ENOENT" });
      }
      return fs.statSync(p, ...rest);
    },
  };
  try {
    await withSession({ mock, fetchImpl: mock.fetchImpl, now: () => t, dir, haltFiles: [haltFile], fsImpl }, async (session) => {
      const r1 = await session.executeOne(plan(mock, { id: "p1" }));
      assert.equal(r1.outcome, "BROADCAST");
      mock.state.headNumber = 20_000_005n;
      t += 36_000;
      assert.equal((await session.reconcile(1)).state, "EXPIRED_UNMINED");
      probes = 0;
      haltAt = 3; // h0 and h1 pass, the pre-broadcast h2 sees the HALT file
      const r2 = await session.executeOne(plan(mock, { id: "p2", data: `${S.POLICY_SELECTORS.pegKeeperUpdate}${wordAddr(A(2))}` }));
      haltAt = null;
      assert.equal(r2.outcome, "HALTED", JSON.stringify(r2));
      assert.equal(r2.nonce, 0);
      const m = markOf(dir, mock);
      mock.mine(r1.txHash);
      t += 12_000;
      const r3 = await session.executeOne(plan(mock, { id: "p3", data: `${S.POLICY_SELECTORS.pegKeeperUpdate}${wordAddr(A(3))}` }));
      assert.equal(r3.outcome, "BROADCAST", JSON.stringify(r3));
      assert.equal(r3.nonce, 1);
      assert.deepEqual(m.prior?.map((p) => p.hash), [r1.txHash.toLowerCase()], "the earlier same-nonce hash was kept");
    });
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("R8-1e: an earlier same-nonce bundle that mines while the re-sign is journalled settles SUPERSEDED_BY_OWN: no UNKNOWN_OUTCOME, no FOREIGN_NONCE (before: NONCE_CONSUMED_BY_OTHER + worst-case charge + wedge)", async () => {
  let t = T0;
  const mock = createMockEvm({ headNumber: 20_000_000n, now: () => t, onCall: () => ({ result: `0x${word(1n)}` }) });
  const breaker = spyBreaker();
  await withSession({ mock, fetchImpl: mock.fetchImpl, now: () => t, breaker }, async (session, { dir }) => {
    const r1 = await session.executeOne(plan(mock, { id: "p1" }));
    assert.equal(r1.outcome, "BROADCAST");
    mock.state.headNumber = 20_000_005n;
    t += 36_000;
    assert.equal((await session.reconcile(1)).state, "EXPIRED_UNMINED");
    const r2 = await session.executeOne(plan(mock, { id: "p2", data: `${S.POLICY_SELECTORS.pegKeeperUpdate}${wordAddr(A(2))}` }));
    assert.equal(r2.outcome, "BROADCAST");
    assert.equal(r2.nonce, 0);
    mock.mine(r1.txHash); // the earlier bundle lands (a late landing a lagging node hid)
    const out = await session.reconcile(1);
    assert.equal(out.state, "SUPERSEDED_BY_OWN", JSON.stringify(out));
    assert.equal(out.minedHash, r1.txHash.toLowerCase());
    assert.deepEqual(breaker.charges(), [], "no UNKNOWN_OUTCOME for our own nonce");
    assert.deepEqual(markOf(dir, mock), { schema: "APEX_EVM_LIVE_NONCE_MARK_V1", next: 1, lastHash: null });
    const r3 = await session.executeOne(plan(mock, { id: "p3", data: `${S.POLICY_SELECTORS.pegKeeperUpdate}${wordAddr(A(3))}` }));
    assert.equal(r3.outcome, "BROADCAST", JSON.stringify(r3));
    assert.equal(r3.nonce, 1);
  });
});

test("R8-1d: a late-landing SUCCESS found through the nonce mark is measured like settleMined: its net loss is charged SUCCESS_NET_LOSS (before: healed with nothing charged)", async () => {
  let t = T0;
  const SEL_BAL = S.functionSelector("balanceOf(address)");
  const mock = createMockEvm({ headNumber: 20_000_000n, now: () => t, onCall: () => ({ result: `0x${word(5n * 10n ** 18n)}` }) });
  const breaker = spyBreaker();
  await withSession({ mock, fetchImpl: mock.fetchImpl, now: () => t, breaker }, async (session, { dir }) => {
    const r1 = await session.executeOne(plan(mock, { id: "p1", realizedProbe: { to: USDC, data: `${SEL_BAL}${wordAddr(mock.signer.address)}`, scaleNum: 1n, scaleDen: 1n } }));
    assert.equal(r1.outcome, "BROADCAST", JSON.stringify(r1));
    const atSign = markOf(dir, mock);
    mock.state.headNumber = 20_000_005n;
    t += 36_000;
    assert.equal((await session.reconcile(1)).state, "EXPIRED_UNMINED");
    mock.mine(r1.txHash, 1, 300_000n, 11n * GWEI); // lands late; the balance never moved: it delivered nothing
    const r2 = await session.executeOne(plan(mock, { id: "p2", data: `${S.POLICY_SELECTORS.pegKeeperUpdate}${wordAddr(A(2))}` }));
    assert.equal(r2.outcome, "BROADCAST", JSON.stringify(r2));
    assert.equal(r2.nonce, 1);
    const charges = breaker.charges();
    assert.equal(charges.length, 1, JSON.stringify(breaker.log, (_, v) => (typeof v === "bigint" ? v.toString() : v)));
    assert.equal(charges[0].outcome, "SUCCESS_NET_LOSS");
    assert.equal(charges[0].gasCostWei, 300_000n * 11n * GWEI);
    assert.equal(charges[0].hash.toLowerCase(), r1.txHash.toLowerCase());
    assert.equal(atSign.lastProbe?.realizedProbe?.to, USDC, "the mark kept the probe");
  });
});

// ---------------------------------------------------------------------------------------------------------------
// P1-2 (a): the per-endpoint receipt / probe clients share the chain-id check
// ---------------------------------------------------------------------------------------------------------------
test("R8-2b: an endpoint routed to Base after open is never read for a receipt or a realised-reward probe: no false SUCCESS_NET_LOSS (before: 2.52e15 wei charged)", async () => {
  let t = T0;
  const mock = createMockEvm({ headNumber: 20_000_000n, estimateGas: 200_000n, now: () => t, onCall: () => ({ result: `0x${word(100n * 10n ** 18n)}` }) });
  const breaker = spyBreaker();
  let phase = "open";
  let failRpc1Probe = false;
  const ep = endpoints(mock, {
    [H1]: (b) => (failRpc1Probe && b.method === "eth_call" && String(b.params?.[0]?.to).toLowerCase() === USDC ? DOWN : null),
    [H2]: (b) => {
      if (phase === "open") return DOWN;
      if (b.method === "eth_chainId") return { result: "0x2105" };
      if (b.method === "eth_call") return { result: `0x${word(0n)}` };
      return { result: null };
    },
  });
  await withSession({ mock, fetchImpl: ep.fetchImpl, urls: [URL1, URL2], now: () => t, breaker }, async (session) => {
    phase = "base";
    const SEL_BAL = S.functionSelector("balanceOf(address)");
    const r = await session.executeOne(plan(mock, { id: "win", realizedProbe: { to: USDC, data: `${SEL_BAL}${wordAddr(mock.signer.address)}`, scaleNum: 10n ** 12n, scaleDen: 1n } }));
    assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
    mock.mine(r.txHash, 1, 200_000n, 11n * GWEI);
    failRpc1Probe = true;
    const out = await session.reconcile(1);
    assert.equal(out.state, "MINED_SUCCESS", JSON.stringify(out));
    assert.equal(out.realizedProfitWei, null, "unreadable: unknown, never measured on Base");
    assert.deepEqual(breaker.charges(), []);
    assert.equal(ep.count(H2, "eth_call"), 0, "the misrouted endpoint is never read");
    assert.equal(ep.count(H2, "eth_getTransactionReceipt"), 0);
  });
});

// ---------------------------------------------------------------------------------------------------------------
// P1-2 (b): a chain-id proof expires; the re-check is never a sequential round trip
// ---------------------------------------------------------------------------------------------------------------
test("R8-2a: an endpoint verified at open and cleanly rerouted to Base later never serves the head fallback: STALE_HEAD, nothing signed (before: BROADCAST against Base, 4 bundles)", async () => {
  let t = T0;
  const mock = createMockEvm({ headNumber: 20_000_025n, now: () => t, onCall: () => ({ result: `0x${word(1n)}` }) });
  let rerouted = false;
  const ep = endpoints(mock, {
    [H1]: (b) => (b.method === "eth_getBlockByNumber" ? headOf(20_000_025n, ts(t) - (rerouted ? 31n : 0n)) : null),
    [H2]: (b) => {
      if (!rerouted) return b.method === "eth_getBlockByNumber" ? headOf(20_000_025n, ts(t)) : null;
      if (b.method === "eth_chainId") return { result: "0x2105" };
      if (b.method === "eth_getBlockByNumber") return headOf(28_000_000n, ts(t));
      if (b.method === "eth_estimateGas") return { result: "0x61a8" };
      if (b.method === "eth_getTransactionCount") return { result: "0x0" };
      return { result: "0x" };
    },
  });
  await withSession({ mock, fetchImpl: ep.fetchImpl, urls: [URL1, URL2], now: () => t }, async (session) => {
    rerouted = true;
    t += 331_000;
    const r = await session.executeOne(plan(mock, { id: "post-reroute" }));
    assert.equal(r.outcome, "STALE_HEAD", JSON.stringify(r));
    assert.equal(mock.state.relayLog.length, 0, "nothing sent");
    assert.equal(session.journal(1).record(), null);
    assert.ok(ep.count(H2, "eth_chainId") >= 1, "the expired proof was re-taken");
  });
});

test("createLiveReadRpc { chainId }: the proof is fresh for 15 s (no eth_chainId), refreshed in the background to 30 s (the call never waits), then re-taken IN PARALLEL with the call and a wrong chain's answer is discarded", async () => {
  let t = 0;
  let chainB = "0x1";
  let holdChain = null;
  const asked = [];
  const fetchImpl = async (url, init) => {
    const host = new URL(url).host;
    const body = JSON.parse(init.body);
    asked.push(`${host}:${body.method}`);
    if (body.method === "eth_chainId" && holdChain) await holdChain;
    const result = body.method === "eth_chainId" ? chainB : "0xb";
    return { ok: true, status: 200, text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, result }) };
  };
  const rpc = S.createLiveReadRpc(["https://b.live.invalid/x"], { fetchImpl, chainId: 1, now: () => t });
  assert.equal(await rpc.call("eth_blockNumber", []), "0xb");
  assert.deepEqual(asked, ["b.live.invalid:eth_chainId", "b.live.invalid:eth_blockNumber"], "first use: proved, then asked (round 8)");
  asked.length = 0;
  t = 14_000;
  assert.equal(await rpc.call("eth_blockNumber", []), "0xb");
  assert.deepEqual(asked, ["b.live.invalid:eth_blockNumber"], "fresh: no chain-id read");
  // ageing (15..30 s): the call is answered without waiting for the background re-check
  asked.length = 0;
  t = 20_000;
  let release;
  holdChain = new Promise((r) => {
    release = r;
  });
  assert.equal(await rpc.call("eth_blockNumber", []), "0xb", "answered while the re-check is still held");
  assert.deepEqual(asked, ["b.live.invalid:eth_chainId", "b.live.invalid:eth_blockNumber"]);
  release();
  holdChain = null;
  await new Promise((r) => setImmediate(r));
  assert.equal(rpc.isVerified(0), true);
  // expired (> 30 s since the last proof at t = 20 s): re-taken in parallel; both requests are out before either answers
  asked.length = 0;
  t = 51_000;
  holdChain = new Promise((r) => {
    release = r;
  });
  const pending = rpc.call("eth_blockNumber", []);
  await new Promise((r) => setImmediate(r));
  assert.deepEqual(asked, ["b.live.invalid:eth_chainId", "b.live.invalid:eth_blockNumber"], "no sequential round trip: both in flight");
  release();
  holdChain = null;
  assert.equal(await pending, "0xb");
  // a clean reroute after the proof expired: the call's answer is discarded
  chainB = "0x2105";
  t = 90_000;
  await assert.rejects(rpc.call("eth_blockNumber", []), (e) => e.code === "WRONG_CHAIN");
  await assert.rejects(rpc.callAt(0, "eth_blockNumber", []), (e) => e.code === "WRONG_CHAIN");
  assert.equal(rpc.isVerified(0), false);
});
