/**
 * W65 (Lane B): deploy/fleet_supervisor.mjs start refusals and two over-/under-cautions from the 2026-12-05 audit.
 *
 *   node --test tests/node/w65_supervisor_start_refusals.test.mjs
 *
 * N-011 / R-122: following the W62 key template, the EVM V3 bots share APEX_EXECUTOR_V3_ADDRESS_<chain>; an executor has one
 *   operator(), so all but one failed later at their own start (EXECUTOR_OPERATOR_MISMATCH). Two ARMED bots resolving to the
 *   same key source or the same executor on one chain now refuse the whole start (exit 2) before anything is launched.
 * R-081: an armed fleet needs an explicit APEX_FLEET_HOST_ID, never the hostname that the unit's %H gives (a clone keeps it).
 * FLEET-6: a heartbeat a few seconds ahead (clock skew) is no deadman kill; beyond HEARTBEAT_FUTURE_TOLERANCE_MS it still is.
 * #638 review: clearStaleRecovery judged the stale .recovery by (dev, ino) only; ext4 reuses a freed inode at once, so a
 *   third start's fresh .recovery could be deleted. The owner nonce and mtime are now part of the identity.
 *
 * Fake keys are file PATHS only (never created with key material, never read); `node -e` children in os.tmpdir(); no network.
 */
import assert from "node:assert/strict";
import { EventEmitter } from "node:events";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { after, describe, it } from "node:test";
import { fileURLToPath } from "node:url";

import * as fleet from "../../deploy/fleet_supervisor.mjs";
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
  for (const d of tmpDirs) {
    try {
      fs.rmSync(d, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
    } catch {
      /* a dying child may still hold it */
    }
  }
});

const test = (name, fn) => it(name, { timeout: 60_000 }, fn);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
function mkTmp() {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), "apex-w65-start-"));
  tmpDirs.push(d);
  return d;
}
function cleanEnv(extra = {}) {
  const env = {};
  for (const [k, v] of Object.entries(process.env)) if (!/ARMED$/i.test(k) && !k.startsWith("APEX_FLEET_") && !/_KEY|EXECUTOR|CHAIN_ID/i.test(k)) env[k] = v;
  return { ...env, ...extra };
}
const FAST = {
  tickMs: 20, gracefulStopMs: 1500, crashWindowMs: 3_600_000, maxCrashesInWindow: 100, backoffBaseMs: 40, backoffMaxMs: 160,
  stableRunMs: 600_000, heartbeatStaleMs: 600_000, heartbeatGraceMs: 300, statusIntervalMs: 50, eventsMaxBytes: 1024 * 1024, eventsKeep: 3, onceTimeoutMs: 20_000,
};
const readEvents = (cfg) => (fs.existsSync(cfg.paths.events) ? fs.readFileSync(cfg.paths.events, "utf8").split("\n").filter(Boolean).map((l) => JSON.parse(l)) : []);

/** A child that records it was spawned (its argv[1] is the marker path) and beats a heartbeat `skewMs` ahead. */
const childScript = (skewMs = 0) => `
const fs = require("fs"), path = require("path");
fs.writeFileSync(process.argv[1], "spawned");
const dir = process.env.APEX_FLEET_STATE_DIR; fs.mkdirSync(dir, { recursive: true });
const beat = () => fs.writeFileSync(path.join(dir, "keeper_status.json"), JSON.stringify({ heartbeat_ms: Date.now() + ${skewMs} }));
beat(); setInterval(() => { beat(); if (fs.existsSync(path.join(dir, "HALT"))) process.exit(3); }, 30);`;

const EVM_BOTS = {
  keepers_evm: { prefix: "KEEPER", armed: "KEEPER_LIVE_ARMED" },
  evm_hidden_edges_bot: { prefix: "HIDDEN_EDGES", armed: "HIDDEN_EDGES_LIVE_ARMED" },
  univ4_fluid_bot: { prefix: "UNIV4_FLUID", armed: "UNIV4_FLUID_LIVE_ARMED" },
  oracle_rebase_bot: { prefix: "ORACLE_REBASE", armed: "ORACLE_REBASE_LIVE_ARMED" },
  stablecoin_depeg_bot: { prefix: "STABLE_DEPEG", armed: "STABLE_DEPEG_LIVE_ARMED" },
};
const ADDR_A = "0x" + "1a".repeat(20);
const ADDR_B = "0x" + "2b".repeat(20);

/** A fleet of fake bots under the real ids (so the real secret policies and signer table apply), each with a spawn marker. */
function evmFleet(root, ids, { allowLive = true, skewMs = 0 } = {}) {
  const markers = {};
  const table = ids.map((id) => {
    markers[id] = path.join(root, `${id}.spawned`);
    const liveArmedKey = EVM_BOTS[id]?.armed ?? `${id.toUpperCase()}_LIVE_ARMED`;
    return { id, label: id, command: process.execPath, args: ["-e", childScript(skewMs), markers[id]], statusFile: "keeper_status.json", liveArmedKey };
  });
  const cfg = fleet.resolveConfig({ root, fleet: table, tunables: FAST, bots: Object.fromEntries(ids.map((id) => [id, { allowLive }])) });
  return { cfg, markers, table };
}
/** The W62 template: one key FILE per bot, every bot armed, the executor only under the shared APEX_EXECUTOR_V3_ADDRESS_1. */
function templateEnv(root, ids, extra = {}) {
  const env = { APEX_FLEET_LIVE_ARMED: "1", APEX_FLEET_HOST_ID: "w65-fleet-host", APEX_EXECUTOR_V3_ADDRESS_1: ADDR_A };
  for (const id of ids) {
    env[EVM_BOTS[id].armed] = "1";
    env[`${EVM_BOTS[id].prefix}_PRIVATE_KEY_FILE`] = path.join(root, "keys", `${id}.key`);
  }
  return cleanEnv({ ...env, ...extra });
}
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
describe("N-011 / R-122: two armed bots on one key or one executor refuse the start", () => {
  const ALL = Object.keys(EVM_BOTS);

  test("the W62 template (own key files, shared APEX_EXECUTOR_V3_ADDRESS_1) refuses before the lock, the lease or any child", async (ctx) => {
    const root = mkTmp();
    const { cfg, markers } = evmFleet(root, ALL);
    const s = makeSup(ctx, cfg, templateEnv(root, ALL));
    assert.throws(() => s.start(), (e) => e instanceof fleet.ConfigError && /SIGNER_COLLISION/.test(e.message) && /same executor on chain 1/.test(e.message) && /nothing was started/.test(e.message));
    const hits = fleet.armedSignerCollisions(cfg, templateEnv(root, ALL));
    assert.equal(hits.length, 4, "one first claimant, four bots that would fail with EXECUTOR_OPERATOR_MISMATCH");
    assert.ok(hits.every((h) => h.kind === "EXECUTOR" && h.chainId === 1 && h.via[1] === "APEX_EXECUTOR_V3_ADDRESS_1"));
    await sleep(200);
    assert.deepEqual(spawned(markers), [], "nothing launched");
    assert.ok(!fs.existsSync(cfg.paths.lock) && !fs.existsSync(cfg.paths.ownerLease), "no lock or lease taken");
  });

  test("main() exits 2 (not restarted by systemd) with the bot pair named, and starts nothing", async () => {
    const root = mkTmp();
    const ids = ["univ4_fluid_bot", "stablecoin_depeg_bot"];
    const { table, markers } = evmFleet(root, ids);
    const cfgFile = path.join(root, "fleet.json");
    fs.writeFileSync(cfgFile, JSON.stringify({ bots: Object.fromEntries(ids.map((id) => [id, { allowLive: true }])) }));
    const errs = [];
    const code = await fleet.main(["--run", "--root", root, "--config", cfgFile], { env: templateEnv(root, ids), fleet: table, stdout() {}, stderr: (s) => errs.push(s), signals: new EventEmitter(), tunables: FAST });
    assert.equal(code, fleet.EXIT.USAGE, errs.join(""));
    assert.match(errs.join(""), /SIGNER_COLLISION: univ4_fluid_bot \(APEX_EXECUTOR_V3_ADDRESS_1\) and stablecoin_depeg_bot \(APEX_EXECUTOR_V3_ADDRESS_1\)/);
    await sleep(200);
    assert.deepEqual(spawned(markers), []);
  });

  test("one key file reached by two names or spellings (relative vs absolute, a hard link) on one chain is one key", (ctx) => {
    const root = mkTmp();
    const ids = ["keepers_evm", "oracle_rebase_bot"];
    const { cfg } = evmFleet(root, ids);
    const keyDir = path.join(root, "keys");
    fs.mkdirSync(keyDir);
    const file = path.join(keyDir, "shared.key");
    fs.writeFileSync(file, "not a key: identity test only\n");
    const base = { APEX_EXECUTOR_V3_ADDRESS_1: "", KEEPER_EXECUTOR_V3_ADDRESS_1: ADDR_A, ORACLE_REBASE_EXECUTOR_V3_ADDRESS_1: ADDR_B };
    const rel = templateEnv(root, ids, { ...base, KEEPER_PRIVATE_KEY_FILE: path.relative(root, file), ORACLE_REBASE_PRIVATE_KEY_FILE: file });
    const hits = fleet.armedSignerCollisions(cfg, rel);
    assert.deepEqual(hits.map((h) => [h.kind, h.chainId, h.bots.join("+")]), [["KEY", 1, "keepers_evm+oracle_rebase_bot"]]);
    assert.throws(() => makeSup(ctx, cfg, rel).start(), /same key on chain 1/);
    let linked = true;
    try {
      fs.linkSync(file, path.join(keyDir, "alias.key"));
    } catch {
      linked = false;
    }
    if (linked) {
      const viaLink = templateEnv(root, ids, { ...base, KEEPER_PRIVATE_KEY_FILE: file, ORACLE_REBASE_PRIVATE_KEY_FILE: path.join(keyDir, "alias.key") });
      assert.equal(fleet.armedSignerCollisions(cfg, viaLink).length, 1, "a hard link is the same inode");
    }
    // the same key file on DISJOINT chains is no collision: the nonce and the signer lock are per chain
    const disjoint = templateEnv(root, ids, { ...base, KEEPER_PRIVATE_KEY_FILE: file, ORACLE_REBASE_PRIVATE_KEY_FILE: file, ORACLE_REBASE_LIVE_CHAIN_IDS: "42161" });
    assert.deepEqual(fleet.armedSignerCollisions(cfg, disjoint), []);
  });

  test("key sources are judged by name and path only: no key file is ever opened or read", () => {
    const root = mkTmp();
    const { cfg } = evmFleet(root, ALL);
    const keyDir = path.join(root, "keys");
    fs.mkdirSync(keyDir);
    for (const id of ALL) fs.writeFileSync(path.join(keyDir, `${id}.key`), "not a key\n");
    const touched = [];
    const orig = { openSync: fs.openSync, readFileSync: fs.readFileSync, readSync: fs.readSync };
    fs.openSync = (p, ...a) => (touched.push(String(p)), orig.openSync.call(fs, p, ...a));
    fs.readFileSync = (p, ...a) => (touched.push(String(p)), orig.readFileSync.call(fs, p, ...a));
    try {
      fleet.armedSignerCollisions(cfg, templateEnv(root, ALL, { APEX_EXECUTOR_V3_ADDRESS_1: "" }));
    } finally {
      Object.assign(fs, orig);
    }
    assert.deepEqual(touched.filter((p) => p.includes(`${path.sep}keys${path.sep}`) || p.endsWith(".key")), []);
  });

  test("per-bot keys and per-bot executors start; disarmed bots never collide", async (ctx) => {
    const root = mkTmp();
    const own = { APEX_EXECUTOR_V3_ADDRESS_1: ADDR_A };
    for (const [i, id] of ALL.entries()) own[`${EVM_BOTS[id].prefix}_EXECUTOR_V3_ADDRESS_1`] = "0x" + String(i + 3).repeat(40);
    const good = evmFleet(root, ALL);
    assert.deepEqual(fleet.armedSignerCollisions(good.cfg, templateEnv(root, ALL, own)), []);
    // the shared template, but nothing armed: no bot opted in / the fleet flag is 0 / the bots' own flags are 0
    const off = evmFleet(mkTmp(), ALL, { allowLive: false });
    assert.deepEqual(fleet.armedSignerCollisions(off.cfg, templateEnv(root, ALL)), []);
    assert.deepEqual(fleet.armedSignerCollisions(good.cfg, templateEnv(root, ALL, { APEX_FLEET_LIVE_ARMED: "0" })), []);
    const ownFlagsOff = Object.fromEntries(ALL.map((id) => [EVM_BOTS[id].armed, "0"]));
    assert.deepEqual(fleet.armedSignerCollisions(good.cfg, templateEnv(root, ALL, ownFlagsOff)), []);
    // only ONE armed bot on the shared executor: fine
    const oneArmed = { ...ownFlagsOff, UNIV4_FLUID_LIVE_ARMED: "1" };
    assert.deepEqual(fleet.armedSignerCollisions(good.cfg, templateEnv(root, ALL, oneArmed)), []);
    const s = makeSup(ctx, off.cfg, templateEnv(root, ALL));
    assert.doesNotThrow(() => s.start(), "a disarmed fleet on the shared template still runs");
    await s.shutdown();
  });

  test("the HyperEVM v3 keeper's APEX_EXECUTOR_ADDRESS counts on chain 999 against an EVM bot's executor there", () => {
    const root = mkTmp();
    const table = [
      { id: "mev_bot_v3", label: "v3", command: process.execPath, args: ["-e", ""], liveArmedKey: "APEX_MEV_V3_LIVE_ARMED", requiredArmedKeys: ["APEX_MEV_V3_LIVE_ARMED", "APEX_MEV_LIVE_ARMED"], statusFile: null },
      { id: "stablecoin_depeg_bot", label: "depeg", command: process.execPath, args: ["-e", ""], liveArmedKey: "STABLE_DEPEG_LIVE_ARMED", statusFile: null },
    ];
    const cfg = fleet.resolveConfig({ root, fleet: table, tunables: FAST, bots: { mev_bot_v3: { allowLive: true }, stablecoin_depeg_bot: { allowLive: true } } });
    const env = cleanEnv({ APEX_FLEET_LIVE_ARMED: "1", APEX_MEV_V3_LIVE_ARMED: "1", APEX_MEV_LIVE_ARMED: "1", STABLE_DEPEG_LIVE_ARMED: "1",
      APEX_EXECUTOR_ADDRESS: ADDR_A, STABLE_DEPEG_LIVE_CHAIN_IDS: "999", STABLE_DEPEG_EXECUTOR_V3_ADDRESS_999: ADDR_A.toUpperCase().replace("0X", "0x") });
    const hits = fleet.armedSignerCollisions(cfg, env);
    assert.deepEqual(hits.map((h) => [h.kind, h.chainId, h.via.join("+")]), [["EXECUTOR", 999, "APEX_EXECUTOR_ADDRESS+STABLE_DEPEG_EXECUTOR_V3_ADDRESS_999"]]);
  });

  test("the supervisor's signer table mirrors the bots' own loadEvmLiveConfig (key name, chains, executors)", () => {
    const specs = { keepers_evm: keeperLiveSpec, evm_hidden_edges_bot: hiddenEdgesLiveSpec, univ4_fluid_bot: univ4FluidLiveSpec, oracle_rebase_bot: oracleRebaseLiveSpec, stablecoin_depeg_bot: depegLiveSpec };
    assert.deepEqual(Object.keys(fleet.SIGNER_SOURCES).sort(), Object.keys(specs).sort());
    for (const [id, mk] of Object.entries(specs)) {
      const P = fleet.SIGNER_SOURCES[id].prefix;
      assert.equal(mk({}).prefix, P, id);
      const envs = [
        {},
        { [`${P}_PRIVATE_KEY_FILE`]: "/k/a", APEX_EXECUTOR_V3_ADDRESS_1: ADDR_A },
        { [`${P}_PRIVATE_KEY_FILE`]: "  ", [`${P}_PRIVATE_KEY`]: "placeholder", [`${P}_EXECUTOR_V3_ADDRESS_1`]: ADDR_B, APEX_EXECUTOR_V3_ADDRESS_1: ADDR_A },
        { [`${P}_LIVE_CHAIN_IDS`]: "8453, 1,x,8453", APEX_EXECUTOR_V3_ADDRESS_8453: ADDR_B },
        { MORPHO_CHAIN_ID: "8453", EULER_CHAIN_ID: "1", REBASE_ARB_CHAIN_ID: "42161", PENDLE_ARB_CHAIN_ID: "1", APEX_EXECUTOR_V3_ADDRESS_42161: "0xnot-an-address" },
      ];
      for (const raw of envs) {
        const env = { ...raw, [mk(raw).armedKey]: "1" };
        const real = loadEvmLiveConfig(env, mk(env)).config;
        const mine = fleet.resolveSignerSources(id, env);
        const what = `${id} ${JSON.stringify(raw)}`;
        assert.equal(mine.keyName, real.keySource ? real.keySource.name : null, what);
        assert.deepEqual(mine.chains.map((c) => c.chainId), [...real.chains.keys()], what);
        for (const c of mine.chains) assert.equal(c.executor, real.chains.get(c.chainId).executorV3, what);
      }
    }
  });
});

// ===============================================================================================================
describe("R-081: an armed fleet needs an explicit host id, never the hostname (%H)", () => {
  test("fleetHostId: armed refuses a missing id or the hostname, any case; disarmed keeps the hostname fallback", () => {
    const refused = (fn) => assert.throws(fn, (e) => e instanceof fleet.LockError && e.refused === true);
    refused(() => fleet.fleetHostId({}, { requireExplicit: true, hostname: "tokyo-1" }));
    refused(() => fleet.fleetHostId({ APEX_FLEET_HOST_ID: "Tokyo-1" }, { requireExplicit: true, hostname: "tokyo-1" }));
    assert.equal(fleet.fleetHostId({ APEX_FLEET_HOST_ID: "tokyo-mev-1" }, { requireExplicit: true, hostname: "tokyo-1" }), "tokyo-mev-1");
    assert.equal(fleet.fleetHostId({ APEX_FLEET_HOST_ID: "tokyo-1" }, { hostname: "tokyo-1" }), "tokyo-1");
  });

  test("the drop-in template's placeholder is refused, armed or not", () => {
    const dropIn = fs.readFileSync(path.join(REPO, "deploy", "systemd", "apex-mev-fleet.service.d", "host-id.conf.example"), "utf8");
    const value = /^Environment=APEX_FLEET_HOST_ID=(\S+)$/m.exec(dropIn)[1];
    assert.ok(!dropIn.includes("\r"), "LF endings");
    for (const requireExplicit of [false, true]) {
      assert.throws(() => fleet.fleetHostId({ APEX_FLEET_HOST_ID: value }, { requireExplicit }), /placeholder/);
    }
    const unit = fs.readFileSync(path.join(REPO, "deploy", "systemd", "apex-mev-fleet.service"), "utf8");
    assert.match(unit, /^\[Service\]$/m);
    assert.match(dropIn, /^\[Service\]$/m, "a drop-in overrides the unit's Environment= in [Service]");
  });

  test("a supervisor with an armed bot and APEX_FLEET_HOST_ID = the hostname refuses before any child; disarmed it runs", async (ctx) => {
    const hostname = os.hostname();
    if (fleet.GENERIC_HOST_IDS.includes(hostname.toLowerCase()) || !/^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/.test(hostname)) return ctx.skip("generic or unusual hostname");
    const root = mkTmp();
    const { cfg, markers } = evmFleet(root, ["univ4_fluid_bot"]);
    const armed = cleanEnv({ APEX_FLEET_LIVE_ARMED: "1", UNIV4_FLUID_LIVE_ARMED: "1", APEX_FLEET_HOST_ID: hostname });
    assert.throws(() => makeSup(ctx, cfg, armed).start(), (e) => e instanceof fleet.LockError && e.refused === true && /not the machine hostname/.test(e.message));
    assert.deepEqual(spawned(markers), []);
    assert.ok(!fs.existsSync(cfg.paths.ownerLease), "no lease written under the hostname");
    const s = makeSup(ctx, cfg, { ...armed, UNIV4_FLUID_LIVE_ARMED: "0" });
    assert.doesNotThrow(() => s.start(), "disarmed, the %H default still works");
    await s.shutdown();
  });
});

// ===============================================================================================================
describe("FLEET-6: clock skew of a few seconds is not a deadman kill", () => {
  test("readHeartbeat: 10 s ahead is age 0; beyond the documented tolerance it is FUTURE_DATED (fail closed)", () => {
    const dir = mkTmp();
    const now = Date.now();
    const at = (name, ts) => {
      const f = path.join(dir, name);
      fs.writeFileSync(f, JSON.stringify({ heartbeat_ms: ts }));
      return fleet.readHeartbeat(f, now);
    };
    assert.ok(fleet.HEARTBEAT_FUTURE_TOLERANCE_MS >= 10_000 && fleet.HEARTBEAT_FUTURE_TOLERANCE_MS <= 30_000, "tight: seconds, not minutes");
    assert.ok(fleet.HEARTBEAT_FUTURE_TOLERANCE_MS < FAST.heartbeatStaleMs && fleet.HEARTBEAT_FUTURE_TOLERANCE_MS < 60_000, "under the deadman grace");
    const skew = at("skew.json", now + 10_000);
    assert.deepEqual([skew.ok, skew.age_ms, skew.reason], [true, 0, null]);
    const edge = at("edge.json", now + 15_000);
    assert.equal(edge.ok, true);
    const far = at("far.json", now + 15_001);
    assert.deepEqual([far.ok, far.reason], [false, "FUTURE_DATED"]);
  });

  test("a healthy bot stamping its heartbeat 10 s ahead is never stopped by the deadman", async (ctx) => {
    const root = mkTmp();
    const tun = fleet.resolveConfig({ root, fleet: [{ id: "univ4_fluid_bot", label: "u", command: process.execPath, args: ["-e", childScript(10_000), path.join(root, "m")], statusFile: "keeper_status.json", liveArmedKey: "UNIV4_FLUID_LIVE_ARMED" }],
      tunables: { ...FAST, heartbeatGraceMs: 100, heartbeatStaleMs: 30_000 } }); // tolerance min(15 s, 30 s / 2) covers 10 s
    const s = makeSup(ctx, tun, cleanEnv({ APEX_FLEET_HOST_ID: "w65-fleet-host" }));
    s.start();
    await sleep(2_000);
    assert.deepEqual(readEvents(tun).filter((e) => e.type === "DEADMAN_STALE"), []);
    assert.equal(s.bots.get("univ4_fluid_bot").totalStarts, 1);
    await s.shutdown();
  });
});

// ===============================================================================================================
describe("#638 review: a reused inode never makes a fresh .recovery look like the stale one", () => {
  const STALE = fleet.RECOVERY_STALE_MS + 30_000;
  function setup(ctx, owner) {
    const root = mkTmp();
    const cfg = fleet.resolveConfig({ root, fleet: [{ id: "alpha", label: "a", command: process.execPath, args: ["-e", ""], liveArmedKey: "ALPHA_LIVE_ARMED" }], tunables: FAST });
    const s = makeSup(ctx, cfg, cleanEnv({ APEX_FLEET_HOST_ID: "w65-fleet-host" }));
    const rec = cfg.paths.lock + ".recovery";
    fs.mkdirSync(rec, { recursive: true });
    if (owner) fs.writeFileSync(path.join(rec, "owner.json"), JSON.stringify(owner));
    const when = (Date.now() - STALE) / 1000;
    fs.utimesSync(rec, when, when);
    return { s, cfg, rec };
  }
  const graves = (rec) => fs.readdirSync(path.dirname(rec)).filter((n) => n.includes(".recovery.stale-"));
  /** ext4 inode reuse, made deterministic: the judged identity's (dev, ino) now names the successor's folder. */
  const reuseInode = (judged, rec) => {
    const st = fs.lstatSync(rec, { bigint: true });
    return { ...judged, dev: st.dev, ino: st.ino };
  };

  test("a third start's fresh .recovery (its own nonce) on the judged inode is handed back, not deleted", (ctx) => {
    const { s, rec } = setup(ctx, { pid: process.pid, boot_id: "another-boot", nonce: "old-nonce" });
    const judged = s.staleRecovery(rec);
    assert.ok(judged, "the old folder is stale");
    fs.rmSync(rec, { recursive: true, force: true }); // another start cleared it ...
    const fresh = s.enterRecovery(rec); //               ... and a third start is inside its critical section
    assert.equal(s.clearStaleRecovery(rec, reuseInode(judged, rec)), false);
    assert.equal(JSON.parse(fs.readFileSync(path.join(rec, "owner.json"), "utf8")).nonce, fresh, "the successor's folder survives");
    assert.deepEqual(graves(rec), []);
  });

  test("the same when neither folder has an owner yet (nonce null on both): the fresh mtime tells them apart", (ctx) => {
    const { s, rec } = setup(ctx, null);
    const judged = s.staleRecovery(rec);
    assert.ok(judged);
    fs.rmSync(rec, { recursive: true, force: true });
    fs.mkdirSync(rec); // a successor between its mkdir and its owner.json write
    assert.equal(s.clearStaleRecovery(rec, reuseInode(judged, rec)), false);
    assert.ok(fs.existsSync(rec), "handed back");
    assert.deepEqual(graves(rec), []);
  });

  test("the genuinely stale folder (same inode, nonce and mtime) is still cleared", (ctx) => {
    const { s, cfg, rec } = setup(ctx, { pid: process.pid, boot_id: "another-boot", nonce: "old-nonce" });
    const judged = s.staleRecovery(rec);
    assert.equal(s.clearStaleRecovery(rec, judged), true);
    assert.ok(!fs.existsSync(rec));
    assert.deepEqual(graves(rec), []);
    assert.equal(readEvents(cfg).filter((e) => e.type === "LOCK_RECOVERY_STALE_CLEARED").length, 1);
  });

  test("an owner.json rewritten under the judged folder (new nonce) is handed back", (ctx) => {
    const { s, rec } = setup(ctx, { pid: process.pid, boot_id: "another-boot", nonce: "old-nonce" });
    const judged = s.staleRecovery(rec);
    fs.writeFileSync(path.join(rec, "owner.json"), JSON.stringify({ pid: process.pid, nonce: "new-nonce" }));
    const when = (Date.now() - STALE) / 1000;
    fs.utimesSync(rec, when, when);
    assert.equal(s.clearStaleRecovery(rec, judged), false);
    assert.equal(JSON.parse(fs.readFileSync(path.join(rec, "owner.json"), "utf8")).nonce, "new-nonce");
  });
});
