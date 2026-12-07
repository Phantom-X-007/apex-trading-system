#!/usr/bin/env node
/**
 * APEX Wave 60 PR-A3 — Stage 1-7 multi-region VPS preflight & venue latency CLI (Pure Lane A, `deploy/`).
 *
 * Zero dependencies (Node 22 built-ins only), zero secrets read or printed, zero orders, zero disk writes.
 *
 *   node deploy/preflight_stage1_7_vps.mjs [--host tokyo|eu|all] [--check-host] [--etc-dir DIR] [--json] [--root DIR]
 *   node deploy/preflight_stage1_7_vps.mjs --host tokyo --probe-rtt [--samples 3] [--timeout-ms 5000] [--json]
 *
 * Offline by default. It checks, read-only:
 *   node_version           Node 22, and whether the patch matches the sealed pin in mev_bot/setup_tokyo_vps.sh
 *   rust_napi              a compiled rust/apex-napi addon on disk, else the exact JS BigInt twin (rust/apex-napi/fleet_twins.mjs)
 *   launch_lock            mev_bot/launch_lock.json parses, is APEX_MEV_LAUNCH_LOCK_V2 and every sealed file's CRLF-normalised
 *                          SHA-256 matches (the same rule as mev_bot/verify_launch_lock.mjs; the lock is only read)
 *   template_env           deploy/env_templates/stage1_7_<host>.env.example (TEMPLATE ONLY, never confused with live /etc/apex):
 *                          every *_ARMED / *_OPT_IN / *_ALLOW_LIVE is 0, every *_MODE is PAPER_SHADOW, no secret-shaped value,
 *                          declared /etc/apex/*.env paths match the host, and a non-empty APEX_FLEET_ONLY sits inside
 *                          APEX_FLEET_PROFILE's set (Wave 61 A9: sui_mev_bot under tokyo-mev)
 *   template_region_rules  template obeys the host region split (no Solana Jito on Tokyo, no HyperLiquid / HyperEVM MEV on EU)
 *   host_secret_isolation  LIVE HOST /etc/apex check on Linux (or when --check-host / --etc-dir DIR is passed; SKIP off-Linux
 *                          without --etc-dir / --check-host): /etc/apex is mode 0711 or 0750 root-owned (not symlink), every
 *                          role stage *.env file is mode 0600, not a symlink, owned by its dedicated distinct nologin stage user
 *                          (apex-mev, apex-mainnet, ...), no trading/stage user (nor apex) is in the docker group, and zero
 *                          *_ARMED / *_OPT_IN / *_ALLOW_LIVE keys in /etc/apex/*.env are non-0 (key names only, never values)
 *   bootstrap_script       deploy/stage1_7_vps_bootstrap.sh keeps set -euo pipefail, umask 077, the tailnet guard, per-stage
 *                          nologin service users, no docker-group escalation, and zero ARMED=1
 *   runtime_disarmed       no *_ARMED variable in this shell is anything but 0 (names only are reported, never values)
 *   runtime_region         APEX_VPS_ROLE / APEX_FLEET_ONLY / APEX_FLEET_PROFILE in this shell against the host's region rules:
 *                          LOUD warning for Solana Jito from Tokyo or HyperLiquid MEV from EU, or an ONLY bot the profile drops
 *   clock_sync             `chronyc -n tracking` when chronyc exists: leap Normal and |offset| < 50 ms (WARN from 5 ms; SKIP when unavailable)
 *
 * --probe-rtt (opt-in, network): DNS, TCP connect and TLS handshake round trips to the mainnet venue endpoints (HyperLiquid,
 * Binance, Bybit, OKX, Coinbase, Deribit, Polymarket, Kalshi, Jito Frankfurt / Amsterdam / NY, Sui GraphQL). It opens a
 * socket, completes the TLS handshake and closes it: no HTTP request, no payload, no credential is ever sent.
 *
 * Output: `--json` prints one `apex.stage1_7_vps_preflight.v1` document with sorted keys and a `content_sha256` seal. Without
 * --probe-rtt it carries no timestamps or durations, so the same checkout and machine give byte-identical output. Every URL
 * appears only as `scheme://host/***`. Exit 0 no FAIL, 1 at least one FAIL, 2 usage error.
 */

import crypto from "node:crypto";
import dns from "node:dns/promises";
import fs from "node:fs";
import net from "node:net";
import path from "node:path";
import process from "node:process";
import tls from "node:tls";
import { spawnSync } from "node:child_process";
import { fileURLToPath, pathToFileURL } from "node:url";

export const SCHEMA = "apex.stage1_7_vps_preflight.v1";
export const PREFLIGHT_VERSION = "w67.r013.1";
export const LIVE_ORDER_CAPABLE = false;
export const PAPER_SHADOW_ONLY = true;
export const REQUIRED_NODE_MAJOR = 22;
export const MAX_CLOCK_OFFSET_S = 0.05; // W62: FAIL at 50 ms, as the bootstrap's apex-clock-gate (timing only, never money)
export const CLOCK_ALARM_OFFSET_S = 0.005; // WARN from 5 ms: the gate's alarm line

const __dirname = path.dirname(fileURLToPath(import.meta.url));
export const DEFAULT_ROOT = path.resolve(__dirname, "..");

const ARM_KEY_RE = /(?:_ARMED|_OPT_IN|_ALLOW_LIVE)$/;
const MODE_KEY_RE = /_MODE$/;
const SECRET_NAME_RE = /(?:PRIVATE_KEY|SECRET|AGENT_KEY|_TOKEN|PASSWORD|PASSPHRASE|MNEMONIC|SEED_PHRASE|_API_KEY|OPERATOR_KEY|DEPLOYER_KEY)$/;
const SECRET_VALUE_RES = Object.freeze([
  ["hex64_key", /\b0x[0-9a-fA-F]{64}\b/],
  ["bare_hex64", /(?:^|[^0-9a-fA-F])[0-9a-fA-F]{64}(?:$|[^0-9a-fA-F])/],
  ["sk_token", /\bsk-[A-Za-z0-9_-]{20,}/],
  ["github_pat", /\bgh[pousr]_[A-Za-z0-9]{20,}/],
  ["aws_access_key", /\bAKIA[0-9A-Z]{16}\b/],
  ["bearer", /\bBearer\s+[A-Za-z0-9._~+/=-]{16,}/i],
  ["pem_private_key", /-{5}BEGIN [A-Z0-9 ]*PRIVATE KEY-{5}/],
  ["telegram_bot_token", /\d{6,14}:[A-Za-z0-9_-]{30,}/],
  ["sui_private_key", /suiprivkey1[0-9a-z]{20,}/i],
  ["base58_secret", /(?:^|[^1-9A-HJ-NP-Za-km-z])[1-9A-HJ-NP-Za-km-z]{85,92}(?:$|[^1-9A-HJ-NP-Za-km-z])/],
]);
const PLACEHOLDER_RE = /YOUR_|REPLACE_WITH_|\.invalid(?:[:/?#]|$)/;

// Hosts that are public, unauthenticated venue / chain endpoints and may appear verbatim in a template.
const PUBLIC_TEMPLATE_HOSTS = new Set([
  "api.hyperliquid.xyz", "rpc.hyperliquid.xyz", "api.binance.com", "fapi.binance.com", "api.bybit.com", "www.okx.com",
  "api.coinbase.com", "api.exchange.coinbase.com", "www.deribit.com", "clob.polymarket.com", "gamma-api.polymarket.com",
  "api.elections.kalshi.com", "frankfurt.mainnet.block-engine.jito.wtf", "amsterdam.mainnet.block-engine.jito.wtf",
  "ny.mainnet.block-engine.jito.wtf", "graphql.mainnet.sui.io",
]);

const HL_EVM_BOTS = Object.freeze(["mev_bot", "mev_bot_v3", "mev_bot_felix_v3", "mev_bot_atom", "hypercore_evm_arb", "pga_gas_optimizer"]);
const SOLANA_JITO_BOTS = Object.freeze(["sol_jito_bot", "meme_jito_bot"]);
const TOKYO_SHARED_BOTS = Object.freeze(["keepers_evm", "evm_hidden_edges_bot", "univ4_fluid_bot", "oracle_rebase_bot",
  "pga_gas_optimizer", "stablecoin_depeg_bot", "hypercore_evm_arb"]);

// Mirror of the Stage 1-7 host profiles in deploy/fleet_supervisor.mjs VPS_PROFILES (Lane B; read, never edited here).
// tests/test_wave60_a3_stage1_7_vps_kit.py pins this mirror to the supervisor's table. The supervisor INTERSECTS
// APEX_FLEET_PROFILE with APEX_FLEET_ONLY, so an ONLY bot outside the profile's set never runs.
export const FLEET_PROFILE_BOTS = Object.freeze({
  tokyo: Object.freeze(["mev_bot", "sui_mev_bot", ...TOKYO_SHARED_BOTS]),
  "tokyo-v3": Object.freeze(["mev_bot_v3", "mev_bot_felix_v3", "mev_bot_atom", "sui_mev_bot", ...TOKYO_SHARED_BOTS]),
  "tokyo-mev": Object.freeze(["mev_bot", ...TOKYO_SHARED_BOTS]),
  "tokyo-sui": Object.freeze(["sui_mev_bot"]),
  "tokyo-atom": Object.freeze(["mev_bot_atom"]),
  "eu-solana-meme": SOLANA_JITO_BOTS,
  "eu-solana-push": Object.freeze(["sol_laserstream_relay", "sol_snapshot_writer", ...SOLANA_JITO_BOTS]),
});

/** ONLY bots that APEX_FLEET_PROFILE would silently drop (empty when either is unset or the profile is not a fleet preset). */
export function fleetOnlyOutsideProfile(profile, bots) {
  const set = profile && Object.hasOwn(FLEET_PROFILE_BOTS, profile) ? FLEET_PROFILE_BOTS[profile] : null;
  return set && bots.length ? bots.filter((b) => !set.includes(b)) : [];
}

// Dedicated nologin Unix service user per /etc/apex/<stage>.env file (R-013 / CEIL-3).
export const STAGE_FILE_USERS = Object.freeze({
  "mev-fleet.env": "apex-mev",
  "mainnet.env": "apex-mainnet",
  "carry.env": "apex-carry",
  "cex.env": "apex-cex",
  "mt5.env": "apex-mt5",
  "deribit.env": "apex-deribit",
  "prediction.env": "apex-pred",
  "defi.env": "apex-defi",
  "telegram.env": "apex-telegram",
});

export const HOSTS = Object.freeze({
  tokyo: Object.freeze({
    id: "tokyo",
    region: "ap-northeast-1",
    template: "deploy/env_templates/stage1_7_tokyo.env.example",
    stages: Object.freeze([1, 2, 3, 5, 7]),
    envFiles: Object.freeze(["/etc/apex/carry.env", "/etc/apex/cex.env", "/etc/apex/defi.env", "/etc/apex/deribit.env",
      "/etc/apex/mainnet.env", "/etc/apex/mev-fleet.env", "/etc/apex/telegram.env"]),
    fleetBots: Object.freeze(["mev_bot", "mev_bot_v3", "mev_bot_felix_v3", "mev_bot_atom", "pga_gas_optimizer", "hypercore_evm_arb",
      "sui_mev_bot", "keepers_evm", "evm_hidden_edges_bot", "univ4_fluid_bot", "oracle_rebase_bot", "stablecoin_depeg_bot"]),
    fleetProfiles: Object.freeze(["tokyo", "tokyo-v3", "tokyo-mev", "tokyo-sui", "tokyo-atom", "tokyo-hl-core"]),
    forbiddenBots: SOLANA_JITO_BOTS,
    forbiddenKeyRe: /^(?:SOL_JITO_|MEME_JITO_|SOL_RELAY_|JITO_|SOL_RPC_|APEX_SOLANA_JITO_|APEX_MT5_|APEX_POLYMARKET_|APEX_KALSHI_|APEX_PREDICTION_)/,
    forbiddenRule: "SOLANA_JITO_FROM_TOKYO",
  }),
  eu: Object.freeze({
    id: "eu",
    region: "eu-central-fsn1",
    template: "deploy/env_templates/stage1_7_eu.env.example",
    stages: Object.freeze([1, 3, 4, 6]),
    envFiles: Object.freeze(["/etc/apex/cex.env", "/etc/apex/mev-fleet.env", "/etc/apex/mt5.env", "/etc/apex/prediction.env",
      "/etc/apex/telegram.env"]),
    fleetBots: SOLANA_JITO_BOTS,
    fleetProfiles: Object.freeze(["eu-solana-meme"]),
    forbiddenBots: Object.freeze([...HL_EVM_BOTS, "sui_mev_bot", "keepers_evm", "evm_hidden_edges_bot", "univ4_fluid_bot",
      "oracle_rebase_bot", "stablecoin_depeg_bot"]),
    forbiddenKeyRe: /^(?:APEX_HYPEREVM_|APEX_HL_|APEX_MEV_|APEX_FELIX_|APEX_ATOM_|HYPERCORE_ARB_|PGA_|APEX_SUI_|SUI_MEV_|APEX_DERIBIT_|APEX_DEFI_)/,
    forbiddenRule: "HYPERLIQUID_MEV_FROM_EU",
  }),
});

// Mainnet venue endpoints for --probe-rtt. Only scheme://host is ever printed; the handshake sends no request.
export const ENDPOINTS = Object.freeze([
  { id: "hyperliquid_api", venue: "HyperLiquid", stage: 2, preferredHost: "tokyo", url: "https://api.hyperliquid.xyz/info" },
  { id: "hyperevm_rpc", venue: "HyperLiquid", stage: 1, preferredHost: "tokyo", url: "https://rpc.hyperliquid.xyz/evm" },
  { id: "binance_spot", venue: "Binance", stage: 3, preferredHost: "tokyo", url: "https://api.binance.com" },
  { id: "binance_futures", venue: "Binance", stage: 3, preferredHost: "tokyo", url: "https://fapi.binance.com" },
  { id: "bybit", venue: "Bybit", stage: 3, preferredHost: "tokyo", url: "https://api.bybit.com" },
  { id: "okx", venue: "OKX", stage: 3, preferredHost: "tokyo", url: "https://www.okx.com" },
  { id: "coinbase", venue: "Coinbase", stage: 3, preferredHost: "eu", url: "https://api.coinbase.com" },
  { id: "coinbase_exchange", venue: "Coinbase", stage: 3, preferredHost: "eu", url: "https://api.exchange.coinbase.com" },
  { id: "deribit", venue: "Deribit", stage: 5, preferredHost: "tokyo", url: "https://www.deribit.com" },
  { id: "polymarket_clob", venue: "Polymarket", stage: 6, preferredHost: "eu", url: "https://clob.polymarket.com" },
  { id: "kalshi", venue: "Kalshi", stage: 6, preferredHost: "eu", url: "https://api.elections.kalshi.com" },
  { id: "jito_frankfurt", venue: "Jito", stage: 1, preferredHost: "eu", url: "https://frankfurt.mainnet.block-engine.jito.wtf" },
  { id: "jito_amsterdam", venue: "Jito", stage: 1, preferredHost: "eu", url: "https://amsterdam.mainnet.block-engine.jito.wtf" },
  { id: "jito_ny", venue: "Jito", stage: 1, preferredHost: "eu", url: "https://ny.mainnet.block-engine.jito.wtf" },
  { id: "sui_graphql", venue: "Sui", stage: 1, preferredHost: "tokyo", url: "https://graphql.mainnet.sui.io/graphql" },
].map((e) => Object.freeze(e)));

// ------------------------------------------------------------------------------------------------ helpers
export function redactUrl(raw) {
  try {
    const u = new URL(String(raw));
    return `${u.protocol}//${u.hostname}/***`;
  } catch {
    return "<invalid-url>/***";
  }
}

export function scrubText(text) {
  return String(text).replace(/\b([a-z][a-z0-9+.-]{1,15}):\/\/[^\s"'`<>\\]+/gi, (tok) => redactUrl(tok));
}

function canonical(value) {
  if (Array.isArray(value)) return value.map(canonical);
  if (value && typeof value === "object") {
    const out = {};
    for (const k of Object.keys(value).sort()) out[k] = canonical(value[k]);
    return out;
  }
  return value;
}

function sha256Hex(text) {
  return crypto.createHash("sha256").update(text, "utf-8").digest("hex");
}

function check(id, host, status, detail, findings = []) {
  return { id, host, status, detail: scrubText(detail), findings: findings.map((f) => scrubText(f)) };
}

function readText(abs) {
  try {
    return fs.readFileSync(abs, "utf-8");
  } catch {
    return null;
  }
}

// ------------------------------------------------------------------------------------------------ env template parsing
export function parseEnvTemplate(text) {
  const entries = [];
  const lines = String(text).replace(/\r\n/g, "\n").split("\n");
  lines.forEach((line, idx) => {
    const t = line.trim();
    if (!t || t.startsWith("#")) return;
    const m = /^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$/.exec(t);
    if (!m) {
      entries.push({ key: null, value: null, line: idx + 1, malformed: true });
      return;
    }
    let value = m[2].trim();
    if ((value.startsWith('"') && value.endsWith('"')) || (value.startsWith("'") && value.endsWith("'"))) value = value.slice(1, -1);
    entries.push({ key: m[1], value, line: idx + 1, malformed: false });
  });
  return entries;
}

function secretFindingsForValue(key, value, line) {
  const out = [];
  if (!value) return out;
  if (SECRET_NAME_RE.test(key)) out.push(`L${line} ${key}: secret-named key carries a value (secrets belong in /etc/apex/*.env)`);
  for (const [rule, re] of SECRET_VALUE_RES) {
    if (re.test(value) && !PLACEHOLDER_RE.test(value)) out.push(`L${line} ${key}: ${rule}`);
  }
  for (const part of value.split(",")) {
    if (!/^[a-z][a-z0-9+.-]*:\/\//i.test(part)) continue;
    let u;
    try {
      u = new URL(part);
    } catch {
      out.push(`L${line} ${key}: unparseable URL`);
      continue;
    }
    if (u.username || u.password) out.push(`L${line} ${key}: credentials embedded in URL`);
    if (!["https:", "wss:"].includes(u.protocol)) out.push(`L${line} ${key}: non-TLS scheme ${u.protocol}`);
    const host = u.hostname.toLowerCase();
    const placeholderHost = host.endsWith(".invalid");
    // Hermes also supports keyed paths, so allow only the exact public witness URL.
    const publicHermesWitness = key === "ORACLE_LAG_WS_URL" && part === "wss://hermes.pyth.network/ws";
    if (!placeholderHost && !PUBLIC_TEMPLATE_HOSTS.has(host) && !publicHermesWitness) {
      out.push(`L${line} ${key}: non-placeholder private host`);
    }
    if (placeholderHost) {
      const rest = `${u.pathname}${u.search}`;
      const tokens = rest.split(/[/?&=]+/).filter(Boolean);
      for (const tok of tokens) {
        if (tok.length >= 16 && !/^YOUR_/.test(tok) && !/^REPLACE_WITH_/.test(tok)) out.push(`L${line} ${key}: key-shaped URL token`);
      }
    }
  }
  return out;
}

export function checkEnvTemplateText(text, hostId) {
  const spec = HOSTS[hostId];
  const entries = parseEnvTemplate(text);
  const problems = [];
  const regionProblems = [];
  const keys = new Map();
  let armKeys = 0;
  for (const e of entries) {
    if (e.malformed) {
      problems.push(`L${e.line}: not KEY=VALUE`);
      continue;
    }
    if (keys.has(e.key)) problems.push(`L${e.line} ${e.key}: duplicate key`);
    keys.set(e.key, e.value);
    if (ARM_KEY_RE.test(e.key)) {
      armKeys += 1;
      if (e.value !== "0") problems.push(`L${e.line} ${e.key}: arming key is not 0`);
    }
    if (MODE_KEY_RE.test(e.key) && e.value !== "PAPER_SHADOW") problems.push(`L${e.line} ${e.key}: mode is not PAPER_SHADOW`);
    problems.push(...secretFindingsForValue(e.key, e.value, e.line));
    if (spec.forbiddenKeyRe.test(e.key)) regionProblems.push(`L${e.line} ${e.key}: ${spec.forbiddenRule}`);
  }
  for (const required of ["APEX_FLEET_LIVE_ARMED", "APEX_UNIVERSAL_FLEET_MASTER_ARMED", "APEX_MAINNET_MODE", "APEX_VPS_ROLE"]) {
    if (!keys.has(required)) problems.push(`${required}: missing`);
  }
  if (keys.get("APEX_VPS_ROLE") !== hostId) regionProblems.push(`APEX_VPS_ROLE is not ${hostId}`);
  const bots = (keys.get("APEX_FLEET_ONLY") || "").split(",").map((s) => s.trim()).filter(Boolean);
  for (const b of bots) {
    if (spec.forbiddenBots.includes(b)) regionProblems.push(`APEX_FLEET_ONLY names ${b}: ${spec.forbiddenRule}`);
    else if (!spec.fleetBots.includes(b)) problems.push(`APEX_FLEET_ONLY names unknown bot ${b}`);
  }
  const profile = keys.get("APEX_FLEET_PROFILE");
  if (profile && !spec.fleetProfiles.includes(profile)) regionProblems.push(`APEX_FLEET_PROFILE ${profile} is not a ${hostId} profile`);
  for (const b of fleetOnlyOutsideProfile(profile, bots)) {
    problems.push(`APEX_FLEET_ONLY names ${b} but APEX_FLEET_PROFILE=${profile} excludes it: the supervisor intersects them, so ${b} never runs`);
  }
  const envFiles = [...keys.entries()].filter(([k]) => /_ENV_FILE$/.test(k)).map(([, v]) => v).sort();
  for (const f of envFiles) if (!/^\/etc\/apex\/[a-z0-9-]+\.env$/.test(f)) problems.push(`env file ${f} is outside /etc/apex`);
  const expected = [...spec.envFiles].sort();
  if (JSON.stringify(envFiles) !== JSON.stringify(expected)) {
    problems.push(`per-stage env files ${JSON.stringify(envFiles)} != expected ${JSON.stringify(expected)}`);
  }
  return { problems, regionProblems, armKeys, keyCount: keys.size, envFiles };
}

// ------------------------------------------------------------------------------------------------ individual checks
function sealedNodePin(root) {
  const text = readText(path.join(root, "mev_bot", "setup_tokyo_vps.sh"));
  const m = text && /^NODE_VERSION="(v22\.\d+\.\d+)"$/m.exec(text);
  return m ? m[1] : null;
}

export function checkNodeVersion(root, version = process.version) {
  const major = Number.parseInt(String(version).replace(/^v/, "").split(".")[0], 10);
  const pin = sealedNodePin(root);
  if (major !== REQUIRED_NODE_MAJOR) return check("node_version", "local", "FAIL", `node ${version} is not Node ${REQUIRED_NODE_MAJOR}`);
  if (pin && pin !== version) {
    return check("node_version", "local", "WARN", `node ${version}; the VPS pin is ${pin} (mev_bot/setup_tokyo_vps.sh)`);
  }
  return check("node_version", "local", "PASS", `node ${version}${pin ? ` matches the sealed pin` : ""}`);
}

export function checkRustNapi(root) {
  const dir = path.join(root, "rust", "apex-napi");
  const candidates = ["apex_napi.node", "apex_napi.linux-x64.node", "apex_napi.linux-arm64.node",
    "target/release/apex_napi.node", "target/release/libapex_napi.so", "target/release/apex_napi.dll"];
  const found = candidates.filter((rel) => {
    try {
      return fs.statSync(path.join(dir, rel)).isFile();
    } catch {
      return false;
    }
  });
  if (found.length) return check("rust_napi", "local", "PASS", `native addon present: rust/apex-napi/${found[0]}`);
  if (fs.existsSync(path.join(dir, "fleet_twins.mjs")) && fs.existsSync(path.join(dir, "index.mjs"))) {
    return check("rust_napi", "local", "WARN",
      "no compiled addon; the exact JS BigInt twins (rust/apex-napi/fleet_twins.mjs) serve, and native-only kernels fail closed. " +
      "Build: cargo build --release --locked --manifest-path rust/apex-napi/Cargo.toml");
  }
  return check("rust_napi", "local", "FAIL", "rust/apex-napi is missing (neither a compiled addon nor the JS twin)");
}

export function checkLaunchLock(root) {
  const lockPath = path.join(root, "mev_bot", "launch_lock.json");
  const text = readText(lockPath);
  if (text === null) return check("launch_lock", "local", "FAIL", "mev_bot/launch_lock.json missing");
  let lock;
  try {
    lock = JSON.parse(text);
  } catch {
    return check("launch_lock", "local", "FAIL", "mev_bot/launch_lock.json is not valid JSON");
  }
  const problems = [];
  if (lock.schema !== "APEX_MEV_LAUNCH_LOCK_V2") problems.push("schema is not APEX_MEV_LAUNCH_LOCK_V2");
  if (!/^[0-9a-f]{64}$/.test(String(lock.expectedBytecodeSha256 || ""))) problems.push("expectedBytecodeSha256 missing or malformed");
  const files = lock.files && typeof lock.files === "object" ? Object.entries(lock.files) : [];
  if (!files.length) problems.push("zero sealed files");
  if (lock.lockedFileCount !== files.length) problems.push(`lockedFileCount ${lock.lockedFileCount} != ${files.length} entries`);
  let ok = 0;
  for (const [rel, want] of files.sort(([a], [b]) => a.localeCompare(b))) {
    if (rel.includes("..") || path.isAbsolute(rel)) {
      problems.push(`${rel}: path escapes the repository`);
      continue;
    }
    const body = readText(path.join(root, rel));
    if (body === null) {
      problems.push(`${rel}: MISSING`);
      continue;
    }
    if (sha256Hex(body.replace(/\r\n/g, "\n")) !== want) problems.push(`${rel}: MODIFIED`);
    else ok += 1;
  }
  if (problems.length) return check("launch_lock", "local", "FAIL", `${ok}/${files.length} sealed files intact`, problems);
  return check("launch_lock", "local", "PASS", `${ok}/${files.length} sealed files intact (APEX_MEV_LAUNCH_LOCK_V2, read-only)`);
}

export function checkEnvTemplate(root, hostId) {
  const spec = HOSTS[hostId];
  const text = readText(path.join(root, spec.template));
  if (text === null) return [check("template_env", hostId, "FAIL", `${spec.template} missing`)];
  const r = checkEnvTemplateText(text, hostId);
  const out = [];
  out.push(r.problems.length
    ? check("template_env", hostId, "FAIL", `${spec.template} (template): ${r.problems.length} problem(s)`, r.problems)
    : check("template_env", hostId, "PASS",
      `${spec.template} (template only, not live /etc/apex): ${r.keyCount} keys, ${r.armKeys} arming keys all 0, PAPER_SHADOW, zero secrets, ${r.envFiles.length} declared /etc/apex paths`));
  out.push(r.regionProblems.length
    ? check("template_region_rules", hostId, "FAIL", `${spec.template} breaks the ${hostId} region rules`, r.regionProblems)
    : check("template_region_rules", hostId, "PASS", `stages ${spec.stages.join(",")} only; ${spec.forbiddenRule} rule holds`));
  return out;
}

function parsePasswdText(text) {
  const byUid = new Map();
  const byName = new Map();
  if (!text) return { byUid, byName };
  for (const raw of String(text).replace(/\r\n/g, "\n").split("\n")) {
    const line = raw.trim();
    if (!line || line.startsWith("#")) continue;
    const parts = line.split(":");
    if (parts.length < 7) continue;
    const uid = Number.parseInt(parts[2], 10);
    const gid = Number.parseInt(parts[3], 10);
    if (!Number.isInteger(uid) || !Number.isInteger(gid)) continue;
    const rec = { name: parts[0], uid, gid, shell: parts[6] };
    if (!byUid.has(uid)) byUid.set(uid, rec);
    byName.set(rec.name, rec);
  }
  return { byUid, byName };
}

function parseDockerGroupMembers(groupText, byName, extraMembers = []) {
  const members = new Set(extraMembers.map(String));
  if (!groupText) return members;
  for (const raw of String(groupText).replace(/\r\n/g, "\n").split("\n")) {
    const line = raw.trim();
    if (!line || line.startsWith("#")) continue;
    const parts = line.split(":");
    if (parts.length < 4 || parts[0] !== "docker") continue;
    const dockerGid = Number.parseInt(parts[2], 10);
    for (const u of parts[3].split(",").map((s) => s.trim()).filter(Boolean)) members.add(u);
    if (Number.isInteger(dockerGid)) {
      for (const u of byName.values()) if (u.gid === dockerGid) members.add(u.name);
    }
  }
  return members;
}

export function checkHostSecretIsolation(hostId, {
  etcDir = null,
  checkHost = false,
  platform = process.platform,
  passwdPath = "/etc/passwd",
  groupPath = "/etc/group",
} = {}) {
  const spec = HOSTS[hostId];
  if (platform !== "linux" && !etcDir && !checkHost) {
    return check("host_secret_isolation", hostId, "SKIP",
      "live /etc/apex secret & user-isolation check runs on Linux (or pass --etc-dir DIR / --check-host)");
  }
  const targetDir = etcDir ? path.resolve(etcDir) : "/etc/apex";
  const isRealEtcApex = targetDir === "/etc/apex";
  let dirStat;
  try {
    dirStat = fs.lstatSync(targetDir);
  } catch {
    return check("host_secret_isolation", hostId, "FAIL", "/etc/apex directory missing on host", ["/etc/apex: missing"]);
  }
  if (dirStat.isSymbolicLink()) {
    return check("host_secret_isolation", hostId, "FAIL", "/etc/apex directory is a symlink", ["/etc/apex: symlink refused"]);
  }
  if (!dirStat.isDirectory()) {
    return check("host_secret_isolation", hostId, "FAIL", "/etc/apex is not a directory", ["/etc/apex: not a directory"]);
  }

  let testMeta = null;
  if (!isRealEtcApex) {
    const metaPath = path.join(targetDir, ".apex-test-stat.json");
    if (fs.existsSync(metaPath)) {
      const metaRaw = readText(metaPath);
      try {
        testMeta = metaRaw ? JSON.parse(metaRaw) : null;
      } catch {
        return check("host_secret_isolation", hostId, "FAIL", "malformed .apex-test-stat.json fixture",
          [".apex-test-stat.json: invalid JSON"]);
      }
    }
  }

  const problems = [];
  const passwdRaw = testMeta?.passwdText !== undefined
    ? String(testMeta.passwdText)
    : (platform !== "win32" ? readText(passwdPath) : null);
  const groupRaw = testMeta?.groupText !== undefined
    ? String(testMeta.groupText)
    : (platform !== "win32" ? readText(groupPath) : null);
  const { byUid, byName } = parsePasswdText(passwdRaw);
  const dockerMembers = parseDockerGroupMembers(
    groupRaw,
    byName,
    Array.isArray(testMeta?.dockerGroupMembers) ? testMeta.dockerGroupMembers : [],
  );

  const stageUsersForHost = [...new Set(["apex", ...spec.envFiles.map((f) => STAGE_FILE_USERS[path.basename(f)]).filter(Boolean)])].sort();
  for (const u of stageUsersForHost) {
    if (dockerMembers.has(u)) {
      problems.push(`user ${u}: member of docker group (root-equivalent via /var/run/docker.sock)`);
    }
  }

  const dirMode = testMeta?.dirMode !== undefined
    ? Number.parseInt(String(testMeta.dirMode), 8)
    : (platform !== "win32" ? (dirStat.mode & 0o777) : null);
  if (dirMode === null) {
    problems.push("/etc/apex: POSIX directory mode unavailable on win32 without fixture metadata");
  } else if (dirMode !== 0o711 && dirMode !== 0o750) {
    problems.push(`/etc/apex: mode 0${dirMode.toString(8).padStart(3, "0")} must be 0711 or 0750 (prevents cross-stage listing)`);
  }

  const dirOwner = testMeta?.dirOwner !== undefined
    ? String(testMeta.dirOwner)
    : (isRealEtcApex ? (dirStat.uid === 0 ? "root" : (byUid.get(dirStat.uid)?.name ?? `uid:${dirStat.uid}`)) : null);
  if (dirOwner !== null && dirOwner !== "root") {
    problems.push(`/etc/apex: owner ${dirOwner} must be root`);
  }

  const expectedBasenames = new Set(spec.envFiles.map((f) => path.basename(f)));
  try {
    const entries = fs.readdirSync(targetDir).sort();
    if (isRealEtcApex && typeof process.getuid === "function" && process.getuid() !== 0 && dirMode === 0o711) {
      problems.push("/etc/apex: directory listing succeeded for non-root caller under mode 0711");
    }
    for (const entry of entries) {
      if (!isRealEtcApex && entry === ".apex-test-stat.json") continue;
      if (expectedBasenames.has(entry)) continue;
      let est;
      try {
        est = fs.lstatSync(path.join(targetDir, entry));
      } catch {
        continue;
      }
      if (est.isSymbolicLink()) problems.push(`${entry}: symlink inside /etc/apex refused`);
    }
  } catch (e) {
    if (!(e && (e.code === "EACCES" || e.code === "EPERM"))) {
      problems.push(`/etc/apex: directory check error (${e?.code || "EREADDIR"})`);
    }
  }

  const seenOwners = new Map();
  let lockedOutCount = 0;
  for (const declPath of [...spec.envFiles].sort()) {
    const base = path.basename(declPath);
    const expectedUser = STAGE_FILE_USERS[base];
    const absFile = path.join(targetDir, base);
    let st;
    try {
      st = fs.lstatSync(absFile);
    } catch {
      problems.push(`${base}: missing`);
      continue;
    }
    if (st.isSymbolicLink()) {
      problems.push(`${base}: symlink refused`);
      continue;
    }
    if (!st.isFile()) {
      problems.push(`${base}: not a regular file`);
      continue;
    }

    const fMeta = testMeta?.files?.[base] ?? null;
    const fMode = fMeta?.mode !== undefined
      ? Number.parseInt(String(fMeta.mode), 8)
      : (platform !== "win32" ? (st.mode & 0o777) : null);
    if (fMode === null) {
      problems.push(`${base}: POSIX file mode unavailable on win32 without fixture metadata`);
    } else if (fMode !== 0o600) {
      problems.push(`${base}: mode 0${fMode.toString(8).padStart(3, "0")} is not 0600`);
    }

    let ownerName = null;
    let ownerKey = null;
    let ownerShell = null;
    if (fMeta?.owner !== undefined) {
      ownerName = String(fMeta.owner);
      ownerKey = fMeta.uid !== undefined ? `uid:${fMeta.uid}` : `user:${ownerName}`;
      ownerShell = fMeta.shell !== undefined ? String(fMeta.shell) : (byName.get(ownerName)?.shell ?? null);
    } else if (platform !== "win32") {
      const pw = byUid.get(st.uid);
      ownerName = pw ? pw.name : (st.uid === 0 ? "root" : `uid:${st.uid}`);
      ownerKey = `uid:${st.uid}`;
      ownerShell = pw?.shell ?? null;
    }

    if (ownerName === null) {
      problems.push(`${base}: owner unavailable on win32 without fixture metadata`);
    } else {
      if (ownerName === "root" || ownerName === "apex" || ownerName !== expectedUser) {
        problems.push(`${base}: owner ${ownerName} != expected dedicated stage user ${expectedUser}`);
      }
      if (ownerShell !== null && !["/usr/sbin/nologin", "/sbin/nologin", "/bin/false"].includes(ownerShell)) {
        problems.push(`${base}: owner ${ownerName} shell ${ownerShell} is not nologin`);
      }
      if (seenOwners.has(ownerKey)) {
        problems.push(`${base}: shares owner ${ownerName} with ${seenOwners.get(ownerKey)}`);
      } else {
        seenOwners.set(ownerKey, base);
      }
    }

    try {
      const raw = fs.readFileSync(absFile, "utf-8");
      if (isRealEtcApex && typeof process.getuid === "function") {
        const callerUid = process.getuid();
        if (callerUid !== 0 && callerUid !== st.uid) {
          problems.push(`${base}: readable by non-owner uid ${callerUid}`);
        }
      }
      for (const e of parseEnvTemplate(raw)) {
        if (e.malformed) {
          problems.push(`${base}:L${e.line}: malformed env line`);
          continue;
        }
        if (ARM_KEY_RE.test(e.key) && e.value !== "0") {
          problems.push(`${base}:L${e.line} ${e.key}: arming key is not 0`);
        }
        if (MODE_KEY_RE.test(e.key) && e.value !== "PAPER_SHADOW") {
          problems.push(`${base}:L${e.line} ${e.key}: mode is not PAPER_SHADOW`);
        }
      }
    } catch (err) {
      if (
        !checkHost &&
        isRealEtcApex &&
        (err?.code === "EACCES" || err?.code === "EPERM") &&
        typeof process.getuid === "function" &&
        process.getuid() !== 0 &&
        process.getuid() !== st.uid
      ) {
        lockedOutCount += 1;
      } else {
        problems.push(`${base}: unreadable (${err?.code || "EREAD"})`);
      }
    }
  }

  if (problems.length) {
    return check("host_secret_isolation", hostId, "FAIL", `host /etc/apex isolation failed: ${problems.length} problem(s)`, problems);
  }
  const contentSummary = lockedOutCount > 0
    ? `caller locked out of ${lockedOutCount}/${spec.envFiles.length} stage files as expected (run sudo --check-host to scan *_ARMED contents)`
    : `zero *_ARMED=1 across ${spec.envFiles.length} stage files`;
  return check("host_secret_isolation", hostId, "PASS",
    `${spec.envFiles.length} stage files mode 0600, ${seenOwners.size} distinct stage users, no symlinks, no docker-group escalation, ${contentSummary}`);
}

export function checkBootstrapScript(root) {
  const rel = "deploy/stage1_7_vps_bootstrap.sh";
  const text = readText(path.join(root, rel));
  if (text === null) return check("bootstrap_script", "local", "FAIL", `${rel} missing`);
  const problems = [];
  const required = [
    ["set -euo pipefail", /^set -euo pipefail$/m],
    ["umask 077", /^umask 077$/m],
    ["tailnet IPv4 guard", /100\.64\.0\.0\/10/],
    ["tailnet IPv6 guard", /fd7a:115c:a1e0/],
    ["bbr", /net\.ipv4\.tcp_congestion_control=bbr/],
    ["chmod 711/750 /etc/apex", /install -d -m 7(?:11|50) -o root -g root "\$APEX_ETC"/],
    ["per-stage chmod 600 files", /install -m 600 -o "\$svc_user" -g "\$svc_user" \/dev\/null "\$file"/],
    ["per-stage nologin users", /useradd --system --user-group --no-create-home --home-dir \/nonexistent --shell \/usr\/sbin\/nologin "\$svc_user"/],
    ["docker-group escalation guard", /refuse_docker_group_member/],
  ];
  for (const [name, re] of required) if (!re.test(text)) problems.push(`missing: ${name}`);
  text.replace(/\r\n/g, "\n").split("\n").forEach((line, i) => {
    if (/^\s*#/.test(line)) return;
    if (/\b[A-Z0-9_]*_ARMED=(?!0\b)[^\s]/.test(line)) problems.push(`L${i + 1}: arming assignment that is not 0`);
    if (/\b(?:usermod\s+[^\n]*\bdocker\b|gpasswd\s+-a\s+[^\n]*\bdocker\b|adduser\s+[^\n#]*\bdocker\b)/.test(line)) {
      problems.push(`L${i + 1}: adds a user to the docker group`);
    }
  });
  return problems.length
    ? check("bootstrap_script", "local", "FAIL", `${rel}: ${problems.length} problem(s)`, problems)
    : check("bootstrap_script", "local", "PASS", `${rel}: fail-closed, umask 077, per-stage nologin users, no docker group, tailnet guard, never arms`);
}

export function checkRuntimeDisarmed(env = process.env) {
  const armed = Object.keys(env).filter((k) => /_ARMED$/.test(k) && env[k] !== "0").sort();
  return armed.length
    ? check("runtime_disarmed", "local", "FAIL", `${armed.length} arming variable(s) in this shell are not 0`, armed)
    : check("runtime_disarmed", "local", "PASS", "no *_ARMED variable in this shell is anything but 0");
}

export function checkRuntimeRegion(hostSel, env = process.env) {
  const role = (env.APEX_VPS_ROLE || "").trim();
  const hostId = hostSel === "all" ? role : hostSel;
  if (!HOSTS[hostId]) {
    return check("runtime_region", "local", "SKIP", "no single host role (pass --host tokyo|eu or set APEX_VPS_ROLE)");
  }
  const spec = HOSTS[hostId];
  const loud = [];
  if (role && role !== hostId) loud.push(`APEX_VPS_ROLE=${role} but --host ${hostId}`);
  const bots = (env.APEX_FLEET_ONLY || "").split(",").map((s) => s.trim()).filter(Boolean);
  for (const b of bots) if (spec.forbiddenBots.includes(b)) loud.push(`${spec.forbiddenRule}: APEX_FLEET_ONLY names ${b}`);
  const profile = (env.APEX_FLEET_PROFILE || "").trim();
  if (profile && !spec.fleetProfiles.includes(profile)) loud.push(`${spec.forbiddenRule}: APEX_FLEET_PROFILE=${profile}`);
  for (const b of fleetOnlyOutsideProfile(profile, bots)) loud.push(`FLEET_ONLY_OUTSIDE_PROFILE: ${b} is not in APEX_FLEET_PROFILE=${profile}, never runs`);
  for (const k of Object.keys(env).sort()) {
    if (spec.forbiddenKeyRe.test(k) && env[k]) loud.push(`${spec.forbiddenRule}: ${k} is set on the ${hostId} host`);
  }
  return loud.length
    ? check("runtime_region", hostId, "WARN", `!!! REGION RULE WARNING on ${hostId}: ${loud.length} finding(s) !!!`, loud)
    : check("runtime_region", hostId, "PASS", `shell matches the ${hostId} region rules`);
}

export function parseChronyTracking(text) {
  const leap = /^Leap status\s*:\s*(.+)$/m.exec(text)?.[1]?.trim() ?? null;
  const m = /^System time\s*:\s*([0-9.]+)\s+seconds\s+(fast|slow)/m.exec(text);
  if (!m) return { leap, offsetS: null };
  const v = Number(m[1]);
  return { leap, offsetS: m[2] === "slow" ? -v : v };
}

export function checkClock(runner = spawnSync) {
  if (process.platform !== "linux") return check("clock_sync", "local", "SKIP", "chronyc check runs on the Linux VPS only");
  const r = runner("chronyc", ["-n", "tracking"], { encoding: "utf-8", timeout: 3000 });
  if (r.error || r.status !== 0 || !r.stdout) return check("clock_sync", "local", "SKIP", "chronyc not available");
  const { leap, offsetS } = parseChronyTracking(r.stdout);
  if (leap !== "Normal" || offsetS === null || !Number.isFinite(offsetS)) {
    return check("clock_sync", "local", "FAIL", `chrony not synchronised (leap ${leap ?? "unknown"})`);
  }
  const ms = (Math.abs(offsetS) * 1000).toFixed(3);
  if (Math.abs(offsetS) >= MAX_CLOCK_OFFSET_S) {
    return check("clock_sync", "local", "FAIL", `|offset| ${ms} ms >= 50 ms: trading services must stay down`);
  }
  return Math.abs(offsetS) >= CLOCK_ALARM_OFFSET_S
    ? check("clock_sync", "local", "WARN", `|offset| ${ms} ms >= 5 ms alarm (gate 50 ms): check chrony sources`)
    : check("clock_sync", "local", "PASS", `|offset| ${ms} ms < 5 ms`);
}

// ------------------------------------------------------------------------------------------------ RTT probe (opt-in)
function nsToMs(ns) {
  const us = ns / 1000n;
  return `${us / 1000n}.${String(us % 1000n).padStart(3, "0")}`;
}

function medianNs(values) {
  const s = [...values].sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));
  return s[Math.floor((s.length - 1) / 2)];
}

function handshakeOnce(address, servername, timeoutMs) {
  return new Promise((resolve) => {
    const t0 = process.hrtime.bigint();
    let tcpNs = null;
    let settled = false;
    const socket = net.connect({ host: address, port: 443 });
    const done = (result) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      socket.destroy();
      resolve(result);
    };
    const timer = setTimeout(() => done({ ok: false, error: "ETIMEDOUT" }), timeoutMs);
    socket.once("error", (e) => done({ ok: false, error: String(e?.code || "ECONNECT") }));
    socket.once("connect", () => {
      tcpNs = process.hrtime.bigint() - t0;
      const t1 = process.hrtime.bigint();
      const secure = tls.connect({ socket, servername, ALPNProtocols: ["http/1.1"] });
      secure.once("error", (e) => {
        secure.destroy();
        done({ ok: false, error: String(e?.code || "ETLS") });
      });
      secure.once("secureConnect", () => {
        const tlsNs = process.hrtime.bigint() - t1;
        secure.destroy();
        done({ ok: true, tcpNs, tlsNs });
      });
    });
  });
}

export async function probeEndpoint(endpoint, { samples = 3, timeoutMs = 5000 } = {}) {
  const host = new URL(endpoint.url).hostname;
  const base = { id: endpoint.id, venue: endpoint.venue, stage: endpoint.stage, preferred_host: endpoint.preferredHost,
    endpoint: redactUrl(endpoint.url) };
  let address;
  const d0 = process.hrtime.bigint();
  try {
    address = (await dns.lookup(host)).address;
  } catch (e) {
    return { ...base, ok: false, error: String(e?.code || "EDNS") };
  }
  const dnsNs = process.hrtime.bigint() - d0;
  const tcp = [];
  const tlsT = [];
  const errors = [];
  for (let i = 0; i < samples; i += 1) {
    const r = await handshakeOnce(address, host, timeoutMs);
    if (r.ok) {
      tcp.push(r.tcpNs);
      tlsT.push(r.tlsNs);
    } else errors.push(r.error);
  }
  if (!tcp.length) return { ...base, ok: false, error: errors[0] || "EPROBE" };
  return {
    ...base,
    ok: true,
    samples_ok: tcp.length,
    samples_failed: errors.length,
    dns_ms: nsToMs(dnsNs),
    tcp_connect_ms_min: nsToMs(tcp.reduce((a, b) => (b < a ? b : a))),
    tcp_connect_ms_median: nsToMs(medianNs(tcp)),
    tls_handshake_ms_median: nsToMs(medianNs(tlsT)),
  };
}

export async function probeAll(hostSel, opts) {
  const results = [];
  for (const ep of ENDPOINTS) {
    const r = await probeEndpoint(ep, opts);
    if (hostSel !== "all") r.region_match = ep.preferredHost === hostSel;
    results.push(r);
  }
  return results;
}

// ------------------------------------------------------------------------------------------------ report
export async function runPreflight({
  root = DEFAULT_ROOT,
  host = "all",
  probeRtt = false,
  samples = 3,
  timeoutMs = 5000,
  env = process.env,
  checkHost = false,
  etcDir = null,
  platform = process.platform,
  passwdPath = "/etc/passwd",
  groupPath = "/etc/group",
} = {}) {
  const hostIds = host === "all" ? ["tokyo", "eu"] : [host];
  const checks = [
    checkNodeVersion(root),
    checkRustNapi(root),
    checkLaunchLock(root),
    ...hostIds.flatMap((h) => checkEnvTemplate(root, h)),
    ...hostIds.map((h) => checkHostSecretIsolation(h, { etcDir, checkHost, platform, passwdPath, groupPath })),
    checkBootstrapScript(root),
    checkRuntimeDisarmed(env),
    checkRuntimeRegion(host, env),
    checkClock(),
  ];
  const summary = { pass: 0, warn: 0, fail: 0, skip: 0 };
  for (const c of checks) summary[c.status.toLowerCase()] += 1;
  summary.verdict = summary.fail ? "BLOCKED" : "READY_DISARMED";
  const report = {
    schema: SCHEMA,
    version: PREFLIGHT_VERSION,
    live_order_capable: LIVE_ORDER_CAPABLE,
    paper_shadow_only: PAPER_SHADOW_ONLY,
    host_selection: host,
    hosts: hostIds.map((h) => ({ id: h, region: HOSTS[h].region, stages: HOSTS[h].stages, env_files: HOSTS[h].envFiles,
      template: HOSTS[h].template })),
    checks,
    summary,
    endpoints: ENDPOINTS.map((e) => ({ id: e.id, venue: e.venue, stage: e.stage, preferred_host: e.preferredHost,
      endpoint: redactUrl(e.url) })),
    rtt: probeRtt ? { samples, timeout_ms: timeoutMs, results: await probeAll(host, { samples, timeoutMs }) } : null,
  };
  const body = canonical(report);
  return { ...body, content_sha256: sha256Hex(JSON.stringify(body)) };
}

function renderText(r) {
  const lines = [`APEX Stage 1-7 VPS preflight (${r.schema}) host=${r.host_selection} verdict=${r.summary.verdict}`];
  for (const c of r.checks) {
    lines.push(`  [${c.status}] ${c.id}${c.host !== "local" ? ` (${c.host})` : ""}: ${c.detail}`);
    for (const f of c.findings) lines.push(`         - ${f}`);
  }
  lines.push(`  summary: ${r.summary.pass} pass, ${r.summary.warn} warn, ${r.summary.fail} fail, ${r.summary.skip} skip`);
  if (r.rtt) {
    lines.push("  venue RTT (TCP connect / TLS handshake medians, no request sent):");
    for (const p of r.rtt.results) {
      const where = p.region_match === false ? "  (other region)" : "";
      lines.push(p.ok
        ? `    ${p.id.padEnd(18)} ${p.endpoint.padEnd(52)} tcp ${p.tcp_connect_ms_median} ms  tls ${p.tls_handshake_ms_median} ms${where}`
        : `    ${p.id.padEnd(18)} ${p.endpoint.padEnd(52)} ${p.error}${where}`);
    }
  } else {
    lines.push("  venue RTT: not probed (offline default; add --probe-rtt on the VPS)");
  }
  return lines.join("\n");
}

const USAGE = "usage: node deploy/preflight_stage1_7_vps.mjs [--host tokyo|eu|all] [--check-host] [--etc-dir DIR] [--json] " +
  "[--probe-rtt] [--samples N] [--timeout-ms MS] [--root DIR]";

export function parseArgs(argv) {
  const o = { host: "all", json: false, probeRtt: false, samples: 3, timeoutMs: 5000, root: DEFAULT_ROOT,
    checkHost: false, etcDir: null };
  for (let i = 0; i < argv.length; i += 1) {
    const a = argv[i];
    const next = () => {
      if (i + 1 >= argv.length) throw new Error(`${a} needs a value`);
      i += 1;
      return argv[i];
    };
    if (a === "--host") o.host = next();
    else if (a.startsWith("--host=")) o.host = a.slice(7);
    else if (a === "--check-host") o.checkHost = true;
    else if (a === "--etc-dir") {
      const v = next();
      if (!v) throw new Error("--etc-dir needs a value");
      o.etcDir = path.resolve(v);
    } else if (a.startsWith("--etc-dir=")) {
      const v = a.slice(10);
      if (!v) throw new Error("--etc-dir needs a value");
      o.etcDir = path.resolve(v);
    } else if (a === "--json") o.json = true;
    else if (a === "--probe-rtt") o.probeRtt = true;
    else if (a === "--samples") o.samples = Number.parseInt(next(), 10);
    else if (a === "--timeout-ms") o.timeoutMs = Number.parseInt(next(), 10);
    else if (a === "--root") o.root = path.resolve(next());
    else if (a === "-h" || a === "--help") o.help = true;
    else throw new Error(`unknown argument ${a}`);
  }
  if (!["tokyo", "eu", "all"].includes(o.host)) throw new Error("--host must be tokyo, eu or all");
  if (!Number.isInteger(o.samples) || o.samples < 1 || o.samples > 10) throw new Error("--samples must be 1..10");
  if (!Number.isInteger(o.timeoutMs) || o.timeoutMs < 100 || o.timeoutMs > 30000) throw new Error("--timeout-ms must be 100..30000");
  return o;
}

export async function main(argv = process.argv.slice(2)) {
  let opts;
  try {
    opts = parseArgs(argv);
  } catch (e) {
    process.stderr.write(`${e.message}\n${USAGE}\n`);
    return 2;
  }
  if (opts.help) {
    process.stdout.write(`${USAGE}\n`);
    return 0;
  }
  const report = await runPreflight(opts);
  const out = opts.json ? JSON.stringify(report, null, 2) : renderText(report);
  // last line of defence: nothing URL-shaped leaves this process with a path, query or credential
  if (/\b[a-z][a-z0-9+.-]{1,15}:\/\/[^\s"'`<>\\]*?\/(?!\*\*\*)[^\s"'`<>\\]+/i.test(out.replace(/\/\*\*\*/g, ""))) {
    process.stderr.write("refusing to print a report that still carries URL path material\n");
    return 1;
  }
  process.stdout.write(`${out}\n`);
  return report.summary.fail ? 1 : 0;
}

if (process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href) {
  main().then((code) => {
    process.exitCode = code;
  });
}
