#!/usr/bin/env node
/**
 * APEX Wave 46-A — tomorrow go-live launch preflight for the 11-bot zero-collateral fleet (Pure Lane A, `deploy/`).
 *
 * Dependency-free Node 22 ESM. Read-only: it never signs, never sends, never spawns a bot, never writes a file and
 * never prints an environment value. It answers one question per VPS host: "is this checkout safe and complete enough
 * to start the disarmed fleet, and which owner inputs are still missing?"
 *
 * Usage (from the repository root):
 *   node deploy/tomorrow_golive_launch.mjs --dry-run-manifest [--json] [--host tokyo|eu-us|all] [--root DIR]
 *
 * Checks:
 *   1. mev_bot/launch_lock.json: schema, lockedFileCount == 18 == listed files, every sealed file's SHA-256 (CRLF
 *      normalized, exactly like mev_bot/verify_launch_lock.mjs), the pinned executor bytecode SHA-256, and the compiled
 *      artifact's bytecode when it exists (MISSING is expected before compiling on the VPS).
 *   2. All 11 bot entry points exist and match deploy/fleet_supervisor.mjs's own FLEET export (id, entry, arm key, host).
 *   3. Every bot's env.example ships every *ARMED flag as "0", and no arm flag is non-"0" in the current shell.
 *   4. Required RPC env var NAMES are SET or MISSING in the current shell (value never read into the output).
 *   5. Kill switch wiring: state/paper/GLOBAL_HALT, apex/telegram_killswitch_bot.py `/halt all`.
 *   6. Emits ready-to-paste `APEX_FLEET_ONLY=... node deploy/fleet_supervisor.mjs ...` commands per host.
 *
 * Exit codes: 0 safe and disarmed (owner inputs may still be missing, see warnings), 1 a safety violation (or the
 * secret-leak guard tripped), 2 usage error.
 */

import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const MODULE_DIR = path.dirname(fileURLToPath(import.meta.url));
export const DEFAULT_ROOT = path.resolve(MODULE_DIR, "..");

export const SCHEMA = "apex.tomorrow_golive_launch.dry_run.v1";
export const EXECUTION_MODE = "PAPER_SHADOW_ONLY";
export const LIVE_ORDER_CAPABLE = false;
export const LAUNCH_LOCK_SCHEMA = "APEX_MEV_LAUNCH_LOCK_V2";
export const EXPECTED_LOCKED_FILE_COUNT = 18;
export const EXPECTED_BYTECODE_SHA256 = "776128b76448c32277cc9bb3704d949f493cef7c18bbe875264e0c2ee2875642";
export const EXIT = Object.freeze({ OK: 0, FAILED: 1, USAGE: 2 });

export const HOSTS = Object.freeze({
  tokyo: Object.freeze({ hostId: "TOKYO_VPS_1", profile: "tokyo", region: "Tokyo (ap-northeast-1)" }),
  "eu-us": Object.freeze({ hostId: "EU_US_VPS_2", profile: "solana", region: "Frankfurt / Amsterdam / New York (not Tokyo)" }),
});

/** Mirrors FLEET_BOTS in apex/tomorrow_launch_orchestrator.py (tests cross-check both). */
export const LAUNCH_BOTS = Object.freeze([
  { id: "mev_bot", entry: "mev_bot/hyperevm_ws_keeper.mjs", host: "tokyo", phase: "DAY_1_IMMEDIATE", liveArmedKey: "APEX_MEV_LIVE_ARMED", rpcEnv: ["APEX_HYPEREVM_RPC_URLS", "APEX_HYPEREVM_WS_URL", "APEX_HYPEREVM_INDEX_RPC_URL"], livePath: "SEALED_KIT_OWNER_ARMABLE_AFTER_SOAK" },
  { id: "pga_gas_optimizer", entry: "pga_gas_optimizer/pga_runner.mjs", host: "tokyo", phase: "DAY_1_IMMEDIATE", liveArmedKey: "PGA_LIVE_ARMED", rpcEnv: ["PGA_RPC_URLS_999"], livePath: "ADVISORY_READ_ONLY_NEVER_SIGNS" },
  { id: "hypercore_evm_arb", entry: "hypercore_evm_arb/hypercore_arb_runner.mjs", host: "tokyo", phase: "DAY_1_IMMEDIATE", liveArmedKey: "HYPERCORE_ARB_LIVE_ARMED", rpcEnv: ["HYPERCORE_ARB_RPC_URLS"], livePath: "REFUSES_ARMING_DRY_RUN_ONLY_LANE_B_PROMOTION_REQUIRED" },
  { id: "sui_mev_bot", entry: "sui_mev_bot/sui_keeper.mjs", host: "tokyo", phase: "WEEK_2_EXPANSION", liveArmedKey: "SUI_MEV_LIVE_ARMED", rpcEnv: ["APEX_SUI_RPC_URLS"], livePath: "REFUSES_ARMING_DRY_RUN_ONLY_LANE_B_PROMOTION_REQUIRED" },
  { id: "keepers_evm", entry: "keepers_evm/keeper_runner.mjs", host: "tokyo", phase: "WEEK_2_EXPANSION", liveArmedKey: "KEEPER_LIVE_ARMED", rpcEnv: ["KEEPER_ETH_RPC_URLS", "KEEPER_BASE_RPC_URLS"], livePath: "REFUSES_ARMING_DRY_RUN_ONLY_LANE_B_PROMOTION_REQUIRED" },
  { id: "evm_hidden_edges_bot", entry: "evm_hidden_edges_bot/hidden_edges_runner.mjs", host: "tokyo", phase: "WEEK_2_EXPANSION", liveArmedKey: "HIDDEN_EDGES_LIVE_ARMED", rpcEnv: ["HIDDEN_EDGES_RPC_URLS"], livePath: "REFUSES_ARMING_DRY_RUN_ONLY_LANE_B_PROMOTION_REQUIRED" },
  { id: "univ4_fluid_bot", entry: "univ4_fluid_bot/univ4_fluid_runner.mjs", host: "tokyo", phase: "WEEK_2_EXPANSION", liveArmedKey: "UNIV4_FLUID_LIVE_ARMED", rpcEnv: ["UNIV4_FLUID_RPC_URLS"], livePath: "REFUSES_ARMING_DRY_RUN_ONLY_LANE_B_PROMOTION_REQUIRED" },
  { id: "oracle_rebase_bot", entry: "oracle_rebase_bot/oracle_rebase_runner.mjs", host: "tokyo", phase: "WEEK_2_EXPANSION", liveArmedKey: "ORACLE_REBASE_LIVE_ARMED", rpcEnv: ["ORACLE_REBASE_RPC_URLS"], livePath: "REFUSES_ARMING_DRY_RUN_ONLY_LANE_B_PROMOTION_REQUIRED" },
  { id: "stablecoin_depeg_bot", entry: "stablecoin_depeg_bot/depeg_runner.mjs", host: "tokyo", phase: "PASSIVE_WATCHDOG", liveArmedKey: "STABLE_DEPEG_LIVE_ARMED", rpcEnv: ["STABLE_DEPEG_RPC_URLS"], livePath: "REFUSES_ARMING_DRY_RUN_ONLY_LANE_B_PROMOTION_REQUIRED" },
  { id: "sol_jito_bot", entry: "sol_jito_bot/sol_jito_runner.mjs", host: "eu-us", phase: "WEEK_1_SOLANA", liveArmedKey: "SOL_JITO_LIVE_ARMED", rpcEnv: ["SOL_RPC_PRIMARY_URL", "SOL_RPC_FALLBACK_URL", "JITO_BLOCK_ENGINE_URL"], livePath: "REFUSES_ARMING_DRY_RUN_ONLY_LANE_B_PROMOTION_REQUIRED" },
  { id: "meme_jito_bot", entry: "meme_jito_bot/meme_jito_runner.mjs", host: "eu-us", phase: "WEEK_1_SOLANA", liveArmedKey: "MEME_JITO_LIVE_ARMED", rpcEnv: ["MEME_JITO_RPC_URLS"], livePath: "REFUSES_ARMING_DRY_RUN_ONLY_LANE_B_PROMOTION_REQUIRED" },
].map((b) => Object.freeze({ ...b, rpcEnv: Object.freeze([...b.rpcEnv]) })));

const DAY1_PHASES = new Set(["DAY_1_IMMEDIATE", "WEEK_1_SOLANA"]);
export const TELEGRAM_ENV = Object.freeze(["APEX_TELEGRAM_BOT_TOKEN", "APEX_TELEGRAM_OWNER_CHAT_ID"]);
const EXTRA_ARMED_KEYS = ["APEX_FLEET_LIVE_ARMED", "APEX_DEPLOY_ARMED", "APEX_FELIX_LIVE_ARMED", "APEX_JITO_LIVE_ARMED", "APEX_MULTICHAIN_LIVE_ARMED"];
const ENV_ARMED_LINE = /^\s*(?:export\s+)?([A-Z][A-Z0-9_]*ARMED)\s*=\s*(.*?)\s*$/;
const SEALED_PATH = /^(?:mev_bot|contracts)(?:\/[A-Za-z0-9_][A-Za-z0-9_.-]*)+$/;
const SHA256_HEX = /^[0-9a-f]{64}$/;
const MAX_SEALED_BYTES = 16 * 1024 * 1024;

// ------------------------------------------------------------------------------------------------------------------
// Small helpers (all failures are reported as codes, never with a value from the environment or a file)
// ------------------------------------------------------------------------------------------------------------------
function isRegularFile(abs) {
  try {
    const st = fs.lstatSync(abs);
    return st.isFile() && !st.isSymbolicLink();
  } catch {
    return false;
  }
}

function readTextLf(abs) {
  const st = fs.lstatSync(abs);
  if (!st.isFile() || st.isSymbolicLink() || st.size > MAX_SEALED_BYTES) throw new Error("NOT_A_REGULAR_FILE");
  return fs.readFileSync(abs, "utf-8").replace(/\r\n/g, "\n");
}

const sha256 = (text) => crypto.createHash("sha256").update(text, "utf-8").digest("hex");

function rejectDuplicateKeys(text) {
  // JSON.parse keeps the last duplicate silently; refuse any object that repeats a key at the same depth.
  const parsed = JSON.parse(text);
  const keyRe = /"((?:[^"\\]|\\.)*)"\s*:/g;
  const stack = [new Set()];
  let inString = false;
  for (let i = 0; i < text.length; i++) {
    const ch = text[i];
    if (inString) {
      if (ch === "\\") i++;
      else if (ch === '"') inString = false;
      continue;
    }
    if (ch === "{") stack.push(new Set());
    else if (ch === "}") stack.pop();
    else if (ch === '"') {
      keyRe.lastIndex = i;
      const m = keyRe.exec(text);
      if (m && m.index === i) {
        const top = stack[stack.length - 1];
        if (top.has(m[1])) throw new Error("DUPLICATE_JSON_KEY");
        top.add(m[1]);
        i = keyRe.lastIndex - 1;
      } else inString = true;
    }
  }
  return parsed;
}

// ------------------------------------------------------------------------------------------------------------------
// 1. Sealed MEV kit launch lock
// ------------------------------------------------------------------------------------------------------------------
export function verifyLaunchLock(root) {
  const out = {
    path: "mev_bot/launch_lock.json",
    status: "INVALID",
    locked_file_count: null,
    expected_locked_file_count: EXPECTED_LOCKED_FILE_COUNT,
    checked_files: 0,
    bytecode_sha256_pinned: false,
    compiled_artifact: "UNCHECKED",
    violations: [],
  };
  let lock;
  try {
    lock = rejectDuplicateKeys(readTextLf(path.join(root, "mev_bot", "launch_lock.json")));
  } catch {
    out.violations.push("LAUNCH_LOCK_UNREADABLE");
    return out;
  }
  if (!lock || typeof lock !== "object" || lock.schema !== LAUNCH_LOCK_SCHEMA) {
    out.violations.push("LAUNCH_LOCK_SCHEMA_UNRECOGNIZED");
    return out;
  }
  const files = lock.files && typeof lock.files === "object" && !Array.isArray(lock.files) ? lock.files : null;
  const count = Number.isInteger(lock.lockedFileCount) ? lock.lockedFileCount : null;
  out.locked_file_count = count;
  if (!files || count === null || Object.keys(files).length !== count) {
    out.violations.push("LAUNCH_LOCK_COUNT_MISMATCH");
    return out;
  }
  if (count !== EXPECTED_LOCKED_FILE_COUNT) out.violations.push("LAUNCH_LOCK_FILE_COUNT_CHANGED_REVIEW_RESEAL");
  out.bytecode_sha256_pinned = lock.expectedBytecodeSha256 === EXPECTED_BYTECODE_SHA256;
  if (!out.bytecode_sha256_pinned) out.violations.push("LAUNCH_LOCK_BYTECODE_PIN_MISMATCH");
  for (const rel of Object.keys(files).sort()) {
    const digest = files[rel];
    if (typeof rel !== "string" || !SEALED_PATH.test(rel) || rel.split("/").includes("..") || typeof digest !== "string" || !SHA256_HEX.test(digest)) {
      out.violations.push("LAUNCH_LOCK_INVALID_ENTRY");
      return out;
    }
    let actual;
    try {
      actual = sha256(readTextLf(path.join(root, ...rel.split("/"))));
    } catch {
      out.violations.push(`SEALED_FILE_MISSING:${rel}`);
      continue;
    }
    if (actual !== digest) out.violations.push(`SEALED_FILE_HASH_MISMATCH:${rel}`);
    else out.checked_files += 1;
  }
  const artifact = path.join(root, "mev_bot", "artifacts", "ApexAtomicFlashExecutor.json");
  if (fs.existsSync(artifact)) {
    try {
      const parsed = JSON.parse(readTextLf(artifact));
      const ok = typeof parsed.bytecode === "string" && sha256(parsed.bytecode) === EXPECTED_BYTECODE_SHA256;
      out.compiled_artifact = ok ? "VERIFIED" : "MISMATCH";
      if (!ok) out.violations.push("COMPILED_ARTIFACT_BYTECODE_MISMATCH");
    } catch {
      out.compiled_artifact = "UNREADABLE";
      out.violations.push("COMPILED_ARTIFACT_UNREADABLE");
    }
  } else out.compiled_artifact = "MISSING";
  if (out.violations.length === 0 && out.checked_files === count) out.status = "VERIFIED";
  return out;
}

// ------------------------------------------------------------------------------------------------------------------
// 2-4. Bots: entry points, supervisor parity, default arm flags, shell arm flags, RPC env presence
// ------------------------------------------------------------------------------------------------------------------
export function parseEnvExampleArmed(text) {
  const flags = {};
  for (const line of String(text).split(/\r?\n/)) {
    const m = ENV_ARMED_LINE.exec(line);
    if (!m) continue;
    const value = m[2].split(" #")[0].trim().replace(/^['"]|['"]$/g, "");
    flags[m[1]] = /^[0-9A-Za-z]{0,8}$/.test(value) ? value : "NON_NUMERIC";
  }
  return flags;
}

/** "UNSET" | "0" | "NONZERO" — the only three things ever reported about an arm flag in the shell. */
export function shellArmState(env, key) {
  if (!Object.hasOwn(env ?? {}, key)) return "UNSET";
  const v = env[key];
  if (v === undefined || v === "") return "UNSET";
  return v === "0" ? "0" : "NONZERO";
}

/** "SET" | "MISSING" for an env var NAME; the value itself never leaves this function. */
export function envPresence(env, name) {
  if (!Object.hasOwn(env ?? {}, name)) return "MISSING";
  const v = env[name];
  return typeof v === "string" && v.trim() !== "" ? "SET" : "MISSING";
}

export async function loadSupervisorFleet(root) {
  const file = path.join(root, "deploy", "fleet_supervisor.mjs");
  if (!isRegularFile(file)) return { present: false, fleet: null };
  try {
    const mod = await import(pathToFileURL(file).href);
    return { present: true, fleet: Array.isArray(mod.FLEET) ? mod.FLEET : null };
  } catch {
    return { present: true, fleet: null };
  }
}

export function supervisorParity(fleet) {
  if (!Array.isArray(fleet)) return { matches: false, mismatched: ["SUPERVISOR_FLEET_UNAVAILABLE"] };
  const mismatched = [];
  const byId = new Map(fleet.map((b) => [b.id, b]));
  for (const bot of LAUNCH_BOTS) {
    const s = byId.get(bot.id);
    if (!s || s.entry !== bot.entry || s.liveArmedKey !== bot.liveArmedKey || s.hostProfile !== HOSTS[bot.host].profile) mismatched.push(bot.id);
  }
  for (const id of byId.keys()) if (!LAUNCH_BOTS.some((b) => b.id === id)) mismatched.push(`UNKNOWN:${id}`);
  return { matches: mismatched.length === 0 && fleet.length === LAUNCH_BOTS.length, mismatched };
}

function botReport(root, bot, env) {
  let envExamplePresent = false;
  let flags = {};
  try {
    flags = parseEnvExampleArmed(readTextLf(path.join(root, bot.id, "env.example")));
    envExamplePresent = true;
  } catch {
    /* reported below */
  }
  const defaultsZero = envExamplePresent && Object.hasOwn(flags, bot.liveArmedKey) && Object.values(flags).every((v) => v === "0");
  const armKeys = [...new Set([bot.liveArmedKey, ...Object.keys(flags)])].sort();
  return {
    bot_id: bot.id,
    vps_host: HOSTS[bot.host].hostId,
    rollout_phase: bot.phase,
    entry: bot.entry,
    entry_present: isRegularFile(path.join(root, ...bot.entry.split("/"))),
    live_armed_key: bot.liveArmedKey,
    live_path_in_this_build: bot.livePath,
    env_example_present: envExamplePresent,
    default_armed_flags: Object.fromEntries(Object.entries(flags).sort(([a], [b]) => a.localeCompare(b))),
    default_armed_all_zero: defaultsZero,
    shell_arm_state: Object.fromEntries(armKeys.map((k) => [k, shellArmState(env, k)])),
    required_rpc_env: bot.rpcEnv.map((name) => ({ name, status: envPresence(env, name) })),
    dotenv_file_present: fs.existsSync(path.join(root, bot.id, ".env")),
  };
}

// ------------------------------------------------------------------------------------------------------------------
// 5-6. Kill switch + host plans
// ------------------------------------------------------------------------------------------------------------------
function killSwitchReport(root, env) {
  const telegram = path.join(root, "apex", "telegram_killswitch_bot.py");
  let telegramText = "";
  try {
    telegramText = readTextLf(telegram);
  } catch {
    /* absent */
  }
  return {
    global_halt_path: "state/paper/GLOBAL_HALT",
    global_halt_present_now: fs.existsSync(path.join(root, "state", "paper", "GLOBAL_HALT")),
    manual_command: "create the empty file state/paper/GLOBAL_HALT on each VPS",
    telegram_module_present: telegramText !== "",
    telegram_halt_all_supported: telegramText.includes("/halt all") && telegramText.includes("GLOBAL_HALT"),
    telegram_run_command: "python -m apex.telegram_killswitch_bot --run --root .",
    telegram_env: TELEGRAM_ENV.map((name) => ({ name, status: envPresence(env, name) })),
  };
}

function hostPlan(hostKey, bots) {
  const ids = bots.filter((b) => b.host === hostKey).map((b) => b.id);
  const day1 = bots.filter((b) => b.host === hostKey && DAY1_PHASES.has(b.phase)).map((b) => b.id);
  const meta = HOSTS[hostKey];
  return {
    host_id: meta.hostId,
    region: meta.region,
    supervisor_host_profile: meta.profile,
    bot_ids: ids,
    day1_bot_ids: day1,
    preflight_command: `node deploy/tomorrow_golive_launch.mjs --dry-run-manifest --host ${hostKey}`,
    plan_command: `APEX_FLEET_ONLY=${day1.join(",")} node deploy/fleet_supervisor.mjs --dry-run-plan`,
    day1_supervisor_command: `APEX_FLEET_ONLY=${day1.join(",")} node deploy/fleet_supervisor.mjs --run`,
    full_host_dry_run_command: `APEX_FLEET_ONLY=${ids.join(",")} node deploy/fleet_supervisor.mjs --run`,
    kill_command: "touch state/paper/GLOBAL_HALT   (or Telegram: /halt all)",
  };
}

// ------------------------------------------------------------------------------------------------------------------
// Manifest
// ------------------------------------------------------------------------------------------------------------------
export async function buildDryRunManifest({ root = DEFAULT_ROOT, env = process.env, host = "all" } = {}) {
  const hostKeys = host === "all" ? Object.keys(HOSTS) : [host];
  const bots = LAUNCH_BOTS.filter((b) => hostKeys.includes(b.host));
  const violations = [];
  const warnings = [];

  const launchLock = verifyLaunchLock(root);
  violations.push(...launchLock.violations);
  const { violations: _lockViolations, ...launchLockOut } = launchLock;

  const sup = await loadSupervisorFleet(root);
  const parity = supervisorParity(sup.fleet);
  if (!sup.present) violations.push("FLEET_SUPERVISOR_MISSING");
  else if (!parity.matches) violations.push(...parity.mismatched.map((id) => `SUPERVISOR_FLEET_MISMATCH:${id}`));

  const botReports = bots.map((b) => botReport(root, b, env));
  for (const r of botReports) {
    if (!r.entry_present) violations.push(`RUNNER_SCRIPT_MISSING:${r.bot_id}`);
    if (!r.env_example_present) violations.push(`ENV_EXAMPLE_MISSING:${r.bot_id}`);
    else if (!r.default_armed_all_zero) violations.push(`DEFAULT_ARMED_FLAG_NOT_ZERO:${r.bot_id}`);
    for (const [k, state] of Object.entries(r.shell_arm_state)) if (state === "NONZERO") violations.push(`SHELL_ARMED_FLAG_NONZERO:${k}`);
    for (const e of r.required_rpc_env) if (e.status === "MISSING") warnings.push(`RPC_ENV_MISSING:${r.bot_id}:${e.name}`);
  }
  for (const k of EXTRA_ARMED_KEYS) if (shellArmState(env, k) === "NONZERO") violations.push(`SHELL_ARMED_FLAG_NONZERO:${k}`);

  const killSwitch = killSwitchReport(root, env);
  if (!killSwitch.telegram_halt_all_supported) violations.push("TELEGRAM_HALT_ALL_NOT_FOUND");
  if (killSwitch.global_halt_present_now) warnings.push("GLOBAL_HALT_PRESENT_FLEET_WILL_NOT_START");
  for (const e of killSwitch.telegram_env) if (e.status === "MISSING") warnings.push(`TELEGRAM_ENV_MISSING:${e.name}`);

  const uniqueViolations = [...new Set(violations)].sort();
  const uniqueWarnings = [...new Set(warnings)].sort();
  const verdict = uniqueViolations.length ? "BLOCKED" : uniqueWarnings.length ? "SAFE_DISARMED_OWNER_INPUTS_MISSING" : "SAFE_DISARMED_READY";
  const body = {
    schema: SCHEMA,
    execution_mode: EXECUTION_MODE,
    live_order_capable: LIVE_ORDER_CAPABLE,
    mode: "DRY_RUN_MANIFEST",
    host_filter: host,
    launch_lock: launchLockOut,
    supervisor: { path: "deploy/fleet_supervisor.mjs", present: sup.present, fleet_matches: parity.matches },
    bots: botReports,
    hosts: hostKeys.map((k) => hostPlan(k, LAUNCH_BOTS)),
    kill_switch: killSwitch,
    all_default_armed_flags_zero: botReports.every((r) => r.default_armed_all_zero),
    live_today_note: "Only mev_bot has an owner-armable live path (after a 24h clean soak); the other 10 bots refuse any non-0 arm flag.",
    verdict,
    ok: uniqueViolations.length === 0,
    violations: uniqueViolations,
    warnings: uniqueWarnings,
  };
  return { ...body, manifest_sha256: sha256(JSON.stringify(body)) };
}

/** Values of every env var this tool inspected; the rendered output must contain none of them. */
function inspectedValues(env) {
  const names = new Set([...LAUNCH_BOTS.flatMap((b) => b.rpcEnv), ...TELEGRAM_ENV]);
  const vals = [];
  for (const n of names) {
    const v = env?.[n];
    if (typeof v === "string" && v.trim().length >= 8) vals.push(v.trim());
  }
  return vals;
}

function renderText(m) {
  const lines = [
    `APEX tomorrow go-live preflight (${m.host_filter}) -> ${m.verdict}`,
    `  launch lock: ${m.launch_lock.status} ${m.launch_lock.checked_files}/${m.launch_lock.locked_file_count} files, bytecode pinned: ${m.launch_lock.bytecode_sha256_pinned}, artifact: ${m.launch_lock.compiled_artifact}`,
    `  supervisor parity: ${m.supervisor.fleet_matches} | all default *_ARMED = 0: ${m.all_default_armed_flags_zero}`,
  ];
  for (const b of m.bots) {
    const env = b.required_rpc_env.map((e) => `${e.name}=${e.status}`).join(" ");
    lines.push(`  [${b.vps_host}] ${b.bot_id.padEnd(22)} ${b.rollout_phase.padEnd(17)} entry:${b.entry_present ? "ok" : "MISSING"} ${env}`);
  }
  for (const h of m.hosts) {
    lines.push(`  ${h.host_id} (${h.region})`, `    ${h.plan_command}`, `    ${h.day1_supervisor_command}`, `    ${h.full_host_dry_run_command}`);
  }
  lines.push(`  kill switch: ${m.kill_switch.global_halt_path} present=${m.kill_switch.global_halt_present_now}, telegram /halt all=${m.kill_switch.telegram_halt_all_supported}`);
  for (const v of m.violations) lines.push(`  VIOLATION ${v}`);
  for (const w of m.warnings) lines.push(`  warning ${w}`);
  return `${lines.join("\n")}\n`;
}

// ------------------------------------------------------------------------------------------------------------------
// CLI
// ------------------------------------------------------------------------------------------------------------------
export const USAGE = `usage: node deploy/tomorrow_golive_launch.mjs --dry-run-manifest [--json] [--host tokyo|eu-us|all] [--root DIR]
  --dry-run-manifest  read-only preflight of the 11-bot zero-collateral fleet (signs, sends, spawns and writes nothing)
  --json              print the manifest as JSON
  --host H            tokyo (TOKYO_VPS_1, 9 bots), eu-us (EU_US_VPS_2, 2 Solana bots) or all (default)
  --root DIR          repository root (default: the parent of deploy/)
Env vars are reported by NAME as SET or MISSING; values are never printed.`;

export function parseArgs(argv) {
  const out = { dryRun: false, json: false, host: "all", root: null, help: false };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a === "--help" || a === "-h") out.help = true;
    else if (a === "--dry-run-manifest") out.dryRun = true;
    else if (a === "--json") out.json = true;
    else if (a === "--host" || a === "--root") {
      const v = argv[++i];
      if (v === undefined || v.startsWith("--")) throw new Error(`${a} needs a value`);
      if (a === "--host" && !["tokyo", "eu-us", "all"].includes(v)) throw new Error("--host must be tokyo, eu-us or all");
      out[a.slice(2)] = v;
    } else throw new Error("unknown argument (value not echoed)");
  }
  if (!out.dryRun && !out.help) throw new Error("--dry-run-manifest is required (this tool has no other mode)");
  return out;
}

export async function main(argv = process.argv.slice(2), deps = {}) {
  const env = deps.env ?? process.env;
  const stdout = deps.stdout ?? ((s) => process.stdout.write(s));
  const stderr = deps.stderr ?? ((s) => process.stderr.write(s));
  let args;
  try {
    args = parseArgs(argv);
  } catch (e) {
    stderr(`${e.message}\n${USAGE}\n`);
    return EXIT.USAGE;
  }
  if (args.help) {
    stdout(`${USAGE}\n`);
    return EXIT.OK;
  }
  const root = path.resolve(args.root ?? DEFAULT_ROOT);
  const manifest = await buildDryRunManifest({ root, env, host: args.host });
  const rendered = args.json ? `${JSON.stringify(manifest, null, 2)}\n` : renderText(manifest);
  if (inspectedValues(env).some((v) => rendered.includes(v))) {
    stderr("refused: SECRET_LEAK_GUARD_TRIPPED (an inspected env value would have been printed)\n");
    return EXIT.FAILED;
  }
  stdout(rendered);
  return manifest.ok ? EXIT.OK : EXIT.FAILED;
}

function runAsEntryPoint() {
  try {
    return Boolean(process.argv[1]) && import.meta.url === pathToFileURL(fs.realpathSync(process.argv[1])).href;
  } catch {
    return false;
  }
}

if (runAsEntryPoint()) {
  process.stdout.on("error", () => {});
  process.stderr.on("error", () => {});
  main().then(
    (code) => {
      process.exitCode = code;
    },
    () => {
      process.stderr.write("fatal: unexpected error (details withheld)\n");
      process.exitCode = EXIT.FAILED;
    },
  );
}
