// `--sample`: one disarmed offline cycle on the shipped env.example, zero network, refused when armed.
import { spawnSync } from 'node:child_process';
import { copyFileSync, existsSync, mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import test from 'node:test';
import assert from 'node:assert/strict';
import { runCli } from '../../sui_keeper.mjs';
import { SAMPLE_EXPECTED_OUTCOMES } from '../../sui_sample_fixture.mjs';

const BOT_DIR = fileURLToPath(new URL('../../', import.meta.url));
const KEEPER = join(BOT_DIR, 'sui_keeper.mjs');
const TRAP = pathToFileURL(fileURLToPath(new URL('./no_network_trap.mjs', import.meta.url))).href;

function tempDir(t) {
  const dir = mkdtempSync(join(tmpdir(), 'sui-sample-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  return dir;
}

/** The shipped env.example, copied to a temp dir and parsed there (a real .env is never read). */
function shippedEnv(dir) {
  const copy = join(dir, 'env.example');
  copyFileSync(join(BOT_DIR, 'env.example'), copy);
  const env = {};
  for (const line of readFileSync(copy, 'utf8').split(/\r?\n/)) {
    const m = /^([A-Z0-9_]+)=(.*)$/.exec(line.trim());
    if (m) env[m[1]] = m[2];
  }
  assert.equal(env.SUI_MEV_LIVE_ARMED, '0');
  return env;
}

function childEnv(extra) {
  const base = {};
  for (const key of ['PATH', 'Path', 'SystemRoot', 'SYSTEMROOT', 'TEMP', 'TMP', 'TMPDIR', 'HOME', 'USERPROFILE']) {
    if (process.env[key] !== undefined) base[key] = process.env[key];
  }
  return { ...base, ...extra };
}

function runNode(args, { cwd, env }) {
  return spawnSync(process.execPath, ['--import', TRAP, ...args], { cwd, env, encoding: 'utf8', timeout: 120_000 });
}

test('network trap counts an outbound attempt (positive control)', (t) => {
  const dir = tempDir(t);
  const run = runNode(['-e', "try { fetch('https://example.invalid/'); } catch {}"], { cwd: dir, env: childEnv({}) });
  assert.equal(run.status, 0, run.stderr);
  assert.match(run.stderr, /NET_TRAP_ATTEMPTS=1\b/);
});

test('--sample --once on the shipped env.example plans, refuses with reasons, writes status and opens no socket', (t) => {
  const dir = tempDir(t);
  const stateDir = join(dir, 'state');
  const env = childEnv({ ...shippedEnv(dir), SUI_MEV_STATE_DIR: stateDir });
  const run = runNode([KEEPER, '--sample', '--once'], { cwd: dir, env });
  assert.equal(run.status, 0, run.stderr);
  assert.match(run.stderr, /NET_TRAP_ATTEMPTS=0\b/);

  const report = JSON.parse(run.stdout.trim().split('\n').at(-1));
  assert.equal(report.mode, 'DRY_RUN_SUI_PTB_KEEPER');
  assert.equal(report.transport, 'offline_sample_fixture');
  assert.equal(report.reason, 'SCAN_COMPLETE');
  assert.equal(report.liveBroadcastCapable, false);
  assert.equal(report.submitted, 0);
  const expected = {};
  for (const outcome of Object.values(SAMPLE_EXPECTED_OUTCOMES)) expected[outcome] = (expected[outcome] ?? 0) + 1;
  const { PLANNED: planned, ...refusals } = expected;
  assert.ok(planned >= 1 && Object.keys(refusals).length >= 1);
  assert.equal(report.sample.candidatesFound, Object.keys(SAMPLE_EXPECTED_OUTCOMES).length);
  assert.equal(report.sample.plansBuilt, planned);
  assert.deepEqual(report.sample.refusals, refusals);
  assert.equal(report.sample.refused, Object.values(refusals).reduce((a, b) => a + b, 0));
  assert.equal(report.sample.transportCalls.sui_devInspectTransactionBlock, report.simulated);
  assert.equal(report.gasPoolLeases.length, planned);
  assert.equal(report.gasPoolStatus.activeLeases, 0);

  const status = JSON.parse(readFileSync(join(stateDir, 'keeper_status.json'), 'utf8'));
  assert.equal(status.reason, 'SCAN_COMPLETE');
  assert.equal(status.profitable, planned);
  assert.deepEqual(status.rejectionReasons, { STALE_CANDIDATE: 1, NET_PROFIT_BELOW_MINIMUM: 1 });
  const sampleStatus = JSON.parse(readFileSync(join(stateDir, 'keeper_status.sample.json'), 'utf8'));
  assert.deepEqual(sampleStatus.sample, report.sample);
  assert.equal(existsSync(join(stateDir, 'submission_pending')), false);
});

test('--sample is refused when armed (or with an invalid arming value) and with --stream, before any I/O', async (t) => {
  const dir = tempDir(t);
  const stateDir = join(dir, 'state');
  const shipped = shippedEnv(dir);
  for (const armed of ['1', 'true']) {
    const lines = [];
    const code = await runCli(['--sample', '--once'], {
      env: { ...shipped, SUI_MEV_LIVE_ARMED: armed, SUI_MEV_STATE_DIR: stateDir },
      stdout: (l) => lines.push(l),
      stderr: (l) => lines.push(l),
    });
    assert.equal(code, 2);
    assert.match(lines.join(''), /SUI_MEV_LIVE_ARMED must be 0 for the offline --sample mode/);
  }
  const lines = [];
  const code = await runCli(['--sample', '--stream'], {
    env: { ...shipped, SUI_MEV_STATE_DIR: stateDir }, stdout: (l) => lines.push(l), stderr: (l) => lines.push(l),
  });
  assert.equal(code, 2);
  assert.match(lines.join(''), /--sample cannot be combined with --stream/);
  assert.equal(existsSync(stateDir), false);
});
