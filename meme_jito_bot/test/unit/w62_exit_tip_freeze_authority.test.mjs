/**
 * W62 (Lane B) follow-ups to #602 for meme_jito_bot's armed executor. Each "fails on the old code" case below did:
 *   EXIT TIP  with no live Jito tip floor, a reduce-only exit tipped the static P50 (11,500 lamports) instead of the cap,
 *             so it could land late in congestion. Buys keep the static P50; exits keep the cap; a live floor wins.
 *   FREEZE    the base mint's freeze_authority (bytes 46..82) was never read, so a mint whose issuer can freeze our token
 *             account was bought (SPL Token and Token-2022 alike). Malformed mint data refuses the buy; sells never check.
 *   TLV       a Token-2022 extension list ending in 2-3 bytes with a non-zero type passed, unlike the on-chain program.
 * Throwaway seeds and the in-memory fake Solana network only; nothing leaves the process.
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

import {
  DEFAULT_MAX_TIP_LAMPORTS,
  STATIC_TIP_FLOOR_P50_LAMPORTS,
  TOKEN_2022_EXTENSION as X,
  createMemeLiveRuntime,
  memeMintBuyPolicy,
  mintFreezeAuthorityPolicy,
  token2022MintPolicy,
} from '../../meme_live_executor.mjs';
import * as S from '../../../sol_jito_bot/sol_live_tx_signer.mjs';
import { createAtaIdempotentIx } from '../../../sol_jito_bot/sol_live_executor.mjs';
import { FAKE_BLOCK_ENGINE_URL, FAKE_RPC_URL, createFakeSolanaNetwork, pubkeyFor, seedFor } from '../../../sol_jito_bot/test/helpers/fake_solana_network.mjs';

const SIGNER = S.solanaSignerFromSeed(seedFor('w62-exit-tip-operator'));
const PAYER = SIGNER.publicKey;
const MINT = pubkeyFor('w62-exit-tip-mint');
const TOKEN_ATA = S.getAssociatedTokenAddress({ owner: PAYER, mint: MINT });
const STAKE = 200_000_000n;
const HELD = 200_000_000_000n;
const CAP = DEFAULT_MAX_TIP_LAMPORTS;
const STATIC_TIP = 11_500n; // calibrateTip(STATIC_TIP_FLOOR_P50_LAMPORTS) = 10,000 x 1.15

// -----------------------------------------------------------------------------
// Fixtures
// -----------------------------------------------------------------------------

/** 82-byte base mint; `freeze` = COption tag (0 None, 1 Some, else invalid) written at byte 46 with a non-zero key. */
function baseMint({ freeze = 0 } = {}) {
  const buf = Buffer.alloc(82);
  buf.writeUInt32LE(1, 0); // mint authority Some (irrelevant to the freeze check)
  buf[44] = 6; // decimals
  buf[45] = 1; // is_initialized
  buf.writeUInt32LE(freeze, 46);
  if (freeze !== 0) Buffer.alloc(32, 0x5a).copy(buf, 50);
  return buf;
}

/** Token-2022 mint with extensions: base mint, zero padding to 165, AccountType = Mint, then TLV entries [type, value]. */
function mint2022(entries = [], { freeze = 0 } = {}) {
  const parts = [baseMint({ freeze }), Buffer.alloc(165 - 82), Buffer.from([1])];
  for (const [type, value] of entries) {
    const head = Buffer.alloc(4);
    head.writeUInt16LE(type, 0);
    head.writeUInt16LE(value.length, 2);
    parts.push(head, value);
  }
  return Buffer.concat(parts);
}

function tokenData(amount) {
  const buf = Buffer.alloc(165);
  S.decodePubkey(MINT).copy(buf, 0);
  S.decodePubkey(PAYER).copy(buf, 32);
  buf.writeBigUInt64LE(amount, 64);
  buf[108] = 1;
  return buf;
}

/** Local pump.fun-style encoder implementing the swap-provider contract (buy: 1 lamport -> 1,000 units). */
function localPumpEncoder() {
  const encoder = {
    quotes: [],
    async quote({ inputMint, outputMint, amount, slippageBps }) {
      const buy = inputMint === S.WSOL_MINT;
      const out = buy ? BigInt(amount) * 1_000n : BigInt(amount) / 1_000n;
      encoder.quotes.push({ buy, mint: buy ? outputMint : inputMint, amount: BigInt(amount), out });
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

/** Fake mainnet whose simulation applies the encoded pump.fun buy / sell (and the in-tx tip) to payer + token account. */
function memeNetwork({ tipFloorSol }) {
  const scenario = { tokenHeld: 0n };
  const net = createFakeSolanaNetwork({
    tipFloorSol,
    simulate: ({ tx, pre }) => {
      const m = tx.message;
      const keys = m.staticAccountKeys;
      const tip = m.compiledInstructions.at(-1).data.readBigUInt64LE(4);
      const swap = m.compiledInstructions.find((ix) => keys[ix.programIdIndex] === S.PUMP_FUN_PROGRAM_ID);
      const buy = swap.data.subarray(0, 8).equals(S.anchorDiscriminator('buy'));
      const a = swap.data.readBigUInt64LE(8);
      const b = swap.data.readBigUInt64LE(16);
      const post = new Map(pre);
      const payer = pre.get(PAYER);
      const fee = 25_000n;
      if (buy) {
        post.set(PAYER, { ...payer, lamports: payer.lamports - b - tip - fee - 2_039_280n });
        post.set(TOKEN_ATA, { lamports: 2_039_280n, owner: S.SPL_TOKEN_PROGRAM_ID, data: tokenData(scenario.tokenHeld + a) });
      } else {
        post.set(PAYER, { ...payer, lamports: payer.lamports + b + 1_000n - tip - fee });
        post.set(TOKEN_ATA, { lamports: 2_039_280n, owner: S.SPL_TOKEN_PROGRAM_ID, data: tokenData(scenario.tokenHeld - a) });
      }
      return { post, unitsConsumed: 180_000 };
    },
  });
  net.setAccount(PAYER, { lamports: 5_000_000_000n });
  net.setAccount(MINT, { lamports: 1_461_600n, owner: S.SPL_TOKEN_PROGRAM_ID, data: baseMint() });
  net.scenario = scenario;
  return net;
}

async function runtime(t, net, { swapProvider = localPumpEncoder() } = {}) {
  const stateDir = mkdtempSync(join(tmpdir(), 'apex-w62-meme-exit-tip-'));
  t.after(() => rmSync(stateDir, { recursive: true, force: true }));
  const rt = await createMemeLiveRuntime({
    env: { MEME_JITO_LIVE_ARMED: '1', MEME_JITO_RPC_URLS: FAKE_RPC_URL, MEME_JITO_BLOCK_ENGINE_URLS: FAKE_BLOCK_ENGINE_URL },
    stateDir,
    limits: { maxConcurrent: 3 }, // no maxTipLamports: the cap is DEFAULT_MAX_TIP_LAMPORTS
    fetchImpl: net.fetch,
    signerLockDir: join(stateDir, 'locks'),
    haltPaths: [],
    keyLoader: () => SIGNER,
    swapProvider,
  });
  t.after(() => rt.release());
  return rt;
}

const entry = (asset = MINT, triggerRef = 'w62-exit-tip') => ({
  market: { chain: 'solana', venue: 'pump.fun', asset },
  actions: [{ kind: 'entry_intent', strategy: 'M1', budgetLamports: STAKE, triggerRef }],
});
const exitAll = { market: { chain: 'solana', venue: 'pump.fun', asset: MINT }, actions: [{ kind: 'exit_fill', strategy: 'M1', closed: true, reason: 'stop' }] };

/** In-tx Jito tip (lamports) and swap side of a sent bundle. */
function sentTx(net, i) {
  const v = S.verifySignedV0Transaction(net.calls.sentBundles[i].txs[0]);
  assert.equal(v.ok, true);
  const m = v.message;
  const swap = m.compiledInstructions.find((ix) => m.staticAccountKeys[ix.programIdIndex] === S.PUMP_FUN_PROGRAM_ID);
  return { tip: m.compiledInstructions.at(-1).data.readBigUInt64LE(4), sell: swap.data.subarray(0, 8).equals(S.anchorDiscriminator('sell')), sig: v.txSignature };
}

/** Buy (sent + landed) -> OPEN with HELD units. Returns the buy's tip. */
async function openPosition(net, live) {
  await live.onRecords([entry()]);
  assert.equal(net.calls.sentBundles.length, 1, 'the buy went out');
  const buy = sentTx(net, 0);
  assert.equal(buy.sell, false);
  net.land(buy.sig);
  net.setTokenAccount(TOKEN_ATA, { mint: MINT, owner: PAYER, amount: HELD });
  net.scenario.tokenHeld = HELD;
  await live.tick({ force: true });
  assert.equal(live.ledger.list()[0].status, 'OPEN');
  return buy.tip;
}

// -----------------------------------------------------------------------------
// Exit tip
// -----------------------------------------------------------------------------

test('exit tip: no live floor -> the BUY tips the static P50 (11,500) and the reduce-only EXIT tips the 0.02 SOL cap', async (t) => {
  assert.equal(STATIC_TIP_FLOOR_P50_LAMPORTS, 10_000n);
  assert.equal(CAP, 20_000_000n);
  const net = memeNetwork({ tipFloorSol: null }); // the tip-floor endpoint answers 503
  const live = await runtime(t, net);
  assert.equal(live.statusFields().live.currentTipLamports, STATIC_TIP.toString());
  assert.equal(live.statusFields().live.currentExitTipLamports, CAP.toString());
  assert.equal(await openPosition(net, live), STATIC_TIP, 'buy: static P50, never the cap');
  assert.ok(net.calls.tipFloor >= 1, 'the live floor was tried');
  assert.equal(live.statusFields().live.tipFloorLamports, null);
  await live.onRecords([exitAll]);
  assert.equal(net.calls.sentBundles.length, 2, 'the exit went out');
  const exit = sentTx(net, 1);
  assert.equal(exit.sell, true);
  assert.equal(exit.tip, CAP, 'exit: the cap, so it is not the bundle that lands late');
  const pos = live.ledger.list()[0];
  assert.equal(pos.status, 'PENDING_EXIT');
  assert.equal(live.journal.get(pos.exitTxSignature).meta.tipLamports, CAP.toString(), 'the exit tip is journaled');
});

test('exit tip: a live floor overrides both sides (buy and exit tip the same calibrated P50, never the cap)', async (t) => {
  const net = memeNetwork({ tipFloorSol: '0.0001' }); // 100,000 lamports -> 115,000
  const live = await runtime(t, net);
  assert.equal(await openPosition(net, live), 115_000n);
  assert.equal(live.statusFields().live.tipFloorLamports, '100000');
  assert.equal(live.statusFields().live.currentTipLamports, '115000');
  assert.equal(live.statusFields().live.currentExitTipLamports, '115000');
  await live.onRecords([exitAll]);
  assert.equal(net.calls.sentBundles.length, 2);
  assert.equal(sentTx(net, 1).tip, 115_000n);
});

test('exit tip: a wallet that cannot afford the cap still exits, re-sent once at the static tip (reductions never blocked)', async (t) => {
  const net = memeNetwork({ tipFloorSol: null });
  const live = await runtime(t, net);
  await openPosition(net, live);
  net.setAccount(PAYER, { lamports: 15_000_000n }); // 0.015 SOL < cap + fee
  await live.gas.refresh();
  await live.onRecords([exitAll]);
  assert.equal(net.calls.sentBundles.length, 2, 'the exit went out');
  const exit = sentTx(net, 1);
  assert.equal(exit.sell, true);
  assert.equal(exit.tip, STATIC_TIP);
  assert.match(JSON.stringify(live.statusFields().live.lastRefusals), /GAS_BELOW_FLOOR/, 'the cap attempt was refused before signing');
  assert.equal(live.ledger.list()[0].status, 'PENDING_EXIT');
});

// -----------------------------------------------------------------------------
// Freeze authority: pure policy
// -----------------------------------------------------------------------------

const SPL = S.SPL_TOKEN_PROGRAM_ID;
const T22 = S.SPL_TOKEN_2022_PROGRAM_ID;

test('freeze authority: tag 0 passes, tag 1 refuses as MINT_FREEZE_AUTHORITY_SET, any other tag as INVALID', () => {
  assert.deepEqual(mintFreezeAuthorityPolicy(baseMint()), { ok: true, reason: 'OK' });
  assert.deepEqual(mintFreezeAuthorityPolicy(baseMint({ freeze: 1 })), { ok: false, reason: 'MINT_FREEZE_AUTHORITY_SET' });
  assert.equal(mintFreezeAuthorityPolicy(baseMint({ freeze: 2 })).reason, 'MINT_FREEZE_AUTHORITY_INVALID');
  assert.equal(mintFreezeAuthorityPolicy(baseMint({ freeze: 0x01000000 })).reason, 'MINT_FREEZE_AUTHORITY_INVALID', 'tag is u32 LE');
  assert.equal(mintFreezeAuthorityPolicy(Buffer.alloc(81)).reason, 'MINT_DATA_MALFORMED');
});

test('freeze authority: both token programs refuse a set freeze authority; unset passes; Token-2022 still runs its extension policy', () => {
  for (const program of [SPL, T22]) {
    assert.deepEqual(memeMintBuyPolicy(baseMint(), { tokenProgram: program }), { ok: true, reason: 'OK' }, program);
    assert.equal(memeMintBuyPolicy(baseMint({ freeze: 1 }), { tokenProgram: program }).reason, 'MINT_FREEZE_AUTHORITY_SET', program);
  }
  const meta = [[X.MetadataPointer, Buffer.alloc(64)]];
  assert.equal(memeMintBuyPolicy(mint2022(meta), { tokenProgram: T22 }).ok, true);
  assert.equal(memeMintBuyPolicy(mint2022(meta, { freeze: 1 }), { tokenProgram: T22 }).reason, 'MINT_FREEZE_AUTHORITY_SET');
  assert.equal(memeMintBuyPolicy(mint2022([[X.PermanentDelegate, Buffer.alloc(32)]]), { tokenProgram: T22 }).reason, 'MINT_EXTENSION_REFUSED:PermanentDelegate');
  // an SPL Token mint is exactly 82 bytes; extension-shaped data under the legacy program is malformed
  assert.equal(memeMintBuyPolicy(mint2022(meta), { tokenProgram: SPL }).reason, 'MINT_DATA_MALFORMED');
  assert.equal(memeMintBuyPolicy(baseMint(), { tokenProgram: pubkeyFor('not-a-token-program') }).reason, 'MINT_TOKEN_PROGRAM_UNKNOWN');
});

test('freeze authority: truncated / missing / non-byte mint data is refused for both programs, never thrown', () => {
  for (const program of [SPL, T22]) {
    for (const data of [Buffer.alloc(0), Buffer.alloc(45), baseMint({ freeze: 1 }).subarray(0, 50), Buffer.alloc(81), null, undefined, 'mint', 82, {}, [256], [1.5]]) {
      const r = memeMintBuyPolicy(data, { tokenProgram: program });
      assert.equal(r.ok, false, `${program} ${String(data?.length ?? data)}`);
      assert.equal(r.reason, 'MINT_DATA_MALFORMED');
    }
  }
  assert.equal(memeMintBuyPolicy(Buffer.alloc(83), { tokenProgram: SPL }).reason, 'MINT_DATA_MALFORMED', 'SPL Token: exactly 82 bytes');
  assert.equal(memeMintBuyPolicy(Buffer.alloc(120), { tokenProgram: T22 }).reason, 'MINT_DATA_MALFORMED', 'Token-2022: 82 or >= 166 bytes');
  assert.equal(memeMintBuyPolicy([...baseMint()], { tokenProgram: SPL }).ok, true, 'a plain byte array is read');
});

// -----------------------------------------------------------------------------
// Token-2022 TLV tail (review P3)
// -----------------------------------------------------------------------------

test('TLV tail matches the on-chain program: 0-1 trailing bytes or a zero type end the list; 2-3 bytes with a non-zero type are malformed', () => {
  const base = mint2022([[X.MetadataPointer, Buffer.alloc(64)]]);
  const tail = (...bytes) => token2022MintPolicy(Buffer.concat([base, Buffer.from(bytes)]));
  assert.equal(tail().ok, true);
  assert.equal(tail(7).ok, true, 'one byte cannot hold a type: ignored on chain');
  assert.equal(tail(0, 0).ok, true);
  assert.equal(tail(0, 0, 9).ok, true, 'Uninitialized type: the rest is padding');
  assert.equal(tail(5, 0).reason, 'MINT_EXTENSION_MALFORMED', 'a type with no room for its length');
  assert.equal(tail(5, 0, 1).reason, 'MINT_EXTENSION_MALFORMED');
  assert.equal(tail(0, 1, 0).reason, 'MINT_EXTENSION_MALFORMED', 'type 256 (u16 LE)');
  // right after the account-type byte, too
  assert.equal(token2022MintPolicy(Buffer.concat([mint2022(), Buffer.from([3, 0])])).reason, 'MINT_EXTENSION_MALFORMED');
  assert.equal(token2022MintPolicy(Buffer.concat([mint2022(), Buffer.from([3])])).ok, true);
});

test('fuzz: the mint parsers never throw and always answer { ok: boolean, reason: string } (deterministic seed)', () => {
  let x = 0x9e3779b9;
  const rnd = (n) => {
    x ^= x << 13; x >>>= 0; x ^= x >>> 17; x ^= x << 5; x >>>= 0;
    return x % n;
  };
  const valid = [baseMint(), baseMint({ freeze: 1 }), mint2022([[X.MetadataPointer, Buffer.alloc(64)], [X.TransferFeeConfig, Buffer.alloc(108)]]), mint2022([[X.DefaultAccountState, Buffer.from([1])]])];
  const check = (r, label) => {
    assert.equal(typeof r?.ok, 'boolean', label);
    assert.equal(typeof r?.reason, 'string', label);
    if (r.ok) assert.equal(r.reason, 'OK', label);
  };
  let accepted = 0;
  for (let i = 0; i < 4_000; i += 1) {
    let data;
    if (i % 2) {
      data = Buffer.alloc(rnd(400));
      for (let j = 0; j < data.length; j += 1) data[j] = rnd(4) === 0 ? rnd(256) : 0;
      if (data.length > 165 && rnd(2)) data[165] = 1;
    } else {
      data = Buffer.from(valid[rnd(valid.length)]);
      for (let k = rnd(4); k >= 0; k -= 1) if (data.length) data[rnd(data.length)] = rnd(256);
      if (rnd(3) === 0) data = data.subarray(0, rnd(data.length + 1));
      if (rnd(3) === 0) data = Buffer.concat([data, Buffer.from([rnd(256), rnd(256), rnd(256)].slice(0, rnd(4)))]);
    }
    const label = `case ${i} len ${data.length}`;
    check(token2022MintPolicy(data), label);
    check(mintFreezeAuthorityPolicy(data), label);
    for (const program of [SPL, T22]) {
      const r = memeMintBuyPolicy(data, { tokenProgram: program, maxTransferFeeBps: BigInt(rnd(3) * 100) });
      check(r, `${label} ${program}`);
      if (r.ok) {
        accepted += 1;
        assert.equal(data.readUInt32LE(46), 0, `${label}: an accepted mint never has a freeze authority`);
      }
    }
  }
  assert.ok(accepted > 0, 'the fuzz reaches accepting inputs too');
});

// -----------------------------------------------------------------------------
// Freeze authority: armed runtime (buys refused, sells untouched)
// -----------------------------------------------------------------------------

test('armed: a set freeze authority skips the BUY before any quote or bundle, for SPL Token and Token-2022', async (t) => {
  const net = memeNetwork({ tipFloorSol: '0.00001' });
  const quotes = [];
  const live = await runtime(t, net, { swapProvider: { quote: async (q) => { quotes.push(q); throw new Error('stop after the mint check'); }, swapInstructions: async () => assert.fail('never') } });
  const cases = [
    ['frozen-spl', SPL, baseMint({ freeze: 1 }), 'MINT_FREEZE_AUTHORITY_SET'],
    ['frozen-2022-base', T22, baseMint({ freeze: 1 }), 'MINT_FREEZE_AUTHORITY_SET'],
    ['frozen-2022-ext', T22, mint2022([[X.MetadataPointer, Buffer.alloc(64)]], { freeze: 1 }), 'MINT_FREEZE_AUTHORITY_SET'],
    ['bad-tag-spl', SPL, baseMint({ freeze: 7 }), 'MINT_FREEZE_AUTHORITY_INVALID'],
    ['short-spl', SPL, Buffer.alloc(60), 'MINT_DATA_MALFORMED'],
    ['long-spl', SPL, Buffer.alloc(83), 'MINT_DATA_MALFORMED'],
    ['empty-2022', T22, Buffer.alloc(0), 'MINT_DATA_MALFORMED'],
    ['short-2022', T22, baseMint({ freeze: 1 }).subarray(0, 48), 'MINT_DATA_MALFORMED'],
  ];
  for (const [seed, owner, data, reason] of cases) {
    const mint = pubkeyFor(`w62-freeze-${seed}`);
    net.setAccount(mint, { lamports: 1_461_600n, owner, data });
    await live.onRecords([entry(mint, seed)]);
    assert.equal(live.statusFields().live.stats.skipped[reason] > 0, true, `${seed} -> ${reason}`);
  }
  const { skipped } = live.statusFields().live.stats;
  assert.equal(skipped.MINT_FREEZE_AUTHORITY_SET, 3);
  assert.equal(skipped.MINT_FREEZE_AUTHORITY_INVALID, 1);
  assert.equal(skipped.MINT_DATA_MALFORMED, 4);
  assert.equal(skipped.PROCESS_ERROR, undefined, 'nothing thrown into the loop');
  assert.equal(quotes.length, 0, 'no refused mint reaches a quote');
  assert.equal(net.calls.sentBundles.length, 0);
  assert.equal(live.ledger.list().length, 0);
});

test('armed: an unset freeze authority passes the mint check for both programs (reaches the quote)', async (t) => {
  const net = memeNetwork({ tipFloorSol: '0.00001' });
  const quotes = [];
  const live = await runtime(t, net, { swapProvider: { quote: async (q) => { quotes.push(q.outputMint); throw new Error('stop after the mint check'); }, swapInstructions: async () => assert.fail('never') } });
  const ok = [
    ['open-spl', SPL, baseMint()],
    ['open-2022-base', T22, baseMint()],
    ['open-2022-ext', T22, mint2022([[X.MetadataPointer, Buffer.alloc(64)], [X.TokenMetadata, Buffer.alloc(40)]])],
  ];
  for (const [seed, owner, data] of ok) {
    const mint = pubkeyFor(`w62-freeze-${seed}`);
    net.setAccount(mint, { lamports: 1_461_600n, owner, data });
    await live.onRecords([entry(mint, seed)]);
  }
  assert.deepEqual(quotes, ok.map(([seed]) => pubkeyFor(`w62-freeze-${seed}`)));
  assert.equal(Object.keys(live.statusFields().live.stats.skipped).filter((k) => k.startsWith('MINT_')).length, 0);
});

test('armed: SELLS never run the mint check - a mint that later shows a freeze authority or garbage data still exits', async (t) => {
  for (const [label, data] of [['freeze-set', baseMint({ freeze: 1 })], ['truncated', Buffer.alloc(10)]]) {
    const net = memeNetwork({ tipFloorSol: null });
    const live = await runtime(t, net);
    await openPosition(net, live);
    net.setAccount(MINT, { lamports: 1_461_600n, owner: S.SPL_TOKEN_PROGRAM_ID, data });
    const mintReadsBefore = net.calls.rpc.filter((c) => c.method === 'getMultipleAccounts' && c.params[0]?.includes(MINT)).length;
    await live.onRecords([exitAll]);
    assert.equal(net.calls.sentBundles.length, 2, `${label}: the exit went out`);
    assert.equal(sentTx(net, 1).sell, true);
    assert.equal(live.ledger.list()[0].status, 'PENDING_EXIT', label);
    const mintReadsAfter = net.calls.rpc.filter((c) => c.method === 'getMultipleAccounts' && c.params[0]?.includes(MINT)).length;
    assert.equal(mintReadsAfter, mintReadsBefore, `${label}: the exit never read the mint account`);
    assert.equal(live.statusFields().live.stats.skipped.PROCESS_ERROR, undefined);
    live.release();
  }
});
