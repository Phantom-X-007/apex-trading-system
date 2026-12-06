/**
 * Offline test suite for deploy/fleet_supervisor.mjs (Wave 21-E, Pure Lane A).
 *
 *   node --test deploy/test/fleet_supervisor.test.mjs
 *
 * Every supervision test spawns REAL lightweight `node -e` children inside os.tmpdir() (no network, no repository
 * state): a per-test `t.after` shuts each supervisor down and a file-level `after` hook SIGKILLs anything left, so a
 * failing test cannot leave a process behind. apex/security_audit.py scans this directory, so every secret-shaped
 * fixture below is assembled at runtime with join(): no contiguous key, token or private-RPC literal exists in the
 * source.
 */
import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import { EventEmitter } from "node:events";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { after, describe, it } from "node:test";
import { fileURLToPath } from "node:url";

import * as fleet from "../fleet_supervisor.mjs";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const SUPERVISOR = path.resolve(HERE, "..", "fleet_supervisor.mjs");
const REPO_ROOT = path.resolve(HERE, "..", "..");
const IS_WIN = process.platform === "win32";

// ---------------------------------------------------------------------------------------------------------------
// Synthetic secrets, built at runtime so the audit never sees a literal.
// ---------------------------------------------------------------------------------------------------------------
const j = (...parts) => parts.join("");
const HEX64 = j("0x", "ab".repeat(32));
const BARE64 = "cd".repeat(32);
const BEARER = j("Bear", "er ", "Q".repeat(24));
const SK_KEY = j("sk", "-proj-", "Z".repeat(30));
const GH_KEY = j("gh", "p_", "Q".repeat(30));
const AWS_KEY = j("AK", "IA", "B".repeat(16));
const RPC_QUICK = j("https://", "name.quik", "node.pro/", "T".repeat(24), "/");
const RPC_ALCH = j("https://", "eth-mainnet.g.alch", "emy.com/v2/", "K".repeat(24));
const RPC_INFURA = j("wss://", "mainnet.infu", "ra.io/ws/v3/", "I".repeat(32));
const PEM = j("-----BEGIN ", "PRIVATE", " KEY-----\n", "MIIE".repeat(8), "\n-----END ", "PRIVATE", " KEY-----");
const KV_SECRET = j("PRIVATE", "_KEY=", "c".repeat(40));
const RAW_SECRETS = [HEX64, BARE64, "Q".repeat(24), SK_KEY, GH_KEY, AWS_KEY, "T".repeat(24), "K".repeat(24), "I".repeat(32), "c".repeat(40), "MIIEMIIE"];

// ---------------------------------------------------------------------------------------------------------------
// Harness
// ---------------------------------------------------------------------------------------------------------------
const tmpDirs = [];
const supervisors = [];

after(async () => {
  for (const s of supervisors) {
    try {
      await s.shutdown("test_cleanup");
    } catch {
      /* best effort */
    }
    s.killAllNow();
  }
  for (const d of tmpDirs) {
    try {
      fs.rmSync(d, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
    } catch {
      /* temp dir may still be held by a dying child: harmless */
    }
  }
});

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const test = (name, fn) => it(name, { timeout: 90_000 }, fn);

function mkTmp(prefix = "apex-fleet-") {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), prefix));
  tmpDirs.push(d);
  return d;
}

async function waitFor(fn, { timeout = 20_000, interval = 20, what = "condition" } = {}) {
  const end = Date.now() + timeout;
  for (;;) {
    let v;
    try {
      v = await fn();
    } catch {
      v = null;
    }
    if (v) return v;
    if (Date.now() > end) throw new Error(`timed out waiting for ${what}`);
    await sleep(interval);
  }
}

function pidAlive(pid) {
  try {
    process.kill(pid, 0);
    return true;
  } catch (e) {
    return e.code === "EPERM";
  }
}

/** The test process's environment with every arming flag removed. */
function cleanEnv(extra = {}) {
  const env = {};
  for (const [k, v] of Object.entries(process.env)) if (!/ARMED$/i.test(k) && !k.startsWith("APEX_FLEET_")) env[k] = v;
  return { ...env, ...extra };
}

const FAST = {
  tickMs: 20,
  gracefulStopMs: 1500,
  crashWindowMs: 3_600_000,
  maxCrashesInWindow: 100,
  backoffBaseMs: 40,
  backoffMaxMs: 160,
  stableRunMs: 600_000,
  heartbeatStaleMs: 600_000,
  heartbeatGraceMs: 300,
  statusIntervalMs: 50,
  eventsMaxBytes: 1024 * 1024,
  eventsKeep: 3,
  onceTimeoutMs: 20_000,
};

const PRELUDE = `
const fs = require("fs"), path = require("path");
const dir = process.env.APEX_FLEET_STATE_DIR;
const halt = path.join(dir, "HALT");
const status = path.join(dir, "keeper_status.json");
fs.mkdirSync(dir, { recursive: true });
const beat = () => fs.writeFileSync(status, JSON.stringify({ heartbeat_ms: Date.now(), mode: "DRY_RUN" }));
const haltWatch = () => { if (fs.existsSync(halt)) process.exit(3); };
`;
const SCRIPTS = {
  healthy: `${PRELUDE} beat(); setInterval(() => { beat(); haltWatch(); }, 30);`,
  healthyOnce: `${PRELUDE} beat(); process.exit(0);`,
  crash: "process.exit(1);",
  failOnce: "process.exit(2);",
  hangForever: "setInterval(() => {}, 1000);",
  crashAfter400: "setTimeout(() => process.exit(1), 400);",
  selfHalt: `${PRELUDE} fs.writeFileSync(halt, "breaker tripped"); process.exit(3);`,
  staleHeartbeat: `${PRELUDE} beat(); setInterval(haltWatch, 30);`,
  futureHeartbeat: `${PRELUDE} const f = () => fs.writeFileSync(status, JSON.stringify({ heartbeat_ms: Date.now() + 3600000 })); f(); setInterval(() => { f(); haltWatch(); }, 30);`,
  stubborn: `${PRELUDE} process.on("SIGTERM", () => {}); beat(); setInterval(beat, 30);`,
  envDump: `${PRELUDE} fs.writeFileSync(path.join(dir, "env.json"), JSON.stringify(Object.fromEntries(Object.entries(process.env).filter(([k]) => /ARMED/i.test(k))))); beat(); setInterval(() => { beat(); haltWatch(); }, 30);`,
  noisy: `const s = JSON.parse(process.env.FLEET_TEST_SECRETS); for (const x of s) { console.log("out " + x); console.error("err " + x); } setTimeout(() => process.exit(1), 250);`,
};

function fake(id, script, extra = {}) {
  return {
    id,
    label: id,
    command: process.execPath,
    args: ["-e", script],
    onceArgs: ["-e", script],
    statusFile: "keeper_status.json",
    liveArmedKey: `${id.toUpperCase()}_LIVE_ARMED`,
    ...extra,
  };
}

/** Build a supervisor over fake bots; cleanup is registered on the test context. */
function makeSup(ctx, { fleet: table, root = mkTmp(), tunables = {}, env = {}, bots, only, probe, lock = false, paths, gasBalances } = {}) {
  const cfg = fleet.resolveConfig({ root, fleet: table, tunables: { ...FAST, ...tunables }, bots, only, paths });
  const s = new fleet.FleetSupervisor({ cfg, env: cleanEnv(env), probe, lock, gasBalances });
  supervisors.push(s);
  ctx.after(async () => {
    await s.shutdown("test_cleanup");
    s.killAllNow();
  });
  return { s, cfg, root, stateRoot: cfg.stateRoot, botDir: (id) => path.join(cfg.stateRoot, id) };
}

const readStatus = (cfg) => JSON.parse(fs.readFileSync(cfg.paths.status, "utf8"));
const readEvents = (cfg, file = cfg.paths.events) =>
  fs.existsSync(file) ? fs.readFileSync(file, "utf8").split("\n").filter(Boolean).map((l) => JSON.parse(l)) : [];
const eventsOf = (cfg, type, bot) => readEvents(cfg).filter((e) => e.type === type && (bot === undefined || e.bot === bot));
const botState = (t, id) => t.s.bots.get(id);

/** Stub entry points at the real repository-relative paths, so the CLI can be driven end to end in a temp root. */
const STUB = `
import fs from "node:fs";
import path from "node:path";
const dir = process.env.APEX_FLEET_STATE_DIR;
fs.mkdirSync(dir, { recursive: true });
const armed = Object.fromEntries(Object.entries(process.env).filter(([k]) => /ARMED$/i.test(k)));
fs.writeFileSync(path.join(dir, "stub_args.json"), JSON.stringify({ argv: process.argv.slice(2), armed }));
const statusName = process.env.APEX_FLEET_BOT_ID === "pga_gas_optimizer" ? "fee_advisory.json" : "keeper_status.json";
const beat = () => fs.writeFileSync(path.join(dir, statusName), JSON.stringify({ heartbeat_ms: Date.now() }));
beat();
if (process.argv.includes("--once")) process.exit(0);
const started = Date.now();
setInterval(() => {
  beat();
  if (fs.existsSync(path.join(dir, "HALT")) || Date.now() - started > 60000) process.exit(3);
}, 30);
`;

// The 11 bots and their two host profiles, as README_VPS_FLEET.md documents them.
const TOKYO_BOTS = ["mev_bot", "sui_mev_bot", "keepers_evm", "evm_hidden_edges_bot", "univ4_fluid_bot", "oracle_rebase_bot", "pga_gas_optimizer", "stablecoin_depeg_bot", "hypercore_evm_arb"];
const SOLANA_BOTS = ["sol_jito_bot", "meme_jito_bot"];
const ALL_BOT_IDS = fleet.FLEET.map((b) => b.id);
const without = (...skip) => ALL_BOT_IDS.filter((id) => !skip.includes(id));

function makeStubTree(root, ids = ALL_BOT_IDS) {
  for (const spec of fleet.FLEET) {
    if (!ids.includes(spec.id)) continue;
    const file = path.join(root, spec.entry);
    fs.mkdirSync(path.dirname(file), { recursive: true });
    fs.writeFileSync(file, STUB);
  }
  return root;
}

function runCli(args, { env = cleanEnv(), timeout = 60_000 } = {}) {
  return spawnSync(process.execPath, [SUPERVISOR, ...args], { env, encoding: "utf8", timeout, windowsHide: true });
}

// ===============================================================================================================
describe("redaction and secret scrubbing", () => {
  test("redactUrl keeps only scheme://host for private RPC endpoints", () => {
    assert.equal(fleet.redactUrl(RPC_QUICK), "https://name.quiknode.pro/***");
    assert.equal(fleet.redactUrl(RPC_ALCH), "https://eth-mainnet.g.alchemy.com/***");
    assert.equal(fleet.redactUrl(RPC_INFURA), "wss://mainnet.infura.io/***");
    const withUserinfo = j("https://user:", "pw".repeat(8), "@host.example:8545/path?x=1");
    assert.equal(fleet.redactUrl(withUserinfo), "https://host.example:8545/***");
  });

  test("redactUrl leaves bare hosts and sentence punctuation alone and masks unsafe authorities", () => {
    assert.equal(fleet.redactUrl("https://host.example"), "https://host.example");
    assert.equal(fleet.redactUrl("(https://host.example)"), "(https://host.example)");
    // after a path, everything up to the end of the token is masked (same rule as the sealed kit's redactUrl)
    assert.equal(fleet.redactUrl("see https://host.example/."), "see https://host.example/***");
    assert.equal(fleet.redactUrl("https://ho st"), "https://ho st");
    assert.match(fleet.redactUrl("https://us$er@@evil/"), /\*\*\*/);
  });

  test("redactUrl accepts errors and never throws", () => {
    const out = fleet.redactUrl(new Error(`rpc failed ${RPC_ALCH}`));
    assert.ok(!out.includes("K".repeat(24)));
    assert.equal(fleet.redactUrl(null), "");
    assert.equal(fleet.redactUrl(undefined), "");
    assert.equal(fleet.redactUrl(5), "5");
    assert.equal(fleet.redactUrl({ toString() { throw new Error("boom"); } }), "[unprintable]");
  });

  test("scrubSecrets masks every secret shape", () => {
    const raw = [`rpc ${RPC_QUICK}`, HEX64, BARE64, BEARER, SK_KEY, GH_KEY, AWS_KEY, KV_SECRET, PEM].join("\n");
    const out = fleet.scrubSecrets(raw);
    for (const s of RAW_SECRETS) assert.ok(!out.includes(s), `leaked ${s.slice(0, 6)}...`);
    assert.match(out, /\[REDACTED/);
    assert.match(out, /Bearer \[REDACTED\]/);
    assert.match(out, /PRIVATE_KEY=\[REDACTED\]/);
  });

  test("scrubSecrets leaves ordinary log text intact", () => {
    const line = "bot mev_bot exited code=1 signal=null after 1234ms heartbeat_ms=1700000000000";
    assert.equal(fleet.scrubSecrets(line), line);
  });

  test("scrubDeep masks secret-named keys, scrubs strings and stays JSON-safe", () => {
    const cyclic = { name: "c" };
    cyclic.self = cyclic;
    const out = fleet.scrubDeep({
      api_key: "x",
      nested: { Authorization: "abc", ok: "fine" },
      list: [HEX64],
      n: NaN,
      inf: Infinity,
      big: 10n,
      when: new Date(0),
      fn: () => 1,
      err: new Error(`bad ${RPC_QUICK}`),
      cyclic,
    });
    assert.equal(out.api_key, "[REDACTED]");
    assert.equal(out.nested.Authorization, "[REDACTED]");
    assert.equal(out.nested.ok, "fine");
    assert.equal(out.list[0], "0x[REDACTED_HEX64]");
    assert.equal(out.n, null);
    assert.equal(out.inf, null);
    assert.equal(out.big, "10");
    assert.equal(out.when, "1970-01-01T00:00:00.000Z");
    assert.equal(out.fn, null);
    assert.ok(!out.err.includes("T".repeat(24)));
    assert.doesNotThrow(() => JSON.stringify(out));
  });
});

// ===============================================================================================================
describe("environment hardening: every *_LIVE_ARMED is forced to 0", () => {
  const spec = (extra = {}) => ({ id: "mev_bot", liveArmedKey: "APEX_MEV_LIVE_ARMED", stateDir: "/x/y", allowLive: false, ...extra });
  const armedValues = (env) => Object.entries(env).filter(([k]) => /ARMED$/i.test(k));

  test("strips and zeroes every discovered arming key, including unknown names and other spellings", () => {
    const parent = {
      PATH: "/usr/bin",
      APEX_MEV_LIVE_ARMED: "1",
      SOME_NEW_BOT_LIVE_ARMED: "1",
      sui_mev_live_armed: "1",
      APEX_DEPLOY_ARMED: "1",
      APEX_FLEET_LIVE_ARMED: "1",
    };
    const child = fleet.buildChildEnv(parent, spec());
    for (const [k, v] of armedValues(child)) assert.equal(v, "0", `${k} must be 0`);
    assert.equal(child.SOME_NEW_BOT_LIVE_ARMED, "0");
    assert.equal(child.APEX_DEPLOY_ARMED, "0");
    assert.equal(child.APEX_FLEET_LIVE_ARMED, "0");
    assert.ok(!("sui_mev_live_armed" in child), "lower-case spelling must be stripped");
    assert.equal(child.SUI_MEV_LIVE_ARMED, "0");
    assert.equal(child.PATH, "/usr/bin");
  });

  test("every fleet arming key is present and explicit 0 even when the parent has none", () => {
    const child = fleet.buildChildEnv({}, { id: "x" });
    for (const b of fleet.FLEET) assert.equal(child[b.liveArmedKey], "0", b.liveArmedKey);
    assert.equal(child.APEX_JITO_LIVE_ARMED, "0");
    assert.equal(child.APEX_FELIX_LIVE_ARMED, "0");
  });

  test("APEX_FLEET_LIVE_ARMED=1 alone never arms a bot that has not opted in", () => {
    const child = fleet.buildChildEnv({ APEX_FLEET_LIVE_ARMED: "1", APEX_MEV_LIVE_ARMED: "1" }, spec(), { fleetLiveArmed: true });
    assert.equal(child.APEX_MEV_LIVE_ARMED, "0");
  });

  test("allowLive without the fleet flag stays 0", () => {
    for (const armed of [false, undefined, "true", 1]) {
      const child = fleet.buildChildEnv({ APEX_MEV_LIVE_ARMED: "1" }, spec({ allowLive: true }), { fleetLiveArmed: armed });
      assert.equal(child.APEX_MEV_LIVE_ARMED, "0", `fleetLiveArmed=${String(armed)}`);
    }
  });

  test("fleet flag + allowLive + operator value exactly 1 arms only that bot's own key", () => {
    const parent = { APEX_MEV_LIVE_ARMED: "1", SUI_MEV_LIVE_ARMED: "1", KEEPER_LIVE_ARMED: "1" };
    const child = fleet.buildChildEnv(parent, spec({ allowLive: true }), { fleetLiveArmed: true });
    assert.equal(child.APEX_MEV_LIVE_ARMED, "1");
    assert.equal(child.SUI_MEV_LIVE_ARMED, "0");
    assert.equal(child.KEEPER_LIVE_ARMED, "0");
    assert.equal(armedValues(child).filter(([, v]) => v === "1").length, 1);
  });

  test("an operator value that is not exactly 1 (or is ambiguous) never arms", () => {
    for (const v of ["true", " 1", "01", "yes", "0", ""]) {
      const child = fleet.buildChildEnv({ APEX_MEV_LIVE_ARMED: v }, spec({ allowLive: true }), { fleetLiveArmed: true });
      assert.equal(child.APEX_MEV_LIVE_ARMED, "0", JSON.stringify(v));
    }
    const conflicting = fleet.buildChildEnv({ APEX_MEV_LIVE_ARMED: "1", apex_mev_live_armed: "0" }, spec({ allowLive: true }), { fleetLiveArmed: true });
    assert.equal(conflicting.APEX_MEV_LIVE_ARMED, "0");
  });

  test("never mutates the parent environment and tags the child as supervised", () => {
    const parent = Object.freeze({ APEX_MEV_LIVE_ARMED: "1", KEEP: "me" });
    const child = fleet.buildChildEnv(parent, spec());
    assert.equal(parent.APEX_MEV_LIVE_ARMED, "1");
    assert.equal(child.KEEP, "me");
    assert.equal(child.APEX_FLEET_SUPERVISED, "1");
    assert.equal(child.APEX_FLEET_BOT_ID, "mev_bot");
    assert.equal(child.APEX_FLEET_STATE_DIR, "/x/y");
  });

  test("the opt-in path reaches a real child: only the opted-in bot sees 1, and the passthrough is logged", async (ctx) => {
    const t = makeSup(ctx, {
      fleet: [fake("alpha", SCRIPTS.envDump), fake("bravo", SCRIPTS.envDump)],
      bots: { alpha: { allowLive: true } },
      gasBalances: { alpha: { nativeBalanceBase: "1000000000000000000", observedMs: Date.now() } },
      env: { APEX_FLEET_LIVE_ARMED: "1", ALPHA_LIVE_ARMED: "1", BRAVO_LIVE_ARMED: "1" },
    });
    t.s.start();
    const alpha = await waitFor(() => JSON.parse(fs.readFileSync(path.join(t.botDir("alpha"), "env.json"), "utf8")), { what: "alpha env dump" });
    const bravo = await waitFor(() => JSON.parse(fs.readFileSync(path.join(t.botDir("bravo"), "env.json"), "utf8")), { what: "bravo env dump" });
    assert.equal(alpha.ALPHA_LIVE_ARMED, "1");
    assert.equal(alpha.BRAVO_LIVE_ARMED, "0");
    assert.equal(alpha.APEX_FLEET_LIVE_ARMED, "0", "the fleet flag itself is never handed down");
    for (const [k, v] of Object.entries(bravo)) assert.equal(v, "0", `bravo: ${k}`);
    assert.deepEqual(eventsOf(t.cfg, "LIVE_ARMED_PASSTHROUGH").map((e) => e.bot), ["alpha"]);
    assert.equal(eventsOf(t.cfg, "BOT_STARTED", "alpha")[0].live_armed_effective, "1");
    assert.equal(eventsOf(t.cfg, "BOT_STARTED", "bravo")[0].live_armed_effective, "0");
    await t.s.shutdown();
  });

  test("fleetArmedFromEnv arms only on exactly 1 and flags odd values", () => {
    assert.deepEqual(fleet.fleetArmedFromEnv({ APEX_FLEET_LIVE_ARMED: "1" }), { armed: true, note: null });
    assert.deepEqual(fleet.fleetArmedFromEnv({}), { armed: false, note: null });
    assert.deepEqual(fleet.fleetArmedFromEnv({ APEX_FLEET_LIVE_ARMED: "0" }), { armed: false, note: null });
    for (const v of ["true", "yes", " 1", "01", "2"]) {
      assert.deepEqual(fleet.fleetArmedFromEnv({ APEX_FLEET_LIVE_ARMED: v }), { armed: false, note: "NON_BINARY_VALUE_IGNORED" }, v);
    }
  });

  test("running children really see 0 for every arming key, even with the operator environment fully armed", async (ctx) => {
    const t = makeSup(ctx, {
      fleet: [fake("alpha", SCRIPTS.envDump), fake("bravo", SCRIPTS.envDump)],
      env: { APEX_FLEET_LIVE_ARMED: "1", ALPHA_LIVE_ARMED: "1", BRAVO_LIVE_ARMED: "1", APEX_MEV_LIVE_ARMED: "1" },
    });
    t.s.start();
    for (const id of ["alpha", "bravo"]) {
      const dump = await waitFor(() => JSON.parse(fs.readFileSync(path.join(t.botDir(id), "env.json"), "utf8")), { what: `${id} env dump` });
      assert.ok(Object.keys(dump).length >= 3, "child received the arming keys");
      for (const [k, v] of Object.entries(dump)) assert.equal(v, "0", `${id}: ${k}`);
    }
    assert.equal(botState(t, "alpha").liveEffective, "0");
    await t.s.shutdown();
  });
});

// ===============================================================================================================
describe("fleet table, configuration and plan", () => {
  test("the fleet is exactly the eleven zero-capital bots, frozen, with unique valid arming keys", () => {
    assert.deepEqual(ALL_BOT_IDS, [
      "mev_bot", "sui_mev_bot", "keepers_evm", "evm_hidden_edges_bot", "univ4_fluid_bot", "oracle_rebase_bot", "pga_gas_optimizer",
      "sol_jito_bot", "stablecoin_depeg_bot", "hypercore_evm_arb", "meme_jito_bot",
    ]);
    const keys = fleet.FLEET.map((b) => b.liveArmedKey);
    assert.equal(new Set(keys).size, keys.length);
    for (const k of keys) assert.match(k, /^[A-Z0-9_]+_LIVE_ARMED$/);
    assert.ok(Object.isFrozen(fleet.FLEET));
    assert.throws(() => fleet.FLEET.push({}), TypeError);
    assert.ok(fleet.FLEET.every((b) => b.allowLive === undefined), "no bot opts into live by default");
  });

  test("host profiles: nine bots belong on the Tokyo VPS and the two Solana bots on the Frankfurt / Amsterdam / New York VPS", () => {
    const byProfile = (p) => fleet.FLEET.filter((b) => b.hostProfile === p).map((b) => b.id).sort();
    assert.deepEqual(byProfile("tokyo"), [...TOKYO_BOTS].sort());
    assert.deepEqual(byProfile("solana"), [...SOLANA_BOTS].sort());
    assert.equal(byProfile("tokyo").length + byProfile("solana").length, fleet.FLEET.length, "no bot is left without a host profile");
  });

  test("hypercore_evm_arb is a normal Tokyo bot: real runner, dry-run default, its own arming key, no stale 'not built' label", () => {
    const spec = fleet.FLEET.find((b) => b.id === "hypercore_evm_arb");
    assert.equal(spec.hostProfile, "tokyo");
    assert.equal(spec.entry, "hypercore_evm_arb/hypercore_arb_runner.mjs");
    assert.equal(spec.liveArmedKey, "HYPERCORE_ARB_LIVE_ARMED");
    assert.deepEqual([...spec.runArgs], ["--poll-ms", "1000"]);
    assert.deepEqual([...spec.onceArgs], ["--once"]);
    assert.equal(spec.statusFile, "keeper_status.json");
    assert.ok(!/not built|not yet/i.test(spec.label), spec.label);
    assert.ok(fs.statSync(path.join(REPO_ROOT, spec.entry)).isFile(), "the runner ships in this checkout");
    const child = fleet.buildChildEnv({ HYPERCORE_ARB_LIVE_ARMED: "1" }, spec);
    assert.equal(child.HYPERCORE_ARB_LIVE_ARMED, "0");
  });

  test("meme_jito_bot is a Solana-profile bot: disarmed, one-shot --once, own arming key, and no mtime deadman", () => {
    const spec = fleet.FLEET.find((b) => b.id === "meme_jito_bot");
    assert.equal(spec.hostProfile, "solana");
    assert.equal(spec.entry, "meme_jito_bot/meme_jito_runner.mjs");
    assert.equal(spec.liveArmedKey, "MEME_JITO_LIVE_ARMED");
    assert.deepEqual([...spec.runArgs], ["--poll-ms", "1000"]);
    assert.deepEqual([...spec.onceArgs], ["--once"]);
    // The runner rewrites keeper_status.json only when its content changes, so an idle healthy bot has an old mtime:
    // an mtime deadman would kill and quarantine it. The supervisor must therefore not watch that file.
    assert.equal(spec.statusFile, null);
    assert.ok(fs.statSync(path.join(REPO_ROOT, spec.entry)).isFile(), "the runner ships in this checkout");
    const cfg = fleet.resolveConfig({ root: REPO_ROOT, only: ["meme_jito_bot"] });
    const bot = cfg.bots.find((b) => b.id === "meme_jito_bot");
    assert.equal(bot.statusPath, null);
    assert.ok(bot.haltFile.endsWith(path.join("state", "paper", "meme_jito_bot", "HALT")));
    assert.equal(bot.stateDir, path.join(REPO_ROOT, "state", "paper", "meme_jito_bot"));
    assert.equal(fleet.buildChildEnv({}, bot).APEX_FLEET_STATE_DIR, bot.stateDir);
    assert.match(fs.readFileSync(path.join(REPO_ROOT, spec.entry), "utf8"), /new URL\('\.\.\/state\/paper\/meme_jito_bot\/', import\.meta\.url\)/);
  });

  test("meme_jito_bot: every parent arming value is forced to 0 and only fleet flag + allowLive + exact 1 arms it, never a sibling", () => {
    const spec = { ...fleet.FLEET.find((b) => b.id === "meme_jito_bot") };
    const armedAll = Object.fromEntries(fleet.FLEET.map((b) => [b.liveArmedKey, "1"]));
    const disarmed = fleet.buildChildEnv({ ...armedAll, APEX_FLEET_LIVE_ARMED: "1" }, spec, { fleetLiveArmed: true });
    for (const [k, v] of Object.entries(disarmed)) if (/ARMED$/i.test(k)) assert.equal(v, "0", k);
    const armed = fleet.buildChildEnv(armedAll, { ...spec, allowLive: true }, { fleetLiveArmed: true });
    assert.deepEqual(Object.entries(armed).filter(([k, v]) => /ARMED$/i.test(k) && v === "1").map(([k]) => k), ["MEME_JITO_LIVE_ARMED"]);
    assert.equal(armed.APEX_FLEET_BOT_ID, "meme_jito_bot");
    assert.equal(armed.APEX_FLEET_STATE_DIR, "meme_jito_bot");
  });

  test("against this repository all eleven runner entries exist, so every bot is deployed and supervised", () => {
    const cfg = fleet.resolveConfig({ root: REPO_ROOT });
    assert.deepEqual(cfg.bots.filter((b) => b.deployed).map((b) => b.id), ALL_BOT_IDS);
    assert.ok(cfg.bots.every((b) => b.reason === null));
    for (const b of cfg.bots) {
      assert.ok(fs.statSync(path.join(REPO_ROOT, b.entry)).isFile(), b.entry);
      assert.ok(b.cwd === REPO_ROOT && b.haltFile.startsWith(path.join(REPO_ROOT, "state", "paper")), b.id);
    }
  });

  test("a bot whose runner file is missing from a checkout is NOT_DEPLOYED with ENTRY_NOT_FOUND", () => {
    const root = makeStubTree(mkTmp(), without("meme_jito_bot"));
    const cfg = fleet.resolveConfig({ root });
    const ghost = cfg.bots.find((b) => b.id === "meme_jito_bot");
    assert.equal(ghost.deployed, false);
    assert.equal(ghost.reason, "ENTRY_NOT_FOUND");
    assert.equal(cfg.bots.filter((b) => b.deployed).length, 10);
  });

  test("resolveConfig rejects unknown, out-of-range and inconsistent settings", () => {
    const root = mkTmp();
    assert.throws(() => fleet.resolveConfig({ root, tunables: { nope: 1 } }), fleet.ConfigError);
    assert.throws(() => fleet.resolveConfig({ root, tunables: { tickMs: 5 } }), /tickMs/);
    assert.throws(() => fleet.resolveConfig({ root, tunables: { tickMs: 20.5 } }), fleet.ConfigError);
    assert.throws(() => fleet.resolveConfig({ root, tunables: { backoffBaseMs: 2000, backoffMaxMs: 1000 } }), /backoffBaseMs/);
    assert.throws(() => fleet.resolveConfig({ root, tunables: JSON.parse('{"__proto__": 1}') }), fleet.ConfigError);
    assert.throws(() => fleet.resolveConfig({ root, bots: { nope: {} } }), /unknown bot/);
    assert.throws(() => fleet.resolveConfig({ root, only: ["nope"] }), /unknown bot/);
    assert.throws(() => fleet.resolveConfig({ root, bots: { mev_bot: { command: "evil" } } }), /unsupported override/);
    assert.throws(() => fleet.resolveConfig({ root, bots: { mev_bot: { allowLive: "yes" } } }), /boolean/);
    assert.throws(() => fleet.resolveConfig({ root, bots: { mev_bot: { runArgs: ["--poll-ms", "$(id)"] } } }), /argument/);
    assert.throws(() => fleet.resolveConfig({ root, bots: { mev_bot: { heartbeatStaleMs: 1 } } }), /heartbeatStaleMs/);
  });

  test("resolveConfig rejects hostile fleet tables (ids, traversal, duplicates, file names)", () => {
    const root = mkTmp();
    const cmd = (extra) => ({ command: "node", args: [], ...extra });
    assert.throws(() => fleet.resolveConfig({ root, fleet: [cmd({ id: "Bad-ID" })] }), /invalid bot id/);
    assert.throws(() => fleet.resolveConfig({ root, fleet: [cmd({ id: "x", stateDir: "../escape" })] }), /state root/);
    assert.throws(() => fleet.resolveConfig({ root, fleet: [{ id: "x", entry: "../outside.mjs" }] }), /repository root/);
    assert.throws(() => fleet.resolveConfig({ root, fleet: [cmd({ id: "x", statusFile: "a/b.json" })] }), /plain file name/);
    assert.throws(() => fleet.resolveConfig({ root, fleet: [cmd({ id: "x" }), cmd({ id: "x" })] }), /duplicate/);
  });

  test("loadConfigFile accepts tunables + bot overrides and rejects everything else", () => {
    const dir = mkTmp();
    const write = (name, text) => {
      const f = path.join(dir, name);
      fs.writeFileSync(f, text);
      return f;
    };
    const ok = fleet.loadConfigFile(write("ok.json", JSON.stringify({ tunables: { tickMs: 250 }, bots: { mev_bot: { allowLive: true } } })));
    assert.equal(ok.tunables.tickMs, 250);
    assert.throws(() => fleet.loadConfigFile(write("fleet.json", JSON.stringify({ fleet: [] }))), /unsupported config key/);
    assert.throws(() => fleet.loadConfigFile(write("bad.json", "{nope")), /not valid JSON/);
    assert.throws(() => fleet.loadConfigFile(write("arr.json", "[]")), /JSON object/);
    assert.throws(() => fleet.loadConfigFile(write("tun.json", JSON.stringify({ tunables: [] }))), /tunables must be an object/);
    assert.throws(() => fleet.loadConfigFile(write("big.json", JSON.stringify({ tunables: { pad: "x".repeat(70_000) } }))), /64 KiB/);
    assert.throws(() => fleet.loadConfigFile(path.join(dir, "missing.json")), /cannot read/);
  });

  test("buildPlan marks a missing runner NOT_DEPLOYED, forces every arming key to 0 and writes nothing", () => {
    const root = makeStubTree(mkTmp(), without("meme_jito_bot"));
    const cfg = fleet.resolveConfig({ root });
    const plan = fleet.buildPlan(cfg, cleanEnv({ APEX_MEV_LIVE_ARMED: "1" }));
    assert.equal(plan.mode, "DRY_RUN_PLAN");
    assert.equal(plan.summary.bots, 11);
    assert.equal(plan.summary.supervised, 10);
    assert.equal(plan.summary.not_deployed, 1);
    assert.equal(plan.summary.live_armed_effective, 0);
    assert.match(plan.bots.find((b) => b.id === "meme_jito_bot").plan, /^NOT_DEPLOYED/);
    for (const b of plan.bots) {
      assert.equal(b.live_armed_effective, "0", b.id);
      assert.ok(b.armed_keys_forced_to_zero.includes(b.live_armed_key), b.id);
      assert.ok(b.run_command[0] === "node" && !path.isAbsolute(b.run_command[1] ?? "x"), b.id);
    }
    assert.ok(!fs.existsSync(cfg.stateRoot), "the plan must not create the state directory");
  });

  test("buildPlan against this repository supervises all 11 bots with every arming key forced to 0, even when the operator exports all of them as 1", () => {
    const cfg = fleet.resolveConfig({ root: REPO_ROOT });
    const stateExisted = fs.existsSync(cfg.stateRoot);
    const armedAll = Object.fromEntries(fleet.FLEET.map((b) => [b.liveArmedKey, "1"]));
    const plan = fleet.buildPlan(cfg, cleanEnv({ ...armedAll, APEX_FLEET_LIVE_ARMED: "1" }));
    assert.deepEqual([plan.summary.bots, plan.summary.supervised, plan.summary.not_deployed, plan.summary.disabled], [11, 11, 0, 0]);
    assert.equal(plan.summary.live_armed_effective, 0, "no bot opted in, so nothing is armed");
    const meme = plan.bots.find((b) => b.id === "meme_jito_bot");
    assert.deepEqual(
      [meme.host_profile, meme.live_armed_key, meme.live_armed_effective, meme.status_file, meme.deadman_stale_ms],
      ["solana", "MEME_JITO_LIVE_ARMED", "0", null, null],
    );
    assert.deepEqual(meme.run_command, ["node", "meme_jito_bot/meme_jito_runner.mjs", "--poll-ms", "1000"]);
    assert.deepEqual(meme.once_command, ["node", "meme_jito_bot/meme_jito_runner.mjs", "--once"]);
    const hype = plan.bots.find((b) => b.id === "hypercore_evm_arb");
    assert.deepEqual([hype.host_profile, hype.plan, hype.live_armed_effective], ["tokyo", "SUPERVISE", "0"]);
    assert.equal(fs.existsSync(cfg.stateRoot), stateExisted, "a plan never creates the repository's state directory");
  });

  test("buildPlan shows 1 only for the single bot that opted in with the fleet flag and its own key", () => {
    const root = makeStubTree(mkTmp());
    const cfg = fleet.resolveConfig({ root, bots: { sui_mev_bot: { allowLive: true } } });
    const env = cleanEnv({ APEX_FLEET_LIVE_ARMED: "1", SUI_MEV_LIVE_ARMED: "1", APEX_MEV_LIVE_ARMED: "1" });
    const plan = fleet.buildPlan(cfg, env);
    assert.deepEqual(plan.bots.filter((b) => b.live_armed_effective === "1").map((b) => b.id), ["sui_mev_bot"]);
    assert.equal(plan.summary.live_armed_effective, 1);
    assert.equal(plan.fleet_live_armed, true);
  });

  test("--only disables every other bot in the plan", () => {
    const root = makeStubTree(mkTmp());
    const plan = fleet.buildPlan(fleet.resolveConfig({ root, only: ["mev_bot", "sol_jito_bot"] }), cleanEnv());
    assert.equal(plan.summary.supervised, 2);
    assert.equal(plan.summary.disabled, 9);
    assert.deepEqual(plan.bots.filter((b) => b.plan === "SUPERVISE").map((b) => b.host_profile).sort(), ["solana", "tokyo"]);
  });

  test("a host selects its own bots: the Tokyo set and the Solana set partition the fleet with no overlap", () => {
    const root = makeStubTree(mkTmp());
    const tokyo = fleet.buildPlan(fleet.resolveConfig({ root, only: TOKYO_BOTS }), cleanEnv());
    assert.deepEqual([tokyo.summary.supervised, tokyo.summary.disabled], [9, 2]);
    assert.ok(tokyo.bots.filter((b) => b.plan === "SUPERVISE").every((b) => b.host_profile === "tokyo"));
    const solana = fleet.buildPlan(fleet.resolveConfig({ root, only: SOLANA_BOTS }), cleanEnv());
    assert.deepEqual([solana.summary.supervised, solana.summary.disabled], [2, 9]);
    assert.ok(solana.bots.filter((b) => b.plan === "SUPERVISE").every((b) => b.host_profile === "solana"));
    assert.deepEqual([...TOKYO_BOTS, ...SOLANA_BOTS].sort(), [...ALL_BOT_IDS].sort());
  });
});

// ===============================================================================================================
describe("heartbeat reader", () => {
  const write = (dir, name, body) => {
    const f = path.join(dir, name);
    fs.writeFileSync(f, typeof body === "string" ? body : JSON.stringify(body));
    return f;
  };

  test("reads heartbeat_ms, asOfUtc and falls back to mtime", () => {
    const dir = mkTmp();
    const now = Date.now();
    const a = fleet.readHeartbeat(write(dir, "a.json", { heartbeat_ms: now - 2000 }), now);
    assert.deepEqual([a.ok, a.source, a.age_ms], [true, "heartbeat_ms", 2000]);
    const b = fleet.readHeartbeat(write(dir, "b.json", { asOfUtc: new Date(now - 3000).toISOString() }), now);
    assert.deepEqual([b.ok, b.source, b.age_ms], [true, "asOfUtc", 3000]);
    const c = fleet.readHeartbeat(write(dir, "c.json", { mode: "DRY_RUN" }), now);
    assert.deepEqual([c.ok, c.source], [true, "mtime"]);
    assert.ok(c.age_ms < 10_000);
    const d = fleet.readHeartbeat(write(dir, "d.json", "{ not json"), now);
    assert.deepEqual([d.ok, d.source], [true, "mtime"]);
  });

  test("missing, future-dated and non-file heartbeats are not ok", () => {
    const dir = mkTmp();
    const now = Date.now();
    assert.deepEqual(fleet.readHeartbeat(path.join(dir, "nope.json"), now).reason, "MISSING");
    const future = fleet.readHeartbeat(write(dir, "f.json", { heartbeat_ms: now + 3_600_000 }), now);
    assert.deepEqual([future.ok, future.reason], [false, "FUTURE_DATED"]);
    const near = fleet.readHeartbeat(write(dir, "n.json", { heartbeat_ms: now + 1000 }), now);
    assert.equal(near.ok, true);
    assert.equal(near.age_ms, 0);
    assert.equal(fleet.readHeartbeat(dir, now).reason, "NOT_A_FILE");
  });
});

// ===============================================================================================================
describe("supervision, backoff and crash-loop quarantine", () => {
  test("starts every enabled bot and writes a valid status file", async (ctx) => {
    const t = makeSup(ctx, { fleet: [fake("alpha", SCRIPTS.healthy), fake("bravo", SCRIPTS.healthy)] });
    t.s.start();
    const st = await waitFor(() => {
      const s = readStatus(t.cfg);
      return s.bots.alpha.state === "RUNNING" && s.bots.bravo.state === "RUNNING" && s;
    });
    assert.equal(st.schema, fleet.STATUS_SCHEMA);
    assert.equal(st.clock, "pc_ms");
    assert.equal(st.supervisor.state, "RUNNING");
    assert.equal(st.supervisor.fleet_live_armed, false);
    assert.notEqual(st.bots.alpha.pid, st.bots.bravo.pid);
    for (const id of ["alpha", "bravo"]) {
      assert.ok(pidAlive(st.bots[id].pid), `${id} alive`);
      assert.equal(st.bots[id].live_armed_effective, "0");
      assert.equal(st.bots[id].total_starts, 1);
    }
    const pids = [st.bots.alpha.pid, st.bots.bravo.pid];
    await t.s.shutdown();
    for (const pid of pids) assert.ok(!pidAlive(pid), `pid ${pid} must be gone after shutdown`);
  });

  test("a crashing bot restarts while its healthy sibling is never touched", async (ctx) => {
    const t = makeSup(ctx, { fleet: [fake("alpha", SCRIPTS.crash), fake("bravo", SCRIPTS.healthy)] });
    t.s.start();
    await waitFor(() => botState(t, "alpha").totalStarts >= 3, { what: "alpha restarted 3 times" });
    const bravo = botState(t, "bravo");
    assert.equal(bravo.totalStarts, 1);
    assert.equal(bravo.state, "RUNNING");
    assert.ok(bravo.alive());
    assert.equal(bravo.totalFailures, 0);
    await t.s.shutdown();
  });

  test("backoff doubles from the base and caps at the maximum", async (ctx) => {
    const t = makeSup(ctx, { fleet: [fake("alpha", SCRIPTS.crash)], tunables: { backoffBaseMs: 40, backoffMaxMs: 160 } });
    t.s.start();
    await waitFor(() => eventsOf(t.cfg, "BOT_BACKOFF", "alpha").length >= 5, { what: "five backoffs" });
    const seq = eventsOf(t.cfg, "BOT_BACKOFF", "alpha").slice(0, 5);
    assert.deepEqual(seq.map((e) => e.backoff_ms), [40, 80, 160, 160, 160]);
    assert.deepEqual(seq.map((e) => e.consecutive_failures), [1, 2, 3, 4, 5]);
    await t.s.shutdown();
  });

  test("a run that lasts stableRunMs resets the backoff exponent", async (ctx) => {
    const t = makeSup(ctx, {
      fleet: [fake("alpha", SCRIPTS.crashAfter400)],
      tunables: { stableRunMs: 200, backoffBaseMs: 40, backoffMaxMs: 640 },
    });
    t.s.start();
    await waitFor(() => eventsOf(t.cfg, "BOT_BACKOFF", "alpha").length >= 3, { what: "three backoffs" });
    const seq = eventsOf(t.cfg, "BOT_BACKOFF", "alpha").slice(0, 3);
    assert.deepEqual(seq.map((e) => e.backoff_ms), [40, 40, 40]);
    assert.deepEqual(seq.map((e) => e.consecutive_failures), [1, 1, 1]);
    await t.s.shutdown();
  });

  test("a crash loop is quarantined without harming siblings, and stays quarantined", async (ctx) => {
    const t = makeSup(ctx, {
      fleet: [fake("alpha", SCRIPTS.crash), fake("bravo", SCRIPTS.healthy)],
      tunables: { maxCrashesInWindow: 3 },
    });
    t.s.start();
    await waitFor(() => botState(t, "alpha").state === "QUARANTINED", { what: "alpha quarantined" });
    const alpha = botState(t, "alpha");
    assert.equal(alpha.totalStarts, 3);
    await sleep(500);
    assert.equal(alpha.totalStarts, 3, "no spawn after quarantine");
    assert.equal(alpha.state, "QUARANTINED");
    const bravo = botState(t, "bravo");
    assert.equal(bravo.state, "RUNNING");
    assert.equal(bravo.totalStarts, 1);
    const q = eventsOf(t.cfg, "BOT_QUARANTINED", "alpha");
    assert.equal(q.length, 1);
    assert.equal(q[0].crashes_in_window, 3);
    const st = readStatus(t.cfg);
    assert.equal(st.summary.QUARANTINED, 1);
    assert.equal(st.summary.RUNNING, 1);
    assert.ok(st.bots.alpha.quarantined_since_ms > 0);
    assert.ok(!fs.existsSync(path.join(t.botDir("alpha"), "HALT")), "quarantine never writes a HALT file");
    assert.ok(!fs.existsSync(path.join(t.botDir("bravo"), "HALT")));
    await t.s.shutdown();
  });

  test("crashes spaced further apart than the rolling window never quarantine", async (ctx) => {
    const t = makeSup(ctx, {
      fleet: [fake("alpha", SCRIPTS.crash)],
      tunables: { crashWindowMs: 100, maxCrashesInWindow: 3, backoffBaseMs: 150, backoffMaxMs: 150 },
    });
    t.s.start();
    await waitFor(() => botState(t, "alpha").totalStarts >= 5, { what: "five spaced crashes" });
    assert.notEqual(botState(t, "alpha").state, "QUARANTINED");
    assert.equal(eventsOf(t.cfg, "BOT_QUARANTINED").length, 0);
    assert.ok(botState(t, "alpha").crashTimes.length <= 2);
    await t.s.shutdown();
  });

  test("the owner's release marker un-quarantines a bot with fresh counters", async (ctx) => {
    const t = makeSup(ctx, { fleet: [fake("alpha", SCRIPTS.crash)], tunables: { maxCrashesInWindow: 3 } });
    t.s.start();
    await waitFor(() => botState(t, "alpha").state === "QUARANTINED");
    const marker = path.join(t.stateRoot, "fleet_release", "alpha");
    fs.mkdirSync(path.dirname(marker), { recursive: true });
    fs.writeFileSync(marker, "");
    await waitFor(() => botState(t, "alpha").totalStarts > 3, { what: "restart after release" });
    assert.ok(!fs.existsSync(marker), "marker consumed");
    assert.equal(eventsOf(t.cfg, "QUARANTINE_RELEASED", "alpha").length, 1);
    await waitFor(() => botState(t, "alpha").state === "QUARANTINED" && botState(t, "alpha").totalStarts === 6, { what: "re-quarantined after 3 fresh crashes" });
    await t.s.shutdown();
  });

  test("a bot whose binary cannot be spawned is a counted crash, quarantined, and the supervisor survives", async (ctx) => {
    const missing = path.join(mkTmp(), "no-such-binary");
    const t = makeSup(ctx, {
      fleet: [fake("ghost", "", { command: missing }), fake("bravo", SCRIPTS.healthy)],
      tunables: { maxCrashesInWindow: 3 },
    });
    t.s.start();
    await waitFor(() => botState(t, "ghost").state === "QUARANTINED", { what: "ghost quarantined" });
    const ghost = botState(t, "ghost");
    assert.equal(ghost.lastExit.reason, "SPAWN_ERROR");
    assert.match(ghost.lastExit.error, /ENOENT/);
    assert.equal(t.s.state, "RUNNING");
    assert.equal(botState(t, "bravo").state, "RUNNING");
    await t.s.shutdown();
  });

  test("exit code 3 with a HALT file is a self-halt: not a crash, resumes only when HALT is deleted", async (ctx) => {
    const t = makeSup(ctx, { fleet: [fake("alpha", SCRIPTS.selfHalt)] });
    t.s.start();
    await waitFor(() => botState(t, "alpha").state === "BOT_HALTED", { what: "alpha self-halted" });
    const alpha = botState(t, "alpha");
    assert.equal(alpha.totalStarts, 1);
    assert.equal(alpha.totalFailures, 0);
    assert.equal(eventsOf(t.cfg, "BOT_SELF_HALTED", "alpha").length, 1);
    const haltFile = path.join(t.botDir("alpha"), "HALT");
    assert.equal(fs.readFileSync(haltFile, "utf8"), "breaker tripped", "the bot's own HALT is preserved");
    await sleep(300);
    assert.equal(alpha.totalStarts, 1, "no restart while HALT exists");
    fs.unlinkSync(haltFile);
    await waitFor(() => alpha.totalStarts >= 2, { what: "resume after the owner deleted HALT" });
    assert.equal(eventsOf(t.cfg, "BOT_HALT_CLEARED", "alpha").length, 1);
    await t.s.shutdown();
  });

  test("a HALT file that exists before the bot would start keeps it unspawned and untouched", async (ctx) => {
    const t = makeSup(ctx, { fleet: [fake("alpha", SCRIPTS.healthy), fake("bravo", SCRIPTS.healthy)] });
    const haltFile = path.join(t.botDir("alpha"), "HALT");
    fs.mkdirSync(path.dirname(haltFile), { recursive: true });
    fs.writeFileSync(haltFile, "owner stop");
    t.s.start();
    await waitFor(() => botState(t, "alpha").state === "BOT_HALTED" && botState(t, "bravo").state === "RUNNING");
    assert.equal(botState(t, "alpha").totalStarts, 0);
    assert.equal(fs.readFileSync(haltFile, "utf8"), "owner stop");
    await t.s.shutdown();
  });

  test("NOT_DEPLOYED and DISABLED bots are never spawned and never counted as crashes", async (ctx) => {
    const t = makeSup(ctx, {
      fleet: [fake("alpha", SCRIPTS.healthy), fake("ghost", SCRIPTS.healthy, { deployed: false }), fake("quiet", SCRIPTS.healthy)],
      bots: { quiet: { enabled: false } },
    });
    t.s.start();
    await waitFor(() => botState(t, "alpha").state === "RUNNING");
    await sleep(200);
    assert.equal(botState(t, "ghost").state, "NOT_DEPLOYED");
    assert.equal(botState(t, "quiet").state, "DISABLED");
    for (const id of ["ghost", "quiet"]) {
      assert.equal(botState(t, id).totalStarts, 0, id);
      assert.equal(botState(t, id).totalFailures, 0, id);
    }
    assert.equal(readStatus(t.cfg).summary.NOT_DEPLOYED, 1);
    await t.s.shutdown();
  });

  test("--only restricts supervision to the named bots", async (ctx) => {
    const t = makeSup(ctx, { fleet: [fake("alpha", SCRIPTS.healthy), fake("bravo", SCRIPTS.healthy)], only: ["alpha"] });
    t.s.start();
    await waitFor(() => botState(t, "alpha").state === "RUNNING");
    assert.equal(botState(t, "bravo").state, "DISABLED");
    assert.equal(botState(t, "bravo").totalStarts, 0);
    await t.s.shutdown();
  });

  test("a bug thrown while ticking one bot is contained: the sibling keeps running and the fault is logged", async (ctx) => {
    const t = makeSup(ctx, { fleet: [fake("alpha", SCRIPTS.healthy), fake("bravo", SCRIPTS.healthy)] });
    const original = t.s.tickBot.bind(t.s);
    t.s.tickBot = (bot, now) => {
      if (bot.spec.id === "alpha") throw new Error(`boom ${RPC_QUICK}`);
      return original(bot, now);
    };
    t.s.start();
    await waitFor(() => botState(t, "bravo").state === "RUNNING");
    await waitFor(() => eventsOf(t.cfg, "TICK_ERROR", "alpha").length >= 1);
    assert.equal(botState(t, "alpha").totalStarts, 0);
    assert.ok(!JSON.stringify(readEvents(t.cfg)).includes("T".repeat(24)), "the error text is redacted");
    await t.s.shutdown();
  });
});

// ===============================================================================================================
describe("deadman heartbeat watchdog", () => {
  const DEADMAN = { heartbeatGraceMs: 300, heartbeatStaleMs: 700, maxCrashesInWindow: 100 };

  test("a hung bot with a stale heartbeat is killed and restarted; the healthy sibling is untouched", async (ctx) => {
    const t = makeSup(ctx, { fleet: [fake("alpha", SCRIPTS.staleHeartbeat), fake("bravo", SCRIPTS.healthy)], tunables: DEADMAN });
    t.s.start();
    const bravoPid = await waitFor(() => botState(t, "bravo").pid);
    await waitFor(() => eventsOf(t.cfg, "DEADMAN_STALE", "alpha").length >= 1, { what: "deadman fired for alpha" });
    const ev = eventsOf(t.cfg, "DEADMAN_STALE", "alpha")[0];
    assert.equal(ev.reason, "STALE");
    assert.ok(ev.age_ms > 700, `age ${ev.age_ms}`);
    await waitFor(() => botState(t, "alpha").totalStarts >= 2, { what: "alpha restarted" });
    assert.equal(botState(t, "alpha").lastExit.reason, "DEADMAN_STALE");
    assert.equal(botState(t, "alpha").totalFailures >= 1, true);
    assert.equal(botState(t, "bravo").totalStarts, 1);
    assert.equal(botState(t, "bravo").pid, bravoPid);
    await t.s.shutdown();
  });

  test("a running bot that never writes its status file is killed as MISSING after the grace period", async (ctx) => {
    const t = makeSup(ctx, { fleet: [fake("alpha", SCRIPTS.hangForever)], tunables: { ...DEADMAN, heartbeatGraceMs: 200, heartbeatStaleMs: 400 } });
    t.s.start();
    await waitFor(() => eventsOf(t.cfg, "DEADMAN_STALE", "alpha").length >= 1, { what: "deadman for missing status" });
    assert.equal(eventsOf(t.cfg, "DEADMAN_STALE", "alpha")[0].reason, "MISSING");
    await t.s.shutdown();
  });

  test("a future-dated heartbeat is not trusted", async (ctx) => {
    const t = makeSup(ctx, { fleet: [fake("alpha", SCRIPTS.futureHeartbeat)], tunables: DEADMAN });
    t.s.start();
    await waitFor(() => eventsOf(t.cfg, "DEADMAN_STALE", "alpha").length >= 1, { what: "deadman for future heartbeat" });
    assert.equal(eventsOf(t.cfg, "DEADMAN_STALE", "alpha")[0].reason, "FUTURE_DATED");
    await t.s.shutdown();
  });

  test("a bot with no statusFile is exempt from the deadman", async (ctx) => {
    const t = makeSup(ctx, { fleet: [fake("alpha", SCRIPTS.hangForever, { statusFile: null })], tunables: { ...DEADMAN, heartbeatGraceMs: 100, heartbeatStaleMs: 300 } });
    t.s.start();
    await waitFor(() => botState(t, "alpha").state === "RUNNING");
    await sleep(900);
    assert.equal(botState(t, "alpha").totalStarts, 1);
    assert.equal(eventsOf(t.cfg, "DEADMAN_STALE").length, 0);
    await t.s.shutdown();
  });
});

// ===============================================================================================================
describe("GLOBAL_HALT emergency kill switch", () => {
  const haltOf = (t, id) => path.join(t.botDir(id), "HALT");
  const readHalt = (t, id) => fs.readFileSync(haltOf(t, id), "utf8");

  test("present before start: nothing is ever spawned, every managed bot gets a marker HALT, status says so", async (ctx) => {
    const t = makeSup(ctx, {
      fleet: [fake("alpha", SCRIPTS.healthy), fake("bravo", SCRIPTS.healthy), fake("ghost", SCRIPTS.healthy, { deployed: false }), fake("quiet", SCRIPTS.healthy)],
      bots: { quiet: { enabled: false } },
    });
    fs.mkdirSync(t.stateRoot, { recursive: true });
    fs.writeFileSync(path.join(t.stateRoot, "GLOBAL_HALT"), `sev1 ${BEARER}`);
    t.s.start();
    await waitFor(() => t.s.state === "GLOBAL_HALTED");
    await sleep(200);
    for (const id of ["alpha", "bravo", "ghost", "quiet"]) assert.equal(botState(t, id).totalStarts, 0, `${id} never spawned`);
    for (const id of ["alpha", "bravo", "ghost"]) assert.ok(readHalt(t, id).startsWith(fleet.HALT_MARKER), `${id} HALT marker`);
    assert.ok(!fs.existsSync(haltOf(t, "quiet")), "disabled bots are not managed, so no HALT");
    assert.equal(eventsOf(t.cfg, "BOT_STARTED").length, 0);
    const st = readStatus(t.cfg);
    assert.equal(st.supervisor.state, "GLOBAL_HALTED");
    assert.equal(st.global_halt.present, true);
    assert.equal(st.global_halt.path, "state/paper/GLOBAL_HALT");
    assert.ok(!st.global_halt.note.includes("Q".repeat(24)), "the halt note is scrubbed");
    await t.s.shutdown();
  });

  test("appearing while the fleet runs: HALT files first, then SIGTERM to every child, then GLOBAL_HALTED", async (ctx) => {
    const t = makeSup(ctx, { fleet: [fake("alpha", SCRIPTS.healthy), fake("bravo", SCRIPTS.healthy), fake("charlie", SCRIPTS.healthy)] });
    t.s.start();
    await waitFor(() => ["alpha", "bravo", "charlie"].every((id) => botState(t, id).alive()));
    const pids = ["alpha", "bravo", "charlie"].map((id) => botState(t, id).pid);
    fs.writeFileSync(path.join(t.stateRoot, "GLOBAL_HALT"), "stop everything");
    await waitFor(() => ["alpha", "bravo", "charlie"].every((id) => botState(t, id).state === "GLOBAL_HALTED"), { what: "all bots halted" });
    for (const pid of pids) assert.ok(!pidAlive(pid), `pid ${pid} terminated`);
    for (const id of ["alpha", "bravo", "charlie"]) assert.ok(readHalt(t, id).startsWith(fleet.HALT_MARKER));
    assert.equal(t.s.state, "GLOBAL_HALTED");
    const events = readEvents(t.cfg);
    const lastHaltWrite = Math.max(...events.filter((e) => e.type === "BOT_HALT_WRITTEN").map((e) => e.seq));
    const firstStop = Math.min(...events.filter((e) => e.type === "BOT_STOP_REQUESTED").map((e) => e.seq));
    assert.ok(lastHaltWrite < firstStop, "every HALT file is written before the first SIGTERM");
    assert.equal(events.filter((e) => e.type === "BOT_STOP_REQUESTED").every((e) => e.reason === "GLOBAL_HALT"), true);
    await t.s.shutdown();
  });

  test("refuses restarts for as long as GLOBAL_HALT exists and re-asserts a deleted HALT file", async (ctx) => {
    const t = makeSup(ctx, { fleet: [fake("alpha", SCRIPTS.crash), fake("bravo", SCRIPTS.healthy)] });
    t.s.start();
    await waitFor(() => botState(t, "alpha").totalStarts >= 2);
    fs.writeFileSync(path.join(t.stateRoot, "GLOBAL_HALT"), "");
    await waitFor(() => t.s.state === "GLOBAL_HALTED" && !t.s.anyChildAlive());
    const startsAlpha = botState(t, "alpha").totalStarts;
    const startsBravo = botState(t, "bravo").totalStarts;
    fs.unlinkSync(haltOf(t, "bravo"));
    await sleep(500);
    assert.equal(botState(t, "alpha").totalStarts, startsAlpha, "no restart during halt (even for a crash-looping bot)");
    assert.equal(botState(t, "bravo").totalStarts, startsBravo);
    assert.ok(readHalt(t, "bravo").startsWith(fleet.HALT_MARKER), "deleted HALT re-asserted while GLOBAL_HALT exists");
    await t.s.shutdown();
  });

  test("SIGTERM escalates to SIGKILL after gracefulStopMs, and a repeated stop request sends no second SIGTERM", async (ctx) => {
    const t = makeSup(ctx, { fleet: [fake("alpha", SCRIPTS.healthy)], tunables: { gracefulStopMs: 300 } });
    const calls = [];
    const child = {
      exitCode: null,
      signalCode: null,
      pid: 4242,
      stdout: null,
      stderr: null,
      kill(sig) {
        calls.push(sig);
        if (sig === "SIGKILL") this.signalCode = "SIGKILL";
        return true;
      },
    };
    const bot = botState(t, "alpha");
    Object.assign(bot, { child, pid: 4242, state: "RUNNING", startedMs: Date.now() });
    assert.equal(t.s.requestStop(bot, "GLOBAL_HALT"), true);
    assert.equal(t.s.requestStop(bot, "GLOBAL_HALT"), true);
    assert.deepEqual(calls, ["SIGTERM"]);
    await waitFor(() => calls.includes("SIGKILL"), { what: "force kill" });
    assert.deepEqual(calls, ["SIGTERM", "SIGKILL"]);
    assert.equal(eventsOf(t.cfg, "BOT_FORCE_KILLED", "alpha").length, 1);
    bot.child = null;
    clearTimeout(bot.killTimer);
  });

  test("a child that ignores SIGTERM is dead after a global halt (force-killed where signals can be ignored)", async (ctx) => {
    const t = makeSup(ctx, { fleet: [fake("alpha", SCRIPTS.stubborn)], tunables: { gracefulStopMs: 400 } });
    t.s.start();
    await waitFor(() => botState(t, "alpha").alive());
    await sleep(300);
    const pid = botState(t, "alpha").pid;
    fs.writeFileSync(path.join(t.stateRoot, "GLOBAL_HALT"), "");
    await waitFor(() => botState(t, "alpha").state === "GLOBAL_HALTED", { what: "stubborn bot halted" });
    assert.ok(!pidAlive(pid));
    assert.equal(botState(t, "alpha").lastExit.reason, "GLOBAL_HALT");
    if (!IS_WIN) {
      assert.equal(botState(t, "alpha").lastExit.signal, "SIGKILL");
      assert.equal(eventsOf(t.cfg, "BOT_FORCE_KILLED", "alpha").length, 1);
    } else {
      assert.ok(botState(t, "alpha").lastExit.signal === "SIGTERM" || botState(t, "alpha").lastExit.force_killed);
    }
    await t.s.shutdown();
  });

  test("removing GLOBAL_HALT releases only the supervisor's own HALT files and restarts the fleet fresh", async (ctx) => {
    const t = makeSup(ctx, { fleet: [fake("alpha", SCRIPTS.healthy), fake("bravo", SCRIPTS.healthy)] });
    const foreign = haltOf(t, "alpha");
    fs.mkdirSync(path.dirname(foreign), { recursive: true });
    fs.writeFileSync(foreign, "breaker: rolling revert gas");
    fs.mkdirSync(t.stateRoot, { recursive: true });
    fs.writeFileSync(path.join(t.stateRoot, "GLOBAL_HALT"), "");
    t.s.start();
    await waitFor(() => t.s.state === "GLOBAL_HALTED" && fs.existsSync(haltOf(t, "bravo")));
    assert.equal(fs.readFileSync(foreign, "utf8"), "breaker: rolling revert gas", "a foreign HALT is never overwritten");
    assert.equal(eventsOf(t.cfg, "BOT_HALT_PRESERVED", "alpha").length, 1);
    assert.ok(readHalt(t, "bravo").startsWith(fleet.HALT_MARKER));
    fs.unlinkSync(path.join(t.stateRoot, "GLOBAL_HALT"));
    await waitFor(() => t.s.state === "RUNNING" && botState(t, "bravo").alive(), { what: "bravo restarted" });
    assert.ok(!fs.existsSync(haltOf(t, "bravo")), "own marker released");
    assert.equal(fs.readFileSync(foreign, "utf8"), "breaker: rolling revert gas", "foreign HALT survives the release");
    await sleep(200);
    assert.equal(botState(t, "alpha").state, "BOT_HALTED", "a bot under a foreign HALT stays halted");
    assert.equal(botState(t, "alpha").totalStarts, 0);
    assert.equal(eventsOf(t.cfg, "GLOBAL_HALT_CLEARED").length, 1);
    assert.equal(eventsOf(t.cfg, "HALT_MARKER_RELEASED", "bravo").length, 1);
    await t.s.shutdown();
  });

  test("a full halt-and-resume cycle gives the fleet new processes and fresh crash counters", async (ctx) => {
    const t = makeSup(ctx, { fleet: [fake("alpha", SCRIPTS.healthy)] });
    t.s.start();
    await waitFor(() => botState(t, "alpha").alive());
    const before = botState(t, "alpha").pid;
    const flag = path.join(t.stateRoot, "GLOBAL_HALT");
    fs.writeFileSync(flag, "");
    await waitFor(() => t.s.state === "GLOBAL_HALTED" && !t.s.anyChildAlive());
    fs.unlinkSync(flag);
    await waitFor(() => botState(t, "alpha").alive() && botState(t, "alpha").pid !== before, { what: "new process after resume" });
    assert.equal(botState(t, "alpha").consecutiveFailures, 0);
    assert.equal(botState(t, "alpha").crashTimes.length, 0);
    await t.s.shutdown();
  });

  test("an unreadable GLOBAL_HALT fails closed, and the fleet resumes once it can be read as absent", async (ctx) => {
    let mode = "denied";
    const probe = (file) => {
      if (file.endsWith("GLOBAL_HALT")) {
        if (mode === "denied") throw Object.assign(new Error("denied"), { code: "EACCES" });
        if (mode === "error-result") return { present: true, error: "EIO" };
        return { present: false, error: null };
      }
      return fleet.probeFile(file);
    };
    const t = makeSup(ctx, { fleet: [fake("alpha", SCRIPTS.healthy)], probe });
    t.s.start();
    await waitFor(() => t.s.state === "GLOBAL_HALTED");
    assert.equal(botState(t, "alpha").totalStarts, 0);
    assert.equal(readStatus(t.cfg).global_halt.error, "GLOBAL_HALT_UNREADABLE:EACCES");
    mode = "error-result";
    await sleep(100);
    assert.equal(t.s.state, "GLOBAL_HALTED");
    mode = "absent";
    await waitFor(() => botState(t, "alpha").alive(), { what: "resume after the probe recovers" });
    assert.equal(t.s.state, "RUNNING");
    await t.s.shutdown();
  });

  test("GLOBAL_HALT is re-checked immediately before every spawn (a halt that lands after the tick check still wins)", async (ctx) => {
    // calls: #1 start() marker cleanup, #2 the tick's own check, #3 the pre-spawn re-check (present from here on)
    let calls = 0;
    const probe = (file) => (file.endsWith("GLOBAL_HALT") ? { present: ++calls >= 3, error: null } : fleet.probeFile(file));
    const t = makeSup(ctx, { fleet: [fake("alpha", SCRIPTS.healthy)], probe });
    t.s.start();
    await waitFor(() => t.s.state === "GLOBAL_HALTED");
    assert.equal(botState(t, "alpha").totalStarts, 0, "the pre-spawn check refused the spawn");
    assert.equal(eventsOf(t.cfg, "BOT_STARTED").length, 0);
    assert.ok(fs.existsSync(haltOf(t, "alpha")));
    await t.s.shutdown();
  });

  test("probeFile reports absent only for ENOENT and present for anything that exists", () => {
    const dir = mkTmp();
    assert.deepEqual(fleet.probeFile(path.join(dir, "nope")), { present: false, error: null });
    fs.writeFileSync(path.join(dir, "here"), "");
    assert.deepEqual(fleet.probeFile(path.join(dir, "here")), { present: true, error: null });
    assert.deepEqual(fleet.probeFile(dir), { present: true, error: null });
  });

  test("a plain shutdown stops every child but writes no HALT file and keeps quarantine information", async (ctx) => {
    const t = makeSup(ctx, {
      fleet: [fake("alpha", SCRIPTS.healthy), fake("bravo", SCRIPTS.healthy), fake("loop", SCRIPTS.crash)],
      tunables: { maxCrashesInWindow: 3 },
    });
    t.s.start();
    await waitFor(() => botState(t, "loop").state === "QUARANTINED" && botState(t, "alpha").alive() && botState(t, "bravo").alive());
    const pids = [botState(t, "alpha").pid, botState(t, "bravo").pid];
    await t.s.shutdown("operator");
    for (const pid of pids) assert.ok(!pidAlive(pid));
    const st = readStatus(t.cfg);
    assert.equal(st.supervisor.state, "STOPPED");
    assert.equal(st.bots.alpha.state, "STOPPED");
    assert.equal(st.bots.loop.state, "QUARANTINED");
    for (const id of ["alpha", "bravo", "loop"]) assert.ok(!fs.existsSync(haltOf(t, id)), `${id}: shutdown must not write HALT`);
    assert.equal(eventsOf(t.cfg, "GLOBAL_HALT_ENGAGED").length, 0);
  });
});

// ===============================================================================================================
describe("single-instance lock", () => {
  const lockOf = (t) => t.cfg.paths.lock;

  test("a second supervisor on the same root is refused and the lock is released on shutdown", async (ctx) => {
    const root = mkTmp();
    const a = makeSup(ctx, { fleet: [fake("alpha", SCRIPTS.healthy)], root, lock: true });
    const b = makeSup(ctx, { fleet: [fake("alpha", SCRIPTS.healthy)], root, lock: true });
    a.s.start();
    assert.throws(() => b.s.start(), fleet.LockError);
    assert.equal(JSON.parse(fs.readFileSync(lockOf(a), "utf8")).pid, process.pid);
    await a.s.shutdown();
    assert.ok(!fs.existsSync(lockOf(a)), "lock removed at shutdown");
    const c = makeSup(ctx, { fleet: [fake("alpha", SCRIPTS.healthy)], root, lock: true });
    assert.doesNotThrow(() => c.s.start());
    await c.s.shutdown();
  });

  test("stale locks (dead pid, other boot, garbage) are taken over", async (ctx) => {
    const dead = spawnSync(process.execPath, ["-e", ""], { windowsHide: true }).pid;
    const bootNow = Date.now() - os.uptime() * 1000;
    const cases = [
      { pid: dead, boot_ms: bootNow },
      { pid: process.pid, boot_ms: 1_000 },
      "not json at all",
    ];
    for (const body of cases) {
      const t = makeSup(ctx, { fleet: [fake("alpha", SCRIPTS.healthy)], lock: true });
      fs.mkdirSync(path.dirname(lockOf(t)), { recursive: true });
      fs.writeFileSync(lockOf(t), typeof body === "string" ? body : JSON.stringify(body));
      assert.doesNotThrow(() => t.s.start(), JSON.stringify(body));
      assert.equal(JSON.parse(fs.readFileSync(lockOf(t), "utf8")).pid, process.pid);
      await t.s.shutdown();
    }
  });
});

// ===============================================================================================================
describe("--once mode", () => {
  test("every bot runs once in its one-shot mode and the run exits 0", async (ctx) => {
    const t = makeSup(ctx, {
      fleet: [fake("alpha", SCRIPTS.healthy, { onceArgs: ["-e", SCRIPTS.healthyOnce] }), fake("bravo", SCRIPTS.healthy, { onceArgs: ["-e", SCRIPTS.healthyOnce] })],
      lock: true,
    });
    const result = await t.s.runOnce();
    assert.equal(result.exitCode, 0);
    assert.deepEqual(result.bots, { alpha: "COMPLETED", bravo: "COMPLETED" });
    for (const id of ["alpha", "bravo"]) assert.equal(botState(t, id).totalStarts, 1, "no restart in once mode");
    const st = readStatus(t.cfg);
    assert.equal(st.supervisor.mode, "once");
    assert.equal(st.supervisor.state, "STOPPED");
    assert.equal(eventsOf(t.cfg, "ONCE_FINISHED").length, 1);
    assert.ok(!fs.existsSync(t.cfg.paths.lock), "lock released");
    assert.equal(t.s.timer, null, "no interval left behind");
  });

  test("a failing bot makes the run exit 1 without being restarted or affecting its sibling", async (ctx) => {
    const t = makeSup(ctx, {
      fleet: [fake("alpha", SCRIPTS.healthy, { onceArgs: ["-e", SCRIPTS.failOnce] }), fake("bravo", SCRIPTS.healthy, { onceArgs: ["-e", SCRIPTS.healthyOnce] })],
    });
    const result = await t.s.runOnce();
    assert.equal(result.exitCode, 1);
    assert.deepEqual(result.bots, { alpha: "FAILED", bravo: "COMPLETED" });
    assert.equal(botState(t, "alpha").totalStarts, 1);
    assert.equal(botState(t, "alpha").lastExit.code, 2);
  });

  test("a bot that never finishes is stopped at onceTimeoutMs", async (ctx) => {
    const t = makeSup(ctx, {
      fleet: [fake("alpha", SCRIPTS.healthy, { onceArgs: ["-e", SCRIPTS.hangForever] })],
      tunables: { onceTimeoutMs: 400 },
    });
    const result = await t.s.runOnce();
    assert.equal(result.exitCode, 1);
    assert.equal(result.bots.alpha, "FAILED");
    assert.equal(eventsOf(t.cfg, "ONCE_TIMEOUT", "alpha").length, 1);
    assert.equal(botState(t, "alpha").lastExit.reason, "ONCE_TIMEOUT");
    assert.ok(!botState(t, "alpha").alive());
  });

  test("a bot that halts itself (exit 3 + HALT) is reported BOT_HALTED and the run exits 1", async (ctx) => {
    const t = makeSup(ctx, { fleet: [fake("alpha", SCRIPTS.healthy, { onceArgs: ["-e", SCRIPTS.selfHalt] })] });
    const result = await t.s.runOnce();
    assert.equal(result.bots.alpha, "BOT_HALTED");
    assert.equal(result.exitCode, 1);
  });

  test("GLOBAL_HALT makes --once exit 3 with nothing spawned and HALT files written", async (ctx) => {
    const t = makeSup(ctx, { fleet: [fake("alpha", SCRIPTS.healthyOnce), fake("bravo", SCRIPTS.healthyOnce)] });
    fs.mkdirSync(t.stateRoot, { recursive: true });
    fs.writeFileSync(path.join(t.stateRoot, "GLOBAL_HALT"), "");
    const result = await t.s.runOnce();
    assert.equal(result.exitCode, 3);
    for (const id of ["alpha", "bravo"]) {
      assert.equal(botState(t, id).totalStarts, 0);
      assert.ok(fs.readFileSync(path.join(t.botDir(id), "HALT"), "utf8").startsWith(fleet.HALT_MARKER));
    }
  });

  test("with nothing deployed a once run exits 1 instead of pretending success", async (ctx) => {
    const t = makeSup(ctx, { fleet: [fake("alpha", SCRIPTS.healthyOnce, { deployed: false })] });
    const result = await t.s.runOnce();
    assert.equal(result.exitCode, 1);
    assert.equal(result.bots.alpha, "NOT_DEPLOYED");
  });
});

// ===============================================================================================================
describe("telemetry: atomic status, rotated events, scrubbing", () => {
  test("the status file is never observed half-written by a concurrent reader process", async (ctx) => {
    const t = makeSup(ctx, { fleet: [fake("alpha", SCRIPTS.healthy)], tunables: { tickMs: 10, statusIntervalMs: 10 } });
    t.s.start();
    await waitFor(() => fs.existsSync(t.cfg.paths.status));
    const reader = `
      const fs = require("fs");
      const file = process.argv[1];
      let ok = 0, torn = 0, unavailable = 0;
      const end = Date.now() + Number(process.argv[2]);
      while (Date.now() < end) {
        try { JSON.parse(fs.readFileSync(file, "utf8")); ok++; }
        catch (e) { if (e instanceof SyntaxError) torn++; else unavailable++; }
      }
      console.log(JSON.stringify({ ok, torn, unavailable }));
    `;
    const child = spawn(process.execPath, ["-e", reader, t.cfg.paths.status, "1500"], { windowsHide: true });
    let out = "";
    child.stdout.on("data", (d) => (out += d));
    await new Promise((resolve) => child.on("close", resolve));
    const r = JSON.parse(out);
    assert.equal(r.torn, 0, `torn reads: ${JSON.stringify(r)}`);
    assert.ok(r.ok > 20, `reader made progress: ${JSON.stringify(r)}`);
    await t.s.shutdown();
  });

  test("no temp files are left behind and status/event lines are well-formed", async (ctx) => {
    const t = makeSup(ctx, { fleet: [fake("alpha", SCRIPTS.crash), fake("bravo", SCRIPTS.healthy)], tunables: { maxCrashesInWindow: 3 } });
    t.s.start();
    await waitFor(() => botState(t, "alpha").state === "QUARANTINED");
    await t.s.shutdown();
    const leftovers = fs.readdirSync(t.stateRoot).filter((n) => n.endsWith(".tmp"));
    assert.deepEqual(leftovers, []);
    const events = readEvents(t.cfg);
    assert.ok(events.length > 5);
    let last = 0;
    for (const e of events) {
      assert.equal(e.schema, fleet.EVENT_SCHEMA);
      assert.equal(typeof e.type, "string");
      assert.ok(Number.isInteger(e.ts_ms) && e.ts_ms > 0);
      assert.ok(e.seq > last, "seq strictly increases");
      last = e.seq;
    }
    assert.equal(events[0].type, "SUPERVISOR_START");
    assert.equal(events.at(-1).type, "SUPERVISOR_STOPPED");
  });

  test("secrets a bot prints or is given never reach the status file, the event log or the echo stream", async (ctx) => {
    const secrets = [HEX64, BARE64, BEARER, SK_KEY, GH_KEY, AWS_KEY, RPC_QUICK, RPC_ALCH, KV_SECRET];
    const echoed = [];
    const root = mkTmp();
    const cfg = fleet.resolveConfig({ root, fleet: [fake("noisy", SCRIPTS.noisy)], tunables: { ...FAST, maxCrashesInWindow: 2, backoffBaseMs: 400, backoffMaxMs: 400 } });
    const s = new fleet.FleetSupervisor({ cfg, env: cleanEnv({ FLEET_TEST_SECRETS: JSON.stringify(secrets) }), lock: false, echo: (line) => echoed.push(line) });
    supervisors.push(s);
    ctx.after(() => s.shutdown());
    s.start();
    await waitFor(() => s.bots.get("noisy").state === "QUARANTINED", { what: "noisy quarantined" });
    await waitFor(() => readEvents(cfg).some((e) => e.type === "BOT_OUTPUT_TAIL"), { what: "output tail event" });
    await s.shutdown();
    const blobs = [fs.readFileSync(cfg.paths.status, "utf8"), fs.readFileSync(cfg.paths.events, "utf8"), echoed.join("")];
    for (const blob of blobs) {
      for (const raw of RAW_SECRETS) assert.ok(!blob.includes(raw), `leaked a ${raw.length}-char secret`);
    }
    const tail = readEvents(cfg).find((e) => e.type === "BOT_OUTPUT_TAIL");
    assert.ok(tail.lines.length >= 1 && tail.lines.every((l) => typeof l === "string"));
    assert.match(blobs[1], /\[REDACTED|\*\*\*/);
    for (const line of echoed) assert.doesNotThrow(() => JSON.parse(line), "echo emits one JSON event per line");
    assert.ok(readStatus(cfg).bots.noisy.output_tail.length >= 1);
  });

  test("the event log rotates by size, keeps at most `eventsKeep` backups and every line stays valid JSON", async (ctx) => {
    const t = makeSup(ctx, {
      fleet: [fake("alpha", SCRIPTS.crash)],
      tunables: { eventsMaxBytes: 1024, eventsKeep: 2, backoffBaseMs: 10, backoffMaxMs: 20 },
    });
    t.s.start();
    const events = t.cfg.paths.events;
    await waitFor(() => fs.existsSync(`${events}.2`), { what: "second rotation" });
    await t.s.shutdown();
    assert.ok(fs.existsSync(`${events}.1`));
    assert.ok(!fs.existsSync(`${events}.3`), "never more than eventsKeep backups");
    for (const f of [events, `${events}.1`, `${events}.2`]) {
      assert.ok(fs.statSync(f).size <= 1024, `${path.basename(f)} within the size cap`);
      assert.doesNotThrow(() => readEvents(t.cfg, f), `${path.basename(f)} parses`);
    }
  });

  test("an unwritable event log or status path is counted, never fatal", async (ctx) => {
    const blocker = path.join(mkTmp(), "a-regular-file");
    fs.writeFileSync(blocker, "x");
    const t = makeSup(ctx, {
      fleet: [fake("alpha", SCRIPTS.healthy)],
      paths: { events: path.join(blocker, "events.jsonl"), status: path.join(blocker, "status.json") },
    });
    t.s.start();
    await waitFor(() => botState(t, "alpha").alive());
    await waitFor(() => t.s.eventWriteErrors > 0 && t.s.statusWriteErrors > 0, { what: "write errors counted" });
    assert.equal(t.s.state, "RUNNING");
    assert.equal(botState(t, "alpha").state, "RUNNING");
    await t.s.shutdown();
  });

  test("atomicWriteFileSync replaces content atomically and cleans its temp file on failure", () => {
    const dir = mkTmp();
    const file = path.join(dir, "out.json");
    fleet.atomicWriteFileSync(file, "one");
    fleet.atomicWriteFileSync(file, "two");
    assert.equal(fs.readFileSync(file, "utf8"), "two");
    assert.deepEqual(fs.readdirSync(dir), ["out.json"]);
    const blocker = path.join(dir, "blocker");
    fs.writeFileSync(blocker, "");
    assert.throws(() => fleet.atomicWriteFileSync(path.join(blocker, "x.json"), "boom"));
    assert.deepEqual(fs.readdirSync(dir).sort(), ["blocker", "out.json"]);
  });

  test("writeFileExclusiveSync never overwrites an existing file", () => {
    const dir = mkTmp();
    const file = path.join(dir, "sub", "HALT");
    assert.equal(fleet.writeFileExclusiveSync(file, "first"), "WROTE");
    assert.equal(fleet.writeFileExclusiveSync(file, "second"), "EXISTS");
    assert.equal(fs.readFileSync(file, "utf8"), "first");
    assert.deepEqual(fs.readdirSync(path.dirname(file)), ["HALT"]);
  });
});

// ===============================================================================================================
describe("CLI end to end", () => {
  test("--help prints usage and exits 0", () => {
    const r = runCli(["--help"]);
    assert.equal(r.status, 0);
    assert.match(r.stdout, /--dry-run-plan/);
    assert.match(r.stdout, /GLOBAL_HALT/);
  });

  test("usage errors exit 2", () => {
    const root = makeStubTree(mkTmp());
    const bad = [
      [],
      ["--run", "--once"],
      ["--nope"],
      ["--dry-run-plan", "--only", "no_such_bot", "--root", root],
      ["--dry-run-plan", "--config", path.join(root, "missing.json"), "--root", root],
      ["--dry-run-plan", "--root"],
    ];
    for (const args of bad) {
      const r = runCli(args);
      assert.equal(r.status, 2, `args ${JSON.stringify(args)}: ${r.stderr}`);
      assert.ok(r.stderr.length > 0);
    }
  });

  test("it still runs when reached through a symlinked or junctioned checkout (systemd must never get a silent exit 0)", () => {
    const link = path.join(mkTmp(), "deploy-link");
    fs.symlinkSync(path.join(REPO_ROOT, "deploy"), link, "junction"); // 'junction' needs no privilege on Windows, ignored on POSIX
    const r = spawnSync(process.execPath, [path.join(link, "fleet_supervisor.mjs"), "--help"], { env: cleanEnv(), encoding: "utf8", timeout: 30_000, windowsHide: true });
    assert.equal(r.status, 0, r.stderr);
    assert.match(r.stdout, /--dry-run-plan/, "usage must be printed, not swallowed");
    const bad = spawnSync(process.execPath, [path.join(link, "fleet_supervisor.mjs"), "--nope"], { env: cleanEnv(), encoding: "utf8", timeout: 30_000, windowsHide: true });
    assert.equal(bad.status, 2, "argument errors must still surface through the link");
  });

  test("--dry-run-plan exits 0, prints JSON for eleven bots, arms nothing and writes nothing", () => {
    const root = makeStubTree(mkTmp());
    const r = runCli(["--dry-run-plan", "--root", root], { env: cleanEnv({ APEX_MEV_LIVE_ARMED: "1", MEME_JITO_LIVE_ARMED: "1", APEX_FLEET_LIVE_ARMED: "1" }) });
    assert.equal(r.status, 0, r.stderr);
    const plan = JSON.parse(r.stdout);
    assert.equal(plan.bots.length, 11);
    assert.equal(plan.fleet_live_armed, true, "the flag is reported honestly");
    assert.equal(plan.summary.live_armed_effective, 0, "but no bot opted in, so nothing is armed");
    assert.deepEqual(fs.readdirSync(root).sort(), [...ALL_BOT_IDS].sort(), "only the stub bot directories exist");
    assert.ok(!fs.existsSync(path.join(root, "state")), "the plan writes no state");
  });

  test("--dry-run-plan against the real repository lists all 11 bots as SUPERVISE with the Tokyo / Solana split", () => {
    const r = runCli(["--dry-run-plan", "--root", REPO_ROOT], { env: cleanEnv({ MEME_JITO_LIVE_ARMED: "1", HYPERCORE_ARB_LIVE_ARMED: "1" }) });
    assert.equal(r.status, 0, r.stderr);
    const plan = JSON.parse(r.stdout);
    assert.deepEqual(plan.bots.map((b) => b.id), ALL_BOT_IDS);
    assert.ok(plan.bots.every((b) => b.plan === "SUPERVISE" && b.live_armed_effective === "0"));
    assert.deepEqual(plan.bots.filter((b) => b.host_profile === "solana").map((b) => b.id).sort(), [...SOLANA_BOTS].sort());
    assert.ok(!/NOT_DEPLOYED/.test(r.stdout));
  });

  test("--dry-run-plan with --config shows the one bot that opted in and nothing else", () => {
    const root = makeStubTree(mkTmp());
    const config = path.join(mkTmp(), "fleet.json");
    fs.writeFileSync(config, JSON.stringify({ bots: { sui_mev_bot: { allowLive: true } } }));
    const r = runCli(["--dry-run-plan", "--root", root, "--config", config], { env: cleanEnv({ APEX_FLEET_LIVE_ARMED: "1", SUI_MEV_LIVE_ARMED: "1", APEX_MEV_LIVE_ARMED: "1" }) });
    assert.equal(r.status, 0, r.stderr);
    const plan = JSON.parse(r.stdout);
    assert.deepEqual(plan.bots.filter((b) => b.live_armed_effective === "1").map((b) => b.id), ["sui_mev_bot"]);
  });

  test("--once runs every deployed bot with its one-shot args and a fully disarmed environment", () => {
    const root = makeStubTree(mkTmp(), without("hypercore_evm_arb"));
    const env = cleanEnv({ APEX_FLEET_LIVE_ARMED: "1", APEX_MEV_LIVE_ARMED: "1", SOL_JITO_LIVE_ARMED: "1", MEME_JITO_LIVE_ARMED: "1", FLEET_TEST_RPC: RPC_QUICK });
    const r = runCli(["--once", "--root", root], { env });
    assert.equal(r.status, 0, `${r.stdout}\n${r.stderr}`);
    const st = JSON.parse(fs.readFileSync(path.join(root, "state", "paper", "fleet_supervisor_status.json"), "utf8"));
    assert.equal(st.summary.COMPLETED, 10);
    assert.equal(st.summary.NOT_DEPLOYED, 1);
    assert.equal(st.bots.hypercore_evm_arb.state, "NOT_DEPLOYED");
    assert.equal(st.bots.meme_jito_bot.state, "COMPLETED");
    assert.equal(st.supervisor.mode, "once");
    for (const spec of fleet.FLEET.filter((b) => b.id !== "hypercore_evm_arb")) {
      const seen = JSON.parse(fs.readFileSync(path.join(root, "state", "paper", spec.stateDir, "stub_args.json"), "utf8"));
      assert.deepEqual(seen.argv, ["--once"], spec.id);
      assert.equal(seen.armed[spec.liveArmedKey], "0", `${spec.id}: ${spec.liveArmedKey}`);
      for (const [k, v] of Object.entries(seen.armed)) assert.equal(v, "0", `${spec.id}: ${k}`);
    }
    for (const line of r.stdout.split("\n").filter(Boolean)) assert.doesNotThrow(() => JSON.parse(line));
    assert.ok(!r.stdout.includes("T".repeat(24)) && !JSON.stringify(st).includes("T".repeat(24)));
  });

  test("--once over a full 11-bot checkout completes every bot, including hypercore_evm_arb and meme_jito_bot, fully disarmed", () => {
    const root = makeStubTree(mkTmp());
    const armedAll = Object.fromEntries(fleet.FLEET.map((b) => [b.liveArmedKey, "1"]));
    const r = runCli(["--once", "--root", root], { env: cleanEnv({ ...armedAll, APEX_FLEET_LIVE_ARMED: "1" }) });
    assert.equal(r.status, 0, `${r.stdout}\n${r.stderr}`);
    const st = JSON.parse(fs.readFileSync(path.join(root, "state", "paper", "fleet_supervisor_status.json"), "utf8"));
    assert.equal(st.summary.COMPLETED, 11);
    assert.equal(st.summary.NOT_DEPLOYED, undefined);
    for (const spec of fleet.FLEET) {
      const seen = JSON.parse(fs.readFileSync(path.join(root, "state", "paper", spec.stateDir, "stub_args.json"), "utf8"));
      assert.deepEqual(seen.argv, ["--once"], spec.id);
      assert.equal(seen.armed[spec.liveArmedKey], "0", `${spec.id}: ${spec.liveArmedKey}`);
      for (const [k, v] of Object.entries(seen.armed)) assert.equal(v, "0", `${spec.id}: ${k}`);
      assert.equal(st.bots[spec.id].live_armed_effective, "0", spec.id);
    }
  });

  test("--once with GLOBAL_HALT exits 3, spawns nothing and writes a marker HALT for every managed bot", () => {
    const root = makeStubTree(mkTmp());
    fs.mkdirSync(path.join(root, "state", "paper"), { recursive: true });
    fs.writeFileSync(path.join(root, "state", "paper", "GLOBAL_HALT"), "");
    const r = runCli(["--once", "--root", root]);
    assert.equal(r.status, 3, `${r.stdout}\n${r.stderr}`);
    for (const spec of fleet.FLEET) {
      const dir = path.join(root, "state", "paper", spec.stateDir);
      assert.ok(fs.readFileSync(path.join(dir, "HALT"), "utf8").startsWith(fleet.HALT_MARKER), spec.id);
      assert.ok(!fs.existsSync(path.join(dir, "stub_args.json")), `${spec.id} was spawned`);
    }
  });

  test("--run supervises until SIGTERM, then stops every child and exits 0", async (ctx) => {
    const root = makeStubTree(mkTmp());
    const signals = new EventEmitter();
    const lines = [];
    const ids = ["mev_bot", "keepers_evm", "sol_jito_bot", "meme_jito_bot"];
    const only = ids.join(",");
    const exit = fleet.main(["--run", "--root", root, "--only", only], {
      env: cleanEnv({ APEX_FLEET_LIVE_ARMED: "1", KEEPER_LIVE_ARMED: "1", MEME_JITO_LIVE_ARMED: "1" }),
      stdout: (s) => lines.push(s),
      stderr: (s) => lines.push(s),
      signals,
      tunables: FAST,
    });
    ctx.after(() => signals.emit("SIGTERM"));
    const statusFile = path.join(root, "state", "paper", "fleet_supervisor_status.json");
    const st = await waitFor(() => {
      const s = JSON.parse(fs.readFileSync(statusFile, "utf8"));
      return s.summary.RUNNING === 4 && s;
    }, { what: "four bots running" });
    assert.equal(st.summary.DISABLED, 7);
    const pids = ids.map((id) => st.bots[id].pid);
    for (const pid of pids) assert.ok(pidAlive(pid));
    for (const id of ids) {
      // RUNNING is set at spawn; the stub writes its args a moment later (node start-up is slow on Windows)
      const seen = await waitFor(() => JSON.parse(fs.readFileSync(path.join(root, "state", "paper", id, "stub_args.json"), "utf8")), { what: `${id} stub args` });
      assert.deepEqual(seen.argv.slice(0, 1), ["--poll-ms"], id);
      for (const v of Object.values(seen.armed)) assert.equal(v, "0");
    }
    signals.emit("SIGTERM");
    assert.equal(await exit, 0);
    for (const pid of pids) assert.ok(!pidAlive(pid), `pid ${pid} stopped`);
    const final = JSON.parse(fs.readFileSync(statusFile, "utf8"));
    assert.equal(final.supervisor.state, "STOPPED");
    assert.ok(!fs.existsSync(path.join(root, "state", "paper", "fleet_supervisor.lock")), "lock released");
    assert.equal(signals.listenerCount("SIGTERM"), 0, "signal handlers removed");
    assert.ok(lines.length > 0);
  });

  test("--run refuses to start with nothing deployed, and refuses a second instance on the same root", async (ctx) => {
    const empty = mkTmp();
    const errs = [];
    const refused = await fleet.main(["--run", "--root", empty], { env: cleanEnv(), stdout() {}, stderr: (s) => errs.push(s), signals: new EventEmitter() });
    assert.equal(refused, 2);
    assert.match(errs.join(""), /nothing to supervise/);
    assert.ok(!fs.existsSync(path.join(empty, "state")), "a refused start writes nothing");

    const root = makeStubTree(mkTmp());
    const signals = new EventEmitter();
    const first = fleet.main(["--run", "--root", root, "--only", "mev_bot"], { env: cleanEnv(), stdout() {}, stderr() {}, signals, tunables: FAST });
    ctx.after(() => signals.emit("SIGTERM"));
    await waitFor(() => fs.existsSync(path.join(root, "state", "paper", "fleet_supervisor.lock")), { what: "lock taken" });
    const second = [];
    const code = await fleet.main(["--run", "--root", root, "--only", "keepers_evm"], { env: cleanEnv(), stdout() {}, stderr: (s) => second.push(s), signals: new EventEmitter(), tunables: FAST });
    assert.equal(code, 2);
    assert.match(second.join(""), /another fleet supervisor is running/);
    signals.emit("SIGTERM");
    assert.equal(await first, 0);
  });
});

// ===============================================================================================================
describe("deployment artifacts and source hygiene", () => {
  const service = fs.readFileSync(path.join(HERE, "..", "systemd", "apex-mev-fleet.service"), "utf8");
  const readme = fs.readFileSync(path.join(HERE, "..", "README_VPS_FLEET.md"), "utf8");
  const source = fs.readFileSync(SUPERVISOR, "utf8");

  test("the systemd unit is hardened, disarmed and runs the supervisor", () => {
    for (const line of [
      "NoNewPrivileges=true",
      "PrivateTmp=true",
      "ProtectSystem=strict",
      "Environment=APEX_FLEET_LIVE_ARMED=0",
      "ExecStart=/usr/bin/env node deploy/fleet_supervisor.mjs --run",
    ]) {
      assert.ok(service.split("\n").includes(line), `missing line: ${line}`);
    }
    assert.match(service, /^User=apex-mev$/m);
    assert.match(service, /^ReadWritePaths=.*state\/paper$/m);
    assert.match(service, /^RestartPreventExitStatus=2 3$/m, "a refused start or a --once halt must not restart-loop");
    assert.match(service, /^MemoryDenyWriteExecute=(no|false)$/m, "V8 needs writable+executable memory");
    assert.match(service, /^WantedBy=multi-user\.target$/m);
    assert.ok(!/^EnvironmentFile=[^-]/m.test(service), "the optional env file must be prefixed with '-'");
  });

  test("the README covers regions, systemd install, the emergency stop and crash-loop recovery", () => {
    for (const needle of ["Tokyo", "Frankfurt", "Amsterdam", "GLOBAL_HALT", "--dry-run-plan", "fleet_release", "systemctl", "APEX_FLEET_ONLY", "QUARANTINED"]) {
      assert.ok(readme.includes(needle), `README missing ${needle}`);
    }
  });

  test("the README lists all 11 bots with their arming keys, and its Tokyo / Solana split matches the fleet table", () => {
    for (const b of fleet.FLEET) {
      assert.ok(readme.includes(`\`${b.id}\``), `README missing bot ${b.id}`);
      assert.ok(readme.includes(`\`${b.liveArmedKey}\``), `README missing arming key ${b.liveArmedKey}`);
      assert.ok(readme.includes(b.entry), `README missing entry ${b.entry}`);
    }
    const row = (id) => readme.split("\n").find((l) => l.startsWith(`| \`${id}\``)) ?? "";
    for (const id of TOKYO_BOTS) assert.match(row(id), /\| Tokyo \|/, `${id} is documented as a Tokyo bot`);
    for (const id of SOLANA_BOTS) assert.match(row(id), /\| Frankfurt \/ Amsterdam \/ New York \|/, `${id} is documented as a Solana-host bot`);
    const tokyoLine = readme.split("\n").find((l) => l.includes("Environment=APEX_FLEET_ONLY=mev_bot")) ?? "";
    assert.deepEqual(tokyoLine.split("APEX_FLEET_ONLY=")[1].split(",").sort(), [...TOKYO_BOTS].sort(), "the documented Tokyo APEX_FLEET_ONLY line is the 9 Tokyo bots");
    const solanaLine = readme.split("\n").find((l) => l.includes("Environment=APEX_FLEET_ONLY=sol_jito_bot")) ?? "";
    assert.deepEqual(solanaLine.split("APEX_FLEET_ONLY=")[1].split(",").sort(), [...SOLANA_BOTS].sort());
  });

  test("the README no longer carries the stale claims about hypercore_evm_arb or the master strategy file", () => {
    assert.ok(!/not built yet/i.test(readme), "hypercore_evm_arb is built");
    assert.ok(!/not tracked in this repository/i.test(readme), "docs/APEX_MASTER_STRATEGY.md is tracked");
    assert.ok(!/ten zero-capital bots/i.test(readme), "the fleet is eleven bots");
    assert.ok(readme.includes("docs/APEX_MASTER_STRATEGY.md"));
    assert.ok(fs.statSync(path.join(REPO_ROOT, "docs", "APEX_MASTER_STRATEGY.md")).isFile());
    assert.ok(fs.statSync(path.join(REPO_ROOT, "hypercore_evm_arb", "hypercore_arb_runner.mjs")).isFile());
  });

  test("the README carries the orphaned pending_tx.json runbook and the HTTPS-only armed RPC policy, and says the sealed kit is untouched", () => {
    for (const needle of [
      "Operator Runbook: Orphaned `pending_tx.json` Recovery & HTTPS-Only Armed RPC Policy",
      "pending_tx.json", "felix_pending_tx.json", "keeper.lock", "PENDING_TX_UNRECONCILED", "eth_getTransactionReceipt", "mv pending_tx.json",
      "HTTPS-only armed RPC policy", "validateArmedRpcUrl", "loopback", "127.0.0.1", "does not enforce HTTPS-only", "18/18 launch lock",
    ]) {
      assert.ok(readme.includes(needle), `README missing ${needle}`);
    }
    assert.match(readme, /changes \*\*no file inside `mev_bot\/` or `contracts\/`\*\*/);
  });

  test("the supervisor is dependency-free and never uses a shell, eval or dynamic code", () => {
    const specifiers = [...source.matchAll(/^import\s[^;]*?from\s+["']([^"']+)["']/gm)].map((m) => m[1]);
    assert.ok(specifiers.length >= 6);
    for (const s of specifiers) assert.ok(s.startsWith("node:"), `non-builtin import: ${s}`);
    assert.ok(!/shell:\s*true/.test(source));
    assert.ok(!/\beval\s*\(/.test(source));
    assert.ok(!/new\s+Function\s*\(/.test(source));
    assert.ok(!/\bexec(Sync)?\s*\(/.test(source));
    assert.ok(/shell:\s*false/.test(source));
  });
});
test("crash-loop quarantine is restored across supervisor instances until released", async (ctx) => {
  const table = [fake("alpha", SCRIPTS.crash)];
  const first = makeSup(ctx, { fleet: table, tunables: { maxCrashesInWindow: 2 } });
  first.s.start();
  await waitFor(() => botState(first, "alpha").state === "QUARANTINED");
  const since = botState(first, "alpha").quarantinedSinceMs;
  await first.s.shutdown();

  const second = makeSup(ctx, { fleet: table, root: first.root });
  second.s.start();
  assert.equal(botState(second, "alpha").state, "QUARANTINED");
  assert.equal(botState(second, "alpha").quarantinedSinceMs, since);
  assert.equal(botState(second, "alpha").totalStarts, 0);
  fs.mkdirSync(second.cfg.paths.releaseDir, { recursive: true });
  fs.writeFileSync(path.join(second.cfg.paths.releaseDir, "alpha"), "");
  await waitFor(() => botState(second, "alpha").totalStarts > 0);
});

// ---------------------------------------------------------------------------------------------------------------
// Armed gas first-reading grace (tunables.gasTelemetryGraceMs). PR #740 review: P1-1 one deadline per episode, P1-2
// "no reading" means absent or stale only, P2-1 the event marks a real spawn, P2-2 a monotonic deadline. Default 0 pinned.
// ---------------------------------------------------------------------------------------------------------------
describe("armed gas first-reading grace", () => {
  const OK_WEI = "600000000000000000"; // 0.6 ETH, over the 0.05 floor
  const GAS_FAST = { ...FAST, heartbeatGraceMs: 600_000 };
  const GAS_HALT = fleet.GAS_FLOOR_HALT_MARKER;
  // a bot that publishes `fields` by temp + rename (a balance gets a stamp 20 ms old) and leaves on its HALT, like the real ones
  const reporter = (fields) => `${PRELUDE}
    const fields = ${JSON.stringify(fields)};
    const put = () => { const now = Date.now(); try {
      fs.writeFileSync(status + ".tmp", JSON.stringify(Object.assign({ heartbeat_ms: now }, fields, "gas_balance_base_units" in fields ? { gasObservedAtMs: now - 20 } : {})));
      fs.renameSync(status + ".tmp", status); } catch {} };
    put(); setInterval(() => { put(); haltWatch(); }, 30);`;
  const HANG_ON_HALT = `${PRELUDE} setInterval(haltWatch, 20);`;

  /** One armed fake bot ("alpha", gas asset ETH). graceMs null = the tunable is left out (the default). */
  function graceSup(ctx, { graceMs = 60_000, script = SCRIPTS.hangForever, seed, halt = false, root = mkTmp("apex-gas-"), sim = null, base = GAS_FAST, tunables = {} } = {}) {
    const cfg = fleet.resolveConfig({
      root,
      fleet: [fake("alpha", script, { gasAsset: "ETH" })],
      tunables: { ...base, ...tunables, ...(graceMs === null ? {} : { gasTelemetryGraceMs: graceMs }) },
      bots: { alpha: { allowLive: true } },
    });
    const dir = path.join(cfg.stateRoot, "alpha");
    const statusFile = path.join(dir, "keeper_status.json");
    const haltFile = path.join(dir, "HALT");
    fs.mkdirSync(dir, { recursive: true });
    if (seed !== undefined) fs.writeFileSync(statusFile, typeof seed === "string" ? seed : JSON.stringify(seed));
    if (halt) fs.writeFileSync(haltFile, "manual owner halt\n");
    const events = [];
    const s = new fleet.FleetSupervisor({
      cfg,
      env: cleanEnv({ APEX_FLEET_LIVE_ARMED: "1", ALPHA_LIVE_ARMED: "1" }),
      lock: false,
      ...(sim ? { clock: sim.clock, monoClock: sim.monoClock } : {}),
      echo: (line) => events.push(JSON.parse(line)),
    });
    supervisors.push(s);
    ctx.after(async () => {
      await s.shutdown("test_cleanup");
      s.killAllNow();
    });
    const of = (type) => events.filter((e) => e.type === type);
    const graceFile = path.join(cfg.stateRoot, "fleet_gas_grace", "alpha");
    return { s, cfg, root, dir, statusFile, haltFile, graceFile, events, of, bot: s.bots.get("alpha") };
  }
  const haltHead = (t) => (fs.existsSync(t.haltFile) ? fs.readFileSync(t.haltFile, "utf8") : null);
  const view = (t) => ({ state: t.bot.state, starts: t.bot.totalStarts, gas: t.bot.gasWatchdog.status, graced: t.of("GAS_TELEMETRY_GRACE").length });

  /** Simulated time: a wall clock and a monotonic clock the test moves by hand, and a supervisor ticked by hand. */
  function simTime() {
    const c = { wall: 1_800_000_000_000, mono: 7_000_000 };
    return { c, clock: () => c.wall, monoClock: () => c.mono, advance: (ms) => { c.wall += ms; c.mono += ms; } };
  }
  function startManual(t) {
    t.s.start();
    clearInterval(t.s.timer); // every later tick is the test's
    t.s.timer = null;
  }
  const dead = (t) => waitFor(() => !t.bot.alive() && t.bot.child === null, { interval: 5, what: "the child to be reaped" });
  async function crash(t) {
    t.bot.child.kill("SIGKILL");
    await dead(t);
  }
  /** Tick every `step` ms of simulated time for `ms`; a child the supervisor is stopping is reaped before time moves on. */
  async function run(t, sim, ms, { step = t.cfg.tunables.tickMs, each = null } = {}) {
    for (let done = 0; done < ms; done += step) {
      sim.advance(step);
      if (each) await each();
      t.s.tick();
      if (t.bot.state === "STOPPING") await dead(t);
    }
  }
  const armedMs = (t) => t.of("BOT_EXITED").reduce((sum, e) => sum + e.runtime_ms, 0);

  // ---- the purpose of the feature ---------------------------------------------------------------------------------
  test("a healthy armed bot on a fresh host starts on the grace, publishes its first reading and keeps running past it", async (ctx) => {
    const t = graceSup(ctx, { graceMs: 400, script: reporter({ gas_balance_base_units: OK_WEI }) });
    t.s.start();
    await waitFor(() => t.bot.state === "RUNNING" && t.bot.gasWatchdog.status === "OK", { what: "the first valid reading" });
    assert.equal(fs.existsSync(t.graceFile), false, "a valid reading ends the episode and removes its file");
    await sleep(700); // well past the 400 ms grace
    assert.deepEqual(view(t), { state: "RUNNING", starts: 1, gas: "OK", graced: 1 });
    assert.equal(haltHead(t), null);
    assert.equal(t.of("GAS_TELEMETRY_GRACE_EXPIRED").length, 0);
    assert.equal(t.of("GAS_FLOOR_RECOVERED").length, 1);
  });

  // ---- P1-1: one deadline per episode ------------------------------------------------------------------------------
  for (const c of [
    { graceMs: 90_000, everyMs: 76_000, starts: 2 }, // the reviewer's loop: under the crash limit for ever on 46690103
    { graceMs: 60_000, everyMs: 55_000, starts: 2 }, // the README example: 275 s armed on 46690103
    { graceMs: 60_000, everyMs: 20_000, starts: 3 },
    { graceMs: 600_000, everyMs: 76_000, starts: 8 }, // the largest grace the config accepts
  ]) {
    test(`production defaults, grace ${c.graceMs / 1000} s, a crash every ${c.everyMs / 1000} s with a heartbeat and a null balance: armed for at most the grace + one tick, then halted for good`, async (ctx) => {
      const sim = simTime();
      const beat = () => fs.writeFileSync(t.statusFile, JSON.stringify({ heartbeat_ms: sim.c.wall, operatorBalanceWei: null, gasObservedAtMs: null }));
      const t = graceSup(ctx, { graceMs: c.graceMs, base: {}, sim, seed: { heartbeat_ms: sim.c.wall, operatorBalanceWei: null, gasObservedAtMs: null } });
      const tickMs = t.cfg.tunables.tickMs;
      assert.equal(tickMs, 500);
      startManual(t);
      assert.equal(t.bot.state, "RUNNING");
      const t0 = sim.c.wall;
      await run(t, sim, c.graceMs + 40 * 60_000, {
        each: async () => {
          beat();
          if (t.bot.state === "RUNNING" && sim.c.wall - t.bot.startedMs >= c.everyMs) await crash(t);
        },
      });
      assert.deepEqual(view(t), { state: "BOT_HALTED", starts: c.starts, gas: "MISSING_TELEMETRY_FAIL_CLOSED", graced: 1 });
      assert.ok(haltHead(t).startsWith(`${GAS_HALT} `), haltHead(t));
      // THE BOUND: HALT and stop no later than grace + one tick after the episode's first start; no start after the deadline
      const started = t.of("BOT_STARTED").map((e) => e.ts_ms - t0);
      const haltAt = t.of("BOT_HALT_WRITTEN")[0].ts_ms - t0;
      assert.equal(started[0], 0);
      assert.ok(started.every((at) => at < c.graceMs), `a start after the deadline: ${started}`);
      assert.ok(haltAt >= c.graceMs && haltAt <= c.graceMs + tickMs, `HALT at ${haltAt} ms`);
      assert.ok(armedMs(t) <= c.graceMs + tickMs, `armed for ${armedMs(t)} ms without a gas reading`);
      assert.equal(t.of("GAS_TELEMETRY_GRACE_EXPIRED").length, 1);
      assert.equal(t.of("BOT_QUARANTINED").length, 0);
    });
  }

  test("a real crash loop (a child that dies every 120 ms and never reports) is halted at the one deadline, not restarted for ever", async (ctx) => {
    const root = mkTmp("apex-gas-");
    const runs = path.join(root, "armed_runs.txt");
    const t = graceSup(ctx, {
      root,
      graceMs: 300,
      script: `require("fs").appendFileSync(${JSON.stringify(runs)}, process.env.ALPHA_LIVE_ARMED + "\\n"); setTimeout(() => process.exit(1), 120);`,
      tunables: { crashWindowMs: 450, maxCrashesInWindow: 5, stableRunMs: 100, backoffBaseMs: 20, backoffMaxMs: 40 },
    });
    t.s.start();
    await waitFor(() => t.bot.state === "BOT_HALTED", { what: "the halt at the deadline" });
    await sleep(1300); // more than four graces later: nothing may start again
    assert.equal(t.bot.state, "BOT_HALTED");
    assert.ok(haltHead(t).startsWith(`${GAS_HALT} `));
    const started = t.of("BOT_STARTED").map((e) => e.ts_ms);
    assert.ok(started.length >= 2 && started.length <= 4, `starts: ${started.length}`);
    assert.ok(started.at(-1) - started[0] < 300, "every start lies inside the one grace");
    assert.equal(t.bot.totalStarts, started.length);
    assert.equal(t.of("GAS_TELEMETRY_GRACE").length, 1);
    assert.deepEqual(fs.readFileSync(runs, "utf8").trim().split("\n"), started.map(() => "1"), "each of those runs was armed");
  });

  test("a deadman restart runs against the same deadline", async (ctx) => {
    const sim = simTime();
    const t = graceSup(ctx, { graceMs: 30_000, sim, tunables: { tickMs: 500, heartbeatGraceMs: 1_000, heartbeatStaleMs: 2_000, backoffBaseMs: 500, backoffMaxMs: 500, maxDeadmanStopsInWindow: 1_000 } });
    startManual(t);
    const t0 = sim.c.wall;
    await run(t, sim, 120_000);
    assert.ok(t.bot.deadmanStopsTotal >= 3, `deadman stops: ${t.bot.deadmanStopsTotal}`);
    assert.equal(t.bot.state, "BOT_HALTED");
    assert.ok(t.of("BOT_STARTED").every((e) => e.ts_ms - t0 < 30_000));
    assert.ok(armedMs(t) <= 30_500, `armed for ${armedMs(t)} ms`);
    assert.equal(t.of("GAS_TELEMETRY_GRACE").length, 1);
  });

  test("a supervisor restart continues the episode from its file: the grace is not re-armed", async (ctx) => {
    const sim = simTime();
    const first = graceSup(ctx, { graceMs: 60_000, sim });
    startManual(first);
    const t0 = sim.c.wall;
    const rec = JSON.parse(fs.readFileSync(first.graceFile, "utf8"));
    assert.deepEqual({ schema: rec.schema, bot: rec.bot, mono_ms: rec.mono_ms, wall_ms: rec.wall_ms, expired: rec.expired, halted: rec.halted },
      { schema: "apex.fleet_supervisor.gas_grace.v1", bot: "alpha", mono_ms: sim.c.mono, wall_ms: t0, expired: false, halted: false });
    await run(first, sim, 40_000, { step: 500 });
    await first.s.shutdown("restart");

    const second = graceSup(ctx, { graceMs: 60_000, sim, root: first.root });
    startManual(second);
    assert.equal(second.bot.state, "RUNNING");
    const [noted] = second.of("GAS_TELEMETRY_GRACE");
    assert.deepEqual({ resumed: noted.resumed, remaining_ms: noted.remaining_ms, start_no: noted.start_no }, { resumed: true, remaining_ms: 20_000, start_no: 1 });
    await run(second, sim, 19_500, { step: 500 });
    assert.equal(second.bot.state, "RUNNING");
    await run(second, sim, 500, { step: 500 });
    assert.equal(second.bot.state, "BOT_HALTED", "60 s after the FIRST supervisor's first start");
    assert.equal(second.of("BOT_HALT_WRITTEN")[0].ts_ms - t0, 60_000);
    await second.s.shutdown("restart");

    // a third supervisor finds the expired episode and its HALT: nothing starts
    const third = graceSup(ctx, { graceMs: 60_000, sim, root: first.root });
    startManual(third);
    await run(third, sim, 5_000, { step: 500 });
    assert.deepEqual(view(third), { state: "BOT_HALTED", starts: 0, gas: "MISSING_TELEMETRY_FAIL_CLOSED", graced: 0 });
  });

  test("an episode file from another boot, or one that cannot be read, is an expired episode: halted before any start", async (ctx) => {
    for (const body of [
      JSON.stringify({ schema: "apex.fleet_supervisor.gas_grace.v1", bot: "alpha", boot_id: "boot_ms:1000", mono_ms: 1, wall_ms: 1_800_000_000_000, expired: false, halted: false }),
      "{\"schema\":",
    ]) {
      const sim = simTime();
      const t = graceSup(ctx, { graceMs: 60_000, sim });
      fs.mkdirSync(path.dirname(t.graceFile), { recursive: true });
      fs.writeFileSync(t.graceFile, body);
      startManual(t);
      assert.deepEqual(view(t), { state: "BOT_HALTED", starts: 0, gas: "MISSING_TELEMETRY_FAIL_CLOSED", graced: 0 });
      assert.ok(haltHead(t).startsWith(`${GAS_HALT} `));
      assert.equal(t.of("GAS_TELEMETRY_GRACE_EXPIRED").length, 1);
    }
  });

  test("no grace when the episode cannot be written to disk: the bot is halted as in strict mode", async (ctx) => {
    const sim = simTime();
    const t = graceSup(ctx, { graceMs: 60_000, sim });
    fs.writeFileSync(path.dirname(t.graceFile), "a file where the directory belongs");
    startManual(t);
    assert.deepEqual(view(t), { state: "BOT_HALTED", starts: 0, gas: "MISSING_TELEMETRY_FAIL_CLOSED", graced: 0 });
    assert.ok(haltHead(t).startsWith(`${GAS_HALT} `));
    assert.equal(t.of("GAS_GRACE_WRITE_FAILED").length, 1);
  });

  test("only the owner's action begins a new episode: the HALT deleted, a quarantine released, a GLOBAL_HALT file deleted", async (ctx) => {
    // (1) the HALT the expired episode ended in is deleted: a fresh grace, logged again at the new spawn
    const sim = simTime();
    const t = graceSup(ctx, { graceMs: 10_000, sim, script: HANG_ON_HALT, tunables: { tickMs: 500 } });
    startManual(t);
    await run(t, sim, 12_000);
    assert.deepEqual(view(t), { state: "BOT_HALTED", starts: 1, gas: "MISSING_TELEMETRY_FAIL_CLOSED", graced: 1 });
    await run(t, sim, 60_000);
    assert.equal(t.bot.totalStarts, 1, "an expired episode stays halted");
    assert.equal(JSON.parse(fs.readFileSync(t.graceFile, "utf8")).halted, true);
    fs.unlinkSync(t.haltFile);
    await run(t, sim, 1_000);
    assert.deepEqual(view(t), { state: "RUNNING", starts: 2, gas: "MISSING_TELEMETRY_FAIL_CLOSED", graced: 2 });
    assert.deepEqual(t.of("GAS_TELEMETRY_GRACE_RESET").map((e) => e.reason), ["HALT_CLEARED"]);
    await run(t, sim, 8_000);
    assert.equal(t.bot.state, "RUNNING");
    await run(t, sim, 2_000);
    assert.equal(t.bot.state, "BOT_HALTED", "the new episode has one deadline too");

    // (2) the owner deletes that HALT while the supervisor is down: the next supervisor starts the bot on a fresh grace
    await run(t, sim, 500); // the supervisor sees its HALT in place
    await t.s.shutdown("restart");
    fs.unlinkSync(t.haltFile);
    const again = graceSup(ctx, { graceMs: 10_000, sim, root: t.root, script: HANG_ON_HALT, tunables: { tickMs: 500 } });
    startManual(again);
    assert.deepEqual(view(again), { state: "RUNNING", starts: 1, gas: "MISSING_TELEMETRY_FAIL_CLOSED", graced: 1 });
    assert.equal(again.of("GAS_TELEMETRY_GRACE")[0].resumed, undefined);

    // (3) a GLOBAL_HALT file that was there and is deleted
    await run(again, sim, 6_000);
    fs.writeFileSync(again.cfg.paths.globalHalt, "owner stop\n");
    await run(again, sim, 1_000);
    await dead(again);
    assert.equal(again.s.state, "GLOBAL_HALTED");
    await run(again, sim, 30_000); // the old deadline passes while everything is stopped
    fs.unlinkSync(again.cfg.paths.globalHalt);
    await run(again, sim, 1_000);
    assert.deepEqual(view(again), { state: "RUNNING", starts: 2, gas: "MISSING_TELEMETRY_FAIL_CLOSED", graced: 2 });
    assert.deepEqual(again.of("GAS_TELEMETRY_GRACE_RESET").map((e) => e.reason), ["HALT_CLEARED", "GLOBAL_HALT_CLEARED"]);

    // (4) a quarantine release
    const q = graceSup(ctx, { graceMs: 60_000, sim, tunables: { tickMs: 500, maxCrashesInWindow: 2, backoffBaseMs: 500, backoffMaxMs: 500 } });
    startManual(q);
    for (let i = 0; i < 2; i++) {
      await crash(q);
      await run(q, sim, 1_000);
    }
    assert.equal(q.bot.state, "QUARANTINED");
    assert.equal(q.of("GAS_TELEMETRY_GRACE").length, 1);
    await run(q, sim, 120_000);
    fs.mkdirSync(q.cfg.paths.releaseDir, { recursive: true });
    fs.writeFileSync(path.join(q.cfg.paths.releaseDir, "alpha"), "");
    await run(q, sim, 1_000);
    assert.equal(q.bot.state, "RUNNING");
    assert.deepEqual(q.of("GAS_TELEMETRY_GRACE").map((e) => e.remaining_ms), [60_000, 60_000]);
  });

  test("a GLOBAL_HALT that was only a failed probe does not begin a new episode", async (ctx) => {
    const sim = simTime();
    let failing = false;
    const t = graceSup(ctx, { graceMs: 10_000, sim, tunables: { tickMs: 500 } });
    t.s.probe = (file) => {
      if (failing && file === t.cfg.paths.globalHalt) throw Object.assign(new Error("busy"), { code: "EBUSY" });
      return fleet.probeFile(file);
    };
    startManual(t);
    const t0 = sim.c.wall;
    await run(t, sim, 6_000);
    failing = true;
    await run(t, sim, 500);
    await dead(t);
    assert.equal(t.s.state, "GLOBAL_HALTED");
    failing = false;
    await run(t, sim, 6_000); // 12.5 s after the first start
    assert.equal(t.s.state, "RUNNING");
    // restarted once inside the same episode (7 s in), then halted at its one deadline: 10 s after the FIRST start
    assert.deepEqual(view(t), { state: "BOT_HALTED", starts: 2, gas: "MISSING_TELEMETRY_FAIL_CLOSED", graced: 1 });
    assert.equal(t.of("BOT_HALT_WRITTEN").at(-1).ts_ms - t0, 10_000);
    assert.equal(t.of("GAS_TELEMETRY_GRACE_RESET").length, 0);
  });

  test("a running bot that had a reading and loses it has no grace: halted at once, however long the grace", async (ctx) => {
    const sim = simTime();
    const t = graceSup(ctx, { graceMs: 600_000, sim, tunables: { tickMs: 500 }, seed: { gas_balance_base_units: OK_WEI, gasObservedAtMs: sim.c.wall } });
    startManual(t);
    assert.deepEqual(view(t), { state: "RUNNING", starts: 1, gas: "OK", graced: 0 });
    await run(t, sim, 180_000);
    assert.equal(t.bot.state, "RUNNING");
    await run(t, sim, 500); // the reading is now 180.5 s old; the bot started 180.5 s ago, inside the 600 s grace
    assert.deepEqual(view(t), { state: "BOT_HALTED", starts: 1, gas: "STALE_TELEMETRY_FAIL_CLOSED", graced: 0 });
  });

  test("a bot restarted on its predecessor's fresh reading has the one deadline from ITS start to publish its own", async (ctx) => {
    const blank = (t, sim) => fs.writeFileSync(t.statusFile, JSON.stringify({ heartbeat_ms: sim.c.wall, operatorBalanceWei: null, gasObservedAtMs: null }));
    const seed = (sim) => ({ gas_balance_base_units: OK_WEI, gasObservedAtMs: sim.c.wall - 5_000 }); // the run before, 5 s ago
    const opts = (sim) => ({ graceMs: 10_000, sim, tunables: { tickMs: 500 }, seed: seed(sim) });

    // healthy: the new process blanks its status 1 s after its start and publishes 3 s later. Not halted; the episode closes.
    const sim = simTime();
    const t = graceSup(ctx, opts(sim));
    startManual(t);
    assert.deepEqual(view(t), { state: "RUNNING", starts: 1, gas: "OK", graced: 0 });
    assert.equal(fs.existsSync(t.graceFile), false, "nothing to cover while the old reading is fresh");
    await run(t, sim, 1_000);
    blank(t, sim);
    await run(t, sim, 500);
    assert.deepEqual(view(t), { state: "RUNNING", starts: 1, gas: "MISSING_TELEMETRY_FAIL_CLOSED", graced: 1 });
    assert.equal(t.of("GAS_TELEMETRY_GRACE")[0].remaining_ms, 8_500, "anchored at the start, 1.5 s ago");
    await run(t, sim, 2_500);
    fs.writeFileSync(t.statusFile, JSON.stringify({ gas_balance_base_units: OK_WEI, gasObservedAtMs: sim.c.wall }));
    await run(t, sim, 30_000);
    assert.deepEqual(view(t), { state: "RUNNING", starts: 1, gas: "OK", graced: 1 });
    assert.equal(fs.existsSync(t.graceFile), false);
    // ... and now that it has published its own reading, losing it halts at once
    blank(t, sim);
    await run(t, sim, 500);
    assert.equal(t.bot.state, "BOT_HALTED");

    // never publishes: blanked 8 s after its start, halted 10 s after its START, not 10 s after the blanking
    const sim2 = simTime();
    const n = graceSup(ctx, opts(sim2));
    startManual(n);
    const t0 = sim2.c.wall;
    await run(n, sim2, 8_000);
    blank(n, sim2);
    await run(n, sim2, 1_500);
    assert.equal(n.bot.state, "RUNNING");
    await run(n, sim2, 500);
    assert.deepEqual(view(n), { state: "BOT_HALTED", starts: 1, gas: "MISSING_TELEMETRY_FAIL_CLOSED", graced: 1 });
    assert.equal(n.of("BOT_HALT_WRITTEN")[0].ts_ms - t0, 10_000);

    // never publishes and leaves the old reading in place: halted the moment that one goes stale, 175 s after its start
    const sim3 = simTime();
    const o = graceSup(ctx, opts(sim3));
    startManual(o);
    await run(o, sim3, 175_000);
    assert.equal(o.bot.state, "RUNNING");
    await run(o, sim3, 500);
    assert.deepEqual(view(o), { state: "BOT_HALTED", starts: 1, gas: "STALE_TELEMETRY_FAIL_CLOSED", graced: 0 });
    assert.equal(o.of("GAS_TELEMETRY_GRACE_EXPIRED").length, 1);
  });

  test("a halt for a lost reading holds until the owner acts, even when the HALT file could not be written", async (ctx) => {
    const sim = simTime();
    const t = graceSup(ctx, { graceMs: 60_000, sim, tunables: { tickMs: 500 }, seed: { gas_balance_base_units: OK_WEI, gasObservedAtMs: sim.c.wall } });
    const writeBotHalt = t.s.writeBotHalt.bind(t.s);
    t.s.writeBotHalt = () => {}; // the bot's state directory is not writable
    startManual(t);
    await run(t, sim, 1_000);
    fs.writeFileSync(t.statusFile, JSON.stringify({ heartbeat_ms: sim.c.wall, operatorBalanceWei: null, gasObservedAtMs: null }));
    await run(t, sim, 30_000);
    assert.deepEqual(view(t), { state: "BOT_HALTED", starts: 1, gas: "MISSING_TELEMETRY_FAIL_CLOSED", graced: 0 });
    assert.equal(haltHead(t), null, "no HALT on disk, and still nothing is restarted");
    assert.equal(JSON.parse(fs.readFileSync(t.graceFile, "utf8")).expired, true);
    // the directory is writable again: the HALT lands, and the owner deleting it is what restarts the bot
    t.s.writeBotHalt = writeBotHalt;
    await run(t, sim, 1_000);
    assert.ok(haltHead(t).startsWith(`${GAS_HALT} `));
    assert.equal(t.bot.totalStarts, 1);
    fs.unlinkSync(t.haltFile);
    await run(t, sim, 1_000);
    assert.deepEqual(view(t), { state: "RUNNING", starts: 2, gas: "MISSING_TELEMETRY_FAIL_CLOSED", graced: 1 });
  });

  // ---- P1-2: "no reading" is an absent or a stale one, nothing else ------------------------------------------------
  test("under the grace a balance reported under the floor halts at once, stamped or not; a corrupt status file is INVALID", async (ctx) => {
    const cases = [
      ["zero, no timestamp", { gas_balance_base_units: "0" }, "GAS_FLOOR_BREACHED"],
      ["under the floor, no timestamp", { operatorBalanceWei: "100" }, "GAS_FLOOR_BREACHED"],
      ["under the floor, fresh timestamp", { gas_balance_base_units: "100", gasObservedAtMs: Date.now() - 1_000 }, "GAS_FLOOR_BREACHED"],
      ["a decimal balance under the floor", { native_balance: "0" }, "GAS_FLOOR_BREACHED"],
      ["cut-off JSON", "{\"gas_balance_base_units\":", "INVALID_TELEMETRY_FAIL_CLOSED"],
      ["an empty file", "", "INVALID_TELEMETRY_FAIL_CLOSED"],
      ["not an object", "[1,2]", "INVALID_TELEMETRY_FAIL_CLOSED"],
      ["a malformed value", { gas_balance_base_units: "abc" }, "INVALID_TELEMETRY_FAIL_CLOSED"],
    ];
    for (const [name, seed, status] of cases) {
      const t = graceSup(ctx, { graceMs: 60_000, seed });
      t.s.start();
      await sleep(150);
      assert.deepEqual(view(t), { state: "BOT_HALTED", starts: 0, gas: status, graced: 0 }, name);
      assert.ok(haltHead(t).startsWith(`${GAS_HALT} `), name);
      assert.equal(fs.existsSync(t.graceFile), false, name);
      await t.s.shutdown();
    }
    // a directory where the status file belongs is not "absent" either
    const d = graceSup(ctx, { graceMs: 60_000 });
    fs.mkdirSync(d.statusFile);
    assert.equal(d.s.checkGasFloor(d.bot, Date.now()), false);
    assert.equal(d.bot.gasWatchdog.status, "INVALID_TELEMETRY_FAIL_CLOSED");
  });

  test("what the grace still covers: no status, a status with no reading, a stamped stale reading (low or not), a healthy unstamped one", async (ctx) => {
    for (const [name, seed, status] of [
      ["no status file", undefined, "MISSING_TELEMETRY_FAIL_CLOSED"],
      ["a heartbeat and a null balance", { heartbeat_ms: Date.now(), operatorBalanceWei: null, gasObservedAtMs: null }, "MISSING_TELEMETRY_FAIL_CLOSED"],
      ["a stale healthy reading", { gas_balance_base_units: OK_WEI, gasObservedAtMs: Date.now() - 600_000 }, "STALE_TELEMETRY_FAIL_CLOSED"],
      ["a stale low reading (the owner topped up and restarts)", { gas_balance_base_units: "100", gasObservedAtMs: Date.now() - 600_000 }, "STALE_TELEMETRY_FAIL_CLOSED"],
      ["a healthy balance with no timestamp", { gas_balance_base_units: OK_WEI }, "MISSING_TELEMETRY_FAIL_CLOSED"],
    ]) {
      const t = graceSup(ctx, { graceMs: 60_000, seed });
      t.s.start();
      await sleep(120);
      assert.deepEqual(view(t), { state: "RUNNING", starts: 1, gas: status, graced: 1 }, name);
      await t.s.shutdown();
    }
  });

  test("a transient bad read is told apart from a corrupt file: up to three looks, and an I/O error is never INVALID", async (ctx) => {
    const good = JSON.stringify({ gas_balance_base_units: OK_WEI, gasObservedAtMs: Date.now() - 50 });
    const real = { readFileSync: fs.readFileSync, statSync: fs.statSync };
    const patched = async (patch, body) => {
      Object.assign(fs, patch);
      try {
        return await body();
      } finally {
        Object.assign(fs, real);
      }
    };
    const errno = (code) => Object.assign(new Error(code), { code });

    // a half-written file on the first two looks, the full one on the third: a healthy bot is not halted
    const t = graceSup(ctx, { graceMs: 60_000, seed: good });
    let looks = 0;
    const ok = await patched(
      { readFileSync: (file, ...rest) => (file === t.statusFile && ++looks <= 2 ? good.slice(0, 20) : real.readFileSync(file, ...rest)) },
      () => t.s.checkGasFloor(t.bot, Date.now()),
    );
    assert.deepEqual([ok, looks, t.bot.gasWatchdog.status, haltHead(t)], [true, 3, "OK", null]);

    // EBUSY / EPERM against a rename on the first looks, then readable: not halted either
    for (const code of ["EBUSY", "EPERM"]) {
      const u = graceSup(ctx, { graceMs: 60_000, seed: good });
      let stats = 0;
      const fine = await patched(
        { statSync: (file, ...rest) => { if (file === u.statusFile && ++stats <= 2) throw errno(code); return real.statSync(file, ...rest); } },
        () => u.s.checkGasFloor(u.bot, Date.now()),
      );
      assert.deepEqual([fine, stats, u.bot.gasWatchdog.status, haltHead(u)], [true, 3, "OK", null], code);
    }

    // three looks all unparseable: INVALID, halted at once
    const bad = graceSup(ctx, { graceMs: 60_000, seed: good.slice(0, 20) });
    let badLooks = 0;
    const halted = await patched(
      { readFileSync: (file, ...rest) => { if (file === bad.statusFile) badLooks++; return real.readFileSync(file, ...rest); } },
      () => bad.s.checkGasFloor(bad.bot, Date.now()),
    );
    assert.deepEqual([halted, badLooks, bad.bot.gasWatchdog.status, bad.bot.state], [false, 3, "INVALID_TELEMETRY_FAIL_CLOSED", "BOT_HALTED"]);

    // unreadable on every look: nothing was read, so it is "no reading" (MISSING), bounded by the one deadline; never INVALID
    const sim = simTime();
    const busy = graceSup(ctx, { graceMs: 10_000, sim, seed: good, tunables: { tickMs: 500 } });
    await patched(
      { statSync: (file, ...rest) => { if (file === busy.statusFile) throw errno("EBUSY"); return real.statSync(file, ...rest); } },
      async () => {
        startManual(busy);
        assert.deepEqual(view(busy), { state: "RUNNING", starts: 1, gas: "MISSING_TELEMETRY_FAIL_CLOSED", graced: 1 });
        await run(busy, sim, 9_500);
        assert.equal(busy.bot.state, "RUNNING");
        await run(busy, sim, 500);
        assert.deepEqual(view(busy), { state: "BOT_HALTED", starts: 1, gas: "MISSING_TELEMETRY_FAIL_CLOSED", graced: 1 });
      },
    );

    // strict mode keeps its single look
    const strict = graceSup(ctx, { graceMs: null, seed: good });
    let strictLooks = 0;
    await patched(
      { readFileSync: (file, ...rest) => (file === strict.statusFile && ++strictLooks ? good.slice(0, 20) : real.readFileSync(file, ...rest)) },
      () => strict.s.checkGasFloor(strict.bot, Date.now()),
    );
    assert.deepEqual([strictLooks, strict.bot.gasWatchdog.status], [1, "MISSING_TELEMETRY_FAIL_CLOSED"]);
  });

  test("evaluateGasFloor graceActive: MISSING and STALE mean no reading and nothing else", () => {
    const now = 1_800_000_000_000;
    const spec = { gasAsset: "ETH" };
    const status = (telemetry, graceActive = true) => fleet.evaluateGasFloor(spec, telemetry, { liveArmed: true, now, graceActive }).status;
    assert.equal(status(null), "MISSING_TELEMETRY_FAIL_CLOSED");
    assert.equal(status({ heartbeat_ms: now }), "MISSING_TELEMETRY_FAIL_CLOSED");
    assert.equal(status({ gas_balance_base_units: OK_WEI }), "MISSING_TELEMETRY_FAIL_CLOSED");
    assert.equal(status({ gas_balance_base_units: "0" }), "GAS_FLOOR_BREACHED");
    assert.equal(status({ gas_balance_base_units: "0", gasObservedAtMs: now - 200_000 }), "STALE_TELEMETRY_FAIL_CLOSED");
    assert.equal(status({ gas_balance_base_units: "0", gasObservedAtMs: now + 1 }), "INVALID_TELEMETRY_FAIL_CLOSED");
    assert.equal(status({ gas_balance: "0.01" }), "GAS_FLOOR_BREACHED");
    assert.equal(status({ native_balance: 0 }), "GAS_FLOOR_BREACHED");
    assert.equal(status({ gas_balance: "1.5" }), "MISSING_TELEMETRY_FAIL_CLOSED", "a healthy decimal is still no reading for an armed bot");
    assert.equal(status({ ETH: { price: 3000 } }), "MISSING_TELEMETRY_FAIL_CLOSED", "an unrelated object is not a balance");
    assert.equal(status(fleet.GAS_TELEMETRY_UNPARSEABLE), "INVALID_TELEMETRY_FAIL_CLOSED");
    const zero = fleet.evaluateGasFloor(spec, { gas_balance_base_units: "0" }, { liveArmed: true, now, graceActive: true });
    assert.deepEqual([zero.observed, zero.observed_base_units, zero.ok, zero.breached], ["0", "0", false, true]);
    // a disarmed bot is judged as before, with or without it
    for (const graceActive of [false, true]) {
      assert.equal(fleet.evaluateGasFloor(spec, null, { now, graceActive }).status, "UNREPORTED_PAPER");
      assert.equal(fleet.evaluateGasFloor(spec, fleet.GAS_TELEMETRY_UNPARSEABLE, { now, graceActive }).status, "UNREPORTED_PAPER");
      assert.equal(fleet.evaluateGasFloor(spec, { gas_balance: "0.01" }, { now, graceActive }).status, "GAS_FLOOR_BREACHED");
    }
  });

  // ---- P2-1: the event marks a real spawn under the grace, once per episode -----------------------------------------
  test("GAS_TELEMETRY_GRACE is logged at the spawn, not while a HALT keeps the bot down", async (ctx) => {
    const t = graceSup(ctx, { graceMs: 60_000, halt: true });
    t.s.start();
    await sleep(150);
    assert.deepEqual(view(t), { state: "BOT_HALTED", starts: 0, gas: "MISSING_TELEMETRY_FAIL_CLOSED", graced: 0 });
    assert.equal(fs.existsSync(t.graceFile), false, "no episode is open before a start");
    fs.unlinkSync(t.haltFile);
    await waitFor(() => t.bot.state === "RUNNING", { what: "the start after the HALT is deleted" });
    const types = t.events.map((e) => e.type);
    assert.deepEqual(types.slice(types.indexOf("BOT_HALT_CLEARED")), ["BOT_HALT_CLEARED", "BOT_STARTED", "GAS_TELEMETRY_GRACE"]);
    const [noted] = t.of("GAS_TELEMETRY_GRACE");
    assert.deepEqual({ bot: noted.bot, status: noted.status, grace_ms: noted.grace_ms, start_no: noted.start_no }, { bot: "alpha", status: "MISSING_TELEMETRY_FAIL_CLOSED", grace_ms: 60_000, start_no: 1 });
    assert.ok(noted.remaining_ms > 59_000 && noted.remaining_ms <= 60_000);
  });

  test("a supervisor that starts on an existing gas-floor HALT logs no grace and starts nothing", async (ctx) => {
    const first = graceSup(ctx, { graceMs: 0 });
    first.s.start();
    await sleep(100);
    assert.equal(first.bot.state, "BOT_HALTED");
    await first.s.shutdown();
    const second = graceSup(ctx, { graceMs: 60_000, root: first.root });
    second.s.start();
    await sleep(150);
    assert.deepEqual(view(second), { state: "BOT_HALTED", starts: 0, gas: "MISSING_TELEMETRY_FAIL_CLOSED", graced: 0 });
  });

  test("a bot that cannot be spawned logs no grace, and the deadline still runs from that first attempt", async (ctx) => {
    const sim = simTime();
    const t = graceSup(ctx, { graceMs: 5_000, sim, tunables: { tickMs: 500, backoffBaseMs: 500, backoffMaxMs: 500 } });
    t.bot.spec = { ...t.bot.spec, command: path.join(t.root, "no_such_binary") };
    startManual(t);
    for (let i = 0; i < 14 && t.bot.state !== "BOT_HALTED"; i++) {
      await sleep(60); // a failed spawn is reported asynchronously
      await run(t, sim, 500);
    }
    assert.equal(t.bot.state, "BOT_HALTED");
    assert.ok(t.bot.totalFailures >= 2, `spawn attempts that failed: ${t.bot.totalFailures}`);
    assert.equal(t.of("GAS_TELEMETRY_GRACE").length, 0);
    assert.equal(t.of("GAS_TELEMETRY_GRACE_EXPIRED").length, 1);
  });

  // ---- P2-2: the deadline is monotonic ------------------------------------------------------------------------------
  test("a backward wall-clock step cannot extend the grace, and a forward step can only end it early", async (ctx) => {
    // the reviewer's case: grace 10 s, the wall clock set back 60 s after the spawn; the monotonic clock keeps counting
    const sim = simTime();
    const t = graceSup(ctx, { graceMs: 10_000, sim, tunables: { tickMs: 500 } });
    startManual(t);
    sim.c.wall -= 60_000;
    t.s.tick();
    assert.equal(t.bot.state, "RUNNING", "no time has passed");
    await run(t, sim, 9_500);
    assert.equal(t.bot.state, "RUNNING");
    await run(t, sim, 500);
    assert.equal(t.bot.state, "BOT_HALTED", "10 s of real time, with the wall clock still 50 s behind the spawn");

    // a supervisor given a simulated wall clock only (no monotonic one): the forward movement of that clock counts
    const wall = simTime();
    const w = graceSup(ctx, { graceMs: 10_000, tunables: { tickMs: 500 } });
    w.s.clock = wall.clock;
    startManual(w);
    wall.c.wall -= 60_000;
    assert.equal(w.s.checkGasFloor(w.bot, wall.c.wall), true);
    wall.c.wall += 69_000;
    assert.equal(w.s.checkGasFloor(w.bot, wall.c.wall), false, "69 s later, 9 s after the spawn by the stepped clock");

    // forward: the wall clock jumps past the deadline while the monotonic clock has not moved
    const f = graceSup(ctx, { graceMs: 10_000, sim: simTime(), tunables: { tickMs: 500 } });
    startManual(f);
    assert.equal(f.s.checkGasFloor(f.bot, 1_800_000_000_000 + 11_000), false);
  });

  // ---- the default is today's strict behaviour ----------------------------------------------------------------------
  test("gasTelemetryGraceMs defaults to 0 and the strict behaviour is unchanged", async (ctx) => {
    assert.equal(fleet.DEFAULTS.gasTelemetryGraceMs, 0);
    const now = Date.now();
    const strictCases = [
      ["no status file", undefined, "MISSING_TELEMETRY_FAIL_CLOSED"],
      ["cut-off JSON", "{\"gas_balance_base_units\":", "MISSING_TELEMETRY_FAIL_CLOSED"],
      ["an empty file", "", "MISSING_TELEMETRY_FAIL_CLOSED"],
      ["zero, no timestamp", { gas_balance_base_units: "0" }, "MISSING_TELEMETRY_FAIL_CLOSED"],
      ["a decimal balance", { native_balance: "0" }, "MISSING_TELEMETRY_FAIL_CLOSED"],
      ["a heartbeat and a null balance", { heartbeat_ms: now, operatorBalanceWei: null, gasObservedAtMs: null }, "MISSING_TELEMETRY_FAIL_CLOSED"],
      ["a stale reading", { gas_balance_base_units: OK_WEI, gasObservedAtMs: now - 600_000 }, "STALE_TELEMETRY_FAIL_CLOSED"],
      ["under the floor", { gas_balance_base_units: "100", gasObservedAtMs: now - 1_000 }, "GAS_FLOOR_BREACHED"],
      ["a malformed value", { gas_balance_base_units: "abc" }, "INVALID_TELEMETRY_FAIL_CLOSED"],
    ];
    for (const graceMs of [null, 0]) {
      for (const [name, seed, status] of strictCases) {
        const t = graceSup(ctx, { graceMs, seed });
        assert.equal(t.cfg.tunables.gasTelemetryGraceMs, 0);
        t.s.start();
        await sleep(100);
        assert.deepEqual(view(t), { state: "BOT_HALTED", starts: 0, gas: status, graced: 0 }, name);
        assert.deepEqual(t.events.map((e) => e.type), ["SUPERVISOR_START", "LIVE_ARMED_PASSTHROUGH", "GAS_FLOOR_BREACHED", "BOT_HALT_WRITTEN"], name);
        const breach = t.of("GAS_FLOOR_BREACHED")[0];
        assert.deepEqual(Object.keys(breach), ["schema", "ts_ms", "seq", "type", "bot", "asset", "floor", "observed", "status"], name);
        assert.equal(breach.status, status, name);
        assert.match(haltHead(t), new RegExp(`^${GAS_HALT} \\S+ pid=\\d+ reason=GAS_FLOOR_BREACHED:ETH:${status}\\n$`), name);
        // the owner deleting the HALT changes nothing: it is written again before any start
        fs.unlinkSync(t.haltFile);
        await waitFor(() => fs.existsSync(t.haltFile), { what: "the HALT to be written again" });
        assert.equal(t.bot.totalStarts, 0, name);
        assert.equal(fs.existsSync(path.dirname(t.graceFile)), false, name);
        assert.equal(t.events.some((e) => e.type.startsWith("GAS_TELEMETRY_GRACE") || e.type.startsWith("GAS_GRACE")), false, name);
        await t.s.shutdown();
      }
    }
    // a running armed bot with a healthy reading, then one unreadable look: strict mode halts on it, as before
    const r = graceSup(ctx, { graceMs: null, seed: { gas_balance_base_units: OK_WEI, gasObservedAtMs: now } });
    assert.equal(r.s.checkGasFloor(r.bot, Date.now()), true);
    fs.writeFileSync(r.statusFile, "");
    assert.equal(r.s.checkGasFloor(r.bot, Date.now()), false);
    assert.deepEqual([r.bot.gasWatchdog.status, r.bot.state], ["MISSING_TELEMETRY_FAIL_CLOSED", "BOT_HALTED"]);
    // the pure classifier, armed, exactly as before
    const spec = { gasAsset: "ETH" };
    const T = 1_800_000_000_000;
    const base = { asset: "ETH", floor: "0.05", floor_base_units: "50000000000000000" };
    const missing = { ...base, observed: null, observed_base_units: null, status: "MISSING_TELEMETRY_FAIL_CLOSED", ok: false, breached: true };
    assert.deepEqual(fleet.evaluateGasFloor(spec, null, { liveArmed: true, now: T }), missing);
    assert.deepEqual(fleet.evaluateGasFloor(spec, { gas_balance_base_units: "0" }, { liveArmed: true, now: T }), missing);
    assert.deepEqual(fleet.evaluateGasFloor(spec, { gas_balance: "0" }, { liveArmed: true, now: T }), missing);
    assert.deepEqual(fleet.evaluateGasFloor(spec, { native_balance: "0" }, { liveArmed: true, now: T }), missing);
    assert.deepEqual(fleet.evaluateGasFloor(spec, { gas_balance_base_units: "0", gasObservedAtMs: T - 1 }, { liveArmed: true, now: T }),
      { ...base, observed: "0", observed_base_units: "0", status: "GAS_FLOOR_BREACHED", ok: false, breached: true });
    assert.deepEqual(fleet.evaluateGasFloor(spec, { gas_balance_base_units: OK_WEI, gasObservedAtMs: T - 180_001 }, { liveArmed: true, now: T }),
      { ...base, observed: null, observed_base_units: null, status: "STALE_TELEMETRY_FAIL_CLOSED", ok: false, breached: true });
  });
});

// ---------------------------------------------------------------------------------------------------------------
// Reduce-only restart (W68 lane-b, review of PR #734)
// ---------------------------------------------------------------------------------------------------------------

/*
 * An ARMED meme_jito_bot whose durable ledger records an open
 * position is spawned in an explicit reduce-only mode while its HALT, GLOBAL_HALT or the gas floor (low or missing
 * telemetry) would otherwise keep it unspawned, so a position can always be reduced. Everything else is unchanged.
 *
 * Offline: each case builds a throwaway root in os.tmpdir() with a stub `meme_jito_bot/meme_jito_runner.mjs` (no network,
 * no key, no repository state). The supervisor runs on an injected clock; assertions are on states, events, files and the
 * child's own report of its env, never on elapsed wall time. Every supervisor is shut down in `t.after`.
 */
describe("reduce-only restart: a held armed bot with an open position is spawned only reduce-only", () => {
  const NOW = 1_900_000_000_000;
  const LEDGER_SCHEMA = "apex.meme_jito_bot.live_positions.v1";
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const test = (name, fn) => it(name, { timeout: 60_000 }, fn);
  const supervisors = [];
  const roots = [];
  // Backstop: whatever a failed test left alive is killed and every throwaway root removed, after the supervisors stop.
  after(async () => {
    for (const sup of supervisors) {
      await sup.shutdown("TEST_DONE").catch(() => {});
      for (const b of sup.bots.values()) if (b.alive()) b.child.kill("SIGKILL");
    }
    for (const root of roots) fs.rmSync(root, { recursive: true, force: true });
  });

  async function waitFor(fn, what) {
    for (let i = 0; i < 1_000; i++) {
      let v = null;
      try {
        v = await fn();
      } catch {
        v = null;
      }
      if (v) return v;
      await sleep(20);
    }
    throw new Error(`timed out waiting for ${what}`);
  }

  /** The test process's environment with every arming flag removed. */
  function cleanEnv(extra = {}) {
    const env = {};
    for (const [k, v] of Object.entries(process.env)) if (!/ARMED$/i.test(k) && !k.startsWith("APEX_FLEET_") && !k.startsWith("MEME_JITO_")) env[k] = v;
    return { ...env, ...extra };
  }
  const ARMED = { APEX_FLEET_HOST_ID: "test-reduce-only-1", APEX_FLEET_LIVE_ARMED: "1", MEME_JITO_LIVE_ARMED: "1" };

  // The stub runner reports what it was started with, then does what `behaviour` says: hold (until SIGTERM), go flat and
  // exit 3 (a finished reduce-only wind-down), or crash (exit 1).
  const STUB = `
  import fs from "node:fs";
  import path from "node:path";
  const dir = process.env.APEX_FLEET_STATE_DIR || path.join(process.cwd(), "state", "paper", "meme_jito_bot");
  const read = (name) => { try { return fs.readFileSync(path.join(dir, name), "utf8"); } catch { return null; } };
  const report = {
    reduceOnly: process.env.APEX_FLEET_REDUCE_ONLY ?? null,
    memeEntriesOff: process.env.MEME_JITO_ENTRIES_OFF ?? null,
    armed: process.env.MEME_JITO_LIVE_ARMED ?? null,
    entriesOffFile: read("ENTRIES_OFF"),
    haltFile: read("HALT") !== null,
  };
  const n = fs.readdirSync(dir).filter((f) => f.startsWith("child_start_")).length + 1;
  fs.writeFileSync(path.join(dir, "child_start_" + n + ".json"), JSON.stringify(report));
  const behaviour = (read("behaviour") || "hold").trim();
  if (behaviour === "flat-exit-3") {
    fs.writeFileSync(path.join(dir, "live_positions.json"), JSON.stringify({ schema: "${LEDGER_SCHEMA}", positions: { "pos-1": { positionId: "pos-1", status: "CLOSED" } } }));
    process.exit(3);
  } else if (behaviour === "crash") {
    process.exit(1);
  } else {
    process.on("SIGTERM", () => process.exit(0));
    setInterval(() => {}, 1_000);
  }
  `;

  function world(t, { ledger = "open", behaviour = "hold" } = {}) {
    const root = fs.mkdtempSync(path.join(os.tmpdir(), "apex-fleet-ro-"));
    roots.push(root);
    const stateRoot = path.join(root, "state", "paper");
    const dir = path.join(stateRoot, "meme_jito_bot");
    fs.mkdirSync(path.join(root, "meme_jito_bot"), { recursive: true });
    fs.mkdirSync(dir, { recursive: true });
    fs.writeFileSync(path.join(root, "meme_jito_bot", "meme_jito_runner.mjs"), STUB);
    fs.writeFileSync(path.join(dir, "behaviour"), behaviour);
    const positions = { open: { "pos-1": { positionId: "pos-1", status: "OPEN", mint: "FakeMint111" } }, flat: { "pos-1": { positionId: "pos-1", status: "CLOSED" } } };
    if (ledger === "corrupt") fs.writeFileSync(path.join(dir, "live_positions.json"), "{not json");
    else if (ledger !== "none") fs.writeFileSync(path.join(dir, "live_positions.json"), JSON.stringify({ schema: LEDGER_SCHEMA, positions: positions[ledger] }));
    const goodGas = () => fs.writeFileSync(path.join(dir, "keeper_status.json"), JSON.stringify({ gas_balance_base_units: "1000000000", gasObservedAtMs: NOW }));
    const starts = () => fs.readdirSync(dir).filter((f) => f.startsWith("child_start_")).sort().map((f) => JSON.parse(fs.readFileSync(path.join(dir, f), "utf8")));
    return { root, stateRoot, dir, goodGas, starts };
  }

  function supervise(t, w, { env = ARMED, tunables = {} } = {}) {
    const clock = { now: NOW };
    const cfg = fleet.resolveConfig({
      root: w.root,
      only: ["meme_jito_bot"],
      bots: { meme_jito_bot: { allowLive: true } },
      tunables: { tickMs: 20, backoffBaseMs: 1_000, backoffMaxMs: 8_000, gracefulStopMs: 1_000, crashWindowMs: 300_000, maxCrashesInWindow: 5, ...tunables },
    });
    const sup = new fleet.FleetSupervisor({ cfg, env: cleanEnv(env), clock: () => clock.now });
    supervisors.push(sup);
    t.after(async () => {
      await sup.shutdown("TEST_DONE");
      for (const b of sup.bots.values()) if (b.alive()) b.child.kill("SIGKILL");
    });
    const bot = () => sup.bots.get("meme_jito_bot");
    // The supervisor's own JSONL event log is the event stream.
    const of = (type) => {
      let text = "";
      try {
        text = fs.readFileSync(cfg.paths.events, "utf8");
      } catch {
        return [];
      }
      return text.split("\n").filter(Boolean).map((l) => JSON.parse(l)).filter((e) => e.type === type);
    };
    return { sup, cfg, clock, bot, of };
  }

  // ---------------------------------------------------------------------------------------------------------------
  // The four ways the supervisor used to hold a bot with an open position unspawned
  // ---------------------------------------------------------------------------------------------------------------

  const HELD = {
    "its own HALT": (w) => {
      fs.writeFileSync(path.join(w.dir, "HALT"), "owner halt\n");
      w.goodGas();
    },
    GLOBAL_HALT: (w) => {
      fs.writeFileSync(path.join(w.stateRoot, "GLOBAL_HALT"), "global halt\n");
      w.goodGas();
    },
    "gas below the floor": (w) => {
      fs.writeFileSync(path.join(w.dir, "keeper_status.json"), JSON.stringify({ gas_balance_base_units: "345641440", gasObservedAtMs: NOW }));
    },
    "missing gas telemetry": () => {},
  };

  for (const [name, hold] of Object.entries(HELD)) {
    test(`held by ${name} with an open position: spawned ONLY in reduce-only mode, supervised as a drain`, async (t) => {
      const w = world(t);
      hold(w);
      const s = supervise(t, w);
      s.sup.start("run");
      const report = (await waitFor(() => w.starts()[0], "the reduce-only child"));
      assert.equal(s.bot().state, "DRAINING");
      assert.equal(s.bot().drainReason, fleet.REDUCE_ONLY_DRAIN_REASON);
      assert.deepEqual(
        [report.reduceOnly, report.memeEntriesOff, report.armed, report.haltFile],
        ["1", "1", "1", true],
        "reduce-only env, entries switched off, armed only to exit, and its HALT still there for its own reduce-only latch",
      );
      assert.ok(report.entriesOffFile?.startsWith(fleet.REDUCE_ONLY_ENTRIES_OFF_MARKER) || report.entriesOffFile?.startsWith(fleet.ENTRIES_OFF_MARKER) ||
        report.entriesOffFile?.startsWith(fleet.GAS_FLOOR_ENTRIES_OFF_MARKER), "ENTRIES_OFF was on disk before the child started");
      assert.equal(s.of("BOT_REDUCE_ONLY_RESTART").length, 1);
      assert.equal(s.of("BOT_REDUCE_ONLY_RESTART")[0].open_positions, 1);
      assert.notEqual(s.bot().reduceOnlyRun, null);
    });
  }

  // ---------------------------------------------------------------------------------------------------------------
  // Otherwise unchanged
  // ---------------------------------------------------------------------------------------------------------------

  const NOT_SPAWNED = {
    "a flat ledger": { ledger: "flat" },
    "no ledger at all": { ledger: "none" },
    "a corrupt ledger": { ledger: "corrupt" },
    "a disarmed fleet": { env: { APEX_FLEET_HOST_ID: "test-reduce-only-1" } },
    "the bot's FLATTEN file": { flatten: true },
  };

  for (const [name, c] of Object.entries(NOT_SPAWNED)) {
    test(`held by its own HALT with ${name}: never spawned, exactly as before`, async (t) => {
      const w = world(t, { ledger: c.ledger ?? "open" });
      fs.writeFileSync(path.join(w.dir, "HALT"), "owner halt\n");
      if (c.flatten) fs.writeFileSync(path.join(w.dir, "FLATTEN"), "");
      w.goodGas();
      const s = supervise(t, w, { env: c.env ?? ARMED });
      s.sup.start("run");
      for (let i = 0; i < 10; i++) {
        s.clock.now += 10_000;
        s.sup.tick();
      }
      assert.equal(s.bot().totalStarts, 0);
      assert.equal(s.bot().state, "BOT_HALTED");
      assert.equal(s.of("BOT_REDUCE_ONLY_RESTART").length, 0);
      assert.equal(fs.existsSync(path.join(w.dir, "ENTRIES_OFF")), false, "nothing was written for a bot that is not spawned");
    });
  }

  // ---------------------------------------------------------------------------------------------------------------
  // Lifecycle of a reduce-only run
  // ---------------------------------------------------------------------------------------------------------------

  test("a reduce-only run that goes flat (exit 3) returns to BOT_HALTED, is not a crash, and is not started again", async (t) => {
    const w = world(t, { behaviour: "flat-exit-3" });
    fs.writeFileSync(path.join(w.dir, "HALT"), "owner halt\n");
    w.goodGas();
    const s = supervise(t, w);
    s.sup.start("run");
    await waitFor(() => s.of("BOT_REDUCE_ONLY_EXITED").length === 1, "the reduce-only exit");
    assert.deepEqual([s.bot().state, s.bot().totalFailures, s.of("BOT_REDUCE_ONLY_EXITED")[0].flat], ["BOT_HALTED", 0, true]);
    for (let i = 0; i < 10; i++) {
      s.clock.now += 10_000;
      s.sup.tick();
    }
    assert.equal(s.bot().totalStarts, 1, "flat: nothing left to reduce, so it stays held");

    // The owner lifts the HALT: the supervisor's own reduce-only ENTRIES_OFF is released and a NORMAL start follows.
    fs.writeFileSync(path.join(w.dir, "behaviour"), "hold");
    fs.rmSync(path.join(w.dir, "HALT"));
    s.sup.tick();
    const normal = await waitFor(() => w.starts()[1], "the normal start");
    assert.equal(s.bot().state, "RUNNING");
    assert.deepEqual([normal.reduceOnly, normal.memeEntriesOff, normal.entriesOffFile], [null, null, null]);
  });

  test("a reduce-only child that crashes is restarted reduce-only after a backoff, never in a tight loop", async (t) => {
    const w = world(t, { behaviour: "crash" });
    fs.writeFileSync(path.join(w.dir, "HALT"), "owner halt\n");
    w.goodGas();
    const s = supervise(t, w);
    s.sup.start("run");
    await waitFor(() => s.of("BOT_REDUCE_ONLY_EXITED").length === 1, "the first reduce-only exit");
    const exited = s.of("BOT_REDUCE_ONLY_EXITED")[0];
    assert.deepEqual([exited.flat, exited.next_reduce_only_ms], [false, NOW + 1_000]);
    for (let i = 0; i < 5; i++) s.sup.tick(); // the clock has not moved: held, no respawn
    assert.equal(s.bot().totalStarts, 1);
    assert.equal(s.bot().state, "BOT_HALTED");
    s.clock.now += 1_000;
    s.sup.tick();
    await waitFor(() => s.of("BOT_REDUCE_ONLY_EXITED").length === 2, "the second reduce-only exit");
    assert.equal(s.bot().totalStarts, 2);
    assert.equal(s.of("BOT_REDUCE_ONLY_EXITED")[1].next_reduce_only_ms, NOW + 1_000 + 2_000, "exponential backoff");
    assert.ok(w.starts().every((r) => r.reduceOnly === "1"), "every restart was reduce-only");
  });

  test("review 3C: a bot that crashes while draining under GLOBAL_HALT with inventory is restarted reduce-only to finish the exit", async (t) => {
    const w = world(t);
    w.goodGas();
    const s = supervise(t, w);
    s.sup.start("run");
    await waitFor(() => w.starts()[0], "the normal start");
    assert.equal(s.bot().state, "RUNNING");
    fs.writeFileSync(path.join(w.stateRoot, "GLOBAL_HALT"), "emergency\n");
    s.sup.tick();
    assert.equal(s.bot().state, "DRAINING");
    s.bot().child.kill("SIGKILL"); // the drain dies mid-way (OOM, feed crash)
    // The crash returns it to GLOBAL_HALTED; with an open position the very next tick restarts it, reduce-only.
    await waitFor(() => w.starts()[1], "the reduce-only restart");
    await waitFor(() => s.of("BOT_REDUCE_ONLY_RESTART").length === 1, "the reduce-only restart event");
    assert.equal(s.bot().totalStarts, 2);
    assert.equal(s.bot().drainReason, fleet.REDUCE_ONLY_DRAIN_REASON);
    assert.equal(w.starts()[1].reduceOnly, "1");
    assert.equal(s.of("BOT_REDUCE_ONLY_RESTART")[0].held_by, "GLOBAL_HALT");
  });

  // ---------------------------------------------------------------------------------------------------------------
  // Review round 3 (W69): a hard kill latches; a reduce-only crash loop quarantines under GLOBAL_HALT too
  // ---------------------------------------------------------------------------------------------------------------

  /** Advances the injected clock and ticks `n` times: a latched bot must stay down however much time passes. */
  /** A fresh gas reading at `ms` (the injected clock), so a held bot is not also held by stale gas telemetry. */
  const gasAt = (w, ms) => fs.writeFileSync(path.join(w.dir, "keeper_status.json"), JSON.stringify({ gas_balance_base_units: "1000000000", gasObservedAtMs: ms }));
  const idle = (s, n = 10) => {
    for (let i = 0; i < n; i++) {
      s.clock.now += 10_000;
      s.sup.tick();
    }
  };

  test("review R3 B-1 / R4: hardKillBot under GLOBAL_HALT latches the bot: no restart until the owner deletes its HARD_KILL (not GLOBAL_HALT)", async (t) => {
    const w = world(t);
    w.goodGas();
    const s = supervise(t, w);
    s.sup.start("run");
    await waitFor(() => w.starts()[0], "the normal start");
    fs.writeFileSync(path.join(w.stateRoot, "GLOBAL_HALT"), "halt\n");
    s.sup.tick();
    assert.equal(s.bot().state, "DRAINING");
    assert.equal(s.sup.hardKillBot("meme_jito_bot", "SIGNER_COMPROMISE"), true);
    await waitFor(() => !s.bot().alive() && s.bot().state === "GLOBAL_HALTED", "the hard-killed bot down");
    idle(s);
    await sleep(100); // a respawned child would have reported by now
    assert.equal(s.bot().totalStarts, 1, "no process with the key ran again");
    assert.equal(w.starts().length, 1);
    assert.equal(s.of("BOT_REDUCE_ONLY_RESTART").length, 0);
    assert.deepEqual(s.of("BOT_REDUCE_ONLY_REFUSED").map((e) => e.reason), ["BOT_HARD_KILL_LATCH"], "refused once, not once per tick");
    // R5 B-R5-1: inside GLOBAL_HALT too, the bot's HALT is rewritten as a hard-kill HALT (status held_by re-read from disk)
    assert.deepEqual([s.bot().hardKilled.heldBy, s.bot().hardKilled.reason], ["HARD_KILL_HALT", "SIGNER_COMPROMISE"]);
    assert.ok(fs.readFileSync(path.join(w.dir, "HALT"), "utf8").startsWith(fleet.HARD_KILL_HALT_MARKER));
    assert.ok(fs.readFileSync(path.join(w.dir, "HARD_KILL"), "utf8").startsWith(fleet.HARD_KILL_LATCH_MARKER), "the latch is on disk");

    // R4: lifting GLOBAL_HALT no longer clears it.
    fs.rmSync(path.join(w.stateRoot, "GLOBAL_HALT"));
    idle(s);
    await sleep(100);
    assert.notEqual(s.bot().hardKilled, null);
    assert.equal(s.bot().totalStarts, 1);
    assert.equal(s.of("BOT_HARD_KILL_LATCH_CLEARED").length, 0);

    // R5 B-R5-1: lifting GLOBAL_HALT kept the bot's hard-kill HALT, so the owner deleting HARD_KILL alone clears the
    // latch and the bot restarts reduce-only (wind-down); deleting the HALT too resumes normal trading.
    assert.ok(fs.readFileSync(path.join(w.dir, "HALT"), "utf8").startsWith(fleet.HARD_KILL_HALT_MARKER));
    gasAt(w, s.clock.now); // the idle ticks aged the fixture's gas reading past its deadline
    fs.rmSync(path.join(w.dir, "HARD_KILL"));
    s.sup.tick();
    assert.equal(s.bot().hardKilled, null);
    assert.deepEqual(s.of("BOT_HARD_KILL_LATCH_CLEARED").map((e) => e.by), ["HARD_KILL_FILE_DELETED"]);
    idle(s, 2);
    const windDown = await waitFor(() => w.starts()[1], "the reduce-only start after the owner deleted HARD_KILL");
    assert.equal(windDown.reduceOnly, "1");
  });

  test("review R3 B-1 / R4: triggerGlobalHalt({ hardKill: true }) latches globally: no restart until the owner deletes <stateRoot>/HARD_KILL", async (t) => {
    const w = world(t);
    w.goodGas();
    const s = supervise(t, w);
    s.sup.start("run");
    await waitFor(() => w.starts()[0], "the normal start");
    s.sup.triggerGlobalHalt("SIGNER_COMPROMISE", { hardKill: true });
    await waitFor(() => !s.bot().alive() && s.bot().state === "GLOBAL_HALTED", "the bot hard-killed without a drain");
    idle(s);
    await sleep(100);
    assert.equal(s.bot().totalStarts, 1, "no process with the key ran again");
    assert.equal(s.of("BOT_REDUCE_ONLY_RESTART").length, 0);
    assert.deepEqual(s.of("BOT_REDUCE_ONLY_REFUSED").map((e) => e.reason), ["GLOBAL_HARD_KILL_LATCH"]);
    assert.equal(s.of("GLOBAL_HARD_KILL_LATCHED").length, 1);
    assert.ok(fs.readFileSync(path.join(w.stateRoot, "HARD_KILL"), "utf8").startsWith(fleet.HARD_KILL_LATCH_MARKER));

    fs.rmSync(path.join(w.stateRoot, "GLOBAL_HALT"));
    idle(s);
    await sleep(100);
    assert.notEqual(s.sup.globalHardKilled, null, "R4: lifting GLOBAL_HALT never clears a hard kill");
    assert.equal(s.bot().totalStarts, 1);

    gasAt(w, s.clock.now); // the idle ticks aged the fixture's gas reading past its deadline
    fs.rmSync(path.join(w.stateRoot, "HARD_KILL"));
    s.sup.tick();
    assert.equal(s.sup.globalHardKilled, null);
    assert.deepEqual(s.of("GLOBAL_HARD_KILL_LATCH_CLEARED").map((e) => e.by), ["HARD_KILL_FILE_DELETED"]);
    idle(s, 2);
    const normal = await waitFor(() => w.starts()[1], "the normal start after the owner deleted HARD_KILL");
    assert.equal(normal.reduceOnly, null);
  });

  test("review R3 B-1 / R4: hardKillBot outside a halt writes HARD_KILL and the bot's HALT, and holds it until the owner deletes HARD_KILL", async (t) => {
    const w = world(t);
    w.goodGas();
    const s = supervise(t, w);
    s.sup.start("run");
    await waitFor(() => w.starts()[0], "the normal start");
    assert.equal(s.sup.hardKillBot("meme_jito_bot", "SIGNER_COMPROMISE"), true);
    await waitFor(() => !s.bot().alive() && s.bot().state === "BOT_HALTED", "the hard-killed bot held");
    assert.ok(fs.readFileSync(path.join(w.dir, "HALT"), "utf8").startsWith(fleet.HARD_KILL_HALT_MARKER));
    idle(s);
    s.sup.releaseOwnHaltMarkers(); // never releases a hard-kill HALT: only the owner does
    assert.equal(fs.existsSync(path.join(w.dir, "HALT")), true);
    await sleep(100);
    assert.equal(s.bot().totalStarts, 1, "no process with the key ran again");
    assert.equal(s.of("BOT_REDUCE_ONLY_RESTART").length, 0);
    assert.deepEqual(s.of("BOT_REDUCE_ONLY_REFUSED").map((e) => e.reason), ["BOT_HARD_KILL_LATCH"]);
    const latch = s.sup.snapshot(s.clock.now).bots.meme_jito_bot.hard_kill_latch;
    assert.deepEqual([latch.reason, latch.since_ms, latch.held_by, latch.persisted], ["SIGNER_COMPROMISE", s.bot().hardKilled.sinceMs, "HARD_KILL_HALT", true]);
    assert.match(latch.file, /HARD_KILL$/);

    // R4: deleting the HALT alone does not clear it.
    fs.rmSync(path.join(w.dir, "HALT"));
    idle(s);
    await sleep(100);
    assert.notEqual(s.bot().hardKilled, null);
    assert.equal(s.bot().totalStarts, 1);
    gasAt(w, s.clock.now); // the idle ticks aged the fixture's gas reading past its deadline
    fs.rmSync(path.join(w.dir, "HARD_KILL"));
    s.sup.tick();
    assert.deepEqual(s.of("BOT_HARD_KILL_LATCH_CLEARED").map((e) => e.by), ["HARD_KILL_FILE_DELETED"]);
    idle(s, 2);
    const normal = await waitFor(() => w.starts()[1], "the normal start after the owner deleted HARD_KILL");
    assert.equal(normal.reduceOnly, null);
  });

  // ---------------------------------------------------------------------------------------------------------------
  // Review round 4 (W69): the hard-kill latch is durable (HARD_KILL files) and only the owner deleting them clears it
  // ---------------------------------------------------------------------------------------------------------------

  /** A second supervisor on the same state (systemd Restart=on-failure, reboot, systemctl restart). */
  const restart = async (t, s, w) => {
    await s.sup.shutdown("simulated_supervisor_restart");
    return supervise(t, w);
  };

  test("review R4 B-R4-1A: a supervisor restart under GLOBAL_HALT after triggerGlobalHalt({ hardKill: true }) spawns nothing", async (t) => {
    const w = world(t);
    w.goodGas();
    const s = supervise(t, w);
    s.sup.start("run");
    await waitFor(() => w.starts()[0], "the normal start");
    s.sup.triggerGlobalHalt("SIGNER_COMPROMISE", { hardKill: true });
    await waitFor(() => !s.bot().alive(), "the bot hard-killed");
    const s2 = await restart(t, s, w);
    s2.sup.start("run");
    assert.notEqual(s2.sup.globalHardKilled, null, "the latch is restored from <stateRoot>/HARD_KILL");
    assert.equal(s2.of("GLOBAL_HARD_KILL_LATCH_RESTORED").length, 1);
    idle(s2);
    await sleep(150); // a respawned child would have reported by now
    assert.equal(w.starts().length, 1, "old code: the compromised signer was respawned (reduce-only, armed)");
    assert.equal(s2.of("BOT_REDUCE_ONLY_RESTART").length, 0);
    const refusals = s2.of("BOT_REDUCE_ONLY_REFUSED").map((e) => e.reason); // one shared event log across both supervisors
    assert.ok(refusals.length >= 1 && refusals.every((r) => r === "GLOBAL_HARD_KILL_LATCH"), JSON.stringify(refusals));
    // GLOBAL_HALT lifted after the restart: still nothing until HARD_KILL is deleted.
    fs.rmSync(path.join(w.stateRoot, "GLOBAL_HALT"));
    idle(s2);
    await sleep(100);
    assert.equal(w.starts().length, 1);
  });

  test("review R4 B-R4-1B: a supervisor restart after hardKillBot outside a halt spawns nothing (HARD_KILL + its HALT on disk)", async (t) => {
    const w = world(t);
    w.goodGas();
    const s = supervise(t, w);
    s.sup.start("run");
    await waitFor(() => w.starts()[0], "the normal start");
    s.sup.hardKillBot("meme_jito_bot", "SIGNER_COMPROMISE");
    await waitFor(() => !s.bot().alive(), "the bot hard-killed");
    const s2 = await restart(t, s, w);
    s2.sup.start("run");
    assert.notEqual(s2.bot().hardKilled, null);
    assert.equal(s2.of("BOT_HARD_KILL_LATCH_RESTORED").length, 1);
    idle(s2);
    await sleep(150);
    assert.equal(w.starts().length, 1, "old code: respawned despite the HARD_KILL HALT marker");
    // Deleting the HALT after the restart: still nothing.
    fs.rmSync(path.join(w.dir, "HALT"));
    idle(s2);
    await sleep(100);
    assert.equal(w.starts().length, 1);
    assert.equal(s2.bot().state, "BOT_HALTED");
  });

  test("review R4 B-R4-2A: lifting GLOBAL_HALT while the owner's bot HALT stays never clears hardKillBot's latch (no reduce-only respawn)", async (t) => {
    const w = world(t);
    w.goodGas();
    const s = supervise(t, w);
    s.sup.start("run");
    await waitFor(() => w.starts()[0], "the normal start");
    fs.writeFileSync(path.join(w.dir, "HALT"), "OWNER_HALT: compromised key\n");
    fs.writeFileSync(path.join(w.stateRoot, "GLOBAL_HALT"), "pause fleet\n");
    s.sup.tick();
    s.sup.hardKillBot("meme_jito_bot", "SIGNER_COMPROMISE");
    await waitFor(() => !s.bot().alive(), "the bot hard-killed");
    fs.rmSync(path.join(w.stateRoot, "GLOBAL_HALT"));
    idle(s);
    await sleep(150);
    assert.equal(w.starts().length, 1, "old code: maybeReduceOnlyRestart under the owner's HALT respawned it");
    assert.notEqual(s.bot().hardKilled, null);
    assert.equal(s.of("BOT_HARD_KILL_LATCH_CLEARED").length, 0);
    assert.equal(s.of("BOT_REDUCE_ONLY_RESTART").length, 0);
  });

  test("review R4 B-R4-2B: a failed HARD_KILL / HALT write keeps the latch, nothing spawns, and the write is retried every tick", async (t) => {
    const w = world(t);
    w.goodGas();
    const s = supervise(t, w);
    s.sup.start("run");
    await waitFor(() => w.starts()[0], "the normal start");
    let failing = true;
    let attempts = 0;
    const real = s.sup.writeHardKillFile.bind(s.sup);
    s.sup.writeHardKillFile = (file, text) => {
      attempts += 1;
      if (failing) throw Object.assign(new Error("no space"), { code: "ENOSPC" });
      return real(file, text);
    };
    s.sup.writeBotHalt = (bot) => s.sup.emit("BOT_HALT_WRITE_FAILED", { bot: bot.spec.id, error: "ENOSPC" });
    s.sup.hardKillBot("meme_jito_bot", "SIGNER_COMPROMISE");
    await waitFor(() => !s.bot().alive(), "the bot hard-killed");
    assert.equal(fs.existsSync(path.join(w.dir, "HARD_KILL")), false);
    assert.equal(fs.existsSync(path.join(w.dir, "HALT")), false);
    idle(s);
    await sleep(150);
    assert.equal(w.starts().length, 1, "old code: the missing HALT read as an owner deletion and a NORMAL armed bot started");
    assert.notEqual(s.bot().hardKilled, null);
    assert.equal(s.bot().hardKilled.writeFailed, true);
    assert.ok(attempts >= 10, `retried every tick (attempts ${attempts})`);
    assert.equal(s.of("HARD_KILL_FILE_WRITE_FAILED").length, 1, "one event per failure episode, not one per tick");
    // The disk frees up: the next tick lands the file; the latch holds until the owner deletes it.
    failing = false;
    s.sup.tick();
    assert.ok(fs.readFileSync(path.join(w.dir, "HARD_KILL"), "utf8").startsWith(fleet.HARD_KILL_LATCH_MARKER));
    assert.equal(s.bot().hardKilled.persisted, true);
    idle(s);
    await sleep(100);
    assert.equal(w.starts().length, 1);
  });

  test("review R4 B-R4-2B: an ENOSPC text write still lands an EMPTY HARD_KILL (O_CREAT|O_EXCL), which holds the latch across a restart", async (t) => {
    const w = world(t);
    w.goodGas();
    const s = supervise(t, w);
    s.sup.start("run");
    await waitFor(() => w.starts()[0], "the normal start");
    const file = path.join(w.dir, "HARD_KILL");
    t.mock.method(fs, "writeFileSync", function (target, ...rest) {
      if (typeof target === "number" || String(target).includes(".HARD_KILL.")) throw Object.assign(new Error("no space"), { code: "ENOSPC" });
      return fs.writeFileSync.mock.original.call(this, target, ...rest);
    });
    s.sup.hardKillBot("meme_jito_bot", "SIGNER_COMPROMISE");
    t.mock.restoreAll();
    await waitFor(() => !s.bot().alive(), "the bot hard-killed");
    assert.equal(fs.existsSync(file), true);
    assert.equal(fs.statSync(file).size, 0, "the empty fallback landed");
    assert.equal(s.bot().hardKilled.persisted, true);
    const s2 = await restart(t, s, w);
    s2.sup.start("run");
    idle(s2);
    await sleep(150);
    assert.equal(w.starts().length, 1);
    assert.notEqual(s2.bot().hardKilled, null);
  });

  test("review R4: the owner deleting HARD_KILL (after a restart) resumes normal behaviour; a probe error never clears it", async (t) => {
    const w = world(t);
    w.goodGas();
    const s = supervise(t, w);
    s.sup.start("run");
    await waitFor(() => w.starts()[0], "the normal start");
    s.sup.hardKillBot("meme_jito_bot", "SIGNER_COMPROMISE");
    await waitFor(() => !s.bot().alive(), "the bot hard-killed");
    const s2 = await restart(t, s, w);
    s2.sup.start("run");
    // An unreadable HARD_KILL (EACCES) is not a deletion.
    const file = path.join(w.dir, "HARD_KILL");
    const realProbe = s2.sup.probe;
    s2.sup.probe = (f) => (f === file ? { present: false, error: "EACCES" } : realProbe(f));
    fs.rmSync(path.join(w.dir, "HALT"));
    idle(s2);
    await sleep(100);
    assert.notEqual(s2.bot().hardKilled, null);
    assert.equal(w.starts().length, 1);
    s2.sup.probe = realProbe;
    fs.rmSync(file);
    s2.sup.tick();
    assert.equal(s2.bot().hardKilled, null);
    assert.deepEqual(s2.of("BOT_HARD_KILL_LATCH_CLEARED").map((e) => e.by), ["HARD_KILL_FILE_DELETED"]);
    idle(s2, 2);
    const normal = await waitFor(() => w.starts()[1], "the normal start after the owner deleted HARD_KILL");
    assert.equal(normal.reduceOnly, null);
    assert.equal(s2.bot().state, "RUNNING");
  });

  for (const hold of ["HALT", "GLOBAL_HALT"]) {
    test(`review R3 B-2: a reduce-only child crash-looping under ${hold} quarantines after maxCrashesInWindow starts and stays QUARANTINED`, async (t) => {
      const w = world(t, { behaviour: "crash" });
      if (hold === "HALT") fs.writeFileSync(path.join(w.dir, "HALT"), "owner halt\n");
      else fs.writeFileSync(path.join(w.stateRoot, "GLOBAL_HALT"), "global halt\n");
      w.goodGas();
      const s = supervise(t, w);
      s.sup.start("run");
      for (let k = 1; k <= 8 && s.bot().state !== "QUARANTINED"; k++) {
        await waitFor(() => s.of("BOT_REDUCE_ONLY_EXITED").length >= k && !s.bot().alive(), `reduce-only exit ${k}`);
        if (s.bot().state === "QUARANTINED") break;
        s.clock.now += 10_000; // past the reduce-only backoff (max 8 s), well inside the 300 s crash window
        s.sup.tick();
      }
      assert.equal(s.bot().state, "QUARANTINED");
      assert.equal(s.bot().totalStarts, 5, "the same crash loop quarantines under every hold");
      assert.equal(s.of("BOT_QUARANTINED").length, 1);
      idle(s);
      await sleep(100);
      assert.equal(s.bot().state, "QUARANTINED", "QUARANTINED is preserved while the hold stands");
      assert.equal(s.bot().totalStarts, 5);
    });
  }

  // ---------------------------------------------------------------------------------------------------------------
  // Review round 5 (W69): a hard-killed bot keeps its own HALT; HARD_KILL files are adopted, reported and alerted on
  // ---------------------------------------------------------------------------------------------------------------

  test("review R5 B-R5-1: hardKillBot during GLOBAL_HALT marks the bot's HALT; lifting GLOBAL_HALT keeps HALT + ENTRIES_OFF; deleting HARD_KILL alone restarts reduce-only", async (t) => {
    const w = world(t);
    w.goodGas();
    const s = supervise(t, w);
    s.sup.start("run");
    await waitFor(() => w.starts()[0], "the normal start");
    s.sup.triggerGlobalHalt("FLEET_PAUSE");
    assert.equal(s.bot().state, "DRAINING");
    assert.ok(fs.readFileSync(path.join(w.dir, "HALT"), "utf8").startsWith(fleet.HALT_MARKER), "the GLOBAL marker first");
    assert.equal(s.sup.hardKillBot("meme_jito_bot", "SIGNER_COMPROMISE"), true);
    assert.ok(fs.readFileSync(path.join(w.dir, "HALT"), "utf8").startsWith(fleet.HARD_KILL_HALT_MARKER), "old code: the GLOBAL marker stayed");
    assert.equal(s.of("BOT_HALT_MARKED_HARD_KILL").length, 1);
    await waitFor(() => !s.bot().alive(), "the hard-killed bot down");

    s.sup.releaseOwnHaltMarkers(); // a direct call releases nothing of a hard-killed bot
    fs.rmSync(path.join(w.stateRoot, "GLOBAL_HALT"));
    s.clock.now += 100;
    s.sup.tick();
    assert.equal(fs.existsSync(path.join(w.dir, "HALT")), true, "old code: lifting GLOBAL_HALT deleted the hard-killed bot's HALT");
    assert.equal(fs.existsSync(path.join(w.dir, "ENTRIES_OFF")), true, "old code: lifting GLOBAL_HALT deleted its ENTRIES_OFF");
    assert.ok(s.of("HALT_MARKER_RELEASE_HELD").length >= 1);
    assert.equal(s.of("HALT_MARKER_RELEASED").length, 0);
    const latch = s.sup.snapshot(s.clock.now).bots.meme_jito_bot.hard_kill_latch;
    assert.equal(latch.held_by, "HARD_KILL_HALT", "old code: held_by still said GLOBAL_HALT after it was lifted");

    // The owner deletes HARD_KILL only: the latch clears and the bot winds down reduce-only, never in normal mode.
    gasAt(w, s.clock.now);
    fs.rmSync(path.join(w.dir, "HARD_KILL"));
    idle(s, 2);
    const windDown = await waitFor(() => w.starts()[1], "the restart after the owner deleted HARD_KILL");
    assert.deepEqual([windDown.reduceOnly, windDown.memeEntriesOff, windDown.haltFile], ["1", "1", true], "old code: a normal armed start");
    assert.equal(s.of("BOT_REDUCE_ONLY_RESTART").length, 1);
  });

  test("review R5 B-R5-1: hardKillBot under GLOBAL_HALT keeps the owner's own HALT text as it is", async (t) => {
    const w = world(t);
    w.goodGas();
    const s = supervise(t, w);
    s.sup.start("run");
    await waitFor(() => w.starts()[0], "the normal start");
    fs.writeFileSync(path.join(w.dir, "HALT"), "OWNER_HALT\n");
    fs.writeFileSync(path.join(w.stateRoot, "GLOBAL_HALT"), "halt\n");
    s.sup.tick();
    s.sup.hardKillBot("meme_jito_bot", "SIGNER_COMPROMISE");
    assert.equal(fs.readFileSync(path.join(w.dir, "HALT"), "utf8"), "OWNER_HALT\n");
    assert.equal(s.bot().hardKilled.heldBy, "HALT");
    await waitFor(() => !s.bot().alive(), "the hard-killed bot down");
  });

  test("review R5 B-R5-2a: a bot HARD_KILL file created at runtime is adopted as the latch, shown in status, alerted on and fails /health", async (t) => {
    const w = world(t);
    w.goodGas();
    const s = supervise(t, w);
    s.sup.start("run");
    await waitFor(() => w.starts()[0], "the normal start");
    const healthy = fleet.buildHealthSnapshot(s.sup.snapshot(s.clock.now));
    assert.equal(healthy.hard_killed, false);
    assert.equal(s.sup.snapshot(s.clock.now).bots.meme_jito_bot.hard_kill_file.present, false);

    fs.writeFileSync(path.join(w.dir, "HARD_KILL"), "operator emergency hard kill\n");
    s.clock.now += 100;
    s.sup.tick();
    assert.notEqual(s.bot().hardKilled, null, "old code: the file was never adopted");
    assert.deepEqual(s.of("BOT_HARD_KILL_LATCH_ADOPTED").map((e) => e.bot), ["meme_jito_bot"]);
    await waitFor(() => !s.bot().alive(), "stopped by the runtime HARD_KILL");
    s.clock.now += 100;
    s.sup.tick();
    const snap = s.sup.snapshot(s.clock.now);
    const bot = snap.bots.meme_jito_bot;
    assert.equal(bot.state, "BOT_HALTED");
    assert.equal(bot.hard_kill_latch.reason, "HARD_KILL_FILE");
    assert.deepEqual([bot.hard_kill_file.present, bot.hard_kill_file.path.endsWith("HARD_KILL")], [true, true]);
    const alert = new Map(s.sup.alertConditions(s.clock.now)).get("HALTED:meme_jito_bot");
    assert.match(alert, /HARD_KILLED .*HARD_KILL file .*HARD_KILL is present/, `old code: "its HALT file is present": ${alert}`);
    const health = fleet.buildHealthSnapshot(snap);
    assert.deepEqual([health.ok, health.status, health.hard_killed, health.hard_killed_bots], [false, "HARD_KILLED", true, ["meme_jito_bot"]], "old code: 200 HEALTHY");
    assert.ok(health.degraded_reasons.includes("HARD_KILLED"));
    assert.ok(health.hard_kill_files.some((f) => f.endsWith("HARD_KILL")));
    assert.equal(health.bots.meme_jito_bot.hard_killed, true);
    // The HTTP endpoint follows ok: 503, naming the file.
    const server = await fleet.startMetricsServer({ supervisor: () => s.sup.snapshot(s.clock.now), host: "127.0.0.1", port: 0 });
    try {
      const res = await fetch(`http://127.0.0.1:${server.port}/health`);
      const body = await res.json();
      assert.deepEqual([res.status, body.status], [503, "HARD_KILLED"]);
    } finally {
      await server.close();
    }

    // The owner deletes it: the adopted latch clears and (no HALT was written for an owner's file) the bot starts normally.
    gasAt(w, s.clock.now);
    fs.rmSync(path.join(w.dir, "HARD_KILL"));
    s.sup.tick();
    assert.equal(s.bot().hardKilled, null);
    idle(s, 2);
    const normal = await waitFor(() => w.starts()[1], "the start after the owner deleted HARD_KILL");
    assert.equal(normal.reduceOnly, null);
    assert.equal(fleet.buildHealthSnapshot(s.sup.snapshot(s.clock.now)).hard_killed, false);
  });

  test("review R5 B-R5-2b: a fleet HARD_KILL (stale at start or created at runtime) is reported, alerted on and fails /health", async (t) => {
    const w = world(t);
    w.goodGas();
    fs.writeFileSync(path.join(w.stateRoot, "HARD_KILL"), `${fleet.HARD_KILL_LATCH_MARKER} 2026-12-01T00:00:00Z reason=OLD_INCIDENT\n`);
    const s = supervise(t, w);
    s.sup.start("run");
    idle(s, 3);
    const snap = s.sup.snapshot(s.clock.now);
    assert.equal(snap.bots.meme_jito_bot.state, "BOT_HALTED");
    assert.equal(snap.global_halt.hard_kill_file.present, true);
    const alerts = new Map(s.sup.alertConditions(s.clock.now));
    assert.match(alerts.get("HALTED:meme_jito_bot"), /HARD_KILLED \(the fleet HARD_KILL file .*HARD_KILL is present/, "old code: blamed the HALT file");
    assert.match(alerts.get("GLOBAL_HARD_KILL"), /fleet HARD_KILLED/);
    const health = fleet.buildHealthSnapshot(snap);
    assert.deepEqual([health.ok, health.status, health.global_hard_killed], [false, "HARD_KILLED", true], "old code: 200 HEALTHY with 0 running");
    assert.equal(w.starts().length, 0);

    // Deleted, then dropped again at runtime: adopted on the next tick.
    fs.rmSync(path.join(w.stateRoot, "HARD_KILL"));
    s.sup.tick();
    assert.equal(s.sup.globalHardKilled, null);
    fs.writeFileSync(path.join(w.stateRoot, "HARD_KILL"), "owner\n");
    s.sup.tick();
    assert.notEqual(s.sup.globalHardKilled, null, "old code: a runtime fleet HARD_KILL was never adopted");
    assert.equal(s.of("GLOBAL_HARD_KILL_LATCH_ADOPTED").length, 1);
    assert.equal(fleet.buildHealthSnapshot(s.sup.snapshot(s.clock.now)).status, "HARD_KILLED");
  });

  test("the fleet table opts meme_jito_bot in, with its own entries-off switch, and no other bot", () => {
    const cfg = fleet.resolveConfig({ root: os.tmpdir() });
    const opted = Object.values(cfg.bots).filter((b) => b.reduceOnlyRestart).map((b) => [b.id, { ...b.reduceOnlyEnv }]);
    assert.deepEqual(opted, [["meme_jito_bot", { MEME_JITO_ENTRIES_OFF: "1" }]]);
  });
});

