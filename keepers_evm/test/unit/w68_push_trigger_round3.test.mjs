// W68 PR #769 fix round 3 (Gemini review at 7f9c3029):
//   P1-2  the gate's catch-up requirement is tracked PER HEAD: a head that lands while another head's catch-up read is
//         in flight (a gap head, a same-height fork) is verified on its own, never admitted by the earlier result; a
//         verified head is returned when the newer one is refused; resetSequence() drops the pending head and discards
//         an in-flight catch-up of the old session.
//   P1-3  watermarks commit only on admission: a bogus high head (wrong-chain socket at 28,000,000 with a current
//         timestamp) whose catch-up fails leaves the admitted watermark in place and honest heads flow again; a refused
//         competing hash at an already-admitted height leaves the stream healthy; every newHeads socket proves its
//         chain (eth_chainId) before it subscribes, and a wrong-chain socket is refused for good.
// Offline only: fake sockets, injected catch-up reads.
import test from "node:test";
import assert from "node:assert/strict";

import { createPushHeadGate, MAX_TAKE_ROUNDS, wsChainIdVerdict, parseExpectedChainId, WS_CHAIN_ID_REQ_ID } from "../../push_trigger.mjs";
import { createWsNewHeadsTrigger as keeperTrigger } from "../../keeper_runner.mjs";
import { createWsNewHeadsTrigger as depegTrigger } from "../../../stablecoin_depeg_bot/depeg_runner.mjs";
import { createWsNewHeadsTrigger as univ4Trigger } from "../../../univ4_fluid_bot/univ4_fluid_runner.mjs";
import { createWsNewHeadsTrigger as hiddenTrigger } from "../../../evm_hidden_edges_bot/hidden_edges_runner.mjs";

const T0 = 1_800_000_000_000;
const HASH = (n, salt = 0) => `0x${(BigInt(n) * 1_000n + BigInt(salt)).toString(16).padStart(64, "0")}`;
const hex = (n) => `0x${BigInt(n).toString(16)}`;
const head = (n, salt = 0) => ({ seq: BigInt(n), timestampMs: T0, hash: HASH(n, salt) });

/** A catch-up whose reads resolve only when the test says so: `reads` lists [seq, hash] in call order. */
function deferredCatchUp() {
  const reads = [];
  const waiters = [];
  const fn = ({ head: h }) => {
    reads.push([h.seq, h.hash]);
    return new Promise((resolve) => waiters.push(resolve));
  };
  const settle = async (res) => {
    for (let i = 0; i < 50 && waiters.length === 0; i += 1) await new Promise((r) => setImmediate(r));
    assert.ok(waiters.length > 0, "a catch-up read is in flight");
    waiters.shift()(res);
  };
  return { fn, reads, settle };
}

async function admitted(g, n) {
  assert.equal(g.offer(head(n)), true);
  assert.equal((await g.take()).seq, BigInt(n));
}

test("P1-2 gate race: a GAP head that lands during another head's catch-up gets its own catch-up (never admitted by the earlier result)", async () => {
  const cu = deferredCatchUp();
  const g = createPushHeadGate({ label: "eth", expectedIntervalMs: 12_000, maxHeadAgeMs: 15_000, now: () => T0, catchUp: cu.fn });
  await admitted(g, 100);
  assert.equal(g.offer(head(102)), true, "gap head h1");
  const taking = g.take();
  await new Promise((r) => setImmediate(r));
  assert.equal(g.offer(head(999_999)), true, "h2: a gap head 999,999 arrives while h1's catch-up read is in flight");
  await cu.settle({ ok: true }); // h1 verified
  await cu.settle({ ok: false, reason: "BLOCK_NOT_FOUND" }); // h2 has its own read, and fails
  const h = await taking;
  assert.deepEqual(cu.reads.map(([s]) => s), [102n, 999_999n], "h2 was verified on its own");
  assert.equal(h.seq, 102n, "the verified h1 is the answer, never the unverified h2");
  const s = g.health();
  assert.equal(s.lastAdmittedSeq, "102");
  assert.equal(s.lastSeq, "102", "the refused 999,999 never becomes the watermark");
  assert.equal(s.healthy, false, "a refused gap head keeps the poll fallback on");
  assert.equal(s.state, "catch_up_pending");
  assert.equal(g.offer(head(103)), true, "the honest next head is not a regression of 999,999");
  assert.equal((await g.take()).seq, 103n);
  assert.equal(cu.reads.length, 2, "contiguous with the admitted head: no read");
  assert.equal(g.health().healthy, true);
});

test("P1-2 gate race: a same-height FORK head that lands during the canonical head's catch-up is verified on its own and refused", async () => {
  const cu = deferredCatchUp();
  const g = createPushHeadGate({ label: "eth", expectedIntervalMs: 12_000, maxHeadAgeMs: 15_000, now: () => T0, catchUp: cu.fn });
  await admitted(g, 100);
  assert.equal(g.offer(head(102, 0)), true, "canonical gap head");
  const taking = g.take();
  await new Promise((r) => setImmediate(r));
  assert.equal(g.offer(head(102, 7)), true, "fork head at the same height, other hash");
  await cu.settle({ ok: true });
  await cu.settle({ ok: false, reason: "HASH_MISMATCH" });
  const h = await taking;
  assert.deepEqual(cu.reads, [[102n, HASH(102, 0)], [102n, HASH(102, 7)]]);
  assert.equal(h.hash, HASH(102, 0), "the canonical head is admitted, the fork never");
  const s = g.health();
  assert.equal(s.healthy, true, "a refused competing hash at the admitted height leaves the stream healthy");
  assert.equal(s.benignForkRefusals, 1);
  assert.equal(s.lastAdmittedSeq, "102");
});

test("P1-2: several superseding heads during catch-up reads: bounded rounds, the newest verified head wins, nothing stranded", async () => {
  const cu = deferredCatchUp();
  const g = createPushHeadGate({ label: "eth", expectedIntervalMs: 12_000, maxHeadAgeMs: 15_000, now: () => T0, catchUp: cu.fn });
  await admitted(g, 100);
  g.offer(head(102));
  const taking = g.take();
  await new Promise((r) => setImmediate(r));
  g.offer(head(104)); // a gap again, during round 1
  await cu.settle({ ok: true });
  await new Promise((r) => setImmediate(r));
  g.offer(head(105)); // contiguous with the still-unverified 104: inherits its verification
  await cu.settle({ ok: true });
  const h = await taking;
  assert.equal(h.seq, 105n, "105 admitted once its parent 104 was verified, without a third read");
  assert.deepEqual(cu.reads.map(([s]) => s), [102n, 104n]);
  assert.equal(g.hasPending(), false);
  assert.equal(g.health().healthy, true);
  assert.ok(MAX_TAKE_ROUNDS >= 3);

  // Over the bound: the pending head is left in its slot (the runner's queued follow-up cycle takes it), never dropped.
  const cu2 = deferredCatchUp();
  const g2 = createPushHeadGate({ label: "eth", expectedIntervalMs: 12_000, maxHeadAgeMs: 15_000, now: () => T0, catchUp: cu2.fn });
  await admitted(g2, 100);
  let n = 102;
  g2.offer(head(n));
  const t2 = g2.take();
  for (let i = 0; i < MAX_TAKE_ROUNDS; i += 1) {
    await new Promise((r) => setImmediate(r));
    n += 2;
    g2.offer(head(n)); // a new gap head lands during every read
    await cu2.settle({ ok: true });
  }
  const h2 = await t2;
  assert.ok(h2 && h2.seq >= 102n, "a verified head is returned");
  assert.equal(g2.hasPending(), true, "the newest head stays pending for the next cycle");
  assert.equal(g2.health().catchUpRequired, true);
});

test("P1-2: resetSequence() drops the pending head and discards an in-flight catch-up of the old session", async () => {
  const cu = deferredCatchUp();
  const g = createPushHeadGate({ label: "bus", unit: "bus_seq", expectedIntervalMs: 400, now: () => T0, catchUp: cu.fn });
  await admitted(g, 10);
  g.offer({ seq: 14n, timestampMs: T0 });
  const taking = g.take();
  await new Promise((r) => setImmediate(r));
  g.resetSequence();
  assert.equal(g.hasPending(), false);
  await cu.settle({ ok: true });
  assert.equal(await taking, null, "an old-session head is never admitted after a reset");
  const s = g.health();
  assert.equal(s.supersededByReset, 1);
  assert.equal(s.lastAdmittedSeq, null);
  assert.equal(s.catchUpRequired, true);
  g.offer({ seq: 1n, timestampMs: T0 });
  const h = g.take();
  await cu.settle({ ok: true });
  assert.equal((await h).seq, 1n, "the first post-reset event is caught up, then admitted");
});

test("P1-3 watermarks: a wrong-chain 28,000,000 head with a current timestamp fails its catch-up and leaves the admitted watermark", async () => {
  const reads = [];
  const g = createPushHeadGate({
    label: "eth", expectedIntervalMs: 12_000, maxHeadAgeMs: 15_000, now: () => T0,
    catchUp: async ({ head: h }) => { reads.push(h.seq); return h.seq === 28_000_000n ? { ok: false, reason: "BLOCK_NOT_FOUND" } : { ok: true }; },
  });
  await admitted(g, 20_000_000);
  assert.equal(g.offer(head(28_000_000)), true);
  assert.equal(await g.take(), null);
  let s = g.health();
  assert.equal(s.lastSeq, "20000000");
  assert.equal(s.lastAdmittedSeq, "20000000");
  assert.equal(g.offer(head(28_000_000)), false, "the failed head again from a second socket: refused without another read");
  assert.equal(g.offer(head(20_000_001)), true, "honest head after the bogus one is NOT a regression");
  assert.equal((await g.take()).seq, 20_000_001n);
  s = g.health();
  assert.equal(s.lastAdmittedSeq, "20000001");
  assert.equal(s.healthy, true);
  assert.deepEqual(reads, [28_000_000n], "the honest contiguous head needed no read");
  // An honest gapped head after the refused one is caught up against the admitted head.
  assert.equal(g.offer(head(20_000_003)), true);
  assert.equal((await g.take()).seq, 20_000_003n);
  assert.deepEqual(reads, [28_000_000n, 20_000_003n]);
});

test("P1-3: a late fork head at an already-admitted height is refused by the pinned read and the stream stays healthy", async () => {
  const canonical = HASH(102, 0);
  const g = createPushHeadGate({
    label: "eth", expectedIntervalMs: 12_000, maxHeadAgeMs: 15_000, now: () => T0,
    catchUp: async ({ head: h }) => (h.hash === canonical ? { ok: true } : { ok: false, reason: "HASH_MISMATCH" }),
  });
  await admitted(g, 101);
  assert.equal(g.offer(head(102, 0)), true);
  assert.equal((await g.take()).hash, canonical);
  assert.equal(g.offer(head(102, 9)), true, "late fork head at the admitted height");
  assert.equal(await g.take(), null);
  const s = g.health();
  assert.equal(s.state, "live", "not catch_up_pending");
  assert.equal(s.catchUpPending, false);
  assert.equal(s.lastAdmittedSeq, "102");
  assert.equal(s.benignForkRefusals, 1);
  assert.equal(g.offer(head(103)), true);
  assert.equal((await g.take()).seq, 103n, "the canonical chain continues without a read");
});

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

  test(`${tr.name} createWsNewHeadsTrigger: a bogus high head whose catch-up fails never filters later honest heads`, async () => {
    ChainWs.sockets.length = 0;
    ChainWs.chainByHost = { "a.example.invalid": "0x1", "b.example.invalid": "0x1" };
    const gate = createPushHeadGate({
      label: "eth", expectedIntervalMs: 12_000, maxHeadAgeMs: 15_000, now: () => T0,
      catchUp: async ({ head: h }) => (h.seq === 28_000_000n ? { ok: false, reason: "BLOCK_NOT_FOUND" } : { ok: true }),
    });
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
      a.head(20_000_000);
      assert.equal((await gate.take()).seq, 20_000_000n);
      b.head(28_000_000); // same chain id, fabricated head with a current timestamp
      assert.equal(await gate.take(), null, "its catch-up fails");
      a.head(20_000_001);
      assert.deepEqual(seen, [20_000_000n, 28_000_000n, 20_000_001n], "the honest head still reaches the gate");
      assert.equal((await gate.take()).seq, 20_000_001n);
      assert.equal(gate.health().lastAdmittedSeq, "20000001");
      assert.equal(gate.health().healthy, true);
    } finally {
      trig.close();
    }
  });
}
