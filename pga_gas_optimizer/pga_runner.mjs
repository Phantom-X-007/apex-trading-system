#!/usr/bin/env node
// APEX Wave 18-C: live PGA fee-advisory runner (Node >= 20, ZERO dependencies, read-only, ships DISARMED).
//
//   node pga_runner.mjs --once | --poll-ms 1000 | --sample  [--env-file F] [--out-dir D] [--chains 999,43114]
//
// Per chain it races the configured read-only RPCs (rpc_race_monitor.mjs), takes eth_feeHistory from the best-ranked
// endpoint whose answer parses, runs the exact-BigInt Nash calibrator (pga_calibrator.mjs) for a ladder of reference
// profit tiers, and atomically writes state/paper/pga_gas_optimizer/fee_advisory.json (+ a rotated events.jsonl).
// A keeper reads that file (or imports calibrate() and feeds it the advisory's market block) and adds ZERO RPC calls.
//
// Safety: PGA_LIVE_ARMED must be unset/"0" (anything else exits 2); a HALT file stops all RPC and publishes a halted
// advisory; the only methods ever sent are the six read-only ones; every logged/published string is URL-redacted;
// corrupt / stale / unparsable data yields status NO_ADVICE for that chain (never a guessed fee). Keepers must act only
// on tiers whose decision is exactly "BID" from an advisory that is mode "live", not halted, and not past validUntilMs.

import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import {
  E18, PgaInputError, calibrate, gweiToWei, parseFeeHistory, summarizeFeeHistory, toBig, toJsonSafe, floorDiv,
} from "./pga_calibrator.mjs";
import {
  ArmedRefusedError, HaltError, READ_ONLY_METHODS, RaceMonitor, assertDisarmed, createRpcClient, createWsNewHeadsRacer, haltFilePresent, pollRound, redactUrl,
  systemClock, validateWsRpcUrl, verifyChainIds,
} from "./rpc_race_monitor.mjs";

export const ADVISORY_SCHEMA = "apex.pga_gas_optimizer.fee_advisory.v1";
export const FLEET_ADVISORY_CONTRACT_VERSION = "1";
export const PGA_SHADOW_READINESS_SCHEMA = "apex.pga_gas_optimizer.shadow_readiness.v1";
export const PGA_LIVE_CAPABLE = false;
export const SAMPLE_NOW_MS = 1_795_737_600_000; // 2026-11-27T00:00:00Z (same fixed clock as the Python spec)

const HERE = path.dirname(fileURLToPath(import.meta.url));
export const REPO_ROOT = path.resolve(HERE, "..");
export const DEFAULT_STATE_DIR = path.join(REPO_ROOT, "state", "paper", "pga_gas_optimizer");
const DEFAULT_HALT_FILES = [path.join(DEFAULT_STATE_DIR, "HALT"), path.join(REPO_ROOT, "state", "paper", "mev_bot", "HALT")];

// Load sibling Wave 44-A calibrator when present alongside pga_runner.mjs (allows isolated 3-file mutation copies in unit tests).
const FLASHBLOCKS_CALIBRATOR = fs.existsSync(path.join(HERE, "flashblocks_timeboost_calibrator.mjs"))
  ? await import("./flashblocks_timeboost_calibrator.mjs")
  : null;

// Load sibling Wave 49 S2-A Rust N-API (`fleet_kernels/1`) PGA kernel when present alongside pga_runner.mjs.
const NATIVE_PGA_KERNEL = fs.existsSync(path.join(HERE, "native_pga_kernel.mjs"))
  ? await import("./native_pga_kernel.mjs")
  : null;

/** Pure-PGA, zero-SVR chains. blockTimeMs / maxGasGwei are DEFAULTS: override per chain via env, verify before relying. */
export const CHAINS = Object.freeze({
  999: { name: "HyperEVM", blockTimeMs: 1_000, maxGasGwei: "5000" },
  43114: { name: "Avalanche C-Chain", blockTimeMs: 2_000, maxGasGwei: "1000" },
  196: { name: "X Layer", blockTimeMs: 1_000, maxGasGwei: "1000" },
  14: { name: "Flare", blockTimeMs: 1_800, maxGasGwei: "1000" },
  9745: { name: "Plasma", blockTimeMs: 1_000, maxGasGwei: "1000" },
  // Wave 58: the fleet's Ethereum L1 / Base / Arbitrum consumers now get a live (or explicit HOLD) advisory too.
  1: { name: "Ethereum", blockTimeMs: 12_000, maxGasGwei: "300" },
  8453: { name: "Base", blockTimeMs: 2_000, maxGasGwei: "10" },
  42161: { name: "Arbitrum One", blockTimeMs: 250, maxGasGwei: "10" },
});

export const DEFAULT_CHAINS = Object.freeze([999, 43114, 196, 14, 9745, 1, 8453, 42161]);

/**
 * Wave 58: chain-indexed minimum net-profit floors (USD micros) replacing the L1-era flat $1.50-$5.00 floors:
 *   - Ethereum L1: a flat $3.00;
 *   - sub-cent-gas chains (HyperEVM, X Layer, Flare, Base, Arbitrum, Plasma, Sui): max($0.08, 5 x gas_usd);
 *   - other chains: max($0.25, 5 x gas_usd).
 */
export const ETH_L1_MIN_NET_PROFIT_USD_MICROS = 3_000_000n;
export const SUB_CENT_MIN_NET_PROFIT_USD_MICROS = 80_000n;
export const DEFAULT_MIN_NET_PROFIT_USD_MICROS = 250_000n;
export const SUB_CENT_GAS_CHAINS = Object.freeze(new Set(["999", "196", "14", "8453", "42161", "9745", "sui"]));
export function chainMinNetProfitFloorUsdMicros(chainId, gasUsdMicros = 0n) {
  const id = String(chainId).toLowerCase();
  const gas = typeof gasUsdMicros === "bigint" && gasUsdMicros > 0n ? gasUsdMicros : 0n;
  if (id === "1") return ETH_L1_MIN_NET_PROFIT_USD_MICROS;
  const floor = SUB_CENT_GAS_CHAINS.has(id) ? SUB_CENT_MIN_NET_PROFIT_USD_MICROS : DEFAULT_MIN_NET_PROFIT_USD_MICROS;
  const fiveX = 5n * gas;
  return fiveX > floor ? fiveX : floor;
}

export class UsageError extends Error {
  constructor(message) {
    super(message);
    this.name = "UsageError";
  }
}
export class ConfigError extends Error {
  constructor(message) {
    super(message);
    this.name = "ConfigError";
  }
}

export const USAGE = `usage: node pga_runner.mjs (--once | --poll-ms <ms> | --sample) [--env-file <file>] [--out-dir <dir>] [--chains <ids>]
  --once         one read-only race + calibration pass, write the advisory, exit
  --poll-ms <ms> repeat every <ms> (250..3600000) until SIGINT/SIGTERM
  --sample       offline fixtures only (no network); writes fee_advisory.sample.json / events.sample.jsonl
  --env-file F   KEY=VALUE file; only PGA_* keys are accepted
  --out-dir D    output directory (default state/paper/pga_gas_optimizer)
  --chains L     comma list of chain ids (default PGA_CHAINS or ${DEFAULT_CHAINS.join(",")})
exit codes: 0 ok, 1 no chain produced advice, 2 usage/config/armed refusal, 3 HALT file present`;

// --------------------------------------------------------------------------- args / env

export function parseArgs(argv) {
  const a = { mode: null, pollMs: null, envFile: null, outDir: null, chains: null, help: false };
  const setMode = (m) => {
    if (a.mode !== null) throw new UsageError("choose exactly one of --once, --poll-ms, --sample");
    a.mode = m;
  };
  for (let i = 0; i < argv.length; i++) {
    const t = argv[i];
    const val = () => {
      if (i + 1 >= argv.length || argv[i + 1].startsWith("--")) throw new UsageError(`${t} needs a value`);
      return argv[++i];
    };
    if (t === "--help" || t === "-h") a.help = true;
    else if (t === "--once") setMode("once");
    else if (t === "--sample") setMode("sample");
    else if (t === "--poll-ms") {
      setMode("poll");
      const v = val();
      if (!/^[1-9][0-9]{0,7}$/.test(v) || Number(v) < 250 || Number(v) > 3_600_000) throw new UsageError("--poll-ms must be an integer in 250..3600000");
      a.pollMs = Number(v);
    } else if (t === "--env-file") a.envFile = val();
    else if (t === "--out-dir") a.outDir = val();
    else if (t === "--chains") a.chains = val();
    else throw new UsageError(`unknown argument ${redactUrl(t).slice(0, 40)}`);
  }
  if (!a.help && a.mode === null) a.mode = "once";
  return a;
}

/** KEY=VALUE lines; only PGA_* keys are ever loaded so a stray private key in the file cannot enter the process env. */
export function parseEnvText(text) {
  const out = {};
  for (const [i, raw] of String(text).split(/\r?\n/).entries()) {
    const line = raw.trim();
    if (!line || line.startsWith("#")) continue;
    const eq = line.indexOf("=");
    if (eq < 1) throw new ConfigError(`env file line ${i + 1}: expected KEY=VALUE`);
    const key = line.slice(0, eq).trim();
    if (!/^PGA_[A-Z0-9_]+$/.test(key)) throw new ConfigError(`env file line ${i + 1}: only PGA_* keys are accepted`);
    let value = line.slice(eq + 1).trim();
    if ((value.startsWith('"') && value.endsWith('"') && value.length >= 2) || (value.startsWith("'") && value.endsWith("'") && value.length >= 2)) value = value.slice(1, -1);
    out[key] = value;
  }
  return out;
}

const csv = (s) => String(s).split(",").map((x) => x.trim()).filter(Boolean);
const USD_RE = /^(0|[1-9][0-9]{0,9})(\.[0-9]{1,6})?$/;

function envInt(env, key, def, min, max) {
  const raw = env[key];
  if (raw === undefined || raw === "") return def;
  if (!/^(0|[1-9][0-9]{0,15})$/.test(raw) || Number(raw) < min || Number(raw) > max) throw new ConfigError(`${key} must be an integer in ${min}..${max}`);
  return Number(raw);
}

function usdToMicros(text, name) {
  if (!USD_RE.test(text)) throw new ConfigError(`${name} is not a USD amount (max 6 decimals)`);
  const [w, f = ""] = text.split(".");
  return BigInt(w) * 1_000_000n + BigInt(f.padEnd(6, "0"));
}

export function loadConfig(env, { chains: chainsOverride = null } = {}) {
  try {
    const ids = csv(chainsOverride ?? env.PGA_CHAINS ?? DEFAULT_CHAINS.join(",")).map((x) => {
      if (!/^[1-9][0-9]{0,9}$/.test(x) || !(Number(x) in CHAINS)) throw new ConfigError(`unsupported chain id ${redactUrl(x).slice(0, 12)}`);
      return Number(x);
    });
    if (ids.length === 0 || new Set(ids).size !== ids.length) throw new ConfigError("PGA_CHAINS must list each supported chain once");
    const percentiles = csv(env.PGA_PERCENTILES ?? "10,25,50,75,90").map(Number);
    const tiers = csv(env.PGA_TIERS_USD ?? "1,5,25,100,500").map((t, i) => usdToMicros(t, `PGA_TIERS_USD[${i}]`));
    if (tiers.length < 1 || tiers.length > 16) throw new ConfigError("PGA_TIERS_USD needs 1..16 tiers");
    const chains = ids.map((id) => {
      const k = (n) => `${n}_${id}`;
      const urls = csv(env[k("PGA_RPC_URLS")] ?? "");
      const wsUrls = csv(env[k("PGA_WS_URLS")] ?? "");
      for (const u of wsUrls) validateWsRpcUrl(u);
      const price = env[k("PGA_NATIVE_USD_MICROS")];
      return {
        chainId: id,
        name: CHAINS[id].name,
        rpcUrls: urls,
        wsUrls,
        blockTimeMs: envInt(env, k("PGA_BLOCK_TIME_MS"), CHAINS[id].blockTimeMs, 50, 600_000),
        estGas: BigInt(envInt(env, k("PGA_EST_GAS"), 450_000, 21_000, 1_000_000_000)),
        competitorCount: envInt(env, k("PGA_COMPETITORS"), 3, 0, 64),
        revertGasFractionBp: BigInt(envInt(env, k("PGA_REVERT_GAS_FRACTION_BP"), 4_000, 0, 10_000)),
        maxGasGwei: env[k("PGA_MAX_GAS_GWEI")] ?? CHAINS[id].maxGasGwei,
        maxBidShareBp: BigInt(envInt(env, "PGA_MAX_BID_SHARE_BP", 5_000, 1, 10_000)),
        nativePriceUsdMicros: price === undefined || price === "" ? null : toBig(price, k("PGA_NATIVE_USD_MICROS"), { min: 1n, max: 10n ** 18n }),
        minNetProfitUsdMicros: env[k("PGA_MIN_NET_PROFIT_USD")] ? usdToMicros(env[k("PGA_MIN_NET_PROFIT_USD")], k("PGA_MIN_NET_PROFIT_USD")) : null,
      };
    });
    for (const c of chains) gweiToWei(c.maxGasGwei, `PGA_MAX_GAS_GWEI_${c.chainId}`);
    return Object.freeze({
      chains,
      percentiles,
      tiersUsdMicros: tiers,
      feeHistoryBlocks: envInt(env, "PGA_FEE_HISTORY_BLOCKS", 20, 2, 1024),
      maxAgeMs: envInt(env, "PGA_MAX_AGE_MS", 5_000, 1, 600_000),
      rpcTimeoutMs: envInt(env, "PGA_RPC_TIMEOUT_MS", 4_000, 100, 60_000),
      eventsMaxBytes: envInt(env, "PGA_EVENTS_MAX_BYTES", 1_048_576, 1_024, 1_073_741_824),
      eventsKeep: envInt(env, "PGA_EVENTS_KEEP", 3, 1, 20),
      haltFiles: env.PGA_HALT_FILES ? csv(env.PGA_HALT_FILES) : DEFAULT_HALT_FILES,
      stateDir: env.PGA_STATE_DIR || DEFAULT_STATE_DIR,
      outcomesFile: env.PGA_OUTCOMES_FILE || null,
      pollMs: envInt(env, "PGA_POLL_MS", 1_000, 250, 3_600_000),
      wsEnabled: env.PGA_WS_ENABLED !== "0",
    });
  } catch (err) {
    if (err instanceof ConfigError) throw err;
    throw new ConfigError(redactUrl(err && err.message).slice(0, 200));
  }
}

// --------------------------------------------------------------------------- canonical JSON, atomic write, rotated events

const sortKeys = (x) => (Array.isArray(x) ? x.map(sortKeys) : x && typeof x === "object" ? Object.fromEntries(Object.keys(x).sort().map((k) => [k, sortKeys(x[k])])) : x);
export const canonicalJson = (v) => JSON.stringify(sortKeys(toJsonSafe(v)));

export function sealAdvisory(body) {
  const sha256 = crypto.createHash("sha256").update(canonicalJson(body)).digest("hex");
  return { ...body, sha256 };
}

export function verifyAdvisory(adv) {
  if (!adv || typeof adv !== "object" || typeof adv.sha256 !== "string") return false;
  const { sha256, ...body } = adv;
  const want = crypto.createHash("sha256").update(canonicalJson(body)).digest();
  const got = Buffer.from(sha256, "hex");
  return got.length === want.length && crypto.timingSafeEqual(got, want);
}

const sleepSync = (ms) => Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, ms);

/** Same-directory temp file + fsync + rename; a failure leaves the previous file untouched and removes the temp file. */
export function writeAtomic(file, text, fsImpl = fs) {
  fsImpl.mkdirSync(path.dirname(file), { recursive: true });
  const tmp = `${file}.${process.pid}.${crypto.randomBytes(4).toString("hex")}.tmp`;
  try {
    const fd = fsImpl.openSync(tmp, "w");
    try {
      fsImpl.writeSync(fd, text);
      fsImpl.fsyncSync(fd);
    } finally {
      fsImpl.closeSync(fd);
    }
    for (let attempt = 0; ; attempt++) {
      try {
        fsImpl.renameSync(tmp, file);
        return;
      } catch (err) {
        if (attempt >= 5 || !err || !["EPERM", "EBUSY", "EACCES"].includes(err.code)) throw err;
        sleepSync(10 * (attempt + 1)); // Windows: a reader may briefly hold the target open
      }
    }
  } catch (err) {
    try {
      fsImpl.unlinkSync(tmp);
    } catch {
      /* temp file may not exist */
    }
    throw err;
  }
}

/** Append one JSON line, rotating events.jsonl -> .1 -> .2 ... (max `keep` rotated files, oldest dropped). */
export function appendEvent(file, obj, { maxBytes = 1_048_576, keep = 3, fsImpl = fs } = {}) {
  const line = `${redactUrl(canonicalJson(obj))}\n`;
  fsImpl.mkdirSync(path.dirname(file), { recursive: true });
  let size = 0;
  try {
    size = fsImpl.statSync(file).size;
  } catch (err) {
    if (!err || err.code !== "ENOENT") throw err;
  }
  if (size > 0 && size + Buffer.byteLength(line) > maxBytes) {
    try {
      fsImpl.unlinkSync(`${file}.${keep}`);
    } catch (err) {
      if (!err || err.code !== "ENOENT") throw err;
    }
    for (let i = keep - 1; i >= 1; i--) {
      try {
        fsImpl.renameSync(`${file}.${i}`, `${file}.${i + 1}`);
      } catch (err) {
        if (!err || err.code !== "ENOENT") throw err;
      }
    }
    fsImpl.renameSync(file, `${file}.1`);
  }
  fsImpl.appendFileSync(file, line);
}

// --------------------------------------------------------------------------- optional keeper feedback (revert outcomes)

/** state/.../outcomes.json written by keepers: {"chains":{"999":{"recentReverts":[false,true,...]}}}. Corrupt = fail closed. */
export function loadOutcomes(file, fsImpl = fs) {
  let text;
  try {
    text = fsImpl.readFileSync(file, "utf8");
  } catch (err) {
    if (err && err.code === "ENOENT") return { ok: true, chains: {} };
    return { ok: false, error: "OUTCOMES_UNREADABLE" };
  }
  try {
    const j = JSON.parse(text);
    if (!j || typeof j !== "object" || !j.chains || typeof j.chains !== "object") throw new Error("shape");
    for (const v of Object.values(j.chains)) {
      if (!v || !Array.isArray(v.recentReverts) || v.recentReverts.length > 4096 || v.recentReverts.some((x) => typeof x !== "boolean")) throw new Error("shape");
    }
    return { ok: true, chains: j.chains };
  } catch {
    return { ok: false, error: "OUTCOMES_CORRUPT" };
  }
}

// --------------------------------------------------------------------------- advisory assembly (pure)

const rankRow = (r) => ({
  rank: r.rank, id: r.id, redacted: r.redacted, healthy: r.healthy, ewmaRttUs: r.ewmaRttUs, lagBlocks: r.lagBlocks, staleCount: r.staleCount,
  headWinRateBps: r.headWinRateBps, contestedBlocks: r.contestedBlocks, consecutiveFailures: r.consecutiveFailures, lastBlock: r.lastBlock,
});

export function buildChainAdvisory({ chain, cfg, monitor, round, nowMs, observedMs, outcomes }) {
  const ranking = monitor.snapshot();
  const base = { chainId: chain.chainId, name: chain.name, observedMs, rpcRanking: ranking.map(rankRow) };
  const noAdvice = (error, extra = {}) => ({ ...base, status: "NO_ADVICE", error, ...extra });
  if (chain.nativePriceUsdMicros === null) return noAdvice("NATIVE_PRICE_MISSING");
  if (!outcomes.ok) return noAdvice(outcomes.error);
  const skipped = [];
  let pick = null;
  for (const row of ranking) {
    if (!row.healthy || row.ewmaRttUs === null) continue;
    const raw = round.feeHistories.get(row.id);
    const blk = round.blocks.get(row.id);
    if (raw === undefined || blk === undefined) {
      skipped.push({ id: row.id, reason: "NO_ANSWER_THIS_ROUND" });
      continue;
    }
    if (row.lagBlocks >= monitor.staleLagBlocks) {
      skipped.push({ id: row.id, reason: "LAGGING_HEAD" });
      continue;
    }
    try {
      pick = { row, blk, summary: summarizeFeeHistory(parseFeeHistory(raw, { percentiles: cfg.percentiles })) };
      break;
    } catch (err) {
      if (!(err instanceof PgaInputError)) throw err;
      skipped.push({ id: row.id, reason: "FEE_HISTORY_CORRUPT" });
    }
  }
  if (!pick) return noAdvice("NO_VALID_FEE_HISTORY", { skippedEndpoints: skipped });
  const recentReverts = (outcomes.chains[String(chain.chainId)] || {}).recentReverts ?? [];
  const decisionLatencyMs = Math.ceil(pick.row.ewmaRttUs / 1000);
  // Chain-indexed profit floor from the live base-fee gas cost (ceil to USD micros)
  const baseGasCostWei = chain.estGas * pick.summary.nextBaseFeeWei;
  const gasUsdMicros = -floorDiv(-(baseGasCostWei * chain.nativePriceUsdMicros), E18);
  const minNetProfitUsdMicros = chain.minNetProfitUsdMicros ?? chainMinNetProfitFloorUsdMicros(chain.chainId, gasUsdMicros);
  const tiers = [];
  try {
    for (const usdMicros of cfg.tiersUsdMicros) {
      const grossProfitWei = floorDiv(usdMicros * E18, chain.nativePriceUsdMicros);
      const r = calibrate({
        chainId: chain.chainId, grossProfitWei, estGas: chain.estGas, baseFeeWei: pick.summary.nextBaseFeeWei,
        feeHistory: round.feeHistories.get(pick.row.id), feeHistoryPercentiles: cfg.percentiles, competitorCount: chain.competitorCount,
        revertGasFractionBp: chain.revertGasFractionBp, nativePriceUsdMicros: chain.nativePriceUsdMicros, maxGasGwei: chain.maxGasGwei,
        maxBidShareBp: chain.maxBidShareBp, decisionLatencyMs, blockTimeMs: chain.blockTimeMs, observedMs, nowMs, maxAgeMs: cfg.maxAgeMs, recentReverts,
        minNetProfitUsdMicros,
      });
      tiers.push({
        grossProfitUsdMicros: usdMicros,
        grossProfitWei,
        decision: r.decision,
        reasons: r.reasons,
        maxPriorityFeePerGasWei: r.maxPriorityFeePerGasWei,
        maxFeePerGasWei: r.maxFeePerGasWei,
        pWinPpm: r.best ? r.best.pWinPpm : null,
        expectedValueUsdMicros: r.best ? r.best.expectedValueUsdMicros : null,
        tipCapWei: r.caps.tipCapWei,
        bindingCap: r.caps.bindingCap,
        gasWar: r.gasWar ? r.gasWar.detected : false,
      });
    }
  } catch (err) {
    if (!(err instanceof PgaInputError)) throw err;
    return noAdvice(`CALIBRATION_REJECTED_INPUT: ${redactUrl(err.message).slice(0, 120)}`, { skippedEndpoints: skipped });
  }
  return {
    ...base,
    status: "OK",
    skippedEndpoints: skipped,
    bestRpc: { id: pick.row.id, redacted: pick.row.redacted, ewmaRttUs: pick.row.ewmaRttUs, lagBlocks: pick.row.lagBlocks, headWinRateBps: pick.row.headWinRateBps },
    head: { blockNumber: pick.blk.number, timestampS: pick.blk.timestampS, nextBaseFeeWei: pick.summary.nextBaseFeeWei },
    market: {
      percentiles: [...pick.summary.percentiles], medianTipsWei: [...pick.summary.medianTipsWei], latestTipsWei: [...pick.summary.latestTipsWei],
      avgGasUsedBps: pick.summary.avgGasUsedBps, blocks: pick.summary.blockCount,
    },
    params: {
      estGas: chain.estGas, competitorCount: chain.competitorCount, revertGasFractionBp: chain.revertGasFractionBp, maxGasGwei: chain.maxGasGwei,
      maxBidShareBp: chain.maxBidShareBp, blockTimeMs: chain.blockTimeMs, decisionLatencyMs, nativePriceUsdMicros: chain.nativePriceUsdMicros,
      model: "conservative", recentRevertSamples: recentReverts.length,
      gasUsdMicros, minNetProfitUsdMicros,
    },
    gasWarAnyTier: tiers.some((t) => t.gasWar),
    tiers,
  };
}

/**
 * Wave 44-A: Runner-wired multi-chain next-gen gas calibrator extending Nash PGA with
 * Base `200 ms` Flashblocks sub-block priority fee bands AND Arbitrum Timeboost express-lane
 * auction bid EV curves (strictly refusing negative-EV bids and falling back cleanly to FCFS)
 * in exact `BigInt` wei (Pure Lane A, `PGA_LIVE_ARMED=0`).
 */
export function calibrateMultiChainNextgenGas(params = {}) {
  if (!FLASHBLOCKS_CALIBRATOR) {
    throw new ConfigError("flashblocks_timeboost_calibrator.mjs is not present alongside pga_runner.mjs");
  }
  const res = FLASHBLOCKS_CALIBRATOR.calibrateFlashblocksAndTimeboost(params);
  return {
    ...res,
    runnerWired: true,
    liveArmed: false,
    liveBroadcastCapable: PGA_LIVE_CAPABLE,
    broadcastsAttempted: 0,
  };
}

export function calibrateBaseFlashblocksPriorityBands(params = {}) {
  if (!FLASHBLOCKS_CALIBRATOR) {
    throw new ConfigError("flashblocks_timeboost_calibrator.mjs is not present alongside pga_runner.mjs");
  }
  return FLASHBLOCKS_CALIBRATOR.calibrateBaseFlashblocksPriorityBands(params);
}

export function evaluateArbitrumTimeboostEvCurve(params = {}) {
  if (!FLASHBLOCKS_CALIBRATOR) {
    throw new ConfigError("flashblocks_timeboost_calibrator.mjs is not present alongside pga_runner.mjs");
  }
  return FLASHBLOCKS_CALIBRATOR.evaluateArbitrumTimeboostEvCurve(params);
}

/**
 * Wave 49 S2-A: Runner-wired deterministic all-pay Tullock lottery Nash tip solver
 * (`mc_pga_nash_tip_wei`) via Release Rust N-API (`fleet_kernels/1`) with bit-exact JS twin fallback.
 */
export function solvePgaTullockNashTipWei(
  grossEvWei,
  baseGasCostWei,
  competitorCount,
  inclusionProbBps,
  maxTipShareBps,
  { env = process.env } = {},
) {
  assertDisarmed(env);
  if (!NATIVE_PGA_KERNEL) {
    throw new ConfigError("native_pga_kernel.mjs is not present alongside pga_runner.mjs");
  }
  const quote = NATIVE_PGA_KERNEL.solvePgaNashTipWei(
    grossEvWei,
    baseGasCostWei,
    competitorCount,
    inclusionProbBps,
    maxTipShareBps,
  );
  return {
    ...quote,
    runnerWired: true,
    liveArmed: false,
    liveBroadcastCapable: PGA_LIVE_CAPABLE,
    broadcastsAttempted: 0,
  };
}

export function loadNativePgaKernel(opts = {}) {
  if (!NATIVE_PGA_KERNEL) {
    throw new ConfigError("native_pga_kernel.mjs is not present alongside pga_runner.mjs");
  }
  return NATIVE_PGA_KERNEL.loadNativePgaKernel(opts);
}

export function nativePgaKernelStatus() {
  if (!NATIVE_PGA_KERNEL) return null;
  return NATIVE_PGA_KERNEL.nativePgaKernelStatus();
}

export function mcPgaNashTipWeiTwin(...args) {
  if (!NATIVE_PGA_KERNEL) {
    throw new ConfigError("native_pga_kernel.mjs is not present alongside pga_runner.mjs");
  }
  return NATIVE_PGA_KERNEL.mcPgaNashTipWeiTwin(...args);
}

export const FLEET_KERNELS_CONTRACT = NATIVE_PGA_KERNEL?.FLEET_KERNELS_CONTRACT ?? null;

/**
 * Builds the fast-readable, schema-stamped per-chain fee lookup table consumed by zero-collateral
 * fleet bots (`keepers_evm`, `hypercore_evm_arb`, `evm_hidden_edges_bot`, etc.) in O(1) without
 * re-scanning tiers or performing extra RPC calls.
 */
export function buildFleetFastRead({ chains = [], nextgenMultiChainGas = null, wsRaceByChain = null } = {}) {
  const fastChains = {};
  for (const c of chains) {
    const cid = String(c.chainId);
    const wsStats = wsRaceByChain && typeof wsRaceByChain === "object" ? wsRaceByChain[cid] ?? null : null;
    if (c.status !== "OK") {
      // Wave 58: an unconfigured chain is published as an explicit HOLD, never a fixture BID.
      const unconfigured = c.error === "NO_RPC_ENDPOINTS" || c.error === "NATIVE_PRICE_MISSING";
      fastChains[cid] = {
        chainId: c.chainId,
        status: c.error === "NO_RPC_ENDPOINTS" ? "NO_RPC_CONFIGURED" : c.error === "NATIVE_PRICE_MISSING" ? "NO_NATIVE_PRICE_CONFIGURED" : "NO_ADVICE",
        error: c.error ?? "NO_ADVICE",
        gasWar: false,
        decision: unconfigured ? "HOLD" : "NO_ADVICE",
        blockNumber: null,
        nextBaseFeeWei: null,
        recommendedPriorityFeeWei: null,
        recommendedMaxFeePerGasWei: null,
        wsRaceActive: Boolean(wsStats?.active),
      };
      continue;
    }
    const bidTiers = Array.isArray(c.tiers) ? c.tiers.filter((t) => t.decision === "BID") : [];
    const chosen = bidTiers.length > 0 ? bidTiers[Math.floor((bidTiers.length - 1) / 2)] : null;
    const gasWar = Boolean(c.gasWarAnyTier);
    fastChains[cid] = {
      chainId: c.chainId,
      status: "OK",
      decision: gasWar ? "BACKOFF_GAS_WAR" : chosen ? "BID" : "NO_BID_TIER",
      gasWar,
      blockNumber: c.head?.blockNumber ?? null,
      nextBaseFeeWei: c.head?.nextBaseFeeWei ?? null,
      recommendedPriorityFeeWei: !gasWar && chosen ? chosen.maxPriorityFeePerGasWei : null,
      recommendedMaxFeePerGasWei: !gasWar && chosen ? chosen.maxFeePerGasWei : null,
      bestBidTierUsdMicros: !gasWar && chosen ? chosen.grossProfitUsdMicros : null,
      bestRpcId: c.bestRpc?.id ?? null,
      wsRaceActive: Boolean(wsStats?.active),
      ...(wsStats ? { wsHighestBlock: wsStats.highestBlock ?? null, wsHeadWinsLeader: wsStats.wsRanking?.[0]?.id ?? null } : {}),
    };
  }
  if (
    nextgenMultiChainGas?.baseFlashblocks?.accepted === true &&
    typeof nextgenMultiChainGas.baseFlashblocks.blockNumber === "bigint" &&
    !Object.prototype.hasOwnProperty.call(fastChains, String(nextgenMultiChainGas.baseChainId ?? 8453))
  ) {
    const baseId = Number(nextgenMultiChainGas.baseChainId ?? 8453);
    fastChains[String(baseId)] = {
      chainId: baseId,
      status: "OK",
      decision: "BID",
      gasWar: false,
      source: "nextgen_base_flashblocks",
      inclusionPath: nextgenMultiChainGas.baseFlashblocks.inclusionPath,
      subBlockIntervalMs: nextgenMultiChainGas.baseFlashblocks.subBlockIntervalMs,
      blockNumber: nextgenMultiChainGas.baseFlashblocks.blockNumber,
      nextBaseFeeWei: nextgenMultiChainGas.baseFlashblocks.nextBaseFeeWei ?? null,
      recommendedPriorityFeeWei: nextgenMultiChainGas.baseFlashblocks.recommendedPriorityFeeWei,
      recommendedMaxFeePerGasWei: nextgenMultiChainGas.baseFlashblocks.maxFeePerGasWei,
      wsRaceActive: false,
    };
  }
  return {
    contractVersion: FLEET_ADVISORY_CONTRACT_VERSION,
    schema: ADVISORY_SCHEMA,
    chains: fastChains,
  };
}

export function buildAdvisory({ mode, nowMs, ttlMs, chains, halted = false, haltFile = null, nextgenMultiChainGas = null, wsRaceByChain = null }) {
  const fleetFastRead = buildFleetFastRead({ chains, nextgenMultiChainGas, wsRaceByChain });
  const ks = nativePgaKernelStatus();
  const nativePgaKernel = ks
    ? {
        schema: ks.schema,
        kernel: ks.kernel,
        activeEngine: ks.activeEngine,
        engine: ks.engine,
        nativeLoaded: ks.nativeLoaded,
        loadReason: ks.loadReason,
        contractMatched: ks.contractMatched,
        startupParityVerified: ks.startupParityVerified,
      }
    : null;
  return sealAdvisory({
    schema: ADVISORY_SCHEMA,
    mode,
    armed: false,
    liveOrderCapable: false,
    halted,
    haltFile: haltFile ? path.basename(haltFile) : null,
    generatedAtMs: nowMs,
    validUntilMs: nowMs + ttlMs,
    ttlMs,
    readOnlyMethods: [...READ_ONLY_METHODS],
    notice: "Advisory only: act on a tier only when decision is exactly BID, mode is live, halted is false and now <= validUntilMs.",
    chains: Object.fromEntries(chains.map((c) => [String(c.chainId), c])),
    fleetFastRead,
    ...(nativePgaKernel ? { nativePgaKernel } : {}),
    ...(nextgenMultiChainGas ? { nextgenMultiChainGas } : {}),
    ...(wsRaceByChain && Object.keys(wsRaceByChain).length > 0 ? { wsRace: wsRaceByChain } : {}),
  });
}

function parseAdvisoryBigInt(val) {
  if (typeof val === "bigint" && val >= 0n) return val;
  if (typeof val === "string" && /^(0|[1-9][0-9]{0,77})$/.test(val)) return BigInt(val);
  if (typeof val === "number" && Number.isSafeInteger(val) && val >= 0) return BigInt(val);
  return null;
}

/**
 * Fast, schema-verified, fail-closed reader for `state/paper/pga_gas_optimizer/fee_advisory.json`.
 * Never throws on missing/stale/corrupt/halted files; returns `{ ok: false, reason }` fail-closed.
 */
export function readFeeAdvisory({
  filePath = path.join(DEFAULT_STATE_DIR, "fee_advisory.json"),
  chainId,
  nowMs = Date.now(),
  requireLive = true,
  verifySeal = true,
  fsImpl = fs,
} = {}) {
  const fail = (reason, extra = {}) => ({ ok: false, reason, chainId: chainId ?? null, ...extra });
  if (!filePath || typeof filePath !== "string") return fail("ADVISORY_PATH_MISSING");
  let raw;
  try {
    raw = fsImpl.readFileSync(filePath, "utf8");
  } catch (err) {
    return fail(err && err.code === "ENOENT" ? "ADVISORY_NOT_FOUND" : "ADVISORY_UNREADABLE");
  }
  let adv;
  try {
    adv = JSON.parse(raw);
  } catch {
    return fail("ADVISORY_INVALID_JSON");
  }
  if (!adv || typeof adv !== "object" || Array.isArray(adv)) return fail("ADVISORY_MALFORMED");
  if (adv.schema !== ADVISORY_SCHEMA) return fail("ADVISORY_SCHEMA_MISMATCH");
  if (adv.armed !== false || adv.liveOrderCapable !== false) return fail("ADVISORY_DISARMED_INVARIANT_VIOLATED");
  if (verifySeal && !verifyAdvisory(adv)) return fail("ADVISORY_SHA256_MISMATCH");
  if (adv.halted === true) return fail("ADVISORY_HALTED", { haltFile: adv.haltFile ?? null });
  if (requireLive && adv.mode !== "live") return fail("ADVISORY_NOT_LIVE", { mode: adv.mode ?? null });
  if (typeof adv.validUntilMs !== "number" || !Number.isFinite(adv.validUntilMs) || nowMs > adv.validUntilMs) {
    return fail("ADVISORY_EXPIRED", { validUntilMs: adv.validUntilMs ?? null, nowMs });
  }
  const key = String(chainId);
  const fast = adv.fleetFastRead?.chains?.[key] ?? null;
  const full = adv.chains?.[key] ?? null;
  if (!fast && !full) return fail("ADVISORY_CHAIN_MISSING");
  const status = fast?.status ?? full?.status ?? "NO_ADVICE";
  if (status !== "OK") return fail("ADVISORY_CHAIN_NO_ADVICE", { error: fast?.error ?? full?.error ?? null });
  const gasWar = Boolean(fast?.gasWar ?? full?.gasWarAnyTier);
  const bidTier = !fast && Array.isArray(full?.tiers) ? full.tiers.find((t) => t.decision === "BID") ?? null : null;
  const maxPriorityFeePerGasWei = parseAdvisoryBigInt(fast?.recommendedPriorityFeeWei ?? bidTier?.maxPriorityFeePerGasWei);
  const maxFeePerGasWei = parseAdvisoryBigInt(fast?.recommendedMaxFeePerGasWei ?? bidTier?.maxFeePerGasWei);
  const nextBaseFeeWei = parseAdvisoryBigInt(fast?.nextBaseFeeWei ?? full?.head?.nextBaseFeeWei);
  const blockNumber = parseAdvisoryBigInt(fast?.blockNumber ?? full?.head?.blockNumber);
  const decision = fast?.decision ?? (gasWar ? "BACKOFF_GAS_WAR" : bidTier ? "BID" : "NO_BID_TIER");
  return {
    ok: true,
    reason: null,
    schema: adv.schema,
    mode: adv.mode,
    chainId: Number(chainId),
    decision,
    gasWar,
    blockNumber,
    nextBaseFeeWei,
    maxPriorityFeePerGasWei,
    maxFeePerGasWei,
    validUntilMs: adv.validUntilMs,
    generatedAtMs: adv.generatedAtMs,
    wsRaceActive: Boolean(fast?.wsRaceActive),
    sha256: adv.sha256,
  };
}

// --------------------------------------------------------------------------- next-gen Base / Arbitrum inputs

/** Deterministic `--sample` inputs for the Base Flashblocks / Arbitrum Timeboost bands (never used in live mode). */
const SAMPLE_NEXTGEN_INPUTS = Object.freeze({
  base: {
    baseFeeWei: 20_000_000n,
    observedPriorityTipsWei: [2_000_000n, 5_000_000n, 15_000_000n, 35_000_000n],
    estGas: 300_000n,
    grossProfitWei: 10_000_000_000_000_000n,
    minNetProfitWei: 1_000_000_000_000_000n,
    maxBidShareBp: 3_500n,
    subBlockIndex: 0,
    flashblocksElapsedMs: 45,
    rpcRttMs: 18,
  },
  arbitrum: {
    expectedNetProfitWei: 12_000_000_000_000_000n,
    expressLaneBidWei: 3_000_000_000_000_000n,
    minAuctionBidWei: 1n,
    minNetProfitWei: 1_000_000_000_000_000n,
    maxBidShareBp: 3_500n,
  },
  baseBlockNumber: null,
});

/**
 * Live next-gen inputs from this cycle's Base (8453) and Arbitrum (42161) chain advisories. Returns `base` /
 * `arbitrum` as `null` (with a reason) when that chain has no live advisory; the Arbitrum express-lane reserve
 * price is never invented (it must come from `PGA_ARB_EXPRESS_LANE_RESERVE_WEI`).
 */
export function liveNextgenInputs(chainAdvs, cfg, env = process.env) {
  const byId = new Map((chainAdvs || []).map((c) => [Number(c.chainId), c]));
  const pickTier = (adv) => {
    const tiers = Array.isArray(adv?.tiers) ? adv.tiers : [];
    return tiers.length ? tiers[Math.floor((tiers.length - 1) / 2)] : null;
  };
  const toWei = (usdMicros, adv) => floorDiv(usdMicros * E18, adv.params.nativePriceUsdMicros);
  const out = { base: null, arbitrum: null, baseBlockNumber: null, baseReason: null, arbitrumReason: null };
  const b = byId.get(8453);
  if (!b) out.baseReason = "CHAIN_NOT_CONFIGURED";
  else if (b.status !== "OK") out.baseReason = b.error === "NO_RPC_ENDPOINTS" ? "NO_RPC_CONFIGURED" : b.error ?? "NO_ADVICE";
  else {
    const tier = pickTier(b);
    out.base = {
      baseFeeWei: b.head.nextBaseFeeWei,
      observedPriorityTipsWei: [...(b.market?.latestTipsWei ?? [])].filter((t) => typeof t === "bigint"),
      estGas: b.params.estGas,
      grossProfitWei: tier ? tier.grossProfitWei : 0n,
      minNetProfitWei: toWei(b.params.minNetProfitUsdMicros, b),
      maxBidShareBp: b.params.maxBidShareBp,
      subBlockIndex: 0,
      flashblocksElapsedMs: Math.min(199, Math.max(0, Number(b.params.decisionLatencyMs ?? 0))),
      rpcRttMs: Math.ceil(Number(b.bestRpc?.ewmaRttUs ?? 0) / 1000),
    };
    out.baseBlockNumber = typeof b.head.blockNumber === "bigint" ? b.head.blockNumber : BigInt(b.head.blockNumber);
    if (out.base.observedPriorityTipsWei.length === 0) {
      out.base = null;
      out.baseReason = "NO_LIVE_PRIORITY_TIPS";
    }
  }
  const a = byId.get(42161);
  const reserveRaw = env.PGA_ARB_EXPRESS_LANE_RESERVE_WEI;
  if (!a) out.arbitrumReason = "CHAIN_NOT_CONFIGURED";
  else if (a.status !== "OK") out.arbitrumReason = a.error === "NO_RPC_ENDPOINTS" ? "NO_RPC_CONFIGURED" : a.error ?? "NO_ADVICE";
  else if (!reserveRaw || !/^[0-9]{1,30}$/.test(String(reserveRaw))) out.arbitrumReason = "EXPRESS_LANE_RESERVE_UNVERIFIED";
  else {
    const tier = pickTier(a);
    out.arbitrum = {
      expectedNetProfitWei: tier ? tier.grossProfitWei : 0n,
      expressLaneBidWei: BigInt(reserveRaw),
      minAuctionBidWei: BigInt(reserveRaw) > 0n ? BigInt(reserveRaw) : 1n,
      minNetProfitWei: toWei(a.params.minNetProfitUsdMicros, a),
      maxBidShareBp: a.params.maxBidShareBp,
    };
  }
  if (!out.base || !out.arbitrum) {
    // Calibrate only when both live legs exist; otherwise publish explicit HOLD bands.
    return { ...out, base: out.base && out.arbitrum ? out.base : null, arbitrum: out.base && out.arbitrum ? out.arbitrum : null };
  }
  return out;
}

// --------------------------------------------------------------------------- offline fixtures (--sample): deterministic, no network

const hx = (n) => `0x${BigInt(n).toString(16)}`;
const GW = 1_000_000_000n;
const SAMPLE_CHAINS = {
  999: { head: 18_000_000n, base: GW / 10n, ratio: 0.42, price: 25_000_000n, over: { competitorCount: 2, revertGasFractionBp: 1_000n }, tips: () => [10_000_000n, 20_000_000n, 50_000_000n, 100_000_000n, 200_000_000n], eps: [{ lat: 12_000, lag: 0 }, { lat: 45_000, lag: 0 }, { lat: 30_000, lag: 2 }] },
  43114: { head: 61_000_000n, base: 25n * GW, ratio: 0.55, price: 30_000_000n, over: { competitorCount: 3, revertGasFractionBp: 1_500n }, tips: (i, n) => (i < n - 2 ? [GW / 2n, GW, 2n * GW, 4n * GW, 8n * GW] : [GW, 4n * GW, 12n * GW, 30n * GW, BigInt(i + 1) * 20n * GW]), eps: [{ lat: 60_000, lag: 0 }, { lat: 35_000, lag: 0 }, { lat: 90_000, lag: 1 }] },
  196: { head: 9_000_000n, base: GW / 100n, ratio: 0.2, price: 50_000_000n, over: { competitorCount: 1 }, tips: () => [1_000_000n, 2_000_000n, 5_000_000n, 10_000_000n, 20_000_000n], eps: [{ lat: 25_000, lag: 0 }, { lat: 18_000, lag: 0 }] },
  14: { head: 40_000_000n, base: 25n * GW, ratio: 0.3, price: 10_000n, over: { competitorCount: 3, maxGasGwei: "20" }, tips: () => [GW, 2n * GW, 4n * GW, 8n * GW, 16n * GW], eps: [{ lat: 70_000, lag: 0 }, { lat: 55_000, lag: 0 }] },
  9745: { head: 3_000_000n, base: GW / 20n, ratio: 0.1, price: 300_000n, over: { competitorCount: 5, revertGasFractionBp: 1_000n }, tips: () => [500_000n, 1_000_000n, 3_000_000n, 6_000_000n, 12_000_000n], eps: [{ lat: 20_000, lag: 0 }] },
  1: { head: 22_000_000n, base: 8n * GW, ratio: 0.5, price: 3_000_000_000n, over: { competitorCount: 4 }, tips: () => [GW / 10n, GW / 2n, GW, 2n * GW, 4n * GW], eps: [{ lat: 40_000, lag: 0 }, { lat: 55_000, lag: 0 }] },
  8453: { head: 30_000_000n, base: GW / 100n, ratio: 0.45, price: 3_000_000_000n, over: { competitorCount: 3 }, tips: () => [1_000_000n, 2_000_000n, 5_000_000n, 15_000_000n, 35_000_000n], eps: [{ lat: 15_000, lag: 0 }, { lat: 22_000, lag: 0 }] },
  42161: { head: 400_000_000n, base: GW / 100n, ratio: 0.3, price: 3_000_000_000n, over: { competitorCount: 3 }, tips: () => [0n, 0n, 1_000_000n, 2_000_000n, 5_000_000n], eps: [{ lat: 18_000, lag: 0 }] },
};

function sampleFeeHistory(spec, head, blocks) {
  return {
    oldestBlock: hx(head - BigInt(blocks) + 1n),
    baseFeePerGas: Array.from({ length: blocks + 1 }, () => hx(spec.base)),
    gasUsedRatio: Array.from({ length: blocks }, () => spec.ratio),
    reward: Array.from({ length: blocks }, (_, i) => spec.tips(i, blocks).map(hx)),
  };
}

function sampleFetch(chainId, spec, ep, state) {
  return async (_url, init) => {
    const req = JSON.parse(init.body);
    const head = spec.head + BigInt(state.round) - BigInt(ep.lag);
    let result;
    if (req.method === "eth_chainId") result = hx(chainId);
    else if (req.method === "eth_getBlockByNumber") result = { number: hx(head), timestamp: hx(1_795_737_600n + BigInt(state.round)), baseFeePerGas: hx(spec.base) };
    else if (req.method === "eth_feeHistory") result = sampleFeeHistory(spec, head, Number(BigInt(req.params[0])));
    else return { ok: true, status: 200, text: async () => JSON.stringify({ jsonrpc: "2.0", id: req.id, error: { code: -32601, message: "method not found" } }) };
    return { ok: true, status: 200, text: async () => JSON.stringify({ jsonrpc: "2.0", id: req.id, result }) };
  };
}

const sampleClock = (ep) => ({ nowUs: () => 1_000_000, startTimer: (m) => m, elapsedUs: (m) => ep.lat + (m === "eth_feeHistory" ? 3_000 : 0) });

// --------------------------------------------------------------------------- orchestration

async function buildContext({ cfg, env, mode, fetchImpl, clockFor }) {
  const state = { round: 0 };
  const ctx = { state, chains: [] };
  for (const chain of cfg.chains) {
    let clients;
    let spec = null;
    let c = chain;
    if (mode === "sample") {
      spec = SAMPLE_CHAINS[chain.chainId];
      c = { ...chain, ...spec.over, nativePriceUsdMicros: spec.price };
      clients = spec.eps.map((ep, i) => createRpcClient({ url: `https://sample-${chain.chainId}-${i}.invalid/key-${i}-redact-me`, id: `${chain.chainId}-${i}`, fetchImpl: sampleFetch(chain.chainId, spec, ep, state), clock: sampleClock(ep), env }));
    } else {
      clients = chain.rpcUrls.map((url, i) => createRpcClient({ url, id: `${chain.chainId}-${i}`, fetchImpl, timeoutMs: cfg.rpcTimeoutMs, clock: clockFor ? clockFor(url, i) : systemClock, env }));
    }
    const { good, rejected } = clients.length ? await verifyChainIds(clients, chain.chainId) : { good: [], rejected: [] };
    ctx.chains.push({
      chain: c, clients: good, rejected,
      monitor: good.length ? new RaceMonitor({ endpoints: good.map((cl) => ({ id: cl.id, redacted: cl.redacted })) }) : null,
      clock: mode === "sample" ? { nowUs: () => 1_000_000 } : systemClock,
    });
  }
  return ctx;
}

export function haltedResult({ mode, nowMs, ttlMs, haltFile }) {
  return {
    advisory: buildAdvisory({ mode, nowMs, ttlMs, chains: [], halted: true, haltFile }),
    events: [{ type: "HALT", tsMs: nowMs, haltFile: path.basename(haltFile) }],
    exitCode: 3,
    anyAdvice: false,
  };
}

/** One full cycle for every chain. Returns { advisory, events, exitCode, anyAdvice }. */
export async function runCycle({ ctx, cfg, mode, nowMsFn, ttlMs, outcomesFile, fsImpl = fs, rounds = 1, telemetryGuard = null, wsRaceByChain = null }) {
  const halt = haltFilePresent(cfg.haltFiles, fsImpl);
  if (halt !== null) return haltedResult({ mode, nowMs: nowMsFn(), ttlMs, haltFile: halt });
  const outcomes = outcomesFile ? loadOutcomes(outcomesFile, fsImpl) : { ok: true, chains: {} };
  const events = [];
  const chainAdvs = await Promise.all(
    ctx.chains.map(async (cc) => {
      const { chain, monitor, clients } = cc;
      if (!monitor) return { chainId: chain.chainId, name: chain.name, status: "NO_ADVICE", error: "NO_RPC_ENDPOINTS", rpcRanking: [], rejectedEndpoints: cc.rejected.map((r) => ({ ...r })) };
      let round;
      const roundStartNs = telemetryGuard ? process.hrtime.bigint() : null;
      try {
        for (let r = 0; r < rounds; r++) {
          if (mode === "sample") ctx.state.round = r;
          round = await pollRound({ clients, monitor, percentiles: cfg.percentiles, feeHistoryBlocks: cfg.feeHistoryBlocks, haltFiles: cfg.haltFiles, clock: cc.clock, fsImpl });
        }
      } catch (err) {
        if (err instanceof HaltError) throw err;
        return { chainId: chain.chainId, name: chain.name, status: "NO_ADVICE", error: `POLL_FAILED: ${redactUrl(err && err.message).slice(0, 120)}`, rpcRanking: [] };
      }
      const roundEndNs = telemetryGuard ? process.hrtime.bigint() : null;
      const nowMs = nowMsFn();
      const observedMs = mode === "sample" ? nowMs - 120 : nowMs;
      const adv = buildChainAdvisory({ chain, cfg, monitor, round, nowMs, observedMs, outcomes });
      if (telemetryGuard && typeof telemetryGuard.recordRaceRound === "function" && roundStartNs !== null) {
        const snap = monitor.snapshot();
        const bestId = adv.bestRpc?.id ?? null;
        telemetryGuard.recordRaceRound({
          chainId: chain.chainId,
          roundStartNs,
          roundEndNs,
          results: snap.map((row) => ({
            endpointId: row.id,
            ok: row.healthy && round.blocks.has(row.id),
            rttUs: row.ewmaRttUs ?? 0,
            blockNumber: round.blocks.get(row.id)?.number ?? null,
            lagBlocks: row.lagBlocks,
            headWin: bestId !== null && row.id === bestId,
          })),
        });
      }
      if (cc.rejected.length) adv.rejectedEndpoints = cc.rejected.map((r) => ({ ...r }));
      for (const [id, msg] of round.errors) events.push({ type: "RPC_ERROR", chainId: chain.chainId, endpoint: id, error: msg });
      return adv;
    }),
  ).catch((err) => {
    if (err instanceof HaltError) return err;
    throw err;
  });
  if (chainAdvs instanceof HaltError) return haltedResult({ mode, nowMs: nowMsFn(), ttlMs, haltFile: chainAdvs.file });
  const nowMs = nowMsFn();
  let nextgenMultiChainGas = null;
  // Wave 58: in live mode the Base Flashblocks / Arbitrum Timeboost bands are derived ONLY from the live Base /
  // Arbitrum chain advisories of this cycle (head, base fee, observed tips, native price). With no live data the
  // band is an explicit HOLD; the deterministic fixture inputs are used solely in `--sample` mode.
  const nextgenInputs = mode === "sample" ? SAMPLE_NEXTGEN_INPUTS : liveNextgenInputs(chainAdvs, cfg);
  if (FLASHBLOCKS_CALIBRATOR && nextgenInputs.base && nextgenInputs.arbitrum) {
    const nextgenCal = calibrateMultiChainNextgenGas({
      base: nextgenInputs.base,
      arbitrum: nextgenInputs.arbitrum,
      env: { PGA_LIVE_ARMED: "0" },
    });
    nextgenMultiChainGas = {
      schema: FLASHBLOCKS_CALIBRATOR.SCHEMA,
      runnerWired: true,
      ok: nextgenCal.ok,
      liveArmed: false,
      liveBroadcastCapable: PGA_LIVE_CAPABLE,
      broadcastsAttempted: 0,
      baseChainId: FLASHBLOCKS_CALIBRATOR.BASE_CHAIN_ID,
      arbitrumChainId: FLASHBLOCKS_CALIBRATOR.ARBITRUM_CHAIN_ID,
      baseFlashblocks: {
        accepted: nextgenCal.baseFlashblocks.accepted,
        inclusionPath: nextgenCal.baseFlashblocks.inclusionPath,
        subBlockIntervalMs: nextgenCal.baseFlashblocks.subBlockIntervalMs,
        latencyReductionMs: nextgenCal.baseFlashblocks.latencyReductionMs,
        recommendedPriorityFeeWei: nextgenCal.baseFlashblocks.bandsWei.recommendedPriorityFeeWei,
        maxFeePerGasWei: nextgenCal.baseFlashblocks.bandsWei.maxFeePerGasWei,
        blockNumber: nextgenInputs.baseBlockNumber ?? null,
        nextBaseFeeWei: nextgenInputs.base.baseFeeWei,
        source: mode === "sample" ? "SAMPLE_FIXTURE" : "LIVE_CHAIN_ADVISORY",
      },
      arbitrumTimeboost: {
        accepted: nextgenCal.arbitrumTimeboost.accepted,
        decision: nextgenCal.arbitrumTimeboost.decision,
        inclusionPath: nextgenCal.arbitrumTimeboost.inclusionPath,
        negativeEvRefused: nextgenCal.arbitrumTimeboost.negativeEvRefused,
        plannedBidWei: nextgenCal.arbitrumTimeboost.plannedBidWei,
        expressLaneEvWei: nextgenCal.arbitrumTimeboost.expressLaneEvWei,
        optimalExpressBidWei: nextgenCal.arbitrumTimeboost.optimalExpressBidWei,
      },
    };
  }
  else if (FLASHBLOCKS_CALIBRATOR) {
    nextgenMultiChainGas = {
      schema: FLASHBLOCKS_CALIBRATOR.SCHEMA,
      runnerWired: true,
      ok: false,
      liveArmed: false,
      liveBroadcastCapable: PGA_LIVE_CAPABLE,
      broadcastsAttempted: 0,
      baseChainId: FLASHBLOCKS_CALIBRATOR.BASE_CHAIN_ID,
      arbitrumChainId: FLASHBLOCKS_CALIBRATOR.ARBITRUM_CHAIN_ID,
      baseFlashblocks: { accepted: false, decision: "HOLD", reason: nextgenInputs.baseReason ?? "NO_RPC_CONFIGURED" },
      arbitrumTimeboost: { accepted: false, decision: "HOLD", reason: nextgenInputs.arbitrumReason ?? "NO_RPC_CONFIGURED" },
    };
  }
  const advisory = buildAdvisory({ mode, nowMs, ttlMs, chains: chainAdvs, nextgenMultiChainGas, wsRaceByChain });
  const anyAdvice = chainAdvs.some((c) => c.status === "OK");
  events.push({
    type: "TICK", tsMs: nowMs, mode, sha256: advisory.sha256,
    chains: Object.fromEntries(chainAdvs.map((c) => [String(c.chainId), c.status === "OK"
      ? { status: "OK", bestRpc: c.bestRpc.redacted, decisions: c.tiers.map((t) => t.decision) }
      : { status: "NO_ADVICE", error: c.error }])),
  });
  return { advisory, events, exitCode: anyAdvice ? 0 : 1, anyAdvice };
}

// --------------------------------------------------------------------------- Wave 27 PR 12: PGA Race Telemetry Guard
//
// Wires `stripSensitiveWorkerEnv`, monotonic `process.hrtime.bigint()` multi-RPC head-race latency breakdown
// (p50/p95/p99), and a deterministic SHA-256 sealed shadow readiness summary (zero RPC URLs/keys leaked).
// Accepts optional `engine` (from `deploy/multichain_route_cache_engine.mjs`) or runs 100% standalone with
// exact-parity built-ins so pga_gas_optimizer preserves hermetic package isolation.

const PGA_SENSITIVE_ENV_RE = /(PRIVATE|SECRET|AUTH|API_KEY|RPC_URL|WALLET|JITO_AUTH|NODE_OPTIONS)/i;
const PGA_EXTRA_SENSITIVE_ENV_RE = /(TOKEN|PASSWORD|PASSPHRASE|MNEMONIC|SEED_PHRASE|KEYPAIR|CREDENTIAL)/i;
const PGA_SAFE_ENDPOINT_ID_RE = /^[A-Za-z0-9_.:-]{1,64}$/;
const PGA_LEAK_AUDIT_RULES = Object.freeze([
  ["RAW_URL", /\b(?:https?|wss?|grpcs?|postgres(?:ql)?|redis|mongodb|ftp|socks5?):\/\//i],
  ["PEM_KEY", /-----BEGIN [A-Z0-9 ]*KEY-----/i],
  ["HEX64_SECRET", /\b0x[0-9a-fA-F]{64}\b/],
  ["SK_TOKEN", /\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}\b/],
  ["GITHUB_TOKEN", /\bgh[pousr]_[A-Za-z0-9]{20,}\b/],
  ["AWS_KEY", /\bAKIA[0-9A-Z]{16}\b/],
  ["BEARER_OR_BASIC", /\b(?:Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{6,}/i],
  ["RAW_HOST_PATH", /(?:[A-Za-z]:\\{1,2}Users\\{1,2}|[A-Za-z]:\/Users\/|\/Users\/[^/\s]+\/|\/home\/[^/\s]+\/)/],
]);

function pgaStripSensitiveWorkerEnv(env = process.env, { extraPatterns = [] } = {}) {
  if (env == null || typeof env !== "object") throw new TypeError("env must be an object");
  const safeExtras = (Array.isArray(extraPatterns) ? extraPatterns : []).map((p) => {
    if (!(p instanceof RegExp)) throw new TypeError("extraPatterns must contain RegExp instances");
    return new RegExp(p.source, p.flags.replace(/[gy]/g, ""));
  });
  const out = {};
  for (const [key, value] of Object.entries(env)) {
    if (typeof value !== "string") continue;
    if (PGA_SENSITIVE_ENV_RE.test(key) || PGA_EXTRA_SENSITIVE_ENV_RE.test(key)) continue;
    if (safeExtras.some((re) => re.test(key))) continue;
    out[key] = value;
  }
  return out;
}

function pgaComputeMonotonicLatencyBreakdown(obs) {
  if (!obs || typeof obs !== "object") return { ok: false, reason: "OBSERVATION_MISSING" };
  const fields = ["latestLocalEventNs", "calcStartNs", "calcEndNs", "decisionNs", "snapshotInsertedNs"];
  for (const f of fields) {
    if (typeof obs[f] !== "bigint" || obs[f] < 0n) return { ok: false, reason: `INVALID_${f}` };
  }
  if (
    obs.latestLocalEventNs > obs.calcStartNs ||
    obs.calcStartNs > obs.calcEndNs ||
    obs.calcEndNs > obs.decisionNs ||
    obs.snapshotInsertedNs > obs.decisionNs
  ) {
    return { ok: false, reason: "NON_MONOTONIC_ORDER" };
  }
  const queueWaitNs = obs.calcStartNs - obs.latestLocalEventNs;
  const calcNs = obs.calcEndNs - obs.calcStartNs;
  const decisionLatencyNs = obs.decisionNs - obs.latestLocalEventNs;
  const latestSnapshotAgeNs = obs.decisionNs - obs.snapshotInsertedNs;
  const hasWall =
    typeof obs.providerCreatedAtWallMs === "number" &&
    Number.isFinite(obs.providerCreatedAtWallMs) &&
    typeof obs.localReceiptWallMs === "number" &&
    Number.isFinite(obs.localReceiptWallMs);
  return {
    ok: true,
    clock: "MONOTONIC_HRTIME_BIGINT",
    queueWaitNs,
    calcNs,
    decisionLatencyNs,
    latestSnapshotAgeNs,
    queueWaitUs: queueWaitNs / 1_000n,
    calcUs: calcNs / 1_000n,
    decisionLatencyUs: decisionLatencyNs / 1_000n,
    latestSnapshotAgeUs: latestSnapshotAgeNs / 1_000n,
    uncalibratedProviderDelivery: hasWall
      ? { calibrated: false, usedForGate: false, providerDeliveryEstimateMs: obs.localReceiptWallMs - obs.providerCreatedAtWallMs }
      : null,
  };
}

function sanitizeOpaqueEndpointId(rawId) {
  const s = String(rawId ?? "").trim();
  const hasSecretOrUrl = PGA_LEAK_AUDIT_RULES.some(([, re]) => re.test(s));
  if (s && PGA_SAFE_ENDPOINT_ID_RE.test(s) && !hasSecretOrUrl && !s.includes("://")) {
    return s;
  }
  const digest = crypto.createHash("sha256").update(s || "unknown-endpoint").digest("hex").slice(0, 10);
  return `ep_${digest}`;
}

function summarizeNsPercentiles(valuesNs) {
  const count = valuesNs.length;
  if (count === 0) {
    return { count: 0, minUs: null, p50Us: null, p95Us: null, p99Us: null, maxUs: null, p50Ms: null, p95Ms: null, p99Ms: null };
  }
  const sorted = [...valuesNs].sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));
  const atPct = (p) => {
    const idx = Math.min(count - 1, Math.max(0, Math.ceil((p / 100) * count) - 1));
    return sorted[idx];
  };
  const toUs = (ns) => Number(ns / 1_000n);
  const toMs = (ns) => Number(ns / 1_000n) / 1_000;
  const p50 = atPct(50);
  const p95 = atPct(95);
  const p99 = atPct(99);
  return {
    count,
    minUs: toUs(sorted[0]),
    p50Us: toUs(p50),
    p95Us: toUs(p95),
    p99Us: toUs(p99),
    maxUs: toUs(sorted[count - 1]),
    p50Ms: toMs(p50),
    p95Ms: toMs(p95),
    p99Ms: toMs(p99),
  };
}

function assertZeroLeakPayload(serialized) {
  for (const [rule, re] of PGA_LEAK_AUDIT_RULES) {
    if (re.test(serialized)) {
      throw new ConfigError(`SHADOW_SUMMARY_LEAK_BLOCKED: ${rule}`);
    }
  }
}

export function verifyShadowReadinessSummary(summary) {
  return verifyAdvisory(summary);
}

/**
 * Creates a strictly disarmed (`PGA_LIVE_ARMED=0`) multi-RPC head-race telemetry guard wiring:
 *   - `stripSensitiveWorkerEnv` (strips all RPC URLs, API keys, secrets, and `NODE_OPTIONS`),
 *   - monotonic `process.hrtime.bigint()` multi-RPC head-race latency breakdown (`p50`/`p95`/`p99`)
 *     with strict quarantine of uncalibrated wall-clock provider timestamps, and
 *   - a deterministic, SHA-256 sealed shadow readiness summary audited fail-closed for zero URL/key leaks.
 */
export function createPgaRaceTelemetryGuard({
  env = process.env,
  engine = null,
  stripEnv = null,
  computeLatency = null,
  clockNs = null,
  maxSamples = 4_096,
  slaP95Ms = 250,
  minRaceSamples = 1,
  maxErrorRateBps = 2_000,
  maxStaleLagBlocks = 2,
} = {}) {
  assertDisarmed(env);
  if (!Number.isSafeInteger(maxSamples) || maxSamples < 1) throw new ConfigError("maxSamples must be a positive safe integer");
  if (typeof slaP95Ms !== "number" || !Number.isFinite(slaP95Ms) || slaP95Ms <= 0) throw new ConfigError("slaP95Ms must be positive");
  if (!Number.isSafeInteger(minRaceSamples) || minRaceSamples < 1) throw new ConfigError("minRaceSamples must be >= 1");
  if (!Number.isSafeInteger(maxErrorRateBps) || maxErrorRateBps < 0 || maxErrorRateBps > 10_000) throw new ConfigError("maxErrorRateBps must be in 0..10000");
  if (!Number.isSafeInteger(maxStaleLagBlocks) || maxStaleLagBlocks < 1) throw new ConfigError("maxStaleLagBlocks must be >= 1");

  const activeStripEnv = stripEnv ?? engine?.stripSensitiveWorkerEnv ?? pgaStripSensitiveWorkerEnv;
  const activeComputeLatency = computeLatency ?? engine?.computeMonotonicLatencyBreakdown ?? pgaComputeMonotonicLatencyBreakdown;
  const activeClockNs = clockNs ?? engine?.readMonotonicNs ?? (() => process.hrtime.bigint());
  if (typeof activeClockNs !== "function") throw new ConfigError("clockNs must be a function returning BigInt nanoseconds");

  const allSamples = []; // bounded array of { chainId, endpointId, ok, lagBlocks, headWin, breakdown }
  const chainStats = new Map(); // chainId (number) -> { samples, okSamples, errorSamples, staleSamples, headWins, decisionNs: [], endpoints: Map }
  let totalSamples = 0;
  let okSamples = 0;
  let errorSamples = 0;
  let staleSamples = 0;
  let headWins = 0;
  let nonMonotonicRejected = 0;
  let uncalibratedWallSamplesQuarantined = 0;

  function ensureChainBucket(chainId) {
    const cid = Number(chainId);
    if (!Number.isSafeInteger(cid) || cid < 1) throw new ConfigError(`invalid chainId: ${redactUrl(String(chainId)).slice(0, 24)}`);
    let bucket = chainStats.get(cid);
    if (!bucket) {
      bucket = {
        chainId: cid,
        samples: 0,
        okSamples: 0,
        errorSamples: 0,
        staleSamples: 0,
        headWins: 0,
        decisionNs: [],
        endpoints: new Map(),
      };
      chainStats.set(cid, bucket);
    }
    return bucket;
  }

  function ensureEndpointBucket(chainBucket, safeEndpointId) {
    let ep = chainBucket.endpoints.get(safeEndpointId);
    if (!ep) {
      ep = {
        endpointId: safeEndpointId,
        samples: 0,
        okSamples: 0,
        errorSamples: 0,
        staleSamples: 0,
        headWins: 0,
        decisionNs: [],
      };
      chainBucket.endpoints.set(safeEndpointId, ep);
    }
    return ep;
  }

  function pushBounded(arr, val) {
    arr.push(val);
    if (arr.length > maxSamples) arr.splice(0, arr.length - maxSamples);
  }

  function recordRaceSample({
    chainId,
    endpointId,
    ok = true,
    lagBlocks = 0,
    headWin = false,
    latestLocalEventNs,
    calcStartNs,
    calcEndNs,
    decisionNs,
    snapshotInsertedNs,
    providerCreatedAtWallMs = null,
    localReceiptWallMs = null,
  } = {}) {
    const breakdown = activeComputeLatency({
      latestLocalEventNs,
      calcStartNs,
      calcEndNs,
      decisionNs,
      snapshotInsertedNs,
      providerCreatedAtWallMs,
      localReceiptWallMs,
    });
    if (!breakdown || breakdown.ok !== true) {
      nonMonotonicRejected += 1;
      return { ok: false, reason: breakdown?.reason ?? "INVALID_MONOTONIC_SAMPLE", breakdown };
    }

    const bucket = ensureChainBucket(chainId);
    const safeEpId = sanitizeOpaqueEndpointId(endpointId);
    const ep = ensureEndpointBucket(bucket, safeEpId);
    const safeLag = Number.isSafeInteger(lagBlocks) && lagBlocks >= 0 ? lagBlocks : 0;
    const isStale = safeLag >= maxStaleLagBlocks;
    const isOk = ok === true;
    const isWin = isOk && headWin === true;

    totalSamples += 1;
    bucket.samples += 1;
    ep.samples += 1;

    if (isOk) {
      okSamples += 1;
      bucket.okSamples += 1;
      ep.okSamples += 1;
    } else {
      errorSamples += 1;
      bucket.errorSamples += 1;
      ep.errorSamples += 1;
    }
    if (isStale) {
      staleSamples += 1;
      bucket.staleSamples += 1;
      ep.staleSamples += 1;
    }
    if (isWin) {
      headWins += 1;
      bucket.headWins += 1;
      ep.headWins += 1;
    }
    if (breakdown.uncalibratedProviderDelivery !== null) {
      uncalibratedWallSamplesQuarantined += 1;
    }

    pushBounded(allSamples, { chainId: bucket.chainId, endpointId: safeEpId, ok: isOk, lagBlocks: safeLag, headWin: isWin, breakdown });
    pushBounded(bucket.decisionNs, breakdown.decisionLatencyNs);
    pushBounded(ep.decisionNs, breakdown.decisionLatencyNs);

    return { ok: true, chainId: bucket.chainId, endpointId: safeEpId, breakdown };
  }

  function recordRaceRound({
    chainId,
    roundStartNs = null,
    roundEndNs = null,
    results = [],
    providerCreatedAtWallMs = null,
    localReceiptWallMs = null,
  } = {}) {
    const startNs = roundStartNs !== null ? roundStartNs : activeClockNs();
    if (typeof startNs !== "bigint" || startNs < 0n) {
      nonMonotonicRejected += 1;
      return { ok: false, reason: "INVALID_roundStartNs", recorded: 0, rejected: results.length };
    }
    if (roundEndNs !== null && (typeof roundEndNs !== "bigint" || roundEndNs < startNs)) {
      nonMonotonicRejected += 1;
      return { ok: false, reason: "NON_MONOTONIC_ROUND_END", recorded: 0, rejected: results.length };
    }
    let recorded = 0;
    let rejected = 0;
    const entries = [];
    for (const r of results) {
      let rttNs;
      if (typeof r?.rttNs === "bigint") rttNs = r.rttNs;
      else if (typeof r?.rttUs === "number" && Number.isSafeInteger(r.rttUs)) rttNs = BigInt(r.rttUs) * 1_000n;
      else if (typeof r?.rttUs === "bigint") rttNs = r.rttUs * 1_000n;
      else rttNs = 0n;

      const calcEndNs = startNs + rttNs;
      const decisionNs = roundEndNs !== null ? (roundEndNs >= calcEndNs ? roundEndNs : calcEndNs) : calcEndNs;
      const res = recordRaceSample({
        chainId,
        endpointId: r?.endpointId ?? r?.id ?? "ep",
        ok: r?.ok !== false,
        lagBlocks: r?.lagBlocks ?? 0,
        headWin: r?.headWin === true,
        latestLocalEventNs: startNs,
        calcStartNs: startNs,
        calcEndNs,
        decisionNs,
        snapshotInsertedNs: calcEndNs,
        providerCreatedAtWallMs,
        localReceiptWallMs,
      });
      if (res.ok) recorded += 1;
      else rejected += 1;
      entries.push(res);
    }
    return { ok: rejected === 0, recorded, rejected, entries };
  }

  function sanitizeWorkerEnv(rawEnv = env, opts = {}) {
    return activeStripEnv(rawEnv, opts);
  }

  function buildShadowReadinessSummary({ halted = false } = {}) {
    const decisionSummary = summarizeNsPercentiles(allSamples.map((s) => s.breakdown.decisionLatencyNs));
    const queueWaitSummary = summarizeNsPercentiles(allSamples.map((s) => s.breakdown.queueWaitNs));
    const calcSummary = summarizeNsPercentiles(allSamples.map((s) => s.breakdown.calcNs));
    const snapshotAgeSummary = summarizeNsPercentiles(allSamples.map((s) => s.breakdown.latestSnapshotAgeNs));
    const errorRateBps = totalSamples === 0 ? 0 : Math.floor((errorSamples * 10_000) / totalSamples);

    const blockers = [];
    if (halted === true) blockers.push("HALTED");
    if (okSamples < minRaceSamples) blockers.push("INSUFFICIENT_RACE_SAMPLES");
    if (nonMonotonicRejected > 0) blockers.push("NON_MONOTONIC_CLOCK_SAMPLES");
    if (totalSamples > 0 && errorRateBps > maxErrorRateBps) blockers.push("ERROR_RATE_EXCEEDS_CAP");
    if (decisionSummary.p95Ms !== null && decisionSummary.p95Ms > slaP95Ms) blockers.push("P95_LATENCY_EXCEEDS_SLA");
    blockers.sort();

    const chains = [...chainStats.values()]
      .sort((a, b) => a.chainId - b.chainId)
      .map((cb) => ({
        chainId: cb.chainId,
        samples: cb.samples,
        okSamples: cb.okSamples,
        errorSamples: cb.errorSamples,
        staleSamples: cb.staleSamples,
        headWins: cb.headWins,
        decisionLatency: summarizeNsPercentiles(cb.decisionNs),
        endpoints: [...cb.endpoints.values()]
          .sort((a, b) => (a.endpointId < b.endpointId ? -1 : a.endpointId > b.endpointId ? 1 : 0))
          .map((ep) => ({
            endpointId: ep.endpointId,
            samples: ep.samples,
            okSamples: ep.okSamples,
            errorSamples: ep.errorSamples,
            staleSamples: ep.staleSamples,
            headWins: ep.headWins,
            decisionLatency: summarizeNsPercentiles(ep.decisionNs),
          })),
      }));

    const body = {
      schema: PGA_SHADOW_READINESS_SCHEMA,
      mode: "SHADOW_ADVISORY_ONLY",
      armed: false,
      liveOrderCapable: false,
      liveBroadcastCapable: PGA_LIVE_CAPABLE,
      clock: "MONOTONIC_HRTIME_BIGINT",
      engineMode: engine ? "injected_multichain_engine" : "standalone_parity",
      halted: halted === true,
      verdict: blockers.length === 0 ? "READY" : "NOT_READY",
      blockers,
      sla: {
        maxP95Ms: slaP95Ms,
        minRaceSamples,
        maxErrorRateBps,
        maxStaleLagBlocks,
      },
      totals: {
        totalSamples,
        okSamples,
        errorSamples,
        errorRateBps,
        staleSamples,
        headWins,
        nonMonotonicRejected,
        uncalibratedWallSamplesQuarantined,
      },
      latency: {
        decision: decisionSummary,
        queueWait: queueWaitSummary,
        calc: calcSummary,
        snapshotAge: snapshotAgeSummary,
      },
      chains,
    };

    const sealed = sealAdvisory(body);
    assertZeroLeakPayload(canonicalJson(sealed));
    return sealed;
  }

  return Object.freeze({
    engineMode: engine ? "injected_multichain_engine" : "standalone_parity",
    sanitizeWorkerEnv,
    sanitizeEndpointId: sanitizeOpaqueEndpointId,
    recordRaceSample,
    recordRaceRound,
    buildShadowReadinessSummary,
    stats: () => ({
      dryRunOnly: true,
      armed: false,
      liveBroadcastCapable: PGA_LIVE_CAPABLE,
      engineMode: engine ? "injected_multichain_engine" : "standalone_parity",
      totalSamples,
      okSamples,
      errorSamples,
      staleSamples,
      headWins,
      nonMonotonicRejected,
      uncalibratedWallSamplesQuarantined,
      trackedChains: chainStats.size,
    }),
  });
}

function writeOutputs({ outDir, mode, advisory, events, cfg, fsImpl }) {
  const suffix = mode === "sample" ? ".sample" : "";
  writeAtomic(path.join(outDir, `fee_advisory${suffix}.json`), `${JSON.stringify(sortKeys(toJsonSafe(advisory)), null, 2)}\n`, fsImpl);
  for (const ev of events) appendEvent(path.join(outDir, `events${suffix}.jsonl`), ev, { maxBytes: cfg.eventsMaxBytes, keep: cfg.eventsKeep, fsImpl });
}

export async function main(argv = process.argv.slice(2), env = process.env, io = {}) {
  const out = io.stdout ?? ((s) => process.stdout.write(`${s}\n`));
  const err = io.stderr ?? ((s) => process.stderr.write(`${s}\n`));
  const fsImpl = io.fs ?? fs;
  const nowMsFn = io.now ?? Date.now;
  let args;
  try {
    args = parseArgs(argv);
  } catch (e) {
    err(`${redactUrl(e.message)}\n${USAGE}`);
    return 2;
  }
  if (args.help) {
    out(USAGE);
    return 0;
  }
  try {
    assertDisarmed(env);
    let merged = { ...env };
    if (args.envFile) {
      let text;
      try {
        text = fsImpl.readFileSync(args.envFile, "utf8");
      } catch {
        throw new ConfigError("cannot read --env-file");
      }
      merged = { ...parseEnvText(text), ...env };
    }
    assertDisarmed(merged);
    const cfg = loadConfig(merged, { chains: args.chains });
    const mode = args.mode === "sample" ? "sample" : "live";
    const outDir = args.outDir ?? cfg.stateDir;
    const pollMs = args.pollMs ?? cfg.pollMs;
    const ttlMs = Math.max(5_000, pollMs * 3);
    const outcomesFile = cfg.outcomesFile ?? path.join(outDir, "outcomes.json");
    const clock = mode === "sample" ? () => SAMPLE_NOW_MS : nowMsFn;
    let ctx = null; // built lazily AFTER the HALT check: a HALT file means not even the startup eth_chainId probe is sent
    let cycles = 0;
    const wsRacers = new Map(); // chainId -> { racer, monitor }
    let wakeWait = null;
    const triggerWake = () => {
      if (wakeWait) {
        const fn = wakeWait;
        wakeWait = null;
        fn();
      }
    };
    const collectWsRace = () => {
      if (wsRacers.size === 0) return null;
      const outMap = {};
      for (const [cid, entry] of wsRacers.entries()) {
        outMap[String(cid)] = entry.racer.stats();
      }
      return outMap;
    };
    const ensureWsRacers = () => {
      if (mode !== "live" || !cfg.wsEnabled) return;
      const WsCtor = io.WebSocketImpl ?? globalThis.WebSocket;
      if (typeof WsCtor !== "function") return;
      for (const ch of cfg.chains) {
        if (!Array.isArray(ch.wsUrls) || ch.wsUrls.length === 0 || wsRacers.has(ch.chainId)) continue;
        const wsMonitor = new RaceMonitor({ endpoints: ch.wsUrls.map((u, i) => ({ id: `${ch.chainId}-ws-${i}`, redacted: redactUrl(u) })) });
        const racer = createWsNewHeadsRacer({
          endpoints: ch.wsUrls.map((url, i) => ({ id: `${ch.chainId}-ws-${i}`, url })),
          monitor: wsMonitor,
          clock: io.wsClock ?? systemClock,
          WebSocketImpl: WsCtor,
          haltFiles: cfg.haltFiles,
          fsImpl,
          env: merged,
          onHead: (ev) => {
            if (ev.isNewHead) triggerWake();
          },
          onError: () => { /* errors tracked inside racer.stats() without crashing HTTP fallback */ },
        });
        wsRacers.set(ch.chainId, { racer, monitor: wsMonitor });
      }
    };
    const closeWsRacers = () => {
      for (const entry of wsRacers.values()) entry.racer.close();
      wsRacers.clear();
    };
    const cycle = async () => {
      const halt = haltFilePresent(cfg.haltFiles, fsImpl);
      let r;
      if (halt !== null) r = haltedResult({ mode, nowMs: clock(), ttlMs, haltFile: halt });
      else {
        // rebuilt every 60 cycles so endpoints dropped at startup (wrong chain, transient error) are re-verified
        if (ctx === null || (cycles > 0 && cycles % 60 === 0)) ctx = await buildContext({ cfg, env: merged, mode, fetchImpl: io.fetch ?? globalThis.fetch, clockFor: io.clockFor });
        r = await runCycle({ ctx, cfg, mode, nowMsFn: clock, ttlMs, outcomesFile, fsImpl, rounds: args.mode === "sample" ? 3 : 1, wsRaceByChain: collectWsRace() });
      }
      writeOutputs({ outDir, mode, advisory: r.advisory, events: r.events, cfg, fsImpl });
      const okChains = Object.values(r.advisory.chains).filter((c) => c.status === "OK").length;
      out(`pga_runner ${mode}${r.exitCode === 3 ? " HALTED" : ""}: ${okChains}/${cfg.chains.length} chains advised sha256=${r.advisory.sha256.slice(0, 12)}`);
      return r;
    };
    if (args.mode !== "poll") return (await cycle()).exitCode;
    let stop = false;
    const stopper = () => {
      stop = true;
      triggerWake();
    };
    process.once("SIGINT", stopper);
    process.once("SIGTERM", stopper);
    let last = null;
    try {
      if (haltFilePresent(cfg.haltFiles, fsImpl) === null) ensureWsRacers();
      while (!stop && (io.maxCycles === undefined || cycles < io.maxCycles)) {
        last = await cycle();
        cycles++;
        if (stop || (io.maxCycles !== undefined && cycles >= io.maxCycles)) break;
        await new Promise((resolve) => {
          const t = setTimeout(() => {
            if (wakeWait === done) wakeWait = null;
            resolve();
          }, pollMs);
          const done = () => {
            clearTimeout(t);
            resolve();
          };
          wakeWait = done;
        });
      }
      return last ? last.exitCode : 0;
    } finally {
      closeWsRacers();
    }
  } catch (e) {
    if (e instanceof ArmedRefusedError || e instanceof ConfigError || e instanceof UsageError) {
      err(`pga_runner refused: ${redactUrl(e.message)}`);
      return 2;
    }
    err(`pga_runner failed: ${redactUrl(e && e.message)}`);
    return 1;
  }
}

if (process.argv[1] && pathToFileURL(path.resolve(process.argv[1])).href === import.meta.url) {
  main().then((code) => { process.exitCode = code; });
}
