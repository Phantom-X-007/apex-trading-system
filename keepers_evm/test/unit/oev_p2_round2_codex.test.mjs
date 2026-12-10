// OEV P2 round 2 (lane-b): regression tests for Codex's REQUEST_CHANGES at 7433df49 (six blockers, two non-blocking).
// Offline mocks only (oev_eval_fixture: its own secp256k1 signer, its own v3.8 formula, the DualAggregator decoded from
// storage). Each blocker's test fails on 7433df49 and passes on the fix; the reference models below are written from the
// verified DualAggregator Solidity (Sourcify 0x7c7fdfca…), not from the module. Nothing is signed for a chain or sent.
import assert from "node:assert/strict";
import crypto from "node:crypto";
import { describe, it } from "node:test";

import * as O from "../../oev_opportunity_eval.mjs";
import { ecrecoverAddress } from "../../secp256k1_recover.mjs";
import { keeperCascadeSettings } from "../../keeper_runner.mjs";
import { RpcAnswerError, keccak256 } from "../../../evm_hidden_edges_bot/rpc_and_safety.mjs";
import {
  CONFIG_DIGEST, D1, E6, E8, EPOCH_ROUND0, ETH_AGG, EXEC, NOW_S, OBS0, ORACLES, ORACLE_KEYS, ROUND0, USDC, WAD, WETH, WSTETH, addr, forwardFor, forwardOf, hotWord,
  oevChain, oevNode, oracleAddress, oracleSign, quorumOf, signerSlotOf, signerWord, transSlot, trigger,
} from "./oev_eval_fixture.mjs";

const SETTINGS = keeperCascadeSettings({});
const [B1, B2, B3] = [addr(0xb1), addr(0xb2), addr(0xb3)];
const M32 = (1n << 32n) - 1n;
const M40 = (1n << 40n) - 1n;
const ethUser = (weth, usdc) => ({ coll: { [WETH]: weth }, debt: { [USDC]: usdc } });
const json = (x) => JSON.stringify(x, (_k, v) => (typeof v === "bigint" ? v.toString() : v));
function threeBorrowers(extra = {}) {
  const st = oevChain({ users: { [B1]: ethUser(10n * WAD, 24_000n * E6), [B2]: ethUser(8n * WAD, 19_500n * E6), [B3]: { coll: { [WSTETH]: 5n * WAD }, debt: { [USDC]: 14_000n * E6 } } }, extra });
  st.profit = { [B1]: 300n * E6, [B2]: 250n * E6, [B3]: 200n * E6 };
  return st;
}
async function run(st, { nodes = [oevNode(st), oevNode(st)], trig = trigger(2_850n * E8), fwd = forwardOf(trig), settings = SETTINGS, ev = null, quorum = null, borrowers = Object.keys(st.users), clock } = {}) {
  const q = quorum ?? await quorumOf(nodes);
  ev ??= O.createOevOpportunityEvaluator({ executors: new Map([[1, EXEC]]), settings, ...(clock ? { clock } : {}) });
  const out = await ev({ trigger: trig, forwardData: fwd, quorum: q, deployment: D1, borrowers });
  return { out, nodes, by: (b) => out.borrowers.find((x) => x.borrower === b) };
}
/** Every state override the providers were sent (eth_call / eth_estimateGas 3rd param), by the instrumented call. */
function captureOverrides(node) {
  const seen = [];
  const call = node.call;
  node.call = async (method, params = []) => {
    if ((method === "eth_call" || method === "eth_estimateGas") && params[2]) seen.push(params[2]);
    return call(method, params);
  };
  return seen;
}
const hex32 = (v) => `0x${v.toString(16).padStart(64, "0")}`;
function rng(seed) {
  let x = seed >>> 0 || 1;
  const next = () => ((x ^= x << 13), (x ^= x >>> 17), (x ^= x << 5), (x >>> 0) / 2 ** 32);
  return { next, int: (lo, hi) => lo + Math.floor(next() * (hi - lo + 1)), pick: (a) => a[Math.floor(next() * a.length)] };
}

// ---------------------------------------------------------------------------------------------------------------------
// Finding 1 — report acceptance
// ---------------------------------------------------------------------------------------------------------------------
/**
 * Reference: DualAggregator._transmit(…, isSecondary = true) over a STRUCT state (not the packed words), written from the
 * verified source: _validateReport (transmitter not modelled), _doesReportExist, the epoch-and-round rule,
 * _verifySignatures and _report. -> { revert } | { path: "COPY" | "UNLOCK" } | { path: "NEW", hot (struct), round, tx }.
 */
function refTransmitSecondary(S, r) {
  if (S.configDigest !== r.configDigest) return { revert: "ConfigDigestMismatch" };
  if (r.signers.length !== S.f + 1) return { revert: "WrongNumberOfSignatures" };
  if (r.rsCount !== r.ssCount) return { revert: "SignaturesOutOfRegistration" };
  const median = r.observations[Math.floor(r.observations.length / 2)];
  for (let round = S.latestAggregatorRoundId; round > 0; round--) { // _doesReportExist (maxSyncIterations not reached here)
    const t = S.transmissions.get(round) ?? { answer: 0n, obs: 0n, rec: 0n };
    if (t.obs < r.observationsTimestamp) break;
    if (t.obs === r.observationsTimestamp && t.answer === median) return S.latestSecondaryRoundId >= round ? { revert: "StaleReport" } : { path: "COPY" };
  }
  const ear = Number(BigInt.asUintN(40, r.epochAndRoundWord));
  if (!(ear !== S.latestEpochAndRound || !S.isLatestSecondary)) return { path: "UNLOCK" };
  if (ear <= S.latestEpochAndRound) return { revert: "StaleReport" };
  // _verifySignatures: every signature must recover an ACTIVE signer (SignatureError inside the loop); after the loop, at
  // most one signature per oracle index 0..30 (index 31 lands in the mask's zero byte; 1 << 8i is 0 in the EVM for i >= 32)
  const perIndex = new Map();
  for (const a of r.signers) {
    const sg = a === null ? undefined : S.signers.get(a);
    if (!sg?.active) return { revert: "SignatureError" };
    perIndex.set(sg.index, (perIndex.get(sg.index) ?? 0) + 1);
  }
  if ([...perIndex].some(([i, c]) => (i < 31 && c > 1) || i === 31)) return { revert: "DuplicateSigner" };
  if (r.observations.length <= S.f) return { revert: "TooFewValuesToTrustMedian" };
  if (median < S.minAnswer || median > S.maxAnswer) return { revert: "MedianIsOutOfMinMaxRange" };
  if (S.latestAggregatorRoundId + 1 > 0xffffffff) return { revert: "Panic(0x11)" };
  const round = S.latestAggregatorRoundId + 1;
  return { path: "NEW", round, hot: { ...S, latestEpochAndRound: ear, latestAggregatorRoundId: round, latestSecondaryRoundId: round, isLatestSecondary: true }, tx: { answer: median, obs: r.observationsTimestamp } };
}
const packHot = (h) => BigInt(h.f) | (BigInt(h.latestEpochAndRound) << 8n) | (BigInt(h.latestAggregatorRoundId) << 48n) | (BigInt(h.latestSecondaryRoundId) << 80n) | (h.gasWords << 112n) | ((h.isLatestSecondary ? 1n : 0n) << 240n);
const packTx = (t, rec) => BigInt.asUintN(192, t.answer) | (t.obs << 192n) | (rec << 224n);
const REVERT_CODE = {
  ConfigDigestMismatch: "REPORT_CONFIG_DIGEST_MISMATCH", WrongNumberOfSignatures: "REPORT_SIGNATURE_COUNT", SignaturesOutOfRegistration: "REPORT_SIGNATURE_COUNT",
  StaleReport: "REPORT_STALE", SignatureError: "REPORT_SIGNER_UNAUTHORIZED", DuplicateSigner: "REPORT_SIGNER_DUPLICATE", TooFewValuesToTrustMedian: "REPORT_TOO_FEW_OBSERVATIONS",
  MedianIsOutOfMinMaxRange: "ANSWER_OUT_OF_RANGE", "Panic(0x11)": "AGGREGATOR_STATE_INVALID",
};

describe("#846 r2 finding 1: only a report the pinned DualAggregator would ACCEPT is modelled", () => {
  it("ecrecoverAddress equals Node's own secp256k1 (an independent implementation) on random keys; precompile edge cases -> null", () => {
    for (let i = 0; i < 12; i++) {
      const { privateKey, publicKey } = crypto.generateKeyPairSync("ec", { namedCurve: "secp256k1" });
      const jwk = publicKey.export({ format: "jwk" });
      const want = `0x${keccak256(Buffer.concat([Buffer.from(jwk.x, "base64url"), Buffer.from(jwk.y, "base64url")])).slice(-40)}`;
      const msg = crypto.randomBytes(48);
      const sig = crypto.sign("sha256", msg, { key: privateKey, dsaEncoding: "ieee-p1363" });
      const d = BigInt(`0x${crypto.createHash("sha256").update(msg).digest("hex")}`);
      const [r, s] = [BigInt(`0x${sig.subarray(0, 32).toString("hex")}`), BigInt(`0x${sig.subarray(32).toString("hex")}`)];
      const got = [27, 28].map((v) => ecrecoverAddress(d, v, r, s));
      assert.equal(got.filter((a) => a === want).length, 1, "exactly one parity recovers the signer");
    }
    const N = BigInt(`0xfffffffffffffffffffffffffffffffe${"baaedce6af48a03bbfd25e8cd0364141"}`); // the secp256k1 group order
    for (const [v, r, s] of [[26, 1n, 1n], [29, 1n, 1n], [27, 0n, 1n], [27, 1n, 0n], [27, N, 1n], [27, 1n, N]]) assert.equal(ecrecoverAddress(5n, v, r, s), null);
    assert.equal(ecrecoverAddress(5n, 27, 5n, 7n), null, "r = 5 is not the x of a secp256k1 point");
    // round 3 (Codex partial re-check at 6404ab10): the helper is total and coerces nothing. With a signature that recovers
    // at v = 27, every v that is not exactly 27 / 28 (number or bigint) is null: never a throw, never the control address.
    // any (r, s) with r the x of a curve point recovers to SOME address: r = the generator's x, s = 1
    const rr = BigInt(`0x79be667ef9dcbbac55a06295ce870b07${"029bfcdb2dce28d959f2815b16f81798"}`);
    const ss = 1n;
    const signed = BigInt(`0x${crypto.createHash("sha256").update("oev-p2-r3-v").digest("hex")}`);
    const control = [27, 28].map((v) => ecrecoverAddress(signed, v, rr, ss));
    assert.ok(control.every((a) => /^0x[0-9a-f]{40}$/.test(a)) && control[0] !== control[1], "the control inputs recover (a different address per parity)");
    assert.deepEqual([27n, 28n].map((v) => ecrecoverAddress(signed, v, rr, ss)), control, "a bigint 27 / 28 is the same v");
    const hostile = [NaN, 27.5, 28.0000001, undefined, null, "27", "28", [27], [28], { valueOf: () => 27 }, { toString: () => "28" }, true, 0, 1, 0n, 1n, 29n, -27, Infinity, Symbol.iterator, () => 27];
    for (const v of hostile) {
      let out;
      assert.doesNotThrow(() => { out = ecrecoverAddress(signed, v, rr, ss); }, `v = ${String(typeof v === "symbol" ? "symbol" : typeof v === "object" ? JSON.stringify(v) : v)}`);
      assert.equal(out, null, `v = ${typeof v}: null, not a coerced recovery`);
    }
    for (const bad of [["5", rr, ss], [signed, "1", ss], [signed, rr, 7], [null, rr, ss], [signed, undefined, ss], [signed, rr, [ss]]]) {
      assert.equal(ecrecoverAddress(bad[0], 27, bad[1], bad[2]), null, "non-bigint digest / r / s: null");
    }
  });

  it("Codex fixture A: epoch-and-round 4659 at a pinned 4660 (a newer observation timestamp) -> REPORT_STALE, not OK; 4660 itself too", async () => {
    const st = threeBorrowers();
    assert.equal(EPOCH_ROUND0, 4660n);
    const trig = trigger(2_850n * E8);
    for (const epochAndRound of [4659n, 4660n]) {
      const { out } = await run(st, { trig, fwd: forwardOf(trig, { epochAndRound }) });
      assert.equal(out.status, "REPORT_STALE", String(epochAndRound));
      assert.deepEqual(out.options, []);
    }
    // only the low 40 bits count (_transmit's uint40 cast): high garbage over 4660 is still stale
    assert.equal((await run(st, { trig, fwd: forwardOf(trig, { epochAndRound: (1n << 40n) | 4660n }) })).out.status, "REPORT_STALE");
  });

  it("Codex fixture B: at pinned f = 1, one R/S pair -> REPORT_SIGNATURE_COUNT, not OK; f = 3 needs 4", async () => {
    const st = threeBorrowers();
    const trig = trigger(2_850n * E8);
    assert.equal((await run(st, { trig, fwd: forwardOf(trig, { signWith: ORACLE_KEYS.slice(0, 1) }) })).out.status, "REPORT_SIGNATURE_COUNT");
    assert.equal((await run(st, { trig, fwd: forwardOf(trig, { signWith: ORACLE_KEYS.slice(0, 3) }) })).out.status, "REPORT_SIGNATURE_COUNT");
    st.storage.set(13n, hotWord({ f: 3n, agg: ROUND0, sec: ROUND0 }));
    assert.equal((await run(st, { trig, fwd: forwardOf(trig) })).out.status, "REPORT_SIGNATURE_COUNT");
    // f = 3, 4 signatures, but 3 observations <= f: _report's TooFewValuesToTrustMedian
    assert.equal((await run(st, { trig, fwd: forwardOf(trig, { signWith: ORACLE_KEYS }) })).out.status, "REPORT_TOO_FEW_OBSERVATIONS");
    const five = [2_848n, 2_849n, 2_850n, 2_851n, 2_852n].map((x) => x * E8);
    assert.equal((await run(st, { trig, fwd: forwardOf(trig, { signWith: ORACLE_KEYS, observations: five }) })).out.status, "OK");
  });

  it("control 4661 with two valid signatures: OK, and the override writes _report's epoch-and-round (slot 13 holds 4661, not 4660)", async () => {
    const st = threeBorrowers();
    const nodes = [oevNode(st), oevNode(st)];
    const seen = captureOverrides(nodes[0]);
    const { out } = await run(st, { nodes });
    assert.equal(out.status, "OK");
    assert.ok(seen.length > 0);
    for (const ov of seen) {
      const hot = BigInt(ov[ETH_AGG].stateDiff[hex32(13n)]);
      assert.equal((hot >> 8n) & M40, EPOCH_ROUND0 + 1n, "latestEpochAndRound = the report's");
      assert.equal(hot, hotWord({ agg: ROUND0 + 1n, sec: ROUND0 + 1n, epochAndRound: EPOCH_ROUND0 + 1n }), "every other hot field kept");
    }
  });

  it("config digest, signer authenticity, duplicate and inactive signers, an existing round: each its own closed code", async () => {
    const st = threeBorrowers();
    const trig = trigger(2_850n * E8);
    const code = async (fwd, s = st) => (await run(s, { trig, fwd })).out.status;
    assert.equal(await code(forwardOf(trig, { configDigest: CONFIG_DIGEST + 1n })), "REPORT_CONFIG_DIGEST_MISMATCH");
    assert.equal(await code(forwardOf(trig, { signWith: [ORACLE_KEYS[0], 0x777n] })), "REPORT_SIGNER_UNAUTHORIZED", "a key not in s_signers");
    assert.equal(await code(forwardOf(trig, { signWith: [ORACLE_KEYS[0], ORACLE_KEYS[0]] })), "REPORT_SIGNER_DUPLICATE");
    const good = oracleSign(ORACLE_KEYS[0], 1n);
    assert.equal(await code(forwardOf(trig, { sigs: [good, { ...good, s: good.s ^ 1n }] })), "REPORT_SIGNER_UNAUTHORIZED", "a signature over another digest");
    assert.equal(await code(forwardOf(trig, { sigs: [oracleSign(ORACLE_KEYS[0], 1n), { r: 1n, s: 1n, v: 7 }] })), "REPORT_SIGNER_UNAUTHORIZED", "rawVs byte 7: no address");
    const inactive = threeBorrowers();
    inactive.storage.set(signerSlotOf(ORACLES[1]), signerWord({ active: false, index: 1 }));
    assert.equal(await code(forwardOf(trig), inactive), "REPORT_SIGNER_UNAUTHORIZED");
    const sameIndex = threeBorrowers();
    sameIndex.storage.set(signerSlotOf(ORACLES[1]), signerWord({ index: 0 }));
    assert.equal(await code(forwardOf(trig), sameIndex), "REPORT_SIGNER_DUPLICATE", "two active signers registered at one index");
  });

  it("property: svrReportAcceptance == the struct-level reference over random reports and pinned states; the override writes what _report writes", () => {
    const r = rng(846);
    const addrs = Array.from({ length: 8 }, (_, i) => addr(0x5100 + i));
    const tally = new Map();
    for (let n = 0; n < 2_500; n++) {
      const f = r.int(0, 4);
      const latestEpochAndRound = r.int(0, 40);
      const latestAggregatorRoundId = r.pick([0, 1, 5, 0xfffffffe, 0xffffffff]);
      const latestSecondaryRoundId = r.int(0, Math.min(latestAggregatorRoundId, 5));
      const latestObs = BigInt(r.int(90, 110));
      const signers = new Map(addrs.map((a, i) => [a, { active: r.next() < 0.85, index: r.next() < 0.1 ? r.pick([0, 1, 31, 32, 40]) : i }]));
      const S = {
        f, latestEpochAndRound, latestAggregatorRoundId, latestSecondaryRoundId, isLatestSecondary: r.next() < 0.5, gasWords: 0xabcdefn,
        configDigest: r.next() < 0.9 ? 7n : 8n, signers, minAnswer: 1n, maxAnswer: 1_000n,
        transmissions: new Map([[latestAggregatorRoundId, { answer: BigInt(r.int(1, 999)), obs: latestObs, rec: 5n }]]),
      };
      const obsCount = r.int(1, 7);
      const observations = Array.from({ length: obsCount }, () => BigInt(r.int(-300, 1_300))).sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));
      const sigCount = r.next() < 0.7 ? f + 1 : r.int(1, 6);
      const rep = {
        configDigest: r.next() < 0.9 ? 7n : 9n, epochAndRoundWord: (r.next() < 0.1 ? 1n << 41n : 0n) | BigInt(r.int(0, 45)), observationsTimestamp: BigInt(r.int(95, 115)),
        observations, rsCount: sigCount, ssCount: r.next() < 0.95 ? sigCount : sigCount + 1,
        signers: Array.from({ length: sigCount }, () => (r.next() < 0.08 ? null : r.next() < 0.1 ? addr(0x9999) : r.pick(addrs))),
      };
      const ref = refTransmitSecondary(S, rep);
      const words = { hotVars: packHot(S), configDigest: S.configDigest, latestTransmission: packTx(S.transmissions.get(latestAggregatorRoundId), 5n),
        signerWords: new Map([...signers].map(([a, s]) => [a, (s.active ? 1n : 0n) | (BigInt(s.index) << 8n)])), minAnswer: S.minAnswer, maxAnswer: S.maxAnswer };
      const got = O.svrReportAcceptance({ ...rep, epochAndRound: rep.epochAndRoundWord & M40 }, words);
      const ctx = json({ n, S: { ...S, signers: [...signers], transmissions: [...S.transmissions] }, rep, ref, got });
      tally.set(got.accepted ? "ACCEPTED" : got.code, (tally.get(got.accepted ? "ACCEPTED" : got.code) ?? 0) + 1);
      const pastChecks = !["ConfigDigestMismatch", "WrongNumberOfSignatures", "SignaturesOutOfRegistration"].includes(ref.revert);
      if (pastChecks && latestObs >= rep.observationsTimestamp) {
        // the one documented strictness: a latest round observed at or after T is never modelled
        assert.equal(got.code, "REPORT_ALREADY_ONCHAIN", ctx);
        continue;
      }
      if (ref.path === "NEW") {
        assert.equal(got.accepted, true, ctx);
        const { stateOverride, round } = O.dualAggregatorOverride({ aggregator: ETH_AGG, hotVars: words.hotVars, accepted: got, recordedTimestamp: NOW_S });
        assert.equal(round, BigInt(ref.round), ctx);
        const diff = stateOverride[ETH_AGG].stateDiff;
        assert.deepEqual(Object.keys(diff), [hex32(13n), hex32(transSlot(round))], ctx);
        assert.equal(BigInt(diff[hex32(13n)]), packHot(ref.hot), ctx);
        assert.equal(BigInt(diff[hex32(transSlot(round))]), packTx(ref.tx, NOW_S), ctx);
      } else {
        assert.equal(got.accepted, false, ctx);
        if (ref.revert) assert.equal(got.code, REVERT_CODE[ref.revert], ctx);
        else assert.ok(["REPORT_ALREADY_ONCHAIN", "REPORT_STALE"].includes(got.code), ctx); // COPY / UNLOCK: no new round
      }
    }
    // the generator reaches every outcome (not a vacuous pass)
    for (const k of ["ACCEPTED", "REPORT_CONFIG_DIGEST_MISMATCH", "REPORT_SIGNATURE_COUNT", "REPORT_ALREADY_ONCHAIN", "REPORT_STALE", "REPORT_SIGNER_UNAUTHORIZED",
      "REPORT_SIGNER_DUPLICATE", "REPORT_TOO_FEW_OBSERVATIONS", "ANSWER_OUT_OF_RANGE", "AGGREGATOR_STATE_INVALID"]) assert.ok((tally.get(k) ?? 0) >= 5, `${k}: ${json([...tally])}`);
  });

  it("decodeSvrReportFor hands the acceptance rule the transmit fields: context, uint40 epoch-and-round, signatures, the signed digest", () => {
    const trig = O.validateSvrTrigger(trigger(2_850n * E8));
    const rep = O.decodeSvrReportFor(forwardOf(trigger(2_850n * E8), { epochAndRound: (3n << 40n) | 4661n }), trig);
    assert.deepEqual([rep.configDigest, rep.epochAndRound, rep.rsCount, rep.ssCount], [CONFIG_DIGEST, 4661n, 2, 2]);
    assert.deepEqual(O.recoverReportSigners(rep), ORACLES.slice(0, 2), "the fixture's own signer, recovered by the module");
    assert.equal(oracleAddress(ORACLE_KEYS[2]), ORACLES[2]);
  });
});

// ---------------------------------------------------------------------------------------------------------------------
// Finding 2 — strict multicall outcomes across chunks (the shared classifier; model test in evm_hidden_edges_bot)
// ---------------------------------------------------------------------------------------------------------------------
describe("#846 r2 finding 2: a timeout on one chunk can no longer hide a JSON-RPC error on another", () => {
  it("Codex fixture: 3 providers, one item per chunk; the third times out on one overridden chunk and answers -32602 on the other -> refused, not OK", async () => {
    const st = threeBorrowers();
    const third = oevNode(st);
    const call = third.call;
    let overridden = 0;
    third.call = async (method, params = []) => {
      if (method === "eth_call" && params[2] && String(params[0]?.to).toLowerCase() !== EXEC) {
        const k = overridden++;
        if (k === 0) throw Object.assign(new Error("request timed out"), { name: "TimeoutError" });
        if (k === 1) {
          await new Promise((res) => setTimeout(res, 20)); // the error answer arrives AFTER the timeout rejected
          throw new RpcAnswerError("invalid params", -32602, null);
        }
      }
      return call(method, params);
    };
    const nodes = [oevNode(st), oevNode(st), third];
    const q = await quorumOf(nodes, { chunkSize: 6 }); // 4 Multicall3 views + 1 attestation + 1 item per chunk
    const { out } = await run(st, { nodes, quorum: q });
    assert.equal(out.status, "SIM_PROVIDER_DISAGREEMENT");
    assert.deepEqual(out.options, []);
    assert.ok(overridden >= 2, "both overridden chunks were issued to the third provider");
  });
});

// ---------------------------------------------------------------------------------------------------------------------
// Finding 3 — every chunk of the overridden read attests the override
// ---------------------------------------------------------------------------------------------------------------------
/** 64 fillers (USDC collateral, WETH debt, HF ~1.01: prefiltered, healthier after an ETH drop) then the target (HF 1.0375). */
function sixtyFive() {
  const users = { [B1]: ethUser(10n * WAD, 24_000n * E6) };
  for (let i = 0; i < 64; i++) users[addr(0xf000 + i)] = { coll: { [USDC]: 10_100n * E6 }, debt: { [WETH]: 2_600_000_000_000_000_000n + BigInt(i) * 10n ** 12n } };
  const st = oevChain({ users });
  st.profit = { [B1]: 300n * E6 };
  return st;
}
const readsAccountOf = (b) => (calls) => calls.some(([, , cd]) => cd.slice(0, 10) === "0xbf92857c" && cd.toLowerCase().endsWith(b.slice(2)));

describe("#846 r2 finding 3: an override honoured on one chunk and dropped on another is never used", () => {
  it("control: 65 borrowers over 2 chunks, override honoured everywhere -> OK, the target offered, 64 dead rows", async () => {
    const st = sixtyFive();
    const { out, by } = await run(st, { quorum: await quorumOf([oevNode(st), oevNode(st)], { chunkSize: 69 }) });
    assert.equal(out.status, "OK", json(out.borrowers.filter((b) => b.bucket !== "dead")));
    assert.equal(by(B1).bucket, "ready");
    assert.deepEqual(out.affected.buckets, { ready: 1, refused: 0, dead: 64 });
  });
  it("Codex fixture: both providers drop the override on the chunk holding the target's account read -> SIM_OVERRIDE_INEFFECTIVE, never OK with the target dead", async () => {
    const st = sixtyFive();
    const nodes = [oevNode(st, { ignoreOverrideChunk: readsAccountOf(B1) }), oevNode(st, { ignoreOverrideChunk: readsAccountOf(B1) })];
    const { out } = await run(st, { nodes, quorum: await quorumOf(nodes, { chunkSize: 69 }) });
    assert.equal(out.status, "SIM_OVERRIDE_INEFFECTIVE");
    assert.ok(!out.borrowers.some((b) => b.borrower === B1 && b.bucket === "dead"));
    assert.deepEqual(out.options, []);
  });
  it("one provider drops it on that chunk -> SIM_PROVIDER_DISAGREEMENT", async () => {
    const st = sixtyFive();
    const nodes = [oevNode(st), oevNode(st, { ignoreOverrideChunk: readsAccountOf(B1) })];
    const { out } = await run(st, { nodes, quorum: await quorumOf(nodes, { chunkSize: 69 }) });
    assert.equal(out.status, "SIM_PROVIDER_DISAGREEMENT");
  });
});

// ---------------------------------------------------------------------------------------------------------------------
// Finding 4 — the threshold rule: minimum > 0; offered when net >= minimum
// ---------------------------------------------------------------------------------------------------------------------
describe("#846 r2 finding 4: minimum > 0; offered when net >= minimum (inclusive, as merged in #833 / #842)", () => {
  it("boundary: net == min offered; min == net + 1 (net == min - 1) refused; min == 0 rejected at construction", async () => {
    const st = threeBorrowers();
    const net = (await run(st)).out.options.find((o) => o.kind === "SINGLE" && o.borrowers[0] === B3).expectedNetBeforeBidWei;
    const at = await run(st, { settings: { ...SETTINGS, minNetProfitWei: net } });
    assert.ok(at.out.options.some((o) => o.kind === "SINGLE" && o.borrowers[0] === B3), "net == minimum is offered");
    const above = await run(st, { settings: { ...SETTINGS, minNetProfitWei: net + 1n } });
    assert.ok(!above.out.options.some((o) => o.borrowers.includes(B3)), "net == minimum - 1 is refused");
    for (const m of [0n, -1n]) assert.throws(() => O.createOevOpportunityEvaluator({ settings: { ...SETTINGS, minNetProfitWei: m } }), { code: "INVALID_INPUT" });
  });
  it("oevOfferRefusal: the one rule, on its boundary", () => {
    const k = `0x${"aa".repeat(32)}`;
    assert.equal(O.oevOfferRefusal({ status: "SIMULATED_READY", netProfitWei: 10n, calldataKeccak: k }, 10n), null);
    assert.equal(O.oevOfferRefusal({ status: "SIMULATED_READY", netProfitWei: 9n, calldataKeccak: k }, 10n), "BELOW_MIN_NET_PROFIT");
    assert.equal(O.oevOfferRefusal({ status: "BELOW_MIN_NET_PROFIT", netProfitWei: 10n, calldataKeccak: k }, 10n), null, "the keeper's after-bid rule is not the OEV rule");
    assert.equal(O.oevOfferRefusal({ status: "SIMULATED_READY", netProfitWei: 10n, calldataKeccak: k }, 0n), "INVALID_INPUT");
  });
});

// ---------------------------------------------------------------------------------------------------------------------
// Finding 5 — the per-transaction cost cap binds batches
// ---------------------------------------------------------------------------------------------------------------------
describe("#846 r2 finding 5: a batch over the per-tx cost cap is refused with that code, never KEPT or ranked", () => {
  it("Codex fixture: cap 9,000,000 wei, singles 7,560,014, the batch 11,760,014 -> BASE_GAS_EXCEEDS_TX_COST_CAP", async () => {
    const st = threeBorrowers({ gas: { base: 400_001n, perLiq: 500_000n } }); // estimates 900,001 / 1,400,001, as Codex measured
    delete st.users[B3]; // two USDC-debt singles, one batch
    const settings = { ...SETTINGS, maxTxCostCapWei: 9_000_000n };
    const { out } = await run(st, { settings });
    const singles = out.options.filter((o) => o.kind === "SINGLE");
    assert.deepEqual(singles.map((o) => o.gasCostWei), [7_560_014n, 7_560_014n]);
    assert.equal(out.options.filter((o) => o.kind === "BATCH").length, 0);
    assert.deepEqual(out.batches.map((b) => b.status), ["BASE_GAS_EXCEEDS_TX_COST_CAP"]);
    assert.equal(out.batches[0].expectedNetBeforeBidWei > singles[0].expectedNetBeforeBidWei, true, "it would have beaten its best single");
    // control: without the cap the same batch is KEPT and ranked first
    const free = await run(st);
    assert.deepEqual(free.out.batches.map((b) => b.status), ["KEPT"]);
    assert.equal(free.out.options[0].kind, "BATCH");
  });
  it("OEV_COST_CAP_CODES are refused by the one rule whatever the net", () => {
    for (const c of O.OEV_COST_CAP_CODES) assert.equal(O.oevOfferRefusal({ status: c, netProfitWei: 10n ** 30n, calldataKeccak: `0x${"aa".repeat(32)}` }, 1n), c);
  });
});

// ---------------------------------------------------------------------------------------------------------------------
// Finding 6 — a pinned read that contradicts the cached catalog reloads it at that pin
// ---------------------------------------------------------------------------------------------------------------------
describe("#846 r2 finding 6: a borrower in an eMode category the cached catalog lacks reloads the catalog at that pin", () => {
  it("Codex fixture: cache warmed without category 9; category 9 configured and selected by a liquidatable borrower -> ready, not EMODE_UNKNOWN (twice)", async () => {
    const ev = O.createOevOpportunityEvaluator({ executors: new Map([[1, EXEC]]), settings: SETTINGS });
    assert.equal((await run(threeBorrowers(), { ev })).out.status, "OK");
    const withNine = () => {
      const st = threeBorrowers({ eModes: { 9: { lt: 8_300n, bonus: 10_600n, bitmap: 1n } } }); // WETH (id 0) in category 9
      st.users[B1] = { ...ethUser(10n * WAD, 24_000n * E6), eMode: 9n };
      return st;
    };
    for (let round = 0; round < 2; round++) {
      const { out, by } = await run(withNine(), { ev });
      assert.equal(out.status, "OK", `evaluation ${round}`);
      assert.equal(by(B1).bucket, "ready", `evaluation ${round}: ${by(B1).status}`);
    }
    const fresh = await run(withNine());
    assert.equal(fresh.by(B1).bucket, "ready", "the same as a fresh evaluator");
  });
});

// ---------------------------------------------------------------------------------------------------------------------
// Non-blocking: rows and counts; the injected clock
// ---------------------------------------------------------------------------------------------------------------------
describe("#846 r2 non-blocking: every borrower has its own row; counts come from the rows; a throwing clock is a status", () => {
  it("property: rows == borrowers, buckets sum to the rows, affected.unreadable == BORROWER_UNREADABLE rows (random books)", async () => {
    const r = rng(0x846);
    for (let n = 0; n < 12; n++) {
      const users = {};
      const revertPre = new Set();
      const revertPost = new Set();
      const m = r.int(1, 7);
      for (let i = 0; i < m; i++) {
        const b = addr(0xc000 + i);
        const kind = r.pick(["liq", "liq", "healthy", "nodebt", "safe"]);
        users[b] = kind === "liq" ? ethUser(10n * WAD, BigInt(r.int(23_500, 24_500)) * E6) : kind === "healthy" ? ethUser(10n * WAD, 10_000n * E6)
          : kind === "nodebt" ? ethUser(1n * WAD, 0n) : { coll: { [USDC]: 10_100n * E6 }, debt: { [WETH]: 26n * 10n ** 17n } };
        const flag = r.next();
        if (flag < 0.15) revertPre.add(b);
        else if (flag < 0.3) revertPost.add(b);
      }
      const { out } = await runWithRevertRule(users, revertPre, revertPost);
      const ctx = json({ n, out: { status: out.status, affected: out.affected, borrowers: out.borrowers } });
      assert.equal(out.borrowers.length, m, ctx);
      assert.deepEqual(new Set(out.borrowers.map((b) => b.borrower)), new Set(Object.keys(users)), ctx);
      const b = out.affected.buckets;
      assert.equal(b.ready + b.refused + b.dead, m, ctx);
      assert.equal(out.affected.unreadable, out.borrowers.filter((x) => x.status === "BORROWER_UNREADABLE").length, ctx);
      for (const k of ["ready", "refused", "dead"]) assert.equal(b[k], out.borrowers.filter((x) => x.bucket === k).length, ctx);
      for (const x of revertPre) assert.equal(out.borrowers.find((y) => y.borrower === x).status, "BORROWER_UNREADABLE", ctx);
      assert.equal(out.status, out.borrowers.some((x) => O.OEV_UNREADABLE_CODES.has(x.status)) ? "DEGRADED" : "OK", ctx);
    }
  });
  it("Codex control: a reverted post-override row is counted in affected.unreadable", async () => {
    const st = threeBorrowers({ accountRevert: new Set([B2]), accountRevertWhen: (v) => v.overridden });
    const { out, by } = await run(st);
    assert.deepEqual([out.status, by(B2).status, out.affected.unreadable], ["DEGRADED", "BORROWER_UNREADABLE", 1]);
  });
  it("an injected clock that throws resolves to a closed status (no rejection); the timing is lost, nothing else", async () => {
    const st = threeBorrowers();
    const { out } = await run(st, { clock: () => { throw new Error("clock broke"); } });
    assert.equal(out.status, "OK");
    assert.deepEqual(out.timing, {});
    assert.equal(out.options.length, 4);
  });
});

/** A book whose getUserAccountData reverts for `pre` borrowers in both states and for `post` ones under the override only. */
async function runWithRevertRule(users, pre, post) {
  const st = oevChain({ users });
  st.profit = Object.fromEntries(Object.keys(users).map((b) => [b, 300n * E6]));
  st.accountRevert = new Set([...pre, ...post]);
  st.accountRevertWhenBorrower = (v, b) => pre.has(b) || v.overridden;
  return run(st, { borrowers: Object.keys(users) });
}
