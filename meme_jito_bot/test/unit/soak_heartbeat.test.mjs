// Wave 61 B10 (G1 + G2, Lane B): meme_jito_bot's poll loop refreshes a heartbeat (apex.loop_heartbeat.v2) + apex.soak_metrics.v1 block in
// keeper_status.json at a fixed cadence, stamped from the main loop itself. Offline: temp dir, disarmed, no network.
import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import { existsSync, mkdtempSync, readFileSync, readdirSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';

import { MEME_HEARTBEAT_MS, main } from '../../meme_jito_runner.mjs';

const temp = (t) => {
  const dir = mkdtempSync(join(tmpdir(), 'apex-meme-hb-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  return dir;
};
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const readStatus = (dir) => JSON.parse(readFileSync(join(dir, 'keeper_status.json'), 'utf8'));

async function waitFor(fn, what, timeout = 10_000) {
  const end = Date.now() + timeout;
  for (;;) {
    try {
      const v = fn();
      if (v) return v;
    } catch { /* file mid-rename or not yet written */ }
    if (Date.now() > end) throw new Error('timed out waiting for ' + what);
    await sleep(5);
  }
}

test('the shipped cadence is 15 s', () => {
  assert.equal(MEME_HEARTBEAT_MS, 15_000);
});

test('a quiet market still rewrites keeper_status.json from the loop: iterations advance, stamp = last loop', async (t) => {
  const dir = temp(t);
  const signals = new EventEmitter();
  let clock = 1_800_000_000_000;
  const nowFn = () => (clock += 1_000); // every read moves 1 s: the 15 s cadence elapses every few loops
  const run = main(['--state-dir', dir, '--poll-ms', '1'], {
    env: {}, log: () => {}, signals, deps: { nowFn },
  });
  try {
    const first = await waitFor(() => existsSync(join(dir, 'keeper_status.json')) && readStatus(dir).loop, 'first heartbeat');
    const later = await waitFor(() => {
      const s = readStatus(dir);
      return s.loop.iterations > first.iterations + 2 ? s.loop : null;
    }, 'a later heartbeat');
    const s = readStatus(dir);
    assert.equal(s.liveArmed, false);
    assert.equal(s.mode, 'shadow');
    assert.equal(s.heartbeat_ms, s.loop.lastLoopMs, 'freshness readers see the loop, not the writer');
    assert.equal(s.loop.schema, 'apex.loop_heartbeat.v2');
    assert.equal('alive' in s.loop, false, 'liveness is judged by the reader as now - heartbeat_ms, never persisted');
    assert.ok(later.lastLoopMs > first.lastLoopMs);
    assert.ok(later.writtenMs - first.writtenMs >= MEME_HEARTBEAT_MS);
    assert.equal(s.soakMetrics.schema, 'apex.soak_metrics.v1');
    assert.ok(s.soakMetrics.cyclesTotal >= s.loop.iterations - 1);
    assert.equal(s.soakMetrics.opportunitiesSeenTotal, 0);
    assert.equal(s.soakMetrics.simulatedNetProfitUsdMicroTotal, '0');
    assert.equal(s.heartbeatWriter.failuresTotal, 0);
    assert.equal(readdirSync(dir).filter((f) => f.endsWith('.tmp')).length, 0);
  } finally {
    signals.emit('SIGTERM');
    assert.equal(await run, 0);
  }
});

test('between cadence ticks the on-change writer leaves the committed heartbeat on disk untouched', async (t) => {
  const dir = temp(t);
  const signals = new EventEmitter();
  const run = main(['--state-dir', dir, '--poll-ms', '1'], {
    env: {}, log: () => {}, signals, deps: { nowFn: () => 1_800_000_000_000, heartbeatMs: 15_000 },
  });
  try {
    const first = await waitFor(() => readStatus(dir).loop, 'first heartbeat');
    const body = readFileSync(join(dir, 'keeper_status.json'), 'utf8');
    await sleep(150); // many loops at a frozen clock: no new heartbeat is due, nothing else changed
    assert.equal(readFileSync(join(dir, 'keeper_status.json'), 'utf8'), body);
    assert.equal(first.iterations, 1);
  } finally {
    signals.emit('SIGTERM');
    assert.equal(await run, 0);
  }
});

test('--sample and --once keep their previous outputs (no heartbeat in the offline sample)', async (t) => {
  const dir = temp(t);
  assert.equal(await main(['--sample', '--state-dir', dir], { env: {}, log: () => {} }), 0);
  const sample = JSON.parse(readFileSync(join(dir, 'keeper_status.sample.json'), 'utf8'));
  assert.equal(sample.loop, undefined);
  assert.equal(sample.soakMetrics, undefined);
});
