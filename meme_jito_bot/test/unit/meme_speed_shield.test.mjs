import assert from 'node:assert/strict';
import test from 'node:test';
import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import net from 'node:net';
import { join } from 'node:path';

import { jsonExact } from '../../meme_rpc_jito.mjs';
import { authorityCheckFailed, fastShield, fastShieldGate, memeShieldBitmaskInputs } from '../../fast_shield.mjs';
import { checkAuthorityObservation, evaluateH1H2MemeSnipeGate } from '../../h1_h2_wash_bundler_shield.mjs';
import {
  FAIL, evalMemeShieldBitmask, loadNativeShieldKernel, nativeShieldStatus, resetNativeShieldKernel, shieldFailFlags,
  speedStackContract,
} from '../../native_shield_kernel.mjs';
import {
  connectMemeBus, createMemeBusSession, evaluateMemeCandidateWithH1H2Shield, main, runOnce, sampleFrames,
} from '../../meme_jito_runner.mjs';

const ENV0 = { MEME_JITO_LIVE_ARMED: '0' };
const EPOCH = 1_800_000_000_000;
const stamp = (slot = 100, ms = 0, index = 0) => ({ slot, ms: EPOCH + ms, index });
const event = (kind, ref, data = {}, at = stamp()) => ({ kind, ref, at, ...data });
const cleanAuth = event('authority', 'auth', { mintLive: false, freezeLive: false, lpLocked: true });
const view = (events = [cleanAuth], decision = stamp(100, 10)) => ({
  launch: event('launch', 'launch', {
    chain: 'solana', venue: 'pump.fun', asset: 'mint', deployer: 'dev', supply: 100n,
    earlierSuccess: true, socialsPresent: true, metadataBps: 9000n,
  }),
  decision, events, complete: true,
});
const SNAPSHOT = { top10Bps: 1_200n, devHoldBps: 300n, bundlerBps: 0n, liquidityUsdCents: 2_500_000n, taxBps: 0n, honeypot: false, wash: false };

function temp(t) {
  const dir = mkdtempSync(join(process.env.TEMP || '/tmp', 'meme-speed-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  return dir;
}

// Vectors computed by apex/core_bridge.py::fast_meme_shield_eval (the Rust kernel's Python twin).
const PY_VECTORS = [
  [[true, true, true, 0n, 0n, 0n, 100_000n, 0n, false, false], true, 0],
  [[false, false, false, 3_001n, 2_001n, 1_001n, 99_999n, 501n, true, true], false, 1023],
  [[true, true, true, 3_000n, 2_000n, 1_000n, 100_000n, 500n, false, false], true, 0],
  [[true, true, true, 10_001n, 0n, 0n, 100_000n, 0n, false, false], false, 2_147_483_656],
  [[true, true, true, 0n, 0n, 0n, (1n << 64n) - 1n, 10_000n, false, false], false, 128],
  [[true, 1, true, 0n, 0n, 0n, 100_000n, 0n, false, false], false, 2_147_483_648],
  [[true, true, true, -1n, 0n, 0n, 100_000n, 0n, false, false], false, 2_147_483_648],
  [[true, true, true, 0n, 0n, 0n, 1n << 64n, 0n, false, false], false, 2_147_483_648],
];
const asInput = ([mint, freeze, lp, top10, dev, bundler, liq, tax, honeypot, wash]) => ({
  mintAuthRevoked: mint, freezeAuthRevoked: freeze, lpBurnedOrLocked: lp, top10Bps: top10, devHoldBps: dev,
  bundlerBps: bundler, liquidityUsdCents: liq, taxBps: tax, honeypot, wash,
});

test('meme shield bitmask twin matches the Python / Rust vectors and contract text', () => {
  resetNativeShieldKernel();
  assert.equal(
    speedStackContract(),
    'speed_stack/2;MAX_TOP10_BPS=3000;MAX_DEV_HOLD_BPS=2000;MAX_BUNDLER_BPS=1000;MIN_LIQUIDITY_USD_CENTS=100000;MAX_TAX_BPS=500;' +
      'BPS_DENOM=10000;FAIL_MINT_AUTHORITY_LIVE=1;FAIL_FREEZE_AUTHORITY_LIVE=2;FAIL_LP_UNSECURED=4;FAIL_TOP10_CONCENTRATION=8;' +
      'FAIL_DEV_HOLD=16;FAIL_BUNDLER_SHARE=32;FAIL_LIQUIDITY_LOW=64;FAIL_TAX_HIGH=128;FAIL_HONEYPOT=256;FAIL_WASH=512;' +
      'FAIL_INVALID_INPUT=2147483648;JITO_EV_INVALID=-170141183460469231731687303715884105728;MAX_SIG_FIGS=36;MAX_PRICE_DECIMALS=8',
  );
  for (const [args, passed, mask] of PY_VECTORS) {
    const r = evalMemeShieldBitmask(asInput(args));
    assert.equal(r.passed, passed, JSON.stringify(args, (_k, v) => (typeof v === 'bigint' ? String(v) : v)));
    assert.equal(r.mask, mask);
    assert.equal(r.impl, 'js');
  }
  assert.deepEqual(shieldFailFlags(FAIL.MINT_AUTHORITY_LIVE | FAIL.WASH), ['MINT_AUTHORITY_LIVE', 'WASH']);
  assert.equal(evalMemeShieldBitmask({}).mask, 2_147_483_648, 'missing inputs fail closed with FAIL_INVALID_INPUT alone');
  assert.equal(evalMemeShieldBitmask({ ...asInput(PY_VECTORS[0][0]), top10Bps: 1.5 }).invalidInput, true);
});

test('meme shield bitmask: native N-API routes only on a matching contract; throws, lies and stale builds fall back', async () => {
  let calls = 0;
  const honest = {
    speed_stack_contract: () => speedStackContract(),
    eval_meme_shield_bitmask: (...a) => {
      calls++;
      assert.equal(a.length, 10);
      return [true, 0];
    },
  };
  try {
    assert.equal(
      (await loadNativeShieldKernel({ env: ENV0, specifiers: ['../rust/apex-napi/__missing__.mjs'], force: true })).impl,
      'js',
      'absent addon',
    );
    assert.equal(
      (await loadNativeShieldKernel({
        env: ENV0,
        importFn: async () => ({ ...honest, nativeLoaded: false, loadReason: 'binary absent' }),
        force: true,
      })).impl,
      'js',
      'unloaded native bridge',
    );
    assert.equal((await loadNativeShieldKernel({ env: { ...ENV0, APEX_NAPI_DISABLE: '1' }, importFn: async () => honest, force: true })).impl, 'js');
    assert.equal((await loadNativeShieldKernel({ env: { ...ENV0, APEX_RUST_CORE: '0' }, importFn: async () => honest, force: true })).impl, 'js');
    assert.equal((await loadNativeShieldKernel({ env: ENV0, importFn: async () => honest, force: true })).impl, 'native');
    assert.equal(evalMemeShieldBitmask(asInput(PY_VECTORS[0][0])).impl, 'native');
    assert.equal(calls, 1);
    const invalid = evalMemeShieldBitmask({});
    assert.equal(invalid.impl, 'js', 'invalid input never reaches native');

    // Also accept real rust/apex-napi object shape `{ passed, fail_bitmask }`
    await loadNativeShieldKernel({
      env: ENV0,
      importFn: async () => ({
        nativeLoaded: true,
        speed_stack_contract: () => speedStackContract(),
        eval_meme_shield_bitmask: () => ({ passed: false, fail_bitmask: 1023n }),
      }),
      force: true,
    });
    const objRes = evalMemeShieldBitmask(asInput(PY_VECTORS[1][0]));
    assert.equal(objRes.impl, 'native');
    assert.equal(objRes.mask, 1023);

    // Real auto-discovered rust/apex-napi/index.mjs end-to-end cross-check!
    const live = await loadNativeShieldKernel({
      env: { ...ENV0, APEX_NAPI_DISABLE: process.env.APEX_NAPI_DISABLE, APEX_RUST_CORE: process.env.APEX_RUST_CORE },
      crossCheck: true,
      force: true,
    });
    if (live.impl === 'native') {
      assert.equal(live.nativeLoaded, true);
      let validCount = 0;
      for (const [args, passed, mask] of PY_VECTORS) {
        const r = evalMemeShieldBitmask(asInput(args));
        assert.equal(r.passed, passed);
        assert.equal(r.mask, mask);
        if (!r.invalidInput) {
          assert.equal(r.impl, 'native');
          assert.equal(r.parityChecked, true);
          validCount++;
        }
      }
      assert.equal(nativeShieldStatus().stats.parityMismatches, 0);
      assert.equal(nativeShieldStatus().stats.nativeErrors, 0);
      assert.equal(nativeShieldStatus().stats.nativeCalls, validCount);
    } else {
      assert.equal(live.nativeLoaded, false);
    }

    await loadNativeShieldKernel({ env: ENV0, importFn: async () => ({ ...honest, eval_meme_shield_bitmask: () => [true, 0] }), crossCheck: true, force: true });
    const lie = evalMemeShieldBitmask(asInput(PY_VECTORS[1][0]));
    assert.equal(lie.passed, false);
    assert.equal(lie.mask, 1023);
    assert.equal(lie.parityMismatch, true);

    await loadNativeShieldKernel({ env: ENV0, importFn: async () => ({ ...honest, eval_meme_shield_bitmask: () => { throw new Error('panic'); } }), force: true });
    assert.equal(evalMemeShieldBitmask(asInput(PY_VECTORS[1][0])).mask, 1023);
    assert.equal(nativeShieldStatus().stats.nativeErrors, 1);

    await loadNativeShieldKernel({ env: ENV0, importFn: async () => ({ ...honest, eval_meme_shield_bitmask: () => [true, 7] }), force: true });
    assert.equal(evalMemeShieldBitmask(asInput(PY_VECTORS[1][0])).impl, 'js', 'malformed native answer (passed with a non-zero mask) is refused');

    await loadNativeShieldKernel({ env: ENV0, importFn: async () => ({ ...honest, eval_meme_shield_bitmask: () => ({ passed: true, fail_bitmask: 7n }) }), force: true });
    assert.equal(evalMemeShieldBitmask(asInput(PY_VECTORS[1][0])).impl, 'js', 'malformed native object answer is refused');

    const stale = await loadNativeShieldKernel({ env: ENV0, importFn: async () => ({ ...honest, speed_stack_contract: () => 'speed_stack/1' }), force: true });
    assert.equal(stale.impl, 'js');
    await assert.rejects(() => loadNativeShieldKernel({ env: { MEME_JITO_LIVE_ARMED: '1' }, force: true }), /MEME_JITO_LIVE_ARMED/);
  } finally {
    resetNativeShieldKernel();
  }
});

test('fast shield fails closed on errored / missing authority reads and ANDs the instant bitmask', () => {
  assert.equal(fastShield(view()).allowed, true);
  for (const failed of [{ rpcError: 'timeout' }, { status: 'unavailable' }, { checkFailed: true }]) {
    const report = fastShield(view([event('authority', 'auth-err', failed)]));
    assert.equal(report.allowed, false);
    assert.equal(report.ready, false);
    assert.ok(report.flags.includes('authority_check_failed'));
    assert.equal(authorityCheckFailed({ ...failed }), true);
  }
  // A failed re-check after a clean read still blocks (zero trust: the newest doubt wins)
  const recheck = fastShield(view([cleanAuth, event('authority', 'auth-err', { rpcError: 'HTTP 429' }, stamp(100, 5))]));
  assert.equal(recheck.allowed, false);
  assert.equal(fastShield(view([])).ready, false, 'no authority read: not ready');

  const gate = fastShieldGate(view(), { shieldSnapshot: SNAPSHOT });
  assert.equal(gate.allowed, true);
  assert.equal(gate.bitmask.passed, true);
  assert.ok(gate.gateElapsedUs < 50_000, 'sub-50 ms gate');
  const honeypot = fastShieldGate(view(), { shieldSnapshot: { ...SNAPSHOT, honeypot: true } });
  assert.equal(honeypot.allowed, false);
  assert.deepEqual(honeypot.bitmask.flags, ['HONEYPOT']);
  const required = fastShieldGate(view(), { requireBitmask: true });
  assert.equal(required.allowed, false, 'required bitmask without a snapshot fails closed');
  assert.deepEqual(required.bitmask.flags, ['INVALID_INPUT']);
  const noAuth = memeShieldBitmaskInputs(fastShield(view([])), SNAPSHOT);
  assert.equal(noAuth.mintAuthRevoked, undefined);
  assert.equal(evalMemeShieldBitmask(noAuth).mask, 2_147_483_648);
  assert.equal(fastShieldGate(view(), {}).bitmask, null, 'no snapshot, not required: evidence shield only');
});

test('H1/H2 gate: opt-in authority verification fails closed on missing, errored, stale and malformed reads', () => {
  const nowMs = 1_795_996_800_000;
  const h1 = { nowMs, observedMs: nowMs - 5_000, volumeUsd: '120000', uniqueTraders: 400, baselineVolumePerTraderUsd: '350', circularFlowRatio: '0.02', sharedFunderRatio: '0.05', volumeMultiple: '1.1', holderGrowthRatio: '0.18', roundRepeatRatio: '0.04', perpListed: false };
  const h2 = { nowMs, observedMs: nowMs - 5_000, previousMs: nowMs - 605_000, totalSupply: '1000000000', prevClusterBalance: '40000000', clusterBalance: '40000000', largestWalletBalance: '10000000', perpListed: false, shortOpen: false };
  const clean = { mintAuthorityRevoked: true, freezeAuthorityRevoked: true, lpLocked: true, observedMs: nowMs - 1_000 };
  assert.equal(evaluateH1H2MemeSnipeGate({ h1, h2, env: ENV0 }).decision, 'CLEAN', 'unchanged without authority');
  assert.equal(evaluateH1H2MemeSnipeGate({ h1, h2, authority: clean, env: ENV0 }).snipeAllowed, true);
  const cases = [
    [null, 'AUTHORITY:AUTHORITY_CHECK_MISSING'],
    [{ rpcError: 'timeout' }, 'AUTHORITY:AUTHORITY_CHECK_FAILED'],
    [{ ...clean, status: 'error' }, 'AUTHORITY:AUTHORITY_CHECK_FAILED'],
    [{ ...clean, observedMs: nowMs - 61_000 }, 'AUTHORITY:AUTHORITY_CHECK_STALE'],
    [{ ...clean, observedMs: nowMs + 1 }, 'AUTHORITY:AUTHORITY_CHECK_FUTURE_TIMESTAMP'],
    [{ ...clean, lpLocked: 'yes' }, 'AUTHORITY:AUTHORITY_CHECK_MALFORMED'],
  ];
  for (const [authority, reason] of cases) {
    const g = evaluateH1H2MemeSnipeGate({ h1, h2, authority, env: ENV0 });
    assert.equal(g.ok, false);
    assert.equal(g.failClosed, true);
    assert.equal(g.decision, 'VETO_LONG');
    assert.ok(g.reasons.includes(reason), `${reason} in ${g.reasons}`);
  }
  const live = evaluateH1H2MemeSnipeGate({ h1, h2, authority: { mintLive: true, freezeLive: false, lpLocked: true }, env: ENV0 });
  assert.equal(live.ok, true);
  assert.equal(live.decision, 'VETO_LONG');
  assert.ok(live.reasons.includes('AUTHORITY:MINT_AUTHORITY_LIVE'));
  assert.equal(checkAuthorityObservation(undefined).reasons[0], 'AUTHORITY_CHECK_MISSING');

  const wired = evaluateMemeCandidateWithH1H2Shield({ h1, h2, authority: { rpcError: 'x' }, env: ENV0 });
  assert.equal(wired.snipeAllowed, false);
  const withBitmask = evaluateMemeCandidateWithH1H2Shield({ h1, h2, candidate: view(), shieldSnapshot: { ...SNAPSHOT, wash: true }, env: ENV0 });
  assert.equal(withBitmask.snipeAllowed, false);
  assert.ok(withBitmask.reasons.includes('FAST_SHIELD:BITMASK_WASH'));
  assert.equal(withBitmask.fastShield.bitmask.passed, false);
});

const stripTiming = (text) => text.trim().split('\n').map((l) => {
  const row = JSON.parse(l);
  delete row.decisionMs;
  return JSON.stringify(row);
});

test('bus session: in-memory decisions per frame, batched journal byte-equal to the file runner, idempotent restart', async (t) => {
  const lines = sampleFrames().map(jsonExact);
  const fileDir = temp(t);
  writeFileSync(join(fileDir, 'feed.jsonl'), lines.map((l) => `${l}\n`).join(''));
  const fileStatus = await runOnce({ stateDir: fileDir, env: ENV0 });
  assert.equal(fileStatus.sequence, 4);

  const busDir = temp(t);
  const seen = [];
  const session = createMemeBusSession({ stateDir: busDir, env: ENV0, flushIntervalMs: 60_000, maxBatchFrames: 3, onRecord: (r) => seen.push(r) });
  const first = session.push(1, lines[0]);
  assert.equal(first.accepted, true);
  assert.ok(first.record.actions.some((a) => a.kind === 'entry_intent'), 'decision available immediately');
  assert.equal(existsSync(join(busDir, 'tape.jsonl')), false, 'no disk write on the frame path before the batch fills');
  session.push(2, lines[1]);
  session.push(3, lines[2]); // batch of 3 -> one journal flush
  assert.equal(readFileSync(join(busDir, 'tape.jsonl'), 'utf8').trim().split('\n').length, 3);
  session.push(4, lines[3]);
  assert.equal(session.push(4, lines[3]).duplicate, true);
  const closed = session.close();
  assert.equal(closed.sequence, 4);
  assert.equal(closed.busSeq, 4);
  assert.equal(closed.bus.flushes, 2);
  assert.equal(seen.length, 4);
  assert.deepEqual(stripTiming(readFileSync(join(busDir, 'tape.jsonl'), 'utf8')), stripTiming(readFileSync(join(fileDir, 'tape.jsonl'), 'utf8')));

  // Restart: resumes after the journaled sequence; re-delivered frames are skipped (idempotent)
  const again = createMemeBusSession({ stateDir: busDir, env: ENV0 });
  assert.equal(again.busSeq, 4);
  assert.equal(again.push(3, lines[2]).duplicate, true);
  again.close();
  // State directories never cross between the file runner and the bus session
  await assert.rejects(() => runOnce({ stateDir: busDir, env: ENV0 }), /bus session/);
  assert.throws(() => createMemeBusSession({ stateDir: fileDir, env: ENV0 }), /file-feed runner/);
  assert.throws(() => createMemeBusSession({ stateDir: busDir, env: { MEME_JITO_LIVE_ARMED: '1' } }), /MEME_JITO_LIVE_ARMED/);
});

test('bus session fails closed on a malformed or regressing frame and keeps the frames decided before it', (t) => {
  const lines = sampleFrames().map(jsonExact);
  const dir = temp(t);
  const session = createMemeBusSession({ stateDir: dir, env: ENV0, flushIntervalMs: 60_000, maxBatchFrames: 64 });
  session.push(1, lines[0]);
  session.push(2, lines[1]);
  assert.throws(() => session.push(3, '{"decision": 1.5}'), /Malformed or inexact/);
  assert.throws(() => session.push(4, lines[2]), /Malformed or inexact/, 'no further decisions after a failure');
  const closed = session.close();
  assert.equal(closed.busSeq, 2);
  assert.equal(readFileSync(join(dir, 'tape.jsonl'), 'utf8').trim().split('\n').length, 2);
});

test('loopback bus client: decides frames streamed as NDJSON, refuses non-loopback hosts', async (t) => {
  const lines = sampleFrames().map(jsonExact);
  const dir = temp(t);
  const session = createMemeBusSession({ stateDir: dir, env: ENV0, flushIntervalMs: 5 });
  const server = net.createServer((socket) => {
    socket.write(JSON.stringify({ seq: 1, topic: 'sol_delta', payload: {} }) + '\n');
    lines.forEach((line, i) => socket.write(JSON.stringify({ seq: i + 2, topic: 'meme_frame', line }) + '\n'));
    socket.end();
  });
  await new Promise((r) => server.listen(0, '127.0.0.1', r));
  t.after(() => server.close());
  await connectMemeBus(session, { port: server.address().port });
  const status = session.close();
  assert.equal(status.sequence, 4);
  assert.equal(status.busSeq, 5);
  await assert.rejects(() => connectMemeBus(session, { host: '10.0.0.5', port: 1 }), /loopback/);
});

test('runner CLI keeps the armed guard first (exit 2) and rejects bus + once', async () => {
  const out = [];
  assert.equal(await main(['--bus-port', '1'], { env: { MEME_JITO_LIVE_ARMED: '1' }, log: (m) => out.push(m) }), 2);
  assert.equal(await main(['--bus-port', '1', '--once'], { env: ENV0, log: (m) => out.push(m) }), 1);
  assert.ok(out.some((m) => /cannot be combined/.test(m)));
});
