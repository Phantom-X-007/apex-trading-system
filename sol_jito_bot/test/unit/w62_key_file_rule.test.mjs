/**
 * W62 B5 (Lane B): sol_jito_bot's key-file rule (shared with meme_jito_bot through loadSolanaKeypair). Before W62 the file
 * was statSync'd (a symlink was followed) and only the mode was checked; now lstat refuses a symlink, the POSIX owner must
 * be this process, mode & 0o077 must be 0, and the descriptor is fstat'd after an O_NOFOLLOW open. Windows skips the
 * owner/mode rule and the error text says so. Throwaway seeds only; no network, no real key file.
 */
import test from "node:test";
import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import * as S from "../../sol_live_tx_signer.mjs";

const seed = crypto.createHash("sha256").update("apex-w62-b5-sol-key-file").digest();
const SIGNER = S.solanaSignerFromSeed(seed);
const KEY_TEXT = JSON.stringify([...seed, ...SIGNER.publicKeyBytes]);
const env = { APEX_SOL_KEYPAIR_FILE: "/secure/apex/sol.json" };

/** A fake fs whose lstat / fstat report `stat`, so the POSIX owner/mode rule runs on any host. */
function fakeFs(stat = {}, { fstat = stat } = {}) {
  const st = (x) => ({ isFile: () => true, isSymbolicLink: () => false, size: KEY_TEXT.length, dev: 5, ino: 6, uid: 1000, mode: 0o100600, ...x });
  return { lstatSync: () => st(stat), openSync: () => 9, fstatSync: () => st(fstat), readFileSync: () => KEY_TEXT, closeSync: () => {} };
}
const load = (stat, opts = {}) => S.loadSolanaKeypair({ env, fsImpl: fakeFs(stat, opts), platform: "linux", uid: 1000 });

test("B5: 0600 + owned by this process loads; symlink, foreign owner, open mode, swap and oversize are refused", () => {
  assert.equal(load({}).publicKey, SIGNER.publicKey);
  assert.throws(() => load({ isSymbolicLink: () => true }), (e) => e.code === "KEY_FILE_SYMLINK");
  assert.throws(() => S.loadSolanaKeypair({ env, fsImpl: fakeFs({ isSymbolicLink: () => true }), platform: "win32" }), (e) => e.code === "KEY_FILE_SYMLINK", "on Windows too");
  assert.throws(() => load({ uid: 0 }), (e) => e.code === "KEY_FILE_OWNER_MISMATCH");
  assert.throws(() => S.loadSolanaKeypair({ env, fsImpl: fakeFs(), platform: "linux", uid: null }), (e) => e.code === "KEY_FILE_OWNER_MISMATCH");
  for (const mode of [0o100640, 0o100604, 0o100644, 0o100610]) assert.throws(() => load({ mode }), (e) => e.code === "KEY_FILE_PERMISSIONS_TOO_OPEN");
  assert.throws(() => load({}, { fstat: { ino: 7 } }), (e) => e.code === "KEY_FILE_CHANGED");
  assert.throws(() => load({ size: 4097 }), (e) => e.code === "KEY_FILE_INVALID");
});

test("B5: Windows skips the owner/mode rule and every refusal says so; contents are never echoed", () => {
  assert.equal(S.loadSolanaKeypair({ env, fsImpl: fakeFs({ mode: 0o100644, uid: 0 }), platform: "win32", uid: null }).publicKey, SIGNER.publicKey);
  assert.match(S.KEY_FILE_RULE, /on Windows the owner\/mode rule is skipped/);
  let msg = "";
  try {
    load({ mode: 0o100644 });
  } catch (e) {
    msg = e.message;
  }
  assert.match(msg, /APEX_SOL_KEYPAIR_FILE/);
  assert.match(msg, /on Windows the owner\/mode rule is skipped/);
  assert.ok(!msg.includes(KEY_TEXT.slice(1, 20)));
});

test("B5: a real symlink is never followed (skipped where symlinks need privileges)", (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "apex-w62-sol-"));
  try {
    const real = path.join(dir, "id.json");
    fs.writeFileSync(real, KEY_TEXT, { mode: 0o600 });
    assert.equal(S.loadSolanaKeypair({ env: { APEX_SOL_KEYPAIR_FILE: real } }).publicKey, SIGNER.publicKey, "a real 0600 file of this user loads");
    const link = path.join(dir, "link.json");
    try {
      fs.symlinkSync(real, link);
    } catch {
      t.skip("symlinks need privileges on this host");
      return;
    }
    assert.throws(() => S.loadSolanaKeypair({ env: { APEX_SOL_KEYPAIR_FILE: link } }), (e) => e.code === "KEY_FILE_SYMLINK");
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("the loader takes a bot's own variable names (meme_jito_bot passes MEME_JITO_*); defaults stay sol_jito_bot's", () => {
  const names = { keyEnv: "MEME_JITO_PRIVATE_KEY", keyFileEnv: "MEME_JITO_PRIVATE_KEY_FILE" };
  assert.equal(S.loadSolanaKeypair({ env: { MEME_JITO_PRIVATE_KEY: KEY_TEXT }, ...names }).publicKey, SIGNER.publicKey);
  assert.throws(() => S.loadSolanaKeypair({ env: { APEX_SOL_PRIVATE_KEY: KEY_TEXT }, ...names }), (e) => e.code === "KEY_MISSING" && /MEME_JITO_PRIVATE_KEY/.test(e.message));
  assert.equal(S.loadSolanaKeypair({ env: { APEX_SOL_PRIVATE_KEY: KEY_TEXT } }).publicKey, SIGNER.publicKey);
});
