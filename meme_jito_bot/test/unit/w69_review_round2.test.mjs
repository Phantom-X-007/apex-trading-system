// W69 (lane-b) fix round 2 on PR #734: the cross-vendor review of 0022b55b reproduced two P1 and two P2 in the bot
// folder. Every test here failed on 0022b55b (merged with feat/agent-desk) and pins one of them. Fake network only;
// throwaway keypair from a fixed seed; nothing is armed outside the fake world; no wall-clock assertions.
import assert from 'node:assert/strict';
import { appendFileSync, readFileSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import test from 'node:test';

import { isNoopShieldEvent, isNoopTokenMove } from '../../fast_shield.mjs';
import { MAX_FRAME_BYTES, createMemeBusSession, connectMemeBus, main } from '../../meme_jito_runner.mjs';
import { jsonExact } from '../../meme_rpc_jito.mjs';
import * as S from '../../../sol_jito_bot/sol_live_tx_signer.mjs';
import * as F from '../../../sol_jito_bot/test/helpers/fake_solana_network.mjs';
import { EventEmitter } from 'node:events';
import { PAYER, entryRecord, launchFrame, liveEnv, runtime, temp, world } from './w69_live_world.mjs';

const T0 = 1_900_000_000_000;
const ENV0 = { MEME_JITO_LIVE_ARMED: '0' };
const line = (frame) => jsonExact(frame) + '\n';
const sides = (w) => w.net.calls.sentBundles.map((bundle) => {
  const m = S.verifySignedV0Transaction(bundle.txs[0]).message;
  const swap = m.compiledInstructions.find((ix) => m.staticAccountKeys[ix.programIdIndex] === S.PUMP_FUN_PROGRAM_ID);
  return swap.data.subarray(0, 8).equals(S.anchorDiscriminator('buy')) ? 'BUY' : 'SELL';
});
const positions = (dir) => Object.values(JSON.parse(readFileSync(join(dir, 'live_positions.json'), 'utf8')).positions);
const tape = (dir) => readFileSync(join(dir, 'tape.jsonl'), 'utf8').trim().split('\n').map((row) => JSON.parse(row));
const status = (dir) => JSON.parse(readFileSync(join(dir, 'keeper_status.json'), 'utf8'));
const armed = (w, dir, clock, logs, deps = {}) => main(['--once', '--state-dir', dir], {
  env: liveEnv({ MEME_JITO_LIVE_ARMED: '1' }), log: (row) => logs.push(row),
  deps: { fetchImpl: w.fetch, signerLockDir: join(dir, 'locks'), haltPaths: [join(dir, 'HALT')], swapProvider: w.provider,
    nowFn: () => clock.now, flattenAttempts: 2, flattenWaitMs: 1, ...deps },
});
const at = (slot, ms, index = 0) => ({ slot, ms: T0 + ms, index });
const quote = (slot, ms, askLamports, bidLamports) => ({
  ref: `q-${slot}`, at: at(slot, ms), askLamports: String(askLamports), bidLamports: String(bidLamports), priceUnits: '1',
  lotUnits: '1', askDepthUnits: '1000000000', bidDepthUnits: '1000000000', feeBps: '30', networkFeeLamports: '5000', tipLamports: '1000',
});
/** Two clean launches bought and landed through the armed file-feed runner: both positions OPEN. */
async function twoHeld(t, labels) {
  const dir = temp(t);
  const w = world();
  const clock = { now: T0 + 20 };
  const feed = join(dir, 'feed.jsonl');
  const logs = [];
  const [held, other] = labels.map((label) => w.addMint(label));
  writeFileSync(feed, line(launchFrame(0, T0, { mint: held })) + line(launchFrame(1, T0 + 2, { mint: other })));
  assert.equal(await armed(w, dir, clock, logs), 0, logs.join('\n'));
  w.landAll();
  assert.equal(await armed(w, dir, clock, logs), 0);
  assert.deepEqual(positions(dir).map((p) => p.status), ['OPEN', 'OPEN']);
  return { dir, w, clock, feed, logs, held, other };
}

// ---------------------------------------------------------------------------------------------------------------
// R2 P1-1: a $0.001 no-op event can never force the exit of a held position; an anomaly only blocks entries
// ---------------------------------------------------------------------------------------------------------------

const NOOPS = {
  'self-funding edge (1 lamport, A -> A)': { kind: 'funding', ref: 'atk-self-fund', sender: 'attackerWallet111', recipient: 'attackerWallet111' },
  'zero-quantity SPL transfer': { kind: 'transfer', ref: 'atk-zero-xfer', sender: 'attackerWallet111', recipient: 'attackerWallet222', quantity: '0' },
  'self token transfer': { kind: 'transfer', ref: 'atk-self-xfer', sender: 'attackerWallet111', recipient: 'attackerWallet111', quantity: '5' },
};

test('R2 P1-1: no-op events on a HELD market are ignored by the anomaly detector: no forced sale, no latch', async (t) => {
  for (const [name, event] of Object.entries(NOOPS)) {
    const { dir, w, clock, feed, logs, held } = await twoHeld(t, ['noop-held-' + name, 'noop-other-' + name]);
    let exitSlippage = null;
    const quoteFn = w.provider.quote.bind(w.provider);
    w.provider.quote = async (args) => {
      if (args.outputMint === S.WSOL_MINT) exitSlippage = args.slippageBps;
      return quoteFn(args);
    };
    clock.now += 1_000;
    appendFileSync(feed, line({ ...launchFrame(0, T0, { mint: held, events: [{ ...event, at: at(1002, 900, 1) }] }), decision: at(1002, 1_000) }));
    assert.equal(await armed(w, dir, clock, logs), 0, name);
    assert.deepEqual(sides(w), ['BUY', 'BUY'], name + ': nothing was sold');
    assert.equal(exitSlippage, null, name + ': no exit was even quoted');
    assert.deepEqual(positions(dir).map((p) => [p.status, p.exitRequested]), [['OPEN', null], ['OPEN', null]], name);
    const row = tape(dir).at(-1);
    assert.equal(row.market.asset, held);
    assert.ok(!row.shield.flags.includes('frame_anomaly'), name + ': decided as a normal frame, not quarantined');
    assert.equal(row.pendingExit, null);
    assert.equal(status(dir).anomalousMarkets, 0, name + ': the market is not latched');
  }
});

test('R2 P1-1: the no-op predicates match only moves that move nothing', () => {
  assert.equal(isNoopShieldEvent(NOOPS['self-funding edge (1 lamport, A -> A)']), true);
  assert.equal(isNoopShieldEvent(NOOPS['zero-quantity SPL transfer']), true);
  assert.equal(isNoopShieldEvent({ ...NOOPS['zero-quantity SPL transfer'], quantity: 0 }), true);
  assert.equal(isNoopShieldEvent(NOOPS['self token transfer']), true);
  assert.equal(isNoopShieldEvent({ kind: 'funding', ref: 'f', sender: 'a', recipient: 'b' }), false, 'a real funding edge counts');
  assert.equal(isNoopShieldEvent({ kind: 'transfer', ref: 't', sender: 'a', recipient: 'b', quantity: '1' }), false, 'a real transfer counts');
  assert.equal(isNoopShieldEvent({ kind: 'transfer', ref: 't', sender: 'a', recipient: 'b', quantity: '-1' }), false, 'malformed is still validated');
  assert.equal(isNoopShieldEvent({ kind: 'buy', ref: 'b', buyer: 'a', quantity: '0' }), false, 'only transfers and funding edges');
  assert.equal(isNoopTokenMove({ sender: 'a', recipient: 'b', quantity: '0' }), true);
  assert.equal(isNoopTokenMove({ sender: 'a', recipient: 'b', quantity: 'x' }), false);
});

test('R2 P1-1: a real anomaly on a HELD market blocks entries only; the stop-loss still exits it (live)', async (t) => {
  const dir = temp(t);
  const w = world();
  const clock = { now: T0 + 20 };
  const feed = join(dir, 'feed.jsonl');
  const logs = [];
  const mint = w.addMint('anomaly-then-stop');
  const f0 = launchFrame(0, T0, { mint });
  writeFileSync(feed, line(f0));
  assert.equal(await armed(w, dir, clock, logs), 0, logs.join('\n'));
  w.landAll();
  clock.now += 400;
  appendFileSync(feed, line({ ...f0, decision: at(1001, 400), quote: quote(1001, 400, 100, 99) })); // shadow fill at 100
  assert.equal(await armed(w, dir, clock, logs), 0);
  assert.deepEqual(positions(dir).map((p) => p.status), ['OPEN']);

  // Holder balances above supply: undecidable content, so the frame is quarantined and the market latched.
  clock.now += 400;
  appendFileSync(feed, line({ ...launchFrame(0, T0, { mint, events: [{ kind: 'holders', ref: 'bad-holders', balances: [['whale', '2000000000000000']] }] }),
    decision: at(1002, 800) }));
  assert.equal(await armed(w, dir, clock, logs), 0);
  assert.deepEqual([tape(dir).at(-1).shield.flags, tape(dir).at(-1).pendingExit], [['frame_anomaly'], null]);
  assert.deepEqual(sides(w), ['BUY'], 'the anomaly alone forced no sale');
  assert.deepEqual(positions(dir).map((p) => [p.status, p.exitRequested]), [['OPEN', null]]);
  assert.equal(status(dir).anomalousMarkets, 1);

  // The next decidable frame marks 60 against a 100 fill: the trailing stop (<= 65% of peak) still fires.
  clock.now += 400;
  appendFileSync(feed, line({ ...f0, decision: at(1003, 1_200), quote: quote(1003, 1_200, 61, 60) }));
  assert.equal(await armed(w, dir, clock, logs), 0);
  assert.deepEqual(sides(w), ['BUY', 'SELL'], 'the real exit trigger sold it');
  assert.deepEqual(positions(dir).map((p) => [p.status, p.exitRequested?.reason]), [['PENDING_EXIT', 'trailing_stop']]);
  w.landAll();
  clock.now += 1_000;
  assert.equal(await armed(w, dir, clock, logs), 0);
  assert.deepEqual(positions(dir).map((p) => p.status), ['CLOSED']);
});

// ---------------------------------------------------------------------------------------------------------------
// R2 P1-2: an oversized frame is dropped and counted, never a stop, never a flatten
// ---------------------------------------------------------------------------------------------------------------

/** A junk launch whose single holders observation makes the JSON line about `bytes` long. */
function hugeFrame(w, label, i, ms, bytes) {
  const base = launchFrame(i, T0 + ms, { mint: w.addMint(label) });
  const balances = [];
  for (let k = 0; k * 40 < bytes; k++) balances.push([`holder_wallet_pubkey_pad_${String(k).padStart(12, '0')}`, '1']);
  return { ...base, events: [...base.events, { kind: 'holders', ref: 'huge-holders', at: at(1000 + i * 100, ms, 5), balances }] };
}

test('R2 P1-2: a >1 MiB frame on the file feed is dropped and counted; the held positions are untouched and the next frame is decided', async (t) => {
  const { dir, w, clock, feed, logs } = await twoHeld(t, ['huge-good-1', 'huge-good-2']);
  clock.now += 1_000;
  const huge = line(hugeFrame(w, 'huge-junk', 2, 1_000, 2.5 * MAX_FRAME_BYTES)); // spans three read windows
  assert.ok(Buffer.byteLength(huge) > 2 * MAX_FRAME_BYTES);
  const next = w.addMint('after-huge');
  appendFileSync(feed, huge + line(launchFrame(3, T0 + 1_005, { mint: next })));
  for (let run = 0; run < 4; run++) assert.equal(await armed(w, dir, clock, logs), 0, logs.filter((l) => /stopped/.test(l)).join('\n'));
  assert.ok(!logs.some((l) => /runner stopped/.test(l)), 'never a stop');
  assert.deepEqual(sides(w), ['BUY', 'BUY', 'BUY'], 'no flatten; the clean launch behind the junk frame was bought');
  assert.deepEqual(positions(dir).map((p) => [p.status, p.exitRequested]).slice(0, 2), [['OPEN', null], ['OPEN', null]]);
  assert.equal(status(dir).oversizedFramesDropped, 1, 'counted once although it spanned several reads');
  assert.equal(status(dir).liveRisk.reduceOnly, null);
});

test('R2 P1-2: the bus session drops and counts an oversized frame and an oversized envelope, and keeps deciding', async (t) => {
  const w = world();
  const session = createMemeBusSession({ stateDir: temp(t), env: ENV0, flushIntervalMs: 60_000 });
  const big = jsonExact(hugeFrame(w, 'bus-huge', 0, 0, 1.2 * MAX_FRAME_BYTES));
  assert.deepEqual(session.push(1, big), { accepted: false, duplicate: false, oversized: true, record: null });
  const clean = session.push(2, jsonExact(launchFrame(1, T0 + 5, { mint: 'bus-after-huge' })));
  assert.ok(clean.record.actions.some((a) => a.kind === 'entry_intent'));

  // Through the bus client: an envelope far above the in-memory cap, streamed in pieces, then a clean frame.
  const socket = new EventEmitter();
  socket.setEncoding = () => {};
  socket.destroy = () => socket.emit('close');
  const done = connectMemeBus(session, { port: 9999, connectImpl: () => socket });
  const envelope = JSON.stringify({ seq: 3, topic: 'meme_frame', line: jsonExact(hugeFrame(w, 'bus-huge-2', 2, 10, 5 * MAX_FRAME_BYTES)) });
  for (let i = 0; i < envelope.length; i += 1_000_000) socket.emit('data', envelope.slice(i, i + 1_000_000));
  socket.emit('data', '\n' + JSON.stringify({ seq: 4, topic: 'meme_frame', line: jsonExact(launchFrame(3, T0 + 20, { mint: 'bus-after-envelope' })) }) + '\n');
  socket.emit('close');
  await done; // resolves: never a stop
  const st = session.close();
  assert.deepEqual([st.bus.oversizedDropped, st.bus.rejected, st.busSeq, st.oversizedFramesDropped], [2, 0, 4, 2]);
});

// ---------------------------------------------------------------------------------------------------------------
// R2 P2-1: a phantom OPEN record (tokens already gone on chain) is closed from the finalized balance
// ---------------------------------------------------------------------------------------------------------------

async function heldThenEmptied(t, label) {
  const dir = temp(t);
  const w = world();
  const clock = { now: T0 };
  const mint = w.addMint(label);
  const live = await runtime(null, w, { dir, clock });
  await live.onRecords([entryRecord(mint, clock)]);
  w.landAll();
  await live.tick({ force: true });
  assert.equal(live.ledger.open().length, 1);
  live.release();
  // Sold outside this process: the token account is still there, holding nothing.
  w.net.setAccount(w.ataOf(mint), { lamports: 2_039_280n, owner: S.SPL_TOKEN_PROGRAM_ID, data: F.tokenAccountData({ mint, owner: PAYER, amount: 0n }) });
  return { dir, w, clock, mint };
}

test('R2 P2-1: a reduce-only start whose only OPEN record holds nothing on chain closes it and exits 3', async (t) => {
  const { dir, w, clock } = await heldThenEmptied(t, 'phantom-ro');
  writeFileSync(join(dir, 'HALT'), '');
  const logs = [];
  assert.equal(await armed(w, dir, clock, logs), 3, logs.join('\n'));
  assert.ok(logs.some((l) => /REDUCE-ONLY START/.test(l)));
  assert.deepEqual(positions(dir).map((p) => [p.status, p.closedBy, p.heldUnits]), [['CLOSED', 'onchain_balance_zero', '0']]);
  assert.deepEqual(sides(w), ['BUY'], 'no sale of nothing was attempted');
});

test('R2 P2-1: an exit that finds nothing to sell closes a phantom record on the next tick (not reduce-only)', async (t) => {
  const { dir, w, clock } = await heldThenEmptied(t, 'phantom-hold');
  const live = await runtime(t, w, { dir, clock });
  clock.now += 700_000; // past the M1 max hold: an exit is requested and finds nothing to sell
  await live.tick({ force: true });
  assert.equal(live.statusFields().live.lastRefusals[0].reason, 'EXIT_NOTHING_TO_SELL');
  await live.tick({ force: true });
  assert.deepEqual(positions(dir).map((p) => [p.status, p.closedBy]), [['CLOSED', 'onchain_balance_zero']]);
  assert.equal(live.statusFields().live.stats.phantomClosed, 1);
  await live.tick({ force: true });
  assert.equal(live.statusFields().live.stats.refused, 1, 'never retried once closed');
});

test('R2 P2-1: an unreadable or non-zero balance never closes the record', async (t) => {
  const { dir, w, clock } = await heldThenEmptied(t, 'phantom-unreadable');
  writeFileSync(join(dir, 'HALT'), '');
  const failFinalized = async (url, init) => {
    if (typeof init?.body === 'string' && init.body.includes('getMultipleAccounts') && init.body.includes('"finalized"')) {
      return new Response('{"jsonrpc":"2.0","id":1,"error":{"code":-32000,"message":"unavailable"}}', { status: 200 });
    }
    return w.fetch(url, init);
  };
  const logs = [];
  assert.equal(await armed(w, dir, clock, logs, { fetchImpl: failFinalized }), 0, 'unreadable: stays up, still holding');
  assert.deepEqual(positions(dir).map((p) => p.status), ['OPEN']);

  const real = await heldThenEmptied(t, 'phantom-nonzero');
  real.w.net.setAccount(real.w.ataOf(real.mint), { lamports: 2_039_280n, owner: S.SPL_TOKEN_PROGRAM_ID, data: F.tokenAccountData({ mint: real.mint, owner: PAYER, amount: 7n }) });
  writeFileSync(join(real.dir, 'HALT'), '');
  assert.equal(await armed(real.w, real.dir, real.clock, logs), 0);
  assert.deepEqual(positions(real.dir).map((p) => p.status), ['OPEN']);
});

// ---------------------------------------------------------------------------------------------------------------
// R2 P2-2: the bus session latches reduce-only synchronously on its own failure path
// ---------------------------------------------------------------------------------------------------------------

test('R2 P2-2: push() latches the live executor reduce-only before its error leaves; queued entries are discarded', async (t) => {
  const dir = temp(t);
  const w = world();
  const clock = { now: T0 + 20 };
  const live = await runtime(t, w, { dir, clock });
  const session = createMemeBusSession({ stateDir: dir, env: ENV0, live, flushIntervalMs: 60_000 });
  assert.ok(session.push(1, jsonExact(launchFrame(0, T0, { mint: w.addMint('race-1') }))).record.actions.some((a) => a.kind === 'entry_intent'));
  assert.ok(session.push(2, jsonExact(launchFrame(1, T0 + 2, { mint: w.addMint('race-2') }))).record.actions.some((a) => a.kind === 'entry_intent'));
  assert.equal(live.reduceOnly(), null);
  // A frame decided before the book's watermark: the feed's order is broken, which stops the session.
  assert.throws(() => session.push(3, jsonExact(launchFrame(9, T0 - 60_000, { mint: w.addMint('race-regressed') }))), /timestamp regressed/);
  assert.equal(live.reduceOnly(), 'runner_stopped', 'latched synchronously, before any await');
  await live.idle();
  assert.equal(w.net.calls.sentBundles.length, 0, 'neither queued buy was signed or sent');
  assert.equal(live.statusFields().live.stats.skipped.LIVE_REDUCE_ONLY, 2);
  assert.throws(() => session.push(4, jsonExact(launchFrame(4, T0 + 10, { mint: w.addMint('race-after') }))), /timestamp regressed/);
  session.close();
});
