// W69 (lane-b) fix round 10 on PR #734: the cross-vendor review of cac88228 confirmed the round-9 design (every sell asserts
// on chain the balance it was sized from, so of attempts sized from one balance at most one can execute) and reproduced:
//   A-R9-1 (P1): exits still waited on RPC agreement. (1A) a restart onto a primary frozen 300 slots back signed the first
//           stop-loss with the frozen primary's expired blockhash and sent no live one for ~12.5 min; (1B) with a landed buy
//           pending at that restart, rpc1's confirmation was dropped (context slot judged, frozen reference) while its
//           finalized height expired the buy: ENTRY_ABANDONED with 200B stranded; (1C) on a healthy RPC a dropped
//           stop-loss, a rejected send, or a dropped half take-profit followed by a stop-loss sat unprotected ~73 s.
//   A-R9-2 (P1): the shared client (mint policy, lookup tables, pre-state, unpinned simulation) and the confirmed-
//           transaction reader asked endpoints whose genesis was unverified or proven devnet.
//   A-R9-3 (P2): an uncorroborated "exit" balance read (a lying secondary during a primary 502) ended a standing half
//           take-profit with nothing sold, and the first half was sized from such a read.
// Lead decision (round 10): use the round-9 guarantee. Replacement exits no longer wait for corroborated expiry: a rejected
// send stays OPEN, a full exit supersedes a half's attempt at once, an attempt unconfirmed after MEME_JITO_EXIT_REPLACE_MS
// is replaced with the freshest usable blockhash (capped in flight, tip escalation capped), whichever lands settles it.
// Every test here fails on cac88228. Fake network only; throwaway keypair from a fixed seed; nothing armed outside it.
import assert from 'node:assert/strict';
import { writeFileSync } from 'node:fs';
import { join } from 'node:path';
import test from 'node:test';

import * as S from '../../../sol_jito_bot/sol_live_tx_signer.mjs';
import * as F from '../../../sol_jito_bot/test/helpers/fake_solana_network.mjs';
import * as Live from '../../meme_live_executor.mjs';
import { PAYER, balanceAssertOf, entryRecord, liveEnv, temp, world } from './w69_live_world.mjs';

const T0 = 1_900_000_000_000;
const MAINNET = '5eykt4UsFv8P8NJdTREpY1vzqKqZKvdpKuc147dw2N9d';
const DEVNET = 'EtWTRABZaYq6iMfeYKouRu166VU2xqa1wcaWoxPkrZBG';
const json = (id, result) => new Response(JSON.stringify({ jsonrpc: '2.0', id, result }), { status: 200 });
const rpcErr = (id, code, message, data) => new Response(JSON.stringify({ jsonrpc: '2.0', id, error: { code, message, ...(data ? { data } : {}) } }), { status: 200 });
const down = () => new Response('bad gateway', { status: 502 });
const minSlotOf = (req) => req?.params?.[1]?.minContextSlot ?? req?.params?.[0]?.minContextSlot ?? null;
const decoded = (bundle) => S.verifySignedV0Transaction(bundle.txs[0]).message;
const swapOf = (bundle) => {
  const m = decoded(bundle);
  const ix = m.compiledInstructions.find((c) => m.staticAccountKeys[c.programIdIndex] === S.PUMP_FUN_PROGRAM_ID);
  return { side: ix.data.subarray(0, 8).equals(S.anchorDiscriminator('buy')) ? 'BUY' : 'SELL', amount: ix.data.readBigUInt64LE(8) };
};
const swaps = (w) => w.net.calls.sentBundles.map((b) => `${swapOf(b).side}:${swapOf(b).amount}`);
const sellBundles = (w) => w.net.calls.sentBundles.filter((b) => swapOf(b).side === 'SELL');
const blockhashOf = (bundle) => decoded(bundle).recentBlockhash;
const tipOf = (bundle) => decoded(bundle).compiledInstructions.at(-1).data.readBigUInt64LE(4);
const onChainUnits = (w, mint) => w.net.accounts.get(w.ataOf(mint)).data.readBigUInt64LE(64);
const executed = (w) => [...w.net.signatureStatuses.values()].filter((s) => s.err === null).length;
const urlsOf = (k) => Array.from({ length: k }, (_x, i) => `https://rpc${i}.r10.fake-solana.test/`);

/** The chain moves `n` slots (one block each) onto a new blockhash. */
function advance(w, n, label) {
  w.net.state.slot += BigInt(n);
  w.net.state.blockHeight += BigInt(n);
  w.net.state.finalizedBlockHeight = w.net.state.blockHeight - 32n;
  w.net.state.lastValidBlockHeight = w.net.state.blockHeight + 150n;
  w.net.state.blockhash = F.pubkeyFor(label);
}

/** `k` endpoints over the honest fake chain; `handlers[i](req)` may answer instead (a Response) or pass (null). */
function multiRpc(w, k, handlers = {}, { blockEngine = null } = {}) {
  const urls = urlsOf(k);
  const asked = urls.map(() => []);
  const fetchImpl = async (url, init) => {
    const i = urls.indexOf(String(url));
    const req = typeof init?.body === 'string' ? JSON.parse(init.body) : null;
    if (i >= 0) {
      asked[i].push(req?.method);
      const r = handlers[i] ? await handlers[i](req) : null;
      return r ?? w.fetch(F.FAKE_RPC_URL, init);
    }
    if (String(url) === F.FAKE_BLOCK_ENGINE_URL && blockEngine) {
      const r = await blockEngine(req, url, init);
      if (r) return r;
    }
    return w.fetch(url, init);
  };
  return { urls, asked, fetchImpl, env: liveEnv({ MEME_JITO_RPC_URLS: urls.join(',') }) };
}

async function liveRuntime(t, w, { fetchImpl, env, clock, dir = temp(t), onEvent = null }) {
  const live = await Live.createMemeLiveRuntime({
    env, stateDir: dir, limits: { maxConcurrent: 3, maxTipLamports: 20_000_000n }, fetchImpl, signerLockDir: join(dir, 'locks'),
    haltPaths: [join(dir, 'HALT')], swapProvider: w.provider, nowFn: () => clock.now, onEvent,
  });
  t.after(() => live.release());
  return live;
}

/** Opens one landed 200B position over `net`. */
async function opened(t, w, net, label, clock = { now: T0 }, dir = temp(t)) {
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

/**
 * rpc0 frozen at the chain as it is NOW: its slot, heights, blockhash, signature statuses and account values stop there
 * (HTTP 200 at the frozen context slot; -32016 for a minContextSlot past it; a simulation of a newer blockhash fails
 * BlockhashNotFound, as a frozen bank would).
 */
function freezer(w, mint) {
  const ctl = { frozen: null };
  ctl.freeze = () => {
    const acct = (k) => {
      const a = w.net.accounts.get(k);
      return a ? { lamports: Number(a.lamports), owner: a.owner, data: [Buffer.from(a.data ?? Buffer.alloc(0)).toString('base64'), 'base64'], executable: false, rentEpoch: 0 } : null;
    };
    ctl.frozen = {
      slot: Number(w.net.state.slot), height: Number(w.net.state.blockHeight), finalized: Number(w.net.state.blockHeight - 32n),
      bh: w.net.state.blockhash, lastValid: Number(w.net.state.lastValidBlockHeight),
      accounts: new Map([PAYER, w.ataOf(mint), mint].map((k) => [k, acct(k)])), statuses: new Map(w.net.signatureStatuses),
    };
  };
  ctl.handler = (req) => {
    const f = ctl.frozen;
    if (!f || !req) return null;
    const min = minSlotOf(req);
    if (min !== null && min > f.slot) return rpcErr(req.id, -32016, 'Minimum context slot has not been reached', { contextSlot: f.slot });
    const ctx = { slot: f.slot };
    switch (req.method) {
      case 'getGenesisHash': return json(req.id, MAINNET);
      case 'getBlockHeight': return json(req.id, req.params?.[0]?.commitment === 'finalized' ? f.finalized : f.height);
      case 'getLatestBlockhash': return json(req.id, { context: ctx, value: { blockhash: f.bh, lastValidBlockHeight: f.lastValid } });
      case 'getBalance': return json(req.id, { context: ctx, value: f.accounts.get(PAYER)?.lamports ?? 0 });
      case 'getSignatureStatuses': return json(req.id, { context: ctx, value: req.params[0].map((s) => f.statuses.get(s) ?? null) });
      case 'getMultipleAccounts': return json(req.id, { context: ctx, value: req.params[0].map((k) => (f.accounts.has(k) ? f.accounts.get(k) : null)) });
      case 'getTransaction': return json(req.id, null);
      case 'simulateTransaction': {
        if (S.decodeV0Transaction(req.params[0]).message.recentBlockhash !== f.bh) {
          return json(req.id, { context: ctx, value: { err: 'BlockhashNotFound', logs: [], unitsConsumed: 0, accounts: null } });
        }
        return null;
      }
      default: return null;
    }
  };
  return ctl;
}

// ---------------------------------------------------------------------------------------------------------------
// A-R9-1 (1A / 1B / iv / v): a frozen or lagging primary never holds a risk reduction or abandons a landed buy
// ---------------------------------------------------------------------------------------------------------------

test('R10 A-R9-1 1A: a restart onto a primary frozen 300 slots back: the FIRST stop-loss signs the live blockhash; a dropped one is replaced within seconds; one executes', async (t) => {
  const w = world();
  const clock = { now: T0 };
  const dir = temp(t);
  const mint = w.addMint('r10-frozen-restart');
  const fz = freezer(w, mint);
  const net = multiRpc(w, 2, { 0: fz.handler });
  const live1 = await liveRuntime(t, w, { ...net, clock, dir });
  await live1.onRecords([entryRecord(mint, clock)]);
  w.landAll();
  clock.now += 1_000;
  await live1.tick({ force: true });
  assert.equal(live1.ledger.list()[0].status, 'OPEN');
  live1.release();

  fz.freeze(); // rpc0 stops here; the chain runs on two minutes (300 slots: the frozen blockhash expired 150 blocks ago)
  clock.now += 120_000;
  advance(w, 300, 'r10-live-at-restart');
  const live2 = await liveRuntime(t, w, { ...net, clock, dir });
  const trigger = clock.now;
  await live2.flatten('stop_loss');
  const [sell1] = sellBundles(w);
  assert.ok(sell1, 'old code: refused (the frozen primary simulates BlockhashNotFound) or signed dead');
  assert.equal(blockhashOf(sell1), F.pubkeyFor('r10-live-at-restart'), 'old code: signed with the frozen primary\'s expired blockhash');
  assert.notEqual(blockhashOf(sell1), fz.frozen.bh);
  assert.equal(live2.rpc.anchors.primaryBehind(), true, 'the durable landed slot shows rpc0 behind at once (old code: preferred for 20 s)');

  w.drop(sell1.sigs[0]); // lost the auction anyway
  let replacedAt = null;
  for (let i = 1; i <= 10 && replacedAt === null; i++) {
    clock.now += 1_000;
    advance(w, 2, `r10-live-${i}`);
    await live2.tick({ force: true });
    if (sellBundles(w).length >= 2) replacedAt = clock.now;
  }
  assert.ok(replacedAt !== null && replacedAt - trigger <= Live.EXIT_REPLACE_AFTER_MS + 1_000, `replaced after ${replacedAt - trigger} ms (old code: ~12.5 min)`);
  const sell2 = sellBundles(w)[1];
  assert.equal(blockhashOf(sell2), w.net.state.blockhash, 'the replacement signs the freshest blockhash');
  w.landAll();
  clock.now += 1_000;
  await live2.tick({ force: true });
  assert.deepEqual([live2.ledger.list()[0].status, onChainUnits(w, mint), executed(w)], ['CLOSED', 0n, 2]);
});

test('R10 A-R9-1 1B: HALT restart with a landed buy still PENDING_ENTRY and rpc0 frozen 300 slots behind it: never abandoned; it opens and sells within PRIMARY_STALL_MS', async (t) => {
  const w = world();
  const clock = { now: T0 };
  const dir = temp(t);
  const mint = w.addMint('r10-frozen-pending-entry');
  const fz = freezer(w, mint);
  const net = multiRpc(w, 2, { 0: fz.handler });
  fz.freeze(); // the chain as rpc0 will be stuck at: 300 slots before the buy (it never sees it)
  const stuck = fz.frozen;
  fz.frozen = null;
  const live1 = await liveRuntime(t, w, { ...net, clock, dir });
  advance(w, 300, 'r10-pe-entry');
  await live1.cache.refreshBlockhash();
  await live1.onRecords([entryRecord(mint, clock)]);
  assert.equal(live1.ledger.list()[0].status, 'PENDING_ENTRY');
  w.landAll();
  live1.release();

  fz.frozen = stuck;
  writeFileSync(join(dir, 'HALT'), 'halt\n');
  const live2 = await liveRuntime(t, w, { ...net, clock, dir });
  assert.ok(live2.reduceOnlyStart);
  const trigger = clock.now;
  await live2.flatten('runner_stopped');
  let soldAt = null;
  for (let i = 1; i <= 30 && soldAt === null; i++) {
    clock.now += 2_000;
    advance(w, 5, `r10-pe-${i}`);
    await live2.tick({ force: true });
    if (sellBundles(w).length) soldAt = clock.now;
  }
  const buy = live2.journal.list().find((e) => e.meta?.side === 'buy');
  assert.equal(buy.state, 'LANDED', 'old code: EXPIRED (rpc1\'s confirmation dropped, its finalized height taken)');
  assert.ok(soldAt !== null && soldAt - trigger <= Live.PRIMARY_STALL_MS + 2_000, `sold after ${soldAt === null ? 'never' : soldAt - trigger} ms (old code: ENTRY_ABANDONED, never)`);
  w.landAll();
  clock.now += 1_000;
  await live2.tick({ force: true });
  assert.deepEqual([live2.ledger.list()[0].status, onChainUnits(w, mint)], ['CLOSED', 0n]);
});

test('R10 A-R9-1 iv: a landed buy confirmed by rpc1 while the (advancing) primary lags: the finalized height passing its last valid height never marks it EXPIRED; it opens once rpc0 confirms', async (t) => {
  const w = world();
  const clock = { now: T0 };
  let lagStatuses = null; // rpc0 answers statuses as of this slot (it has not seen the landing yet)
  const net = multiRpc(w, 2, {
    0: (req) => (lagStatuses !== null && req.method === 'getSignatureStatuses' ? json(req.id, { context: { slot: lagStatuses }, value: req.params[0].map(() => null) }) : null),
  });
  const mint = w.addMint('r10-no-wrong-expiry');
  const live = await liveRuntime(t, w, { ...net, clock });
  await live.onRecords([entryRecord(mint, clock)]);
  const buy = live.journal.list().find((e) => e.meta?.side === 'buy');
  lagStatuses = Number(w.net.state.slot);
  w.landAll();
  w.net.state.blockHeight = BigInt(buy.lastValidBlockHeight) + 40n;
  w.net.state.finalizedBlockHeight = BigInt(buy.lastValidBlockHeight) + 1n;
  for (let i = 0; i < 3; i++) {
    clock.now += 1_000;
    w.net.state.slot += 1n;
    await live.tick({ force: true });
  }
  assert.equal(live.journal.get(buy.txSignature).state, 'SENT', 'old code: EXPIRED, then ENTRY_ABANDONED with the tokens in the wallet');
  assert.equal(live.ledger.list()[0].status, 'PENDING_ENTRY');
  assert.ok(live.rpc.exitStats().claimsHeldPending >= 1);
  lagStatuses = null;
  clock.now += 1_000;
  await live.tick({ force: true });
  assert.deepEqual([live.journal.get(buy.txSignature).state, live.ledger.list()[0].status], ['LANDED', 'OPEN']);
});

test('R10 A-R9-1 iv (wrapper): an uncontradicted claim is held pending only when the finalized height served would expire it; a contradicted or implausible one never', async () => {
  const clock = { now: T0 };
  const st = (slot) => ({ slot, confirmations: null, err: null, confirmationStatus: 'confirmed' });
  let finalized = 900;
  const answers = {
    a: (req) => (req.method === 'getBlockHeight' ? finalized : { context: { slot: 100 }, value: req.params[0].map(() => null) }),
    b: (req) => (req.method === 'getBlockHeight' ? finalized : { context: { slot: 140 }, value: req.params[0].map((s) => (s === 'AHEAD' ? st(120) : s === 'DENIED' ? st(100) : s === 'FAR' ? st(9_999) : null)) }),
  };
  const fetchImpl = async (url, init) => {
    const req = JSON.parse(init.body);
    return json(req.id, answers[new URL(String(url)).hostname.split('.')[0]](req));
  };
  const anchors = Live.createPrimaryAnchors({ nowFn: () => clock.now });
  anchors.observe('slot', 100n, 0);
  const gated = Live.createSlotGatedReader({ rpcUrls: ['https://a.example.test/', 'https://b.example.test/'], fetchImpl, anchors });
  const lastValid = { AHEAD: 1_000n, DENIED: 500n, FAR: 500n };
  const rpc = Live.createExitSafeRpc({ baseRpc: {}, gated, lastValidOf: (sig) => lastValid[sig] ?? null });
  const sigs = ['AHEAD', 'DENIED', 'FAR'];
  const status = async () => Object.fromEntries((await rpc.getSignatureStatuses(sigs)).value.map((v, i) => [sigs[i], v?.confirmationStatus ?? null]));
  assert.deepEqual(await status(), { AHEAD: null, DENIED: null, FAR: null }, 'no finalized height served yet: nothing is at risk');
  await rpc.getBlockHeight('finalized');
  assert.deepEqual(await status(), { AHEAD: null, DENIED: null, FAR: null }, 'finalized 900 <= 1,000: AHEAD is not at risk (the bundle status may still settle it)');
  finalized = 1_001;
  await rpc.getBlockHeight('finalized');
  assert.deepEqual(await status(), { AHEAD: 'processed', DENIED: null, FAR: null },
    'AHEAD (lone, primary advancing): held pending, never expired; DENIED: rpc0 answered unknown at slot 100; FAR: implausible');
});

test('R10 A-R9-1 v: the primary\'s FIRST answer never restarts PRIMARY_STALL_MS; a durable slot seeds the bounds; a lone stand-in decides but never latches', () => {
  const clock = { now: T0 };
  const a = Live.createPrimaryAnchors({ nowFn: () => clock.now });
  clock.now += Live.PRIMARY_STALL_MS;
  a.observe('slot', 1_000n, 0); // a primary dead since start coming back frozen
  assert.equal(a.primaryStalled(), true, 'old code: its first answer reset the 20 s');
  a.observe('slot', 1_001n, 0);
  assert.equal(a.primaryStalled(), false, 'a rise does');

  const b = Live.createPrimaryAnchors({ nowFn: () => clock.now });
  b.seed('slot', 5_000n, clock.now - 120_000); // this bot saw its own transaction land at slot 5,000 two minutes ago
  b.observe('slot', 5_000n, 0); // the primary is still there
  assert.equal(b.primaryBehind(), true, 'two minutes later the chain is at least 5,000 + 120 - 32');
  assert.equal(b.primaryStalled(), true);
  assert.equal(b.ceiling('slot'), 5_000n + Live.PLAUSIBLE_LEAD + 342n, 'the seed allows the chain\'s fastest advance since the landing');
  b.observe('slot', 5_300n, 1); // the only other endpoint, honest
  assert.equal(b.plausible('slot', 5_300n, 1), true);
  b.observe('slot', 9_000n, 1);
  assert.equal(b.plausible('slot', 9_000n, 1), false, 'strict (latchable): never past the seeded ceiling');
  assert.equal(b.plausibleNow('slot', 9_000n, 1), true, 'the lone stand-in decides this answer');
  assert.equal(b.snapshot().slot.value, '5000', 'and never becomes the reference');
  b.observe('slot', 5_400n, 2); // a second other endpoint: no lone stand-in any more
  assert.equal(b.plausibleNow('slot', 9_000n, 1), false);
});

// ---------------------------------------------------------------------------------------------------------------
// A-R9-1 (1C / i / ii / iii): replacements on a healthy endpoint
// ---------------------------------------------------------------------------------------------------------------

test('R10 A-R9-1 1C/iii: a dropped stop-loss is replaced after MEME_JITO_EXIT_REPLACE_MS with a fresh blockhash and an escalated tip; only one executes', async (t) => {
  const w = world();
  const { clock, mint, live, pos } = await opened(t, w, multiRpc(w, 2), 'r10-dropped-sl');
  const trigger = clock.now;
  await live.flatten('stop_loss');
  const [sl1] = sellBundles(w);
  w.drop(sl1.sigs[0]);
  const sent = [];
  for (let i = 1; i <= 8 && !sent.length; i++) {
    clock.now += 1_000;
    advance(w, 3, `r10-sl-${i}`);
    await live.tick({ force: true });
    if (sellBundles(w).length > 1) sent.push(clock.now);
  }
  assert.ok(sent.length && sent[0] - trigger === Live.EXIT_REPLACE_AFTER_MS, `replaced ${sent[0] - trigger} ms after the trigger (old code: ~73 s, once expiry was proven)`);
  const sl2 = sellBundles(w)[1];
  assert.notEqual(blockhashOf(sl2), blockhashOf(sl1));
  assert.equal(blockhashOf(sl2), w.net.state.blockhash);
  assert.equal(tipOf(sl2), tipOf(sl1) * 2n, 'a replacement escalates the tip');
  assert.equal(live.journal.get(sl2.sigs[0]).meta.tipEscalation, '2');
  assert.equal(live.ledger.get(pos.positionId).status, 'PENDING_EXIT');
  w.landAll();
  clock.now += 1_000;
  await live.tick({ force: true });
  assert.deepEqual([live.ledger.get(pos.positionId).status, onChainUnits(w, mint)], ['CLOSED', 0n]);
});

// W69 round 11 (A-R10-2): the cap is per request and counts live attempts only; the schedule steps from 3 s to 6 s after
// six attempts (the cap itself is exercised in w69_review_round11.test.mjs).
test('R10 A-R9-1 iii (R11 schedule): replacements every 3 s for six attempts, then every 6 s; the tip escalates x2 per attempt to at most x4 (and the cap)', async (t) => {
  const w = world();
  const net = multiRpc(w, 2);
  const { clock, mint, live } = await opened(t, w, net, 'r10-cap');
  await live.flatten('stop_loss');
  for (let i = 1; i <= 40; i++) {
    for (const b of sellBundles(w)) w.drop(b.sigs[0]);
    clock.now += 1_000;
    advance(w, 1, `r10-cap-${i}`); // 40 blocks: every attempt stays valid
    await live.tick({ force: true });
  }
  const tips = sellBundles(w).map(tipOf);
  assert.equal(tips.length, 10, tips.join()); // t = 0, 3, ..., 15, 21, 27, 33, 39
  assert.ok(tips.length <= Live.EXIT_MAX_IN_FLIGHT);
  assert.deepEqual(tips.map((x) => x / tips[0]), [1n, 2n, 4n, 4n, 4n, 4n, 4n, 4n, 4n, 4n]);
  assert.equal(onChainUnits(w, mint), 200_000_000_000n);
});

// W69 round 12 (A-R11-1): deterministic. The Block Engine verifies ONE tip account, so the retry (same blockhash, same
// quote and tip) can differ from the rejected attempt only by its compute-unit limit; ef96335a signed identical bytes here
// every time (ALREADY_JOURNALED, stuck at ['OPEN', 1]) and, with eight tip accounts, ~1 run in 8.
test('R10 A-R9-1 i: a send the Block Engine REJECTED keeps the position OPEN: the next tick sends again at once (never PENDING_EXIT on a bundle never delivered)', async (t) => {
  const w = world();
  let reject = 0;
  const net = multiRpc(w, 2, {}, {
    blockEngine: (req) => {
      if (req?.method === 'getTipAccounts') return json(req.id, [S.JITO_TIP_ACCOUNTS[0]]);
      return req?.method === 'sendBundle' && reject > 0 && reject-- ? rpcErr(req.id, -32602, 'bundle rejected: rate limited') : null;
    },
  });
  const { clock, mint, live, pos } = await opened(t, w, net, 'r10-rejected');
  reject = 1;
  await live.flatten('stop_loss');
  const p1 = live.ledger.get(pos.positionId);
  assert.deepEqual([p1.status, p1.exitSeq, p1.exitTxSignature], ['OPEN', 1, null], 'old code: PENDING_EXIT until the rejected bundle\'s blockhash expired (~73 s)');
  assert.equal(live.journal.list().find((e) => e.meta?.side === 'sell').state, 'SEND_REJECTED');
  clock.now += 1_000;
  await live.tick({ force: true });
  const p2 = live.ledger.get(pos.positionId);
  assert.deepEqual([p2.status, p2.exitSeq], ['PENDING_EXIT', 2]);
  assert.equal(sellBundles(w).length, 1, 'the rejected one never reached the fake engine');
  const [rejectedSell, sentSell] = live.journal.list().filter((e) => e.meta?.side === 'sell').sort((a, b) => a.createdAtMs - b.createdAtMs);
  assert.equal(sentSell.recentBlockhash, rejectedSell.recentBlockhash, 'the chain did not move: the same blockhash');
  assert.notEqual(sentSell.txSignature, rejectedSell.txSignature, 'R12: different bytes on the same blockhash');
  w.landAll();
  clock.now += 1_000;
  await live.tick({ force: true });
  assert.deepEqual([live.ledger.get(pos.positionId).status, onChainUnits(w, mint)], ['CLOSED', 0n]);
});

test('R10 A-R9-1 ii: a dropped half take-profit then a stop-loss: the stop-loss call itself sends the full sell; whichever lands, nothing is over-sold and the rest is sold', async (t) => {
  for (const halfLands of [false, true]) {
    const w = world();
    const { clock, mint, live, pos } = await opened(t, w, multiRpc(w, 2), `r10-half-then-sl-${halfLands}`);
    live.ledger.patch(pos.positionId, { exitRequested: { fraction: 'half', reason: 'tp1', atMs: clock.now } });
    clock.now += 1_000;
    await live.tick({ force: true });
    const [half] = sellBundles(w);
    assert.equal(swapOf(half).amount, 100_000_000_000n);
    if (!halfLands) w.drop(half.sigs[0]);
    clock.now += 1_000;
    advance(w, 2, `r10-hsl-${halfLands}`);
    await live.flatten('stop_loss');
    const sells = sellBundles(w);
    assert.equal(sells.length, 2, `${halfLands}: old code: no stop-loss sent until the half expired (~73 s)`);
    assert.deepEqual([swapOf(sells[1]).amount, balanceAssertOf(S.decodeV0Transaction(sells[1].txs[0])).minUnits], [200_000_000_000n, 200_000_000_000n]);
    w.landAll(); // the half (if not dropped) lands first: the full sell's 200B assertion then fails on chain
    assert.equal(onChainUnits(w, mint), halfLands ? 100_000_000_000n : 0n);
    clock.now += 1_000;
    await live.tick({ force: true }); // settles the landing and, with 100B left, sells it in the same tick
    if (halfLands) {
      assert.deepEqual(swapOf(sellBundles(w)[2]), { side: 'SELL', amount: 100_000_000_000n });
      w.landAll();
      clock.now += 1_000;
      await live.tick({ force: true });
    }
    assert.deepEqual([live.ledger.get(pos.positionId).status, onChainUnits(w, mint)], ['CLOSED', 0n], String(halfLands));
  }
});

// ---------------------------------------------------------------------------------------------------------------
// A-R9-2: every RPC path asks mainnet-verified endpoints only
// ---------------------------------------------------------------------------------------------------------------

test('R10 A-R9-2: the shared client (account reads, unpinned simulation) and the confirmed-tx reader never ask an unverified or devnet endpoint; a late devnet verdict alerts', async (t) => {
  const w = world();
  const clock = { now: T0 };
  let genesis = 'down';
  let blip = false;
  const askedRpc1 = [];
  // W69 (#818): endpoints 0 and 2 are two verified providers (the entry head quorum); both blip together
  const verifiedBlips = (req) => (blip && ['getMultipleAccounts', 'getTransaction', 'simulateTransaction'].includes(req?.method) ? down() : null);
  const net = multiRpc(w, 3, {
    0: verifiedBlips,
    2: verifiedBlips,
    1: (req) => {
      if (req?.method === 'getGenesisHash') return genesis === 'down' ? down() : json(req.id, DEVNET);
      askedRpc1.push(`${genesis}:${req?.method}`);
      return null;
    },
  });
  const events = [];
  const mint = w.addMint('r10-verified-only');
  const live = await liveRuntime(t, w, { ...net, clock, onEvent: (type, payload) => events.push([type, payload]) });
  assert.equal(live.statusFields().live.rpcTrust.endpoints[1].verified, null);
  blip = true;
  await assert.rejects(live.rpc.getMultipleAccounts([mint], { encoding: 'base64', commitment: 'confirmed' }), /UNVERIFIED/);
  await assert.rejects(live.rpc.simulateTransaction('AA==', { sigVerify: true }));
  blip = false;
  genesis = 'devnet';
  clock.now += 6_000;
  await live.tick({ force: true });
  await new Promise((r) => setImmediate(r));
  assert.equal(live.statusFields().live.rpcTrust.endpoints[1].verified, false);
  assert.deepEqual(events.filter(([type]) => type === 'LIVE_RPC_NOT_MAINNET').map(([, p]) => p.index), [1], 'a late verdict raises an alert');
  assert.equal(live.statusFields().live.stats.rpcLateNotMainnet, 1);
  await live.onRecords([entryRecord(mint, clock)]);
  w.landAll();
  blip = true;
  await assert.rejects(live.rpc.getMultipleAccounts([mint], { encoding: 'base64', commitment: 'confirmed' }), /NOT_MAINNET/);
  clock.now += 1_000;
  await live.tick({ force: true }); // risk settlement: getTransaction with rpc0 down
  assert.deepEqual(askedRpc1, [], 'old code: getMultipleAccounts / getTransaction asked of an unverified, then a devnet, endpoint');
  assert.equal(live.statusFields().liveRisk.unreadDeltas, 1, 'the delta stays unread until a mainnet endpoint answers');
  blip = false;
  clock.now += 2_000;
  await live.tick({ force: true });
  assert.equal(live.statusFields().liveRisk.unreadDeltas, 0);
});

// ---------------------------------------------------------------------------------------------------------------
// A-R9-3: only a corroborated read moves bookkeeping (or sizes the first half)
// ---------------------------------------------------------------------------------------------------------------

test('R10: a half plan the journal cannot give back (EXIT_PLAN_UNREADABLE) is a recorded refusal, never a thrown tick; nothing re-sized', async (t) => {
  const w = world();
  const { clock, live, pos } = await opened(t, w, multiRpc(w, 2), 'r10-plan-unreadable');
  live.ledger.patch(pos.positionId, { exitRequested: { fraction: 'half', reason: 'tp1', atMs: clock.now } });
  clock.now += 1_000;
  await live.tick({ force: true });
  const [half] = sellBundles(w);
  w.drop(half.sigs[0]);
  live.journal.get(half.sigs[0]).meta.guard = null; // a damaged record: the request's size can no longer be read back
  clock.now += Live.EXIT_REPLACE_AFTER_MS;
  await live.tick({ force: true }); // old code (round 9 sizes inside the executor) and new: refused, the tick resolves
  assert.equal(live.statusFields().live.lastRefusals[0].reason, 'EXIT_PLAN_UNREADABLE');
  assert.equal(sellBundles(w).length, 1, 'never re-sized from a fresh balance');
  assert.equal(live.ledger.get(pos.positionId).exitRequested.fraction, 'half');
});

test('R10 A-R9-3: a half replacement while rpc0 blips and rpc1 lies "no tokens" sends the plan again; the request and the held units are kept', async (t) => {
  const w = world();
  let blip = false;
  let lie = false;
  const net = multiRpc(w, 2, {
    0: (req) => (blip && req.method === 'getMultipleAccounts' ? down() : null),
    1: (req) => (lie && req.method === 'getMultipleAccounts' && req.params[1]?.commitment === 'confirmed' ? json(req.id, { context: { slot: Number(w.net.state.slot) }, value: req.params[0].map(() => null) }) : null),
  });
  const { clock, mint, live, pos } = await opened(t, w, net, 'r10-uncorroborated-consume');
  await live.onRecords([{ market: { chain: 'solana', venue: 'pump.fun', asset: mint }, actions: [{ kind: 'exit_fill', strategy: 'M1', closed: false, reason: 'tp1' }] }]);
  const [sell1] = sellBundles(w);
  w.drop(sell1.sigs[0]);
  advance(w, 200, 'r10-after-expiry'); // sell1 expired: the old code's replacement path ran here
  blip = true;
  lie = true;
  clock.now += Live.EXIT_REPLACE_AFTER_MS;
  await live.tick({ force: true });
  const p = live.ledger.get(pos.positionId);
  assert.deepEqual([p.exitRequested?.fraction, p.heldUnits], ['half', '200000000000'], 'old code: exitRequested null, heldUnits "0" (0 sold)');
  assert.equal(live.statusFields().live.stats.exitRequestsConsumed, undefined);
  const sell2 = sellBundles(w)[1];
  assert.deepEqual([swapOf(sell2).amount, balanceAssertOf(S.decodeV0Transaction(sell2.txs[0])).minUnits], [100_000_000_000n, 200_000_000_000n], 'the plan, whatever rpc1 says');
  blip = false;
  lie = false;
  w.landAll();
  clock.now += 1_000;
  await live.tick({ force: true });
  const q = live.ledger.get(pos.positionId);
  assert.deepEqual([q.status, q.heldUnits, q.exitRequested, onChainUnits(w, mint)], ['OPEN', '100000000000', null, 100_000_000_000n]);
});

test('R10 A-R9-3: the FIRST half attempt is sized from a corroborated balance only: rpc1 alone saying 50B while rpc0 is out signs nothing', async (t) => {
  const w = world();
  let out = false;
  let lieMint = null;
  const fifty = () => ({ lamports: 2_039_280, owner: S.SPL_TOKEN_PROGRAM_ID, data: [F.tokenAccountData({ mint: lieMint, owner: PAYER, amount: 50_000_000_000n }).toString('base64'), 'base64'], executable: false, rentEpoch: 0 });
  const net = multiRpc(w, 2, {
    0: (req) => (out && req.method === 'getMultipleAccounts' ? down() : null),
    1: (req) => (out && req.method === 'getMultipleAccounts' && req.params[1]?.commitment === 'confirmed'
      ? json(req.id, { context: { slot: Number(w.net.state.slot) }, value: req.params[0].map((k) => (k === w.ataOf(lieMint) ? fifty() : null)) })
      : null),
  });
  const { clock, mint, live, pos } = await opened(t, w, net, 'r10-first-half-corroborated');
  lieMint = mint;
  out = true;
  live.ledger.patch(pos.positionId, { exitRequested: { fraction: 'half', reason: 'tp1', atMs: clock.now } });
  clock.now += 1_000;
  advance(w, 1, 'r10-fh-1');
  await live.tick({ force: true });
  assert.deepEqual(sellBundles(w).map((b) => swapOf(b).amount), [], 'old code: SELL 25B asserting 50B (the whole request locked to the lie)');
  assert.equal(live.statusFields().live.slotWaits[0]?.phase, 'PRE_SIGN_READ');
  out = false;
  clock.now += 1_000;
  advance(w, 1, 'r10-fh-2');
  await live.tick({ force: true });
  const [half] = sellBundles(w);
  assert.deepEqual([swapOf(half).amount, balanceAssertOf(S.decodeV0Transaction(half.txs[0])).minUnits], [100_000_000_000n, 200_000_000_000n]);
});
