/**
 * APEX MEV kit v2 — offline Solidity compiler for contracts/ApexAtomicFlashExecutor.sol.
 *
 * Compiles with the exact pinned solc (package.json "solc": "0.8.39", optimizer 200 runs, evmVersion paris) and
 * writes ABI, creation bytecode, runtime (deployed) bytecode and their hashes to
 * mev_bot/artifacts/ApexAtomicFlashExecutor.json. A different compiler version is refused, because the launch lock
 * binds the bytecode hash and the keeper compares the on-chain runtime code with deployedBytecodeKeccak.
 * Strictly offline, zero keys.
 */

import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import solc from "solc";
import { keccak256 } from "ethers";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(__dirname, "..");
const CONTRACT_NAME = "ApexAtomicFlashExecutor";
const CONTRACT_FILE = `${CONTRACT_NAME}.sol`;
const SOL_PATH = path.join(ROOT, "contracts", CONTRACT_FILE);
const ARTIFACTS_DIR = path.join(__dirname, "artifacts");
const OUT_PATH = path.join(ARTIFACTS_DIR, `${CONTRACT_NAME}.json`);

export const PINNED_SOLC = "0.8.39";
export const COMPILER_SETTINGS = Object.freeze({
  optimizer: { enabled: true, runs: 200 },
  viaIR: false,
  evmVersion: "paris",
});

/** Compile a {fileName: source} map. Returns {fileName: {contractName: {abi, bytecode, deployedBytecode}}}. */
export function compileSources(sources) {
  if (!solc.version().startsWith(`${PINNED_SOLC}+`)) {
    throw new Error(`solc ${solc.version()} is not the pinned ${PINNED_SOLC}: run npm ci in mev_bot/`);
  }
  const input = {
    language: "Solidity",
    sources: Object.fromEntries(Object.entries(sources).map(([k, content]) => [k, { content }])),
    settings: {
      ...COMPILER_SETTINGS,
      outputSelection: { "*": { "*": ["abi", "evm.bytecode.object", "evm.deployedBytecode.object", "storageLayout"] } },
    },
  };
  const output = JSON.parse(solc.compile(JSON.stringify(input)));
  const errors = (output.errors || []).filter((e) => e.severity === "error");
  if (errors.length > 0) {
    throw new Error(`Solidity compilation failed:\n${errors.map((e) => e.formattedMessage || e.message).join("\n")}`);
  }
  const warnings = (output.errors || []).filter((e) => e.severity === "warning");
  const out = {};
  for (const [file, contracts] of Object.entries(output.contracts || {})) {
    out[file] = {};
    for (const [name, c] of Object.entries(contracts)) {
      out[file][name] = {
        abi: c.abi,
        bytecode: "0x" + (c.evm?.bytecode?.object || ""),
        deployedBytecode: "0x" + (c.evm?.deployedBytecode?.object || ""),
        storageLayout: c.storageLayout || null,
      };
    }
  }
  return { contracts: out, warnings };
}

export function compileContract() {
  if (!fs.existsSync(SOL_PATH)) throw new Error(`Contract source not found: ${SOL_PATH}`);
  const source = fs.readFileSync(SOL_PATH, "utf-8");
  const { contracts, warnings } = compileSources({ [CONTRACT_FILE]: source });
  const compiled = contracts?.[CONTRACT_FILE]?.[CONTRACT_NAME];
  if (!compiled || compiled.bytecode.length <= 2) throw new Error(`Missing bytecode for ${CONTRACT_NAME} in solc output.`);

  const deployedBytes = Math.floor((compiled.deployedBytecode.length - 2) / 2);
  if (deployedBytes > 24576) throw new Error(`Deployed bytecode ${deployedBytes} bytes exceeds the EIP-170 24,576-byte limit.`);

  const artifact = {
    contractName: CONTRACT_NAME,
    kitVersion: 2,
    sourcePath: `contracts/${CONTRACT_FILE}`,
    compilerVersion: solc.version(),
    compilerSettings: COMPILER_SETTINGS,
    compiledAtUtc: new Date().toISOString(),
    sourceSha256: crypto.createHash("sha256").update(source.replace(/\r\n/g, "\n")).digest("hex"),
    bytecodeSha256: crypto.createHash("sha256").update(compiled.bytecode).digest("hex"),
    deployedBytecodeKeccak: keccak256(compiled.deployedBytecode),
    deployedBytecodeBytes: deployedBytes,
    abi: compiled.abi,
    bytecode: compiled.bytecode,
    deployedBytecode: compiled.deployedBytecode,
    // slot numbers of the role / whitelist variables: the keeper uses them to simulate the exact bytecode
    // against live state through eth_call state overrides before the contract is deployed
    storageSlots: Object.fromEntries((compiled.storageLayout?.storage || []).map((v) => [v.label, { slot: Number(v.slot), offset: v.offset, type: v.type }])),
  };
  fs.mkdirSync(ARTIFACTS_DIR, { recursive: true });
  fs.writeFileSync(OUT_PATH, JSON.stringify(artifact, null, 2) + "\n", "utf-8");
  return { artifact, warnings };
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const { artifact, warnings } = compileContract();
  console.log("================================================================================");
  console.log(`APEX SOLC BUILD PASS — ${artifact.contractName} (kit v${artifact.kitVersion})`);
  console.log("================================================================================");
  console.log(`Compiler:            ${artifact.compilerVersion} (${artifact.compilerSettings.evmVersion}, ${artifact.compilerSettings.optimizer.runs} runs)`);
  console.log(`Deployed Size:       ${artifact.deployedBytecodeBytes} / 24576 bytes`);
  console.log(`ABI Entries:         ${artifact.abi.length}`);
  console.log(`Bytecode SHA-256:    ${artifact.bytecodeSha256.slice(0, 16)}...`);
  console.log(`Runtime keccak256:   ${artifact.deployedBytecodeKeccak.slice(0, 18)}...`);
  console.log(`Artifact Saved:      mev_bot/artifacts/${artifact.contractName}.json`);
  if (warnings.length > 0) {
    console.log(`Warnings (${warnings.length}):`);
    for (const w of warnings) console.log("  -", w.message);
  }
}
