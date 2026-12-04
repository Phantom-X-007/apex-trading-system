/**
 * W62 (Lane B): deploy/fleet_supervisor.mjs --state-root / APEX_FLEET_STATE_ROOT.
 *
 *   node --test tests/node/w62_supervisor_state_root.test.mjs
 *
 * The Stage 1 soak tool (apex/stage1_dry_run_soak.py, #604) keeps a soak's fleet state out of the checkout's real
 * state/paper and refused a real soak because the supervisor had no state-root option. Now the lock, the host lease
 * (fleet_owner.json), status, events, GLOBAL_HALT and every child's state folder resolve under the given root (default
 * unchanged: <root>/state/paper). Bots whose own (sealed) code fixes their state in state/paper are never spawned under
 * another root and --dry-run-plan lists them in state_not_relocatable.
 *
 * Stub entry points in os.tmpdir() roots; no network, no repository state, nothing armed.
 */
import assert from "node:assert/strict";
import { EventEmitter } from "node:events";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { after, describe, it } from "node:test";

import * as fleet from "../../deploy/fleet_supervisor.mjs";

const tmpDirs = [];
after(() => {
  for (const d of tmpDirs) {
    try {
      fs.rmSync(d, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
    } catch {
      /* a dying child may still hold a file: harmless */
    }
  }
});

const test = (name, fn) => it(name, { timeout: 90_000 }, fn);
const HOST = { APEX_FLEET_HOST_ID: "soak-host-1" };
const FIXED = ["mev_bot", "mev_bot_v3", "mev_bot_felix_v3", "mev_bot_atom"];

function mkTmp(prefix = "apex-fleet-stateroot-") {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), prefix));
  tmpDirs.push(d);
  return d;
}

function cleanEnv(extra = {}) {
  const env = {};
  for (const [k, v] of Object.entries(process.env)) if (!/ARMED$/i.test(k) && !k.startsWith("APEX_FLEET_")) env[k] = v;
  return { ...env, ...HOST, ...extra };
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

/** A stub bot: writes its status into the state folder the supervisor hands it, exits 0 in --once. */
const STUB = `
import fs from "node:fs";
import path from "node:path";
const dir = process.env.APEX_FLEET_STATE_DIR;
fs.mkdirSync(dir, { recursive: true });
fs.writeFileSync(path.join(dir, "keeper_status.json"), JSON.stringify({ heartbeat_ms: Date.now(), state_dir: dir }));
if (process.argv.includes("--once")) process.exit(0);
setTimeout(() => process.exit(3), 30000);
`;

function stubTree() {
  const root = mkTmp();
  for (const spec of [...fleet.FLEET, ...fleet.V3_EXTENDED_FLEET]) {
    const file = path.join(root, spec.entry);
    fs.mkdirSync(path.dirname(file), { recursive: true });
    fs.writeFileSync(file, STUB);
  }
  return root;
}

async function cli(argv, env = cleanEnv()) {
  const out = [];
  const err = [];
  const code = await fleet.main(argv, { env, stdout: (s) => out.push(s), stderr: (s) => err.push(s), signals: new EventEmitter(), tunables: FAST });
  return { code, out: out.join(""), err: err.join("") };
}

const under = (base, p) => {
  const r = path.relative(base, p);
  return r !== "" && !r.startsWith("..") && !path.isAbsolute(r);
};

// ===============================================================================================================
describe("--state-root relocates every supervisor and child path", () => {
  test("resolveConfig: lock, lease, status, events, GLOBAL_HALT and each bot's state dir live under the given root", () => {
    const root = stubTree();
    const sr = path.join(mkTmp("apex-soak-sr-"), "paper_state");
    const cfg = fleet.resolveConfig({ root, stateRoot: sr });
    assert.equal(cfg.stateRoot, path.resolve(sr));
    for (const key of ["status", "events", "globalHalt", "releaseDir", "quarantineDir", "lock", "ownerLease", "gasBalances"]) {
      assert.ok(under(sr, cfg.paths[key]), `${key} -> ${cfg.paths[key]}`);
    }
    assert.equal(path.basename(cfg.paths.lock), "fleet_supervisor.lock");
    assert.equal(path.basename(cfg.paths.ownerLease), "fleet_owner.json");
    assert.equal(path.basename(cfg.paths.globalHalt), "GLOBAL_HALT");
    for (const b of cfg.bots) {
      assert.ok(under(sr, b.stateDir) && under(sr, b.haltFile), b.id);
      if (FIXED.includes(b.id)) {
        assert.equal(b.stateRelocatable, false, b.id);
        assert.equal(b.enabled, false, b.id);
        assert.equal(b.reason, "STATE_NOT_RELOCATABLE", b.id);
      } else {
        assert.equal(b.stateRelocatable, true, b.id);
        assert.equal(b.enabled, true, b.id);
        const childEnv = fleet.buildChildEnv(cleanEnv(), b);
        assert.equal(childEnv.APEX_FLEET_STATE_DIR, b.stateDir);
        if (b.stateDirEnv) assert.equal(childEnv[b.stateDirEnv], b.stateDir, b.id);
      }
    }
  });

  test("--once: the lease, status, events and the child's own files land under the root; state/paper is never created", async () => {
    const root = stubTree();
    const sr = path.join(root, "state", "soak", "stage1", "paper_state");
    const r = await cli(["--once", "--root", root, "--state-root", sr, "--only", "sui_mev_bot,keepers_evm"]);
    assert.equal(r.code, 0, r.err);
    assert.ok(fs.existsSync(path.join(sr, "fleet_supervisor_status.json")));
    assert.ok(fs.existsSync(path.join(sr, "fleet_supervisor_events.jsonl")));
    const lease = JSON.parse(fs.readFileSync(path.join(sr, "fleet_owner.json"), "utf8"));
    assert.equal(lease.host_id, "soak-host-1");
    for (const id of ["sui_mev_bot", "keepers_evm"]) {
      const st = JSON.parse(fs.readFileSync(path.join(sr, id, "keeper_status.json"), "utf8"));
      assert.equal(path.resolve(st.state_dir), path.join(sr, id));
    }
    assert.equal(fs.existsSync(path.join(root, "state", "paper")), false, "the real paper state is untouched");
  });

  test("GLOBAL_HALT under the state root halts the fleet and the bot HALT files are written there", async () => {
    const root = stubTree();
    const sr = path.join(mkTmp("apex-soak-sr-"), "paper_state");
    fs.mkdirSync(sr, { recursive: true });
    fs.writeFileSync(path.join(sr, "GLOBAL_HALT"), "soak stop\n");
    const r = await cli(["--once", "--root", root, "--state-root", sr, "--only", "sui_mev_bot"]);
    assert.equal(r.code, fleet.EXIT.GLOBAL_HALT, r.err);
    const halt = fs.readFileSync(path.join(sr, "sui_mev_bot", "HALT"), "utf8");
    assert.ok(halt.startsWith(fleet.HALT_MARKER));
    assert.equal(fs.existsSync(path.join(root, "state", "paper")), false);
  });

  test("APEX_FLEET_STATE_ROOT is read (relative to --root) and the flag wins over it", async () => {
    const root = stubTree();
    const viaEnv = await cli(["--dry-run-plan", "--root", root], cleanEnv({ APEX_FLEET_STATE_ROOT: "state/soak/env_root" }));
    assert.equal(viaEnv.code, 0, viaEnv.err);
    assert.equal(JSON.parse(viaEnv.out).state_root, "state/soak/env_root");
    const both = await cli(["--dry-run-plan", "--root", root, "--state-root", "state/soak/flag_root"], cleanEnv({ APEX_FLEET_STATE_ROOT: "state/soak/env_root" }));
    assert.equal(JSON.parse(both.out).state_root, "state/soak/flag_root");
    assert.equal(fs.existsSync(path.join(root, "state")), false, "a plan writes nothing");
  });
});

describe("default unchanged", () => {
  test("no flag: state/paper, every path as before, the fixed-dir bots supervised", async () => {
    const root = stubTree();
    const cfg = fleet.resolveConfig({ root });
    const paper = path.join(root, "state", "paper");
    assert.equal(cfg.stateRoot, paper);
    assert.equal(cfg.paths.lock, path.join(paper, "fleet_supervisor.lock"));
    assert.equal(cfg.paths.ownerLease, path.join(paper, "fleet_owner.json"));
    assert.equal(cfg.paths.status, path.join(paper, "fleet_supervisor_status.json"));
    assert.equal(cfg.paths.globalHalt, path.join(paper, "GLOBAL_HALT"));
    const r = await cli(["--dry-run-plan", "--root", root]);
    assert.equal(r.code, 0, r.err);
    const plan = JSON.parse(r.out);
    assert.equal(plan.state_root, "state/paper");
    assert.equal(plan.state_root_default, true);
    assert.deepEqual(plan.state_not_relocatable, ["mev_bot"]);
    assert.equal(plan.bots.find((b) => b.id === "mev_bot").plan, "SUPERVISE");
    assert.equal(plan.paths.lock, "state/paper/fleet_supervisor.lock");
    assert.equal(plan.global_halt.path, "state/paper/GLOBAL_HALT");
    assert.equal(plan.summary.disabled, 0);
    // an explicit state root equal to the default is the default
    assert.equal(fleet.resolveConfig({ root, stateRoot: paper }).bots.find((b) => b.id === "mev_bot").enabled, true);
  });
});

describe("--dry-run-plan lists the sleeves whose state is not relocatable", () => {
  test("relocated: mev_bot (and the v3 sleeves under tokyo-v3) are DISABLED (STATE_NOT_RELOCATABLE) and listed", async () => {
    const root = stubTree();
    const sr = path.join(mkTmp("apex-soak-sr-"), "paper_state");
    const r = await cli(["--dry-run-plan", "--root", root, "--state-root", sr]);
    assert.equal(r.code, 0, r.err);
    const plan = JSON.parse(r.out);
    assert.equal(plan.state_root, path.resolve(sr).split(path.sep).join("/"));
    assert.equal(plan.state_root_default, false);
    assert.deepEqual(plan.state_not_relocatable, ["mev_bot"]);
    const mev = plan.bots.find((b) => b.id === "mev_bot");
    assert.equal(mev.plan, "DISABLED (STATE_NOT_RELOCATABLE)");
    assert.equal(mev.state_relocatable, false);
    assert.equal(plan.summary.disabled, 1);
    assert.equal(plan.bots.filter((b) => b.plan === "SUPERVISE").length, fleet.FLEET.length - 1);
    for (const b of plan.bots) assert.ok(b.state_dir.startsWith(plan.state_root + "/"), b.id);
    for (const p of [plan.paths.lock, plan.paths.status, plan.paths.owner_lease, plan.global_halt.path]) assert.ok(p.startsWith(plan.state_root + "/"), p);
    assert.equal(plan.bots.every((b) => b.live_armed_effective === "0"), true, "everything stays disarmed");
    assert.equal(fs.existsSync(sr), false, "a plan creates nothing");

    const v3 = JSON.parse((await cli(["--dry-run-plan", "--root", root, "--state-root", sr, "--profile", "tokyo-v3"])).out);
    assert.deepEqual([...v3.state_not_relocatable].sort(), ["mev_bot", "mev_bot_atom", "mev_bot_felix_v3", "mev_bot_v3"]);
    for (const id of ["mev_bot_v3", "mev_bot_felix_v3", "mev_bot_atom"]) {
      assert.equal(v3.bots.find((b) => b.id === id).plan, "DISABLED (STATE_NOT_RELOCATABLE)", id);
    }
  });

  test("a relocated --run of only fixed-dir sleeves supervises nothing and refuses (exit 2), spawning nothing", async () => {
    const root = stubTree();
    const sr = path.join(mkTmp("apex-soak-sr-"), "paper_state");
    const r = await cli(["--run", "--root", root, "--state-root", sr, "--only", "mev_bot"]);
    assert.equal(r.code, fleet.EXIT.USAGE);
    assert.match(r.err, /nothing to supervise/);
    assert.equal(fs.existsSync(sr), false);
    assert.equal(fs.existsSync(path.join(root, "state", "paper")), false);
  });
});

describe("unsafe state roots are refused", () => {
  test("empty, the repository root, a folder containing it, or a folder inside state/paper: config error, exit 2", async () => {
    const root = stubTree();
    for (const bad of ["", "   ", root, path.dirname(root), path.join(root, "state", "paper", "sol_jito_bot")]) {
      const r = await cli(["--dry-run-plan", "--root", root, "--state-root", bad]);
      assert.equal(r.code, fleet.EXIT.USAGE, JSON.stringify(bad));
      assert.match(r.err, /config error/);
    }
    const viaEnv = await cli(["--dry-run-plan", "--root", root], cleanEnv({ APEX_FLEET_STATE_ROOT: path.join(root, "state", "paper", "x") }));
    assert.equal(viaEnv.code, fleet.EXIT.USAGE);
    assert.throws(() => fleet.resolveConfig({ root, stateRoot: root }), /repository root/);
    assert.throws(() => fleet.resolveConfig({ root, stateRoot: 7 }), /must name a directory/);
  });

  test("--state-root needs a value and is in the usage", async () => {
    const root = stubTree();
    const r = await cli(["--dry-run-plan", "--root", root, "--state-root"]);
    assert.equal(r.code, fleet.EXIT.USAGE);
    assert.match(fleet.USAGE, /--state-root DIR/);
    assert.match(fleet.USAGE, /APEX_FLEET_STATE_ROOT/);
  });
});

// ===============================================================================================================
// W62 review fixes (P1-1, P1-2, P2). Each of these failed on the reviewed head 1f4f3899.
describe("review P1-1: the checkout's real state/paper/GLOBAL_HALT halts a relocated fleet (read only)", () => {
  test("--once under a relocated root with <root>/state/paper/GLOBAL_HALT present: exit 3, the bot never starts", async () => {
    const root = stubTree();
    const realHalt = path.join(root, "state", "paper", "GLOBAL_HALT");
    fs.mkdirSync(path.dirname(realHalt), { recursive: true });
    fs.writeFileSync(realHalt, "owner stop\n");
    const sr = path.join(root, "state", "soak", "paper_state");
    const plan = JSON.parse((await cli(["--dry-run-plan", "--root", root, "--state-root", sr, "--only", "sui_mev_bot"])).out);
    assert.equal(plan.global_halt.present, true);
    assert.equal(plan.global_halt.default_present, true);
    assert.equal(plan.global_halt.default_path, "state/paper/GLOBAL_HALT");
    const r = await cli(["--once", "--root", root, "--state-root", sr, "--only", "sui_mev_bot"]);
    assert.equal(r.code, fleet.EXIT.GLOBAL_HALT, r.err + r.out);
    assert.equal(fs.existsSync(path.join(sr, "sui_mev_bot", "keeper_status.json")), false, "the bot was never started");
    assert.ok(fs.readFileSync(path.join(sr, "sui_mev_bot", "HALT"), "utf8").startsWith(fleet.HALT_MARKER));
    const status = JSON.parse(fs.readFileSync(path.join(sr, "fleet_supervisor_status.json"), "utf8"));
    assert.equal(status.global_halt.present, true);
    assert.equal(status.global_halt.note, "owner stop");
    assert.equal(fs.readFileSync(realHalt, "utf8"), "owner stop\n", "the real GLOBAL_HALT is only read");
    assert.deepEqual(fs.readdirSync(path.dirname(realHalt)), ["GLOBAL_HALT"], "nothing written into the real state/paper");
    assert.equal(fs.existsSync(path.join(sr, "GLOBAL_HALT")), false, "the relocated GLOBAL_HALT is not invented");
  });

  test("an unreadable real GLOBAL_HALT halts too; the default root probes only its own file", () => {
    const root = stubTree();
    const sr = path.join(root, "state", "soak", "x");
    const cfg = fleet.resolveConfig({ root, stateRoot: sr, only: ["sui_mev_bot"] });
    assert.equal(cfg.paths.globalHaltDefault, path.join(root, "state", "paper", "GLOBAL_HALT"));
    const probed = [];
    const probe = (f) => {
      probed.push(f);
      if (f === cfg.paths.globalHaltDefault) throw Object.assign(new Error("denied"), { code: "EACCES" });
      return { present: false, error: null };
    };
    const sup = new fleet.FleetSupervisor({ cfg, env: cleanEnv(), probe, lock: false });
    const h = sup.checkGlobalHalt();
    assert.equal(h.present, true);
    assert.match(h.error, /^DEFAULT_GLOBAL_HALT_UNREADABLE:EACCES$/);
    const dcfg = fleet.resolveConfig({ root, only: ["sui_mev_bot"] });
    const seen = [];
    const dsup = new fleet.FleetSupervisor({ cfg: dcfg, env: cleanEnv(), probe: (f) => (seen.push(f), { present: false, error: null }), lock: false });
    assert.equal(dsup.checkGlobalHalt().present, false);
    assert.deepEqual(seen, [dcfg.paths.globalHalt]);
  });
});

describe("review P1-2: a relocated state root is forced disarmed", () => {
  const ARMED = { APEX_FLEET_LIVE_ARMED: "1", SUI_MEV_LIVE_ARMED: "1" };

  test("plan: fleet_live_armed false with STATE_ROOT_RELOCATED_DISARMED; the default root (control) still reads the flag", async () => {
    const root = stubTree();
    const cfgFile = path.join(mkTmp("apex-soak-cfg-"), "fleet.json");
    fs.writeFileSync(cfgFile, JSON.stringify({ bots: { sui_mev_bot: { allowLive: true } } }));
    const sr = path.join(root, "state", "soak", "armed_try");
    const rel = JSON.parse((await cli(["--dry-run-plan", "--root", root, "--state-root", sr, "--config", cfgFile], cleanEnv(ARMED))).out);
    assert.equal(rel.fleet_live_armed, false);
    assert.equal(rel.fleet_arm_note, fleet.STATE_ROOT_RELOCATED_NOTE);
    assert.equal(rel.summary.live_armed_effective, 0);
    assert.equal(rel.bots.find((b) => b.id === "sui_mev_bot").live_armed_effective, "0");
    const dflt = JSON.parse((await cli(["--dry-run-plan", "--root", root, "--config", cfgFile], cleanEnv(ARMED))).out);
    assert.equal(dflt.fleet_live_armed, true, "control: the default root is unchanged");
    assert.equal(dflt.bots.find((b) => b.id === "sui_mev_bot").live_armed_effective, "1");
    const cfg = fleet.resolveConfig({ root, stateRoot: sr, bots: { sui_mev_bot: { allowLive: true } } });
    const sup = new fleet.FleetSupervisor({ cfg, env: cleanEnv(ARMED), lock: false });
    assert.equal(sup.fleetLiveArmed, false);
    assert.equal(sup.bots.get("sui_mev_bot").liveEffective, "0");
  });

  test("--run / --once under a relocated root with any arming value set: config error (exit 2), nothing created", async () => {
    const root = stubTree();
    const sr = path.join(root, "state", "soak", "armed_try");
    for (const env of [{ APEX_FLEET_LIVE_ARMED: "1" }, { SUI_MEV_LIVE_ARMED: "1" }, { keeper_live_armed: "yes" }]) {
      for (const mode of ["--run", "--once"]) {
        const r = await cliStopAfter([mode, "--root", root, "--state-root", sr, "--only", "sui_mev_bot"], cleanEnv(env), 5000);
        assert.equal(r.code, fleet.EXIT.USAGE, `${mode} ${JSON.stringify(env)}`);
        assert.match(r.err, /DISARMED soaks only/);
      }
    }
    assert.equal(fs.existsSync(sr), false);
    const ok = await cli(["--once", "--root", root, "--state-root", sr, "--only", "sui_mev_bot"], cleanEnv({ SUI_MEV_LIVE_ARMED: "0" }));
    assert.equal(ok.code, 0, ok.err);
  });
});

describe("review P2: state roots are judged on real paths", () => {
  test("state/, state/mainnet, state/testnet and other state/ folders are refused; state/soak/* and outside state/ pass", async () => {
    const root = stubTree();
    for (const bad of ["state", "state/mainnet", "state/testnet", "state/carry/x", "state/soak"]) {
      const r = await cli(["--dry-run-plan", "--root", root, "--state-root", bad]);
      assert.equal(r.code, fleet.EXIT.USAGE, bad);
      assert.match(r.err, /config error/);
    }
    assert.throws(() => fleet.resolveConfig({ root, stateRoot: path.join(root, "state", "mainnet") }), /state\/soak/);
    for (const good of ["state/soak/a", "soak/paper_state"]) {
      const r = await cli(["--dry-run-plan", "--root", root, "--state-root", good]);
      assert.equal(r.code, 0, `${good}: ${r.err}`);
    }
  });

  test("a junction / symlink into state/paper, state/mainnet or the repository is refused; a dangling one too", async () => {
    const root = stubTree();
    for (const d of ["paper", "mainnet"]) fs.mkdirSync(path.join(root, "state", d), { recursive: true });
    const outside = mkTmp("apex-soak-link-");
    const link = (name, target) => {
      const p = path.join(outside, name);
      fs.symlinkSync(target, p, "junction");
      return p;
    };
    const toPaper = link("to_paper", path.join(root, "state", "paper"));
    const toMainnet = link("to_mainnet", path.join(root, "state", "mainnet"));
    const toRoot = link("to_root", root);
    const cases = [toPaper, path.join(toPaper, "soak"), toMainnet, path.join(toMainnet, "x"), toRoot, path.join(toRoot, "state"), path.join(toRoot, "state", "mainnet")];
    for (const bad of cases) {
      assert.throws(() => fleet.resolveConfig({ root, stateRoot: bad }), ConfigErrorLike, bad);
      const r = await cli(["--dry-run-plan", "--root", root, "--state-root", bad]);
      assert.equal(r.code, fleet.EXIT.USAGE, bad);
    }
    // through the repository link, state/soak is still fine (it is the same place as <root>/state/soak)
    assert.equal(fleet.resolveConfig({ root, stateRoot: path.join(toRoot, "state", "soak", "ok") }).stateRootRelocated, true);
    const gone = mkTmp("apex-soak-gone-");
    const dangling = link("dangling", gone);
    fs.rmSync(gone, { recursive: true, force: true });
    assert.throws(() => fleet.resolveConfig({ root, stateRoot: path.join(dangling, "x") }), /cannot be resolved/);
  });
});

/** cli() whose --run is stopped (SIGINT) after `ms`: a supervisor that wrongly starts finishes fast instead of hanging the suite. */
async function cliStopAfter(argv, env, ms) {
  const out = [];
  const err = [];
  const signals = new EventEmitter();
  const timer = setTimeout(() => signals.emit("SIGINT"), ms);
  try {
    const code = await fleet.main(argv, { env, stdout: (s) => out.push(s), stderr: (s) => err.push(s), signals, tunables: FAST });
    return { code, out: out.join(""), err: err.join("") };
  } finally {
    clearTimeout(timer);
  }
}

function ConfigErrorLike(e) {
  return e instanceof Error && /state root|state\/soak|state\/paper/.test(e.message);
}
