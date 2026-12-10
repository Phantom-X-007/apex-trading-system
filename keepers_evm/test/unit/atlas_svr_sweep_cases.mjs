// OEV P6 round 5: the external-input sweep table for keepers_evm/atlas_svr_client.mjs. Shared by
// oev_p6_atlas_svr_input_sweep.test.mjs (in-process asserts) and atlas_svr_sweep_child.mjs (the same rows in a child
// process under --unhandled-rejections=strict). Not a test file itself (no .test.mjs suffix).
//
// Every row is {group, input, value, expect, run, check}. run() feeds the bad input and returns an observation with a
// stop(); check(obs) asserts the required behaviour: a static config error refuses to start (TypeError / RangeError /
// Error naming the input, zero sockets), and every runtime input yields a named refusal or a counted error while the
// client keeps running (a fresh, valid auction is still delivered afterwards).
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { ATLAS_PINS, REFUSAL, SUBSCRIBE_FRAME, createAtlasSvrClient, parseAtlasFrame, queryAtlasResult, startAtlasShadow } from "../../atlas_svr_client.mjs";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const CAPTURE = fs.readFileSync(path.join(HERE, "..", "fixtures", "atlas_svr_capture_2026-12-09.jsonl"), "utf8")
  .trim().split("\n").map((l) => JSON.parse(l));
export const ACK = CAPTURE.find((c) => JSON.parse(c.raw).id === 1);
export const SUB = JSON.parse(ACK.raw).result;
const NOTES = CAPTURE.filter((c) => JSON.parse(c.raw).method === "solver_subscription");
const chainOf = (c) => Number(BigInt(JSON.parse(c.raw).params.result.partial_user_operation.chainId));
export const BASE = NOTES.filter((c) => chainOf(c) === 8453);
export const FOREIGN = NOTES.filter((c) => !ATLAS_PINS[chainOf(c)]);
export const tick = (ms = 5) => new Promise((r) => setTimeout(r, ms));
const waitFor = async (fn, ms = 3_000) => { const end = Date.now() + ms; while (!fn() && Date.now() < end) await tick(5); return fn(); };
export const uuid = (n) => `${n.toString(16).padStart(8, "0")}-0000-4000-8000-000000000000`;
/** A captured Base auction with a fresh id (and optional deadline bump). */
export function baseAuction(n, sub = SUB) {
  const m = JSON.parse(BASE[0].raw);
  m.params.result.auction_id = uuid(n); m.params.subscription = sub;
  return JSON.stringify(m);
}
const ackFor = (id) => JSON.stringify({ jsonrpc: "2.0", id: 1, result: id });
const SUB2 = "11111111-2222-4333-8444-555555555555";

/** A fake WebSocket class with its own registry and failure switches (per row: rows never share a class). */
export function fakeWs() {
  class W {
    static all = [];
    static ctorThrows = 0; // the next N constructions throw W.ctorError
    static ctorError = new Error("ctor");
    static frozenNext = 0; // the next N constructions return a frozen object (handler setup throws)
    static sendThrows = false;
    static closeThrows = false;
    static terminateThrows = false;
    static withTerminate = false;
    constructor(url) {
      if (W.ctorThrows > 0) { W.ctorThrows--; throw W.ctorError; }
      if (W.frozenNext > 0) { W.frozenNext--; const f = Object.freeze({ frozen: true }); W.all.push(f); return f; }
      this.url = url; this.sent = []; this.closed = false; this.closeCalls = 0; W.all.push(this);
      if (W.withTerminate) this.terminate = () => { if (W.terminateThrows) throw new Error("terminate"); this.terminated = true; };
    }
    send(x) { if (W.sendThrows) throw new Error("send"); this.sent.push(x); }
    close() {
      this.closeCalls++;
      if (W.closeThrows) throw new Error("close");
      if (this.closed) return; this.closed = true; queueMicrotask(() => this.onclose?.({ code: 1000 }));
    }
    open() { this.onopen?.(); }
    msg(data) { this.onmessage?.({ data }); }
    event(ev) { this.onmessage?.(ev); }
  }
  return W;
}

/** A client on a fake socket and a fake clock, subscribed. */
function harness(opts = {}, W = fakeWs()) {
  let t = 1_000_000;
  const got = []; const refused = [];
  const c = createAtlasSvrClient({ WebSocketImpl: W, now: () => t, reconnectDelayMs: 1, maxReconnectDelayMs: 2, closeGraceMs: 10,
    onAuction: (a) => got.push(a.auctionId), onRefusal: (r) => refused.push(r.code), ...opts });
  const h = { c, W, got, refused, sub: null, adv: (ms) => { t += ms; }, stop: () => c.close() };
  /** Opens + acks the newest socket (callers first wait for the reconnect they expect). */
  h.subscribe = async (sub = SUB) => {
    assert.ok(await waitFor(() => W.all.length > 0 && !W.all.at(-1).frozen), "a usable socket exists");
    const s = W.all.at(-1); s.open(); s.msg(ackFor(sub)); h.sub = sub; return s;
  };
  return h;
}
/** The client keeps running: after the bad input, a fresh valid auction on a (re)subscribed socket is delivered. */
async function stillDelivers(h, n = 900) {
  if (!h.c.stats().subscribed) await h.subscribe(h.sub === SUB2 ? SUB : SUB2);
  const before = h.c.stats().auctions;
  h.W.all.at(-1).msg(baseAuction(n, h.sub));
  return h.c.stats().auctions === before + 1;
}

const rows = [];
const row = (group, input, value, expect, run, check) => rows.push({ name: `${group} | ${input} | ${value}`, group, input, value, expect, run, check });

// ---------------------------------------------------------------------------------------------------------------------
// 1. Static config (constructor options): refuse to start with a named TypeError / RangeError, zero sockets.
const BAD_INT = [["null", null], ["NaN", NaN], ["Infinity", Infinity], ["-Infinity", -Infinity], ["negative", -1], ["zero", 0], ["fractional", 1.5],
  ["string", "5"], ["bigint", 5n], ["boolean", true], ["object", {}], ["unsafe 2^53", 2 ** 53]];
const staticRow = (group, input, value, mk, expectName) => row(group, input, value, `throws ${expectName ?? "TypeError/RangeError"}, 0 sockets`, async () => {
  const W = fakeWs();
  let err = null;
  try { const c = mk(W); c?.close?.(); } catch (e) { err = e; }
  return { err: err && { name: err.name, message: err.message }, sockets: W.all.length, stop: () => {} };
}, (o) => {
  assert.ok(o.err, "invalid static config was accepted");
  assert.ok(["TypeError", "RangeError", "Error"].includes(o.err.name), o.err.name);
  if (expectName) assert.match(o.err.message, expectName);
  assert.equal(o.sockets, 0, "a socket was opened on a bad config");
});
for (const k of ["reconnectDelayMs", "maxReconnectDelayMs", "staleAfterMs", "maxFrameBytes", "seenCap", "latencyCap", "closeGraceMs"]) {
  for (const [label, v] of BAD_INT) staticRow("client option", k, label, (W) => createAtlasSvrClient({ WebSocketImpl: W, [k]: v }), new RegExp(k));
}
// Timer overflow (Codex R2): any delay that reaches setTimeout / setInterval must fit 2^31-1 ms, or Node fires it in 1 ms.
staticRow("timer", "reconnectDelayMs", "2^31", (W) => createAtlasSvrClient({ WebSocketImpl: W, reconnectDelayMs: 2 ** 31, maxReconnectDelayMs: 2 ** 31 }), /reconnectDelayMs/);
staticRow("timer", "maxReconnectDelayMs", "2^31", (W) => createAtlasSvrClient({ WebSocketImpl: W, maxReconnectDelayMs: 2 ** 31 }), /maxReconnectDelayMs/);
staticRow("timer", "closeGraceMs", "2^31", (W) => createAtlasSvrClient({ WebSocketImpl: W, closeGraceMs: 2 ** 31 }), /closeGraceMs/);
staticRow("timer", "maxReconnectDelayMs", "< reconnectDelayMs", (W) => createAtlasSvrClient({ WebSocketImpl: W, reconnectDelayMs: 10, maxReconnectDelayMs: 5 }), /maxReconnectDelayMs/);
staticRow("client option", "maxFrameBytes", "huge (16 MiB + 1)", (W) => createAtlasSvrClient({ WebSocketImpl: W, maxFrameBytes: 16 * 1024 * 1024 + 1 }), /maxFrameBytes/);
staticRow("client option", "seenCap", "huge (1e6 + 1)", (W) => createAtlasSvrClient({ WebSocketImpl: W, seenCap: 1_000_001 }), /seenCap/);
for (const [label, v] of [["null", null], ["number", 5], ["string", "x"], ["array", []]]) staticRow("client option", "options object", label, (W) => { void W; return createAtlasSvrClient(v); }, /options/);
staticRow("client option", "options object", "unknown key (typo headblock)", (W) => createAtlasSvrClient({ WebSocketImpl: W, headblock: () => 1 }), /unknown option headblock/);
for (const [label, v] of [["null", null], ["number", 5], ["empty", ""], ["http scheme", "http://127.0.0.1/"], ["no host", "wss://"], ["object", {}], ["symbol", Symbol("u")]]) {
  staticRow("client option", "url", label, (W) => createAtlasSvrClient({ WebSocketImpl: W, url: v }), /url/);
}
for (const [label, v] of [["null", null], ["number", 5], ["object", {}], ["string", "WebSocket"]]) staticRow("client option", "WebSocketImpl", label, () => createAtlasSvrClient({ WebSocketImpl: v }), /WebSocketImpl/);
for (const k of ["onAuction", "onRefusal", "now"]) {
  for (const [label, v] of [["null", null], ["number", 5], ["string", "f"], ["object", {}]]) staticRow("client option", k, label, (W) => createAtlasSvrClient({ WebSocketImpl: W, [k]: v }), new RegExp(k));
}
for (const [label, fn] of [["NaN", () => NaN], ["Infinity", () => Infinity], ["negative", () => -1], ["string", () => "1"], ["bigint", () => 1n],
  ["undefined", () => undefined], ["throws", () => { throw new Error("clock"); }], ["promise", () => Promise.resolve(1)]]) {
  staticRow("client option", "now() at start", label, (W) => createAtlasSvrClient({ WebSocketImpl: W, now: fn }), /now\(\)/);
}
for (const [label, v] of [["NaN", NaN], ["Infinity", Infinity], ["negative", -1], ["fractional", 1.5], ["string", "5"], ["object", {}], ["array", []],
  ["boolean", true], ["unsafe 2^53", 2 ** 53], ["negative bigint", -1n], ["bigint 2^64", 2n ** 64n], ["symbol", Symbol("h")]]) {
  staticRow("client option", "headBlock (static value)", label, (W) => createAtlasSvrClient({ WebSocketImpl: W, headBlock: v }), /headBlock/);
}
// startAtlasShadow static inputs: env, the flag, file options, the state dir. Zero sockets and (for a bad option) no files.
const shadowDir = () => fs.mkdtempSync(path.join(os.tmpdir(), "atlas-sweep-"));
for (const [label, v] of [["null", null], ["number", 5], ["array", []]]) staticRow("shadow option", "options object", label, () => startAtlasShadow(v), /options/);
staticRow("shadow option", "options object", "onAuction (owned by the logger)", (W) => startAtlasShadow({ env: { KEEPER_ATLAS_SHADOW: "1" }, WebSocketImpl: W, onAuction: () => {} }), /unknown option onAuction/);
for (const [label, v] of [["null", null], ["number", 5], ["string", "KEEPER_ATLAS_SHADOW=1"]]) staticRow("shadow option", "env", label, (W) => startAtlasShadow({ env: v, WebSocketImpl: W }), /env/);
for (const [label, v] of [["empty", ""], ["yes", "yes"], ["'1 ' (trailing space)", "1 "], ["number 1", 1], ["boolean", true], ["object", {}]]) {
  staticRow("shadow option", "KEEPER_ATLAS_SHADOW", label, (W) => startAtlasShadow({ env: { KEEPER_ATLAS_SHADOW: v }, WebSocketImpl: W }), /KEEPER_ATLAS_SHADOW must be 0 or 1/);
}
for (const k of ["maxJsonlBytes", "statusEveryMs"]) {
  for (const [label, v] of [...BAD_INT, ["over max", k === "statusEveryMs" ? 2 ** 31 : 2 ** 30 + 1]]) {
    staticRow("shadow option", k, label, (W) => startAtlasShadow({ env: { KEEPER_ATLAS_SHADOW: "1" }, stateDir: path.join(os.tmpdir(), "atlas-sweep-never"), WebSocketImpl: W, [k]: v }), new RegExp(k));
  }
}
for (const [label, v] of [["number", 5], ["object", {}], ["boolean", true]]) {
  staticRow("shadow option", "stateDir", label, (W) => startAtlasShadow({ env: { KEEPER_ATLAS_SHADOW: "1" }, stateDir: v, WebSocketImpl: W }), /stateDir/);
}
staticRow("shadow option", "env.KEEPER_STATE_DIR", "number", (W) => startAtlasShadow({ env: { KEEPER_ATLAS_SHADOW: "1", KEEPER_STATE_DIR: 5 }, WebSocketImpl: W }), /KEEPER_STATE_DIR/);
row("file I/O", "stateDir", "a regular file (Codex R1 #6: threw raw EEXIST)", "throws 'not writable', 0 sockets", async () => {
  const d = shadowDir(); const f = path.join(d, "file"); fs.writeFileSync(f, "x");
  const W = fakeWs(); let err = null;
  try { startAtlasShadow({ env: { KEEPER_ATLAS_SHADOW: "1" }, stateDir: f, WebSocketImpl: W }); } catch (e) { err = e; }
  return { err: err?.message, sockets: W.all.length, stop: () => fs.rmSync(d, { recursive: true, force: true }) };
}, (o) => { assert.match(o.err ?? "", /state dir .* is not writable/); assert.equal(o.sockets, 0); });
row("file I/O", "stateDir", "below a regular file", "throws 'not writable', 0 sockets", async () => {
  const d = shadowDir(); const f = path.join(d, "file"); fs.writeFileSync(f, "x");
  const W = fakeWs(); let err = null;
  try { startAtlasShadow({ env: { KEEPER_ATLAS_SHADOW: "1" }, stateDir: path.join(f, "sub"), WebSocketImpl: W }); } catch (e) { err = e; }
  return { err: err?.message, sockets: W.all.length, stop: () => fs.rmSync(d, { recursive: true, force: true }) };
}, (o) => { assert.match(o.err ?? "", /not writable/); assert.equal(o.sockets, 0); });
row("file I/O", "status file", "status path is a directory at start", "throws 'not writable', 0 sockets", async () => {
  const d = shadowDir(); fs.mkdirSync(path.join(d, "atlas_svr_shadow_status.json"));
  const W = fakeWs(); let err = null;
  try { startAtlasShadow({ env: { KEEPER_ATLAS_SHADOW: "1" }, stateDir: d, WebSocketImpl: W }); } catch (e) { err = e; }
  return { err: err?.message, sockets: W.all.length, stop: () => fs.rmSync(d, { recursive: true, force: true }) };
}, (o) => { assert.match(o.err ?? "", /not writable/); assert.equal(o.sockets, 0); });
row("shadow option", "client option via shadow", "reconnectDelayMs NaN", "throws before any file or socket", async () => {
  const d = path.join(os.tmpdir(), `atlas-sweep-nofile-${process.pid}-${Date.now()}`);
  const W = fakeWs(); let err = null;
  try { startAtlasShadow({ env: { KEEPER_ATLAS_SHADOW: "1" }, stateDir: d, WebSocketImpl: W, reconnectDelayMs: NaN }); } catch (e) { err = e; }
  return { err: err?.name, sockets: W.all.length, dirMade: fs.existsSync(d), stop: () => fs.rmSync(d, { recursive: true, force: true }) };
}, (o) => { assert.equal(o.err, "RangeError"); assert.equal(o.sockets, 0); assert.equal(o.dirMade, false, "a file was written before the config was checked"); });

// ---------------------------------------------------------------------------------------------------------------------
// 2. Callback return values and throws. Each behaviour is one row per callback.
const BEHAVIOURS = [
  ["NaN", "value", () => NaN], ["Infinity", "value", () => Infinity], ["-Infinity", "value", () => -Infinity], ["negative", "value", () => -1],
  ["fractional", "value", () => 1.5], ["numeric string", "value", () => "123"], ["object", "value", () => ({})], ["array", "value", () => []],
  ["boolean", "value", () => true], ["unsafe 2^53", "value", () => 2 ** 53], ["huge 1e308", "value", () => 1e308], ["negative bigint", "value", () => -1n],
  ["bigint 2^64", "value", () => 2n ** 64n], ["symbol", "value", () => Symbol("s")],
  ["throws Error", "throw", () => { throw new Error("boom"); }], ["throws non-Error", "throw", () => { throw 5; }], // eslint-disable-line no-throw-literal
  ["throwing then-getter", "throw", () => ({ get then() { throw new Error("then"); } })],
  ["then() throws", "throw", () => ({ then() { throw new Error("then()"); } })],
  ["rejecting promise", "reject", () => Promise.reject(new Error("rej"))], ["never-resolving promise", "pending", () => new Promise(() => {})],
];

// 2a. headBlock (the head provider). Codex R4->R5: NaN crashed the process via BigInt(NaN). Any bad reading is BAD_HEAD for
// a pinned AND a foreign frame, proves nothing (a stall at t=121 s still fires), and a good reading later works again.
for (const [label, , fn] of BEHAVIOURS) {
  row("callback", "headBlock()", label, "BAD_HEAD on pinned + foreign frames, liveness unchanged, recovers", async () => {
    let bad = true;
    const h = harness({ headBlock: () => (bad ? fn() : null), staleAfterMs: 120_000 });
    await h.subscribe();
    h.adv(119_000);
    for (const n of FOREIGN) h.W.all[0].msg(n.raw);
    h.W.all[0].msg(baseAuction(1));
    await tick(2);
    const during = h.c.stats();
    h.adv(2_000);
    const stall = h.c.checkStale().code;
    bad = false;
    await waitFor(() => h.W.all.length === 2);
    const recovered = await stillDelivers(h, 2);
    return { during, stall, recovered, sockets: h.W.all.length, internal: h.c.stats().internalErrors, stop: h.stop };
  }, (o) => {
    assert.equal(o.during.refusals.BAD_HEAD, FOREIGN.length + 1, "every frame refused BAD_HEAD");
    assert.equal(o.during.refusals.CHAIN_NOT_PINNED, undefined, "a foreign frame with a bad head counted as liveness");
    assert.equal(o.during.auctions, 0);
    assert.equal(o.stall, REFUSAL.STREAM_STALE, "a bad head reading masked a stall");
    assert.equal(o.recovered, true, "client stopped delivering");
    assert.equal(o.internal, 0);
  });
}
for (const [label, v] of [["undefined", undefined], ["null", null], ["0", 0], ["bigint", 1n], ["safe integer", 67_000_000]]) {
  row("callback", "headBlock()", `valid: ${label}`, "accepted (no head / head below deadline)", async () => {
    const h = harness({ headBlock: () => v });
    await h.subscribe();
    h.W.all[0].msg(baseAuction(1));
    for (const n of FOREIGN) h.W.all[0].msg(n.raw);
    return { st: h.c.stats(), stop: h.stop };
  }, (o) => { assert.equal(o.st.auctions, 1); assert.equal(o.st.refusals.CHAIN_NOT_PINNED, FOREIGN.length); assert.equal(o.st.refusals.BAD_HEAD, undefined); });
}

// 2b. onAuction: a throw / rejection is counted; delivery, dedup and the stream carry on.
for (const [label, kind, fn] of BEHAVIOURS) {
  row("callback", "onAuction()", label, kind === "throw" || kind === "reject" ? "callbackErrors.onAuction counted, keeps delivering" : "ignored, keeps delivering", async () => {
    const h = harness({ onAuction: fn });
    await h.subscribe();
    const s = h.W.all[0];
    s.msg(baseAuction(1)); s.msg(baseAuction(2)); s.msg(baseAuction(1));
    await tick(5);
    return { st: h.c.stats(), kind, stop: h.stop };
  }, (o) => {
    assert.equal(o.st.auctions, 2);
    assert.equal(o.st.refusals.DUPLICATE_AUCTION, 1, "dedup still works after a callback failure");
    assert.equal(o.st.callbackErrors.onAuction, o.kind === "throw" || o.kind === "reject" ? 2 : 0);
    assert.equal(o.st.internalErrors, 0);
  });
}

// 2c. onRefusal: same; and a throwing onRefusal inside checkStale() must not stop the stall from retiring the socket.
for (const [label, kind, fn] of BEHAVIOURS) {
  row("callback", "onRefusal()", label, "counted; stall still retires + reconnects; keeps delivering", async () => {
    const h = harness({ onRefusal: fn });
    await h.subscribe();
    const s = h.W.all[0];
    s.msg("garbage"); s.msg("{");
    h.adv(121_000);
    const stall = h.c.checkStale().code;
    await waitFor(() => h.W.all.length === 2);
    await tick(5);
    const recovered = await stillDelivers(h, 3);
    return { st: h.c.stats(), stall, sockets: h.W.all.length, recovered, kind, stop: h.stop };
  }, (o) => {
    assert.equal(o.stall, REFUSAL.STREAM_STALE);
    assert.equal(o.sockets, 2, "the stalled socket was not replaced");
    assert.equal(o.recovered, true);
    assert.equal(o.st.refusals.MALFORMED_JSON, 2);
    assert.equal(o.st.callbackErrors.onRefusal, o.kind === "throw" || o.kind === "reject" ? 3 : 0, "2 frames + 1 stall");
    assert.equal(o.st.internalErrors, 0);
  });
}

// 2d. now() after start: an unreadable clock is BAD_CLOCK (frame refused, checkStale changes nothing), then recovers.
for (const [label, , fn] of BEHAVIOURS.filter(([l]) => !["fractional", "unsafe 2^53", "huge 1e308"].includes(l)).concat([["undefined", "value", () => undefined], ["null", "value", () => null]])) {
  row("callback", "now() at run time", label, "BAD_CLOCK, no retire, recovers", async () => {
    let bad = false; let t = 1_000_000;
    const h = harness({ now: () => (bad ? fn() : t) });
    await h.subscribe();
    bad = true;
    h.W.all[0].msg(baseAuction(1));
    const stale = h.c.checkStale().code;
    await tick(2);
    const during = h.c.stats();
    bad = false; t += 1_000;
    h.W.all[0].msg(baseAuction(2));
    return { during, stale, after: h.c.stats(), sockets: h.W.all.length, stop: h.stop };
  }, (o) => {
    assert.equal(o.during.refusals.BAD_CLOCK, 2, "frame + checkStale");
    assert.equal(o.during.auctions, 0);
    assert.equal(o.stale, REFUSAL.BAD_CLOCK);
    assert.equal(o.sockets, 1, "a bad clock reading retired the socket");
    assert.equal(o.after.auctions, 1, "client stopped delivering after the clock recovered");
    assert.equal(o.after.internalErrors, 0);
  });
}

// ---------------------------------------------------------------------------------------------------------------------
// 3. WebSocket constructor / open / close / error / message events.
const wsRow = (value, expect, setup, drive, check) => row("websocket", value.split(":")[0], value, expect, async () => {
  const W = fakeWs(); setup(W);
  const h = harness({}, W);
  const extra = await drive(h, W);
  await tick(20);
  return { st: h.c.stats(), sockets: W.all.length, extra, stop: h.stop };
}, check);
for (const [label, err] of [["Error", new Error("ctor")], ["non-Error (undefined)", undefined], ["string", "x"]]) {
  wsRow(`constructor: throws ${label}`, "errors counted, backoff reconnect, then works", (W) => { W.ctorThrows = 2; W.ctorError = err; },
    async (h) => { await waitFor(() => h.W.all.length >= 1, 1_000); return stillDelivers(h, 1); },
    (o) => { assert.equal(o.st.errors, 2); assert.equal(o.extra, true); assert.equal(o.st.internalErrors, 0); });
}
wsRow("constructor: returns a frozen object (handler setup throws)", "errors counted, retired, reconnects, then works", (W) => { W.frozenNext = 1; },
  async (h) => { await waitFor(() => h.W.all.length >= 2, 1_000); return stillDelivers(h, 1); },
  (o) => { assert.ok(o.st.errors >= 1); assert.equal(o.extra, true); assert.equal(o.st.internalErrors, 0); });
wsRow("send: throws on the subscribe", "errors counted, socket retired, reconnects", (W) => { W.sendThrows = true; },
  async (h, W) => { W.all[0].open(); W.sendThrows = false; await waitFor(() => W.all.length === 2, 1_000); return stillDelivers(h, 1); },
  (o) => { assert.equal(o.st.errors, 1); assert.equal(o.sockets, 2); assert.equal(o.extra, true); assert.equal(o.st.internalErrors, 0); });
wsRow("close: throws when retired", "reconnects; socket counted unreleased after grace", (W) => { W.closeThrows = true; },
  async (h, W) => { await h.subscribe(); h.adv(121_000); h.c.checkStale(); await waitFor(() => W.all.length === 2, 1_000); W.closeThrows = false; return stillDelivers(h, 1); },
  (o) => { assert.equal(o.sockets, 2); assert.equal(o.extra, true); assert.equal(o.st.unreleased, 1); assert.equal(o.st.internalErrors, 0); });
wsRow("terminate: throws after the grace", "counted unreleased, never thrown", (W) => { W.withTerminate = true; W.terminateThrows = true; W.prototype.close = function close() { this.closeCalls++; }; },
  async (h, W) => { await h.subscribe(); h.adv(121_000); h.c.checkStale(); await waitFor(() => h.c.stats().retiring === 0 && W.all.length === 2, 1_000); return stillDelivers(h, 1); },
  (o) => { assert.equal(o.st.unreleased, 1); assert.equal(o.st.hardClosed, 0); assert.equal(o.extra, true); assert.equal(o.st.internalErrors, 0); });
wsRow("open: fired twice", "one subscribe frame per socket", () => {},
  async (h, W) => { W.all[0].open(); W.all[0].open(); return W.all[0].sent; },
  (o) => { assert.deepEqual(o.extra, [SUBSCRIBE_FRAME]); });
wsRow("close: fired twice / before open", "one reconnect", () => {},
  async (h, W) => { W.all[0].onclose?.({}); W.all[0].onclose?.(undefined); await waitFor(() => W.all.length === 2, 1_000); await tick(10); return W.all.length; },
  (o) => { assert.equal(o.extra, 2); assert.equal(o.st.closes, 2); assert.equal(o.st.internalErrors, 0); });
wsRow("error: odd arguments", "counted, socket kept", () => {},
  async (h, W) => { await h.subscribe(); for (const a of [undefined, null, 5, "x", {}, Symbol("e")]) W.all[0].onerror?.(a); return stillDelivers(h, 1); },
  (o) => { assert.equal(o.st.errors, 6); assert.equal(o.sockets, 1); assert.equal(o.extra, true); });
wsRow("events: after client close()", "ignored", () => {},
  async (h, W) => { await h.subscribe(); h.c.close(); W.all[0].msg(baseAuction(1)); W.all[0].onopen?.(); W.all[0].onerror?.(); W.all[0].onclose?.({}); await tick(10); return W.all.length; },
  (o) => { assert.equal(o.extra, 1, "reconnected after close()"); assert.equal(o.st.auctions, 0); assert.equal(o.st.internalErrors, 0); });
const EVENTS = [["undefined", () => undefined], ["null", () => null], ["number", () => 5], ["symbol", () => Symbol("m")], ["object without data", () => ({})],
  ["data getter throws", () => ({ get data() { throw new Error("data"); } })], ["has-trap throws (Proxy)", () => new Proxy({}, { has() { throw new Error("has"); } })],
  ["data: Uint8Array", () => ({ data: new Uint8Array([123]) })], ["data: Blob-like", () => ({ data: { size: 3, type: "" } })], ["data: number", () => ({ data: 1 })]];
for (const [label, mk] of EVENTS) {
  wsRow(`message event: ${label}`, "named refusal, keeps delivering", () => {},
    async (h, W) => { await h.subscribe(); W.all[0].event(mk()); return { ok: await stillDelivers(h, 1), refused: [...h.refused] }; },
    (o) => { assert.equal(o.extra.ok, true); assert.ok(o.extra.refused.length === 1 && /^(MALFORMED_ENVELOPE|MALFORMED_JSON)$/.test(o.extra.refused[0]), o.extra.refused.join()); assert.equal(o.st.internalErrors, 0); });
}

// ---------------------------------------------------------------------------------------------------------------------
// 4. Frame fields. `{"toString":1}` in a field the refusal detail prints threw TypeError out of the parser on 91e232b3.
const env = (o) => JSON.stringify({ jsonrpc: "2.0", ...o });
const notif = (result, sub = SUB) => env({ method: "solver_subscription", params: { subscription: sub, result } });
const uop = () => JSON.parse(BASE[0].raw).params.result.partial_user_operation;
const FRAMES = [
  ["method {toString:1}", env({ method: { toString: 1 } }), REFUSAL.UNKNOWN_METHOD],
  ["method array of {toString:1}", env({ method: [{ toString: 1 }] }), REFUSAL.UNKNOWN_METHOD],
  ["id {toString:1}", env({ id: { toString: 1 }, result: 5 }), REFUSAL.UNKNOWN_RESPONSE],
  ["error.code / message {toString:1}", env({ id: 1, error: { code: { toString: 1 }, message: [{ toString: 1 }] } }), REFUSAL.RPC_ERROR],
  ["subscription {toString:1}", env({ method: "solver_subscription", params: { subscription: { toString: 1 }, result: {} } }), REFUSAL.MALFORMED_ENVELOPE],
  ["__proto__ in userOp", notif({ auction_id: uuid(5), partial_user_operation: JSON.parse(`{"__proto__":{"x":1},${JSON.stringify(uop()).slice(1)}`) }), REFUSAL.UNKNOWN_FIELD],
  ["__proto__ hint (open map)", notif({ auction_id: uuid(6), partial_user_operation: { ...uop(), hints: JSON.parse(`{"__proto__":{"aggregator":1},${JSON.stringify(uop().hints).slice(1)}`) } }), "ok"],
  ["chainId 2^256-1", notif({ auction_id: uuid(7), partial_user_operation: { ...uop(), chainId: `0x${"f".repeat(64)}` } }), REFUSAL.CHAIN_NOT_PINNED],
  ["deadline 2^256-1", notif({ auction_id: uuid(8), partial_user_operation: { ...uop(), deadline: `0x${"f".repeat(64)}` } }), "ok"],
  ["quantity 65 hex digits", notif({ auction_id: uuid(9), partial_user_operation: { ...uop(), gas: `0x1${"0".repeat(64)}` } }), REFUSAL.BAD_FIELD],
  ["hints null", notif({ auction_id: uuid(10), partial_user_operation: { ...uop(), hints: null } }), REFUSAL.HINTS_MISSING],
  ["result array", notif([]), REFUSAL.MALFORMED_ENVELOPE],
  ["deep nesting (100k)", `${"[".repeat(100_000)}${"]".repeat(100_000)}`, [REFUSAL.MALFORMED_ENVELOPE, REFUSAL.MALFORMED_JSON]],
  ["deep nesting object (20k)", `{"jsonrpc":"2.0","method":"solver_subscription","params":{"subscription":"${SUB}","result":${'{"a":'.repeat(20_000)}1${"}".repeat(20_000)}}}`,
    [REFUSAL.UNKNOWN_FIELD, REFUSAL.MALFORMED_JSON]],
  ["empty string", "", REFUSAL.MALFORMED_JSON], ["JSON null", "null", REFUSAL.MALFORMED_ENVELOPE], ["JSON array", "[]", REFUSAL.MALFORMED_ENVELOPE],
  ["JSON string", '"x"', REFUSAL.MALFORMED_ENVELOPE], ["invalid UTF-8 buffer", Buffer.from([0xff, 0xfe, 0x7b]), REFUSAL.MALFORMED_JSON],
  ["oversize (maxFrameBytes + 1)", "x".repeat(262_145), REFUSAL.FRAME_TOO_LARGE],
];
for (const [label, raw, code] of FRAMES) {
  row("frame", "frame field", label, code === "ok" ? "accepted" : [code].flat().join(" or "), async () => {
    let pure; let threw = null;
    try { pure = parseAtlasFrame(raw, { subscriptionId: SUB }); } catch (e) { threw = e.name; }
    const h = harness();
    await h.subscribe();
    h.W.all[0].msg(raw);
    const recovered = await stillDelivers(h, 77);
    return { pure: pure && { ok: pure.ok, code: pure.code }, threw, st: h.c.stats(), recovered, code, stop: h.stop };
  }, (o) => {
    assert.equal(o.threw, null, "the pure parser threw");
    if (o.code === "ok") assert.equal(o.pure.ok, true); else assert.ok([o.code].flat().includes(o.pure.code), o.pure.code);
    assert.equal(o.recovered, true);
    assert.equal(o.st.internalErrors, 0);
  });
}

// ---------------------------------------------------------------------------------------------------------------------
// 5. File I/O at run time: never thrown; counted (writeErrors / droppedRecords / lastWriteError); JSONL never above its cap.
const shadowRow = (value, expect, opts, drive, check) => row("file I/O", value.split(":")[0], value, expect, async () => {
  const d = shadowDir(); const W = fakeWs();
  const s = startAtlasShadow({ env: { KEEPER_ATLAS_SHADOW: "1" }, stateDir: d, WebSocketImpl: W, statusEveryMs: 60_000, reconnectDelayMs: 1, maxReconnectDelayMs: 2, ...opts });
  const w = W.all[0]; w.open(); w.msg(ACK.raw);
  const extra = await drive({ d, s, w });
  let closeThrew = null;
  try { s.close(); } catch (e) { closeThrew = e.name; }
  let status = null;
  try { status = JSON.parse(fs.readFileSync(s.statusPath, "utf8")); } catch { /* the status file itself may be the broken input */ }
  const logSize = (() => { try { return fs.statSync(s.logPath).isFile() ? fs.statSync(s.logPath).size : null; } catch { return 0; } })();
  return { stats: s.stats(), status, closeThrew, logSize, extra, stop: () => { try { fs.rmSync(d, { recursive: true, force: true }); } catch { /* windows lock */ } } };
}, check);
shadowRow("JSONL: cap below one row (256 B, Codex R1 #4: 691-byte file)", "oversize rows dropped + counted, file never above cap", { maxJsonlBytes: 256 },
  async ({ w }) => { for (let i = 1; i <= 3; i++) w.msg(baseAuction(i)); w.msg("garbage"); },
  (o) => { assert.equal(o.closeThrew, null); assert.ok(o.logSize > 0 && o.logSize <= 256, `${o.logSize} B`); assert.equal(o.status.droppedRecords, 3, "3 auction rows > 256 B; the short refusal row fits"); assert.equal(o.stats.auctions, 3); });
shadowRow("JSONL: log path is a directory", "writeErrors + lastWriteError, keeps running", {},
  async ({ d, w }) => { fs.mkdirSync(path.join(d, "atlas_svr_shadow.jsonl")); w.msg(baseAuction(1)); w.msg(baseAuction(2)); },
  (o) => { assert.equal(o.closeThrew, null); assert.equal(o.stats.auctions, 2); assert.ok(o.status.writeErrors >= 2); assert.ok(o.status.lastWriteError); assert.equal(o.status.droppedRecords, 2); });
shadowRow("JSONL: rotation target .1 is a directory", "row dropped, active file stays <= cap", { maxJsonlBytes: 2_000 },
  async ({ d, w, s }) => { fs.mkdirSync(path.join(d, "atlas_svr_shadow.jsonl.1")); for (let i = 1; i <= 6; i++) w.msg(baseAuction(i)); return fs.statSync(s.logPath).size; },
  (o) => { assert.equal(o.closeThrew, null); assert.ok(o.extra <= 2_000, `${o.extra} B`); assert.ok(o.status.writeErrors >= 1); assert.equal(o.stats.auctions, 6); });
shadowRow("status: tmp path becomes a directory at run time", "close() does not throw, counted", {},
  async ({ d, w }) => { fs.mkdirSync(path.join(d, "atlas_svr_shadow_status.json.tmp")); w.msg(baseAuction(1)); },
  (o) => { assert.equal(o.closeThrew, null); assert.equal(o.stats.auctions, 1); });
shadowRow("state dir: deleted at run time", "writes counted, close() does not throw", {},
  async ({ d, w }) => { fs.rmSync(d, { recursive: true, force: true }); w.msg(baseAuction(1)); w.msg("garbage"); },
  (o) => { assert.equal(o.closeThrew, null); assert.equal(o.stats.auctions, 1); });

// ---------------------------------------------------------------------------------------------------------------------
// 6. Result query (read-only helper): every failure resolves to a named refusal, never a rejection; a response for another
// auction or solver is RESULT_MISMATCH (Codex R1 #5: an unrelated result returned included:true).
const Q = { auctionId: "89599d40-decb-4f1c-97bb-c3e101d790af", userOperationHash: `0x${"ab".repeat(32)}`,
  solverOperationFrom: "0x5003676390dfe662Af408Eb0bf13e182aDcaCE0a", signature: `0x${"cd".repeat(65)}` };
const reply = (r) => async () => ({ json: async () => ({ jsonrpc: "2.0", id: Q.auctionId, result: { auctionId: Q.auctionId, solverOperationFrom: Q.solverOperationFrom, result: "included", ...r } }) });
const QUERIES = [
  ["fetchImpl not a function", Q, { fetchImpl: 5 }, REFUSAL.BAD_FIELD], ["options null", Q, null, "ok-or-network"], ["options number", Q, 5, REFUSAL.BAD_FIELD],
  ["timeoutMs NaN", Q, { fetchImpl: reply({}), timeoutMs: NaN }, REFUSAL.BAD_FIELD], ["timeoutMs 2^31", Q, { fetchImpl: reply({}), timeoutMs: 2 ** 31 }, REFUSAL.BAD_FIELD],
  ["params null", null, { fetchImpl: reply({}) }, REFUSAL.MALFORMED_ENVELOPE], ["params number", 5, { fetchImpl: reply({}) }, REFUSAL.MALFORMED_ENVELOPE],
  ["fetch throws", Q, { fetchImpl: () => { throw new Error("x"); } }, REFUSAL.QUERY_FAILED],
  ["fetch rejects", Q, { fetchImpl: () => Promise.reject(new Error("x")) }, REFUSAL.QUERY_FAILED],
  ["fetch never resolves", Q, { fetchImpl: () => new Promise(() => {}), timeoutMs: 20 }, REFUSAL.QUERY_FAILED],
  ["fetch resolves null", Q, { fetchImpl: async () => null }, REFUSAL.MALFORMED_JSON],
  ["json() rejects", Q, { fetchImpl: async () => ({ json: () => Promise.reject(new SyntaxError("x")) }) }, REFUSAL.MALFORMED_JSON],
  ["json() never resolves", Q, { fetchImpl: async () => ({ json: () => new Promise(() => {}) }), timeoutMs: 20 }, REFUSAL.QUERY_FAILED],
  ["json() not an object", Q, { fetchImpl: async () => ({ json: async () => 5 }) }, REFUSAL.MALFORMED_ENVELOPE],
  ["other auction", Q, { fetchImpl: reply({ auctionId: "abcd-1234" }) }, REFUSAL.RESULT_MISMATCH],
  ["other solver", Q, { fetchImpl: reply({ solverOperationFrom: `0x${"11".repeat(20)}` }) }, REFUSAL.RESULT_MISMATCH],
  ["correlated (case-insensitive)", Q, { fetchImpl: reply({ solverOperationFrom: Q.solverOperationFrom.toLowerCase() }) }, "ok"],
];
for (const [label, params, opts, code] of QUERIES) {
  row("result query", "queryAtlasResult", label, code, async () => {
    let r; let rejected = null;
    const realFetch = globalThis.fetch;
    if (code === "ok-or-network") globalThis.fetch = reply({}); // options null -> default fetch; never hit the network
    try { r = await queryAtlasResult(params, opts); } catch (e) { rejected = e?.name ?? String(e); } finally { globalThis.fetch = realFetch; }
    return { r, rejected, code, stop: () => {} };
  }, (o) => {
    assert.equal(o.rejected, null, "queryAtlasResult rejected");
    if (o.code === "ok" || o.code === "ok-or-network") assert.equal(o.r.included, true); else assert.equal(o.r.code, o.code);
  });
}

// ---------------------------------------------------------------------------------------------------------------------
// 7. Native WebSocket on loopback (Codex R4->R5 exact case: headBlock () => NaN and a valid BNB / Monad auction).
/** A raw-TCP WebSocket peer: handshake, then sends `frames` (text) and swallows everything the client writes. */
export async function loopbackPeer(frames) {
  const net = await import("node:net");
  const crypto = await import("node:crypto");
  const conns = new Set();
  const wsFrame = (s) => {
    const p = Buffer.from(s);
    if (p.length < 126) return Buffer.concat([Buffer.from([0x81, p.length]), p]);
    if (p.length < 65_536) { const h = Buffer.alloc(4); h[0] = 0x81; h[1] = 126; h.writeUInt16BE(p.length, 2); return Buffer.concat([h, p]); }
    const h = Buffer.alloc(10); h[0] = 0x81; h[1] = 127; h.writeBigUInt64BE(BigInt(p.length), 2); return Buffer.concat([h, p]);
  };
  const server = net.createServer((sock) => {
    conns.add(sock);
    sock.on("close", () => conns.delete(sock));
    sock.on("error", () => {});
    let head = "";
    sock.on("data", (d) => {
      if (sock.upgraded) return;
      head += d.toString("latin1");
      if (!head.includes("\r\n\r\n")) return;
      const key = /sec-websocket-key: *(\S+)/i.exec(head)[1];
      const accept = crypto.createHash("sha1").update(`${key}258EAFA5-E914-47DA-95CA-C5AB0DC85B11`).digest("base64");
      sock.write(`HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: ${accept}\r\n\r\n`);
      sock.upgraded = true;
      for (const f of frames) sock.write(wsFrame(f));
    });
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  return { url: `ws://127.0.0.1:${server.address().port}/`, conns, stop: () => { for (const s of conns) s.destroy(); server.close(); } };
}
const NATIVE = typeof globalThis.WebSocket === "function";
const nativeRow = (value, expect, frames, opts, check) => row("native websocket", value.split(":")[0], value, expect, async () => {
  if (!NATIVE) return { skipped: true, stop: () => {} };
  const peer = await loopbackPeer(frames);
  const c = createAtlasSvrClient({ url: peer.url, closeGraceMs: 50, ...opts });
  const want = frames.length - 1; // every frame after the ack is counted as a refusal or an auction
  await waitFor(() => { const s = c.stats(); return s.auctions + Object.values(s.refusals).reduce((a, b) => a + b, 0) >= want; }, 5_000);
  await tick(20);
  return { st: c.stats(), stop: () => { c.close(); peer.stop(); } };
}, (o) => { if (!o.skipped) check(o.st); });
nativeRow("headBlock: () => NaN, BNB + Monad (Codex R4)", "BAD_HEAD x2, process alive", [ACK.raw, ...FOREIGN.map((n) => n.raw)], { headBlock: () => NaN },
  (st) => { assert.equal(st.refusals.BAD_HEAD, FOREIGN.length); assert.equal(st.refusals.CHAIN_NOT_PINNED, undefined); assert.equal(st.internalErrors, 0); });
nativeRow("headBlock: default (control)", "CHAIN_NOT_PINNED x2", [ACK.raw, ...FOREIGN.map((n) => n.raw)], {},
  (st) => { assert.equal(st.refusals.CHAIN_NOT_PINNED, FOREIGN.length); });
nativeRow("headBlock: throws, Base auction", "BAD_HEAD", [ACK.raw, baseAuction(1)], { headBlock: () => { throw new Error("rpc down"); } },
  (st) => { assert.equal(st.refusals.BAD_HEAD, 1); assert.equal(st.auctions, 0); });
nativeRow("headBlock: rejecting promise", "BAD_HEAD, no unhandled rejection", [ACK.raw, baseAuction(1)], { headBlock: () => Promise.reject(new Error("x")) },
  (st) => { assert.equal(st.refusals.BAD_HEAD, 1); });
nativeRow("onAuction: throws", "callbackErrors.onAuction 2", [ACK.raw, baseAuction(1), baseAuction(2)], { onAuction: () => { throw new Error("x"); } },
  (st) => { assert.equal(st.auctions, 2); assert.equal(st.callbackErrors.onAuction, 2); });
nativeRow("onRefusal: rejecting promise", "callbackErrors.onRefusal 2", [ACK.raw, "garbage", "{"], { onRefusal: () => Promise.reject(new Error("x")) },
  (st) => { assert.equal(st.refusals.MALFORMED_JSON, 2); assert.equal(st.callbackErrors.onRefusal, 2); });
nativeRow("frame: method {toString:1}", "UNKNOWN_METHOD", [ACK.raw, env({ method: { toString: 1 } })], {},
  (st) => { assert.equal(st.refusals.UNKNOWN_METHOD, 1); assert.equal(st.internalErrors, 0); });

export const SWEEP_ROWS = Object.freeze(rows);
export const rowByName = (name) => rows.find((r) => r.name === name);
