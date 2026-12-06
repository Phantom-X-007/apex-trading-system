"""W67 (Pure Lane B): deploy/fleet_supervisor.mjs hardening for four 2026-12-05 audit findings.

1. R-246 / GPTBLIND-2: graceful ENTRIES_OFF drain for armed meme_jito_bot on GLOBAL_HALT and
   gas-floor HALT (atomic write + ENOSPC empty-file fallback, monitor openPositions/liveRisk/
   live.positions/live_positions.json until flat or bounded drainDeadlineMs before SIGTERM,
   immediate SIGTERM preserved for stateless MEV/keeper bots, FLATTEN / hardKillBot / shutdown
   immediate-kill escape hatch).
2. R-083 / FLEET-5: longer deadman-stop quarantine window (10 deadman stops in 60 min by default)
   and /health reporting DEGRADED (HTTP 503, never HEALTHY) whenever any enabled bot is
   quarantined, draining, or in deadman-recovery.
3. FLEET-6: minor future-dated NTP skew (<= tolerance, e.g. 5-15s) logs/surfaces a clock-skew
   warning without triggering deadman crashes/quarantine, while absurd/corrupt future timestamps
   still fail closed via the deadman watchdog.
4. R-069 / DAY2-10: periodic runtime free-disk check (fs.statfsSync when available, never crashing
   when absent/throwing) + clock_drift.json alarm surfaced in status, /health (DEGRADED), /metrics,
   events, and alertConditions.

All tests are offline, zero real keys, zero network, LF endings, disarmed by default.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from scripts import check_lane_guard as LG

ROOT = Path(__file__).resolve().parents[1]
SUPERVISOR = ROOT / "deploy" / "fleet_supervisor.mjs"
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node is not installed")


def _clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not re.search(r"ARMED$|^APEX_FLEET_|^APEX_CLOCK_DRIFT_STATUS$", k, re.I)
    }
    env.update(extra or {})
    return env


JS_PRELUDE = r"""
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { pathToFileURL } from "node:url";

const ROOT = path.resolve(process.argv[2]);
const fleet = await import(pathToFileURL(path.join(ROOT, "deploy", "fleet_supervisor.mjs")).href);

const tmpDirs = [];
const supervisors = [];
function mkTmp(tag = "w67") {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), `apex-${tag}-`));
  tmpDirs.push(d);
  return d;
}
function cleanEnv(extra = {}) {
  const env = {};
  for (const [k, v] of Object.entries(process.env)) {
    if (!/ARMED$/i.test(k) && !/^APEX_FLEET_/i.test(k) && k !== "APEX_CLOCK_DRIFT_STATUS") env[k] = v;
  }
  return {
    APEX_FLEET_HOST_ID: "w67-test-host",
    APEX_CLOCK_DRIFT_STATUS: path.join(os.tmpdir(), "apex-w67-absent-clock-drift.json"),
    ...env,
    ...extra,
  };
}
const FAST = {
  tickMs: 20,
  gracefulStopMs: 1200,
  crashWindowMs: 3_600_000,
  maxCrashesInWindow: 100,
  backoffBaseMs: 30,
  backoffMaxMs: 120,
  stableRunMs: 600_000,
  heartbeatStaleMs: 600_000,
  heartbeatGraceMs: 200,
  statusIntervalMs: 40,
  eventsMaxBytes: 1024 * 1024,
  eventsKeep: 2,
  onceTimeoutMs: 15_000,
};
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
async function waitFor(fn, what, timeout = 15_000) {
  const end = Date.now() + timeout;
  for (;;) {
    let v = null;
    try {
      v = await fn();
    } catch {
      v = null;
    }
    if (v) return v;
    if (Date.now() > end) throw new Error(`timed out waiting for ${what}`);
    await sleep(20);
  }
}
const readEvents = (cfg) =>
  fs.existsSync(cfg.paths.events)
    ? fs.readFileSync(cfg.paths.events, "utf8").split("\n").filter(Boolean).map((l) => JSON.parse(l))
    : [];
const httpGet = (port, p) =>
  new Promise((resolve, reject) => {
    http.get({ host: "127.0.0.1", port, path: p }, (res) => {
      let body = "";
      res.setEncoding("utf8");
      res.on("data", (c) => { body += c; });
      res.on("end", () => resolve({ status: res.statusCode, body }));
    }).on("error", reject);
  });
const getHealth = async (port) => {
  const r = await httpGet(port, "/health");
  return { status: r.status, body: JSON.parse(r.body) };
};
async function cleanup() {
  for (const s of supervisors) {
    try { await s.shutdown("test_cleanup"); } catch {}
    s.killAllNow();
  }
  for (const d of tmpDirs) {
    try { fs.rmSync(d, { recursive: true, force: true, maxRetries: 10, retryDelay: 80 }); } catch {}
  }
}
"""


def _run_node(tmp_path: Path, name: str, body: str, timeout: int = 120) -> dict[str, Any]:
    script = tmp_path / name
    code = (
        JS_PRELUDE
        + "\ntry {\n"
        + body
        + "\n} finally { await cleanup(); }\nprocess.exit(0);\n"
    )
    script.write_text(code, encoding="utf-8", newline="\n")
    proc = subprocess.run(
        [NODE, str(script), str(ROOT)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout,
        env=_clean_env(),
        check=False,
    )
    assert proc.returncode == 0, proc.stdout[-4000:] + "\n" + proc.stderr[-4000:]
    return json.loads(proc.stdout.strip().splitlines()[-1])


# ======================================================================================
# 1. R-246 / GPTBLIND-2: graceful ENTRIES_OFF drain for armed meme_jito_bot
# ======================================================================================
@needs_node
def test_r246_armed_meme_global_halt_drains_via_entries_off_while_stateless_bot_sigterms(tmp_path: Path) -> None:
    body = r"""
const MEME_STUB = `
const fs = require("fs"), path = require("path");
const dir = process.env.APEX_FLEET_STATE_DIR;
fs.mkdirSync(dir, { recursive: true });
const stPath = path.join(dir, "keeper_status.json");
const writeStatus = (open) => fs.writeFileSync(stPath, JSON.stringify({
  mode: "live_armed",
  liveArmed: true,
  gasAsset: "SOL",
  gas_balance_base_units: "900000000",
  gasObservedAtMs: Date.now(),
  live: { positions: { open, pendingEntry: 0, pendingExit: 0, closed: 0, abandoned: 0 } },
}));
let open = 2;
writeStatus(open);
setInterval(() => {
  if (fs.existsSync(path.join(dir, "FLATTEN_NOW"))) open = 0;
  writeStatus(open);
}, 25);
`;
const STATELESS_STUB = `
const fs = require("fs"), path = require("path");
const dir = process.env.APEX_FLEET_STATE_DIR;
fs.mkdirSync(dir, { recursive: true });
const beat = () => fs.writeFileSync(path.join(dir, "keeper_status.json"), JSON.stringify({
  heartbeat_ms: Date.now(),
  gas_balance_base_units: "900000000",
  gasObservedAtMs: Date.now(),
}));
beat();
setInterval(beat, 25);
`;
const root = mkTmp("r246-gh");
const table = [
  { id: "meme_jito_bot", label: "meme", command: process.execPath, args: ["-e", MEME_STUB], statusFile: null, gasStatusFile: "keeper_status.json", gasAsset: "SOL", liveArmedKey: "MEME_JITO_LIVE_ARMED" },
  { id: "sol_jito_bot", label: "sol", command: process.execPath, args: ["-e", STATELESS_STUB], statusFile: "keeper_status.json", gasAsset: "SOL", liveArmedKey: "SOL_JITO_LIVE_ARMED" },
];
const cfg = fleet.resolveConfig({
  root,
  fleet: table,
  tunables: { ...FAST, drainDeadlineMs: 10_000 },
  bots: { meme_jito_bot: { allowLive: true }, sol_jito_bot: { allowLive: true } },
});
const env = cleanEnv({ APEX_FLEET_LIVE_ARMED: "1", MEME_JITO_LIVE_ARMED: "1", SOL_JITO_LIVE_ARMED: "1" });
const gas = {
  meme_jito_bot: { gas_balance_base_units: "900000000", get gasObservedAtMs() { return Date.now() - 1_000; } },
  sol_jito_bot: { gas_balance_base_units: "900000000", get gasObservedAtMs() { return Date.now() - 1_000; } },
};
const sup = new fleet.FleetSupervisor({ cfg, env, lock: false, gasBalances: gas });
supervisors.push(sup);
const srv = await fleet.startMetricsServer({ supervisor: sup, port: 0 });
try {
  sup.start("run");
  await waitFor(() => sup.bots.get("meme_jito_bot").alive() && sup.bots.get("sol_jito_bot").alive(), "both armed bots alive");
  await waitFor(() => fs.existsSync(path.join(cfg.bots[0].stateDir, "keeper_status.json")), "meme initial status");
  const memePidBefore = sup.bots.get("meme_jito_bot").pid;

  // Trigger GLOBAL_HALT
  fs.writeFileSync(cfg.paths.globalHalt, "drill global halt\n");
  await waitFor(() => sup.state === "GLOBAL_HALTED" && sup.bots.get("sol_jito_bot").state === "GLOBAL_HALTED", "sol_jito_bot stopped immediately");
  await sleep(250);

  const memeDuring = sup.bots.get("meme_jito_bot");
  const entriesOffPath = path.join(cfg.bots[0].stateDir, "ENTRIES_OFF");
  const entriesOffExists = fs.existsSync(entriesOffPath);
  const entriesOffHead = entriesOffExists ? fs.readFileSync(entriesOffPath, "utf8").split(" ")[0] : null;
  const healthDuring = await getHealth(srv.port);
  const snapDuring = sup.snapshot();

  // Confirm meme_jito_bot stayed alive draining while sol_jito_bot exited immediately
  const during = {
    memeState: memeDuring.state,
    memeAlive: memeDuring.alive(),
    memeSamePid: memeDuring.pid === memePidBefore,
    solState: sup.bots.get("sol_jito_bot").state,
    solAlive: sup.bots.get("sol_jito_bot").alive(),
    entriesOffExists,
    entriesOffHead,
    healthStatusCode: healthDuring.status,
    healthOk: healthDuring.body.ok,
    healthStatus: healthDuring.body.status,
    healthDrainingBots: healthDuring.body.draining_bots,
    snapDrainingBots: snapDuring.draining_bots,
  };

  // Now simulate meme_jito_bot completing its reduce-only exits -> flat
  fs.writeFileSync(path.join(cfg.bots[0].stateDir, "FLATTEN_NOW"), "1");
  await waitFor(() => sup.bots.get("meme_jito_bot").state === "GLOBAL_HALTED" && !sup.bots.get("meme_jito_bot").alive(), "meme stopped after flat");

  const eventsAfterDrain = readEvents(cfg).filter((e) => e.bot === "meme_jito_bot").map((e) => e.type);
  const failuresAfterDrain = sup.bots.get("meme_jito_bot").totalFailures;

  // Lift GLOBAL_HALT -> supervisor releases its own ENTRIES_OFF and HALT markers and restarts fresh
  fs.unlinkSync(cfg.paths.globalHalt);
  await waitFor(() => sup.state === "RUNNING" && sup.bots.get("meme_jito_bot").alive(), "meme resumed after GLOBAL_HALT cleared");
  const entriesOffAfterLift = fs.existsSync(entriesOffPath);

  console.log(JSON.stringify({ during, eventsAfterDrain, failuresAfterDrain, entriesOffAfterLift }));
} finally {
  await srv.close();
}
"""
    out = _run_node(tmp_path, "r246_gh.mjs", body)
    d = out["during"]
    assert d["solState"] == "GLOBAL_HALTED" and d["solAlive"] is False
    assert d["memeState"] == "DRAINING" and d["memeAlive"] is True and d["memeSamePid"] is True
    assert d["entriesOffExists"] is True and d["entriesOffHead"] == "APEX_FLEET_ENTRIES_OFF"
    assert d["healthStatusCode"] == 503 and d["healthOk"] is False and d["healthStatus"] != "HEALTHY"
    assert d["healthDrainingBots"] == ["meme_jito_bot"] and d["snapDrainingBots"] == ["meme_jito_bot"]
    assert "BOT_ENTRIES_OFF_WRITTEN" in out["eventsAfterDrain"]
    assert "BOT_DRAIN_STARTED" in out["eventsAfterDrain"]
    assert "BOT_DRAIN_COMPLETE" in out["eventsAfterDrain"]
    assert "BOT_STOP_REQUESTED" in out["eventsAfterDrain"]
    assert out["failuresAfterDrain"] == 0
    assert out["entriesOffAfterLift"] is False


@needs_node
def test_r246_gas_floor_drain_deadline_enospc_fallback_and_hard_kill_escapes(tmp_path: Path) -> None:
    body = r"""
const OPEN_STUB = `
const fs = require("fs"), path = require("path");
const dir = process.env.APEX_FLEET_STATE_DIR;
fs.mkdirSync(dir, { recursive: true });
setInterval(() => {}, 50);
`;
const out = {};

// A. Gas-floor HALT with open liveRisk -> drains via ENTRIES_OFF, then SIGTERM when bounded drainDeadlineMs expires
{
  const root = mkTmp("r246-gas");
  const table = [
    { id: "meme_jito_bot", label: "meme", command: process.execPath, args: ["-e", OPEN_STUB], statusFile: null, gasStatusFile: "keeper_status.json", gasAsset: "SOL", liveArmedKey: "MEME_JITO_LIVE_ARMED" },
  ];
  const cfg = fleet.resolveConfig({
    root,
    fleet: table,
    tunables: { ...FAST, drainDeadlineMs: 450 },
    bots: { meme_jito_bot: { allowLive: true } },
  });
  const stateDir = cfg.bots[0].stateDir;
  fs.mkdirSync(stateDir, { recursive: true });
  const writeGas = (lamports) => fs.writeFileSync(path.join(stateDir, "keeper_status.json"), JSON.stringify({
    liveArmed: true,
    gasAsset: "SOL",
    gas_balance_base_units: String(lamports),
    gasObservedAtMs: Date.now() - 1_000,
    liveRisk: { openPositions: 1, flat: false, openExposureLamports: "200000000" },
  }));
  writeGas(800_000_000);
  const sup = new fleet.FleetSupervisor({ cfg, env: cleanEnv({ APEX_FLEET_LIVE_ARMED: "1", MEME_JITO_LIVE_ARMED: "1" }), lock: false });
  supervisors.push(sup);
  sup.start("run");
  await waitFor(() => sup.bots.get("meme_jito_bot").alive(), "meme running for gas test");

  // Drop gas below 0.5 SOL floor -> enters DRAINING, does NOT SIGTERM immediately
  writeGas(100_000_000);
  await waitFor(() => sup.bots.get("meme_jito_bot").state === "DRAINING", "meme draining on gas breach");
  const drainingAlive = sup.bots.get("meme_jito_bot").alive();
  const entriesOffPath = path.join(stateDir, "ENTRIES_OFF");
  const entriesOffMarker = fs.existsSync(entriesOffPath) ? fs.readFileSync(entriesOffPath, "utf8").split(" ")[0] : null;
  const healthDraining = fleet.buildHealthSnapshot(sup.snapshot());

  // Wait for bounded deadline to expire -> BOT_DRAIN_TIMEOUT -> SIGTERM -> BOT_HALTED (0 failures)
  await waitFor(() => sup.bots.get("meme_jito_bot").state === "BOT_HALTED" && !sup.bots.get("meme_jito_bot").alive(), "meme stopped after drain deadline");
  const evs = readEvents(cfg).filter((e) => e.bot === "meme_jito_bot").map((e) => e.type);
  out.gas_deadline = {
    drainingAlive,
    entriesOffMarker,
    healthOk: healthDraining.ok,
    healthStatus: healthDraining.status,
    finalState: sup.bots.get("meme_jito_bot").state,
    totalFailures: sup.bots.get("meme_jito_bot").totalFailures,
    hasTimeout: evs.includes("BOT_DRAIN_TIMEOUT"),
    hasStop: evs.includes("BOT_STOP_REQUESTED"),
  };
  await sup.shutdown("test");
}

// B. Full-disk ENOSPC fallback for ENTRIES_OFF: empty file lands via O_CREAT|O_EXCL and bot still drains
{
  const root = mkTmp("r246-enospc");
  const table = [
    { id: "meme_jito_bot", label: "meme", command: process.execPath, args: ["-e", OPEN_STUB], statusFile: null, gasStatusFile: "keeper_status.json", gasAsset: "SOL", liveArmedKey: "MEME_JITO_LIVE_ARMED" },
  ];
  const cfg = fleet.resolveConfig({
    root,
    fleet: table,
    tunables: { ...FAST, drainDeadlineMs: 10_000 },
    bots: { meme_jito_bot: { allowLive: true } },
  });
  const stateDir = cfg.bots[0].stateDir;
  fs.mkdirSync(stateDir, { recursive: true });
  fs.writeFileSync(path.join(stateDir, "keeper_status.json"), JSON.stringify({
    liveArmed: true, gasAsset: "SOL", gas_balance_base_units: "900000000", gasObservedAtMs: Date.now() - 1_000, openPositions: 1,
  }));
  const enospcLines = [];
  const sup = new fleet.FleetSupervisor({ cfg, env: cleanEnv({ APEX_FLEET_LIVE_ARMED: "1", MEME_JITO_LIVE_ARMED: "1" }), lock: false, echo: (l) => enospcLines.push(JSON.parse(l)) });
  supervisors.push(sup);
  sup.start("run");
  await waitFor(() => sup.bots.get("meme_jito_bot").alive(), "meme running for enospc test");

  const origWrite = fs.writeFileSync;
  fs.writeFileSync = () => { throw Object.assign(new Error("ENOSPC: no space left on device"), { code: "ENOSPC" }); };
  try {
    sup.triggerGlobalHalt("SIGNAL_SIGUSR2");
  } finally {
    fs.writeFileSync = origWrite;
  }
  const eoPath = path.join(stateDir, "ENTRIES_OFF");
  out.enospc = {
    entriesOffExists: fs.existsSync(eoPath),
    entriesOffSize: fs.existsSync(eoPath) ? fs.statSync(eoPath).size : -1,
    state: sup.bots.get("meme_jito_bot").state,
    alive: sup.bots.get("meme_jito_bot").alive(),
    emptyEvent: enospcLines.some((e) => e.type === "BOT_ENTRIES_OFF_WRITTEN" && e.empty === true && e.error === "ENOSPC"),
  };
  await sup.shutdown("test");
}

// C. Explicit immediate-kill escape hatches: FLATTEN file and hardKillBot abort drain immediately
{
  const root = mkTmp("r246-flatten");
  const table = [
    { id: "meme_jito_bot", label: "meme", command: process.execPath, args: ["-e", OPEN_STUB], statusFile: null, gasStatusFile: "keeper_status.json", gasAsset: "SOL", liveArmedKey: "MEME_JITO_LIVE_ARMED" },
  ];
  const cfg = fleet.resolveConfig({
    root,
    fleet: table,
    tunables: { ...FAST, drainDeadlineMs: 60_000 },
    bots: { meme_jito_bot: { allowLive: true } },
  });
  const stateDir = cfg.bots[0].stateDir;
  fs.mkdirSync(stateDir, { recursive: true });
  fs.writeFileSync(path.join(stateDir, "keeper_status.json"), JSON.stringify({
    liveArmed: true, gasAsset: "SOL", gas_balance_base_units: "900000000", gasObservedAtMs: Date.now() - 1_000, openPositions: 2,
  }));
  const sup = new fleet.FleetSupervisor({ cfg, env: cleanEnv({ APEX_FLEET_LIVE_ARMED: "1", MEME_JITO_LIVE_ARMED: "1" }), lock: false });
  supervisors.push(sup);
  sup.start("run");
  await waitFor(() => sup.bots.get("meme_jito_bot").alive(), "meme running for flatten test");
  fs.writeFileSync(cfg.paths.globalHalt, "halt\n");
  await waitFor(() => sup.bots.get("meme_jito_bot").state === "DRAINING", "meme draining before flatten");
  const t0 = Date.now();
  fs.writeFileSync(path.join(stateDir, "FLATTEN"), "emergency hard kill\n");
  await waitFor(() => sup.bots.get("meme_jito_bot").state === "GLOBAL_HALTED" && !sup.bots.get("meme_jito_bot").alive(), "meme killed by FLATTEN");
  const flattenMs = Date.now() - t0;
  const evs = readEvents(cfg).filter((e) => e.bot === "meme_jito_bot").map((e) => e.type);
  out.flatten_escape = {
    flattenMs,
    abortedEvent: evs.includes("BOT_DRAIN_ABORTED"),
    stopEvent: evs.includes("BOT_STOP_REQUESTED"),
  };
  await sup.shutdown("test");

  // Also test programmatic hardKillBot escape hatch and disarmed meme_jito_bot immediate SIGTERM
  const root2 = mkTmp("r246-hardkill");
  const cfg2 = fleet.resolveConfig({
    root: root2,
    fleet: table,
    tunables: { ...FAST, drainDeadlineMs: 60_000 },
    bots: { meme_jito_bot: { allowLive: true } },
  });
  const stateDir2 = cfg2.bots[0].stateDir;
  fs.mkdirSync(stateDir2, { recursive: true });
  fs.writeFileSync(path.join(stateDir2, "keeper_status.json"), JSON.stringify({
    liveArmed: true, gasAsset: "SOL", gas_balance_base_units: "900000000", gasObservedAtMs: Date.now() - 1_000, openPositions: 1,
  }));
  const sup2 = new fleet.FleetSupervisor({ cfg: cfg2, env: cleanEnv({ APEX_FLEET_LIVE_ARMED: "1", MEME_JITO_LIVE_ARMED: "1" }), lock: false });
  supervisors.push(sup2);
  sup2.start("run");
  await waitFor(() => sup2.bots.get("meme_jito_bot").alive(), "meme running for hardKill test");
  fs.writeFileSync(cfg2.paths.globalHalt, "halt\n");
  await waitFor(() => sup2.bots.get("meme_jito_bot").state === "DRAINING", "meme draining before hardKill");
  const killed = sup2.hardKillBot("meme_jito_bot", "SIGNER_COMPROMISE");
  await waitFor(() => sup2.bots.get("meme_jito_bot").state === "GLOBAL_HALTED" && !sup2.bots.get("meme_jito_bot").alive(), "meme stopped by hardKillBot");
  out.hard_kill_escape = {
    killed,
    hasHardKillEvent: readEvents(cfg2).some((e) => e.type === "BOT_HARD_KILL" && e.bot === "meme_jito_bot"),
  };
  await sup2.shutdown("test");

  // Disarmed meme_jito_bot on GLOBAL_HALT gets immediate SIGTERM (no drain)
  const root3 = mkTmp("r246-disarmed");
  const cfg3 = fleet.resolveConfig({
    root: root3,
    fleet: table,
    tunables: { ...FAST, drainDeadlineMs: 60_000 },
  });
  const stateDir3 = cfg3.bots[0].stateDir;
  fs.mkdirSync(stateDir3, { recursive: true });
  fs.writeFileSync(path.join(stateDir3, "keeper_status.json"), JSON.stringify({ openPositions: 3 }));
  const sup3 = new fleet.FleetSupervisor({ cfg: cfg3, env: cleanEnv(), lock: false });
  supervisors.push(sup3);
  sup3.start("run");
  await waitFor(() => sup3.bots.get("meme_jito_bot").alive(), "disarmed meme running");
  fs.writeFileSync(cfg3.paths.globalHalt, "halt\n");
  await waitFor(() => sup3.bots.get("meme_jito_bot").state === "GLOBAL_HALTED" && !sup3.bots.get("meme_jito_bot").alive(), "disarmed meme immediate stop");
  out.disarmed_immediate = {
    drainEvents: readEvents(cfg3).filter((e) => e.type === "BOT_DRAIN_STARTED").length,
    entriesOffExists: fs.existsSync(path.join(stateDir3, "ENTRIES_OFF")),
  };
  await sup3.shutdown("test");
}

// D. readBotInventoryStatus unit checks (fail closed on missing/corrupt/ledger open, flat on 0)
{
  const d = mkTmp("r246-inv");
  const st = path.join(d, "keeper_status.json");
  const spec = { stateDir: d, gasStatusPath: st, statusPath: null };
  const missing = fleet.readBotInventoryStatus(spec);
  fs.writeFileSync(st, "{broken");
  const corrupt = fleet.readBotInventoryStatus(spec);
  fs.writeFileSync(st, JSON.stringify({ openPositions: -1 }));
  const negative = fleet.readBotInventoryStatus(spec);
  fs.writeFileSync(st, JSON.stringify({ live: { positions: { open: 0, pendingEntry: 0, pendingExit: 0 } } }));
  const flatStatus = fleet.readBotInventoryStatus(spec);
  fs.writeFileSync(path.join(d, "live_positions.json"), JSON.stringify({
    schema: "apex.meme_jito_bot.live_positions.v1",
    positions: { p1: { status: "OPEN" } },
  }));
  const ledgerOverridesStatus = fleet.readBotInventoryStatus(spec);
  fs.writeFileSync(path.join(d, "live_positions.json"), JSON.stringify({
    schema: "apex.meme_jito_bot.live_positions.v1",
    positions: { p1: { status: "CLOSED" } },
  }));
  const bothFlat = fleet.readBotInventoryStatus(spec);
  out.inventory = {
    missingFlat: missing.flat,
    corruptFlat: corrupt.flat,
    negativeFlat: negative.flat,
    flatStatusFlat: flatStatus.flat,
    ledgerOverridesFlat: ledgerOverridesStatus.flat,
    bothFlat: bothFlat.flat,
  };
}

console.log(JSON.stringify(out));
"""
    out = _run_node(tmp_path, "r246_gas_enospc.mjs", body)
    g = out["gas_deadline"]
    assert g["drainingAlive"] is True and g["entriesOffMarker"] == "APEX_FLEET_GAS_FLOOR_ENTRIES_OFF"
    assert g["healthOk"] is False and g["healthStatus"] != "HEALTHY"
    assert g["finalState"] == "BOT_HALTED" and g["totalFailures"] == 0
    assert g["hasTimeout"] is True and g["hasStop"] is True

    e = out["enospc"]
    assert e["entriesOffExists"] is True and e["entriesOffSize"] == 0
    assert e["state"] == "DRAINING" and e["alive"] is True and e["emptyEvent"] is True

    f = out["flatten_escape"]
    assert f["flattenMs"] < 5000 and f["abortedEvent"] is True and f["stopEvent"] is True
    assert out["hard_kill_escape"] == {"killed": True, "hasHardKillEvent": True}
    assert out["disarmed_immediate"] == {"drainEvents": 0, "entriesOffExists": False}

    inv = out["inventory"]
    assert inv == {
        "missingFlat": False,
        "corruptFlat": False,
        "negativeFlat": False,
        "flatStatusFlat": True,
        "ledgerOverridesFlat": False,
        "bothFlat": True,
    }


# ======================================================================================
# 2. R-083 / FLEET-5: deadman-stop quarantine window & /health DEGRADED
# ======================================================================================
@needs_node
def test_r083_hung_bot_deadman_quarantine_window_and_degraded_health(tmp_path: Path) -> None:
    body = r"""
const HUNG_STUB = `
const fs = require("fs"), path = require("path");
const dir = process.env.APEX_FLEET_STATE_DIR;
fs.mkdirSync(dir, { recursive: true });
// Writes one initial heartbeat and then hangs forever (stops updating status)
fs.writeFileSync(path.join(dir, "keeper_status.json"), JSON.stringify({ heartbeat_ms: Date.now() }));
setInterval(() => {}, 1000);
`;
const HEALTHY_STUB = `
const fs = require("fs"), path = require("path");
const dir = process.env.APEX_FLEET_STATE_DIR;
fs.mkdirSync(dir, { recursive: true });
const beat = () => fs.writeFileSync(path.join(dir, "keeper_status.json"), JSON.stringify({ heartbeat_ms: Date.now() }));
beat();
setInterval(beat, 30);
`;
const root = mkTmp("r083-deadman");
const table = [
  { id: "hung_bot", label: "hung", command: process.execPath, args: ["-e", HUNG_STUB], statusFile: "keeper_status.json", liveArmedKey: "HUNG_BOT_LIVE_ARMED" },
  { id: "healthy_bot", label: "healthy", command: process.execPath, args: ["-e", HEALTHY_STUB], statusFile: "keeper_status.json", liveArmedKey: "HEALTHY_BOT_LIVE_ARMED" },
];
// Short crashWindowMs (100ms) with maxCrashesInWindow=5 so the hung bot (killed every ~220ms) NEVER hits the
// fast crash window, yet hits the longer deadman quarantine window (3 stops in 60s).
const cfg = fleet.resolveConfig({
  root,
  fleet: table,
  tunables: {
    ...FAST,
    tickMs: 20,
    heartbeatGraceMs: 60,
    heartbeatStaleMs: 140,
    crashWindowMs: 100,
    maxCrashesInWindow: 5,
    deadmanWindowMs: 60_000,
    maxDeadmanStopsInWindow: 3,
    deadmanRecoveryMs: 60_000,
    backoffBaseMs: 20,
    backoffMaxMs: 40,
  },
});
const sup = new fleet.FleetSupervisor({ cfg, env: cleanEnv(), lock: false });
supervisors.push(sup);
const srv = await fleet.startMetricsServer({ supervisor: sup, port: 0 });
try {
  sup.start("run");
  await waitFor(() => sup.bots.get("healthy_bot").state === "RUNNING", "healthy_bot running");
  // Wait for first deadman stop -> bot is NOT quarantined yet, but /health MUST be DEGRADED (deadman-recovery)
  await waitFor(() => sup.bots.get("hung_bot").deadmanStopsTotal >= 1 && sup.bots.get("hung_bot").state !== "QUARANTINED", "first deadman stop");
  const healthRecovery = await getHealth(srv.port);

  // Wait for the 3rd deadman stop -> QUARANTINED via DEADMAN_LOOP while crashes_in_window stayed < 5
  await waitFor(() => sup.bots.get("hung_bot").state === "QUARANTINED", "hung_bot quarantined by deadman window");
  const hung = sup.bots.get("hung_bot");
  const deadmanStopsAtQuar = hung.deadmanStopsTotal;
  const quarantineReasonAtQuar = hung.quarantineReason;
  const snapQuar = sup.snapshot();
  const healthQuar = await getHealth(srv.port);
  const quarEv = readEvents(cfg).find((e) => e.type === "BOT_QUARANTINED" && e.bot === "hung_bot");

  // Also test synthetic buildHealthSnapshot for QUARANTINED, DRAINING, deadman_recovery, and DISABLED isolation
  const mkSnap = (botState, extra = {}) => ({
    supervisor: { state: "RUNNING", heartbeat_ms: Date.now() },
    global_halt: { present: false },
    gas_watchdog: { breached_bots: [] },
    summary: { [botState]: 1, RUNNING: botState === "RUNNING" ? 1 : 0 },
    bots: {
      alpha: { state: botState, enabled: true, gas_watchdog: { ok: true, status: "UNREPORTED_PAPER" }, ...extra },
      off: { state: "DISABLED", enabled: false, gas_watchdog: { ok: true, status: "UNREPORTED_PAPER" } },
    },
  });
  const synth = {
    quarantined: fleet.buildHealthSnapshot(mkSnap("QUARANTINED")),
    draining: fleet.buildHealthSnapshot(mkSnap("DRAINING", { draining: true })),
    deadmanRec: fleet.buildHealthSnapshot(mkSnap("RUNNING", { deadman_recovery: true })),
    healthy: fleet.buildHealthSnapshot(mkSnap("RUNNING")),
  };

  // Owner release clears deadman quarantine
  fs.mkdirSync(cfg.paths.releaseDir, { recursive: true });
  fs.writeFileSync(path.join(cfg.paths.releaseDir, "hung_bot"), "release\n");
  await waitFor(() => sup.bots.get("hung_bot").state === "RUNNING", "hung_bot released");

  console.log(JSON.stringify({
    recoveryHealth: { code: healthRecovery.status, ok: healthRecovery.body.ok, status: healthRecovery.body.status, bots: healthRecovery.body.deadman_recovery_bots },
    quarantined: {
      deadmanStopsTotal: deadmanStopsAtQuar,
      quarantineReason: quarantineReasonAtQuar,
      crashesInWindow: snapQuar.bots.hung_bot.crashes_in_window,
      healthySiblingState: sup.bots.get("healthy_bot").state,
      healthCode: healthQuar.status,
      healthOk: healthQuar.body.ok,
      healthStatus: healthQuar.body.status,
      quarEventReason: quarEv?.reason ?? null,
    },
    synth: Object.fromEntries(Object.entries(synth).map(([k, v]) => [k, { ok: v.ok, status: v.status, reasons: v.degraded_reasons }])),
  }));
} finally {
  await srv.close();
}
"""
    out = _run_node(tmp_path, "r083_deadman.mjs", body)
    rec = out["recoveryHealth"]
    assert rec["code"] == 503 and rec["ok"] is False and rec["status"] == "DEGRADED"
    assert "hung_bot" in rec["bots"]

    q = out["quarantined"]
    assert q["deadmanStopsTotal"] >= 3
    assert q["quarantineReason"] == "DEADMAN_LOOP" and q["quarEventReason"] == "DEADMAN_LOOP"
    assert q["crashesInWindow"] < 5
    assert q["healthySiblingState"] == "RUNNING"
    assert q["healthCode"] == 503 and q["healthOk"] is False and q["healthStatus"] == "DEGRADED"

    s = out["synth"]
    assert s["quarantined"]["ok"] is False and s["quarantined"]["status"] == "DEGRADED"
    assert s["draining"]["ok"] is False and s["draining"]["status"] == "DEGRADED"
    assert s["deadmanRec"]["ok"] is False and s["deadmanRec"]["status"] == "DEGRADED"
    assert s["healthy"]["ok"] is True and s["healthy"]["status"] == "HEALTHY"


# ======================================================================================
# 3. FLEET-6: small FUTURE_DATED NTP skew warns without crash; absurd timestamp trips deadman
# ======================================================================================
@needs_node
def test_fleet6_small_future_skew_warns_without_crash_while_absurd_timestamp_trips_deadman(tmp_path: Path) -> None:
    body = r"""
const makeSkewScript = (offsetMs) => `
const fs = require("fs"), path = require("path");
const dir = process.env.APEX_FLEET_STATE_DIR;
fs.mkdirSync(dir, { recursive: true });
const beat = () => fs.writeFileSync(path.join(dir, "keeper_status.json"), JSON.stringify({ heartbeat_ms: Date.now() + ${offsetMs} }));
beat();
setInterval(beat, 30);
`;
const root = mkTmp("fleet6-skew");

// Pure readHeartbeat assertions
const hbDir = path.join(root, "hb");
fs.mkdirSync(hbDir, { recursive: true });
const now = Date.now();
const writeHb = (name, ts) => {
  const f = path.join(hbDir, name);
  fs.writeFileSync(f, JSON.stringify({ heartbeat_ms: ts }));
  return fleet.readHeartbeat(f, now);
};
const minorSkew = writeHb("minor.json", now + 8_000);
const edgeSkew = writeHb("edge.json", now + 15_000);
const absurdFuture = writeHb("absurd.json", now + 3_600_000);

// Live supervisor: minor 8s NTP skew warns without deadman crash; absurd +1h timestamp trips deadman
const table = [
  { id: "skew_bot", label: "skew", command: process.execPath, args: ["-e", makeSkewScript(8_000)], statusFile: "keeper_status.json", liveArmedKey: "SKEW_BOT_LIVE_ARMED" },
  { id: "corrupt_bot", label: "corrupt", command: process.execPath, args: ["-e", makeSkewScript(3_600_000)], statusFile: "keeper_status.json", liveArmedKey: "CORRUPT_BOT_LIVE_ARMED" },
];
const cfg = fleet.resolveConfig({
  root,
  fleet: table,
  tunables: { ...FAST, heartbeatGraceMs: 80, heartbeatStaleMs: 30_000, tickMs: 20 },
});
const sup = new fleet.FleetSupervisor({ cfg, env: cleanEnv(), lock: false });
supervisors.push(sup);
sup.start("run");
await waitFor(
  () => readEvents(cfg).some((e) => e.type === "HEARTBEAT_CLOCK_SKEW_WARNING" && e.bot === "skew_bot")
     && readEvents(cfg).some((e) => e.type === "DEADMAN_STALE" && e.bot === "corrupt_bot"),
  "skew warning and corrupt deadman",
);
await sleep(400);
const snap = sup.snapshot();
const evs = readEvents(cfg);
const skewBot = sup.bots.get("skew_bot");
const corruptBot = sup.bots.get("corrupt_bot");

console.log(JSON.stringify({
  pure: {
    minorOk: minorSkew.ok,
    minorAge: minorSkew.age_ms,
    minorSkewMs: minorSkew.skew_ms,
    minorWarn: minorSkew.clock_skew_warning,
    edgeOk: edgeSkew.ok,
    edgeWarn: edgeSkew.clock_skew_warning,
    absurdOk: absurdFuture.ok,
    absurdReason: absurdFuture.reason,
  },
  live: {
    skewStarts: skewBot.totalStarts,
    skewFailures: skewBot.totalFailures,
    skewDeadmanStops: skewBot.deadmanStopsTotal,
    skewState: skewBot.state,
    skewStatusWarn: snap.bots.skew_bot.clock_skew_warning,
    skewStatusMs: snap.bots.skew_bot.clock_skew_ms,
    clockHealthSkewBots: snap.clock_health.skew_warning_bots,
    skewDeadmanEvents: evs.filter((e) => e.type === "DEADMAN_STALE" && e.bot === "skew_bot").length,
    skewWarnEvents: evs.filter((e) => e.type === "HEARTBEAT_CLOCK_SKEW_WARNING" && e.bot === "skew_bot").length,
    corruptDeadmanReason: evs.find((e) => e.type === "DEADMAN_STALE" && e.bot === "corrupt_bot")?.reason ?? null,
    corruptDeadmanStops: corruptBot.deadmanStopsTotal,
  },
}));
"""
    out = _run_node(tmp_path, "fleet6_skew.mjs", body)
    p = out["pure"]
    assert p["minorOk"] is True and p["minorAge"] == 0 and p["minorSkewMs"] == 8000 and p["minorWarn"] is True
    assert p["edgeOk"] is True and p["edgeWarn"] is True
    assert p["absurdOk"] is False and p["absurdReason"] == "FUTURE_DATED"

    lv = out["live"]
    assert lv["skewStarts"] == 1 and lv["skewFailures"] == 0 and lv["skewDeadmanStops"] == 0
    assert lv["skewState"] == "RUNNING" and lv["skewDeadmanEvents"] == 0
    assert lv["skewWarnEvents"] >= 1
    assert lv["skewStatusWarn"] is True and lv["skewStatusMs"] >= 5000
    assert "skew_bot" in lv["clockHealthSkewBots"]
    assert lv["corruptDeadmanReason"] == "FUTURE_DATED" and lv["corruptDeadmanStops"] >= 1


# ======================================================================================
# 4. R-069 / DAY2-10: runtime free-disk & clock-health check
# ======================================================================================
@needs_node
def test_r069_runtime_disk_space_and_clock_health_checks_and_statfs_fallback(tmp_path: Path) -> None:
    body = r"""
const HEALTHY_STUB = `
const fs = require("fs"), path = require("path");
const dir = process.env.APEX_FLEET_STATE_DIR;
fs.mkdirSync(dir, { recursive: true });
const beat = () => fs.writeFileSync(path.join(dir, "keeper_status.json"), JSON.stringify({ heartbeat_ms: Date.now() }));
beat();
setInterval(beat, 30);
`;
const root = mkTmp("r069-disk");
const out = {};

// A. Pure readDiskSpace checks: ok, low, unavailable (null), throwing
out.pure = {
  ok: fleet.readDiskSpace(root, { minFreeBytes: 1_000_000, statfsImpl: () => ({ bsize: 4096, bavail: 1000, blocks: 2000 }) }),
  low: fleet.readDiskSpace(root, { minFreeBytes: 10_000_000, statfsImpl: () => ({ bsize: 4096, bavail: 100, blocks: 2000 }) }),
  unavail: fleet.readDiskSpace(root, { minFreeBytes: 1_000_000, statfsImpl: null }),
  throws: fleet.readDiskSpace(root, { minFreeBytes: 1_000_000, statfsImpl: () => { throw Object.assign(new Error("ENOSYS"), { code: "ENOSYS" }); } }),
};

// B. Live supervisor with low disk -> status diskFreeBytes/diskLow, /health 503 DEGRADED, /metrics, DISK_LOW event + alert, then recovery
{
  const r2 = mkTmp("r069-live");
  let availBlocks = 50; // 50 * 4096 = 204,800 bytes (< 1,000,000 threshold)
  const statfsImpl = () => ({ bsize: 4096, bavail: availBlocks, blocks: 10_000 });
  const cfg = fleet.resolveConfig({
    root: r2,
    fleet: [{ id: "alpha", label: "a", command: process.execPath, args: ["-e", HEALTHY_STUB], statusFile: "keeper_status.json", liveArmedKey: "ALPHA_LIVE_ARMED" }],
    tunables: { ...FAST, diskMinFreeBytes: 1_000_000, diskCheckIntervalMs: 30 },
  });
  const alerts = [];
  const fetchImpl = async (url, init) => { alerts.push({ url, body: init?.body ?? "" }); return { ok: true, status: 200 }; };
  const sup = new fleet.FleetSupervisor({
    cfg,
    env: cleanEnv({ APEX_FLEET_ALERT_URL: "https://ntfy.invalid/w67-disk-topic" }),
    lock: false,
    statfsImpl,
    fetchImpl,
  });
  supervisors.push(sup);
  const srv = await fleet.startMetricsServer({ supervisor: sup, port: 0 });
  try {
    sup.start("run");
    await waitFor(() => sup.bots.get("alpha").state === "RUNNING" && sup.snapshot().diskLow === true, "diskLow detected");
    const snapLow = sup.snapshot();
    const healthLow = await getHealth(srv.port);
    const metricsLow = (await httpGet(srv.port, "/metrics")).body;
    const alertHasDiskLow = sup.alertConditions(Date.now()).has("DISK_LOW");
    await waitFor(() => alerts.length >= 1, "ntfy alert sent for DISK_LOW");

    // Disk recovers
    availBlocks = 5000; // 20,480,000 bytes (> 1,000,000 threshold)
    await waitFor(() => sup.snapshot().diskLow === false, "disk recovered");
    const healthOk = await getHealth(srv.port);
    const evTypes = readEvents(cfg).map((e) => e.type);

    out.live_disk = {
      lowFreeBytes: snapLow.diskFreeBytes,
      lowFlag: snapLow.diskLow,
      healthLowCode: healthLow.status,
      healthLowOk: healthLow.body.ok,
      healthLowStatus: healthLow.body.status,
      healthLowReasons: healthLow.body.degraded_reasons,
      healthLowFreeBytes: healthLow.body.diskFreeBytes,
      metricsHasDiskLow: metricsLow.includes("apex_fleet_disk_low 1"),
      metricsHasFreeBytes: metricsLow.includes("apex_fleet_disk_free_bytes 204800"),
      alertHasDiskLow,
      alertBodyHasDisk: alerts.some((a) => a.body.includes("disk low")),
      healthOkCode: healthOk.status,
      healthOkStatus: healthOk.body.status,
      hasDiskLowEvent: evTypes.includes("DISK_LOW"),
      hasDiskRecoveredEvent: evTypes.includes("DISK_RECOVERED"),
    };
  } finally {
    await srv.close();
    await sup.shutdown("test");
  }
}

// C. Unavailable statfsSync (null) never crashes supervisor and keeps /health HEALTHY
{
  const r3 = mkTmp("r069-nostatfs");
  const cfg = fleet.resolveConfig({
    root: r3,
    fleet: [{ id: "alpha", label: "a", command: process.execPath, args: ["-e", HEALTHY_STUB], statusFile: "keeper_status.json", liveArmedKey: "ALPHA_LIVE_ARMED" }],
    tunables: { ...FAST, diskCheckIntervalMs: 30 },
  });
  const sup = new fleet.FleetSupervisor({ cfg, env: cleanEnv(), lock: false, statfsImpl: null });
  supervisors.push(sup);
  sup.start("run");
  await waitFor(() => sup.bots.get("alpha").state === "RUNNING", "alpha running without statfs");
  const snap = sup.snapshot();
  const health = fleet.buildHealthSnapshot(snap);
  out.no_statfs = {
    diskFreeBytes: snap.diskFreeBytes,
    diskLow: snap.diskLow,
    diskError: snap.disk.error,
    healthOk: health.ok,
    healthStatus: health.status,
  };
  await sup.shutdown("test");
}

// D. Runtime clock_drift.json alarm degrades /health and surfaces in status
{
  const r4 = mkTmp("r069-clock");
  const clockFile = path.join(r4, "clock_drift.json");
  fs.writeFileSync(clockFile, JSON.stringify({
    schema: "apex.clock_drift.v1",
    state: "alarm",
    offset_s: "0.420",
    at_utc: new Date().toISOString(),
  }));
  const cfg = fleet.resolveConfig({
    root: r4,
    fleet: [{ id: "alpha", label: "a", command: process.execPath, args: ["-e", HEALTHY_STUB], statusFile: "keeper_status.json", liveArmedKey: "ALPHA_LIVE_ARMED" }],
    tunables: { ...FAST },
  });
  const sup = new fleet.FleetSupervisor({ cfg, env: cleanEnv({ APEX_CLOCK_DRIFT_STATUS: clockFile }), lock: false });
  supervisors.push(sup);
  sup.start("run");
  await waitFor(() => sup.bots.get("alpha").state === "RUNNING" && sup.snapshot().clock_health.drift_alarm === true, "clock alarm observed");
  const snap = sup.snapshot();
  const health = fleet.buildHealthSnapshot(snap);
  out.clock_alarm = {
    driftState: snap.clock_health.drift_state,
    driftAlarm: snap.clock_health.drift_alarm,
    healthOk: health.ok,
    healthStatus: health.status,
    healthReasons: health.degraded_reasons,
  };
  await sup.shutdown("test");
}

console.log(JSON.stringify(out));
"""
    out = _run_node(tmp_path, "r069_disk_clock.mjs", body)
    p = out["pure"]
    assert p["ok"]["available"] is True and p["ok"]["diskFreeBytes"] == 4_096_000 and p["ok"]["diskLow"] is False
    assert p["low"]["available"] is True and p["low"]["diskFreeBytes"] == 409_600 and p["low"]["diskLow"] is True
    assert p["unavail"]["available"] is False and p["unavail"]["diskFreeBytes"] is None and p["unavail"]["diskLow"] is False
    assert p["throws"]["available"] is False and p["throws"]["diskLow"] is False and p["throws"]["error"] == "ENOSYS"

    ld = out["live_disk"]
    assert ld["lowFreeBytes"] == 204_800 and ld["lowFlag"] is True
    assert ld["healthLowCode"] == 503 and ld["healthLowOk"] is False and ld["healthLowStatus"] == "DEGRADED"
    assert "DISK_LOW" in ld["healthLowReasons"] and ld["healthLowFreeBytes"] == 204_800
    assert ld["metricsHasDiskLow"] is True and ld["metricsHasFreeBytes"] is True
    assert ld["alertHasDiskLow"] is True and ld["alertBodyHasDisk"] is True
    assert ld["healthOkCode"] == 200 and ld["healthOkStatus"] == "HEALTHY"
    assert ld["hasDiskLowEvent"] is True and ld["hasDiskRecoveredEvent"] is True

    ns = out["no_statfs"]
    assert ns["diskFreeBytes"] is None and ns["diskLow"] is False and ns["diskError"] == "STATFS_UNAVAILABLE"
    assert ns["healthOk"] is True and ns["healthStatus"] == "HEALTHY"

    ca = out["clock_alarm"]
    assert ca["driftState"] == "alarm" and ca["driftAlarm"] is True
    assert ca["healthOk"] is False and ca["healthStatus"] == "DEGRADED" and "CLOCK_DRIFT_ALARM" in ca["healthReasons"]


# ======================================================================================
# 5. Defaults, disarmed posture, LF endings, and Pure Lane B guard
# ======================================================================================
@needs_node
def test_w67_defaults_disarmed_lf_endings_and_pure_lane_b(tmp_path: Path) -> None:
    assert b"\r\n" not in SUPERVISOR.read_bytes(), "deploy/fleet_supervisor.mjs must use LF endings"
    body = r"""
console.log(JSON.stringify({
  defaults: fleet.DEFAULTS,
  entriesOffMarker: fleet.ENTRIES_OFF_MARKER,
  gasFloorEntriesOffMarker: fleet.GAS_FLOOR_ENTRIES_OFF_MARKER,
  skewWarnMs: fleet.HEARTBEAT_SKEW_WARN_MS,
  memeDrainDefault: fleet.FLEET.find((b) => b.id === "meme_jito_bot")?.inventoryDrainOnHalt ?? false,
  solDrainDefault: fleet.FLEET.find((b) => b.id === "sol_jito_bot")?.inventoryDrainOnHalt ?? false,
}));
"""
    out = _run_node(tmp_path, "w67_defaults.mjs", body)
    d = out["defaults"]
    assert d["drainDeadlineMs"] == 660_000
    assert d["deadmanWindowMs"] == 3_600_000 and d["maxDeadmanStopsInWindow"] == 10 and d["deadmanRecoveryMs"] == 900_000
    assert d["diskMinFreeBytes"] == 1_073_741_824
    assert out["entriesOffMarker"] == "APEX_FLEET_ENTRIES_OFF"
    assert out["gasFloorEntriesOffMarker"] == "APEX_FLEET_GAS_FLOOR_ENTRIES_OFF"
    assert out["skewWarnMs"] == 1_000
    assert out["memeDrainDefault"] is True and out["solDrainDefault"] is False

    plan_proc = subprocess.run(
        [NODE, str(SUPERVISOR), "--dry-run-plan", "--root", str(ROOT)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        env=_clean_env(),
        check=False,
    )
    assert plan_proc.returncode == 0, plan_proc.stderr
    plan = json.loads(plan_proc.stdout)
    assert plan["fleet_live_armed"] is False
    assert plan["summary"]["live_armed_effective"] == 0

    lg = LG.evaluate_paths(
        ["deploy/fleet_supervisor.mjs", "tests/test_w67_supervisor_entries_off_and_health.py"],
        pr_labels=["lane-b"],
        require_lane_b_label=True,
    )
    assert lg["ok"] is True and lg["verdict"] == "PASS_LANE_B" and lg["lane_a_files"] == []
