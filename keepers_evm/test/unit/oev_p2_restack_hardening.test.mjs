// OEV P2 restack + pre-review hardening (lane-b): the #833 / #842 / #874 review rules R1-R9 and the OEV report rule,
// applied to oev_opportunity_eval.mjs (OEV_EVAL_RULES). Offline mocks only (oev_eval_fixture); nothing signed or sent.
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { describe, it } from "node:test";

import * as O from "../../oev_opportunity_eval.mjs";
import * as E from "../../executor_v3_encoder.mjs";
import { keeperCascadeSettings } from "../../keeper_runner.mjs";
import { RpcAnswerError, keccak256 } from "../../../evm_hidden_edges_bot/rpc_and_safety.mjs";
import { D1, E6, E8, ETH_AGG, EXEC, FLASH_STEPS_ARGS, USDC, V1, WAD, WETH, WSTETH, addr, forwardFor, forwardOf, oevChain, oevNode, quorumOf, trigger } from "./oev_eval_fixture.mjs";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const SETTINGS = keeperCascadeSettings({});
const [B1, B2, B3] = [addr(0xb1), addr(0xb2), addr(0xb3)];
const ethUser = (weth, usdc) => ({ coll: { [WETH]: weth }, debt: { [USDC]: usdc } });
const json = (x) => JSON.stringify(x, (_k, v) => (typeof v === "bigint" ? v.toString() : v));

function threeBorrowers(extra = {}) {
  const st = oevChain({ users: { [B1]: ethUser(10n * WAD, 24_000n * E6), [B2]: ethUser(8n * WAD, 19_500n * E6), [B3]: { coll: { [WSTETH]: 5n * WAD }, debt: { [USDC]: 14_000n * E6 } } }, extra });
  st.profit = { [B1]: 300n * E6, [B2]: 250n * E6, [B3]: 200n * E6 };
  return st;
}
async function run(st, { nodes = [oevNode(st), oevNode(st)], trig = trigger(2_850n * E8), fwd = forwardOf(trig), settings = SETTINGS, ev = null, quorum = null, borrowers = Object.keys(st.users) } = {}) {
  const q = quorum ?? await quorumOf(nodes);
  ev ??= O.createOevOpportunityEvaluator({ executors: new Map([[1, EXEC]]), settings });
  const out = await ev({ trigger: trig, forwardData: fwd, quorum: q, deployment: D1, borrowers });
  return { out, nodes, by: (b) => out.borrowers.find((x) => x.borrower === b) };
}

describe("R1 PIN: the aggregator storage word counts only with a confirmed pin", () => {
  it("a provider whose pin confirmation fails AFTER its storage reply is no answer (2 providers -> SCAN_QUORUM_UNMET)", async () => {
    const st = threeBorrowers();
    const { out } = await run(st, { nodes: [oevNode(st), oevNode(st, { pinLostAfterStorage: true })] });
    assert.equal(out.status, "SCAN_QUORUM_UNMET");
    assert.deepEqual(out.options, []);
  });
  it("with a third provider the confirmed two still agree: OK", async () => {
    const st = threeBorrowers();
    const { out } = await run(st, { nodes: [oevNode(st), oevNode(st, { pinLostAfterStorage: true }), oevNode(st)] });
    assert.equal(out.status, "OK");
  });
});

describe("R2 ANSWERS: the shared classification, all answers agree, distinct providers, strict batches", () => {
  it("a JSON-RPC error answer to the storage read is an answer that disagrees (3 providers: never outvoted)", async () => {
    const st = threeBorrowers();
    const bad = { storageAnswer: () => { throw new RpcAnswerError("SECRET-PROVIDER-TEXT", -32000, null); } };
    assert.equal((await run(st, { nodes: [oevNode(st), oevNode(st), oevNode(st, bad)] })).out.status, "SCAN_STATE_MISMATCH");
    const malformed = { storageAnswer: () => 12345 }; // R8: a non-string JSON value is a malformed reply, not a word
    assert.equal((await run(st, { nodes: [oevNode(st), oevNode(st), oevNode(st, malformed)] })).out.status, "SCAN_STATE_MISMATCH");
  });
  it("one provider's error answer on the READ batch or on the overridden batch refuses (strictAnswers), not outvoted 2-1", async () => {
    const st = threeBorrowers();
    const read = await run(st, { nodes: [oevNode(st), oevNode(st), oevNode(st, { batchError: (ov) => !ov })] });
    assert.ok(["SCAN_STATE_MISMATCH", "SIZING_STATE_MISMATCH"].includes(read.out.status), read.out.status);
    const over = await run(st, { nodes: [oevNode(st), oevNode(st), oevNode(st, { batchError: (ov) => ov })] });
    assert.equal(over.out.status, "SIM_PROVIDER_DISAGREEMENT");
  });
  it("two providers with ONE identity (rpcProviderKey) are one provider: the storage read refuses SCAN_QUORUM_UNMET", async () => {
    const st = threeBorrowers();
    const q = await quorumOf([oevNode(st), oevNode(st)]);
    const twin = { ...q, scanProviders: [q.scanProviders[0], { provider: q.scanProviders[0].provider, call: (m, p) => q.scanProviders[0].call(m, p) }] };
    assert.equal((await run(st, { quorum: twin })).out.status, "SCAN_QUORUM_UNMET");
  });
});

describe("R3 ROUNDING: costs up, proceeds down, net >= the owner's minimum (> 0)", () => {
  it("the batch's gas units are ceil(estimate x 1.2) (an estimate with a remainder)", async () => {
    const st = threeBorrowers({ gas: { base: 400_001n, perLiq: 500_000n } });
    const { out } = await run(st);
    const batch = out.options.find((o) => o.kind === "BATCH");
    const est = 400_001n + 3n * 500_000n;
    assert.equal(batch.gasUnits, (est * 12_000n + 9_999n) / 10_000n);
    assert.equal(batch.gasCostWei, batch.gasUnits * st.baseFee);
    assert.ok(out.options.filter((o) => o.kind === "SINGLE").every((o) => o.gasUnits === ((900_001n * 12_000n + 9_999n) / 10_000n)));
  });
  it("an option below settings.minNetProfitWei is not offered, even at net > 0; a minimum of 0 refuses at creation", async () => {
    const st = threeBorrowers();
    const base = await run(st);
    const b3 = base.out.options.find((o) => o.kind === "SINGLE" && o.borrowers[0] === B3).expectedNetBeforeBidWei;
    assert.ok(b3 > 0n);
    const hi = await run(st, { settings: { ...SETTINGS, minNetProfitWei: b3 + 1n } });
    assert.ok(hi.out.options.every((o) => !(o.kind === "SINGLE" && o.borrowers[0] === B3)));
    assert.ok(hi.out.options.every((o) => o.expectedNetBeforeBidWei >= b3 + 1n));
    assert.equal(hi.by(B3).bucket, "refused");
    assert.throws(() => O.createOevOpportunityEvaluator({ settings: { ...SETTINGS, minNetProfitWei: 0n } }), { code: "INVALID_INPUT" });
  });
});

describe("R4 STATUS: one builder, closed codes, digests only, no provider text", () => {
  it("no free-text field and no provider bytes anywhere in the record, whatever failed", async () => {
    const st = threeBorrowers();
    for (const nodes of [[oevNode(st), oevNode(st, { batchError: () => true })], [oevNode(st), oevNode(st, { storageAnswer: () => { throw new RpcAnswerError("SECRET-PROVIDER-TEXT", -32000, null); } })]]) {
      const { out } = await run(st, { nodes });
      assert.notEqual(out.status, "OK");
      assert.doesNotMatch(json(out), /SECRET|oops|error/i);
      assert.ok(!("error" in out));
    }
  });
  it("every option carries calldataKeccak + calldataBytes (never calldata); the report digest is the keccak of the exact forwardData", async () => {
    const st = threeBorrowers();
    const trig = trigger(2_850n * E8);
    const fwd = forwardOf(trig);
    const { out } = await run(st, { trig, fwd });
    assert.equal(out.status, "OK");
    assert.deepEqual(Object.keys(out).sort(), ["affected", "batches", "borrowers", "liveBroadcastCapable", "onchain", "options", "pin", "report", "schema", "status", "timing", "trigger"]);
    assert.deepEqual(out.report, { calldataKeccak: keccak256(Buffer.from(fwd.slice(2), "hex")).toLowerCase(), calldataBytes: (fwd.length - 2) / 2, observationCount: 3 });
    for (const o of out.options) {
      assert.match(o.calldataKeccak, /^0x[0-9a-f]{64}$/);
      assert.ok(Number.isSafeInteger(o.calldataBytes) && o.calldataBytes > 4);
      assert.deepEqual(Object.keys(o).filter((k) => /data|calldataHash/i.test(k) && !/^calldata(Keccak|Bytes)$/.test(k)), []);
    }
    assert.doesNotMatch(json(out), new RegExp(fwd.slice(10, 74)), "no slice of the raw report calldata");
  });
  it("oevStatusRecord drops unlisted fields, free text and unknown codes (-> EVAL_ERROR), and never throws", () => {
    const rec = O.oevStatusRecord({ status: "provider said: boom", error: "boom", borrowers: [{ borrower: B1, bucket: "x", status: "WHATEVER", note: "t" }], options: [{ kind: "SINGLE", debtAsset: USDC, calldataKeccak: `0x${"aa".repeat(32)}`, calldataBytes: 4, data: "0xdead" }] });
    assert.equal(rec.status, "EVAL_ERROR");
    assert.ok(!("error" in rec));
    assert.deepEqual(rec.borrowers, [{ borrower: B1, bucket: "refused", status: "EVAL_ERROR" }]);
    assert.ok(!("data" in rec.options[0]));
    const hostile = { get status() { throw new Error("x"); } };
    assert.equal(O.oevStatusRecord(hostile).status, "EVAL_ERROR");
  });
});

describe("R5 AMOUNTS: approvals and flash equal what the Pool pulls", () => {
  it("each batch liquidation step approves exactly its own repayment (flashAmount), never debtToCover", () => {
    const items = [{ borrower: B1, collateralAsset: WETH, debtToCover: 1_000n, flashAmount: 900n, feeTier: 500n }, { borrower: B2, collateralAsset: USDC, debtToCover: 700n, flashAmount: 650n }];
    const b = O.buildAaveV3BatchCall({ executor: EXEC, pool: D1.pool, router: V1.router, debtAsset: USDC, items });
    const [, , , amount, steps] = E.abiDecode(FLASH_STEPS_ARGS, `0x${b.data.slice(10)}`);
    assert.equal(amount, 1_550n);
    assert.deepEqual([steps[0][4], steps[2][4]], [900n, 650n]);
    assert.deepEqual(b.liquidationSteps, [0, 2], "the same-asset item has no swap step");
  });
  it("the batch's pull is MEASURED per item: a Pool that pulls 1 atom less in the batch -> SIM_PULL_MISMATCH, batch not offered", async () => {
    const st = threeBorrowers();
    st.batchPullDelta = { [B2]: -1n };
    const { out } = await run(st);
    assert.equal(out.batches[0].status, "SIM_PULL_MISMATCH");
    assert.ok(out.options.every((o) => o.kind === "SINGLE"));
  });
});

describe("R6 ONCE / R7 BUCKETS: nothing for live.execute; every borrower in exactly one bucket; unreadable -> DEGRADED", () => {
  it("no livePlan (enumerable or not) anywhere in the output; no runner source imports the evaluator", async () => {
    const { out } = await run(threeBorrowers());
    const walk = (x) => {
      if (!x || typeof x !== "object") return;
      assert.ok(!Object.getOwnPropertyNames(x).includes("livePlan"));
      for (const k of Object.getOwnPropertyNames(x)) walk(x[k]);
    };
    walk(out);
    for (const f of ["keeper_runner.mjs", "keeper_live_plans.mjs", "evm_live_signer.mjs"]) {
      assert.doesNotMatch(fs.readFileSync(path.join(HERE, "..", "..", f), "utf8"), /oev_opportunity_eval/, f);
    }
  });
  it("an unreadable borrower is refused BORROWER_UNREADABLE and the status is DEGRADED; buckets sum to the borrowers scanned", async () => {
    const st = threeBorrowers();
    st.users[addr(0xb9)] = ethUser(1n * WAD, 0n); // no debt: dead
    st.accountRevert = new Set([B2]);
    const { out, by } = await run(st);
    assert.equal(out.status, "DEGRADED");
    assert.deepEqual([by(B2).bucket, by(B2).status], ["refused", "BORROWER_UNREADABLE"]);
    assert.deepEqual(out.affected.buckets, { ready: 2, refused: 1, dead: 1 });
    assert.equal(out.affected.buckets.ready + out.affected.buckets.refused + out.affected.buckets.dead, out.affected.scanned);
    assert.deepEqual(new Set(out.borrowers.map((b) => b.borrower)).size, out.borrowers.length, "one record per borrower");
    // unreadable only under the override: still refused + DEGRADED
    st.accountRevertWhen = (v) => v.overridden;
    const o2 = await run(st);
    assert.deepEqual([o2.out.status, o2.by(B2).status], ["DEGRADED", "BORROWER_UNREADABLE"]);
  });
  it("a clean evaluation is OK and every borrower is ready or dead, each with its own row", async () => {
    const st = threeBorrowers();
    st.users[addr(0xb9)] = ethUser(1n * WAD, 0n);
    const { out, by } = await run(st);
    assert.equal(out.status, "OK");
    assert.deepEqual(out.affected.buckets, { ready: 3, refused: 0, dead: 1 });
    assert.equal(out.borrowers.length, 4, "#846 r2: the debt-free borrower has its own (dead) row");
    assert.deepEqual([by(addr(0xb9)).bucket, by(addr(0xb9)).status], ["dead", "NOT_LIQUIDATABLE"]);
    assert.ok(out.borrowers.every((b) => b.bucket === "ready" || b.borrower === addr(0xb9)));
  });
});

describe("R8 INPUTS: types before patterns; the evaluator never throws", () => {
  it("array / number values that would String() into a valid pattern are TRIGGER_INVALID", () => {
    for (const bad of [{ answer: ["285000000000"] }, { answer: 285_000_000_000 }, { aggregator: [ETH_AGG] }, { hintHash: [`0x${"11".repeat(32)}`] }, { blockTarget: [1, 2] }]) {
      assert.throws(() => O.validateSvrTrigger(trigger(2_850n * E8, bad)), { code: "TRIGGER_INVALID" }, json(bad));
    }
  });
  it("garbage input resolves to a status record (no throw, no rejection)", async () => {
    const ev = O.createOevOpportunityEvaluator({ settings: SETTINGS });
    for (const input of [undefined, null, {}, { trigger: trigger(1n) }, { trigger: trigger(1n), forwardData: forwardOf(trigger(1n)), quorum: { head: { number: "1" } } }]) {
      const out = await ev(input);
      assert.equal(typeof out.status, "string");
      assert.notEqual(out.status, "OK");
    }
  });
});

describe("R9 NO STAND-INS: a catalog the pin contradicts is dropped, never reused", () => {
  it("#846 r2: a reserve list the pin contradicts evicts the cached catalog, which is reloaded at THAT pin (no stale refusal)", async () => {
    const st = threeBorrowers();
    const ev = O.createOevOpportunityEvaluator({ executors: new Map([[1, EXEC]]), settings: SETTINGS });
    assert.equal((await run(st, { ev })).out.status, "OK");
    const grown = threeBorrowers();
    grown.reserves = [...grown.reserves, { asset: addr(0x6b17), id: 3n, aToken: addr(0xa3), vDebt: addr(0xd3), cfg: { lt: 7_700n, bonus: 10_500n, decimals: 18n }, virtual: 10n ** 24n }];
    const n = [oevNode(grown), oevNode(grown)];
    const first = await run(grown, { ev, nodes: n });
    assert.equal(first.out.status, "OK");
    assert.equal(first.out.options.length, 4, "3 singles + the batch, priced on the reloaded catalog");
    assert.equal((await run(grown, { ev })).out.status, "OK");
  });
});

describe("OEV: evaluated only on the exact report received", () => {
  it("no calldata -> REPORT_CALLDATA_MISSING before any read", async () => {
    const st = threeBorrowers();
    const nodes = [oevNode(st), oevNode(st)];
    const q = await quorumOf(nodes);
    const n0 = nodes[0].methods.length;
    const ev = O.createOevOpportunityEvaluator({ executors: new Map([[1, EXEC]]), settings: SETTINGS });
    for (const forwardData of [undefined, null, "", "0x", ["0x6fadcf72"], 5]) {
      const out = await ev({ trigger: trigger(2_850n * E8), forwardData, quorum: q, deployment: D1, borrowers: Object.keys(st.users) });
      assert.equal(out.status, "REPORT_CALLDATA_MISSING", json(forwardData));
    }
    assert.equal(nodes[0].methods.length, n0);
  });
  it("a report that is not the trigger's (median, timestamp, aggregator, encoding) is refused by name", async () => {
    const st = threeBorrowers();
    const trig = trigger(2_850n * E8);
    const T = BigInt(trig.observationsTimestamp);
    assert.equal((await run(st, { trig, fwd: forwardFor(2_849n * E8, T) })).out.status, "REPORT_TRIGGER_MISMATCH");
    assert.equal((await run(st, { trig, fwd: forwardFor(2_850n * E8, T + 1n) })).out.status, "REPORT_TRIGGER_MISMATCH");
    assert.equal((await run(st, { trig, fwd: forwardFor(2_850n * E8, T, { aggregator: "0xdc715c751f1cc129a6b47fedc87d9918a4580502" }) })).out.status, "REPORT_AGGREGATOR_MISMATCH");
    assert.equal((await run(st, { trig, fwd: forwardFor(2_850n * E8, T, { fwdTail: "00".repeat(32) }) })).out.status, "REPORT_ABI_INVALID");
    assert.equal((await run(st, { trig, fwd: forwardFor(2_850n * E8, T, { innerSel: "b1dc65a4" }) })).out.status, "REPORT_NOT_TRANSMIT_SECONDARY");
    assert.equal((await run(st, { trig, fwd: forwardFor(2_850n * E8, T, { observations: [2_851n * E8, 2_850n * E8, 2_849n * E8] }) })).out.status, "REPORT_OBSERVATIONS_UNSORTED");
    assert.equal((await run(st, { trig, fwd: `0x${"ab".repeat(40_000)}` })).out.status, "REPORT_OVERSIZE");
  });
  it("the override publishes the DECODED report (median of the received observations), and the pin is recorded with it", async () => {
    const st = threeBorrowers();
    const trig = trigger(2_850n * E8);
    const { out } = await run(st, { trig, fwd: forwardFor(2_850n * E8, BigInt(trig.observationsTimestamp), { observations: [1n, 2_850n * E8, 9n * 10n ** 13n] }) });
    assert.equal(out.status, "OK");
    assert.equal(out.options.length, 4);
    assert.match(out.pin.hash, /^0x[0-9a-f]{64}$/);
    assert.equal(out.report.observationCount, 3);
  });
});
