// W68 PR #769 round 5 (Gemini P1, finding 2, univ4_fluid_bot): main() opened the newHeads stream, then `await
// loop.trigger()` before it installed the poll timer and the SIGINT / SIGTERM handlers and returned its handle.
// trigger() drains the coalesced loop until idle, so heads arriving faster than (min wake spacing + a scan that awaits its
// RPC) kept it busy forever: no poll (pollTicksRun 0), no signal handler, main() never returned. Now every control is in
// place before the stream opens and main() awaits only the FIRST cycle. (univ4 has no maxCycles option.) Offline: fake WS
// and an injected RPC whose head read answers after 35 ms.
import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import { main } from "../../univ4_fluid_runner.mjs";
import { delay, headFrame, makeFakeWs, readPushStatus, signalListeners, startSpam, waitFor, within } from "../../../keepers_evm/test/unit/push_starvation_harness.mjs";

const POLL_MS = 250; // the runner's floor
const RPC_DELAY_MS = 35;

test("univ4 main(): stale heads every 15 ms + a 35 ms RPC: main() returns its handle, the poll runs within a few pollMs, SIGTERM stops it", async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w68-univ4-starve-"));
  const FakeWs = makeFakeWs("0x1");
  const rpcCalls = { n: 0 };
  const rpc = {
    async getLatestBlockSummary() {
      rpcCalls.n += 1;
      await delay(RPC_DELAY_MS);
      return { blockNumber: 0x100n, timestampS: BigInt(Math.floor(Date.now() / 1000)), baseFeePerGas: 1_000_000_000n };
    },
  };
  const baseSignals = signalListeners();
  const run = main(
    ["--poll-ms", String(POLL_MS), "--state-dir", dir],
    { UNIV4_FLUID_LIVE_ARMED: "0", UNIV4_FLUID_WS_URLS: "wss://eth-ws.example.invalid/v2/WS_SECRET" },
    { WebSocketImpl: FakeWs, rpc },
  );
  let handle = null;
  let spam = null;
  try {
    assert.ok(await waitFor(() => FakeWs.sockets.length > 0, { timeoutMs: 2_000 }), "the newHeads socket opened");
    let n = 0x1000;
    spam = startSpam(() => FakeWs.sockets[0].emit("message", headFrame((n += 1), 3_600)), 15);
    const out = await within(run, POLL_MS * 4);
    assert.equal(out.settled, true, "main() returned its handle while heads kept arriving");
    handle = out.value;
    assert.equal(handle.ok, true);
    assert.equal(typeof handle.stop, "function");
    assert.equal(signalListeners(), baseSignals + 2, "SIGINT / SIGTERM handlers registered");
    const polled = await waitFor(() => (readPushStatus(dir)?.pollTicksRun ?? 0) >= 1, { timeoutMs: POLL_MS * 5 });
    assert.ok(polled, `the fallback poll ran (pollTicksRun ${readPushStatus(dir)?.pollTicksRun ?? 0})`);
    assert.equal(readPushStatus(dir).healthy, false, "1-hour-stale heads never prove the stream healthy");
    assert.ok(rpcCalls.n >= 2, "scans really awaited the slow RPC");
    process.emit("SIGTERM");
    assert.equal(signalListeners(), baseSignals, "SIGTERM ran the shutdown and removed the handlers");
    assert.ok(FakeWs.sockets.every((s) => s.closed), "every socket is closed");
    assert.ok(await waitFor(() => !handle.loop.isRunning(), { timeoutMs: 1_000 }), "the loop goes idle after SIGTERM");
    const runs = handle.loop.stats().runs;
    await delay(POLL_MS * 2);
    assert.equal(handle.loop.stats().runs, runs, "no run after shutdown (no poll timer, no wake)");
  } finally {
    spam?.stop();
    if (!handle) {
      const late = await within(run, 5_000); // a starved loop (pre-fix) unwinds once the heads stop
      handle = late.value ?? null;
    }
    handle?.stop?.();
    await delay(RPC_DELAY_MS * 3);
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
