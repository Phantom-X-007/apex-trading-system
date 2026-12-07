/**
 * W69 Sky targets (keepers_evm): the committed, generated clipper rows and the Dog / Vat / Spotter addresses.
 *   keepers_evm/targets/sky_clippers.json             KEEPER_SKY_CLIPPERS_FILE (parseSkyClippers rows)
 *   keepers_evm/targets/sky_clippers.provenance.json  every address: chain, role, source, block, date, checks
 * Offline: reads the committed files and runs them through the keeper's own loader and call policy; no network.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import test from "node:test";

import { POLICY_SELECTORS, SKY_CLIPPER_MAX_ROWS, buildEvmCallPolicy, parseSkyClippers } from "../../keepers_evm/evm_live_signer.mjs";
import { SKY_CHAINLOG_MAINNET, loadRunnerConfig, resolveKeeperTargetFiles } from "../../keepers_evm/keeper_runner.mjs";
import { CLIPPERS_FILE, PROVENANCE_FILE, assertSelectorsMatchKeeper, isClipperKey } from "../../keepers_evm/targets/generate_sky_targets.mjs";
import { SKY_CHAINLOG } from "../../stablecoin_depeg_bot/targets/generate_depeg_targets.mjs";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
const DIR = path.join(ROOT, "keepers_evm", "targets");
const ROWS = JSON.parse(fs.readFileSync(path.join(DIR, CLIPPERS_FILE), "utf8"));
const PROV = JSON.parse(fs.readFileSync(path.join(DIR, PROVENANCE_FILE), "utf8"));
const ENV = fs.readFileSync(path.join(ROOT, "keepers_evm", "env.example"), "utf8");
const envLine = (k) => (new RegExp(`^${k}=(.*)$`, "m").exec(ENV) ?? [])[1];
const lc = (s) => String(s).toLowerCase();
const STATE = fs.mkdtempSync(path.join(os.tmpdir(), "w69-sky-node-"));

test("env.example: KEEPER_SKY_CLIPPERS_FILE points at the committed file; Dog / Vat / Spotter are the provenance's ChainLog values", () => {
  assert.equal(envLine("KEEPER_SKY_CLIPPERS_FILE"), "keepers_evm/targets/sky_clippers.json");
  assert.equal(envLine("KEEPER_SKY_CLIPPERS_JSON"), "[]");
  for (const k of ["KEEPER_SKY_DOG_ADDRESS", "KEEPER_SKY_VAT_ADDRESS", "KEEPER_SKY_SPOTTER_ADDRESS"]) {
    assert.equal(lc(envLine(k)), PROV.envValues[k], k);
    const row = PROV.addresses.find((a) => a.address === PROV.envValues[k]);
    assert.ok(row && row.chainId === 1 && row.checks.some((c) => c.startsWith("= chainlog.sky.money")), k);
  }
  for (const k of ["KEEPER_SKY_VAULTS_JSON", "KEEPER_SKY_AUCTIONS_JSON", "KEEPER_SKY_TAKES_JSON"]) assert.equal(envLine(k), "[]", `${k} stays empty (live state / owner callee)`);
  assert.equal(envLine("KEEPER_SKY_TAKE_CALLEES"), "");
});

test("the committed file passes the keeper's validator and loads through loadRunnerConfig (repo-root path) as N clippers", () => {
  const rows = parseSkyClippers(ROWS, { source: CLIPPERS_FILE });
  assert.ok(rows.length >= 1 && rows.length <= SKY_CLIPPER_MAX_ROWS);
  assert.equal(rows.length, PROV.counts.rows);
  const cwd = process.cwd();
  try {
    process.chdir(ROOT);
    const env = { KEEPER_LIVE_ARMED: "0", KEEPER_STATE_DIR: STATE, KEEPER_SKY_CLIPPERS_FILE: envLine("KEEPER_SKY_CLIPPERS_FILE"), KEEPER_SKY_CLIPPERS_JSON: envLine("KEEPER_SKY_CLIPPERS_JSON") };
    const cfg = loadRunnerConfig(env);
    assert.equal(cfg.sky.clippers.size, rows.length);
    assert.deepEqual([...cfg.sky.discoveryIlks].sort(), rows.map((r) => r.ilk).sort());
    // armed, the same rows grant exactly redo on chain 1 (nothing else, nowhere else)
    const resolved = resolveKeeperTargetFiles(env);
    const policy = buildEvmCallPolicy({ config: { prefix: "KEEPER", chains: new Map([[1, { chainId: 1 }], [8453, { chainId: 8453 }]]) }, env: resolved });
    const keys = [...policy.rules.keys()];
    assert.deepEqual(keys.filter((k) => rows.some((r) => k.includes(r.clipper))).sort(), rows.map((r) => `1|${r.clipper}|${POLICY_SELECTORS.clipperRedo}`).sort());
  } finally {
    process.chdir(cwd);
  }
});

test("provenance: every clipper has a ChainLog-sourced, Dog-checked row with the exact grant; exclusions say why", () => {
  assert.equal(SKY_CHAINLOG_MAINNET, SKY_CHAINLOG, "the armed proof and the generator start from the same ChainLog");
  for (const r of ROWS) {
    const p = PROV.addresses.find((a) => a.address === r.clipper && a.role === "sky-clipper");
    assert.ok(p, r.ilk);
    assert.equal(p.chainId, 1);
    assert.ok(p.source.includes(`getAddress("${r.chainlogKey}")`), r.ilk);
    assert.ok(p.checks.includes(`ilk()=${r.ilk}`) && p.checks.some((c) => c.startsWith(`Dog.ilks(${r.ilk}).clip=self`)), r.ilk);
    assert.ok(p.checks.includes("sales(0) = 6 words"), `${r.ilk}: the scanner's Sale layout`);
    assert.match(p.grants, /Clipper\.redo\(uint256,address\) with value 0/);
    assert.ok(isClipperKey(r.chainlogKey));
  }
  assert.ok(PROV.excluded.every((e) => e.chainId === 1 && e.address && e.reason));
  assert.equal(PROV.chains[1].clipperKeys, ROWS.length + PROV.excluded.length, "every ChainLog clipper is either a row or an exclusion");
  assert.doesNotThrow(assertSelectorsMatchKeeper);
});
