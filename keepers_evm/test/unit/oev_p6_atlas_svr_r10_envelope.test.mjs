// OEV P6 round 10 (Codex REQUEST_CHANGES at cece992f): the JSON-RPC 2.0 envelope is classified ONCE, before any other
// parsing, by the pure classifyEnvelope(obj) -> {kind: "response" | "notification" | "invalid", refusal?}.
//   notification: jsonrpc "2.0", a string method, NO id / result / error (JSON-RPC 2.0 section 4.1).
//   response:     jsonrpc "2.0", an id, exactly one of result / error, NO method / params (section 5).
//   invalid:      a server request (method AND id: SERVER_REQUEST), a mixed envelope (method with result / error, or a
//                 response with params: MIXED_ENVELOPE), a batch, a non-object, a bad jsonrpc or an unknown top-level member
//                 (MALFORMED_ENVELOPE), neither method nor id (UNKNOWN_TYPE). Never a row, never liveness, never held for
//                 de-dup, so the next valid notification for that auction is still its first sighting.
// The first test is Codex's round 9 blocker (fails on cece992f: both envelopes were a row and liveness, and the following
// valid notification was DUPLICATE_AUCTION). Run:
//   node --test keepers_evm/test/unit/oev_p6_atlas_svr_r10_envelope.test.mjs
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import * as client from "../../atlas_svr_client.mjs";
import { ATLAS_PINS, REFUSAL, classifyFrame, createAtlasSvrClient, createFrameClassifier, parseAtlasFrame, queryAtlasResult, startAtlasShadow } from "../../atlas_svr_client.mjs";
import { ACK, BASE, FIX_NOW, FOREIGN, SUB, fakeWs, uuid, withReportTs } from "./atlas_svr_sweep_cases.mjs";
import { ENV_DIMS, allEnvs, envSpec, envText } from "./atlas_svr_r10_envelopes.mjs";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const CAPTURE = fs.readFileSync(path.join(HERE, "..", "fixtures", "atlas_svr_capture_2026-12-09.jsonl"), "utf8").trim().split("\n").map((l) => JSON.parse(l));
const sec = (ms) => Math.floor(ms / 1_000);
/** A captured notification with a fresh report time, the given auction id and our subscription. */
function note(raw, id, reportSec = sec(FIX_NOW) - 12) {
  const m = JSON.parse(withReportTs(raw, reportSec));
  m.params.result.auction_id = id; m.params.subscription = SUB;
  return m;
}

test("Codex R9 blocker: a server REQUEST (method + id) and a MIXED envelope (method + id + result + error) are refused by name, are no row and no liveness, and the next valid notification of the same auction is accepted", () => {
  const cases = [
    ["server request (method + id)", (n) => ({ ...n, id: 7 }), REFUSAL.SERVER_REQUEST],
    ["server request (method + id null)", (n) => ({ ...n, id: null }), REFUSAL.SERVER_REQUEST],
    ["mixed (method + id + result + error)", (n) => ({ ...n, id: 1, result: n.params.result, error: { code: -1, message: "x" } }), REFUSAL.MIXED_ENVELOPE],
    ["mixed (method + result)", (n) => ({ ...n, result: n.params.result }), REFUSAL.MIXED_ENVELOPE],
    ["mixed (method + error)", (n) => ({ ...n, error: { code: -1, message: "x" } }), REFUSAL.MIXED_ENVELOPE],
  ];
  for (const [src, label0] of [[BASE[0].raw, "pinned Base"], [FOREIGN[0].raw, "other chain"]]) {
    for (const [name, mutate, code] of cases) {
      const label = `${label0}: ${name}`;
      const W = fakeWs(); let t = FIX_NOW; const rows = []; const refused = [];
      const c = createAtlasSvrClient({ WebSocketImpl: W, now: () => t, monotonicNow: () => t, onAuction: (a) => rows.push(a.auctionId), onRefusal: (r) => refused.push(r.code) });
      const sock = W.all[0]; sock.open(); sock.msg(ACK.raw);
      t += 30_000;
      const n = note(src, uuid(0xa10));
      sock.msg(JSON.stringify(mutate(n)));
      assert.deepEqual(refused, [code], label);
      assert.deepEqual(rows, [], `${label}: never a row`);
      assert.equal(c.stats().sinceAliveMs, 30_000, `${label}: never liveness`);
      assert.deepEqual([c.stats().seen, c.stats().otherHeld], [0, 0], `${label}: never held for de-dup`);
      t += 1_000;
      sock.msg(JSON.stringify(n)); // the plain notification of the SAME auction
      assert.equal(c.stats().sinceAliveMs, 0, `${label}: the valid notification is liveness`);
      if (src === BASE[0].raw) assert.deepEqual(rows, [uuid(0xa10)], `${label}: and its row`);
      else assert.deepEqual([refused.at(-1), c.stats().otherHeld], [REFUSAL.CHAIN_NOT_PINNED, 1], `${label}: first sighting (held, not written)`);
      assert.ok(!refused.includes(REFUSAL.DUPLICATE_AUCTION), label);
      c.close();
    }
  }
});

test("classifyEnvelope is pure, total and matches the JSON-RPC 2.0 spec model on the FULL cartesian product of envelope members", () => {
  const { classifyEnvelope } = client;
  assert.equal(typeof classifyEnvelope, "function");
  const n = note(BASE[0].raw, uuid(0xb00));
  let count = 0; const byKind = {};
  for (const e of allEnvs()) {
    const obj = JSON.parse(envText(n, e, SUB));
    const before = JSON.stringify(obj);
    const got = classifyEnvelope(obj);
    assert.equal(JSON.stringify(obj), before, "pure: the input is not changed");
    assert.ok(Object.isFrozen(got));
    const want = envSpec(e, SUB);
    const tag = JSON.stringify(e, (_k, v) => (typeof v === "symbol" ? "ABSENT" : v));
    if (got.kind === "invalid") {
      assert.equal(got.refusal.ok, false, tag);
      assert.equal(typeof got.refusal.code, "string", tag);
      assert.equal(Object.keys(got).sort().join(), "kind,refusal", tag);
    } else {
      assert.ok(got.kind === "notification" || got.kind === "response", tag);
      assert.equal(got.refusal, undefined, tag);
    }
    // The spec model's notification / ack / refusal classes, as the envelope stage sees them.
    if (want.cls === "notification") assert.equal(got.kind, "notification", tag);
    if (want.cls === "ack") assert.equal(got.kind, "response", tag);
    if (want.code === REFUSAL.SERVER_REQUEST || want.code === REFUSAL.MIXED_ENVELOPE || want.code === REFUSAL.UNKNOWN_TYPE) {
      assert.deepEqual([got.kind, got.refusal.code], ["invalid", want.code], tag);
    }
    // The spec rules, stated directly: a notification has no id / result / error; a response has an id, exactly one of
    // result / error and no method / params; neither is ever a batch or carries an unknown member.
    if (got.kind === "notification") {
      assert.ok(!Array.isArray(obj) && obj.jsonrpc === "2.0" && typeof obj.method === "string", tag);
      for (const k of ["id", "result", "error"]) assert.ok(!Object.hasOwn(obj, k), `${tag}: notification with ${k}`);
    }
    if (got.kind === "response") {
      assert.ok(!Array.isArray(obj) && obj.jsonrpc === "2.0" && Object.hasOwn(obj, "id"), tag);
      assert.ok(Object.hasOwn(obj, "result") !== Object.hasOwn(obj, "error"), tag);
      for (const k of ["method", "params"]) assert.ok(!Object.hasOwn(obj, k), `${tag}: response with ${k}`);
    }
    if (got.kind !== "invalid") assert.ok(Object.keys(obj).every((k) => ["jsonrpc", "id", "method", "params", "result", "error"].includes(k)), tag);
    byKind[got.kind] = (byKind[got.kind] ?? 0) + 1;
    count++;
  }
  assert.equal(count, Object.values(ENV_DIMS).reduce((a, vs) => a * vs.length, 1));
  assert.ok(byKind.notification > 0 && byKind.response > 0 && byKind.invalid > 0, JSON.stringify(byKind));
  for (const v of [null, 5, "x", true, [], [{}], undefined]) assert.equal(classifyEnvelope(v).kind, "invalid", String(v));
});

test("I1 / I2 on the FULL cartesian product: only the plain notification (or the plain ack) is liveness; every other envelope is a named refusal that holds nothing, and the following valid notification is still the first sighting", () => {
  let n = 0; const codes = {};
  for (const [src, pinned] of [[BASE[0].raw, true], [FOREIGN[0].raw, false]]) {
    let i = 0;
    for (const e of allEnvs()) {
      const id = uuid(0xc000 + i++);
      const plain = note(src, id);
      const want = envSpec(e, SUB);
      for (const subscribed of [true, false]) {
        const st = createFrameClassifier({ wallHigh: FIX_NOW });
        if (subscribed) st.subscriptionId = SUB;
        const tag = `${pinned ? "pinned" : "other"} subscribed=${subscribed} ${JSON.stringify(e, (_k, v) => (typeof v === "symbol" ? "ABSENT" : v))}`;
        const d = classifyFrame(st, envText(plain, e, SUB), FIX_NOW);
        if (want.cls === "refused") {
          assert.deepEqual([d.liveness, d.row ?? null, d.refusal?.code], [false, null, want.code], tag);
          assert.equal(st.pools.size, 0, `${tag}: nothing held`);
          assert.equal(st.subscriptionId, subscribed ? SUB : null, `${tag}: subscription untouched`);
          codes[want.code] = (codes[want.code] ?? 0) + 1;
        } else if (want.cls === "ack") {
          assert.equal(d.liveness, !subscribed, tag); // the first ack of a connection only
          assert.equal(st.pools.size, 0, tag);
        } else { // the plain notification itself
          assert.equal(d.liveness, subscribed, tag);
          if (subscribed) assert.equal(pinned ? d.row?.auctionId : d.refusal?.code, pinned ? id : REFUSAL.CHAIN_NOT_PINNED, tag);
        }
        if (!subscribed && want.cls !== "ack") continue;
        // The next valid notification of the SAME auction.
        const d2 = classifyFrame(st, JSON.stringify(plain), FIX_NOW + 1_000);
        if (want.cls === "notification") {
          assert.deepEqual([d2.liveness, d2.refusal?.code], [false, REFUSAL.DUPLICATE_AUCTION].map((x, k) => (k === 1 && !pinned ? REFUSAL.CHAIN_NOT_PINNED : x)), tag);
        } else {
          assert.equal(d2.liveness, true, `${tag}: the next valid notification is the first sighting`);
          if (pinned) assert.equal(d2.row?.auctionId, id, tag);
        }
        n++;
      }
    }
  }
  for (const k of ["SERVER_REQUEST", "MIXED_ENVELOPE", "MALFORMED_ENVELOPE", "UNKNOWN_METHOD", "UNKNOWN_RESPONSE", "RPC_ERROR", "UNKNOWN_TYPE"]) {
    assert.ok((codes[k] ?? 0) > 0, `${k} reached ${codes[k] ?? 0} times`);
  }
  assert.ok(n > 10_000, `${n} follow-up checks`);
});

test("every live capture frame (2026-12-09) is a PLAIN envelope: one ack response {jsonrpc, result, id} and notifications {jsonrpc, method, params {subscription, result}}", () => {
  const { classifyEnvelope } = client;
  let notes = 0; let acks = 0;
  for (const c of CAPTURE) {
    const m = JSON.parse(c.raw);
    const k = classifyEnvelope(m).kind;
    if (Object.hasOwn(m, "method")) {
      assert.equal(k, "notification");
      assert.deepEqual(Object.keys(m).sort(), ["jsonrpc", "method", "params"]);
      assert.deepEqual(Object.keys(m.params).sort(), ["result", "subscription"]);
      assert.equal(m.method, client.AUCTION_METHOD);
      notes++;
    } else {
      assert.equal(k, "response");
      assert.deepEqual(Object.keys(m).sort(), ["id", "jsonrpc", "result"]);
      acks++;
    }
  }
  assert.deepEqual([acks, notes], [1, CAPTURE.length - 1]);
  // A notification whose params carry an extra member is refused (the live feed sends none).
  const m = note(BASE[0].raw, uuid(0xd00)); m.params.extra = 1;
  assert.equal(parseAtlasFrame(JSON.stringify(m), { subscriptionId: SUB }).code, REFUSAL.MALFORMED_ENVELOPE);
  assert.ok(ATLAS_PINS[8453]);
});

test("R10 follow-ups: a detached ArrayBuffer is a named refusal (no throw); a result response with another envelope id is RESULT_MISMATCH; a failed second startup clock read leaves no `starting: true` status", async () => {
  // 1. parseAtlasFrame on a detached ArrayBuffer (cece992f: threw TypeError).
  const ab = new ArrayBuffer(8); structuredClone(ab, { transfer: [ab] });
  assert.equal(ab.byteLength, 0, "detached");
  assert.equal(parseAtlasFrame(ab, {}).code, REFUSAL.MALFORMED_ENVELOPE);
  // 4. queryAtlasResult: the payload names our auction and solver but the JSON-RPC id is not our request's (cece992f: included).
  const Q = { auctionId: "89599d40-decb-4f1c-97bb-c3e101d790af", userOperationHash: `0x${"ab".repeat(32)}`,
    solverOperationFrom: "0x5003676390dfe662Af408Eb0bf13e182aDcaCE0a", signature: `0x${"cd".repeat(65)}` };
  const body = (id) => ({ jsonrpc: "2.0", id, result: { auctionId: Q.auctionId, solverOperationFrom: Q.solverOperationFrom, result: "included" } });
  for (const id of ["11111111-2222-4333-8444-555555555555", 1, null, undefined]) {
    const r = await queryAtlasResult(Q, { fetchImpl: async () => ({ json: async () => body(id) }) });
    assert.equal(r.code, REFUSAL.RESULT_MISMATCH, String(id));
  }
  assert.equal((await queryAtlasResult(Q, { fetchImpl: async () => ({ json: async () => body(Q.auctionId) }) })).included, true);
  // 2. startAtlasShadow validates the clocks, writes `starting: true`, then the client reads them again: a failure there.
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "atlas-r10-"));
  try {
    let reads = 0;
    const W = fakeWs();
    assert.throws(() => startAtlasShadow({ env: { KEEPER_ATLAS_SHADOW: "1" }, stateDir: dir, WebSocketImpl: W,
      now: () => { if (++reads > 1) throw new Error("clock gone"); return FIX_NOW; } }), /now\(\) must synchronously return/);
    assert.equal(W.all.length, 0, "no socket");
    const status = JSON.parse(fs.readFileSync(path.join(dir, "atlas_svr_shadow_status.json"), "utf8"));
    assert.equal(status.starting, false, "the status no longer claims a start in progress");
    assert.match(status.startError, /now\(\)/);
    assert.equal(status.bidCapable, false);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
