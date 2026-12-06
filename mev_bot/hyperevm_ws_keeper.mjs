/**
 * APEX MEV kit v2.2 — HyperEVM (chain 999) keeper: cross-pool flash-swap arbitrage, zero-capital HyperLend
 * liquidations and Morpho Blue liquidations (morpho_scanner.mjs) through the sealed ApexAtomicFlashExecutor v2. All
 * logic lives in keeper_engine.mjs. APEX_HYPEREVM_INDEX_RPC_URL (optional) serves the Morpho log index: an endpoint that
 * answers wide eth_getLogs ranges (rpc.hyperlend.finance serves 500k blocks) finishes the first index in minutes.
 * PR-M3: it is used even when the same URL is also listed in APEX_HYPEREVM_RPC_URLS (its own client keeps the 30 s
 * timeout and the wide-range index pace; the scan client keeps its short timeouts).
 *
 * Ships DRY_RUN (liveBroadcast: false). Without APEX_EXECUTOR_ADDRESS it prices every opportunity against a virtual
 * copy of the sealed bytecode (eth_call state overrides), so the dry run shows what the deployed contract would capture.
 * It broadcasts only when APEX_MEV_LIVE_ARMED=1, the executor's runtime bytecode matches the sealed artifact, the key
 * is the executor's operator, and every gate in keeper_engine.mjs passes. Telemetry: state/paper/mev_bot/ws_events.jsonl
 * (rotated) and state/paper/mev_bot/keeper_status.json. Kill switch: create state/paper/mev_bot/HALT.
 *
 * RPC (v2.2): APEX_HYPEREVM_RPC_URLS is a comma-separated list (else APEX_HYPEREVM_RPC_URL, else the public endpoint).
 * Every URL must answer chain 999 at startup or it is dropped; reads fail over between the rest on transport errors.
 * Transactions (nonce, balance, broadcast, receipt) go through the first verified URL only. New heads that arrive during
 * a scan queue exactly one rescan (none is silently dropped). Every log line passes through redactUrl(): private
 * endpoints keep only scheme://host.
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
import {
  CHAIN_ID, makeRpc, makeFailoverRpc, rpcUrlsFromEnv, loadArtifact, fetchHlMids, sleep, redactUrl, createCoalescedRunner,
} from "./hyperevm_common.mjs";
import { createKeeper, loadConfig, makeIndexRpc } from "./keeper_engine.mjs";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
try {
  const envFile = path.join(__dirname, ".env");
  if (fs.existsSync(envFile)) (await import("dotenv")).config({ path: envFile, quiet: true });
} catch {
  // dry run works without dotenv
}

const RPC_URLS = rpcUrlsFromEnv(process.env);
const WS_URL = process.env.APEX_HYPEREVM_WS_URL || "";
const INDEX_RPC_URL = process.env.APEX_HYPEREVM_INDEX_RPC_URL || "";
const STARTUP_EVENT = { mode: "DRY_RUN_WS_KEEPER", liveBroadcast: false };

// Every line this process prints goes through redactUrl (RPC/WS URLs carry API keys in their path or query).
const say = (msg) => console.log(redactUrl(String(msg)));
const warn = (msg) => console.error(redactUrl(String(msg)));
const errLine = (err) => redactUrl(err?.shortMessage || err?.message ? err : String(err));
process.on("unhandledRejection", (err) => {
  warn(`[FATAL unhandled rejection] ${errLine(err)}`);
  process.exit(1);
});
process.on("uncaughtException", (err) => {
  warn(`[FATAL uncaught exception] ${errLine(err)}`);
  process.exit(1);
});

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

/** The URLs that answer chain 999 now (fail closed: an unreachable or wrong-chain endpoint is not used). */
async function verifiedEndpoints(urls) {
  const ok = [];
  for (const u of urls) {
    try {
      const id = Number(BigInt(await makeRpc(u, { retries: 1, timeoutMs: 6000 }).call("eth_chainId", [])));
      if (id === CHAIN_ID) ok.push(u);
      else say(`[keeper v2.2] RPC ${u} is chain ${id}, not ${CHAIN_ID}: not used`);
    } catch (err) {
      say(`[keeper v2.2] RPC ${u} did not answer eth_chainId (${errLine(err)}): not used`);
    }
  }
  return ok;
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

  const urls = await verifiedEndpoints(RPC_URLS);
  if (!urls.length) throw new Error(`no RPC endpoint answered chain ${CHAIN_ID} (${RPC_URLS.map(redactUrl).join(", ")})`);
  const rpc = urls.length > 1
    ? makeFailoverRpc(urls, { retries: 1, timeoutMs: 4000, onSwitch: (s) => say(`[keeper v2.2] RPC failover ${s.from} -> ${s.to} (${s.reason})`) })
    : makeRpc(urls[0]);
  say(`[keeper v2.2] RPC (chain ${CHAIN_ID} verified): ${urls.join(", ")}${urls.length > 1 ? " — reads fail over in this order" : ""}`);

  let signer = null;
  let provider = null;
  if (config.liveArmed) {
    const key = operatorKey();
    if (!key) throw new Error("LIVE_ARMED=1 requires APEX_OPERATOR_KEY (the executor's operator hot key)");
    provider = new ethers.JsonRpcProvider(urls[0], CHAIN_ID, { staticNetwork: true, cacheTimeout: -1 });
    provider.pollingInterval = 250;
    signer = new ethers.Wallet(key, provider);
    say(`[keeper v2.2] transactions go through ${urls[0]} only`);
  }

  // The index endpoint gets its own client even when it is also a scan endpoint (makeIndexRpc): an operator who lists
  // the archive node in both still gets the 30 s timeout and the wide-chunk Borrow-log / Morpho index path.
  const indexRpc = await makeIndexRpc(INDEX_RPC_URL, { verify: verifiedEndpoints });
  if (INDEX_RPC_URL) say(`[keeper v2.2] index RPC ${indexRpc ? `${INDEX_RPC_URL} (30 s timeout, wide eth_getLogs ranges)` : `${INDEX_RPC_URL} did not answer chain ${CHAIN_ID}: not used`}`);
  const keeper = createKeeper({ rpc, indexRpc, config, artifact, signer, provider, mids, log: say });
  const info = await keeper.init();
  say(`[keeper v2.2] ${config.liveArmed ? "LIVE_ARMED" : STARTUP_EVENT.mode} executor=${info.executor}${info.virtual ? " (virtual: dry-run pricing of the sealed bytecode)" : ""} pools=${info.pools}`);
  say(`[keeper v2.2] HyperLend pool check: ${info.hyperlend?.ok ? "OK (AddressesProvider.getPool() matches)" : info.hyperlend?.reason}` +
    (info.bigBlocks ? ` | big blocks: ${info.bigBlocks.checked ? "operator on small blocks" : info.bigBlocks.reason}` : "") +
    (info.treasuryChecked ? " | treasury matches APEX_TREASURY_ADDRESS" : ""));
  if (info.pendingTx) say(`[keeper v2.6] pending-tx journal at start: ${info.pendingTx.ok ? info.pendingTx.state : `${info.pendingTx.reason} (no send until it resolves)`}`);
  say(`[keeper v2.2] breaker: revert gas <= $${config.maxRollingRevertGasUsd} per ${config.revertWindowS} s (HALT), ${config.maxConsecutiveReverts} reverts in a row -> ` +
    `${config.revertCooldownS > 0 ? `${config.revertCooldownS} s pause` : "HALT"}, operator HYPE floor ${config.minOperatorHype}, head age <= ${config.maxBlockAgeS} s, lag <= ${config.maxBlockLag} blocks`);
  for (const r of info.rejected) say(`[keeper v2] pool refused: ${r.label} — ${r.reasons.join("; ")}`);
  say(`[keeper v2.2] WOOFi PMM legs: ${info.woofi?.ok ? "ON (router.wooPool() matches, pool not paused)" : `off — ${info.woofi?.reason || "not verified"}`}` +
    ` | arb sizing $${config.arbMinUsd}-$${config.arbMaxUsd} | HyperLend index from block ${config.hyperlendStartBlock}` +
    `${indexRpc ? " via the index RPC" : " (no index RPC: last APEX_INDEX_BACKFILL_BLOCKS only)"}${info.borrowerIndex?.note ? ` — ${info.borrowerIndex.note}` : ""}`);
  const ms = info.morphoScanner;
  if (ms) {
    say(ms.error ? `[keeper v2.1] Morpho scanner off: ${ms.error}` : `[keeper v2.1] Morpho scanner: ${ms.markets} markets, multicall=${ms.multicall}, cursor=${ms.cursor ?? "none (indexing from the first market)"}, known=${ms.known}, oracle feeds watched=${ms.oracleWatch}`);
    for (const d of ms.disabled || []) say(`[keeper v2.1] Morpho market off: ${d.label} — ${d.reason}`);
  }

  const report = (ev) =>
    say(
      `[#${ev.blockNumber} ${ev.gasGwei} gwei ${ev.latencyMs}ms ${ev.mode}] ` +
        `spreads=${(ev.pairSpreads || []).map((s) => `${s.pair}:${s.spreadBp}bp`).join(" ") || "-"} ` +
        `arb=${ev.arbOpportunity ? `${ev.arbOpportunity.kind} net=$${ev.arbOpportunity.netUsd ?? "?"}${ev.arbOpportunity.executable ? "" : " (not executable)"}` : "-"} ` +
        `borrowers=${ev.activeBorrowers} liq=${ev.liquidatableNow}` +
        (ev.morphoScan ? ` morpho=${ev.morphoScan.positions}pos/${ev.morphoScan.atRisk}risk/${ev.morphoLiquidatableNow}liq${ev.morphoScan.index && !ev.morphoScan.index.complete ? ` idx-behind=${ev.morphoScan.index.behind}` : ""}` : "") +
        (ev.morphoOpportunity?.netUsd != null ? ` morphoNet=$${ev.morphoOpportunity.netUsd}` : "") +
        (ev.executionResult ? ` exec=${ev.executionResult.status}` : "") +
        ((ev.stageErrors || []).length ? ` stageErr=${ev.stageErrors.map((e) => `${e.stage}:${e.error}`).join("|")}` : "") +
        (ev.breaker !== "OK" ? ` BREAKER=${ev.breaker}` : "")
    );

  if (runOnce) {
    report(await keeper.scanOnce());
    return;
  }

  // One scan at a time; heads that arrive meanwhile coalesce into exactly one immediate rescan.
  const runner = createCoalescedRunner(async () => report(await keeper.scanOnce()), {
    onError: (err) => warn(`[keeper v2 scan err] ${errLine(err)}`),
  });
  let lastHeadAt = 0;

  if (WS_URL && typeof WebSocket === "function") {
    const connect = (backoff = 1000) => {
      const ws = new WebSocket(WS_URL);
      ws.addEventListener("open", () => {
        backoff = 1000;
        ws.send(JSON.stringify({ jsonrpc: "2.0", id: 1, method: "eth_subscribe", params: ["newHeads"] }));
        say(`[keeper v2] subscribed to newHeads on ${WS_URL}`);
      });
      ws.addEventListener("message", (msg) => {
        try {
          if (JSON.parse(String(msg.data))?.params?.result?.number) {
            lastHeadAt = Date.now();
            runner.trigger();
          }
        } catch {
          // ignore non-JSON frames
        }
      });
      ws.addEventListener("close", () => {
        say(`[keeper v2] websocket ${WS_URL} closed; reconnecting in ${backoff} ms (HTTP polling covers the gap)`);
        setTimeout(() => connect(Math.min(15_000, backoff * 2)), backoff);
      });
      ws.addEventListener("error", () => {});
    };
    connect();
    // Heartbeat: a silent socket must not silently stop the keeper; fall back to polling while heads are missing.
    for (;;) {
      await sleep(pollMs);
      if (Date.now() - lastHeadAt > Math.max(5_000, pollMs * 3)) await runner.trigger();
    }
  }

  say(`[keeper v2] HTTP poll every ${pollMs} ms`);
  for (;;) {
    await runner.trigger();
    await sleep(pollMs);
  }
}

main().catch((err) => {
  warn(`[FATAL] ${errLine(err)}`);
  process.exit(1);
});
