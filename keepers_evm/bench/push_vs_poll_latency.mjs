#!/usr/bin/env node
/**
 * W68 offline benchmark: detection-to-cycle-start latency, push (newHeads over WebSocket) vs HTTP-style polling.
 *
 * A loopback-only mock WebSocket server (node:http upgrade + hand-written RFC 6455 text frames; no dependency, no
 * network) publishes `eth_subscription` heads at random times. Three observers watch the SAME head sequence:
 *   push      the real keepers_evm createWsNewHeadsTrigger (Node's built-in WebSocket client) -> push gate (offer/take)
 *             -> createCoalescedLoop: cycle start = the loop task's first line
 *   poll_1000 / poll_3000  a setInterval(pollMs) poller whose cycle "sees" every head published before its tick
 * Latency = cycle start - the instant the server wrote the head frame (same PC clock, performance.now()).
 *
 *   node keepers_evm/bench/push_vs_poll_latency.mjs [--heads 40] [--min-gap-ms 300] [--max-gap-ms 1500] [--json]
 */
import http from "node:http";
import crypto from "node:crypto";
import { performance } from "node:perf_hooks";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { createCoalescedLoop, createWsNewHeadsTrigger } from "../keeper_runner.mjs";
import { createPushHeadGate } from "../push_trigger.mjs";

function arg(name, dflt) {
  const i = process.argv.indexOf(`--${name}`);
  return i >= 0 ? Number(process.argv[i + 1]) : dflt;
}

function wsFrame(text) {
  const payload = Buffer.from(text, "utf8");
  const len = payload.length;
  const head = len < 126 ? Buffer.from([0x81, len]) : Buffer.from([0x81, 126, (len >> 8) & 0xff, len & 0xff]);
  return Buffer.concat([head, payload]);
}

/** Loopback mock WS server: accepts the upgrade, ignores client frames, exposes publish(head). */
async function startMockWsServer() {
  const clients = new Set();
  const server = http.createServer((_req, res) => res.writeHead(426).end());
  server.on("upgrade", (req, socket) => {
    const key = req.headers["sec-websocket-key"];
    const accept = crypto.createHash("sha1").update(`${key}258EAFA5-E914-47DA-95CA-C5AB0DC85B11`).digest("base64");
    socket.write(`HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: ${accept}\r\n\r\n`);
    socket.setNoDelay(true);
    socket.on("data", () => {}); // eth_subscribe request (masked client frame): the mock subscribes everyone
    socket.on("error", () => {});
    socket.on("close", () => clients.delete(socket));
    clients.add(socket);
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  return {
    url: `ws://127.0.0.1:${server.address().port}`,
    clients,
    publish(n) {
      const frame = wsFrame(JSON.stringify({
        jsonrpc: "2.0",
        method: "eth_subscription",
        params: { subscription: "0x1", result: { number: `0x${n.toString(16)}`, hash: `0x${n.toString(16).padStart(64, "0")}`, timestamp: `0x${Math.floor(Date.now() / 1000).toString(16)}` } },
      }));
      const at = performance.now();
      for (const c of clients) c.write(frame);
      return at;
    },
    close: () => new Promise((r) => {
      for (const c of clients) c.destroy();
      server.close(r);
    }),
  };
}

function stats(xs) {
  const s = [...xs].sort((a, b) => a - b);
  const q = (p) => s[Math.min(s.length - 1, Math.max(0, Math.ceil((p / 100) * s.length) - 1))];
  const mean = s.reduce((a, b) => a + b, 0) / s.length;
  return { n: s.length, mean_ms: +mean.toFixed(2), p50_ms: +q(50).toFixed(2), p95_ms: +q(95).toFixed(2), max_ms: +s[s.length - 1].toFixed(2) };
}

export async function runBenchmark({ heads = 40, minGapMs = 300, maxGapMs = 1_500, computeMs = 5 } = {}) {
  const srv = await startMockWsServer();
  const published = new Map(); // seq -> publish time
  const pushLat = [];
  const pollLat = { 1000: [], 3000: [] };
  const pollSeen = { 1000: 0, 3000: 0 };

  // push observer: real trigger -> gate -> coalesced loop
  const gate = createPushHeadGate({ label: "bench", expectedIntervalMs: 1_000, maxHeadAgeMs: 15_000 });
  const loop = createCoalescedLoop(async () => {
    const start = performance.now();
    const h = await gate.take();
    if (h && published.has(h.seq)) pushLat.push(start - published.get(h.seq));
    await new Promise((r) => setTimeout(r, computeMs));
  });
  const trig = createWsNewHeadsTrigger({
    urls: [srv.url],
    label: "bench",
    env: { KEEPER_LIVE_ARMED: "0" },
    onHead: (h) => {
      if (gate.offer({ seq: h.blockNumber, timestampMs: h.timestampS * 1000n, hash: h.hash })) void loop.trigger();
    },
  });
  for (let i = 0; i < 200 && srv.clients.size === 0; i += 1) await new Promise((r) => setTimeout(r, 10));
  if (srv.clients.size === 0) throw new Error("mock WS server got no client");
  await new Promise((r) => setTimeout(r, 100)); // subscription settled

  // poll observers: every tick "reads latest" and starts a cycle that sees every head published before it
  const timers = [];
  for (const pollMs of [1000, 3000]) {
    const phase = Math.random() * pollMs; // independent phase, as a real poller has
    timers.push(setTimeout(() => {
      const tick = () => {
        const start = performance.now();
        let latest = 0n;
        for (const seq of published.keys()) if (seq > latest) latest = seq;
        for (const [seq, at] of published) {
          if (seq > BigInt(pollSeen[pollMs]) && seq <= latest) pollLat[pollMs].push(start - at);
        }
        pollSeen[pollMs] = Number(latest);
      };
      tick();
      timers.push(setInterval(tick, pollMs));
    }, phase));
  }

  let seq = 1_000_000n;
  for (let i = 0; i < heads; i += 1) {
    await new Promise((r) => setTimeout(r, minGapMs + Math.random() * (maxGapMs - minGapMs)));
    seq += 1n;
    published.set(seq, srv.publish(seq));
  }
  await new Promise((r) => setTimeout(r, 3_200)); // let the 3 s poller see the last head
  for (const t of timers) { clearTimeout(t); clearInterval(t); }
  trig.close();
  await srv.close();
  return {
    schema: "apex.w68.push_vs_poll_latency.v1",
    node: process.version,
    heads,
    gapMs: [minGapMs, maxGapMs],
    computeMs,
    push_ws_newHeads: stats(pushLat),
    poll_1000ms: stats(pollLat[1000]),
    poll_3000ms: stats(pollLat[3000]),
    pushGate: (({ admitted, coalescedDropped, gapsTotal, duplicates }) => ({ admitted, coalescedDropped, gapsTotal, duplicates }))(gate.health()),
  };
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const out = await runBenchmark({ heads: arg("heads", 40), minGapMs: arg("min-gap-ms", 300), maxGapMs: arg("max-gap-ms", 1_500) });
  process.stdout.write(`${JSON.stringify(out, null, process.argv.includes("--json") ? 0 : 2)}\n`);
}
