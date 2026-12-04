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
import { spawn, spawnSync } from "node:child_process";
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
const bootMsNow = () => Math.round((Date.now() - os.uptime() * 1000) / 1000) * 1000;
/** This process's pid namespace as the supervisor records it, and one guaranteed to differ (a host vs a container). */
const NS = fleet.pidNamespace ? fleet.pidNamespace() : "nons:" + process.platform;
const OTHER_NS = NS === "pid:[4026500001]" ? "pid:[4026500002]" : "pid:[4026500001]";
/** A pid that no longer exists (ESRCH from here). */
const deadPid = () => spawnSync(process.execPath, ["-e", ""], { windowsHide: true }).pid;

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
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
function withTimeout(promise, ms, what) {
  let timer;
  return Promise.race([promise, new Promise((_, reject) => (timer = setTimeout(() => reject(new Error(`timed out: ${what}`)), ms)))]).finally(() => clearTimeout(timer));
}
function pidAlive(pid) {
  try {
    process.kill(pid, 0);
    return true;
  } catch (e) {
    return e.code === "EPERM";
  }
}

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
  const STALE = fleet.RECOVERY_STALE_MS + 30_000;

  test("a stale .recovery (owner dead, other boot, own pid, never written) is cleared by one start that exits 1; the next start takes the lock", async (ctx) => {
    const dead = deadPid();
    const owners = [
      undefined,
      "garbage",
      { pid: dead, pid_ns: NS, boot_id: bootIdNow() },
      { pid: process.pid, boot_id: "another-boot" },
      { pid: process.pid, pid_ns: NS, boot_id: bootIdNow() }, // P2-1: a restarted container reuses pid 1/7: our own pid is not a live owner
    ];
    for (const owner of owners) {
      const t = makeSup(ctx);
      plantRecovery(t, { owner, ageMs: STALE });
      let err = null;
      try {
        t.s.start();
      } catch (e) {
        err = e;
      }
      assert.ok(err instanceof fleet.LockError, JSON.stringify(owner));
      assert.equal(err.refused, false, "the clearing start exits 1 (systemd restarts it), never 2");
      assert.match(err.message, /cleared a stale supervisor lock recovery/);
      assert.ok(!fs.existsSync(recoveryOf(t)), "stale recovery removed");
      assert.ok(!fs.existsSync(lockOf(t)), "the clearing start never enters the critical section");
      assert.equal(eventsOf(t.cfg, "LOCK_RECOVERY_STALE_CLEARED").length, 1);
      const graves = fs.readdirSync(path.dirname(lockOf(t))).filter((n) => n.includes(".recovery.stale-"));
      assert.deepEqual(graves, [], "the renamed folder is deleted");
      const next = makeSup(ctx, { root: t.root });
      assert.doesNotThrow(() => next.s.start(), JSON.stringify(owner));
      assert.equal(JSON.parse(fs.readFileSync(lockOf(t), "utf8")).pid, process.pid);
      await next.s.shutdown();
    }
  });

  test("a fresh .recovery, or an old one whose owner still runs (here or in another pid namespace), is transient: exit 1, nothing removed", async (ctx) => {
    const live = spawn(process.execPath, ["-e", "setTimeout(() => {}, 60000)"], { stdio: "ignore", windowsHide: true });
    ctx.after(() => live.kill("SIGKILL"));
    for (const [owner, ageMs] of [
      [undefined, 1_000],
      [{ pid: live.pid, pid_ns: NS, boot_id: bootIdNow() }, STALE],
      [{ pid: deadPid(), pid_ns: OTHER_NS, boot_id: bootIdNow() }, STALE],
    ]) {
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

  test("P1-a race: B and C both judge the old .recovery stale; C's clearance never deletes B's new folder and C never enters", async (ctx) => {
    const root = mkTmp();
    const B = makeSup(ctx, { root, env: { APEX_FLEET_HOST_ID: "tokyo-1" } });
    const C = makeSup(ctx, { root, env: { APEX_FLEET_HOST_ID: "tokyo-1" } });
    plantRecovery(B, { owner: undefined, ageMs: STALE });
    const deadHolder = JSON.stringify({ pid: deadPid(), pid_ns: NS, boot_ms: bootMsNow(), boot_id: bootIdNow(), nonce: "dead" });
    fs.writeFileSync(lockOf(B), deadHolder);
    const rec = recoveryOf(B);
    const proto = Object.getPrototypeOf(C.s);
    let bNonce = null;
    // injected hook: C has judged the old folder stale; before C acts, B (which judged it stale too) clears it, exits 1,
    // restarts and is now inside its critical section holding a fresh .recovery
    C.s.staleRecovery = function (recovery) {
      const judged = proto.staleRecovery.call(this, recovery);
      assert.ok(judged, "C judged the old folder stale");
      assert.throws(() => B.s.start(), (e) => e instanceof fleet.LockError && e.refused === false && /cleared a stale/.test(e.message));
      bNonce = B.s.enterRecovery(recovery);
      return judged;
    };
    let err = null;
    try {
      C.s.start();
    } catch (e) {
      err = e;
    }
    assert.ok(bNonce, "the interleaving ran");
    assert.ok(err instanceof fleet.LockError && err.refused === false, "C exits 1 instead of entering the critical section");
    assert.equal(JSON.parse(fs.readFileSync(path.join(rec, "owner.json"), "utf8")).nonce, bNonce, "B's fresh .recovery survives C's clearance");
    assert.equal(fs.readFileSync(lockOf(B), "utf8"), deadHolder, "C never touched the lock");
    assert.deepEqual(fs.readdirSync(path.dirname(rec)).filter((n) => n.includes(".recovery.stale-")), [], "nothing left renamed away");
    // B finishes its critical section; B then starts for real and C (a restart) is refused by B's live lock
    B.s.leaveRecovery(rec, bNonce);
    assert.ok(!fs.existsSync(rec));
    assert.doesNotThrow(() => B.s.start());
    const C2 = makeSup(ctx, { root, env: { APEX_FLEET_HOST_ID: "tokyo-1" } });
    assert.throws(() => C2.s.start(), (e) => e instanceof fleet.LockError && e.refused === true && /another fleet supervisor is running/.test(e.message));
    await B.s.shutdown();
  });

  test("P1-a race: when B already cleared the stale .recovery, C's rename finds nothing and C exits 1 without entering", (ctx) => {
    const root = mkTmp();
    const B = makeSup(ctx, { root });
    const C = makeSup(ctx, { root });
    plantRecovery(B, { owner: undefined, ageMs: STALE });
    const proto = Object.getPrototypeOf(C.s);
    C.s.staleRecovery = function (recovery) {
      const judged = proto.staleRecovery.call(this, recovery);
      assert.throws(() => B.s.start(), (e) => e instanceof fleet.LockError && e.refused === false);
      return judged;
    };
    assert.throws(() => C.s.start(), (e) => e instanceof fleet.LockError && e.refused === false && /another start is clearing/.test(e.message));
    assert.ok(!fs.existsSync(lockOf(B)), "nobody entered the critical section on a clearance");
    assert.equal(readEvents(C.cfg).filter((e) => e.type === "LOCK_RECOVERY_STALE_CLEARED").length, 1, "cleared exactly once (by B)");
  });

  test("a .recovery or a lock of the wrong file type cannot be fixed by a restart: refused (exit-2 class)", (ctx) => {
    const t1 = makeSup(ctx);
    fs.mkdirSync(path.dirname(recoveryOf(t1)), { recursive: true });
    fs.writeFileSync(recoveryOf(t1), "a file, not a directory");
    const when = (Date.now() - STALE) / 1000;
    fs.utimesSync(recoveryOf(t1), when, when);
    assert.throws(() => t1.s.start(), (e) => e instanceof fleet.LockError && e.refused === true && /not a directory/.test(e.message));
    assert.ok(fs.existsSync(recoveryOf(t1)), "left for the owner to inspect");

    const t2 = makeSup(ctx);
    fs.mkdirSync(lockOf(t2), { recursive: true }); // the lock path is a directory
    assert.throws(() => t2.s.start(), (e) => e instanceof fleet.LockError && e.refused === true && /invalid file type or size/.test(e.message));
    assert.ok(!fs.existsSync(recoveryOf(t2)), "the recovery mutex is released");
  });

  test("a second live supervisor on the same root is still refused (exit-2 class)", async (ctx) => {
    const root = mkTmp();
    const a = makeSup(ctx, { root, env: { APEX_FLEET_HOST_ID: "tokyo-1" } });
    a.s.start();
    const b = makeSup(ctx, { root, env: { APEX_FLEET_HOST_ID: "tokyo-1" } });
    assert.throws(() => b.s.start(), (e) => e instanceof fleet.LockError && e.refused === true && /another fleet supervisor is running/.test(e.message));
    await a.s.shutdown();
  });

  test("--run exits 1 (restartable) for a recovery in progress, a cleared stale recovery or a lock I/O error", async () => {
    const root = makeStubTree(mkTmp());
    fs.mkdirSync(path.join(root, "state", "paper", "fleet_supervisor.lock.recovery"), { recursive: true });
    const r1 = await runMain(root, cleanEnv());
    assert.equal(r1.code, 1);
    assert.match(r1.err, /^fatal: supervisor lock recovery is in progress/m);

    const stale = path.join(root, "state", "paper", "fleet_supervisor.lock.recovery");
    const when = (Date.now() - STALE) / 1000;
    fs.utimesSync(stale, when, when);
    const r1b = await runMain(root, cleanEnv());
    assert.equal(r1b.code, 1);
    assert.match(r1b.err, /^fatal: cleared a stale supervisor lock recovery/m);
    assert.ok(!fs.existsSync(stale));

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
describe("review fixes: two supervisors on one key are impossible", () => {
  const lockOf = (t) => t.cfg.paths.lock;
  const leaseOf = (t) => t.cfg.paths.ownerLease;
  const writeLock = (t, body) => {
    fs.mkdirSync(path.dirname(lockOf(t)), { recursive: true });
    const text = typeof body === "string" ? body : JSON.stringify(body);
    fs.writeFileSync(lockOf(t), text);
    return text;
  };
  const writeLease = (t, lease) => {
    fs.mkdirSync(path.dirname(leaseOf(t)), { recursive: true });
    fs.writeFileSync(leaseOf(t), JSON.stringify({ schema: "apex.fleet_owner.v1", ...lease }));
  };
  const startErr = (t) => {
    try {
      t.s.start();
    } catch (e) {
      return e;
    }
    return null;
  };
  const childOf = (s, id = "alpha") => s.bots.get(id);

  test("P2-1: a lock naming our own pid (a restarted container reusing pid 1/7) is a dead holder and is taken over", async (ctx) => {
    const t = makeSup(ctx);
    writeLock(t, { pid: process.pid, pid_ns: NS, boot_ms: bootMsNow(), boot_id: bootIdNow(), started_ms: 1, nonce: "a-previous-incarnation" });
    assert.doesNotThrow(() => t.s.start());
    assert.equal(JSON.parse(fs.readFileSync(lockOf(t), "utf8")).nonce, t.s.lockNonce);
    await t.s.shutdown();
  });

  test("P1-b: a holder in another pid namespace (host vs container) is alive: refused, its lock file untouched", async (ctx) => {
    const dead = deadPid(); // ESRCH from here, as a host supervisor's pid is from inside a container
    const t = makeSup(ctx, { env: { APEX_FLEET_HOST_ID: "tokyo-1" } });
    const body = writeLock(t, { pid: dead, pid_ns: OTHER_NS, boot_ms: bootMsNow(), boot_id: bootIdNow(), started_ms: 1, nonce: "host" });
    writeLease(t, { host_id: "tokyo-1", boot_id: bootIdNow(), pid: dead, pid_ns: OTHER_NS, heartbeat_ms: Date.now() - 1_000 });
    const err = startErr(t);
    assert.ok(err instanceof fleet.LockError && err.refused === true, String(err));
    assert.match(err.message, /another pid namespace/);
    assert.equal(fs.readFileSync(lockOf(t), "utf8"), body, "the live owner keeps its lock file");

    // without any lease naming it: still alive (cannot be probed)
    fs.unlinkSync(leaseOf(t));
    const t2 = makeSup(ctx, { root: t.root, env: { APEX_FLEET_HOST_ID: "tokyo-1" } });
    assert.throws(() => t2.s.start(), (e) => e instanceof fleet.LockError && e.refused === true && /another pid namespace/.test(e.message));
    assert.equal(fs.readFileSync(lockOf(t), "utf8"), body);

    // the lease names that holder and its heartbeat is older than 3 x LEASE_HEARTBEAT_MS: a crashed container, taken over
    writeLease(t, { host_id: "tokyo-1", boot_id: bootIdNow(), pid: dead, pid_ns: OTHER_NS, heartbeat_ms: Date.now() - fleet.LEASE_STALE_MS - 5_000 });
    const t3 = makeSup(ctx, { root: t.root, env: { APEX_FLEET_HOST_ID: "tokyo-1" } });
    assert.doesNotThrow(() => t3.s.start());
    const lock = JSON.parse(fs.readFileSync(lockOf(t), "utf8"));
    assert.equal(lock.pid_ns, NS, "our lock records our pid namespace");
    assert.equal(JSON.parse(fs.readFileSync(leaseOf(t), "utf8")).pid_ns, NS, "and so does the lease");
    await t3.s.shutdown();
  });

  test("P1-b: the lease is checked read-only BEFORE a dead holder's lock is unlinked", (ctx) => {
    const t = makeSup(ctx, { env: { APEX_FLEET_HOST_ID: "frankfurt-1" } });
    const body = writeLock(t, { pid: deadPid(), pid_ns: NS, boot_ms: bootMsNow(), boot_id: bootIdNow(), started_ms: 1, nonce: "tokyo" });
    writeLease(t, { host_id: "tokyo-1", boot_id: "tokyo-boot", pid: 4242, heartbeat_ms: Date.now() });
    const err = startErr(t);
    assert.ok(err instanceof fleet.LockError && err.refused === true);
    assert.match(err.message, /leased to fleet host "tokyo-1"/);
    assert.equal(fs.readFileSync(lockOf(t), "utf8"), body, "the owner's lock file is never unlinked by a refused host");
    assert.equal(JSON.parse(fs.readFileSync(leaseOf(t), "utf8")).host_id, "tokyo-1");
  });

  test("P2-3: generic host ids are refused with a clear message", (ctx) => {
    for (const id of ["localhost", "Ubuntu", "debian", "apex-server", "localhost.localdomain"]) {
      const t = makeSup(ctx, { env: { APEX_FLEET_HOST_ID: id } });
      const err = startErr(t);
      assert.ok(err instanceof fleet.LockError && err.refused === true, id);
      assert.match(err.message, /generic default shared by many machines/);
      assert.ok(!fs.existsSync(lockOf(t)), "lock released");
      assert.ok(!fs.existsSync(leaseOf(t)), "no lease written");
    }
    assert.throws(() => fleet.fleetHostId({ APEX_FLEET_HOST_ID: "LOCALHOST" }), /generic/);
    assert.equal(fleet.fleetHostId({ APEX_FLEET_HOST_ID: "tokyo-1" }), "tokyo-1");
  });

  test("P2-3: same host id, another boot, fresh heartbeat: exit 1 and retry; a silent or cleanly stopped lease is taken over", async (ctx) => {
    const t = makeSup(ctx, { env: { APEX_FLEET_HOST_ID: "tokyo-1" } });
    writeLease(t, { host_id: "tokyo-1", boot_id: "a-sibling-boot", pid: 4242, pid_ns: NS, heartbeat_ms: Date.now() - 1_000 });
    const err = startErr(t);
    assert.ok(err instanceof fleet.LockError, String(err));
    assert.equal(err.refused, false, "a live sibling (or a reboot moments ago) is retried, exit 1");
    assert.match(err.message, /refreshed \d+ s ago by another boot/);
    assert.ok(!fs.existsSync(lockOf(t)), "lock released");
    assert.equal(JSON.parse(fs.readFileSync(leaseOf(t), "utf8")).boot_id, "a-sibling-boot", "the sibling's lease is never overwritten");

    for (const lease of [
      { host_id: "tokyo-1", boot_id: "a-sibling-boot", pid: 4242, heartbeat_ms: Date.now() - fleet.LEASE_STALE_MS - 5_000 },
      { host_id: "tokyo-1", boot_id: "a-sibling-boot", pid: 4242, heartbeat_ms: Date.now() - 1_000, stopped_ms: Date.now() - 1_000 },
    ]) {
      const n = makeSup(ctx, { env: { APEX_FLEET_HOST_ID: "tokyo-1" } });
      writeLease(n, lease);
      assert.doesNotThrow(() => n.s.start(), JSON.stringify(lease));
      assert.equal(JSON.parse(fs.readFileSync(leaseOf(n), "utf8")).previous_boot_id, "a-sibling-boot");
      await n.s.shutdown();
      assert.ok(Number.isFinite(JSON.parse(fs.readFileSync(leaseOf(n), "utf8")).stopped_ms), "a clean shutdown marks the lease stopped");
    }

    const root = makeStubTree(mkTmp());
    const paper = path.join(root, "state", "paper");
    fs.mkdirSync(paper, { recursive: true });
    fs.writeFileSync(path.join(paper, "fleet_owner.json"), JSON.stringify({ schema: "apex.fleet_owner.v1", host_id: "tokyo-1", boot_id: "a-sibling-boot", pid: 4242, heartbeat_ms: Date.now() }));
    const r = await runMain(root, cleanEnv({ APEX_FLEET_HOST_ID: "tokyo-1" }));
    assert.equal(r.code, 1);
    assert.match(r.err, /^fatal: the lease of fleet host "tokyo-1" was refreshed/m);
  });

  test("P2-6: boot_ms boot ids (no kernel boot id) match within ±2 s, kernel boot ids exactly", () => {
    assert.ok(fleet.sameBootId("boot_ms:1000000", "boot_ms:1002000"));
    assert.ok(fleet.sameBootId("boot_ms:1002000", "boot_ms:1000000"));
    assert.ok(!fleet.sameBootId("boot_ms:1000000", "boot_ms:1003000"));
    assert.ok(fleet.sameBootId("0f6c8d0e-1111-2222-3333-444455556666", "0f6c8d0e-1111-2222-3333-444455556666"));
    assert.ok(!fleet.sameBootId("0f6c8d0e-1111-2222-3333-444455556666", "0f6c8d0e-1111-2222-3333-444455556667"));
    assert.ok(!fleet.sameBootId("boot_ms:1000000", "0f6c8d0e-1111-2222-3333-444455556666"));
    assert.ok(!fleet.sameBootId(undefined, "boot_ms:1"));
  });

  test("backstop: the lock body replaced mid-run -> LOCK_LOST, every child stopped, exit 2, the new holder's lock untouched", async (ctx) => {
    const t = makeSup(ctx, { env: { APEX_FLEET_HOST_ID: "tokyo-1" } });
    t.s.start();
    const bot = childOf(t.s);
    await waitFor(() => bot.alive() && bot.child.pid, { what: "alpha running" });
    const pid = bot.child.pid;
    const foreign = JSON.stringify({ pid: 4242, pid_ns: OTHER_NS, boot_ms: bootMsNow(), boot_id: bootIdNow(), nonce: "the-other-supervisor" });
    fs.writeFileSync(lockOf(t), foreign);
    await waitFor(() => t.s.fatal, { what: "LOCK_LOST" });
    const fatal = await t.s.fatalDone;
    assert.equal(fatal.type, "LOCK_LOST");
    assert.equal(fatal.exitCode, 2);
    assert.ok(await waitFor(() => !pidAlive(pid), { timeout: 5_000, what: "child gone" }), "the child was stopped");
    assert.equal(t.s.state, "STOPPED");
    assert.equal(eventsOf(t.cfg, "LOCK_LOST").length, 1);
    assert.equal(eventsOf(t.cfg, "LOCK_LOST")[0].reason, "foreign");
    assert.equal(fs.readFileSync(lockOf(t), "utf8"), foreign, "the other supervisor's lock is never unlinked");
  });

  test("backstop: --run whose lock file is unlinked mid-run (a container cleared it) stops every bot and exits 2", async () => {
    const root = makeStubTree(mkTmp());
    const signals = new EventEmitter();
    const errs = [];
    const run = fleet.main(["--run", "--root", root, "--only", "mev_bot"], { env: cleanEnv({ APEX_FLEET_HOST_ID: "tokyo-1" }), stdout() {}, stderr: (s) => errs.push(s), signals, tunables: FAST });
    const lock = path.join(root, "state", "paper", "fleet_supervisor.lock");
    const status = path.join(root, "state", "paper", "fleet_supervisor_status.json");
    try {
      await waitFor(() => fs.existsSync(lock), { what: "lock taken" });
      const pid = await waitFor(() => JSON.parse(fs.readFileSync(status, "utf8")).bots.mev_bot.pid, { what: "mev_bot pid" });
      fs.unlinkSync(lock);
      const code = await withTimeout(run, 20_000, "exit after LOCK_LOST");
      assert.equal(code, 2);
      assert.match(errs.join(""), /^refused: LOCK_LOST/m);
      assert.ok(await waitFor(() => !pidAlive(pid), { timeout: 5_000, what: "bot gone" }), "the bot was stopped");
      assert.equal(signals.listenerCount("SIGTERM"), 0, "signal handlers removed");
    } finally {
      signals.emit("SIGTERM");
    }
  });

  test("P2-4: FLEET_LEASE_LOST fails closed: every child stopped, exit 2, the other lease never overwritten", async (ctx) => {
    let offset = 0;
    const cfg = fleet.resolveConfig({ root: mkTmp(), fleet: [fake("alpha")], tunables: FAST });
    const s = new fleet.FleetSupervisor({ cfg, env: cleanEnv({ APEX_FLEET_HOST_ID: "tokyo-1" }), lock: true, clock: () => Date.now() + offset });
    supervisors.push(s);
    ctx.after(async () => {
      await s.shutdown("test_cleanup");
      s.killAllNow();
    });
    s.start();
    const bot = childOf(s);
    await waitFor(() => bot.alive() && bot.child.pid, { what: "alpha running" });
    const pid = bot.child.pid;
    const intruder = JSON.stringify({ schema: "apex.fleet_owner.v1", host_id: "frankfurt-1", boot_id: "x", pid: 7, heartbeat_ms: Date.now() });
    fs.writeFileSync(cfg.paths.ownerLease, intruder);
    offset = fleet.LEASE_HEARTBEAT_MS + 1_000;
    await waitFor(() => s.fatal, { what: "FLEET_LEASE_LOST" });
    const fatal = await s.fatalDone;
    assert.equal(fatal.type, "FLEET_LEASE_LOST");
    assert.equal(fatal.exitCode, 2);
    assert.ok(await waitFor(() => !pidAlive(pid), { timeout: 5_000, what: "child gone" }), "the child was stopped");
    assert.equal(s.state, "STOPPED");
    assert.equal(fs.readFileSync(cfg.paths.ownerLease, "utf8"), intruder, "never overwritten");
    assert.ok(!fs.existsSync(cfg.paths.lock), "our own lock is released");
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
    assert.equal(lease.pid_ns, NS);
    assert.equal(lease.lock_nonce, t.s.lockNonce);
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
    assert.equal(s.fatal.type, "FLEET_LEASE_LOST", "fails closed (exit 2)");
    await s.fatalDone;
    s.releaseLock();
  });

  test("a lease rewritten by another run under the same host id (other pid or lock nonce) is lost too", async (ctx) => {
    let now = 1_000_000;
    const cfg = fleet.resolveConfig({ root: mkTmp(), fleet: [fake("alpha")], tunables: FAST });
    const s = new fleet.FleetSupervisor({ cfg, env: cleanEnv({ APEX_FLEET_HOST_ID: "tokyo-1" }), lock: true, clock: () => now });
    supervisors.push(s);
    ctx.after(async () => {
      await s.shutdown("test_cleanup");
      s.killAllNow();
    });
    s.acquireLock();
    const ours = JSON.parse(fs.readFileSync(cfg.paths.ownerLease, "utf8"));
    const theirs = JSON.stringify({ ...ours, pid: ours.pid + 1, lock_nonce: "another-run" });
    fs.writeFileSync(cfg.paths.ownerLease, theirs);
    now += fleet.LEASE_HEARTBEAT_MS;
    s.beatLease(now);
    assert.equal(s.fatal && s.fatal.type, "FLEET_LEASE_LOST");
    assert.equal(fs.readFileSync(cfg.paths.ownerLease, "utf8"), theirs);
    await s.fatalDone;
  });

  test("the dry-run plan names the lease path", () => {
    const cfg = fleet.resolveConfig({ root: mkTmp(), fleet: [fake("alpha")], tunables: FAST });
    assert.equal(fleet.buildPlan(cfg, cleanEnv()).paths.owner_lease, "state/paper/fleet_owner.json");
  });
});
