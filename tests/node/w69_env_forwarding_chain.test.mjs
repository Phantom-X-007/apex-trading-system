/**
 * W69 env forwarding, end to end (offline: reads files, spawns nothing, no network, no Docker, no systemd).
 *
 *   node --test tests/node/w69_env_forwarding_chain.test.mjs
 *
 * The chain under test, for every bot the env-template parity scanner (tests/node/env_reads_scanner.mjs, the scanner of
 * deploy/test/env_template_parity.test.mjs) says reads a variable that its host's template documents:
 *
 *   operator fills deploy/env_templates/stage1_7_<host>.env.example        (+ this host's secrets file)
 *     -> systemd: /etc/apex/fleet.env (+ /etc/apex/mev-fleet.env), loaded by deploy/systemd/apex-mev-fleet.service
 *        (+ the repo's drop-in examples), simulated from the REAL unit text: Environment=, EnvironmentFile= (which overrides
 *        Environment=, in the unit and in drop-ins), UnsetEnvironment=, ExecStart= resets and %H
 *     -> compose: deploy/.env (+ ${APEX_FLEET_ENV_FILE}), loaded by deploy/compose.yml's fleet-supervisor service, simulated
 *        from the REAL compose text: .env interpolation, env_file: in order, environment: (which overrides env_file: even
 *        when empty), ${VAR:-default}
 *     -> the supervisor's own selection (fleet_supervisor.mjs main --dry-run-plan, with the argv the unit / compose runs)
 *     -> buildChildEnv(parentEnv, spec) for each selected bot
 *     => the bot receives every such variable with the operator's value, and no bot receives another bot's key, key file,
 *        provider token or credentialed endpoint.
 *
 * One parser reads the env files for both runtimes. That is honest only while every active template line sits in the subset
 * systemd's EnvironmentFile= parser and compose's dotenv parser read identically (NAME=value with no quote, '$', backslash or
 * " #"), so the first test pins that subset for the shipped templates.
 *
 * Fixture key values are placeholders built at run time (never key material); no key file is created or read.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { describe, it } from "node:test";

import * as fleet from "../../deploy/fleet_supervisor.mjs";
import {
  BOTS, COMPOSE_SECRETS_PATH, COMPOSE_TEMPLATE_PATH, ROOT, SYSTEMD_SECRETS_PATH, SYSTEMD_TEMPLATE_PATH, TEMPLATES, documentingLine, readsOf, templateDoc,
} from "./env_reads_scanner.mjs";

const read = (rel) => fs.readFileSync(path.join(ROOT, rel), "utf8");
const COMPOSE_TEXT = read("deploy/compose.yml");
const UNIT_TEXT = read("deploy/systemd/apex-mev-fleet.service");
const DROPIN_DIR = "deploy/systemd/apex-mev-fleet.service.d";
const DROPINS = Object.freeze({
  "host-id.conf": read(`${DROPIN_DIR}/host-id.conf.example`),
  "solana-push.conf": read(`${DROPIN_DIR}/solana-push.conf.example`),
});


// ------------------------------------------------------------------------------------------------------------------
// Env-file parsing (the subset systemd and compose agree on; see the header)
// ------------------------------------------------------------------------------------------------------------------
const NAME_RE = /^[A-Za-z_][A-Za-z0-9_]*$/;

/** Non-portable reasons for one active env-file line, or [] when systemd and compose read it the same way. */
function portabilityProblems(line) {
  const m = /^([^=]*)=(.*)$/.exec(line);
  if (!m || !NAME_RE.test(m[1])) return ["not NAME=value"];
  const v = m[2];
  const out = [];
  if (/^\s|\s$/.test(v)) out.push("leading/trailing whitespace");
  if (/["'`]/.test(v)) out.push("quote");
  if (v.includes("$")) out.push("'$' (compose interpolates it, systemd does not)");
  if (v.includes("\\")) out.push("backslash (systemd unescapes it)");
  if (/\s#/.test(v)) out.push("inline ' #' (compose strips it as a comment, systemd keeps it)");
  return out;
}

/** Parse an env file in the portable subset: blank and #/; comment lines skipped, later NAME wins. */
function parseEnvFile(text, label) {
  const out = {};
  text.split(/\r?\n/).forEach((raw, i) => {
    const line = raw.trim();
    if (!line || line.startsWith("#") || line.startsWith(";")) return;
    const problems = portabilityProblems(line);
    assert.deepEqual(problems, [], `${label}:${i + 1} is not portable between systemd and compose: ${problems.join(", ")}`);
    const eq = line.indexOf("=");
    out[line.slice(0, eq)] = line.slice(eq + 1);
  });
  return out;
}

// ------------------------------------------------------------------------------------------------------------------
// systemd: the unit + drop-ins, as systemd compiles a service's environment and ExecStart
// ------------------------------------------------------------------------------------------------------------------
/** [Service] entries of a unit file in order: [{ key, value }]. Continuation lines are refused (none are used). */
function serviceEntries(text, label) {
  const out = [];
  let section = null;
  text.split(/\r?\n/).forEach((raw, i) => {
    const line = raw.trim();
    if (!line || line.startsWith("#") || line.startsWith(";")) return;
    const sec = /^\[(.+)\]$/.exec(line);
    if (sec) {
      section = sec[1];
      return;
    }
    assert.ok(!line.endsWith("\\"), `${label}:${i + 1}: a continuation line is not simulated`);
    const eq = line.indexOf("=");
    assert.ok(eq > 0, `${label}:${i + 1}: not Key=Value`);
    if (section === "Service") out.push({ key: line.slice(0, eq).trim(), value: line.slice(eq + 1).trim() });
  });
  return out;
}

/** systemd specifiers this unit uses (%H, %%); any other is refused so the simulation never guesses. */
function specifiers(value, hostname) {
  return value.replace(/%(.)/g, (_, c) => {
    if (c === "H") return hostname;
    if (c === "%") return "%";
    throw new Error(`unsimulated systemd specifier %${c}`);
  });
}

/** Whitespace-separated words with "..." / '...' quoting (systemd's Environment= / ExecStart= word splitting). */
function words(value) {
  const out = [];
  const re = /"((?:[^"\\]|\\.)*)"|'([^']*)'|(\S+)/g;
  for (const m of value.matchAll(re)) out.push(m[1] !== undefined ? m[1].replace(/\\(.)/g, "$1") : m[2] !== undefined ? m[2] : m[3]);
  return out;
}

/**
 * The supervisor process's environment and argv under systemd. Order (systemd.exec): Environment= assignments (unit, then
 * drop-ins), then every EnvironmentFile= in order, each overriding Environment=, then UnsetEnvironment=. An empty assignment
 * of a list setting resets it. `files` maps an absolute path to its text; a missing "-" file is skipped.
 */
function systemdProcess({ dropIns = [], files, hostname = "test-host" }) {
  const entries = [
    ...serviceEntries(UNIT_TEXT, "apex-mev-fleet.service"),
    ...dropIns.sort().flatMap((name) => serviceEntries(DROPINS[name], name)),
  ];
  let assignments = [];
  let envFiles = [];
  let unset = [];
  let execStart = [];
  for (const { key, value: raw } of entries) {
    const value = specifiers(raw, hostname);
    if (key === "Environment") {
      if (!value) assignments = [];
      else for (const w of words(value)) {
        const eq = w.indexOf("=");
        assert.ok(eq > 0 && NAME_RE.test(w.slice(0, eq)), `Environment=${w}`);
        assignments.push([w.slice(0, eq), w.slice(eq + 1)]);
      }
    } else if (key === "EnvironmentFile") {
      if (!value) envFiles = [];
      else envFiles.push(value);
    } else if (key === "UnsetEnvironment") {
      if (!value) unset = [];
      else unset.push(...words(value));
    } else if (key === "ExecStart") {
      if (!value) execStart = [];
      else execStart.push(value);
    }
  }
  const env = {};
  for (const [k, v] of assignments) env[k] = v;
  const fromFiles = {};
  for (const spec of envFiles) {
    const optional = spec.startsWith("-");
    const p = optional ? spec.slice(1) : spec;
    assert.ok(path.posix.isAbsolute(p), `EnvironmentFile=${spec} must be absolute`);
    if (!Object.hasOwn(files, p)) {
      assert.ok(optional, `EnvironmentFile=${p} is required but missing`);
      continue;
    }
    Object.assign(fromFiles, parseEnvFile(files[p], p));
  }
  Object.assign(env, fromFiles);
  for (const u of unset) {
    const eq = u.indexOf("=");
    if (eq < 0) delete env[u];
    else if (env[u.slice(0, eq)] === u.slice(eq + 1)) delete env[u.slice(0, eq)];
  }
  assert.equal(execStart.length, 1, "a simple service has exactly one ExecStart after resets");
  const [envBin, node, entry, ...argv] = words(execStart[0]);
  assert.deepEqual([envBin, node, entry], ["/usr/bin/env", "node", "deploy/fleet_supervisor.mjs"], `ExecStart=${execStart[0]}`);
  return { env, argv, environmentAssignments: assignments, fromFiles };
}

// ------------------------------------------------------------------------------------------------------------------
// compose: the fleet-supervisor service, as compose resolves a container's environment
// ------------------------------------------------------------------------------------------------------------------
/** The fleet-supervisor block's env_file list, environment map and command, read from the real compose text. */
function composeFleetService() {
  const lines = COMPOSE_TEXT.split(/\r?\n/);
  const start = lines.findIndex((l) => /^ {2}fleet-supervisor:/.test(l));
  assert.ok(start >= 0, "compose.yml has no fleet-supervisor service");
  let end = lines.findIndex((l, i) => i > start && /^(?: {2})?\S/.test(l) && !/^\s*#/.test(l));
  if (end < 0) end = lines.length;
  const block = lines.slice(start + 1, end);
  const sub = (key) => {
    const i = block.findIndex((l) => new RegExp(`^ {4}${key}:`).test(l));
    if (i < 0) return { head: null, body: [] };
    let j = block.findIndex((l, k) => k > i && /^ {0,4}\S/.test(l) && !/^\s*#/.test(l));
    if (j < 0) j = block.length;
    return { head: block[i], body: block.slice(i + 1, j).filter((l) => l.trim() && !/^\s*#/.test(l)) };
  };
  const stripComment = (v) => v.replace(/\s+#.*$/, "").trim();
  const scalar = (v) => {
    const s = stripComment(v);
    if (/^"(.*)"$/.test(s)) return JSON.parse(s);
    if (/^'(.*)'$/.test(s)) return s.slice(1, -1).replace(/''/g, "'");
    return s;
  };
  const envFile = [];
  for (const l of sub("env_file").body) {
    let m;
    if ((m = /^ {6}- path: (.*)$/.exec(l))) envFile.push({ path: scalar(m[1]), required: true });
    else if ((m = /^ {8}required: (true|false)\s*(?:#.*)?$/.exec(l))) envFile.at(-1).required = m[1] === "true";
    else if ((m = /^ {6}- (.*)$/.exec(l))) envFile.push({ path: scalar(m[1]), required: true });
    else assert.fail(`unsimulated env_file line: ${l}`);
  }
  const environment = new Map();
  for (const l of sub("environment").body) {
    const m = /^ {6}([A-Za-z_][A-Za-z0-9_]*):(?: (.*))?$/.exec(l);
    assert.ok(m, `unsimulated environment line: ${l}`);
    assert.ok(m[2] !== undefined && stripComment(m[2]) !== "", `${m[1]}: a bare key (shell passthrough) is not simulated`);
    assert.ok(!environment.has(m[1]), `${m[1]} twice under environment:`);
    environment.set(m[1], scalar(m[2]));
  }
  const cmd = /^ {4}command: (\[.*\])\s*$/.exec(block.find((l) => /^ {4}command:/.test(l)) ?? "");
  assert.ok(cmd, "fleet-supervisor has no one-line JSON command");
  return { envFile, environment, command: JSON.parse(cmd[1]) };
}

/** Compose interpolation: $$, ${VAR}, ${VAR:-default}, ${VAR-default}, ${VAR:?err}, ${VAR?err}; defaults may nest. */
function interpolate(text, vars) {
  let out = "";
  let i = 0;
  while (i < text.length) {
    if (text.startsWith("$$", i)) {
      out += "$";
      i += 2;
    } else if (text.startsWith("${", i)) {
      let depth = 1;
      let j = i + 2;
      while (j < text.length && depth) {
        if (text.startsWith("${", j)) {
          depth++;
          j += 2;
          continue;
        }
        if (text[j] === "}") depth--;
        j++;
      }
      assert.equal(depth, 0, `unterminated \${ in ${text}`);
      const inner = text.slice(i + 2, j - 1);
      const m = /^([A-Za-z_][A-Za-z0-9_]*)(?:(:?[-?])([\s\S]*))?$/.exec(inner);
      assert.ok(m, `unsimulated interpolation \${${inner}}`);
      const [, name, op, arg = ""] = m;
      const val = vars[name];
      const unsetOrEmpty = val === undefined || (op && op.startsWith(":") && val === "");
      if (op === ":-" || op === "-") out += unsetOrEmpty ? interpolate(arg, vars) : val;
      else if (op === ":?" || op === "?") {
        if (unsetOrEmpty) throw new Error(`compose refuses: ${name}: ${arg}`);
        out += val;
      } else out += val ?? "";
      i = j;
    } else if (text[i] === "$" && /[A-Za-z_]/.test(text[i + 1] ?? "")) {
      const m = /^[A-Za-z_][A-Za-z0-9_]*/.exec(text.slice(i + 1));
      out += vars[m[0]] ?? "";
      i += 1 + m[0].length;
    } else {
      out += text[i];
      i++;
    }
  }
  return out;
}

/**
 * The supervisor container's environment and argv under compose: deploy/.env (+ the invoking shell, which wins) drives
 * interpolation; env_file: entries in order (later wins; relative paths from deploy/); then environment:, which wins.
 */
function composeContainer({ files, shell = {} }) {
  const svc = composeFleetService();
  const vars = { ...(Object.hasOwn(files, COMPOSE_TEMPLATE_PATH) ? parseEnvFile(files[COMPOSE_TEMPLATE_PATH], COMPOSE_TEMPLATE_PATH) : {}), ...shell };
  const env = {};
  for (const ef of svc.envFile) {
    const raw = interpolate(ef.path, vars);
    const p = path.posix.isAbsolute(raw) ? raw : path.posix.normalize(path.posix.join("deploy", raw));
    if (!Object.hasOwn(files, p)) {
      assert.ok(!ef.required, `compose env_file ${p} is required but missing`);
      continue;
    }
    Object.assign(env, parseEnvFile(files[p], p));
  }
  const fromFiles = { ...env };
  for (const [k, v] of svc.environment) env[k] = interpolate(v, vars);
  const [node, entry, ...argv] = svc.command;
  assert.equal(node, "node");
  assert.equal(entry, "deploy/fleet_supervisor.mjs");
  return { env, argv, fromFiles, service: svc };
}

// ------------------------------------------------------------------------------------------------------------------
// The supervisor: its own profile / only selection, then buildChildEnv per selected bot
// ------------------------------------------------------------------------------------------------------------------
async function supervisorChildren(env, argv) {
  const modeIdx = argv.indexOf("--run");
  assert.ok(modeIdx >= 0, `the supervisor is started with --run (${argv.join(" ")})`);
  const planArgv = [...argv.slice(0, modeIdx), "--dry-run-plan", ...argv.slice(modeIdx + 1)];
  let out = "";
  let err = "";
  const code = await fleet.main(planArgv, { env, stdout: (s) => { out += s; }, stderr: (s) => { err += s; } });
  assert.equal(code, 0, `--dry-run-plan refused: ${err}`);
  const plan = JSON.parse(out);
  const ids = plan.bots.filter((b) => b.enabled && b.deployed).map((b) => b.id);
  assert.ok(ids.length > 0, "the plan selects no bot");
  const cfg = fleet.resolveConfig({ only: ids });
  const children = {};
  for (const bot of cfg.bots.filter((b) => b.enabled && b.deployed)) children[bot.id] = fleet.buildChildEnv(env, bot, { fleetLiveArmed: false });
  assert.deepEqual(Object.keys(children).sort(), [...ids].sort());
  return { plan, children };
}

// ------------------------------------------------------------------------------------------------------------------
// Fixtures: the operator's filled template and secrets file, per host
// ------------------------------------------------------------------------------------------------------------------
const lower = (n) => n.toLowerCase().replace(/_/g, "-");
const URLISH = /(?:^|_)(?:RPC|WS|URL|URLS|ENDPOINT|ENDPOINTS|RELAYS|SEQUENCER_URLS)(?:_|$)/;

/** A value for a documented line the template ships blank, shaped like what the operator writes there. */
function synthetic(name) {
  if (URLISH.test(name)) {
    // a credentialed endpoint: proves the supervisor's own-namespace rule lets the owner have it (and nobody else)
    const scheme = /(?:^|_)WS(?:_|$)/.test(name) ? "wss" : "https";
    return `${scheme}://${lower(name)}.example.invalid/?api-key=TEST-ONLY-NOT-A-KEY`;
  }
  if (/(?:_FILE|_PATH|_DIR)$/.test(name)) return `/etc/apex/test/${lower(name)}`;
  if (/_JSON$/.test(name)) return "[]";
  return `test-${lower(name)}`;
}

/** Keys and key files, each with the bot(s) that may receive it (every other bot must not). Values are placeholders. */
function secretsFixture(host) {
  const hex = (b) => `0x${b.repeat(32)}`;
  const common = {
    APEX_TELEGRAM_BOT_TOKEN: { value: `${"7".repeat(10)}:${"A".repeat(35)}`, owners: [] },   // the kill switch's: no bot
    APEX_FLEET_NTFY_TOKEN: { value: `tk_${"n".repeat(29)}`, owners: [] },                    // the supervisor's own alert token
    APEX_ALERT_URL: { value: "https://ntfy.example.invalid/apex-private-topic", owners: [] },  // the host's private alert topic
  };
  if (host === "tokyo") {
    const evm = {};
    for (const [bot, p] of [["keepers_evm", "KEEPER"], ["evm_hidden_edges_bot", "HIDDEN_EDGES"], ["oracle_rebase_bot", "ORACLE_REBASE"],
      ["stablecoin_depeg_bot", "STABLE_DEPEG"], ["univ4_fluid_bot", "UNIV4_FLUID"]]) {
      evm[`${p}_PRIVATE_KEY_FILE`] = { value: `/etc/apex/keys/${lower(p)}.key`, owners: [bot] };
      evm[`${p}_RELAY_AUTH_KEY_FILE`] = { value: `/etc/apex/keys/${lower(p)}-relay-auth.key`, owners: [bot] };
    }
    return {
      ...common,
      ...evm,
      APEX_SUI_PRIVATE_KEY_FILE: { value: "/etc/apex/keys/sui.key", owners: ["sui_mev_bot"] },
      APEX_OPERATOR_KEY: { value: hex("a1"), owners: ["mev_bot", "mev_bot_v3"] },             // v3 reuses the v2.5 key (never both in one instance)
      APEX_FELIX_KEEPER_KEY: { value: hex("f2"), owners: ["mev_bot_felix_v3"] },
      APEX_ATOM_SOLVER_KEY: { value: hex("c3"), owners: ["mev_bot_atom"] },
      APEX_EVM_OPERATOR_PRIVATE_KEY_FILE: { value: "/etc/apex/keys/shared-evm.key", owners: [] },  // refused shared key: no bot
      FLASHBOTS_SIGNER: { value: hex("d4"), owners: [] },
      // a credentialed endpoint set in the secrets file instead of the template: the owner gets THIS value (later file wins)
      KEEPER_ETH_RPC_URLS: { value: `https://eth.example.invalid/v2/${"Z".repeat(24)}`, owners: ["keepers_evm"] },
      PGA_RPC_URLS_1: { value: `https://pga.example.invalid/${"T".repeat(24)}/`, owners: ["pga_gas_optimizer"] },
    };
  }
  return {
    ...common,
    APEX_SOL_KEYPAIR_FILE: { value: "/etc/apex/keys/sol-jito.json", owners: ["sol_jito_bot"] },
    MEME_JITO_PRIVATE_KEY_FILE: { value: "/etc/apex/keys/meme-jito.json", owners: ["meme_jito_bot"] },
    SOL_JITO_AUTH_UUID: { value: "0a1b2c3d-0000-1111-2222-333344445555", owners: ["sol_jito_bot"] },
    SOL_JITO_JUPITER_API_KEY: { value: `jup_${"J".repeat(28)}`, owners: ["sol_jito_bot"] },
    MEME_JITO_SWAP_API_KEY: { value: `swp_${"S".repeat(28)}`, owners: ["meme_jito_bot"] },
    SOL_RELAY_X_TOKEN: { value: "ab".repeat(32), owners: ["sol_laserstream_relay"] },
    SOL_RPC_PRIMARY_URL: { value: `https://sol.example.invalid/?api-key=${"0123456789abcdef".repeat(2)}`, owners: ["sol_jito_bot"] },
  };
}

/**
 * The operator's view of one host: every variable a bot on that host reads and the template documents, with the documented
 * value (or, for a blank line, a value shaped like the real one); secret-named blank lines and the secrets fixture go to the
 * secrets file. Returns the two file texts and the final value each name must have in the bot's environment.
 */
function hostFixture(host, { templateOverrides = {} } = {}) {
  const doc = templateDoc(host);
  const secrets = secretsFixture(host);
  const tmpl = {};
  const sec = Object.fromEntries(Object.entries(secrets).map(([k, v]) => [k, v.value]));
  const expect = {}; // bot -> Map(name -> source description)
  for (const [bot, spec] of Object.entries(BOTS)) {
    if (spec.host !== host) continue;
    expect[bot] = new Map();
    for (const [name, info] of readsOf(bot)) {
      const line = documentingLine(name, info, doc);
      if (!line) continue; // undocumented (INTERNAL / PENDING internal): the parity test owns that question
      if (/_ARMED$/.test(name)) continue; // arming flags: forced by buildChildEnv, checked separately
      const concrete = name.includes("<") ? (line.key.includes("<") ? name.replace("<chainId>", "1") : line.key) : name;
      expect[bot].set(concrete, info.file);
      if (Object.hasOwn(sec, concrete)) continue;
      const value = line.value !== "" ? line.value : synthetic(concrete);
      if (line.value === "" && fleet.isSecretEnvName(concrete)) sec[concrete] = value;
      else tmpl[concrete] = value;
    }
  }
  Object.assign(tmpl, templateOverrides);
  // the filled template: the shipped text with each active line rewritten in place, and the rest appended (operator uncomments)
  const pending = new Map(Object.entries(tmpl));
  const lines = doc.lines.map((l) => {
    const m = /^([A-Za-z_][A-Za-z0-9_]*)=(.*)$/.exec(l);
    if (m && pending.has(m[1])) {
      const v = pending.get(m[1]);
      pending.delete(m[1]);
      return `${m[1]}=${v}`;
    }
    return l;
  });
  for (const [k, v] of pending) lines.push(`${k}=${v}`);
  const templateText = `${lines.join("\n")}\n`;
  const secretsText = `${Object.entries(sec).map(([k, v]) => `${k}=${v}`).join("\n")}\n`;
  return { templateText, secretsText, expect, secrets, final: { ...parseEnvFile(templateText, "filled"), ...sec } };
}

// ------------------------------------------------------------------------------------------------------------------
// Assertions shared by every runtime / host / profile
// ------------------------------------------------------------------------------------------------------------------
const SOLANA_SHARED_PROVIDER = /^(?:JITO|HELIUS|TRITON)_/; // fleet_supervisor.mjs SOLANA_PROVIDERS: both Solana bots by design

function assertChain(label, fx, parentEnv, children) {
  let delivered = 0;
  // 1. every documented read of every selected bot arrives with the operator's final value
  for (const [bot, names] of Object.entries(fx.expect)) {
    if (!Object.hasOwn(children, bot)) continue;
    const child = children[bot];
    const lost = [];
    for (const [name, file] of names) {
      const want = fx.final[name];
      if (child[name] !== want) lost.push(`${name} (read in ${file}): parent=${JSON.stringify(parentEnv[name] ?? null)?.slice(0, 60)} child=${JSON.stringify(child[name] ?? null)?.slice(0, 60)}`);
      else delivered++;
    }
    assert.deepEqual(lost, [], `${label}: ${bot} does not receive ${lost.length} of the ${names.size} documented variables it reads:\n  ${lost.join("\n  ")}`);
  }
  // 2. the read-only sidecars get each of their CLOSED variables that the host sets
  for (const spec of fleet.SOLANA_FEED_SIDECARS) {
    if (!Object.hasOwn(children, spec.id)) continue;
    for (const name of spec.envNames) {
      if (!Object.hasOwn(fx.final, name)) continue;
      assert.equal(children[spec.id][name], fx.final[name], `${label}: ${spec.id} does not receive ${name}`);
      delivered++;
    }
  }
  // 3. keys, key files, tokens and credentialed endpoints reach their owner(s) only
  for (const [name, { value, owners }] of Object.entries(fx.secrets)) {
    for (const [bot, child] of Object.entries(children)) {
      if (owners.includes(bot)) assert.equal(child[name], value, `${label}: ${bot} must receive its own ${name}`);
      else assert.ok(!Object.hasOwn(child, name), `${label}: ${bot} received ${name}, which belongs to ${owners.join(",") || "no bot"}`);
    }
  }
  // every credentialed value the operator set under one bot's namespace stays with that bot (and its sidecar, if it reads it)
  for (const [name, value] of Object.entries(fx.final)) {
    if (!fleet.isSecretEnvValue(value) || SOLANA_SHARED_PROVIDER.test(name)) continue;
    const nsOwners = Object.entries(BOTS).filter(([, s]) => s.ns.some((re) => re.test(name))).map(([b]) => b);
    if (nsOwners.length !== 1) continue;
    const sidecarOwners = fleet.SOLANA_FEED_SIDECARS.filter((s) => s.envNames.includes(name)).map((s) => s.id);
    for (const [bot, child] of Object.entries(children)) {
      if (bot === nsOwners[0] || sidecarOwners.includes(bot)) continue;
      assert.ok(!Object.hasOwn(child, name), `${label}: ${bot} received ${nsOwners[0]}'s credentialed ${name}`);
    }
  }
  // 4. disarmed: every child's arming flags are "0" whatever the files say
  for (const [bot, child] of Object.entries(children)) {
    for (const [k, v] of Object.entries(child)) if (/_ARMED$/.test(k)) assert.equal(v, "0", `${label}: ${bot} got ${k}=${v}`);
  }
  return delivered;
}

const SCENARIOS = Object.freeze([
  { host: "tokyo", label: "tokyo (profile tokyo)", expectBots: ["mev_bot", "sui_mev_bot", "keepers_evm", "evm_hidden_edges_bot", "univ4_fluid_bot",
    "oracle_rebase_bot", "pga_gas_optimizer", "stablecoin_depeg_bot", "hypercore_evm_arb"] },
  { host: "tokyo", label: "tokyo (profile tokyo-v3)", templateOverrides: { APEX_FLEET_PROFILE: "tokyo-v3" },
    expectBots: ["mev_bot_v3", "mev_bot_felix_v3", "mev_bot_atom", "sui_mev_bot", "keepers_evm", "evm_hidden_edges_bot", "univ4_fluid_bot",
      "oracle_rebase_bot", "pga_gas_optimizer", "stablecoin_depeg_bot", "hypercore_evm_arb"] },
  { host: "eu", label: "eu (profile eu-solana-meme)", expectBots: ["sol_jito_bot", "meme_jito_bot"] },
]);
const PUSH_BOTS = ["sol_jito_bot", "meme_jito_bot", "sol_laserstream_relay", "sol_snapshot_writer"];
// the push sidecars refuse to start without their bus / writer settings; the dry-run plan does not check them, but give them anyway
const PUSH_SETTINGS = Object.freeze({ SOL_RELAY_EVENT_BUS_PORT: "7311", SOL_RELAY_ENDPOINT: "https://laserstream.example.invalid" });

// ------------------------------------------------------------------------------------------------------------------
describe("W69 env forwarding: operator template -> compose / systemd -> supervisor -> each bot", () => {
  it("every active line of the shipped host templates parses the same under systemd and compose", () => {
    for (const rel of Object.values(TEMPLATES)) parseEnvFile(read(rel), rel);
  });

  it("systemd loads the filled template and then the secrets file; compose loads deploy/.env and then the secrets file", () => {
    const unitFiles = serviceEntries(UNIT_TEXT, "unit").filter((e) => e.key === "EnvironmentFile").map((e) => e.value.replace(/^-/, ""));
    assert.deepEqual(unitFiles, [SYSTEMD_TEMPLATE_PATH, SYSTEMD_SECRETS_PATH]);
    const svc = composeFleetService();
    const resolved = svc.envFile.map((ef) => {
      const p = interpolate(ef.path, {});
      return path.posix.isAbsolute(p) ? p : path.posix.join("deploy", p);
    });
    assert.deepEqual(resolved, [COMPOSE_TEMPLATE_PATH, COMPOSE_SECRETS_PATH]);
  });

  it("compose environment: holds no plain ${NAME:-} forward (it would blank a value the secrets file sets)", () => {
    const { environment } = composeFleetService();
    const plain = [...environment].filter(([k, v]) => v === `\${${k}:-}` || v === `\${${k}}`).map(([k]) => k);
    assert.deepEqual(plain, []);
    // and what it keeps is only pins, arming flags with a "0" default, or non-empty defaults
    for (const [k, v] of environment) {
      const ok = /^"?0"?$/.test(v) || v === "production" || /^\$\{[A-Z0-9_]+:-[^}]/.test(v);
      assert.ok(ok, `compose environment ${k}: ${v} is neither a pin nor a non-empty default`);
    }
  });

  it("no template line silently overrides a value the unit or a repo drop-in sets with Environment=", () => {
    const pins = new Map();
    for (const e of [...serviceEntries(UNIT_TEXT, "unit"), ...Object.entries(DROPINS).flatMap(([n, t]) => serviceEntries(t, n))]) {
      if (e.key !== "Environment" || !e.value) continue;
      for (const w of words(e.value)) pins.set(w.slice(0, w.indexOf("=")), w.slice(w.indexOf("=") + 1));
    }
    for (const rel of Object.values(TEMPLATES)) {
      const t = parseEnvFile(read(rel), rel);
      for (const [k, v] of pins) {
        if (Object.hasOwn(t, k)) assert.equal(t[k], v, `${rel} sets ${k}=${t[k]}, which overrides the unit's Environment=${k}=${v} (EnvironmentFile= wins)`);
      }
    }
  });

  it("the solana-push drop-in runs the unit's own ExecStart plus --profile eu-solana-push", () => {
    const unitExec = serviceEntries(UNIT_TEXT, "unit").filter((e) => e.key === "ExecStart").map((e) => e.value);
    const dropExec = serviceEntries(DROPINS["solana-push.conf"], "drop-in").filter((e) => e.key === "ExecStart").map((e) => e.value);
    assert.deepEqual(dropExec, ["", `${unitExec[0]} --profile eu-solana-push`]);
  });

  for (const runtime of ["systemd", "compose"]) {
    for (const sc of SCENARIOS) {
      it(`${runtime}, ${sc.label}: every bot receives every documented variable it reads, and no other bot's secret`, async () => {
        const fx = hostFixture(sc.host, { templateOverrides: sc.templateOverrides });
        const proc = runtime === "systemd"
          ? systemdProcess({ dropIns: ["host-id.conf"], files: { [SYSTEMD_TEMPLATE_PATH]: fx.templateText, [SYSTEMD_SECRETS_PATH]: fx.secretsText } })
          : composeContainer({ files: { [COMPOSE_TEMPLATE_PATH]: fx.templateText, [COMPOSE_SECRETS_PATH]: fx.secretsText } });
        const { children } = await supervisorChildren(proc.env, proc.argv);
        assert.deepEqual(Object.keys(children).sort(), [...sc.expectBots].sort(), `${runtime} ${sc.label}: selected bots`);
        const delivered = assertChain(`${runtime} ${sc.label}`, fx, proc.env, children);
        assert.ok(delivered > 50, `${runtime} ${sc.label}: only ${delivered} variables checked`);
      });
    }

    it(`${runtime}, eu push mode: the two Solana bots and both read-only sidecars are selected and fed`, async () => {
      const overrides = runtime === "compose" ? { APEX_FLEET_PROFILE: "eu-solana-push", APEX_FLEET_ONLY: "", ...PUSH_SETTINGS } : { ...PUSH_SETTINGS };
      const fx = hostFixture("eu", { templateOverrides: overrides });
      const proc = runtime === "systemd"
        ? systemdProcess({ dropIns: ["host-id.conf", "solana-push.conf"], files: { [SYSTEMD_TEMPLATE_PATH]: fx.templateText, [SYSTEMD_SECRETS_PATH]: fx.secretsText } })
        : composeContainer({ files: { [COMPOSE_TEMPLATE_PATH]: fx.templateText, [COMPOSE_SECRETS_PATH]: fx.secretsText } });
      const { children } = await supervisorChildren(proc.env, proc.argv);
      assert.deepEqual(Object.keys(children).sort(), [...PUSH_BOTS].sort(), `${runtime}: push mode selected ${Object.keys(children)}`);
      assertChain(`${runtime} eu push`, fx, proc.env, children);
      assert.equal(children.sol_laserstream_relay.SOL_RELAY_EVENT_BUS_PORT, "7311");
      assert.equal(children.sol_laserstream_relay.SOL_RELAY_X_TOKEN, "ab".repeat(32));
      assert.ok(!Object.hasOwn(children.sol_snapshot_writer, "SOL_RELAY_X_TOKEN"));
    });
  }

  it("the secrets file wins over the template under both runtimes, and compose environment: no longer blanks it", () => {
    const fx = hostFixture("tokyo");
    const want = fx.secrets.KEEPER_ETH_RPC_URLS.value;
    const sd = systemdProcess({ files: { [SYSTEMD_TEMPLATE_PATH]: fx.templateText, [SYSTEMD_SECRETS_PATH]: fx.secretsText } });
    const co = composeContainer({ files: { [COMPOSE_TEMPLATE_PATH]: fx.templateText, [COMPOSE_SECRETS_PATH]: fx.secretsText } });
    assert.equal(sd.env.KEEPER_ETH_RPC_URLS, want);
    assert.equal(co.env.KEEPER_ETH_RPC_URLS, want);
    // the master switch stays pinned under compose whatever the files say; systemd keeps the unit's documented arming path
    const armed = hostFixture("tokyo", { templateOverrides: { APEX_FLEET_LIVE_ARMED: "1", KEEPER_LIVE_ARMED: "1" } });
    const co2 = composeContainer({ files: { [COMPOSE_TEMPLATE_PATH]: armed.templateText } });
    assert.equal(co2.env.APEX_FLEET_LIVE_ARMED, "0");
  });

  it("the alert topic and heartbeat URL stay with the supervisor (they now arrive with the whole template)", () => {
    const parent = { APEX_ALERT_URL: "https://ntfy.example.invalid/topic", APEX_HEARTBEAT_URL: "https://hc.example.invalid/ping/x", KEEPER_POLL_MS: "500" };
    for (const spec of fleet.FLEET) {
      const child = fleet.buildChildEnv(parent, spec);
      assert.ok(!Object.hasOwn(child, "APEX_ALERT_URL") && !Object.hasOwn(child, "APEX_HEARTBEAT_URL"), spec.id);
      assert.equal(child.KEEPER_POLL_MS, "500");
    }
  });
});
