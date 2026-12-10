// OEV P6: Chainlink SVR Atlas shadow client (keepers_evm/atlas_svr_client.mjs). Offline: golden frames come from the
// read-only capture of 2026-12-09 (test/fixtures/atlas_svr_capture_2026-12-09.jsonl); the client runs on a fake socket.
// Run: node --test keepers_evm/test/unit/oev_p6_atlas_svr_client.test.mjs
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import {
  ATLAS_PINS, ATLAS_RESULT_QUERY_URL, REFUSAL, SUBSCRIBE_FRAME, buildResultQuery, createAtlasSvrClient, parseAtlasFrame,
  parseAuctionResult, parseResultResponse, queryAtlasResult, startAtlasShadow,
} from "../../atlas_svr_client.mjs";
import { FIX_NOW, withReportTs } from "./atlas_svr_sweep_cases.mjs";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const MODULE_PATH = path.join(HERE, "..", "..", "atlas_svr_client.mjs");
const CAPTURE = fs.readFileSync(path.join(HERE, "..", "fixtures", "atlas_svr_capture_2026-12-09.jsonl"), "utf8")
  .trim().split("\n").map((l) => JSON.parse(l));
const ACK = CAPTURE.find((c) => JSON.parse(c.raw).id === 1);
const SUB = JSON.parse(ACK.raw).result;
const NOTES = CAPTURE.filter((c) => JSON.parse(c.raw).method === "solver_subscription");
const chainOf = (c) => Number(BigInt(JSON.parse(c.raw).params.result.partial_user_operation.chainId));
const BASE = NOTES.filter((c) => chainOf(c) === 8453);
const ARB = NOTES.filter((c) => chainOf(c) === 42161);
const FOREIGN = NOTES.filter((c) => !ATLAS_PINS[chainOf(c)]);

/** A captured notification as an object, edited by `fn(result, uop)`. */
function edit(note, fn) {
  const m = JSON.parse(note.raw);
  fn(m.params.result, m.params.result.partial_user_operation, m);
  return JSON.stringify(m);
}
const parse = (raw, ctx = {}) => parseAtlasFrame(raw, { subscriptionId: SUB, ...ctx });

test("fixture covers both pinned chains, a foreign chain and the subscribe ack", () => {
  assert.ok(ACK, "subscribe ack captured");
  assert.ok(BASE.length >= 1 && ARB.length >= 1 && FOREIGN.length >= 1, `base ${BASE.length} arb ${ARB.length} foreign ${FOREIGN.length}`);
});

test("golden: every captured Base / Arbitrum auction parses to a typed object; foreign chains are refused", () => {
  assert.deepEqual(parse(ACK.raw, { subscriptionId: null }), { ok: true, kind: "subscribed", subscriptionId: SUB });
  for (const n of [...BASE, ...ARB]) {
    const r = parse(n.raw);
    assert.equal(r.ok, true, `${r.code} ${r.detail}`);
    const u = JSON.parse(n.raw).params.result.partial_user_operation;
    const pin = ATLAS_PINS[r.chainId];
    assert.equal(r.kind, "auction");
    assert.equal(r.atlas, pin.atlas);
    assert.equal(r.control, pin.dAppControl);
    assert.equal(r.deadline, BigInt(u.deadline));
    assert.equal(r.maxFeePerGas, BigInt(u.maxFeePerGas));
    assert.equal(r.medianPrice, BigInt(u.hints.medianPrice));
    assert.equal(r.aggregator, u.hints.aggregator.toLowerCase());
    assert.equal(typeof r.reportTimestamp, "number");
    assert.ok(Math.abs(n.recvMs / 1000 - r.reportTimestamp) < 600, "report timestamp is a unix time near receipt");
    assert.ok(Object.isFrozen(r));
  }
  for (const n of FOREIGN) assert.equal(parse(n.raw).code, REFUSAL.CHAIN_NOT_PINNED);
});

test("parallel auctions (docs: bid on both) are two auctions: dedup is by auction_id, never by feed or price", () => {
  const ok = [...BASE, ...ARB].map((n) => parse(n.raw));
  const byFeed = new Map();
  for (const a of ok) byFeed.set(`${a.chainId}:${a.aggregator}:${a.medianPrice}`, [...(byFeed.get(`${a.chainId}:${a.aggregator}:${a.medianPrice}`) ?? []), a.auctionId]);
  const pair = [...byFeed.values()].find((ids) => new Set(ids).size > 1);
  assert.ok(pair, "the capture holds a live parallel pair");
  FakeWs.all = [];
  const got = [];
  const c = createAtlasSvrClient({ now: () => FIX_NOW, WebSocketImpl: FakeWs, onAuction: (a) => got.push(a.auctionId) });
  FakeWs.all[0].open(); FakeWs.all[0].msg(ACK.raw);
  for (const n of [...BASE, ...ARB]) FakeWs.all[0].msg(n.raw);
  for (const id of pair) assert.ok(got.includes(id));
  c.close();
});

test("pins: frozen, the docs / on-chain values, and lower-case", () => {
  assert.ok(Object.isFrozen(ATLAS_PINS) && Object.isFrozen(ATLAS_PINS[8453]) && Object.isFrozen(ATLAS_PINS[42161]));
  assert.deepEqual(Object.keys(ATLAS_PINS).sort(), ["42161", "8453"]);
  assert.equal(ATLAS_PINS[8453].atlas, "0x583dcFef0D240DC80753F0F0B26513feE27D9B77".toLowerCase());
  assert.equal(ATLAS_PINS[8453].dAppControl, "0xa5E1a36938769cbd5a26f5e19D8FCB379f597c83".toLowerCase());
  assert.equal(ATLAS_PINS[42161].atlas, "0x8ad1aE9D97C79aA68A0a151E83ff3942f68F86C1".toLowerCase());
  assert.equal(ATLAS_PINS[42161].dAppControl, "0xe15BBa987C002ecc3586e81244517877D294d291".toLowerCase());
  assert.equal(ATLAS_PINS[8453].escrowBlocks, 64);
  assert.equal(ATLAS_PINS[42161].escrowBlocks, 128);
  for (const p of Object.values(ATLAS_PINS)) {
    assert.equal(p.solverGasLimit, 6_000_000n);
    assert.equal(p.eip712Version, "1.6.4");
  }
});

test("chain / address mismatch is refused", () => {
  const b = BASE[0];
  assert.equal(parse(edit(b, (_r, u) => { u.control = ATLAS_PINS[42161].dAppControl; })).code, REFUSAL.CONTROL_MISMATCH);
  assert.equal(parse(edit(b, (_r, u) => { u.to = ATLAS_PINS[42161].atlas; })).code, REFUSAL.ATLAS_MISMATCH);
  assert.equal(parse(edit(b, (_r, u) => { u.dapp = `0x${"11".repeat(20)}`; })).code, REFUSAL.DAPP_MISMATCH);
  assert.equal(parse(edit(b, (_r, u) => { u.chainId = "0xa4b1"; })).code, REFUSAL.ATLAS_MISMATCH, "Base op relabelled as Arbitrum");
  assert.equal(parse(edit(b, (_r, u) => { u.chainId = "0x1"; })).code, REFUSAL.CHAIN_NOT_PINNED);
  // The docs' example notification predates the v1.6.4 deployment (its `to` is not the pinned Atlas): refused.
  const docs = { jsonrpc: "2.0", method: "solver_subscription", params: { subscription: SUB, result: {
    auction_id: "1bc9a4ce-4fcf-4eb1-8632-959e2273953e", partial_user_operation: { chainId: "0x2105",
      userOpHash: `0x21d03d618fa4fb9166ae91f199b774b64390b8bf6ecdd2ae4637096e7b60e5e${"3"}`, to: "0xb15BdDC2180cF83B3ECb1eDE074a177c9C7Acc5f",
      gas: "0x4e20", maxFeePerGas: "0x4c4b40", deadline: "0x19d8c75", dapp: "0x43b4aae0f98fc9ebd86a1e9496cdb9d7208ee55b",
      control: "0x43b4aae0f98fc9ebd86a1e9496cdb9d7208ee55b", value: "0x0", data: "0x1ad6fbc3", from: "0xfc8b8974fc3adb8281a6c4c38d7cc895769a8568" } } } };
  // It has no SVR hints: the shared (chain-independent) validator refuses that before any pin is compared (R4).
  assert.equal(parse(JSON.stringify(docs)).code, REFUSAL.HINTS_MISSING);
  docs.params.result.partial_user_operation.hints = JSON.parse(b.raw).params.result.partial_user_operation.hints;
  assert.equal(parse(JSON.stringify(docs)).code, REFUSAL.ATLAS_MISMATCH);
});

test("malformed and partial frames are refused by name", () => {
  const b = BASE[0];
  assert.equal(parse(b.raw.slice(0, 200)).code, REFUSAL.MALFORMED_JSON);
  assert.equal(parse("null").code, REFUSAL.MALFORMED_ENVELOPE);
  assert.equal(parse(JSON.stringify({ method: "solver_subscription" })).code, REFUSAL.MALFORMED_ENVELOPE);
  assert.equal(parse(edit(b, (_r, _u, m) => { delete m.params.subscription; })).code, REFUSAL.MALFORMED_ENVELOPE);
  assert.equal(parse(123).code, REFUSAL.MALFORMED_ENVELOPE);
  assert.equal(parse(b.raw, { maxFrameBytes: 100 }).code, REFUSAL.FRAME_TOO_LARGE);
  for (const k of ["chainId", "userOpHash", "to", "gas", "maxFeePerGas", "deadline", "dapp", "control"]) {
    assert.equal(parse(edit(b, (_r, u) => { delete u[k]; })).code, REFUSAL.MISSING_FIELD, k);
  }
  assert.equal(parse(edit(b, (r) => { delete r.partial_user_operation; })).code, REFUSAL.MISSING_FIELD);
  assert.equal(parse(edit(b, (_r, u) => { u.gas = "0x00ff"; })).code, REFUSAL.BAD_FIELD, "leading zero quantity");
  assert.equal(parse(edit(b, (_r, u) => { u.deadline = 12345; })).code, REFUSAL.BAD_FIELD, "number, not a hex quantity");
  assert.equal(parse(edit(b, (_r, u) => { u.maxFeePerGas = "0x0"; })).code, REFUSAL.BAD_FIELD);
  assert.equal(parse(edit(b, (_r, u) => { u.userOpHash = "0x1234"; })).code, REFUSAL.BAD_FIELD);
  assert.equal(parse(edit(b, (_r, u) => { u.from = "0xzz"; })).code, REFUSAL.BAD_FIELD);
  assert.equal(parse(edit(b, (_r, u) => { u.data = "0xabc"; })).code, REFUSAL.BAD_FIELD);
  assert.equal(parse(edit(b, (r) => { r.auction_id = "not-a-uuid"; })).code, REFUSAL.BAD_AUCTION_ID);
  assert.equal(parse(edit(b, (_r, u) => { u.surprise = "1"; })).code, REFUSAL.UNKNOWN_FIELD);
  assert.equal(parse(edit(b, (r) => { r.extra = 1; })).code, REFUSAL.UNKNOWN_FIELD);
  assert.equal(parse(edit(b, (_r, u) => { delete u.hints; })).code, REFUSAL.HINTS_MISSING);
  assert.equal(parse(edit(b, (_r, u) => { u.hints.medianPrice = "0x0"; })).code, REFUSAL.BAD_HINT);
  assert.equal(parse(edit(b, (_r, u) => { delete u.hints.aggregator; })).code, REFUSAL.BAD_HINT);
  assert.equal(parse(edit(b, (_r, u) => { u.hints.rawReport = "0x1"; })).code, REFUSAL.BAD_HINT);
  // Hints are an open map (SDK map[string]interface{}): an unknown hint key is tolerated; optional uop keys may be absent.
  assert.equal(parse(edit(b, (_r, u) => { u.hints.newHint = { a: 1 }; delete u.from; })).ok, true);
  // R9: forwardData carries the transmitted report the row is checked against; it is required and fully decoded.
  assert.equal(parse(edit(b, (_r, u) => { delete u.hints.forwardData; })).code, REFUSAL.BAD_HINT);
  assert.equal(parseAuctionResult(null).code, REFUSAL.MALFORMED_ENVELOPE);
});

test("unknown message types and RPC errors are refused", () => {
  assert.equal(parse(JSON.stringify({ jsonrpc: "2.0", method: "solver_other", params: {} })).code, REFUSAL.UNKNOWN_METHOD);
  assert.equal(parse(JSON.stringify({ jsonrpc: "2.0", hello: 1 })).code, REFUSAL.MALFORMED_ENVELOPE); // R10: unknown member
  assert.equal(parse(JSON.stringify({ jsonrpc: "2.0", id: 7, result: SUB })).code, REFUSAL.UNKNOWN_RESPONSE);
  assert.equal(parse(JSON.stringify({ jsonrpc: "2.0", id: 1, result: "null" })).code, REFUSAL.MALFORMED_ENVELOPE, "R9: a non-UUID result is malformed");
  assert.equal(parse(JSON.stringify({ jsonrpc: "2.0", id: 1, error: { code: -32601, message: "nope" } })).code, REFUSAL.RPC_ERROR);
});

test("out of order: before the ack, under another subscription, or past its deadline", () => {
  const b = BASE[0];
  assert.equal(parseAtlasFrame(b.raw).code, REFUSAL.NOT_SUBSCRIBED);
  assert.equal(parse(b.raw, { subscriptionId: "00000000-0000-4000-8000-000000000000" }).code, REFUSAL.SUBSCRIPTION_MISMATCH);
  const deadline = BigInt(JSON.parse(b.raw).params.result.partial_user_operation.deadline);
  assert.equal(parse(b.raw, { headBlock: () => deadline }).code, REFUSAL.STALE_DEADLINE);
  assert.equal(parse(b.raw, { headBlock: deadline + 5n }).code, REFUSAL.STALE_DEADLINE);
  assert.equal(parse(b.raw, { headBlock: () => deadline - 1n }).ok, true);
  assert.equal(parse(b.raw, { headBlock: () => null }).ok, true, "no head known: not judged here");
});

class FakeWs {
  static all = [];
  constructor(url) { this.url = url; this.sent = []; this.closed = false; FakeWs.all.push(this); }
  send(x) { this.sent.push(x); }
  close() { if (this.closed) return; this.closed = true; queueMicrotask(() => this.onclose?.({ code: 1000 })); }
  open() { this.onopen?.(); }
  msg(data) { this.onmessage?.({ data }); }
  serverClose() { this.closed = true; this.onclose?.({ code: 1006 }); }
}
const tick = (ms = 5) => new Promise((r) => setTimeout(r, ms));

test("client: subscribes, emits each auction once, refuses duplicates and replays after reconnect", async () => {
  FakeWs.all = [];
  const got = []; const refused = [];
  const c = createAtlasSvrClient({ now: () => FIX_NOW, WebSocketImpl: FakeWs, onAuction: (a) => got.push(a), onRefusal: (r) => refused.push(r.code), reconnectDelayMs: 1, maxReconnectDelayMs: 4 });
  const s1 = FakeWs.all[0];
  s1.open();
  assert.deepEqual(s1.sent, [SUBSCRIBE_FRAME]);
  s1.msg(BASE[0].raw);
  assert.deepEqual(refused, [REFUSAL.NOT_SUBSCRIBED], "a notification before the ack is refused");
  s1.msg(ACK.raw);
  for (const n of [...BASE, ...ARB, ...FOREIGN]) s1.msg(n.raw);
  s1.msg(BASE[0].raw);
  assert.equal(got.length, BASE.length + ARB.length);
  assert.equal(c.stats().duplicates, 1);
  s1.serverClose();
  await tick(20);
  const s2 = FakeWs.all.at(-1);
  assert.notEqual(s2, s1, "reconnected");
  s2.open();
  assert.deepEqual(s2.sent, [SUBSCRIBE_FRAME]);
  s1.msg(ARB[0].raw); // a late frame on the old socket
  assert.equal(refused.at(-1), REFUSAL.STALE_SOCKET);
  s2.msg(BASE[0].raw);
  assert.equal(refused.at(-1), REFUSAL.NOT_SUBSCRIBED, "the new socket must be re-subscribed first");
  s2.msg(JSON.stringify({ jsonrpc: "2.0", id: 1, result: "11111111-2222-4333-8444-555555555555" }));
  s2.msg(BASE[0].raw);
  assert.equal(refused.at(-1), REFUSAL.SUBSCRIPTION_MISMATCH, "a frame under the old subscription id");
  s2.msg(edit(BASE[0], (_r, _u, m) => { m.params.subscription = "11111111-2222-4333-8444-555555555555"; }));
  assert.equal(refused.at(-1), REFUSAL.DUPLICATE_AUCTION, "a replay after reconnect is never emitted twice");
  assert.equal(got.length, BASE.length + ARB.length);
  assert.equal(new Set(got.map((a) => a.auctionId)).size, got.length);
  for (const ws of FakeWs.all) for (const f of ws.sent) assert.equal(f, SUBSCRIBE_FRAME, "the only frame ever sent");
  c.close();
});

test("client: backoff grows and is capped; close() stops reconnecting", async () => {
  FakeWs.all = [];
  const c = createAtlasSvrClient({ now: () => FIX_NOW, WebSocketImpl: FakeWs, reconnectDelayMs: 2, maxReconnectDelayMs: 8 });
  for (let i = 0; i < 4; i++) { FakeWs.all.at(-1).serverClose(); await tick(15); }
  assert.equal(FakeWs.all.length, 5);
  c.close();
  FakeWs.all.at(-1).serverClose();
  await tick(20);
  assert.equal(FakeWs.all.length, 5);
});

test("stall => STREAM_STALE refusal, socket dropped and replaced; silence alone, not quiet chains", async () => {
  FakeWs.all = [];
  let t = FIX_NOW;
  const refused = [];
  const c = createAtlasSvrClient({ now: () => FIX_NOW, WebSocketImpl: FakeWs, now: () => t, monotonicNow: () => t, staleAfterMs: 60_000, reconnectDelayMs: 1, onRefusal: (r) => refused.push(r.code) });
  const s1 = FakeWs.all[0];
  s1.open(); s1.msg(ACK.raw);
  t += 50_000; s1.msg(FOREIGN[0].raw); // a foreign-chain frame still proves the subscription is alive
  t += 50_000;
  assert.equal(c.checkStale().ok, true);
  t += 20_000;
  assert.equal(c.checkStale().code, REFUSAL.STREAM_STALE);
  assert.equal(c.checkStale().code, REFUSAL.STREAM_STALE);
  assert.equal(refused.filter((x) => x === REFUSAL.STREAM_STALE).length, 1, "counted once per stall");
  assert.equal(c.stats().stale, true);
  await tick(20);
  assert.equal(FakeWs.all.length, 2, "stale socket closed and reconnected");
  assert.equal(c.checkStale().ok, true, "a fresh connection gets a fresh window");
  FakeWs.all[1].open();
  t += 61_000;
  FakeWs.all[1].msg("garbage");
  assert.equal(c.checkStale().code, REFUSAL.STREAM_STALE, "garbage frames do not keep an unsubscribed socket alive");
  c.close();
});

test("bounded (R8 I1): at seenCap a chain DECLINES new ids (AUCTION_RATE_EXCEEDED) and never evicts a held id inside the window", () => {
  FakeWs.all = [];
  const got = []; const refused = [];
  let t = FIX_NOW;
  const c = createAtlasSvrClient({ now: () => t, WebSocketImpl: FakeWs, onAuction: (a) => got.push(a.auctionId), onRefusal: (r) => refused.push(r.code), seenCap: 2 });
  const s = FakeWs.all[0];
  s.open(); s.msg(ACK.raw);
  const ids = ["a", "b", "c"].map((x) => `${x.repeat(8)}-0000-4000-8000-000000000000`);
  const nowSec = Math.floor(FIX_NOW / 1_000);
  const frame = (id, sec, src = BASE[0]) => withReportTs(edit(src, (r) => { r.auction_id = id; }), sec);
  s.msg(frame(ids[0], nowSec - 20)); s.msg(frame(ids[1], nowSec - 40)); s.msg(frame(ids[2], nowSec - 10));
  assert.deepEqual(got, ids.slice(0, 2), "the third id is declined at the cap");
  assert.equal(refused.at(-1), REFUSAL.AUCTION_RATE_EXCEEDED);
  assert.deepEqual([c.stats().rateDeclined, c.stats().refusals.AUCTION_RATE_EXCEEDED, c.stats().dedupEvictedEarly], [1, 1, undefined]);
  assert.deepEqual(c.stats().dedupHeld, { 8453: 2 });
  assert.equal(REFUSAL.DEDUP_FULL, undefined, "the code is gone");
  for (const [id, sec] of [[ids[0], nowSec - 20], [ids[1], nowSec - 40]]) { s.msg(frame(id, sec)); assert.equal(refused.at(-1), REFUSAL.DUPLICATE_AUCTION, "held ids stay held"); }
  s.msg(frame(ids[2], nowSec - 5, ARB[0]));
  assert.equal(got.at(-1), ids[2], "the cap is per chain, and the key is (chain, auction_id): the same UUID on Arbitrum is its own row");
  // Self-heal without a restart: once b's report leaves the window, Base has room again.
  t = (nowSec - 40) * 1_000 + c.stats().dedupWindowMs + 1;
  c.checkStale();
  assert.deepEqual(c.stats().dedupHeld, { 8453: 1, 42161: 1 });
  s.msg(frame(ids[2], Math.floor(t / 1_000) - 5));
  assert.equal(got.at(-1), ids[2]);
  assert.equal(got.length, 4);
  c.close();
});

test("shadow: KEEPER_ATLAS_SHADOW ships 0 (no socket), rejects junk, and logs to a bounded JSONL + status file", async () => {
  FakeWs.all = [];
  assert.equal(startAtlasShadow({ now: () => FIX_NOW, env: {}, WebSocketImpl: FakeWs }).active, false);
  assert.equal(startAtlasShadow({ now: () => FIX_NOW, env: { KEEPER_ATLAS_SHADOW: "0" }, WebSocketImpl: FakeWs }).active, false);
  assert.equal(FakeWs.all.length, 0, "off means no connection at all");
  assert.throws(() => startAtlasShadow({ now: () => FIX_NOW, env: { KEEPER_ATLAS_SHADOW: "yes" }, WebSocketImpl: FakeWs }), /0 or 1/);
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "atlas-shadow-"));
  const s = startAtlasShadow({ now: () => FIX_NOW, env: { KEEPER_ATLAS_SHADOW: "1" }, stateDir: dir, WebSocketImpl: FakeWs, maxJsonlBytes: 2_000, statusEveryMs: 60_000 });
  assert.equal(s.active, true);
  const ws = FakeWs.all[0];
  ws.open(); ws.msg(ACK.raw);
  for (const n of [...BASE, ...ARB, ...FOREIGN]) ws.msg(n.raw);
  s.close();
  await tick(5);
  const lines = fs.readFileSync(s.logPath, "utf8").trim().split("\n").map((l) => JSON.parse(l));
  assert.ok(fs.statSync(s.logPath).size <= 2_000 && fs.existsSync(`${s.logPath}.1`), "rotated at the byte cap");
  assert.ok(lines.every((l) => l.ev === "auction" && typeof l.deadline === "string"));
  const st = JSON.parse(fs.readFileSync(s.statusPath, "utf8"));
  assert.equal(st.mode, "SHADOW_READ_ONLY");
  assert.equal(st.bidCapable, false);
  assert.equal(st.auctions, BASE.length + ARB.length);
  assert.equal(st.refusals.CHAIN_NOT_PINNED, FOREIGN.length);
  fs.rmSync(dir, { recursive: true, force: true });
});

test("structural: the module cannot sign or bid", async () => {
  const src = fs.readFileSync(MODULE_PATH, "utf8");
  const forbidden = ["solver_" + "submitSolverOperation", "sign" + "TypedData", "sign" + "Message", "sign" + "Transaction",
    "eth_send" + "RawTransaction", "eth_send" + "Bundle", "mev_send" + "Bundle", "evm_live_" + "signer", "keeper_" + "runner", "PRIVATE_" + "KEY",
    "secp" + "256k1", "auction_" + "solution"];
  for (const f of forbidden) assert.ok(!src.includes(f), `module must not contain ${f}`);
  // Whitespace-tolerant (Codex R1 #3: `. send (x)` slipped past the old scan) and no computed `["send"]` access.
  const sends = [...src.matchAll(/\.\s*send\s*\(([^)]*)\)/g)].map((m) => m[1].trim());
  assert.deepEqual(sends, ["SUBSCRIBE_FRAME"], "the socket only ever receives the subscribe constant");
  assert.ok(!/\[\s*["'`]send["'`]\s*\]/.test(src), "no computed send access");
  assert.ok(!/send\s*\.\s*(call|apply|bind)/.test(src) && !/Reflect\s*\.\s*apply\s*\(\s*\w+\.send/.test(src), "no indirect send");
  const imports = [...src.matchAll(/^import .* from "([^"]+)";$/gm)].map((m) => m[1]).sort();
  assert.deepEqual(imports, ["node:crypto", "node:fs", "node:path", "node:url"]);
  const mod = await import("../../atlas_svr_client.mjs");
  for (const name of Object.keys(mod)) assert.ok(!/submit|sign|bid/i.test(name), `export ${name}`);
  assert.deepEqual(JSON.parse(SUBSCRIBE_FRAME), { jsonrpc: "2.0", id: 1, method: "solver_subscribe", params: ["userOperations"] });
});

test("result query (read-only): request shape, EIP-55 shape gate, response parsing", async () => {
  const ok = { auctionId: "89599d40-decb-4f1c-97bb-c3e101d790af", userOperationHash: `0x${"ab".repeat(32)}`,
    solverOperationFrom: "0x5003676390dfe662Af408Eb0bf13e182aDcaCE0a", signature: `0x${"cd".repeat(65)}` };
  const q = buildResultQuery(ok);
  assert.equal(q.ok, true);
  assert.equal(JSON.parse(q.body).method, "solver_getSolverOperationResult");
  assert.equal(buildResultQuery({ ...ok, solverOperationFrom: ok.solverOperationFrom.toLowerCase() }).code, REFUSAL.NOT_CHECKSUMMED);
  assert.equal(buildResultQuery({ ...ok, signature: "0x12" }).code, REFUSAL.BAD_FIELD);
  assert.equal(buildResultQuery({ ...ok, auctionId: "x" }).code, REFUSAL.BAD_AUCTION_ID);
  const docsResp = { jsonrpc: "2.0", id: "sample-id", result: { auctionId: "abcd-1234", solverOperationFrom: "0xabcd...", result: "included" } };
  assert.deepEqual(parseResultResponse(docsResp), { ok: true, auctionId: "abcd-1234", solverOperationFrom: "0xabcd...", outcome: "included", included: true });
  assert.equal(parseResultResponse({ ...docsResp, result: { ...docsResp.result, result: "solver operation not found" } }).included, false);
  assert.equal(parseResultResponse({ jsonrpc: "2.0", id: 1, error: { code: -1, message: "x" } }).code, REFUSAL.RPC_ERROR);
  assert.equal(parseResultResponse({ jsonrpc: "2.0", id: 1, result: {} }).code, REFUSAL.MISSING_FIELD);
  // R5: the helper only reports a result for the auction and solver it asked about (Codex R1 #5: docsResp is unrelated).
  const calls = [];
  const matched = { jsonrpc: "2.0", id: ok.auctionId, result: { auctionId: ok.auctionId, solverOperationFrom: ok.solverOperationFrom, result: "included" } };
  assert.equal((await queryAtlasResult(ok, { fetchImpl: async () => ({ json: async () => docsResp }) })).code, REFUSAL.RESULT_MISMATCH);
  const fetchImpl = async (url, init) => { calls.push([url, init]); return { json: async () => matched }; };
  assert.equal((await queryAtlasResult(ok, { fetchImpl })).included, true);
  assert.equal(calls[0][0], ATLAS_RESULT_QUERY_URL);
  assert.equal(calls[0][1].method, "POST");
  assert.equal((await queryAtlasResult({ ...ok, auctionId: "x" }, { fetchImpl })).code, REFUSAL.BAD_AUCTION_ID);
  assert.equal(calls.length, 1, "an invalid query never reaches the network");
});

test("latency: parse p99 of captured frames is inside the 30 ms receipt->decoded budget (spec 2.5)", () => {
  const us = [];
  for (let i = 0; i < 200; i++) for (const n of NOTES) {
    const t0 = process.hrtime.bigint();
    parse(n.raw);
    us.push(Number(process.hrtime.bigint() - t0) / 1_000);
  }
  us.sort((a, b) => a - b);
  const p50 = us[Math.floor(us.length * 0.5)]; const p99 = us[Math.floor(us.length * 0.99)];
  console.log(`atlas parse latency over ${us.length} parses: p50 ${p50.toFixed(1)} us, p99 ${p99.toFixed(1)} us`);
  assert.ok(p99 < 30_000, `p99 ${p99} us`);
});

// ---- Round 2: reproductions for the cut-off Codex review (each failed on head caf2dc37 before the fix) ----

/** A half-open socket: close() is accepted but the close event never arrives (dead peer, no TCP FIN). */
class HalfOpenWs extends FakeWs {
  close() { this.closed = true; this.closeCalls = (this.closeCalls ?? 0) + 1; }
  late() { this.onclose?.({ code: 1006 }); }
}
const auctionFrame = (id, subscription = SUB, deadlineDelta = 0n) => edit(BASE[0], (r, u, m) => {
  r.auction_id = id; m.params.subscription = subscription;
  if (deadlineDelta !== 0n) u.deadline = `0x${(BigInt(u.deadline) + deadlineDelta).toString(16)}`;
});
const uuid = (n) => `${n.toString(16).padStart(8, "0")}-0000-4000-8000-000000000000`;
const SUB2 = "11111111-2222-4333-8444-555555555555";
const ack = (id) => JSON.stringify({ jsonrpc: "2.0", id: 1, result: id });

test("R2 stale socket: a stall replaces a half-open socket without waiting for its close event", async () => {
  FakeWs.all = [];
  let t = FIX_NOW;
  const got = []; const refused = [];
  const c = createAtlasSvrClient({ now: () => FIX_NOW, WebSocketImpl: HalfOpenWs, now: () => t, monotonicNow: () => t, staleAfterMs: 60_000, reconnectDelayMs: 1, maxReconnectDelayMs: 2,
    onAuction: (a) => got.push(a.auctionId), onRefusal: (r) => refused.push(r.code) });
  const s1 = FakeWs.all[0];
  s1.open(); s1.msg(ACK.raw);
  t += 61_000;
  assert.equal(c.checkStale().code, REFUSAL.STREAM_STALE);
  assert.equal(s1.closeCalls, 1, "the stale socket is closed");
  await tick(20);
  assert.equal(FakeWs.all.length, 2, "reconnected although the stale socket never fired close");
  assert.equal(c.stats().subscribed, false, "the old subscription id is gone with the old socket");
  // The stale socket keeps talking after it was replaced: none of it may count as live data.
  s1.open();
  s1.msg(auctionFrame(uuid(1)));
  assert.deepEqual(got, [], "a late auction on the replaced socket is never delivered");
  assert.equal(refused.at(-1), REFUSAL.STALE_SOCKET);
  assert.deepEqual(s1.sent, [SUBSCRIBE_FRAME], "a late open on the replaced socket does not resubscribe it");
  s1.late();
  await tick(20);
  assert.equal(FakeWs.all.length, 2, "the replaced socket's late close schedules no second reconnect");
  const s2 = FakeWs.all[1];
  s2.open(); s2.msg(ack(SUB2)); s2.msg(auctionFrame(uuid(1), SUB2));
  assert.deepEqual(got, [uuid(1)], "the current socket delivers");
  c.close();
});

test("R2 stale socket: a stall that outlives one reconnect is detected again (not latched after the first)", async () => {
  FakeWs.all = [];
  let t = FIX_NOW;
  const c = createAtlasSvrClient({ now: () => FIX_NOW, WebSocketImpl: HalfOpenWs, now: () => t, monotonicNow: () => t, staleAfterMs: 60_000, reconnectDelayMs: 1, maxReconnectDelayMs: 2 });
  FakeWs.all[0].open();
  for (let i = 1; i <= 3; i++) {
    t += 61_000;
    assert.equal(c.checkStale().code, REFUSAL.STREAM_STALE);
    await tick(15);
    assert.equal(FakeWs.all.length, i + 1, `stall ${i} replaced the socket`);
    assert.equal(FakeWs.all[i - 1].closeCalls, 1);
  }
  assert.equal(c.stats().refusals.STREAM_STALE, 3);
  c.close();
});

test("R7 rule D (Codex R6 P2 #3), R7b defaults: three Base ids then a reconnect replay with a raised deadline write no second row", async () => {
  FakeWs.all = [];
  const got = []; const refused = [];
  const c = createAtlasSvrClient({ now: () => FIX_NOW, WebSocketImpl: FakeWs, reconnectDelayMs: 1, maxReconnectDelayMs: 2,
    onAuction: (a) => got.push(a.auctionId), onRefusal: (r) => refused.push(r.code) });
  const s1 = FakeWs.all[0];
  s1.open(); s1.msg(ACK.raw);
  for (let i = 1; i <= 3; i++) s1.msg(auctionFrame(uuid(i), SUB, BigInt(i)));
  assert.deepEqual(got, [1, 2, 3].map(uuid));
  s1.serverClose();
  await tick(15);
  const s2 = FakeWs.all.at(-1);
  s2.open(); s2.msg(ack(SUB2));
  s2.msg(auctionFrame(uuid(1), SUB2, 1n)); // the exact replay
  assert.equal(refused.at(-1), REFUSAL.DUPLICATE_AUCTION);
  s2.msg(auctionFrame(uuid(1), SUB2, 4n)); // Codex: only the deadline changed (+3 blocks)
  assert.equal(refused.at(-1), REFUSAL.AUCTION_REPLAY_CHANGED);
  s2.msg(edit(BASE[0], (r, u, m) => { r.auction_id = uuid(2); m.params.subscription = SUB2; u.userOpHash = `0x${"ee".repeat(32)}`; }));
  assert.equal(refused.at(-1), REFUSAL.AUCTION_REPLAY_CHANGED, "a changed user-operation hash under a known id");
  assert.deepEqual(got, [1, 2, 3].map(uuid), "each auction id once per window");
  assert.equal(c.stats().refusals.AUCTION_REPLAY_CHANGED, 2);
  assert.equal(c.stats().duplicates, 1, "only the identical replay counts as a duplicate");
  assert.equal(c.stats().rateDeclined, 0);
  c.close();
});

test("R8 I1: per-chain caps are independent, and a changed replay on the quiet chain is still refused", () => {
  FakeWs.all = [];
  const got = []; const refused = [];
  const c = createAtlasSvrClient({ now: () => FIX_NOW, WebSocketImpl: FakeWs, seenCap: 2, onAuction: (a) => got.push(a.auctionId), onRefusal: (r) => refused.push(r.code) });
  const s = FakeWs.all[0];
  s.open(); s.msg(ACK.raw);
  const arbId = uuid(100);
  s.msg(edit(ARB[0], (r) => { r.auction_id = arbId; }));
  for (let i = 1; i <= 5; i++) s.msg(auctionFrame(uuid(i), SUB, BigInt(i)));
  assert.equal(c.stats().refusals.AUCTION_RATE_EXCEEDED, 3, "Base over its cap declines its own new ids");
  assert.deepEqual(c.stats().dedupHeld, { 8453: 2, 42161: 1 });
  s.msg(edit(ARB[0], (r) => { r.auction_id = arbId; }));
  assert.equal(refused.at(-1), REFUSAL.DUPLICATE_AUCTION, "a Base flood never touches an Arbitrum id");
  s.msg(edit(ARB[0], (r, u) => { r.auction_id = arbId; u.deadline = `0x${(BigInt(u.deadline) + 1_000n).toString(16)}`; }));
  assert.equal(refused.at(-1), REFUSAL.AUCTION_REPLAY_CHANGED);
  s.msg(edit(ARB[0], (r) => { r.auction_id = uuid(101); }));
  assert.deepEqual(got, [arbId, uuid(1), uuid(2), uuid(101)], "Arbitrum still has room");
  c.close();
});

test("R7b rule D: the shadow JSONL holds each auction id once across reconnects, identical and changed replays", async () => {
  FakeWs.all = [];
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "atlas-shadow-r7-"));
  const s = startAtlasShadow({ now: () => FIX_NOW, env: { KEEPER_ATLAS_SHADOW: "1" }, stateDir: dir, WebSocketImpl: FakeWs, statusEveryMs: 60_000,
    reconnectDelayMs: 1, maxReconnectDelayMs: 2 });
  const w1 = FakeWs.all[0];
  w1.open(); w1.msg(ACK.raw);
  for (let i = 1; i <= 3; i++) w1.msg(auctionFrame(uuid(i), SUB, BigInt(i)));
  w1.serverClose();
  await tick(15);
  const w2 = FakeWs.all.at(-1);
  w2.open(); w2.msg(ack(SUB2));
  for (let i = 1; i <= 3; i++) { w2.msg(auctionFrame(uuid(i), SUB2, BigInt(i))); w2.msg(auctionFrame(uuid(i), SUB2, BigInt(i + 7))); }
  s.close();
  const lines = fs.readFileSync(s.logPath, "utf8").trim().split("\n").map((l) => JSON.parse(l));
  assert.deepEqual(lines.filter((l) => l.ev === "auction").map((r) => r.auctionId), [1, 2, 3].map(uuid));
  const codes = lines.filter((l) => l.ev === "refusal").map((l) => l.code);
  assert.equal(codes.filter((x) => x === REFUSAL.AUCTION_REPLAY_CHANGED).length, 3);
  assert.equal(codes.filter((x) => x === REFUSAL.DUPLICATE_AUCTION).length, 3);
  const status = JSON.parse(fs.readFileSync(s.statusPath, "utf8"));
  assert.deepEqual(status.dedupHeld, { 8453: 3 });
  assert.equal(status.rateDeclined, 0);
  assert.equal(status.dedupWindowMs, 1_320_000, "default window: 2 x 10 min + 2 min");
  assert.equal(status.dedupFull, undefined);
  fs.rmSync(dir, { recursive: true, force: true });
});

test("R2 backoff: non-finite or non-positive timing / cap options are refused, never a reconnect storm", async () => {
  for (const bad of [{ reconnectDelayMs: NaN }, { reconnectDelayMs: 0 }, { maxReconnectDelayMs: Infinity }, { reconnectDelayMs: 10, maxReconnectDelayMs: 5 },
    { staleAfterMs: 0 }, { seenCap: 0 }, { latencyCap: -1 }, { maxFrameBytes: NaN }]) {
    FakeWs.all = [];
    assert.throws(() => createAtlasSvrClient({ now: () => FIX_NOW, WebSocketImpl: FakeWs, ...bad }), RangeError, JSON.stringify(bad));
    assert.equal(FakeWs.all.length, 0, "no socket is opened on a bad config");
  }
});

test("R2 stale socket: once declared stale, the old socket's in-flight frames are refused at once (before any close event)", () => {
  FakeWs.all = [];
  let t = FIX_NOW;
  const got = []; const refused = [];
  const c = createAtlasSvrClient({ now: () => FIX_NOW, WebSocketImpl: HalfOpenWs, now: () => t, monotonicNow: () => t, staleAfterMs: 60_000, reconnectDelayMs: 1_000,
    onAuction: (a) => got.push(a.auctionId), onRefusal: (r) => refused.push(r.code) });
  const s1 = FakeWs.all[0];
  s1.open(); s1.msg(ACK.raw);
  t += 61_000;
  assert.equal(c.checkStale().code, REFUSAL.STREAM_STALE);
  s1.msg(auctionFrame(uuid(7)));
  assert.deepEqual(got, [], "the stalled socket delivered an auction after it was declared stale");
  assert.equal(refused.at(-1), REFUSAL.STALE_SOCKET);
  assert.equal(c.stats().stale, true, "a late frame on the dropped socket does not clear the stall");
  c.close();
});

test("R2 file cap: a non-finite JSONL cap or status period is refused (NaN would disable rotation / spin the status writer)", () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "atlas-shadow-cap-"));
  for (const bad of [{ maxJsonlBytes: NaN }, { maxJsonlBytes: 0 }, { maxJsonlBytes: Infinity }, { statusEveryMs: NaN }, { statusEveryMs: 0 }]) {
    FakeWs.all = [];
    assert.throws(() => startAtlasShadow({ now: () => FIX_NOW, env: { KEEPER_ATLAS_SHADOW: "1" }, stateDir: dir, WebSocketImpl: FakeWs, ...bad }), RangeError, JSON.stringify(bad));
    assert.equal(FakeWs.all.length, 0, "no socket is opened on a bad config");
  }
  fs.rmSync(dir, { recursive: true, force: true });
});

// ---- Round 3: reproductions for Codex REQUEST_CHANGES at 7c42bc89 (each failed on that head before the fix) ----
// Round 2 assumed (a) "any frame on a subscribed socket proves liveness" and (b) "close() on a retired socket releases it".
// Both were tested and are false: a refused frame reset the stall timer, and a native WebSocket whose peer withholds the
// close reply stays CLOSING with its TCP connection open indefinitely.

/** Fresh subscribed client on a fake clock; returns {c, s, adv(ms)}. Default staleAfterMs (120 s), as in production. */
function subscribedClient(opts = {}) {
  FakeWs.all = [];
  let t = FIX_NOW;
  const c = createAtlasSvrClient({ now: () => FIX_NOW, WebSocketImpl: HalfOpenWs, now: () => t, monotonicNow: () => t, reconnectDelayMs: 1_000, ...opts });
  const s = FakeWs.all[0];
  s.open(); s.msg(ACK.raw);
  return { c, s, adv: (ms) => { t += ms; } };
}

test("R3 liveness: malformed JSON after the ack does not mask a stall (Codex case: ack t=0, garbage t=119 s, check t=121 s)", () => {
  const { c, s, adv } = subscribedClient();
  adv(119_000); s.msg("{not json");
  adv(2_000);
  assert.equal(c.checkStale().code, REFUSAL.STREAM_STALE, "a rejected frame reset the stall timer");
  assert.equal(s.closeCalls, 1, "the stalled socket was retired");
  assert.equal(c.stats().refusals.MALFORMED_JSON, 1);
  c.close();
});

test("R3 liveness: no rejected frame of any kind resets the stall timer or any gating state", () => {
  const bigFrame = JSON.stringify({ jsonrpc: "2.0", method: "solver_subscription", params: { subscription: SUB, result: { pad: "x".repeat(300_000) } } });
  const cases = {
    MALFORMED_JSON: "garbage",
    FRAME_TOO_LARGE: bigFrame,
    MALFORMED_ENVELOPE: JSON.stringify({ jsonrpc: "2.0", method: "solver_subscription", params: {} }),
    UNKNOWN_METHOD: JSON.stringify({ jsonrpc: "2.0", method: "eth_subscription", params: { subscription: SUB, result: {} } }),
    UNKNOWN_RESPONSE: JSON.stringify({ jsonrpc: "2.0", id: 7, result: "ok" }),
    UNKNOWN_TYPE: JSON.stringify({ jsonrpc: "2.0" }),
    RPC_ERROR: JSON.stringify({ jsonrpc: "2.0", id: 1, error: { code: -32000, message: "x" } }),
    SUBSCRIPTION_MISMATCH: auctionFrame(uuid(1), SUB2),
    BAD_FIELD: edit(BASE[0], (_r, u) => { u.userOpHash = "0x01"; }),
    UNKNOWN_FIELD: edit(BASE[0], (r) => { r.extra = 1; }),
    ATLAS_MISMATCH: edit(BASE[0], (_r, u) => { u.to = "0x0000000000000000000000000000000000000001"; }),
    BAD_FIELD_FOREIGN: edit(FOREIGN[0], (_r, u) => { u.gas = "0x00"; }), // a broken frame claiming a foreign chain
    REPEATED_ACK: ACK.raw, // the ack only counts once, when it opens the subscription
  };
  for (const [name, raw] of Object.entries(cases)) {
    const { c, s, adv } = subscribedClient();
    adv(119_000); s.msg(raw);
    assert.equal(c.stats().subscribed, true, name);
    adv(2_000);
    assert.equal(c.checkStale().code, REFUSAL.STREAM_STALE, `${name} masked a stall`);
    assert.equal(c.stats().stale, true, name);
    c.close();
  }
  // A replay of an auction already emitted is refused as a duplicate and proves nothing new either.
  const { c, s, adv } = subscribedClient();
  s.msg(auctionFrame(uuid(1)));
  adv(119_000); s.msg(auctionFrame(uuid(1)));
  adv(2_000);
  assert.equal(c.checkStale().code, REFUSAL.STREAM_STALE, "DUPLICATE_AUCTION masked a stall");
  assert.equal(c.stats().refusals.DUPLICATE_AUCTION, 1);
  c.close();
});

test("R3 liveness: the frames that do prove a live subscription still keep it (accepted auction, well-formed foreign-chain auction)", () => {
  for (const [name, raw] of [["accepted pinned auction", auctionFrame(uuid(2))], ["well-formed foreign-chain auction", FOREIGN[0].raw]]) {
    const { c, s, adv } = subscribedClient();
    adv(119_000); s.msg(raw);
    adv(2_000);
    assert.equal(c.checkStale().ok, true, name);
    assert.equal(s.closeCalls, undefined, `${name}: socket kept`);
    c.close();
  }
});

// Round 4 (Codex at 0132ac6f): a foreign-chain frame with malformed SVR hints returned CHAIN_NOT_PINNED (pin lookup ran before
// the hint checks) and so refreshed liveness. Pinned and foreign frames now share one validator; only the pin comparisons differ.
const HINT_BREAKS = {
  missing_hints: { code: REFUSAL.HINTS_MISSING, fn: (u) => { delete u.hints; } },
  invalid_aggregator: { code: REFUSAL.BAD_HINT, fn: (u) => { u.hints.aggregator = "0x1234"; } },
  zero_median_price: { code: REFUSAL.BAD_HINT, fn: (u) => { u.hints.medianPrice = "0x0"; } },
  non_hex_raw_report: { code: REFUSAL.BAD_HINT, fn: (u) => { u.hints.rawReport = "0xzz"; } },
  non_hex_forward_data: { code: REFUSAL.BAD_HINT, fn: (u) => { u.hints.forwardData = "0xzz"; } },
};

test("R4 liveness: Codex's five foreign-chain frames with malformed SVR hints do not mask a stall (ack t=0, frame t=119 s, check t=121 s)", () => {
  assert.ok(FOREIGN.length >= 2);
  for (const note of FOREIGN) {
    for (const [name, { code, fn }] of Object.entries(HINT_BREAKS)) {
      const raw = edit(note, (_r, u) => fn(u));
      const { c, s, adv } = subscribedClient();
      adv(119_000); s.msg(raw);
      assert.equal(c.stats().refusals[code], 1, `chain ${chainOf(note)} ${name}: refused ${code}`);
      assert.equal(c.stats().refusals.CHAIN_NOT_PINNED, undefined, `chain ${chainOf(note)} ${name}: counted as a foreign auction`);
      adv(2_000);
      assert.equal(c.checkStale().code, REFUSAL.STREAM_STALE, `chain ${chainOf(note)} ${name} masked a stall`);
      assert.equal(s.closeCalls, 1, `chain ${chainOf(note)} ${name}: stalled socket retired`);
      c.close();
    }
  }
});

test("R4 one validator: every field / hint / deadline break gives the SAME refusal on a pinned and a foreign chain", () => {
  const breaks = { ...Object.fromEntries(Object.entries(HINT_BREAKS).map(([k, v]) => [k, v.fn])),
    hints_not_object: (u) => { u.hints = []; },
    aggregator_number: (u) => { u.hints.aggregator = 1; },
    median_leading_zero: (u) => { u.hints.medianPrice = "0x01"; },
    raw_report_odd: (u) => { u.hints.rawReport = "0xabc"; },
    forward_data_number: (u) => { u.hints.forwardData = 7; },
    unknown_uop_field: (u) => { u.extra = "0x"; },
    unknown_result_field: (_u, r) => { r.extra = 1; },
    bad_auction_id: (_u, r) => { r.auction_id = "nope"; },
    uop_missing: (_u, r) => { delete r.partial_user_operation; },
    ...Object.fromEntries(["userOpHash", "to", "gas", "maxFeePerGas", "deadline", "dapp", "control"].map((k) => [`missing_${k}`, (u) => { delete u[k]; }])),
    gas_zero: (u) => { u.gas = "0x0"; },
    fee_zero: (u) => { u.maxFeePerGas = "0x0"; },
    gas_leading_zero: (u) => { u.gas = "0x00"; },
    value_bad: (u) => { u.value = "12"; },
    data_bad: (u) => { u.data = "0xg0"; },
    from_bad: (u) => { u.from = "0x12"; },
    to_bad: (u) => { u.to = "0xzz"; },
    control_bad: (u) => { u.control = 5; },
    hash_short: (u) => { u.userOpHash = "0x01"; },
    stale_deadline: (u) => { u.deadline = "0x1"; },
  };
  const head = () => 2; // any chain: deadline 0x1 <= head
  for (const [name, fn] of Object.entries(breaks)) {
    const ctx = name === "stale_deadline" ? { headBlock: head } : {};
    const pinned = parse(edit(BASE[0], (r, u) => fn(u, r)), ctx);
    assert.equal(pinned.ok, false, `${name}: pinned frame accepted`);
    for (const note of FOREIGN) {
      const foreign = parse(edit(note, (r, u) => fn(u, r)), ctx);
      assert.deepEqual([foreign.code, foreign.detail], [pinned.code, pinned.detail], `${name}: chain ${chainOf(note)} drifted from pinned`);
      assert.notEqual(foreign.code, REFUSAL.CHAIN_NOT_PINNED, `${name}: chain ${chainOf(note)}`);
    }
  }
  // And the untouched frames: pinned parses, every captured foreign frame reaches CHAIN_NOT_PINNED (liveness), even with a head.
  assert.equal(parse(BASE[0].raw).ok, true);
  for (const note of FOREIGN) assert.equal(parse(note.raw, { headBlock: () => 1 }).code, REFUSAL.CHAIN_NOT_PINNED);
});

test("R4 liveness: every valid captured foreign-chain auction still keeps the subscription alive", () => {
  for (const note of FOREIGN) {
    const { c, s, adv } = subscribedClient();
    adv(119_000); s.msg(note.raw);
    adv(2_000);
    assert.equal(c.checkStale().ok, true, `chain ${chainOf(note)}`);
    assert.equal(s.closeCalls, undefined, `chain ${chainOf(note)}: socket kept`);
    assert.equal(c.stats().auctions, 0);
    c.close();
  }
});

/** Never answers the close handshake; terminate() is the hard-close path (as on the `ws` package). */
class StubbornWs extends HalfOpenWs {
  terminate() { this.terminated = (this.terminated ?? 0) + 1; this.late(); }
}

test("R3 retirement: a retired socket whose peer withholds the close reply is hard-closed after closeGraceMs", async () => {
  FakeWs.all = [];
  let t = FIX_NOW;
  const c = createAtlasSvrClient({ now: () => FIX_NOW, WebSocketImpl: StubbornWs, now: () => t, monotonicNow: () => t, staleAfterMs: 60_000, reconnectDelayMs: 1, maxReconnectDelayMs: 2, closeGraceMs: 10 });
  for (let i = 1; i <= 25; i++) {
    FakeWs.all.at(-1).open();
    t += 61_000;
    assert.equal(c.checkStale().code, REFUSAL.STREAM_STALE);
    await tick(25);
    const open = FakeWs.all.filter((w) => !w.terminated);
    assert.equal(open.length, 1, `stall ${i}: ${open.length} sockets still open`);
  }
  assert.equal(c.stats().hardClosed, 25);
  assert.equal(c.stats().retiring, 0);
  assert.deepEqual(FakeWs.all.map((w) => w.closeCalls), Array(25).fill(1).concat([undefined]), "close() first, always");
  c.close();
  await tick(25);
  assert.equal(FakeWs.all.at(-1).terminated, 1, "close() of the client hard-closes the last socket too");
});

test("R3 retirement: a peer that answers close in time is never hard-closed; no hard-close path => listeners dropped and counted", async () => {
  FakeWs.all = [];
  let t = FIX_NOW;
  const polite = createAtlasSvrClient({ now: () => FIX_NOW, WebSocketImpl: FakeWs, now: () => t, monotonicNow: () => t, staleAfterMs: 60_000, reconnectDelayMs: 1, closeGraceMs: 10 });
  t += 61_000; polite.checkStale();
  await tick(25);
  assert.equal(polite.stats().hardClosed, 0);
  assert.equal(polite.stats().unreleased, 0);
  polite.close();

  FakeWs.all = [];
  const bare = createAtlasSvrClient({ now: () => FIX_NOW, WebSocketImpl: HalfOpenWs, now: () => t, monotonicNow: () => t, staleAfterMs: 60_000, reconnectDelayMs: 1, closeGraceMs: 10 });
  const s1 = FakeWs.all[0];
  t += 61_000; bare.checkStale();
  await tick(25);
  assert.equal(bare.stats().unreleased, 1, "a socket that cannot be hard-closed is counted, never silently kept");
  assert.equal(bare.stats().retiring, 0);
  for (const k of ["onopen", "onmessage", "onerror", "onclose"]) assert.equal(s1[k], null, `${k} dropped`);
  bare.close();
  for (const bad of [{ closeGraceMs: 0 }, { closeGraceMs: NaN }, { closeGraceMs: 2 ** 31 }]) {
    assert.throws(() => createAtlasSvrClient({ now: () => FIX_NOW, WebSocketImpl: FakeWs, ...bad }), RangeError, JSON.stringify(bad));
  }
});

/** A raw-TCP WebSocket peer on loopback: completes the handshake, sends the subscribe ack, then never answers a close frame. */
async function withholdingPeer() {
  const net = await import("node:net");
  const crypto = await import("node:crypto");
  const conns = new Set();
  const ackPayload = Buffer.from(ACK.raw);
  const server = net.createServer((sock) => {
    conns.add(sock);
    sock.on("close", () => conns.delete(sock));
    sock.on("error", () => {});
    let head = "";
    sock.on("data", (d) => {
      if (sock.upgraded) return; // swallow the subscribe frame and every close frame
      head += d.toString("latin1");
      if (!head.includes("\r\n\r\n")) return;
      const key = /sec-websocket-key: *(\S+)/i.exec(head)[1];
      const accept = crypto.createHash("sha1").update(`${key}258EAFA5-E914-47DA-95CA-C5AB0DC85B11`).digest("base64");
      sock.write(`HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: ${accept}\r\n\r\n`);
      sock.write(Buffer.concat([Buffer.from([0x81, ackPayload.length]), ackPayload]));
      sock.upgraded = true;
    });
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  return { url: `ws://127.0.0.1:${server.address().port}/`, conns,
    stop: () => { for (const s of conns) s.destroy(); server.close(); } };
}
const waitFor = async (fn, ms = 3_000) => { const end = Date.now() + ms; while (!fn() && Date.now() < end) await tick(5); return fn(); };

test("R3 retirement (native WebSocket, loopback): 25 stalls against a peer withholding close replies leave <= 1 open socket", { skip: typeof globalThis.WebSocket !== "function" && "no native WebSocket" }, async () => {
  const peer = await withholdingPeer();
  let t = FIX_NOW;
  const c = createAtlasSvrClient({ now: () => FIX_NOW, url: peer.url, now: () => t, monotonicNow: () => t, staleAfterMs: 60_000, reconnectDelayMs: 1, maxReconnectDelayMs: 2, closeGraceMs: 50 });
  try {
    let maxOpen = 0;
    for (let i = 1; i <= 25; i++) {
      assert.ok(await waitFor(() => c.stats().subscribed), `connection ${i} subscribed`);
      maxOpen = Math.max(maxOpen, peer.conns.size);
      t += 61_000;
      assert.equal(c.checkStale().code, REFUSAL.STREAM_STALE);
      // bounded grace: the retired transport is gone within closeGraceMs (+ scheduling slack), the replacement is up
      assert.ok(await waitFor(() => c.stats().retiring === 0 && c.stats().subscribed && peer.conns.size === 1), `stall ${i}: ${peer.conns.size} TCP connections open`);
    }
    assert.ok(maxOpen <= 2, `at most the current socket plus one in its grace window (saw ${maxOpen})`);
    assert.equal(c.stats().hardClosed, 25);
    assert.equal(c.stats().unreleased, 0, "the native socket has a hard-close path");
    assert.equal(c.stats().connects, 26);
    c.close();
    assert.ok(await waitFor(() => peer.conns.size === 0), `client close() leaves ${peer.conns.size} TCP connections open`);
  } finally {
    c.close();
    peer.stop();
  }
});
