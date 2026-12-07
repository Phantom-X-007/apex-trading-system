// W68 PR #769 round 6 (Gemini P1, finding 1, sui_mev_bot): with APEX_SUI_GRPC_URL set (no gRPC client bundled) the CLI
// defaults to stream mode over the GraphQL fast-poll stream task. The runKeeperLoop pollMs wait and the stream task's
// timer were both unref'd and undici unrefs idle sockets, so a real `node sui_keeper.mjs` process exited 0 after ONE tick
// (~214 ms) without running stopStream / finally: a supervisor restart loop. In-process `node --test` hid it (the runner
// keeps the event loop alive). Also: SIGTERM only set `stopping` and waited out the whole pollMs, and stopStream() did not
// await the in-flight tick (the armed finally could close the signer mid-tick).
//
// Fix: the pollMs wait is ref'd and interruptible (onStop clears and resolves it), a checkpoint / queued wake after
// stopStream starts nothing, and stopStream() awaits the in-flight wake run and tick.
//
// Shutdown in the SUBPROCESS test: on Windows `process.kill(pid, 'SIGTERM')` hard-kills a child (no handler runs), so the
// child gets a test-only stdin stop channel (SUI_MEV_TEST_STDIN_STOP=1: a "stop" line calls the same onStop as SIGTERM;
// stdin is unref'd so it never keeps the process alive). The SIGTERM latency itself is measured in-process with
// process.emit('SIGTERM'), which runs the real handler. Offline: a loopback GraphQL server on 127.0.0.1 only.
import test from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { mkdtempSync, rmSync } from 'node:fs';
import http from 'node:http';
import os from 'node:os';
import { join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

import { MAINNET_CHAIN_IDENTIFIER, createSuiStreamingTransport } from '../../sui_rpc.mjs';
import { createPushTriggerSet } from '../../../keepers_evm/push_trigger.mjs';
import { createSuiCheckpointGate, createSuiKeeper, loadSuiConfig, runCli } from '../../sui_keeper.mjs';

const KEEPER_SCRIPT = resolve(fileURLToPath(new URL('.', import.meta.url)), '../../sui_keeper.mjs');
const SUI = '0x2::sui::SUI';
const TREASURY = `0x${'b'.repeat(64)}`;
const OPERATOR = `0x${'a'.repeat(64)}`;
const delay = (ms) => new Promise((r) => setTimeout(r, ms));
function deferred() {
  let resolveFn;
  const promise = new Promise((r) => {
    resolveFn = r;
  });
  return { promise, resolve: resolveFn };
}

/** Minimal GraphQL answers for a disarmed tick: chain id, a fresh checkpoint (advancing), reference gas price, balance. */
function gqlAnswer(body, state) {
  const q = String(body?.query ?? '');
  state.seq += 1;
  const checkpoint = { sequenceNumber: state.seq, timestamp: new Date(Date.now() - 20).toISOString(), digest: `Digest${state.seq}`, epoch: { epochId: '510', referenceGasPrice: '750' } };
  if (q.includes('chainIdentifier')) return { data: { chainIdentifier: MAINNET_CHAIN_IDENTIFIER } };
  if (q.includes('ApexTickSnapshot') || q.includes('ApexCheckpointHeader') || q.includes('ApexCheckpointBySeq')) {
    const data = { checkpoint };
    if (q.includes('address(')) data.address = { balance: { totalBalance: '5000000000', coinType: { repr: SUI } } };
    return { data };
  }
  if (q.includes('ApexRefGasPrice')) return { data: { epoch: { epochId: '510', referenceGasPrice: '750' } } };
  if (q.includes('ApexBalance')) return { data: { address: { balance: { totalBalance: '5000000000', coinType: { repr: SUI } } } } };
  return { errors: [{ message: 'unknown query' }] };
}

async function startGraphqlServer() {
  const state = { seq: 1_000, requests: 0 };
  const server = http.createServer((req, res) => {
    let raw = '';
    req.on('data', (c) => { raw += c; });
    req.on('end', () => {
      state.requests += 1;
      let body = null;
      try { body = JSON.parse(raw); } catch { /* answered below */ }
      const out = JSON.stringify(gqlAnswer(body, state));
      res.writeHead(200, { 'content-type': 'application/json', 'content-length': Buffer.byteLength(out) });
      res.end(out);
    });
  });
  await new Promise((r) => server.listen(0, '127.0.0.1', r));
  return {
    url: `http://127.0.0.1:${server.address().port}/graphql`,
    state,
    close: () => new Promise((r) => { server.closeAllConnections?.(); server.close(r); }),
  };
}

test('sui_keeper CLI subprocess (APEX_SUI_GRPC_URL => default stream mode): stays alive across ticks, stops promptly on the stop channel', async (t) => {
  const gql = await startGraphqlServer();
  const stateDir = mkdtempSync(join(os.tmpdir(), 'w68-r6-sui-cli-'));
  const child = spawn(process.execPath, [KEEPER_SCRIPT, '--poll-ms', '400', '--state-dir', stateDir], {
    env: {
      ...process.env,
      SUI_MEV_LIVE_ARMED: '0',
      SUI_MEV_STREAM: '',
      APEX_SUI_GRPC_URL: 'grpcs://sui-grpc.example.invalid:443',
      APEX_SUI_RPC_URL: gql.url,
      APEX_SUI_RPC_URLS: '',
      SUI_MEV_OPERATOR: OPERATOR,
      SUI_MEV_TREASURY: TREASURY,
      SUI_MEV_TEST_STDIN_STOP: '1',
    },
    stdio: ['pipe', 'pipe', 'pipe'],
    windowsHide: true,
  });
  let out = '';
  let err = '';
  child.stdout.on('data', (c) => { out += c; });
  child.stderr.on('data', (c) => { err += c; });
  const exited = new Promise((r) => child.on('exit', (code, signal) => r({ code, signal, at: Date.now() })));
  const reports = () => out.split('\n').filter((l) => l.startsWith('{')).length;
  try {
    const t0 = Date.now();
    while (Date.now() - t0 < 1_600 && child.exitCode === null) await delay(20);
    assert.equal(child.exitCode, null, `the stream-mode process must stay alive (exited ${child.exitCode} after ${Date.now() - t0} ms; stderr=${err.slice(0, 300)})`);
    assert.ok(reports() >= 3, `several ticks ran (${reports()} reports)`);
    assert.ok(gql.state.requests >= 3, 'the loopback GraphQL stream was polled');
    const stopAt = Date.now();
    child.stdin.write('stop\n');
    const done = await Promise.race([exited, delay(5_000).then(() => null)]);
    assert.ok(done, 'the process exited after the stop line');
    const latency = done.at - stopAt;
    t.diagnostic(`subprocess: ${reports()} reports before stop; exit ${latency} ms after the stop line`);
    assert.equal(done.code, 0, `clean exit (stderr=${err.slice(0, 300)})`);
    assert.ok(latency < 300, `exited ${latency} ms after the stop line (pollMs 400; must not wait it out)`);
  } finally {
    if (child.exitCode === null) child.kill();
    await Promise.race([exited, delay(2_000)]);
    await gql.close();
    rmSync(stateDir, { recursive: true, force: true });
  }
});

test('sui_keeper stream mode in-process: SIGTERM returns within ~200 ms at pollMs 1500 (interruptible wait), not after the full pollMs', async (t) => {
  const gql = await startGraphqlServer();
  const stateDir = mkdtempSync(join(os.tmpdir(), 'w68-r6-sui-sigterm-'));
  const lines = [];
  try {
    const run = runCli(['--poll-ms', '1500', '--state-dir', stateDir], {
      env: { SUI_MEV_LIVE_ARMED: '0', APEX_SUI_GRPC_URL: 'grpcs://sui-grpc.example.invalid:443', APEX_SUI_RPC_URL: gql.url, SUI_MEV_OPERATOR: OPERATOR, SUI_MEV_TREASURY: TREASURY },
      candidates: async () => [],
      stdout: (s) => lines.push(s),
      stderr: () => {},
    });
    const t0 = Date.now();
    while (Date.now() - t0 < 2_000 && lines.length < 2) await delay(10);
    assert.ok(lines.length >= 1, 'stream ticks ran');
    await delay(100); // now inside the 1500 ms poll wait
    const stopAt = Date.now();
    process.emit('SIGTERM');
    assert.equal(await run, 0);
    const latency = Date.now() - stopAt;
    t.diagnostic(`in-process SIGTERM -> runCli resolved in ${latency} ms`);
    assert.ok(latency < 200, `SIGTERM took ${latency} ms (pollMs 1500)`);
  } finally {
    await gql.close();
    rmSync(stateDir, { recursive: true, force: true });
  }
});

test('createSuiKeeper.stopStream(): awaits the in-flight stream tick; no checkpoint after stop starts a tick', async () => {
  const state = { seq: 2_000 };
  const fetch = async (_url, init) => {
    const body = JSON.parse(init.body);
    return { ok: true, json: async () => gqlAnswer(body, state) };
  };
  const rpc = createSuiStreamingTransport({ urls: ['https://sui-gql.test/graphql'], fetch, fastPollMs: 50 });
  const config = loadSuiConfig({ SUI_MEV_LIVE_ARMED: '0', APEX_SUI_RPC_URL: 'https://sui-gql.test/graphql', SUI_MEV_OPERATOR: OPERATOR, SUI_MEV_TREASURY: TREASURY, SUI_MEV_STATE_DIR: mkdtempSync(join(os.tmpdir(), 'w68-r6-sui-stop-')) });
  const started = deferred();
  const hold = deferred();
  let ticksStarted = 0;
  const keeper = createSuiKeeper({
    config,
    rpc,
    candidates: async () => {
      ticksStarted += 1;
      started.resolve();
      await hold.promise;
      return [];
    },
  });
  const gate = createSuiCheckpointGate({});
  const set = createPushTriggerSet({ gates: [gate], coversAllChains: true, pollMs: 1_000, minWakeSpacingMs: 0 });
  try {
    await keeper.startStream({ gate, set });
    await started.promise; // a stream-woken tick is now in flight (held in candidates)
    let stopped = false;
    const stopping = keeper.stopStream().then(() => { stopped = true; });
    await delay(150); // several fast-poll intervals: nothing new may start, the held tick must still be awaited
    assert.equal(stopped, false, 'stopStream() waits for the in-flight tick');
    assert.equal(ticksStarted, 1, 'no tick started after stopStream()');
    hold.resolve();
    await stopping;
    assert.equal(stopped, true);
    assert.ok(set.health().pushTriggers >= 1, 'a gate-accepted checkpoint counts as a push trigger (notePush)');
    await delay(150);
    assert.equal(ticksStarted, 1, 'still no tick after the stream stopped');
  } finally {
    hold.resolve();
    await keeper.stopStream();
    rmSync(config.stateDir, { recursive: true, force: true });
  }
});
