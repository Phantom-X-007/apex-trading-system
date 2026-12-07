// W69 env forwarding (shared test helper; reads files only, starts nothing).
//
// The variables each fleet bot's own code reads, and what the stage1_7 host templates document. Extracted verbatim from
// deploy/test/env_template_parity.test.mjs (its BOTS table, file walk and readsOf scanner) so the parity test and the
// end-to-end forwarding test (tests/node/w69_env_forwarding_chain.test.mjs) use ONE scanner: a name the parity test says
// a bot reads is exactly a name the forwarding test pushes through compose / systemd and the supervisor.
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

export const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
export const TEMPLATES = Object.freeze({
  tokyo: "deploy/env_templates/stage1_7_tokyo.env.example",
  eu: "deploy/env_templates/stage1_7_eu.env.example",
});

// Where the operator installs the FILLED host template for each runtime, and where the host's secrets file lives (the
// systemd unit's EnvironmentFile= order and the compose fleet-supervisor env_file: order; checked by the forwarding test).
export const SYSTEMD_TEMPLATE_PATH = "/etc/apex/fleet.env";
export const SYSTEMD_SECRETS_PATH = "/etc/apex/mev-fleet.env";
export const COMPOSE_TEMPLATE_PATH = "deploy/.env";
export const COMPOSE_SECRETS_PATH = "/etc/apex/mev-fleet.env";

// Which host runs which bot (deploy/fleet_supervisor.mjs profiles: tokyo = the Tokyo sleeves, eu-solana-meme = the two
// Solana bots; deploy/compose.yml x-vps-profiles). `ns` mirrors the bot's CHILD_SECRET_POLICIES namespaces in
// deploy/fleet_supervisor.mjs (the env names that belong to it). `signerPrefix` is the bot's keepers_evm/evm_live_signer.mjs
// prefix. `chainHelpers` capture literals the bot turns into NAME_<chainId>.
export const BOTS = Object.freeze({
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

const SKIP_DIR = new Set(["node_modules", "test", "tests", "fixtures", "__fixtures__", "target", ".git", "__pycache__"]);
const CODE_RE = /\.(?:mjs|js|cjs)$/;
const isTestFile = (name) => /(?:^|[._-])(?:test|spec|fixture)s?(?:[._-]|$)/i.test(name);

export function listFiles(dir, re) {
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

export const SIGNER_PREFIXES = new Set(Object.values(BOTS).map((s) => s.signerPrefix).filter(Boolean));
export const inNs = (name, ns) => ns.some((re) => re.test(name) && name.replace(re, "").length > 0);
export const CHAIN = "_<chainId>";

/**
 * Env names a bot reads, as Map(name -> { file, generic }). Static: X.NAME / X?.NAME / X["NAME"] on any *env / *Env
 * object; a namespace-shaped string literal on a line that mentions env or inside a call opened up to two lines above
 * (intEnv(env, "NAME", ...)); `const K = "NAME"` read as env[K]. Patterns: the shared signer's `${P}_NAME[_${cid}]`
 * (generic "<PREFIX>_NAME[_<chainId>]", expanded with the bot's prefix) and a chainHelper literal (NAME_<chainId>).
 */
export function readsOf(bot) {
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

export function templateDoc(host) {
  const text = fs.readFileSync(path.join(ROOT, TEMPLATES[host]), "utf8");
  const lines = text.split(/\r?\n/);
  const assigned = new Map(); // name -> { active, line, value }
  lines.forEach((line, i) => {
    const m = /^(#\s*)?([A-Z<][A-Za-z0-9_<>]*)=(.*)$/.exec(line);
    if (m && !assigned.has(m[2])) assigned.set(m[2], { active: !m[1], line: i + 1, value: m[3] });
  });
  return { text, lines, assigned };
}

/** The template line that documents `name` (exact, the signer's generic `<PREFIX>_...` form, or a NAME_<id> sibling), else null. */
export function documentingLine(name, info, doc) {
  if (doc.assigned.has(name)) return { key: name, ...doc.assigned.get(name) };
  if (info.generic && doc.assigned.has(info.generic)) return { key: info.generic, ...doc.assigned.get(info.generic) };
  if (!name.endsWith(CHAIN)) return null;
  const stem = name.slice(0, -"<chainId>".length);
  for (const [n, v] of doc.assigned) if (n.startsWith(stem) && /^\d+$/.test(n.slice(stem.length))) return { key: n, ...v };
  return null;
}

export function documented(name, info, doc) {
  return documentingLine(name, info, doc) !== null;
}
