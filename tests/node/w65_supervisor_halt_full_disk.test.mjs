/**
 * W65 (Lane B): deploy/fleet_supervisor.mjs halts that survive a full disk, and alerts that leave the host.
 *
 *   node --test tests/node/w65_supervisor_halt_full_disk.test.mjs
 *
 * R-082 (FLEET-3): a SIGUSR2 halt on a full disk lived only in memory; after a restart inside the full-disk window the bots ran
 * again. Now an EMPTY GLOBAL_HALT / per-bot HALT (O_CREAT|O_EXCL, no data block) lands when the payload write fails.
 * R-062 (DAY2-1) / N-003: an optional ntfy alert that repeats while a problem stays open, an optional outside dead-man ping,
 * and the clock_drift.json alarm read by the supervisor. All off by default; fetch is mocked, no network.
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
  for (const d of tmpDirs) {
    try {
      fs.rmSync(d, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
    } catch {
      /* a dying child may still hold a file: harmless */
    }
  }
});

const test = (name, fn) => it(name, { timeout: 60_000 }, fn);
const TOPIC = "https://ntfy.invalid/apex-fleet-topic-7f3a9c";
const TOKEN = "tk_w65_test_value_0123456789";
const HB = "https://hc.invalid/ping/0d1c2b3a";

function mkTmp() {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), "apex-fleet-w65-"));
  tmpDirs.push(d);
  return d;
}

function cleanEnv(extra = {}) {
  const env = {};
  for (const [k, v] of Object.entries(process.env)) if (!/ARMED$/i.test(k) && !k.startsWith("APEX_FLEET_") && k !== "APEX_CLOCK_DRIFT_STATUS") env[k] = v;
  return { APEX_FLEET_HOST_ID: "w65-host", APEX_CLOCK_DRIFT_STATUS: path.join(os.tmpdir(), "apex-w65-no-such-clock.json"), ...env, ...extra };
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

// a healthy dry-run bot: beats, and exits 3 the moment its HALT file exists (any content)
const HEALTHY = `
const fs = require("fs"), path = require("path");
const dir = process.env.APEX_FLEET_STATE_DIR;
const halt = path.join(dir, "HALT");
const status = path.join(dir, "keeper_status.json");
fs.mkdirSync(dir, { recursive: true });
const beat = () => fs.writeFileSync(status, JSON.stringify({ heartbeat_ms: Date.now(), mode: "DRY_RUN" }));
beat(); setInterval(() => { beat(); if (fs.existsSync(halt)) process.exit(3); }, 30);
`;

// beat = false: no heartbeat deadman (for tests that jump the supervisor's clock ahead of the child's)
const fake = (id, beat = true) => ({ id, label: id, command: process.execPath, args: ["-e", HEALTHY], onceArgs: ["-e", HEALTHY], ...(beat ? { statusFile: "keeper_status.json" } : {}), liveArmedKey: `${id.toUpperCase()}_LIVE_ARMED` });

function makeSup({ root = mkTmp(), env = {}, ids = ["alpha"], clock = Date.now, fetchImpl, beat = true } = {}) {
  const cfg = fleet.resolveConfig({ root, fleet: ids.map((id) => fake(id, beat)), tunables: FAST });
  const lines = [];
  const s = new fleet.FleetSupervisor({ cfg, env: cleanEnv(env), lock: true, clock, echo: (l) => lines.push(l), ...(fetchImpl ? { fetchImpl } : {}) });
  supervisors.push(s);
  const events = () => lines.map((l) => JSON.parse(l));
  return { s, cfg, root, lines, events };
}

async function waitFor(pred, ms = 10_000, what = "condition") {
  const t0 = Date.now();
  while (!pred()) {
    if (Date.now() - t0 > ms) throw new Error(`timed out waiting for ${what}`);
    await new Promise((r) => setTimeout(r, 20));
  }
}
const settle = (ms = 150) => new Promise((r) => setTimeout(r, ms));

/** Every fs.writeFileSync throws ENOSPC (as on a full disk); open/close/fstat still work, as for an empty file. */
function diskFull() {
  const orig = fs.writeFileSync;
  fs.writeFileSync = () => {
    throw Object.assign(new Error("ENOSPC: no space left on device, write"), { code: "ENOSPC" });
  };
  return () => {
    fs.writeFileSync = orig;
  };
}

function spyFetch(impl = async () => ({ ok: true, status: 200 })) {
  const calls = [];
  const f = (url, init) => {
    calls.push({ url, init });
    return impl(url, init);
  };
  return { f, calls };
}

const size = (p) => fs.statSync(p).size;

// ===============================================================================================================
describe("R-082: a halt requested on a full disk survives a restart", () => {
  test("ENOSPC on every write: SIGUSR2 halt lands an EMPTY GLOBAL_HALT and per-bot HALT; a restart stays GLOBAL_HALTED", async () => {
    const root = mkTmp();
    const { s, cfg, events } = makeSup({ root });
    s.start("run");
    await waitFor(() => s.bots.get("alpha").state === "RUNNING", 10_000, "alpha RUNNING");
    const restore = diskFull();
    try {
      s.triggerGlobalHalt("SIGNAL_SIGUSR2");
      assert.ok(fs.existsSync(cfg.paths.globalHalt), "GLOBAL_HALT is on disk although the payload write failed");
      assert.equal(size(cfg.paths.globalHalt), 0);
      assert.equal(s.globalHaltWriteFailed, false, "the empty file is the persisted halt");
      assert.equal(s.state, "GLOBAL_HALTED");
      const halt = cfg.bots[0].haltFile;
      assert.ok(fs.existsSync(halt), "the per-bot HALT landed too");
      assert.equal(size(halt), 0);
      const types = events().map((e) => e.type);
      assert.ok(types.includes("GLOBAL_HALT_WRITTEN_EMPTY"), types.join(","));
      assert.ok(events().some((e) => e.type === "BOT_HALT_WRITTEN" && e.empty === true && e.error === "ENOSPC"));
      assert.ok(!types.includes("GLOBAL_HALT_WRITE_FAILED"));
      // the process ends inside the full-disk window (systemctl restart, reboot, OOM)
      await s.shutdown("SIGNAL_SIGTERM");
    } finally {
      restore();
    }
    // space returns; systemd starts the supervisor again
    const { s: s2 } = makeSup({ root });
    s2.start("run");
    await settle(300);
    assert.equal(s2.state, "GLOBAL_HALTED", "the restarted fleet is still halted");
    assert.equal(s2.bots.get("alpha").alive(), false, "no bot was started");
    assert.ok(fs.existsSync(cfg.paths.globalHalt));
  });

  test("the GLOBAL_HALT text write fails but the empty fallback also fails: halted in memory, retried every tick", async () => {
    const { s, cfg, events } = makeSup();
    s.start("run");
    const origOpen = fs.openSync;
    const restore = diskFull();
    fs.openSync = (p, ...rest) => {
      if (path.basename(String(p)) === "GLOBAL_HALT") throw Object.assign(new Error("EACCES"), { code: "EACCES" });
      return origOpen(p, ...rest);
    };
    try {
      s.triggerGlobalHalt("SIGNAL_SIGUSR2");
      assert.equal(s.state, "GLOBAL_HALTED", "the in-memory halt holds");
      assert.equal(s.globalHaltWriteFailed, true);
      assert.equal(fs.existsSync(cfg.paths.globalHalt), false);
      assert.ok(events().some((e) => e.type === "GLOBAL_HALT_WRITE_FAILED" && e.error === "ENOSPC"), "the first error is reported");
    } finally {
      fs.openSync = origOpen;
      restore();
    }
    await waitFor(() => fs.existsSync(cfg.paths.globalHalt) && !s.globalHaltWriteFailed, 5_000, "the retry to land GLOBAL_HALT");
    assert.ok(fs.readFileSync(cfg.paths.globalHalt, "utf8").startsWith(fleet.HALT_MARKER), "once space returns the full text lands");
  });

  test("an empty GLOBAL_HALT (touch) is read as halted at start; an empty bot HALT holds that bot", async () => {
    const root = mkTmp();
    const { cfg } = makeSup({ root });
    fs.mkdirSync(path.dirname(cfg.paths.globalHalt), { recursive: true });
    fs.closeSync(fs.openSync(cfg.paths.globalHalt, "wx"));
    assert.deepEqual(fleet.probeFile(cfg.paths.globalHalt), { present: true, error: null });
    const { s } = makeSup({ root });
    s.start("run");
    await settle(200);
    assert.equal(s.state, "GLOBAL_HALTED");
    assert.equal(s.bots.get("alpha").alive(), false);
    const root2 = mkTmp();
    const { s: s2, cfg: cfg2 } = makeSup({ root: root2, ids: ["alpha", "beta"] });
    const betaHalt = cfg2.bots.find((b) => b.id === "beta").haltFile;
    fs.mkdirSync(path.dirname(betaHalt), { recursive: true });
    fs.closeSync(fs.openSync(betaHalt, "wx"));
    s2.start("run");
    await waitFor(() => s2.bots.get("alpha").state === "RUNNING", 10_000, "alpha RUNNING");
    await settle(200);
    assert.equal(s2.bots.get("beta").alive(), false, "an empty bot HALT holds the bot");
    assert.notEqual(s2.bots.get("beta").state, "RUNNING");
  });

  test("lifting GLOBAL_HALT releases the empty HALT this process wrote, never a foreign empty HALT", async () => {
    const { s, cfg } = makeSup({ ids: ["alpha", "beta"] });
    const alphaHalt = cfg.bots.find((b) => b.id === "alpha").haltFile;
    const betaHalt = cfg.bots.find((b) => b.id === "beta").haltFile;
    fs.mkdirSync(path.dirname(betaHalt), { recursive: true });
    fs.closeSync(fs.openSync(betaHalt, "wx")); // the owner's own empty HALT on beta
    s.start("run");
    await waitFor(() => s.bots.get("alpha").state === "RUNNING", 10_000, "alpha RUNNING");
    const restore = diskFull();
    try {
      s.triggerGlobalHalt("SIGNAL_SIGUSR2");
    } finally {
      restore();
    }
    assert.equal(size(alphaHalt), 0);
    fs.unlinkSync(cfg.paths.globalHalt);
    await waitFor(() => s.bots.get("alpha").state === "RUNNING", 10_000, "alpha resumes");
    assert.equal(fs.existsSync(alphaHalt), false, "our empty HALT was released");
    assert.ok(fs.existsSync(betaHalt), "the owner's empty HALT stays");
    assert.equal(s.bots.get("beta").alive(), false);
  });
});

// ===============================================================================================================
describe("R-062 / N-003: alerts leave the host, repeat while open, and never block a halt", () => {
  test("off by default: no fetch at all, and the alert env never reaches a child", async () => {
    const spy = spyFetch();
    const { s } = makeSup({ fetchImpl: spy.f });
    s.start("run");
    s.triggerGlobalHalt("TEST");
    await settle(300);
    assert.equal(spy.calls.length, 0);
    const spec = s.cfg.bots[0];
    const child = fleet.buildChildEnv({ APEX_FLEET_ALERT_URL: TOPIC, APEX_FLEET_NTFY_TOKEN: TOKEN, apex_fleet_heartbeat_url: HB, KEEP_ME: "1" }, spec);
    assert.equal(child.KEEP_ME, "1");
    for (const k of Object.keys(child)) assert.ok(!/ALERT_URL|NTFY_TOKEN|HEARTBEAT_URL/i.test(k), k);
  });

  test("an open GLOBAL_HALT is pushed at once, repeated on the timer, then cleared; topic and token never logged", async () => {
    let offset = 0;
    const spy = spyFetch();
    const root = mkTmp();
    const { s, cfg, lines } = makeSup({ root, beat: false, clock: () => Date.now() + offset, fetchImpl: spy.f, env: { APEX_FLEET_ALERT_URL: TOPIC, APEX_FLEET_NTFY_TOKEN: TOKEN } });
    fs.mkdirSync(path.dirname(cfg.paths.globalHalt), { recursive: true });
    fs.writeFileSync(cfg.paths.globalHalt, "owner stop\n");
    s.start("run");
    await waitFor(() => spy.calls.length === 1, 5_000, "first alert");
    const first = spy.calls[0];
    assert.equal(first.url, new URL(TOPIC).href);
    assert.equal(first.init.method, "POST");
    assert.equal(first.init.headers.Priority, "5");
    assert.equal(first.init.headers.Authorization, `Bearer ${TOKEN}`);
    assert.match(first.init.body, /w65-host/);
    assert.match(first.init.body, /NEW GLOBAL_HALT engaged/);
    offset += 5 * 60_000;
    await settle(200);
    assert.equal(spy.calls.length, 1, "no repeat before the interval");
    offset += 26 * 60_000;
    await waitFor(() => spy.calls.length === 2, 5_000, "the repeat");
    assert.match(spy.calls[1].init.body, /OPEN GLOBAL_HALT engaged/);
    fs.unlinkSync(cfg.paths.globalHalt);
    await waitFor(() => s.state === "RUNNING", 5_000, "halt lifted");
    offset += 2 * 60_000;
    await settle(200);
    assert.equal(spy.calls.length, 2, "no all-clear until nothing has been open for 5 minutes (anti-flap)");
    offset += 4 * 60_000;
    await waitFor(() => spy.calls.length === 3, 5_000, "all clear");
    assert.match(spy.calls[2].init.body, /all clear/);
    offset += 60 * 60_000;
    await settle(200);
    assert.equal(spy.calls.length, 3, "nothing open, nothing repeated");
    const logged = lines.join("") + fs.readFileSync(cfg.paths.events, "utf8");
    assert.ok(!logged.includes("apex-fleet-topic-7f3a9c") && !logged.includes(TOKEN), "topic / token never logged");
    assert.ok(logged.includes("ALERT_SENT"));
  });

  test("a throwing, failing or hanging alert never blocks or delays the halt", async () => {
    const cases = [
      ["throws", () => {
        throw new Error("sync boom");
      }],
      ["http503", async () => ({ ok: false, status: 503 })],
      ["hangs", () => new Promise(() => {})],
    ];
    for (const [name, impl] of cases) {
      const { s, cfg, events } = makeSup({ fetchImpl: impl, env: { APEX_FLEET_ALERT_URL: TOPIC, APEX_FLEET_HEARTBEAT_URL: HB } });
      s.start("run");
      await waitFor(() => s.bots.get("alpha").state === "RUNNING", 10_000, "alpha RUNNING");
      const t0 = Date.now();
      s.triggerGlobalHalt("SIGNAL_SIGUSR2");
      assert.ok(Date.now() - t0 < 1000, "the halt call returns at once");
      assert.ok(fs.readFileSync(cfg.paths.globalHalt, "utf8").startsWith(fleet.HALT_MARKER));
      assert.equal(s.state, "GLOBAL_HALTED");
      await waitFor(() => !s.bots.get("alpha").alive(), 10_000, "alpha stopped");
      const before = s.seq;
      await settle(200);
      assert.ok(s.seq >= before, "ticks keep running");
      assert.ok(!events().some((e) => e.type === "TICK_ERROR"), JSON.stringify(events().filter((e) => e.type === "TICK_ERROR")));
      if (name === "http503") assert.ok(events().some((e) => e.type === "ALERT_SEND_FAILED" && e.error === "HTTP_503"), name);
      if (name === "throws") assert.ok(events().some((e) => e.type === "ALERT_HEARTBEAT_FAILED"), name);
      await s.shutdown("test");
    }
  });

  test("outside dead-man: a GET to APEX_FLEET_HEARTBEAT_URL at start and every interval", async () => {
    let offset = 0;
    const spy = spyFetch();
    const { s } = makeSup({ beat: false, clock: () => Date.now() + offset, fetchImpl: spy.f, env: { APEX_FLEET_HEARTBEAT_URL: HB, APEX_FLEET_HEARTBEAT_EVERY_S: "300" } });
    s.start("run");
    await waitFor(() => spy.calls.length === 1, 5_000, "first ping");
    assert.equal(spy.calls[0].init.method, "GET");
    assert.equal(spy.calls[0].url, HB);
    offset += 60_000;
    await settle(150);
    assert.equal(spy.calls.length, 1);
    offset += 240_000;
    await waitFor(() => spy.calls.length === 2, 5_000, "second ping");
    assert.ok(spy.calls.every((c) => c.url === HB), "the alert topic is not configured, so only pings");
  });

  test("N-003: clock_drift.json is read; an alarm is logged and pushed", async () => {
    const dir = mkTmp();
    const file = path.join(dir, "clock_drift.json");
    const now = Date.now();
    const doc = (state, at = now) => JSON.stringify({ schema: "apex.clock_drift.v1", at_utc: new Date(at).toISOString(), mode: "watch", state, offset_s: "0.007", alarm_s: "0.005", gate_s: "0.050" });
    assert.equal(fleet.readClockDrift(path.join(dir, "absent.json"), now), null);
    fs.writeFileSync(file, doc("ok"));
    assert.deepEqual(fleet.readClockDrift(file, now), { state: "ok", alarm: false, offset_s: "0.007" });
    fs.writeFileSync(file, doc("ok", now - 40 * 60_000));
    assert.equal(fleet.readClockDrift(file, now).state, "STALE");
    fs.writeFileSync(file, "{not json");
    assert.equal(fleet.readClockDrift(file, now).state, "UNREADABLE");
    fs.writeFileSync(file, doc("alarm"));
    assert.deepEqual(fleet.readClockDrift(file, now), { state: "alarm", alarm: true, offset_s: "0.007" });
    const spy = spyFetch();
    const { s, events } = makeSup({ fetchImpl: spy.f, env: { APEX_FLEET_ALERT_URL: TOPIC, APEX_CLOCK_DRIFT_STATUS: file } });
    s.start("run");
    await waitFor(() => spy.calls.length >= 1, 5_000, "clock alert");
    assert.ok(events().some((e) => e.type === "CLOCK_DRIFT" && e.state === "alarm" && e.offset_s === "0.007"));
    assert.match(spy.calls[0].init.body, /clock alarm offset 0\.007s/);
    assert.equal(spy.calls[0].init.headers.Priority, "4");
  });

  test("review P2: a flapping problem cannot burn the ntfy quota; a reopening GLOBAL_HALT is always pushed as NEW", async () => {
    const spy = spyFetch();
    const { s } = makeSup({ fetchImpl: spy.f, env: { APEX_FLEET_ALERT_URL: TOPIC } }); // constructed, never started: alertTick driven by hand
    let open = new Map();
    s.alertConditions = () => new Map(open);
    let t = 2_000_000_000_000;
    for (let i = 0; i < 30; i++) { // a clock alarm flipping every minute for 30 minutes
      open = i % 2 === 0 ? new Map([["CLOCK", "clock alarm"]]) : new Map();
      s.alertTick(t);
      await settle(10);
      t += 60_000;
    }
    assert.ok(spy.calls.length <= 2, `flapping sent ${spy.calls.length} pushes`); // old code: 29
    const before = spy.calls.length;
    open = new Map([["GLOBAL_HALT", "GLOBAL_HALT engaged"]]);
    s.alertTick(t); await settle(10); t += 60_000;
    open = new Map(); s.alertTick(t); await settle(10); t += 60_000;
    open = new Map([["GLOBAL_HALT", "GLOBAL_HALT engaged"]]);
    s.alertTick(t); await settle(10);
    const halts = spy.calls.slice(before).filter((c) => /NEW GLOBAL_HALT/.test(c.init.body));
    assert.equal(halts.length, 2, "each GLOBAL_HALT that reopens is pushed as NEW");
    assert.equal(halts[1].init.headers.Priority, "5");
  });

  test("review P3: a URL with credentials is refused at config time; the host label is printable ASCII", () => {
    const c = fleet.fleetAlertConfig({ APEX_FLEET_ALERT_URL: "https://user:pass@ntfy.invalid/t", APEX_FLEET_HOST_ID: "tōkyo\n1" });
    assert.equal(c.url, null);
    assert.match(c.host, /^[\x20-\x7e]+$/);
  });
});
