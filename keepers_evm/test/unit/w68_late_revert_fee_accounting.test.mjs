/**
 * W68 follow-up to the rollup L1 data fee (P2 of the cross-vendor review of PR #742): one accounting rule for a mined
 * transaction, whichever way it is found.
 *
 * A transaction settled unmined (EXPIRED_UNMINED / DROPPED_UNKNOWN) loses its pending journal record, the only place
 * that held the rollup fee it was signed against. If it lands reverted afterwards, the next send finds it through the
 * nonce mark. Before this fix that path charged the breaker gasUsed x effectiveGasPrice + the receipt's l1Fee only:
 * the operator fee was dropped, and a receipt without l1Fee charged no rollup fee at all. The mark now keeps the signed
 * bounds, and both paths charge S.landedCostWei.
 *
 * Offline: mock RPC, mock relays, throwaway keys, temp dirs. Nothing is sent anywhere.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";

import * as S from "../../evm_live_signer.mjs";
import { GWEI, SEQUENCER_URL, armedEnv, createMockEvm, tempDir, word, wordAddr, writeKeyFile } from "./live_harness.mjs";

const A = (n) => `0x${BigInt(n).toString(16).padStart(40, "0")}`;
const ETH = 10n ** 18n;
const TARGET = A(0x9001);
const CALLS = { TESTBOT_ALLOWED_CALLS_JSON: JSON.stringify([{ to: TARGET, selector: S.POLICY_SELECTORS.pegKeeperUpdate, maxValueWei: "0" }]) };
const CAP = 5n * ETH / 100n; // TESTBOT_MAX_TX_COST_ETH_<chain> = 0.05
const GAS = 210_000n * 12n * GWEI; // the mock's receipt: gasUsed x effectiveGasPrice = 2,520,000,000,000,000
const L1_READ = 10n ** 12n; // getL1FeeUpperBound
const L1_BOUND = 1_265_625_000_000n; // ...carried over the 2-block bundle window at +12.5% per block
const MARK_SCHEMA = "APEX_EVM_LIVE_NONCE_MARK_V1";

async function withDir(fn) {
  const dir = tempDir("apex-w68-late-");
  try {
    await fn(dir);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

const recordingBreaker = () => {
  const log = [];
  return { log, check: () => ({ ok: true, reason: null }), recordRevert: (x) => log.push(["revert", x.outcome, x.gasCostWei]), recordSuccess: (x) => log.push(["success", x.gasCostWei]) };
};

/** A mock chain (default Base, 0.01 gwei base fee) whose every simulated call returns 1. */
const chain = (over = {}) => createMockEvm({ chainId: 8453, baseFeeWei: GWEI / 100n, l1FeeUpperBoundWei: L1_READ, onCall: () => ({ result: `0x${word(1n)}` }), ...over });

/** An armed TESTBOT session: relays mode with bundleBlocks = 2 (the reviewer's setup) unless `sequencer`. */
async function open(dir, mock, { breaker, sequencer = false, now } = {}) {
  const chainId = mock.state.chainId;
  const keyFile = fs.existsSync(path.join(dir, "operator.key")) ? path.join(dir, "operator.key") : writeKeyFile(dir);
  const seq = sequencer ? { [`TESTBOT_SUBMIT_MODE_${chainId}`]: "sequencer", [`TESTBOT_SEQUENCER_URLS_${chainId}`]: SEQUENCER_URL } : {};
  const env = armedEnv("TESTBOT", { keyFile, chainId, extra: { ...CALLS, [`TESTBOT_MAX_TX_COST_ETH_${chainId}`]: "0.05", ...seq } });
  const spec = { botId: "testbot", prefix: "TESTBOT", armedKey: "TESTBOT_LIVE_ARMED", defaultChainIds: [1], requiresV3: () => false };
  const config = S.resolveLiveArming(env, spec).config;
  assert.equal(config.bundleBlocks, 2);
  assert.equal(config.chains.get(chainId).maxTxCostWei, CAP);
  return S.openEvmLiveSession({
    config, env, stateDir: path.join(dir, "state"),
    deps: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [], breaker, ...(now ? { now } : {}) },
  });
}

const plan = (mock, over = {}) => ({
  id: "p", source: "test", chainId: mock.state.chainId, kind: "EOA", to: TARGET,
  data: `${S.POLICY_SELECTORS.pegKeeperUpdate}${wordAddr(mock.signer.address)}`, value: 0n, expectedProfitWei: 10n ** 16n, ...over,
});

const markFileOf = (dir, mock) => S.nonceMarkPath(path.join(dir, "state"), mock.state.chainId, mock.signer.address);
const readMark = (dir, mock) => JSON.parse(fs.readFileSync(markFileOf(dir, mock), "utf8"));
const noTempFiles = (dir) => assert.deepEqual(fs.readdirSync(path.join(dir, "state")).filter((f) => f.endsWith(".tmp")), [], "no temp file left behind");

/** Broadcast one plan, then let its bundle window pass with no receipt anywhere: settled EXPIRED_UNMINED, uncharged. */
async function broadcastAndExpire(session, mock, breaker) {
  const r = await session.executeOne(plan(mock, { id: "first" }));
  assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
  mock.state.headNumber += 10n; // past maxBlockNumber + 1
  assert.equal((await session.reconcile(mock.state.chainId)).state, "EXPIRED_UNMINED");
  assert.equal(session.journal(mock.state.chainId).record(), null, "the journal record (and its fee fields) is gone");
  assert.deepEqual(breaker.log, [], "an expiry charges nothing");
  return r;
}

/**
 * What the breaker is charged for one reverted transaction on a fresh chain, found either from the pending journal
 * (`late: false`: mined before reconcile -> settleMined) or late through the nonce mark (`late: true`: expired first,
 * mined afterwards, discovered by the next send). `receipt(rc)` edits the mined receipt.
 */
async function chargedForRevert({ late, mockOver = {}, receipt = () => {}, beforeLateSend = () => {} }) {
  let out;
  await withDir(async (dir) => {
    const breaker = recordingBreaker();
    const mock = chain(mockOver);
    const session = await open(dir, mock, { breaker });
    try {
      let r;
      if (late) {
        r = await broadcastAndExpire(session, mock, breaker);
      } else {
        r = await session.executeOne(plan(mock, { id: "first" }));
        assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
      }
      mock.mine(r.txHash, 0);
      receipt(mock.state.receipts.get(r.txHash));
      if (late) {
        await beforeLateSend({ dir, mock, r });
        const next = await session.executeOne(plan(mock, { id: "second" }));
        assert.equal(next.outcome, "BROADCAST", JSON.stringify(next));
      } else {
        assert.equal((await session.reconcile(mock.state.chainId)).state, "MINED_REVERTED");
      }
      assert.equal(breaker.log.length, 1, JSON.stringify(breaker.log, (k, v) => (typeof v === "bigint" ? v.toString() : v)));
      assert.deepEqual(breaker.log[0].slice(0, 2), ["revert", "REVERTED"]);
      noTempFiles(dir);
      out = { wei: breaker.log[0][2], first: r };
    } finally {
      session.close();
    }
  });
  return out;
}

// ---------------------------------------------------------------------------------------------------------------
// The reviewer's two reproductions (Base 8453, relays, bundleBlocks = 2)
// ---------------------------------------------------------------------------------------------------------------
test("reviewer case 1: operator fee 5e14, receipt l1Fee present -> the late revert is charged the operator fee too (was 5e14 under)", async () => {
  const setup = { mockOver: { operatorFeeWei: 5n * 10n ** 14n }, receipt: (rc) => { rc.l1Fee = S.toQuantity(4n * 10n ** 12n); } };
  const journal = await chargedForRevert({ late: false, ...setup });
  const late = await chargedForRevert({ late: true, ...setup });
  assert.equal(journal.wei, 3_024_000_000_000_000n, "settleMined: gas + receipt l1Fee + operator-fee bound");
  assert.equal(late.wei, 3_024_000_000_000_000n, "the nonce-mark path charges the same (it charged 2,524,000,000,000,000)");
});

test("reviewer case 2: operator fee 0, receipt l1Fee omitted -> the late revert falls back to the signed bound (was zero rollup fee)", async () => {
  const journal = await chargedForRevert({ late: false });
  const late = await chargedForRevert({ late: true });
  assert.equal(journal.wei, 2_521_265_625_000_000n, "settleMined: gas + the whole signed fee");
  assert.equal(journal.wei, GAS + L1_BOUND);
  assert.equal(late.wei, 2_521_265_625_000_000n, "the nonce-mark path charges the same (it charged 2,520,000,000,000,000)");
});

// ---------------------------------------------------------------------------------------------------------------
// The invariant: both settlement paths charge by exactly the same rule
// ---------------------------------------------------------------------------------------------------------------
test("invariant: a revert costs the breaker the same from the journal and through the nonce mark, for every receipt shape", async () => {
  const receipts = {
    "no l1Fee": () => {},
    "l1Fee 0x0": (rc) => { rc.l1Fee = "0x0"; },
    "l1Fee garbage": (rc) => { rc.l1Fee = "garbage"; },
    "l1Fee a number": (rc) => { rc.l1Fee = 12; },
    "l1Fee below the bound": (rc) => { rc.l1Fee = S.toQuantity(9n * 10n ** 11n); },
    "l1Fee above the bound": (rc) => { rc.l1Fee = S.toQuantity(4n * 10n ** 12n); },
  };
  for (const operatorFeeWei of [0n, 7n, 5n * 10n ** 14n]) {
    for (const [name, edit] of Object.entries(receipts)) {
      for (const noPrice of [false, true]) {
        // a receipt without effectiveGasPrice is priced at the signed maxFeePerGas on both paths
        const receipt = (rc) => { edit(rc); if (noPrice) delete rc.effectiveGasPrice; };
        const journal = await chargedForRevert({ late: false, mockOver: { operatorFeeWei }, receipt });
        const late = await chargedForRevert({ late: true, mockOver: { operatorFeeWei }, receipt });
        const why = `operator fee ${operatorFeeWei}, ${name}${noPrice ? ", no effectiveGasPrice" : ""}`;
        assert.equal(late.wei, journal.wei, why);
        const gas = noPrice ? 210_000n * BigInt(journal.first.maxFeePerGas) : GAS;
        assert.ok(late.wei >= gas + (name.endsWith("above the bound") ? 4n * 10n ** 12n : 0n) + operatorFeeWei, `${why}: never below gas + operator fee`);
        assert.ok(late.wei > gas, `${why}: a rollup revert never charges zero rollup fee`);
      }
    }
  }
});

test("landedCostWei: gasUsed x effectiveGasPrice (the signed maxFeePerGas without one) + landedRollupFeeWei; {} adds nothing", () => {
  const rc = { gasUsed: "0x5", effectiveGasPrice: "0x3" };
  const rec = { maxFeePerGas: "9", l1FeeWei: "1000", operatorFeeWei: "7" };
  assert.equal(S.landedCostWei({}, rc), 15n);
  assert.equal(S.landedCostWei({}, { ...rc, l1Fee: "0xffff" }), 15n, "no signed rollup fee -> a receipt l1Fee adds nothing (every L1 record)");
  assert.equal(S.landedCostWei({}, { gasUsed: "0x5" }), 0n, "no price anywhere: unchanged for a mark without bounds");
  assert.equal(S.landedCostWei(rec, rc), 15n + 1_000n);
  assert.equal(S.landedCostWei(rec, { ...rc, l1Fee: "0x10" }), 15n + 16n + 7n);
  assert.equal(S.landedCostWei(rec, { gasUsed: "0x5", l1Fee: "0x10" }), 45n + 16n + 7n);
  assert.equal(S.landedCostWei(rec, {}), 1_000n);
});

// ---------------------------------------------------------------------------------------------------------------
// The mark is durable state: written atomically at sign time, read back after a restart, old files still load
// ---------------------------------------------------------------------------------------------------------------
test("the mark carries the signed bounds from the moment of signing, byte-identical after the expiry settle", () => withDir(async (dir) => {
  const breaker = recordingBreaker();
  const mock = chain({ operatorFeeWei: 5n * 10n ** 14n });
  const session = await open(dir, mock, { breaker });
  try {
    const r = await session.executeOne(plan(mock, { id: "first" }));
    assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
    const rec = session.journal(8453).record();
    assert.equal(rec.l1FeeWei, (L1_BOUND + 5n * 10n ** 14n).toString());
    // sign time: a settle whose mark write is lost (crash, full disk) leaves THIS file, so it must already hold the bounds
    const atSign = fs.readFileSync(markFileOf(dir, mock), "utf8");
    assert.deepEqual(JSON.parse(atSign), {
      schema: MARK_SCHEMA, next: 0, lastHash: r.txHash,
      lastBounds: { maxFeePerGas: r.maxFeePerGas, l1FeeWei: rec.l1FeeWei, operatorFeeWei: "500000000000000" },
    });
    mock.state.headNumber += 10n;
    assert.equal((await session.reconcile(8453)).state, "EXPIRED_UNMINED");
    assert.equal(fs.readFileSync(markFileOf(dir, mock), "utf8"), atSign);
    assert.ok(atSign.endsWith("}\n") && !atSign.includes("\r"));
    noTempFiles(dir);
  } finally {
    session.close();
  }
}));

test("restart between the expiry and the late revert: the new process charges from the mark on disk", () => withDir(async (dir) => {
  const mock = chain({ operatorFeeWei: 5n * 10n ** 14n });
  const b1 = recordingBreaker();
  let session = await open(dir, mock, { breaker: b1 });
  let r;
  try {
    r = await broadcastAndExpire(session, mock, b1);
  } finally {
    session.close();
  }
  // the process is gone: no in-memory record, no charged-hash set, no journal record. Only the mark file remains.
  mock.mine(r.txHash, 0);
  mock.state.receipts.get(r.txHash).l1Fee = S.toQuantity(4n * 10n ** 12n);
  const b2 = recordingBreaker();
  session = await open(dir, mock, { breaker: b2 });
  try {
    assert.equal((await session.reconcile(8453)).state, "CLEAR", "nothing in the journal points at the reverted transaction");
    assert.deepEqual(b2.log, []);
    const next = await session.executeOne(plan(mock, { id: "second" }));
    assert.equal(next.outcome, "BROADCAST", JSON.stringify(next));
    assert.deepEqual(b2.log, [["revert", "REVERTED", 3_024_000_000_000_000n]], "the same charge as without the restart");
    assert.deepEqual(b1.log, []);
  } finally {
    session.close();
  }
  // ...and a second restart does not charge it again (the healed mark names no hash, so the late-revert path cannot find it again)
  const b3 = recordingBreaker();
  session = await open(dir, mock, { breaker: b3 });
  try {
    await session.reconcile(8453);
    assert.deepEqual(b3.log.filter((e) => e[0] === "revert"), []);
  } finally {
    session.close();
  }
}));

test("an old-format mark (no bounds) still loads and fails SAFE on a rollup: never less than the per-transaction cost cap", async () => {
  const oldFormat = ({ dir, mock, r }) => {
    // exactly what the signer wrote before this change
    fs.writeFileSync(markFileOf(dir, mock), `${JSON.stringify({ schema: MARK_SCHEMA, next: 0, lastHash: r.txHash })}\n`);
  };
  // no recorded bound and no receipt fee: before this change the charge was gas only (zero rollup fee)
  let out = await chargedForRevert({ late: true, beforeLateSend: oldFormat });
  assert.equal(out.wei, CAP, "charged the whole 0.05 ETH cap (it charged 2,520,000,000,000,000)");
  assert.ok(out.wei >= (await chargedForRevert({ late: false })).wei, "never below what the journal path charges");
  // no recorded bound, receipt fee present: the operator fee is unknown, so still the cap
  out = await chargedForRevert({ late: true, beforeLateSend: oldFormat, mockOver: { operatorFeeWei: 5n * 10n ** 14n }, receipt: (rc) => { rc.l1Fee = S.toQuantity(4n * 10n ** 12n); } });
  assert.equal(out.wei, CAP);
  // a receipt that shows more than the cap is charged in full
  out = await chargedForRevert({ late: true, beforeLateSend: oldFormat, receipt: (rc) => { rc.l1Fee = S.toQuantity(6n * ETH / 100n); } });
  assert.equal(out.wei, GAS + 6n * ETH / 100n);
  // a receipt with no price and no fee at all still charges the cap, not zero
  out = await chargedForRevert({ late: true, beforeLateSend: oldFormat, receipt: (rc) => { delete rc.effectiveGasPrice; } });
  assert.equal(out.wei, CAP);
});

test("a mark whose bounds do not parse is treated as having none (fail safe), never as a zero fee", async () => {
  const good = { maxFeePerGas: "1000000000", l1FeeWei: "1265625000000", operatorFeeWei: "0" };
  const bad = [
    null, "x", 7, [], {}, { ...good, l1FeeWei: "0" }, { ...good, l1FeeWei: "-5" }, { ...good, l1FeeWei: 1265625000000 }, { ...good, l1FeeWei: "0x10" },
    { ...good, operatorFeeWei: "abc" }, { ...good, operatorFeeWei: undefined }, { ...good, maxFeePerGas: null }, { ...good, maxFeePerGas: "1e9" },
  ];
  for (const lastBounds of bad) {
    const out = await chargedForRevert({
      late: true,
      beforeLateSend: ({ dir, mock, r }) => fs.writeFileSync(markFileOf(dir, mock), `${JSON.stringify({ schema: MARK_SCHEMA, next: 0, lastHash: r.txHash, lastBounds })}\n`),
    });
    assert.equal(out.wei, CAP, `lastBounds ${JSON.stringify(lastBounds)}`);
  }
});

// ---------------------------------------------------------------------------------------------------------------
// Exactly once, and only for a revert
// ---------------------------------------------------------------------------------------------------------------
test("a late SUCCESS through the same path charges nothing and heals the mark (unchanged)", () => withDir(async (dir) => {
  const breaker = recordingBreaker();
  const mock = chain({ operatorFeeWei: 5n * 10n ** 14n });
  const session = await open(dir, mock, { breaker });
  try {
    const r = await broadcastAndExpire(session, mock, breaker);
    mock.mine(r.txHash, 1); // it landed after all, and succeeded
    mock.state.receipts.get(r.txHash).l1Fee = S.toQuantity(4n * 10n ** 12n);
    const next = await session.executeOne(plan(mock, { id: "second" }));
    assert.equal(next.outcome, "BROADCAST", JSON.stringify(next));
    assert.deepEqual(breaker.log, [], "no revert and no success is recorded for it");
    assert.equal(session.statusFields().liveSigner.stats.reverted, 0);
    const m = readMark(dir, mock);
    assert.equal(m.next, 1);
    assert.equal(m.lastHash, next.txHash, "the mark now names the new transaction, with its own bounds");
    assert.equal(m.lastBounds.l1FeeWei, session.journal(8453).record().l1FeeWei);
  } finally {
    session.close();
  }
}));

test("a late revert is charged once: not again on the next sends, and not after an UNKNOWN_OUTCOME worst-case charge", () => withDir(async (dir) => {
  const breaker = recordingBreaker();
  const mock = chain();
  const session = await open(dir, mock, { breaker, sequencer: true });
  try {
    const r = await session.executeOne(plan(mock, { id: "first" }));
    assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
    mock.state.nonce += 1n; // the nonce is consumed and no endpoint has a receipt for our hash
    const out = await session.reconcile(8453);
    assert.equal(out.state, "NONCE_CONSUMED_BY_OTHER");
    const worst = BigInt(r.gasLimit) * BigInt(r.maxFeePerGas) + (L1_READ * 1_125n + 999n) / 1_000n;
    assert.deepEqual(breaker.log, [["revert", "UNKNOWN_OUTCOME", worst]]);
    assert.equal(readMark(dir, mock).lastHashCharged, true);
    // the receipt shows up afterwards, reverted: the worst case already covers it
    mock.state.receipts.set(r.txHash, { transactionHash: r.txHash, blockNumber: S.toQuantity(mock.state.headNumber + 1n), status: "0x0", gasUsed: "0x33450", effectiveGasPrice: S.toQuantity(12n * GWEI) });
    const next = await session.executeOne(plan(mock, { id: "second" }));
    assert.equal(next.outcome, "BROADCAST", JSON.stringify(next));
    assert.equal(breaker.log.length, 1, "not charged twice");
  } finally {
    session.close();
  }
}));

// ---------------------------------------------------------------------------------------------------------------
// Chains without a separate data fee: nothing changes (mark bytes, reads, charge)
// ---------------------------------------------------------------------------------------------------------------
// The reads of broadcast -> expiry reconcile -> late-revert discovery + second broadcast, captured by running this
// fixture on the parent commit (2bf7d2c2).
const PLAN_READS = ["eth_getBlockByNumber", "eth_call", "eth_estimateGas", "eth_getTransactionCount", "eth_getTransactionCount"];
const PARENT_COMMIT_READS = [
  ...PLAN_READS,
  "eth_getTransactionReceipt", "eth_getTransactionCount", "eth_getBlockByNumber", "eth_getTransactionReceipt",
  ...PLAN_READS, "eth_getTransactionReceipt",
];

for (const chainId of [1, 42161]) {
  test(`chain ${chainId} late revert unchanged: same mark bytes, same reads, charged gasUsed x effectiveGasPrice`, () => withDir(async (dir) => {
    const breaker = recordingBreaker();
    const clock = () => 1_800_000_000_000; // W68 round 8: the mock head is stamped on the session clock
    const mock = chainId === 1 ? createMockEvm({ onCall: () => ({ result: `0x${word(1n)}` }), now: clock }) : chain({ chainId, now: clock });
    const session = await open(dir, mock, { breaker, now: clock });
    try {
      mock.state.readLog.length = 0;
      const r = await session.executeOne(plan(mock, { id: "first" }));
      assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
      const oldBytes = `{"schema":"${MARK_SCHEMA}","next":0,"lastHash":"${r.txHash}"}\n`;
      assert.equal(fs.readFileSync(markFileOf(dir, mock), "utf8"), oldBytes, "sign-time mark: the bytes the parent commit wrote");
      mock.state.headNumber += 10n;
      assert.equal((await session.reconcile(chainId)).state, "EXPIRED_UNMINED");
      assert.equal(fs.readFileSync(markFileOf(dir, mock), "utf8"), oldBytes, "settle-time mark: the bytes the parent commit wrote");
      mock.mine(r.txHash, 0);
      mock.state.receipts.get(r.txHash).l1Fee = "0xffffffffffff"; // not a field of this chain's receipts: ignored
      const next = await session.executeOne(plan(mock, { id: "second" }));
      assert.equal(next.outcome, "BROADCAST", JSON.stringify(next));
      assert.deepEqual(breaker.log, [["revert", "REVERTED", GAS]]);
      assert.deepEqual(mock.state.readLog, PARENT_COMMIT_READS);
      assert.deepEqual(mock.state.l1FeeLog, []);
      assert.equal(fs.readFileSync(markFileOf(dir, mock), "utf8"), `{"schema":"${MARK_SCHEMA}","next":1,"lastHash":"${next.txHash}"}\n`);
      const rec = session.journal(chainId).record();
      assert.equal("l1FeeWei" in rec, false);
      assert.equal("operatorFeeWei" in rec, false);
    } finally {
      session.close();
    }
  }));
}
