// W68 meme_jito_bot push path: a bus configured in the environment is the default (no CLI flag), the runner reconnects
// with backoff after a dropped socket or a silent bus, a decision / journal failure is never retried past, and the bus
// health is published as pushTrigger. Offline: loopback sockets and an injected connector only.
import test from 'node:test';
import assert from 'node:assert/strict';
import net from 'node:net';
import { EventEmitter } from 'node:events';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

import { MEME_BUS_STALE_MS, main, memeBusFromEnv } from '../../meme_jito_runner.mjs';

const temp = (t) => {
  const dir = mkdtempSync(join(tmpdir(), 'w68-meme-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  return dir;
};

test('memeBusFromEnv: empty -> file-feed runner; port or socket; both / bad port refused', () => {
  assert.equal(memeBusFromEnv({}), null);
  assert.deepEqual(memeBusFromEnv({ MEME_JITO_BUS_PORT: '7072' }), { port: 7072 });
  assert.ok(memeBusFromEnv({ MEME_JITO_BUS_SOCKET: 'relay.sock' }).socketPath.endsWith('relay.sock'));
  assert.throws(() => memeBusFromEnv({ MEME_JITO_BUS_PORT: '1', MEME_JITO_BUS_SOCKET: 'x' }), /only one/);
  assert.throws(() => memeBusFromEnv({ MEME_JITO_BUS_PORT: '0' }), /1-65535/);
});

test('MEME_JITO_BUS_PORT selects bus mode with no CLI flag and the runner reconnects after the relay drops the socket', async (t) => {
  const dir = temp(t);
  let conns = 0;
  const server = net.createServer((sock) => {
    conns += 1;
    sock.on('error', () => {});
    sock.write(`${JSON.stringify({ seq: conns, topic: 'heartbeat', payload: { slot: '1' } })}\n`);
    if (conns === 1) setTimeout(() => sock.destroy(), 20);
  });
  await new Promise((r) => server.listen(0, '127.0.0.1', r));
  const signals = new EventEmitter();
  const logs = [];
  const run = main(['--state-dir', dir, '--poll-ms', '1000'], {
    env: { MEME_JITO_BUS_PORT: String(server.address().port) },
    log: (m) => logs.push(m),
    signals,
  });
  for (let i = 0; i < 200 && conns < 2; i += 1) await new Promise((r) => setTimeout(r, 10));
  assert.equal(conns, 2, 'reconnected in-process (no process restart)');
  signals.emit('SIGTERM');
  assert.equal(await run, 0);
  await new Promise((r) => server.close(r));
  const closing = JSON.parse(logs.find((l) => l.includes('"pushTrigger"')));
  assert.equal(closing.pushTrigger.reconnects >= 1, true);
  assert.equal(closing.pushTrigger.streams[0].label, 'relay_event_bus');
  assert.equal(closing.mode, 'bus_shadow');
});

test('a silent bus is dropped and re-opened; a decision / journal failure is never retried', async (t) => {
  const dir = temp(t);
  const clock = { t: 1_800_000_000_000 };
  const calls = [];
  const signals = new EventEmitter();
  const run = main(['--state-dir', dir], {
    env: { MEME_JITO_BUS_PORT: '7999' },
    log: () => {},
    signals,
    deps: {
      nowFn: () => clock.t,
      connectBus: (_session, opts) => new Promise((resolveDone) => {
        calls.push(opts);
        opts.onBusEvent({ seq: 1, topic: 'heartbeat' });
        opts.signal.addEventListener('abort', () => resolveDone(), { once: true });
      }),
    },
  });
  for (let i = 0; i < 50 && calls.length < 1; i += 1) await new Promise((r) => setTimeout(r, 10));
  assert.equal(calls[0].port, 7999);
  clock.t += MEME_BUS_STALE_MS + 1; // nothing more arrives
  for (let i = 0; i < 300 && calls.length < 2; i += 1) await new Promise((r) => setTimeout(r, 10));
  assert.equal(calls.length, 2, 'stale connection aborted and re-opened');
  signals.emit('SIGTERM');
  assert.equal(await run, 0);

  const dir2 = temp(t);
  let attempts = 0;
  const failed = main(['--state-dir', dir2], {
    env: { MEME_JITO_BUS_PORT: '7999' },
    log: () => {},
    signals: new EventEmitter(),
    deps: {
      connectBus: () => {
        attempts += 1;
        return Promise.reject(Object.assign(new Error('Meme bus stopped: Malformed or inexact decoded feed JSON'), { sessionFailure: true }));
      },
    },
  });
  assert.equal(await failed, 1, 'fail closed, as before');
  assert.equal(attempts, 1);
});
