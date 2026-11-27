/**
 * APEX MEV kit v2 — HyperEVM (chain 999) pre-flight verifier and one-command deployer for
 * contracts/ApexAtomicFlashExecutor.sol.
 *
 * Default (`node mev_bot/deploy_executor.mjs`): READ-ONLY DRY RUN (liveBroadcast: false). Checks chain id 999, the
 * launch lock, every pool (bytecode, factory round-trip, decimals, and the swap callback it calls), HyperLend's pool
 * against its addresses provider, the deployment's gas against the live block gas limit, and the roles. PR-M2: the
 * WOOFi router joins the initial whitelist only when verifyWoofi() passes (router.wooPool() == the address book, pool
 * not paused); a failed WOOFi check leaves it out and never blocks the deployment.
 *
 * Live (`--broadcast`) refuses unless ALL hold:
 *   1. APEX_DEPLOY_ARMED=1
 *   2. launch lock intact with the compiled artifact (bytecode hash sealed)
 *   3. every whitelisted target verified on chain (above)
 *   4. APEX_OWNER_ADDRESS and APEX_TREASURY_ADDRESS set (cold wallets) and different from the deployer
 *      (override only with APEX_ALLOW_HOT_OWNER=1); APEX_DEPLOYER_KEY valid; balance >= 0.01 HYPE
 * The deployer becomes the operator (hot key) unless APEX_OPERATOR_ADDRESS names another address.
 * When the deployment needs more gas than a small block holds, big blocks are switched on for the deployer, the
 * contract is deployed, and big blocks are switched off again (always, even on failure).
 * After deploying it checks the runtime bytecode keccak against the artifact and reads back every role.
 * Never prints or writes a private key.
 */

import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { ethers } from "ethers";
import { verifyLaunchLock } from "./verify_launch_lock.mjs";
import {
  CHAIN_ID, PUBLIC_RPC, HYPERLEND, POOLS, ROOT, SMALL_BLOCK_GAS_FALLBACK, MORPHO_BLUE, WOOFI,
  makeRpc, inspectPool, loadArtifact, sleep, fetchHlMids, verifyWoofi,
} from "./hyperevm_common.mjs";
import { setBigBlocks } from "./hl_big_blocks.mjs";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
try {
  const envFile = path.join(__dirname, ".env");
  if (fs.existsSync(envFile)) (await import("dotenv")).config({ path: envFile, quiet: true });
} catch {
  // dry run works without node_modules/dotenv
}

const RPC_URL = process.env.APEX_HYPEREVM_RPC_URL || PUBLIC_RPC;
const OUT_DIR = path.join(ROOT, "state", "paper", "mev_bot");
const MIN_DEPLOYER_HYPE = 0.01;
const DEPLOY_WAIT_MS = 300_000;          // big blocks come about once a minute

function addrOrNull(v) {
  const s = String(v || "").trim();
  return ethers.isAddress(s) ? ethers.getAddress(s) : null;
}

export async function preflight({ rpc = makeRpc(RPC_URL), deployer = null, owner = null, treasury = null, operator = null } = {}) {
  const artifact = loadArtifact();
  const lock = verifyLaunchLock({ requireArtifact: true });
  const chainId = Number(BigInt(await rpc.call("eth_chainId", [])));
  const block = await rpc.call("eth_getBlockByNumber", ["latest", false]);
  const latestGasLimit = block?.gasLimit ? BigInt(block.gasLimit) : SMALL_BLOCK_GAS_FALLBACK;
  // "latest" can be a 30M big block; the small-block limit is never taken above SMALL_BLOCK_GAS_FALLBACK.
  const blockGasLimit = latestGasLimit > 0n && latestGasLimit < SMALL_BLOCK_GAS_FALLBACK ? latestGasLimit : SMALL_BLOCK_GAS_FALLBACK;
  const gasPriceWei = BigInt(await rpc.call("eth_gasPrice", []));

  const pools = [];
  for (const p of POOLS) pools.push(await inspectPool(rpc, p));
  const providerIface = new ethers.Interface(["function getPool() view returns (address)"]);
  const hlPoolRaw = await rpc.call("eth_call", [{ to: HYPERLEND.addressesProvider, data: providerIface.encodeFunctionData("getPool") }, "latest"]);
  const hlPool = providerIface.decodeFunctionResult("getPool", hlPoolRaw)[0];
  const hyperlendOk = hlPool.toLowerCase() === HYPERLEND.pool.toLowerCase();

  const whitelist = [HYPERLEND.pool, ...pools.filter((p) => p.ok).map((p) => p.address)];
  const morphoRaw = String(process.env.APEX_MORPHO_ADDRESS ?? "").trim();
  const morpho = morphoRaw.toLowerCase() === "none" ? null : morphoRaw ? addrOrNull(morphoRaw) : ethers.getAddress(MORPHO_BLUE);
  const morphoConfigError = morphoRaw && morphoRaw.toLowerCase() !== "none" && !morpho ? `APEX_MORPHO_ADDRESS ${morphoRaw} is not an address` : null;
  let morphoOk = null;
  if (morpho) {
    const code = await rpc.call("eth_getCode", [morpho, "latest"]);
    morphoOk = typeof code === "string" && code.length > 4;
    if (morphoOk) whitelist.push(morpho);
  }
  // WOOFi (STEP_ROUTER_CALL target): whitelisted only when its startup check passes (fail closed, never a blocker)
  const woofi = process.env.APEX_WOOFI_SCAN === "0" ? { ok: false, reason: "APEX_WOOFI_SCAN=0" } : await verifyWoofi(rpc);
  if (woofi.ok) whitelist.push(ethers.getAddress(WOOFI.router));

  let deployGas = null;
  let deployGasError = null;
  if (artifact) {
    const from = deployer || "0x000000000000000000000000000000000000dEaD";
    const factory = new ethers.ContractFactory(artifact.abi, artifact.bytecode);
    const tx = await factory.getDeployTransaction(owner || from, operator || from, treasury || from, whitelist);
    try {
      deployGas = BigInt(await rpc.call("eth_estimateGas", [{ from, data: tx.data }]));
    } catch (err) {
      deployGasError = String(err?.message || err).slice(0, 160);
    }
  }
  const deployGasLimit = deployGas == null ? null : (deployGas * 115n) / 100n;
  const needsBigBlocks = deployGasLimit != null && deployGasLimit > (blockGasLimit * 95n) / 100n;
  return {
    asOfUtc: new Date().toISOString(),
    chainId,
    chainOk: chainId === CHAIN_ID,
    blockNumber: Number(BigInt(block?.number || "0x0")),
    blockGasLimit: Number(blockGasLimit),
    latestBlockGasLimit: Number(latestGasLimit),
    gasPriceGwei: Number(gasPriceWei) / 1e9,
    artifactCompiled: Boolean(artifact),
    deployedBytecodeBytes: artifact?.deployedBytecodeBytes ?? null,
    deployedBytecodeKeccak: artifact?.deployedBytecodeKeccak ?? null,
    launchLockVerified: lock.ok,
    launchLockErrors: lock.errors,
    pools: pools.map((p) => ({ label: p.label, address: p.address, ok: p.ok, callback: p.callback, feePpm: p.feePpm, reasons: p.reasons })),
    allPoolsOk: pools.every((p) => p.ok),
    hyperlendPool: HYPERLEND.pool,
    hyperlendOk,
    morpho,
    morphoOk,
    morphoConfigError,
    woofiRouter: WOOFI.router,
    woofiOk: woofi.ok,
    woofiReason: woofi.ok ? null : woofi.reason,
    whitelist,
    deployGas: deployGas == null ? null : Number(deployGas),
    deployGasLimit: deployGasLimit == null ? null : Number(deployGasLimit),
    deployGasError,
    needsBigBlocks,
    estDeployCostHype: deployGas == null ? null : Number(deployGas * gasPriceWei) / 1e18,
  };
}

async function waitForCode(provider, address, timeoutMs) {
  const t0 = Date.now();
  while (Date.now() - t0 < timeoutMs) {
    const code = await provider.getCode(address).catch(() => "0x");
    if (code && code !== "0x") return code;
    await sleep(3000);
  }
  return null;
}

async function main() {
  const args = process.argv.slice(2);
  const wantBroadcast = args.includes("--broadcast");
  if (wantBroadcast && process.env.APEX_DEPLOY_ARMED !== "1") {
    throw new Error("CONSTITUTIONAL_GUARD: refusing --broadcast without APEX_DEPLOY_ARMED=1");
  }
  const rawKey = (process.env.APEX_DEPLOYER_KEY || "").trim();
  const normKey = rawKey.startsWith("0x") ? rawKey : `0x${rawKey}`;
  const haveKey = /^0x[0-9a-fA-F]{64}$/.test(normKey);
  const depIdx = args.indexOf("--deployer");
  const deployerAddr = haveKey ? new ethers.Wallet(normKey).address : depIdx >= 0 ? addrOrNull(args[depIdx + 1]) : null;
  const owner = addrOrNull(process.env.APEX_OWNER_ADDRESS);
  const treasury = addrOrNull(process.env.APEX_TREASURY_ADDRESS);
  const operator = addrOrNull(process.env.APEX_OPERATOR_ADDRESS) || deployerAddr;

  const pf = await preflight({ deployer: deployerAddr, owner, treasury, operator });
  const roleProblems = [];
  if (!owner) roleProblems.push("APEX_OWNER_ADDRESS (cold wallet) not set");
  if (!treasury) roleProblems.push("APEX_TREASURY_ADDRESS (cold wallet) not set");
  if (deployerAddr && owner && owner.toLowerCase() === deployerAddr.toLowerCase() && process.env.APEX_ALLOW_HOT_OWNER !== "1") {
    roleProblems.push("owner equals the hot deployer key (set APEX_ALLOW_HOT_OWNER=1 only if you accept that risk)");
  }
  if (deployerAddr && treasury && treasury.toLowerCase() === deployerAddr.toLowerCase() && process.env.APEX_ALLOW_HOT_OWNER !== "1") {
    roleProblems.push("treasury equals the hot deployer key");
  }
  for (const [name, a] of [["owner", owner], ["treasury", treasury]]) {
    if (a && operator && a.toLowerCase() === operator.toLowerCase() && process.env.APEX_ALLOW_HOT_OWNER !== "1") {
      roleProblems.push(`${name} equals the hot operator (${operator})`);
    }
  }
  let hypeUsd = null;
  try {
    hypeUsd = (await fetchHlMids()).HYPE ?? null;
  } catch {
    hypeUsd = null;
  }
  const report = {
    mode: wantBroadcast ? "DEPLOY_LIVE" : "DEPLOY_PREFLIGHT_DRY_RUN",
    liveBroadcast: false,
    ...pf,
    owner, treasury, operator, deployer: deployerAddr, roleProblems,
    // v1 field names the Control Center reads; values are measured (null when unknown, never a default)
    allTargetsHaveBytecode: pf.allPoolsOk && pf.hyperlendOk,
    verifiedWhitelist: pf.whitelist,
    estDeployGasUsd: pf.estDeployCostHype != null && hypeUsd != null ? +(pf.estDeployCostHype * hypeUsd).toFixed(4) : null,
  };

  fs.mkdirSync(OUT_DIR, { recursive: true });
  fs.writeFileSync(path.join(OUT_DIR, "deploy_preflight.json"), JSON.stringify(report, null, 2) + "\n", "utf-8");

  console.log("================================================================================");
  console.log(`APEX ATOMIC FLASH EXECUTOR v2 — HYPEREVM CHAIN 999 ${wantBroadcast ? "LIVE DEPLOY" : "PRE-FLIGHT (DRY_RUN)"}`);
  console.log("================================================================================");
  console.log(`Chain ${pf.chainId} ${pf.chainOk ? "OK" : "WRONG"} | block #${pf.blockNumber} | block gas limit ${pf.blockGasLimit.toLocaleString()} | gas ${pf.gasPriceGwei} gwei`);
  console.log(`Artifact: ${pf.artifactCompiled ? `${pf.deployedBytecodeBytes} bytes, runtime keccak ${String(pf.deployedBytecodeKeccak).slice(0, 18)}…` : "MISSING (npm run compile)"}`);
  console.log(`Launch lock: ${pf.launchLockVerified ? "VERIFIED" : "NOT VERIFIED — " + pf.launchLockErrors.join("; ")}`);
  console.log(`HyperLend pool matches its addresses provider: ${pf.hyperlendOk}`);
  for (const p of pf.pools) console.log(`  [${p.ok ? "OK  " : "FAIL"}] ${p.label.padEnd(24)} ${p.address} callback=${p.callback || "-"}${p.ok ? "" : " — " + p.reasons.join("; ")}`);
  if (pf.morpho) console.log(`Morpho ${pf.morpho}: ${pf.morphoOk ? "bytecode present (whitelisted)" : "NO BYTECODE (not whitelisted)"}`);
  console.log(`WOOFi router ${pf.woofiRouter}: ${pf.woofiOk ? "wooPool() matches, pool not paused (whitelisted)" : `NOT whitelisted — ${pf.woofiReason}`}`);
  console.log(`Deploy gas ${pf.deployGas?.toLocaleString() ?? "n/a"}${pf.deployGasError ? " (" + pf.deployGasError + ")" : ""} -> ${pf.needsBigBlocks ? "NEEDS BIG BLOCKS (handled automatically on --broadcast)" : "fits a small block"}; est cost ${pf.estDeployCostHype ?? "n/a"} HYPE`);
  console.log(`Roles: owner=${owner || "UNSET"} treasury=${treasury || "UNSET"} operator=${operator || "UNSET (= deployer)"}`);
  for (const r of roleProblems) console.log(`  ROLE PROBLEM: ${r}`);

  if (!wantBroadcast) {
    console.log("\nLive deploy (after setting the keys and cold addresses in mev_bot/.env):");
    console.log("  cd mev_bot && APEX_DEPLOY_ARMED=1 npm run deploy:live");
    return;
  }

  // ---------------------------------------------------------------------------------------------------------
  // ARMED LIVE DEPLOYMENT
  // ---------------------------------------------------------------------------------------------------------
  const blockers = [];
  if (!pf.chainOk) blockers.push("wrong chain");
  if (!pf.artifactCompiled) blockers.push("artifact missing");
  if (!pf.launchLockVerified) blockers.push("launch lock not verified");
  if (!pf.allPoolsOk) blockers.push("a pool failed verification");
  if (!pf.hyperlendOk) blockers.push("HyperLend pool does not match its provider");
  if (pf.deployGas == null) blockers.push("deploy gas could not be estimated");
  if (!haveKey) blockers.push("APEX_DEPLOYER_KEY missing or invalid");
  if (pf.morphoConfigError) blockers.push(pf.morphoConfigError);
  if (pf.morpho && pf.morphoOk === false) blockers.push(`Morpho ${pf.morpho} has no bytecode`);
  blockers.push(...roleProblems);
  if (blockers.length) throw new Error(`CONSTITUTIONAL_GUARD: refusing deploy — ${blockers.join("; ")}`);

  const artifact = loadArtifact();
  const provider = new ethers.JsonRpcProvider(RPC_URL, CHAIN_ID, { staticNetwork: true });
  const wallet = new ethers.Wallet(normKey, provider);
  const bal = Number(ethers.formatEther(await provider.getBalance(wallet.address)));
  if (bal < MIN_DEPLOYER_HYPE) throw new Error(`Insufficient gas in ${wallet.address}: ${bal.toFixed(6)} HYPE (need >= ${MIN_DEPLOYER_HYPE}).`);

  const capWei = ethers.parseUnits(Number(process.env.APEX_MAX_GAS_GWEI || "2").toFixed(9), "gwei");
  const fee = await provider.getFeeData();
  const baseNow = (await provider.getBlock("latest"))?.baseFeePerGas ?? fee.gasPrice ?? 0n;
  if (baseNow > capWei) throw new Error(`base fee ${baseNow} wei is above APEX_MAX_GAS_GWEI; not deploying now`);
  const maxFeePerGas = fee.maxFeePerGas && fee.maxFeePerGas < capWei ? fee.maxFeePerGas : capWei;
  const maxPriorityFeePerGas = fee.maxPriorityFeePerGas && fee.maxPriorityFeePerGas < maxFeePerGas ? fee.maxPriorityFeePerGas : 0n;

  let bigOn = false;
  let receipt = null;
  let deployedAddress = null;
  let txPending = false;
  try {
    if (pf.needsBigBlocks) {
      console.log("[LIVE DEPLOY] switching the deployer to big blocks for the deployment...");
      await setBigBlocks(wallet, true, { broadcast: true });
      bigOn = true;
      await sleep(5000);
    }
    const factory = new ethers.ContractFactory(artifact.abi, artifact.bytecode, wallet);
    const contract = await factory.deploy(owner, operator, treasury, pf.whitelist, {
      gasLimit: BigInt(pf.deployGasLimit),
      maxFeePerGas,
      maxPriorityFeePerGas,
    });
    const tx = contract.deploymentTransaction();
    txPending = true;
    deployedAddress = await contract.getAddress();
    console.log(`[LIVE DEPLOY] tx ${tx.hash} -> ${deployedAddress}; waiting up to ${DEPLOY_WAIT_MS / 1000}s for a ${pf.needsBigBlocks ? "big" : "small"} block...`);
    receipt = await provider.waitForTransaction(tx.hash, 1, DEPLOY_WAIT_MS);
    if (receipt) txPending = false;
    if (!receipt || receipt.status !== 1) throw new Error(`deployment not confirmed (status ${receipt?.status ?? "timeout"}); tx ${tx.hash}`);
  } finally {
    if (bigOn && txPending) {
      console.error("[LIVE DEPLOY] the deployment may still be pending: big blocks LEFT ON so it can land. When it is mined (or dropped), run:");
      console.error("  APEX_DEPLOY_ARMED=1 node mev_bot/hl_big_blocks.mjs --off --broadcast");
    } else if (bigOn) {
      try {
        await setBigBlocks(wallet, false, { broadcast: true });
        console.log("[LIVE DEPLOY] big blocks switched off: the operator's trades use fast small blocks again.");
      } catch (err) {
        console.error(`[LIVE DEPLOY] WARNING: could not switch big blocks off (${err?.message}). Run: APEX_DEPLOY_ARMED=1 node mev_bot/hl_big_blocks.mjs --off --broadcast`);
      }
    }
  }

  const code = await waitForCode(provider, deployedAddress, 30_000);
  const codeKeccak = code ? ethers.keccak256(code) : null;
  const ex = new ethers.Contract(deployedAddress, artifact.abi, provider);
  const [onOwner, onOperator, onTreasury] = await Promise.all([ex.owner(), ex.operator(), ex.treasury()]);
  const wl = await Promise.all(pf.whitelist.map((a) => ex.whitelistedTarget(a)));
  const verified = {
    runtimeBytecodeMatchesArtifact: codeKeccak === artifact.deployedBytecodeKeccak,
    ownerOk: onOwner.toLowerCase() === owner.toLowerCase(),
    operatorOk: onOperator.toLowerCase() === operator.toLowerCase(),
    treasuryOk: onTreasury.toLowerCase() === treasury.toLowerCase(),
    whitelistOk: wl.every(Boolean),
  };
  const receiptOut = {
    deployedAtUtc: new Date().toISOString(),
    chainId: CHAIN_ID,
    contractName: "ApexAtomicFlashExecutor",
    kitVersion: 2,
    executorAddress: deployedAddress,
    ownerAddress: onOwner,
    operatorAddress: onOperator,
    treasuryAddress: onTreasury,
    txHash: receipt.hash,
    gasUsed: receipt.gasUsed.toString(),
    whitelist: pf.whitelist,
    bytecodeSha256: artifact.bytecodeSha256,
    deployedBytecodeKeccak: artifact.deployedBytecodeKeccak,
    verified,
  };
  fs.writeFileSync(path.join(OUT_DIR, "deployed_executor.json"), JSON.stringify(receiptOut, null, 2) + "\n", "utf-8");
  console.log("================================================================================");
  console.log(Object.values(verified).every(Boolean) ? "DEPLOY VERIFIED — ApexAtomicFlashExecutor v2 LIVE ON HYPEREVM" : "DEPLOYED BUT VERIFICATION FAILED — DO NOT ARM");
  console.log("================================================================================");
  console.log(JSON.stringify(verified));
  if (!Object.values(verified).every(Boolean)) {
    throw new Error(`post-deploy verification failed at ${deployedAddress}: do not arm; see state/paper/mev_bot/deployed_executor.json`);
  }
  console.log(`\nAdd to mev_bot/.env:\n  APEX_EXECUTOR_ADDRESS=${deployedAddress}`);
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  main().catch((err) => {
    console.error("[DEPLOY ERR]", err?.message || err);
    process.exit(1);
  });
}
