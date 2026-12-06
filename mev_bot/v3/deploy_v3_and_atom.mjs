/**
 * APEX MEV kit v3 — deterministic, single-shot, owner-executed deployer for contracts/ApexAtomicFlashExecutorV3.sol and
 * contracts/ApexRedStoneAtomAdapter.sol. Purely additive: the sealed v2 kit (mev_bot/launch_lock.json, deploy_executor.mjs,
 * verify_launch_lock.mjs, ApexAtomicFlashExecutor.sol) is imported or read, never changed.
 *
 * Usage:
 *   node mev_bot/v3/deploy_v3_and_atom.mjs --compile                  # offline: write the V3 / Atom artifacts (pinned solc)
 *   node mev_bot/v3/deploy_v3_and_atom.mjs [--dry-run] [--target v3|atom|both] [--chain-id 999] [--json]
 *   APEX_DEPLOY_ARMED=1 node mev_bot/v3/deploy_v3_and_atom.mjs --broadcast --target both
 *
 * Default is a READ-ONLY, OFFLINE DRY RUN: it validates the config, loads and hashes the artifacts and prints the exact
 * deployment plan (constructor arguments, init-code SHA-256, plan SHA-256). Nothing is signed or sent.
 *
 * --broadcast refuses unless ALL hold (fail closed, no override):
 *   1. APEX_DEPLOY_ARMED is exactly "1" and APEX_DEPLOYER_KEY is a valid 32-byte key
 *   2. APEX_OWNER_ADDRESS, APEX_TREASURY_ADDRESS (cold, offline) and APEX_OPERATOR_ADDRESS (hot) are set, non-zero and the
 *      owner, the treasury, the operator and the deployer are pairwise distinct (owner may equal treasury: both cold)
 *   3. the chain id is an allowlisted MAINNET (999 HyperEVM, 1, 42161, 8453, 10; Atom: 999 only); testnets are refused
 *   4. the RPC URL is https on port 443 with a public DNS hostname (no userinfo, IP literal, loopback, *.local, testnet host)
 *      and its eth_chainId equals the configured chain id
 *   5. the sealed launch lock (28/28, v3 included since Wave 67) and the v3 seal (verify_v3_seal.mjs --require-artifact) both pass, every artifact's
 *      bytecode SHA-256 matches its record and its sourceSha256 matches the current contract source
 *   6. no GLOBAL_HALT / mev_bot HALT file, no earlier receipt for the target (single shot), no concurrent run (lock file)
 * On HyperEVM (chain 999) big blocks are switched ON for the deployer before the first deployment and switched back OFF
 * in a `finally` (retried), so the hot keys trade on fast small blocks again whatever happens.
 * Receipts (deployed_v3_executor.json / deployed_atom_adapter.json) are written atomically with mode 0600 and hold only
 * public facts: address, tx hash, chain id, bytecode SHA-256, owner / treasury / operator / deployer addresses. The private
 * key is never printed, logged or written.
 */

import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { ethers } from "ethers";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);

export const ROOT = path.resolve(__dirname, "..", "..");
export const ARTIFACTS_DIR = path.join(ROOT, "mev_bot", "artifacts");
export const DEFAULT_OUT_DIR = path.join(ROOT, "state", "paper", "mev_bot_v3");
export const DEFAULT_HALT_FILES = Object.freeze([
  path.join(ROOT, "state", "paper", "GLOBAL_HALT"),
  path.join(ROOT, "state", "paper", "mev_bot", "HALT"),
]);
export const PLAN_SCHEMA = "APEX_MEV_V3_DEPLOY_PLAN_V1";
export const RECEIPT_SCHEMA = "APEX_MEV_V3_DEPLOY_RECEIPT_V1";
export const HYPEREVM_CHAIN_ID = 999;
export const HYPEREVM_PUBLIC_RPC = "https://rpc.hyperliquid.xyz/evm";
export const EIP170_MAX_DEPLOYED_BYTES = 24576;
const DEPLOY_WAIT_MS = 300_000;                 // big blocks land about once a minute
const BIG_BLOCK_SETTLE_MS = 5_000;
const BIG_BLOCK_OFF_ATTEMPTS = 3;
const GAS_HEADROOM_PCT = 115n;

export const ALLOWED_MAINNET_CHAINS = Object.freeze({ 999: "hyperevm", 1: "ethereum", 42161: "arbitrum", 8453: "base", 10: "optimism" });
export const KNOWN_TESTNET_CHAINS = Object.freeze({
  998: "hyperevm-testnet", 11155111: "sepolia", 17000: "holesky", 560048: "hoodi", 421614: "arbitrum-sepolia",
  84532: "base-sepolia", 11155420: "optimism-sepolia", 31337: "hardhat", 1337: "local-dev",
});

export const TARGETS = Object.freeze({
  v3: Object.freeze({
    key: "v3", contractName: "ApexAtomicFlashExecutorV3", sourcePath: "contracts/ApexAtomicFlashExecutorV3.sol",
    artifactFile: "ApexAtomicFlashExecutorV3.json", receiptFile: "deployed_v3_executor.json",
    chains: Object.freeze([999, 1, 42161, 8453, 10]),
  }),
  atom: Object.freeze({
    key: "atom", contractName: "ApexRedStoneAtomAdapter", sourcePath: "contracts/ApexRedStoneAtomAdapter.sol",
    artifactFile: "ApexRedStoneAtomAdapter.json", receiptFile: "deployed_atom_adapter.json",
    chains: Object.freeze([999]),           // RedStone Atom OEV runs on HyperEVM; the solver client is chain 999 only
  }),
});

const HEX_BYTES_RE = /^0x(?:[0-9a-fA-F]{2})+$/;
const UINT_RE = /^\d{1,78}$/;
const LOCAL_SUFFIXES = [".localhost", ".local", ".internal", ".lan", ".home.arpa", ".intranet", ".corp"];
const TESTNET_HOST_RE = /(?:^|[.-])(?:testnet|sepolia|holesky|hoodi|goerli|devnet|fork|anvil|hardhat)(?:[.-]|$)/i;

// ------------------------------------------------------------------------------------------------- small pure helpers
export function sha256Hex(data) {
  return crypto.createHash("sha256").update(data).digest("hex");
}

function normalizedSourceSha256(absPath) {
  return sha256Hex(Buffer.from(fs.readFileSync(absPath, "utf-8").replace(/\r\n/g, "\n"), "utf-8"));
}

/** JSON with sorted keys and BigInt as decimal strings: the same plan always hashes to the same planSha256. */
export function stableStringify(value) {
  const norm = (v) => {
    if (typeof v === "bigint") return v.toString();
    if (Array.isArray(v)) return v.map(norm);
    if (v && typeof v === "object") return Object.fromEntries(Object.keys(v).sort().map((k) => [k, norm(v[k])]));
    return v;
  };
  return JSON.stringify(norm(value));
}

const jsonOut = (doc) => JSON.stringify(doc, (_k, v) => (typeof v === "bigint" ? v.toString() : v), 2);
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function addressOrNull(value) {
  const s = String(value ?? "").trim();
  return ethers.isAddress(s) ? ethers.getAddress(s) : null;
}

/** Why `url` may not carry a mainnet deployment, or null. https:443, public DNS name, no userinfo / fragment / testnet host. */
export function deployRpcUrlProblem(url) {
  let u;
  try {
    u = new URL(String(url ?? "").trim());
  } catch {
    return "RPC_URL_INVALID";
  }
  if (u.protocol !== "https:") return "RPC_URL_NOT_HTTPS";
  if (u.username || u.password) return "RPC_URL_USERINFO_FORBIDDEN";
  if (u.hash) return "RPC_URL_FRAGMENT_FORBIDDEN";
  if (u.port && u.port !== "443") return "RPC_PORT_FORBIDDEN";
  const host = u.hostname.toLowerCase();
  if (!host || host.endsWith(".")) return "RPC_URL_INVALID";
  if (host.startsWith("[") || /^[0-9.]+$/.test(host) || /^(?:0x[0-9a-f]*|\d+)$/.test(host.split(".").pop())) return "SSRF_IP_LITERAL_REFUSED";
  if (host === "localhost" || !host.includes(".") || LOCAL_SUFFIXES.some((s) => host.endsWith(s))) return "SSRF_PRIVATE_HOSTNAME";
  if (TESTNET_HOST_RE.test(host)) return "TESTNET_RPC_HOST_REFUSED";
  return null;
}

/** Host only (the path or query may embed a provider key). */
export function redactRpcUrl(url) {
  try {
    return `https://${new URL(String(url)).hostname}/…`;
  } catch {
    return "(invalid url)";
  }
}

export function chainProblem(chainId, target = null) {
  if (!Number.isSafeInteger(chainId) || chainId <= 0) return "CHAIN_ID_INVALID";
  if (KNOWN_TESTNET_CHAINS[chainId]) return `TESTNET_CHAIN_REFUSED: ${chainId} (${KNOWN_TESTNET_CHAINS[chainId]})`;
  if (!ALLOWED_MAINNET_CHAINS[chainId]) return `CHAIN_NOT_ALLOWLISTED: ${chainId}`;
  if (target && !TARGETS[target].chains.includes(chainId)) return `CHAIN_NOT_ALLOWED_FOR_TARGET: ${target} deploys only on ${TARGETS[target].chains.join(",")}`;
  return null;
}

export function targetKeys(target) {
  if (target === "both") return ["v3", "atom"];
  if (target === "v3" || target === "atom") return [target];
  throw new Error(`TARGET_INVALID: ${String(target).slice(0, 16)} (v3|atom|both)`);
}

// ------------------------------------------------------------------------------------------------- CLI arguments
export function parseDeployArgs(argv) {
  const value = (flag) => {
    const i = argv.indexOf(flag);
    return i >= 0 ? argv[i + 1] : undefined;
  };
  const broadcast = argv.includes("--broadcast");
  if (broadcast && argv.includes("--dry-run")) throw new Error("CONFLICTING_MODE: pass --dry-run or --broadcast, not both");
  const chainRaw = value("--chain-id") ?? String(HYPEREVM_CHAIN_ID);
  if (!/^\d{1,12}$/.test(String(chainRaw))) throw new Error("CHAIN_ID_INVALID: --chain-id must be a positive integer");
  return {
    broadcast,
    dryRun: !broadcast,
    target: value("--target") ?? "both",
    chainId: Number(chainRaw),
    json: argv.includes("--json"),
    compile: argv.includes("--compile"),
    artifactsDir: value("--artifacts-dir") ? path.resolve(value("--artifacts-dir")) : ARTIFACTS_DIR,
    outDir: value("--out-dir") ? path.resolve(value("--out-dir")) : DEFAULT_OUT_DIR,
  };
}

// ------------------------------------------------------------------------------------------------- config validation
/**
 * Pure (no network): validates arming, keys, cold-key separation, chain and RPC. Returns { ok, errors, warnings, config }.
 * config never contains the private key, only the address derived from it.
 */
export function validateDeployConfig({ env = process.env, broadcast = false, target = "both", chainId = HYPEREVM_CHAIN_ID } = {}) {
  const errors = [];
  const warnings = [];
  let keys = [];
  try {
    keys = targetKeys(target);
  } catch (err) {
    errors.push(err.message);
  }
  const cp = chainProblem(chainId);
  if (cp) errors.push(cp);
  for (const k of keys) {
    const p = chainProblem(chainId, k);
    if (p && !cp) errors.push(p);
  }

  const rawKey = String(env.APEX_DEPLOYER_KEY ?? "").trim();
  let deployer = null;
  if (rawKey) {
    const norm = rawKey.startsWith("0x") ? rawKey : `0x${rawKey}`;
    if (/^0x[0-9a-fA-F]{64}$/.test(norm)) {
      try {
        deployer = new ethers.Wallet(norm).address;
      } catch {
        deployer = null;
      }
    }
    if (!deployer) errors.push("DEPLOYER_KEY_INVALID: APEX_DEPLOYER_KEY is not a valid 32-byte secp256k1 key");
    else if (!broadcast) warnings.push("APEX_DEPLOYER_KEY is set during a dry run: scrub it from the environment when not deploying");
  } else if (broadcast) {
    errors.push("DEPLOYER_KEY_MISSING: APEX_DEPLOYER_KEY is required for --broadcast");
  }
  if (broadcast && env.APEX_DEPLOY_ARMED !== "1") errors.push("DEPLOY_NOT_ARMED: --broadcast requires APEX_DEPLOY_ARMED=1 exactly");

  const roles = {};
  for (const [name, envName] of [["owner", "APEX_OWNER_ADDRESS"], ["treasury", "APEX_TREASURY_ADDRESS"], ["operator", "APEX_OPERATOR_ADDRESS"]]) {
    const raw = String(env[envName] ?? "").trim();
    if (!raw) {
      roles[name] = null;
      (broadcast ? errors : warnings).push(`${name.toUpperCase()}_ADDRESS_MISSING: ${envName} is not set`);
      continue;
    }
    const a = addressOrNull(raw);
    if (!a) errors.push(`${name.toUpperCase()}_ADDRESS_INVALID: ${envName} is not an address`);
    else if (a === ethers.ZeroAddress) errors.push(`${name.toUpperCase()}_ADDRESS_ZERO: ${envName} is the zero address`);
    roles[name] = a && a !== ethers.ZeroAddress ? a : null;
  }
  // Cold-key separation: all 4 roles (cold owner, cold treasury, hot operator, single-shot deployer) must be pairwise distinct.
  const pairs = [
    ["owner", "treasury"], ["owner", "operator"], ["treasury", "operator"],
    ["owner", "deployer"], ["treasury", "deployer"], ["operator", "deployer"],
  ];
  const all = { ...roles, deployer };
  for (const [a, b] of pairs) {
    if (all[a] && all[b] && all[a] === all[b]) errors.push(`COLD_KEY_SEPARATION: ${a} equals ${b} (${all[a]})`);
  }

  let perTxBidCapWei = 0n;
  let dailyBidCapWei = 0n;
  if (keys.includes("atom")) {
    const per = String(env.APEX_ATOM_PER_TX_BID_CAP_WEI ?? "0").trim();
    const day = String(env.APEX_ATOM_DAILY_BID_CAP_WEI ?? "0").trim();
    if (!UINT_RE.test(per) || !UINT_RE.test(day)) errors.push("ATOM_BID_CAP_INVALID: bid caps must be non-negative integer wei");
    else {
      perTxBidCapWei = BigInt(per);
      dailyBidCapWei = BigInt(day);
      if (perTxBidCapWei > dailyBidCapWei) errors.push("ATOM_BID_CAP_INVALID: per-tx cap exceeds the daily cap");
      if (dailyBidCapWei === 0n) warnings.push("Atom bid caps are 0: the adapter cannot pay any bid until the cold owner calls configure()");
    }
  }

  const rpcUrl = String(env.APEX_V3_DEPLOY_RPC_URL ?? (chainId === HYPEREVM_CHAIN_ID ? env.APEX_HYPEREVM_RPC_URL ?? HYPEREVM_PUBLIC_RPC : "")).trim();
  if (broadcast) {
    if (!rpcUrl) errors.push("RPC_URL_MISSING: set APEX_V3_DEPLOY_RPC_URL for this chain");
    else {
      const p = deployRpcUrlProblem(rpcUrl);
      if (p) errors.push(p);
    }
  }
  const capGwei = String(env.APEX_MAX_GAS_GWEI ?? "2").trim();
  if (!/^\d{1,6}(?:\.\d{1,9})?$/.test(capGwei) || Number(capGwei) <= 0) errors.push("MAX_GAS_GWEI_INVALID: APEX_MAX_GAS_GWEI must be a positive decimal");

  return {
    ok: errors.length === 0,
    errors,
    warnings,
    config: {
      mode: broadcast ? "DEPLOY_LIVE" : "DEPLOY_DRY_RUN",
      targets: keys,
      chainId,
      chainName: ALLOWED_MAINNET_CHAINS[chainId] ?? null,
      bigBlocks: chainId === HYPEREVM_CHAIN_ID,
      owner: roles.owner ?? null,
      treasury: roles.treasury ?? null,
      operator: roles.operator ?? null,
      deployer,
      perTxBidCapWei,
      dailyBidCapWei,
      rpcUrl: rpcUrl || null,
      rpcHost: rpcUrl ? redactRpcUrl(rpcUrl) : null,
      maxGasGwei: capGwei,
    },
  };
}

// ------------------------------------------------------------------------------------------------- artifacts
/**
 * SHA-256 of the artifact's creation bytecode string (the same definition the v2 compile and launch lock use). Refuses a
 * malformed bytecode and an artifact whose recorded bytecodeSha256 / deployedBytecodeKeccak does not match its bytes.
 */
export function computeArtifactBytecodeSha256(artifactOrPath) {
  const artifact = typeof artifactOrPath === "string" ? JSON.parse(fs.readFileSync(artifactOrPath, "utf-8")) : artifactOrPath;
  if (!artifact || typeof artifact.bytecode !== "string" || !HEX_BYTES_RE.test(artifact.bytecode)) {
    throw new Error("ARTIFACT_BYTECODE_INVALID: creation bytecode must be non-empty 0x hex");
  }
  const sha = sha256Hex(Buffer.from(artifact.bytecode, "utf-8"));
  if (artifact.bytecodeSha256 != null && artifact.bytecodeSha256 !== sha) {
    throw new Error(`ARTIFACT_BYTECODE_TAMPERED: recorded ${String(artifact.bytecodeSha256).slice(0, 12)}, actual ${sha.slice(0, 12)}`);
  }
  if (artifact.deployedBytecode != null) {
    if (typeof artifact.deployedBytecode !== "string" || !HEX_BYTES_RE.test(artifact.deployedBytecode)) {
      throw new Error("ARTIFACT_RUNTIME_INVALID: deployedBytecode must be non-empty 0x hex");
    }
    if (artifact.deployedBytecodeKeccak != null && ethers.keccak256(artifact.deployedBytecode) !== artifact.deployedBytecodeKeccak) {
      throw new Error("ARTIFACT_RUNTIME_TAMPERED: deployedBytecodeKeccak does not match deployedBytecode");
    }
  }
  return sha;
}

/** Loads and checks an artifact: contract name, ABI, bytecode hashes, EIP-170 size and that it was built from the current source. */
export function loadDeployArtifact(targetKey, { artifactsDir = ARTIFACTS_DIR, root = ROOT } = {}) {
  const t = TARGETS[targetKey];
  if (!t) throw new Error(`TARGET_INVALID: ${targetKey}`);
  const file = path.join(artifactsDir, t.artifactFile);
  if (!fs.existsSync(file)) throw new Error(`ARTIFACT_MISSING: mev_bot/artifacts/${t.artifactFile} (run with --compile)`);
  const artifact = JSON.parse(fs.readFileSync(file, "utf-8"));
  if (artifact.contractName !== t.contractName) throw new Error(`ARTIFACT_CONTRACT_MISMATCH: ${artifact.contractName} is not ${t.contractName}`);
  if (!Array.isArray(artifact.abi) || !artifact.abi.some((e) => e.type === "constructor")) throw new Error("ARTIFACT_ABI_INVALID: no constructor in the ABI");
  computeArtifactBytecodeSha256(artifact);
  if (typeof artifact.deployedBytecode !== "string") throw new Error("ARTIFACT_RUNTIME_INVALID: deployedBytecode missing");
  if ((artifact.deployedBytecode.length - 2) / 2 > EIP170_MAX_DEPLOYED_BYTES) throw new Error("ARTIFACT_TOO_LARGE: runtime exceeds EIP-170");
  if (!artifact.deployedBytecodeKeccak) throw new Error("ARTIFACT_RUNTIME_KECCAK_MISSING");
  const src = path.join(root, t.sourcePath);
  if (!fs.existsSync(src)) throw new Error(`SOURCE_MISSING: ${t.sourcePath}`);
  if (artifact.sourceSha256 !== normalizedSourceSha256(src)) throw new Error(`ARTIFACT_STALE: ${t.artifactFile} was not compiled from the current ${t.sourcePath} (re-run --compile)`);
  return artifact;
}

function writeFileAtomic(file, text, mode) {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  const tmp = `${file}.${process.pid}.${crypto.randomBytes(4).toString("hex")}.tmp`;
  const fd = fs.openSync(tmp, "wx", mode);
  try {
    fs.writeSync(fd, text);
    fs.fsyncSync(fd);
  } finally {
    fs.closeSync(fd);
  }
  try {
    fs.renameSync(tmp, file);
  } catch (err) {
    fs.rmSync(tmp, { force: true });
    throw err;
  }
  try {
    fs.chmodSync(file, mode);
  } catch {
    // Windows keeps its ACLs; the POSIX mode is applied on Linux / the VPS
  }
}

/** Atomic (fsync + rename) mode-0600 JSON write. Refuses a document that contains `forbidden` text (e.g. the key). */
export function writeReceiptAtomic(file, doc, { forbidden = [] } = {}) {
  const text = jsonOut(doc) + "\n";
  for (const f of forbidden) {
    const s = String(f ?? "").replace(/^0x/i, "").toLowerCase();
    if (s.length >= 32 && text.toLowerCase().includes(s)) throw new Error("RECEIPT_CONTAINS_SECRET: refusing to write");
  }
  writeFileAtomic(file, text, 0o600);
  return file;
}

/** Offline compile of the V3 / Atom sources with the sealed kit's pinned solc 0.8.39 settings (writes artifacts only). */
export async function compileV3Artifacts({ targets = ["v3", "atom"], root = ROOT, artifactsDir = ARTIFACTS_DIR } = {}) {
  const { compileSources, COMPILER_SETTINGS } = await import("../compile_contract.mjs");
  const solc = (await import("solc")).default;
  const out = [];
  for (const key of targets) {
    const t = TARGETS[key];
    const source = fs.readFileSync(path.join(root, t.sourcePath), "utf-8");
    const fileName = path.basename(t.sourcePath);
    const { contracts, warnings } = compileSources({ [fileName]: source });
    const c = contracts?.[fileName]?.[t.contractName];
    if (!c || c.bytecode.length <= 2) throw new Error(`COMPILE_FAILED: no bytecode for ${t.contractName}`);
    const deployedBytes = (c.deployedBytecode.length - 2) / 2;
    if (deployedBytes > EIP170_MAX_DEPLOYED_BYTES) throw new Error(`ARTIFACT_TOO_LARGE: ${t.contractName} ${deployedBytes} bytes`);
    const artifact = {
      contractName: t.contractName,
      kitVersion: 3,
      sourcePath: t.sourcePath,
      compilerVersion: solc.version(),
      compilerSettings: COMPILER_SETTINGS,
      sourceSha256: sha256Hex(Buffer.from(source.replace(/\r\n/g, "\n"), "utf-8")),
      bytecodeSha256: sha256Hex(Buffer.from(c.bytecode, "utf-8")),
      deployedBytecodeKeccak: ethers.keccak256(c.deployedBytecode),
      deployedBytecodeBytes: deployedBytes,
      abi: c.abi,
      bytecode: c.bytecode,
      deployedBytecode: c.deployedBytecode,
    };
    writeFileAtomic(path.join(artifactsDir, t.artifactFile), JSON.stringify(artifact, null, 2) + "\n", 0o644);
    out.push({ target: key, contractName: t.contractName, deployedBytecodeBytes: deployedBytes, bytecodeSha256: artifact.bytecodeSha256, warnings: warnings.length });
  }
  return out;
}

// ------------------------------------------------------------------------------------------------- deterministic plans
function checkedRole(name, value) {
  const a = addressOrNull(value);
  if (!a || a === ethers.ZeroAddress) throw new Error(`${name.toUpperCase()}_ADDRESS_INVALID: ${name} must be a non-zero address`);
  return a;
}

function buildPlan(targetKey, artifact, chainId, args, constructorArgs) {
  const t = TARGETS[targetKey];
  const cp = chainProblem(chainId, targetKey);
  if (cp) throw new Error(cp);
  if (artifact?.contractName !== t.contractName) throw new Error(`ARTIFACT_CONTRACT_MISMATCH: expected ${t.contractName}`);
  const bytecodeSha256 = computeArtifactBytecodeSha256(artifact);
  const iface = new ethers.Interface(artifact.abi);
  const constructorArgsHex = iface.encodeDeploy(args);
  const data = ethers.concat([artifact.bytecode, constructorArgsHex]);
  const core = {
    schema: PLAN_SCHEMA,
    target: targetKey,
    contractName: t.contractName,
    chainId,
    chainName: ALLOWED_MAINNET_CHAINS[chainId],
    bigBlocks: chainId === HYPEREVM_CHAIN_ID,
    constructorArgs,
    constructorArgsHex,
    bytecodeSha256,
    deployedBytecodeKeccak: artifact.deployedBytecodeKeccak ?? null,
    sourceSha256: artifact.sourceSha256 ?? null,
    initCodeBytes: (data.length - 2) / 2,
    initCodeSha256: sha256Hex(Buffer.from(data.slice(2), "hex")),
    receiptFile: t.receiptFile,
  };
  return Object.freeze({ ...core, planSha256: sha256Hex(stableStringify(core)), data });
}

/** ApexAtomicFlashExecutorV3(owner, operator, treasury): pure, deterministic, no network. */
export function buildV3DeployPlan({ artifact, owner, operator, treasury, chainId = HYPEREVM_CHAIN_ID }) {
  const r = { owner: checkedRole("owner", owner), operator: checkedRole("operator", operator), treasury: checkedRole("treasury", treasury) };
  if (r.owner === r.operator || r.treasury === r.operator || r.owner === r.treasury) {
    throw new Error("COLD_KEY_SEPARATION: owner, treasury, and operator must be pairwise distinct");
  }
  return buildPlan("v3", artifact, chainId, [r.owner, r.operator, r.treasury], r);
}

/** ApexRedStoneAtomAdapter(owner, operator, treasury, perTxCap, dailyCap) on HyperEVM: pure, deterministic, no network. */
export function buildAtomDeployPlan({ artifact, owner, operator, treasury, perTxBidCapWei = 0n, dailyBidCapWei = 0n, chainId = HYPEREVM_CHAIN_ID }) {
  const r = { owner: checkedRole("owner", owner), operator: checkedRole("operator", operator), treasury: checkedRole("treasury", treasury) };
  if (r.owner === r.operator || r.treasury === r.operator || r.owner === r.treasury) {
    throw new Error("COLD_KEY_SEPARATION: owner, treasury, and operator must be pairwise distinct");
  }
  const per = BigInt(perTxBidCapWei);
  const day = BigInt(dailyBidCapWei);
  if (per < 0n || day < 0n || per > day) throw new Error("ATOM_BID_CAP_INVALID: 0 <= perTx <= daily");
  return buildPlan("atom", artifact, chainId, [r.owner, r.operator, r.treasury, per, day], {
    ...r, perTxBidCapWei: per.toString(), dailyBidCapWei: day.toString(),
  });
}

export function buildPlansFromConfig(config, artifacts) {
  return config.targets.map((k) =>
    k === "v3"
      ? buildV3DeployPlan({ artifact: artifacts.v3, owner: config.owner, operator: config.operator, treasury: config.treasury, chainId: config.chainId })
      : buildAtomDeployPlan({
        artifact: artifacts.atom, owner: config.owner, operator: config.operator, treasury: config.treasury,
        perTxBidCapWei: config.perTxBidCapWei, dailyBidCapWei: config.dailyBidCapWei, chainId: config.chainId,
      }));
}

// ------------------------------------------------------------------------------------------------- armed execution
function haltPresent(file) {
  try {
    fs.statSync(file);
    return true;
  } catch (err) {
    return err?.code !== "ENOENT";               // EACCES / EPERM / EBUSY fail closed
  }
}

async function defaultReadRoles(address, plan, provider) {
  const abi = ["function owner() view returns (address)", "function operator() view returns (address)", "function treasury() view returns (address)"];
  const c = new ethers.Contract(address, abi, provider);
  const [owner, operator, treasury] = await Promise.all([c.owner(), c.operator(), c.treasury()]);
  return { owner: ethers.getAddress(owner), operator: ethers.getAddress(operator), treasury: ethers.getAddress(treasury) };
}

export function sanitizeErrorText(err, forbidden = []) {
  let msg = String(err?.message || err);
  msg = msg.replace(/https?:\/\/[^\s"'<>]+/gi, (m) => redactRpcUrl(m));
  for (const secret of forbidden) {
    const s = String(secret || "").trim();
    if (s.length >= 8) {
      const bare = s.replace(/^0x/i, "");
      msg = msg.split(s).join("<REDACTED>").split(bare).join("<REDACTED>");
    }
  }
  return msg.slice(0, 600);
}

async function waitForCode(provider, address, sleepImpl, attempts = 6) {
  let code = "0x";
  for (let i = 0; i < attempts; i += 1) {
    code = await provider.getCode(address);
    if (code && code !== "0x") return code;
    if (i + 1 < attempts) await sleepImpl(250);
  }
  return code;
}

async function switchBigBlocksOff(setBigBlocksImpl, wallet, log, forbidden = []) {
  let lastErr = null;
  for (let i = 1; i <= BIG_BLOCK_OFF_ATTEMPTS; i += 1) {
    try {
      await setBigBlocksImpl(wallet, false, { broadcast: true, nonce: Date.now() + i });
      return { reverted: true, attempts: i, error: null };
    } catch (err) {
      lastErr = sanitizeErrorText(err, forbidden).slice(0, 160);
      log(`[V3 DEPLOY] big blocks off attempt ${i}/${BIG_BLOCK_OFF_ATTEMPTS} failed: ${lastErr}`);
    }
  }
  return { reverted: false, attempts: BIG_BLOCK_OFF_ATTEMPTS, error: lastErr };
}

/**
 * Sends the plans in order from `wallet` (an ethers Signer bound to `provider`). Injected dependencies keep it testable:
 * setBigBlocksImpl(wallet, enable, opts), readRoles(address, plan, provider), sleepImpl(ms). Returns the receipts written.
 */
export async function executeLiveDeploy({
  plans, wallet, provider, chainId, outDir = DEFAULT_OUT_DIR, fees, setBigBlocksImpl, readRoles = defaultReadRoles,
  sleepImpl = sleep, waitMs = DEPLOY_WAIT_MS, haltFiles = DEFAULT_HALT_FILES, forbidden = [], log = console.log,
}) {
  if (!Array.isArray(plans) || plans.length === 0) throw new Error("NO_PLANS");
  const halt = haltFiles.find((f) => haltPresent(f));
  if (halt) throw new Error(`HALT_FILE_PRESENT: ${path.basename(path.dirname(halt))}/${path.basename(halt)} — refusing deploy`);
  for (const p of plans) {
    if (p.chainId !== chainId) throw new Error(`PLAN_CHAIN_MISMATCH: ${p.target}`);
    if (fs.existsSync(path.join(outDir, p.receiptFile))) {
      throw new Error(`ALREADY_DEPLOYED: ${p.receiptFile} exists (single shot; move it aside only if you intend a second deployment)`);
    }
  }
  const bigBlocks = chainId === HYPEREVM_CHAIN_ID;
  if (bigBlocks && typeof setBigBlocksImpl !== "function") throw new Error("BIG_BLOCKS_TOGGLE_MISSING");
  fs.mkdirSync(outDir, { recursive: true });
  const lockFile = path.join(outDir, "deploy_v3_and_atom.lock");
  let lockFd;
  try {
    lockFd = fs.openSync(lockFile, "wx", 0o600);
  } catch {
    throw new Error("DEPLOY_LOCKED: another deploy run holds deploy_v3_and_atom.lock (remove it only if no run is active)");
  }
  const from = ethers.getAddress(await wallet.getAddress());
  const results = [];
  let bigOn = false;
  let bigOff = { reverted: !bigBlocks, attempts: 0, error: null };
  try {
    const nonce0 = await provider.getTransactionCount(from, "pending");
    const prepared = [];
    let totalCost = 0n;
    for (let i = 0; i < plans.length; i += 1) {
      const est = BigInt(await provider.estimateGas({ from, data: plans[i].data }));
      const gasLimit = (est * GAS_HEADROOM_PCT) / 100n;
      totalCost += gasLimit * BigInt(fees.maxFeePerGas);
      prepared.push({ plan: plans[i], nonce: nonce0 + i, gasLimit, predicted: ethers.getCreateAddress({ from, nonce: nonce0 + i }) });
    }
    const balance = BigInt(await provider.getBalance(from));
    if (balance < totalCost) throw new Error(`INSUFFICIENT_GAS: deployer balance ${balance} wei < worst-case cost ${totalCost} wei`);

    if (bigBlocks) {
      log("[V3 DEPLOY] HyperEVM: switching the deployer to big blocks for the deployment...");
      bigOn = true;                                   // set first: a toggle that half-succeeded is still reverted in finally
      await setBigBlocksImpl(wallet, true, { broadcast: true });
      await sleepImpl(BIG_BLOCK_SETTLE_MS);
    }
    for (const step of prepared) {
      const tx = await wallet.sendTransaction({
        data: step.plan.data, gasLimit: step.gasLimit, nonce: step.nonce, chainId, type: 2,
        maxFeePerGas: BigInt(fees.maxFeePerGas), maxPriorityFeePerGas: BigInt(fees.maxPriorityFeePerGas),
      });
      // Tracked from the moment it is on the wire: a sent-but-unconfirmed deployment still gets a receipt (lookup first, never resend).
      const entry = { step, txHash: tx.hash, receipt: null };
      results.push(entry);
      log(`[V3 DEPLOY] ${step.plan.contractName}: tx ${tx.hash} -> ${step.predicted}; waiting up to ${waitMs / 1000}s...`);
      const receipt = await provider.waitForTransaction(tx.hash, 1, waitMs);
      if (!receipt || Number(receipt.status) !== 1) throw new Error(`DEPLOY_NOT_CONFIRMED: ${step.plan.contractName} status ${receipt?.status ?? "timeout"}, tx ${tx.hash}`);
      const addr = receipt.contractAddress ? ethers.getAddress(receipt.contractAddress) : null;
      if (addr !== step.predicted) throw new Error(`DEPLOY_ADDRESS_MISMATCH: ${addr} != predicted ${step.predicted}`);
      entry.receipt = receipt;
    }
  } finally {
    if (bigOn) {
      bigOff = await switchBigBlocksOff(setBigBlocksImpl, wallet, log, forbidden);
      if (bigOff.reverted) log("[V3 DEPLOY] big blocks switched OFF: the hot keys use fast small blocks again.");
      else log("[V3 DEPLOY] WARNING: big blocks could NOT be switched off. Run now: APEX_DEPLOY_ARMED=1 node mev_bot/hl_big_blocks.mjs --off --broadcast");
    }
    try {
      // Persist every already-confirmed contract's receipt even if a later target in `--target both` failed,
      // preserving single-shot duplicate-deployment protection across partial failures.
      for (const entry of results) {
        if (entry.writtenPath) continue;
        const { step, txHash, receipt } = entry;
        const { plan } = step;
        let verified = { runtimeBytecodeMatchesArtifact: false, ownerOk: false, operatorOk: false, treasuryOk: false };
        if (receipt) try {
          const code = await waitForCode(provider, step.predicted, sleepImpl);
          const roles = await readRoles(step.predicted, plan, provider);
          verified = {
            runtimeBytecodeMatchesArtifact: Boolean(code && code !== "0x") && ethers.keccak256(code) === plan.deployedBytecodeKeccak,
            ownerOk: roles.owner === plan.constructorArgs.owner,
            operatorOk: roles.operator === plan.constructorArgs.operator,
            treasuryOk: roles.treasury === plan.constructorArgs.treasury,
          };
        } catch {
          // Leave verified flags false while still writing the receipt for single-shot forensics.
        }
        const doc = {
          schema: RECEIPT_SCHEMA,
          kitVersion: 3,
          target: plan.target,
          contractName: plan.contractName,
          chainId,
          chainName: plan.chainName,
          contractAddress: step.predicted,
          txHash,
          status: receipt ? "CONFIRMED" : "SENT_UNCONFIRMED",
          blockNumber: receipt?.blockNumber ?? null,
          gasUsed: receipt?.gasUsed != null ? BigInt(receipt.gasUsed).toString() : null,
          deployerAddress: from,
          ownerAddress: plan.constructorArgs.owner,
          treasuryAddress: plan.constructorArgs.treasury,
          operatorAddress: plan.constructorArgs.operator,
          constructorArgs: plan.constructorArgs,
          bytecodeSha256: plan.bytecodeSha256,
          deployedBytecodeKeccak: plan.deployedBytecodeKeccak,
          initCodeSha256: plan.initCodeSha256,
          planSha256: plan.planSha256,
          bigBlocks: { used: bigBlocks, revertedToSmall: bigOff.reverted },
          verified,
        };
        entry.verified = verified;
        entry.writtenPath = writeReceiptAtomic(path.join(outDir, plan.receiptFile), doc, { forbidden });
      }
    } finally {
      try {
        fs.closeSync(lockFd);
      } finally {
        fs.rmSync(lockFile, { force: true });
      }
    }
  }

  const written = results.map((e) => e.writtenPath);
  for (const entry of results) {
    if (!Object.values(entry.verified || {}).every(Boolean)) {
      throw new Error(`POST_DEPLOY_VERIFICATION_FAILED: ${entry.step.plan.contractName} at ${entry.step.predicted} — do not arm; see ${entry.step.plan.receiptFile}`);
    }
  }
  if (bigBlocks && !bigOff.reverted) throw new Error(`BIG_BLOCKS_STILL_ON: ${bigOff.error ?? "unknown"} — contracts deployed, receipts written`);
  return { receipts: written, bigBlocks: { used: bigBlocks, revertedToSmall: bigOff.reverted } };
}

export async function computeFeeCaps(provider, capGwei) {
  const capWei = ethers.parseUnits(String(capGwei), "gwei");
  const fee = await provider.getFeeData();
  const baseNow = (await provider.getBlock("latest"))?.baseFeePerGas ?? fee.gasPrice ?? 0n;
  if (baseNow > capWei) throw new Error(`BASE_FEE_ABOVE_CAP: ${baseNow} wei > APEX_MAX_GAS_GWEI; not deploying now`);
  const maxFeePerGas = fee.maxFeePerGas && fee.maxFeePerGas < capWei ? fee.maxFeePerGas : capWei;
  const maxPriorityFeePerGas = fee.maxPriorityFeePerGas && fee.maxPriorityFeePerGas < maxFeePerGas ? fee.maxPriorityFeePerGas : 0n;
  return { maxFeePerGas, maxPriorityFeePerGas };
}

// ------------------------------------------------------------------------------------------------- CLI
function publicPlan(p) {
  const { data, ...rest } = p;
  return rest;
}

async function main(argv = process.argv.slice(2), env = process.env) {
  const args = parseDeployArgs(argv);
  if (args.compile) {
    const built = await compileV3Artifacts({ targets: targetKeys(args.target), artifactsDir: args.artifactsDir });
    console.log(jsonOut({ mode: "COMPILE", artifacts: built }));
    return 0;
  }
  const v = validateDeployConfig({ env, broadcast: args.broadcast, target: args.target, chainId: args.chainId });
  const errors = [...v.errors];
  const artifacts = {};
  for (const k of v.config.targets) {
    try {
      artifacts[k] = loadDeployArtifact(k, { artifactsDir: args.artifactsDir });
    } catch (err) {
      errors.push(String(err?.message || err));
    }
  }
  let plans = [];
  const rolesReady = v.config.owner && v.config.operator && v.config.treasury;
  if (errors.length === 0 && rolesReady) {
    try {
      plans = buildPlansFromConfig(v.config, artifacts);
    } catch (err) {
      errors.push(String(err?.message || err));
    }
  }
  const { rpcUrl, ...publicConfig } = v.config;
  const report = {
    mode: v.config.mode,
    liveBroadcast: false,
    ok: errors.length === 0,
    errors,
    warnings: v.warnings,
    config: publicConfig,
    plans: plans.map(publicPlan),
  };

  if (!args.broadcast) {
    if (args.json) console.log(jsonOut(report));
    else {
      console.log("================================================================================");
      console.log(`APEX MEV KIT v3 — V3 EXECUTOR + REDSTONE ATOM ADAPTER DEPLOY PLAN (DRY RUN, chain ${args.chainId})`);
      console.log("================================================================================");
      for (const p of report.plans) console.log(`  ${p.contractName.padEnd(26)} initCode sha256 ${p.initCodeSha256.slice(0, 16)}… plan ${p.planSha256.slice(0, 16)}…`);
      for (const e of errors) console.log(`  ERROR: ${e}`);
      for (const w of v.warnings) console.log(`  WARN:  ${w}`);
      console.log("\nLive (owner only, cold owner/treasury offline): APEX_DEPLOY_ARMED=1 node mev_bot/v3/deploy_v3_and_atom.mjs --broadcast --target both");
    }
    return errors.length === 0 ? 0 : 1;
  }

  // ------------------------------------------------------------------------------------------- ARMED LIVE DEPLOYMENT
  const { verifyV3Seal, loadV2Verifier } = await import("./verify_v3_seal.mjs");
  const seal = verifyV3Seal({
    requireArtifact: true,
    artifactsDir: args.artifactsDir,
    v2Verify: await loadV2Verifier(),
    v2RequireArtifact: false,
  });
  if (!seal.ok || !seal.v2LaunchLock?.checked || !seal.v2LaunchLock?.ok) {
    errors.push(`V3_SEAL_NOT_VERIFIED: ${seal.errors.slice(0, 4).join("; ") || "v2 launch lock unchecked"}`);
  }
  if (errors.length || plans.length === 0) {
    throw new Error(`CONSTITUTIONAL_GUARD: refusing --broadcast — ${errors.length ? errors.join("; ") : "no plan (roles missing)"}`);
  }
  const provider = new ethers.JsonRpcProvider(rpcUrl, args.chainId, { staticNetwork: true });
  const remoteChain = Number(BigInt(await provider.send("eth_chainId", [])));
  if (remoteChain !== args.chainId) throw new Error(`CHAIN_ID_MISMATCH: RPC ${redactRpcUrl(rpcUrl)} serves ${remoteChain}, expected ${args.chainId}`);
  const rawKey = String(env.APEX_DEPLOYER_KEY).trim();
  const wallet = new ethers.Wallet(rawKey.startsWith("0x") ? rawKey : `0x${rawKey}`, provider);
  const fees = await computeFeeCaps(provider, v.config.maxGasGwei);
  const { setBigBlocks } = await import("../hl_big_blocks.mjs");
  const res = await executeLiveDeploy({
    plans, wallet, provider, chainId: args.chainId, outDir: args.outDir, fees, setBigBlocksImpl: setBigBlocks, forbidden: [rawKey],
  });
  console.log("================================================================================");
  console.log("DEPLOY VERIFIED — receipts (mode 0600):");
  for (const r of res.receipts) console.log(`  ${path.relative(ROOT, r)}`);
  console.log("================================================================================");
  if (plans.some((p) => p.target === "atom")) {
    console.log("Atom adapter: the COLD owner must still call configure(operator, treasury, executor, perTxCap, dailyCap),");
    console.log("setAllowedRelay() and setProfitTokenFloor() before any bid can be paid.");
  }
  console.log("\n!!! SCRUB APEX_DEPLOYER_KEY NOW: remove it from mev_bot/.env and the shell environment (unset / Remove-Item Env:).");
  return 0;
}

if (process.argv[1] && path.resolve(process.argv[1]) === __filename) {
  main().then(
    (code) => process.exit(code),
    (err) => {
      const secrets = [process.env.APEX_DEPLOYER_KEY].filter(Boolean);
      console.error("[V3 DEPLOY ERR]", sanitizeErrorText(err, secrets));
      process.exit(1);
    },
  );
}
