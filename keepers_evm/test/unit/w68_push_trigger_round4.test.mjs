// W68 PR #769 fix round 4 (Gemini round-3 review at c7e1836a). Pushed heads are wake-ups only, so the gate verifies
// nothing and keeps no watermark; these tests show each of Gemini's four invariant violations is now impossible or
// harmless, and pin the new wake / health contract:
//   P1-1  a head that ages past maxHeadAgeMs between offer() and take() still wakes; nothing wedges, later heads wake
//   P1-2  (runner level: see stablecoin_depeg_bot / evm_hidden_edges_bot w68_*_push_trigger tests) the poll deadline is
//         independent of wakes
//   P1-3  no resetSequence / first-head verification exists; a fresh-timestamp 28,000,000 first head never stops honest
//         heads from waking; one head = at most one cycle beyond the coalescing rule (same-height fork included)
//   P2-4  eth_chainId formats (see round3 helpers test) and a handshake timeout that closes a silent socket so the normal
//         backoff reconnects it
//   plus: a spamming socket is bounded by the minimum wake spacing, and wake detection stays sub-millisecond.
// Offline only: fake sockets, injected clocks.
import test from "node:test";
import assert from "node:assert/strict";
import { performance } from "node:perf_hooks";

import { createPollDeadline, createPushHeadGate, createPushTriggerSet, DEFAULT_MIN_WAKE_SPACING_MS, WS_CHAIN_ID_TIMEOUT_MS } from "../../push_trigger.mjs";
import { createCoalescedLoop, createWsNewHeadsTrigger as keeperTrigger } from "../../keeper_runner.mjs";
import { createWsNewHeadsTrigger as depegTrigger } from "../../../stablecoin_depeg_bot/depeg_runner.mjs";
import { createWsNewHeadsTrigger as univ4Trigger } from "../../../univ4_fluid_bot/univ4_fluid_runner.mjs";
import { createWsNewHeadsTrigger as hiddenTrigger } from "../../../evm_hidden_edges_bot/hidden_edges_runner.mjs";

const T0 = 1_800_000_000_000;
const HASH = (n, salt = 0) => `0x${(BigInt(n) * 1_000n + BigInt(salt)).toString(16).padStart(64, "0")}`;
const hex = (n) => `0x${BigInt(n).toString(16)}`;
const clock = (start = T0) => {
  const c = { t: start, now: () => c.t };
  return c;
};
const head = (n, ts = T0, salt = 0) => ({ seq: BigInt(n), timestampMs: ts, hash: HASH(n, salt) });

test("P1-1: a head that ages past maxHeadAgeMs between offer() and take() still wakes; the gate never wedges", () => {
  const c = clock();
  const g = createPushHeadGate({ label: "eth", expectedIntervalMs: 12_000, maxHeadAgeMs: 15_000, now: c.now });
  assert.equal(g.offer(head(28_000_000)), true, "an unverifiable high head");
  c.t += 20_000; // the cycle that takes it is late: the head is now older than the freshness bound
  assert.equal(g.take().seq, 28_000_000n, "taken as a wake (the cycle re-reads its own head)");
  for (let n = 20_000_000; n < 20_000_005; n += 1) {
    assert.equal(g.offer(head(n, c.t)), true, `honest head ${n} wakes`);
    assert.equal(g.take().seq, BigInt(n));
  }
  assert.equal(g.healthy(), true, "fresh honest heads keep the stream healthy");
  assert.equal(typeof g.resetSequence, "undefined");
  assert.equal("lastAdmittedSeq" in g.health(), false, "no admitted watermark exists");
  assert.equal("catchUpPending" in g.health(), false, "no catch-up state exists");
});

test("P1-3: a fresh-timestamp 28,000,000 FIRST head never wedges honest heads; there is no first-head verification", () => {
  const g = createPushHeadGate({ label: "eth", expectedIntervalMs: 12_000, maxHeadAgeMs: 15_000, now: () => T0 });
  assert.equal(g.offer(head(28_000_000)), true);
  assert.equal(g.take().seq, 28_000_000n);
  assert.equal(g.offer(head(20_000_000)), true, "a lower honest head is not a regression");
  assert.equal(g.offer(head(20_000_001)), true);
  assert.equal(g.take().seq, 20_000_001n, "latest wins");
  // A bogus head repeated by a second socket is skipped (exact repeat) without masking anything else.
  assert.equal(g.offer(head(28_000_000)), false, "the bogus head again from a second socket: an exact repeat, skipped");
  assert.equal(g.offer(head(20_000_002)), true, "and it masks nothing");
});

test("P1-3: one head = at most one cycle beyond the coalescing rule (fan-in repeat, same-height fork, burst during a cycle)", async () => {
  const g = createPushHeadGate({ label: "eth", expectedIntervalMs: 12_000, maxHeadAgeMs: 15_000, now: () => T0 });
  const set = createPushTriggerSet({ gates: [g], pollMs: 60_000, minWakeSpacingMs: 0 });
  const cycles = [];
  let release = null;
  const loop = createCoalescedLoop(async () => {
    const w = await set.takeWakes();
    if (!w.eth) return; // a queued run whose wake an earlier cycle consumed
    cycles.push(w.eth.hash);
    await new Promise((r) => { release = r; });
  });
  g.offer(head(100)); void loop.trigger();
  for (let i = 0; i < 20 && cycles.length < 1; i += 1) await new Promise((r) => setImmediate(r));
  assert.equal(cycles.length, 1);
  // During cycle 1: the same block from a second endpoint (exact repeat), then a same-height fork and the canonical
  // head again from a third endpoint, then the next block twice.
  assert.equal(g.offer(head(100)), false, "exact repeat: no wake");
  g.offer(head(101, T0, 7)); void loop.trigger();
  g.offer(head(101, T0, 0)); void loop.trigger();
  g.offer(head(101, T0, 7)); // exact repeat of the fork head
  release();
  for (let i = 0; i < 20 && cycles.length < 2; i += 1) await new Promise((r) => setImmediate(r));
  release();
  await loop.trigger();
  for (let i = 0; i < 20; i += 1) await new Promise((r) => setImmediate(r));
  assert.deepEqual(cycles, [HASH(100), HASH(101, 0)], "two cycles for everything above: the coalesced latest head only");
  assert.equal(g.health().wakesCoalesced, 1);
  assert.equal(g.health().duplicates, 2);
});

test("spamming socket: wake-driven cycles are spaced at least minWakeSpacingMs apart (bounded), and nothing is lost", async () => {
  const g = createPushHeadGate({ label: "eth", expectedIntervalMs: 250, now: () => T0 });
  const set = createPushTriggerSet({ gates: [g], pollMs: 60_000, minWakeSpacingMs: 50 });
  const starts = [];
  let last = null;
  const loop = createCoalescedLoop(async () => {
    const w = await set.takeWakes();
    if (!w.eth) return;
    starts.push(performance.now());
    last = w.eth.seq;
  });
  const t0 = performance.now();
  let n = 0;
  while (performance.now() - t0 < 400) {
    n += 1;
    if (g.offer({ seq: n, timestampMs: T0, hash: HASH(n) })) void loop.trigger();
    await new Promise((r) => setImmediate(r));
  }
  await loop.trigger();
  for (let i = 0; i < 40 && g.hasPending(); i += 1) await new Promise((r) => setTimeout(r, 10));
  await loop.trigger();
  assert.ok(n > 100, `the socket spammed ${n} heads`);
  assert.ok(starts.length <= Math.ceil(400 / 50) + 2, `cycles bounded by the spacing: ${starts.length}`);
  for (let i = 1; i < starts.length; i += 1) assert.ok(starts[i] - starts[i - 1] >= 48, `spacing ${starts[i] - starts[i - 1]} ms`);
  assert.equal(last, BigInt(n), "the newest head is still the last one served");
  assert.ok(set.health().spacingWaits >= 1);
  assert.equal(DEFAULT_MIN_WAKE_SPACING_MS, 100);
});

test("poll deadline: wakes never postpone it; consumeIfDue fires once per elapsed deadline", () => {
  const m = { t: 0 };
  const d = createPollDeadline({ pollMs: 300, monoNow: () => m.t });
  for (let i = 0; i < 5; i += 1) {
    m.t += 50; // a wake every 50 ms
    assert.equal(d.consumeIfDue(), false);
  }
  m.t += 60; // 310 ms after the start
  assert.equal(d.consumeIfDue(), true, "due on schedule despite the wakes");
  assert.equal(d.consumeIfDue(), false, "re-armed");
  assert.equal(d.remainingMs(), 300);
  assert.equal(d.consumeIfDue(true), true, "forced (an injected sleep returned)");
});

test("latency: wake detection (offer -> cycle start through takeWakes) stays sub-millisecond", async (t) => {
  const g = createPushHeadGate({ label: "eth", expectedIntervalMs: 1_000, maxHeadAgeMs: 15_000 });
  const set = createPushTriggerSet({ gates: [g], pollMs: 3_000, minWakeSpacingMs: 5 });
  const lat = [];
  let sentAt = 0;
  const loop = createCoalescedLoop(async () => {
    const w = await set.takeWakes();
    if (w.eth) lat.push(performance.now() - sentAt);
  });
  for (let i = 1; i <= 60; i += 1) {
    await new Promise((r) => setTimeout(r, 7)); // idle longer than the spacing, as between real blocks
    sentAt = performance.now();
    if (g.offer({ seq: i, timestampMs: Date.now(), hash: HASH(i) })) await loop.trigger();
  }
  lat.sort((a, b) => a - b);
  const p50 = lat[Math.floor(lat.length / 2)];
  t.diagnostic(`wake detection p50=${p50.toFixed(3)} ms p95=${lat[Math.floor(lat.length * 0.95)].toFixed(3)} ms`);
  assert.equal(lat.length, 60);
  assert.ok(p50 < 1, `p50 ${p50} ms`);
});

const TRIGGERS = [
  { name: "keepers_evm", make: keeperTrigger, env: { KEEPER_LIVE_ARMED: "0" } },
  { name: "stablecoin_depeg_bot", make: depegTrigger, env: { STABLE_DEPEG_LIVE_ARMED: "0" } },
  { name: "univ4_fluid_bot", make: univ4Trigger, env: { UNIV4_FLUID_LIVE_ARMED: "0" } },
  { name: "evm_hidden_edges_bot", make: hiddenTrigger, env: { HIDDEN_EDGES_LIVE_ARMED: "0" } },
];

/** A socket that opens but never answers eth_chainId (unless `answer` is set for its host). */
class SilentWs {
  static sockets = [];
  static answer = {};
  constructor(url) {
    this.url = url;
    this.sent = [];
    this.closed = false;
    this.listeners = new Map();
    SilentWs.sockets.push(this);
    queueMicrotask(() => this.emit("open", {}));
  }
  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }
  send(s) {
    const m = JSON.parse(s);
    this.sent.push(m.method);
    const ans = SilentWs.answer[new URL(this.url).hostname];
    if (m.method === "eth_chainId" && ans) queueMicrotask(() => this.emit("message", { data: JSON.stringify({ jsonrpc: "2.0", id: m.id, result: ans }) }));
  }
  close() {
    if (this.closed) return;
    this.closed = true;
    queueMicrotask(() => this.emit("close", {}));
  }
  emit(type, ev) { for (const fn of this.listeners.get(type) ?? []) fn(ev); }
  head(n) {
    this.emit("message", { data: JSON.stringify({ jsonrpc: "2.0", method: "eth_subscription", params: { subscription: "0x1", result: { number: hex(n), timestamp: hex(Math.floor(Date.now() / 1000)), hash: HASH(n) } } }) });
  }
}

for (const tr of TRIGGERS) {
  test(`${tr.name} createWsNewHeadsTrigger: a silent eth_chainId handshake times out, closes the socket and reconnects with backoff`, async () => {
    SilentWs.sockets.length = 0;
    SilentWs.answer = { "ok.example.invalid": "0X01" };
    const errors = [];
    const seen = [];
    const trig = tr.make({
      urls: ["wss://silent.example.invalid/ws/KEY", "wss://ok.example.invalid/ws/KEY"],
      WebSocketImpl: SilentWs,
      env: tr.env,
      expectedChainId: 1,
      chainIdTimeoutMs: 30,
      reconnectDelayMs: 20,
      maxReconnectDelayMs: 40,
      onHead: (h) => seen.push(h.blockNumber ?? h.number),
      onError: (e) => errors.push(e.error),
    });
    try {
      for (let i = 0; i < 100 && SilentWs.sockets.filter((s) => new URL(s.url).hostname === "silent.example.invalid").length < 3; i += 1) {
        await new Promise((r) => setTimeout(r, 10));
      }
      const silent = SilentWs.sockets.filter((s) => new URL(s.url).hostname === "silent.example.invalid");
      const ok = SilentWs.sockets.filter((s) => new URL(s.url).hostname === "ok.example.invalid");
      assert.ok(silent.length >= 3, `the silent endpoint is reconnected (${silent.length} sockets)`);
      assert.ok(silent.slice(0, -1).every((s) => s.closed), "each silent socket was closed by the timeout");
      assert.ok(silent.every((s) => !s.sent.includes("eth_subscribe")), "a silent socket never subscribes");
      assert.ok(errors.filter((e) => /CHAIN_ID_TIMEOUT/.test(e)).length >= 2);
      assert.equal(ok.length, 1, "the answering socket (\"0X01\") is never timed out");
      assert.deepEqual(ok[0].sent, ["eth_chainId", "eth_subscribe"]);
      assert.equal(ok[0].closed, false);
      ok[0].head(20_000_000);
      assert.deepEqual(seen.map(String), ["20000000"]);
      assert.ok(!errors.join(" ").includes("KEY"), "endpoint secrets never reach the error text");
      assert.equal(WS_CHAIN_ID_TIMEOUT_MS, 5_000);
    } finally {
      trig.close();
    }
  });
}
