// W68 PR #769 round 5 (Gemini P1, finding 1): stablecoin_depeg_bot's newHeads callback called runner.trigger() as well as
// waking the while loop. With heads arriving faster than the min wake spacing + a cycle that really awaits its RPC, the
// loop's `await runner.trigger()` kept draining queued runs and never returned: the poll deadline was never evaluated
// (pollTicksRun 0), maxCycles was never checked and SIGTERM could not stop the process. (The round-4 test passed only
// because its cycle took ~0 ms.) Now a head only wakes the loop, so every `await runner.trigger()` is exactly one run.
// Offline: fake WS, a mock JSON-RPC that answers every read after 60 ms; nothing touches a network.
import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import { main } from "../../depeg_runner.mjs";
import { delay, headFrame, makeFakeWs, readPushStatus, signalListeners, startSpam, waitFor, within } from "../../../keepers_evm/test/unit/push_starvation_harness.mjs";

const POLL_MS = 300;
const RPC_DELAY_MS = 60;
const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;

/** One on-chain CURVE / CLMM-style pool on Ethereum, so every cycle hydrates it over the (slow) RPC. */
const POOL = {
  opportunityId: "eth-usds-usdc",
  routeKind: "PSM_DEX_ARB",
  chainName: "ethereum",
  chainId: 1,
  pair: "USDS/USDC",
  protocolStable: "USDS",
  reserveGem: "USDC",
  onChain: true,
  psm: { address: A(0xb5), gemAddress: A(0xdc), pocketAddress: A(0xc0), gemDecimals: 6, mintCapRemainingUsdMicro: "0" },
  dex: { kind: "clmm_1bp", poolAddress: A(0xc7), stableIsToken0: false },
};

/** Every JSON-RPC read answers after RPC_DELAY_MS (head / chain id valid, eth_call empty: the pool just fails to hydrate). */
function slowRpcFetch() {
  const calls = { n: 0 };
  const fetchImpl = async (_url, init) => {
    calls.n += 1;
    await delay(RPC_DELAY_MS);
    const body = JSON.parse(init.body);
    const one = (b) => {
      const nowS = Math.floor(Date.now() / 1000);
      const result = b.method === "eth_chainId" ? "0x1"
        : b.method === "eth_blockNumber" ? "0x100"
        : b.method === "eth_getBlockByNumber" ? { number: "0x100", hash: `0x${"ab".repeat(32)}`, timestamp: `0x${nowS.toString(16)}`, baseFeePerGas: "0x3b9aca00", gasLimit: "0x1c9c380" }
        : "0x";
      return { jsonrpc: "2.0", id: b.id, result };
    };
    const text = JSON.stringify(Array.isArray(body) ? body.map(one) : one(body));
    return { ok: true, status: 200, headers: { get: () => null }, text: async () => text, json: async () => JSON.parse(text) };
  };
  return { calls, fetchImpl };
}

async function startRun({ maxCycles } = {}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w68-depeg-starve-"));
  const poolsFile = path.join(dir, "pools.json");
  fs.writeFileSync(poolsFile, JSON.stringify([POOL]));
  const FakeWs = makeFakeWs("0x1");
  const rpc = slowRpcFetch();
  const baseSignals = signalListeners();
  const t0 = Date.now();
  const run = main(["--poll-ms", String(POLL_MS), "--state-dir", path.join(dir, "state")], {
    env: {
      STABLE_DEPEG_LIVE_ARMED: "0",
      STABLE_DEPEG_ETH_RPC_URLS: "https://eth-rpc.example.invalid/v2/RPC_SECRET",
      STABLE_DEPEG_ETH_WS_URLS: "wss://eth-ws.example.invalid/v2/WS_SECRET",
      STABLE_DEPEG_POOLS_FILE: poolsFile,
    },
    loadDotenv: false,
    stdout: { write: () => true },
    fetchImpl: rpc.fetchImpl,
    WebSocketImpl: FakeWs,
    ...(maxCycles !== undefined ? { maxCycles } : {}),
  });
  assert.ok(await waitFor(() => FakeWs.sockets.length > 0, { timeoutMs: 2_000 }), "the newHeads socket opened");
  let n = 0x1000;
  const spam = startSpam(() => FakeWs.sockets[0].emit("message", headFrame((n += 1), 3_600)), 40);
  const statusDir = path.join(dir, "state");
  const cleanup = async () => {
    spam.stop();
    // A starved loop (the pre-fix code) only unwinds once the heads stop; SIGTERM then ends it. Bounded either way.
    for (let i = 0; i < 100 && !(await within(run, 50)).settled; i += 1) process.emit("SIGTERM");
    await delay(RPC_DELAY_MS * 3); // any in-flight mock read finishes before the directory goes
    fs.rmSync(dir, { recursive: true, force: true });
  };
  return { run, rpc, spam, statusDir, t0, baseSignals, FakeWs, cleanup };
}

test("depeg main(): 1-hour-stale heads every 40 ms + a 60 ms RPC: the poll runs within a few pollMs and SIGTERM exits cleanly", async () => {
  const r = await startRun();
  try {
    const polled = await waitFor(() => (readPushStatus(r.statusDir)?.pollTicksRun ?? 0) >= 1, { timeoutMs: POLL_MS * 5 });
    const st = readPushStatus(r.statusDir);
    assert.ok(polled, `the fallback poll ran within ${POLL_MS * 5} ms of heads (pollTicksRun ${st?.pollTicksRun ?? 0})`);
    assert.equal(st.healthy, false, "1-hour-stale heads never prove the stream healthy");
    assert.ok(r.rpc.calls.n >= 2, "cycles really awaited the slow RPC");
    process.emit("SIGTERM");
    const out = await within(r.run, 1_500);
    assert.equal(out.settled, true, "SIGTERM ended main() while heads kept arriving");
    assert.equal(out.value, 0);
    assert.equal(signalListeners(), r.baseSignals, "its signal handlers are removed");
    assert.ok(r.FakeWs.sockets.every((s) => s.closed), "every socket is closed");
  } finally {
    await r.cleanup();
  }
});

test("depeg main(): maxCycles is honoured under the same head spam (60 ms RPC)", async () => {
  const r = await startRun({ maxCycles: 5 });
  try {
    const out = await within(r.run, 4_000);
    assert.equal(out.settled, true, "main() returned after maxCycles while heads kept arriving");
    assert.equal(out.value, 0);
    const st = readPushStatus(r.statusDir);
    assert.ok(st, "status written");
    assert.ok(st.pollTicksRun + st.pollTicksSkipped >= 1 || Date.now() - r.t0 < POLL_MS, "the poll deadline was evaluated");
    assert.equal(signalListeners(), r.baseSignals);
    assert.ok(r.FakeWs.sockets.every((s) => s.closed));
    const status = JSON.parse(fs.readFileSync(path.join(r.statusDir, "keeper_status.json"), "utf8"));
    assert.equal(status.cycle, 5, "exactly maxCycles cycles ran");
  } finally {
    await r.cleanup();
  }
});
