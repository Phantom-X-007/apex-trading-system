/**
 * W69: KEEPER_PEGKEEPER_POOLS_FILE (resolveKeeperTargetFiles). The file is inlined into KEEPER_PEGKEEPER_POOLS_JSON
 * before anything reads the env, so the scan config and the live signer's call policy see the same rows; ambiguous or
 * malformed input is refused (main() exits 2 before any I/O). Offline, no keys.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import { loadRunnerConfig, main, resolveKeeperTargetFiles } from "../../keeper_runner.mjs";
import { POLICY_SELECTORS, buildEvmCallPolicy } from "../../evm_live_signer.mjs";

const ROWS = [
  { id: "pk-a", address: "0x1111111111111111111111111111111111111111", decimals: 18, rewardTokenPriceUsd: "1", lpTokenAddress: "0x2222222222222222222222222222222222222222" },
  { id: "pk-b", address: "0x3333333333333333333333333333333333333333", decimals: 18, rewardTokenPriceUsd: "1", lpTokenAddress: "0x4444444444444444444444444444444444444444" },
];
const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w69-pk-file-"));
const write = (name, text) => {
  const p = path.join(dir, name);
  fs.writeFileSync(p, text);
  return p;
};
const good = write("pools.json", JSON.stringify(ROWS, null, 2));

test("no file: the env object is returned untouched", () => {
  const env = { KEEPER_PEGKEEPER_POOLS_JSON: JSON.stringify(ROWS) };
  assert.equal(resolveKeeperTargetFiles(env), env);
  assert.equal(resolveKeeperTargetFiles({ KEEPER_PEGKEEPER_POOLS_FILE: "  " }).KEEPER_PEGKEEPER_POOLS_JSON, undefined);
});

test("a file is inlined into KEEPER_PEGKEEPER_POOLS_JSON, the input is not mutated, and resolving twice is a no-op", () => {
  for (const inline of [undefined, "", "[]", "  []  "]) {
    const env = { KEEPER_PEGKEEPER_POOLS_FILE: good, ...(inline === undefined ? {} : { KEEPER_PEGKEEPER_POOLS_JSON: inline }), OTHER: "x" };
    const before = JSON.stringify(env);
    const out = resolveKeeperTargetFiles(env);
    assert.equal(JSON.stringify(env), before, "input env not mutated");
    assert.deepEqual(JSON.parse(out.KEEPER_PEGKEEPER_POOLS_JSON), ROWS);
    assert.equal(out.KEEPER_PEGKEEPER_POOLS_FILE, undefined);
    assert.equal(out.OTHER, "x");
    assert.deepEqual(resolveKeeperTargetFiles(out), out);
  }
});

test("refused: a file plus a non-empty KEEPER_PEGKEEPER_POOLS_JSON, a missing file, invalid JSON, a non-array", () => {
  assert.throws(() => resolveKeeperTargetFiles({ KEEPER_PEGKEEPER_POOLS_FILE: good, KEEPER_PEGKEEPER_POOLS_JSON: JSON.stringify(ROWS) }), /both set/);
  assert.throws(() => resolveKeeperTargetFiles({ KEEPER_PEGKEEPER_POOLS_FILE: path.join(dir, "missing.json") }), /unreadable or not JSON/);
  assert.throws(() => resolveKeeperTargetFiles({ KEEPER_PEGKEEPER_POOLS_FILE: write("bad.json", "{not json") }), /unreadable or not JSON/);
  assert.throws(() => resolveKeeperTargetFiles({ KEEPER_PEGKEEPER_POOLS_FILE: write("obj.json", JSON.stringify({ rows: ROWS })) }), /JSON array/);
});

test("loadRunnerConfig (disarmed) scans the file's rows", () => {
  const config = loadRunnerConfig({ KEEPER_LIVE_ARMED: "0", KEEPER_STATE_DIR: dir, KEEPER_PEGKEEPER_POOLS_FILE: good });
  assert.deepEqual(config.pegKeeper.pools, ROWS);
  assert.throws(() => loadRunnerConfig({ KEEPER_LIVE_ARMED: "0", KEEPER_STATE_DIR: dir, KEEPER_PEGKEEPER_POOLS_FILE: good, KEEPER_PEGKEEPER_POOLS_JSON: JSON.stringify(ROWS) }), /both set/);
});

test("the signer's PegKeeperV2.update() allowlist reads the same rows as the scan", () => {
  const env = resolveKeeperTargetFiles({ KEEPER_PEGKEEPER_POOLS_FILE: good });
  const policy = buildEvmCallPolicy({ config: { prefix: "KEEPER", chains: new Map([[1, { chainId: 1 }]]) }, env });
  const updates = [...policy.rules.keys()].filter((k) => k.endsWith(`|${POLICY_SELECTORS.pegKeeperUpdate}`)).sort();
  assert.deepEqual(updates, ROWS.map((r) => `1|${r.address}|${POLICY_SELECTORS.pegKeeperUpdate}`).sort());
  // without the resolver the file would be invisible to the signer: main() and loadRunnerConfig always resolve first
  const unresolved = buildEvmCallPolicy({ config: { prefix: "KEEPER", chains: new Map([[1, { chainId: 1 }]]) }, env: { KEEPER_PEGKEEPER_POOLS_FILE: good } });
  assert.equal([...unresolved.rules.keys()].filter((k) => k.endsWith(`|${POLICY_SELECTORS.pegKeeperUpdate}`)).length, 0);
});

test("main() refuses an ambiguous pools configuration with exit 2 before any I/O", async () => {
  let err = "";
  const stderr = { write: (s) => { err += s; } };
  const stdout = { write: () => {} };
  const code = await main(["--once"], { KEEPER_LIVE_ARMED: "0", KEEPER_STATE_DIR: dir, KEEPER_PEGKEEPER_POOLS_FILE: good, KEEPER_PEGKEEPER_POOLS_JSON: JSON.stringify(ROWS) }, {
    stdout, stderr, ethRpc: { call: () => { throw new Error("no I/O expected"); } },
  });
  assert.equal(code, 2);
  assert.match(err, /refused: .*both set/);
});
