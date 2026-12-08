// W68 PR #769 round 6 (Gemini P1, finding 2, sol_jito_bot): startSolPushLoop's stop() ran onStop() -> runtime.release()
// (the signer lock) synchronously on SIGTERM while a live cycle could still be between simulate and sendBundle; a
// replacement process could then take the lock and send a second bundle for the same intentKey. The executor only
// checked `signerLock.ok` at construction.
//
// Fix, step 1: stop() stops new work synchronously, awaits the ONE in-flight cycle (bounded by
// SHUTDOWN_DRAIN_TIMEOUT_MS) and only then runs onStop (release). Step 2: acquireSolSignerLock exposes held() and
// submit() refuses SIGNER_LOCK_NOT_HELD right before the durable SIGNED_PRE_SEND write.
//
// Offline: an injected fake runtime for the runner tests, test/helpers/fake_solana_network.mjs for the executor test
// (unknown URLs throw); nothing can broadcast.
import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import * as S from "../../sol_live_tx_signer.mjs";
import * as B from "../../jito_bundle_broadcaster.mjs";
import * as X from "../../sol_live_executor.mjs";
import * as PT from "../../../keepers_evm/push_trigger.mjs";
import { main as solMain } from "../../sol_jito_runner.mjs";
import { FAKE_BLOCK_ENGINE_URL, FAKE_FALLBACK_RPC_URL, FAKE_RPC_URL, createFakeSolanaNetwork, lookupTableData, pubkeyFor, seedFor } from "../helpers/fake_solana_network.mjs";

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
const signalListeners = () => process.listenerCount("SIGTERM") + process.listenerCount("SIGINT");

/** Fake armed runtime: cycle 1 answers at once; cycle 2 (a "bundle between simulate and send") waits for `hold`. */
function heldLive(hold) {
  const live = {
    events: [],
    cycles: 0,
    released: 0,
    async runCycle() {
      live.cycles += 1;
      if (live.cycles >= 2) {
        live.events.push("cycle-start");
        await hold.promise;
        live.events.push("cycle-end");
      }
      return { candidates: 0, submitted: 0, results: [], reconciled: { checked: 0 } };
    },
    statusFields: () => ({ mode: "LIVE_ARMED_ATOMIC", liveArmed: true, liveBroadcastCapable: true, broadcastsAttempted: 0, live: { fake: true } }),
    release() {
      live.released += 1;
      live.events.push("release");
    },
    start() {
      return live;
    },
  };
  return live;
}

function okFetch() {
  const results = {
    getSlot: 310_000_102,
    getBlockHeight: 289_500_044,
    getLatestBlockhash: { context: { slot: 310_000_102 }, value: { blockhash: "SlowBlockhash11111111111111111111111111111111", lastValidBlockHeight: 289_500_194 } },
    getRecentPrioritizationFees: [{ slot: 310_000_101, prioritizationFee: 25_000 }],
  };
  return async (_url, init) => {
    const body = JSON.parse(init.body);
    if (!(body.method in results)) throw new Error(`unexpected RPC ${body.method}`);
    return { ok: true, status: 200, headers: { get: () => null }, json: async () => ({ jsonrpc: "2.0", id: body.id, result: results[body.method] }) };
  };
}

async function startArmed({ hold, extraDeps = {} }) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w68-r6-sol-drain-"));
  const live = heldLive(hold);
  const env = {
    SOL_JITO_LIVE_ARMED: "1",
    APEX_SOL_PRIVATE_KEY: "never-read-by-the-stub-runtime",
    SOL_RPC_PRIMARY_URL: "https://rpc.fake-solana.test/",
    SOL_RPC_FALLBACK_URL: "https://rpc-backup.fake-solana-b.test/",
  };
  const handle = await solMain(["--state-dir", dir, "--poll-ms", "250"], env, {
    createRuntime: async () => live,
    opportunityProducer: null,
    startSpeedStack: async () => ({ speedStack: null }),
    fetchImpl: okFetch(),
    stderr: () => {},
    ...extraDeps,
  });
  return { dir, live, handle };
}

test("sol_jito armed SIGTERM mid-cycle: the runtime (signer lock) is released only AFTER the in-flight cycle finishes", async () => {
  const hold = deferred();
  const baseSignals = signalListeners();
  const { dir, live, handle } = await startArmed({ hold });
  try {
    assert.equal(handle.ok, true, JSON.stringify(handle));
    assert.ok(await waitFor(() => live.events.includes("cycle-start")), "the poll started cycle 2");
    process.emit("SIGTERM");
    assert.equal(signalListeners(), baseSignals, "handlers removed synchronously");
    await delay(40);
    assert.equal(live.released, 0, "SIGTERM mid-cycle must NOT release the signer lock while the cycle is in flight");
    hold.resolve();
    assert.ok(await waitFor(() => live.released === 1, 1_000), "released once the cycle is done");
    assert.deepEqual(live.events, ["cycle-start", "cycle-end", "release"]);
    const cycles = live.cycles;
    await delay(600);
    assert.equal(live.cycles, cycles, "no cycle after shutdown");
  } finally {
    hold.resolve();
    await handle?.stop?.();
    process.exitCode = 0;
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("sol_jito armed SIGTERM with a hung cycle: bounded drain, the lock is NOT released, the exit hook gets code 4", async () => {
  const hold = deferred();
  const exits = [];
  const { dir, live, handle } = await startArmed({ hold, extraDeps: { shutdownDrainTimeoutMs: 60, exitOnDrainTimeout: (c) => exits.push(c) } });
  try {
    assert.ok(await waitFor(() => live.events.includes("cycle-start")));
    const t0 = Date.now();
    process.emit("SIGTERM");
    assert.ok(await waitFor(() => exits.length === 1, 1_000), "the drain timed out and asked to exit");
    assert.ok(Date.now() - t0 < 1_000);
    assert.deepEqual(exits, [PT.SHUTDOWN_DRAIN_TIMEOUT_EXIT_CODE]);
    assert.equal(live.released, 0, "a timed-out drain never releases the lock while JS can still sign");
  } finally {
    hold.resolve();
    await delay(20);
    process.exitCode = 0;
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

// ---------------------------------------------------------------------------------------------------------------------
// Executor-level (Gemini Sol repro): lock1.release() during a held simulateTransaction, ex2 takes the lock and sends the
// same intentKey; ex1 must refuse SIGNER_LOCK_NOT_HELD instead of sending a second bundle.
// ---------------------------------------------------------------------------------------------------------------------
const SIGNER = S.solanaSignerFromSeed(seedFor("sol-operator"));
const PAYER = SIGNER.publicKey;
const WSOL_ATA = S.getAssociatedTokenAddress({ owner: PAYER, mint: S.WSOL_MINT });
const TIP = S.JITO_TIP_ACCOUNTS[3];
const ALT_PROGRAM = "AddressLookupTab1e1111111111111111111111111";
const ALT_KEY = pubkeyFor("alt-1");
const ALT_TABLE = { key: ALT_KEY, addresses: [pubkeyFor("whirlpool"), pubkeyFor("vault-a"), pubkeyFor("vault-b"), pubkeyFor("tick-0"), pubkeyFor("oracle"), pubkeyFor("unused-entry")] };

function tokenData(amount) {
  const buf = Buffer.alloc(165);
  S.decodePubkey(S.WSOL_MINT).copy(buf, 0);
  S.decodePubkey(PAYER).copy(buf, 32);
  buf.writeBigUInt64LE(amount, 64);
  buf[108] = 1;
  return buf;
}

function orcaSwapIx(payer = PAYER) {
  return {
    programId: S.ORCA_WHIRLPOOL_PROGRAM_ID,
    accounts: [
      { pubkey: S.SPL_TOKEN_PROGRAM_ID, isSigner: false, isWritable: false },
      { pubkey: payer, isSigner: true, isWritable: false },
      { pubkey: pubkeyFor("whirlpool"), isSigner: false, isWritable: true },
      { pubkey: WSOL_ATA, isSigner: false, isWritable: true },
      { pubkey: pubkeyFor("vault-a"), isSigner: false, isWritable: true },
      { pubkey: pubkeyFor("lst-ata"), isSigner: false, isWritable: true },
      { pubkey: pubkeyFor("vault-b"), isSigner: false, isWritable: true },
      { pubkey: pubkeyFor("tick-0"), isSigner: false, isWritable: true },
      { pubkey: pubkeyFor("oracle"), isSigner: false, isWritable: false },
    ],
    data: Buffer.concat([S.anchorDiscriminator("swap"), Buffer.alloc(34, 7)]).toString("base64"),
  };
}

function flashArbInstructions({ payer = PAYER, tipAccount = TIP } = {}) {
  return S.composeFlashArbInstructions({
    payer,
    computeUnitLimit: 600_000n,
    computeUnitPriceMicroLamports: 25_000n,
    flashProvider: "klend",
    borrowLamports: 200_000_000_000n,
    klend: {
      lendingMarket: X.KAMINO_MAIN_MARKET,
      lendingMarketAuthority: pubkeyFor("klend-lma"),
      reserve: pubkeyFor("klend-wsol-reserve"),
      reserveLiquidityMint: S.WSOL_MINT,
      reserveLiquiditySupply: pubkeyFor("klend-wsol-supply"),
      userLiquidity: WSOL_ATA,
      reserveLiquidityFeeReceiver: pubkeyFor("klend-wsol-fee"),
    },
    setupInstructions: [],
    middleInstructions: [orcaSwapIx(payer)],
    tip: { account: tipAccount, lamports: 25_000n },
  });
}

function arbSubmission(intentKey) {
  return {
    intentKey,
    layout: "flash_arb",
    simAddresses: X.writableAccountsOf(flashArbInstructions()),
    requiredLamports: 30_000n,
    guard: X.flashArbNetBalanceGuard({ payer: PAYER, wsolAta: WSOL_ATA, minProfitLamports: 50_000n }),
    buildInstructions: async ({ payer, tipAccount }) => ({
      instructions: flashArbInstructions({ payer, tipAccount }),
      addressLookupTables: [ALT_TABLE],
      expectedTip: { account: tipAccount, lamports: 25_000n },
    }),
  };
}

function fakeMainnet() {
  const net = createFakeSolanaNetwork({
    simulate: (ctx) => {
      const post = new Map(ctx.pre);
      const payer = ctx.pre.get(PAYER);
      const tip = ctx.tx.message.compiledInstructions.at(-1).data.readBigUInt64LE(4);
      post.set(PAYER, { ...payer, lamports: payer.lamports - tip - 20_000n });
      post.set(WSOL_ATA, { lamports: 2_039_280n, owner: S.SPL_TOKEN_PROGRAM_ID, data: tokenData(tip + 1_000_000n) });
      return { post, unitsConsumed: 310_000 };
    },
  });
  net.setAccount(PAYER, { lamports: 5_000_000_000n });
  net.setAccount(ALT_KEY, { lamports: 1n, owner: ALT_PROGRAM, data: lookupTableData(ALT_TABLE.addresses) });
  return net;
}

/** The FIRST simulateTransaction (ex1's) is held until release(); later ones answer at once. */
function holdFirstSimulate(net) {
  const started = deferred();
  const gate = deferred();
  let held = false;
  const fetchImpl = async (url, init) => {
    const body = typeof init?.body === "string" ? JSON.parse(init.body) : null;
    if (!held && body?.method === "simulateTransaction") {
      held = true;
      started.resolve();
      await gate.promise;
    }
    return net.fetch(url, init);
  };
  return { fetchImpl, started: started.promise, release: () => gate.resolve() };
}

async function makeExecutor({ fetchImpl, journalDir, lockDir }) {
  const rpc = B.createLiveSolanaRpcClient({ rpcUrls: [FAKE_RPC_URL, FAKE_FALLBACK_RPC_URL], fetchImpl });
  const blockEngine = B.createJitoBlockEngineClient({ urls: [FAKE_BLOCK_ENGINE_URL], fetchImpl });
  const gas = B.createSolGasTelemetry({ rpc, pubkey: SIGNER.publicKey });
  const cache = (await import("../../blockhash_leader_cache.mjs")).createBlockhashLeaderCache({ rpc, env: { SOL_JITO_LIVE_ARMED: "0" }, commitment: "confirmed" });
  const lock = B.acquireSolSignerLock({ pubkey: SIGNER.publicKey, dir: lockDir });
  assert.equal(lock.ok, true, lock.reason);
  const journal = B.createPreSendJournal({ dir: journalDir });
  const executor = B.createLiveBundleExecutor({ armed: true, signer: SIGNER, signerLock: lock, rpc, blockEngine, journal, haltPaths: [], gas, blockhashSource: cache, minBlockHeightMargin: 20n, pickTipAccount: () => TIP });
  return { executor, lock, journal };
}

test("Sol pre-sign gate: lock released during a held simulateTransaction -> ex1 refuses SIGNER_LOCK_NOT_HELD; only the replacement sends the intent (Gemini Sol repro)", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "w68-r6-sol-gate-"));
  const journalDir = path.join(root, "journal");
  const lockDir = path.join(root, "locks");
  const net = fakeMainnet();
  const hold = holdFirstSimulate(net);
  let ex1 = null;
  let ex2 = null;
  try {
    ex1 = await makeExecutor({ fetchImpl: hold.fetchImpl, journalDir, lockDir });
    const p1 = ex1.executor.submit(arbSubmission("intent-shutdown-race"));
    await hold.started;
    ex1.lock.release(); // shutdown released the lock mid-submit
    // the replacement starts a moment later on a newer blockhash: different bytes, a second signature for the same intent
    net.state.blockhash = S.base58Encode(Buffer.alloc(32, 9));
    ex2 = await makeExecutor({ fetchImpl: net.fetch, journalDir, lockDir });
    const r2 = await ex2.executor.submit(arbSubmission("intent-shutdown-race"));
    assert.equal(r2.status, "SENT", JSON.stringify(r2));
    hold.release();
    const r1 = await p1;
    assert.equal(r1.ok, false, JSON.stringify(r1));
    assert.equal(r1.reason, "SIGNER_LOCK_NOT_HELD");
    assert.equal(net.calls.sentBundles.length, 1, "exactly one bundle for the intent");
    assert.equal(ex1.journal.get(r1.txSignature ?? "none"), null, "ex1 never journaled SIGNED_PRE_SEND");
  } finally {
    hold.release();
    ex1?.lock.release();
    ex2?.lock.release();
    fs.rmSync(root, { recursive: true, force: true });
  }
});

test("acquireSolSignerLock.held(): true while held; false after release or when the file names another pid", () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w68-r6-sol-lock-"));
  try {
    const l = B.acquireSolSignerLock({ pubkey: SIGNER.publicKey, dir });
    assert.equal(l.ok, true);
    assert.equal(l.held(), true);
    const file = B.signerLockPath(SIGNER.publicKey, dir);
    fs.writeFileSync(file, JSON.stringify({ pid: process.pid + 1 }));
    assert.equal(l.held(), false);
    fs.writeFileSync(file, JSON.stringify({ pid: process.pid }));
    assert.equal(l.held(), true);
    l.release();
    assert.equal(l.held(), false);
    assert.equal(B.acquireSolSignerLock({ pubkey: "not-a-pubkey", dir }).held(), false);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
