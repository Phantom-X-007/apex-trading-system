// OEV P6 round 8: the two invariants of keepers_evm/atlas_svr_client.mjs, enforced by ONE decision function
// (classifyFrame) plus the stall-timer rule, and checked against a tiny reference model over random frame sequences.
//   I1 (rows): for ANY sequence of frames, at most one row per (chain, auction_id) per de-dup window. A held key is never
//       evicted while its report is inside the window; at the per-chain cap a new id is declined AUCTION_RATE_EXCEEDED.
//   I2 (liveness): only a frame that passes the shared validator AND carries a fresh signed report timestamp (and is the first
//       sighting of its key in the window, with room to hold it), for pinned and other chains alike, or the first ack of a
//       connection, moves the stall timer. So with no such frame for staleAfterMs the socket is retired within
//       staleAfterMs + one check interval, whatever else the peer sends.
// The first two tests are Codex's round 7 blockers (both fail on 4a2c615a). R9: the generator also emits every malformed
// report / forwardData shape and every malformed JSON-RPC response of atlas_svr_r9_shapes.mjs, and the reference model's
// "valid" means FULLY DECODED (each shape's named refusal, before any chain, window or ack rule). R10: the generator also
// emits every JSON-RPC envelope combination (id / method / params / result / error present or absent, jsonrpc value, extra
// members, batches) around a real auction, usually followed by the plain notification of the SAME auction; the model's
// envelope rules are written from JSON-RPC 2.0 sections 4.1 / 5 (envSpec), and the plain notification must still be the
// first sighting (Codex R9: a server request or a mixed envelope was a row, liveness and held the key). Run:
//   node --test keepers_evm/test/unit/oev_p6_atlas_svr_r8_invariants.test.mjs
import { mock, test } from "node:test";
import assert from "node:assert/strict";

import { REFUSAL, classifyFrame, createAtlasSvrClient, createFrameClassifier } from "../../atlas_svr_client.mjs";
import { ACK, ARB, BASE, FIX_NOW, FOREIGN, SUB, fakeWs, uuid, withReport } from "./atlas_svr_sweep_cases.mjs";
import { RESPONSES, SHAPES } from "./atlas_svr_r9_shapes.mjs";
import { ENV_DIMS, envSpec, envText } from "./atlas_svr_r10_envelopes.mjs";

const SUBS = [SUB, "11111111-2222-4333-8444-555555555555", "22222222-3333-4444-8555-666666666666", "33333333-4444-4555-8666-777777777777"];
const ack = (id) => JSON.stringify({ jsonrpc: "2.0", id: 1, result: id });
const sec = (ms) => Math.floor(ms / 1_000);
const chainOf = (raw) => Number(BigInt(JSON.parse(raw).params.result.partial_user_operation.chainId));

/** Deterministic PRNG (mulberry32). */
function rng(seed) {
  let a = seed >>> 0;
  return () => { a = (a + 0x6d2b79f5) >>> 0; let t = a; t = Math.imul(t ^ (t >>> 15), t | 1); t ^= t + Math.imul(t ^ (t >>> 7), t | 61); return ((t ^ (t >>> 14)) >>> 0) / 2 ** 32; };
}
const int = (r, lo, hi) => lo + Math.floor(r() * (hi - lo + 1));
const pick = (r, arr) => arr[Math.floor(r() * arr.length)];

// Weighted so that every class is reached often (uniform picks are ~70% batch / bad jsonrpc / extra member); every value
// of every dimension still occurs, and oev_p6_atlas_svr_r10_envelope.test.mjs enumerates the full cartesian product.
const ENV_FIRST_P = Object.freeze({ jsonrpc: 0.9, id: 0.45, method: 0.35, params: 0.3, result: 0.55, error: 0.7, extra: 0.92, batch: 0.92 });
const randomEnv = (r) => Object.fromEntries(Object.entries(ENV_DIMS).map(([k, vs]) => [k, r() < ENV_FIRST_P[k] ? vs[0] : pick(r, vs.slice(1))]));

/** A captured frame as a fast text template: subscription, auction id, deadline, gas and report word 0 spliced in (R9: in
 * both places the report travels, hints.rawReport and the transmitted report inside hints.forwardData). */
function template(raw) {
  const m = JSON.parse(raw);
  m.params.subscription = "@@SUB@@"; m.params.result.auction_id = "@@AID@@";
  const u = m.params.result.partial_user_operation;
  const deadline = BigInt(u.deadline); const gas = u.gas;
  u.deadline = "@@DL@@"; u.gas = "@@GAS@@";
  withReport(u.hints, (r) => `@@W0@@${r.slice(64)}`);
  const text = JSON.stringify(m);
  delete u.hints.rawReport;
  return { chain: chainOf(raw), text, textNoReport: JSON.stringify(m), deadline, gas };
}
const SRCS = [BASE[0].raw, ARB[0].raw, ...FOREIGN.slice(0, 2).map((n) => n.raw)].map(template);
const PINNED = new Set([8453, 42161]);
assert.equal(new Set(SRCS.map((s) => s.chain)).size, 4, "Base, Arbitrum and two unpinned chains");

/** A frame description -> raw text. kind: ack | resp {resp: RESPONSES index} | garbage | method | auction {src, id,
 * reportSec (null: no rawReport), dl, badGas, sub, shape: null | {k: SHAPES index, seed}}. Deterministic in p. */
function build(p) {
  if (p.kind === "env") return envText(JSON.parse(build(p.inner)), p.env, p.inner.sub);
  if (p.kind === "ack") return ack(p.sub);
  if (p.kind === "resp") return RESPONSES[p.resp].text(p.sub);
  if (p.kind === "garbage") return "{not json";
  if (p.kind === "method") return JSON.stringify({ jsonrpc: "2.0", method: "eth_subscription", params: { subscription: p.sub, result: {} } });
  const s = SRCS[p.src];
  const t = p.reportSec === null ? s.textNoReport : s.text.split("@@W0@@").join(p.reportSec.toString(16).padStart(64, "0"));
  const text = t.replace("@@SUB@@", p.sub).replace("@@AID@@", p.id).replace("@@DL@@", `0x${(s.deadline + BigInt(p.dl)).toString(16)}`)
    .replace("@@GAS@@", p.badGas ? "0x00" : s.gas);
  if (!p.shape) return text;
  const m = JSON.parse(text);
  SHAPES[p.shape.k].apply(m.params.result.partial_user_operation.hints, p.shape.seed);
  return JSON.stringify(m);
}

/** Random frame descriptions: fresh / stale / future / boundary reports, pinned and other chains, malformed frames,
 * exact and changed replays, missing reports, floods beyond the cap, acks (first, repeated, foreign ids), and (R9) every
 * malformed report / forwardData shape (fresh report time, new or held ids) and every malformed JSON-RPC response. */
function genFrames(r, g, { age, skew, cap }) {
  const now = sec(g.wallTrue);
  const u = r();
  if (u < 0.06 || (g.lastAck === null && r() < 0.4)) {
    const sub = r() < 0.8 ? SUBS[g.conn % SUBS.length] : pick(r, SUBS);
    if (r() < 0.4) return [{ kind: "resp", resp: int(r, 0, RESPONSES.length - 1), sub }]; // never an ack: the allowance stays
    if (g.lastAck === null) g.lastAck = sub;
    return [{ kind: "ack", sub }];
  }
  if (u < 0.09) return [{ kind: "garbage" }];
  if (u < 0.11) return [{ kind: "method", sub: g.lastAck ?? SUB }];
  const sub = r() < 0.92 ? (g.lastAck ?? SUBS[0]) : pick(r, SUBS);
  const src = r() < 0.7 ? int(r, 0, 1) : int(r, 2, 3);
  const id = () => (r() < 0.6 ? uuid(1 + int(r, 0, 7)) : uuid(0x1000 + g.nextId++));
  if (u < 0.19) { // R10: an envelope combination around a fresh auction, then (usually) the plain notification of it
    const inner = { kind: "auction", src, id: r() < 0.7 ? uuid(0x1000 + g.nextId++) : id(), reportSec: now - int(r, 0, 20), dl: 0, sub, badGas: false, shape: null };
    const out = [{ kind: "env", env: randomEnv(r), inner }];
    if (r() < 0.7) { const plain = { ...inner, afterEnv: true }; g.sent.push(plain); out.push(plain); }
    return out;
  }
  const v = r();
  let out;
  if (r() < 0.2) out = [{ src, id: id(), reportSec: now - int(r, 0, 20), dl: 0, shape: { k: int(r, 0, SHAPES.length - 1), seed: int(r, 1, 2 ** 30) } }];
  else if (v < 0.33) out = [{ src, id: id(), reportSec: now - int(r, 0, 20), dl: 0 }];
  else if (v < 0.42) out = [{ src, id: id(), reportSec: now - age / 1_000 - int(r, 1, 120), dl: 0 }];
  else if (v < 0.50) out = [{ src, id: id(), reportSec: now + skew / 1_000 + int(r, 1, 60), dl: 0 }];
  else if (v < 0.56) out = [{ src, id: id(), reportSec: (r() < 0.5 ? now - age / 1_000 : now + skew / 1_000) + int(r, -2, 2), dl: 0 }];
  else if (v < 0.71 && g.sent.length) out = [{ ...pick(r, g.sent) }]; // exact replay (current subscription)
  else if (v < 0.81 && g.sent.length) { const p = { ...pick(r, g.sent) }; if (r() < 0.5) p.dl += 1; else p.reportSec = (p.reportSec ?? now) + int(r, 1, 5); out = [p]; }
  else if (v < 0.85) out = [{ src, id: id(), reportSec: null, dl: 0 }];
  else if (v < 0.89) out = [{ src, id: id(), reportSec: now - 3, dl: 0, badGas: true }];
  else { const reportSec = now - int(r, 0, 10); out = Array.from({ length: cap + 2 }, () => ({ src, id: uuid(0x1000 + g.nextId++), reportSec, dl: 0 })); } // flood
  for (const p of out) { p.kind = "auction"; p.sub = sub; p.badGas ??= false; p.shape ??= null; g.sent.push(p); }
  return out;
}
/** The wall clock: the true time walks forward; a reading is usually true, sometimes steps back, sometimes unreadable. */
function stepWall(r, g) {
  g.wallTrue += r() < 0.1 ? int(r, 0, 40_000) : int(r, 0, 3_000);
  const q = r();
  return q < 0.07 ? null : q < 0.15 ? g.wallTrue - int(r, 0, 90_000) : g.wallTrue;
}

/** The reference model: written from the invariants, not from the client. Held keys are recomputed from every accepted
 * entry (never removed) at each decision: held = report >= H - window. */
function model({ wallHigh, age, skew, window, cap }) {
  const m = { H: wallHigh, sub: null, entries: [], rows: [] };
  m.reconnect = () => { m.sub = null; };
  m.wall = (w) => { if (w !== null && w > m.H) m.H = w; };
  /** -> {live, row (key) | null, code | undefined} */
  m.frame = (p, w) => {
    m.wall(w);
    const quiet = (code) => ({ live: false, row: null, code: w === null ? undefined : code });
    if (p.kind === "garbage") return quiet(REFUSAL.MALFORMED_JSON);
    if (p.kind === "method") return quiet(REFUSAL.UNKNOWN_METHOD);
    if (p.kind === "resp") return quiet(RESPONSES[p.resp].code); // R9: never an ack, never takes the allowance
    if (p.kind === "env") { // R10: an invalid envelope is a named refusal before ANY auction rule: no row, no liveness, no key
      const s = envSpec(p.env, p.inner.sub);
      if (s.cls === "refused") return quiet(s.code);
      return m.frame(s.cls === "ack" ? { kind: "ack", sub: s.sub } : p.inner, w);
    }
    if (p.kind === "ack") {
      if (w === null) return quiet(undefined);
      if (m.sub !== null) return quiet(REFUSAL.UNKNOWN_RESPONSE); // R9: a repeated ack is refused by name
      m.sub = p.sub; return { live: true, row: null, code: undefined };
    }
    if (m.sub === null) return quiet(REFUSAL.NOT_SUBSCRIBED);
    if (p.sub !== m.sub) return quiet(REFUSAL.SUBSCRIPTION_MISMATCH);
    if (p.badGas) return quiet(REFUSAL.BAD_FIELD);
    // R9: valid means FULLY DECODED: a missing or malformed report / forwardData is refused by its own name on every
    // chain (never CHAIN_NOT_PINNED, never liveness), before the window, the dedup and the cap are consulted.
    if (p.reportSec === null) return quiet(REFUSAL.REPORT_TIMESTAMP_MISSING);
    if (p.shape) return quiet(SHAPES[p.shape.k].code);
    const chain = SRCS[p.src].chain; const pinned = PINNED.has(chain);
    const no = (code) => ({ live: false, row: null, code: pinned ? code : REFUSAL.CHAIN_NOT_PINNED });
    if (w === null) return no(REFUSAL.AUCTION_CLOCK_UNAVAILABLE);
    const ts = p.reportSec * 1_000;
    if (m.H - ts > age) return no(REFUSAL.AUCTION_STALE);
    if (ts - m.H > skew) return no(REFUSAL.AUCTION_FUTURE);
    const pool = pinned ? chain : "other"; const key = `${chain}:${p.id}`; const content = `${p.reportSec}|${p.dl}`;
    const held = m.entries.filter((e) => e.pool === pool && e.ts >= m.H - window);
    const h = held.find((e) => e.key === key);
    if (h) return no(h.content === content ? REFUSAL.DUPLICATE_AUCTION : REFUSAL.AUCTION_REPLAY_CHANGED);
    if (held.length >= cap) return no(REFUSAL.AUCTION_RATE_EXCEEDED);
    m.entries.push({ pool, key, ts, content });
    if (!pinned) return { live: true, row: null, code: REFUSAL.CHAIN_NOT_PINNED };
    m.rows.push({ key, ts, H: m.H });
    return { live: true, row: key, code: undefined };
  };
  return m;
}
/** I1 stated directly on a list of written rows {key, ts (report ms), H (high-water mark when written)}. */
function assertI1(rows, window, tag) {
  const last = new Map();
  for (const w of rows) {
    const prev = last.get(w.key);
    if (prev) assert.ok(w.H - prev.ts > window, `I1: ${w.key} written twice inside the window: ${tag}`);
    last.set(w.key, w);
  }
}

test("Codex R7 #1: early eviction at seenCap wrote duplicate rows inside the window; now the cap declines (low cap and default cap)", async () => {
  // Low cap: three fresh Base ids, then the original and a raised-deadline replay on the replacement socket.
  const W = fakeWs();
  const rows = []; const refused = [];
  const c = createAtlasSvrClient({ WebSocketImpl: W, now: () => FIX_NOW, monotonicNow: () => 0, seenCap: 2, reconnectDelayMs: 1, maxReconnectDelayMs: 2,
    onAuction: (a) => rows.push(`${a.chainId}:${a.auctionId}`), onRefusal: (r) => refused.push(r.code) });
  const p = (id, dl, sub) => build({ kind: "auction", src: 0, id: uuid(id), reportSec: sec(FIX_NOW) - 12, dl, badGas: false, sub });
  W.all[0].open(); W.all[0].msg(ACK.raw);
  for (const id of [1, 2, 3]) W.all[0].msg(p(id, 0, SUB));
  W.all[0].closed = true; W.all[0].onclose?.({ code: 1006 });
  for (let i = 0; i < 200 && W.all.length < 2; i++) await new Promise((res) => setTimeout(res, 2));
  const s2 = W.all.at(-1); s2.open(); s2.msg(ack(SUBS[1]));
  s2.msg(p(1, 0, SUBS[1])); s2.msg(p(1, 3, SUBS[1]));
  assert.deepEqual(rows, [`8453:${uuid(1)}`, `8453:${uuid(2)}`], "one row per (chain, id); the third id is declined, not admitted by evicting the first");
  assert.deepEqual(refused, [REFUSAL.AUCTION_RATE_EXCEEDED, REFUSAL.DUPLICATE_AUCTION, REFUSAL.AUCTION_REPLAY_CHANGED]);
  assert.equal(c.stats().dedupEvictedEarly, undefined, "the early-eviction path is gone");
  c.close();
  // Default cap: 65,537 distinct fresh Base ids at one report time, then an exact replay of the first.
  const W2 = fakeWs();
  let n = 0; let last = null;
  const d = createAtlasSvrClient({ WebSocketImpl: W2, now: () => FIX_NOW, monotonicNow: () => 0, onAuction: () => { n++; }, onRefusal: (r) => { last = r.code; } });
  W2.all[0].open(); W2.all[0].msg(ACK.raw);
  const cap = d.stats().seenCap;
  assert.equal(cap, 65_536);
  for (let i = 1; i <= cap + 1; i++) W2.all[0].msg(p(i, 0, SUB));
  assert.equal(n, cap, "the cap admits exactly seenCap ids inside the window");
  assert.equal(last, REFUSAL.AUCTION_RATE_EXCEEDED);
  W2.all[0].msg(p(1, 0, SUB));
  assert.equal(last, REFUSAL.DUPLICATE_AUCTION, "the first id is still held: its replay is never a second row");
  assert.equal(n, cap);
  assert.deepEqual([d.stats().rateDeclined, d.stats().dedupHeld[8453]], [1, cap]);
  d.close();
});

test("Codex R7 #2: an 11-minute-old other-chain frame replayed every 5 s no longer masks a stall (retired at 125 s, not open at 180 s)", () => {
  const W = fakeWs();
  let t = FIX_NOW;
  const c = createAtlasSvrClient({ WebSocketImpl: W, now: () => t, monotonicNow: () => t, reconnectDelayMs: 60_000, maxReconnectDelayMs: 60_000 });
  W.all[0].open(); W.all[0].msg(ACK.raw);
  const old = build({ kind: "auction", src: 2, id: uuid(77), reportSec: sec(FIX_NOW) - 11 * 60, dl: 0, badGas: false, sub: SUB });
  let stall = null;
  for (let s = 5_000; s <= 180_000 && stall === null; s += 5_000) {
    t = FIX_NOW + s;
    W.all[0].msg(old);
    if (c.checkStale().code === REFUSAL.STREAM_STALE) stall = s;
  }
  assert.equal(stall, 125_000);
  assert.equal(W.all[0].closed, true, "the socket was retired");
  assert.equal(c.stats().refusals.CHAIN_NOT_PINNED, 25, "each replay was counted, none was liveness");
  // Control: a FRESH other-chain frame with a new id each time is liveness (the shared stream is mostly other chains).
  const W2 = fakeWs(); let t2 = FIX_NOW;
  const d = createAtlasSvrClient({ WebSocketImpl: W2, now: () => t2, monotonicNow: () => t2 });
  W2.all[0].open(); W2.all[0].msg(ACK.raw);
  for (let s = 5_000; s <= 180_000; s += 5_000) {
    t2 = FIX_NOW + s;
    W2.all[0].msg(build({ kind: "auction", src: 3, id: uuid(1_000 + s / 5_000), reportSec: sec(t2) - 12, dl: 0, badGas: false, sub: SUB }));
    assert.equal(d.checkStale().ok, true, `fresh other-chain traffic is live at +${s} ms`);
  }
  // ...but the SAME fresh other-chain frame replayed is not (duplicate): it cannot hold a socket open either.
  const W3 = fakeWs(); let t3 = FIX_NOW;
  const e = createAtlasSvrClient({ WebSocketImpl: W3, now: () => t3, monotonicNow: () => t3, reconnectDelayMs: 60_000, maxReconnectDelayMs: 60_000 });
  W3.all[0].open(); W3.all[0].msg(ACK.raw);
  const same = build({ kind: "auction", src: 3, id: uuid(5), reportSec: sec(FIX_NOW) + 60, dl: 0, badGas: false, sub: SUB });
  let stall3 = null;
  for (let s = 5_000; s <= 180_000 && stall3 === null; s += 5_000) { t3 = FIX_NOW + s; W3.all[0].msg(same); if (e.checkStale().code === REFUSAL.STREAM_STALE) stall3 = s; }
  assert.equal(stall3, 125_000, "live once at +5 s (first sighting), then never again: retired within staleAfterMs + one check of it");
  c.close(); d.close(); e.close();
});

test("R8 model: classifyFrame matches the reference model frame by frame; I1 and I2 hold over 2,500 random sequences", () => {
  const cfg = { age: 60_000, skew: 10_000, cap: 3 }; cfg.window = 2 * cfg.age + cfg.skew;
  const seen = { rows: 0, live: 0, declined: 0, reAccepted: 0, kinds: {}, envKinds: {}, afterEnvLive: 0 };
  const started = Date.now();
  for (let seed = 1; seed <= 2_500; seed++) {
    const r = rng(0x5eed0000 + seed);
    const g = { wallTrue: FIX_NOW, sent: [], nextId: 1, lastAck: null, conn: 0 };
    const st = createFrameClassifier({ wallHigh: FIX_NOW, maxReportAgeMs: cfg.age, maxReportSkewMs: cfg.skew, seenCap: cfg.cap });
    const m = model({ wallHigh: FIX_NOW, ...cfg });
    const rows = [];
    for (let step = 0; step < 60; step++) {
      const w = stepWall(r, g);
      if (r() < 0.03) { st.subscriptionId = null; m.reconnect(); g.lastAck = null; g.conn++; continue; }
      for (const p of genFrames(r, g, cfg)) {
        const d = classifyFrame(st, build(p), w);
        const e = m.frame(p, w);
        const tag = `seed ${seed} step ${step} ${JSON.stringify(p)} wall ${w === null ? "null" : w - FIX_NOW}`;
        assert.equal(d.liveness, e.live, `I2 liveness: ${tag}`);
        assert.equal(d.row ? `${d.row.chainId}:${d.row.auctionId}` : null, e.row, `I1 row: ${tag}`);
        assert.equal(d.refusal?.code, e.code, `refusal: ${tag}`);
        assert.equal(st.wallHigh, m.H);
        assert.equal(st.subscriptionId, m.sub);
        if (d.row) rows.push({ key: e.row, ts: d.row.reportTimestamp * 1_000, H: st.wallHigh });
        for (const pool of st.pools.values()) assert.ok(pool.held.size <= cfg.cap, `memory bound: ${tag}`);
        seen.live += d.liveness ? 1 : 0;
        if (p.kind === "env") { const s = envSpec(p.env, p.inner.sub); seen.envKinds[s.code ?? s.cls] = (seen.envKinds[s.code ?? s.cls] ?? 0) + 1; }
        if (p.afterEnv && e.live) seen.afterEnvLive++;
        if (e.code === REFUSAL.AUCTION_RATE_EXCEEDED) seen.declined++;
        seen.kinds[e.code ?? (e.live ? "LIVE" : "NONE")] = (seen.kinds[e.code ?? (e.live ? "LIVE" : "NONE")] ?? 0) + 1;
      }
    }
    assert.deepEqual(rows.map((x) => x.key), m.rows.map((x) => x.key), `seed ${seed}`);
    assertI1(rows, cfg.window, `seed ${seed}`);
    seen.rows += rows.length;
    seen.reAccepted += rows.length - new Set(rows.map((x) => x.key)).size;
  }
  console.log(`R8 model: ${JSON.stringify(seen)} in ${Date.now() - started} ms`);
  // The generator must actually reach every branch the invariants talk about.
  for (const k of ["AUCTION_STALE", "AUCTION_FUTURE", "DUPLICATE_AUCTION", "AUCTION_REPLAY_CHANGED", "AUCTION_RATE_EXCEEDED", "AUCTION_CLOCK_UNAVAILABLE",
    "REPORT_TIMESTAMP_MISSING", "CHAIN_NOT_PINNED", "NOT_SUBSCRIBED", "SUBSCRIPTION_MISMATCH", "BAD_FIELD", "MALFORMED_JSON", "UNKNOWN_METHOD", "LIVE",
    // R9: every decoder refusal and every response refusal is reached
    "REPORT_ABI_INVALID", "REPORT_OBSERVATIONS_UNSORTED", "NOT_SVR_FORWARD", "FORWARD_ABI_INVALID", "NOT_TRANSMIT_SECONDARY", "TRANSMIT_ABI_INVALID",
    "BAD_HINT", "MALFORMED_ENVELOPE", "UNKNOWN_RESPONSE", "RPC_ERROR",
    "SERVER_REQUEST", "MIXED_ENVELOPE", "UNKNOWN_TYPE"]) { // R10: every envelope refusal is reached
    assert.ok((seen.kinds[k] ?? 0) > 50, `branch ${k} exercised ${seen.kinds[k] ?? 0} times`);
  }
  for (const k of ["notification", "ack", "SERVER_REQUEST", "MIXED_ENVELOPE", "MALFORMED_ENVELOPE", "UNKNOWN_METHOD", "UNKNOWN_RESPONSE", "RPC_ERROR", "UNKNOWN_TYPE"]) {
    assert.ok((seen.envKinds[k] ?? 0) > 10, `envelope class ${k} generated ${seen.envKinds[k] ?? 0} times`);
  }
  assert.ok(seen.afterEnvLive > 200, `plain notifications accepted right after an envelope of the same auction: ${seen.afterEnvLive}`);
  assert.ok(seen.reAccepted > 50, `legitimate re-acceptances after the window: ${seen.reAccepted}`);
});

test("R8 model, whole client: rows across reconnects equal the model's, the stall timer moves only on model-live frames, and every silent socket is retired by the first check past staleAfterMs", () => {
  const cfg = { age: 60_000, skew: 10_000, cap: 3 }; cfg.window = 2 * cfg.age + cfg.skew;
  const STALE = 30_000; const CHECK = 5_000;
  let retired = 0; let reconnects = 0;
  mock.timers.enable({ apis: ["setTimeout"] });
  try {
    for (let seed = 1; seed <= 400; seed++) {
      const r = rng(0xc11e0000 + seed);
      const g = { wallTrue: FIX_NOW, sent: [], nextId: 1, lastAck: null, conn: 0 };
      let mono = 0; let wallRead = FIX_NOW;
      const W = fakeWs();
      const rows = [];
      const c = createAtlasSvrClient({ WebSocketImpl: W, now: () => (wallRead === null ? NaN : wallRead), monotonicNow: () => mono,
        maxReportAgeMs: cfg.age, maxReportSkewMs: cfg.skew, seenCap: cfg.cap, staleAfterMs: STALE, checkIntervalMs: CHECK,
        reconnectDelayMs: 1, maxReconnectDelayMs: 4, closeGraceMs: 1, latencyCap: 1, // stats() per frame: keep its percentile sort O(1)
        onAuction: (a) => rows.push({ key: `${a.chainId}:${a.auctionId}`, ts: a.reportTimestamp * 1_000, H: c.stats().wallHighMs }) });
      const m = model({ wallHigh: FIX_NOW, ...cfg });
      let sock = W.all[0]; sock.open();
      let L = 0; // the model's last liveness (monotonic ms): connect, first ack, or a live frame
      let nextCheck = CHECK;
      const tag = (s) => `seed ${seed} step ${s}`;
      for (let step = 0; step < 120; step++) {
        const until = mono + (r() < 0.15 ? int(r, 0, 20_000) : int(r, 0, 2_500));
        // Checks at every CHECK of monotonic time up to the next frame, each with a wall reading of its own.
        while (nextCheck <= until) {
          mono = nextCheck; nextCheck += CHECK;
          wallRead = stepWall(r, g); m.wall(wallRead);
          const res = c.checkStale();
          if (mono - L > STALE) {
            assert.equal(res.code, REFUSAL.STREAM_STALE, `I2: silent for ${mono - L} ms > ${STALE} and not retired: ${tag(step)}`);
            assert.equal(sock.closed, true);
            retired++;
            mock.timers.tick(4); // the reconnect timer
            assert.notEqual(W.all.at(-1), sock, `reconnected: ${tag(step)}`);
            sock = W.all.at(-1); sock.open(); m.reconnect(); g.lastAck = null; g.conn++; L = mono;
          } else if (mono - L <= STALE - CHECK) {
            assert.notEqual(res.code, REFUSAL.STREAM_STALE, `live frames ${mono - L} ms ago, yet stalled: ${tag(step)}`);
          }
        }
        mono = until;
        wallRead = stepWall(r, g);
        if (r() < 0.03) { // the peer drops the connection
          sock.closed = true; sock.onclose?.({ code: 1006 });
          mock.timers.tick(4);
          sock = W.all.at(-1); sock.open(); m.reconnect(); g.lastAck = null; g.conn++; L = mono; reconnects++;
          continue;
        }
        for (const p of genFrames(r, g, cfg)) {
          sock.msg(build(p));
          const e = m.frame(p, wallRead);
          if (e.live) L = mono;
          const s = c.stats();
          assert.equal(s.elapsedMs - s.sinceAliveMs, L, `I2: the stall timer moved on a non-live frame (or missed a live one): ${tag(step)} ${JSON.stringify(p)}`);
        }
      }
      assert.deepEqual(rows.map((x) => x.key), m.rows.map((x) => x.key), `I1 rows across reconnects: seed ${seed}`);
      assertI1(rows, cfg.window, `seed ${seed}`);
      const s = c.stats();
      assert.equal(s.internalErrors, 0);
      for (const v of Object.values(s.dedupHeld)) assert.ok(v <= cfg.cap);
      assert.ok(s.otherHeld <= cfg.cap);
      c.close();
    }
  } finally {
    mock.timers.reset();
  }
  console.log(`R8 client model: 400 seeds, ${retired} stall retirements, ${reconnects} peer drops`);
  assert.ok(retired > 100 && reconnects > 100, `${retired} / ${reconnects}`);
});
