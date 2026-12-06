// W68 PR #769 fix round 2 (Gemini review at c588cc9f): push-gate admission can never fail open.
//   - an undated head is refused once a freshness bound is set
//   - the age check runs BEFORE the head touches the sequence watermark / catch-up state
//   - every createWsNewHeadsTrigger advances its watermark only when the gate accepted the head, so a bad endpoint's
//     far-future head can never mask later honest heads
//   - a same-height head with a different hash (reorg / canonical head after a fork head) is admitted and caught up
//   - the pinned catch-up read requires the 32-byte hash and age-checks the RPC block's own timestamp
//   - the loopback bus reader resets its backoff only after a stable connection and reports every close
// Offline only: fake sockets, injected fetch, loopback servers.
import test from "node:test";
import assert from "node:assert/strict";
import net from "node:net";

import { createEvmCatchUp, createPushHeadGate, pinnedEvmBlockRead } from "../../push_trigger.mjs";
import { createLoopbackBusTrigger } from "../../loopback_bus_trigger.mjs";
import { createWsNewHeadsTrigger as keeperTrigger } from "../../keeper_runner.mjs";
import { createWsNewHeadsTrigger as depegTrigger } from "../../../stablecoin_depeg_bot/depeg_runner.mjs";
import { createWsNewHeadsTrigger as univ4Trigger } from "../../../univ4_fluid_bot/univ4_fluid_runner.mjs";
import { createWsNewHeadsTrigger as hiddenTrigger } from "../../../evm_hidden_edges_bot/hidden_edges_runner.mjs";

const T0 = 1_800_000_000_000;
const clock = (start = T0) => {
  const c = { t: start, now: () => c.t };
  return c;
};
const HASH = (n, salt = 0) => `0x${(BigInt(n) * 1_000n + BigInt(salt)).toString(16).padStart(64, "0")}`;
const hex = (n) => `0x${BigInt(n).toString(16)}`;

test("missing timestamp: refused when the gate has a freshness bound (no fail-open); allowed on a bound-less stream", async () => {
  const c = clock();
  const g = createPushHeadGate({ label: "base", expectedIntervalMs: 2_000, maxHeadAgeMs: 6_000, now: c.now });
  assert.equal(g.offer({ seq: 100n, hash: HASH(100) }), false, "no timestamp, bound set -> refused");
  assert.equal(g.offer({ seq: 100n, timestampMs: null, hash: HASH(100) }), false);
  const s = g.health();
  assert.equal(s.missingTimestampRejected, 2);
  assert.equal(s.lastSeq, null, "a refused head never sets the watermark");
  assert.equal(s.healthy, false, "an undated head never proves the stream live");
  assert.equal(g.offer({ seq: 100n, timestampMs: T0, hash: HASH(100) }), true);

  const bus = createPushHeadGate({ label: "bus", unit: "bus_seq", expectedIntervalMs: 400, now: c.now });
  assert.equal(bus.offer({ seq: 1 }), true, "a sequenced bus with no age bound carries no timestamps");
});

test("watermark not poisoned: a rejected future / stale head moves neither lastSeq nor the catch-up state", async () => {
  const c = clock();
  const catchUps = [];
  const g = createPushHeadGate({
    label: "base", expectedIntervalMs: 2_000, maxHeadAgeMs: 6_000, now: c.now,
    catchUp: async ({ head }) => { catchUps.push(head.seq); return { ok: true }; },
  });
  assert.equal(g.offer({ seq: 100n, timestampMs: T0, hash: HASH(100) }), true);
  assert.equal((await g.take()).seq, 100n);
  assert.equal(g.offer({ seq: 999_999n, timestampMs: T0 + 3_600_000, hash: HASH(999_999) }), false, "far-future head");
  assert.equal(g.offer({ seq: 105n, timestampMs: T0 - 60_000, hash: HASH(105) }), false, "stale head");
  let s = g.health();
  assert.equal(s.lastSeq, "100");
  assert.equal(s.gapsTotal, 0, "a rejected head records no gap");
  assert.equal(s.catchUpRequired, false, "a rejected head arms no catch-up");
  assert.equal(g.offer({ seq: 101n, timestampMs: T0, hash: HASH(101) }), true, "the honest next head is admitted");
  assert.equal(g.offer({ seq: 102n, timestampMs: T0, hash: HASH(102) }), true);
  assert.equal((await g.take()).seq, 102n);
  s = g.health();
  assert.equal(s.lastSeq, "102");
  assert.equal(s.futureHeadsRejected, 1);
  assert.equal(s.staleHeadsRejected, 1);
  assert.deepEqual(catchUps, [], "contiguous honest heads need no catch-up");
});

test("same-height reorg: a different 32-byte hash at the same height is admitted and verified by the pinned read", async () => {
  const c = clock();
  const reads = [];
  const g = createPushHeadGate({
    label: "eth", expectedIntervalMs: 12_000, maxHeadAgeMs: 15_000, now: c.now,
    catchUp: async ({ head }) => { reads.push([head.seq, head.hash]); return { ok: true }; },
  });
  assert.equal(g.offer({ seq: 101n, timestampMs: T0, hash: HASH(101, 1) }), true);
  assert.equal((await g.take()).hash, HASH(101, 1));
  assert.equal(g.offer({ seq: 101n, timestampMs: T0, hash: HASH(101, 1) }), false, "same hash = duplicate");
  assert.equal(g.offer({ seq: 101n, timestampMs: T0 }), false, "same height without a hash = duplicate");
  assert.equal(g.offer({ seq: 101n, timestampMs: T0, hash: HASH(101, 2) }), true, "same height, new hash = reorg");
  const h = await g.take();
  assert.equal(h.hash, HASH(101, 2));
  assert.deepEqual(reads, [[101n, HASH(101, 2)]], "the replacement head is verified by the pinned read");
  assert.equal(g.health().sameHeightReorgs, 1);
  assert.equal(g.offer({ seq: 100n, timestampMs: T0, hash: HASH(100, 9) }), false, "a lower height is still a regression");
});

test("a fork head's failed catch-up is cleared by the canonical head of the same height from a second socket", async () => {
  const c = clock();
  const canonical = HASH(102, 0);
  const g = createPushHeadGate({
    label: "eth", expectedIntervalMs: 12_000, maxHeadAgeMs: 15_000, now: c.now,
    catchUp: async ({ head }) => (head.hash === canonical ? { ok: true } : { ok: false, reason: "HASH_MISMATCH" }),
  });
  assert.equal(g.offer({ seq: 100n, timestampMs: T0, hash: HASH(100) }), true);
  await g.take();
  assert.equal(g.offer({ seq: 102n, timestampMs: T0, hash: HASH(102, 7) }), true, "socket A: fork head after a gap");
  assert.equal(await g.take(), null);
  assert.equal(g.health().state, "catch_up_pending");
  assert.equal(g.offer({ seq: 102n, timestampMs: T0, hash: canonical }), true, "socket B: canonical head, same height");
  const h = await g.take();
  assert.equal(h.hash, canonical);
  const s = g.health();
  assert.equal(s.state, "live");
  assert.equal(s.catchUpPending, false);
  assert.equal(s.lastAdmittedSeq, "102");
});

const TRIGGERS = [
  { name: "keepers_evm", make: keeperTrigger, env: { KEEPER_LIVE_ARMED: "0" }, num: (h) => h.blockNumber },
  { name: "stablecoin_depeg_bot", make: depegTrigger, env: { STABLE_DEPEG_LIVE_ARMED: "0" }, num: (h) => h.blockNumber },
  { name: "univ4_fluid_bot", make: univ4Trigger, env: { UNIV4_FLUID_LIVE_ARMED: "0" }, num: (h) => h.number },
  { name: "evm_hidden_edges_bot", make: hiddenTrigger, env: { HIDDEN_EDGES_LIVE_ARMED: "0" }, num: (h) => h.number },
];

class FakeWs {
  static sockets = [];
  constructor(url) {
    this.url = url;
    this.listeners = new Map();
    FakeWs.sockets.push(this);
  }
  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }
  send() {}
  close() {}
  emit(type, ev) { for (const fn of this.listeners.get(type) ?? []) fn(ev); }
  head(n, tsMs, hash) {
    this.emit("message", { data: JSON.stringify({ jsonrpc: "2.0", method: "eth_subscription", params: { subscription: "0x1", result: { number: hex(n), timestamp: hex(Math.floor(tsMs / 1000)), hash } } }) });
  }
}

for (const tr of TRIGGERS) {
  test(`${tr.name} createWsNewHeadsTrigger: a gate-rejected head never advances the watermark; a same-height new hash passes`, () => {
    FakeWs.sockets.length = 0;
    const c = clock();
    const gate = createPushHeadGate({ label: "base", expectedIntervalMs: 2_000, maxHeadAgeMs: 6_000, now: c.now });
    const seen = [];
    const trig = tr.make({
      urls: ["wss://bad.example.invalid/ws", "wss://good.example.invalid/ws"],
      WebSocketImpl: FakeWs,
      env: tr.env,
      reconnectDelayMs: 60_000,
      onHead: (h) => {
        const n = tr.num(h);
        seen.push(n);
        return gate.offer({ seq: n, timestampMs: h.timestampS === null ? null : h.timestampS * 1000n, hash: h.hash });
      },
    });
    try {
      const [bad, good] = FakeWs.sockets;
      good.head(100, T0, HASH(100));
      bad.head(999_999, T0 + 3_600_000, HASH(999_999)); // a bad provider's head an hour in the future
      good.head(101, T0, HASH(101));
      good.head(102, T0, HASH(102));
      assert.deepEqual(seen, [100n, 999_999n, 101n, 102n], "the honest heads still reach the gate");
      assert.equal(trig.stats().lastAcceptedBlock, "102");
      assert.equal(gate.health().lastSeq, "102");
      assert.equal(gate.health().futureHeadsRejected, 1);
      bad.head(102, T0, HASH(102, 5)); // same height, other fork
      assert.deepEqual(seen.at(-1), 102n);
      assert.equal(seen.length, 5, "a same-height head with a new hash is passed on");
      good.head(102, T0, HASH(102)); // and back: the hash differs from the last ACCEPTED one again
      assert.equal(seen.length, 6);
      good.head(102, T0, HASH(102)); // exact duplicate
      assert.equal(seen.length, 6, "an exact duplicate is not");
      assert.equal(gate.health().sameHeightReorgs, 2);
    } finally {
      trig.close();
    }
  });
}

test("pinnedEvmBlockRead: a 32-byte expected hash is required; the RPC block's own timestamp is age-checked", async () => {
  let fetched = 0;
  const now = () => T0;
  const reply = (ts, hash = HASH(0x103)) => async () => {
    fetched += 1;
    return { json: async () => ({ jsonrpc: "2.0", id: 1, result: { number: "0x103", hash, ...(ts === undefined ? {} : { timestamp: ts }) } }) };
  };
  const base = { urls: ["https://rpc.example.invalid/KEY"], blockNumber: 0x103n, attempts: 1, now };
  assert.deepEqual(await pinnedEvmBlockRead({ ...base, fetchImpl: reply(hex(T0 / 1000)) }), { ok: false, reason: "NO_EXPECTED_HASH" });
  assert.deepEqual(await pinnedEvmBlockRead({ ...base, expectedHash: "0xabc", fetchImpl: reply(hex(T0 / 1000)) }), { ok: false, reason: "NO_EXPECTED_HASH" });
  assert.equal(fetched, 0, "no hash -> no read at all");
  const ok = await pinnedEvmBlockRead({ ...base, expectedHash: HASH(0x103), maxAgeMs: 15_000, fetchImpl: reply(hex(T0 / 1000 - 10)) });
  assert.equal(ok.ok, true);
  assert.deepEqual(await pinnedEvmBlockRead({ ...base, expectedHash: HASH(0x103), maxAgeMs: 15_000, fetchImpl: reply(hex(T0 / 1000 - 3_600)) }), { ok: false, reason: "STALE_BLOCK" });
  assert.deepEqual(await pinnedEvmBlockRead({ ...base, expectedHash: HASH(0x103), fetchImpl: reply(hex(T0 / 1000 + 3_600)) }), { ok: false, reason: "FUTURE_BLOCK" });
  assert.deepEqual(await pinnedEvmBlockRead({ ...base, expectedHash: HASH(0x103), fetchImpl: reply(undefined) }), { ok: false, reason: "NO_TIMESTAMP" });

  // createEvmCatchUp takes the calling gate's maxHeadAgeMs; the gate passes it, so a stale pinned block fails the catch-up.
  const catchUp = createEvmCatchUp({ urls: base.urls, fetchImpl: reply(hex(T0 / 1000 - 60)), now, attempts: 1 });
  const g = createPushHeadGate({ label: "base", expectedIntervalMs: 2_000, maxHeadAgeMs: 6_000, now, catchUp });
  assert.equal(g.offer({ seq: 0x100n, timestampMs: T0, hash: HASH(0x100) }), true);
  await g.take();
  assert.equal(g.offer({ seq: 0x103n, timestampMs: T0, hash: HASH(0x103) }), true, "gap -> pinned catch-up");
  assert.equal(await g.take(), null);
  assert.equal(g.health().lastCatchUpReason, "STALE_BLOCK");
});

test("loopback bus reader: onClose fires on every disconnect; the backoff is NOT reset by a connect that drops at once", async (t) => {
  let accepted = 0;
  const server = net.createServer((s) => {
    accepted += 1;
    s.on("error", () => {});
    s.destroy(); // accept, then drop immediately (a crash-looping relay)
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  let closes = 0;
  const bus = createLoopbackBusTrigger({
    port: server.address().port,
    reconnectDelayMs: 20,
    maxReconnectDelayMs: 5_000,
    stableResetMs: 10_000,
    onClose: () => { closes += 1; },
  });
  t.after(() => {
    bus.close();
    return new Promise((r) => server.close(r));
  });
  await new Promise((r) => setTimeout(r, 400));
  // 20 + 40 + 80 + 160 ms = 300 ms: ~5 connects with a growing backoff; a reset-on-connect loop would reconnect every
  // 20 ms (~15-20 connects in 400 ms).
  assert.ok(accepted >= 2, `reconnects (${accepted})`);
  assert.ok(accepted <= 7, `backoff must keep growing across instant drops (connects in 400 ms: ${accepted})`);
  assert.ok(closes >= 2, "every close is reported");
});
