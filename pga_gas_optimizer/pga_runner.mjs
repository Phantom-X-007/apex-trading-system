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
  ArmedRefusedError, HaltError, READ_ONLY_METHODS, RaceMonitor, assertDisarmed, createRpcClient, haltFilePresent, pollRound, redactUrl,
  systemClock, verifyChainIds,
} from "./rpc_race_monitor.mjs";

export const ADVISORY_SCHEMA = "apex.pga_gas_optimizer.fee_advisory.v1";
export const PGA_LIVE_CAPABLE = false;
export const SAMPLE_NOW_MS = 1_795_737_600_000; // 2026-11-27T00:00:00Z (same fixed clock as the Python spec)

const HERE = path.dirname(fileURLToPath(import.meta.url));
export const REPO_ROOT = path.resolve(HERE, "..");
export const DEFAULT_STATE_DIR = path.join(REPO_ROOT, "state", "paper", "pga_gas_optimizer");
const DEFAULT_HALT_FILES = [path.join(DEFAULT_STATE_DIR, "HALT"), path.join(REPO_ROOT, "state", "paper", "mev_bot", "HALT")];

/** Pure-PGA, zero-SVR chains. blockTimeMs / maxGasGwei are DEFAULTS: override per chain via env, verify before relying. */
export const CHAINS = Object.freeze({
  999: { name: "HyperEVM", blockTimeMs: 1_000, maxGasGwei: "5000" },
  43114: { name: "Avalanche C-Chain", blockTimeMs: 2_000, maxGasGwei: "1000" },
  196: { name: "X Layer", blockTimeMs: 1_000, maxGasGwei: "1000" },
  14: { name: "Flare", blockTimeMs: 1_800, maxGasGwei: "1000" },
  9745: { name: "Plasma", blockTimeMs: 1_000, maxGasGwei: "1000" },
});

export const DEFAULT_CHAINS = Object.freeze([999, 43114, 196, 14, 9745]);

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
      const price = env[k("PGA_NATIVE_USD_MICROS")];
      return {
        chainId: id,
        name: CHAINS[id].name,
        rpcUrls: urls,
        blockTimeMs: envInt(env, k("PGA_BLOCK_TIME_MS"), CHAINS[id].blockTimeMs, 50, 600_000),
        estGas: BigInt(envInt(env, k("PGA_EST_GAS"), 450_000, 21_000, 1_000_000_000)),
        competitorCount: envInt(env, k("PGA_COMPETITORS"), 3, 0, 64),
        revertGasFractionBp: BigInt(envInt(env, k("PGA_REVERT_GAS_FRACTION_BP"), 4_000, 0, 10_000)),
        maxGasGwei: env[k("PGA_MAX_GAS_GWEI")] ?? CHAINS[id].maxGasGwei,
        maxBidShareBp: BigInt(envInt(env, "PGA_MAX_BID_SHARE_BP", 5_000, 1, 10_000)),
        nativePriceUsdMicros: price === undefined || price === "" ? null : toBig(price, k("PGA_NATIVE_USD_MICROS"), { min: 1n, max: 10n ** 18n }),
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
  const tiers = [];
  try {
    for (const usdMicros of cfg.tiersUsdMicros) {
      const grossProfitWei = floorDiv(usdMicros * E18, chain.nativePriceUsdMicros);
      const r = calibrate({
        chainId: chain.chainId, grossProfitWei, estGas: chain.estGas, baseFeeWei: pick.summary.nextBaseFeeWei,
        feeHistory: round.feeHistories.get(pick.row.id), feeHistoryPercentiles: cfg.percentiles, competitorCount: chain.competitorCount,
        revertGasFractionBp: chain.revertGasFractionBp, nativePriceUsdMicros: chain.nativePriceUsdMicros, maxGasGwei: chain.maxGasGwei,
        maxBidShareBp: chain.maxBidShareBp, decisionLatencyMs, blockTimeMs: chain.blockTimeMs, observedMs, nowMs, maxAgeMs: cfg.maxAgeMs, recentReverts,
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
    },
    gasWarAnyTier: tiers.some((t) => t.gasWar),
    tiers,
  };
}

export function buildAdvisory({ mode, nowMs, ttlMs, chains, halted = false, haltFile = null }) {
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
  });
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
export async function runCycle({ ctx, cfg, mode, nowMsFn, ttlMs, outcomesFile, fsImpl = fs, rounds = 1 }) {
  const halt = haltFilePresent(cfg.haltFiles, fsImpl);
  if (halt !== null) return haltedResult({ mode, nowMs: nowMsFn(), ttlMs, haltFile: halt });
  const outcomes = outcomesFile ? loadOutcomes(outcomesFile, fsImpl) : { ok: true, chains: {} };
  const events = [];
  const chainAdvs = await Promise.all(
    ctx.chains.map(async (cc) => {
      const { chain, monitor, clients } = cc;
      if (!monitor) return { chainId: chain.chainId, name: chain.name, status: "NO_ADVICE", error: "NO_RPC_ENDPOINTS", rpcRanking: [], rejectedEndpoints: cc.rejected.map((r) => ({ ...r })) };
      let round;
      try {
        for (let r = 0; r < rounds; r++) {
          if (mode === "sample") ctx.state.round = r;
          round = await pollRound({ clients, monitor, percentiles: cfg.percentiles, feeHistoryBlocks: cfg.feeHistoryBlocks, haltFiles: cfg.haltFiles, clock: cc.clock, fsImpl });
        }
      } catch (err) {
        if (err instanceof HaltError) throw err;
        return { chainId: chain.chainId, name: chain.name, status: "NO_ADVICE", error: `POLL_FAILED: ${redactUrl(err && err.message).slice(0, 120)}`, rpcRanking: [] };
      }
      const nowMs = nowMsFn();
      const observedMs = mode === "sample" ? nowMs - 120 : nowMs;
      const adv = buildChainAdvisory({ chain, cfg, monitor, round, nowMs, observedMs, outcomes });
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
  const advisory = buildAdvisory({ mode, nowMs, ttlMs, chains: chainAdvs });
  const anyAdvice = chainAdvs.some((c) => c.status === "OK");
  events.push({
    type: "TICK", tsMs: nowMs, mode, sha256: advisory.sha256,
    chains: Object.fromEntries(chainAdvs.map((c) => [String(c.chainId), c.status === "OK"
      ? { status: "OK", bestRpc: c.bestRpc.redacted, decisions: c.tiers.map((t) => t.decision) }
      : { status: "NO_ADVICE", error: c.error }])),
  });
  return { advisory, events, exitCode: anyAdvice ? 0 : 1, anyAdvice };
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
    const cycle = async () => {
      const halt = haltFilePresent(cfg.haltFiles, fsImpl);
      let r;
      if (halt !== null) r = haltedResult({ mode, nowMs: clock(), ttlMs, haltFile: halt });
      else {
        // rebuilt every 60 cycles so endpoints dropped at startup (wrong chain, transient error) are re-verified
        if (ctx === null || (cycles > 0 && cycles % 60 === 0)) ctx = await buildContext({ cfg, env: merged, mode, fetchImpl: io.fetch ?? globalThis.fetch, clockFor: io.clockFor });
        r = await runCycle({ ctx, cfg, mode, nowMsFn: clock, ttlMs, outcomesFile, fsImpl, rounds: args.mode === "sample" ? 3 : 1 });
      }
      writeOutputs({ outDir, mode, advisory: r.advisory, events: r.events, cfg, fsImpl });
      const okChains = Object.values(r.advisory.chains).filter((c) => c.status === "OK").length;
      out(`pga_runner ${mode}${r.exitCode === 3 ? " HALTED" : ""}: ${okChains}/${cfg.chains.length} chains advised sha256=${r.advisory.sha256.slice(0, 12)}`);
      return r;
    };
    if (args.mode !== "poll") return (await cycle()).exitCode;
    let stop = false;
    const stopper = () => { stop = true; };
    process.once("SIGINT", stopper);
    process.once("SIGTERM", stopper);
    let last = null;
    while (!stop && (io.maxCycles === undefined || cycles < io.maxCycles)) {
      last = await cycle();
      cycles++;
      if (stop || (io.maxCycles !== undefined && cycles >= io.maxCycles)) break;
      await new Promise((r) => setTimeout(r, pollMs));
    }
    return last ? last.exitCode : 0;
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
