// W68 PR #769 round 4 (Gemini P1-2 repro, evm_hidden_edges_bot): WS heads arriving faster than pollMs used to wake the runner's
// wait and reset its poll timer, so with an unhealthy stream (round 3: gapped heads whose catch-up failed) the HTTP poll
// fallback never ran (pollTicksRun 0 forever). Now the poll has its own deadline: under a spam of heads the deadline is
// still evaluated on schedule, an unhealthy stream (1-hour-stale heads) gets its polled cycles, wake-driven cycles stay
// bounded by the min wake spacing, and the push-trigger health lands in keeper_status.json. Offline: fake WS, no RPC.
import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import { main } from "../../hidden_edges_runner.mjs";

const POLL_MS = 500;

class FakeWs {
  static sockets = [];
  constructor(url) {
    this.url = url;
    this.listeners = new Map();
    this.closed = false;
    FakeWs.sockets.push(this);
    queueMicrotask(() => this.emit("open", {}));
  }
  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }
  send(s) { const m = JSON.parse(s); if (m.method === "eth_chainId") queueMicrotask(() => this.emit("message", { data: JSON.stringify({ jsonrpc: "2.0", id: m.id, result: "0x1" }) })); }
  emit(type, ev) { for (const fn of this.listeners.get(type) ?? []) fn(ev); }
  close() { this.closed = true; }
}
const headMsg = (n, ageS) => ({ data: JSON.stringify({ jsonrpc: "2.0", method: "eth_subscription", params: { result: { number: `0x${n.toString(16)}`, hash: `0x${n.toString(16).padStart(64, "0")}`, timestamp: `0x${(Math.floor(Date.now() / 1000) - ageS).toString(16)}` } } }) });

/** Runs main() while a socket pushes a new head every ~40 ms (far faster than POLL_MS) until maxCycles ends the run. */
async function runUnderSpam({ ageS, step, extraDeps = {} }) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w68-evm_hidden_edges_bot-"));
  let spamming = true;
  try {
    FakeWs.sockets.length = 0;
    const t0 = Date.now();
    const run = main(["--poll-ms", String(POLL_MS), "--state-dir", dir], {
      env: { HIDDEN_EDGES_LIVE_ARMED: "0", HIDDEN_EDGES_WS_URLS: "wss://eth-ws.example.invalid/v2/WS_SECRET", MORPHO_ENABLED: "0", EULER_ENABLED: "0" },
      loadDotenv: false,
      stdout: { write: () => true },
      WebSocketImpl: FakeWs,
      maxCycles: 20,
      ...extraDeps,
    });
    for (let i = 0; i < 100 && FakeWs.sockets.length < 1; i += 1) await new Promise((r) => setTimeout(r, 10));
    const ws = FakeWs.sockets.at(-1);
    let n = 0x1000;
    const spam = (async () => {
      while (spamming) {
        ws.emit("message", headMsg(n, ageS));
        n += step;
        await new Promise((r) => setTimeout(r, 40));
      }
    })();
    assert.equal(await run, 0);
    spamming = false;
    await spam;
    const elapsed = Date.now() - t0;
    return { elapsed, st: JSON.parse(fs.readFileSync(path.join(dir, "keeper_status.json"), "utf8")).soakMetrics.pushTrigger };
  } finally {
    spamming = false;
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

test("evm_hidden_edges_bot main(): Gemini P1-2 pattern (gapped heads faster than pollMs, round-3 catch-up failing): the poll deadline still fires on schedule", async () => {
  // `pushCatchUpFactory` is the round-3 hook that made every gapped head fail its catch-up; round 4 has no catch-up and
  // ignores it. Before the fix every head reset the wait, so the deadline was never evaluated (run + skipped = 0).
  const { elapsed, st } = await runUnderSpam({
    ageS: 0,
    step: 3,
    extraDeps: { pushCatchUpFactory: () => async () => ({ ok: false, reason: "BLOCK_NOT_FOUND" }) },
  });
  const evaluated = st.pollTicksRun + st.pollTicksSkipped;
  assert.ok(evaluated >= 2, `poll deadline evaluated ${evaluated} times in ${elapsed} ms`);
  assert.ok(evaluated >= Math.floor(elapsed / POLL_MS / 2), `deadline ticks ${evaluated} keep at least half the schedule (CI jitter slack; the pre-fix starvation ran 0) with ${elapsed} ms / ${POLL_MS} ms`);
  assert.equal(st.healthy, true, "fresh heads keep the stream healthy (no catch-up can hold it unhealthy)");
  assert.ok(st.wakeCycles >= 1);
});

test("evm_hidden_edges_bot main(): an unhealthy stream (1-hour-stale heads faster than pollMs) still gets its polled cycles; wakes stay bounded", async () => {
  const { elapsed, st } = await runUnderSpam({ ageS: 3_600, step: 1 });
  assert.equal(st.schema, "apex.push_trigger.v2");
  assert.equal(st.healthy, false, "1-hour-stale heads never prove the stream healthy");
  assert.ok(st.streams[0].insaneTimestamps > 0);
  assert.ok(st.pollTicksRun >= 2, `the poll ran under the spam (pollTicksRun ${st.pollTicksRun}, ${elapsed} ms)`);
  assert.ok(st.pollTicksRun >= Math.floor(elapsed / POLL_MS / 2), `poll ticks ${st.pollTicksRun} keep at least half the schedule (CI jitter slack; the pre-fix starvation ran 0) with ${elapsed} ms / ${POLL_MS} ms`);
  assert.ok(st.wakeCycles >= 1, "the heads still woke cycles");
  assert.ok(st.wakeCycles <= Math.ceil(elapsed / 100) + 2, `wake cycles ${st.wakeCycles} bounded by the 100 ms spacing`);
});
