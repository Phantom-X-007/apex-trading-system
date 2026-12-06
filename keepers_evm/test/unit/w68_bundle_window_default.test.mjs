/**
 * W68: the shared EVM signer's private-relay bundle window defaults to ONE block (was 3).
 *
 * Only one transaction may be in flight per chain, and an unlanded relay bundle keeps that slot until
 * head > maxBlockNumber + 1. With a 3-block window every miss blinded the chain for 4 heads after the send (a new plan
 * could first go out at head + 5); with 1 block it is 2 heads (head + 3). The same window drives the base-fee and the
 * rollup L1-fee bounds (+12.5% per block), so they now carry one block (x1.125) instead of three (x1.42).
 * `<PREFIX>_BUNDLE_BLOCKS=3` keeps the old behaviour exactly; the value stays validated to 1..25.
 *
 * Offline: mock RPC, mock relays, throwaway keys, temp dirs. Nothing is sent anywhere.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";

import * as S from "../../evm_live_signer.mjs";
import { GWEI, armedEnv, createMockEvm, tempDir, word, wordAddr, writeKeyFile } from "./live_harness.mjs";

const A = (n) => `0x${BigInt(n).toString(16).padStart(40, "0")}`;
const TARGET = A(0x9001);
const CALLS = { TESTBOT_ALLOWED_CALLS_JSON: JSON.stringify([{ to: TARGET, selector: S.POLICY_SELECTORS.pegKeeperUpdate, maxValueWei: "0" }]) };
const SPEC = { botId: "testbot", prefix: "TESTBOT", armedKey: "TESTBOT_LIVE_ARMED", defaultChainIds: [1], requiresV3: () => false };
const L1_READ = 10n ** 12n; // the mock's getL1FeeUpperBound on Base
const up = (x) => (x * 1_125n + 999n) / 1_000n; // the signer's per-block +12.5%, rounded up
const carry = (x, blocks) => { let v = x; for (let i = 0; i < blocks; i++) v = up(v); return v; };

async function withDir(fn) {
  const dir = tempDir("apex-w68-window-");
  try {
    return await fn(dir);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

const recordingBreaker = () => {
  const log = [];
  return { log, check: () => ({ ok: true, reason: null }), recordRevert: (x) => log.push(["revert", x.outcome, x.gasCostWei]), recordSuccess: (x) => log.push(["success", x.gasCostWei]) };
};

/** A mock chain whose every simulated call returns 1 (Ethereum unless `chainId`). */
const chain = (over = {}) => createMockEvm({ chainId: 1, l1FeeUpperBoundWei: L1_READ, onCall: () => ({ result: `0x${word(1n)}` }), ...over });

/** The armed env, with TESTBOT_BUNDLE_BLOCKS unset (`blocks` undefined: the default) or set to `blocks`. */
function envFor(dir, chainId, blocks, extra = {}) {
  const keyFile = fs.existsSync(path.join(dir, "operator.key")) ? path.join(dir, "operator.key") : writeKeyFile(dir);
  const env = armedEnv("TESTBOT", { keyFile, chainId, extra: { ...CALLS, ...extra } });
  delete env.TESTBOT_BUNDLE_BLOCKS; // the harness pins 2; this file tests the default and explicit values
  if (blocks !== undefined) env.TESTBOT_BUNDLE_BLOCKS = String(blocks);
  return env;
}

async function open(dir, mock, { blocks, breaker = recordingBreaker(), extra = {} } = {}) {
  const env = envFor(dir, mock.state.chainId, blocks, extra);
  const config = S.resolveLiveArming(env, SPEC).config;
  assert.equal(config.bundleBlocks, blocks ?? 1);
  const session = await S.openEvmLiveSession({
    config, env, stateDir: path.join(dir, "state"),
    deps: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [], breaker },
  });
  return { session, config, breaker };
}

const plan = (mock, id = "p", over = {}) => ({
  id, source: "test", chainId: mock.state.chainId, kind: "EOA", to: TARGET,
  data: `${S.POLICY_SELECTORS.pegKeeperUpdate}${wordAddr(mock.signer.address)}`, value: 0n, expectedProfitWei: 10n ** 16n, ...over,
});

const bundleBlocksSent = (mock) => mock.state.relayLog.filter((e) => e.method === "eth_sendBundle").map((e) => BigInt(e.params[0].blockNumber));

/**
 * Broadcast at head h0, never land it, then walk the head forward one block at a time trying a new plan at every
 * head (the runner's path: executePlans reconciles first). Returns how many heads after h0 refused the new plan,
 * the head at which the expiry settled, and the second broadcast.
 */
async function blindAfterMiss(blocks) {
  return withDir(async (dir) => {
    const mock = chain();
    const { session, breaker } = await open(dir, mock, { blocks });
    try {
      const h0 = mock.state.headNumber;
      const first = await session.executeOne(plan(mock, "first"));
      assert.equal(first.outcome, "BROADCAST", JSON.stringify(first));
      let blind = 0;
      for (let k = 1n; k <= 10n; k++) {
        mock.state.headNumber = h0 + k;
        const { results: [r] } = await session.executePlans([plan(mock, `retry-${k}`)]);
        if (r.outcome === "BLOCKED_PENDING") {
          blind += 1;
          assert.equal(session.journal(1).record().hash, first.txHash);
          continue;
        }
        assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
        assert.equal(session.statusFields().liveSigner.stats.dropped, 1, "the miss settled EXPIRED_UNMINED exactly once");
        assert.equal(r.nonce, first.nonce, "the expired bundle's nonce is reused");
        assert.deepEqual(breaker.log, [], "an expiry charges nothing");
        return { blind, freeAt: k, maxBlock: BigInt(first.targetBlocks.at(-1)) - h0 };
      }
      throw new Error("the chain never unblocked");
    } finally {
      session.close();
    }
  });
}

// ---------------------------------------------------------------------------------------------------------------
// Default and validation
// ---------------------------------------------------------------------------------------------------------------
test("default: DEFAULT_BUNDLE_BLOCKS is 1 in the config and in a bare submitter; 1..25 still validated", () => withDir(async (dir) => {
  assert.equal(S.DEFAULT_BUNDLE_BLOCKS, 1);
  assert.equal(S.resolveLiveArming(envFor(dir, 1, undefined), SPEC).config.bundleBlocks, 1);
  assert.equal(S.resolveLiveArming(envFor(dir, 1, ""), SPEC).config.bundleBlocks, 1, "empty = default");
  for (const ok of [1, 3, 25]) assert.equal(S.resolveLiveArming(envFor(dir, 1, ok), SPEC).config.bundleBlocks, ok);
  for (const bad of ["0", "26", "2.5", "-1", "x"]) {
    assert.throws(() => S.resolveLiveArming(envFor(dir, 1, bad), SPEC), /TESTBOT_BUNDLE_BLOCKS/, `refused: ${bad}`);
  }
  const sub = S.createSubmitter({ chainId: 1, mode: "relays", relays: [{ name: "r", endpoint: "e", url: "https://relay.live.invalid", method: "eth_sendBundle" }], authSigner: {} });
  assert.equal(sub.bundleBlocks, 1);
}));

test("default: the bundle targets exactly head+1 on every relay and the journal's maxBlockNumber is head+1", () => withDir(async (dir) => {
  const mock = chain();
  const { session } = await open(dir, mock);
  try {
    const h0 = mock.state.headNumber;
    const r = await session.executeOne(plan(mock));
    assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
    assert.deepEqual(r.targetBlocks, [(h0 + 1n).toString()]);
    assert.deepEqual(bundleBlocksSent(mock), [h0 + 1n, h0 + 1n], "two relays, one bundle each, both for head+1");
    const rec = session.journal(1).record();
    assert.equal(rec.maxBlockNumber, (h0 + 1n).toString());
    assert.equal(rec.headBlock, h0.toString());
    assert.equal(rec.expiring, true);
  } finally {
    session.close();
  }
}));

test("explicit TESTBOT_BUNDLE_BLOCKS=3: targets head+1..head+3 and maxBlockNumber head+3, exactly as before", () => withDir(async (dir) => {
  const mock = chain();
  const { session } = await open(dir, mock, { blocks: 3 });
  try {
    const h0 = mock.state.headNumber;
    const r = await session.executeOne(plan(mock));
    assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
    assert.deepEqual(r.targetBlocks, [h0 + 1n, h0 + 2n, h0 + 3n].map(String));
    assert.deepEqual(bundleBlocksSent(mock).sort(), [h0 + 1n, h0 + 1n, h0 + 2n, h0 + 2n, h0 + 3n, h0 + 3n]);
    assert.equal(session.journal(1).record().maxBlockNumber, (h0 + 3n).toString());
  } finally {
    session.close();
  }
}));

// ---------------------------------------------------------------------------------------------------------------
// Blocks blind after a miss: before (3) / after (1)
// ---------------------------------------------------------------------------------------------------------------
test("blocks blind after a miss: 4 heads with 3 blocks (before) -> 2 heads with the 1-block default (after)", async () => {
  const before = await blindAfterMiss(3);
  const after = await blindAfterMiss(undefined);
  assert.deepEqual(before, { blind: 4, freeAt: 5n, maxBlock: 3n }, "3 blocks: expiry once head > h0+3+1, new send at h0+5");
  assert.deepEqual(after, { blind: 2, freeAt: 3n, maxBlock: 1n }, "1 block: expiry once head > h0+1+1, new send at h0+3");
  for (const n of [2, 5]) {
    const r = await blindAfterMiss(n);
    assert.deepEqual(r, { blind: n + 1, freeAt: BigInt(n + 2), maxBlock: BigInt(n) }, `${n} blocks`);
  }
});

test("reconcile on the default window: PENDING until head > target + 1 (untilBlock = target), then EXPIRED_UNMINED", () => withDir(async (dir) => {
  const mock = chain();
  const { session } = await open(dir, mock);
  try {
    const h0 = mock.state.headNumber;
    const r = await session.executeOne(plan(mock));
    assert.equal(r.outcome, "BROADCAST");
    for (const head of [h0, h0 + 1n, h0 + 2n]) {
      mock.state.headNumber = head;
      assert.deepEqual(await session.reconcile(1), { state: "PENDING", hash: r.txHash, untilBlock: (h0 + 1n).toString() }, `head ${head - h0}`);
    }
    mock.state.headNumber = h0 + 3n;
    assert.deepEqual(await session.reconcile(1), { state: "EXPIRED_UNMINED", hash: r.txHash });
    assert.equal(session.journal(1).record(), null);
  } finally {
    session.close();
  }
}));

// ---------------------------------------------------------------------------------------------------------------
// Window fee bounds: base fee and rollup L1 fee carried over the configured number of blocks
// ---------------------------------------------------------------------------------------------------------------
test("window base-fee bound: one x1.125 step by default, three with TESTBOT_BUNDLE_BLOCKS=3 (refusal reason reads it)", () => withDir(async (dir) => {
  const base = 55n * GWEI; // under Ethereum's 60 gwei cap, above it after one +12.5% step: the refusal names the window bound
  for (const [blocks, steps] of [[undefined, 1], [3, 3], [1, 1]]) {
    const mock = chain({ baseFeeWei: base });
    const { session } = await open(dir, mock, { blocks });
    try {
      const r = await session.executeOne(plan(mock));
      assert.equal(r.outcome, "GAS_CAP");
      assert.equal(r.reason, `WINDOW_BASE_FEE_ABOVE_CAP: ${carry(base, steps)} > ${60n * GWEI}`);
    } finally {
      session.close();
    }
  }
  assert.equal(carry(base, 1), 61_875_000_000n);
  assert.equal(carry(base, 3), 78_310_546_875n);
}));

test("window base-fee bound: a base fee the 3-block window refused now fits the 1-block window", () => withDir(async (dir) => {
  // 50 gwei: x1.125 = 56.25 (+0.01 min priority) fits the 60 gwei cap; x1.42 = 71.19 did not
  const base = 50n * GWEI;
  const outcome = async (blocks) => {
    const mock = chain({ baseFeeWei: base });
    const { session } = await open(dir, mock, { blocks, extra: { TESTBOT_MAX_TX_COST_ETH_1: "0.05" } });
    try {
      return await session.executeOne(plan(mock, "p", { expectedProfitWei: 10n ** 17n }));
    } finally {
      session.close();
    }
  };
  const before = await outcome(3);
  assert.equal(before.outcome, "GAS_CAP");
  assert.match(before.reason, /^WINDOW_BASE_FEE_ABOVE_CAP: 71191406250 > 60000000000$/);
  fs.rmSync(path.join(dir, "state"), { recursive: true, force: true });
  const after = await outcome(undefined);
  assert.equal(after.outcome, "BROADCAST", JSON.stringify(after));
  assert.ok(BigInt(after.maxPriorityFeePerGas) <= 60n * GWEI - carry(base, 1), "the bid fits in the headroom the 1-block bound leaves");
}));

test("rollup L1-fee carry on Base: one x1.125 step by default, three with TESTBOT_BUNDLE_BLOCKS=3", () => withDir(async (dir) => {
  for (const [blocks, steps] of [[undefined, 1], [3, 3]]) {
    const mock = chain({ chainId: 8453, baseFeeWei: GWEI / 100n });
    const { session } = await open(dir, mock, { blocks, extra: { TESTBOT_MAX_TX_COST_ETH_8453: "0.05" } });
    try {
      const r = await session.executeOne(plan(mock));
      assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
      assert.equal(r.l1FeeWei, carry(L1_READ, steps).toString());
      assert.equal(session.journal(8453).record().l1FeeWei, carry(L1_READ, steps).toString());
      assert.equal(session.journal(8453).record().maxBlockNumber, (mock.state.headNumber + BigInt(steps)).toString());
    } finally {
      session.close();
    }
    fs.rmSync(path.join(dir, "state"), { recursive: true, force: true });
  }
  assert.equal(carry(L1_READ, 1), 1_125_000_000_000n);
  assert.equal(carry(L1_READ, 3), 1_423_828_125_000n);
}));

// ---------------------------------------------------------------------------------------------------------------
// Landing paths on the default window
// ---------------------------------------------------------------------------------------------------------------
test("a bundle that lands inside the 1-block window is settled normally (MINED_SUCCESS, charged as a success once)", () => withDir(async (dir) => {
  const mock = chain();
  const { session, breaker } = await open(dir, mock);
  try {
    const r = await session.executeOne(plan(mock));
    assert.equal(r.outcome, "BROADCAST");
    mock.mine(r.txHash, 1);
    mock.state.headNumber += 1n;
    const rec = await session.reconcile(1);
    assert.equal(rec.state, "MINED_SUCCESS");
    assert.equal(session.journal(1).record(), null);
    assert.equal(breaker.log.filter((e) => e[0] === "success").length, 1);
    assert.equal(breaker.log.filter((e) => e[0] === "revert").length, 0);
    const next = await session.executeOne(plan(mock, "next"));
    assert.equal(next.outcome, "BROADCAST", "the chain is free the very next pass");
    assert.equal(next.nonce, r.nonce + 1);
  } finally {
    session.close();
  }
}));

test("a late landing after the 1-block expiry is still charged exactly once (PR #743 / #746 path)", () => withDir(async (dir) => {
  const mock = chain();
  const { session, breaker } = await open(dir, mock);
  try {
    const h0 = mock.state.headNumber;
    const r = await session.executeOne(plan(mock, "first"));
    assert.equal(r.outcome, "BROADCAST");
    mock.state.headNumber = h0 + 3n;
    assert.equal((await session.reconcile(1)).state, "EXPIRED_UNMINED");
    assert.deepEqual(breaker.log, []);
    mock.mine(r.txHash, 0); // lands reverted after the window: found through the nonce mark by the next send
    const next = await session.executeOne(plan(mock, "second"));
    assert.equal(next.outcome, "BROADCAST", JSON.stringify(next));
    assert.equal(next.nonce, r.nonce + 1);
    const charged = () => breaker.log.filter((e) => e[0] === "revert");
    assert.equal(charged().length, 1, JSON.stringify(breaker.log, (k, v) => (typeof v === "bigint" ? v.toString() : v)));
    assert.equal(charged()[0][1], "REVERTED");
    // the second one expires too; later passes never charge the first again
    mock.state.headNumber += 3n;
    assert.equal((await session.reconcile(1)).state, "EXPIRED_UNMINED");
    const third = await session.executeOne(plan(mock, "third"));
    assert.equal(third.outcome, "BROADCAST", JSON.stringify(third));
    assert.equal(charged().length, 1, "charged once");
  } finally {
    session.close();
  }
}));
