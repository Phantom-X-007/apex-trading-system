/**
 * W69 PR #821 round 6 (OpenAI re-review of 095cd978, one P1), Lane B: a bounded structure that drops a delivered trade
 * marks that mint's history incomplete. The pre-create (orphan) buffer kept 8 txs per mint and dropped the rest silently,
 * so ten same-slot trades delivered before their create, the last two a buy and a sell netting to zero, published
 * `complete` with 9 of 11 trades. Every drop path now goes through one rule: the market's `delivered` count includes the
 * dropped trade and its frames carry `historyGap: true`, which frameAlignment refuses STREAM_HISTORY_DROPPED. Each test
 * here fails on 095cd978; each control (at or under the cap) passes on both heads. Disarmed; nothing is signed or sent.
 * Round 8: a drop for a mint the source does not track yet (pre-create buffer overflow or eviction, a refused pre-create
 * trade) keeps no record any more (the tombstones are gone); the enricher's chain-history check refuses such a frame
 * (CHAIN_HISTORY_MISMATCH: the dropped trade is on chain). A drop for a TRACKED mint still gap-marks it.
 */
import assert from 'node:assert/strict';
import test from 'node:test';

import { PumpCandidateSource } from '../../pump_candidate_source.mjs';
import { base58Encode } from '../../pump_event_decoder.mjs';
import * as enricherModule from '../../pump_evidence_enricher.mjs';
import { C, CREATE, DEV, ENV0, MINT, at, chainOf, honestHistories, onChain, pct, reserves, stream, trade, verdicts } from './w69_meme_stream_fixture.mjs';

/** The gate with every provider's honest chain history for the frame (round 8). */
const frameAlignment = (f, e) => enricherModule.frameAlignment(f, { ...e, histories: honestHistories(f) });
/** The gate with the chain's true history: every note in `notes` landed on chain. */
const onChainAlignment = (f, e, notes) => {
  const h = { entries: onChain(notes.map((x) => ({ ...x, err: null }))), complete: true, curveSlot: Number.MAX_SAFE_INTEGER };
  return enricherModule.frameAlignment(f, { ...e, histories: [h, h] });
};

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
  assert.equal(r.frames[0].enrichment.reason, 'CHAIN_HISTORY_MISMATCH', 'round 8: the two dropped trades are on chain');
  assert.equal(r.frames[0].candidateSource.historyGap, false, 'the mint was untracked when they were dropped: no record');

  // controls at the cap: eight pre-create trades (the eight buys; and six buys plus the net-zero pair) complete
  const eight = await stream({ notes: [...notes.slice(0, 8), CREATE], curve: S[8] });
  assert.deepEqual(verdicts(eight), ['complete']);
  assert.equal(tradesOf(eight.frames[0]).length, 9);
  assert.equal(eight.source.tradesDelivered(MINT), 9);
  assert.deepEqual(chainOf(eight.frames[0]).length, 9, 'create (with its dev buy) + 8 replayed trades');
  const cycle = await stream({ notes: [...notes.slice(0, 6), note(S[6], S9), note(S9, S[6]), CREATE], curve: S[6] });
  assert.deepEqual(verdicts(cycle), ['complete']);
  assert.equal(tradesOf(cycle.frames[0]).length, 9);
});

test('pure: frameAlignment refuses a frame whose history has a gap, whatever its reserves', () => {
  const notes = [...burst(), CREATE];
  const f = lastFrame(source(), notes);
  assert.equal(tradesOf(f).length, 9);
  assert.equal(frameAlignment(f, ev(S[8])), null, 'the 9 carried trades reach S8 and agree with a 9-trade history');
  assert.equal(onChainAlignment(f, ev(S[8]), notes), 'CHAIN_HISTORY_MISMATCH', 'the chain holds 11: the two dropped ones refuse');
  // a TRACKED mint's drop (a refused trade after the create) still gap-marks it, whatever its reserves and history
  const src = source();
  const g = lastFrame(src, [CREATE, note(DEV, S[1])]);
  src.ingestLogs(ahead(note(S[1], S[2])));
  const gapped = src.frameNow(MINT);
  assert.equal(gapped.candidateSource.historyGap, true);
  assert.equal(frameAlignment(gapped, ev(S[1])), 'STREAM_HISTORY_DROPPED', 'only the gap refuses');
  assert.equal(frameAlignment({ ...gapped, candidateSource: { ...gapped.candidateSource, historyGap: undefined } }, ev(S[1])), 'STREAM_HISTORY_DROPPED', 'a frame that does not say false');
  assert.equal(frameAlignment({ ...gapped, candidateSource: { ...gapped.candidateSource, historyGap: false } }, ev(S[1])), null, 'the flag is the only difference');
  assert.equal(src.ingestLogs(note(S[1], S[3], { slot: L + 1 })).frames[0].candidateSource.historyGap, true, 'a later trade never clears it');
  assert.equal(frameAlignment(g, ev(S[1])), null, 'control: the frame before the drop');
  const control = lastFrame(source(), [...burst().slice(0, 8), CREATE]);
  assert.equal(frameAlignment(control, ev(S[8])), null, 'control: eight buffered trades replay and align');
});

test('orphan-mint eviction: a mint whose buffered trade is evicted by 1,024 newer mints never aligns with the chain', () => {
  const others = (k) => Array.from({ length: k }, (_, i) => note(DEV, S[1], { mint: key(3, i + 1) }));
  for (const [count, evicted] of [[1_024, true], [1_023, false]]) {
    const src = source();
    const lost = note(DEV, S[1]);
    const f = lastFrame(src, [lost, ...others(count), CREATE]);
    if (evicted) {
      assert.equal(src.tradesDelivered(MINT), 1, 'untracked when evicted: no record (round 8)');
      assert.equal(onChainAlignment(f, ev(DEV), [CREATE, lost]), 'CHAIN_HISTORY_MISMATCH', 'the evicted trade is on chain');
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
  // before the create: no record (round 8); the chain history refuses the create frame instead
  const pre = source();
  const refusedPre = ahead(note(DEV, S[1]));
  pre.ingestLogs(refusedPre);
  const f = lastFrame(pre, [CREATE]);
  assert.equal(f.candidateSource.historyGap, false);
  assert.equal(onChainAlignment(f, ev(DEV), [CREATE, refusedPre]), 'CHAIN_HISTORY_MISMATCH');
});

test('round 8 (P3): no tombstone cap any more: 8,193 lost unrelated mints never gap-mark a fresh mint', () => {
  const src = source();
  for (let i = 0; i < 8_193; i++) src.ingestLogs(ahead(note(DEV, S[1], { mint: key(5, i + 1) })));
  const f = lastFrame(src, [CREATE]);
  assert.equal(f.candidateSource.historyGap, false);
  assert.equal(src.tradesDelivered(MINT), 1, 'the create\'s own dev buy: mint C itself lost nothing');
  assert.equal(frameAlignment(f, ev(DEV)), null, 'its own (honest) history aligns');
});
