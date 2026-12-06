"""W68 Stage 1 deploy-kit hardening (Lane B: deploy/compose.yml, deploy/fleet_supervisor.mjs). Four defects, each reproduced first:

1. The compose `fleet-supervisor` healthcheck exited 0 (healthy) when the supervisor's /health reply was cut off mid-body, whatever
   its status line said: Node raises no 'end' and, with no 'error' listener, no error, so the probe ran out of work and exited 0.
2. `checkGasFloor` judged a gas reading's timestamp against the clock sampled when the tick began. A reading an armed bot stamped
   and wrote after that sample, but before the supervisor read the file, was "from the future": INVALID_TELEMETRY_FAIL_CLOSED, a
   HALT file and a stopped bot, on a healthy balance.
3. An armed bot could never start. Its own status file is the only producer of its gas reading, and the supervisor wrote its HALT
   for "no fresh reading" before the first spawn, and again whenever the owner deleted that HALT. `tunables.gasTelemetryGraceMs`
   (default 0 = the strict behaviour, unchanged) is the owner's opt-in first-reading grace; an invalid reading or a balance under
   the floor is never graced. Review of 46690103 (PR #740): the grace is ONE deadline per no-reading episode (a crash loop used to
   re-arm it at every spawn), a corrupt status file or an unstamped balance under the floor is not "no reading", and
   GAS_TELEMETRY_GRACE is logged at a real spawn only. The full set is in deploy/test/fleet_supervisor.test.mjs.
4. BOT_OUTPUT_TAIL carried the last three lines of a dead bot's output. For a Node crash those are `url: ...`, `}` and the version
   banner: the cause (a missing module, on a host that has only part of the checkout) never reached the operator.
Everything here is offline: fake bots, a temp state root, loopback sockets only. Nothing is armed outside those temp fleets.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ROOT / "deploy" / "compose.yml"
NODE = shutil.which("node")


def _healthcheck_code() -> str:
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]["fleet-supervisor"]["healthcheck"]["test"][-1]


def _clean_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if not k.upper().endswith("ARMED") and not k.startswith("APEX_FLEET_")}


# ---------------------------------------------------------------------------------- 1. the healthcheck fails closed on a cut-off reply
CUT_OFF_REPLIES = (
    b"HTTP/1.1 503 Service Unavailable\r\nContent-Type: application/json\r\nContent-Length: 5000\r\n\r\n{\"schema\":",
    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 5000\r\n\r\n{\"schema\":",
    b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n10\r\n{\"ok\":tru",
)


def _serve_once(reply: bytes) -> tuple[int, threading.Thread]:
    """One loopback connection: read the request, send `reply` (headers and a partial body), then drop the connection."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    srv.settimeout(30)

    def run() -> None:
        try:
            conn, _ = srv.accept()
            with conn:
                conn.settimeout(10)
                conn.recv(65536)
                conn.sendall(reply)
                time.sleep(0.2)                                   # the probe has parsed the status line and the first body bytes
        except OSError:
            pass
        finally:
            srv.close()

    t = threading.Thread(target=run, daemon=True)
    t.start()
    return srv.getsockname()[1], t


@pytest.mark.skipif(NODE is None, reason="node is not installed")
@pytest.mark.parametrize("reply", CUT_OFF_REPLIES, ids=("503 cut", "200 cut", "200 chunked cut"))
def test_compose_healthcheck_is_unhealthy_when_the_health_reply_is_cut_off_mid_body(tmp_path: Path, reply: bytes) -> None:
    code = _healthcheck_code()
    status = tmp_path / "state" / "paper" / "fleet_supervisor_status.json"
    status.parent.mkdir(parents=True)
    status.write_text(json.dumps({"supervisor": {"heartbeat_ms": int(time.time() * 1000)}}), encoding="utf-8")
    port, thread = _serve_once(reply)
    r = subprocess.run([NODE, "-e", code], cwd=str(tmp_path), capture_output=True, text=True, timeout=60,
                       env={**os.environ, "APEX_FLEET_METRICS_PORT": str(port)})
    thread.join(timeout=15)
    assert r.returncode == 1, (r.returncode, r.stdout, r.stderr)
    assert "unhealthy: /health response cut short" in r.stdout
    assert code.startswith("process.exitCode=1;")                 # unhealthy unless the fully checked path calls process.exit(0)


# ---------------------------------------------------------------------------------- 2 + 3. the armed gas-floor watchdog
HARNESS = r"""
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { pathToFileURL } from "node:url";

const fleet = await import(pathToFileURL(path.join(process.argv[2], "deploy", "fleet_supervisor.mjs")).href);
const OK_WEI = "600000000000000000";                  // 0.6 ETH, over the 0.05 floor
const FAST = { tickMs: 25, gracefulStopMs: 1200, crashWindowMs: 3600000, maxCrashesInWindow: 100, backoffBaseMs: 40, backoffMaxMs: 160,
  stableRunMs: 600000, heartbeatStaleMs: 600000, heartbeatGraceMs: 600000, statusIntervalMs: 40, eventsMaxBytes: 1048576, eventsKeep: 2, onceTimeoutMs: 15000 };
// A bot that reports `fields` (plus a gas stamp 20 ms old when it reports a balance) atomically, and leaves on its HALT like the real ones.
const botScript = (fields) => `
const fs = require("fs"), path = require("path");
const d = process.env.APEX_FLEET_STATE_DIR;
fs.mkdirSync(d, { recursive: true });
const st = path.join(d, "keeper_status.json"), fields = ${JSON.stringify(fields)};
const beat = () => {
  const now = Date.now();
  try {
    fs.writeFileSync(st + ".tmp", JSON.stringify(Object.assign({ heartbeat_ms: now }, fields, "gas_balance_base_units" in fields ? { gasObservedAtMs: now - 20 } : {})));
    fs.renameSync(st + ".tmp", st);
  } catch {}
};
beat();
setInterval(() => { beat(); if (fs.existsSync(path.join(d, "HALT"))) process.exit(3); }, 30);
`;
const armedEnv = () => {
  const env = {};
  for (const [k, v] of Object.entries(process.env)) if (!/ARMED$/i.test(k) && !k.startsWith("APEX_FLEET_")) env[k] = v;
  return { ...env, APEX_FLEET_LIVE_ARMED: "1", KEEPER_LIVE_ARMED: "1" };
};
function make({ fields = {}, graceMs = null, seed = null, seedText = null, halt = false, script = null, clock = Date.now }) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "apex-w68-gas-"));
  const stateDir = path.join(dir, "state", "paper", "keepers_evm");
  fs.mkdirSync(stateDir, { recursive: true });
  if (seed || seedText !== null) fs.writeFileSync(path.join(stateDir, "keeper_status.json"), seedText ?? JSON.stringify(seed));
  if (halt) fs.writeFileSync(path.join(stateDir, "HALT"), "manual owner halt");
  const code = script ?? botScript(fields);
  const spec = { id: "keepers_evm", label: "k", gasAsset: "ETH", command: process.execPath, args: ["-e", code],
    onceArgs: ["-e", code], statusFile: "keeper_status.json", liveArmedKey: "KEEPER_LIVE_ARMED" };
  const cfg = fleet.resolveConfig({ root: dir, fleet: [spec], tunables: graceMs === null ? FAST : { ...FAST, gasTelemetryGraceMs: graceMs },
    bots: { keepers_evm: { allowLive: true } } });
  const events = [];
  const sup = new fleet.FleetSupervisor({ cfg, env: armedEnv(), lock: false, clock, echo: (line) => events.push(JSON.parse(line).type) });
  return { dir, stateDir, sup, events, bot: sup.bots.get("keepers_evm") };
}
const haltMarker = (stateDir) => {
  try { return fs.readFileSync(path.join(stateDir, "HALT"), "utf8").split(" ")[0]; } catch { return null; }
};
const view = ({ stateDir, bot, events }) => ({ state: bot.state, armed: bot.liveEffective, starts: bot.totalStarts, gas: bot.gasWatchdog.status,
  halt: haltMarker(stateDir), grace_events: events.filter((t) => t === "GAS_TELEMETRY_GRACE").length });
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
async function waitFor(fn, what) {
  const end = Date.now() + 30000;
  while (!fn()) {
    if (Date.now() > end) throw new Error(`timed out waiting for ${what}`);
    await sleep(20);
  }
}
async function run(opts, until, settleMs = 0) {
  const h = make(opts);
  try {
    h.sup.start();
    await waitFor(() => until(h), JSON.stringify(opts));
    await sleep(settleMs);
    return view(h);
  } finally {
    await h.sup.shutdown("test");
    try { fs.rmSync(h.dir, { recursive: true, force: true }); } catch {}
  }
}
const out = { defaults: { grace: fleet.DEFAULTS.gasTelemetryGraceMs } };

// 2. a reading stamped after the tick's clock sample: tick `now` = T, the bot stamped T+3, the supervisor reads the file at T+5
{
  const T = 1_800_000_000_000;
  let clockNow = T + 5;
  const h = make({ seed: { gas_balance_base_units: OK_WEI, gasObservedAtMs: T + 3 }, clock: () => clockNow });
  out.stamped_after_tick_sample = { ok: h.sup.checkGasFloor(h.bot, T), ...view(h) };
  fs.writeFileSync(path.join(h.stateDir, "keeper_status.json"), JSON.stringify({ gas_balance_base_units: OK_WEI, gasObservedAtMs: T + 60000 }));
  out.truly_future_stamp = { ok: h.sup.checkGasFloor(h.bot, T), ...view(h) };       // still ahead of the post-read clock: fail closed
  fs.rmSync(h.dir, { recursive: true, force: true });
}

// 3. the first reading of an armed bot
const halted = (h) => h.bot.state === "BOT_HALTED";
const settled = (h) => h.bot.state === "RUNNING" && h.bot.gasWatchdog.status === "OK";
out.strict_first_arm = await run({ fields: { gas_balance_base_units: OK_WEI } }, halted, 200);
out.grace_first_arm = await run({ fields: { gas_balance_base_units: OK_WEI }, graceMs: 20000 }, settled, 200);
out.grace_restart_after_stale = await run({ fields: { gas_balance_base_units: OK_WEI }, graceMs: 20000,
  seed: { gas_balance_base_units: OK_WEI, gasObservedAtMs: Date.now() - 600000 } }, settled, 200);
out.grace_never_reports = await run({ fields: {}, graceMs: 300 }, halted, 300);
out.grace_garbage_reading = await run({ fields: { gas_balance_base_units: "abc" }, graceMs: 20000, seed: { gas_balance_base_units: "abc" } }, halted, 200);
out.grace_under_floor = await run({ fields: { gas_balance_base_units: "100" }, graceMs: 20000,
  seed: { gas_balance_base_units: "100", gasObservedAtMs: Date.now() - 1000 } }, halted, 200);
// review of 46690103: one deadline per episode, "no reading" is absent or stale only, the event marks a real spawn
out.grace_crash_loop = await run({ graceMs: 300, script: "setTimeout(() => process.exit(1), 120);" }, halted, 900);
out.grace_zero_unstamped = await run({ graceMs: 20000, seed: { gas_balance_base_units: "0" } }, halted, 200);
out.grace_corrupt_status = await run({ graceMs: 20000, seedText: '{"gas_balance_base_units":' }, halted, 200);
out.grace_halt_in_place = await run({ graceMs: 20000, halt: true }, halted, 200);
out.strict_zero_unstamped = await run({ seed: { gas_balance_base_units: "0" } }, halted, 200);
out.strict_corrupt_status = await run({ seedText: '{"gas_balance_base_units":' }, halted, 200);
// 4. a bot that dies on a missing import: the event log must carry the cause, not only the last three lines
{
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "apex-w68-tail-"));
  fs.writeFileSync(path.join(dir, "bot.mjs"), 'import "./missing_dep.mjs";');
  const spec = { id: "sol_jito_bot", label: "s", gasAsset: "SOL", command: process.execPath, args: [path.join(dir, "bot.mjs")],
    onceArgs: [path.join(dir, "bot.mjs")], statusFile: "keeper_status.json", liveArmedKey: "SOL_JITO_LIVE_ARMED" };
  const env = Object.fromEntries(Object.entries(armedEnv()).filter(([k]) => !/ARMED$/.test(k)));
  let tail = null;
  const sup = new fleet.FleetSupervisor({ cfg: fleet.resolveConfig({ root: dir, fleet: [spec], tunables: FAST }), env, lock: false,
    echo: (line) => { const e = JSON.parse(line); if (e.type === "BOT_OUTPUT_TAIL" && !tail) tail = e.lines; } });
  try {
    sup.start();
    await waitFor(() => tail !== null, "BOT_OUTPUT_TAIL");
  } finally {
    await sup.shutdown("test");
    try { fs.rmSync(dir, { recursive: true, force: true }); } catch {}
  }
  out.crash_tail = { lines: tail.length, names_the_cause: tail.some((l) => l.includes("ERR_MODULE_NOT_FOUND") && l.includes("Cannot find module")) };
}
out.range = {};
for (const bad of [-1, 600001, 1.5, "60000"]) {
  try { fleet.resolveConfig({ root: os.tmpdir(), tunables: { gasTelemetryGraceMs: bad } }); out.range[String(bad)] = "accepted"; }
  catch (e) { out.range[String(bad)] = e.name; }
}
console.log(JSON.stringify(out));
process.exit(0);
"""


@pytest.fixture(scope="module")
def gas(tmp_path_factory: pytest.TempPathFactory) -> dict:
    if NODE is None:
        pytest.skip("node is not installed")
    harness = tmp_path_factory.mktemp("w68-gas") / "harness.mjs"
    harness.write_text(HARNESS, encoding="utf-8")
    r = subprocess.run([NODE, str(harness), str(ROOT)], capture_output=True, text=True, timeout=300, env=_clean_env())
    assert r.returncode == 0, r.stdout[-2000:] + r.stderr[-2000:]
    return json.loads(r.stdout.strip().splitlines()[-1])


def test_a_reading_stamped_after_the_ticks_clock_sample_does_not_halt_a_healthy_armed_bot(gas: dict) -> None:
    got = gas["stamped_after_tick_sample"]
    assert got["armed"] == "1" and got["ok"] is True and got["gas"] == "OK" and got["halt"] is None and got["state"] == "PENDING", got
    future = gas["truly_future_stamp"]                                             # a stamp ahead of the clock itself still fails closed
    assert future["ok"] is False and future["gas"] == "INVALID_TELEMETRY_FAIL_CLOSED", future
    assert future["halt"] == "APEX_FLEET_GAS_FLOOR_HALT" and future["state"] == "BOT_HALTED", future


def test_the_default_stays_strict_an_armed_bot_without_a_reading_is_halted_before_it_runs(gas: dict) -> None:
    assert gas["defaults"]["grace"] == 0
    got = gas["strict_first_arm"]
    assert got == {"state": "BOT_HALTED", "armed": "1", "starts": 0, "gas": "MISSING_TELEMETRY_FAIL_CLOSED",
                   "halt": "APEX_FLEET_GAS_FLOOR_HALT", "grace_events": 0}, got


def test_the_opt_in_grace_lets_an_armed_bot_start_and_publish_its_first_reading(gas: dict) -> None:
    for case in ("grace_first_arm", "grace_restart_after_stale"):                  # no status yet / one left by a run 10 minutes ago
        got = dict(gas[case])
        assert got.pop("grace_events") >= 1, (case, gas[case])                     # logged at the decision to start it without a reading
        assert got == {"state": "RUNNING", "armed": "1", "starts": 1, "gas": "OK", "halt": None}, (case, got)


def test_the_grace_ends_closed_and_never_covers_an_invalid_reading_or_a_low_balance(gas: dict) -> None:
    silent = gas["grace_never_reports"]                                            # started once, no reading inside the grace: halted, not restarted
    assert silent["state"] == "BOT_HALTED" and silent["starts"] == 1 and silent["halt"] == "APEX_FLEET_GAS_FLOOR_HALT", silent
    assert silent["gas"] == "MISSING_TELEMETRY_FAIL_CLOSED" and silent["grace_events"] == 1, silent
    garbage, low = gas["grace_garbage_reading"], gas["grace_under_floor"]
    assert (garbage["gas"], garbage["starts"], garbage["state"]) == ("INVALID_TELEMETRY_FAIL_CLOSED", 0, "BOT_HALTED"), garbage
    assert (low["gas"], low["starts"], low["state"]) == ("GAS_FLOOR_BREACHED", 0, "BOT_HALTED"), low
    assert garbage["halt"] == low["halt"] == "APEX_FLEET_GAS_FLOOR_HALT" and garbage["grace_events"] == low["grace_events"] == 0
    assert gas["range"] == {"-1": "ConfigError", "600001": "ConfigError", "1.5": "ConfigError", "60000": "ConfigError"}


def test_the_grace_is_one_deadline_and_covers_only_an_absent_or_stale_reading(gas: dict) -> None:
    loop = gas["grace_crash_loop"]                                                 # dies every 120 ms, never reports: 300 ms of grace in all
    assert loop["state"] == "BOT_HALTED" and loop["halt"] == "APEX_FLEET_GAS_FLOOR_HALT" and 2 <= loop["starts"] <= 4, loop
    assert loop["gas"] == "MISSING_TELEMETRY_FAIL_CLOSED" and loop["grace_events"] == 1, loop
    halted = {"state": "BOT_HALTED", "armed": "1", "starts": 0, "halt": "APEX_FLEET_GAS_FLOOR_HALT", "grace_events": 0}
    assert gas["grace_zero_unstamped"] == {**halted, "gas": "GAS_FLOOR_BREACHED"}, gas["grace_zero_unstamped"]
    assert gas["grace_corrupt_status"] == {**halted, "gas": "INVALID_TELEMETRY_FAIL_CLOSED"}, gas["grace_corrupt_status"]
    assert gas["grace_halt_in_place"] == {**halted, "gas": "MISSING_TELEMETRY_FAIL_CLOSED", "halt": "manual"}, gas["grace_halt_in_place"]
    for case in ("strict_zero_unstamped", "strict_corrupt_status"):                # the default classifies both as before
        assert gas[case] == {**halted, "gas": "MISSING_TELEMETRY_FAIL_CLOSED"}, (case, gas[case])


def test_a_crashed_bots_output_tail_event_names_the_cause(gas: dict) -> None:
    assert gas["crash_tail"]["names_the_cause"] is True and gas["crash_tail"]["lines"] > 3, gas["crash_tail"]
