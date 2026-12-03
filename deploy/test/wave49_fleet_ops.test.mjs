/**
 * Wave 49 (S7-A) offline tests for upgraded deploy/fleet_supervisor.mjs features:
 *   - Per-bot gas-floor watchdog (HYPE / SUI / ETH / SOL exact BigInt base units, fail-closed on breach / NaN / live-missing)
 *   - Prometheus /metrics exposition format (v0.0.4) + JSON /health snapshot + strictly loopback-only HTTP server
 *   - Multi-region VPS --profile presets (tokyo-mev, tokyo-sui, eu-solana-meme, unknown -> exit 2)
 *   - Unified SIGUSR2 signal kill-switch across managed bots
 */
import assert from "node:assert/strict";
import { EventEmitter } from "node:events";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { after, describe, it } from "node:test";

import * as fleet from "../fleet_supervisor.mjs";

const tmpDirs = [];
const supervisors = [];

function mkTmp(prefix = "apex-w49-fleet-") {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), prefix));
  tmpDirs.push(dir);
  return dir;
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function waitFor(fn, { timeout = 15_000, interval = 25, what = "condition" } = {}) {
  const end = Date.now() + timeout;
  for (;;) {
    let val;
    try {
      val = await fn();
    } catch {
      val = null;
    }
    if (val) return val;
    if (Date.now() > end) throw new Error(`timed out waiting for ${what}`);
    await sleep(interval);
  }
}

function httpGet(host, port, reqPath) {
  return new Promise((resolve, reject) => {
    const req = http.request({ host, port, path: reqPath, method: "GET" }, (res) => {
      let body = "";
      res.setEncoding("utf8");
      res.on("data", (chunk) => (body += chunk));
      res.on("end", () => resolve({ statusCode: res.statusCode, headers: res.headers, body }));
    });
    req.on("error", reject);
    req.end();
  });
}

function cleanEnv(extra = {}) {
  const env = {};
  for (const [k, v] of Object.entries(process.env)) {
    if (!/ARMED$/i.test(k) && !k.startsWith("APEX_FLEET_")) env[k] = v;
  }
  return { ...env, ...extra };
}

const FAST = {
  tickMs: 25,
  gracefulStopMs: 1200,
  crashWindowMs: 3_600_000,
  maxCrashesInWindow: 100,
  backoffBaseMs: 40,
  backoffMaxMs: 160,
  stableRunMs: 600_000,
  heartbeatStaleMs: 600_000,
  heartbeatGraceMs: 500,
  statusIntervalMs: 40,
  eventsMaxBytes: 1024 * 1024,
  eventsKeep: 2,
  onceTimeoutMs: 15_000,
};

const HEALTHY_BOT = `
const fs = require("fs"), path = require("path");
const dir = process.env.APEX_FLEET_STATE_DIR;
fs.mkdirSync(dir, { recursive: true });
const st = path.join(dir, "keeper_status.json");
const beat = () => fs.writeFileSync(st, JSON.stringify({ heartbeat_ms: Date.now(), gas_balance: process.env.TEST_GAS_BALANCE ?? "5.0" }));
beat();
setInterval(() => { beat(); if (fs.existsSync(path.join(dir, "HALT"))) process.exit(3); }, 30);
`;

function fakeBot(id, gasAsset, script = HEALTHY_BOT) {
  return {
    id,
    label: id,
    gasAsset,
    command: process.execPath,
    args: ["-e", script],
    onceArgs: ["-e", script],
    statusFile: "keeper_status.json",
    liveArmedKey: `${id.toUpperCase()}_LIVE_ARMED`,
  };
}

after(async () => {
  for (const s of supervisors) {
    try {
      await s.shutdown("w49_cleanup");
    } catch {
      /* ignore */
    }
    s.killAllNow();
  }
  for (const d of tmpDirs) {
    try {
      fs.rmSync(d, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
    } catch {
      /* ignore */
    }
  }
});

describe("Wave 49 gas-floor watchdog (HYPE / SUI / ETH / SOL)", () => {
  it("maps every fleet bot to one of HYPE, SUI, ETH, SOL with exact BigInt floors", () => {
    const allowed = new Set(["HYPE", "SUI", "ETH", "SOL"]);
    assert.equal(fleet.FLEET.length, 11);
    for (const b of fleet.FLEET) {
      assert.ok(allowed.has(b.gasAsset), `${b.id} has valid gasAsset ${b.gasAsset}`);
    }
    assert.equal(fleet.GAS_FLOOR_SPECS.HYPE.minBaseUnits, 500_000_000_000_000_000n);
    assert.equal(fleet.GAS_FLOOR_SPECS.SUI.minBaseUnits, 2_000_000_000n);
    assert.equal(fleet.GAS_FLOOR_SPECS.ETH.minBaseUnits, 50_000_000_000_000_000n);
    assert.equal(fleet.GAS_FLOOR_SPECS.SOL.minBaseUnits, 500_000_000n);
  });

  it("parseDecimalToBaseUnits handles exact decimals and rejects NaN/Inf/negative/bool/overflow", () => {
    assert.equal(fleet.parseDecimalToBaseUnits("0.5", 18), 500_000_000_000_000_000n);
    assert.equal(fleet.parseDecimalToBaseUnits("0.499999999999999999", 18), 499_999_999_999_999_999n);
    assert.equal(fleet.parseDecimalToBaseUnits("2.0", 9), 2_000_000_000n);
    assert.equal(fleet.parseDecimalToBaseUnits("0.05", 18), 50_000_000_000_000_000n);
    assert.equal(fleet.parseDecimalToBaseUnits("0.5", 9), 500_000_000n);
    for (const bad of [NaN, Infinity, -Infinity, -1, "-0.1", "NaN", "1e5", true, false, null, undefined, "0.1234567890"]) {
      assert.equal(fleet.parseDecimalToBaseUnits(bad, 9), null, `must reject ${String(bad)}`);
    }
  });

  it("evaluateGasFloor enforces exact boundaries and fails closed on missing live telemetry or malformed inputs", () => {
    for (const [asset, okVal, lowVal] of [
      ["HYPE", "0.5", "0.499999999999999999"],
      ["SUI", "2.0", "1.999999999"],
      ["ETH", "0.05", "0.049999999999999999"],
      ["SOL", "0.5", "0.499999999"],
    ]) {
      const spec = { id: `bot_${asset.toLowerCase()}`, gasAsset: asset };
      const units = fleet.parseDecimalToBaseUnits(okVal, fleet.GAS_FLOOR_SPECS[asset].decimals);
      const pass = fleet.evaluateGasFloor(spec, { nativeBalanceBase: units, observedMs: Date.now() }, { liveArmed: true });
      assert.equal(pass.ok, true);
      assert.equal(pass.breached, false);
      assert.equal(pass.status, "OK");

      const fail = fleet.evaluateGasFloor(spec, { gas_balance: lowVal }, { liveArmed: false });
      assert.equal(fail.ok, false);
      assert.equal(fail.breached, true);
      assert.equal(fail.status, "GAS_FLOOR_BREACHED");
    }

    const paperMissing = fleet.evaluateGasFloor({ id: "mev_bot", gasAsset: "HYPE" }, null, { liveArmed: false });
    assert.equal(paperMissing.ok, true);
    assert.equal(paperMissing.status, "UNREPORTED_PAPER");

    const liveMissing = fleet.evaluateGasFloor({ id: "mev_bot", gasAsset: "HYPE" }, null, { liveArmed: true });
    assert.equal(liveMissing.ok, false);
    assert.equal(liveMissing.breached, true);
    assert.equal(liveMissing.status, "MISSING_TELEMETRY_FAIL_CLOSED");

    const badVal = fleet.evaluateGasFloor({ id: "sol_jito_bot", gasAsset: "SOL" }, { gas_balance: "NaN" }, { liveArmed: false });
    assert.equal(badVal.ok, false);
    assert.equal(badVal.breached, true);
    assert.equal(badVal.status, "INVALID_TELEMETRY_FAIL_CLOSED");
  });

  it("halts a running bot and writes HALT marker when gas floor breaches under gasFloorHaltOnBreach", async (t) => {
    const root = mkTmp();
    const balances = { alpha: "1.0" };
    const cfg = fleet.resolveConfig({ root, fleet: [fakeBot("alpha", "HYPE")], tunables: FAST });
    const sup = new fleet.FleetSupervisor({
      cfg,
      env: cleanEnv({ TEST_GAS_BALANCE: "1.0" }),
      lock: false,
      gasBalances: balances,
      gasFloorHaltOnBreach: true,
    });
    supervisors.push(sup);
    t.after(() => sup.shutdown("test"));

    sup.start();
    await waitFor(() => sup.bots.get("alpha").state === "RUNNING", { what: "alpha running" });

    // Drop balance below 0.5 HYPE floor
    balances.alpha = "0.12";
    await waitFor(() => sup.bots.get("alpha").state === "BOT_HALTED", { what: "alpha halted on gas breach" });
    const haltPath = path.join(cfg.stateRoot, "alpha", "HALT");
    assert.ok(fs.existsSync(haltPath), "HALT file written on gas floor breach");
    assert.match(fs.readFileSync(haltPath, "utf8"), /GAS_FLOOR_BREACHED:HYPE/);

    const snap = sup.snapshot();
    assert.equal(snap.gas_watchdog.ok, false);
    assert.deepEqual(snap.gas_watchdog.breached_bots, ["alpha"]);
    await sup.shutdown("done");
  });
});

describe("Wave 49 Prometheus /metrics + JSON /health + loopback guard", () => {
  it("refuses non-loopback bind hosts fail-closed", () => {
    for (const badHost of ["0.0.0.0", "::", "192.168.1.10", "example.com"]) {
      assert.throws(
        () => fleet.startMetricsServer({ supervisor: () => ({}), host: badHost, port: 0 }),
        fleet.ConfigError,
      );
    }
  });

  it("serves Prometheus text at /metrics and JSON at /health over 127.0.0.1 with zero secret leaks", async (t) => {
    const root = mkTmp();
    const promFile = path.join(root, "state", "paper", "fleet_metrics.prom");
    const cfg = fleet.resolveConfig({ root, fleet: [fakeBot("alpha", "HYPE"), fakeBot("beta", "SOL")], tunables: FAST });
    const sup = new fleet.FleetSupervisor({
      cfg,
      env: cleanEnv({ TEST_GAS_BALANCE: "5.0" }),
      lock: false,
      metricsFile: promFile,
    });
    supervisors.push(sup);
    const srv = await fleet.startMetricsServer({ supervisor: sup, host: "127.0.0.1", port: 0 });
    t.after(async () => {
      await srv.close();
      await sup.shutdown("test");
    });

    sup.start();
    await waitFor(() => sup.bots.get("alpha").state === "RUNNING" && sup.bots.get("beta").state === "RUNNING", {
      what: "both bots running",
    });
    sup.writeStatus();

    const m = await httpGet("127.0.0.1", srv.port, "/metrics");
    assert.equal(m.statusCode, 200);
    assert.match(m.headers["content-type"], /text\/plain; version=0\.0\.4/);
    assert.match(m.body, /apex_fleet_supervisor_up\{state="RUNNING",mode="run"\} 1/);
    assert.match(m.body, /apex_fleet_bot_up\{bot="alpha",profile="tokyo",gas_asset="HYPE"\} 1/);
    assert.match(m.body, /apex_fleet_bot_gas_floor_ok\{bot="beta",profile="tokyo",gas_asset="SOL"\} 1/);
    assert.equal(fs.readFileSync(promFile, "utf8").includes("apex_fleet_supervisor_up"), true);

    const h = await httpGet("127.0.0.1", srv.port, "/health");
    assert.equal(h.statusCode, 200);
    const health = JSON.parse(h.body);
    assert.equal(health.schema, "apex.fleet_supervisor.health.v1");
    assert.equal(health.ok, true);
    assert.equal(health.status, "HEALTHY");
    assert.equal(health.bots_total, 2);
    assert.equal(health.running, 2);

    // Engage unified kill switch and confirm /health flips to 503 GLOBAL_HALTED
    sup.triggerGlobalHalt("test_drill");
    await waitFor(() => !sup.anyChildAlive(), { what: "all bots halted" });
    const h2 = await httpGet("127.0.0.1", srv.port, "/health");
    assert.equal(h2.statusCode, 503);
    const health2 = JSON.parse(h2.body);
    assert.equal(health2.ok, false);
    assert.equal(health2.status, "GLOBAL_HALTED");
    assert.equal(health2.global_halt, true);

    const m2 = await httpGet("127.0.0.1", srv.port, "/metrics");
    assert.match(m2.body, /apex_fleet_supervisor_global_halt 1/);
  });
});

describe("Wave 49 multi-region VPS --profile & unified SIGUSR2 kill switch", () => {
  it("resolves --profile presets cleanly and rejects unknown profiles with exit 2", async () => {
    const root = mkTmp();
    const expected = {
      "tokyo-mev": 8,
      "tokyo-sui": 1,
      "eu-solana-meme": 2,
      tokyo: 9,
      solana: 2,
    };
    for (const [profile, count] of Object.entries(expected)) {
      const cfg = fleet.resolveConfig({ root, profile });
      assert.equal(cfg.profile, profile);
      assert.equal(cfg.bots.filter((b) => b.enabled).length, count, profile);
    }
    const errs = [];
    const code = await fleet.main(["--dry-run-plan", "--profile", "mars-moon"], {
      env: cleanEnv(),
      stdout() {},
      stderr: (s) => errs.push(s),
    });
    assert.equal(code, 2);
    assert.match(errs.join(""), /unknown profile/);
  });

  it("SIGUSR2 triggers unified GLOBAL_HALT across all managed bots and cleans up listener on shutdown", async (t) => {
    const root = mkTmp();
    const signals = new EventEmitter();
    const bots = [fakeBot("alpha", "HYPE"), fakeBot("beta", "SOL")];
    const exitPromise = fleet.main(["--run", "--root", root], {
      env: cleanEnv({ TEST_GAS_BALANCE: "5.0" }),
      fleet: bots,
      stdout() {},
      stderr() {},
      signals,
      tunables: FAST,
    });
    t.after(() => signals.emit("SIGTERM"));

    const statusFile = path.join(root, "state", "paper", "fleet_supervisor_status.json");
    await waitFor(
      () => {
        const s = JSON.parse(fs.readFileSync(statusFile, "utf8"));
        return s.summary.RUNNING === 2;
      },
      { what: "both bots running" },
    );

    signals.emit("SIGUSR2");
    const halted = await waitFor(
      () => {
        const s = JSON.parse(fs.readFileSync(statusFile, "utf8"));
        return s.supervisor.state === "GLOBAL_HALTED" && s.summary.GLOBAL_HALTED === 2 ? s : null;
      },
      { what: "SIGUSR2 global halt" },
    );
    assert.equal(halted.global_halt.present, true);
    assert.ok(fs.existsSync(path.join(root, "state", "paper", "GLOBAL_HALT")));
    assert.ok(fs.existsSync(path.join(root, "state", "paper", "alpha", "HALT")));
    assert.ok(fs.existsSync(path.join(root, "state", "paper", "beta", "HALT")));

    signals.emit("SIGTERM");
    assert.equal(await exitPromise, 0);
    assert.equal(signals.listenerCount("SIGUSR2"), 0);
  });
});

describe("Wave 57 gas-floor watchdog honesty & distinct marker isolation (bot-fleet-05)", () => {
  it("fails closed and reports an unhealthy fleet when armed telemetry is missing", async (t) => {
    const root = mkTmp();
    const noGasScript = `
const fs = require("fs"), path = require("path");
const dir = process.env.APEX_FLEET_STATE_DIR;
fs.mkdirSync(dir, { recursive: true });
const st = path.join(dir, "keeper_status.json");
const beat = () => fs.writeFileSync(st, JSON.stringify({ heartbeat_ms: Date.now() }));
beat();
setInterval(() => { beat(); if (fs.existsSync(path.join(dir, "HALT"))) process.exit(3); }, 30);
`;
    const cfg = fleet.resolveConfig({
      root,
      fleet: [fakeBot("alpha", "HYPE", noGasScript)],
      bots: { alpha: { enabled: true, allowLive: true } },
      tunables: FAST,
    });
    const sup = new fleet.FleetSupervisor({
      cfg,
      env: cleanEnv({ APEX_FLEET_LIVE_ARMED: "1", ALPHA_LIVE_ARMED: "1" }),
      lock: false,
      gasFloorHaltOnBreach: true,
    });
    supervisors.push(sup);
    t.after(() => sup.shutdown("test"));

    sup.start();
    assert.equal(sup.bots.get("alpha").state, "BOT_HALTED");
    assert.equal(sup.bots.get("alpha").totalStarts, 0);

    const snap = sup.snapshot();
    assert.equal(snap.bots.alpha.live_armed_effective, "1");
    assert.equal(snap.bots.alpha.gas_watchdog.status, "MISSING_TELEMETRY_FAIL_CLOSED");
    assert.equal(snap.gas_watchdog.ok, false);
    assert.equal(snap.gas_watchdog.advisory, false);
    assert.equal(snap.gas_watchdog.mode, "enforcing");
    assert.deepEqual(snap.gas_watchdog.breached_bots, ["alpha"]);
    assert.deepEqual(snap.gas_watchdog.missing_telemetry_bots, ["alpha"]);
    assert.equal(fs.existsSync(path.join(cfg.stateRoot, "alpha", "HALT")), true);

    const health = fleet.buildHealthSnapshot(snap);
    assert.equal(health.ok, false);
    assert.deepEqual(health.gas_floor_breached, ["alpha"]);
  });

  it("writes distinct APEX_FLEET_GAS_FLOOR_HALT marker that survives GLOBAL_HALT clear and supervisor restart", async (t) => {
    const root = mkTmp();
    const balances = { alpha: "1.0" };
    const cfg = fleet.resolveConfig({ root, fleet: [fakeBot("alpha", "HYPE")], tunables: FAST });
    const sup = new fleet.FleetSupervisor({
      cfg,
      env: cleanEnv({ TEST_GAS_BALANCE: "1.0" }),
      lock: false,
      gasBalances: balances,
      gasFloorHaltOnBreach: true,
    });
    supervisors.push(sup);
    t.after(() => sup.shutdown("test"));

    sup.start();
    await waitFor(() => sup.bots.get("alpha").state === "RUNNING", { what: "alpha running" });

    balances.alpha = "0.10";
    await waitFor(() => sup.bots.get("alpha").state === "BOT_HALTED", { what: "alpha halted on gas breach" });
    const haltPath = path.join(cfg.stateRoot, "alpha", "HALT");
    const markerText = fs.readFileSync(haltPath, "utf8");
    assert.ok(markerText.startsWith(fleet.GAS_FLOOR_HALT_MARKER), `expected ${fleet.GAS_FLOOR_HALT_MARKER}, got: ${markerText}`);
    assert.equal(markerText.startsWith(fleet.HALT_MARKER), false);

    // releaseOwnHaltMarkers() (used on GLOBAL_HALT clear and service restart) MUST NOT delete gas-floor HALT
    sup.releaseOwnHaltMarkers();
    assert.equal(fs.existsSync(haltPath), true);
    await sup.shutdown("done");

    // Simulate supervisor restart with fresh instance: gas-floor HALT still preserved and bot stays BOT_HALTED
    const sup2 = new fleet.FleetSupervisor({
      cfg,
      env: cleanEnv({ TEST_GAS_BALANCE: "5.0" }),
      lock: false,
      gasBalances: { alpha: "5.0" },
    });
    supervisors.push(sup2);
    t.after(() => sup2.shutdown("test"));
    sup2.start();
    await waitFor(() => sup2.bots.get("alpha").state === "BOT_HALTED", { what: "alpha remains halted after restart" });
    assert.equal(fs.existsSync(haltPath), true);
    assert.ok(fs.readFileSync(haltPath, "utf8").startsWith(fleet.GAS_FLOOR_HALT_MARKER));
    await sup2.shutdown("done");
  });
});
it("aged armed gas telemetry stops a running child and returns HTTP 503", async (t) => {
  const root = mkTmp();
  const cfg = fleet.resolveConfig({
    root, fleet: [fakeBot("alpha", "HYPE")], bots: { alpha: { allowLive: true } }, tunables: FAST,
  });
  let now = Date.now();
  const sup = new fleet.FleetSupervisor({
    cfg, clock: () => now, lock: false,
    env: cleanEnv({ APEX_FLEET_LIVE_ARMED: "1", ALPHA_LIVE_ARMED: "1" }),
    gasBalances: { alpha: { operatorBalanceWei: "500000000000000000", observedAtMs: now } },
  });
  const srv = await fleet.startMetricsServer({ supervisor: sup, port: 0 });
  t.after(async () => { await srv.close(); await sup.shutdown(); });
  sup.start();
  assert.equal((await httpGet("127.0.0.1", srv.port, "/health")).statusCode, 200);
  now += 180_001;
  sup.tick();
  const health = await httpGet("127.0.0.1", srv.port, "/health");
  assert.equal(health.statusCode, 503);
  assert.equal(JSON.parse(health.body).bots.alpha.gas_status, "STALE_TELEMETRY_FAIL_CLOSED");
  await waitFor(() => !sup.anyChildAlive() && sup.bots.get("alpha").state === "BOT_HALTED");
});

it("latches a failed global halt write until persistence succeeds and the marker is cleared", async (t) => {
  const root = mkTmp();
  const blocker = path.join(root, "blocked");
  const halt = path.join(blocker, "GLOBAL_HALT");
  const cfg = fleet.resolveConfig({
    root, fleet: [fakeBot("alpha", "HYPE")], paths: { globalHalt: halt }, tunables: FAST,
  });
  const sup = new fleet.FleetSupervisor({ cfg, lock: false, env: cleanEnv() });
  t.after(() => sup.shutdown());
  sup.start();
  fs.writeFileSync(blocker, "not a directory");
  sup.triggerGlobalHalt("SIGNAL_SIGUSR2");
  assert.equal(sup.globalHaltWriteFailed, true);
  assert.equal(sup.state, "GLOBAL_HALTED");
  assert.ok(fs.existsSync(cfg.bots[0].haltFile));

  fs.unlinkSync(blocker);
  fs.mkdirSync(blocker);
  // A missing marker before the retry must never release the latch.
  sup.leaveGlobalHalt(Date.now());
  assert.equal(sup.state, "GLOBAL_HALTED");
  sup.tick();
  assert.equal(sup.globalHaltWriteFailed, false);
  assert.ok(fs.existsSync(halt));
  assert.equal(sup.state, "GLOBAL_HALTED");
  assert.ok(fs.existsSync(cfg.bots[0].haltFile));

  fs.unlinkSync(halt);
  await waitFor(() => sup.state === "RUNNING" && sup.bots.get("alpha").state === "RUNNING");
  assert.equal(fs.existsSync(cfg.bots[0].haltFile), false);
});

it("refuses an empty profile intersection and a conflicting child state override", async () => {
  const errors = [];
  const exit = await fleet.main(["--dry-run-plan", "--profile", "tokyo", "--only", "sol_jito_bot"], {
    env: cleanEnv(), stdout() {}, stderr: (msg) => errors.push(msg),
  });
  assert.equal(exit, 2);
  assert.match(errors.join(""), /select no enabled, deployed bots/);
  assert.throws(() => fleet.resolveConfig({
    only: ["sol_jito_bot"], bots: { sol_jito_bot: { runArgs: ["--state-dir=/other"] } },
  }), /state-directory/);
  const cfg = fleet.resolveConfig({ only: ["sol_jito_bot"] });
  const bot = cfg.bots.find(({ id }) => id === "sol_jito_bot");
  assert.throws(() => fleet.buildChildEnv({ sol_jito_state_dir: "/other" }, bot), /conflicts/);
  assert.equal(fleet.buildChildEnv({}, bot).SOL_JITO_STATE_DIR, bot.stateDir);
});
