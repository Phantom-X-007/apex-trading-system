// W69 (lane-b) fix round 5 on PR #734: the cross-vendor review of b94985cc reproduced two P1 in the bot folder.
//   A-R5-1: the pre-sign balance read of an exit had no slot rule. After a half take-profit landed, a full exit read a
//           failover one slot behind it (the pre-sale 200B), signed a doomed 200B sell of a 100B wallet and wedged
//           PENDING_EXIT until the blockhash expired, blocking every stop and flatten meanwhile.
//   A-R5-2A: the post-landing read stuck to whichever endpoint last answered; a stalled first endpoint kept a landed
//           position PENDING (no exit, no flatten) although the second endpoint was healthy.
//   A-R5-2B: a landing whose first status poll carried no slot was never judged again (the journal is final), wedging
//           the position PENDING_ENTRY forever.
// Two fixes had patched the slot rule path by path; both assumed each read path could be fixed separately and that a
// landed transaction always reports its slot on the first poll. Both are false. Design now: ONE slot-gated multi-RPC
// reader (configured endpoints in order, minContextSlot, context.slot required, a lagging answer skipped) for every
// held-balance read; every position carries lastLandedSlot (its newest landing) and no read below it decides anything;
// a landing's slot comes from its status, its confirmed delta row or getTransaction, else the position waits, in status
// as EXIT_WAITING_FOR_SLOT when an exit is wanted. Every R5 test here failed on b94985cc. Fake network only
// (w69_live_world.mjs); throwaway keypair from a fixed seed; nothing armed outside the fake world; no wall-clock assertions.
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { join } from 'node:path';
import test from 'node:test';

import * as S from '../../../sol_jito_bot/sol_live_tx_signer.mjs';
import * as F from '../../../sol_jito_bot/test/helpers/fake_solana_network.mjs';
import { PRIMARY_STALL_MS, createMemeLiveRuntime, createPrimaryAnchors, createSlotGatedReader, exactSlot } from '../../meme_live_executor.mjs';
import { entryRecord, liveEnv, runtime, temp, world } from './w69_live_world.mjs';

const T0 = 1_900_000_000_000;
const swaps = (w) => w.net.calls.sentBundles.map((bundle) => {
  const m = S.verifySignedV0Transaction(bundle.txs[0]).message;
  const ix = m.compiledInstructions.find((c) => m.staticAccountKeys[c.programIdIndex] === S.PUMP_FUN_PROGRAM_ID);
  return `${ix.data.subarray(0, 8).equals(S.anchorDiscriminator('buy')) ? 'BUY' : 'SELL'}:${ix.data.readBigUInt64LE(8)}`;
});
const onChainUnits = (w, mint) => w.net.accounts.get(w.ataOf(mint)).data.readBigUInt64LE(64);
const json = (id, result) => new Response(JSON.stringify({ jsonrpc: '2.0', id, result }), { status: 200 });

/** Opens one position (200B units) and lands it. */
async function opened(t, w, { env, label, strategy = 'M1', onEvent = null }) {
  const dir = temp(t);
  const clock = { now: T0 };
  const mint = w.addMint(label);
  const live = onEvent
    ? await createMemeLiveRuntime({
      env: env ?? liveEnv(), stateDir: dir, limits: { maxConcurrent: 3, maxTipLamports: 20_000_000n }, fetchImpl: w.fetch,
      signerLockDir: join(dir, 'locks'), haltPaths: [join(dir, 'HALT')], swapProvider: w.provider, nowFn: () => clock.now, onEvent,
    })
    : await runtime(t, w, { dir, clock, ...(env ? { env } : {}) });
  if (onEvent) t.after(() => live.release());
  await live.onRecords([entryRecord(mint, clock, { strategy })]);
  w.landAll();
  return { dir, clock, mint, live };
}

// ---------------------------------------------------------------------------------------------------------------
// The reader itself
// ---------------------------------------------------------------------------------------------------------------

test('R5 reader: endpoints in order, minContextSlot passed, a missing / lagging / failing answer skipped, never trusted', async () => {
  const urls = ['https://rpc-a.example.test/KEY-A-SECRET', 'https://rpc-b.example.test/KEY-B-SECRET', 'https://rpc-c.example.test/', 'https://rpc-d.example.test/'];
  const seen = [];
  const answers = {
    'rpc-a': (id) => json(id, { value: [null] }), // no context slot
    'rpc-b': (id) => json(id, { context: { slot: 99 }, value: [null] }), // behind
    'rpc-c': () => new Response('down', { status: 503 }),
    'rpc-d': (id) => json(id, { context: { slot: 100 }, value: ['ok'] }),
  };
  const fetchImpl = async (url, init) => {
    const req = JSON.parse(init.body);
    seen.push([new URL(url).hostname.split('.')[0], req.params[1].minContextSlot]);
    return answers[new URL(url).hostname.split('.')[0]](req.id);
  };
  // W69 round 8: another endpoint's slot only counts once the primary has reported one (createPrimaryAnchors)
  const anchors = createPrimaryAnchors({ nowFn: () => T0 });
  anchors.observe('slot', 100n, 0);
  const r = createSlotGatedReader({ rpcUrls: urls, fetchImpl, anchors });
  const got = await r.call('getMultipleAccounts', [['k'], { commitment: 'confirmed', minContextSlot: 100 }], { minSlot: 100n });
  assert.deepEqual([got.endpoint, got.contextSlot, got.result.value], [3, 100n, ['ok']]);
  assert.deepEqual(seen, [['rpc-a', 100], ['rpc-b', 100], ['rpc-c', 100], ['rpc-d', 100]]);

  answers['rpc-d'] = (id) => json(id, { context: { slot: '98' }, value: ['old'] });
  await assert.rejects(() => r.call('getMultipleAccounts', [['k'], {}], { minSlot: 100n }), (err) => {
    assert.equal(err.code, 'SLOT_NOT_REACHED');
    assert.equal(err.minSlot, '100');
    assert.deepEqual(err.lagging.map((l) => [l.slot, l.reason]), [[null, 'NO_CONTEXT_SLOT'], ['99', 'BEHIND'], [null, 'HTTP_503'], ['98', 'BEHIND']]);
    assert.ok(!JSON.stringify(err.lagging).includes('SECRET'), 'endpoints are redacted');
    return true;
  });
  assert.deepEqual([exactSlot('12'), exactSlot(12), exactSlot(12n), exactSlot(-1), exactSlot('x'), exactSlot(1.5)], [12n, 12n, 12n, null, null, null]);
});

// ---------------------------------------------------------------------------------------------------------------
// A-R5-1: an exit is never sized from a balance older than the position's newest landing
// ---------------------------------------------------------------------------------------------------------------

test('R5 A-R5-1: after a half take-profit, a full exit reading a failover behind it signs nothing; the remaining 100B sells once the read reaches that slot', async (t) => {
  const w = world();
  const { clock, mint, live } = await opened(t, w, { label: 'r5-half-tp' });
  await live.tick({ force: true });
  const [p0] = live.ledger.list();
  assert.deepEqual([p0.status, p0.heldUnits, p0.lastLandedSlot], ['OPEN', '200000000000', p0.entryLandedSlot]);

  // Half take-profit: sells 100B and lands; the record settles at the exit's landed slot.
  live.ledger.patch(p0.positionId, { exitRequested: { fraction: 'half', reason: 'take_profit', atMs: clock.now } });
  await live.tick({ force: true });
  w.landAll();
  await live.tick({ force: true });
  const halfSlot = w.net.state.slot;
  const [p1] = live.ledger.list();
  assert.deepEqual([p1.status, p1.heldUnits, p1.lastLandedSlot], ['OPEN', '100000000000', halfSlot.toString()]);
  assert.equal(onChainUnits(w, mint), 100_000_000_000n);

  // A trailing stop fires while every confirmed read comes from a node one slot behind the half take-profit (200B).
  w.finality.confirmedLag = 1_000;
  w.finality.confirmedLagSlots = 1;
  // The price drops (a rug): the second sell quotes differently, so its bytes (and signature) differ from the first
  // 100B sell even on the fake chain's constant blockhash.
  w.value.set(mint, 600n);
  live.ledger.patch(p1.positionId, { exitRequested: { fraction: 'all', reason: 'trailing_stop', atMs: clock.now } });
  for (let i = 0; i < 3; i++) {
    clock.now += 1_000;
    await live.flatten('runner_stopped');
  }
  assert.deepEqual(swaps(w), ['BUY:200000000000', 'SELL:100000000000'], 'old code: a doomed SELL:200000000000 was signed and sent');
  const waiting = live.statusFields().live;
  assert.deepEqual(waiting.exitWaitingForSlot, [p1.positionId]);
  const wait = waiting.slotWaits[0];
  assert.deepEqual([wait.status, wait.phase, wait.waitingForSlot, wait.positionStatus], ['EXIT_WAITING_FOR_SLOT', 'PRE_SIGN_READ', halfSlot.toString(), 'OPEN']);
  // both providers (W69 #818 two-provider fixture) serve the lagging read
  assert.deepEqual(wait.laggingEndpoints.map((l) => [l.slot, l.reason]), [[(halfSlot - 1n).toString(), 'BEHIND'], [(halfSlot - 1n).toString(), 'BEHIND']]);
  assert.equal(live.statusFields().live.lastRefusals.at(-1).reason, 'EXIT_WAITING_FOR_SLOT');
  assert.equal(live.ledger.list()[0].status, 'OPEN', 'nothing in flight: the next tick can still sell');

  // The read reaches the half take-profit's slot: the remaining 100B sells, once.
  w.finality.confirmedLag = 0;
  clock.now += 1_000;
  await live.flatten('runner_stopped');
  assert.deepEqual(swaps(w), ['BUY:200000000000', 'SELL:100000000000', 'SELL:100000000000']);
  assert.deepEqual(live.statusFields().live.slotWaits, []);
  w.landAll();
  clock.now += 1_000;
  await live.tick({ force: true });
  assert.deepEqual(live.ledger.list().map((q) => [q.status, q.heldUnits]), [['CLOSED', '0']]);
  assert.equal(onChainUnits(w, mint), 0n);
  assert.deepEqual(swaps(w), ['BUY:200000000000', 'SELL:100000000000', 'SELL:100000000000']);
});

// ---------------------------------------------------------------------------------------------------------------
// A-R5-2A: a stalled first endpoint never hides the healthy second one
// ---------------------------------------------------------------------------------------------------------------

/** rpc1 stalled at slot 100 (nothing exists there, no statuses); rpc2 healthy; the block engine reports bundle landings. */
function stalledFirstRpc(w) {
  const RPC_STALLED = 'https://rpc1-stalled.fake-solana.test/';
  const ctl = { stalled: false, rpc1: 0, rpc2Reads: 0, env: liveEnv({ MEME_JITO_RPC_URLS: `${RPC_STALLED},${F.FAKE_RPC_URL}` }) };
  const inner = w.fetch;
  w.fetch = async (url, init) => {
    const u = String(url);
    const req = typeof init?.body === 'string' ? JSON.parse(init.body) : null;
    if (u === RPC_STALLED) {
      ctl.rpc1 += 1;
      if (ctl.stalled && req?.method === 'getSignatureStatuses') return json(req.id, { context: { slot: 100 }, value: req.params[0].map(() => null) });
      if (ctl.stalled && req?.method === 'getMultipleAccounts') return json(req.id, { context: { slot: 100 }, value: req.params[0].map(() => null) });
      return inner(F.FAKE_RPC_URL, init);
    }
    if (u === F.FAKE_RPC_URL && req?.method === 'getMultipleAccounts') ctl.rpc2Reads += 1;
    if (u === F.FAKE_BLOCK_ENGINE_URL && req?.method === 'getBundleStatuses') {
      // An honest engine: a bundle id (sha256 of its signatures, as the fake network issues it) reports ITS landing only.
      const rows = req.params[0].map((bundleId) => {
        const bundle = w.net.calls.sentBundles.find((b) => createHash('sha256').update(b.sigs.join('')).digest('hex') === bundleId);
        const st = bundle ? w.net.signatureStatuses.get(bundle.sigs[0]) : null;
        return st ? { bundle_id: bundleId, transactions: bundle.sigs, slot: st.slot, confirmation_status: 'confirmed', err: { Ok: null } } : null;
      }).filter(Boolean);
      return json(req.id, { context: { slot: Number(w.net.state.slot) }, value: rows });
    }
    return inner(url, init);
  };
  return ctl;
}

test('R5 A-R5-2A: a stalled first RPC is skipped: the second is read, the position opens and the trailing stop / flatten sell', async (t) => {
  const w = world();
  const ctl = stalledFirstRpc(w);
  const { clock, mint, live } = await opened(t, w, { env: ctl.env, label: 'r5-stalled-rpc1', strategy: 'M2' });
  assert.equal(onChainUnits(w, mint), 200_000_000_000n);
  ctl.stalled = true;
  const rpc2Before = ctl.rpc2Reads;
  clock.now += 1_000;
  await live.tick({ force: true });
  assert.ok(ctl.rpc2Reads > rpc2Before, 'old code: the healthy second RPC was never asked');
  // W69 round 8: a lone non-primary balance decides nothing until the primary has been unable to for PRIMARY_STALL_MS
  assert.equal(live.ledger.list()[0].status, 'PENDING_ENTRY');
  assert.ok(live.statusFields().live.slotWaits[0].laggingEndpoints.some((l) => l.reason === 'UNCORROBORATED'));
  clock.now += PRIMARY_STALL_MS;
  await live.tick({ force: true });
  const [p] = live.ledger.list();
  assert.deepEqual([p.status, p.heldUnits], ['OPEN', '200000000000'], 'old code: stuck PENDING_ENTRY');

  live.ledger.patch(p.positionId, { exitRequested: { fraction: 'all', reason: 'trailing_stop', atMs: clock.now } });
  clock.now += 1_000;
  await live.flatten('runner_stopped');
  assert.deepEqual(swaps(w), ['BUY:200000000000', 'SELL:200000000000'], 'old code: zero exit bundles');
  assert.equal(live.ledger.list()[0].status, 'PENDING_EXIT');
  assert.deepEqual(live.statusFields().live.slotWaits, []);
  w.landAll();
  clock.now += 1_000;
  await live.tick({ force: true });
  // W69 round 9: rpc1 has not advanced for PRIMARY_STALL_MS (the fake chain only moves on landings), so rpc2's lone
  // answer at the sell's landed slot decides at once (round 8 restarted a 20 s wait per decision)
  assert.deepEqual(live.ledger.list().map((q) => [q.status, q.heldUnits]), [['CLOSED', '0']]);
});

test('R5 risk reductions: while EVERY endpoint lags, flatten keeps re-trying each tick and status says EXIT_WAITING_FOR_SLOT (slot + lagging endpoints); it sells once one catches up', async (t) => {
  const w = world();
  const events = [];
  const RPC_B = 'https://rpc-b-lagging.fake-solana.test/';
  const env = liveEnv({ MEME_JITO_RPC_URLS: `${F.FAKE_RPC_URL},${RPC_B}` });
  const lag = { on: false, rpcB: 0 };
  const inner = w.fetch;
  w.fetch = async (url, init) => {
    const req = typeof init?.body === 'string' ? JSON.parse(init.body) : null;
    if (String(url) === RPC_B) {
      lag.rpcB += 1;
      if (req?.method === 'getMultipleAccounts') return json(req.id, { context: { slot: 7 }, value: req.params[0].map(() => null) });
      return inner(F.FAKE_RPC_URL, init);
    }
    return inner(url, init);
  };
  const { clock, live } = await opened(t, w, { env, label: 'r5-all-lag', onEvent: (type, fields) => events.push([type, fields]) });
  const landed = w.net.state.slot;
  w.finality.confirmedLag = 1_000; // the first endpoint answers one slot behind the buy
  w.finality.confirmedLagSlots = 1;
  for (let i = 0; i < 3; i++) {
    clock.now += 1_000;
    const before = lag.rpcB;
    assert.equal(await live.flatten('runner_stopped'), 1);
    assert.ok(lag.rpcB > before, 'every flatten tick asks the endpoints again');
  }
  const [p] = live.ledger.list();
  assert.deepEqual([p.status, p.exitRequested?.reason], ['PENDING_ENTRY', 'runner_stopped']);
  assert.deepEqual(swaps(w), ['BUY:200000000000'], 'never sells blind');
  const [wait] = live.statusFields().live.slotWaits;
  assert.deepEqual([wait.status, wait.phase, wait.waitingForSlot, wait.exitReason], ['EXIT_WAITING_FOR_SLOT', 'ENTRY_READ', landed.toString(), 'runner_stopped']);
  assert.deepEqual(wait.laggingEndpoints.map((l) => [l.slot, l.reason]), [[(landed - 1n).toString(), 'BEHIND'], ['7', 'BEHIND']]);
  assert.ok(wait.tries >= 3);
  assert.deepEqual(events.filter(([type]) => type === 'LIVE_EXIT_WAITING_FOR_SLOT').map(([, f]) => f.waitingForSlot), [landed.toString()], 'surfaced once per episode');

  w.finality.confirmedLag = 0;
  clock.now += 1_000;
  await live.flatten('runner_stopped');
  assert.deepEqual(swaps(w), ['BUY:200000000000', 'SELL:200000000000']);
  assert.deepEqual(live.statusFields().live.exitWaitingForSlot, []);
});

// ---------------------------------------------------------------------------------------------------------------
// A-R5-2B: a landing without a slot on its first poll is resolved, never final-and-unjudged
// ---------------------------------------------------------------------------------------------------------------

test('R5 A-R5-2B: a missing slot on the first poll is resolved from getTransaction; the position opens and flatten sells', async (t) => {
  const w = world();
  const { clock, mint, live } = await opened(t, w, { label: 'r5-missing-slot', strategy: 'M2' });
  const entrySig = live.ledger.list()[0].entryTxSignature;
  const realSlot = w.net.signatureStatuses.get(entrySig).slot;
  delete w.net.signatureStatuses.get(entrySig).slot;
  clock.now += 1_000;
  await live.tick({ force: true });
  assert.equal(live.journal.get(entrySig).landed.slot, '', 'the journal recorded the slot-less landing (shared broadcaster)');
  const [p] = live.ledger.list();
  assert.deepEqual([p.status, p.entryLandedSlot, p.lastLandedSlot], ['OPEN', String(realSlot), String(realSlot)], 'old code: PENDING_ENTRY forever');
  assert.ok(live.statusFields().live.stats.landedSlotResolved >= 1);

  clock.now += 5_000;
  await live.flatten('runner_stopped');
  assert.deepEqual(swaps(w), ['BUY:200000000000', 'SELL:200000000000'], 'old code: no exit bundle');
  w.landAll();
  clock.now += 1_000;
  await live.tick({ force: true });
  assert.deepEqual(live.ledger.list().map((q) => q.status), ['CLOSED']);
  assert.equal(onChainUnits(w, mint), 0n);
});

test('R5 A-R5-2B: with getTransaction not confirmed anywhere yet the position waits (EXIT_WAITING_FOR_SLOT), re-polled each tick, then resolves', async (t) => {
  const w = world();
  const asked = [];
  const inner = w.fetch;
  w.fetch = async (url, init) => {
    if (typeof init?.body === 'string' && init.body.includes('"getTransaction"')) asked.push(JSON.parse(init.body).params[0]);
    return inner(url, init);
  };
  const { clock, live } = await opened(t, w, { label: 'r5-slot-later' });
  const entrySig = live.ledger.list()[0].entryTxSignature;
  delete w.net.signatureStatuses.get(entrySig).slot;
  w.hiddenTx.add(entrySig);
  for (let i = 0; i < 2; i++) {
    clock.now += 2_000;
    const before = asked.filter((sig) => sig === entrySig).length;
    await live.flatten('runner_stopped');
    assert.ok(asked.filter((sig) => sig === entrySig).length > before, 'the landing is re-polled every tick');
  }
  const [p] = live.ledger.list();
  assert.equal(p.status, 'PENDING_ENTRY');
  const [wait] = live.statusFields().live.slotWaits;
  assert.deepEqual([wait.status, wait.phase, wait.waitingForSlot], ['EXIT_WAITING_FOR_SLOT', 'ENTRY_SLOT_UNKNOWN', null]);
  assert.deepEqual(swaps(w), ['BUY:200000000000']);

  w.hiddenTx.clear();
  clock.now += 2_000;
  await live.flatten('runner_stopped');
  assert.deepEqual(live.ledger.list().map((q) => q.status), ['PENDING_EXIT']);
  assert.deepEqual(swaps(w), ['BUY:200000000000', 'SELL:200000000000']);
});

// ---------------------------------------------------------------------------------------------------------------
// The executor's own pre-state read is held to the newest landing too
// ---------------------------------------------------------------------------------------------------------------

test('R5: the executor pre-state read (guard balances) never trusts an endpoint below the newest landed slot', async (t) => {
  const w = world();
  const ctl = stalledFirstRpc(w);
  const { live } = await opened(t, w, { env: ctl.env, label: 'r5-prestate-floor' });
  await live.tick({ force: true });
  assert.equal(live.ledger.list()[0].status, 'OPEN');
  assert.match(live.statusFields().live.slotFloor, /^\d+$/);
  ctl.stalled = true;
  const res = await live.rpc.getMultipleAccounts([S.SYSTEM_PROGRAM_ID], { encoding: 'base64', commitment: 'processed' });
  assert.ok(BigInt(res.context.slot) >= BigInt(live.statusFields().live.slotFloor), 'old code: the stalled endpoint answered slot 100');
});
