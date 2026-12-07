// W68 sol_jito_bot push trigger over the relay's loopback event bus (deploy/solana_laserstream_relay.mjs): a changed
// account delta wakes a cycle, every other topic only proves liveness, a silent or closed bus turns the poll fallback
// back on and reports unhealthy. Round 4: no bus-sequence bookkeeping (a gap or a relay restart that numbers from 1 again
// neither forces nor blocks a cycle; every cycle takes its own snapshot). Offline: loopback sockets only.
import test from "node:test";
import assert from "node:assert/strict";
import net from "node:net";

import { createSolPushTrigger, solPushBusConfig } from "../../sol_jito_runner.mjs";

test("solPushBusConfig: empty -> poll only; loopback port or unix socket; both / bad port refused", () => {
  assert.equal(solPushBusConfig({}), null);
  assert.deepEqual(solPushBusConfig({ SOL_JITO_EVENT_BUS_PORT: "7071" }), { port: 7071, host: "127.0.0.1" });
  assert.ok(solPushBusConfig({ SOL_JITO_EVENT_BUS_SOCKET: "relay.sock" }).socketPath.endsWith("relay.sock"));
  assert.throws(() => solPushBusConfig({ SOL_JITO_EVENT_BUS_PORT: "1", SOL_JITO_EVENT_BUS_SOCKET: "x" }), /only one/);
  assert.throws(() => solPushBusConfig({ SOL_JITO_EVENT_BUS_PORT: "70000" }), /1-65535/);
  assert.throws(() => solPushBusConfig({ SOL_JITO_EVENT_BUS_PORT: "12x" }), /1-65535/);
});

test("no bus: every poll tick runs a cycle (unchanged behaviour)", async () => {
  const p = createSolPushTrigger({ busConfig: null, pollMs: 1000 });
  assert.equal(await p.beginCycle(), true, "first cycle");
  assert.equal(p.pollTick(), true);
  assert.equal(await p.beginCycle(), true);
  assert.equal(p.set.health().mode, "poll_only");
  p.close();
});

test("relay bus: deltas wake, other topics do not, sequence gaps / restarts change nothing, a silent bus re-enables the poll", async (t) => {
  let sock = null;
  const server = net.createServer((s) => {
    sock = s;
    s.on("error", () => {});
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  const clock = { t: 1_800_000_000_000 };
  let triggers = 0;
  const p = createSolPushTrigger({
    busConfig: { port: server.address().port, host: "127.0.0.1" },
    pollMs: 1000,
    onTrigger: () => { triggers += 1; },
    now: () => clock.t,
    minWakeSpacingMs: 0,
  });
  t.after(() => {
    p.close();
    return new Promise((r) => server.close(r));
  });
  for (let i = 0; i < 100 && !sock; i += 1) await new Promise((r) => setTimeout(r, 10));
  const send = (o) => sock.write(`${JSON.stringify(o)}\n`);
  const settle = () => new Promise((r) => setTimeout(r, 40));

  assert.equal(await p.beginCycle(), true, "initial polled cycle");
  send({ seq: 1, topic: "heartbeat", payload: { slot: "300000001" } });
  send({ seq: 2, topic: "meme_frame", line: "{}" });
  send({ seq: 3, topic: "logs", payload: {} });
  await settle();
  assert.equal(triggers, 0, "heartbeats and other topics never wake a cycle");
  assert.equal(await p.beginCycle(), false, "nothing woke: no scan");
  // W69 r3: with no account delta yet, heartbeats prove nothing: the poll keeps running
  assert.equal(p.set.health().healthy, false, "slot heartbeats alone never mark the push healthy");
  assert.equal(p.pollTick(), true, "no delta yet: the poll fallback runs");
  assert.equal(await p.beginCycle(), true, "the polled cycle");
  send({ seq: 4, topic: "sol_delta", payload: { contentChanged: false } });
  await settle();
  assert.equal(triggers, 0, "an unchanged delta proves the stream live without a wake");
  assert.equal(p.pollTick(), false, "live bus (a delta) suppresses the poll");
  send({ seq: 4, topic: "sol_delta", payload: { contentChanged: true } });
  await settle();
  assert.equal(triggers, 1);
  assert.equal(await p.beginCycle(), true);
  send({ seq: 5, topic: "sol_delta", payload: { contentChanged: false } });
  await settle();
  assert.equal(triggers, 1, "an unchanged account write starts no cycle");
  send({ seq: 10, topic: "heartbeat", payload: { slot: "300000010" } }); // 6..9 dropped: no forced cycle any more
  send({ seq: 1, topic: "sol_delta", payload: { contentChanged: true } }); // relay restarted, seq from 1: still wakes
  await settle();
  assert.equal(triggers, 2, "a delta after a gap / restart wakes exactly once");
  assert.equal(await p.beginCycle(), true);
  assert.equal(await p.beginCycle(), false, "one wake = one cycle");

  clock.t += 2_001;
  assert.equal(p.pollTick(), true, "silent bus -> poll fallback");
  const h = p.set.health();
  assert.equal(h.healthy, false);
  assert.equal(h.mode, "poll_fallback");
  assert.equal(await p.beginCycle(), true);
});

test("a closed bus re-enables the poll at once; a reconnect needs no sequence reset", async (t) => {
  const socks = [];
  const server = net.createServer((s) => {
    socks.push(s);
    s.on("error", () => {});
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  const clock = { t: 1_800_000_000_000 };
  let triggers = 0;
  const p = createSolPushTrigger({
    busConfig: { port: server.address().port, host: "127.0.0.1" },
    pollMs: 1000,
    onTrigger: () => { triggers += 1; },
    now: () => clock.t,
    minWakeSpacingMs: 0,
  });
  t.after(() => {
    p.close();
    return new Promise((r) => server.close(r));
  });
  for (let i = 0; i < 100 && socks.length < 1; i += 1) await new Promise((r) => setTimeout(r, 10));
  const settle = () => new Promise((r) => setTimeout(r, 40));
  assert.equal(await p.beginCycle(), true, "initial polled cycle");
  socks[0].write(`${JSON.stringify({ seq: 41, topic: "sol_delta", payload: { contentChanged: false } })}\n`); // W69 r3: a delta proves liveness
  await settle();
  assert.equal(p.pollTick(), false, "live bus suppresses the poll");

  socks[0].destroy(); // relay goes away: the clock does not move, yet the poll resumes on the very next tick
  await settle();
  const h = p.set.health();
  assert.equal(h.streams[0].state, "disconnected");
  assert.equal(h.streams[0].disconnects, 1);
  assert.equal(p.pollTick(), true, "a closed bus re-enables the poll immediately");
  for (let i = 0; i < 200 && socks.length < 2; i += 1) await new Promise((r) => setTimeout(r, 10));
  assert.equal(socks.length, 2, "the reader reconnected");
  socks[1].write(`${JSON.stringify({ seq: 1, topic: "sol_delta", payload: { contentChanged: true } })}\n`);
  await settle();
  assert.equal(triggers, 1, "the restarted relay's first delta (seq 1) wakes a cycle");
  assert.equal(p.pollTick(), false, "and proves the bus live again");
});
