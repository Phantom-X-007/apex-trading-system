/**
 * W69 (lane-b): reviewer nits left on the shared EVM live signer by #755. Every case fails on 4a2c3030.
 *   1 chainId TTL     the 30 s eth_chainId proof was aged on the wall clock alone, so a backward (NTP) step kept a
 *                     stale proof trusted for longer. Its age is now the larger of the wall-clock and the monotonic
 *                     elapsed time, and a wall clock that reads earlier than the proof expires it.
 *   2 pending status  statusFields() reports signedAtMs for the journalled transaction.
 *   3 charged         a charge was remembered in memory (late landing) or flagged on the journal record only, while the
 *                     nonce mark still named the hash uncharged: a crash before the settle finished made the restart
 *                     charge it again. `charged` is now fsync'd onto the mark's candidate BEFORE any settle.
 * Offline: in-memory fetch and the live harness mock chain. No network, no real key, no real send.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";

import * as S from "../../evm_live_signer.mjs";
import { GWEI, armedEnv, createMockEvm, tempDir, word, wordAddr, writeKeyFile } from "./live_harness.mjs";

const A = (n) => `0x${BigInt(n).toString(16).padStart(40, "0")}`;
const T0 = 1_796_600_000_000;
const TARGET = A(0x9001);
const CALLS = { TESTBOT_ALLOWED_CALLS_JSON: JSON.stringify([{ to: TARGET, selector: S.POLICY_SELECTORS.pegKeeperUpdate, maxValueWei: "0" }]) };
const SPEC = { botId: "testbot", prefix: "TESTBOT", armedKey: "TESTBOT_LIVE_ARMED", defaultChainIds: [1], requiresV3: () => false };
const plan = (n) => ({ id: `p${n}`, source: "test", chainId: 1, kind: "EOA", to: TARGET, data: `${S.POLICY_SELECTORS.pegKeeperUpdate}${wordAddr(A(n))}`, value: 0n, expectedProfitWei: 10n ** 16n });

/** One process lifetime on `dir` (the state survives it): open, run fn, close. Opening again on the same dir is a restart. */
async function life(dir, mock, { now, breaker, fsImpl }, fn) {
  const keyFile = fs.existsSync(path.join(dir, "operator.key")) ? path.join(dir, "operator.key") : writeKeyFile(dir);
  const env = armedEnv("TESTBOT", { keyFile, chainId: 1, extra: CALLS });
  const session = await S.openEvmLiveSession({
    config: S.resolveLiveArming(env, SPEC).config, env, stateDir: path.join(dir, "state"),
    deps: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [], now, ...(breaker ? { breaker } : {}), ...(fsImpl ? { fsImpl } : {}) },
  });
  try {
    return await fn(session);
  } finally {
    session.close();
  }
}
const spyBreaker = () => {
  const charges = [];
  return { charges, check: () => ({ ok: true, reason: null }), recordRevert: (x) => charges.push(x), recordSuccess: () => {} };
};
const markOf = (dir, mock) => JSON.parse(fs.readFileSync(S.nonceMarkPath(path.join(dir, "state"), 1, mock.signer.address), "utf8"));

// 1: the chain-id proof's TTL under a wall-clock step
for (const c of [
  { name: "60 s back while 31 s really pass: expired on the monotonic clock", wall: -29_000, mono: 31_000 },
  { name: "1 ms back (no monotonic clock injected): a wall clock earlier than the proof expires it", wall: -1, mono: null },
  { name: "10 s back while 20 s really pass (the wall clock still reads later than the proof): aged 20 s, re-checked", wall: 10_000, mono: 20_000, ageing: true },
]) {
  test(`chainId TTL: a backward wall-clock step never extends the proof. ${c.name} (before: trusted, no eth_chainId)`, async () => {
    let wall = T0;
    let mono = 5_000;
    let chain = "0x1";
    const asked = [];
    const fetchImpl = async (url, init) => {
      const body = JSON.parse(init.body);
      asked.push(body.method);
      return { ok: true, status: 200, text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, result: body.method === "eth_chainId" ? chain : "0xb" }) };
    };
    const rpc = S.createLiveReadRpc(["https://b.live.invalid/x"], { fetchImpl, chainId: 1, now: () => wall, ...(c.mono === null ? {} : { monoNow: () => mono }) });
    assert.equal(await rpc.call("eth_blockNumber", []), "0xb");
    asked.length = 0;
    wall += c.wall;
    mono += c.mono ?? 0;
    chain = "0x2105"; // rerouted to Base meanwhile
    if (c.ageing) {
      // 15..30 s old: answered at once, re-checked in the background, and the failed check unverifies the endpoint
      assert.equal(await rpc.call("eth_blockNumber", []), "0xb");
      await new Promise((r) => setImmediate(r));
      assert.equal(rpc.isVerified(0), false);
    } else {
      await assert.rejects(rpc.call("eth_blockNumber", []), (e) => e.wrongChain === true, "the stale proof was trusted");
    }
    assert.ok(asked.includes("eth_chainId"), "the proof was re-taken");
  });
}

// 2: pending status
test("pending status: statusFields() reports signedAtMs, the wall-clock ms the transaction was signed at (before: absent)", async () => {
  let t = T0;
  const mock = createMockEvm({ headNumber: 20_000_000n, now: () => t, onCall: () => ({ result: `0x${word(1n)}` }) });
  const dir = tempDir("apex-w69-nits-");
  try {
    await life(dir, mock, { now: () => t }, async (session) => {
      assert.equal(session.statusFields().liveSigner.chains["1"].pending, null);
      const r = await session.executeOne(plan(1));
      t += 5_000;
      assert.deepEqual(session.statusFields().liveSigner.chains["1"].pending, { hash: r.txHash.toLowerCase(), nonce: 0, state: "BROADCAST", signedAtMs: T0 });
    });
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

// 3: `charged` is durable before the settle; a restart neither charges twice nor loses the charge
const PENDING = "live_pending_tx_";
/** fs whose step `at` fails from the moment `dying.on` is set (the process dies there; the session is then abandoned). */
const crashFs = (dying, at) => ({
  ...fs,
  rmSync: (p, o) => {
    const hit = dying.on && String(p).includes(PENDING);
    if (hit && at === "before journal remove") throw new Error("crash");
    fs.rmSync(p, o);
    if (hit && at === "after journal remove") throw new Error("crash");
  },
  writeSync: (fd, text, ...rest) => {
    if (dying.on && String(text).includes(at === "mark heal" ? '"lastHash":null' : at === "mark flag" ? "NONCE_MARK" : PENDING)) throw new Error("crash");
    return fs.writeSync(fd, text, ...rest);
  },
});
for (const c of [
  { name: "a journalled revert, crash after the journal record is removed and before the mark moves", at: "after journal remove", resign: false, flagged: "lastHashCharged" },
  { name: "an earlier same-nonce revert found by reconcile (SUPERSEDED_BY_OWN), crash before the journal record is removed", at: "before journal remove", resign: true, flagged: "prior" },
  { name: "a late revert found by the nonce heal, crash before the healed mark is written", at: "mark heal", resign: false, expire: true, flagged: "lastHashCharged" },
  { name: "a journalled revert whose flag cannot reach the mark: nothing is removed (CHARGED_FLAG_UNWRITABLE)", at: "mark flag", resign: false, flagged: null },
]) {
  test(`charged: ${c.name}: the restart does not charge it again (before: 2 charges)`, async () => {
    let t = T0;
    const mock = createMockEvm({ headNumber: 20_000_000n, now: () => t, onCall: () => ({ result: `0x${word(1n)}` }) });
    const breaker = spyBreaker(); // outlives the process, like the bots' persisted breaker state
    const dying = { on: false };
    const dir = tempDir("apex-w69-nits-");
    try {
      let h1;
      await life(dir, mock, { now: () => t, breaker, fsImpl: crashFs(dying, c.at) }, async (session) => {
        const r1 = await session.executeOne(plan(1));
        assert.equal(r1.outcome, "BROADCAST", JSON.stringify(r1));
        h1 = r1.txHash.toLowerCase();
        if (c.resign || c.expire) {
          mock.state.headNumber = 20_000_005n;
          t += 36_000;
          assert.equal((await session.reconcile(1)).state, "EXPIRED_UNMINED");
        }
        if (c.resign) assert.equal((await session.executeOne(plan(2))).nonce, 0, "re-signed at the same nonce");
        mock.mine(h1, 0, 300_000n, 11n * GWEI);
        dying.on = true;
        if (c.expire) assert.match((await session.executeOne(plan(2))).reason, /NONCE_MARK_UNWRITABLE/);
        else assert.deepEqual(await session.reconcile(1), { state: "SETTLE_FAILED", hash: c.resign ? session.journal(1).record().hash : h1, ...(c.flagged ? {} : { reason: "CHARGED_FLAG_UNWRITABLE" }) });
        assert.equal(breaker.charges.length, 1);
        const m = markOf(dir, mock);
        if (!c.flagged) assert.equal(session.journal(1).load().record?.breakerCharged, true, "the journal record is still on disk, flagged");
        else assert.equal(c.flagged === "prior" ? m.prior?.find((p) => p.hash === h1)?.charged : m.lastHashCharged, true, `charged is on disk before the settle: ${JSON.stringify(m)}`);
      });
      await life(dir, mock, { now: () => t, breaker }, async (session) => {
        const r = await session.executeOne(plan(3));
        assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
        assert.equal(r.nonce, 1, "the mark healed past the mined nonce");
      });
      assert.deepEqual(breaker.charges.map((x) => [x.outcome, x.hash.toLowerCase(), x.gasCostWei]), [["REVERTED", h1, 300_000n * 11n * GWEI]], "charged exactly once across the restart");
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
}

test("charged: a charge that never reached the breaker is not flagged; the next pass charges it once (before: skipped for the rest of the session)", async () => {
  let t = T0;
  const mock = createMockEvm({ headNumber: 20_000_000n, now: () => t, onCall: () => ({ result: `0x${word(1n)}` }) });
  const breaker = spyBreaker();
  let failOnce = true;
  const flaky = { ...breaker, recordRevert: (x) => {
    if (!failOnce) return breaker.recordRevert(x);
    failOnce = false;
    throw new Error("breaker state unwritable");
  } };
  const dir = tempDir("apex-w69-nits-");
  try {
    await life(dir, mock, { now: () => t, breaker: flaky }, async (session) => {
      const r1 = await session.executeOne(plan(1));
      mock.state.headNumber = 20_000_005n;
      t += 36_000;
      assert.equal((await session.reconcile(1)).state, "EXPIRED_UNMINED");
      mock.mine(r1.txHash, 0, 300_000n, 11n * GWEI);
      assert.equal((await session.executeOne(plan(2))).outcome, "ERROR");
      assert.equal(markOf(dir, mock).lastHashCharged, undefined, "nothing is flagged before the charge is made");
      const r2 = await session.executeOne(plan(2));
      assert.equal(r2.outcome, "BROADCAST", JSON.stringify(r2));
      assert.equal(breaker.charges.length, 1, "the charge was not lost");
    });
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
