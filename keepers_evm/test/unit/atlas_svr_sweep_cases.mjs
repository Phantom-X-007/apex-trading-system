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
export const ARB = NOTES.filter((c) => chainOf(c) === 42161);
/** R7b: simulated wall clocks start at the capture's last receipt (every captured report is then minutes old, inside the
 * default 10-minute freshness bound); a 1970 or real-time clock would refuse the 2026-12-09 reports AUCTION_FUTURE / _STALE. */
export const FIX_NOW = Math.max(...CAPTURE.map((c) => c.recvMs));
/** R9: replace the signed report in BOTH places it travels (hints.rawReport and the transmitSecondary report inside
 * hints.forwardData), so the frame still decodes and stays self-consistent. `fn(reportHex)` -> new report hex (no 0x). */
export function withReport(hints, fn) {
  const old = hints.rawReport.slice(2).toLowerCase();
  const next = fn(old);
  const fd = hints.forwardData.toLowerCase();
  assert.equal(fd.split(old).length, 2, "the report occurs exactly once inside forwardData");
  hints.rawReport = `0x${next}`; hints.forwardData = fd.replace(old, next);
  return hints;
}
/** A frame with word 0 of the report (the observation timestamp, unix seconds) replaced by `sec`, in rawReport and forwardData. */
export function withReportTs(raw, sec) {
  const m = JSON.parse(raw);
  withReport(m.params.result.partial_user_operation.hints, (r) => `${BigInt(sec).toString(16).padStart(64, "0")}${r.slice(64)}`);
  return JSON.stringify(m);
}
export const FOREIGN = NOTES.filter((c) => !ATLAS_PINS[chainOf(c)]);
export const tick = (ms = 5) => new Promise((r) => setTimeout(r, ms));
const waitFor = async (fn, ms = 3_000) => { const end = Date.now() + ms; while (!fn() && Date.now() < end) await tick(5); return fn(); };
export const uuid = (n) => `${n.toString(16).padStart(8, "0")}-0000-4000-8000-000000000000`;
/** A captured Base auction with a fresh id (and optional deadline bump). */
export function baseAuction(n, sub = SUB, reportSec = null) {
  const m = JSON.parse(BASE[0].raw);
  m.params.result.auction_id = uuid(n); m.params.subscription = sub;
  return reportSec === null ? JSON.stringify(m) : withReportTs(JSON.stringify(m), reportSec);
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

/** Per-row control: stop hooks run inside the row's stop() (after the client is closed), for "rejects after stop()" inputs. */
const control = () => { const hooks = []; return { onStop: (f) => hooks.push(f), runStop: () => { for (const f of hooks.splice(0)) f(); } }; };

/** A client on a fake socket and a fake clock (wall `now` and `monotonicNow` both read the simulated time), subscribed.
 * opts may be a function of the control object (adapter-shape rows build adapters that hook stop()). */
function harness(opts = {}, W = fakeWs()) {
  let t = FIX_NOW;
  const got = []; const refused = [];
  const ctl = control();
  const o = typeof opts === "function" ? opts(ctl, () => t) : opts;
  const c = createAtlasSvrClient({ WebSocketImpl: W, now: () => t, monotonicNow: () => t, reconnectDelayMs: 1, maxReconnectDelayMs: 2, closeGraceMs: 10,
    onAuction: (a) => got.push(a.auctionId), onRefusal: (r) => refused.push(r.code), ...o });
  const h = { c, W, got, refused, sub: null, ctl, adv: (ms) => { t += ms; }, stop: () => { c.close(); ctl.runStop(); } };
  /** Opens + acks the newest socket (callers first wait for the reconnect they expect). */
  h.subscribe = async (sub = SUB) => {
    assert.ok(await waitFor(() => W.all.length > 0 && !W.all.at(-1).frozen), "a usable socket exists");
    const s = W.all.at(-1); s.open(); s.msg(ackFor(sub)); h.sub = sub; return s;
  };
  return h;
}
/** The client keeps running: after the bad input, a fresh valid auction on a (re)subscribed socket is delivered (its report
 * is stamped 12 s behind the client's own wall high-water mark, so a row that moved the simulated wall clock still tests delivery). */
async function stillDelivers(h, n = 900) {
  if (!h.c.stats().subscribed) await h.subscribe(h.sub === SUB2 ? SUB : SUB2);
  const before = h.c.stats().auctions;
  h.W.all.at(-1).msg(baseAuction(n, h.sub, Math.floor(h.c.stats().wallHighMs / 1_000) - 12));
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
for (const k of ["reconnectDelayMs", "maxReconnectDelayMs", "staleAfterMs", "maxFrameBytes", "seenCap", "latencyCap", "closeGraceMs", "checkIntervalMs",
  "maxReportAgeMs", "maxReportSkewMs", "dedupWindowMs"]) {
  for (const [label, v] of BAD_INT) staticRow("client option", k, label, (W) => createAtlasSvrClient({ WebSocketImpl: W, [k]: v }), new RegExp(k));
}
// Timer overflow (Codex R2): any delay that reaches setTimeout / setInterval must fit 2^31-1 ms, or Node fires it in 1 ms.
staticRow("timer", "reconnectDelayMs", "2^31", (W) => createAtlasSvrClient({ WebSocketImpl: W, reconnectDelayMs: 2 ** 31, maxReconnectDelayMs: 2 ** 31 }), /reconnectDelayMs/);
staticRow("timer", "maxReconnectDelayMs", "2^31", (W) => createAtlasSvrClient({ WebSocketImpl: W, maxReconnectDelayMs: 2 ** 31 }), /maxReconnectDelayMs/);
staticRow("timer", "checkIntervalMs", "2^31", (W) => createAtlasSvrClient({ WebSocketImpl: W, checkIntervalMs: 2 ** 31 }), /checkIntervalMs/);
staticRow("timer", "closeGraceMs", "2^31", (W) => createAtlasSvrClient({ WebSocketImpl: W, closeGraceMs: 2 ** 31 }), /closeGraceMs/);
staticRow("timer", "maxReconnectDelayMs", "< reconnectDelayMs", (W) => createAtlasSvrClient({ WebSocketImpl: W, reconnectDelayMs: 10, maxReconnectDelayMs: 5 }), /maxReconnectDelayMs/);
staticRow("client option", "maxFrameBytes", "huge (16 MiB + 1)", (W) => createAtlasSvrClient({ WebSocketImpl: W, maxFrameBytes: 16 * 1024 * 1024 + 1 }), /maxFrameBytes/);
staticRow("client option", "seenCap", "huge (1e6 + 1)", (W) => createAtlasSvrClient({ WebSocketImpl: W, seenCap: 1_000_001 }), /seenCap/);
// R7b rule D: the window must cover the freshness bound, or an evicted id could come back with its old, still-fresh report.
staticRow("client option", "dedupWindowMs", "< maxReportAgeMs", (W) => createAtlasSvrClient({ WebSocketImpl: W, maxReportAgeMs: 600_000, dedupWindowMs: 599_999 }), /dedupWindowMs/);
staticRow("client option", "maxReportAgeMs", "huge (1 day + 1)", (W) => createAtlasSvrClient({ WebSocketImpl: W, maxReportAgeMs: 86_400_001 }), /maxReportAgeMs/);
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

// 2d. now() after start: an unreadable clock is BAD_CLOCK (frame refused, checkStale changes nothing), then recovers. R7b: the
// auction itself is AUCTION_CLOCK_UNAVAILABLE (no wall time to judge its report age against: never accepted).
for (const [label, , fn] of BEHAVIOURS.filter(([l]) => !["fractional", "unsafe 2^53", "huge 1e308"].includes(l)).concat([["undefined", "value", () => undefined], ["null", "value", () => null]])) {
  row("callback", "now() at run time", label, "BAD_CLOCK, no retire, recovers", async () => {
    let bad = false; let t = FIX_NOW;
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
    assert.equal(o.during.refusals.AUCTION_CLOCK_UNAVAILABLE, 1);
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
  ["error.code / message {toString:1}", env({ id: 1, error: { code: { toString: 1 }, message: [{ toString: 1 }] } }), REFUSAL.MALFORMED_ENVELOPE], // R9: not a JSON-RPC error object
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
  const s = startAtlasShadow({ env: { KEEPER_ATLAS_SHADOW: "1" }, stateDir: d, WebSocketImpl: W, statusEveryMs: 60_000, reconnectDelayMs: 1, maxReconnectDelayMs: 2, now: () => FIX_NOW, ...opts });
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
  const c = createAtlasSvrClient({ url: peer.url, closeGraceMs: 50, now: () => FIX_NOW, ...opts });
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

// ---------------------------------------------------------------------------------------------------------------------
// 8. R6 (Codex REQUEST_CHANGES at 43aadcf0). WHY sections 2-7 missed Codex's two cases: they fed each adapter ONE bad value,
// synchronously, at one moment. (a) A thenable was modelled only by what its `then` does synchronously (getter throws, body
// throws) — never by what `then` RETURNS, nor by a rejection arriving later or after stop(); R5's helper was written to that
// model and dropped the return value of `then`, so an async `then` that throws ended the process. (b) Clocks were fed single
// bad readings (NaN, throw) with time otherwise moving forward; no row produced a SEQUENCE whose readings are each valid but
// go backwards, so "elapsed = difference of two finite wall readings" was never tested against a rollback.
// The generator below therefore has two new dimensions, crossed with every input of that kind:
//   ADAPTER_SHAPES x ADAPTERS: how a value comes back (sync value / throw, promise resolve / reject / reject after a delay /
//     reject after stop() / never settles, and the thenable variants) x every callback or adapter the module calls.
//   TIME_SEQUENCES x CLOCKS: forward, equal, backwards small / large / huge, far forward, forward-then-back, alternating, and
//     NaN / throw / async readings mid-sequence x both clocks (wall `now`, `monotonicNow`).
const rejectIn = (ms, why = "late") => new Promise((_, rej) => setTimeout(() => rej(new Error(why)), ms));
const rejectAfterStop = (ctl) => new Promise((_, rej) => ctl.onStop(() => setTimeout(() => rej(new Error("after stop")), 2)));
/** cls: ok (sync good value), async-ok (resolves to the good value later), err (fails before the row observes: counted),
 * pending (never settles), late (rejects only after stop(): must not end the process, nothing to count before). */
export const ADAPTER_SHAPES = Object.freeze([
  ["sync value", "ok", (ok) => () => ok],
  ["sync throw", "err", () => () => { throw new Error("sync"); }],
  ["promise resolves", "async-ok", (ok) => () => Promise.resolve(ok)],
  ["promise rejects", "err", () => () => Promise.reject(new Error("rej"))],
  ["promise rejects after 15 ms", "err", () => () => rejectIn(15)],
  ["promise rejects after stop()", "late", (ok, ctl) => () => rejectAfterStop(ctl)],
  ["promise never settles", "pending", () => () => new Promise(() => {})],
  ["native subclass promise rejects", "err", () => () => { class P extends Promise {} return P.reject(new Error("sub")); }],
  ["native promise rejects, own then() ignores handlers", "err", () => () => { const p = Promise.reject(new Error("own then")); p.then = () => {}; return p; }],
  ["thenable resolves", "async-ok", (ok) => () => ({ then(res) { res(ok); } })],
  ["thenable rejects via onRejected", "err", () => () => ({ then(_res, rej) { rej(new Error("t")); } })],
  ["thenable: then getter throws", "err", () => () => ({ get then() { throw new Error("getter"); } })],
  ["thenable: then() throws", "err", () => () => ({ then() { throw new Error("then()"); } })],
  ["thenable: async then() throws (Codex R5 P2)", "err", () => () => ({ async then() { throw new Error("async then"); } })],
  ["thenable: then() returns a promise rejecting after 15 ms", "err", () => () => ({ then() { return rejectIn(15); } })],
  ["thenable: then() returns a promise rejecting after stop()", "late", (ok, ctl) => () => ({ then() { return rejectAfterStop(ctl); } })],
  ["thenable: then() returns itself, never settles", "pending", () => () => { const t = { then() { return t; } }; return t; }],
  ["thenable resolves to a thenable whose async then() throws", "err", () => () => ({ then(res) { res({ async then() { throw new Error("nested"); } }); } })],
  // R7 rule C: a then() that calls its callbacks AGAIN (sync or later) with a rejected promise. Only the first call counts;
  // every value handed over on any call gets a rejection handler.
  ["thenable: resolves, then 15 ms later resolves again with a rejected promise (Codex R6 P2)", "async-ok",
    (ok) => () => ({ async then(res) { res(ok); await tick(15); res(Promise.reject(new Error("late"))); } })],
  ["thenable: resolves, then synchronously rejects with a rejected promise", "async-ok",
    (ok) => () => ({ then(res, rej) { res(ok); rej(Promise.reject(new Error("second"))); } })],
  ["thenable: rejects, then 15 ms later resolves with a rejected promise", "err",
    () => () => ({ async then(_res, rej) { rej(new Error("first")); await tick(15); _res(Promise.reject(new Error("late"))); } })],
  ["thenable: rejects with a rejected promise as the reason", "err", () => () => ({ then(_res, rej) { rej(Promise.reject(new Error("reason"))); } })],
  ["thenable: resolves with a rejected promise three times", "err",
    () => () => ({ then(res) { for (let i = 0; i < 3; i++) res(Promise.reject(new Error(`r${i}`))); } })],
].map(([label, cls, make]) => Object.freeze({ label, cls, make })));

const adapterRows = [];
const shapeRow = (input, shape, expect, run, check) => { adapterRows.push(`${input} | ${shape.label}`); row("adapter shape", input, shape.label, expect, run, check); };
const failsBeforeObserve = (s) => s.cls === "err";

for (const s of ADAPTER_SHAPES) {
  // headBlock(): only a synchronous integer / null is a head; every other shape is BAD_HEAD, proves nothing, then recovers.
  shapeRow("headBlock()", s, s.cls === "ok" ? "accepted" : "BAD_HEAD on pinned + foreign, stall still fires, recovers", async () => {
    const state = { bad: true };
    const h = harness((ctl) => { const p = s.make(null, ctl); return { headBlock: () => (state.bad ? p() : null), staleAfterMs: 120_000 }; });
    await h.subscribe();
    h.adv(119_000);
    for (const n of FOREIGN) h.W.all[0].msg(n.raw);
    h.W.all[0].msg(baseAuction(1));
    await tick(30); // delayed rejections land while the client runs
    const during = h.c.stats();
    h.adv(2_000);
    const stall = h.c.checkStale().code;
    state.bad = false;
    await waitFor(() => h.W.all.length === 2);
    const recovered = await stillDelivers(h, 2);
    return { during, stall, recovered, ok: s.cls === "ok", stop: h.stop };
  }, (o) => {
    if (o.ok) { assert.equal(o.during.auctions, 1); assert.equal(o.during.refusals.BAD_HEAD, undefined); }
    else {
      assert.equal(o.during.refusals.BAD_HEAD, FOREIGN.length + 1, "every frame refused BAD_HEAD");
      assert.equal(o.during.refusals.CHAIN_NOT_PINNED, undefined);
      assert.equal(o.during.auctions, 0);
      assert.equal(o.stall, REFUSAL.STREAM_STALE, "a bad head masked a stall");
    }
    assert.equal(o.recovered, true);
    assert.equal(o.during.internalErrors, 0);
  });
  // onAuction() / onRefusal(): a failure (now, later, through then()'s return value) is counted once per call, never thrown.
  shapeRow("onAuction()", s, failsBeforeObserve(s) ? "callbackErrors.onAuction 2, keeps delivering" : "not counted, keeps delivering", async () => {
    const h = harness((ctl) => ({ onAuction: s.make(undefined, ctl) }));
    await h.subscribe();
    const w = h.W.all[0];
    w.msg(baseAuction(1)); w.msg(baseAuction(2)); w.msg(baseAuction(1));
    await tick(30);
    return { st: h.c.stats(), fails: failsBeforeObserve(s), stop: h.stop };
  }, (o) => {
    assert.equal(o.st.auctions, 2);
    assert.equal(o.st.refusals.DUPLICATE_AUCTION, 1);
    assert.equal(o.st.callbackErrors.onAuction, o.fails ? 2 : 0);
    assert.equal(o.st.internalErrors, 0);
  });
  shapeRow("onRefusal()", s, failsBeforeObserve(s) ? "callbackErrors.onRefusal 3, stall retires, recovers" : "not counted, stall retires, recovers", async () => {
    const h = harness((ctl) => ({ onRefusal: s.make(undefined, ctl) }));
    await h.subscribe();
    h.W.all[0].msg("garbage"); h.W.all[0].msg("{");
    h.adv(121_000);
    const stall = h.c.checkStale().code;
    await waitFor(() => h.W.all.length === 2);
    await tick(30);
    const recovered = await stillDelivers(h, 3);
    return { st: h.c.stats(), stall, recovered, fails: failsBeforeObserve(s), stop: h.stop };
  }, (o) => {
    assert.equal(o.stall, REFUSAL.STREAM_STALE);
    assert.equal(o.recovered, true);
    assert.equal(o.st.callbackErrors.onRefusal, o.fails ? 3 : 0, "2 frames + 1 stall");
    assert.equal(o.st.internalErrors, 0);
  });
  // Clocks at start: only a synchronous valid reading starts the client.
  for (const k of ["now", "monotonicNow"]) {
    shapeRow(`${k}() at start`, s, s.cls === "ok" ? "starts" : `throws naming ${k}(), 0 sockets`, async () => {
      const W = fakeWs(); const ctl = control(); let err = null; let c = null;
      try { c = createAtlasSvrClient({ WebSocketImpl: W, [k]: s.make(1_000_000, ctl) }); } catch (e) { err = e; }
      return { err: err && { name: err.name, message: err.message }, sockets: W.all.length, ok: s.cls === "ok", k, stop: () => { c?.close(); ctl.runStop(); } };
    }, (o) => {
      if (o.ok) { assert.equal(o.err, null); assert.equal(o.sockets, 1); return; }
      assert.equal(o.err?.name, "RangeError");
      assert.match(o.err.message, new RegExp(`${o.k}\\(\\)`));
      assert.equal(o.sockets, 0);
    });
  }
  // Wall clock at run time: a bad reading refuses that frame (cannot stamp it) and is BAD_CLOCK, never retires, and cannot
  // mask a stall (elapsed time is monotonic): 121 s later the silent socket is STREAM_STALE while the wall clock is still bad.
  shapeRow("now() at run time", s, s.cls === "ok" ? "accepted" : "BAD_CLOCK, frame refused, stall still detected, recovers", async () => {
    const state = { bad: false };
    const h = harness((ctl, sim) => { const p = s.make(null, ctl); return { now: () => (state.bad ? p() ?? sim() : sim()) }; });
    await h.subscribe();
    state.bad = true;
    h.W.all[0].msg(baseAuction(1));
    const first = h.c.checkStale().code;
    await tick(30);
    const during = h.c.stats();
    h.adv(121_000);
    const stall = h.c.checkStale().code;
    state.bad = false;
    await waitFor(() => h.W.all.length === 2);
    const recovered = await stillDelivers(h, 2);
    return { during, first, stall, recovered, ok: s.cls === "ok", st: h.c.stats(), stop: h.stop };
  }, (o) => {
    assert.equal(o.stall, REFUSAL.STREAM_STALE, "a bad wall clock masked a stall");
    if (o.ok) { assert.equal(o.during.auctions, 1); assert.equal(o.first, undefined, "checkStale was not OK"); assert.equal(o.during.refusals.BAD_CLOCK, undefined); }
    else {
      assert.equal(o.during.auctions, 0); assert.equal(o.first, REFUSAL.BAD_CLOCK); assert.equal(o.during.refusals.BAD_CLOCK, 2, "frame + checkStale");
      assert.equal(o.during.refusals.AUCTION_CLOCK_UNAVAILABLE, 1, "R7b: an auction with no trustworthy wall time is refused by name, never accepted");
    }
    assert.equal(o.recovered, true);
    assert.equal(o.st.internalErrors, 0);
  });
  // Monotonic clock at run time: a bad reading is BAD_CLOCK and changes nothing (no retire); the next good reading adds the
  // whole gap, so the stall is detected at the first good check after the threshold.
  shapeRow("monotonicNow() at run time", s, s.cls === "ok" ? "accepted" : "BAD_CLOCK, no retire, next good reading detects the stall", async () => {
    const state = { bad: false };
    const h = harness((ctl, sim) => { const p = s.make(null, ctl); return { monotonicNow: () => (state.bad ? p() ?? sim() : sim()) }; });
    await h.subscribe();
    state.bad = true;
    h.W.all[0].msg(baseAuction(1));
    h.adv(121_000);
    const masked = h.c.checkStale().code;
    await tick(30);
    const during = h.c.stats();
    state.bad = false;
    const stall = h.c.checkStale().code;
    await waitFor(() => h.W.all.length === 2);
    const recovered = await stillDelivers(h, 2);
    return { during, masked, stall, recovered, ok: s.cls === "ok", st: h.c.stats(), stop: h.stop };
  }, (o) => {
    if (o.ok) { assert.equal(o.during.auctions, 1); assert.equal(o.masked, REFUSAL.STREAM_STALE); }
    else {
      assert.equal(o.during.auctions, 0);
      assert.equal(o.masked, REFUSAL.BAD_CLOCK);
      assert.equal(o.during.refusals.BAD_CLOCK, 2, "frame + checkStale");
      assert.equal(o.during.retiring + o.during.closes, 0, "an unreadable clock retired the socket");
      assert.equal(o.stall, REFUSAL.STREAM_STALE, "the next good reading did not add the gap");
    }
    assert.equal(o.recovered, true);
    assert.equal(o.st.internalErrors, 0);
  });
  // Result query: fetchImpl() and the response's json(). Always resolves; success only from a good, correlated response.
  for (const k of ["fetchImpl()", "json()"]) {
    shapeRow(`queryAtlasResult ${k}`, s, ["ok", "async-ok"].includes(s.cls) ? "included" : s.cls === "err" ? (k === "json()" ? "MALFORMED_JSON" : "QUERY_FAILED") : "QUERY_FAILED (timeout)", async () => {
      const ctl = control();
      const body = { jsonrpc: "2.0", id: Q.auctionId, result: { auctionId: Q.auctionId, solverOperationFrom: Q.solverOperationFrom, result: "included" } };
      const fetchImpl = k === "fetchImpl()" ? s.make({ json: async () => body }, ctl) : async () => ({ json: s.make(body, ctl) });
      let r; let rejected = null;
      try { r = await queryAtlasResult(Q, { fetchImpl, timeoutMs: 60 }); } catch (e) { rejected = e?.name ?? String(e); }
      return { r, rejected, cls: s.cls, k, stop: () => ctl.runStop() };
    }, (o) => {
      assert.equal(o.rejected, null, "queryAtlasResult rejected");
      if (["ok", "async-ok"].includes(o.cls)) assert.equal(o.r.included, true);
      else if (o.cls === "err") assert.equal(o.r.code, o.k === "json()" ? REFUSAL.MALFORMED_JSON : REFUSAL.QUERY_FAILED);
      else assert.deepEqual([o.r.code, o.r.detail], [REFUSAL.QUERY_FAILED, "timeout"]);
    });
  }
}
export const ADAPTERS = Object.freeze(["headBlock()", "onAuction()", "onRefusal()", "now() at start", "monotonicNow() at start", "now() at run time",
  "monotonicNow() at run time", "queryAtlasResult fetchImpl()", "queryAtlasResult json()"]);
export const ADAPTER_ROWS = Object.freeze(adapterRows);

// 9. Clock SEQUENCES. A silent, subscribed socket; checkStale() every CHECK ms of simulated time (the shadow status timer);
// one clock follows the sequence from X = 30 s on, the other reads the true simulated time. Required:
//   wall `now`: the sequence cannot change detection at all: STREAM_STALE at exactly BASELINE (the first check > 120 s);
//   monotonicNow (R7 rule B): the silent socket is retired by BASELINE = threshold + one check interval, whatever the
//   readings; never earlier unless the clock jumped forward, stepped back transiently or faulted CLOCK_FAULT_AFTER times in
//   a row (all fail closed). (R6 allowed BASELINE + CHECK and Codex R6 showed 140 s; R7 measures the retire, not just
//   STREAM_STALE, because a CLOCK_FAULT retires the socket too.)
// BAD_CLOCK is counted iff the sequence has an unreadable or backward reading. Then the replacement socket delivers.
const B = FIX_NOW; const X = 30_000; const CHECK = 5_000; const THRESHOLD = 120_000;
const BASELINE = (Math.floor(THRESHOLD / CHECK) + 1) * CHECK; // 125 s
const inStep = (s) => s >= X && s < X + CHECK; // the one check interval a transient disturbance lasts
export const TIME_SEQUENCES = Object.freeze([
  // label, reading(s) -> value (or throws / async), bad (BAD_CLOCK expected), early (monotonic may detect before BASELINE)
  ["forward (control)", (s) => B + s, false, false],
  ["equal: paused one check interval", (s) => B + (s < X ? s : inStep(s) ? X - CHECK : s - CHECK), false, false],
  ["backwards small (1 ms) once", (s) => B + (s < X ? s : s - 1), false, false],
  // A transient back step that returns over-counts by its size (the clock is re-baselined at the low reading): early = fail closed.
  ["backwards 1 ms between two reads, then back on time", (s) => B + (s < X ? s : inStep(s) ? X - CHECK - 1 : s), true, true],
  ["backwards 120 s once (Codex R5 P2)", (s) => B + (s < X ? s : s - 120_000), true, false],
  ["backwards huge (to ~0) once", (s) => (s < X ? B + s : s - X), true, false],
  ["jump far forward (+1e9 ms) and stay", (s) => B + (s < X ? s : s + 1e9), false, true],
  ["jump far forward then back", (s) => B + (inStep(s) ? s + 1e9 : s), true, true],
  ["alternating back 10 s / forward each check", (s) => B + (s < X ? s : s - (((s - X) / CHECK) % 2 === 0 ? 10_000 : 0)), true, true],
  ["NaN mid-sequence", (s) => (inStep(s) ? NaN : B + s), true, false],
  ["throws mid-sequence", (s) => { if (inStep(s)) throw new Error("clock"); return B + s; }, true, false],
  ["async then() throws mid-sequence", (s) => (inStep(s) ? { async then() { throw new Error("async clock"); } } : B + s), true, false],
  ["promise rejecting after 15 ms mid-sequence", (s) => (inStep(s) ? rejectIn(15) : B + s), true, false],
  // R7 (Codex R6 P2 #2): repeated faults. Each must count as a full check interval, never zero.
  ["three persistent 10 s back steps at 30 / 60 / 90 s (Codex R6 P2)", (s) => B + s - 10_000 * [30_000, 60_000, 90_000].filter((x) => s >= x).length, true, false],
  ["NaN at 125 / 130 / 135 s (Codex R6 P2)", (s) => ([125_000, 130_000, 135_000].includes(s) ? NaN : B + s), true, false],
  ["NaN at 30 / 35 / 40 s: CLOCK_FAULT retires at 40 s", (s) => ([30_000, 35_000, 40_000].includes(s) ? NaN : B + s), true, "fault"],
  ["back 1 s at 30 / 35 / 40 s, then on time (shifted)", (s) => B + (s < X ? s : s <= X + 2 * CHECK ? X - CHECK - 1_000 * ((s - X) / CHECK + 1) : s - 23_000), true, "fault"],
  ["throws at 30 / 35 / 40 s: CLOCK_FAULT retires at 40 s", (s) => { if ([30_000, 35_000, 40_000].includes(s)) throw new Error("clock"); return B + s; }, true, "fault"],
  ["string, async then() and rejected promise at 30 / 35 / 40 s: CLOCK_FAULT", (s) => (s === 30_000 ? "30000" : s === 35_000 ? { async then() { throw new Error("c"); } } : s === 40_000 ? rejectIn(5) : B + s), true, "fault"],
  ["frozen from 30 s (valid but never advances)", (s) => B + Math.min(s, X), false, false],
  ["crawls 1 ms per check from 30 s", (s) => B + (s < X ? s : X + (s - X) / CHECK), false, false],
].map(([label, read, bad, early]) => Object.freeze({ label, read, bad, early })));
export const CLOCKS = Object.freeze(["now", "monotonicNow"]);
for (const clock of CLOCKS) {
  for (const q of TIME_SEQUENCES) {
    const wall = clock === "now";
    row("time sequence", `${clock}()`, q.label, wall ? `STREAM_STALE at exactly ${BASELINE} ms` : `silent socket retired by ${BASELINE} ms`, async () => {
      let s = 0;
      const h = harness({ staleAfterMs: THRESHOLD, checkIntervalMs: CHECK, now: () => (wall ? q.read(s) : B + s), monotonicNow: () => (wall ? B + s : q.read(s)) });
      const first = await h.subscribe();
      let firstStale = null; let firstRetire = null;
      for (s = CHECK; s <= 400_000 && firstRetire === null; s += CHECK) {
        if (h.c.checkStale().code === REFUSAL.STREAM_STALE && firstStale === null) firstStale = s;
        if (first.closeCalls > 0) firstRetire = s;
      }
      s += 4 * CHECK; // recovery happens after any fault window of the sequence
      await tick(30);
      await waitFor(() => h.W.all.length >= 2);
      const recovered = await stillDelivers(h, 4);
      const badClock = h.c.stats().refusals.BAD_CLOCK ?? 0; // after recovery: a "then back" step can land on the new ack
      return { firstStale, firstRetire, badClock, recovered, wall, q, st: h.c.stats(), stop: h.stop };
    }, (o) => {
      assert.ok(o.firstRetire !== null, "the silent socket was never retired");
      if (o.wall) assert.equal(o.firstStale, BASELINE, "the wall clock changed stall detection");
      else {
        assert.ok(o.firstRetire <= BASELINE, `retired at ${o.firstRetire} ms > ${BASELINE} (threshold + one check interval)`);
        if (!o.q.early) assert.ok(o.firstRetire >= BASELINE, `retired early at ${o.firstRetire} ms`);
        if (o.q.early === "fault") assert.ok((o.st.refusals.CLOCK_FAULT ?? 0) >= 1, "consecutive bad readings did not raise CLOCK_FAULT");
        else assert.equal(o.st.refusals.CLOCK_FAULT, undefined, "CLOCK_FAULT without consecutive bad readings");
      }
      if (o.q.bad) assert.ok(o.badClock > 0, "a bad / backward reading was not BAD_CLOCK"); else assert.equal(o.badClock, 0);
      assert.equal(o.recovered, true);
      assert.equal(o.st.internalErrors, 0);
    });
  }
}

// Codex R5 P2 exactly: the wall clock steps back 120 s right after the subscription is live; checks at 121 / 239 / 241 s.
// 43aadcf0 returned OK, OK, STREAM_STALE (detected at 241 s); required: STREAM_STALE from 121 s.
row("time sequence", "now()", "Codex R5 exact: back 120 s after subscribe, checks at 121 / 239 / 241 s", "STREAM_STALE at 121 s", async () => {
  let back = 0;
  const h = harness((ctl, sim) => ({ staleAfterMs: 120_000, now: () => sim() - back }));
  await h.subscribe();
  back = 120_000;
  const at = [];
  for (const dt of [121_000, 118_000, 2_000]) { h.adv(dt); at.push(h.c.checkStale().code ?? "OK"); }
  return { at, st: h.c.stats(), stop: h.stop };
}, (o) => { assert.deepEqual(o.at, [REFUSAL.STREAM_STALE, REFUSAL.STREAM_STALE, REFUSAL.STREAM_STALE]); assert.equal(o.st.internalErrors, 0); });

export const SWEEP_ROWS = Object.freeze(rows);
export const rowByName = (name) => rows.find((r) => r.name === name);
