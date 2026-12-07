// W68 push-trigger supervisor (round 4: wake / health only): latest-wins pending wake, exact-repeat dedup, health from
// sane timestamps (never a wake filter), stale / disconnected stream -> poll fallback + unhealthy status, coverage,
// chain profiles, liveness-only events, the SoakMetrics status hook, the loopback relay-bus reader, and keepers_evm main()
// wired end to end (offline: fake WS, loopback sockets).
import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import net from "node:net";
import os from "node:os";
import path from "node:path";

import {
  PUSH_TRIGGER_SCHEMA,
  createEvmPushSet,
  createPushHeadGate,
  createPushTriggerSet,
  evmChainPushProfile,
} from "../../push_trigger.mjs";
import { createLoopbackBusTrigger } from "../../loopback_bus_trigger.mjs";
import { SoakMetrics } from "../../soak_metrics.mjs";
import { createWsNewHeadsTrigger, main as runKeeperMain } from "../../keeper_runner.mjs";

const T0 = 1_800_000_000_000;
const clock = (start = T0) => {
  const c = { t: start, now: () => c.t };
  return c;
};
const HASH = (n) => `0x${n.toString(16).padStart(64, "0")}`;

test("latest-wins: a burst keeps ONE pending wake (the newest); only exact repeats (number + hash) are skipped", () => {
  const c = clock();
  const g = createPushHeadGate({ label: "eth", expectedIntervalMs: 12_000, maxHeadAgeMs: 15_000, now: c.now });
  assert.equal(g.offer({ seq: 100n, timestampMs: T0, hash: HASH(100) }), true);
  assert.equal(g.offer({ seq: 101n, timestampMs: T0, hash: HASH(101) }), true);
  assert.equal(g.offer({ seq: 101n, timestampMs: T0, hash: HASH(101) }), false, "second endpoint's exact repeat");
  assert.equal(g.offer({ seq: 99n, timestampMs: T0, hash: HASH(99) }), true, "a lower head is NOT refused (wake-up only)");
  assert.equal(g.offer({ seq: 102n, timestampMs: T0, hash: HASH(102) }), true);
  const h = g.take();
  assert.equal(h.seq, 102n);
  assert.equal(g.take(), null, "one slot: a burst never replays");
  const s = g.health();
  assert.equal(s.wakesRequested, 4);
  assert.equal(s.wakesCoalesced, 3);
  assert.equal(s.duplicates, 1);
  assert.equal(s.lastSeq, "102", "observation only");
  assert.equal(g.offer({ seq: 103n, timestampMs: T0 }), true, "no hash: never deduplicated");
  assert.equal(g.offer({ seq: 103n, timestampMs: T0 }), true);
});

test("timestamps decide health only: stale / future / undated heads still wake but never prove the stream live", () => {
  const c = clock();
  const g = createPushHeadGate({ label: "base", expectedIntervalMs: 2_000, maxHeadAgeMs: 6_000, now: c.now });
  assert.equal(g.offer({ seq: 1n, timestampMs: T0 - 6_001 }), true);
  assert.equal(g.offer({ seq: 2n, timestampMs: T0 + 6_001 }), true);
  assert.equal(g.offer({ seq: 3n }), true);
  assert.equal(g.healthy(), false);
  assert.equal(g.health().state, "no_sane_head");
  assert.equal(g.health().insaneTimestamps, 3);
  assert.equal(g.offer({ seq: 4n, timestampMs: T0 + 5_000 }), true, "within the bound either way");
  assert.equal(g.healthy(), true);
  assert.equal(g.offer({ seq: "bad" }), false, "unparseable sequence: no wake");
  assert.equal(g.offer({ timestampMs: T0 }), false, "missing sequence on a sequenced stream: no wake");
  assert.equal(g.health().invalidHeads, 2);
});

test("stale stream: no sane head within 3 x block time -> unhealthy, poll fallback, counted stale episode; recovers on the next head", () => {
  const c = clock();
  const g = createPushHeadGate({ label: "base", expectedIntervalMs: 2_000, now: c.now });
  const set = createPushTriggerSet({ gates: [g], pollMs: 1_000, now: c.now });
  assert.equal(set.pollNeeded(), true, "no event yet: poll");
  g.offer({ seq: 1n, timestampMs: T0 });
  assert.equal(set.onPollTick(), false);
  c.t += 6_001;
  assert.equal(set.onPollTick(), true);
  const h = set.health();
  assert.equal(h.healthy, false);
  assert.equal(h.mode, "poll_fallback");
  assert.equal(h.streams[0].state, "stale");
  assert.equal(h.streams[0].staleEpisodes, 1);
  assert.equal(h.pollTicksRun, 1);
  assert.equal(h.pollTicksSkipped, 1);
  g.offer({ seq: 2n, timestampMs: c.t });
  assert.equal(set.pollNeeded(), false);
  assert.equal(set.health().mode, "push");
});

test("disconnect: every socket closed -> unhealthy at once (no wait for the stale window); the next sane head clears it", () => {
  const c = clock();
  const g = createPushHeadGate({ label: "eth", expectedIntervalMs: 12_000, staleAfterMs: 25_000, maxHeadAgeMs: 15_000, now: c.now });
  const set = createPushTriggerSet({ gates: [g], pollMs: 1_000, now: c.now });
  g.offer({ seq: 1n, timestampMs: T0 });
  assert.equal(set.pollNeeded(), false);
  g.markDown();
  g.markDown();
  assert.equal(set.pollNeeded(), true, "poll fallback on the very next tick");
  assert.equal(set.health().streams[0].state, "disconnected");
  assert.equal(set.health().streams[0].disconnects, 1);
  g.offer({ seq: 2n, timestampMs: T0 - 3_600_000 });
  assert.equal(set.pollNeeded(), true, "an insane head after a reconnect does not clear it");
  g.offer({ seq: 3n, timestampMs: T0 });
  assert.equal(set.pollNeeded(), false);

  // the real keepers_evm WS trigger reports a close with the number of sockets still open
  const sockets = [];
  class FakeWs {
    constructor() { this.listeners = new Map(); sockets.push(this); }
    addEventListener(type, fn) { if (!this.listeners.has(type)) this.listeners.set(type, []); this.listeners.get(type).push(fn); }
    send() {}
    emit(type, ev) { for (const fn of this.listeners.get(type) ?? []) fn(ev); }
    close() {}
  }
  const closes = [];
  const trig = createWsNewHeadsTrigger({ urls: ["wss://a.example.invalid/ws", "wss://b.example.invalid/ws"], WebSocketImpl: FakeWs, env: { KEEPER_LIVE_ARMED: "0" }, reconnectDelayMs: 60_000, onClose: (e) => closes.push(e.openSockets) });
  sockets[0].emit("close", {});
  sockets[1].emit("close", {});
  trig.close();
  assert.deepEqual(closes, [1, 0], "only the last close reports the stream down");
});

test("coverage: a scanned chain without WS keeps the poll on even while the other stream is healthy (mode push+poll)", async () => {
  const c = clock();
  const { set, gates } = createEvmPushSet({
    chains: [
      { label: "ethereum", wsUrls: ["wss://eth.example.invalid/ws"], rpcUrls: [] },
      { label: "base", wsUrls: [], rpcUrls: ["https://base.example.invalid"] },
      { label: "arbitrum", wsUrls: [], rpcUrls: [] }, // not scanned: does not count
    ],
    now: c.now,
  });
  assert.deepEqual(Object.keys(gates), ["ethereum"]);
  gates.ethereum.offer({ seq: 1n, timestampMs: T0 });
  assert.deepEqual(Object.keys(await set.takeWakes()), ["ethereum"]);
  assert.deepEqual(await set.takeWakes(), {}, "consumed");
  assert.equal(set.pollNeeded(), true);
  assert.equal(set.health().mode, "push+poll");
  const none = createEvmPushSet({ chains: [{ label: "ethereum", wsUrls: [], rpcUrls: ["https://x.example.invalid"] }] });
  assert.equal(none.set.health().mode, "poll_only");
  assert.equal(none.set.health().healthy, null);
  assert.equal(none.set.health().schema, PUSH_TRIGGER_SCHEMA);
});

test("chain profiles: block time and head-age bound per chain; unknown chains get the conservative profile", () => {
  assert.deepEqual(evmChainPushProfile("ethereum"), { expectedIntervalMs: 12_000, maxHeadAgeMs: 15_000, staleAfterMs: 25_000 });
  assert.equal(evmChainPushProfile(8453).expectedIntervalMs, 2_000);
  assert.equal(evmChainPushProfile("42161").maxHeadAgeMs, 3_000);
  assert.deepEqual(evmChainPushProfile(123456), { expectedIntervalMs: 2_000, maxHeadAgeMs: 15_000 });
  for (const p of ["ethereum", "base", "arbitrum", "hyperevm", "avalanche", "xlayer", "plasma"]) {
    assert.ok(evmChainPushProfile(p).maxHeadAgeMs <= 15_000, p);
  }
});

test("liveness-only events refresh health without a wake; sequence-less streams accept events without a seq", () => {
  const c = clock();
  const g = createPushHeadGate({ label: "bus", unit: "bus_event", expectedIntervalMs: 400, staleAfterMs: 2_000, requireSeq: false, now: c.now });
  assert.equal(g.offer({ topic: "heartbeat" }, { trigger: false }), false);
  assert.equal(g.healthy(), true);
  assert.equal(g.hasPending(), false);
  assert.equal(g.offer({ topic: "sol_delta" }), true);
  assert.equal(g.take().topic, "sol_delta");
  // a relay restart numbering from 1 again is irrelevant: nothing is tracked by sequence
  assert.equal(g.offer({ seq: 1, topic: "sol_delta" }), true);
  assert.equal(g.offer({ seq: 1, topic: "sol_delta" }), true, "no hash: never deduplicated");
  c.t += 2_001;
  assert.equal(g.healthy(), false);
});

test("SoakMetrics: the attached push-trigger block is embedded fresh in every snapshot (even a cached one); a throwing hook is a counted fault", () => {
  let n = 0;
  const soak = new SoakMetrics({ nowFn: () => T0, snapshotMinMs: 60_000 });
  assert.equal(soak.snapshot().pushTrigger, undefined, "absent unless attached (v1 shape unchanged)");
  soak.attachPushTrigger(() => ({ schema: PUSH_TRIGGER_SCHEMA, n: ++n }));
  assert.equal(soak.snapshot().pushTrigger.n, 1);
  assert.equal(soak.snapshot().pushTrigger.n, 2, "cached counters, fresh health");
  const s2 = new SoakMetrics({ nowFn: () => T0 });
  s2.attachPushTrigger(() => { throw new Error("x"); });
  const snap = s2.snapshot({ force: true });
  assert.equal(snap.pushTrigger, undefined);
  assert.equal(snap.metricsFaultsTotal, 1);
});

test("loopback bus reader: topic filter, reconnect with backoff after the relay drops the socket, loopback-only", async (t) => {
  assert.throws(() => createLoopbackBusTrigger({ port: 1, host: "10.0.0.1" }), /loopback/);
  assert.throws(() => createLoopbackBusTrigger({ port: 0 }), /1-65535/);
  let conns = 0;
  const server = net.createServer((sock) => {
    conns += 1;
    sock.on("error", () => {});
    sock.write(`${JSON.stringify({ seq: conns * 10, topic: "logs", payload: {} })}\n`);
    sock.write(`${JSON.stringify({ seq: conns * 10 + 1, topic: "sol_delta", payload: { contentChanged: true } })}\n`);
    if (conns === 1) setTimeout(() => sock.destroy(), 20); // relay drops the first connection
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  const events = [];
  let connects = 0;
  const bus = createLoopbackBusTrigger({
    port: server.address().port,
    topics: ["sol_delta"],
    reconnectDelayMs: 10,
    onConnect: () => { connects += 1; },
    onEvent: (e) => events.push(e),
  });
  t.after(() => {
    bus.close();
    return new Promise((r) => server.close(r));
  });
  for (let i = 0; i < 100 && events.length < 2; i += 1) await new Promise((r) => setTimeout(r, 10));
  assert.deepEqual(events.map((e) => [e.seq, e.topic]), [[11, "sol_delta"], [21, "sol_delta"]]);
  assert.equal(connects, 2);
  assert.equal(bus.stats().disconnects >= 1, true);
});

test("keepers_evm main(): newHeads wake cycles (gapped / lower / repeated-height heads included); an unhealthy stream lets the poll run; status reports it", async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w68-push-"));
  const sockets = [];
  class FakeWs {
    constructor(url) {
      this.url = url;
      this.listeners = new Map();
      this.closed = false;
      sockets.push(this);
      queueMicrotask(() => this.emit("open", {}));
    }
    addEventListener(type, fn) {
      if (!this.listeners.has(type)) this.listeners.set(type, []);
      this.listeners.get(type).push(fn);
    }
    send(s) { const m = JSON.parse(s); if (m.method === "eth_chainId") queueMicrotask(() => this.emit("message", { data: JSON.stringify({ jsonrpc: "2.0", id: m.id, result: "0x1" }) })); }
    emit(type, ev) { for (const fn of this.listeners.get(type) ?? []) fn(ev); }
    close() { this.closed = true; }
  }
  const head = (n, tsS = Math.floor(Date.now() / 1000)) => ({
    data: JSON.stringify({ jsonrpc: "2.0", method: "eth_subscription", params: { result: { number: `0x${n.toString(16)}`, hash: HASH(n), timestamp: `0x${tsS.toString(16)}` } } }),
  });
  const lines = [];
  const statusPath = path.join(dir, "keeper_status.json");
  const cyclesSeen = () => lines.filter((l) => l.includes('"durationMs"')).length;
  const waitCycles = async (n) => {
    for (let i = 0; i < 300 && cyclesSeen() < n; i += 1) await new Promise((r) => setTimeout(r, 10));
    assert.ok(cyclesSeen() >= n, `expected ${n} cycles, saw ${cyclesSeen()}`);
  };
  try {
    const run = runKeeperMain(
      ["--poll-ms", "250", "--state-dir", dir],
      { KEEPER_LIVE_ARMED: "0", KEEPER_ETH_WS_URLS: "wss://eth-ws.example.invalid/v2/WS_SECRET_1" },
      {
        WebSocketImpl: FakeWs,
        maxCycles: 5,
        stdout: { write: (s) => lines.push(s) },
        stderr: { write: () => {} },
      },
    );
    await waitCycles(1); // the initial cycle
    await new Promise((r) => setTimeout(r, 20));
    sockets[0].emit("message", head(0x100));
    await waitCycles(2); // push-woken
    await new Promise((r) => setTimeout(r, 120)); // past the min wake spacing
    sockets[0].emit("message", head(0x103)); // a gap: still just a wake
    await waitCycles(3);
    await new Promise((r) => setTimeout(r, 120));
    sockets[0].emit("message", head(0x103)); // exact repeat: no wake
    await new Promise((r) => setTimeout(r, 40));
    assert.equal(cyclesSeen(), 3, "an exact repeat starts no cycle");
    // A 1-hour-stale head still wakes (the cycle reads its own head) but the stream is unhealthy, so the poll runs.
    sockets[0].emit("message", head(0x102, Math.floor(Date.now() / 1000) - 3_600));
    await waitCycles(4);
    const st = JSON.parse(fs.readFileSync(statusPath, "utf8")).soakMetrics.pushTrigger;
    assert.equal(st.schema, PUSH_TRIGGER_SCHEMA);
    assert.equal(st.streams[0].label, "ethereum");
    // (the exact repeat was already dropped by the trigger's own fan-in filter, before the gate)
    assert.equal(st.streams[0].insaneTimestamps, 1);
    sockets[0].emit("close", {}); // every socket gone -> the poll fallback (250 ms) runs the next cycle
    const closedAt = Date.now();
    assert.equal(await run, 0);
    assert.ok(Date.now() - closedAt < 2_000, "the poll took over promptly");
    const done = JSON.parse(fs.readFileSync(statusPath, "utf8")).soakMetrics.pushTrigger;
    assert.equal(done.healthy, false);
    assert.equal(done.mode, "poll_fallback");
    assert.equal(done.streams[0].state, "disconnected");
    assert.ok(done.wakeCycles >= 3);
    assert.ok(done.pollTicksRun >= 1);
    assert.ok(!lines.join("").includes("WS_SECRET_1"));
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
