// Wave 67 D3 (audit R-009 / PATH-3 / MEVBOT-4 / MEVBOT-5): the launch lock covers every code file of the kit (v3 and
// Atom included), coverage cannot silently shrink, and the armed Atom solver only loads a sealed planner.
import { describe, test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import {
  SEALED_FILES, MIN_SEALED_FILES, KIT_DIRS, unsealedKitFiles, sealedKitPath, verifyLaunchLock,
} from "../../verify_launch_lock.mjs";
import { atomPlannerProblem } from "../../v3/atom_oev_solver.mjs";

const KIT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
const ROOT = path.resolve(KIT, "..");
const LOCK = JSON.parse(fs.readFileSync(path.join(KIT, "launch_lock.json"), "utf-8"));
const tmp = (tag) => fs.mkdtempSync(path.join(os.tmpdir(), `apex-w67seal-${tag}-`));
const writeLock = (doc) => {
  const p = path.join(tmp("lock"), "launch_lock.json");
  fs.writeFileSync(p, JSON.stringify(doc, null, 2));
  return p;
};

describe("seal coverage (Wave 67 D3)", () => {
  test("every v3 / Atom module, both v3 contracts and every kit code file are sealed; nothing in the kit is left out", () => {
    for (const f of ["mev_bot/v3/v3_fast_keeper.mjs", "mev_bot/v3/v3_fast_rpc.mjs", "mev_bot/v3/v3_local_sizer.mjs", "mev_bot/v3/v3_felix_ws_keeper.mjs",
      "mev_bot/v3/atom_oev_solver.mjs", "mev_bot/v3/deploy_v3_and_atom.mjs", "mev_bot/v3/verify_v3_seal.mjs",
      "contracts/ApexAtomicFlashExecutorV3.sol", "contracts/ApexRedStoneAtomAdapter.sol"]) assert.ok(SEALED_FILES.includes(f), `${f} is not sealed`);
    assert.equal(SEALED_FILES.length, 28);
    assert.equal(MIN_SEALED_FILES, 28, "the pinned minimum moves only in a reviewed diff");
    assert.equal(new Set(SEALED_FILES).size, SEALED_FILES.length);
    assert.deepEqual(KIT_DIRS, ["mev_bot", "mev_bot/v3", "contracts"]);
    assert.deepEqual(unsealedKitFiles(), [], "the repository's kit has no unsealed code file");
    assert.deepEqual(Object.keys(LOCK.files).sort(), [...SEALED_FILES].sort());
    assert.equal(LOCK.lockedFileCount, 28);
    const r = verifyLaunchLock({});
    assert.equal(r.ok, true, r.errors.join("; "));
    assert.equal(r.checkedFiles, 28);
  });

  test("a lock that drops a pinned file, or whose count disagrees, is refused (coverage cannot silently shrink)", () => {
    const files = { ...LOCK.files };
    delete files["mev_bot/v3/v3_fast_keeper.mjs"];
    const shrunk = verifyLaunchLock({ lockPath: writeLock({ ...LOCK, lockedFileCount: 27, files }) });
    assert.equal(shrunk.ok, false);
    assert.ok(shrunk.errors.includes("NOT_SEALED: mev_bot/v3/v3_fast_keeper.mjs"), shrunk.errors.join("; "));
    assert.ok(shrunk.errors.some((e) => e.startsWith("COVERAGE_SHRANK: 27 sealed files < the pinned minimum 28")), shrunk.errors.join("; "));
    const miscount = verifyLaunchLock({ lockPath: writeLock({ ...LOCK, lockedFileCount: 18 }) });
    assert.ok(miscount.errors.includes("LOCKED_FILE_COUNT_MISMATCH: lockedFileCount 18 != 28 files"), miscount.errors.join("; "));
  });

  test("the v3 files' contents are now hash-checked (MEVBOT-4: an edited v3 keeper used to verify clean)", () => {
    const files = { ...LOCK.files, "mev_bot/v3/v3_fast_keeper.mjs": "0".repeat(64) };
    const r = verifyLaunchLock({ lockPath: writeLock({ ...LOCK, files }) });
    assert.equal(r.ok, false);
    assert.ok(r.errors.some((e) => e.startsWith("MODIFIED: mev_bot/v3/v3_fast_keeper.mjs")), r.errors.join("; "));
  });

  test("a new code file in a kit directory is reported as unsealed; docs, tests, artifacts and node_modules are not", () => {
    const root = tmp("root");
    for (const d of ["mev_bot/v3", "mev_bot/test/unit", "mev_bot/node_modules/x", "mev_bot/artifacts", "contracts"]) fs.mkdirSync(path.join(root, d), { recursive: true });
    for (const f of ["mev_bot/keeper_engine.mjs", "mev_bot/new_signer.mjs", "mev_bot/v3/sneaky.js", "mev_bot/helper.cjs", "mev_bot/run.sh", "contracts/Evil.sol",
      "mev_bot/README_DEPLOY.md", "mev_bot/.env", "mev_bot/test/unit/a.test.mjs", "mev_bot/node_modules/x/index.mjs", "mev_bot/artifacts/A.json"]) {
      fs.writeFileSync(path.join(root, f), "x");
    }
    assert.deepEqual(unsealedKitFiles(root), ["contracts/Evil.sol", "mev_bot/helper.cjs", "mev_bot/new_signer.mjs", "mev_bot/run.sh", "mev_bot/v3/sneaky.js"]);
  });

  test("the armed Atom planner must be a sealed file (MEVBOT-5): unset or outside the seal is refused", () => {
    assert.equal(atomPlannerProblem(""), "ATOM_PLANNER_UNSET");
    assert.equal(atomPlannerProblem(undefined), "ATOM_PLANNER_UNSET");
    assert.match(atomPlannerProblem(path.join(os.tmpdir(), "planner.mjs")), /^ATOM_PLANNER_NOT_SEALED/);
    assert.match(atomPlannerProblem(path.join(ROOT, "rust", "apex-napi", "index.mjs")), /^ATOM_PLANNER_NOT_SEALED/);
    assert.equal(atomPlannerProblem(path.join(ROOT, "mev_bot", "v3", "v3_local_sizer.mjs")), null, "a sealed module is accepted");
    assert.equal(sealedKitPath(path.join(ROOT, "mev_bot", "..", "mev_bot", "keeper_engine.mjs")), "mev_bot/keeper_engine.mjs");
    assert.equal(sealedKitPath(path.join(ROOT, "mev_bot", "launch_lock.json")), null);
  });

  test("the CLI output format is unchanged (now 28/28)", () => {
    const r = spawnSync(process.execPath, [path.join(KIT, "verify_launch_lock.mjs")], { encoding: "utf-8" });
    assert.equal(r.status, 0, r.stderr);
    assert.match(r.stdout.trim(), /^\[LAUNCH_LOCK_VERIFIED\] 28\/28 sealed launch files intact (\+ compiled bytecode verified|\(source lock verified\)) \| owner=Phantom-X-007$/);
  });
});
