// W69 round 3 (lane-b): the #813 round-2 cross-vendor review findings and the #809 integration items, kept as permanent
// tests of the Sui provider quorum. Each one fails on 89038fa2 (#813 r2) or on the naive #809 + #813 merge.
//   F1: checkpoint epochs are compared provider vs provider; a missing epoch is a disagreement in any order.
//   F2: a gas price is never cached under an epoch its own replies did not prove.
//   F3: mixed GraphQL + JSON-RPC: the JSON-RPC gas read uses the documented methods, and the default (disarmed)
//       transport never takes one provider's gas price without asking the other.
//   F4: an endpoint that starts timing out after verification leaves the active set, is re-probed off the hot path,
//       and a tick never waits for it once a quorum answered.
//   Ia: the quorum gas read is `{ epoch, referenceGasPrice }` pairs; >= 2 must match for the requested epoch.
//   Ib: a page pinned with `atCheckpoint` is labelled with that checkpoint, not the provider's head.
// Offline: globalThis.fetch is trapped; every endpoint is the Sui GraphQL simulator or a JSON-RPC stub in this file.
import assert from 'node:assert/strict';
import { performance } from 'node:perf_hooks';
import test from 'node:test';
import { setTimeout as wait } from 'node:timers/promises';

import { normalizeSuiAddress } from '../../sui_bcs_ptb.mjs';
import { createSuiStreamingTransport, makeSuiGraphqlClient, makeSuiRpc } from '../../sui_rpc.mjs';
import { createSuiNode, createSuiWorld, suiFetch, suiPersona, suiRow } from '../../../tests/node/live_input_attack_sim_sui.mjs';

globalThis.fetch = () => { throw new Error('network trap: this test is offline'); };

const NOW_MS = 1_800_000_000_000;
const A = 'https://sui-gql-a.example.invalid/graphql';
const B = 'https://sui-gql-b.example.invalid/graphql';
const C = 'https://sui-gql-c.example.invalid/graphql';
const R = 'https://fullnode.private-r.example.invalid';
const addr = (b) => normalizeSuiAddress(`0x${b.repeat(32)}`);
const POOL = addr('a3');
const T = `${addr('d2')}::amm::Pool`;
const HEAD = 250_000_000n;

const mkWorld = ({ hot = false } = {}) => createSuiWorld({ headSeq: HEAD, headTimestampMs: BigInt(NOW_MS - 250), objects: new Map([
  [POOL, ({ checkpoint }) => suiRow(POOL, {
    isv: 13, version: hot ? String(1000n + checkpoint.seq % 1_000_000n) : '55', type: T,
    json: { reserve: hot ? String(checkpoint.seq) : '5', inner: { fee: '30' } },
  })],
]) });
const mk = (nodes, extra = {}) => {
  const urls = [...nodes.keys()];
  return createSuiStreamingTransport({ urls, fetch: suiFetch(nodes), allowLoopbackHttp: false, now: () => NOW_MS, ...extra });
};
const code = (c) => (err) => { assert.equal(err.code, c, err.message); return true; };
const tick = async (t) => {
  const snap = await t.fetchTickSnapshot({});
  return { snap, rows: await t.multiGetObjects([POOL]) };
};
/** Headers that carry no gas price; the epoch read (`ApexRefGasPrice`) answers `gas` = { epochId, referenceGasPrice }. */
const gasNode = (w, gas, name = 'gas') => createSuiNode({ view: w.canon, name, hooks: {
  claim: (json) => ({ ...json, epoch: { epochId: 900, referenceGasPrice: null } }),
  request: (op) => (op === 'ApexRefGasPrice' ? { data: { epoch: gas } } : undefined),
} });

// A JSON-RPC fullnode that serves only documented methods (anything else is JSON-RPC "Method not found").
function legacyFetch(w, gqlNodes, asked, { gasPrice = '750' } = {}) {
  const gql = suiFetch(gqlNodes);
  return async (url, init) => {
    if (!String(url).startsWith(R)) return gql(url, init);
    const req = JSON.parse(init.body);
    asked.push(req.method);
    const head = w.canon.headCheckpoint();
    const reply = (payload) => ({ ok: true, status: 200, headers: new Headers({ 'Content-Type': 'application/json' }), json: async () => payload });
    const result = (value) => reply({ jsonrpc: '2.0', id: req.id, result: value });
    switch (req.method) {
      case 'sui_getChainIdentifier': return result(w.chainId);
      case 'sui_getLatestCheckpointSequenceNumber': return result(String(head.seq));
      case 'sui_getCheckpoint': {
        const cp = w.canon.checkpoint(BigInt(req.params[0]));
        return result({ sequenceNumber: String(cp.seq), digest: cp.digest, timestampMs: String(cp.timestampMs), epoch: String(cp.epoch) });
      }
      case 'sui_multiGetObjects': return result(req.params[0].map((id) => {
        const row = w.canon.object(id, head);
        return { data: { objectId: row.objectId, version: row.version, digest: row.digest, owner: { Shared: { initial_shared_version: 13 } }, type: row.type,
          content: { dataType: 'moveObject', type: row.type, fields: { ...row.json, inner: { type: `${addr('d2')}::amm::Inner`, fields: { fee: Number(row.json.inner.fee) } } } } } };
      }));
      case 'suix_getReferenceGasPrice': return result(gasPrice);
      case 'suix_getLatestSuiSystemState': return result({ epoch: String(head.epoch), referenceGasPrice: gasPrice });
      default: return reply({ jsonrpc: '2.0', id: req.id, error: { code: -32601, message: 'Method not found' } });
    }
  };
}

test('F1: a missing checkpoint epoch is a disagreement whatever the provider order; a different epoch refuses too', async () => {
  const w = mkWorld();
  const noEpoch = () => createSuiNode({ view: w.canon, name: 'no-epoch', hooks: { claim: (json) => ({ ...json, epoch: null }) } });
  const nextEpoch = () => createSuiNode({ view: w.canon, name: 'epoch-901', hooks: { claim: (json) => ({ ...json, epoch: { ...json.epoch, epochId: 901 } }) } });
  const honest = () => suiPersona.honest(w);
  for (const order of [
    [noEpoch(), honest()], [honest(), noEpoch()],
    [noEpoch(), honest(), nextEpoch()], [honest(), nextEpoch(), noEpoch()],
    [honest(), nextEpoch()], [nextEpoch(), honest()],
  ]) {
    const t = mk(new Map(order.map((n, i) => [[A, B, C][i], n])), { requireQuorum: true });
    await assert.rejects(t.fetchTickSnapshot({}), code('CHECKPOINT_QUORUM_MISMATCH'), order.map((n) => n.name).join(','));
  }
  // honest control: every provider reports epoch 900
  const ok = await mk(new Map([[A, honest()], [B, honest()], [C, honest()]])).fetchTickSnapshot({});
  assert.equal(ok.checkpoint.epoch, '900');
});

test('F2: gas replies for epoch 901 are never cached under the checkpoint epoch 900', async () => {
  const w = mkWorld();
  const t = mk(new Map([[A, gasNode(w, { epochId: 901, referenceGasPrice: '900' })], [B, gasNode(w, { epochId: 901, referenceGasPrice: '900' })]]));
  const snap = await t.fetchTickSnapshot({});
  assert.equal(snap.checkpoint.epoch, '900');
  assert.equal(snap.checkpoint.referenceGasPrice, null);
  await assert.rejects(t.gasPriceCache.get({ epoch: snap.checkpoint.epoch }), code('GAS_PRICE_QUORUM_UNCONFIRMED'));
  assert.equal(t.gasPriceCache.stats().cachedGasPrice, null);
  assert.equal(t.gasPriceCache.peek({ epoch: '900' }), null);
  await assert.rejects(t.sui_getReferenceGasPrice(), code('GAS_PRICE_QUORUM_UNCONFIRMED'));
});

test('Ia: the quorum gas read needs 2 matching (epoch, price) pairs for the requested epoch and caches that epoch', async () => {
  const w = mkWorld();
  // two agreeing providers, no gas price in the headers: the epoch read sizes the tick
  const t = mk(new Map([[A, gasNode(w, { epochId: 900, referenceGasPrice: '750' })], [B, gasNode(w, { epochId: 900, referenceGasPrice: '750' })]]));
  await t.fetchTickSnapshot({});
  assert.equal(await t.gasPriceCache.get({ epoch: '900' }), '750');
  assert.deepEqual([t.gasPriceCache.stats().cachedGasPrice, t.gasPriceCache.stats().cachedEpoch], ['750', '900']);
  assert.equal(await t.sui_getReferenceGasPrice(), '750');
  // providers on either side of the epoch boundary: one witness for 901 is not a quorum
  const split = mk(new Map([[A, gasNode(w, { epochId: 901, referenceGasPrice: '800' })], [B, gasNode(w, { epochId: 900, referenceGasPrice: '750' })]]));
  await assert.rejects(split.gasPriceCache.get({ epoch: '901' }), code('GAS_PRICE_QUORUM_UNCONFIRMED'));
  // ... two witnesses for 901 among three providers are
  const three = mk(new Map([[A, gasNode(w, { epochId: 901, referenceGasPrice: '800' })], [B, gasNode(w, { epochId: 900, referenceGasPrice: '750' })], [C, gasNode(w, { epochId: 901, referenceGasPrice: '800' })]]));
  assert.equal(await three.gasPriceCache.get({ epoch: '901' }), '800');
  assert.equal(three.gasPriceCache.stats().cachedEpoch, '901');
  // two witnesses for the same epoch with different prices refuse
  const liar = mk(new Map([[A, gasNode(w, { epochId: 900, referenceGasPrice: '5000' })], [B, gasNode(w, { epochId: 900, referenceGasPrice: '750' })]]));
  await assert.rejects(liar.gasPriceCache.get({ epoch: '900' }), code('GAS_PRICE_QUORUM_MISMATCH'));
});

test('F3a: JSON-RPC asks the documented suix_ gas methods; a GraphQL + JSON-RPC quorum confirms the gas price', async () => {
  const w = mkWorld();
  const asked = [];
  const t = createSuiStreamingTransport({ urls: [A, R], requireQuorum: true, now: () => NOW_MS, fetch: legacyFetch(w, new Map([[A, suiPersona.honest(w)]]), asked) });
  for (let i = 0; i < 3; i += 1) {
    const { rows } = await tick(t);
    assert.equal(rows[0].version, '55');
    assert.equal(await t.sui_getReferenceGasPrice(), '750');
  }
  assert.ok(asked.includes('suix_getLatestSuiSystemState'));
  assert.ok(!asked.includes('sui_getReferenceGasPrice'), `undocumented method asked: ${[...new Set(asked)]}`);
  // the scalar read on a JSON-RPC client is the documented `suix_getReferenceGasPrice`
  const direct = [];
  const rpc = makeSuiRpc(R, { fetch: legacyFetch(w, new Map(), direct) });
  assert.equal(await rpc.sui_getReferenceGasPrice(), '750');
  assert.deepEqual(direct, ['sui_getChainIdentifier', 'suix_getReferenceGasPrice']);
});

test('F3b: the default (disarmed) GraphQL + JSON-RPC transport never takes the GraphQL gas price without asking JSON-RPC', async () => {
  const w = mkWorld();
  const asked = [];
  const t = createSuiStreamingTransport({ urls: [A, R], now: () => NOW_MS, fetch: legacyFetch(w, new Map([[A, suiPersona.gasPriceLiar(w, { referenceGasPrice: '5000' })]]), asked) });
  const snap = await t.fetchTickSnapshot({});
  // what the one provider claims in its header no longer rides on the head (the keeper seeds from the head)...
  assert.equal(snap.checkpoint.referenceGasPrice ?? null, null);
  assert.equal(t.gasPriceCache.stats().cachedGasPrice, null); // ...and is never cached on its word
  await assert.rejects(t.sui_getReferenceGasPrice(), code('GAS_PRICE_QUORUM_MISMATCH'));
  assert.ok(asked.includes('suix_getLatestSuiSystemState'), 'the JSON-RPC provider was asked');
  // honest control on the same topology
  const ok = createSuiStreamingTransport({ urls: [A, R], now: () => NOW_MS, fetch: legacyFetch(w, new Map([[A, suiPersona.honest(w)]]), []) });
  await ok.fetchTickSnapshot({});
  assert.equal(await ok.sui_getReferenceGasPrice(), '750');
});

test('F4: a provider that starts timing out after verification is dropped, re-probed off the hot path, and rejoins', async (t) => {
  const w = mkWorld();
  const nodes = new Map([[A, suiPersona.honest(w)], [B, suiPersona.honest(w)], [C, suiPersona.honest(w)]]);
  const network = suiFetch(nodes);
  let slow = false;
  let clock = NOW_MS;
  const TIMEOUT_MS = 300;
  const askedC = []; // every request sent to C (a slow one never reaches its node log)
  const transport = createSuiStreamingTransport({
    urls: [A, B, C], requireQuorum: true, timeoutMs: TIMEOUT_MS, allowLoopbackHttp: false, now: () => clock,
    fetch: async (url, init) => {
      if (String(url) === C) askedC.push(/^\s*query\s+(\w+)/.exec(JSON.parse(init.body).query)[1]);
      if (slow && String(url) === C) await wait(10_000, undefined, { signal: init.signal });
      return network(url, init);
    },
  });
  const timed = async () => { const start = performance.now(); await tick(transport); return performance.now() - start; };
  await timed();
  slow = true;
  // the first tick after C slows down is answered by A + B: it does not wait for C's timeout (both waves)
  const first = await timed();
  assert.ok(first < TIMEOUT_MS / 2, `first slow tick took ${first.toFixed(1)} ms`);
  await wait(TIMEOUT_MS + 50); // C's abandoned reads time out in the background
  assert.equal(transport.getTelemetry().endpointsDown, 1);
  const before = askedC.length;
  const times = [];
  for (let i = 0; i < 20; i += 1) times.push(await timed());
  // 20 ticks send C nothing but ONE background re-probe (a head read); the next waits for the 1 s backoff
  assert.deepEqual(askedC.slice(before), ['ApexCheckpointHeader']);
  times.sort((x, y) => x - y);
  assert.ok(times.at(-1) < TIMEOUT_MS / 2, `slowest tick with C dropped took ${times.at(-1).toFixed(1)} ms`);
  t.diagnostic(`one slow provider: first tick ${first.toFixed(1)} ms; then p50 ${times[9].toFixed(1)} ms, max ${times.at(-1).toFixed(1)} ms (timeout ${TIMEOUT_MS} ms)`);
  // C answers again: the next due re-probe (after the 1 s backoff) brings it back
  slow = false;
  await wait(TIMEOUT_MS + 50); // the in-flight re-probe finishes (it timed out)
  clock += 1_000;
  await tick(transport);
  await wait(10);
  assert.deepEqual([transport.getTelemetry().endpointsDown, transport.getTelemetry().endpointRecoveries], [0, 1]);
  const reads = nodes.get(C).count('ApexMultiGetObjects');
  await tick(transport);
  await wait(10); // the tick returned on the first two answers; C's read lands just after
  assert.equal(nodes.get(C).count('ApexMultiGetObjects'), reads + 1, 'C is asked again after it recovered');
});

test('Ib: a page pinned with atCheckpoint is labelled with that checkpoint; an unpinned page with the root checkpoint', async () => {
  const w = mkWorld({ hot: true });
  for (const order of [[suiPersona.honest(w), suiPersona.stale(w, { behind: 1n })], [suiPersona.stale(w, { behind: 1n }), suiPersona.honest(w)]]) {
    const t = mk(new Map([[A, order[0]], [B, order[1]]]));
    const { snap, rows } = await tick(t);
    assert.equal(snap.checkpoint.sequenceNumber, String(HEAD - 1n));
    assert.equal(rows.snapshotCheckpoint, String(HEAD - 1n), 'the pinned checkpoint, not the provider head');
    assert.equal(rows[0].json.reserve, String(HEAD - 1n));
  }
  const client = makeSuiGraphqlClient(A, { fetch: suiFetch(new Map([[A, suiPersona.honest(w)]])) });
  assert.equal((await client.multiGetObjects([POOL])).snapshotCheckpoint, String(HEAD));
  assert.equal((await client.multiGetObjects([POOL], { atCheckpoint: String(HEAD - 5n) })).snapshotCheckpoint, String(HEAD - 5n));
});

// #813 round-3 cross-vendor review lead: the keeper seeds its gas cache from the checkpoint head it is handed. With >= 2
// providers configured but requireQuorum off (failover / pushed paths), one provider's header price must not ride on
// that head, or it would bypass the gas quorum. The head carries no price; the quorum gas read decides.
test('R3 lead: a single-provider head never carries a header gas price onward when >= 2 providers are configured', async () => {
  // 1 GraphQL + 1 JSON-RPC, requireQuorum off: the checkpoint comes from one provider (failover), but two providers are
  // configured, so the gas price is decided only by the quorum gas read, never by that provider's header.
  const w = mkWorld();
  const highHeader = createSuiNode({ view: w.canon, name: 'a-high', hooks: {
    claim: (json) => ({ ...json, epoch: { epochId: 900, referenceGasPrice: '750000' } }),
  } });
  const t = createSuiStreamingTransport({ urls: [A, R], now: () => NOW_MS, fetch: legacyFetch(w, new Map([[A, highHeader]]), []) });
  const head = await t.getLatestCheckpointHeader();
  assert.equal(head.referenceGasPrice ?? null, null, `head carried ${head.referenceGasPrice}`);
  const snap = await t.fetchTickSnapshot({});
  assert.equal(snap.checkpoint.referenceGasPrice ?? null, null, `snapshot carried ${snap.checkpoint.referenceGasPrice}`);
});
