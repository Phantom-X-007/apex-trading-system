// W69 round 5 (lane-b): the #813 round-4 cross-vendor review finding, kept as a permanent test of the Sui provider
// quorum. Each test fails on 1ca0e891 (#813 r4).
//   S1: when the quorum steps down, a provider whose head arrived after the grace window is a candidate for the lower
//       checkpoint (it is not dropped because it could not serve the higher one).
//   S2: a provider whose by-number read of the higher checkpoint failed with a request-specific error is still a
//       candidate for the lower checkpoint; only a provider marked down (no reply) is left out.
//   Control: when no 2 providers can confirm any checkpoint in range, the quorum still refuses, without waiting for a
//       stalled read to time out.
// Heads in every case: A at HEAD, B at HEAD - 1, C at HEAD - 2.
// Offline: globalThis.fetch is trapped; every endpoint is the Sui GraphQL simulator.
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
const addr = (b) => normalizeSuiAddress(`0x${b.repeat(32)}`);
const POOL = addr('a3');
const T = `${addr('d2')}::amm::Pool`;
const HEAD = 250_000_000n;
const STALL_TIMEOUT_MS = 250; // a tick must finish well before a stalled read times out, even on a busy box
const HEAD_OPS = new Set(['ApexCheckpointHeader', 'ApexTickSnapshot']);
const BY_SEQ = 'ApexCheckpointBySeq';

const mkWorld = () => createSuiWorld({ headSeq: HEAD, headTimestampMs: BigInt(NOW_MS - 250), objects: new Map([
  [POOL, suiRow(POOL, { isv: 13, version: '55', type: T, json: { reserve: '5', inner: { fee: '30' } } })],
]) });
const code = (c) => (err) => { assert.equal(err.code, c, err.message); return true; };

/**
 * `network` with a per-request plan: `plan(url, op, variables)` -> 'hang' (never answers; the transport's timeout aborts
 * it), a delay in ms, or 0. Every request is logged as [url, op, seq].
 */
function planned(network, plan) {
  const log = [];
  const fetchImpl = async (url, init) => {
    const body = JSON.parse(init.body);
    const op = /^\s*query\s+(\w+)/.exec(body.query)?.[1];
    const vars = body.variables ?? {};
    log.push([String(url), op, vars.seq]);
    const d = plan(String(url), op, vars);
    if (d === 'hang') await wait(60_000, undefined, { signal: init.signal });
    else if (d > 0) await wait(d, undefined, { signal: init.signal });
    return network(url, init);
  };
  fetchImpl.log = log;
  return fetchImpl;
}
const timed = async (fn) => { const start = performance.now(); const value = await fn(); return { value, ms: performance.now() - start }; };
const seqIs = (vars, s) => vars.seq !== undefined && BigInt(vars.seq) === s;
/** An honest node at HEAD whose by-number read of `refuse(seq)` answers a GraphQL error (a reply, not a timeout). */
const refusingBySeq = (w, refuse) => createSuiNode({ view: w.canon, name: 'by-seq-refuser', hooks: {
  request: (op, vars) => (op === BY_SEQ && refuse(BigInt(vars.seq)) ? { errors: [{ message: `Checkpoint ${vars.seq} not available` }] } : undefined),
} });

test('S1: a provider whose head missed the grace window is a candidate when the quorum steps down', async (t) => {
  // A's by-number reads never answer. B's HEAD - 1 header alone cannot confirm HEAD - 1. C (HEAD - 2) answers its head
  // after the grace window but long before A's timeout: B + C confirm HEAD - 2. C +40 ms is in before A's read is
  // declared stalled; C +100 ms only after that, so the step-down has to wait for C's head.
  for (const cDelay of [40, 100]) {
    const w = mkWorld();
    const nodes = new Map([[A, suiPersona.honest(w)], [B, suiPersona.stale(w, { behind: 1n })], [C, suiPersona.stale(w, { behind: 2n })]]);
    const fetchImpl = planned(suiFetch(nodes), (url, op) => {
      if (url === A && op === BY_SEQ) return 'hang';
      if (url === C && HEAD_OPS.has(op)) return cDelay;
      return 0;
    });
    const transport = createSuiStreamingTransport({ urls: [A, B, C], timeoutMs: STALL_TIMEOUT_MS, allowLoopbackHttp: false, fetch: fetchImpl, now: () => NOW_MS });
    const { value: snap, ms } = await timed(() => transport.fetchTickSnapshot({}));
    assert.equal(snap.checkpoint.sequenceNumber, String(HEAD - 2n), `C +${cDelay} ms`);
    assert.equal(snap.checkpoint.digest, w.canon.checkpoint(HEAD - 2n).digest);
    assert.equal(snap.quorum.providers >= 2, true);
    assert.ok(ms < STALL_TIMEOUT_MS, `C +${cDelay} ms: took ${ms.toFixed(1)} ms (timeout ${STALL_TIMEOUT_MS} ms)`);
    const rows = await transport.multiGetObjects([POOL]);
    assert.equal(rows.snapshotCheckpoint, String(HEAD - 2n)); // object pages are pinned to the stepped-down checkpoint
    t.diagnostic(`S1 (C head +${cDelay} ms, A by-number stalls): ${ms.toFixed(1)} ms -> HEAD - 2`);
    await wait(STALL_TIMEOUT_MS + 20); // A's abandoned reads time out: A is marked down
    const next = await timed(() => transport.fetchTickSnapshot({}));
    assert.equal(next.value.checkpoint.sequenceNumber, String(HEAD - 2n));
    assert.equal(transport.getTelemetry().endpointsDown, 1);
    await wait(STALL_TIMEOUT_MS + 20); // the background re-probe of A times out too
  }
});

test('S2: a provider that failed only the higher by-number read is a candidate for the lower checkpoint', async (t) => {
  const w = mkWorld();
  // All three heads arrive inside the grace window. A refuses HEAD - 1 by number (a request-specific error) but serves
  // HEAD - 2; B's by-number read of HEAD - 2 never answers. A + C confirm HEAD - 2.
  const nodes = new Map([
    [A, refusingBySeq(w, (s) => s === HEAD - 1n)], [B, suiPersona.stale(w, { behind: 1n })], [C, suiPersona.stale(w, { behind: 2n })],
  ]);
  const fetchImpl = planned(suiFetch(nodes), (url, op, vars) => (url === B && op === BY_SEQ && seqIs(vars, HEAD - 2n) ? 'hang' : 0));
  const transport = createSuiStreamingTransport({ urls: [A, B, C], timeoutMs: STALL_TIMEOUT_MS, allowLoopbackHttp: false, fetch: fetchImpl, now: () => NOW_MS });
  const { value: snap, ms } = await timed(() => transport.fetchTickSnapshot({}));
  assert.equal(snap.checkpoint.sequenceNumber, String(HEAD - 2n));
  assert.equal(snap.checkpoint.digest, w.canon.checkpoint(HEAD - 2n).digest);
  assert.ok(ms < STALL_TIMEOUT_MS, `took ${ms.toFixed(1)} ms (timeout ${STALL_TIMEOUT_MS} ms)`);
  // A was asked for HEAD - 1 (refused) and then for HEAD - 2 (served)
  const aBySeq = fetchImpl.log.filter(([url, op]) => url === A && op === BY_SEQ).map(([, , seq]) => BigInt(seq));
  assert.deepEqual(aBySeq, [HEAD - 1n, HEAD - 2n]);
  assert.equal(transport.getTelemetry().endpointsDown, 0); // an error reply is an answer: A is not marked down
  t.diagnostic(`S2 (A refuses HEAD - 1 by number, B stalls on HEAD - 2): ${ms.toFixed(1)} ms -> HEAD - 2`);
  await wait(STALL_TIMEOUT_MS + 20);
});

test('control: no 2 providers can confirm any checkpoint in range -> CHECKPOINT_QUORUM_UNCONFIRMED, without waiting out a stall', async (t) => {
  const w = mkWorld();
  // A refuses every by-number read, B never answers one: only C's own HEAD - 2 header exists.
  const nodes = new Map([[A, refusingBySeq(w, () => true)], [B, suiPersona.stale(w, { behind: 1n })], [C, suiPersona.stale(w, { behind: 2n })]]);
  const fetchImpl = planned(suiFetch(nodes), (url, op) => (url === B && op === BY_SEQ ? 'hang' : 0));
  const transport = createSuiStreamingTransport({ urls: [A, B, C], timeoutMs: STALL_TIMEOUT_MS, allowLoopbackHttp: false, fetch: fetchImpl, now: () => NOW_MS });
  const start = performance.now();
  await assert.rejects(transport.fetchTickSnapshot({}), code('CHECKPOINT_QUORUM_UNCONFIRMED'));
  const ms = performance.now() - start;
  assert.ok(ms < STALL_TIMEOUT_MS, `refused after ${ms.toFixed(1)} ms (timeout ${STALL_TIMEOUT_MS} ms)`);
  // nothing below HEAD - 2 is tried: no provider reported a lower head
  assert.deepEqual(fetchImpl.log.filter(([, op, seq]) => op === BY_SEQ && BigInt(seq) < HEAD - 2n), []);
  t.diagnostic(`control refusal: ${ms.toFixed(1)} ms`);
  await wait(STALL_TIMEOUT_MS + 20);
});
