#!/usr/bin/env node
/**
 * APEX Wave 21-E (extended Wave 26-C) — production VPS zero-capital multi-bot fleet supervisor (Pure Lane A, `deploy/`).
 *
 * One dependency-free Node ESM process that keeps the 11-bot zero-capital fleet alive on a VPS and gives the owner a
 * single global kill switch. It never signs, never holds a key and never talks to a venue: it only spawns the bots'
 * own entry points, watches them, and writes telemetry.
 *
 * Usage (run from the repository root; every mode accepts --root DIR --only id,id --config FILE):
 *   node deploy/fleet_supervisor.mjs --dry-run-plan   print the plan as JSON; spawns and writes nothing (exit 0)
 *   node deploy/fleet_supervisor.mjs --once           run every bot once in its own one-shot mode, then exit
 *   node deploy/fleet_supervisor.mjs --run            supervise until SIGINT / SIGTERM
 * Exit codes: 0 ok, 1 a bot failed (--once), 2 usage / config / refused (second instance, nothing to supervise),
 * 3 GLOBAL_HALT present (--once).
 *
 * SAFETY CONTRACT
 *   1. Disarmed by default. Every `*_ARMED` key in a child's environment (so every `*_LIVE_ARMED`) is stripped and
 *      re-added as "0". A bot sees "1" only when ALL of: APEX_FLEET_LIVE_ARMED is exactly "1", the bot opted in with
 *      `allowLive: true` in the --config file, and the operator's own environment holds that bot's key as exactly "1".
 *      Siblings stay "0". (The Lane-A bots additionally refuse a non-"0" value themselves.)
 *   2. Global kill switch: the file <root>/state/paper/GLOBAL_HALT. Probed every tick AND immediately before every
 *      spawn. Presence (or any probe error other than ENOENT: fail closed) means: write each managed bot's HALT file
 *      (never overwriting an existing one), SIGTERM every child, SIGKILL after gracefulStopMs, refuse every restart.
 *      Removing GLOBAL_HALT removes only the HALT files this supervisor wrote (they carry HALT_MARKER) and restarts
 *      the fleet from fresh counters. A HALT written by a bot's breaker or by the owner is never touched.
 *   3. A bot is only ever isolated, never contagious: backoff, quarantine and the deadman act per bot.
 *
 * STATE MACHINE (per bot)
 *   PENDING -> RUNNING -> exit -> BACKOFF -> RUNNING ...      backoff = min(max, base * 2^(consecutiveFailures-1))
 *   BACKOFF/RUNNING -> QUARANTINED      maxCrashesInWindow exits inside crashWindowMs; sticky until the owner creates
 *                                       <state>/fleet_release/<botId> (or the supervisor restarts)
 *   RUNNING -> STOPPING -> BACKOFF      deadman: keeper_status.json heartbeat older than heartbeatStaleMs, missing,
 *                                       or future-dated, after heartbeatGraceMs; counted as a crash
 *   RUNNING -> BOT_HALTED               exit code 3 with the bot's HALT file present, or a HALT file at spawn time;
 *                                       resumes only when the HALT file is deleted
 *   any live state -> GLOBAL_HALTED     GLOBAL_HALT; QUARANTINED / BOT_HALTED / DISABLED / NOT_DEPLOYED are kept
 *   NOT_DEPLOYED / DISABLED             entry file missing / owner disabled: never spawned, never a crash
 *   Run lasting >= stableRunMs resets the backoff exponent (not the rolling crash window).
 *
 * FAILURE MODES: supervisor crash -> systemd KillMode=control-group takes the children, and a process 'exit' hook
 * SIGKILLs any it still knows of; stale/duplicate supervisor -> pid+boot lock refuses the second instance; disk full /
 * unwritable telemetry -> counted in event_write_errors / status_write_errors, supervision continues; a bug in one
 * bot's tick is caught and logged without touching siblings or the GLOBAL_HALT path.
 *
 * Clocks: every timestamp here is the supervisor host's wall clock (`clock: "pc_ms"` in the status file). Bot
 * heartbeats are read from the same host, so no exchange / receipt clock is ever mixed in.
 */

import { spawn } from "node:child_process";
import { randomBytes } from "node:crypto";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const MODULE_DIR = path.dirname(fileURLToPath(import.meta.url));
export const DEFAULT_ROOT = path.resolve(MODULE_DIR, "..");

export const SUPERVISOR_VERSION = "w21e.1";
export const STATUS_SCHEMA = "apex.fleet_supervisor.status.v1";
export const EVENT_SCHEMA = "apex.fleet_supervisor.event.v1";
export const FLEET_ARM_ENV = "APEX_FLEET_LIVE_ARMED";
export const HALT_MARKER = "APEX_FLEET_GLOBAL_HALT";
export const GAS_FLOOR_HALT_MARKER = "APEX_FLEET_GAS_FLOOR_HALT";
export const EXIT = Object.freeze({ OK: 0, FAILED: 1, USAGE: 2, GLOBAL_HALT: 3 });

// ------------------------------------------------------------------------------------------------------------------
// Errors
// ------------------------------------------------------------------------------------------------------------------
export class ConfigError extends Error {
  constructor(message) {
    super(message);
    this.name = "ConfigError";
  }
}
export class LockError extends Error {
  constructor(message) {
    super(message);
    this.name = "LockError";
  }
}

// ------------------------------------------------------------------------------------------------------------------
// Redaction. Same contract as the sealed kit's redactUrl(): every embedded URL keeps only scheme://host, because
// private RPC endpoints carry their API key in the userinfo, path or query. scrubSecrets() adds the other secret
// shapes. Nothing here throws, and every string that reaches a log, a status file or stdout goes through it.
// ------------------------------------------------------------------------------------------------------------------
const URL_TOKEN = /\b[a-z][a-z0-9+.-]{1,15}:\/\/[^\s"'`<>\\]+/gi;
const SAFE_HOST = /^(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9.-]+)(:\d{1,5})?$/;

function redactCore(tok) {
  const i = tok.indexOf("://");
  const scheme = tok.slice(0, i).toLowerCase();
  const rest = tok.slice(i + 3);
  const end = rest.search(/[/?#;]/);
  let authority = end < 0 ? rest : rest.slice(0, end);
  const tail = end < 0 ? "" : rest.slice(end);
  let stripped = Boolean(tail && tail !== "/");
  const at = authority.lastIndexOf("@");
  let ambiguous = false;
  if (at >= 0) {
    authority = authority.slice(at + 1);
    stripped = true;
    ambiguous = tail.split(/[?#]/)[0].includes("@");
  }
  const host = !ambiguous && SAFE_HOST.test(authority) ? authority : "***";
  if (host === "***") stripped = true;
  return stripped ? `${scheme}://${host}/***` : `${scheme}://${host}`;
}

function redactUrlToken(token) {
  const trailing = token.match(/[)\]}>,.!]+$/)?.[0] ?? "";
  const tok = trailing ? token.slice(0, -trailing.length) : token;
  if (trailing && /[/?#;]/.test(tok.slice(tok.indexOf("://") + 3))) return redactCore(token);
  return redactCore(tok) + trailing;
}

/** The text with every embedded URL reduced to scheme://host. Never throws. */
export function redactUrl(text) {
  try {
    if (text == null) return "";
    let s;
    if (typeof text === "string") s = text;
    else if (typeof text === "object" && (typeof text.shortMessage === "string" || typeof text.message === "string")) {
      s = text.shortMessage || text.message;
    } else s = String(text);
    return s.replace(URL_TOKEN, redactUrlToken);
  } catch {
    return "[unprintable]";
  }
}

const SECRET_RULES = [
  [/-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)/g, "[REDACTED_PEM]"],
  [/\b0x[0-9a-fA-F]{64}\b/g, "0x[REDACTED_HEX64]"],
  [/\b[0-9a-fA-F]{64}\b/g, "[REDACTED_HEX64]"],
  [/\bBearer\s+[A-Za-z0-9._~+/=-]{8,}/gi, "Bearer [REDACTED]"],
  [/\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{20,}\b/g, "[REDACTED_KEY]"],
  [/\bgh[pousr]_[A-Za-z0-9]{20,}\b/g, "[REDACTED_KEY]"],
  [/\bAKIA[0-9A-Z]{16}\b/g, "[REDACTED_KEY]"],
  [
    /\b([A-Za-z0-9_]*(?:PRIVATE_KEY|SECRET|TOKEN|PASSWORD|PASSPHRASE|MNEMONIC|API_?KEY|AUTHORIZATION)[A-Za-z0-9_]*)(["']?\s*[=:]\s*)("[^"\n]*"|'[^'\n]*'|[^\s,;&"']+)/gi,
    "$1$2[REDACTED]",
  ],
];
const SENSITIVE_KEY = /(secret|token|password|passphrase|private[_-]?key|api[_-]?key|authorization|mnemonic|credential)/i;

/** URLs reduced to scheme://host, then every other secret shape masked. Never throws. */
export function scrubSecrets(text) {
  try {
    let s = redactUrl(text);
    for (const [re, to] of SECRET_RULES) s = s.replace(re, to);
    return s;
  } catch {
    return "[unprintable]";
  }
}

/** Deep, JSON-safe copy of `value` with every string scrubbed and every secret-named key masked. */
export function scrubDeep(value, depth = 0) {
  if (depth > 8) return "[TRUNCATED]";
  if (value === null || value === undefined) return null;
  switch (typeof value) {
    case "string":
      return scrubSecrets(value);
    case "number":
      return Number.isFinite(value) ? value : null;
    case "boolean":
      return value;
    case "bigint":
      return value.toString();
    case "object": {
      if (value instanceof Error) return scrubSecrets(value.message);
      if (value instanceof Date) return Number.isFinite(value.getTime()) ? value.toISOString() : null;
      if (Array.isArray(value)) return value.slice(0, 200).map((v) => scrubDeep(v, depth + 1));
      const out = {};
      for (const [k, v] of Object.entries(value).slice(0, 200)) {
        out[k] = SENSITIVE_KEY.test(k) && v !== null && v !== undefined ? "[REDACTED]" : scrubDeep(v, depth + 1);
      }
      return out;
    }
    default:
      return null;
  }
}

// ------------------------------------------------------------------------------------------------------------------
// Filesystem helpers
// ------------------------------------------------------------------------------------------------------------------
function sleepSync(ms) {
  try {
    Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, ms);
  } catch {
    /* no Atomics.wait: retry immediately */
  }
}

function renameRetry(from, to) {
  for (let i = 0; ; i++) {
    try {
      fs.renameSync(from, to);
      return;
    } catch (e) {
      // Windows: a reader holding the destination open makes the rename fail transiently.
      if (i >= 6 || !["EPERM", "EBUSY", "EACCES"].includes(e && e.code)) throw e;
      sleepSync(10 * (i + 1));
    }
  }
}

/** Temp file in the same directory + fsync + rename: a reader sees the old file or the new one, never half. */
export function atomicWriteFileSync(file, data, mode = 0o644) {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  const tmp = path.join(path.dirname(file), `.${path.basename(file)}.${process.pid}.${randomBytes(4).toString("hex")}.tmp`);
  let fd = null;
  try {
    fd = fs.openSync(tmp, "wx", mode);
    fs.writeFileSync(fd, data);
    fs.fsyncSync(fd);
    fs.closeSync(fd);
    fd = null;
    renameRetry(tmp, file);
  } catch (e) {
    if (fd !== null) {
      try {
        fs.closeSync(fd);
      } catch {
        /* already closed */
      }
    }
    try {
      fs.unlinkSync(tmp);
    } catch {
      /* temp already gone */
    }
    throw e;
  }
}

/**
 * Create `file` with `text` only if it does not exist, with the content complete the instant the name appears
 * (write a temp file, then hard-link it into place; an existing file, e.g. a breaker's HALT, is never overwritten).
 * Returns "WROTE" or "EXISTS".
 */
export function writeFileExclusiveSync(file, text, { requireLink = false } = {}) {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  const tmp = path.join(path.dirname(file), `.${path.basename(file)}.${process.pid}.${randomBytes(4).toString("hex")}.tmp`);
  try {
    const fd = fs.openSync(tmp, "wx", 0o644);
    try {
      fs.writeFileSync(fd, text);
      fs.fsyncSync(fd);
    } finally {
      fs.closeSync(fd);
    }
    try {
      fs.linkSync(tmp, file);
      return "WROTE";
    } catch (e) {
      if (e && e.code === "EEXIST") return "EXISTS";
      if (requireLink || !["EPERM", "ENOSYS", "EXDEV", "ENOTSUP", "EOPNOTSUPP"].includes(e && e.code)) throw e;
      // filesystem without hard links: plain exclusive create (the file is a single short write)
      try {
        fs.writeFileSync(file, text, { flag: "wx" });
        return "WROTE";
      } catch (e2) {
        if (e2 && e2.code === "EEXIST") return "EXISTS";
        throw e2;
      }
    }
  } finally {
    try {
      fs.unlinkSync(tmp);
    } catch {
      /* temp already gone */
    }
  }
}

/** Fail-closed existence probe: only ENOENT means absent; any other error reports present with the code. */
export function probeFile(file) {
  try {
    fs.lstatSync(file);
    return { present: true, error: null };
  } catch (e) {
    if (e && e.code === "ENOENT") return { present: false, error: null };
    return { present: true, error: String((e && e.code) || "EIO") };
  }
}

function readHead(file, bytes) {
  let fd = null;
  try {
    fd = fs.openSync(file, "r");
    const buf = Buffer.alloc(bytes);
    const n = fs.readSync(fd, buf, 0, bytes, 0);
    return buf.subarray(0, n).toString("utf8");
  } catch {
    return "";
  } finally {
    if (fd !== null) {
      try {
        fs.closeSync(fd);
      } catch {
        /* nothing to close */
      }
    }
  }
}

/** Append-only JSONL with size rotation: file -> file.1 -> ... -> file.<keep>. */
class JsonlLog {
  constructor(file, maxBytes, keep) {
    this.file = file;
    this.maxBytes = maxBytes;
    this.keep = keep;
  }

  append(line) {
    const data = `${line}\n`;
    fs.mkdirSync(path.dirname(this.file), { recursive: true });
    let size = 0;
    try {
      size = fs.statSync(this.file).size;
    } catch {
      /* first write */
    }
    if (size > 0 && size + Buffer.byteLength(data) > this.maxBytes) this.rotate();
    fs.appendFileSync(this.file, data);
  }

  rotate() {
    for (let i = this.keep; i >= 1; i--) {
      const from = i === 1 ? this.file : `${this.file}.${i - 1}`;
      const to = `${this.file}.${i}`;
      try {
        if (i === this.keep) fs.rmSync(to, { force: true });
        renameRetry(from, to);
      } catch (e) {
        if (!e || e.code !== "ENOENT") throw e;
      }
    }
  }
}

// ------------------------------------------------------------------------------------------------------------------
// Fleet table. Entry points are repository-relative; state lives under <root>/state/paper/<stateDir>, exactly where
// each bot's own HALT / keeper_status.json logic looks. Two host profiles: "tokyo" (Hyperliquid / HyperEVM / EVM / Sui
// sleeves, 9 bots) and "solana" (Frankfurt / Amsterdam / New York speed stack: sol_jito_bot + meme_jito_bot). A bot
// whose entry file is missing from a checkout is reported NOT_DEPLOYED, never spawned and never counted as a crash.
//
// meme_jito_bot has NO deadman (`statusFile: null`) on purpose: its runner only rewrites keeper_status.json when the
// status content changes (it carries no wall-clock stamp), so on an idle feed the file's mtime legitimately stays old and
// the mtime-based deadman would kill and eventually quarantine a healthy bot. It is still stopped by GLOBAL_HALT and by
// its own HALT file, and it refuses any non-"0" MEME_JITO_LIVE_ARMED itself (exit 2).
// ------------------------------------------------------------------------------------------------------------------
export const GAS_FLOOR_SPECS = Object.freeze({
  HYPE: Object.freeze({ asset: "HYPE", decimals: 18, minBalance: "0.5", minBaseUnits: 500_000_000_000_000_000n }),
  SUI: Object.freeze({ asset: "SUI", decimals: 9, minBalance: "2.0", minBaseUnits: 2_000_000_000n }),
  ETH: Object.freeze({ asset: "ETH", decimals: 18, minBalance: "0.05", minBaseUnits: 50_000_000_000_000_000n }),
  SOL: Object.freeze({ asset: "SOL", decimals: 9, minBalance: "0.5", minBaseUnits: 500_000_000n }),
});

export const VPS_PROFILES = Object.freeze({
  "tokyo-mev": Object.freeze([
    "mev_bot",
    "keepers_evm",
    "evm_hidden_edges_bot",
    "univ4_fluid_bot",
    "oracle_rebase_bot",
    "pga_gas_optimizer",
    "stablecoin_depeg_bot",
    "hypercore_evm_arb",
  ]),
  "tokyo-sui": Object.freeze(["sui_mev_bot"]),
  "eu-solana-meme": Object.freeze(["sol_jito_bot", "meme_jito_bot"]),
  tokyo: Object.freeze([
    "mev_bot",
    "sui_mev_bot",
    "keepers_evm",
    "evm_hidden_edges_bot",
    "univ4_fluid_bot",
    "oracle_rebase_bot",
    "pga_gas_optimizer",
    "stablecoin_depeg_bot",
    "hypercore_evm_arb",
  ]),
  solana: Object.freeze(["sol_jito_bot", "meme_jito_bot"]),
  all: Object.freeze([
    "mev_bot",
    "sui_mev_bot",
    "keepers_evm",
    "evm_hidden_edges_bot",
    "univ4_fluid_bot",
    "oracle_rebase_bot",
    "pga_gas_optimizer",
    "sol_jito_bot",
    "stablecoin_depeg_bot",
    "hypercore_evm_arb",
    "meme_jito_bot",
  ]),
});

/** Parse a non-negative decimal balance string/bigint/integer into exact BigInt base units. Fail-closed -> null. */
export function parseDecimalToBaseUnits(value, decimals) {
  if (!Number.isInteger(decimals) || decimals < 0 || decimals > 18) return null;
  if (typeof value === "boolean" || value === null || value === undefined) return null;
  if (typeof value === "bigint") {
    if (value < 0n) return null;
    return value * 10n ** BigInt(decimals);
  }
  let raw;
  if (typeof value === "number") {
    if (!Number.isFinite(value) || value < 0) return null;
    raw = value.toFixed(decimals);
  } else if (typeof value === "string") {
    raw = value.trim();
  } else {
    return null;
  }
  if (!/^\d+(?:\.\d+)?$/.test(raw)) return null;
  const [whole, frac = ""] = raw.split(".");
  if (frac.length > decimals) return null;
  const padded = frac.padEnd(decimals, "0");
  try {
    return BigInt(whole) * 10n ** BigInt(decimals) + (padded ? BigInt(padded) : 0n);
  } catch {
    return null;
  }
}

function resolveGasFloorSpec(asset, overrides = null) {
  const key = String(asset || "ETH").toUpperCase();
  const base = GAS_FLOOR_SPECS[key] ?? GAS_FLOOR_SPECS.ETH;
  if (overrides && Object.hasOwn(overrides, key)) {
    const ov = overrides[key];
    const units = typeof ov === "bigint" ? ov : parseDecimalToBaseUnits(ov, base.decimals);
    if (units !== null) {
      return {
        asset: base.asset,
        decimals: base.decimals,
        minBalance: typeof ov === "bigint" ? `${ov.toString()} base_units` : String(ov),
        minBaseUnits: units,
      };
    }
  }
  return base;
}

/**
 * Evaluate a bot's native gas balance against its minimum floor using exact BigInt base units.
 * Fail-closed when live-armed and telemetry is missing, or whenever telemetry is malformed/NaN/negative.
 */
const GAS_BALANCE_KEYS = ["nativeBalanceBase", "operatorBalanceWei", "gasBalanceBase", "gas_balance_base_units"];
const GAS_OBSERVATION_MAX_AGE_MS = 180_000;

/**
 * A gas reading exists only when the value is neither undefined nor null. A bot with no reading writes null (the sealed
 * mev_bot keeper spreads readOperatorGas() = { operatorBalanceWei: null, gasObservedAtMs: null } when it has no operator or the
 * balance call failed; hypercore_evm_arb writes operatorBalanceWei / nativeBalanceBase null the same way): that is "no telemetry"
 * (disarmed: UNREPORTED_PAPER; armed: MISSING_TELEMETRY_FAIL_CLOSED), never a malformed value that breaches a disarmed fleet.
 */
const hasGasReading = (value) => value !== undefined && value !== null;

export function evaluateGasFloor(spec, telemetry, { liveArmed = false, floors = null, now = Date.now() } = {}) {
  const asset = String((spec && spec.gasAsset) || "ETH").toUpperCase();
  const floorSpec = resolveGasFloorSpec(asset, floors);
  const base = {
    asset: floorSpec.asset,
    floor: floorSpec.minBalance,
    floor_base_units: floorSpec.minBaseUnits.toString(),
  };

  let rawVal;
  let isBaseUnits = false;
  if (telemetry && typeof telemetry === "object") {
    const baseKey = GAS_BALANCE_KEYS.find((key) => Object.hasOwn(telemetry, key) && hasGasReading(telemetry[key]));
    if (baseKey !== undefined) {
      rawVal = telemetry[baseKey];
      isBaseUnits = true;
    } else if (!liveArmed && telemetry.gas_balance !== undefined && telemetry.gas_balance !== null) {
      rawVal = telemetry.gas_balance;
    } else if (telemetry.native_balance !== undefined && telemetry.native_balance !== null) {
      rawVal = telemetry.native_balance;
    } else if (telemetry.wallet_gas_balance !== undefined && telemetry.wallet_gas_balance !== null) {
      rawVal = telemetry.wallet_gas_balance;
    } else if (telemetry.gas && typeof telemetry.gas === "object" && telemetry.gas.balance !== undefined && telemetry.gas.balance !== null) {
      rawVal = telemetry.gas.balance;
    } else if (telemetry.gas_balances && typeof telemetry.gas_balances === "object" && Object.hasOwn(telemetry.gas_balances, asset)
      && hasGasReading(telemetry.gas_balances[asset])) {
      rawVal = telemetry.gas_balances[asset];
    } else if (Object.hasOwn(telemetry, asset) && hasGasReading(telemetry[asset])) {
      rawVal = telemetry[asset];
    }
  }

  if (rawVal === undefined || (liveArmed && !isBaseUnits)) {
    if (liveArmed) {
      return {
        ...base,
        observed: null,
        observed_base_units: null,
        status: "MISSING_TELEMETRY_FAIL_CLOSED",
        ok: false,
        breached: true,
      };
    }
    return {
      ...base,
      observed: null,
      observed_base_units: null,
      status: "UNREPORTED_PAPER",
      ok: true,
      breached: false,
    };
  }

  let observedUnits = null;
  if (isBaseUnits) {
    if (typeof rawVal === "bigint" && rawVal >= 0n) observedUnits = rawVal;
    else if (typeof rawVal === "string" && /^\d+$/.test(rawVal.trim())) observedUnits = BigInt(rawVal.trim());
    else if (typeof rawVal === "number" && Number.isSafeInteger(rawVal) && rawVal >= 0) observedUnits = BigInt(rawVal);
  } else {
    observedUnits = parseDecimalToBaseUnits(rawVal, floorSpec.decimals);
  }

  if (observedUnits === null) {
    return {
      ...base,
      observed: scrubSecrets(String(rawVal)).slice(0, 64),
      observed_base_units: null,
      status: "INVALID_TELEMETRY_FAIL_CLOSED",
      ok: false,
      breached: true,
    };
  }

  if (liveArmed) {
    const observedMs = telemetry.gasObservedAtMs ?? telemetry.gasObservedMs ?? telemetry.gasBalanceObservedAtMs
      ?? telemetry.gasBalanceObservedMs ?? telemetry.observedAtMs ?? telemetry.observedMs ?? telemetry.observed_ms
      ?? telemetry.observed_at_ms;
    const timestamp = typeof observedMs === "string" && /^\d+$/.test(observedMs) ? Number(observedMs) : observedMs;
    const status = timestamp === undefined ? "MISSING_TELEMETRY_FAIL_CLOSED"
      : !Number.isSafeInteger(timestamp) || timestamp < 0 || timestamp > now ? "INVALID_TELEMETRY_FAIL_CLOSED"
        : now - timestamp > GAS_OBSERVATION_MAX_AGE_MS ? "STALE_TELEMETRY_FAIL_CLOSED" : null;
    if (status) return { ...base, observed: null, observed_base_units: null, status, ok: false, breached: true };
  }
  const breached = observedUnits < floorSpec.minBaseUnits;
  return {
    ...base,
    observed: typeof rawVal === "bigint" ? rawVal.toString() : String(rawVal),
    observed_base_units: observedUnits.toString(),
    status: breached ? "GAS_FLOOR_BREACHED" : "OK",
    ok: !breached,
    breached,
  };
}

function botSpec(o) {
  return Object.freeze({
    onceArgs: Object.freeze(["--once"]),
    statusFile: "keeper_status.json",
    hostProfile: "tokyo",
    gasAsset: "ETH",
    ...o,
    stateDir: o.stateDir ?? o.id,
    runArgs: Object.freeze([...(o.runArgs ?? [])]),
  });
}

export const FLEET = Object.freeze([
  botSpec({ id: "mev_bot", label: "HyperEVM MEV keeper (sealed kit)", entry: "mev_bot/hyperevm_ws_keeper.mjs", runArgs: ["--poll-ms", "1000"], liveArmedKey: "APEX_MEV_LIVE_ARMED", gasAsset: "HYPE" }),
  botSpec({ id: "sui_mev_bot", label: "Sui PTB keeper", entry: "sui_mev_bot/sui_keeper.mjs", runArgs: ["--poll-ms", "1000"], liveArmedKey: "SUI_MEV_LIVE_ARMED", gasAsset: "SUI" }),
  botSpec({ id: "keepers_evm", label: "EVM protocol keepers (PegKeeper, Sky, Avantis)", entry: "keepers_evm/keeper_runner.mjs", runArgs: ["--poll-ms", "3000"], liveArmedKey: "KEEPER_LIVE_ARMED", gasAsset: "ETH" }),
  botSpec({ id: "evm_hidden_edges_bot", label: "EVM hidden edges (Firepit, Morpho PreLiq, Euler EVC)", entry: "evm_hidden_edges_bot/hidden_edges_runner.mjs", runArgs: ["--poll-ms", "3000"], liveArmedKey: "HIDDEN_EDGES_LIVE_ARMED", gasAsset: "ETH" }),
  botSpec({ id: "univ4_fluid_bot", label: "Uniswap v4 / Fluid / OEV bot", entry: "univ4_fluid_bot/univ4_fluid_runner.mjs", runArgs: ["--poll-ms", "3000"], liveArmedKey: "UNIV4_FLUID_LIVE_ARMED", gasAsset: "ETH" }),
  botSpec({ id: "oracle_rebase_bot", label: "Oracle-lag, rebase and Pendle bot", entry: "oracle_rebase_bot/oracle_rebase_runner.mjs", runArgs: ["--poll-ms", "3000"], liveArmedKey: "ORACLE_REBASE_LIVE_ARMED", gasAsset: "ETH" }),
  botSpec({ id: "pga_gas_optimizer", label: "PGA gas-auction calibrator", entry: "pga_gas_optimizer/pga_runner.mjs", runArgs: ["--poll-ms", "1000"], liveArmedKey: "PGA_LIVE_ARMED", statusFile: "fee_advisory.json", gasAsset: "HYPE" }),
  botSpec({ id: "sol_jito_bot", label: "Solana Jito flash-liq and LST scanner", entry: "sol_jito_bot/sol_jito_runner.mjs", runArgs: ["--poll-ms", "1000"], liveArmedKey: "SOL_JITO_LIVE_ARMED", hostProfile: "solana", gasAsset: "SOL" }),
  botSpec({ id: "stablecoin_depeg_bot", label: "Stablecoin depeg, StableSwap-NG and PSM scanner", entry: "stablecoin_depeg_bot/depeg_runner.mjs", runArgs: ["--poll-ms", "3000"], liveArmedKey: "STABLE_DEPEG_LIVE_ARMED", gasAsset: "ETH" }),
  botSpec({ id: "hypercore_evm_arb", label: "HyperEVM <-> HyperCore precompile and cross-pool lag arb radar", entry: "hypercore_evm_arb/hypercore_arb_runner.mjs", runArgs: ["--poll-ms", "1000"], liveArmedKey: "HYPERCORE_ARB_LIVE_ARMED", gasAsset: "HYPE" }),
  botSpec({ id: "meme_jito_bot", label: "Solana meme-launch Jito shadow bot (shadow only)", entry: "meme_jito_bot/meme_jito_runner.mjs", runArgs: ["--poll-ms", "1000"], liveArmedKey: "MEME_JITO_LIVE_ARMED", hostProfile: "solana", statusFile: null, gasAsset: "SOL" }),
]);

const ARMED_KEY_RE = /(?:^|_)ARMED$/i;
const EXTRA_ARMED_KEYS = [FLEET_ARM_ENV, "APEX_JITO_LIVE_ARMED", "APEX_FELIX_LIVE_ARMED", "APEX_DEPLOY_ARMED"];
const ALL_ARMED_KEYS = Object.freeze([...new Set([...FLEET.map((b) => b.liveArmedKey), ...EXTRA_ARMED_KEYS])]);

// ------------------------------------------------------------------------------------------------------------------
// Environment hardening
// ------------------------------------------------------------------------------------------------------------------
/** The fleet-wide arming flag is armed only by exactly "1" (any other non-empty, non-"0" value is flagged, ignored). */
export function fleetArmedFromEnv(env = process.env) {
  let raw;
  for (const [k, v] of Object.entries(env ?? {})) if (k.toUpperCase() === FLEET_ARM_ENV) raw = v;
  const armed = raw === "1";
  const note = raw === undefined || raw === "" || raw === "0" || armed ? null : "NON_BINARY_VALUE_IGNORED";
  return { armed, note };
}

/**
 * The environment one child receives. Every `*_ARMED` key from the parent is stripped; every known fleet key (plus any
 * the parent had) is set to "0". The bot's own key becomes "1" only when the fleet flag is armed, the bot opted in
 * (`allowLive === true`) and the parent's value for that key is exactly "1" in every spelling it appears.
 */
export function buildChildEnv(parentEnv, spec, { fleetLiveArmed = false } = {}) {
  const env = {};
  const seen = new Map();
  for (const [k, v] of Object.entries(parentEnv ?? {})) {
    if (v === undefined || v === null) continue;
    if (ARMED_KEY_RE.test(k)) {
      const up = k.toUpperCase();
      if (!seen.has(up)) seen.set(up, new Set());
      seen.get(up).add(String(v));
    } else env[k] = String(v);
  }
  const own = spec && spec.liveArmedKey ? String(spec.liveArmedKey).toUpperCase() : null;
  for (const k of ALL_ARMED_KEYS) env[k] = "0";
  for (const k of seen.keys()) env[k] = "0";
  if (own) env[own] = "0";
  if (fleetLiveArmed === true && spec && spec.allowLive === true && own) {
    const values = seen.get(own);
    if (values && values.size === 1 && values.has("1")) env[own] = "1";
  }
  if (spec) {
    env.APEX_FLEET_SUPERVISED = "1";
    env.APEX_FLEET_BOT_ID = String(spec.id);
    if (spec.stateDir) {
      const stateKeys = ["APEX_FLEET_STATE_DIR", spec.stateDirEnv].filter(Boolean);
      for (const key of Object.keys(env)) {
        if (!stateKeys.includes(key.toUpperCase())) continue;
        if (env[key] && path.relative(spec.stateDir, path.resolve(spec.cwd ?? ".", env[key])) !== "") {
          throw new ConfigError(key + " conflicts with the supervisor state directory for " + spec.id);
        }
        delete env[key];
      }
      for (const key of stateKeys) env[key] = String(spec.stateDir);
    }
  }
  return env;
}

// ------------------------------------------------------------------------------------------------------------------
// Configuration
// ------------------------------------------------------------------------------------------------------------------
export const DEFAULTS = Object.freeze({
  tickMs: 500,
  gracefulStopMs: 10_000,
  crashWindowMs: 300_000,
  maxCrashesInWindow: 5,
  backoffBaseMs: 1_000,
  backoffMaxMs: 60_000,
  stableRunMs: 60_000,
  heartbeatStaleMs: 120_000,
  heartbeatGraceMs: 60_000,
  statusIntervalMs: 5_000,
  eventsMaxBytes: 5 * 1024 * 1024,
  eventsKeep: 3,
  onceTimeoutMs: 120_000,
});

const LIMITS = Object.freeze({
  tickMs: [10, 10_000],
  gracefulStopMs: [50, 120_000],
  crashWindowMs: [100, 3_600_000],
  maxCrashesInWindow: [2, 100],
  backoffBaseMs: [10, 600_000],
  backoffMaxMs: [10, 3_600_000],
  stableRunMs: [100, 3_600_000],
  heartbeatStaleMs: [100, 3_600_000],
  heartbeatGraceMs: [0, 3_600_000],
  statusIntervalMs: [10, 300_000],
  eventsMaxBytes: [512, 256 * 1024 * 1024],
  eventsKeep: [1, 20],
  onceTimeoutMs: [100, 3_600_000],
});

const BOT_ID_RE = /^[a-z0-9_]{1,48}$/;
const ARG_RE = /^[A-Za-z0-9_.,:=@%+/\\-]{1,200}$/;
const BOT_OVERRIDE_KEYS = ["enabled", "allowLive", "runArgs", "onceArgs", "heartbeatStaleMs"];
const MAX_CONFIG_BYTES = 64 * 1024;

function intInRange(name, value, [lo, hi]) {
  if (!Number.isInteger(value) || value < lo || value > hi) {
    throw new ConfigError(`${name} must be an integer in [${lo}, ${hi}] (got ${scrubSecrets(String(value))})`);
  }
  return value;
}

function resolveTunables(overrides) {
  const t = { ...DEFAULTS };
  for (const [k, v] of Object.entries(overrides ?? {})) {
    if (!Object.hasOwn(DEFAULTS, k)) throw new ConfigError(`unknown tunable: ${scrubSecrets(k)}`);
    t[k] = v;
  }
  for (const k of Object.keys(DEFAULTS)) intInRange(k, t[k], LIMITS[k]);
  if (t.backoffBaseMs > t.backoffMaxMs) throw new ConfigError("backoffBaseMs must not exceed backoffMaxMs");
  return Object.freeze(t);
}

function argList(name, value) {
  if (!Array.isArray(value) || value.length > 16 || !value.every((a) => typeof a === "string" && ARG_RE.test(a))) {
    throw new ConfigError(`${name} must be an array of at most 16 plain argument strings`);
  }
  return value;
}

function within(base, target) {
  const rel = path.relative(base, target);
  return rel !== "" && !rel.startsWith("..") && !path.isAbsolute(rel);
}

function isFile(file) {
  try {
    return fs.statSync(file).isFile();
  } catch {
    return false;
  }
}

const STATE_DIR_ENV = Object.freeze({
  sui_mev_bot: "SUI_MEV_STATE_DIR",
  keepers_evm: "KEEPER_STATE_DIR",
  evm_hidden_edges_bot: "HIDDEN_EDGES_STATE_DIR",
  univ4_fluid_bot: "UNIV4_FLUID_STATE_DIR",
  oracle_rebase_bot: "ORACLE_REBASE_STATE_DIR",
  pga_gas_optimizer: "PGA_STATE_DIR",
  sol_jito_bot: "SOL_JITO_STATE_DIR",
  stablecoin_depeg_bot: "STABLE_DEPEG_STATE_DIR",
  hypercore_evm_arb: "HYPERCORE_ARB_STATE_DIR",
});

function resolveBot(spec, override, { root, stateRoot, only, tunables }) {
  if (!spec || typeof spec.id !== "string" || !BOT_ID_RE.test(spec.id)) throw new ConfigError(`invalid bot id: ${scrubSecrets(String(spec && spec.id))}`);
  const ov = override ?? {};
  for (const k of Object.keys(ov)) if (!BOT_OVERRIDE_KEYS.includes(k)) throw new ConfigError(`bot ${spec.id}: unsupported override "${scrubSecrets(k)}"`);
  for (const k of ["enabled", "allowLive"]) if (ov[k] !== undefined && typeof ov[k] !== "boolean") throw new ConfigError(`bot ${spec.id}: ${k} must be a boolean`);
  const enabled = (ov.enabled ?? spec.enabled ?? true) === true && (only ? only.has(spec.id) : true);

  const stateDir = path.join(stateRoot, spec.stateDir ?? spec.id);
  if (!within(stateRoot, stateDir)) throw new ConfigError(`bot ${spec.id}: stateDir escapes the state root`);
  if (spec.statusFile && /[\\/]/.test(spec.statusFile)) throw new ConfigError(`bot ${spec.id}: statusFile must be a plain file name`);

  let command;
  let runArgv;
  let onceArgv;
  let entry = null;
  let deployed;
  let reason = null;
  if (spec.command) {
    command = spec.command;
    runArgv = [...(spec.args ?? [])];
    onceArgv = [...(spec.onceArgs ?? spec.args ?? [])];
    deployed = spec.deployed !== false;
  } else {
    const abs = path.resolve(root, spec.entry);
    if (!within(root, abs)) throw new ConfigError(`bot ${spec.id}: entry escapes the repository root`);
    entry = path.relative(root, abs).split(path.sep).join("/");
    command = process.execPath;
    runArgv = [abs, ...argList(`${spec.id}.runArgs`, ov.runArgs ?? spec.runArgs)];
    onceArgv = [abs, ...argList(`${spec.id}.onceArgs`, ov.onceArgs ?? spec.onceArgs)];
    deployed = isFile(abs);
    if (!deployed) reason = "ENTRY_NOT_FOUND";
  }
  if (enabled && deployed) {
    if (spec.id === "mev_bot" && !spec.command && path.relative(path.join(root, "state", "paper", "mev_bot"), stateDir) !== "") {
      throw new ConfigError("mev_bot requires its fixed keeper state directory");
    }
    for (const argv of [runArgv, onceArgv]) {
      for (let i = spec.command ? 0 : 1; i < argv.length; i++) {
        const arg = argv[i];
        if (arg === "--state-dir" || arg.startsWith("--state-dir=") || (spec.id === "pga_gas_optimizer" && arg.startsWith("--out-dir"))) {
          throw new ConfigError(spec.id + ": child state-directory arguments conflict with supervisor ownership");
        }
      }
    }
  }
  const heartbeatStaleMs = intInRange(`${spec.id}.heartbeatStaleMs`, ov.heartbeatStaleMs ?? spec.heartbeatStaleMs ?? tunables.heartbeatStaleMs, LIMITS.heartbeatStaleMs);
  return Object.freeze({
    id: spec.id,
    label: String(spec.label ?? spec.id),
    hostProfile: String(spec.hostProfile ?? "tokyo"),
    gasAsset: String(spec.gasAsset ?? "ETH").toUpperCase(),
    enabled,
    deployed,
    reason,
    entry,
    command,
    runArgv: Object.freeze(runArgv),
    onceArgv: Object.freeze(onceArgv),
    cwd: root,
    stateDirName: spec.stateDir ?? spec.id,
    stateDir,
    stateDirEnv: STATE_DIR_ENV[spec.id],
    haltFile: path.join(stateDir, "HALT"),
    statusPath: spec.statusFile ? path.join(stateDir, spec.statusFile) : null,
    liveArmedKey: spec.liveArmedKey ? String(spec.liveArmedKey).toUpperCase() : null,
    allowLive: ov.allowLive === true,
    heartbeatStaleMs,
  });
}

/**
 * Validate and resolve a configuration. `input`: { root, stateRoot, paths, tunables, bots: {id: override}, only, profile, gasFloors, fleet }.
 * `fleet` (a replacement bot table with explicit `command` / `args`) is for programmatic use and tests; the --config
 * file can only set `tunables` and per-bot `enabled` / `allowLive` / `runArgs` / `onceArgs` / `heartbeatStaleMs`,
 * never a command, so a config file cannot make the supervisor run anything but the repository's own entry points.
 */
export function resolveConfig(input = {}) {
  const root = path.resolve(input.root ?? DEFAULT_ROOT);
  const stateRoot = path.resolve(input.stateRoot ?? path.join(root, "state", "paper"));
  const tunables = resolveTunables(input.tunables);
  const table = input.fleet ?? FLEET;
  const ids = new Set(table.map((b) => b.id));
  if (ids.size !== table.length) throw new ConfigError("duplicate bot id in fleet table");
  const overrides = input.bots ?? {};
  for (const id of Object.keys(overrides)) if (!ids.has(id)) throw new ConfigError(`config names an unknown bot: ${scrubSecrets(id)}`);
  let profile = null;
  let profileOnly = null;
  if (input.profile) {
    const key = String(input.profile).trim().toLowerCase();
    if (!Object.hasOwn(VPS_PROFILES, key)) {
      throw new ConfigError(`unknown profile: ${scrubSecrets(key)} (expected one of: ${Object.keys(VPS_PROFILES).join(", ")})`);
    }
    profile = key;
    profileOnly = new Set(VPS_PROFILES[key].filter((id) => ids.has(id)));
  }
  const explicitOnly = input.only ? new Set(input.only) : null;
  if (explicitOnly) for (const id of explicitOnly) if (!ids.has(id)) throw new ConfigError(`--only names an unknown bot: ${scrubSecrets(String(id))}`);
  let only = explicitOnly;
  if (profileOnly && explicitOnly) only = new Set([...explicitOnly].filter((id) => profileOnly.has(id)));
  else if (profileOnly) only = profileOnly;
  const bots = table.map((spec) => resolveBot(spec, Object.hasOwn(overrides, spec.id) ? overrides[spec.id] : undefined, { root, stateRoot, only, tunables }));
  if (profileOnly && explicitOnly && !bots.some((bot) => bot.enabled && bot.deployed)) {
    throw new ConfigError("--profile and --only select no enabled, deployed bots");
  }
  const paths = {
    status: path.join(stateRoot, "fleet_supervisor_status.json"),
    events: path.join(stateRoot, "fleet_supervisor_events.jsonl"),
    globalHalt: path.join(stateRoot, "GLOBAL_HALT"),
    releaseDir: path.join(stateRoot, "fleet_release"),
    quarantineDir: path.join(stateRoot, "fleet_quarantine"),
    lock: path.join(stateRoot, "fleet_supervisor.lock"),
    gasBalances: path.join(stateRoot, "gas_balances.json"),
    ...(input.paths ?? {}),
  };
  return Object.freeze({
    root,
    stateRoot,
    profile,
    gasFloors: input.gasFloors ? Object.freeze({ ...input.gasFloors }) : null,
    tunables,
    bots: Object.freeze(bots),
    paths: Object.freeze(paths),
  });
}

/** Read and validate a --config JSON file (tunables + per-bot overrides only). */
export function loadConfigFile(file) {
  let st;
  try {
    st = fs.statSync(file);
  } catch (e) {
    throw new ConfigError(`cannot read config file: ${scrubSecrets(String(e && e.code))}`);
  }
  if (!st.isFile() || st.size > MAX_CONFIG_BYTES) throw new ConfigError("config file must be a regular file of at most 64 KiB");
  let parsed;
  try {
    parsed = JSON.parse(fs.readFileSync(file, "utf8"));
  } catch {
    throw new ConfigError("config file is not valid JSON");
  }
  if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) throw new ConfigError("config file must be a JSON object");
  for (const k of Object.keys(parsed)) if (k !== "tunables" && k !== "bots") throw new ConfigError(`unsupported config key: ${scrubSecrets(k)}`);
  for (const k of ["tunables", "bots"]) {
    if (parsed[k] !== undefined && (parsed[k] === null || typeof parsed[k] !== "object" || Array.isArray(parsed[k]))) throw new ConfigError(`${k} must be an object`);
  }
  return parsed;
}

// ------------------------------------------------------------------------------------------------------------------
// Heartbeat (deadman) reader. Bots stamp liveness differently (heartbeat_ms, asOfUtc, or just the file being
// rewritten, as the PGA advisory is), so: a recognised JSON stamp wins, else the file's mtime.
// ------------------------------------------------------------------------------------------------------------------
const MAX_STATUS_BYTES = 1024 * 1024;

function stampFromJson(obj) {
  if (obj === null || typeof obj !== "object") return null;
  for (const key of ["heartbeat_ms", "heartbeatMs", "updated_ms", "ts_ms"]) {
    const v = obj[key];
    if (Number.isInteger(v) && v > 1e12 && v < 1e14) return { ts: v, source: key };
  }
  for (const key of ["asOfUtc", "updatedUtc"]) {
    const v = obj[key];
    if (typeof v === "string" && /(?:Z|[+-]\d{2}:?\d{2})$/.test(v)) {
      const ms = Date.parse(v);
      if (Number.isFinite(ms) && ms > 1e12) return { ts: ms, source: key };
    }
  }
  return null;
}

export function readHeartbeat(file, now, { futureToleranceMs = 5_000 } = {}) {
  let st;
  try {
    st = fs.statSync(file);
  } catch (e) {
    return { ok: false, reason: e && e.code === "ENOENT" ? "MISSING" : `UNREADABLE_${(e && e.code) || "EIO"}`, ts_ms: null, age_ms: null, source: null };
  }
  if (!st.isFile()) return { ok: false, reason: "NOT_A_FILE", ts_ms: null, age_ms: null, source: null };
  let stamp = null;
  if (st.size <= MAX_STATUS_BYTES) {
    try {
      stamp = stampFromJson(JSON.parse(fs.readFileSync(file, "utf8")));
    } catch {
      stamp = null; // liveness only: unparsable content falls back to the file's mtime
    }
  }
  const ts = stamp ? stamp.ts : Math.floor(st.mtimeMs);
  const source = stamp ? stamp.source : "mtime";
  const age = now - ts;
  if (age < -futureToleranceMs) return { ok: false, reason: "FUTURE_DATED", ts_ms: ts, age_ms: age, source };
  return { ok: true, reason: null, ts_ms: ts, age_ms: Math.max(0, age), source };
}

// ------------------------------------------------------------------------------------------------------------------
// Supervisor
// ------------------------------------------------------------------------------------------------------------------
const LIVE_STATES = new Set(["PENDING", "STARTING", "RUNNING", "BACKOFF", "STOPPING"]);
const ONCE_TERMINAL = new Set(["DISABLED", "NOT_DEPLOYED", "COMPLETED", "FAILED", "BOT_HALTED", "GLOBAL_HALTED", "QUARANTINED", "STOPPED"]);

class BotRuntime {
  constructor(spec) {
    this.spec = spec;
    this.state = !spec.enabled ? "DISABLED" : !spec.deployed ? "NOT_DEPLOYED" : "PENDING";
    this.child = null;
    this.pid = null;
    this.gen = 0;
    this.handledGen = 0;
    this.startedMs = null;
    this.nextStartMs = 0;
    this.backoffMs = 0;
    this.crashTimes = [];
    this.consecutiveFailures = 0;
    this.totalStarts = 0;
    this.totalFailures = 0;
    this.lastExit = null;
    this.quarantinedSinceMs = null;
    this.stopReason = null;
    this.stopRequestedMs = null;
    this.killTimer = null;
    this.forceKilled = false;
    this.exitWaiters = [];
    this.tail = [];
    this.heartbeat = null;
    this.lastHbCheckMs = 0;
    this.liveEffective = "0";
    this.gasWatchdog = evaluateGasFloor(spec, null, { liveArmed: false });
  }

  alive() {
    return this.child !== null && this.child.exitCode === null && this.child.signalCode === null;
  }
}

function delay(ms) {
  let timer;
  const promise = new Promise((resolve) => {
    timer = setTimeout(resolve, ms);
  });
  return { promise, cancel: () => clearTimeout(timer) };
}

function bootMs() {
  return Math.round((Date.now() - os.uptime() * 1000) / 1000) * 1000;
}

function pidAlive(pid) {
  if (!Number.isInteger(pid) || pid <= 0) return false;
  try {
    process.kill(pid, 0);
    return true;
  } catch (e) {
    return e?.code !== "ESRCH";
  }
}

export class FleetSupervisor {
  /**
   * @param {object} o
   * @param {object} o.cfg       result of resolveConfig()
   * @param {object} [o.env]     the operator's environment (children get a hardened copy)
   * @param {Function} [o.clock] ms wall clock
   * @param {Function} [o.echo]  receives every event as one JSON line (stdout under systemd -> journald)
   * @param {boolean} [o.lock]   single-instance lock (default true)
   * @param {Function} [o.probe] existence probe, fail-closed (injectable for tests)
   */
  constructor({
    cfg,
    env = process.env,
    clock = Date.now,
    echo = null,
    lock = true,
    probe = probeFile,
    gasFloors = null,
    gasBalances = null,
    gasFloorHaltOnBreach = false,
    metricsFile = null,
  } = {}) {
    this.cfg = cfg;
    this.t = cfg.tunables;
    this.paths = cfg.paths;
    this.env = env;
    this.clock = clock;
    this.echo = echo;
    this.useLock = lock;
    this.lockHeld = false;
    this.probe = probe;
    this.gasFloors = gasFloors ?? cfg.gasFloors ?? null;
    this.gasBalances = gasBalances;
    this.gasFloorHaltOnBreach = Boolean(gasFloorHaltOnBreach);
    this.metricsFile = metricsFile ? path.resolve(metricsFile) : null;
    const arm = fleetArmedFromEnv(env);
    this.fleetLiveArmed = arm.armed;
    this.fleetArmNote = arm.note;
    this.mode = "run";
    this.state = "INIT";
    this.startedMs = null;
    this.haltSinceMs = null;
    this.haltNote = null;
    this.haltError = null;
    this.globalHaltWriteFailed = false;
    this.pendingGlobalHalt = null;
    this.timer = null;
    this.seq = 0;
    this.recent = [];
    this.dirty = true;
    this.lastStatusMs = 0;
    this.eventWriteErrors = 0;
    this.statusWriteErrors = 0;
    this.shuttingDown = null;
    this.finished = false;
    this.onceResolve = null;
    this.log = new JsonlLog(this.paths.events, this.t.eventsMaxBytes, this.t.eventsKeep);
    this.bots = new Map();
    for (const spec of cfg.bots) {
      const bot = new BotRuntime(spec);
      if (spec.enabled && spec.deployed) bot.liveEffective = buildChildEnv(env, spec, { fleetLiveArmed: this.fleetLiveArmed })[spec.liveArmedKey] ?? "0";
      bot.gasWatchdog = evaluateGasFloor(spec, null, { liveArmed: false, floors: this.gasFloors });
      this.bots.set(spec.id, bot);
    }
  }

  // ---- events and status ------------------------------------------------------------------------------------------
  emit(type, fields = {}) {
    const ev = scrubDeep({ schema: EVENT_SCHEMA, ts_ms: this.clock(), seq: ++this.seq, type, ...fields });
    this.recent.push({ ts_ms: ev.ts_ms, type, bot: ev.bot ?? null });
    if (this.recent.length > 12) this.recent.shift();
    const line = JSON.stringify(ev);
    try {
      this.log.append(line);
    } catch {
      this.eventWriteErrors++;
    }
    if (this.echo) {
      try {
        this.echo(`${line}\n`);
      } catch {
        /* a broken stdout must not stop supervision */
      }
    }
    this.dirty = true;
  }

  rel(file) {
    return path.relative(this.cfg.root, file).split(path.sep).join("/");
  }

  hasGasTelemetrySource() {
    if (this.gasBalances && typeof this.gasBalances === "object" && Object.keys(this.gasBalances).length > 0) {
      return true;
    }
    if (this.paths.gasBalances) {
      try {
        if (fs.statSync(this.paths.gasBalances).isFile()) return true;
      } catch {
        /* optional gas_balances.json absent */
      }
    }
    for (const b of this.bots.values()) {
      const st = b.gasWatchdog && b.gasWatchdog.status;
      if (st === "OK" || st === "GAS_FLOOR_BREACHED" || st === "INVALID_TELEMETRY_FAIL_CLOSED") {
        return true;
      }
    }
    return false;
  }

  snapshot(now = this.clock()) {
    const counts = {};
    const bots = {};
    const breachedBots = [];
    const missingTelemetryBots = [];
    for (const [id, b] of this.bots) {
      counts[b.state] = (counts[b.state] ?? 0) + 1;
      const crashes = b.crashTimes.filter((ts) => now - ts <= this.t.crashWindowMs).length;
      if (b.gasWatchdog) {
        if (b.gasWatchdog.status === "MISSING_TELEMETRY_FAIL_CLOSED") missingTelemetryBots.push(id);
        if (b.gasWatchdog.breached) breachedBots.push(id);
      }
      bots[id] = {
        state: b.state,
        enabled: b.spec.enabled,
        deployed: b.spec.deployed,
        not_deployed_reason: b.spec.reason,
        host_profile: b.spec.hostProfile,
        gas_asset: b.spec.gasAsset,
        gas_watchdog: b.gasWatchdog,
        pid: b.pid,
        started_ms: b.startedMs,
        uptime_ms: b.startedMs !== null && b.alive() ? now - b.startedMs : null,
        total_starts: b.totalStarts,
        total_failures: b.totalFailures,
        consecutive_failures: b.consecutiveFailures,
        crashes_in_window: crashes,
        backoff_ms: b.backoffMs,
        next_start_ms: b.state === "BACKOFF" ? b.nextStartMs : null,
        quarantined_since_ms: b.quarantinedSinceMs,
        last_exit: b.lastExit,
        heartbeat: b.heartbeat,
        live_armed_key: b.spec.liveArmedKey,
        live_armed_effective: b.liveEffective,
        halt_file: this.rel(b.spec.haltFile),
        status_file: b.spec.statusPath ? this.rel(b.spec.statusPath) : null,
        output_tail: b.tail.slice(-3),
      };
    }
    const floors = {};
    for (const asset of Object.keys(GAS_FLOOR_SPECS)) {
      const f = resolveGasFloorSpec(asset, this.gasFloors);
      floors[asset] = { min_balance: f.minBalance, min_base_units: f.minBaseUnits.toString(), decimals: f.decimals };
    }
    const telemetryPresent = this.hasGasTelemetrySource();
    return scrubDeep({
      schema: STATUS_SCHEMA,
      version: SUPERVISOR_VERSION,
      clock: "pc_ms",
      supervisor: {
        pid: process.pid,
        mode: this.mode,
        state: this.state,
        profile: this.cfg.profile ?? null,
        started_ms: this.startedMs,
        heartbeat_ms: now,
        fleet_live_armed: this.fleetLiveArmed,
        fleet_arm_note: this.fleetArmNote,
        node: process.version,
      },
      global_halt: {
        path: this.rel(this.paths.globalHalt),
        present: this.state === "GLOBAL_HALTED",
        since_ms: this.haltSinceMs,
        note: this.haltNote,
        error: this.haltError,
      },
      gas_watchdog: {
        ok: breachedBots.length === 0,
        advisory: !telemetryPresent && !this.fleetLiveArmed,
        mode: telemetryPresent || this.fleetLiveArmed ? "enforcing" : "advisory",
        telemetry_present: telemetryPresent,
        breached_bots: breachedBots.sort(),
        missing_telemetry_bots: missingTelemetryBots.sort(),
        floors,
      },
      summary: counts,
      bots,
      recent_events: this.recent,
      event_write_errors: this.eventWriteErrors,
      status_write_errors: this.statusWriteErrors,
    });
  }

  writeStatus(now = this.clock()) {
    try {
      const snap = this.snapshot(now);
      atomicWriteFileSync(this.paths.status, `${JSON.stringify(snap, null, 2)}\n`);
      if (this.metricsFile) {
        try {
          atomicWriteFileSync(this.metricsFile, formatPrometheusMetrics(snap));
        } catch {
          this.statusWriteErrors++;
        }
      }
      this.lastStatusMs = now;
      this.dirty = false;
    } catch {
      this.statusWriteErrors++;
    }
  }

  maintainStatus(now) {
    if (this.dirty || now - this.lastStatusMs >= this.t.statusIntervalMs) this.writeStatus(now);
  }

  // ---- single-instance lock --------------------------------------------------------------------------------------
  acquireLock() {
    if (!this.useLock || this.lockHeld) return;
    const file = this.paths.lock;
    const body = JSON.stringify({ pid: process.pid, boot_ms: bootMs(), started_ms: this.clock(), nonce: randomBytes(16).toString("hex") });
    const claim = () => writeFileExclusiveSync(file, body, { requireLink: true }) === "WROTE";
    try {
      fs.mkdirSync(path.dirname(file), { recursive: true });
      const recovery = file + ".recovery";
      fs.mkdirSync(recovery);
      try {
        if (!claim()) {
          let held;
          try {
            const stat = fs.statSync(file);
            if (!stat.isFile() || stat.size > 512) throw new LockError("supervisor lock has an invalid file type or size");
            held = JSON.parse(fs.readFileSync(file, "utf8"));
          } catch (e) {
            if (!(e instanceof SyntaxError) && e.code !== "ENOENT") throw e;
          }
          const sameBoot = held && (!Number.isFinite(held.boot_ms) || Math.abs(held.boot_ms - bootMs()) <= 120_000);
          if (sameBoot && pidAlive(held.pid)) throw new LockError("another fleet supervisor is running (pid " + held.pid + ")");
          try {
            fs.unlinkSync(file);
          } catch (e) {
            if (e.code !== "ENOENT") throw e;
          }
          if (!claim()) throw new LockError("supervisor lock is contended");
        }
      } finally {
        fs.rmdirSync(recovery);
      }
    } catch (e) {
      if (e instanceof LockError) throw e;
      throw new LockError("cannot acquire the supervisor lock: " + (e.code || "EIO"));
    }
    this.lockHeld = true;
    this.lockBody = body;
  }

  releaseLock() {
    if (!this.lockHeld) return;
    this.lockHeld = false;
    try {
      if (readHead(this.paths.lock, 512) === this.lockBody) fs.unlinkSync(this.paths.lock);
    } catch {
      /* lock already gone */
    }
  }

  // ---- lifecycle -------------------------------------------------------------------------------------------------
  /** Begin supervising: take the lock, clear stale HALT markers, start ticking. */
  start(mode = "run") {
    if (this.state !== "INIT") throw new Error("supervisor already started");
    this.mode = mode;
    if (mode === "once") this.fleetLiveArmed = false;
    this.acquireLock();
    this.startedMs = this.clock();
    this.state = "RUNNING";
    try {
      fs.mkdirSync(this.cfg.stateRoot, { recursive: true });
    } catch {
      /* surfaced by the first status write */
    }
    this.emit("SUPERVISOR_START", {
      mode,
      version: SUPERVISOR_VERSION,
      fleet_live_armed: this.fleetLiveArmed,
      fleet_arm_note: this.fleetArmNote,
      bots: [...this.bots.keys()],
    });
    for (const b of this.bots.values()) {
      if (mode === "once") b.liveEffective = "0";
      if (b.spec.enabled && b.spec.deployed && this.safeProbe(this.quarantineMarker(b)).present) {
        b.state = "QUARANTINED";
        const saved = Number(readHead(this.quarantineMarker(b), 64).trim());
        b.quarantinedSinceMs = Number.isSafeInteger(saved) && saved > 0 ? saved : this.startedMs;
      }
      if (b.liveEffective === "1") this.emit("LIVE_ARMED_PASSTHROUGH", { bot: b.spec.id, key: b.spec.liveArmedKey });
    }
    if (!this.checkGlobalHalt().present) this.releaseOwnHaltMarkers();
    this.tick();
    if (!this.finished) this.timer = setInterval(() => this.tick(), this.t.tickMs);
    return this;
  }

  /** One supervision pass. Synchronous, never throws. */
  tick() {
    if (this.finished || this.state === "STOPPING" || this.state === "STOPPED" || this.state === "INIT") return;
    const now = this.clock();
    try {
      if (this.globalHaltWriteFailed) this.persistGlobalHalt();
      const halt = this.checkGlobalHalt();
      if (halt.present) {
        if (this.state !== "GLOBAL_HALTED") this.enterGlobalHalt(now, halt);
        else this.enforceGlobalHalt(now);
      } else if (this.state === "GLOBAL_HALTED" && this.anyChildAlive()) {
        this.enforceGlobalHalt(now); // GLOBAL_HALT was removed but a child is still dying: finish the stop first
      } else {
        if (this.state === "GLOBAL_HALTED") this.leaveGlobalHalt(now);
        for (const bot of this.bots.values()) {
          try {
            this.tickBot(bot, now);
          } catch (e) {
            this.emit("TICK_ERROR", { bot: bot.spec.id, error: scrubSecrets(e && e.message) });
          }
        }
      }
      if (this.mode === "once") this.maybeFinishOnce();
    } catch (e) {
      this.emit("TICK_ERROR", { error: scrubSecrets(e && e.message) });
    }
    this.maintainStatus(now);
  }

  anyChildAlive() {
    for (const b of this.bots.values()) if (b.alive()) return true;
    return false;
  }

  /** Last-resort synchronous kill (process 'exit' hook and test cleanup). */
  killAllNow() {
    for (const b of this.bots.values()) {
      if (b.alive()) {
        try {
          b.child.kill("SIGKILL");
        } catch {
          /* already gone */
        }
      }
    }
  }

  async shutdown(reason = "SHUTDOWN") {
    if (this.shuttingDown) return this.shuttingDown;
    if (this.state === "STOPPED") return undefined;
    this.shuttingDown = (async () => {
      this.state = "STOPPING";
      if (this.timer) clearInterval(this.timer);
      this.timer = null;
      this.emit("SUPERVISOR_STOPPING", { reason });
      const waits = [];
      for (const b of this.bots.values()) {
        if (b.alive()) {
          this.requestStop(b, "SHUTDOWN");
          waits.push(new Promise((resolve) => b.exitWaiters.push(resolve)));
        }
      }
      const guard = delay(this.t.gracefulStopMs + 3_000);
      await Promise.race([Promise.all(waits), guard.promise]);
      guard.cancel();
      this.killAllNow();
      for (const b of this.bots.values()) if (LIVE_STATES.has(b.state)) b.state = "STOPPED";
      this.state = "STOPPED";
      this.emit("SUPERVISOR_STOPPED", { reason });
      this.writeStatus();
      this.releaseLock();
    })();
    return this.shuttingDown;
  }

  /** --once: every bot once in its one-shot mode; resolves { exitCode, bots } when all are terminal or halted. */
  runOnce() {
    const done = new Promise((resolve) => {
      this.onceResolve = resolve;
    });
    this.start("once");
    return done;
  }

  maybeFinishOnce() {
    if (!this.onceResolve || this.anyChildAlive()) return;
    for (const b of this.bots.values()) if (!ONCE_TERMINAL.has(b.state)) return;
    const resolve = this.onceResolve;
    this.onceResolve = null;
    const halted = this.state === "GLOBAL_HALTED";
    const bots = {};
    let failed = false;
    let ran = 0;
    for (const [id, b] of this.bots) {
      bots[id] = b.state;
      if (b.state === "COMPLETED") ran++;
      if (b.state === "FAILED" || b.state === "BOT_HALTED" || b.state === "QUARANTINED") failed = true;
    }
    const exitCode = halted ? EXIT.GLOBAL_HALT : failed || ran === 0 ? EXIT.FAILED : EXIT.OK;
    this.finished = true;
    if (this.timer) clearInterval(this.timer);
    this.timer = null;
    this.emit("ONCE_FINISHED", { exit_code: exitCode, bots });
    this.state = halted ? "GLOBAL_HALTED" : "STOPPED";
    this.writeStatus();
    this.releaseLock();
    resolve({ exitCode, bots });
  }

  // ---- GLOBAL_HALT -----------------------------------------------------------------------------------------------
  /** Fail-closed probe: a throwing probe counts as "present". */
  safeProbe(file) {
    try {
      const r = this.probe(file);
      return { present: Boolean(r.present), error: r.error ?? null };
    } catch (e) {
      return { present: true, error: String((e && e.code) || "PROBE_THROW") };
    }
  }

  checkGlobalHalt() {
    if (this.globalHaltWriteFailed) return { present: true, error: "GLOBAL_HALT_WRITE_FAILED" };
    const r = this.safeProbe(this.paths.globalHalt);
    return { present: r.present, error: r.error ? `GLOBAL_HALT_UNREADABLE:${r.error}` : null };
  }

  managedBots() {
    return [...this.bots.values()].filter((b) => b.spec.enabled);
  }

  haltText(now, reason, marker = HALT_MARKER) {
    return `${marker} ${new Date(now).toISOString()} pid=${process.pid} reason=${reason}\n`;
  }

  writeBotHalt(bot, now, reason, marker = HALT_MARKER) {
    try {
      const r = writeFileExclusiveSync(bot.spec.haltFile, this.haltText(now, reason, marker));
      this.emit(r === "WROTE" ? "BOT_HALT_WRITTEN" : "BOT_HALT_PRESERVED", { bot: bot.spec.id, marker });
    } catch (e) {
      this.emit("BOT_HALT_WRITE_FAILED", { bot: bot.spec.id, error: scrubSecrets((e && e.code) || "EIO") });
    }
  }

  enterGlobalHalt(now, halt) {
    if (this.state === "GLOBAL_HALTED") return;
    this.state = "GLOBAL_HALTED";
    this.haltSinceMs = now;
    this.haltError = halt.error;
    this.haltNote = halt.error ? null : scrubSecrets(readHead(this.paths.globalHalt, 200)).trim().slice(0, 200) || null;
    this.emit("GLOBAL_HALT_ENGAGED", { error: halt.error, note: this.haltNote });
    const reason = halt.error ? halt.error : "GLOBAL_HALT file present";
    for (const bot of this.managedBots()) this.writeBotHalt(bot, now, reason);
    for (const bot of this.managedBots()) this.haltBot(bot, now);
  }

  haltBot(bot, now) {
    if (bot.alive()) {
      this.requestStop(bot, "GLOBAL_HALT", now);
      return;
    }
    if (["PENDING", "STARTING", "RUNNING", "BACKOFF", "STOPPING"].includes(bot.state)) {
      bot.state = "GLOBAL_HALTED";
      bot.nextStartMs = 0;
    }
  }

  enforceGlobalHalt(now) {
    for (const bot of this.managedBots()) {
      if (!this.safeProbe(bot.spec.haltFile).present) this.writeBotHalt(bot, now, "GLOBAL_HALT re-asserted");
      if (bot.alive() && bot.state !== "STOPPING") this.requestStop(bot, "GLOBAL_HALT", now);
    }
  }

  leaveGlobalHalt(now) {
    if (this.checkGlobalHalt().present) return;
    this.state = "RUNNING";
    this.haltSinceMs = null;
    this.haltNote = null;
    this.haltError = null;
    this.releaseOwnHaltMarkers();
    for (const bot of this.bots.values()) {
      if (bot.state === "GLOBAL_HALTED") {
        bot.state = "PENDING";
        bot.consecutiveFailures = 0;
        bot.crashTimes = [];
        bot.backoffMs = 0;
        bot.nextStartMs = now;
      }
    }
    this.emit("GLOBAL_HALT_CLEARED", {});
  }

  /** Remove only the HALT files this supervisor wrote (they start with HALT_MARKER). */
  releaseOwnHaltMarkers() {
    if (this.checkGlobalHalt().present) return;
    for (const bot of this.managedBots()) {
      if (!readHead(bot.spec.haltFile, 64).startsWith(HALT_MARKER)) continue;
      try {
        fs.unlinkSync(bot.spec.haltFile);
        this.emit("HALT_MARKER_RELEASED", { bot: bot.spec.id });
      } catch (e) {
        this.emit("HALT_MARKER_RELEASE_FAILED", { bot: bot.spec.id, error: scrubSecrets((e && e.code) || "EIO") });
      }
    }
  }

  /** Trigger a unified kill switch across all managed bots (writes GLOBAL_HALT + per-bot HALT markers + SIGTERM). */
  triggerGlobalHalt(reason = "SIGNAL_KILLSWITCH") {
    const now = this.clock();
    const safeReason = scrubSecrets(String(reason || "SIGNAL_KILLSWITCH")).slice(0, 160);
    this.pendingGlobalHalt = this.haltText(now, safeReason);
    this.persistGlobalHalt();
    this.enterGlobalHalt(now, { present: true, error: this.globalHaltWriteFailed ? "GLOBAL_HALT_WRITE_FAILED" : null });
    this.writeStatus(now);
  }

  persistGlobalHalt() {
    try {
      const result = writeFileExclusiveSync(this.paths.globalHalt, this.pendingGlobalHalt, { requireLink: true });
      if (result === "EXISTS" && !fs.lstatSync(this.paths.globalHalt).isFile()) throw new Error("GLOBAL_HALT is not a file");
      if (process.platform !== "win32") {
        const directory = fs.openSync(path.dirname(this.paths.globalHalt), "r");
        try {
          fs.fsyncSync(directory);
        } finally {
          fs.closeSync(directory);
        }
      }
      this.globalHaltWriteFailed = false;
      this.pendingGlobalHalt = null;
      this.haltError = null;
    } catch (e) {
      this.globalHaltWriteFailed = true;
      this.emit("GLOBAL_HALT_WRITE_FAILED", { error: scrubSecrets((e && e.code) || "EIO") });
    }
  }

  /** Read optional per-bot gas balance telemetry (bot status file, shared gas_balances.json, or injected map). */
  readGasTelemetry(bot) {
    if (this.gasBalances && typeof this.gasBalances === "object") {
      if (Object.hasOwn(this.gasBalances, bot.spec.id)) {
        const entry = this.gasBalances[bot.spec.id];
        return entry && typeof entry === "object" ? entry : { gas_balance: entry };
      }
      if (Object.hasOwn(this.gasBalances, bot.spec.gasAsset)) {
        return { gas_balance: this.gasBalances[bot.spec.gasAsset] };
      }
    }
    if (bot.spec.statusPath) {
      try {
        const st = fs.statSync(bot.spec.statusPath);
        if (st.isFile() && st.size <= MAX_STATUS_BYTES) {
          const parsed = JSON.parse(fs.readFileSync(bot.spec.statusPath, "utf8"));
          // a status whose gas fields are all null holds no reading: fall through to the shared gas_balances.json
          if (
            parsed &&
            typeof parsed === "object" &&
            (hasGasReading(parsed.gas_balance) ||
              hasGasReading(parsed.native_balance) ||
              hasGasReading(parsed.wallet_gas_balance) ||
              GAS_BALANCE_KEYS.some((key) => Object.hasOwn(parsed, key) && hasGasReading(parsed[key])) ||
              hasGasReading(parsed.gas) ||
              hasGasReading(parsed.gas_balances))
          ) {
            return parsed;
          }
        }
      } catch {
        /* ignore unreadable/unparsable status for gas extraction */
      }
    }
    if (this.paths.gasBalances) {
      try {
        const st = fs.statSync(this.paths.gasBalances);
        if (st.isFile() && st.size <= MAX_STATUS_BYTES) {
          const parsed = JSON.parse(fs.readFileSync(this.paths.gasBalances, "utf8"));
          if (parsed && typeof parsed === "object") {
            if (Object.hasOwn(parsed, bot.spec.id)) {
              const entry = parsed[bot.spec.id];
              return entry && typeof entry === "object" ? entry : { gas_balance: entry };
            }
            if (Object.hasOwn(parsed, bot.spec.gasAsset)) {
              return { gas_balance: parsed[bot.spec.gasAsset] };
            }
          }
        }
      } catch {
        /* optional gas_balances.json absent or unreadable */
      }
    }
    return null;
  }

  /** Evaluate native gas floor for one bot; emit alerts and fail closed on real breach when armed or halt-on-breach is enabled. */
  checkGasFloor(bot, now) {
    const prevBreached = bot.gasWatchdog?.breached === true;
    const telemetry = this.readGasTelemetry(bot);
    const result = evaluateGasFloor(bot.spec, telemetry, {
      liveArmed: bot.liveEffective === "1",
      floors: this.gasFloors,
      now,
    });
    bot.gasWatchdog = result;
    const nowBreached = result.breached;
    if (nowBreached && !prevBreached) {
      this.emit("GAS_FLOOR_BREACHED", {
        bot: bot.spec.id,
        asset: result.asset,
        floor: result.floor,
        observed: result.observed,
        status: result.status,
      });
    } else if (!nowBreached && prevBreached) {
      this.emit("GAS_FLOOR_RECOVERED", {
        bot: bot.spec.id,
        asset: result.asset,
        floor: result.floor,
        observed: result.observed,
      });
    }
    const shouldHalt = nowBreached && (this.gasFloorHaltOnBreach || bot.liveEffective === "1");
    if (shouldHalt) {
      if (!this.safeProbe(bot.spec.haltFile).present) {
        this.writeBotHalt(bot, now, `GAS_FLOOR_BREACHED:${result.asset}:${result.status}`, GAS_FLOOR_HALT_MARKER);
      }
      if (bot.alive()) this.requestStop(bot, "GAS_FLOOR_BREACHED", now);
      else if (["PENDING", "BACKOFF"].includes(bot.state)) bot.state = "BOT_HALTED";
      return false;
    }
    return true;
  }

  // ---- per-bot supervision ---------------------------------------------------------------------------------------
  tickBot(bot, now) {
    if (this.state === "GLOBAL_HALTED") return;
    switch (bot.state) {
      case "DISABLED":
      case "NOT_DEPLOYED":
      case "COMPLETED":
      case "FAILED":
      case "STOPPED":
        return;
      case "GLOBAL_HALTED":
        bot.state = "PENDING";
        bot.nextStartMs = now;
        return;
      case "QUARANTINED":
        this.checkRelease(bot, now);
        return;
      case "BOT_HALTED":
        if (bot.gasWatchdog?.breached && !this.checkGasFloor(bot, now)) return;
        if (this.mode === "run" && !this.safeProbe(bot.spec.haltFile).present) {
          bot.state = "PENDING";
          bot.consecutiveFailures = 0;
          bot.crashTimes = [];
          bot.backoffMs = 0;
          bot.nextStartMs = now;
          this.emit("BOT_HALT_CLEARED", { bot: bot.spec.id });
        }
        return;
      case "STOPPING":
        return;
      case "RUNNING":
        this.watchRunning(bot, now);
        return;
      case "PENDING":
      case "BACKOFF":
        if (now >= bot.nextStartMs) this.trySpawn(bot, now);
        return;
      default:
        return;
    }
  }

  quarantineMarker(bot) {
    return path.join(this.paths.quarantineDir, bot.spec.id);
  }

  persistQuarantine(bot) {
    try {
      writeFileExclusiveSync(this.quarantineMarker(bot), String(bot.quarantinedSinceMs));
    } catch (e) {
      this.emit("QUARANTINE_WRITE_FAILED", { bot: bot.spec.id, error: scrubSecrets(e.code || "EIO") });
    }
  }

  checkRelease(bot, now) {
    this.persistQuarantine(bot);
    const marker = path.join(this.paths.releaseDir, bot.spec.id);
    const r = this.safeProbe(marker);
    if (!r.present || r.error) return;
    try {
      fs.unlinkSync(marker);
      fs.rmSync(this.quarantineMarker(bot), { force: true });
    } catch {
      return; // persistence could not be cleared: stay quarantined
    }
    bot.state = "PENDING";
    bot.quarantinedSinceMs = null;
    bot.consecutiveFailures = 0;
    bot.crashTimes = [];
    bot.backoffMs = 0;
    bot.nextStartMs = now;
    this.emit("QUARANTINE_RELEASED", { bot: bot.spec.id });
  }

  watchRunning(bot, now) {
    if (this.mode === "once") {
      if (now - bot.startedMs > this.t.onceTimeoutMs) {
        this.emit("ONCE_TIMEOUT", { bot: bot.spec.id, timeout_ms: this.t.onceTimeoutMs });
        this.requestStop(bot, "ONCE_TIMEOUT", now);
      }
      return;
    }
    if (!this.checkGasFloor(bot, now)) return;
    if (!bot.spec.statusPath) return;
    const interval = Math.max(this.t.tickMs, Math.min(5_000, Math.floor(bot.spec.heartbeatStaleMs / 4)));
    if (now - bot.startedMs < this.t.heartbeatGraceMs || now - bot.lastHbCheckMs < interval) return;
    bot.lastHbCheckMs = now;
    const hb = readHeartbeat(bot.spec.statusPath, now);
    bot.heartbeat = hb;
    if (!hb.ok || hb.age_ms > bot.spec.heartbeatStaleMs) {
      this.emit("DEADMAN_STALE", { bot: bot.spec.id, reason: hb.reason ?? "STALE", age_ms: hb.age_ms, limit_ms: bot.spec.heartbeatStaleMs });
      this.requestStop(bot, "DEADMAN_STALE", now);
    }
  }

  trySpawn(bot, now) {
    const halt = this.checkGlobalHalt(); // re-checked immediately before every spawn
    if (halt.present) {
      this.enterGlobalHalt(now, halt);
      return;
    }
    const env = buildChildEnv(this.env, bot.spec, { fleetLiveArmed: this.fleetLiveArmed });
    bot.liveEffective = env[bot.spec.liveArmedKey] ?? "0";
    if (this.mode !== "once" && !this.checkGasFloor(bot, now)) return;
    const ownHalt = this.safeProbe(bot.spec.haltFile);
    if (ownHalt.present) {
      if (bot.state !== "BOT_HALTED") {
        bot.state = "BOT_HALTED";
        this.emit("BOT_HALT_PRESENT", { bot: bot.spec.id, error: ownHalt.error });
      }
      return;
    }
    const argv = this.mode === "once" ? bot.spec.onceArgv : bot.spec.runArgv;
    const gen = ++bot.gen;
    let child;
    try {
      child = spawn(bot.spec.command, argv, { cwd: bot.spec.cwd, env, stdio: ["ignore", "pipe", "pipe"], windowsHide: true, shell: false });
    } catch (e) {
      bot.startedMs = now;
      this.onBotExit(bot, gen, { code: null, signal: null, error: e });
      return;
    }
    bot.child = child;
    bot.pid = child.pid ?? null;
    bot.startedMs = now;
    bot.stopReason = null;
    bot.stopRequestedMs = null;
    bot.forceKilled = false;
    bot.lastHbCheckMs = now;
    bot.heartbeat = null;
    bot.tail = [];
    bot.state = "RUNNING";
    bot.totalStarts++;
    child.once("error", (err) => {
      if (child.pid === undefined) this.onBotExit(bot, gen, { code: null, signal: null, error: err });
      else this.emit("BOT_CHILD_ERROR", { bot: bot.spec.id, error: scrubSecrets(err && err.message) });
    });
    child.once("exit", (code, signal) => this.onBotExit(bot, gen, { code, signal }));
    child.once("close", () => {
      // stdio fully drained: the scrubbed last lines of a failed run go to the event log
      if (bot.gen === gen && bot.tail.length > 0 && bot.lastExit && (bot.lastExit.code !== 0 || bot.lastExit.signal)) {
        this.emit("BOT_OUTPUT_TAIL", { bot: bot.spec.id, lines: bot.tail.slice(-3) });
      }
    });
    for (const stream of [child.stdout, child.stderr]) {
      if (!stream) continue;
      stream.setEncoding("utf8");
      let partial = "";
      stream.on("data", (chunk) => {
        partial = (partial + chunk).slice(-8192);
        const lines = partial.split(/\r?\n/);
        partial = lines.pop();
        for (const line of lines) if (line.trim()) this.pushTail(bot, line);
      });
      stream.on("error", () => {});
    }
    this.emit("BOT_STARTED", { bot: bot.spec.id, pid: bot.pid, mode: this.mode, live_armed_effective: bot.liveEffective, start_no: bot.totalStarts });
  }

  pushTail(bot, line) {
    bot.tail.push(scrubSecrets(line).slice(0, 200));
    if (bot.tail.length > 10) bot.tail.shift();
    this.dirty = true;
  }

  requestStop(bot, reason, now = this.clock()) {
    if (!bot.alive()) return false;
    if (bot.state === "STOPPING") return true;
    bot.stopReason = bot.stopReason ?? reason;
    bot.state = "STOPPING";
    bot.stopRequestedMs = now;
    this.emit("BOT_STOP_REQUESTED", { bot: bot.spec.id, pid: bot.pid, reason: bot.stopReason });
    try {
      bot.child.kill("SIGTERM");
    } catch {
      /* the force-kill timer is the backstop */
    }
    bot.killTimer = setTimeout(() => this.forceKill(bot), this.t.gracefulStopMs);
    bot.killTimer.unref?.();
    return true;
  }

  forceKill(bot) {
    if (!bot.alive() || bot.forceKilled) return;
    bot.forceKilled = true;
    this.emit("BOT_FORCE_KILLED", { bot: bot.spec.id, pid: bot.pid, after_ms: this.t.gracefulStopMs });
    try {
      bot.child.kill("SIGKILL");
    } catch {
      /* already gone */
    }
  }

  onBotExit(bot, gen, { code, signal, error }) {
    if (bot.handledGen >= gen) return;
    bot.handledGen = gen;
    const now = this.clock();
    if (bot.killTimer) clearTimeout(bot.killTimer);
    bot.killTimer = null;
    const runtimeMs = bot.startedMs === null ? 0 : now - bot.startedMs;
    const stopReason = bot.stopReason;
    const forced = bot.forceKilled;
    const dying = bot.child;
    if (dying) {
      // Let the pipes drain (a crashing bot's last lines are the diagnostic); a grandchild holding one open is cut off.
      const cut = setTimeout(() => {
        for (const s of [dying.stdout, dying.stderr]) {
          try {
            if (s) s.destroy();
          } catch {
            /* stream already closed */
          }
        }
      }, 2_000);
      cut.unref?.();
    }
    bot.child = null;
    bot.pid = null;
    bot.startedMs = null;
    bot.stopReason = null;
    bot.stopRequestedMs = null;
    bot.lastExit = {
      code: code ?? null,
      signal: signal ?? null,
      ts_ms: now,
      runtime_ms: runtimeMs,
      reason: stopReason ?? (error ? "SPAWN_ERROR" : "EXITED"),
      force_killed: forced,
      error: error ? scrubSecrets(error.code || error.message) : null,
    };
    this.emit("BOT_EXITED", { bot: bot.spec.id, ...bot.lastExit });
    const waiters = bot.exitWaiters.splice(0);
    for (const w of waiters) w();

    if (this.state === "GLOBAL_HALTED") {
      bot.state = "GLOBAL_HALTED";
      return;
    }
    if (this.state === "STOPPING" || this.state === "STOPPED" || stopReason === "SHUTDOWN") {
      bot.state = "STOPPED";
      return;
    }
    if (stopReason === "GAS_FLOOR_BREACHED") {
      bot.state = "BOT_HALTED";
      return;
    }
    if (stopReason === "GLOBAL_HALT") {
      bot.state = "PENDING"; // the halt was lifted while this child was dying: restart it fresh
      bot.nextStartMs = now;
      return;
    }
    if (this.mode === "once") {
      bot.state = code === 0 && !stopReason && !error ? "COMPLETED" : code === 3 && this.safeProbe(bot.spec.haltFile).present ? "BOT_HALTED" : "FAILED";
      return;
    }
    if (code === 3 && !stopReason && !error && this.safeProbe(bot.spec.haltFile).present) {
      bot.state = "BOT_HALTED"; // the bot's own HALT / breaker stop: not a crash, resumes when the owner deletes HALT
      this.emit("BOT_SELF_HALTED", { bot: bot.spec.id });
      return;
    }
    this.recordFailure(bot, now, runtimeMs);
  }

  recordFailure(bot, now, runtimeMs) {
    if (runtimeMs >= this.t.stableRunMs) bot.consecutiveFailures = 0;
    bot.consecutiveFailures++;
    bot.totalFailures++;
    bot.crashTimes.push(now);
    bot.crashTimes = bot.crashTimes.filter((ts) => now - ts <= this.t.crashWindowMs);
    if (bot.crashTimes.length >= this.t.maxCrashesInWindow) {
      bot.state = "QUARANTINED";
      bot.quarantinedSinceMs = now;
      this.persistQuarantine(bot);
      bot.nextStartMs = 0;
      this.emit("BOT_QUARANTINED", {
        bot: bot.spec.id,
        crashes_in_window: bot.crashTimes.length,
        window_ms: this.t.crashWindowMs,
        last_exit: bot.lastExit,
      });
      return;
    }
    bot.backoffMs = Math.min(this.t.backoffMaxMs, this.t.backoffBaseMs * 2 ** (bot.consecutiveFailures - 1));
    bot.nextStartMs = now + bot.backoffMs;
    bot.state = "BACKOFF";
    this.emit("BOT_BACKOFF", {
      bot: bot.spec.id,
      backoff_ms: bot.backoffMs,
      consecutive_failures: bot.consecutiveFailures,
      crashes_in_window: bot.crashTimes.length,
    });
  }
}

// ------------------------------------------------------------------------------------------------------------------
// Plan (--dry-run-plan): read-only, spawns nothing, writes nothing.
// ------------------------------------------------------------------------------------------------------------------
export function buildPlan(cfg, env = process.env) {
  const arm = fleetArmedFromEnv(env);
  const halt = probeFile(cfg.paths.globalHalt);
  const rel = (f) => path.relative(cfg.root, f).split(path.sep).join("/");
  const bots = cfg.bots.map((b) => {
    const childEnv = buildChildEnv(b.enabled && b.deployed ? env : {}, b, { fleetLiveArmed: arm.armed });
    const armedKeys = Object.keys(childEnv).filter((k) => ARMED_KEY_RE.test(k)).sort();
    const display = (argv) => [path.basename(b.command).replace(/\.exe$/i, ""), ...argv.map((a) => (path.isAbsolute(a) ? rel(a) : a))];
    const gasFloor = resolveGasFloorSpec(b.gasAsset, cfg.gasFloors);
    return {
      id: b.id,
      label: b.label,
      host_profile: b.hostProfile,
      gas_asset: gasFloor.asset,
      gas_floor: gasFloor.minBalance,
      enabled: b.enabled,
      deployed: b.deployed,
      plan: !b.enabled ? "DISABLED" : !b.deployed ? `NOT_DEPLOYED (${b.reason ?? "NO_RUNNER"})` : "SUPERVISE",
      entry: b.entry,
      run_command: display(b.runArgv),
      once_command: display(b.onceArgv),
      state_dir: rel(b.stateDir),
      halt_file: rel(b.haltFile),
      status_file: b.statusPath ? rel(b.statusPath) : null,
      deadman_stale_ms: b.statusPath ? b.heartbeatStaleMs : null,
      live_armed_key: b.liveArmedKey,
      allow_live: b.allowLive,
      live_armed_effective: b.liveArmedKey ? childEnv[b.liveArmedKey] ?? "0" : "0",
      armed_keys_forced_to_zero: armedKeys.filter((k) => childEnv[k] === "0"),
    };
  });
  return scrubDeep({
    schema: "apex.fleet_supervisor.plan.v1",
    version: SUPERVISOR_VERSION,
    mode: "DRY_RUN_PLAN",
    profile: cfg.profile ?? null,
    node: process.version,
    root: cfg.root,
    fleet_live_armed: arm.armed,
    fleet_arm_note: arm.note,
    global_halt: { path: rel(cfg.paths.globalHalt), present: halt.present, error: halt.error },
    paths: { status: rel(cfg.paths.status), events: rel(cfg.paths.events), release_dir: rel(cfg.paths.releaseDir), lock: rel(cfg.paths.lock) },
    tunables: cfg.tunables,
    summary: {
      bots: bots.length,
      supervised: bots.filter((b) => b.plan === "SUPERVISE").length,
      not_deployed: bots.filter((b) => b.plan.startsWith("NOT_DEPLOYED")).length,
      disabled: bots.filter((b) => b.plan === "DISABLED").length,
      live_armed_effective: bots.filter((b) => b.live_armed_effective === "1").length,
    },
    bots,
  });
}

// ------------------------------------------------------------------------------------------------------------------
// Prometheus /metrics text + JSON /health snapshot emitter (Wave 49 / S7-A, strictly loopback-only)
// ------------------------------------------------------------------------------------------------------------------
function promEscape(value) {
  return scrubSecrets(String(value ?? ""))
    .replace(/\\/g, "\\\\")
    .replace(/"/g, '\\"')
    .replace(/\n/g, "\\n");
}

function promNum(value, fallback = 0) {
  return typeof value === "number" && Number.isFinite(value) ? value : fallback;
}

/** Render a FleetSupervisor status snapshot in Prometheus text exposition format (version 0.0.4). Zero secrets. */
export function formatPrometheusMetrics(snapshot) {
  const snap = snapshot && typeof snapshot === "object" ? snapshot : {};
  const sup = snap.supervisor ?? {};
  const gh = snap.global_halt ?? {};
  const gw = snap.gas_watchdog ?? {};
  const bots = snap.bots && typeof snap.bots === "object" ? snap.bots : {};
  const summary = snap.summary && typeof snap.summary === "object" ? snap.summary : {};

  const lines = [
    "# HELP apex_fleet_supervisor_up 1 when the fleet supervisor is running, 0 when stopped or globally halted.",
    "# TYPE apex_fleet_supervisor_up gauge",
    `apex_fleet_supervisor_up{state="${promEscape(sup.state ?? "UNKNOWN")}",mode="${promEscape(sup.mode ?? "run")}"} ${sup.state === "RUNNING" ? 1 : 0}`,
    "# HELP apex_fleet_supervisor_global_halt 1 when GLOBAL_HALT is active across the fleet.",
    "# TYPE apex_fleet_supervisor_global_halt gauge",
    `apex_fleet_supervisor_global_halt ${gh.present ? 1 : 0}`,
    "# HELP apex_fleet_supervisor_live_armed 1 when APEX_FLEET_LIVE_ARMED=1 on the supervisor.",
    "# TYPE apex_fleet_supervisor_live_armed gauge",
    `apex_fleet_supervisor_live_armed ${sup.fleet_live_armed ? 1 : 0}`,
    "# HELP apex_fleet_supervisor_write_errors_total Telemetry write error counters.",
    "# TYPE apex_fleet_supervisor_write_errors_total counter",
    `apex_fleet_supervisor_write_errors_total{stream="events"} ${promNum(snap.event_write_errors)}`,
    `apex_fleet_supervisor_write_errors_total{stream="status"} ${promNum(snap.status_write_errors)}`,
    "# HELP apex_fleet_gas_watchdog_breached_bots Number of bots currently breaching their native gas floor.",
    "# TYPE apex_fleet_gas_watchdog_breached_bots gauge",
    `apex_fleet_gas_watchdog_breached_bots ${Array.isArray(gw.breached_bots) ? gw.breached_bots.length : 0}`,
    "# HELP apex_fleet_bots_by_state Count of managed bots per lifecycle state.",
    "# TYPE apex_fleet_bots_by_state gauge",
  ];
  for (const state of Object.keys(summary).sort()) {
    lines.push(`apex_fleet_bots_by_state{state="${promEscape(state)}"} ${promNum(summary[state])}`);
  }
  lines.push("# HELP apex_fleet_bot_up 1 when the bot process is in RUNNING state.");
  lines.push("# TYPE apex_fleet_bot_up gauge");
  lines.push("# HELP apex_fleet_bot_starts_total Cumulative process starts for each bot.");
  lines.push("# TYPE apex_fleet_bot_starts_total counter");
  lines.push("# HELP apex_fleet_bot_failures_total Cumulative failures for each bot.");
  lines.push("# TYPE apex_fleet_bot_failures_total counter");
  lines.push("# HELP apex_fleet_bot_quarantined 1 when the bot is quarantined by the crash-loop breaker.");
  lines.push("# TYPE apex_fleet_bot_quarantined gauge");
  lines.push("# HELP apex_fleet_bot_live_armed 1 when live execution env passthrough is active for the bot.");
  lines.push("# TYPE apex_fleet_bot_live_armed gauge");
  lines.push("# HELP apex_fleet_bot_gas_floor_ok 1 when native gas balance meets floor (or paper unreported), 0 on breach.");
  lines.push("# TYPE apex_fleet_bot_gas_floor_ok gauge");
  lines.push("# HELP apex_fleet_bot_heartbeat_age_ms Observed heartbeat age in milliseconds (-1 when unavailable).");
  lines.push("# TYPE apex_fleet_bot_heartbeat_age_ms gauge");

  for (const id of Object.keys(bots).sort()) {
    const b = bots[id] ?? {};
    const labels = `bot="${promEscape(id)}",profile="${promEscape(b.host_profile ?? "tokyo")}",gas_asset="${promEscape(b.gas_asset ?? "ETH")}"`;
    const gasOk = b.gas_watchdog ? (b.gas_watchdog.ok ? 1 : 0) : 1;
    const hbAge = b.heartbeat && Number.isFinite(b.heartbeat.age_ms) ? b.heartbeat.age_ms : -1;
    lines.push(`apex_fleet_bot_up{${labels}} ${b.state === "RUNNING" ? 1 : 0}`);
    lines.push(`apex_fleet_bot_starts_total{${labels}} ${promNum(b.total_starts)}`);
    lines.push(`apex_fleet_bot_failures_total{${labels}} ${promNum(b.total_failures)}`);
    lines.push(`apex_fleet_bot_quarantined{${labels}} ${b.state === "QUARANTINED" ? 1 : 0}`);
    lines.push(`apex_fleet_bot_live_armed{${labels}} ${b.live_armed_effective === "1" ? 1 : 0}`);
    lines.push(`apex_fleet_bot_gas_floor_ok{${labels}} ${gasOk}`);
    lines.push(`apex_fleet_bot_heartbeat_age_ms{${labels}} ${hbAge}`);
  }
  return `${lines.join("\n")}\n`;
}

/** Build a clean, zero-secret JSON health snapshot from a FleetSupervisor status snapshot. */
export function buildHealthSnapshot(snapshot) {
  const snap = snapshot && typeof snapshot === "object" ? snapshot : {};
  const sup = snap.supervisor ?? {};
  const gh = snap.global_halt ?? {};
  const gw = snap.gas_watchdog ?? {};
  const bots = snap.bots && typeof snap.bots === "object" ? snap.bots : {};
  const summary = snap.summary && typeof snap.summary === "object" ? snap.summary : {};
  const breached = Array.isArray(gw.breached_bots) ? gw.breached_bots : [];
  const quarantined = promNum(summary.QUARANTINED);
  const running = promNum(summary.RUNNING);
  const botHalted = promNum(summary.BOT_HALTED);
  const ok = sup.state === "RUNNING" && !gh.present && quarantined === 0 && breached.length === 0;
  const status = gh.present
    ? "GLOBAL_HALTED"
    : !ok
      ? breached.length > 0
        ? "GAS_FLOOR_BREACHED"
        : quarantined > 0
          ? "DEGRADED_QUARANTINED"
          : String(sup.state ?? "DEGRADED")
      : "HEALTHY";
  const botSummary = {};
  for (const id of Object.keys(bots).sort()) {
    const b = bots[id] ?? {};
    botSummary[id] = {
      state: b.state ?? "UNKNOWN",
      host_profile: b.host_profile ?? "tokyo",
      gas_asset: b.gas_asset ?? "ETH",
      gas_status: b.gas_watchdog ? b.gas_watchdog.status : "UNREPORTED_PAPER",
      gas_ok: b.gas_watchdog ? Boolean(b.gas_watchdog.ok) : true,
      live_armed_effective: b.live_armed_effective ?? "0",
      total_starts: promNum(b.total_starts),
      total_failures: promNum(b.total_failures),
    };
  }
  return scrubDeep({
    schema: "apex.fleet_supervisor.health.v1",
    version: SUPERVISOR_VERSION,
    ok,
    status,
    supervisor_state: sup.state ?? "UNKNOWN",
    profile: sup.profile ?? null,
    heartbeat_ms: sup.heartbeat_ms ?? null,
    global_halt: Boolean(gh.present),
    fleet_live_armed: Boolean(sup.fleet_live_armed),
    bots_total: Object.keys(bots).length,
    running,
    quarantined,
    bot_halted: botHalted,
    gas_floor_breached: breached,
    gas_watchdog_advisory: Boolean(gw.advisory),
    gas_telemetry_missing: Array.isArray(gw.missing_telemetry_bots) ? gw.missing_telemetry_bots : [],
    bots: botSummary,
  });
}

const LOOPBACK_HOSTS = new Set(["127.0.0.1", "::1", "localhost"]);

/**
 * Start a strictly loopback-only HTTP server serving Prometheus `/metrics` and JSON `/health`.
 * Refuses any non-loopback bind address (fail closed).
 */
export function startMetricsServer({ supervisor, host = "127.0.0.1", port = 0 } = {}) {
  const cleanHost = String(host || "").trim().toLowerCase();
  if (!LOOPBACK_HOSTS.has(cleanHost)) {
    throw new ConfigError(`metrics server refuses non-loopback host: ${scrubSecrets(cleanHost)}`);
  }
  if (!Number.isInteger(port) || port < 0 || port > 65535) {
    throw new ConfigError(`metrics port must be an integer in [0, 65535] (got ${scrubSecrets(String(port))})`);
  }
  const server = http.createServer((req, res) => {
    const urlPath = String(req.url || "/").split("?")[0];
    res.setHeader("X-Content-Type-Options", "nosniff");
    res.setHeader("Cache-Control", "no-store");
    if (req.method !== "GET" && req.method !== "HEAD") {
      res.writeHead(405, { "Content-Type": "text/plain; charset=utf-8" });
      res.end("method not allowed\n");
      return;
    }
    const snap = typeof supervisor === "function" ? supervisor() : supervisor.snapshot();
    if (urlPath === "/metrics") {
      const body = formatPrometheusMetrics(snap);
      res.writeHead(200, { "Content-Type": "text/plain; version=0.0.4; charset=utf-8" });
      res.end(req.method === "HEAD" ? "" : body);
      return;
    }
    if (urlPath === "/health" || urlPath === "/healthz") {
      const health = buildHealthSnapshot(snap);
      const body = `${JSON.stringify(health, null, 2)}\n`;
      res.writeHead(health.ok ? 200 : 503, { "Content-Type": "application/json; charset=utf-8" });
      res.end(req.method === "HEAD" ? "" : body);
      return;
    }
    res.writeHead(404, { "Content-Type": "text/plain; charset=utf-8" });
    res.end("not found\n");
  });
  return new Promise((resolve, reject) => {
    server.once("error", reject);
    server.listen(port, cleanHost, () => {
      server.removeListener("error", reject);
      const addr = server.address();
      resolve({
        server,
        host: cleanHost,
        port: typeof addr === "object" && addr ? addr.port : port,
        close: () => new Promise((done) => server.close(() => done())),
      });
    });
  });
}

// ------------------------------------------------------------------------------------------------------------------
// Wave 42-C: Next-Gen Multi-Region VPS Readiness Audit (wired to deploy/multiregion_vps_orchestrator.mjs)
// Loaded lazily via dynamic ESM import to avoid circular module initialization with multiregion_vps_orchestrator.mjs
// (which statically imports FLEET from this file) while keeping zero external dependencies.
// ------------------------------------------------------------------------------------------------------------------
export async function auditFleetNextgenReadiness({
  root = DEFAULT_ROOT,
  region = null,
  regionOverrides = null,
  bindAddresses = null,
  firewallPolicy = null,
  env = process.env,
} = {}) {
  const orchestrator = await import("./multiregion_vps_orchestrator.mjs");
  const resolvedRoot = path.resolve(root);
  const manifest = orchestrator.generateMultiRegionFleetManifest({
    root: resolvedRoot,
    regionOverrides,
    env,
  });
  const sealValid = orchestrator.verifyFleetManifestSha256(manifest);
  const launchPlan = orchestrator.buildDryRunLaunchPlan({
    root: resolvedRoot,
    region,
    regionOverrides,
    env,
  });

  const extraBindChecks = Array.isArray(bindAddresses)
    ? bindAddresses.map((addr) => orchestrator.validateTailscaleBindAddress(addr))
    : [];
  const extraBindViolations = extraBindChecks
    .filter((r) => !r.ok)
    .map((r) => `BIND_ADDRESS_REJECTED:${r.reason}`);

  const extraFirewall =
    firewallPolicy !== null && firewallPolicy !== undefined
      ? orchestrator.verifyTailscaleFirewallRules(
          firewallPolicy,
          Array.isArray(bindAddresses) ? bindAddresses : [],
        )
      : null;
  const extraFirewallViolations = extraFirewall && !extraFirewall.ok ? extraFirewall.violations : [];

  const fleetArm = fleetArmedFromEnv(env);
  const supervisorArmViolations = [];
  if (fleetArm.armed) supervisorArmViolations.push("SUPERVISOR_FLEET_LIVE_ARMED_NONZERO");
  if (fleetArm.note) supervisorArmViolations.push(`SUPERVISOR_FLEET_ARM_NOTE:${fleetArm.note}`);

  const allLaunchesDisarmed =
    Array.isArray(launchPlan.launches) &&
    launchPlan.launches.every((l) => Object.values(l.forcedDisarmedEnv ?? {}).every((v) => v === "0"));
  if (!allLaunchesDisarmed) {
    supervisorArmViolations.push("LAUNCH_PLAN_NOT_FULLY_DISARMED");
  }

  const violations = [
    ...new Set([
      ...manifest.violations,
      ...(!sealValid ? ["MANIFEST_SHA256_SEAL_INVALID"] : []),
      ...(!launchPlan.ok ? [launchPlan.reason || "DRY_RUN_LAUNCH_PLAN_FAILED"] : []),
      ...extraBindViolations,
      ...extraFirewallViolations,
      ...supervisorArmViolations,
    ]),
  ].sort();

  const tailscaleOnlyVerified =
    Object.values(manifest.regions).every((r) => r.tailscaleOnlyVerified === true) &&
    extraBindViolations.length === 0 &&
    (extraFirewall ? extraFirewall.ok : true);
  const allBotsDisarmedVerified =
    manifest.disarmedEnforcement.ok && !fleetArm.armed && !fleetArm.note && allLaunchesDisarmed;
  const ok =
    violations.length === 0 &&
    manifest.ok &&
    sealValid &&
    launchPlan.ok &&
    tailscaleOnlyVerified &&
    allBotsDisarmedVerified;

  const safePlanSha256 =
    typeof manifest.planSha256 === "string" && /^[0-9a-f]{64}$/.test(manifest.planSha256)
      ? manifest.planSha256
      : null;

  const scrubbed = scrubDeep({
    schema: "apex.fleet_supervisor.nextgen_readiness.v1",
    runnerWired: true,
    orchestratorSchema: orchestrator.SCHEMA,
    orchestratorVersion: orchestrator.ORCHESTRATOR_VERSION,
    ok,
    failClosed: !ok,
    liveArmed: false,
    liveBroadcastCapable: orchestrator.LIVE_BROADCAST_CAPABLE,
    fleetLiveArmedEnv: fleetArm.armed,
    allBotsDisarmedVerified,
    tailscaleOnlyVerified,
    manifestSealVerified: sealValid,
    totalLaneABots: manifest.totalLaneABots,
    regions: Object.fromEntries(
      Object.entries(manifest.regions).map(([rid, reg]) => [
        rid,
        {
          regionId: reg.regionId,
          cloudRegion: reg.cloudRegion,
          primaryLocation: reg.primaryLocation,
          bindAddress: reg.bindAddress,
          tailscaleBindAddress: reg.tailscaleBindAddress,
          tailscaleOnlyVerified: reg.tailscaleOnlyVerified,
          botCount: reg.botCount,
          botIds: reg.bots.map((b) => b.id),
          nextgenModules: reg.nextgenModules,
        },
      ]),
    ),
    disarmedEnforcement: manifest.disarmedEnforcement,
    healthChecks: manifest.healthChecks,
    extraBindChecks,
    extraFirewall,
    launchRegions: launchPlan.launches.map((l) => l.regionId),
    violations,
  });

  // Preserve the verified public manifest SHA-256 digest (not a secret key).
  return { ...scrubbed, planSha256: safePlanSha256 };
}

// ------------------------------------------------------------------------------------------------------------------
// CLI
// ------------------------------------------------------------------------------------------------------------------
export const USAGE = `usage: node deploy/fleet_supervisor.mjs (--dry-run-plan | --once | --run) [--root DIR] [--only id,id] [--profile NAME] [--config FILE] [--metrics-port PORT] [--metrics-file FILE] [--help]
  --dry-run-plan     print the supervision plan as JSON; spawns nothing, writes nothing
  --once             run every bot once in its own one-shot mode, write status, exit (1 if a bot failed, 3 if GLOBAL_HALT)
  --run              supervise until SIGINT / SIGTERM (stays up and refuses restarts while GLOBAL_HALT exists; SIGUSR2 engages GLOBAL_HALT)
  --root DIR         repository root (default: the parent of deploy/; state lives in DIR/state/paper)
  --only a,b         supervise only these bot ids (env APEX_FLEET_ONLY)
  --profile NAME     supervise a VPS profile preset: tokyo-mev, tokyo-sui, eu-solana-meme, tokyo, solana, all (env APEX_FLEET_PROFILE)
  --config FILE      JSON with {"tunables": {...}, "bots": {"<id>": {"enabled", "allowLive", "runArgs", ...}}}
  --metrics-port P   optional loopback-only (127.0.0.1) Prometheus /metrics + JSON /health HTTP server port (env APEX_FLEET_METRICS_PORT)
  --metrics-file F   optional atomic Prometheus .prom snapshot path (env APEX_FLEET_METRICS_FILE)
Disarmed by default: every *_LIVE_ARMED is forced to "0" unless APEX_FLEET_LIVE_ARMED=1 AND the bot has allowLive: true.
Emergency stop: create state/paper/GLOBAL_HALT or send SIGUSR2.`;

class UsageError extends Error {
  constructor(message) {
    super(message);
    this.name = "UsageError";
  }
}

export function parseArgs(argv) {
  const out = { mode: null, root: null, only: null, profile: null, config: null, metricsPort: null, metricsFile: null, help: false };
  const modes = { "--dry-run-plan": "dry-run-plan", "--once": "once", "--run": "run" };
  const valueFlags = {
    "--root": "root",
    "--only": "only",
    "--profile": "profile",
    "--config": "config",
    "--metrics-port": "metricsPort",
    "--metrics-file": "metricsFile",
  };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a === "--help" || a === "-h") out.help = true;
    else if (Object.hasOwn(modes, a)) {
      if (out.mode) throw new UsageError("choose exactly one of --dry-run-plan, --once, --run");
      out.mode = modes[a];
    } else if (Object.hasOwn(valueFlags, a)) {
      const v = argv[++i];
      if (v === undefined || v.startsWith("--")) throw new UsageError(`${a} needs a value`);
      out[valueFlags[a]] = v;
    } else throw new UsageError(`unknown argument: ${scrubSecrets(a).slice(0, 80)}`);
  }
  if (!out.mode && !out.help) throw new UsageError("choose one of --dry-run-plan, --once, --run");
  return out;
}

function buildConfig(args, env, deps) {
  const file = args.config ? loadConfigFile(path.resolve(args.config)) : {};
  const onlyRaw = args.only ?? env.APEX_FLEET_ONLY ?? "";
  const only = onlyRaw ? onlyRaw.split(",").map((s) => s.trim()).filter(Boolean) : null;
  const profileRaw = args.profile ?? env.APEX_FLEET_PROFILE ?? "";
  const profile = profileRaw ? profileRaw.trim() : null;
  return resolveConfig({
    root: args.root ?? env.APEX_FLEET_ROOT ?? deps.root ?? DEFAULT_ROOT,
    tunables: { ...(file.tunables ?? {}), ...(deps.tunables ?? {}) },
    bots: file.bots,
    only,
    profile,
    fleet: deps.fleet,
    stateRoot: deps.stateRoot,
  });
}

/** CLI entry. `deps` (env, stdout, stderr, signals, fleet, tunables, clock) exist so tests drive it in-process. */
export async function main(argv = process.argv.slice(2), deps = {}) {
  const env = deps.env ?? process.env;
  const stdout = deps.stdout ?? ((s) => process.stdout.write(s));
  const stderr = deps.stderr ?? ((s) => process.stderr.write(s));
  const signals = deps.signals ?? process;
  let args;
  try {
    args = parseArgs(argv);
  } catch (e) {
    stderr(`${scrubSecrets(e.message)}\n${USAGE}\n`);
    return EXIT.USAGE;
  }
  if (args.help) {
    stdout(`${USAGE}\n`);
    return EXIT.OK;
  }
  let cfg;
  try {
    cfg = buildConfig(args, env, deps);
    for (const bot of cfg.bots) {
      if (bot.enabled && bot.deployed) buildChildEnv(env, bot);
    }
  } catch (e) {
    stderr(`config error: ${scrubSecrets(e && e.message)}\n`);
    return EXIT.USAGE;
  }
  const metricsPortRaw = args.metricsPort ?? env.APEX_FLEET_METRICS_PORT ?? "";
  let metricsPort = null;
  if (metricsPortRaw !== "") {
    if (!/^\d+$/.test(String(metricsPortRaw).trim())) {
      stderr("config error: --metrics-port must be an integer in [0, 65535]\n");
      return EXIT.USAGE;
    }
    metricsPort = Number(String(metricsPortRaw).trim());
    if (!Number.isInteger(metricsPort) || metricsPort < 0 || metricsPort > 65535) {
      stderr("config error: --metrics-port must be an integer in [0, 65535]\n");
      return EXIT.USAGE;
    }
  }
  const metricsFileRaw = args.metricsFile ?? env.APEX_FLEET_METRICS_FILE ?? "";
  const metricsFile = metricsFileRaw ? path.resolve(cfg.root, metricsFileRaw) : null;
  if (args.mode === "dry-run-plan") {
    stdout(`${JSON.stringify(buildPlan(cfg, env), null, 2)}\n`);
    return EXIT.OK;
  }
  if (!cfg.bots.some((b) => b.enabled && b.deployed)) {
    stderr("refused: no enabled bot has a deployed entry point, nothing to supervise (see --dry-run-plan)\n");
    return EXIT.USAGE;
  }
  const sup = new FleetSupervisor({ cfg, env, clock: deps.clock ?? Date.now, echo: stdout, metricsFile });
  const reaper = () => sup.killAllNow();
  process.on("exit", reaper);
  let metricsSrv = null;
  try {
    if (args.mode === "once") {
      const result = await sup.runOnce();
      return result.exitCode;
    }
    if (metricsPort !== null) {
      metricsSrv = await startMetricsServer({ supervisor: sup, host: "127.0.0.1", port: metricsPort });
    }
    sup.start("run");
    return await new Promise((resolve) => {
      const handlers = [];
      const stop = (sig) => {
        for (const [name, fn] of handlers) signals.off(name, fn);
        Promise.resolve()
          .then(() => (metricsSrv ? metricsSrv.close() : null))
          .then(() => sup.shutdown(`SIGNAL_${sig}`))
          .then(() => resolve(EXIT.OK), () => resolve(EXIT.FAILED));
      };
      const names = process.platform === "win32" ? ["SIGINT", "SIGTERM", "SIGBREAK"] : ["SIGINT", "SIGTERM"];
      for (const name of names) {
        const fn = () => stop(name);
        handlers.push([name, fn]);
        signals.once(name, fn);
      }
      if (signals !== process || process.platform !== "win32") {
        const onKillSwitch = () => sup.triggerGlobalHalt("SIGNAL_SIGUSR2");
        handlers.push(["SIGUSR2", onKillSwitch]);
        signals.on("SIGUSR2", onKillSwitch);
      }
    });
  } catch (e) {
    if (metricsSrv) {
      try {
        await metricsSrv.close();
      } catch {
        /* best effort */
      }
    }
    stderr(`${e instanceof LockError ? "refused" : "fatal"}: ${scrubSecrets(e && e.message)}\n`);
    sup.killAllNow();
    return e instanceof LockError ? EXIT.USAGE : EXIT.FAILED;
  } finally {
    process.off("exit", reaper);
  }
}

/** True when this file is the process entry point. Node realpaths the main module, so argv[1] must be realpath'd too: via a symlinked checkout the check would otherwise fail and the supervisor would exit 0 having done nothing. */
function runAsEntryPoint() {
  try {
    return Boolean(process.argv[1]) && import.meta.url === pathToFileURL(fs.realpathSync(process.argv[1])).href;
  } catch {
    return false;
  }
}

if (runAsEntryPoint()) {
  // a closed pipe (journald restarting, `| head`) must not crash the supervisor
  process.stdout.on("error", () => {});
  process.stderr.on("error", () => {});
  main().then(
    (code) => {
      process.exitCode = code;
      setTimeout(() => process.exit(code), 5_000).unref();
    },
    (e) => {
      process.stderr.write(`fatal: ${scrubSecrets(e && e.message)}\n`);
      process.exit(EXIT.FAILED);
    },
  );
}
