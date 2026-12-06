/**
 * W68 P1 (cross-vendor review of PR #743): a foreign transaction at `next + 1` after a HALT must be refused.
 *
 * The nonce mark { next, lastHash } may only name a hash this signer signed AT nonce `next`: foreignNonceProblem lets
 * the chain be exactly one nonce ahead only when that hash is found mined. The heal path (our own late-landed
 * transaction found) used to write { next: latest, lastHash: <the old hash> }, so the mark vouched for a hash that was
 * mined at `next - 1`. When no send replaced that mark (a HALT or a breaker trip right after the heal), a transaction
 * someone else sent with this key at the new `next` was absorbed as ours: the old hash is found mined, the mark moves
 * on, and the signer signs and broadcasts on top of it.
 *
 * Offline: mock RPC, mock relays, throwaway keys, temp dirs. Nothing is sent anywhere.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";

import * as S from "../../evm_live_signer.mjs";
import { armedEnv, createMockEvm, tempDir, word, wordAddr, writeKeyFile } from "./live_harness.mjs";

const TARGET = `0x${(0x9001).toString(16).padStart(40, "0")}`;
const CALLS = { TESTBOT_ALLOWED_CALLS_JSON: JSON.stringify([{ to: TARGET, selector: S.POLICY_SELECTORS.pegKeeperUpdate, maxValueWei: "0" }]) };
const MARK_SCHEMA = "APEX_EVM_LIVE_NONCE_MARK_V1";

async function withDir(fn) {
  const dir = tempDir("apex-w68-foreign-");
  try {
    await fn(dir);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

/** A breaker whose revert charge trips it and raises the HALT file (the kill switch an operator then clears). */
function haltingBreaker(haltFile, { tripOnRevert = true } = {}) {
  const b = {
    log: [],
    tripped: false,
    check: () => (b.tripped ? { ok: false, reason: "BREAKER_TRIPPED" } : { ok: true, reason: null }),
    recordRevert: (x) => {
      b.log.push(["revert", x.outcome, x.gasCostWei]);
      if (tripOnRevert) {
        b.tripped = true;
        fs.writeFileSync(haltFile, "breaker\n");
      }
    },
    recordSuccess: (x) => b.log.push(["success", x.gasCostWei]),
    clear: () => {
      b.tripped = false;
      fs.rmSync(haltFile, { force: true });
    },
  };
  return b;
}

/** The mock operator signer, counting every transaction it signs. */
function countingSigner(mock) {
  const s = mock.signer;
  const counter = { n: 0 };
  return { counter, signer: { ...s, signEip1559: (tx) => { counter.n += 1; return s.signEip1559(tx); } } };
}

async function open(dir, mock, { breaker, signer, events = [] }) {
  const keyFile = fs.existsSync(path.join(dir, "operator.key")) ? path.join(dir, "operator.key") : writeKeyFile(dir);
  const env = armedEnv("TESTBOT", { keyFile, chainId: 1, extra: { ...CALLS, TESTBOT_MAX_TX_COST_ETH_1: "0.05" } });
  const spec = { botId: "testbot", prefix: "TESTBOT", armedKey: "TESTBOT_LIVE_ARMED", defaultChainIds: [1], requiresV3: () => false };
  const config = S.resolveLiveArming(env, spec).config;
  return S.openEvmLiveSession({
    config, env, stateDir: path.join(dir, "state"),
    deps: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [path.join(dir, "HALT")], breaker, signer, onEvent: (e) => events.push(e) },
  });
}

const plan = (mock, id) => ({
  id, source: "test", chainId: 1, kind: "EOA", to: TARGET,
  data: `${S.POLICY_SELECTORS.pegKeeperUpdate}${wordAddr(mock.signer.address)}`, value: 0n, expectedProfitWei: 10n ** 16n,
});
const newChain = () => createMockEvm({ onCall: () => ({ result: `0x${word(1n)}` }) });
const markOf = (dir, mock) => JSON.parse(fs.readFileSync(S.nonceMarkPath(path.join(dir, "state"), 1, mock.signer.address), "utf8"));
const sends = (mock) => mock.state.relayLog.length;

/**
 * Our first transaction (nonce 0) is broadcast, expires unmined (settled, uncharged), then lands late REVERTED. The next
 * pass heals the mark and charges that revert once; the charge trips the breaker, which raises HALT, so the pass stops
 * before signing. Returns the state at that point.
 */
async function healThenHalt(dir) {
  const mock = newChain();
  const haltFile = path.join(dir, "HALT");
  const breaker = haltingBreaker(haltFile);
  const { counter, signer } = countingSigner(mock);
  const events = [];
  const session = await open(dir, mock, { breaker, signer, events });
  const first = await session.executeOne(plan(mock, "first"));
  assert.equal(first.outcome, "BROADCAST", JSON.stringify(first));
  mock.state.headNumber += 10n;
  assert.equal((await session.reconcile(1)).state, "EXPIRED_UNMINED");
  mock.mine(first.txHash, 0); // our own transaction lands after all, reverted: chain nonce 0 -> 1
  const halted = await session.executeOne(plan(mock, "second"));
  assert.equal(halted.outcome, "HALTED", JSON.stringify(halted));
  assert.equal(breaker.log.length, 1, "the late revert is charged exactly once");
  assert.deepEqual(breaker.log[0].slice(0, 2), ["revert", "REVERTED"]);
  assert.ok(events.some((e) => e.type === "LIVE_NONCE_MARK_HEALED" && e.hash === first.txHash));
  assert.equal(counter.n, 1, "only the first transaction was signed");
  return { mock, breaker, counter, signer, events, session, first, sendsBefore: sends(mock) };
}

// ---------------------------------------------------------------------------------------------------------------
// The finding
// ---------------------------------------------------------------------------------------------------------------
for (const restart of [false, true]) {
  test(`HALT right after a heal, then a foreign transaction at next + 1 -> FOREIGN_NONCE, nothing signed or sent${restart ? " (after a restart)" : ""}`, () => withDir(async (dir) => {
    let { mock, breaker, counter, signer, events, session, sendsBefore } = await healThenHalt(dir);
    try {
      mock.state.nonce += 1n; // someone else uses this key at nonce 1: the chain is now at 2
      breaker.clear(); // the operator clears the HALT
      if (restart) {
        session.close();
        session = await open(dir, mock, { breaker, signer, events });
      }
      const r = await session.executeOne(plan(mock, "third"));
      assert.equal(r.outcome, "BLOCKED_FOREIGN_NONCE", JSON.stringify(r));
      assert.match(r.reason, /^FOREIGN_NONCE: chain nonce 2 != journal 1/);
      assert.equal(counter.n, 1, "zero signatures");
      assert.equal(sends(mock), sendsBefore, "zero broadcasts");
      assert.equal(breaker.log.length, 1, "nothing charged again");
      assert.ok(events.some((e) => e.type === "LIVE_FOREIGN_NONCE" && e.expected === 1 && e.latest === 2));
      // it stays refused until the operator checks the wallet and removes the mark
      assert.equal((await session.executeOne(plan(mock, "fourth"))).outcome, "BLOCKED_FOREIGN_NONCE");
      assert.equal(counter.n, 1);
      // the healed mark accounts for nonce 1 and vouches for no hash: nothing this signer sent can be at nonce 1
      assert.deepEqual(markOf(dir, mock), { schema: MARK_SCHEMA, next: 1, lastHash: null });
    } finally {
      session.close();
    }
  }));
}

// ---------------------------------------------------------------------------------------------------------------
// The legitimate cases still proceed (no over-refusal)
// ---------------------------------------------------------------------------------------------------------------
for (const restart of [false, true]) {
  test(`HALT right after a heal, no foreign transaction -> the next pass sends at nonce 1, the late revert still charged once${restart ? " (after a restart)" : ""}`, () => withDir(async (dir) => {
    let { mock, breaker, counter, signer, events, session, sendsBefore } = await healThenHalt(dir);
    try {
      breaker.clear();
      if (restart) {
        session.close();
        session = await open(dir, mock, { breaker, signer, events });
      }
      const r = await session.executeOne(plan(mock, "third"));
      assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
      assert.equal(r.nonce, 1);
      assert.equal(counter.n, 2);
      assert.ok(sends(mock) > sendsBefore);
      assert.equal(breaker.log.length, 1, "the late revert is not charged a second time");
    } finally {
      session.close();
    }
  }));
}

test("own transaction lands while HALTed: found after the HALT clears, charged once, and the send proceeds at the next nonce", () => withDir(async (dir) => {
  const mock = newChain();
  const haltFile = path.join(dir, "HALT");
  const breaker = haltingBreaker(haltFile, { tripOnRevert: false });
  const { counter, signer } = countingSigner(mock);
  const session = await open(dir, mock, { breaker, signer });
  try {
    const first = await session.executeOne(plan(mock, "first"));
    assert.equal(first.outcome, "BROADCAST", JSON.stringify(first));
    fs.writeFileSync(haltFile, "operator\n"); // HALT while our transaction is in flight
    mock.state.headNumber += 10n;
    const cycle = await session.executePlans([plan(mock, "halted")]); // reconcile still runs; the send is refused
    assert.equal(cycle.results[0].outcome, "HALTED");
    assert.equal(session.journal(1).record(), null, "expired unmined while HALTed");
    mock.mine(first.txHash, 0); // ...and lands late, reverted
    assert.equal((await session.executeOne(plan(mock, "still halted"))).outcome, "HALTED");
    assert.deepEqual(breaker.log, [], "nothing is read or charged while HALTed");
    breaker.clear();
    const r = await session.executeOne(plan(mock, "second"));
    assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
    assert.equal(r.nonce, 1);
    assert.equal(breaker.log.length, 1);
    assert.deepEqual(breaker.log[0].slice(0, 2), ["revert", "REVERTED"]);
    mock.mine(r.txHash, 1);
    assert.equal((await session.reconcile(1)).state, "MINED_SUCCESS");
    const third = await session.executeOne(plan(mock, "third"));
    assert.equal(third.outcome, "BROADCAST", JSON.stringify(third));
    assert.equal(third.nonce, 2);
    assert.equal(breaker.log.filter((e) => e[0] === "revert").length, 1, "charged exactly once overall");
    assert.equal(counter.n, 3);
  } finally {
    session.close();
  }
}));

test("clean restart: own transaction mined, or dropped and never mined, with nothing foreign -> the next send proceeds", () => withDir(async (dir) => {
  const mock = newChain();
  const breaker = haltingBreaker(path.join(dir, "HALT"), { tripOnRevert: false });
  const { counter, signer } = countingSigner(mock);
  let session = await open(dir, mock, { breaker, signer });
  const first = await session.executeOne(plan(mock, "first"));
  assert.equal(first.outcome, "BROADCAST", JSON.stringify(first));
  mock.mine(first.txHash, 1);
  assert.equal((await session.reconcile(1)).state, "MINED_SUCCESS");
  assert.deepEqual(markOf(dir, mock), { schema: MARK_SCHEMA, next: 1, lastHash: null });
  session.close();
  session = await open(dir, mock, { breaker, signer });
  try {
    const second = await session.executeOne(plan(mock, "second"));
    assert.equal(second.outcome, "BROADCAST", JSON.stringify(second));
    assert.equal(second.nonce, 1);
    mock.state.headNumber += 10n; // dropped: never mined, the chain nonce stays at 1
    assert.equal((await session.reconcile(1)).state, "EXPIRED_UNMINED");
  } finally {
    session.close();
  }
  session = await open(dir, mock, { breaker, signer });
  try {
    const third = await session.executeOne(plan(mock, "third"));
    assert.equal(third.outcome, "BROADCAST", JSON.stringify(third));
    assert.equal(third.nonce, 1, "the dropped nonce is reused");
    assert.equal(counter.n, 3);
    assert.deepEqual(breaker.log, [["success", breaker.log[0][1]]]);
  } finally {
    session.close();
  }
}));

test("a foreign transaction at `next` with no own hash outstanding is refused (unchanged)", () => withDir(async (dir) => {
  const mock = newChain();
  const breaker = haltingBreaker(path.join(dir, "HALT"), { tripOnRevert: false });
  const { counter, signer } = countingSigner(mock);
  const session = await open(dir, mock, { breaker, signer });
  try {
    const first = await session.executeOne(plan(mock, "first"));
    mock.mine(first.txHash, 1);
    assert.equal((await session.reconcile(1)).state, "MINED_SUCCESS");
    mock.state.nonce += 1n; // foreign at nonce 1
    const before = sends(mock);
    const r = await session.executeOne(plan(mock, "second"));
    assert.equal(r.outcome, "BLOCKED_FOREIGN_NONCE", JSON.stringify(r));
    assert.equal(counter.n, 1);
    assert.equal(sends(mock), before);
  } finally {
    session.close();
  }
}));

// ---------------------------------------------------------------------------------------------------------------
// Review of PR #746 (P1): a breaker tripped DURING a pass (no HALT file) must stop that pass before anything is signed.
// Breakers such as the L2 revert cooldown trip without writing HALT; executeOne used to check the breaker only once,
// at the top, so a late-revert charge in the nonce heal or in the inline reconcile did not stop the same pass.
// ---------------------------------------------------------------------------------------------------------------

/** A breaker whose revert charge trips it WITHOUT raising any HALT file. */
function silentBreaker() {
  const b = {
    log: [],
    tripped: false,
    check: () => (b.tripped ? { ok: false, reason: "BREAKER: L2_CONSECUTIVE_REVERTS" } : { ok: true, reason: null }),
    recordRevert: (x) => {
      b.log.push(["revert", x.outcome, x.gasCostWei]);
      b.tripped = true;
    },
    recordSuccess: (x) => b.log.push(["success", x.gasCostWei]),
  };
  return b;
}

test("a late revert charged in the nonce heal trips the breaker (no HALT file) -> that pass stops before signing", () => withDir(async (dir) => {
  const mock = newChain();
  const breaker = silentBreaker();
  const { counter, signer } = countingSigner(mock);
  const session = await open(dir, mock, { breaker, signer });
  try {
    const first = await session.executeOne(plan(mock, "first"));
    assert.equal(first.outcome, "BROADCAST", JSON.stringify(first));
    mock.state.headNumber += 10n;
    assert.equal((await session.reconcile(1)).state, "EXPIRED_UNMINED");
    mock.mine(first.txHash, 0); // lands late, reverted
    const before = sends(mock);
    const r = await session.executeOne(plan(mock, "second"));
    assert.equal(r.outcome, "BREAKER", JSON.stringify(r));
    assert.match(r.reason, /L2_CONSECUTIVE_REVERTS/);
    assert.equal(fs.existsSync(path.join(dir, "HALT")), false, "no HALT file was involved");
    assert.equal(counter.n, 1, "zero new signatures");
    assert.equal(sends(mock), before, "zero new broadcasts");
    assert.equal(breaker.log.length, 1, "the late revert is charged exactly once");
    // the heal itself is kept: the mark accounts for nonce 1 and names no hash
    assert.deepEqual(markOf(dir, mock), { schema: MARK_SCHEMA, next: 1, lastHash: null });
    // the breaker stays tripped: later passes are refused at the top
    assert.equal((await session.executeOne(plan(mock, "third"))).outcome, "BREAKER");
    assert.equal(counter.n, 1);
    // once the breaker clears, the next send proceeds at nonce 1 and nothing is charged again
    breaker.tripped = false;
    const ok = await session.executeOne(plan(mock, "fourth"));
    assert.equal(ok.outcome, "BROADCAST", JSON.stringify(ok));
    assert.equal(ok.nonce, 1);
    assert.equal(breaker.log.length, 1);
  } finally {
    session.close();
  }
}));

test("a revert settled by the inline reconcile trips the breaker (no HALT file) -> that pass stops before signing", () => withDir(async (dir) => {
  const mock = newChain();
  const breaker = silentBreaker();
  const { counter, signer } = countingSigner(mock);
  const session = await open(dir, mock, { breaker, signer });
  try {
    const first = await session.executeOne(plan(mock, "first"));
    assert.equal(first.outcome, "BROADCAST", JSON.stringify(first));
    mock.mine(first.txHash, 0); // mined reverted while still journalled: executeOne's own reconcile settles it
    const before = sends(mock);
    const r = await session.executeOne(plan(mock, "second"));
    assert.equal(r.outcome, "BREAKER", JSON.stringify(r));
    assert.equal(counter.n, 1, "zero new signatures");
    assert.equal(sends(mock), before, "zero new broadcasts");
    assert.equal(breaker.log.filter((e) => e[0] === "revert").length, 1, "charged exactly once");
    assert.equal(session.journal(1).record(), null, "the reverted record was settled");
  } finally {
    session.close();
  }
}));

test("a success settled by the inline reconcile does not trip anything -> the pass proceeds (no over-refusal)", () => withDir(async (dir) => {
  const mock = newChain();
  const breaker = silentBreaker();
  const { counter, signer } = countingSigner(mock);
  const session = await open(dir, mock, { breaker, signer });
  try {
    const first = await session.executeOne(plan(mock, "first"));
    mock.mine(first.txHash, 1);
    const r = await session.executeOne(plan(mock, "second"));
    assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
    assert.equal(r.nonce, 1);
    assert.equal(counter.n, 2);
    assert.equal(breaker.log.filter((e) => e[0] === "revert").length, 0);
  } finally {
    session.close();
  }
}));
