/**
 * W62 B5 (Lane B): sui_mev_bot's key-file rule, unified with the EVM and Solana signers. Before W62 the file was lstat'd
 * (a symlink failed isFile) but neither its owner nor its mode was checked and the read followed the path again. Now: lstat
 * (symlink refused), small regular file, POSIX owner == this process and mode & 0o077 == 0, then an O_NOFOLLOW open whose
 * fstat must match. Windows skips the owner/mode rule and the error text says so. Throwaway seed only.
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import { Buffer } from 'node:buffer';
import { mkdtempSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

import { SUI_KEY_FILE_RULE, createSuiEd25519Keypair, loadSuiKeypairFromEnv } from '../../sui_ed25519_signer.mjs';

const SEED_HEX = Buffer.alloc(32, 0x5e).toString('hex');
const ADDRESS = createSuiEd25519Keypair(Buffer.alloc(32, 0x5e)).address;
const env = { APEX_SUI_PRIVATE_KEY_FILE: '/secure/sui.key' };

/** Injected fs whose lstat / fstat report `stat`, so the POSIX rule runs on any host. */
function deps(stat = {}, { fstat = stat, platform = 'linux', uid = 1000 } = {}) {
  const st = (x) => ({ isFile: () => true, isSymbolicLink: () => false, size: 65, dev: 3, ino: 4, uid: 1000, mode: 0o100600, ...x });
  return { lstat: () => st(stat), open: () => 11, fstat: () => st(fstat), readFile: () => Buffer.from(`${SEED_HEX}\n`), close: () => {}, platform, uid };
}
const load = (stat, opts) => loadSuiKeypairFromEnv(env, deps(stat, opts));

test('B5: 0600 + owned by this process loads; symlink, foreign owner, open mode and a swap are refused', () => {
  assert.equal(load({}).address, ADDRESS);
  assert.throws(() => load({ isSymbolicLink: () => true, isFile: () => false }), /SUI_KEY_FILE_SYMLINK/);
  assert.throws(() => load({ isSymbolicLink: () => true }, { platform: 'win32', uid: null }), /SUI_KEY_FILE_SYMLINK/, 'on Windows too');
  assert.throws(() => load({ uid: 0 }), /SUI_KEY_FILE_OWNER_MISMATCH/);
  assert.throws(() => load({}, { uid: null }), /SUI_KEY_FILE_OWNER_MISMATCH/);
  for (const mode of [0o100640, 0o100604, 0o100644, 0o100620]) assert.throws(() => load({ mode }), /SUI_KEY_FILE_PERMISSIONS_TOO_OPEN/);
  assert.throws(() => load({}, { fstat: { ino: 99 } }), /SUI_KEY_FILE_CHANGED/);
});

test('B5: Windows skips the owner/mode rule and the error text says so; the secret is never echoed', () => {
  assert.equal(load({ mode: 0o100644, uid: 0 }, { platform: 'win32', uid: null }).address, ADDRESS);
  assert.match(SUI_KEY_FILE_RULE, /on Windows the owner\/mode rule is skipped/);
  let msg = '';
  try {
    load({ mode: 0o100644 });
  } catch (err) {
    msg = err.message;
  }
  assert.match(msg, /mode & 0o077 == 0/);
  assert.match(msg, /on Windows the owner\/mode rule is skipped/);
  assert.ok(!msg.includes(SEED_HEX.slice(0, 16)));
});

test('B5: a real 0600 file of this user loads; a real symlink is refused (skipped where symlinks need privileges)', (t) => {
  const dir = mkdtempSync(join(tmpdir(), 'apex-w62-sui-'));
  try {
    const real = join(dir, 'operator.key');
    writeFileSync(real, `${SEED_HEX}\n`, { mode: 0o600 });
    assert.equal(loadSuiKeypairFromEnv({ APEX_SUI_PRIVATE_KEY_FILE: real }).address, ADDRESS);
    const link = join(dir, 'link.key');
    try {
      symlinkSync(real, link);
    } catch {
      t.skip('symlinks need privileges on this host');
      return;
    }
    assert.throws(() => loadSuiKeypairFromEnv({ APEX_SUI_PRIVATE_KEY_FILE: link }), /SUI_KEY_FILE_SYMLINK/);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
