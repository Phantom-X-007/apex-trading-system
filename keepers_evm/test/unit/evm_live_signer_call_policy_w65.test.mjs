/**
 * W65 (lane-b) — SIGN-1 / R-214 / R-081: the node EVM live session's call policy and foreign-nonce guard.
 * Every scenario runs offline against the in-memory chain + relays in live_harness.mjs with throwaway test keys.
 * Each refusal below was signed and broadcast by the pre-W65 session (reproduced from the audit probes).
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";

import * as E from "../../executor_v3_encoder.mjs";
import * as S from "../../evm_live_signer.mjs";
import { keeperLiveSpec, parseSkyTakes } from "../../keeper_live_plans.mjs";
import { hiddenEdgesLiveSpec } from "../../../evm_hidden_edges_bot/hidden_edges_live_plans.mjs";
import { armedEnv, createMockEvm, tempDir, word, writeKeyFile } from "./live_harness.mjs";
import { pegKeeperRow } from "./pegkeeper_membership_fixture.mjs";

const A = (n) => `0x${BigInt(n).toString(16).padStart(40, "0")}`;
const WAD = 10n ** 18n;
const POOL = A(0x9101);
const STRANGER = A(0xabab);
const [EVC, VAULT, COL, VERIFIER, SWAPPER, LIQ] = [A(0xe0c), A(0xa11), A(0xc01), A(0x7e1), A(0x5a9), A(0x11d)];

async function open(dir, mock, { prefix = "KEEPER", spec = keeperLiveSpec({}), extra = {}, fsImpl } = {}) {
  fs.mkdirSync(dir, { recursive: true });
  const env = armedEnv(prefix, { keyFile: writeKeyFile(dir), extra });
  const events = [];
  const session = await S.openEvmLiveSession({
    config: S.resolveLiveArming(env, spec).config, env, stateDir: path.join(dir, "state"),
    deps: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [], onEvent: (e) => events.push(e), ...(fsImpl ? { fsImpl } : {}) },
  });
  return { session, events };
}
const pk = (mock, extra = {}) => ({ id: "pk", chainId: 1, kind: "EOA", to: POOL, data: E.encodePegKeeperUpdate({ beneficiary: mock.signer.address }), value: 0n, expectedProfitWei: 10n ** 16n, ...extra });
const POOLS = { KEEPER_PEGKEEPER_POOLS_JSON: JSON.stringify([pegKeeperRow(POOL, { id: "p" })]) };
const positive = () => createMockEvm({ onCall: () => ({ result: `0x${word(50n * WAD)}` }) });
const evcBatchRaw = (items) => E.encodeFunctionCall(E.EOA_SIGNATURES.evcBatch, [items.map((i) => [i.targetContract, i.onBehalfOfAccount, i.value ?? 0n, i.data])]);
/** The liquidation + its risk-reducing unwind, as the Euler builder emits it: liquidate, redeem collateral to the swapper, repay, disable, verify no debt. */
const UNWIND = [
  { targetContract: EVC, onBehalfOfAccount: S.ZERO_ADDRESS, data: E.encodeEvcEnableController({ account: LIQ, vault: VAULT }) },
  { targetContract: VAULT, onBehalfOfAccount: LIQ, data: E.encodeEvkLiquidate({ violator: STRANGER, collateral: COL, repayAssets: 10n, minYieldBalance: 1n }) },
  { targetContract: COL, onBehalfOfAccount: LIQ, data: E.encodeFunctionCall("redeem(uint256,address,address)", [5n, SWAPPER, LIQ]) },
  { targetContract: VAULT, onBehalfOfAccount: LIQ, data: E.encodeEvkRepayWithShares({ amount: 10n, receiver: LIQ }) },
  { targetContract: VAULT, onBehalfOfAccount: LIQ, data: E.encodeEvkDisableController() },
  { targetContract: VERIFIER, onBehalfOfAccount: LIQ, data: E.encodeVerifyDebtMax({ vault: VAULT, account: LIQ, amountMax: 0n, deadline: 2_000_000_000n }) },
];
const evcPlan = (items) => ({ id: "euler", chainId: 1, kind: "EOA", to: EVC, data: evcBatchRaw(items), value: 0n, expectedProfitWei: 10n ** 16n });
// W67: the EVC item allowlist pays only our receivers -> name LIQ as the liquidator sub-account (owner XOR 255) and SWAPPER,
// and touches only the owner route table's vaults / collaterals / verifiers
const ROUTES = JSON.stringify({ [VAULT]: { chainId: 1, collaterals: [COL], items: [{ kind: "verifyDebtMax", verifier: VERIFIER }] } });
const HE = { prefix: "HIDDEN_EDGES", spec: hiddenEdgesLiveSpec({}), extra: { EULER_EVC: EVC, EULER_LIQUIDATOR_OWNER: A(0x11d ^ 0xff), HIDDEN_EDGES_EULER_SWAPPERS: SWAPPER, HIDDEN_EDGES_EULER_ROUTES_JSON: ROUTES } };

async function withDir(fn) {
  const dir = tempDir("apex-w65-");
  try {
    await fn(dir);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

test("value > 0 is refused before signing unless an explicit owner row allows (to, selector, maxValueWei)", () => withDir(async (dir) => {
  const mock = positive();
  const { session, events } = await open(path.join(dir, "a"), mock, { extra: POOLS });
  try {
    const r = await session.executeOne(pk(mock, { value: 1n }));
    assert.equal(r.outcome, "POLICY_REFUSED", JSON.stringify(r));
    assert.match(r.reason, /^CALL_VALUE_NOT_ALLOWED/);
    const eth = await session.executeOne({ id: "5eth", chainId: 1, kind: "EOA", to: STRANGER, data: "0x", value: 5n * WAD, expectedProfitWei: 10n ** 17n });
    assert.match(eth.reason, /^CALL_NOT_ALLOWLISTED/, "a plain ETH send to a stranger");
    assert.equal(mock.state.relayLog.length, 0, "nothing reached any relay");
    assert.ok(events.some((e) => e.type === "LIVE_CALL_REFUSED"));
  } finally {
    session.close();
  }
  const rule = { KEEPER_ALLOWED_CALLS_JSON: JSON.stringify([{ to: POOL, selector: S.POLICY_SELECTORS.pegKeeperUpdate, maxValueWei: "5" }]) };
  const s2 = await open(path.join(dir, "b"), mock, { extra: rule });
  try {
    assert.match((await s2.session.executeOne(pk(mock, { value: 6n }))).reason, /^CALL_VALUE_NOT_ALLOWED: value 6 > allowed 5/);
    assert.equal((await s2.session.executeOne(pk(mock, { value: 5n }))).outcome, "BROADCAST");
  } finally {
    s2.session.close();
  }
}));

test("a call outside the bot's (to, selector) allowlist is refused; an empty allowlist refuses everything; a bad row refuses to open", () => withDir(async (dir) => {
  const mock = positive();
  const { session } = await open(path.join(dir, "a"), mock, { extra: { ...POOLS, KEEPER_SKY_DOG_ADDRESS: A(0xd09) } });
  try {
    const transfer = E.encodeFunctionCall("transfer(address,uint256)", [STRANGER, 10n ** 24n]);
    assert.match((await session.executeOne(pk(mock, { data: transfer }))).reason, /^CALL_NOT_ALLOWLISTED/, "ERC-20 transfer on a listed address");
    const bark = E.encodeDogBark({ ilk: "ETH-A", urn: A(0x601), kpr: mock.signer.address });
    assert.match((await session.executeOne(pk(mock, { to: STRANGER, data: bark }))).reason, /^CALL_NOT_ALLOWLISTED/, "bark on an unconfigured Dog (audit case E)");
    assert.equal(mock.state.relayLog.length, 0);
  } finally {
    session.close();
  }
  const empty = await open(path.join(dir, "b"), mock);
  try {
    assert.match((await empty.session.executeOne(pk(mock))).reason, /^CALL_NOT_ALLOWLISTED/, "no configured callee -> fail closed");
  } finally {
    empty.session.close();
  }
  await assert.rejects(open(path.join(dir, "c"), mock, { extra: { KEEPER_ALLOWED_CALLS_JSON: "[{\"to\":\"0x12\"}]" } }), (e) => e.code === "CALL_POLICY_INVALID");
}));

test("EVC batch: ERC-20 transfer / approve / transferFrom or a valued item is refused; the liquidation's risk-reducing unwind still goes out", () => withDir(async (dir) => {
  const mock = positive();
  const { session } = await open(dir, mock, HE);
  try {
    const bad = [
      E.encodeFunctionCall("transfer(address,uint256)", [STRANGER, 1n]),
      E.encodeFunctionCall("approve(address,uint256)", [STRANGER, S.MAX_UINT256]),
      E.encodeFunctionCall("transferFrom(address,address,uint256)", [LIQ, STRANGER, 1n]),
    ];
    for (const data of bad) {
      const r = await session.executeOne(evcPlan([...UNWIND.slice(0, 2), { targetContract: COL, onBehalfOfAccount: LIQ, data }, ...UNWIND.slice(3)]));
      assert.match(r.reason, /^EVC_ITEM_TOKEN_MOVE: item 2/, JSON.stringify(r));
    }
    const valued = await session.executeOne(evcPlan([...UNWIND, { targetContract: SWAPPER, onBehalfOfAccount: LIQ, value: 1n, data: "0x12345678" }]));
    assert.match(valued.reason, /^EVC_ITEM_VALUE: item 6/);
    const wrapped = E.encodeFunctionCall("call(address,address,uint256,bytes)", [COL, LIQ, 0n, bad[0]]);
    assert.match((await session.executeOne(evcPlan([{ targetContract: EVC, onBehalfOfAccount: S.ZERO_ADDRESS, data: wrapped }, ...UNWIND]))).reason, /^EVC_ITEM_EVC_CALL: item 0/, "EVC.call wrapping a transfer");
    assert.match((await session.executeOne({ ...evcPlan(UNWIND), data: `${S.POLICY_SELECTORS.evcBatch}${"f".repeat(64)}` })).reason, /^EVC_BATCH_MALFORMED/);
    assert.match((await session.executeOne({ ...evcPlan(UNWIND), to: VAULT })).reason, /^CALL_NOT_ALLOWLISTED/, "batch only on EULER_EVC");
    assert.equal(mock.state.relayLog.length, 0);
    const ok = await session.executeOne(evcPlan(UNWIND));
    assert.equal(ok.outcome, "BROADCAST", "repay / disableController / verifyDebtMax / redeem-to-swapper are never blocked");
  } finally {
    session.close();
  }
}));

test("Clipper.take: `who` must be on KEEPER_SKY_TAKE_CALLEES, in parseSkyTakes and again on the signed calldata", () => withDir(async (dir) => {
  const CLIP = A(0x800);
  const CALLEE = A(0x900);
  const row = (who) => JSON.stringify([{ clipper: CLIP, auctionId: "42", amt: "1", max: "1", who, data: "0x", minProfitDaiWad: "1" }]);
  assert.throws(() => parseSkyTakes(row(STRANGER), { callees: CALLEE }), (e) => e.code === "TAKE_CALLEE_NOT_ALLOWLISTED");
  assert.throws(() => parseSkyTakes(row(CALLEE), { callees: "" }), (e) => e.code === "TAKE_CALLEE_NOT_ALLOWLISTED", "empty list refuses every take");
  assert.equal(parseSkyTakes(row(CALLEE), { callees: `${STRANGER.toUpperCase().replace("0X", "0x")}, ${CALLEE}` })[0].who, CALLEE);
  const mock = positive();
  const { session } = await open(dir, mock, { extra: { KEEPER_SKY_TAKES_JSON: row(CALLEE), KEEPER_SKY_TAKE_CALLEES: CALLEE } });
  try {
    const take = (who) => ({ id: "take", chainId: 1, kind: "EOA", to: CLIP, data: E.encodeClipperTake({ id: 42n, amt: 1n, max: 1n, who, data: "0x" }), value: 0n, expectedProfitWei: 10n ** 16n });
    assert.match((await session.executeOne(take(STRANGER))).reason, /^TAKE_CALLEE_NOT_ALLOWLISTED/);
    assert.equal((await session.executeOne(take(CALLEE))).outcome, "BROADCAST");
  } finally {
    session.close();
  }
}));

test("nonce: pending != latest refuses; a foreign tx on the key refuses, is recorded, survives restart, never resent", () => withDir(async (dir) => {
  const mock = positive();
  let { session, events } = await open(dir, mock, { extra: POOLS });
  try {
    mock.state.nonce = 5n;
    mock.state.pendingNonce = 4n;
    assert.match((await session.executeOne(pk(mock))).reason, /^NONCE_RPC_DISAGREE: pending 4 < latest 5/);
    mock.state.pendingNonce = null;
    const a = (await session.executePlans([pk(mock)])).results[0];
    assert.equal(a.nonce, 5);
    mock.mine(a.txHash);
    assert.equal((await session.executePlans([pk(mock)])).results[0].nonce, 6, "our own mined tx moves the mark");
    mock.mine((await session.journal(1).record()).hash);
    mock.state.nonce += 1n; // a transaction from this key that the journal never wrote
    const sent = mock.state.relayLog.length;
    const r = (await session.executePlans([pk(mock)])).results[0];
    assert.equal(r.outcome, "BLOCKED_FOREIGN_NONCE", JSON.stringify(r));
    assert.match(r.reason, /FOREIGN_NONCE: chain nonce 8 != journal 7/);
    assert.ok(events.some((e) => e.type === "LIVE_FOREIGN_NONCE" && e.latest === 8 && e.expected === 7));
    session.close();
    ({ session } = await open(dir, mock, { extra: POOLS }));
    assert.equal((await session.executePlans([pk(mock)])).results[0].outcome, "BLOCKED_FOREIGN_NONCE", "restart does not forget");
    assert.equal(mock.state.relayLog.length, sent, "never sent while foreign");
    fs.rmSync(S.nonceMarkPath(path.join(dir, "state"), 1, mock.signer.address)); // the operator checked the wallet
    assert.equal((await session.executePlans([pk(mock)])).results[0].nonce, 8);
  } finally {
    session.close();
  }
}));

test("replaced / consumed nonce: refused until our own hash is found (a lagging node heals, nothing is resent)", () => withDir(async (dir) => {
  const mock = positive();
  const { session, events } = await open(dir, mock, { extra: POOLS });
  try {
    const a = (await session.executePlans([pk(mock)])).results[0];
    mock.state.nonce = 1n; // the nonce moved but no receipt for our hash (replaced, or a lagging read node)
    const r = (await session.executePlans([pk(mock)])).results[0];
    assert.equal(r.outcome, "BLOCKED_FOREIGN_NONCE", JSON.stringify(r));
    assert.equal(session.journal(1).record(), null, "the record is settled (NONCE_CONSUMED_BY_OTHER), never re-sent");
    mock.state.receipts.set(a.txHash, { transactionHash: a.txHash, blockNumber: "0x1", status: "0x1", gasUsed: "0x1", effectiveGasPrice: "0x1" });
    const healed = (await session.executePlans([pk(mock)])).results[0];
    assert.equal(healed.outcome, "BROADCAST");
    assert.equal(healed.nonce, 1);
    assert.ok(events.some((e) => e.type === "LIVE_NONCE_MARK_HEALED"));
  } finally {
    session.close();
  }
}));

test("a lost nonce-mark write after our own tx mined (full disk) heals on the next pass instead of blocking the chain", () => withDir(async (dir) => {
  const mock = positive();
  let markFails = false;
  const fsImpl = { ...fs, renameSync: (from, to) => {
    if (markFails && path.basename(String(to)).startsWith("live_nonce_mark_")) throw Object.assign(new Error("ENOSPC: no space left on device"), { code: "ENOSPC" });
    return fs.renameSync(from, to);
  } };
  const { session } = await open(dir, mock, { extra: POOLS, fsImpl });
  try {
    const a = (await session.executePlans([pk(mock)])).results[0];
    assert.equal(a.outcome, "BROADCAST");
    mock.mine(a.txHash);
    markFails = true; // the settle's mark write is lost (and nothing new may be signed while the mark cannot be written)
    const during = (await session.executePlans([pk(mock)])).results[0];
    assert.notEqual(during.outcome, "BROADCAST", JSON.stringify(during));
    markFails = false; // disk healthy again
    const after = (await session.executePlans([pk(mock)])).results[0];
    assert.equal(after.outcome, "BROADCAST", `our own mined hash must heal the mark, not read as FOREIGN_NONCE: ${JSON.stringify(after)}`);
    assert.equal(after.nonce, 1);
  } finally {
    session.close();
  }
}));

test("calldata that is neither empty nor a whole selector is refused, even against an owner '0x' row", () => {
  const policy = { rules: new Map([[`1|${POOL}|0x`, 0n]]), takeCallees: new Set() };
  assert.equal(S.callPolicyProblem(policy, { chainId: 1, to: POOL, data: "0x" }), null);
  for (const data of ["0x123456", "0x1", "0x1234567", "0xzz345678"]) assert.match(S.callPolicyProblem(policy, { chainId: 1, to: POOL, data }), /^CALL_DATA_MALFORMED/, data);
});

// keccak256 of the raw signed tx produced for these allowed plans by the pre-W65 session (same key, chain, fees)
const PINNED = {
  pegKeeper: "0x0a1b857a52c7b14c81a04d44e5e98bfa1cbb6ff04114c91abc2762ad3fa8b2a1",
  evcBatch: "0x500761305b1342f49e49e91b235111208fca3851d858f21ea9ade30acab8c1d6",
};
test("allowed plans sign byte-identical to the pre-W65 session (differential)", () => withDir(async (dir) => {
  const got = {};
  for (const [name, setup, plan] of [["pegKeeper", { extra: POOLS }, pk], ["evcBatch", HE, () => evcPlan(UNWIND)]]) {
    const mock = positive();
    const { session } = await open(path.join(dir, name), mock, setup);
    try {
      assert.equal((await session.executeOne(plan(mock))).outcome, "BROADCAST");
      got[name] = S.keccak256Hex(S.hexToBytes(mock.bundleTxs()[0]));
    } finally {
      session.close();
    }
  }
  assert.deepEqual(got, PINNED);
}));

test("policy selectors are pinned to the encoder's; the configured V3 executor admits only its entrypoints", () => {
  for (const k of Object.keys(S.POLICY_SELECTORS)) assert.equal(S.POLICY_SELECTORS[k], E.EOA_SELECTORS[k]);
  assert.deepEqual(S.V3_ENTRY_SELECTORS, Object.values(E.V3_SELECTORS));
  assert.deepEqual(S.ERC20_MOVE_SELECTORS, ["0xa9059cbb", "0x095ea7b3", "0x23b872dd"]);
  const EXEC = A(0xe7e);
  const policy = S.buildEvmCallPolicy({ config: { prefix: "UNIV4_FLUID", chains: new Map([[8453, { chainId: 8453, executorV3: EXEC }]]) }, env: {} });
  for (const sel of S.V3_ENTRY_SELECTORS) assert.equal(S.callPolicyProblem(policy, { chainId: 8453, to: EXEC, data: `${sel}00` }), null);
  assert.match(S.callPolicyProblem(policy, { chainId: 8453, to: EXEC, data: "0x" }), /^CALL_NOT_ALLOWLISTED/);
  assert.match(S.callPolicyProblem(policy, { chainId: 1, to: EXEC, data: S.V3_ENTRY_SELECTORS[0] }), /^CALL_NOT_ALLOWLISTED/, "per chain");
  assert.match(S.callPolicyProblem(policy, { chainId: 8453, to: EXEC, data: S.V3_ENTRY_SELECTORS[0], value: 1n }), /^CALL_VALUE_NOT_ALLOWED/);
});
