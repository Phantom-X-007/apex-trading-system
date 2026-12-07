// W69 (Lane B): MEME_JITO_BUS_PORT / MEME_JITO_BUS_SOCKET are read and reported, never silently ignored, and they do NOT
// switch the runner into bus mode (PR #769 pulled meme bus push: docs/pending/meme_bus_default.md). The supervised EU
// host feeds the bot through feed.jsonl, which the relay sidecar writes (SOL_RELAY_MEME_FEED).
import assert from 'node:assert/strict';
import test from 'node:test';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

import { main, memeBusEnvNotice } from '../../meme_jito_runner.mjs';

test('memeBusEnvNotice reads both variables; unset or explicit bus mode -> no notice', () => {
  assert.equal(memeBusEnvNotice({}), null);
  assert.equal(memeBusEnvNotice({ MEME_JITO_BUS_PORT: '  ' }), null);
  assert.match(memeBusEnvNotice({ MEME_JITO_BUS_PORT: '7400' }), /^MEME_JITO_BUS_PORT is set but is not a push trigger yet/);
  assert.match(memeBusEnvNotice({ MEME_JITO_BUS_PORT: '7400', MEME_JITO_BUS_SOCKET: '/run/r.sock' }), /^MEME_JITO_BUS_PORT \/ MEME_JITO_BUS_SOCKET is set/);
  assert.equal(memeBusEnvNotice({ MEME_JITO_BUS_PORT: '7400' }, true), null, 'explicit --bus-port: the operator chose bus mode');
});

test('a disarmed run with MEME_JITO_BUS_PORT set says so and stays on the file feed (no bus connection)', async (t) => {
  const dir = mkdtempSync(join(tmpdir(), 'apex-w69-meme-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const logs = [];
  const code = await main(['--sample', '--state-dir', dir], { env: { MEME_JITO_LIVE_ARMED: '0', MEME_JITO_BUS_PORT: '1' }, log: (s) => logs.push(s) });
  assert.equal(code, 0, 'port 1 is never dialled: the sample run completes on the file path');
  assert.ok(logs.some((l) => /MEME_JITO_BUS_PORT is set but is not a push trigger yet/.test(l)), logs.join('\n'));
});
