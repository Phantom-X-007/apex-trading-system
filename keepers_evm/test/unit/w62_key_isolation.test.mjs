/**
 * W62 B2 / B4 / B5 (Lane B) regression tests for the shared EVM live signer (keepers_evm, evm_hidden_edges_bot,
 * univ4_fluid_bot, oracle_rebase_bot, stablecoin_depeg_bot). Each test fails on the pre-W62 code:
 *   B2  an armed bot fell back to the shared APEX_EVM_OPERATOR_PRIVATE_KEY[_FILE] (every bot held one funds key);
 *   B4  with no relay auth key, X-Flashbots-Signature was signed with the FUNDS key;
 *   B5  key files were statSync'd (a symlink was followed) with no owner / mode check.
 * Throwaway keys only (derived at runtime by live_harness.testKey); nothing here touches a network or a real key file.
 */
import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";

import * as S from "../../evm_live_signer.mjs";
import { keeperLiveSpec } from "../../keeper_live_plans.mjs";
import { armedEnv, createMockEvm, relayAuthKeyFileFor, tempDir, testKey, writeKeyFile } from "./live_harness.mjs";

const spec = keeperLiveSpec({});
const POSIX = process.platform !== "win32";

test("B2: an armed bot never uses the shared APEX_EVM_OPERATOR_PRIVATE_KEY[_FILE]; it needs its own <PREFIX>_PRIVATE_KEY_FILE", () => {
  assert.deepEqual(S.keySourceCandidates("KEEPER"), ["KEEPER_PRIVATE_KEY_FILE", "KEEPER_PRIVATE_KEY"]);
  for (const shared of S.SHARED_OPERATOR_KEY_VARS) {
    const env = { ...armedEnv("KEEPER", { keyFile: "/k" }), KEEPER_PRIVATE_KEY_FILE: "", [shared]: shared.endsWith("_FILE") ? "/shared.key" : testKey("shared") };
    const parsed = S.loadEvmLiveConfig(env, spec);
    assert.equal(parsed.ok, false, shared);
    assert.equal(parsed.config.keySource, null, `${shared} is not a key source`);
    assert.ok(parsed.problems.some((p) => p.startsWith(`SHARED_KEY_REFUSED: ${shared}`)), parsed.problems.join("; "));
    assert.throws(() => S.resolveLiveArming(env, spec), /LIVE_ARMED_REFUSED.*SHARED_KEY_REFUSED/);
  }
  // the bot's own key wins and the shared one is ignored entirely
  const own = S.loadEvmLiveConfig({ ...armedEnv("KEEPER", { keyFile: "/k" }), APEX_EVM_OPERATOR_PRIVATE_KEY_FILE: "/shared.key" }, spec);
  assert.equal(own.ok, true, own.problems.join("; "));
  assert.deepEqual(own.config.keySource, { name: "KEEPER_PRIVATE_KEY_FILE", kind: "file" });
  // disarmed: unchanged (no key needed, no refusal beyond NOT_ARMED)
  assert.deepEqual(S.loadEvmLiveConfig({ KEEPER_LIVE_ARMED: "0", APEX_EVM_OPERATOR_PRIVATE_KEY: testKey("shared") }, spec).problems, ["NOT_ARMED"]);
  assert.deepEqual(S.resolveLiveArming({ KEEPER_LIVE_ARMED: "0" }, spec), { armed: false, config: null });
});

test("B4: relays mode needs a dedicated <PREFIX>_RELAY_AUTH_KEY (config); the shared relay auth key is refused too", () => {
  assert.deepEqual(S.relayAuthKeyCandidates("KEEPER"), ["KEEPER_RELAY_AUTH_KEY_FILE", "KEEPER_RELAY_AUTH_KEY"]);
  const none = S.loadEvmLiveConfig(armedEnv("KEEPER", { keyFile: "/k", relayAuthKeyFile: null }), spec);
  assert.equal(none.ok, false);
  assert.ok(none.problems.some((p) => /^NO_RELAY_AUTH_KEY: relays mode needs KEEPER_RELAY_AUTH_KEY_FILE/.test(p)), none.problems.join("; "));
  const shared = S.loadEvmLiveConfig({ ...armedEnv("KEEPER", { keyFile: "/k", relayAuthKeyFile: null }), APEX_EVM_RELAY_AUTH_KEY_FILE: "/r" }, spec);
  assert.ok(shared.problems.some((p) => p.startsWith("SHARED_KEY_REFUSED: APEX_EVM_RELAY_AUTH_KEY_FILE")), shared.problems.join("; "));
  // sequencer / public chains sign no relay request: no relay auth key is required there
  const seq = S.loadEvmLiveConfig({
    ...armedEnv("KEEPER", { keyFile: "/k", chainId: 8453, relayAuthKeyFile: null }), KEEPER_SUBMIT_MODE_8453: "sequencer", KEEPER_SEQUENCER_URLS_8453: "https://seq.live.invalid",
  }, spec);
  assert.ok(!seq.problems.some((p) => /RELAY_AUTH/.test(p)), seq.problems.join("; "));
});

test("B4: a session never signs X-Flashbots-Signature with the funds key (missing auth key or auth key == funds key -> refused)", async () => {
  const dir = tempDir();
  try {
    const mock = createMockEvm();
    const keyFile = writeKeyFile(dir);
    const env = armedEnv("KEEPER", { keyFile });
    const config = S.resolveLiveArming(env, spec).config;
    const deps = { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] };
    // the config check is bypassed (relay auth source dropped after parsing): the session itself still refuses
    await assert.rejects(
      S.openEvmLiveSession({ config: { ...config, relayAuthKeySource: null }, env, stateDir: path.join(dir, "s1"), deps }),
      (e) => e.code === "NO_RELAY_AUTH_KEY",
    );
    // the same key in both variables: refused before any lock or RPC
    fs.copyFileSync(keyFile, relayAuthKeyFileFor(keyFile));
    await assert.rejects(S.openEvmLiveSession({ config, env, stateDir: path.join(dir, "s2"), deps }), (e) => e.code === "RELAY_AUTH_IS_FUNDS_KEY");
    assert.equal(mock.state.relayLog.length, 0);
    assert.ok(!fs.existsSync(path.join(dir, "locks")) || fs.readdirSync(path.join(dir, "locks")).length === 0, "no signer lock was taken");
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("B5: a key-file symlink is refused (lstat; never followed)", (t) => {
  const dir = tempDir();
  try {
    const real = writeKeyFile(dir);
    const link = path.join(dir, "link.key");
    try {
      fs.symlinkSync(real, link);
    } catch {
      t.skip("symlinks need privileges on this host");
      return;
    }
    assert.throws(
      () => S.loadSignerFromSource({ KEEPER_PRIVATE_KEY_FILE: link }, { name: "KEEPER_PRIVATE_KEY_FILE", kind: "file" }),
      (e) => e.code === "KEY_FILE_SYMLINK" && /KEEPER_PRIVATE_KEY_FILE refused/.test(e.message) && !e.message.includes(testKey().slice(4, 20)),
    );
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

/** A fake fs whose lstat / fstat report `stat` (POSIX owner/mode rules are exercised on any host). */
function fakeFs(stat, { content = `${testKey()}\n`, fstat = stat } = {}) {
  const st = (x) => ({ isFile: () => true, isSymbolicLink: () => false, size: 67, dev: 1, ino: 2, uid: 1000, mode: 0o100600, ...x });
  return {
    lstatSync: () => st(stat),
    openSync: () => 7,
    fstatSync: () => st(fstat),
    readFileSync: () => content,
    closeSync: () => {},
  };
}

test("B5: POSIX owner must be this process and mode & 0o077 must be 0; Windows skips the rule and the error text says so", () => {
  const src = { name: "KEEPER_PRIVATE_KEY_FILE", kind: "file" };
  const env = { KEEPER_PRIVATE_KEY_FILE: "/secure/k" };
  const load = (stat, opts = {}) => S.loadSignerFromSource(env, src, { fsImpl: fakeFs(stat, opts), platform: "linux", uid: 1000 });
  assert.equal(load({}).address, S.createSigner(testKey()).address, "0600 + owner ok");
  for (const mode of [0o100640, 0o100604, 0o100660, 0o100644, 0o100700 | 0o010]) {
    assert.throws(() => load({ mode }), (e) => e.code === "KEY_FILE_PERMISSIONS_TOO_OPEN", mode.toString(8));
  }
  assert.throws(() => load({ uid: 0 }), (e) => e.code === "KEY_FILE_OWNER_MISMATCH");
  assert.throws(() => S.loadSignerFromSource(env, src, { fsImpl: fakeFs({}), platform: "linux", uid: null }), (e) => e.code === "KEY_FILE_OWNER_MISMATCH");
  assert.throws(() => load({ isSymbolicLink: () => true }), (e) => e.code === "KEY_FILE_SYMLINK", "lstat sees the link itself");
  assert.throws(() => S.loadSignerFromSource(env, src, { fsImpl: fakeFs({ isSymbolicLink: () => true }), platform: "win32" }), (e) => e.code === "KEY_FILE_SYMLINK", "on Windows too");
  assert.throws(() => load({ isFile: () => false }), (e) => e.code === "KEY_FILE_NOT_SMALL_REGULAR");
  assert.throws(() => load({ size: 4097 }), (e) => e.code === "KEY_FILE_NOT_SMALL_REGULAR");
  assert.throws(() => load({}, { fstat: { ino: 99 } }), (e) => e.code === "KEY_FILE_CHANGED", "swapped between lstat and open");
  // Windows: no POSIX owner/mode, so the rule is skipped (a 0644 file owned by someone else loads) and the help says so
  assert.equal(S.loadSignerFromSource(env, src, { fsImpl: fakeFs({ mode: 0o100644, uid: 0 }), platform: "win32", uid: null }).address, S.createSigner(testKey()).address);
  assert.match(S.KEY_FILE_RULE, /on Windows the owner\/mode rule is skipped/);
  try {
    load({ mode: 0o100644 });
  } catch (e) {
    assert.match(e.message, /mode & 0o077 == 0/);
    assert.match(e.message, /on Windows the owner\/mode rule is skipped/);
  }
});

test("B5: on this host a real 0600 key file owned by this user loads; a group-readable one is refused on POSIX", () => {
  const dir = tempDir();
  try {
    const f = writeKeyFile(dir);
    const src = { name: "KEEPER_PRIVATE_KEY_FILE", kind: "file" };
    assert.equal(S.loadSignerFromSource({ KEEPER_PRIVATE_KEY_FILE: f }, src).address, S.createSigner(testKey()).address);
    if (POSIX) {
      fs.chmodSync(f, 0o640);
      assert.throws(() => S.loadSignerFromSource({ KEEPER_PRIVATE_KEY_FILE: f }, src), (e) => e.code === "KEY_FILE_PERMISSIONS_TOO_OPEN");
    }
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
