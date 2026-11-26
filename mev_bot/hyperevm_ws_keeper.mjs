/**
 * APEX MEV kit v2.1 — HyperEVM (chain 999) keeper: cross-pool flash-swap arbitrage, zero-capital HyperLend
 * liquidations and Morpho Blue liquidations (morpho_scanner.mjs) through the sealed ApexAtomicFlashExecutor v2. All
 * logic lives in keeper_engine.mjs. APEX_HYPEREVM_INDEX_RPC_URL (optional) serves the Morpho log index: an endpoint that
 * answers wide eth_getLogs ranges (rpc.hyperlend.finance serves 500k blocks) finishes the first index in minutes.
 *
 * Ships DRY_RUN (liveBroadcast: false). Without APEX_EXECUTOR_ADDRESS it prices every opportunity against a virtual
 * copy of the sealed bytecode (eth_call state overrides), so the dry run shows what the deployed contract would capture.
 * It broadcasts only when APEX_MEV_LIVE_ARMED=1, the executor's runtime bytecode matches the sealed artifact, the key
 * is the executor's operator, and every gate in keeper_engine.mjs passes. Telemetry: state/paper/mev_bot/ws_events.jsonl
 * (rotated) and state/paper/mev_bot/keeper_status.json. Kill switch: create state/paper/mev_bot/HALT.
 *
 * Usage:
 *   node mev_bot/hyperevm_ws_keeper.mjs --once
 *   node mev_bot/hyperevm_ws_keeper.mjs --poll-ms 1000          # WS newHeads when APEX_HYPEREVM_WS_URL is set
 */

import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { ethers } from "ethers";
import { assertLaunchLockIntact } from "./verify_launch_lock.mjs";
import { CHAIN_ID, PUBLIC_RPC, makeRpc, loadArtifact, fetchHlMids, sleep } from "./hyperevm_common.mjs";
import { createKeeper, loadConfig } from "./keeper_engine.mjs";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
try {
  const envFile = path.join(__dirname, ".env");
  if (fs.existsSync(envFile)) (await import("dotenv")).config({ path: envFile, quiet: true });
} catch {
  // dry run works without dotenv
}

const RPC_URL = process.env.APEX_HYPEREVM_RPC_URL || PUBLIC_RPC;
const WS_URL = process.env.APEX_HYPEREVM_WS_URL || "";
const INDEX_RPC_URL = process.env.APEX_HYPEREVM_INDEX_RPC_URL || "";
const STARTUP_EVENT = { mode: "DRY_RUN_WS_KEEPER", liveBroadcast: false };

function operatorKey() {
  // The operator is the hot key. APEX_SEARCHER_KEY is the v1 name; APEX_DEPLOYER_KEY works because the deployer
  // becomes the operator by default. Whichever is used must equal the executor's on-chain operator (checked in init).
  const raw = (process.env.APEX_OPERATOR_KEY || process.env.APEX_SEARCHER_KEY || process.env.APEX_DEPLOYER_KEY || "").trim();
  const k = raw.startsWith("0x") ? raw : `0x${raw}`;
  return /^0x[0-9a-fA-F]{64}$/.test(k) ? k : null;
}

let midsCache = { at: 0, value: {} };
async function mids() {
  if (Date.now() - midsCache.at < 15_000) return midsCache.value;
  midsCache = { at: Date.now(), value: await fetchHlMids() };
  return midsCache.value;
}

async function main() {
  const args = process.argv.slice(2);
  const runOnce = args.includes("--once");
  const pollIdx = args.indexOf("--poll-ms");
  const pollMs = pollIdx >= 0 ? Math.max(250, parseInt(args[pollIdx + 1] || "1000", 10)) : 1000;

  const config = loadConfig(process.env);
  const artifact = loadArtifact();
  if (!artifact) throw new Error("missing mev_bot/artifacts/ApexAtomicFlashExecutor.json (npm run compile)");
  if (config.liveArmed) assertLaunchLockIntact({ requireArtifact: true });

  const rpc = makeRpc(RPC_URL);
  const chainId = Number(BigInt(await rpc.call("eth_chainId", [])));
  if (chainId !== CHAIN_ID) throw new Error(`RPC is chain ${chainId}, expected ${CHAIN_ID}`);

  let signer = null;
  let provider = null;
  if (config.liveArmed) {
    const key = operatorKey();
    if (!key) throw new Error("LIVE_ARMED=1 requires APEX_OPERATOR_KEY (the executor's operator hot key)");
    provider = new ethers.JsonRpcProvider(RPC_URL, CHAIN_ID, { staticNetwork: true, cacheTimeout: -1 });
    signer = new ethers.Wallet(key, provider);
  }

  const indexRpc = INDEX_RPC_URL && INDEX_RPC_URL !== RPC_URL ? makeRpc(INDEX_RPC_URL, { timeoutMs: 30_000 }) : null;
  const keeper = createKeeper({ rpc, indexRpc, config, artifact, signer, provider, mids });
  const info = await keeper.init();
  console.log(`[keeper v2] ${config.liveArmed ? "LIVE_ARMED" : STARTUP_EVENT.mode} executor=${info.executor}${info.virtual ? " (virtual: dry-run pricing of the sealed bytecode)" : ""} pools=${info.pools}`);
  for (const r of info.rejected) console.log(`[keeper v2] pool refused: ${r.label} — ${r.reasons.join("; ")}`);
  const ms = info.morphoScanner;
  if (ms) {
    console.log(ms.error ? `[keeper v2.1] Morpho scanner off: ${ms.error}` : `[keeper v2.1] Morpho scanner: ${ms.markets} markets, multicall=${ms.multicall}, cursor=${ms.cursor ?? "none (indexing from the first market)"}, known=${ms.known}, oracle feeds watched=${ms.oracleWatch}`);
    for (const d of ms.disabled || []) console.log(`[keeper v2.1] Morpho market off: ${d.label} — ${d.reason}`);
  }

  const report = (ev) =>
    console.log(
      `[#${ev.blockNumber} ${ev.gasGwei} gwei ${ev.latencyMs}ms ${ev.mode}] ` +
        `spreads=${(ev.pairSpreads || []).map((s) => `${s.pair}:${s.spreadBp}bp`).join(" ") || "-"} ` +
        `arb=${ev.arbOpportunity ? `${ev.arbOpportunity.kind} net=$${ev.arbOpportunity.netUsd ?? "?"}` : "-"} ` +
        `borrowers=${ev.activeBorrowers} liq=${ev.liquidatableNow}` +
        (ev.morphoScan ? ` morpho=${ev.morphoScan.positions}pos/${ev.morphoScan.atRisk}risk/${ev.morphoLiquidatableNow}liq${ev.morphoScan.index && !ev.morphoScan.index.complete ? ` idx-behind=${ev.morphoScan.index.behind}` : ""}` : "") +
        (ev.morphoOpportunity?.netUsd != null ? ` morphoNet=$${ev.morphoOpportunity.netUsd}` : "") +
        (ev.executionResult ? ` exec=${ev.executionResult.status}` : "") +
        (ev.breaker !== "OK" ? ` BREAKER=${ev.breaker}` : "")
    );

  if (runOnce) {
    report(await keeper.scanOnce());
    return;
  }

  let scanning = false;
  let lastHeadAt = 0;
  const scan = async () => {
    if (scanning) return;
    scanning = true;
    try {
      report(await keeper.scanOnce());
    } catch (err) {
      console.error("[keeper v2 scan err]", err?.message || err);
    } finally {
      scanning = false;
    }
  };

  if (WS_URL && typeof WebSocket === "function") {
    const connect = (backoff = 1000) => {
      const ws = new WebSocket(WS_URL);
      ws.addEventListener("open", () => {
        backoff = 1000;
        ws.send(JSON.stringify({ jsonrpc: "2.0", id: 1, method: "eth_subscribe", params: ["newHeads"] }));
        console.log(`[keeper v2] subscribed to newHeads on ${WS_URL.replace(/\/\/[^@/]+@/, "//***@").replace(/([?&](api[-_]?key|key|token)=)[^&]+/gi, "$1***")}`);
      });
      ws.addEventListener("message", (msg) => {
        try {
          if (JSON.parse(String(msg.data))?.params?.result?.number) {
            lastHeadAt = Date.now();
            scan();
          }
        } catch {
          // ignore non-JSON frames
        }
      });
      ws.addEventListener("close", () => setTimeout(() => connect(Math.min(15_000, backoff * 2)), backoff));
      ws.addEventListener("error", () => {});
    };
    connect();
    // Heartbeat: a silent socket must not silently stop the keeper; fall back to polling while heads are missing.
    for (;;) {
      await sleep(pollMs);
      if (Date.now() - lastHeadAt > Math.max(5_000, pollMs * 3)) await scan();
    }
  }

  console.log(`[keeper v2] HTTP poll every ${pollMs} ms`);
  for (;;) {
    await scan();
    await sleep(pollMs);
  }
}

main().catch((err) => {
  console.error("[FATAL]", err?.message || err);
  process.exit(1);
});
