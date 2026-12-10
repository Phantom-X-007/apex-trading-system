// OEV P6 round 7b: the bounded report-timestamp de-dup window of keepers_evm/atlas_svr_client.mjs (replaces R7's
// DEDUP_FULL, which stopped the logger after ~8 days of live traffic).
// IDENTITY RULE: one row per (chain, auction_id) per de-dup window. The window is measured on the oracle report's own
// observation timestamp (word 0 of hints.rawReport, from the report bytes only) against the wall clock's high-water mark:
//   rule 1: report older than maxReportAgeMs (10 min) or more than maxReportSkewMs (2 min) ahead: AUCTION_STALE / _FUTURE;
//   rule 2: an id is held while its report is within dedupWindowMs (2 x 10 min + 2 min) of the high-water mark; a replay
//           of a held id is DUPLICATE_AUCTION / AUCTION_REPLAY_CHANGED; an evicted id can only come back with the SAME
//           report (stale by rule 1) or a NEW report (new content: a new row).
// Run: node --test keepers_evm/test/unit/oev_p6_atlas_svr_r7b_window.test.mjs
import { test } from "node:test";
import assert from "node:assert/strict";

import { REFUSAL, createAtlasSvrClient } from "../../atlas_svr_client.mjs";
import { ACK, ARB, BASE, FIX_NOW, SUB, fakeWs, uuid, withReportTs } from "./atlas_svr_sweep_cases.mjs";

const MIN = 60_000;
const AGE = 10 * MIN; const SKEW = 2 * MIN; const WINDOW = 2 * AGE + SKEW;
const SUB2 = "11111111-2222-4333-8444-555555555555";
const ack = (id) => JSON.stringify({ jsonrpc: "2.0", id: 1, result: id });
const CAPTURE_ARB = ARB[0].raw;

/** Deterministic PRNG (mulberry32). */
function rng(seed) {
  let a = seed >>> 0;
  return () => { a = (a + 0x6d2b79f5) >>> 0; let t = a; t = Math.imul(t ^ (t >>> 15), t | 1); t ^= t + Math.imul(t ^ (t >>> 7), t | 61); return ((t ^ (t >>> 14)) >>> 0) / 2 ** 32; };
}

/** An auction frame: `src` (Base capture by default) with id, report seconds, subscription and optional edits. */
function frame(id, reportSec, { sub = SUB, src = BASE[0].raw, fn = null } = {}) {
  const m = JSON.parse(withReportTs(src, reportSec));
  m.params.result.auction_id = id; m.params.subscription = sub;
  if (fn) fn(m.params.result.partial_user_operation, m.params.result, m.params);
  return JSON.stringify(m);
}

/** A subscribed client on a fake socket whose wall and monotonic clocks read the simulated time `h.t` (wall may be overridden). */
function client(opts = {}) {
  const W = fakeWs();
  const h = { t: FIX_NOW, wall: null, got: [], refused: [] };
  h.c = createAtlasSvrClient({ WebSocketImpl: W, now: () => (h.wall === null ? h.t : h.wall()), monotonicNow: () => h.t, reconnectDelayMs: 1, maxReconnectDelayMs: 2,
    closeGraceMs: 10, staleAfterMs: Number.MAX_SAFE_INTEGER, // stall detection is not under test here (the liveness test sets it)
    onAuction: (a) => h.got.push(a), onRefusal: (r) => h.refused.push(r.code), ...opts });
  h.sock = W.all[0]; h.sock.open(); h.sock.msg(ACK.raw);
  h.send = (raw) => { h.sock.msg(raw); return h.refused.at(-1); };
  h.last = () => h.refused.at(-1);
  return h;
}
const sec = (ms) => Math.floor(ms / 1_000);

test("R7b defaults: maxReportAgeMs 10 min, maxReportSkewMs 2 min, dedupWindowMs = 2 x age + skew; DEDUP_FULL is gone", () => {
  const h = client();
  const st = h.c.stats();
  assert.deepEqual([st.maxReportAgeMs, st.maxReportSkewMs, st.dedupWindowMs, st.seenCap], [AGE, SKEW, WINDOW, 65_536]);
  assert.equal(REFUSAL.DEDUP_FULL, undefined);
  assert.equal(st.dedupFull, undefined);
  for (const k of ["AUCTION_STALE", "AUCTION_FUTURE", "AUCTION_CLOCK_UNAVAILABLE", "REPORT_TIMESTAMP_MISSING"]) assert.equal(REFUSAL[k], k);
  const custom = createAtlasSvrClient({ WebSocketImpl: fakeWs(), now: () => FIX_NOW, maxReportAgeMs: 60_000, maxReportSkewMs: 5_000 });
  assert.equal(custom.stats().dedupWindowMs, 125_000, "the default window follows the configured bounds");
  assert.throws(() => createAtlasSvrClient({ WebSocketImpl: fakeWs(), now: () => FIX_NOW, maxReportAgeMs: 60_000, dedupWindowMs: 59_999 }), /dedupWindowMs must be >= maxReportAgeMs/);
  custom.close(); h.c.close();
});

test("R7b rule 1: boundaries are exact (age == 10 min accepted, +1 ms AUCTION_STALE; +2 min ahead accepted, +1 s AUCTION_FUTURE)", () => {
  const R = sec(FIX_NOW) + 1; // after the start reading, so R + 10 min is ahead of the high-water mark
  const h = client();
  h.t = R * 1_000 + AGE; h.send(frame(uuid(1), R));
  assert.equal(h.got.length, 1, "exactly maxReportAgeMs old is fresh");
  h.t += 1; h.send(frame(uuid(2), R));
  assert.equal(h.last(), REFUSAL.AUCTION_STALE);
  h.c.close();
  const g = client();
  g.t = FIX_NOW - (FIX_NOW % 1_000); // whole second: report ms are whole seconds
  g.send(frame(uuid(4), sec(g.t) + SKEW / 1_000));
  assert.equal(g.got.length, 1, "exactly maxReportSkewMs ahead is accepted");
  g.send(frame(uuid(5), sec(g.t) + SKEW / 1_000 + 1));
  assert.equal(g.last(), REFUSAL.AUCTION_FUTURE);
  assert.equal(g.c.stats().auctions, 1);
  g.c.close();
});

test("R7b rule 1: stale / future frames are counted, never written and NOT liveness (a peer replaying old auctions cannot mask a stall)", () => {
  for (const kind of ["stale", "future", "control: fresh"]) {
    const h = client({ staleAfterMs: 120_000, checkIntervalMs: 5_000 });
    let stall = null;
    for (let s = 5_000; s <= 200_000 && stall === null; s += 5_000) {
      h.t = FIX_NOW + s;
      const R = kind === "stale" ? sec(h.t) - 11 * 60 : kind === "future" ? sec(h.t) + 3 * 60 : sec(h.t) - 12;
      h.send(frame(uuid(1_000 + s / 5_000), R));
      if (h.c.checkStale().code === REFUSAL.STREAM_STALE) stall = s;
    }
    const st = h.c.stats();
    h.c.close();
    if (kind === "control: fresh") { assert.equal(stall, null); assert.equal(st.auctions, 40); continue; }
    assert.equal(stall, 125_000, `${kind}: stall detection was delayed by refused frames`);
    assert.equal(st.auctions, 0);
    assert.equal(st.refusals[kind === "stale" ? "AUCTION_STALE" : "AUCTION_FUTURE"], 25);
    assert.equal(st.seen, 0, "a refused frame holds no memory");
  }
});

test("R7b rule 2: an id is held for the window, then evicted; its replay with the OLD report is AUCTION_STALE, with a NEW report it is a new row", () => {
  const h = client();
  const R0 = sec(FIX_NOW) - 12;
  h.send(frame(uuid(7), R0));
  assert.equal(h.got.length, 1);
  h.t = FIX_NOW + 5 * MIN; h.send(frame(uuid(7), R0));
  assert.equal(h.last(), REFUSAL.DUPLICATE_AUCTION, "inside the freshness bound: the held id is a duplicate");
  h.send(frame(uuid(7), R0 + 60));
  assert.equal(h.last(), REFUSAL.AUCTION_REPLAY_CHANGED, "inside the window a new report under a held id is a changed replay, never a second row");
  h.t = FIX_NOW + 15 * MIN; h.send(frame(uuid(7), R0));
  assert.equal(h.last(), REFUSAL.AUCTION_STALE, "past the freshness bound, still held: stale first");
  h.t = R0 * 1_000 + WINDOW + 1; h.c.checkStale();
  assert.equal(h.c.stats().seen, 0, "a quiet stream releases the id once its report leaves the window");
  assert.equal(h.c.stats().dedupEvicted, 1);
  h.send(frame(uuid(7), R0));
  assert.equal(h.last(), REFUSAL.AUCTION_STALE, "the evicted id's replay with its old report is refused by rule 1");
  h.t += 7 * 24 * 60 * MIN; h.send(frame(uuid(7), R0));
  assert.equal(h.last(), REFUSAL.AUCTION_STALE, "a week later too");
  h.send(frame(uuid(7), sec(h.t) - 12));
  assert.equal(h.got.length, 2, "identity rule: a NEW report after the window is new content, one new row");
  assert.notEqual(h.got[1].rawReportSha256, h.got[0].rawReportSha256);
  assert.equal(h.c.stats().rateDeclined, 0);
  h.c.close();
});

test("R7b: a timestamp anywhere outside the report bytes cannot bypass rule 1 (evicted id, old report, forged fresh fields)", () => {
  const h = client();
  const R0 = sec(FIX_NOW) - 12;
  h.send(frame(uuid(9), R0));
  h.t = R0 * 1_000 + WINDOW + 1; h.c.checkStale();
  assert.equal(h.c.stats().seen, 0);
  const fresh = sec(h.t);
  const forged = [
    ["hints.observationsTimestamp", (u) => { u.hints.observationsTimestamp = fresh; }],
    ["hints.reportTimestamp (hex)", (u) => { u.hints.reportTimestamp = `0x${fresh.toString(16)}`; }],
    ["hints.timestamp + hints.validFromTimestamp", (u) => { u.hints.timestamp = String(fresh); u.hints.validFromTimestamp = fresh; }],
  ];
  for (const [label, fn] of forged) {
    h.send(frame(uuid(9), R0, { fn }));
    assert.equal(h.last(), REFUSAL.AUCTION_STALE, label);
  }
  for (const [label, fn, code] of [
    ["result.reportTimestamp", (_u, r) => { r.reportTimestamp = fresh; }, REFUSAL.UNKNOWN_FIELD],
    ["partial_user_operation.timestamp", (u) => { u.timestamp = fresh; }, REFUSAL.UNKNOWN_FIELD],
    // R10: params must be exactly {subscription, result} (the live feed sends nothing else): refused before any window.
    ["params.reportTimestamp (envelope)", (_u, _r, p) => { p.reportTimestamp = fresh; }, REFUSAL.MALFORMED_ENVELOPE],
    // R9: a report or forwardData that does not decode exactly is refused before any window is consulted.
    ["rawReport bytes appended after word 0", (u) => { u.hints.rawReport += fresh.toString(16).padStart(64, "0"); }, REFUSAL.REPORT_ABI_INVALID],
    ["forwardData carries a fresh word", (u) => { u.hints.forwardData = `0x${fresh.toString(16).padStart(64, "0")}`; }, REFUSAL.NOT_SVR_FORWARD],
  ]) { h.send(frame(uuid(9), R0, { fn })); assert.equal(h.last(), code, label); }
  assert.equal(h.got.length, 1, "no forged frame was written");
  // The report bytes ARE the source: without a fully decoded report (uint32 observation timestamp in word 0) a frame
  // cannot be windowed (R9: anything but an absent report is REPORT_ABI_INVALID from the shared decoder).
  for (const [label, fn, code] of [
    ["no rawReport", (u) => { delete u.hints.rawReport; }, REFUSAL.REPORT_TIMESTAMP_MISSING],
    ["rawReport shorter than one word", (u) => { u.hints.rawReport = "0x1234"; }, REFUSAL.REPORT_ABI_INVALID],
    ["word 0 >= 2^32", (u) => { u.hints.rawReport = `0x${(2n ** 32n).toString(16).padStart(64, "0")}${u.hints.rawReport.slice(66)}`; }, REFUSAL.REPORT_ABI_INVALID],
  ]) { h.send(frame(uuid(10), fresh, { fn })); assert.equal(h.last(), code, label); }
  assert.equal(h.c.stats().seen, 0);
  h.c.close();
});

test("R7b clock: an unreadable wall clock is AUCTION_CLOCK_UNAVAILABLE (never accepted, not liveness); a backward step cannot reopen a window", () => {
  const h = client();
  const R0 = sec(FIX_NOW) - 12;
  for (const bad of [() => NaN, () => { throw new Error("clock"); }, () => "1796786644735", () => -1, () => Promise.resolve(FIX_NOW)]) {
    h.wall = bad;
    h.send(frame(uuid(20), R0));
    assert.equal(h.last(), REFUSAL.AUCTION_CLOCK_UNAVAILABLE);
  }
  h.wall = null;
  assert.equal(h.c.stats().auctions, 0);
  assert.equal(h.c.stats().refusals.AUCTION_CLOCK_UNAVAILABLE, 5);
  h.send(frame(uuid(20), R0));
  assert.equal(h.got.length, 1, "recovers with the clock");
  // Evict it, then step the wall clock back one hour: the high-water mark still judges the old report stale.
  h.t = R0 * 1_000 + WINDOW + 1; h.c.checkStale();
  assert.equal(h.c.stats().seen, 0);
  const high = h.t;
  h.wall = () => high - 60 * MIN;
  h.send(frame(uuid(20), R0));
  assert.equal(h.last(), REFUSAL.AUCTION_STALE, "a backward wall step (BAD_CLOCK) cannot make an evicted id's old report fresh");
  assert.ok(h.c.stats().refusals.BAD_CLOCK >= 1);
  h.send(frame(uuid(21), sec(high) - 12));
  assert.equal(h.got.at(-1).auctionId, uuid(21), "a report fresh against the high-water mark is still accepted after a small or large step back");
  // A forward glitch fails closed: until real time catches up, real-time reports look old (counted, visible in status).
  h.wall = () => high + 24 * 60 * MIN;
  h.send(frame(uuid(22), sec(high) - 12));
  assert.equal(h.last(), REFUSAL.AUCTION_STALE);
  assert.equal(h.c.stats().wallHighMs, high + 24 * 60 * MIN);
  h.c.close();
});

test("R7b long run: 30 simulated days at the measured live rate (57 Arbitrum + 43 Base per 10 min) stay far below the cap, never refuse a fresh auction, never write an id twice", () => {
  const r = rng(20261209);
  const W = fakeWs();
  let t = FIX_NOW;
  const got = new Set(); let dupRows = 0; let outcome = null;
  const c = createAtlasSvrClient({ WebSocketImpl: W, now: () => t, monotonicNow: () => t, onRefusal: (x) => { outcome = x.code; },
    onAuction: (a) => { outcome = "fresh"; const k = `${a.chainId}|${a.auctionId}`; if (got.has(k)) dupRows++; got.add(k); } });
  const sock = W.all[0]; sock.open(); sock.msg(ACK.raw);
  // Fast templates: the frame text with the auction id and report word 0 spliced in (the same bytes JSON.stringify would give).
  // R9: word 0 appears twice (hints.rawReport and the same report inside hints.forwardData); both are spliced.
  const MARK = 0xfedcba98; const MARK_WORD = MARK.toString(16).padStart(64, "0");
  const tpl = (raw) => {
    const parts = frame("AID-MARK", MARK, { src: raw }).split("AID-MARK");
    assert.equal(parts.length, 2);
    const tail = parts[1].split(MARK_WORD);
    assert.equal(tail.length, 3, "word 0 in rawReport and in forwardData");
    return [parts[0], ...tail];
  };
  const chains = [{ id: 42161, per10: 57, tpl: tpl(CAPTURE_ARB), next: FIX_NOW }, { id: 8453, per10: 43, tpl: tpl(BASE[0].raw), next: FIX_NOW }];
  const mk = (ch, n, reportSec) => { const w = reportSec.toString(16).padStart(64, "0"); return `${ch.tpl[0]}${uuid(n).slice(0, 24)}${n.toString(16).padStart(12, "0")}${ch.tpl[1]}${w}${ch.tpl[2]}${w}${ch.tpl[3]}`; };
  const END = FIX_NOW + 30 * 24 * 60 * MIN;
  const pending = []; // {at, raw, expect}
  const expectCount = { fresh: 0, DUPLICATE_AUCTION: 0, AUCTION_STALE: 0, AUCTION_REPLAY_CHANGED: 0 };
  let n = 0; let nextCheck = FIX_NOW + 5_000; let maxHeld = { 8453: 0, 42161: 0 }; let nextSample = FIX_NOW;
  const deliver = (raw, expect) => {
    outcome = null;
    sock.msg(raw);
    if (outcome !== expect) assert.fail(`${expect} expected, got ${outcome} at t+${t - FIX_NOW} ms`);
    expectCount[expect]++;
  };
  const started = Date.now();
  while (true) {
    const ch = chains[0].next <= chains[1].next ? chains[0] : chains[1];
    if (ch.next > END) break;
    const at = ch.next;
    // Status timer (checkStale every 5 s) and due replays up to `at`, in time order.
    pending.sort((a, b) => a.at - b.at);
    while (nextCheck <= at || (pending.length && pending[0].at <= at)) {
      if (pending.length && pending[0].at <= nextCheck) { const p = pending.shift(); t = p.at; deliver(p.raw, p.expect); continue; }
      t = nextCheck; nextCheck += 5_000;
      assert.notEqual(c.checkStale().code, REFUSAL.STREAM_STALE, "the live-rate stream stalled");
    }
    t = at;
    const reportSec = sec(t - 11_000 - Math.floor(r() * 3_000)); // measured receipt lag ~12.4-13.0 s
    const id = ++n; const raw = mk(ch, id, reportSec);
    deliver(raw, "fresh");
    const u = r();
    if (u < 0.05) pending.push({ at: t + Math.floor(r() * 30_000), raw, expect: "DUPLICATE_AUCTION" }); // reconnect replay
    else if (u < 0.06) pending.push({ at: t + 25 * MIN + Math.floor(r() * 35 * MIN), raw, expect: "AUCTION_STALE" }); // replay after eviction
    else if (u < 0.07) pending.push({ at: t + Math.floor(r() * 60_000), raw: mk(ch, id, reportSec + 1), expect: "AUCTION_REPLAY_CHANGED" }); // new report, same id
    ch.next = at + Math.floor((600_000 / ch.per10) * (0.5 + r()));
    if (t >= nextSample) { const held = c.stats().dedupHeld; for (const k of Object.keys(maxHeld)) maxHeld[k] = Math.max(maxHeld[k], held[k] ?? 0); nextSample = t + 10 * MIN; }
  }
  const st = c.stats();
  console.log(`30-day sim: ${n} auctions, ${JSON.stringify(expectCount)}, max held ${JSON.stringify(maxHeld)}, evicted ${st.dedupEvicted}, ${Date.now() - started} ms`);
  assert.ok(n > 400_000, `${n} auctions`);
  assert.equal(st.auctions, n, "every fresh auction was written");
  assert.equal(dupRows, 0, "an auction id was written twice");
  assert.equal(st.rateDeclined, 0, "the memory cap was never touched: no fresh auction declined");
  assert.ok(maxHeld[42161] <= 2 * 57 * 2.2 && maxHeld[8453] <= 2 * 43 * 2.2, `held ids per chain ${JSON.stringify(maxHeld)} (window ~2.2 x per-10-min rate)`);
  assert.ok(st.seen < 1_000, `the de-dup map stays bounded: ${st.seen}`);
  assert.ok(st.dedupEvicted > n - 1_000);
  for (const k of ["DUPLICATE_AUCTION", "AUCTION_STALE", "AUCTION_REPLAY_CHANGED"]) assert.ok(expectCount[k] > 1_000, `${k} exercised ${expectCount[k]} times`);
  assert.equal(st.internalErrors, 0);
  c.close();
});

test("R7b property: 300 random arrival orders, report skews, wall-clock walks (back steps, unreadable readings) and replays keep the identity rule", () => {
  let accepts = 0; let reAccepts = 0;
  for (let seed = 1; seed <= 300; seed++) {
    const r = rng(7_000 + seed);
    const W = fakeWs();
    let wallTrue = FIX_NOW; let wallRead = FIX_NOW; let unreadable = false; let mono = 0; let H = FIX_NOW;
    const rows = []; // {key, reportMs, sha, H}
    const c = createAtlasSvrClient({ WebSocketImpl: W, monotonicNow: () => mono, now: () => {
      if (unreadable) return NaN;
      H = Math.max(H, wallRead); return wallRead;
    }, onAuction: (a) => rows.push({ key: `${a.chainId}|${a.auctionId}`, reportMs: a.reportTimestamp * 1_000, sha: a.rawReportSha256, H }) });
    const sock = W.all[0]; sock.open(); sock.msg(ACK.raw);
    const ids = Array.from({ length: 2 + Math.floor(r() * 10) }, (_, i) => ({ id: uuid(seed * 100 + i), src: r() < 0.5 ? BASE[0].raw : CAPTURE_ARB, sent: [] }));
    const tag = `seed ${seed}`;
    let frames = 0;
    for (let step = 0; step < 80; step++) {
      // The wall clock walks forward 0-5 min; sometimes the READING steps back up to 30 min or is unreadable.
      wallTrue += Math.floor(r() * (r() < 0.2 ? 5 * MIN : 20_000)); mono += 1_000;
      const q = r();
      unreadable = q < 0.05;
      wallRead = q < 0.15 && !unreadable ? wallTrue - Math.floor(r() * 30 * MIN) : wallTrue;
      const x = pick(r, ids);
      let reportSec; let fn = null;
      const kind = x.sent.length === 0 ? "first" : pick(r, ["identical", "identical", "old", "new report", "deadline", "skewed"]);
      if (kind === "first" || kind === "new report") reportSec = sec(wallTrue) - Math.floor(r() * 15);
      else if (kind === "skewed") reportSec = sec(wallTrue) + Math.floor((r() - 0.5) * 30 * 60); // +-15 min around true time
      else reportSec = pick(r, x.sent).reportSec;
      if (kind === "deadline") fn = (u) => { u.deadline = `0x${(BigInt(u.deadline) + 1n).toString(16)}`; };
      const before = rows.length;
      const Hbefore = Math.max(H, unreadable ? H : wallRead);
      sock.msg(frame(x.id, reportSec, { src: x.src, fn })); frames++;
      x.sent.push({ reportSec });
      // A first frame (never accepted id) that is fresh against the high-water mark with a readable clock is always accepted.
      const fresh = !unreadable && Hbefore - reportSec * 1_000 <= AGE && reportSec * 1_000 - Hbefore <= SKEW;
      if (kind === "first" && fresh) assert.equal(rows.length, before + 1, `a fresh first auction was refused: ${tag} step ${step}`);
    }
    // 1. every accepted row was fresh against the high-water mark at acceptance.
    for (const w of rows) assert.ok(w.H - w.reportMs <= AGE && w.reportMs - w.H <= SKEW, `a stale / future report was written: ${tag}`);
    // 2. identity rule: a (chain, id) written twice only with a different report, after the first left the window.
    const byKey = new Map();
    for (const w of rows) {
      const prev = byKey.get(w.key);
      if (prev) {
        reAccepts++;
        assert.notEqual(prev.sha, w.sha, `the same report was written twice: ${tag}`);
        assert.ok(w.H - prev.reportMs > WINDOW, `a second row inside the window: ${tag}`);
      }
      byKey.set(w.key, w);
    }
    accepts += rows.length;
    // 3. every frame is written once or refused by name.
    const st = c.stats();
    const named = ["DUPLICATE_AUCTION", "AUCTION_REPLAY_CHANGED", "AUCTION_STALE", "AUCTION_FUTURE", "AUCTION_CLOCK_UNAVAILABLE"].reduce((a, k) => a + (st.refusals[k] ?? 0), 0);
    assert.equal(st.auctions + named, frames, `unaccounted frame: ${tag} ${JSON.stringify(st.refusals)}`);
    assert.equal(st.auctions, rows.length);
    assert.equal(st.rateDeclined, 0, tag);
    assert.equal(st.internalErrors, 0, tag);
    c.close();
  }
  console.log(`rule D property: 300 seeds, ${accepts} rows, ${reAccepts} legitimate re-acceptances (new report after the window)`);
  assert.ok(reAccepts > 0, "the property never exercised a re-acceptance after the window");
});

function pick(r, arr) { return arr[Math.floor(r() * arr.length)]; }

test("R7b: a reconnect keeps the window (dedup state is per process, never per socket)", async () => {
  const h = client();
  const R0 = sec(FIX_NOW) - 12;
  h.send(frame(uuid(30), R0));
  h.sock.closed = true; h.sock.onclose?.({ code: 1006 });
  const W = h.sock.constructor;
  for (let i = 0; i < 200 && W.all.length < 2; i++) await new Promise((res) => setTimeout(res, 2));
  h.sock = W.all.at(-1); h.sock.open(); h.sock.msg(ack(SUB2));
  h.send(frame(uuid(30), R0, { sub: SUB2 }));
  assert.equal(h.last(), REFUSAL.DUPLICATE_AUCTION);
  assert.equal(h.got.length, 1);
  h.c.close();
});
