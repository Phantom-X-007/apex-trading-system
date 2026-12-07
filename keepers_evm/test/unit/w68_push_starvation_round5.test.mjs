// W68 PR #769 round 5 (Gemini P1, finding 2, keepers_evm): main() opened the newHeads stream, then `await loop.trigger()`
// before it installed the poll timer, the SIGINT / SIGTERM handlers and the maxCycles check. trigger() drains the
// coalesced loop until idle, so heads arriving faster than (min wake spacing + a cycle that awaits its RPC) kept it busy
// forever: no poll (pollTicksRun 0), no signal handler, maxCycles ignored, main() never returned. Now every control is
// in place before the stream opens and the first cycle is started, never awaited. Offline: fake WS + a mock JSON-RPC
// that answers every read after 35 ms.
import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { main } from "../../keeper_runner.mjs";
import { makeEvmRpc } from "../../evm_rpc.mjs";
import { attestingFetch } from "./attested_multicall_fixture.mjs";
import { delay, headFrame, makeFakeWs, readPushStatus, signalListeners, startSpam, waitFor, within } from "./push_starvation_harness.mjs";

const RPC_DELAY_MS = 35;

function slowEthRpc() {
  const calls = { n: 0 };
  const fetchImpl = async (_url, init) => {
    calls.n += 1;
    await delay(RPC_DELAY_MS);
    const b = JSON.parse(init.body);
    const nowS = Math.floor(Date.now() / 1000);
    const result = b.method === "eth_chainId" ? "0x1"
      : b.method === "eth_getBlockByNumber" ? { number: "0x100", hash: `0x${"ab".repeat(32)}`, timestamp: `0x${nowS.toString(16)}`, baseFeePerGas: "0x3b9aca00", gasLimit: "0x1c9c380" }
      : "0x";
    return { status: 200, text: async () => JSON.stringify({ jsonrpc: "2.0", id: b.id, result }) };
  };
  // PR #731: the runner refuses an injected client not bound to its chain (no fetch at all), a scan head carries its hash
  // and every scan batch is attested in-batch; bound + attesting, every cycle really awaits the slow mock RPC again.
  return { calls, rpc: makeEvmRpc("https://eth-rpc.example.invalid/v2/RPC_SECRET", { expectedChainId: 1, fetchImpl: attestingFetch(fetchImpl) }) };
}

async function startRun({ pollMs, maxCycles } = {}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w68-keeper-starve-"));
  const FakeWs = makeFakeWs("0x1");
  const eth = slowEthRpc();
  const lines = [];
  const baseSignals = signalListeners();
  const run = main(
    ["--poll-ms", String(pollMs), "--state-dir", dir],
    { KEEPER_LIVE_ARMED: "0", KEEPER_ETH_WS_URLS: "wss://eth-ws.example.invalid/v2/WS_SECRET" },
    {
      WebSocketImpl: FakeWs,
      ethRpc: eth.rpc,
      stdout: { write: (s) => lines.push(s) },
      stderr: { write: () => {} },
      ...(maxCycles !== undefined ? { maxCycles } : {}),
    },
  );
  assert.ok(await waitFor(() => FakeWs.sockets.length > 0, { timeoutMs: 2_000 }), "the newHeads socket opened");
  let n = 0x1000;
  const spam = startSpam(() => FakeWs.sockets[0].emit("message", headFrame((n += 1), 3_600)), 15);
  const cleanup = async () => {
    spam.stop();
    for (let i = 0; i < 100 && !(await within(run, 50)).settled; i += 1) process.emit("SIGTERM");
    await delay(RPC_DELAY_MS * 4); // any in-flight mock read finishes before the directory goes
    fs.rmSync(dir, { recursive: true, force: true });
  };
  return { run, dir, eth, lines, baseSignals, FakeWs, cleanup, cycles: () => lines.filter((l) => l.includes('"durationMs"')).length };
}

test("keepers_evm main(): stale heads every 15 ms + a 35 ms RPC: handlers armed, the poll runs within a few pollMs, SIGTERM returns 0", async () => {
  const POLL_MS = 250;
  const r = await startRun({ pollMs: POLL_MS });
  try {
    assert.ok(await waitFor(() => signalListeners() >= r.baseSignals + 2, { timeoutMs: POLL_MS }), "SIGINT / SIGTERM handlers registered while heads arrive");
    const polled = await waitFor(() => (readPushStatus(r.dir)?.pollTicksRun ?? 0) >= 1, { timeoutMs: POLL_MS * 5 });
    assert.ok(polled, `the fallback poll ran (pollTicksRun ${readPushStatus(r.dir)?.pollTicksRun ?? 0})`);
    assert.equal(readPushStatus(r.dir).healthy, false, "1-hour-stale heads never prove the stream healthy");
    assert.ok(r.eth.calls.n >= 2, "cycles really awaited the slow RPC");
    process.emit("SIGTERM");
    const out = await within(r.run, 1_000);
    assert.equal(out.settled, true, "SIGTERM ended main() while heads kept arriving");
    assert.equal(out.value, 0);
    assert.equal(signalListeners(), r.baseSignals, "its signal handlers are removed");
    assert.ok(r.FakeWs.sockets.every((s) => s.closed), "every socket is closed");
    const after = r.cycles();
    await delay(300);
    assert.ok(r.cycles() <= after + 1, "no cycle starts after shutdown (at most the one already in flight finishes)");
  } finally {
    await r.cleanup();
  }
});

test("keepers_evm main(): maxCycles is honoured under the same head spam; the poll still ran", async () => {
  const POLL_MS = 250; // the keeper floor
  const r = await startRun({ pollMs: POLL_MS, maxCycles: 8 });
  try {
    const out = await within(r.run, 4_000);
    assert.equal(out.settled, true, "main() returned after maxCycles while heads kept arriving");
    assert.equal(out.value, 0);
    await delay(200);
    assert.equal(r.cycles(), 8, "exactly maxCycles cycles ran");
    const st = readPushStatus(r.dir);
    assert.ok(st.pollTicksRun >= 1, `the fallback poll ran (pollTicksRun ${st.pollTicksRun})`);
    assert.equal(signalListeners(), r.baseSignals);
    assert.ok(r.FakeWs.sockets.every((s) => s.closed));
  } finally {
    await r.cleanup();
  }
});

// Structural ratchet over every coalesced-loop runner in the W68 push set. Interval runners (setInterval poll): nothing
// awaits loop.trigger() (it drains until idle; only a one-shot first-cycle latch may be awaited). While-loop runners: the
// control loop (and --once) is the ONLY caller of runner.trigger(), always awaited there; a stream callback only wakes it.
const REPO = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../../..");
const INTERVAL_RUNNERS = ["keepers_evm/keeper_runner.mjs", "univ4_fluid_bot/univ4_fluid_runner.mjs", "sol_jito_bot/sol_jito_runner.mjs"];
/** Source without comments (a comment may name the very call it forbids). */
const code = (rel) => fs.readFileSync(path.join(REPO, rel), "utf8").replace(/\/\*[\s\S]*?\*\//g, "").replace(/(^|[^:])\/\/.*$/gm, "$1");
const WHILE_LOOP_RUNNERS = ["stablecoin_depeg_bot/depeg_runner.mjs", "evm_hidden_edges_bot/hidden_edges_runner.mjs", "oracle_rebase_bot/oracle_rebase_runner.mjs"];

test("ratchet: no runner awaits a coalesced loop's drain on its startup path, and no stream callback drives a while-loop runner", () => {
  for (const rel of INTERVAL_RUNNERS) {
    const src = code(rel);
    assert.doesNotMatch(src, /await\s+loop\.trigger\(/, `${rel}: await loop.trigger() drains until idle (a wake stream can starve it)`);
  }
  for (const rel of WHILE_LOOP_RUNNERS) {
    const src = code(rel);
    const all = src.match(/runner\.trigger\(/g) ?? [];
    const awaited = src.match(/await\s+runner\.trigger\(/g) ?? [];
    assert.ok(all.length >= 1, `${rel}: runner found`);
    assert.equal(all.length, awaited.length, `${rel}: every runner.trigger() is the awaited control-loop / --once call`);
  }
});

// W68 round 6 (Gemini P1, findings 1 + 2): the same structural scan, extended. Interval runners release the signer lock
// only after a bounded drain of the in-flight cycle; sui_keeper (a while-loop runner with a coalesced stream kick) keeps
// its pollMs wait ref'd (an unref'd wait let a stream-mode process exit after one tick), stops the stream in a finally
// that drains it, and its checkpoint callback is a sync wake (never awaits a tick).
test("ratchet (round 6): drain before release in every interval runner; sui_keeper's wait is ref'd and its stream drains on stop", () => {
  for (const rel of INTERVAL_RUNNERS) {
    assert.match(code(rel), /drainInFlight\(\(\) => loop\.idle\(\)/, `${rel}: shutdown drains the in-flight cycle before releasing the lock`);
  }
  const sui = code("sui_mev_bot/sui_keeper.mjs");
  const start = sui.indexOf("async function runKeeperLoop(");
  const end = sui.indexOf("async function runArmedCli(");
  assert.ok(start > 0 && end > start, "sui_keeper runKeeperLoop found");
  const loopFn = sui.slice(start, end);
  assert.doesNotMatch(loopFn, /\.unref\b/, "sui_keeper: the pollMs wait keeps the process alive (never unref'd)");
  assert.match(loopFn, /finally\s*\{\s*await\s+keeper\.stopStream\(\);?\s*\}/, "sui_keeper: stopStream() (which drains the in-flight tick) runs in a finally");
  assert.doesNotMatch(sui, /rpc\.onCheckpoint\(\s*async\b/, "sui_keeper: the checkpoint callback is a sync wake");
  assert.match(sui, /while \(streamRun \|\| inFlight\)/, "sui_keeper: stopStream() awaits the in-flight wake run and tick");
});
