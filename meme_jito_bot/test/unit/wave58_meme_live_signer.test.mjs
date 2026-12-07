// Wave 58 PR-B9 — meme_jito_bot armed live execution (M2 and every other signal intact). All network traffic goes to
// the fake mainnet in sol_jito_bot/test/helpers (unknown URLs throw), so nothing here can reach a real endpoint.

import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import { existsSync, mkdtempSync, readFileSync, rmSync, unlinkSync, writeFileSync, appendFileSync, readdirSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';

import { main, runOnce } from '../../meme_jito_runner.mjs';
import { LIVE_MAX_HOLD_MS, createMemeLiveRuntime } from '../../meme_live_executor.mjs';
import { landAndAdvance, stampDecisions, withConfirmedTx } from './w67_live_risk_helpers.mjs';
import * as S from '../../../sol_jito_bot/sol_live_tx_signer.mjs';
import * as B from '../../../sol_jito_bot/jito_bundle_broadcaster.mjs';
import { createAtaIdempotentIx } from '../../../sol_jito_bot/sol_live_executor.mjs';
import {
  FAKE_BLOCK_ENGINE_URL,
  FAKE_JUPITER_BASE,
  FAKE_FALLBACK_RPC_URL,
  FAKE_RPC_URL,
  createFakeSolanaNetwork,
  pubkeyFor,
  seedFor,
} from '../../../sol_jito_bot/test/helpers/fake_solana_network.mjs';

const EPOCH = 1_800_000_000_000;
const SIGNER = S.solanaSignerFromSeed(seedFor('meme-operator'));
const PAYER = SIGNER.publicKey;
const MINT = pubkeyFor('meme-mint');
const TOKEN_ATA = S.getAssociatedTokenAddress({ owner: PAYER, mint: MINT });
const WSOL_ATA = S.getAssociatedTokenAddress({ owner: PAYER, mint: S.WSOL_MINT });
const STAKE = 200_000_000n;
const json = (value) => JSON.stringify(value, (_, item) => (typeof item === 'bigint' ? String(item) : item));

function temp(t) {
  const dir = mkdtempSync(join(process.env.TEMP || tmpdir(), 'w58-meme-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  return dir;
}

const stamp = (slot = 100, ms = 0, index = 0) => ({ slot, ms: EPOCH + ms, index });
const event = (kind, ref, data = {}, at = stamp()) => ({ kind, ref, at, ...data });

/** A decoded relay frame on which the M2 factory-speed snipe fires (pump.fun, launch slot, speed-qualified factory). */
function m2Frame({ asset = MINT } = {}) {
  const decision = stamp(100, 10);
  return {
    launch: event('launch', 'launch-m2', {
      chain: 'solana', venue: 'pump.fun', asset, deployer: 'dev', supply: '100', earlierSuccess: true, socialsPresent: true, metadataBps: '9000',
    }),
    decision,
    events: [
      event('authority', 'auth', { mintLive: false, freezeLive: false, lpLocked: true }),
      event('funding', 'vault-dev', { sender: 'vault', recipient: 'dev' }, stamp(90, -1000)),
      event('buy', 'bundle', { buyer: 'bundler', quantity: '11', bundle: 'launch' }),
    ],
    complete: true,
    factorySeeds: ['vault'],
    factoryLatency: event('factory_latency', 'latency', { exitsMs: [2900, 3000], dumpsMs: [3000] }, stamp(90, -5)),
    h1H2: {
      h1: {
        observedMs: decision.ms, volumeUsd: '1000', uniqueTraders: 10, baselineVolumePerTraderUsd: '100', perpListed: false,
        circularFlowRatio: '0', sharedFunderRatio: '0', volumeMultiple: '1', holderGrowthRatio: '0.10', roundRepeatRatio: '0',
      },
      h2: {
        observedMs: decision.ms, previousMs: decision.ms - 60_000, totalSupply: '100', perpListed: false,
        prevClusterBalance: '0', clusterBalance: '0', largestWalletBalance: '0',
      },
    },
  };
}

/** Local AMM encoder (pump.fun bonding curve) implementing the swap-provider contract the live executor uses. */
function localPumpEncoder() {
  const encoder = {
    quotes: [],
    async quote({ inputMint, outputMint, amount, slippageBps }) {
      const buy = inputMint === S.WSOL_MINT;
      const out = buy ? BigInt(amount) * 1_000n : BigInt(amount) / 1_000n;
      encoder.quotes.push({ buy, amount: BigInt(amount), out });
      return { quoteResponse: null, inAmount: BigInt(amount), outAmount: out, minOutAmount: (out * (10_000n - BigInt(slippageBps))) / 10_000n, slippageBps: BigInt(slippageBps) };
    },
    async swapInstructions({ quote, userPublicKey }) {
      const buy = encoder.quotes.at(-1).buy;
      const data = Buffer.concat([S.anchorDiscriminator(buy ? 'buy' : 'sell'), Buffer.alloc(16)]);
      data.writeBigUInt64LE(buy ? quote.outAmount : quote.inAmount, 8);
      data.writeBigUInt64LE(buy ? quote.inAmount : quote.minOutAmount, 16);
      return {
        setupInstructions: [createAtaIdempotentIx({ payer: userPublicKey, mint: MINT })],
        swapInstruction: S.normalizeInstruction({
          programId: S.PUMP_FUN_PROGRAM_ID,
          accounts: [
            { pubkey: pubkeyFor('pump-global'), isSigner: false, isWritable: false },
            { pubkey: pubkeyFor('pump-fee-recipient'), isSigner: false, isWritable: true },
            { pubkey: MINT, isSigner: false, isWritable: false },
            { pubkey: pubkeyFor('pump-bonding-curve'), isSigner: false, isWritable: true },
            { pubkey: pubkeyFor('pump-curve-ata'), isSigner: false, isWritable: true },
            { pubkey: TOKEN_ATA, isSigner: false, isWritable: true },
            { pubkey: userPublicKey, isSigner: true, isWritable: true },
            { pubkey: S.SYSTEM_PROGRAM_ID, isSigner: false, isWritable: false },
            { pubkey: S.SPL_TOKEN_PROGRAM_ID, isSigner: false, isWritable: false },
            { pubkey: pubkeyFor('pump-event-authority'), isSigner: false, isWritable: false },
            { pubkey: S.PUMP_FUN_PROGRAM_ID, isSigner: false, isWritable: false },
          ],
          data,
        }),
        cleanupInstructions: [],
        addressLookupTableAddresses: [],
      };
    },
  };
  return encoder;
}

/** Fake mainnet whose simulation applies the swap the transaction encodes (buy or sell) to payer + token account. */
function memeNetwork(options = {}) {
  const scenario = { tokenHeld: 0n };
  const net = createFakeSolanaNetwork({
    tipFloorSol: '0.00001',
    simulate: ({ tx, pre }) => {
      const m = tx.message;
      const keys = m.staticAccountKeys;
      const tip = m.compiledInstructions.at(-1).data.readBigUInt64LE(4);
      const swap = m.compiledInstructions.find((ix) => [S.PUMP_FUN_PROGRAM_ID, S.JUPITER_V6_PROGRAM_ID].includes(keys[ix.programIdIndex]));
      const isPump = keys[swap.programIdIndex] === S.PUMP_FUN_PROGRAM_ID;
      const buy = isPump ? swap.data.subarray(0, 8).equals(S.anchorDiscriminator('buy')) : scenario.side !== 'sell';
      const amountA = isPump ? swap.data.readBigUInt64LE(8) : scenario.out;
      const amountB = isPump ? swap.data.readBigUInt64LE(16) : scenario.in;
      const post = new Map(pre);
      const payer = pre.get(PAYER);
      const fee = 25_000n;
      if (buy) {
        post.set(PAYER, { ...payer, lamports: payer.lamports - amountB - tip - fee - 2_039_280n });
        post.set(TOKEN_ATA, { lamports: 2_039_280n, owner: S.SPL_TOKEN_PROGRAM_ID, data: tokenData(scenario.tokenHeld + amountA) });
      } else {
        const sold = isPump ? amountA : scenario.in;
        const proceeds = isPump ? amountB + 1_000n : scenario.out;
        post.set(PAYER, { ...payer, lamports: payer.lamports + proceeds - tip - fee });
        post.set(TOKEN_ATA, { lamports: 2_039_280n, owner: S.SPL_TOKEN_PROGRAM_ID, data: tokenData(scenario.tokenHeld - sold) });
      }
      return { post, unitsConsumed: 180_000 };
    },
    ...options,
  });
  net.setAccount(PAYER, { lamports: 5_000_000_000n });
  net.setAccount(MINT, { lamports: 1_461_600n, owner: S.SPL_TOKEN_PROGRAM_ID, data: initializedMint() });
  net.scenario = scenario;
  return net;
}

/** An initialized 82-byte SPL Token mint (is_initialized = 1, no freeze authority): the buy policy refuses uninitialized mints. */
function initializedMint() {
  const buf = Buffer.alloc(82);
  buf[45] = 1;
  return buf;
}

function tokenData(amount) {
  const buf = Buffer.alloc(165);
  S.decodePubkey(MINT).copy(buf, 0);
  S.decodePubkey(PAYER).copy(buf, 32);
  buf.writeBigUInt64LE(amount, 64);
  buf[108] = 1;
  return buf;
}

function armedEnv(extra = {}) {
  return {
    MEME_JITO_LIVE_ARMED: '1',
    MEME_JITO_PRIVATE_KEY: JSON.stringify([...seedFor('meme-operator'), ...SIGNER.publicKeyBytes]),
    MEME_JITO_RPC_URLS: `${FAKE_RPC_URL},${FAKE_FALLBACK_RPC_URL}`, // two providers serving the same chain (W69 head quorum)
    MEME_JITO_BLOCK_ENGINE_URLS: FAKE_BLOCK_ENGINE_URL,
    ...extra,
  };
}

async function runtimeFor(t, net, { stateDir, env = armedEnv(), haltPaths = [], swapProvider = localPumpEncoder(), clock = null, lockDir = null } = {}) {
  const rt = await createMemeLiveRuntime({
    env,
    stateDir,
    limits: { maxConcurrent: 3, maxTipLamports: 20_000_000n },
    fetchImpl: withConfirmedTx(net.fetch, PAYER), // zero-delta confirmed txs: these tests do not exercise the risk ledger
    signerLockDir: lockDir ?? temp(t),
    haltPaths,
    swapProvider,
    ...(clock ? { nowFn: () => clock.now } : {}),
  });
  t.after(() => rt.release());
  return stampDecisions(rt, clock ? () => clock.now : undefined);
}

// =============================================================================
// M2 preserved end to end
// =============================================================================

test('M2 preserved: decoded frame -> M2 entry_intent -> simulate(sigVerify) -> atomic v0 pump.fun swap + in-tx Jito tip -> one sendBundle', async (t) => {
  const dir = temp(t);
  writeFileSync(join(dir, 'feed.jsonl'), json(m2Frame()) + '\n');
  const net = memeNetwork({ tipAccounts: [S.JITO_TIP_ACCOUNTS[0]] });
  const live = await runtimeFor(t, net, { stateDir: dir, clock: { now: EPOCH + 10 } }); // decided at the frame's own time
  const scannerEnv = B.deriveScannerEnv(armedEnv());
  const result = await runOnce({ stateDir: dir, env: scannerEnv, live });

  // The shadow decision is unchanged: the M2 factory-speed snipe fired and was journaled on the tape.
  const tape = readFileSync(join(dir, 'tape.jsonl'), 'utf8').trim().split('\n').map(JSON.parse);
  const intents = tape.flatMap((r) => r.actions).filter((a) => a.kind === 'entry_intent');
  assert.deepEqual(intents.map((a) => a.strategy), ['M2']);
  assert.equal(tape[0].factory.speedQualified, true);

  // ... and it went live: exactly one bundle, simulated with sigVerify before it left.
  assert.equal(net.calls.sentBundles.length, 1);
  const sim = net.calls.rpc.find((c) => c.method === 'simulateTransaction');
  assert.equal(sim.params[1].sigVerify, true);
  assert.equal(sim.params[1].replaceRecentBlockhash, false);
  const [b64] = net.calls.sentBundles[0].txs;
  assert.equal(crypto.createHash('sha256').update(Buffer.from(b64, 'base64')).digest('hex'), '48971d27c0fe453df41bcbedff11f8d5da56d268a20897d09f867e22f2d1b9ba');
  const verified = S.verifySignedV0Transaction(b64);
  assert.equal(verified.ok, true);
  assert.equal(verified.payer, PAYER);
  const m = verified.message;
  const programs = m.compiledInstructions.map((ix) => m.staticAccountKeys[ix.programIdIndex]);
  assert.deepEqual(programs, [S.COMPUTE_BUDGET_PROGRAM_ID, S.COMPUTE_BUDGET_PROGRAM_ID, S.ASSOCIATED_TOKEN_PROGRAM_ID, S.PUMP_FUN_PROGRAM_ID, S.SYSTEM_PROGRAM_ID]);
  const tipIx = m.compiledInstructions.at(-1);
  assert.ok(S.JITO_TIP_ACCOUNTS.includes(m.staticAccountKeys[tipIx.accountKeyIndexes[1]]));
  assert.equal(tipIx.data.readBigUInt64LE(4), 11_500n, 'competitive tip: landed P50 (10,000) x 1.15, under the 0.02 SOL cap');
  const swap = m.compiledInstructions[3];
  assert.equal(swap.data.readBigUInt64LE(16), STAKE, 'the M2 stake is the max SOL cost of the buy');

  // Durable journal + position ledger + status.
  const journal = readdirSync(join(dir, 'live_journal')).filter((f) => f.endsWith('.json'));
  assert.equal(journal.length, 1);
  const entry = JSON.parse(readFileSync(join(dir, 'live_journal', journal[0]), 'utf8'));
  assert.equal(entry.state, 'SENT');
  assert.equal(entry.meta.strategy, 'M2');
  assert.equal(entry.txSignature, verified.txSignature);
  const positions = JSON.parse(readFileSync(join(dir, 'live_positions.json'), 'utf8')).positions;
  assert.deepEqual(Object.values(positions).map((p) => [p.strategy, p.status]), [['M2', 'PENDING_ENTRY']]);
  assert.equal(result.mode, 'live_armed');
  assert.equal(result.liveArmed, true);
  assert.equal(result.liveOrderCapable, true);
  assert.equal(result.broadcastsAttempted, 1);
  const status = JSON.parse(readFileSync(join(dir, 'keeper_status.json'), 'utf8'));
  assert.equal(status.gas_balance_base_units, '5000000000');
  assert.ok(Number.isSafeInteger(status.gasObservedAtMs));
  assert.ok(!JSON.stringify(status).includes(armedEnv().MEME_JITO_PRIVATE_KEY.slice(1, 40)));
});

test('M2 live position lifecycle: lands -> OPEN -> max-hold exit is reduce-only and still runs under HALT -> CLOSED', async (t) => {
  const dir = temp(t);
  const haltDir = temp(t);
  const clock = { now: Date.now() };
  const net = memeNetwork();
  const live = await runtimeFor(t, net, { stateDir: dir, haltPaths: [join(haltDir, 'GLOBAL_HALT'), join(haltDir, 'HALT')], clock });
  await live.onRecords([{ market: { chain: 'solana', venue: 'pump.fun', asset: MINT }, actions: [{ kind: 'entry_intent', strategy: 'M2', budgetLamports: STAKE, triggerRef: 'launch-m2' }] }]);
  assert.equal(net.calls.sentBundles.length, 1);
  const entrySig = net.calls.sentBundles[0].sigs[0];
  landAndAdvance(net, entrySig);
  net.setTokenAccount(TOKEN_ATA, { mint: MINT, owner: PAYER, amount: 200_000_000_000n });
  net.scenario.tokenHeld = 200_000_000_000n;
  await live.tick({ force: true });
  let pos = live.ledger.list()[0];
  assert.equal(pos.status, 'OPEN');
  assert.equal(pos.heldUnits, '200000000000');
  // GLOBAL_HALT now present: new entries are refused, but the exit (a risk reduction) is never blocked.
  writeFileSync(join(haltDir, 'GLOBAL_HALT'), '');
  net.setAccount(pubkeyFor('other-mint'), { lamports: 1n, owner: S.SPL_TOKEN_PROGRAM_ID, data: initializedMint() });
  await live.onRecords([{ market: { chain: 'solana', venue: 'pump.fun', asset: pubkeyFor('other-mint') }, actions: [{ kind: 'entry_intent', strategy: 'M1', budgetLamports: STAKE, triggerRef: 'other' }] }]);
  assert.equal(net.calls.sentBundles.length, 1, 'no entry while halted');
  assert.match(JSON.stringify(live.statusFields().live.lastRefusals), /HALTED/);
  clock.now += LIVE_MAX_HOLD_MS.M2 + 1;
  await live.tick({ force: true });
  assert.equal(net.calls.sentBundles.length, 2, 'the M2 max-hold exit went out under GLOBAL_HALT');
  pos = live.ledger.list().find((p) => p.mint === MINT);
  assert.equal(pos.status, 'PENDING_EXIT');
  const exitTx = S.verifySignedV0Transaction(net.calls.sentBundles[1].txs[0]);
  const ex = exitTx.message.compiledInstructions.find((ix) => exitTx.message.staticAccountKeys[ix.programIdIndex] === S.PUMP_FUN_PROGRAM_ID);
  assert.ok(ex.data.subarray(0, 8).equals(S.anchorDiscriminator('sell')));
  assert.equal(ex.data.readBigUInt64LE(8), 200_000_000_000n, 'sells the full live balance');
  landAndAdvance(net, exitTx.txSignature);
  net.setTokenAccount(TOKEN_ATA, { mint: MINT, owner: PAYER, amount: 0n });
  await live.tick({ force: true });
  assert.equal(live.ledger.list().find((p) => p.mint === MINT).status, 'CLOSED');
});

test('restart / crash recovery: lookup first, no duplicate entry; a journaled buy missing from the ledger is recovered, not resent', async (t) => {
  const dir = temp(t);
  const lockDir = temp(t);
  const net = memeNetwork();
  const record = { market: { chain: 'solana', venue: 'pump.fun', asset: MINT }, actions: [{ kind: 'entry_intent', strategy: 'M2', budgetLamports: STAKE, triggerRef: 'launch-m2' }] };
  const first = await runtimeFor(t, net, { stateDir: dir, lockDir });
  await first.onRecords([record]);
  assert.equal(net.calls.sentBundles.length, 1);
  first.release();
  // Crash between the journal write and the ledger write: the ledger is gone, the journal is not.
  unlinkSync(join(dir, 'live_positions.json'));
  const second = await runtimeFor(t, net, { stateDir: dir, lockDir });
  assert.equal(second.statusFields().live.stats.recoveredAtStart, 1);
  assert.equal(second.ledger.list()[0].status, 'PENDING_ENTRY');
  await second.onRecords([record]);
  assert.equal(net.calls.sentBundles.length, 1, 'the re-decided frame is never sent twice');
  assert.equal(second.statusFields().live.stats.skipped.ENTRY_ALREADY_RECORDED, 1);
});

test('Jupiter v6 /swap-instructions path: wrap-SOL setup, byte-exact route guard, cleanup back to the payer; Drift route refused before signing', async (t) => {
  const pool = pubkeyFor('pumpswap-pool');
  let drift = false;
  const routeData = (inAmount, outAmount, slippageBps) => {
    // One RoutePlanStep in a Swap variant the guard can size (Raydium, tag 7 | percent | in | out): the guard parses
    // the args from the front and refuses unknown variants or trailing bytes.
    const buf = Buffer.alloc(8 + 4 + 4 + 19);
    crypto.createHash('sha256').update('global:route').digest().copy(buf, 0, 0, 8);
    buf.writeUInt32LE(1, 8);
    buf.set([7, 100, 0, 1], 12);
    buf.writeBigUInt64LE(inAmount, 16);
    buf.writeBigUInt64LE(outAmount, 24);
    buf.writeUInt16LE(Number(slippageBps), 32);
    buf[34] = 0;
    return buf.toString('base64');
  };
  const ix = (programId, accounts, data) => ({ programId, accounts, data: Buffer.from(data).toString('base64') });
  const jupiter = {
    quote(q) {
      const out = String(BigInt(q.amount) * 900n);
      return {
        inputMint: q.inputMint, outputMint: q.outputMint, inAmount: q.amount, outAmount: out,
        otherAmountThreshold: String((BigInt(out) * (10_000n - BigInt(q.slippageBps))) / 10_000n), swapMode: 'ExactIn', slippageBps: Number(q.slippageBps),
        platformFee: null, routePlan: [{ percent: 100, swapInfo: { ammKey: drift ? 'dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH' : pool, label: 'Pump.fun Amm', inputMint: q.inputMint, outputMint: q.outputMint } }],
      };
    },
    swapInstructions(body) {
      const q = body.quoteResponse;
      return {
        computeBudgetInstructions: [],
        setupInstructions: [
          createAtaIdempotentIx({ payer: body.userPublicKey, mint: S.WSOL_MINT }),
          ix(S.SYSTEM_PROGRAM_ID, [{ pubkey: body.userPublicKey, isSigner: true, isWritable: true }, { pubkey: WSOL_ATA, isSigner: false, isWritable: true }], Buffer.concat([Buffer.from([2, 0, 0, 0]), Buffer.from(new BigUint64Array([BigInt(q.inAmount)]).buffer)])),
          ix(S.SPL_TOKEN_PROGRAM_ID, [{ pubkey: WSOL_ATA, isSigner: false, isWritable: true }], Buffer.from([17])),
          createAtaIdempotentIx({ payer: body.userPublicKey, mint: MINT }),
        ].map((x) => ('keys' in x ? S.instructionToJson(x) : x)),
        swapInstruction: ix(S.JUPITER_V6_PROGRAM_ID, [
          { pubkey: S.SPL_TOKEN_PROGRAM_ID, isSigner: false, isWritable: false },
          { pubkey: body.userPublicKey, isSigner: true, isWritable: false },
          { pubkey: WSOL_ATA, isSigner: false, isWritable: true },
          { pubkey: TOKEN_ATA, isSigner: false, isWritable: true },
          { pubkey: pool, isSigner: false, isWritable: true },
          { pubkey: S.PUMPSWAP_PROGRAM_ID, isSigner: false, isWritable: false },
        ], Buffer.from(routeData(BigInt(q.inAmount), BigInt(q.outAmount), BigInt(q.slippageBps)), 'base64')),
        cleanupInstruction: ix(S.SPL_TOKEN_PROGRAM_ID, [
          { pubkey: WSOL_ATA, isSigner: false, isWritable: true },
          { pubkey: body.userPublicKey, isSigner: false, isWritable: true },
          { pubkey: body.userPublicKey, isSigner: true, isWritable: false },
        ], Buffer.from([9])),
        otherInstructions: [],
        addressLookupTableAddresses: [],
      };
    },
  };
  const net = memeNetwork({ jupiter });
  net.scenario.side = 'buy';
  net.scenario.in = STAKE;
  net.scenario.out = STAKE * 900n;
  const dir = temp(t);
  const live = await runtimeFor(t, net, { stateDir: dir, env: armedEnv({ MEME_JITO_SWAP_API_URL: FAKE_JUPITER_BASE }), swapProvider: null });
  const rec = (ref, asset = MINT) => ({ market: { chain: 'solana', venue: 'pumpswap', asset }, actions: [{ kind: 'entry_intent', strategy: 'M4', budgetLamports: STAKE, triggerRef: ref }] });
  await live.onRecords([rec('migration-1')]);
  assert.equal(net.calls.sentBundles.length, 1, JSON.stringify(live.statusFields().live.lastRefusals));
  assert.deepEqual(net.calls.jupiter.map((c) => c.path), ['/swap/v1/quote', '/swap/v1/swap-instructions']);
  assert.equal(net.calls.jupiter[1].body.userPublicKey, PAYER);
  assert.equal(net.calls.jupiter[1].body.wrapAndUnwrapSol, true);
  assert.ok(!JSON.stringify(net.calls.jupiter).includes(armedEnv().MEME_JITO_PRIVATE_KEY.slice(1, 30)), 'only the public key leaves the process');
  const tx = S.verifySignedV0Transaction(net.calls.sentBundles[0].txs[0]).message;
  const programs = tx.compiledInstructions.map((i) => tx.staticAccountKeys[i.programIdIndex]);
  assert.deepEqual(programs, [
    S.COMPUTE_BUDGET_PROGRAM_ID, S.COMPUTE_BUDGET_PROGRAM_ID, S.ASSOCIATED_TOKEN_PROGRAM_ID, S.SYSTEM_PROGRAM_ID, S.SPL_TOKEN_PROGRAM_ID,
    S.ASSOCIATED_TOKEN_PROGRAM_ID, S.JUPITER_V6_PROGRAM_ID, S.SPL_TOKEN_PROGRAM_ID, S.SYSTEM_PROGRAM_ID,
  ]);
  // Hard Line 5 inside a Jupiter route leg: refused at build, nothing signed or sent.
  drift = true;
  net.setAccount(pubkeyFor('second-mint'), { lamports: 1n, owner: S.SPL_TOKEN_PROGRAM_ID, data: initializedMint() });
  await live.onRecords([rec('migration-2', pubkeyFor('second-mint'))]);
  assert.equal(net.calls.sentBundles.length, 1);
  assert.match(JSON.stringify(live.statusFields().live.lastRefusals), /BLOCKED_PROTOCOL_DRIFT/);
});

// =============================================================================
// Disarmed default, armed refusals, non-Solana signals
// =============================================================================

test('disarmed default: no key is loaded, no live runtime is built, nothing is signed or sent', async (t) => {
  const dir = temp(t);
  writeFileSync(join(dir, 'feed.jsonl'), json(m2Frame()) + '\n');
  const logs = [];
  let built = 0;
  const code = await main(['--once', '--state-dir', dir], {
    env: { MEME_JITO_LIVE_ARMED: '0', MEME_JITO_PRIVATE_KEY: 'not-a-key' },
    log: (s) => logs.push(s),
    deps: { createRuntime: async () => { built += 1; throw new Error('must not build'); } },
  });
  assert.equal(code, 0, logs.join('\n'));
  assert.equal(built, 0);
  const status = JSON.parse(readFileSync(join(dir, 'keeper_status.json'), 'utf8'));
  assert.equal(status.mode, 'shadow');
  assert.equal(status.liveArmed, false);
  assert.equal(status.liveOrderCapable, false);
  assert.ok(!('gas_balance_base_units' in status));
  assert.equal(existsSync(join(dir, 'live_journal')), false);
  // The M2 entry intent is still decided and journaled in shadow mode.
  const tape = readFileSync(join(dir, 'tape.jsonl'), 'utf8');
  assert.match(tape, /"strategy":"M2"/);
});

test('armed preflight fails closed (exit 2, nothing sent, lock released): no key, http RPC, no swap API, GLOBAL_HALT, low gas, stale blockhash', async (t) => {
  const run = async (env, { net = memeNetwork(), haltPaths = [], swapProvider = localPumpEncoder() } = {}) => {
    const dir = temp(t);
    const lockDir = temp(t);
    const logs = [];
    const code = await main(['--once', '--state-dir', dir], {
      env,
      log: (s) => logs.push(s),
      deps: { fetchImpl: net.fetch, signerLockDir: lockDir, haltPaths, swapProvider },
    });
    assert.equal(net.calls.sentBundles.length, 0);
    assert.equal(readdirSync(lockDir).filter((f) => f.endsWith('.lock')).length, 0);
    return { code, out: logs.join('\n') };
  };
  const { MEME_JITO_PRIVATE_KEY: key, ...noKey } = armedEnv();
  let r = await run(noKey);
  assert.equal(r.code, 2);
  assert.match(r.out, /KEYPAIR_REFUSED \(KEY_MISSING\)/);
  r = await run(armedEnv({ MEME_JITO_RPC_URLS: 'http://rpc.fake-solana.test/' }));
  assert.equal(r.code, 2);
  assert.match(r.out, /MEME_JITO_RPC_URLS_INVALID/);
  r = await run(armedEnv(), { swapProvider: null });
  assert.equal(r.code, 2);
  assert.match(r.out, /MEME_JITO_SWAP_API_URL_REQUIRED/);
  const haltDir = temp(t);
  writeFileSync(join(haltDir, 'GLOBAL_HALT'), '');
  r = await run(armedEnv(), { haltPaths: [join(haltDir, 'GLOBAL_HALT')] });
  assert.equal(r.code, 2);
  assert.match(r.out, /HALTED/);
  const poor = memeNetwork();
  poor.setAccount(PAYER, { lamports: 1_000n });
  r = await run(armedEnv(), { net: poor });
  assert.equal(r.code, 2);
  assert.match(r.out, /GAS_BELOW_FLOOR/);
  const stale = memeNetwork();
  stale.state.blockHeight = stale.state.lastValidBlockHeight + 1n;
  r = await run(armedEnv(), { net: stale });
  assert.equal(r.code, 2);
  assert.match(r.out, /BLOCKHASH_NOT_FRESH/);
  for (const out of [r.out]) assert.ok(!out.includes(key.slice(1, 30)), 'key material never printed');
});

test('armed: simulation failure or a budget-breaking fill never reaches sendBundle; Base/BSC signals stay shadow-only', async (t) => {
  const dir = temp(t);
  const net = memeNetwork();
  const failing = createFakeSolanaNetwork({ tipFloorSol: '0.00001', simulate: () => ({ err: { InstructionError: [3, { Custom: 6002 }] } }) });
  failing.setAccount(PAYER, { lamports: 5_000_000_000n });
  failing.setAccount(MINT, { lamports: 1n, owner: S.SPL_TOKEN_PROGRAM_ID, data: initializedMint() });
  const live = await runtimeFor(t, failing, { stateDir: dir });
  const record = (asset, chain = 'solana', venue = 'pump.fun') => ({ market: { chain, venue, asset }, actions: [{ kind: 'entry_intent', strategy: 'M2', budgetLamports: STAKE, triggerRef: `r-${asset}` }] });
  await live.onRecords([record(MINT)]);
  assert.equal(failing.calls.sentBundles.length, 0);
  assert.match(JSON.stringify(live.statusFields().live.lastRefusals), /SIM_ERR/);
  const live2 = await runtimeFor(t, net, { stateDir: temp(t) });
  await live2.onRecords([record('0xbase-token', 'base', 'clanker'), record('bsc-token', 'bsc', 'four.meme')]);
  assert.equal(net.calls.sentBundles.length, 0);
  assert.equal(live2.statusFields().live.stats.skipped.LIVE_CHAIN_UNSUPPORTED, 2);
  // Over-spend guard: the simulated buy spends more than budget + tip + fee + rent allowance.
  const greedy = memeNetwork();
  const enc = localPumpEncoder();
  const realSwap = enc.swapInstructions.bind(enc);
  const greedyLive = await runtimeFor(t, greedy, { stateDir: temp(t), swapProvider: enc });
  const bigRecord = { market: { chain: 'solana', venue: 'pump.fun', asset: MINT }, actions: [{ kind: 'entry_intent', strategy: 'M1', budgetLamports: STAKE, triggerRef: 'greedy' }] };
  // Make the curve charge 10x the budget in simulation by lying about the max SOL cost in the encoded instruction.
  enc.swapInstructions = async (args) => {
    const out = await realSwap(args);
    const data = Buffer.from(out.swapInstruction.data);
    data.writeBigUInt64LE(STAKE * 10n, 16);
    return { ...out, swapInstruction: S.normalizeInstruction({ ...S.instructionToJson(out.swapInstruction), data: data.toString('base64') }) };
  };
  await greedyLive.onRecords([bigRecord]);
  assert.equal(greedy.calls.sentBundles.length, 0);
  assert.match(JSON.stringify(greedyLive.statusFields().live.lastRefusals), /ENTRY_SPEND_ABOVE_BUDGET/);
});

test('exit safety: simulate/guard refusal leaves position OPEN and retryable under HALT; un-journaled PENDING_EXIT self-heals', async (t) => {
  const dir = temp(t);
  const haltDir = temp(t);
  const clock = { now: Date.now() };
  let exitMode = 'ok';
  const net = memeNetwork({
    simulate: ({ tx, pre }) => {
      const m = tx.message;
      const keys = m.staticAccountKeys;
      const tip = m.compiledInstructions.at(-1).data.readBigUInt64LE(4);
      const swap = m.compiledInstructions.find((ix) => keys[ix.programIdIndex] === S.PUMP_FUN_PROGRAM_ID);
      const buy = swap.data.subarray(0, 8).equals(S.anchorDiscriminator('buy'));
      const amountA = swap.data.readBigUInt64LE(8);
      const amountB = swap.data.readBigUInt64LE(16);
      const post = new Map(pre);
      const payer = pre.get(PAYER);
      const fee = 25_000n;
      if (buy) {
        post.set(PAYER, { ...payer, lamports: payer.lamports - amountB - tip - fee - 2_039_280n });
        post.set(TOKEN_ATA, { lamports: 2_039_280n, owner: S.SPL_TOKEN_PROGRAM_ID, data: tokenData(net.scenario.tokenHeld + amountA) });
        return { post, unitsConsumed: 180_000 };
      }
      if (exitMode === 'sim_err') return { err: { InstructionError: [3, { Custom: 6005 }] }, unitsConsumed: 50_000 };
      const proceeds = exitMode === 'guard_fail' ? 1n : amountB + 1_000n;
      post.set(PAYER, { ...payer, lamports: payer.lamports + proceeds - tip - fee });
      post.set(TOKEN_ATA, { lamports: 2_039_280n, owner: S.SPL_TOKEN_PROGRAM_ID, data: tokenData(net.scenario.tokenHeld - amountA) });
      return { post, unitsConsumed: 180_000 };
    },
  });
  const live = await runtimeFor(t, net, { stateDir: dir, haltPaths: [join(haltDir, 'GLOBAL_HALT'), join(haltDir, 'HALT')], clock });
  await live.onRecords([{ market: { chain: 'solana', venue: 'pump.fun', asset: MINT }, actions: [{ kind: 'entry_intent', strategy: 'M2', budgetLamports: STAKE, triggerRef: 'launch-wedge' }] }]);
  assert.equal(net.calls.sentBundles.length, 1);
  landAndAdvance(net, net.calls.sentBundles[0].sigs[0]);
  net.setTokenAccount(TOKEN_ATA, { mint: MINT, owner: PAYER, amount: 200_000_000_000n });
  net.scenario.tokenHeld = 200_000_000_000n;
  await live.tick({ force: true });
  assert.equal(live.ledger.list()[0].status, 'OPEN');

  // Enable GLOBAL_HALT and expire max hold so the reduce-only exit fires.
  writeFileSync(join(haltDir, 'GLOBAL_HALT'), '');
  clock.now += LIVE_MAX_HOLD_MS.M2 + 1;

  // 1. Pre-journal simulation refusal MUST keep position OPEN (never wedged in PENDING_EXIT).
  exitMode = 'sim_err';
  await live.tick({ force: true });
  let pos = live.ledger.list()[0];
  assert.equal(pos.status, 'OPEN', 'SIM_ERR refusal never transitions to PENDING_EXIT');
  assert.equal(pos.exitTxSignature, null);
  assert.equal(live.statusFields().live.stats.exitsSubmitted, 0);
  assert.equal(net.calls.sentBundles.length, 1);

  // 2. Pre-journal guard refusal MUST also keep position OPEN and retryable.
  exitMode = 'guard_fail';
  await live.tick({ force: true });
  pos = live.ledger.list()[0];
  assert.equal(pos.status, 'OPEN', 'guard refusal never transitions to PENDING_EXIT');
  assert.equal(pos.exitTxSignature, null);
  assert.equal(live.statusFields().live.stats.exitsSubmitted, 0);
  assert.equal(net.calls.sentBundles.length, 1);

  // 3. Once healthy, the next tick retries the exit cleanly even under GLOBAL_HALT, then lands -> CLOSED.
  exitMode = 'ok';
  await live.tick({ force: true });
  pos = live.ledger.list()[0];
  assert.equal(pos.status, 'PENDING_EXIT');
  assert.equal(live.statusFields().live.stats.exitsSubmitted, 1);
  assert.equal(net.calls.sentBundles.length, 2);
  landAndAdvance(net, pos.exitTxSignature, { confirmationStatus: 'confirmed' });
  net.setTokenAccount(TOKEN_ATA, { mint: MINT, owner: PAYER, amount: 0n });
  await live.tick({ force: true });
  assert.equal(live.ledger.get(pos.positionId).status, 'CLOSED');

  // 4. Legacy/corrupted un-journaled PENDING_EXIT self-heals to OPEN (clearing exitTxSignature) and immediately submits a real exit.
  const dir2 = temp(t);
  const net2 = memeNetwork();
  const live2 = await runtimeFor(t, net2, { stateDir: dir2, clock });
  await live2.onRecords([{ market: { chain: 'solana', venue: 'pump.fun', asset: MINT }, actions: [{ kind: 'entry_intent', strategy: 'M2', budgetLamports: STAKE, triggerRef: 'launch-legacy-heal' }] }]);
  landAndAdvance(net2, net2.calls.sentBundles[0].sigs[0], { confirmationStatus: 'confirmed' });
  net2.setTokenAccount(TOKEN_ATA, { mint: MINT, owner: PAYER, amount: 200_000_000_000n });
  net2.scenario.tokenHeld = 200_000_000_000n;
  await live2.tick({ force: true });
  let pos2 = live2.ledger.list()[0];
  assert.equal(pos2.status, 'OPEN');
  const ghostSig = S.base58Encode(crypto.randomBytes(64));
  live2.ledger.patch(pos2.positionId, { status: 'PENDING_EXIT', exitSeq: 9, exitTxSignature: ghostSig, exitRequested: { fraction: 'all', reason: 'legacy_wedge', atMs: clock.now } });
  assert.equal(live2.journal.get(ghostSig), null);
  await live2.tick({ force: true });
  pos2 = live2.ledger.get(pos2.positionId);
  assert.equal(pos2.status, 'PENDING_EXIT', 'self-healed to OPEN and immediately submitted a real exit');
  assert.notEqual(pos2.exitTxSignature, ghostSig);
  assert.ok(live2.journal.get(pos2.exitTxSignature), 'new exitTxSignature is durably journaled');
  assert.equal(net2.calls.sentBundles.length, 2);
});

test('concurrency: overlapping tick() calls on a half take-profit exit serialize and broadcast strictly one sell bundle', async (t) => {
  const dir = temp(t);
  const net = memeNetwork();
  const baseEnc = localPumpEncoder();
  const slowEnc = {
    async quote(args) {
      if (args.inputMint === MINT) await new Promise((resolve) => setTimeout(resolve, 35));
      return baseEnc.quote(args);
    },
    swapInstructions: (args) => baseEnc.swapInstructions(args),
  };
  const live = await runtimeFor(t, net, { stateDir: dir, swapProvider: slowEnc });
  await live.onRecords([{ market: { chain: 'solana', venue: 'pump.fun', asset: MINT }, actions: [{ kind: 'entry_intent', strategy: 'M1', budgetLamports: STAKE, triggerRef: 'tp-race' }] }]);
  assert.equal(net.calls.sentBundles.length, 1);
  landAndAdvance(net, net.calls.sentBundles[0].sigs[0]);
  net.setTokenAccount(TOKEN_ATA, { mint: MINT, owner: PAYER, amount: 200_000_000_000n });
  net.scenario.tokenHeld = 200_000_000_000n;
  await live.tick({ force: true });
  const pos = live.ledger.list()[0];
  assert.equal(pos.status, 'OPEN');

  // Request a half take-profit exit, then fire overlapping forced and timer tick() calls simultaneously.
  live.ledger.patch(pos.positionId, { exitRequested: { fraction: 'half', reason: 'tp_2x', atMs: Date.now() } });
  await Promise.all([live.tick({ force: true }), live.tick({ force: true }), live.tick()]);
  assert.equal(net.calls.sentBundles.length, 2, 'strictly one sell bundle (1 entry + 1 half exit, never double-sold)');
  assert.equal(live.statusFields().live.stats.exitsSubmitted, 1);
  const updated = live.ledger.get(pos.positionId);
  assert.equal(updated.status, 'PENDING_EXIT');
  const exitTx = S.verifySignedV0Transaction(net.calls.sentBundles[1].txs[0]);
  const ex = exitTx.message.compiledInstructions.find((ix) => exitTx.message.staticAccountKeys[ix.programIdIndex] === S.PUMP_FUN_PROGRAM_ID);
  assert.equal(ex.data.readBigUInt64LE(8), 100_000_000_000n, 'sold exactly half');
});

test('reconcile: processed exit keeps position PENDING_EXIT; confirmed exit reads heldUnits at confirmed commitment before CLOSED', async (t) => {
  const dir = temp(t);
  const clock = { now: Date.now() };
  const net = memeNetwork();
  const live = await runtimeFor(t, net, { stateDir: dir, clock });
  await live.onRecords([{ market: { chain: 'solana', venue: 'pump.fun', asset: MINT }, actions: [{ kind: 'entry_intent', strategy: 'M2', budgetLamports: STAKE, triggerRef: 'proc-exit' }] }]);
  landAndAdvance(net, net.calls.sentBundles[0].sigs[0], { confirmationStatus: 'confirmed' });
  net.setTokenAccount(TOKEN_ATA, { mint: MINT, owner: PAYER, amount: 200_000_000_000n });
  net.scenario.tokenHeld = 200_000_000_000n;
  await live.tick({ force: true });
  assert.equal(live.ledger.list()[0].status, 'OPEN');

  // Trigger exit.
  clock.now += LIVE_MAX_HOLD_MS.M2 + 1;
  await live.tick({ force: true });
  assert.equal(net.calls.sentBundles.length, 2);
  const exitSig = net.calls.sentBundles[1].sigs[0];
  assert.equal(live.ledger.list()[0].status, 'PENDING_EXIT');

  // Exit reported only at "processed" with 0 balance: MUST NOT finalize LANDED or mark position CLOSED!
  landAndAdvance(net, exitSig, { confirmationStatus: 'processed' });
  net.setTokenAccount(TOKEN_ATA, { mint: MINT, owner: PAYER, amount: 0n });
  await live.tick({ force: true });
  assert.equal(live.journal.get(exitSig).state, 'SENT', 'processed exit never finalizes journal');
  assert.equal(live.ledger.list()[0].status, 'PENDING_EXIT', 'processed exit never falsely closes position');

  // Once "confirmed", tick() finalizes LANDED, reads heldUnits at commitment: "confirmed", and closes position.
  landAndAdvance(net, exitSig, { confirmationStatus: 'confirmed' });
  const rpcBefore = net.calls.rpc.length;
  await live.tick({ force: true });
  assert.equal(live.journal.get(exitSig).state, 'LANDED');
  assert.equal(live.ledger.list()[0].status, 'CLOSED');
  const postReads = net.calls.rpc.slice(rpcBefore).filter((c) => c.method === 'getMultipleAccounts' && c.params[0]?.includes(TOKEN_ATA));
  assert.ok(postReads.length >= 1, 'post-landing heldUnits read ran');
  assert.equal(postReads[0].params[1].commitment, 'confirmed', 'post-landing heldUnits must use confirmed commitment');
});

test('meme env.example ships disarmed and documents the armed knobs', () => {
  const text = readFileSync(new URL('../../env.example', import.meta.url), 'utf8');
  assert.match(text, /^MEME_JITO_LIVE_ARMED=0$/m);
  assert.ok(!/^\s*(?:export\s+)?[A-Z0-9_]*_ARMED\s*=\s*['"]?(?:1|true)/im.test(text));
  for (const k of ['MEME_JITO_PRIVATE_KEY_FILE', 'MEME_JITO_BLOCK_ENGINE_REGIONS', 'MEME_JITO_SWAP_API_URL', 'MEME_JITO_ENTRY_SLIPPAGE_BPS']) assert.ok(text.includes(k), k);
});
