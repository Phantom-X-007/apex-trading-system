/**
 * W69 PR #821 round 2 (OpenAI review findings 1-4), Lane B: the stream reserve chain, honest out-of-order delivery,
 * per-read slot floors with a bounded lag retry, and multi-label public suffixes in the provider key. Every scenario
 * drives the production wiring (createPumpRelayStreamFactory -> PumpCandidateSource -> PumpEvidenceEnricher) or the bot's
 * real ReadOnlyRpc over the shared Solana simulator. Trades are the real mainnet `buy` / `sell` logs with their
 * TradeEvent rewritten (strict Borsh still decodes). Disarmed; nothing is signed or sent.
 */
import assert from 'node:assert/strict';
import test from 'node:test';

import { ReadOnlyRpc, rpcProviderKey } from '../../meme_rpc_jito.mjs';
import { PumpCandidateSource, createPumpRelayStreamFactory } from '../../pump_candidate_source.mjs';
import { PumpEvidenceEnricher, curveStateKey } from '../../pump_evidence_enricher.mjs';
import { createSolanaNode } from '../../../tests/node/live_input_attack_sim_solana.mjs';
import {
  C, CREATE, CURVE, DEV, ENV0, FRAME, HEAD, MINT, S1, S1X, S2, S3, addr, curveAccount, frameTo, rpcOver, stream, trade, verdicts, world,
} from './w69_meme_stream_fixture.mjs';

// ---------------------------------------------------------------------------------------------------------------------
// Finding 1 (P1): every reserve transition from the create to the agreed state, chained in on-chain order
// ---------------------------------------------------------------------------------------------------------------------
test('F1 reviewer replay: launch + two same-slot buys, chain holds the second; dropping the FIRST buy is STREAM_TRADE_GAP', async () => {
  const b1 = trade(DEV, S1);
  const b2 = trade(S1, S2);
  const opts = { curve: S2, enricherOptions: { streamWaitMs: 30 } };
  const dropped = await stream({ notes: [CREATE, b2], ...opts });
  assert.equal(dropped.frames.at(-1).complete, false, 'the second buy alone must not complete the frame');
  assert.deepEqual(verdicts(dropped), ['STREAM_TRADE_GAP', 'STREAM_TRADE_GAP']);
  // round 4: the create frame is realigned to the newest tip (S1) and refused there; the queued S1 frame is that same tip
  assert.deepEqual(verdicts(await stream({ notes: [CREATE, b1], ...opts })), ['STREAM_TRADE_GAP'], 'dropping the second buy');
  assert.deepEqual(verdicts(await stream({ notes: [CREATE, b1, b2], ...opts })).at(-1), 'complete', 'every transition delivered');
  assert.deepEqual(verdicts(await stream({ notes: [CREATE, b2, b1], ...opts })).at(-1), 'complete', 'control: two same-slot buys in reverse order');
});

test('F1: a buy and a sell omitted between delivered trades (they move the curve, then a later buy) is STREAM_TRADE_GAP', async () => {
  // dev buy -> b1 (buy) -> s1 (sell) -> b3 (buy); the stream delivers the create and b3 only
  const b3 = trade(S1X, S3, { slot: C.slot + 1 });
  const r = await stream({ notes: [CREATE, b3], curve: S3, enricherOptions: { streamWaitMs: 30 } });
  assert.deepEqual(verdicts(r), ['STREAM_TRADE_GAP', 'STREAM_TRADE_GAP']);
  const full = await stream({ notes: [CREATE, trade(DEV, S1), trade(S1, S1X), b3], curve: S3 });
  assert.equal(verdicts(full).at(-1), 'complete', 'with the buy and sell delivered the chain reaches the state');
});

// ---------------------------------------------------------------------------------------------------------------------
// Finding 2 (P2): honest out-of-order delivery is not refused
// ---------------------------------------------------------------------------------------------------------------------
test('F2: a same-slot buy delivered BEFORE its create is buffered and replayed: the create frame completes', async () => {
  const b1 = trade(DEV, S1, { user: addr(66) });
  const r = await stream({ notes: [b1, CREATE], curve: S1 });
  assert.deepEqual(verdicts(r), ['complete']);
  assert.deepEqual(r.frames[0].events.filter((e) => e.kind === 'buy').map((e) => e.buyer), [C.expected.events[1].fields.user, addr(66)], 'the create frame carries the buffered buy');
  assert.equal(r.stats.source.orphansReplayed, 1);
});

test('F2: a trade delivered AFTER the evidence reads finished is waited for (bounded), not refused', async () => {
  const b1 = trade(DEV, S1);
  const b2 = trade(S1, S2);
  let readsAtDelivery = 0;
  const late = {
    ...b2,
    when: ({ deliver, rpc }) => new Promise((resolve) => {
      const poll = () => { // deliver once the first frame's two providers have answered every read (3 each)
        const n = [...rpc.fetcher.requests.values()].reduce((a, b) => a + b, 0);
        if (n < 6) return void setTimeout(poll, 1);
        readsAtDelivery = n;
        setTimeout(() => { deliver(); resolve(); }, 20);
      };
      poll();
    }),
  };
  const r = await stream({ notes: [CREATE, b1, late], curve: S2 });
  assert.ok(readsAtDelivery >= 6, 'the late trade arrived after the reads');
  assert.deepEqual(verdicts(r), ['complete'], 'no frame refused; round 4: one frame per tip, published at the newest tip');
  assert.equal(r.frames[0].events.filter((e) => e.kind === 'buy').length, 3, 'dev buy, b1 and the late b2');
});

test('F2: a chain with a step older than maxSlotLag that never linked answers at once (no wait on a dead chain)', async () => {
  const source = new PumpCandidateSource({ env: ENV0 });
  source.ingestLogs({ ...CREATE, err: null });
  source.ingestLogs({ ...trade(S1, S2), err: null }); // its predecessor (DEV -> S1) never arrives
  source.onSlot(C.slot + 20);
  const t0 = Date.now();
  assert.equal(await source.whenChained(MINT, curveStateKey(S2), 5_000), false);
  assert.ok(Date.now() - t0 < 1_000);
  assert.equal(await source.whenChained(MINT, curveStateKey(DEV), 5_000), true, 'the delivered prefix is linked');
  assert.equal(await source.whenChained(addr(9), curveStateKey(DEV), 5_000), false, 'untracked mint');
});

// ---------------------------------------------------------------------------------------------------------------------
// Finding 3 (P2): every read carries its own context slot >= the floor; the retry decision uses per-read slots
// ---------------------------------------------------------------------------------------------------------------------
/** The curve is S1 up to HEAD and S2 from HEAD + 1 (a trade lands in HEAD + 1). */
const movingWorld = () => {
  const w = world(curveAccount(S1));
  w.canon.accounts.set(CURVE, (slot) => curveAccount(slot > HEAD ? S2 : S1));
  return w;
};
/** Round 4: the frame's own trades reach S2 (the state both providers agree on once caught up). */
async function enrichOnce(nodes, limits = {}, frame = frameTo(S2, { slot: C.slot })) {
  const out = [];
  let now = FRAME.decision.ms;
  const enricher = new PumpEvidenceEnricher({ rpc: rpcOver(nodes), env: ENV0, nowFn: () => (now += 7), headSlotFn: () => HEAD + 1, onFrame: (f) => out.push(f), ...limits });
  enricher.submit(frame);
  await enricher.idle();
  return out[0];
}
const isAccounts = (method, params) => method === 'getMultipleAccounts' && params[0].length === 3;

test('F3 case one: curve read one slot behind but holders at the leader slot -> that provider is re-read (no false mismatch)', async () => {
  const w = movingWorld();
  const x = createSolanaNode({
    view: w.canon, name: 'x',
    hooks: { readAt: ({ method, params }) => (isAccounts(method, params) && !(params[1].minContextSlot > HEAD) ? HEAD : HEAD + 1) },
  });
  const y = createSolanaNode({ view: w.canon, name: 'y', hooks: { head: () => HEAD + 1 } });
  const f = await enrichOnce([x, y]);
  assert.equal(f.complete, true, f.enrichment.reason);
  assert.equal(f.enrichment.curve.realTokenReserves, S2.realTokenReserves.toString());
  assert.equal(x.log.filter((r) => isAccounts(r.method, r.params)).at(-1).params[1].minContextSlot, HEAD + 1, 'x re-read at the leader slot');
  assert.equal(y.count('getMultipleAccounts'), 2, 'the leader is not re-read');
});

test('F3 case two: a re-read pinned at slot N never accepts a holder list below N (getTokenLargestAccounts has no pin)', async () => {
  const w = movingWorld();
  const x = createSolanaNode({
    view: w.canon, name: 'x',
    hooks: { readAt: ({ method, params }) => (method === 'getTokenLargestAccounts' || !(params[1]?.minContextSlot > HEAD) ? HEAD : HEAD + 1) },
  });
  const y = createSolanaNode({ view: w.canon, name: 'y', hooks: { head: () => HEAD + 1 } });
  const f = await enrichOnce([x, y], { lagRetryMs: 5 });
  assert.equal(f.complete, false);
  assert.equal(f.enrichment.reason, 'STALE_READ');
  assert.equal(x.count('getTokenLargestAccounts'), 3, 'one first read + two bounded lag re-reads, then refused');
});

test('F3 bounded extra retry: a provider still behind at the first re-read (-32016) that catches up just after it is read once more', async () => {
  const w = movingWorld();
  let caughtUp = false;
  const x = createSolanaNode({
    view: w.canon, name: 'x',
    hooks: {
      head: () => (caughtUp ? HEAD + 1 : HEAD),
      request: (method, params) => {
        if (params[1]?.minContextSlot > HEAD && !caughtUp) setTimeout(() => { caughtUp = true; }, 20);
        return undefined;
      },
    },
  });
  const y = createSolanaNode({ view: w.canon, name: 'y', hooks: { head: () => HEAD + 1 } });
  const t0 = Date.now();
  const f = await enrichOnce([x, y]);
  assert.equal(f.complete, true, f.enrichment.reason);
  assert.ok(Date.now() - t0 >= 100, 'the extra re-read waited lagRetryMs');
  assert.deepEqual(x.log.filter((r) => isAccounts(r.method, r.params)).map((r) => r.params[1].minContextSlot), [C.slot, HEAD + 1, HEAD + 1]);
});

// ---------------------------------------------------------------------------------------------------------------------
// Finding 4 (P2): multi-label public suffixes never collapse distinct providers
// ---------------------------------------------------------------------------------------------------------------------
test('F4: rpc.provider-a.co.tz and rpc.provider-b.co.tz are two providers; one provider\'s subdomains stay one', () => {
  const start = (urls) => createPumpRelayStreamFactory({ env: { ...ENV0, MEME_JITO_RPC_URLS: urls } });
  assert.equal(typeof start('https://rpc.provider-a.co.tz/k,https://rpc.provider-b.co.tz/k'), 'function');
  assert.equal(new ReadOnlyRpc(['https://rpc.provider-a.co.tz/k', 'https://rpc.provider-b.co.tz/k'], { env: ENV0 }).providerCount, 2);
  for (const [a, b] of [['rpc.provider-a.com.gh', 'rpc.provider-b.com.gh'], ['x.p-a.or.tz', 'x.p-b.or.tz'], ['a.p1.co.uk', 'a.p2.co.uk']]) {
    assert.notEqual(rpcProviderKey(`https://${a}/`), rpcProviderKey(`https://${b}/`), `${a} vs ${b}`);
  }
  for (const [a, b] of [['a.provider-a.co.tz', 'b.provider-a.co.tz'], ['rpc.onehost.io', 'RPC.ONEHOST.io.'], ['a.g.alchemy.com', 'b.g.alchemy.com'], ['eu.helius-rpc.com', 'mainnet.helius-rpc.com']]) {
    assert.equal(rpcProviderKey(`https://${a}/`), rpcProviderKey(`https://${b}/`), `${a} vs ${b}`);
  }
  assert.throws(() => start('https://a.provider-a.co.tz/k,https://b.provider-a.co.tz/k'), (e) => e.code === 'EVIDENCE_NEEDS_TWO_RPC_HOSTS');
  assert.equal(rpcProviderKey('https://rpc.provider-a.invalid/k'), 'rpc.provider-a.invalid', 'reserved names keep the full host');
  assert.equal(rpcProviderKey('https://10.0.0.1:8899/'), '10.0.0.1');
  assert.equal(rpcProviderKey('not a url'), null);
});

// ---------------------------------------------------------------------------------------------------------------------
// Latency: honest in-step providers stay one parallel round (no retry, no stream wait)
// ---------------------------------------------------------------------------------------------------------------------
test('hot path: in-order honest stream -> one parallel round per provider, no wait; frame time reported', async () => {
  const b1 = trade(DEV, S1);
  const t0 = process.hrtime.bigint();
  const r = await stream({ notes: [CREATE, b1], curve: S1 });
  const ms = Number(process.hrtime.bigint() - t0) / 1e6;
  // round 4: the create frame's reads already show b1's state; it is published at that (newest) tip with no extra read and
  // the queued b1 frame, the same tip, is superseded: one frame, one parallel round
  assert.deepEqual(verdicts(r), ['complete']);
  assert.ok(ms < 300, `no stream wait / lag backoff on the honest path (${ms.toFixed(1)} ms)`);
  const reads = [...r.rpc.fetcher.requests.values()];
  // round 11: + getBlocks and one getBlock per slot of [create, read slot] (3 slots), each provider once
  assert.deepEqual(reads, [7, 7], 'one frame x (accounts + largest + holders + getBlocks + 3 x getBlock), each provider once');
});
