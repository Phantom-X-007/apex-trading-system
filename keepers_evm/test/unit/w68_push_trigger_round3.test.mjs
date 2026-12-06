// W68 PR #769 fix round 3 (Gemini review at 7f9c3029), revised in round 4:
//   every newHeads socket proves its chain (eth_chainId) before it subscribes, and a wrong-chain socket is refused for
//   good; a bogus high head from a same-chain socket never filters later honest heads.
// Round 4 removed the per-head catch-up race tests (P1-2 gap / fork heads landing during a catch-up read, bounded take
// rounds, resetSequence discarding an in-flight catch-up) and the admitted-watermark tests (P1-3 refused 28,000,000 head,
// benign fork refusal): the gate no longer runs catch-up reads nor keeps watermarks, so those states cannot exist. The
// replacements (no wedge, honest heads keep waking) live in w68_push_trigger_round4.test.mjs.
// Offline only: fake sockets.
import test from "node:test";
import assert from "node:assert/strict";

import { createPushHeadGate, wsChainIdVerdict, parseExpectedChainId, parseChainIdResult, WS_CHAIN_ID_REQ_ID } from "../../push_trigger.mjs";
import { createWsNewHeadsTrigger as keeperTrigger } from "../../keeper_runner.mjs";
import { createWsNewHeadsTrigger as depegTrigger } from "../../../stablecoin_depeg_bot/depeg_runner.mjs";
import { createWsNewHeadsTrigger as univ4Trigger } from "../../../univ4_fluid_bot/univ4_fluid_runner.mjs";
import { createWsNewHeadsTrigger as hiddenTrigger } from "../../../evm_hidden_edges_bot/hidden_edges_runner.mjs";

const T0 = 1_800_000_000_000;
const HASH = (n, salt = 0) => `0x${(BigInt(n) * 1_000n + BigInt(salt)).toString(16).padStart(64, "0")}`;
const hex = (n) => `0x${BigInt(n).toString(16)}`;

test("eth_chainId helpers: verdicts and strict parsing", () => {
  assert.equal(parseExpectedChainId(null), null);
  assert.equal(parseExpectedChainId(8453), 8453n);
  assert.equal(parseExpectedChainId("1"), 1n);
  assert.throws(() => parseExpectedChainId(0), RangeError);
  assert.throws(() => parseExpectedChainId("base"), RangeError);
  assert.equal(wsChainIdVerdict({ jsonrpc: "2.0", id: 1, result: "0x1" }, 1n), null, "not the chain-id reply");
  assert.equal(wsChainIdVerdict({ id: WS_CHAIN_ID_REQ_ID, result: "0x1" }, 1n), "OK");
  assert.equal(wsChainIdVerdict({ id: WS_CHAIN_ID_REQ_ID, result: "0x2105" }, 1n), "WRONG_CHAIN");
  assert.equal(wsChainIdVerdict({ id: WS_CHAIN_ID_REQ_ID, error: { message: "nope" } }, 1n), "CHAIN_ID_UNVERIFIED");
  // Round 4 (Gemini P2-4): leading zeros and an upper-case prefix are valid eth_chainId results; 0 is unverified.
  assert.equal(wsChainIdVerdict({ id: WS_CHAIN_ID_REQ_ID, result: "0x01" }, 1n), "OK");
  assert.equal(wsChainIdVerdict({ id: WS_CHAIN_ID_REQ_ID, result: "0X1" }, 1n), "OK");
  assert.equal(wsChainIdVerdict({ id: WS_CHAIN_ID_REQ_ID, result: "0x03e7" }, 999n), "OK");
  assert.equal(wsChainIdVerdict({ id: WS_CHAIN_ID_REQ_ID, result: "0x0000000000000000000000000000000000000000000000000000000000002105" }, 8453n), "OK");
  assert.equal(wsChainIdVerdict({ id: WS_CHAIN_ID_REQ_ID, result: "0x0" }, 1n), "CHAIN_ID_UNVERIFIED");
  assert.equal(wsChainIdVerdict({ id: WS_CHAIN_ID_REQ_ID, result: "0x00" }, 1n), "CHAIN_ID_UNVERIFIED");
  for (const bad of ["0x", "1", "0xg1", " 0x1", "0x1 ", `0x${"1".repeat(65)}`, 1, null]) {
    assert.equal(parseChainIdResult(bad), null, String(bad));
    assert.equal(wsChainIdVerdict({ id: WS_CHAIN_ID_REQ_ID, result: bad }, 1n), "CHAIN_ID_UNVERIFIED", String(bad));
  }
  assert.equal(parseExpectedChainId("0x03e7"), 999n);
  assert.throws(() => parseExpectedChainId("0x00"), RangeError);
});

const TRIGGERS = [
  { name: "keepers_evm", make: keeperTrigger, env: { KEEPER_LIVE_ARMED: "0" }, num: (h) => h.blockNumber },
  { name: "stablecoin_depeg_bot", make: depegTrigger, env: { STABLE_DEPEG_LIVE_ARMED: "0" }, num: (h) => h.blockNumber },
  { name: "univ4_fluid_bot", make: univ4Trigger, env: { UNIV4_FLUID_LIVE_ARMED: "0" }, num: (h) => h.number },
  { name: "evm_hidden_edges_bot", make: hiddenTrigger, env: { HIDDEN_EDGES_LIVE_ARMED: "0" }, num: (h) => h.number },
];

class ChainWs {
  static sockets = [];
  static chainByHost = {};
  constructor(url) {
    this.url = url;
    this.sent = [];
    this.closed = false;
    this.listeners = new Map();
    ChainWs.sockets.push(this);
  }
  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }
  send(s) {
    const m = JSON.parse(s);
    this.sent.push(m.method);
    if (m.method === "eth_chainId") this.reply({ jsonrpc: "2.0", id: m.id, result: ChainWs.chainByHost[new URL(this.url).hostname] });
  }
  close() {
    this.closed = true;
    this.emit("close", {});
  }
  emit(type, ev) { for (const fn of this.listeners.get(type) ?? []) fn(ev); }
  reply(obj) { this.emit("message", { data: JSON.stringify(obj) }); }
  head(n, hash = HASH(n)) {
    this.reply({ jsonrpc: "2.0", method: "eth_subscription", params: { subscription: "0x1", result: { number: hex(n), timestamp: hex(Math.floor(T0 / 1000)), hash } } });
  }
}

for (const tr of TRIGGERS) {
  test(`${tr.name} createWsNewHeadsTrigger: a wrong-chain socket is refused (never subscribes, its heads never reach the gate, no reconnect)`, () => {
    ChainWs.sockets.length = 0;
    ChainWs.chainByHost = { "wrong.example.invalid": "0x2105", "good.example.invalid": "0x1" };
    const seen = [];
    const errors = [];
    const closes = [];
    const trig = tr.make({
      urls: ["wss://wrong.example.invalid/ws/KEY", "wss://good.example.invalid/ws/KEY"],
      WebSocketImpl: ChainWs,
      env: tr.env,
      expectedChainId: 1,
      reconnectDelayMs: 1,
      onHead: (h) => { seen.push(tr.num(h)); return true; },
      onError: (e) => errors.push(e.error),
      onClose: (e) => closes.push(e.openSockets),
    });
    try {
      const [wrong, good] = ChainWs.sockets;
      wrong.head(28_000_000); // pushed before the handshake: ignored
      good.head(20_000_000);
      assert.deepEqual(seen, [], "no head is read before the socket's chain is proven");
      wrong.emit("open", {});
      good.emit("open", {});
      assert.deepEqual(wrong.sent, ["eth_chainId"], "the wrong-chain socket never subscribes");
      assert.deepEqual(good.sent, ["eth_chainId", "eth_subscribe"]);
      assert.equal(wrong.closed, true);
      assert.deepEqual(closes, [1], "the close is reported (one socket still open)");
      wrong.head(28_000_000);
      good.head(20_000_000);
      good.head(20_000_000); // fan-in repeat of the accepted head
      good.head(20_000_001);
      assert.deepEqual(seen, [20_000_000n, 20_000_001n]);
      const st = trig.stats();
      assert.equal(st.refusedEndpoints, 1);
      assert.equal(st.lastAcceptedBlock, "20000001");
      assert.ok(errors.some((e) => /WRONG_CHAIN/.test(e)));
      assert.ok(!errors.join(" ").includes("KEY"), "endpoint secrets never reach the error text");
      assert.equal(ChainWs.sockets.length, 2, "the refused endpoint is not reconnected");
    } finally {
      trig.close();
    }
  });

  test(`${tr.name} createWsNewHeadsTrigger: a bogus high head never filters later honest heads (every head wakes)`, () => {
    ChainWs.sockets.length = 0;
    ChainWs.chainByHost = { "a.example.invalid": "0x1", "b.example.invalid": "0x01" };
    const gate = createPushHeadGate({ label: "eth", expectedIntervalMs: 12_000, maxHeadAgeMs: 15_000, now: () => T0 });
    const seen = [];
    const trig = tr.make({
      urls: ["wss://a.example.invalid/ws", "wss://b.example.invalid/ws"],
      WebSocketImpl: ChainWs,
      env: tr.env,
      expectedChainId: 1,
      reconnectDelayMs: 60_000,
      onHead: (h) => {
        const n = tr.num(h);
        seen.push(n);
        return gate.offer({ seq: n, timestampMs: h.timestampS * 1000n, hash: h.hash });
      },
    });
    try {
      const [a, b] = ChainWs.sockets;
      a.emit("open", {});
      b.emit("open", {});
      assert.deepEqual(b.sent, ["eth_chainId", "eth_subscribe"], "a zero-padded \"0x01\" reply proves chain 1");
      a.head(20_000_000);
      assert.equal(gate.take().seq, 20_000_000n);
      b.head(28_000_000); // same chain id, fabricated head with a current timestamp: just a wake
      assert.equal(gate.take().seq, 28_000_000n);
      a.head(20_000_001);
      a.head(20_000_002);
      assert.deepEqual(seen, [20_000_000n, 28_000_000n, 20_000_001n, 20_000_002n], "honest heads keep reaching the gate");
      assert.equal(gate.take().seq, 20_000_002n, "and keep waking");
      assert.equal(gate.health().healthy, true);
    } finally {
      trig.close();
    }
  });
}
