// W67 (lane-b): the live meme breakers read CONFIRMED wallet deltas (R-145 / N-012), stale decisions are refused (R-147),
// and ENTRIES_OFF stops openings while exits run (R-246). Fake network only; throwaway keypair from a fixed seed.
import assert from 'node:assert/strict';
import { appendFileSync, existsSync, mkdtempSync, readFileSync, rmSync, unlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';

import { runOnce } from '../../meme_jito_runner.mjs';
import {
  ENTRIES_OFF_FILE, LIVE_LOSS_LATCH_FILE, LIVE_MAX_HOLD_MS, LIVE_RISK_LEDGER_FILE, confirmedWalletDelta, createMemeLiveRuntime,
} from '../../meme_live_executor.mjs';
import * as S from '../../../sol_jito_bot/sol_live_tx_signer.mjs';
import * as B from '../../../sol_jito_bot/jito_bundle_broadcaster.mjs';
import { createAtaIdempotentIx } from '../../../sol_jito_bot/sol_live_executor.mjs';
import * as F from '../../../sol_jito_bot/test/helpers/fake_solana_network.mjs';
import { landAndAdvance, withConfirmedTx } from './w67_live_risk_helpers.mjs';

const SIGNER = S.solanaSignerFromSeed(F.seedFor('w67-meme-loss-breaker'));
const PAYER = SIGNER.publicKey;
const START_SOL = 20_000_000_000n;
const STAKE = 200_000_000n;
const OLD_CODE_LOSS = 2_019_522_800n; // the audit's probe A on the unfixed code (phantom-review 2026-12-05, MEME-1)

function temp(t) {
  const dir = mkdtempSync(join(tmpdir(), 'apex-w67-meme-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  return dir;
}

/** The audit's probe world: a pump.fun-shaped fake whose landed bundles apply their simulated post-state to the chain. */
function world() {
  const sims = new Map();
  const confirmed = new Map(); // sig -> getTransaction delta of the payer, recorded when the bundle lands
  const value = new Map();
  const ataOf = (mint) => S.getAssociatedTokenAddress({ owner: PAYER, mint, tokenProgram: S.SPL_TOKEN_PROGRAM_ID });
  const held = (acct) => (acct ? BigInt(acct.data.readBigUInt64LE(64)) : 0n);
  const net = F.createFakeSolanaNetwork({
    tipFloorSol: '0.00001',
    simulate: ({ tx, pre, verified }) => {
      const keys = tx.message.staticAccountKeys;
      const tip = tx.message.compiledInstructions.at(-1).data.readBigUInt64LE(4);
      const swap = tx.message.compiledInstructions.find((ix) => keys[ix.programIdIndex] === S.PUMP_FUN_PROGRAM_ID);
      const buy = swap.data.subarray(0, 8).equals(S.anchorDiscriminator('buy'));
      const mint = keys[swap.accountKeyIndexes[2]];
      const [a, b] = [swap.data.readBigUInt64LE(8), swap.data.readBigUInt64LE(16)];
      const post = new Map(pre);
      const payer = pre.get(PAYER);
      const units = held(pre.get(ataOf(mint)));
      const fee = 25_000n;
      post.set(PAYER, { ...payer, lamports: buy ? payer.lamports - b - tip - fee - 2_039_280n : payer.lamports + b - tip - fee });
      post.set(ataOf(mint), { lamports: 2_039_280n, owner: S.SPL_TOKEN_PROGRAM_ID, data: F.tokenAccountData({ mint, owner: PAYER, amount: buy ? units + a : units - a }) });
      sims.set(verified.txSignature, { post, mint });
      return { post, unitsConsumed: 180_000 };
    },
  });
  net.setAccount(PAYER, { lamports: START_SOL });
  const provider = {
    last: null,
    async quote({ inputMint, outputMint, amount, slippageBps }) {
      const buy = inputMint === S.WSOL_MINT;
      const mint = buy ? outputMint : inputMint;
      const out = buy ? BigInt(amount) * 1_000n : (BigInt(amount) * (value.get(mint) ?? 1n)) / 1_000_000n;
      this.last = { buy, mint };
      return { inAmount: BigInt(amount), outAmount: out, minOutAmount: (out * (10_000n - BigInt(slippageBps))) / 10_000n };
    },
    async swapInstructions({ quote, userPublicKey }) {
      const { buy, mint } = this.last;
      const data = Buffer.concat([S.anchorDiscriminator(buy ? 'buy' : 'sell'), Buffer.alloc(16)]);
      data.writeBigUInt64LE(buy ? quote.outAmount : quote.inAmount, 8);
      data.writeBigUInt64LE(buy ? quote.inAmount : quote.minOutAmount, 16);
      const acct = (label, w = false) => ({ pubkey: F.pubkeyFor(label), isSigner: false, isWritable: w });
      return {
        setupInstructions: [createAtaIdempotentIx({ payer: userPublicKey, mint, tokenProgram: S.SPL_TOKEN_PROGRAM_ID })],
        swapInstruction: S.normalizeInstruction({ programId: S.PUMP_FUN_PROGRAM_ID, accounts: [
          acct('pump-global'), acct('pump-fee-recipient', true), { pubkey: mint, isSigner: false, isWritable: false },
          acct('pump-bonding-curve-' + mint, true), acct('pump-curve-ata-' + mint, true),
          { pubkey: ataOf(mint), isSigner: false, isWritable: true }, { pubkey: userPublicKey, isSigner: true, isWritable: true },
          { pubkey: S.SYSTEM_PROGRAM_ID, isSigner: false, isWritable: false }, { pubkey: S.SPL_TOKEN_PROGRAM_ID, isSigner: false, isWritable: false },
          acct('pump-event-authority'), { pubkey: S.PUMP_FUN_PROGRAM_ID, isSigner: false, isWritable: false },
        ], data }),
        cleanupInstructions: [],
        addressLookupTableAddresses: [],
      };
    },
  };
  const tokenBalance = (mint, amount) => [{ accountIndex: 1, mint, owner: PAYER, programId: S.SPL_TOKEN_PROGRAM_ID, uiTokenAmount: { amount: String(amount), decimals: 6 } }];
  const landAll = () => {
    for (const bundle of net.calls.sentBundles) for (const sig of bundle.sigs) {
      if (net.signatureStatuses.has(sig) || !sims.has(sig)) continue;
      const { post, mint } = sims.get(sig);
      const pre = net.accounts.get(PAYER).lamports;
      const preUnits = held(net.accounts.get(ataOf(mint)));
      landAndAdvance(net, sig);
      for (const [k, v] of post) if (v) net.accounts.set(k, v);
      confirmed.set(sig, { pre, post: net.accounts.get(PAYER).lamports, preTokenBalances: tokenBalance(mint, preUnits), postTokenBalances: tokenBalance(mint, held(net.accounts.get(ataOf(mint)))) });
    }
  };
  const ctl = { txMode: 'ok' };
  ctl.fetch = withConfirmedTx(net.fetch, PAYER, (sig) => {
    if (ctl.txMode === 'error') throw new Error('getTransaction unavailable');
    return confirmed.get(sig) ?? null;
  });
  return { net, provider, value, landAll, ctl, ataOf };
}

const liveEnv = (extra = {}) => ({
  MEME_JITO_PRIVATE_KEY: JSON.stringify([...F.seedFor('w67-meme-loss-breaker'), ...SIGNER.publicKeyBytes]),
  MEME_JITO_RPC_URLS: `${F.FAKE_RPC_URL},${F.FAKE_FALLBACK_RPC_URL}`, // two providers serving the same chain (W69 head quorum)
  MEME_JITO_BLOCK_ENGINE_URLS: F.FAKE_BLOCK_ENGINE_URL,
  ...extra,
});

async function runtime(t, w, { dir, clock, limits = {}, env = liveEnv() }) {
  const rt = await createMemeLiveRuntime({
    env, stateDir: dir, limits: { maxConcurrent: 3, maxTipLamports: 20_000_000n, ...limits }, fetchImpl: w.ctl.fetch,
    signerLockDir: join(dir, 'locks'), haltPaths: [join(dir, 'GLOBAL_HALT'), join(dir, 'HALT')], swapProvider: w.provider, nowFn: () => clock.now,
  });
  t.after(() => rt.release());
  return rt;
}

/** The audit's M1 launch frame (probe A): no quote, so the shadow book never paper-fills and only the live leg trades. */
function frame(i, t0, { decisionOffsetMs, slotOffset, devSell = false }) {
  const mint = F.pubkeyFor('w67-probe-mint-' + i);
  const at = (slot, ms, index = 0) => ({ slot, ms: t0 + ms, index });
  const base = 1000 + i * 100;
  const decision = at(base + slotOffset, decisionOffsetMs);
  const events = [{ kind: 'authority', ref: 'auth-' + i, at: at(base, 0, 1), mintLive: false, freezeLive: false, lpLocked: true }];
  if (devSell) events.push({ kind: 'sell', ref: 'devsell-' + i, seller: 'dev-' + i, quantity: '1', at: at(base + slotOffset, decisionOffsetMs - 1) });
  const f = {
    launch: { kind: 'launch', ref: 'launch-' + i, at: at(base, 0), chain: 'solana', venue: 'pump.fun', asset: mint, deployer: 'dev-' + i,
      supply: '1000000000000000', earlierSuccess: true, socialsPresent: true, metadataBps: '9000' },
    decision, events, complete: true,
    h1H2: {
      h1: { observedMs: decision.ms, volumeUsd: '1000', uniqueTraders: 10, baselineVolumePerTraderUsd: '100', perpListed: false,
        circularFlowRatio: '0', sharedFunderRatio: '0', volumeMultiple: '1', holderGrowthRatio: '0.10', roundRepeatRatio: '0' },
      h2: { observedMs: decision.ms, previousMs: decision.ms - 60_000, totalSupply: '1000000000000000', perpListed: false,
        prevClusterBalance: '0', clusterBalance: '0', largestWalletBalance: '0' },
    },
  };
  return { f, mint };
}

/** Probe A, live-only: N rugged M1 launches through the real runner; returns lamports lost and the live risk status. */
async function rugRun(t, { n = 10, limits = {} } = {}) {
  const dir = temp(t);
  const w = world();
  const clock = { now: 1_900_000_000_000 };
  const live = await runtime(t, w, { dir, clock, limits });
  const scannerEnv = B.deriveScannerEnv({});
  writeFileSync(join(dir, 'feed.jsonl'), '');
  const feed = (f) => appendFileSync(join(dir, 'feed.jsonl'), JSON.stringify(f) + '\n');
  for (let i = 0; i < n; i++) {
    const t0 = clock.now;
    const { f: f0, mint } = frame(i, t0, { decisionOffsetMs: 10, slotOffset: 0 });
    w.net.setAccount(mint, { lamports: 1_461_600n, owner: S.SPL_TOKEN_PROGRAM_ID, data: (() => { const b = Buffer.alloc(82); b[45] = 1; return b; })() });
    w.value.set(mint, 1n); // after the rug, the position sells for ~0
    clock.now = t0 + 20; // the runner reads the frame 10 ms after its decision
    feed(f0);
    await runOnce({ stateDir: dir, env: scannerEnv, live });
    w.landAll(); clock.now += 1500; await live.tick({ force: true });
    feed(frame(i, t0, { decisionOffsetMs: 3000, slotOffset: 7, devSell: true }).f);
    await runOnce({ stateDir: dir, env: scannerEnv, live });
    w.landAll(); await live.tick({ force: true });
    clock.now += LIVE_MAX_HOLD_MS.M1 + 1000;
    await live.tick({ force: true }); w.landAll(); await live.tick({ force: true });
    clock.now += 60_000;
  }
  return { dir, w, live, clock, lost: START_SOL - w.net.accounts.get(PAYER).lamports, status: live.statusFields() };
}

test('R-145 probe A: the 2.02 SOL rug run now stops at the 1 SOL daily cap from CONFIRMED live deltas (old code: 2.0195 SOL, breaker silent)', async (t) => {
  const { lost, status, w, dir } = await rugRun(t);
  assert.ok(lost < OLD_CODE_LOSS, `lost ${lost}`);
  assert.ok(lost <= 1_000_000_000n, `live loss ${lost} stays within MEME_JITO_DAILY_LOSS_LAMPORTS`);
  assert.equal(w.net.calls.sentBundles.length, 8, '4 buys + 4 sells; launches 5-10 never buy');
  assert.equal(status.live.stats.skipped.LIVE_DAILY_RESERVE_CAP, 6);
  assert.equal(BigInt(status.liveRisk.dailyPnlLamports), -lost, 'the live ledger equals the wallet loss exactly');
  assert.equal(status.liveRisk.consecutiveLosses, 4);
  const rows = readFileSync(join(dir, LIVE_RISK_LEDGER_FILE), 'utf8').trim().split('\n').map(JSON.parse);
  assert.deepEqual(rows.map((r) => r.kind).filter((k) => k !== 'delta'), ['close', 'close', 'close', 'close']);
  assert.equal(rows.filter((r) => r.kind === 'delta').length, 8, 'one confirmed delta per landed bundle');
});

test('R-145 / N-012: five confirmed live losses latch a durable file that survives restart; only the owner clears it', async (t) => {
  const { lost, status, w, dir, live, clock } = await rugRun(t, { limits: { dailyLossCap: 10_000_000_000n } });
  assert.equal(w.net.calls.sentBundles.length, 10, '5 buys + 5 sells, then the kill');
  assert.ok(lost > 1_000_000_000n && lost < 1_020_000_000n, `lost ${lost} (control run in the audit: 1.0098 SOL)`);
  assert.equal(status.liveRisk.latched, true);
  assert.equal(status.liveRisk.blocked, 'LIVE_LOSS_LATCHED');
  assert.equal(status.live.stats.skipped.LIVE_LOSS_LATCHED, 5);
  assert.equal(JSON.parse(readFileSync(join(dir, LIVE_LOSS_LATCH_FILE), 'utf8')).reason, 'consecutive_losses');
  live.release();
  // restart: read back from disk, still latched
  const again = await runtime(t, w, { dir, clock, limits: { dailyLossCap: 10_000_000_000n } });
  assert.equal(again.statusFields().liveRisk.consecutiveLosses, 5);
  // a fresh mint: the fake's static blockhash would otherwise sign a byte-identical copy of launch 0's buy
  const mint = F.pubkeyFor('w67-after-restart');
  w.net.setAccount(mint, { lamports: 1_461_600n, owner: S.SPL_TOKEN_PROGRAM_ID, data: (() => { const b = Buffer.alloc(82); b[45] = 1; return b; })() });
  const rec = (ref) => ({ decision: { slot: 1, ms: clock.now, index: 0 }, market: { chain: 'solana', venue: 'pump.fun', asset: mint }, actions: [{ kind: 'entry_intent', strategy: 'M1', budgetLamports: STAKE, triggerRef: ref }] });
  await again.onRecords([rec('after-restart')]);
  assert.equal(w.net.calls.sentBundles.length, 10, 'latched across restart');
  unlinkSync(join(dir, LIVE_LOSS_LATCH_FILE)); // the owner's clear
  await again.onRecords([rec('after-clear')]);
  assert.equal(w.net.calls.sentBundles.length, 11, 'cleared by the owner: the streak restarts');
  assert.equal(again.statusFields().liveRisk.consecutiveLosses, 0);
  assert.ok(readFileSync(join(dir, LIVE_RISK_LEDGER_FILE), 'utf8').includes('"kind":"clear"'));
});

test('R-145: a realized daily loss at the cap (read back from the ledger) latches daily_loss_cap', async (t) => {
  const dir = temp(t);
  const clock = { now: 1_900_000_000_000 };
  const row = { schema: 'apex.meme_jito_bot.live_risk.v1', kind: 'close', positionId: 'p0', pnlLamports: '-1000000000', streak: true, atMs: clock.now - 1000 };
  writeFileSync(join(dir, LIVE_RISK_LEDGER_FILE), JSON.stringify(row) + '\n');
  const w = world();
  const live = await runtime(t, w, { dir, clock });
  const mint = F.pubkeyFor('w67-daily');
  w.net.setAccount(mint, { lamports: 1_461_600n, owner: S.SPL_TOKEN_PROGRAM_ID, data: (() => { const b = Buffer.alloc(82); b[45] = 1; return b; })() });
  await live.onRecords([{ decision: { slot: 1, ms: clock.now, index: 0 }, market: { chain: 'solana', venue: 'pump.fun', asset: mint }, actions: [{ kind: 'entry_intent', strategy: 'M1', budgetLamports: STAKE, triggerRef: 'd' }] }]);
  assert.equal(w.net.calls.sentBundles.length, 0);
  assert.equal(JSON.parse(readFileSync(join(dir, LIVE_LOSS_LATCH_FILE), 'utf8')).reason, 'daily_loss_cap');
});

/** One landed, OPEN live position on `mint` plus a runtime, for the gate tests below. */
async function openPosition(t, { env = liveEnv(), dirSetup = null } = {}) {
  const dir = temp(t);
  dirSetup?.(dir);
  const w = world();
  const clock = { now: 1_900_000_000_000 };
  const live = await runtime(t, w, { dir, clock, env });
  const mintAcct = () => { const b = Buffer.alloc(82); b[45] = 1; return { lamports: 1_461_600n, owner: S.SPL_TOKEN_PROGRAM_ID, data: b }; };
  const mint = F.pubkeyFor('w67-open');
  const other = F.pubkeyFor('w67-other');
  w.net.setAccount(mint, mintAcct());
  w.net.setAccount(other, mintAcct());
  const rec = (asset, ref, ms = clock.now, strategy = 'M1') => ({ decision: { slot: 1, ms, index: 0 }, market: { chain: 'solana', venue: 'pump.fun', asset }, actions: [{ kind: 'entry_intent', strategy, budgetLamports: STAKE, triggerRef: ref }] });
  return { dir, w, clock, live, mint, other, rec };
}

test('R-147: a stale decision is refused before any quote or bundle (old code bought decisions 10 min and 6 h old); a fresh one buys', async (t) => {
  const { w, clock, live, mint, other, rec } = await openPosition(t);
  await live.onRecords([rec(mint, 'ten-min', clock.now - 600_000), rec(mint, 'six-h', clock.now - 6 * 3_600_000, 'M4'), rec(mint, 'two-s', clock.now - 2_000)]);
  await live.onRecords([rec(mint, 'no-stamp')].map(({ decision, ...r }) => r));
  await live.onRecords([rec(mint, 'future', clock.now + 3_600_000)]);
  assert.equal(w.net.calls.sentBundles.length, 0);
  assert.deepEqual(live.statusFields().live.stats.skipped, { LIVE_DECISION_STALE: 4, LIVE_DECISION_CLOCK_SKEW: 1 });
  await live.onRecords([rec(other, 'm4-four-s', clock.now - 4_000, 'M4'), rec(mint, 'fresh', clock.now - 10)]);
  assert.equal(w.net.calls.sentBundles.length, 2, 'M4 within 5 s and M1 within 1 s both buy');
});

test('R-147: MEME_JITO_LIVE_MAX_DECISION_AGE_MS overrides every strategy; exits are never age-limited', async (t) => {
  const { w, clock, live, mint, rec } = await openPosition(t, { env: liveEnv({ MEME_JITO_LIVE_MAX_DECISION_AGE_MS: '30000' }) });
  await live.onRecords([rec(mint, 'twenty-s', clock.now - 20_000)]);
  assert.equal(w.net.calls.sentBundles.length, 1);
  w.landAll(); await live.tick({ force: true });
  assert.equal(live.ledger.list()[0].status, 'OPEN');
  // an exit decided an hour ago still goes
  await live.onRecords([{ decision: { slot: 1, ms: clock.now - 3_600_000, index: 0 }, market: { chain: 'solana', venue: 'pump.fun', asset: mint }, actions: [{ kind: 'exit_fill', strategy: 'M1', closed: true, reason: 'dev_or_top5_sell' }] }]);
  assert.equal(w.net.calls.sentBundles.length, 2);
  assert.equal(live.ledger.list()[0].status, 'PENDING_EXIT');
});

for (const mode of ['file', 'env']) {
  test(`R-246 (${mode}): ENTRIES_OFF blocks a new entry but the open position still exits`, async (t) => {
    const env = mode === 'env' ? liveEnv({ MEME_JITO_ENTRIES_OFF: '1' }) : liveEnv();
    const { dir, w, clock, live, mint, other, rec } = await openPosition(t, { env });
    if (mode === 'env') {
      await live.onRecords([rec(mint, 'blocked')]);
      assert.equal(w.net.calls.sentBundles.length, 0);
      assert.equal(live.statusFields().liveRisk.blocked, 'LIVE_ENTRIES_OFF');
      return;
    }
    await live.onRecords([rec(mint, 'opens')]);
    w.landAll(); await live.tick({ force: true });
    writeFileSync(join(dir, ENTRIES_OFF_FILE), '');
    await live.onRecords([rec(other, 'blocked')]);
    assert.equal(w.net.calls.sentBundles.length, 1, 'no entry while entries are off');
    assert.equal(live.statusFields().live.stats.skipped.LIVE_ENTRIES_OFF, 1);
    clock.now += LIVE_MAX_HOLD_MS.M1 + 1;
    await live.tick({ force: true });
    assert.equal(w.net.calls.sentBundles.length, 2, 'the exit went out');
    w.landAll(); await live.tick({ force: true });
    assert.equal(live.ledger.list().find((p) => p.mint === mint).status, 'CLOSED');
    unlinkSync(join(dir, ENTRIES_OFF_FILE));
    await live.onRecords([rec(other, 'back-on')]);
    assert.equal(w.net.calls.sentBundles.length, 3);
  });
}

test('R-145 fail closed: an unreadable confirmed delta refuses openings, never exits; a corrupt ledger refuses openings', async (t) => {
  const { w, clock, live, mint, other, rec } = await openPosition(t);
  w.ctl.txMode = 'error';
  await live.onRecords([rec(mint, 'opens')]);
  w.landAll(); await live.tick({ force: true });
  await live.onRecords([rec(other, 'blocked')]);
  assert.equal(w.net.calls.sentBundles.length, 1);
  assert.equal(live.statusFields().liveRisk.blocked, 'LIVE_DELTA_UNREAD');
  clock.now += LIVE_MAX_HOLD_MS.M1 + 1;
  await live.tick({ force: true });
  assert.equal(w.net.calls.sentBundles.length, 2, 'the exit still went out');
  w.ctl.txMode = 'ok';
  w.landAll(); clock.now += 1_001; await live.tick({ force: true }); // past the 1 s per-signature retry
  assert.equal(live.statusFields().liveRisk.blocked, null, 'reads once the RPC answers');

  const bad = await openPosition(t, { dirSetup: (dir) => writeFileSync(join(dir, LIVE_RISK_LEDGER_FILE), '{"schema":"apex.meme_jito_bot.live_risk.v1","kind":"close"') });
  await bad.live.onRecords([bad.rec(bad.mint, 'torn')]);
  assert.equal(bad.w.net.calls.sentBundles.length, 0);
  assert.equal(bad.live.statusFields().liveRisk.blocked, 'LIVE_RISK_LEDGER_UNREADABLE');
});

test('confirmedWalletDelta: payer SOL + WSOL lamports and the mint units; refuses a tx whose fee payer is not ours', () => {
  const mint = F.pubkeyFor('w67-delta');
  const tb = (m, amount) => ({ accountIndex: 1, mint: m, owner: PAYER, uiTokenAmount: { amount, decimals: 6 } });
  const tx = { slot: 7, transaction: { message: { accountKeys: [PAYER] } }, meta: { preBalances: [10_000_000_000], postBalances: [9_700_000_000],
    preTokenBalances: [tb(S.WSOL_MINT, '0'), tb(mint, '5')], postTokenBalances: [tb(S.WSOL_MINT, '100000000'), tb(mint, '1005')] } };
  assert.deepEqual(confirmedWalletDelta(tx, { payer: PAYER, mint }), { slot: '7', solDeltaLamports: '-200000000', tokenDeltaUnits: '1000' });
  assert.equal(confirmedWalletDelta({ ...tx, transaction: { message: { accountKeys: [F.pubkeyFor('someone')] } } }, { payer: PAYER, mint }), null);
  assert.equal(confirmedWalletDelta({ ...tx, meta: { ...tx.meta, postBalances: [] } }, { payer: PAYER, mint }), null);
  assert.equal(confirmedWalletDelta(null, { payer: PAYER, mint }), null);
  assert.ok(!existsSync(join(tmpdir(), LIVE_LOSS_LATCH_FILE)));
});

test('review P1: a hung getTransaction never delays an arriving exit_fill while still blocking entries fail-closed', async (t) => {
  const dir = temp(t);
  const w = world();
  const clock = { now: 1_900_000_000_000 };
  let releaseGetTx = null;
  let resolveGetTxStarted = null;
  const getTxStartedPromise = new Promise((resolve) => { resolveGetTxStarted = resolve; });
  let getTxStarted = false;
  const slowFetch = async (url, init) => {
    const body = typeof init?.body === 'string' ? JSON.parse(init.body) : null;
    if (body?.method === 'getTransaction') {
      getTxStarted = true;
      resolveGetTxStarted?.();
      await new Promise((resolve) => { releaseGetTx = resolve; });
      return new Response(JSON.stringify({ jsonrpc: '2.0', id: body.id, result: null }), { status: 200 });
    }
    return w.ctl.fetch(url, init);
  };
  const live = await createMemeLiveRuntime({
    env: liveEnv(), stateDir: dir, limits: { maxConcurrent: 3, maxTipLamports: 20_000_000n }, fetchImpl: slowFetch,
    signerLockDir: join(dir, 'locks'), haltPaths: [join(dir, 'GLOBAL_HALT'), join(dir, 'HALT')], swapProvider: w.provider, nowFn: () => clock.now,
  });
  t.after(() => { releaseGetTx?.(); live.release(); });
  const mint = F.pubkeyFor('w67-slow-tx-mint');
  const other = F.pubkeyFor('w67-slow-tx-other');
  const mintAcct = () => { const b = Buffer.alloc(82); b[45] = 1; return { lamports: 1_461_600n, owner: S.SPL_TOKEN_PROGRAM_ID, data: b }; };
  w.net.setAccount(mint, mintAcct());
  w.net.setAccount(other, mintAcct());
  const rec = (asset, ref) => ({ decision: { slot: 1, ms: clock.now, index: 0 }, market: { chain: 'solana', venue: 'pump.fun', asset }, actions: [{ kind: 'entry_intent', strategy: 'M1', budgetLamports: STAKE, triggerRef: ref }] });

  await live.onRecords([rec(mint, 'open-1')]);
  assert.equal(w.net.calls.sentBundles.length, 1);
  w.landAll();
  clock.now += 1_500; // past reconcileMs so non-force tick reconciles LANDED -> OPEN and kicks settleRisk
  await live.tick();
  await Promise.race([getTxStartedPromise, new Promise((r) => setTimeout(r, 1_000))]);
  assert.equal(getTxStarted, true, 'background settleRisk must be actively waiting on getTransaction');
  assert.equal(live.ledger.list()[0].status, 'OPEN');

  // While getTransaction is STILL hung, a new entry MUST be refused (LIVE_DELTA_UNREAD)...
  await live.onRecords([rec(other, 'blocked-while-hung')]);
  assert.equal(w.net.calls.sentBundles.length, 1);
  assert.equal(live.statusFields().liveRisk.blocked, 'LIVE_DELTA_UNREAD');

  // ...and an arriving exit_fill MUST send IMMEDIATELY without waiting for getTransaction!
  const t0 = Date.now();
  await live.onRecords([{ decision: { slot: 2, ms: clock.now, index: 0 }, market: { chain: 'solana', venue: 'pump.fun', asset: mint }, actions: [{ kind: 'exit_fill', strategy: 'M1', closed: true, reason: 'dev_or_top5_sell' }] }]);
  const elapsedMs = Date.now() - t0;
  assert.equal(w.net.calls.sentBundles.length, 2, 'exit bundle went out while getTransaction was still hung');
  assert.ok(elapsedMs < 1_500, `exit must not block on hung getTransaction (took ${elapsedMs}ms)`);
  releaseGetTx?.();
});

test('review P2-1: a failed LIVE_LOSS_LATCH file write never appends a latch row that restart could misread as an owner clear', async (t) => {
  const dir = temp(t);
  const clock = { now: 1_900_000_000_000 };
  const closeRows = Array.from({ length: 5 }, (_, i) =>
    JSON.stringify({ schema: 'apex.meme_jito_bot.live_risk.v1', kind: 'close', positionId: `p${i}`, pnlLamports: '-100000000', streak: true, atMs: clock.now - 1000 + i })
  ).join('\n') + '\n';
  writeFileSync(join(dir, LIVE_RISK_LEDGER_FILE), closeRows);
  // Make the latch file parent unwritable by pointing latchFile at a path inside a regular file.
  const blocker = join(dir, 'not_a_dir');
  writeFileSync(blocker, 'x');
  const { createLiveRiskLedger } = await import('../../meme_live_executor.mjs');
  const led = createLiveRiskLedger({ file: join(dir, LIVE_RISK_LEDGER_FILE), latchFile: join(blocker, LIVE_LOSS_LATCH_FILE), nowFn: () => clock.now });
  led.latch('consecutive_losses');
  assert.equal(led.unreadable, 'LIVE_LOSS_LATCH_WRITE_FAILED');
  assert.ok(!readFileSync(join(dir, LIVE_RISK_LEDGER_FILE), 'utf8').includes('"kind":"latch"'), 'no latch row appended when latch file write failed');
  // Restart with a normal latch path: streak is STILL 5 (syncClear did NOT reset it).
  const restarted = createLiveRiskLedger({ file: join(dir, LIVE_RISK_LEDGER_FILE), latchFile: join(dir, LIVE_LOSS_LATCH_FILE), nowFn: () => clock.now });
  restarted.syncClear();
  assert.equal(restarted.totals().streak, 5, 'five-loss streak survives restart when earlier latch file write failed');
});

test('review P2-3: unclosed ATA rent is excluded from the 5-loss streak while daily/rolling caps keep exact wallet delta', async (t) => {
  const dir = temp(t);
  const clock = { now: 1_900_000_000_000 };
  const mint = F.pubkeyFor('w67-ata-rent-mint');
  const ata = S.getAssociatedTokenAddress({ owner: PAYER, mint, tokenProgram: S.SPL_TOKEN_PROGRAM_ID });
  const rent = 2_039_280n;
  const tb = (amount) => [{ accountIndex: 1, mint, owner: PAYER, uiTokenAmount: { amount: String(amount), decimals: 6 } }];
  // Buy spends 100M stake + 2,039,280 ATA rent (created 0 -> rent).
  const buyTx = {
    slot: 10,
    transaction: { message: { accountKeys: [PAYER, ata] } },
    meta: { preBalances: [10_000_000_000, 0], postBalances: [9_897_960_720, Number(rent)], preTokenBalances: [], postTokenBalances: tb(1000) },
  };
  // Sell recovers 101M (+1M trading profit), ATA stays open with rent intact.
  const sellTx = {
    slot: 11,
    transaction: { message: { accountKeys: [PAYER, ata] } },
    meta: { preBalances: [9_897_960_720, Number(rent)], postBalances: [9_998_960_720, Number(rent)], preTokenBalances: tb(1000), postTokenBalances: tb(0) },
  };
  const dBuy = confirmedWalletDelta(buyTx, { payer: PAYER, mint, tokenAta: ata });
  const dSell = confirmedWalletDelta(sellTx, { payer: PAYER, mint, tokenAta: ata });
  assert.equal(dBuy.ataRentDeltaLamports, rent.toString());
  assert.equal(dSell.ataRentDeltaLamports, undefined);

  const { createLiveRiskLedger } = await import('../../meme_live_executor.mjs');
  const led = createLiveRiskLedger({ file: join(dir, LIVE_RISK_LEDGER_FILE), latchFile: join(dir, LIVE_LOSS_LATCH_FILE), nowFn: () => clock.now });
  led.recordDelta({ txSignature: 'sig-buy-1', positionId: 'pos-small-win', side: 'buy', ...dBuy });
  led.recordDelta({ txSignature: 'sig-sell-1', positionId: 'pos-small-win', side: 'sell', ...dSell });
  led.recordClose('pos-small-win', { streak: true });
  const tot = led.totals();
  assert.equal(tot.daily, -1_039_280n, 'daily wallet PnL keeps exact confirmed wallet SOL delta');
  assert.equal(tot.streak, 0, 'small +1M lamport winner is NOT counted as a loss because -2.039M is reclaimable ATA rent');
});
