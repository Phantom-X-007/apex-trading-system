#!/usr/bin/env node
/**
 * W68 offline benchmark: detection-to-cycle-start latency, push (newHeads over WebSocket) vs HTTP-style polling.
 *
 * A loopback-only mock WebSocket server (node:http upgrade + hand-written RFC 6455 text frames; no dependency, no
 * network) publishes `eth_subscription` heads at random times. Three observers watch the SAME head sequence:
 *   push      the real keepers_evm createWsNewHeadsTrigger (Node's built-in WebSocket client) -> wake gate (offer) ->
 *             trigger set (takeWakes: min wake spacing)
 *             -> createCoalescedLoop: cycle start = the loop task's first line
 *   poll_1000 / poll_3000  a setInterval(pollMs) poller whose cycle "sees" every head published before its tick
 * Latency = cycle start - the instant the server wrote the head frame (same PC clock, performance.now()).
 *
 * W68 round 2: the WS head is a WAKE-UP only, so every push cycle then reads its head from the HTTP RPC
 * (eth_getBlockByNumber "latest") before it scans. `push_ws_newHeads_then_rpc_head` = the instant that read returns,
 * against a loopback JSON-RPC mock (no network); `rpc_head_read` is that one round trip on its own. A real provider adds
 * its own RTT (`--rpc-delay-ms` simulates one).
 *
 *   node keepers_evm/bench/push_vs_poll_latency.mjs [--heads 40] [--min-gap-ms 300] [--max-gap-ms 1500] [--rpc-delay-ms 0] [--json]
 */
import http from "node:http";
import crypto from "node:crypto";
import { performance } from "node:perf_hooks";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { createCoalescedLoop, createWsNewHeadsTrigger } from "../keeper_runner.mjs";
import { createPushHeadGate, createPushTriggerSet } from "../push_trigger.mjs";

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
/** Loopback JSON-RPC mock: eth_getBlockByNumber("latest") answers the newest published head after `delayMs`. */
async function startMockRpcServer(latest, delayMs = 0) {
  const server = http.createServer((req, res) => {
    let body = "";
    req.on("data", (c) => { body += c; });
    req.on("end", () => {
      let id = 1;
      try { id = JSON.parse(body).id ?? 1; } catch { /* malformed: answer id 1 */ }
      const n = latest();
      const reply = () => res.writeHead(200, { "content-type": "application/json" }).end(JSON.stringify({
        jsonrpc: "2.0", id, result: { number: `0x${n.toString(16)}`, hash: `0x${n.toString(16).padStart(64, "0")}`, timestamp: `0x${Math.floor(Date.now() / 1000).toString(16)}` },
      }));
      if (delayMs > 0) setTimeout(reply, delayMs);
      else reply();
    });
  });
  server.keepAliveTimeout = 60_000;
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  return { url: `http://127.0.0.1:${server.address().port}`, close: () => new Promise((r) => { server.closeAllConnections?.(); server.close(r); }) };
}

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

export async function runBenchmark({ heads = 40, minGapMs = 300, maxGapMs = 1_500, computeMs = 5, rpcDelayMs = 0 } = {}) {
  const srv = await startMockWsServer();
  const published = new Map(); // seq -> publish time
  let latestSeq = 0n;
  const rpc = await startMockRpcServer(() => latestSeq, rpcDelayMs);
  const pushLat = [];
  const pushHeadLat = [];
  const headRtt = [];
  const pollLat = { 1000: [], 3000: [] };
  const pollSeen = { 1000: 0, 3000: 0 };

  // push observer: real trigger -> gate -> coalesced loop
  const gate = createPushHeadGate({ label: "bench", expectedIntervalMs: 1_000, maxHeadAgeMs: 15_000 });
  const set = createPushTriggerSet({ gates: [gate], pollMs: 3_000 });
  const loop = createCoalescedLoop(async () => {
    const start = performance.now();
    const h = (await set.takeWakes()).bench ?? null;
    if (h && published.has(h.seq)) {
      pushLat.push(start - published.get(h.seq));
      // round 2: the cycle head always comes from the HTTP RPC (the WS head only woke the cycle)
      const t0 = performance.now();
      const res = await fetch(rpc.url, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ jsonrpc: "2.0", id: 1, method: "eth_getBlockByNumber", params: ["latest", false] }) });
      await res.json();
      const t1 = performance.now();
      headRtt.push(t1 - t0);
      pushHeadLat.push(t1 - published.get(h.seq));
    }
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
    latestSeq = seq;
    published.set(seq, srv.publish(seq));
  }
  await new Promise((r) => setTimeout(r, 3_200)); // let the 3 s poller see the last head
  for (const t of timers) { clearTimeout(t); clearInterval(t); }
  trig.close();
  await srv.close();
  await rpc.close();
  return {
    schema: "apex.w68.push_vs_poll_latency.v1",
    node: process.version,
    heads,
    gapMs: [minGapMs, maxGapMs],
    computeMs,
    rpcDelayMs,
    push_ws_newHeads: stats(pushLat),
    push_ws_newHeads_then_rpc_head: stats(pushHeadLat),
    rpc_head_read: stats(headRtt),
    poll_1000ms: stats(pollLat[1000]),
    poll_3000ms: stats(pollLat[3000]),
    pushGate: (({ wakesRequested, wakesCoalesced, duplicates }) => ({ wakesRequested, wakesCoalesced, duplicates }))(gate.health()),
    wakeCycles: set.health().wakeCycles,
  };
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const out = await runBenchmark({ heads: arg("heads", 40), minGapMs: arg("min-gap-ms", 300), maxGapMs: arg("max-gap-ms", 1_500), rpcDelayMs: arg("rpc-delay-ms", 0) });
  process.stdout.write(`${JSON.stringify(out, null, process.argv.includes("--json") ? 0 : 2)}\n`);
}
