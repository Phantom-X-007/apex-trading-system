// W68 PR #769 round 6 (Gemini P1, finding 2): an armed SIGTERM released the signer lock while a cycle was still in flight.
// keeper_runner's finish() called live.close() (lock release) synchronously, so a replacement process could take the
// lock and sign at the same nonce while the old cycle was still between its RPC reads and its broadcast: two bundles at
// nonce 0, and the old process overwrote the replacement's nonce mark / pending journal.
//
// Fix, step 1 (runner): drain before release (stop + clear the poll timer + close the sockets synchronously, await the ONE
// in-flight cycle, only then close the live session); bounded by SHUTDOWN_DRAIN_TIMEOUT_MS. Step 2 (defense in depth):
// acquireSignerLock exposes held() and executeOne refuses SIGNER_LOCK_NOT_HELD right before signing.
//
// Offline: the in-memory EVM mock (./live_harness.mjs) and an injected scan RPC; nothing leaves the process.
import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";

import * as S from "../../evm_live_signer.mjs";
import * as E from "../../executor_v3_encoder.mjs";
import { keeperLiveSpec } from "../../keeper_live_plans.mjs";
import { CHAINLINK_ETH_USD_MAINNET, createCoalescedLoop, main as runKeeperMain } from "../../keeper_runner.mjs";
import { MULTICALL3_ADDRESS, encodeDynamicBytes, makeEvmRpc, padBool, padUint256 } from "../../evm_rpc.mjs";
import * as PT from "../../push_trigger.mjs";
import { GWEI, RPC_URL, RPC_URL_B, armedEnv, createMockEvm, tempDir, word, writeKeyFile } from "./live_harness.mjs";
import { attestingFetch, signerSeesScan } from "./attested_multicall_fixture.mjs";
import { pegKeeperRow } from "./pegkeeper_membership_fixture.mjs";

const WAD = 10n ** 18n;
const POOL = "0x9999999999999999999999999999999999999991";
const delay = (ms) => new Promise((r) => setTimeout(r, ms));

function deferred() {
  let resolve;
  const promise = new Promise((r) => {
    resolve = r;
  });
  return { promise, resolve };
}

async function waitFor(pred, timeoutMs = 3_000) {
  const t0 = Date.now();
  while (Date.now() - t0 < timeoutMs) {
    if (pred()) return true;
    await delay(5);
  }
  return pred();
}

function encodeAggregate3Output(results) {
  const tuples = results.map(({ success, returnData }) => padBool(success) + padUint256(64n) + encodeDynamicBytes(returnData));
  const heads = [];
  let rel = BigInt(tuples.length) * 32n;
  for (const t of tuples) {
    heads.push(padUint256(rel));
    rel += BigInt(t.length / 2);
  }
  return `0x${padUint256(32n)}${padUint256(BigInt(tuples.length))}${heads.join("")}${tuples.join("")}`;
}

/**
 * The read-only scan plane: one PegKeeperV2 pool that is SIMULATED_READY (same fixture as wave58_evm_live_signer, kept
 * in step with PR #731: bound to chain 1, its head carries a hash, every scan batch is attested in-batch).
 */
function pegKeeperScanRpc(blockTs) {
  const url = "https://eth.example.invalid/v2/SCAN_SECRET_TOKEN";
  // W69 keepers trust: `fixture` is this scan node, for signerSeesScan (the signer hosts are on ITS chain)
  const fetchImpl = attestingFetch(async (_url, init) => {
    const body = JSON.parse(init.body);
    const ok = (result) => ({ status: 200, text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, result }) });
    if (body.method === "eth_chainId") return ok("0x1");
    if (body.method === "eth_getBlockByNumber") return ok({ number: "0x1400100", hash: `0x${"ab".repeat(32)}`, timestamp: `0x${blockTs.toString(16)}`, baseFeePerGas: `0x${(8n * GWEI).toString(16)}`, gasLimit: "0x1c9c380" });
    if (body.method === "eth_estimateGas") return ok(`0x${(200_000n).toString(16)}`);
    if (body.method === "eth_call") {
      const tx = body.params[0];
      const to = String(tx.to).toLowerCase();
      if (to === CHAINLINK_ETH_USD_MAINNET) {
        if (tx.data === "0x313ce567") return ok(`0x${padUint256(8n)}`);
        return ok(`0x${padUint256(77n)}${padUint256(3_000_00000000n)}${padUint256(blockTs - 60n)}${padUint256(blockTs - 60n)}${padUint256(77n)}`);
      }
      if (to === MULTICALL3_ADDRESS.toLowerCase()) {
        return ok(encodeAggregate3Output([
          { success: true, returnData: `0x${padUint256(50n * WAD)}` },
          { success: true, returnData: `0x${padUint256(blockTs - 1200n)}` },
          { success: true, returnData: `0x${padUint256(900n)}` },
          { success: true, returnData: `0x${padUint256(100_000n * WAD)}` },
        ]));
      }
      return ok(`0x${padUint256(50n * WAD)}`);
    }
    throw new Error(`unexpected ${body.method}`);
  });
  return Object.assign(makeEvmRpc(url, { expectedChainId: 1, fetchImpl }), { fixture: { fetchImpl, url } }); // chain 1, as keeper_runner builds its clients
}

/**
 * Wraps the mock's fetch so the FIRST live eth_estimateGas (the old process's cycle) is held until `release()`: the
 * window in which Gemini's repro closed the session. Later calls (the replacement's) answer at once.
 */
function holdFirstEstimate(mock) {
  const started = deferred();
  const gate = deferred();
  let held = false;
  const fetchImpl = async (url, init) => {
    const body = JSON.parse(init.body);
    if (!held && body.method === "eth_estimateGas" && new URL(url).host === "rpc.live.invalid") {
      held = true;
      started.resolve();
      await gate.promise;
    }
    return mock.fetchImpl(url, init);
  };
  return { fetchImpl, started: started.promise, release: () => gate.resolve() };
}

/** true once `p` settles, false after `ms` (a fixture that never reaches the held call fails instead of hanging). */
async function settlesWithin(p, ms) {
  let timer = null;
  try {
    return await Promise.race([p.then(() => true), new Promise((r) => { timer = setTimeout(() => r(false), ms); })]);
  } finally {
    clearTimeout(timer);
  }
}

/** Raw bundle transactions this signer sent at `nonce` (distinct hashes; each relay x target block repeats a tx). */
function distinctTxsAtNonce(mock, nonce) {
  const seen = new Set();
  for (const raw of mock.bundleTxs()) {
    const p = S.parseSignedEip1559(raw);
    if (p.tx.nonce === BigInt(nonce) && p.from === mock.signer.address) seen.add(p.hash);
  }
  return seen;
}

function signalListeners() {
  return process.listenerCount("SIGTERM") + process.listenerCount("SIGINT");
}

test("createCoalescedLoop.idle(): resolves after the in-flight run (and its queued follow-up), at once when idle", async () => {
  const gate = deferred();
  let runs = 0;
  const loop = createCoalescedLoop(async () => {
    runs += 1;
    if (runs === 1) await gate.promise;
  });
  await loop.idle(); // idle: resolves at once
  void loop.trigger();
  void loop.trigger(); // queued follow-up
  let idle = false;
  const p = loop.idle().then(() => {
    idle = true;
  });
  await delay(20);
  assert.equal(idle, false, "idle() waits for the in-flight run");
  gate.resolve();
  await p;
  assert.equal(runs, 2, "the queued follow-up ran before idle() resolved");
  assert.equal(loop.isRunning(), false);
  const t = await PT.drainInFlight(() => new Promise(() => {}), { timeoutMs: 30 });
  assert.deepEqual(t, { drained: false }, "a hung cycle times the drain out");
  assert.deepEqual(await PT.drainInFlight(() => Promise.reject(new Error("x")), { timeoutMs: 30 }), { drained: true }, "a failed cycle is over");
});

test("keeper_runner armed SIGTERM mid-cycle: the lock is held until the cycle finishes; a replacement cannot sign nonce 0 concurrently (Gemini EVM repro)", async () => {
  const dir = tempDir("w68-r6-keeper-drain-");
  const blockTs = 1_700_050_000n;
  // PR #731 review r6 P1-1: the signer's head is the scan's (0x1400100): a plan priced past signer head + 1 is refused
  const mock = createMockEvm({ headNumber: 0x1400100n, baseFeeWei: 8n * GWEI, onCall: ({ to }) => (to === POOL ? { result: `0x${word(50n * WAD)}` } : null), now: () => Number(blockTs) * 1000 });
  mock.state.headHash = `0x${"ab".repeat(32)}`; // W68 scan price trust (#774): the signer hosts and the scan are on ONE chain (same base fee, same state)
  const hold = holdFirstEstimate(mock);
  const scanRpc = pegKeeperScanRpc(blockTs);
  const signerFetch = signerSeesScan(hold.fetchImpl, scanRpc.fixture);
  const stateDir = path.join(dir, "state", "keepers_evm");
  const lockDir = path.join(dir, "locks");
  const keyFile = writeKeyFile(dir);
  // #776: a PegKeeper row needs its LP token and must be listed in the crvUSD monetary policy (mock-answered)
  const pools = JSON.stringify([pegKeeperRow(POOL, { id: "crvusd-usdc" })]);
  // PR #731 review r5: an armed chain reads its signer head from two providers on distinct hosts (main()'s preflight)
  const env = armedEnv("KEEPER", { keyFile, extra: { KEEPER_STATE_DIR: stateDir, KEEPER_LIVE_RPC_URLS_1: `${RPC_URL},${RPC_URL_B}`, KEEPER_PEGKEEPER_POOLS_JSON: pools, KEEPER_ENABLE_SKY: "0", KEEPER_ENABLE_AVANTIS: "0" } });
  const lines = [];
  const baseSignals = signalListeners();
  let replacement = null;
  let replacementError = null;
  let run = null;
  try {
    run = runKeeperMain(["--poll-ms", "60000"], env, {
      ethRpc: scanRpc,
      now: () => Number(blockTs) * 1000,
      stdout: { write: (s) => lines.push(s) },
      stderr: { write: () => {} },
      live: { fetchImpl: signerFetch, lockDir, haltFiles: [path.join(dir, "GLOBAL_HALT")] },
    });
    assert.equal(await settlesWithin(hold.started, 60_000), true, "the armed cycle reached eth_estimateGas"); // between its scan and its sign (waits only on failure: 10 s flaked twice on a cold shared runner, FAILED run 47766215879 / 47767864071)
    const lockFile = S.signerLockPath(1, mock.signer.address, lockDir);
    assert.equal(fs.existsSync(lockFile), true, "the running process holds the signer lock");
    process.emit("SIGTERM");
    assert.equal(signalListeners(), baseSignals, "SIGTERM removed the handlers synchronously (a second signal hard-kills)");
    const lockHeldAfterSigterm = fs.existsSync(lockFile);
    // The replacement process starts now (same key, same lock dir, same state dir). It is another pid: its acquire is
    // modelled with a foreign pid that is alive (in-process the lock is re-entrant for our own pid); only if that
    // succeeds does it open its session (in this process) and execute.
    try {
      const probe = S.acquireSignerLock({ chainId: 1, address: mock.signer.address, dir: lockDir, pid: process.pid + 7_919, isAlive: () => true });
      if (!probe.ok) throw new Error(probe.reason);
      probe.release();
      const arming = S.resolveLiveArming(env, keeperLiveSpec({}));
      replacement = await S.openEvmLiveSession({ config: arming.config, env, stateDir, deps: { fetchImpl: mock.fetchImpl, lockDir, haltFiles: [] } });
      await replacement.executePlans([{ id: "pk-replacement", chainId: 1, kind: "EOA", to: POOL, data: E.encodePegKeeperUpdate({ beneficiary: mock.signer.address }), expectedProfitWei: 10n ** 16n }]);
    } catch (err) {
      replacementError = err;
    }
    hold.release();
    assert.equal(await run, 0);
    // (pre-fix, main() resolved at SIGTERM and the old cycle kept running in the background: wait for it either way)
    assert.ok(await waitFor(() => lines.some((l) => l.includes('"durationMs"'))), "the in-flight cycle finished (drained, not abandoned)");
    assert.equal(distinctTxsAtNonce(mock, 0).size, 1, "exactly one transaction was ever signed at nonce 0");
    assert.equal(lockHeldAfterSigterm, true, "SIGTERM mid-cycle must NOT release the signer lock before the cycle is done");
    assert.match(String(replacementError?.message ?? replacementError?.code ?? ""), /SIGNER_LOCK/, "the replacement is refused while the old cycle is in flight");
    assert.equal(fs.existsSync(lockFile), false, "the lock is released once the cycle is done");
  } finally {
    hold.release();
    replacement?.close();
    if (run) await run.catch(() => {});
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("keeper_runner SIGTERM with a hung cycle: the drain is bounded (exit code 4), the runner does not hang", async () => {
  const dir = tempDir("w68-r6-keeper-timeout-");
  const hang = deferred();
  const baseSignals = signalListeners();
  const errs = [];
  // PR #731: the runner refuses an injected client not bound to the chain it scans (at once, no read), so each chain
  // gets its own bound client; both hang on their first read.
  const hungRpc = (expectedChainId) => makeEvmRpc("https://eth.example.invalid/v2/HUNG", {
    expectedChainId,
    fetchImpl: async () => {
      await hang.promise;
      throw new Error("released");
    },
  });
  let run = null;
  try {
    run = runKeeperMain(["--poll-ms", "60000", "--state-dir", dir], { KEEPER_LIVE_ARMED: "0" }, {
      ethRpc: hungRpc(1),
      baseRpc: hungRpc(8453),
      stdout: { write: () => {} },
      stderr: { write: (s) => errs.push(s) },
      shutdownDrainTimeoutMs: 60,
    });
    await delay(30); // the first cycle is now awaiting the hung RPC
    const t0 = Date.now();
    process.emit("SIGTERM");
    assert.equal(signalListeners(), baseSignals);
    assert.equal(await run, PT.SHUTDOWN_DRAIN_TIMEOUT_EXIT_CODE);
    assert.ok(Date.now() - t0 < 1_000, "bounded by shutdownDrainTimeoutMs");
    assert.ok(errs.join("").includes("SHUTDOWN_DRAIN_TIMEOUT"));
  } finally {
    hang.resolve();
    if (run) await run.catch(() => {});
    await delay(20);
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("EVM pre-sign gate: a session closed while its pass awaits eth_estimateGas never signs (SIGNER_LOCK_NOT_HELD); the replacement owns nonce 0", async () => {
  const dir = tempDir("w68-r6-evm-gate-");
  const mock = createMockEvm({ onCall: ({ to }) => (to === POOL ? { result: `0x${word(50n * WAD)}` } : null) });
  const hold = holdFirstEstimate(mock);
  const keyFile = writeKeyFile(dir);
  const pools = JSON.stringify([pegKeeperRow(POOL)]); // #776: lpTokenAddress is required
  const env = armedEnv("KEEPER", { keyFile, extra: { KEEPER_PEGKEEPER_POOLS_JSON: pools } });
  const arming = S.resolveLiveArming(env, keeperLiveSpec({}));
  const stateDir = path.join(dir, "state");
  const lockDir = path.join(dir, "locks");
  const plan = (id) => ({ id, chainId: 1, kind: "EOA", to: POOL, data: E.encodePegKeeperUpdate({ beneficiary: mock.signer.address }), expectedProfitWei: 10n ** 16n });
  const live1 = await S.openEvmLiveSession({ config: arming.config, env, stateDir, deps: { fetchImpl: hold.fetchImpl, lockDir, haltFiles: [] } });
  let live2 = null;
  try {
    const p1 = live1.executePlans([plan("pk-old")]);
    assert.equal(await settlesWithin(hold.started, 60_000), true, "the pass reached eth_estimateGas");
    live1.close(); // Gemini: close during the in-flight eth_estimateGas
    live2 = await S.openEvmLiveSession({ config: arming.config, env, stateDir, deps: { fetchImpl: mock.fetchImpl, lockDir, haltFiles: [] } });
    const r2 = (await live2.executePlans([plan("pk-new")])).results[0];
    assert.equal(r2.outcome, "BROADCAST", JSON.stringify(r2));
    assert.equal(r2.nonce, 0);
    hold.release();
    const r1 = (await p1).results[0];
    assert.equal(r1.outcome, "SIGNER_LOCK_NOT_HELD", JSON.stringify(r1));
    assert.equal(distinctTxsAtNonce(mock, 0).size, 1, "only the replacement signed nonce 0");
    assert.equal(live2.journal(1).record().hash, r2.txHash, "the replacement's pending journal is intact");
  } finally {
    hold.release();
    live1.close();
    live2?.close();
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("acquireSignerLock.held(): true while held; false after release or once another pid owns the file", () => {
  const dir = tempDir("w68-r6-lock-held-");
  try {
    const addr = "0x1111111111111111111111111111111111111111";
    const l = S.acquireSignerLock({ chainId: 1, address: addr, dir });
    assert.equal(l.ok, true);
    assert.equal(l.held(), true);
    const file = S.signerLockPath(1, addr, dir);
    fs.writeFileSync(file, JSON.stringify({ pid: process.pid + 1 }));
    assert.equal(l.held(), false, "the file names another holder");
    fs.writeFileSync(file, JSON.stringify({ pid: process.pid }));
    assert.equal(l.held(), true);
    l.release();
    assert.equal(l.held(), false, "released");
    assert.equal(S.acquireSignerLock({ chainId: 1, address: addr, dir, isAlive: () => true, pid: process.pid + 2 }).ok, true, "released => free");
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
