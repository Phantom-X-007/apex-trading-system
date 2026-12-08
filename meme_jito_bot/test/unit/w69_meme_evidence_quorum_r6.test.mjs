/**
 * W69 PR #821 round 6 (OpenAI re-review of 095cd978, one P1), Lane B: a bounded structure that drops a delivered trade
 * marks that mint's history incomplete. The pre-create (orphan) buffer kept 8 txs per mint and dropped the rest silently,
 * so ten same-slot trades delivered before their create, the last two a buy and a sell netting to zero, published
 * `complete` with 9 of 11 trades. Every drop path now goes through one rule: the market's `delivered` count includes the
 * dropped trade and its frames carry `historyGap: true`, which frameAlignment refuses STREAM_HISTORY_DROPPED. Each test
 * here fails on 095cd978; each control (at or under the cap) passes on both heads. Disarmed; nothing is signed or sent.
 */
import assert from 'node:assert/strict';
import test from 'node:test';

import { PumpCandidateSource } from '../../pump_candidate_source.mjs';
import { base58Encode } from '../../pump_event_decoder.mjs';
import { frameAlignment } from '../../pump_evidence_enricher.mjs';
import { C, CREATE, DEV, ENV0, MINT, at, pct, reserves, stream, trade, verdicts } from './w69_meme_stream_fixture.mjs';

const L = C.slot;
const tradesOf = (f) => f.events.filter((e) => e.kind === 'buy' || e.kind === 'sell');
const key = (fill, i) => { const b = Buffer.alloc(fill === 7 ? 64 : 32, fill); b.writeUInt32BE(i, 0); b.writeUInt32BE(Math.imul(i, 2_654_435_761) >>> 0, 4); return base58Encode(b); };
let n = 0;
/** A unique signature (the fixture's repeated-byte ones wrap after 255 and share base58 prefixes every 58). */
const sig = () => key(7, ++n);
const note = (from, to, opts = {}) => ({ ...trade(from, to, { receivedAtMs: at(600), ...opts }), signature: sig(), err: null });
const ahead = (x) => ({ ...x, receivedAtMs: C.blockTime * 1000 - 1 }); // receipt before chain time: refused CLOCK_AHEAD
const ev = (state, minSlot = L) => ({ minSlot, summary: { curve: Object.fromEntries(Object.entries(state).map(([k, v]) => [k, v.toString()])) } });
/** DEV -> s1 .. s8 (eight buys), then s8 -> s9 -> s8 (a buy and the sell that undoes it): 10 trades, all at the launch slot. */
const S = [DEV, ...Array.from({ length: 8 }, (_, i) => reserves(pct(7_000 - 100 * i)))];
const S9 = reserves(pct(6_000));
const burst = () => [...S.slice(1).map((s, i) => note(S[i], s)), note(S[8], S9), note(S9, S[8])];
const source = () => new PumpCandidateSource({ env: ENV0 });
const lastFrame = (src, notes) => notes.reduce((f, x) => src.ingestLogs({ err: null, ...x }).frames.at(-1) ?? f, null);

test('reviewer repro: ten same-slot trades before the create, net-zero tail at the providers\' state -> never complete', async () => {
  const notes = burst();
  const r = await stream({ notes: [...notes, CREATE], curve: S[8] });
  assert.ok(r.frames.length >= 1);
  for (const f of r.frames) assert.equal(f.complete, false, `a frame carrying ${tradesOf(f).length} of 11 trades`);
  assert.equal(r.frames[0].enrichment.reason, 'STREAM_HISTORY_DROPPED');
  assert.equal(r.frames[0].candidateSource.historyGap, true);
  assert.equal(r.source.tradesDelivered(MINT), 11, 'the count includes the two trades the buffer dropped');

  // controls at the cap: eight pre-create trades (the eight buys; and six buys plus the net-zero pair) complete
  const eight = await stream({ notes: [...notes.slice(0, 8), CREATE], curve: S[8] });
  assert.deepEqual(verdicts(eight), ['complete']);
  assert.equal(tradesOf(eight.frames[0]).length, 9);
  assert.equal(eight.source.tradesDelivered(MINT), 9);
  const cycle = await stream({ notes: [...notes.slice(0, 6), note(S[6], S9), note(S9, S[6]), CREATE], curve: S[6] });
  assert.deepEqual(verdicts(cycle), ['complete']);
  assert.equal(tradesOf(cycle.frames[0]).length, 9);
});

test('pure: frameAlignment refuses a frame whose history has a gap, whatever its reserves', () => {
  const src = source();
  const f = lastFrame(src, [...burst(), CREATE]);
  assert.equal(tradesOf(f).length, 9);
  assert.equal(f.candidateSource.historyGap, true);
  assert.equal(frameAlignment(f, ev(S[8])), 'STREAM_HISTORY_DROPPED', 'the 9 carried trades do reach S8: only the gap refuses');
  assert.equal(frameAlignment({ ...f, candidateSource: { ...f.candidateSource, historyGap: undefined } }, ev(S[8])), 'STREAM_HISTORY_DROPPED', 'a frame that does not say false');
  assert.equal(frameAlignment({ ...f, candidateSource: { ...f.candidateSource, historyGap: false } }, ev(S[8])), null, 'the flag is the only difference');
  assert.equal(src.tradesDelivered(MINT), 11);
  assert.equal(src.ingestLogs(note(S[8], S9, { slot: L + 1 })).frames[0].candidateSource.historyGap, true, 'a later trade never clears it');
  const control = lastFrame(source(), [...burst().slice(0, 8), CREATE]);
  assert.equal(frameAlignment(control, ev(S[8])), null, 'control: eight buffered trades replay and align');
});

test('orphan-mint eviction: a mint whose buffered trade is evicted by 1,024 newer mints opens with a gap', () => {
  const others = (k) => Array.from({ length: k }, (_, i) => note(DEV, S[1], { mint: key(3, i + 1) }));
  for (const [count, gap] of [[1_024, true], [1_023, false]]) {
    const src = source();
    const f = lastFrame(src, [note(DEV, S[1]), ...others(count), CREATE]);
    assert.equal(src.tradesDelivered(MINT), 2, `${count} newer mints: dev buy + the buffered (or evicted) trade`);
    if (gap) {
      assert.equal(f.candidateSource.historyGap, true);
      assert.equal(frameAlignment(f, ev(DEV)), 'STREAM_HISTORY_DROPPED', 'the dev buy alone reaches DEV: only the gap refuses');
    } else {
      assert.equal(tradesOf(f).length, 2);
      assert.equal(frameAlignment(f, ev(S[1])), null, 'control: the buffered trade is replayed and the frame aligns');
    }
  }
});

test('orphan replay: a pre-create trade from before the create\'s slot, or one the replay refuses, is lost -> gap', () => {
  const early = source();
  const f = lastFrame(early, [note(DEV, S[1], { slot: L - 1 }), CREATE]);
  assert.equal(f.candidateSource.historyGap, true, 'a trade before its create on-chain cannot be part of this history');
  assert.equal(early.tradesDelivered(MINT), 2);
  const bad = source(); // token_amount above the create's supply: buffered untracked, INCONSISTENT_EVENT at replay
  const g = lastFrame(bad, [note(DEV, { ...S[1], virtualTokenReserves: 0n }), CREATE]);
  assert.equal(g.candidateSource.historyGap, true);
  assert.equal(bad.tradesDelivered(MINT), 2);
  assert.equal(frameAlignment(g, ev(DEV)), 'STREAM_HISTORY_DROPPED');
  const ok = lastFrame(source(), [note(DEV, S[1]), CREATE]);
  assert.equal(frameAlignment(ok, ev(S[1])), null, 'control: same slot, valid trade -> replayed');
});

test('trade before its create inside one transaction: lost, not buffered for a mint that is already tracked', () => {
  const t = note(DEV, S[1]);
  const src = source();
  const f = src.ingestLogs({ signature: sig(), slot: L, err: null, receivedAtMs: at(600), logs: [...t.logs, ...C.logMessages] }).frames[0];
  assert.equal(f.candidateSource.historyGap, true);
  assert.equal(src.tradesDelivered(MINT), 2);
  const ok = source().ingestLogs({ signature: sig(), slot: L, err: null, receivedAtMs: at(600), logs: [...C.logMessages, ...t.logs] }).frames[0];
  assert.equal(tradesOf(ok).length, 2, 'control: create first, then the trade, in one transaction');
  assert.equal(frameAlignment(ok, ev(S[1])), null);
});

test('a decoded trade the source refuses (CLOCK_AHEAD) is lost: gap on a tracked mint, a tombstone kept while a create could follow', () => {
  const src = source();
  lastFrame(src, [CREATE]);
  const refused = src.ingestLogs(ahead(note(DEV, S[1])));
  assert.equal(refused.reason, 'CLOCK_AHEAD');
  assert.equal(src.tradesDelivered(MINT), 2, 'received, refused, still counted');
  assert.equal(src.frameNow(MINT).candidateSource.historyGap, true);
  const ctl = source();
  lastFrame(ctl, [CREATE, note(DEV, S[1])]);
  assert.equal(frameAlignment(ctl.frameNow(MINT), ev(S[1])), null, 'control: the same trade accepted');
  // before the create: the tombstone waits while a create could still replay the lost trade
  const pre = source();
  pre.ingestLogs(ahead(note(DEV, S[1])));
  assert.equal(lastFrame(pre, [CREATE]).candidateSource.historyGap, true);
  // ...and is pruned once every create at or before its slot is STALE_SLOT (maxSlotLag 8)
  const stale = source();
  stale.ingestLogs(ahead(note(DEV, S[1])));
  stale.onSlot(L + 9);
  stale.ingestLogs(ahead(note(DEV, S[1], { mint: key(3, 9), slot: L + 9 })));
  assert.equal(stale.getStats().lostTombstones, 1, 'only the fresh one is kept');
});

test('tombstone cap: evicting a live tombstone (8,193 lost mints in the window) opens every create at or before its slot with a gap', () => {
  for (const [count, gap] of [[8_193, true], [8_192, false]]) {
    const src = source();
    for (let i = 0; i < count; i++) src.ingestLogs(ahead(note(DEV, S[1], { mint: key(5, i + 1) })));
    assert.equal(src.getStats().lostTombstones, Math.min(count, 8_192));
    const f = lastFrame(src, [CREATE]);
    assert.equal(f.candidateSource.historyGap, gap, `${count} lost mints`);
    assert.equal(src.tradesDelivered(MINT), 1, 'the create\'s own dev buy: mint C itself lost nothing');
  }
});
