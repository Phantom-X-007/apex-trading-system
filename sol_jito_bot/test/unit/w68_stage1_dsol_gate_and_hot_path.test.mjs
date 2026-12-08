/**
 * W68 Stage 1 deep pass (Lane B) — regression tests for the fixes of this pass. Offline fixtures only: no key, no network.
 *   1. Hard Line 5: the LST scanner (the executable gate of the armed opportunity-file path) refuses Drift's dSOL by canonical
 *      symbol and by mint, so a dSOL candidate never reaches the executor, the signer or `sendBundle`. The LST / venue /
 *      lending-protocol allowlists are own-key lookups, so `constructor` or `__proto__` is never a "verified" identity.
 *   2. Hot path: a healthy scan no longer fsyncs `breaker_state.json` before pricing (every fail-closed trip still persists).
 *   3. Hot path: the blockhash cache reads the blockhash and the block height in ONE round trip (same fail-closed reads).
 *   4. Deployability: every environment variable the folder reads is documented in `env.example` or the README.
 */

import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import * as S from "../../sol_live_tx_signer.mjs";
import * as B from "../../jito_bundle_broadcaster.mjs";
import * as X from "../../sol_live_executor.mjs";
import { createBlockhashLeaderCache } from "../../blockhash_leader_cache.mjs";
import { createSolanaReadOnlyRpcClient, createSolanaSafetyBreaker } from "../../sol_rpc_safety.mjs";
import {
  DRIFT_DSOL_MINT,
  SAMPLE_LST_CLMM_OPPORTUNITIES,
  SUPPORTED_LSTS,
  evaluateLstClmmArb,
  isDriftStakedSol,
  scanLstClmmOpportunities,
} from "../../lst_clmm_scanner.mjs";
import { SAMPLE_LENDING_OBLIGATIONS, evaluateLendingLiquidation } from "../../lending_liq_scanner.mjs";
import { isDriftLst } from "../../live_pool_snapshot_writer.mjs";
import { loadRunnerConfig, runScanOnce } from "../../sol_jito_runner.mjs";
import { FAKE_FALLBACK_RPC_URL, FAKE_RPC_URL, createFakeSolanaNetwork, pubkeyFor, seedFor } from "../helpers/fake_solana_network.mjs";

const SCAN_CFG = Object.freeze({
  solPriceUsdMicros: 150_000_000n,
  microLamportsPerCu: 20_000n,
  tipFloorP50Lamports: 15_000n,
  tipFloorP75Lamports: 60_000n,
  tipFloorP95Lamports: 250_000n,
});
const DSOL_SAMPLE = SAMPLE_LST_CLMM_OPPORTUNITIES.find((o) => o.lstSymbol === "dSOL");
const JITOSOL_SAMPLE = SAMPLE_LST_CLMM_OPPORTUNITIES.find((o) => o.lstSymbol === "JitoSOL");

function tmp(t, prefix) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), prefix));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return dir;
}

// =============================================================================
// 1. Hard Line 5 — dSOL never passes the scanner gate
// =============================================================================

test("Hard Line 5: the LST scanner refuses Drift's dSOL as BLOCKED_PROTOCOL_DRIFT (it was an allow-listed, executable LST)", () => {
  assert.ok(DSOL_SAMPLE, "the built-in sample still carries the dSOL discount arb that used to be executable");
  const res = evaluateLstClmmArb(DSOL_SAMPLE, SCAN_CFG);
  assert.equal(res.executable, false);
  assert.equal(res.blocked, true);
  assert.equal(res.reason, "BLOCKED_PROTOCOL_DRIFT");
  assert.equal(res.blockedField, "lstSymbol");
  assert.equal(res.netProfitLamports, 0n);

  // The same economics on an allowed LST stay executable: only the identity is refused. The sample's own id names dSOL
  // ("dsol-orca-discount-005"), and an id that names dSOL is refused too, so the control carries a neutral id.
  assert.equal(evaluateLstClmmArb({ ...DSOL_SAMPLE, lstSymbol: "JitoSOL" }, SCAN_CFG).reason, "BLOCKED_PROTOCOL_DRIFT");
  const allowed = evaluateLstClmmArb({ ...DSOL_SAMPLE, opportunityId: "same-economics-on-jitosol", lstSymbol: "JitoSOL" }, SCAN_CFG);
  assert.equal(allowed.executable, true);
  assert.equal(allowed.lstMint, SUPPORTED_LSTS.JitoSOL.mint);

  const scan = scanLstClmmOpportunities(SAMPLE_LST_CLMM_OPPORTUNITIES, SCAN_CFG);
  assert.equal(scan.scannedCount, 5);
  assert.equal(scan.executableCount, 3);
  assert.equal(scan.blockedDriftCount, 1);
  assert.ok(scan.results.filter((r) => r.executable).every((r) => !isDriftStakedSol(r.lstSymbol) && r.lstMint !== DRIFT_DSOL_MINT));
});

test("Hard Line 5: whitespace / case variants of dSOL and a dSOL mint under another symbol are refused, never executable", () => {
  for (const lstSymbol of ["dSOL", " dSOL ", "dsol", "DSOL", "DsOl", "\tdSOL\n", DRIFT_DSOL_MINT, ` ${DRIFT_DSOL_MINT} `]) {
    const res = evaluateLstClmmArb({ ...DSOL_SAMPLE, lstSymbol }, SCAN_CFG);
    assert.equal(res.executable, false, JSON.stringify(lstSymbol));
    assert.equal(res.reason, "BLOCKED_PROTOCOL_DRIFT", JSON.stringify(lstSymbol));
    assert.equal(res.blocked, true);
  }
  // A candidate that names an allowed symbol but carries the dSOL mint (or names it in any mint field) is refused as well.
  for (const field of ["lstMint", "mint", "inputMint", "outputMint"]) {
    for (const value of [DRIFT_DSOL_MINT, ` ${DRIFT_DSOL_MINT}`, "dSOL"]) {
      const res = evaluateLstClmmArb({ ...JITOSOL_SAMPLE, [field]: value }, SCAN_CFG);
      assert.equal(res.reason, "BLOCKED_PROTOCOL_DRIFT", `${field}=${JSON.stringify(value)}`);
      assert.equal(res.blockedField, field);
      assert.equal(res.executable, false);
    }
  }
  // The canonical predicate agrees with the snapshot writer's (one definition of "dSOL" across the folder).
  assert.equal(DRIFT_DSOL_MINT, SUPPORTED_LSTS.dSOL.mint);
  for (const v of ["dSOL", " dsol ", "DSOL", DRIFT_DSOL_MINT, "JitoSOL", "mSOL", "", null, undefined, 7, "dsolx", "xdsol"]) {
    assert.equal(isDriftStakedSol(v), isDriftLst(v), JSON.stringify(v));
  }
  assert.equal(isDriftStakedSol("JitoSOL"), false);
  assert.equal(evaluateLstClmmArb(JITOSOL_SAMPLE, SCAN_CFG).executable, true, "allowed LSTs are untouched");
});

test("scanner allowlists are own-key lookups: Object.prototype names never pass as a verified LST, venue or lending protocol", () => {
  const obligation = SAMPLE_LENDING_OBLIGATIONS.find((o) => evaluateLendingLiquidation(o, SCAN_CFG).executable);
  assert.ok(obligation, "an executable lending sample exists as the control");
  for (const name of ["constructor", "toString", "valueOf", "hasOwnProperty", "isPrototypeOf", "__proto__"]) {
    const bySymbol = evaluateLstClmmArb({ ...JITOSOL_SAMPLE, lstSymbol: name }, SCAN_CFG);
    assert.equal(bySymbol.executable, false, `lstSymbol=${name}`);
    assert.equal(bySymbol.reason, "UNSUPPORTED_LST");
    const byVenue = evaluateLstClmmArb({ ...JITOSOL_SAMPLE, dexVenue: name }, SCAN_CFG);
    assert.equal(byVenue.executable, false, `dexVenue=${name}`);
    assert.equal(byVenue.reason, "UNVERIFIED_CLMM_VENUE");
    const byProtocol = evaluateLendingLiquidation({ ...obligation, protocol: name }, SCAN_CFG);
    assert.equal(byProtocol.executable, false, `protocol=${name}`);
    assert.equal(byProtocol.reason, "UNVERIFIED_LENDING_PROTOCOL");
    for (const field of ["flashProvider", "swapVenue"]) {
      assert.equal(evaluateLendingLiquidation({ ...obligation, [field]: name }, SCAN_CFG).executable, false, `${field}=${name}`);
    }
  }
  const scan = scanLstClmmOpportunities([{ ...JITOSOL_SAMPLE, opportunityId: "proto-lst", lstSymbol: "constructor" }, { ...JITOSOL_SAMPLE, opportunityId: "proto-venue", dexVenue: "__proto__" }], SCAN_CFG);
  assert.equal(scan.executableCount, 0);
});

// --- armed end-to-end fixtures (the same fake mainnet the Wave 58 signer suite uses) ---

const SIGNER = S.solanaSignerFromSeed(seedFor("sol-operator"));
const PAYER = SIGNER.publicKey;
const WSOL_ATA = S.getAssociatedTokenAddress({ owner: PAYER, mint: S.WSOL_MINT });

function wsolTokenData(amount) {
  const buf = Buffer.alloc(165);
  S.decodePubkey(S.WSOL_MINT).copy(buf, 0);
  S.decodePubkey(PAYER).copy(buf, 32);
  buf.writeBigUInt64LE(amount, 64);
  buf[108] = 1;
  return buf;
}

function fakeMainnet() {
  const net = createFakeSolanaNetwork({
    simulate: (ctx) => {
      const post = new Map(ctx.pre);
      const payer = ctx.pre.get(PAYER);
      const tip = ctx.tx.message.compiledInstructions.at(-1).data.readBigUInt64LE(4);
      post.set(PAYER, { ...payer, lamports: payer.lamports - tip - 20_000n });
      post.set(WSOL_ATA, { lamports: 2_039_280n, owner: S.SPL_TOKEN_PROGRAM_ID, data: wsolTokenData(tip + 1_000_000n) });
      return { post, unitsConsumed: 310_000 };
    },
  });
  net.setAccount(PAYER, { lamports: 5_000_000_000n });
  return net;
}

function armedEnv() {
  return {
    SOL_JITO_LIVE_ARMED: "1",
    APEX_SOL_PRIVATE_KEY: JSON.stringify([...seedFor("sol-operator"), ...SIGNER.publicKeyBytes]),
    SOL_RPC_PRIMARY_URL: FAKE_RPC_URL,
    SOL_RPC_FALLBACK_URL: FAKE_FALLBACK_RPC_URL,
    SOL_JITO_BLOCK_ENGINE_REGIONS: "frankfurt",
    SOL_JITO_KLEND_FLASH_FEE_BPS: "0",
  };
}

/** A sample opportunity with a resolved upstream `execution` block (one Orca exact-in swap floored above the profit floor). */
function withExecution(sample) {
  const borrow = BigInt(sample.borrowSolLamports);
  const args = Buffer.alloc(34);
  args.writeBigUInt64LE(borrow, 0);
  args.writeBigUInt64LE(borrow + 1_000_000_000n, 8);
  args[32] = 1;
  args[33] = 1;
  const ro = (pubkey, isSigner = false) => ({ pubkey, isSigner, isWritable: false });
  const rw = (pubkey) => ({ pubkey, isSigner: false, isWritable: true });
  return {
    ...sample,
    execution: {
      flashProvider: "klend",
      borrowLamports: String(borrow),
      klend: {
        lendingMarket: X.KAMINO_MAIN_MARKET,
        lendingMarketAuthority: pubkeyFor("klend-lma"),
        reserve: pubkeyFor("klend-wsol-reserve"),
        reserveLiquidityMint: S.WSOL_MINT,
        reserveLiquiditySupply: pubkeyFor("klend-wsol-supply"),
        reserveLiquidityFeeReceiver: pubkeyFor("klend-wsol-fee"),
      },
      middleInstructions: [
        {
          programId: S.ORCA_WHIRLPOOL_PROGRAM_ID,
          accounts: [
            ro(S.SPL_TOKEN_PROGRAM_ID),
            ro(PAYER, true),
            rw(pubkeyFor("whirlpool")),
            rw(WSOL_ATA),
            rw(pubkeyFor("vault-a")),
            rw(WSOL_ATA),
            rw(pubkeyFor("vault-b")),
            rw(pubkeyFor("tick-0")),
            ro(pubkeyFor("oracle")),
          ],
          data: Buffer.concat([S.anchorDiscriminator("swap"), args]).toString("base64"),
        },
      ],
      addressLookupTableAddresses: [],
    },
  };
}

async function armedScan(t, lstOpportunities) {
  const dir = tmp(t, "w68-dsol-");
  const net = fakeMainnet();
  const cfg = loadRunnerConfig({ SOL_JITO_LIVE_ARMED: "0" }, { stateDir: dir });
  const runtime = await X.createSolLiveRuntime({ env: armedEnv(), cfg, fetchImpl: net.fetch, signerLockDir: tmp(t, "w68-dsol-lock-"), haltPaths: [] });
  t.after(() => runtime.release());
  const scannerEnv = B.deriveScannerEnv(armedEnv());
  const rpcClient = createSolanaReadOnlyRpcClient({ rpcUrls: [FAKE_RPC_URL, FAKE_FALLBACK_RPC_URL], env: scannerEnv, fetchImpl: net.fetch });
  const res = await runScanOnce({ env: scannerEnv, config: cfg, rpcClient, live: runtime, obligations: [], lstOpportunities });
  return { res, net };
}

test("Hard Line 5 (armed, offline): a dSOL candidate with a resolved execution block is never signed, simulated or sent", async (t) => {
  // Control: the identical execution block on an allowed LST goes out, so the refusal below is the dSOL identity and nothing else.
  const control = await armedScan(t, [withExecution(JITOSOL_SAMPLE)]);
  assert.equal(control.net.calls.sentBundles.length, 1, "control: the JitoSOL candidate is sent through the fake Block Engine");
  assert.equal(control.res.status.broadcastsAttempted, 1);

  for (const lstSymbol of ["dSOL", " dSOL ", "dsol"]) {
    const { res, net } = await armedScan(t, [withExecution({ ...DSOL_SAMPLE, lstSymbol })]);
    assert.equal(net.calls.sentBundles.length, 0, `no bundle for ${JSON.stringify(lstSymbol)}`);
    assert.equal(res.status.broadcastsAttempted, 0);
    assert.equal(net.rpcMethods().includes("simulateTransaction"), false, "refused before any simulation");
    assert.equal(res.liveCycle.submitted, 0);
    assert.equal(res.liveCycle.stopReason, "NO_CANDIDATES");
  }
});

// =============================================================================
// 2. Breaker: no fsync on a healthy scan, every trip still persisted and fail-closed
// =============================================================================

function breakerIn(t, opts = {}) {
  const dir = tmp(t, "w68-breaker-");
  const clock = { now: 1_800_000_000_000 };
  const statePath = path.join(dir, "breaker_state.json");
  const haltPath = path.join(dir, "HALT");
  const breaker = createSolanaSafetyBreaker({ statePath, haltPath, windowS: 60, maxRollingFailures: 3, maxConsecutiveFailures: 2, nowFn: () => clock.now, ...opts });
  return { breaker, clock, statePath, haltPath, read: () => fs.readFileSync(statePath, "utf8") };
}

test("breaker hot path: a healthy recordSuccess() does not rewrite breaker_state.json (it used to fsync + rename every scan)", (t) => {
  const { breaker, clock, statePath, read } = breakerIn(t);
  assert.equal(fs.existsSync(statePath), false);
  assert.equal(breaker.recordSuccess().ok, true);
  assert.equal(fs.existsSync(statePath), true, "the first success still creates the state file");
  const first = read();
  const renames = [];
  const realRename = fs.renameSync;
  fs.renameSync = (...args) => {
    renames.push(args[1]);
    return realRename(...args);
  };
  t.after(() => {
    fs.renameSync = realRename;
  });
  for (let i = 0; i < 25; i += 1) {
    clock.now += 1_000;
    const status = breaker.recordSuccess();
    assert.equal(status.ok, true);
    assert.equal(status.consecutiveFailures, 0);
    assert.equal(status.rollingFailures, 0);
  }
  assert.deepEqual(renames, [], "no atomic rewrite while nothing changes");
  assert.equal(read(), first, "the persisted state is byte-identical");
});

test("breaker stays fail-closed around the skipped write: reset, prune, rolling trip, revert burn, HALT and corrupt state", (t) => {
  // Reset: a success after a failure still persists consecutiveFailures = 0.
  let b = breakerIn(t);
  b.breaker.recordSuccess();
  assert.equal(b.breaker.recordFailure({ kind: "RPC", detail: "x" }).consecutiveFailures, 1);
  assert.equal(JSON.parse(b.read()).consecutiveFailures, 1);
  assert.equal(b.breaker.recordSuccess().ok, true);
  assert.equal(JSON.parse(b.read()).consecutiveFailures, 0, "the reset is persisted");
  // Prune: the old failure event is dropped from disk by a later success once it leaves the window.
  assert.equal(JSON.parse(b.read()).events.length, 1);
  b.clock.now += 61_000;
  assert.equal(b.breaker.recordSuccess().rollingFailures, 0);
  assert.equal(JSON.parse(b.read()).events.length, 0, "the stale event is pruned and persisted");

  // Rolling trip: successes in between never clear the rolling window, on the fast path either.
  b = breakerIn(t);
  for (let i = 0; i < 3; i += 1) {
    b.breaker.recordFailure({ kind: "RPC", detail: `f${i}` });
    b.clock.now += 1_000;
    b.breaker.recordSuccess();
  }
  for (let i = 0; i < 3; i += 1) {
    const status = b.breaker.recordSuccess();
    assert.equal(status.ok, false);
    assert.equal(status.reason, "MAX_ROLLING_FAILURES_TRIPPED");
  }

  // Revert burn: a success never clears the zero-revert-burn invariant breach.
  b = breakerIn(t);
  b.breaker.recordFailure({ kind: "BURN", detail: "tip burned", revertBurnLamports: 5_000n });
  for (let i = 0; i < 3; i += 1) {
    const status = b.breaker.recordSuccess();
    assert.equal(status.ok, false);
    assert.equal(status.reason, "NON_ZERO_REVERT_BURN_INVARIANT_BREACH");
    assert.equal(status.totalRevertBurnLamports, "5000");
  }

  // HALT: honoured by the fast path (the file is probed on every call).
  b = breakerIn(t);
  b.breaker.recordSuccess();
  fs.writeFileSync(b.haltPath, "");
  assert.equal(b.breaker.recordSuccess().reason, "HALT_FILE_PRESENT");
  assert.equal(b.breaker.check().reason, "HALT_FILE_PRESENT");
  fs.rmSync(b.haltPath);
  assert.equal(b.breaker.recordSuccess().ok, true);

  // Corrupt state: refused, and a success never papers over it.
  b = breakerIn(t);
  b.breaker.recordSuccess();
  fs.writeFileSync(b.statePath, "{ not json");
  assert.equal(b.breaker.recordSuccess().reason, "BREAKER_STATE_CORRUPT");
  assert.equal(b.read(), "{ not json");
  // A state file deleted by an operator reset is recreated by the next success.
  fs.rmSync(b.statePath);
  assert.equal(b.breaker.recordSuccess().ok, true);
  assert.equal(JSON.parse(b.read()).consecutiveFailures, 0);
});

// =============================================================================
// 3. Blockhash cache: blockhash + block height in one round trip
// =============================================================================

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

const BH = (n) => ({ blockhash: `Blockhash${n}`, lastValidBlockHeight: BigInt(1_000 + n) + 150n, contextSlot: BigInt(5_000 + n) });
const DISARMED = Object.freeze({ SOL_JITO_LIVE_ARMED: "0" });

test("blockhash cache: getLatestBlockhash and getBlockHeight are in flight together (they used to run one after the other)", async () => {
  const calls = [];
  const bh = deferred();
  const height = deferred();
  const rpc = {
    getLatestBlockhash: () => (calls.push("getLatestBlockhash"), bh.promise),
    getBlockHeight: () => (calls.push("getBlockHeight"), height.promise),
  };
  const cache = createBlockhashLeaderCache({ rpc, env: DISARMED, nowFn: () => 10_000 });
  const refresh = cache.refreshBlockhash();
  await Promise.resolve();
  assert.deepEqual(calls.sort(), ["getBlockHeight", "getLatestBlockhash"], "both requests are out before either answered");
  assert.equal(cache.getBlockhash().reason, "BLOCKHASH_UNAVAILABLE", "nothing is served until both answered");
  height.resolve(1_001n);
  await Promise.resolve();
  assert.equal(cache.getBlockhash().ok, false, "a height alone serves nothing");
  bh.resolve(BH(1));
  assert.deepEqual(await refresh, { ok: true });
  const got = cache.getBlockhash();
  assert.equal(got.ok, true);
  assert.equal(got.blockhash, "Blockhash1");
  assert.equal(got.currentBlockHeight, 1_001n);
  assert.equal(got.lastValidBlockHeight, 1_151n);
});

test("blockhash cache fails closed: either read failing fails the refresh and keeps the previous verified pair", async () => {
  let n = 0;
  let failHeight = false;
  let failBlockhash = false;
  const rpc = {
    async getLatestBlockhash() {
      if (failBlockhash) throw new Error("blockhash read failed");
      n += 1;
      return BH(n);
    },
    async getBlockHeight() {
      if (failHeight) throw new Error("height read failed");
      return BigInt(1_000 + n);
    },
  };
  const errors = [];
  const cache = createBlockhashLeaderCache({ rpc, env: DISARMED, nowFn: () => 10_000, onError: (e) => errors.push(e.kind) });
  // No height ever read: refused, never guessed.
  failHeight = true;
  assert.equal((await cache.refreshBlockhash()).ok, false);
  assert.equal(cache.getBlockhash().reason, "BLOCKHASH_UNAVAILABLE");
  failHeight = false;
  assert.deepEqual(await cache.refreshBlockhash(), { ok: true });
  const good = cache.getBlockhash();
  assert.equal(good.ok, true);
  for (const mode of ["height", "blockhash", "both"]) {
    failHeight = mode !== "blockhash";
    failBlockhash = mode !== "height";
    assert.equal((await cache.refreshBlockhash()).ok, false, mode);
    const kept = cache.getBlockhash();
    assert.equal(kept.blockhash, good.blockhash, `${mode}: the cached blockhash is untouched`);
    assert.equal(kept.currentBlockHeight, good.currentBlockHeight);
  }
  assert.equal(errors.length, 4);
  assert.equal(cache.snapshot().stats.errors, 4);
});

test("blockhash cache: a client that returns the height inline is asked for it separately at most once, and falls back if it stops", async () => {
  const calls = [];
  let inline = true;
  let n = 0;
  const rpc = {
    async getLatestBlockhash() {
      calls.push("getLatestBlockhash");
      n += 1;
      return inline ? { ...BH(n), blockHeight: BigInt(1_100 + n) } : BH(n);
    },
    async getBlockHeight() {
      calls.push("getBlockHeight");
      return BigInt(1_120 + n);
    },
  };
  const cache = createBlockhashLeaderCache({ rpc, env: DISARMED, nowFn: () => 10_000 });
  for (let i = 0; i < 4; i += 1) await cache.refreshBlockhash();
  assert.equal(calls.filter((c) => c === "getBlockHeight").length, 1, "only the first refresh probes the separate method");
  assert.equal(cache.getBlockhash().currentBlockHeight, 1_104n, "the inline height is the one used");
  inline = false;
  await cache.refreshBlockhash();
  assert.equal(calls.filter((c) => c === "getBlockHeight").length, 2, "the inline height vanished: read it in the same refresh");
  assert.equal(cache.getBlockhash().currentBlockHeight, 1_125n);
  // A client with no height source at all stays refused (BLOCK_HEIGHT_UNAVAILABLE), never guessed.
  const bare = createBlockhashLeaderCache({ rpc: { getLatestBlockhash: async () => BH(1) }, env: DISARMED, nowFn: () => 10_000 });
  assert.deepEqual(await bare.refreshBlockhash(), { ok: true });
  assert.equal(bare.getBlockhash().reason, "BLOCK_HEIGHT_UNAVAILABLE");
});

// =============================================================================
// 4. Deployability: no undocumented environment variable
// =============================================================================

test("every SOL_JITO_* / SOL_RPC_* / APEX_SOL_* / JITO_* variable the folder reads is documented (env.example or README)", () => {
  const botDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
  const sources = fs.readdirSync(botDir).filter((f) => f.endsWith(".mjs"));
  assert.ok(sources.includes("sol_jito_runner.mjs") && sources.length >= 20);
  const NAME = "((?:SOL_JITO|SOL_RPC|APEX_SOL|JITO)_[A-Z0-9_]+)";
  // env.X / env?.X / env["X"] and the (env, "X") helper form (parseOptionalBigIntEnv, envBig, envFlag ...).
  const reads = [
    new RegExp(String.raw`\benv\??\.${NAME}`, "g"),
    new RegExp(String.raw`\benv\[\s*["']${NAME}["']`, "g"),
    new RegExp(String.raw`\(\s*env,\s*["']${NAME}["']`, "g"),
  ];
  const read = new Set();
  for (const file of sources) {
    const text = fs.readFileSync(path.join(botDir, file), "utf8");
    for (const re of reads) for (const m of text.matchAll(re)) read.add(m[1]);
  }
  assert.ok(read.size > 20, "the scan found the folder's env reads");
  for (const expected of ["SOL_JITO_STATE_DIR", "SOL_JITO_DAILY_LOSS_LAMPORTS", "SOL_JITO_MAX_TIP_LAMPORTS", "SOL_RPC_PRIMARY_URL", "SOL_JITO_KLEND_FLASH_FEE_BPS"]) {
    assert.ok(read.has(expected), `scan sees ${expected}`);
  }
  const docs = fs.readFileSync(path.join(botDir, "env.example"), "utf8") + fs.readFileSync(path.join(botDir, "README_SOL_JITO.md"), "utf8");
  const documented = (name) => new RegExp(`(?<![A-Z0-9_])${name}(?![A-Z0-9])`).test(docs) || /^SOL_JITO_PRODUCER_(MAX_BORROW|BORROW_STEP)_LAMPORTS$/.test(name);
  const undocumented = [...read].filter((name) => !documented(name)).sort();
  assert.deepEqual(undocumented, [], "document these in env.example (preferred) or README_SOL_JITO.md");
  // The two grouped README rows still name their variables' distinguishing part.
  assert.match(docs, /SOL_JITO_PRODUCER_MIN_BORROW_LAMPORTS` \/ `_MAX_` \/ `_BORROW_STEP_`/);
});
