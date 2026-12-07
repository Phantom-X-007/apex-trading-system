#!/usr/bin/env node
/**
 * W69 offline benchmark: relay publish -> sol_jito_bot cycle start, over the REAL path the supervised EU host runs.
 *
 *   deploy/solana_laserstream_relay.mjs SolanaLaserstreamRelay event bus (loopback NDJSON server, 127.0.0.1:0)
 *     -> PR #769 createSolPushTrigger (solPushBusConfig from SOL_JITO_EVENT_BUS_PORT; loopback_bus_trigger client;
 *        push gate offer; trigger set takeWakes with the production 100 ms minimum wake spacing)
 *     -> createCoalescedLoop: cycle start = the loop task's first line (after beginCycle()).
 * Latency = cycle start - the instant before `publish()` of a changed `sol_delta` (same process, performance.now()).
 * Deltas are spaced 120-240 ms apart (above the wake spacing, so the number is the path itself, not the deliberate
 * spacing). Loopback only, no network, no key. Relay and bot share one event loop here; on the host they are two
 * processes on one machine (one more context switch).
 *
 *   node deploy/benchmark_sol_push_latency.mjs [--events 40] [--json]
 */
import path from "node:path";
import { performance } from "node:perf_hooks";
import { pathToFileURL } from "node:url";

import { SolanaLaserstreamRelay } from "./solana_laserstream_relay.mjs";
import { createCoalescedLoop } from "../sol_jito_bot/sol_rpc_safety.mjs";
import { createSolPushTrigger, solPushBusConfig } from "../sol_jito_bot/sol_jito_runner.mjs";

const argValue = (name, dflt) => {
  const i = process.argv.indexOf(`--${name}`);
  return i >= 0 ? Number(process.argv[i + 1]) : dflt;
};
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const pct = (sorted, p) => sorted[Math.min(sorted.length - 1, Math.floor((p / 100) * sorted.length))];

export async function runRelayPushLatencyBench({ events = 40, minGapMs = 120, maxGapMs = 240 } = {}) {
  const relay = new SolanaLaserstreamRelay({ env: {}, persistStatus: false });
  const server = await relay.attachEventBusServer({ port: 0 });
  const busConfig = solPushBusConfig({ SOL_JITO_EVENT_BUS_PORT: String(server.address.port) });
  let publishedAt = null;
  const samplesMs = [];
  let push = null;
  const loop = createCoalescedLoop(async () => {
    if (!(await push.beginCycle())) return;
    if (publishedAt !== null) {
      samplesMs.push(performance.now() - publishedAt);
      publishedAt = null;
    }
  });
  push = createSolPushTrigger({ busConfig, pollMs: 1000, onTrigger: () => void loop.trigger() });
  try {
    await loop.trigger(); // the first (polled) cycle
    const connectBy = performance.now() + 5_000;
    while (relay.eventBus.getStats().socketClients < 1) {
      if (performance.now() > connectBy) throw new Error("bot never connected to the relay bus");
      await sleep(5);
    }
    relay.eventBus.publish("heartbeat", { slot: "1" });
    await sleep(minGapMs);
    for (let i = 0; i < events; i++) {
      publishedAt = performance.now();
      relay.eventBus.publish("sol_delta", { address: "Hp53XEtt4S8SvPCXarsLSdGfZBuUr5mMmZmX2DRNXQKp", slot: String(2 + i), contentChanged: true });
      await sleep(minGapMs + Math.random() * (maxGapMs - minGapMs));
    }
  } finally {
    push.close();
    await loop.idle();
    await relay.stop("bench_done");
  }
  const sorted = [...samplesMs].sort((a, b) => a - b);
  const us = (ms) => Math.round(ms * 1000);
  return {
    schema: "apex.sol_jito_bot.bench.relay_push_latency.v1",
    path: "relay bus publish -> loopback NDJSON -> createSolPushTrigger -> coalesced loop cycle start",
    events,
    measured: sorted.length,
    p50_us: us(pct(sorted, 50)),
    p90_us: us(pct(sorted, 90)),
    p99_us: us(pct(sorted, 99)),
    max_us: us(sorted.at(-1)),
    mean_us: us(sorted.reduce((a, b) => a + b, 0) / Math.max(1, sorted.length)),
  };
}

if (process.argv[1] && pathToFileURL(path.resolve(process.argv[1])).href === import.meta.url) {
  const report = await runRelayPushLatencyBench({ events: argValue("events", 40) });
  process.stdout.write(process.argv.includes("--json") ? `${JSON.stringify(report)}\n` : `${JSON.stringify(report, null, 2)}\n`);
}
