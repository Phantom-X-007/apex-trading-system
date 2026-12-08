// W69 round 2 (lane-b): the #813 cross-vendor review scenarios, kept as permanent tests of the Sui provider quorum.
//   B1 (S3, S3b, S7): object rows must agree on the whole owner (address owner, parent object), not only its kind.
//   B2 (S1a, S1b):    honest providers one checkpoint apart are confirmed at the lower checkpoint, in either order.
//   B3 (S6):          an endpoint down at start-up is re-probed in the background (bounded backoff) and rejoins.
//   N1 (S2a, S2c):    object reads are pinned to the confirmed checkpoint (`ObjectKey.atCheckpoint`), so a busy pool
//                     answers the same version on providers at different heads.
//   N2 (S5a, S5b):    GraphQL + JSON-RPC providers: GraphQL-only quorum when >= 2 GraphQL, else rows compared in one shape.
//   N3 (S4b, S5c):    the reference gas price needs >= 2 agreeing providers; a missing answer is never agreement.
// Offline: globalThis.fetch is trapped; every endpoint is the Sui GraphQL simulator or a JSON-RPC stub in this file.
import assert from 'node:assert/strict';
import test from 'node:test';

import { normalizeSuiAddress } from '../../sui_bcs_ptb.mjs';
import { createSuiStreamingTransport } from '../../sui_rpc.mjs';
import { createSuiNode, createSuiWorld, suiFetch, suiPersona, suiRow } from '../../../tests/node/live_input_attack_sim_sui.mjs';

globalThis.fetch = () => { throw new Error('network trap: this test is offline'); };

const NOW_MS = 1_800_000_000_000;
const A = 'https://sui-gql-a.example.invalid/graphql';
const B = 'https://sui-gql-b.example.invalid/graphql';
const C = 'https://sui-gql-c.example.invalid/graphql';
const RPC = 'https://fullnode.private-c.example.invalid';
const addr = (b) => normalizeSuiAddress(`0x${b.repeat(32)}`);
const POOL = addr('a3');
const OWNED = addr('a5');
const FIELD = addr('a6');
const OPERATOR = addr('0c');
const OTHER = addr('0d');
const T = `${addr('d2')}::amm::Pool`;
const HEAD = 250_000_000n;

// A hot pool: its version and reserve move every checkpoint (as busy Cetus / DeepBook pools do).
const hotPool = ({ checkpoint }) => suiRow(POOL, { isv: 13, version: String(1000n + checkpoint.seq % 1_000_000n), type: T, json: { reserve: String(checkpoint.seq) } });
const mkWorld = () => createSuiWorld({ headSeq: HEAD, headTimestampMs: BigInt(NOW_MS - 250), objects: new Map([
  [POOL, hotPool],
  [OWNED, suiRow(OWNED, { version: '77', type: `${addr('d2')}::cap::Cap`, json: { n: '1' }, owner: { kind: 'AddressOwner', address: OTHER } })],
  [FIELD, suiRow(FIELD, { version: '9', type: `0x2::dynamic_field::Field<u64, u64>`, json: { id: FIELD, name: '1', value: '2' }, owner: { kind: 'ObjectOwner', parentOwner: addr('e7') } })],
]) });
const mk = (nodes, urls = [A, B], extra = {}) => createSuiStreamingTransport({
  urls, fetch: suiFetch(new Map(nodes.map((n, i) => [urls[i], n]))), allowLoopbackHttp: false, now: () => NOW_MS, ...extra,
});
const tickThenObjects = async (t, ids) => { const snap = await t.fetchTickSnapshot({}); return { snap, rows: await t.multiGetObjects(ids) }; };
const code = (c) => (err) => { assert.equal(err.code, c, err.message); return true; };
const settle = () => new Promise((r) => setImmediate(r));

test('B2 S1a/S1b: honest providers one checkpoint apart confirm the lower checkpoint in either order', async () => {
  const w = mkWorld();
  for (const order of [[suiPersona.honest(w), suiPersona.stale(w, { behind: 1n })], [suiPersona.stale(w, { behind: 1n }), suiPersona.honest(w)]]) {
    const snap = await mk(order).fetchTickSnapshot({});
    assert.equal(snap.checkpoint.sequenceNumber, String(HEAD - 1n));
    assert.equal(snap.checkpoint.digest, w.canon.checkpoint(HEAD - 1n).digest);
    assert.deepEqual({ ...snap.quorum }, { checkpoint: String(HEAD - 1n), providers: 2, pinnedReads: true });
    assert.equal(snap.checkpoint.referenceGasPrice, '750'); // both providers report it at the confirmed checkpoint
  }
  // same head: one wave, no by-number read
  const same = await mk([suiPersona.honest(w), suiPersona.honest(w)]).fetchTickSnapshot({});
  assert.equal(same.checkpoint.sequenceNumber, String(HEAD));
  assert.equal(same.checkpointRtts, 1);
});

test('N1 S2a/S2c: a hot pool read at the confirmed checkpoint agrees across providers at different heads', async () => {
  const w = mkWorld();
  const lagFirst = await tickThenObjects(mk([suiPersona.stale(w, { behind: 1n }), suiPersona.honest(w)]), [POOL]);
  assert.equal(lagFirst.rows[0].json.reserve, String(HEAD - 1n));
  assert.equal(lagFirst.rows[0].version, String(1000n + (HEAD - 1n) % 1_000_000n));
  // the honest node at N was asked for checkpoint N-1, not its head
  const honest = suiPersona.honest(w);
  await tickThenObjects(mk([honest, suiPersona.stale(w, { behind: 1n })]), [POOL]);
  const objectReads = honest.log.filter((r) => r.op === 'ApexMultiGetObjects');
  assert.deepEqual(objectReads.map((r) => r.variables.keys), [[{ address: POOL, atCheckpoint: Number(HEAD - 1n) }]]);
  // S2c: the lagging provider catches up next tick on the same transport
  let behind = 1n;
  const catching = createSuiNode({ view: w.canon, name: 'catchup', hooks: { head: (v) => v.checkpoint(v.head - behind) } });
  const t = mk([suiPersona.honest(w), catching]);
  assert.equal((await tickThenObjects(t, [POOL])).snap.checkpoint.sequenceNumber, String(HEAD - 1n));
  behind = 0n;
  w.advance(1n);
  const next = await tickThenObjects(t, [POOL]);
  assert.equal(next.snap.checkpoint.sequenceNumber, String(HEAD + 1n));
  assert.equal(next.rows[0].json.reserve, String(HEAD + 1n));
});

test('B1 S3/S3b/S7: object rows must agree on the owner address and the parent object, not only the owner kind', async () => {
  const w = mkWorld();
  const ownerLiar = suiPersona.rowLiar(w, { name: 'owner-liar', edit: (raw, { id }) => (id === OWNED ? { ...raw, owner: { __typename: 'AddressOwner', address: { address: OPERATOR } } } : raw) });
  await assert.rejects(tickThenObjects(mk([ownerLiar, suiPersona.honest(w)]), [OWNED]), code('OBJECT_QUORUM_MISMATCH'));
  const kindLiar = suiPersona.rowLiar(w, { name: 'kind-liar', edit: (raw, { id }) => (id === OWNED ? { ...raw, owner: { __typename: 'Immutable' } } : raw) });
  await assert.rejects(tickThenObjects(mk([kindLiar, suiPersona.honest(w)]), [OWNED]), code('OBJECT_QUORUM_MISMATCH'));
  // S7 on the live owner shape: ObjectOwner { address { address } } carries the parent object
  const parentLiar = suiPersona.rowLiar(w, { name: 'parent-liar', edit: (raw, { id }) => (id === FIELD ? { ...raw, owner: { __typename: 'ObjectOwner', address: { address: addr('e8') } } } : raw) });
  await assert.rejects(tickThenObjects(mk([parentLiar, suiPersona.honest(w)]), [FIELD]), code('OBJECT_QUORUM_MISMATCH'));
  // honest control: both providers agree, the owner (address / parent) is returned exactly
  const ok = await tickThenObjects(mk([suiPersona.honest(w), suiPersona.honest(w)]), [OWNED, FIELD]);
  assert.deepEqual({ ...ok.rows[0].owner }, { kind: 'AddressOwner', address: OTHER });
  assert.deepEqual({ ...ok.rows[1].owner }, { kind: 'ObjectOwner', parentOwner: addr('e7') });
});

test('B3 S6: an endpoint down at start-up is re-probed off the hot path and rejoins; a still-down one backs off', async () => {
  const w = mkWorld();
  let down = true;
  const flaky = createSuiNode({ view: w.canon, name: 'flaky', hooks: { request: () => { if (down) throw new Error('down'); return undefined; } } });
  const t = mk([suiPersona.honest(w), flaky]);
  await assert.rejects(t.fetchTickSnapshot({}), code('QUORUM_NEEDS_TWO_PROVIDERS'));
  assert.equal(t.getTelemetry().endpointsDown, 1);
  down = false;
  // the next call starts the re-probe in the background and is not held for it
  await assert.rejects(t.fetchTickSnapshot({}), code('QUORUM_NEEDS_TWO_PROVIDERS'));
  await settle();
  const { snap, rows } = await tickThenObjects(t, [POOL]);
  assert.equal(snap.checkpoint.sequenceNumber, String(HEAD));
  assert.equal(rows.length, 1);
  assert.deepEqual([t.getTelemetry().endpointsDown, t.getTelemetry().endpointRecoveries], [0, 1]);

  // never recovers: probed on the next call, then not again until the 1 s backoff has passed (clock frozen here)
  let clock = NOW_MS;
  const dead = suiPersona.down(w);
  const t2 = mk([suiPersona.honest(w), dead], [A, B], { now: () => clock });
  await assert.rejects(t2.fetchTickSnapshot({}), code('QUORUM_NEEDS_TWO_PROVIDERS'));
  const probes = () => dead.count('ApexChainId');
  assert.equal(probes(), 1);
  for (let i = 0; i < 3; i += 1) { await assert.rejects(t2.fetchTickSnapshot({}), code('QUORUM_NEEDS_TWO_PROVIDERS')); await settle(); }
  assert.equal(probes(), 2);
  clock += 1_000;
  await assert.rejects(t2.fetchTickSnapshot({}), code('QUORUM_NEEDS_TWO_PROVIDERS'));
  await settle();
  assert.equal(probes(), 3);
});

test('N3 S4b: a gas price only one provider reports is never used; disagreement refuses in either order', async () => {
  const w = mkWorld();
  for (const nodes of [[suiPersona.gasPriceLiar(w, { referenceGasPrice: '750000' }), suiPersona.honest(w)], [suiPersona.honest(w), suiPersona.gasPriceLiar(w, { referenceGasPrice: '750000' })]]) {
    const t = mk(nodes);
    await assert.rejects(t.fetchTickSnapshot({}), code('GAS_PRICE_QUORUM_MISMATCH'));
    assert.equal(t.getTelemetry().gasPriceCache.cachedGasPrice, null);
    await assert.rejects(t.sui_getReferenceGasPrice(), code('GAS_PRICE_QUORUM_MISMATCH'));
  }
  const honest = mk([suiPersona.honest(w), suiPersona.honest(w)]);
  await honest.fetchTickSnapshot({});
  assert.equal(await honest.sui_getReferenceGasPrice(), '750');
});

// ---- N2: a JSON-RPC private fullnode beside GraphQL providers (JSON-RPC renders UIDs as { id } and structs as { type, fields })
function jsonRpcNode(w) {
  return (body) => {
    const head = w.canon.headCheckpoint();
    switch (body.method) {
      case 'sui_getChainIdentifier': return w.chainId;
      case 'sui_getLatestCheckpointSequenceNumber': return String(head.seq);
      case 'sui_getCheckpoint': { const cp = w.canon.checkpoint(BigInt(body.params[0])); return { sequenceNumber: String(cp.seq), digest: cp.digest, timestampMs: String(cp.timestampMs), epoch: String(cp.epoch) }; }
      case 'sui_multiGetObjects': return body.params[0].map((id) => {
        const row = w.canon.object(id, head);
        if (!row) return { error: { code: 'notExists' } };
        const owner = row.owner.kind === 'Shared' ? { Shared: { initial_shared_version: Number(row.owner.initialSharedVersion) } } : { AddressOwner: row.owner.address };
        const { id: _id, inner, ...rest } = row.json;
        const fields = { ...rest, id: { id: row.objectId }, inner: { type: `${addr('d2')}::amm::Inner`, fields: { ...inner, fee: Number(inner.fee) } } };
        return { data: { objectId: row.objectId, version: row.version, digest: row.digest, type: row.type, owner, content: { dataType: 'moveObject', type: row.type, fields } } };
      });
      default: throw new Error(`unserved ${body.method}`);
    }
  };
}
function mixedFetch(gqlRoutes, rpcRoutes) {
  const g = suiFetch(gqlRoutes);
  return async (url, init) => {
    const h = rpcRoutes.get(String(url)) ?? rpcRoutes.get(String(url).replace(/\/$/, ''));
    if (!h) return g(url, init);
    const body = JSON.parse(init.body);
    const payload = { jsonrpc: '2.0', id: body.id, result: h(body) };
    return { ok: true, status: 200, headers: new Headers({ 'Content-Type': 'application/json' }), json: async () => payload, text: async () => JSON.stringify(payload) };
  };
}

test('N2 S5a/S5b/S5c: GraphQL + JSON-RPC providers agree on the same object; a JSON-RPC witness without a gas price is not agreement', async () => {
  const w = createSuiWorld({ headSeq: HEAD, headTimestampMs: BigInt(NOW_MS - 250), objects: new Map([
    [POOL, suiRow(POOL, { isv: 13, version: '55', type: T, json: { id: POOL, reserve: '5', inner: { fee: '30' } } })],
  ]) });
  const mkMixed = (urls, gql) => createSuiStreamingTransport({
    urls, fetch: mixedFetch(gql, new Map([[RPC, jsonRpcNode(w)]])), allowLoopbackHttp: false, now: () => NOW_MS, requireQuorum: true,
  });
  // S5a: 1 GraphQL + 1 JSON-RPC (legacy quorum): rows compared in one shape
  const s5a = await tickThenObjects(mkMixed([A, RPC], new Map([[A, suiPersona.honest(w)]])), [POOL]);
  assert.equal(s5a.snap.quorum.pinnedReads, false);
  assert.deepEqual(s5a.rows[0].json, { id: POOL, reserve: '5', inner: { fee: '30' } });
  // a lie in a nested field still differs after the shapes are aligned
  const liar = suiPersona.rowLiar(w, { edit: (raw) => ({ ...raw, asMoveObject: { contents: { ...raw.asMoveObject.contents, json: { ...raw.asMoveObject.contents.json, inner: { fee: '31' } } } } }) });
  await assert.rejects(tickThenObjects(mkMixed([A, RPC], new Map([[A, liar]])), [POOL]), code('OBJECT_QUORUM_MISMATCH'));
  // S5b: 2 GraphQL + 1 JSON-RPC fallback: the GraphQL providers are the quorum, pinned to the checkpoint
  const gqlNode = suiPersona.honest(w);
  const t5b = mkMixed([A, C, RPC], new Map([[A, gqlNode], [C, suiPersona.honest(w)]]));
  const s5b = await tickThenObjects(t5b, [POOL]);
  assert.equal(s5b.snap.quorum.pinnedReads, true);
  assert.equal(s5b.rows[0].version, '55');
  assert.equal(t5b.getTelemetry().jsonRpcRequests, 1); // its start-up chain check only
  // S5c: GraphQL claims 750000, the JSON-RPC witness reports no gas price -> not seeded, the gas quorum refuses
  const t5c = mkMixed([A, RPC], new Map([[A, suiPersona.gasPriceLiar(w, { referenceGasPrice: '750000' })]]));
  const snap = await t5c.fetchTickSnapshot({});
  assert.equal(snap.checkpoint.referenceGasPrice, null);
  assert.equal(t5c.getTelemetry().gasPriceCache.cachedGasPrice, null);
  await assert.rejects(t5c.sui_getReferenceGasPrice(), code('GAS_PRICE_QUORUM_UNCONFIRMED'));
});

test('the multiGetObjects query matches the live Sui GraphQL schema: ObjectOwner, atCheckpoint, no Parent fragment', async () => {
  const w = mkWorld();
  const seen = [];
  const node = suiPersona.honest(w);
  const fetchImpl = suiFetch(new Map([[A, node], [B, suiPersona.honest(w)]]));
  const t = createSuiStreamingTransport({
    urls: [A, B], allowLoopbackHttp: false, now: () => NOW_MS,
    fetch: (url, init) => { if (String(url) === A) seen.push(JSON.parse(init.body)); return fetchImpl(url, init); },
  });
  await tickThenObjects(t, [POOL]);
  const q = seen.find((b) => /ApexMultiGetObjects/.test(b.query));
  assert.match(q.query, /\.\.\. on ObjectOwner \{\s*address \{\s*address\s*\}\s*\}/);
  assert.doesNotMatch(q.query, /on Parent/);
  assert.match(q.query, /multiGetObjects\(keys: \$keys\)/);
  assert.equal(typeof q.variables.keys[0].atCheckpoint, 'number'); // UInt53
});
