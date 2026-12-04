/**
 * Wave 61 B10 PR2 (G5, Lane B): per-sleeve soak counters in deploy/fleet_supervisor.mjs status
 * (first_started_ms, restarts_total, last_exit_code, cumulative_uptime_ms, deadman_stops_total).
 *
 *   node --test tests/node/wave61_b10_fleet_supervisor_counters.test.mjs
 *
 * Real lightweight `node -e` children inside os.tmpdir(); no network, no repository state, nothing armed.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { after, describe, it } from "node:test";

import * as fleet from "../../deploy/fleet_supervisor.mjs";

const supervisors = [];
const tmpDirs = [];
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

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
async function waitFor(fn, what, timeout = 20_000) {
  const end = Date.now() + timeout;
  for (;;) {
    const v = await fn();
    if (v) return v;
    if (Date.now() > end) throw new Error(`timed out waiting for ${what}`);
    await sleep(20);
  }
}

const FAST = {
  tickMs: 20, gracefulStopMs: 1500, crashWindowMs: 3_600_000, maxCrashesInWindow: 100, backoffBaseMs: 40,
  backoffMaxMs: 160, stableRunMs: 600_000, heartbeatStaleMs: 600_000, heartbeatGraceMs: 300, statusIntervalMs: 50,
  eventsMaxBytes: 1024 * 1024, eventsKeep: 3, onceTimeoutMs: 20_000,
};
const PRELUDE = `
const fs = require("fs"), path = require("path");
const dir = process.env.APEX_FLEET_STATE_DIR;
const status = path.join(dir, "keeper_status.json");
fs.mkdirSync(dir, { recursive: true });
const beat = () => fs.writeFileSync(status, JSON.stringify({ heartbeat_ms: Date.now() }));
`;
const SCRIPTS = {
  healthy: `${PRELUDE} beat(); setInterval(beat, 30);`,
  crashAfter150: "setTimeout(() => process.exit(7), 150);",
  staleHeartbeat: `${PRELUDE} beat(); setInterval(() => {}, 1000);`,
};
const fake = (id, script) => ({
  id, label: id, command: process.execPath, args: ["-e", script], onceArgs: ["-e", script],
  statusFile: "keeper_status.json", liveArmedKey: `${id.toUpperCase()}_LIVE_ARMED`,
});
const cleanEnv = () => Object.fromEntries(Object.entries(process.env).filter(([k]) => !/ARMED$/i.test(k) && !k.startsWith("APEX_FLEET_")));

function makeSup(ctx, table, tunables = {}) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "apex-fleet-g5-"));
  tmpDirs.push(root);
  const cfg = fleet.resolveConfig({ root, fleet: table, tunables: { ...FAST, ...tunables } });
  const s = new fleet.FleetSupervisor({ cfg, env: cleanEnv(), lock: false });
  supervisors.push(s);
  ctx.after(async () => {
    await s.shutdown("test_cleanup");
    s.killAllNow();
  });
  return { s, cfg };
}
const readBots = (cfg) => JSON.parse(fs.readFileSync(cfg.paths.status, "utf8")).bots;

describe("G5 supervisor soak counters", () => {
  it("a fresh healthy sleeve: started once, no restarts, uptime accumulates while running", { timeout: 60_000 }, async (ctx) => {
    const t = makeSup(ctx, [fake("alpha", SCRIPTS.healthy)]);
    t.s.start();
    const first = await waitFor(() => {
      const b = fs.existsSync(t.cfg.paths.status) && readBots(t.cfg).alpha;
      return b && b.state === "RUNNING" && b.cumulative_uptime_ms > 0 ? b : null;
    }, "running status");
    assert.equal(first.restarts_total, 0);
    assert.equal(first.last_exit_code, null);
    assert.equal(first.deadman_stops_total, 0);
    assert.equal(first.first_started_ms, first.started_ms);
    assert.ok(Number.isSafeInteger(first.first_started_ms));
    const later = await waitFor(() => {
      const b = readBots(t.cfg).alpha;
      return b.cumulative_uptime_ms >= first.cumulative_uptime_ms + 200 ? b : null;
    }, "uptime to grow");
    assert.ok(later.cumulative_uptime_ms >= later.uptime_ms);
    assert.equal(later.first_started_ms, first.first_started_ms);
    assert.equal(later.live_armed_effective, "0");
  });

  it("restarts increment, the exit code is kept and completed runtimes accumulate across restarts", { timeout: 60_000 }, async (ctx) => {
    const t = makeSup(ctx, [fake("bravo", SCRIPTS.crashAfter150)]);
    t.s.start();
    await waitFor(() => t.s.bots.get("bravo").totalStarts >= 3, "three starts");
    const bot = t.s.bots.get("bravo");
    const b = await waitFor(() => {
      const x = readBots(t.cfg).bravo;
      return x.restarts_total >= 2 && x.last_exit_code !== null ? x : null;
    }, "restart counters in status");
    assert.equal(b.last_exit_code, 7);
    assert.equal(b.restarts_total, b.total_starts - 1);
    assert.ok(b.total_failures >= 2);
    // every finished child ran ~150 ms: the accumulated uptime covers at least the completed runs
    assert.ok(b.cumulative_uptime_ms >= 100 * Math.max(1, b.total_failures), String(b.cumulative_uptime_ms));
    assert.ok(b.first_started_ms <= (b.started_ms ?? Infinity));
    assert.ok(bot.completedUptimeMs > 0);
    const after = await waitFor(() => {
      const x = readBots(t.cfg).bravo;
      return x.restarts_total > b.restarts_total ? x : null;
    }, "another restart");
    assert.ok(after.cumulative_uptime_ms > b.cumulative_uptime_ms, "uptime never resets across restarts");
    assert.equal(after.first_started_ms, b.first_started_ms);
  });

  it("a deadman stop is counted once per stop and survives the restart", { timeout: 60_000 }, async (ctx) => {
    const t = makeSup(ctx, [fake("charlie", SCRIPTS.staleHeartbeat)], { heartbeatStaleMs: 1_000, heartbeatGraceMs: 100 });
    t.s.start();
    const b = await waitFor(() => {
      const x = fs.existsSync(t.cfg.paths.status) && readBots(t.cfg).charlie;
      return x && x.deadman_stops_total >= 1 && x.restarts_total >= 1 ? x : null;
    }, "a deadman stop and restart");
    assert.ok(b.deadman_stops_total <= b.total_starts, "never counted twice for one child");
    assert.ok(b.cumulative_uptime_ms >= 1_000);
  });
});
