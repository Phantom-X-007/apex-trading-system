/**
 * W69 PR #821 round 3 (OpenAI re-review findings 1-4), Lane B: completeness bound to the frame's own trade list, the live
 * slot at publish, a waiter woken when its chain becomes unclosable, typed -32016 lag and per-read floors, and Public
 * Suffix List provider keys. Every scenario drives the production wiring (createPumpRelayStreamFactory ->
 * PumpCandidateSource -> PumpEvidenceEnricher) or the enricher over the bot's real ReadOnlyRpc and the shared Solana
 * simulator. Each test fails on 9bc44c4e. Disarmed; nothing is signed or sent.
 */
import assert from 'node:assert/strict';
import test from 'node:test';

import * as rpcModule from '../../meme_rpc_jito.mjs';
import { PumpCandidateSource, createPumpRelayStreamFactory } from '../../pump_candidate_source.mjs';
import { PumpEvidenceEnricher, curveStateKey } from '../../pump_evidence_enricher.mjs';
import { createSolanaNode, solPersona } from '../../../tests/node/live_input_attack_sim_solana.mjs';
import {
  C, CREATE, CURVE, DEV, ENV0, FRAME, HEAD, MINT, S1, S2, addr, curveAccount, rpcOver, stream, trade, verdicts, whenReads, world,
} from './w69_meme_stream_fixture.mjs';

const { ReadOnlyRpc, rpcProviderKey } = rpcModule;
const L = C.slot;
/** Trades (the create's dev buy included) that take mint C's curve from its create to each state used here. */
const TRADES_TO = new Map([[DEV, 1], [S1, 2], [S2, 3]].map(([r, n]) => [r.realTokenReserves.toString(), n]));
/** A complete frame's curve evidence and trade list describe one point of the reserve chain. */
function assertCoherent(frames) {
  for (const f of frames.filter((x) => x.complete)) {
    const trades = f.events.filter((e) => e.kind === 'buy' || e.kind === 'sell').length;
    assert.equal(trades, TRADES_TO.get(f.enrichment.curve.realTokenReserves), `complete frame: ${trades} trades but curve rtr ${f.enrichment.curve.realTokenReserves}`);
  }
}
const isAccounts = (method, params) => method === 'getMultipleAccounts' && params[0].length === 3;

// ---------------------------------------------------------------------------------------------------------------------
// Finding 1 (P1): a complete frame's curve is the state its own trade list reaches
// ---------------------------------------------------------------------------------------------------------------------
test('F1: providers already past the frame (buy delivered after the reads) -> the frame is rebuilt at that tip, never post-buy curve + pre-buy trades', async () => {
  const b1 = trade(DEV, S1);
  const late = { ...b1, when: ({ deliver, rpc }) => whenReads(rpc, 6, 20).then(deliver) };
  const r = await stream({ notes: [CREATE, late], curve: S1 });
  assertCoherent(r.frames);
  assert.equal(r.frames[0].complete, true, r.frames[0].enrichment.reason);
  assert.deepEqual(r.frames[0].candidateSource.triggers, ['evidence_tip'], 'the first frame is the source frame rebuilt at the agreed tip');
  assert.equal(r.frames[0].candidateSource.curveTip.state, curveStateKey(S1));
});

test('F1 inverse: providers still at the earlier state in the same slot -> re-read (bounded), then STALE_READ; never pre-buy curve + post-buy trades', async () => {
  const b1 = trade(DEV, S1);
  const stuck = await stream({ notes: [CREATE, b1], curve: DEV, enricherOptions: { lagRetryMs: 5 } });
  assertCoherent(stuck.frames);
  // Round 5: the buy arrived before the create frame published, so the create frame (DEV) is no longer current; it is
  // realigned to the buy's tip, never published complete without the received buy, and the buy frame never completes on DEV
  assert.deepEqual(verdicts(stuck), ['STALE_READ']);
  // control: the providers apply the buy before the bounded re-read -> the buy frame completes on S1
  let accountsReads = 0;
  const count = { request: (method, params) => { if (isAccounts(method, params)) accountsReads++; } };
  const caught = await stream({
    notes: [CREATE, b1], curve: () => (accountsReads > 4 ? S1 : DEV), enricherOptions: { lagRetryMs: 5 },
    nodes: (w) => [createSolanaNode({ view: w.canon, hooks: count }), createSolanaNode({ view: w.canon, hooks: count })],
  });
  assertCoherent(caught.frames);
  assert.deepEqual(verdicts(caught), ['complete']);
  assert.equal(caught.frames[0].events.filter((e) => e.kind === 'buy' || e.kind === 'sell').length, 2, "published at the buy's tip");
  assert.equal(accountsReads, 6, 'create frame 2 + realigned fresh read 2 + one re-read round 2 (one shared budget)');
});

test('F1 orphan: a next-slot buy replayed into the create frame raises its read floor to that slot; a read at the create slot is never its evidence', async () => {
  const b1 = trade(DEV, S1, { slot: L + 1 });
  const atCreateSlot = (w) => [0, 1].map(() => createSolanaNode({ view: w.canon, hooks: { readAt: () => L } })); // DEV, context slot L
  const r = await stream({ notes: [b1, CREATE], curve: DEV, nodes: atCreateSlot, enricherOptions: { lagRetryMs: 5 } });
  assertCoherent(r.frames);
  assert.deepEqual(verdicts(r), ['STALE_READ']);
  assert.equal(r.frames[0].candidateSource.curveTip.slot, L + 1);
  const honest = await stream({ notes: [b1, CREATE], curve: (slot) => (slot > L ? S1 : DEV) });
  assertCoherent(honest.frames);
  assert.deepEqual(verdicts(honest), ['complete'], 'control: an honest read at the floor completes');
});

// ---------------------------------------------------------------------------------------------------------------------
// Finding 2 (P2): the live slot at publish; a waiter is answered the moment its chain becomes unclosable
// ---------------------------------------------------------------------------------------------------------------------
test('F2: a frame published after the stream wait carries the live head slot, not the frozen frame / read slot', async () => {
  const b1 = trade(DEV, S1, { slot: L + 1 });
  const late = { ...b1, when: ({ deliver, rpc, slot }) => whenReads(rpc, 6).then(() => slot(L + 2)).then(() => new Promise((res) => setTimeout(res, 30))).then(deliver) };
  const r = await stream({ notes: [CREATE, late], curve: S1, headSlot: L + 1 });
  const first = r.frames[0];
  assert.equal(first.complete, true, first.enrichment.reason);
  assert.equal(first.decision.slot, L + 2, 'the head moved to L + 2 during the wait');
  assert.equal(first.decision.slot <= first.launch.at.slot + 1, false, 'so the M1 entry gate (decision.slot <= launch slot + 1) is closed');
  assertCoherent(r.frames);
});

test('F2: a chain that becomes unclosable during the wait is answered at once (slot update), not after streamWaitMs', async () => {
  const source = new PumpCandidateSource({ env: ENV0 });
  source.ingestLogs({ ...CREATE, err: null });
  source.ingestLogs({ ...trade(S1, S2), err: null }); // its predecessor (DEV -> S1) is missing; pending at slot L
  const t0 = Date.now();
  const waiting = source.whenChained(MINT, curveStateKey(S2), 3_000);
  setTimeout(() => source.onSlot(L + 9), 10); // the missing step is now older than maxSlotLag (8): it can never arrive
  assert.equal(await waiting, false);
  assert.ok(Date.now() - t0 < 1_000, `answered in ${Date.now() - t0} ms`);

  const b2 = trade(S1, S2);
  const t1 = Date.now();
  const r = await stream({
    notes: [CREATE, b2, { when: ({ rpc, slot }) => whenReads(rpc, 6, 10).then(() => slot(L + 9)) }], curve: S2,
    enricherOptions: { streamWaitMs: 3_000 },
  });
  assert.ok(Date.now() - t1 < 1_500, `the in-flight frame was released by the slot update (${Date.now() - t1} ms)`);
  assert.equal(r.frames.some((f) => f.complete), false);
  assert.equal(verdicts(r)[0], 'STREAM_TRADE_GAP');
});

// ---------------------------------------------------------------------------------------------------------------------
// Finding 3 (P2): every slot lag reaches the bounded retry
// ---------------------------------------------------------------------------------------------------------------------
async function enrichOnce(nodes, limits = {}) {
  const out = [];
  let now = FRAME.decision.ms;
  const enricher = new PumpEvidenceEnricher({ rpc: rpcOver(nodes), env: ENV0, nowFn: () => (now += 7), headSlotFn: () => HEAD, onFrame: (f) => out.push(f), ...limits });
  enricher.submit(FRAME);
  await enricher.idle();
  return out[0];
}

test('F3: an honest provider answering -32016 on the INITIAL account batch is re-read (typed lag), not EVIDENCE_QUORUM_UNMET', async () => {
  const w = world(curveAccount(DEV));
  let first = true;
  const x = createSolanaNode({
    view: w.canon, name: 'x',
    hooks: { request: (method, params) => (isAccounts(method, params) && first ? ((first = false), { error: { code: -32016, message: 'Minimum context slot has not been reached' } }) : undefined) },
  });
  const f = await enrichOnce([x, solPersona.honest(w)]);
  assert.equal(f.complete, true, f.enrichment.reason);
  assert.equal(x.log.filter((r) => isAccounts(r.method, r.params)).length, 2, 'one bounded re-read');
  const stuck = await enrichOnce([createSolanaNode({ view: w.canon, hooks: { head: () => L - 1 } }), solPersona.honest(w)], { lagRetryMs: 5 });
  assert.equal(stuck.enrichment.reason, 'STALE_READ', 'still below its floor after every re-read');
});

test('F3: owners answered below the holder read\'s own floor (the list slot) are a lag, re-read, not an immediate STALE_READ', async () => {
  const w = world(curveAccount(DEV));
  let holderReads = 0;
  const x = createSolanaNode({
    view: w.canon, name: 'x',
    hooks: { readAt: ({ method, params }) => (method === 'getMultipleAccounts' && !isAccounts(method, params) && ++holderReads === 1 ? HEAD - 1 : null) },
  });
  const f = await enrichOnce([x, solPersona.honest(w)]);
  assert.equal(f.complete, true, f.enrichment.reason);
  assert.equal(holderReads, 2, 'the holder read below its floor was re-read once');
});

// ---------------------------------------------------------------------------------------------------------------------
// Finding 4 (P3): provider keys from Public Suffix List rules
// ---------------------------------------------------------------------------------------------------------------------
test('F4: distinct domains under hotel.tz (a PSL suffix) are two providers; PSL wildcard and the TLD+1 fallback never split one', () => {
  assert.equal(new ReadOnlyRpc(['https://rpc.provider-a.hotel.tz/k', 'https://rpc.provider-b.hotel.tz/k'], { env: ENV0 }).providerCount, 2);
  assert.equal(typeof createPumpRelayStreamFactory({ env: { ...ENV0, MEME_JITO_RPC_URLS: 'https://rpc.provider-a.hotel.tz/k,https://rpc.provider-b.hotel.tz/k' } }), 'function');
  const key = (host) => rpcProviderKey(`https://${host}/`);
  for (const [host, want] of [
    ['rpc.provider-a.hotel.tz', 'provider-a.hotel.tz'], ['rpc.p.mobi.tz', 'p.mobi.tz'], ['a.b.p.co.uk', 'p.co.uk'],
    ['x.lib.sch.uk', 'x.lib.sch.uk'], ['rpc.p.vic.edu.au', 'p.vic.edu.au'], ['eu.p.co.io', 'p.co.io'], ['n.p.law.pro', 'p.law.pro'],
    ['mainnet.helius-rpc.com', 'helius-rpc.com'], ['x.solana-mainnet.quiknode.pro', 'quiknode.pro'], ['co.uk', 'co.uk'],
    ['one.node.co.jp', 'co.jp'], // jp rules not vendored: TLD + 1 merges (over-refuses, never splits)
  ]) assert.equal(key(host), want, host);
  assert.equal(key('rpc.a.lib.sch.uk'), key('x.a.lib.sch.uk'), 'one registrable domain under the *.sch.uk wildcard');
  assert.notEqual(key('a.lib.sch.uk'), key('b.lib.sch.uk'), 'lib.sch.uk is itself a public suffix (wildcard)');
  assert.ok(rpcModule.PSL_ICANN_SUBSET?.size > 0, 'vendored PSL rules');
  for (const rule of rpcModule.PSL_ICANN_SUBSET) assert.match(rule, /^(\*\.)?[a-z]+(\.[a-z]+)*\.(au|gh|io|pro|tz|uk)$/, 'vendored PSL rules only, no exception rules');
});

// ---------------------------------------------------------------------------------------------------------------------
// Latency: the honest in-order path is unchanged (one parallel round per provider, no wait)
// ---------------------------------------------------------------------------------------------------------------------
test('hot path: honest in-order stream -> one read round per provider per frame, no retry, no wait; frame latency reported', async (t) => {
  const r = await stream({ notes: [CREATE, trade(DEV, S1)], curve: S1 });
  // round 4: the create frame's reads already prove the newest tip (S1): published there, the queued S1 frame superseded
  assert.deepEqual(verdicts(r), ['complete']);
  assertCoherent(r.frames);
  assert.deepEqual([...r.rpc.fetcher.requests.values()], [7, 7]); // accounts + largest + holders + getBlocks + 3 x getBlock (round 11)
  const e = r.stats.enricher;
  t.diagnostic(`enricher decodeUs p50=${e.decodeUs.p50} batchMs p50=${e.batchMs.p50} (simulated RPC)`);
});
