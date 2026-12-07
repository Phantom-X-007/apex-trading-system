// W69 (lane-b) fix round on PR #734: the cross-vendor review of c078e717 reproduced three P1 and four P2. Every test here
// failed on c078e717 and pins one of them. Fake network only; throwaway keypair from a fixed seed; nothing is armed
// outside the fake world.
import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import { appendFileSync, readFileSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import test from 'node:test';

import * as Shield from '../../fast_shield.mjs';
import { scoreH1WashVolume, scoreH2BundlerOverhang } from '../../h1_h2_wash_bundler_shield.mjs';
import {
  FLATTEN_MAX_MS, connectMemeBus, createMemeBusSession, evaluateMemeCandidateWithH1H2Shield, main, runOnce, sampleFrames,
} from '../../meme_jito_runner.mjs';
import { createMemeLiveRuntime } from '../../meme_live_executor.mjs';
import { jsonExact, normalizeEventFrame, readState, stamp } from '../../meme_rpc_jito.mjs';
import * as S from '../../../sol_jito_bot/sol_live_tx_signer.mjs';
import { DEFAULTS as SUPERVISOR_DEFAULTS } from '../../../deploy/fleet_supervisor.mjs';
import { PAYER, STAKE, entryRecord, launchFrame, liveEnv, runtime, temp, world } from './w69_live_world.mjs';

const T0 = 1_900_000_000_000;
const ENV0 = { MEME_JITO_LIVE_ARMED: '0' };
const SUPPLY = '1000000000000000';
const line = (frame) => jsonExact(frame) + '\n';
const refusals = (live) => JSON.stringify(live.statusFields().live.lastRefusals);
const skipped = (live) => live.statusFields().live.stats.skipped;
const rpcCalls = (w, method) => w.net.calls.rpc.filter((c) => c.method === method).length;
const sides = (w) => w.net.calls.sentBundles.map((bundle) => {
  const m = S.verifySignedV0Transaction(bundle.txs[0]).message;
  const swap = m.compiledInstructions.find((ix) => m.staticAccountKeys[ix.programIdIndex] === S.PUMP_FUN_PROGRAM_ID);
  return swap.data.subarray(0, 8).equals(S.anchorDiscriminator('buy')) ? 'BUY' : 'SELL';
});
const tipOf = (w, i) => S.verifySignedV0Transaction(w.net.calls.sentBundles[i].txs[0]).message.compiledInstructions.at(-1).data.readBigUInt64LE(4);
const positions = (dir) => Object.values(JSON.parse(readFileSync(join(dir, 'live_positions.json'), 'utf8')).positions);
const tape = (dir) => readFileSync(join(dir, 'tape.jsonl'), 'utf8').trim().split('\n').map((row) => JSON.parse(row));
const status = (dir) => JSON.parse(readFileSync(join(dir, 'keeper_status.json'), 'utf8'));
/** A frame decided before the book's watermark: the feed's own order is broken, which stops the runner (never a token's data). */
const regressed = (w, label) => launchFrame(9, T0 - 60_000, { mint: w.addMint(label) });
/** What anyone can put on chain for a token of their own, each of which used to crash the runner. */
const POISON = {
  'unknown observation kind': [{ kind: 'mystery', ref: 'poison-mystery' }],
  'holder balances above supply': [{ kind: 'holders', ref: 'poison-holders', balances: [['whale', '2000000000000000']] }],
  'trade above supply': [{ kind: 'buy', ref: 'poison-buy', buyer: 'whale', quantity: '2000000000000000' }],
};
const armed = (w, dir, clock, logs, deps = {}) => main(['--once', '--state-dir', dir], {
  env: liveEnv({ MEME_JITO_LIVE_ARMED: '1' }), log: (row) => logs.push(row),
  deps: { fetchImpl: w.fetch, signerLockDir: join(dir, 'locks'), haltPaths: [join(dir, 'HALT')], swapProvider: w.provider,
    nowFn: () => clock.now, flattenAttempts: 2, flattenWaitMs: 1, ...deps },
});

// ---------------------------------------------------------------------------------------------------------------
// P1-1: flatten() latches reduce-only synchronously; nothing queued behind it can still buy
// ---------------------------------------------------------------------------------------------------------------

test('P1-1: armed bus mode - entry intents queued before the stop are discarded by flatten(), never bought during it', async (t) => {
  const run = async (dir, stopFrame) => {
    const w = world();
    const clock = { now: T0 + 20 };
    const live = await runtime(t, w, { dir, clock });
    const session = createMemeBusSession({ stateDir: dir, env: ENV0, live });
    const socket = new EventEmitter();
    socket.setEncoding = () => {};
    socket.destroy = () => socket.emit('close');
    const done = connectMemeBus(session, { port: 9999, connectImpl: () => socket });
    const frames = [launchFrame(0, T0, { mint: w.addMint('bus-buy-1') }), launchFrame(1, T0 + 2, { mint: w.addMint('bus-buy-2') }),
      ...(stopFrame ? [regressed(w, 'bus-regressed')] : [])];
    // One chunk: every line is decided synchronously, so both entry intents are queued before drain() has run at all.
    socket.emit('data', frames.map((frame, i) => JSON.stringify({ seq: i + 1, topic: 'meme_frame', line: jsonExact(frame) })).join('\n') + '\n');
    if (!stopFrame) socket.emit('close');
    const stopped = await done.then(() => null, (error) => error);
    session.close();
    return { w, live, stopped };
  };

  const bad = await run(temp(t), true);
  assert.match(bad.stopped.message, /timestamp regressed/);
  assert.equal(bad.w.net.calls.sentBundles.length, 0, 'nothing was sent before the stop');
  assert.equal(await bad.live.flatten('runner_stopped'), 0, 'main() flattens next: no position may appear during it');
  assert.equal(bad.w.net.calls.sentBundles.length, 0, 'the two queued buys were discarded, not signed and sent');
  assert.equal(rpcCalls(bad.w, 'simulateTransaction'), 0, 'nothing was even signed: the one already being quoted stopped before signing');
  assert.ok(bad.w.provider.quotes <= 1 && skipped(bad.live).LIVE_REDUCE_ONLY >= 1, 'and the one still queued was never quoted');
  assert.equal(bad.live.ledger.list().length, 0);
  assert.equal(bad.live.statusFields().liveRisk.blocked, 'LIVE_REDUCE_ONLY');

  const good = await run(temp(t), false);
  assert.equal(good.stopped, null);
  await good.live.idle();
  assert.deepEqual(sides(good.w), ['BUY', 'BUY'], 'control: the same two clean launches are bought when nothing stops the runner');
});

test('P1-1: the latch is re-checked just before signing and again after simulation; exits still run and it never clears', async (t) => {
  // flatten() arrives while the buy is being quoted: refused before signing (no simulation was requested).
  let w = world();
  let clock = { now: T0 };
  let live = await runtime(t, w, { dir: temp(t), clock });
  w.tune.onQuote = () => { void live.flatten('runner_stopped'); };
  await live.onRecords([entryRecord(w.addMint('latch-mid-quote'), clock)]);
  await live.idle();
  assert.equal(w.provider.quotes, 1);
  assert.equal(rpcCalls(w, 'simulateTransaction'), 0, 'refused before signing');
  assert.equal(w.net.calls.sentBundles.length, 0);
  assert.match(refusals(live), /LIVE_REDUCE_ONLY/);

  // flatten() arrives while the signed buy is being simulated: refused by the last check before journal and send.
  w = world();
  clock = { now: T0 };
  live = await runtime(t, w, { dir: temp(t), clock });
  w.tune.onSimulate = () => { void live.flatten('runner_stopped'); };
  await live.onRecords([entryRecord(w.addMint('latch-mid-sim'), clock)]);
  await live.idle();
  assert.equal(rpcCalls(w, 'simulateTransaction'), 1);
  assert.equal(w.net.calls.sentBundles.length, 0, 'simulated, never journaled or sent');
  assert.equal(live.journal.list().length, 0);

  // Reductions are not touched by the latch, and the latch outlives the flatten.
  w = world();
  clock = { now: T0 };
  live = await runtime(t, w, { dir: temp(t), clock });
  await live.onRecords([entryRecord(w.addMint('latch-held'), clock)]);
  w.landAll();
  await live.tick({ force: true });
  assert.equal(await live.flatten('runner_stopped'), 1);
  w.landAll();
  assert.equal(await live.flatten('runner_stopped'), 0);
  assert.deepEqual(sides(w), ['BUY', 'SELL'], 'the held position was sold');
  await live.onRecords([entryRecord(w.addMint('latch-after-flat'), clock)]);
  assert.equal(w.net.calls.sentBundles.length, 2, 'flat again, and still no entry in this process');
  assert.equal(skipped(live).LIVE_REDUCE_ONLY, 1);
});

// ---------------------------------------------------------------------------------------------------------------
// P1-2: a restart can continue the reduction (reduce-only start), the flatten outlives an expired exit, status follows
// ---------------------------------------------------------------------------------------------------------------

test('P1-2a: a restart below the gas floor with positions in the ledger comes up reduce-only and sells them (it used to exit 2)', async (t) => {
  const dir = temp(t);
  const w = world();
  w.net.setAccount(PAYER, { lamports: 750_000_000n }); // room for two 0.2 SOL buys above the 0.5 SOL floor
  const clock = { now: T0 + 20 };
  const feed = join(dir, 'feed.jsonl');
  const logs = [];
  writeFileSync(feed, line(launchFrame(0, T0, { mint: w.addMint('gas-1') })) + line(launchFrame(1, T0 + 2, { mint: w.addMint('gas-2') })));
  assert.equal(await armed(w, dir, clock, logs), 0, logs.join('\n'));
  assert.deepEqual(sides(w), ['BUY', 'BUY']);

  clock.now += 500;
  appendFileSync(feed, line(regressed(w, 'gas-regressed'))); // the book stops while both buys are still in flight
  assert.equal(await armed(w, dir, clock, logs), 1);
  w.landAll(); // both land: 750,000,000 - 2 x 202,179,280 = 345,641,440 lamports, below the floor
  w.net.setAccount(PAYER, { lamports: 345_641_440n }); // (the fake applies each buy's simulated post-state, not their sum)

  clock.now += 1_000;
  logs.length = 0;
  assert.equal(await armed(w, dir, clock, logs), 1, 'the restart is not refused: it stops on the same fault and keeps reducing');
  assert.match(logs.join('\n'), /ARMED REDUCE-ONLY START \(MEME_JITO_LIVE_ARMED=1\): restart:GAS_BELOW_FLOOR/);
  assert.deepEqual(sides(w), ['BUY', 'BUY', 'SELL', 'SELL'], 'both positions are being sold below the gas floor');
  w.landAll();
  assert.equal(await armed(w, dir, clock, logs), 1);
  assert.deepEqual(positions(dir).map((p) => p.status), ['CLOSED', 'CLOSED']);

  // Flat again: the same under-funded wallet is refused exactly as before (the rule needs inventory to exist).
  w.net.setAccount(PAYER, { lamports: 100_000_000n });
  logs.length = 0;
  assert.equal(await armed(w, dir, clock, logs), 2);
  assert.match(logs.join('\n'), /ARMED PREFLIGHT REFUSED.*GAS_BELOW_FLOOR/);
  assert.equal(w.net.calls.sentBundles.length, 4);
});

test('P1-2a: a reduce-only start exits under HALT, can never open anything, and is refused for any other preflight problem', async (t) => {
  const dir = temp(t);
  const w = world();
  const clock = { now: T0 };
  const build = (fetchImpl = w.fetch) => createMemeLiveRuntime({
    env: liveEnv(), stateDir: dir, limits: { maxConcurrent: 3, maxTipLamports: 20_000_000n }, fetchImpl, signerLockDir: join(dir, 'locks'),
    haltPaths: [join(dir, 'GLOBAL_HALT'), join(dir, 'HALT')], swapProvider: w.provider, nowFn: () => clock.now,
  });
  const held = w.addMint('halt-held');
  let live = await build();
  assert.equal(live.reduceOnlyStart, false);
  await live.onRecords([entryRecord(held, clock)]);
  w.landAll();
  await live.tick({ force: true });
  assert.deepEqual(live.ledger.list().map((p) => p.status), ['OPEN']);
  live.release();

  writeFileSync(join(dir, 'HALT'), '');
  // Halt plus anything else (here: the RPC cannot prove it is mainnet) is still a refusal, positions or not.
  const noGenesis = async (url, init) => (typeof init?.body === 'string' && init.body.includes('"getGenesisHash"') ? new Response('down', { status: 503 }) : w.fetch(url, init));
  await assert.rejects(() => build(noGenesis), (error) => error.code === 'ARMED_PREFLIGHT_REFUSED' && /HALTED/.test(error.message) && /GENESIS_UNREADABLE/.test(error.message));

  live = await build();
  t.after(() => live.release());
  assert.equal(live.reduceOnlyStart, true);
  assert.equal(live.reduceOnly(), 'restart:HALTED');
  await live.onRecords([entryRecord(w.addMint('halt-new'), clock)]);
  assert.equal(w.net.calls.sentBundles.length, 1, 'no entry in a reduce-only start');
  assert.equal(skipped(live).LIVE_REDUCE_ONLY, 1);
  // The book's own exit trigger for the held market still sells, under HALT.
  await live.onRecords([{ market: { chain: 'solana', venue: 'pump.fun', asset: held }, decision: { slot: 2, ms: clock.now, index: 0 }, actions: [], pendingExit: 'trailing_stop' }]);
  assert.deepEqual(sides(w), ['BUY', 'SELL']);
  w.landAll();
  await live.tick({ force: true });
  assert.deepEqual(live.ledger.list().map((p) => p.status), ['CLOSED']);

  // Lifting the halt does not re-open entries in this process: only a fresh start (full preflight) trades again.
  writeFileSync(join(dir, 'HALT.lifted'), '');
  (await import('node:fs')).rmSync(join(dir, 'HALT'));
  await live.onRecords([entryRecord(w.addMint('halt-lifted'), clock)]);
  assert.equal(w.net.calls.sentBundles.length, 2);
  live.release();

  // A halted start with a FLAT ledger is refused, as it always was.
  writeFileSync(join(dir, 'HALT'), '');
  await assert.rejects(() => build(), (error) => error.code === 'ARMED_PREFLIGHT_REFUSED' && /HALTED/.test(error.message));
});

test('P1-2a: a reduce-only start is a wind-down - the runner keeps managing the exits and ends with exit 3 once flat', async (t) => {
  const dir = temp(t);
  const w = world();
  const clock = { now: T0 + 20 };
  const logs = [];
  writeFileSync(join(dir, 'feed.jsonl'), line(launchFrame(0, T0, { mint: w.addMint('wind-down') })));
  assert.equal(await armed(w, dir, clock, logs), 0);
  w.landAll();
  assert.equal(await armed(w, dir, clock, logs), 0);
  assert.deepEqual(positions(dir).map((p) => p.status), ['OPEN']);

  writeFileSync(join(dir, 'HALT'), '');
  assert.equal(await armed(w, dir, clock, logs), 0, 'started reduce-only; the position is inside its holding time, so nothing to do yet');
  assert.match(logs.join('\n'), /ARMED REDUCE-ONLY START.*restart:HALTED/);
  assert.equal(status(dir).liveRisk.reduceOnly, 'restart:HALTED');
  assert.equal(w.net.calls.sentBundles.length, 1);
  clock.now += 601_000; // past the M1 maximum hold: the normal exit logic sells it
  assert.equal(await armed(w, dir, clock, logs), 0);
  assert.deepEqual(sides(w), ['BUY', 'SELL']);
  w.landAll();
  assert.equal(await armed(w, dir, clock, logs), 3, 'flat: the wind-down run ends (the supervisor reads exit 3 + HALT as BOT_HALTED, not a crash)');
  assert.deepEqual(positions(dir).map((p) => p.status), ['CLOSED']);
  assert.equal(await armed(w, dir, clock, logs), 2, 'and the next start is an ordinary halted start: refused');
});

test('P1-2b + P1-2c: the flatten outlives an unlanded exit (sees it expire, re-sends it) and then rewrites keeper_status.json', async (t) => {
  const dir = temp(t);
  const w = world();
  const clock = { now: T0 + 20 };
  const feed = join(dir, 'feed.jsonl');
  const logs = [];
  writeFileSync(feed, line(launchFrame(0, T0, { mint: w.addMint('dropped-exit') })));
  assert.equal(await armed(w, dir, clock, logs), 0);
  w.landAll();
  assert.equal(await armed(w, dir, clock, logs), 0);
  assert.equal(status(dir).live.positions.open, 1);

  // Exit #1 is sent and never lands. Only after 30 further reconciles (more than the 15 ticks the runner used to wait)
  // does its blockhash pass the finalized height; exit #2 then lands.
  let reconciles = 0;
  const fetchImpl = async (url, init) => {
    if (typeof init?.body === 'string' && init.body.includes('"getSignatureStatuses"') && w.net.calls.sentBundles.length >= 2) {
      reconciles += 1;
      if (reconciles === 30) {
        w.drop(w.net.calls.sentBundles[1].sigs[0]);
        Object.assign(w.net.state, { finalizedBlockHeight: w.net.state.lastValidBlockHeight + 1n, blockHeight: w.net.state.blockHeight + 200n,
          lastValidBlockHeight: w.net.state.lastValidBlockHeight + 350n, blockhash: S.solanaSignerFromSeed(Buffer.alloc(32, 7)).publicKey });
        clock.now += 90_000;
      }
      if (w.net.calls.sentBundles.length === 3) w.landAll();
    }
    return w.fetch(url, init);
  };
  clock.now += 1_000;
  appendFileSync(feed, line(regressed(w, 'dropped-regressed')));
  assert.equal(await armed(w, dir, clock, logs, { fetchImpl, flattenAttempts: undefined, flattenMaxMs: 30_000 }), 1);
  assert.deepEqual(sides(w), ['BUY', 'SELL', 'SELL'], 'one exit, seen expired, one re-send: all inside one run');
  assert.ok(reconciles >= 30);
  assert.deepEqual(positions(dir).map((p) => [p.status, p.exitSeq]), [['CLOSED', 2]]);

  const after = status(dir);
  assert.deepEqual(after.live.positions, { open: 0, pendingEntry: 0, pendingExit: 0, closed: 1, abandoned: 0 }, 'the status shows the ledger, flat');
  assert.equal(after.live.journal.pending, 0);
  assert.match(after.runnerStopped, /Runner frame timestamp regressed/);
  assert.equal(after.gasObservedAtMs, clock.now, 'and a fresh gas reading');
  assert.equal(after.liveRisk.blocked, 'LIVE_REDUCE_ONLY');
});

test('P1-2b: the flatten is bounded (FLATTEN_MAX_MS = the supervisor crash window), never re-sends an exit in flight, exits 1', async (t) => {
  assert.equal(FLATTEN_MAX_MS, 300_000);
  assert.ok(FLATTEN_MAX_MS >= SUPERVISOR_DEFAULTS.crashWindowMs, 'a runner still holding exits at most once per crash window: never 5 times in it');
  const dir = temp(t);
  const w = world();
  const clock = { now: T0 + 20 };
  const feed = join(dir, 'feed.jsonl');
  const logs = [];
  writeFileSync(feed, line(launchFrame(0, T0, { mint: w.addMint('stuck-exit') })));
  assert.equal(await armed(w, dir, clock, logs), 0);
  w.landAll();
  assert.equal(await armed(w, dir, clock, logs), 0);
  appendFileSync(feed, line(regressed(w, 'stuck-regressed')));
  const started = performance.now();
  assert.equal(await armed(w, dir, clock, logs, { flattenAttempts: undefined, flattenMaxMs: 150 }), 1, 'the exit never lands or expires: stop at the bound');
  assert.ok(performance.now() - started >= 150, 'it kept reducing for the whole bound');
  assert.deepEqual(sides(w), ['BUY', 'SELL'], 'the in-flight exit was looked up every tick, never sent twice');
  assert.deepEqual(positions(dir).map((p) => p.status), ['PENDING_EXIT']);
  assert.equal(status(dir).live.positions.pendingExit, 1, 'the status says it is not flat');
});

// ---------------------------------------------------------------------------------------------------------------
// P1-3: one market's bad data is a shield verdict on that market, never a stop of the whole runner
// ---------------------------------------------------------------------------------------------------------------

test('P1-3: an unrelated token with adversarial on-chain data cannot stop the runner or force a sale of a held position', async (t) => {
  for (const [name, events] of Object.entries(POISON)) {
    const dir = temp(t);
    const w = world();
    const clock = { now: T0 + 20 };
    const feed = join(dir, 'feed.jsonl');
    const logs = [];
    writeFileSync(feed, line(launchFrame(0, T0, { mint: w.addMint('good-' + name) })));
    assert.equal(await armed(w, dir, clock, logs), 0, logs.join('\n'));
    w.landAll();
    assert.equal(await armed(w, dir, clock, logs), 0);

    const junk = w.addMint('junk-' + name);
    clock.now += 1_010;
    appendFileSync(feed, line(launchFrame(1, T0 + 1_000, { mint: junk, events })));
    assert.equal(await armed(w, dir, clock, logs), 0, name + ': not a stop');
    assert.deepEqual(sides(w), ['BUY'], name + ': the good position was not sold');
    assert.deepEqual(positions(dir).map((p) => [p.status, p.exitRequested]), [['OPEN', null]]);
    const row = tape(dir).at(-1);
    assert.deepEqual([row.market.asset, row.shield.flags, row.actions], [junk, ['frame_anomaly'], []], name + ': consumed as a verdict on the junk market');

    // The cursor moved on: a clean launch behind the junk frame is still bought, and the junk market stays blocked even
    // when its next frame looks clean.
    clock.now += 1_000;
    appendFileSync(feed, line(launchFrame(2, T0 + 2_000, { mint: w.addMint('next-' + name) })) + line({ ...launchFrame(1, T0 + 2_005, { mint: junk }), decision: { slot: 1101, ms: T0 + 2_015, index: 0 } }));
    assert.equal(await armed(w, dir, clock, logs), 0);
    assert.deepEqual(sides(w), ['BUY', 'BUY'], name + ': the next clean launch is bought');
    assert.deepEqual(tape(dir).at(-1).actions.map((a) => [a.kind, a.reason]), [['entry_blocked', 'risk']], name + ': the junk market is latched');
    assert.equal(status(dir).anomalousMarkets, 1);
  }
});

test('P1-3 (round 2): bad data in a HELD market latches its entries but never forces the held position out', async (t) => {
  const dir = temp(t);
  const w = world();
  const clock = { now: T0 + 20 };
  const feed = join(dir, 'feed.jsonl');
  const logs = [];
  const [held, other] = [w.addMint('anomaly-held'), w.addMint('anomaly-other')];
  writeFileSync(feed, line(launchFrame(0, T0, { mint: held })) + line(launchFrame(1, T0 + 2, { mint: other })));
  assert.equal(await armed(w, dir, clock, logs), 0);
  w.landAll();
  assert.equal(await armed(w, dir, clock, logs), 0);
  clock.now += 1_000;
  appendFileSync(feed, line({ ...launchFrame(0, T0, { mint: held, events: POISON['holder balances above supply'] }), decision: { slot: 1002, ms: T0 + 1_000, index: 0 } }));
  assert.equal(await armed(w, dir, clock, logs), 0);
  assert.deepEqual(sides(w), ['BUY', 'BUY'], 'no sale was forced');
  assert.deepEqual(positions(dir).map((p) => [p.mint === held, p.status, p.exitRequested?.reason ?? null]).sort(), [[false, 'OPEN', null], [true, 'OPEN', null]]);
  assert.deepEqual([tape(dir).at(-1).shield.flags, tape(dir).at(-1).pendingExit], [['frame_anomaly'], null]);
});

test('P1-3 (round 2): the shadow book rolls a half-decided frame back and latches the market; its position exits only on a real trigger', async (t) => {
  const dir = temp(t);
  const feed = join(dir, 'feed.jsonl');
  const [decision, fill, , close] = sampleFrames();
  const at = (slot, ms, index = 0) => ({ slot, ms: 1_800_000_000_000 + ms, index });
  // Valid for the shield (its latest holder frame is fine) but not for the exit ladder, which reads the OLDER holder frame
  // before the sale: the error surfaces after the book has already started to change.
  const late = { ...decision, decision: at(102, 800), events: [...decision.events,
    { kind: 'holders', ref: 'holders-old', at: at(101, 500), balances: [['whale', '2000000000']] },
    { kind: 'sell', ref: 'sell-mid', at: at(101, 600), seller: 'someone', quantity: 1 },
    { kind: 'holders', ref: 'holders-new', at: at(102, 700), balances: [['whale', '1']] }] };
  writeFileSync(feed, [decision, fill, late].map(line).join(''));
  const st = await runOnce({ stateDir: dir, feedPath: feed, env: ENV0 });
  assert.deepEqual([st.sequence, st.openCount, st.anomalousMarkets], [3, 1, 1]);
  assert.deepEqual([tape(dir)[2].shield.flags, tape(dir)[2].anomaly, tape(dir)[2].pendingExit], [['frame_anomaly'], 'Holder balances exceed supply', null]);
  const row = Object.values(readState(join(dir, 'checkpoint.json')).book.markets)[0];
  assert.deepEqual([row.anomaly, row.position.exitReason ?? null, row.last.ms], ['Holder balances exceed supply', null, late.decision.ms], 'consumed once, not mistaken for a duplicate; no exit forced');

  appendFileSync(feed, line(close));
  assert.equal((await runOnce({ stateDir: dir, feedPath: feed, env: ENV0 })).openCount, 0);
  const exits = tape(dir)[3].actions.filter((a) => a.kind === 'exit_fill');
  assert.equal(exits.length, 1, 'the next decidable frame still runs the real exit ladder');
  assert.notEqual(exits[0].reason, 'shield_anomaly');
  assert.equal(exits[0].closed, true);

  // The stops that remain are about our own state and the feed's order, and they still stop.
  appendFileSync(feed, line({ ...close, decision: at(90, 100) }));
  await assert.rejects(() => runOnce({ stateDir: dir, feedPath: feed, env: ENV0 }), /Runner frame timestamp regressed/);
});

test('P1-3: the bus session consumes an anomalous frame and keeps deciding; a frame with no usable market or stamp is recorded without a latch', (t) => {
  const session = createMemeBusSession({ stateDir: temp(t), env: ENV0, flushIntervalMs: 60_000 });
  const junk = session.push(1, jsonExact(launchFrame(0, T0, { mint: 'bus-junk', events: POISON['holder balances above supply'] })));
  assert.deepEqual([junk.accepted, junk.record.shield.flags, junk.record.anomaly], [true, ['frame_anomaly'], 'Holder balances exceed supply']);
  const nameless = session.push(2, jsonExact({ ...launchFrame(1, T0 + 5, { mint: 'bus-nameless' }), launch: { kind: 'launch', chain: 'solana', venue: 'not-a-launchpad' } }));
  assert.deepEqual([nameless.record.market, nameless.record.pendingExit, nameless.record.actions], [null, null, []]);
  const unstamped = session.push(3, jsonExact({ ...launchFrame(2, T0 + 6, { mint: 'bus-unstamped' }), decision: { slot: 'soon' } }));
  assert.deepEqual([unstamped.record.decision, unstamped.record.shield.flags], [null, ['frame_anomaly']]);
  const clean = session.push(4, jsonExact(launchFrame(3, T0 + 10, { mint: 'bus-clean' })));
  assert.ok(clean.record.actions.some((a) => a.kind === 'entry_intent'), 'a clean launch after three bad frames still enters');
  // Hard Line 5 holds without a stop: a frame naming a blocked program is never decided, and its market never traded.
  const drift = launchFrame(4, T0 + 20, { mint: 'bus-hl5' });
  const blocked = session.push(5, jsonExact({ ...drift, launch: { provider: 'yellowstone', event: drift.launch, update: { transaction: { programs: ['DriftV2'] } } } }));
  assert.deepEqual([blocked.record.market.asset, blocked.record.actions, blocked.record.shield.flags], ['bus-hl5', [], ['frame_anomaly']]);
  assert.match(blocked.record.anomaly, /drift/i);
  const later = session.push(6, jsonExact({ ...drift, decision: { slot: 1401, ms: T0 + 40, index: 0 } }));
  assert.deepEqual(later.record.actions.map((a) => [a.kind, a.reason]), [['entry_blocked', 'risk']], 'the market stays latched when its next frame is clean');
  const closed = session.close();
  assert.deepEqual([closed.busSeq, closed.sequence, closed.anomalousMarkets], [6, 6, 2]);
});

// ---------------------------------------------------------------------------------------------------------------
// P2
// ---------------------------------------------------------------------------------------------------------------

test('P2-1: an in-flight buy reserves the same worst case as a new one (stake + tip + fee + rent allowance)', async (t) => {
  const clock = { now: T0 };
  const attempt = async (cap) => {
    const w = world();
    const live = await runtime(t, w, { dir: temp(t), clock, limits: { dailyLossCap: cap, rollingLossCap: cap } });
    await live.onRecords([entryRecord(w.addMint('reserve-a'), clock), entryRecord(w.addMint('reserve-b'), clock)]);
    return { sent: w.net.calls.sentBundles.length, skipped: skipped(live) };
  };
  // Each buy may spend 200,000,000 + 115,000 tip + 25,000 fee + 3,000,000 rent = 203,140,000 lamports.
  const short = await attempt(404_000_000n);
  assert.equal(short.sent, 1, 'two buys could spend 406,280,000: the second is refused (both used to go)');
  assert.equal(short.skipped.LIVE_DAILY_RESERVE_CAP, 1);
  assert.equal((await attempt(2n * (STAKE + 3_140_000n) - 1n)).sent, 1, 'one lamport short');
  assert.equal((await attempt(2n * (STAKE + 3_140_000n))).sent, 2, 'exactly covered: both go');
});

test('P2-2: the exported gates carry the rules tick() has - an empty screener snapshot fails closed, a 24 h freshness window is refused', () => {
  const frame = launchFrame(0, T0, { mint: 'gate-mint' });
  const wrap = (value) => normalizeEventFrame({ provider: 'relay', event: value });
  const view = { ...frame, launch: wrap(frame.launch), decision: stamp(frame.decision), events: frame.events.map(wrap) };
  const nowMs = frame.decision.ms;
  const [h1, h2] = [{ ...frame.h1H2.h1, nowMs }, { ...frame.h1H2.h2, nowMs }];
  const snipe = (extra) => evaluateMemeCandidateWithH1H2Shield({ h1, h2, env: ENV0, ...extra }).snipeAllowed;

  assert.equal(Shield.fastShieldGate(view).allowed, true, 'control: no snapshot key at all skips the bitmask (documented)');
  assert.equal(snipe({ candidate: view }), true);
  for (const empty of [null, false, 0, '']) {
    assert.deepEqual(Shield.fastShieldGate({ ...view, shieldSnapshot: empty }).bitmask.flags, ['INVALID_INPUT'], JSON.stringify(empty));
    assert.equal(Shield.fastShieldGate(view, { shieldSnapshot: empty }).allowed, false);
    assert.equal(snipe({ candidate: { ...view, shieldSnapshot: empty } }), false);
    assert.equal(snipe({ candidate: view, shieldSnapshot: empty }), false);
  }

  const twoHoursOld = { observedMs: nowMs - 7_200_000, previousMs: nowMs - 7_260_000 };
  for (const widened of [{ maxAgeMs: 86_400_000 }, { max_age_ms: 86_400_000 }]) {
    assert.deepEqual(scoreH1WashVolume({ ...h1, ...twoHoursOld, ...widened }, { env: ENV0 }).reasons, ['STALE_OBSERVATION']);
    assert.deepEqual(scoreH2BundlerOverhang({ ...h2, ...twoHoursOld, ...widened }, { env: ENV0 }).reasons, ['STALE_OBSERVATION']);
    assert.equal(snipe({ h1: { ...h1, ...twoHoursOld, ...widened } }), false);
    assert.equal(snipe({ h1: { ...h1, ...widened }, h2: { ...h2, ...widened } }), true, 'a fresh observation is still clean');
  }
  assert.equal(scoreH1WashVolume({ ...h1, observedMs: nowMs - 5_000, maxAgeMs: 1_000 }, { env: ENV0 }).snipeAllowed, false, 'tightening still applies');
});

test('P2-3: a buy never tips a live floor older than 60 s - after hours of failed refreshes it tips the static floor, like an exit', async (t) => {
  const w = world();
  const clock = { now: T0 };
  // One congested answer (P50 = 0.02 SOL), then the tip-floor endpoint fails for good.
  const fetchImpl = async (url, init) => {
    if (!String(url).includes('tip_floor')) return w.fetch(url, init);
    return clock.now === T0 ? new Response('[{"landed_tips_50th_percentile":0.02}]', { status: 200 }) : new Response('unavailable', { status: 503 });
  };
  const live = await createMemeLiveRuntime({
    env: liveEnv(), stateDir: temp(t), limits: { maxConcurrent: 3, maxTipLamports: 20_000_000n }, fetchImpl,
    signerLockDir: join(temp(t), 'locks'), haltPaths: [], swapProvider: w.provider, nowFn: () => clock.now,
  });
  t.after(() => live.release());
  await live.onRecords([entryRecord(w.addMint('tip-fresh'), clock)]);
  clock.now += 30_000;
  await live.onRecords([entryRecord(w.addMint('tip-30s'), clock)]);
  clock.now += 6 * 3_600_000;
  await live.onRecords([entryRecord(w.addMint('tip-6h'), clock)]);
  assert.deepEqual([tipOf(w, 0), tipOf(w, 1), tipOf(w, 2)], [20_000_000n, 20_000_000n, 11_500n], 'fresh floor, 30 s old floor, 6 h old floor');
  assert.equal(live.statusFields().live.currentTipLamports, '11500');
});

test('P2-4: the decision age is checked at the true last step - a snipe that goes stale during simulation is never sent', async (t) => {
  const clock = { now: T0 };
  const w = world({ onSimulate: () => { clock.now += 3_500; } }); // the simulation round trip takes 3.5 s
  const live = await runtime(t, w, { dir: temp(t), clock });
  await live.onRecords([entryRecord(w.addMint('slow-sim'), clock, { strategy: 'M2', ageMs: 10 })]);
  assert.equal(rpcCalls(w, 'simulateTransaction'), 1, 'fresh when it was signed, so it was simulated');
  assert.equal(w.net.calls.sentBundles.length, 0, 'a 3,510 ms old M2 snipe (limit 1,000 ms) is not sent');
  assert.equal(live.journal.list().length, 0, 'nor journaled');
  assert.match(refusals(live), /"stage":"guard","reason":"LIVE_DECISION_STALE"/);
  w.tune.onSimulate = null;
  await live.onRecords([entryRecord(w.addMint('fast-sim'), clock, { strategy: 'M2', ageMs: 10 })]);
  assert.deepEqual(sides(w), ['BUY'], 'control: a prompt simulation still buys');
});

test('review note: a quote whose minimum out is zero units is refused even when our own bound rounds to zero', async (t) => {
  const clock = { now: T0 };
  const w = world({ out: () => 1n, minOut: () => 0n });
  const live = await runtime(t, w, { dir: temp(t), clock });
  await live.onRecords([entryRecord(w.addMint('zero-min-out'), clock)]);
  assert.equal(w.net.calls.sentBundles.length, 0);
  assert.match(refusals(live), /QUOTE_MIN_OUT_BELOW_SLIPPAGE_BOUND/);
});

test('P1-2a: bus mode ends a reduce-only start the same way (exit 3 once flat)', async (t) => {
  const net = await import('node:net');
  const server = net.createServer((socket) => socket.on('error', () => {}));
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  t.after(() => new Promise((resolve) => server.close(resolve)));
  const logs = [];
  const fake = { reduceOnlyStart: true, reduceOnly: () => 'restart:HALTED', ledger: { open: () => [] }, start() {}, release() {},
    tick: async () => null, idle: async () => null, enqueue() {}, statusFields: () => ({}) };
  const signals = new EventEmitter();
  const giveUp = setTimeout(() => signals.emit('SIGTERM'), 5_000); // a runner that never winds down fails here instead of hanging
  const code = await main(['--state-dir', temp(t), '--bus-port', String(server.address().port)], {
    env: liveEnv({ MEME_JITO_LIVE_ARMED: '1' }), log: (row) => logs.push(row), signals, deps: { createRuntime: async () => fake },
  });
  clearTimeout(giveUp);
  assert.equal(code, 3, logs.join('\n'));
});
