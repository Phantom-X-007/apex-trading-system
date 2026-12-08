// W68 PR #769 round 5 (Gemini P1, finding 2, sol_jito_bot): both main() paths (disarmed main and armed runArmedMain)
// opened the relay bus, then `await loop.trigger()` before they installed the poll timer and the SIGINT / SIGTERM handlers
// and returned their handle. trigger() drains the coalesced loop until idle, so `sol_delta` frames arriving faster than
// (min wake spacing + a cycle that awaits its RPC / runtime) kept it busy forever: no poll (pollTicksRun 0), no signal
// handler, main() never returned. Now both paths share startSolPushLoop: every control is in place before the bus opens
// and main() awaits only the FIRST cycle. (sol_jito has no maxCycles option.) Offline: a loopback TCP relay bus, an
// injected RPC client / fake live runtime whose reads answer after 35 ms; nothing touches a network beyond 127.0.0.1.
//
// The bus counts as healthy on ANY event (it carries no timestamp), so a fast clock (`nowFn` jumps 3 s per read) makes
// every poll tick see a >2 s-old event: the stream is "stale" while frames still arrive every 15 ms, which is exactly the
// unhealthy-but-noisy pattern the fallback poll must survive.
import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import net from "node:net";
import os from "node:os";
import path from "node:path";

import { main as solMain } from "../../sol_jito_runner.mjs";
import { delay, readPushStatus, signalListeners, startSpam, waitFor, within } from "../../../keepers_evm/test/unit/push_starvation_harness.mjs";

const POLL_MS = 250;
const RPC_DELAY_MS = 35;
const HEAD = 310_000_102n;

function chainHead() {
  return {
    slot: HEAD,
    blockHeight: 289_500_044n,
    blockhash: "SlowBlockhash11111111111111111111111111111111",
    lastValidBlockHeight: 289_500_194n,
    recentFeeSamples: 4,
    p50MicroLamportsPerCu: 10_000n,
    p75MicroLamportsPerCu: 20_000n,
  };
}

/** Read-only RPC client stub for the disarmed scan: every head read answers after RPC_DELAY_MS. */
function slowRpcClient(calls) {
  return {
    async fetchChainHead() {
      calls.n += 1;
      await delay(RPC_DELAY_MS);
      return chainHead();
    },
  };
}

/** JSON-RPC fetch for the armed scan's read-only client: every read answers after RPC_DELAY_MS. */
function slowFetch(calls) {
  const results = {
    getSlot: Number(HEAD),
    getBlockHeight: 289_500_044,
    getLatestBlockhash: { context: { slot: Number(HEAD) }, value: { blockhash: "SlowBlockhash11111111111111111111111111111111", lastValidBlockHeight: 289_500_194 } },
    getRecentPrioritizationFees: [{ slot: Number(HEAD) - 1, prioritizationFee: 25_000 }],
  };
  return async (_url, init) => {
    calls.n += 1;
    await delay(RPC_DELAY_MS);
    const body = JSON.parse(init.body);
    if (!(body.method in results)) throw new Error(`unexpected RPC ${body.method}`);
    return { ok: true, status: 200, headers: { get: () => null }, json: async () => ({ jsonrpc: "2.0", id: body.id, result: results[body.method] }) };
  };
}

/** Fake armed runtime: every live cycle takes RPC_DELAY_MS; never signs or sends anything. */
function slowLive(calls) {
  return {
    released: 0,
    started: 0,
    async runCycle() {
      calls.n += 1;
      await delay(RPC_DELAY_MS);
      return { candidates: 0, submitted: 0, results: [], reconciled: { checked: 0 } };
    },
    statusFields: () => ({ mode: "LIVE_ARMED_ATOMIC", liveArmed: true, liveBroadcastCapable: true, broadcastsAttempted: 0, live: { fake: true } }),
    release() {
      this.released += 1;
    },
    start() {
      this.started += 1;
      return this;
    },
  };
}

async function startBus() {
  const socks = new Set();
  const server = net.createServer((s) => {
    socks.add(s);
    s.on("error", () => {});
    s.on("close", () => socks.delete(s));
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  let seq = 0;
  return {
    port: server.address().port,
    socks,
    send() {
      seq += 1;
      const line = `${JSON.stringify({ seq, topic: "sol_delta", payload: { contentChanged: true } })}\n`;
      for (const s of socks) if (!s.destroyed) s.write(line);
    },
    close() {
      for (const s of socks) s.destroy();
      return new Promise((r) => server.close(r));
    },
  };
}

async function runStarvationCase({ armed }) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), `w68-sol-starve-${armed ? "armed" : "disarmed"}-`));
  const bus = await startBus();
  const calls = { n: 0 };
  const live = slowLive(calls);
  let k = 0;
  const nowFn = () => Date.now() + (k += 3_000); // every read is >2 s after the previous one: the bus never stays "fresh"
  const env = armed
    ? {
        SOL_JITO_LIVE_ARMED: "1",
        APEX_SOL_PRIVATE_KEY: "never-read-by-the-stub-runtime",
        SOL_RPC_PRIMARY_URL: "https://rpc.fake-solana.test/",
        SOL_RPC_FALLBACK_URL: "https://rpc-backup.fake-solana-b.test/",
        SOL_JITO_EVENT_BUS_PORT: String(bus.port),
      }
    : { SOL_JITO_LIVE_ARMED: "0", SOL_RPC_PRIMARY_URL: "https://rpc.fake-solana.test/", SOL_JITO_EVENT_BUS_PORT: String(bus.port) };
  const deps = armed
    ? {
        createRuntime: async () => live,
        opportunityProducer: null,
        startSpeedStack: async () => ({ speedStack: null }),
        fetchImpl: slowFetch(calls),
        nowFn,
        stderr: () => {},
      }
    : {
        createProducer: () => null,
        startSpeedStack: async () => ({ speedStack: null, rpcClient: slowRpcClient(calls) }),
        nowFn,
      };
  const baseSignals = signalListeners();
  const run = solMain(["--state-dir", dir, "--poll-ms", String(POLL_MS)], env, deps);
  let handle = null;
  let spam = null;
  try {
    assert.ok(await waitFor(() => bus.socks.size > 0, { timeoutMs: 2_000 }), "the relay bus connected");
    spam = startSpam(() => bus.send(), 15);
    const out = await within(run, POLL_MS * 4);
    assert.equal(out.settled, true, "main() returned its handle while bus frames kept arriving");
    handle = out.value;
    assert.equal(handle.ok, true, JSON.stringify(handle));
    assert.equal(Boolean(handle.armed), armed);
    assert.equal(signalListeners(), baseSignals + 2, "SIGINT / SIGTERM handlers registered");
    const polled = await waitFor(() => (readPushStatus(dir)?.pollTicksRun ?? 0) >= 1, { timeoutMs: POLL_MS * 5 });
    const st = readPushStatus(dir);
    assert.ok(polled, `the fallback poll ran (pollTicksRun ${st?.pollTicksRun ?? 0})`);
    assert.ok(st.wakeCycles >= 1, "bus frames still woke cycles");
    assert.ok(calls.n >= 2, "cycles really awaited the slow RPC / runtime");
    process.emit("SIGTERM");
    assert.equal(signalListeners(), baseSignals, "SIGTERM ran the shutdown and removed the handlers");
    // W68 round 6: the release waits for the in-flight cycle (drain before release), so it lands shortly after SIGTERM
    if (armed) assert.ok(await waitFor(() => live.released === 1, { timeoutMs: 1_000 }), "the armed runtime is released after SIGTERM's drain");
    assert.ok(await waitFor(() => !handle.loop.isRunning(), { timeoutMs: 1_000 }), "the loop goes idle after SIGTERM");
    assert.ok(await waitFor(() => bus.socks.size === 0, { timeoutMs: 1_000 }), "the bus socket is closed");
    const n = calls.n;
    await delay(POLL_MS * 2);
    assert.equal(calls.n, n, "no cycle after shutdown (no poll timer, no wake)");
  } finally {
    spam?.stop();
    if (!handle) {
      const late = await within(run, 5_000); // a starved loop (pre-fix) unwinds once the frames stop
      handle = late.value ?? null;
    }
    handle?.stop?.();
    await delay(RPC_DELAY_MS * 3);
    await bus.close();
    process.exitCode = 0;
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

test("sol_jito disarmed main(): sol_delta frames every 15 ms + a 35 ms RPC: handle returned, poll runs, SIGTERM stops it", async () => {
  await runStarvationCase({ armed: false });
});

test("sol_jito armed main() (fake runtime, never sends): same frame spam + 35 ms reads: handle returned, poll runs, SIGTERM stops it", async () => {
  await runStarvationCase({ armed: true });
});
