/**
 * APEX Wave 28.5 — Cryptographic Launch-Kit Integrity Seal (`launch_lock.json`).
 *
 * Pure Node.js built-ins only (zero npm dependencies, runs identically on Windows,
 * GitHub Actions Linux CI, and Tokyo Ubuntu VPS).
 *
 * Prevents any accidental or unauthorized edit/merge by teammates or agents from
 * altering `contracts/ApexAtomicFlashExecutor.sol` or `mev_bot/*` before deploy or live run.
 *
 * Usage:
 *   node mev_bot/verify_launch_lock.mjs                 # Verify all sealed files (exit 1 on tamper)
 *   node mev_bot/verify_launch_lock.mjs --require-artifact
 *   APEX_RESEAL_LOCK=1 node mev_bot/verify_launch_lock.mjs --seal
 */

import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(__dirname, "..");
const LOCK_PATH = path.join(__dirname, "launch_lock.json");
const ARTIFACT_PATH = path.join(__dirname, "artifacts", "ApexAtomicFlashExecutor.json");

export const SEALED_FILES = [
  "contracts/ApexAtomicFlashExecutor.sol",
  "mev_bot/compile_contract.mjs",
  "mev_bot/deploy_executor.mjs",
  "mev_bot/hl_big_blocks.mjs",
  "mev_bot/hyperevm_common.mjs",
  "mev_bot/keeper_engine.mjs",
  "mev_bot/morpho_scanner.mjs",
  "mev_bot/felix_cdp_keeper.mjs",
  "mev_bot/chains.mjs",
  "mev_bot/multichain_evm_keeper.mjs",
  "mev_bot/hyperevm_ws_keeper.mjs",
  "mev_bot/solana_jito_fast_watcher.mjs",
  "mev_bot/verify_launch_lock.mjs",
  "mev_bot/export_frozen_bundle.mjs",
  "mev_bot/package.json",
  "mev_bot/package-lock.json",
  "mev_bot/env.example",
  "mev_bot/setup_tokyo_vps.sh",
  // Wave 67 D3 (audit R-009 / PATH-3 / MEVBOT-4 / MEVBOT-5): every code file of the kit, v3 and Atom included, and the
  // v3 contract sources the v3 deployer compiles and signs. The rule has no exceptions (UNSEALED_KIT_FILE below).
  "mev_bot/hardhat.config.cjs",
  "contracts/ApexAtomicFlashExecutorV3.sol",
  "contracts/ApexRedStoneAtomAdapter.sol",
  "mev_bot/v3/atom_oev_solver.mjs",
  "mev_bot/v3/deploy_v3_and_atom.mjs",
  "mev_bot/v3/v3_fast_keeper.mjs",
  "mev_bot/v3/v3_fast_rpc.mjs",
  "mev_bot/v3/v3_felix_ws_keeper.mjs",
  "mev_bot/v3/v3_local_sizer.mjs",
  "mev_bot/v3/verify_v3_seal.mjs",
];

/**
 * Coverage can never silently shrink: a lock (and this list) must seal at least MIN_SEALED_FILES files, and every code
 * file found in the kit directories must be sealed. Dropping a file from the seal therefore needs this pinned number
 * changed in the same reviewed diff, and a new unsealed signer module in mev_bot/ fails verification on every host.
 */
export const MIN_SEALED_FILES = 28;
export const KIT_DIRS = Object.freeze(["mev_bot", "mev_bot/v3", "contracts"]);
const KIT_CODE_EXT = /\.(?:mjs|js|cjs|sol|sh)$/;

/** Kit code files (KIT_DIRS, not recursive: node_modules/, artifacts/ and test/ are outside) that SEALED_FILES omits. */
export function unsealedKitFiles(root = ROOT, sealed = SEALED_FILES) {
  const out = [];
  for (const dir of KIT_DIRS) {
    let names = [];
    try {
      names = fs.readdirSync(path.join(root, dir), { withFileTypes: true }).filter((d) => d.isFile() && KIT_CODE_EXT.test(d.name)).map((d) => d.name);
    } catch {
      continue;
    }
    for (const n of names) if (!sealed.includes(`${dir}/${n}`)) out.push(`${dir}/${n}`);
  }
  return out.sort();
}

/** The repository-relative path of `p` when it is a file this lock seals (the Atom planner must be one), else null. */
export function sealedKitPath(p, root = ROOT) {
  if (typeof p !== "string" || !p.trim()) return null;
  const rel = path.relative(root, path.resolve(p)).split(path.sep).join("/");
  return SEALED_FILES.includes(rel) ? rel : null;
}

/** Every dependency must be an exact version (no ^ ~ * ranges): the lockfile and the sealed bytecode depend on it. */
export function unpinnedDependencies(pkgPath = path.join(__dirname, "package.json")) {
  const pkg = JSON.parse(fs.readFileSync(pkgPath, "utf-8"));
  const bad = [];
  for (const section of ["dependencies", "devDependencies"]) {
    for (const [name, spec] of Object.entries(pkg[section] || {})) {
      if (!/^\d+\.\d+\.\d+$/.test(String(spec))) bad.push(`${name}@${spec}`);
    }
  }
  return bad;
}

function sha256Normalized(absPath) {
  const raw = fs.readFileSync(absPath, "utf-8").replace(/\r\n/g, "\n");
  return crypto.createHash("sha256").update(raw, "utf-8").digest("hex");
}

function readArtifactBytecodeHash() {
  if (!fs.existsSync(ARTIFACT_PATH)) return null;
  const parsed = JSON.parse(fs.readFileSync(ARTIFACT_PATH, "utf-8"));
  if (typeof parsed.bytecode !== "string" || !parsed.bytecode.startsWith("0x")) return null;
  return crypto.createHash("sha256").update(parsed.bytecode, "utf-8").digest("hex");
}

export function buildLockManifest() {
  const files = {};
  for (const rel of SEALED_FILES) {
    const abs = path.join(ROOT, rel);
    if (!fs.existsSync(abs)) {
      throw new Error(`Cannot seal missing launch file: ${rel}`);
    }
    files[rel] = sha256Normalized(abs);
  }
  const bytecodeSha256 = readArtifactBytecodeHash();
  if (!bytecodeSha256) {
    throw new Error("Cannot seal without compiled artifact. Run `node mev_bot/compile_contract.mjs` first.");
  }
  return {
    schema: "APEX_MEV_LAUNCH_LOCK_V2",
    owner: "Phantom-X-007",
    sealedAtUtc: new Date().toISOString(),
    lockedFileCount: SEALED_FILES.length,
    expectedBytecodeSha256: bytecodeSha256,
    files,
  };
}

export function verifyLaunchLock({ lockPath = LOCK_PATH, requireArtifact = false } = {}) {
  if (!fs.existsSync(lockPath)) {
    return { ok: false, errors: [`Missing launch lock manifest: ${lockPath}`], checkedFiles: 0 };
  }
  let manifest;
  try {
    manifest = JSON.parse(fs.readFileSync(lockPath, "utf-8"));
  } catch (err) {
    return { ok: false, errors: [`Corrupt launch lock JSON: ${err?.message || err}`], checkedFiles: 0 };
  }

  const errors = [];
  const expectedFiles = manifest.files && typeof manifest.files === "object" ? manifest.files : {};
  const entries = Object.entries(expectedFiles);
  if (entries.length === 0) {
    errors.push("Launch lock manifest contains zero files.");
  }
  if (manifest.schema !== "APEX_MEV_LAUNCH_LOCK_V2") errors.push(`SCHEMA: ${manifest.schema} is not APEX_MEV_LAUNCH_LOCK_V2 (reseal)`);
  const sealed = new Set(Object.keys(expectedFiles));
  for (const rel of SEALED_FILES) if (!sealed.has(rel)) errors.push(`NOT_SEALED: ${rel}`);
  for (const rel of sealed) if (!SEALED_FILES.includes(rel)) errors.push(`UNKNOWN_SEALED_FILE: ${rel}`);
  if (manifest.lockedFileCount !== entries.length) errors.push(`LOCKED_FILE_COUNT_MISMATCH: lockedFileCount ${manifest.lockedFileCount} != ${entries.length} files`);
  if (entries.length < MIN_SEALED_FILES || SEALED_FILES.length < MIN_SEALED_FILES) {
    errors.push(`COVERAGE_SHRANK: ${Math.min(entries.length, SEALED_FILES.length)} sealed files < the pinned minimum ${MIN_SEALED_FILES}`);
  }
  for (const rel of unsealedKitFiles()) errors.push(`UNSEALED_KIT_FILE: ${rel}`);
  if (!manifest.expectedBytecodeSha256) errors.push("NO_BYTECODE_HASH in the manifest");

  for (const [rel, expectedHash] of entries) {
    const abs = path.join(ROOT, rel);
    if (!fs.existsSync(abs)) {
      errors.push(`MISSING: ${rel}`);
      continue;
    }
    const actualHash = sha256Normalized(abs);
    if (actualHash !== expectedHash) {
      errors.push(`MODIFIED: ${rel} (expected ${expectedHash.slice(0, 12)}, got ${actualHash.slice(0, 12)})`);
    }
  }

  try {
    const bad = unpinnedDependencies();
    if (bad.length) errors.push(`UNPINNED_DEPENDENCIES: ${bad.join(", ")}`);
  } catch (err) {
    errors.push(`PACKAGE_JSON_UNREADABLE: ${err?.message || err}`);
  }

  const actualBytecodeHash = readArtifactBytecodeHash();
  if (actualBytecodeHash) {
    if (manifest.expectedBytecodeSha256 && actualBytecodeHash !== manifest.expectedBytecodeSha256) {
      errors.push(
        `BYTECODE_MISMATCH: expected ${manifest.expectedBytecodeSha256.slice(0, 12)}, got ${actualBytecodeHash.slice(0, 12)}`
      );
    }
  } else if (requireArtifact) {
    errors.push("MISSING_ARTIFACT: mev_bot/artifacts/ApexAtomicFlashExecutor.json (run npm run compile)");
  }

  return {
    ok: errors.length === 0,
    owner: manifest.owner || "unknown",
    sealedAtUtc: manifest.sealedAtUtc || null,
    checkedFiles: entries.length,
    bytecodeChecked: Boolean(actualBytecodeHash),
    errors,
  };
}

export function assertLaunchLockIntact(options = {}) {
  const res = verifyLaunchLock(options);
  if (!res.ok) {
    throw new Error(`LAUNCH_LOCK_TAMPERED: refusing execution — ${res.errors.join("; ")}`);
  }
  return res;
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const args = process.argv.slice(2);
  if (args.includes("--seal")) {
    if (process.env.APEX_RESEAL_LOCK !== "1") {
      console.error("[LAUNCH LOCK GUARD] Refusing --seal without APEX_RESEAL_LOCK=1");
      process.exit(1);
    }
    const manifest = buildLockManifest();
    fs.writeFileSync(LOCK_PATH, JSON.stringify(manifest, null, 2) + "\n", "utf-8");
    console.log(
      `[LAUNCH LOCK SEALED] ${manifest.lockedFileCount} files + bytecode ${manifest.expectedBytecodeSha256.slice(0, 16)}... written to mev_bot/launch_lock.json`
    );
    process.exit(0);
  }

  const requireArtifact = args.includes("--require-artifact");
  const lockArgIdx = args.indexOf("--lock");
  const lockPath = lockArgIdx >= 0 ? path.resolve(args[lockArgIdx + 1]) : LOCK_PATH;
  const result = verifyLaunchLock({ lockPath, requireArtifact });
  if (!result.ok) {
    console.error("[LAUNCH_LOCK_TAMPERED] Launch kit files were modified outside owner approval:");
    for (const e of result.errors) console.error("  -", e);
    process.exit(1);
  }
  console.log(
    `[LAUNCH_LOCK_VERIFIED] ${result.checkedFiles}/${result.checkedFiles} sealed launch files intact` +
      (result.bytecodeChecked ? " + compiled bytecode verified" : " (source lock verified)") +
      ` | owner=${result.owner}`
  );
}
