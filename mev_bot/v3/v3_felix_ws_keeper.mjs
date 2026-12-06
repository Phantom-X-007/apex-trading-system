/**
 * APEX MEV kit v3.0 — Felix CDP (feUSD, Liquity V2 fork) liquidation keeper on WS newHeads. ADDITIVE: it wraps the
 * sealed felix_cdp_keeper.mjs (createFelixKeeper, every gate, the proceeds probe, felix_pending_tx.json) without
 * editing it; the launch lock seals this file too since Wave 67 (28/28).
 *
 * v2.5 Felix polled over HTTP (one scan per --poll-ms) and paid an eth_getBlockByNumber round trip per scan. v3:
 *   - scans are triggered by WS eth_subscribe("newHeads") (coalesced: a head during a scan queues exactly one rescan),
 *     with an HTTP heartbeat only while the socket is silent
 *   - the scan's gas context is the header itself (0 round trips while it is fresh)
 *   - allMids is a background snapshot (a scan never waits on api.hyperliquid.xyz; stale = no HYPE price = no send)
 *   - the trove reads stay one Multicall3 aggregate3 per round (round A price + count, round B troves: B needs A's price)
 *   - armed, every pre-send read leaves in ONE micro-batched round trip, the nonce comes from memory, and the signed
 *     transaction is broadcast to every verified endpoint in parallel (createFastBroadcastProvider)
 *   - the Felix breaker (felix_breaker_state.json + HALT) is mirrored in memory like the arbitrage keeper's (FastBreaker)
 *   - scoreFelixTroveBatch (Wave 60 PR-B6): an advisory trove batch scorer served by the Rust N-API kernel
 *     atom_oev_nash_bid_and_felix_batch, with the exact JS BigInt twin as fallback (APEX_NAPI_DISABLE=1, APEX_RUST_CORE=0 or
 *     no addon); it ranks, it never sends (every send still goes through the sealed keeper's gates and proceeds probe)
 *
 * Ships DISARMED: it signs only when APEX_FELIX_LIVE_ARMED=1 AND APEX_MEV_V3_LIVE_ARMED=1 (either alone: dry run), with
 * the launch lock intact, https:// (or loopback http://) RPC URLs and a wss:// (or loopback ws://) WS URL. State:
 * state/paper/mev_bot_v3/ (felix_breaker_state.json, felix_pending_tx.json, felix_events.jsonl, HALT, felix_v3_keeper_status.json);
 * mev_bot/HALT and the fleet's GLOBAL_HALT stop it too; armed, an active armed v2.5 Felix keeper refuses every send.
 *
 * Usage:
 *   node mev_bot/v3/v3_felix_ws_keeper.mjs --once
 *   node mev_bot/v3/v3_felix_ws_keeper.mjs
 */

import fs from "node:fs";
import path from "node:path";
import { performance } from "node:perf_hooks";
import { fileURLToPath } from "node:url";
import { ethers } from "ethers";
import { assertLaunchLockIntact } from "../verify_launch_lock.mjs";
import {
  CHAIN_ID, KIT_DIR, makeRpc, makeFailoverRpc, rpcUrlsFromEnv, fetchHlMids, redactUrl, sanitizeLogText, createCoalescedRunner, sleep,
} from "../hyperevm_common.mjs";
import { createFelixKeeper, loadFelixConfig, felixErr } from "../felix_cdp_keeper.mjs";
import {
  V3_KIT_VERSION, armedUrlProblem, makeFastProvider, makeFastRpc, makeHeaderRpc, makeCountingRpc, createHeadTracker,
  createSnapshotRefresher, createFastBroadcastProvider, createNonceCache, subscribeNewHeads,
} from "./v3_fast_rpc.mjs";
import {
  FastBreaker, BreakerMirror, V3_STATE_DIR, DEFAULT_EXTRA_HALT_FILES, V25_FELIX_STATUS_FILE, SIGNER_LOCK_DIR, v25ArmedConflict, loadV3Config, hypeToWei,
  assertSameBreakerPolicy, acquireSignerLock, createGasTelemetry,
} from "./v3_fast_keeper.mjs";

export const FELIX_V3_MODE_ARMED = "LIVE_ARMED_FELIX_DIRECT_EOA_V3";
export const FELIX_V3_MODE_DRY = "DRY_RUN_FELIX_KEEPER_V3";

/** The Rust N-API bridge (only when it loaded with every contract matching) and the exact JS BigInt twin of the stage kernel. */
async function loadFelixStageKernel(env = process.env) {
  let twin = null;
  try {
    twin = (await import("../../rust/apex-napi/fleet_twins.mjs")).atom_oev_nash_bid_and_felix_batch ?? null;
  } catch {
    twin = null;
  }
  if (env.APEX_NAPI_DISABLE === "1" || env.APEX_RUST_CORE === "0") return { bridge: null, twin, reason: "disabled (APEX_NAPI_DISABLE=1 or APEX_RUST_CORE=0)" };
  try {
    const b = (await import("../../rust/apex-napi/index.mjs")).default;
    if (b?.nativeLoaded === true && b.stageLoaded === true) return { bridge: b, twin, reason: "loaded" };
    return { bridge: null, twin, reason: (b?.nativeLoaded ? b.stageLoadReason : b?.loadReason) ?? "rust/apex-napi did not load" };
  } catch {
    return { bridge: null, twin, reason: "rust/apex-napi/index.mjs absent" };
  }
}
const FELIX_STAGE = await loadFelixStageKernel();

/** Which engine scores Felix trove batches in this process ("rust", "js_twin" or "unavailable"), and why. */
export function felixKernelStatus(stage = FELIX_STAGE) {
  return { engine: stage.bridge ? "rust" : stage.twin ? "js_twin" : "unavailable", reason: stage.reason };
}

/**
 * Advisory Felix trove batch scorer: liquidatable = collateral value x 1e4 < debt x mcr_bp (ICR strictly below MCR), seized =
 * min(collateral value, debt x (1e4 + bonus) / 1e4), net = seized - debt - gas, profitable = liquidatable and net > 0 and
 * net >= minProfitWei; profitable indices sorted by net (highest first, then index). Every amount is wei of one unit (feUSD;
 * the caller converts gas). The Rust kernel when loaded, else the exact JS twin (which throws the real refusal); with neither
 * it fails closed (nothing profitable). It decides no send.
 */
export function scoreFelixTroveBatch({ mcrBp, minProfitWei = 0n, troves }, stage = FELIX_STAGE) {
  const input = { felix: { mcr_bp: mcrBp, min_profit_wei: minProfitWei, troves } };
  if (stage.bridge) {
    try {
      return { engine: "rust", ...stage.bridge.atom_oev_nash_bid_and_felix_batch(input).felix };
    } catch {
      // the exact twin decides, and throws the same refusal for a real one
    }
  }
  if (stage.twin) return { engine: "js_twin", ...stage.twin(input).felix };
  return { engine: "unavailable", troves: [], profitable_count: 0n, profitable_indices: [], total_net_profit_wei: 0n };
}

/** The environment the sealed loadFelixConfig sees: APEX_FELIX_LIVE_ARMED stays "1" only with APEX_MEV_V3_LIVE_ARMED=1. */
export function effectiveFelixArmedEnv(env = process.env) {
  const armed = env.APEX_FELIX_LIVE_ARMED === "1" && env.APEX_MEV_V3_LIVE_ARMED === "1";
  return { ...env, APEX_FELIX_LIVE_ARMED: armed ? "1" : "0" };
}

/** Armed preflight: both flags, https:// / loopback RPC URLs, wss:// / loopback WS URL, and no active armed v2.5 Felix keeper. */
export function felixV3ArmPreflight({ env = process.env, urls = [], wsUrl = "", v25StatusFile = V25_FELIX_STATUS_FILE, now = () => Date.now() } = {}) {
  const v3Armed = env.APEX_MEV_V3_LIVE_ARMED === "1";
  const legacy = env.APEX_FELIX_LIVE_ARMED === "1";
  const armed = v3Armed && legacy;
  const problems = [];
  if (armed) {
    if (!urls.length) problems.push("no RPC endpoint configured");
    for (const u of urls) {
      const p = armedUrlProblem(u);
      if (p) problems.push(`RPC ${redactUrl(u)}: ${p}`);
    }
    if (!String(wsUrl || "").trim()) problems.push("APEX_HYPEREVM_WS_URL is required armed (the newHeads trigger)");
    else {
      const p = armedUrlProblem(wsUrl, { ws: true });
      if (p) problems.push(`WS ${redactUrl(wsUrl)}: ${p}`);
    }
    const conflict = v25ArmedConflict({ statusFile: v25StatusFile, armedMode: "LIVE_ARMED_FELIX_DIRECT_EOA", now });
    if (conflict) problems.push(conflict);
  }
  const notice = legacy && !v3Armed ? "APEX_FELIX_LIVE_ARMED=1 without APEX_MEV_V3_LIVE_ARMED=1: the v3 Felix keeper stays DRY_RUN" : null;
  return { armed, v3Armed, legacy, ok: problems.length === 0, problems, notice };
}

/** The Felix breaker's options, exactly as felix_cdp_keeper.createFelixKeeper builds them. */
export function felixBreakerOptions(config, stateDir, now = () => Date.now()) {
  return {
    maxConsecutiveReverts: config.maxConsecutiveReverts,
    maxDailyGasWei: hypeToWei(config.maxDailyGasHype),
    haltFile: path.join(stateDir, "HALT"),
    stateFile: path.join(stateDir, "felix_breaker_state.json"),
    now,
    maxRollingRevertGasUsd: config.maxRollingRevertGasUsd,
    revertWindowS: config.revertWindowS,
    revertCooldownS: config.revertCooldownS,
  };
}

/**
 * The sealed Felix keeper over the header rpc, with its Breaker swapped for a FastBreaker on the same files and
 * policy (checked) and mids served from a background snapshot. scanOnce() is the sealed scan plus v3 latency
 * telemetry; every send is the sealed maybeSend through `provider` (createFastBroadcastProvider when armed).
 */
export function createFelixWsKeeper({
  rpc, headTracker = createHeadTracker(), config, v3 = loadV3Config({}), signer = null, provider = null, mids = null, stateDir = V3_STATE_DIR,
  now = () => Date.now(), log = console.log, extraHaltFiles = DEFAULT_EXTRA_HALT_FILES, watchImpl = fs.watch,
  timers = { setInterval, clearInterval, setTimeout, clearTimeout }, sleepFn = sleep, mirrorEnabled = true,
  v25StatusFile = V25_FELIX_STATUS_FILE, signerLockDir = null, operatorAddress = null,
}) {
  const counted = makeCountingRpc(rpc);                 // network requests only (a header-served block is not one)
  const scanRpc = makeHeaderRpc(counted, headTracker);
  const midsNow = () => {
    try {
      return (typeof mids?.value === "function" ? mids.value() : null) || {};
    } catch {
      return {};
    }
  };
  const keeper = createFelixKeeper({
    rpc: scanRpc, config, signer, provider, mids: async () => midsNow(), stateDir, now, log, sleepFn, receiptPollMs: v3.receiptPollMs,
    haltFile: felixBreakerOptions(config, stateDir, now).haltFile,   // v3 keeps its own breaker files (the FastBreaker below)
  });
  const breaker = new FastBreaker(felixBreakerOptions(config, stateDir, now));
  assertSameBreakerPolicy(keeper.state.breaker, breaker);
  breaker.extraHaltFiles = [...extraHaltFiles];
  if (config.liveArmed && v25StatusFile) breaker.v25Conflict = () => v25ArmedConflict({ statusFile: v25StatusFile, armedMode: "LIVE_ARMED_FELIX_DIRECT_EOA", now });
  const gas = createGasTelemetry({ rpc, address: operatorAddress, floorWei: v3.gasFloorWei, maxAgeMs: v3.gasMaxAgeMs, now });
  const statusPath = path.join(stateDir, "felix_v3_keeper_status.json");
  const mirror = mirrorEnabled
    ? new BreakerMirror({ stateFile: breaker.stateFile, haltFiles: [breaker.haltFile, ...extraHaltFiles], debounceMs: v3.mirrorDebounceMs, maxAgeMs: v3.mirrorMaxAgeMs, now, watchImpl, timers })
    : null;
  breaker.attachMirror(mirror);
  keeper.state.breaker = breaker;
  const v3state = { scans: 0, last: null, started: false, lock: null, bg: null };

  async function init() {
    mirror?.start();
    try {
      return await initGated();
    } catch (err) {
      mirror?.stop();                                    // a failed init never leaks FSWatcher handles or the signer lock
      releaseLock();
      throw err;
    }
  }

  async function initGated() {
    const me = signer ? await signer.getAddress() : null;
    if (config.liveArmed && me) {
      const lock = acquireSignerLock({ address: me, dir: signerLockDir ?? (stateDir === V3_STATE_DIR ? SIGNER_LOCK_DIR : stateDir), now });
      if (!lock.ok) throw Object.assign(new Error(`ARMED Felix v3 refused: ${lock.reason}`), { v3Own: true });
      v3state.lock = lock;
    }
    const info = await keeper.init();
    gas.setAddress(operatorAddress || me || config.liquidator || null);
    await gas.refresh();
    return { ...info, kitVersion: V3_KIT_VERSION, mode: info.armed ? FELIX_V3_MODE_ARMED : FELIX_V3_MODE_DRY, mirror: mirror ? "fs.watch" : "off", stateDir };
  }

  async function scanOnce() {
    const p0 = performance.now();
    const before = counted.count();
    const servedBefore = headTracker.stats().served;
    const ev = await keeper.scanOnce();
    v3state.scans += 1;
    const latency = {
      scanMs: +(performance.now() - p0).toFixed(3), headServed: headTracker.stats().served > servedBefore, headAgeMs: headTracker.ageMs(),
      rpcRequests: counted.count() - before, midsAgeMs: typeof mids?.get === "function" ? mids.get().ageMs : null,
    };
    v3state.last = latency;
    const out = {
      ...ev, mode: keeper.state.armed ? FELIX_V3_MODE_ARMED : FELIX_V3_MODE_DRY, kitVersion: V3_KIT_VERSION, latency,
      transport: typeof provider?.stats === "function" ? provider.stats() : null, ...gas.fields(), troveScorer: felixKernelStatus().engine,
    };
    try {                                               // the fleet supervisor's gas-floor telemetry
      const status = { asOfUtc: ev.asOfUtc ?? new Date(now()).toISOString(), mode: out.mode, armed: keeper.state.armed, lastBlock: ev.blockNumber ?? null, breaker: ev.breaker ?? null, ...gas.fields() };
      fs.writeFileSync(`${statusPath}.tmp`, `${sanitizeLogText(JSON.stringify(status, null, 2), { hex64: false })}\n`, "utf-8");
      fs.renameSync(`${statusPath}.tmp`, statusPath);
    } catch {
      // status is advisory
    }
    return out;
  }

  function releaseLock() {
    v3state.lock?.release();
    v3state.lock = null;
  }

  function startBackground() {
    if (v3state.started) return;
    v3state.started = true;
    if (typeof mids?.start === "function") mids.start();
    v3state.bg = timers.setInterval(() => gas.refresh(), v3.gasRefreshMs);   // refresh() never rejects
    v3state.bg?.unref?.();
  }

  function stopBackground() {
    v3state.started = false;
    if (typeof mids?.stop === "function") mids.stop();
    if (v3state.bg) timers.clearInterval(v3state.bg);
    v3state.bg = null;
    mirror?.stop();
    releaseLock();
  }

  return {
    init, scanOnce, startBackground, stopBackground, keeper, state: keeper.state, breaker, mirror, headTracker, scanRpc, counted, v3state, gas,
    scoreTroves: scoreFelixTroveBatch, troveScorer: felixKernelStatus,
  };
}

// ---------------------------------------------------------------------------------------------------------------
// CLI
// ---------------------------------------------------------------------------------------------------------------
async function verifiedEndpoints(urls, say) {
  const ok = [];
  for (const u of urls) {
    try {
      const id = Number(BigInt(await makeRpc(u, { retries: 1, timeoutMs: 6000 }).call("eth_chainId", [])));
      if (id === CHAIN_ID) ok.push(u);
      else say(`[felix v3] RPC ${redactUrl(u)} is chain ${id}, not ${CHAIN_ID}: not used`);
    } catch (err) {
      say(`[felix v3] RPC ${redactUrl(u)} did not answer eth_chainId (${felixErr(err)}): not used`);
    }
  }
  return ok;
}

function felixKey(env) {
  const raw = String(env.APEX_FELIX_KEEPER_KEY || "").trim();
  const k = raw.startsWith("0x") ? raw : `0x${raw}`;
  return /^0x[0-9a-fA-F]{64}$/.test(k) ? k : null;
}

async function main() {
  const say = (msg) => console.log(sanitizeLogText(String(msg), { hex64: false }));
  const warn = (msg) => console.error(sanitizeLogText(String(msg), { hex64: false }));
  process.on("unhandledRejection", (err) => {
    warn(`[FATAL unhandled rejection] ${felixErr(err)}`);
    process.exit(1);
  });
  try {
    const envFile = path.join(KIT_DIR, ".env");                  // mev_bot/.env, the same file the v2.5 keepers read
    if (fs.existsSync(envFile)) (await import("dotenv")).config({ path: envFile, quiet: true });
  } catch {
    // the dry run works without dotenv
  }
  const env = process.env;
  const args = process.argv.slice(2);
  const runOnce = args.includes("--once");
  const pollIdx = args.indexOf("--poll-ms");
  const pollMs = pollIdx >= 0 ? Math.max(250, parseInt(args[pollIdx + 1] || "1000", 10) || 1000) : 1000;
  const v3 = loadV3Config(env);
  const rpcUrls = rpcUrlsFromEnv(env);
  const WS_URL = String(env.APEX_HYPEREVM_WS_URL || "").trim();
  const pre = felixV3ArmPreflight({ env, urls: rpcUrls, wsUrl: WS_URL });
  if (pre.notice) say(`[felix v3] ${pre.notice}`);
  if (!pre.ok) throw Object.assign(new Error(`armed preflight refused: ${pre.problems.join("; ")}`), { v3Own: true });
  const config = loadFelixConfig(effectiveFelixArmedEnv(env));
  if (config.liveArmed) assertLaunchLockIntact({ requireArtifact: false });
  const urls = await verifiedEndpoints(rpcUrls, say);
  if (!urls.length) throw Object.assign(new Error(`no RPC endpoint answered chain ${CHAIN_ID} (${rpcUrls.map(redactUrl).join(", ")})`), { v3Own: true });
  const rpc = urls.length > 1
    ? makeFailoverRpc(urls, { retries: 1, timeoutMs: 4000, onSwitch: (s) => say(`[felix v3] RPC failover ${s.from} -> ${s.to}`) })
    : makeRpc(urls[0]);
  let signer = null;
  let provider = null;
  if (config.liveArmed) {
    const key = felixKey(env);
    if (!key) throw Object.assign(new Error("ARMED Felix v3 requires APEX_FELIX_KEEPER_KEY (a fresh gas-only hot wallet)"), { v3Own: true });
    signer = new ethers.Wallet(key, makeFastProvider(urls[0], { armed: true }));
    provider = createFastBroadcastProvider({
      endpoints: urls.map((u) => makeFastRpc(u, { timeoutMs: v3.broadcastTimeoutMs })), nonceCache: createNonceCache(), journal: null,
      receiptPollMs: v3.receiptPollMs, maxBatch: v3.presendBatchMax,
    });
    say(`[felix v3] ARMED: pre-send reads via ${redactUrl(urls[0])} (one micro-batched round trip); broadcast fans out to ${urls.length} endpoint(s)`);
  }
  const headTracker = createHeadTracker({ maxServeMs: v3.maxHeadServeMs });
  const mids = createSnapshotRefresher({ name: "allMids", load: () => fetchHlMids(), intervalMs: v3.midsRefreshMs, maxAgeMs: v3.midsMaxAgeMs });
  await mids.refresh();
  const fk = createFelixWsKeeper({ rpc, headTracker, config, v3, signer, provider, mids, log: say });
  process.once("exit", () => fk.stopBackground());       // releases the signer lock
  for (const sig of ["SIGINT", "SIGTERM"]) process.once(sig, () => process.exit(0));
  const info = await fk.init();
  say(`[felix v3] ${info.mode} liquidator=${info.liquidator} breaker=${info.mirror}`);
  for (const b of info.branches) say(`[felix v3] branch ${b.branch}: ${b.ok ? "verified" : b.reason}`);
  const report = (ev) => say(
    `[#${ev.blockNumber} ${ev.gasGwei} gwei ${ev.latency.scanMs}ms head=${ev.latency.headServed ? "newHeads" : "rpc"} rpc=${ev.latency.rpcRequests} ${ev.mode}] ` +
      (ev.branches.map((b) => `${b.branch}:${b.troves}tr/${b.liquidatable}liq/${b.zombies}zmb`).join(" ") || "no verified branch") +
      (ev.opportunity ? ` plan=${ev.opportunity.branch} x${ev.opportunity.troveIds.length} net=$${ev.opportunity.netUsdAfterProbe}` : "") +
      (ev.executionResult ? ` exec=${ev.executionResult.status}` : "") +
      (ev.breaker !== "OK" ? ` BREAKER=${ev.breaker}` : ""),
  );
  if (runOnce) {
    report(await fk.scanOnce());
    fk.stopBackground();
    return;
  }
  fk.startBackground();
  const runner = createCoalescedRunner(async () => report(await fk.scanOnce()), { onError: (err) => warn(`[felix v3 scan err] ${felixErr(err)}`) });
  if (WS_URL) {
    const sub = subscribeNewHeads({
      url: WS_URL,
      silentTimeoutMs: v3.wsSilentTimeoutMs,
      onHead: (h) => {
        if (headTracker.update(h)) runner.trigger();
      },
      onStatus: (s) => say(`[felix v3] ws ${s.event}${s.inMs != null ? ` (${s.inMs} ms)` : ""} ${s.url}`),
    });
    if (!sub.ok) say(`[felix v3] ${sub.reason}: HTTP heartbeat polling only`);
  } else {
    say(`[felix v3] no APEX_HYPEREVM_WS_URL: HTTP poll every ${pollMs} ms`);
  }
  const beat = WS_URL ? v3.heartbeatMs : pollMs;
  for (;;) {
    await sleep(beat);
    const age = headTracker.ageMs();
    if (!WS_URL || age == null || age > Math.max(5_000, beat * 2)) await runner.trigger();
  }
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  main().catch((err) => {
    console.error(sanitizeLogText(`[FATAL] ${err?.felixOwn || err?.v3Own ? err.message : felixErr(err)}`, { hex64: false }));
    process.exit(1);
  });
}
