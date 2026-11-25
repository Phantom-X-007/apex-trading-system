/**
 * APEX MEV kit v2 — toggle HyperEVM "big blocks" for the deployer wallet (Hyperliquid L1 action evmUserModify).
 *
 * Why: HyperEVM has two block types. Small blocks (about 1 s) carry at most the block gas limit (3,000,000 gas
 * measured 2026-11-25); big blocks (about 1 min) carry far more. The executor's deployment needs about 4.0M gas
 * (measured on a fork), so it only lands while the sending address is on big blocks. Arbitrage transactions must
 * go back to small blocks for speed, so deploy_executor.mjs switches big blocks on, deploys, and switches them off.
 *
 * Usage (dry run unless --broadcast and APEX_DEPLOY_ARMED=1):
 *   node mev_bot/hl_big_blocks.mjs --on            # print the signed action, send nothing
 *   APEX_DEPLOY_ARMED=1 node mev_bot/hl_big_blocks.mjs --on --broadcast
 *   APEX_DEPLOY_ARMED=1 node mev_bot/hl_big_blocks.mjs --off --broadcast
 * The key is APEX_DEPLOYER_KEY (the same hot wallet that deploys). It is never printed or written.
 */

import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { ethers } from "ethers";
import { HL_API, signL1Action, l1ActionHash } from "./hyperevm_common.mjs";

const __dirname = path.dirname(fileURLToPath(import.meta.url));

export function bigBlocksAction(enable) {
  return { type: "evmUserModify", usingBigBlocks: Boolean(enable) };
}

export async function hlUserRole(address, { fetchImpl = fetch } = {}) {
  const r = await fetchImpl(`${HL_API}/info`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ type: "userRole", user: address }),
    signal: AbortSignal.timeout(8000),
  });
  if (!r.ok) throw new Error(`userRole HTTP ${r.status}`);
  return (await r.json())?.role || "unknown";
}

/** Sign and (only if broadcast) post evmUserModify. Returns { action, nonce, connectionId, response? }. */
export async function setBigBlocks(wallet, enable, { broadcast = false, fetchImpl = fetch, nonce = Date.now() } = {}) {
  const action = bigBlocksAction(enable);
  const signature = await signL1Action(wallet, action, nonce, { mainnet: true });
  const out = { action, nonce, connectionId: l1ActionHash(action, nonce), address: wallet.address };
  if (!broadcast) return out;
  if (process.env.APEX_DEPLOY_ARMED !== "1") throw new Error("CONSTITUTIONAL_GUARD: refusing big-blocks broadcast without APEX_DEPLOY_ARMED=1");
  const role = await hlUserRole(wallet.address, { fetchImpl });
  if (role === "missing") {
    throw new Error(
      `HyperCore has no account for ${wallet.address}. Activate it first by moving a little HYPE from HyperEVM to HyperCore ` +
        "(Hyperliquid app: Balances -> Transfer EVM -> Core), then run this again."
    );
  }
  const r = await fetchImpl(`${HL_API}/exchange`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ action, nonce, signature, vaultAddress: null }),
    signal: AbortSignal.timeout(10000),
  });
  const body = await r.json().catch(() => ({}));
  if (!r.ok || body?.status !== "ok") throw new Error(`evmUserModify refused: ${JSON.stringify(body).slice(0, 200)}`);
  return { ...out, response: body };
}

function loadEnv() {
  const envFile = path.join(__dirname, ".env");
  if (!fs.existsSync(envFile)) return;
  return import("dotenv").then((d) => d.config({ path: envFile, quiet: true })).catch(() => {});
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  (async () => {
    await loadEnv();
    const args = process.argv.slice(2);
    const on = args.includes("--on");
    const off = args.includes("--off");
    if (on === off) throw new Error("pass exactly one of --on / --off");
    const broadcast = args.includes("--broadcast");
    const raw = (process.env.APEX_DEPLOYER_KEY || "").trim();
    const key = raw.startsWith("0x") ? raw : `0x${raw}`;
    const wallet = /^0x[0-9a-fA-F]{64}$/.test(key) ? new ethers.Wallet(key) : ethers.Wallet.createRandom();
    if (!/^0x[0-9a-fA-F]{64}$/.test(key) && broadcast) throw new Error("APEX_DEPLOYER_KEY missing or invalid");
    const res = await setBigBlocks(wallet, on, { broadcast });
    console.log(JSON.stringify({ mode: broadcast ? "BROADCAST" : "DRY_RUN", liveBroadcast: broadcast, ...res }, null, 2));
  })().catch((err) => {
    console.error("[BIG BLOCKS ERR]", err?.message || err);
    process.exit(1);
  });
}
