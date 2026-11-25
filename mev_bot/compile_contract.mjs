/**
 * APEX Wave 28 — Offline Solidity Compiler for contracts/ApexAtomicFlashExecutor.sol.
 *
 * Compiles with solc (optimizer enabled) and writes verified ABI + EVM bytecode to
 * `mev_bot/artifacts/ApexAtomicFlashExecutor.json`. Strictly offline and zero-key.
 */

import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import solc from "solc";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(__dirname, "..");
const CONTRACT_NAME = "ApexAtomicFlashExecutor";
const CONTRACT_FILE = `${CONTRACT_NAME}.sol`;
const SOL_PATH = path.join(ROOT, "contracts", CONTRACT_FILE);
const ARTIFACTS_DIR = path.join(__dirname, "artifacts");
const OUT_PATH = path.join(ARTIFACTS_DIR, `${CONTRACT_NAME}.json`);

export function compileContract() {
  if (!fs.existsSync(SOL_PATH)) {
    throw new Error(`Contract source not found: ${SOL_PATH}`);
  }
  const source = fs.readFileSync(SOL_PATH, "utf-8");
  const input = {
    language: "Solidity",
    sources: {
      [CONTRACT_FILE]: { content: source },
    },
    settings: {
      optimizer: { enabled: true, runs: 200 },
      viaIR: false,
      evmVersion: "paris",
      outputSelection: {
        "*": {
          "*": ["abi", "evm.bytecode.object", "evm.deployedBytecode.object"],
        },
      },
    },
  };

  const output = JSON.parse(solc.compile(JSON.stringify(input)));
  const errors = (output.errors || []).filter((e) => e.severity === "error");
  const warnings = (output.errors || []).filter((e) => e.severity === "warning");

  if (errors.length > 0) {
    const msg = errors.map((e) => e.formattedMessage || e.message).join("\n");
    throw new Error(`Solidity compilation failed:\n${msg}`);
  }

  const compiled = output.contracts?.[CONTRACT_FILE]?.[CONTRACT_NAME];
  if (!compiled?.evm?.bytecode?.object) {
    throw new Error(`Missing bytecode for ${CONTRACT_NAME} in solc output.`);
  }

  const bytecode = "0x" + compiled.evm.bytecode.object;
  const deployedBytecode = "0x" + (compiled.evm.deployedBytecode?.object || "");
  const deployedBytes = Math.floor((deployedBytecode.length - 2) / 2);
  if (deployedBytes > 24576) {
    throw new Error(`Deployed bytecode ${deployedBytes} bytes exceeds EIP-170 24,576-byte limit.`);
  }

  const artifact = {
    contractName: CONTRACT_NAME,
    sourcePath: `contracts/${CONTRACT_FILE}`,
    compilerVersion: solc.version(),
    compiledAtUtc: new Date().toISOString(),
    sourceSha256: crypto.createHash("sha256").update(source).digest("hex"),
    bytecodeSha256: crypto.createHash("sha256").update(bytecode).digest("hex"),
    deployedBytecodeBytes: deployedBytes,
    abi: compiled.abi,
    bytecode,
  };

  fs.mkdirSync(ARTIFACTS_DIR, { recursive: true });
  fs.writeFileSync(OUT_PATH, JSON.stringify(artifact, null, 2) + "\n", "utf-8");

  return { artifact, warnings };
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const { artifact, warnings } = compileContract();
  console.log("================================================================================");
  console.log(`APEX SOLC BUILD PASS — ${artifact.contractName}`);
  console.log("================================================================================");
  console.log(`Compiler:          ${artifact.compilerVersion}`);
  console.log(`Deployed Size:     ${artifact.deployedBytecodeBytes} / 24576 bytes`);
  console.log(`ABI Entries:       ${artifact.abi.length}`);
  console.log(`Bytecode SHA-256:  ${artifact.bytecodeSha256.slice(0, 16)}...`);
  console.log(`Artifact Saved:    mev_bot/artifacts/${CONTRACT_NAME}.json`);
  if (warnings.length > 0) {
    console.log(`Warnings (${warnings.length}):`);
    for (const w of warnings) console.log("  -", w.message);
  }
}
