// W69 (lane-b) fix round 12 on PR #734: the cross-vendor review of ef96335a confirmed rounds 7-11 and reproduced:
//   A-R11-1 (P2): a SEND_REJECTED retry (or a capped-escalation replacement) on the same recent blockhash with an unchanged
//           quote and tip signed byte-identical bytes whenever the random tip-account pick repeated (1 in 8, always with one
//           verified tip account): the same signature, refused ALREADY_JOURNALED, the position stuck OPEN with no exit sent
//           (and w69_review_round10's rejected-send test flaky, ~1 in 4-8 runs).
// Fix: an exit attempt's tip account (round-robin over the verified ones) and then its compute-unit limit (one unit lower
// per full round, never higher) differ from every attempt of the position journaled on that blockhash; bytes the executor
// still finds journaled are "already in flight" (no latch) and the next tick signs another variant.
// The world tests here fail on ef96335a (deterministically with one tip account). Fake network only; throwaway keypair
// from a fixed seed; nothing armed outside it.
import assert from 'node:assert/strict';
import { join } from 'node:path';
import test from 'node:test';

import * as S from '../../../sol_jito_bot/sol_live_tx_signer.mjs';
import * as F from '../../../sol_jito_bot/test/helpers/fake_solana_network.mjs';
import * as Live from '../../meme_live_executor.mjs';
import { entryRecord, liveEnv, temp, world } from './w69_live_world.mjs';

const T0 = 1_900_000_000_000;
const json = (id, result) => new Response(JSON.stringify({ jsonrpc: '2.0', id, result }), { status: 200 });
const rpcErr = (id, code, message) => new Response(JSON.stringify({ jsonrpc: '2.0', id, error: { code, message } }), { status: 200 });
const decodedTx = (b64) => S.decodeV0Transaction(Buffer.from(b64, 'base64')).message;
const tipAccountOf = (m) => m.staticAccountKeys[m.compiledInstructions.at(-1).accountKeyIndexes[1]];
const cuOf = (m) => BigInt(m.compiledInstructions[0].data.readUInt32LE(1));
const swapSide = (m) => {
  const ix = m.compiledInstructions.find((c) => m.staticAccountKeys[c.programIdIndex] === S.PUMP_FUN_PROGRAM_ID);
  return ix.data.subarray(0, 8).equals(S.anchorDiscriminator('buy')) ? 'BUY' : 'SELL';
};
const sellBundles = (w) => w.net.calls.sentBundles.filter((b) => swapSide(S.verifySignedV0Transaction(b.txs[0]).message) === 'SELL');
const sellEntries = (live) => live.journal.list().filter((e) => e.meta?.side === 'sell');
const onChainUnits = (w, mint) => w.net.accounts.get(w.ataOf(mint)).data.readBigUInt64LE(64);
const TIPS = S.JITO_TIP_ACCOUNTS;

/** The live runtime over the fake chain; the Block Engine verifies `tips` and rejects the next `ctl.reject` sends. */
async function liveWith(t, w, { tips = TIPS, ctl = { reject: 0 }, clock = { now: T0 }, dir = temp(t) } = {}) {
  const fetchImpl = async (url, init) => {
    const req = typeof init?.body === 'string' ? JSON.parse(init.body) : null;
    if (String(url) === F.FAKE_BLOCK_ENGINE_URL) {
      if (req?.method === 'getTipAccounts') return json(req.id, tips);
      if (req?.method === 'sendBundle' && ctl.reject > 0) {
        ctl.reject -= 1;
        return rpcErr(req.id, -32602, 'bundle rejected: rate limited');
      }
    }
    return w.fetch(url, init);
  };
  const live = await Live.createMemeLiveRuntime({
    env: liveEnv(), stateDir: dir, limits: { maxConcurrent: 3, maxTipLamports: 20_000_000n }, fetchImpl, signerLockDir: join(dir, 'locks'),
    haltPaths: [join(dir, 'HALT')], swapProvider: w.provider, nowFn: () => clock.now,
  });
  t.after(() => live.release());
  return { live, clock, ctl };
}

async function openedWith(t, label, opts = {}) {
  const w = world();
  const mint = w.addMint(label);
  const ctx = await liveWith(t, w, opts);
  await ctx.live.onRecords([entryRecord(mint, ctx.clock)]);
  w.landAll();
  ctx.clock.now += 1_000;
  await ctx.live.tick({ force: true });
  const pos = ctx.live.ledger.list()[0];
  assert.equal(pos.status, 'OPEN');
  return { w, mint, pos, ...ctx };
}

// ---------------------------------------------------------------------------------------------------------------
// The pure pieces
// ---------------------------------------------------------------------------------------------------------------

test('R12 A-R11-1: pickExitVariant walks every verified tip account at the configured limit, then one unit lower, never repeating a used variant', () => {
  const tips = TIPS.slice(0, 3);
  const used = new Set();
  const picks = [];
  for (let k = 0; k < 9; k++) {
    const v = Live.pickExitVariant({ tips, computeUnitLimit: 400_000n, used, seed: 'pos|bh' });
    picks.push(v);
    used.add(`${v.tipAccount}|${v.computeUnitLimit}`);
  }
  assert.equal(new Set(picks.map((v) => `${v.tipAccount}|${v.computeUnitLimit}`)).size, 9);
  assert.deepEqual(picks.map((v) => v.computeUnitLimit), [400_000n, 400_000n, 400_000n, 399_999n, 399_999n, 399_999n, 399_998n, 399_998n, 399_998n]);
  assert.deepEqual(new Set(picks.slice(0, 3).map((v) => v.tipAccount)), new Set(tips), 'a different tip account per attempt while one is unused');
  // deterministic: the same inputs pick the same variant (no randomness)
  assert.deepEqual(Live.pickExitVariant({ tips, computeUnitLimit: 400_000n, seed: 'pos|bh' }), picks[0]);
  // one tip account: only the limit moves; it never goes above the configured limit or below 1
  const one = new Set();
  const lims = [];
  for (let k = 0; k < 4; k++) {
    const v = Live.pickExitVariant({ tips: [TIPS[0]], computeUnitLimit: 3n, used: one, seed: 'x' });
    if (!v) break;
    lims.push(v.computeUnitLimit);
    one.add(`${v.tipAccount}|${v.computeUnitLimit}`);
  }
  assert.deepEqual(lims, [3n, 2n, 1n], 'exhausted at 1 CU: null (refused, retried on a later blockhash)');
  // an attempt whose tip account is not a static key blocks that limit for every tip account
  assert.equal(Live.pickExitVariant({ tips, computeUnitLimit: 400_000n, used: new Set(['*|400000']), seed: 's' }).computeUnitLimit, 399_999n);
  assert.ok(Live.EXIT_VARIANT_MAX_CU_DECREASE >= 150n, 'covers a blockhash lifetime of one-a-second retries with one tip account');
});

test('R12 A-R11-1: exitVariantOf reads the tip account and compute-unit limit from a journaled sell (its signed bytes); undecodable bytes block nothing', async (t) => {
  const { live } = await openedWith(t, 'r12-variant-of');
  await live.flatten('stop_loss');
  const [sell] = sellEntries(live);
  const m = decodedTx(sell.txBase64);
  assert.deepEqual(Live.exitVariantOf(sell.txBase64), { tipAccount: tipAccountOf(m), computeUnitLimit: Live.DEFAULT_COMPUTE_UNIT_LIMIT });
  assert.ok(TIPS.includes(tipAccountOf(m)));
  assert.equal(Live.exitVariantOf('not a transaction'), null);
  assert.deepEqual([...Live.usedExitVariants([{ txBase64: sell.txBase64 }, { txBase64: '!!' }])], [`${tipAccountOf(m)}|${Live.DEFAULT_COMPUTE_UNIT_LIMIT}`]);
});

// ---------------------------------------------------------------------------------------------------------------
// The live path
// ---------------------------------------------------------------------------------------------------------------

test('R12 A-R11-1: ONE verified tip account, nine consecutive SEND_REJECTED retries on ONE blockhash: every retry signs new bytes and goes out at once; the tenth delivery closes the position', async (t) => {
  const { w, mint, pos, live, clock, ctl } = await openedWith(t, 'r12-one-tip', { tips: [TIPS[0]] });
  ctl.reject = 10; // the first attempt and nine retries
  await live.flatten('stop_loss');
  for (let i = 1; i <= 9; i++) {
    clock.now += 1_000; // the chain does not move: every attempt signs the same blockhash
    await live.tick({ force: true });
    const p = live.ledger.get(pos.positionId);
    assert.deepEqual([p.status, p.exitSeq], ['OPEN', i + 1], `retry ${i}: old code refused ALREADY_JOURNALED (stuck at exitSeq 1)`);
  }
  const sells = sellEntries(live);
  assert.equal(sells.length, 10);
  assert.ok(sells.every((e) => e.state === 'SEND_REJECTED'));
  assert.equal(new Set(sells.map((e) => e.txSignature)).size, 10, 'ten distinct signatures');
  assert.equal(new Set(sells.map((e) => e.recentBlockhash)).size, 1, 'all on one blockhash');
  const msgs = sells.map((e) => decodedTx(e.txBase64));
  assert.ok(msgs.every((m) => tipAccountOf(m) === TIPS[0]));
  assert.deepEqual(msgs.map(cuOf), Array.from({ length: 10 }, (_x, k) => Live.DEFAULT_COMPUTE_UNIT_LIMIT - BigInt(k)), 'only the CU limit moves, down by one');
  assert.equal(live.statusFields().live.stats.exitAlreadyJournaled ?? 0, 0);
  // the Block Engine takes the next one
  clock.now += 1_000;
  await live.tick({ force: true });
  assert.deepEqual([live.ledger.get(pos.positionId).status, live.ledger.get(pos.positionId).exitSeq], ['PENDING_EXIT', 11]);
  assert.equal(sellBundles(w).length, 1);
  w.landAll();
  clock.now += 1_000;
  await live.tick({ force: true });
  assert.deepEqual([live.ledger.get(pos.positionId).status, onChainUnits(w, mint)], ['CLOSED', 0n]);
});

test('R12 A-R11-1: with every verified tip account, retries on one blockhash rotate the tip account first (a different one each attempt) at the configured limit', async (t) => {
  const { live, clock, ctl, pos } = await openedWith(t, 'r12-all-tips');
  ctl.reject = TIPS.length + 1;
  await live.flatten('stop_loss');
  for (let i = 1; i <= TIPS.length; i++) {
    clock.now += 1_000;
    await live.tick({ force: true });
  }
  const msgs = sellEntries(live).map((e) => decodedTx(e.txBase64));
  assert.equal(msgs.length, TIPS.length + 1);
  assert.equal(live.ledger.get(pos.positionId).exitSeq, TIPS.length + 1);
  assert.deepEqual(new Set(msgs.slice(0, TIPS.length).map(tipAccountOf)), new Set(TIPS), 'each verified tip account once');
  assert.ok(msgs.slice(0, TIPS.length).every((m) => cuOf(m) === Live.DEFAULT_COMPUTE_UNIT_LIMIT));
  assert.equal(cuOf(msgs.at(-1)), Live.DEFAULT_COMPUTE_UNIT_LIMIT - 1n, 'the ninth: tip accounts exhausted, one CU lower');
});

test('R12 A-R11-1 (defence in depth): bytes the executor still finds journaled are "already in flight": nothing latched or patched, and the next tick signs another variant and sends', async (t) => {
  const { w, mint, pos, live, clock, ctl } = await openedWith(t, 'r12-collision', { tips: [TIPS[0]] });
  ctl.reject = 1;
  await live.flatten('stop_loss');
  assert.deepEqual([live.ledger.get(pos.positionId).status, live.ledger.get(pos.positionId).exitSeq], ['OPEN', 1]);
  // hide the rejected attempt's bytes from the variant chooser once (as an attempt journaled with unreadable bytes would):
  // the same variant is chosen, so the executor finds the signature journaled
  const list = live.journal.list;
  live.journal.list = () => list().map((e) => (e.meta?.side === 'sell' ? { ...e, txBase64: 'unreadable' } : e));
  clock.now += 1_000;
  await live.tick({ force: true });
  live.journal.list = list;
  assert.equal(live.statusFields().live.stats.exitAlreadyJournaled, 1);
  assert.deepEqual([live.ledger.get(pos.positionId).status, live.ledger.get(pos.positionId).exitSeq], ['OPEN', 1], 'nothing patched');
  assert.equal(sellEntries(live).length, 1);
  clock.now += 1_000;
  await live.tick({ force: true });
  assert.deepEqual([live.ledger.get(pos.positionId).status, live.ledger.get(pos.positionId).exitSeq], ['PENDING_EXIT', 2]);
  const [rejected, sent] = sellEntries(live).sort((a, b) => a.createdAtMs - b.createdAtMs);
  assert.equal(rejected.recentBlockhash, sent.recentBlockhash);
  assert.equal(cuOf(decodedTx(sent.txBase64)), Live.DEFAULT_COMPUTE_UNIT_LIMIT - 1n);
  w.landAll();
  clock.now += 1_000;
  await live.tick({ force: true });
  assert.deepEqual([live.ledger.get(pos.positionId).status, onChainUnits(w, mint)], ['CLOSED', 0n]);
});
