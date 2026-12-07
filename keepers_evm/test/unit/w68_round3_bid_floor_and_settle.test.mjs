/**
 * W68 round 3 (lane-b, PR #755 cross-vendor review) — shared EVM live signer.
 *   P1-2  the inclusive-cap branch of executeOne (every bot without maxFeeCapsBaseOnly) sized the profit-share bid
 *         without the minimum net profit, so a plan whose pre-tip net cleared the floor bid half of it away and refused
 *         itself NET_BELOW_MIN. The base-only branch already passed minNetProfitWei.
 *   P2-4  (round 3 charged a probe-less success whose landed cost exceeded rec.expectedProfitWei; round 4 REVERTS that:
 *         the record carries the clamped gate budget, not realised profit, so healthy wins tripped CONSECUTIVE_REVERTS.
 *         Realised-profit accounting from the executor's ProfitSwept event is a separate follow-up.)
 *   P1-1  (signer half) a realised-reward probe may opt in to `chargeUnknown`: an unreadable reading is charged as a
 *         whole-cost SUCCESS_NET_LOSS (fail toward the breaker) instead of the default "unknown: no charge".
 * Every behavioural test fails on the parent commit and passes after the fix.
 * Offline only: in-memory chain from live_harness.mjs, throwaway test keys, nothing armed outside the test.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";

import * as S from "../../evm_live_signer.mjs";
import { GWEI, SEQUENCER_URL, armedEnv, createMockEvm, tempDir, word, wordAddr, writeKeyFile } from "./live_harness.mjs";

const A = (n) => `0x${BigInt(n).toString(16).padStart(40, "0")}`;
const TARGET = A(0x9001);
const PROBE_TOKEN = A(0x7070);
const CALLS = { TESTBOT_ALLOWED_CALLS_JSON: JSON.stringify([{ to: TARGET, selector: S.POLICY_SELECTORS.pegKeeperUpdate, maxValueWei: "0" }]) };
const SEL_BALANCE_OF = S.functionSelector("balanceOf(address)");

async function withDir(fn) {
  const dir = tempDir("apex-w68-r3-");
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

async function open(dir, mock, { extra = {}, breaker, fetchImpl } = {}) {
  const chainId = mock.state.chainId;
  const keyFile = writeKeyFile(dir);
  const sequencer = chainId !== 1 ? { [`TESTBOT_SUBMIT_MODE_${chainId}`]: "sequencer", [`TESTBOT_SEQUENCER_URLS_${chainId}`]: SEQUENCER_URL } : {};
  const env = armedEnv("TESTBOT", { keyFile, chainId, extra: { ...CALLS, ...sequencer, ...extra } });
  const spec = { botId: "testbot", prefix: "TESTBOT", armedKey: "TESTBOT_LIVE_ARMED", defaultChainIds: [1], requiresV3: () => false };
  const config = S.resolveLiveArming(env, spec).config;
  const session = await S.openEvmLiveSession({
    config, env, stateDir: path.join(dir, "state"),
    deps: { fetchImpl: fetchImpl ?? mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [], breaker },
  });
  return { session, config, cfg: config.chains.get(chainId) };
}

const plan = (mock, over = {}) => ({
  id: "p", source: "test", chainId: mock.state.chainId, kind: "EOA", to: TARGET,
  data: `${S.POLICY_SELECTORS.pegKeeperUpdate}${wordAddr(mock.signer.address)}`, value: 0n, expectedProfitWei: 10n ** 15n, ...over,
});

// ---------------------------------------------------------------------------------------------------------------
// P1-2
// ---------------------------------------------------------------------------------------------------------------
test("P1-2: computePriorityBid with the floor keeps net >= minNetProfitWei; without it a 50% share falls under", () => {
  const gasLimit = 300_000n;
  const baseFeeWei = GWEI;
  const minNet = 10n ** 15n;
  const expectedProfitWei = gasLimit * baseFeeWei + 15n * 10n ** 14n; // pre-tip net 1.5e15 = 1.5x the floor
  const common = { expectedProfitWei, gasLimit, baseFeeWei, minPriorityWei: 0n, maxPriorityWei: 5n * GWEI, bidBps: 5_000 };
  const bare = S.computePriorityBid(common);
  assert.ok(expectedProfitWei - gasLimit * (baseFeeWei + bare) < minNet, "the old inclusive-branch call bids under the floor");
  const kept = S.computePriorityBid({ ...common, minNetProfitWei: minNet });
  assert.ok(kept > 0n, "still bids");
  assert.ok(expectedProfitWei - gasLimit * (baseFeeWei + kept) >= minNet, "net after the bid keeps the floor");
});

test("P1-2: inclusive-cap executeOne broadcasts a plan whose pre-tip net clears the floor (was NET_BELOW_MIN)", () => withDir(async (dir) => {
  const mock = createMockEvm({ chainId: 1, baseFeeWei: GWEI, onCall: () => ({ result: `0x${word(1n)}` }) });
  const minNet = 10n ** 15n;
  const { session, cfg } = await open(dir, mock, { extra: { TESTBOT_MIN_NET_PROFIT_WEI_1: minNet.toString(), TESTBOT_PRIORITY_BID_BPS: "5000" } });
  try {
    assert.equal(cfg.maxFeeCapsBaseOnly, false, "the inclusive-cap branch");
    const gasLimit = 300_000n; // the mock's 250k estimate x 1.2
    let windowBaseFee = GWEI;
    for (let i = 0; i < 2; i++) windowBaseFee = (windowBaseFee * 1_125n + 999n) / 1_000n; // TESTBOT_BUNDLE_BLOCKS=2
    const profit = gasLimit * windowBaseFee + 15n * 10n ** 14n;
    const r = await session.executeOne(plan(mock, { expectedProfitWei: profit }));
    assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
    const prio = BigInt(r.maxPriorityFeePerGas);
    assert.ok(prio > 0n, "a non-zero profit-share bid");
    assert.ok(profit - gasLimit * (windowBaseFee + prio) >= minNet, "the bid kept the minimum net profit");
  } finally {
    session.close();
  }
}));

// ---------------------------------------------------------------------------------------------------------------
// P2-4 (reverted in round 4): a probe-less mined success is never charged
// ---------------------------------------------------------------------------------------------------------------
/** The breaker's CONSECUTIVE_REVERTS rule as every EVM bot runs it: N recordRevert in a row trip; recordSuccess resets. */
const streakBreaker = (maxConsecutiveReverts = 3) => {
  const s = { streak: 0, tripped: false, log: [] };
  return Object.assign(s, {
    check: () => ({ ok: !s.tripped, reason: s.tripped ? "BREAKER: CONSECUTIVE_REVERTS" : null }),
    recordRevert: (x) => { s.log.push(["revert", x.outcome, x.gasCostWei]); s.streak += 1; if (s.streak >= maxConsecutiveReverts) s.tripped = true; },
    recordSuccess: (x) => { s.log.push(["success", x.gasCostWei]); s.streak = 0; },
  });
};

test("round 4: three healthy probe-less wins whose landed cost exceeds the clamped expectedProfitWei never trip CONSECUTIVE_REVERTS", () => withDir(async (dir) => {
  // rec.expectedProfitWei is the gate budget min(plan profit, live minProfit) - already net of gas for several planners,
  // a static floor for others - never realised profit. The round-3 charge read it as profit: 3 wins -> HALT.
  const breaker = streakBreaker(3);
  const mock = createMockEvm({ chainId: 8453, baseFeeWei: GWEI / 100n, l1FeeUpperBoundWei: 10n ** 12n, onCall: () => ({ result: `0x${word(1n)}` }) });
  const { session } = await open(dir, mock, { breaker });
  try {
    const clamped = 10n ** 15n; // the gated budget the record carries
    for (let i = 0; i < 3; i++) {
      const r = await session.executeOne(plan(mock, { id: `win${i}`, expectedProfitWei: clamped }));
      assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
      mock.mine(r.txHash, 1, 210_000n, 4n * GWEI); // landed at a higher price than the window bound
      mock.state.receipts.get(r.txHash).l1Fee = S.toQuantity(6n * 10n ** 14n); // plus an L1 data-fee spike
      const out = await session.reconcile(8453);
      assert.ok(BigInt(out.gasCostWei) > clamped, "the landed cost exceeds the clamped expected profit");
      assert.equal(out.state, "MINED_SUCCESS", JSON.stringify(out));
      assert.equal(out.realizedProfitWei, undefined, "no probe: nothing measured");
    }
    assert.deepEqual(breaker.log.map((e) => e[0]), ["success", "success", "success"]);
    assert.equal(breaker.tripped, false, "never CONSECUTIVE_REVERTS on healthy wins");
    assert.equal(breaker.check().ok, true);
    // a fourth plan still signs
    const r = await session.executeOne(plan(mock, { id: "win3", expectedProfitWei: clamped }));
    assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
  } finally {
    session.close();
  }
}));

// ---------------------------------------------------------------------------------------------------------------
// P1-1 (signer half)
// ---------------------------------------------------------------------------------------------------------------
test("P1-1: normalizeRealizedProbe keeps chargeUnknown only as a boolean true", () => {
  const base = { to: PROBE_TOKEN, data: `${SEL_BALANCE_OF}${"00".repeat(32)}`, scaleNum: 1n, scaleDen: 1n };
  assert.equal(S.normalizeRealizedProbe({ ...base, chargeUnknown: true }).chargeUnknown, true);
  assert.equal("chargeUnknown" in S.normalizeRealizedProbe({ ...base, chargeUnknown: false }), false);
  assert.equal("chargeUnknown" in S.normalizeRealizedProbe(base), false);
  assert.throws(() => S.normalizeRealizedProbe({ ...base, chargeUnknown: "yes" }), /chargeUnknown must be true or false/);
});

for (const [label, onProbe] of [
  ["an empty 0x return (codeless / non-contract probe target)", () => ({ result: "0x" })],
  ["a reverting probe", () => ({ revert: "0x" })],
]) {
  test(`P1-1: a chargeUnknown probe with ${label} is charged the whole cost; without the flag nothing is charged`, () => withDir(async (dir) => {
    const breaker = recordingBreaker();
    const mock = createMockEvm({ chainId: 8453, baseFeeWei: GWEI / 100n, onCall: ({ to }) => (to === PROBE_TOKEN ? onProbe() : { result: `0x${word(1n)}` }) });
    const { session } = await open(dir, mock, { breaker });
    try {
      const probe = { to: PROBE_TOKEN, data: `${SEL_BALANCE_OF}${mock.signer.address.slice(2).toLowerCase().padStart(64, "0")}`, scaleNum: 1n, scaleDen: 1n };
      // default: unknown -> no charge, no streak reset (unchanged for every other bot)
      let r = await session.executeOne(plan(mock, { id: "dflt", expectedProfitWei: 10n ** 16n, realizedProbe: probe }));
      assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
      mock.mine(r.txHash, 1, 210_000n, GWEI / 100n);
      let out = await session.reconcile(8453);
      assert.equal(out.realizedProfitWei, null);
      assert.deepEqual(breaker.log, []);
      // opt-in: charged as a whole-cost SUCCESS_NET_LOSS
      r = await session.executeOne(plan(mock, { id: "opt", expectedProfitWei: 10n ** 16n, realizedProbe: { ...probe, chargeUnknown: true } }));
      assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
      mock.mine(r.txHash, 1, 210_000n, GWEI / 100n);
      out = await session.reconcile(8453);
      assert.equal(out.state, "MINED_SUCCESS_NET_LOSS", JSON.stringify(out));
      assert.deepEqual(breaker.log, [["revert", "SUCCESS_NET_LOSS", BigInt(out.gasCostWei)]]);
    } finally {
      session.close();
    }
  }));
}
