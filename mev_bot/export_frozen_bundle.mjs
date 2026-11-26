/**
 * APEX Wave 28.5 — Export Standalone Immutable Tokyo VPS Launch Bundle.
 *
 * Verifies `mev_bot/launch_lock.json` first, then packages ONLY the clean, zero-secret,
 * zero-git launch kit into `state/releases/apex-mev-launch-v2/` and `.tar.gz` so the
 * Tokyo server runs completely disconnected from shared Git branches.
 */

import { execFileSync } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { SEALED_FILES, assertLaunchLockIntact } from "./verify_launch_lock.mjs";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(__dirname, "..");

const EXTRA_CLEAN_FILES = [
  "mev_bot/launch_lock.json",
  "mev_bot/README_DEPLOY.md",
  "mev_bot/artifacts/ApexAtomicFlashExecutor.json",
  "state/paper/hyperlend_keeper/borrowers_cache.json",
  "state/paper/morpho_keeper/positions_cache.json",       // the Morpho log index (cursor + known positions), if built
];

function copyFileClean(relPath, destRoot) {
  const src = path.join(ROOT, relPath);
  if (!fs.existsSync(src)) return null;
  const dst = path.join(destRoot, relPath);
  fs.mkdirSync(path.dirname(dst), { recursive: true });
  fs.copyFileSync(src, dst);
  const hash = crypto.createHash("sha256").update(fs.readFileSync(dst)).digest("hex");
  return { relPath, sha256: hash, bytes: fs.statSync(dst).size };
}

function main() {
  const lockCheck = assertLaunchLockIntact({ requireArtifact: true });

  const releaseBase = path.join(ROOT, "state", "releases");
  const bundleDir = path.join(releaseBase, "apex-mev-launch-v2");
  const tarPath = path.join(releaseBase, "apex-mev-launch-v2.tar.gz");

  if (fs.existsSync(bundleDir)) {
    fs.rmSync(bundleDir, { recursive: true, force: true });
  }
  fs.mkdirSync(bundleDir, { recursive: true });

  const copied = [];
  for (const rel of [...SEALED_FILES, ...EXTRA_CLEAN_FILES]) {
    const info = copyFileClean(rel, bundleDir);
    if (info) copied.push(info);
  }

  const sumsLines = copied.map((c) => `${c.sha256}  ${c.relPath}`).join("\n") + "\n";
  fs.writeFileSync(path.join(bundleDir, "SHA256SUMS.txt"), sumsLines, "utf-8");

  let tarCreated = false;
  let tarSha256 = null;
  try {
    // relative paths from releaseBase: GNU tar reads "C:\..." as a remote host
    execFileSync("tar", ["-czf", path.basename(tarPath), "apex-mev-launch-v2"], { stdio: "pipe", cwd: releaseBase });
    tarCreated = fs.existsSync(tarPath);
    if (tarCreated) {
      tarSha256 = crypto.createHash("sha256").update(fs.readFileSync(tarPath)).digest("hex");
    }
  } catch {
    tarCreated = false;
  }

  console.log("================================================================================");
  console.log("APEX FROZEN LAUNCH BUNDLE EXPORTED (100% ISOLATED FROM SHARED GIT BRANCHES)");
  console.log("================================================================================");
  console.log(`Lock Status:     VERIFIED (${lockCheck.checkedFiles} sealed files + bytecode)`);
  console.log(`Files Packed:    ${copied.length} (zero secrets, zero .env, zero .git)`);
  console.log(`Frozen Folder:   state/releases/apex-mev-launch-v2/`);
  if (tarCreated) {
    console.log(`Upload Archive:  state/releases/apex-mev-launch-v2.tar.gz`);
    console.log(`Archive SHA-256: ${tarSha256}`);
  }
  console.log("\nTo deploy to Tokyo VPS with zero GitHub dependency:");
  console.log("  scp state/releases/apex-mev-launch-v2.tar.gz ubuntu@<TOKYO_IP>:~/");
  console.log("  ssh ubuntu@<TOKYO_IP> 'tar -xzf apex-mev-launch-v2.tar.gz && cd apex-mev-launch-v2 && bash mev_bot/setup_tokyo_vps.sh'");
}

main();
