// W68 PR #769 round 6 (Gemini P1, finding 2, univ4_fluid_bot): shutdown() called live?.close() (the signer lock)
// synchronously on SIGTERM while a cycle could still be between its RPC reads and its broadcast. Now shutdown() stops new
// work synchronously, awaits the ONE in-flight cycle (bounded by SHUTDOWN_DRAIN_TIMEOUT_MS) and only then closes the live
// session; it returns a promise resolving { drained }. Offline: an injected RPC whose second head read is held.
import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import { main } from "../../univ4_fluid_runner.mjs";
import * as PT from "../../../keepers_evm/push_trigger.mjs";
import { delay, signalListeners, waitFor } from "../../../keepers_evm/test/unit/push_starvation_harness.mjs";

function deferred() {
  let resolve;
  const promise = new Promise((r) => {
    resolve = r;
  });
  return { promise, resolve };
}

function heldRpc(hold) {
  const rpc = {
    calls: 0,
    events: [],
    async getLatestBlockSummary() {
      rpc.calls += 1;
      if (rpc.calls >= 2) {
        rpc.events.push("cycle-start");
        await hold.promise;
        rpc.events.push("cycle-end");
      }
      return { blockNumber: 0x100n, timestampS: BigInt(Math.floor(Date.now() / 1000)), baseFeePerGas: 1_000_000_000n };
    },
  };
  return rpc;
}

async function start(rpc, extraDeps = {}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w68-r6-univ4-drain-"));
  const handle = await main(["--poll-ms", "250", "--state-dir", dir], { UNIV4_FLUID_LIVE_ARMED: "0" }, { rpc, ...extraDeps });
  return { dir, handle };
}

test("univ4 SIGTERM mid-cycle: shutdown waits for the in-flight cycle before closing the live session (returns { drained: true })", async () => {
  const hold = deferred();
  const rpc = heldRpc(hold);
  const baseSignals = signalListeners();
  const { dir, handle } = await start(rpc);
  try {
    assert.equal(handle.ok, true);
    assert.ok(await waitFor(() => rpc.events.includes("cycle-start")), "the poll started cycle 2");
    const stopping = handle.stop();
    assert.equal(signalListeners(), baseSignals, "handlers removed synchronously");
    assert.equal(typeof stopping?.then, "function", "shutdown() returns the drain promise");
    let settled = false;
    void stopping.then(() => {
      settled = true;
    });
    await delay(40);
    assert.equal(settled, false, "shutdown is not done while the cycle is in flight (the live session stays open)");
    hold.resolve();
    assert.deepEqual(await stopping, { drained: true });
    assert.deepEqual(rpc.events, ["cycle-start", "cycle-end"]);
    const calls = rpc.calls;
    await delay(600);
    assert.equal(rpc.calls, calls, "no cycle after shutdown");
  } finally {
    hold.resolve();
    await handle?.stop?.();
    process.exitCode = 0;
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("univ4 SIGTERM with a hung cycle: bounded drain resolves { drained: false } and asks to exit with code 4", async () => {
  const hold = deferred();
  const rpc = heldRpc(hold);
  const exits = [];
  const { dir, handle } = await start(rpc, { shutdownDrainTimeoutMs: 60, exitOnDrainTimeout: (c) => exits.push(c) });
  try {
    assert.ok(await waitFor(() => rpc.events.includes("cycle-start")));
    const t0 = Date.now();
    process.emit("SIGTERM");
    assert.ok(await waitFor(() => exits.length === 1, { timeoutMs: 1_000 }), "the drain timed out");
    assert.ok(Date.now() - t0 < 1_000);
    assert.deepEqual(exits, [PT.SHUTDOWN_DRAIN_TIMEOUT_EXIT_CODE]);
    assert.deepEqual(await handle.stop(), { drained: false }, "the same shutdown promise");
  } finally {
    hold.resolve();
    await delay(20);
    process.exitCode = 0;
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
