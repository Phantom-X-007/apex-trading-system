#!/usr/bin/env node
/**
 * APEX Wave 21-E (extended Wave 26-C, Wave 59 PR-B1) — production VPS zero-capital multi-bot fleet supervisor (Lane B, `deploy/`).
 *
 * One dependency-free Node ESM process that keeps the 11-bot zero-capital fleet alive on a VPS and gives the owner a
 * single global kill switch. It never signs and never talks to a venue: it only spawns the bots' own entry points,
 * watches them, and writes telemetry. The operator's environment holds the host's bot secrets; each child receives
 * only its own (SAFETY CONTRACT 4). The opt-in profiles `tokyo-v3` / `tokyo-atom` add the Wave 58 HyperEVM v3 keepers
 * and the RedStone Atom OEV solver (V3_EXTENDED_FLEET); without them the table is exactly the eleven.
 *
 * Usage (run from the repository root; every mode accepts --root DIR --only id,id --config FILE):
 *   node deploy/fleet_supervisor.mjs --dry-run-plan   print the plan as JSON; spawns and writes nothing (exit 0)
 *   node deploy/fleet_supervisor.mjs --once           run every bot once in its own one-shot mode, then exit
 *   node deploy/fleet_supervisor.mjs --run            supervise until SIGINT / SIGTERM
 * Exit codes: 0 ok, 1 a bot failed (--once) or a transient lock failure (systemd retries), 2 usage / config / refused
 * (second instance, state leased to another host, nothing to supervise) or the lock / host lease was lost mid-run
 * (LOCK_LOST / FLEET_LEASE_LOST: every bot stopped), 3 GLOBAL_HALT present (--once).
 *
 * SAFETY CONTRACT
 *   1. Disarmed by default. Every `*_ARMED` key in a child's environment (so every `*_LIVE_ARMED`) is stripped and
 *      re-added as "0". A bot sees "1" only when ALL of: APEX_FLEET_LIVE_ARMED is exactly "1", the bot opted in with
 *      `allowLive: true` in the --config file, and the operator's own environment holds EVERY one of that bot's arming
 *      keys (`requiredArmedKeys`: its own key for the eleven; two for each v3 bot, e.g. APEX_MEV_V3_LIVE_ARMED and
 *      APEX_MEV_LIVE_ARMED) as exactly "1"; then all of them are "1", otherwise all "0". Siblings stay "0". (The bots
 *      additionally refuse a non-"0" value themselves.) The sealed v2.5 mev_bot and mev_bot_v3 never share an instance.
 *   2. Global kill switch: the file <root>/state/paper/GLOBAL_HALT. Probed every tick AND immediately before every
 *      spawn. Presence (or any probe error other than ENOENT: fail closed) means: write each managed bot's HALT file
 *      (never overwriting an existing one), SIGTERM every child, SIGKILL after gracefulStopMs, refuse every restart.
 *      Removing GLOBAL_HALT removes only the HALT files this supervisor wrote (they carry HALT_MARKER) and restarts
 *      the fleet from fresh counters. A HALT written by a bot's breaker or by the owner is never touched.
 *   3. A bot is only ever isolated, never contagious: backoff, quarantine and the deadman act per bot.
 *   4. Per-bot secret isolation (Wave 59). A secret-named variable (CHILD_SECRET_KEY_RE: keys, keypairs, mnemonics, tokens,
 *      passwords, API keys, ...) reaches a child only when that bot's `allowedSecretPatterns` admits the name; a value that
 *      carries a credential (an RPC URL with its key in the userinfo, path or query; a PEM, 32-byte hex, Solana keypair,
 *      suiprivkey or mnemonic) only under the bot's own namespaces (`ownEnvPatterns`). The read-only scanners
 *      (pga_gas_optimizer, hypercore_evm_arb) receive no secret at all, and no bot ever receives a Telegram variable or a
 *      Telegram bot token by value. The master flag arms only when every spelling of it is "1" (CONFLICTING_CASE_IGNORED).
 *
 * STATE MACHINE (per bot)
 *   PENDING -> RUNNING -> exit -> BACKOFF -> RUNNING ...      backoff = min(max, base * 2^(consecutiveFailures-1))
 *   BACKOFF/RUNNING -> QUARANTINED      maxCrashesInWindow exits inside crashWindowMs; sticky until the owner creates
 *                                       <state>/fleet_release/<botId> (or the supervisor restarts)
 *   RUNNING -> STOPPING -> BACKOFF      deadman: keeper_status.json heartbeat older than heartbeatStaleMs, missing,
 *                                       or future-dated, after heartbeatGraceMs; counted as a crash
 *   RUNNING -> BOT_HALTED               exit code 3 with the bot's HALT file present, or a HALT file at spawn time;
 *                                       resumes only when the HALT file is deleted
 *   RUNNING -> IDLE_DISARMED            exit code 0 of a bot marked `idleExitWhenDisarmed` (mev_bot_atom: disarmed, it
 *                                       writes its status and exits) while it is not armed: idle, never a crash; an armed
 *                                       exit 0 is a crash like any other. Idle still obeys a stop: its HALT file makes it
 *                                       BOT_HALTED, GLOBAL_HALT makes it GLOBAL_HALTED (both restart it fresh when lifted)
 *   PENDING/BACKOFF -> REFUSED_SIGNER_COLLISION   an ARMED bot's spawn re-runs the signer collision check (its .env may
 *                                       have changed since start); a hit holds it unspawned (event + alert), re-checked
 *                                       every max(tickMs, backoffBaseMs). Never kills a running bot; HALT / GLOBAL_HALT /
 *                                       shutdown act on it as on PENDING
 *   any live state -> GLOBAL_HALTED     GLOBAL_HALT; QUARANTINED / BOT_HALTED / DISABLED / NOT_DEPLOYED are kept
 *   BOT_HALTED / GLOBAL_HALTED -> DRAINING (drain_reason REDUCE_ONLY_RESTART)   reduce-only restart: risk reductions are
 *                                       never blocked. An ARMED bot with `reduceOnlyRestart` (meme_jito_bot) whose durable
 *                                       ledger records an open position, held unspawned by its HALT, GLOBAL_HALT or the gas
 *                                       floor (low or missing telemetry), is spawned ONLY in reduce-only mode: its
 *                                       ENTRIES_OFF is on disk first (or nothing is spawned), its HALT stays, and its env
 *                                       carries APEX_FLEET_REDUCE_ONLY=1 plus the bot's own entries-off switch. It is then
 *                                       supervised as a drain (flat or deadline -> SIGTERM); any exit returns it to the
 *                                       held state, and the next reduce-only start waits a backoff. FLATTEN / HARD_KILL,
 *                                       QUARANTINED, a signer collision, a disarmed bot or a flat / unreadable ledger:
 *                                       never spawned, exactly as before.
 *   hard kill (W69 round 4)              hardKillBot() / triggerGlobalHalt({ hardKill: true }) latch durably: the latch is
 *                                       the file `<botStateDir>/HARD_KILL` / `<stateRoot>/HARD_KILL` (written exclusive,
 *                                       empty on ENOSPC, retried every tick while the write fails; the in-memory latch
 *                                       holds meanwhile). Any HARD_KILL file refuses every spawn, reduce-only or not, and
 *                                       a supervisor restart re-reads the latch from it. Lifting GLOBAL_HALT or a HALT,
 *                                       or a failed write, never clears it: only the owner deleting the HARD_KILL file
 *                                       (seen on disk, then ENOENT) does.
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
import { createHmac, createPrivateKey, createPublicKey, randomBytes } from "node:crypto";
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
export const ENTRIES_OFF_MARKER = "APEX_FLEET_ENTRIES_OFF";
export const GAS_FLOOR_ENTRIES_OFF_MARKER = "APEX_FLEET_GAS_FLOOR_ENTRIES_OFF";
/** First line of an ENTRIES_OFF this supervisor wrote for a reduce-only restart (released only when the bot is not alive). */
export const REDUCE_ONLY_ENTRIES_OFF_MARKER = "APEX_FLEET_REDUCE_ONLY_ENTRIES_OFF";
/**
 * HALT written by a programmatic hardKillBot() outside GLOBAL_HALT. Never auto-released (it does not start with HALT_MARKER):
 * only the owner deletes it. Deleting it does NOT clear the hard-kill latch (W69 round 4): the HARD_KILL file does.
 */
export const HARD_KILL_HALT_MARKER = "APEX_FLEET_HARD_KILL_HALT";
/**
 * First line of a HARD_KILL latch file (`<botStateDir>/HARD_KILL` or `<stateRoot>/HARD_KILL`) this supervisor wrote. Never
 * auto-released: the owner deleting the file is the only thing that clears a hard-kill latch.
 */
export const HARD_KILL_LATCH_MARKER = "APEX_FLEET_HARD_KILL_LATCH";
/** Set to "1" in the env of a child spawned by a reduce-only restart (and never otherwise). */
export const REDUCE_ONLY_ENV = "APEX_FLEET_REDUCE_ONLY";
export const REDUCE_ONLY_DRAIN_REASON = "REDUCE_ONLY_RESTART";
export const DEFAULT_DRAIN_DEADLINE_MS = 660_000;
export const DRAIN_SAFETY_MARGIN_MS = 60_000;
export const DEFAULT_DISK_FREE_MIN_BYTES = 1_073_741_824;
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
/**
 * A failed single-instance lock or host lease. `refused` = a deliberate stop that a restart cannot fix (another
 * supervisor is live on this root, or the state belongs to another host): exit 2, which systemd does not restart.
 * Everything else (I/O error, disk full, a lock recovery still in progress) is transient: exit 1, systemd retries.
 */
export class LockError extends Error {
  constructor(message, { refused = false } = {}) {
    super(message);
    this.name = "LockError";
    this.refused = Boolean(refused);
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

/**
 * R-082 (FLEET-3) disk-full fallback: create `file` EMPTY with O_CREAT|O_EXCL. An empty file needs a directory entry but no
 * data block, so it lands when the payload write fails with ENOSPC (the Telegram bot's W62 H-2 fallback); every HALT reader
 * tests existence only. Never truncates or replaces an existing file. Returns { result: "WROTE" | "EXISTS", id } (id names
 * the inode this call created) or throws.
 */
export function createEmptyFileExclusiveSync(file) {
  try {
    fs.mkdirSync(path.dirname(file), { recursive: true });
  } catch {
    /* the open below reports it */
  }
  let fd;
  try {
    fd = fs.openSync(file, "wx", 0o644);
  } catch (e) {
    if (!(e && e.code === "EEXIST")) throw e;
    if (!fs.lstatSync(file).isFile()) throw new Error(`${path.basename(file)} is not a file`);
    return { result: "EXISTS", id: null };
  }
  try {
    fs.fsyncSync(fd);
  } catch {
    /* metadata only; the caller's directory fsync decides durability */
  } finally {
    fs.closeSync(fd);
  }
  return { result: "WROTE", id: fileIdentity(file) };
}

/** dev:ino:ctime of `file` by path (lstat), or null. Names one creation of a file: a re-created file differs in ctime. */
export function fileIdentity(file) {
  try {
    const st = fs.lstatSync(file, { bigint: true });
    return st.isFile() ? `${st.dev}:${st.ino}:${st.ctimeNs}` : null;
  } catch {
    return null;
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
// the mtime-based deadman would kill and eventually quarantine a healthy bot. Disarmed, it is stopped immediately by
// GLOBAL_HALT or its own HALT file; when armed with open live inventory, GLOBAL_HALT or a gas-floor HALT writes
// <memeStateDir>/ENTRIES_OFF (blocking new entries while allowing reduce-only exits) and drains until flat or a bounded
// exit deadline before SIGTERM (R-246 / GPTBLIND-2). Its gas watchdog reads the same file through `gasStatusFile`
// (Wave 59): armed, the live executor writes `gas_balance_base_units` (exact lamports) and `gasObservedAtMs` there, so
// the SOL 0.5 floor is enforced without an mtime deadman; disarmed, it carries no reading.
//
// V3_EXTENDED_FLEET (Wave 59) holds the opt-in Wave 58 HyperEVM v3 bots. They join the table only when the profile
// (`tokyo-v3`, `tokyo-atom`) or --only names one of them, so `all` and every older profile stay exactly the eleven.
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
  // Opt-in (Wave 59): the Tokyo set with the sealed v2.5 mev_bot swapped for the three V3_EXTENDED_FLEET bots ...
  "tokyo-v3": Object.freeze([
    "mev_bot_v3",
    "mev_bot_felix_v3",
    "mev_bot_atom",
    "sui_mev_bot",
    "keepers_evm",
    "evm_hidden_edges_bot",
    "univ4_fluid_bot",
    "oracle_rebase_bot",
    "pga_gas_optimizer",
    "stablecoin_depeg_bot",
    "hypercore_evm_arb",
  ]),
  // ... and the RedStone Atom OEV solver alone (its own solver key; it shares no key or arming flag with the v2.5 mev_bot).
  "tokyo-atom": Object.freeze(["mev_bot_atom"]),
  // Opt-in (W69): the EU Solana host with its two read-only feed sidecars (SOLANA_FEED_SIDECARS): the LaserStream relay
  // (push bus for sol_jito_bot, feed.jsonl for meme_jito_bot) and the live pool snapshot writer.
  "eu-solana-push": Object.freeze(["sol_laserstream_relay", "sol_snapshot_writer", "sol_jito_bot", "meme_jito_bot"]),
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
/** The time a gas reading was taken, as the bot stamped it (undefined: no stamp). */
const gasObservedStamp = (telemetry) => telemetry.gasObservedAtMs ?? telemetry.gasObservedMs ?? telemetry.gasBalanceObservedAtMs
  ?? telemetry.gasBalanceObservedMs ?? telemetry.observedAtMs ?? telemetry.observedMs ?? telemetry.observed_ms ?? telemetry.observed_at_ms;

/** readGasTelemetry()'s answer for an armed bot under the opt-in grace whose status file exists but is not a JSON object. */
export const GAS_TELEMETRY_UNPARSEABLE = Object.freeze({ gas_status_file: "UNPARSEABLE" });

/**
 * `graceActive` (the opt-in first-reading grace is on; the default false is the strict classification, unchanged): the grace
 * covers MISSING and STALE, so those two must then mean "no reading" and nothing else. With it, for an armed bot: an
 * unparseable status file is INVALID, and a balance reported under the floor is GAS_FLOOR_BREACHED even with no timestamp
 * (or in a decimal key an armed bot's reading is otherwise never taken from). A stamped, stale reading stays STALE.
 */
export function evaluateGasFloor(spec, telemetry, { liveArmed = false, floors = null, now = Date.now(), graceActive = false } = {}) {
  const asset = String((spec && spec.gasAsset) || "ETH").toUpperCase();
  const floorSpec = resolveGasFloorSpec(asset, floors);
  const base = {
    asset: floorSpec.asset,
    floor: floorSpec.minBalance,
    floor_base_units: floorSpec.minBaseUnits.toString(),
  };
  if (liveArmed && telemetry === GAS_TELEMETRY_UNPARSEABLE) {
    return { ...base, observed: "STATUS_FILE_UNPARSEABLE", observed_base_units: null, status: "INVALID_TELEMETRY_FAIL_CLOSED", ok: false, breached: true };
  }

  let rawVal;
  let isBaseUnits = false;
  if (telemetry && typeof telemetry === "object") {
    const baseKey = GAS_BALANCE_KEYS.find((key) => Object.hasOwn(telemetry, key) && hasGasReading(telemetry[key]));
    if (baseKey !== undefined) {
      rawVal = telemetry[baseKey];
      isBaseUnits = true;
    } else if ((!liveArmed || graceActive) && telemetry.gas_balance !== undefined && telemetry.gas_balance !== null) {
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
      const decimalUnits = graceActive && rawVal !== undefined ? parseDecimalToBaseUnits(rawVal, floorSpec.decimals) : null;
      if (decimalUnits !== null && decimalUnits < floorSpec.minBaseUnits) {
        return { ...base, observed: String(rawVal), observed_base_units: decimalUnits.toString(), status: "GAS_FLOOR_BREACHED", ok: false, breached: true };
      }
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
    const observedMs = gasObservedStamp(telemetry);
    const timestamp = typeof observedMs === "string" && /^\d+$/.test(observedMs) ? Number(observedMs) : observedMs;
    const unstampedLow = graceActive && timestamp === undefined && observedUnits < floorSpec.minBaseUnits;
    const status = unstampedLow ? null
      : timestamp === undefined ? "MISSING_TELEMETRY_FAIL_CLOSED"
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

// ------------------------------------------------------------------------------------------------------------------
// Per-bot child-environment secret isolation (Wave 59, SAFETY CONTRACT 4). A host's operator environment (the external
// mev-fleet.env, deploy/.env, a systemd EnvironmentFile) holds the secrets of every bot that host runs; until Wave 59 each
// child received all of them. Now, per variable, in this order:
//   1. a Telegram variable (the kill-switch bot's token and chat id), or any value holding a Telegram bot token (an alert URL
//      https://api.telegram.org/bot<token>/..., TG_BOT=<id>:<secret>), reaches no bot, whatever its policy says;
//   2. a secret-NAMED variable (CHILD_SECRET_KEY_RE) reaches a bot only when its `allowedSecretPatterns` admits the name;
//   3. a variable whose VALUE carries a credential (isSecretEnvValue: an RPC / WS URL with its key in the userinfo, the
//      path or the query; a PEM, 32-byte hex, Solana keypair array, suiprivkey or mnemonic) reaches a bot only under an
//      admitted secret name or its own namespaces (`ownEnvPatterns`), so one bot's private RPC key never reaches a sibling;
//   4. everything else (PATH, NODE_ENV, tunables, public endpoints, addresses) passes unchanged.
// The patterns are the names each bot's own code reads: keepers_evm/evm_live_signer.mjs keySourceCandidates() and
// relayAuthKeyCandidates() (only <PREFIX>_PRIVATE_KEY[_FILE] and <PREFIX>_RELAY_AUTH_KEY[_FILE] since W62 B2/B4: the shared
// APEX_EVM_OPERATOR_PRIVATE_KEY / APEX_EVM_RELAY_AUTH_KEY and FLASHBOTS_* keys reach no bot; only the key-free shared endpoint lists
// APEX_EVM_RELAYS_<chainId> / APEX_EVM_SEQUENCER_URLS_<chainId> do) for the five EVM relay bots; APEX_SOL_PRIVATE_KEY / APEX_SOL_KEYPAIR_FILE and the Jito
// auth UUID / swap API key for the two Solana bots; APEX_SUI_PRIVATE_KEY[_FILE] for Sui; APEX_OPERATOR_KEY /
// APEX_SEARCHER_KEY / APEX_DEPLOYER_KEY for the v2.5 and v3 HyperEVM keepers; APEX_FELIX_KEEPER_KEY (Felix v3's own
// gas-only hot wallet) and APEX_ATOM_SOLVER_KEY / APEX_ATOM_API_KEY (Atom). Every production spec carries a policy
// (asserted at load); a programmatic table without one (tests, the soak harness, whose env is already stripped) keeps the
// old passthrough minus Telegram (by name or bot-token value). File-based secrets (a *_KEY_FILE target, mev_bot/.env) are
// guarded by their file mode.
// ------------------------------------------------------------------------------------------------------------------
export const CHILD_SECRET_KEY_RE = new RegExp(
  [
    "PRIVATE_?KEY", "PRIV_?KEY", "KEY_?PAIR", "KEY_?STORE", "SECRET", "MNEMONIC", "SEED_?PHRASE", "(?:^|_)SEEDS?(?:_|$)",
    "PASS_?PHRASE", "PASSWORD", "PASSWD", "API_?KEY", "ACCESS_?KEY", "AUTH_?KEY", "AUTH_?UUID", "AUTH_?HEADER", "(?:^|_)AUTH(?:_|$)", "AUTHORIZATION",
    "(?:AUTH|ACCESS|API|BOT|REFRESH|SESSION)_?TOKEN", "BEARER", "FLASHBOTS_SIGNER", "TELEGRAM", "CREDENTIAL", "SIGN(?:ER|ING)_?KEY",
    "(?:^|_)JWT(?:_|$)", "COOKIE", "(?:^|_)(?:OPERATOR|DEPLOYER|SEARCHER|KEEPER|SOLVER|HOT|WALLET|OWNER|RELAY|BUILDER|ADMIN|MASTER)_KEYS?(?:_|$)",
    "(?:^|_)KEYS?(?:_FILE|_PATH)?$", "(?:^|_)TOKEN$",
    // W69 r2: a key-file PATH is a key too (SOL_RELAY_KEYFILE, *_KEYPATH, *_SIGNER_FILE, *_WALLET_PATH)
    "KEY_?(?:FILE|PATH)", "(?:SIGNER|SIGNING|WALLET)_(?:FILE|PATH)",
  ].join("|"),
  "i",
);
export const CHILD_TELEGRAM_KEY_RE = /TELEGRAM/i;
// R-062: the supervisor's own alert channel (an ntfy topic is a secret) never reaches a child, whatever its spelling. W69 env
// forwarding: the host's private alert webhook / dead-man URL (APEX_ALERT_URL, APEX_HEARTBEAT_URL) now reach the supervisor with the
// whole filled stage1_7 template (fleet.env / deploy/.env), and no bot reads them, so they stay with the supervisor too.
export const FLEET_ALERT_ENV_RE = /^APEX_(?:FLEET_)?(?:ALERT_URL|NTFY_TOKEN|HEARTBEAT_URL)$/i;
// A Telegram bot token anywhere in a value: bare (TG_BOT=<id>:<secret>) or inside https://api.telegram.org/bot<token>/...
export const TELEGRAM_BOT_TOKEN_VALUE_RE = /(?:^|\/|\b)(?:bot)?\d{6,14}:[A-Za-z0-9_-]{20,80}\b/i;

const PEM_PRIVATE_KEY_VALUE_RE = /-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----/;
const HEX_SECRET_VALUE_RE = /^(?:0x)?[0-9a-fA-F]{64}(?:[0-9a-fA-F]{64})?$/;       // a 32-byte key / seed, or a 64-byte Ed25519 key
const KEYPAIR_ARRAY_VALUE_RE = /^\[\s*(?:\d{1,3}\s*,\s*){31,63}\d{1,3}\s*\]$/;
const BASE58_KEYPAIR_VALUE_RE = /^[1-9A-HJ-NP-Za-km-z]{80,92}$/;                   // a 64-byte Solana key (a pubkey / mint is 32-44)
const SUI_PRIVKEY_VALUE_RE = /suiprivkey1[0-9a-z]{20,}/i;
const MNEMONIC_VALUE_RE = /^(?:[a-z]{3,10}\s+){11,23}[a-z]{3,10}$/i;               // W69 r2: any case ("Abandon ABILITY ...")
const AUTH_TOKEN_VALUE_RE = /^(?:Bearer\s+\S+|Basic\s+[A-Za-z0-9+/=]{8,}|sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16})$/i;
// the same token shapes scrubSecrets() redacts anywhere in log text, e.g. inside a JSON header blob
const EMBEDDED_TOKEN_VALUE_RE = /\b[Bb]earer\s+[A-Za-z0-9._~+/=-]{8,}|\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{20,}\b|\bgh[pousr]_[A-Za-z0-9]{20,}\b|\bAKIA[0-9A-Z]{16}\b/;
const URL_SCAN_RE = new RegExp(URL_TOKEN.source, "gi");
const CREDENTIAL_QUERY_KEY_RE = /key|token|secret|auth|sig|pass|pwd|cred|session|jwt|uuid/i;
const OPAQUE_TOKEN_RE = /^[A-Za-z0-9_-]{24,}$/;
const OPAQUE_TOKEN_WITH_DIGIT_RE = /^(?=[A-Za-z0-9_-]*\d)[A-Za-z0-9_-]{16,}$/;
const JWT_VALUE_RE = /eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9._-]{10,}/;
const PATH_KEY_MARKER_RE = /^(?:api[-_]?key|token|secret|auth|jwt)$/i;               // /api-key/<key> (Syndica), /token/<t>
const API_VERSION_SEGMENT_RE = /^v\d+$/i;                                             // /v2/<key> (Alchemy), whatever its length
const PUBLIC_ENDPOINT_NOUN_RE = /^(?:bundles|transactions|blocks|stream|ws|rpc|jsonrpc|graphql|health|info|status)$/i;

/** True when an env variable NAME is secret-shaped (a key, keypair, mnemonic, token, password, API key, Telegram, ...). */
export function isSecretEnvName(name) {
  return CHILD_SECRET_KEY_RE.test(String(name ?? ""));
}

const opaqueToken = (text) => OPAQUE_TOKEN_RE.test(text) || OPAQUE_TOKEN_WITH_DIGIT_RE.test(text) || JWT_VALUE_RE.test(text);

/** A key-like parameter name (api-key, token, uuid, ...) or an opaque value (a token, a UUID, a JWT). */
function paramsCarryCredential(params) {
  for (const [key, value] of params) if (CREDENTIAL_QUERY_KEY_RE.test(key) || opaqueToken(value)) return true;
  return false;
}

function urlCarriesCredential(piece) {
  let u;
  try {
    u = new URL(piece);
  } catch {
    return true; // an endpoint that does not even parse is scoped like a credentialed one (fail closed)
  }
  if (u.username || u.password) return true;
  if (paramsCarryCredential(u.searchParams.entries())) return true;
  const hash = u.hash.replace(/^#/, "");
  if (hash && (opaqueToken(hash) || paramsCarryCredential(new URLSearchParams(hash).entries()))) return true;
  const segments = u.pathname.split("/");
  let prev = "";
  for (const raw of segments) {
    const [seg, ...matrix] = raw.split(";"); // /v1;api-key=<key>: matrix parameters are parameters too
    if (matrix.length && paramsCarryCredential(matrix.map((p) => [p.split("=")[0], p.split("=").slice(1).join("=")]))) return true;
    if (opaqueToken(seg)) return true;
    if (seg && PATH_KEY_MARKER_RE.test(prev)) return true;
    if (seg.length >= 12 && API_VERSION_SEGMENT_RE.test(prev) && !PUBLIC_ENDPOINT_NOUN_RE.test(seg)) return true;
    prev = seg;
  }
  return false;
}

/**
 * True when an env VALUE carries a credential. Not URL-shaped: a Telegram bot token, a PEM private key, a 32- or 64-byte hex
 * key, a 64-byte Solana key (JSON byte array or base58), a suiprivkey, a 12-24 word mnemonic, a Bearer / Basic / sk- / ghp_ /
 * AKIA token. URL-shaped: userinfo; a key-like query, fragment or matrix (;) parameter name (api-key, token, uuid, ...) or an
 * opaque value there (token, UUID, JWT); an opaque path token (Infura /v3/<id>, QuickNode /<token>/, Triton /<uuid>, a JWT); the
 * segment after /api-key/, /token/, /secret/, /auth/ or /jwt/ (Syndica); a 12+ character non-endpoint segment after a /v<N>/
 * (Alchemy /v2/<key>). Never throws.
 */
export function isSecretEnvValue(value) {
  const s = String(value ?? "").trim();
  if (!s) return false;
  if (TELEGRAM_BOT_TOKEN_VALUE_RE.test(s) || PEM_PRIVATE_KEY_VALUE_RE.test(s) || EMBEDDED_TOKEN_VALUE_RE.test(s)) return true;
  if (HEX_SECRET_VALUE_RE.test(s) || KEYPAIR_ARRAY_VALUE_RE.test(s) || BASE58_KEYPAIR_VALUE_RE.test(s) || AUTH_TOKEN_VALUE_RE.test(s)) return true;
  if (SUI_PRIVKEY_VALUE_RE.test(s) || MNEMONIC_VALUE_RE.test(s)) return true;
  if (!s.includes("://")) return false;
  for (const m of s.matchAll(URL_SCAN_RE)) {
    for (const piece of m[0].split(",")) if (piece.includes("://") && urlCarriesCredential(piece)) return true;
  }
  return false;
}

function secretPolicy(allowedSecretPatterns, ownEnvPatterns = allowedSecretPatterns) {
  return Object.freeze({ allowedSecretPatterns: Object.freeze([...allowedSecretPatterns]), ownEnvPatterns: Object.freeze([...ownEnvPatterns]) });
}

const HYPEREVM_OPERATOR_KEYS = Object.freeze([/^APEX_(?:OPERATOR|SEARCHER|DEPLOYER)_KEY$/, /^APEX_(?:OPERATOR_)?PRIVATE_KEY/]);
// W62 B2: shared submission endpoint lists only (a credentialed relay URL value still reaches the EVM bots; no shared key name does)
const EVM_RELAY_ENDPOINTS = Object.freeze([/^APEX_EVM_(?:RELAYS|SEQUENCER_URLS)_\d+$/]);
/** An EVM bot: secret NAMES only under its own prefixes; credentialed VALUES also under the shared endpoint lists. */
const evmBotPolicy = (...own) => secretPolicy(own, [...own, ...EVM_RELAY_ENDPOINTS]);
const SOLANA_SHARED = Object.freeze([/^APEX_SOL_/, /^JITO_/, /^HELIUS_/, /^TRITON_/]);
// W62 B2: APEX_SOL_* is sol_jito_bot's own hot key; the meme sniper (third-party swap API, Token-2022 mints) signs only with
// its own MEME_JITO_PRIVATE_KEY[_FILE] and receives the shared Solana provider credentials, never APEX_SOL_*
const SOLANA_PROVIDERS = Object.freeze(SOLANA_SHARED.filter((re) => re.source !== "^APEX_SOL_"));

/** Bot id -> { allowedSecretPatterns, ownEnvPatterns }, matched against the upper-cased variable name. */
export const CHILD_SECRET_POLICIES = Object.freeze({
  mev_bot: secretPolicy([...HYPEREVM_OPERATOR_KEYS, /^APEX_HYPEREVM_/, /^APEX_MEV_/], [/^APEX_HYPEREVM_/, /^APEX_MEV_/]),
  mev_bot_v3: secretPolicy([...HYPEREVM_OPERATOR_KEYS, /^APEX_HYPEREVM_/, /^APEX_MEV_/, /^APEX_V3_/], [/^APEX_HYPEREVM_/, /^APEX_MEV_/, /^APEX_V3_/]),
  mev_bot_felix_v3: secretPolicy([/^APEX_FELIX_/, /^APEX_HYPEREVM_/, /^APEX_V3_/]),
  mev_bot_atom: secretPolicy([/^APEX_ATOM_/], [/^APEX_ATOM_/, /^APEX_HYPEREVM_/]),   // signs only with APEX_ATOM_SOLVER_KEY
  sui_mev_bot: secretPolicy([/^APEX_SUI_/, /^SUI_/]),
  keepers_evm: evmBotPolicy(/^KEEPER_/),
  evm_hidden_edges_bot: evmBotPolicy(/^HIDDEN_EDGES_/, /^EULER_/, /^FIREPIT_/, /^MORPHO_/),
  univ4_fluid_bot: evmBotPolicy(/^UNIV4_/, /^FLUID_/, /^OEV_/),
  oracle_rebase_bot: evmBotPolicy(/^ORACLE_REBASE_/, /^ORACLE_LAG_/, /^PENDLE_ARB_/, /^REBASE_ARB_/),
  stablecoin_depeg_bot: evmBotPolicy(/^STABLE_DEPEG_/),
  pga_gas_optimizer: secretPolicy([], [/^PGA_/]),          // read-only fee advisory: no secret, only its own RPC / WS endpoints
  hypercore_evm_arb: secretPolicy([], [/^HYPERCORE_ARB_/]), // read-only radar: no secret, only its own RPC / WS endpoints
  sol_jito_bot: secretPolicy([/^SOL_JITO_/, /^SOL_RPC_/, ...SOLANA_SHARED]),
  meme_jito_bot: secretPolicy([/^MEME_JITO_/, ...SOLANA_PROVIDERS]),
});

/** The policy for a spec: its own pattern lists, else the production policy of its id, else null (legacy passthrough). */
export function childSecretPolicy(spec) {
  if (!spec || typeof spec !== "object") return null;
  if (Array.isArray(spec.allowedSecretPatterns)) {
    return { allowedSecretPatterns: spec.allowedSecretPatterns, ownEnvPatterns: Array.isArray(spec.ownEnvPatterns) ? spec.ownEnvPatterns : [] };
  }
  return typeof spec.id === "string" && Object.hasOwn(CHILD_SECRET_POLICIES, spec.id) ? CHILD_SECRET_POLICIES[spec.id] : null;
}

/** Whether a child under `policy` may receive the (non-arming) variable `name` = `value`. */
export function childEnvAdmits(name, value, policy) {
  const up = String(name).toUpperCase();
  // never any bot's, policy or not: the kill-switch bot's Telegram variables, or a bot token by value (an alert URL, TG_BOT, ...)
  if (CHILD_TELEGRAM_KEY_RE.test(up) || TELEGRAM_BOT_TOKEN_VALUE_RE.test(String(value ?? ""))) return false;
  if (!policy) return true;
  const matches = (list) => list.some((re) => re.test(up));
  if (isSecretEnvName(up)) return matches(policy.allowedSecretPatterns);
  if (isSecretEnvValue(value)) return matches(policy.allowedSecretPatterns) || matches(policy.ownEnvPatterns);
  return true;
}

/** Names only, never values: which sensitive variables of `parentEnv` a child under `spec` receives, and how many it does not. */
export function childEnvIsolationReport(parentEnv, spec) {
  const policy = childSecretPolicy(spec);
  const passed = [];
  let withheld = 0;
  for (const [k, v] of Object.entries(parentEnv ?? {})) {
    if (v === undefined || v === null || ARMED_KEY_RE.test(k)) continue;
    const sensitive = CHILD_TELEGRAM_KEY_RE.test(k) || isSecretEnvName(k) || isSecretEnvValue(String(v));
    if (!sensitive) continue;
    if (childEnvAdmits(k, String(v), policy)) passed.push(k);
    else withheld++;
  }
  return { mode: policy ? "PER_BOT_ALLOWLIST" : "LEGACY_PASSTHROUGH", sensitive_names_passed: passed.sort(), sensitive_names_withheld: withheld };
}

function botSpec(o) {
  const policy = Object.hasOwn(CHILD_SECRET_POLICIES, o.id) ? CHILD_SECRET_POLICIES[o.id] : null;
  return Object.freeze({
    onceArgs: Object.freeze(["--once"]),
    statusFile: "keeper_status.json",
    hostProfile: "tokyo",
    gasAsset: "ETH",
    ...o,
    stateDir: o.stateDir ?? o.id,
    runArgs: Object.freeze([...(o.runArgs ?? [])]),
    requiredArmedKeys: Object.freeze([...new Set([o.liveArmedKey, ...(o.requiredArmedKeys ?? [])])]),
    allowedSecretPatterns: policy ? policy.allowedSecretPatterns : null,
    ownEnvPatterns: policy ? policy.ownEnvPatterns : null,
  });
}

// W68 push-by-default: every EVM sleeve is triggered by its newHeads / reference stream whenever one is configured;
// --poll-ms is only the FALLBACK cadence (no stream, or a stale one). 1000 ms for the sleeves that scan <= 2 s-block
// chains (Base / Arbitrum / HyperEVM) or follow Pyth; univ4_fluid_bot keeps 3000 ms (Ethereum 12 s blocks, pinned
// discovery cycle: ~3x RPC for ~1 s). See keepers_evm/push_trigger.mjs.
export const FLEET = Object.freeze([
  botSpec({ id: "mev_bot", label: "HyperEVM MEV keeper (sealed kit)", entry: "mev_bot/hyperevm_ws_keeper.mjs", runArgs: ["--poll-ms", "1000"], liveArmedKey: "APEX_MEV_LIVE_ARMED", gasAsset: "HYPE" }),
  botSpec({ id: "sui_mev_bot", label: "Sui PTB keeper", entry: "sui_mev_bot/sui_keeper.mjs", runArgs: ["--poll-ms", "1000"], liveArmedKey: "SUI_MEV_LIVE_ARMED", gasAsset: "SUI" }),
  botSpec({ id: "keepers_evm", label: "EVM protocol keepers (PegKeeper, Sky, Avantis)", entry: "keepers_evm/keeper_runner.mjs", runArgs: ["--poll-ms", "1000"], liveArmedKey: "KEEPER_LIVE_ARMED", gasAsset: "ETH" }),
  botSpec({ id: "evm_hidden_edges_bot", label: "EVM hidden edges (Firepit, Morpho PreLiq, Euler EVC)", entry: "evm_hidden_edges_bot/hidden_edges_runner.mjs", runArgs: ["--poll-ms", "1000"], liveArmedKey: "HIDDEN_EDGES_LIVE_ARMED", gasAsset: "ETH" }),
  botSpec({ id: "univ4_fluid_bot", label: "Uniswap v4 / Fluid / OEV bot", entry: "univ4_fluid_bot/univ4_fluid_runner.mjs", runArgs: ["--poll-ms", "3000"], liveArmedKey: "UNIV4_FLUID_LIVE_ARMED", gasAsset: "ETH" }),
  botSpec({ id: "oracle_rebase_bot", label: "Oracle-lag, rebase and Pendle bot", entry: "oracle_rebase_bot/oracle_rebase_runner.mjs", runArgs: ["--poll-ms", "1000"], liveArmedKey: "ORACLE_REBASE_LIVE_ARMED", gasAsset: "ETH" }),
  botSpec({ id: "pga_gas_optimizer", label: "PGA gas-auction calibrator", entry: "pga_gas_optimizer/pga_runner.mjs", runArgs: ["--poll-ms", "1000"], liveArmedKey: "PGA_LIVE_ARMED", statusFile: "fee_advisory.json", gasAsset: "HYPE" }),
  botSpec({ id: "sol_jito_bot", label: "Solana Jito flash-liq and LST scanner", entry: "sol_jito_bot/sol_jito_runner.mjs", runArgs: ["--poll-ms", "1000"], liveArmedKey: "SOL_JITO_LIVE_ARMED", hostProfile: "solana", gasAsset: "SOL" }),
  botSpec({ id: "stablecoin_depeg_bot", label: "Stablecoin depeg, StableSwap-NG and PSM scanner", entry: "stablecoin_depeg_bot/depeg_runner.mjs", runArgs: ["--poll-ms", "1000"], liveArmedKey: "STABLE_DEPEG_LIVE_ARMED", gasAsset: "ETH" }),
  botSpec({ id: "hypercore_evm_arb", label: "HyperEVM <-> HyperCore precompile and cross-pool lag arb radar", entry: "hypercore_evm_arb/hypercore_arb_runner.mjs", runArgs: ["--poll-ms", "1000"], liveArmedKey: "HYPERCORE_ARB_LIVE_ARMED", gasAsset: "HYPE" }),
  botSpec({ id: "meme_jito_bot", label: "Solana meme-launch Jito shadow bot (shadow only)", entry: "meme_jito_bot/meme_jito_runner.mjs", runArgs: ["--poll-ms", "1000"], liveArmedKey: "MEME_JITO_LIVE_ARMED", hostProfile: "solana", statusFile: null, gasStatusFile: "keeper_status.json", gasAsset: "SOL", inventoryDrainOnHalt: true, reduceOnlyRestart: true, reduceOnlyEnv: { MEME_JITO_ENTRIES_OFF: "1" } }),
]);

/**
 * The opt-in Wave 58 HyperEVM v3 bots. Each signs only when BOTH of its arming keys are "1" (the bots check the same pair),
 * keeps its state where its own code puts it (mev_bot/v3: state/paper/mev_bot_v3, shared by the two keepers with one HALT;
 * state/paper/mev_bot_atom), and reports HYPE gas in its status file. mev_bot_v3 reuses the v2.5 operator key and
 * APEX_MEV_LIVE_ARMED, so it never shares an instance with the sealed mev_bot (`exclusiveWith`). Disarmed, the Atom
 * solver writes atom_status.json and exits 0 (`idleExitWhenDisarmed`: IDLE_DISARMED, not a crash loop).
 */
function extendedFleetSpec(o) {
  return botSpec({ hostProfile: "tokyo", gasAsset: "HYPE", ...o, optIn: true });
}

export const V3_EXTENDED_FLEET = Object.freeze([
  extendedFleetSpec({ id: "mev_bot_v3", label: "HyperEVM v3 fast keeper (atomic V3 executor; replaces the sealed v2.5 mev_bot)", entry: "mev_bot/v3/v3_fast_keeper.mjs", runArgs: ["--poll-ms", "1000"], liveArmedKey: "APEX_MEV_V3_LIVE_ARMED", requiredArmedKeys: ["APEX_MEV_V3_LIVE_ARMED", "APEX_MEV_LIVE_ARMED"], stateDir: "mev_bot_v3", statusFile: "keeper_status.json", exclusiveWith: ["mev_bot"] }),
  extendedFleetSpec({ id: "mev_bot_felix_v3", label: "Felix CDP v3 WebSocket liquidation keeper (own gas-only hot wallet)", entry: "mev_bot/v3/v3_felix_ws_keeper.mjs", runArgs: ["--poll-ms", "1000"], liveArmedKey: "APEX_FELIX_LIVE_ARMED", requiredArmedKeys: ["APEX_FELIX_LIVE_ARMED", "APEX_MEV_V3_LIVE_ARMED"], stateDir: "mev_bot_v3", statusFile: "felix_v3_keeper_status.json" }),
  extendedFleetSpec({ id: "mev_bot_atom", label: "RedStone Atom OEV solver (sealed-bid liquidation auctions)", entry: "mev_bot/v3/atom_oev_solver.mjs", runArgs: [], liveArmedKey: "APEX_ATOM_OEV_LIVE_ARMED", requiredArmedKeys: ["APEX_ATOM_OEV_LIVE_ARMED", "APEX_MEV_V3_LIVE_ARMED"], stateDir: "mev_bot_atom", statusFile: "atom_status.json", idleExitWhenDisarmed: true }),
]);

/**
 * W69: the opt-in READ-ONLY feed sidecars of the Solana host (docs/solana_feed_sidecars.md). Neither signs, holds a key or
 * reads an arming flag: their env is an allowlist (buildReadOnlySidecarEnv: no `*_ARMED` variable at all, no secret name
 * but the relay's own provider x-token, no configured host key in any encoding), `allowLive` on them is a config error, and they take no gas
 * floor. Their deadman is the status heartbeat each rewrites every second (`heartbeat_ms`); a stale or dead sidecar only
 * degrades the bots to their safe path (sol_jito: poll fallback; a stale snapshot is refused, never priced).
 */
const SIDECAR_BASE_ENV = Object.freeze([/^(?:PATH|PATHEXT|HOME|USER|LOGNAME|LANG|LC_[A-Z]+|TZ|TMPDIR|TEMP|TMP|SYSTEMROOT|WINDIR|COMSPEC|USERPROFILE|NODE_ENV)$/i]);
function sidecarSpec(o) {
  // W69 r2: every sidecar states its bounded --once argv (an empty one ran the live loop until ONCE_TIMEOUT, exit 1)
  if (!Array.isArray(o.onceArgs) || o.onceArgs.length === 0) throw new Error(`fleet_supervisor: sidecar ${o.id} has no bounded onceArgs`);
  // W69 r3: and its CLOSED variable list (what it reads): each one set but refused fails the start (assertSolanaFeedWiring)
  if (!Array.isArray(o.envNames) || o.envNames.length === 0) throw new Error(`fleet_supervisor: sidecar ${o.id} has no closed envNames`);
  return Object.freeze({
    hostProfile: "solana",
    gasAsset: "SOL",
    heartbeatStaleMs: 15_000,
    ...o,
    stateDir: o.stateDir ?? o.id,
    runArgs: Object.freeze([...(o.runArgs ?? [])]),
    onceArgs: Object.freeze([...o.onceArgs]),
    liveArmedKey: null,
    requiredArmedKeys: Object.freeze([]),
    readOnlySidecar: true,
    optIn: true,
    envAllow: Object.freeze([...SIDECAR_BASE_ENV, ...o.envAllow]),
    envNames: Object.freeze([...(o.envNames ?? [])]),
    allowedSecretPatterns: Object.freeze([...(o.allowedSecretPatterns ?? [])]),
    ownEnvPatterns: Object.freeze([...(o.ownEnvPatterns ?? [])]),
  });
}

/**
 * W69 r2: the CLOSED list of variables the supervised relay reads (deploy/solana_laserstream_relay.mjs: relayArgvFromEnv's
 * settings, plus the endpoint / x-token it reads by name, DEFAULT_ENDPOINT_ENV / DEFAULT_X_TOKEN_ENV). Nothing else under
 * SOL_RELAY_* reaches it: a key-file path (SOL_RELAY_KEYFILE, _SIGNER_FILE, _ID_JSON, ...) has no reader there.
 */
export const SOL_RELAY_ENV_NAMES = Object.freeze([
  "SOL_RELAY_STREAM", "SOL_RELAY_EVENT_BUS_PORT", "SOL_RELAY_EVENT_BUS_SOCKET", "SOL_RELAY_PROGRAMS", "SOL_RELAY_ACCOUNTS",
  "SOL_RELAY_LOGS_MENTIONS", "SOL_RELAY_COMMITMENT", "SOL_RELAY_MEME_FEED", "SOL_RELAY_ENDPOINT", "SOL_RELAY_X_TOKEN",
]);
export const SOL_SNAPSHOT_WRITER_ENV_NAMES = Object.freeze(["SOL_JITO_SNAPSHOT_CONFIG", "SOL_JITO_SNAPSHOT_RPC_URLS", "SOL_JITO_POOL_SNAPSHOT_FILE"]);
const exactNames = (names) => new RegExp(`^(?:${names.join("|")})$`);

export const SOLANA_FEED_SIDECARS = Object.freeze([
  // --once: a bounded 1 s run of the same stream (relay --duration-sec), never an unbounded live relay that only ONCE_TIMEOUT ends.
  // The x-token is a header value, not a URL: it is an admitted secret NAME only, never an `ownEnvPatterns` credentialed URL.
  sidecarSpec({ id: "sol_laserstream_relay", label: "Solana LaserStream / Yellowstone relay (read-only push bus + meme feed)", entry: "deploy/solana_laserstream_relay.mjs", statusFile: "relay_status.json", onceArgs: ["--duration-sec", "1"], envNames: SOL_RELAY_ENV_NAMES, envAllow: [exactNames(SOL_RELAY_ENV_NAMES)], allowedSecretPatterns: [/^SOL_RELAY_X_TOKEN$/], ownEnvPatterns: [/^SOL_RELAY_ENDPOINT$/] }),
  sidecarSpec({ id: "sol_snapshot_writer", label: "Solana live pool snapshot writer (read-only RPC, atomic file)", entry: "sol_jito_bot/live_pool_snapshot_writer.mjs", statusFile: "writer_status.json", onceArgs: ["--once"], envNames: SOL_SNAPSHOT_WRITER_ENV_NAMES, envAllow: [exactNames(SOL_SNAPSHOT_WRITER_ENV_NAMES)], ownEnvPatterns: [/^SOL_JITO_SNAPSHOT_RPC_URLS$/] }),
]);
const SIDECAR_IDS = new Set(SOLANA_FEED_SIDECARS.map((b) => b.id));

// W69 r3 (#779, third round on this filter): a private key cannot be recognised by the SHAPE of a value. A 64-hex
// Yellowstone x-token and a 32-byte hex key are the same shape, and the encodings a key can hide in are unbounded, so the
// round-1 / round-2 hex, base58, base64 and byte-array regexes both refused real tokens (silently: the relay then ran
// without its x-token) and passed real keys (base64, the Sui keystore form, double URL-encoding, \u escapes, zero-width
// splits). The sidecar filter now compares against the signing keys THIS HOST actually configures:
//   1. collectHostKeyIndex() reads every signing key the parent env configures for any bot (inline *_PRIVATE_KEY / *_KEY /
//      mnemonic-named values, and the files behind *_PRIVATE_KEY_FILE / *_KEYPAIR_FILE / *_KEY_FILE / key-path names),
//      parses each into raw secret bytes (32-byte seed, 33-byte Sui flag || seed, 64-byte Solana keypair; from a Solana
//      JSON array, base58, hex, base64 / base64url, a suiprivkey bech32, a sui.keystore JSON array or a PKCS#8 PEM) and
//      builds fingerprints: each byte form in hex, base58, base64 and base64url (unpadded, so the padded form matches too),
//      its decimal byte list, and the suiprivkey bech32. The buffers are zeroed once the fingerprints exist; an unreadable
//      key file is recorded by NAME and skipped (the bot's own preflight refuses a missing key).
//   2. normalizedForms() unwraps a candidate value (NFKC, zero-width / format characters stripped, JSON \u / \x escapes,
//      %XX decoded, repeated up to SIDECAR_NORMALIZE_ROUNDS times) and adds lower-case, whitespace-free and +/space copies.
//   3. any fingerprint found as a SUBSTRING of any form refuses the value. Exact key bytes, so a token is never refused for
//      looking like a key, and a configured key is refused in every encoding fingerprinted.
// Only the shape checks that cannot be a token stay: a PEM private-key block, a suiprivkey1 bech32 string and a 12-24 word
// mnemonic (any case); plus a value naming a configured key FILE.
const SIDECAR_NORMALIZE_ROUNDS = 4;
const SIDECAR_MAX_KEY_FILE_BYTES = 64 * 1024;
const SIDECAR_MAX_KEY_SOURCES = 256;
const B58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz";
const B58_INDEX = new Map([...B58_ALPHABET].map((c, i) => [c, i]));
const BECH32_CHARSET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l";
const BECH32_GENERATOR = [0x3b6a57b2, 0x26508e6d, 0x1ea119fa, 0x3d4233dd, 0x2a1462b3];
const PKCS8_ED25519_PREFIX = Buffer.from("302e020100300506032b657004220420", "hex");
const SPKI_ED25519_PREFIX_LEN = 12;
// The variable names a bot reads a SIGNING key (or its file) from: <PREFIX>_PRIVATE_KEY[_FILE], APEX_SOL_KEYPAIR_FILE,
// APEX_SUI_PRIVATE_KEY[_FILE], MEME_JITO_PRIVATE_KEY[_FILE], *_RELAY_AUTH_KEY[_FILE], APEX_OPERATOR_KEY, *_SOLVER_KEY, ...
// Never a token / API-key / UUID name: only bytes that parse as a 32/33/64-byte key become fingerprints anyway.
const SIGNING_KEY_NAME_RE = /PRIVATE_?KEY|PRIV_?KEY|SECRET_?KEY|KEY_?PAIR|KEY_?STORE|MNEMONIC|SEED|SIGN(?:ER|ING)_?KEY|AUTH_?KEY|KEY_?(?:FILE|PATH)|(?:SIGNER|SIGNING|WALLET)_(?:FILE|PATH)|(?:^|_)KEYS?$/i;
// ... but an API key, access key, token, UUID or password is a provider credential, never read as a signing key: a 64-hex
// API key a sidecar legitimately carries in its RPC URL must not become a fingerprint
const NOT_SIGNING_KEY_NAME_RE = /API_?KEY|ACCESS_?KEY|(?:^|_)X_?TOKEN|(?:^|_)TOKEN(?:_|$)|UUID|PASS_?(?:WORD|PHRASE)/i;
const KEY_FILE_NAME_RE = /(?:FILE|PATH|KEY_?STORE)$/i;
const PEM_BLOCK_RE = /-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----/i;
const SUI_BECH32_RE = /suiprivkey1[0-9a-z]{20,}/gi; // the literal prefix is no token: refused even when not valid bech32
const SUI_BECH32_TEST_RE = /suiprivkey1[0-9a-z]{20,}/i;
const BIP39_SHAPED_MNEMONIC_RE = /(?<![A-Za-z])(?:[A-Za-z]{3,8}\s+){11,23}[A-Za-z]{3,8}(?![A-Za-z])/;
// invisible code points a key can be split with: Unicode format characters (ZWSP, ZWNJ, ZWJ, WJ, BOM, soft hyphen, bidi
// marks, ...), the combining grapheme joiner, Hangul fillers and variation selectors
const INVISIBLE_RE = /[\p{Cf}͏ᅟᅠㅤﾠ︀-️\u{E0100}-\u{E01EF}]/gu;
const ESCAPE_RE = /\\u\{([0-9a-fA-F]{1,6})\}|\\u([0-9a-fA-F]{4})|\\x([0-9a-fA-F]{2})/g;
const KEY_TOKEN_RE = /(?:0x)?[0-9A-Za-z+/_-]{40,}={0,2}/g;

function base58Encode(bytes) {
  const digits = [0];
  for (const byte of bytes) {
    let carry = byte;
    for (let i = 0; i < digits.length; i += 1) {
      carry += digits[i] << 8;
      digits[i] = carry % 58;
      carry = Math.floor(carry / 58);
    }
    while (carry > 0) {
      digits.push(carry % 58);
      carry = Math.floor(carry / 58);
    }
  }
  let out = "";
  for (let i = 0; i < bytes.length && bytes[i] === 0; i += 1) out += "1";
  for (let i = digits.length - 1; i >= 0; i -= 1) out += B58_ALPHABET[digits[i]];
  return out;
}

function base58Decode(text) {
  if (!text || text.length > 128) return null;
  const bytes = [0];
  for (const ch of text) {
    let carry = B58_INDEX.get(ch);
    if (carry === undefined) return null;
    for (let i = 0; i < bytes.length; i += 1) {
      carry += bytes[i] * 58;
      bytes[i] = carry & 0xff;
      carry >>= 8;
    }
    while (carry > 0) {
      bytes.push(carry & 0xff);
      carry >>= 8;
    }
  }
  for (let i = 0; i < text.length && text[i] === "1"; i += 1) bytes.push(0);
  const out = Buffer.from(bytes.reverse());
  bytes.fill(0);
  return out;
}

function bech32Polymod(values) {
  let chk = 1;
  for (const value of values) {
    const top = chk >>> 25;
    chk = ((chk & 0x1ffffff) << 5) ^ value;
    for (let i = 0; i < 5; i += 1) if ((top >>> i) & 1) chk ^= BECH32_GENERATOR[i];
  }
  return chk >>> 0;
}

function convertBits(data, fromBits, toBits, pad) {
  let acc = 0;
  let bits = 0;
  const out = [];
  const max = (1 << toBits) - 1;
  for (const value of data) {
    acc = ((acc << fromBits) | value) & 0xffff;
    bits += fromBits;
    while (bits >= toBits) {
      bits -= toBits;
      out.push((acc >> bits) & max);
    }
  }
  if (pad && bits > 0) out.push((acc << (toBits - bits)) & max);
  return out;
}

/** The bech32 string (Sui `suiprivkey`) of a payload; lower case. */
function bech32Encode(hrp, payload) {
  const words = convertBits(payload, 8, 5, true);
  const hrpExpanded = [...[...hrp].map((c) => c.charCodeAt(0) >> 5), 0, ...[...hrp].map((c) => c.charCodeAt(0) & 31)];
  const polymod = bech32Polymod([...hrpExpanded, ...words, 0, 0, 0, 0, 0, 0]) ^ 1;
  const checksum = Array.from({ length: 6 }, (_, i) => (polymod >>> (5 * (5 - i))) & 31);
  return `${hrp}1${[...words, ...checksum].map((w) => BECH32_CHARSET[w]).join("")}`;
}

/** The payload bytes of a bech32 string (checksum not verified: a configured key is parsed, not validated), or null. */
function bech32Payload(text) {
  const lower = String(text).toLowerCase();
  const sep = lower.lastIndexOf("1");
  if (sep < 1 || lower.length - sep < 8) return null;
  const words = [];
  for (const ch of lower.slice(sep + 1, -6)) {
    const w = BECH32_CHARSET.indexOf(ch);
    if (w < 0) return null;
    words.push(w);
  }
  return Buffer.from(convertBits(words, 5, 8, false));
}

/** Decodes one token (hex, base58, base64 / base64url) into every 32 / 33 / 64-byte reading it has. */
function keyBytesFromToken(token, out) {
  const t = String(token).trim();
  const hex = t.replace(/^0x/i, "");
  if (/^[0-9a-fA-F]+$/.test(hex) && (hex.length === 64 || hex.length === 66 || hex.length === 128)) out.push(Buffer.from(hex, "hex"));
  const b58 = base58Decode(t);
  if (b58) {
    if (b58.length === 32 || b58.length === 64) out.push(b58);
    else b58.fill(0);
  }
  if (/^[A-Za-z0-9+/_-]+={0,2}$/.test(t)) {
    const b64 = Buffer.from(t.replace(/-/g, "+").replace(/_/g, "/"), "base64");
    if (b64.length === 32 || b64.length === 33 || b64.length === 64) out.push(b64);
    else b64.fill(0);
  }
}

function keyBytesFromJson(value, out, depth = 0) {
  if (depth > 6 || out.length > SIDECAR_MAX_KEY_SOURCES) return;
  if (Array.isArray(value)) {
    if ((value.length === 32 || value.length === 64) && value.every((n) => Number.isInteger(n) && n >= 0 && n <= 255)) {
      out.push(Buffer.from(value));
      return;
    }
    for (const v of value) keyBytesFromJson(v, out, depth + 1);
  } else if (value && typeof value === "object") {
    for (const v of Object.values(value)) keyBytesFromJson(v, out, depth + 1);
  } else if (typeof value === "string") {
    keyBytesFromText(value, out, depth + 1);
  }
}

/** Every raw key reading of a key's text (an inline value or a key file's content). Never throws. */
function keyBytesFromText(text, out, depth = 0) {
  const t = String(text ?? "").trim();
  if (!t || t.length > SIDECAR_MAX_KEY_FILE_BYTES) return;
  if (PEM_BLOCK_RE.test(t)) {
    try {
      const d = createPrivateKey(t).export({ format: "jwk" }).d;
      if (d) out.push(Buffer.from(d, "base64url"));
    } catch {
      // not a key node:crypto reads: the PEM shape check still refuses the block itself
    }
  }
  if (depth < 6 && /^[[{"]/.test(t)) {
    try {
      keyBytesFromJson(JSON.parse(t), out, depth);
    } catch {
      // not JSON: the token scan below still reads it
    }
  }
  for (const m of t.matchAll(SUI_BECH32_RE)) {
    const p = bech32Payload(m[0]);
    if (p && p.length === 33) out.push(p);
    else p?.fill(0);
  }
  for (const m of t.matchAll(KEY_TOKEN_RE)) keyBytesFromToken(m[0], out);
}

const ed25519PublicKey = (seed) => {
  const der = Buffer.concat([PKCS8_ED25519_PREFIX, seed]);
  try {
    return Buffer.from(createPublicKey(createPrivateKey({ key: der, format: "der", type: "pkcs8" })).export({ format: "der", type: "spki" }).subarray(SPKI_ED25519_PREFIX_LEN));
  } catch {
    return null;
  } finally {
    der.fill(0);
  }
};

/** The fingerprints of one raw key: its seed, Sui flag || seed and 64-byte keypair forms, each in every encoding. */
function addKeyFingerprints(raw, fingerprints) {
  const forms = [];
  const seed = Buffer.from(raw.length === 33 ? raw.subarray(1) : raw.subarray(0, 32));
  const pub = ed25519PublicKey(seed);
  forms.push(seed, Buffer.concat([Buffer.from([0]), seed]));
  if (pub) forms.push(Buffer.concat([seed, pub]));
  if (raw.length === 33 || raw.length === 64) forms.push(Buffer.from(raw));
  for (const f of forms) {
    fingerprints.add(f.toString("hex"));
    fingerprints.add(base58Encode(f));
    fingerprints.add(f.toString("base64").replace(/=+$/, ""));
    fingerprints.add(f.toString("base64url"));
    fingerprints.add([...f].join(","));
    if (f.length === 33) fingerprints.add(bech32Encode("suiprivkey", f));
  }
  for (const f of forms) f.fill(0);
  seed.fill(0);
  pub?.fill(0);
}

/**
 * W69 r3: the signing keys the host configures for ANY bot, as fingerprints. `exclude` = names never read as a key (the
 * sidecars' own variables). Returns { fingerprints, keyFiles, keys, unreadable }: `keys` counts the parsed key readings,
 * `unreadable` lists the NAMES whose key file could not be read (never a path or a value). Never throws.
 */
export function collectHostKeyIndex(parentEnv, { exclude = [], cwd = process.cwd(), readFile = (p) => fs.readFileSync(p) } = {}) {
  const fingerprints = new Set();
  const keyFiles = new Set();
  const unreadable = [];
  const allRaws = [];
  let keys = 0;
  const skip = new Set(exclude.map((n) => String(n).toUpperCase()));
  const readKeyFile = (name, p) => {
    const resolved = path.resolve(cwd, p);
    keyFiles.add(process.platform === "win32" ? resolved.toLowerCase() : resolved);
    let buf = null;
    try {
      buf = readFile(resolved);
      if (buf.length > SIDECAR_MAX_KEY_FILE_BYTES) {
        unreadable.push(name);
        return null;
      }
      return buf.toString("utf8");
    } catch {
      unreadable.push(name);
      return null;
    } finally {
      buf?.fill?.(0);
    }
  };
  for (const [name, value] of Object.entries(parentEnv ?? {})) {
    if (value === undefined || value === null) continue;
    const up = String(name).toUpperCase();
    if (skip.has(up) || !SIGNING_KEY_NAME_RE.test(up) || NOT_SIGNING_KEY_NAME_RE.test(up)) continue;
    const text = String(value).trim();
    if (!text) continue;
    const raws = [];
    if (KEY_FILE_NAME_RE.test(up)) {
      const content = readKeyFile(name, text);
      if (content !== null) keyBytesFromText(content, raws);
    } else {
      keyBytesFromText(text, raws);
      // an inline-named variable that holds a path (APEX_SUI_KEYSTORE=/root/.sui/sui.keystore) is read as one
      if (raws.length === 0 && !/[\r\n]/.test(text) && /[\\/]/.test(text) && !text.includes("://")) {
        const content = readKeyFile(name, text);
        if (content !== null) keyBytesFromText(content, raws);
      }
    }
    allRaws.push(...raws);
  }
  // A key file can hold its PUBLIC key too ({"publicKey": "<base58>", ...}); a public key is no secret and a sidecar may
  // name it (SOL_RELAY_ACCOUNTS = the bot's own wallet), so a 32-byte reading equal to any derived public key is dropped.
  const publicKeys = new Set();
  for (const raw of allRaws) {
    const seed = raw.length === 33 ? raw.subarray(1) : raw.subarray(0, 32);
    const seedCopy = Buffer.from(seed);
    const pub = ed25519PublicKey(seedCopy);
    seedCopy.fill(0);
    if (pub) publicKeys.add(pub.toString("hex"));
    pub?.fill(0);
    if (raw.length === 64) publicKeys.add(raw.subarray(32).toString("hex"));
  }
  for (const raw of allRaws.slice(0, SIDECAR_MAX_KEY_SOURCES)) {
    if (raw.length === 32 && publicKeys.has(raw.toString("hex"))) continue;
    addKeyFingerprints(raw, fingerprints);
    keys += 1;
  }
  for (const raw of allRaws) raw.fill(0);
  // ... and no fingerprint may match a public key's text either: the base58 of a 32-byte public key also decodes as base64
  // to 33 bytes, whose base64 fingerprint IS that public key's text
  const publicTexts = [];
  for (const hex of publicKeys) {
    const pub = Buffer.from(hex, "hex");
    for (const t of [hex, base58Encode(pub), pub.toString("base64"), pub.toString("base64url"), [...pub].join(",")]) publicTexts.push(t, t.toLowerCase());
  }
  for (const fp of [...fingerprints]) if (publicTexts.some((t) => t.includes(fp))) fingerprints.delete(fp);
  return { fingerprints, keyFiles, keys, unreadable, cwd };
}

function tolerantUrlDecode(s) {
  return s.replace(/(?:%[0-9a-fA-F]{2})+/g, (m) => {
    try {
      return decodeURIComponent(m);
    } catch {
      return m.replace(/%([0-9a-fA-F]{2})/g, (e, h) => (parseInt(h, 16) < 0x80 ? String.fromCharCode(parseInt(h, 16)) : e));
    }
  });
}

function unescapeOnce(s) {
  return s.replace(ESCAPE_RE, (m, cp, u, x) => {
    const n = parseInt(cp ?? u ?? x, 16);
    if (cp !== undefined) return n <= 0x10ffff ? String.fromCodePoint(n) : m;
    return String.fromCharCode(n);
  });
}

/**
 * Every form a value can hide a key in, unwrapped: NFKC, invisible characters stripped, \u / \x escapes, %XX (one level
 * per round, up to SIDECAR_NORMALIZE_ROUNDS), each also lower-case, whitespace / control-free, and with + and space swapped.
 */
export function normalizedForms(value) {
  const unwrapped = new Set();
  let cur = String(value ?? "");
  for (let round = 0; round <= SIDECAR_NORMALIZE_ROUNDS; round += 1) {
    unwrapped.add(cur);
    const next = tolerantUrlDecode(unescapeOnce(cur.normalize("NFKC").replace(INVISIBLE_RE, "")));
    if (next === cur) break;
    cur = next;
  }
  const out = new Set();
  for (const f of unwrapped) {
    for (const g of [f, f.replace(/[\s\p{Cc}]+/gu, ""), f.replace(/ /g, "+"), f.replace(/\+/g, " ")]) {
      out.add(g);
      out.add(g.toLowerCase());
    }
  }
  return [...out];
}

/**
 * Why a sidecar value must not reach the child, or null: CONFIGURED_SIGNING_KEY (a host key, any fingerprinted encoding),
 * KEY_FILE_PATH (names a configured key file), PEM_PRIVATE_KEY, SUI_PRIVATE_KEY, MNEMONIC. A reason code only, never the value.
 */
export function sidecarKeyMaterialReason(value, keyIndex = null) {
  const s = String(value ?? "");
  if (!s.trim()) return null;
  const forms = normalizedForms(s);
  if (keyIndex && keyIndex.fingerprints.size > 0) {
    for (const f of forms) for (const fp of keyIndex.fingerprints) if (f.includes(fp)) return "CONFIGURED_SIGNING_KEY";
  }
  if (keyIndex && keyIndex.keyFiles.size > 0) {
    for (const piece of s.split(/[,;\s]+/)) {
      if (!piece) continue;
      const p = path.resolve(keyIndex.cwd ?? process.cwd(), piece);
      if (keyIndex.keyFiles.has(process.platform === "win32" ? p.toLowerCase() : p)) return "KEY_FILE_PATH";
    }
  }
  for (const f of forms) {
    if (PEM_BLOCK_RE.test(f)) return "PEM_PRIVATE_KEY";
    if (SUI_BECH32_TEST_RE.test(f)) return "SUI_PRIVATE_KEY";
    if (BIP39_SHAPED_MNEMONIC_RE.test(f)) return "MNEMONIC";
  }
  return null;
}

/** True when `value` holds private-key material: a configured host key (with `keyIndex`), a PEM, a suiprivkey or a mnemonic. */
export function containsPrivateKeyMaterial(value, keyIndex = null) {
  return sidecarKeyMaterialReason(value, keyIndex) !== null;
}

const SIDECAR_OWN_ENV_NAMES = () => SOLANA_FEED_SIDECARS.flatMap((s) => s.envNames);

/**
 * The whole env of a read-only sidecar: allowlisted names only, then (whatever the allowlist says) no arming flag of any
 * kind, no secret-named variable outside `allowedSecretPatterns`, and no private-key material (sidecarKeyMaterialReason,
 * against the host's own configured keys). The sidecar's OWN closed list (`envNames`) takes no other shape check: a token or
 * an endpoint is never refused for its shape. Every other allowlisted name (PATH, HOME, ...) also keeps the generic
 * isSecretEnvValue filter. `rejected` (optional array) receives { name, reason } for each own variable refused; `keyIndex`
 * reuses a collectHostKeyIndex() result. Plus the supervisor's own markers and the sidecar's state directory.
 */
export function buildReadOnlySidecarEnv(parentEnv, spec, { rejected = null, keyIndex = null } = {}) {
  const env = {};
  const matches = (list, name) => list.some((re) => re.test(name));
  const ownNames = new Set(spec.envNames ?? []);
  const index = keyIndex ?? collectHostKeyIndex(parentEnv, { exclude: SIDECAR_OWN_ENV_NAMES(), cwd: spec.cwd ?? process.cwd() });
  const refuse = (k, reason) => {
    if (ownNames.has(k) && Array.isArray(rejected)) rejected.push({ name: k, reason });
  };
  for (const [k, v] of Object.entries(parentEnv ?? {})) {
    if (v === undefined || v === null) continue;
    const up = k.toUpperCase();
    const val = String(v);
    if (ARMED_KEY_RE.test(up) || up === FLEET_ARM_ENV || FLEET_ALERT_ENV_RE.test(up) || /ARMED/.test(up)) continue;
    if (!matches(spec.envAllow, k)) continue;
    if (CHILD_TELEGRAM_KEY_RE.test(up)) continue;
    if (TELEGRAM_BOT_TOKEN_VALUE_RE.test(val)) {
      refuse(k, "TELEGRAM_TOKEN");
      continue;
    }
    if (isSecretEnvName(up) && !matches(spec.allowedSecretPatterns, up)) {
      refuse(k, "SECRET_NAME");
      continue;
    }
    const keyReason = sidecarKeyMaterialReason(val, index);
    if (keyReason) {
      refuse(k, keyReason);
      continue;
    }
    if (!ownNames.has(k) && isSecretEnvValue(val) && !(val.includes("://") && matches(spec.ownEnvPatterns, up)) && !matches(spec.allowedSecretPatterns, up)) continue;
    env[k] = val;
  }
  env.APEX_FLEET_SUPERVISED = "1";
  env.APEX_FLEET_BOT_ID = String(spec.id);
  if (spec.stateDir) env.APEX_FLEET_STATE_DIR = String(spec.stateDir);
  return env;
}

/**
 * W69 (fail closed at start): an eu-solana-push host must be wired consistently. The snapshot writer needs its config and
 * output file, and it must be the file's only writer (the bot's in-process refresh, SOL_JITO_LIVE_SNAPSHOT_CONFIG_FILE,
 * writes the same file), and it is pointless with the bot's producer off (SOL_JITO_PRODUCER=0); a relay serving sol_jito_bot
 * must serve the bus the bot reads. W69 r2: each side of the bus is parsed into a typed descriptor ({kind:"port", port} with
 * port 1..65535, or {kind:"socket", path} resolved against the root) and they must be equal in kind and value; both _PORT
 * and _SOCKET on one side, a bad port, or no bus at all on a relay + sol_jito_bot host is refused. Returns the wiring.
 * W69 r3 (refuse loudly, never drop silently): for each enabled sidecar, a variable of its closed list (`envNames`) that is
 * set but would not reach the child (key material, a key-file path, a Telegram token, any filter) is a ConfigError naming
 * the VARIABLE and the reason code, never the value; the relay needs SOL_RELAY_ENDPOINT, the writer needs
 * SOL_JITO_SNAPSHOT_RPC_URLS, and a relay feeding sol_jito_bot needs SOL_RELAY_PROGRAMS or SOL_RELAY_ACCOUNTS (a relay
 * subscribed to nothing publishes only slot heartbeats). `wiring.hostKeys` reports how many host signing keys were
 * fingerprinted and which key-file variables could not be read (names only; the bots' own preflight refuses a missing key).
 */
export function assertSolanaFeedWiring(cfg, env = process.env) {
  const on = (id) => cfg.bots.some((b) => b.id === id && b.enabled && b.deployed);
  const v = (k) => (env?.[k] === undefined || env?.[k] === null ? "" : String(env[k]).trim());
  const root = cfg.root ?? process.cwd();
  const busOf = (prefix) => {
    const port = v(`${prefix}_PORT`);
    const socket = v(`${prefix}_SOCKET`);
    if (port && socket) throw new ConfigError(`${prefix}_PORT and ${prefix}_SOCKET are both set: set one`);
    if (port) {
      const n = /^\d{1,5}$/.test(port) ? Number(port) : NaN;
      if (!(n >= 1 && n <= 65_535)) throw new ConfigError(`${prefix}_PORT must be an integer port in 1..65535`);
      return Object.freeze({ kind: "port", port: n });
    }
    return socket ? Object.freeze({ kind: "socket", path: path.resolve(root, socket) }) : null;
  };
  const relay = on("sol_laserstream_relay");
  const writer = on("sol_snapshot_writer");
  const bot = on("sol_jito_bot");
  const sidecars = cfg.bots.filter((b) => b.readOnlySidecar === true && b.enabled && b.deployed);
  let hostKeys = null;
  if (sidecars.length > 0) {
    const keyIndex = collectHostKeyIndex(env, { exclude: SIDECAR_OWN_ENV_NAMES(), cwd: root });
    hostKeys = Object.freeze({ keys: keyIndex.keys, unreadable: Object.freeze([...keyIndex.unreadable].sort()) });
    for (const sc of sidecars) {
      const rejected = [];
      const childEnv = buildReadOnlySidecarEnv(env ?? {}, sc, { rejected, keyIndex });
      const why = new Map(rejected.map((r) => [r.name, r.reason]));
      const lost = (sc.envNames ?? []).filter((k) => v(k) !== "" && childEnv[k] !== String(env[k]));
      if (lost.length > 0) {
        const list = lost.map((k) => `${k} (${why.get(k) ?? "FILTERED"})`).join(", ");
        throw new ConfigError(`${sc.id}: ${list} is set but refused, so the sidecar would start without it: remove the key material / key path from it (the value is never logged)`);
      }
    }
    keyIndex.fingerprints.clear();
  }
  if (relay && !v("SOL_RELAY_ENDPOINT")) throw new ConfigError("sol_laserstream_relay needs SOL_RELAY_ENDPOINT (its LaserStream / Yellowstone endpoint)");
  if (writer && !v("SOL_JITO_SNAPSHOT_RPC_URLS")) throw new ConfigError("sol_snapshot_writer needs SOL_JITO_SNAPSHOT_RPC_URLS (its read-only RPC list)");
  if (relay && bot && !v("SOL_RELAY_PROGRAMS") && !v("SOL_RELAY_ACCOUNTS")) {
    throw new ConfigError("the relay feeds sol_jito_bot but subscribes to nothing (SOL_RELAY_PROGRAMS and SOL_RELAY_ACCOUNTS unset): it would publish slot heartbeats only, never an account delta");
  }
  const wiring = { relay, writer, relayBus: relay ? busOf("SOL_RELAY_EVENT_BUS") : null, botBus: bot && (relay || writer) ? busOf("SOL_JITO_EVENT_BUS") : null, hostKeys };
  if (writer) {
    if (!v("SOL_JITO_SNAPSHOT_CONFIG") || !v("SOL_JITO_POOL_SNAPSHOT_FILE")) throw new ConfigError("sol_snapshot_writer needs SOL_JITO_SNAPSHOT_CONFIG and SOL_JITO_POOL_SNAPSHOT_FILE");
    if (v("SOL_JITO_LIVE_SNAPSHOT_CONFIG_FILE")) throw new ConfigError("sol_snapshot_writer and SOL_JITO_LIVE_SNAPSHOT_CONFIG_FILE would both write the snapshot file: unset the bot's in-process refresh");
    if (bot && v("SOL_JITO_PRODUCER") === "0") throw new ConfigError("sol_snapshot_writer feeds sol_jito_bot's producer, but SOL_JITO_PRODUCER=0 turns it off: unset it or drop the writer");
  }
  if (relay && bot) {
    const a = wiring.relayBus;
    const b = wiring.botBus;
    if (!a || !b) throw new ConfigError("the relay and sol_jito_bot both run but SOL_RELAY_EVENT_BUS_* / SOL_JITO_EVENT_BUS_* is unset: the bot would silently poll");
    if (a.kind !== b.kind || (a.kind === "port" ? a.port !== b.port : !samePath(a.path, b.path))) {
      throw new ConfigError("SOL_JITO_EVENT_BUS_PORT / _SOCKET must equal the relay's SOL_RELAY_EVENT_BUS_PORT / _SOCKET (same kind and value)");
    }
  }
  return wiring;
}

const ARMED_KEY_RE = /(?:^|_)ARMED$/i;
const EXTRA_ARMED_KEYS = [FLEET_ARM_ENV, "APEX_JITO_LIVE_ARMED", "APEX_FELIX_LIVE_ARMED", "APEX_DEPLOY_ARMED"];
const ALL_ARMED_KEYS = Object.freeze([...new Set([...[...FLEET, ...V3_EXTENDED_FLEET].flatMap((b) => b.requiredArmedKeys), ...EXTRA_ARMED_KEYS])]);
// The bots whose own code fixes their state directory under <root>/state/paper (the supervisor must watch that one).
const FIXED_STATE_DIR_BOTS = new Set(["mev_bot", ...V3_EXTENDED_FLEET.map((b) => b.id)]);

for (const spec of [...FLEET, ...V3_EXTENDED_FLEET]) {
  // fail closed at load: a production bot without a secret policy would receive every sibling's keys
  if (!spec.allowedSecretPatterns || !spec.ownEnvPatterns) throw new Error(`fleet_supervisor: ${spec.id} has no child secret policy`);
}
if (new Set([...FLEET, ...V3_EXTENDED_FLEET, ...SOLANA_FEED_SIDECARS].map((b) => b.id)).size !== FLEET.length + V3_EXTENDED_FLEET.length + SOLANA_FEED_SIDECARS.length) {
  throw new Error("fleet_supervisor: duplicate bot id across FLEET and V3_EXTENDED_FLEET");
}

// ------------------------------------------------------------------------------------------------------------------
// Environment hardening
// ------------------------------------------------------------------------------------------------------------------
/**
 * The fleet-wide arming flag is armed only by exactly "1" in every spelling it appears (any other non-empty, non-"0" value is
 * flagged, ignored). Linux env names are case-sensitive: an env file's `apex_fleet_live_armed=1` next to compose's pinned
 * APEX_FLEET_LIVE_ARMED=0 is two spellings that disagree, which never arms (CONFLICTING_CASE_IGNORED), whatever their order.
 */
export function fleetArmedFromEnv(env = process.env) {
  const seen = new Set();
  for (const [k, v] of Object.entries(env ?? {})) {
    if (v !== undefined && v !== null && k.toUpperCase() === FLEET_ARM_ENV) seen.add(v);
  }
  if (seen.size > 1) return { armed: false, note: "CONFLICTING_CASE_IGNORED" };
  const raw = seen.size === 1 ? [...seen][0] : undefined;
  const armed = raw === "1";
  const note = raw === undefined || raw === "" || raw === "0" || armed ? null : "NON_BINARY_VALUE_IGNORED";
  return { armed, note };
}

export const STATE_ROOT_RELOCATED_NOTE = "STATE_ROOT_RELOCATED_DISARMED";

/** True when the config's state root is not <root>/state/paper (a hand-built cfg without the flag is judged by its paths). */
export function isStateRootRelocated(cfg) {
  if (!cfg) return false;
  if (typeof cfg.stateRootRelocated === "boolean") return cfg.stateRootRelocated;
  return Boolean(cfg.root && cfg.stateRoot) && path.relative(path.join(cfg.root, "state", "paper"), cfg.stateRoot) !== "";
}

/**
 * The fleet arming decision for this config (W62 review P1-2). The lock and the host lease are per state root, so two
 * supervisors with different roots could otherwise put two fleets on one key: a relocated state root is for soaks only and
 * is FORCED disarmed (note STATE_ROOT_RELOCATED_DISARMED) whatever the environment says.
 */
export function effectiveFleetArm(cfg, env = process.env) {
  const arm = fleetArmedFromEnv(env);
  return isStateRootRelocated(cfg) ? { armed: false, note: STATE_ROOT_RELOCATED_NOTE } : arm;
}

/** Arming keys (fleet flag or any `*_ARMED`) holding anything but "" / "0": a spawning mode under a relocated root refuses them. */
export function armingKeysSet(env = process.env) {
  const out = [];
  for (const [k, v] of Object.entries(env ?? {})) {
    if (v === undefined || v === null) continue;
    const s = String(v).trim();
    if ((ARMED_KEY_RE.test(k) || k.toUpperCase() === FLEET_ARM_ENV) && s !== "" && s !== "0") out.push(k);
  }
  return out.sort();
}

/** Every arming key a bot needs, upper-cased:its own `liveArmedKey` plus any `requiredArmedKeys` (the v3 bots' pairs). */
function requiredArmedKeysOf(spec) {
  if (!spec) return [];
  const keys = [spec.liveArmedKey, ...(Array.isArray(spec.requiredArmedKeys) ? spec.requiredArmedKeys : [])];
  return [...new Set(keys.filter(Boolean).map((k) => String(k).toUpperCase()))];
}

/**
 * The environment one child receives. Every `*_ARMED` key from the parent is stripped; every known fleet key (plus any
 * the parent had) is set to "0". The bot's arming keys become "1" (all of them, or none) only when the fleet flag is
 * armed, the bot opted in (`allowLive === true`) and the parent's value for EVERY required key is exactly "1" in every
 * spelling it appears. Every other variable passes the per-bot secret filter (childEnvAdmits, SAFETY CONTRACT 4).
 */
export function buildChildEnv(parentEnv, spec, { fleetLiveArmed = false } = {}) {
  if (spec && spec.readOnlySidecar === true) return buildReadOnlySidecarEnv(parentEnv, spec);
  const env = {};
  const seen = new Map();
  const policy = childSecretPolicy(spec);
  for (const [k, v] of Object.entries(parentEnv ?? {})) {
    if (v === undefined || v === null || FLEET_ALERT_ENV_RE.test(k)) continue; // the alert topic / token stay with the supervisor
    if (ARMED_KEY_RE.test(k)) {
      const up = k.toUpperCase();
      if (!seen.has(up)) seen.set(up, new Set());
      seen.get(up).add(String(v));
    } else if (childEnvAdmits(k, String(v), policy)) env[k] = String(v);
  }
  const required = requiredArmedKeysOf(spec);
  for (const k of ALL_ARMED_KEYS) env[k] = "0";
  for (const k of seen.keys()) env[k] = "0";
  for (const k of required) env[k] = "0";
  const exactlyOne = (k) => {
    const values = seen.get(k);
    return Boolean(values) && values.size === 1 && values.has("1");
  };
  if (fleetLiveArmed === true && spec && spec.allowLive === true && required.length > 0 && required.every(exactlyOne)) {
    for (const k of required) env[k] = "1";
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
  deadmanWindowMs: 3_600_000,
  maxDeadmanStopsInWindow: 10,
  deadmanRecoveryMs: 900_000,
  backoffBaseMs: 1_000,
  backoffMaxMs: 60_000,
  stableRunMs: 60_000,
  heartbeatStaleMs: 120_000,
  heartbeatGraceMs: 60_000,
  // 0 = strict (the default): an ARMED bot with no fresh gas reading is halted at once, before its first spawn too.
  // An owner sets it in --config (with allowLive) so an armed bot may start and publish its first reading: gasGraceCovers().
  gasTelemetryGraceMs: 0,
  drainDeadlineMs: DEFAULT_DRAIN_DEADLINE_MS,
  diskMinFreeBytes: DEFAULT_DISK_FREE_MIN_BYTES,
  diskCheckIntervalMs: 60_000,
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
  deadmanWindowMs: [100, 86_400_000],
  maxDeadmanStopsInWindow: [2, 1_000],
  deadmanRecoveryMs: [0, 86_400_000],
  backoffBaseMs: [10, 600_000],
  backoffMaxMs: [10, 3_600_000],
  stableRunMs: [100, 3_600_000],
  heartbeatStaleMs: [100, 3_600_000],
  heartbeatGraceMs: [0, 3_600_000],
  gasTelemetryGraceMs: [0, 600_000],
  drainDeadlineMs: [50, 1_860_000],
  diskMinFreeBytes: [0, 1_099_511_627_776],
  diskCheckIntervalMs: [10, 3_600_000],
  statusIntervalMs: [10, 300_000],
  eventsMaxBytes: [512, 256 * 1024 * 1024],
  eventsKeep: [1, 20],
  onceTimeoutMs: [100, 3_600_000],
});

const BOT_ID_RE = /^[a-z0-9_]{1,48}$/;
const ARG_RE = /^[A-Za-z0-9_.,:=@%+/\\-]{1,200}$/;
const BOT_OVERRIDE_KEYS = ["enabled", "allowLive", "runArgs", "onceArgs", "heartbeatStaleMs", "drainDeadlineMs"];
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

const samePath = (a, b) => path.relative(a, b) === "";

/**
 * The real path of `p` as far as it exists: the nearest existing ancestor is resolved through every symlink, junction and
 * 8.3 short name (realpath.native), and the not-yet-created tail is joined back on. A dangling link, a link loop or any
 * error but "absent" is a ConfigError (fail closed: a state root that cannot be placed is refused).
 */
function realPathNearest(p) {
  let cur = path.resolve(p);
  const tail = [];
  for (;;) {
    try {
      const real = fs.realpathSync.native(cur);
      return tail.length ? path.join(real, ...tail.reverse()) : real;
    } catch (e) {
      const code = (e && e.code) || "EIO";
      let dangling = false;
      try {
        fs.lstatSync(cur);
        dangling = true; // the entry exists but cannot be resolved: a dangling link or a loop
      } catch {
        /* absent: keep walking up */
      }
      if (dangling || (code !== "ENOENT" && code !== "ENOTDIR")) throw new ConfigError(`the state root cannot be resolved (${scrubSecrets(code)})`);
      const parent = path.dirname(cur);
      if (parent === cur) return path.resolve(p);
      tail.push(path.basename(cur));
      cur = parent;
    }
  }
}

/**
 * W62 review P2: where a non-default state root may live, judged on REAL paths (a symlink, junction or short name into the
 * checkout resolves before the check). Never the repository root or a folder that contains it, never the real state/paper
 * through another name, and inside <root>/state only under state/soak/ (state itself, state/paper, state/mainnet and
 * state/testnet are refused). Outside the checkout anything else is allowed (a temp folder for a soak).
 */
function assertRelocatedStateRootSafe(root, stateRoot) {
  const realRoot = realPathNearest(root);
  const realState = realPathNearest(stateRoot);
  if (samePath(realRoot, realState) || within(realState, realRoot)) {
    throw new ConfigError("the state root cannot be the repository root or a folder that contains it");
  }
  const stateDir = path.join(realRoot, "state");
  const paper = path.join(stateDir, "paper");
  if (samePath(paper, realState) || within(paper, realState)) {
    throw new ConfigError("the state root cannot be inside state/paper (it would nest inside the real fleet's bot folders)");
  }
  if (samePath(stateDir, realState) || (within(stateDir, realState) && !within(path.join(stateDir, "soak"), realState))) {
    throw new ConfigError("inside the checkout's state/ folder a state root must be under state/soak/");
  }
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

function resolveBot(spec, override, { root, stateRoot, relocated, only, tunables }) {
  if (!spec || typeof spec.id !== "string" || !BOT_ID_RE.test(spec.id)) throw new ConfigError(`invalid bot id: ${scrubSecrets(String(spec && spec.id))}`);
  const ov = override ?? {};
  for (const k of Object.keys(ov)) if (!BOT_OVERRIDE_KEYS.includes(k)) throw new ConfigError(`bot ${spec.id}: unsupported override "${scrubSecrets(k)}"`);
  for (const k of ["enabled", "allowLive"]) if (ov[k] !== undefined && typeof ov[k] !== "boolean") throw new ConfigError(`bot ${spec.id}: ${k} must be a boolean`);
  if (spec.readOnlySidecar === true && ov.allowLive !== undefined) throw new ConfigError(`${spec.id} is a read-only sidecar: allowLive is not a setting it has`);
  let enabled = (ov.enabled ?? spec.enabled ?? true) === true && (only ? only.has(spec.id) : true);
  // A bot whose own code fixes its state folder under <root>/state/paper cannot follow a --state-root elsewhere: its HALT,
  // status and keys would stay in the real paper state while the supervisor watched (and halted) an empty folder. Under any
  // other state root it is never spawned (DISABLED, STATE_NOT_RELOCATABLE) and the plan lists it.
  const stateRelocatable = Boolean(spec.command) || !FIXED_STATE_DIR_BOTS.has(spec.id);
  let reason = null;
  if (enabled && relocated && !stateRelocatable) {
    enabled = false;
    reason = "STATE_NOT_RELOCATABLE";
  }

  const stateDir = path.join(stateRoot, spec.stateDir ?? spec.id);
  if (!within(stateRoot, stateDir)) throw new ConfigError(`bot ${spec.id}: stateDir escapes the state root`);
  for (const k of ["statusFile", "gasStatusFile"]) {
    if (spec[k] && /[\\/]/.test(spec[k])) throw new ConfigError(`bot ${spec.id}: ${k} must be a plain file name`);
  }
  for (const k of ["allowedSecretPatterns", "ownEnvPatterns"]) {
    if (spec[k] != null && !(Array.isArray(spec[k]) && spec[k].every((re) => re instanceof RegExp))) {
      throw new ConfigError(`bot ${spec.id}: ${k} must be an array of RegExp`);
    }
  }
  const policy = childSecretPolicy(spec);
  const gasStatusFile = spec.gasStatusFile ?? spec.statusFile ?? null;

  let command;
  let runArgv;
  let onceArgv;
  let entry = null;
  let deployed;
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
    if (!deployed && !reason) reason = "ENTRY_NOT_FOUND";
  }
  if (enabled && deployed) {
    const fixedStateDir = path.join(root, "state", "paper", spec.stateDir ?? spec.id);
    if (FIXED_STATE_DIR_BOTS.has(spec.id) && !spec.command && path.relative(fixedStateDir, stateDir) !== "") {
      throw new ConfigError(`${spec.id} requires its fixed keeper state directory`);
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
  const drainDeadlineMs = intInRange(`${spec.id}.drainDeadlineMs`, ov.drainDeadlineMs ?? spec.drainDeadlineMs ?? tunables.drainDeadlineMs, LIMITS.drainDeadlineMs);
  const inventoryDrainOnHalt = typeof spec.inventoryDrainOnHalt === "boolean" ? spec.inventoryDrainOnHalt : spec.id === "meme_jito_bot";
  // A reduce-only restart needs a bot that drains on halt AND honours ENTRIES_OFF; its own entries-off env rides along.
  const reduceOnlyRestart = inventoryDrainOnHalt && spec.reduceOnlyRestart === true;
  const reduceOnlyEnv = {};
  for (const [k, v] of Object.entries(reduceOnlyRestart && spec.reduceOnlyEnv && typeof spec.reduceOnlyEnv === "object" ? spec.reduceOnlyEnv : {})) {
    if (!/^[A-Z][A-Z0-9_]{0,63}$/.test(k) || ARMED_KEY_RE.test(k) || v !== "1") throw new ConfigError(`${spec.id}.reduceOnlyEnv: only NAME="1" entries-off switches`);
    reduceOnlyEnv[k] = "1";
  }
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
    stateRelocatable,
    stateDirEnv: STATE_DIR_ENV[spec.id],
    haltFile: path.join(stateDir, "HALT"),
    entriesOffFile: path.join(stateDir, "ENTRIES_OFF"),
    flattenFile: path.join(stateDir, "FLATTEN"),
    hardKillFile: path.join(stateDir, "HARD_KILL"),
    inventoryDrainOnHalt,
    reduceOnlyRestart,
    reduceOnlyEnv: Object.freeze(reduceOnlyEnv),
    drainDeadlineMs,
    statusPath: spec.statusFile ? path.join(stateDir, spec.statusFile) : null,
    gasStatusPath: gasStatusFile ? path.join(stateDir, gasStatusFile) : null,
    liveArmedKey: spec.liveArmedKey ? String(spec.liveArmedKey).toUpperCase() : null,
    requiredArmedKeys: Object.freeze(requiredArmedKeysOf(spec)),
    allowLive: ov.allowLive === true,
    allowedSecretPatterns: policy ? policy.allowedSecretPatterns : null,
    ownEnvPatterns: policy ? policy.ownEnvPatterns : null,
    exclusiveWith: Object.freeze([...(Array.isArray(spec.exclusiveWith) ? spec.exclusiveWith : [])].map(String)),
    idleExitWhenDisarmed: spec.idleExitWhenDisarmed === true,
    optIn: spec.optIn === true,
    readOnlySidecar: spec.readOnlySidecar === true,
    envAllow: spec.readOnlySidecar === true ? spec.envAllow : null,
    envNames: spec.readOnlySidecar === true ? Object.freeze([...(spec.envNames ?? [])]) : null,
    heartbeatStaleMs,
  });
}

/**
 * Fail closed when two bots that must never share a supervisor instance are both selected: mev_bot_v3 reuses the sealed
 * v2.5 mev_bot's operator key and APEX_MEV_LIVE_ARMED, so one host runs one HyperEVM operator keeper, armed or not.
 */
export function assertExclusiveBots(bots) {
  const enabled = new Set((bots ?? []).filter((b) => b && b.enabled).map((b) => b.id));
  for (const b of bots ?? []) {
    if (!b || !b.enabled) continue;
    for (const other of b.exclusiveWith ?? []) {
      if (enabled.has(other)) {
        throw new ConfigError(
          `${b.id} and ${other} cannot run in the same supervisor instance (one HyperEVM operator keeper per host); ` +
            `use --profile tokyo-v3 (v3) or a v2.5 profile, never both`,
        );
      }
    }
  }
}

/**
 * N-011 / R-122: where each signing bot's key and executor come from, read from the environment the CHILD receives (names
 * and paths only, never a key's contents). It mirrors loadEvmLiveConfig (keepers_evm/evm_live_signer.mjs: the key is the first
 * set of <PREFIX>_PRIVATE_KEY_FILE / <PREFIX>_PRIVATE_KEY; the chains are <PREFIX>_LIVE_CHAIN_IDS, else the bot's defaults; the
 * executor is <PREFIX>_EXECUTOR_V3_ADDRESS_<chain>, else the shared APEX_EXECUTOR_V3_ADDRESS_<chain>) and the HyperEVM v2.5 / v3
 * keepers' APEX_EXECUTOR_ADDRESS on chain 999. tests/node/w65_supervisor_start_refusals.test.mjs pins the mirror to the bots' code.
 * armedSignerCollisions adds what a bot's own .env fills in for unset variables (BOT_DOTENV; tests/node/w65_supervisor_bot_dotenv.test.mjs).
 */
const chainIdsOf = (env, prefix, defaults) => {
  const raw = String(env[`${prefix}_LIVE_CHAIN_IDS`] ?? "").trim();
  return [...new Set((raw ? raw.split(",") : defaults.map((v) => String(v || 1))).map((s) => s.trim()).filter((s) => /^\d{1,10}$/.test(s) && Number(s) > 0).map(Number))];
};
export const SIGNER_SOURCES = Object.freeze({
  keepers_evm: { prefix: "KEEPER", chains: () => [1] },
  evm_hidden_edges_bot: { prefix: "HIDDEN_EDGES", chains: (e) => [e.MORPHO_CHAIN_ID, e.EULER_CHAIN_ID] },
  univ4_fluid_bot: { prefix: "UNIV4_FLUID", chains: () => [1] },
  oracle_rebase_bot: { prefix: "ORACLE_REBASE", chains: (e) => [e.REBASE_ARB_CHAIN_ID, e.PENDLE_ARB_CHAIN_ID, e.ORACLE_LAG_CHAIN_ID] },
  stablecoin_depeg_bot: { prefix: "STABLE_DEPEG", chains: () => [1] },
});
const HYPEREVM_EXECUTOR_BOTS = new Set(["mev_bot", "mev_bot_v3"]);
const EVM_ADDRESS_RE = /^0x[0-9a-fA-F]{40}$/;

/** Identity tokens of a key file: its resolved (real) path and, when stat works, its device and inode. Never opens it. */
function keyFileIdentity(file, cwd, statImpl) {
  let p = path.resolve(cwd, file);
  try {
    p = fs.realpathSync.native(p);
  } catch {
    /* missing: the bot refuses it at its own start; the path still identifies it */
  }
  const ids = [`path:${process.platform === "win32" ? p.toLowerCase() : p}`];
  try {
    const st = statImpl(p);
    if (st && st.ino) ids.push(`inode:${st.dev}:${st.ino}`);
  } catch {
    /* unreadable metadata: the path alone */
  }
  return ids;
}

/**
 * The key source and per-chain executors one bot resolves from its CHILD environment (names only): { keyName, chains:
 * [{ chainId, executor, executorVia }] }, or null for a bot that signs with no shared-capable source.
 */
export function resolveSignerSources(botId, childEnv) {
  const env = childEnv ?? {};
  if (HYPEREVM_EXECUTOR_BOTS.has(botId)) {
    const ex = String(env.APEX_EXECUTOR_ADDRESS ?? "").trim();
    return { keyName: null, chains: [{ chainId: 999, executor: EVM_ADDRESS_RE.test(ex) ? ex.toLowerCase() : null, executorVia: "APEX_EXECUTOR_ADDRESS" }] };
  }
  const src = Object.hasOwn(SIGNER_SOURCES, botId) ? SIGNER_SOURCES[botId] : null;
  if (!src) return null;
  const P = src.prefix;
  const keyName = [`${P}_PRIVATE_KEY_FILE`, `${P}_PRIVATE_KEY`].find((n) => String(env[n] ?? "").trim() !== "") ?? null;
  const chains = chainIdsOf(env, P, src.chains(env)).map((chainId) => {
    // the bots' exact fallback (evm_live_signer): `own || shared`, trimmed after, so a whitespace-only own value is no fallback
    const own = `${P}_EXECUTOR_V3_ADDRESS_${chainId}`;
    const shared = `APEX_EXECUTOR_V3_ADDRESS_${chainId}`;
    const ex = String(env[own] || env[shared] || "").trim();
    return { chainId, executor: EVM_ADDRESS_RE.test(ex) ? ex.toLowerCase() : null, executorVia: env[own] ? own : shared };
  });
  return { keyName, chains };
}

/** True when a child environment holds every one of the bot's arming keys at "1". */
function childEnvArmed(bot, childEnv) {
  const keys = bot.requiredArmedKeys?.length ? bot.requiredArmedKeys : [bot.liveArmedKey];
  return keys.length > 0 && keys.every((k) => k && childEnv[k] === "1");
}

/** The enabled, deployed bots whose child environment has every arming key at "1", each with that environment. */
export function effectivelyArmedBots(cfg, env = process.env, { fleetLiveArmed = effectiveFleetArm(cfg, env).armed } = {}) {
  const out = [];
  for (const bot of cfg.bots ?? []) {
    if (!bot.enabled || !bot.deployed) continue;
    const childEnv = buildChildEnv(env, bot, { fleetLiveArmed });
    if (childEnvArmed(bot, childEnv)) out.push({ bot, childEnv });
  }
  return out;
}

/**
 * Every pair of EFFECTIVELY ARMED bots (the environment buildChildEnv would hand them has all their arming keys at "1") that
 * resolve to the same key source on one chain, or to the same executor address on one chain. Disarmed bots never count.
 * Returns [{ kind: "KEY" | "EXECUTOR", chainId, bots: [a, b], via: [nameA, nameB] }].
 */
export function armedSignerCollisions(cfg, env = process.env, { fleetLiveArmed = effectiveFleetArm(cfg, env).armed, statImpl = (p) => fs.statSync(p, { bigint: true }) } = {}) {
  const seen = new Map();
  const out = [];
  const claim = (token, entry, kind, chainId) => {
    const prior = seen.get(token);
    if (!prior) return void seen.set(token, entry);
    if (prior.bot !== entry.bot && !out.some((c) => c.kind === kind && c.chainId === chainId && c.bots[0] === prior.bot && c.bots[1] === entry.bot)) {
      out.push({ kind, chainId, bots: [prior.bot, entry.bot], via: [prior.via, entry.via] });
    }
  };
  const salt = randomBytes(32); // this call only: raw-key digests are comparable within one check, never across
  for (const { bot, childEnv } of effectivelyArmedBots(cfg, env, { fleetLiveArmed })) {
    const fromFile = botDotenvAdds(bot.id, childEnv, cfg.root ?? ".", salt, readEnvFile);
    const effEnv = fromFile ? { ...childEnv, ...fromFile.env } : childEnv;
    const src = resolveSignerSources(bot.id, effEnv);
    if (!src) continue;
    const label = (name) => (fromFile && Object.hasOwn(fromFile.env, name) ? `${name} in ${fromFile.file}` : name);
    const { keyName } = src;
    let keyIds = [];
    if (keyName && keyName.endsWith("_FILE")) keyIds = keyFileIdentity(String(effEnv[keyName]).trim(), bot.cwd ?? cfg.root ?? ".", statImpl);
    else if (keyName) keyIds = [fromFile?.digests.get(keyName) ?? rawKeyDigest(childEnv[keyName], salt)].filter(Boolean);
    for (const c of src.chains) {
      for (const id of keyIds) claim(`key:${c.chainId}:${id}`, { bot: bot.id, via: label(keyName) }, "KEY", c.chainId);
      if (c.executor) claim(`exec:${c.chainId}:${c.executor}`, { bot: bot.id, via: label(c.executorVia) }, "EXECUTOR", c.chainId);
    }
  }
  return out;
}

/**
 * P2-1: bots that fill UNSET variables from a .env of their own at start, before they arm, so a key, executor or chain list
 * there never reaches the child environment the supervisor builds. "line" mirrors loadEnvFile (evm_hidden_edges_bot/
 * rpc_and_safety.mjs, oracle_rebase_bot + stablecoin_depeg_bot rpc_safety.mjs: first occurrence wins); "dotenv" mirrors dotenv
 * 16 parse + populate without override (mev_bot/hyperevm_ws_keeper.mjs, mev_bot/v3/v3_fast_keeper.mjs: last occurrence wins).
 */
export const BOT_DOTENV = Object.freeze({
  evm_hidden_edges_bot: Object.freeze({ file: "evm_hidden_edges_bot/.env", syntax: "line" }),
  oracle_rebase_bot: Object.freeze({ file: "oracle_rebase_bot/.env", syntax: "line" }),
  stablecoin_depeg_bot: Object.freeze({ file: "stablecoin_depeg_bot/.env", syntax: "line" }),
  mev_bot: Object.freeze({ file: "mev_bot/.env", syntax: "dotenv" }),
  mev_bot_v3: Object.freeze({ file: "mev_bot/.env", syntax: "dotenv" }),
});
const DOTENV_LINE = /(?:^|^)\s*(?:export\s+)?([\w.-]+)(?:\s*=\s*?|:\s+?)(\s*'(?:\\'|[^'])*'|\s*"(?:\\"|[^"])*"|\s*`(?:\\`|[^`])*`|[^#\r\n]+)?\s*(?:#.*)?(?:$|$)/gm;
const SIGNER_ENV_NAME_RE = /(?:^|_)EXECUTOR(?:_V3)?_ADDRESS(?:_\d+)?$|_LIVE_CHAIN_IDS$|_CHAIN_ID$|_PRIVATE_KEY(?:_FILE)?$/;
const ENV_FILE_MAX_BYTES = 1024 * 1024;

/** The variables a bot's own .env would set, in the order and with the precedence the bot applies them (Map name -> value). */
export function parseEnvText(text, syntax) {
  const out = new Map();
  if (syntax === "dotenv") {
    const src = String(text).replace(/\r\n?/gm, "\n");
    for (const m of src.matchAll(DOTENV_LINE)) {
      let v = (m[2] || "").trim();
      const quote = v[0];
      v = v.replace(/^(['"`])([\s\S]*)\1$/gm, "$2");
      if (quote === '"') v = v.replace(/\\n/g, "\n").replace(/\\r/g, "\r");
      out.set(m[1], v);
    }
    return out;
  }
  for (const rawLine of String(text).split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line || line.startsWith("#")) continue;
    const eq = line.indexOf("=");
    if (eq <= 0) continue;
    const key = line.slice(0, eq).trim();
    if (!/^[A-Z][A-Z0-9_]*$/.test(key) || out.has(key)) continue;
    let val = line.slice(eq + 1).trim();
    if ((val.startsWith('"') && val.endsWith('"')) || (val.startsWith("'") && val.endsWith("'"))) val = val.slice(1, -1);
    out.set(key, val);
  }
  return out;
}

function readEnvFile(file) {
  const st = fs.statSync(file);
  if (!st.isFile() || st.size > ENV_FILE_MAX_BYTES) throw Object.assign(new Error("not a small regular file"), { code: "NOT_A_SMALL_FILE" });
  return fs.readFileSync(file, "utf8");
}

/** P2-2: a keyed digest (this call's random salt) of a raw key value, normalised as the signer reads it; never logged. */
function rawKeyDigest(value, salt) {
  const v = String(value ?? "").trim().replace(/^0x/i, "").toLowerCase();
  return v ? `raw:${createHmac("sha256", salt).update(v).digest("hex")}` : null;
}

/**
 * What one bot's own .env adds to its child environment for the collision check: signer-relevant names only (executor,
 * chain ids, key-file paths). A raw <PREFIX>_PRIVATE_KEY becomes presence plus a salted digest; its value is not kept. Every
 * other variable is dropped unread. null when the bot loads no .env or it is absent. Unreadable refuses: loadEnvFile bots
 * would fail too, while dotenv (mev_bot / mev_bot_v3) swallows read errors and starts without it; refusing is still the safe
 * direction, since the file the bot may yet read could not be checked. For those two: a DOTENV_KEY in the child environment
 * refuses (dotenv would decrypt .env.vault, which is not mirrored), and when APEX_EXECUTOR_ADDRESS (the only name they take
 * from it) is already set, dotenv cannot change it, so mev_bot/.env (it holds the operator key) is not read at all.
 */
function botDotenvAdds(botId, childEnv, root, salt, readImpl) {
  const spec = Object.hasOwn(BOT_DOTENV, botId) ? BOT_DOTENV[botId] : null;
  if (!spec) return null;
  if (spec.syntax === "dotenv") {
    if (Object.keys(childEnv).some((k) => k.toUpperCase() === "DOTENV_KEY" && String(childEnv[k] ?? "") !== "")) {
      throw new ConfigError(`SIGNER_ENV_VAULT: DOTENV_KEY reaches ${botId}, so dotenv would load ${spec.file}.vault, which this check does not mirror. Remove DOTENV_KEY from its environment; nothing was started`);
    }
    if (Object.hasOwn(childEnv, "APEX_EXECUTOR_ADDRESS")) return null;
  }
  let parsed;
  try {
    parsed = parseEnvText(readImpl(path.resolve(root, spec.file)), spec.syntax);
  } catch (e) {
    if (e && e.code === "ENOENT") return null;
    throw new ConfigError(`SIGNER_ENV_UNREADABLE: ${botId} loads ${spec.file} at start; it could not be checked for a shared key or executor (${(e && e.code) || "EIO"}). Fix or remove it; nothing was started`);
  }
  const added = {};
  const digests = new Map();
  for (const [name, value] of parsed) {
    if (Object.hasOwn(childEnv, name) || !SIGNER_ENV_NAME_RE.test(name)) continue;
    if (!name.endsWith("_PRIVATE_KEY")) {
      added[name] = value;
      continue;
    }
    const digest = rawKeyDigest(value, salt);
    added[name] = digest ? "(set in .env)" : "";
    if (digest) digests.set(name, digest);
  }
  parsed.clear();
  return { file: spec.file, env: added, digests };
}

/** Refuse (ConfigError, exit 2) before anything starts when two armed bots would share a key source or an executor on a chain. */
export function assertArmedSignersDistinct(cfg, env = process.env, opts = {}) {
  const hits = armedSignerCollisions(cfg, env, opts);
  if (hits.length) throw new ConfigError(signerCollisionMessage(hits));
}

function signerCollisionMessage(hits) {
  const lines = hits.map((c) => c.kind === "KEY"
    ? `${c.bots[0]} (${c.via[0]}) and ${c.bots[1]} (${c.via[1]}) resolve to the same key on chain ${c.chainId}`
    : `${c.bots[0]} (${c.via[0]}) and ${c.bots[1]} (${c.via[1]}) resolve to the same executor on chain ${c.chainId} (an executor has one operator)`);
  return `SIGNER_COLLISION: ${lines.join("; ")}. Give every armed bot its own <PREFIX>_PRIVATE_KEY_FILE and its own ` +
    `<PREFIX>_EXECUTOR_V3_ADDRESS_<chain>, or disarm one of them; nothing was started`;
}

/**
 * #648 review P2-2: the start check re-run for ONE armed bot right before each spawn, against the whole armed fleet as its
 * .env files read NOW (bots re-read their own .env on every respawn). Returns null when it may start, else the refusal
 * (names only, never a value): a collision this bot is part of, or any check error (an unreadable .env, DOTENV_KEY).
 */
export function armedSignerRefusal(cfg, env, botId, opts = {}) {
  let hits;
  try {
    hits = armedSignerCollisions(cfg, env, opts);
  } catch (e) {
    return e instanceof ConfigError ? e.message : `SIGNER_CHECK_FAILED: ${(e && e.code) || "EIO"}`;
  }
  const mine = hits.filter((c) => c.bots.includes(botId));
  return mine.length ? signerCollisionMessage(mine) : null;
}

/**
 * Validate and resolve a configuration. `input`: { root, stateRoot, paths, tunables, bots: {id: override}, only, profile, gasFloors, fleet }.
 * `fleet` (a replacement bot table with explicit `command` / `args`) is for programmatic use and tests; the --config
 * file can only set `tunables` and per-bot `enabled` / `allowLive` / `runArgs` / `onceArgs` / `heartbeatStaleMs`,
 * never a command, so a config file cannot make the supervisor run anything but the repository's own entry points.
 * The table is FLEET (the eleven) unless the profile or `only` names a V3_EXTENDED_FLEET bot: then FLEET plus those three,
 * every one not selected DISABLED. Selecting both mev_bot and mev_bot_v3 is refused (assertExclusiveBots).
 */
export function resolveConfig(input = {}) {
  const root = path.resolve(input.root ?? DEFAULT_ROOT);
  const defaultStateRoot = path.join(root, "state", "paper");
  if (input.stateRoot !== undefined && input.stateRoot !== null && (typeof input.stateRoot !== "string" || !input.stateRoot.trim())) {
    throw new ConfigError("--state-root / APEX_FLEET_STATE_ROOT must name a directory");
  }
  const stateRoot = path.resolve(input.stateRoot ?? defaultStateRoot);
  // Relocated = anything but the literal default. A relocated root is for soaks only: never armed (effectiveFleetArm,
  // STATE_ROOT_RELOCATED_DISARMED) and the real state/paper/GLOBAL_HALT still halts it (paths.globalHaltDefault).
  const relocated = !samePath(defaultStateRoot, stateRoot);
  if (relocated) assertRelocatedStateRootSafe(root, stateRoot);
  const tunables = resolveTunables(input.tunables);
  let profile = null;
  if (input.profile) {
    const key = String(input.profile).trim().toLowerCase();
    if (!Object.hasOwn(VPS_PROFILES, key)) {
      throw new ConfigError(`unknown profile: ${scrubSecrets(key)} (expected one of: ${Object.keys(VPS_PROFILES).join(", ")})`);
    }
    profile = key;
  }
  const onlyList = input.only ? [...input.only] : null;
  const optInIds = new Set(V3_EXTENDED_FLEET.map((b) => b.id));
  const selected = [...(profile ? VPS_PROFILES[profile] : []), ...(onlyList ?? [])];
  const optIn = !input.fleet && selected.some((id) => optInIds.has(id));
  const sidecars = !input.fleet && selected.some((id) => SIDECAR_IDS.has(id));
  const table = input.fleet ?? [...FLEET, ...(optIn ? V3_EXTENDED_FLEET : []), ...(sidecars ? SOLANA_FEED_SIDECARS : [])];
  const ids = new Set(table.map((b) => b.id));
  if (ids.size !== table.length) throw new ConfigError("duplicate bot id in fleet table");
  const overrides = input.bots ?? {};
  for (const id of Object.keys(overrides)) {
    if (ids.has(id)) continue;
    if (optInIds.has(id)) throw new ConfigError(`config names ${id}, an opt-in v3 bot: select it with --profile tokyo-v3 / tokyo-atom or --only`);
    if (SIDECAR_IDS.has(id)) throw new ConfigError(`config names ${id}, an opt-in Solana feed sidecar: select it with --profile eu-solana-push or --only`);
    throw new ConfigError(`config names an unknown bot: ${scrubSecrets(id)}`);
  }
  const profileOnly = profile ? new Set(VPS_PROFILES[profile].filter((id) => ids.has(id))) : null;
  const explicitOnly = onlyList ? new Set(onlyList) : null;
  if (explicitOnly) for (const id of explicitOnly) if (!ids.has(id)) throw new ConfigError(`--only names an unknown bot: ${scrubSecrets(String(id))}`);
  let only = explicitOnly;
  if (profileOnly && explicitOnly) only = new Set([...explicitOnly].filter((id) => profileOnly.has(id)));
  else if (profileOnly) only = profileOnly;
  const bots = table.map((spec) => resolveBot(spec, Object.hasOwn(overrides, spec.id) ? overrides[spec.id] : undefined, { root, stateRoot, relocated, only, tunables }));
  if (profileOnly && explicitOnly && !bots.some((bot) => bot.enabled && bot.deployed)) {
    throw new ConfigError("--profile and --only select no enabled, deployed bots");
  }
  assertExclusiveBots(bots);
  const paths = {
    status: path.join(stateRoot, "fleet_supervisor_status.json"),
    events: path.join(stateRoot, "fleet_supervisor_events.jsonl"),
    globalHalt: path.join(stateRoot, "GLOBAL_HALT"),
    // READ-ONLY: the checkout's real emergency stop. Probed in addition to globalHalt (either present or unreadable halts);
    // the supervisor only ever writes globalHalt.
    globalHaltDefault: path.join(defaultStateRoot, "GLOBAL_HALT"),
    globalFlatten: path.join(stateRoot, "FLATTEN"),
    globalFlattenDefault: path.join(defaultStateRoot, "FLATTEN"),
    globalHardKill: path.join(stateRoot, "HARD_KILL"),
    globalHardKillDefault: path.join(defaultStateRoot, "HARD_KILL"),
    releaseDir: path.join(stateRoot, "fleet_release"),
    quarantineDir: path.join(stateRoot, "fleet_quarantine"),
    gasGraceDir: path.join(stateRoot, "fleet_gas_grace"), // one file per open first-reading grace episode (opt-in grace only)
    lock: path.join(stateRoot, "fleet_supervisor.lock"),
    ownerLease: path.join(stateRoot, "fleet_owner.json"),
    gasBalances: path.join(stateRoot, "gas_balances.json"),
    ...(input.paths ?? {}),
  };
  return Object.freeze({
    root,
    stateRoot,
    stateRootRelocated: relocated,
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

/**
 * One look at a bot's status file. OK: its JSON object. ABSENT: there is no file. UNPARSEABLE: something is there and it is
 * not a JSON object (bad or cut-off JSON, empty, over 1 MiB, not a regular file). UNREADABLE: the look itself failed (EBUSY /
 * EPERM / EACCES while a writer renames over it on Windows, EIO): nothing was read, so nothing is known about its content.
 */
function readStatusObject(file) {
  const failed = (e) => ({ kind: e && (e.code === "ENOENT" || e.code === "ENOTDIR") ? "ABSENT" : "UNREADABLE" });
  let text;
  try {
    const st = fs.statSync(file);
    if (!st.isFile() || st.size > MAX_STATUS_BYTES) return { kind: "UNPARSEABLE" };
    text = fs.readFileSync(file, "utf8");
  } catch (e) {
    return failed(e);
  }
  try {
    const parsed = JSON.parse(text);
    return parsed !== null && typeof parsed === "object" && !Array.isArray(parsed) ? { kind: "OK", parsed } : { kind: "UNPARSEABLE" };
  } catch {
    return { kind: "UNPARSEABLE" };
  }
}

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

/**
 * FLEET-6: a heartbeat stamped up to this far AHEAD of the supervisor clock is clock skew (chrony stepping, a bot stamping
 * from another clock), read as age 0 with a clock-skew warning instead of a deadman crash; beyond it the stamp is
 * FUTURE_DATED and fails closed (a deadman stop). Kept well under heartbeatGraceMs / heartbeatStaleMs: a frozen stamp at
 * most this far ahead delays the deadman by at most this long.
 */
export const HEARTBEAT_FUTURE_TOLERANCE_MS = 15_000;
/** Future skew at or above this threshold (up to futureToleranceMs) surfaces a clock-skew warning without counting as a crash. */
export const HEARTBEAT_SKEW_WARN_MS = 1_000;
const CLOCK_SKEW_WARN_REPEAT_MS = 60_000;

/**
 * One bot's skew allowance: min(stale limit, 15 s, max(min(15 s, half its stale limit), 2 x tickMs)). The cap keeps a short stale limit from being
 * outlasted by a future stamp; the floor keeps a very short stale limit from turning skew below the supervisor's own
 * sampling granularity into a FUTURE_DATED deadman stop.
 */
export function heartbeatFutureToleranceMs(heartbeatStaleMs, tickMs = 0) {
  const half = Math.floor(Number(heartbeatStaleMs) / 2);
  if (!Number.isFinite(half) || half < 0) return 0; // an invalid stale limit fails closed: no future stamp is skew
  const tick = Number(tickMs);
  const floor = Number.isFinite(tick) && tick > 0 ? 2 * Math.floor(tick) : 0;
  // never above the stale limit nor the 15 s ceiling (#652 review P1): a frozen future stamp must not hide a dead bot longer
  return Math.min(Number(heartbeatStaleMs), HEARTBEAT_FUTURE_TOLERANCE_MS, Math.max(Math.min(HEARTBEAT_FUTURE_TOLERANCE_MS, half), floor));
}

export function readHeartbeat(file, now, { futureToleranceMs = HEARTBEAT_FUTURE_TOLERANCE_MS, skewWarnMs = HEARTBEAT_SKEW_WARN_MS } = {}) {
  let st;
  try {
    st = fs.statSync(file);
  } catch (e) {
    return { ok: false, reason: e && e.code === "ENOENT" ? "MISSING" : `UNREADABLE_${(e && e.code) || "EIO"}`, ts_ms: null, age_ms: null, skew_ms: null, clock_skew_warning: false, source: null };
  }
  if (!st.isFile()) return { ok: false, reason: "NOT_A_FILE", ts_ms: null, age_ms: null, skew_ms: null, clock_skew_warning: false, source: null };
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
  const skewMs = age < 0 ? -age : 0;
  if (age < -futureToleranceMs) {
    return { ok: false, reason: "FUTURE_DATED", ts_ms: ts, age_ms: age, skew_ms: skewMs, clock_skew_warning: true, source };
  }
  const clockSkewWarning = Number.isFinite(skewWarnMs) && skewWarnMs >= 0 ? skewMs >= skewWarnMs : skewMs > 0;
  return { ok: true, reason: null, ts_ms: ts, age_ms: Math.max(0, age), skew_ms: skewMs, clock_skew_warning: clockSkewWarning, source };
}

// ------------------------------------------------------------------------------------------------------------------
// R-246 / GPTBLIND-2: live inventory flat check for armed inventory-holding bots (meme_jito_bot) during ENTRIES_OFF
// drain. Fail closed on unreadable/corrupt status or ledger so open inventory is never stranded by a premature SIGTERM.
// ------------------------------------------------------------------------------------------------------------------
const MEME_LIVE_LEDGER_SCHEMA = "apex.meme_jito_bot.live_positions.v1";
const MEME_CLOSED_POSITION_STATES = new Set(["CLOSED", "ENTRY_ABANDONED"]);

function parseNonNegCount(value) {
  if (typeof value === "number") return Number.isSafeInteger(value) && value >= 0 ? value : null;
  if (typeof value === "bigint") return value >= 0n && value <= BigInt(Number.MAX_SAFE_INTEGER) ? Number(value) : null;
  if (typeof value === "string" && /^\d{1,15}$/.test(value.trim())) return Number(value.trim());
  return null;
}

function parsePositiveExposure(value) {
  if (typeof value === "bigint") return value < 0n ? null : value > 0n;
  if (typeof value === "number") return !Number.isFinite(value) || value < 0 ? null : value > 0;
  if (typeof value === "string") {
    const s = value.trim();
    if (!/^\d+(?:\.\d+)?$/.test(s)) return null;
    return /[1-9]/.test(s);
  }
  return null;
}

/**
 * Inspect a bot's durable live ledger (`live_positions.json`, if present) and status JSON (`keeper_status.json`) to
 * decide whether it is flat (`flat: true`) or still holds / may hold open inventory (`flat: false`). Never throws.
 */
export function readBotInventoryStatus(botSpec) {
  const stateDir = botSpec && typeof botSpec.stateDir === "string" ? botSpec.stateDir : null;
  const statusFile = (botSpec && (botSpec.gasStatusPath ?? botSpec.statusPath)) || (stateDir ? path.join(stateDir, "keeper_status.json") : null);
  let ledgerKnownFlat = false;

  if (stateDir) {
    const ledgerFile = path.join(stateDir, "live_positions.json");
    let st = null;
    try {
      st = fs.lstatSync(ledgerFile);
    } catch (e) {
      if (!e || e.code !== "ENOENT") {
        return { known: false, flat: false, open_positions: null, source: "live_positions.json", reason: "LIVE_LEDGER_UNREADABLE" };
      }
    }
    if (st) {
      if (!st.isFile() || st.size > MAX_STATUS_BYTES) {
        return { known: false, flat: false, open_positions: null, source: "live_positions.json", reason: "LIVE_LEDGER_UNREADABLE" };
      }
      let doc;
      try {
        doc = JSON.parse(fs.readFileSync(ledgerFile, "utf8"));
      } catch {
        return { known: false, flat: false, open_positions: null, source: "live_positions.json", reason: "LIVE_LEDGER_CORRUPT" };
      }
      if (!doc || doc.schema !== MEME_LIVE_LEDGER_SCHEMA || !doc.positions || typeof doc.positions !== "object" || Array.isArray(doc.positions)) {
        return { known: false, flat: false, open_positions: null, source: "live_positions.json", reason: "LIVE_LEDGER_CORRUPT" };
      }
      let ledgerOpen = 0;
      for (const p of Object.values(doc.positions)) {
        const ps = p && typeof p === "object" ? p.status : null;
        if (typeof ps !== "string" || !MEME_CLOSED_POSITION_STATES.has(ps)) ledgerOpen++;
      }
      if (ledgerOpen > 0) {
        return { known: true, flat: false, open_positions: ledgerOpen, source: "live_positions.json", reason: "OPEN_POSITIONS" };
      }
      ledgerKnownFlat = true;
    }
  }

  if (!statusFile) {
    return ledgerKnownFlat
      ? { known: true, flat: true, open_positions: 0, source: "live_positions.json", reason: "FLAT" }
      : { known: false, flat: false, open_positions: null, source: null, reason: "STATUS_MISSING" };
  }

  let st;
  try {
    st = fs.statSync(statusFile);
  } catch (e) {
    if (e && e.code === "ENOENT" && ledgerKnownFlat) {
      return { known: true, flat: true, open_positions: 0, source: "live_positions.json", reason: "FLAT" };
    }
    return { known: false, flat: false, open_positions: null, source: "status", reason: e && e.code === "ENOENT" ? "STATUS_MISSING" : "STATUS_UNREADABLE" };
  }
  if (!st.isFile() || st.size > MAX_STATUS_BYTES) {
    return { known: false, flat: false, open_positions: null, source: "status", reason: "STATUS_UNREADABLE" };
  }
  let doc;
  try {
    doc = JSON.parse(fs.readFileSync(statusFile, "utf8"));
  } catch {
    return { known: false, flat: false, open_positions: null, source: "status", reason: "STATUS_CORRUPT" };
  }
  if (!doc || typeof doc !== "object" || Array.isArray(doc)) {
    return { known: false, flat: false, open_positions: null, source: "status", reason: "STATUS_CORRUPT" };
  }

  let sawLiveField = false;
  let openTotal = 0;
  let explicitFlat = null;
  let invalidReason = null;
  const sources = [];

  // 1. Real meme_live_executor.mjs status shape: doc.live.positions + doc.live.journal.pending
  if (Object.hasOwn(doc, "live") && doc.live !== null && doc.live !== undefined) {
    if (typeof doc.live !== "object" || Array.isArray(doc.live)) {
      invalidReason = "INVALID_LIVE_BLOCK";
    } else {
      if (Object.hasOwn(doc.live, "positions") && doc.live.positions !== undefined) {
        sawLiveField = true;
        sources.push("live.positions");
        const pos = doc.live.positions;
        if (!pos || typeof pos !== "object" || Array.isArray(pos)) {
          invalidReason = "INVALID_LIVE_POSITIONS";
        } else {
          let sum = 0;
          for (const k of ["open", "pendingEntry", "pendingExit", "pending_entry", "pending_exit"]) {
            if (!Object.hasOwn(pos, k) || pos[k] === undefined) continue;
            const n = parseNonNegCount(pos[k]);
            if (n === null) { invalidReason = "INVALID_LIVE_POSITIONS"; break; }
            sum += n;
          }
          if (!invalidReason) openTotal = Math.max(openTotal, sum);
        }
      }
      if (!invalidReason && doc.live.journal && typeof doc.live.journal === "object" && Object.hasOwn(doc.live.journal, "pending") && doc.live.journal.pending !== undefined) {
        sawLiveField = true;
        sources.push("live.journal");
        const p = parseNonNegCount(doc.live.journal.pending);
        if (p === null) invalidReason = "INVALID_LIVE_JOURNAL";
        else if (p > 0) openTotal = Math.max(openTotal, p);
      }
    }
  }

  // 2. openPositions / open_positions (number, array, or summary object/map)
  for (const key of ["openPositions", "open_positions"]) {
    if (invalidReason || !Object.hasOwn(doc, key) || doc[key] === undefined) continue;
    sawLiveField = true;
    sources.push(key);
    const v = doc[key];
    if (Array.isArray(v)) {
      openTotal = Math.max(openTotal, v.length);
    } else if (v && typeof v === "object") {
      const countKeys = ["open", "pendingEntry", "pendingExit", "pending_entry", "pending_exit", "count", "total"].filter((k) => Object.hasOwn(v, k) && v[k] !== undefined);
      if (countKeys.length > 0) {
        let sum = 0;
        for (const k of countKeys) {
          const n = parseNonNegCount(v[k]);
          if (n === null) { invalidReason = "INVALID_OPEN_POSITIONS"; break; }
          sum += n;
        }
        if (!invalidReason) openTotal = Math.max(openTotal, sum);
      } else {
        openTotal = Math.max(openTotal, Object.keys(v).length);
      }
    } else {
      const n = parseNonNegCount(v);
      if (n === null) invalidReason = "INVALID_OPEN_POSITIONS";
      else openTotal = Math.max(openTotal, n);
    }
  }

  // 3. liveRisk / live_risk
  for (const key of ["liveRisk", "live_risk"]) {
    if (invalidReason || !Object.hasOwn(doc, key) || doc[key] === undefined) continue;
    sawLiveField = true;
    sources.push(key);
    const r = doc[key];
    if (!r || typeof r !== "object" || Array.isArray(r)) {
      invalidReason = "INVALID_LIVE_RISK";
      break;
    }
    for (const fk of ["flat", "isFlat", "is_flat"]) {
      if (!Object.hasOwn(r, fk) || r[fk] === undefined) continue;
      if (typeof r[fk] !== "boolean") { invalidReason = "INVALID_LIVE_RISK"; break; }
      if (r[fk] === false) explicitFlat = false;
      else if (explicitFlat !== false) explicitFlat = true;
    }
    if (invalidReason) break;
    for (const ck of ["openPositions", "open_positions", "openCount", "open_count", "activePositions", "active_positions", "pendingEntry", "pending_entry", "pendingExit", "pending_exit"]) {
      if (!Object.hasOwn(r, ck) || r[ck] === undefined) continue;
      const cv = r[ck];
      if (Array.isArray(cv)) {
        openTotal = Math.max(openTotal, cv.length);
      } else {
        const n = parseNonNegCount(cv);
        if (n === null) { invalidReason = "INVALID_LIVE_RISK"; break; }
        openTotal = Math.max(openTotal, n);
      }
    }
    if (invalidReason) break;
    for (const ek of ["exposureLamports", "openExposureLamports", "exposure_lamports", "open_exposure_lamports", "openNotionalUsd", "open_notional_usd", "notionalUsd"]) {
      if (!Object.hasOwn(r, ek) || r[ek] === undefined) continue;
      const pos = parsePositiveExposure(r[ek]);
      if (pos === null) { invalidReason = "INVALID_LIVE_RISK_EXPOSURE"; break; }
      if (pos) {
        explicitFlat = false;
        openTotal = Math.max(openTotal, 1);
      }
    }
  }

  // 4. Top-level flat / isFlat / is_flat
  for (const fk of ["flat", "isFlat", "is_flat"]) {
    if (invalidReason || !Object.hasOwn(doc, fk) || doc[fk] === undefined) continue;
    sawLiveField = true;
    sources.push(fk);
    if (typeof doc[fk] !== "boolean") { invalidReason = "INVALID_FLAT_FLAG"; break; }
    if (doc[fk] === false) explicitFlat = false;
    else if (explicitFlat !== false) explicitFlat = true;
  }

  // 5. Fallback to shadow openCount / pendingCount only when no live inventory field is present
  if (!invalidReason && !sawLiveField && (Object.hasOwn(doc, "openCount") || Object.hasOwn(doc, "pendingCount"))) {
    sawLiveField = true;
    sources.push("openCount");
    let sum = 0;
    for (const ck of ["openCount", "pendingCount"]) {
      if (!Object.hasOwn(doc, ck) || doc[ck] === undefined) continue;
      const n = parseNonNegCount(doc[ck]);
      if (n === null) { invalidReason = "INVALID_OPEN_COUNT"; break; }
      sum += n;
    }
    if (!invalidReason) openTotal = Math.max(openTotal, sum);
  }

  const source = sources.length ? sources.join(",") : ledgerKnownFlat ? "live_positions.json" : "status";
  if (invalidReason) return { known: false, flat: false, open_positions: null, source, reason: invalidReason };
  if (openTotal > 0 || explicitFlat === false) {
    return { known: true, flat: false, open_positions: openTotal > 0 ? openTotal : 1, source, reason: "OPEN_POSITIONS" };
  }
  if (sawLiveField || ledgerKnownFlat) {
    return { known: true, flat: true, open_positions: 0, source, reason: "FLAT" };
  }
  return { known: true, flat: true, open_positions: 0, source: "status", reason: "NO_OPEN_INVENTORY_REPORTED" };
}

// ------------------------------------------------------------------------------------------------------------------
// R-069 / DAY2-10: runtime free-disk check on the state root using fs.statfsSync when available. Never throws.
// ------------------------------------------------------------------------------------------------------------------
function existingAncestor(dir) {
  let cur = path.resolve(dir);
  for (;;) {
    try {
      fs.statSync(cur);
      return cur;
    } catch {
      const parent = path.dirname(cur);
      if (parent === cur) return cur;
      cur = parent;
    }
  }
}

export function readDiskSpace(
  dir,
  { minFreeBytes = DEFAULT_DISK_FREE_MIN_BYTES, statfsImpl = typeof fs.statfsSync === "function" ? fs.statfsSync : null } = {},
) {
  const threshold = Number.isFinite(minFreeBytes) && minFreeBytes >= 0 ? Math.floor(minFreeBytes) : DEFAULT_DISK_FREE_MIN_BYTES;
  if (typeof statfsImpl !== "function") {
    return { available: false, diskFreeBytes: null, diskTotalBytes: null, minFreeBytes: threshold, diskLow: false, error: "STATFS_UNAVAILABLE" };
  }
  try {
    const target = existingAncestor(dir);
    const st = statfsImpl(target);
    if (!st || typeof st !== "object") {
      return { available: false, diskFreeBytes: null, diskTotalBytes: null, minFreeBytes: threshold, diskLow: false, error: "STATFS_INVALID" };
    }
    const bsize = typeof st.bsize === "bigint" ? Number(st.bsize) : Number(st.bsize);
    const rawAvail = st.bavail !== undefined ? st.bavail : st.bfree;
    const availBlocks = typeof rawAvail === "bigint" ? Number(rawAvail) : Number(rawAvail);
    const totalBlocks = typeof st.blocks === "bigint" ? Number(st.blocks) : Number(st.blocks);
    if (!Number.isFinite(bsize) || bsize <= 0 || !Number.isFinite(availBlocks) || availBlocks < 0) {
      return { available: false, diskFreeBytes: null, diskTotalBytes: null, minFreeBytes: threshold, diskLow: false, error: "STATFS_INVALID" };
    }
    const diskFreeBytes = Math.floor(bsize * availBlocks);
    const diskTotalBytes = Number.isFinite(totalBlocks) && totalBlocks >= 0 ? Math.floor(bsize * totalBlocks) : null;
    const diskLow = threshold > 0 && diskFreeBytes < threshold;
    return { available: true, diskFreeBytes, diskTotalBytes, minFreeBytes: threshold, diskLow, error: null };
  } catch (e) {
    return {
      available: false,
      diskFreeBytes: null,
      diskTotalBytes: null,
      minFreeBytes: threshold,
      diskLow: false,
      error: scrubSecrets(String((e && (e.code || e.name)) || "STATFS_ERROR")).slice(0, 40),
    };
  }
}

// ------------------------------------------------------------------------------------------------------------------
// Supervisor
// ------------------------------------------------------------------------------------------------------------------
const LIVE_STATES = new Set(["PENDING", "STARTING", "RUNNING", "BACKOFF", "DRAINING", "STOPPING", "REFUSED_SIGNER_COLLISION"]);
const ONCE_TERMINAL = new Set(["DISABLED", "NOT_DEPLOYED", "COMPLETED", "FAILED", "BOT_HALTED", "GLOBAL_HALTED", "QUARANTINED", "STOPPED"]);

class BotRuntime {
  constructor(spec) {
    this.spec = spec;
    this.state = !spec.enabled ? "DISABLED" : !spec.deployed ? "NOT_DEPLOYED" : "PENDING";
    this.child = null;
    this.pid = null;
    this.gen = 0;
    this.handledGen = 0;
    this.gasGrace = null; // the open first-reading grace episode (opt-in grace only): see gasGraceCovers()
    this.gasGraceStale = false; // its file could not be deleted when the episode ended: retried
    this.startedMonoMs = null; // this run's start on the monotonic clock, and whether this run has published a gas reading
    this.gasReadSinceStart = false; // of its own yet (opt-in grace only)
    this.startedMs = null;
    this.nextStartMs = 0;
    this.backoffMs = 0;
    this.crashTimes = [];
    this.deadmanStopTimes = [];
    this.lastDeadmanStopMs = null;
    this.consecutiveFailures = 0;
    this.totalStarts = 0;
    this.totalFailures = 0;
    this.lastExit = null;
    // W61 B10 (G5) soak counters, supervisor-process lifetime: first spawn, completed child runtimes, deadman stops.
    this.firstStartedMs = null;
    this.completedUptimeMs = 0;
    this.deadmanStopsTotal = 0;
    this.quarantinedSinceMs = null;
    this.quarantineReason = null;
    this.signerRefusal = null;
    this.stopReason = null;
    this.stopRequestedMs = null;
    this.killTimer = null;
    this.forceKilled = false;
    this.exitWaiters = [];
    this.tail = [];
    this.heartbeat = null;
    this.lastHbCheckMs = 0;
    this.clockSkewWarned = false;
    this.clockSkewMs = 0;
    this.lastClockSkewWarnMs = -Infinity;
    this.drainReason = null;
    this.drainStartedMs = null;
    this.drainDeadlineMs = null;
    this.drainInventory = null;
    this.reduceOnlyRun = null; // { reason, sinceMs } while a reduce-only child is alive
    this.reduceOnlyStarts = 0;
    this.reduceOnlyFailures = 0; // reduce-only runs that ended without the ledger going flat (backoff exponent)
    this.reduceOnlyNextMs = 0;
    this.lastReduceOnly = null;
    // W69 round 3/4: hard-kill latch { reason, sinceMs, heldBy, persisted, writeFailed }. While set, no process with this
    // bot's key starts (reduce-only or normal). Durable as `<botStateDir>/HARD_KILL`; cleared only when the owner deletes
    // that file (persisted, then ENOENT), never by a HALT or GLOBAL_HALT being lifted.
    this.hardKilled = null;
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

/** Milliseconds on the host's monotonic clock (CLOCK_MONOTONIC / QueryPerformanceCounter): one clock for every process of a boot. */
const monotonicMs = () => Number(process.hrtime.bigint() / 1_000_000n);
const GAS_GRACE_SCHEMA = "apex.fleet_supervisor.gas_grace.v1";

function bootMs() {
  return Math.round((Date.now() - os.uptime() * 1000) / 1000) * 1000;
}

/** Kernel boot id (Linux); elsewhere the rounded boot time. Tells a reboot apart from a restart on the same host. */
function bootId() {
  try {
    const id = fs.readFileSync("/proc/sys/kernel/random/boot_id", "utf8").trim();
    if (/^[0-9a-f-]{8,64}$/i.test(id)) return id;
  } catch {
    /* not Linux */
  }
  return `boot_ms:${bootMs()}`;
}

/** Windows boot ids are a rounded boot time ("boot_ms:N") that drifts by a rounding step: tolerate this much. */
export const BOOT_MS_TOLERANCE_MS = 2_000;

/** Same kernel boot? Linux boot ids compare exactly; two "boot_ms:N" ids (no kernel boot id) within ±2 s are the same boot. */
export function sameBootId(a, b) {
  if (typeof a !== "string" || typeof b !== "string" || !a || !b) return false;
  const ma = a.match(/^boot_ms:(-?\d{1,16})$/);
  const mb = b.match(/^boot_ms:(-?\d{1,16})$/);
  if (ma && mb) return Math.abs(Number(ma[1]) - Number(mb[1])) <= BOOT_MS_TOLERANCE_MS;
  return a === b;
}

/**
 * The pid namespace this process lives in (Linux: "pid:[4026531836]"). A container and its host share the kernel boot id
 * but not pids: a host supervisor's pid is ESRCH (or another process) inside the container, so a pid is only probed when
 * the holder recorded the same namespace. Without /proc (Windows, macOS) a stable per-platform marker.
 */
export function pidNamespace() {
  try {
    const ns = fs.readlinkSync("/proc/self/ns/pid");
    if (/^pid:\[\d{1,20}\]$/.test(ns)) return ns;
  } catch {
    /* no /proc */
  }
  return `nons:${process.platform}`;
}

/** A `.recovery` directory left by a supervisor killed between mkdir and rmdir is cleared after this long. */
export const RECOVERY_STALE_MS = 30_000;
/** The host lease heartbeat is rewritten this often; a lease not refreshed for LEASE_STALE_MS has no live owner. */
export const LEASE_HEARTBEAT_MS = 30_000;
export const LEASE_STALE_MS = 3 * LEASE_HEARTBEAT_MS;
/** Consecutive unreadable lock checks (not ENOENT, not a foreign body) before the lock counts as lost. */
export const LOCK_CHECK_MAX_ERRORS = 3;
const HOST_ID_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;
/** Image / distribution default hostnames shared by many machines: as a host id they would let two hosts share one lease. */
export const GENERIC_HOST_IDS = Object.freeze(["localhost", "localhost.localdomain", "localhost6", "ubuntu", "debian", "apex-server"]);

/** The drop-in template's placeholder (deploy/systemd/apex-mev-fleet.service.d/host-id.conf.example) and its kind: never an id. */
const PLACEHOLDER_HOST_ID_RE = /^(?:replace[-_]?with|change[-_]?me)|placeholder/i;

/**
 * This host's fleet id: APEX_FLEET_HOST_ID, else (disarmed only) the hostname. R-081: an ARMED fleet (`requireExplicit`)
 * needs an explicit fleet id, never the hostname: the unit's default APEX_FLEET_HOST_ID=%H IS the hostname (a cloned VM image
 * keeps it), so an id equal to os.hostname() is refused too; set it in the drop-in
 * deploy/systemd/apex-mev-fleet.service.d/host-id.conf.example. Generic, placeholder or empty names are always refused.
 */
export function fleetHostId(env = process.env, { requireExplicit = false, hostname = os.hostname() } = {}) {
  const explicit = String(env.APEX_FLEET_HOST_ID ?? "").trim();
  if (requireExplicit && (!explicit || explicit.toLowerCase() === String(hostname ?? "").trim().toLowerCase())) {
    throw new LockError(
      "an armed fleet needs an explicit APEX_FLEET_HOST_ID that is not the machine hostname (systemd %H, which a cloned image keeps): " +
        "set this host's unique fleet id in the host-id.conf drop-in",
      { refused: true },
    );
  }
  const raw = explicit || String(os.hostname() ?? "").trim();
  if (!raw) throw new LockError("the fleet host id is empty: set APEX_FLEET_HOST_ID to this host's unique name", { refused: true });
  if (PLACEHOLDER_HOST_ID_RE.test(raw)) throw new LockError(`APEX_FLEET_HOST_ID is still the template placeholder: set this host's unique name`, { refused: true });
  if (!HOST_ID_RE.test(raw)) throw new LockError("APEX_FLEET_HOST_ID must match " + HOST_ID_RE.source, { refused: true });
  if (GENERIC_HOST_IDS.includes(raw.toLowerCase())) {
    throw new LockError(`the fleet host id "${raw}" is a generic default shared by many machines: set APEX_FLEET_HOST_ID to this host's unique name`, { refused: true });
  }
  return raw;
}

/** A `.recovery` owner.json's nonce, or null (none written, garbage, or no string nonce). */
const recoveryNonceOf = (owner) => (owner && typeof owner === "object" && typeof owner.nonce === "string" ? owner.nonce : null);

/** Lock nonces held by live supervisors in THIS process: a lock naming our own pid is ours only if its nonce is here. */
const HELD_LOCK_NONCES = new Set();

function pidAlive(pid) {
  if (!Number.isInteger(pid) || pid <= 0) return false;
  try {
    process.kill(pid, 0);
    return true;
  } catch (e) {
    return e?.code !== "ESRCH";
  }
}

// ---- outbound alerts (R-062 DAY2-1, N-003) ----------------------------------------------------------------------
// Off unless configured: APEX_FLEET_ALERT_URL (an ntfy topic URL; optional APEX_FLEET_NTFY_TOKEN Bearer) gets one message per
// change in the open problems and a repeat every APEX_FLEET_ALERT_REPEAT_S while any stays open; APEX_FLEET_HEARTBEAT_URL (an
// outside dead-man, e.g. healthchecks.io) gets a GET every APEX_FLEET_HEARTBEAT_EVERY_S while the supervisor holds its lock.
// Sends are fire-and-forget after the halt work of a tick, one in flight per channel, with a timeout: an alert never blocks or
// delays a halt. No URL, topic or token is ever logged or handed to a child (FLEET_ALERT_ENV_RE).
export const CLOCK_DRIFT_DEFAULT = "/var/lib/apex/clock_drift.json"; // deploy/stage1_7_vps_bootstrap.sh apex-clock-gate --watch
const ALERT_MIN_GAP_MS = 60_000;
const ALERT_TIMEOUT_MS = 10_000;
const ALERT_RECENT_MS = 3_600_000; // a DEADMAN_STALE or a failed HALT/quarantine write stays an open problem for an hour
const CLOCK_CHECK_MS = 60_000;
const CLOCK_STALE_MS = 30 * 60_000; // the drift timer rewrites the file every 5 minutes
const ALERT_CLEAR_HOLD_MS = 5 * 60_000; // an all-clear is sent only after nothing has been open for this long
const alertUrgentKey = (k) => k.startsWith("GLOBAL_HALT") || k.includes("_WRITE_FAILED");

function alertHttpUrl(raw) {
  const s = String(raw ?? "").trim();
  if (!s) return null;
  try {
    const u = new URL(s);
    if (u.username || u.password) return null; // fetch refuses credentials in a URL: every send would fail silently
    return u.protocol === "https:" || u.protocol === "http:" ? u.href : null;
  } catch {
    return null;
  }
}

/** The fleet's alert settings from the operator's environment. Everything off when unset or malformed. */
export function fleetAlertConfig(env = {}) {
  const secs = (name, dflt) => {
    const raw = String(env[name] ?? "").trim();
    const n = /^\d{1,6}$/.test(raw) ? Number(raw) * 1000 : NaN;
    return n >= 60_000 && n <= 86_400_000 ? n : dflt;
  };
  return Object.freeze({
    url: alertHttpUrl(env.APEX_FLEET_ALERT_URL),
    token: String(env.APEX_FLEET_NTFY_TOKEN ?? "").trim(),
    heartbeatUrl: alertHttpUrl(env.APEX_FLEET_HEARTBEAT_URL),
    repeatMs: secs("APEX_FLEET_ALERT_REPEAT_S", 30 * 60_000),
    heartbeatMs: secs("APEX_FLEET_HEARTBEAT_EVERY_S", 15 * 60_000),
    clockFile: String(env.APEX_CLOCK_DRIFT_STATUS ?? "").trim() || CLOCK_DRIFT_DEFAULT,
    // printable ASCII only: a non-ASCII or control character makes the Title header invalid and every send would throw
    host: (String(env.APEX_FLEET_HOST_ID ?? "").trim() || os.hostname()).replace(/[^\x20-\x7e]/g, "?").slice(0, 64),
  });
}

/** N-003: the clock alarm file. null when absent (no timer on this host); any other state but a fresh "ok" is an alarm. */
export function readClockDrift(file, nowMs) {
  const bad = (state) => ({ state, alarm: true, offset_s: null });
  let doc;
  try {
    const st = fs.lstatSync(file);
    if (!st.isFile() || st.size > 4096) return bad("UNREADABLE");
    doc = JSON.parse(fs.readFileSync(file, "utf8"));
  } catch (e) {
    return e && e.code === "ENOENT" ? null : bad("UNREADABLE");
  }
  const at = Date.parse(doc?.at_utc);
  if (!doc || doc.schema !== "apex.clock_drift.v1" || !Number.isFinite(at)) return bad("UNREADABLE");
  const offset = /^-?\d{1,6}(?:\.\d{1,12})?$/.test(String(doc.offset_s)) ? String(doc.offset_s) : null;
  if (Math.abs(nowMs - at) > CLOCK_STALE_MS) return { ...bad("STALE"), offset_s: offset };
  const state = ["ok", "alarm", "blocked", "unsynced"].includes(doc.state) ? doc.state : "UNKNOWN";
  return { state, alarm: state !== "ok", offset_s: offset };
}

function alertErrorCode(e) {
  if (e && (e.name === "TimeoutError" || e.name === "AbortError")) return "TIMEOUT";
  return scrubSecrets(String((e && (e.code || e.name)) || "SEND_FAILED")).slice(0, 40);
}

export class FleetSupervisor {
  /**
   * @param {object} o
   * @param {object} o.cfg       result of resolveConfig()
   * @param {object} [o.env]     the operator's environment (children get a hardened copy)
   * @param {Function} [o.clock] ms wall clock
   * @param {Function} [o.monoClock] ms monotonic clock (the gas first-reading grace deadline)
   * @param {Function} [o.echo]  receives every event as one JSON line (stdout under systemd -> journald)
   * @param {boolean} [o.lock]   single-instance lock (default true)
   * @param {Function} [o.probe] existence probe, fail-closed (injectable for tests)
   */
  constructor({
    cfg,
    env = process.env,
    clock = Date.now,
    monoClock = monotonicMs,
    echo = null,
    lock = true,
    probe = probeFile,
    gasFloors = null,
    gasBalances = null,
    gasFloorHaltOnBreach = false,
    metricsFile = null,
    fetchImpl = globalThis.fetch,
    statfsImpl = typeof fs.statfsSync === "function" ? fs.statfsSync : null,
  } = {}) {
    assertExclusiveBots(cfg.bots); // resolveConfig refuses the pair already; a hand-built cfg must not slip past it
    this.cfg = cfg;
    this.t = cfg.tunables;
    this.paths = cfg.paths;
    this.env = env;
    this.clock = clock;
    this.monoClock = monoClock;
    this.echo = echo;
    this.useLock = lock;
    this.lockHeld = false;
    this.probe = probe;
    this.gasFloors = gasFloors ?? cfg.gasFloors ?? null;
    this.gasBalances = gasBalances;
    this.gasFloorHaltOnBreach = Boolean(gasFloorHaltOnBreach);
    this.metricsFile = metricsFile ? path.resolve(metricsFile) : null;
    const arm = effectiveFleetArm(cfg, env);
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
    this.globalHardKilled = null; // { reason, sinceMs, persisted, writeFailed }: <stateRoot>/HARD_KILL; cleared only by the owner deleting it
    this.emptyHaltIds = new Map(); // per-bot HALT files this process created EMPTY (disk full): released like HALT_MARKER files
    this.emptyEntriesOffIds = new Map(); // per-bot ENTRIES_OFF files this process created EMPTY (disk full)
    this.statfsImpl = typeof statfsImpl === "function" ? statfsImpl : null;
    this.diskCheckedMs = -Infinity;
    this.diskHealth = {
      available: false,
      diskFreeBytes: null,
      diskTotalBytes: null,
      minFreeBytes: this.t.diskMinFreeBytes,
      diskLow: false,
      checkedAtMs: null,
      error: null,
    };
    this.alertCfg = fleetAlertConfig(env);
    this.alertState = { told: new Set(), closedAt: new Map(), emptySinceMs: null, wasOpen: false, lastAttemptMs: -Infinity, lastSentMs: -Infinity, inFlight: false, hbInFlight: false,
      hbLastMs: -Infinity, clockCheckedMs: -Infinity, clock: null, recent: new Map() };
    this.fetchImpl = fetchImpl;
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
    this.fatal = null; // { type, exitCode } once LOCK_LOST / FLEET_LEASE_LOST failed closed
    this.fatalDone = null;
    this.onFatal = null;
    this.lockCheckErrors = 0;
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
    if (type === "DEADMAN_STALE" || /_WRITE_FAILED$/.test(type)) this.alertState.recent.set(`${type}:${ev.bot ?? "fleet"}`, ev.ts_ms);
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
    const skewWarningBots = [];
    const drainingBots = [];
    const deadmanRecoveryBots = [];
    for (const [id, b] of this.bots) {
      counts[b.state] = (counts[b.state] ?? 0) + 1;
      const crashes = b.crashTimes.filter((ts) => now - ts <= this.t.crashWindowMs).length;
      const deadmanStopsInWindow = b.deadmanStopTimes.filter((ts) => now - ts <= this.t.deadmanWindowMs).length;
      const inDeadmanRecovery =
        b.spec.enabled &&
        b.spec.deployed &&
        b.state !== "QUARANTINED" &&
        ((b.lastDeadmanStopMs !== null && this.t.deadmanRecoveryMs > 0 && now - b.lastDeadmanStopMs <= this.t.deadmanRecoveryMs) ||
          (b.state === "STOPPING" && b.stopReason === "DEADMAN_STALE") ||
          (b.state === "BACKOFF" && b.lastExit?.reason === "DEADMAN_STALE"));
      if (b.spec.enabled && b.spec.deployed) {
        if (b.clockSkewWarned) skewWarningBots.push(id);
        if (b.state === "DRAINING") drainingBots.push(id);
        if (inDeadmanRecovery) deadmanRecoveryBots.push(id);
      }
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
        first_started_ms: b.firstStartedMs,
        cumulative_uptime_ms: b.completedUptimeMs + (b.startedMs !== null && b.alive() ? Math.max(0, now - b.startedMs) : 0),
        restarts_total: Math.max(0, b.totalStarts - 1),
        last_exit_code: b.lastExit ? b.lastExit.code : null,
        deadman_stops_total: b.deadmanStopsTotal,
        deadman_stops_in_window: deadmanStopsInWindow,
        last_deadman_stop_ms: b.lastDeadmanStopMs,
        deadman_recovery: inDeadmanRecovery,
        total_starts: b.totalStarts,
        total_failures: b.totalFailures,
        consecutive_failures: b.consecutiveFailures,
        crashes_in_window: crashes,
        backoff_ms: b.backoffMs,
        next_start_ms: b.state === "BACKOFF" ? b.nextStartMs : null,
        quarantined_since_ms: b.quarantinedSinceMs,
        quarantine_reason: b.quarantineReason,
        draining: b.state === "DRAINING",
        drain_reason: b.drainReason,
        drain_started_ms: b.drainStartedMs,
        drain_deadline_ms: b.drainDeadlineMs,
        drain_inventory: b.drainInventory,
        reduce_only: b.reduceOnlyRun !== null,
        reduce_only_starts: b.reduceOnlyStarts,
        last_reduce_only: b.lastReduceOnly,
        hard_kill_latch: b.hardKilled ? {
          reason: b.hardKilled.reason,
          since_ms: b.hardKilled.sinceMs,
          held_by: b.hardKilled.heldBy,
          file: this.rel(b.spec.hardKillFile),
          persisted: b.hardKilled.persisted === true,
        } : null,
        hard_kill_file: this.hardKillFileStatus(b.spec.hardKillFile),
        signer_refusal: b.signerRefusal,
        last_exit: b.lastExit,
        heartbeat: b.heartbeat,
        clock_skew_warning: Boolean(b.clockSkewWarned),
        clock_skew_ms: b.clockSkewMs,
        live_armed_key: b.spec.liveArmedKey,
        live_armed_keys_required: b.spec.requiredArmedKeys ?? [b.spec.liveArmedKey],
        live_armed_effective: b.liveEffective,
        halt_file: this.rel(b.spec.haltFile),
        entries_off_file: b.spec.entriesOffFile ? this.rel(b.spec.entriesOffFile) : null,
        status_file: b.spec.statusPath ? this.rel(b.spec.statusPath) : null,
        gas_status_file: b.spec.gasStatusPath ? this.rel(b.spec.gasStatusPath) : null,
        output_tail: b.tail.slice(-3),
      };
    }
    const floors = {};
    for (const asset of Object.keys(GAS_FLOOR_SPECS)) {
      const f = resolveGasFloorSpec(asset, this.gasFloors);
      floors[asset] = { min_balance: f.minBalance, min_base_units: f.minBaseUnits.toString(), decimals: f.decimals };
    }
    const telemetryPresent = this.hasGasTelemetrySource();
    const clockState = this.alertState.clock;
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
        host_id: this.lease ? this.lease.host_id : null,
        node: process.version,
      },
      global_halt: {
        path: this.rel(this.paths.globalHalt),
        default_path: this.paths.globalHaltDefault && !samePath(this.paths.globalHaltDefault, this.paths.globalHalt) ? this.rel(this.paths.globalHaltDefault) : null,
        present: this.state === "GLOBAL_HALTED",
        since_ms: this.haltSinceMs,
        note: this.haltNote,
        error: this.haltError,
        hard_kill_latch: this.globalHardKilled ? {
          reason: this.globalHardKilled.reason,
          since_ms: this.globalHardKilled.sinceMs,
          file: this.rel(this.paths.globalHardKill),
          persisted: this.globalHardKilled.persisted === true,
        } : null,
        hard_kill_file: this.hardKillFileStatus(this.paths.globalHardKill),
        default_hard_kill_file: this.paths.globalHardKillDefault && !samePath(this.paths.globalHardKillDefault, this.paths.globalHardKill)
          ? this.hardKillFileStatus(this.paths.globalHardKillDefault)
          : null,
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
      diskFreeBytes: this.diskHealth.diskFreeBytes,
      diskLow: Boolean(this.diskHealth.diskLow),
      disk: {
        available: Boolean(this.diskHealth.available),
        diskFreeBytes: this.diskHealth.diskFreeBytes,
        diskTotalBytes: this.diskHealth.diskTotalBytes,
        minFreeBytes: this.diskHealth.minFreeBytes,
        diskLow: Boolean(this.diskHealth.diskLow),
        checked_at_ms: this.diskHealth.checkedAtMs,
        error: this.diskHealth.error,
      },
      clock_health: {
        drift_state: clockState ? clockState.state : "ABSENT",
        drift_alarm: Boolean(clockState && clockState.alarm),
        offset_s: clockState ? clockState.offset_s : null,
        skew_warning_bots: skewWarningBots.sort(),
      },
      draining_bots: drainingBots.sort(),
      deadman_recovery_bots: deadmanRecoveryBots.sort(),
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
    if (!this.verifyLockHeld()) return; // lost: failClosed is stopping every child
    this.beatLease(now);
    if (this.fatal) return;
    if (this.dirty || now - this.lastStatusMs >= this.t.statusIntervalMs) this.writeStatus(now);
  }

  // ---- single-instance lock ----------------------------------------------------------------------------------------
  /**
   * Take `.recovery` (the mutex around replacing a stale lock) with mkdir; returns the nonce written to its owner.json.
   *
   * A `.recovery` older than RECOVERY_STALE_MS whose recorded owner is dead (or from another boot, or never recorded) was
   * left by a supervisor killed mid-recovery. It is cleared and this start then EXITS 1 instead of continuing: the next
   * restart takes the mkdir mutex normally. Judging the folder stale and removing it are two steps, so clear-and-continue
   * let two starters that both judged the old folder stale each remove "the" folder and mkdir a new one: the second
   * removal deleted the first starter's fresh folder and both replaced the dead holder's lock (two fleets on one key).
   * Here the stale folder is first renamed to a unique name (of several concurrent clearers exactly one wins the rename,
   * the others see ENOENT), the renamed folder is removed only if it is still the very folder judged stale (same dev,
   * inode, owner nonce and mtime, and still stale; otherwise it is handed back), and nobody enters the critical section on the strength of a clearance. The
   * per-tick lock check (verifyLockHeld) is the backstop for anything that still slips through.
   */
  enterRecovery(recovery) {
    try {
      fs.mkdirSync(recovery);
    } catch (e) {
      if (e.code !== "EEXIST") throw e;
      const judged = this.staleRecovery(recovery);
      if (!judged) throw new LockError("supervisor lock recovery is in progress (" + path.basename(recovery) + "); retry later");
      const cleared = this.clearStaleRecovery(recovery, judged);
      throw new LockError(
        (cleared
          ? "cleared a stale supervisor lock recovery ("
          : this.recoveryMismatch
            ? `handed back a supervisor lock recovery that is not the folder judged stale (${this.recoveryMismatch === "not stale" ? "it is not stale" : `its ${this.recoveryMismatch} did not match`}; `
            : "another start is clearing a stale supervisor lock recovery (it renamed the folder first; ") +
          path.basename(recovery) +
          "); exiting so the next start takes the lock normally",
      );
    }
    const nonce = randomBytes(16).toString("hex");
    try {
      fs.writeFileSync(path.join(recovery, "owner.json"), JSON.stringify({ pid: process.pid, pid_ns: pidNamespace(), boot_id: bootId(), nonce }), { flag: "wx" });
    } catch (e) {
      fs.rmSync(recovery, { recursive: true, force: true });
      throw e;
    }
    return nonce;
  }

  /** Leave `.recovery`: remove it only while it is still ours (its owner.json carries our nonce), never a successor's. */
  leaveRecovery(recovery, nonce) {
    let owner = null;
    try {
      owner = JSON.parse(readHead(path.join(recovery, "owner.json"), 512));
    } catch {
      /* gone or replaced */
    }
    if (owner && owner.nonce === nonce) fs.rmSync(recovery, { recursive: true, force: true });
  }

  /** null while `.recovery` may belong to a live recovery; otherwise the stale folder judged: (dev, ino), owner nonce (or null), mtime. */
  staleRecovery(recovery) {
    let st;
    try {
      st = fs.lstatSync(recovery, { bigint: true });
    } catch (e) {
      if (e.code === "ENOENT") return null; // gone meanwhile: the next start's mkdir decides
      throw e;
    }
    if (!st.isDirectory()) {
      throw new LockError("supervisor lock recovery path " + path.basename(recovery) + " is not a directory; the owner must inspect and delete it", { refused: true });
    }
    if (Date.now() - Number(st.mtimeMs) <= RECOVERY_STALE_MS) return null;
    let owner = null;
    try {
      owner = JSON.parse(readHead(path.join(recovery, "owner.json"), 512));
    } catch {
      /* killed before the owner was written, or garbage */
    }
    if (owner && typeof owner === "object" && this.judgeHolder(owner) !== "dead") return null;
    return { dev: st.dev, ino: st.ino, nonce: recoveryNonceOf(owner), mtimeMs: Number(st.mtimeMs) };
  }

  /** Rename the judged-stale `.recovery` away and delete it only if it is still that folder. True when it was cleared. */
  clearStaleRecovery(recovery, judged) {
    const grave = `${recovery}.stale-${process.pid}-${randomBytes(6).toString("hex")}`;
    this.recoveryMismatch = null; // which field handed the folder back: "inode" | "nonce" | "mtime" | "not stale"
    try {
      fs.renameSync(recovery, grave);
    } catch (e) {
      if (e.code === "ENOENT") return false; // another start renamed it first
      throw e;
    }
    let st = null;
    let owner = null;
    try {
      st = fs.lstatSync(grave, { bigint: true });
      owner = JSON.parse(readHead(path.join(grave, "owner.json"), 512));
    } catch {
      /* vanished, or no / garbage owner.json (nonce null) */
    }
    // (dev, ino) alone is not identity: ext4 hands a freed inode straight to the next mkdir, so a third start's fresh
    // .recovery can carry the judged folder's inode. Also require the judged owner nonce (or its absence) and that it is
    // still stale by its own mtime; anything else is a successor's folder and goes back.
    const sameInode = Boolean(st) && st.dev === judged.dev && st.ino === judged.ino;
    const mismatch = !sameInode ? "inode"
      : recoveryNonceOf(owner) !== (judged.nonce ?? null) ? "nonce"
      : Number(st.mtimeMs) !== judged.mtimeMs ? "mtime"
      : Date.now() - judged.mtimeMs > RECOVERY_STALE_MS ? null : "not stale";
    if (!mismatch) {
      fs.rmSync(grave, { recursive: true, force: true });
      this.emit("LOCK_RECOVERY_STALE_CLEARED", { stale_after_ms: RECOVERY_STALE_MS });
      return true;
    }
    this.recoveryMismatch = mismatch;
    // a newer .recovery replaced the stale one between the judgement and the rename: hand it back untouched
    try {
      fs.renameSync(grave, recovery);
    } catch {
      /* its owner's leaveRecovery no longer finds it; the next start sees no .recovery or a fresh one */
    }
    return false;
  }

  /** Same boot as this process? Kernel boot ids compare exactly; a lock's boot_ms keeps its ±120 s; boot_ms ids ±2 s. */
  holderSameBoot(held) {
    const ours = bootId();
    if (typeof held.boot_id === "string" && !held.boot_id.startsWith("boot_ms:") && !ours.startsWith("boot_ms:")) return held.boot_id === ours;
    if (Number.isFinite(held.boot_ms)) return Math.abs(held.boot_ms - bootMs()) <= 120_000;
    if (typeof held.boot_id === "string") return sameBootId(held.boot_id, ours);
    return true; // no boot recorded: never call a holder dead on that ground alone
  }

  /**
   * Is the process recorded in a lock body or a recovery owner still running?
   *  - "dead":     another boot; or our own pid without a nonce this process holds (a restarted container reuses pid 1/7)
   *                or a pid that no longer exists (both only within the same pid namespace).
   *  - "alive":    same boot, same pid namespace, the pid exists (or is a lock this very process holds).
   *  - "other_ns": same boot, another pid namespace (a container and its host on one state/paper): the pid cannot be
   *                probed, so it counts as alive unless the host lease names that very holder and it stopped or fell
   *                silent for LEASE_STALE_MS (a crashed container).
   */
  judgeHolder(held, lease = null) {
    if (!held || typeof held !== "object" || !Number.isInteger(held.pid) || held.pid <= 0) return "dead";
    if (!this.holderSameBoot(held)) return "dead";
    if (typeof held.pid_ns === "string" && held.pid_ns !== pidNamespace()) {
      const named = lease && lease.pid === held.pid && lease.pid_ns === held.pid_ns && (typeof held.boot_id !== "string" || sameBootId(lease.boot_id, held.boot_id));
      return named && this.leaseSilent(lease) ? "dead" : "other_ns";
    }
    if (held.pid === process.pid) return typeof held.nonce === "string" && HELD_LOCK_NONCES.has(held.nonce) ? "alive" : "dead";
    return pidAlive(held.pid) ? "alive" : "dead";
  }

  acquireLock() {
    if (!this.useLock || this.lockHeld) return;
    const file = this.paths.lock;
    const nonce = randomBytes(16).toString("hex");
    const body = JSON.stringify({ pid: process.pid, pid_ns: pidNamespace(), boot_ms: bootMs(), boot_id: bootId(), started_ms: this.clock(), nonce });
    const claim = () => writeFileExclusiveSync(file, body, { requireLink: true }) === "WROTE";
    try {
      fs.mkdirSync(path.dirname(file), { recursive: true });
      const recovery = file + ".recovery";
      const recoveryNonce = this.enterRecovery(recovery);
      try {
        if (!claim()) {
          let held = null;
          try {
            const stat = fs.lstatSync(file);
            if (!stat.isFile() || stat.size > 512) {
              throw new LockError("supervisor lock " + path.basename(file) + " has an invalid file type or size; the owner must inspect and delete it", { refused: true });
            }
            held = JSON.parse(fs.readFileSync(file, "utf8"));
          } catch (e) {
            if (!(e instanceof SyntaxError) && e.code !== "ENOENT") throw e;
          }
          // the lease is checked read-only BEFORE the held lock is touched: a state leased to another host, or a live
          // sibling of this host id on another boot, must never lose its lock file to this start
          const lease = this.checkLease();
          const holder = this.judgeHolder(held, lease);
          if (holder === "alive") throw new LockError("another fleet supervisor is running (pid " + held.pid + ")", { refused: true });
          if (holder === "other_ns") {
            throw new LockError(
              `another fleet supervisor is running in another pid namespace (pid ${held.pid}, ${String(held.pid_ns).slice(0, 40)}): a container and a host ` +
                `supervisor (or two containers) on one state root would run two fleets on the same keys. Run only one. If it is gone, a start after its lease ` +
                `heartbeat is ${LEASE_STALE_MS / 1000} s old takes over.`,
              { refused: true },
            );
          }
          try {
            fs.unlinkSync(file);
          } catch (e) {
            if (e.code !== "ENOENT") throw e;
          }
          if (!claim()) throw new LockError("supervisor lock is contended", { refused: true });
        }
      } finally {
        this.leaveRecovery(recovery, recoveryNonce);
      }
    } catch (e) {
      if (e instanceof LockError) throw e;
      throw new LockError("cannot acquire the supervisor lock: " + (e.code || "EIO"));
    }
    this.lockHeld = true;
    this.lockBody = body;
    this.lockNonce = nonce;
    this.lockCheckErrors = 0;
    HELD_LOCK_NONCES.add(nonce);
    try {
      this.acquireLease();
    } catch (e) {
      this.releaseLock();
      if (e instanceof LockError) throw e;
      throw new LockError("cannot write the fleet host lease: " + (e.code || "EIO"));
    }
  }

  /**
   * Every tick: is the lock file still exactly our body? Missing or foreign (another supervisor replaced it: a stale-lock
   * race, a container that could not see our pid) means two fleets may run on one key: LOCK_LOST, every child stopped,
   * exit 2. A read error other than ENOENT counts as lost after LOCK_CHECK_MAX_ERRORS in a row. False once lost.
   */
  verifyLockHeld() {
    if (this.fatal) return false;
    if (!this.lockHeld) return true;
    let verdict;
    let code = null;
    let fd = null;
    try {
      fd = fs.openSync(this.paths.lock, "r");
      const buf = Buffer.alloc(1024);
      const n = fs.readSync(fd, buf, 0, buf.length, 0);
      verdict = buf.subarray(0, n).toString("utf8") === this.lockBody ? "ours" : "foreign";
    } catch (e) {
      code = String((e && e.code) || "EIO");
      verdict = code === "ENOENT" || code === "ENOTDIR" ? "missing" : "unreadable";
    } finally {
      if (fd !== null) {
        try {
          fs.closeSync(fd);
        } catch {
          /* nothing to close */
        }
      }
    }
    if (verdict === "ours") {
      this.lockCheckErrors = 0;
      return true;
    }
    if (verdict === "unreadable" && ++this.lockCheckErrors < LOCK_CHECK_MAX_ERRORS) return true;
    this.failClosed("LOCK_LOST", { lock: this.rel(this.paths.lock), reason: verdict === "unreadable" ? `unreadable ${this.lockCheckErrors}x (${code})` : verdict });
    return false;
  }

  /**
   * Fail closed: another supervisor took this state root (LOCK_LOST, FLEET_LEASE_LOST). Two fleets on one key must never
   * run, so every child is stopped and the run finishes with exit 2 (systemd does not restart it). Once only.
   */
  failClosed(type, fields = {}) {
    if (this.fatal) return;
    this.fatal = { type, exitCode: EXIT.USAGE };
    this.emit(type, { ...fields, action: "STOP_ALL_CHILDREN_EXIT_2" });
    this.fatalDone = Promise.resolve(this.shutdown(type)).then(() => {
      if (this.onceResolve) {
        const resolve = this.onceResolve;
        this.onceResolve = null;
        this.finished = true;
        const bots = {};
        for (const [id, b] of this.bots) bots[id] = b.state;
        resolve({ exitCode: this.fatal.exitCode, bots });
      }
      if (this.onFatal) this.onFatal(this.fatal);
      return this.fatal;
    });
  }

  // ---- host lease ------------------------------------------------------------------------------------------------
  /**
   * fleet_owner.json records which host owns this state root (host id + boot id + pid namespace + heartbeat). A state
   * directory copied to a second host carries the first host's lease, so the copy refuses to start (exit 2) instead of
   * running a second fleet on the same EVM keys. Only the owner clears it: delete fleet_owner.json on the host taking over.
   */
  readLease() {
    const file = this.paths.ownerLease;
    let st;
    try {
      st = fs.lstatSync(file);
    } catch (e) {
      if (e.code === "ENOENT") return null;
      throw e;
    }
    if (!st.isFile() || st.size > 4096) throw new LockError("fleet host lease " + path.basename(file) + " has an invalid file type or size; the owner must inspect and delete it", { refused: true });
    try {
      const lease = JSON.parse(fs.readFileSync(file, "utf8"));
      if (lease && typeof lease.host_id === "string") return lease;
    } catch {
      /* fall through */
    }
    throw new LockError("fleet host lease " + path.basename(file) + " is unreadable; the owner must inspect and delete it", { refused: true });
  }

  /** A lease whose owner stopped cleanly, or whose heartbeat is older than LEASE_STALE_MS (or missing), has no live owner. */
  leaseSilent(lease) {
    if (Number.isFinite(lease.stopped_ms)) return true;
    return !Number.isFinite(lease.heartbeat_ms) || this.clock() - lease.heartbeat_ms > LEASE_STALE_MS;
  }

  /**
   * Read-only lease check (never writes). Refuses (exit 2) a state root leased to another host id; backs off (exit 1) from
   * a fresh lease of this host id written on another boot: a live sibling sharing the host id (cloned VM, shared volume),
   * or a reboot seconds ago, either way retried until that heartbeat is LEASE_STALE_MS old. Returns the lease (or null).
   */
  checkLease() {
    if (!this.paths.ownerLease) return null;
    const hostId = fleetHostId(this.env, { requireExplicit: this.botsArmed === true });
    const held = this.readLease();
    if (!held) return null;
    if (held.host_id !== hostId) {
      throw new LockError(
        `this state root is leased to fleet host "${scrubSecrets(held.host_id.slice(0, 128))}", not "${hostId}": refusing to run a second fleet on the same keys. ` +
          `If that host is retired, the owner deletes ${path.basename(this.paths.ownerLease)} here to take over.`,
        { refused: true },
      );
    }
    if (!sameBootId(held.boot_id, bootId()) && !this.leaseSilent(held)) {
      const age = Math.max(0, Math.round((this.clock() - held.heartbeat_ms) / 1000));
      throw new LockError(
        `the lease of fleet host "${hostId}" was refreshed ${age} s ago by another boot: a live sibling with the same host id (give every host its own ` +
          `APEX_FLEET_HOST_ID) or a reboot moments ago; retrying until its heartbeat is ${LEASE_STALE_MS / 1000} s old`,
      );
    }
    return held;
  }

  acquireLease() {
    if (!this.paths.ownerLease) return;
    const held = this.checkLease();
    const now = this.clock();
    const lease = {
      schema: "apex.fleet_owner.v1",
      host_id: fleetHostId(this.env, { requireExplicit: this.botsArmed === true }),
      boot_id: bootId(),
      pid: process.pid,
      pid_ns: pidNamespace(),
      lock_nonce: this.lockNonce ?? null,
      acquired_ms: now,
      heartbeat_ms: now,
      previous_boot_id: held ? held.boot_id ?? null : null,
    };
    atomicWriteFileSync(this.paths.ownerLease, `${JSON.stringify(lease, null, 2)}\n`);
    this.lease = lease;
    this.leaseBeatMs = now;
  }

  /** The lease on disk is the one this run wrote (same host, boot, pid, pid namespace and lock nonce). */
  isOurLease(held) {
    const l = this.lease;
    return Boolean(held && l && held.host_id === l.host_id && held.boot_id === l.boot_id && held.pid === l.pid && held.pid_ns === l.pid_ns && held.lock_nonce === l.lock_nonce);
  }

  /** Refresh the lease heartbeat. A lease that is no longer ours is never overwritten: FLEET_LEASE_LOST fails closed (exit 2). */
  beatLease(now) {
    if (!this.lease || this.leaseLost || this.fatal || now - this.leaseBeatMs < LEASE_HEARTBEAT_MS) return;
    this.leaseBeatMs = now;
    let held;
    try {
      held = this.readLease();
    } catch (e) {
      if (!(e instanceof LockError)) {
        this.statusWriteErrors++; // transient I/O: the next beat retries
        return;
      }
      held = { host_id: "(invalid lease file)" };
    }
    if (held && !this.isOurLease(held)) {
      this.leaseLost = true;
      this.failClosed("FLEET_LEASE_LOST", { host_id: this.lease.host_id, now_held_by: scrubSecrets(String(held.host_id).slice(0, 128)) });
      return;
    }
    try {
      const next = { ...this.lease, heartbeat_ms: now };
      atomicWriteFileSync(this.paths.ownerLease, `${JSON.stringify(next, null, 2)}\n`);
      this.lease = next;
    } catch {
      this.statusWriteErrors++;
    }
  }

  releaseLock() {
    if (!this.lockHeld) return;
    this.lockHeld = false;
    HELD_LOCK_NONCES.delete(this.lockNonce);
    try {
      if (readHead(this.paths.lock, 512) === this.lockBody) {
        // still ours, so nobody else can be writing the lease: mark it stopped (a restart in a new pid namespace need not wait it out)
        try {
          const held = this.lease && !this.leaseLost ? this.readLease() : null;
          if (held && this.isOurLease(held)) atomicWriteFileSync(this.paths.ownerLease, `${JSON.stringify({ ...this.lease, stopped_ms: this.clock() }, null, 2)}\n`);
        } catch {
          /* the lease stays as last beaten: it ages out */
        }
        fs.unlinkSync(this.paths.lock);
      }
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
    // N-011 / R-122: before the lock, the lease or any child: two armed bots on one key or one executor per chain refuse
    if (mode === "run") assertArmedSignersDistinct(this.cfg, this.env, { fleetLiveArmed: this.fleetLiveArmed });
    // R-081: with any bot armed the lease needs an explicit fleet host id, never the hostname (checkLease / acquireLease)
    this.botsArmed = this.fleetLiveArmed && effectivelyArmedBots(this.cfg, this.env, { fleetLiveArmed: true }).length > 0;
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
      host_id: this.lease ? this.lease.host_id : null,
    });
    this.restoreHardKillLatches();
    for (const b of this.bots.values()) {
      if (mode === "once") b.liveEffective = "0";
      if (b.spec.enabled && b.spec.deployed && this.safeProbe(this.quarantineMarker(b)).present) {
        b.state = "QUARANTINED";
        const saved = Number(readHead(this.quarantineMarker(b), 64).trim());
        b.quarantinedSinceMs = Number.isSafeInteger(saved) && saved > 0 ? saved : this.startedMs;
      }
      if (b.liveEffective === "1") this.emit("LIVE_ARMED_PASSTHROUGH", { bot: b.spec.id, key: b.spec.liveArmedKey, keys: b.spec.requiredArmedKeys ?? [b.spec.liveArmedKey] });
      // before any HALT of ours is released: a supervisor restart continues an open grace episode, it never begins a new one
      if (mode === "run" && this.t.gasTelemetryGraceMs > 0 && b.spec.enabled && b.spec.deployed) this.restoreGasGrace(b, this.startedMs);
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
    if (!this.verifyLockHeld()) return; // never start or keep a child once another supervisor holds the lock
    try {
      if (this.globalHaltWriteFailed) this.persistGlobalHalt();
      this.syncHardKillLatches();
      const halt = this.checkGlobalHalt();
      if (halt.present) {
        if (this.state !== "GLOBAL_HALTED") this.enterGlobalHalt(now, halt);
        else this.enforceGlobalHalt(now);
        for (const bot of this.managedBots()) {
          if (bot.state === "GLOBAL_HALTED" || bot.state === "BOT_HALTED") this.maybeReduceOnlyRestart(bot, now, "GLOBAL_HALT");
        }
      } else if (this.state === "GLOBAL_HALTED" && this.anyChildStopping()) {
        this.enforceGlobalHalt(now); // GLOBAL_HALT was removed but a SIGTERM'd child is still dying: finish the stop first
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
    try {
      this.checkDiskHealth(now);
      this.checkClockHealth(now);
    } catch (e) {
      this.emit("HEALTH_CHECK_ERROR", { error: scrubSecrets(e && e.message) });
    }
    this.maintainStatus(now);
    try {
      this.alertTick(now); // after every halt action of this pass; never awaited
    } catch (e) {
      this.emit("ALERT_ERROR", { error: alertErrorCode(e) });
    }
  }

  /** R-069 / DAY2-10: periodic free-disk check on the state root (never crashes if statfsSync is absent). */
  checkDiskHealth(now) {
    if (now - this.diskCheckedMs < this.t.diskCheckIntervalMs) return;
    this.diskCheckedMs = now;
    const prev = this.diskHealth;
    const res = readDiskSpace(this.cfg.stateRoot, { minFreeBytes: this.t.diskMinFreeBytes, statfsImpl: this.statfsImpl });
    const next = { ...res, checkedAtMs: now };
    this.diskHealth = next;
    if (next.diskLow && !prev.diskLow) {
      this.emit("DISK_LOW", {
        diskFreeBytes: next.diskFreeBytes,
        minFreeBytes: next.minFreeBytes,
        state_root: this.rel(this.cfg.stateRoot),
      });
    } else if (!next.diskLow && prev.diskLow && next.available) {
      this.emit("DISK_RECOVERED", {
        diskFreeBytes: next.diskFreeBytes,
        minFreeBytes: next.minFreeBytes,
      });
    }
    if (next.error && next.error !== "STATFS_UNAVAILABLE" && next.error !== prev.error) {
      this.emit("DISK_CHECK_ERROR", { error: next.error });
    }
    if (prev.diskLow !== next.diskLow || prev.available !== next.available || prev.error !== next.error) {
      this.dirty = true;
    }
  }

  /** N-003 / DAY2-10: periodic clock_drift.json check surfaced in both status/health and alerts. */
  checkClockHealth(now) {
    if (this.mode !== "run" || this.finished) return;
    const a = this.alertState;
    if (now - a.clockCheckedMs < CLOCK_CHECK_MS) return;
    a.clockCheckedMs = now;
    const c = readClockDrift(this.alertCfg.clockFile, now);
    if ((c?.state ?? null) !== (a.clock?.state ?? null)) {
      this.emit("CLOCK_DRIFT", { state: c ? c.state : "ABSENT", offset_s: c?.offset_s ?? null });
      this.dirty = true;
    }
    a.clock = c;
  }

  // ---- outbound alerts (R-062 DAY2-1, N-003, R-069 DAY2-10) ------------------------------------------------------
  /** Open problems now, keyed: GLOBAL_HALT, disk low, quarantine, draining, bot HALT, gas floor, deadman/writes, clock. */
  alertConditions(now) {
    const open = new Map();
    if (this.state === "GLOBAL_HALTED") open.set("GLOBAL_HALT", `GLOBAL_HALT engaged${this.haltError ? ` (${this.haltError})` : ""}`);
    if (this.globalHaltWriteFailed) open.set("GLOBAL_HALT_NOT_ON_DISK", "GLOBAL_HALT held in memory only: the disk write failed");
    if (this.globalHardKilled) {
      open.set("GLOBAL_HARD_KILL", `fleet HARD_KILLED (${this.rel(this.paths.globalHardKill)}${this.globalHardKilled.persisted ? " is present" : " held in memory only: the disk write failed"}; only the owner deleting it clears the kill)`);
    }
    if (this.diskHealth?.diskLow) {
      open.set("DISK_LOW", `disk low on state root: ${this.diskHealth.diskFreeBytes} bytes free (min ${this.diskHealth.minFreeBytes})`);
    }
    for (const bot of this.bots.values()) {
      const id = bot.spec.id;
      if (bot.state === "QUARANTINED") {
        const why = bot.quarantineReason === "DEADMAN_LOOP" ? "deadman loop" : "crash loop";
        open.set(`QUARANTINED:${id}`, `${id} QUARANTINED (${why}; owner release needed)`);
      }
      if (bot.state === "DRAINING") open.set(`DRAINING:${id}`, `${id} DRAINING (${bot.drainReason ?? "HALT"}; ENTRIES_OFF active)`);
      if (bot.state === "BOT_HALTED" || bot.state === "GLOBAL_HALTED") {
        // W69 round 5: name the real cause; a HARD_KILL file is not cleared by deleting HALT
        const hk = this.hardKillCause(bot);
        if (hk) {
          open.set(`HALTED:${id}`, `${id} HARD_KILLED (${hk.scope === "BOT" ? "its" : "the fleet"} HARD_KILL file ${hk.file}${hk.memoryOnly ? " is held in memory only: the disk write failed" : " is present"}; only the owner deleting it clears the kill)`);
        } else if (bot.state === "BOT_HALTED") {
          const kill = this.checkImmediateKill(bot);
          open.set(`HALTED:${id}`, kill.present ? `${id} HALTED (${kill.reason} file ${this.rel(kill.file)} is present)` : `${id} HALTED (its HALT file is present)`);
        }
      }
      if (bot.state === "REFUSED_SIGNER_COLLISION") open.set(`SIGNER_COLLISION:${id}`, `${id} REFUSED_SIGNER_COLLISION (armed respawn refused: shared key or executor)`);
      if (bot.gasWatchdog?.breached) open.set(`GAS_FLOOR:${id}`, `${id} GAS_FLOOR ${bot.gasWatchdog.status ?? "BREACHED"}`);
      if (bot.clockSkewWarned) open.set(`CLOCK_SKEW:${id}`, `${id} heartbeat clock skew warning (+${bot.clockSkewMs}ms)`);
    }
    for (const [key, at] of this.alertState.recent) {
      if (now - at > ALERT_RECENT_MS) this.alertState.recent.delete(key);
      else open.set(key, `${key.replace(":", " ")} within the last hour`);
    }
    const c = this.alertState.clock;
    if (c && c.alarm) open.set("CLOCK", `clock ${c.state}${c.offset_s ? ` offset ${c.offset_s}s` : ""} (clock_drift.json)`);
    return open;
  }

  /** Fire-and-forget request: one in flight per channel, bounded by a timeout. Never throws, never logs the URL. */
  alertSend(channel, url, init, onDone) {
    const flag = channel === "HEARTBEAT" ? "hbInFlight" : "inFlight";
    this.alertState[flag] = true;
    Promise.resolve()
      .then(() => this.fetchImpl(url, { ...init, signal: AbortSignal.timeout(ALERT_TIMEOUT_MS) }))
      .then((res) => {
        if (!res || !res.ok) throw Object.assign(new Error("http"), { code: `HTTP_${res ? res.status : "NONE"}` });
        onDone(null);
      })
      .catch((e) => {
        this.emit(channel === "HEARTBEAT" ? "ALERT_HEARTBEAT_FAILED" : "ALERT_SEND_FAILED", { error: alertErrorCode(e) });
        onDone(e);
      })
      .finally(() => {
        this.alertState[flag] = false;
      });
  }

  alertTick(now) {
    if (this.mode !== "run" || this.finished) return;
    const a = this.alertState;
    const cfg = this.alertCfg;
    this.checkClockHealth(now);
    if (cfg.heartbeatUrl && !a.hbInFlight && now - a.hbLastMs >= cfg.heartbeatMs) {
      a.hbLastMs = now;
      this.alertSend("HEARTBEAT", cfg.heartbeatUrl, { method: "GET" }, () => {});
    }
    if (!cfg.url) return;
    const open = this.alertConditions(now);
    // A closed problem stays "told" for repeatMs before it can be NEW again, so a flapping condition (a clock or gas balance
    // hovering at its limit) cannot burn the ntfy quota and get the real GLOBAL_HALT push refused with 429. Urgent keys are
    // forgotten at once: a GLOBAL_HALT or a failed HALT write that reopens is always pushed as NEW.
    for (const k of a.told) {
      if (open.has(k)) { a.closedAt.delete(k); continue; }
      if (alertUrgentKey(k) || now - (a.closedAt.get(k) ?? now) >= cfg.repeatMs) { a.told.delete(k); a.closedAt.delete(k); }
      else if (!a.closedAt.has(k)) a.closedAt.set(k, now);
    }
    if (open.size) a.emptySinceMs = null;
    else if (a.emptySinceMs === null) a.emptySinceMs = now;
    if (a.inFlight || now - a.lastAttemptMs < ALERT_MIN_GAP_MS) return;
    const fresh = [...open.keys()].filter((k) => !a.told.has(k));
    const repeat = open.size > 0 && now - a.lastSentMs >= cfg.repeatMs;
    const cleared = open.size === 0 && a.wasOpen === true && now - a.emptySinceMs >= ALERT_CLEAR_HOLD_MS; // clear for 5 min first
    if (!fresh.length && !repeat && !cleared) return;
    const urgent = [...open.keys()].some(alertUrgentKey);
    const lines = cleared
      ? ["all clear: no open fleet problem"]
      : [...fresh.map((k) => `NEW ${open.get(k)}`), ...[...open.keys()].filter((k) => !fresh.includes(k)).map((k) => `OPEN ${open.get(k)}`)];
    const body = scrubSecrets([`fleet host ${cfg.host}: ${open.size} open`, ...lines.slice(0, 15), lines.length > 15 ? `+${lines.length - 15} more` : ""].join("\n").trim());
    const headers = { Title: `APEX fleet ${cfg.host}`.slice(0, 120), Priority: cleared ? "3" : urgent ? "5" : "4", Tags: cleared ? "white_check_mark" : "rotating_light" };
    if (cfg.token) headers.Authorization = `Bearer ${cfg.token}`;
    a.lastAttemptMs = now;
    const keys = new Set(open.keys());
    this.alertSend("NTFY", cfg.url, { method: "POST", headers, body }, (err) => {
      if (err) return;
      if (cleared) { a.told.clear(); a.closedAt.clear(); } // after an all-clear every problem is NEW again
      for (const k of keys) a.told.add(k);
      a.wasOpen = keys.size > 0;
      a.lastSentMs = now;
      this.emit("ALERT_SENT", { open: keys.size, new: fresh.length, cleared });
    });
  }

  anyChildAlive() {
    for (const b of this.bots.values()) if (b.alive()) return true;
    return false;
  }

  /** True when any child is alive and NOT in a graceful DRAINING state (e.g. mid-SIGTERM). */
  anyChildStopping() {
    for (const b of this.bots.values()) if (b.alive() && b.state !== "DRAINING") return true;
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
    if (r.present) return { present: true, error: r.error ? `GLOBAL_HALT_UNREADABLE:${r.error}` : null, file: this.paths.globalHalt };
    // W62 review P1-1: under a relocated state root the checkout's real state/paper/GLOBAL_HALT halts this fleet too (read only)
    const dflt = this.paths.globalHaltDefault;
    if (dflt && !samePath(dflt, this.paths.globalHalt)) {
      const d = this.safeProbe(dflt);
      if (d.present) return { present: true, error: d.error ? `DEFAULT_GLOBAL_HALT_UNREADABLE:${d.error}` : null, file: dflt };
    }
    return { present: false, error: null, file: null };
  }

  managedBots() {
    return [...this.bots.values()].filter((b) => b.spec.enabled);
  }

  haltText(now, reason, marker = HALT_MARKER) {
    return `${marker} ${new Date(now).toISOString()} pid=${process.pid} reason=${reason}\n`;
  }

  writeBotHalt(bot, now, reason, marker = HALT_MARKER) {
    let r;
    try {
      r = writeFileExclusiveSync(bot.spec.haltFile, this.haltText(now, reason, marker));
    } catch (e) {
      try {
        // R-082: disk full -> an EMPTY HALT still lands and every bot's reader halts on existence alone
        const made = createEmptyFileExclusiveSync(bot.spec.haltFile);
        if (made.result === "WROTE" && marker === HALT_MARKER) this.emptyHaltIds.set(bot.spec.haltFile, made.id);
        this.emit(made.result === "WROTE" ? "BOT_HALT_WRITTEN" : "BOT_HALT_PRESERVED", { bot: bot.spec.id, marker, empty: true, error: scrubSecrets((e && e.code) || "EIO") });
      } catch {
        this.emit("BOT_HALT_WRITE_FAILED", { bot: bot.spec.id, error: scrubSecrets((e && e.code) || "EIO") });
      }
      return;
    }
    this.emit(r === "WROTE" ? "BOT_HALT_WRITTEN" : "BOT_HALT_PRESERVED", { bot: bot.spec.id, marker });
  }

  /** True when `file` is still the empty marker this process created (same inode, still empty): ours to release. */
  ownEmptyFile(map, file) {
    const id = map.get(file);
    try {
      return Boolean(id) && fileIdentity(file) === id && fs.lstatSync(file).size === 0;
    } catch {
      return false;
    }
  }

  /** True when `file` is still the empty HALT this process created (same inode, still empty): ours to release. */
  ownEmptyHalt(file) {
    return this.ownEmptyFile(this.emptyHaltIds, file);
  }

  /**
   * R-246 / GPTBLIND-2: atomically write `<botStateDir>/ENTRIES_OFF` (never overwriting an existing file), with the same
   * O_CREAT|O_EXCL empty-file fallback on ENOSPC / full disk as HALT flags. Returns true if the flag is on disk.
   */
  writeBotEntriesOff(bot, now, reason, marker = ENTRIES_OFF_MARKER) {
    if (!bot.spec.entriesOffFile) return false;
    let r;
    try {
      r = writeFileExclusiveSync(bot.spec.entriesOffFile, this.haltText(now, reason, marker));
    } catch (e) {
      try {
        const made = createEmptyFileExclusiveSync(bot.spec.entriesOffFile);
        if (made.result === "WROTE" && marker === ENTRIES_OFF_MARKER) {
          this.emptyEntriesOffIds.set(bot.spec.entriesOffFile, made.id);
        }
        this.emit(made.result === "WROTE" ? "BOT_ENTRIES_OFF_WRITTEN" : "BOT_ENTRIES_OFF_PRESERVED", {
          bot: bot.spec.id,
          marker,
          empty: true,
          error: scrubSecrets((e && e.code) || "EIO"),
        });
        return true;
      } catch {
        this.emit("BOT_ENTRIES_OFF_WRITE_FAILED", {
          bot: bot.spec.id,
          error: scrubSecrets((e && e.code) || "EIO"),
        });
        return false;
      }
    }
    this.emit(r === "WROTE" ? "BOT_ENTRIES_OFF_WRITTEN" : "BOT_ENTRIES_OFF_PRESERVED", { bot: bot.spec.id, marker });
    return true;
  }

  /**
   * Release a gas-floor or reduce-only ENTRIES_OFF file written by this supervisor when the bot's HALT is cleared by the
   * owner (never while a child is alive; never a file the owner wrote).
   */
  releaseBotGasFloorEntriesOff(bot) {
    if (!bot.spec.entriesOffFile || bot.alive()) return;
    const head = readHead(bot.spec.entriesOffFile, 64);
    if (!head.startsWith(GAS_FLOOR_ENTRIES_OFF_MARKER) && !head.startsWith(REDUCE_ONLY_ENTRIES_OFF_MARKER)) return;
    try {
      fs.unlinkSync(bot.spec.entriesOffFile);
      this.emit("ENTRIES_OFF_MARKER_RELEASED", { bot: bot.spec.id });
    } catch (e) {
      this.emit("ENTRIES_OFF_MARKER_RELEASE_FAILED", { bot: bot.spec.id, error: scrubSecrets((e && e.code) || "EIO") });
    }
  }

  /**
   * Explicit immediate-kill escape hatch (FLATTEN or HARD_KILL file, per-bot or state-root). Never waits for drain.
   * Only checks files that actually exist or fail to probe; returns { present, reason, file, error }.
   */
  checkImmediateKill(bot) {
    const candidates = [
      [bot.spec.flattenFile, "BOT_FLATTEN"],
      [bot.spec.hardKillFile, "BOT_HARD_KILL"],
      [this.paths.globalFlatten, "GLOBAL_FLATTEN"],
      [this.paths.globalHardKill, "GLOBAL_HARD_KILL"],
    ];
    if (this.paths.globalFlattenDefault && !samePath(this.paths.globalFlattenDefault, this.paths.globalFlatten)) {
      candidates.push([this.paths.globalFlattenDefault, "DEFAULT_GLOBAL_FLATTEN"]);
    }
    if (this.paths.globalHardKillDefault && !samePath(this.paths.globalHardKillDefault, this.paths.globalHardKill)) {
      candidates.push([this.paths.globalHardKillDefault, "DEFAULT_GLOBAL_HARD_KILL"]);
    }
    for (const [file, reason] of candidates) {
      if (!file) continue;
      const r = this.safeProbe(file);
      if (r.present) return { present: true, reason, file, error: r.error };
    }
    return { present: false, reason: null, file: null, error: null };
  }

  /** True when a running bot should drain open inventory via ENTRIES_OFF instead of immediate SIGTERM. */
  shouldDrainOnHalt(bot, { hardKill = false } = {}) {
    if (hardKill || this.mode !== "run") return false;
    if (!bot.spec.inventoryDrainOnHalt || bot.liveEffective !== "1" || !bot.alive()) return false;
    if (this.checkImmediateKill(bot).present) return false;
    return true;
  }

  /**
   * Begin or continue a graceful ENTRIES_OFF drain for an armed inventory-holding bot (meme_jito_bot).
   * Writes ENTRIES_OFF atomically (with full-disk empty fallback), monitors status until flat or bounded deadline,
   * and falls back to immediate SIGTERM if already flat, if FLATTEN/hard-kill is present, or if both flags failed to land.
   */
  beginOrContinueDrain(bot, reason, now) {
    const marker = reason === "GAS_FLOOR_BREACHED" ? GAS_FLOOR_ENTRIES_OFF_MARKER : ENTRIES_OFF_MARKER;
    const entriesOffOk = this.safeProbe(bot.spec.entriesOffFile).present || this.writeBotEntriesOff(bot, now, reason, marker);
    const haltPresent = this.safeProbe(bot.spec.haltFile).present;
    if (!entriesOffOk && !haltPresent) {
      this.emit("BOT_DRAIN_FAILED_CLOSED", { bot: bot.spec.id, reason: "ENTRIES_OFF_AND_HALT_UNWRITABLE" });
      this.requestStop(bot, reason, now);
      return;
    }
    if (bot.state === "DRAINING") {
      if (reason === "GLOBAL_HALT" && bot.drainReason !== "GAS_FLOOR_BREACHED" && bot.drainReason !== REDUCE_ONLY_DRAIN_REASON) bot.drainReason = "GLOBAL_HALT";
      this.monitorDrain(bot, now);
      return;
    }
    const inv = readBotInventoryStatus(bot.spec);
    bot.drainInventory = inv;
    if (inv.flat) {
      this.emit("BOT_DRAIN_COMPLETE", {
        bot: bot.spec.id,
        drain_reason: reason,
        reason: inv.reason ?? "ALREADY_FLAT",
        elapsed_ms: 0,
        open_positions: 0,
        source: inv.source,
      });
      this.requestStop(bot, reason, now);
      return;
    }
    bot.state = "DRAINING";
    bot.drainReason = reason;
    bot.drainStartedMs = now;
    bot.drainDeadlineMs = now + bot.spec.drainDeadlineMs;
    this.dirty = true;
    this.emit("BOT_DRAIN_STARTED", {
      bot: bot.spec.id,
      pid: bot.pid,
      drain_reason: reason,
      deadline_ms: bot.spec.drainDeadlineMs,
      drain_deadline_at_ms: bot.drainDeadlineMs,
      open_positions: inv.open_positions,
      inventory_reason: inv.reason,
      source: inv.source,
      entries_off_file: this.rel(bot.spec.entriesOffFile),
    });
  }

  monitorDrain(bot, now) {
    if (!bot.alive() || bot.state !== "DRAINING") return;
    const kill = this.checkImmediateKill(bot);
    if (kill.present) {
      const stopReason = bot.drainReason === "GAS_FLOOR_BREACHED" ? "GAS_FLOOR_HARD_KILL" : "GLOBAL_HALT_HARD_KILL";
      this.emit("BOT_DRAIN_ABORTED", { bot: bot.spec.id, reason: kill.reason, elapsed_ms: now - (bot.drainStartedMs ?? now) });
      this.requestStop(bot, stopReason, now);
      return;
    }
    const marker = bot.drainReason === "GAS_FLOOR_BREACHED" ? GAS_FLOOR_ENTRIES_OFF_MARKER
      : bot.drainReason === REDUCE_ONLY_DRAIN_REASON ? REDUCE_ONLY_ENTRIES_OFF_MARKER : ENTRIES_OFF_MARKER;
    if (!this.safeProbe(bot.spec.entriesOffFile).present) {
      this.writeBotEntriesOff(bot, now, `${bot.drainReason ?? "HALT"} re-asserted`, marker);
    }
    const inv = readBotInventoryStatus(bot.spec);
    bot.drainInventory = inv;
    if (inv.flat) {
      this.emit("BOT_DRAIN_COMPLETE", {
        bot: bot.spec.id,
        drain_reason: bot.drainReason,
        reason: "FLAT",
        elapsed_ms: now - (bot.drainStartedMs ?? now),
        open_positions: 0,
        source: inv.source,
      });
      this.requestStop(bot, bot.drainReason ?? "GLOBAL_HALT", now);
      return;
    }
    if (bot.drainDeadlineMs !== null && now >= bot.drainDeadlineMs) {
      this.emit("BOT_DRAIN_TIMEOUT", {
        bot: bot.spec.id,
        drain_reason: bot.drainReason,
        elapsed_ms: now - (bot.drainStartedMs ?? now),
        deadline_ms: bot.spec.drainDeadlineMs,
        open_positions: inv.open_positions,
        inventory_reason: inv.reason,
      });
      this.requestStop(bot, bot.drainReason ?? "GLOBAL_HALT", now);
    }
  }

  /**
   * Programmatic immediate-kill escape hatch: aborts any drain and sends SIGTERM immediately, and LATCHES the bot
   * (bot.hardKilled) so no process with its key starts again, reduce-only or not, until the owner deletes
   * `<botStateDir>/HARD_KILL` (written here before any signal; W69 round 4). The bot's own HALT always carries
   * HARD_KILL_HALT_MARKER afterwards, inside GLOBAL_HALT too (W69 round 5: an own GLOBAL marker is replaced), so the bot
   * halts itself, lifting GLOBAL_HALT never releases it, and deleting HARD_KILL alone restarts the bot reduce-only.
   * The latch is set even when the child is already gone; the return value still says whether one was stopped.
   */
  hardKillBot(botOrId, reason = "HARD_KILL") {
    const bot = typeof botOrId === "string" ? this.bots.get(botOrId) : botOrId;
    if (!bot) return false;
    const now = this.clock();
    const safeReason = scrubSecrets(String(reason || "HARD_KILL")).slice(0, 80);
    bot.hardKilled = { reason: safeReason, sinceMs: now, heldBy: "HARD_KILL_FILE", persisted: false, writeFailed: false };
    this.persistHardKillLatch(bot.hardKilled, bot.spec.hardKillFile, { bot: bot.spec.id });
    this.markHardKillHalt(bot, now, `HARD_KILL:${safeReason}`);
    const heldBy = this.refreshHardKillHeldBy(bot);
    this.emit("BOT_HARD_KILL_LATCHED", { bot: bot.spec.id, reason: safeReason, held_by: heldBy });
    this.dirty = true;
    if (!bot.alive()) return false;
    if (bot.state === "DRAINING") {
      this.emit("BOT_DRAIN_ABORTED", { bot: bot.spec.id, reason: safeReason, elapsed_ms: now - (bot.drainStartedMs ?? now) });
    }
    this.emit("BOT_HARD_KILL", { bot: bot.spec.id, pid: bot.pid, reason: safeReason });
    return this.requestStop(bot, this.state === "GLOBAL_HALTED" ? "GLOBAL_HALT_HARD_KILL" : "HARD_KILL", now);
  }

  /**
   * W69 round 5: make the bot's HALT a hard-kill HALT (HARD_KILL_HALT_MARKER, never auto-released). Absent -> written
   * (empty on a full disk). Ours with the GLOBAL marker (or our tracked empty HALT) -> atomically replaced, so there is
   * no instant without a HALT. The owner's own HALT, or one already marked, is kept as it is.
   */
  markHardKillHalt(bot, now, reason) {
    const file = bot.spec.haltFile;
    if (!this.safeProbe(file).present) {
      this.writeBotHalt(bot, now, reason, HARD_KILL_HALT_MARKER);
      return;
    }
    const ownGlobal = this.ownEmptyHalt(file) || readHead(file, 64).startsWith(HALT_MARKER);
    if (!ownGlobal) return;
    try {
      atomicWriteFileSync(file, this.haltText(now, reason, HARD_KILL_HALT_MARKER));
      this.emptyHaltIds.delete(file);
      this.emit("BOT_HALT_MARKED_HARD_KILL", { bot: bot.spec.id });
    } catch (e) {
      // the GLOBAL-marker HALT stays; releaseOwnHaltMarkers() still never removes it while the bot is hard-killed
      this.emit("BOT_HALT_MARK_HARD_KILL_FAILED", { bot: bot.spec.id, error: scrubSecrets((e && e.code) || "EIO") });
    }
  }

  /**
   * W69 round 5: what on disk holds a hard-killed bot down besides its HARD_KILL latch, re-read from disk (status
   * `held_by`): "HARD_KILL_HALT" (its HALT carries HARD_KILL_HALT_MARKER), "GLOBAL_HALT" (its HALT is our GLOBAL marker),
   * "HALT" (the owner's HALT) or "HARD_KILL_FILE" (no HALT: only the HARD_KILL file).
   */
  refreshHardKillHeldBy(bot) {
    const latch = bot.hardKilled;
    if (!latch) return null;
    let heldBy = "HARD_KILL_FILE";
    if (this.safeProbe(bot.spec.haltFile).present) {
      const head = readHead(bot.spec.haltFile, 64);
      if (head.startsWith(HARD_KILL_HALT_MARKER)) heldBy = "HARD_KILL_HALT";
      else if (head.startsWith(HALT_MARKER) || this.ownEmptyHalt(bot.spec.haltFile)) heldBy = "GLOBAL_HALT";
      else heldBy = "HALT";
    }
    latch.heldBy = heldBy;
    return heldBy;
  }

  /**
   * Create a HARD_KILL latch file: exclusive with its text, else (ENOSPC, EDQUOT, EIO) EMPTY with O_CREAT|O_EXCL; an
   * existing regular file counts (the owner's, or ours from before a restart). Throws when neither lands.
   */
  writeHardKillFile(file, text) {
    let result;
    try {
      result = writeFileExclusiveSync(file, text, { requireLink: true });
    } catch {
      result = createEmptyFileExclusiveSync(file).result;
    }
    if (result === "EXISTS" && !fs.lstatSync(file).isFile()) throw Object.assign(new Error("HARD_KILL is not a file"), { code: "ENOTFILE" });
    if (process.platform !== "win32") {
      const directory = fs.openSync(path.dirname(file), "r");
      try {
        fs.fsyncSync(directory);
      } catch (e) {
        // W69 round 5: some filesystems refuse a directory fsync (EINVAL); the file itself is on disk
        if (!(e && e.code === "EINVAL")) throw e;
      } finally {
        fs.closeSync(directory);
      }
    }
    return result;
  }

  /**
   * W69 round 4: make a hard-kill latch durable. On success `persisted` (the file is on disk); on failure `writeFailed`,
   * retried by every tick (syncHardKillLatches). The in-memory latch holds either way.
   */
  persistHardKillLatch(latch, file, fields) {
    try {
      const result = this.writeHardKillFile(file, this.haltText(this.clock(), `HARD_KILL:${latch.reason}`, HARD_KILL_LATCH_MARKER));
      latch.persisted = true;
      latch.writeFailed = false;
      this.emit("HARD_KILL_FILE_WRITTEN", { ...fields, file: this.rel(file), result });
      return true;
    } catch (e) {
      if (!latch.writeFailed) this.emit("HARD_KILL_FILE_WRITE_FAILED", { ...fields, file: this.rel(file), error: scrubSecrets((e && e.code) || "EIO") });
      latch.writeFailed = true;
      return false;
    }
  }

  /**
   * W69 round 4, run at the top of every tick: retry a failed HARD_KILL write; clear a latch ONLY when its file was on
   * disk and now reads ENOENT (the owner deleted it). A probe error, or a file never written, keeps the latch.
   */
  syncHardKillLatches() {
    const sync = (latch, file, fields, clear, adopt) => {
      if (!latch) {
        // W69 round 5: a HARD_KILL file that appears at runtime (the owner's, or another tool's) is adopted at once
        const r = this.safeProbe(file);
        if (r.present) adopt({ reason: "HARD_KILL_FILE", sinceMs: this.clock(), heldBy: "HARD_KILL_FILE", persisted: true, writeFailed: false, probeError: r.error }, r.error);
        return;
      }
      if (!latch.persisted) {
        this.persistHardKillLatch(latch, file, fields);
        return;
      }
      const r = this.safeProbe(file);
      if (r.present || r.error) return;
      clear();
    };
    sync(this.globalHardKilled, this.paths.globalHardKill, {}, () => {
      this.globalHardKilled = null;
      this.emit("GLOBAL_HARD_KILL_LATCH_CLEARED", { by: "HARD_KILL_FILE_DELETED" });
      // W69 round 5: GLOBAL_HALT may have been lifted first; its markers were held for the kill and go now (a bot's
      // own hard-kill HALT is never released here: it is not ours to release)
      if (!this.checkGlobalHalt().present) this.releaseOwnHaltMarkers();
    }, (latch, error) => {
      this.globalHardKilled = latch;
      this.dirty = true;
      this.emit("GLOBAL_HARD_KILL_LATCH_ADOPTED", { file: this.rel(this.paths.globalHardKill), error });
    });
    for (const bot of this.bots.values()) {
      sync(bot.hardKilled, bot.spec.hardKillFile, { bot: bot.spec.id }, () => {
        bot.hardKilled = null;
        this.emit("BOT_HARD_KILL_LATCH_CLEARED", { bot: bot.spec.id, by: "HARD_KILL_FILE_DELETED" });
      }, (latch, error) => {
        bot.hardKilled = latch;
        this.dirty = true;
        this.emit("BOT_HARD_KILL_LATCH_ADOPTED", { bot: bot.spec.id, file: this.rel(bot.spec.hardKillFile), error });
      });
      if (bot.hardKilled) this.refreshHardKillHeldBy(bot);
    }
  }

  /** W69 round 4, at start(): a HARD_KILL file on disk (ours or the owner's, or unprobeable) restores its latch. */
  restoreHardKillLatches() {
    const restored = (file) => {
      const r = this.safeProbe(file);
      return r.present ? { reason: "HARD_KILL_FILE", sinceMs: this.startedMs, heldBy: "HARD_KILL_FILE", persisted: true, writeFailed: false, probeError: r.error } : null;
    };
    const g = restored(this.paths.globalHardKill);
    if (g && !this.globalHardKilled) {
      this.globalHardKilled = g;
      this.emit("GLOBAL_HARD_KILL_LATCH_RESTORED", { file: this.rel(this.paths.globalHardKill), error: g.probeError });
    }
    for (const bot of this.bots.values()) {
      const b = restored(bot.spec.hardKillFile);
      if (b && !bot.hardKilled) {
        bot.hardKilled = b;
        this.emit("BOT_HARD_KILL_LATCH_RESTORED", { bot: bot.spec.id, file: this.rel(bot.spec.hardKillFile), error: b.probeError });
      }
    }
  }

  /** W69 round 5 status: { path, present, error } of a HARD_KILL file, probed now (a probe error reads present). */
  hardKillFileStatus(file) {
    if (!file) return null;
    const r = this.safeProbe(file);
    return { path: this.rel(file), present: Boolean(r.present), error: r.error ?? null };
  }

  /**
   * W69 round 5: the HARD_KILL file holding `bot` down (its own latch or file, then the fleet's), as
   * { scope: "BOT" | "GLOBAL", file }, or null. Used so alerts and health name the real cause.
   */
  hardKillCause(bot) {
    if (bot.hardKilled || this.safeProbe(bot.spec.hardKillFile).present) {
      return { scope: "BOT", file: this.rel(bot.spec.hardKillFile), memoryOnly: Boolean(bot.hardKilled && !bot.hardKilled.persisted) };
    }
    if (this.globalHardKilled || this.safeProbe(this.paths.globalHardKill).present) {
      return { scope: "GLOBAL", file: this.rel(this.paths.globalHardKill), memoryOnly: Boolean(this.globalHardKilled && !this.globalHardKilled.persisted) };
    }
    if (this.paths.globalHardKillDefault && !samePath(this.paths.globalHardKillDefault, this.paths.globalHardKill)
      && this.safeProbe(this.paths.globalHardKillDefault).present) return { scope: "GLOBAL", file: this.rel(this.paths.globalHardKillDefault) };
    return null;
  }

  /** The hard-kill latch holding `bot` down (its own, then the global one), or null. */
  hardKillHold(bot) {
    if (bot.hardKilled) return "BOT_HARD_KILL_LATCH";
    if (this.globalHardKilled) return "GLOBAL_HARD_KILL_LATCH";
    return null;
  }

  /** Emits one refusal event per latch and event type (not one per tick). */
  emitHardKillRefusal(bot, type, hold) {
    const latch = bot.hardKilled ?? this.globalHardKilled;
    latch.refused ??= new Set();
    const key = `${type}:${bot.spec.id}`;
    if (latch.refused.has(key)) return;
    latch.refused.add(key);
    this.emit(type, { bot: bot.spec.id, reason: hold });
  }

  enterGlobalHalt(now, halt, { hardKill = false } = {}) {
    if (this.state === "GLOBAL_HALTED") {
      if (hardKill) {
        for (const bot of this.managedBots()) this.haltBot(bot, now, { hardKill: true });
      }
      return;
    }
    this.state = "GLOBAL_HALTED";
    this.haltSinceMs = now;
    this.haltError = halt.error;
    this.haltNote = halt.error ? null : scrubSecrets(readHead(halt.file ?? this.paths.globalHalt, 200)).trim().slice(0, 200) || null;
    this.emit("GLOBAL_HALT_ENGAGED", { error: halt.error, note: this.haltNote, hard_kill: hardKill });
    const reason = halt.error ? halt.error : "GLOBAL_HALT file present";
    for (const bot of this.managedBots()) {
      if (this.shouldDrainOnHalt(bot, { hardKill })) this.writeBotEntriesOff(bot, now, reason, ENTRIES_OFF_MARKER);
      this.writeBotHalt(bot, now, reason);
    }
    for (const bot of this.managedBots()) this.haltBot(bot, now, { hardKill });
  }

  haltBot(bot, now, { hardKill = false } = {}) {
    if (bot.alive()) {
      if (!hardKill && this.shouldDrainOnHalt(bot, { hardKill })) {
        this.beginOrContinueDrain(bot, "GLOBAL_HALT", now);
        return;
      }
      if (bot.state === "DRAINING") {
        this.emit("BOT_DRAIN_ABORTED", { bot: bot.spec.id, reason: hardKill ? "HARD_KILL" : "FLATTEN", elapsed_ms: now - (bot.drainStartedMs ?? now) });
      }
      this.requestStop(bot, hardKill ? "GLOBAL_HALT_HARD_KILL" : "GLOBAL_HALT", now);
      return;
    }
    if (["PENDING", "STARTING", "RUNNING", "BACKOFF", "DRAINING", "STOPPING", "IDLE_DISARMED", "REFUSED_SIGNER_COLLISION"].includes(bot.state)) {
      bot.state = "GLOBAL_HALTED"; // an idle bot halts too, and restarts fresh when GLOBAL_HALT is lifted
      bot.nextStartMs = 0;
    }
  }

  enforceGlobalHalt(now) {
    for (const bot of this.managedBots()) {
      if (!this.safeProbe(bot.spec.haltFile).present) this.writeBotHalt(bot, now, "GLOBAL_HALT re-asserted");
      if (bot.alive() && bot.state === "DRAINING") {
        this.monitorDrain(bot, now);
        continue;
      }
      if (bot.alive() && bot.state !== "STOPPING") this.haltBot(bot, now);
    }
  }

  leaveGlobalHalt(now) {
    if (this.checkGlobalHalt().present) return;
    const ownerCleared = this.haltError === null; // a GLOBAL_HALT file that was there and is deleted; not a probe error that passed
    this.state = "RUNNING";
    this.haltSinceMs = null;
    this.haltNote = null;
    this.haltError = null;
    this.releaseOwnHaltMarkers();
    // W69 round 4: lifting GLOBAL_HALT never clears a hard-kill latch (bot or global); only its HARD_KILL file does
    for (const bot of this.bots.values()) {
      if (ownerCleared) this.resetGasGrace(bot, "GLOBAL_HALT_CLEARED");
      if (bot.state === "DRAINING" && bot.alive() && bot.drainReason === "GLOBAL_HALT") {
        bot.state = "RUNNING";
        bot.drainReason = null;
        bot.drainStartedMs = null;
        bot.drainDeadlineMs = null;
        bot.drainInventory = null;
        this.emit("BOT_DRAIN_CANCELLED", { bot: bot.spec.id, reason: "GLOBAL_HALT_CLEARED" });
      } else if (bot.state === "GLOBAL_HALTED") {
        bot.state = "PENDING";
        bot.consecutiveFailures = 0;
        bot.crashTimes = [];
        bot.deadmanStopTimes = [];
        bot.lastDeadmanStopMs = null;
        bot.quarantineReason = null;
        bot.backoffMs = 0;
        bot.nextStartMs = now;
      }
    }
    this.emit("GLOBAL_HALT_CLEARED", {});
  }

  /**
   * Remove only the HALT and ENTRIES_OFF files this supervisor wrote (carrying our markers or tracked empty inodes).
   * W69 round 5: never for a hard-killed bot (its latch, or any HARD_KILL / FLATTEN file present): its HALT and
   * ENTRIES_OFF stay, so a direct run of the bot stays halted and deleting HARD_KILL alone restarts it reduce-only.
   */
  releaseOwnHaltMarkers() {
    if (this.checkGlobalHalt().present) return;
    for (const bot of this.managedBots()) {
      if (this.hardKillHold(bot) || this.checkImmediateKill(bot).present) {
        this.emit("HALT_MARKER_RELEASE_HELD", { bot: bot.spec.id, reason: this.hardKillHold(bot) ?? this.checkImmediateKill(bot).reason });
        continue;
      }
      const ownEmpty = this.ownEmptyHalt(bot.spec.haltFile);
      this.emptyHaltIds.delete(bot.spec.haltFile);
      if (ownEmpty || readHead(bot.spec.haltFile, 64).startsWith(HALT_MARKER)) {
        try {
          fs.unlinkSync(bot.spec.haltFile);
          this.emit("HALT_MARKER_RELEASED", { bot: bot.spec.id });
        } catch (e) {
          this.emit("HALT_MARKER_RELEASE_FAILED", { bot: bot.spec.id, error: scrubSecrets((e && e.code) || "EIO") });
        }
      }
      if (bot.spec.entriesOffFile) {
        const ownEmptyEo = this.ownEmptyFile(this.emptyEntriesOffIds, bot.spec.entriesOffFile);
        this.emptyEntriesOffIds.delete(bot.spec.entriesOffFile);
        const reduceOnlyMarker = !bot.alive() && readHead(bot.spec.entriesOffFile, 64).startsWith(REDUCE_ONLY_ENTRIES_OFF_MARKER);
        if (ownEmptyEo || reduceOnlyMarker || readHead(bot.spec.entriesOffFile, 64).startsWith(ENTRIES_OFF_MARKER)) {
          try {
            fs.unlinkSync(bot.spec.entriesOffFile);
            this.emit("ENTRIES_OFF_MARKER_RELEASED", { bot: bot.spec.id });
          } catch (e) {
            this.emit("ENTRIES_OFF_MARKER_RELEASE_FAILED", { bot: bot.spec.id, error: scrubSecrets((e && e.code) || "EIO") });
          }
        }
      }
    }
  }

  /** Trigger a unified kill switch across all managed bots (writes GLOBAL_HALT + per-bot HALT/ENTRIES_OFF + drain or SIGTERM). */
  triggerGlobalHalt(reason = "SIGNAL_KILLSWITCH", { hardKill = false } = {}) {
    const now = this.clock();
    const safeReason = scrubSecrets(String(reason || "SIGNAL_KILLSWITCH")).slice(0, 160);
    if (hardKill) {
      // latched before any child is signalled: no reduce-only (or normal) start until the owner clears GLOBAL_HALT
      this.globalHardKilled = { reason: safeReason, sinceMs: now, persisted: false, writeFailed: false };
      this.persistHardKillLatch(this.globalHardKilled, this.paths.globalHardKill, {});
      this.emit("GLOBAL_HARD_KILL_LATCHED", { reason: safeReason, persisted: this.globalHardKilled.persisted });
    }
    this.pendingGlobalHalt = this.haltText(now, safeReason);
    this.persistGlobalHalt();
    this.enterGlobalHalt(now, { present: true, error: this.globalHaltWriteFailed ? "GLOBAL_HALT_WRITE_FAILED" : null }, { hardKill });
    this.writeStatus(now);
  }

  persistGlobalHalt() {
    let first = null;
    try {
      let result;
      try {
        result = writeFileExclusiveSync(this.paths.globalHalt, this.pendingGlobalHalt, { requireLink: true });
      } catch (e) {
        // R-082 (FLEET-3): the text did not land (ENOSPC, EDQUOT, EIO): an EMPTY GLOBAL_HALT needs no data block, so it survives
        // a restart or reboot inside the full-disk window, and every reader (this supervisor, the bots, kill_status) halts on it
        first = e;
        result = createEmptyFileExclusiveSync(this.paths.globalHalt).result;
        this.emit("GLOBAL_HALT_WRITTEN_EMPTY", { result, error: scrubSecrets((e && e.code) || "EIO") });
      }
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
      this.emit("GLOBAL_HALT_WRITE_FAILED", { error: scrubSecrets(((first ?? e) && (first ?? e).code) || "EIO") });
    }
  }

  /**
   * Read optional per-bot gas balance telemetry (injected map, the bot's gas status file, or shared gas_balances.json).
   * The gas status file is `gasStatusFile` when the spec names one (meme_jito_bot: its keeper_status.json, read for gas
   * although it has no mtime deadman), else the deadman `statusFile`.
   */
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
    const gasPath = bot.spec.gasStatusPath ?? bot.spec.statusPath;
    if (gasPath) {
      // Strict mode (the default): one look, and an unreadable or unparsable status is ignored for gas extraction, as before.
      // Opt-in grace, armed bot: a status file that EXISTS and is not a JSON object is INVALID telemetry, never "no reading
      // yet". Every fleet bot writes its status by temp file + rename, so that is a real fault; but one look can lose a race
      // (Windows: EBUSY / EPERM against the rename; a half file from a writer that is not atomic), so it is declared only
      // after three looks 4 ms apart all fail. A look that could not read at all (UNREADABLE) says nothing about the content:
      // it stays "no reading", which the grace bounds by its one deadline and which halts at once outside the grace.
      const armedGrace = this.t.gasTelemetryGraceMs > 0 && bot.liveEffective === "1";
      let look = readStatusObject(gasPath);
      for (let again = 0; armedGrace && again < 2 && (look.kind === "UNPARSEABLE" || look.kind === "UNREADABLE"); again++) {
        sleepSync(4);
        look = readStatusObject(gasPath);
      }
      const parsed = look.kind === "OK" ? look.parsed : null;
      // a status whose gas fields are all null holds no reading: fall through to the shared gas_balances.json
      if (
        parsed &&
        (hasGasReading(parsed.gas_balance) ||
          hasGasReading(parsed.native_balance) ||
          hasGasReading(parsed.wallet_gas_balance) ||
          GAS_BALANCE_KEYS.some((key) => Object.hasOwn(parsed, key) && hasGasReading(parsed[key])) ||
          hasGasReading(parsed.gas) ||
          hasGasReading(parsed.gas_balances))
      ) {
        return parsed;
      }
      if (armedGrace && look.kind === "UNPARSEABLE") return GAS_TELEMETRY_UNPARSEABLE;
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

  /**
   * Opt-in first-reading grace (tunables.gasTelemetryGraceMs = G > 0; the default 0 keeps the strict behaviour and none of this
   * runs). An armed bot's own status file is the only producer of its gas reading, so on a first arm, or a restart more than
   * GAS_OBSERVATION_MAX_AGE_MS after its last reading, strict mode writes its HALT before it has ever run, and again each time
   * the owner deletes that HALT. The grace lets it start and publish that reading, inside ONE deadline per episode.
   *
   * EPISODE: the stretch in which an armed bot has no valid gas reading (MISSING or STALE; with the grace on those mean an
   * absent status, one with no reading in it, or a stamped reading gone stale, and nothing else: evaluateGasFloor graceActive).
   *   opens    at the first start attempt of the episode (trySpawn, just before the spawn): the anchor is taken on the monotonic
   *            clock and written to fleet_gas_grace/<bot> first. If that file cannot be written there is no grace: HALT.
   *            A run that started on its predecessor's still-fresh reading and has published none of its own when that one is
   *            overwritten or goes stale opens the episode then, anchored at THAT RUN'S START (a restarted bot blanks its
   *            status before its first balance read; without this a healthy restart inside 180 s would be halted).
   *   covers   a bot that is not running yet, and the running bot, while elapsed < G. A run that HAS published a reading of
   *            its own (stamped at or after its start) and loses it is halted at once, as in strict mode: its episode opens
   *            already expired, so that halt too holds until the owner acts.
   *   elapsed  the larger of the monotonic time since the anchor and the forward movement of the wall clock seen since then, so
   *            a backward wall-clock step cannot extend it and a forward step can only end it early.
   *   is NOT reset by a crash restart, a deadman restart, backoff, a signer-collision retry or a supervisor restart (the file
   *            carries the anchor and the boot id; an anchor from another boot, or an unreadable file, counts as expired).
   *   ends     with a valid OK reading, or with an explicit owner action: the bot's HALT deleted (seen present, then gone), a
   *            GLOBAL_HALT file deleted, a quarantine release. The next start attempt without a reading opens a new episode.
   *   expires  at elapsed >= G: HALT (GAS_FLOOR_HALT_MARKER) and a stop, like any gas breach, and it stays halted until the owner acts.
   * WORST CASE, armed with no valid gas reading, per episode and across any number of restarts: the HALT is written and the
   * stop begun no later than G + one tick (tickMs) after the episode's first start; the child is gone at most gracefulStopMs
   * later (a bot that drains inventory on halt gets ENTRIES_OFF at that same moment and exits within its drain deadline).
   * Defaults: G + 0.5 s to the HALT, + 10 s to the SIGKILL. An INVALID reading, a balance under the floor, GLOBAL_HALT and
   * the bot's own HALT are never covered: they stop the bot at once, in or out of the grace.
   */
  gasGraceCovers(bot, result, now) {
    const graceMs = this.t.gasTelemetryGraceMs ?? 0;
    if (!(graceMs > 0) || bot.liveEffective !== "1") return false;
    if (result.status !== "MISSING_TELEMETRY_FAIL_CLOSED" && result.status !== "STALE_TELEMETRY_FAIL_CLOSED") return false;
    if (!bot.gasGrace) {
      if (!bot.alive()) return true; // nothing started yet in this episode: trySpawn opens it at the spawn
      // a running child: anchored at ITS start; already expired when this run had a reading of its own and lost it, or when the
      // deadline cannot be persisted. Either way the episode exists, so the halt that follows holds until the owner acts.
      const open = this.openGasGrace(bot, now, { monoMs: bot.startedMonoMs, wallMs: bot.startedMs, expired: bot.gasReadSinceStart });
      if (!open) bot.gasGrace = { anchorMonoMs: bot.startedMonoMs, anchorWallMs: bot.startedMs, wallSeenMs: now, wallForwardMs: 0, expired: true, haltSeen: false, noted: false, resumed: false };
    }
    const g = bot.gasGrace;
    if (!g.expired && this.gasGraceElapsedMs(g, now) >= graceMs) {
      g.expired = true;
      this.persistGasGrace(bot);
      this.emit("GAS_TELEMETRY_GRACE_EXPIRED", { bot: bot.spec.id, status: result.status, grace_ms: graceMs });
    }
    if (!g.expired && bot.alive()) this.noteGasGrace(bot, now);
    return !g.expired;
  }

  /** Once per episode (and once more by a supervisor that resumed it), only with the child running: an armed bot has no gas reading. */
  noteGasGrace(bot, now) {
    const g = bot.gasGrace;
    if (g.noted) return;
    g.noted = true;
    this.emit("GAS_TELEMETRY_GRACE", {
      bot: bot.spec.id,
      status: bot.gasWatchdog.status,
      grace_ms: this.t.gasTelemetryGraceMs,
      remaining_ms: Math.max(0, this.t.gasTelemetryGraceMs - this.gasGraceElapsedMs(g, now)),
      start_no: bot.totalStarts,
      ...(g.resumed ? { resumed: true } : {}),
    });
  }

  gasGraceElapsedMs(g, now) {
    if (now > g.wallSeenMs) g.wallForwardMs += now - g.wallSeenMs;
    g.wallSeenMs = now;
    return Math.max(this.monoClock() - g.anchorMonoMs, g.wallForwardMs);
  }

  gasGraceFile(bot) {
    return path.join(this.paths.gasGraceDir, bot.spec.id);
  }

  /** Write the episode to disk (the anchor on both clocks, the boot id, expired, HALT seen). False: it is not on disk. */
  persistGasGrace(bot) {
    const g = bot.gasGrace;
    const body = { schema: GAS_GRACE_SCHEMA, bot: bot.spec.id, boot_id: bootId(), mono_ms: g.anchorMonoMs, wall_ms: g.anchorWallMs, expired: g.expired, halted: g.haltSeen };
    try {
      atomicWriteFileSync(this.gasGraceFile(bot), `${JSON.stringify(body)}\n`);
      return true;
    } catch (e) {
      this.emit("GAS_GRACE_WRITE_FAILED", { bot: bot.spec.id, error: scrubSecrets((e && e.code) || "EIO") });
      return false;
    }
  }

  /** Open the episode, anchored at this start attempt or at the running child's start. False: the deadline could not be persisted, so there is no grace. */
  openGasGrace(bot, now, { monoMs = this.monoClock(), wallMs = now, expired = false } = {}) {
    bot.gasGrace = { anchorMonoMs: monoMs, anchorWallMs: wallMs, wallSeenMs: now, wallForwardMs: Math.max(0, now - wallMs), expired, haltSeen: false, noted: false, resumed: false };
    if (this.persistGasGrace(bot)) return true;
    bot.gasGrace = null;
    return false;
  }

  /** A supervisor restart continues the episode on disk. Anything that cannot be continued (other boot, bad file) is expired. */
  restoreGasGrace(bot, now) {
    let rec = null;
    try {
      rec = JSON.parse(fs.readFileSync(this.gasGraceFile(bot), "utf8"));
    } catch (e) {
      if (e && e.code === "ENOENT") return;
    }
    const halted = Boolean(rec) && rec.halted === true;
    if (halted && !this.safeProbe(bot.spec.haltFile).present) {
      this.resetGasGrace(bot, "HALT_CLEARED", true); // the owner deleted the HALT this episode sat on while the supervisor was down
      return;
    }
    const mono = this.monoClock();
    const sound = Boolean(rec) && typeof rec === "object" && rec.schema === GAS_GRACE_SCHEMA && rec.expired === false
      && Number.isFinite(rec.mono_ms) && Number.isSafeInteger(rec.wall_ms) && sameBootId(rec.boot_id, bootId()) && mono >= rec.mono_ms;
    // not sound: elapsed is infinite, so the first check says GAS_TELEMETRY_GRACE_EXPIRED and halts
    bot.gasGrace = sound
      ? { anchorMonoMs: rec.mono_ms, anchorWallMs: rec.wall_ms, wallSeenMs: now, wallForwardMs: Math.max(0, now - rec.wall_ms), expired: false, haltSeen: halted, noted: false, resumed: true }
      : { anchorMonoMs: mono, anchorWallMs: now, wallSeenMs: now, wallForwardMs: Infinity, expired: false, haltSeen: halted, noted: false, resumed: true };
  }

  /** The episode is over (a valid reading, or the owner's action): forget it and its file. */
  clearGasGrace(bot) {
    bot.gasGrace = null;
    try {
      fs.rmSync(this.gasGraceFile(bot), { force: true });
      bot.gasGraceStale = false;
    } catch {
      bot.gasGraceStale = true; // retried on the next valid reading; left behind it would read as an old, expired episode
    }
  }

  resetGasGrace(bot, reason, onDisk = false) {
    if (!bot.gasGrace && !bot.gasGraceStale && !onDisk) return;
    this.clearGasGrace(bot);
    this.emit("GAS_TELEMETRY_GRACE_RESET", { bot: bot.spec.id, reason });
  }

  /** The owner's restart of a halted bot: its HALT was seen in place and is deleted again. The episode starts afresh. */
  watchGasGraceHalt(bot) {
    const g = bot.gasGrace;
    const halt = this.safeProbe(bot.spec.haltFile);
    if (halt.present) {
      if (!halt.error && !g.haltSeen) {
        g.haltSeen = true;
        this.persistGasGrace(bot);
      }
    } else if (g.haltSeen) {
      this.resetGasGrace(bot, "HALT_CLEARED");
    }
  }

  /** Evaluate native gas floor for one bot; emit alerts and fail closed on real breach when armed or halt-on-breach is enabled. */
  checkGasFloor(bot, now) {
    if (bot.spec.readOnlySidecar === true) return true; // a read-only sidecar holds no wallet: no gas floor to keep
    const prevBreached = bot.gasWatchdog?.breached === true;
    const telemetry = this.readGasTelemetry(bot);
    // `now` was sampled when this tick began; a reading the bot stamped after that and wrote before the read just above is not
    // "from the future" (that judged a healthy armed bot INVALID_TELEMETRY and halted it): judge its stamp by a clock read after it.
    const result = evaluateGasFloor(bot.spec, telemetry, {
      liveArmed: bot.liveEffective === "1",
      floors: this.gasFloors,
      now: Math.max(now, this.clock()),
      graceActive: this.t.gasTelemetryGraceMs > 0,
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
    if (!nowBreached && (bot.gasGrace || bot.gasGraceStale)) this.clearGasGrace(bot); // a valid reading ends the episode
    if (result.status === "OK" && this.t.gasTelemetryGraceMs > 0 && bot.alive() && Number(gasObservedStamp(telemetry)) >= bot.startedMs) bot.gasReadSinceStart = true;
    const shouldHalt = nowBreached && (this.gasFloorHaltOnBreach || bot.liveEffective === "1");
    if (shouldHalt && this.gasGraceCovers(bot, result, now)) return true;
    if (shouldHalt) {
      this.haltForGasFloor(bot, now, result);
      return false;
    }
    return true;
  }

  haltForGasFloor(bot, now, result) {
    const drainable = this.shouldDrainOnHalt(bot);
    if (drainable && !this.safeProbe(bot.spec.entriesOffFile).present) {
      this.writeBotEntriesOff(bot, now, `GAS_FLOOR_BREACHED:${result.asset}:${result.status}`, GAS_FLOOR_ENTRIES_OFF_MARKER);
    }
    if (!this.safeProbe(bot.spec.haltFile).present) {
      this.writeBotHalt(bot, now, `GAS_FLOOR_BREACHED:${result.asset}:${result.status}`, GAS_FLOOR_HALT_MARKER);
    }
    if (bot.alive()) {
      if (drainable) this.beginOrContinueDrain(bot, "GAS_FLOOR_BREACHED", now);
      else this.requestStop(bot, "GAS_FLOOR_BREACHED", now);
    } else if (["PENDING", "BACKOFF", "REFUSED_SIGNER_COLLISION"].includes(bot.state)) {
      bot.state = "BOT_HALTED";
    }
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
      case "IDLE_DISARMED": {
        // idle is not exempt from a stop: the bot's own HALT (the owner, Telegram /halt) shows as BOT_HALTED until it is deleted
        const halt = this.mode === "run" ? this.safeProbe(bot.spec.haltFile) : { present: false, error: null };
        if (halt.present) {
          bot.state = "BOT_HALTED";
          this.emit("BOT_HALT_PRESENT", { bot: bot.spec.id, error: halt.error });
        }
        return;
      }
      case "GLOBAL_HALTED":
        bot.state = "PENDING";
        bot.nextStartMs = now;
        return;
      case "QUARANTINED":
        this.checkRelease(bot, now);
        return;
      case "BOT_HALTED":
        if (bot.gasGrace && this.mode === "run") this.watchGasGraceHalt(bot);
        if (bot.gasWatchdog?.breached && !this.checkGasFloor(bot, now)) {
          this.maybeReduceOnlyRestart(bot, now, "GAS_FLOOR");
          return;
        }
        if (this.mode === "run" && this.safeProbe(bot.spec.haltFile).present) {
          this.maybeReduceOnlyRestart(bot, now, "HALT");
          return;
        }
        if (this.mode === "run" && !this.safeProbe(bot.spec.haltFile).present && !this.checkImmediateKill(bot).present) {
          // W69 round 4: a deleted (or never written) HALT never clears a hard kill; only its HARD_KILL file does
          if (this.hardKillHold(bot)) return;
          this.releaseBotGasFloorEntriesOff(bot);
          bot.state = "PENDING";
          bot.consecutiveFailures = 0;
          bot.crashTimes = [];
          bot.deadmanStopTimes = [];
          bot.lastDeadmanStopMs = null;
          bot.quarantineReason = null;
          bot.backoffMs = 0;
          bot.nextStartMs = now;
          this.emit("BOT_HALT_CLEARED", { bot: bot.spec.id });
        }
        return;
      case "DRAINING":
        this.monitorDrain(bot, now);
        return;
      case "STOPPING":
        return;
      case "RUNNING":
        this.watchRunning(bot, now);
        return;
      case "PENDING":
      case "BACKOFF":
      case "REFUSED_SIGNER_COLLISION":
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
    bot.quarantineReason = null;
    bot.consecutiveFailures = 0;
    bot.crashTimes = [];
    bot.deadmanStopTimes = [];
    bot.lastDeadmanStopMs = null;
    bot.backoffMs = 0;
    bot.nextStartMs = now;
    this.emit("QUARANTINE_RELEASED", { bot: bot.spec.id });
    this.resetGasGrace(bot, "QUARANTINE_RELEASED");
  }

  watchRunning(bot, now) {
    if (this.mode === "once") {
      if (now - bot.startedMs > this.t.onceTimeoutMs) {
        this.emit("ONCE_TIMEOUT", { bot: bot.spec.id, timeout_ms: this.t.onceTimeoutMs });
        this.requestStop(bot, "ONCE_TIMEOUT", now);
      }
      return;
    }
    const kill = this.checkImmediateKill(bot);
    if (kill.present) {
      this.emit("BOT_HARD_KILL", { bot: bot.spec.id, pid: bot.pid, reason: kill.reason, error: kill.error });
      this.requestStop(bot, "FLATTEN_HARD_KILL", now);
      return;
    }
    if (!this.checkGasFloor(bot, now)) return;
    if (!bot.spec.statusPath) return;
    const interval = Math.max(this.t.tickMs, Math.min(5_000, Math.floor(bot.spec.heartbeatStaleMs / 4)));
    if (now - bot.startedMs < this.t.heartbeatGraceMs || now - bot.lastHbCheckMs < interval) return;
    bot.lastHbCheckMs = now;
    const toleranceMs = heartbeatFutureToleranceMs(bot.spec.heartbeatStaleMs, this.t.tickMs);
    const hb = readHeartbeat(bot.spec.statusPath, now, { futureToleranceMs: toleranceMs });
    bot.heartbeat = hb;
    if (hb.ok && hb.clock_skew_warning) {
      // FLEET-6: small NTP skew (<= futureToleranceMs) logs/surfaces a warning without triggering a deadman crash
      bot.clockSkewMs = hb.skew_ms ?? 0;
      if (!bot.clockSkewWarned || now - bot.lastClockSkewWarnMs >= CLOCK_SKEW_WARN_REPEAT_MS) {
        bot.clockSkewWarned = true;
        bot.lastClockSkewWarnMs = now;
        this.emit("HEARTBEAT_CLOCK_SKEW_WARNING", {
          bot: bot.spec.id,
          skew_ms: bot.clockSkewMs,
          tolerance_ms: toleranceMs,
          source: hb.source,
          ts_ms: hb.ts_ms,
        });
      }
    } else if (hb.ok && bot.clockSkewWarned) {
      bot.clockSkewWarned = false;
      bot.clockSkewMs = 0;
      this.emit("HEARTBEAT_CLOCK_SKEW_CLEARED", { bot: bot.spec.id });
    }
    if (!hb.ok || hb.age_ms > bot.spec.heartbeatStaleMs) {
      this.emit("DEADMAN_STALE", {
        bot: bot.spec.id,
        reason: hb.reason ?? "STALE",
        age_ms: hb.age_ms,
        ...(hb.reason === "FUTURE_DATED" ? { skew_ms: hb.skew_ms } : {}),
        limit_ms: bot.spec.heartbeatStaleMs,
      });
      const wasStopping = bot.state === "STOPPING";
      if (this.requestStop(bot, "DEADMAN_STALE", now) && !wasStopping) {
        bot.deadmanStopsTotal++;
        bot.lastDeadmanStopMs = now;
        bot.deadmanStopTimes.push(now);
        bot.deadmanStopTimes = bot.deadmanStopTimes.filter((ts) => now - ts <= this.t.deadmanWindowMs);
      }
    }
  }

  trySpawn(bot, now) {
    const halt = this.checkGlobalHalt(); // re-checked immediately before every spawn
    if (halt.present) {
      this.enterGlobalHalt(now, halt);
      return;
    }
    const hold = this.hardKillHold(bot);
    if (hold) {
      bot.state = "BOT_HALTED";
      this.emitHardKillRefusal(bot, "BOT_START_REFUSED", hold);
      return;
    }
    const env = buildChildEnv(this.env, bot.spec, { fleetLiveArmed: this.fleetLiveArmed });
    bot.liveEffective = env[bot.spec.liveArmedKey] ?? "0";
    if (this.mode !== "once") {
      const kill = this.checkImmediateKill(bot);
      if (kill.present) {
        if (bot.state !== "BOT_HALTED") {
          bot.state = "BOT_HALTED";
          this.emit("BOT_HARD_KILL_PRESENT", { bot: bot.spec.id, reason: kill.reason, error: kill.error });
        }
        return;
      }
      if (!this.checkGasFloor(bot, now)) return;
    }
    const ownHalt = this.safeProbe(bot.spec.haltFile);
    if (ownHalt.present) {
      if (bot.state !== "BOT_HALTED") {
        bot.state = "BOT_HALTED";
        this.emit("BOT_HALT_PRESENT", { bot: bot.spec.id, error: ownHalt.error });
      }
      return;
    }
    // #648 review P2-2: an armed bot re-reads its own .env on every start, so the collision check runs again here, last
    if (this.mode === "run" && childEnvArmed(bot.spec, env)) {
      const refusal = armedSignerRefusal(this.cfg, this.env, bot.spec.id, { fleetLiveArmed: this.fleetLiveArmed });
      if (refusal) {
        const changed = bot.state !== "REFUSED_SIGNER_COLLISION" || bot.signerRefusal !== refusal;
        bot.state = "REFUSED_SIGNER_COLLISION";
        bot.signerRefusal = refusal;
        bot.nextStartMs = now + Math.max(this.t.tickMs, this.t.backoffBaseMs);
        if (changed) this.emit("BOT_REFUSED_SIGNER_COLLISION", { bot: bot.spec.id, reason: scrubSecrets(refusal) });
        return;
      }
    }
    if (bot.signerRefusal !== null) {
      bot.signerRefusal = null;
      this.emit("SIGNER_COLLISION_CLEARED", { bot: bot.spec.id });
    }
    // Armed and still without a valid gas reading here means the opt-in grace let this start through (checkGasFloor above):
    // the episode's one deadline is anchored, on disk, at its first start attempt. Every later start runs against the same one.
    const onGasGrace = this.mode !== "once" && bot.liveEffective === "1" && bot.gasWatchdog?.breached === true;
    if (onGasGrace && !bot.gasGrace && !this.openGasGrace(bot, now)) {
      this.haltForGasFloor(bot, now, bot.gasWatchdog);
      return;
    }
    this.launchChild(bot, now, env, { onGasGrace });
  }

  /**
   * Reduce-only restart (risk reductions are never blocked). `bot` is held unspawned by `reason` (HALT, GLOBAL_HALT or
   * GAS_FLOOR). Spawns it ONLY when every one holds: run mode; the spec opts in (`reduceOnlyRestart`); the child env is
   * armed; no FLATTEN / HARD_KILL; no signer collision; its HALT file is present (so the bot's own reduce-only start latch
   * applies); its durable ledger records an open position; its ENTRIES_OFF is on disk; and the reduce-only backoff has
   * passed. The child gets APEX_FLEET_REDUCE_ONLY=1 and the bot's own entries-off env, and is supervised as a drain.
   * Returns true when a child was spawned. Never throws past a refusal event.
   */
  maybeReduceOnlyRestart(bot, now, reason) {
    if (this.mode !== "run" || !bot.spec.reduceOnlyRestart || bot.alive()) return false;
    const hold = this.hardKillHold(bot);
    if (hold) {
      // a hard kill means no process with the key runs, reduce-only or not
      this.emitHardKillRefusal(bot, "BOT_REDUCE_ONLY_REFUSED", hold);
      return false;
    }
    if (!bot.spec.enabled || !bot.spec.deployed || now < bot.reduceOnlyNextMs) return false;
    const env = buildChildEnv(this.env, bot.spec, { fleetLiveArmed: this.fleetLiveArmed });
    if (env[bot.spec.liveArmedKey] !== "1") return false;
    if (this.checkImmediateKill(bot).present) return false;
    if (!this.safeProbe(bot.spec.haltFile).present) return false;
    const inv = readBotInventoryStatus(bot.spec);
    if (!(inv.known && !inv.flat && inv.source === "live_positions.json" && inv.open_positions > 0)) return false;
    const refusal = armedSignerRefusal(this.cfg, this.env, bot.spec.id, { fleetLiveArmed: this.fleetLiveArmed });
    if (refusal) return false;
    const entriesOff = this.safeProbe(bot.spec.entriesOffFile).present ||
      this.writeBotEntriesOff(bot, now, `${REDUCE_ONLY_DRAIN_REASON}:${reason}`, REDUCE_ONLY_ENTRIES_OFF_MARKER);
    if (!entriesOff || !this.safeProbe(bot.spec.entriesOffFile).present) {
      bot.reduceOnlyNextMs = now + Math.max(this.t.tickMs, this.t.backoffBaseMs);
      this.emit("BOT_REDUCE_ONLY_REFUSED", { bot: bot.spec.id, reason: "ENTRIES_OFF_UNWRITABLE", held_by: reason });
      return false;
    }
    const childEnv = { ...env, ...bot.spec.reduceOnlyEnv, [REDUCE_ONLY_ENV]: "1" };
    bot.liveEffective = "1";
    const heldState = bot.state;
    if (!this.launchChild(bot, now, childEnv, { reduceOnly: { reason, sinceMs: now } })) {
      if (bot.state !== "QUARANTINED") bot.state = heldState;
      return false;
    }
    this.emit("BOT_REDUCE_ONLY_RESTART", {
      bot: bot.spec.id,
      pid: bot.pid,
      held_by: reason,
      open_positions: inv.open_positions,
      entries_off_file: this.rel(bot.spec.entriesOffFile),
      deadline_ms: bot.spec.drainDeadlineMs,
      reduce_only_start_no: bot.reduceOnlyStarts,
    });
    return true;
  }

  /** Spawns the child with `env`. A reduce-only launch enters DRAINING (REDUCE_ONLY_RESTART), else RUNNING. */
  launchChild(bot, now, env, { onGasGrace = false, reduceOnly = null } = {}) {
    const argv = this.mode === "once" ? bot.spec.onceArgv : bot.spec.runArgv;
    const gen = ++bot.gen;
    let child;
    try {
      child = spawn(bot.spec.command, argv, { cwd: bot.spec.cwd, env, stdio: ["ignore", "pipe", "pipe"], windowsHide: true, shell: false });
    } catch (e) {
      bot.startedMs = now;
      bot.reduceOnlyRun = reduceOnly;
      this.onBotExit(bot, gen, { code: null, signal: null, error: e });
      return false;
    }
    bot.child = child;
    bot.pid = child.pid ?? null;
    bot.startedMs = now;
    bot.startedMonoMs = this.monoClock();
    bot.gasReadSinceStart = false;
    bot.stopReason = null;
    bot.stopRequestedMs = null;
    bot.forceKilled = false;
    bot.lastHbCheckMs = now;
    bot.heartbeat = null;
    bot.clockSkewWarned = false;
    bot.clockSkewMs = 0;
    bot.lastClockSkewWarnMs = -Infinity;
    bot.drainReason = reduceOnly ? REDUCE_ONLY_DRAIN_REASON : null;
    bot.drainStartedMs = reduceOnly ? now : null;
    bot.drainDeadlineMs = reduceOnly ? now + bot.spec.drainDeadlineMs : null;
    bot.drainInventory = null;
    bot.reduceOnlyRun = reduceOnly;
    if (reduceOnly) bot.reduceOnlyStarts++;
    bot.tail = [];
    bot.state = reduceOnly ? "DRAINING" : "RUNNING";
    bot.totalStarts++;
    if (bot.firstStartedMs === null) bot.firstStartedMs = now;
    child.once("error", (err) => {
      if (child.pid === undefined) this.onBotExit(bot, gen, { code: null, signal: null, error: err });
      else this.emit("BOT_CHILD_ERROR", { bot: bot.spec.id, error: scrubSecrets(err && err.message) });
    });
    child.once("exit", (code, signal) => this.onBotExit(bot, gen, { code, signal }));
    child.once("close", () => {
      // stdio fully drained: the scrubbed last lines of a failed run go to the event log
      if (bot.gen === gen && bot.tail.length > 0 && bot.lastExit && (bot.lastExit.code !== 0 || bot.lastExit.signal)) {
        // every kept line: the last three of a Node crash are "url: ...", "}" and the version banner, never the cause
        this.emit("BOT_OUTPUT_TAIL", { bot: bot.spec.id, lines: bot.tail.slice() });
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
    this.emit("BOT_STARTED", { bot: bot.spec.id, pid: bot.pid, mode: this.mode, live_armed_effective: bot.liveEffective, start_no: bot.totalStarts, ...(reduceOnly ? { reduce_only: true } : {}) });
    if (onGasGrace && bot.pid !== null) this.noteGasGrace(bot, now); // at a real spawn only
    return true;
  }

  pushTail(bot, line) {
    bot.tail.push(scrubSecrets(line).slice(0, 200));
    if (bot.tail.length > 24) bot.tail.shift(); // an uncaught Node error prints its cause about 14 lines before the end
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
    bot.completedUptimeMs += Math.max(0, runtimeMs);
    const stopReason = bot.stopReason;
    const drainReason = bot.drainReason;
    const wasDraining = bot.state === "DRAINING";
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
    bot.drainReason = null;
    bot.drainStartedMs = null;
    bot.drainDeadlineMs = null;
    bot.drainInventory = null;
    bot.clockSkewWarned = false;
    bot.clockSkewMs = 0;
    bot.lastExit = {
      code: code ?? null,
      signal: signal ?? null,
      ts_ms: now,
      runtime_ms: runtimeMs,
      reason: stopReason ?? (wasDraining ? `DRAIN_${drainReason ?? "EXIT"}` : error ? "SPAWN_ERROR" : "EXITED"),
      force_killed: forced,
      error: error ? scrubSecrets(error.code || error.message) : null,
    };
    this.emit("BOT_EXITED", { bot: bot.spec.id, ...bot.lastExit });
    const waiters = bot.exitWaiters.splice(0);
    for (const w of waiters) w();

    if (bot.reduceOnlyRun) {
      // A reduce-only child never becomes a normal one: any exit returns the bot to its held state. A run that left the
      // ledger flat resets the backoff; any other end (crash, deadline, refusal) waits min(max, base * 2^n) before the next
      // reduce-only start, so a bot that cannot reduce never spins. A crash counts toward quarantine under every hold,
      // GLOBAL_HALT included (W69 round 3): the same crash loop quarantines whatever holds the bot, and QUARANTINED is
      // then kept through the GLOBAL_HALT.
      const run = bot.reduceOnlyRun;
      bot.reduceOnlyRun = null;
      const inv = readBotInventoryStatus(bot.spec);
      const flat = inv.known && inv.flat;
      bot.reduceOnlyFailures = flat ? 0 : bot.reduceOnlyFailures + 1;
      const wait = flat ? 0 : Math.min(this.t.backoffMaxMs, this.t.backoffBaseMs * 2 ** Math.min(30, bot.reduceOnlyFailures - 1));
      bot.reduceOnlyNextMs = now + wait;
      bot.lastReduceOnly = { held_by: run.reason, since_ms: run.sinceMs, ended_ms: now, code: code ?? null, signal: signal ?? null, flat, next_ms: bot.reduceOnlyNextMs };
      this.emit("BOT_REDUCE_ONLY_EXITED", { bot: bot.spec.id, held_by: run.reason, code: code ?? null, signal: signal ?? null, flat, open_positions: inv.open_positions, next_reduce_only_ms: bot.reduceOnlyNextMs });
      if (this.state === "STOPPING" || this.state === "STOPPED" || stopReason === "SHUTDOWN") {
        bot.state = "STOPPED";
        return;
      }
      const clean = !error && (code === 3 || stopReason === REDUCE_ONLY_DRAIN_REASON || flat);
      if (!clean) {
        this.recordFailure(bot, now, runtimeMs);
        if (bot.state === "QUARANTINED") return;
      }
      if (this.state === "GLOBAL_HALTED") {
        bot.state = "GLOBAL_HALTED"; // recordFailure's BACKOFF is overridden; the reduce-only backoff above still applies
        return;
      }
      bot.state = "BOT_HALTED"; // held again; BOT_HALTED releases it to a normal start once nothing holds it any more
      return;
    }

    if (this.state === "GLOBAL_HALTED") {
      bot.state = "GLOBAL_HALTED";
      return;
    }
    if (this.state === "STOPPING" || this.state === "STOPPED" || stopReason === "SHUTDOWN") {
      bot.state = "STOPPED";
      return;
    }
    if (stopReason === "GAS_FLOOR_BREACHED" || stopReason === "GAS_FLOOR_HARD_KILL" || drainReason === "GAS_FLOOR_BREACHED") {
      bot.state = "BOT_HALTED";
      return;
    }
    if (stopReason === "FLATTEN_HARD_KILL" || stopReason === "HARD_KILL") {
      bot.state = "BOT_HALTED";
      return;
    }
    if (stopReason === "GLOBAL_HALT" || stopReason === "GLOBAL_HALT_HARD_KILL" || drainReason === "GLOBAL_HALT") {
      bot.state = "PENDING"; // the halt was lifted while this child was dying: restart it fresh
      bot.nextStartMs = now;
      return;
    }
    if (this.mode === "once") {
      bot.state = code === 0 && !stopReason && !error ? "COMPLETED" : code === 3 && this.safeProbe(bot.spec.haltFile).present ? "BOT_HALTED" : "FAILED";
      return;
    }
    if (code === 0 && !stopReason && !error && bot.spec.idleExitWhenDisarmed === true && bot.liveEffective !== "1") {
      bot.state = "IDLE_DISARMED"; // a disarmed one-shot (the Atom solver writes its status and exits 0): idle, not a crash
      this.emit("BOT_IDLE_DISARMED", { bot: bot.spec.id, runtime_ms: runtimeMs });
      return;
    }
    if (code === 3 && !stopReason && !error && this.safeProbe(bot.spec.haltFile).present) {
      bot.state = "BOT_HALTED"; // the bot's own HALT / breaker stop: not a crash, resumes when the owner deletes HALT
      this.emit("BOT_SELF_HALTED", { bot: bot.spec.id });
      return;
    }
    this.recordFailure(bot, now, runtimeMs, { deadman: stopReason === "DEADMAN_STALE" });
  }

  recordFailure(bot, now, runtimeMs, { deadman = false } = {}) {
    if (runtimeMs >= this.t.stableRunMs) bot.consecutiveFailures = 0;
    bot.consecutiveFailures++;
    bot.totalFailures++;
    bot.crashTimes.push(now);
    bot.crashTimes = bot.crashTimes.filter((ts) => now - ts <= this.t.crashWindowMs);
    bot.deadmanStopTimes = bot.deadmanStopTimes.filter((ts) => now - ts <= this.t.deadmanWindowMs);
    const crashQuarantine = bot.crashTimes.length >= this.t.maxCrashesInWindow;
    const deadmanQuarantine = bot.deadmanStopTimes.length >= this.t.maxDeadmanStopsInWindow;
    if (crashQuarantine || deadmanQuarantine) {
      bot.state = "QUARANTINED";
      bot.quarantinedSinceMs = now;
      bot.quarantineReason = deadmanQuarantine && !crashQuarantine ? "DEADMAN_LOOP" : "CRASH_LOOP";
      this.persistQuarantine(bot);
      bot.nextStartMs = 0;
      this.emit("BOT_QUARANTINED", {
        bot: bot.spec.id,
        reason: bot.quarantineReason,
        crashes_in_window: bot.crashTimes.length,
        window_ms: this.t.crashWindowMs,
        deadman_stops_in_window: bot.deadmanStopTimes.length,
        deadman_window_ms: this.t.deadmanWindowMs,
        deadman_triggered: Boolean(deadman && deadmanQuarantine),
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
      deadman_stops_in_window: bot.deadmanStopTimes.length,
    });
  }
}

// ------------------------------------------------------------------------------------------------------------------
// Plan (--dry-run-plan): read-only, spawns nothing, writes nothing.
// ------------------------------------------------------------------------------------------------------------------
export function buildPlan(cfg, env = process.env) {
  const arm = effectiveFleetArm(cfg, env);
  // either GLOBAL_HALT (the state root's, or the checkout's real state/paper one under a relocated root) present or unreadable
  const ownHalt = probeFile(cfg.paths.globalHalt);
  const dfltHaltPath = cfg.paths.globalHaltDefault && !samePath(cfg.paths.globalHaltDefault, cfg.paths.globalHalt) ? cfg.paths.globalHaltDefault : null;
  const dfltHalt = dfltHaltPath ? probeFile(dfltHaltPath) : { present: false, error: null };
  const halt = ownHalt.present ? ownHalt : dfltHalt;
  const rel = (f) => {
    const r = path.relative(cfg.root, f);
    return (r.startsWith("..") || path.isAbsolute(r) ? f : r).split(path.sep).join("/");   // a state root outside the checkout: absolute
  };
  const stateRootDefault = path.relative(path.join(cfg.root, "state", "paper"), cfg.stateRoot) === "";
  const bots = cfg.bots.map((b) => {
    const parentEnv = b.enabled && b.deployed ? env : {};
    const childEnv = buildChildEnv(parentEnv, b, { fleetLiveArmed: arm.armed });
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
      plan: !b.enabled ? (b.reason === "STATE_NOT_RELOCATABLE" ? "DISABLED (STATE_NOT_RELOCATABLE)" : "DISABLED")
        : !b.deployed ? `NOT_DEPLOYED (${b.reason ?? "NO_RUNNER"})` : "SUPERVISE",
      entry: b.entry,
      run_command: display(b.runArgv),
      once_command: display(b.onceArgv),
      state_dir: rel(b.stateDir),
      state_relocatable: b.stateRelocatable !== false,
      halt_file: rel(b.haltFile),
      status_file: b.statusPath ? rel(b.statusPath) : null,
      deadman_stale_ms: b.statusPath ? b.heartbeatStaleMs : null,
      gas_status_file: b.gasStatusPath ? rel(b.gasStatusPath) : null,
      opt_in: b.optIn === true,
      live_armed_key: b.liveArmedKey,
      live_armed_keys_required: [...(b.requiredArmedKeys ?? [b.liveArmedKey])],
      allow_live: b.allowLive,
      live_armed_effective: b.liveArmedKey ? childEnv[b.liveArmedKey] ?? "0" : "0",
      armed_keys_forced_to_zero: armedKeys.filter((k) => childEnv[k] === "0"),
      env_isolation: childEnvIsolationReport(parentEnv, b),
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
    state_root: rel(cfg.stateRoot),
    state_root_default: stateRootDefault,
    // bots whose own code fixes their state under <root>/state/paper: under any other state root they are never spawned
    state_not_relocatable: bots.filter((b) => !b.state_relocatable).map((b) => b.id),
    global_halt: {
      path: rel(cfg.paths.globalHalt),
      present: halt.present,
      error: halt.error,
      default_path: dfltHaltPath ? rel(dfltHaltPath) : null,
      default_present: dfltHalt.present,
    },
    paths: { status: rel(cfg.paths.status), events: rel(cfg.paths.events), release_dir: rel(cfg.paths.releaseDir), lock: rel(cfg.paths.lock), owner_lease: cfg.paths.ownerLease ? rel(cfg.paths.ownerLease) : null },
    tunables: cfg.tunables,
    summary: {
      bots: bots.length,
      supervised: bots.filter((b) => b.plan === "SUPERVISE").length,
      not_deployed: bots.filter((b) => b.plan.startsWith("NOT_DEPLOYED")).length,
      disabled: bots.filter((b) => b.plan.startsWith("DISABLED")).length,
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

  const diskFree = typeof snap.diskFreeBytes === "number" && Number.isFinite(snap.diskFreeBytes)
    ? snap.diskFreeBytes
    : typeof snap.disk?.diskFreeBytes === "number" && Number.isFinite(snap.disk.diskFreeBytes)
      ? snap.disk.diskFreeBytes
      : -1;
  const diskLow = snap.diskLow === true || snap.disk?.diskLow === true;
  const clockAlarm = snap.clock_health?.drift_alarm === true;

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
    "# HELP apex_fleet_disk_free_bytes Free bytes available on the supervisor state root (-1 when unavailable).",
    "# TYPE apex_fleet_disk_free_bytes gauge",
    `apex_fleet_disk_free_bytes ${diskFree}`,
    "# HELP apex_fleet_disk_low 1 when free disk space on the state root is below the configured threshold.",
    "# TYPE apex_fleet_disk_low gauge",
    `apex_fleet_disk_low ${diskLow ? 1 : 0}`,
    "# HELP apex_fleet_clock_drift_alarm 1 when clock_drift.json reports a clock alarm.",
    "# TYPE apex_fleet_clock_drift_alarm gauge",
    `apex_fleet_clock_drift_alarm ${clockAlarm ? 1 : 0}`,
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
  lines.push("# HELP apex_fleet_bot_deadman_stops_total Cumulative deadman watchdog stops for each bot.");
  lines.push("# TYPE apex_fleet_bot_deadman_stops_total counter");
  lines.push("# HELP apex_fleet_bot_deadman_recovery 1 when the bot is recovering from a recent deadman stop.");
  lines.push("# TYPE apex_fleet_bot_deadman_recovery gauge");
  lines.push("# HELP apex_fleet_bot_draining 1 when the bot is draining open inventory under ENTRIES_OFF.");
  lines.push("# TYPE apex_fleet_bot_draining gauge");
  lines.push("# HELP apex_fleet_bot_clock_skew_warning 1 when the bot heartbeat is slightly future-dated (clock skew warning).");
  lines.push("# TYPE apex_fleet_bot_clock_skew_warning gauge");
  lines.push("# HELP apex_fleet_bot_quarantined 1 when the bot is quarantined by the crash-loop or deadman breaker.");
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
    lines.push(`apex_fleet_bot_deadman_stops_total{${labels}} ${promNum(b.deadman_stops_total)}`);
    lines.push(`apex_fleet_bot_deadman_recovery{${labels}} ${b.deadman_recovery === true ? 1 : 0}`);
    lines.push(`apex_fleet_bot_draining{${labels}} ${b.state === "DRAINING" || b.draining === true ? 1 : 0}`);
    lines.push(`apex_fleet_bot_clock_skew_warning{${labels}} ${b.clock_skew_warning === true ? 1 : 0}`);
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
  const running = promNum(summary.RUNNING);
  const botHalted = promNum(summary.BOT_HALTED);

  const quarantinedBots = [];
  const drainingBots = [];
  const deadmanRecoveryBots = [];
  const clockSkewBots = [];
  const hardKilledBots = [];
  const hardKillFiles = [];
  const botSummary = {};
  for (const id of Object.keys(bots).sort()) {
    const b = bots[id] ?? {};
    const isEnabled = b.enabled !== false && b.state !== "DISABLED" && b.state !== "NOT_DEPLOYED";
    const isDraining = b.state === "DRAINING" || b.draining === true;
    const isDeadmanRecovery = b.deadman_recovery === true || (b.state === "BACKOFF" && b.last_exit?.reason === "DEADMAN_STALE");
    const hasClockSkew = b.clock_skew_warning === true || b.heartbeat?.clock_skew_warning === true;
    // W69 round 5: a bot latched by (or holding) a HARD_KILL file is never "healthy", enabled or not
    const isHardKilled = Boolean(b.hard_kill_latch) || b.hard_kill_file?.present === true;
    if (isHardKilled) {
      hardKilledBots.push(id);
      const file = b.hard_kill_latch?.file ?? b.hard_kill_file?.path;
      if (typeof file === "string") hardKillFiles.push(file);
    }
    if (isEnabled) {
      if (b.state === "QUARANTINED") quarantinedBots.push(id);
      if (isDraining) drainingBots.push(id);
      if (isDeadmanRecovery) deadmanRecoveryBots.push(id);
      if (hasClockSkew) clockSkewBots.push(id);
    }
    botSummary[id] = {
      state: b.state ?? "UNKNOWN",
      host_profile: b.host_profile ?? "tokyo",
      gas_asset: b.gas_asset ?? "ETH",
      gas_status: b.gas_watchdog ? b.gas_watchdog.status : "UNREPORTED_PAPER",
      gas_ok: b.gas_watchdog ? Boolean(b.gas_watchdog.ok) : true,
      live_armed_effective: b.live_armed_effective ?? "0",
      total_starts: promNum(b.total_starts),
      total_failures: promNum(b.total_failures),
      deadman_stops_total: promNum(b.deadman_stops_total),
      deadman_recovery: Boolean(isDeadmanRecovery),
      draining: Boolean(isDraining),
      clock_skew_warning: Boolean(hasClockSkew),
      hard_killed: isHardKilled,
    };
  }
  const globalHardKilled = Boolean(gh.hard_kill_latch) || gh.hard_kill_file?.present === true || gh.default_hard_kill_file?.present === true;
  if (globalHardKilled) {
    for (const f of [gh.hard_kill_latch?.file, gh.hard_kill_file?.present ? gh.hard_kill_file.path : null, gh.default_hard_kill_file?.present ? gh.default_hard_kill_file.path : null]) {
      if (typeof f === "string") hardKillFiles.push(f);
    }
  }
  const hardKilled = globalHardKilled || hardKilledBots.length > 0;
  const quarantined = Math.max(promNum(summary.QUARANTINED), quarantinedBots.length);
  const draining = Math.max(promNum(summary.DRAINING), drainingBots.length);
  const diskLow = snap.diskLow === true || snap.disk?.diskLow === true;
  const diskFreeBytes = typeof snap.diskFreeBytes === "number" && Number.isFinite(snap.diskFreeBytes)
    ? snap.diskFreeBytes
    : typeof snap.disk?.diskFreeBytes === "number" && Number.isFinite(snap.disk.diskFreeBytes)
      ? snap.disk.diskFreeBytes
      : null;
  const clockAlarm = snap.clock_health?.drift_alarm === true;
  const clockDriftState = typeof snap.clock_health?.drift_state === "string" ? snap.clock_health.drift_state : "ABSENT";
  const skewBots = Array.isArray(snap.clock_health?.skew_warning_bots)
    ? [...new Set([...snap.clock_health.skew_warning_bots, ...clockSkewBots])].sort()
    : clockSkewBots;

  const degradedReasons = [];
  if (hardKilled) degradedReasons.push("HARD_KILLED");
  if (quarantined > 0) degradedReasons.push("QUARANTINED");
  if (draining > 0) degradedReasons.push("DRAINING");
  if (deadmanRecoveryBots.length > 0) degradedReasons.push("DEADMAN_RECOVERY");
  if (diskLow) degradedReasons.push("DISK_LOW");
  if (clockAlarm) degradedReasons.push("CLOCK_DRIFT_ALARM");

  const ok = sup.state === "RUNNING" && !gh.present && breached.length === 0 && degradedReasons.length === 0;
  const status = hardKilled
    ? "HARD_KILLED"
    : gh.present
      ? "GLOBAL_HALTED"
      : breached.length > 0
        ? "GAS_FLOOR_BREACHED"
        : degradedReasons.length > 0
          ? "DEGRADED"
          : sup.state !== "RUNNING"
            ? String(sup.state ?? "DEGRADED")
            : "HEALTHY";

  return scrubDeep({
    schema: "apex.fleet_supervisor.health.v1",
    version: SUPERVISOR_VERSION,
    ok,
    status,
    degraded_reasons: degradedReasons,
    supervisor_state: sup.state ?? "UNKNOWN",
    profile: sup.profile ?? null,
    heartbeat_ms: sup.heartbeat_ms ?? null,
    global_halt: Boolean(gh.present),
    hard_killed: hardKilled,
    global_hard_killed: globalHardKilled,
    hard_killed_bots: hardKilledBots,
    hard_kill_files: [...new Set(hardKillFiles)].sort(),
    fleet_live_armed: Boolean(sup.fleet_live_armed),
    bots_total: Object.keys(bots).length,
    running,
    quarantined,
    draining,
    draining_bots: drainingBots,
    deadman_recovery_bots: deadmanRecoveryBots,
    bot_halted: botHalted,
    diskFreeBytes,
    diskLow,
    disk: snap.disk ?? null,
    clock_drift_state: clockDriftState,
    clock_drift_alarm: clockAlarm,
    clock_skew_warning_bots: skewBots,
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
export const USAGE = `usage: node deploy/fleet_supervisor.mjs (--dry-run-plan | --once | --run) [--root DIR] [--state-root DIR] [--only id,id] [--profile NAME] [--config FILE] [--metrics-port PORT] [--metrics-file FILE] [--help]
  --dry-run-plan     print the supervision plan as JSON; spawns nothing, writes nothing
  --once             run every bot once in its own one-shot mode, write status, exit (1 if a bot failed, 3 if GLOBAL_HALT)
  --run              supervise until SIGINT / SIGTERM (stays up and refuses restarts while GLOBAL_HALT exists; SIGUSR2 engages GLOBAL_HALT)
  --root DIR         repository root (default: the parent of deploy/; state lives in DIR/state/paper)
  --state-root DIR   fleet state root (env APEX_FLEET_STATE_ROOT; relative to --root; default DIR/state/paper): lock, host lease,
                     status, events, GLOBAL_HALT and every bot's state folder live under it. Bots whose own code fixes their state
                     in state/paper (mev_bot, mev_bot_v3, mev_bot_felix_v3, mev_bot_atom) are never spawned under another root
                     (DISABLED (STATE_NOT_RELOCATABLE); --dry-run-plan lists them in state_not_relocatable). A relocated
                     root is for DISARMED soaks only: forced disarmed (STATE_ROOT_RELOCATED_DISARMED), --once / --run with
                     any arming value set refuses, the real state/paper/GLOBAL_HALT still halts it, and inside the
                     checkout's state/ it must sit under state/soak/ (judged on real paths)
  --only a,b         supervise only these bot ids (env APEX_FLEET_ONLY); naming mev_bot_v3, mev_bot_felix_v3 or mev_bot_atom opts into them
  --profile NAME     supervise a VPS profile preset: tokyo-mev, tokyo-sui, eu-solana-meme, tokyo, solana, all (the eleven), or the
                     opt-in tokyo-v3 (mev_bot swapped for the three v3 bots) / tokyo-atom (env APEX_FLEET_PROFILE)
  --config FILE      JSON with {"tunables": {...}, "bots": {"<id>": {"enabled", "allowLive", "runArgs", ...}}}
  --metrics-port P   optional loopback-only (127.0.0.1) Prometheus /metrics + JSON /health HTTP server port (env APEX_FLEET_METRICS_PORT)
  --metrics-file F   optional atomic Prometheus .prom snapshot path (env APEX_FLEET_METRICS_FILE)
Disarmed by default: every *_LIVE_ARMED is forced to "0" unless APEX_FLEET_LIVE_ARMED=1 AND the bot has allowLive: true
AND each of its arming keys is exactly 1. Each bot receives only its own secrets; Telegram variables reach no bot.
Emergency stop: create <state root>/GLOBAL_HALT (default state/paper/GLOBAL_HALT) or send SIGUSR2. On a full disk it lands empty.
Alerts (off unless set): APEX_FLEET_ALERT_URL ntfy topic URL [+ APEX_FLEET_NTFY_TOKEN, APEX_FLEET_ALERT_REPEAT_S, default 1800]
  pushes GLOBAL_HALT, QUARANTINED, HALTED, GAS_FLOOR, DEADMAN_STALE, failed HALT writes and clock_drift.json alarms
  (APEX_CLOCK_DRIFT_STATUS, default ${CLOCK_DRIFT_DEFAULT}) and repeats while open; APEX_FLEET_HEARTBEAT_URL is an outside
  dead-man pinged every APEX_FLEET_HEARTBEAT_EVERY_S (default 900). A ping means only "this supervisor is alive and holds
  its lock", NOT "the fleet is trading": it keeps pinging while GLOBAL_HALT is engaged. Neither is ever logged or passed to a bot.
  After a full-disk halt and a restart, empty per-bot HALT files left by the earlier process are not released when GLOBAL_HALT
  is lifted: delete <state root>/<bot>/HALT by hand once the bot is safe to resume.`;

class UsageError extends Error {
  constructor(message) {
    super(message);
    this.name = "UsageError";
  }
}

export function parseArgs(argv) {
  const out = { mode: null, root: null, stateRoot: null, only: null, profile: null, config: null, metricsPort: null, metricsFile: null, help: false };
  const modes = { "--dry-run-plan": "dry-run-plan", "--once": "once", "--run": "run" };
  const valueFlags = {
    "--root": "root",
    "--state-root": "stateRoot",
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
  const root = path.resolve(args.root ?? env.APEX_FLEET_ROOT ?? deps.root ?? DEFAULT_ROOT);
  const stateRootRaw = args.stateRoot ?? env.APEX_FLEET_STATE_ROOT;
  if (stateRootRaw !== undefined && stateRootRaw !== null && !String(stateRootRaw).trim()) {
    throw new ConfigError("--state-root / APEX_FLEET_STATE_ROOT must name a directory");
  }
  const envTunables = {};
  if (env.APEX_FLEET_DRAIN_DEADLINE_MS !== undefined && String(env.APEX_FLEET_DRAIN_DEADLINE_MS).trim() !== "") {
    const raw = String(env.APEX_FLEET_DRAIN_DEADLINE_MS).trim();
    envTunables.drainDeadlineMs = /^\d+$/.test(raw) ? Number(raw) : raw;
  }
  if (env.APEX_FLEET_DISK_MIN_FREE_BYTES !== undefined && String(env.APEX_FLEET_DISK_MIN_FREE_BYTES).trim() !== "") {
    const raw = String(env.APEX_FLEET_DISK_MIN_FREE_BYTES).trim();
    envTunables.diskMinFreeBytes = /^\d+$/.test(raw) ? Number(raw) : raw;
  }
  return resolveConfig({
    root,
    tunables: { ...envTunables, ...(file.tunables ?? {}), ...(deps.tunables ?? {}) },
    bots: file.bots,
    only,
    profile,
    fleet: deps.fleet,
    stateRoot: stateRootRaw ? path.resolve(root, String(stateRootRaw).trim()) : deps.stateRoot,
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
    // W62 review P1-2: a relocated state root is for soaks only. It is forced disarmed anyway; a spawning mode that was
    // handed any arming value refuses outright so nobody believes a relocated fleet is live.
    if (args.mode !== "dry-run-plan" && isStateRootRelocated(cfg)) {
      const keys = armingKeysSet(env);
      if (keys.length) throw new ConfigError(`a relocated --state-root is for DISARMED soaks only; refusing arming keys: ${scrubSecrets(keys.join(","))}`);
    }
    for (const bot of cfg.bots) {
      if (bot.enabled && bot.deployed) buildChildEnv(env, bot);
    }
    if (args.mode === "run") assertArmedSignersDistinct(cfg, env);
    if (args.mode !== "dry-run-plan") {
      const wiring = assertSolanaFeedWiring(cfg, env);
      // W69 r3: a key file the sidecar filter could not fingerprint is reported (names only), never fatal here
      if (wiring.hostKeys?.unreadable.length) stderr(`notice: sidecar key filter could not read ${wiring.hostKeys.unreadable.join(", ")} (not fingerprinted; the bots' own preflight checks their keys)\n`);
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
      // LOCK_LOST / FLEET_LEASE_LOST: the supervisor already stopped every child; finish with exit 2 (never restarted)
      const onFatal = (fatal) => {
        for (const [name, fn] of handlers) signals.off(name, fn);
        stderr(`refused: ${fatal.type}: another fleet supervisor took this state root; every bot was stopped\n`);
        Promise.resolve()
          .then(() => (metricsSrv ? metricsSrv.close() : null))
          .then(
            () => resolve(fatal.exitCode),
            () => resolve(fatal.exitCode),
          );
      };
      if (sup.fatalDone) sup.fatalDone.then(onFatal);
      else sup.onFatal = onFatal;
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
    // exit 2 (not restarted by systemd) only for a deliberate refusal; a lock I/O error or a recovery in progress is 1
    const refused = (e instanceof LockError && e.refused) || e instanceof ConfigError;
    stderr(`${refused ? "refused" : "fatal"}: ${scrubSecrets(e && e.message)}\n`);
    sup.killAllNow();
    return refused ? EXIT.USAGE : EXIT.FAILED;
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
