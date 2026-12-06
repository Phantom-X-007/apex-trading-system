// W68 sol_jito_bot push trigger over the relay's loopback event bus (deploy/solana_laserstream_relay.mjs): a changed
// account delta starts a cycle, heartbeats only prove liveness, a bus-sequence gap or a reconnect forces one catch-up
// cycle, a silent bus turns the poll fallback back on and reports unhealthy. Offline: loopback sockets only.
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

test("relay bus: deltas trigger, heartbeats do not, a gap forces a catch-up cycle, a silent bus re-enables the poll", async (t) => {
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
  await settle();
  assert.equal(triggers, 1, "first event after (re)connect forces one catch-up cycle");
  assert.equal(await p.beginCycle(), true);
  send({ seq: 2, topic: "heartbeat", payload: { slot: "300000002" } });
  send({ seq: 3, topic: "logs", payload: {} });
  await settle();
  assert.equal(triggers, 1, "heartbeats and other topics only prove the bus live (their seq still counts)");
  assert.equal(p.pollTick(), false, "live bus suppresses the poll");
  send({ seq: 4, topic: "sol_delta", payload: { contentChanged: true } });
  await settle();
  assert.equal(triggers, 2);
  assert.equal(await p.beginCycle(), true);
  send({ seq: 5, topic: "sol_delta", payload: { contentChanged: false } });
  await settle();
  assert.equal(triggers, 2, "an unchanged account write starts no cycle");
  send({ seq: 10, topic: "heartbeat", payload: { slot: "300000010" } }); // 6..9 dropped
  await settle();
  assert.equal(triggers, 3, "a bus gap forces a catch-up cycle");
  assert.equal(await p.beginCycle(), true);
  assert.equal(p.set.health().streams[0].gapsTotal, 1);
  assert.equal(p.set.health().streams[0].missedTotal, "4");
  assert.equal(await p.beginCycle(), false, "a push wake with nothing admissible runs no cycle");

  clock.t += 2_001;
  assert.equal(p.pollTick(), true, "silent bus -> poll fallback");
  const h = p.set.health();
  assert.equal(h.healthy, false);
  assert.equal(h.mode, "poll_fallback");
  assert.equal(await p.beginCycle(), true);
});

test("W68 round 2: one bus seq across ALL topics -> no false gaps, no cycle per heartbeat; a close re-enables the poll at once", async (t) => {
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
  });
  t.after(() => {
    p.close();
    return new Promise((r) => server.close(r));
  });
  for (let i = 0; i < 100 && !sock; i += 1) await new Promise((r) => setTimeout(r, 10));
  const send = (o) => sock.write(`${JSON.stringify(o)}\n`);
  const settle = () => new Promise((r) => setTimeout(r, 40));

  assert.equal(await p.beginCycle(), true, "initial polled cycle");
  send({ seq: 1, topic: "heartbeat", payload: { slot: "1" } }); // first event after connect: one catch-up cycle
  await settle();
  assert.equal(await p.beginCycle(), true);
  const before = triggers;
  // the relay interleaves every topic on ONE contiguous sequence
  send({ seq: 2, topic: "meme_frame", line: "{}" });
  send({ seq: 3, topic: "heartbeat", payload: { slot: "2" } });
  send({ seq: 4, topic: "logs", payload: {} });
  send({ seq: 5, topic: "meme_frame", line: "{}" });
  send({ seq: 6, topic: "heartbeat", payload: { slot: "3" } });
  await settle();
  assert.equal(triggers, before, "no topic but a changed sol_delta starts a cycle");
  assert.equal(p.set.health().streams[0].gapsTotal, 0, "interleaved topics are not gaps");
  assert.equal(await p.beginCycle(), false, "a heartbeat never runs a scan");
  send({ seq: 7, topic: "sol_delta", payload: { contentChanged: true } });
  await settle();
  assert.equal(triggers, before + 1);
  assert.equal(await p.beginCycle(), true);
  assert.equal(p.set.health().streams[0].lastSeq, "7");
  assert.equal(p.pollTick(), false, "live bus suppresses the poll");

  sock.destroy(); // relay goes away: the clock does not move, yet the poll resumes on the very next tick
  await settle();
  const h = p.set.health();
  assert.equal(h.streams[0].state, "disconnected");
  assert.equal(h.streams[0].disconnects, 1);
  assert.equal(p.pollTick(), true, "a closed bus re-enables the poll immediately");
});
