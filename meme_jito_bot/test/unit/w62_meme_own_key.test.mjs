/**
 * W62 B2 (Lane B): meme_jito_bot signs only with its OWN key (MEME_JITO_PRIVATE_KEY / MEME_JITO_PRIVATE_KEY_FILE). Before W62
 * it read sol_jito_bot's APEX_SOL_PRIVATE_KEY, so the meme sniper (third-party swap API, Token-2022 mints) held the arb
 * bot's hot key. Throwaway seeds only; the armed runtime is refused before any network call (fetch throws if reached).
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

import { MEME_KEY_ENV, MEME_KEY_FILE_ENV, SOL_JITO_KEY_VARS, createMemeLiveRuntime, loadMemeKeypair } from '../../meme_live_executor.mjs';
import * as S from '../../../sol_jito_bot/sol_live_tx_signer.mjs';

const keyText = (label) => {
  const seed = crypto.createHash('sha256').update(`apex-w62-meme-own-key:${label}`).digest();
  return { text: JSON.stringify([...seed, ...S.solanaSignerFromSeed(seed).publicKeyBytes]), pub: S.solanaSignerFromSeed(seed).publicKey };
};
const MEME = keyText('meme');
const SOL = keyText('sol-jito');

test('B2: the meme loader reads only MEME_JITO_PRIVATE_KEY[_FILE]', () => {
  assert.equal(MEME_KEY_ENV, 'MEME_JITO_PRIVATE_KEY');
  assert.equal(MEME_KEY_FILE_ENV, 'MEME_JITO_PRIVATE_KEY_FILE');
  assert.deepEqual([...SOL_JITO_KEY_VARS], ['APEX_SOL_PRIVATE_KEY', 'APEX_SOL_KEYPAIR_FILE']);
  assert.equal(loadMemeKeypair({ env: { MEME_JITO_PRIVATE_KEY: MEME.text } }).publicKey, MEME.pub);
  // its own key wins; sol_jito_bot's key is never read even when present
  assert.equal(loadMemeKeypair({ env: { MEME_JITO_PRIVATE_KEY: MEME.text, APEX_SOL_PRIVATE_KEY: SOL.text } }).publicKey, MEME.pub);
  assert.throws(() => loadMemeKeypair({ env: {} }), (e) => e.code === 'KEY_MISSING' && /MEME_JITO_PRIVATE_KEY/.test(e.message));
});

test('B2: sol_jito_bot\'s APEX_SOL_* key is refused as SHARED_KEY_REFUSED (never silently used)', () => {
  for (const [name, value] of [['APEX_SOL_PRIVATE_KEY', SOL.text], ['APEX_SOL_KEYPAIR_FILE', '/secure/apex/sol_jito_operator.json']]) {
    assert.throws(
      () => loadMemeKeypair({ env: { [name]: value } }),
      (e) => e.code === 'SHARED_KEY_REFUSED' && e.message.includes(name) && !e.message.includes(SOL.text.slice(1, 20)),
      name,
    );
  }
});

test('B2: the armed runtime refuses sol_jito_bot\'s key before any lock or network call', async () => {
  const stateDir = mkdtempSync(join(tmpdir(), 'apex-w62-meme-'));
  const fetchImpl = () => {
    throw new Error('no network call may happen before the key check');
  };
  try {
    await assert.rejects(
      createMemeLiveRuntime({
        env: {
          MEME_JITO_LIVE_ARMED: '1',
          APEX_SOL_PRIVATE_KEY: SOL.text,
          MEME_JITO_RPC_URLS: 'https://rpc.fake-solana.test/',
          MEME_JITO_BLOCK_ENGINE_URLS: 'https://block-engine.fake-jito.test/api/v1/bundles',
          MEME_JITO_SWAP_API_URL: 'https://swap.fake-jup.test/v6',
        },
        stateDir,
        limits: {},
        fetchImpl,
        signerLockDir: join(stateDir, 'locks'),
      }),
      (e) => e.code === 'ARMED_PREFLIGHT_REFUSED' && e.problems.some((p) => p === 'KEYPAIR_REFUSED (SHARED_KEY_REFUSED): set MEME_JITO_PRIVATE_KEY_FILE'),
    );
  } finally {
    rmSync(stateDir, { recursive: true, force: true });
  }
});
