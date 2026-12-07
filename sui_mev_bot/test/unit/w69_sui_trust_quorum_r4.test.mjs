// W69 round 4 (lane-b): the #813 round-3 cross-vendor review findings, kept as permanent tests of the Sui provider
// quorum. Each one fails on 25d0aa07 (#813 r3).
//   P1a: a healthy checkpoint quorum is never thrown away because the first two head replies included a provider that
//        then stalls on the by-number read. P1a': a re-probed provider rejoins only after it serves a full read.
//   P1b: the confirmed checkpoint does not depend on the order the head replies arrive in (highest checkpoint >= 2
//        providers reached).
//   P1c: a witness that stalls on the by-number read is replaced by another provider (a late head responder), or the
//        quorum steps down to the next checkpoint >= 2 healthy providers can confirm.
//   P2:  failover never sends the foreground read to a preferred endpoint that already left the active set.
// Offline: globalThis.fetch is trapped; every endpoint is the Sui GraphQL simulator or a JSON-RPC stub in this file.
import assert from 'node:assert/strict';
import { performance } from 'node:perf_hooks';
import test from 'node:test';
import { setTimeout as wait } from 'node:timers/promises';

import { normalizeSuiAddress } from '../../sui_bcs_ptb.mjs';
import { createSuiStreamingTransport } from '../../sui_rpc.mjs';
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
const TIMEOUT_MS = 100;
const STALL_TIMEOUT_MS = 250; // P1a / P1c: a tick must finish well before the stalled read times out, even on a busy box
const HEAD_OPS = new Set(['ApexCheckpointHeader', 'ApexTickSnapshot']);

const mkWorld = () => createSuiWorld({ headSeq: HEAD, headTimestampMs: BigInt(NOW_MS - 250), objects: new Map([
  [POOL, suiRow(POOL, { isv: 13, version: '55', type: T, json: { reserve: '5', inner: { fee: '30' } } })],
]) });
const code = (c) => (err) => { assert.equal(err.code, c, err.message); return true; };
const opOf = (init) => /^\s*query\s+(\w+)/.exec(JSON.parse(init.body).query)?.[1] ?? JSON.parse(init.body).method;
const pct = (xs, p) => { const s = [...xs].sort((x, y) => x - y); return s[Math.min(s.length - 1, Math.floor((p / 100) * s.length))]; };

/**
 * `network` with a per-request plan: `plan(url, op)` -> 'hang' (never answers; the transport's timeout aborts it), a delay
 * in ms, or 0. Every request is logged as [host letter, op].
 */
function planned(network, plan) {
  const log = [];
  const fetchImpl = async (url, init) => {
    const op = opOf(init);
    log.push([String(url), op]);
    const d = plan(String(url), op);
    if (d === 'hang') await wait(60_000, undefined, { signal: init.signal });
    else if (d > 0) await wait(d, undefined, { signal: init.signal });
    return network(url, init);
  };
  fetchImpl.log = log;
  return fetchImpl;
}
const timed = async (fn) => { const start = performance.now(); const value = await fn(); return { value, ms: performance.now() - start }; };

test('P1a: B + C agreeing is a quorum even when A (first to answer) stalls on the by-number read', async (t) => {
  const w = mkWorld();
  // A is at HEAD and answers first; B and C are at HEAD - 1 (C 10 ms later). A's by-number reads never answer.
  const nodes = new Map([[A, suiPersona.honest(w)], [B, suiPersona.stale(w, { behind: 1n })], [C, suiPersona.stale(w, { behind: 1n })]]);
  let clock = NOW_MS;
  const fetchImpl = planned(suiFetch(nodes), (url, op) => {
    if (url === A && op === 'ApexCheckpointBySeq') return 'hang';
    if (url === C && HEAD_OPS.has(op)) return 10;
    return 0;
  });
  const transport = createSuiStreamingTransport({ urls: [A, B, C], timeoutMs: STALL_TIMEOUT_MS, allowLoopbackHttp: false, fetch: fetchImpl, now: () => clock });
  const times = [];
  for (let i = 0; i < 10; i += 1) {
    const { value: snap, ms } = await timed(() => transport.fetchTickSnapshot({}));
    times.push(ms);
    assert.equal(snap.checkpoint.sequenceNumber, String(HEAD - 1n), `attempt ${i}`);
    assert.equal(snap.checkpoint.digest, w.canon.checkpoint(HEAD - 1n).digest);
    assert.equal(snap.quorum.providers >= 2, true);
    assert.ok(ms < STALL_TIMEOUT_MS, `attempt ${i} took ${ms.toFixed(1)} ms (timeout ${STALL_TIMEOUT_MS} ms)`);
    await wait(STALL_TIMEOUT_MS + 20); // A's abandoned by-number read (or re-probe) times out in the background
    clock += 50;
  }
  // B and C confirm HEAD - 1 from their own heads: A is never asked to read it by number (no request left to stall on)
  assert.deepEqual(fetchImpl.log.filter(([url, op]) => url === A && op === 'ApexCheckpointBySeq'), []);
  t.diagnostic(`P1a (A stalls on by-number, C +10 ms): p50 ${pct(times, 50).toFixed(1)} ms, p99 ${pct(times, 99).toFixed(1)} ms, max ${Math.max(...times).toFixed(1)} ms`);
});

test('P1a\': a re-probe that answers the head but stalls on the by-number read does not readmit; a full read does', async () => {
  const w = mkWorld();
  const nodes = new Map([[A, suiPersona.honest(w)], [B, suiPersona.honest(w)], [C, suiPersona.honest(w)]]);
  let clock = NOW_MS;
  let aHeadDown = true;
  let aBySeqDown = true;
  const fetchImpl = planned(suiFetch(nodes), (url, op) => {
    if (url !== A) return 0;
    if (op === 'ApexCheckpointBySeq') return aBySeqDown ? 'hang' : 0;
    return aHeadDown && HEAD_OPS.has(op) ? 'hang' : 0;
  });
  const transport = createSuiStreamingTransport({ urls: [A, B, C], timeoutMs: TIMEOUT_MS, allowLoopbackHttp: false, fetch: fetchImpl, now: () => clock });
  await transport.fetchTickSnapshot({});
  await wait(TIMEOUT_MS + 20); // A's head read times out: A leaves the active set
  assert.equal(transport.getTelemetry().endpointsDown, 1);
  aHeadDown = false; // A answers heads again, but still never its by-number reads
  for (let i = 0; i < 4; i += 1) {
    await transport.fetchTickSnapshot({});
    await wait(TIMEOUT_MS + 20);
    clock += 60_000; // past any backoff: A is re-probed every round
  }
  assert.deepEqual([transport.getTelemetry().endpointsDown, transport.getTelemetry().endpointRecoveries], [1, 0]);
  const probes = fetchImpl.log.filter(([url, op]) => url === A && op === 'ApexCheckpointBySeq').length;
  assert.ok(probes >= 3, `A's re-probes asked ${probes} by-number reads`);
  aBySeqDown = false; // A serves full reads again: the next re-probe readmits it
  await transport.fetchTickSnapshot({});
  await wait(20);
  assert.deepEqual([transport.getTelemetry().endpointsDown, transport.getTelemetry().endpointRecoveries], [0, 1]);
});

test('P1b: the confirmed checkpoint is the highest one >= 2 providers reached, whatever order the heads arrive in', async (t) => {
  const w = mkWorld();
  const times = [];
  // heads HEAD - 1 / HEAD / HEAD; every permutation of arrival order (0, 2, 4 ms)
  for (const delays of [[0, 2, 4], [0, 4, 2], [2, 0, 4], [2, 4, 0], [4, 0, 2], [4, 2, 0]]) {
    const nodes = new Map([[A, suiPersona.stale(w, { behind: 1n })], [B, suiPersona.honest(w)], [C, suiPersona.honest(w)]]);
    const delayOf = new Map([[A, delays[0]], [B, delays[1]], [C, delays[2]]]);
    const transport = createSuiStreamingTransport({
      urls: [A, B, C], timeoutMs: 4_000, allowLoopbackHttp: false, now: () => NOW_MS,
      fetch: planned(suiFetch(nodes), (url, op) => (HEAD_OPS.has(op) ? delayOf.get(url) : 0)),
    });
    for (let i = 0; i < 3; i += 1) {
      const { value: snap, ms } = await timed(() => transport.fetchTickSnapshot({}));
      times.push(ms);
      assert.equal(snap.checkpoint.sequenceNumber, String(HEAD), `arrival delays ${delays}`);
      assert.equal(snap.quorum.providers, 2);
      const rows = await transport.multiGetObjects([POOL]);
      assert.equal(rows.snapshotCheckpoint, String(HEAD));
    }
  }
  t.diagnostic(`P1b (heads 100/101/101, 0-4 ms spread): p50 ${pct(times, 50).toFixed(1)} ms, p99 ${pct(times, 99).toFixed(1)} ms`);
});

test('P1c: a witness that stalls on the by-number read is replaced by a late provider, else the quorum steps down', async (t) => {
  const w = mkWorld();
  // A at HEAD, B at HEAD - 1: target HEAD - 1 needs A's by-number read, which never answers. C (at HEAD) answers its head
  // too late for the head wave, but serves the by-number read at once: it replaces A.
  {
    const nodes = new Map([[A, suiPersona.honest(w)], [B, suiPersona.stale(w, { behind: 1n })], [C, suiPersona.honest(w)]]);
    const transport = createSuiStreamingTransport({
      urls: [A, B, C], timeoutMs: STALL_TIMEOUT_MS, allowLoopbackHttp: false, now: () => NOW_MS,
      fetch: planned(suiFetch(nodes), (url, op) => {
        if (url === A && op === 'ApexCheckpointBySeq') return 'hang';
        if (url === C && HEAD_OPS.has(op)) return 70;
        return 0;
      }),
    });
    const { value: snap, ms } = await timed(() => transport.fetchTickSnapshot({}));
    assert.equal(snap.checkpoint.sequenceNumber, String(HEAD - 1n));
    assert.equal(snap.checkpoint.digest, w.canon.checkpoint(HEAD - 1n).digest);
    assert.ok(ms < STALL_TIMEOUT_MS, `took ${ms.toFixed(1)} ms`);
    t.diagnostic(`P1c late-provider fallback: ${ms.toFixed(1)} ms`);
  }
  // heads HEAD / HEAD - 1 / HEAD - 2 and A never serves by-number: HEAD - 1 cannot be confirmed by 2 providers, so the
  // quorum steps down to HEAD - 2 (C at its head, B by number), never refuses a quorum that exists.
  {
    const nodes = new Map([[A, suiPersona.honest(w)], [B, suiPersona.stale(w, { behind: 1n })], [C, suiPersona.stale(w, { behind: 2n })]]);
    const transport = createSuiStreamingTransport({
      urls: [A, B, C], timeoutMs: TIMEOUT_MS, allowLoopbackHttp: false, now: () => NOW_MS,
      fetch: planned(suiFetch(nodes), (url, op) => (url === A && op === 'ApexCheckpointBySeq' ? 'hang' : 0)),
    });
    const { value: snap, ms } = await timed(() => transport.fetchTickSnapshot({}));
    assert.equal(snap.checkpoint.sequenceNumber, String(HEAD - 2n));
    assert.equal(snap.checkpoint.digest, w.canon.checkpoint(HEAD - 2n).digest);
    // r5: the step-down no longer waits out A's stalled read; it times out in the background and marks A down
    await wait(TIMEOUT_MS + 20);
    const next = await timed(() => transport.fetchTickSnapshot({})); // A is down now: B + C answer at once
    assert.equal(next.value.checkpoint.sequenceNumber, String(HEAD - 2n));
    assert.ok(next.ms < TIMEOUT_MS / 2, `next tick took ${next.ms.toFixed(1)} ms`);
    t.diagnostic(`P1c step-down: first ${ms.toFixed(1)} ms (steps down at the stall bound), next ${next.ms.toFixed(1)} ms`);
  }
  // control: a provider whose by-number read disagrees is still a mismatch, never skipped
  {
    const liar = createSuiNode({ view: w.canon, name: 'digest-liar', hooks: {
      head: (v) => v.checkpoint(v.head - 1n), claim: (json) => ({ ...json, digest: w.canon.checkpoint(HEAD - 5n).digest }),
    } });
    const nodes = new Map([[A, liar], [B, suiPersona.stale(w, { behind: 1n })], [C, suiPersona.stale(w, { behind: 1n })]]);
    const transport = createSuiStreamingTransport({ urls: [A, B, C], allowLoopbackHttp: false, now: () => NOW_MS, fetch: suiFetch(nodes) });
    await assert.rejects(transport.fetchTickSnapshot({}), code('CHECKPOINT_QUORUM_MISMATCH'));
  }
});

// A JSON-RPC fullnode that serves only documented methods.
function legacyFetch(w, gql) {
  return async (url, init) => {
    if (!String(url).startsWith(R)) return gql(url, init);
    const req = JSON.parse(init.body);
    const head = w.canon.headCheckpoint();
    const result = (value) => ({ ok: true, status: 200, headers: new Headers({ 'Content-Type': 'application/json' }), json: async () => ({ jsonrpc: '2.0', id: req.id, result: value }) });
    switch (req.method) {
      case 'sui_getChainIdentifier': return result(w.chainId);
      case 'sui_getLatestCheckpointSequenceNumber': return result(String(head.seq));
      case 'sui_getCheckpoint': {
        const cp = w.canon.checkpoint(BigInt(req.params[0]));
        return result({ sequenceNumber: String(cp.seq), digest: cp.digest, timestampMs: String(cp.timestampMs), epoch: String(cp.epoch) });
      }
      case 'suix_getLatestSuiSystemState': return result({ epoch: String(head.epoch), referenceGasPrice: '750' });
      default: return { ok: true, status: 200, headers: new Headers({ 'Content-Type': 'application/json' }), json: async () => ({ jsonrpc: '2.0', id: req.id, error: { code: -32601, message: 'Method not found' } }) };
    }
  };
}

test('P2: failover never asks a preferred endpoint that already left the active set', async (t) => {
  const w = mkWorld();
  let aDown = false;
  const fetchImpl = planned(legacyFetch(w, suiFetch(new Map([[A, suiPersona.honest(w)]]))), (url) => (aDown && url === A ? 'hang' : 0));
  // default (disarmed) GraphQL + JSON-RPC transport: GraphQL becomes preferred
  const transport = createSuiStreamingTransport({ urls: [A, R], timeoutMs: TIMEOUT_MS, allowLoopbackHttp: false, now: () => NOW_MS, fetch: fetchImpl });
  await transport.fetchTickSnapshot({});
  assert.equal(transport.getTelemetry().preferredTransport, 'graphql');
  aDown = true;
  // A's gas read times out: telemetry marks A down
  await assert.rejects(transport.sui_getReferenceGasPrice());
  assert.equal(transport.getTelemetry().endpointsDown, 1);
  fetchImpl.log.length = 0;
  const { value: snap, ms } = await timed(() => transport.fetchTickSnapshot({}));
  assert.equal(snap.checkpoint.sequenceNumber, String(HEAD));
  const aHeads = fetchImpl.log.filter(([url, op]) => url === A && HEAD_OPS.has(op));
  assert.equal(aHeads.length, 1, `A was sent ${aHeads.length} head requests (only the background re-probe may ask it)`);
  assert.ok(ms < TIMEOUT_MS / 2, `the JSON-RPC fallback answered after ${ms.toFixed(1)} ms (timeout ${TIMEOUT_MS} ms)`);
  t.diagnostic(`P2 fallback with the preferred endpoint down: ${ms.toFixed(1)} ms`);
  await wait(TIMEOUT_MS + 20);
});
