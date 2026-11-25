/**
 * APEX Wave 28 — HyperEVM (Chain ID 999) Pre-Flight Verifier & 1-Command Deployer
 * for `contracts/ApexAtomicFlashExecutor.sol` (Zero Foundry required).
 *
 * Constitutional Safety Boundaries:
 *   - Default mode (`node mev_bot/deploy_executor.mjs`): 100% READ-ONLY DRY_RUN (`liveBroadcast: false`).
 *     Verifies Chain ID === 999, live gas, compiled bytecode, and on-chain bytecode for every
 *     initial whitelist contract without touching any private key.
 *   - Live deploy mode (`--broadcast`): HARD-REFUSES unless ALL of the following are true:
 *       1. `APEX_DEPLOY_ARMED=1`
 *       2. Valid 32-byte `APEX_DEPLOYER_KEY` in environment / `mev_bot/.env`
 *       3. Live Chain ID === 999 & all initial whitelist targets have verified bytecode
 *       4. Deployer wallet balance >= 0.005 HYPE
 *   - Never prints or writes private keys to disk or logs.
 */

import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { assertLaunchLockIntact, verifyLaunchLock } from "./verify_launch_lock.mjs";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(__dirname, "..");

// Optional dotenv load from mev_bot/.env (never fails if dotenv or .env is absent)
try {
  const dotenv = await import("dotenv");
  const envFile = path.join(__dirname, ".env");
  if (fs.existsSync(envFile)) {
    dotenv.config({ path: envFile, quiet: true });
  }
} catch {
  // Pure read-only preflight works even without node_modules installed.
}

const RPC_URL = process.env.APEX_HYPEREVM_RPC_URL || "https://rpc.hyperliquid.xyz/evm";
const VERIFIED_WHITELIST = [
  { name: "HyperLend_Pool_AaveV3", address: "0x00A89d7a5A02160f20150EbEA7a2b5E4879A1A8b" },
  { name: "ProjectX_UBTC_WHYPE_V3", address: "0x0D6ECB912b6ee160e95Bc198b618Acc1bCb92525" },
  { name: "HyperSwap_UBTC_WHYPE_V3", address: "0x3A36B04bcC1D5E2E303981eF643D2668E00b43e7" },
  { name: "ProjectX_UETH_WHYPE_V3", address: "0xaf80230eB13222DB743C21762f65A046bb5F5437" },
  { name: "Nest_UETH_WHYPE_Algebra", address: "0x998007a512531d9081e116F85605C40d41Abd4f1" },
];

async function rpc(method, params) {
  const res = await fetch(RPC_URL, {
    method: "POST",
    headers: { "Content-Type": "application/json", "User-Agent": "APEX-DeployPreflight/2.0" },
    body: JSON.stringify({ jsonrpc: "2.0", id: 1, method, params }),
    signal: AbortSignal.timeout(10000),
  });
  return res.json();
}

function loadCompiledArtifact() {
  const artifactPath = path.join(__dirname, "artifacts", "ApexAtomicFlashExecutor.json");
  if (!fs.existsSync(artifactPath)) return null;
  try {
    const parsed = JSON.parse(fs.readFileSync(artifactPath, "utf-8"));
    if (Array.isArray(parsed.abi) && typeof parsed.bytecode === "string" && parsed.bytecode.startsWith("0x")) {
      return parsed;
    }
  } catch {
    return null;
  }
  return null;
}

async function main() {
  const args = process.argv.slice(2);
  const wantBroadcast = args.includes("--broadcast");
  if (wantBroadcast && process.env.APEX_DEPLOY_ARMED !== "1") {
    throw new Error("CONSTITUTIONAL_GUARD: refusing --broadcast without APEX_DEPLOY_ARMED=1");
  }

  const solPath = path.join(ROOT, "contracts", "ApexAtomicFlashExecutor.sol");
  if (!fs.existsSync(solPath)) throw new Error(`Missing contract: ${solPath}`);

  const artifact = loadCompiledArtifact();
  const lockStatus = verifyLaunchLock({ requireArtifact: wantBroadcast });
  if (wantBroadcast && !lockStatus.ok) {
    throw new Error(`LAUNCH_LOCK_TAMPERED: refusing live deploy — ${lockStatus.errors.join("; ")}`);
  }
  const chainResp = await rpc("eth_chainId", []);
  const blkResp = await rpc("eth_blockNumber", []);
  const gasResp = await rpc("eth_gasPrice", []);
  const chainId = parseInt(chainResp?.result || "0x0", 16);
  const blockNum = parseInt(blkResp?.result || "0x0", 16);
  const gasGwei = +(parseInt(gasResp?.result || "0x0", 16) / 1e9).toFixed(4);
  if (chainId !== 999) throw new Error(`Expected HyperEVM Chain ID 999, got ${chainId}`);

  // Verify every initial whitelist target has real deployed bytecode on HyperEVM Chain 999
  const verified = [];
  for (const t of VERIFIED_WHITELIST) {
    const codeResp = await rpc("eth_getCode", [t.address, "latest"]);
    const codeLen = typeof codeResp?.result === "string" ? codeResp.result.length : 0;
    verified.push({ ...t, hasBytecode: codeLen > 4, codeHexLen: codeLen });
  }
  const allTargetsOk = verified.every((v) => v.hasBytecode);

  const depIdx = args.indexOf("--deployer");
  const deployerArg = depIdx >= 0 ? String(args[depIdx + 1] || "") : "<OWNER_GAS_WALLET_0x...>";

  let balanceHype = null;
  if (/^0x[0-9a-fA-F]{40}$/.test(deployerArg)) {
    const balResp = await rpc("eth_getBalance", [deployerArg, "latest"]);
    if (balResp?.result) {
      balanceHype = +(Number(BigInt(balResp.result) / 10n ** 12n) / 1e6).toFixed(4);
    }
  }

  // DRY_RUN pre-flight report (always default)
  if (!wantBroadcast) {
    const report = {
      asOfUtc: new Date().toISOString(),
      mode: "DEPLOY_PREFLIGHT_DRY_RUN",
      liveBroadcast: false,
      chainId,
      blockNumber: blockNum,
      gasGwei,
      contractPath: "contracts/ApexAtomicFlashExecutor.sol",
      artifactCompiled: Boolean(artifact),
      launchLockVerified: lockStatus.ok,
      deployedBytecodeBytes: artifact ? artifact.deployedBytecodeBytes : null,
      estDeployGasUsd: +(2_200_000 * gasGwei * 1e-9 * 59.0).toFixed(4),
      deployerBalanceHype: balanceHype,
      verifiedWhitelist: verified,
      allTargetsHaveBytecode: allTargetsOk,
      oneCommandDeploy: "APEX_DEPLOY_ARMED=1 npm run deploy:live",
    };

    const outDir = path.join(ROOT, "state", "paper", "mev_bot");
    fs.mkdirSync(outDir, { recursive: true });
    fs.writeFileSync(path.join(outDir, "deploy_preflight.json"), JSON.stringify(report, null, 2) + "\n", "utf-8");

    console.log("================================================================================");
    console.log("APEX ATOMIC FLASH EXECUTOR — HYPEREVM CHAIN 999 DEPLOY PRE-FLIGHT (DRY_RUN)");
    console.log("================================================================================");
    console.log(`Chain ID: ${chainId} | Block: #${blockNum} | Gas: ${gasGwei} gwei | Est Deploy Cost: ~$${report.estDeployGasUsd}`);
    console.log(`Compiled Artifact Ready: ${report.artifactCompiled}${artifact ? ` (${artifact.deployedBytecodeBytes} bytes)` : " (run: npm run compile)"}`);
    console.log(`Launch Lock Integrity:   ${lockStatus.ok ? "VERIFIED" : "TAMPERED (" + lockStatus.errors.join("; ") + ")"}`);
    console.log(`All ${verified.length} Whitelist Contracts Verified On-Chain: ${allTargetsOk}`);
    for (const v of verified) {
      console.log(`  [${v.hasBytecode ? "OK  " : "MISS"}] ${v.name.padEnd(26)} ${v.address} (bytecodeHexLen=${v.codeHexLen})`);
    }
    console.log("\n1-Command Zero-Foundry Live Deploy (after setting APEX_DEPLOYER_KEY in mev_bot/.env):");
    console.log("  cd mev_bot && APEX_DEPLOY_ARMED=1 npm run deploy:live");
    return;
  }

  // ---------------------------------------------------------------------------
  // ARMED LIVE DEPLOYMENT PATH (only reached with --broadcast + APEX_DEPLOY_ARMED=1)
  // ---------------------------------------------------------------------------
  if (!artifact) {
    throw new Error("Missing compiled artifact. Run `npm run compile` in mev_bot/ first.");
  }
  if (!allTargetsOk) {
    throw new Error("CONSTITUTIONAL_GUARD: refusing deploy because one or more whitelist targets lack bytecode.");
  }
  const rawKey = (process.env.APEX_DEPLOYER_KEY || "").trim();
  const normKey = rawKey.startsWith("0x") ? rawKey : `0x${rawKey}`;
  if (!/^0x[0-9a-fA-F]{64}$/.test(normKey)) {
    throw new Error("Missing or invalid APEX_DEPLOYER_KEY (must be 64 hex chars for a fresh gas-only wallet).");
  }

  const { ethers } = await import("ethers");
  const provider = new ethers.JsonRpcProvider(RPC_URL, 999);
  const wallet = new ethers.Wallet(normKey, provider);
  const walletBalWei = await provider.getBalance(wallet.address);
  const walletBalHype = Number(ethers.formatEther(walletBalWei));
  if (walletBalHype < 0.005) {
    throw new Error(`Insufficient gas in ${wallet.address}: ${walletBalHype.toFixed(6)} HYPE (need >= 0.005 HYPE).`);
  }

  const whitelistAddrs = VERIFIED_WHITELIST.map((x) => x.address);
  console.log(`[LIVE DEPLOY] Deploying ApexAtomicFlashExecutor to HyperEVM Chain 999 from ${wallet.address} (bal=${walletBalHype.toFixed(4)} HYPE)...`);

  const factory = new ethers.ContractFactory(artifact.abi, artifact.bytecode, wallet);
  const contract = await factory.deploy(wallet.address, whitelistAddrs);
  const tx = contract.deploymentTransaction();
  console.log(`[LIVE DEPLOY] Tx broadcast: ${tx?.hash || "pending"} — waiting for confirmation...`);
  await contract.waitForDeployment();
  const deployedAddress = await contract.getAddress();

  // Verify on-chain owner & first whitelist target immediately
  const onchainOwner = await contract.owner();
  const firstWhitelisted = await contract.whitelistedTarget(whitelistAddrs[0]);

  const receiptOut = {
    deployedAtUtc: new Date().toISOString(),
    chainId: 999,
    contractName: "ApexAtomicFlashExecutor",
    executorAddress: deployedAddress,
    ownerAddress: onchainOwner,
    txHash: tx?.hash || null,
    whitelistCount: whitelistAddrs.length,
    firstTargetVerified: Boolean(firstWhitelisted),
    bytecodeSha256: artifact.bytecodeSha256,
  };
  const outDir = path.join(ROOT, "state", "paper", "mev_bot");
  fs.mkdirSync(outDir, { recursive: true });
  fs.writeFileSync(path.join(outDir, "deployed_executor.json"), JSON.stringify(receiptOut, null, 2) + "\n", "utf-8");

  console.log("================================================================================");
  console.log("DEPLOY SUCCESS — ApexAtomicFlashExecutor LIVE ON HYPEREVM CHAIN 999");
  console.log("================================================================================");
  console.log(`Contract Address: ${deployedAddress}`);
  console.log(`Verified Owner:   ${onchainOwner}`);
  console.log(`Whitelist Ready:  ${firstWhitelisted} (${whitelistAddrs.length} targets)`);
  console.log(`\nPaste this line into mev_bot/.env:\n  APEX_EXECUTOR_ADDRESS=${deployedAddress}`);
}

main().catch((err) => {
  console.error("[DEPLOY PREFLIGHT ERR]", err?.message || err);
  process.exit(1);
});
