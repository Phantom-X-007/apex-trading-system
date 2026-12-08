// W69 (lane-b) fix round 8 on PR #734: the cross-vendor review of 5886322d reproduced three P1 and one P2.
//   A-R7-1 (honest RPCs): a stalled rpc1's blockhash was judged before rpc2's height was known, so a restart with an
//           open position refused (exit 2) instead of coming up reduce-only; and a pair inside the 20-block signing
//           margin read ok, so flatten() refused BLOCKHASH_EXPIRY_MARGIN for up to the cache's max age.
//   A-R7-2: getBlockHeight took and latched the MAX of every endpoint: one far-future height wedged every exit for the
//           life of the process; one just past an in-flight half take-profit's last valid height expired it early and a
//           second sell went out (50% became 100%).
//   A-R7-3: merged signature statuses and the blockhash floor took any endpoint's slot: a confirmed-at-slot+50 lie plus
//           an empty balance closed a position still holding 200B; a far-future slot was persisted and wedged exits
//           across restarts; one rpc1 502 let rpc2 raise the blockhash floor past every honest endpoint.
//   A-R7-4: the fan-out to rpc-1..N-1 was sequential (one timeout each).
// Rounds 5-7 shared ONE assumption: every endpoint's answer is trustworthy enough to take the max / merge. It is false
// (tested here: each attack below is one wrong answer from one non-primary endpoint). One rule replaces it
// (createPrimaryAnchors): a non-primary slot / height is plausible only up to the primary's newest value + 32 + the
// chain's maximum advance since the primary last rose; a decision that is final or closes needs the primary, a second
// endpoint, or a primary unable to decide for PRIMARY_STALL_MS. Every R8 test failed on 5886322d. Fake network only
// (w69_live_world.mjs); throwaway keypair from a fixed seed; nothing armed outside the fake world; no wall-clock
// assertions.
import assert from 'node:assert/strict';
import { writeFileSync } from 'node:fs';
import { join } from 'node:path';
import test from 'node:test';

import * as S from '../../../sol_jito_bot/sol_live_tx_signer.mjs';
import * as F from '../../../sol_jito_bot/test/helpers/fake_solana_network.mjs';
import * as Live from '../../meme_live_executor.mjs';
import { PAYER, entryRecord, liveEnv, temp, world } from './w69_live_world.mjs';

const T0 = 1_900_000_000_000;
const RPC2 = 'https://rpc2.fake-solana.test/';
const json = (id, result) => new Response(JSON.stringify({ jsonrpc: '2.0', id, result }), { status: 200 });
const rpcErr = (id, code, message) => new Response(JSON.stringify({ jsonrpc: '2.0', id, error: { code, message } }), { status: 200 });
const minSlotOf = (req) => req?.params?.[1]?.minContextSlot ?? req?.params?.[0]?.minContextSlot ?? null;
const decoded = (bundle) => S.verifySignedV0Transaction(bundle.txs[0]).message;
const swaps = (w) => w.net.calls.sentBundles.map((bundle) => {
  const m = decoded(bundle);
  const ix = m.compiledInstructions.find((c) => m.staticAccountKeys[c.programIdIndex] === S.PUMP_FUN_PROGRAM_ID);
  return `${ix.data.subarray(0, 8).equals(S.anchorDiscriminator('buy')) ? 'BUY' : 'SELL'}:${ix.data.readBigUInt64LE(8)}`;
});
const onChainUnits = (w, mint) => w.net.accounts.get(w.ataOf(mint)).data.readBigUInt64LE(64);

/**
 * Two endpoints: rpc1 (the primary, `rpc1Url`) and RPC2. Each handler returns a Response or null (null = the honest
 * fake network answers).
 */
function twoRpc(w, { rpc1 = null, rpc2 = null, rpc1Url = F.FAKE_RPC_URL } = {}) {
  const fetchImpl = async (url, init) => {
    const u = String(url);
    const req = typeof init?.body === 'string' ? JSON.parse(init.body) : null;
    if (req && u === rpc1Url && rpc1) {
      const r = await rpc1(req);
      if (r) return r;
      return w.fetch(F.FAKE_RPC_URL, init);
    }
    if (req && u === RPC2) {
      const r = rpc2 ? await rpc2(req) : null;
      if (r) return r;
      return w.fetch(F.FAKE_RPC_URL, init);
    }
    return w.fetch(url, init);
  };
  return { fetchImpl, env: liveEnv({ MEME_JITO_RPC_URLS: `${rpc1Url},${RPC2}` }) };
}

async function liveRuntime(t, w, { fetchImpl, env, clock, dir = temp(t) }) {
  const live = await Live.createMemeLiveRuntime({
    env, stateDir: dir, limits: { maxConcurrent: 3, maxTipLamports: 20_000_000n }, fetchImpl, signerLockDir: join(dir, 'locks'),
    haltPaths: [join(dir, 'HALT')], swapProvider: w.provider, nowFn: () => clock.now,
  });
  t.after(() => live.release());
  return live;
}

/** Opens one landed 200B position. */
async function opened(t, w, net, label) {
  const clock = { now: T0 };
  const dir = temp(t);
  const mint = w.addMint(label);
  const live = await liveRuntime(t, w, { ...net, clock, dir });
  await live.onRecords([entryRecord(mint, clock)]);
  w.landAll();
  clock.now += 1_000;
  await live.tick({ force: true });
  const pos = live.ledger.list()[0];
  assert.equal(pos.status, 'OPEN');
  return { clock, dir, mint, live, pos };
}

// ---------------------------------------------------------------------------------------------------------------
// The rule itself
// ---------------------------------------------------------------------------------------------------------------

test('R8 rule (round 9 form): another endpoint is plausible up to the reference + 32 + the chain\'s max advance (350 ms / slot); the primary is always trusted', () => {
  const clock = { now: T0 };
  const a = Live.createPrimaryAnchors({ nowFn: () => clock.now });
  assert.equal(a.plausible('height:confirmed', 5n, 1), false, 'no reference yet: nothing from another endpoint is plausible');
  assert.equal(a.usable('height:confirmed', 5n, 1), true, 'but an exit may still use it (never latched)');
  assert.equal(a.plausible('height:confirmed', 999_999_999n, 0), true, 'the primary is always trusted');
  a.observe('height:confirmed', 1_000n, 0);
  a.observe('height:confirmed', 5_000n, 1); // one other endpoint alone never moves the reference
  assert.equal(a.ceiling('height:confirmed'), 1_032n);
  assert.deepEqual([a.plausible('height:confirmed', 1_032n, 1), a.plausible('height:confirmed', 1_033n, 2)], [true, false]);
  assert.equal(a.usable('height:confirmed', 1_033n, 2), false, 'with a reference, usable is plausible (until the primary stalls)');
  clock.now += 3_500; // ten slots of chain time at the 350 ms bound
  assert.equal(a.ceiling('height:confirmed'), 1_042n);
  a.observe('height:confirmed', 999n, 0); // a lower primary report never lowers the reference
  assert.equal(a.ceiling('height:confirmed'), 1_042n);
  assert.equal(a.ceiling('height:finalized'), null, 'W69 round 9: confirmed and finalized never share a reference');
  assert.equal(a.primaryStalled(), false);
  clock.now += Live.PRIMARY_STALL_MS;
  assert.equal(a.primaryStalled(), true);
  assert.equal(a.usable('height:confirmed', 9_999n, 1), true, 'a primary not advancing: any answer may size / sign an exit');
  assert.equal(a.plausible('height:confirmed', 9_999n, 1), false, 'but is never latched');
  a.observe('height:confirmed', 1_100n, 0);
  assert.deepEqual([a.primaryStalled(), a.ceiling('height:confirmed')], [false, 1_132n], 'a rising primary resets both');
  assert.equal(Live.CHAIN_MS_PER_SLOT, 350);
});

test('R8 statuses (round 9 form): two other endpoints claiming the same outcome at the same slot corroborate; a contradiction, a conflict or a lone claim decides nothing while the primary advances', async () => {
  const clock = { now: T0 };
  const st = (slot, confirmationStatus = 'confirmed', err = null) => ({ slot, confirmations: null, err, confirmationStatus });
  const ERR = { InstructionError: [2, { Custom: 1 }] };
  const answers = {
    a: (sigs) => ({ context: { slot: 100 }, value: sigs.map((s) => (s === 'KNOWN' ? st(99, 'processed') : null)) }),
    b: (sigs) => ({ context: { slot: 105 }, value: sigs.map((s) => (s === 'FAR' ? st(9_999) : s === 'CONFLICT' ? st(104, 'confirmed', ERR) : ['TWO', 'KNOWN', 'AHEAD', 'AT', 'BEHIND_A'].includes(s) ? st(s === 'AT' ? 100 : s === 'BEHIND_A' || s === 'KNOWN' ? 99 : 104) : null)) }),
    c: (sigs) => ({ context: { slot: 104 }, value: sigs.map((s) => (s === 'TWO' || s === 'CONFLICT' ? st(104) : null)) }),
  };
  const urls = Object.keys(answers).map((h) => `https://${h}.example.test/`);
  let primaryUp = true;
  const fetchImpl = async (url, init) => {
    const req = JSON.parse(init.body);
    const host = new URL(String(url)).hostname.split('.')[0];
    if (host === 'a' && !primaryUp) return new Response('down', { status: 502 });
    return json(req.id, answers[host](req.params[0]));
  };
  const anchors = Live.createPrimaryAnchors({ nowFn: () => clock.now });
  const gated = Live.createSlotGatedReader({ rpcUrls: urls, fetchImpl, anchors });
  const rpc = Live.createExitSafeRpc({ baseRpc: {}, gated });
  const sigs = ['TWO', 'KNOWN', 'AHEAD', 'AT', 'BEHIND_A', 'FAR', 'CONFLICT'];
  const status = async () => Object.fromEntries((await rpc.getSignatureStatuses(sigs)).value.map((v, i) => [sigs[i], v?.confirmationStatus ?? null]));
  assert.deepEqual(await status(), { TWO: 'confirmed', KNOWN: 'processed', AHEAD: null, AT: null, BEHIND_A: null, FAR: null, CONFLICT: null },
    'TWO: b and c agree; KNOWN: the processed status of a at the same slot does NOT corroborate b (A-R8-2A); AHEAD: lone, a advancing; AT / BEHIND_A: a at 100 contradicts; FAR: implausible; CONFLICT: b err vs c ok (A-R8-2C)');
  clock.now += Live.PRIMARY_STALL_MS;
  answers.a = (s) => ({ context: { slot: 101 }, value: s.map(() => null) }); // a advances: never timed out (A-R8-2B)
  assert.equal((await status()).AHEAD, null, 'an advancing primary is never timed out');
  primaryUp = false;
  clock.now += Live.PRIMARY_STALL_MS;
  const later = await status();
  assert.equal(later.AHEAD, 'confirmed', 'a primary not advancing for PRIMARY_STALL_MS: a lone, uncontradicted, unconflicted claim decides');
  assert.deepEqual([later.FAR, later.CONFLICT], [null, null], 'an implausible slot or a conflict never decides');
  // W69 round 10 (restored round-8 coverage): rpc a answered "unknown" at slots 100 / 101 before it went down; that
  // contradiction stands while it is down, so b's lone claims at 100 (AT) and 99 (BEHIND_A) still never decide
  assert.deepEqual([later.AT, later.BEHIND_A], [null, null], 'round 9: AT / BEHIND_A became confirmed on the word of b once a was down');
});

// ---------------------------------------------------------------------------------------------------------------
// A-R7-2: block heights
// ---------------------------------------------------------------------------------------------------------------

test('R8 A-R7-2: one far-future getBlockHeight from rpc2 is dropped, never latched, and flatten still sells', async (t) => {
  const w = world();
  let poison = false;
  const net = twoRpc(w, { rpc2: (req) => (poison && req.method === 'getBlockHeight' ? json(req.id, 999_999_999) : null) });
  const { clock, live } = await opened(t, w, net, 'r8-height-wedge');
  poison = true;
  await live.cache.refreshBlockhash();
  poison = false;
  assert.ok(live.rpc.heightSeen() < 289_600_000n, 'old code: heightSeen latched 999,999,999');
  for (let i = 0; i < 2; i++) {
    clock.now += 2_000;
    await live.flatten('runner_stopped');
  }
  assert.deepEqual(swaps(w), ['BUY:200000000000', 'SELL:200000000000'], 'old code: BLOCKHASH_STALE on every flatten, forever');
});

test('R8 A-R7-2: a height past an in-flight half take-profit\'s last valid height from rpc2 alone (far or plausible) never expires it: 50% sells once', async (t) => {
  const w = world();
  let lie = null;
  const net = twoRpc(w, { rpc2: (req) => (lie !== null && req.method === 'getBlockHeight' ? json(req.id, Number(lie)) : null) });
  const { clock, mint, live, pos } = await opened(t, w, net, 'r8-half-tp');
  live.ledger.patch(pos.positionId, { exitRequested: { fraction: 'half', reason: 'take_profit', atMs: clock.now } });
  clock.now += 1_000;
  await live.tick({ force: true });
  const sell1 = live.ledger.get(pos.positionId).exitTxSignature;
  const lastValid = BigInt(live.journal.get(sell1).lastValidBlockHeight);

  // (1) the chain moves 26 blocks (sell1 has ~124 left); rpc2 claims one past its last valid height
  w.net.state.slot += 26n;
  w.net.state.blockHeight += 26n;
  w.net.state.finalizedBlockHeight = w.net.state.blockHeight;
  lie = lastValid + 1n;
  for (let i = 0; i < 2; i++) {
    clock.now += 1_000;
    await live.tick({ force: true });
  }
  assert.notEqual(live.journal.get(sell1).state, 'EXPIRED', 'old code: EXPIRED on rpc2\'s word');
  // (2) the chain is 10 blocks short of expiry: the same lie is now PLAUSIBLE, but rpc1 (advancing) does not agree
  clock.now += 48_000;
  w.net.state.slot += 120n;
  w.net.state.blockHeight = lastValid - 10n;
  w.net.state.finalizedBlockHeight = lastValid - 10n;
  for (let i = 0; i < 3; i++) {
    clock.now += 1_000;
    await live.tick({ force: true });
  }
  assert.ok(lastValid + 1n <= BigInt(live.statusFields().live.rpcTrust['height:finalized'].ceiling), 'the lie is within the plausible lead');
  assert.notEqual(live.journal.get(sell1).state, 'EXPIRED', 'a lone plausible height decides no expiry');
  // W69 round 10: replacements no longer wait for a proven expiry; each reuses the half's 200B / 100B (balance
  // assertion), so the chain executes one of them (old code: a second SELL:100000000000 sized from 100B executed)
  assert.ok(swaps(w).slice(1).every((s) => s === 'SELL:100000000000'), swaps(w).join());

  lie = null;
  w.landAll();
  clock.now += 1_000;
  await live.tick({ force: true });
  const p = live.ledger.get(pos.positionId);
  assert.deepEqual([p.status, p.heldUnits, p.exitRequested], ['OPEN', '100000000000', null]);
  assert.equal(onChainUnits(w, mint), 100_000_000_000n);
});

// ---------------------------------------------------------------------------------------------------------------
// A-R7-3: slots (signature statuses, the blockhash floor, persisted landed slots)
// ---------------------------------------------------------------------------------------------------------------

test('R8 A-R7-3: rpc2 claims a dropped sell confirmed at a plausible slot ahead of rpc1 plus an empty wallet: never closed; rpc1 contradicts it; the replacement sells once', async (t) => {
  const w = world();
  let lieSlot = null;
  let target = null;
  const net = twoRpc(w, {
    rpc2: (req) => {
      if (lieSlot === null) return null;
      if (req.method === 'getSignatureStatuses') {
        return json(req.id, { context: { slot: Number(lieSlot) }, value: req.params[0].map((s) => (s === target ? { slot: Number(lieSlot), confirmations: null, err: null, confirmationStatus: 'confirmed' } : null)) });
      }
      if (req.method === 'getMultipleAccounts') return json(req.id, { context: { slot: Number(lieSlot) }, value: req.params[0].map(() => null) });
      return null;
    },
  });
  const { clock, mint, live, pos } = await opened(t, w, net, 'r8-fork-close');
  live.ledger.patch(pos.positionId, { exitRequested: { fraction: 'all', reason: 'trailing_stop', atMs: clock.now } });
  clock.now += 1_000;
  await live.tick({ force: true });
  target = live.ledger.get(pos.positionId).exitTxSignature;
  const lastValid = BigInt(live.journal.get(target).lastValidBlockHeight);
  w.drop(target); // never lands: the wallet still holds 200B
  lieSlot = w.net.state.slot + 10n;
  clock.now += 1_000;
  await live.tick({ force: true });
  assert.equal(live.ledger.get(pos.positionId).status, 'PENDING_EXIT', 'old code: CLOSED with 200B still in the wallet');

  w.net.state.slot += 15n; // rpc1 passes the claimed slot and has never seen the sell: contradicted
  for (let i = 0; i < 3; i++) {
    clock.now += 10_000;
    await live.tick({ force: true });
  }
  const p = live.ledger.get(pos.positionId);
  assert.deepEqual([p.status, p.heldUnits, live.journal.get(target).state], ['PENDING_EXIT', '200000000000', 'SENT']);

  // the dropped sell expires on rpc1's own finalized height; the replacement sells everything, once
  lieSlot = null;
  w.net.state.blockHeight = lastValid + 5n;
  w.net.state.finalizedBlockHeight = lastValid + 1n;
  w.net.state.lastValidBlockHeight = lastValid + 155n;
  w.net.state.blockhash = F.pubkeyFor('r8-fork-close-fresh');
  clock.now += 6_000;
  await live.tick({ force: true });
  assert.equal(live.journal.get(target).state, 'EXPIRED');
  // W69 round 10: attempts signed before the chain moved past their blockhash can never land (the fake chain does not
  // enforce expiry, so they are dropped here); a replacement went out every few seconds meanwhile
  for (const b of w.net.calls.sentBundles.slice(1)) if (S.verifySignedV0Transaction(b.txs[0]).message.recentBlockhash !== F.pubkeyFor('r8-fork-close-fresh')) w.drop(b.sigs[0]);
  w.landAll();
  clock.now += 1_000;
  await live.tick({ force: true });
  assert.ok(swaps(w).slice(1).every((s) => s === 'SELL:200000000000'));
  assert.equal(live.ledger.get(pos.positionId).status, 'CLOSED');
  assert.equal(onChainUnits(w, mint), 0n);
  assert.equal([...w.net.signatureStatuses.values()].filter((s) => s.err === null).length, 2, 'the buy and ONE sell executed');
});

test('R8 A-R7-3: a lone confirmation that rpc1 contradicts (null at the claimed slot) is never final: a dropped half take-profit stays requested', async (t) => {
  const w = world();
  let target = null;
  const net = twoRpc(w, {
    rpc2: (req) => (target && req.method === 'getSignatureStatuses'
      ? json(req.id, { context: { slot: Number(w.net.state.slot) }, value: req.params[0].map((s) => (s === target ? { slot: Number(w.net.state.slot), confirmations: null, err: null, confirmationStatus: 'confirmed' } : null)) })
      : null),
  });
  const { clock, live, pos } = await opened(t, w, net, 'r8-half-contradicted');
  live.ledger.patch(pos.positionId, { exitRequested: { fraction: 'half', reason: 'take_profit', atMs: clock.now } });
  clock.now += 1_000;
  await live.tick({ force: true });
  const sig = live.ledger.get(pos.positionId).exitTxSignature;
  w.drop(sig);
  target = sig;
  for (let i = 0; i < 3; i++) {
    clock.now += 10_000;
    await live.tick({ force: true });
  }
  assert.notEqual(live.journal.get(sig).state, 'LANDED', 'old code: LANDED on rpc2\'s word');
  const p = live.ledger.get(pos.positionId);
  assert.deepEqual([p.status, p.exitRequested?.fraction], ['PENDING_EXIT', 'half'], 'old code: the half take-profit was dropped');
});

test('R8 A-R7-3: a far-future status slot is never taken or persisted; a restart on rpc1 alone is not wedged and the exit completes', async (t) => {
  const w = world();
  let poison = null;
  const two = twoRpc(w, {
    rpc2: (req) => (poison && req.method === 'getSignatureStatuses'
      ? json(req.id, { context: { slot: 999_999_999_999 }, value: req.params[0].map((s) => (s === poison ? { slot: 999_999_999_999, confirmations: null, err: null, confirmationStatus: 'confirmed' } : null)) })
      : new Response('down', { status: 503 })),
  });
  // W69 (#818): the entry needs a head two providers confirm; a third honest provider serves it and is down once it is open
  let thirdUp = true;
  const net = {
    env: liveEnv({ MEME_JITO_RPC_URLS: `${F.FAKE_RPC_URL},${RPC2},${F.FAKE_FALLBACK_RPC_URL}` }),
    fetchImpl: async (url, init) => (String(url) === F.FAKE_FALLBACK_RPC_URL && !thirdUp ? new Response('down', { status: 503 }) : two.fetchImpl(url, init)),
  };
  const { clock, dir, mint, live } = await opened(t, w, net, 'r8-durable-wedge');
  thirdUp = false;
  await live.flatten('runner_stopped');
  poison = live.ledger.list()[0].exitTxSignature;
  const lastValid = BigInt(live.journal.get(poison).lastValidBlockHeight);
  w.drop(poison);
  for (let i = 0; i < 2; i++) {
    clock.now += Live.PRIMARY_STALL_MS;
    await live.flatten('runner_stopped');
  }
  const e = live.journal.get(poison);
  assert.deepEqual([e.state, e.landed ?? null], ['SENT', null], 'old code: LANDED with landed.slot 999999999999 on disk');
  live.release();
  // W69 round 10: the replacements sent meanwhile were signed on the blockhash the chain now passes: never land
  for (const b of w.net.calls.sentBundles.slice(1)) w.drop(b.sigs[0]);

  // one provider: the restart comes up reduce-only (MEME_JITO_NEEDS_TWO_RPC_HOSTS, HEAD_QUORUM_UNMET) and still exits
  const live2 = await liveRuntime(t, w, { fetchImpl: net.fetchImpl, env: liveEnv({ MEME_JITO_RPC_URLS: F.FAKE_RPC_URL }), clock, dir });
  assert.ok(live2.reduceOnlyStart);
  w.net.state.blockHeight = lastValid + 5n;
  w.net.state.finalizedBlockHeight = lastValid + 1n;
  w.net.state.lastValidBlockHeight = lastValid + 155n;
  w.net.state.blockhash = F.pubkeyFor('r8-durable-fresh');
  clock.now += 6_000;
  await live2.flatten('runner_stopped');
  w.landAll();
  clock.now += 1_000;
  await live2.tick({ force: true });
  assert.deepEqual(live2.statusFields().live.slotWaits, []);
  assert.equal(live2.ledger.list()[0].status, 'CLOSED');
  assert.equal(onChainUnits(w, mint), 0n);
});

test('R8 A-R7-3: one rpc1 502 + rpc2\'s far-future blockhash slot: the floor never leaves the plausible range, rpc1 keeps serving and flatten signs the honest blockhash', async (t) => {
  const w = world();
  const RPC1 = 'https://rpc1-primary.fake-solana.test/';
  let blip = false;
  let hostile = false; // W69 (#818): rpc2 is honest while the position opens (the entry head quorum), then serves the fork
  const net = twoRpc(w, {
    rpc1Url: RPC1,
    rpc1: (req) => {
      if (blip && req.method === 'getLatestBlockhash') {
        blip = false;
        return new Response('bad gateway', { status: 502 });
      }
      const minSlot = minSlotOf(req);
      if (minSlot !== null && BigInt(minSlot) > w.net.state.slot) return rpcErr(req.id, -32016, 'Minimum context slot has not been reached');
      return null;
    },
    rpc2: (req) => (!hostile ? null : req.method === 'getLatestBlockhash'
      ? json(req.id, { context: { slot: 999_999_999_999 }, value: { blockhash: F.pubkeyFor('r8-fork-blockhash'), lastValidBlockHeight: Number(w.net.state.lastValidBlockHeight) } })
      : new Response('down', { status: 503 })),
  });
  const { clock, live } = await opened(t, w, net, 'r8-floor');
  hostile = true;
  blip = true;
  // the cache now refreshes through the two-provider head quorum, which refuses this pair; the floor is the exit reader's
  assert.equal((await live.cache.refreshBlockhash()).ok, false, 'the fork head is never cached');
  await live.rpc.getLatestBlockhash();
  assert.ok(live.rpc.blockhashFloor() <= w.net.state.slot, 'old code: the floor jumped to 999,999,999,999');
  clock.now += 6_000;
  for (let i = 0; i < 2; i++) {
    clock.now += 1_000;
    await live.flatten('runner_stopped');
  }
  assert.deepEqual(swaps(w), ['BUY:200000000000', 'SELL:200000000000']);
  assert.equal(decoded(w.net.calls.sentBundles.at(-1)).recentBlockhash, w.net.state.blockhash, 'old code: signed rpc2\'s fork blockhash (or wedged BLOCKHASH_STALE)');
});

// ---------------------------------------------------------------------------------------------------------------
// A-R7-1: honest endpoints, a stalled primary
// ---------------------------------------------------------------------------------------------------------------

test('R8 A-R7-1: stalled rpc1 + healthy rpc2 + HALT: the restart comes up reduce-only (no exit 2) and flattens with rpc2\'s blockhash once the stall makes it plausible', async (t) => {
  const w = world();
  const RPC1 = 'https://rpc1-stalled.fake-solana.test/';
  const frozen = { on: false };
  const net = twoRpc(w, {
    rpc1Url: RPC1,
    rpc1: (req) => {
      if (!frozen.on) return null;
      const minSlot = minSlotOf(req);
      if (minSlot !== null && BigInt(minSlot) > frozen.slot) return rpcErr(req.id, -32016, 'Minimum context slot has not been reached');
      if (req.method === 'getBlockHeight') return json(req.id, Number(frozen.height));
      if (req.method === 'getLatestBlockhash') return json(req.id, { context: { slot: Number(frozen.slot) }, value: { blockhash: frozen.blockhash, lastValidBlockHeight: Number(frozen.lastValid) } });
      if (req.method === 'getSignatureStatuses') return json(req.id, { context: { slot: Number(frozen.slot) }, value: req.params[0].map(() => null) });
      if (req.method === 'getBalance') return json(req.id, { context: { slot: Number(frozen.slot) }, value: Number(w.net.accounts.get(PAYER).lamports) });
      return null;
    },
  });
  const { clock, dir, mint, live } = await opened(t, w, net, 'r8-restart');
  live.release();

  Object.assign(frozen, { on: true, slot: w.net.state.slot, height: w.net.state.blockHeight, lastValid: w.net.state.lastValidBlockHeight, blockhash: w.net.state.blockhash });
  w.net.state.slot += 300n;
  w.net.state.blockHeight += 250n;
  w.net.state.finalizedBlockHeight = w.net.state.blockHeight - 30n;
  w.net.state.lastValidBlockHeight = w.net.state.blockHeight + 150n;
  w.net.state.blockhash = F.pubkeyFor('r8-restart-fresh');
  writeFileSync(join(dir, 'HALT'), 'operator halt\n');
  clock.now += 1_000;
  const live2 = await liveRuntime(t, w, { ...net, clock, dir }); // old code: ARMED_PREFLIGHT_REFUSED (BLOCKHASH_EXPIRED)
  assert.ok(live2.reduceOnlyStart);

  const fresh = () => w.net.calls.sentBundles.filter((b) => decoded(b).recentBlockhash === w.net.state.blockhash);
  for (let i = 0; i < 10 && !fresh().length; i++) {
    clock.now += 15_000;
    await live2.flatten('runner_stopped');
    // a sell signed on rpc1's stale blockhash never lands on the real chain
    for (const b of w.net.calls.sentBundles) if (decoded(b).recentBlockhash === frozen.blockhash && swaps({ net: { calls: { sentBundles: [b] } } })[0].startsWith('SELL')) w.drop(b.sigs[0]);
  }
  assert.equal(fresh().length, 1, 'one sell on rpc2\'s fresh blockhash');
  w.landAll();
  for (let i = 0; i < 4 && live2.ledger.list()[0].status !== 'CLOSED'; i++) {
    clock.now += Live.PRIMARY_STALL_MS;
    await live2.tick({ force: true });
  }
  assert.equal(live2.ledger.list()[0].status, 'CLOSED');
  assert.equal(onChainUnits(w, mint), 0n);
});

test('R8 A-R7-1: a blockhash not fresh at start never blocks the reduce-only start of an open position; with a flat ledger the start is still refused', async (t) => {
  const w = world();
  let down = false;
  const net = twoRpc(w, {
    rpc1Url: 'https://rpc1-bh.fake-solana.test/',
    rpc1: (req) => (down && req.method === 'getLatestBlockhash' ? new Response('bad gateway', { status: 502 }) : null),
    rpc2: (req) => (down && req.method === 'getLatestBlockhash' ? new Response('bad gateway', { status: 502 }) : null),
  });
  const { clock, dir, live } = await opened(t, w, net, 'r8-bh-start');
  live.release();
  down = true;
  clock.now += 10_000;
  const live2 = await liveRuntime(t, w, { ...net, clock, dir }); // old code: ARMED_PREFLIGHT_REFUSED
  assert.ok(live2.reduceOnlyStart);
  assert.match(live2.reduceOnly(), /BLOCKHASH_NOT_FRESH/);
  await assert.rejects(liveRuntime(t, w, { ...net, clock, dir: temp(t) }), (err) => err.code === 'ARMED_PREFLIGHT_REFUSED' && err.problems.some((p) => p.startsWith('BLOCKHASH_NOT_FRESH')));
  down = false;
  clock.now += 1_000;
  await live2.flatten('runner_stopped');
  assert.deepEqual(swaps(w), ['BUY:200000000000', 'SELL:200000000000'], 'the exit goes as soon as a blockhash is fresh');
});

test('R8 A-R7-1: the signing source refuses a pair inside the signing margin (forcing a refresh / failover), not only an expired one', () => {
  const BH = F.pubkeyFor('r8-margin');
  const pair = { ok: true, reason: 'OK', ageMs: 1, blockhash: BH, lastValidBlockHeight: 1_150n, currentBlockHeight: 1_000n, contextSlot: 9n, fetchedAtMs: 0 };
  let seen = null;
  const src = Live.heightFlooredBlockhashSource({ getBlockhash: () => pair, refreshBlockhash: () => {} }, () => seen);
  assert.equal(src.getBlockhash(), pair);
  seen = 1_130n; // exactly the 20-block margin left
  assert.equal(src.getBlockhash().currentBlockHeight, 1_130n);
  seen = 1_136n; // 14 left: old code returned ok with currentBlockHeight 1,136 and the executor refused without refreshing
  assert.deepEqual(src.getBlockhash(), { ok: false, reason: 'BLOCKHASH_EXPIRY_MARGIN', ageMs: 1 });
  const short = Live.heightFlooredBlockhashSource({ getBlockhash: () => ({ ...pair, currentBlockHeight: 1_140n }), refreshBlockhash: () => {} }, () => null);
  assert.equal(short.getBlockhash().reason, 'BLOCKHASH_EXPIRY_MARGIN', 'the cache\'s own height counts too');
});

// ---------------------------------------------------------------------------------------------------------------
// A-R7-4 and follow-ups
// ---------------------------------------------------------------------------------------------------------------

test('R8 A-R7-4: what the primary leaves unconfirmed is asked of every other endpoint at once; MEME_JITO_RPC_URLS is capped at 4', async (t) => {
  let inFlight = 0;
  let maxInFlight = 0;
  const urls = ['a', 'b', 'c', 'd'].map((h) => `https://${h}.example.test/`);
  const fetchImpl = async (url, init) => {
    const req = JSON.parse(init.body);
    const host = new URL(String(url)).hostname.split('.')[0];
    if (host === 'a') return json(req.id, { context: { slot: 100 }, value: req.params[0].map(() => null) });
    inFlight += 1;
    maxInFlight = Math.max(maxInFlight, inFlight);
    await new Promise((resolve) => setTimeout(resolve, 20));
    inFlight -= 1;
    return json(req.id, { context: { slot: 100 }, value: req.params[0].map(() => null) });
  };
  const rpc = Live.createExitSafeRpc({ baseRpc: {}, gated: Live.createSlotGatedReader({ rpcUrls: urls, fetchImpl }) });
  await rpc.getSignatureStatuses(['S1']);
  assert.equal(maxInFlight, 3, 'old code: 1 (one endpoint, one timeout, after another)');

  const w = world();
  const five = Array.from({ length: 5 }, (_x, i) => `https://rpc${i}.fake-solana.test/`).join(',');
  const dir = temp(t);
  await assert.rejects(Live.createMemeLiveRuntime({
    env: liveEnv({ MEME_JITO_RPC_URLS: five }), stateDir: dir, limits: { maxConcurrent: 3 }, fetchImpl: w.fetch,
    signerLockDir: join(dir, 'locks'), haltPaths: [join(dir, 'HALT')], swapProvider: w.provider, nowFn: () => T0,
  }), (err) => err.code === 'ARMED_PREFLIGHT_REFUSED' && err.problems[0].startsWith('MEME_JITO_RPC_URLS_INVALID') && /at most 4/.test(err.problems[0]));
});

test('R8 follow-ups: exactSlot stops at MAX_SAFE_INTEGER; getSignatureStatuses([]) is empty; a non-mainnet secondary endpoint refuses the armed start', async (t) => {
  assert.deepEqual([Live.exactSlot('9007199254740991'), Live.exactSlot('9007199254740992'), Live.exactSlot(2n ** 60n)], [9_007_199_254_740_991n, null, null]);
  const rpc = Live.createExitSafeRpc({ baseRpc: {}, gated: Live.createSlotGatedReader({ rpcUrls: ['https://a.example.test/'], fetchImpl: async () => { throw new Error('never asked'); } }) });
  assert.deepEqual(await rpc.getSignatureStatuses([]), { context: {}, value: [] });

  const w = world();
  const net = twoRpc(w, { rpc2: (req) => (req.method === 'getGenesisHash' ? json(req.id, F.pubkeyFor('devnet-genesis')) : null) });
  await assert.rejects(liveRuntime(t, w, { ...net, clock: { now: T0 } }), (err) => err.code === 'ARMED_PREFLIGHT_REFUSED' && err.problems.some((p) => p.startsWith('GENESIS_NOT_MAINNET: Solana RPC endpoint 2')));
});
