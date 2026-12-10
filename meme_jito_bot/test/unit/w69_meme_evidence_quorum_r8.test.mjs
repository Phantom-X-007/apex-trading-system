/**
 * W69 PR #821 round 8 (OpenAI re-review of 9c9518cb, two P1 + one P3), Lane B. Rounds 5-7 tried to prove a frame
 * complete from the relay's own bounded memory (market LRU, dedup FIFO, tombstones); any bound or drop path (eviction,
 * dedup ageing, tombstone pruning, STALE_SLOT) forgot a trade and a partial frame published complete. Now completeness is
 * proven from chain state (round 11: from every provider's confirmed blocks, not the getSignaturesForAddress index;
 * the address-index tests of rounds 8-10 are rewritten at block level in w69_meme_evidence_quorum_r11.test.mjs): the
 * frame must hold exactly the chain's curve-writing transactions from the create. Each repro below fails on 9c9518cb;
 * each control passes on both heads. Disarmed.
 */
import assert from 'node:assert/strict';
import test from 'node:test';

import { PumpCandidateSource } from '../../pump_candidate_source.mjs';
import { base58Decode, base58Encode } from '../../pump_event_decoder.mjs';
import * as enricherModule from '../../pump_evidence_enricher.mjs';
import {
  C, CREATE, DEV, ENV0, FULL_SIG, MINT, at, chainOf, historiesOf, onChain, pct, reserves, stream, trade,
} from './w69_meme_stream_fixture.mjs';

const L = C.slot;
const tradesOf = (f) => f.events.filter((e) => e.kind === 'buy' || e.kind === 'sell');
const ofC = (r) => r.frames.filter((f) => f.launch.asset === MINT);
let counter = 0;
const key = (size) => { const b = Buffer.alloc(size, 31); b.writeUInt32BE(++counter); b.writeUInt32BE(Math.imul(counter, 2_654_435_761) >>> 0, 4); return base58Encode(b); };
/** Mint C's real create (and dev buy) for a fresh mint: every Program data copy of C's mint rewritten. */
function other(slot = L) {
  const [from, to] = [base58Decode(MINT, 32), base58Decode(key(32), 32)];
  const logs = CREATE.logs.map((line) => {
    if (!line.startsWith('Program data: ')) return line;
    const b = Buffer.from(line.slice(14), 'base64');
    for (let i = b.indexOf(from); i !== -1; i = b.indexOf(from, i + 32)) to.copy(b, i);
    return `Program data: ${b.toString('base64')}`;
  });
  return { ...CREATE, slot, signature: key(64), logs, err: null };
}
const fillers = (k, slot = L) => Array.from({ length: k }, () => ({ signature: key(64), slot, logs: [] }));
const S = reserves(pct(7_000));
const fresh = (note) => {
  const signature = key(64);
  FULL_SIG.set(signature.slice(0, 20), signature);
  return { ...note, signature };
};

// ---------------------------------------------------------------------------------------------------------------------
// The two Codex repros (both fail on 9c9518cb)
// ---------------------------------------------------------------------------------------------------------------------
test('P1 repro 1: evict, age dedup, advance 9 slots, prune tombstones, redeliver the create at a newer slot -> never complete short of the chain', async () => {
  const buy = fresh(trade(DEV, S, { slot: L }));
  const sell = fresh(trade(S, DEV, { slot: L }));
  const jump = { when: async (ctx) => { ctx.slot(L + 9); ctx.send(other(L + 9)); ctx.send({ ...CREATE, slot: L + 9 }); } };
  const r = await stream({
    notes: [CREATE, buy, sell, other(), other(), ...fillers(16), jump], curve: DEV, headSlot: L + 10,
    sourceOptions: { maxMarkets: 2, dedupCapacity: 16 },
  });
  const frames = ofC(r);
  assert.ok(frames.length >= 1);
  for (const f of frames) assert.equal(f.complete, false, `complete with ${tradesOf(f).length} of 3 trades on chain`);
  assert.ok(frames.some((f) => f.enrichment.reason === 'CHAIN_HISTORY_MISMATCH'), frames.map((f) => f.enrichment.reason).join());
});

test('P1 repro 2: a buy and its offsetting sell dropped STALE_SLOT -> never complete; the known mint is gap-marked', async () => {
  const buy = fresh(trade(DEV, S, { slot: L + 1 }));
  const sell = fresh(trade(S, DEV, { slot: L + 1 }));
  const stalePair = { when: async (ctx) => { ctx.slot(L + 10); ctx.send(buy); ctx.send(sell); } };
  const r = await stream({ notes: [CREATE, stalePair], curve: DEV, headSlot: L + 10, sourceOptions: { maxMarkets: 2, dedupCapacity: 16 } });
  assert.equal(r.stats.source.refused.STALE_SLOT, 2);
  assert.equal(ofC(r).some((f) => f.complete), false, ofC(r).map((f) => `${f.complete}:${f.enrichment.reason}:${tradesOf(f).length}`).join());
  assert.equal(r.source.frameNow(MINT).candidateSource.historyGap, true, 'defence in depth: a STALE_SLOT drop gap-marks a tracked mint');
  // control: the same pair one slot later is fresh (head L + 10, maxSlotLag 8) and completes with all three trades
  const ok = await stream({
    notes: [CREATE, { when: async (ctx) => { ctx.slot(L + 10); ctx.send(fresh(trade(DEV, S, { slot: L + 2 }))); ctx.send(fresh(trade(S, DEV, { slot: L + 2 }))); } }],
    curve: DEV, headSlot: L + 10, sourceOptions: { maxMarkets: 2, dedupCapacity: 16 },
  });
  assert.ok(ofC(ok).some((f) => f.complete && tradesOf(f).length === 3), ofC(ok).map((f) => `${f.complete}:${f.enrichment.reason}:${tradesOf(f).length}`).join());
});

test('P3: no tombstone cap: 8,194 unrelated mints never gap-mark a fresh mint (its honest frame completes)', async () => {
  const src = new PumpCandidateSource({ env: ENV0, maxMarkets: 1, dedupCapacity: 16 });
  for (let i = 0; i < 8_194; i++) assert.equal(src.ingestLogs(other()).frames.length, 1);
  src.ingestLogs({ ...CREATE, err: null });
  assert.equal(src.frameNow(MINT).candidateSource.historyGap, false);
  const r = await stream({ notes: [...Array.from({ length: 64 }, () => other()), CREATE], curve: DEV, sourceOptions: { maxMarkets: 1, dedupCapacity: 16 } });
  assert.deepEqual(ofC(r).map((f) => f.complete), [true]);
});

test('honest controls: create + buy + offsetting sell complete with all 3 trades at maxMarkets 1 and 2 (24 streams)', async (t) => {
  let streams = 0;
  let frames = 0;
  let refused = 0;
  for (const maxMarkets of [1, 2]) {
    for (let i = 0; i < 12; i++) {
      const r = await stream({ notes: [CREATE, fresh(trade(DEV, S)), fresh(trade(S, DEV))], curve: DEV, sourceOptions: { maxMarkets, dedupCapacity: 16 } });
      const mine = ofC(r);
      assert.ok(mine.some((f) => f.complete && tradesOf(f).length === 3), mine.map((f) => f.enrichment.reason).join());
      streams++;
      frames += mine.length;
      refused += mine.filter((f) => !f.complete).length;
    }
  }
  t.diagnostic(`honest controls: ${streams} streams, ${frames} frames, ${refused} refused`);
  assert.equal(streams, 24);
  assert.equal(refused, 0);
});

// ---------------------------------------------------------------------------------------------------------------------
// The check itself (pure; round 11 shape: each provider's produced slots of [create slot, through] and, per slot, the
// successful transactions holding the curve writable)
// ---------------------------------------------------------------------------------------------------------------------
test('chainHistoryRefusal: exactly the frame\'s transactions in [create slot, through], the create slot first', () => {
  const { chainHistoryRefusal, frameAlignment } = enricherModule;
  const src = new PumpCandidateSource({ env: ENV0 });
  src.ingestLogs({ ...CREATE, err: null });
  const b1 = fresh(trade(DEV, S, { slot: L + 1 }));
  const frame = src.ingestLogs({ ...b1, err: null }).frames[0];
  const rows = onChain([CREATE, b1]); // newest first: b1, create
  const h = (rs, over = {}, from = L, through = L + 1) => ({ ...historiesOf(rs, from, through)[0], ...over });
  assert.equal(chainHistoryRefusal(frame, h(rows)), null);
  assert.deepEqual(chainOf(frame).map((r) => r.signature), rows.map((r) => r.signature), 'the fixture oracle agrees');
  const extra = onChain([fresh(trade(S, DEV, { slot: L + 1 }))], [...rows]);
  assert.equal(chainHistoryRefusal(frame, h(extra)), 'CHAIN_HISTORY_MISMATCH', 'a trade on chain the frame lacks');
  assert.equal(chainHistoryRefusal(frame, h(rows.slice(0, 1))), 'CHAIN_HISTORY_MISMATCH', 'the create missing');
  assert.equal(chainHistoryRefusal(frame, h(rows.slice(1))), 'CHAIN_HISTORY_MISMATCH', 'the trade missing');
  assert.equal(chainHistoryRefusal(frame, h([{ ...rows[0], slot: L + 2 }, rows[1]], {}, L, L + 2)), 'CHAIN_HISTORY_MISMATCH', 'same signature, other slot');
  assert.equal(chainHistoryRefusal(frame, h([...rows, { ...rows[1], signature: key(64) }])), 'CHAIN_HISTORY_MISMATCH', 'another curve write in the create slot');
  assert.equal(chainHistoryRefusal(frame, h(rows, {}, L - 1)), 'CHAIN_HISTORY_MISMATCH', 'the range must start at the create slot');
  assert.equal(chainHistoryRefusal(frame, h(rows, { through: L + 2 })), 'CHAIN_HISTORY_MISMATCH', 'the last produced slot is through');
  assert.equal(chainHistoryRefusal(frame, h(rows, { curveSlot: L + 5 })), 'CHAIN_HISTORY_MISMATCH', 'the curve read slot must be produced');
  assert.equal(chainHistoryRefusal(frame, h(rows, {}, L, L)), 'CHAIN_HISTORY_MISMATCH', 'a carried trade after through');
  const good = h(rows);
  assert.equal(chainHistoryRefusal(frame, { ...good, blocks: [...good.blocks].reverse() }), 'CHAIN_HISTORY_MALFORMED', 'slots out of order');
  assert.equal(chainHistoryRefusal(frame, { ...good, blocks: [[L, [CREATE.signature, CREATE.signature]], good.blocks[1]] }), 'CHAIN_HISTORY_MALFORMED', 'a signature twice');
  assert.equal(chainHistoryRefusal(frame, { ...good, blocks: [[L, ['x']], good.blocks[1]] }), 'CHAIN_HISTORY_MALFORMED');
  assert.equal(chainHistoryRefusal(frame, { ...good, blocks: [[L, null], good.blocks[1]] }), 'CHAIN_HISTORY_MALFORMED');
  assert.equal(chainHistoryRefusal(frame, undefined), 'CHAIN_HISTORY_MISSING');
  const ev = (histories) => ({ minSlot: L + 1, summary: { curve: Object.fromEntries(Object.entries(S).map(([k, v]) => [k, String(v)])) }, histories });
  assert.equal(frameAlignment(frame, ev([good, good])), null);
  assert.equal(frameAlignment(frame, ev([good])), 'CHAIN_HISTORY_MISSING', 'one provider\'s history is not a quorum');
  const later = h(rows, {}, L, L + 2);
  assert.equal(frameAlignment(frame, ev([good, later])), 'CHAIN_HISTORY_MISMATCH', 'one produced-slot set on every provider');
  assert.equal(frameAlignment(frame, ev([{ ...later, curveSlot: L + 1 }, { ...later, curveSlot: L + 1 }])), 'CHAIN_HISTORY_MISMATCH', 'through is the highest curve read');
  assert.equal(frameAlignment(frame, ev([later, { ...later, curveSlot: L + 1 }])), null, 'reads one slot apart: both histories reach the higher one');
});

// ---------------------------------------------------------------------------------------------------------------------
// Property: evictions, dedup ageing, replays at newer slots, STALE_SLOT drops and offsetting trades never publish a
// complete frame missing a transaction on chain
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

test('property: no partial frame is ever published complete (96 seeded mixes)', async (t) => {
  const rand = prng(0x821_08);
  const pick = (list) => list[Math.floor(rand() * list.length)];
  const tally = { cases: 0, frames: 0, complete: 0, stale: 0, replays: 0, evictions: 0, refused: {} };
  for (let c = 0; c < 96; c++) {
    const states = [DEV];
    for (let i = 0, len = 1 + Math.floor(rand() * 4); i < len; i++) {
      if (i > 0 && rand() < 0.5) states.push(states.at(-2)); // an offsetting sell back to the state before
      else states.push(reserves(states.at(-1).realTokenReserves - BigInt(1 + i) * 1_000_000_000_000n - BigInt(states.length) * 10n ** 11n));
    }
    let slot = L;
    const trades = states.slice(1).map((s, i) => {
      if (rand() < 0.3) slot += 1;
      return { ...fresh(trade(states[i], s, { slot })), err: null };
    });
    const maxMarkets = pick([1, 2, 2]);
    const ops = [{ ...CREATE, err: null }];
    let head = L;
    let next = 0;
    for (let round = 0, rounds = 1 + Math.floor(rand() * 3); round < rounds; round++) {
      const upTo = round === rounds - 1 ? trades.length : next + Math.floor(rand() * (trades.length - next + 1));
      if (rand() < 0.25 && next < upTo) { // the head jumps first: these trades arrive STALE_SLOT
        head = Math.max(head, trades[upTo - 1].slot + 9);
        const h = head;
        ops.push({ when: (ctx) => ctx.slot(h) });
        tally.stale++;
      }
      while (next < upTo) ops.push(trades[next++]);
      if (rand() < 0.5) { for (let k = 0; k < maxMarkets; k++) ops.push(other(Math.max(L, head))); tally.evictions++; }
      if (rand() < 0.6) ops.push(...fillers(pick([4, 16, 17]), Math.max(L, head)));
      if (rand() < 0.5) { // a replay: the create (possibly at a newer slot), or a trade already delivered
        const replay = rand() < 0.7 ? { ...CREATE, err: null, slot: rand() < 0.5 ? L : Math.max(L, head) } : pick(trades.slice(0, Math.max(1, next)));
        ops.push({ ...replay, receivedAtMs: at(700) });
        tally.replays++;
      }
    }
    const shown = pick(['end', 'end', 'dev', 'any']);
    const curve = shown === 'end' ? states.at(-1) : shown === 'dev' ? DEV : pick(states);
    const r = await stream({
      notes: ops, curve, headSlot: Math.max(L + 2, head + 1, slot + 1), sourceOptions: { maxMarkets, dedupCapacity: 16 },
      enricherOptions: { lagRetryMs: 2, streamWaitMs: 20 },
    });
    tally.cases++;
    const chain = onChain([CREATE, ...trades]); // every trade generated landed on chain, delivered or not
    for (const f of ofC(r)) {
      tally.frames++;
      if (!f.complete) { tally.refused[f.enrichment.reason] = (tally.refused[f.enrichment.reason] ?? 0) + 1; continue; }
      tally.complete++;
      const readSlot = Math.min(...f.events.filter((e) => e.source).flatMap((e) => Object.values(e.source).map((s) => s.slot)));
      const want = chain.filter((x) => x.slot <= readSlot).map((x) => x.signature.slice(0, 20)).sort();
      const carried = [...new Set([f.launch, ...tradesOf(f)].map((e) => e.ref.split(':')[2]))].sort();
      assert.deepEqual(carried, want, `case ${c}: a complete frame carries ${carried.length} of ${want.length} on-chain txs`);
      assert.equal(f.launch.at.slot, L, `case ${c}: a complete frame is opened by the real create`);
    }
  }
  t.diagnostic(`property tally ${JSON.stringify(tally)}`);
  assert.ok(tally.complete > 0, 'not vacuous: honest mixes still complete');
  assert.ok(tally.stale > 0 && tally.replays > 0 && tally.evictions > 0, 'every drop path is generated');
});

