// OEV P6 round 7 (Codex REQUEST_CHANGES at ef6c719f): the trust boundary and three structural rules of
// keepers_evm/atlas_svr_client.mjs, each with Codex's exact case and a property test over generated sequences.
//   B. Fail toward stall: a bad monotonic reading counts as a full check interval (never zero); CLOCK_FAULT_AFTER in a row
//      force a reconnect; every check counts as at least one check interval. Bound: threshold + one check interval.
//   C. Process containment: values a hostile then() hands over on ANY call get a rejection handler; the standalone shadow
//      process counts process-level faults in its status file and keeps running; library consumers are unaffected.
//   D. One row per (chain, auction_id) per de-dup window, whatever the order, replays or changed fields (R7b: the window is
//      the report timestamp; see oev_p6_atlas_svr_r7b_window.test.mjs for the window, clock and long-run cases).
// Run: node --test keepers_evm/test/unit/oev_p6_atlas_svr_r7_rules.test.mjs
import { test } from "node:test";
import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { CLOCK_FAULT_AFTER, REFUSAL, createAtlasSvrClient, startAtlasShadow } from "../../atlas_svr_client.mjs";
import { ACK, ADAPTER_SHAPES, BASE, FIX_NOW, SUB, TIME_SEQUENCES, fakeWs, tick } from "./atlas_svr_sweep_cases.mjs";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const CHILD = path.join(HERE, "atlas_svr_standalone_child.mjs");
const SUB2 = "11111111-2222-4333-8444-555555555555";
const ack = (id) => JSON.stringify({ jsonrpc: "2.0", id: 1, result: id });
/** The peer drops the connection (the sweep's fake socket has no server side of its own). */
const serverClose = (w) => { w.closed = true; w.onclose?.({ code: 1006 }); };
const uuid = (n) => `${n.toString(16).padStart(8, "0")}-0000-4000-8000-000000000000`;

/** Deterministic PRNG (mulberry32): every generated sequence is reproducible from its seed. */
function rng(seed) {
  let a = seed >>> 0;
  return () => { a = (a + 0x6d2b79f5) >>> 0; let t = a; t = Math.imul(t ^ (t >>> 15), t | 1); t ^= t + Math.imul(t ^ (t >>> 7), t | 61); return ((t ^ (t >>> 14)) >>> 0) / 2 ** 32; };
}
const pick = (r, arr) => arr[Math.floor(r() * arr.length)];

test("R7 generator: multi-invocation callback shapes and repeated-fault clock sequences are in the sweep table", () => {
  const shapes = ADAPTER_SHAPES.map((s) => s.label);
  for (const k of ["thenable: resolves, then 15 ms later resolves again with a rejected promise (Codex R6 P2)",
    "thenable: resolves, then synchronously rejects with a rejected promise", "thenable: rejects, then 15 ms later resolves with a rejected promise",
    "thenable: rejects with a rejected promise as the reason", "thenable: resolves with a rejected promise three times"]) assert.ok(shapes.includes(k), k);
  const seqs = TIME_SEQUENCES.map((q) => q.label);
  for (const k of ["three persistent 10 s back steps at 30 / 60 / 90 s (Codex R6 P2)", "NaN at 125 / 130 / 135 s (Codex R6 P2)",
    "NaN at 30 / 35 / 40 s: CLOCK_FAULT retires at 40 s", "frozen from 30 s (valid but never advances)", "crawls 1 ms per check from 30 s"]) assert.ok(seqs.includes(k), k);
});

// ---------------------------------------------------------------------------------------------------------------------
// Rule B. A silent, subscribed socket; checkStale() every CHECK ms of simulated time (the shadow status timer).
const B = 1_000_000_000_000; const CHECK = 5_000; const THRESHOLD = 120_000; const BOUND = THRESHOLD + CHECK;

/** Runs `reading(s, prev)` as monotonicNow (wall clock true) and returns per-check observations until the socket is retired. */
async function runClock(reading, { maxS = 400_000 } = {}) {
  const W = fakeWs();
  let s = 0;
  const c = createAtlasSvrClient({ WebSocketImpl: W, staleAfterMs: THRESHOLD, checkIntervalMs: CHECK, reconnectDelayMs: 1, maxReconnectDelayMs: 2, closeGraceMs: 10,
    now: () => B + s, monotonicNow: () => reading(s) });
  const sock = W.all[0];
  sock.open(); sock.msg(ack(SUB));
  const checks = [];
  let retiredAt = null;
  for (s = CHECK; s <= maxS && retiredAt === null; s += CHECK) {
    const code = c.checkStale().code ?? "OK";
    checks.push({ s, code, elapsedMs: c.stats().elapsedMs });
    if (sock.closeCalls > 0) retiredAt = s;
  }
  await tick(5);
  const st = c.stats();
  c.close();
  return { retiredAt, checks, st };
}

test("R7 rule B, Codex R6 P2 #2 exactly: three persistent 10 s back steps at 30 / 60 / 90 s -> STREAM_STALE at 125 s (ef6c719f: 140 s)", async () => {
  const o = await runClock((s) => B + s - 10_000 * [30_000, 60_000, 90_000].filter((x) => s >= x).length);
  assert.equal(o.retiredAt, BOUND);
  assert.equal(o.checks.find((c) => c.code === REFUSAL.STREAM_STALE)?.s, BOUND);
  assert.equal(o.st.refusals.BAD_CLOCK, 3);
  assert.equal(o.st.refusals.CLOCK_FAULT, undefined, "three NON-consecutive faults are not a CLOCK_FAULT");
});

test("R7 rule B, Codex R6 P2 #2 exactly: NaN at 125 / 130 / 135 s -> STREAM_STALE at 125 s (ef6c719f: 140 s)", async () => {
  const o = await runClock((s) => ([125_000, 130_000, 135_000].includes(s) ? NaN : B + s));
  assert.equal(o.retiredAt, BOUND);
  assert.equal(o.checks.at(-1).code, REFUSAL.STREAM_STALE);
});

test(`R7 rule B: ${CLOCK_FAULT_AFTER} consecutive bad readings force a reconnect and one CLOCK_FAULT; ${CLOCK_FAULT_AFTER - 1} do not`, async () => {
  for (const kind of ["NaN", "throws", "string", "async thenable", "backwards"]) {
    const bad = (s) => {
      if (kind === "NaN") return NaN;
      if (kind === "throws") throw new Error("clock");
      if (kind === "string") return String(B + s);
      if (kind === "async thenable") return { async then() { throw new Error("async clock"); } };
      return B - s; // strictly decreasing
    };
    for (const n of [CLOCK_FAULT_AFTER - 1, CLOCK_FAULT_AFTER]) {
      const from = 30_000; const to = from + (n - 1) * CHECK;
      const o = await runClock((s) => (s >= from && s <= to ? bad(s) : B + s), { maxS: to + CHECK });
      const faults = o.st.refusals.CLOCK_FAULT ?? 0;
      if (n < CLOCK_FAULT_AFTER) { assert.equal(faults, 0, `${kind} x${n}`); assert.equal(o.retiredAt, null, `${kind} x${n} retired`); }
      else { assert.equal(faults, 1, `${kind} x${n}`); assert.equal(o.retiredAt, to, `${kind} x${n}: retired at the ${n}th bad reading`); }
      assert.equal(o.st.internalErrors, 0);
    }
  }
});

/** Fault alphabet for the property: each check's reading is honest (B + s + shift) or one fault. */
const FAULTS = [
  ["honest", (s, k) => B + s + k.shift],
  ["NaN", () => NaN], ["Infinity", () => Infinity], ["negative", () => -1], ["string", (s) => String(B + s)], ["bigint", (s) => BigInt(B + s)],
  ["throws", () => { throw new Error("clock"); }], ["async then() throws", () => ({ async then() { throw new Error("c"); } })],
  ["rejected promise", () => Promise.reject(new Error("c"))], ["never settles", () => new Promise(() => {})],
  // A detectable step back: below the previous reading (more than one check interval back).
  ["back persistent", (s, k, r) => { k.shift -= CHECK + Math.ceil(r() * 200_000); return B + s + k.shift; }],
  ["back transient", (s, k, r) => B + s + k.shift - CHECK - Math.ceil(r() * 200_000)],
  // Valid-looking readings no clock check can call bad: paused, or set back by less than one interval (a slow forward step).
  // They may under-count elapsed time; the check-count backstop still bounds detection.
  ["equal (paused)", (s, k) => k.last ?? B + s + k.shift],
  ["slow persistent", (s, k, r) => { k.shift -= Math.ceil(r() * (CHECK - 1)); return B + s + k.shift; }],
  ["slow transient", (s, k, r) => B + s + k.shift - Math.ceil(r() * (CHECK - 1))],
];
const HONEST_ONLY_SKEW = new Set(["honest", "back persistent", "back transient", "equal (paused)", "slow persistent", "slow transient"]);
const UNDETECTABLE = ["equal (paused)", "slow persistent", "slow transient"];

test("R7 rule B property: 400 random fault sequences: elapsed never under-counts true time, and the silent socket is retired by threshold + one check interval", async () => {
  let underCountChecked = 0;
  for (let seed = 1; seed <= 400; seed++) {
    const r = rng(seed);
    const faultRate = r();
    const k = { shift: 0, last: null };
    const plan = new Map(); // s -> fault name (fixed per s, so a re-read at the same s gives the same answer)
    const reading = (s) => {
      if (s === 0) return B; // the start-up reading must be valid (a bad one refuses to start: covered by the sweep)
      if (!plan.has(s)) plan.set(s, r() < faultRate ? pick(r, FAULTS.slice(1))[0] : "honest");
      const name = plan.get(s);
      const v = FAULTS.find(([n]) => n === name)[1](s, k, r);
      if (HONEST_ONLY_SKEW.has(name)) k.last = v;
      return v;
    };
    const sNames = () => [...plan.values()];
    // Reading memo per s: the client reads once per check; frames do not run in this silent-socket property.
    const memo = new Map();
    const o = await runClock((s) => { if (!memo.has(s)) { try { memo.set(s, { v: reading(s) }); } catch (e) { memo.set(s, { e }); } } const m = memo.get(s); if (m.e) throw m.e; return m.v; });
    const tag = `seed ${seed} (fault rate ${faultRate.toFixed(2)}): ${sNames().join(",")}`;
    assert.ok(o.retiredAt !== null && o.retiredAt <= BOUND, `retired at ${o.retiredAt} > ${BOUND}: ${tag}`);
    // Under-count check (the "never zero" accounting) whenever every fault was a detectable bad reading; valid-looking slow
    // or paused readings are bounded by the check-count backstop instead (the retire bound above holds for all seeds).
    if (!sNames().some((n) => UNDETECTABLE.includes(n))) underCountChecked++;
    if (!sNames().some((n) => UNDETECTABLE.includes(n))) for (const c of o.checks) assert.ok(c.elapsedMs >= c.s, `elapsed ${c.elapsedMs} < true ${c.s} at check ${c.s}: ${tag}`);
    assert.equal(o.st.internalErrors, 0, tag);
  }
  console.log(`rule B property: 400 seeds under the retire bound, ${underCountChecked} also checked for zero under-count`);
  assert.ok(underCountChecked >= 100, `only ${underCountChecked} seeds exercised the under-count property`);
});

// ---------------------------------------------------------------------------------------------------------------------
// Rule D.
test("R7 rule D, Codex R6 P2 #3 exactly (R7b defaults): three Base ids, reconnect, exact replay, deadline 67,981,446 -> 67,981,449: one JSONL row per id", async () => {
  const W = fakeWs();
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "atlas-r7-d-"));
  const s = startAtlasShadow({ env: { KEEPER_ATLAS_SHADOW: "1" }, stateDir: dir, WebSocketImpl: W, statusEveryMs: 60_000, now: () => FIX_NOW, reconnectDelayMs: 1, maxReconnectDelayMs: 2 });
  const note = JSON.parse(BASE[0].raw);
  const frame = (id, deadline, sub) => { const m = structuredClone(note); m.params.result.auction_id = id; m.params.subscription = sub;
    if (deadline !== undefined) m.params.result.partial_user_operation.deadline = `0x${deadline.toString(16)}`; return JSON.stringify(m); };
  const d0 = BigInt(note.params.result.partial_user_operation.deadline);
  const w1 = W.all[0];
  w1.open(); w1.msg(ACK.raw);
  for (let i = 0; i < 3; i++) w1.msg(frame(uuid(i + 1), d0 + BigInt(i), SUB));
  serverClose(w1);
  while (W.all.length === 1) await tick(1);
  const w2 = W.all.at(-1);
  w2.open(); w2.msg(ack(SUB2));
  w2.msg(frame(uuid(1), d0, SUB2)); // exact replay
  w2.msg(frame(uuid(1), d0 + 3n, SUB2)); // Codex: only the deadline changed
  s.close();
  const lines = fs.readFileSync(s.logPath, "utf8").trim().split("\n").map((l) => JSON.parse(l));
  const auctions = lines.filter((l) => l.ev === "auction");
  const key = (a) => `${a.chainId}|${a.auctionId}|${a.userOpHash}`;
  assert.equal(new Set(auctions.map(key)).size, auctions.length, "two rows with the same auction id and user-operation hash");
  assert.deepEqual(auctions.map((a) => a.auctionId), [uuid(1), uuid(2), uuid(3)]);
  assert.deepEqual(lines.filter((l) => l.ev === "refusal").map((l) => l.code), [REFUSAL.DUPLICATE_AUCTION, REFUSAL.AUCTION_REPLAY_CHANGED]);
  fs.rmSync(dir, { recursive: true, force: true });
});

test("R7 rule D property: 300 random permutations / replays / mutations across reconnects never emit an auction id twice", async () => {
  const note = JSON.parse(BASE[0].raw);
  const d0 = BigInt(note.params.result.partial_user_operation.deadline);
  const MUTATE = [
    ["identical", () => {}],
    ["deadline up", (u, r) => { u.deadline = `0x${(BigInt(u.deadline) + BigInt(1 + Math.floor(r() * 1e6))).toString(16)}`; }],
    ["deadline down", (u) => { u.deadline = `0x${(BigInt(u.deadline) - 1n).toString(16)}`; }],
    ["userOpHash", (u, r) => { u.userOpHash = `0x${Math.floor(r() * 0xff).toString(16).padStart(2, "0").repeat(32)}`; }],
    ["maxFeePerGas", (u) => { u.maxFeePerGas = `0x${(BigInt(u.maxFeePerGas) + 1n).toString(16)}`; }],
    // R9: medianPrice must equal the decoded report's median (else BAD_HINT), so the changed-content mutation is gas.
    ["gas", (u) => { u.gas = `0x${(BigInt(u.gas) + 1n).toString(16)}`; }],
    ["from dropped", (u) => { delete u.from; }],
  ];
  for (let seed = 1; seed <= 300; seed++) {
    const r = rng(1_000 + seed);
    const W = fakeWs();
    const got = []; const refused = [];
    const c = createAtlasSvrClient({ WebSocketImpl: W, now: () => FIX_NOW, reconnectDelayMs: 1, maxReconnectDelayMs: 2, closeGraceMs: 5,
      onAuction: (a) => got.push(a), onRefusal: (x) => refused.push(x.code) });
    let sub = SUB; let sock = W.all[0];
    sock.open(); sock.msg(ack(sub));
    const ids = Array.from({ length: 2 + Math.floor(r() * 8) }, (_, i) => uuid(seed * 100 + i));
    const firstSent = new Map();
    let frames = 0;
    for (let step = 0; step < 40; step++) {
      if (r() < 0.08) { // reconnect: the server replays under a new subscription id
        const n = W.all.length;
        serverClose(sock);
        while (W.all.length === n) await tick(1);
        sock = W.all.at(-1); sub = sub === SUB ? SUB2 : SUB; sock.open(); sock.msg(ack(sub));
        continue;
      }
      const id = pick(r, ids);
      const m = structuredClone(note); m.params.result.auction_id = id; m.params.subscription = sub;
      m.params.result.partial_user_operation.deadline = `0x${(d0 + BigInt(ids.indexOf(id))).toString(16)}`;
      const [mname, fn] = pick(r, MUTATE);
      if (firstSent.has(id) || mname !== "identical") fn(m.params.result.partial_user_operation, r);
      sock.msg(JSON.stringify(m)); frames++;
      if (!firstSent.has(id)) firstSent.set(id, true);
    }
    const tag = `seed ${seed}, ${ids.length} ids, ${frames} frames`;
    const emitted = got.map((a) => a.auctionId);
    assert.equal(new Set(emitted).size, emitted.length, `an auction id emitted twice: ${tag}`);
    const triples = got.map((a) => `${a.chainId}|${a.auctionId}|${a.userOpHash}`);
    assert.equal(new Set(triples).size, triples.length, tag);
    assert.deepEqual([...new Set(emitted)].sort(), [...firstSent.keys()].sort(), `every id's first frame is accepted (none refused for memory): ${tag}`);
    const st = c.stats();
    assert.equal(st.rateDeclined, 0, tag);
    const refusedAuctions = ["DUPLICATE_AUCTION", "AUCTION_REPLAY_CHANGED", "STALE_DEADLINE"].reduce((n, k) => n + (st.refusals[k] ?? 0), 0);
    assert.equal(st.auctions + refusedAuctions, frames, `every frame is accepted once or refused with a named code: ${tag}`);
    assert.equal(st.internalErrors, 0, tag);
    c.close();
  }
});

// ---------------------------------------------------------------------------------------------------------------------
// Rule C. Child processes: the standalone entry point keeps running and counts; a library consumer gets no handlers.
const runChild = (args) => new Promise((resolve) => {
  execFile(process.execPath, args, { timeout: 30_000, windowsHide: true }, (err, stdout, stderr) => {
    resolve({ code: err ? (typeof err.code === "number" ? err.code : err.signal ?? err.code) : 0, stdout, stderr });
  });
});
const resultOf = (out) => { const l = out.split("\n").find((x) => x.startsWith("RESULT ")); return l ? JSON.parse(l.slice(7)) : null; };
const EXPECT = { // case -> processFaults counted by the standalone process
  "codex-r6-1": { unhandledRejection: 0, uncaughtException: 0 }, // contained by settle() itself (rule C, first half)
  "adapter-drops-rejection": { unhandledRejection: 1, uncaughtException: 0 },
  "adapter-drops-primitive": { unhandledRejection: 1, uncaughtException: 0 }, // R10: strict mode counted 2 on cece992f
  "poisoned-species": { unhandledRejection: 1, uncaughtException: 0 },
  "adapter-timer-throws": { unhandledRejection: 0, uncaughtException: 1 },
};

test("R7 rule C: the standalone shadow survives hostile adapters (default and strict rejection modes), counts them in the status file and keeps logging", async () => {
  const runs = [];
  for (const name of Object.keys(EXPECT)) for (const flags of [[], ["--unhandled-rejections=strict"]]) runs.push([name, flags]);
  const results = await Promise.all(runs.map(([name, flags]) => runChild([...flags, CHILD, name, "main"]).then((res) => ({ name, flags, res }))));
  for (const { name, flags, res } of results) {
    const tag = `${name} ${flags.join(" ") || "(default mode)"}: exit ${res.code} ${res.stderr.split("\n").slice(0, 3).join(" | ")}`;
    assert.equal(res.code, 0, tag);
    assert.ok(res.stdout.includes("LISTENERS_AT_IMPORT 0 0"), `importing the module installed process handlers: ${tag}`);
    assert.ok(res.stdout.includes("ALIVE_AFTER_FAULT"), tag);
    const out = resultOf(res.stdout);
    assert.deepEqual(out.processFaults, EXPECT[name], tag);
    assert.ok(out.auctions.includes(uuid(2)), `the logger stopped logging: ${tag}`);
    assert.equal(out.internalErrors, 0, tag);
    assert.deepEqual(out.listenersAfterStop, [0, 0], `stop() left process handlers: ${tag}`);
    const lines = res.stderr.split("\n").filter((l) => l.startsWith("atlas svr shadow: contained"));
    assert.equal(lines.length, EXPECT[name].unhandledRejection + EXPECT[name].uncaughtException, tag);
    for (const l of lines) assert.ok(l.length <= 260, `unbounded log line: ${tag}`);
  }
});

test("R7 rule C: Codex R6 P2 #1 exactly, as a library consumer under --unhandled-rejections=strict: exit 0 (ef6c719f: exit 1)", async () => {
  const res = await runChild(["--unhandled-rejections=strict", CHILD, "codex-r6-1", "library"]);
  assert.equal(res.code, 0, res.stderr);
  const out = resultOf(res.stdout);
  assert.equal(out.badHead, 1, "the async head is still BAD_HEAD");
  assert.ok(out.auctions.includes(uuid(2)));
});

test("R7 rule C canary: a library consumer gets no process handlers from this module, so an adapter's own dropped rejection still ends a strict process", async () => {
  for (const name of ["adapter-drops-rejection", "poisoned-species", "adapter-timer-throws"]) {
    const res = await runChild(["--unhandled-rejections=strict", CHILD, name, "library"]);
    assert.notEqual(res.code, 0, `${name}: the library path swallowed a process-level fault`);
    assert.ok(!res.stdout.includes("RESULT "), name);
  }
});
