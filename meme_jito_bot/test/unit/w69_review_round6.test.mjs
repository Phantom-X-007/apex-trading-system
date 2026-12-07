// W69 (lane-b) fix round 6 on PR #734: the cross-vendor review of 8dbe2f63 reproduced two P1 in the bot folder.
//   A-R6-1: getLatestBlockhash went through the shared client, pinned to the first endpoint on any HTTP 200. A
//           spec-compliant first endpoint lagging the cache's context slot made the blockhash cache drop every refresh as
//           a regression; after its 5 s max age every exit and flatten() refused BLOCKHASH_STALE while rpc2 was healthy.
//   A-R6-2: getBlockHeight("finalized") and getSignatureStatuses stayed pinned to a stalled first endpoint, so a dropped
//           exit bundle never expired (PENDING_EXIT forever) and flatten() could never send its replacement.
// Rounds 4-6 fixed one read path at a time; the shared assumption was "only balance reads decide exits". It is false:
// the blockhash, the block height, signature statuses, the wallet balance and pinned simulation decide them too. Every
// one of them is now served across all configured endpoints (createExitSafeRpc), and the blockhash the executor signs
// from never trusts a height below the highest any endpoint reported (heightFlooredBlockhashSource). Every R6 test here
// failed on 8dbe2f63. Fake network only (w69_live_world.mjs); throwaway keypair from a fixed seed; nothing armed outside
// the fake world; no wall-clock assertions.
import assert from 'node:assert/strict';
import { join } from 'node:path';
import test from 'node:test';

import * as S from '../../../sol_jito_bot/sol_live_tx_signer.mjs';
import * as F from '../../../sol_jito_bot/test/helpers/fake_solana_network.mjs';
import * as Live from '../../meme_live_executor.mjs';
import { entryRecord, liveEnv, temp, world } from './w69_live_world.mjs';

const T0 = 1_900_000_000_000;
const RPC2 = F.FAKE_RPC_URL;
const swaps = (w) => w.net.calls.sentBundles.map((bundle) => {
  const m = S.verifySignedV0Transaction(bundle.txs[0]).message;
  const ix = m.compiledInstructions.find((c) => m.staticAccountKeys[c.programIdIndex] === S.PUMP_FUN_PROGRAM_ID);
  return `${ix.data.subarray(0, 8).equals(S.anchorDiscriminator('buy')) ? 'BUY' : 'SELL'}:${ix.data.readBigUInt64LE(8)}`;
});
const json = (id, result) => new Response(JSON.stringify({ jsonrpc: '2.0', id, result }), { status: 200 });
const rpcErr = (id, code, message) => new Response(JSON.stringify({ jsonrpc: '2.0', id, error: { code, message } }), { status: 200 });
const minSlotOf = (req) => req?.params?.[1]?.minContextSlot ?? req?.params?.[0]?.minContextSlot ?? null;
const onChainUnits = (w, mint) => w.net.accounts.get(w.ataOf(mint)).data.readBigUInt64LE(64);
const executed = (w) => [...w.net.signatureStatuses.values()].filter((s) => s.err === null).length;

/**
 * Two endpoints: `rpc1` is served by `rpc1Handler(req)` when it returns a Response, else forwarded to the healthy fake
 * network (rpc2). Every request to rpc1 is recorded by method.
 */
function twoRpcFetch(w, rpc1Url, rpc1Handler, { blockEngine = null } = {}) {
  const rpc1Calls = [];
  const fetchImpl = async (url, init) => {
    const u = String(url);
    const req = typeof init?.body === 'string' ? JSON.parse(init.body) : null;
    if (u === rpc1Url && req) {
      rpc1Calls.push(req.method);
      const r = await rpc1Handler(req);
      if (r) return r;
      return w.fetch(RPC2, init);
    }
    if (u === F.FAKE_BLOCK_ENGINE_URL && blockEngine) {
      const r = await blockEngine(req, url, init);
      if (r) return r;
    }
    return w.fetch(url, init);
  };
  return { fetchImpl, rpc1Calls };
}

async function liveWith(t, w, fetchImpl, rpc1Url, clock) {
  const dir = temp(t);
  const live = await Live.createMemeLiveRuntime({
    env: liveEnv({ MEME_JITO_RPC_URLS: `${rpc1Url},${RPC2}` }), stateDir: dir,
    limits: { maxConcurrent: 3, maxTipLamports: 20_000_000n }, fetchImpl, signerLockDir: join(dir, 'locks'),
    haltPaths: [join(dir, 'HALT')], swapProvider: w.provider, nowFn: () => clock.now,
  });
  t.after(() => live.release());
  return live;
}

// ---------------------------------------------------------------------------------------------------------------
// A-R6-1: a spec-compliant lagging first endpoint no longer blocks the blockhash, so exits and flatten proceed
// ---------------------------------------------------------------------------------------------------------------

test('R6 A-R6-1: a lagging rpc1 (slot below the cache) is skipped for getLatestBlockhash; the refresh comes from rpc2 and flatten sells', async (t) => {
  const w = world();
  const clock = { now: T0 };
  const mint = w.addMint('r6-bh-lag');
  const RPC1 = 'https://rpc1-lb.fake-solana.test/';
  let lag = false;
  const { fetchImpl, rpc1Calls } = twoRpcFetch(w, RPC1, (req) => {
    if (!lag) return null;
    const minSlot = minSlotOf(req);
    if (minSlot !== null && minSlot > 310_000_100) return rpcErr(req.id, -32016, 'Minimum context slot has not been reached');
    if (req.method === 'getLatestBlockhash') {
      return json(req.id, { context: { slot: 310_000_100 }, value: { blockhash: w.net.state.blockhash, lastValidBlockHeight: Number(w.net.state.lastValidBlockHeight) } });
    }
    if (req.method === 'getBlockHeight') return json(req.id, 289_500_040);
    if (req.method === 'getSignatureStatuses') return json(req.id, { context: { slot: 310_000_100 }, value: req.params[0].map(() => null) });
    return null;
  });
  const live = await liveWith(t, w, fetchImpl, RPC1, clock);
  await live.onRecords([entryRecord(mint, clock)]);
  w.landAll();
  clock.now += 1_000;
  await live.tick({ force: true });
  await live.cache.refreshBlockhash();
  const pos = live.ledger.list()[0];
  assert.equal(pos.status, 'OPEN');

  lag = true;
  rpc1Calls.length = 0;
  clock.now += 6_000; // past the cache's 5 s max age: only a fresh refresh can sign anything now
  // W69 round 8: rpc1 also refuses the pre-sign balance read (minContextSlot not reached), so rpc2's lone balance sizes
  // the sell only once rpc1 has been unable to for PRIMARY_STALL_MS; the blockhash comes from rpc2 throughout.
  for (let i = 0; i < 3; i++) {
    clock.now += Live.PRIMARY_STALL_MS / 2;
    await live.flatten('runner_stopped');
  }
  // W69 round 10: an attempt not confirmed within MEME_JITO_EXIT_REPLACE_MS is replaced (safe by construction: each
  // asserts the 200B it was sized from, so the chain executes one); every one signed rpc2's blockhash
  assert.ok(swaps(w).length >= 2 && swaps(w).slice(1).every((s) => s === 'SELL:200000000000'), swaps(w).join());
  assert.equal(live.ledger.get(pos.positionId).status, 'PENDING_EXIT');
  assert.equal(live.cache.snapshot({ nowMs: clock.now }).stats.blockhashRegressionsIgnored, 0, 'the cache never saw a regression');
  assert.ok(rpc1Calls.includes('getLatestBlockhash'), 'rpc1 is still asked first');
  const asked = w.net.calls.rpc.filter((c) => c.method === 'getLatestBlockhash').at(-1);
  assert.ok(Number(asked.params[0].minContextSlot) >= 310_000_103, 'minContextSlot is the floor once one exists');
  w.landAll();
  clock.now += 1_000;
  await live.tick({ force: true });
  // W69 round 9: rpc1 has not advanced for PRIMARY_STALL_MS, so rpc2's lone confirmation and its lone balance at the
  // landed slot decide at once (round 8 restarted a 20 s wait per decision)
  assert.equal(live.ledger.get(pos.positionId).status, 'CLOSED');
  assert.deepEqual([onChainUnits(w, mint), executed(w)], [0n, 2], 'the buy and ONE sell executed');
});

// ---------------------------------------------------------------------------------------------------------------
// A-R6-2: a stalled first endpoint no longer hides a dropped exit's expiry; the replacement goes out once
// ---------------------------------------------------------------------------------------------------------------

test('R6 A-R6-2 (round 10 form): stalled rpc1 + dropped SELL: replacements go out without waiting for expiry, sign rpc2\'s fresh blockhash once rpc1 stalls, and ONE executes', async (t) => {
  const w = world();
  const clock = { now: T0 };
  const mint = w.addMint('r6-stall');
  const RPC1 = 'https://rpc1-stalled.fake-solana.test/';
  let stall = false;
  const { fetchImpl } = twoRpcFetch(w, RPC1, (req) => {
    if (!stall) return null;
    const minSlot = minSlotOf(req);
    if (minSlot !== null && minSlot > 310_000_103) return rpcErr(req.id, -32016, 'Minimum context slot has not been reached');
    if (req.method === 'getSignatureStatuses') return json(req.id, { context: { slot: 310_000_103 }, value: req.params[0].map(() => null) });
    if (req.method === 'getBlockHeight') return json(req.id, 289_500_044);
    if (req.method === 'getLatestBlockhash') {
      return json(req.id, { context: { slot: 310_000_103 }, value: { blockhash: w.net.state.blockhash, lastValidBlockHeight: 289_500_194 } });
    }
    return null;
  });
  const live = await liveWith(t, w, fetchImpl, RPC1, clock);
  await live.onRecords([entryRecord(mint, clock)]);
  w.landAll();
  clock.now += 1_000;
  await live.tick({ force: true });
  const pos = live.ledger.list()[0];
  assert.equal(pos.status, 'OPEN');

  await live.flatten('runner_stopped');
  const sell1 = live.ledger.get(pos.positionId).exitTxSignature;
  w.drop(sell1); // lost the auction: it never lands
  assert.equal(live.ledger.get(pos.positionId).status, 'PENDING_EXIT');

  stall = true;
  const oldBlockhash = w.net.state.blockhash;
  w.net.state.slot = 310_000_450n;
  w.net.state.blockHeight = 289_500_380n;
  w.net.state.finalizedBlockHeight = 289_500_350n;
  w.net.state.lastValidBlockHeight = 289_500_530n;
  w.net.state.blockhash = F.pubkeyFor('r6-fresh-blockhash');
  // W69 round 8: the chain moved ~340 slots (over two minutes of real time). rpc2's heights only become plausible as the
  // time since rpc1 stopped advancing allows the chain to have produced them (createPrimaryAnchors), so the clock moves
  // at a realistic pace here: 10 x 15 s.
  for (let i = 0; i < 10; i++) {
    clock.now += 15_000;
    await live.flatten('runner_stopped');
  }
  assert.equal(live.journal.get(sell1).state, 'EXPIRED', 'the dropped sell expired on rpc2\'s finalized height');
  const sells = swaps(w).slice(1);
  assert.ok(sells.length >= 2 && sells.length <= 1 + 10 && sells.every((s) => s === 'SELL:200000000000'), sells.join());
  const p = live.ledger.get(pos.positionId);
  assert.equal(p.status, 'PENDING_EXIT');
  const sell2 = live.journal.get(p.exitTxSignature);
  assert.equal(sell2.lastValidBlockHeight, '289500530', 'the newest replacement signs rpc2\'s fresh blockhash, never rpc1\'s expired one');
  assert.notEqual(S.verifySignedV0Transaction(w.net.calls.sentBundles.at(-1).txs[0]).message.recentBlockhash, oldBlockhash);
  // attempts signed on rpc1's expired blockhash can never land (the fake chain does not enforce expiry: dropped here)
  for (const b of w.net.calls.sentBundles.slice(1)) if (S.verifySignedV0Transaction(b.txs[0]).message.recentBlockhash === oldBlockhash) w.drop(b.sigs[0]);
  w.landAll();
  // rpc1 stays frozen: rpc2's lone landing, then its lone balance read, each count after PRIMARY_STALL_MS
  for (let i = 0; i < 3 && live.ledger.get(pos.positionId).status !== 'CLOSED'; i++) {
    clock.now += Live.PRIMARY_STALL_MS;
    await live.tick({ force: true });
  }
  assert.equal(live.ledger.get(pos.positionId).status, 'CLOSED');
  assert.deepEqual([onChainUnits(w, mint), executed(w)], [0n, 2], 'the buy and ONE sell executed');
});

test('R6: a landed buy whose bundle id is unknown (send timed out) is found via rpc2\'s signature status while rpc1 answers null', async (t) => {
  const w = world();
  const clock = { now: T0 };
  const mint = w.addMint('r6-null-bundle');
  const RPC1 = 'https://rpc1-nullstatus.fake-solana.test/';
  // W69 round 8: rpc1's null is from BEFORE the landing (a lagging endpoint); a null at or past the landing slot would
  // contradict rpc2 (the R8 tests cover that case: nothing is final)
  const { fetchImpl } = twoRpcFetch(w, RPC1, (req) => (req.method === 'getSignatureStatuses'
    ? json(req.id, { context: { slot: Number(w.net.state.slot) - 5 }, value: req.params[0].map(() => null) })
    : null), {
    blockEngine: async (req, url, init) => {
      if (req?.method !== 'sendBundle') return null;
      await w.fetch(url, init); // the engine took it ...
      return new Response('upstream timeout', { status: 504 }); // ... but the answer was lost: SEND_UNKNOWN, no bundle id
    },
  });
  const live = await liveWith(t, w, fetchImpl, RPC1, clock);
  await live.onRecords([entryRecord(mint, clock)]);
  const buy = live.journal.list().find((e) => e.meta?.bot === 'meme_jito_bot');
  assert.equal(buy.state, 'SEND_UNKNOWN');
  assert.equal(buy.bundleId, null);
  w.landAll();
  clock.now += 1_000;
  await live.tick({ force: true });
  assert.equal(live.journal.get(buy.txSignature).state, 'SEND_UNKNOWN', 'a lone confirmation waits for the primary');
  clock.now += Live.PRIMARY_STALL_MS;
  await live.tick({ force: true });
  assert.equal(live.journal.get(buy.txSignature).state, 'LANDED');
  assert.equal(live.ledger.list()[0].status, 'OPEN');
});

test('R6 fail closed (round 10 form): with EVERY endpoint down for block height and statuses, a dropped exit is still replaced within seconds; it stays PENDING_EXIT and ONE sell executes', async (t) => {
  const w = world();
  const clock = { now: T0 };
  const mint = w.addMint('r6-all-down');
  const RPC1 = 'https://rpc1-down.fake-solana.test/';
  let down = false;
  const dead = new Set(['getBlockHeight', 'getSignatureStatuses']);
  const rpc2Down = async (url, init) => {
    const req = typeof init?.body === 'string' ? JSON.parse(init.body) : null;
    if (down && String(url) === RPC2 && dead.has(req?.method)) return new Response('bad gateway', { status: 502 });
    return w.fetch(url, init);
  };
  const { fetchImpl } = twoRpcFetch({ fetch: rpc2Down }, RPC1, (req) => (down && dead.has(req.method) ? new Response('bad gateway', { status: 502 }) : null));
  const live = await liveWith(t, w, fetchImpl, RPC1, clock);
  await live.onRecords([entryRecord(mint, clock)]);
  w.landAll();
  clock.now += 1_000;
  await live.tick({ force: true });
  const pos = live.ledger.list()[0];
  await live.flatten('runner_stopped');
  w.drop(live.ledger.get(pos.positionId).exitTxSignature);
  down = true;
  w.net.state.finalizedBlockHeight = 289_500_350n; // expired on chain, but no endpoint can say so
  for (let i = 0; i < 4; i++) {
    clock.now += 1_000;
    await live.flatten('runner_stopped');
  }
  // W69 round 10: no proof of expiry is needed to replace a sell (old code: nothing resent until an endpoint proved it)
  assert.deepEqual(swaps(w), ['BUY:200000000000', 'SELL:200000000000', 'SELL:200000000000'], 'one replacement after MEME_JITO_EXIT_REPLACE_MS');
  assert.equal(live.ledger.get(pos.positionId).status, 'PENDING_EXIT', 'nothing settles without statuses');
  w.landAll();
  assert.deepEqual([onChainUnits(w, mint), executed(w)], [0n, 2]);
  clock.now += 3_000;
  await live.flatten('runner_stopped');
  w.landAll();
  assert.deepEqual([onChainUnits(w, mint), executed(w)], [0n, 2], 'a further replacement cannot execute: the balance it asserts is gone');
});

// ---------------------------------------------------------------------------------------------------------------
// The wrapper itself
// ---------------------------------------------------------------------------------------------------------------

/** A scripted N-endpoint fetch: `script[host](req)` returns a Response; every request is recorded. */
function scripted(script) {
  const calls = [];
  const urls = Object.keys(script).map((h) => `https://${h}.example.test/`);
  const fetchImpl = async (url, init) => {
    const host = new URL(String(url)).hostname.split('.')[0];
    const req = JSON.parse(init.body);
    calls.push({ host, method: req.method, params: req.params });
    return script[host](req);
  };
  return { urls, calls, fetchImpl };
}
const wrap = ({ urls, fetchImpl }, landed = null) => {
  const gated = Live.createSlotGatedReader({ rpcUrls: urls, fetchImpl });
  const base = {
    getBalance: async () => ({ lamports: 1n, contextSlot: null, base: true }),
    simulateTransaction: async () => ({ base: true }),
  };
  return Live.createExitSafeRpc({ baseRpc: base, gated, landedFloor: () => landed });
};
const BH = F.pubkeyFor('r6-unit-blockhash');

test('R6 wrapper: getSignatureStatuses merges per signature; null / processed never hides a corroborated confirmation', async () => {
  // W69 round 9: a primary's "processed" no longer vouches for another endpoint's confirmed claim (A-R8-2A): two other
  // endpoints must claim the same outcome at the same slot (or the primary must not be advancing).
  const st = (slot, confirmationStatus, err = null) => ({ slot, confirmations: null, err, confirmationStatus });
  const net = scripted({
    a: (req) => json(req.id, { context: { slot: 10 }, value: req.params[0].map((s) => (s === 'S1' ? st(9, 'confirmed') : s === 'S2' || s === 'S5' ? st(9, 'processed') : null)) }),
    b: (req) => json(req.id, { context: { slot: 11 }, value: req.params[0].map((s) => (s === 'S2' || s === 'S5' ? st(9, 'finalized') : s === 'S3' ? st(10, 'processed') : null)) }),
    c: (req) => json(req.id, { context: { slot: 12 }, value: req.params[0].map((s) => (s === 'S2' ? st(9, 'finalized') : null)) }),
  });
  const rpc = wrap(net);
  const res = await rpc.getSignatureStatuses(['S1', 'S2', 'S3', 'S4', 'S5'], { searchTransactionHistory: true });
  assert.equal(res.value[0].confirmationStatus, 'confirmed', 'the primary decides its own');
  assert.equal(res.value[1].confirmationStatus, 'finalized', 'rpc a\'s processed never hides b + c\'s agreeing finalized');
  assert.equal(res.value[2].confirmationStatus, 'processed', 'a processed status is kept over a later null');
  assert.equal(res.value[3], null);
  assert.equal(res.value[4].confirmationStatus, 'processed', 'b alone (a advancing) decides nothing');
  // W69 round 9: every endpoint is asked once, at once, for every signature
  assert.deepEqual(net.calls.map((c) => [c.host, c.params[0].length]).sort(), [['a', 5], ['b', 5], ['c', 5]]);
});

test('R6 wrapper: getSignatureStatuses / getBlockHeight / getLatestBlockhash fail closed when no endpoint answers', async () => {
  const net = scripted({ a: () => new Response('x', { status: 502 }), b: (req) => rpcErr(req.id, -32005, 'node is behind') });
  const rpc = wrap(net, 100n);
  await assert.rejects(rpc.getSignatureStatuses(['S1']), /failed for getSignatureStatuses/);
  await assert.rejects(rpc.getBlockHeight('finalized'), /failed for getBlockHeight/);
  await assert.rejects(rpc.getLatestBlockhash('confirmed'), (err) => err.code === 'SLOT_NOT_REACHED');
  await assert.rejects(rpc.getBalance('P'), (err) => err.code === 'SLOT_NOT_REACHED');
  const bad = scripted({ a: (req) => json(req.id, { context: { slot: 1 }, value: [] }) });
  await assert.rejects(wrap(bad).getSignatureStatuses(['S1']), /failed for getSignatureStatuses/, 'a malformed array is not an answer');
});

test('R6 wrapper: getBlockHeight asks every endpoint; heightSeen is the MAX plausible height, the value returned the corroborated one; a failing or malformed endpoint is skipped', async () => {
  // W69 round 8: rounds 6-7 returned and latched the max of every answer; one wrong far-future height then expired live
  // sells early and wedged exits. See w69_review_round8 for the implausible and stalled-primary cases.
  const net = scripted({
    a: (req) => json(req.id, 289_500_044),
    b: (req) => json(req.id, 289_500_060),
    c: () => new Response('x', { status: 503 }),
    d: (req) => json(req.id, 'not-a-height'),
  });
  const rpc = wrap(net);
  assert.equal(await rpc.getBlockHeight('finalized'), 289_500_044n, 'b alone does not decide an expiry');
  assert.equal(rpc.heightSeen(), null, 'W69 round 9: a finalized height never moves the confirmed signing margin');
  assert.deepEqual(net.calls.map((c) => c.params[0].commitment), ['finalized', 'finalized', 'finalized', 'finalized']);
  assert.equal(await rpc.getBlockHeight('confirmed'), 289_500_044n);
  assert.equal(rpc.heightSeen(), 289_500_060n, 'b shortens the signing margin');
});

test('R6 wrapper: getLatestBlockhash is gated (floor, context slot, validity, expiry) and its floor only rises', async () => {
  // W69 round 8: rpc b's heights / slots / last valid heights stay within what rpc a (the primary) makes plausible.
  let aSlot = 90;
  let aLastValid = 1_150;
  let bSlot = 120;
  const net = scripted({
    a: (req) => (req.method === 'getBlockHeight'
      ? json(req.id, 1_000)
      : json(req.id, { context: { slot: aSlot }, value: { blockhash: BH, lastValidBlockHeight: aLastValid } })),
    b: (req) => (req.method === 'getBlockHeight'
      ? json(req.id, 1_030)
      : json(req.id, { context: { slot: bSlot }, value: { blockhash: BH, lastValidBlockHeight: 1_180 } })),
  });
  const latestCalls = () => net.calls.filter((c) => c.method === 'getLatestBlockhash');
  const rpc = wrap(net, 100n);
  const first = await rpc.getLatestBlockhash('confirmed');
  assert.deepEqual(first, { blockhash: BH, lastValidBlockHeight: 1_180n, contextSlot: 120n }, 'rpc a below the landed floor is skipped');
  assert.deepEqual(net.calls.slice(0, 2).map((c) => c.method), ['getBlockHeight', 'getBlockHeight'], 'the height is read before the blockhash is judged');
  assert.equal(latestCalls()[0].params[0].minContextSlot, 100);
  assert.equal(rpc.blockhashFloor(), 120n);

  aSlot = 125; // rpc a has caught up, so it answers first again
  net.calls.length = 0;
  assert.equal((await rpc.getLatestBlockhash('confirmed')).contextSlot, 125n);
  assert.equal(latestCalls()[0].params[0].minContextSlot, 120, 'the floor is the newest blockhash context slot');

  // rpc b reports height 1,030 (plausible): rpc a's blockhash at last valid 1,020 is expired
  net.calls.length = 0;
  aSlot = 130;
  bSlot = 140;
  aLastValid = 1_020;
  assert.equal((await rpc.getLatestBlockhash('confirmed')).lastValidBlockHeight, 1_180n, 'an expired blockhash is skipped');
  aLastValid = 1_045; // inside the 20-block signing margin above 1,030: skipped too
  assert.equal((await rpc.getLatestBlockhash('confirmed')).lastValidBlockHeight, 1_180n);

  // W69 round 9: no reference at all (rpc a answers without a slot): rpc b's VALID blockhash may sign an exit (a sell is safe
  // whatever it was signed from) but is never latched; a malformed one is refused
  const noSlot = scripted({ a: (req) => json(req.id, { value: { blockhash: BH, lastValidBlockHeight: 5 } }), b: (req) => json(req.id, { context: { slot: 3 }, value: { blockhash: 'bad', lastValidBlockHeight: 5 } }) });
  await assert.rejects(wrap(noSlot).getLatestBlockhash(), (err) => err.code === 'SLOT_NOT_REACHED' && err.lagging.map((l) => l.reason).sort().join() === 'MALFORMED,NO_CONTEXT_SLOT');
  const unanchored = wrap(scripted({ a: () => new Response('x', { status: 502 }), b: (req) => (req.method === 'getBlockHeight' ? json(req.id, 1_000) : json(req.id, { context: { slot: 3 }, value: { blockhash: BH, lastValidBlockHeight: 1_150 } })) }));
  assert.equal((await unanchored.getLatestBlockhash()).contextSlot, 3n);
  assert.equal(unanchored.blockhashFloor(), null, 'an unanchored answer never raises the floor');
});

test('R6 wrapper: getBalance and pinned simulateTransaction fail over past an HTTP 200 answer below the slot; unpinned calls use the shared client', async () => {
  const net = scripted({
    a: (req) => json(req.id, { context: { slot: 90 }, value: req.method === 'getBalance' ? 7 : { err: null, logs: [], unitsConsumed: 1 } }),
    b: (req) => json(req.id, { context: { slot: 101 }, value: req.method === 'getBalance' ? 9 : { err: null, logs: ['b'], unitsConsumed: 2 } }),
  });
  // W69 round 9: always across every endpoint (no shared-client pin); with no landed floor the primary's answer wins
  assert.deepEqual(await wrap(net).getBalance('P'), { lamports: 7n, contextSlot: 90n });
  net.calls.length = 0;
  const rpc = wrap(net, 100n);
  assert.deepEqual(await rpc.getBalance('P', 'confirmed'), { lamports: 9n, contextSlot: 101n });
  assert.equal(net.calls[0].params[1].minContextSlot, 100);
  // A-R8-1A / 1B: no endpoint at the floor never wedges the wallet balance (it only picks tips and the gas floor)
  assert.deepEqual(await wrap(net, 500n).getBalance('P'), { lamports: 7n, contextSlot: 90n });
  assert.deepEqual(await rpc.simulateTransaction('AAAA', { encoding: 'base64' }), { base: true });
  net.calls.length = 0;
  const sim = await rpc.simulateTransaction('AAAA', { encoding: 'base64', minContextSlot: 100 });
  assert.deepEqual(sim.value.logs, ['b']);
  assert.deepEqual(net.calls.map((c) => c.host).sort(), ['a', 'b']);
});

test('R6 heightFlooredBlockhashSource: the signing height never trails the highest reported height; an expired pair forces a refresh', () => {
  let seen = null;
  const pair = { ok: true, reason: 'OK', ageMs: 1, blockhash: BH, lastValidBlockHeight: 1_150n, currentBlockHeight: 1_000n, contextSlot: 9n, fetchedAtMs: 0 };
  let refreshed = 0;
  const src = Live.heightFlooredBlockhashSource({ getBlockhash: () => pair, refreshBlockhash: () => { refreshed += 1; } }, () => seen);
  assert.equal(src.getBlockhash(), pair);
  seen = 900n;
  assert.equal(src.getBlockhash().currentBlockHeight, 1_000n, 'a lower seen height changes nothing');
  seen = 1_100n;
  assert.equal(src.getBlockhash().currentBlockHeight, 1_100n, 'the margin only shortens');
  seen = 1_151n;
  assert.deepEqual(src.getBlockhash(), { ok: false, reason: 'BLOCKHASH_EXPIRED', ageMs: 1 });
  src.refreshBlockhash();
  assert.equal(refreshed, 1);
});
