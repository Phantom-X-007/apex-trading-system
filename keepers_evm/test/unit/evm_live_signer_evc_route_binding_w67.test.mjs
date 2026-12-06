/**
 * W67 (lane-b) — GPT-6.2-Sol review of PR #674 (head 0641752a). Every probe below passed that head's EVC item policy:
 *   P1-1 withdraw / redeem / borrow were checked for a receiver only (any target), and the decoder dropped
 *        onBehalfOfAccount, so an external item could run on behalf of any account;
 *   P1-2 route authorization was pooled: collaterals / verifiers of every route (and every chain) admitted every batch,
 *        and case-equivalent duplicate route keys were unioned;
 *   P1-3 the batch never had to END with verifyDebtMax(liability vault, liquidator, 0, deadline);
 *   P2   a non-array route.collaterals threw an uncoded TypeError.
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
const OWNER = A(0x11d ^ 0xff); // the liquidator's owner account (the signer in production): LIQ = OWNER XOR 255
const [EVC, VAULT, COL, VERIFIER, SWAPPER, LIQ] = [A(0xe0c), A(0xa11), A(0xc01), A(0x7e1), A(0x5a9), A(0x11d)];
const [VAULT2, COL2, VERIFIER2] = [A(0xa22), A(0xc02), A(0x7e2)];
const route = (collaterals, verifier, extra = {}) => ({ chainId: 1, collaterals, items: [{ kind: "verifyDebtMax", verifier }], ...extra });
/** Two owner routes: (VAULT, COL, VERIFIER) and (VAULT2, COL2, VERIFIER2), both on chain 1. */
const ROUTES = JSON.stringify({ [VAULT]: route([COL], VERIFIER), [VAULT2]: route([COL2], VERIFIER2) });
const OURS = { EULER_EVC: EVC, EULER_LIQUIDATOR_OWNER: OWNER, HIDDEN_EDGES_EULER_SWAPPERS: SWAPPER, HIDDEN_EDGES_EULER_ROUTES_JSON: ROUTES };
const call = (sig, args) => E.encodeFunctionCall(sig, args);
/** The Euler builder's liquidation + unwind (same bytes as the W65 / W67 pinned fixture). */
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
const policyOf = (env = {}) => S.buildEvmCallPolicy({ config: { prefix: "HIDDEN_EDGES", chains: new Map([[1, { chainId: 1 }]]) }, env: { ...OURS, ...env } });
const check = (items, env = {}, chainId = 1) => S.callPolicyProblem(policyOf(env), { chainId, to: EVC, data: batch(items) });
/** UNWIND with item k patched. */
const at = (k, patch) => UNWIND.map((it, j) => (j === k ? { ...it, ...patch } : it));
/** UNWIND with one extra item spliced in before the final verifyDebtMax (index 5). */
const before5 = (it) => [...UNWIND.slice(0, 5), it, UNWIND[5]];
const vdm = (o = {}) => ({ targetContract: VERIFIER, onBehalfOfAccount: LIQ, data: E.encodeVerifyDebtMax({ vault: VAULT, account: LIQ, amountMax: 0n, deadline: 2_000_000_000n, ...o }) });
const isPolicyInvalid = (e) => e instanceof S.LiveSignerError && e.code === "CALL_POLICY_INVALID";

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
  const dir = tempDir("apex-w67-gpt-");
  try {
    await fn(dir);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

test("end to end: each GPT review probe is refused before signing; the builder's unwind still signs byte-identically", () => withDir(async (dir) => {
  const { s, mock } = await session(dir);
  try {
    const probes = {
      "no final verifyDebtMax": [UNWIND.slice(0, 5), /^EVC_FINAL_NOT_VERIFY_DEBT: item 4/],
      "final verifyDebtMax allows residual debt": [[...UNWIND.slice(0, 5), vdm({ amountMax: S.MAX_UINT256 })], /^EVC_FINAL_DEBT_NOT_ZERO: item 5/],
      "withdraw from an unlisted target to the liquidator": [before5({ targetContract: STRANGER, onBehalfOfAccount: LIQ, data: call("withdraw(uint256,address,address)", [1n, LIQ, LIQ]) }), /^EVC_ITEM_TARGET_NOT_LISTED: item 5/],
      "redeem on behalf of the owner's main account": [at(2, { onBehalfOfAccount: OWNER }), /^EVC_ITEM_ON_BEHALF_NOT_LIQUIDATOR: item 2/],
      "seize another route's collateral": [at(1, { data: E.encodeEvkLiquidate({ violator: STRANGER, collateral: COL2, repayAssets: 10n, minYieldBalance: 1n }) }), /^EVC_ITEM_VAULT_NOT_LISTED: item 1/],
      "verify on another route's verifier": [at(5, { targetContract: VERIFIER2 }), /^EVC_ITEM_TARGET_NOT_LISTED: item 5/],
    };
    for (const [name, [items, reason]] of Object.entries(probes)) {
      const r = await s.executeOne(plan(items));
      assert.equal(r.outcome, "POLICY_REFUSED", `${name}: ${JSON.stringify(r)}`);
      assert.match(r.reason, reason, name);
    }
    assert.equal(mock.state.relayLog.length, 0, "nothing reached any relay");
    const ok = await s.executeOne(plan(UNWIND));
    assert.equal(ok.outcome, "BROADCAST", JSON.stringify(ok));
    assert.equal(S.keccak256Hex(S.hexToBytes(mock.bundleTxs()[0])), "0x500761305b1342f49e49e91b235111208fca3851d858f21ea9ade30acab8c1d6");
  } finally {
    s.close();
  }
}));

test("P1-1: withdraw / redeem / borrow must target the selected route's liability vault or a collateral (or an owner row)", () => {
  const payouts = {
    withdraw: call("withdraw(uint256,address,address)", [1n, LIQ, LIQ]),
    redeem: call("redeem(uint256,address,address)", [1n, SWAPPER, LIQ]),
    borrow: call("borrow(uint256,address)", [1n, LIQ]),
  };
  for (const [name, data] of Object.entries(payouts)) {
    const item = (target) => before5({ targetContract: target, onBehalfOfAccount: LIQ, data });
    assert.equal(check(item(VAULT)), null, `${name} on the route's liability vault`);
    assert.equal(check(item(COL)), null, `${name} on the route's collateral`);
    for (const [where, target] of [["an unlisted contract", STRANGER], ["another route's vault", VAULT2], ["another route's collateral", COL2], ["the route's verifier", VERIFIER]]) {
      assert.match(check(item(target)), /^EVC_ITEM_TARGET_NOT_LISTED: item 5/, `${name} on ${where}`);
    }
    const row = (chainId) => ({ HIDDEN_EDGES_ALLOWED_CALLS_JSON: JSON.stringify([{ to: STRANGER, selector: data.slice(0, 10), maxValueWei: "0", chainId }]) });
    assert.equal(check(item(STRANGER), row(1)), null, `${name}: an owner row on (chain, target, selector) admits that target`);
    assert.match(check(item(STRANGER), row(8453)), /^EVC_ITEM_TARGET_NOT_LISTED: item 5/, `${name}: an owner row on another chain does not`);
    const toStranger = before5({ targetContract: STRANGER, onBehalfOfAccount: LIQ, data: data.replace(LIQ.slice(2), STRANGER.slice(2)).replace(SWAPPER.slice(2), STRANGER.slice(2)) });
    assert.match(check(toStranger, row(1)), /^EVC_ITEM_RECEIVER_NOT_OURS: item 5/, `${name}: an owner row never waives the receiver check`);
  }
  assert.match(check(at(3, { data: E.encodeEvkRepayWithShares({ amount: 10n, receiver: SWAPPER }) })), /^EVC_ITEM_RECEIVER_NOT_OURS: item 3/, "repayWithShares repays only the liquidator's own debt");
});

test("P1-1: the decoder keeps onBehalfOfAccount; every external item runs on behalf of the liquidator, EVC self-calls on behalf of address(0)", () => {
  assert.deepEqual(S.decodeEvcBatchItems(batch(UNWIND)).map((it) => it.onBehalfOfAccount), [S.ZERO_ADDRESS, LIQ, LIQ, LIQ, LIQ, LIQ]);
  for (const k of [1, 2, 3, 4, 5]) {
    for (const who of [STRANGER, OWNER, S.ZERO_ADDRESS]) {
      assert.match(check(at(k, { onBehalfOfAccount: who })), new RegExp(`^EVC_ITEM_ON_BEHALF_NOT_LIQUIDATOR: item ${k}`), `item ${k} on behalf of ${who}`);
    }
  }
  assert.match(check(at(0, { onBehalfOfAccount: LIQ })), /^EVC_ITEM_ON_BEHALF_NOT_LIQUIDATOR: item 0/, "an EVC self-call with a non-zero onBehalfOfAccount");
  const RAW = A(0x5a5);
  const row = { HIDDEN_EDGES_ALLOWED_CALLS_JSON: JSON.stringify([{ to: RAW, selector: "0x12345678", maxValueWei: "0" }]) };
  assert.equal(check(before5({ targetContract: RAW, onBehalfOfAccount: LIQ, data: "0x12345678" }), row), null, "owner-listed raw item on behalf of the liquidator");
  assert.match(check(before5({ targetContract: RAW, onBehalfOfAccount: OWNER, data: "0x12345678" }), row), /^EVC_ITEM_ON_BEHALF_NOT_LIQUIDATOR: item 5/, "an owner row never waives the account check");
  const signerOnly = S.buildEvmCallPolicy({ config: { prefix: "HIDDEN_EDGES", chains: new Map([[1, { chainId: 1 }]]) }, env: { EULER_EVC: EVC, HIDDEN_EDGES_EULER_ROUTES_JSON: ROUTES }, signerAddress: OWNER });
  assert.equal(signerOnly.euler.liquidator, LIQ, "no EULER_LIQUIDATOR_OWNER: the signer's sub-account 255");
  const dirty = batch(UNWIND).replace(`${"0".repeat(24)}${EVC.slice(2)}`, `ff${"0".repeat(22)}${EVC.slice(2)}`);
  assert.equal(S.decodeEvcBatchItems(dirty), null, "an address word with dirty upper bytes is malformed");
  assert.match(S.callPolicyProblem(policyOf(), { chainId: 1, to: EVC, data: dirty }), /^EVC_BATCH_MALFORMED/);
});

test("P1-2: one batch uses only ITS route's liability vault, collaterals and verifier, never another route's", () => {
  assert.equal(check(UNWIND), null, "the builder's unwind on its own route");
  const enable = (sig, vault) => ({ targetContract: EVC, onBehalfOfAccount: S.ZERO_ADDRESS, data: sig({ account: LIQ, vault }) });
  assert.match(check(at(1, { data: E.encodeEvkLiquidate({ violator: STRANGER, collateral: COL2, repayAssets: 10n, minYieldBalance: 1n }) })), /^EVC_ITEM_VAULT_NOT_LISTED: item 1/, "seizing another route's collateral");
  assert.match(check([UNWIND[0], enable(E.encodeEvcEnableCollateral, COL2), ...UNWIND.slice(1)]), /^EVC_ITEM_VAULT_NOT_LISTED: item 1/, "enabling another route's collateral");
  assert.match(check([enable(E.encodeEvcEnableController, VAULT2), ...UNWIND.slice(1)]), /^EVC_ITEM_VAULT_NOT_LISTED: item 0/, "another route's controller");
  assert.match(check(at(1, { targetContract: VAULT2 })), /^EVC_ITEM_TARGET_NOT_LISTED: item 1/, "liquidate on another route's vault");
  assert.match(check(at(3, { targetContract: VAULT2 })), /^EVC_ITEM_TARGET_NOT_LISTED: item 3/, "repayWithShares on another route's vault");
  assert.match(check(at(4, { targetContract: VAULT2 })), /^EVC_ITEM_TARGET_NOT_LISTED: item 4/, "disableController on another route's vault");
  assert.match(check(at(5, { targetContract: VERIFIER2 })), /^EVC_ITEM_TARGET_NOT_LISTED: item 5/, "another route's verifier");
  // the final check names VAULT2 (with VAULT2's own verifier): the batch is bound to VAULT2's route, so VAULT items are refused
  const v2 = { targetContract: VERIFIER2, onBehalfOfAccount: LIQ, data: E.encodeVerifyDebtMax({ vault: VAULT2, account: LIQ, amountMax: 0n, deadline: 2_000_000_000n }) };
  assert.match(check([...UNWIND.slice(0, 5), v2]), /^EVC_ITEM_VAULT_NOT_LISTED: item 0/, "verifying the other route's vault binds the batch to it");
  const own2 = [enable(E.encodeEvcEnableController, VAULT2), { targetContract: VAULT2, onBehalfOfAccount: LIQ, data: E.encodeEvkLiquidate({ violator: STRANGER, collateral: COL2, repayAssets: 1n, minYieldBalance: 1n }) }, v2];
  assert.equal(check(own2), null, "the second route's own batch");
});

test("P1-2: case-equivalent duplicate route keys refuse the policy and the session (CALL_POLICY_INVALID)", () => withDir(async (dir) => {
  const upper = `0x${VAULT.slice(2).toUpperCase()}`;
  const dupObj = JSON.stringify({ [VAULT]: route([COL], VERIFIER), [upper]: route([COL2], VERIFIER2) });
  const dupArr = JSON.stringify([{ key: VAULT, ...route([COL], VERIFIER) }, { key: upper, ...route([], VERIFIER) }]);
  for (const routes of [dupObj, dupArr]) {
    assert.throws(() => policyOf({ HIDDEN_EDGES_EULER_ROUTES_JSON: routes }), (e) => isPolicyInvalid(e) && /duplicate/.test(e.message), routes);
  }
  await assert.rejects(session(dir, { ...OURS, HIDDEN_EDGES_EULER_ROUTES_JSON: dupObj }), isPolicyInvalid);
}));

test("P1-2: a route authorizes only its own chainId (a missing chainId is EULER_CHAIN_ID)", () => {
  const only = (r, extra = {}) => ({ HIDDEN_EDGES_EULER_ROUTES_JSON: JSON.stringify({ [VAULT]: r }), ...extra });
  assert.match(check(UNWIND, only(route([COL], VERIFIER, { chainId: 8453 }))), /^EVC_ROUTE_NOT_LISTED: item 5/, "a Base route never authorizes a mainnet batch");
  const { chainId: _unused, ...noChain } = route([COL], VERIFIER);
  assert.equal(check(UNWIND, only(noChain)), null, "no chainId: the Euler chain (EULER_CHAIN_ID, default 1)");
  // EVC.batch on chain 1 via an owner row, but the Euler chain is Base: the chain-less route belongs to Base only
  const evcRow = { HIDDEN_EDGES_ALLOWED_CALLS_JSON: JSON.stringify([{ to: EVC, selector: S.POLICY_SELECTORS.evcBatch, maxValueWei: "0", chainId: 1 }]) };
  assert.match(check(UNWIND, only(noChain, { EULER_CHAIN_ID: "8453", ...evcRow })), /^EVC_ROUTE_NOT_LISTED: item 5/);
  assert.equal(check(UNWIND, only(noChain, { EULER_CHAIN_ID: "8453" }), 8453), null, "the same batch on the Euler chain");
  for (const chainId of ["base", 0, -1, 1.5]) {
    assert.throws(() => policyOf(only(route([COL], VERIFIER, { chainId }))), isPolicyInvalid, String(chainId));
  }
});

test("P1-3: the batch must END with verifyDebtMax(selected liability vault, liquidator, 0, deadline) on that route's verifier", () => {
  const head = UNWIND.slice(0, 5);
  assert.equal(check([...head, vdm()]), null);
  assert.match(check(head), /^EVC_FINAL_NOT_VERIFY_DEBT: item 4/, "no verifyDebtMax at all");
  assert.match(check([...UNWIND.slice(0, 4), vdm(), UNWIND[4]]), /^EVC_FINAL_NOT_VERIFY_DEBT: item 5/, "verifyDebtMax is not the last item");
  assert.match(check([...UNWIND, UNWIND[0]]), /^EVC_FINAL_NOT_VERIFY_DEBT: item 6/, "an EVC self-call after the check");
  assert.match(check([...head, vdm({ amountMax: 1n })]), /^EVC_FINAL_DEBT_NOT_ZERO: item 5/, "maxDebt 1");
  assert.match(check([...head, vdm({ amountMax: S.MAX_UINT256 })]), /^EVC_FINAL_DEBT_NOT_ZERO: item 5/, "maxDebt max");
  assert.match(check([...head, vdm({ account: STRANGER })]), /^EVC_FINAL_ACCOUNT_NOT_LIQUIDATOR: item 5/, "another account's debt");
  assert.match(check([...head, vdm({ account: OWNER })]), /^EVC_FINAL_ACCOUNT_NOT_LIQUIDATOR: item 5/, "the owner's main account");
  assert.match(check([...head, vdm({ vault: STRANGER })]), /^EVC_ROUTE_NOT_LISTED: item 5/, "an unlisted vault");
  assert.match(check([...head, { ...vdm(), data: vdm().data.slice(0, 10 + 64 * 3) }]), /^EVC_FINAL_NOT_VERIFY_DEBT: item 5/, "truncated calldata");
  assert.match(check([...head, { ...vdm(), targetContract: EVC, onBehalfOfAccount: S.ZERO_ADDRESS }]), /^EVC_ITEM_EVC_CALL: item 5/, "verifyDebtMax on the EVC itself");
});

test("P2: a non-array, missing or non-address collaterals is a coded CALL_POLICY_INVALID, never an uncoded TypeError", () => {
  for (const collaterals of [{}, false, true, 0, 7, COL, null, undefined, [123], [COL, "0xzz"], [S.ZERO_ADDRESS], [[COL]], [{ address: COL }]]) {
    const routes = JSON.stringify({ [VAULT]: { chainId: 1, collaterals, items: [{ kind: "verifyDebtMax", verifier: VERIFIER }] } });
    assert.throws(() => policyOf({ HIDDEN_EDGES_EULER_ROUTES_JSON: routes }), isPolicyInvalid, JSON.stringify(collaterals) ?? "undefined");
  }
  assert.equal(check(UNWIND, { HIDDEN_EDGES_EULER_ROUTES_JSON: JSON.stringify({ [VAULT]: route([COL], VERIFIER) }) }), null, "a valid array");
});
