/**
 * W69 (Lane B): the Solana feed sidecars under deploy/fleet_supervisor.mjs (docs/solana_feed_sidecars.md).
 *   - eu-solana-push supervises sol_laserstream_relay + sol_snapshot_writer next to the two Solana bots (opt-in: the
 *     default tables and every existing profile are unchanged);
 *   - run mode launches both with an ALLOWLISTED env: no *_ARMED variable, no signing key, while the bots are armed;
 *   - a sidecar whose heartbeat stops is deadman-stopped and respawned;
 *   - allowLive on a sidecar and inconsistent wiring are refused before anything spawns.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { after, describe, it } from "node:test";

import * as fleet from "../../deploy/fleet_supervisor.mjs";
import { enforceRelayDisarmed } from "../../deploy/solana_laserstream_relay.mjs";

const tmpDirs = [];
const supervisors = [];
after(async () => {
  for (const s of supervisors) {
    try {
      await s.shutdown("test_cleanup");
      s.killAllNow();
    } catch {
      /* already stopped */
    }
  }
  for (const d of tmpDirs) fs.rmSync(d, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
});
const mkTmp = () => {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), "apex-w69-sidecar-"));
  tmpDirs.push(d);
  return d;
};
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
async function waitFor(fn, { timeout = 20_000, what = "condition" } = {}) {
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

/** The test process env minus every arming flag and fleet variable, plus `extra`. */
function baseEnv(extra = {}) {
  const env = {};
  for (const [k, v] of Object.entries(process.env)) if (!/ARMED/i.test(k) && !k.startsWith("APEX_FLEET_") && !k.startsWith("SOL_") && !k.startsWith("MEME_")) env[k] = v;
  return { ...env, ...extra };
}

const KEYPAIR_ARRAY = `[${Array.from({ length: 64 }, (_, i) => (i * 7) % 256).join(",")}]`;
// Fake credentials built at run time (no secret-shaped literal in the source: security_audit hardcoded_secrets).
const FAKE_UUID = ["0f1e2d3c", "4b5a", "6978", "8796", "a5b4c3d2e1f0"].join("-");
const FAKE_API_KEY = ["jup", "live", "0123456789abcdef"].join("_");
const FAKE_TG_TOKEN = [String(123456789), "A".repeat(35)].join(":");
/** Every arming flag ON and every key a Solana host carries: what an ARMED EU host's env file holds. */
const ARMED_HOST_ENV = {
  APEX_FLEET_LIVE_ARMED: "1",
  SOL_JITO_LIVE_ARMED: "1",
  MEME_JITO_LIVE_ARMED: "1",
  APEX_SOLANA_JITO_LIVE_ARMED: "1",
  SOL_RELAY_LIVE_ARMED: "1",
  APEX_SOL_KEYPAIR_FILE: "/etc/apex/keys/sol_jito.json",
  MEME_JITO_PRIVATE_KEY_FILE: "/etc/apex/keys/meme.json",
  MEME_JITO_PRIVATE_KEY: KEYPAIR_ARRAY,
  SOL_JITO_AUTH_UUID: FAKE_UUID,
  SOL_JITO_JUPITER_API_KEY: FAKE_API_KEY,
  SOL_RELAY_LEAKED_KEYPAIR: KEYPAIR_ARRAY,
  SOL_RELAY_ENDPOINT: "https://eu.laserstream.example.invalid/?api-key=0123456789abcdef0123",
  SOL_RELAY_X_TOKEN: "relay-x-token-0123456789",
  SOL_RELAY_STREAM: "live-grpc",
  SOL_RELAY_EVENT_BUS_PORT: "7311",
  SOL_JITO_EVENT_BUS_PORT: "7311",
  SOL_JITO_SNAPSHOT_CONFIG: "sol_jito_bot/live_snapshot_config.example.json",
  SOL_JITO_POOL_SNAPSHOT_FILE: "state/paper/sol_snapshot_writer/live_pool_snapshot.json",
  SOL_JITO_SNAPSHOT_RPC_URLS: "https://eu-sol.example.invalid/?api-key=0123456789abcdef0123",
  SOL_RPC_PRIMARY_URL: "https://eu-sol.example.invalid/?api-key=0123456789abcdef0123",
  TELEGRAM_BOT_TOKEN: FAKE_TG_TOKEN,
};
const KEY_NAME_RE = /PRIVATE_?KEY|KEY_?PAIR|KEYPAIR|AUTH_UUID|API_KEY|TELEGRAM|^APEX_SOL_/i;

describe("W69 Solana feed sidecars: supervisor entries", () => {
  it("eu-solana-push supervises the relay and the snapshot writer next to both Solana bots; existing tables are unchanged", () => {
    const cfg = fleet.resolveConfig({ profile: "eu-solana-push" });
    const plan = fleet.buildPlan(cfg, baseEnv());
    const supervised = plan.bots.filter((b) => b.plan === "SUPERVISE").map((b) => b.id).sort();
    assert.deepEqual(supervised, ["meme_jito_bot", "sol_jito_bot", "sol_laserstream_relay", "sol_snapshot_writer"]);
    const byId = Object.fromEntries(plan.bots.map((b) => [b.id, b]));
    assert.equal(byId.sol_laserstream_relay.entry, "deploy/solana_laserstream_relay.mjs");
    assert.equal(byId.sol_snapshot_writer.entry, "sol_jito_bot/live_pool_snapshot_writer.mjs");
    assert.equal(byId.sol_laserstream_relay.status_file, "state/paper/sol_laserstream_relay/relay_status.json");
    assert.equal(byId.sol_snapshot_writer.status_file, "state/paper/sol_snapshot_writer/writer_status.json");
    assert.equal(byId.sol_laserstream_relay.deadman_stale_ms, 15_000);
    for (const id of ["sol_laserstream_relay", "sol_snapshot_writer"]) assert.equal(byId[id].live_armed_effective, "0");
    // opt-in only: the 11-bot table and the pre-existing profiles do not grow
    assert.equal(fleet.FLEET.length, 11);
    assert.ok(!fleet.FLEET.some((b) => b.readOnlySidecar));
    assert.deepEqual([...fleet.VPS_PROFILES["eu-solana-meme"]], ["sol_jito_bot", "meme_jito_bot"]);
    assert.ok(!fleet.resolveConfig({ profile: "solana" }).bots.some((b) => b.readOnlySidecar));
    assert.ok(fleet.resolveConfig({ only: ["sol_laserstream_relay"] }).bots.find((b) => b.id === "sol_laserstream_relay").enabled);
  });

  it("the relay and the writer never receive an *_ARMED variable or a key, even from a fully armed host env", () => {
    const cfg = fleet.resolveConfig({ profile: "eu-solana-push" });
    const relay = cfg.bots.find((b) => b.id === "sol_laserstream_relay");
    const writer = cfg.bots.find((b) => b.id === "sol_snapshot_writer");
    for (const spec of [relay, writer]) {
      const env = fleet.buildChildEnv(baseEnv(ARMED_HOST_ENV), spec, { fleetLiveArmed: true });
      assert.deepEqual(Object.keys(env).filter((k) => /ARMED/i.test(k)), [], `${spec.id}: no arming flag at all`);
      assert.deepEqual(Object.keys(env).filter((k) => KEY_NAME_RE.test(k)), [], `${spec.id}: no key / token name`);
      assert.ok(!Object.values(env).some((v) => v === KEYPAIR_ARRAY), `${spec.id}: no keypair value under any name`);
      assert.equal(env.APEX_FLEET_SUPERVISED, "1");
      assert.equal(env.APEX_FLEET_STATE_DIR, spec.stateDir);
    }
    const relayEnv = fleet.buildChildEnv(baseEnv(ARMED_HOST_ENV), relay, { fleetLiveArmed: true });
    assert.equal(relayEnv.SOL_RELAY_X_TOKEN, ARMED_HOST_ENV.SOL_RELAY_X_TOKEN, "the relay's own provider token");
    assert.equal(relayEnv.SOL_RELAY_ENDPOINT, ARMED_HOST_ENV.SOL_RELAY_ENDPOINT);
    assert.equal(relayEnv.SOL_RPC_PRIMARY_URL, undefined, "no sibling endpoint");
    const writerEnv = fleet.buildChildEnv(baseEnv(ARMED_HOST_ENV), writer, { fleetLiveArmed: true });
    assert.equal(writerEnv.SOL_JITO_SNAPSHOT_RPC_URLS, ARMED_HOST_ENV.SOL_JITO_SNAPSHOT_RPC_URLS);
    assert.equal(writerEnv.SOL_RELAY_X_TOKEN, undefined, "the writer never sees the relay token");
    // the bots themselves still get their own arming flags under the same armed host env (allowLive + fleet flag)
    const solBot = fleet.resolveConfig({ profile: "eu-solana-push", bots: { sol_jito_bot: { allowLive: true } } }).bots.find((b) => b.id === "sol_jito_bot");
    assert.equal(fleet.buildChildEnv(baseEnv(ARMED_HOST_ENV), solBot, { fleetLiveArmed: true }).SOL_JITO_LIVE_ARMED, "1");
  });

  it("the relay keeps its own arming refusal: the raw armed host env is refused, the env the supervisor builds from it passes", () => {
    assert.throws(() => enforceRelayDisarmed(baseEnv(ARMED_HOST_ENV)), /LIVE_ARMED|must be "0"|must be 0/);
    const relaySpec = fleet.resolveConfig({ profile: "eu-solana-push" }).bots.find((b) => b.id === "sol_laserstream_relay");
    const env = fleet.buildChildEnv(baseEnv(ARMED_HOST_ENV), relaySpec, { fleetLiveArmed: true });
    assert.equal(enforceRelayDisarmed(env).mode, "DISARMED_READ_ONLY_RELAY");
  });

  it("allowLive on a sidecar is a config error, and so is a --config override naming a sidecar outside the opt-in", () => {
    assert.throws(() => fleet.resolveConfig({ profile: "eu-solana-push", bots: { sol_laserstream_relay: { allowLive: true } } }), /read-only sidecar/);
    assert.throws(() => fleet.resolveConfig({ profile: "eu-solana-meme", bots: { sol_snapshot_writer: { enabled: true } } }), /opt-in Solana feed sidecar/);
  });

  it("inconsistent wiring is refused before any spawn: bus mismatch, a second snapshot writer, a writer without config", async () => {
    const cfg = fleet.resolveConfig({ profile: "eu-solana-push" });
    // W69 r3: a complete push host also names the relay endpoint, its subscription and the writer's RPC list
    const ok = { SOL_RELAY_EVENT_BUS_PORT: "7311", SOL_JITO_EVENT_BUS_PORT: "7311", SOL_JITO_SNAPSHOT_CONFIG: "c.json", SOL_JITO_POOL_SNAPSHOT_FILE: "s.json", SOL_RELAY_ENDPOINT: "https://eu.laserstream.example.invalid", SOL_RELAY_PROGRAMS: "whirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc", SOL_JITO_SNAPSHOT_RPC_URLS: "https://eu-sol.example.invalid" };
    assert.deepEqual(fleet.assertSolanaFeedWiring(cfg, ok), { relay: true, writer: true, relayBus: { kind: "port", port: 7311 }, botBus: { kind: "port", port: 7311 }, hostKeys: { keys: 0, unreadable: [] } });
    assert.throws(() => fleet.assertSolanaFeedWiring(cfg, { ...ok, SOL_JITO_EVENT_BUS_PORT: "7312" }), /must equal the relay/);
    assert.throws(() => fleet.assertSolanaFeedWiring(cfg, { ...ok, SOL_JITO_EVENT_BUS_PORT: "" }), /is unset: the bot would silently poll/);
    assert.throws(() => fleet.assertSolanaFeedWiring(cfg, { ...ok, SOL_JITO_LIVE_SNAPSHOT_CONFIG_FILE: "w.json" }), /both write/);
    assert.throws(() => fleet.assertSolanaFeedWiring(cfg, { ...ok, SOL_JITO_SNAPSHOT_CONFIG: "" }), /needs SOL_JITO_SNAPSHOT_CONFIG/);
    // a host without the sidecars is untouched by the rule
    assert.equal(fleet.assertSolanaFeedWiring(fleet.resolveConfig({ profile: "eu-solana-meme" }), {}).relay, false);
    const errs = [];
    const code = await fleet.main(["--run", "--profile", "eu-solana-push"], { env: baseEnv({ ...ok, SOL_JITO_EVENT_BUS_PORT: "9999" }), stdout: () => {}, stderr: (s) => errs.push(s) });
    assert.equal(code, fleet.EXIT.USAGE);
    assert.match(errs.join(""), /must equal the relay/);
  });
});

/** A sidecar stand-in that records its env (names + the arming / key subset) and beats its status file. */
const SIDECAR_STUB = `
const fs = require("fs"), path = require("path");
const dir = process.env.APEX_FLEET_STATE_DIR;
fs.mkdirSync(dir, { recursive: true });
const status = path.join(dir, process.env.APEX_FLEET_BOT_ID === "sol_laserstream_relay" ? "relay_status.json" : "writer_status.json");
fs.writeFileSync(path.join(dir, "env_" + process.pid + ".json"), JSON.stringify(process.env));
const beat = () => fs.writeFileSync(status, JSON.stringify({ heartbeat_ms: Date.now() }));
beat();
const stopAfter = Number(process.env.STUB_STOP_BEATING_AFTER_MS || 0);
const started = Date.now();
setInterval(() => { if (!stopAfter || Date.now() - started < stopAfter) beat(); }, 30);
`;

describe("W69 Solana feed sidecars: run mode", () => {
  const FAST = { tickMs: 20, gracefulStopMs: 1_000, crashWindowMs: 3_600_000, maxCrashesInWindow: 100, backoffBaseMs: 40, backoffMaxMs: 160, stableRunMs: 600_000, heartbeatStaleMs: 600_000, heartbeatGraceMs: 200, statusIntervalMs: 50, onceTimeoutMs: 20_000 };
  const stubTable = (extraEnvById = {}) =>
    fleet.SOLANA_FEED_SIDECARS.map((s) => ({
      ...s,
      command: process.execPath,
      args: ["-e", SIDECAR_STUB],
      envAllow: [...s.envAllow, ...(extraEnvById[s.id] ?? [])],
    }));

  it("the supervisor launches the relay and the writer under an armed host env; each child sees no *_ARMED and no key", async (ctx) => {
    const root = mkTmp();
    const cfg = fleet.resolveConfig({ root, fleet: stubTable(), tunables: FAST });
    const sup = new fleet.FleetSupervisor({ cfg, env: baseEnv({ ...ARMED_HOST_ENV, APEX_FLEET_HOST_ID: "w69-test-host" }), lock: false });
    supervisors.push(sup);
    ctx.after(async () => {
      await sup.shutdown("test_cleanup");
      sup.killAllNow();
    });
    sup.start();
    const dumps = {};
    for (const id of ["sol_laserstream_relay", "sol_snapshot_writer"]) {
      const dir = path.join(cfg.stateRoot, id);
      dumps[id] = await waitFor(() => {
        const f = fs.existsSync(dir) && fs.readdirSync(dir).find((n) => n.startsWith("env_"));
        return f ? JSON.parse(fs.readFileSync(path.join(dir, f), "utf8")) : null;
      }, { what: `${id} env dump` });
      assert.equal(sup.bots.get(id).state, "RUNNING");
      assert.equal(dumps[id].APEX_FLEET_BOT_ID, id);
      assert.deepEqual(Object.keys(dumps[id]).filter((k) => /ARMED/i.test(k)), [], `${id}: no arming flag`);
      assert.deepEqual(Object.keys(dumps[id]).filter((k) => KEY_NAME_RE.test(k)), [], `${id}: no key`);
    }
    assert.equal(dumps.sol_laserstream_relay.SOL_RELAY_STREAM, "live-grpc");
    assert.equal(dumps.sol_snapshot_writer.SOL_JITO_POOL_SNAPSHOT_FILE, ARMED_HOST_ENV.SOL_JITO_POOL_SNAPSHOT_FILE);
    await sup.shutdown("test_done");
  });

  it("a sidecar whose heartbeat stops is deadman-stopped and respawned (a hung relay never keeps a stale bus up)", async (ctx) => {
    const root = mkTmp();
    const table = stubTable({ sol_laserstream_relay: [/^STUB_STOP_BEATING_AFTER_MS$/] }).filter((s) => s.id === "sol_laserstream_relay");
    const cfg = fleet.resolveConfig({ root, fleet: table, tunables: FAST, bots: { sol_laserstream_relay: { heartbeatStaleMs: 400 } } });
    const sup = new fleet.FleetSupervisor({ cfg, env: baseEnv({ STUB_STOP_BEATING_AFTER_MS: "300" }), lock: false });
    supervisors.push(sup);
    ctx.after(async () => {
      await sup.shutdown("test_cleanup");
      sup.killAllNow();
    });
    sup.start();
    const bot = sup.bots.get("sol_laserstream_relay");
    const firstPid = await waitFor(() => bot.pid, { what: "relay spawn" });
    await waitFor(() => bot.deadmanStopsTotal >= 1, { what: "deadman stop" });
    await waitFor(() => bot.pid && bot.pid !== firstPid, { what: "respawn" });
    await sup.shutdown("test_done");
  });
});
