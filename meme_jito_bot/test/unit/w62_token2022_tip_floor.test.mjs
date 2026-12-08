/**
 * W62 C4 / C8 (Lane B) regression tests for meme_jito_bot's armed executor. Each fails on the pre-W62 code:
 *   C4  any Token-2022 mint was bought with only its owner program checked (PermanentDelegate, TransferHook, frozen default
 *       state, transfer fees, ... all accepted);
 *   C8  with no live Jito tip floor known, every snipe tipped the 0.02 SOL cap.
 * Throwaway seeds and the in-memory fake Solana network only; nothing leaves the process.
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

import {
  DEFAULT_MAX_TRANSFER_FEE_BPS,
  STATIC_TIP_FLOOR_P50_LAMPORTS,
  TOKEN_2022_EXTENSION as X,
  createMemeLiveRuntime,
  token2022MintPolicy,
} from '../../meme_live_executor.mjs';
import { stampDecisions } from './w67_live_risk_helpers.mjs';
import { calibrateTip } from '../../meme_rpc_jito.mjs';
import * as S from '../../../sol_jito_bot/sol_live_tx_signer.mjs';
import { FAKE_BLOCK_ENGINE_URL, FAKE_FALLBACK_RPC_URL, FAKE_RPC_URL, createFakeSolanaNetwork, pubkeyFor, seedFor } from '../../../sol_jito_bot/test/helpers/fake_solana_network.mjs';

const SIGNER = S.solanaSignerFromSeed(seedFor('w62-meme-operator'));

/** Token-2022 mint data: 82-byte base, zero padding to 165, AccountType = Mint, then TLV entries [type, value]. */
function mint2022(entries = []) {
  const parts = [Buffer.alloc(165), Buffer.from([1])];
  parts[0][45] = 1; // is_initialized
  for (const [type, value] of entries) {
    const head = Buffer.alloc(4);
    head.writeUInt16LE(type, 0);
    head.writeUInt16LE(value.length, 2);
    parts.push(head, value);
  }
  return Buffer.concat(parts);
}
function transferFee(olderBps, newerBps) {
  const v = Buffer.alloc(108);
  v.writeUInt16LE(olderBps, 72 + 16);
  v.writeUInt16LE(newerBps, 90 + 16);
  return v;
}
const confidential = (autoApprove) => {
  const v = Buffer.alloc(65);
  v[32] = autoApprove ? 1 : 0;
  return v;
};
const policy = (data, opts) => token2022MintPolicy(data, opts);

test('C4: plain Token-2022, metadata / group pointers and a close authority stay tradable', () => {
  assert.deepEqual(policy(Buffer.alloc(82)), { ok: true, reason: 'OK', extensions: [] });
  const meta = policy(mint2022([[X.MetadataPointer, Buffer.alloc(64)], [X.TokenMetadata, Buffer.alloc(120)], [X.MintCloseAuthority, Buffer.alloc(32)]]));
  assert.equal(meta.ok, true, meta.reason);
  assert.deepEqual(meta.extensions, ['MetadataPointer', 'TokenMetadata', 'MintCloseAuthority']);
  assert.equal(policy(mint2022([[X.GroupMemberPointer, Buffer.alloc(64)], [X.TokenGroupMember, Buffer.alloc(72)]])).ok, true);
  // trailing zero padding (an Uninitialized entry) ends the list
  assert.equal(policy(Buffer.concat([mint2022([[X.MetadataPointer, Buffer.alloc(64)]]), Buffer.alloc(8)])).ok, true);
});

test('C4: claw-back, block, freeze, hook and UI-scaling extensions are refused by name', () => {
  for (const [name, value] of [
    ['PermanentDelegate', Buffer.alloc(32)], ['TransferHook', Buffer.alloc(64)], ['NonTransferable', Buffer.alloc(0)],
    ['Pausable', Buffer.alloc(33)], ['ConfidentialMintBurn', Buffer.alloc(64)], ['InterestBearingConfig', Buffer.alloc(52)],
    ['ScaledUiAmount', Buffer.alloc(56)], ['ConfidentialTransferFeeConfig', Buffer.alloc(129)],
  ]) {
    const r = policy(mint2022([[X.MetadataPointer, Buffer.alloc(64)], [X[name], value]]));
    assert.equal(r.ok, false, name);
    assert.equal(r.reason, `MINT_EXTENSION_REFUSED:${name}`);
  }
  assert.equal(policy(mint2022([[X.DefaultAccountState, Buffer.from([2])]])).reason, 'MINT_DEFAULT_ACCOUNT_STATE_FROZEN');
  assert.equal(policy(mint2022([[X.DefaultAccountState, Buffer.from([0])]])).reason, 'MINT_DEFAULT_ACCOUNT_STATE_INVALID');
  assert.equal(policy(mint2022([[X.DefaultAccountState, Buffer.from([1])]])).ok, true, 'Initialized default state is fine');
  assert.equal(policy(mint2022([[X.ConfidentialTransferMint, confidential(false)]])).reason, 'MINT_CONFIDENTIAL_TRANSFER_APPROVAL_REQUIRED');
  assert.equal(policy(mint2022([[X.ConfidentialTransferMint, confidential(true)]])).ok, true, 'auto-approve keeps plain transfers open');
});

test('C4: TransferFeeConfig is capped (default 0 bps) on the higher of the older and newer fee', () => {
  assert.equal(DEFAULT_MAX_TRANSFER_FEE_BPS, 0n);
  assert.equal(policy(mint2022([[X.TransferFeeConfig, transferFee(0, 0)]])).ok, true);
  assert.equal(policy(mint2022([[X.TransferFeeConfig, transferFee(0, 50)]])).reason, 'MINT_TRANSFER_FEE_ABOVE_CAP:50', 'a scheduled raise counts');
  assert.equal(policy(mint2022([[X.TransferFeeConfig, transferFee(300, 0)]]), { maxTransferFeeBps: 100n }).reason, 'MINT_TRANSFER_FEE_ABOVE_CAP:300');
  assert.equal(policy(mint2022([[X.TransferFeeConfig, transferFee(100, 100)]]), { maxTransferFeeBps: 100n }).ok, true);
});

test('C4: unknown, duplicate and malformed extension data fail closed (unknown names its type id)', () => {
  assert.equal(policy(mint2022([[999, Buffer.alloc(4)]])).reason, 'MINT_EXTENSION_UNKNOWN:999');
  assert.equal(policy(mint2022([[X.TransferFeeAmount ?? 2, Buffer.alloc(8)]])).reason, 'MINT_EXTENSION_UNKNOWN:2', 'an account-only extension on a mint');
  assert.equal(policy(mint2022([[X.MetadataPointer, Buffer.alloc(64)], [X.MetadataPointer, Buffer.alloc(64)]])).reason, 'MINT_EXTENSION_MALFORMED');
  const truncated = mint2022([[X.MetadataPointer, Buffer.alloc(64)]]).subarray(0, 166 + 4 + 10);
  assert.equal(policy(truncated).reason, 'MINT_EXTENSION_MALFORMED');
  const dirty = mint2022([[X.MetadataPointer, Buffer.alloc(64)]]);
  dirty[100] = 7;
  assert.equal(policy(dirty).reason, 'MINT_DATA_MALFORMED', 'non-zero padding between the base mint and the type byte');
  const account = mint2022();
  account[165] = 2;
  assert.equal(policy(account).reason, 'MINT_DATA_MALFORMED', 'AccountType must be Mint');
  assert.equal(policy(Buffer.alloc(40)).reason, 'MINT_DATA_MALFORMED');
  assert.equal(policy(mint2022([[X.TransferFeeConfig, Buffer.alloc(100)]])).reason, 'MINT_EXTENSION_MALFORMED');
});

async function runtime(t, net) {
  const stateDir = mkdtempSync(join(tmpdir(), 'apex-w62-meme-c4-'));
  t.after(() => rmSync(stateDir, { recursive: true, force: true }));
  const rt = await createMemeLiveRuntime({
    env: { MEME_JITO_LIVE_ARMED: '1', MEME_JITO_RPC_URLS: `${FAKE_RPC_URL},${FAKE_FALLBACK_RPC_URL}`, MEME_JITO_BLOCK_ENGINE_URLS: FAKE_BLOCK_ENGINE_URL },
    stateDir,
    limits: { maxConcurrent: 3, maxTipLamports: 20_000_000n },
    fetchImpl: net.fetch,
    signerLockDir: join(stateDir, 'locks'),
    haltPaths: [],
    keyLoader: () => SIGNER,
    swapProvider: { quote: async () => assert.fail('a refused mint never reaches a quote'), swapInstructions: async () => assert.fail('never') },
  });
  t.after(() => rt.release());
  return stampDecisions(rt);
}

test('C4: armed, a Token-2022 PermanentDelegate mint is skipped before any quote or bundle', async (t) => {
  const net = createFakeSolanaNetwork({ tipFloorSol: '0.00001' });
  net.setAccount(SIGNER.publicKey, { lamports: 5_000_000_000n });
  const mint = pubkeyFor('w62-permanent-delegate-mint');
  net.setAccount(mint, { lamports: 1_461_600n, owner: S.SPL_TOKEN_2022_PROGRAM_ID, data: mint2022([[X.PermanentDelegate, Buffer.alloc(32, 9)]]) });
  const live = await runtime(t, net);
  await live.onRecords([{ market: { chain: 'solana', venue: 'pump.fun', asset: mint }, actions: [{ kind: 'entry_intent', strategy: 'M2', budgetLamports: 200_000_000n, triggerRef: 'w62-c4' }] }]);
  assert.equal(net.calls.sentBundles.length, 0);
  assert.equal(live.statusFields().live.stats.skipped['MINT_EXTENSION_REFUSED:PermanentDelegate'], 1);
  assert.equal(live.ledger.list().length, 0, 'nothing journaled for a refused mint');
});

test('C8: with no live tip floor the tip is calibrateTip(static P50), never the 0.02 SOL cap', async (t) => {
  assert.equal(STATIC_TIP_FLOOR_P50_LAMPORTS, 10_000n);
  const net = createFakeSolanaNetwork({ tipFloorSol: null }); // the tip-floor endpoint answers 503
  net.setAccount(SIGNER.publicKey, { lamports: 5_000_000_000n });
  const mint = pubkeyFor('w62-c8-mint');
  net.setAccount(mint, { lamports: 1_461_600n, owner: S.SPL_TOKEN_2022_PROGRAM_ID, data: mint2022([[X.NonTransferable, Buffer.alloc(0)]]) });
  const live = await runtime(t, net);
  const want = calibrateTip(STATIC_TIP_FLOOR_P50_LAMPORTS, { maxTipLamports: 20_000_000n }).tipLamports;
  assert.equal(want, 11_500n);
  assert.equal(live.statusFields().live.currentTipLamports, want.toString());
  // an entry attempt reads the (failing) live floor first: still the static P50, not the cap
  await live.onRecords([{ market: { chain: 'solana', venue: 'pump.fun', asset: mint }, actions: [{ kind: 'entry_intent', strategy: 'M2', budgetLamports: 200_000_000n, triggerRef: 'w62-c8' }] }]);
  assert.ok(net.calls.tipFloor >= 1, 'the live floor was tried');
  assert.equal(live.statusFields().live.tipFloorLamports, null);
  assert.equal(live.statusFields().live.currentTipLamports, '11500');
});
