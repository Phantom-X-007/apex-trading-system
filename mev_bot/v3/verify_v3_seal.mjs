/**
 * APEX MEV kit v3 — additive integrity and artifact verifier for the V3 / RedStone Atom files. Pure Node.js built-ins
 * (no npm dependencies). It never edits mev_bot/launch_lock.json or any file the v2 lock seals: it re-runs the sealed v2
 * verifier (verify_launch_lock.mjs) read-only and adds its own checks on top.
 *
 * Usage:
 *   node mev_bot/v3/verify_v3_seal.mjs [--json] [--require-artifact] [--require-manifest] [--manifest <path>]
 *   APEX_RESEAL_V3_LOCK=1 node mev_bot/v3/verify_v3_seal.mjs --seal [--out <path>]   # owner only: write a v3 manifest
 *
 * Checks (exit 1 on any failure):
 *   1. every covered file exists and is non-empty; its line-ending-normalized SHA-256 is reported
 *   2. no standing arming default in any covered file: a *_LIVE_ARMED (or liveArmed) flag that defaults, falls back or is
 *      assigned to "1" / true unconditionally (the kit must ship DISARMED)
 *   3. no embedded key or secret: 0x + 64-hex literal, bare 64-hex assigned to a key variable, PEM private key block,
 *      Bearer token, sk- API key, Sui bech32 private key, 32..64-byte key arrays, APEX_*_KEY / *_SECRET literals
 *   4. --require-artifact: the V3 and Atom artifacts exist, have non-empty 0x bytecode whose SHA-256 equals the recorded
 *      bytecodeSha256, and were compiled from the CURRENT contract source (sourceSha256)
 *   5. a v3 manifest (default mev_bot/v3/v3_seal.json when present, or --manifest) must match every covered file hash and,
 *      when artifacts are present, their bytecode hashes; --require-manifest fails when there is none
 *   6. the sealed v2 launch lock still verifies (28/28, v3 included) when checking the real repository root
 */

import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
export const REPO_ROOT = path.resolve(__dirname, "..", "..");
export const V3_SEAL_SCHEMA = "APEX_MEV_V3_SEAL_V1";
export const DEFAULT_MANIFEST = path.join(REPO_ROOT, "mev_bot", "v3", "v3_seal.json");

export const COVERED_FILES = Object.freeze([
  "contracts/ApexAtomicFlashExecutorV3.sol",
  "contracts/ApexRedStoneAtomAdapter.sol",
  "mev_bot/v3/v3_fast_keeper.mjs",
  "mev_bot/v3/v3_felix_ws_keeper.mjs",
  "mev_bot/v3/atom_oev_solver.mjs",
  "mev_bot/v3/v3_fast_rpc.mjs",
  "mev_bot/v3/v3_local_sizer.mjs",
  "mev_bot/v3/deploy_v3_and_atom.mjs",
  "mev_bot/v3/verify_v3_seal.mjs",
]);

export const V3_ARTIFACTS = Object.freeze([
  Object.freeze({ contractName: "ApexAtomicFlashExecutorV3", file: "ApexAtomicFlashExecutorV3.json", sourcePath: "contracts/ApexAtomicFlashExecutorV3.sol" }),
  Object.freeze({ contractName: "ApexRedStoneAtomAdapter", file: "ApexRedStoneAtomAdapter.json", sourcePath: "contracts/ApexRedStoneAtomAdapter.sol" }),
]);

// ---------------------------------------------------------------------------------------------------- scanners
// A flag name that arms live trading: APEX_MEV_V3_LIVE_ARMED, APEX_ATOM_OEV_LIVE_ARMED, liveArmed, LIVE_ARMED, ...
const ARMED_NAME = String.raw`(?:[A-Za-z0-9_]*LIVE_ARMED|[A-Za-z0-9_]*[lL]iveArmed)`;
const ONE = String.raw`(?:["'\x60]1["'\x60]|\b1\b|\btrue\b)`;
export const ARMED_DEFAULT_PATTERNS = Object.freeze([
  ["FALLBACK_TO_ARMED", new RegExp(String.raw`\b${ARMED_NAME}\b["'\]]*\s*(?:\?\?|\|\|)\s*${ONE}`)],
  ["ASSIGNED_ARMED", new RegExp(String.raw`(?:^|[\s.{,(;])${ARMED_NAME}["'\]]*\s*(?<![=!<>])=(?!=)\s*${ONE}\s*(?:[;,)}]|$)`)],
  ["OBJECT_FIELD_ARMED", new RegExp(String.raw`(?:^|[\s{,(])["']?${ARMED_NAME}["']?\s*:\s*${ONE}\s*(?:[,}\n]|$)`)],
  ["DEFAULT_PARAM_ARMED", new RegExp(String.raw`[({,]\s*${ARMED_NAME}\s*=\s*${ONE}\s*[,)}]`)],
  ["ENV_LINE_ARMED", new RegExp(String.raw`^\s*(?:export\s+|\$env:)?${ARMED_NAME}\s*=\s*["']?1["']?\s*(?:#.*)?$`)],
]);

const KEY_VAR = String.raw`(?:APEX_[A-Za-z0-9_]+_(?:KEY|SECRET|TOKEN|MNEMONIC)|PRIVATE_KEY|DEPLOYER_KEY|[A-Za-z0-9_]*_SECRET)`;
const U8 = String.raw`(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)`;
// Pieces are concatenated so this file never contains the literal text it hunts for.
const PEM_MARK = "-----BEGIN [A-Z0-9 ]*PRIV" + "ATE KEY-----";
export const SECRET_PATTERNS = Object.freeze([
  ["HEX64_LITERAL", new RegExp(String.raw`\b0[xX][0-9a-fA-F]{64}(?![0-9a-fA-F])`)],
  ["BARE_HEX64_KEY", new RegExp(String.raw`\b${KEY_VAR}\b["'\])]*\s*(?:[:=]|\?\?|\|\|)\s*["']?[0-9a-fA-F]{64}(?![0-9a-fA-F])`)],
  ["KEY_VAR_LITERAL", new RegExp(String.raw`\b${KEY_VAR}\b["'\])]*\s*(?:[:=]|\?\?|\|\|)\s*["'][A-Za-z0-9_+/=:-]{16,}["']`)],
  ["PEM_PRIVATE_KEY", new RegExp(PEM_MARK)],
  ["BEARER_TOKEN", new RegExp(String.raw`\bBearer\s+[A-Za-z0-9._~+/=-]{16,}`)],
  ["SK_API_KEY", new RegExp(String.raw`\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{20,}\b`)],
  ["SUI_PRIVATE_KEY", new RegExp(String.raw`(?<![A-Za-z0-9])suiprivkey1[0-9a-z]{50,}`, "i")],
  ["KEY_BYTE_ARRAY", new RegExp(String.raw`\[\s*(?:${U8}\s*,\s*){31,63}${U8}\s*,?\s*\]`)],
]);

function isCommentOnly(line) {
  const t = line.trim();
  return t.startsWith("*") || t.startsWith("//") || t.startsWith("/*") || t.startsWith("#");
}

/** Standing arming defaults in source text. Comment-only lines are prose (they document the flags) and are skipped. */
export function scanArmedDefaults(text, file = "(text)") {
  const out = [];
  String(text).replace(/\r\n/g, "\n").split("\n").forEach((line, i) => {
    if (isCommentOnly(line)) return;
    for (const [code, re] of ARMED_DEFAULT_PATTERNS) {
      if (re.test(line)) out.push({ file, line: i + 1, code: `STANDING_LIVE_ARMED_DEFAULT:${code}` });
    }
  });
  return out;
}

/** Embedded keys / secrets in source text (comments included: a key pasted into a comment is still a leak). */
export function scanSecrets(text, file = "(text)") {
  const out = [];
  String(text).replace(/\r\n/g, "\n").split("\n").forEach((line, i) => {
    for (const [code, re] of SECRET_PATTERNS) {
      if (re.test(line)) out.push({ file, line: i + 1, code: `EMBEDDED_SECRET:${code}` });
    }
  });
  return out;
}

// ---------------------------------------------------------------------------------------------------- hashing
export function sha256Normalized(absPath) {
  const raw = fs.readFileSync(absPath, "utf-8").replace(/\r\n/g, "\n");
  return crypto.createHash("sha256").update(raw, "utf-8").digest("hex");
}

function checkArtifact(spec, { root, artifactsDir }) {
  const file = path.join(artifactsDir, spec.file);
  const rel = `artifacts/${spec.file}`;
  const res = { contractName: spec.contractName, file: rel, present: false, ok: false, bytecodeSha256: null, errors: [] };
  if (!fs.existsSync(file)) {
    res.errors.push(`MISSING_ARTIFACT: ${rel} (node mev_bot/v3/deploy_v3_and_atom.mjs --compile)`);
    return res;
  }
  res.present = true;
  let a;
  try {
    a = JSON.parse(fs.readFileSync(file, "utf-8"));
  } catch {
    res.errors.push(`CORRUPT_ARTIFACT: ${rel}`);
    return res;
  }
  if (a.contractName !== spec.contractName) res.errors.push(`ARTIFACT_CONTRACT_MISMATCH: ${rel}`);
  for (const field of ["bytecode", "deployedBytecode"]) {
    if (typeof a[field] !== "string" || !/^0x(?:[0-9a-fA-F]{2})+$/.test(a[field])) res.errors.push(`EMPTY_ARTIFACT_${field.toUpperCase()}: ${rel}`);
  }
  if (!Array.isArray(a.abi) || a.abi.length === 0) res.errors.push(`EMPTY_ARTIFACT_ABI: ${rel}`);
  if (typeof a.bytecode === "string") {
    const sha = crypto.createHash("sha256").update(a.bytecode, "utf-8").digest("hex");
    res.bytecodeSha256 = sha;
    if (a.bytecodeSha256 !== sha) res.errors.push(`ARTIFACT_BYTECODE_TAMPERED: ${rel}`);
  }
  const src = path.join(root, spec.sourcePath);
  if (!fs.existsSync(src) || a.sourceSha256 !== sha256Normalized(src)) res.errors.push(`ARTIFACT_STALE: ${rel} was not compiled from the current ${spec.sourcePath}`);
  res.ok = res.errors.length === 0;
  return res;
}

// ---------------------------------------------------------------------------------------------------- verify
export async function loadV2Verifier() {
  return (await import("../verify_launch_lock.mjs")).verifyLaunchLock;
}

/**
 * Synchronous core. `v2Verify` (the sealed verifyLaunchLock) is injected so the check stays read-only on the v2 kit;
 * when root is the real repository and no verifier is given, the CLI passes it in.
 */
export function verifyV3Seal({
  root = REPO_ROOT, requireArtifact = false, requireManifest = false, manifestPath = null,
  artifactsDir = null, v2Verify = null, v2RequireArtifact = null, files = COVERED_FILES,
} = {}) {
  const errors = [];
  const artDir = artifactsDir ?? path.join(root, "mev_bot", "artifacts");
  const fileReports = [];
  const armedFindings = [];
  const secretFindings = [];
  for (const rel of files) {
    const abs = path.join(root, rel);
    if (!fs.existsSync(abs)) {
      errors.push(`MISSING: ${rel}`);
      fileReports.push({ path: rel, present: false, sha256: null, bytes: 0 });
      continue;
    }
    const text = fs.readFileSync(abs, "utf-8");
    if (!text.trim()) errors.push(`EMPTY: ${rel}`);
    fileReports.push({ path: rel, present: true, sha256: sha256Normalized(abs), bytes: Buffer.byteLength(text, "utf-8") });
    armedFindings.push(...scanArmedDefaults(text, rel));
    secretFindings.push(...scanSecrets(text, rel));
  }
  for (const f of armedFindings) errors.push(`${f.code} at ${f.file}:${f.line}`);
  for (const f of secretFindings) errors.push(`${f.code} at ${f.file}:${f.line}`);

  const artifacts = V3_ARTIFACTS.map((spec) => checkArtifact(spec, { root, artifactsDir: artDir }));
  for (const a of artifacts) {
    if (a.present || requireArtifact) errors.push(...a.errors);
  }

  const mPath = manifestPath ?? path.join(root, "mev_bot", "v3", "v3_seal.json");
  const manifest = { path: path.relative(root, mPath).replace(/\\/g, "/"), present: false, ok: null };
  if (fs.existsSync(mPath)) {
    manifest.present = true;
    const mErr = [];
    let m = null;
    try {
      m = JSON.parse(fs.readFileSync(mPath, "utf-8"));
    } catch {
      mErr.push("CORRUPT_V3_MANIFEST");
    }
    if (m) {
      if (m.schema !== V3_SEAL_SCHEMA) mErr.push(`V3_MANIFEST_SCHEMA: ${String(m.schema).slice(0, 40)}`);
      const sealed = m.files && typeof m.files === "object" ? m.files : {};
      for (const rel of files) if (!(rel in sealed)) mErr.push(`NOT_SEALED: ${rel}`);
      for (const rel of Object.keys(sealed)) if (!files.includes(rel)) mErr.push(`UNKNOWN_SEALED_FILE: ${rel}`);
      for (const r of fileReports) {
        if (r.present && r.path in sealed && sealed[r.path] !== r.sha256) mErr.push(`MODIFIED: ${r.path} (expected ${String(sealed[r.path]).slice(0, 12)}, got ${r.sha256.slice(0, 12)})`);
      }
      for (const a of artifacts) {
        const want = m.artifacts?.[a.contractName];
        if (want && a.bytecodeSha256 && want !== a.bytecodeSha256) mErr.push(`BYTECODE_MISMATCH: ${a.contractName}`);
        if (want && !a.present && requireArtifact) mErr.push(`MISSING_SEALED_ARTIFACT: ${a.contractName}`);
      }
    }
    manifest.ok = mErr.length === 0;
    errors.push(...mErr);
  } else if (requireManifest) {
    errors.push(`MISSING_V3_MANIFEST: ${manifest.path}`);
  }

  let v2 = { checked: false, ok: null, checkedFiles: 0, errors: [] };
  if (typeof v2Verify === "function") {
    const reqV2Art = v2RequireArtifact === null ? requireArtifact : Boolean(v2RequireArtifact);
    const r = v2Verify({ requireArtifact: reqV2Art });
    v2 = { checked: true, ok: r.ok, checkedFiles: r.checkedFiles, bytecodeChecked: Boolean(r.bytecodeChecked), errors: r.errors };
    if (!r.ok) errors.push(...r.errors.map((e) => `V2_LAUNCH_LOCK: ${e}`));
  }

  return {
    schema: V3_SEAL_SCHEMA,
    ok: errors.length === 0,
    root: root === REPO_ROOT ? "." : root,
    coveredFiles: files.length,
    files: fileReports,
    armedDefaultFindings: armedFindings,
    secretFindings,
    artifacts,
    manifest,
    v2LaunchLock: v2,
    errors,
  };
}

export function buildV3Manifest(report) {
  if (!report.ok) throw new Error(`refusing to seal a failing tree: ${report.errors.slice(0, 3).join("; ")}`);
  return {
    schema: V3_SEAL_SCHEMA,
    owner: "Phantom-X-007",
    sealedAtUtc: new Date().toISOString(),
    lockedFileCount: report.files.length,
    files: Object.fromEntries(report.files.map((f) => [f.path, f.sha256])),
    artifacts: Object.fromEntries(report.artifacts.filter((a) => a.ok).map((a) => [a.contractName, a.bytecodeSha256])),
  };
}

if (process.argv[1] && path.resolve(process.argv[1]) === __filename) {
  const args = process.argv.slice(2);
  const value = (flag) => {
    const i = args.indexOf(flag);
    return i >= 0 ? args[i + 1] : undefined;
  };
  const root = value("--root") ? path.resolve(value("--root")) : REPO_ROOT;
  const opts = {
    root,
    requireArtifact: args.includes("--require-artifact"),
    requireManifest: args.includes("--require-manifest"),
    manifestPath: value("--manifest") ? path.resolve(value("--manifest")) : null,
    artifactsDir: value("--artifacts-dir") ? path.resolve(value("--artifacts-dir")) : null,
    v2Verify: root === REPO_ROOT ? await loadV2Verifier() : null,
  };
  const report = verifyV3Seal(opts);
  if (args.includes("--seal")) {
    if (process.env.APEX_RESEAL_V3_LOCK !== "1") {
      console.error("[V3 SEAL GUARD] Refusing --seal without APEX_RESEAL_V3_LOCK=1");
      process.exit(1);
    }
    const out = value("--out") ? path.resolve(value("--out")) : opts.manifestPath ?? DEFAULT_MANIFEST;
    let manifest;
    try {
      manifest = buildV3Manifest(verifyV3Seal({ ...opts, manifestPath: path.join(root, ".no-manifest-while-sealing") }));
    } catch (err) {
      console.error(`[V3 SEAL GUARD] ${err.message}`);
      process.exit(1);
    }
    fs.writeFileSync(out, JSON.stringify(manifest, null, 2) + "\n", "utf-8");
    console.log(`[V3 SEALED] ${manifest.lockedFileCount} files + ${Object.keys(manifest.artifacts).length} artifacts written to ${path.relative(process.cwd(), out)}`);
    process.exit(0);
  }
  if (args.includes("--json")) {
    console.log(JSON.stringify(report, null, 2));
  } else if (report.ok) {
    console.log(`[V3_SEAL_VERIFIED] ${report.coveredFiles}/${report.coveredFiles} v3 files clean (no standing LIVE_ARMED default, no embedded secret)` +
      `${report.artifacts.every((a) => a.ok) ? " + V3/Atom artifacts verified" : ""}` +
      `${report.manifest.present ? " + v3 manifest matched" : " (no v3 manifest)"}` +
      `${report.v2LaunchLock.checked ? ` | v2 launch lock ${report.v2LaunchLock.checkedFiles}/${report.v2LaunchLock.checkedFiles}` : ""}`);
  } else {
    console.error("[V3_SEAL_FAILED]");
    for (const e of report.errors) console.error("  -", e);
  }
  process.exit(report.ok ? 0 : 1);
}
