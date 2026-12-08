/**
 * W69 PR #821 round 4 (OpenAI re-review of 35078b53, findings 1-3), Lane B: ONE publish invariant for every complete frame.
 *   (a) every agreed read's context slot >= the frame's floor (the highest slot among its trades);
 *   (b) the agreed reserves == the create's reserves plus every trade the frame itself carries;
 *   (c) the frame carries every trade since the create (never truncated; over the cap -> TRADE_HISTORY_OVERFLOW).
 * The three reviewer repros are permanent tests (each fails on 35078b53), the invariant is unit-tested as a pure function,
 * and a seeded property test drives random chains (bursts, out-of-order arrival, dropped trades, provider lag / lead,
 * chains over the cap) through the production wiring and checks every published complete frame against GROUND TRUTH
 * (the generator's own chain), not against the code under test. Disarmed; nothing is signed or sent.
 */
import assert from 'node:assert/strict';
import test from 'node:test';

import { fastShield } from '../../fast_shield.mjs';
import { base58Encode } from '../../pump_event_decoder.mjs';
import * as enricherModule from '../../pump_evidence_enricher.mjs';
import { C, CREATE, DEV, S1, S2, addr, at, frameTo, honestHistories, midRead, reserves, stream, trade, verdicts, whenReads } from './w69_meme_stream_fixture.mjs';

const L = C.slot;
const { curveStateKey } = enricherModule;
const tradesOf = (f) => f.events.filter((e) => e.kind === 'buy' || e.kind === 'sell');
const evidenceSlots = (f) => f.events.filter((e) => e.source).flatMap((e) => Object.values(e.source).map((s) => s.slot));
/** One step along the pump curve: `tokens` bought (positive) or sold (negative). */
const step = (r, tokens) => reserves(r.realTokenReserves - tokens);

// ---------------------------------------------------------------------------------------------------------------------
// The invariant itself (pure)
// ---------------------------------------------------------------------------------------------------------------------
test('frameAlignment: (a) floor, (b) reserves the frame\'s own trades reach, (c) no truncated history; null only when all hold', () => {
  const { frameAlignment } = enricherModule;
  assert.equal(typeof frameAlignment, 'function', 'one exported invariant');
  const frame = frameTo(S1, { slot: L + 1 }); // create + dev buy (slot L) + one buy DEV -> S1 (slot L + 1)
  // round 8: every provider's chain history for the frame (honest here; chainHistoryRefusal is tested in the r8 suite)
  const ev = (state, minSlot) => ({ minSlot, summary: { curve: Object.fromEntries(Object.entries(state).map(([k, v]) => [k, v.toString()])) }, histories: honestHistories(frame) });
  assert.equal(frameAlignment(frame, ev(S1, L + 1)), null);
  assert.equal(frameAlignment(frame, ev(S1, L)), 'STALE_READ', '(a) evidence below the floor (the buy\'s slot)');
  assert.equal(frameAlignment(frame, ev(DEV, L + 1)), 'STREAM_TRADE_GAP', '(b) curve the frame\'s trades do not reach');
  assert.equal(frameAlignment(frame, ev(S2, L + 1)), 'STREAM_TRADE_GAP', '(b) curve past the frame\'s trades');
  const dropped = { ...frame, events: frame.events.filter((e) => e !== tradesOf(frame)[0]) };
  assert.equal(frameAlignment(dropped, ev(S1, L + 1)), 'STREAM_TRADE_GAP', '(b)/(c) one trade missing from the list');
  const over = { ...frame, candidateSource: { ...frame.candidateSource, historyOverflow: true } };
  assert.equal(frameAlignment(over, ev(S1, L + 1)), 'TRADE_HISTORY_OVERFLOW', '(c)');
  const noRoot = { ...frame, candidateSource: { ...frame.candidateSource, curveRoot: undefined } };
  assert.equal(frameAlignment(noRoot, ev(S1, L + 1)), 'STREAM_TRADE_GAP', 'no create reserves: nothing to prove (b) from');
});

// ---------------------------------------------------------------------------------------------------------------------
// Reviewer repro 1 (P1): a rebuilt frame never completes on evidence below its own floor
// ---------------------------------------------------------------------------------------------------------------------
const lateBuy = (slot, head) => ({ ...trade(DEV, S1, { slot }), when: async (c) => { await whenReads(c.rpc, 6, 15); if (head) c.slot(head); c.deliver(); } });

test('R1 floor bypass: providers at slot L already show a buy stamped L + 1 -> never complete (STALE_READ); control at L + 1 completes', async () => {
  const bypass = await stream({ notes: [CREATE, lateBuy(L + 1)], curve: S1, headSlot: L, enricherOptions: { lagRetryMs: 0 } });
  assert.equal(bypass.frames.some((f) => f.complete), false, 'no complete frame on slot-L evidence for a slot-(L + 1) trade');
  assert.deepEqual(verdicts(bypass), ['STALE_READ'], 'one frame at the newest tip, re-read fresh at its floor, refused');
  assert.equal(tradesOf(bypass.frames[0]).length, 2);

  const control = await stream({ notes: [CREATE, lateBuy(L + 1)], curve: S1, headSlot: L + 1, enricherOptions: { lagRetryMs: 0 } });
  assert.deepEqual(verdicts(control), ['complete']);
  assert.equal(tradesOf(control.frames[0]).length, 2);
  assert.ok(evidenceSlots(control.frames[0]).every((s) => s >= L + 1), 'every read at or above the buy slot');
  assert.equal(control.frames[0].enrichment.curve.realTokenReserves, S1.realTokenReserves.toString());

  const expires = await stream({ notes: [CREATE, lateBuy(L + 2, L + 10)], curve: S1, headSlot: L + 1, enricherOptions: { lagRetryMs: 0 } });
  assert.equal(expires.frames.some((f) => f.complete), false, 'a buy above every read slot, head far ahead');
});

// ---------------------------------------------------------------------------------------------------------------------
// Reviewer repro 2 (P1): the trade list is never truncated under a complete verdict
// ---------------------------------------------------------------------------------------------------------------------
/** create (dev buy, slot L) + a peer buy in the launch slot + `count - 1` buys in the next slot; returns notes and final state. */
function launchSlotPeer(count) {
  let tip = DEV;
  const notes = [CREATE];
  for (let i = 0; i < count; i++) {
    const next = i === 0 ? S1 : step(tip, 3_000_000_000n);
    notes.push(trade(tip, next, { slot: i === 0 ? L : L + 1, receivedAtMs: at(600) }));
    tip = next;
  }
  return { notes, tip };
}

test('R2 history shield: 66 linked trades (launch-slot peer buy first) -> TRADE_HISTORY_OVERFLOW, never a complete 64-trade frame', async () => {
  const over = launchSlotPeer(65); // + the create's dev buy = 66 trades > maxEventsPerMarket (64)
  const r = await stream({ notes: over.notes, curve: over.tip });
  assert.equal(r.frames.some((f) => f.complete), false, 'a truncated history is never complete');
  assert.ok(r.frames.length >= 1);
  for (const f of r.frames) {
    assert.equal(f.enrichment.reason, 'TRADE_HISTORY_OVERFLOW');
    assert.equal(fastShield(f).allowed, false, 'the shield refuses the incomplete frame');
  }
  // the dev buy + 64 trades (the reviewer's "evicted trades" replay): also over the cap
  let tip = DEV;
  const notes = [CREATE];
  for (let i = 0; i < 64; i++) { const next = step(tip, 3_000_000_000n); notes.push(trade(tip, next, { receivedAtMs: at(600) })); tip = next; }
  assert.deepEqual([...new Set(verdicts(await stream({ notes, curve: tip })))], ['TRADE_HISTORY_OVERFLOW']);

  // control at the cap: 64 trades complete, the launch-slot peer buy is in the list, the shield refuses same_block_bundle
  const full = launchSlotPeer(63);
  const ok = await stream({ notes: full.notes, curve: full.tip });
  const done = ok.frames.filter((f) => f.complete);
  assert.equal(done.length, 1, verdicts(ok).join());
  assert.equal(tradesOf(done[0]).length, 64);
  assert.deepEqual(fastShield(done[0]).risks, ['same_block_bundle']);
});

// ---------------------------------------------------------------------------------------------------------------------
// Reviewer repro 3 (P2): a burst while a frame waits -> ONE frame at the newest tip (fresh bounded read), never two refusals
// ---------------------------------------------------------------------------------------------------------------------
function burst(onBurst = () => {}) {
  let release;
  const released = new Promise((r) => { release = r; });
  let sendFirst;
  const b1 = { ...trade(DEV, S1), when: async (c) => { sendFirst = c.deliver; await released; } };
  const b2 = { ...trade(S1, S2), when: async (c) => { await whenReads(c.rpc, 6, 15); onBurst(); sendFirst(); c.deliver(); release(); } };
  return [CREATE, b1, b2];
}

test('R3 burst: DEV -> S1 and S1 -> S2 land together while the create frame waits -> one frame at S2 (complete once the providers show S2)', async () => {
  let state = S1; // the providers move with the chain: S1 when the create frame reads, S2 once the burst landed
  const live = await stream({ notes: burst(() => { state = S2; }), curve: () => state, enricherOptions: { lagRetryMs: 5 } });
  assert.deepEqual(verdicts(live), ['complete'], 'one usable frame');
  assert.equal(live.frames[0].candidateSource.curveTip.state, curveStateKey(S2), 'published at the NEWEST tip');
  assert.equal(tradesOf(live.frames[0]).length, 3);
  assert.equal(live.stats.enricher.superseded >= 1, true, 'the queued S2 frame was the same tip: superseded, not re-read');

  // the reviewer's exact replay: providers stay at S1. The newest tip (S2) is re-read on the bounded budget and refused
  // once; the S1 prefix is NOT published (it would hide the delivered S1 -> S2 trade from the shield). One frame, not two.
  const stuck = await stream({ notes: burst(), curve: S1, enricherOptions: { lagRetryMs: 5 } });
  assert.deepEqual(verdicts(stuck), ['STALE_READ']);
  assert.equal(tradesOf(stuck.frames[0]).length, 3);
});

// ---------------------------------------------------------------------------------------------------------------------
// Property: no published complete frame ever violates (a), (b) or (c), against the generator's ground truth
// ---------------------------------------------------------------------------------------------------------------------
function prng(seed) {
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6d2b79f5) >>> 0;
    let t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4_294_967_296;
  };
}

/**
 * A random honest chain after the create's dev buy: distinct states (buys and sells), non-decreasing slots. `cycle`
 * (round 5): it starts DEV -> A -> B -> A (a buy and a sell back), so dropping DEV -> A leaves a delivered pair that nets
 * to zero from a state the create never reaches.
 */
function randomChain(rand, length, cycle = false) {
  const states = [DEV];
  const slots = [L];
  const seen = new Set([DEV.realTokenReserves]);
  if (cycle) {
    const a = step(DEV, BigInt(1 + Math.floor(rand() * 4)) * 1_000_000_000_000n);
    const b = step(a, BigInt(1 + Math.floor(rand() * 4)) * 1_000_000_000_000n);
    states.push(a, b, a);
    for (let k = 0; k < 3; k++) slots.push(Math.min(L + 3, slots.at(-1) + (rand() < 0.3 ? 1 : 0)));
    seen.add(a.realTokenReserves).add(b.realTokenReserves);
  }
  for (let i = states.length - 1; i < length; i++) {
    let next = null;
    for (let tries = 0; tries < 8 && !next; tries++) {
      const tokens = BigInt(1 + Math.floor(rand() * 8)) * 1_000_000_000_000n * (rand() < 0.25 ? -1n : 1n);
      next = step(states.at(-1), tokens);
      if (seen.has(next.realTokenReserves) || next.realTokenReserves >= DEV.realTokenReserves) next = null; // sells stay below the create
    }
    // every nearby state visited: buy past the deepest one (bounded: a fresh state always exists)
    next ??= reserves([...seen].reduce((a, b) => (b < a ? b : a)) - 1_000_000_000_000n);
    seen.add(next.realTokenReserves);
    states.push(next);
    slots.push(Math.min(L + 3, slots.at(-1) + (rand() < 0.3 ? 1 : 0)));
  }
  return { states, slots };
}

test('property: random chains (bursts, out-of-order, drops, provider lag / lead, over the cap) never publish a complete frame violating (a), (b) or (c)', async (t) => {
  const rand = prng(0x821_04);
  const tally = { cases: 0, cycleCases: 0, midReadCases: 0, preCreateCases: 0, overBufferCases: 0, frames: 0, complete: 0, livenessCases: 0, livenessComplete: 0, refused: {} };
  for (let c = 0; c < 64; c++) {
    // round 6: cases 48+ deliver a burst of 1..12 trades BEFORE the create (the pre-create buffer holds 8 txs per mint);
    // the chain is 8 trades plus one or two net-zero buy / sell pairs, so a dropped tail leaves the carried trades at the
    // providers' reserves. Cases 0..47 draw exactly the numbers they drew before round 6.
    const preBurst = c >= 48;
    const cap = preBurst ? 64 : [3, 5, 64][Math.floor(rand() * 3)];
    const cycle = !preBurst && rand() < 0.15; // round 5 finding 1: a disconnected net-zero pair
    const length = preBurst ? 8 : Math.max(cycle ? 3 : 1, 1 + Math.floor(rand() * (cap + 2)));
    const { states, slots } = randomChain(rand, length, cycle);
    for (let p = preBurst ? 1 + Math.floor(rand() * 2) : 0; p > 0; p--) { // honest net-zero tail: s8 -> x -> s8
      states.push(step(states[8], BigInt(p * 3) * 1_000_000_000_000n), states[8]);
      slots.push(slots.at(-1), slots.at(-1));
    }
    const chainLength = states.length - 1;
    // unique signatures (the fixture's repeated-byte signatures share base58 prefixes every 58 seeds)
    const sig = () => base58Encode(Buffer.from(Array.from({ length: 64 }, (_, k) => (k ? Math.floor(rand() * 256) : 1 + Math.floor(rand() * 255)))));
    const notes = states.slice(1).map((s, i) => ({ ...trade(states[i], s, { slot: slots[i + 1], user: addr(120 + i), receivedAtMs: at(600) }), signature: sig() }));
    const sig20 = new Map([[C.signature.slice(0, 20), 0], ...notes.map((n, i) => [n.signature.slice(0, 20), i + 1])]);
    // delivery: a random cut into an early part (delivered at once) and a late burst (after the first frame's reads)
    const drop = cycle ? 1 : !preBurst && rand() < 0.15 ? 1 + Math.floor(rand() * length) : 0; // a trade never delivered
    const delivered = notes.filter((_, i) => i + 1 !== drop);
    const pre = preBurst ? Math.min(delivered.length, 1 + Math.floor(rand() * 12)) : 0; // round 6: delivered before the create
    const cut = pre + Math.floor(rand() * (delivered.length - pre + 1));
    const early = delivered.slice(0, cut);
    const late = delivered.slice(cut);
    if (!preBurst && rand() < 0.3 && early.length > 1) early.reverse(); // out of order (same-slot ones link by reserves; others pend)
    const orphanFirst = !preBurst && rand() < 0.2 && early.length && early[0].slot >= L; // a trade delivered before its create
    // providers: at the delivered prefix, one transition behind, or already at the end of the chain (ahead of the stream)
    const mode = ['with', 'behind', 'ahead'][Math.floor(rand() * 3)];
    const headSlot = L + Math.floor(rand() * 5); // provider context slot: sometimes below the newest trade slot
    let shown = 0; // index into states the providers show
    const show = (n) => { shown = mode === 'ahead' ? chainLength : Math.max(0, Math.min(chainLength, mode === 'behind' ? n - 1 : n)); };
    const prefixEnd = (list) => { let k = 0; const got = new Set(list.map((n) => sig20.get(n.signature.slice(0, 20)))); while (k < chainLength && got.has(k + 1)) k++; return k; };
    show(prefixEnd(early));
    const lateDelay = Math.floor(rand() * 10);
    // round 5 finding 2: the burst lands while the first frame's reads are in flight (before it publishes), or after them
    const midReads = rand() < 0.4;
    const lateNote = !late.length ? [] : midReads
      ? [midRead(late[0], () => { show(prefixEnd(delivered)); })].map((n) => ({ ...n, when: (ctx) => n.when({ ...ctx, deliver: () => late.forEach(ctx.send) }) }))
      : [{ when: async (ctx) => {
        // round 7: a gap-marked history (over the pre-create buffer) is refused before any read, so there are none to wait for
        await (pre > 8 ? new Promise((resolve) => setTimeout(resolve, lateDelay)) : whenReads(ctx.rpc, 6, lateDelay));
        for (const n of late) ctx.send(n); // one synchronous burst
        show(prefixEnd(delivered));
      } }];
    const before = orphanFirst ? 1 : pre;
    const ordered = [...early.slice(0, before), CREATE, ...early.slice(before)];
    const r = await stream({
      notes: [...ordered, ...lateNote], curve: () => states[shown], headSlot, sourceOptions: { maxEventsPerMarket: cap },
      enricherOptions: { lagRetryMs: 2, streamWaitMs: 25 },
    });
    tally.cases++;
    if (cycle) tally.cycleCases++;
    if (midReads && late.length) tally.midReadCases++;
    if (preBurst) tally.preCreateCases++;
    if (pre > 8) tally.overBufferCases++;
    const honestCase = !drop && mode === 'with' && headSlot >= slots.at(-1) && chainLength + 1 <= cap && pre <= 8; // over 8: refused
    if (honestCase) tally.livenessCases++;
    r.frames.forEach((f, k) => { // (d), round 5: a complete frame carries every trade the stream delivered before it published
      if (!f.complete) return;
      const carried = new Set(tradesOf(f).map((e) => e.ref.split(':')[2]));
      const received = r.deliveredSigs.slice(0, r.deliveredAt[k]).map((s) => s.slice(0, 20)).filter((s) => s !== C.signature.slice(0, 20));
      assert.deepEqual(received.filter((s) => !carried.has(s)), [], `(d) case ${c}: a received trade is missing from a complete frame`);
      // (d), round 6: never complete while the source has received more trades than the frame carries (dropped ones too)
      assert.ok(received.length + 1 <= carried.size, `(d) case ${c}: pre ${pre}, received ${received.length + 1}, carried ${carried.size}`);
    });
    for (const f of r.frames) {
      tally.frames++;
      if (!f.complete) { tally.refused[f.enrichment.reason] = (tally.refused[f.enrichment.reason] ?? 0) + 1; continue; }
      tally.complete++;
      const idx = tradesOf(f).map((e) => sig20.get(e.ref.split(':')[2]));
      const m = idx.length;
      const why = `case ${c}: cap ${cap} length ${chainLength} pre ${pre} cycle ${cycle} drop ${drop} mode ${mode} mid ${midReads} head ${headSlot - L} idx ${idx}`;
      // (c) the frame carries EVERY trade since the create: exactly the chain's first m transitions, at most cap of them
      assert.deepEqual([...idx].sort((x, y) => x - y), Array.from({ length: m }, (_, i) => i), `(c) ${why}`);
      assert.ok(m <= cap, `(c) cap ${why}`);
      // (b) the agreed reserves are exactly the state those m transitions reach
      assert.equal(f.enrichment.curve.realTokenReserves, states[m - 1].realTokenReserves.toString(), `(b) ${why}`);
      assert.equal(f.enrichment.curve.virtualSolReserves, states[m - 1].virtualSolReserves.toString(), `(b) ${why}`);
      // (a) every agreed read is at or above the highest slot among the frame's trades
      const floor = Math.max(...tradesOf(f).map((e) => e.at.slot));
      assert.ok(evidenceSlots(f).every((s) => s >= floor), `(a) ${why}: reads ${evidenceSlots(f)} floor ${floor}`);
    }
    if (honestCase && r.frames.some((f) => f.complete)) tally.livenessComplete++;
  }
  t.diagnostic(`property tally ${JSON.stringify(tally)}`);
  assert.ok(tally.complete > 0, 'the generator reaches complete frames (the property is not vacuous)');
  assert.ok(tally.cycleCases > 0 && tally.midReadCases > 0, 'the round-5 cases are generated');
  assert.ok(tally.overBufferCases > 0 && tally.preCreateCases > tally.overBufferCases, 'round 6: bursts over and at / under the buffer cap');
  assert.equal(tally.livenessComplete, tally.livenessCases, 'every honest in-step case under the cap publishes a complete frame');
});
