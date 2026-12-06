// W69 (lane-b) fix round 3 on PR #734: the cross-vendor review of 8f22eec6 reproduced two P1 in the bot folder.
// A-1: a FINALIZED zero read inside the ~32-slot finality lag closed a just-bought position (`onchain_balance_zero`),
//      stranding its tokens, wiping a flatten, or booking a fake loss. A-2: a zero-notional dust trade, or any anomalous
//      frame, blinded the price / liquidity / time exits of a held market. Every test here failed on 8f22eec6.
// Fake network only (the world honours commitment and context slot: see w69_live_world.mjs); throwaway keypair from a
// fixed seed; nothing is armed outside the fake world; no wall-clock assertions.
import assert from 'node:assert/strict';
import { appendFileSync, readFileSync, readdirSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import test from 'node:test';

import { getAssociatedTokenAddress } from '../../../sol_jito_bot/sol_live_tx_signer.mjs';
import * as S from '../../../sol_jito_bot/sol_live_tx_signer.mjs';
import * as F from '../../../sol_jito_bot/test/helpers/fake_solana_network.mjs';
import { MAX_ACCOUNTS_PER_READ, finalizedZeroMayClose, landedSlotOf } from '../../meme_live_executor.mjs';
import { isZeroNotionalTrade, main } from '../../meme_jito_runner.mjs';
import { jsonExact } from '../../meme_rpc_jito.mjs';
import { PAYER, entryRecord, launchFrame, liveEnv, runtime, temp, world } from './w69_live_world.mjs';

const T0 = 1_900_000_000_000;
const FINALITY_LAG = 32; // ~13 s of Solana slots between confirmed and finalized
const line = (frame) => jsonExact(frame) + '\n';
const sides = (w) => w.net.calls.sentBundles.map((bundle) => {
  const m = S.verifySignedV0Transaction(bundle.txs[0]).message;
  const swap = m.compiledInstructions.find((ix) => m.staticAccountKeys[ix.programIdIndex] === S.PUMP_FUN_PROGRAM_ID);
  return swap.data.subarray(0, 8).equals(S.anchorDiscriminator('buy')) ? 'BUY' : 'SELL';
});
const positions = (dir) => Object.values(JSON.parse(readFileSync(join(dir, 'live_positions.json'), 'utf8')).positions);
const tape = (dir) => readFileSync(join(dir, 'tape.jsonl'), 'utf8').trim().split('\n').map((row) => JSON.parse(row));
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
const onChainUnits = (w, mint) => w.net.accounts.get(w.ataOf(mint)).data.readBigUInt64LE(64);
const emptyAta = (w, mint) => w.net.setAccount(w.ataOf(mint), {
  lamports: 2_039_280n, owner: S.SPL_TOKEN_PROGRAM_ID, data: F.tokenAccountData({ mint, owner: PAYER, amount: 0n }),
});

/** One clean launch bought and landed through the armed file-feed runner, with finalized lagging confirmed. */
async function heldInsideFinalityLag(t, label) {
  const dir = temp(t);
  const w = world();
  w.finality.lagSlots = FINALITY_LAG;
  const clock = { now: T0 + 20 };
  const logs = [];
  const mint = w.addMint(label);
  const f0 = launchFrame(0, T0, { mint });
  writeFileSync(join(dir, 'feed.jsonl'), line(f0));
  assert.equal(await armed(w, dir, clock, logs), 0, logs.join('\n'));
  w.landAll();
  assert.equal(await armed(w, dir, clock, logs), 0);
  assert.deepEqual(positions(dir).map((p) => [p.status, p.heldUnits]), [['OPEN', '200000000000']]);
  return { dir, w, clock, logs, mint, f0 };
}

// ---------------------------------------------------------------------------------------------------------------
// A-1: a finalized zero closes a record only once finality has reached the buy's landed slot
// ---------------------------------------------------------------------------------------------------------------

test('R3 A-1 (1A): a reduce-only start inside the finality lag keeps the just-bought position OPEN (no exit 3, nothing stranded)', async (t) => {
  const { dir, w, clock, logs, mint } = await heldInsideFinalityLag(t, 'r3-lag-ro');
  clock.now += 2_000;
  writeFileSync(join(dir, 'HALT'), 'emergency halt\n');
  assert.equal(await armed(w, dir, clock, logs), 0, 'still holding: never reports flat');
  assert.ok(logs.some((l) => /REDUCE-ONLY START/.test(l)));
  assert.deepEqual(positions(dir).map((p) => [p.status, p.closedBy, p.heldUnits]), [['OPEN', undefined, '200000000000']]);
  assert.equal(onChainUnits(w, mint), 200_000_000_000n);
  assert.match(positions(dir)[0].entryLandedSlot, /^\d+$/, 'the landed slot is recorded when the buy goes OPEN');

  // Finality reaches the buy while the tokens are still held: a non-zero read, still OPEN.
  w.finality.lagSlots = 0;
  clock.now += 6_000;
  assert.equal(await armed(w, dir, clock, logs), 0);
  assert.deepEqual(positions(dir).map((p) => p.status), ['OPEN']);

  // Sold outside this process and finalized: now (and only now) the zero closes the record and reduce-only exits 3.
  emptyAta(w, mint);
  clock.now += 6_000;
  assert.equal(await armed(w, dir, clock, logs), 3, logs.join('\n'));
  assert.deepEqual(positions(dir).map((p) => [p.status, p.closedBy]), [['CLOSED', 'onchain_balance_zero']]);
});

test('R3 A-1 (1B): flatten() inside the finality lag sells the position; its exit request is never wiped', async (t) => {
  const dir = temp(t);
  const w = world();
  w.finality.lagSlots = FINALITY_LAG;
  const clock = { now: T0 };
  const mint = w.addMint('r3-lag-flatten');
  const live = await runtime(t, w, { dir, clock });
  await live.onRecords([entryRecord(mint, clock)]);
  w.landAll();
  clock.now += 1_000;
  const open = await live.flatten('runner_stopped');
  const [p] = live.ledger.list();
  assert.equal(open, 1, 'not flat: the position is still being sold');
  assert.deepEqual([p.status, p.closedBy, p.exitRequested?.reason], ['PENDING_EXIT', undefined, 'runner_stopped']);
  assert.deepEqual(sides(w), ['BUY', 'SELL'], 'the flatten sold it');
  assert.ok(live.statusFields().live.stats.phantomDeferred >= 1, 'the lagging finalized zero was seen and deferred');
});

test('R3 A-1 (1C): a lagging confirmed read plus the finality lag never closes a live position nor books a loss', async (t) => {
  const dir = temp(t);
  const w = world();
  w.finality.lagSlots = FINALITY_LAG;
  const clock = { now: T0 };
  const mint = w.addMint('r3-lag-normal');
  const live = await runtime(t, w, { dir, clock });
  await live.onRecords([entryRecord(mint, clock, { strategy: 'M2' })]);
  w.landAll();
  await live.tick({ force: true });
  assert.deepEqual(live.ledger.list().map((p) => p.status), ['OPEN']);

  clock.now += 2_500; // past the M2 max hold: the exit build's confirmed read hits a failover one slot behind the buy
  w.finality.confirmedLag = 1;
  await live.tick({ force: true });
  // R5: the lagging read is not trusted at all (it is behind the buy's landed slot): nothing is signed, the exit waits.
  assert.equal(live.statusFields().live.lastRefusals[0].reason, 'EXIT_WAITING_FOR_SLOT');
  clock.now += 1_000;
  await live.tick({ force: true });
  const [p] = live.ledger.list();
  assert.notEqual(p.status, 'CLOSED');
  assert.equal(p.closedBy, undefined);
  assert.deepEqual(sides(w), ['BUY', 'SELL'], 'the exit stood and went on the healthy read');
  const risk = live.statusFields().liveRisk;
  assert.deepEqual([risk.dailyPnlLamports, risk.consecutiveLosses], ['0', 0], 'no fake loss was booked');
  assert.equal(onChainUnits(w, mint), 200_000_000_000n);
});

test('R3 A-1: a finalized zero without a context slot, or with an unknown buy landed slot, never closes the record', async (t) => {
  // (a) the finalized read omits context.slot
  const a = await heldInsideFinalityLag(t, 'r3-no-context');
  a.w.finality.lagSlots = 0;
  a.w.finality.omitContextSlot = true;
  emptyAta(a.w, a.mint);
  writeFileSync(join(a.dir, 'HALT'), '');
  assert.equal(await armed(a.w, a.dir, a.clock, a.logs), 0);
  assert.deepEqual(positions(a.dir).map((p) => [p.status, p.closedBy]), [['OPEN', undefined]]);

  // (b) the record and its journal entry carry no usable landed slot (R5: nor do the risk ledger's delta rows, and
  // getTransaction has not confirmed it anywhere: otherwise the slot would be resolved from them)
  const b = await heldInsideFinalityLag(t, 'r3-no-landed-slot');
  b.w.finality.lagSlots = 0;
  emptyAta(b.w, b.mint);
  for (const bundle of b.w.net.calls.sentBundles) for (const sig of bundle.sigs) b.w.hiddenTx.add(sig);
  const riskFile = join(b.dir, 'live_risk_ledger.jsonl');
  const rows = readFileSync(riskFile, 'utf8').split('\n').filter(Boolean).map((r) => JSON.parse(r));
  writeFileSync(riskFile, rows.map((r) => JSON.stringify({ ...r, slot: undefined })).join('\n') + '\n');
  const doc = JSON.parse(readFileSync(join(b.dir, 'live_positions.json'), 'utf8'));
  for (const p of Object.values(doc.positions)) {
    delete p.entryLandedSlot;
    delete p.lastLandedSlot;
  }
  writeFileSync(join(b.dir, 'live_positions.json'), JSON.stringify(doc));
  for (const name of readdirSync(join(b.dir, 'live_journal')).filter((n) => n.endsWith('.json'))) {
    const entry = JSON.parse(readFileSync(join(b.dir, 'live_journal', name), 'utf8'));
    if (entry.landed) entry.landed.slot = '';
    writeFileSync(join(b.dir, 'live_journal', name), JSON.stringify(entry));
  }
  writeFileSync(join(b.dir, 'HALT'), '');
  assert.equal(await armed(b.w, b.dir, b.clock, b.logs), 0);
  assert.deepEqual(positions(b.dir).map((p) => [p.status, p.closedBy]), [['OPEN', undefined]]);
});

test('R3 A-1: the close rule and landed-slot parser fail closed on every unknown', () => {
  assert.equal(finalizedZeroMayClose({ contextSlot: 200n, entryLandedSlot: 200n }), true);
  assert.equal(finalizedZeroMayClose({ contextSlot: 201n, entryLandedSlot: 200n }), true);
  assert.equal(finalizedZeroMayClose({ contextSlot: 199n, entryLandedSlot: 200n }), false);
  assert.equal(finalizedZeroMayClose({ contextSlot: null, entryLandedSlot: 200n }), false);
  assert.equal(finalizedZeroMayClose({ contextSlot: 200n, entryLandedSlot: null }), false);
  assert.equal(finalizedZeroMayClose({}), false);
  assert.equal(landedSlotOf({ landed: { slot: '310000103' } }), 310_000_103n);
  for (const slot of ['', '-1', '1.5', 'abc', 7, null, undefined]) assert.equal(landedSlotOf({ landed: { slot } }), null, String(slot));
  assert.equal(landedSlotOf(null), null);
});

test('R3 A-1: the finalized reconcile reads at most 100 accounts per getMultipleAccounts call', async (t) => {
  const dir = temp(t);
  const w = world();
  const clock = { now: T0 };
  const n = MAX_ACCOUNTS_PER_READ + 50;
  const positionsDoc = {};
  for (let i = 0; i < n; i++) {
    const mint = F.pubkeyFor('r3-batch-' + i);
    const positionId = 'r3-batch-' + i;
    positionsDoc[positionId] = {
      positionId, status: 'OPEN', strategy: 'M1', market: { chain: 'solana', venue: 'pump.fun', asset: mint }, mint,
      tokenProgram: S.SPL_TOKEN_PROGRAM_ID, tokenAta: getAssociatedTokenAddress({ owner: PAYER, mint, tokenProgram: S.SPL_TOKEN_PROGRAM_ID }),
      budgetLamports: '1000', tipLamports: '1000', entryTxSignature: 'sig-' + i, heldUnits: '1', exitSeq: 0, exitTxSignature: null,
      exitRequested: null, createdAtMs: clock.now, openedAtMs: clock.now, entryLandedSlot: '1', updatedAtMs: clock.now,
    };
  }
  writeFileSync(join(dir, 'live_positions.json'), JSON.stringify({ schema: 'apex.meme_jito_bot.live_positions.v1', positions: positionsDoc }));
  writeFileSync(join(dir, 'HALT'), ''); // reduce-only start: the balance reconcile is due on the first tick
  const live = await runtime(t, w, { dir, clock });
  const before = w.net.calls.rpc.length;
  await live.tick({ force: true });
  const reads = w.net.calls.rpc.slice(before).filter((c) => c.method === 'getMultipleAccounts' && c.params[1]?.commitment === 'finalized');
  assert.deepEqual(reads.map((c) => c.params[0].length), [MAX_ACCOUNTS_PER_READ, 50]);
  assert.equal(live.ledger.list().filter((p) => p.closedBy === 'onchain_balance_zero').length, n, 'every empty record closed');
});

// ---------------------------------------------------------------------------------------------------------------
// A-2: no frame content can blind a held market's price, liquidity or time exits
// ---------------------------------------------------------------------------------------------------------------

/** A launch bought, landed and shadow-filled at 100 through the armed file-feed runner. */
async function heldAt100(t, label) {
  const dir = temp(t);
  const w = world();
  const clock = { now: T0 + 20 };
  const feed = join(dir, 'feed.jsonl');
  const logs = [];
  const mint = w.addMint(label);
  const f0 = launchFrame(0, T0, { mint });
  writeFileSync(feed, line(f0));
  assert.equal(await armed(w, dir, clock, logs), 0, logs.join('\n'));
  w.landAll();
  clock.now += 400;
  appendFileSync(feed, line({ ...f0, decision: at(1001, 400), quote: quote(1001, 400, 100, 99) }));
  assert.equal(await armed(w, dir, clock, logs), 0);
  assert.deepEqual(positions(dir).map((p) => p.status), ['OPEN']);
  return { dir, w, clock, feed, logs, mint, f0 };
}

test('R3 A-2 (2A): a zero-notional dust trade is a no-op; the -90% crash with a dev sell and drained liquidity exits', async (t) => {
  const { dir, w, clock, feed, logs, f0 } = await heldAt100(t, 'r3-dust-wash');
  clock.now += 400;
  const wash = {
    previous: { ref: 'w-prev', startMs: T0, at: at(1001, 400), holderCount: 10, trades: [], transfers: [] },
    current: {
      ref: 'w-cur', startMs: T0 + 400, at: at(1002, 800), holderCount: 10, transfers: [],
      trades: [{ kind: 'wash_trade', ref: 'atk-dust', buyer: 'pool', seller: 'attacker111', notionalLamports: '0', at: at(1002, 700) }],
    },
  };
  const devSell = { kind: 'sell', ref: 'dev-rug', seller: 'dev-0', quantity: '50000000000000', at: at(1002, 750) };
  appendFileSync(feed, line({ ...f0, decision: at(1002, 800), events: [...f0.events, devSell], quote: quote(1002, 800, 11, 10), liquidityDrained: true, wash }));
  assert.equal(await armed(w, dir, clock, logs), 0);
  const row = tape(dir).at(-1);
  assert.equal(row.anomaly, undefined, 'the dust trade is not an anomaly');
  assert.ok(!row.shield.flags.includes('frame_anomaly'));
  assert.ok(row.actions.some((a) => a.kind === 'exit_fill' && a.closed), JSON.stringify(row.actions));
  assert.deepEqual(sides(w), ['BUY', 'SELL']);
  assert.equal(positions(dir)[0].status, 'PENDING_EXIT');
});

test('R3 A-2: the zero-notional predicate matches only a well-formed zero', () => {
  assert.equal(isZeroNotionalTrade({ notionalLamports: '0' }), true);
  assert.equal(isZeroNotionalTrade({ notionalLamports: 0n }), true);
  for (const notionalLamports of ['1', '-1', '1.5', 'abc', undefined, null]) {
    assert.equal(isZeroNotionalTrade({ notionalLamports }), false, String(notionalLamports));
  }
  assert.equal(isZeroNotionalTrade(null), false);
});

test('R3 A-2 (2B): an anomalous frame on a held market still runs its causal price stop (trailing stop exits)', async (t) => {
  const { dir, w, clock, feed, logs, f0 } = await heldAt100(t, 'r3-anomaly-crash');
  const badHolders = { kind: 'holders', ref: 'bad-holders', at: at(1002, 700), balances: [['whale', '2000000000000000']] };
  clock.now += 400;
  appendFileSync(feed, line({ ...f0, decision: at(1002, 800), events: [...f0.events, badHolders], quote: quote(1002, 800, 51, 50) }));
  clock.now += 400;
  appendFileSync(feed, line({ ...f0, decision: at(1003, 1_200), events: [...f0.events, badHolders], quote: quote(1003, 1_200, 21, 20) }));
  assert.equal(await armed(w, dir, clock, logs), 0);
  const rows = tape(dir).slice(-2);
  assert.ok(rows.every((r) => r.shield.flags.includes('frame_anomaly')), 'both frames are still quarantined');
  assert.ok(rows[0].actions.some((a) => a.kind === 'exit_fill' && a.reason === 'trailing_stop'), JSON.stringify(rows[0].actions));
  assert.deepEqual(sides(w), ['BUY', 'SELL']);
  assert.deepEqual(positions(dir).map((p) => [p.status, p.exitRequested?.reason]), [['PENDING_EXIT', 'trailing_stop']]);
});

test('R3 A-2: a quarantined frame never FORCES an exit from its own events, but its liquidity drain and time stop still fire', async (t) => {
  const badHolders = { kind: 'holders', ref: 'bad-holders', at: at(1002, 700), balances: [['whale', '2000000000000000']] };
  const devSell = { kind: 'sell', ref: 'dev-rug', seller: 'dev-0', quantity: '50000000000000', at: at(1002, 750) };

  // Anomalous frame carrying rug-looking events and a flat quote: no exit (its events are what made it undecidable).
  const flat = await heldAt100(t, 'r3-anomaly-flat');
  flat.clock.now += 400;
  appendFileSync(flat.feed, line({ ...flat.f0, decision: at(1002, 800), events: [...flat.f0.events, badHolders, devSell], quote: quote(1002, 800, 101, 100) }));
  assert.equal(await armed(flat.w, flat.dir, flat.clock, flat.logs), 0);
  assert.deepEqual([tape(flat.dir).at(-1).shield.flags, tape(flat.dir).at(-1).pendingExit], [['frame_anomaly'], null]);
  assert.deepEqual(sides(flat.w), ['BUY'], 'the anomaly forced no sale');
  assert.deepEqual(positions(flat.dir).map((p) => [p.status, p.exitRequested]), [['OPEN', null]]);

  // The same anomalous frame with liquidityDrained: the liquidity-drain exit fires.
  const drained = await heldAt100(t, 'r3-anomaly-drained');
  drained.clock.now += 400;
  appendFileSync(drained.feed, line({ ...drained.f0, decision: at(1002, 800), events: [...drained.f0.events, badHolders], quote: quote(1002, 800, 101, 100), liquidityDrained: true }));
  assert.equal(await armed(drained.w, drained.dir, drained.clock, drained.logs), 0);
  assert.ok(tape(drained.dir).at(-1).actions.some((a) => a.kind === 'exit_fill' && a.reason === 'liquidity_drained'));
  assert.deepEqual(sides(drained.w), ['BUY', 'SELL']);

  // A frame whose QUOTE is malformed (bid above ask), past the M1 time stop: the time stop is still decided.
  const timed = await heldAt100(t, 'r3-anomaly-time');
  timed.clock.now += 400;
  appendFileSync(timed.feed, line({ ...timed.f0, decision: at(3000, 601_000), quote: quote(3000, 601_000, 50, 60) }));
  assert.equal(await armed(timed.w, timed.dir, timed.clock, timed.logs), 0);
  const row = tape(timed.dir).at(-1);
  assert.deepEqual([row.shield.flags, row.pendingExit], [['frame_anomaly'], 'time_stop']);
});
