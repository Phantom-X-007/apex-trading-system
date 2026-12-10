/**
 * W69 PR #821 round 7 (OpenAI re-review of da3972ef, P1 + P2), Lane B. Rounds 5 and 6 each closed one drop path; both
 * assumed a mint's completeness record (`delivered`, `gap`) lives only as long as its market entry and dedup memory, so
 * any bound that forgets the mint reset its count. Now the record outlives every bounded structure: an evicted market
 * becomes a tombstone carrying its full count, a create replayed after dedup forgets its signature re-opens the mint
 * gap-marked, and an in-flight frame of an evicted mint is refused STREAM_HISTORY_DROPPED. P2: a frame whose history the
 * frame itself (or the source) already marks incomplete is refused before any RPC read. Each repro fails on da3972ef;
 * each control passes on both heads. Disarmed; nothing is signed or sent.
 * Round 8: the tombstones are gone. The relay no longer tries to prove completeness from its bounded memory; the
 * enricher's chain-history check (getSignaturesForAddress on >= 2 providers) refuses a replayed create's short frame
 * CHAIN_HISTORY_MISMATCH. The in-flight (untracked) refusal and the pre-read refusal of a gap-marked frame stay.
 */
import assert from 'node:assert/strict';
import test from 'node:test';

import { PumpCandidateSource } from '../../pump_candidate_source.mjs';
import { base58Decode, base58Encode } from '../../pump_event_decoder.mjs';
import { solPersona } from '../../../tests/node/live_input_attack_sim_solana.mjs';
import { PumpEvidenceEnricher } from '../../pump_evidence_enricher.mjs';
import { C, CREATE, CURVE, DEV, ENV0, MINT, at, curveAccount, pct, reserves, rpcOver, stream, trade, world } from './w69_meme_stream_fixture.mjs';

const L = C.slot;
const tradesOf = (f) => f.events.filter((e) => e.kind === 'buy' || e.kind === 'sell');
const ofC = (r) => r.frames.filter((f) => f.launch.asset === MINT);
const requests = (r) => [...r.rpc.fetcher.requests.values()].reduce((a, b) => a + b, 0);
let n = 0;
const key = (fill, size) => { const b = Buffer.alloc(size, fill); b.writeUInt32BE(++n, 0); b.writeUInt32BE(Math.imul(n, 2_654_435_761) >>> 0, 4); return base58Encode(b); };
const sig = () => key(9, 64);
const note = (from, to, opts = {}) => ({ ...trade(from, to, { receivedAtMs: at(600), ...opts }), signature: sig() });
/** Mint C's real create (and dev buy) for another mint: every Program data copy of C's mint rewritten, a fresh signature. */
const createOther = () => {
  const [from, to] = [base58Decode(MINT, 32), base58Decode(key(4, 32), 32)];
  const logs = C.logMessages.map((line) => {
    if (!line.startsWith('Program data: ')) return line;
    const bytes = Buffer.from(line.slice(14), 'base64');
    for (let j = bytes.indexOf(from); j >= 0; j = bytes.indexOf(from, j + 32)) to.copy(bytes, j);
    return `Program data: ${bytes.toString('base64')}`;
  });
  return { signature: sig(), slot: L, logs, receivedAtMs: at(600) };
};
/** `k` notifications with no pump event: each takes a dedup slot, so 16 of them age every earlier signature out. */
const fillers = (k) => Array.from({ length: k }, () => ({ signature: sig(), slot: L, logs: [], receivedAtMs: at(600) }));
const S1 = reserves(pct(7_000));

/** The reviewer's sequence: create (dev buy) -> buy -> sell back to the dev-buy state -> evict -> age dedup -> replay. */
const repro = ({ keepSignature = false } = {}) => [
  CREATE, note(DEV, S1), note(S1, DEV), createOther(), ...fillers(keepSignature ? 0 : 16), { ...CREATE, receivedAtMs: at(700) },
].map((x) => ({ err: null, ...x }));

test('P1 reviewer repro: an evicted market\'s replayed create never publishes complete with fewer trades than delivered', async () => {
  const r = await stream({ notes: repro(), curve: DEV, sourceOptions: { maxMarkets: 1, dedupCapacity: 16 } });
  const frames = ofC(r);
  assert.ok(frames.length >= 1);
  for (const f of frames) assert.equal(f.complete, false, `complete with ${tradesOf(f).length} of 3 delivered trades`);
  const reasons = frames.map((f) => f.enrichment.reason);
  assert.ok(reasons.every((x) => ['STREAM_HISTORY_DROPPED', 'STREAM_TIP_MOVED', 'CHAIN_HISTORY_MISMATCH'].includes(x)), reasons.join());
  assert.ok(reasons.includes('CHAIN_HISTORY_MISMATCH'), 'round 8: the 1-trade frame of the replayed create is refused by the chain history');
  assert.equal(r.stats.source.marketsEvicted, 2, 'C evicted by the other create, then the other by the replayed create');
});

test('P1 controls: keeping the market (maxMarkets 2) or the signature (no dedup ageing) refuse the replay; only 3-trade frames complete', async () => {
  for (const [name, notes, sourceOptions, reason] of [
    ['market kept', repro(), { maxMarkets: 2, dedupCapacity: 16 }, 'DUPLICATE_LAUNCH'],
    ['signature kept', repro({ keepSignature: true }), { maxMarkets: 1, dedupCapacity: 16 }, 'DUPLICATE'],
  ]) {
    const r = await stream({ notes, curve: DEV, sourceOptions });
    assert.equal(r.stats.source.refused[reason], 1, `${name}: the replayed create is refused ${reason}`);
    const done = ofC(r).filter((f) => f.complete);
    for (const f of done) assert.equal(tradesOf(f).length, 3, `${name}: a complete frame carries all three trades`);
  }
  // liveness control: the same stream without the replay completes with all three trades while the market is kept
  const honest = await stream({ notes: repro().slice(0, -1), curve: DEV, sourceOptions: { maxMarkets: 2, dedupCapacity: 16 } });
  assert.deepEqual(ofC(honest).filter((f) => f.complete).map((f) => tradesOf(f).length), [3]);
});

test('P1: an in-flight frame of a market evicted before it publishes is refused STREAM_HISTORY_DROPPED (no tracked count)', async () => {
  const gone = await stream({ notes: repro().slice(0, -1), curve: DEV, sourceOptions: { maxMarkets: 1, dedupCapacity: 16 } });
  assert.ok(ofC(gone).length >= 1);
  // round 8: the in-flight frame may be refused by the chain history first (the buy and sell are on chain); the queued
  // one (evicted before its read) is refused before any read
  const reasons = ofC(gone).map((f) => f.enrichment.reason);
  assert.ok(reasons.every((x) => x === 'STREAM_HISTORY_DROPPED' || x === 'CHAIN_HISTORY_MISMATCH'), reasons.join());
  assert.ok(reasons.includes('STREAM_HISTORY_DROPPED'), reasons.join());
});

test('P1 unit (round 8): an evicted market keeps no record; its replayed create re-opens it fresh (the chain history refuses it)', () => {
  const src = new PumpCandidateSource({ env: ENV0, maxMarkets: 1, dedupCapacity: 16 });
  for (const x of repro().slice(0, 4)) src.ingestLogs(x);
  assert.equal(src.tradesDelivered(MINT), undefined, 'evicted: no tracked count, so no in-flight frame of it is current');
  for (const x of repro().slice(4)) src.ingestLogs(x);
  assert.equal(src.tradesDelivered(MINT), 1, 'the replayed dev buy only: bounded memory cannot prove completeness');
  assert.equal(src.frameNow(MINT).candidateSource.historyGap, false);
  assert.equal('lostTombstones' in src.getStats(), false, 'no tombstones');
});

test('P2: a gap-marked frame is refused STREAM_HISTORY_DROPPED before any RPC read, whatever the providers say', async () => {
  // a tracked mint's trade dropped STALE_SLOT (round 8: gap-marks the mint), then a fresh trade: its frame is gap-marked
  const src = new PumpCandidateSource({ env: ENV0 });
  src.ingestLogs({ ...CREATE, err: null });
  src.onSlot(L + 10);
  assert.equal(src.ingestLogs({ ...note(DEV, S1, { slot: L + 1 }), err: null }).reason, 'STALE_SLOT');
  const gapped = src.ingestLogs({ ...note(DEV, S1, { slot: L + 10 }), err: null }).frames[0];
  assert.equal(gapped.candidateSource.historyGap, true);
  const w = world(curveAccount(S1), L + 10);
  for (const [name, nodes] of [['agreeing', [solPersona.honest(w), solPersona.honest(w)]], ['mismatched', [solPersona.forked(w, { edit: (m) => m.set(CURVE, curveAccount(DEV)) }), solPersona.honest(w)]]]) {
    const rpc = rpcOver(nodes);
    const out = [];
    const enricher = new PumpEvidenceEnricher({ rpc, env: ENV0, headSlotFn: () => L + 10, onFrame: (f) => out.push(f) });
    enricher.submit(gapped);
    await enricher.idle();
    assert.deepEqual(out.map((f) => f.enrichment.reason), ['STREAM_HISTORY_DROPPED'], name);
    assert.equal([...rpc.fetcher.requests.values()].reduce((a, b) => a + b, 0), 0, `${name}: no RPC read for a history no read can complete`);
  }
});

// ---------------------------------------------------------------------------------------------------------------------
// Property: eviction and replay under small caps never publish a complete frame missing a trade the source received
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

test('property: eviction / dedup-ageing / replay sequences (maxMarkets 1-2, dedupCapacity 16) never complete short of the delivered trades', async (t) => {
  const rand = prng(0x821_07);
  const pick = (list) => list[Math.floor(rand() * list.length)];
  const tally = { cases: 0, evictReplayCases: 0, frames: 0, complete: 0, completeAfterEvict: 0, refused: {} };
  for (let c = 0; c < 64; c++) {
    // chain after the dev buy: buys, with a net-zero pair back to an earlier state half the time (so a replayed create's
    // dev buy, or a prefix, can reach the providers' state)
    const states = [DEV];
    for (let i = 0, len = 1 + Math.floor(rand() * 4); i < len; i++) {
      const prev = states.at(-1);
      if (i > 0 && rand() < 0.5) states.push(states.at(-2)); // sell back to the state before
      else states.push(reserves(prev.realTokenReserves - BigInt(1 + i) * 1_000_000_000_000n - BigInt(states.length) * 10n ** 11n));
    }
    const trades = states.slice(1).map((s, i) => ({ err: null, ...note(states[i], s) }));
    const ops = [{ err: null, ...CREATE }];
    let next = 0;
    let evicted = false;
    let replayedAfterEvict = false;
    const maxMarkets = pick([1, 1, 2]);
    // one to three rounds of: a chunk of the chain's trades, maybe an eviction (maxMarkets other creates), maybe dedup
    // ageing (filler notifications), maybe a replay (the create, or a trade already delivered)
    for (let round = 0, rounds = 1 + Math.floor(rand() * 3); round < rounds; round++) {
      const upTo = round === rounds - 1 ? trades.length : next + Math.floor(rand() * (trades.length - next + 1));
      while (next < upTo) ops.push(trades[next++]);
      if (rand() < 0.6) {
        for (let k = 0; k < maxMarkets; k++) ops.push({ err: null, ...createOther() }); // C is the oldest market: evicted
        evicted = true;
      }
      if (rand() < 0.7) ops.push(...fillers(pick([4, 16, 17])).map((x) => ({ err: null, ...x })));
      if (rand() < 0.7) {
        const replay = rand() < 0.7 ? ops[0] : pick(ops.slice(0, 1).concat(trades.slice(0, next)));
        ops.push({ ...replay, receivedAtMs: at(700) });
        if (evicted && replay === ops[0]) replayedAfterEvict = true;
      }
      if (round === 0 && rand() < 0.3) next = trades.length; // the rest of the chain is never delivered (a stream gap)
    }
    const cut = rand() < 0.5 ? ops.length : Math.floor(rand() * (ops.length + 1)); // all at once, or a late burst
    const late = ops.slice(cut);
    const delay = Math.floor(rand() * 12);
    const lateNote = late.length ? [{ when: async (ctx) => { await new Promise((r) => setTimeout(r, delay)); late.forEach(ctx.send); } }] : [];
    const shown = pick(['dev', 'end', 'any']);
    const curve = shown === 'dev' ? DEV : shown === 'end' ? states[next] : pick(states.slice(0, next + 1));
    const r = await stream({
      notes: [...ops.slice(0, cut), ...lateNote], curve, sourceOptions: { maxMarkets, dedupCapacity: 16 },
      enricherOptions: { lagRetryMs: 2, streamWaitMs: 25 },
    });
    tally.cases++;
    if (replayedAfterEvict) tally.evictReplayCases++;
    const mine = new Set([CREATE.signature.slice(0, 20), ...trades.map((x) => x.signature.slice(0, 20))]);
    r.frames.forEach((f, k) => {
      if (f.launch.asset !== MINT) return;
      tally.frames++;
      if (!f.complete) { tally.refused[f.enrichment.reason] = (tally.refused[f.enrichment.reason] ?? 0) + 1; return; }
      tally.complete++;
      const received = new Set(r.deliveredSigs.slice(0, r.deliveredAt[k]).map((s) => s.slice(0, 20)).filter((s) => mine.has(s)));
      const carried = new Set(tradesOf(f).map((e) => e.ref.split(':')[2]));
      const missing = [...received].filter((s) => !carried.has(s));
      assert.deepEqual(missing, [], `case ${c}: a complete frame (${carried.size} carried) misses ${missing.length} of ${received.size} received; ops ${ops.length} maxMarkets ${maxMarkets}`);
      assert.ok(tradesOf(f).length >= received.size, `case ${c}: fewer trades than ever delivered`);
      if (evicted) tally.completeAfterEvict++;
    });
  }
  t.diagnostic(`property tally ${JSON.stringify(tally)}`);
  assert.ok(tally.complete > 0, 'the generator reaches complete frames (the property is not vacuous)');
  assert.ok(tally.evictReplayCases >= 8, 'the generator replays a create after its market was evicted');
});
