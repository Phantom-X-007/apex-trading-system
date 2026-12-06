/**
 * W65 (Lane B): follow-ups from the #645 review of the fleet supervisor's armed-signer collision check.
 *
 *   node --test tests/node/w65_supervisor_bot_dotenv.test.mjs
 *
 * P2-1: four bots fill unset variables from a .env of their own at start (evm_hidden_edges_bot, oracle_rebase_bot,
 *   stablecoin_depeg_bot via loadEnvFile; mev_bot / mev_bot_v3 via dotenv on mev_bot/.env). A key, executor or chain list set
 *   only there was invisible to the check. It now reads what the file would add, by the bot's own rules, and names it.
 * P2-2: the same raw <PREFIX>_PRIVATE_KEY value under two bots' names is one key (salted digest in memory, never logged).
 * P3: executor fallback is the bots' `own || shared` (then trim); the future-skew allowance is min(15 s, half the stale
 *   limit); a handed-back .recovery names the field that did not match.
 *
 * Fixture values are placeholders (never key material); no key file is ever created with a key or read; no network.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { after, describe, it } from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";

import * as fleet from "../../deploy/fleet_supervisor.mjs";
import { loadEnvFile as hiddenEdgesLoadEnv } from "../../evm_hidden_edges_bot/rpc_and_safety.mjs";
import { loadEnvFile as oracleRebaseLoadEnv } from "../../oracle_rebase_bot/rpc_safety.mjs";
import { loadEnvFile as depegLoadEnv } from "../../stablecoin_depeg_bot/rpc_safety.mjs";
import { loadEvmLiveConfig } from "../../keepers_evm/evm_live_signer.mjs";
import { keeperLiveSpec } from "../../keepers_evm/keeper_live_plans.mjs";
import { hiddenEdgesLiveSpec } from "../../evm_hidden_edges_bot/hidden_edges_live_plans.mjs";
import { univ4FluidLiveSpec } from "../../univ4_fluid_bot/univ4_fluid_live_plans.mjs";
import { oracleRebaseLiveSpec } from "../../oracle_rebase_bot/oracle_rebase_live_plans.mjs";
import { depegLiveSpec } from "../../stablecoin_depeg_bot/depeg_live_plans.mjs";

const REPO = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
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
  for (const d of tmpDirs) fs.rmSync(d, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
});

const test = (name, fn) => it(name, { timeout: 60_000 }, fn);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
function mkTmp() {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), "apex-w65-dotenv-"));
  tmpDirs.push(d);
  return d;
}
function cleanEnv(extra = {}) {
  const env = {};
  for (const [k, v] of Object.entries(process.env)) if (!/ARMED$/i.test(k) && !k.startsWith("APEX_FLEET_") && !/_KEY|EXECUTOR|CHAIN_ID|DOTENV/i.test(k)) env[k] = v;
  return { ...env, ...extra };
}
const FAST = {
  tickMs: 20, gracefulStopMs: 1500, crashWindowMs: 3_600_000, maxCrashesInWindow: 100, backoffBaseMs: 40, backoffMaxMs: 160,
  stableRunMs: 600_000, heartbeatStaleMs: 600_000, heartbeatGraceMs: 300, statusIntervalMs: 50, eventsMaxBytes: 1024 * 1024, eventsKeep: 3, onceTimeoutMs: 20_000,
};
const readEvents = (cfg) => (fs.existsSync(cfg.paths.events) ? fs.readFileSync(cfg.paths.events, "utf8").split("\n").filter(Boolean).map((l) => JSON.parse(l)) : []);
const childScript = (skewMs = 0) => `
const fs = require("fs"), path = require("path");
fs.writeFileSync(process.argv[1], "spawned");
const dir = process.env.APEX_FLEET_STATE_DIR; fs.mkdirSync(dir, { recursive: true });
const beat = () => fs.writeFileSync(path.join(dir, "keeper_status.json"), JSON.stringify({ heartbeat_ms: Date.now() + ${skewMs} }));
beat(); setInterval(() => { beat(); if (fs.existsSync(path.join(dir, "HALT"))) process.exit(3); }, 30);`;

const EVM_BOTS = {
  keepers_evm: { prefix: "KEEPER", armed: "KEEPER_LIVE_ARMED", spec: keeperLiveSpec },
  evm_hidden_edges_bot: { prefix: "HIDDEN_EDGES", armed: "HIDDEN_EDGES_LIVE_ARMED", spec: hiddenEdgesLiveSpec },
  univ4_fluid_bot: { prefix: "UNIV4_FLUID", armed: "UNIV4_FLUID_LIVE_ARMED", spec: univ4FluidLiveSpec },
  oracle_rebase_bot: { prefix: "ORACLE_REBASE", armed: "ORACLE_REBASE_LIVE_ARMED", spec: oracleRebaseLiveSpec },
  stablecoin_depeg_bot: { prefix: "STABLE_DEPEG", armed: "STABLE_DEPEG_LIVE_ARMED", spec: depegLiveSpec },
};
const ADDR_A = "0x" + "1a".repeat(20);
const ADDR_B = "0x" + "2b".repeat(20);
const ADDR_C = "0x" + "3c".repeat(20);
const RAW_A = "c0ffee".repeat(10) + "abcd"; // 64 hex placeholder, not a key
const RAW_B = "beef00".repeat(10) + "abcd";

function evmFleet(root, ids, { allowLive = true } = {}) {
  const markers = {};
  const table = ids.map((id) => {
    markers[id] = path.join(root, `${id}.spawned`);
    return { id, label: id, command: process.execPath, args: ["-e", childScript(), markers[id]], statusFile: "keeper_status.json", liveArmedKey: EVM_BOTS[id].armed };
  });
  const cfg = fleet.resolveConfig({ root, fleet: table, tunables: FAST, bots: Object.fromEntries(ids.map((id) => [id, { allowLive }])) });
  return { cfg, markers };
}
/** Every bot armed with its OWN key file and OWN executor in the operator environment (no collision there). */
function ownEnv(root, ids, extra = {}) {
  const env = { APEX_FLEET_LIVE_ARMED: "1", APEX_FLEET_HOST_ID: "w65-dotenv-host" };
  for (const [i, id] of ids.entries()) {
    const P = EVM_BOTS[id].prefix;
    env[EVM_BOTS[id].armed] = "1";
    env[`${P}_PRIVATE_KEY_FILE`] = path.join(root, "keys", `${id}.key`);
    env[`${P}_EXECUTOR_V3_ADDRESS_1`] = "0x" + String(i + 4).repeat(40);
  }
  return cleanEnv({ ...env, ...extra });
}
const writeDotenv = (root, rel, lines) => {
  fs.mkdirSync(path.dirname(path.join(root, rel)), { recursive: true });
  fs.writeFileSync(path.join(root, rel), lines.join("\n") + "\n");
};
function makeSup(ctx, cfg, env) {
  const s = new fleet.FleetSupervisor({ cfg, env, lock: true });
  supervisors.push(s);
  ctx.after(async () => {
    await s.shutdown("test_cleanup");
    s.killAllNow();
  });
  return s;
}
const spawned = (markers) => Object.keys(markers).filter((id) => fs.existsSync(markers[id]));

// ===============================================================================================================
describe("P2-1: the bots' own .env is mirrored by their own parsing rules", () => {
  const FIXTURE = [
    "# comment",
    "HIDDEN_EDGES_EXECUTOR_V3_ADDRESS_1=0xfirst",
    "HIDDEN_EDGES_EXECUTOR_V3_ADDRESS_1=0xsecond",
    'QUOTED="  spaced value  "',
    "SINGLE='single'",
    "   PADDED_KEY   =   padded   ",
    "lower_case=ignored-by-line",
    "export EXPORTED=dotenv-only",
    "INLINE=value # comment",
    "EMPTY=",
    "=novalue",
    "NOEQUALS",
    "WIN_CRLF=crlf\r",
    'ESCAPED="a\\nb"',
  ].join("\n");

  test("line syntax == loadEnvFile of evm_hidden_edges_bot, oracle_rebase_bot and stablecoin_depeg_bot (first one wins)", () => {
    const dir = mkTmp();
    const file = path.join(dir, ".env");
    fs.writeFileSync(file, FIXTURE);
    const mine = Object.fromEntries(fleet.parseEnvText(FIXTURE, "line"));
    assert.equal(mine.HIDDEN_EDGES_EXECUTOR_V3_ADDRESS_1, "0xfirst");
    for (const load of [hiddenEdgesLoadEnv, oracleRebaseLoadEnv, depegLoadEnv]) {
      const env = {};
      assert.equal(load(file, env), true);
      assert.deepEqual(mine, env);
    }
  });

  test("dotenv syntax == dotenv.parse of mev_bot's dependency (last one wins)", async (ctx) => {
    const ethers = process.env.APEX_ETHERS_MODULE;
    const candidates = [process.env.APEX_DOTENV_MODULE, path.join(REPO, "mev_bot", "node_modules", "dotenv", "lib", "main.js"),
      ethers ? path.resolve(path.dirname(ethers), "..", "..", "dotenv", "lib", "main.js") : null].filter(Boolean);
    const found = candidates.find((p) => fs.existsSync(p));
    if (!found) return ctx.skip("mev_bot/node_modules/dotenv not installed (set APEX_DOTENV_MODULE)");
    const dotenv = (await import(pathToFileURL(found).href)).default;
    const mine = Object.fromEntries(fleet.parseEnvText(FIXTURE, "dotenv"));
    assert.equal(mine.HIDDEN_EDGES_EXECUTOR_V3_ADDRESS_1, "0xsecond");
    assert.deepEqual(mine, { ...dotenv.parse(FIXTURE) });
  });

  test("the table names every bot whose entry loads a .env, and only those", () => {
    const entries = Object.fromEntries([...fleet.FLEET, ...fleet.V3_EXTENDED_FLEET].map((b) => [b.id, b.entry]));
    const loadsDotenv = (rel) => {
      const src = fs.readFileSync(path.join(REPO, rel), "utf8");
      return /loadEnvFile\(path\.join\(MODULE_DIR, "\.env"\)/.test(src) || /path\.join\((?:KIT_DIR|__dirname), "\.env"\)[\s\S]{0,200}dotenv/.test(src);
    };
    for (const id of [...Object.keys(fleet.SIGNER_SOURCES), "mev_bot", "mev_bot_v3"]) {
      assert.equal(Object.hasOwn(fleet.BOT_DOTENV, id), loadsDotenv(entries[id]), `${id} (${entries[id]})`);
      if (Object.hasOwn(fleet.BOT_DOTENV, id)) {
        const dir = path.dirname(entries[id]).split(path.sep).join("/").replace(/\/v3$/, "");
        assert.equal(fleet.BOT_DOTENV[id].file, `${dir}/.env`, id);
      }
    }
  });
});

describe("P2-1 / P2-2: a key, executor or chain list in a bot's own .env counts toward the collision check", () => {
  test("an executor set only in evm_hidden_edges_bot/.env refuses the armed start, naming the bot, variable and file", async (ctx) => {
    const root = mkTmp();
    const ids = ["evm_hidden_edges_bot", "oracle_rebase_bot"];
    const { cfg, markers } = evmFleet(root, ids);
    const env = ownEnv(root, ids, { ORACLE_REBASE_EXECUTOR_V3_ADDRESS_1: ADDR_A });
    delete env.HIDDEN_EDGES_EXECUTOR_V3_ADDRESS_1;
    writeDotenv(root, "evm_hidden_edges_bot/.env", [`HIDDEN_EDGES_EXECUTOR_V3_ADDRESS_1=${ADDR_A.toUpperCase().replace("0X", "0x")}`, "HIDDEN_EDGES_RPC_URLS=https://example.invalid"]);
    assert.deepEqual(fleet.armedSignerCollisions(cfg, env).map((h) => [h.kind, h.chainId, h.via.join(" + ")]),
      [["EXECUTOR", 1, "HIDDEN_EDGES_EXECUTOR_V3_ADDRESS_1 in evm_hidden_edges_bot/.env + ORACLE_REBASE_EXECUTOR_V3_ADDRESS_1"]]);
    assert.throws(() => makeSup(ctx, cfg, env).start(),
      (e) => e instanceof fleet.ConfigError && /SIGNER_COLLISION: evm_hidden_edges_bot \(HIDDEN_EDGES_EXECUTOR_V3_ADDRESS_1 in evm_hidden_edges_bot\/\.env\)/.test(e.message));
    await sleep(150);
    assert.deepEqual(spawned(markers), []);
    // a variable the child environment already has (even empty) wins over the file, exactly as in the bot
    assert.deepEqual(fleet.armedSignerCollisions(cfg, { ...env, HIDDEN_EDGES_EXECUTOR_V3_ADDRESS_1: ADDR_B }), []);
  });

  test("a key-file path or chain list in a .env: same file is one key; a disjoint chain list there clears it; no key file is read", () => {
    const root = mkTmp();
    const ids = ["oracle_rebase_bot", "stablecoin_depeg_bot"];
    const { cfg } = evmFleet(root, ids);
    const env = ownEnv(root, ids);
    delete env.STABLE_DEPEG_PRIVATE_KEY_FILE;
    writeDotenv(root, "stablecoin_depeg_bot/.env", [`STABLE_DEPEG_PRIVATE_KEY_FILE=${env.ORACLE_REBASE_PRIVATE_KEY_FILE}`]);
    const touched = [];
    const orig = { openSync: fs.openSync, readFileSync: fs.readFileSync };
    fs.openSync = (p, ...a) => (touched.push(String(p)), orig.openSync.call(fs, p, ...a));
    fs.readFileSync = (p, ...a) => (touched.push(String(p)), orig.readFileSync.call(fs, p, ...a));
    let hits;
    try {
      hits = fleet.armedSignerCollisions(cfg, env);
    } finally {
      Object.assign(fs, orig);
    }
    assert.deepEqual(hits.map((h) => [h.kind, h.chainId, h.via.join(" + ")]), [["KEY", 1, "ORACLE_REBASE_PRIVATE_KEY_FILE + STABLE_DEPEG_PRIVATE_KEY_FILE in stablecoin_depeg_bot/.env"]]);
    assert.deepEqual(touched.filter((p) => p.endsWith(".key")), [], "key files are identified by path, never opened");
    writeDotenv(root, "oracle_rebase_bot/.env", ["ORACLE_REBASE_LIVE_CHAIN_IDS=42161"]);
    assert.deepEqual(fleet.armedSignerCollisions(cfg, env), [], "the oracle bot's own .env moves it to chain 42161");
  });

  test("P2-2: one raw key value under two bots' names (env or .env, with or without 0x) is one key; the value is never echoed", (ctx) => {
    const root = mkTmp();
    const ids = ["evm_hidden_edges_bot", "stablecoin_depeg_bot"];
    const { cfg } = evmFleet(root, ids);
    const env = ownEnv(root, ids, { HIDDEN_EDGES_PRIVATE_KEY: RAW_A });
    delete env.HIDDEN_EDGES_PRIVATE_KEY_FILE;
    delete env.STABLE_DEPEG_PRIVATE_KEY_FILE;
    writeDotenv(root, "stablecoin_depeg_bot/.env", [`STABLE_DEPEG_PRIVATE_KEY="0x${RAW_A.toUpperCase()}"`]);
    const hits = fleet.armedSignerCollisions(cfg, env);
    assert.deepEqual(hits.map((h) => [h.kind, h.chainId, h.via.join(" + ")]), [["KEY", 1, "HIDDEN_EDGES_PRIVATE_KEY + STABLE_DEPEG_PRIVATE_KEY in stablecoin_depeg_bot/.env"]]);
    let msg = "";
    try {
      makeSup(ctx, cfg, env).start();
    } catch (e) {
      msg = `${e.message}\n${JSON.stringify(hits)}`;
    }
    assert.match(msg, /same key on chain 1/);
    assert.ok(!msg.toLowerCase().includes(RAW_A.slice(0, 16)), "no key material in the refusal");
    // both raw in the operator environment
    fs.rmSync(path.join(root, "stablecoin_depeg_bot", ".env"));
    assert.equal(fleet.armedSignerCollisions(cfg, { ...env, STABLE_DEPEG_PRIVATE_KEY: ` ${RAW_A} ` }).length, 1);
    assert.deepEqual(fleet.armedSignerCollisions(cfg, { ...env, STABLE_DEPEG_PRIVATE_KEY: RAW_B }), [], "different keys");
  });

  test("mev_bot/.env (dotenv syntax) feeds the v3 keeper's APEX_EXECUTOR_ADDRESS on chain 999", () => {
    const root = mkTmp();
    const table = [
      { id: "mev_bot_v3", label: "v3", command: process.execPath, args: ["-e", ""], liveArmedKey: "APEX_MEV_V3_LIVE_ARMED", requiredArmedKeys: ["APEX_MEV_V3_LIVE_ARMED", "APEX_MEV_LIVE_ARMED"], statusFile: null },
      { id: "stablecoin_depeg_bot", label: "depeg", command: process.execPath, args: ["-e", ""], liveArmedKey: "STABLE_DEPEG_LIVE_ARMED", statusFile: null },
    ];
    const cfg = fleet.resolveConfig({ root, fleet: table, tunables: FAST, bots: { mev_bot_v3: { allowLive: true }, stablecoin_depeg_bot: { allowLive: true } } });
    const env = cleanEnv({ APEX_FLEET_LIVE_ARMED: "1", APEX_MEV_V3_LIVE_ARMED: "1", APEX_MEV_LIVE_ARMED: "1", STABLE_DEPEG_LIVE_ARMED: "1",
      STABLE_DEPEG_LIVE_CHAIN_IDS: "999", STABLE_DEPEG_EXECUTOR_V3_ADDRESS_999: ADDR_C });
    assert.deepEqual(fleet.armedSignerCollisions(cfg, env), [], "no executor for the v3 keeper without its .env");
    writeDotenv(root, "mev_bot/.env", ["APEX_EXECUTOR_ADDRESS=0xdead", `export APEX_EXECUTOR_ADDRESS="${ADDR_C}" # last one wins`]);
    assert.deepEqual(fleet.armedSignerCollisions(cfg, env).map((h) => [h.kind, h.chainId, h.via.join(" + ")]),
      [["EXECUTOR", 999, "APEX_EXECUTOR_ADDRESS in mev_bot/.env + STABLE_DEPEG_EXECUTOR_V3_ADDRESS_999"]]);
  });

  test("a disarmed fleet never reads a bot's .env; an unreadable one refuses an armed start naming the bot and file", (ctx) => {
    const root = mkTmp();
    const ids = ["oracle_rebase_bot", "univ4_fluid_bot"];
    const { cfg, markers } = evmFleet(root, ids);
    fs.mkdirSync(path.join(root, "oracle_rebase_bot", ".env"), { recursive: true }); // EISDIR: the bot's loadEnvFile throws too
    const reads = [];
    const orig = fs.readFileSync;
    fs.readFileSync = (p, ...a) => (reads.push(String(p)), orig.call(fs, p, ...a));
    try {
      assert.deepEqual(fleet.armedSignerCollisions(cfg, ownEnv(root, ids, { APEX_FLEET_LIVE_ARMED: "0" })), []);
    } finally {
      fs.readFileSync = orig;
    }
    assert.deepEqual(reads.filter((p) => p.endsWith(".env")), []);
    assert.throws(() => makeSup(ctx, cfg, ownEnv(root, ids)).start(),
      (e) => e instanceof fleet.ConfigError && /SIGNER_ENV_UNREADABLE: oracle_rebase_bot loads oracle_rebase_bot\/\.env/.test(e.message) && /nothing was started/.test(e.message));
    assert.deepEqual(spawned(markers), []);
  });
});

// ===============================================================================================================
describe("P3: executor fallback parity, per-bot skew allowance, named recovery mismatch", () => {
  test("a whitespace-only own executor is no fallback to the shared one, exactly like loadEvmLiveConfig", () => {
    for (const [id, { prefix: P, spec }] of Object.entries(EVM_BOTS)) {
      for (const raw of [{ [`${P}_EXECUTOR_V3_ADDRESS_1`]: "   ", APEX_EXECUTOR_V3_ADDRESS_1: ADDR_A }, { [`${P}_EXECUTOR_V3_ADDRESS_1`]: "", APEX_EXECUTOR_V3_ADDRESS_1: ADDR_A }]) {
        const env = { ...raw, [spec(raw).armedKey]: "1", [`${P}_PRIVATE_KEY_FILE`]: "/k/x" };
        const real = loadEvmLiveConfig(env, spec(env)).config.chains.get(1).executorV3;
        const mine = fleet.resolveSignerSources(id, env).chains.find((c) => c.chainId === 1);
        assert.equal(mine.executor, real, `${id} ${JSON.stringify(raw)}`);
      }
      const ws = fleet.resolveSignerSources(id, { [`${P}_EXECUTOR_V3_ADDRESS_1`]: "  ", APEX_EXECUTOR_V3_ADDRESS_1: ADDR_A }).chains.find((c) => c.chainId === 1);
      assert.deepEqual([ws.executor, ws.executorVia], [null, `${P}_EXECUTOR_V3_ADDRESS_1`], id);
    }
  });

  test("heartbeatFutureToleranceMs = min(15 s, half the stale limit)", () => {
    assert.equal(fleet.heartbeatFutureToleranceMs(120_000), 15_000);
    assert.equal(fleet.heartbeatFutureToleranceMs(30_000), 15_000);
    assert.equal(fleet.heartbeatFutureToleranceMs(20_000), 10_000);
    assert.equal(fleet.heartbeatFutureToleranceMs(400), 200);
    assert.equal(fleet.heartbeatFutureToleranceMs(Number.NaN), 0, "fails closed");
  });

  test("a bot with a 2 s stale limit stamping 5 s ahead is FUTURE_DATED: the deadman stops it", async (ctx) => {
    const root = mkTmp();
    const cfg = fleet.resolveConfig({ root, fleet: [{ id: "univ4_fluid_bot", label: "u", command: process.execPath, args: ["-e", childScript(5_000), path.join(root, "m")], statusFile: "keeper_status.json", liveArmedKey: "UNIV4_FLUID_LIVE_ARMED" }],
      tunables: { ...FAST, heartbeatGraceMs: 100, heartbeatStaleMs: 2_000 } });
    const s = makeSup(ctx, cfg, cleanEnv({ APEX_FLEET_HOST_ID: "w65-dotenv-host" }));
    s.start();
    const deadline = Date.now() + 8_000;
    while (Date.now() < deadline && !readEvents(cfg).some((e) => e.type === "DEADMAN_STALE")) await sleep(50);
    const stale = readEvents(cfg).filter((e) => e.type === "DEADMAN_STALE");
    assert.ok(stale.length >= 1 && stale[0].reason === "FUTURE_DATED", JSON.stringify(stale));
    await s.shutdown();
  });

  const STALE = fleet.RECOVERY_STALE_MS + 30_000;
  function staleRecovery(ctx, owner) {
    const root = mkTmp();
    const cfg = fleet.resolveConfig({ root, fleet: [{ id: "alpha", label: "a", command: process.execPath, args: ["-e", ""], liveArmedKey: "ALPHA_LIVE_ARMED" }], tunables: FAST });
    const s = makeSup(ctx, cfg, cleanEnv({ APEX_FLEET_HOST_ID: "w65-dotenv-host" }));
    const rec = cfg.paths.lock + ".recovery";
    fs.mkdirSync(rec, { recursive: true });
    if (owner) fs.writeFileSync(path.join(rec, "owner.json"), JSON.stringify(owner));
    const when = (Date.now() - STALE) / 1000;
    fs.utimesSync(rec, when, when);
    return { s, rec };
  }

  test("enterRecovery's refusal names the field that handed the folder back (nonce / mtime / inode)", (ctx) => {
    const { s, rec } = staleRecovery(ctx, { pid: process.pid, boot_id: "another-boot", nonce: "old-nonce" });
    const judged = s.staleRecovery(rec);
    assert.ok(judged);
    for (const [field, skewed] of [["nonce", { ...judged, nonce: "someone-else" }], ["mtime", { ...judged, mtimeMs: judged.mtimeMs - 1000 }], ["inode", { ...judged, ino: judged.ino + 1n }]]) {
      s.staleRecovery = () => skewed;
      assert.throws(() => s.enterRecovery(rec), (e) => e instanceof fleet.LockError && new RegExp(`handed back .*its ${field} did not match`).test(e.message), field);
      assert.equal(s.recoveryMismatch, field);
      assert.ok(fs.existsSync(path.join(rec, "owner.json")), `${field}: handed back intact`);
    }
  });

  test("P2-3: the host-id drop-in names the lease file to delete once, after the old supervisor is stopped", () => {
    const dropIn = fs.readFileSync(path.join(REPO, "deploy", "systemd", "apex-mev-fleet.service.d", "host-id.conf.example"), "utf8");
    const lease = path.basename(fleet.resolveConfig({ root: mkTmp() }).paths.ownerLease);
    assert.match(dropIn, new RegExp(`systemctl stop apex-mev-fleet\\.service\\n#\\s+sudo -u apex-mev rm /home/apex/apex-trading-system/state/paper/${lease.replace(".", "\\.")}`));
    assert.ok(!dropIn.includes("\r"));
  });

  test("a folder another start already renamed is reported as such, not as a mismatch", (ctx) => {
    const { s, rec } = staleRecovery(ctx, null);
    const judged = s.staleRecovery(rec);
    s.staleRecovery = () => {
      fs.rmSync(rec, { recursive: true, force: true });
      return judged;
    };
    const orig = fs.mkdirSync;
    let first = true;
    fs.mkdirSync = (p, ...a) => {
      if (first && p === rec) {
        first = false;
        throw Object.assign(new Error("exists"), { code: "EEXIST" });
      }
      return orig.call(fs, p, ...a);
    };
    try {
      assert.throws(() => s.enterRecovery(rec), (e) => /another start is clearing .*renamed the folder first/.test(e.message) && !/did not match/.test(e.message));
    } finally {
      fs.mkdirSync = orig;
    }
    assert.equal(s.recoveryMismatch, null);
  });
});
