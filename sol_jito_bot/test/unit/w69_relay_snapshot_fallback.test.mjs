// W69 (Lane B): sol_jito_bot against the REAL feed sidecars (docs/solana_feed_sidecars.md), offline (loopback only).
//   - SOL_JITO_EVENT_BUS_PORT is read and connects PR #769's push trigger to the real relay's loopback bus: a changed
//     sol_delta wakes a cycle;
//   - relay crash (bus closed) and relay stall (bus silent > 2 s) both return the bot to its poll fallback;
//   - the live snapshot the writer produced (a real mainnet snapshot, public chain data) is consumed by the producer while
//     fresh and refused (no candidates) once stale or missing: never priced from stale data;
//   - the writer CLI: status heartbeat each iteration, no snapshot on a failed fetch, refusal of an armed / keyed env,
//     SIGTERM ends the loop.
import test from "node:test";
import assert from "node:assert/strict";
import { EventEmitter } from "node:events";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { createSolPushTrigger, solPushBusConfig } from "../../sol_jito_runner.mjs";
import { createLiveOpportunityProducer, createPoolSnapshotFileSource, loadProducerConfig } from "../../live_opportunity_producer.mjs";
import { runSnapshotWriter, writeLivePoolSnapshotAtomic } from "../../live_pool_snapshot_writer.mjs";
import { SolanaLaserstreamRelay } from "../../../deploy/solana_laserstream_relay.mjs";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const MAINNET_SNAPSHOT = JSON.parse(fs.readFileSync(path.join(HERE, "..", "fixtures", "w69_mainnet_pool_snapshot.json"), "utf8"));
const EXAMPLE_CONFIG = path.join(HERE, "..", "..", "live_snapshot_config.example.json");
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const mkTmp = (t) => {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), "apex-w69-sol-"));
  t.after(() => fs.rmSync(d, { recursive: true, force: true }));
  return d;
};
async function until(fn, what, timeoutMs = 5_000) {
  const end = Date.now() + timeoutMs;
  while (!fn()) {
    if (Date.now() > end) throw new Error(`timed out: ${what}`);
    await sleep(5);
  }
}

/** A real relay (read-only, no transport) serving its bus on an ephemeral loopback port. */
async function startRelay(t) {
  const relay = new SolanaLaserstreamRelay({ env: {}, persistStatus: false });
  const server = await relay.attachEventBusServer({ port: 0 });
  t.after(() => relay.stop("test_cleanup"));
  return { relay, port: server.address.port };
}
const delta = (relay, contentChanged = true) =>
  relay.eventBus.publish("sol_delta", { address: "Hp53XEtt4S8SvPCXarsLSdGfZBuUr5mMmZmX2DRNXQKp", slot: "478455184", contentChanged });

test("SOL_JITO_EVENT_BUS_PORT is read: the bot's push trigger connects to the real relay bus and a changed delta wakes a cycle", async (t) => {
  const { relay, port } = await startRelay(t);
  const busConfig = solPushBusConfig({ SOL_JITO_EVENT_BUS_PORT: String(port) });
  assert.deepEqual(busConfig, { port, host: "127.0.0.1" });
  let wakes = 0;
  const push = createSolPushTrigger({ busConfig, pollMs: 1000, onTrigger: () => wakes++, minWakeSpacingMs: 0 });
  t.after(() => push.close());
  assert.equal(await push.beginCycle(), true, "the first cycle always runs (polled)");
  await until(() => relay.eventBus.getStats().socketClients === 1, "bot connected to the relay bus");
  relay.eventBus.publish("heartbeat", { slot: "478455183" });
  await sleep(30);
  assert.equal(push.gate.health().healthy, false, "W69 r3: a heartbeat with no delta behind it proves nothing");
  assert.equal(wakes, 0, "a heartbeat is never a wake");
  delta(relay, false);
  await until(() => push.gate.health().healthy === true, "an (unchanged) account delta proves the stream live");
  assert.equal(wakes, 0, "an unchanged delta is not a wake");
  delta(relay, true);
  await until(() => wakes === 1, "changed delta wakes a cycle");
  assert.equal(await push.beginCycle(), true, "the woken cycle runs");
  assert.equal(push.pollTick(), false, "push healthy: the poll timer stays idle");
  assert.equal(push.set.health().mode, "push");
});

test("relay crash: the bus closes and the very next poll tick runs a cycle (fallback to polling at once)", async (t) => {
  const { relay, port } = await startRelay(t);
  const push = createSolPushTrigger({ busConfig: { port, host: "127.0.0.1" }, pollMs: 1000, minWakeSpacingMs: 0 });
  t.after(() => push.close());
  await push.beginCycle();
  await until(() => relay.eventBus.getStats().socketClients === 1, "connected");
  delta(relay, false);
  await until(() => push.pollTick() === false, "push healthy");
  await relay.stop("crash"); // closes the bus server and every client socket
  await until(() => push.gate.health().healthy === false, "stream marked down on close");
  assert.equal(push.pollTick(), true, "poll fallback runs");
  assert.equal(push.set.health().mode, "poll_fallback");
  assert.equal(push.set.health().healthy, false, "keeper_status reports the push trigger unhealthy");
});

test("relay stall: a connected bus silent for more than 2 s returns the bot to polling; the next event restores push", async (t) => {
  const { relay, port } = await startRelay(t);
  let clock = 1_800_000_000_000;
  const push = createSolPushTrigger({ busConfig: { port, host: "127.0.0.1" }, pollMs: 1000, now: () => clock, minWakeSpacingMs: 0 });
  t.after(() => push.close());
  await push.beginCycle();
  await until(() => relay.eventBus.getStats().socketClients === 1, "connected");
  delta(relay, false); // W69 r3: a delta first; the heartbeat below then counts (within SOL_PUSH_DELTA_LIVENESS_MS of it)
  await until(() => push.gate.health().healthy === true, "live");
  assert.equal(push.pollTick(), false);
  clock += 2_500; // no event for 2.5 s (stalled upstream stream / hung relay)
  assert.equal(push.pollTick(), true, "stale bus: poll fallback");
  relay.eventBus.publish("heartbeat", { slot: "2" });
  await until(() => push.gate.health().healthy === true, "fresh again");
  assert.equal(push.pollTick(), false, "push restored");
});

test("the producer consumes the writer's live snapshot file while fresh and refuses it once stale or missing", async (t) => {
  const dir = mkTmp(t);
  const file = path.join(dir, "live_pool_snapshot.json");
  writeLivePoolSnapshotAtomic(file, MAINNET_SNAPSHOT); // what the supervised writer writes (atomic temp + rename)
  const config = loadProducerConfig({ SOL_JITO_POOL_SNAPSHOT_FILE: file });
  assert.equal(config.snapshotFile, file);
  assert.equal(config.snapshotMaxAgeMs, 2_000);
  const producer = createLiveOpportunityProducer({ source: createPoolSnapshotFileSource({ file, maxAgeMs: config.snapshotMaxAgeMs }), config, env: {} });
  const asOf = MAINNET_SNAPSHOT.asOfMs;
  const head = BigInt(MAINNET_SNAPSHOT.slot);
  const fresh = await producer.produce({ headSlot: head, nowMs: asOf + 300 });
  assert.equal(fresh.ok, true, `fresh snapshot accepted (${fresh.reason})`);
  assert.equal(String(fresh.snapshotSlot), MAINNET_SNAPSHOT.slot, "the fresh writer snapshot is the one priced");
  assert.ok(fresh.evaluatedPairs >= 1, "the JitoSOL / Orca pair was evaluated");
  // writer died: the file stops changing and ages past the 2 s bound
  const stale = await producer.produce({ headSlot: head + 10n, nowMs: asOf + 2_001 });
  assert.equal(stale.ok, false);
  assert.equal(stale.reason, "POOL_SNAPSHOT_STALE");
  assert.equal(stale.producedCount + stale.triangularProducedCount, 0, "never a candidate from stale data");
  fs.rmSync(file);
  const missing = await producer.produce({ headSlot: head, nowMs: asOf + 100 });
  assert.equal(missing.reason, "POOL_SNAPSHOT_FILE_MISSING");
  assert.equal(missing.lstOpportunities.length, 0);
});

test("writer CLI: heartbeat every iteration, no snapshot written on a failed fetch, SIGTERM ends the loop", async (t) => {
  const dir = mkTmp(t);
  const out = path.join(dir, "snap.json");
  const signals = new EventEmitter();
  let calls = 0;
  const rpc = { async call() { calls += 1; throw Object.assign(new Error("rpc down"), { code: "RPC_UNAVAILABLE" }); } };
  const lines = [];
  let iterations = 0;
  const code = await runSnapshotWriter(["--config", EXAMPLE_CONFIG, "--out", out, "--interval-ms", "100"], { APEX_FLEET_STATE_DIR: dir }, {
    rpc,
    signals,
    stdout: { write: (s) => lines.push(s) },
    sleep: async () => {
      iterations += 1;
      if (iterations === 3) signals.emit("SIGTERM");
    },
  });
  assert.equal(code, 0, "SIGTERM: clean exit");
  assert.ok(calls >= 3);
  assert.equal(fs.existsSync(out), false, "a failed fetch never writes a snapshot (the old one would age out)");
  const status = JSON.parse(fs.readFileSync(path.join(dir, "writer_status.json"), "utf8"));
  assert.equal(status.iterations, 3);
  assert.equal(status.consecutiveFailures, 3);
  assert.equal(status.lastCode, "RPC_UNAVAILABLE");
  assert.ok(status.heartbeat_ms > 1e12, "heartbeat_ms for the supervisor deadman");
  assert.equal(status.liveBroadcastCapable, false);
  assert.equal(signals.listenerCount("SIGTERM"), 0, "signal handlers removed");
  assert.ok(lines.every((l) => !/https?:\/\//.test(l)), "no RPC URL printed");
});

test("writer CLI refuses an armed or key-bearing env (exit 2) before any RPC", async () => {
  const rpc = { async call() { throw new Error("must not be called"); } };
  const quiet = { write() {} };
  const args = ["--once", "--config", EXAMPLE_CONFIG, "--out", path.join(os.tmpdir(), "never.json")];
  assert.equal(await runSnapshotWriter(args, { SOL_JITO_LIVE_ARMED: "1" }, { rpc, stdout: quiet }), 2);
  assert.equal(await runSnapshotWriter(args, { APEX_SOL_KEYPAIR_FILE: "/k.json" }, { rpc, stdout: quiet }), 2);
  assert.equal(await runSnapshotWriter(args, { SOL_JITO_LIVE_ARMED: "0" }, { rpc: { async call() { throw new Error("x"); } }, stdout: quiet }), 1, "0 is fine (fails only on the fetch)");
});
