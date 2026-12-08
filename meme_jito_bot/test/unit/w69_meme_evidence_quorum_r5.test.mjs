/**
 * W69 PR #821 round 5 (OpenAI re-review of dc16a15c, findings 1-3), Lane B. Every test here fails on dc16a15c.
 *   1 (P1) a disconnected trade sequence that nets to zero no longer passes (b): the frame's own trades must form a CLOSED
 *     chain from the create's reserves (each pre == the previous post) that ends at the agreed reserves;
 *   2 (P1) a frame is never published complete while the source already holds a trade it does not carry (checked
 *     synchronously with the publish; the frame is realigned to the newest tip instead, or refused STREAM_TIP_MOVED);
 *   3 (P2) ONE re-read budget per frame: at most 1 + lagRetries quorum rounds across lag retries and realignment.
 * The seeded property test in w69_meme_evidence_quorum_r4.test.mjs generates both new cases as well. Disarmed.
 */
import assert from 'node:assert/strict';
import test from 'node:test';

import { fastShield } from '../../fast_shield.mjs';
import { PumpCandidateSource } from '../../pump_candidate_source.mjs';
import * as enricherModule from '../../pump_evidence_enricher.mjs';
import { C, CREATE, DEV, ENV0, S1, S2, addr, honestHistories, midRead, stream, trade, verdicts, whenReads } from './w69_meme_stream_fixture.mjs';

const L = C.slot;
const { curveStateKey } = enricherModule;
/** The gate with every provider's honest chain history for the frame (round 8; the history check has its own suite). */
const frameAlignment = (f, e) => enricherModule.frameAlignment(f, { ...e, histories: honestHistories(f) });
const tradesOf = (f) => f.events.filter((e) => e.kind === 'buy' || e.kind === 'sell');
const requests = (r) => [...r.rpc.fetcher.requests.values()].reduce((a, b) => a + b, 0);
const ev = (state, minSlot = L) => ({ minSlot, summary: { curve: Object.fromEntries(Object.entries(state).map(([k, v]) => [k, v.toString()])) } });
/** The source's own frames for `notes` (no enricher): the frame after the last note. */
const sourceFrame = (notes) => {
  const src = new PumpCandidateSource({ env: ENV0 });
  let last = null;
  for (const n of notes) last = src.ingestLogs({ ...n, err: null }).frames.at(-1) ?? last;
  return last;
};

// ---------------------------------------------------------------------------------------------------------------------
// Finding 1 (P1): a closed chain, not a sum
// ---------------------------------------------------------------------------------------------------------------------
test('F1 pure: a buy and a sell from a later state that net to zero, with the connecting transition omitted -> STREAM_TRADE_GAP', () => {
  const disconnected = sourceFrame([CREATE, trade(S1, S2), trade(S2, S1)]); // DEV -> S1 never delivered
  assert.equal(tradesOf(disconnected).length, 3, 'dev buy + the two carried trades');
  assert.equal(disconnected.candidateSource.curveTip, null, 'the source itself reports the chain unlinked');
  assert.equal(frameAlignment(disconnected, ev(DEV)), 'STREAM_TRADE_GAP', 'the trades sum to DEV but do not chain from it');
  // controls: the connected sequence chains to S1; a same-slot pair delivered in reverse still chains (order-free)
  assert.equal(frameAlignment(sourceFrame([CREATE, trade(DEV, S1), trade(S1, S2), trade(S2, S1)]), ev(S1)), null);
  const [b1, b2] = [trade(DEV, S1), trade(S1, S2)];
  assert.equal(frameAlignment(sourceFrame([CREATE, b2, b1]), ev(S2)), null);
  // a carried trade without its own post-trade reserves proves nothing
  const bare = sourceFrame([CREATE, trade(DEV, S1)]);
  const noPost = { ...bare, candidateSource: { ...bare.candidateSource, curvePosts: bare.candidateSource.curvePosts.slice(0, 1) } };
  assert.equal(frameAlignment(noPost, ev(S1)), 'STREAM_TRADE_GAP');
  // slots order the chain: a later-slot trade cannot precede an earlier-slot one
  const backwards = sourceFrame([CREATE, trade(S1, S2, { slot: L + 1 }), trade(DEV, S1, { slot: L + 2 })]);
  assert.equal(frameAlignment(backwards, ev(S2, L + 2)), 'STREAM_TRADE_GAP');
});

test('closedChainEnd: Euler trail per slot from the tip; cycles, branches and unreachable steps', () => {
  const { closedChainEnd } = enricherModule;
  const s = (slot, pre, post) => ({ slot, pre, post });
  assert.equal(closedChainEnd('r', []), 'r');
  assert.equal(closedChainEnd('r', [s(1, 'r', 'a'), s(1, 'a', 'b'), s(1, 'b', 'a'), s(1, 'a', 'c')]), 'c', 'a cycle inside the trail');
  assert.equal(closedChainEnd('r', [s(1, 'a', 'c'), s(1, 'b', 'a'), s(1, 'r', 'a'), s(1, 'a', 'b')]), 'c', 'any delivery order');
  assert.equal(closedChainEnd('r', [s(1, 'r', 'a'), s(2, 'a', 'b'), s(2, 'b', 'a')]), 'a');
  assert.equal(closedChainEnd('r', [s(1, 'x', 'y'), s(1, 'y', 'x')]), null, 'a cycle the tip never touches');
  assert.equal(closedChainEnd('r', [s(1, 'r', 'a'), s(1, 'r', 'b')]), null, 'a branch');
  assert.equal(closedChainEnd('r', [s(1, 'a', 'b')]), null, 'starts elsewhere');
  assert.equal(closedChainEnd('r', [s(2, 'r', 'a'), s(1, 'a', 'b')]), null, 'slot order');
});

test('F1 stream: the reviewer\'s disconnected net-zero pair (providers at the create state) never completes; the connected chain does', async () => {
  const pair = [trade(S1, S2), trade(S2, S1)];
  const late = { when: async (c) => { await whenReads(c.rpc, 6, 15); pair.forEach(c.send); } };
  const r = await stream({ notes: [CREATE, late], curve: DEV });
  assert.equal(verdicts(r)[0], 'complete', 'the create frame alone is fine');
  for (const f of r.frames.slice(1)) {
    assert.equal(f.complete, false, 'a frame carrying the unconnected pair is never complete');
    assert.equal(f.enrichment.reason, 'STREAM_TRADE_GAP');
  }
  assert.ok(r.frames.length >= 2);
  const connected = await stream({ notes: [CREATE, trade(DEV, S1), ...pair], curve: S1 });
  assert.deepEqual(verdicts(connected), ['complete']);
  assert.equal(tradesOf(connected.frames[0]).length, 4);
});

// ---------------------------------------------------------------------------------------------------------------------
// Finding 2 (P1): never publish a frame that misses a trade the source already received
// ---------------------------------------------------------------------------------------------------------------------
test('F2: a same-slot peer buy received while the create frame reads (providers at the create state) -> no complete frame without it', async () => {
  const peer = trade(DEV, S1, { user: addr(99) }); // launch slot, not the deployer
  const stuck = await stream({ notes: [CREATE, midRead(peer)], curve: DEV, enricherOptions: { lagRetryMs: 5 } });
  for (const f of stuck.frames) {
    if (f.complete) assert.equal(tradesOf(f).length, 2, 'a complete frame carries the received peer buy');
  }
  assert.deepEqual(verdicts(stuck), ['STALE_READ'], 'one frame, at the peer buy\'s tip; the providers never show it');
  assert.equal(tradesOf(stuck.frames[0]).length, 2);

  // control: the providers have the peer buy by the time the frame is re-read -> one complete frame, and the shield sees it
  let state = DEV;
  const live = await stream({ notes: [CREATE, midRead(peer, () => { state = S1; })], curve: () => state, enricherOptions: { lagRetryMs: 5 } });
  assert.deepEqual(verdicts(live), ['complete']);
  assert.equal(tradesOf(live.frames[0]).length, 2);
  assert.equal(live.frames[0].enrichment.curve.realTokenReserves, S1.realTokenReserves.toString());
  assert.ok(fastShield(live.frames[0]).risks.includes('same_block_bundle'), 'the signal the dc16a15c complete frame lacked');
});

test('F2 gate: #emit refuses (round 8: the chain history names it) when a newer trade is received but cannot be linked yet', async () => {
  // the newer trade starts from a state the chain has not reached (its predecessor is late): no newest-tip frame exists
  const r = await stream({ notes: [CREATE, midRead(trade(S1, S2))], curve: DEV, enricherOptions: { lagRetryMs: 5, streamWaitMs: 20 } });
  assert.equal(r.frames[0].complete, false);
  assert.equal(r.frames[0].enrichment.reason, 'CHAIN_HISTORY_MISMATCH'); // the newer trade is on chain (round 8; was STREAM_TIP_MOVED)
  assert.equal(tradesOf(r.frames[0]).length, 1);
  assert.equal(r.frames.some((f) => f.complete), false);
});

// ---------------------------------------------------------------------------------------------------------------------
// Finding 3 (P2): one re-read budget per frame
// ---------------------------------------------------------------------------------------------------------------------
test('F3: the static burst replay uses at most 1 + lagRetries quorum rounds (4 reads per provider per round)', async () => {
  let release;
  const released = new Promise((r) => { release = r; });
  let sendFirst;
  const b1 = { ...trade(DEV, S1), when: async (c) => { sendFirst = c.deliver; await released; } };
  const b2 = { ...trade(S1, S2), when: async (c) => { await whenReads(c.rpc, 8, 15); sendFirst(); c.deliver(); release(); } };
  const r = await stream({ notes: [CREATE, b1, b2], curve: S1, enricherOptions: { lagRetryMs: 5 } });
  assert.deepEqual(verdicts(r), ['STALE_READ']);
  const { lagRetries } = enricherModule.ENRICHER_DEFAULTS;
  const bound = ((1 + lagRetries) * 4 + 3) * 2; // per round accounts + largest + holders + getBlocks; each block once (cached)
  assert.ok(requests(r) <= bound, `${requests(r)} requests > ${(1 + lagRetries)} rounds`);

  const peer = await stream({ notes: [CREATE, midRead(trade(DEV, S1, { user: addr(98) }))], curve: DEV, enricherOptions: { lagRetryMs: 5 } });
  assert.ok(requests(peer) <= bound, `F2 path: ${requests(peer)} requests`);
});

test('F3 control: an honest in-step frame still uses one round', async () => {
  const r = await stream({ notes: [CREATE], curve: DEV });
  assert.deepEqual(verdicts(r), ['complete']);
  assert.equal(requests(r), 7 * 2); // accounts + largest + holders + getBlocks + 3 x getBlock (round 11)
  assert.equal(r.frames[0].candidateSource.curveTip.state, curveStateKey(DEV));
});
