import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import { SolanaLaserstreamRelay, buildSampleRelayFrames } from "../solana_laserstream_relay.mjs";
import {
  CALIBRATION_PROBE_OFFSETS_MS, DEAD_AT_24H_RULE, DeadAt24hProbeScheduler,
} from "../shield_calibration_probe.mjs";

const H = 3_600_000;
const answer = (dueMs, { real = "5000000000", holders = 12 } = {}) => ({
  slot: 400_000_000 + Math.floor(dueMs / 400_000), receivedMs: dueMs + 250,
  liquidity: { fdvLamports: "90000000000", realLamports: real },
  holders: { balances: Array.from({ length: holders }, (_, i) => [`holder${i}`, String(1000 + i)]), excluded: ["pool"] },
});

function tempRelay(t, options = {}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "relay-probe-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const feed = path.join(dir, "feed.jsonl");
  let now = 0;
  const relay = new SolanaLaserstreamRelay({
    root: dir, stateRoot: dir, memeFeedPath: feed, feedDurability: "sync-fsync", nowFn: () => now, env: {}, ...options,
  });
  return { relay, feed, setNow: (ms) => { now = ms; } };
}

const launchFrame = () => buildSampleRelayFrames().find((frame) => frame.kind === "meme").payload;

test("W62 LB11: offsets sit inside the 24 h horizon (a probe at exactly 24 h would land after it)", () => {
  assert.deepEqual(CALIBRATION_PROBE_OFFSETS_MS, [23 * H + 30 * 60_000, 24 * H - 60_000]);
  assert.throws(() => new DeadAt24hProbeScheduler({ offsetsMs: [24 * H + 1] }), /horizon/);
});

test("W62 LB11: relay schedules two probes per new mint and emits receipt-stamped liquidity + holders frames", async (t) => {
  const calls = [];
  const { relay, feed, setNow } = tempRelay(t, {
    calibrationProbePool: async ({ launch, dueMs, rule }) => {
      calls.push({ asset: launch.asset, dueMs, rule });
      return answer(dueMs);
    },
  });
  const frame = launchFrame();
  setNow(frame.decision.ms);
  assert.equal(relay.ingestMemeFrame(frame).ok, true);
  assert.equal(relay.calibration.pending(), 2);
  const t0 = Number(frame.launch.at.ms);
  assert.equal((await relay.runCalibrationProbes(t0 + 23 * H)).attempted, 0); // nothing due yet
  setNow(t0 + 24 * H);
  const run = await relay.runCalibrationProbes();
  assert.deepEqual([run.attempted, run.emitted, run.failures.length], [2, 2, 0]);
  assert.deepEqual(calls.map((c) => c.dueMs - t0), CALIBRATION_PROBE_OFFSETS_MS);
  assert.ok(calls.every((c) => c.rule === DEAD_AT_24H_RULE));
  const lines = fs.readFileSync(feed, "utf8").trim().split("\n").map((line) => JSON.parse(line));
  const probes = lines.filter((line) => line.calibrationProbe);
  assert.equal(probes.length, 2);
  for (const probe of probes) {
    assert.deepEqual(probe.events.map((e) => e.kind), ["liquidity", "holders"]);
    const due = probe.calibrationProbe.dueMs;
    assert.equal(probe.events[0].at.ms, due + 250); // receipt clock, never a guessed source time
    assert.ok(probe.events[0].at.ms <= t0 + 24 * H); // inside the label horizon
    assert.equal(probe.launch.asset, frame.launch.asset);
  }
  assert.equal(relay.calibration.pending(), 0);
  assert.equal(relay.ingestMemeFrame({ ...probes[0], decision: { ...probes[1].decision, ms: probes[1].decision.ms + 1 } }).ok, true);
  assert.equal(relay.calibration.pending(), 0); // probe frames and known mints never re-track
  assert.equal(relay.getStatus().calibration.emitted, 2);
});

test("W62 LB11: a failed or malformed probe is counted, not retried, and never blocks the next one", async (t) => {
  let n = 0;
  const { relay, setNow } = tempRelay(t, {
    calibrationProbePool: async ({ dueMs }) => {
      n++;
      if (n === 1) throw new Error("rpc timeout");
      return { ...answer(dueMs), liquidity: { fdvLamports: 1.5, realLamports: "1" } };
    },
  });
  const frame = launchFrame();
  setNow(frame.decision.ms);
  relay.ingestMemeFrame(frame);
  const run = await relay.runCalibrationProbes(Number(frame.launch.at.ms) + 24 * H);
  assert.deepEqual([run.attempted, run.emitted], [2, 0]);
  assert.match(run.failures[0].reason, /rpc timeout/);
  assert.match(run.failures[1].reason, /fdvLamports/);
  assert.equal(relay.calibration.getStats().failed, 2);
});

test("W62 LB11: off without a reader; bounded tracking evicts the oldest mint", (t) => {
  const { relay } = tempRelay(t);
  assert.equal(relay.calibration, null);
  const scheduler = new DeadAt24hProbeScheduler({ maxTracked: 2 });
  for (const asset of ["A", "B", "C"]) scheduler.track({ chain: "solana", venue: "pump.fun", asset, at: { slot: 1, ms: 1_000, index: 0 } });
  assert.equal(scheduler.getStats().trackedMarkets, 2);
  assert.equal(scheduler.getStats().evicted, 1);
  assert.equal(scheduler.pending(), 4);
  assert.throws(() => scheduler.frameFor({}, { dueMs: 10, key: "k", index: 0 }, { ...answer(10), receivedMs: 9 }), /precedes/);
});
