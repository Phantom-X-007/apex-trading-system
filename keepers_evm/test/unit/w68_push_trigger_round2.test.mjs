// W68 PR #769 fix round 2, revised in round 4 (pushed heads are wake-ups only; the gate verifies nothing):
//   - every createWsNewHeadsTrigger passes on every head except an exact repeat (same number + hash) of the last one it
//     passed on, so a bad endpoint's far-future / bogus head can never mask later honest heads
//   - the loopback bus reader resets its backoff only after a stable connection and reports every close
// Round 4 removed: the undated-head refusal, the "watermark not poisoned" / same-height reorg / fork catch-up gate tests
// and the pinnedEvmBlockRead tests (the gate keeps no watermark and runs no catch-up read any more; see
// w68_push_trigger.test.mjs and w68_push_trigger_round4.test.mjs for the wake / health semantics that replaced them).
// Offline only: fake sockets, loopback servers.
import test from "node:test";
import assert from "node:assert/strict";
import net from "node:net";

import { createPushHeadGate } from "../../push_trigger.mjs";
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
  test(`${tr.name} createWsNewHeadsTrigger: a bogus far-future head never masks honest heads; only an exact repeat is filtered`, () => {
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
      assert.equal(gate.health().wakesRequested, 4, "every head woke (wake-up only)");
      assert.equal(gate.health().insaneTimestamps, 1, "the far-future head never proved the stream healthy");
      bad.head(102, T0, HASH(102, 5)); // same height, other fork: a new head
      assert.equal(seen.length, 5);
      good.head(102, T0, HASH(102)); // differs from the last head passed on: passed on, the gate skips the exact repeat
      assert.equal(seen.length, 6);
      assert.equal(gate.health().duplicates, 1);
      good.head(102, T0, HASH(102)); // exact repeat of the last head passed on
      assert.equal(seen.length, 6, "an exact repeat is filtered by the trigger");
    } finally {
      trig.close();
    }
  });
}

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
