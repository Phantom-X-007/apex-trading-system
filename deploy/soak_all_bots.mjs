#!/usr/bin/env node
/**
 * APEX Wave 26-C — unified dry-run and live-RPC readiness soak harness for the ten standalone Lane A Node bots
 * (Pure Lane A, `deploy/`). Dependency-free Node 22 ESM; the only sibling it imports is deploy/fleet_supervisor.mjs
 * (for the shared redaction helpers and the fleet table it must stay in step with).
 *
 * Usage (run from the repository root):
 *   node deploy/soak_all_bots.mjs [--run-tests] [--live-rpc] [--json]
 *                                 [--root DIR] [--only id,id] [--timeout-ms N] [--rpc-timeout-ms N] [--jobs N]
 * Exit codes: 0 every requested check passed, 1 a check / test suite / probe failed, 2 usage error.
 *
 * WHAT IT CHECKS, PER BOT (sui_mev_bot, keepers_evm, evm_hidden_edges_bot, univ4_fluid_bot, oracle_rebase_bot,
 * pga_gas_optimizer, sol_jito_bot, stablecoin_depeg_bot, hypercore_evm_arb, meme_jito_bot)
 *   static (always)    runner entry present; package.json private, ESM, zero dependencies, a test script, no script that
 *                      arms; env.example ships exactly one `<KEY>_LIVE_ARMED=0` and no other arming assignment, and holds
 *                      no private key, token or credentialed RPC URL (placeholders such as YOUR_API_KEY are fine); the
 *                      bot's own source references its arming key (it gates on it); at least one test file exists.
 *   --run-tests        runs every bot's `node --test` suite in a hermetic child environment (every arming key forced to
 *                      "0", every RPC / key / token variable removed) and reports the exact tests / pass / fail counts.
 *   --live-rpc         strictly read-only JSON-RPC health probes against the endpoints the OPERATOR put in the bot's own
 *                      environment variables (never against env.example placeholders): eth_chainId + eth_blockNumber for
 *                      EVM bots, getSlot for Solana bots, sui_getLatestCheckpointSequenceNumber (or a GraphQL checkpoint
 *                      query for a /graphql endpoint) for Sui. It never signs or sends anything: only the four methods in
 *                      READ_ONLY_METHODS can be issued. Every URL must pass validateArmedRpcUrl() first.
 *
 * SAFETY CONTRACT: no endpoint, API key, path or query ever reaches the report, stdout or stderr (URLs are reduced to
 * scheme://host/*** and the finished report is scanned for every probed URL's path / query material before it is
 * printed; a hit refuses to print). The report carries no timestamps, durations or PIDs, so the same checkout and the
 * same environment produce a byte-identical `apex.bot_soak_report.v1`.
 *
 * mev_bot is not covered: it is the sealed launch kit (Lane B) with its own npm dependencies and test suite.
 */

import { spawn, spawnSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

import { FLEET, buildChildEnv, redactUrl, scrubDeep, scrubSecrets } from "./fleet_supervisor.mjs";

const MODULE_DIR = path.dirname(fileURLToPath(import.meta.url));
export const DEFAULT_ROOT = path.resolve(MODULE_DIR, "..");

export const SCHEMA = "apex.bot_soak_report.v1";
export const HARNESS_VERSION = "w26c.1";
export const EXIT = Object.freeze({ OK: 0, FAILED: 1, USAGE: 2 });

// ------------------------------------------------------------------------------------------------------------------
// Bot catalog. `groups(env)` lists the RPC environment variables the bot itself reads, with the chain each one is
// known to serve (null when the variable carries several chains or the chain is operator-chosen).
// ------------------------------------------------------------------------------------------------------------------
const evmGroup = (vars, chainId = null) => Object.freeze({ kind: "evm", vars: Object.freeze([...vars]), chainId });
const envChain = (env, name) => {
  const v = env?.[name];
  return typeof v === "string" && /^[1-9][0-9]{0,9}$/.test(v.trim()) ? Number(v.trim()) : null;
};

function defineBot(o) {
  return Object.freeze({ ...o, groups: o.groups ?? (() => []) });
}

export const BOTS = Object.freeze([
  defineBot({
    id: "sui_mev_bot", armedKey: "SUI_MEV_LIVE_ARMED", host: "tokyo", entry: "sui_keeper.mjs",
    groups: () => [Object.freeze({ kind: "sui", vars: Object.freeze(["APEX_SUI_RPC_URL", "APEX_SUI_RPC_URLS"]), chainId: null })],
  }),
  defineBot({
    id: "keepers_evm", armedKey: "KEEPER_LIVE_ARMED", host: "tokyo", entry: "keeper_runner.mjs",
    groups: () => [evmGroup(["KEEPER_ETH_RPC_URLS"], 1), evmGroup(["KEEPER_BASE_RPC_URLS"], 8453)],
  }),
  defineBot({
    id: "evm_hidden_edges_bot", armedKey: "HIDDEN_EDGES_LIVE_ARMED", host: "tokyo", entry: "hidden_edges_runner.mjs",
    groups: (env) => [
      evmGroup(["HIDDEN_EDGES_RPC_URLS"]),
      evmGroup(["FIREPIT_RPC_URLS"], envChain(env, "FIREPIT_CHAIN_ID")),
      evmGroup(["MORPHO_RPC_URLS"], envChain(env, "MORPHO_CHAIN_ID")),
      evmGroup(["EULER_RPC_URLS"], envChain(env, "EULER_CHAIN_ID")),
    ],
  }),
  defineBot({
    id: "univ4_fluid_bot", armedKey: "UNIV4_FLUID_LIVE_ARMED", host: "tokyo", entry: "univ4_fluid_runner.mjs",
    groups: () => [evmGroup(["UNIV4_FLUID_RPC_URLS"])],
  }),
  defineBot({
    id: "oracle_rebase_bot", armedKey: "ORACLE_REBASE_LIVE_ARMED", host: "tokyo", entry: "oracle_rebase_runner.mjs",
    groups: (env) => [
      evmGroup(["ORACLE_REBASE_RPC_URLS"]),
      evmGroup(["ORACLE_LAG_RPC_URLS"], envChain(env, "ORACLE_LAG_CHAIN_ID")),
      evmGroup(["REBASE_ARB_RPC_URLS"], envChain(env, "REBASE_ARB_CHAIN_ID")),
      evmGroup(["PENDLE_ARB_RPC_URLS"], envChain(env, "PENDLE_ARB_CHAIN_ID")),
    ],
  }),
  defineBot({
    id: "pga_gas_optimizer", armedKey: "PGA_LIVE_ARMED", host: "tokyo", entry: "pga_runner.mjs",
    groups: (env) => {
      const raw = typeof env?.PGA_CHAINS === "string" && env.PGA_CHAINS.trim() ? env.PGA_CHAINS : "999,43114,196,14,9745";
      const ids = [...new Set(raw.split(",").map((s) => s.trim()).filter((s) => /^[1-9][0-9]{0,9}$/.test(s)))].slice(0, 16);
      return ids.map((id) => evmGroup([`PGA_RPC_URLS_${id}`], Number(id)));
    },
  }),
  defineBot({
    id: "sol_jito_bot", armedKey: "SOL_JITO_LIVE_ARMED", host: "solana", entry: "sol_jito_runner.mjs",
    groups: () => [Object.freeze({ kind: "solana", vars: Object.freeze(["SOL_RPC_PRIMARY_URL", "SOL_RPC_FALLBACK_URL"]), chainId: null })],
  }),
  defineBot({
    id: "stablecoin_depeg_bot", armedKey: "STABLE_DEPEG_LIVE_ARMED", host: "tokyo", entry: "depeg_runner.mjs",
    groups: () => [
      evmGroup(["STABLE_DEPEG_RPC_URLS"]),
      evmGroup(["STABLE_DEPEG_ETH_RPC_URLS"], 1),
      evmGroup(["STABLE_DEPEG_HYPEREVM_RPC_URLS"], 999),
      evmGroup(["STABLE_DEPEG_AVAX_RPC_URLS"], 43114),
      evmGroup(["STABLE_DEPEG_XLAYER_RPC_URLS"], 196),
      evmGroup(["STABLE_DEPEG_BASE_RPC_URLS"], 8453),
      evmGroup(["STABLE_DEPEG_PLASMA_RPC_URLS"], 9745),
    ],
  }),
  defineBot({
    id: "hypercore_evm_arb", armedKey: "HYPERCORE_ARB_LIVE_ARMED", host: "tokyo", entry: "hypercore_arb_runner.mjs",
    groups: () => [evmGroup(["HYPERCORE_ARB_RPC_URLS"], 999)],
  }),
  defineBot({
    id: "meme_jito_bot", armedKey: "MEME_JITO_LIVE_ARMED", host: "solana", entry: "meme_jito_runner.mjs",
    groups: () => [Object.freeze({ kind: "solana", vars: Object.freeze(["MEME_JITO_RPC_URLS"]), chainId: null })],
  }),
]);

/** Wave 41-C + Wave 44-A next-gen zero-cap Node.js hot-path modules soak-verified across all 10/10 Lane A bots + fleet supervisor. */
export const NEXTGEN_HOTPATH_MODULES = Object.freeze([
  Object.freeze({ id: "sol_alt_shredstream_adapter", bot: "sol_jito_bot", file: "sol_jito_bot/alt_shredstream_adapter.mjs" }),
  Object.freeze({ id: "sui_gas_coin_pool_n16", bot: "sui_mev_bot", file: "sui_mev_bot/gas_coin_pool_n16.mjs" }),
  Object.freeze({ id: "meme_h1_h2_wash_bundler_shield", bot: "meme_jito_bot", file: "meme_jito_bot/h1_h2_wash_bundler_shield.mjs" }),
  Object.freeze({ id: "hypercore_corewriter_async_buffer", bot: "hypercore_evm_arb", file: "hypercore_evm_arb/corewriter_async_buffer.mjs" }),
  Object.freeze({ id: "keepers_flashblocks_router", bot: "keepers_evm", file: "keepers_evm/flashblocks_timeboost_router.mjs" }),
  Object.freeze({ id: "deploy_multiregion_vps_orchestrator", bot: "deploy", file: "deploy/multiregion_vps_orchestrator.mjs" }),
  Object.freeze({ id: "evm_hidden_edges_revm_multibuilder_gate", bot: "evm_hidden_edges_bot", file: "evm_hidden_edges_bot/revm_multibuilder_gate.mjs" }),
  Object.freeze({ id: "univ4_fluid_hook_safety_oev_gate", bot: "univ4_fluid_bot", file: "univ4_fluid_bot/hook_safety_and_oev_gate.mjs" }),
  Object.freeze({ id: "oracle_rebase_pendle_pyth_latency_gate", bot: "oracle_rebase_bot", file: "oracle_rebase_bot/pendle_pyth_latency_gate.mjs" }),
  Object.freeze({ id: "pga_flashblocks_timeboost_calibrator", bot: "pga_gas_optimizer", file: "pga_gas_optimizer/flashblocks_timeboost_calibrator.mjs" }),
  Object.freeze({ id: "stablecoin_redemption_par_arb_gate", bot: "stablecoin_depeg_bot", file: "stablecoin_depeg_bot/redemption_par_arb_gate.mjs" }),
]);

/** Wave 42-C + Wave 44-A runner-to-hotpath wiring verification targets across all 10 standalone bot runners + fleet_supervisor. */
export const RUNNER_HOTPATH_WIRING_TARGETS = Object.freeze([
  Object.freeze({
    id: "sol_jito_runner_alt_shredstream",
    bot: "sol_jito_bot",
    runner: "sol_jito_bot/sol_jito_runner.mjs",
    hotpathModule: "sol_jito_bot/alt_shredstream_adapter.mjs",
    exportName: "evaluateNextgenShadowBundle",
    probeKind: "sol_jito",
  }),
  Object.freeze({
    id: "sui_keeper_gas_coin_pool_n16",
    bot: "sui_mev_bot",
    runner: "sui_mev_bot/sui_keeper.mjs",
    hotpathModule: "sui_mev_bot/gas_coin_pool_n16.mjs",
    exportName: "scheduleDryRunPtbWithGasPool",
    probeKind: "sui_keeper",
  }),
  Object.freeze({
    id: "meme_jito_runner_h1_h2_shield",
    bot: "meme_jito_bot",
    runner: "meme_jito_bot/meme_jito_runner.mjs",
    hotpathModule: "meme_jito_bot/h1_h2_wash_bundler_shield.mjs",
    exportName: "evaluateMemeCandidateWithH1H2Shield",
    probeKind: "meme_jito",
  }),
  Object.freeze({
    id: "hypercore_arb_runner_corewriter_buffer",
    bot: "hypercore_evm_arb",
    runner: "hypercore_evm_arb/hypercore_arb_runner.mjs",
    hotpathModule: "hypercore_evm_arb/corewriter_async_buffer.mjs",
    exportName: "evaluateDislocationWithCoreWriterBuffer",
    probeKind: "hypercore_arb",
  }),
  Object.freeze({
    id: "keeper_runner_flashblocks_router",
    bot: "keepers_evm",
    runner: "keepers_evm/keeper_runner.mjs",
    hotpathModule: "keepers_evm/flashblocks_timeboost_router.mjs",
    exportName: "planKeeperBundleWithNextgenRouter",
    probeKind: "keepers_evm",
  }),
  Object.freeze({
    id: "fleet_supervisor_multiregion_orchestrator",
    bot: "deploy",
    runner: "deploy/fleet_supervisor.mjs",
    hotpathModule: "deploy/multiregion_vps_orchestrator.mjs",
    exportName: "auditFleetNextgenReadiness",
    probeKind: "fleet_supervisor",
  }),
  Object.freeze({
    id: "hidden_edges_runner_revm_multibuilder_gate",
    bot: "evm_hidden_edges_bot",
    runner: "evm_hidden_edges_bot/hidden_edges_runner.mjs",
    hotpathModule: "evm_hidden_edges_bot/revm_multibuilder_gate.mjs",
    exportName: "evaluateHiddenEdgeWithRevmGate",
    probeKind: "evm_hidden_edges",
  }),
  Object.freeze({
    id: "univ4_fluid_runner_hook_safety_oev_gate",
    bot: "univ4_fluid_bot",
    runner: "univ4_fluid_bot/univ4_fluid_runner.mjs",
    hotpathModule: "univ4_fluid_bot/hook_safety_and_oev_gate.mjs",
    exportName: "evaluateUniv4FluidWithHookOevGate",
    probeKind: "univ4_fluid",
  }),
  Object.freeze({
    id: "oracle_rebase_runner_pendle_pyth_gate",
    bot: "oracle_rebase_bot",
    runner: "oracle_rebase_bot/oracle_rebase_runner.mjs",
    hotpathModule: "oracle_rebase_bot/pendle_pyth_latency_gate.mjs",
    exportName: "evaluateOracleRebaseWithLatencyGate",
    probeKind: "oracle_rebase",
  }),
  Object.freeze({
    id: "pga_runner_flashblocks_timeboost_calibrator",
    bot: "pga_gas_optimizer",
    runner: "pga_gas_optimizer/pga_runner.mjs",
    hotpathModule: "pga_gas_optimizer/flashblocks_timeboost_calibrator.mjs",
    exportName: "calibrateMultiChainNextgenGas",
    probeKind: "pga_gas_optimizer",
  }),
  Object.freeze({
    id: "depeg_runner_redemption_par_arb_gate",
    bot: "stablecoin_depeg_bot",
    runner: "stablecoin_depeg_bot/depeg_runner.mjs",
    hotpathModule: "stablecoin_depeg_bot/redemption_par_arb_gate.mjs",
    exportName: "evaluateDepegWithRedemptionGate",
    probeKind: "stablecoin_depeg",
  }),
]);

/** The harness keeps its own list so a new fleet bot is a loud failure, not a silent gap. */
export function checkCatalogSync(catalog = BOTS, fleet = FLEET) {
  const problems = [];
  const lane = fleet.filter((b) => b.id !== "mev_bot");
  const ids = new Set(catalog.map((b) => b.id));
  for (const b of lane) {
    const mine = catalog.find((c) => c.id === b.id);
    if (!mine) problems.push(`FLEET_BOT_NOT_IN_HARNESS:${b.id}`);
    else {
      if (mine.armedKey !== b.liveArmedKey) problems.push(`ARMED_KEY_MISMATCH:${b.id}`);
      if (mine.host !== b.hostProfile) problems.push(`HOST_PROFILE_MISMATCH:${b.id}`);
      if (b.entry !== `${b.id}/${mine.entry}`) problems.push(`ENTRY_MISMATCH:${b.id}`);
    }
  }
  for (const id of ids) if (!lane.some((b) => b.id === id)) problems.push(`HARNESS_BOT_NOT_IN_FLEET:${id}`);
  return { ok: problems.length === 0, problems, harness_bots: catalog.length, fleet_bots: fleet.length, excluded: ["mev_bot"] };
}

// ------------------------------------------------------------------------------------------------------------------
// Armed RPC URL policy. Mirrors what the operator runbook (README_VPS_FLEET.md) demands before any bot is armed:
// https only; plain http only for the machine's own loopback. Anything else (ws, grpc, ftp, credentials in the URL,
// remote http, junk) is refused. The result never contains the raw URL.
// ------------------------------------------------------------------------------------------------------------------
const LOOPBACK_HOSTS = new Set(["localhost", "127.0.0.1", "[::1]"]);
const MAX_URL_CHARS = 2048;

export function validateArmedRpcUrl(input, { allowLoopbackHttp = true } = {}) {
  const refuse = (reason, extra = {}) => ({ ok: false, reason, scheme: null, host: null, loopback: false, redacted: "[invalid url]", ...extra });
  if (typeof input !== "string") return refuse("NOT_A_STRING");
  const raw = input.trim();
  if (!raw) return refuse("EMPTY");
  if (raw.length > MAX_URL_CHARS) return refuse("TOO_LONG");
  if (/[\u0000- \u007f-\u009f]/.test(raw)) return refuse("CONTROL_OR_WHITESPACE");
  let url;
  try {
    url = new URL(raw);
  } catch {
    return refuse("INVALID_URL");
  }
  const redacted = redactUrl(raw);
  const scheme = url.protocol.replace(/:$/, "");
  const base = { scheme, host: url.host || null, loopback: LOOPBACK_HOSTS.has(url.hostname), redacted };
  if (url.protocol !== "https:" && url.protocol !== "http:") return { ok: false, reason: "SCHEME_NOT_ALLOWED", ...base };
  if (url.username || url.password) return { ok: false, reason: "CREDENTIALS_IN_URL", ...base };
  if (!url.hostname) return { ok: false, reason: "NO_HOST", ...base };
  if (url.protocol === "https:") return { ok: true, reason: null, ...base };
  if (allowLoopbackHttp === true && base.loopback) return { ok: true, reason: null, ...base };
  return { ok: false, reason: "HTTP_NOT_LOOPBACK", ...base };
}

// ------------------------------------------------------------------------------------------------------------------
// Static checks. Findings carry rule ids and line numbers, never the matched text.
// ------------------------------------------------------------------------------------------------------------------
const MAX_TEXT_BYTES = 512 * 1024;
const PLACEHOLDER = /(?:YOUR[_\s-]|REPLACE|PLACEHOLDER|CHANGE[_-]?ME|EXAMPLE|\.invalid\b|<[^>\n]*>|^x{3,}$|^0x0+$|^\$\{)/i;
// For live probes only an unmistakable placeholder is skipped: a real host that merely contains "example" is probed.
const PROBE_PLACEHOLDER = /(?:YOUR[_-]|REPLACE|PLACEHOLDER|CHANGE[_-]?ME|\.invalid\b|<[^>\n]*>)/i;
const SECRET_NAME = /(?:PRIVATE_KEY|SECRET|PASSWORD|PASSPHRASE|MNEMONIC|SEED_PHRASE|API_?KEY|ACCESS_TOKEN|AUTH_TOKEN|AUTHORIZATION|_KEY|_TOKEN)$/i;
const SECRET_SHAPES = [
  ["PEM_PRIVATE_KEY", /-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----/],
  ["HEX64_KEY", /\b0x[0-9a-fA-F]{64}\b/],
  ["BARE_HEX64_KEY", /\b[0-9a-fA-F]{64}\b/],
  ["BEARER_TOKEN", /\bBearer\s+[A-Za-z0-9._~+/=-]{8,}/i],
  ["SK_API_KEY", /\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{20,}\b/],
  ["GITHUB_TOKEN", /\bgh[pousr]_[A-Za-z0-9]{20,}\b/],
  ["AWS_ACCESS_KEY", /\bAKIA[0-9A-Z]{16}\b/],
];
// NAME=value anywhere in a line: env-file assignments (comments included) and VAR=value prefixes inside package.json scripts.
const ASSIGNMENT_IN_TEXT = /(?:^|[\s;&|#"'])([A-Za-z_][A-Za-z0-9_]*)=("[^"\n]*"|'[^'\n]*'|[^\s"',;&|]*)/g;
const URL_IN_TEXT = /\b[a-z][a-z0-9+.-]{1,15}:\/\/[^\s"'`<>\\,]+/gi;

function readText(file) {
  try {
    const st = fs.statSync(file);
    if (!st.isFile()) return { ok: false, code: "NOT_A_FILE", text: "" };
    if (st.size > MAX_TEXT_BYTES) return { ok: false, code: "TOO_LARGE", text: "" };
    return { ok: true, code: null, text: fs.readFileSync(file, "utf8") };
  } catch (e) {
    return { ok: false, code: e && e.code === "ENOENT" ? "MISSING" : "UNREADABLE", text: "" };
  }
}

const unquote = (v) => {
  const t = v.trim();
  return (t.startsWith('"') && t.endsWith('"') && t.length >= 2) || (t.startsWith("'") && t.endsWith("'") && t.length >= 2) ? t.slice(1, -1) : t;
};

/** Active (uncommented) KEY=VALUE assignments of an env file, with line numbers. */
export function parseEnvAssignments(text) {
  const out = [];
  String(text).split(/\r?\n/).forEach((line, i) => {
    const m = /^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$/.exec(line);
    if (!m) return;
    const raw = m[2].trimStart();
    let value;
    if (raw[0] === '"' || raw[0] === "'") {
      const end = raw.indexOf(raw[0], 1); // a quoted value ends at its closing quote; anything after it is a comment
      value = end > 0 ? raw.slice(1, end) : raw.slice(1);
    } else value = raw.replace(/\s+#.*$/, "").trim(); // inline comment on an unquoted value
    out.push({ name: m[1], value, line: i + 1 });
  });
  return out;
}

/** Secret-shaped material in free text (comments included). Returns [{ rule, line }]; never the text itself. */
export function findSecretMaterial(text) {
  const findings = [];
  const lines = String(text).split(/\r?\n/);
  lines.forEach((line, i) => {
    const add = (rule) => findings.push({ rule, line: i + 1 });
    for (const [rule, re] of SECRET_SHAPES) if (re.test(line)) add(rule);
    for (const m of line.matchAll(ASSIGNMENT_IN_TEXT)) {
      if (!SECRET_NAME.test(m[1])) continue;
      const value = unquote(m[2]);
      if (value && !PLACEHOLDER.test(value)) add("SECRET_NAMED_VARIABLE_HAS_VALUE");
    }
    for (const token of line.match(URL_IN_TEXT) ?? []) {
      if (PLACEHOLDER.test(token)) continue;
      let u;
      try {
        u = new URL(token);
      } catch {
        continue;
      }
      if (u.password) add("URL_PASSWORD");
      for (const [k, v] of u.searchParams) if (/^(?:api[-_]?key|key|token|access[-_]?token|auth|secret|apikey)$/i.test(k) && v.length >= 8) add("URL_QUERY_CREDENTIAL");
      for (const seg of u.pathname.split("/")) if (/^[A-Za-z0-9_-]{24,}$/.test(seg) && /[0-9]/.test(seg) && /[A-Za-z]/.test(seg)) add("URL_PATH_CREDENTIAL");
    }
  });
  return findings;
}

const check = (id, ok, detail) => ({ id, ok: ok === true, detail });

/** Checks of one bot's env.example text. */
export function scanEnvExample(text, bot) {
  const assignments = parseEnvAssignments(text);
  const armed = assignments.filter((a) => /ARMED/i.test(a.name));
  const own = armed.filter((a) => a.name === bot.armedKey);
  const strays = armed.filter((a) => a.name !== bot.armedKey && a.value !== "0");
  const secrets = findSecretMaterial(text);
  return [
    check("env_example_arming_key_present_once", own.length === 1, `${own.length} active ${bot.armedKey} assignment(s)`),
    check("env_example_arming_key_is_zero", own.length === 1 && own[0].value === "0", own.length === 1 ? (own[0].value === "0" ? "value 0" : "value is not exactly 0") : "no single assignment"),
    check("env_example_no_other_armed_value", strays.length === 0, strays.length === 0 ? "none" : `${strays.length} other arming assignment(s) not 0 (lines ${strays.map((s) => s.line).join(",")})`),
    check("env_example_no_secrets", secrets.length === 0, secrets.length === 0 ? "none" : [...new Set(secrets.map((s) => `${s.rule}@${s.line}`))].join(",")),
  ];
}

const DEP_FIELDS = ["dependencies", "devDependencies", "optionalDependencies", "peerDependencies", "bundledDependencies", "bundleDependencies"];

/** Checks of one bot's package.json text. */
export function scanPackageJson(text, bot) {
  let pkg;
  try {
    pkg = JSON.parse(text);
  } catch {
    return [check("package_json_parses", false, "not valid JSON")];
  }
  if (pkg === null || typeof pkg !== "object" || Array.isArray(pkg)) return [check("package_json_parses", false, "not a JSON object")];
  const scripts = pkg.scripts && typeof pkg.scripts === "object" && !Array.isArray(pkg.scripts) ? pkg.scripts : {};
  const armingScripts = [];
  for (const [name, command] of Object.entries(scripts)) {
    for (const m of String(command).matchAll(/([A-Za-z0-9_]*ARMED)\s*=\s*["']?([^\s"';&|]*)/gi)) if (m[2] !== "0") armingScripts.push(name);
  }
  const deps = DEP_FIELDS.filter((k) => pkg[k] !== undefined && (typeof pkg[k] !== "object" || Object.keys(pkg[k] ?? {}).length > 0));
  const secrets = findSecretMaterial(text);
  return [
    check("package_json_parses", true, "valid JSON object"),
    check("package_json_private", pkg.private === true, `private=${String(pkg.private)}`),
    check("package_json_esm", pkg.type === "module", `type=${String(pkg.type)}`),
    check("package_json_zero_dependencies", deps.length === 0, deps.length === 0 ? "none" : deps.join(",")),
    check("package_json_test_script", typeof scripts.test === "string" && /\bnode\b.*--test\b/.test(scripts.test), typeof scripts.test === "string" ? "node --test script" : "missing test script"),
    check("package_json_scripts_never_arm", armingScripts.length === 0, armingScripts.length === 0 ? "none" : `scripts: ${[...new Set(armingScripts)].join(",")}`),
    check("package_json_no_secrets", secrets.length === 0, secrets.length === 0 ? "none" : [...new Set(secrets.map((s) => s.rule))].join(",")),
  ];
}

function listFiles(dir, re) {
  try {
    return fs.readdirSync(dir, { withFileTypes: true }).filter((e) => e.isFile() && re.test(e.name)).map((e) => e.name).sort();
  } catch {
    return [];
  }
}

/** Static readiness of one bot directory under `root`. */
export function checkBotStatic(bot, root) {
  const dir = path.join(root, bot.id);
  const checks = [];
  const entry = path.join(dir, bot.entry);
  let entryOk = false;
  try {
    entryOk = fs.statSync(entry).isFile();
  } catch {
    entryOk = false;
  }
  checks.push(check("runner_entry_present", entryOk, `${bot.id}/${bot.entry}`));

  const pkg = readText(path.join(dir, "package.json"));
  if (pkg.ok) checks.push(...scanPackageJson(pkg.text, bot));
  else checks.push(check("package_json_parses", false, pkg.code));

  const env = readText(path.join(dir, "env.example"));
  if (env.ok) checks.push(...scanEnvExample(env.text, bot));
  else checks.push(check("env_example_arming_key_present_once", false, `env.example ${env.code}`));

  const sources = listFiles(dir, /\.mjs$/);
  let gated = 0;
  for (const name of sources) {
    const src = readText(path.join(dir, name));
    if (src.ok && src.text.includes(bot.armedKey)) gated++;
  }
  checks.push(check("source_references_arming_key", gated > 0, `${gated} of ${sources.length} source file(s) reference ${bot.armedKey}`));

  const tests = testFilesOf(bot, root);
  checks.push(check("test_files_present", tests.length > 0, `${tests.length} test file(s)`));
  return { ok: checks.every((c) => c.ok), checks };
}

function testFilesOf(bot, root) {
  const dir = path.join(root, bot.id);
  const unit = listFiles(path.join(dir, "test", "unit"), /\.test\.mjs$/).map((f) => `test/unit/${f}`);
  return unit.length > 0 ? unit : listFiles(path.join(dir, "test"), /\.test\.mjs$/).map((f) => `test/${f}`);
}

// ------------------------------------------------------------------------------------------------------------------
// Test runner (--run-tests)
// ------------------------------------------------------------------------------------------------------------------
const SENSITIVE_ENV = /(?:RPC|URL|KEY|TOKEN|SECRET|PASSWORD|PASSPHRASE|MNEMONIC|CREDENTIAL|AUTH|ARMED)/i;
const MAX_CAPTURE = 4 * 1024 * 1024;

/**
 * Environment for a bot's own test suite: no RPC / key / token variable, every known arming key explicitly "0".
 * NODE_TEST_CONTEXT is dropped too: inherited from an enclosing `node --test`, it makes the nested runner refuse to
 * run ("run() is being called recursively") and the suite would report no summary.
 */
export function hermeticTestEnv(parent = process.env) {
  const env = {};
  for (const [k, v] of Object.entries(parent ?? {})) {
    if (v !== undefined && v !== null && !SENSITIVE_ENV.test(k) && k !== "NODE_TEST_CONTEXT") env[k] = String(v);
  }
  return buildChildEnv(env, null, { fleetLiveArmed: false });
}

/** The last column-0 `# tests|suites|pass|fail|cancelled|skipped|todo N` summary of a TAP stream, or null. */
export function parseTapSummary(text) {
  const out = {};
  for (const m of String(text).matchAll(/^# (tests|suites|pass|fail|cancelled|skipped|todo) (\d+)\s*$/gm)) out[m[1]] = Number(m[2]);
  return Number.isInteger(out.tests) && Number.isInteger(out.pass) && Number.isInteger(out.fail) ? out : null;
}

function tailLines(text, n = 8) {
  return String(text).split(/\r?\n/).filter((l) => l.trim()).slice(-n).map((l) => scrubSecrets(l).slice(0, 160));
}

// `node --test` runs each test file in a grandchild, so stopping a suite means stopping the whole process tree:
// taskkill /T on Windows, the child's own process group (spawned detached) elsewhere.
const liveSuites = new Set();

function killTree(child, real) {
  try {
    if (real && Number.isInteger(child.pid)) {
      if (process.platform === "win32") spawnSync("taskkill", ["/pid", String(child.pid), "/T", "/F"], { windowsHide: true, stdio: "ignore", shell: false, timeout: 10_000 });
      else process.kill(-child.pid, "SIGKILL");
      return;
    }
    child.kill("SIGKILL");
  } catch {
    try {
      child.kill("SIGKILL");
    } catch {
      /* already gone */
    }
  }
}

/** Stops every test suite this process started and has not seen exit (process exit / signal hook). */
export function reapSuites() {
  for (const { child, real } of [...liveSuites]) killTree(child, real);
  liveSuites.clear();
}

/** Runs one bot's `node --test` suite. Never throws. */
export function runBotTests(bot, root, { timeoutMs = 300_000, env = process.env, spawnImpl = spawn } = {}) {
  const files = testFilesOf(bot, root);
  const empty = { status: "NO_TESTS", ok: false, exit_code: null, signal: null, files: 0, tests: 0, suites: 0, pass: 0, fail: 0, cancelled: 0, skipped: 0, todo: 0, failure_tail: [] };
  if (files.length === 0) return Promise.resolve(empty);
  return new Promise((resolve) => {
    let child;
    let stdout = "";
    let stderr = "";
    let timedOut = false;
    let settled = false;
    const real = spawnImpl === spawn;
    const entry = { child: null, real };
    const finish = (result) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      liveSuites.delete(entry);
      resolve(result);
    };
    const timer = setTimeout(() => {
      timedOut = true;
      if (child) killTree(child, real);
    }, timeoutMs);
    timer.unref?.();
    try {
      child = spawnImpl(process.execPath, ["--test", "--test-reporter=tap", ...files], {
        cwd: path.join(root, bot.id), env: hermeticTestEnv(env), stdio: ["ignore", "pipe", "pipe"], windowsHide: true, shell: false, detached: real && process.platform !== "win32",
      });
    } catch {
      finish({ ...empty, status: "SPAWN_ERROR", files: files.length, failure_tail: ["spawn failed"] });
      return;
    }
    entry.child = child;
    liveSuites.add(entry);
    child.stdout?.setEncoding("utf8");
    child.stderr?.setEncoding("utf8");
    child.stdout?.on("data", (d) => {
      if (stdout.length < MAX_CAPTURE) stdout += d;
    });
    child.stderr?.on("data", (d) => {
      if (stderr.length < MAX_CAPTURE) stderr += d;
    });
    child.once("error", () => finish({ ...empty, status: "SPAWN_ERROR", files: files.length, failure_tail: ["spawn failed"] }));
    child.once("close", (code, signal) => {
      const s = parseTapSummary(stdout);
      const counts = {
        tests: s?.tests ?? 0, suites: s?.suites ?? 0, pass: s?.pass ?? 0, fail: s?.fail ?? 0, cancelled: s?.cancelled ?? 0, skipped: s?.skipped ?? 0, todo: s?.todo ?? 0,
      };
      const ok = !timedOut && code === 0 && s !== null && counts.fail === 0 && counts.cancelled === 0 && counts.tests > 0;
      const status = timedOut ? "TIMEOUT" : ok ? "PASS" : s === null ? "NO_SUMMARY" : "FAIL";
      finish({ status, ok, exit_code: code ?? null, signal: signal ?? null, files: files.length, ...counts, failure_tail: ok ? [] : tailLines(`${stderr}\n${stdout}`) });
    });
  });
}

// ------------------------------------------------------------------------------------------------------------------
// Live RPC probes (--live-rpc). Read-only by construction: rpcCall() refuses any method outside this list.
// ------------------------------------------------------------------------------------------------------------------
export const READ_ONLY_METHODS = Object.freeze(["eth_chainId", "eth_blockNumber", "getSlot", "sui_getLatestCheckpointSequenceNumber"]);
const READ_ONLY_SET = new Set(READ_ONLY_METHODS);
const HEX_QUANTITY = /^0x(?:0|[1-9a-fA-F][0-9a-fA-F]*)$/;
const MAX_ENDPOINTS_PER_VAR = 4;
const MAX_ENDPOINTS_PER_BOT = 16;
const MAX_RESPONSE_CHARS = 1024 * 1024;

class ProbeFailure extends Error {
  constructor(code) {
    super(code);
    this.name = "ProbeFailure";
    this.code = code;
  }
}

async function postJson(fetchImpl, url, body, timeoutMs) {
  let res;
  try {
    res = await fetchImpl(url, {
      method: "POST",
      headers: { "content-type": "application/json", accept: "application/json" },
      body: JSON.stringify(body),
      redirect: "error",
      signal: AbortSignal.timeout(timeoutMs),
    });
  } catch (e) {
    throw new ProbeFailure(e && (e.name === "TimeoutError" || e.name === "AbortError") ? "TIMEOUT" : "NETWORK");
  }
  if (!res || res.ok !== true) throw new ProbeFailure(Number.isInteger(res?.status) ? `HTTP_${res.status}` : "HTTP_ERROR");
  let text;
  try {
    text = await res.text();
  } catch {
    throw new ProbeFailure("NETWORK");
  }
  if (typeof text !== "string" || text.length > MAX_RESPONSE_CHARS) throw new ProbeFailure("RESPONSE_TOO_LARGE");
  try {
    return JSON.parse(text);
  } catch {
    throw new ProbeFailure("NON_JSON");
  }
}

/** One JSON-RPC call; refuses any method outside READ_ONLY_METHODS before a request is made. */
export async function rpcCall(fetchImpl, url, method, params, id, timeoutMs) {
  if (!READ_ONLY_SET.has(method)) throw new ProbeFailure("METHOD_NOT_READ_ONLY");
  const json = await postJson(fetchImpl, url, { jsonrpc: "2.0", id, method, params }, timeoutMs);
  if (json === null || typeof json !== "object" || Array.isArray(json)) throw new ProbeFailure("BAD_RESPONSE");
  if (json.error !== undefined && json.error !== null) throw new ProbeFailure("RPC_ERROR");
  if (json.id !== id || !Object.hasOwn(json, "result")) throw new ProbeFailure("BAD_RESPONSE");
  return json.result;
}

function hexToDecimal(value, { positive = false } = {}) {
  if (typeof value !== "string" || !HEX_QUANTITY.test(value)) throw new ProbeFailure("BAD_RESULT");
  const n = BigInt(value);
  if (positive && n <= 0n) throw new ProbeFailure("BAD_RESULT");
  return n.toString();
}

function counterToDecimal(value) {
  const n = typeof value === "number" ? (Number.isSafeInteger(value) ? BigInt(value) : null) : typeof value === "string" && /^(?:0|[1-9][0-9]{0,18})$/.test(value) ? BigInt(value) : null;
  if (n === null || n <= 0n) throw new ProbeFailure("BAD_RESULT");
  return n.toString();
}

async function probeEvm(fetchImpl, url, group, timeoutMs) {
  const chain = hexToDecimal(await rpcCall(fetchImpl, url, "eth_chainId", [], 1, timeoutMs), { positive: true });
  if (group.chainId !== null && chain !== String(group.chainId)) throw Object.assign(new ProbeFailure("CHAIN_MISMATCH"), { partial: { chain_id: chain } });
  const block = hexToDecimal(await rpcCall(fetchImpl, url, "eth_blockNumber", [], 2, timeoutMs), { positive: true });
  return { chain_id: chain, block_number: block };
}

async function probeSolana(fetchImpl, url, _group, timeoutMs) {
  const slot = await rpcCall(fetchImpl, url, "getSlot", [], 1, timeoutMs);
  if (typeof slot !== "number") throw new ProbeFailure("BAD_RESULT"); // getSlot answers a JSON number
  return { slot: counterToDecimal(slot) };
}

async function probeSui(fetchImpl, url, _group, timeoutMs) {
  let isGraphql = false;
  try {
    isGraphql = /\/graphql\/?$/i.test(new URL(url).pathname);
  } catch {
    isGraphql = false;
  }
  if (!isGraphql) return { via: "json-rpc", checkpoint: counterToDecimal(await rpcCall(fetchImpl, url, "sui_getLatestCheckpointSequenceNumber", [], 1, timeoutMs)) };
  const json = await postJson(fetchImpl, url, { query: "{ checkpoint { sequenceNumber } }" }, timeoutMs);
  if (json === null || typeof json !== "object" || (Array.isArray(json.errors) && json.errors.length > 0)) throw new ProbeFailure("RPC_ERROR");
  return { via: "graphql", checkpoint: counterToDecimal(json?.data?.checkpoint?.sequenceNumber) };
}

const PROBES = Object.freeze({ evm: probeEvm, solana: probeSolana, sui: probeSui });

/** One endpoint: validate, then probe. Never throws; the result never holds the URL. */
export async function probeEndpoint(fetchImpl, rawUrl, group, varName, timeoutMs = 8000) {
  const v = validateArmedRpcUrl(rawUrl);
  const base = { var: varName, endpoint: v.redacted, kind: group.kind, expected_chain_id: group.chainId === null ? null : String(group.chainId) };
  if (!v.ok) return { ...base, status: "REJECTED", ok: false, failure: `URL_REJECTED:${v.reason}` };
  if (PROBE_PLACEHOLDER.test(rawUrl)) return { ...base, status: "PLACEHOLDER_SKIPPED", ok: true, failure: null };
  try {
    const observed = await PROBES[group.kind](fetchImpl, rawUrl.trim(), group, timeoutMs);
    return { ...base, status: "OK", ok: true, failure: null, ...observed };
  } catch (e) {
    const code = e instanceof ProbeFailure ? e.code : "PROBE_ERROR";
    return { ...base, status: "FAILED", ok: false, failure: code, ...(e && e.partial ? e.partial : {}) };
  }
}

/** Every operator-configured endpoint of one bot. */
export async function probeBotRpc(bot, { env = process.env, fetchImpl, timeoutMs = 8000 } = {}) {
  const urls = [];
  const configuredVars = [];
  let truncated = false;
  for (const group of bot.groups(env)) {
    for (const name of group.vars) {
      const raw = env?.[name];
      if (typeof raw !== "string" || !raw.trim()) continue;
      configuredVars.push(name);
      const parts = [...new Set(raw.split(",").map((s) => s.trim()).filter(Boolean))];
      if (parts.length > MAX_ENDPOINTS_PER_VAR) truncated = true;
      for (const url of parts.slice(0, MAX_ENDPOINTS_PER_VAR)) urls.push({ url, group, name });
    }
  }
  if (urls.length > MAX_ENDPOINTS_PER_BOT) truncated = true;
  const selected = urls.slice(0, MAX_ENDPOINTS_PER_BOT);
  const endpoints = [];
  for (const { url, group, name } of selected) endpoints.push(await probeEndpoint(fetchImpl, url, group, name, timeoutMs));
  const probed = endpoints.filter((e) => e.status === "OK" || e.status === "FAILED" || e.status === "REJECTED");
  const status = selected.length === 0 ? "NO_RPC_CONFIGURED" : probed.length === 0 ? "PLACEHOLDERS_ONLY" : endpoints.every((e) => e.ok) ? "OK" : "FAILED";
  return {
    status,
    ok: status !== "FAILED",
    configured_vars: [...new Set(configuredVars)].sort(),
    endpoints_truncated: truncated,
    endpoints,
    secret_urls: selected.map((s) => s.url),
  };
}

// ------------------------------------------------------------------------------------------------------------------
// Report
// ------------------------------------------------------------------------------------------------------------------
async function mapLimit(items, limit, fn) {
  const out = new Array(items.length);
  let next = 0;
  const workers = Array.from({ length: Math.max(1, Math.min(limit, items.length)) }, async () => {
    for (;;) {
      const i = next++;
      if (i >= items.length) return;
      out[i] = await fn(items[i], i);
    }
  });
  await Promise.all(workers);
  return out;
}

/** Everything in the URLs that must never be printed: userinfo, path and query material. */
export function secretTokensOf(urls) {
  const tokens = new Set();
  for (const raw of urls) {
    let u;
    try {
      u = new URL(String(raw).trim());
    } catch {
      continue;
    }
    for (const t of [u.username, u.password]) if (t.length >= 4) tokens.add(t);
    for (const seg of u.pathname.split("/")) if (seg.length >= 8) tokens.add(seg);
    for (const [, v] of u.searchParams) if (v.length >= 8) tokens.add(v);
    if (u.search.length >= 10) tokens.add(u.search.slice(1));
  }
  return [...tokens];
}

export class ReportLeakError extends Error {
  constructor() {
    super("refused: the report would contain endpoint secret material");
    this.name = "ReportLeakError";
  }
}

// ------------------------------------------------------------------------------------------------------------------
// Wave 41-C next-gen hot-path module soak checks (syntax, zero external deps, zero secrets, hermetic self-check)
// ------------------------------------------------------------------------------------------------------------------
const STATIC_IMPORT_FROM_RE = /^\s*import\s[^;]*?from\s+["']([^"']+)["']/gm;

/** Soak-verifies one Wave 41-C next-gen module in a hermetic disarmed child process. Never writes to disk. */
export function checkNextgenModule(mod, root, { env = process.env, timeoutMs = 30_000 } = {}) {
  const abs = path.join(root, ...mod.file.split("/"));
  const src = readText(abs);
  if (!src.ok) {
    return {
      id: mod.id,
      bot: mod.bot,
      file: mod.file,
      ok: false,
      syntax_ok: false,
      no_secrets: false,
      zero_external_deps: false,
      disarmed_verified: false,
      self_check_ok: false,
      checks_total: 0,
      checks_pass: 0,
      checks_fail: 0,
      failure: `FILE_${src.code}`,
    };
  }

  const secrets = findSecretMaterial(src.text);
  const noSecrets = secrets.length === 0;
  const specifiers = [...src.text.matchAll(STATIC_IMPORT_FROM_RE)].map((m) => m[1]);
  const externalDeps = specifiers.filter((s) => !s.startsWith("node:") && !s.startsWith("./") && !s.startsWith("../"));
  const zeroExternalDeps = externalDeps.length === 0;

  const childEnv = hermeticTestEnv(env);
  const syntaxProc = spawnSync(process.execPath, ["--check", abs], {
    cwd: root, env: childEnv, encoding: "utf8", windowsHide: true, shell: false, timeout: timeoutMs,
  });
  const syntaxOk = !syntaxProc.error && syntaxProc.status === 0;

  let selfCheckOk = false;
  let disarmedVerified = false;
  let checksTotal = 0;
  let checksPass = 0;
  let checksFail = 0;
  let failure = null;

  if (!noSecrets) failure = "SECRET_MATERIAL_DETECTED";
  else if (!zeroExternalDeps) failure = "EXTERNAL_DEPENDENCY_DETECTED";
  else if (!syntaxOk) failure = "SYNTAX_CHECK_FAILED";
  else {
    const runProc = spawnSync(process.execPath, [abs, "--self-check", "--json"], {
      cwd: root, env: childEnv, encoding: "utf8", windowsHide: true, shell: false, timeout: timeoutMs, maxBuffer: MAX_CAPTURE,
    });
    if (runProc.error || runProc.status !== 0) {
      failure = runProc.error ? "SELF_CHECK_SPAWN_ERROR" : "SELF_CHECK_NONZERO_EXIT";
    } else {
      let parsed = null;
      try {
        parsed = JSON.parse(runProc.stdout || "");
      } catch {
        parsed = null;
      }
      if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
        failure = "SELF_CHECK_INVALID_JSON";
      } else {
        checksTotal = Number.isInteger(parsed.checks_total) && parsed.checks_total >= 0 ? parsed.checks_total : 0;
        checksPass = Number.isInteger(parsed.checks_passed) && parsed.checks_passed >= 0 ? parsed.checks_passed : 0;
        checksFail = Number.isInteger(parsed.checks_failed) && parsed.checks_failed >= 0 ? parsed.checks_failed : 0;
        disarmedVerified = parsed.live_armed === false && parsed.live_broadcast_capable === false;
        selfCheckOk = parsed.ok === true && checksTotal > 0 && checksPass === checksTotal && checksFail === 0 && disarmedVerified;
        if (!selfCheckOk) failure = disarmedVerified ? "SELF_CHECK_ASSERTIONS_FAILED" : "SELF_CHECK_NOT_DISARMED";
      }
    }
  }

  const ok = syntaxOk && noSecrets && zeroExternalDeps && disarmedVerified && selfCheckOk;
  return {
    id: mod.id,
    bot: mod.bot,
    file: mod.file,
    ok,
    syntax_ok: syntaxOk,
    no_secrets: noSecrets,
    zero_external_deps: zeroExternalDeps,
    disarmed_verified: disarmedVerified,
    self_check_ok: selfCheckOk,
    checks_total: checksTotal,
    checks_pass: checksPass,
    checks_fail: checksFail,
    failure: ok ? null : failure,
  };
}

/** Soak-verifies all selected Wave 41-C next-gen hot-path modules under `root`. */
export function checkNextgenHotpath(root, { only = null, modules = NEXTGEN_HOTPATH_MODULES, env = process.env, timeoutMs = 30_000 } = {}) {
  const selected = only ? modules.filter((m) => only.has(m.bot)) : [...modules];
  const results = selected.map((mod) => checkNextgenModule(mod, root, { env, timeoutMs }));
  const modulesPass = results.filter((r) => r.ok).length;
  const modulesFail = results.length - modulesPass;
  const checksTotal = results.reduce((n, r) => n + r.checks_total, 0);
  const checksPass = results.reduce((n, r) => n + r.checks_pass, 0);
  const checksFail = results.reduce((n, r) => n + r.checks_fail, 0);
  return {
    ok: modulesFail === 0,
    modules_total: results.length,
    modules_pass: modulesPass,
    modules_fail: modulesFail,
    checks_total: checksTotal,
    checks_pass: checksPass,
    checks_fail: checksFail,
    modules: results,
  };
}

// ------------------------------------------------------------------------------------------------------------------
// Wave 42-C runner-to-hotpath wiring soak checks (proves all 6 runners import & execute Wave 41-C modules)
// ------------------------------------------------------------------------------------------------------------------
function buildRunnerWiringProbeScript(target, root) {
  const runnerUrl = pathToFileURL(path.join(root, ...target.runner.split("/"))).href;
  const hotpathUrl = pathToFileURL(path.join(root, ...target.hotpathModule.split("/"))).href;
  const lines = [
    `import * as runner from ${JSON.stringify(runnerUrl)};`,
    `import * as hotpath from ${JSON.stringify(hotpathUrl)};`,
    `const checks = [];`,
    `const add = (ok) => checks.push(ok === true);`,
    `const exportOk = typeof runner[${JSON.stringify(target.exportName)}] === "function";`,
    `add(exportOk);`,
    `let disarmedOk = false;`,
  ];

  if (target.probeKind === "sol_jito") {
    lines.push(
      `const env0 = { SOL_JITO_LIVE_ARMED: "0" };`,
      `const good = runner.evaluateNextgenShadowBundle({ useBenchmarkFixture: true, borrowLamports: 10_000_000_000n, grossEvLamports: 450_000n, flashLender: "kamino", flashFeePpm: 10n, flashFeeVerified: true, minNetProfitLamports: 25_000n, competitorP75TipLamports: 60_000n, maxTipShareBp: 4_500n, env: env0 });`,
      `add(good.accepted === true && good.v0TxBytes === 758 && good.legacyTxBytes === 1866 && good.broadcastsAttempted === 0);`,
      `const mtuFail = runner.evaluateNextgenShadowBundle({ routeId: "sol_mtu_overflow", instructions: hotpath.BENCHMARK_5HOP_KAMINO_INSTRUCTIONS, altTables: {}, venues: ["raydium_clmm", "orca_whirlpool"], grossEvLamports: 450_000n, env: env0 });`,
      `add(!mtuFail.accepted && mtuFail.failClosed && mtuFail.reasons.includes("SOLANA_MTU_1232_EXCEEDED"));`,
      `const driftFail = runner.evaluateNextgenShadowBundle({ routeId: "sol_drift_block", venues: ["drift_v2", "raydium_clmm"], grossEvLamports: 450_000n, env: env0 });`,
      `add(!driftFail.accepted && driftFail.driftBlocked && driftFail.reasons.includes("DRIFT_HARD_BLOCKED"));`,
      `const zeroBpFail = runner.evaluateNextgenShadowBundle({ routeId: "sol_kamino_0bp", venues: ["raydium_clmm", "orca_whirlpool"], grossEvLamports: 450_000n, flashLender: "kamino", flashFeePpm: 0n, flashFeeVerified: false, env: env0 });`,
      `add(!zeroBpFail.accepted && zeroBpFail.reasons.includes("KAMINO_UNVERIFIED_ZERO_BP_REFUSED"));`,
      `disarmedOk = good.liveArmed === false && good.liveBroadcastCapable === false;`,
    );
  } else if (target.probeKind === "sui_keeper") {
    lines.push(
      `const env0 = { SUI_MEV_LIVE_ARMED: "0" };`,
      `const ptbs = Array.from({ length: 16 }, (_, i) => ({ ptbId: "soak_ptb_" + i, requiredGasBudgetMist: 25_000_000n, ownedObjects: [["vault_" + i, 2n]], sharedObjects: [["pool_" + i, 5n, true]] }));`,
      `const batch = runner.scheduleDryRunPtbWithGasPool({ ptbs, env: env0 });`,
      `add(batch.reservedCount === 16 && batch.distinctGasCoinsLeased === 16 && batch.zeroDoubleSpendVerified === true && batch.broadcastsAttempted === 0);`,
      `const equivPool = runner.scheduleDryRunPtbWithGasPool({ ptbId: "eq_1", requiredGasBudgetMist: 25_000_000n, ownedObjects: [["shared_owned_obj", 4n]], env: env0 });`,
      `const equivHit = runner.scheduleDryRunPtbWithGasPool({ ptbId: "eq_2", requiredGasBudgetMist: 25_000_000n, ownedObjects: [["shared_owned_obj", 4n]], gasPool: equivPool.gasPool, env: env0 });`,
      `add(equivPool.reserved === true && !equivHit.reserved && equivHit.equivocationConflict === true && equivHit.reasons.includes("SUI_OWNED_OBJECT_EQUIVOCATION_CONFLICT"));`,
      `const lowFloor = runner.scheduleDryRunPtbWithGasPool({ ptbId: "low_floor_ptb", requiredGasBudgetMist: 50_000_000n, poolOptions: { coinCount: 4, balancePerCoinMist: 200_000_000n, minCoinBalanceMist: 50_000_000n }, env: env0 });`,
      `add(!lowFloor.reserved && lowFloor.reserveFloorBreached === true && lowFloor.reasons.includes("SUI_POOL_GAS_RESERVE_BELOW_1_SUI_FLOOR"));`,
      `disarmedOk = batch.liveArmed === false && batch.liveBroadcastCapable === false;`,
    );
  } else if (target.probeKind === "meme_jito") {
    lines.push(
      `const env0 = { MEME_JITO_LIVE_ARMED: "0" };`,
      `const nowMs = 1_795_996_800_000;`,
      `const cleanH1 = { nowMs, observedMs: nowMs - 5_000, volumeUsd: "120000", uniqueTraders: 400, baselineVolumePerTraderUsd: "350", circularFlowRatio: "0.02", sharedFunderRatio: "0.05", volumeMultiple: "1.1", holderGrowthRatio: "0.18", roundRepeatRatio: "0.04", perpListed: false };`,
      `const cleanH2 = { nowMs, observedMs: nowMs - 5_000, previousMs: nowMs - 605_000, totalSupply: "1000000000", prevClusterBalance: "40000000", clusterBalance: "40000000", largestWalletBalance: "10000000", perpListed: false, shortOpen: false };`,
      `const okClean = runner.evaluateMemeCandidateWithH1H2Shield({ h1: cleanH1, h2: cleanH2, env: env0 });`,
      `add(okClean.ok === true && okClean.decision === "CLEAN" && okClean.snipeAllowed === true && okClean.broadcastsAttempted === 0);`,
      `const vetoLong = runner.evaluateMemeCandidateWithH1H2Shield({ h1: { ...cleanH1, volumeUsd: "900000", uniqueTraders: 300, baselineVolumePerTraderUsd: "500", circularFlowRatio: "0.38", sharedFunderRatio: "0.55", volumeMultiple: "4.2", holderGrowthRatio: "0.00", roundRepeatRatio: "0.58", perpListed: false }, h2: cleanH2, env: env0 });`,
      `add(vetoLong.ok === true && vetoLong.decision === "VETO_LONG" && vetoLong.snipeAllowed === false);`,
      `const shortPerp = runner.evaluateMemeCandidateWithH1H2Shield({ h1: { ...cleanH1, perpListed: true, enforcementPublishedMs: nowMs - 60_000 }, h2: cleanH2, env: env0 });`,
      `add(shortPerp.ok === true && shortPerp.decision === "SHORT_PERP_CANDIDATE" && shortPerp.snipeAllowed === false && shortPerp.shortPerpCandidate === true);`,
      `const nanFail = runner.evaluateMemeCandidateWithH1H2Shield({ h1: { ...cleanH1, circularFlowRatio: Number.NaN }, h2: cleanH2, env: env0 });`,
      `add(nanFail.ok === false && nanFail.failClosed === true && nanFail.decision === "VETO_LONG" && nanFail.snipeAllowed === false);`,
      `disarmedOk = okClean.liveArmed === false && okClean.liveBroadcastCapable === false;`,
    );
  } else if (target.probeKind === "hypercore_arb") {
    lines.push(
      `const env0 = { HYPERCORE_ARB_LIVE_ARMED: "0" };`,
      `const base = { asset: "HYPE", direction: "DISCOUNT", settlementMode: "COREWRITER_HEDGED_RESIDUAL", evmBlockLatencyMs: 1_000, coreSettlementBlocks: 5, coreBlockLatencyMs: 200, bridgeQueueDelayMs: 3_000, sigma1dBp: 500n, zScale100: 300n, extraJumpCushionBp: 2n, flashPrincipalUsdMicro: 50_000_000_000n, flashFeeUsdMicro: 0n, atomicEvmRepaymentUsdMicro: 50_000_000_000n, residualNotionalUsdMicro: 10_000_000_000n, grossEdgeUsdMicro: 120_000_000n, minNetProfitUsdMicro: 5_000_000n, safetyMarginUsdMicro: 2_000_000n, estimatedGasUnits: 640_000n, gasPriceWei: 100_000_000n, hypeUsdMicro: 25_000_000n, hypeGasReserveWei: 2_000_000_000_000_000_000n, env: env0 };`,
      `const okPlan = runner.evaluateDislocationWithCoreWriterBuffer(base);`,
      `add(okPlan.accepted === true && okPlan.corewriterSettlementMode === "ASYNCHRONOUS" && okPlan.corewriterSingleTxAtomic === false && okPlan.adverseMoveBufferBp === 14n && okPlan.broadcastsAttempted === 0);`,
      `const atomicRefused = runner.evaluateDislocationWithCoreWriterBuffer({ ...base, assumeAtomicSettlement: true });`,
      `add(!atomicRefused.accepted && atomicRefused.reasons.includes("COREWRITER_NON_ATOMIC_INSTANT_SETTLEMENT_REFUSED"));`,
      `const gasCapRefused = runner.evaluateDislocationWithCoreWriterBuffer({ ...base, estimatedGasUnits: 2_800_000n });`,
      `add(!gasCapRefused.accepted && gasCapRefused.reasons.includes("HYPEREVM_SMALL_BLOCK_2_7M_GAS_CAP_EXCEEDED"));`,
      `const hypeFloorRefused = runner.evaluateDislocationWithCoreWriterBuffer({ ...base, hypeGasReserveWei: 400_000_000_000_000_000n });`,
      `add(!hypeFloorRefused.accepted && hypeFloorRefused.reasons.includes("HYPE_GAS_RESERVE_BELOW_FLOOR"));`,
      `disarmedOk = okPlan.liveArmed === false && okPlan.liveBroadcastCapable === false;`,
    );
  } else if (target.probeKind === "keepers_evm") {
    lines.push(
      `const env0 = { KEEPER_LIVE_ARMED: "0" };`,
      `const nowMs = 1_795_996_800_000;`,
      `const revmGood = { simEngine: "local_revm", simReverted: false, simulatedGasUsed: 260_000n, gasSafetyCeiling: 500_000n, gasPriceWei: 15_000_000_000n, builderTipWei: 4_000_000_000_000_000n, grossProfitWei: 25_000_000_000_000_000n, flashLoanFeeWei: 1_000_000_000_000_000n, safetyMarginWei: 1_000_000_000_000_000n, expectedOutAmount: 1_000_000_000n, simulatedOutAmount: 999_500_000n, minOutAmount: 995_000_000n, simStateBlock: 22_000_100, headBlock: 22_000_100, simTsMs: nowMs - 40, nowMs };`,
      `const ethPlan = runner.planKeeperBundleWithNextgenRouter({ chain: "ethereum", revm: revmGood, expectedNetProfitWei: 20_000_000_000_000_000n, estimatedGasUnits: 260_000n, env: env0 });`,
      `add(ethPlan.accepted === true && ethPlan.routePlan.builderCount === 4 && ethPlan.publicMempoolAllowed === false && ethPlan.broadcastsAttempted === 0);`,
      `const basePlan = runner.planKeeperBundleWithNextgenRouter({ chain: "base", revm: revmGood, expectedNetProfitWei: 8_000_000_000_000_000n, estimatedGasUnits: 260_000n, flashblocksElapsedMs: 55, rpcRttMs: 18, env: env0 });`,
      `add(basePlan.accepted === true && basePlan.inclusionPath === "BASE_200MS_FLASHBLOCKS");`,
      `const revmFail = runner.planKeeperBundleWithNextgenRouter({ chain: "ethereum", revm: { ...revmGood, simReverted: true }, expectedNetProfitWei: 20_000_000_000_000_000n, estimatedGasUnits: 260_000n, env: env0 });`,
      `add(!revmFail.accepted && revmFail.reasons.includes("REVM_SIMULATION_REVERTED"));`,
      `const arbNeg = runner.planKeeperBundleWithNextgenRouter({ chain: "arbitrum", revm: revmGood, expectedNetProfitWei: 12_000_000_000_000_000n, expressLaneBidWei: 11_000_000_000_000_000n, env: env0 });`,
      `add(!arbNeg.accepted && arbNeg.routePlan.negativeEvRefused === true);`,
      `disarmedOk = ethPlan.liveArmed === false && ethPlan.liveBroadcastCapable === false;`,
    );
  } else if (target.probeKind === "fleet_supervisor") {
    lines.push(
      `const clean = await runner.auditFleetNextgenReadiness({ root: ${JSON.stringify(root)}, env: {} });`,
      `add(clean.ok === true && clean.allBotsDisarmedVerified === true && clean.tailscaleOnlyVerified === true && clean.manifestSealVerified === true && clean.totalLaneABots === 10);`,
      `const badBind = await runner.auditFleetNextgenReadiness({ root: ${JSON.stringify(root)}, regionOverrides: { tokyo_hl_hyperevm: { bindAddress: "0.0.0.0" } }, env: {} });`,
      `add(!badBind.ok && badBind.tailscaleOnlyVerified === false);`,
      `const badArm = await runner.auditFleetNextgenReadiness({ root: ${JSON.stringify(root)}, env: { SOL_JITO_LIVE_ARMED: "1" } });`,
      `add(!badArm.ok && badArm.allBotsDisarmedVerified === false);`,
      `disarmedOk = clean.liveArmed === false && clean.liveBroadcastCapable === false;`,
    );
  } else if (target.probeKind === "evm_hidden_edges") {
    lines.push(
      `const env0 = { HIDDEN_EDGES_LIVE_ARMED: "0" };`,
      `const nowMs = 1_795_996_800_000;`,
      `const revmGood = { simEngine: "local_revm", simReverted: false, simulatedGasUsed: 280_000n, gasSafetyCeiling: 500_000n, gasPriceWei: 15_000_000_000n, builderTipWei: 3_000_000_000_000_000n, flashFeeWei: 800_000_000_000_000n, grossProfitWei: 20_000_000_000_000_000n, safetyMarginWei: 2_000_000_000_000_000n, simStateBlock: 22_000_500, headBlock: 22_000_500, simTsMs: nowMs - 40, nowMs };`,
      `const ethOk = runner.evaluateHiddenEdgeWithRevmGate({ chain: "ethereum", protocol: "euler_evc", opportunityKind: "liquidation", revm: revmGood, env: env0 });`,
      `add(ethOk.accepted === true && ethOk.runnerWired === true && ethOk.builderCount === 4 && ethOk.publicMempoolAllowed === false && ethOk.zeroMempoolLeakage === true && ethOk.broadcastsAttempted === 0);`,
      `const baseOk = runner.evaluateHiddenEdgeWithRevmGate({ chain: "base", protocol: "morpho_preliq", opportunityKind: "preliquidation", revm: { ...revmGood, gasPriceWei: 50_000_000n }, flashblocksElapsedMs: 55, rpcRttMs: 15, env: env0 });`,
      `add(baseOk.accepted === true && baseOk.inclusionPath === "BASE_200MS_FLASHBLOCKS");`,
      `const revFail = runner.evaluateHiddenEdgeWithRevmGate({ chain: "ethereum", protocol: "firepit", opportunityKind: "firepit_release", revm: { ...revmGood, simReverted: true }, env: env0 });`,
      `add(!revFail.accepted && revFail.reasons.includes("REVM_SIMULATION_REVERTED"));`,
      `const staleFail = runner.evaluateHiddenEdgeWithRevmGate({ chain: "ethereum", protocol: "morpho_preliq", opportunityKind: "preliquidation", revm: { ...revmGood, simStateBlock: 22_000_499 }, env: env0 });`,
      `add(!staleFail.accepted && staleFail.reasons.includes("STALE_SIMULATION_BLOCK"));`,
      `disarmedOk = ethOk.liveArmed === false && ethOk.liveBroadcastCapable === false;`,
    );
  } else if (target.probeKind === "univ4_fluid") {
    lines.push(
      `const env0 = { UNIV4_FLUID_LIVE_ARMED: "0" };`,
      `const nowMs = 1_795_996_800_000;`,
      `const hookAddr = "0x" + "12".repeat(20);`,
      `const revmGood = { chain: "base", simEngine: "local_revm", simReverted: false, simulatedGasUsed: 240_000n, gasSafetyCeiling: 500_000n, gasPriceWei: 100_000_000n, builderTipWei: 0n, grossProfitWei: 15_000_000_000_000_000n, flashFeeWei: 0n, safetyMarginWei: 1_000_000_000_000_000n, expectedOutAmount: 1_000_000_000n, simulatedOutAmount: 999_000_000n, minOutAmount: 992_000_000n, simStateBlock: 25_000_100, headBlock: 25_000_100, simTsMs: nowMs - 30, nowMs, feeOnTransferOrHookBp: 20n };`,
      `const okGate = runner.evaluateUniv4FluidWithHookOevGate({ hook: { hookAddress: hookAddr, hasHook: true, hookVerified: true, dynamicHookFeeBp: 25n, feeOnTransferBp: 15n }, oev: { auctionId: "soak-oev", grossEdgeUsdMicros: 500_000_000n, gasCostUsdMicros: 2_000_000n, proposedBidUsdMicros: 300_000_000n, competitorCount: 4n, oracleTimestampMs: BigInt(nowMs - 200), nowMs: BigInt(nowMs) }, revm: revmGood, requireOev: true, env: env0 });`,
      `add(okGate.accepted === true && okGate.runnerWired === true && okGate.broadcastsAttempted === 0);`,
      `const over50 = runner.evaluateUniv4FluidWithHookOevGate({ hook: { hookAddress: hookAddr, hasHook: true, hookVerified: true, dynamicHookFeeBp: 35n, feeOnTransferBp: 16n }, revm: revmGood, env: env0 });`,
      `add(!over50.accepted && over50.reasons.includes("UNIV4_HOOK_SLIPPAGE_EXCEEDS_50BP_CAP"));`,
      `const unverifiedHook = runner.evaluateUniv4FluidWithHookOevGate({ hook: { hookAddress: hookAddr, hasHook: true, hookVerified: false, dynamicHookFeeBp: 5n }, revm: revmGood, env: env0 });`,
      `add(!unverifiedHook.accepted && unverifiedHook.reasons.includes("UNVERIFIED_UNIV4_HOOK_REFUSED"));`,
      `const negOev = runner.evaluateUniv4FluidWithHookOevGate({ hook: { hasHook: false }, oev: { auctionId: "soak-neg", grossEdgeUsdMicros: 100_000_000n, gasCostUsdMicros: 5_000_000n, proposedBidUsdMicros: 90_000_000n, revertLossUsdMicros: 10_000_000n, competitorCount: 5n, oracleTimestampMs: BigInt(nowMs - 200), nowMs: BigInt(nowMs) }, revm: revmGood, requireOev: true, env: env0 });`,
      `add(!negOev.accepted && negOev.oevNegativeEvRefused === true && negOev.reasons.includes("REDSTONE_OEV_NEGATIVE_EV_BID_REFUSED"));`,
      `disarmedOk = okGate.liveArmed === false && okGate.liveBroadcastCapable === false;`,
    );
  } else if (target.probeKind === "oracle_rebase") {
    lines.push(
      `const env0 = { ORACLE_REBASE_LIVE_ARMED: "0" };`,
      `const nowMs = 1_795_996_800_000;`,
      `const pythOk = { price: 320_000_000_000n, conf: 200_000_000n, expo: -8, publishTimeMs: nowMs - 300 };`,
      `const clOk = { answer: 320_050_000_000n, decimals: 8, roundId: 100n, answeredInRound: 100n, updatedAtMs: nowMs - 5_000 };`,
      `const revmGood = { chain: "ethereum", simEngine: "local_revm", simReverted: false, simulatedGasUsed: 300_000n, gasSafetyCeiling: 600_000n, gasPriceWei: 12_000_000_000n, builderTipWei: 2_000_000_000_000_000n, grossProfitWei: 18_000_000_000_000_000n, flashFeeWei: 500_000_000_000_000n, safetyMarginWei: 1_000_000_000_000_000n, simStateBlock: 22_000_800, headBlock: 22_000_800, simTsMs: nowMs - 30, nowMs };`,
      `const good = runner.evaluateOracleRebaseWithLatencyGate({ oracle: { pyth: pythOk, chainlink: clOk, nowMs }, pendle: { marketId: "soak-pendle", asset: "USDE", ptImpliedFixedApyBp: 1_250n, underlyingFloatingApyBp: 950n, daysToMaturity: 90n, liquidityUsdMicro: 5_000_000_000_000n }, revm: revmGood, env: env0 });`,
      `add(good.accepted === true && good.runnerWired === true && good.pendleGate.netSpreadBp === 260n && good.broadcastsAttempted === 0);`,
      `const stalePyth = runner.evaluateOracleRebaseWithLatencyGate({ oracle: { pyth: { ...pythOk, publishTimeMs: nowMs - 10_000 }, nowMs }, revm: revmGood, env: env0 });`,
      `add(!stalePyth.accepted && stalePyth.reasons.includes("PYTH_STALE_ORACLE_TIMESTAMP"));`,
      `const wideConf = runner.evaluateOracleRebaseWithLatencyGate({ oracle: { pyth: { ...pythOk, conf: 2_500_000_000n }, nowMs }, revm: revmGood, env: env0 });`,
      `add(!wideConf.accepted && wideConf.reasons.includes("PYTH_WIDE_CONFIDENCE_INTERVAL"));`,
      `const revFail = runner.evaluateOracleRebaseWithLatencyGate({ oracle: { pyth: pythOk, nowMs }, revm: { ...revmGood, simReverted: true }, env: env0 });`,
      `add(!revFail.accepted && revFail.reasons.includes("REVM_SIMULATION_REVERTED"));`,
      `disarmedOk = good.liveArmed === false && good.liveBroadcastCapable === false;`,
    );
  } else if (target.probeKind === "pga_gas_optimizer") {
    lines.push(
      `const env0 = { PGA_LIVE_ARMED: "0" };`,
      `const good = runner.calibrateMultiChainNextgenGas({ base: { baseFeeWei: 20_000_000n, observedPriorityTipsWei: [2_000_000n, 5_000_000n, 15_000_000n, 35_000_000n], estGas: 300_000n, grossProfitWei: 10_000_000_000_000_000n, minNetProfitWei: 1_000_000_000_000_000n, flashblocksElapsedMs: 45, rpcRttMs: 18 }, arbitrum: { expectedNetProfitWei: 12_000_000_000_000_000n, expressLaneBidWei: 3_000_000_000_000_000n, maxBidShareBp: 3_500n }, env: env0 });`,
      `add(good.ok === true && good.runnerWired === true && good.baseFlashblocks.inclusionPath === "BASE_200MS_FLASHBLOCKS" && good.arbitrumTimeboost.inclusionPath === "ARBITRUM_TIMEBOOST_EXPRESS_LANE" && good.broadcastsAttempted === 0);`,
      `const negEv = runner.calibrateMultiChainNextgenGas({ arbitrum: { expectedNetProfitWei: 12_000_000_000_000_000n, expressLaneBidWei: 11_000_000_000_000_000n, maxBidShareBp: 3_500n }, env: env0 });`,
      `add(!negEv.ok && negEv.arbitrumTimeboost.negativeEvRefused === true && negEv.reasons.includes("TIMEBOOST_NEGATIVE_EV_BID_REFUSED"));`,
      `const fcfs = runner.calibrateMultiChainNextgenGas({ arbitrum: { expectedNetProfitWei: 12_000_000_000_000_000n, expressLaneBidWei: 7_000_000_000_000_000n, maxBidShareBp: 3_500n }, env: env0 });`,
      `add(fcfs.ok === true && fcfs.arbitrumTimeboost.inclusionPath === "ARBITRUM_STANDARD_FCFS" && fcfs.arbitrumTimeboost.plannedBidWei === 0n);`,
      `const lateFb = runner.calibrateMultiChainNextgenGas({ base: { baseFeeWei: 20_000_000n, estGas: 300_000n, grossProfitWei: 10_000_000_000_000_000n, flashblocksElapsedMs: 190, rpcRttMs: 25 }, env: env0 });`,
      `add(!lateFb.ok && lateFb.reasons.includes("BASE_FLASHBLOCKS_200MS_WINDOW_MISSED"));`,
      `disarmedOk = good.liveArmed === false && good.liveBroadcastCapable === false;`,
    );
  } else if (target.probeKind === "stablecoin_depeg") {
    lines.push(
      `const env0 = { STABLE_DEPEG_LIVE_ARMED: "0" };`,
      `const nowMs = 1_795_996_800_000;`,
      // Wave 58: the gate has no default-safe flags; a verified caller passes every safety flag explicitly
      `const VERIFIED = { isBacked: true, isAlgorithmic: false, railActive: true, redemptionPaused: false, railFrozen: false, redemptionContractVerified: true, backingRatioBps: 10_000n, redemptionCapacityUsdMicro: 1_000_000_000_000n };`,
      `const skyOk = runner.evaluateDepegWithRedemptionGate({ ...VERIFIED, asset: "DAI", redemptionRail: "SKY_PSM", parDiscountBps: 80n, gasBps: 3n, swapFeeBps: 5n, redemptionFeeBps: 0n, timeValueBps: 2n, counterpartyHaircutBps: 5n, minNetEdgeBps: 15n, observedMs: nowMs - 1_000, nowMs, env: env0 });`,
      `add(skyOk.accepted === true && skyOk.runnerWired === true && skyOk.netEdgeBps === 65n && skyOk.broadcastsAttempted === 0);`,
      `const ustFail = runner.evaluateDepegWithRedemptionGate({ asset: "UST", redemptionRail: "ALGO_BURN", backingModel: "ALGORITHMIC", isBacked: false, isAlgorithmic: true, parDiscountBps: 3_000n, env: env0 });`,
      `add(!ustFail.accepted && ustFail.hardKnifeCatchBlocked === true && ustFail.reasons.includes("ALGORITHMIC_OR_UNBACKED_STABLECOIN_HARD_REFUSED"));`,
      `const pausedFail = runner.evaluateDepegWithRedemptionGate({ asset: "USDC", redemptionRail: "CIRCLE_USDC", redemptionPaused: true, parDiscountBps: 200n, env: env0 });`,
      `add(!pausedFail.accepted && pausedFail.hardKnifeCatchBlocked === true && pausedFail.reasons.includes("REDEMPTION_RAIL_PAUSED_OR_INACTIVE"));`,
      `const thinFail = runner.evaluateDepegWithRedemptionGate({ asset: "USDe", redemptionRail: "ETHENA_MINT_REDEEM", parDiscountBps: 45n, gasBps: 5n, swapFeeBps: 5n, redemptionFeeBps: 10n, timeValueBps: 5n, counterpartyHaircutBps: 25n, minNetEdgeBps: 15n, env: env0 });`,
      `add(!thinFail.accepted && thinFail.reasons.includes("NET_EDGE_BPS_AT_OR_BELOW_MIN"));`,
      `disarmedOk = skyOk.liveArmed === false && skyOk.liveBroadcastCapable === false;`,
    );
  }

  lines.push(
    `const pass = checks.filter(Boolean).length;`,
    `const fail = checks.length - pass;`,
    `process.stdout.write(JSON.stringify({ ok: exportOk && disarmedOk && fail === 0 && checks.length > 0, export_verified: exportOk, disarmed_verified: disarmedOk, checks_total: checks.length, checks_pass: pass, checks_fail: fail }));`,
  );
  return lines.join("\n");
}

/** Verifies one runner imports and executes its corresponding Wave 41-C hot-path module end-to-end. */
export function checkRunnerHotpathTarget(target, root, { env = process.env, timeoutMs = 30_000 } = {}) {
  const runnerAbs = path.join(root, ...target.runner.split("/"));
  const moduleBasename = path.basename(target.hotpathModule);
  const src = readText(runnerAbs);
  if (!src.ok) {
    return {
      id: target.id,
      bot: target.bot,
      runner: target.runner,
      hotpath_module: target.hotpathModule,
      export_name: target.exportName,
      ok: false,
      source_wired: false,
      syntax_ok: false,
      export_verified: false,
      disarmed_verified: false,
      checks_total: 0,
      checks_pass: 0,
      checks_fail: 0,
      failure: `RUNNER_FILE_${src.code}`,
    };
  }

  const sourceWired = src.text.includes(moduleBasename);
  const childEnv = hermeticTestEnv(env);
  const syntaxProc = spawnSync(process.execPath, ["--check", runnerAbs], {
    cwd: root, env: childEnv, encoding: "utf8", windowsHide: true, shell: false, timeout: timeoutMs,
  });
  const syntaxOk = !syntaxProc.error && syntaxProc.status === 0;

  let exportVerified = false;
  let disarmedVerified = false;
  let checksTotal = 0;
  let checksPass = 0;
  let checksFail = 0;
  let probeOk = false;
  let failure = null;

  if (!sourceWired) failure = "HOTPATH_MODULE_NOT_WIRED_IN_RUNNER";
  else if (!syntaxOk) failure = "RUNNER_SYNTAX_CHECK_FAILED";
  else {
    const script = buildRunnerWiringProbeScript(target, root);
    const probeProc = spawnSync(process.execPath, ["--input-type=module", "-e", script], {
      cwd: root, env: childEnv, encoding: "utf8", windowsHide: true, shell: false, timeout: timeoutMs, maxBuffer: MAX_CAPTURE,
    });
    if (probeProc.error || probeProc.status !== 0) {
      failure = probeProc.error ? "WIRING_PROBE_SPAWN_ERROR" : "WIRING_PROBE_NONZERO_EXIT";
    } else {
      let parsed = null;
      try {
        parsed = JSON.parse(probeProc.stdout || "");
      } catch {
        parsed = null;
      }
      if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
        failure = "WIRING_PROBE_INVALID_JSON";
      } else {
        exportVerified = parsed.export_verified === true;
        disarmedVerified = parsed.disarmed_verified === true;
        checksTotal = Number.isInteger(parsed.checks_total) && parsed.checks_total >= 0 ? parsed.checks_total : 0;
        checksPass = Number.isInteger(parsed.checks_pass) && parsed.checks_pass >= 0 ? parsed.checks_pass : 0;
        checksFail = Number.isInteger(parsed.checks_fail) && parsed.checks_fail >= 0 ? parsed.checks_fail : 0;
        probeOk = parsed.ok === true && exportVerified && disarmedVerified && checksTotal > 0 && checksPass === checksTotal && checksFail === 0;
        if (!probeOk) {
          failure = !exportVerified ? "WIRING_EXPORT_MISSING" : !disarmedVerified ? "WIRING_NOT_DISARMED" : "WIRING_PROBE_ASSERTIONS_FAILED";
        }
      }
    }
  }

  const ok = sourceWired && syntaxOk && exportVerified && disarmedVerified && probeOk;
  return {
    id: target.id,
    bot: target.bot,
    runner: target.runner,
    hotpath_module: target.hotpathModule,
    export_name: target.exportName,
    ok,
    source_wired: sourceWired,
    syntax_ok: syntaxOk,
    export_verified: exportVerified,
    disarmed_verified: disarmedVerified,
    checks_total: checksTotal,
    checks_pass: checksPass,
    checks_fail: checksFail,
    failure: ok ? null : failure,
  };
}

/** Soak-verifies runner-to-hotpath wiring across all selected Wave 42-C targets under `root`. */
export function checkRunnerHotpathWiring(root, { only = null, targets = RUNNER_HOTPATH_WIRING_TARGETS, env = process.env, timeoutMs = 30_000 } = {}) {
  const selected = only ? targets.filter((t) => only.has(t.bot)) : [...targets];
  const results = selected.map((target) => checkRunnerHotpathTarget(target, root, { env, timeoutMs }));
  const runnersPass = results.filter((r) => r.ok).length;
  const runnersFail = results.length - runnersPass;
  const checksTotal = results.reduce((n, r) => n + r.checks_total, 0);
  const checksPass = results.reduce((n, r) => n + r.checks_pass, 0);
  const checksFail = results.reduce((n, r) => n + r.checks_fail, 0);
  return {
    ok: runnersFail === 0,
    runners_total: results.length,
    runners_pass: runnersPass,
    runners_fail: runnersFail,
    checks_total: checksTotal,
    checks_pass: checksPass,
    checks_fail: checksFail,
    runners: results,
  };
}

/** Build the soak report. `deps`: root, env, fetchImpl, runTests, catalog, nextgenModules, runnerHotpathTargets. */
export async function buildReport(opts = {}, deps = {}) {
  const root = path.resolve(deps.root ?? opts.root ?? DEFAULT_ROOT);
  const env = deps.env ?? process.env;
  const fetchImpl = deps.fetchImpl ?? globalThis.fetch;
  const catalog = deps.catalog ?? BOTS;
  const only = opts.only ? new Set(opts.only) : null;
  const selected = catalog.filter((b) => !only || only.has(b.id));
  const jobs = opts.jobs ?? 4;
  const testTimeoutMs = opts.timeoutMs ?? 300_000;
  const rpcTimeoutMs = opts.rpcTimeoutMs ?? 8000;
  const runTests = deps.runTests ?? ((bot) => runBotTests(bot, root, { timeoutMs: testTimeoutMs, env }));
  const catalogCheck = deps.catalog ? null : checkCatalogSync();
  const nextgenHotpath =
    !deps.catalog || deps.nextgenModules
      ? checkNextgenHotpath(root, { only, modules: deps.nextgenModules ?? NEXTGEN_HOTPATH_MODULES, env, timeoutMs: Math.min(testTimeoutMs, 30_000) })
      : null;
  const runnerHotpathWiring =
    !deps.catalog || deps.runnerHotpathTargets
      ? checkRunnerHotpathWiring(root, { only, targets: deps.runnerHotpathTargets ?? RUNNER_HOTPATH_WIRING_TARGETS, env, timeoutMs: Math.min(testTimeoutMs, 30_000) })
      : null;

  const staticResults = selected.map((bot) => checkBotStatic(bot, root));
  const testResults = opts.runTests ? await mapLimit(selected, jobs, (bot) => runTests(bot)) : selected.map(() => null);
  const rpcRaw = opts.liveRpc ? await mapLimit(selected, jobs, (bot) => probeBotRpc(bot, { env, fetchImpl, timeoutMs: rpcTimeoutMs })) : selected.map(() => null);
  const secretUrls = rpcRaw.flatMap((r) => r?.secret_urls ?? []);

  const bots = selected.map((bot, i) => {
    const rpc = rpcRaw[i] ? (({ secret_urls, ...rest }) => rest)(rpcRaw[i]) : null;
    const tests = testResults[i];
    return {
      id: bot.id,
      host_profile: bot.host,
      arming_key: bot.armedKey,
      static: staticResults[i],
      tests,
      rpc,
      ok: staticResults[i].ok && (tests ? tests.ok === true : true) && (rpc ? rpc.ok === true : true),
    };
  });

  const sum = (f) => bots.reduce((n, b) => n + f(b), 0);
  const warnings = [];
  const rpcBots = bots.filter((b) => b.rpc);
  if (opts.liveRpc && rpcBots.length > 0 && rpcBots.every((b) => b.rpc.status === "NO_RPC_CONFIGURED" || b.rpc.status === "PLACEHOLDERS_ONLY")) warnings.push("LIVE_RPC_NO_ENDPOINTS_CONFIGURED");
  if (catalogCheck && !catalogCheck.ok) warnings.push(...catalogCheck.problems);
  if (nextgenHotpath && !nextgenHotpath.ok) {
    for (const m of nextgenHotpath.modules) if (!m.ok) warnings.push(`NEXTGEN_MODULE_FAILED:${m.id}:${m.failure}`);
  }
  if (runnerHotpathWiring && !runnerHotpathWiring.ok) {
    for (const r of runnerHotpathWiring.runners) if (!r.ok) warnings.push(`RUNNER_HOTPATH_WIRING_FAILED:${r.id}:${r.failure}`);
  }
  const summary = {
    bots: bots.length,
    static_pass: bots.filter((b) => b.static.ok).length,
    static_fail: bots.filter((b) => !b.static.ok).length,
    tests_requested: opts.runTests === true,
    test_suites_pass: bots.filter((b) => b.tests?.ok === true).length,
    test_suites_fail: bots.filter((b) => b.tests && b.tests.ok !== true).length,
    tests_total: sum((b) => b.tests?.tests ?? 0),
    tests_pass: sum((b) => b.tests?.pass ?? 0),
    tests_fail: sum((b) => b.tests?.fail ?? 0),
    rpc_requested: opts.liveRpc === true,
    rpc_endpoints_ok: sum((b) => b.rpc?.endpoints.filter((e) => e.status === "OK").length ?? 0),
    rpc_endpoints_failed: sum((b) => b.rpc?.endpoints.filter((e) => !e.ok).length ?? 0),
    rpc_endpoints_skipped: sum((b) => b.rpc?.endpoints.filter((e) => e.status === "PLACEHOLDER_SKIPPED").length ?? 0),
    rpc_bots_unconfigured: rpcBots.filter((b) => b.rpc.status === "NO_RPC_CONFIGURED" || b.rpc.status === "PLACEHOLDERS_ONLY").length,
  };
  const verdict =
    bots.length > 0 &&
    bots.every((b) => b.ok) &&
    (catalogCheck === null || catalogCheck.ok) &&
    (nextgenHotpath === null || nextgenHotpath.ok) &&
    (runnerHotpathWiring === null || runnerHotpathWiring.ok)
      ? "PASS"
      : "FAIL";
  const report = scrubDeep({
    schema: SCHEMA,
    harness_version: HARNESS_VERSION,
    node: process.version,
    modes: { static: true, run_tests: opts.runTests === true, live_rpc: opts.liveRpc === true },
    catalog: catalogCheck ?? { ok: true, problems: [], harness_bots: catalog.length, fleet_bots: null, excluded: [] },
    ...(nextgenHotpath ? { nextgen_hotpath: nextgenHotpath } : {}),
    ...(runnerHotpathWiring ? { runner_hotpath_wiring: runnerHotpathWiring } : {}),
    summary,
    verdict,
    warnings,
    bots,
  });
  const text = JSON.stringify(report, null, 2);
  for (const token of secretTokensOf(secretUrls)) if (text.includes(token)) throw new ReportLeakError();
  return report;
}

export function renderText(report) {
  const rows = report.bots.map((b) => {
    const t = b.tests ? `${b.tests.status} ${b.tests.pass}/${b.tests.tests}` : "-";
    const r = b.rpc ? b.rpc.status : "-";
    return [b.id, b.host_profile, b.static.ok ? "PASS" : "FAIL", t, r, b.ok ? "ok" : "FAILED"];
  });
  const head = ["bot", "host", "static", "tests", "live-rpc", "result"];
  const widths = head.map((h, i) => Math.max(h.length, ...rows.map((r) => r[i].length)));
  const line = (cols) => cols.map((c, i) => c.padEnd(widths[i])).join("  ").trimEnd();
  const s = report.summary;
  const out = [`${report.schema} ${report.harness_version} (node ${report.node})`, line(head), ...rows.map(line)];
  for (const b of report.bots) {
    for (const c of b.static.checks) if (!c.ok) out.push(`  ${b.id}: static ${c.id}: ${c.detail}`);
    if (b.tests && !b.tests.ok) for (const l of b.tests.failure_tail) out.push(`  ${b.id}: tests: ${l}`);
    if (b.rpc) for (const e of b.rpc.endpoints) if (!e.ok) out.push(`  ${b.id}: rpc ${e.var} ${e.endpoint}: ${e.failure}`);
  }
  const ng = report.nextgen_hotpath;
  if (ng && ng.modules_total > 0) {
    for (const m of ng.modules) if (!m.ok) out.push(`  nextgen ${m.id}: ${m.failure}`);
    out.push(`nextgen hot-path ${ng.modules_pass}/${ng.modules_total} modules (${ng.checks_pass}/${ng.checks_total} checks, ${ng.checks_fail} failed)`);
  }
  const rw = report.runner_hotpath_wiring;
  if (rw && rw.runners_total > 0) {
    for (const r of rw.runners) if (!r.ok) out.push(`  wiring ${r.id}: ${r.failure}`);
    out.push(`runner hot-path wiring ${rw.runners_pass}/${rw.runners_total} runners (${rw.checks_pass}/${rw.checks_total} checks, ${rw.checks_fail} failed)`);
  }
  out.push(
    `static ${s.static_pass}/${s.bots}`
      + (s.tests_requested ? `, test suites ${s.test_suites_pass}/${s.bots} (${s.tests_pass}/${s.tests_total} tests, ${s.tests_fail} failed)` : ", tests not run (use --run-tests)")
      + (s.rpc_requested ? `, rpc ${s.rpc_endpoints_ok} ok / ${s.rpc_endpoints_failed} failed / ${s.rpc_endpoints_skipped} skipped` : ", live rpc not probed (use --live-rpc)"),
  );
  for (const w of report.warnings) out.push(`warning: ${w}`);
  out.push(`verdict: ${report.verdict}`);
  return `${out.join("\n")}\n`;
}

// ------------------------------------------------------------------------------------------------------------------
// CLI
// ------------------------------------------------------------------------------------------------------------------
export const USAGE = `usage: node deploy/soak_all_bots.mjs [--run-tests] [--live-rpc] [--json] [--root DIR] [--only id,id] [--timeout-ms N] [--rpc-timeout-ms N] [--jobs N] [--help]
  (default)        static readiness of the ten Lane A bots: disarmed env.example / package.json, no secrets, runner present
  --run-tests      also run every bot's node --test suite (hermetic environment) and report exact pass / fail counts
  --live-rpc       also probe the read-only RPC endpoints set in this shell's bot variables (https or loopback http only)
  --json           print the apex.bot_soak_report.v1 JSON instead of the table
  --root DIR       repository root (default: the parent of deploy/)
  --only a,b       restrict to these bot ids
  --timeout-ms N   per-suite test timeout (default 300000)   --rpc-timeout-ms N  per-request timeout (default 8000)   --jobs N  parallelism (default 4)
Never signs or sends: live probes issue only eth_chainId, eth_blockNumber, getSlot and sui_getLatestCheckpointSequenceNumber (or a GraphQL checkpoint query).
Exit: 0 pass, 1 a check failed, 2 usage error.`;

class UsageError extends Error {
  constructor(message) {
    super(message);
    this.name = "UsageError";
  }
}

export function parseArgs(argv, catalog = BOTS) {
  const out = { runTests: false, liveRpc: false, json: false, root: null, only: null, timeoutMs: 300_000, rpcTimeoutMs: 8000, jobs: 4, help: false };
  const intArg = (name, v, lo, hi) => {
    if (v === undefined || !/^[0-9]{1,9}$/.test(v) || Number(v) < lo || Number(v) > hi) throw new UsageError(`${name} needs an integer in [${lo}, ${hi}]`);
    return Number(v);
  };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a === "--help" || a === "-h") out.help = true;
    else if (a === "--run-tests") out.runTests = true;
    else if (a === "--live-rpc") out.liveRpc = true;
    else if (a === "--json") out.json = true;
    else if (a === "--root" || a === "--only") {
      const v = argv[++i];
      if (v === undefined || v.startsWith("--")) throw new UsageError(`${a} needs a value`);
      if (a === "--root") out.root = v;
      else {
        out.only = v.split(",").map((s) => s.trim()).filter(Boolean);
        for (const id of out.only) if (!catalog.some((b) => b.id === id)) throw new UsageError(`--only names an unknown bot: ${scrubSecrets(id).slice(0, 60)}`);
        if (out.only.length === 0) throw new UsageError("--only needs at least one bot id");
      }
    } else if (a === "--timeout-ms") out.timeoutMs = intArg(a, argv[++i], 1000, 1_800_000);
    else if (a === "--rpc-timeout-ms") out.rpcTimeoutMs = intArg(a, argv[++i], 100, 60_000);
    else if (a === "--jobs") out.jobs = intArg(a, argv[++i], 1, 10);
    else throw new UsageError(`unknown argument: ${scrubSecrets(a).slice(0, 80)}`);
  }
  return out;
}

/** CLI entry. `deps` (env, stdout, stderr, fetchImpl, runTests, catalog) exist so tests drive it in-process. */
export async function main(argv = process.argv.slice(2), deps = {}) {
  const stdout = deps.stdout ?? ((s) => process.stdout.write(s));
  const stderr = deps.stderr ?? ((s) => process.stderr.write(s));
  let args;
  try {
    args = parseArgs(argv, deps.catalog ?? BOTS);
  } catch (e) {
    stderr(`${scrubSecrets(e.message)}\n${USAGE}\n`);
    return EXIT.USAGE;
  }
  if (args.help) {
    stdout(`${USAGE}\n`);
    return EXIT.OK;
  }
  const fetchImpl = deps.fetchImpl ?? globalThis.fetch;
  if (args.liveRpc && typeof fetchImpl !== "function") {
    stderr("--live-rpc needs a fetch implementation (Node 18+)\n");
    return EXIT.USAGE;
  }
  let report;
  try {
    report = await buildReport(args, { ...deps, fetchImpl, root: deps.root ?? args.root ?? DEFAULT_ROOT });
  } catch (e) {
    stderr(`${e instanceof ReportLeakError ? e.message : `fatal: ${scrubSecrets(e && e.message)}`}\n`);
    return EXIT.FAILED;
  }
  stdout(args.json ? `${JSON.stringify(report, null, 2)}\n` : renderText(report));
  return report.verdict === "PASS" ? EXIT.OK : EXIT.FAILED;
}

/** True when this file is the process entry point (argv[1] is realpath'd, like fleet_supervisor.mjs). */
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
  process.once("exit", reapSuites);
  for (const sig of ["SIGINT", "SIGTERM"]) {
    process.once(sig, () => {
      reapSuites();
      process.exit(130);
    });
  }
  main().then(
    (code) => {
      process.exitCode = code;
    },
    (e) => {
      process.stderr.write(`fatal: ${scrubSecrets(e && e.message)}\n`);
      process.exitCode = EXIT.FAILED;
    },
  );
}
