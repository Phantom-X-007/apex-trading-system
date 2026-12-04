/**
 * H-4 / H-5 (Lane B): deploy/fleet_supervisor.mjs single-instance lock recovery and the per-host state lease.
 *
 *   node --test tests/node/fleet_supervisor_recovery_lease.test.mjs
 *
 * H-4: a SIGKILL between mkdir(fleet_supervisor.lock.recovery) and its rmdir left the directory behind, and every later
 * start exited 2, which systemd (RestartPreventExitStatus=2) never restarts: the fleet stayed dead. A stale .recovery is
 * now cleared, and transient lock failures exit 1 (restarted).
 * H-5: APEX_FLEET_HOST_ID was set by the unit but never read, so a state/ copied to a second host ran a second fleet on
 * the same keys. state/paper/fleet_owner.json now records the owning host and a start under another host id is refused.
 *
 * Real lightweight `node -e` children inside os.tmpdir(); no network, no repository state, nothing armed.
 */
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { EventEmitter } from "node:events";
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
  for (const d of tmpDirs) {
    try {
      fs.rmSync(d, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
    } catch {
      /* temp dir may still be held by a dying child: harmless */
    }
  }
});

const test = (name, fn) => it(name, { timeout: 90_000 }, fn);

function mkTmp(prefix = "apex-fleet-lease-") {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), prefix));
  tmpDirs.push(d);
  return d;
}

/** The test process's environment with every arming flag and fleet setting removed. */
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

const HEALTHY = `
const fs = require("fs"), path = require("path");
const dir = process.env.APEX_FLEET_STATE_DIR;
const halt = path.join(dir, "HALT");
const status = path.join(dir, "keeper_status.json");
fs.mkdirSync(dir, { recursive: true });
const beat = () => fs.writeFileSync(status, JSON.stringify({ heartbeat_ms: Date.now(), mode: "DRY_RUN" }));
beat(); setInterval(() => { beat(); if (fs.existsSync(halt)) process.exit(3); }, 30);
`;

function fake(id) {
  return { id, label: id, command: process.execPath, args: ["-e", HEALTHY], onceArgs: ["-e", HEALTHY], statusFile: "keeper_status.json", liveArmedKey: `${id.toUpperCase()}_LIVE_ARMED` };
}

/** Build a supervisor over one fake bot; cleanup is registered on the test context. */
function makeSup(ctx, { root = mkTmp(), env = {}, lock = true } = {}) {
  const cfg = fleet.resolveConfig({ root, fleet: [fake("alpha")], tunables: FAST });
  const s = new fleet.FleetSupervisor({ cfg, env: cleanEnv(env), lock });
  supervisors.push(s);
  ctx.after(async () => {
    await s.shutdown("test_cleanup");
    s.killAllNow();
  });
  return { s, cfg, root };
}

const readStatus = (cfg) => JSON.parse(fs.readFileSync(cfg.paths.status, "utf8"));
const readEvents = (cfg) => (fs.existsSync(cfg.paths.events) ? fs.readFileSync(cfg.paths.events, "utf8").split("\n").filter(Boolean).map((l) => JSON.parse(l)) : []);
const eventsOf = (cfg, type) => readEvents(cfg).filter((e) => e.type === type);

/** Stub entry points at the real repository-relative paths, so the CLI can be driven end to end in a temp root. */
const STUB = `
import fs from "node:fs";
import path from "node:path";
const dir = process.env.APEX_FLEET_STATE_DIR;
fs.mkdirSync(dir, { recursive: true });
const beat = () => fs.writeFileSync(path.join(dir, "keeper_status.json"), JSON.stringify({ heartbeat_ms: Date.now() }));
beat();
if (process.argv.includes("--once")) process.exit(0);
const started = Date.now();
setInterval(() => {
  beat();
  if (fs.existsSync(path.join(dir, "HALT")) || Date.now() - started > 60000) process.exit(3);
}, 30);
`;
function makeStubTree(root) {
  for (const spec of fleet.FLEET) {
    const file = path.join(root, spec.entry);
    fs.mkdirSync(path.dirname(file), { recursive: true });
    fs.writeFileSync(file, STUB);
  }
  return root;
}
const runMain = async (root, env) => {
  const errs = [];
  const code = await fleet.main(["--run", "--root", root, "--only", "mev_bot"], { env, stdout() {}, stderr: (s) => errs.push(s), signals: new EventEmitter(), tunables: FAST });
  return { code, err: errs.join("") };
};

const bootIdNow = () => {
  try {
    return fs.readFileSync("/proc/sys/kernel/random/boot_id", "utf8").trim();
  } catch {
    return `boot_ms:${Math.round((Date.now() - os.uptime() * 1000) / 1000) * 1000}`;
  }
};

// ===============================================================================================================
describe("H-4 lock recovery", () => {
  const lockOf = (t) => t.cfg.paths.lock;
  const recoveryOf = (t) => lockOf(t) + ".recovery";
  const plantRecovery = (t, { owner, ageMs }) => {
    fs.mkdirSync(recoveryOf(t), { recursive: true });
    if (owner !== undefined) fs.writeFileSync(path.join(recoveryOf(t), "owner.json"), typeof owner === "string" ? owner : JSON.stringify(owner));
    const when = (Date.now() - ageMs) / 1000;
    fs.utimesSync(recoveryOf(t), when, when);
  };

  test("a stale .recovery (older than 30 s, owner dead or never written) is cleared and the start succeeds", async (ctx) => {
    const dead = spawnSync(process.execPath, ["-e", ""], { windowsHide: true }).pid;
    for (const owner of [undefined, "garbage", { pid: dead, boot_id: bootIdNow() }, { pid: process.pid, boot_id: "another-boot" }]) {
      const t = makeSup(ctx);
      plantRecovery(t, { owner, ageMs: fleet.RECOVERY_STALE_MS + 30_000 });
      assert.doesNotThrow(() => t.s.start(), JSON.stringify(owner));
      assert.ok(!fs.existsSync(recoveryOf(t)), "recovery removed after the claim");
      assert.equal(JSON.parse(fs.readFileSync(lockOf(t), "utf8")).pid, process.pid);
      assert.equal(eventsOf(t.cfg, "LOCK_RECOVERY_STALE_CLEARED").length, 1);
      await t.s.shutdown();
    }
  });

  test("a fresh .recovery, or an old one whose owner still runs, is transient: LockError not refused, nothing removed", (ctx) => {
    for (const [owner, ageMs] of [[undefined, 1_000], [{ pid: process.pid, boot_id: bootIdNow() }, fleet.RECOVERY_STALE_MS + 30_000]]) {
      const t = makeSup(ctx);
      plantRecovery(t, { owner, ageMs });
      let err = null;
      try {
        t.s.start();
      } catch (e) {
        err = e;
      }
      assert.ok(err instanceof fleet.LockError, "start refused");
      assert.equal(err.refused, false, "a recovery in progress must exit 1 (systemd retries), not 2");
      assert.match(err.message, /recovery is in progress/);
      assert.ok(fs.existsSync(recoveryOf(t)), "a live recovery is never removed");
      assert.ok(!fs.existsSync(lockOf(t)), "no lock taken");
    }
  });

  test("a second live supervisor on the same root is still refused (exit-2 class)", async (ctx) => {
    const root = mkTmp();
    const a = makeSup(ctx, { root, env: { APEX_FLEET_HOST_ID: "tokyo-1" } });
    a.s.start();
    const b = makeSup(ctx, { root, env: { APEX_FLEET_HOST_ID: "tokyo-1" } });
    assert.throws(() => b.s.start(), (e) => e instanceof fleet.LockError && e.refused === true && /another fleet supervisor is running/.test(e.message));
    await a.s.shutdown();
  });

  test("--run exits 1 (restartable) for a recovery in progress or a lock I/O error", async () => {
    const root = makeStubTree(mkTmp());
    fs.mkdirSync(path.join(root, "state", "paper", "fleet_supervisor.lock.recovery"), { recursive: true });
    const r1 = await runMain(root, cleanEnv());
    assert.equal(r1.code, 1);
    assert.match(r1.err, /^fatal: supervisor lock recovery is in progress/m);

    // disk full / I/O: the lock directory cannot be created (state/paper is a file) -> exit 1, never 2
    const broken = makeStubTree(mkTmp());
    fs.mkdirSync(path.join(broken, "state"), { recursive: true });
    fs.rmSync(path.join(broken, "state", "paper"), { recursive: true, force: true });
    fs.writeFileSync(path.join(broken, "state", "paper"), "not a directory");
    const r2 = await runMain(broken, cleanEnv());
    assert.equal(r2.code, 1);
    assert.match(r2.err, /^fatal: cannot acquire the supervisor lock: E[A-Z]+/m);
  });
});

// ===============================================================================================================
describe("H-5 host lease", () => {
  const leaseOf = (t) => t.cfg.paths.ownerLease;

  test("the first start records the owning host lease (host id, boot id, heartbeat)", async (ctx) => {
    const t = makeSup(ctx, { env: { APEX_FLEET_HOST_ID: "tokyo-1" } });
    t.s.start();
    const lease = JSON.parse(fs.readFileSync(leaseOf(t), "utf8"));
    assert.equal(lease.schema, "apex.fleet_owner.v1");
    assert.equal(lease.host_id, "tokyo-1");
    assert.equal(lease.boot_id, bootIdNow());
    assert.equal(lease.pid, process.pid);
    assert.ok(Number.isFinite(lease.heartbeat_ms));
    assert.equal(readStatus(t.cfg).supervisor.host_id, "tokyo-1");
    await t.s.shutdown();
    assert.ok(fs.existsSync(leaseOf(t)), "the lease outlives a clean shutdown (it marks the state's owner, not a run)");
  });

  test("without APEX_FLEET_HOST_ID the hostname is the host id", async (ctx) => {
    const t = makeSup(ctx);
    t.s.start();
    assert.equal(JSON.parse(fs.readFileSync(leaseOf(t), "utf8")).host_id, os.hostname());
    await t.s.shutdown();
  });

  test("a state root leased to another host is refused (exit-2 class) and the lock is released; same host takes over", async (ctx) => {
    const root = mkTmp();
    const a = makeSup(ctx, { root, env: { APEX_FLEET_HOST_ID: "tokyo-1" } });
    a.s.start();
    await a.s.shutdown();
    const b = makeSup(ctx, { root, env: { APEX_FLEET_HOST_ID: "frankfurt-1" } });
    let err = null;
    try {
      b.s.start();
    } catch (e) {
      err = e;
    }
    assert.ok(err instanceof fleet.LockError);
    assert.equal(err.refused, true);
    assert.match(err.message, /leased to fleet host "tokyo-1", not "frankfurt-1"/);
    assert.ok(!fs.existsSync(b.cfg.paths.lock), "a refused start releases the lock");
    assert.equal(JSON.parse(fs.readFileSync(leaseOf(b), "utf8")).host_id, "tokyo-1", "the lease is never overwritten by a refused host");
    const again = makeSup(ctx, { root, env: { APEX_FLEET_HOST_ID: "tokyo-1" } });
    assert.doesNotThrow(() => again.s.start(), "the owning host restarts freely");
    await again.s.shutdown();
    fs.unlinkSync(leaseOf(b)); // the owner retires tokyo-1
    const c = makeSup(ctx, { root, env: { APEX_FLEET_HOST_ID: "frankfurt-1" } });
    assert.doesNotThrow(() => c.s.start());
    assert.equal(JSON.parse(fs.readFileSync(leaseOf(c), "utf8")).host_id, "frankfurt-1");
    await c.s.shutdown();
  });

  test("an unreadable lease or an invalid host id fails closed (refused)", (ctx) => {
    for (const [lease, env] of [["{not json", { APEX_FLEET_HOST_ID: "tokyo-1" }], [JSON.stringify({ nope: 1 }), { APEX_FLEET_HOST_ID: "tokyo-1" }], [null, { APEX_FLEET_HOST_ID: "bad host/id" }]]) {
      const t = makeSup(ctx, { env });
      if (lease !== null) {
        fs.mkdirSync(path.dirname(leaseOf(t)), { recursive: true });
        fs.writeFileSync(leaseOf(t), lease);
      }
      assert.throws(() => t.s.start(), (e) => e instanceof fleet.LockError && e.refused === true, String(lease));
      assert.ok(!fs.existsSync(t.cfg.paths.lock), "lock released");
    }
  });

  test("--run under another host's lease exits 2 and names the owning host", async () => {
    const root = makeStubTree(mkTmp());
    const paper = path.join(root, "state", "paper");
    fs.mkdirSync(paper, { recursive: true });
    fs.writeFileSync(path.join(paper, "fleet_owner.json"), JSON.stringify({ schema: "apex.fleet_owner.v1", host_id: "tokyo-1", boot_id: "x", heartbeat_ms: 1 }));
    const r = await runMain(root, cleanEnv({ APEX_FLEET_HOST_ID: "copy-host" }));
    assert.equal(r.code, 2);
    assert.match(r.err, /^refused: this state root is leased to fleet host "tokyo-1"/m);
  });

  test("the heartbeat refreshes our lease and never overwrites one taken by another host", async (ctx) => {
    let now = 1_000_000;
    const cfg = fleet.resolveConfig({ root: mkTmp(), fleet: [fake("alpha")], tunables: FAST });
    const s = new fleet.FleetSupervisor({ cfg, env: cleanEnv({ APEX_FLEET_HOST_ID: "tokyo-1" }), lock: true, clock: () => now });
    supervisors.push(s);
    ctx.after(async () => {
      await s.shutdown("test_cleanup");
      s.killAllNow();
    });
    s.acquireLock();
    now += fleet.LEASE_HEARTBEAT_MS - 1;
    s.beatLease(now);
    assert.equal(JSON.parse(fs.readFileSync(cfg.paths.ownerLease, "utf8")).heartbeat_ms, 1_000_000, "not before the interval");
    now += 1;
    s.beatLease(now);
    assert.equal(JSON.parse(fs.readFileSync(cfg.paths.ownerLease, "utf8")).heartbeat_ms, now);
    fs.writeFileSync(cfg.paths.ownerLease, JSON.stringify({ host_id: "intruder", heartbeat_ms: 5 }));
    now += fleet.LEASE_HEARTBEAT_MS;
    s.beatLease(now);
    assert.equal(JSON.parse(fs.readFileSync(cfg.paths.ownerLease, "utf8")).host_id, "intruder", "another host's lease is never overwritten");
    assert.equal(eventsOf(cfg, "FLEET_LEASE_LOST").length, 1);
    s.releaseLock();
  });

  test("the dry-run plan names the lease path", () => {
    const cfg = fleet.resolveConfig({ root: mkTmp(), fleet: [fake("alpha")], tunables: FAST });
    assert.equal(fleet.buildPlan(cfg, cleanEnv()).paths.owner_lease, "state/paper/fleet_owner.json");
  });
});
