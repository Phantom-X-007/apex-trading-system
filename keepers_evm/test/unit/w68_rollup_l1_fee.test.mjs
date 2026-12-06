/**
 * W68 (lane-b) P0: the shared EVM live signer charged no rollup fee. On an OP Stack chain the sender pays
 * gasUsed x gasPrice + l1Fee + operatorFee, and neither the net-profit check, the per-transaction cost cap, the
 * priority-bid escalation nor the breaker accounting had the last two terms.
 *   Repro A   chain 8453, expectedProfitWei = 2e13: BROADCAST although the L1 fee alone ate the profit.
 *   Repro B   a Base plan with a 0.013 ETH L1 fee signed at a negative net; a 0.045 ETH L1 fee pushed the worst case
 *             past the 0.05 ETH cap.
 * Every behavioural test here fails on the parent commit and passes after the fix; the L1 golden test pins the signed
 * bytes of an Ethereum plan to the parent commit's.
 * Offline only: in-memory chain + sequencer from live_harness.mjs, throwaway test keys, nothing armed outside the test.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";

import * as S from "../../evm_live_signer.mjs";
import { GWEI, OP_GAS_PRICE_ORACLE, SEQUENCER_URL, armedEnv, createMockEvm, tempDir, word, wordAddr, writeKeyFile } from "./live_harness.mjs";

const A = (n) => `0x${BigInt(n).toString(16).padStart(40, "0")}`;
const ETH = 10n ** 18n;
const TARGET = A(0x9001);
const CALLS = { TESTBOT_ALLOWED_CALLS_JSON: JSON.stringify([{ to: TARGET, selector: S.POLICY_SELECTORS.pegKeeperUpdate, maxValueWei: "0" }]) };
const GAS_LIMIT = 300_000n; // the mock's 250k estimate x the 1.2 buffer
const L2_BASE_FEE = GWEI / 100n;
/** The reading carried over `blocks` window blocks at +12.5% each, rounded up at every step (as the signer does). */
const carry = (wei, blocks = 1) => {
  let v = wei;
  for (let i = 0; i < blocks; i++) v = (v * 1_125n + 999n) / 1_000n;
  return v;
};
const WINDOW_BASE_FEE = carry(L2_BASE_FEE);

async function withDir(fn) {
  const dir = tempDir("apex-w68-l1fee-");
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

/** A mock rollup (default Base, 0.01 gwei base fee) whose every simulated call returns 1. */
const rollup = (over = {}) => createMockEvm({ chainId: 8453, baseFeeWei: L2_BASE_FEE, onCall: () => ({ result: `0x${word(1n)}` }), ...over });

/** An armed TESTBOT session on the mock's chain: sequencer submission off Ethereum, relays on it. */
async function open(dir, mock, { extra = {}, baseOnly = false, breaker, fetchImpl, relays = false, now } = {}) {
  const chainId = mock.state.chainId;
  const keyFile = fs.existsSync(path.join(dir, "operator.key")) ? path.join(dir, "operator.key") : writeKeyFile(dir);
  const sequencer = chainId !== 1 && !relays ? { [`TESTBOT_SUBMIT_MODE_${chainId}`]: "sequencer", [`TESTBOT_SEQUENCER_URLS_${chainId}`]: SEQUENCER_URL } : {};
  const env = armedEnv("TESTBOT", { keyFile, chainId, extra: { ...CALLS, ...sequencer, ...extra } });
  const spec = { botId: "testbot", prefix: "TESTBOT", armedKey: "TESTBOT_LIVE_ARMED", defaultChainIds: [1], requiresV3: () => false, ...(baseOnly ? { maxFeeCapsBaseOnly: true } : {}) };
  const config = S.resolveLiveArming(env, spec).config;
  const session = await S.openEvmLiveSession({
    config, env, stateDir: path.join(dir, "state"),
    deps: { fetchImpl: fetchImpl ?? mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [], breaker, ...(now ? { now } : {}) },
  });
  return { session, config, cfg: config.chains.get(chainId) };
}

const plan = (mock, over = {}) => ({
  id: "p", source: "test", chainId: mock.state.chainId, kind: "EOA", to: TARGET,
  data: `${S.POLICY_SELECTORS.pegKeeperUpdate}${wordAddr(mock.signer.address)}`, value: 0n, expectedProfitWei: 10n ** 15n, ...over,
});

/** The last transaction that left the process (sequencer or bundle), parsed; null when nothing was sent. */
const sent = (mock) => {
  if (mock.state.sequencerLog.length) return mock.state.sequencerLog.at(-1).tx;
  const raw = mock.bundleTxs().at(-1);
  return raw ? S.parseSignedEip1559(raw).tx : null;
};
/** Nothing was signed: no bytes left, no journal record, the nonce was never even read for signing. */
const assertNothingSigned = (mock, session, why) => {
  assert.equal(sent(mock), null, `${why}: nothing left the process`);
  assert.equal(session.journal(mock.state.chainId).record(), null, `${why}: no journal record`);
};

/** The keeper's Base shape: base-fee-only max fee, 50 gwei priority ceiling, 0.05 ETH per-transaction cost cap. */
const KEEPER_BASE = { TESTBOT_MAX_FEE_GWEI_8453: "1", TESTBOT_MAX_PRIORITY_GWEI_8453: "50", TESTBOT_MAX_TX_COST_ETH_8453: "0.05" };
const CAP = 5n * ETH / 100n;

// ---------------------------------------------------------------------------------------------------------------
// The reproductions
// ---------------------------------------------------------------------------------------------------------------
test("repro A: Base plan with expectedProfitWei = 2e13 is refused when the L1 data fee eats it (was BROADCAST)", () => withDir(async (dir) => {
  const mock = rollup({ l1FeeUpperBoundWei: 19n * 10n ** 12n });
  const { session } = await open(dir, mock);
  try {
    const r = await session.executeOne(plan(mock, { expectedProfitWei: 2n * 10n ** 13n }));
    assert.equal(r.outcome, "UNPROFITABLE", JSON.stringify(r));
    assert.match(r.reason, /^NET_BELOW_MIN: -/);
    assertNothingSigned(mock, session, "repro A");
    assert.deepEqual(mock.state.l1FeeLog.map((e) => e.fn).sort(), ["l1FeeUpperBound", "operatorFee"], "the signer read the fee itself");
  } finally {
    session.close();
  }
}));

test("repro B: a Base plan with a 0.013 ETH L1 fee and 0.012 ETH of profit is not signed at a negative net", () => withDir(async (dir) => {
  const mock = rollup({ l1FeeUpperBoundWei: 13n * ETH / 1_000n });
  const { session } = await open(dir, mock, { baseOnly: true, extra: KEEPER_BASE });
  try {
    const r = await session.executeOne(plan(mock, { expectedProfitWei: 12n * ETH / 1_000n }));
    assert.equal(r.outcome, "UNPROFITABLE", JSON.stringify(r));
    assertNothingSigned(mock, session, "repro B negative net");
  } finally {
    session.close();
  }
}));

test("repro B: with 0.045 ETH of L1 fee charged, worst-case exposure stays inside the 0.05 ETH cap (the bid is clamped, not the plan dropped)", () => withDir(async (dir) => {
  const mock = rollup({ l1FeeUpperBoundWei: 4n * ETH / 100n }); // carried one block: exactly 0.045 ETH
  const { session, cfg } = await open(dir, mock, { baseOnly: true, extra: KEEPER_BASE });
  try {
    const l1 = carry(4n * ETH / 100n);
    assert.equal(l1, 45n * ETH / 1_000n);
    const r = await session.executeOne(plan(mock, { expectedProfitWei: ETH }));
    assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
    const tx = sent(mock);
    assert.equal(r.l1FeeWei, l1.toString());
    assert.ok(tx.gasLimit * tx.maxFeePerGas + l1 <= CAP, `L2 worst case + L1 fee ${tx.gasLimit * tx.maxFeePerGas + l1} <= ${CAP}`);
    // escalation is clamped by the cap INCLUDING the L1 fee: without the L1 term the same plan bids the 50 gwei ceiling
    const maxFeeBase = 2n * L2_BASE_FEE;
    const bid = (maxTxCostWei, expectedProfitWei) => S.computePriorityBid({
      expectedProfitWei, gasLimit: GAS_LIMIT, baseFeeWei: WINDOW_BASE_FEE, minPriorityWei: cfg.minPriorityFeeWei, maxPriorityWei: cfg.maxPriorityFeeWei,
      bidBps: 5_000, maxTxCostWei, maxFeeBaseWei: maxFeeBase, minNetProfitWei: cfg.minNetProfitWei,
    });
    assert.equal(bid(CAP, ETH), 50n * GWEI, "the parent commit's bid: the ceiling, 0.015 ETH of L2 worst case on top of 0.045 ETH");
    assert.equal(tx.maxPriorityFeePerGas, bid(CAP - l1, ETH - l1));
    assert.equal(tx.maxPriorityFeePerGas, (CAP - l1) / GAS_LIMIT - maxFeeBase, "the bid fills exactly what the cap leaves after the L1 fee");
    assert.ok(tx.maxPriorityFeePerGas > cfg.minPriorityFeeWei && tx.maxPriorityFeePerGas < 50n * GWEI, "still an escalated bid, below the ceiling");
  } finally {
    session.close();
  }
}));

test("repro B: an L1 fee that alone reaches the cap refuses (0.045 ETH read, 0.0506 ETH carried, 0.05 ETH cap)", () => withDir(async (dir) => {
  const mock = rollup({ l1FeeUpperBoundWei: 45n * ETH / 1_000n });
  const { session } = await open(dir, mock, { baseOnly: true, extra: KEEPER_BASE });
  try {
    const r = await session.executeOne(plan(mock, { expectedProfitWei: ETH }));
    assert.equal(r.outcome, "GAS_CAP", JSON.stringify(r));
    assert.match(r.reason, /^TX_COST_ABOVE_CAP: rollup fee 50625000000000000$/);
    assertNothingSigned(mock, session, "fee above cap");
  } finally {
    session.close();
  }
}));

// ---------------------------------------------------------------------------------------------------------------
// Invariant 1: fail closed
// ---------------------------------------------------------------------------------------------------------------
test("fail closed: a chain with no verified fee source is refused before any read, whatever the plan claims", async () => {
  // 34443 (Mode) is a real OP Stack rollup that is not in the table: nothing is inferred, an unknown id is a rollup
  for (const chainId of [34443, 59144, 534352, 81457, 137]) {
    await withDir(async (dir) => {
      const mock = rollup({ chainId });
      const { session } = await open(dir, mock);
      try {
        mock.state.readLog.length = 0;
        for (const claim of [{}, { isL1: true, l1: true, l1FeeModel: "L1", l1DataFeeWei: 0n }, { l1DataFeeWei: 10n ** 12n }]) {
          const r = await session.executeOne(plan(mock, { expectedProfitWei: ETH, ...claim }));
          assert.equal(r.outcome, "L1_FEE_UNAVAILABLE", `chain ${chainId}: ${JSON.stringify(r)}`);
          assert.match(r.reason, new RegExp(`^NO_L1_FEE_SOURCE: chain ${chainId} `));
        }
        assert.deepEqual(mock.state.readLog, [], "refused before a single RPC read");
        assertNothingSigned(mock, session, `chain ${chainId}`);
      } finally {
        session.close();
      }
    });
  }
});

test("fail closed: the fee model comes only from the signer's own table", () => {
  assert.deepEqual([1, 11155111, 999, 43114].map(S.l1FeeModelOf), ["L1", "L1", "L1", "L1"]);
  assert.equal(S.l1FeeModelOf(42161), "IN_GAS");
  assert.deepEqual([10, 8453, 130, 480, 84532, 11155420].map(S.l1FeeModelOf), ["OP", "OP", "OP", "OP", "OP", "OP"]);
  for (const bad of [0, -1, 2, 56, 137, 34443, 59144, 534352, 81457, 421614, "1", "8453", 1n, 1.5, NaN, null, undefined, "constructor", "__proto__", "toString"]) {
    assert.equal(S.l1FeeModelOf(bad), null, `l1FeeModelOf(${String(bad)})`);
  }
  assert.equal(S.OP_GAS_PRICE_ORACLE, OP_GAS_PRICE_ORACLE);
  assert.equal(S.OP_GAS_PRICE_ORACLE, "0x420000000000000000000000000000000000000f");
});

test("fail closed: a missing, reverting, malformed or zero fee reading refuses before signing", async () => {
  const W = (hex) => `0x${hex}`;
  const garbage = {
    "oracle reverts (no fee source at the predeploy)": null,
    "empty return": "0x",
    "short return": W("01"),
    "31.5-byte return": W("f".repeat(63)),
    "two words": W("1".repeat(128)),
    "not hex": W("z".repeat(64)),
    "no 0x prefix": "1".repeat(64),
    "a JSON number": 5,
    "a float": 1.5,
    "an object": { wei: "1" },
    "an array holding a word": [W(word(10n ** 12n))],
    "zero where it cannot be zero": W(word(0n)),
  };
  for (const [name, value] of Object.entries(garbage)) {
    await withDir(async (dir) => {
      const mock = rollup({ l1FeeUpperBoundWei: value });
      const { session } = await open(dir, mock);
      try {
        const r = await session.executeOne(plan(mock, { expectedProfitWei: ETH }));
        assert.equal(r.outcome, "L1_FEE_UNAVAILABLE", `${name}: ${JSON.stringify(r)}`);
        assert.match(r.reason, /^L1_FEE_(READ_FAILED|MALFORMED|ZERO)/, name);
        assertNothingSigned(mock, session, name);
      } finally {
        session.close();
      }
    });
  }
  // the operator fee reading is held to the same standard (0 is a valid operator fee, garbage is not)
  for (const value of [null, "0x", W("f".repeat(63)), 7]) {
    await withDir(async (dir) => {
      const mock = rollup({ operatorFeeWei: value });
      const { session } = await open(dir, mock);
      try {
        const r = await session.executeOne(plan(mock, { expectedProfitWei: ETH }));
        assert.equal(r.outcome, "L1_FEE_UNAVAILABLE", `operator fee ${String(value)}: ${JSON.stringify(r)}`);
        assertNothingSigned(mock, session, "operator fee garbage");
      } finally {
        session.close();
      }
    });
  }
  // an absurd reading is a real number: it is charged, and the cap refuses it
  await withDir(async (dir) => {
    const mock = rollup({ l1FeeUpperBoundWei: W("f".repeat(64)) });
    const { session } = await open(dir, mock);
    try {
      const r = await session.executeOne(plan(mock, { expectedProfitWei: ETH }));
      assert.equal(r.outcome, "GAS_CAP", JSON.stringify(r));
      assertNothingSigned(mock, session, "absurd fee");
    } finally {
      session.close();
    }
  });
});

test("fail closed: a garbage plan-supplied l1DataFeeWei refuses the plan (negative, float, NaN, number, string, object)", () => withDir(async (dir) => {
  const mock = rollup({ l1FeeUpperBoundWei: 10n ** 12n });
  const { session } = await open(dir, mock);
  try {
    for (const bad of [-1n, -1, 1.5, NaN, Infinity, 100, "100", "0x10", {}, [], true, false]) {
      const r = await session.executeOne(plan(mock, { expectedProfitWei: ETH, l1DataFeeWei: bad }));
      assert.equal(r.outcome, "PLAN_INVALID", `${String(bad)}: ${JSON.stringify(r)}`);
      assert.match(r.reason, /^L1_FEE_INVALID/);
    }
    assertNothingSigned(mock, session, "garbage plan fee");
    assert.deepEqual(mock.state.l1FeeLog, [], "refused before any read");
  } finally {
    session.close();
  }
}));

// ---------------------------------------------------------------------------------------------------------------
// Invariant 2: the signer's own reading is authoritative
// ---------------------------------------------------------------------------------------------------------------
test("a plan-supplied lower fee is ignored: the signer's reading is charged", () => withDir(async (dir) => {
  const mock = rollup({ l1FeeUpperBoundWei: 19n * 10n ** 12n });
  const { session } = await open(dir, mock);
  try {
    for (const low of [0n, 1n, 10n ** 12n]) {
      const r = await session.executeOne(plan(mock, { expectedProfitWei: 2n * 10n ** 13n, l1DataFeeWei: low, isL1: true }));
      assert.equal(r.outcome, "UNPROFITABLE", `plan fee ${low}: ${JSON.stringify(r)}`);
    }
    assertNothingSigned(mock, session, "lower plan fee");
    const ok = await session.executeOne(plan(mock, { expectedProfitWei: 10n ** 15n, l1DataFeeWei: 1n }));
    assert.equal(ok.outcome, "BROADCAST", JSON.stringify(ok));
    assert.equal(ok.l1FeeWei, carry(19n * 10n ** 12n).toString(), "the signer's reading, not the plan's 1 wei");
  } finally {
    session.close();
  }
}));

test("a plan-supplied higher fee is honoured: it raises what the signer charges, on a rollup and on an L1", async () => {
  await withDir(async (dir) => {
    const mock = rollup({ l1FeeUpperBoundWei: 10n ** 12n });
    const { session } = await open(dir, mock);
    try {
      const high = 5n * 10n ** 13n;
      const refused = await session.executeOne(plan(mock, { expectedProfitWei: 4n * 10n ** 13n, l1DataFeeWei: high }));
      assert.equal(refused.outcome, "UNPROFITABLE", "4e13 of profit clears the signer's 1.125e12 reading but not the plan's 5e13");
      assertNothingSigned(mock, session, "higher plan fee");
      const ok = await session.executeOne(plan(mock, { expectedProfitWei: 10n ** 15n, l1DataFeeWei: high }));
      assert.equal(ok.outcome, "BROADCAST", JSON.stringify(ok));
      assert.equal(ok.l1FeeWei, high.toString());
      assert.equal(session.journal(8453).record().l1FeeWei, high.toString());
    } finally {
      session.close();
    }
  });
  await withDir(async (dir) => {
    const mock = createMockEvm({ onCall: () => ({ result: `0x${word(1n)}` }) });
    const { session } = await open(dir, mock);
    try {
      const refused = await session.executeOne(plan(mock, { expectedProfitWei: 10n ** 16n, l1DataFeeWei: 10n ** 16n }));
      assert.equal(refused.outcome, "UNPROFITABLE", JSON.stringify(refused));
      assertNothingSigned(mock, session, "plan fee on an L1");
    } finally {
      session.close();
    }
  });
});

// ---------------------------------------------------------------------------------------------------------------
// Invariants 3 and 4: the fee is inside every money check; costs round up
// ---------------------------------------------------------------------------------------------------------------
test("a healthy rollup plan is still signed, with the fee carried one block, rounded up, journalled and inside net and cap", () => withDir(async (dir) => {
  const read = 1_000_000_000_001n; // not a multiple of 8: the 12.5% carry must round UP
  const operatorFee = 700_000_000n;
  const mock = rollup({ l1FeeUpperBoundWei: read, operatorFeeWei: operatorFee });
  const { session, cfg } = await open(dir, mock);
  try {
    const l1 = carry(read);
    assert.equal(l1, 1_125_000_000_002n, "ceil(read x 1.125)");
    const profit = 10n ** 15n;
    const r = await session.executeOne(plan(mock, { expectedProfitWei: profit, gasLimitCap: 400_000n }));
    assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
    const fee = l1 + operatorFee;
    assert.equal(r.l1FeeWei, fee.toString());
    const rec = session.journal(8453).record();
    assert.equal(rec.l1FeeWei, fee.toString());
    assert.equal(rec.operatorFeeWei, operatorFee.toString());
    const tx = sent(mock);
    // the bid is a share of what is left AFTER the fee, and the gated net keeps the fee
    assert.equal(tx.maxPriorityFeePerGas, S.computePriorityBid({
      expectedProfitWei: profit - fee, gasLimit: GAS_LIMIT, baseFeeWei: WINDOW_BASE_FEE, minPriorityWei: cfg.minPriorityFeeWei, maxPriorityWei: cfg.maxPriorityFeeWei, bidBps: 5_000,
    }));
    assert.ok(profit - tx.gasLimit * (WINDOW_BASE_FEE + tx.maxPriorityFeePerGas) - fee >= cfg.minNetProfitWei, "net after gas and fee >= the minimum");
    assert.ok(tx.gasLimit * tx.maxFeePerGas + fee <= cfg.maxTxCostWei, "worst case incl. the fee <= the cost cap");
    assert.equal(S.worstCaseGasWei(rec), tx.gasLimit * tx.maxFeePerGas + fee, "unknown-outcome exposure includes the fee");
    // the reading bounds ANY transaction the caps allow: size bound >= the signed size, gas bound = the plan's gas cap
    const size = mock.state.l1FeeLog.find((e) => e.fn === "l1FeeUpperBound").arg;
    assert.ok(size >= S.opFeeSizeArg(BigInt(S.unsignedEip1559Length(tx))), "the fee was read for at least the signed size");
    assert.equal(size, S.opFeeSizeArg(BigInt(S.unsignedEip1559Length({ ...tx, nonce: 2n ** 64n - 2n, maxPriorityFeePerGas: cfg.maxPriorityFeeWei, maxFeePerGas: cfg.maxFeeWei + cfg.maxPriorityFeeWei, gasLimit: cfg.maxGasLimit }))));
    assert.equal(mock.state.l1FeeLog.find((e) => e.fn === "operatorFee").arg, 400_000n);
  } finally {
    session.close();
  }
}));

test("the cost cap counts the fee: a reservation of exactly gasLimit x maxFee has no room for it", () => withDir(async (dir) => {
  const mock = rollup({ l1FeeUpperBoundWei: 10n ** 12n });
  // inclusive cap: maxFee = 2 gwei; cap = 300k x 2 gwei = 6e14 (profit share pins maxFee at the 2 gwei fee cap)
  const { session } = await open(dir, mock, { extra: { TESTBOT_MAX_TX_COST_ETH_8453: "0.0006", TESTBOT_MAX_PRIORITY_GWEI_8453: "2" } });
  try {
    const r = await session.executeOne(plan(mock, { expectedProfitWei: ETH }));
    assert.equal(r.outcome, "GAS_CAP", JSON.stringify(r));
    assert.equal(r.reason, `TX_COST_ABOVE_CAP: ${GAS_LIMIT * 2n * GWEI + carry(10n ** 12n)}`);
    assertNothingSigned(mock, session, "cap incl. fee");
  } finally {
    session.close();
  }
}));

test("the fee is carried over the whole submission window (2 bundle blocks: 12.5% twice, rounded up each block)", () => withDir(async (dir) => {
  const read = 1_000_000_000_001n;
  const mock = rollup({ l1FeeUpperBoundWei: read });
  const { session } = await open(dir, mock, { relays: true }); // armedEnv: relays mode, TESTBOT_BUNDLE_BLOCKS=2
  try {
    const r = await session.executeOne(plan(mock));
    assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
    assert.equal(r.l1FeeWei, carry(read, 2).toString());
    assert.equal(carry(read, 2), 1_265_625_000_003n);
  } finally {
    session.close();
  }
}));

test("landed cost: a mined rollup transaction is accounted at gas + the receipt's l1Fee (success and revert)", () => withDir(async (dir) => {
  const breaker = recordingBreaker();
  const mock = rollup({ l1FeeUpperBoundWei: 10n ** 12n, operatorFeeWei: 5n });
  const { session } = await open(dir, mock, { breaker });
  try {
    const gas = 210_000n * 12n * GWEI;
    const bound = carry(10n ** 12n) + 5n;
    // 1. the receipt reports what the chain actually debited for L1 data
    // (expected profit above the landed cost: W68 round 3 charges a probe-less win that cost more than its gated profit)
    let r = await session.executeOne(plan(mock, { id: "a", expectedProfitWei: 10n ** 16n }));
    mock.mine(r.txHash, 1);
    mock.state.receipts.get(r.txHash).l1Fee = S.toQuantity(9n * 10n ** 11n);
    assert.equal((await session.reconcile(8453)).gasCostWei, (gas + 9n * 10n ** 11n + 5n).toString(), "gas + receipt l1Fee + operator-fee bound");
    // 2. a receipt without l1Fee (or with a useless one) falls back to the whole fee the transaction was signed against
    for (const l1Fee of [undefined, "0x0", "garbage", 12]) {
      r = await session.executeOne(plan(mock, { id: `b-${String(l1Fee)}` }));
      assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
      mock.mine(r.txHash, 1);
      if (l1Fee !== undefined) mock.state.receipts.get(r.txHash).l1Fee = l1Fee;
      assert.equal((await session.reconcile(8453)).gasCostWei, (gas + bound).toString(), `receipt l1Fee ${String(l1Fee)}`);
    }
    // 3. a revert still pays the L1 data fee: the breaker is charged gas + l1Fee
    r = await session.executeOne(plan(mock, { id: "c" }));
    mock.mine(r.txHash, 0);
    mock.state.receipts.get(r.txHash).l1Fee = S.toQuantity(3n * 10n ** 12n);
    assert.equal((await session.reconcile(8453)).state, "MINED_REVERTED");
    assert.deepEqual(breaker.log.at(-1), ["revert", "REVERTED", gas + 3n * 10n ** 12n + 5n]);
    assert.deepEqual(breaker.log[0], ["success", gas + 9n * 10n ** 11n + 5n]);
  } finally {
    session.close();
  }
}));

test("landed cost: an unknown outcome is charged gasLimit x maxFeePerGas + the fee it was signed against", () => withDir(async (dir) => {
  const breaker = recordingBreaker();
  const mock = rollup({ l1FeeUpperBoundWei: 10n ** 12n });
  const { session } = await open(dir, mock, { breaker });
  try {
    const r = await session.executeOne(plan(mock));
    assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
    mock.state.nonce += 1n; // the nonce is consumed and no endpoint has a receipt for our hash
    const out = await session.reconcile(8453);
    assert.equal(out.state, "NONCE_CONSUMED_BY_OTHER");
    const worst = BigInt(r.gasLimit) * BigInt(r.maxFeePerGas) + carry(10n ** 12n);
    assert.equal(out.chargedWei, worst.toString());
    assert.deepEqual(breaker.log, [["revert", "UNKNOWN_OUTCOME", worst]]);
  } finally {
    session.close();
  }
}));

test("landed cost: a revert found late through the nonce mark is charged gas + the receipt's l1Fee", () => withDir(async (dir) => {
  const breaker = recordingBreaker();
  const mock = rollup({ l1FeeUpperBoundWei: 10n ** 12n });
  const { session } = await open(dir, mock, { breaker, relays: true });
  try {
    const r = await session.executeOne(plan(mock, { id: "first" }));
    assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
    mock.state.headNumber += 10n; // past the bundle's last target block, no receipt anywhere: settled uncharged
    assert.equal((await session.reconcile(8453)).state, "EXPIRED_UNMINED");
    assert.deepEqual(breaker.log, []);
    mock.mine(r.txHash, 0); // ...and then it turns out to have landed, reverted
    mock.state.receipts.get(r.txHash).l1Fee = S.toQuantity(4n * 10n ** 12n);
    const next = await session.executeOne(plan(mock, { id: "second" }));
    assert.equal(next.outcome, "BROADCAST", JSON.stringify(next));
    assert.deepEqual(breaker.log, [["revert", "REVERTED", 210_000n * 12n * GWEI + 4n * 10n ** 12n]]);
  } finally {
    session.close();
  }
}));

test("landedRollupFeeWei / worstCaseGasWei: an L1 record is untouched whatever the receipt says", () => {
  const l1Rec = { gasLimit: "300000", maxFeePerGas: "1000" };
  assert.equal(S.worstCaseGasWei(l1Rec), 300_000_000n);
  assert.equal(S.landedRollupFeeWei(l1Rec, { l1Fee: "0xffff" }), 0n, "no journalled rollup fee -> nothing added, even if a receipt carries l1Fee");
  assert.equal(S.landedRollupFeeWei(null, null), 0n);
  const rec = { ...l1Rec, l1FeeWei: "1000", operatorFeeWei: "7" };
  assert.equal(S.worstCaseGasWei(rec), 300_001_000n);
  assert.equal(S.landedRollupFeeWei(rec, { l1Fee: "0x10" }), 23n);
  assert.equal(S.landedRollupFeeWei(rec, { l1Fee: "0x7d0" }), 2_007n, "a receipt above the signed bound is charged in full");
  for (const rc of [null, {}, { l1Fee: "0x0" }, { l1Fee: 16 }, { l1Fee: "16" }, { l1Fee: "0x" }]) assert.equal(S.landedRollupFeeWei(rec, rc), 1_000n);
  assert.equal(S.worstCaseGasWei({ ...l1Rec, l1FeeWei: "-5" }), 300_000_000n, "a malformed journal field adds nothing rather than throwing");
});

test("opFeeSizeArg: the oracle's FastLZ bound for the padded size covers the worst case of every signed transaction", () => {
  // the oracle: flz = (size + 68) + (size + 68) / 255 + 16; the chain: FastLZ(n signed bytes) <= n + ceil(n / 32), n <= unsigned + 68
  for (let u = 0n; u <= 20_000n; u += u < 600n ? 1n : 37n) {
    const padded = S.opFeeSizeArg(u) + 68n;
    const oracleBound = padded + padded / 255n + 16n;
    const n = u + 68n;
    assert.ok(oracleBound >= n + (n + 31n) / 32n, `unsigned ${u}`);
    assert.ok(S.opFeeSizeArg(u) >= u);
  }
});

// ---------------------------------------------------------------------------------------------------------------
// Invariant 5: L1 chains are unchanged (bytes and round trips); invariant 6: no sequential round trip on rollups
// ---------------------------------------------------------------------------------------------------------------
const PARENT_COMMIT_READS = ["eth_getBlockByNumber", "eth_call", "eth_estimateGas", "eth_getTransactionCount", "eth_getTransactionCount"];

test("L1 unchanged: an Ethereum plan signs the parent commit's exact bytes with the parent commit's exact reads", () => withDir(async (dir) => {
  const mock = createMockEvm({ onCall: () => ({ result: `0x${word(1n)}` }) });
  const { session } = await open(dir, mock, { now: () => 1_800_000_000_000 });
  try {
    mock.state.readLog.length = 0;
    const r = await session.executeOne(plan(mock, { id: "golden", expectedProfitWei: 10n ** 16n }));
    assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
    // golden: the hash this plan signed on the parent commit (f1d7290b), captured by running the same fixture there
    assert.equal(r.txHash, "0x4a59d2be70d18d53d3b0ed5dc5bf7aef1fef6f8561dca19f464622a268ad72c7");
    assert.deepEqual(mock.state.readLog, PARENT_COMMIT_READS, "no extra RPC round trip on an L1");
    assert.deepEqual(mock.state.l1FeeLog, []);
    assert.equal("l1FeeWei" in r, false);
    const rec = session.journal(1).record();
    assert.equal("l1FeeWei" in rec, false);
    assert.equal("operatorFeeWei" in rec, false);
  } finally {
    session.close();
  }
}));

test("IN_GAS (Arbitrum One): the data fee is inside eth_estimateGas, so the plan signs the parent commit's bytes with no extra read", () => withDir(async (dir) => {
  const mock = rollup({ chainId: 42161 });
  const { session } = await open(dir, mock, { relays: true, now: () => 1_800_000_000_000 });
  try {
    mock.state.readLog.length = 0;
    const r = await session.executeOne(plan(mock, { id: "golden", expectedProfitWei: 10n ** 16n }));
    assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
    assert.equal(r.txHash, "0x9095c54eabb2c9582e39eb635692135ce96573f7e240723d37124e65911e063d");
    assert.deepEqual(mock.state.readLog, PARENT_COMMIT_READS);
    assert.deepEqual(mock.state.l1FeeLog, []);
  } finally {
    session.close();
  }
}));

test("latency: on a rollup both fee reads are in flight before eth_estimateGas returns (no sequential round trip)", () => withDir(async (dir) => {
  const mock = rollup({ l1FeeUpperBoundWei: 10n ** 12n });
  let oracleCalls = 0;
  let allSeen;
  const bothInFlight = new Promise((resolve) => {
    allSeen = resolve;
  });
  let waitedOut = false;
  const order = [];
  const fetchImpl = async (url, init) => {
    const body = JSON.parse(init.body);
    const isOracle = body.method === "eth_call" && String(body.params?.[0]?.to).toLowerCase() === OP_GAS_PRICE_ORACLE;
    order.push(isOracle ? "oracle" : body.method);
    if (isOracle && ++oracleCalls === 2) allSeen();
    if (body.method === "eth_estimateGas") {
      // answer the estimate only once both fee reads were dispatched; a signer that reads the fee AFTER the estimate
      // would sit here until the timer fires
      await Promise.race([bothInFlight, new Promise((resolve) => setTimeout(() => {
        waitedOut = true;
        resolve();
      }, 400))]);
    }
    return mock.fetchImpl(url, init);
  };
  const { session } = await open(dir, mock, { fetchImpl });
  try {
    order.length = 0;
    const r = await session.executeOne(plan(mock));
    assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
    assert.equal(waitedOut, false, "the fee reads did not wait for eth_estimateGas");
    assert.equal(oracleCalls, 2);
    // same depth as the parent commit: head -> simulate -> (estimate || fee reads) -> (nonce || nonce) -> submit
    assert.deepEqual(order.filter((m) => m !== "oracle"), [...PARENT_COMMIT_READS, "eth_sendRawTransaction"]);
    const est = order.indexOf("eth_estimateGas");
    assert.ok(order.indexOf("oracle") < order.indexOf("eth_getTransactionCount") && est < order.indexOf("eth_getTransactionCount"));
  } finally {
    session.close();
  }
}));
