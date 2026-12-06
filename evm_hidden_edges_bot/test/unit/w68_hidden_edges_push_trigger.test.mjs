// W68 evm_hidden_edges_bot push trigger wired end to end (offline: fake WS, injected catch-up): newHeads drive cycles; a stream gap
// is admitted only after its pinned catch-up read succeeds (a failed catch-up starts no cycle and is retried at the
// next head); the push-trigger health lands in keeper_status.json (soakMetrics.pushTrigger).
import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import { main } from "../../hidden_edges_runner.mjs";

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
  // W68 round 3: the runner proves the socket's chain (eth_chainId) before it subscribes.
  send(s) { const m = JSON.parse(s); if (m.method === "eth_chainId") queueMicrotask(() => this.emit("message", { data: JSON.stringify({ jsonrpc: "2.0", id: m.id, result: "0x1" }) })); }
  emit(type, ev) { for (const fn of this.listeners.get(type) ?? []) fn(ev); }
  close() { this.closed = true; }
}
// W68 round 2: an undated head is refused once a freshness bound is set, so every fixture head carries a fresh timestamp.
const head = (n) => ({ data: JSON.stringify({ jsonrpc: "2.0", method: "eth_subscription", params: { result: { number: `0x${n.toString(16)}`, hash: `0x${n.toString(16).padStart(64, "0")}`, timestamp: `0x${Math.floor(Date.now() / 1000).toString(16)}` } } }) });

test("evm_hidden_edges_bot main(): a gapped head waits for its pinned catch-up; a failed catch-up admits nothing and is retried at the next head", async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w68-evm_hidden_edges_bot-"));
  const catchUps = [];
  let ok = false;
  try {
    const run = main(["--poll-ms", "60000", "--state-dir", dir], {
      env: { HIDDEN_EDGES_LIVE_ARMED: "0", HIDDEN_EDGES_WS_URLS: "wss://eth-ws.example.invalid/v2/WS_SECRET", MORPHO_ENABLED: "0", EULER_ENABLED: "0" },
      loadDotenv: false,
      stdout: { write: () => true },
      WebSocketImpl: FakeWs,
      maxCycles: 3,
      pushCatchUpFactory: () => async ({ head: h }) => {
        catchUps.push(h.seq);
        return ok ? { ok: true } : { ok: false, reason: "BLOCK_NOT_FOUND" };
      },
    });
    for (let i = 0; i < 100 && FakeWs.sockets.length < 1; i += 1) await new Promise((r) => setTimeout(r, 10));
    const ws = FakeWs.sockets.at(-1);
    await new Promise((r) => setTimeout(r, 60));
    ws.emit("message", head(0x10)); // cycle 2
    await new Promise((r) => setTimeout(r, 60));
    ws.emit("message", head(0x13)); // gap: catch-up fails -> no cycle (maxCycles 3 would otherwise end the run here)
    await new Promise((r) => setTimeout(r, 60));
    assert.deepEqual(catchUps, [0x13n]);
    ok = true;
    ws.emit("message", head(0x14)); // owed catch-up succeeds -> cycle 3 -> exit
    assert.equal(await run, 0);
    assert.deepEqual(catchUps, [0x13n, 0x14n]);
    const st = JSON.parse(fs.readFileSync(path.join(dir, "keeper_status.json"), "utf8")).soakMetrics.pushTrigger;
    assert.equal(st.schema, "apex.push_trigger.v1");
    assert.equal(st.streams[0].gapsTotal, 1);
    assert.equal(st.streams[0].catchUpFailures, 1);
    assert.equal(st.streams[0].catchUpsOk, 1);
    assert.equal(st.streams[0].lastAdmittedSeq, "20");
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
