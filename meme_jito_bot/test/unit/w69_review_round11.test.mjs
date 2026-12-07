// W69 (lane-b) fix round 11 on PR #734: the cross-vendor review of 0ea3446a confirmed rounds 7-10 and reproduced:
//   A-R10-1 (P1): on ONE honest RPC a half take-profit that landed just before its 3 s replacement made the replacement's
//           sizing return "consumed"; the submit was refused GAS_BELOW_FLOOR (low wallet SOL), the consumed patch cleared
//           exitRequested, and the static-tip fallback re-read the ledger, read the null request as "all" and sold the
//           other 100B: a single 50% take-profit sold 100%.
//   A-R10-2 (P1): the in-flight cap counted every attempt of the position: six dropped half attempts blocked a stop-loss
//           ~57 s (2A), dead half attempts (asserting more than held) left it one un-escalated attempt for ~61 s (2B), and
//           a 15 s waterfall burned all six slots and left a ~58 s cliff with no freshly quoted sell (2C).
//   A-R10-3 (P2): a sell landing in the SAME slot as the buy (or an earlier sale) was never applied (slot > applied).
//   A-R10-4 (P2): a superseded replacement that landed FAILED (InsufficientFunds at its own balance assertion) latched
//           ONCHAIN_FAILURE_LATCHED (24 h without entries).
// Every test here fails on 0ea3446a. Fake network only; throwaway keypair from a fixed seed; nothing armed outside it.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import test from 'node:test';

import * as S from '../../../sol_jito_bot/sol_live_tx_signer.mjs';
import * as F from '../../../sol_jito_bot/test/helpers/fake_solana_network.mjs';
import * as Live from '../../meme_live_executor.mjs';
import { PAYER, balanceAssertOf, entryRecord, liveEnv, temp, world } from './w69_live_world.mjs';

const T0 = 1_900_000_000_000;
const FULL = 200_000_000_000n;
const HALF = 100_000_000_000n;
const decoded = (bundle) => S.verifySignedV0Transaction(bundle.txs[0]).message;
const swapOf = (bundle) => {
  const m = decoded(bundle);
  const ix = m.compiledInstructions.find((c) => m.staticAccountKeys[c.programIdIndex] === S.PUMP_FUN_PROGRAM_ID);
  return {
    side: ix.data.subarray(0, 8).equals(S.anchorDiscriminator('buy')) ? 'BUY' : 'SELL',
    amount: ix.data.readBigUInt64LE(8),
    base: balanceAssertOf(S.verifySignedV0Transaction(bundle.txs[0]))?.minUnits ?? null,
  };
};
const sellBundles = (w) => w.net.calls.sentBundles.filter((b) => swapOf(b).side === 'SELL');
const tipOf = (bundle) => decoded(bundle).compiledInstructions.at(-1).data.readBigUInt64LE(4);
const onChainUnits = (w, mint) => w.net.accounts.get(w.ataOf(mint)).data.readBigUInt64LE(64);
const executed = (w) => [...w.net.signatureStatuses.values()].filter((s) => s.err === null).length;
const halfTp = (mint, reason = 'tp1') => ({ market: { chain: 'solana', venue: 'pump.fun', asset: mint }, actions: [{ kind: 'exit_fill', strategy: 'M1', closed: false, reason }] });

/** The chain moves `n` slots (one block each) onto a new blockhash. */
function advance(w, n, label) {
  w.net.state.slot += BigInt(n);
  w.net.state.blockHeight += BigInt(n);
  w.net.state.finalizedBlockHeight = w.net.state.blockHeight - 32n;
  w.net.state.lastValidBlockHeight = w.net.state.blockHeight + 150n;
  w.net.state.blockhash = F.pubkeyFor(label);
}

/** Opens one landed 200B position on the single honest fake RPC. */
async function opened(t, w, label, { env = liveEnv(), clock = { now: T0 }, dir = temp(t) } = {}) {
  const mint = w.addMint(label);
  const live = await Live.createMemeLiveRuntime({
    env, stateDir: dir, limits: { maxConcurrent: 3, maxTipLamports: 20_000_000n }, fetchImpl: w.fetch, signerLockDir: join(dir, 'locks'),
    haltPaths: [join(dir, 'HALT')], swapProvider: w.provider, nowFn: () => clock.now,
  });
  t.after(() => {
    w.releaseTip();
    live.release();
  });
  await live.onRecords([entryRecord(mint, clock)]);
  w.landAll();
  clock.now += 1_000;
  await live.tick({ force: true });
  const pos = live.ledger.list()[0];
  assert.equal(pos.status, 'OPEN');
  return { clock, dir, mint, live, pos };
}

/** One second of the chain at ~2.5 slots / s (alternating 2 and 3) and one forced tick. */
async function second(w, live, clock, label, i) {
  clock.now += 1_000;
  advance(w, i % 2 === 0 ? 2 : 3, `${label}-${i}`);
  await live.tick({ force: true });
}

// ---------------------------------------------------------------------------------------------------------------------
// A-R10-1: a consumed half request is never re-read as "all"
// ---------------------------------------------------------------------------------------------------------------------

test('R11 A-R10-1: a half take-profit that landed before its replacement, with the wallet below the tip reserve, sells only its half (the GAS_BELOW_FLOOR fallback never re-reads a consumed request as "all")', async (t) => {
  const w = world();
  const { clock, mint, live, pos } = await opened(t, w, 'r11-1-oversell');
  w.tune.tip.mode = 'hang'; // the live floor ages out: proceeds-mode exits reserve the tip cap (0.02 SOL)
  clock.now += 65_000;
  w.net.setAccount(PAYER, { lamports: 15_000_000n }); // 0.015 SOL: below the proceeds reserve, above the static tip
  await live.gas.refresh();
  await live.onRecords([halfTp(mint)]);
  assert.deepEqual(sellBundles(w).map(swapOf), [{ side: 'SELL', amount: HALF, base: FULL }]);
  clock.now += 2_000;
  advance(w, 5, 'r11-1-before-land');
  await live.tick({ force: true });
  w.landAll(); // the half lands just before its 3 s replacement is due
  w.net.setAccount(PAYER, { lamports: 15_000_000n });
  await live.gas.refresh();
  clock.now += 1_000;
  advance(w, 2, 'r11-1-at-3s');
  await live.tick({ force: true }); // runDueExits (before reconcile): the replacement finds the request consumed
  w.landAll();
  clock.now += 1_000;
  await live.tick({ force: true });
  assert.equal(sellBundles(w).length, 1, 'old code: a second SELL:100B (assert=100B) from the static-tip fallback');
  assert.equal(executed(w), 2, 'the buy and ONE half sale');
  assert.equal(onChainUnits(w, mint), HALF, 'a 50% take-profit leaves 50% on chain');
  const after = live.ledger.get(pos.positionId);
  assert.deepEqual([after.status, after.heldUnits, after.exitRequested], ['OPEN', String(HALF), null]);
});

test('R11 A-R10-1: a standing request of unknown fraction is never sold as "all": nothing is sized, signed or sent (EXIT_NO_REQUEST)', async (t) => {
  const w = world();
  const { clock, mint, live, pos } = await opened(t, w, 'r11-1-unknown');
  live.ledger.patch(pos.positionId, { exitRequested: { id: 'r11-x', fraction: 'most', reason: 'hand_edit', atMs: clock.now } });
  for (let i = 1; i <= 4; i++) await second(w, live, clock, 'r11-1-unknown', i);
  assert.equal(sellBundles(w).length, 0, 'old code: SELL:200B (an unknown fraction sized as everything held)');
  assert.ok(live.statusFields().live.stats.exitNoRequest > 0);
  assert.equal(onChainUnits(w, mint), FULL);
});

// ---------------------------------------------------------------------------------------------------------------------
// A-R10-2: the in-flight cap is per request and ignores attempts that can never execute
// ---------------------------------------------------------------------------------------------------------------------

test('R11 A-R10-2 (2A): six dropped half take-profit attempts never block a stop-loss: the full exit is sent at once, then every 3 s', async (t) => {
  const w = world();
  const { clock, live, pos } = await opened(t, w, 'r11-2a');
  live.ledger.patch(pos.positionId, { exitRequested: { fraction: 'half', reason: 'tp1', atMs: clock.now } });
  for (let i = 0; i <= 15; i++) {
    await second(w, live, clock, 'r11-2a-tp', i);
    for (const b of sellBundles(w)) w.drop(b.sigs[0]);
  }
  assert.equal(sellBundles(w).filter((b) => swapOf(b).amount === HALF).length, 6);
  clock.now += 1_000;
  advance(w, 2, 'r11-2a-sl');
  const slAt = clock.now;
  await live.flatten('stop_loss');
  const full = () => sellBundles(w).filter((b) => swapOf(b).amount === FULL);
  assert.equal(full().length, 1, 'old code: no full exit for ~57 s (six half attempts held the position cap)');
  for (let i = 1; i <= 9; i++) {
    for (const b of sellBundles(w)) w.drop(b.sigs[0]);
    await second(w, live, clock, 'r11-2a-wait', i);
  }
  const times = full().map((b) => live.journal.get(b.sigs[0]).createdAtMs - slAt);
  assert.deepEqual(times, [0, 3_000, 6_000, 9_000]);
});

test('R11 A-R10-2 (2B): half attempts that assert more than the position now holds are dead: a dropped stop-loss is replaced 3 s later', async (t) => {
  const w = world();
  const { clock, live, pos } = await opened(t, w, 'r11-2b');
  live.ledger.patch(pos.positionId, { exitRequested: { fraction: 'half', reason: 'tp1', atMs: clock.now } });
  for (let i = 0; i <= 15; i++) {
    await second(w, live, clock, 'r11-2b-tp', i);
    sellBundles(w).slice(1).forEach((b) => w.drop(b.sigs[0])); // attempt 1 stays landable
  }
  w.landAll(); // attempt 1 (100B) lands; attempts 2..6 (assert 200B) can never execute now
  await second(w, live, clock, 'r11-2b-landed', 0);
  assert.equal(live.ledger.get(pos.positionId).heldUnits, String(HALF));
  const slAt = clock.now;
  await live.flatten('stop_loss');
  const sl = () => sellBundles(w).filter((b) => swapOf(b).base === HALF);
  assert.equal(sl().length, 1);
  w.drop(sl()[0].sigs[0]);
  for (let i = 1; i <= 3; i++) await second(w, live, clock, 'r11-2b-sl', i);
  assert.equal(sl().length, 2, 'old code: the next stop-loss attempt ~61 s later (five dead half attempts held the cap)');
  assert.equal(live.journal.get(sl()[1].sigs[0]).createdAtMs - slAt, 3_000);
  assert.equal(tipOf(sl()[1]), tipOf(sl()[0]) * 2n, 'the replacement escalates');
});

test('R11 A-R10-2 (2C): a stop-loss whose attempts are all dropped is never more than 6 s without a freshly quoted attempt, for 3 minutes (in flight stays bounded)', async (t) => {
  const w = world();
  const { clock, live, pos } = await opened(t, w, 'r11-2c');
  const slAt = clock.now;
  await live.flatten('stop_loss');
  let maxFlying = 0;
  for (let i = 1; i <= 180; i++) {
    for (const b of sellBundles(w)) w.drop(b.sigs[0]);
    await second(w, live, clock, 'r11-2c', i);
    const flying = live.journal.list().filter((e) => e.meta?.side === 'sell' && ['SIGNED_PRE_SEND', 'SENT', 'SEND_UNKNOWN'].includes(e.state)).length;
    maxFlying = Math.max(maxFlying, flying);
  }
  const times = sellBundles(w).map((b) => live.journal.get(b.sigs[0]).createdAtMs - slAt);
  const gaps = times.slice(1).map((x, i) => x - times[i]);
  assert.deepEqual(gaps.slice(0, 5), [3_000, 3_000, 3_000, 3_000, 3_000], 'the first five replacements every 3 s (unchanged)');
  assert.ok(gaps.every((g) => g <= 6_000), `old code: a ~58 s cliff after six attempts (gaps ${gaps.join()})`);
  assert.ok(180_000 - times.at(-1) <= 6_000, 'still sending at the end');
  assert.ok(maxFlying <= Live.EXIT_MAX_IN_FLIGHT * Live.EXIT_POSITION_IN_FLIGHT_FACTOR, `in flight ${maxFlying}`);
  assert.equal(live.ledger.get(pos.positionId).status, 'PENDING_EXIT');
});

test('R11 A-R10-2: at most MEME_JITO_EXIT_MAX_IN_FLIGHT LIVE attempts of one request; schedule 3 s x6 then 6 s; the tip escalates x2 per attempt to at most x4', async (t) => {
  const w = world();
  const { clock, mint, live } = await opened(t, w, 'r11-cap');
  const slAt = clock.now;
  await live.flatten('stop_loss');
  for (let i = 1; i <= 120; i++) {
    for (const b of sellBundles(w)) w.drop(b.sigs[0]);
    clock.now += 1_000;
    advance(w, 1, `r11-cap-${i}`); // 120 blocks: every attempt stays valid (none provably dead)
    await live.tick({ force: true });
  }
  const sells = sellBundles(w);
  assert.equal(sells.length, Live.EXIT_MAX_IN_FLIGHT);
  const times = sells.map((b) => live.journal.get(b.sigs[0]).createdAtMs - slAt);
  assert.deepEqual(times, [0, 3, 6, 9, 12, 15, 21, 27, 33, 39, 45, 51, 57, 63, 69, 75].map((s) => s * 1_000));
  const tips = sells.map(tipOf);
  assert.deepEqual(tips.map((x) => x / tips[0]), [1n, 2n, ...Array(14).fill(4n)]);
  assert.ok(live.statusFields().live.stats.exitReplaceCapped > 0);
  assert.equal(onChainUnits(w, mint), FULL);
});

test('R11 A-R10-2: the position bound (2 x the request cap, dead attempts included) holds when dead attempts pile up', async (t) => {
  const w = world();
  const { clock, live, pos } = await opened(t, w, 'r11-bound', { env: liveEnv({ MEME_JITO_EXIT_MAX_IN_FLIGHT: '2' }) });
  const flyingNow = () => live.journal.list().filter((e) => e.meta?.side === 'sell' && ['SIGNED_PRE_SEND', 'SENT', 'SEND_UNKNOWN'].includes(e.state));
  // three half take-profits, each: a first attempt dropped, its 3 s replacement lands, the first can never execute now
  for (const [k, reason] of ['tp1', 'tp2', 'tp3'].entries()) {
    live.ledger.patch(pos.positionId, { exitRequested: { id: `r11-b-${k}`, fraction: 'half', reason, atMs: clock.now } });
    await second(w, live, clock, `r11-bound-a${k}`, 0);
    const first = sellBundles(w).at(-1);
    w.drop(first.sigs[0]);
    for (let i = 1; i <= 3; i++) await second(w, live, clock, `r11-bound-b${k}`, i);
    assert.notEqual(sellBundles(w).at(-1).sigs[0], first.sigs[0], 'the replacement');
    w.landAll();
    await second(w, live, clock, `r11-bound-c${k}`, 0);
    assert.equal(live.ledger.get(pos.positionId).exitRequested, null);
  }
  assert.equal(flyingNow().length, 3, 'three dead first attempts still in flight (unexpired blockhashes)');
  const before = sellBundles(w).length;
  live.ledger.patch(pos.positionId, { exitRequested: { id: 'r11-b-sl', fraction: 'all', reason: 'stop_loss', atMs: clock.now } });
  await second(w, live, clock, 'r11-bound-sl', 0);
  assert.equal(sellBundles(w).length, before + 1, 'dead attempts never hold the request cap: the stop-loss goes at once');
  for (let i = 1; i <= 6; i++) await second(w, live, clock, 'r11-bound-sl', i);
  assert.equal(sellBundles(w).length, before + 1, 'the position bound (2 x 2 = 4 in flight, dead included) holds the replacement');
  assert.ok(live.statusFields().live.stats.exitReplaceCapped > 0);
});

// ---------------------------------------------------------------------------------------------------------------------
// A-R10-3: landed sells are applied by signature, never by "slot > applied"
// ---------------------------------------------------------------------------------------------------------------------

test('R11 A-R10-3: a half take-profit landing in the SAME slot as the buy is applied; the next half take-profit is served', async (t) => {
  const w = world();
  const mint = w.addMint('r11-3-same');
  const clock = { now: T0 };
  const dir = temp(t);
  const live = await Live.createMemeLiveRuntime({
    env: liveEnv(), stateDir: dir, limits: { maxConcurrent: 3, maxTipLamports: 20_000_000n }, fetchImpl: w.fetch, signerLockDir: join(dir, 'locks'),
    haltPaths: [join(dir, 'HALT')], swapProvider: w.provider, nowFn: () => clock.now,
  });
  t.after(() => live.release());
  await live.onRecords([entryRecord(mint, clock)]);
  w.landAll();
  const buySlot = Number(w.net.state.slot);
  clock.now += 50;
  await live.tick({ force: true });
  const pos = live.ledger.list()[0];
  assert.equal(pos.entryLandedSlot, String(buySlot));
  await live.onRecords([halfTp(mint)]);
  const halfSig = sellBundles(w)[0].sigs[0];
  w.landAll();
  w.net.signatureStatuses.set(halfSig, { ...w.net.signatureStatuses.get(halfSig), slot: buySlot }); // the buy's slot
  w.net.state.slot = BigInt(buySlot);
  for (let i = 1; i <= 3; i++) {
    clock.now += 1_000;
    advance(w, 2, `r11-3-${i}`);
    await live.tick({ force: true });
  }
  const after = live.ledger.get(pos.positionId);
  assert.equal(live.journal.get(halfSig).state, 'LANDED');
  assert.deepEqual([after.heldUnits, after.exitRequested], [String(HALF), null], 'old code: heldUnits 200B and tp1 standing forever');
  assert.deepEqual(after.appliedExitSigs, [halfSig]);
  await live.onRecords([halfTp(mint, 'tp2')]);
  assert.equal(sellBundles(w).length, 2, 'old code: tp2 dropped (tp1 never ended)');
  assert.deepEqual(swapOf(sellBundles(w)[1]), { side: 'SELL', amount: HALF / 2n, base: HALF });
});

test('R11 A-R10-3: a record written before round 11 (no appliedExitSigs) keeps the slot rule once: its landings at or before lastLandedSlot are not re-applied, and the set is written', async (t) => {
  const w = world();
  const { clock, mint, live, pos } = await opened(t, w, 'r11-3-legacy');
  await live.onRecords([halfTp(mint)]);
  const halfSig = sellBundles(w)[0].sigs[0];
  w.landAll();
  for (let i = 1; i <= 2; i++) await second(w, live, clock, 'r11-3-legacy', i);
  const applied = live.ledger.get(pos.positionId);
  assert.deepEqual([applied.heldUnits, applied.appliedExitSigs], [String(HALF), [halfSig]]);
  // a pre-round-11 record: no set, a stale held figure (as if the landing had been applied already by slot)
  live.ledger.patch(pos.positionId, { appliedExitSigs: undefined, heldUnits: '123' });
  await second(w, live, clock, 'r11-3-legacy-m', 3);
  const migrated = live.ledger.get(pos.positionId);
  assert.deepEqual([migrated.heldUnits, migrated.appliedExitSigs], ['123', [halfSig]], 'the legacy slot rule judged it applied; migrated into the set');
});

// ---------------------------------------------------------------------------------------------------------------------
// A-R10-4: a superseded exit attempt that lands failed does not latch new entries
// ---------------------------------------------------------------------------------------------------------------------

test('R11 A-R10-4: a superseded replacement landing FAILED at its own balance assertion does not latch entries; its fee delta is still settled', async (t) => {
  const w = world();
  const { clock, dir, live, pos } = await opened(t, w, 'r11-4');
  live.ledger.patch(pos.positionId, { exitRequested: { id: 'r11-4-sl', fraction: 'all', reason: 'stop_loss', atMs: clock.now } });
  await second(w, live, clock, 'r11-4', 0);
  for (let i = 1; i <= 3; i++) await second(w, live, clock, 'r11-4', i);
  const [s1, s2] = sellBundles(w);
  assert.ok(s2, 'a replacement was sent');
  w.landAll(); // s1 executes; s2 (also asserting 200B) lands failed: InstructionError [its assertion, { Custom: 1 }]
  await second(w, live, clock, 'r11-4-land', 4);
  await second(w, live, clock, 'r11-4-land', 5);
  assert.equal(live.ledger.get(pos.positionId).status, 'CLOSED');
  const failed = live.journal.get(s2.sigs[0]);
  assert.equal(failed.state, 'FAILED_ONCHAIN');
  assert.equal(live.journal.get(s1.sigs[0]).state, 'LANDED');
  const risk = readFileSync(join(dir, Live.LIVE_RISK_LEDGER_FILE), 'utf8');
  assert.ok(risk.includes(s2.sigs[0]), 'the failed attempt\'s fee delta is in the risk ledger');
  const mint2 = w.addMint('r11-4-next');
  await live.onRecords([entryRecord(mint2, clock)]);
  assert.notEqual(live.statusFields().live.lastRefusals[0]?.reason, 'ONCHAIN_FAILURE_LATCHED', 'old code: 24 h entry lockout');
  assert.equal(w.net.calls.sentBundles.filter((b) => swapOf(b).side === 'BUY').length, 2, 'the next entry is sent');
  assert.equal(live.journal.recentFailedOnchain().length, 0);
  assert.equal(Live.isSupersededSellFailure(failed), true);

  // exactly that failure: any other index or code, a buy, a non-reduce-only entry, or unreadable bytes still latch
  const err = (e) => ({ ...failed, failure: { ...failed.failure, err: JSON.stringify(e) } });
  const idx = JSON.parse(failed.failure.err).InstructionError[0];
  assert.equal(Live.isSupersededSellFailure(err({ InstructionError: [idx, { Custom: 1 }] })), true);
  assert.equal(Live.isSupersededSellFailure(err({ InstructionError: [idx + 1, { Custom: 1 }] })), false);
  assert.equal(Live.isSupersededSellFailure(err({ InstructionError: [idx, { Custom: 6001 }] })), false);
  assert.equal(Live.isSupersededSellFailure(err({ InstructionError: [idx, 'InsufficientFunds'] })), false);
  assert.equal(Live.isSupersededSellFailure(err({ InstructionError: [idx, { Custom: 1, x: 1 }] })), false);
  assert.equal(Live.isSupersededSellFailure(err('InsufficientFundsForFee')), false);
  assert.equal(Live.isSupersededSellFailure({ ...failed, meta: { ...failed.meta, side: 'buy' } }), false);
  assert.equal(Live.isSupersededSellFailure({ ...failed, reduceOnly: false }), false);
  assert.equal(Live.isSupersededSellFailure({ ...failed, meta: { ...failed.meta, guard: { ...failed.meta.guard, baseUnits: '1' } } }), false);
  assert.equal(Live.isSupersededSellFailure({ ...failed, txBase64: 'AAAA' }), false);
  assert.equal(Live.isSupersededSellFailure({ ...failed, state: 'LANDED' }), false);
});
