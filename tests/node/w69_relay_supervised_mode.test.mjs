/**
 * W69 (Lane A, stacked on the Lane B sidecar PR): deploy/solana_laserstream_relay.mjs supervised mode.
 *   - the relay keeps refusing an armed env on its own, and runs on the env the supervisor builds from that armed host;
 *   - supervised, it takes SOL_RELAY_* settings from its scoped env, serves the bus, rewrites relay_status.json with
 *     heartbeat_ms every second (the supervisor deadman), and a live stream that ends exits 1 (restart), never 0;
 *   - a supervised relay without a live mode is refused (exit 2);
 *   - latency bench smoke: every relay delta starts a sol_jito_bot cycle over the real loopback push path.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { after, describe, it } from "node:test";

import * as fleet from "../../deploy/fleet_supervisor.mjs";
import { main as relayMain, relayArgvFromEnv } from "../../deploy/solana_laserstream_relay.mjs";
import { runRelayPushLatencyBench } from "../../deploy/benchmark_sol_push_latency.mjs";

const tmpDirs = [];
after(() => {
  for (const d of tmpDirs) fs.rmSync(d, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
});
const mkTmp = () => {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), "apex-w69-relay-"));
  tmpDirs.push(d);
  return d;
};
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
function baseEnv(extra = {}) {
  const env = {};
  for (const [k, v] of Object.entries(process.env)) if (!/ARMED/i.test(k) && !k.startsWith("APEX_FLEET_") && !k.startsWith("SOL_") && !k.startsWith("MEME_")) env[k] = v;
  return { ...env, ...extra };
}
const ARMED_HOST_ENV = {
  APEX_FLEET_LIVE_ARMED: "1",
  SOL_JITO_LIVE_ARMED: "1",
  MEME_JITO_LIVE_ARMED: "1",
  SOL_RELAY_LIVE_ARMED: "1",
  APEX_SOL_KEYPAIR_FILE: "/etc/apex/keys/sol_jito.json",
  SOL_RELAY_STREAM: "live-ws",
  SOL_RELAY_ENDPOINT: "wss://relay.example.invalid/stream",
  SOL_RELAY_EVENT_BUS_PORT: "0",
};
const quiet = { write() {} };
async function withQuietStderr(fn) {
  const orig = process.stderr.write;
  const errs = [];
  process.stderr.write = (s) => (errs.push(String(s)), true);
  try {
    return { result: await fn(), errs: errs.join("") };
  } finally {
    process.stderr.write = orig;
  }
}

describe("W69 relay supervised mode", () => {
  it("relayArgvFromEnv maps the SOL_RELAY_* settings and the supervisor state dir to CLI defaults", () => {
    assert.deepEqual(relayArgvFromEnv({ SOL_RELAY_STREAM: "live-grpc", SOL_RELAY_EVENT_BUS_PORT: "7311", SOL_RELAY_PROGRAMS: "a,b", APEX_FLEET_STATE_DIR: "/s", SOL_RELAY_X_TOKEN: "t" }),
      ["--mode", "live-grpc", "--event-bus-port", "7311", "--programs", "a,b", "--state-dir", "/s"]);
    assert.deepEqual(relayArgvFromEnv({}), []);
  });

  it("an armed host env is refused by the relay itself; the supervisor-built env from the same host runs, heartbeats and exits 1 at stream end", async () => {
    const refused = await withQuietStderr(() => relayMain([], baseEnv(ARMED_HOST_ENV), { stdout: quiet }));
    assert.equal(refused.result, 2, "raw armed host env: refused");
    assert.match(refused.errs, /LIVE_ARMED|must be "0"|must be 0/);
    const stateDir = mkTmp();
    const relaySpec = { ...fleet.resolveConfig({ profile: "eu-solana-push" }).bots.find((b) => b.id === "sol_laserstream_relay"), stateDir };
    const env = fleet.buildChildEnv(baseEnv(ARMED_HOST_ENV), relaySpec, { fleetLiveArmed: true });
    assert.deepEqual(Object.keys(env).filter((k) => /ARMED/i.test(k)), []);
    let connected = false;
    const transportFactory = ({ mode }) => {
      assert.equal(mode, "live-ws");
      return {
        async connect({ onHeartbeat }) {
          connected = true;
          onHeartbeat({ slot: "310000001", receivedAtMs: Date.now() });
          await sleep(1_300); // at least one periodic heartbeat write (1 s)
        },
        async disconnect() {},
      };
    };
    const { result: code } = await withQuietStderr(() => relayMain([], env, { stdout: quiet, transportFactory }));
    assert.ok(connected);
    assert.equal(code, 1, "a supervised live stream that ended is a failure the supervisor restarts, never COMPLETED");
    const status = JSON.parse(fs.readFileSync(path.join(stateDir, "relay_status.json"), "utf8"));
    assert.ok(Number.isSafeInteger(status.heartbeat_ms) && status.heartbeat_ms > 1e12, "heartbeat_ms for the deadman");
    assert.equal(status.mode, "DISARMED_READ_ONLY_RELAY");
    assert.equal(status.eventBus.servers, 0, "bus server closed on stop");
  });

  it("a supervised relay without a live mode is refused (exit 2); an unsupervised one keeps the old replay default", async () => {
    const relaySpec = { ...fleet.resolveConfig({ profile: "eu-solana-push" }).bots.find((b) => b.id === "sol_laserstream_relay"), stateDir: mkTmp() };
    const replayEnv = fleet.buildChildEnv(baseEnv({ SOL_RELAY_STREAM: "replay" }), relaySpec);
    const { result, errs } = await withQuietStderr(() => relayMain([], replayEnv, { stdout: quiet }));
    assert.equal(result, 2);
    assert.match(errs, /needs SOL_RELAY_STREAM=live-grpc or live-ws/);
    assert.equal(await relayMain(["--once"], baseEnv({ SOL_RELAY_STREAM: "live-grpc" }), { stdout: quiet }), 0, "unsupervised: env ignored");
  });

  it("latency bench smoke: every relay delta starts a bot cycle over the real loopback push path", async () => {
    const r = await runRelayPushLatencyBench({ events: 8, minGapMs: 110, maxGapMs: 130 });
    assert.equal(r.measured, 8, "one cycle per delta");
    // sub-millisecond on an idle host (bench: p50 ~0.25 ms); the bound here is loose for shared CI machines
    assert.ok(r.p50_us > 0 && r.p50_us < 50_000, `p50 ${r.p50_us} us`);
  });
});
