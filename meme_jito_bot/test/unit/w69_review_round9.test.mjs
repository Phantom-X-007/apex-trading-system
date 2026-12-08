// W69 (lane-b) fix round 9 on PR #734: the cross-vendor review of 57b6d057 reproduced two P1 and one P2.
//   A-R8-1 (liveness): a primary 502 or one slot behind the persisted floor left the trust anchor empty, every honest
//           secondary IMPLAUSIBLE and the HALT restart of an open position refused (exit 2, GAS_TELEMETRY_UNREAD); a
//           primary dead from the start wedged flatten for an hour with two agreeing secondaries; with 4 endpoints the
//           balance reader compared one other endpoint only, so one lying endpoint wedged exits.
//   A-R8-2 (double sell): a primary's "processed" status vouched for a rogue's confirmed+err claim; the lone-claim wait
//           timed out against an ADVANCING primary; two conflicting claims "corroborated" each other. Each turned a 50%
//           take-profit into 100% sold.
//   A-R8-3: the 400 ms/slot bound was slower than mainnet; confirmed and finalized heights shared one anchor; with the
//           primary down a stop-loss waited 20 s + 20 s before it was signed.
// Two-failed-fixes rule: rounds 5-8 all assumed exit SAFETY must come from agreement between RPC answers. Tested here
// and replaced: every sell now asserts ON CHAIN the balance it was sized from (a self TransferChecked, which SPL Token /
// Token-2022 refuse with InsufficientFunds when the account holds less, and otherwise is a no-op), and a half request's
// replacement reuses its first attempt's size. So no RPC answer can make two sells of one request execute; the fake chain
// (w69_live_world.mjs) honours the assertion as SPL Token does. Liveness then never waits on corroboration: exits size and
// sign from any usable endpoint at once; only bookkeeping (LANDED / FAILED / EXPIRED, a balance that moves or closes a
// position) needs the primary, two agreeing endpoints, or a primary not advancing. Every R9 test failed on 57b6d057.
// Fake network only; throwaway keypair from a fixed seed; nothing armed outside the fake world.
import assert from 'node:assert/strict';
import { writeFileSync } from 'node:fs';
import { join } from 'node:path';
import test from 'node:test';

import * as S from '../../../sol_jito_bot/sol_live_tx_signer.mjs';
import * as F from '../../../sol_jito_bot/test/helpers/fake_solana_network.mjs';
import * as Live from '../../meme_live_executor.mjs';
import { main } from '../../meme_jito_runner.mjs';
import { PAYER, balanceAssertOf, entryRecord, launchFrame, liveEnv, temp, world } from './w69_live_world.mjs';

const T0 = 1_900_000_000_000;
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
const onChainUnits = (w, mint) => w.net.accounts.get(w.ataOf(mint)).data.readBigUInt64LE(64);
const urlsOf = (k) => Array.from({ length: k }, (_x, i) => `https://rpc${i}.r9.fake-solana.test/`);

/** `k` endpoints over the honest fake chain; `handlers[i](req)` may answer instead (a Response) or pass (null). */
function multiRpc(w, k, handlers = {}) {
  const urls = urlsOf(k);
  const calls = urls.map(() => []);
  const fetchImpl = async (url, init) => {
    const i = urls.indexOf(String(url));
    if (i >= 0) {
      const req = typeof init?.body === 'string' ? JSON.parse(init.body) : null;
      calls[i].push(req?.method);
      const r = handlers[i] ? await handlers[i](req) : null;
      return r ?? w.fetch(F.FAKE_RPC_URL, init);
    }
    return w.fetch(url, init);
  };
  return { urls, calls, fetchImpl, env: liveEnv({ MEME_JITO_RPC_URLS: urls.join(',') }) };
}

async function liveRuntime(t, w, { fetchImpl, env, clock, dir = temp(t) }) {
  const live = await Live.createMemeLiveRuntime({
    env, stateDir: dir, limits: { maxConcurrent: 3, maxTipLamports: 20_000_000n }, fetchImpl, signerLockDir: join(dir, 'locks'),
    haltPaths: [join(dir, 'HALT')], swapProvider: w.provider, nowFn: () => clock.now,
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

// ---------------------------------------------------------------------------------------------------------------
// (1) Safety by construction: the sell's on-chain balance assertion
// ---------------------------------------------------------------------------------------------------------------

test('R9 signer: a self TransferChecked of the payer\'s own token account is allowed in a swap as a balance assertion; anything else stays forbidden', () => {
  const mint = F.pubkeyFor('r9-assert-mint');
  const tip = { account: S.JITO_TIP_ACCOUNTS[0], lamports: 10_000n };
  const swap = S.normalizeInstruction({ programId: S.PUMP_FUN_PROGRAM_ID, keys: [{ pubkey: PAYER, isSigner: true, isWritable: true }], data: Buffer.alloc(24) });
  const build = (assertion) => S.composeSwapInstructions({ payer: PAYER, computeUnitLimit: 400_000n, computeUnitPriceMicroLamports: 1n, setupInstructions: [assertion], swapInstructions: [swap], tip });
  const ok = S.tokenBalanceAssertIx({ owner: PAYER, mint, minUnits: 200n, decimals: 6 });
  assert.deepEqual([ok.programId, ok.keys[0].pubkey, ok.keys[2].pubkey, ok.data.length, ok.data[0]], [S.SPL_TOKEN_PROGRAM_ID, S.getAssociatedTokenAddress({ owner: PAYER, mint }), S.getAssociatedTokenAddress({ owner: PAYER, mint }), 10, 12]);
  const analysis = S.validateAtomicLayout(build(ok), { payer: PAYER, kind: 'swap' });
  assert.deepEqual(analysis.balanceAsserts.map((a) => [a.account, a.mint, a.minUnits, a.decimals]), [[S.getAssociatedTokenAddress({ owner: PAYER, mint }), mint, 200n, 6]]);
  const t22 = S.tokenBalanceAssertIx({ owner: PAYER, mint, tokenProgram: S.SPL_TOKEN_2022_PROGRAM_ID, minUnits: 1n, decimals: 9 });
  assert.equal(S.validateAtomicLayout(build(t22), { payer: PAYER, kind: 'swap' }).balanceAsserts[0].tokenProgram, S.SPL_TOKEN_2022_PROGRAM_ID);

  const other = F.pubkeyFor('r9-someone-else');
  const variants = {
    'a real transfer (destination differs)': { ...ok, keys: [ok.keys[0], ok.keys[1], { ...ok.keys[0], pubkey: S.getAssociatedTokenAddress({ owner: other, mint }) }, ok.keys[3]] },
    'another owner\'s token account': S.tokenBalanceAssertIx({ owner: other, mint, minUnits: 5n, decimals: 6 }),
    'a mint the account is not for': { ...ok, keys: [ok.keys[0], { ...ok.keys[1], pubkey: F.pubkeyFor('r9-other-mint') }, ok.keys[2], ok.keys[3]] },
    'zero units': { ...ok, data: Buffer.from([12, 0, 0, 0, 0, 0, 0, 0, 0, 6]) },
  };
  for (const [label, ix] of Object.entries(variants)) {
    assert.throws(() => S.validateAtomicLayout(build(ix), { payer: PAYER, kind: 'swap' }), (err) => ['TOKEN_INSTRUCTION_FORBIDDEN', 'FOREIGN_SIGNER_REQUIRED'].includes(err.code), label);
  }
  assert.throws(() => S.tokenBalanceAssertIx({ owner: PAYER, mint, minUnits: 0n, decimals: 6 }), /minUnits/);
  assert.throws(() => S.tokenBalanceAssertIx({ owner: PAYER, mint, tokenProgram: S.SYSTEM_PROGRAM_ID, minUnits: 1n, decimals: 6 }), /SPL Token/);
});

test('R9 every sell carries exactly one balance assertion: its own token account, the balance it was sized from; the guard refuses a sell without it', async (t) => {
  const w = world();
  const { clock, mint, live, pos } = await opened(t, w, multiRpc(w, 2), 'r9-assert-every-sell');
  live.ledger.patch(pos.positionId, { exitRequested: { fraction: 'half', reason: 'take_profit', atMs: clock.now } });
  clock.now += 1_000;
  await live.tick({ force: true });
  const half = w.net.calls.sentBundles.at(-1);
  const a1 = balanceAssertOf(S.decodeV0Transaction(half.txs[0]));
  assert.deepEqual([swapOf(half).amount, a1.account, a1.minUnits], [100_000_000_000n, w.ataOf(mint), 200_000_000_000n]);
  const g = live.journal.get(half.sigs[0]).meta.guard;
  assert.deepEqual([g.baseUnits, g.plannedUnits], ['200000000000', '100000000000'], 'the journal records what the request sells');

  const guard = Live.memeExitGuard({ payer: PAYER, tokenAta: w.ataOf(mint), mint });
  const ctx = (balanceAsserts, baseUnits = 200n) => ({
    addresses: [PAYER, w.ataOf(mint)], pre: [{ lamports: 10n }, null], post: [{ lamports: 10n }, null],
    signed: { analysis: { priorityFeeLamports: 0n, balanceAsserts } }, plan: { expectedTip: { lamports: 0n }, meta: { minOutAmount: 0n, amountUnits: 100n, baseUnits } },
  });
  const assertOn = (account, minUnits) => [{ account, mint, minUnits }];
  assert.equal(guard(ctx([])).reason, 'EXIT_BALANCE_ASSERT_MISSING');
  assert.equal(guard(ctx(assertOn(F.pubkeyFor('elsewhere'), 200n))).reason, 'EXIT_BALANCE_ASSERT_MISSING');
  assert.equal(guard(ctx(assertOn(w.ataOf(mint), 199n))).reason, 'EXIT_BALANCE_ASSERT_MISSING');
  assert.equal(guard(ctx(assertOn(w.ataOf(mint), 50n), 50n)).reason, 'EXIT_BALANCE_ASSERT_MISSING', 'a sell above its base is refused');
  assert.equal(guard(ctx(assertOn(w.ataOf(mint), 200n))).ok, true);
});

test('R9 by construction: a half take-profit WRONGLY judged failed while it is still in flight: the replacement reuses 200B / 100B and the chain refuses it; 50% sold, never 100%', async (t) => {
  const w = world();
  const { clock, mint, live, pos } = await opened(t, w, multiRpc(w, 2), 'r9-wrong-failed-inflight');
  live.ledger.patch(pos.positionId, { exitRequested: { fraction: 'half', reason: 'take_profit', atMs: clock.now } });
  clock.now += 1_000;
  await live.tick({ force: true });
  const sell1 = live.ledger.get(pos.positionId).exitTxSignature;
  // ANY wrong bookkeeping (a lying or broken endpoint, a fork, a bug): sell1 is marked FAILED while it can still land
  live.journal.markFailedOnchain(sell1, { injected: 'r9 test' });
  clock.now += 1_000;
  await live.tick({ force: true });
  const sell2 = live.ledger.get(pos.positionId).exitTxSignature;
  assert.notEqual(sell2, sell1, 'a replacement was signed and sent');
  const b2 = w.net.calls.sentBundles.find((b) => b.sigs[0] === sell2);
  assert.deepEqual([swapOf(b2).amount, balanceAssertOf(S.decodeV0Transaction(b2.txs[0])).minUnits], [100_000_000_000n, 200_000_000_000n], 'the replacement reuses the first attempt\'s size, never re-sized');
  w.landAll(); // both reach the chain: sell1 executes, sell2's assertion (200B) now fails
  assert.equal(w.net.signatureStatuses.get(sell1).err, null);
  assert.deepEqual(w.net.signatureStatuses.get(sell2).err, { InstructionError: [balanceAssertOf(S.decodeV0Transaction(b2.txs[0])).index, { Custom: 1 }] });
  assert.equal(onChainUnits(w, mint), 100_000_000_000n, 'old code: 0 (both sells executed: 50% became 100%)');
  clock.now += 1_000;
  await live.tick({ force: true });
  clock.now += 1_000;
  await live.tick({ force: true });
  const p = live.ledger.get(pos.positionId);
  assert.deepEqual([p.status, p.heldUnits, p.exitRequested], ['OPEN', '100000000000', null], 'the half request is done; the other half is still held');
  assert.equal(swaps(w).filter((s) => s.startsWith('SELL')).length, 2, 'no third sell');
});

test('R9 by construction: a half take-profit that LANDED but is judged failed: the next attempt sees less than its base and ends the request (never sells half of the rest)', async (t) => {
  const w = world();
  const { clock, mint, live, pos } = await opened(t, w, multiRpc(w, 2), 'r9-wrong-failed-landed');
  live.ledger.patch(pos.positionId, { exitRequested: { fraction: 'half', reason: 'take_profit', atMs: clock.now } });
  clock.now += 1_000;
  await live.tick({ force: true });
  const sell1 = live.ledger.get(pos.positionId).exitTxSignature;
  w.landAll();
  live.journal.markFailedOnchain(sell1, { injected: 'r9 test' }); // wrong: it landed
  clock.now += 1_000;
  await live.tick({ force: true });
  const p = live.ledger.get(pos.positionId);
  assert.deepEqual([p.status, p.exitRequested, p.heldUnits], ['OPEN', null, '100000000000'], 'old code: SELL:50000000000 (75% sold on a 50% take-profit)');
  assert.deepEqual(swaps(w), ['BUY:200000000000', 'SELL:100000000000']);
  assert.equal(onChainUnits(w, mint), 100_000_000_000n);
  assert.equal(live.statusFields().live.stats.exitRequestsConsumed, 1);
});

test('R9 by construction: a full exit judged failed while in flight: a fresh-sized replacement can never sell what the first one sold', async (t) => {
  const w = world();
  const { clock, mint, live, pos } = await opened(t, w, multiRpc(w, 2), 'r9-wrong-failed-all');
  await live.flatten('stop_loss');
  const sell1 = live.ledger.get(pos.positionId).exitTxSignature;
  live.journal.markFailedOnchain(sell1, { injected: 'r9 test' });
  clock.now += 1_000;
  await live.tick({ force: true });
  assert.deepEqual(swaps(w), ['BUY:200000000000', 'SELL:200000000000', 'SELL:200000000000']);
  w.landAll();
  assert.equal(onChainUnits(w, mint), 0n);
  const failed = [...w.net.signatureStatuses.values()].filter((s) => s.err !== null);
  assert.equal(failed.length, 1, 'the second sell is refused on chain by its assertion');
});

test('R9: a standing half request is never replaced by another half (that would re-size it); a full exit replaces it', async (t) => {
  const w = world();
  const { clock, mint, live, pos } = await opened(t, w, multiRpc(w, 2), 'r9-half-standing');
  const market = { chain: 'solana', venue: 'pump.fun', asset: mint };
  await live.onRecords([{ market, actions: [{ kind: 'exit_fill', strategy: 'M1', closed: false, reason: 'tp1' }] }]);
  const first = live.ledger.get(pos.positionId).exitRequested;
  assert.equal(first.fraction, 'half');
  assert.ok(first.id, 'W69 round 9: every request has an identity');
  clock.now += 1_000;
  await live.onRecords([{ market, actions: [{ kind: 'exit_fill', strategy: 'M1', closed: false, reason: 'tp2' }] }]);
  assert.deepEqual(live.ledger.get(pos.positionId).exitRequested, first, 'old code: replaced (and later re-sized)');
  await live.onRecords([{ market, actions: [{ kind: 'exit_fill', strategy: 'M1', closed: true, reason: 'stop' }] }]);
  assert.equal(live.ledger.get(pos.positionId).exitRequested.fraction, 'all');
});

test('R9: one live position per mint (positions of one mint share one token account, so an exit of one would sell both)', async (t) => {
  const w = world();
  const clock = { now: T0 };
  const mint = w.addMint('r9-one-per-mint');
  const live = await liveRuntime(t, w, { ...multiRpc(w, 2), clock });
  await live.onRecords([entryRecord(mint, clock, { strategy: 'M1', ref: 'a' }), entryRecord(mint, clock, { strategy: 'M3', ref: 'b' })]);
  assert.deepEqual(swaps(w), ['BUY:200000000000']);
  assert.equal(live.statusFields().live.stats.skipped.LIVE_MINT_ALREADY_HELD, 1);
});

// ---------------------------------------------------------------------------------------------------------------
// (2) A-R8-1: liveness with a dead, lagging or never-answering primary
// ---------------------------------------------------------------------------------------------------------------

test('R9 A-R8-1A/1B: HALT restart of an open position with rpc0 down (502) or one slot behind the floor (-32016) comes up reduce-only (no exit 2) and flattens via rpc1 / rpc2', async (t) => {
  for (const mode of ['dead_502', 'lag_1_slot']) {
    const w = world();
    const clock = { now: T0 + 20 };
    const dir = temp(t);
    const mint = w.addMint(`r9-restart-${mode}`);
    let rpc0 = 'healthy';
    let lagSlot = 0;
    const net = multiRpc(w, 3, {
      0: (req) => {
        if (rpc0 === 'dead_502') return down();
        if (rpc0 === 'lag_1_slot') {
          const min = minSlotOf(req);
          if (min !== null && min > lagSlot) return rpcErr(req.id, -32016, 'Minimum context slot has not been reached', { contextSlot: lagSlot });
        }
        return null;
      },
    });
    writeFileSync(join(dir, 'feed.jsonl'), `${JSON.stringify(launchFrame(0, T0, { mint }))}\n`);
    const logs = [];
    const deps = { fetchImpl: net.fetchImpl, signerLockDir: join(dir, 'locks'), haltPaths: [join(dir, 'HALT')], swapProvider: w.provider, nowFn: () => clock.now };
    const run = () => main(['--once', '--state-dir', dir], { env: { ...net.env, MEME_JITO_LIVE_ARMED: '1' }, log: (l) => logs.push(l), deps });
    assert.equal(await run(), 0);
    w.landAll();
    clock.now += 1_000;
    assert.equal(await run(), 0);
    writeFileSync(join(dir, 'HALT'), 'halt\n');
    rpc0 = mode;
    lagSlot = Number(w.net.state.slot - 1n);
    logs.length = 0;
    assert.equal(await run(), 0, `${mode}: old code exited 2 (GAS_TELEMETRY_UNREAD / BLOCKHASH_NOT_FRESH)`);
    assert.match(logs[0], /ARMED REDUCE-ONLY START/, mode);
    const live = await liveRuntime(t, w, { ...net, clock, dir });
    assert.ok(live.reduceOnlyStart, mode);
    await live.flatten('runner_stopped');
    assert.deepEqual(swaps(w), ['BUY:200000000000', 'SELL:200000000000'], `${mode}: the reduce-only process sells the position at once`);
    live.release();
  }
});

test('R9 A-R8-1B: a -32016 answer\'s contextSlot feeds the reference; GAS_TELEMETRY_UNREAD never refuses the reduce-only start of an open position', async (t) => {
  const anchors = Live.createPrimaryAnchors({ nowFn: () => T0 });
  const gated = Live.createSlotGatedReader({ rpcUrls: ['https://a.example.test/'], fetchImpl: async (_u, init) => rpcErr(JSON.parse(init.body).id, -32016, 'Minimum context slot has not been reached', { contextSlot: 777 }), anchors });
  await assert.rejects(gated.ask(0, 'getBalance', ['P', { minContextSlot: 900 }]), (err) => err.code === 'RPC_32016' && err.contextSlot === 777n);
  assert.equal(anchors.snapshot().slot.value, '777');

  const w = world();
  let balanceDown = false;
  const net = multiRpc(w, 2, { 0: (req) => (balanceDown && req.method === 'getBalance' ? down() : null), 1: (req) => (balanceDown && req.method === 'getBalance' ? down() : null) });
  const { clock, dir, live } = await opened(t, w, net, 'r9-gas-unread');
  live.release();
  balanceDown = true;
  writeFileSync(join(dir, 'HALT'), 'halt\n');
  const live2 = await liveRuntime(t, w, { ...net, clock, dir }); // old code: ARMED_PREFLIGHT_REFUSED (GAS_TELEMETRY_UNREAD)
  assert.match(live2.reduceOnly(), /GAS_TELEMETRY_UNREAD/);
  await assert.rejects(liveRuntime(t, w, { ...net, clock, dir: temp(t) }), (err) => err.code === 'ARMED_PREFLIGHT_REFUSED' && err.problems.some((p) => p.startsWith('GAS_TELEMETRY_UNREAD')), 'a flat ledger is still refused');
});

test('R9 A-R8-1C: a buy landed before a restart with rpc0 dead from the start and rpc1 + rpc2 agreeing: the position opens and sells on the FIRST flatten, no wait', async (t) => {
  const w = world();
  const clock = { now: T0 };
  const dir = temp(t);
  const mint = w.addMint('r9-dead-from-start');
  let dead = false;
  const net = multiRpc(w, 3, { 0: () => (dead ? down() : null) });
  const live1 = await liveRuntime(t, w, { ...net, clock, dir });
  await live1.onRecords([entryRecord(mint, clock)]);
  w.landAll();
  live1.release();
  writeFileSync(join(dir, 'HALT'), 'halt\n');
  dead = true;
  const live2 = await liveRuntime(t, w, { ...net, clock, dir });
  assert.ok(live2.reduceOnlyStart);
  await live2.flatten('runner_stopped'); // same clock: nothing waits on PRIMARY_STALL_MS
  assert.deepEqual(swaps(w), ['BUY:200000000000', 'SELL:200000000000'], 'old code: no sell after an hour');
  assert.equal(live2.ledger.list()[0].status, 'PENDING_EXIT');
  assert.equal(live2.statusFields().live.rpcTrust.slot.source, 'pair', 'two agreeing secondaries seeded the reference');
  w.landAll();
  clock.now += 1_000;
  await live2.tick({ force: true });
  assert.equal(live2.ledger.list()[0].status, 'CLOSED', 'bookkeeping corroborated by the agreeing pair');
  assert.equal(onChainUnits(w, mint), 0n);
});

test('R9 A-R8-1D: 4 endpoints, rpc0 down, rpc1 lies "no tokens", rpc2 + rpc3 agree on 200B: flatten sells at once; the lie never closes the position', async (t) => {
  const w = world();
  let attack = false;
  const net = multiRpc(w, 4, {
    0: () => (attack ? down() : null),
    1: (req) => (attack && req.method === 'getMultipleAccounts' ? json(req.id, { context: { slot: Number(w.net.state.slot) }, value: req.params[0].map(() => null) }) : null),
  });
  const { clock, mint, live } = await opened(t, w, net, 'r9-four-rpc');
  attack = true;
  clock.now += 1_000;
  await live.flatten('runner_stopped');
  assert.deepEqual(swaps(w), ['BUY:200000000000', 'SELL:200000000000'], 'old code: no sell after 50 s');
  w.landAll();
  clock.now += 1_000;
  await live.tick({ force: true });
  assert.equal(live.ledger.list()[0].status, 'CLOSED');
  assert.equal(onChainUnits(w, mint), 0n);
});

// ---------------------------------------------------------------------------------------------------------------
// A-R8-2: outcome-aware corroboration (no wrong FAILED from one endpoint, never timed out against an advancing primary)
// ---------------------------------------------------------------------------------------------------------------

/** A half take-profit in flight over [honest rpc0, rpc1 (+ rpc2)]; `claim` is what the rogue endpoint says about it. */
async function halfInFlight(t, k, rogue) {
  const w = world();
  const ctl = { target: null, on: false };
  const net = multiRpc(w, k, { 1: (req) => (ctl.on && req.method === 'getSignatureStatuses' ? rogue(req, w, ctl) : null) });
  const { clock, mint, live, pos } = await opened(t, w, net, `r9-half-${k}-${Math.random()}`);
  live.ledger.patch(pos.positionId, { exitRequested: { fraction: 'half', reason: 'take_profit', atMs: clock.now } });
  clock.now += 1_000;
  await live.tick({ force: true });
  ctl.target = live.ledger.get(pos.positionId).exitTxSignature;
  return { w, ctl, clock, mint, live, pos };
}
const ERR = { InstructionError: [2, { Custom: 6001 }] };
const claimAt = (req, ctl, slot, err) => json(req.id, { context: { slot }, value: req.params[0].map((s) => (s === ctl.target ? { slot, confirmations: null, err, confirmationStatus: 'confirmed' } : null)) });

test('R9 A-R8-2A: rpc0 sees the half take-profit "processed" (ok) and rpc1 claims it confirmed with an error at that slot: never FAILED, never a second sell', async (t) => {
  const { w, ctl, clock, mint, live, pos } = await halfInFlight(t, 2, (req, w2, c) => claimAt(req, c, Number(w2.net.state.slot), ERR));
  w.net.state.slot += 2n;
  w.net.land(ctl.target, { confirmationStatus: 'processed' });
  w.net.signatureStatuses.get(ctl.target).slot = Number(w.net.state.slot);
  ctl.on = true;
  clock.now += 1_000;
  await live.tick({ force: true });
  assert.notEqual(live.journal.get(ctl.target).state, 'FAILED_ONCHAIN', 'old code: FAILED on rpc1\'s word');
  assert.deepEqual(swaps(w), ['BUY:200000000000', 'SELL:100000000000']);
  assert.equal(live.ledger.get(pos.positionId).status, 'PENDING_EXIT');
  ctl.on = false;
  w.net.signatureStatuses.delete(ctl.target);
  w.landAll();
  clock.now += 1_000;
  await live.tick({ force: true });
  assert.deepEqual([live.ledger.get(pos.positionId).status, onChainUnits(w, mint)], ['OPEN', 100_000_000_000n]);
});

test('R9 A-R8-2B: a rogue claim kept 5 slots ahead of an ADVANCING rpc0 for 21 s never times out the primary: 50% sold, once', async (t) => {
  const { w, ctl, clock, mint, live, pos } = await halfInFlight(t, 2, (req, w2, c) => claimAt(req, c, Number(w2.net.state.slot + 5n), ERR));
  ctl.on = true;
  for (let i = 0; i < 21; i++) {
    clock.now += 1_000;
    w.net.state.slot += 2n;
    w.net.state.blockHeight += 2n;
    w.net.state.finalizedBlockHeight = w.net.state.blockHeight - 32n;
    await live.tick({ force: true });
  }
  assert.equal(live.rpc.anchors.primaryStalled(), false);
  assert.notEqual(live.journal.get(ctl.target).state, 'FAILED_ONCHAIN', 'old code: FAILED after 20 s');
  // W69 round 10: an unconfirmed attempt is replaced every MEME_JITO_EXIT_REPLACE_MS; every replacement of the half
  // request reuses its first attempt's 200B / 100B, so at most one can execute (asserted on chain below)
  const sells = swaps(w).slice(1);
  assert.ok(sells.length >= 2 && sells.every((s) => s === 'SELL:100000000000'), sells.join());
  ctl.on = false;
  w.landAll();
  clock.now += 1_000;
  await live.tick({ force: true });
  assert.deepEqual([live.ledger.get(pos.positionId).status, onChainUnits(w, mint)], ['OPEN', 100_000_000_000n]);
});

test('R9 A-R8-2C: rpc0 one slot behind, rpc1 claims an error, honest rpc2 the landing: conflicting claims decide nothing; rpc0 then confirms the landing', async (t) => {
  const w = world();
  const ctl = { target: null, lag: false };
  const net = multiRpc(w, 3, {
    0: (req) => (ctl.lag && req.method === 'getSignatureStatuses' ? json(req.id, { context: { slot: Number(w.net.state.slot - 1n) }, value: req.params[0].map(() => null) }) : null),
    1: (req) => (ctl.lag && req.method === 'getSignatureStatuses' ? claimAt(req, ctl, Number(w.net.signatureStatuses.get(ctl.target).slot), ERR) : null),
  });
  const { clock, mint, live, pos } = await opened(t, w, net, 'r9-conflict');
  live.ledger.patch(pos.positionId, { exitRequested: { fraction: 'half', reason: 'take_profit', atMs: clock.now } });
  clock.now += 1_000;
  await live.tick({ force: true });
  ctl.target = live.ledger.get(pos.positionId).exitTxSignature;
  w.landAll();
  ctl.lag = true;
  clock.now += 1_000;
  await live.tick({ force: true });
  assert.equal(live.journal.get(ctl.target).state, 'SENT', 'old code: FAILED_ONCHAIN (the honest claim "corroborated" the rogue one)');
  assert.deepEqual(swaps(w), ['BUY:200000000000', 'SELL:100000000000']);
  ctl.lag = false;
  clock.now += 1_000;
  await live.tick({ force: true });
  assert.equal(live.journal.get(ctl.target).state, 'LANDED');
  assert.deepEqual([live.ledger.get(pos.positionId).status, onChainUnits(w, mint)], ['OPEN', 100_000_000_000n]);
});

// ---------------------------------------------------------------------------------------------------------------
// A-R8-3: physical bound, separate height anchors, no waits before a stop-loss is signed
// ---------------------------------------------------------------------------------------------------------------

test('R9 A-R8-3A: rpc0 down for 7 minutes while the chain runs at 385 ms / slot: the honest secondaries stay plausible and flatten sells', async (t) => {
  const w = world();
  let outage = false;
  const net = multiRpc(w, 3, { 0: () => (outage ? new Response('unavailable', { status: 503 }) : null) });
  const { clock, live } = await opened(t, w, net, 'r9-385ms');
  outage = true;
  clock.now += 420_000;
  w.net.state.slot += 1_091n;
  w.net.state.blockHeight += 1_050n;
  w.net.state.finalizedBlockHeight = w.net.state.blockHeight - 32n;
  w.net.state.lastValidBlockHeight = w.net.state.blockHeight + 150n;
  w.net.state.blockhash = F.pubkeyFor('r9-385ms-bh');
  await live.flatten('runner_stopped');
  assert.deepEqual(swaps(w), ['BUY:200000000000', 'SELL:200000000000'], 'old code: BLOCKHASH_STALE (honest secondaries IMPLAUSIBLE)');
  assert.ok(BigInt(live.statusFields().live.rpcTrust.slot.ceiling) >= w.net.state.slot);
  assert.equal(Live.CHAIN_MS_PER_SLOT, 350);
});

test('R9 A-R8-3B: two endpoints, rpc0 starts 502 six seconds after the last refresh: the stop-loss is signed and sent by the same flatten call (old code: 20 s)', async (t) => {
  const w = world();
  let dead = false;
  const net = multiRpc(w, 2, { 0: () => (dead ? down() : null) });
  const { clock, live } = await opened(t, w, net, 'r9-no-wait');
  await live.cache.refreshBlockhash();
  clock.now += 6_000;
  dead = true;
  w.net.state.slot += 2n;
  w.net.state.blockHeight += 2n;
  w.net.state.lastValidBlockHeight = w.net.state.blockHeight + 150n;
  w.net.state.blockhash = F.pubkeyFor('r9-no-wait-bh');
  await live.flatten('stop_loss');
  assert.deepEqual(swaps(w), ['BUY:200000000000', 'SELL:200000000000']);
  assert.equal(decoded(w.net.calls.sentBundles.at(-1)).recentBlockhash, w.net.state.blockhash, 'signed on rpc1\'s current blockhash');
});

test('R9: confirmed and finalized heights are anchored apart; a finalized answer never moves the signing margin', async () => {
  const net = { a: 1_000, b: 1_010 };
  const urls = ['https://a.example.test/', 'https://b.example.test/'];
  const fetchImpl = async (url, init) => {
    const req = JSON.parse(init.body);
    const host = new URL(String(url)).hostname.split('.')[0];
    return json(req.id, req.params[0].commitment === 'finalized' ? net[host] - 32 : net[host]);
  };
  const anchors = Live.createPrimaryAnchors({ nowFn: () => T0 });
  const rpc = Live.createExitSafeRpc({ baseRpc: {}, gated: Live.createSlotGatedReader({ rpcUrls: urls, fetchImpl, anchors }) });
  assert.equal(await rpc.getBlockHeight('finalized'), 968n);
  assert.equal(rpc.heightSeen(), null);
  assert.equal(await rpc.getBlockHeight('confirmed'), 1_000n);
  assert.equal(rpc.heightSeen(), 1_010n);
  const snap = anchors.snapshot();
  assert.deepEqual([snap['height:confirmed'].value, snap['height:finalized'].value], ['1000', '968']);
});

test('R9 hedged fan-out: a healthy primary answers alone; a primary known down costs no wait; one that hangs costs PRIMARY_GRACE_MS once', async () => {
  const urls = ['https://a.example.test/', 'https://b.example.test/', 'https://c.example.test/'];
  const mode = { a: 'ok' };
  const asked = [];
  const fetchImpl = async (url, init) => {
    const req = JSON.parse(init.body);
    const host = new URL(String(url)).hostname.split('.')[0];
    asked.push(host);
    if (host === 'a' && mode.a === 'down') return down();
    if (host === 'a' && mode.a === 'hang') await new Promise((resolve) => setTimeout(resolve, 600));
    return json(req.id, { context: { slot: 100 }, value: host === 'a' ? 1 : 2 });
  };
  const gated = Live.createSlotGatedReader({ rpcUrls: urls, fetchImpl, timeoutMs: 400 });
  assert.equal((await gated.call('getBalance', ['P'])).endpoint, 0);
  assert.deepEqual(asked, ['a'], 'one request while the primary is healthy');
  mode.a = 'down';
  asked.length = 0;
  let t0 = performance.now();
  const viaOthers = await gated.call('getBalance', ['P'], { key: (r) => String(r.value) });
  assert.ok(viaOthers.endpoint > 0);
  asked.length = 0;
  t0 = performance.now();
  await gated.call('getBalance', ['P'], { key: (r) => String(r.value) }); // now known down: everyone at once
  assert.ok(performance.now() - t0 < Live.PRIMARY_GRACE_MS, 'no hedge wait once the primary is known down');
  assert.deepEqual(asked.sort(), ['a', 'b', 'c']);
  mode.a = 'hang';
  const g2 = Live.createSlotGatedReader({ rpcUrls: urls, fetchImpl, timeoutMs: 2_000 });
  t0 = performance.now();
  const hung = await g2.call('getBalance', ['P']);
  const ms = performance.now() - t0;
  assert.ok(hung.endpoint > 0 && ms >= Live.PRIMARY_GRACE_MS - 5 && ms < 550, `a hung primary costs the hedge once (${Math.round(ms)} ms)`);
});

test('R9 mainnet-verified: an endpoint whose genesis could not be read is never asked until it verifies', async (t) => {
  const w = world();
  let genesisDown = true;
  // W69 (#818): endpoints 0 and 2 are two verified providers, so the entry head quorum holds while endpoint 1 is unverified
  const net = multiRpc(w, 3, { 1: (req) => (genesisDown && req.method === 'getGenesisHash' ? down() : null) });
  const clock = { now: T0 };
  const live = await liveRuntime(t, w, { ...net, clock });
  assert.equal(live.statusFields().live.rpcTrust.endpoints[1].verified, null);
  const before = net.calls[1].length;
  await live.rpc.getBalance(PAYER);
  assert.equal(net.calls[1].length, before, 'not asked while unverified');
  genesisDown = false;
  clock.now += 6_000;
  await live.tick({ force: true });
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(live.statusFields().live.rpcTrust.endpoints[1].verified, true);
});
