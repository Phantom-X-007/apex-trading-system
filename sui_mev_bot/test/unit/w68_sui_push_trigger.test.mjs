// W68 Sui push trigger: stream mode is the default when a stream endpoint is configured, checkpoint bursts coalesce
// latest-wins (one follow-up tick, never a backlog), a stale checkpoint still only wakes a tick (round 4: the tick reads
// its own checkpoint) but never proves the stream healthy, a silent stream falls back to the --poll-ms tick loop and
// keeper_status reports it. Offline: fake transport, no network.
import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

import { createSuiKeeper, loadSuiConfig, runCli, suiStreamDefault } from '../../sui_keeper.mjs';
import { createPushHeadGate } from '../../../keepers_evm/push_trigger.mjs';

const OPERATOR = `0x${'1'.repeat(64)}`;
const TREASURY = `0x${'2'.repeat(64)}`;
const NOW = 1_800_000_000_000;

test('suiStreamDefault: on with APEX_SUI_GRPC_URL, SUI_MEV_STREAM=0/1 override, anything else refused', () => {
  assert.equal(suiStreamDefault({}), false);
  assert.equal(suiStreamDefault({ APEX_SUI_GRPC_URL: 'https://sui-grpc.example.invalid' }), true);
  assert.equal(suiStreamDefault({ APEX_SUI_GRPC_URL: 'https://sui-grpc.example.invalid', SUI_MEV_STREAM: '0' }), false);
  assert.equal(suiStreamDefault({ SUI_MEV_STREAM: '1' }), true);
  assert.throws(() => suiStreamDefault({ SUI_MEV_STREAM: 'yes' }), /SUI_MEV_STREAM/);
});

test('startStream with a gate: a 4-checkpoint burst runs 2 ticks (first + one latest-wins follow-up); a stale checkpoint wakes but is not health', async () => {
  const stateDir = mkdtempSync(join(tmpdir(), 'w68-sui-'));
  try {
    const config = loadSuiConfig({ SUI_MEV_OPERATOR: OPERATOR, SUI_MEV_TREASURY: TREASURY, SUI_MEV_STATE_DIR: stateDir });
    const listeners = new Set();
    let headReads = 0;
    const rpc = {
      onCheckpoint: (l) => { listeners.add(l); return () => listeners.delete(l); },
      getLatestCheckpointHeader: async () => {
        headReads += 1;
        await new Promise((r) => setTimeout(r, 30));
        throw new Error('offline');
      },
    };
    const keeper = createSuiKeeper({ config, rpc, now: () => NOW });
    const gate = createPushHeadGate({ label: 'sui', unit: 'checkpoint', expectedIntervalMs: 250, maxHeadAgeMs: config.maxAgeMs, now: () => NOW });
    const reports = [];
    await keeper.startStream({ onReport: (r) => reports.push(r.reason), gate });
    const emit = (seq, ts = NOW) => { for (const l of listeners) l({ seq, timestampNum: ts }); };
    emit(1n); emit(2n); emit(3n); emit(4n);
    for (let i = 0; i < 50 && reports.length < 2; i += 1) await new Promise((r) => setTimeout(r, 10));
    await new Promise((r) => setTimeout(r, 80));
    assert.equal(reports.length, 2);
    assert.equal(gate.health().wakesCoalesced, 2);
    assert.equal(gate.health().lastSeq, '4');
    assert.equal(gate.healthy(), true);
    emit(4n); // an exact repeat (no digest here, so not deduplicated): one more wake, never a backlog
    for (let i = 0; i < 50 && reports.length < 3; i += 1) await new Promise((r) => setTimeout(r, 10));
    emit(5n, NOW - config.maxAgeMs - 1);
    for (let i = 0; i < 50 && reports.length < 4; i += 1) await new Promise((r) => setTimeout(r, 10));
    await new Promise((r) => setTimeout(r, 60));
    assert.equal(reports.length, 4, 'a stale checkpoint is still a wake (the tick reads and judges its own checkpoint)');
    assert.equal(gate.health().insaneTimestamps, 1, 'but it never proves the stream healthy');
    await keeper.stopStream();
    assert.equal(listeners.size, 0);
    assert.ok(headReads >= 2);
  } finally {
    rmSync(stateDir, { recursive: true, force: true });
  }
});

test('runCli: APEX_SUI_GRPC_URL makes stream mode the default; a silent stream falls back to --poll-ms ticks and reports unhealthy', async () => {
  let started = null;
  let ticks = 0;
  let healthFn = null;
  const keeper = {
    tick: async () => { ticks += 1; return { reason: 'NO_CANDIDATES' }; },
    startStream: async (opts) => { started = opts; },
    stopStream: async () => {},
    attachPushTrigger: (fn) => { healthFn = fn; },
  };
  const out = [];
  const keepAlive = setInterval(() => {}, 1_000); // stream-mode waits are unref'd (the transport keeps a real process alive)
  const run = runCli(['--poll-ms', '50'], {
    env: { SUI_MEV_LIVE_ARMED: '0', APEX_SUI_GRPC_URL: 'https://sui-grpc.example.invalid/YOUR_API_KEY' },
    keeper,
    config: { maxAgeMs: 5_000 },
    stdout: (l) => out.push(l),
    stderr: () => {},
  });
  for (let i = 0; i < 50 && ticks < 2; i += 1) await new Promise((r) => setTimeout(r, 20));
  assert.ok(started && started.gate && started.set, 'stream mode with a push gate + trigger set (min wake spacing), no --stream flag');
  assert.ok(ticks >= 2, 'no checkpoint ever arrived: the poll fallback ticks');
  const h = healthFn();
  assert.equal(h.healthy, false);
  assert.equal(h.mode, 'poll_fallback');
  assert.equal(h.streams[0].state, 'waiting');
  process.emit('SIGTERM');
  assert.equal(await run, 0);
  clearInterval(keepAlive);
});

test('runCli: SUI_MEV_STREAM=0 keeps the plain tick loop; a bad value exits 2 before any I/O', async () => {
  const out = [];
  const err = [];
  assert.equal(await runCli([], { env: { SUI_MEV_LIVE_ARMED: '0', SUI_MEV_STREAM: 'maybe' }, stdout: (l) => out.push(l), stderr: (l) => err.push(l) }), 2);
  assert.match(err.join(''), /SUI_MEV_STREAM/);
  let streamed = false;
  let ticks = 0;
  const keeper = { tick: async () => { ticks += 1; return { reason: 'NO_CANDIDATES' }; }, startStream: async () => { streamed = true; }, stopStream: async () => {} };
  const run = runCli(['--poll-ms', '50'], {
    env: { SUI_MEV_LIVE_ARMED: '0', SUI_MEV_STREAM: '0', APEX_SUI_GRPC_URL: 'https://sui-grpc.example.invalid' },
    keeper,
    config: { maxAgeMs: 5_000 },
    stdout: () => {},
    stderr: () => {},
  });
  for (let i = 0; i < 50 && ticks < 1; i += 1) await new Promise((r) => setTimeout(r, 20));
  process.emit('SIGTERM');
  assert.equal(await run, 0);
  assert.equal(streamed, false);
});
