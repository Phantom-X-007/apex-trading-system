// W68 PR #769 fix round 3 (Gemini P1-1), revised in round 4: a pushed Sui checkpoint is a WAKE-UP only.
//   - the transport validates a pushed header (shape, future / stale) BEFORE it touches any state; a refused header
//     returns null and changes nothing, no pushed header ever seeds the reference gas price, and (round 4) there is no
//     sequence watermark: a bogus high header can never hold back a later honest one
//   - the tick snapshot and the pre-sign head never consume a pushed checkpoint (a 1-hour-stale HTTP RPC still fails
//     STALE_CHECKPOINT, and the keeper's own checkpoint watermark is never poisoned)
//   - round 4: the stream gate reads nothing back (no by-sequence verification, no watermark reset); a bogus 999,999
//     checkpoint only wakes a tick, which reads its own checkpoint; the honest stream keeps waking ticks
// Offline: injected GraphQL fetch + injected stream factory, no network.
import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

import { createSuiKeeper, createSuiCheckpointGate, loadSuiConfig } from '../../sui_keeper.mjs';
import { createPushTriggerSet } from '../../../keepers_evm/push_trigger.mjs';
import { MAINNET_CHAIN_IDENTIFIER, createSuiStreamingTransport } from '../../sui_rpc.mjs';

const OPERATOR = `0x${'1'.repeat(64)}`;
const TREASURY = `0x${'2'.repeat(64)}`;
const NOW = 1_800_000_000_000;
const iso = (ms) => new Date(ms).toISOString();

/** A GraphQL endpoint whose chain tip (seq, timestamp) the test moves; by-sequence reads exist only up to the tip. */
function chainFixture(clock, { tipSeq = 100, tipTsMs = NOW - 50 } = {}) {
  const st = { tipSeq, tipTsMs, bySeqReads: [] };
  const cp = (seq, tsMs) => ({ sequenceNumber: seq, timestamp: iso(tsMs), digest: `D${seq}`, epoch: { epochId: '600', referenceGasPrice: '750' } });
  st.fetch = async (_url, init) => {
    const body = JSON.parse(init.body);
    const q = String(body.query ?? '');
    let data = {};
    if (q.includes('chainIdentifier')) data = { chainIdentifier: MAINNET_CHAIN_IDENTIFIER };
    else if (q.includes('ApexCheckpointBySeq')) {
      const seq = Number(body.variables.seq);
      st.bySeqReads.push(seq);
      data = { checkpoint: seq <= st.tipSeq ? cp(seq, st.tipTsMs - (st.tipSeq - seq) * 250) : null };
    } else if (q.includes('ApexTickSnapshot') || q.includes('ApexCheckpointHeader')) {
      data = { checkpoint: cp(st.tipSeq, st.tipTsMs), address: { balance: { totalBalance: '5000000000', coinType: { repr: '0x2::sui::SUI' } } } };
    } else if (q.includes('ApexRefGasPrice')) data = { epoch: { epochId: '600', referenceGasPrice: '750' } };
    return { ok: true, json: async () => ({ data }) };
  };
  st.clock = clock;
  return st;
}

function setup(t, fixtureOpts = {}) {
  const stateDir = mkdtempSync(join(tmpdir(), 'w68-sui-r3-'));
  t.after(() => rmSync(stateDir, { recursive: true, force: true }));
  const clock = { t: NOW, now: () => clock.t };
  const fx = chainFixture(clock, fixtureOpts);
  let emit = null;
  const transport = createSuiStreamingTransport({
    urls: ['https://sui-gql.test/graphql'],
    grpcEndpoint: 'grpcs://private-sui-grpc.test:443',
    fetch: fx.fetch,
    now: clock.now,
    streamFactory: ({ onCheckpoint }) => {
      emit = onCheckpoint;
      return { close() {} };
    },
  });
  const config = loadSuiConfig({ SUI_MEV_OPERATOR: OPERATOR, SUI_MEV_TREASURY: TREASURY, SUI_MEV_STATE_DIR: stateDir });
  const keeper = createSuiKeeper({ config, rpc: transport, candidates: async () => [], now: clock.now });
  return { clock, fx, transport, config, keeper, emit: (h) => emit(h) };
}

test('transport: a pushed header 1 h in the future (seq 999,999, gas price 1) is refused and changes nothing; honest checkpoints still flow', async (t) => {
  const { transport } = setup(t);
  const seen = [];
  transport.onCheckpoint((h) => seen.push(h.sequenceNumber));
  await transport.startStream();
  assert.ok(transport.pushCheckpoint({ sequenceNumber: '100', timestampMs: String(NOW - 50), digest: 'D100' }));
  assert.equal(
    transport.pushCheckpoint({ sequenceNumber: '999999', timestampMs: String(NOW + 3_600_000), epoch: '600', referenceGasPrice: '1' }),
    null,
  );
  assert.equal(transport.pushCheckpoint({ sequenceNumber: '102', timestampMs: String(NOW - 60_000) }), null, 'stale header refused');
  assert.equal(transport.gasPriceCache.peek(), null, 'a pushed header never seeds the gas price');
  const tel = transport.getTelemetry();
  assert.equal(tel.latestPushedCheckpointSeq, '100');
  assert.equal(tel.pushedCheckpointsRejected.future, 1);
  assert.equal(tel.pushedCheckpointsRejected.stale, 1);
  // The honest next checkpoint is not a "regression" of the refused one.
  assert.ok(transport.pushCheckpoint({ sequenceNumber: '101', timestampMs: String(NOW - 10), epoch: '600', referenceGasPrice: '1' }));
  assert.equal(transport.gasPriceCache.peek(), null, 'not even an accepted pushed header seeds the gas price');
  // Round 4: an accepted bogus high header (fresh timestamp) holds nothing back: the honest lower one still wakes.
  assert.ok(transport.pushCheckpoint({ sequenceNumber: '28000000', timestampMs: String(NOW - 5) }));
  assert.ok(transport.pushCheckpoint({ sequenceNumber: '102', timestampMs: String(NOW - 5) }));
  assert.deepEqual(seen, ['100', '101', '28000000', '102']);
  await transport.stopStream();
});

test('keeper: a fresh pushed 999,999 never masks a 1-hour-stale HTTP RPC (STALE_CHECKPOINT) and never poisons the keeper watermark', async (t) => {
  const { clock, fx, transport, keeper } = setup(t, { tipSeq: 100, tipTsMs: NOW - 3_600_000 });
  assert.ok(transport.pushCheckpoint({ sequenceNumber: '999999', timestampMs: String(NOW - 10), epoch: '600', referenceGasPrice: '1' }));
  const tick1 = await keeper.tick();
  assert.equal(tick1.reason, 'STALE_CHECKPOINT', 'the tick judged its own (stale) RPC checkpoint, not the pushed one');
  assert.notEqual(transport.gasPriceCache.peek(), '1', 'gas price never seeded from the streamed header');
  // The stream goes quiet; the RPC recovers at an honest, lower sequence.
  clock.t += 10_000;
  fx.tipSeq = 101;
  fx.tipTsMs = clock.t - 50;
  const tick2 = await keeper.tick();
  assert.notEqual(tick2.reason, 'SCAN_FAILED_CLOSED', 'no "Regressed Sui checkpoint sequence" after the pushed 999,999');
  assert.equal(tick2.reason, 'NO_CANDIDATES');
  assert.ok(tick2.rttMetrics.checkpointRtts >= 1, 'the tick read its own checkpoint');
});

test('stream gate (round 4): no by-sequence read; a fresh bogus 999,999 only wakes a tick, and the honest stream keeps waking ticks', async (t) => {
  const { fx, transport, keeper, config, emit, clock } = setup(t, { tipSeq: 100, tipTsMs: NOW - 50 });
  const gate = createSuiCheckpointGate({ maxHeadAgeMs: config.maxAgeMs, now: clock.now });
  const set = createPushTriggerSet({ gates: [gate], pollMs: 1_000, now: clock.now, minWakeSpacingMs: 0 });
  const reports = [];
  await keeper.startStream({ onReport: (r) => reports.push(r.reason), gate, set });
  const settle = async (n) => {
    for (let i = 0; i < 100 && reports.length < n; i += 1) await new Promise((r) => setTimeout(r, 10));
    await new Promise((r) => setTimeout(r, 30));
  };
  emit({ sequenceNumber: '100', timestampMs: String(NOW - 50), digest: 'D100' });
  await settle(1);
  assert.deepEqual(fx.bySeqReads, [], 'nothing is read back by sequence');
  assert.equal(reports.length, 1);
  emit({ sequenceNumber: '100', timestampMs: String(NOW - 50), digest: 'D100' }); // exact repeat (fan-in / fast poll)
  await new Promise((r) => setTimeout(r, 40));
  assert.equal(reports.length, 1, 'an exact repeat (same sequence + digest) wakes nothing');
  assert.equal(emit({ sequenceNumber: '999998', timestampMs: String(NOW + 3_600_000) }), null, 'future header refused at ingestion');
  emit({ sequenceNumber: '999999', timestampMs: String(NOW - 5), digest: 'Dbogus', referenceGasPrice: '1' });
  await settle(2);
  assert.equal(reports.length, 2, 'the bogus checkpoint only woke a tick');
  assert.equal(reports[1], 'NO_CANDIDATES', 'which read and judged its own checkpoint (seq 100)');
  for (const seq of ['101', '102']) {
    fx.tipSeq = Number(seq);
    emit({ sequenceNumber: seq, timestampMs: String(NOW - 5), digest: `D${seq}` });
    await settle(reports.length + 1);
  }
  assert.equal(reports.length, 4, 'every honest checkpoint after the bogus one wakes a tick again');
  const s = gate.health();
  assert.equal(s.healthy, true);
  assert.equal(s.duplicates, 1);
  assert.equal('lastAdmittedSeq' in s, false);
  assert.equal(transport.gasPriceCache.peek({ epoch: '600' }) === '1', false);
  await keeper.stopStream();
});
