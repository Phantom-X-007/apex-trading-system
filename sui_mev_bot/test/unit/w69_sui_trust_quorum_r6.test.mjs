// W69 round 6 (lane-b): the #813 round-5 cross-vendor review finding, kept as a permanent test of the Sui provider
// quorum. R6a and R6b fail on 68090c24 (#813 r5).
//   R6a: heads HEAD / HEAD - 1 / HEAD - 1. A stalls reading HEAD - 1 by number. C's matching head arrives after the grace
//        window, and C's by-number read answers a request-specific error. B + C confirm HEAD - 1 from their heads.
//   R6b: the same failure during a step-down, with 4 providers (heads HEAD / HEAD - 1 / HEAD - 2 / HEAD - 2, D late).
//   Guards: a late head never moves the first in-grace target, a late head that lies about the digest refuses, and a
//        provider is counted once even when its head and its by-number read both answer.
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
const D = 'https://sui-gql-d.example.invalid/graphql';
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

/** `network` with a per-request plan: 'hang' (never answers; the transport's timeout aborts it), a delay in ms, or 0. */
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
/** An honest node `behind` checkpoints back whose every by-number read answers a GraphQL error (a reply, not a timeout). */
const staleRefusingBySeq = (w, behind, hooks = {}) => createSuiNode({ view: w.canon, name: 'stale-by-seq-refuser', hooks: {
  head: (v) => v.checkpoint(v.head - behind),
  request: (op, vars) => (op === BY_SEQ ? { errors: [{ message: `Checkpoint ${vars.seq} not available` }] } : undefined),
  ...hooks,
} });
const mk = (urls, fetchImpl) => createSuiStreamingTransport({ urls, timeoutMs: STALL_TIMEOUT_MS, allowLoopbackHttp: false, fetch: fetchImpl, now: () => NOW_MS });

test('R6a: a late head that matches the target is a witness before the fallback read (3 providers)', async (t) => {
  // Heads HEAD / HEAD - 1 / HEAD - 1. A's by-number reads never answer. C's head arrives 40 ms after the head requests
  // (after the grace window) and C's by-number reads answer an error. C +0 ms is the control that always confirmed.
  for (const cDelay of [0, 40, 100]) {
    const w = mkWorld();
    const nodes = new Map([[A, suiPersona.honest(w)], [B, suiPersona.stale(w, { behind: 1n })], [C, staleRefusingBySeq(w, 1n)]]);
    const fetchImpl = planned(suiFetch(nodes), (url, op) => {
      if (url === A && op === BY_SEQ) return 'hang';
      if (url === C && HEAD_OPS.has(op)) return cDelay;
      return 0;
    });
    const transport = mk([A, B, C], fetchImpl);
    const { value: snap, ms } = await timed(() => transport.fetchTickSnapshot({}));
    assert.equal(snap.checkpoint.sequenceNumber, String(HEAD - 1n), `C +${cDelay} ms`);
    assert.equal(snap.checkpoint.digest, w.canon.checkpoint(HEAD - 1n).digest);
    assert.equal(snap.quorum.providers, 2); // B + C, each once
    assert.ok(ms < STALL_TIMEOUT_MS, `C +${cDelay} ms: took ${ms.toFixed(1)} ms (timeout ${STALL_TIMEOUT_MS} ms)`);
    const rows = await transport.multiGetObjects([POOL]);
    assert.equal(rows.snapshotCheckpoint, String(HEAD - 1n));
    // nothing below HEAD - 1 is ever asked: the first target holds
    assert.deepEqual(fetchImpl.log.filter(([, op, seq]) => op === BY_SEQ && BigInt(seq) < HEAD - 1n), []);
    t.diagnostic(`R6a (C head +${cDelay} ms, A by-number stalls, C by-number errors): ${ms.toFixed(1)} ms -> HEAD - 1`);
    await wait(STALL_TIMEOUT_MS + 20);
  }
});

test('R6b: the same late witness counts during a step-down (4 providers)', async (t) => {
  // Heads HEAD / HEAD - 1 / HEAD - 2 / HEAD - 2. A's by-number reads never answer; B and D answer every by-number read
  // with an error; D's head arrives 40 ms late. HEAD - 1 cannot be confirmed (only B's own header), so the quorum steps
  // down to HEAD - 2, where C + D confirm from their heads.
  for (const dDelay of [40, 100]) {
    const w = mkWorld();
    const nodes = new Map([
      [A, suiPersona.honest(w)], [B, staleRefusingBySeq(w, 1n)], [C, suiPersona.stale(w, { behind: 2n })], [D, staleRefusingBySeq(w, 2n)],
    ]);
    const fetchImpl = planned(suiFetch(nodes), (url, op) => {
      if (url === A && op === BY_SEQ) return 'hang';
      if (url === D && HEAD_OPS.has(op)) return dDelay;
      return 0;
    });
    const transport = mk([A, B, C, D], fetchImpl);
    const { value: snap, ms } = await timed(() => transport.fetchTickSnapshot({}));
    assert.equal(snap.checkpoint.sequenceNumber, String(HEAD - 2n), `D +${dDelay} ms`);
    assert.equal(snap.checkpoint.digest, w.canon.checkpoint(HEAD - 2n).digest);
    assert.equal(snap.quorum.providers, 2);
    assert.ok(ms < STALL_TIMEOUT_MS, `D +${dDelay} ms: took ${ms.toFixed(1)} ms (timeout ${STALL_TIMEOUT_MS} ms)`);
    assert.equal((await transport.multiGetObjects([POOL])).snapshotCheckpoint, String(HEAD - 2n));
    t.diagnostic(`R6b (D head +${dDelay} ms, step-down HEAD - 1 -> HEAD - 2): ${ms.toFixed(1)} ms -> HEAD - 2`);
    await wait(STALL_TIMEOUT_MS + 20);
  }
});

test('guard: a late head never moves the first in-grace target', async () => {
  // A (HEAD) and B (HEAD - 1) answer in the grace window: the target is HEAD - 1. C's late head claims HEAD, which would
  // pair with A at HEAD; it may only add a witness for HEAD - 1, which it cannot be, so the tick refuses.
  const w = mkWorld();
  const nodes = new Map([[A, suiPersona.honest(w)], [B, suiPersona.stale(w, { behind: 1n })], [C, staleRefusingBySeq(w, 0n)]]);
  const fetchImpl = planned(suiFetch(nodes), (url, op) => {
    if (url === A && op === BY_SEQ) return 'hang';
    if (url === C && HEAD_OPS.has(op)) return 40;
    return 0;
  });
  const transport = mk([A, B, C], fetchImpl);
  await assert.rejects(transport.fetchTickSnapshot({}), code('CHECKPOINT_QUORUM_UNCONFIRMED'));
  await wait(STALL_TIMEOUT_MS + 20);
});

test('guard: a late head at the target with a different digest refuses CHECKPOINT_QUORUM_MISMATCH', async () => {
  const w = mkWorld();
  const liar = staleRefusingBySeq(w, 1n, { claim: (json) => ({ ...json, digest: w.canon.checkpoint(HEAD - 5n).digest }) });
  const nodes = new Map([[A, suiPersona.honest(w)], [B, suiPersona.stale(w, { behind: 1n })], [C, liar]]);
  const fetchImpl = planned(suiFetch(nodes), (url, op) => {
    if (url === A && op === BY_SEQ) return 'hang';
    if (url === C && HEAD_OPS.has(op)) return 40;
    return 0;
  });
  const transport = mk([A, B, C], fetchImpl);
  await assert.rejects(transport.fetchTickSnapshot({}), code('CHECKPOINT_QUORUM_MISMATCH'));
  await wait(STALL_TIMEOUT_MS + 20);
});

test('guard: a provider is counted once when its late head and its by-number read both answer', async () => {
  // B is the only in-grace witness at HEAD - 1. C is late (head +40 ms) but serves by number: whichever of C's replies
  // lands first, C is one provider. A stalls, so B + C are the only possible pair: exactly 2 providers, never 3.
  const w = mkWorld();
  const nodes = new Map([[A, suiPersona.honest(w)], [B, suiPersona.stale(w, { behind: 1n })], [C, suiPersona.stale(w, { behind: 1n })]]);
  const fetchImpl = planned(suiFetch(nodes), (url, op) => {
    if (url === A && op === BY_SEQ) return 'hang';
    if (url === C && HEAD_OPS.has(op)) return 40;
    if (url === C && op === BY_SEQ) return 5;
    return 0;
  });
  const transport = mk([A, B, C], fetchImpl);
  const snap = await transport.fetchTickSnapshot({});
  assert.equal(snap.checkpoint.sequenceNumber, String(HEAD - 1n));
  assert.equal(snap.quorum.providers, 2);
  await wait(STALL_TIMEOUT_MS + 20);
});
