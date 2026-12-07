// W69 deploy env-template parity (Pure Lane A; reads files only, starts nothing).
//
// A host provisioned only from deploy/env_templates/stage1_7_<host>.env.example must be able to configure every input
// its bots read: targets, candidate files, native prices, executors, routes, endpoints, caps. This test derives the env
// variables each fleet bot's own code reads (its folder plus the sibling modules it imports) and fails when one is
// neither documented in the template of the host that runs the bot nor on the INTERNAL allowlist below.
//
// "Documented" means the template has an assignment line for the name, active (NAME=...) or commented (# NAME=...).
// A name the code builds from a pattern counts as documented by the pattern line itself: the shared EVM signer's
// `${P}_NAME[_${cid}]` by "<PREFIX>_NAME[_<chainId>]=", a per-chain name by "NAME_<chainId>=" or a concrete NAME_<id>= line.
// Reverse check: a bot-namespace assignment that no code reads must be on UNREAD_TEMPLATE_LINES and its comment must say
// NOT READ, so a template never claims an input that does nothing.
//
// Run: node --test deploy/test/env_template_parity.test.mjs
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
const TEMPLATES = Object.freeze({
  tokyo: "deploy/env_templates/stage1_7_tokyo.env.example",
  eu: "deploy/env_templates/stage1_7_eu.env.example",
});

// Which host runs which bot (deploy/fleet_supervisor.mjs profiles: tokyo = the Tokyo sleeves, eu-solana-meme = the two
// Solana bots; deploy/compose.yml x-vps-profiles). `ns` mirrors the bot's CHILD_SECRET_POLICIES namespaces in
// deploy/fleet_supervisor.mjs (the env names that belong to it). `signerPrefix` is the bot's keepers_evm/evm_live_signer.mjs
// prefix. `chainHelpers` capture literals the bot turns into NAME_<chainId>.
const BOTS = Object.freeze({
  keepers_evm: { host: "tokyo", ns: [/^KEEPER_/], signerPrefix: "KEEPER" },
  evm_hidden_edges_bot: { host: "tokyo", ns: [/^HIDDEN_EDGES_/, /^EULER_/, /^FIREPIT_/, /^MORPHO_/], signerPrefix: "HIDDEN_EDGES" },
  oracle_rebase_bot: { host: "tokyo", ns: [/^ORACLE_REBASE_/, /^ORACLE_LAG_/, /^PENDLE_ARB_/, /^REBASE_ARB_/], signerPrefix: "ORACLE_REBASE" },
  stablecoin_depeg_bot: { host: "tokyo", ns: [/^STABLE_DEPEG_/], signerPrefix: "STABLE_DEPEG" },
  // univ4_fluid_live_plans.mjs parseChainAddressLists(env, "X") reads X_<chainId>
  univ4_fluid_bot: { host: "tokyo", ns: [/^UNIV4_/, /^FLUID_/, /^OEV_/], signerPrefix: "UNIV4_FLUID",
    chainHelpers: [/\bparseChainAddressLists\(\s*\w+\s*,\s*["']([A-Z][A-Z0-9_]+)["']\s*\)/g] },
  sui_mev_bot: { host: "tokyo", ns: [/^APEX_SUI_/, /^SUI_MEV_/] },
  hypercore_evm_arb: { host: "tokyo", ns: [/^HYPERCORE_ARB_/] },
  // pga_runner.mjs loadConfig k("PGA_X") reads PGA_X_<chainId>
  pga_gas_optimizer: { host: "tokyo", ns: [/^PGA_/], chainHelpers: [/\bk\(\s*["']([A-Z][A-Z0-9_]+)["']\s*\)/g] },
  sol_jito_bot: { host: "eu", ns: [/^SOL_JITO_/, /^SOL_RPC_/, /^APEX_SOL_/, /^JITO_/] },
  meme_jito_bot: { host: "eu", ns: [/^MEME_JITO_/] },
});

// Read by a bot but deliberately left out of the templates. Every entry says why.
const SECRET_INLINE = "inline secret: templates document only the *_FILE path form; a raw key never goes in a deploy env";
const STATE_PATH = "state / kill-switch / lock path: the fleet runs every bot under state/paper (the only writable path of the systemd unit) at its code default";
const LOG_ROTATION = "log rotation size: code default; not an opportunity or risk input";
const DEV_ADDON = "local Rust N-API addon path for development; the deploy image ships the addon";
const SAMPLE = "offline fixture switch (--sample); never set on a host";
const LEGACY_ALIAS = "legacy single-URL alias of the *_URLS list the template documents";
const DISPLAY = "display name only; the chain is the *_CHAIN_ID checked against eth_chainId";
const RETIRED = "retired: any value refuses the start (SHIO_ENDPOINT_REMOVED)";
const CADENCE = "poll / timeout / cache / concurrency tuning with a bounded code default; see the bot's env.example";
const INTERNAL = Object.freeze({
  KEEPER_PRIVATE_KEY: SECRET_INLINE, KEEPER_RELAY_AUTH_KEY: SECRET_INLINE,
  HIDDEN_EDGES_PRIVATE_KEY: SECRET_INLINE, HIDDEN_EDGES_RELAY_AUTH_KEY: SECRET_INLINE,
  ORACLE_REBASE_PRIVATE_KEY: SECRET_INLINE, ORACLE_REBASE_RELAY_AUTH_KEY: SECRET_INLINE,
  STABLE_DEPEG_PRIVATE_KEY: SECRET_INLINE, STABLE_DEPEG_RELAY_AUTH_KEY: SECRET_INLINE,
  UNIV4_FLUID_PRIVATE_KEY: SECRET_INLINE, UNIV4_FLUID_RELAY_AUTH_KEY: SECRET_INLINE,
  APEX_SUI_PRIVATE_KEY: SECRET_INLINE, APEX_SOL_PRIVATE_KEY: SECRET_INLINE, MEME_JITO_PRIVATE_KEY: SECRET_INLINE,

  KEEPER_STATE_DIR: STATE_PATH, KEEPER_HALT_FILE: STATE_PATH, HIDDEN_EDGES_STATE_DIR: STATE_PATH,
  ORACLE_REBASE_STATE_DIR: STATE_PATH, STABLE_DEPEG_STATE_DIR: STATE_PATH, UNIV4_FLUID_STATE_DIR: STATE_PATH,
  UNIV4_FLUID_HALT_FILE: STATE_PATH, SUI_MEV_STATE_DIR: STATE_PATH, SUI_MEV_SIGNER_LOCK_DIR: STATE_PATH,
  HYPERCORE_ARB_STATE_DIR: STATE_PATH, PGA_STATE_DIR: STATE_PATH, PGA_HALT_FILES: STATE_PATH, SOL_JITO_STATE_DIR: STATE_PATH,

  KEEPER_LOG_MAX_BYTES: LOG_ROTATION, KEEPER_LOG_MAX_FILES: LOG_ROTATION, UNIV4_FLUID_LOG_MAX_BYTES: LOG_ROTATION,
  UNIV4_FLUID_LOG_MAX_FILES: LOG_ROTATION, SOL_JITO_MAX_LOG_BYTES: LOG_ROTATION, SOL_JITO_MAX_LOG_FILES: LOG_ROTATION,
  PGA_EVENTS_MAX_BYTES: LOG_ROTATION, PGA_EVENTS_KEEP: LOG_ROTATION,

  STABLE_DEPEG_RUST_NAPI_PATH: DEV_ADDON, UNIV4_FLUID_RUST_NAPI_PATH: DEV_ADDON,
  UNIV4_FLUID_USE_SAMPLE: SAMPLE,
  KEEPER_ETH_RPC_URL: LEGACY_ALIAS, KEEPER_BASE_RPC_URL: LEGACY_ALIAS, KEEPER_ETH_WS_URL: LEGACY_ALIAS,
  KEEPER_BASE_WS_URL: LEGACY_ALIAS, UNIV4_FLUID_RPC_URL: LEGACY_ALIAS,
  MORPHO_CHAIN_NAME: DISPLAY, EULER_CHAIN_NAME: DISPLAY, FIREPIT_CHAIN_NAME: DISPLAY, ORACLE_LAG_CHAIN_NAME: DISPLAY,
  REBASE_ARB_CHAIN_NAME: DISPLAY, PENDLE_ARB_CHAIN_NAME: DISPLAY,
  APEX_SUI_SHIO_ENDPOINT: RETIRED,

  KEEPER_POLL_MS: CADENCE, UNIV4_FLUID_POLL_MS: CADENCE, SOL_JITO_POLL_MS: CADENCE, PGA_POLL_MS: CADENCE,
  PGA_RPC_TIMEOUT_MS: CADENCE, SOL_JITO_RPC_TIMEOUT_MS: CADENCE, SOL_JITO_SPEED_STACK: CADENCE,
  HIDDEN_EDGES_STATIC_META_TTL_MS: CADENCE, HIDDEN_EDGES_MORPHO_INDEX_MAX_CHUNKS: CADENCE,
  ORACLE_LAG_RPC_CONCURRENCY: CADENCE, ORACLE_LAG_RPC_BATCH_SIZE: CADENCE, STABLE_DEPEG_HYDRATION_CONCURRENCY: CADENCE,
  SUI_MEV_DEVINSPECT_CONCURRENCY: CADENCE, SUI_MEV_BALANCE_CACHE_TTL_MS: CADENCE, SUI_MEV_GAS_PRICE_TTL_MS: CADENCE,
  SUI_MEV_GAS_PRICE_REFRESH_LEAD_MS: CADENCE, SUI_MEV_HANDOFF_RECHECK_MS: CADENCE, SUI_MEV_STREAM_POLL_MS: CADENCE,
});

// Bot-namespace template lines that no code reads yet. The template keeps them (older filled copies stay valid) and its
// comment must say NOT READ.
const UNREAD_TEMPLATE_LINES = Object.freeze({
});

// Template lines (or internal names) for an open PR that is about to start reading them. A Lane A template change cannot
// share a PR with the Lane B code that reads the variable, so the documentation lands first. A PENDING name is exempt
// from the "read by nothing" and "no longer unread" checks in both states; kind "internal" also exempts it from the
// "documented" check (a test-only switch the PR adds). Drop an entry once its PR has merged.
const PENDING = Object.freeze({
  KEEPER_PEGKEEPER_POOLS_FILE: { pr: "#776", kind: "template" },
  MEME_JITO_PUMP_WS_URL: { pr: "#778", kind: "template" },
  MEME_JITO_PUMP_COMMITMENT: { pr: "#778", kind: "template" },
  MEME_JITO_PUMP_STALE_MS: { pr: "#778", kind: "template" },
  SUI_MEV_STREAM: { pr: "#769", kind: "template" },
  SOL_JITO_EVENT_BUS_PORT: { pr: "#769", kind: "template" },
  SOL_JITO_EVENT_BUS_SOCKET: { pr: "#769", kind: "template" },
  SUI_MEV_TEST_STDIN_STOP: { pr: "#769", kind: "internal" },
  MEME_JITO_BUS_PORT: { pr: "#779", kind: "template" },
  MEME_JITO_BUS_SOCKET: { pr: "#779", kind: "template" },
  STABLE_DEPEG_EXECUTION_ROUTES_FILE: { pr: "#784", kind: "template" },
  STABLE_DEPEG_TOKEN_ALLOWLIST_FILE: { pr: "#784", kind: "template" },
  KEEPER_SKY_CLIPPERS_JSON: { pr: "#791", kind: "template" },
  KEEPER_SKY_CLIPPERS_FILE: { pr: "#791", kind: "template" },
  KEEPER_BACKRUN_MULTIHOP_POOLS_FILE: { pr: "#788", kind: "template" },
});

const SKIP_DIR = new Set(["node_modules", "test", "tests", "fixtures", "__fixtures__", "target", ".git", "__pycache__"]);
const CODE_RE = /\.(?:mjs|js|cjs)$/;
const isTestFile = (name) => /(?:^|[._-])(?:test|spec|fixture)s?(?:[._-]|$)/i.test(name);

function listFiles(dir, re) {
  const out = [];
  const walk = (d) => {
    let ents;
    try {
      ents = fs.readdirSync(d, { withFileTypes: true });
    } catch {
      return;
    }
    for (const ent of ents) {
      if (ent.isDirectory()) {
        if (!SKIP_DIR.has(ent.name)) walk(path.join(d, ent.name));
      } else if (re.test(ent.name) && !isTestFile(ent.name)) {
        out.push(path.join(d, ent.name));
      }
    }
  };
  walk(dir);
  return out;
}

/** The bot's own code files plus every sibling-folder module they import (transitively), never mev_bot/ or a test. */
function botFiles(bot) {
  const seen = new Set();
  const queue = listFiles(path.join(ROOT, bot), CODE_RE);
  while (queue.length) {
    const f = queue.pop();
    if (seen.has(f)) continue;
    seen.add(f);
    const src = fs.readFileSync(f, "utf8");
    for (const m of src.matchAll(/(?:from\s+|import\(\s*)["'](\.{1,2}\/[^"']+)["']/g)) {
      const dep = path.resolve(path.dirname(f), m[1]);
      if (CODE_RE.test(dep) && fs.existsSync(dep) && !isTestFile(path.basename(dep)) && !dep.includes(`${path.sep}mev_bot${path.sep}`)) queue.push(dep);
    }
  }
  return [...seen];
}

const SIGNER_PREFIXES = new Set(Object.values(BOTS).map((s) => s.signerPrefix).filter(Boolean));
const inNs = (name, ns) => ns.some((re) => re.test(name) && name.replace(re, "").length > 0);
const CHAIN = "_<chainId>";

/**
 * Env names a bot reads, as Map(name -> { file, generic }). Static: X.NAME / X?.NAME / X["NAME"] on any *env / *Env
 * object; a namespace-shaped string literal on a line that mentions env or inside a call opened up to two lines above
 * (intEnv(env, "NAME", ...)); `const K = "NAME"` read as env[K]. Patterns: the shared signer's `${P}_NAME[_${cid}]`
 * (generic "<PREFIX>_NAME[_<chainId>]", expanded with the bot's prefix) and a chainHelper literal (NAME_<chainId>).
 */
function readsOf(bot) {
  const spec = BOTS[bot];
  const names = new Map();
  const add = (n, f, generic = null) => {
    if (!names.has(n)) names.set(n, { file: path.relative(ROOT, f).replace(/\\/g, "/"), generic });
  };
  const helperStems = new Map();
  const consts = new Map();
  const indexIdents = new Set();
  for (const f of botFiles(bot)) {
    const src = fs.readFileSync(f, "utf8");
    for (const m of src.matchAll(/\b[A-Za-z_$]*[eE]nv\??\.([A-Z][A-Z0-9_]{2,})\b/g)) add(m[1], f);
    for (const m of src.matchAll(/\b[A-Za-z_$]*[eE]nv\??\.?\[\s*(["'`])([A-Z][A-Z0-9_]{2,})\1\s*\]/g)) add(m[2], f);
    for (const m of src.matchAll(/\b[A-Za-z_$]*[eE]nv\??\.?\[\s*([A-Za-z_$][\w$]*)\s*\]/g)) indexIdents.add(m[1]);
    for (const m of src.matchAll(/\bconst\s+([A-Za-z_$][\w$]*)\s*=\s*(["'`])([A-Z][A-Z0-9_]{3,})\2\s*;/g)) consts.set(m[1], [m[3], f]);
    const lines = src.split("\n");
    lines.forEach((line, i) => {
      if (/env/i.test(lines.slice(Math.max(0, i - 2), i + 1).join("\n"))) {
        for (const m of line.matchAll(/(["'`])([A-Z][A-Z0-9_]{3,})\1/g)) if (inNs(m[2], spec.ns)) add(m[2], f);
      }
      if (spec.signerPrefix) {
        for (const m of line.matchAll(/`\$\{\s*(?:P|prefix)\s*\}((?:_[A-Z0-9]+)+)(_\$\{\s*(?:cid|chainId|id)\s*\})?`/g)) {
          const tail = `${m[1]}${m[2] ? CHAIN : ""}`;
          add(`${spec.signerPrefix}${tail}`, f, `<PREFIX>${tail}`);
        }
      }
    });
    for (const re of spec.chainHelpers ?? []) for (const m of src.matchAll(re)) if (!helperStems.has(m[1])) helperStems.set(m[1], f);
  }
  for (const id of indexIdents) if (consts.has(id)) add(...consts.get(id));
  // a chainHelper literal (k("PGA_RPC_URLS")) is read as PGA_RPC_URLS_<chainId>; its bare name is not an input
  for (const [stem, f] of helperStems) {
    names.delete(stem);
    add(`${stem}${CHAIN}`, f);
  }
  // a bare signer prefix ("UNIV4_FLUID") is an argument, not a variable
  return new Map([...names].filter(([n]) => !SIGNER_PREFIXES.has(n) && inNs(n.replace(/_<chainId>$/, ""), spec.ns)));
}

function templateDoc(host) {
  const text = fs.readFileSync(path.join(ROOT, TEMPLATES[host]), "utf8");
  const lines = text.split(/\r?\n/);
  const assigned = new Map(); // name -> { active, line, value }
  lines.forEach((line, i) => {
    const m = /^(#\s*)?([A-Z<][A-Za-z0-9_<>]*)=(.*)$/.exec(line);
    if (m && !assigned.has(m[2])) assigned.set(m[2], { active: !m[1], line: i + 1, value: m[3] });
  });
  return { text, lines, assigned };
}

function documented(name, info, doc) {
  if (doc.assigned.has(name)) return true;
  if (info.generic && doc.assigned.has(info.generic)) return true;
  if (!name.endsWith(CHAIN)) return false;
  const stem = name.slice(0, -"<chainId>".length);
  for (const n of doc.assigned.keys()) if (n.startsWith(stem) && /^\d+$/.test(n.slice(stem.length))) return true;
  return false;
}

const READS = Object.fromEntries(Object.keys(BOTS).map((b) => [b, readsOf(b)]));
const DOCS = Object.fromEntries(Object.keys(TEMPLATES).map((h) => [h, templateDoc(h)]));
const ALL_READS = new Set(Object.values(READS).flatMap((m) => [...m.keys()]));

test("the scanner still sees each bot's known opportunity inputs", () => {
  const expect = {
    keepers_evm: ["KEEPER_PEGKEEPER_POOLS_JSON", "KEEPER_SKY_VAULTS_JSON", "KEEPER_SKY_DOG_ADDRESS", "KEEPER_NATIVE_USD",
      "KEEPER_NATIVE_USD_<chainId>", "KEEPER_EXECUTOR_V3_ADDRESS_<chainId>", "KEEPER_PRIVATE_KEY_FILE", "KEEPER_LIVE_CHAIN_IDS"],
    evm_hidden_edges_bot: ["MORPHO_TARGETS_FILE", "EULER_OWNERS", "EULER_OWNERS_FILE", "HIDDEN_EDGES_NATIVE_USD", "HIDDEN_EDGES_MORPHO_ROUTES_JSON"],
    oracle_rebase_bot: ["ORACLE_LAG_FEEDS_FILE", "REBASE_ARB_VAULTS_FILE", "PENDLE_ARB_MARKETS_FILE", "ORACLE_REBASE_EXECUTION_ROUTES_JSON"],
    stablecoin_depeg_bot: ["STABLE_DEPEG_POOLS_FILE", "STABLE_DEPEG_TOKEN_ALLOWLIST_JSON", "STABLE_DEPEG_NATIVE_USD_<chainId>",
      "STABLE_DEPEG_EXECUTION_ROUTES_JSON"],
    univ4_fluid_bot: ["UNIV4_FLUID_DISCOVERY_JSON", "UNIV4_FLUID_EXECUTION_ROUTES_JSON", "UNIV4_FLUID_HOOK_ALLOWLIST_<chainId>"],
    sui_mev_bot: ["SUI_MEV_REGISTRY_FILE", "SUI_MEV_CANDIDATES_FILE", "SUI_MEV_ALLOWED_PACKAGES", "APEX_SUI_PRIVATE_KEY_FILE"],
    sol_jito_bot: ["SOL_JITO_LIVE_SNAPSHOT_CONFIG_FILE", "APEX_SOL_KEYPAIR_FILE", "SOL_JITO_LIVE_TRIANGULAR", "SOL_JITO_MAX_TIP_SHARE_BP"],
    meme_jito_bot: ["MEME_JITO_RPC_URLS", "MEME_JITO_PRIVATE_KEY_FILE", "MEME_JITO_FEED_PATH"],
    hypercore_evm_arb: ["HYPERCORE_ARB_POOLS_FILE", "HYPERCORE_ARB_RPC_URLS"],
    pga_gas_optimizer: ["PGA_RPC_URLS_<chainId>", "PGA_NATIVE_USD_MICROS_<chainId>", "PGA_CHAINS"],
  };
  for (const [bot, names] of Object.entries(expect)) {
    for (const n of names) assert.ok(READS[bot].has(n), `${bot}: the scanner no longer sees ${n}`);
  }
  assert.ok(!READS.pga_gas_optimizer.has("PGA_RPC_URLS"), "a chainHelper stem must not count as a bare variable");
  assert.ok(!READS.univ4_fluid_bot.has("UNIV4_FLUID"), "a bare signer prefix is not a variable");
});

for (const [bot, spec] of Object.entries(BOTS)) {
  test(`${bot}: every operator variable it reads is documented in ${TEMPLATES[spec.host]}`, () => {
    const doc = DOCS[spec.host];
    const missing = [...READS[bot]].filter(([n, info]) => !documented(n, info, doc) && !Object.hasOwn(INTERNAL, n)
      && PENDING[n]?.kind !== "internal")
      .map(([n, info]) => `${n} (${info.file})`);
    assert.equal(missing.length, 0,
      `${bot} reads ${missing.length} variable(s) no line of ${TEMPLATES[spec.host]} documents. Add each to that template `
      + `(or, if internal, to INTERNAL with a reason):\n  ${missing.join("\n  ")}`);
  });
}

test("PENDING names belong to a bot namespace and say which PR reads them", () => {
  const nsAll = Object.values(BOTS).flatMap((s) => s.ns);
  for (const [n, { pr, kind }] of Object.entries(PENDING)) {
    assert.ok(inNs(n, nsAll), `${n} is not in any bot namespace`);
    assert.match(pr, /^#\d+$/, `${n}: pr must be a PR number`);
    assert.ok(kind === "template" || kind === "internal", `${n}: kind`);
    if (kind === "template") assert.ok(Object.values(DOCS).some((d) => d.assigned.has(n)), `${n}: a template line is required`);
    else assert.ok(Object.values(DOCS).every((d) => !d.assigned.has(n)), `${n}: an internal name never goes in a template`);
  }
});

test("INTERNAL names are still read and never assigned in a template", () => {
  const stale = Object.keys(INTERNAL).filter((n) => !ALL_READS.has(n));
  assert.deepEqual(stale, [], `INTERNAL lists names no bot reads any more: ${stale.join(", ")}`);
  for (const [host, doc] of Object.entries(DOCS)) {
    const both = Object.keys(INTERNAL).filter((n) => doc.assigned.has(n));
    assert.deepEqual(both, [], `${TEMPLATES[host]} assigns names marked INTERNAL: ${both.join(", ")}`);
  }
});

/** Bot-namespace names some non-bot code reads (Python launchers, deploy scripts), by whole-word search. */
function readElsewhere(names) {
  const pending = new Set(names);
  if (!pending.size) return new Set();
  const found = new Set();
  const files = [
    ...listFiles(path.join(ROOT, "apex"), /\.py$/),
    ...listFiles(path.join(ROOT, "scripts"), /\.(?:py|mjs|js|sh|ps1)$/),
    ...listFiles(path.join(ROOT, "deploy"), /\.(?:mjs|js|py|sh)$/),
  ];
  for (const f of files) {
    const src = fs.readFileSync(f, "utf8");
    for (const n of pending) if (new RegExp(`\\b${n}\\b`).test(src)) found.add(n);
    for (const n of found) pending.delete(n);
    if (!pending.size) break;
  }
  return found;
}

test("no template assigns a bot-namespace variable that nothing reads, unless marked NOT READ", () => {
  const nsAll = Object.values(BOTS).flatMap((s) => s.ns);
  const isReadPattern = (n) => [...ALL_READS].some((r) => r.endsWith(CHAIN)
    && n.startsWith(r.slice(0, -"<chainId>".length)) && /^\d+$/.test(n.slice(r.length - "<chainId>".length)));
  for (const [host, doc] of Object.entries(DOCS)) {
    const candidates = [...doc.assigned.keys()].filter((n) => !n.includes("<") && inNs(n, nsAll) && !ALL_READS.has(n)
      && !isReadPattern(n) && !Object.hasOwn(PENDING, n));
    const elsewhere = readElsewhere(candidates);
    const unread = candidates.filter((n) => !elsewhere.has(n));
    const unmarked = unread.filter((n) => !Object.hasOwn(UNREAD_TEMPLATE_LINES, n));
    assert.deepEqual(unmarked, [], `${TEMPLATES[host]} assigns variables no code reads: ${unmarked.join(", ")}`);
    for (const n of unread) {
      const { line } = doc.assigned.get(n);
      const comment = doc.lines.slice(Math.max(0, line - 6), line - 1).join("\n");
      assert.match(comment, /NOT READ/, `${TEMPLATES[host]}:${line} ${n} is read by nothing; its comment must say NOT READ`);
    }
  }
  const nowRead = Object.keys(UNREAD_TEMPLATE_LINES).filter((n) => ALL_READS.has(n));
  assert.deepEqual(nowRead, [], `UNREAD_TEMPLATE_LINES names a variable a bot now reads (drop it and fix the comment): ${nowRead.join(", ")}`);
});

test("templates stay disarmed and secret-free", () => {
  for (const [host, doc] of Object.entries(DOCS)) {
    for (const [n, { active, value }] of doc.assigned) {
      if (!active || n.includes("<")) continue;
      if (/_(?:ARMED|OPT_IN|ALLOW_LIVE)$|_LIVE_PLANS$|_ALLOW_PUBLIC_MEMPOOL_\d+$/.test(n)) assert.equal(value, "0", `${host}: ${n} must ship 0`);
      if (/(?:PRIVATE_KEY|AUTH_KEY|KEYPAIR)_FILE$|API_KEY$|AUTH_UUID$/.test(n)) assert.equal(value, "", `${host}: ${n} must ship empty`);
      assert.doesNotMatch(value, /^(?:0x)?[0-9a-fA-F]{64}$/, `${host}: ${n} looks like a raw key`);
    }
  }
});

test("templates name the fleet unit's real service user", () => {
  const unit = fs.readFileSync(path.join(ROOT, "deploy/systemd/apex-mev-fleet.service"), "utf8");
  const user = /^User=(\S+)$/m.exec(unit)?.[1];
  assert.ok(user, "apex-mev-fleet.service has no User=");
  for (const [host, doc] of Object.entries(DOCS)) {
    const named = [...doc.text.matchAll(/User=([A-Za-z0-9_-]+)/g)].map((m) => m[1]);
    assert.ok(named.length > 0, `${TEMPLATES[host]} no longer names the service user`);
    for (const u of named) assert.equal(u, user, `${TEMPLATES[host]} says User=${u}; deploy/systemd/apex-mev-fleet.service runs User=${user}`);
  }
});
