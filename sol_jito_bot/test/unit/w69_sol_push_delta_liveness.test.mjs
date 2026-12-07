// W69 PR #779 round 3 (cross-vendor review R2-F1, second half): a relay that streams slots but no account delta (its
// SOL_RELAY_PROGRAMS / _ACCOUNTS dropped or unset, a wrong program id, an x-token the account stream refuses) kept
// sol_jito_bot's push "healthy" on slot heartbeats alone, so the poll fallback stayed off while zero deltas arrived.
// Now only a sol_delta proves the push live; heartbeats / other topics count only within SOL_PUSH_DELTA_LIVENESS_MS of the
// last delta. Offline: loopback sockets only (plus the real relay's bus for the slot-only case).
import test from "node:test";
import assert from "node:assert/strict";
import net from "node:net";

import { createSolPushTrigger, SOL_PUSH_DELTA_LIVENESS_MS } from "../../sol_jito_runner.mjs";
import { SolanaLaserstreamRelay } from "../../../deploy/solana_laserstream_relay.mjs";

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
async function until(fn, what, timeoutMs = 5_000) {
  const end = Date.now() + timeoutMs;
  while (!fn()) {
    if (Date.now() > end) throw new Error(`timed out: ${what}`);
    await sleep(5);
  }
}

async function fakeBus(t, opts = {}) {
  let sock = null;
  const server = net.createServer((s) => {
    sock = s;
    s.on("error", () => {});
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  const clock = { t: 1_800_000_000_000 };
  let triggers = 0;
  const p = createSolPushTrigger({ busConfig: { port: server.address().port, host: "127.0.0.1" }, pollMs: 1000, onTrigger: () => { triggers += 1; }, now: () => clock.t, minWakeSpacingMs: 0, ...opts });
  t.after(() => {
    p.close();
    return new Promise((r) => server.close(r));
  });
  await until(() => sock, "bot connected");
  const send = async (o) => {
    sock.write(`${JSON.stringify(o)}\n`);
    await sleep(30);
  };
  return { p, clock, send, triggers: () => triggers };
}

test("a slot-only stream never disables polling: heartbeats every 400 ms for 30 s keep the push unhealthy", async (t) => {
  const { p, clock, send } = await fakeBus(t);
  assert.equal(await p.beginCycle(), true, "first cycle (polled)");
  for (let i = 0; i < 75; i += 1) {
    clock.t += 400;
    await send({ seq: i + 1, topic: "heartbeat", payload: { slot: String(300_000_000 + i) } });
    if (i % 5 === 0) {
      assert.equal(p.set.health().healthy, false, `heartbeat ${i}: not healthy`);
      assert.equal(p.pollTick(), true, `heartbeat ${i}: the poll fallback still runs`);
      assert.equal(await p.beginCycle(), true);
    }
  }
  assert.equal(p.set.health().mode, "poll_fallback");
  assert.equal(p.liveness().lastDeltaMs, null);
  assert.ok(p.liveness().unprovenEvents >= 75, "every heartbeat counted as unproven");
});

test("heartbeats prove liveness only within SOL_PUSH_DELTA_LIVENESS_MS of the last delta, then polling resumes", async (t) => {
  assert.equal(SOL_PUSH_DELTA_LIVENESS_MS, 10_000);
  const { p, clock, send, triggers } = await fakeBus(t);
  await p.beginCycle();
  await send({ seq: 1, topic: "sol_delta", payload: { contentChanged: true } });
  assert.equal(triggers(), 1);
  assert.equal(p.pollTick(), false, "a delta: push healthy, poll idle");
  const t0 = clock.t;
  // deltas stop, heartbeats continue every second: healthy until the liveness window closes, then stale
  for (let s = 1; s <= 9; s += 1) {
    clock.t = t0 + s * 1_000;
    await send({ seq: 1 + s, topic: "heartbeat", payload: {} });
    assert.equal(p.pollTick(), false, `${s} s after the last delta: still healthy`);
  }
  clock.t = t0 + 10_500;
  await send({ seq: 20, topic: "heartbeat", payload: {} }); // 10.5 s after the last delta: ignored
  assert.equal(p.pollTick(), false, "the 9 s heartbeat is still within the 2 s staleness bound");
  assert.equal(p.liveness().unprovenEvents, 1);
  clock.t = t0 + 11_100;
  await send({ seq: 21, topic: "heartbeat", payload: {} }); // ignored too: the last counted event is now 2.1 s old
  assert.equal(p.set.health().healthy, false, "no delta for 10 s: heartbeats no longer count, the stream goes stale");
  assert.equal(p.pollTick(), true, "poll fallback resumes");
  // the next delta restores push at once
  await send({ seq: 23, topic: "sol_delta", payload: { contentChanged: false } });
  assert.equal(p.pollTick(), false, "a fresh delta restores push");
  assert.equal(triggers(), 1, "unchanged delta: no wake");
});

test("deltaLivenessMs is validated", () => {
  for (const bad of [0, -1, 1.5, Number.NaN, "x"]) {
    assert.throws(() => createSolPushTrigger({ busConfig: { port: 1, host: "127.0.0.1" }, deltaLivenessMs: bad, connectImpl: () => ({ on() {}, destroy() {}, setEncoding() {} }) }), /deltaLivenessMs/);
  }
});

test("the real relay with no account subscription (slot heartbeats only) leaves sol_jito_bot polling", async (t) => {
  const relay = new SolanaLaserstreamRelay({ env: {}, persistStatus: false });
  const server = await relay.attachEventBusServer({ port: 0 });
  t.after(() => relay.stop("test_cleanup"));
  const push = createSolPushTrigger({ busConfig: { port: server.address.port, host: "127.0.0.1" }, pollMs: 1000, minWakeSpacingMs: 0 });
  t.after(() => push.close());
  await push.beginCycle();
  await until(() => relay.eventBus.getStats().socketClients === 1, "bot connected to the relay bus");
  for (let i = 0; i < 10; i += 1) {
    relay.eventBus.publish("heartbeat", { slot: String(478_455_183 + i) });
    await sleep(10);
  }
  await until(() => push.liveness().unprovenEvents >= 10, "heartbeats received");
  assert.equal(push.set.health().healthy, false);
  assert.equal(push.pollTick(), true, "slot-only relay: the poll fallback stays on");
  relay.eventBus.publish("sol_delta", { address: "Hp53XEtt4S8SvPCXarsLSdGfZBuUr5mMmZmX2DRNXQKp", slot: "478455200", contentChanged: false });
  await until(() => push.set.health().healthy === true, "a delta proves the push live");
  assert.equal(push.pollTick(), false);
});
