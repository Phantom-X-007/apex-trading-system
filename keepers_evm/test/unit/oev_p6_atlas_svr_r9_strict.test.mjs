// OEV P6 round 9 (Codex REQUEST_CHANGES at ac81438a): "passes the shared validator" now means FULLY DECODED.
//   1. hints.rawReport / hints.forwardData are decoded by the Ethereum SVR listener's own decoder (moved, unchanged, to
//      keepers_evm/svr_report_abi.mjs; strict mode adds OCR2Aggregator's exact-length / offset / range rules) and must agree.
//   2. An ack is only a well-formed JSON-RPC 2.0 response with exactly one of result / error, id === SUBSCRIBE_ID and a UUID
//      result; anything else is refused by name and never takes the connection's one ack.
// The first two tests are Codex's round 8 blockers (both fail on ac81438a). Run:
//   node --test keepers_evm/test/unit/oev_p6_atlas_svr_r9_strict.test.mjs
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { ATLAS_PINS, REFUSAL, SUBSCRIBE_FRAME, classifyFrame, createAtlasSvrClient, createFrameClassifier, parseAtlasFrame } from "../../atlas_svr_client.mjs";
import { decodeForwardCall, decodeMedianReport, decodeTransmitSecondary } from "../../svr_report_abi.mjs";
import { ACK, BASE, FIX_NOW, FOREIGN, SUB, fakeWs, uuid, withReportTs } from "./atlas_svr_sweep_cases.mjs";
import { RESPONSES, SHAPES, encodeForward, splitForward } from "./atlas_svr_r9_shapes.mjs";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const CAPTURE = fs.readFileSync(path.join(HERE, "..", "fixtures", "atlas_svr_capture_2026-12-09.jsonl"), "utf8").trim().split("\n").map((l) => JSON.parse(l));
const NOTES = CAPTURE.map((c) => c.raw).filter((raw) => JSON.parse(raw).method === "solver_subscription");
const sec = (ms) => Math.floor(ms / 1_000);
const hintsOf = (raw) => JSON.parse(raw).params.result.partial_user_operation.hints;
const ack = (id) => JSON.stringify({ jsonrpc: "2.0", id: 1, result: id });
/** A captured frame with a new id and a report time, then `fn(hints)` applied. */
function frame(raw, id, reportSec, fn = null) {
  const m = JSON.parse(withReportTs(raw, reportSec));
  m.params.result.auction_id = id; m.params.subscription = SUB;
  if (fn) fn(m.params.result.partial_user_operation.hints);
  return JSON.stringify(m);
}

test("Codex R8 #1: other-chain (and pinned) frames carrying ONLY the 32-byte timestamp word are REPORT_ABI_INVALID and cannot keep a socket current (retired at 125 s, not open at 180 s)", () => {
  for (const [label, src] of [["other chain (BNB)", FOREIGN[0].raw], ["pinned Base", BASE[0].raw]]) {
    const W = fakeWs(); let t = FIX_NOW;
    const c = createAtlasSvrClient({ WebSocketImpl: W, now: () => t, monotonicNow: () => t, reconnectDelayMs: 60_000, maxReconnectDelayMs: 60_000 });
    W.all[0].open(); W.all[0].msg(ACK.raw);
    let stall = null; let sent = 0;
    for (let s = 5_000; s <= 180_000 && stall === null; s += 5_000) {
      t = FIX_NOW + s;
      // Codex's probe: a fresh report time and a new auction id each time, but the report is word 0 alone (32 bytes).
      W.all[0].msg(frame(src, uuid(0x900 + s / 5_000), sec(t) - 12, (h) => { h.rawReport = h.rawReport.slice(0, 66); }));
      sent++;
      if (c.checkStale().code === REFUSAL.STREAM_STALE) stall = s;
    }
    assert.equal(stall, 125_000, `${label}: retired within staleAfterMs + one check`);
    assert.equal(W.all[0].closed, true, label);
    const st = c.stats();
    assert.equal(st.refusals.REPORT_ABI_INVALID, sent, `${label}: every frame refused by the report decoder`);
    assert.equal(st.refusals.CHAIN_NOT_PINNED, undefined, `${label}: never judged as a (live) unpinned auction`);
    assert.deepEqual([st.auctions, st.seen, st.otherHeld], [0, 0, 0], `${label}: no row, no held key`);
    c.close();
  }
  // Control: the captured 672-byte (16 observations) and 480-byte (10 observations) reports still decode and are live.
  const lens = NOTES.map((raw) => (hintsOf(raw).rawReport.length - 2) / 2);
  assert.ok(lens.includes(672) && lens.includes(480), `capture lengths ${lens}`);
  const st = createFrameClassifier({ wallHigh: FIX_NOW });
  st.subscriptionId = SUB;
  for (const raw of NOTES) assert.equal(classifyFrame(st, frame(raw, uuid(0x700 + NOTES.indexOf(raw)), sec(FIX_NOW) - 12), FIX_NOW).liveness, true);
});

test("Codex R8 #2: a response with BOTH a UUID result and a string error is refused (MALFORMED_ENVELOPE), is not liveness, and the later valid ack still subscribes", () => {
  const W = fakeWs(); let t = FIX_NOW; const rows = []; const refused = [];
  const c = createAtlasSvrClient({ WebSocketImpl: W, now: () => t, monotonicNow: () => t, onAuction: (a) => rows.push(a.auctionId), onRefusal: (r) => refused.push(r.code) });
  const sock = W.all[0]; sock.open();
  assert.deepEqual(sock.sent, [SUBSCRIBE_FRAME]);
  t += 30_000;
  sock.msg(JSON.stringify({ jsonrpc: "2.0", id: 1, result: SUB, error: "boom" }));
  assert.deepEqual(refused, [REFUSAL.MALFORMED_ENVELOPE]);
  assert.equal(c.stats().subscribed, false, "the malformed response did not take the ack");
  assert.equal(c.stats().sinceAliveMs, 30_000, "and did not move the stall timer");
  sock.msg(frame(BASE[0].raw, uuid(0x500), sec(t) - 12));
  assert.equal(refused.at(-1), REFUSAL.NOT_SUBSCRIBED, "no subscription yet: an auction is refused");
  t += 5_000;
  sock.msg(ACK.raw); // the real ack (the capture's)
  assert.equal(c.stats().subscribed, true, "the later valid ack counts");
  assert.equal(c.stats().sinceAliveMs, 0, "and is liveness");
  sock.msg(frame(BASE[0].raw, uuid(0x501), sec(t) - 12));
  assert.deepEqual(rows, [uuid(0x501)]);
  sock.msg(ACK.raw);
  assert.equal(refused.at(-1), REFUSAL.UNKNOWN_RESPONSE, "a repeated ack is refused by name");
  c.close();
});

test("every malformed JSON-RPC response is refused by name, is never liveness and never consumes the ack allowance", () => {
  for (const resp of RESPONSES) {
    const st = createFrameClassifier({ wallHigh: FIX_NOW });
    for (let i = 0; i < 3; i++) { // duplicates of the same malformed response change nothing either
      const d = classifyFrame(st, resp.text(SUB), FIX_NOW);
      assert.equal(d.liveness, false, resp.name);
      assert.equal(d.refusal?.code, resp.code, resp.name);
      assert.equal(st.subscriptionId, null, resp.name);
    }
    const d = classifyFrame(st, ACK.raw, FIX_NOW);
    assert.deepEqual([d.liveness, d.subscribed, st.subscriptionId], [true, true, SUB], `${resp.name}: the next valid ack subscribes`);
    assert.equal(classifyFrame(st, resp.text(SUB), FIX_NOW).refusal?.code, resp.code, `${resp.name} after the ack`);
    assert.equal(st.subscriptionId, SUB, `${resp.name}: cannot replace the subscription`);
  }
});

test("the test-side encoder re-encodes every captured forwardData byte for byte, and the shared strict decoder accepts every capture", () => {
  for (const raw of NOTES) {
    const h = hintsOf(raw);
    const p = splitForward(h.forwardData);
    assert.equal(encodeForward(p), h.forwardData.toLowerCase(), "canonical encoding");
    assert.equal(p.report, h.rawReport.slice(2).toLowerCase(), "forwardData carries hints.rawReport");
    assert.equal(`0x${p.agg}`, h.aggregator.toLowerCase());
    const rep = Buffer.from(h.rawReport.slice(2), "hex");
    const d = decodeMedianReport(rep, { strict: true });
    assert.equal(d.observations[d.observations.length >> 1], BigInt(h.medianPrice), "medianPrice = observations[n / 2]");
    const f = decodeForwardCall(Buffer.from(h.forwardData.slice(2), "hex"), { strict: true });
    assert.ok(decodeTransmitSecondary(f.inner, { strict: true }).report.equals(rep));
    assert.equal(parseAtlasFrame(raw, { subscriptionId: SUB }).code ?? "ok", ATLAS_PINS[Number(BigInt(JSON.parse(raw).params.result.partial_user_operation.chainId))] ? "ok" : REFUSAL.CHAIN_NOT_PINNED);
  }
});

test("every report / forwardData shape is refused with its named code on every chain (pinned and other), is never a row and never liveness", () => {
  let n = 0;
  for (const raw of NOTES) {
    for (const [k, shape] of SHAPES.entries()) {
      for (let seed = 1; seed <= 4; seed++) {
        const st = createFrameClassifier({ wallHigh: FIX_NOW });
        st.subscriptionId = SUB;
        const text = frame(raw, uuid(0x300 + k), sec(FIX_NOW) - 12, (h) => shape.apply(h, seed * 7_919 + k));
        const d = classifyFrame(st, text, FIX_NOW);
        assert.deepEqual([d.liveness, d.row ?? null, d.refusal?.code], [false, null, shape.code], `${shape.name} (seed ${seed})`);
        assert.equal(st.pools.size, 0, `${shape.name}: nothing held`);
        n++;
      }
    }
  }
  assert.ok(n >= NOTES.length * SHAPES.length * 4);
});

test("lenient vs strict: the listener's (lenient, unchanged) decoder still accepts trailing report bytes; the Atlas client's strict mode refuses them", () => {
  const rep = Buffer.from(hintsOf(BASE[0].raw).rawReport.slice(2), "hex");
  const longer = Buffer.concat([rep, Buffer.alloc(32)]);
  assert.equal(decodeMedianReport(longer).unsorted, false, "lenient: as svr_mevshare_listener.mjs always decoded it");
  assert.throws(() => decodeMedianReport(longer, { strict: true }), /report length 512 != 480/);
  assert.throws(() => decodeMedianReport(rep.subarray(0, 32), { strict: true }), /word out of bounds/);
});

test("one decoder: the listener and the Atlas client both import svr_report_abi.mjs and neither defines its own ABI reads", () => {
  for (const f of ["svr_mevshare_listener.mjs", "atlas_svr_client.mjs"]) {
    const src = fs.readFileSync(path.join(HERE, "..", "..", f), "utf8");
    assert.match(src, /from "\.\/svr_report_abi\.mjs"/, f);
    assert.doesNotMatch(src, /const (u256|dyn|int192) =|class AbiError/, `${f} carries no copy of the decoder`);
  }
});
