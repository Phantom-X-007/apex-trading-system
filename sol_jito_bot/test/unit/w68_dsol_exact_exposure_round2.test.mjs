/**
 * W68 Stage 1 fix round 2 (Lane B) — regression tests for the cross-vendor re-review of PR #735 at 20b465bd.
 * Offline fixtures only: a deterministic test seed, the in-memory fake Solana network, no real key, no network.
 *
 * Round 1 closed every dSOL bypass, and over-shot: the block refused healthy trades.
 *
 *   P1  The account gate searched the DATA of every pre-state / simulated account for the dSOL mint's 32 bytes. A
 *       multi-asset state account (Sanctum Infinity's LST state list) stores every supported mint, so a JitoSOL swap that
 *       writes it was refused. The gate now runs exact tests: address, owner, a token account's mint field, and the two
 *       mint fields of the pool layouts the bot decodes.
 *   P2  Lookup-table validation refused a table for listing the dSOL mint at an index no instruction references.
 *
 * Both directions are proven for each: the healthy trade is SENT, and a trade that really moves dSOL (with the mint never
 * named in the plan) is REFUSED before anything is simulated or sent.
 */

import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import * as S from "../../sol_live_tx_signer.mjs";
import * as B from "../../jito_bundle_broadcaster.mjs";
import * as X from "../../sol_live_executor.mjs";
import {
  DRIFT_DSOL_MINT,
  DRIFT_PROGRAM_ID,
  createSolanaReadOnlyRpcClient,
  findBlockedProtocolPath,
  isBlockedProtocol,
  isBlockedUnreferencedTableEntry,
} from "../../sol_rpc_safety.mjs";
import * as lstMod from "../../lst_clmm_scanner.mjs";
import * as writerMod from "../../live_pool_snapshot_writer.mjs";
import { ADDRESS_LOOKUP_TABLE_PROGRAM_ID, decodeAddressLookupTableAccount, packSolanaV0AltTransaction } from "../../alt_shredstream_adapter.mjs";
import { createBlockhashLeaderCache } from "../../blockhash_leader_cache.mjs";
import { loadRunnerConfig, runScanOnce } from "../../sol_jito_runner.mjs";
import {
  FAKE_BLOCK_ENGINE_URL,
  FAKE_FALLBACK_RPC_URL,
  FAKE_RPC_URL,
  createFakeSolanaNetwork,
  lookupTableData,
  pubkeyFor,
  seedFor,
  tokenAccountData,
} from "../helpers/fake_solana_network.mjs";

const { SAMPLE_LST_CLMM_OPPORTUNITIES, SUPPORTED_LSTS } = lstMod;

const DSOL_BYTES = S.decodePubkey(DRIFT_DSOL_MINT);
const DRIFT_BYTES = S.decodePubkey(DRIFT_PROGRAM_ID);
const SIGNER = S.solanaSignerFromSeed(seedFor("sol-operator"));
const PAYER = SIGNER.publicKey;
const ataOf = (mint, tokenProgram = S.SPL_TOKEN_PROGRAM_ID) => S.getAssociatedTokenAddress({ owner: PAYER, mint, tokenProgram });
const WSOL_ATA = ataOf(S.WSOL_MINT);
const JITOSOL_MINT = SUPPORTED_LSTS.JitoSOL.mint;
const JITOSOL_ATA = ataOf(JITOSOL_MINT);
const LST_MINTS = [S.WSOL_MINT, JITOSOL_MINT, SUPPORTED_LSTS.mSOL.mint, SUPPORTED_LSTS.bSOL.mint, SUPPORTED_LSTS.INF.mint];
const BORROW = 10_000_000_000n;
const PROFITABLE_OUT = BORROW + 5_000_000_000n;
const TIP = S.JITO_TIP_ACCOUNTS[2];
const JITOSOL_SAMPLE = SAMPLE_LST_CLMM_OPPORTUNITIES.find((o) => o.lstSymbol === "JitoSOL");

/** Sanctum Infinity's global LST state list as the re-review built it: one 64-byte entry per supported LST, mint first. */
const LST_STATE_LIST = pubkeyFor("sanctum-infinity-lst-state-list");
const lstStateListData = (mints) =>
  Buffer.concat(
    mints.map((mint) => {
      const entry = Buffer.alloc(64);
      S.decodePubkey(mint).copy(entry, 0);
      entry.writeBigUInt64LE(1_000_000_000_000n, 32);
      return entry;
    }),
  );
const LST_STATE_LIST_WITH_DSOL = Object.freeze({
  lamports: 10_000_000n,
  owner: S.SANCTUM_INFINITY_PROGRAM_ID,
  data: lstStateListData([...LST_MINTS, DRIFT_DSOL_MINT]),
});

function tmp(t, prefix) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), prefix));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return dir;
}

const tokenAcct = (mint, amount, { owner = PAYER, program = S.SPL_TOKEN_PROGRAM_ID } = {}) => ({
  lamports: 2_039_280n,
  owner: program,
  data: tokenAccountData({ mint, owner, amount }),
});

/** Fake mainnet: the payer holds SOL, WSOL and a little JitoSOL. `simulate` credits the WSOL account with a profit. */
function makeNet({ postExtra = null } = {}) {
  const net = createFakeSolanaNetwork({
    slot: 310_000_102n,
    simulate: (ctx) => {
      const post = new Map(ctx.pre);
      const payer = ctx.pre.get(PAYER);
      const tip = ctx.tx.message.compiledInstructions.at(-1).data.readBigUInt64LE(4);
      post.set(PAYER, { ...payer, lamports: payer.lamports - tip - 20_000n });
      const preWsol = ctx.pre.get(WSOL_ATA)?.data?.readBigUInt64LE(64) ?? 0n;
      post.set(WSOL_ATA, tokenAcct(S.WSOL_MINT, preWsol + tip + 5_000_000n));
      if (postExtra) for (const [k, v] of Object.entries(postExtra)) post.set(k, v);
      return { post, unitsConsumed: 310_000 };
    },
  });
  net.setAccount(PAYER, { lamports: 5_000_000_000n });
  net.setAccount(WSOL_ATA, tokenAcct(S.WSOL_MINT, 2_000_000_000n));
  net.setAccount(JITOSOL_ATA, tokenAcct(JITOSOL_MINT, 10_000n));
  return net;
}

function armedEnv(extra = {}) {
  return {
    SOL_JITO_LIVE_ARMED: "1",
    APEX_SOL_PRIVATE_KEY: JSON.stringify([...seedFor("sol-operator"), ...SIGNER.publicKeyBytes]),
    SOL_RPC_PRIMARY_URL: FAKE_RPC_URL,
    SOL_RPC_FALLBACK_URL: FAKE_FALLBACK_RPC_URL,
    SOL_JITO_BLOCK_ENGINE_REGIONS: "frankfurt",
    SOL_JITO_KLEND_FLASH_FEE_BPS: "0",
    ...extra,
  };
}

const ro = (pubkey, isSigner = false) => ({ pubkey, isSigner, isWritable: false });
const rw = (pubkey) => ({ pubkey, isSigner: false, isWritable: true });

/** One Orca Whirlpool exact-in swap. `vaults` overrides the two pool vaults; `extra` appends account metas. */
function orcaSwap(src, out, amount, minOut, { vaults = [pubkeyFor("vault-a"), pubkeyFor("vault-b")], extra = [] } = {}) {
  const args = Buffer.alloc(34);
  args.writeBigUInt64LE(amount, 0);
  args.writeBigUInt64LE(minOut, 8);
  args[32] = 1;
  args[33] = 1;
  return {
    programId: S.ORCA_WHIRLPOOL_PROGRAM_ID,
    accounts: [
      ro(S.SPL_TOKEN_PROGRAM_ID),
      ro(PAYER, true),
      rw(pubkeyFor("whirlpool")),
      rw(src),
      rw(vaults[0]),
      rw(out),
      rw(vaults[1]),
      rw(pubkeyFor("tick-0")),
      ro(pubkeyFor("oracle")),
      ...extra,
    ],
    data: Buffer.concat([S.anchorDiscriminator("swap"), args]).toString("base64"),
  };
}

/** A JitoSOL round trip whose second leg writes Sanctum Infinity's shared LST state list, as every Infinity swap does. */
const SANCTUM_STYLE_JITOSOL_SWAPS = () => [
  orcaSwap(WSOL_ATA, JITOSOL_ATA, BORROW, BORROW),
  orcaSwap(JITOSOL_ATA, WSOL_ATA, BORROW, PROFITABLE_OUT, { extra: [rw(LST_STATE_LIST)] }),
];
const HEALTHY_SWAPS = () => [orcaSwap(WSOL_ATA, JITOSOL_ATA, BORROW, BORROW), orcaSwap(JITOSOL_ATA, WSOL_ATA, BORROW, PROFITABLE_OUT)];

const KLEND = Object.freeze({
  lendingMarket: X.KAMINO_MAIN_MARKET,
  lendingMarketAuthority: pubkeyFor("klend-lma"),
  reserve: pubkeyFor("klend-wsol-reserve"),
  reserveLiquidityMint: S.WSOL_MINT,
  reserveLiquiditySupply: pubkeyFor("klend-wsol-supply"),
  reserveLiquidityFeeReceiver: pubkeyFor("klend-wsol-fee"),
});

const execution = (middleInstructions, addressLookupTableAddresses = []) => ({
  flashProvider: "klend",
  borrowLamports: String(BORROW),
  klend: { ...KLEND },
  middleInstructions,
  addressLookupTableAddresses,
});

const compose = (middle) =>
  S.composeFlashArbInstructions({
    payer: PAYER,
    computeUnitLimit: 600_000n,
    computeUnitPriceMicroLamports: 0n,
    flashProvider: "klend",
    borrowLamports: BORROW,
    klend: { ...KLEND, userLiquidity: WSOL_ATA },
    middleInstructions: middle,
    tip: { account: TIP, lamports: 25_000n },
  });

/**
 * `instructions` with one more read-only account on the first Whirlpool swap. The composer refuses a blocked key on its
 * own, so a plan that references one is built past it here: what is under test is the gate behind the composer.
 */
function referencing(instructions, pubkey) {
  const at = instructions.findIndex((ix) => ix.programId === S.ORCA_WHIRLPOOL_PROGRAM_ID);
  assert.notEqual(at, -1);
  return instructions.map((ix, i) => (i === at ? { ...ix, keys: [...ix.keys, { pubkey, isSigner: false, isWritable: false }] } : ix));
}

/** The live bundle executor on the fake network, with a signer that counts every signature it is asked for. */
async function countingExecutor(t, net) {
  const signs = { count: 0 };
  const signer = Object.create(SIGNER, { sign: { value: (...args) => ((signs.count += 1), SIGNER.sign(...args)) } });
  const rpc = B.createLiveSolanaRpcClient({ rpcUrls: [FAKE_RPC_URL, FAKE_FALLBACK_RPC_URL], fetchImpl: net.fetch });
  const lock = B.acquireSolSignerLock({ pubkey: PAYER, dir: tmp(t, "w68-r2-l-") });
  t.after(() => lock.release());
  const journalDir = tmp(t, "w68-r2-j-");
  const executor = B.createLiveBundleExecutor({
    armed: true,
    signer,
    signerLock: lock,
    rpc,
    blockEngine: B.createJitoBlockEngineClient({ urls: [FAKE_BLOCK_ENGINE_URL], fetchImpl: net.fetch, ourSigner: PAYER }),
    journal: B.createPreSendJournal({ dir: journalDir }),
    haltPaths: [],
    gas: B.createSolGasTelemetry({ rpc, pubkey: PAYER }),
    blockhashSource: createBlockhashLeaderCache({ rpc, env: { SOL_JITO_LIVE_ARMED: "0" }, commitment: "confirmed" }),
    pickTipAccount: () => TIP,
  });
  return { executor, signs, journalDir };
}

function submission(intentKey, middle, { simAddresses = [WSOL_ATA], addressLookupTables = [], reference = null } = {}) {
  const build = () => (reference === null ? compose(middle) : referencing(compose(middle), reference));
  return {
    intentKey,
    layout: "flash_arb",
    simAddresses,
    requiredLamports: 30_000n,
    guard: () => ({ ok: true }),
    buildInstructions: async () => ({ instructions: build(), addressLookupTables, expectedTip: { account: TIP, lamports: 25_000n } }),
  };
}

async function liveRuntime(t, net, env = armedEnv()) {
  const cfg = loadRunnerConfig({ SOL_JITO_LIVE_ARMED: "0" }, { stateDir: tmp(t, "w68-r2-") });
  const rt = await X.createSolLiveRuntime({ env, cfg, fetchImpl: net.fetch, signerLockDir: tmp(t, "w68-r2-lock-"), haltPaths: [] });
  t.after(() => rt.release());
  return { rt, cfg };
}

/** The armed opportunity-file path, end to end: scanners -> live cycle -> fake Block Engine. */
async function armedScan(t, net, lstOpportunities) {
  const env = armedEnv();
  const { rt, cfg } = await liveRuntime(t, net, env);
  const scannerEnv = B.deriveScannerEnv(env);
  const rpcClient = createSolanaReadOnlyRpcClient({ rpcUrls: [FAKE_RPC_URL, FAKE_FALLBACK_RPC_URL], env: scannerEnv, fetchImpl: net.fetch });
  return runScanOnce({ env: scannerEnv, config: cfg, rpcClient, live: rt, obligations: [], lstOpportunities });
}

const directCandidate = (middle) => ({
  kind: "SOL_LST_CLMM_ARB",
  opportunityId: "round2-fixture",
  executable: true,
  lstSymbol: "JitoSOL",
  lstMint: JITOSOL_MINT,
  dexVenue: "orca_whirlpool",
  direction: "CLMM_BUY_LST_SANCTUM_UNSTAKE",
  borrowSolLamports: BORROW,
  grossProfitBeforeTipLamports: 20_000_000n,
  netProfitLamports: 10_000_000n,
  execution: execution(middle),
});

function assertNeverSimulatedOrSent(net, label) {
  assert.equal(net.calls.sentBundles.length, 0, `${label}: zero bundles sent`);
  assert.equal(net.rpcMethods().includes("simulateTransaction"), false, `${label}: nothing was simulated`);
  assert.equal(net.rpcMethods().includes("sendTransaction"), false, `${label}: nothing was sent over RPC`);
  assert.equal(net.calls.blockEngine.filter((c) => c.method === "sendBundle").length, 0, `${label}: sendBundle was never called`);
}

function assertSentOneClean(net, label) {
  assert.equal(net.calls.sentBundles.length, 1, `${label}: exactly one bundle sent`);
  const wire = Buffer.from(net.calls.sentBundles[0].txs[0], "base64");
  assert.equal(wire.includes(DSOL_BYTES), false, `${label}: the signed bytes do not hold the dSOL mint`);
  assert.equal(wire.includes(DRIFT_BYTES), false, `${label}: the signed bytes do not hold the Drift program id`);
}

// =============================================================================
// P1 — the account gate is exact
// =============================================================================

test("P1 rule: driftExposureOfAccount refuses by address, owner, token mint field and pool mint field, and never by a byte search", () => {
  const someone = pubkeyFor("someone");
  const blob = (owner, data) => ({ lamports: 5_000_000n, owner, data });
  const poolWithMintAt = (program, offset, mint = DRIFT_DSOL_MINT) => {
    const data = Buffer.alloc(1600, 7);
    S.decodePubkey(mint).copy(data, offset);
    return blob(program, data);
  };

  // Refused: each rule on its own.
  assert.match(B.driftExposureOfAccount(someone, blob(DRIFT_PROGRAM_ID, Buffer.alloc(64, 9))), /owned by the Drift program/);
  assert.match(B.driftExposureOfAccount(someone, blob(DRIFT_PROGRAM_ID, Buffer.alloc(0))), /owned by the Drift program/, "an empty Drift account too");
  for (const program of [S.SPL_TOKEN_PROGRAM_ID, S.SPL_TOKEN_2022_PROGRAM_ID]) {
    assert.match(B.driftExposureOfAccount(someone, tokenAcct(DRIFT_DSOL_MINT, 5n, { program })), /dSOL token account/, program);
    assert.match(B.driftExposureOfAccount(someone, tokenAcct(DRIFT_DSOL_MINT, 0n, { program, owner: pubkeyFor("pool-authority") })), /dSOL token account/, "a pool vault, empty or not");
    // Token-2022 accounts are longer than 165 bytes when they carry extensions: the mint is still bytes 0..32.
    const extended = Buffer.concat([tokenAccountData({ mint: DRIFT_DSOL_MINT, owner: PAYER, amount: 1n }), Buffer.from([2]), Buffer.alloc(40, 1)]);
    assert.match(B.driftExposureOfAccount(someone, blob(program, extended)), /dSOL token account/);
  }
  assert.match(B.driftExposureOfAccount(DRIFT_DSOL_MINT, blob(S.SPL_TOKEN_PROGRAM_ID, Buffer.alloc(82, 1))), /its address is/, "the dSOL mint account, by address");
  assert.match(B.driftExposureOfAccount(DRIFT_DSOL_MINT, null), /its address is/, "by address even when the account does not exist");
  assert.match(B.driftExposureOfAccount(DRIFT_PROGRAM_ID, blob(pubkeyFor("bpf-loader"), Buffer.alloc(36, 2))), /its address is/, "the Drift program account");
  assert.match(B.driftExposureOfAccount(someone, { lamports: 1n, owner: S.SPL_TOKEN_PROGRAM_ID, data: "not bytes" }), /not readable bytes/, "fails closed");

  // A mint account cannot be taken for a dSOL token account: its first four bytes are a COption tag, 0 or 1.
  assert.equal(DSOL_BYTES.readUInt32LE(0) > 1, true);

  // Sent: the same 32 bytes where they do not mean "this account holds or prices dSOL".
  assert.equal(B.driftExposureOfAccount(someone, null), null, "an account that does not exist");
  assert.equal(B.driftExposureOfAccount(LST_STATE_LIST, LST_STATE_LIST_WITH_DSOL), null, "Sanctum Infinity LST state list naming dSOL");
  assert.equal(B.driftExposureOfAccount(someone, blob(S.JUPITER_V6_PROGRAM_ID, Buffer.concat([Buffer.alloc(8, 1), DSOL_BYTES, DRIFT_BYTES]))), null, "a router config / token registry");
  assert.equal(B.driftExposureOfAccount(someone, blob(S.SYSTEM_PROGRAM_ID, Buffer.from(DSOL_BYTES))), null, "bytes in an account of an unrelated program");
  assert.equal(B.driftExposureOfAccount(someone, tokenAcct(JITOSOL_MINT, 5n)), null, "a JitoSOL token account");
  assert.equal(B.driftExposureOfAccount(someone, tokenAcct(JITOSOL_MINT, 5n, { owner: DRIFT_DSOL_MINT })), null, "the bytes in a token account's owner field are not its mint");
  const shifted = Buffer.concat([Buffer.from([1]), DSOL_BYTES, Buffer.alloc(132)]);
  assert.equal(B.driftExposureOfAccount(someone, blob(S.SPL_TOKEN_PROGRAM_ID, shifted)), null, "one byte off the mint field is not the mint field");

  // Pool states: only the two mint fields of each layout, at their exact offsets, in an account of that program.
  const layouts = [...B.POOL_STATE_MINT_OFFSETS.entries()];
  assert.deepEqual(layouts.map(([program]) => program).sort(), [S.METEORA_DLMM_PROGRAM_ID, S.ORCA_WHIRLPOOL_PROGRAM_ID, S.RAYDIUM_CLMM_PROGRAM_ID].sort());
  for (const [program, offsets] of layouts) {
    assert.equal(offsets.length, 2, program);
    for (const offset of offsets) {
      assert.match(B.driftExposureOfAccount(someone, poolWithMintAt(program, offset)), /pool whose token mint is dSOL/, `${program}@${offset}`);
      assert.equal(B.driftExposureOfAccount(someone, poolWithMintAt(program, offset, JITOSOL_MINT)), null, `${program}@${offset}: a JitoSOL pool`);
      assert.equal(B.driftExposureOfAccount(someone, poolWithMintAt(program, offset + 1)), null, `${program}@${offset + 1}: not a mint field`);
      assert.equal(B.driftExposureOfAccount(someone, poolWithMintAt(S.SANCTUM_INFINITY_PROGRAM_ID, offset)), null, "another program's account at the same offset");
    }
  }
  assert.equal(B.POOL_STATE_MINT_OFFSETS.get("constructor"), undefined, "own-key lookup");
  assert.equal(B.driftExposureOfAccount(someone, blob("constructor", Buffer.from(DSOL_BYTES))), null);
});

test("P1 rule: the pool mint offsets are the ones the bot's own pool decoders read", () => {
  const A = pubkeyFor("layout-mint-a");
  const Bm = pubkeyFor("layout-mint-b");
  const put = (data, offset, mint) => S.decodePubkey(mint).copy(data, offset);
  const offsetsOf = (program) => B.POOL_STATE_MINT_OFFSETS.get(program);

  const whirl = Buffer.alloc(writerMod.WHIRLPOOL_ACCOUNT_LENGTH);
  writerMod.DISCRIMINATORS.whirlpool.copy(whirl, 0);
  whirl.writeUInt16LE(64, 41); // tickSpacing
  whirl.writeUInt16LE(64, 43); // feeTierIndex
  whirl.writeUInt16LE(400, 45); // feeRate
  whirl.writeBigUInt64LE(1n << 62n, 65); // sqrtPrice
  put(whirl, offsetsOf(S.ORCA_WHIRLPOOL_PROGRAM_ID)[0], A);
  put(whirl, offsetsOf(S.ORCA_WHIRLPOOL_PROGRAM_ID)[1], Bm);
  const w = writerMod.decodeWhirlpool({ owner: S.ORCA_WHIRLPOOL_PROGRAM_ID, data: whirl });
  assert.deepEqual([w.tokenMintA, w.tokenMintB], [A, Bm]);

  const ray = Buffer.alloc(writerMod.RAYDIUM_POOL_ACCOUNT_LENGTH);
  writerMod.DISCRIMINATORS.raydiumPoolState.copy(ray, 0);
  ray.writeUInt16LE(10, 235); // tickSpacing
  ray.writeBigUInt64LE(1n << 62n, 253); // sqrtPriceX64
  put(ray, offsetsOf(S.RAYDIUM_CLMM_PROGRAM_ID)[0], A);
  put(ray, offsetsOf(S.RAYDIUM_CLMM_PROGRAM_ID)[1], Bm);
  const r = writerMod.decodeRaydiumPoolState({ owner: S.RAYDIUM_CLMM_PROGRAM_ID, data: ray });
  assert.deepEqual([r.tokenMint0, r.tokenMint1], [A, Bm]);

  const lb = Buffer.alloc(writerMod.LB_PAIR_ACCOUNT_LENGTH);
  writerMod.DISCRIMINATORS.lbPair.copy(lb, 0);
  lb.writeInt32LE(-1000, 24); // minBinId
  lb.writeInt32LE(1000, 28); // maxBinId
  lb.writeUInt16LE(10, 80); // binStep
  put(lb, offsetsOf(S.METEORA_DLMM_PROGRAM_ID)[0], A);
  put(lb, offsetsOf(S.METEORA_DLMM_PROGRAM_ID)[1], Bm);
  const l = writerMod.decodeLbPair({ owner: S.METEORA_DLMM_PROGRAM_ID, data: lb });
  assert.deepEqual([l.tokenXMint, l.tokenYMint], [A, Bm]);
});

test("P1 (armed, offline): a Sanctum-Infinity-style JitoSOL swap whose writable state account lists the dSOL mint is SENT", async (t) => {
  // The bare pipeline: the caller declares the state list for the pre-state read, exactly as the executor does for every
  // writable account. On 20b465bd this was refused BLOCKED_PROTOCOL_DRIFT at the pre-state stage.
  {
    const net = makeNet();
    net.setAccount(LST_STATE_LIST, LST_STATE_LIST_WITH_DSOL);
    const { executor, signs } = await countingExecutor(t, net);
    const res = await executor.submit(submission("r2-sanctum-bare", SANCTUM_STYLE_JITOSOL_SWAPS(), { simAddresses: [WSOL_ATA, JITOSOL_ATA, LST_STATE_LIST] }));
    assert.equal(res.ok, true, `${res.stage}: ${res.reason} ${res.detail ?? ""}`);
    assert.equal(res.status, "SENT");
    assert.equal(signs.count, 1);
    assertSentOneClean(net, "bare pipeline");
    assert.equal(net.calls.rpc.some((c) => c.method === "getMultipleAccounts" && JSON.stringify(c.params ?? c).includes(LST_STATE_LIST)), true, "the state list really was read");
  }
  // End to end on the armed opportunity-file path (scanner -> runCycle, which watches every writable account).
  {
    const net = makeNet();
    net.setAccount(LST_STATE_LIST, LST_STATE_LIST_WITH_DSOL);
    const candidate = { ...JITOSOL_SAMPLE, opportunityId: "r2-sanctum-infinity", borrowSolLamports: BORROW, execution: execution(SANCTUM_STYLE_JITOSOL_SWAPS()) };
    const res = await armedScan(t, net, [candidate]);
    const row = res.liveCycle.results[0];
    assert.deepEqual([row.status, row.stage, row.reason], ["SENT", "send", "OK"]);
    assertSentOneClean(net, "opportunity-file path");
  }
  // The state list appearing only in the simulated accounts (created or resized by the transaction) is no refusal either.
  {
    const net = makeNet({ postExtra: { [LST_STATE_LIST]: LST_STATE_LIST_WITH_DSOL } });
    const { executor } = await countingExecutor(t, net);
    const res = await executor.submit(submission("r2-sanctum-post", SANCTUM_STYLE_JITOSOL_SWAPS(), { simAddresses: [WSOL_ATA, JITOSOL_ATA, LST_STATE_LIST] }));
    assert.equal(res.ok, true, `${res.stage}: ${res.reason} ${res.detail ?? ""}`);
    assertSentOneClean(net, "post-state only");
  }
});

test("P1 (armed, offline): a swap that moves dSOL without ever naming the mint is REFUSED before anything is simulated or sent", async (t) => {
  // Every plan below is free of the dSOL mint, the Drift program id and the payer's own dSOL account: the plan gate and
  // the signer see nothing. What gives each away is a writable dSOL token account, by its mint field.
  const hidden = pubkeyFor("r2-hidden-dsol-token-account");
  const dsolVault = pubkeyFor("r2-dsol-pool-vault");
  const cases = {
    "a dSOL token account at an underivable address (SPL Token)": {
      middle: [orcaSwap(WSOL_ATA, hidden, BORROW, BORROW), orcaSwap(hidden, WSOL_ATA, BORROW, PROFITABLE_OUT)],
      watch: [WSOL_ATA, hidden],
      seed: (net) => net.setAccount(hidden, tokenAcct(DRIFT_DSOL_MINT, 5n)),
    },
    "a dSOL token account at an underivable address (Token-2022)": {
      middle: [orcaSwap(WSOL_ATA, hidden, BORROW, BORROW), orcaSwap(hidden, WSOL_ATA, BORROW, PROFITABLE_OUT)],
      watch: [WSOL_ATA, hidden],
      seed: (net) => net.setAccount(hidden, tokenAcct(DRIFT_DSOL_MINT, 5n, { program: S.SPL_TOKEN_2022_PROGRAM_ID })),
    },
    "a pool vault that holds dSOL (the payer's own accounts are all healthy)": {
      middle: [orcaSwap(WSOL_ATA, JITOSOL_ATA, BORROW, BORROW, { vaults: [pubkeyFor("vault-a"), dsolVault] }), orcaSwap(JITOSOL_ATA, WSOL_ATA, BORROW, PROFITABLE_OUT)],
      watch: [WSOL_ATA, JITOSOL_ATA, dsolVault],
      seed: (net) => net.setAccount(dsolVault, tokenAcct(DRIFT_DSOL_MINT, 9_000_000_000n, { owner: pubkeyFor("pool-authority") })),
    },
  };
  for (const [label, { middle, watch, seed }] of Object.entries(cases)) {
    const instructions = compose(middle);
    assert.equal(B.findDriftInLivePlan({ payer: PAYER, instructions }), null, `${label}: the plan names nothing blocked`);
    assert.equal(findBlockedProtocolPath({ instructions }), null, `${label}: no blocked text or bytes anywhere in the plan`);

    // The bare pipeline.
    {
      const net = makeNet();
      seed(net);
      const { executor, signs, journalDir } = await countingExecutor(t, net);
      const res = await executor.submit(submission(`r2-moves-${label}`, middle, { simAddresses: watch }));
      assert.deepEqual([res.ok, res.stage, res.reason], [false, "prestate", "BLOCKED_PROTOCOL_DRIFT"], label);
      assert.match(res.detail, /it is a dSOL token account \(mint field\)$/, label);
      assert.equal(signs.count, 1, `${label}: signed in memory once (the pre-state read needs the built transaction)`);
      assertNeverSimulatedOrSent(net, label);
      assert.deepEqual(fs.readdirSync(journalDir), [], `${label}: nothing journaled`);
      assert.deepEqual(Object.keys(res).sort(), ["detail", "ok", "reason", "stage", "txSignature"], `${label}: only a signature leaves the pipeline`);
    }
    // The armed runCycle, which adds every writable account of the plan to the watch list on its own.
    {
      const net = makeNet();
      seed(net);
      const { rt } = await liveRuntime(t, net);
      const res = await rt.runCycle({ candidates: [directCandidate(middle)], jitoConfig: { minProfitLamports: 50_000n, microLamportsPerCu: 0n } });
      assert.deepEqual([res.results[0].status, res.results[0].stage, res.results[0].reason], ["REFUSED", "prestate", "BLOCKED_PROTOCOL_DRIFT"], `${label} (runCycle)`);
      assertNeverSimulatedOrSent(net, `${label} (runCycle)`);
    }
  }
});

test("P1 (armed, offline): a dSOL token account or a Drift-owned account that only exists after the transaction is refused at simulate, never sent", async (t) => {
  const created = pubkeyFor("r2-created-by-the-transaction");
  for (const [label, post, why] of [
    ["a dSOL token account created by the transaction", tokenAcct(DRIFT_DSOL_MINT, 50_000n), /dSOL token account/],
    ["an account handed to the Drift program by the transaction", { lamports: 5_000_000n, owner: DRIFT_PROGRAM_ID, data: Buffer.alloc(40, 3) }, /owned by the Drift program/],
  ]) {
    const net = makeNet({ postExtra: { [created]: post } });
    const { executor } = await countingExecutor(t, net);
    const res = await executor.submit(submission(`r2-post-${label}`, HEALTHY_SWAPS(), { simAddresses: [WSOL_ATA, JITOSOL_ATA, created] }));
    assert.deepEqual([res.ok, res.stage, res.reason], [false, "simulate", "BLOCKED_PROTOCOL_DRIFT"], label);
    assert.match(res.detail, why, label);
    assert.equal(net.calls.sentBundles.length, 0, label);
    assert.equal(net.calls.blockEngine.filter((c) => c.method === "sendBundle").length, 0, label);
  }
});

// =============================================================================
// P2 — a lookup table is refused for what the transaction references, not for what the table lists
// =============================================================================

const SHARED_TABLE = pubkeyFor("shared-jupiter-lst-alt");
const SHARED_ENTRIES = Object.freeze([...LST_MINTS, DRIFT_DSOL_MINT]);

test("P2 rule: only the Drift program id fails a table by sitting in it; the dSOL mint does not", () => {
  assert.equal(isBlockedProtocol(DRIFT_DSOL_MINT), true, "the mint is still blocked wherever it is used");
  assert.equal(isBlockedUnreferencedTableEntry(DRIFT_DSOL_MINT), false);
  assert.equal(isBlockedUnreferencedTableEntry(DRIFT_PROGRAM_ID), true);
  assert.equal(isBlockedUnreferencedTableEntry(DRIFT_PROGRAM_ID.toLowerCase()), true);
  assert.equal(isBlockedUnreferencedTableEntry(` ${DRIFT_DSOL_MINT}`), true, "anything but the exact mint string keeps the full rule");
  assert.equal(isBlockedUnreferencedTableEntry(`${DRIFT_DSOL_MINT}x`), true);
  assert.equal(isBlockedUnreferencedTableEntry(DSOL_BYTES), true, "raw bytes are not a table address: full rule");
  assert.equal(isBlockedUnreferencedTableEntry(JITOSOL_MINT), false);
});

test("P2: the lookup-table decoder serves a shared table that lists the dSOL mint, and still refuses one that lists the Drift program", async () => {
  const shared = decodeAddressLookupTableAccount(lookupTableData([...SHARED_ENTRIES]), { owner: ADDRESS_LOOKUP_TABLE_PROGRAM_ID });
  assert.deepEqual([shared.ok, shared.reason, shared.active], [true, "OK", true]);
  assert.deepEqual(shared.addresses, [...SHARED_ENTRIES], "every index is kept: the table is served whole");
  assert.equal(decodeAddressLookupTableAccount(lookupTableData([JITOSOL_MINT, DRIFT_PROGRAM_ID])).reason, "ALT_CONTAINS_DRIFT");
  assert.equal(decodeAddressLookupTableAccount(lookupTableData([DRIFT_DSOL_MINT, JITOSOL_MINT, DRIFT_PROGRAM_ID])).reason, "ALT_CONTAINS_DRIFT");

  // The executor's fetch (it decodes with the function above) serves the shared table, and refuses the Drift one.
  const net = makeNet();
  net.setAccount(SHARED_TABLE, { lamports: 5_000_000n, owner: ADDRESS_LOOKUP_TABLE_PROGRAM_ID, data: lookupTableData([...SHARED_ENTRIES]) });
  net.setAccount(pubkeyFor("drift-alt"), { lamports: 5_000_000n, owner: ADDRESS_LOOKUP_TABLE_PROGRAM_ID, data: lookupTableData([JITOSOL_MINT, DRIFT_PROGRAM_ID]) });
  const rpc = B.createLiveSolanaRpcClient({ rpcUrls: [FAKE_RPC_URL, FAKE_FALLBACK_RPC_URL], fetchImpl: net.fetch });
  // #850 round 4: the read also carries its context slot and the (here: no) entries still warming up at that slot
  assert.deepEqual((await X.fetchLookupTables(rpc, [SHARED_TABLE])).map(({ key, addresses, warmingUp }) => ({ key, addresses, warmingUp })), [{ key: SHARED_TABLE, addresses: [...SHARED_ENTRIES], warmingUp: [] }]);
  await assert.rejects(X.fetchLookupTables(rpc, [pubkeyFor("drift-alt")]), (err) => err.code === "BLOCKED_PROTOCOL_DRIFT");
});

test("P2: the live plan gate refuses a blocked table entry only when the plan references it (Drift program entries stay strict)", () => {
  const shared = { key: SHARED_TABLE, addresses: [...SHARED_ENTRIES] };
  const healthy = compose(HEALTHY_SWAPS());
  // Unreferenced: the table lists the dSOL mint, no instruction names it. Refused on 20b465bd.
  assert.equal(B.findDriftInLivePlan({ payer: PAYER, instructions: healthy, addressLookupTables: [shared], labels: ["JitoSOL", "orca_whirlpool"] }), null);
  assert.equal(B.findDriftInLivePlan({ payer: PAYER, instructions: healthy, addressLookupTables: [shared, { key: pubkeyFor("alt-2"), addresses: [DRIFT_DSOL_MINT] }] }), null);
  assert.deepEqual(shared.addresses, [...SHARED_ENTRIES], "the caller's table is not modified");

  // Referenced: an instruction names the mint, so the transaction would load it from the table. Refused, at the instruction.
  assert.throws(() => compose([orcaSwap(WSOL_ATA, JITOSOL_ATA, BORROW, BORROW, { extra: [ro(DRIFT_DSOL_MINT)] })]), (err) => err.code === "BLOCKED_PROTOCOL_DRIFT", "the composer refuses it first");
  assert.match(B.findDriftInLivePlan({ payer: PAYER, instructions: referencing(healthy, DRIFT_DSOL_MINT), addressLookupTables: [shared] }), /^instructions\[\d+\]\.keys\[\d+\]\.pubkey$/);
  assert.match(B.findDriftInLivePlan({ payer: PAYER, instructions: referencing(healthy, DRIFT_DSOL_MINT) }), /^instructions\[\d+\]\.keys\[\d+\]\.pubkey$/, "with or without a table");
  const compiled = S.compileV0Message({ payer: PAYER, instructions: healthy, recentBlockhash: pubkeyFor("bh"), addressLookupTables: [shared] });
  const loaded = compiled.addressTableLookups.flatMap((l) => [...l.writableIndexes, ...l.readonlyIndexes].map((i) => shared.addresses[i]));
  assert.equal(loaded.includes(DRIFT_DSOL_MINT), false, "the healthy message loads no dSOL entry from the table");
  assert.equal(loaded.every((a) => LST_MINTS.includes(a)), true, "it can only load entries its instructions name");

  // Strict on the whole table, referenced or not: the Drift program id, a blocked table key, the payer's own dSOL account.
  assert.equal(
    B.findDriftInLivePlan({ payer: PAYER, instructions: healthy, addressLookupTables: [{ key: SHARED_TABLE, addresses: [JITOSOL_MINT, DRIFT_DSOL_MINT, DRIFT_PROGRAM_ID] }] }),
    "addressLookupTables[0].addresses[2]",
    "the reported index is the table's real index",
  );
  assert.equal(B.findDriftInLivePlan({ payer: PAYER, instructions: healthy, addressLookupTables: [{ key: DRIFT_PROGRAM_ID, addresses: [JITOSOL_MINT] }] }), "addressLookupTables[0].key");
  assert.equal(B.findDriftInLivePlan({ payer: PAYER, instructions: healthy, addressLookupTables: [{ key: DRIFT_DSOL_MINT, addresses: [JITOSOL_MINT] }] }), "addressLookupTables[0].key");
  assert.match(
    B.findDriftInLivePlan({ payer: PAYER, instructions: healthy, addressLookupTables: [{ key: SHARED_TABLE, addresses: [DRIFT_DSOL_MINT, ataOf(DRIFT_DSOL_MINT)] }] }),
    /addressLookupTables\[0\]\.addresses\[1\] \(payer's dSOL token account\)/,
  );
  // An entry that is not the exact mint string keeps the full rule.
  assert.equal(B.findDriftInLivePlan({ payer: PAYER, instructions: healthy, addressLookupTables: [{ key: SHARED_TABLE, addresses: [Buffer.from(DSOL_BYTES)] }] }), "addressLookupTables[0].addresses[0]");
});

test("P2: the offline v0 packer refuses the dSOL mint as a referenced account, not as an unreferenced table entry", () => {
  const env = { SOL_JITO_LIVE_ARMED: "0" };
  const ix = (extra = []) => ({
    programId: S.ORCA_WHIRLPOOL_PROGRAM_ID,
    dataBytes: 42,
    accounts: [["fee_payer_signer", true, true], [WSOL_ATA, false, true], [JITOSOL_ATA, false, true], [JITOSOL_MINT, false, false], [S.WSOL_MINT, false, false], ...extra],
  });
  const tables = (entries) => ({ [SHARED_TABLE]: entries });

  const unreferenced = packSolanaV0AltTransaction({ instructions: [ix()], altTables: tables([...SHARED_ENTRIES]), env });
  assert.notEqual(unreferenced.driftBlocked, true, "a shared table listing the dSOL mint does not block a JitoSOL swap");
  assert.notEqual(unreferenced.status, "REJECTED_DRIFT_HARD_BLOCKED");

  const referenced = packSolanaV0AltTransaction({ instructions: [ix([[DRIFT_DSOL_MINT, false, false]])], altTables: tables([...SHARED_ENTRIES]), env });
  assert.deepEqual([referenced.accepted, referenced.driftBlocked, referenced.status], [false, true, "REJECTED_DRIFT_HARD_BLOCKED"]);

  const driftProgram = packSolanaV0AltTransaction({ instructions: [ix()], altTables: tables([JITOSOL_MINT, DRIFT_PROGRAM_ID]), env });
  assert.deepEqual([driftProgram.accepted, driftProgram.driftBlocked], [false, true], "the Drift program id stays strict on the whole table");
});

test("P2 (armed, offline): with a shared table listing the dSOL mint, nothing this PR owns refuses a JitoSOL swap; a referenced entry is refused before signing", async (t) => {
  const shared = { key: SHARED_TABLE, addresses: [...SHARED_ENTRIES] };
  {
    const net = makeNet();
    const { executor, signs } = await countingExecutor(t, net);
    const res = await executor.submit(submission("r2-shared-alt", HEALTHY_SWAPS(), { simAddresses: [WSOL_ATA, JITOSOL_ATA], addressLookupTables: [shared] }));
    // Two states are valid until the same change lands in `sol_live_tx_signer.mjs` (locked by PR #729): the signer's own
    // whole-table check still refuses this plan, or (once it reads only referenced entries) the bundle is sent. What must
    // never happen again is a refusal by the pipeline's plan gate, which is what 20b465bd did.
    if (res.ok) {
      assert.equal(res.status, "SENT");
      assertSentOneClean(net, "shared table");
    } else {
      assert.deepEqual([res.stage, res.reason], ["build", "BLOCKED_PROTOCOL_DRIFT"]);
      assert.doesNotMatch(res.detail, /Drift \/ dSOL \(Hard Line 5\) found in/, "not refused by findDriftInLivePlan");
      assert.match(res.detail, /Drift is permanently blocked \(Hard Line 5\): found in addressLookupTables\[0\]\.addresses\[5\]/, "refused by the locked signer's whole-table check");
      assert.equal(signs.count, 0);
      assertNeverSimulatedOrSent(net, "shared table (signer refusal)");
    }
  }
  {
    const net = makeNet();
    const { executor, signs } = await countingExecutor(t, net);
    const res = await executor.submit(
      submission("r2-shared-alt-referenced", HEALTHY_SWAPS(), { simAddresses: [WSOL_ATA, JITOSOL_ATA], addressLookupTables: [shared], reference: DRIFT_DSOL_MINT }),
    );
    assert.deepEqual([res.ok, res.stage, res.reason], [false, "build", "BLOCKED_PROTOCOL_DRIFT"]);
    assert.match(res.detail, /Drift \/ dSOL \(Hard Line 5\) found in instructions\[\d+\]\.keys\[\d+\]\.pubkey/, "refused by the plan gate, at the instruction that references the mint");
    assert.equal(signs.count, 0, "the signer was never asked to sign");
    assertNeverSimulatedOrSent(net, "referenced entry");
  }
});

// =============================================================================
// Minor — an upper-case hex prefix
// =============================================================================

test("minor: instruction data given as hex with an upper-case 0X prefix is decoded like the lower-case form", () => {
  const payload = Buffer.concat([Buffer.alloc(3, 0x42), DSOL_BYTES, Buffer.alloc(5, 0x99)]).toString("hex");
  assert.equal(findBlockedProtocolPath({ d: `0x${payload}` }), "d");
  assert.equal(findBlockedProtocolPath({ d: `0X${payload}` }), "d");
  assert.equal(findBlockedProtocolPath({ d: `0X${payload.toUpperCase()}` }), "d");
  assert.equal(findBlockedProtocolPath({ d: `0X${Buffer.alloc(40, 0x42).toString("hex")}` }), null, "clean hex stays clean");
});
