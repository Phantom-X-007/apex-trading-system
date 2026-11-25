/**
 * APEX Wave 28 — Sub-Second HyperEVM (Chain ID 999) WebSocket Block Listener & Profit-Verified
 * Atomic Flash-Swap / Liquidation Keeper.
 *
 * Constitutional Safety Boundaries:
 *   - Ships strictly DRY_RUN by default (`liveBroadcast: false`).
 *   - NEVER signs or broadcasts a transaction unless ALL FOUR guards hold:
 *       1. `APEX_MEV_LIVE_ARMED=1`
 *       2. Valid `APEX_EXECUTOR_ADDRESS=0x...` (deployed ApexAtomicFlashExecutor.sol)
 *       3. Valid `APEX_SEARCHER_KEY` (owner gas-only wallet)
 *       4. Off-chain `eth_call` (`staticCall`) simulation succeeds with positive profit AND
 *          gas price <= `APEX_MAX_GAS_GWEI`.
 *   - On-chain `InsufficientProfit` guard guarantees `$0` principal loss even if front-run.
 *   - Writes telemetry strictly to `state/paper/mev_bot/ws_events.jsonl`.
 *
 * Usage:
 *   node mev_bot/hyperevm_ws_keeper.mjs --once
 *   node mev_bot/hyperevm_ws_keeper.mjs --poll-ms 1000
 */

import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { assertLaunchLockIntact } from "./verify_launch_lock.mjs";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(__dirname, "..");

try {
  const dotenv = await import("dotenv");
  const envFile = path.join(__dirname, ".env");
  if (fs.existsSync(envFile)) {
    dotenv.config({ path: envFile, quiet: true });
  }
} catch {
  // Runs cleanly in DRY_RUN even without node_modules installed.
}

const RPC_URL = process.env.APEX_HYPEREVM_RPC_URL || "https://rpc.hyperliquid.xyz/evm";
const WS_URL = process.env.APEX_HYPEREVM_WS_URL || "";
const LIVE_ARMED = process.env.APEX_MEV_LIVE_ARMED === "1";
const EXECUTOR_ADDR = (process.env.APEX_EXECUTOR_ADDRESS || "").trim();
const MIN_EDGE_BP = Number(process.env.APEX_MIN_EDGE_BP || "3.0");
const MAX_GAS_GWEI = Number(process.env.APEX_MAX_GAS_GWEI || "2.0");
const MIN_PROFIT_WEI = BigInt(process.env.APEX_MIN_PROFIT_WEI || "1000000000000000");
const V3_FLASH_AMOUNT_RAW = BigInt(process.env.APEX_V3_FLASH_AMOUNT_RAW || "100000");

const HYPERLEND_POOL = "0x00A89d7a5A02160f20150EbEA7a2b5E4879A1A8b";
const SEL_GET_USER_ACCOUNT_DATA = "0xbf92857c";
const SEL_SLOT0 = "0x3850c7bd";
const SEL_GLOBAL_STATE = "0xe76c01e4";
const SEL_TOKEN0 = "0x0dfe1681";
const SEL_TOKEN1 = "0xd21220a7";

const MONITORED_POOLS = [
  { label: "prjx_UBTC_WHYPE", pair: "UBTC/WHYPE", kind: "univ3", address: "0x0D6ECB912b6ee160e95Bc198b618Acc1bCb92525", feeBp: 30.0 },
  { label: "hyperswap_UBTC_WHYPE", pair: "UBTC/WHYPE", kind: "univ3", address: "0x3A36B04bcC1D5E2E303981eF643D2668E00b43e7", feeBp: 30.0 },
  { label: "prjx_UETH_WHYPE", pair: "UETH/WHYPE", kind: "univ3", address: "0xaf80230eB13222DB743C21762f65A046bb5F5437", feeBp: 30.0 },
  { label: "nest_UETH_WHYPE", pair: "UETH/WHYPE", kind: "algebra", address: "0x998007a512531d9081e116F85605C40d41Abd4f1", feeBp: 21.0 },
];

const EXECUTOR_MIN_ABI = [
  "function executeV3FlashSwap((address poolA,address poolB,address repayToken,address intermediateToken,bool zeroForOneA,bool zeroForOneB,bool poolBIsAlgebra,uint256 minProfit) plan, uint256 borrowIntermediateOut) external",
  "function owner() view returns (address)",
  "function paused() view returns (bool)",
];

const OUT_DIR = path.join(ROOT, "state", "paper", "mev_bot");
const EVENTS_LOG = path.join(OUT_DIR, "ws_events.jsonl");
const CACHE_PATH = path.join(ROOT, "state", "paper", "hyperlend_keeper", "borrowers_cache.json");

const poolTokenCache = new Map();
let txInFlight = false;
let liveExecutor = null;

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function rpcCall(method, params, id = 1) {
  for (let attempt = 0; attempt < 3; attempt++) {
    const res = await fetch(RPC_URL, {
      method: "POST",
      headers: { "Content-Type": "application/json", "User-Agent": "APEX-WS-Keeper/2.0" },
      body: JSON.stringify({ jsonrpc: "2.0", id, method, params }),
      signal: AbortSignal.timeout(8000),
    });
    const data = await res.json();
    if (data && data.error && data.error.code === -32005) {
      await sleep(250 * (attempt + 1));
      continue;
    }
    return data;
  }
  return {};
}

function decodeAddressWord(hex) {
  if (typeof hex !== "string" || !hex.startsWith("0x") || hex.length < 66) return null;
  return "0x" + hex.slice(26, 66).toLowerCase();
}

async function resolvePoolTokens(pool) {
  if (poolTokenCache.has(pool.address)) return poolTokenCache.get(pool.address);
  const [r0, r1] = await Promise.all([
    rpcCall("eth_call", [{ to: pool.address, data: SEL_TOKEN0 }, "latest"], 501),
    rpcCall("eth_call", [{ to: pool.address, data: SEL_TOKEN1 }, "latest"], 502),
  ]);
  const token0 = decodeAddressWord(r0?.result);
  const token1 = decodeAddressWord(r1?.result);
  if (token0 && token1) {
    const meta = { token0, token1 };
    poolTokenCache.set(pool.address, meta);
    return meta;
  }
  return null;
}

async function initLiveExecutorIfArmed() {
  if (!LIVE_ARMED) return null;
  assertLaunchLockIntact({ requireArtifact: false });
  if (!/^0x[0-9a-fA-F]{40}$/.test(EXECUTOR_ADDR)) {
    throw new Error("LIVE_ARMED=1 requires valid APEX_EXECUTOR_ADDRESS=0x...");
  }
  const rawKey = (process.env.APEX_SEARCHER_KEY || process.env.APEX_DEPLOYER_KEY || "").trim();
  const normKey = rawKey.startsWith("0x") ? rawKey : `0x${rawKey}`;
  if (!/^0x[0-9a-fA-F]{64}$/.test(normKey)) {
    throw new Error("LIVE_ARMED=1 requires valid APEX_SEARCHER_KEY (fresh gas-only wallet).");
  }
  const { ethers } = await import("ethers");
  const provider = new ethers.JsonRpcProvider(RPC_URL, 999);
  const wallet = new ethers.Wallet(normKey, provider);
  const contract = new ethers.Contract(EXECUTOR_ADDR, EXECUTOR_MIN_ABI, wallet);
  const [onchainOwner, isPaused] = await Promise.all([contract.owner(), contract.paused()]);
  if (onchainOwner.toLowerCase() !== wallet.address.toLowerCase()) {
    throw new Error(`Wallet ${wallet.address} is not owner (${onchainOwner}) of executor ${EXECUTOR_ADDR}.`);
  }
  if (isPaused) {
    throw new Error(`Executor ${EXECUTOR_ADDR} is paused on-chain.`);
  }
  console.log(`[HyperEVM WS Keeper] LIVE SIGNER VERIFIED: executor=${EXECUTOR_ADDR} owner=${wallet.address} maxGas=${MAX_GAS_GWEI}gwei`);
  return { ethers, provider, wallet, contract };
}

function loadCachedBorrowers(limit = 16) {
  try {
    if (!fs.existsSync(CACHE_PATH)) return [];
    const raw = JSON.parse(fs.readFileSync(CACHE_PATH, "utf-8"));
    return Array.isArray(raw.borrowers) ? raw.borrowers.slice(0, limit) : [];
  } catch {
    return [];
  }
}

function decodeAccountData(hex) {
  if (typeof hex !== "string" || !hex.startsWith("0x") || hex.length < 2 + 64 * 6) return null;
  const words = [];
  for (let i = 0; i < 6; i++) {
    words.push(BigInt("0x" + hex.slice(2 + i * 64, 2 + (i + 1) * 64)));
  }
  const colUsd = Number(words[0]) / 1e8;
  const debtUsd = Number(words[1]) / 1e8;
  const lt = Number(words[3]) / 10000.0;
  const hf = debtUsd <= 0 || words[5] > 10n ** 30n ? 999.0 : Number(words[5] / 10n ** 12n) / 1e6;
  return { collateralUsd: +colUsd.toFixed(2), debtUsd: +debtUsd.toFixed(2), lt: +lt.toFixed(4), hf: +Math.min(999, hf).toFixed(5) };
}

function appendEvent(ev) {
  fs.mkdirSync(OUT_DIR, { recursive: true });
  fs.appendFileSync(EVENTS_LOG, JSON.stringify(ev) + "\n", "utf-8");
}

async function trySimulateAndBroadcastV3Arb(spreadObj, gasGwei) {
  if (!liveExecutor || txInFlight || gasGwei > MAX_GAS_GWEI) return null;
  const metaA = await resolvePoolTokens(spreadObj.loPool);
  const metaB = await resolvePoolTokens(spreadObj.hiPool);
  if (!metaA || !metaB) return { status: "SKIP_TOKEN_META_MISSING" };
  if (metaA.token0 !== metaB.token0 || metaA.token1 !== metaB.token1) {
    return { status: "SKIP_TOKEN_ORDER_MISMATCH" };
  }

  // Lower sqrtPriceX96 = cheaper token0 in terms of token1:
  // Borrow token0 from loPool (pay token1 -> zeroForOneA=false), sell token0 into hiPool (get token1 -> zeroForOneB=true)
  const plan = {
    poolA: spreadObj.loPool.address,
    poolB: spreadObj.hiPool.address,
    repayToken: metaA.token1,
    intermediateToken: metaA.token0,
    zeroForOneA: false,
    zeroForOneB: true,
    poolBIsAlgebra: spreadObj.hiPool.kind === "algebra",
    minProfit: MIN_PROFIT_WEI,
  };

  try {
    // Mandatory pre-flight eth_call simulation: reverts cleanly if unprofitable (zero gas spent)
    await liveExecutor.contract.executeV3FlashSwap.staticCall(plan, V3_FLASH_AMOUNT_RAW);
  } catch (simErr) {
    return { status: "SIM_REVERTED_SAFE", reason: String(simErr?.shortMessage || simErr?.message || simErr).slice(0, 140) };
  }

  txInFlight = true;
  try {
    const estGas = await liveExecutor.contract.executeV3FlashSwap.estimateGas(plan, V3_FLASH_AMOUNT_RAW);
    const tx = await liveExecutor.contract.executeV3FlashSwap(plan, V3_FLASH_AMOUNT_RAW, {
      gasLimit: (estGas * 125n) / 100n,
    });
    const receipt = await tx.wait(1);
    return {
      status: receipt?.status === 1 ? "EXECUTED_PROFIT_CAPTURED" : "TX_REVERTED_ONCHAIN",
      txHash: tx.hash,
      gasUsed: receipt?.gasUsed ? receipt.gasUsed.toString() : null,
    };
  } catch (txErr) {
    return { status: "BROADCAST_ERROR", reason: String(txErr?.shortMessage || txErr?.message || txErr).slice(0, 140) };
  } finally {
    txInFlight = false;
  }
}

async function scanSingleBlock(blockNumberOverride = null) {
  const t0 = Date.now();
  const blkResp = blockNumberOverride ? { result: "0x" + blockNumberOverride.toString(16) } : await rpcCall("eth_blockNumber", []);
  const gasResp = await rpcCall("eth_gasPrice", [], 2);
  const blockNum = blkResp && blkResp.result ? parseInt(blkResp.result, 16) : 0;
  const gasGwei = gasResp && gasResp.result ? +(parseInt(gasResp.result, 16) / 1e9).toFixed(4) : 0.1;

  // 1. Check live HyperLend borrower health factors
  const borrowers = loadCachedBorrowers(12);
  const activeDebt = [];
  const liquidatable = [];
  const usingPrivateRpc = !RPC_URL.includes("rpc.hyperliquid.xyz");
  const paceMs = usingPrivateRpc ? 0 : 90;

  for (let i = 0; i < borrowers.length; i++) {
    const addr = String(borrowers[i]).toLowerCase().replace(/^0x/, "");
    if (addr.length !== 40) continue;
    const cd = SEL_GET_USER_ACCOUNT_DATA + "0".repeat(24) + addr;
    const r = await rpcCall("eth_call", [{ to: HYPERLEND_POOL, data: cd }, "latest"], 10 + i);
    const acct = decodeAccountData(r && r.result);
    if (acct && acct.debtUsd >= 50) {
      const row = { borrower: "0x" + addr, ...acct };
      activeDebt.push(row);
      if (acct.hf < 1.0) {
        const cf = acct.hf < 0.95 ? 1.0 : 0.5;
        const repayUsd = +(acct.debtUsd * cf).toFixed(2);
        const estNetUsd = +(Math.max(0, repayUsd * 0.058 * 0.85 - 0.08)).toFixed(2);
        liquidatable.push({ ...row, closeFactor: cf, repayUsd, estNetUsd });
      }
    }
    if (paceMs > 0 && i + 1 < borrowers.length) await sleep(paceMs);
  }
  activeDebt.sort((a, b) => a.hf - b.hf);

  // 2. Check direct on-chain V3/Algebra pool spreads
  const poolSnaps = [];
  for (let i = 0; i < MONITORED_POOLS.length; i++) {
    const p = MONITORED_POOLS[i];
    const sel = p.kind === "algebra" ? SEL_GLOBAL_STATE : SEL_SLOT0;
    const r = await rpcCall("eth_call", [{ to: p.address, data: sel }, "latest"], 100 + i);
    const hx = r && typeof r.result === "string" ? r.result : "";
    const sqrtP = hx.length >= 66 ? BigInt("0x" + hx.slice(2, 66)) : 0n;
    if (sqrtP > 0n) poolSnaps.push({ ...p, sqrtP: sqrtP.toString() });
    if (paceMs > 0) await sleep(80);
  }

  const pairSpreads = [];
  const executableSpreads = [];
  const byPair = {};
  for (const s of poolSnaps) {
    (byPair[s.pair] ||= []).push(s);
  }
  for (const [pair, list] of Object.entries(byPair)) {
    if (list.length < 2) continue;
    list.sort((a, b) => (BigInt(a.sqrtP) < BigInt(b.sqrtP) ? -1 : 1));
    const lo = list[0];
    const hi = list[list.length - 1];
    const ratio = (Number(hi.sqrtP) / Number(lo.sqrtP)) ** 2;
    const spreadBp = +((ratio - 1) * 10000).toFixed(2);
    const feeBp = +(lo.feeBp + hi.feeBp).toFixed(2);
    const executableNow = spreadBp > feeBp + MIN_EDGE_BP;
    const item = { pair, buy: lo.label, sell: hi.label, spreadBp, feeBp, executableNow };
    pairSpreads.push(item);
    if (executableNow) {
      executableSpreads.push({ ...item, loPool: lo, hiPool: hi });
    }
  }

  // 3. Optional ARMED execution (strictly gated on LIVE_ARMED + staticCall profit check)
  let executionResult = null;
  if (liveExecutor && executableSpreads.length > 0) {
    executionResult = await trySimulateAndBroadcastV3Arb(executableSpreads[0], gasGwei);
  }

  const elapsedMs = Date.now() - t0;
  const didBroadcast = Boolean(executionResult && executionResult.txHash);
  const event = {
    asOfUtc: new Date().toISOString(),
    mode: liveExecutor ? "LIVE_ARMED_ATOMIC" : "DRY_RUN_WS_KEEPER",
    liveBroadcast: false,
    broadcastAttempted: didBroadcast,
    executionResult,
    chainId: 999,
    blockNumber: blockNum,
    gasGwei,
    latencyMs: elapsedMs,
    activeBorrowers: activeDebt.length,
    liquidatableNow: liquidatable.length,
    closestBorrower: activeDebt[0] || null,
    pairSpreads,
  };
  if (didBroadcast) event.liveBroadcast = true;
  appendEvent(event);
  console.log(
    `[HyperEVM WS Keeper #${blockNum} | ${gasGwei} gwei | ${elapsedMs}ms | ${event.mode}] ` +
      `borrowers=${activeDebt.length} liqNow=${liquidatable.length} ` +
      `closestHF=${activeDebt[0] ? activeDebt[0].hf.toFixed(4) : "n/a"} ` +
      `spreads=${pairSpreads.map((s) => `${s.pair}:${s.spreadBp}bp`).join(" ")}` +
      (executionResult ? ` | exec=${executionResult.status}` : "")
  );
  return event;
}

function connectWebSocketLoop(backoffMs = 1000) {
  console.log(`[HyperEVM WS Keeper] Connecting WebSocket newHeads -> ${WS_URL.replace(/\/\/[^@]+@/, "//***@")}`);
  let scanning = false;
  const ws = new WebSocket(WS_URL);
  ws.addEventListener("open", () => {
    backoffMs = 1000;
    ws.send(JSON.stringify({ jsonrpc: "2.0", id: 1, method: "eth_subscribe", params: ["newHeads"] }));
    console.log("[HyperEVM WS Keeper] Subscribed to live HyperEVM newHeads.");
  });
  ws.addEventListener("message", async (msg) => {
    try {
      const parsed = JSON.parse(String(msg.data));
      const numHex = parsed?.params?.result?.number;
      if (numHex && !scanning) {
        scanning = true;
        try {
          await scanSingleBlock(parseInt(numHex, 16));
        } finally {
          scanning = false;
        }
      }
    } catch (err) {
      console.error("[WS parse err]", err?.message || err);
    }
  });
  ws.addEventListener("error", (err) => {
    console.error("[WS error]", err?.message || "socket error");
  });
  ws.addEventListener("close", () => {
    const nextWait = Math.min(15000, backoffMs * 2);
    console.log(`[HyperEVM WS Keeper] Socket closed; reconnecting in ${backoffMs}ms...`);
    setTimeout(() => connectWebSocketLoop(nextWait), backoffMs);
  });
}

async function main() {
  const args = process.argv.slice(2);
  const runOnce = args.includes("--once");
  const pollIdx = args.indexOf("--poll-ms");
  const pollMs = pollIdx >= 0 ? Math.max(500, parseInt(args[pollIdx + 1] || "1500", 10)) : 1500;

  if (LIVE_ARMED) {
    liveExecutor = await initLiveExecutorIfArmed();
  }

  if (runOnce) {
    await scanSingleBlock();
    return;
  }

  if (WS_URL && typeof WebSocket === "function") {
    connectWebSocketLoop(1000);
    return;
  }

  console.log(`[HyperEVM WS Keeper] Fast HTTP poll mode every ${pollMs}ms (${liveExecutor ? "LIVE_ARMED" : "DRY_RUN"})`);
  while (true) {
    try {
      await scanSingleBlock();
    } catch (err) {
      console.error("[Poll err]", err?.message || err);
    }
    await sleep(pollMs);
  }
}

main().catch((err) => {
  console.error("[FATAL]", err?.message || err);
  process.exit(1);
});
