/**
 * W67 (lane-b) — EVC batch item ALLOWLIST (closes the W65 review P2). Pre-W67 the signer checked EVC items against a
 * denylist, so vault items run on behalf of the liquidator could still pay a stranger: each probe below reached BROADCAST.
 * Offline only: in-memory chain + relays from live_harness.mjs, throwaway test keys.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";

import * as E from "../../executor_v3_encoder.mjs";
import * as S from "../../evm_live_signer.mjs";
import { hiddenEdgesLiveSpec } from "../../../evm_hidden_edges_bot/hidden_edges_live_plans.mjs";
import { armedEnv, createMockEvm, tempDir, word, writeKeyFile } from "./live_harness.mjs";

const A = (n) => `0x${BigInt(n).toString(16).padStart(40, "0")}`;
const WAD = 10n ** 18n;
const STRANGER = A(0xabab);
const [EVC, VAULT, COL, VERIFIER, SWAPPER, LIQ] = [A(0xe0c), A(0xa11), A(0xc01), A(0x7e1), A(0x5a9), A(0x11d)];
const OURS = { EULER_EVC: EVC, EULER_LIQUIDATOR_OWNER: A(0x11d ^ 0xff), HIDDEN_EDGES_EULER_SWAPPERS: SWAPPER };
const call = (sig, args) => E.encodeFunctionCall(sig, args);
/** The Euler builder's liquidation + unwind (same bytes as the W65 UNWIND fixture). */
const UNWIND = [
  { targetContract: EVC, onBehalfOfAccount: S.ZERO_ADDRESS, data: E.encodeEvcEnableController({ account: LIQ, vault: VAULT }) },
  { targetContract: VAULT, onBehalfOfAccount: LIQ, data: E.encodeEvkLiquidate({ violator: STRANGER, collateral: COL, repayAssets: 10n, minYieldBalance: 1n }) },
  { targetContract: COL, onBehalfOfAccount: LIQ, data: call("redeem(uint256,address,address)", [5n, SWAPPER, LIQ]) },
  { targetContract: VAULT, onBehalfOfAccount: LIQ, data: E.encodeEvkRepayWithShares({ amount: 10n, receiver: LIQ }) },
  { targetContract: VAULT, onBehalfOfAccount: LIQ, data: E.encodeEvkDisableController() },
  { targetContract: VERIFIER, onBehalfOfAccount: LIQ, data: E.encodeVerifyDebtMax({ vault: VAULT, account: LIQ, amountMax: 0n, deadline: 2_000_000_000n }) },
];
const batch = (items) => E.encodeFunctionCall(E.EOA_SIGNATURES.evcBatch, [items.map((i) => [i.targetContract, i.onBehalfOfAccount, 0n, i.data])]);
const plan = (items) => ({ id: "euler", chainId: 1, kind: "EOA", to: EVC, data: batch(items), value: 0n, expectedProfitWei: 10n ** 16n });
/** The unwind with one extra item spliced in before verifyDebtMax (index 5). */
const withItem = (target, data) => [...UNWIND.slice(0, 5), { targetContract: target, onBehalfOfAccount: LIQ, data }, UNWIND[5]];
const PROBES = {
  withdraw: [VAULT, call("withdraw(uint256,address,address)", [10n ** 30n, STRANGER, LIQ])],
  redeem: [COL, call("redeem(uint256,address,address)", [S.MAX_UINT256, STRANGER, LIQ])],
  borrow: [VAULT, call("borrow(uint256,address)", [S.MAX_UINT256, STRANGER])],
  transferFromMax: [COL, call("transferFromMax(address,address)", [LIQ, STRANGER])],
};

async function session(dir, extra = OURS) {
  fs.mkdirSync(dir, { recursive: true });
  const mock = createMockEvm({ onCall: () => ({ result: `0x${word(50n * WAD)}` }) });
  const env = armedEnv("HIDDEN_EDGES", { keyFile: writeKeyFile(dir), extra });
  const s = await S.openEvmLiveSession({
    config: S.resolveLiveArming(env, hiddenEdgesLiveSpec({})).config, env, stateDir: path.join(dir, "state"),
    deps: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [], onEvent: () => {} },
  });
  return { s, mock };
}
async function withDir(fn) {
  const dir = tempDir("apex-w67-");
  try {
    await fn(dir);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

test("the four audit probes (withdraw / redeem / borrow to a stranger, transferFromMax) are refused before signing", () => withDir(async (dir) => {
  const { s, mock } = await session(dir);
  try {
    const expect = { withdraw: /^EVC_ITEM_RECEIVER_NOT_OURS: item 5/, redeem: /^EVC_ITEM_RECEIVER_NOT_OURS: item 5/, borrow: /^EVC_ITEM_RECEIVER_NOT_OURS: item 5/, transferFromMax: /^EVC_ITEM_NOT_ALLOWLISTED: item 5/ };
    for (const [name, [target, data]] of Object.entries(PROBES)) {
      const r = await s.executeOne(plan(withItem(target, data)));
      assert.equal(r.outcome, "POLICY_REFUSED", `${name}: ${JSON.stringify(r)}`);
      assert.match(r.reason, expect[name], name);
    }
    assert.equal(mock.state.relayLog.length, 0, "nothing reached any relay");
  } finally {
    s.close();
  }
}));

test("the Euler builder's real liquidation + unwind still signs byte-identically (W65 pinned hash)", () => withDir(async (dir) => {
  const { s, mock } = await session(dir);
  try {
    const r = await s.executeOne(plan(UNWIND));
    assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
    assert.equal(S.keccak256Hex(S.hexToBytes(mock.bundleTxs()[0])), "0x500761305b1342f49e49e91b235111208fca3851d858f21ea9ade30acab8c1d6");
  } finally {
    s.close();
  }
}));

test("receivers that are ours pass; the liquidator defaults to the signer's sub-account 255", () => {
  const cfg = { prefix: "HIDDEN_EDGES", chains: new Map([[1, { chainId: 1 }]]) };
  const p = S.buildEvmCallPolicy({ config: cfg, env: { EULER_EVC: EVC, ...OURS } });
  assert.deepEqual([...p.evcReceivers].sort(), [LIQ, SWAPPER].sort());
  const check = (pol, items) => S.callPolicyProblem(pol, { chainId: 1, to: EVC, data: batch(items) });
  assert.equal(check(p, withItem(VAULT, call("withdraw(uint256,address,address)", [1n, SWAPPER, LIQ]))), null, "withdraw to the swapper");
  assert.equal(check(p, withItem(VAULT, call("borrow(uint256,address)", [1n, LIQ]))), null, "borrow to the liquidator");
  assert.match(check(p, withItem(VAULT, E.encodeEvkRepayWithShares({ amount: 1n, receiver: STRANGER }))), /^EVC_ITEM_RECEIVER_NOT_OURS/, "repaying a stranger's debt");
  const signer = A(0x1234500);
  const d = S.buildEvmCallPolicy({ config: cfg, env: { EULER_EVC: EVC }, signerAddress: signer });
  assert.deepEqual([...d.evcReceivers], [A(0x12345ff)], "signer XOR 255, no swapper configured");
  assert.match(check(d, UNWIND), /^EVC_ITEM_RECEIVER_NOT_OURS: item 2/, "redeem to an unlisted swapper");
  for (const bad of [{ EULER_LIQUIDATOR_OWNER: "0x12" }, { EULER_LIQUIDATOR_SUB_ID: "256" }, { HIDDEN_EDGES_EULER_SWAPPERS: `${SWAPPER},0xzz` }]) {
    assert.throws(() => S.buildEvmCallPolicy({ config: cfg, env: { ...OURS, ...bad } }), (e) => e.code === "CALL_POLICY_INVALID", JSON.stringify(bad));
  }
});

test("an unknown raw item needs an explicit owner row on that (chain, target, selector); built-in rules never admit items", () => {
  const cfg = { prefix: "HIDDEN_EDGES", chains: new Map([[1, { chainId: 1, executorV3: A(0xe7e) }]]) };
  const RAW = A(0x5a5);
  const raw = withItem(RAW, "0x12345678");
  const check = (env, items) => S.callPolicyProblem(S.buildEvmCallPolicy({ config: cfg, env: { ...OURS, ...env } }), { chainId: 1, to: EVC, data: batch(items) });
  assert.match(check({}, raw), /^EVC_ITEM_NOT_ALLOWLISTED: item 5/);
  const row = (to, chainId) => ({ HIDDEN_EDGES_ALLOWED_CALLS_JSON: JSON.stringify([{ to, selector: "0x12345678", maxValueWei: "0", ...(chainId ? { chainId } : {}) }]) });
  assert.equal(check(row(RAW), raw), null, "owner-listed raw selector");
  assert.match(check(row(STRANGER), raw), /^EVC_ITEM_NOT_ALLOWLISTED/, "row on another target");
  assert.match(check(row(RAW, 8453), raw), /^EVC_ITEM_NOT_ALLOWLISTED/, "row on another chain");
  const v3Entry = withItem(A(0xe7e), `${S.V3_ENTRY_SELECTORS[0]}00`);
  assert.match(check({}, v3Entry), /^EVC_ITEM_NOT_ALLOWLISTED/, "auto V3 executor rule is not an EVC item rule");
  const xfer = { HIDDEN_EDGES_ALLOWED_CALLS_JSON: JSON.stringify([{ to: COL, selector: "0xa9059cbb", maxValueWei: "0" }]) };
  assert.match(check(xfer, withItem(COL, call("transfer(address,uint256)", [STRANGER, 1n]))), /^EVC_ITEM_TOKEN_MOVE/, "an owner row never re-admits an ERC-20 move");
  const wd = { HIDDEN_EDGES_ALLOWED_CALLS_JSON: JSON.stringify([{ to: VAULT, selector: PROBES.withdraw[1].slice(0, 10), maxValueWei: "0" }]) };
  assert.match(check(wd, withItem(...PROBES.withdraw)), /^EVC_ITEM_RECEIVER_NOT_OURS/, "an owner row never waives the receiver check");
});

test("allowlist selectors are pinned to the encoder's EOA selectors", () => {
  const X = E.EOA_SELECTORS;
  assert.deepEqual(S.EVC_ITEM_SELECTORS, [X.evkLiquidate, X.evkRepayWithShares, X.evkDisableController, X.swapVerifierVerifyDebtMax]);
  assert.deepEqual(Object.keys(S.EVC_RECEIVER_ARG), ["0xb460af94", "0xba087652", "0x4b3fd148", X.evkRepayWithShares]);
});
