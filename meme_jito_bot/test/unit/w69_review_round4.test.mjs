// W69 (lane-b) fix round 4 on PR #734: the cross-vendor review of a3cfaa88 reproduced A-R4-1 (P1). The CONFIRMED
// post-landing balance read that moves PENDING_ENTRY / PENDING_EXIT carried no slot rule beyond "a zero behind the buy
// is ignored" (and none at all on PENDING_EXIT), on the assumption that a lagging read can only show the pre-change
// balance, never a false zero. That assumption is false: a lagging read shows EITHER side of a landing.
//   1A: a half take-profit lands; a read lagging behind the BUY shows 0 and closes the record, stranding the other half.
//   1B: a lagging read without `context.slot` shows 0 after a buy lands; the fresh position closes with a fake -100%.
//   1C: a full exit lands; a read one slot behind shows the pre-sale balance and a SECOND sell bundle goes out.
// Rule now: the read must carry its context slot, at or past the landed slot of the transaction it judges (the buy's
// for PENDING_ENTRY, the exit's for PENDING_EXIT); anything else is ignored and re-read next tick. Every R4 test here
// failed on a3cfaa88. Fake network only (w69_live_world.mjs); throwaway keypair; no wall-clock assertions.
import assert from 'node:assert/strict';
import { appendFileSync, readFileSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import test from 'node:test';

import * as S from '../../../sol_jito_bot/sol_live_tx_signer.mjs';
import { landedReadMayJudge } from '../../meme_live_executor.mjs';
import { main } from '../../meme_jito_runner.mjs';
import { jsonExact } from '../../meme_rpc_jito.mjs';
import { entryRecord, launchFrame, liveEnv, runtime, temp, world } from './w69_live_world.mjs';

const T0 = 1_900_000_000_000;
const line = (frame) => jsonExact(frame) + '\n';
const sides = (w) => w.net.calls.sentBundles.map((bundle) => {
  const m = S.verifySignedV0Transaction(bundle.txs[0]).message;
  const swap = m.compiledInstructions.find((ix) => m.staticAccountKeys[ix.programIdIndex] === S.PUMP_FUN_PROGRAM_ID);
  return swap.data.subarray(0, 8).equals(S.anchorDiscriminator('buy')) ? 'BUY' : 'SELL';
});
const positions = (dir) => Object.values(JSON.parse(readFileSync(join(dir, 'live_positions.json'), 'utf8')).positions);
const at = (slot, ms, index = 0) => ({ slot, ms: T0 + ms, index });
const quote = (slot, ms, askLamports, bidLamports) => ({
  ref: `q-${slot}`, at: at(slot, ms), askLamports: String(askLamports), bidLamports: String(bidLamports), priceUnits: '1',
  lotUnits: '1', askDepthUnits: '1000000000', bidDepthUnits: '1000000000', feeBps: '30', networkFeeLamports: '5000', tipLamports: '1000',
});
const onChainUnits = (w, mint) => w.net.accounts.get(w.ataOf(mint)).data.readBigUInt64LE(64);
/** A `confirmed` getMultipleAccounts answered as if from a lagging node: `context` dropped, every account still unopened. */
const omitContextOnce = (w) => {
  const ctl = { armed: false, served: 0 };
  ctl.fetch = async (url, init) => {
    if (ctl.armed && typeof init?.body === 'string') {
      const req = JSON.parse(init.body);
      if (req.method === 'getMultipleAccounts' && req.params?.[1]?.commitment === 'confirmed') {
        ctl.armed = false;
        ctl.served += 1;
        return new Response(JSON.stringify({ jsonrpc: '2.0', id: req.id, result: { value: req.params[0].map(() => null) } }), { status: 200 });
      }
    }
    return w.fetch(url, init);
  };
  return ctl;
};

test('R4 A-R4-1: the landed-read rule fails closed on every unknown, zero and non-zero alike', () => {
  assert.equal(landedReadMayJudge({ contextSlot: 102n, landedSlot: 102n }), true);
  assert.equal(landedReadMayJudge({ contextSlot: 140n, landedSlot: 102n }), true);
  assert.equal(landedReadMayJudge({ contextSlot: 101n, landedSlot: 102n }), false);
  assert.equal(landedReadMayJudge({ contextSlot: null, landedSlot: 102n }), false);
  assert.equal(landedReadMayJudge({ contextSlot: 102n, landedSlot: null }), false);
  assert.equal(landedReadMayJudge({ contextSlot: 102, landedSlot: 102n }), false, 'a number is not a parsed slot');
});

test('R4 A-R4-1 (1A): a read lagging behind the BUY after a half take-profit never closes the record; the other half still exits', async (t) => {
  const dir = temp(t);
  const w = world();
  const clock = { now: T0 + 20 };
  const mint = w.addMint('r4-halftp-lag');
  const f0 = launchFrame(0, T0, { mint });
  const feed = join(dir, 'feed.jsonl');
  const logs = [];
  const run = () => main(['--once', '--state-dir', dir], {
    env: liveEnv({ MEME_JITO_LIVE_ARMED: '1' }), log: (row) => logs.push(row),
    deps: { fetchImpl: w.fetch, signerLockDir: join(dir, 'locks'), haltPaths: [join(dir, 'HALT')], swapProvider: w.provider,
      nowFn: () => clock.now, flattenAttempts: 2, flattenWaitMs: 1 },
  });
  writeFileSync(feed, line(f0));
  assert.equal(await run(), 0, logs.join('\n'));
  w.landAll();
  clock.now += 400;
  appendFileSync(feed, line({ ...f0, decision: at(1001, 400), quote: quote(1001, 400, 100, 99) }));
  assert.equal(await run(), 0);
  assert.deepEqual(positions(dir).map((p) => [p.status, p.heldUnits]), [['OPEN', '200000000000']]);
  const entrySlot = BigInt(positions(dir)[0].entryLandedSlot);

  // 2x: the book takes half; the half sell lands and the wallet still holds 100,000,000,000 units.
  clock.now += 400;
  appendFileSync(feed, line({ ...f0, decision: at(1002, 800), quote: quote(1002, 800, 201, 200) }));
  assert.equal(await run(), 0);
  assert.deepEqual(sides(w), ['BUY', 'SELL']);
  w.landAll();
  assert.equal(onChainUnits(w, mint), 100_000_000_000n);

  // A failover node lagging one slot behind the BUY answers the post-landing read: it shows an unopened account (0).
  w.finality.confirmedLag = 1;
  w.finality.confirmedLagSlots = Number(w.net.state.slot - entrySlot + 1n);
  clock.now += 1_000;
  assert.equal(await run(), 0);
  assert.equal(w.finality.confirmedLag, 0, 'the lagging read was served');
  const lagged = positions(dir)[0];
  assert.equal(lagged.status, 'PENDING_EXIT', 'a read behind the exit landing is ignored');
  assert.equal(lagged.closedBy ?? null, null);
  assert.equal(lagged.heldUnits, '200000000000');

  // Healthy read next tick (at the exit's landed slot): the partial exit settles, the remaining half stays OPEN.
  w.value.set(mint, 900n); // distinct quote: the fake blockhash never moves, so equal-size sells must differ in bytes
  clock.now += 1_000;
  appendFileSync(feed, line({ ...f0, decision: at(1003, 1_800), quote: quote(1003, 1_800, 121, 120) })); // -40% from the peak
  assert.equal(await run(), 0);
  assert.deepEqual(sides(w), ['BUY', 'SELL', 'SELL'], 'the trailing stop still sells the remaining half');
  w.landAll();
  assert.equal(onChainUnits(w, mint), 0n);
  clock.now += 1_000;
  assert.equal(await run(), 0);
  assert.deepEqual(positions(dir).map((p) => [p.status, p.heldUnits]), [['CLOSED', '0']]);
});

test('R4 A-R4-1 (1A): with the record still holding the other half, a HALT reduce-only start is not refused as flat and still tracks the remaining half', async (t) => {
  const dir = temp(t);
  const w = world();
  const clock = { now: T0 + 20 };
  const mint = w.addMint('r4-halftp-ro');
  const f0 = launchFrame(0, T0, { mint });
  const feed = join(dir, 'feed.jsonl');
  const logs = [];
  const run = () => main(['--once', '--state-dir', dir], {
    env: liveEnv({ MEME_JITO_LIVE_ARMED: '1' }), log: (row) => logs.push(row),
    deps: { fetchImpl: w.fetch, signerLockDir: join(dir, 'locks'), haltPaths: [join(dir, 'HALT')], swapProvider: w.provider,
      nowFn: () => clock.now, flattenAttempts: 2, flattenWaitMs: 1 },
  });
  writeFileSync(feed, line(f0));
  assert.equal(await run(), 0, logs.join('\n'));
  w.landAll();
  clock.now += 400;
  appendFileSync(feed, line({ ...f0, decision: at(1001, 400), quote: quote(1001, 400, 100, 99) }));
  assert.equal(await run(), 0);
  const entrySlot = BigInt(positions(dir)[0].entryLandedSlot);
  clock.now += 400;
  appendFileSync(feed, line({ ...f0, decision: at(1002, 800), quote: quote(1002, 800, 201, 200) }));
  assert.equal(await run(), 0);
  w.landAll();
  w.finality.confirmedLag = 1;
  w.finality.confirmedLagSlots = Number(w.net.state.slot - entrySlot + 1n);
  clock.now += 1_000;
  assert.equal(await run(), 0);
  assert.notEqual(positions(dir)[0].status, 'CLOSED');
  writeFileSync(join(dir, 'HALT'), 'owner halt\n');
  clock.now += 1_000;
  const code = await run();
  assert.notEqual(code, 2, 'the ledger is not flat: reduce-only must start (old code: exit 2, 100B units stranded)');
  assert.equal(code, 0);
  assert.deepEqual(positions(dir).map((p) => [p.status, p.heldUnits]), [['OPEN', '100000000000']], 'the reduce-only run settles the half exit and keeps the rest tracked for its exit');
});

test('R4 A-R4-1 (1B): a post-landing read without context.slot never closes a fresh buy nor books a loss', async (t) => {
  const dir = temp(t);
  const w = world();
  const clock = { now: T0 };
  const mint = w.addMint('r4-noctx-entry');
  const ctl = omitContextOnce(w);
  const live = await runtime(t, { ...w, fetch: ctl.fetch }, { dir, clock });
  await live.onRecords([entryRecord(mint, clock)]);
  w.landAll();
  assert.equal(onChainUnits(w, mint), 200_000_000_000n);

  ctl.armed = true;
  clock.now += 1_000;
  await live.tick({ force: true });
  assert.equal(ctl.served, 1, 'the context-less read was served');
  const p = live.ledger.list()[0];
  assert.equal(p.status, 'PENDING_ENTRY', 'old code: CLOSED with 0 units');
  const risk = live.statusFields().liveRisk;
  assert.equal(risk.consecutiveLosses, 0);
  assert.ok(BigInt(risk.dailyPnlLamports) > -150_000_000n, `no -100% loss booked (got ${risk.dailyPnlLamports})`);

  clock.now += 1_000;
  await live.tick({ force: true });
  assert.deepEqual(live.ledger.list().map((q) => [q.status, q.heldUnits]), [['OPEN', '200000000000']]);
});

test('R4 A-R4-1 (1B): a read behind the buy, or a buy whose landed slot is unknown, leaves PENDING_ENTRY untouched', async (t) => {
  // Behind the buy, WITH a context slot.
  {
    const dir = temp(t);
    const w = world();
    const clock = { now: T0 };
    const mint = w.addMint('r4-behind-entry');
    const live = await runtime(t, w, { dir, clock });
    await live.onRecords([entryRecord(mint, clock)]);
    w.landAll();
    w.finality.confirmedLag = 1;
    w.finality.confirmedLagSlots = 1;
    clock.now += 1_000;
    await live.tick({ force: true });
    assert.equal(w.finality.confirmedLag, 0);
    assert.equal(live.ledger.list()[0].status, 'PENDING_ENTRY');
    clock.now += 1_000;
    await live.tick({ force: true });
    assert.deepEqual(live.ledger.list().map((q) => [q.status, q.heldUnits]), [['OPEN', '200000000000']]);
  }
  // Landed slot unknown (the status carried no slot, R5: and getTransaction has it nowhere yet): no read judges it; the
  // record waits. Once getTransaction confirms it, the slot is resolved and the record moves (R5 A-R5-2B).
  {
    const dir = temp(t);
    const w = world();
    const clock = { now: T0 };
    const mint = w.addMint('r4-noslot-entry');
    const live = await runtime(t, w, { dir, clock });
    await live.onRecords([entryRecord(mint, clock)]);
    w.landAll();
    for (const status of w.net.signatureStatuses.values()) delete status.slot;
    for (const sig of w.net.signatureStatuses.keys()) w.hiddenTx.add(sig);
    clock.now += 1_000;
    await live.tick({ force: true });
    const p = live.ledger.list()[0];
    assert.equal(p.status, 'PENDING_ENTRY');
    assert.equal(p.heldUnits, '0');
    assert.equal(live.statusFields().liveRisk.consecutiveLosses, 0);
    w.hiddenTx.clear();
    clock.now += 1_000;
    await live.tick({ force: true });
    assert.deepEqual(live.ledger.list().map((q) => [q.status, q.heldUnits]), [['OPEN', '200000000000']]);
  }
});

test('R4 A-R4-1 (1C): a read one slot behind a FULL exit landing never re-opens the record nor sends a second sell', async (t) => {
  const dir = temp(t);
  const w = world();
  const clock = { now: T0 };
  const mint = w.addMint('r4-dup-sell');
  const live = await runtime(t, w, { dir, clock });
  await live.onRecords([entryRecord(mint, clock, { strategy: 'M2' })]);
  w.landAll();
  await live.tick({ force: true });
  assert.equal(live.ledger.list()[0].status, 'OPEN');
  clock.now += 2_500; // past M2's 2 s maximum hold: a full exit
  await live.tick({ force: true });
  assert.deepEqual(sides(w), ['BUY', 'SELL']);
  w.landAll();
  assert.equal(onChainUnits(w, mint), 0n);

  // Every confirmed read this tick comes from a node one slot behind the exit landing (pre-sale: 200B units).
  w.finality.confirmedLag = 5;
  w.finality.confirmedLagSlots = 1;
  clock.now += 1_000;
  await live.tick({ force: true });
  assert.ok(w.finality.confirmedLag < 5, 'the lagging read was served');
  const p = live.ledger.list()[0];
  assert.equal(p.status, 'PENDING_EXIT', 'old code: OPEN with the full exit request, then a second SELL');
  assert.deepEqual(sides(w), ['BUY', 'SELL'], 'no second sell bundle');

  w.finality.confirmedLag = 0;
  clock.now += 1_000;
  await live.tick({ force: true });
  assert.deepEqual(live.ledger.list().map((q) => [q.status, q.heldUnits]), [['CLOSED', '0']]);
  assert.deepEqual(sides(w), ['BUY', 'SELL']);
});

test('R4 A-R4-1 (1C): an exit landing with an unknown slot keeps PENDING_EXIT (no re-sell) until a slot is known', async (t) => {
  const dir = temp(t);
  const w = world();
  const clock = { now: T0 };
  const mint = w.addMint('r4-noslot-exit');
  const live = await runtime(t, w, { dir, clock });
  await live.onRecords([entryRecord(mint, clock, { strategy: 'M2' })]);
  w.landAll();
  await live.tick({ force: true });
  clock.now += 2_500;
  await live.tick({ force: true });
  const exitSig = live.ledger.list()[0].exitTxSignature;
  w.landAll();
  delete w.net.signatureStatuses.get(exitSig).slot;
  w.hiddenTx.add(exitSig); // R5: nor has getTransaction confirmed it anywhere yet
  clock.now += 1_000;
  await live.tick({ force: true });
  assert.equal(live.ledger.list()[0].status, 'PENDING_EXIT');
  assert.deepEqual(sides(w), ['BUY', 'SELL']);
  // R5 A-R5-2B: once the exit's slot resolves from its confirmed transaction, the record settles (no re-sell).
  w.hiddenTx.clear();
  clock.now += 1_000;
  await live.tick({ force: true });
  assert.deepEqual(live.ledger.list().map((q) => [q.status, q.heldUnits]), [['CLOSED', '0']]);
  assert.deepEqual(sides(w), ['BUY', 'SELL']);
});

test('R4 healthy: partial and full exits settle once the read reaches the landed slot (no lag anywhere)', async (t) => {
  const dir = temp(t);
  const w = world();
  const clock = { now: T0 };
  const mint = w.addMint('r4-healthy');
  const live = await runtime(t, w, { dir, clock });
  await live.onRecords([entryRecord(mint, clock)]);
  w.landAll();
  await live.tick({ force: true });
  assert.deepEqual(live.ledger.list().map((q) => [q.status, q.heldUnits]), [['OPEN', '200000000000']]);
  const p0 = live.ledger.list()[0];
  live.ledger.patch(p0.positionId, { exitRequested: { fraction: 'half', reason: 'take_profit', atMs: clock.now } });
  clock.now += 1_000;
  await live.tick({ force: true });
  assert.deepEqual(sides(w), ['BUY', 'SELL']);
  w.landAll();
  clock.now += 1_000;
  await live.tick({ force: true });
  assert.deepEqual(live.ledger.list().map((q) => [q.status, q.heldUnits, q.exitRequested]), [['OPEN', '100000000000', null]]);
  // The fake chain's blockhash never moves: a different quoted price keeps this 100B-unit sell's bytes distinct from the
  // half exit's (an identical signed tx is refused ALREADY_JOURNALED, as it should be).
  w.value.set(mint, 900n);
  live.ledger.patch(p0.positionId, { exitRequested: { fraction: 'all', reason: 'stop', atMs: clock.now } });
  clock.now += 1_000;
  await live.tick({ force: true });
  assert.deepEqual(sides(w), ['BUY', 'SELL', 'SELL']);
  w.landAll();
  clock.now += 1_000;
  await live.tick({ force: true });
  assert.deepEqual(live.ledger.list().map((q) => [q.status, q.heldUnits]), [['CLOSED', '0']]);
});
