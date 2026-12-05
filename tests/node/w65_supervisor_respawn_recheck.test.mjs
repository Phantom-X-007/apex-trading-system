/**
 * W65 (Lane B): follow-ups from the one review of #648 (fleet supervisor armed-signer collision check).
 *
 *   node --test tests/node/w65_supervisor_respawn_recheck.test.mjs
 *
 * P2-2: the check ran only at supervisor start, but the bots re-read their own .env on every respawn. An ARMED bot's spawn
 *   now re-runs it; a hit holds the bot in REFUSED_SIGNER_COLLISION (event + alert) without touching any running bot, and
 *   HALT / GLOBAL_HALT / shutdown still act on it.
 * P3: DOTENV_KEY reaching a HyperEVM keeper refuses (dotenv's .env.vault is not mirrored); mev_bot/.env is not read when
 *   APEX_EXECUTOR_ADDRESS is already set; the future-skew allowance has a 2 x tickMs floor.
 *
 * Fixture values are placeholders (never key material); no key file exists or is read; no network.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { after, describe, it } from "node:test";

import * as fleet from "../../deploy/fleet_supervisor.mjs";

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
async function until(pred, ms = 10_000) {
  const end = Date.now() + ms;
  while (!pred()) {
    if (Date.now() > end) throw new Error("timed out waiting");
    await sleep(20);
  }
}
function mkTmp() {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), "apex-w65-respawn-"));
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
// appends one line per start to its marker; exits 1 while <marker>.crash exists, 3 on its HALT
const childScript = `
const fs = require("fs"), path = require("path");
const marker = process.argv[1];
fs.appendFileSync(marker, "start\\n");
const dir = process.env.APEX_FLEET_STATE_DIR; fs.mkdirSync(dir, { recursive: true });
const beat = () => fs.writeFileSync(path.join(dir, "keeper_status.json"), JSON.stringify({ heartbeat_ms: Date.now() }));
beat(); setInterval(() => { beat(); if (fs.existsSync(marker + ".crash")) process.exit(1); if (fs.existsSync(path.join(dir, "HALT"))) process.exit(3); }, 30);`;

const ADDR_A = "0x" + "1a".repeat(20);
const ADDR_B = "0x" + "2b".repeat(20);
const ADDR_C = "0x" + "3c".repeat(20);
const IDS = ["evm_hidden_edges_bot", "oracle_rebase_bot"];
const ARMED = { evm_hidden_edges_bot: "HIDDEN_EDGES_LIVE_ARMED", oracle_rebase_bot: "ORACLE_REBASE_LIVE_ARMED" };

/** Two armed EVM bots, distinct keys and executors; evm_hidden_edges_bot's executor comes ONLY from its own .env. */
function armedFleet() {
  const root = mkTmp();
  const markers = Object.fromEntries(IDS.map((id) => [id, path.join(root, `${id}.starts`)]));
  const table = IDS.map((id) => ({ id, label: id, command: process.execPath, args: ["-e", childScript, markers[id]], statusFile: "keeper_status.json", liveArmedKey: ARMED[id] }));
  const cfg = fleet.resolveConfig({ root, fleet: table, tunables: FAST, bots: Object.fromEntries(IDS.map((id) => [id, { allowLive: true }])) });
  const env = cleanEnv({
    APEX_FLEET_LIVE_ARMED: "1", APEX_FLEET_HOST_ID: "w65-respawn-host", HIDDEN_EDGES_LIVE_ARMED: "1", ORACLE_REBASE_LIVE_ARMED: "1",
    HIDDEN_EDGES_PRIVATE_KEY_FILE: path.join(root, "keys", "a.key"), ORACLE_REBASE_PRIVATE_KEY_FILE: path.join(root, "keys", "b.key"),
    ORACLE_REBASE_EXECUTOR_V3_ADDRESS_1: ADDR_A,
  });
  const dotenv = (executor) => {
    fs.mkdirSync(path.join(root, "evm_hidden_edges_bot"), { recursive: true });
    fs.writeFileSync(path.join(root, "evm_hidden_edges_bot", ".env"), `HIDDEN_EDGES_EXECUTOR_V3_ADDRESS_1=${executor}\n`);
  };
  dotenv(ADDR_B);
  return { root, cfg, env, markers, dotenv };
}
function makeSup(ctx, cfg, env) {
  // armed bots need a fresh base-unit gas reading above the floor, or the watchdog halts them before any spawn
  const gas = { nativeBalanceBase: "10000000000000000000", get observedAtMs() { return Date.now() - 5_000; } };
  const s = new fleet.FleetSupervisor({ cfg, env, lock: true, gasBalances: Object.fromEntries(IDS.map((id) => [id, gas])) });
  supervisors.push(s);
  ctx.after(async () => {
    await s.shutdown("test_cleanup");
    s.killAllNow();
  });
  return s;
}
const starts = (marker) => (fs.existsSync(marker) ? fs.readFileSync(marker, "utf8").split("\n").filter(Boolean).length : 0);
const H = "evm_hidden_edges_bot";
const O = "oracle_rebase_bot";

/** Start both, then edit evm_hidden_edges_bot/.env onto oracle_rebase_bot's executor and crash it: its respawn is refused. */
async function refusedRespawn(ctx) {
  const f = armedFleet();
  const s = makeSup(ctx, f.cfg, f.env).start();
  await until(() => starts(f.markers[H]) === 1 && starts(f.markers[O]) === 1 && s.bots.get(H).state === "RUNNING" && s.bots.get(O).state === "RUNNING");
  const otherPid = s.bots.get(O).pid;
  f.dotenv(ADDR_A.toUpperCase().replace("0X", "0x")); // edited while the armed fleet runs
  fs.writeFileSync(f.markers[H] + ".crash", "");
  await until(() => s.bots.get(H).state === "REFUSED_SIGNER_COLLISION");
  fs.rmSync(f.markers[H] + ".crash");
  return { ...f, s, otherPid };
}

// ===============================================================================================================
describe("P2-2: an armed bot's respawn re-runs the signer collision check", () => {
  test("a .env edited onto another armed bot's executor refuses the respawn, never touches the running bot, and clears when fixed", async (ctx) => {
    const { s, cfg, markers, otherPid, dotenv } = await refusedRespawn(ctx);
    await sleep(300); // several re-checks (backoffBaseMs 40)
    const bot = s.bots.get(H);
    assert.equal(bot.state, "REFUSED_SIGNER_COLLISION");
    assert.equal(starts(markers[H]), 1, "no new process was started");
    assert.equal(bot.pid, null);
    assert.match(bot.signerRefusal, /^SIGNER_COLLISION: evm_hidden_edges_bot \(HIDDEN_EDGES_EXECUTOR_V3_ADDRESS_1 in evm_hidden_edges_bot\/\.env\) and oracle_rebase_bot/);
    assert.equal(s.bots.get(O).state, "RUNNING", "the other armed bot keeps running");
    assert.equal(s.bots.get(O).pid, otherPid);
    const refusals = readEvents(cfg).filter((e) => e.type === "BOT_REFUSED_SIGNER_COLLISION");
    assert.equal(refusals.length, 1, "one event per refusal, not per re-check");
    assert.equal(refusals[0].bot, H);
    assert.equal(s.alertConditions(Date.now()).has(`SIGNER_COLLISION:${H}`), true);
    s.writeStatus();
    const st = JSON.parse(fs.readFileSync(cfg.paths.status, "utf8"));
    assert.equal(st.bots[H].state, "REFUSED_SIGNER_COLLISION");
    assert.match(st.bots[H].signer_refusal, /SIGNER_COLLISION/);
    dotenv(ADDR_C);
    await until(() => starts(markers[H]) === 2 && s.bots.get(H).state === "RUNNING");
    assert.equal(s.bots.get(H).signerRefusal, null);
    assert.equal(readEvents(cfg).filter((e) => e.type === "SIGNER_COLLISION_CLEARED" && e.bot === H).length, 1);
    assert.equal(s.alertConditions(Date.now()).has(`SIGNER_COLLISION:${H}`), false);
  });

  test("GLOBAL_HALT, the bot's own HALT and shutdown still act on a refused bot; both sides of a pair are refused on restart", async (ctx) => {
    const { s, cfg, markers } = await refusedRespawn(ctx);
    const haltDir = path.dirname(s.bots.get(H).spec.haltFile);
    fs.mkdirSync(haltDir, { recursive: true });
    fs.writeFileSync(s.bots.get(H).spec.haltFile, "owner halt");
    await until(() => s.bots.get(H).state === "BOT_HALTED");
    fs.rmSync(s.bots.get(H).spec.haltFile);
    await until(() => s.bots.get(H).state === "REFUSED_SIGNER_COLLISION");
    fs.writeFileSync(cfg.paths.globalHalt, "halt");
    await until(() => s.state === "GLOBAL_HALTED" && s.bots.get(H).state === "GLOBAL_HALTED" && s.bots.get(O).state === "GLOBAL_HALTED" && !s.anyChildAlive());
    assert.equal(starts(markers[H]), 1);
    fs.rmSync(cfg.paths.globalHalt);
    // lifting GLOBAL_HALT re-checks every armed start: the pair still collides, so neither side starts again
    await until(() => s.state === "RUNNING" && s.bots.get(H).state === "REFUSED_SIGNER_COLLISION" && s.bots.get(O).state === "REFUSED_SIGNER_COLLISION");
    await sleep(200);
    assert.deepEqual([starts(markers[H]), starts(markers[O])], [1, 1]);
    assert.match(s.bots.get(O).signerRefusal, /SIGNER_COLLISION: evm_hidden_edges_bot .* and oracle_rebase_bot/);
    await s.shutdown("test"); // a refused bot at shutdown ends STOPPED
    assert.deepEqual([s.bots.get(H).state, s.bots.get(O).state], ["STOPPED", "STOPPED"]);
    assert.equal(s.state, "STOPPED");
  });

  test("a disarmed bot's spawn is not re-checked (disarmed bots never count)", async (ctx) => {
    const f = armedFleet();
    f.dotenv(ADDR_A);
    const env = { ...f.env, HIDDEN_EDGES_LIVE_ARMED: "0" };
    const s = makeSup(ctx, f.cfg, env).start();
    await until(() => starts(f.markers[H]) === 1 && starts(f.markers[O]) === 1);
    assert.equal(fleet.armedSignerRefusal(f.cfg, env, H), null);
    assert.match(fleet.armedSignerRefusal(f.cfg, f.env, H), /^SIGNER_COLLISION/);
    assert.equal(s.bots.get(H).signerRefusal, null);
  });
});

// ===============================================================================================================
describe("P3: dotenv vault, no needless read of mev_bot/.env, skew floor", () => {
  const v3Table = (extra = {}) => [
    { id: "mev_bot_v3", label: "v3", command: process.execPath, args: ["-e", ""], liveArmedKey: "APEX_MEV_V3_LIVE_ARMED", requiredArmedKeys: ["APEX_MEV_V3_LIVE_ARMED", "APEX_MEV_LIVE_ARMED"], statusFile: null, ...extra },
  ];
  const v3Env = (extra = {}) => cleanEnv({ APEX_FLEET_LIVE_ARMED: "1", APEX_FLEET_HOST_ID: "w65-respawn-host", APEX_MEV_V3_LIVE_ARMED: "1", APEX_MEV_LIVE_ARMED: "1", ...extra });

  test("DOTENV_KEY reaching an armed HyperEVM keeper refuses the start; disarmed, or withheld by the production policy, it does not", (ctx) => {
    const root = mkTmp();
    const marker = path.join(root, "v3.spawned");
    const table = v3Table({ args: ["-e", `require("fs").writeFileSync(${JSON.stringify(marker)}, "x")`], allowedSecretPatterns: [/^DOTENV_KEY$/] });
    const cfg = fleet.resolveConfig({ root, fleet: table, tunables: FAST, bots: { mev_bot_v3: { allowLive: true } } });
    const env = v3Env({ DOTENV_KEY: "dotenv://:placeholder@dotenvx.invalid/vault/.env.vault?environment=production", APEX_EXECUTOR_ADDRESS: ADDR_A });
    assert.throws(() => fleet.armedSignerCollisions(cfg, env), (e) => e instanceof fleet.ConfigError && /^SIGNER_ENV_VAULT: DOTENV_KEY reaches mev_bot_v3/.test(e.message) && !e.message.includes("placeholder"));
    assert.throws(() => makeSup(ctx, cfg, env).start(), (e) => e instanceof fleet.ConfigError && /SIGNER_ENV_VAULT/.test(e.message));
    assert.equal(fs.existsSync(marker), false, "nothing was started");
    assert.match(fleet.armedSignerRefusal(cfg, env, "mev_bot_v3"), /^SIGNER_ENV_VAULT/);
    assert.deepEqual(fleet.armedSignerCollisions(cfg, { ...env, APEX_MEV_LIVE_ARMED: "0" }), [], "disarmed: not checked");
    assert.deepEqual(fleet.armedSignerCollisions(cfg, { ...env, DOTENV_KEY: "" }), [], "empty: dotenv ignores it too");
    const prod = fleet.resolveConfig({ root, fleet: v3Table(), tunables: FAST, bots: { mev_bot_v3: { allowLive: true } } });
    assert.equal(Object.hasOwn(fleet.buildChildEnv(env, prod.bots[0], { fleetLiveArmed: true }), "DOTENV_KEY"), false);
    assert.deepEqual(fleet.armedSignerCollisions(prod, env), []);
  });

  test("mev_bot/.env is not read when APEX_EXECUTOR_ADDRESS is already set (even empty); unset, it is", () => {
    const root = mkTmp();
    const cfg = fleet.resolveConfig({ root, fleet: v3Table(), tunables: FAST, bots: { mev_bot_v3: { allowLive: true } } });
    fs.mkdirSync(path.join(root, "mev_bot", ".env"), { recursive: true }); // unreadable as a file: any read attempt refuses
    const reads = [];
    const origRead = fs.readFileSync;
    const origStat = fs.statSync;
    fs.readFileSync = (p, ...a) => (reads.push(String(p)), origRead.call(fs, p, ...a));
    fs.statSync = (p, ...a) => (reads.push(String(p)), origStat.call(fs, p, ...a));
    try {
      assert.deepEqual(fleet.armedSignerCollisions(cfg, v3Env({ APEX_EXECUTOR_ADDRESS: ADDR_A })), []);
      assert.deepEqual(fleet.armedSignerCollisions(cfg, v3Env({ APEX_EXECUTOR_ADDRESS: "" })), []);
      assert.deepEqual(reads.filter((p) => p.includes(".env")), []);
    } finally {
      fs.readFileSync = origRead;
      fs.statSync = origStat;
    }
    assert.throws(() => fleet.armedSignerCollisions(cfg, v3Env()), (e) => e instanceof fleet.ConfigError && /SIGNER_ENV_UNREADABLE: mev_bot_v3 loads mev_bot\/\.env/.test(e.message));
  });

  test("heartbeatFutureToleranceMs never exceeds the stale limit or 15 s; an invalid stale limit still fails closed", () => {
    assert.equal(fleet.heartbeatFutureToleranceMs(120_000, 500), 15_000);
    assert.equal(fleet.heartbeatFutureToleranceMs(400, 500), 400);              // the tick floor is capped at the stale limit
    assert.equal(fleet.heartbeatFutureToleranceMs(2_000, 5_000), 2_000);
    assert.equal(fleet.heartbeatFutureToleranceMs(100, 10_000), 100);            // never above the 15 s ceiling either
    assert.equal(fleet.heartbeatFutureToleranceMs(60_000, 10_000), 15_000);
    assert.equal(fleet.heartbeatFutureToleranceMs(400, 20), 200);
    assert.equal(fleet.heartbeatFutureToleranceMs(400), 200);
    assert.equal(fleet.heartbeatFutureToleranceMs(Number.NaN, 500), 0);
    const dir = mkTmp();
    const file = path.join(dir, "keeper_status.json");
    const now = Date.now();
    fs.writeFileSync(file, JSON.stringify({ heartbeat_ms: now + 300 }));   // inside 400 (capped tick floor), outside 200 (half the stale limit)
    assert.equal(fleet.readHeartbeat(file, now, { futureToleranceMs: fleet.heartbeatFutureToleranceMs(400, 500) }).ok, true);
    assert.equal(fleet.readHeartbeat(file, now, { futureToleranceMs: fleet.heartbeatFutureToleranceMs(400) }).reason, "FUTURE_DATED");
  });
});
