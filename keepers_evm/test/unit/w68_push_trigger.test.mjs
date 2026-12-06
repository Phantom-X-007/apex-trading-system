// W68 push-trigger supervisor: latest-wins, duplicate / stale / future head refusal, stream-gap detection with a pinned
// catch-up read before admission, stale stream -> poll fallback + unhealthy status, the SoakMetrics status hook, the
// loopback relay-bus reader, and keepers_evm main() wired end to end (offline: fake WS, fake fetch, loopback sockets).
import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import net from "node:net";
import os from "node:os";
import path from "node:path";

import {
  PUSH_TRIGGER_SCHEMA,
  catchUpRpcUrlAllowed,
  createEvmPushSet,
  createPushHeadGate,
  createPushTriggerSet,
  evmChainPushProfile,
  pinnedEvmBlockRead,
  takeAdmittedHeads,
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

test("latest-wins: a burst of heads keeps ONE pending head (the newest); duplicates and regressions are dropped", async () => {
  const c = clock();
  const g = createPushHeadGate({ label: "eth", expectedIntervalMs: 12_000, maxHeadAgeMs: 15_000, now: c.now });
  assert.equal(g.offer({ seq: 100n, timestampMs: T0 }), true);
  assert.equal(g.offer({ seq: 101n, timestampMs: T0 }), true);
  assert.equal(g.offer({ seq: 101n, timestampMs: T0 }), false, "second endpoint's duplicate");
  assert.equal(g.offer({ seq: 99n, timestampMs: T0 }), false, "regression");
  assert.equal(g.offer({ seq: 102n, timestampMs: T0 }), true);
  const h = await g.take();
  assert.equal(h.seq, 102n);
  assert.equal(await g.take(), null, "backlog never replays older heads");
  const s = g.health();
  assert.equal(s.coalescedDropped, 2);
  assert.equal(s.duplicates, 2);
  assert.equal(s.admitted, 1);
  assert.equal(s.gapsTotal, 0);
});

test("freshness: a head older than maxHeadAgeMs (or > 3 s in the future) is never admitted, also when it aged in the queue", async () => {
  const c = clock();
  const g = createPushHeadGate({ label: "base", expectedIntervalMs: 2_000, maxHeadAgeMs: 6_000, now: c.now });
  assert.equal(g.offer({ seq: 1n, timestampMs: T0 - 6_001 }), false);
  assert.equal(g.offer({ seq: 2n, timestampMs: T0 + 3_001 }), false);
  assert.equal(g.offer({ seq: 3n, timestampMs: T0 - 1_000 }), true);
  c.t += 5_500; // the cycle that would take it is late: the head is now 6.5 s old
  assert.equal(await g.take(), null);
  const s = g.health();
  assert.equal(s.staleHeadsRejected, 2);
  assert.equal(s.futureHeadsRejected, 1);
  assert.equal(s.admitted, 0);
});

test("gap: the catch-up read runs AT the new head before admission; a failure admits nothing and turns on the poll fallback", async () => {
  const c = clock();
  const calls = [];
  let ok = false;
  const g = createPushHeadGate({
    label: "eth",
    expectedIntervalMs: 2_000,
    maxHeadAgeMs: 15_000,
    now: c.now,
    catchUp: async ({ head, gap }) => {
      calls.push({ seq: head.seq, gap });
      return ok ? { ok: true } : { ok: false, reason: "BLOCK_NOT_FOUND" };
    },
  });
  const set = createPushTriggerSet({ gates: [g], pollMs: 1_000, now: c.now });
  assert.equal(set.pollNeeded(), true, "no event yet: poll");
  g.offer({ seq: 10n, timestampMs: T0 });
  assert.equal((await g.take()).seq, 10n);
  assert.equal(calls.length, 0, "contiguous heads need no catch-up");
  assert.equal(set.pollNeeded(), false, "healthy push suppresses the poll");

  g.offer({ seq: 13n, timestampMs: T0 }); // 11, 12 missed
  assert.equal(await g.take(), null, "not admitted while the catch-up fails");
  assert.deepEqual(calls[0].seq, 13n);
  assert.equal(calls[0].gap.missed, "2");
  assert.equal(set.pollNeeded(), true, "failed catch-up -> poll fallback");
  const bad = set.health();
  assert.equal(bad.mode, "poll_fallback");
  assert.equal(bad.healthy, false);
  assert.equal(bad.streams[0].state, "catch_up_pending");
  assert.equal(bad.streams[0].lastCatchUpReason, "BLOCK_NOT_FOUND");

  ok = true;
  g.offer({ seq: 14n, timestampMs: T0 }); // contiguous, but the catch-up is still owed
  assert.equal((await g.take()).seq, 14n);
  assert.equal(calls.length, 2);
  assert.equal(calls[1].seq, 14n);
  const good = set.health();
  assert.equal(good.healthy, true);
  assert.equal(good.mode, "push");
  assert.equal(good.streams[0].gapsTotal, 1);
  assert.equal(good.streams[0].missedTotal, "2");
  assert.equal(good.streams[0].catchUpsOk, 1);
  assert.equal(good.streams[0].catchUpFailures, 1);
});

test("a throwing catch-up is a failed catch-up (never an admitted head)", async () => {
  const g = createPushHeadGate({ label: "x", expectedIntervalMs: 1_000, catchUp: async () => { throw Object.assign(new Error("boom https://k.example.invalid/KEY"), { code: "ECONNRESET" }); } });
  g.offer({ seq: 1n });
  await g.take();
  g.offer({ seq: 5n });
  assert.equal(await g.take(), null);
  assert.equal(g.health().lastCatchUpReason, "ECONNRESET");
});

test("stale stream: no fresh head within 3 x block time -> unhealthy, poll fallback, counted stale episode; recovers on the next head", async () => {
  const c = clock();
  const g = createPushHeadGate({ label: "base", expectedIntervalMs: 2_000, now: c.now });
  const set = createPushTriggerSet({ gates: [g], pollMs: 1_000, now: c.now });
  g.offer({ seq: 1n, timestampMs: T0 });
  await g.take();
  assert.equal(set.onPollTick(), false);
  c.t += 6_001;
  assert.equal(set.onPollTick(), true);
  const h = set.health();
  assert.equal(h.healthy, false);
  assert.equal(h.streams[0].state, "stale");
  assert.equal(h.streams[0].staleEpisodes, 1);
  assert.equal(h.pollTicksRun, 1);
  assert.equal(h.pollTicksSkipped, 1);
  g.offer({ seq: 2n, timestampMs: c.t });
  assert.equal(set.pollNeeded(), false);
});

test("disconnect: every socket closed -> unhealthy at once (no wait for the stale window); the next fresh head clears it", async () => {
  const c = clock();
  const g = createPushHeadGate({ label: "eth", expectedIntervalMs: 12_000, staleAfterMs: 25_000, now: c.now });
  const set = createPushTriggerSet({ gates: [g], pollMs: 1_000, now: c.now });
  g.offer({ seq: 1n, timestampMs: T0 });
  await g.take();
  assert.equal(set.pollNeeded(), false);
  g.markDown();
  g.markDown();
  assert.equal(set.pollNeeded(), true, "poll fallback on the very next tick");
  assert.equal(set.health().streams[0].state, "disconnected");
  assert.equal(set.health().streams[0].disconnects, 1);
  g.offer({ seq: 2n, timestampMs: T0 });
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
    fetchImpl: async () => { throw new Error("no network in tests"); },
  });
  assert.deepEqual(Object.keys(gates), ["ethereum"]);
  gates.ethereum.offer({ seq: 1n, timestampMs: T0 });
  assert.equal(Object.keys(await takeAdmittedHeads(gates)).length, 1);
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

test("liveness-only events refresh health without a cycle, but a sequence jump forces one; resetSequence re-arms the catch-up", async () => {
  const g = createPushHeadGate({ label: "bus", unit: "bus_seq", expectedIntervalMs: 400 });
  assert.equal(g.offer({ seq: 1 }, { trigger: false }), false);
  assert.equal(g.offer({ seq: 2 }, { trigger: false }), false);
  assert.equal(g.healthy(), true);
  assert.equal(g.offer({ seq: 3, topic: "sol_delta" }), true);
  assert.equal((await g.take()).seq, 3n);
  assert.equal(g.offer({ seq: 7 }, { trigger: false }), true, "gap forces a catch-up cycle");
  assert.equal((await g.take()).seq, 7n, "no pinned read: the cycle's own re-read is the catch-up");
  assert.equal(g.health().gapsTotal, 1);
  g.resetSequence(); // relay restarted: its sequence starts again at 1
  assert.equal(g.offer({ seq: 1 }, { trigger: false }), true, "first event after a reconnect forces one cycle");
  assert.equal((await g.take()).seq, 1n);
  assert.equal(g.offer({ seq: 2 }, { trigger: false }), false);
});

test("pinnedEvmBlockRead: exact block + hash match, reorg -> HASH_MISMATCH, lagging provider retried, refused URLs never fetched", async () => {
  const seen = [];
  const blockReply = (n, hash) => ({ json: async () => ({ jsonrpc: "2.0", id: 1, result: { number: `0x${n.toString(16)}`, hash, timestamp: "0x6b08c7ff" } }) });
  let lag = 1;
  const fetchImpl = async (url, init) => {
    const body = JSON.parse(init.body);
    seen.push({ url, method: body.method, params: body.params });
    if (lag-- > 0) return { json: async () => ({ jsonrpc: "2.0", id: 1, result: null }) };
    return blockReply(0x103, HASH(0xabc));
  };
  const ok = await pinnedEvmBlockRead({ urls: ["https://rpc.example.invalid/KEY"], blockNumber: 0x103n, expectedHash: HASH(0xabc), fetchImpl, retryDelayMs: 1 });
  assert.equal(ok.ok, true);
  assert.equal(ok.blockNumber, 0x103n);
  assert.deepEqual(seen.map((s) => s.params), [["0x103", false], ["0x103", false]], "pinned to the head, retried once");
  const reorg = await pinnedEvmBlockRead({ urls: ["https://rpc.example.invalid/KEY"], blockNumber: 0x103n, expectedHash: HASH(0xdef), fetchImpl, attempts: 1 });
  assert.deepEqual(reorg, { ok: false, reason: "HASH_MISMATCH" });
  seen.length = 0;
  const refused = await pinnedEvmBlockRead({
    urls: ["http://public.example.invalid", "https://user:pw@rpc.example.invalid", "ftp://x.example.invalid"],
    blockNumber: 1n,
    expectedHash: HASH(1),
    fetchImpl,
  });
  assert.deepEqual(refused, { ok: false, reason: "NO_CATCH_UP_RPC" });
  assert.equal(seen.length, 0);
  assert.equal(catchUpRpcUrlAllowed("http://127.0.0.1:8545"), true);
  const err = await pinnedEvmBlockRead({ urls: ["https://rpc.example.invalid/SECRET"], blockNumber: 5n, expectedHash: HASH(5), fetchImpl: async () => { throw new Error("https://rpc.example.invalid/SECRET down"); }, attempts: 1 });
  assert.deepEqual(err, { ok: false, reason: "RPC_ERROR" });
  assert.ok(!JSON.stringify(err).includes("SECRET"));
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

test("keepers_evm main(): newHeads drive cycles; a gap with a failed pinned catch-up admits nothing and the poll fallback runs; status reports it", async () => {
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
  const head = (n) => ({
    data: JSON.stringify({ jsonrpc: "2.0", method: "eth_subscription", params: { result: { number: `0x${n.toString(16)}`, hash: HASH(n), timestamp: `0x${Math.floor(Date.now() / 1000).toString(16)}` } } }),
  });
  const lines = [];
  const catchUps = [];
  let catchUpOk = false;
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
        maxCycles: 4,
        pushCatchUpFactory: () => async ({ head: h }) => {
          catchUps.push(h.seq);
          return catchUpOk ? { ok: true } : { ok: false, reason: "BLOCK_NOT_FOUND" };
        },
        stdout: { write: (s) => lines.push(s) },
        stderr: { write: () => {} },
      },
    );
    await waitCycles(1); // the initial cycle
    await new Promise((r) => setTimeout(r, 20));
    sockets[0].emit("message", head(0x100));
    await waitCycles(2); // push-triggered
    const pushedAt = Date.now();
    sockets[0].emit("message", head(0x103)); // 0x101, 0x102 missed
    await new Promise((r) => setTimeout(r, 40));
    assert.deepEqual(catchUps, [0x103n]);
    assert.equal(cyclesSeen(), 2, "the gapped head is not admitted while its catch-up fails");
    await waitCycles(3); // the poll fallback (250 ms) runs the cycle instead
    assert.ok(Date.now() - pushedAt >= 150, "cycle 3 came from the poll timer");
    const st = JSON.parse(fs.readFileSync(statusPath, "utf8")).soakMetrics.pushTrigger;
    assert.equal(st.schema, PUSH_TRIGGER_SCHEMA);
    assert.equal(st.healthy, false);
    assert.equal(st.mode, "poll_fallback");
    assert.equal(st.streams[0].label, "ethereum");
    assert.equal(st.streams[0].gapsTotal, 1);
    assert.equal(st.streams[0].lastGap.missed, "2");
    assert.equal(st.streams[0].catchUpFailures, 1);
    catchUpOk = true;
    sockets[0].emit("message", head(0x104));
    assert.equal(await run, 0);
    assert.deepEqual(catchUps, [0x103n, 0x104n], "the owed catch-up runs pinned at the next head before it is admitted");
    const done = JSON.parse(fs.readFileSync(statusPath, "utf8")).soakMetrics.pushTrigger;
    assert.equal(done.healthy, true);
    assert.equal(done.streams[0].lastAdmittedSeq, String(0x104));
    assert.ok(!lines.join("").includes("WS_SECRET_1"));
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
